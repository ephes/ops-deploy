"""cast_tenants: the report for the monitoring names what is wrong, once for all sites."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, ClassVar

import pytest

from ops_deploy.services.cast_tenants import agent, backup, cli, status
from tests.test_cast_tenants import settings, tenant

AUDIO = "https://{slug}.staging.example.org/media/a.mp3"
ITEM = f'<item><enclosure url="{AUDIO}"/></item>'
FEED = "<rss><channel><title>Podcast</title>{item}</channel></rss>"


class Web:
    """The sites as the public sees them: all fine unless something is ``broken``."""

    def __init__(self) -> None:
        self.broken: dict[str, bytes | None] = {}
        self.asked: list[str] = []

    def __call__(self, url: str, headers: dict[str, str]) -> bytes:
        self.asked.append(url)
        if url in self.broken:
            answer = self.broken[url]
            if answer is None:
                raise OSError("no answer")
            return answer
        slug = url.split("/")[2].split(".")[0]
        return FEED.format(item=ITEM.format(slug=slug)).encode() if url.endswith(".xml") else b"x"


class Queue(agent.Api):
    def __init__(self, *answers: Any) -> None:
        super().__init__("https://example.org", "token")
        self.answers = list(answers)

    def queue(self) -> dict[str, Any]:
        answer = self.answers.pop(0)
        if answer is None:
            raise agent.ApiError("no answer")
        return dict(answer)


IDLE = {"open": 0, "oldest_seconds": 0, "silent_seconds": 0}


@pytest.fixture
def store(tmp_path: Path) -> cli.Store:
    (tmp_path / "tenants").mkdir()
    (tmp_path / "config.json").write_text(settings().model_dump_json())
    return cli.Store(tmp_path)


def add(store: cli.Store, *slugs: str) -> None:
    for slug in slugs:
        store.save(tenant(slug=slug, applied="x"))


def collect(
    store: cli.Store,
    web: Web,
    queue: agent.Api | None = None,
    sleeps: list[float] | None = None,
    podcasts: dict[str, list[str] | None] | None = None,
) -> Any:
    sleep = ([] if sleeps is None else sleeps).append
    published = store.root / "publish.json"
    if podcasts is None:
        podcasts = {tenant.slug: ["show"] for tenant in store.all()}
    published.write_text(json.dumps({"finished": int(time.time()), "late": [], "podcasts": podcasts}))
    return status.collect(store, queue or Queue(IDLE), get=web, sleep=sleep, disk=store.root, published=published)


def feed_of(slug: str, podcast: str = "show") -> str:
    return f"https://{slug}.staging.example.org/{podcast}/feed/podcast/mp3/rss.xml"


def test_everything_fine_is_empty(store: cli.Store) -> None:
    add(store, "one", "two")
    store.save(tenant(slug="unfinished"))
    sleeps: list[float] = []
    report = collect(store, Web(), sleeps=sleeps)
    assert report["sites"] == {"total": 2, "suspended": 0, "down": ""}
    assert report["feeds"]["broken"] == report["orders"]["stuck"] == ""
    assert report["backup"] == {"old": "", "incomplete": ""}
    assert 0 < report["disk"]["used_percent"] <= 100
    assert sleeps == []


def test_fifty_dead_sites_are_one_short_entry(store: cli.Store) -> None:
    add(store, *(f"site-{number:02}" for number in range(50)))
    web = Web()
    web.broken = {f"https://site-{number:02}.staging.example.org/": None for number in range(50)}
    report = collect(store, web)
    assert report["sites"]["down"].startswith("50: site-00, site-01, ")
    assert report["sites"]["down"].endswith(" and 40 more")
    assert len(report["sites"]["down"]) < 200  # what the check keeps of a value
    assert report["feeds"]["broken"] == ""  # not reported twice


def test_a_site_that_answers_again_is_not_reported(store: cli.Store) -> None:
    add(store, "one", "two")
    web = Web()
    web.broken["https://one.staging.example.org/"] = None
    report = status.collect(store, Queue(IDLE), get=web, sleep=lambda _: web.broken.clear(), disk=store.root)
    assert report["sites"]["down"] == ""
    assert web.asked.count("https://two.staging.example.org/") == 1


@pytest.mark.parametrize(
    "feed",
    [
        None,
        b"",
        b"<html></html>",
        b"<rss><channel>",
        b"<rss><channel></channel></rss>",
        FEED.format(item="<item></item>").encode(),
        FEED.format(item="<item></item>" + ITEM.format(slug="one")).encode(),  # only an older one has audio
        FEED.format(item="<item><enclosure/></item>").encode(),
        b'<?xml version="1.0" encoding="no-such-code"?><rss/>',
        b"redirect",
    ],
)
def test_a_broken_feed(store: cli.Store, feed: bytes | None) -> None:
    add(store, "one", "two")
    web = Web()
    web.broken[feed_of("one")] = feed
    assert collect(store, web)["feeds"]["broken"] == "1: one"


def test_only_the_podcasts_that_a_site_has_are_looked_at(store: cli.Store) -> None:
    add(store, "blog", "renamed", "two", "unknown", "resumed")
    web = Web()
    # Nothing is at the address of a new site's podcast any more.
    web.broken = {feed_of(slug): None for slug in ("blog", "renamed", "two", "unknown", "resumed")}
    # "resumed" was suspended when the list was made.
    podcasts = {"blog": [], "renamed": ["gespräche"], "two": ["erster", "zweiter"], "unknown": None}
    report = collect(store, web, podcasts=podcasts)
    assert report["feeds"]["broken"] == "1: unknown"
    assert feed_of("renamed", "gespr%C3%A4che") in web.asked

    web.broken[feed_of("two", "zweiter")] = b""
    assert collect(store, web, podcasts=podcasts)["feeds"]["broken"] == "2: two, unknown"
    web.broken["https://blog.staging.example.org/"] = None
    assert collect(store, web, podcasts=podcasts)["sites"]["down"] == "1: blog"


class Site(BaseHTTPRequestHandler):
    asked: ClassVar[list[str]] = []

    def do_GET(self) -> None:
        self.asked.append(self.path)
        self.send_response(302 if self.path == "/leads-elsewhere" else 500 if self.path == "/broken" else 200)
        self.send_header("Location", "/internal")
        self.end_headers()
        self.wfile.write(b"x")

    def log_message(self, format: str, *args: Any) -> None:
        pass


def test_redirects_are_not_followed() -> None:
    with HTTPServer(("127.0.0.1", 0), Site) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        origin = f"http://127.0.0.1:{server.server_port}"
        assert status.fetch(f"{origin}/", {}) == b"x"
        assert status.fetch(f"{origin}/leads-elsewhere", {}) == b"redirect"
        with pytest.raises(OSError, match="500"):
            status.fetch(f"{origin}/broken", {})
        server.shutdown()
    assert "/internal" not in Site.asked


@pytest.mark.parametrize("answer", [None, b"", status.REDIRECT])
def test_audio_that_does_not_arrive_breaks_the_feed(store: cli.Store, answer: bytes | None) -> None:
    add(store, "one")
    web = Web()
    web.broken[AUDIO.format(slug="one")] = answer
    assert collect(store, web)["feeds"]["broken"] == "1: one"


def test_a_new_podcast_and_media_elsewhere_are_fine(store: cli.Store) -> None:
    add(store, "one", "two")
    web = Web()
    web.broken[feed_of("one")] = FEED.format(item="").encode()
    elsewhere = '<item><enclosure url="http://127.0.0.1/a.mp3"/></item>'
    web.broken[feed_of("two")] = FEED.format(item=elsewhere).encode()
    assert collect(store, web)["feeds"]["broken"] == ""
    assert "http://127.0.0.1/a.mp3" not in web.asked


@pytest.mark.parametrize(
    ("answers", "stuck"),
    [
        ([{"open": 3, "oldest_seconds": 3000, "silent_seconds": 60}], ""),  # behind a long import
        ([{"open": 1, "oldest_seconds": 2400, "silent_seconds": 2400}], "1 open, oldest 40 minutes"),
        ([{"open": 1, "oldest_seconds": 30000, "silent_seconds": 5}], "1 open, oldest 500 minutes"),
        ([None, IDLE], ""),
        ([None, None], "the management site does not answer"),
    ],
)
def test_orders(store: cli.Store, answers: list[Any], stuck: str) -> None:
    text = collect(store, Web(), Queue(*answers))["orders"]["stuck"]
    assert text.startswith(stuck)
    assert bool(text) == bool(stuck)


def test_old_backups(store: cli.Store) -> None:
    add(store, "fresh", "old", "brand-new")
    now = int(time.time())
    # The copies are an hour apart. After two failed ones the last good one is not yet too old.
    state = {"fresh": now - 2 * 3600 - 1800, "old": now - 3 * 3600 - 60, "gone": 0}
    (store.root / backup.STATE).write_text(json.dumps(state))
    assert collect(store, Web())["backup"]["old"] == "1: old"


def test_the_report_replaces_the_old_one(store: cli.Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(status, "collect", lambda store, api: {"sites": {}})
    path = tmp_path / "status.json"
    path.write_text("old")
    status.write_status(store, Queue(IDLE), path)
    assert json.loads(path.read_text()) == {"sites": {}}
    assert path.stat().st_mode & 0o777 == 0o644
