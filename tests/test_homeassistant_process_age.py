"""A deploy restarts a Home Assistant process that predates its installed packages.

Regression: a run stopped by check_config after installing 2026.12.2 left the
2026.10.2 process running; the next run saw no package change and skipped the
restart, so the old process served frontend assets that were gone from disk.
"""

from __future__ import annotations

import importlib
import inspect
import json
import os
import subprocess
import sys
from importlib.resources import files as resources
from pathlib import Path

import pytest
from pyinfra.operations import server

from ops_deploy.services.homeassistant import process_age
from ops_deploy.services.homeassistant.runtime_config import HomeAssistantRuntimeConfig
from ops_deploy.testing import run_deploy_fake
from tests import fakehost

module = importlib.import_module("ops_deploy.services.homeassistant.deploy")
SCRIPT = Path(str(resources("ops_deploy.services.homeassistant").joinpath("files/process_age.py")))
BOOT = 1_700_000_000
TICKS = os.sysconf("SC_CLK_TCK")


def probe(tmp_path: Path, *, pid: int, started: float, installed: float | None) -> dict[str, object]:
    proc = tmp_path / "proc"
    (proc / str(pid)).mkdir(parents=True, exist_ok=True)
    (proc / "stat").write_text(f"cpu  1 2 3\nbtime {BOOT}\n")
    start_ticks = int((started - BOOT) * TICKS)
    fields = ["S"] + ["0"] * 18 + [str(start_ticks)] + ["0"] * 10
    (proc / str(pid) / "stat").write_text(f"{pid} (hass worker) " + " ".join(fields) + "\n")
    systemctl = tmp_path / "systemctl"
    systemctl.write_text(f"#!/bin/sh\necho {pid}\n")
    systemctl.chmod(0o755)
    venv = tmp_path / "venv"
    site = venv / "lib" / "python3.14" / "site-packages"
    site.mkdir(parents=True, exist_ok=True)
    if installed is not None:
        for name, mtime in (
            ("aiohttp-3.14.5.dist-info", installed - 3600),
            ("homeassistant-2026.12.2.dist-info", installed),
        ):
            (site / name).mkdir(exist_ok=True)
            os.utime(site / name, (mtime, mtime))
    request = {"service": "homeassistant", "virtualenv": str(venv), "proc": str(proc), "systemctl": str(systemctl)}
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT)], input=json.dumps(request) + "\n", capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    value: dict[str, object] = json.loads(result.stdout)
    return value


def test_process_started_before_newest_install_is_stale(tmp_path: Path) -> None:
    assert probe(tmp_path, pid=2212, started=BOOT + 100, installed=BOOT + 600_000) == {"success": True, "stale": True}


def test_process_started_after_install_is_current(tmp_path: Path) -> None:
    assert probe(tmp_path, pid=2212, started=BOOT + 700_000, installed=BOOT + 600_000)["stale"] is False


def test_stopped_unit_or_missing_virtualenv_is_not_stale(tmp_path: Path) -> None:
    assert probe(tmp_path / "a", pid=0, started=BOOT, installed=BOOT + 600_000)["stale"] is False
    assert probe(tmp_path / "b", pid=2212, started=BOOT + 100, installed=None)["stale"] is False


@pytest.mark.parametrize("stale", [False, True])
def test_installed_packages_with_older_process_restart_once(monkeypatch: pytest.MonkeyPatch, stale: bool) -> None:
    """Packages already installed (no change in this run), process older: restart."""
    monkeypatch.setattr(process_age, "running_process_stale", lambda cfg: stale)
    cfg = HomeAssistantRuntimeConfig(manage_matter_server=False)

    def component() -> None:
        pending = module._PendingHandlers()
        packages = server.shell(name="Owned package install", commands=["printf install"], _if=lambda: False)
        pending.homeassistant.append(packages.did_change)
        if (trigger := process_age.stale_restart(cfg)) is not None:
            pending.homeassistant.append(trigger)
        server.shell(name="Owned next task", commands=["printf next-task"])
        pending.flush(cfg)
        pending.flush(cfg)

    run = run_deploy_fake(component, responses={**fakehost.LINUX, **fakehost.service("homeassistant.service")})
    assert run.succeeded, run.error
    commands = "\n".join(run.executed_commands)
    assert commands.count("restart homeassistant.service") == int(stale)


def test_deploy_queues_the_stale_trigger() -> None:
    source = inspect.getsource(module)
    assert "if (stale := stale_restart(runtime)) is not None:\n        pending.homeassistant.append(stale)" in source
