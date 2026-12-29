"""``cast-tenants transcripts``: the transcripts that customers order in the CMS are made by Voxhelm.

A click only writes a line into the site's database; ``manage.py run_transcripts`` of cast_hosting does the rest in
short runs (its ``docs/deployment.md``, "Transcripts"). ``cast-tenants-transcripts.timer`` asks all sites every
minute whether there is something to do and starts a unit for each that has, ``cast-transcripts-<slug>``. One that
uploads a long recording holds up no other site.

The unit holds the lock of its site. So an update, an order or a restore waits for the end of an upload and never
cuts it off, and nothing starts while one of them, an import for example, is at work.
"""

from __future__ import annotations

import datetime
import json
import subprocess
import sys
import time
import zoneinfo
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ops_deploy.services.cast_tenants import site
from ops_deploy.services.cast_tenants.agent import COMMAND
from ops_deploy.services.cast_tenants.config import DEFAULT_TIME_ZONE, HostSettings, Tenant
from ops_deploy.services.cast_tenants.site_unit import run_unit_command, unit_command

DUE = Path(__file__).parent / "files" / "transcripts_due.py"
# For the monitoring: when the last look ended, and in ``late`` the sites whose orders stay where they are. ``overdue``
# is for the next look: the sites that were found so once, also while a run that may help is still at work.
REPORT = Path("/run/cast-tenants-transcripts.json")
UNIT = "cast-transcripts-"
IMPORT_UNIT = "cast-import-"
# Seconds; a run that uploads a recording may take long, all others end within a few.
RUN_LIMIT = 1800
# Runs at the same time; each loads the whole site.
AT_ONCE = 4
# Seconds that an order may wait for its next run while nothing works on the site.
LATE = 1800


@dataclass(frozen=True)
class Need:
    # Seconds since there is something to do, None for nothing.
    waits: float | None
    # Handed to Voxhelm today.
    jobs: int


def available(settings: HostSettings) -> bool:
    """Without access to Voxhelm, and in a release from before the command, there is nothing to look for."""

    return settings.voxhelm is not None and Path(site.release_dir(settings), "hosting/transcripts.py").exists()


def may_work(tenant: Tenant, settings: HostSettings) -> bool:
    """Not on a suspended or unfinished site, a copy to look at or one that waits for its update."""

    unfinished = bool(tenant.importing or tenant.replacing or tenant.restored)
    kept_still = tenant.suspended or tenant.check_copy or unfinished
    return available(settings) and not kept_still and tenant.applied == settings.digest


def ask(tenant: Tenant, settings: HostSettings, since: str) -> Need | None:
    """What the site's database says, asked as the site's account; None if it gives no answer."""

    command = ["timeout", "60", "runuser", "-u", tenant.user, "--", "env", "-i", "LANG=C.UTF-8"]
    command += [f"{site.release_dir(settings)}/.venv/bin/python", "-I", "-c", DUE.read_text()]
    command += [f"{site.home(tenant)}/db.sqlite3", since]
    result = subprocess.run(command, stdout=subprocess.PIPE, text=True, cwd="/")
    try:
        answer = json.loads(result.stdout)
        waits, jobs = answer["waits"], int(answer["jobs"])
        return Need(None if waits is None else float(waits), max(0, jobs))
    except (ValueError, TypeError, KeyError):
        return None


def units_at_work() -> set[str]:
    """The runs that go on, and the imports, exports and commands of sites."""

    command = ["systemctl", "list-units", "--plain", "--no-legend", "--full", "--type=service"]
    command += ["--state=active,activating,deactivating,reloading", f"{UNIT}*", f"{IMPORT_UNIT}*"]
    lines = subprocess.run(command, stdout=subprocess.PIPE, text=True, check=True).stdout.splitlines()
    return {line.split()[0].removesuffix(".service") for line in lines if line.strip()}


def start_transcript_unit(slug: str, *, may_start: bool) -> None:
    properties = {
        "Type": "oneshot",
        "TimeoutStartSec": str(RUN_LIMIT),
        "PrivateTmp": "yes",
        # What the command says itself, but not a line of systemd for every start and end.
        "SyslogLevel": "notice",
        "LogLevelMax": "notice",
    }
    command = ["systemd-run", "--quiet", "--no-block", "--collect", f"--unit={UNIT}{slug}"]
    command += [f"--description=Podcast hosting: transcripts of {slug}"]
    command += [f"--property={name}={value}" for name, value in properties.items()]
    command += [*COMMAND, "transcripts", slug, *([] if may_start else ["--no-new"])]
    subprocess.run(command, check=True)


def today() -> str:
    """When the day of the server has begun, as the databases write it (UTC)."""

    now = datetime.datetime.now(zoneinfo.ZoneInfo(DEFAULT_TIME_ZONE))
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.astimezone(datetime.UTC).strftime("%Y-%m-%d %H:%M:%S")


def overdue_before(report: Path) -> set[str]:
    try:
        return set(json.loads(report.read_text())["overdue"])
    except (OSError, ValueError, KeyError, TypeError):
        return set()


def look_after_all(store: Any, host_lock: Callable[[], AbstractContextManager[None]], *, report: Path = REPORT) -> int:
    """Start a run for every site that needs one, those that wait the longest first."""

    overdue: list[str] = []
    before, still_at_work = overdue_before(report), []
    settings: HostSettings = store.settings()
    if settings.voxhelm is not None and available(settings):
        # Before the counting: what a run hands over meanwhile counts twice rather than not at all.
        at_work, since = units_at_work(), today()
        running = sum(unit.startswith(UNIT) for unit in at_work)
        used, waiting = 0, []
        for slug in [tenant.slug for tenant in store.all()]:
            # Nobody removes the site meanwhile: that fails while its account has a process.
            with host_lock():
                tenant, settings = store.load(slug), store.settings()
                # The jobs in a copy are those of the original.
                if tenant is None or not tenant.applied or tenant.check_copy or not available(settings):
                    continue
                need = ask(tenant, settings, since)
            used += need.jobs if need else 0
            if tenant.suspended:
                continue
            if {f"{UNIT}{slug}", f"{IMPORT_UNIT}{slug}"} & at_work:
                # A run may fail after many minutes. Only the look after it can tell.
                still_at_work += [slug] if slug in before else []
                continue
            ready = may_work(tenant, settings)
            if need is None:
                # A site that waits for its update may not have the tables yet.
                overdue += [slug] if ready else []
            elif need.waits is not None:
                overdue += [slug] if need.waits > LATE else []
                waiting += [(need.waits, slug)] if ready else []
        limit = settings.voxhelm.transcripts_per_day_all_sites if settings.voxhelm else 0
        # Each run hands over one at most: cast_hosting lets a site have one job at a time, however many it has ordered.
        free = limit - used - running
        for _, slug in sorted(waiting, reverse=True)[: max(0, AT_ONCE - running)]:
            try:
                start_transcript_unit(slug, may_start=free > 0)
            except (OSError, subprocess.SubprocessError) as error:
                print(f"cast-tenants: no transcripts for {slug}: {type(error).__name__}", file=sys.stderr)
                overdue += [slug] if slug not in overdue else []
            free -= 1
    # Once is no trouble: the order was there while the site was suspended, or something else was at work on it.
    late = [slug for slug in overdue if slug in before]
    result = {"finished": int(time.time()), "late": late, "overdue": overdue + still_at_work}
    store.write(report, json.dumps(result) + "\n")
    return 1 if late else 0


def look_after_site(tenant: Tenant, settings: HostSettings, *, may_start: bool) -> int:
    """One run of the site's command, with its limits and sandbox. The caller has the lock of the site."""

    if not may_work(tenant, settings):
        return 0
    command = unit_command(tenant, settings, "manage.py", "run_transcripts", *([] if may_start else ["--no-new"]))
    status = run_unit_command(command, tenant.import_unit, lambda line: print(line, end="", file=sys.stderr))
    if status:
        print(f"cast-tenants: run_transcripts of {tenant.slug} ended with status {status}", file=sys.stderr)
    return status
