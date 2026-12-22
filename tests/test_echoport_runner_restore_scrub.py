"""The production-DB runners scrub the restored data before the staging site starts.

``RESTORE_SCRUB_UNIT`` (django_site ``restore_scrub``) is started after the
switch to the restored database and before the site; a failed scrub fails the
restore and the old database goes back before the site starts again
(``test_echoport_runner_postgres_restore.py`` runs that against PostgreSQL).
On the host the site's units also require the scrub unit, so every
later start scrubs first (systemd; not simulated here). The scripts
are rendered from the fixture's values
(``tests/fixtures/echoport_runner/inputs.json``) with the remote commands
recorded instead of run.
"""

from __future__ import annotations

import shlex
import subprocess
import types
import warnings
from pathlib import Path
from typing import Any

import pytest

from ops_deploy.services._echoport_runner.render import render_runner
from tests.echoport_runner_data import INPUTS

CHECKSUM = "0" * 64
RUNNERS = {
    "homepage-production-db-backup": ("homepage", "homepage.dump", "homepage-restore-scrub.service"),
    "python-podcast-production-db-backup": (
        "python-podcast",
        "python-podcast.dump",
        "python-podcast-restore-scrub.service",
    ),
}


class Run:
    def __init__(self, name: str, base: Path, inputs: dict[str, Any] | None = None) -> None:
        spec = INPUTS[name]
        module: Any = types.ModuleType(name.replace("-", "_") + "_scrub_test")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            source = render_runner(spec["template"], inputs if inputs is not None else spec["inputs"])
            exec(compile(source, spec["template"], "exec"), module.__dict__)
        self.service, dump_name, self.scrub_unit = RUNNERS[name]
        self.remote: list[str] = []
        self.steps: list[tuple[str, str]] = []
        self.fail_on: set[str] = set()
        work = base / "work"
        work.mkdir()

        def fake_run(cmd: Any, *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if isinstance(cmd, list):  # mc cp <src> <dest>
                Path(cmd[-1]).write_bytes(b"archive")
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd.startswith("ssh "):
                remote = shlex.split(cmd)[-1]
                self.remote.append(remote)
                failed = any(marker in remote for marker in self.fail_on)
                out = "loaded" if "LoadState" in remote else ""
                return subprocess.CompletedProcess(cmd, 1 if failed else 0, out, "refused" if failed else "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        def extract(tarball: Path, extract_dir: Path, **kwargs: Any) -> None:
            (extract_dir / "database").mkdir(parents=True)
            (extract_dir / "database" / dump_name).write_bytes(b"dump")

        module.subprocess = types.SimpleNamespace(
            run=fake_run, CalledProcessError=subprocess.CalledProcessError, CompletedProcess=subprocess.CompletedProcess
        )
        module.open_run_dir = lambda prefix, label: Path(work)
        module.calculate_sha256 = lambda path: CHECKSUM
        module.safe_extract_tarball = extract
        module.emit_step = lambda step, state, message="": self.steps.append((step, state))
        module.emit_result = lambda **kwargs: None
        module.RESTORE_LOCK_DIR = str(base)
        module.finish_stdout = lambda *args, **kwargs: None
        self.module = module

    def restore(self) -> int:
        result: int = self.module.restore("backups", "t/key.tar.gz", CHECKSUM)
        return result

    def starts(self) -> list[str]:
        return [cmd.split()[-1] for cmd in self.remote if cmd.startswith("systemctl start ")]


@pytest.mark.parametrize("name", sorted(RUNNERS))
def test_scrub_runs_after_the_switch_and_before_the_site_starts(name: str, tmp_path: Path) -> None:
    run = Run(name, tmp_path)
    assert run.restore() == 0
    switch_index = run.remote.index(f"systemctl start {run.service}-restore-switch.service")
    scrub_index = run.remote.index(f"systemctl start {run.scrub_unit}")
    start_index = next(i for i, c in enumerate(run.remote) if c.startswith(f"systemctl start {run.service}.service"))
    assert switch_index < scrub_index < start_index
    assert ("scrub_restored_data", "success") in run.steps


@pytest.mark.parametrize("name", sorted(RUNNERS))
def test_a_failing_scrub_never_serves_the_restored_data(name: str, tmp_path: Path) -> None:
    run = Run(name, tmp_path)
    run.fail_on = {run.scrub_unit}
    assert run.restore() == 1
    assert run.starts()[:4] == [
        f"{run.service}-restore-switch.service",
        run.scrub_unit,
        f"{run.service}-restore-switch-back.service",
        f"{run.service}.service",
    ]
    assert ("scrub_restored_data", "failure") in run.steps
    assert ("rollback", "success") in run.steps


@pytest.mark.parametrize("name", sorted(RUNNERS))
def test_a_failing_pg_restore_does_not_touch_the_site(name: str, tmp_path: Path) -> None:
    run = Run(name, tmp_path)
    run.fail_on = {"pg_restore"}
    assert run.restore() == 1
    assert not any(c.startswith(("systemctl start", "systemctl stop")) for c in run.remote)


@pytest.mark.parametrize("name", sorted(RUNNERS))
def test_a_failure_before_the_switch_restarts_the_site(name: str, tmp_path: Path) -> None:
    run = Run(name, tmp_path)
    run.fail_on = {"systemctl stop " + run.service + "-db-worker"}  # stopping the second unit fails
    assert run.restore() == 1
    assert run.starts() == [f"{run.service}.service", f"{run.service}-db-worker"]


@pytest.mark.parametrize("name", sorted(RUNNERS))
def test_without_a_scrub_unit_the_restore_is_unchanged(name: str, tmp_path: Path) -> None:
    inputs = {k: v for k, v in INPUTS[name]["inputs"].items() if not k.endswith("_restore_scrub_unit")}
    run = Run(name, tmp_path, inputs)
    assert run.restore() == 0
    assert not any("restore-scrub" in c for c in run.remote)
