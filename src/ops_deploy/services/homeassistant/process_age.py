"""Restart a Home Assistant process that predates the packages in its virtualenv.

A deploy restarts Home Assistant when this run changes its packages. A run that
stopped after installing them (a failed check_config, a lost connection) left
the old process running against new files on disk, and the next run found no
package change and never restarted it: the old process served frontend asset
names that no longer existed and lazily imported new integration modules. The
probe runs at registration, before this run changes anything, so a dry run
lists the restart too.
"""

from __future__ import annotations

import base64
import json
import shlex
from collections.abc import Callable
from importlib.resources import files as resources

from paramiko import SSHException
from pyinfra import host
from pyinfra.api import DeployError, StringCommand

from ops_deploy.helpers.probes import StdinLines

from .runtime_config import HomeAssistantRuntimeConfig
from .transport import run_protected_command


def running_process_stale(cfg: HomeAssistantRuntimeConfig) -> bool:
    """True when the unit's main process started before the newest installed distribution."""
    source = resources("ops_deploy.services.homeassistant").joinpath("files/process_age.py").read_bytes()
    launcher = f"import base64;exec(compile(base64.b64decode({base64.b64encode(source).decode()!r}),'<ha-age>','exec'))"
    request = {"service": cfg.service_name, "virtualenv": cfg.virtualenv_path}
    try:
        success, output = run_protected_command(
            host,
            StringCommand(shlex.join([cfg.security.system_python, "-I", "-B", "-c", launcher])),
            _stdin=StdinLines(json.dumps(request)),
            _get_pty=False,
            _timeout=90,
        )
    except (OSError, SSHException):
        raise DeployError("Home Assistant process age inspection failed") from None
    try:
        value = json.loads(str(output.stdout))
        if not success or value.get("success") is not True or type(value.get("stale")) is not bool:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise DeployError("Home Assistant process age inspection failed") from None
    return value["stale"] is True


def stale_restart(cfg: HomeAssistantRuntimeConfig) -> Callable[[], bool] | None:
    """A restart trigger for the pending Home Assistant handlers, or None when current."""
    return (lambda: True) if running_process_stale(cfg) else None
