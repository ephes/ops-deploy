"""Sites from one parent process (cast_hosting's ``packages/django-shared-parent``).

Every release has a parent of its own, ``cast-parent@<commit>.service``, which runs only while it has sites.
Which sites it has says a directory with one record for each, named after the port.
"""

from __future__ import annotations

import json
import shlex
import subprocess
from pathlib import Path, PurePosixPath

from ops_deploy.services.cast_tenants.config import Tenant

PARENTS = PurePosixPath("/etc/cast-tenants/parents")
# Where every site of a parent sees its own directory.
DATA = PurePosixPath("/srv/cast-tenants/site")
# In each release: the data of an empty site, which the parent warms up with.
TEMPLATE_SITE = "template-site"
UNIT = "cast-parent@"


def record_path(tenant: Tenant, release: str) -> PurePosixPath:
    return PARENTS / release / f"{tenant.port}.json"


def record(tenant: Tenant, *, data: PurePosixPath, env: PurePosixPath) -> str:
    return json.dumps({"user": tenant.user, "data": str(data), "env": str(env)}) + "\n"


def start(release: str) -> str:
    return f"systemctl enable --now {UNIT}{release}.service"


def join(tenant: Tenant, release: str) -> list[str]:
    """The parent opens the port of the site, whose record is written; a running copy of the site ends."""

    unit = f"{UNIT}{release}.service"
    return [
        f"systemctl reload {unit}",
        # The site ends after its running requests. The next visitor wakes it with the present environment.
        f"pkill -TERM --parent $(systemctl show --property=MainPID --value {unit}) --uid {tenant.user} || true",
    ]


def leave(tenant: Tenant, *, but: str = "") -> str:
    """No parent has the site any more, except that of the release ``but``. A parent without sites stops.

    ``systemctl reload`` returns when the site has answered its last visitor. All parents are asked each time,
    so a run that stopped half-way is made good by the next one.
    """

    script = (
        f"for directory in {PARENTS}/*; do "
        'test -d "$directory" || continue; release=${directory##*/}; '
        f'test "$release" = "{but}" && continue; unit={UNIT}$release.service; rm -f "$directory/{tenant.port}.json"; '
        '! systemctl is-active --quiet "$unit" || systemctl reload "$unit" || exit 1; '
        'ls "$directory"/*.json >/dev/null 2>&1 && continue; '
        'systemctl disable --now "$unit" && rmdir "$directory" || exit 1; done'
    )
    return shlex.join(["sh", "-c", script])


def stop(tenant: Tenant) -> None:
    """End the site for as long as nothing sets it up again, whatever a change of its mode has left running.

    A restart of the host does not start it either.
    """

    subprocess.run(leave(tenant), shell=True, check=True)
    unit = f"{tenant.unit}.service"
    done = subprocess.run(["systemctl", "stop", unit], check=False)
    if done.returncode not in (0, 5):  # 5: there is no such unit
        raise RuntimeError(f"{unit} did not stop")
    if done.returncode == 0:
        subprocess.run(["systemctl", "disable", "--quiet", unit], check=True)


def available(release_dir: PurePosixPath) -> bool:
    return Path(release_dir, TEMPLATE_SITE).is_dir()
