"""``cast-tenants publish``: what customers gave a date goes online, or offline, when the date has come.

``cast-tenants-publish.timer`` starts it every minute for all finished sites, so a new site is in the next run
and nothing has to be set up for it. Wagtail publishes everything whose date has passed: after an outage of the
timer or of the host the next run makes up for it.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from ops_deploy.services.cast_tenants import site
from ops_deploy.services.cast_tenants.config import HostSettings, Tenant

DUE = Path(__file__).parent / "files" / "schedule_due.py"
# For the monitoring: when the last run ended, and the sites whose dates it could not keep.
REPORT = Path("/run/cast-tenants-publish.json")


def something_due(tenant: Tenant, settings: HostSettings) -> bool:
    """Asked as the site's account. In doubt yes: loading Django for nothing only costs time."""

    command = ["timeout", "60", "runuser", "-u", tenant.user, "--", "env", "-i", "LANG=C.UTF-8"]
    command += [f"{site.release_dir(settings)}/.venv/bin/python", "-I", "-c", DUE.read_text()]
    result = subprocess.run([*command, f"{site.home(tenant)}/db.sqlite3"], stdout=subprocess.PIPE, text=True, cwd="/")
    return result.stdout.strip() != "nothing"


def publish_site(tenant: Tenant, settings: HostSettings) -> None:
    # ``timeout`` ends all processes of the command, so none is left when the lock is released.
    command = site.manage_command(tenant, settings, "publish_scheduled")
    subprocess.run(["timeout", "--kill-after=10", "600", "sh", "-c", command], check=True)


def publish(store: Any, host_lock: Callable[[], AbstractContextManager[None]], *, report: Path = REPORT) -> int:
    """Every site with something due; a site that fails does not stop the others."""

    late = []
    for slug in [tenant.slug for tenant in store.all()]:
        # Nobody updates, restores or removes a site meanwhile: a removal fails while its account has a process.
        # An import may go on.
        with host_lock():
            tenant, settings = store.load(slug), store.settings()
            # A suspended site publishes nothing. What becomes due meanwhile is in the first run after it is resumed.
            if tenant is None or tenant.suspended or not tenant.applied or not something_due(tenant, settings):
                continue
            try:
                if tenant.applied != settings.digest:
                    raise RuntimeError("it waits for its update")
                publish_site(tenant, settings)
            except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                print(f"cast-tenants: {slug} not published: {type(error).__name__}: {error}", file=sys.stderr)
                late.append(slug)
            else:
                print(f"cast-tenants: {slug} published what was due", file=sys.stderr)
    store.write(report, json.dumps({"finished": int(time.time()), "late": late}) + "\n")
    return 1 if late else 0
