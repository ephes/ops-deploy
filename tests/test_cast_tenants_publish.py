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
from tests.test_cast_tenants_status import Queue

TABLES = """
CREATE TABLE wagtailcore_revision (approved_go_live_at datetime);
CREATE TABLE wagtailcore_page (
    id integer PRIMARY KEY, path varchar, slug varchar, live bool NOT NULL DEFAULT 1, expire_at datetime
);
CREATE TABLE wagtailcore_site (root_page_id integer, is_default_site bool);
CREATE TABLE wagtailcore_pageviewrestriction (page_id integer);
CREATE TABLE cast_podcast (blog_ptr_id integer);
INSERT INTO wagtailcore_revision VALUES (NULL), (datetime('now', '+1 hour'));
INSERT INTO wagtailcore_page VALUES
    (1, '0001', 'root', 1, NULL),
    (2, '00010001', 'start', 1, datetime('now', '+1 hour')),
    (3, '000100010001', 'show', 1, NULL),
    (4, '000100010002', 'blog', 0, datetime('now', '-1 hour'));
INSERT INTO wagtailcore_site VALUES (2, 1);
INSERT INTO cast_podcast VALUES (3);
"""
GO_LIVE = "INSERT INTO wagtailcore_revision VALUES (datetime('now', '-1 minute') || '.123456')"
EXPIRE = "INSERT INTO wagtailcore_page (expire_at) VALUES (datetime('now', '-1 minute'))"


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
    host.add("end", "INSERT INTO wagtailcore_page (expire_at) VALUES (datetime('now'))")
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


# --- the podcasts of a site, whose feeds the monitoring looks at ---

SECOND = "INSERT INTO wagtailcore_page VALUES (5, '000100010003', 'zweiter', 1, NULL)"


@pytest.mark.parametrize(
    ("statements", "podcasts"),
    [
        ([], ["show"]),
        (["UPDATE wagtailcore_page SET slug = 'gespräche' WHERE id = 3"], ["gespräche"]),
        ([SECOND, "INSERT INTO cast_podcast VALUES (5)"], ["show", "zweiter"]),
        (["DELETE FROM cast_podcast"], []),  # only a blog
        (["UPDATE wagtailcore_page SET live = 0 WHERE id = 3"], []),
        (["INSERT INTO wagtailcore_pageviewrestriction VALUES (3)"], []),
        (["INSERT INTO wagtailcore_pageviewrestriction VALUES (2)"], []),  # above it
        (["INSERT INTO wagtailcore_pageviewrestriction VALUES (4)"], ["show"]),  # of another page
        (["UPDATE wagtailcore_page SET path = '00010002' WHERE id = 3"], []),  # not on the site
    ],
)
def test_the_monitoring_hears_which_podcasts_a_site_has(host: Host, statements: list[str], podcasts: list[str]) -> None:
    host.add("one", *statements)
    host.add("due", GO_LIVE)
    assert host.run() == 0
    assert status.podcasts_of(host.report) == {"one": podcasts, "due": ["show"]}
    assert host.published == ["due"]


def test_podcasts_that_cannot_be_read_are_unknown(host: Host) -> None:
    host.add("other-tables", tables="CREATE TABLE t (v)")
    host.add("other-podcasts", "DROP TABLE cast_podcast")
    assert host.run() == 0
    # The question about the dates has its answer all the same.
    assert host.published == ["other-tables"]
    assert status.podcasts_of(host.report) == {"other-tables": None, "other-podcasts": None}
    host.report.unlink()
    assert status.podcasts_of(host.report) == {}


PRIVATE_SITES = "CREATE TABLE hosting_siteaccess (id integer PRIMARY KEY, private bool)"


def test_a_private_site_has_no_feeds_for_the_public(host: Host) -> None:
    host.add("before-the-switch")
    host.add("untouched", PRIVATE_SITES)
    host.add("opened", PRIVATE_SITES, "INSERT INTO hosting_siteaccess VALUES (1, 0)")
    host.add("closed", PRIVATE_SITES, "INSERT INTO hosting_siteaccess VALUES (1, 1)", GO_LIVE)
    assert host.run() == 0
    open_ones = ("before-the-switch", "untouched", "opened")
    assert status.podcasts_of(host.report) == {"closed": [], **{slug: ["show"] for slug in open_ones}}
    assert host.published == ["closed"]  # dates count there as well


def test_the_monitoring_follows_the_switch_both_ways(host: Host) -> None:
    """The start page of a private site refuses strangers, so do its feeds; ``/health/`` answers everybody."""

    host.add("site", PRIVATE_SITES)
    asked: list[str] = []
    broken: set[str] = set()

    def look(*, private: bool) -> dict[str, str]:
        def get(url: str, headers: dict[str, str]) -> bytes:
            path = url.removeprefix("https://site.staging.example.org")
            asked.append(path)
            if path in broken or (private and path != "/health/"):
                raise OSError("403")
            return b"<rss><channel><title>Podcast</title></channel></rss>"

        with closing(sqlite3.connect(host.base / "site/db.sqlite3")) as database:
            database.executescript(f"INSERT OR REPLACE INTO hosting_siteaccess VALUES (1, {int(private)})")
        assert host.run() == 0
        asked.clear()
        queue = Queue({"open": 0, "oldest_seconds": 0, "silent_seconds": 0})
        options: Any = {"disk": host.base, "published": host.report}
        report = status.collect(host.store, queue, get=get, sleep=lambda _: None, **options)
        return {"down": report["sites"]["down"], "broken": report["feeds"]["broken"]}

    fine = {"down": "", "broken": ""}
    feed = "/show/feed/podcast/mp3/rss.xml"
    assert (look(private=False), asked) == (fine, ["/", feed])
    assert (look(private=True), asked) == (fine, ["/health/"])
    broken.add("/health/")
    assert look(private=True) == {"down": "1: site", "broken": ""}
    # As strict as before for the public: a site whose pages or feeds are away is not saved by /health/.
    broken.symmetric_difference_update({"/health/", feed})
    assert look(private=False) == {"down": "", "broken": "1: site"}
    broken.add("/")
    assert look(private=False) == {"down": "1: site", "broken": ""}
