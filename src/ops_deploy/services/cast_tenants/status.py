"""``cast-tenants status``: one small report about all sites, read by the monitoring.

Each part is a text that is empty while everything is fine, and otherwise names what is
wrong, so fifty broken sites are one entry. New sites are in it by their record:

- ``sites.down``: the start page does not answer over the public address. That of a private site refuses strangers, so
  there it is ``/health/``. Suspended sites are never in it; ``sites.suspended`` counts them;
- ``feeds.broken``: the site answers, but the feed of one of its podcasts or the newest audio in it does not. Which
  podcasts a site has, ``cast-tenants publish`` finds out every minute; one with only a blog and a private site have
  none;
- ``orders.stuck``: the management site has orders, and nothing happens with them;
- ``backup.old``: sites whose last good copy is too old;
- ``backup.incomplete``: sites that have lost a file since yesterday, although a page still needs it;
- ``schedule.late``: sites whose episodes with a date did not go online, or nobody looks at the dates any more;
- ``transcripts.late``: sites whose ordered transcripts do not go on, or nobody looks at the orders any more;
- ``conversions.late``: sites whose photos or videos wait for hours, or nobody looks at them any more;
- ``disk.used_percent`` of the file system with all sites.
"""

from __future__ import annotations

import contextlib
import json
import shutil
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ElementTree
from collections.abc import Callable, Collection, Iterable
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ops_deploy.services.cast_tenants import backup, conversions, publish, site, transcripts
from ops_deploy.services.cast_tenants.agent import Api, ApiError, NoRedirect
from ops_deploy.services.cast_tenants.config import HostSettings, Tenant

REPORT = Path("/var/lib/cast-tenants-status/status.json")
FEED = "/{}/feed/podcast/mp3/rss.xml"
# Of a new site. When its database does not tell, it is looked for, so that this trouble hides no broken feed.
PODCASTS = ("show",)
MAX_FEED = 32 * 1024 * 1024
TIMEOUT = 15
AGAIN_SECONDS = 20
NAMES = 10
REDIRECT = b"redirect"
# A new copy every hour. After two failures in a row the next one has to arrive on time.
BACKUP_MAX_AGE = 3 * 3600
# Long enough for a message and a look. An earlier backup has the file; what nobody brings back must not hide the
# next trouble for ever.
LOST_FILES_AGE = 24 * 3600
# The agent repeats its last step every five minutes, also while an import is at one long file.
SILENT_MAX = 30 * 60
ORDER_MAX_AGE = 6 * 3600
# It looks every minute.
PUBLISH_MAX_AGE = 15 * 60

Fetch = Callable[[str, dict[str, str]], bytes]


def fetch(url: str, headers: dict[str, str]) -> bytes:
    """The answer; a redirect counts as one and is not followed, because it could lead into our own network."""

    request = urllib.request.Request(url, headers={"User-Agent": "cast-tenants-status", **headers})
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=TIMEOUT) as answer:
            return bytes(answer.read(MAX_FEED))
    except urllib.error.HTTPError as error:
        error.close()
        if 300 <= error.code < 400:
            return REDIRECT
        raise


def _answers(url: str, get: Fetch, headers: dict[str, str] | None = None) -> bytes | None:
    try:
        return get(url, headers or {})
    except (OSError, ValueError, HTTPException):  # URLError and HTTPError are OSErrors
        return None


def feed_works(origin: str, podcast: str, get: Fetch) -> bool:
    """A podcast with a title whose newest episode, if there is one, has audio that arrives."""

    feed = _answers(origin + FEED.format(quote(podcast, safe="")), get)
    try:
        channel = ElementTree.fromstring(feed or b"").find("channel")
    except (ElementTree.ParseError, LookupError, ValueError):  # also an encoding that does not exist
        return False
    if channel is None or not channel.findtext("title"):
        return False
    newest = channel.find("item")
    if newest is None:
        return True  # a new podcast has no episode
    audio = newest.find("enclosure")
    url = "" if audio is None else audio.get("url") or ""
    if not url.startswith(("https://", "http://")):
        return False
    # Media in a bucket have another host; what a feed says must not lead this request elsewhere.
    return not url.startswith(f"{origin}/") or _answers(url, get, {"Range": "bytes=0-0"}) not in {None, b"", REDIRECT}


def check_site(origin: str, podcasts: Iterable[str] | None, get: Fetch, *, private: bool = False) -> str:
    """``down``, ``feed`` or nothing."""

    if not _answers(f"{origin}/health/" if private else f"{origin}/", get):
        return "down"
    expected = PODCASTS if podcasts is None else podcasts
    return "" if all(feed_works(origin, podcast, get) for podcast in expected) else "feed"


def check_sites(
    tenants: list[Tenant],
    settings: HostSettings,
    podcasts: dict[str, list[str] | None],
    private: Collection[str],
    get: Fetch,
    sleep: Callable[[float], None],
) -> dict[str, str]:
    """What is wrong with which site, after a second look at those that did not answer."""

    def check(tenant: Tenant) -> str:
        closed = tenant.slug in private
        return check_site(tenant.url(settings), podcasts.get(tenant.slug, ()), get, private=closed)

    found: dict[str, str] = {}
    with ThreadPoolExecutor(8) as pool:
        for attempt in range(2):
            again = [tenant for tenant in tenants if attempt == 0 or found.get(tenant.slug)]
            if attempt and again:
                sleep(AGAIN_SECONDS)  # a deploy restarts sites one after the other
            found.update(zip([tenant.slug for tenant in again], pool.map(check, again), strict=True))
    return found


def names(slugs: Iterable[str]) -> str:
    """``3: a, b, c``, or nothing."""

    found = sorted(slugs)
    if not found:
        return ""
    more = f" and {len(found) - NAMES} more" if len(found) > NAMES else ""
    return f"{len(found)}: {', '.join(found[:NAMES])}{more}"


def orders(api: Api, sleep: Callable[[float], None]) -> str:
    for attempt in range(2):
        with contextlib.suppress(ApiError):
            queue = api.queue()
            break
        if attempt == 0:
            sleep(AGAIN_SECONDS)
    else:
        return "the management site does not answer"
    waiting, silent = int(queue.get("open") or 0), int(queue.get("silent_seconds") or 0)
    oldest = int(queue.get("oldest_seconds") or 0)
    if waiting and (silent > SILENT_MAX or oldest > ORDER_MAX_AGE):
        return f"{waiting} open, oldest {oldest // 60} minutes, no sign for {silent // 60} minutes"
    return ""


def old_copies(tenants: list[Tenant], state: dict[str, int], now: float) -> list[str]:
    """Sites without a recent copy. One that is new is in ``state`` from the next snapshot on."""

    slugs = {tenant.slug for tenant in tenants}
    return [slug for slug, when in state.items() if slug in slugs and now - when > BACKUP_MAX_AGE]


def incomplete_copies(tenants: list[Tenant], missing: dict[str, dict[str, int]], now: float) -> list[str]:
    return [t.slug for t in tenants if any(now - since < LOST_FILES_AGE for since in missing.get(t.slug, {}).values())]


def podcasts_of(report: Path) -> dict[str, list[str] | None]:
    """The names of the podcasts of each site; ``None`` if ``cast-tenants publish`` could not find them out.

    A site that it has not asked yet is missing, because it is new or was suspended. Its feeds have to wait a minute.
    """

    try:
        return dict(json.loads(report.read_text()).get("podcasts", {}))
    except (OSError, ValueError):
        return {}


def private_sites(report: Path) -> list[str]:
    """As of the last minute. One that was closed since is reported at most once, which the monitoring forgives."""

    try:
        return list(json.loads(report.read_text()).get("private", []))
    except (OSError, ValueError):
        return []


def late(report: Path, now: float, what: str = "the dates") -> str:
    """Sites that did not get what was due, or that the command with this report does not run every minute."""

    try:
        last = json.loads(report.read_text())
    except (OSError, ValueError):
        return f"nobody has looked at {what} yet"
    if now - last["finished"] > PUBLISH_MAX_AGE:
        return f"nobody has looked at {what} for {int(now - last['finished']) // 60} minutes"
    return names(last["late"])


def collect(
    store: Any,
    api: Api,
    *,
    get: Fetch = fetch,
    sleep: Callable[[float], None] = time.sleep,
    disk: Path = Path(site.SRV),
    published: Path = publish.REPORT,
    transcribed: Path = transcripts.REPORT,
    converted: Path = conversions.REPORT,
) -> dict[str, Any]:
    settings: HostSettings = store.settings()
    tenants = [tenant for tenant in store.all() if tenant.applied]
    is_open = [tenant for tenant in tenants if not tenant.suspended]
    found = check_sites(is_open, settings, podcasts_of(published), private_sites(published), get, sleep)
    # Not those that were removed or suspended meanwhile.
    present = {slug: store.load(slug) for slug, problem in found.items() if problem}
    found = {slug: found[slug] for slug, tenant in present.items() if tenant is not None and not tenant.suspended}
    usage, now = shutil.disk_usage(disk), time.time()
    return {
        "sites": {
            "total": len(tenants),
            "suspended": sum(tenant.suspended for tenant in tenants),
            "down": names(slug for slug, problem in found.items() if problem == "down"),
        },
        "feeds": {"broken": names(slug for slug, problem in found.items() if problem == "feed")},
        "orders": {"stuck": orders(api, sleep)},
        "backup": {
            "old": names(old_copies(tenants, backup.read_state(store.root), now)),
            "incomplete": names(incomplete_copies(tenants, backup.read_missing(store.root), now)),
        },
        "schedule": {"late": late(published, now)},
        "transcripts": {"late": late(transcribed, now, "the transcripts")},
        "conversions": {"late": late(converted, now, "the photos and videos")},
        "disk": {"used_percent": round(100 * usage.used / (usage.used + usage.free)), "free_gb": usage.free // 10**9},
    }


def write_status(store: Any, api: Api, path: Path = REPORT) -> None:
    text = json.dumps(collect(store, api), indent=2) + "\n"
    temporary = path.with_suffix(".new")
    temporary.write_text(text)
    temporary.chmod(0o644)
    temporary.replace(path)
