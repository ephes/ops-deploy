"""``cast-tenants conversions``: Mediahelm makes the sizes of photos and converts videos, never the web server.

An upload only writes lines into the site's database; ``manage.py run_conversions`` of cast_hosting does the rest and
ends when nothing is due soon (its ``docs/deployment.md``, "Photos and videos"). ``cast-tenants-conversions.timer``
asks all sites three times a minute whether something is due and starts a unit for each that has,
``cast-conversions-<slug>``. So a site at rest costs no memory and sends nothing.

Unlike a run for transcripts the unit does not hold the lock of its site: a photo does not wait for the end of a long
import, and an order not for the end of a video. Instead whatever suspends, removes, updates or restores a site stops
the unit first; django-cast goes on where it was. Units start under the lock of the host only, so none starts
meanwhile.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ops_deploy.services.cast_tenants import site
from ops_deploy.services.cast_tenants.config import HostSettings, Tenant

DUE = Path(__file__).parent / "files" / "conversions_due.py"
# For the monitoring, like that of the transcripts. ``open`` is for the next look: the oldest order of each site that
# is not converted, and since when it could have been.
REPORT = Path("/run/cast-tenants-conversions.json")
UNIT = "cast-conversions-"
# Seconds; the command itself begins nothing new after five minutes.
RUN_LIMIT = 900
# A stop lets the present task end, which django-cast limits to 20 seconds.
STOP_LIMIT = 30
# Not from the memory of the website: it sends files in pieces and opens no photo.
MEMORY_MAX = "512M"
# Runs at the same time; each loads the whole site.
AT_ONCE = 4
# Seconds that something may be due while nothing works on the site.
LATE = 1800
# Seconds that an order may wait for Mediahelm. The computers that convert may be off for a while.
OPEN_TOO_LONG = 6 * 3600


@dataclass(frozen=True)
class Need:
    # Unix seconds, None for nothing.
    due: float | None
    oldest: float | None


def available(settings: HostSettings) -> bool:
    """Without access to Mediahelm, and in a release from before the command, there is nothing to look for."""

    command = Path(site.release_dir(settings), "hosting/management/commands/run_conversions.py")
    return settings.mediahelm is not None and command.exists()


def may_work(tenant: Tenant, settings: HostSettings) -> bool:
    """Not on a suspended or unfinished site or one that waits for its update.

    But for a copy to look at: it has a number and so a key of its own, and orders only the photos that somebody looks
    at. Without this the web server would have to scale them.
    """

    unfinished = bool(tenant.importing or tenant.replacing or tenant.restored)
    return available(settings) and not tenant.suspended and not unfinished and tenant.applied == settings.digest


def ask(tenant: Tenant, settings: HostSettings) -> Need | None:
    """What the site's database says, asked as the site's account; None if it gives no answer."""

    command = ["timeout", "60", "runuser", "-u", tenant.user, "--", "env", "-i", "LANG=C.UTF-8"]
    command += [f"{site.release_dir(settings)}/.venv/bin/python", "-I", "-c", DUE.read_text()]
    command += [f"{site.home(tenant)}/db.sqlite3"]
    result = subprocess.run(command, stdout=subprocess.PIPE, text=True, cwd="/")
    try:
        answer = json.loads(result.stdout)
        due, oldest = (None if answer[name] is None else float(answer[name]) for name in ("due", "oldest"))
        return Need(due, oldest)
    except (ValueError, TypeError, KeyError):
        return None


def units_at_work() -> set[str]:
    command = ["systemctl", "list-units", "--plain", "--no-legend", "--full", "--type=service"]
    command += ["--state=active,activating,deactivating,reloading", f"{UNIT}*"]
    lines = subprocess.run(command, stdout=subprocess.PIPE, text=True, check=True).stdout.splitlines()
    return {line.split()[0].removesuffix(".service") for line in lines if line.strip()}


def start_conversions_unit(tenant: Tenant, settings: HostSettings) -> None:
    """One run of the site's command with the account, the environment and the sandbox of the site."""

    properties = {
        **dict(site.unit_properties(tenant, settings)),
        "MemoryMax": MEMORY_MAX,
        # The website comes first.
        "Nice": "10",
        "CPUWeight": "20",
        "RuntimeMaxSec": str(RUN_LIMIT),
        "TimeoutStopSec": str(STOP_LIMIT),
        # What the command says itself, but not a line of systemd for every start and end.
        "SyslogLevel": "notice",
        "LogLevelMax": "notice",
    }
    command = ["systemd-run", "--quiet", "--no-block", "--collect", "--expand-environment=no"]
    command += [
        f"--unit={tenant.conversions_unit}",
        f"--description=Podcast hosting: photos and videos of {tenant.slug}",
    ]
    command += [f"--property={name}={value}" for name, value in properties.items()]
    command += [f"{site.release_dir(settings)}/.venv/bin/python", "manage.py", "run_conversions"]
    subprocess.run(command, check=True)


def before(report: Path) -> tuple[set[str], dict[str, list[float]]]:
    try:
        last = json.loads(report.read_text())
        return set(last["overdue"]), dict(last["open"])
    except (OSError, ValueError, KeyError, TypeError):
        return set(), {}


def look_after_all(store: Any, host_lock: Callable[[], AbstractContextManager[None]], *, report: Path = REPORT) -> int:
    """Start a run for every site that needs one, those that wait the longest first."""

    overdue_before, open_before = before(report)
    overdue: list[str] = []
    still_at_work: list[str] = []
    waiting: list[tuple[float, str]] = []
    is_open: dict[str, list[float]] = {}
    at_work = units_at_work() if available(store.settings()) else set()
    for slug in [tenant.slug for tenant in store.all()]:
        # Nobody removes the site meanwhile: that fails while its account has a process.
        with host_lock():
            tenant, settings = store.load(slug), store.settings()
            if tenant is None or not tenant.applied or tenant.suspended or not available(settings):
                continue
            if not store.has_conversions(tenant):
                continue
            need = ask(tenant, settings)
        now, ready = time.time(), may_work(tenant, settings)
        if need is not None and need.oldest is not None:
            oldest, since = open_before.get(slug, [need.oldest, now])
            # Not since the order: the site may have been suspended, or restored from an old backup.
            is_open[slug] = [need.oldest, since if oldest == need.oldest else now]
        if f"{UNIT}{slug}" in at_work:
            still_at_work += [slug] if slug in overdue_before else []
        elif need is None:
            # A site that waits for its update may not have the tables yet.
            overdue += [slug] if ready else []
        elif need.due is not None and need.due <= now:
            overdue += [slug] if now - need.due > LATE else []
            waiting += [(need.due, slug)] if ready else []
    for _, slug in sorted(waiting)[: max(0, AT_ONCE - len(at_work))]:
        with host_lock():
            tenant, settings = store.load(slug), store.settings()
            if tenant is None or not may_work(tenant, settings):
                continue  # suspended or changed since it was asked
            try:
                start_conversions_unit(tenant, settings)
            except (OSError, subprocess.SubprocessError) as error:
                print(f"cast-tenants: no conversions for {slug}: {type(error).__name__}", file=sys.stderr)
                overdue += [slug] if slug not in overdue else []
    # Once is no trouble: what was due while the site was suspended, for example, is on its way now.
    late = {slug for slug in overdue if slug in overdue_before}
    late |= {slug for slug, (_, since) in is_open.items() if time.time() - since > OPEN_TOO_LONG}
    result = {"finished": int(time.time()), "late": sorted(late), "overdue": overdue + still_at_work, "open": is_open}
    store.write(report, json.dumps(result) + "\n")
    return 0
