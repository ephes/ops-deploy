"""The recovery notice script against a real SQLite database and a fake Telegram."""

import json
import sqlite3
import urllib.error
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import pytest

from ops_deploy.services.nyxmon import deploy as nyxmon_deploy

SCRIPT = Path(nyxmon_deploy.__file__).with_name("files") / "recovery_notice.py"
TOKEN = "123456:fixture-bot-token"
DOWN = 1_797_900_000  # 2026-12-22 00:40 UTC


class Watcher:
    """One host: the agent's database, the script's state and the sent messages."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.sent: list[str] = []
        self.failure: Exception | None = None
        self.state = tmp_path / "state" / "incidents.json"
        self.state.parent.mkdir()
        self.db = sqlite3.connect(tmp_path / "db.sqlite3", isolation_level=None)
        self.db.executescript(
            """
            CREATE TABLE health_check (id INTEGER PRIMARY KEY, name TEXT, disabled INTEGER);
            CREATE TABLE check_notification_state (
                check_id INTEGER PRIMARY KEY, first_failure_at INTEGER, last_notified_at INTEGER);
            CREATE TABLE check_result (
                id INTEGER PRIMARY KEY AUTOINCREMENT, health_check_id INTEGER, status TEXT, created_at TEXT);
            INSERT INTO health_check VALUES (1, 'macmini reachable', 0), (2, 'fractal reachable', 0);
            """
        )
        monkeypatch.setenv("TZ", "UTC")
        monkeypatch.setenv("NYXMON_DB_PATH", str(tmp_path / "db.sqlite3"))
        monkeypatch.setenv("STATE_DIRECTORY", str(self.state.parent))
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100")
        monkeypatch.setattr("urllib.request.urlopen", self._urlopen)

    def _urlopen(self, url: str, data: bytes, timeout: int) -> Any:
        assert url == f"https://api.telegram.org/bot{TOKEN}/sendMessage"
        if self.failure:
            raise self.failure
        form = parse_qs(data.decode())
        assert form["chat_id"] == ["-100"]
        self.sent += form["text"]
        return open("/dev/null", "rb")

    def sample(self, status: str, at: str, *, check: int = 1, notified: int | None = None) -> None:
        """A result and the agent's state after it (an ok sample clears the incident)."""
        self.db.execute(
            "INSERT INTO check_result (health_check_id, status, created_at) VALUES (?, ?, ?)",
            (check, status, f"2026-12-22 {at}"),
        )
        state = (0, 0) if status == "ok" else (DOWN, notified or 0)
        self.db.execute("INSERT OR REPLACE INTO check_notification_state VALUES (?, ?, ?)", (check, *state))

    def run(self) -> None:
        source = compile(SCRIPT.read_text(), str(SCRIPT), "exec")
        exec(source, {"__name__": "__main__"})


@pytest.fixture
def watcher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Watcher:
    return Watcher(tmp_path, monkeypatch)


def test_one_message_when_an_alerted_check_is_back(watcher: Watcher) -> None:
    watcher.sample("error", "00:40:00")
    watcher.sample("error", "00:50:00", notified=DOWN + 600)
    watcher.run()
    watcher.run()
    assert watcher.sent == []

    watcher.sample("ok", "01:15:00.123456")
    watcher.sample("ok", "01:20:00")
    watcher.run()
    watcher.run()

    assert watcher.sent == [
        "✅ Recovered: macmini reachable\nDown since 2026-12-22 00:40, back since 2026-12-22 01:15 UTC (35 min)"
    ]
    assert json.loads(watcher.state.read_text()) == {}


def test_a_short_outage_without_an_alert_sends_nothing(watcher: Watcher) -> None:
    watcher.run()
    watcher.sample("error", "00:40:00")
    watcher.run()
    watcher.sample("ok", "00:45:00")
    watcher.run()

    assert watcher.sent == []


def test_a_cleared_incident_waits_for_an_ok_sample(watcher: Watcher) -> None:
    watcher.sample("error", "00:50:00", notified=DOWN)
    watcher.run()
    # A maintenance window resets the state while the check still fails.
    watcher.sample("error", "00:55:00")
    watcher.run()
    assert watcher.sent == []

    watcher.sample("ok", "01:00:00")
    watcher.run()
    assert len(watcher.sent) == 1


def test_a_restored_older_database_is_no_recovery(watcher: Watcher) -> None:
    watcher.sample("error", "00:50:00", notified=DOWN)
    watcher.run()
    watcher.db.execute("DELETE FROM check_result")
    watcher.sample("ok", "00:30:00")
    watcher.run()
    assert watcher.sent == []

    watcher.sample("ok", "01:00:00")
    watcher.run()
    assert len(watcher.sent) == 1


def test_a_long_message_stays_below_telegrams_limit(watcher: Watcher) -> None:
    watcher.db.execute("UPDATE health_check SET name = ?", ("n" * 5000,))
    watcher.sample("error", "00:50:00", notified=DOWN)
    watcher.run()
    watcher.sample("ok", "01:00:00")
    watcher.run()

    assert [len(text) for text in watcher.sent] == [4000]


def test_checks_that_return_together_share_a_message(watcher: Watcher) -> None:
    for check in (1, 2):
        watcher.sample("error", "00:50:00", check=check, notified=DOWN)
    watcher.run()
    for check in (1, 2):
        watcher.sample("ok", "01:00:00", check=check)
    watcher.run()

    assert len(watcher.sent) == 1
    assert "macmini reachable" in watcher.sent[0]
    assert "fractal reachable" in watcher.sent[0]


def test_only_the_chosen_checks_are_reported(watcher: Watcher, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECOVERY_CHECKS", "fractal reachable|another check")
    for check in (1, 2):
        watcher.sample("error", "00:50:00", check=check, notified=DOWN)
    watcher.run()
    for check in (1, 2):
        watcher.sample("ok", "01:00:00", check=check)
    watcher.run()

    assert len(watcher.sent) == 1
    assert "fractal reachable" in watcher.sent[0]
    assert "macmini reachable" not in watcher.sent[0]


def test_a_check_left_out_during_its_outage_is_forgotten(watcher: Watcher, monkeypatch: pytest.MonkeyPatch) -> None:
    watcher.sample("error", "00:50:00", notified=DOWN)
    watcher.run()
    monkeypatch.setenv("RECOVERY_CHECKS", "fractal reachable")
    watcher.sample("ok", "01:00:00")
    watcher.run()

    assert watcher.sent == []


@pytest.mark.parametrize("change", ["DELETE FROM health_check", "UPDATE health_check SET disabled = 1"])
def test_a_removed_or_disabled_check_is_forgotten(watcher: Watcher, change: str) -> None:
    watcher.sample("error", "00:50:00", notified=DOWN)
    watcher.run()
    watcher.db.execute(change)
    watcher.run()

    assert watcher.sent == []
    assert json.loads(watcher.state.read_text()) == {}


@pytest.mark.parametrize(
    ("failure", "problem"),
    [
        (urllib.error.HTTPError(f"https://x/bot{TOKEN}", 502, TOKEN, None, None), "HTTP 502"),  # type: ignore[arg-type]
        (ValueError(f"bad URL {TOKEN}"), "ValueError"),
    ],
)
def test_a_failed_send_is_repeated_and_never_shows_the_token(
    watcher: Watcher, failure: Exception, problem: str
) -> None:
    watcher.sample("error", "00:50:00", notified=DOWN)
    watcher.run()
    watcher.sample("ok", "01:00:00")
    watcher.failure = failure
    with pytest.raises(SystemExit) as stopped:
        watcher.run()
    assert problem in str(stopped.value)
    assert TOKEN not in str(stopped.value)

    watcher.failure = None
    watcher.run()
    assert len(watcher.sent) == 1
