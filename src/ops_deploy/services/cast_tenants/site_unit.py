"""``manage.py`` commands of a site that take long: in a unit of their own, with the progress they report."""

from __future__ import annotations

import contextlib
import json
import re
import subprocess
from collections.abc import Callable, Sequence
from typing import Any

from ops_deploy.services.cast_tenants import site
from ops_deploy.services.cast_tenants.config import HostSettings, Tenant


def unit_command(tenant: Tenant, settings: HostSettings, *arguments: str, writable: str = "") -> list[str]:
    """The release's Python with these arguments: account, environment, limits and sandbox are those of the site.

    ``writable``: one directory more that it may write to, besides the home of the site.
    """

    properties = [f"--property={name}={value}" for name, value in site.unit_properties(tenant, settings)]
    if writable:
        properties.append(f"--property=ReadWritePaths={writable}")
    unit = ["systemd-run", "--quiet", "--pipe", "--wait", "--collect", "--expand-environment=no"]
    unit += [f"--unit={tenant.import_unit}", *properties]
    return [*unit, f"{site.release_dir(settings)}/.venv/bin/python", *arguments]


def run_unit_command(command: Sequence[str], unit: str, handle: Callable[[str], None], text: str = "") -> int:
    """Run it with ``text`` on standard input, hand on every line of its output and return its status.

    However this ends, the unit is gone afterwards.
    """

    def stop_unit() -> None:
        subprocess.run(["systemctl", "stop", f"{unit}.service"], check=False, stderr=subprocess.DEVNULL)

    stop_unit()  # an earlier one whose caller is gone
    try:
        with subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, errors="replace"
        ) as process:
            assert process.stdin is not None
            assert process.stdout is not None
            with contextlib.suppress(BrokenPipeError), process.stdin:
                process.stdin.write(text)
            for line in process.stdout:
                handle(line)
    finally:
        stop_unit()
    return process.returncode


def progress_line(line: str) -> dict[str, Any] | None:
    """A line of ``--progress-json``, or nothing when it is none."""

    try:
        data = json.loads(line)
    except ValueError:
        return None
    if not isinstance(data, dict) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,49}", str(data.get("name", ""))):
        return None
    return data if data.get("state") in {"running", "ok", "failed"} else None


def as_step(data: dict[str, Any]) -> dict[str, Any]:
    """What the management site knows of such a line."""

    return {key: data[key] for key in ("name", "state", "message", "current", "total") if data.get(key) is not None}
