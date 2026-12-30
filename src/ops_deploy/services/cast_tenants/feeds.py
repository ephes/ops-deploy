"""The published feeds of the podcasts of each site, for ``cast-tenants report``.

The customer can rename the page of a podcast, and an import may bring another name along. So the site itself says where
its feeds are, with ``manage.py feed_addresses`` of cast_hosting: only what everybody can read, and nothing before the
first episode. That takes some seconds of a processor for each site, so it is asked again only after its database has
changed.
"""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ops_deploy.services.cast_tenants import site
from ops_deploy.services.cast_tenants.config import HostSettings, Tenant

COMMAND = "hosting/management/commands/feed_addresses.py"
# Below /etc/cast-tenants: the last answer of each site.
STATE = "feeds.json"
# What one report spends on questions. The other sites get their turn with the next ones.
SECONDS = 120
# The answer comes from the account of the site.
MAX_ANSWER = 64 * 1024
MAX_FEEDS = 20
MAX_TITLE, MAX_URL = 200, 500

Feeds = list[dict[str, str]]


def mark(tenant: Tenant, settings: HostSettings) -> str:
    """Another one after every change of the site's database, and with another release; empty without a database."""

    database = Path(site.home(tenant)) / "db.sqlite3"
    found = [settings.release]
    try:
        # Changes are in the second file until SQLite moves them into the first one. Empty it says nothing.
        for path in (database, database.with_name("db.sqlite3-wal")):
            if path == database or path.exists():
                stat = path.lstat()
                found += [f"{stat.st_ino}-{stat.st_size}-{stat.st_mtime_ns}"] if stat.st_size else []
    except OSError:
        return ""
    return " ".join(found)


def ask(tenant: Tenant, settings: HostSettings) -> Feeds | None:
    """The podcasts with their feed for the apps, asked as the site's account; None without a proper answer."""

    command = site.manage_command(tenant, settings, "feed_addresses")
    command = f"({command}) | head -c {MAX_ANSWER}"
    result = subprocess.run(
        ["timeout", "--kill-after=10", "60", "sh", "-c", command], stdout=subprocess.PIPE, text=True, errors="replace"
    )
    try:
        # Without an episode a podcast has no feed yet.
        shows = [show for show in json.loads(result.stdout) if show["kind"] == "podcast" and show["feeds"]]
        # The first one is for the apps and the directories.
        found = [{"title": str(show["title"])[:MAX_TITLE], "url": str(show["feeds"][0])} for show in shows[:MAX_FEEDS]]
    except (ValueError, TypeError, KeyError, IndexError):
        return None
    return [feed for feed in found if len(feed["url"]) <= MAX_URL]


def look(store: Any, ask: Callable[[Tenant], Feeds | None]) -> dict[str, Feeds]:
    """The feeds of all sites that said something, those whose turn was the longest ago first."""

    settings: HostSettings = store.settings()
    path = store.root / STATE
    before: dict[str, dict[str, Any]] = json.loads(path.read_text()) if path.exists() else {}
    tenants = [tenant for tenant in store.all() if tenant.applied and not tenant.check_copy]
    known = {tenant.slug: before[tenant.slug] for tenant in tenants if tenant.slug in before}
    if Path(site.release_dir(settings), COMMAND).exists():
        end = time.monotonic() + SECONDS
        for tenant in sorted(tenants, key=lambda tenant: known.get(tenant.slug, {}).get("asked", 0)):
            unfinished = tenant.applied != settings.digest or tenant.suspended or tenant.restored
            # Before the question, so that a change meanwhile is noticed the next time.
            present = "" if unfinished else mark(tenant, settings)
            if not present or known.get(tenant.slug, {}).get("mark") == present:
                continue
            if time.monotonic() > end:
                break
            feeds = ask(tenant)
            # Without an answer the former one counts, and the others come first the next time.
            news = {} if feeds is None else {"mark": present, "feeds": feeds}
            known[tenant.slug] = {**known.get(tenant.slug, {}), "asked": time.time(), **news}
    if known != before:
        store.write(path, json.dumps(known, indent=2) + "\n")
    return {slug: found["feeds"] for slug, found in known.items() if "feeds" in found}
