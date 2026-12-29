"""Graphyard restore recovery through the rendered runner, with local command doubles."""

from __future__ import annotations

import stat
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from unittest.mock import Mock

import pytest

from tests.test_echoport_runner_fresh_install import load_runner


class Restore:
    def __init__(self, base: Path) -> None:
        r = self.runner = load_runner("graphyard-backup")
        self.work = base / "graphyard-restore-test"
        self.work.mkdir(mode=0o700)
        self.active = {r.AGENT_SERVICE, r.WEB_SERVICE}
        self.restarting: set[str] = set()
        self.fail_stop = False
        self.fail_influx: set[str] = set()
        self.writes: list[tuple[str, str]] = []
        r.create_run_dir = lambda prefix: self.work
        r.create_recovery_dir = lambda: Path(tempfile.mkdtemp(prefix="graphyard-recovery-", dir=base))
        self.start_during_snapshot = False
        self.during_snapshot: Callable[[], None] | None = None
        self.activations: dict[str, int] = {}
        for name in (
            "validate_config_paths",
            "ensure_binaries",
            "assert_influx_container_running",
            "download_from_minio",
            "verify_checksum_manifest",
            "validate_archive",
            "disk_space_precheck",
            "validate_graphyard_agent_once",
            "run_health_check",
        ):
            setattr(r, name, Mock())
        r.safe_extract_tarball = lambda *args: []
        r.calculate_sha256 = lambda path: "sum"
        r.emit_result = Mock()
        r.run_cmd = self.command
        r.create_safety_snapshot = self.snapshot
        r.run_influx_restore = self.influx
        r.restore_sqlite_from_stage = lambda stage, *args: self.writes.append(("sqlite", stage.name))
        r.restore_config_from_stage = lambda stage: self.writes.append(("config", stage.name))

    def command(self, args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
        program, action, *rest = args
        assert program == "systemctl"
        unit = rest[-1]
        if action in {"show", "is-active"}:
            state = "active" if unit in self.active else "inactive"
            if unit in self.restarting:
                state = "activating"
            if "--property=ActiveEnterTimestampMonotonic" in args:
                since = self.activations.get(unit, 0)
                return subprocess.CompletedProcess(
                    args, 0, f"ActiveState={state}\nActiveEnterTimestampMonotonic={since}\n", ""
                )
            return subprocess.CompletedProcess(args, 0, state, "")
        if action == "stop":
            if self.fail_stop and unit == self.runner.WEB_SERVICE:
                raise RuntimeError("web stop failed")
            self.active.discard(unit)
            self.restarting.discard(unit)
        else:
            assert action == "start"
            self.active.add(unit)
            self.activations[unit] = self.activations.get(unit, 0) + 1
        return subprocess.CompletedProcess(args, 0, "", "")

    def snapshot(self, path: Path) -> None:
        assert not self.active
        for name in ("influx", "sqlite", "config"):
            (path / name).write_text(name)
        if self.start_during_snapshot:
            self.active.add(self.runner.AGENT_SERVICE)  # an operator or timer started it
        if self.during_snapshot:
            self.during_snapshot()

    def influx(self, path: Path, label: str) -> None:
        assert not self.active
        assert not self.restarting
        self.writes.append(("influx", label))
        if label in self.fail_influx:
            raise RuntimeError(f"{label} influx failed")

    def failure(self, failpoint: str = "") -> str:
        env = {"ECHOPORT_KEY": "key", "ECHOPORT_CHECKSUM": "sum", "GRAPHYARD_RESTORE_FAILPOINT": failpoint}
        assert self.runner.restore_flow(env) == 1
        result = self.runner.emit_result.call_args.kwargs
        assert result["success"] is False
        assert not self.work.exists()
        return str(result["error"])


@pytest.mark.parametrize("agent_active", [True, False])
def test_second_stop_failure_restores_original_units(tmp_path: Path, agent_active: bool) -> None:
    run = Restore(tmp_path)
    if not agent_active:
        run.active.remove(run.runner.AGENT_SERVICE)
    initial = run.active.copy()
    run.fail_stop = True
    assert "web stop failed" in run.failure()
    assert run.active == initial
    assert not run.writes


@pytest.mark.parametrize("influx_raised", [True, False])
def test_failed_takeover_rolls_back_even_an_unconfirmed_influx_write(tmp_path: Path, influx_raised: bool) -> None:
    run = Restore(tmp_path)
    run.active.remove(run.runner.WEB_SERVICE)
    if influx_raised:
        run.fail_influx.add("restore")
    assert "rollback executed" in run.failure("after_restore_influx")
    assert run.writes == [("influx", "restore"), ("influx", "rollback")]
    assert run.active == {run.runner.AGENT_SERVICE}
    assert not list(tmp_path.iterdir())


def test_failed_rollback_retains_private_inputs_and_reports_outstanding_work(tmp_path: Path) -> None:
    run = Restore(tmp_path)
    run.fail_influx.add("rollback")
    message = run.failure("after_restore_sqlite")
    (recovery,) = tmp_path.iterdir()
    assert str(recovery) in message
    assert "after_restore_sqlite" in message
    assert "rollback influx failed" in message
    assert "unresolved: influx, sqlite;" in message
    assert stat.S_IMODE(recovery.stat().st_mode) == 0o700
    assert not recovery.name.startswith(tuple(run.runner._LOCKED_PREFIX + p for p in run.runner.RUN_DIR_PREFIXES))
    assert all((recovery / name).read_text() == name for name in ("influx", "sqlite", "config"))
    assert not run.active


def test_rollback_stops_a_unit_awaiting_automatic_restart(tmp_path: Path) -> None:
    run = Restore(tmp_path)
    unit = run.runner.WEB_SERVICE

    def start_web() -> None:
        if run.runner.start_graphyard_web.call_count == 1:
            run.restarting.add(unit)
            raise RuntimeError("web start failed")
        run.runner.start_service(unit)

    run.runner.start_graphyard_web = Mock(side_effect=start_web)
    message = run.failure()
    assert "web start failed (rollback executed)" in message
    assert not run.restarting
    assert run.active == {unit, run.runner.AGENT_SERVICE}
    assert [component for component, _ in run.writes] == ["influx", "sqlite", "config"] * 2
    assert not list(tmp_path.iterdir())


def test_writer_started_during_the_snapshot_stops_before_any_write(tmp_path: Path) -> None:
    run = Restore(tmp_path)
    run.active.remove(run.runner.AGENT_SERVICE)
    run.start_during_snapshot = True
    assert "changed state during the safety snapshot" in run.failure()
    assert not run.writes
    assert run.runner.WEB_SERVICE in run.active
    assert not list(tmp_path.iterdir())


def test_writer_that_ran_and_stopped_during_the_snapshot_stops_the_restore(tmp_path: Path) -> None:
    run = Restore(tmp_path)
    agent = run.runner.AGENT_SERVICE

    def run_briefly() -> None:
        run.command(["systemctl", "start", agent])
        run.command(["systemctl", "stop", agent])

    run.during_snapshot = run_briefly
    assert "changed state during the safety snapshot" in run.failure()
    assert not run.writes


def test_interrupt_before_the_first_write_restarts_the_units(tmp_path: Path) -> None:
    run = Restore(tmp_path)
    initial = run.active.copy()

    def interrupt() -> None:
        raise KeyboardInterrupt

    run.during_snapshot = interrupt
    with pytest.raises(KeyboardInterrupt):
        run.runner.restore_flow({"ECHOPORT_KEY": "key", "ECHOPORT_CHECKSUM": "sum"})
    assert run.active == initial
    assert not run.writes


def test_interrupt_after_a_write_leaves_the_units_down(tmp_path: Path) -> None:
    run = Restore(tmp_path)

    def start_then_interrupt() -> None:
        run.runner.start_service(run.runner.WEB_SERVICE)
        raise KeyboardInterrupt

    run.runner.start_graphyard_web = Mock(side_effect=start_then_interrupt)
    with pytest.raises(KeyboardInterrupt):
        run.runner.restore_flow({"ECHOPORT_KEY": "key", "ECHOPORT_CHECKSUM": "sum"})
    assert not run.active
    (recovery,) = tmp_path.glob("graphyard-recovery-*")
    assert (recovery / "influx").read_text() == "influx"


@pytest.mark.parametrize("phase", ["data", "services"])
def test_interrupt_during_the_rollback_keeps_the_interrupt_handling(tmp_path: Path, phase: str) -> None:
    run = Restore(tmp_path)
    initial = run.active.copy()
    web = run.runner.WEB_SERVICE

    def rollback_influx(path: Path, label: str) -> None:
        run.writes.append(("influx", label))
        if label == "rollback" and phase == "data":
            run.runner.start_service(web)  # a unit came up meanwhile
            raise KeyboardInterrupt

    def start_web() -> None:
        run.runner.start_service(web)
        if run.runner.start_graphyard_web.call_count == 2 and phase == "services":
            raise KeyboardInterrupt
        if run.runner.start_graphyard_web.call_count == 1:
            raise RuntimeError("web start failed")

    run.runner.run_influx_restore = rollback_influx
    run.runner.start_graphyard_web = Mock(side_effect=start_web)
    with pytest.raises(KeyboardInterrupt):
        run.runner.restore_flow({"ECHOPORT_KEY": "key", "ECHOPORT_CHECKSUM": "sum"})
    if phase == "data":
        # Part of the data is still the restored archive: units stay down.
        assert not run.active
    else:
        # Every component is back to the original: the original units run again.
        assert run.active == initial
    (recovery,) = tmp_path.glob("graphyard-recovery-*")
    assert (recovery / "influx").read_text() == "influx"


def test_interrupt_right_after_a_successful_rollback_keeps_the_snapshot(tmp_path: Path) -> None:
    run = Restore(tmp_path)
    run.runner.CLEANUP_SAFETY_SNAPSHOT = True
    emit = run.runner.emit_step

    def interrupt_on_rollback_success(name: str, state: str, message: str = "") -> None:
        emit(name, state, message)
        if (name, state) == ("rollback", "success") and message == "Rollback completed":
            raise KeyboardInterrupt

    run.runner.emit_step = interrupt_on_rollback_success
    with pytest.raises(KeyboardInterrupt):
        run.runner.restore_flow(
            {"ECHOPORT_KEY": "key", "ECHOPORT_CHECKSUM": "sum", "GRAPHYARD_RESTORE_FAILPOINT": "after_restore_config"}
        )
    (recovery,) = tmp_path.glob("graphyard-recovery-*")
    assert (recovery / "influx").read_text() == "influx"


def test_interrupt_while_reporting_a_failed_rollback_stops_the_units(tmp_path: Path) -> None:
    run = Restore(tmp_path)
    web = run.runner.WEB_SERVICE
    command = run.command
    stop_failures = [1]

    def flaky_stop(args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
        if args[1] == "stop" and args[-1] == web and run.runner.start_graphyard_web.call_count and stop_failures:
            stop_failures.pop()
            raise RuntimeError("web stop failed")
        return command(args, check)

    emit = run.runner.emit_step

    def interrupt_on_rollback_failure(name: str, state: str, message: str = "") -> None:
        emit(name, state, message)
        if (name, state) == ("rollback", "failure"):
            raise KeyboardInterrupt

    run.runner.run_cmd = flaky_stop
    run.runner.start_graphyard_web = Mock(side_effect=lambda: run.runner.start_service(web))
    run.runner.run_health_check = Mock(side_effect=RuntimeError("health failed"))
    run.runner.emit_step = interrupt_on_rollback_failure
    with pytest.raises(KeyboardInterrupt):
        run.runner.restore_flow({"ECHOPORT_KEY": "key", "ECHOPORT_CHECKSUM": "sum"})
    assert not run.active
    (recovery,) = tmp_path.glob("graphyard-recovery-*")
    assert (recovery / "influx").read_text() == "influx"
