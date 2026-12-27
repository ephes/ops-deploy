"""cast_tenants: episodes with a date go online on every site, and nothing is loaded where no date has come."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import pytest

from ops_deploy.services.cast_tenants import cli, publish, site, status
from tests.test_cast_tenants import settings, tenant

TABLES = """
CREATE TABLE wagtailcore_revision (approved_go_live_at datetime);
CREATE TABLE wagtailcore_page (live bool NOT NULL, expire_at datetime);
INSERT INTO wagtailcore_revision VALUES (NULL), (datetime('now', '+1 hour'));
INSERT INTO wagtailcore_page VALUES (1, NULL), (1, datetime('now', '+1 hour')), (0, datetime('now', '-1 hour'));
"""
GO_LIVE = "INSERT INTO wagtailcore_revision VALUES (datetime('now', '-1 minute') || '.123456')"
EXPIRE = "INSERT INTO wagtailcore_page VALUES (1, datetime('now', '-1 minute'))"


class Host:
    """Some sites with real databases; ``manage.py`` only leaves its name, or fails."""

    def __init__(self, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.base = base
        self.published: list[str] = []
        self.broken: set[str] = set()
        self.report = base / "publish.json"
        (base / "tenants").mkdir()
        (base / "config.json").write_text(settings().model_dump_json())
        self.store = cli.Store(base)
        self.locked = False
        monkeypatch.setattr(site, "home", lambda t: base / t.slug)
        real = subprocess.run

        def run(command: Any, **options: Any) -> Any:
            assert self.locked  # else a removal of the site could meet a process of its account
            if "-I" in command:  # the site's account; the script itself is the real one
                assert command[2:5] == ["runuser", "-u", f"cast-{self.port_of(command[-1])}"]
                return real([sys.executable, *command[command.index("-I") :]], **options)
            assert "manage.py publish_scheduled" in command[-1]
            slug = next(t.slug for t in self.store.all() if f"-u {t.user} " in command[-1])
            self.published.append(slug)
            return subprocess.CompletedProcess(command, 0) if slug not in self.broken else self.fail(command)

        monkeypatch.setattr(subprocess, "run", run)

    def fail(self, command: list[str]) -> None:
        raise subprocess.CalledProcessError(1, command)

    def port_of(self, database: str) -> int:
        record = self.store.load(Path(database).parent.name)
        assert record is not None
        return record.port

    def add(self, slug: str, *statements: str, tables: str = TABLES, **changes: Any) -> None:
        port = 20000 + len(self.store.all())
        self.store.save(tenant(slug=slug, **{"port": port, "applied": settings().digest, **changes}))
        (self.base / slug).mkdir()
        with closing(sqlite3.connect(self.base / slug / "db.sqlite3")) as database:
            database.executescript(";".join(["PRAGMA journal_mode=WAL", tables, *statements]))

    @contextmanager
    def lock(self) -> Iterator[None]:
        self.locked = True
        yield
        self.locked = False

    def run(self) -> int:
        return publish.publish(self.store, self.lock, report=self.report)

    def late(self) -> str:
        return status.late(self.report, time.time())


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Host:
    return Host(tmp_path, monkeypatch)


def test_only_sites_with_a_date_that_has_come_load_django(host: Host) -> None:
    host.add("quiet")
    host.add("online", GO_LIVE)
    host.add("offline", EXPIRE, shared=True)
    assert host.run() == 0
    assert host.published == ["offline", "online"]
    assert host.late() == ""


def test_what_is_due_in_this_second_does_not_wait_for_the_next_run(host: Host) -> None:
    # The second may change between these two lines, never back.
    host.add("now", "INSERT INTO wagtailcore_revision VALUES (datetime('now'))")
    host.add("end", "INSERT INTO wagtailcore_page VALUES (1, datetime('now'))")
    assert host.run() == 0
    assert host.published == ["end", "now"]


def test_in_doubt_the_command_of_wagtail_looks_itself(host: Host) -> None:
    host.add("other-tables", tables="CREATE TABLE t (v)")
    assert host.run() == 0
    assert host.published == ["other-tables"]


def test_a_broken_site_does_not_stop_the_others_and_is_reported(host: Host) -> None:
    host.add("broken", GO_LIVE)
    host.add("fine", GO_LIVE)
    host.broken = {"broken"}
    assert host.run() == 1
    assert host.published == ["broken", "fine"]
    assert host.late() == "1: broken"


def test_a_site_that_is_not_up_to_date_waits(host: Host) -> None:
    host.add("half-updated", GO_LIVE, applied="interrupted")
    host.add("unfinished", GO_LIVE, applied="")
    host.add("nothing-due", applied="interrupted")
    assert host.run() == 1
    assert host.published == []
    assert host.late() == "1: half-updated"


def test_a_site_removed_meanwhile_is_no_problem(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    host.add("gone", GO_LIVE)

    @contextmanager
    def lock() -> Iterator[None]:
        host.store.path("gone").unlink()
        yield

    monkeypatch.setattr(host, "lock", lock)
    assert host.run() == 0
    assert host.published == []


def test_the_monitoring_hears_when_nobody_looks(host: Host) -> None:
    assert host.late() == "nobody has looked at the dates yet"
    host.report.write_text(json.dumps({"finished": int(time.time()) - 3600, "late": []}))
    assert host.late() == "nobody has looked at the dates for 60 minutes"
