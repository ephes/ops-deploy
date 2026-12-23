# One Telegram message when a check that had alerted works again.
#
# nyxmon-recovery-notice.timer runs it as the Nyxmon user. The agent alerts and
# then clears the incident silently on the first ok sample. This script reads
# the agent's notification state (read-only), remembers the open incidents that
# alerted in its state file, and reports each one once when the check is ok
# again. A failed send exits 1 and keeps the incident for the next run. A
# deleted or disabled check is forgotten without a message. RECOVERY_CHECKS limits
# it to the checks with these names, separated by "|".
import json
import os
import pathlib
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime

MAX_CHARS = 4000  # Telegram refuses more than 4096
# last_notified_at stays set from the first alert until the incident ends.
ALERTED = """
SELECT c.id, c.name, s.first_failure_at
FROM health_check c JOIN check_notification_state s ON s.check_id = c.id
WHERE c.disabled = 0 AND s.last_notified_at > 0
"""
# The first ok sample after the last other one; NULL while the newest is not ok.
# Samples from before the outage (a restored older database) do not count.
BACK_SINCE = """
SELECT MIN(created_at) FROM check_result
WHERE health_check_id = :id AND status = 'ok' AND unixepoch(created_at) >= :since AND id > COALESCE(
    (SELECT MAX(id) FROM check_result WHERE health_check_id = :id AND status != 'ok'), 0)
"""


def line(incident, back_since):
    down = datetime.fromtimestamp(incident["since"], UTC).astimezone()
    back = datetime.fromisoformat(back_since).replace(tzinfo=UTC).astimezone()
    minutes = max(0, round((back - down).total_seconds() / 60))
    return (
        f"✅ Recovered: {incident['name']}\n"
        f"Down since {down:%Y-%m-%d %H:%M}, back since {back:%Y-%m-%d %H:%M %Z} ({minutes} min)"
    )


def send(text):
    # The URL holds the token: report the error's kind, never its text.
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/sendMessage"
    form = urllib.parse.urlencode({"chat_id": os.environ["TELEGRAM_CHAT_ID"], "text": text[:MAX_CHARS]}).encode()
    try:
        with urllib.request.urlopen(url, data=form, timeout=20):
            return
    except urllib.error.HTTPError as error:
        problem = f"HTTP {error.code}"
    except Exception as error:
        problem = type(error).__name__
    sys.exit(f"Telegram delivery failed ({problem}); the next run tries again")


def save(path, incidents):
    new = path.with_suffix(".new")
    new.write_text(json.dumps(incidents))
    new.replace(path)


def main():
    state = pathlib.Path(os.environ["STATE_DIRECTORY"]) / "incidents.json"
    known = json.loads(state.read_text()) if state.exists() else {}

    uri = pathlib.Path(os.environ["NYXMON_DB_PATH"]).as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10, isolation_level=None)
    conn.execute("BEGIN")  # one snapshot for all reads
    only = set(filter(None, os.environ.get("RECOVERY_CHECKS", "").split("|")))
    incidents = {
        str(i): {"name": name, "since": since}
        for i, name, since in conn.execute(ALERTED)
        if not only or name in only
    }
    enabled = {
        str(i)
        for i, name in conn.execute("SELECT id, name FROM health_check WHERE disabled = 0")
        if not only or name in only
    }
    recovered = {}
    for check_id in known.keys() - incidents.keys():
        if check_id in enabled:
            incidents[check_id] = known[check_id]
            (back_since,) = conn.execute(BACK_SINCE, {"id": int(check_id), "since": known[check_id]["since"]}).fetchone()
            if back_since is not None:
                recovered[check_id] = line(known[check_id], back_since)
    conn.close()

    if incidents != known:
        save(state, incidents)
    if recovered:
        send("\n\n".join(recovered.values()))
        save(state, {i: incident for i, incident in incidents.items() if i not in recovered})
        print(f"Telegram recovery message delivered for {len(recovered)} check(s)")


if __name__ == "__main__":
    main()
