# Run on the host as the Nyxmon user: ``python3 -I -c <this file> check|apply``
# with NYXMON_DB_PATH and NYXMON_SERVICE_NAME in the environment and the checks
# on stdin, never in the environment or the arguments: check data can carry a
# monitor login. stdin is either a JSON list of checks ({name, check_type,
# url, check_interval, data}) or an object {"checks": [...], "remove": [...]}
# whose "remove" names checks of the service to delete.
#
# ``apply`` upserts the service row and its checks the way the private
# site-check provisioning playbooks do: a missing service or check is
# inserted (status 'idle', next_check_time, processing_started_at and
# disabled all 0); an existing check whose type, url, interval, data (as
# sorted JSON) or disabled flag differs defers the whole batch if its status
# is 'processing'. Otherwise it is updated, re-enabled and reset to
# 'idle' with next_check_time and processing_started_at 0. Rows of checks
# that are neither listed nor named in "remove" are left alone. A missing
# service row is only inserted when there are checks to write.
#
# A check named in "remove" is deleted the way Nyxmon's dashboard deletes one
# (HealthCheck.delete()): its check_result and check_notification_state rows
# first, then the health_check row. The run refuses, before any write, when
# another table references health_check (a dependent this script does not
# know), or when a check to delete is claimed by an agent (status
# 'processing'), whose result write would otherwise outlive the check.
#
# A maintenance window (Nyxmon's ``manage.py maintenance``) writes a
# ``notification_suppression`` block marked ``maintenance_window`` into a
# check. When the desired data has no ``notification_suppression`` of its
# own (absent or null), the comparison ignores such a block, and a write carries it over while
# its ``until`` lies in the future: a deploy inside a window neither sees
# drift nor ends the window it runs in.
#
# ``check`` runs the same comparison on a read-only connection and writes
# nothing. Both print "changed=true" when an apply wrote something (or, in
# check mode, would), else "changed=false".
#
# Intended differences to the playbooks: defer changes to processing checks,
# umask 077 for any file SQLite
# creates (journal or WAL sidecars), BEGIN IMMEDIATE so the compare and the
# write see the same rows, and the database is opened with mode=rw (apply)
# or mode=ro (check), so a missing database is an error, never a new file.
import json
import os
import pathlib
import sqlite3
import sys
import stat
import time

MAINTENANCE_MARKER = "maintenance_window"


def is_window(block):
    # A suppression block Nyxmon's maintenance command wrote (its own marker
    # rule: a string id and an integer until).
    marker = block.get(MAINTENANCE_MARKER) if isinstance(block, dict) else None
    return (
        isinstance(marker, dict)
        and isinstance(marker.get("id"), str)
        and isinstance(marker.get("until"), int)
        and not isinstance(marker.get("until"), bool)
    )


def held_maintenance(current, desired):
    # The maintenance-window block of the stored data, when the desired data
    # brings no suppression of its own (absent or null, as Nyxmon reads it);
    # else None.
    if not isinstance(current, dict) or desired.get("notification_suppression") is not None:
        return None
    block = current.get("notification_suppression")
    return block if is_window(block) else None


def comparable(data, stored):
    # The data with a null suppression left out (Nyxmon reads null as none)
    # and, on the stored side only, a maintenance-window block: a window is
    # not part of the stored definition, but a desired block is compared as is.
    if isinstance(data, dict) and "notification_suppression" in data:
        block = data["notification_suppression"]
        if block is None or (stored and is_window(block)):
            return {k: v for k, v in data.items() if k != "notification_suppression"}
    return data


def still_open(block):
    return block[MAINTENANCE_MARKER]["until"] > time.time()

# The tables (and their column) that hold rows of a health check, as
# Nyxmon's models cascade them on delete.
DEPENDENTS = (("check_result", "health_check_id"), ("check_notification_state", "check_id"))

managed_safety = sys.argv[2:] == ["--managed-safety"]
mode = sys.argv[1] if len(sys.argv) == 2 or managed_safety else ""
if mode not in ("check", "apply"):
    sys.exit("usage: site_checks.py check|apply")
apply = mode == "apply"

db_path = os.environ["NYXMON_DB_PATH"]
service_name = os.environ["NYXMON_SERVICE_NAME"]
payload = json.load(sys.stdin)
if isinstance(payload, list):
    checks = payload
    remove = []
else:
    checks = payload["checks"]
    remove = payload["remove"]
if not isinstance(checks, list) or not isinstance(remove, list) or not all(isinstance(n, str) for n in remove):
    sys.exit("stdin must hold a list of checks, or an object with the lists 'checks' and 'remove'")
if set(remove) & {check["name"] for check in checks}:
    sys.exit("a check must not be both listed and removed")

if managed_safety:
    if remove:
        sys.exit("managed checks cannot remove checks")
    db = pathlib.Path(db_path)
    info = db.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
        sys.exit("Nyxmon database must be regular, owned by the executing Nyxmon user, mode 0600")
    for sidecar in db.parent.glob(db.name + "*"):
        info = sidecar.lstat()
        if stat.S_ISREG(info.st_mode) and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600):
            sys.exit("Nyxmon database sidecars must be owned by the executing Nyxmon user, mode 0600")

os.umask(0o077)
uri = pathlib.Path(db_path).as_uri() + ("?mode=rw" if apply else "?mode=ro")
conn = sqlite3.connect(uri, uri=True, timeout=10)
cur = conn.cursor()
if apply:
    cur.execute("BEGIN IMMEDIATE")
changed = False
if managed_safety:
    required_columns = {
        "service": {"id", "name"},
        "health_check": {"id", "name", "service_id", "check_type", "url", "check_interval",
                         "status", "next_check_time", "processing_started_at", "disabled", "data"},
    }
    for table, required in required_columns.items():
        actual = {row[1] for row in cur.execute(f"PRAGMA table_info({table})")}
        if required - actual:
            sys.exit("Nyxmon schema lacks required columns")

cur.execute("SELECT id FROM service WHERE name = ?", (service_name,))
rows = cur.fetchall()
if managed_safety and len(rows) > 1:
    sys.exit("ambiguous Nyxmon service name")
row = rows[0] if rows else None
service_id = None if row is None else row[0]

doomed = []
if remove and service_id is not None:
    for name in remove:
        cur.execute(
            "SELECT id, status FROM health_check WHERE service_id = ? AND name = ? ORDER BY id",
            (service_id, name),
        )
        for check_id, status in cur.fetchall():
            if status == "processing":
                sys.exit(f"check {check_id} is being processed by an agent; nothing written, run again")
            doomed.append(check_id)

present = set()
if doomed:
    tables = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()]
    for table in tables:
        for fk in cur.execute("SELECT * FROM pragma_foreign_key_list(?)", (table,)).fetchall():
            if fk[2].lower() == "health_check":
                if (table, fk[3]) not in DEPENDENTS:
                    sys.exit(f"{table}.{fk[3]} references health_check; nothing written")
                present.add((table, fk[3]))
    changed = True
    if apply:
        for check_id in doomed:
            for table, column in DEPENDENTS:
                if (table, column) in present:
                    cur.execute(f"DELETE FROM {table} WHERE {column} = ?", (check_id,))
            cur.execute("DELETE FROM health_check WHERE id = ?", (check_id,))

if service_id is None and checks:
    changed = True
    if apply:
        cur.execute("INSERT INTO service (name) VALUES (?)", (service_name,))
        service_id = cur.lastrowid

for check in checks:
    check_name = check["name"]
    check_type = check["check_type"]
    check_url = check["url"]
    check_interval = int(check["check_interval"])
    desired_data_json = json.dumps(check["data"], sort_keys=True)

    existing = None
    if service_id is not None:
        cur.execute(
            """
            SELECT id, check_type, url, check_interval, data, disabled, status
            FROM health_check
            WHERE service_id = ? AND name = ?
            """,
            (service_id, check_name),
        )
        rows = cur.fetchall()
        if managed_safety and len(rows) > 1:
            sys.exit("ambiguous Nyxmon check name")
        existing = rows[0] if rows else None

    if existing is None:
        changed = True
        if apply:
            cur.execute(
                """
                INSERT INTO health_check (
                    name, service_id, check_type, url, check_interval,
                    status, next_check_time, processing_started_at, disabled, data
                )
                VALUES (?, ?, ?, ?, ?, 'idle', 0, 0, 0, ?)
                """,
                (check_name, service_id, check_type, check_url, check_interval, desired_data_json),
            )
        continue

    check_id, current_type, current_url, current_interval, current_data, current_disabled, status = existing
    held = None
    try:
        current_obj = json.loads(current_data or "{}")
        held = held_maintenance(current_obj, check["data"])
        own = check["data"].get("notification_suppression") is not None
        current_data_json = json.dumps(comparable(current_obj, not own), sort_keys=True)
    except json.JSONDecodeError:
        current_data_json = current_data or ""
    if (
        current_type != check_type
        or current_url != check_url
        or int(current_interval) != check_interval
        or current_data_json != json.dumps(comparable(check["data"], False), sort_keys=True)
        or int(current_disabled) != 0
    ):
        if status == "processing":
            sys.exit(f"check {check_id} is being processed by an agent; nothing written, run again")
        changed = True
        if held is not None and still_open(held):
            carried = {**check["data"], "notification_suppression": held}
            desired_data_json = json.dumps(carried, sort_keys=True)
        if apply:
            cur.execute(
                """
                UPDATE health_check
                SET check_type = ?,
                    url = ?,
                    check_interval = ?,
                    data = ?,
                    disabled = 0,
                    status = 'idle',
                    next_check_time = 0,
                    processing_started_at = 0
                WHERE id = ? AND status != 'processing'
                """,
                (check_type, check_url, check_interval, desired_data_json, check_id),
            )

            if cur.rowcount != 1:
                sys.exit(f"check {check_id} could not be updated; nothing written, run again")

if apply:
    conn.commit()
conn.close()
print("changed=true" if changed else "changed=false")
