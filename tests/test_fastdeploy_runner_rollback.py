"""Exercise the rendered Echoport restore with local trees and systemd/Postgres doubles."""

from __future__ import annotations

import json
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests.test_echoport_runner_fresh_install import CHECKSUM, RESTORE_ENV, load_runner


class Database:
    """The runner's PostgresSwitch, with the database contents as a string."""

    live, kept, had_old = "fastdeploy", "fastdeploy_pre_restore_1", True

    def __init__(self, restore: Restore, new: str) -> None:
        self.restore, self.new, self.old = restore, new, restore.db

    def switch(self) -> None:
        if self.restore.fault == "interrupted switch":
            raise KeyboardInterrupt
        self.restore.db = self.new

    def put_back(self) -> None:
        if self.restore.fault == "db rename":
            raise RuntimeError("rename interrupted")
        self.restore.db = self.old

    def discard_new(self) -> None:
        pass


class Restore:
    def __init__(self, base: Path, fault: str) -> None:
        self.base = base
        self.fault = fault
        self.events: list[dict[str, Any]] = []
        self.state = {"web": "active", "worker": "active", "idle": "inactive"}
        self.rollback = False
        self.starts: dict[str, int] = {}
        self.runner = r = load_runner("fastdeploy-backup")
        r.WRITER_SERVICES = list(self.state)
        r.create_run_dir = lambda prefix: Path(tempfile.mkdtemp(prefix=prefix, dir=base))
        r.create_recovery_dir = lambda: Path(tempfile.mkdtemp(prefix="fd-recovery-", dir=base))
        for setting in ("SERVICES_PATH", "RUNNER_ROOT", "ENV_FILE", "TRAEFIK_CONFIG_PATH", "SYSTEMD_UNIT_PATH"):
            setattr(r, setting, str(base / setting))
        r.INCLUDE_WORKSPACE = False
        r.SUDOERS_GLOB = str(base / "no-sudoers-*")
        for path in (Path(r.SERVICES_PATH), Path(r.RUNNER_ROOT)):
            path.mkdir()
            (path / "value").write_text("original")
        Path(r.ENV_FILE).write_text("original")
        self.live = Path(r.SERVICES_PATH) / "value"
        self.db = "original"
        r._emit = self.events.append
        r.validate_config_paths = r.ensure_binaries = lambda: None
        r.disk_space_precheck = r.verify_checksum_manifest = lambda *args: None
        r.calculate_sha256 = lambda path: CHECKSUM
        r.safe_extract_tarball = self.extract
        r.run_cmd = self.command
        r.rsync_dir = lambda src, dst, **kwargs: shutil.copytree(src, dst, dirs_exist_ok=True)
        copy = r.create_safety_snapshot
        r.create_safety_snapshot = lambda path: self.copy(copy, path)
        r.load_new_database = lambda path: Database(self, path.read_text())
        r.run_health_check = self.health

    def extract(self, archive: Path, stage: Path) -> list[str]:
        for name in ("database/fastdeploy.dump", "services/value", "deploy_runners/value", "config/fastdeploy.env"):
            (stage / name).parent.mkdir()
            (stage / name).write_text("replacement")
        (stage / "manifest.json").write_text("{}")
        (stage / "manifest.sha256").touch()
        return []

    def copy(self, copy: Callable[[Path], Path], path: Path) -> Path:
        assert set(self.state.values()) == {"inactive"}
        copy(path)
        if self.fault == "incomplete snapshot":
            (path / "config/fastdeploy.env").unlink()
        if self.fault == "reactivated writer":
            self.state["web"] = "active"  # started by systemd or an operator meanwhile
        if self.fault == "writer crashed during snapshot":
            self.state["worker"] = "failed"  # it ran (and wrote) during the copy
        if self.fault == "writer ran and stopped during snapshot":
            self.command(["systemctl", "start", "idle"])  # a timer ran it meanwhile
            self.command(["systemctl", "stop", "idle"])
        if self.fault == "interrupted snapshot":
            raise KeyboardInterrupt
        return path

    def health(self) -> None:
        if self.fault == "interrupted health check":
            raise KeyboardInterrupt
        self.rollback = True
        if self.fault == "crashed writer":
            self.state["worker"] = "failed"
        if self.fault == "missing rollback file":
            (self.snapshot / "config/fastdeploy.env").unlink()
        raise RuntimeError("health check failed")

    @property
    def snapshot(self) -> Path:
        (snapshot,) = self.base.glob("fd-recovery-*")
        return snapshot

    def command(self, args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
        output = ""
        if args[:2] == [self.runner.MC_PATH, "cp"]:
            Path(args[-1]).touch()
        elif args[0] == "systemctl":
            action, service = args[1], args[-1]
            if action == "show" and "--value" in args:
                output = self.state[service]
            elif action == "show":
                since = self.starts.get(service, 0)
                output = f"ActiveState={self.state[service]}\nInactiveExitTimestampMonotonic={since}\n"
            elif action == "stop":
                if service == "worker" and self.fault == ("rollback stop" if self.rollback else "initial stop"):
                    raise RuntimeError("worker stop failed")
                if self.state[service] == "failed":
                    return subprocess.CompletedProcess(args, 0, "", "")
                if not (self.rollback and service == "worker" and self.fault == "still active"):
                    self.state[service] = "inactive"
            elif action == "reset-failed":
                assert self.state[service] == "failed"
                self.state[service] = "inactive"
            elif action == "daemon-reload":
                pass
            else:
                assert action == "start"
                self.state[service] = "active"
                self.starts[service] = self.starts.get(service, 0) + 1
        else:
            assert args[0] == "chown"
        return subprocess.CompletedProcess(args, 0, output, "")

    def run(self) -> str:
        assert self.runner.restore(dict(RESTORE_ENV)) == 1
        (result,) = [event for event in self.events if event.get("name") == "result"]
        assert result["state"] == "failure"
        return str(json.loads(result["message"].removeprefix("ECHOPORT_RESULT:"))["error"])


@pytest.mark.parametrize("fault", ["rollback stop", "still active", "missing rollback file", "db rename"])
def test_failed_rollback_retains_snapshot_and_reports_progress(tmp_path: Path, fault: str) -> None:
    restore = Restore(tmp_path, fault)
    error = restore.run()
    assert "health check failed; rollback failed:" in error
    assert str(restore.snapshot) in error
    assert stat.S_IMODE(restore.snapshot.stat().st_mode) == 0o700
    assert not list(tmp_path.glob("fd-restore-*"))
    assert (restore.snapshot / "services/value").read_text() == "original"
    assert (restore.snapshot / "deploy_runners/value").read_text() == "original"
    assert "the old database is fastdeploy_pre_restore_1 if that exists, else fastdeploy" in error
    if fault != "missing rollback file":
        assert (restore.snapshot / "config/fastdeploy.env").read_text() == "original"
    if fault == "db rename":
        assert "rename interrupted; files=restored; database=incomplete" in error
        assert restore.live.read_text() == "original"
        assert restore.db == "replacement"
        assert set(restore.state.values()) == {"inactive"}
    else:
        assert "files=untouched; database=untouched" in error
        assert restore.live.read_text() == restore.db == "replacement"
        assert restore.state["web"] == "inactive"
        if fault == "rollback stop":
            assert "worker stop failed" in error
            assert "'web': 'stop completed'" in error


@pytest.mark.parametrize(
    "fault",
    [
        "initial stop",
        "incomplete snapshot",
        "reactivated writer",
        "writer crashed during snapshot",
        "writer ran and stopped during snapshot",
        "successful rollback",
        "crashed writer",
    ],
)
def test_original_state_recovered(tmp_path: Path, fault: str) -> None:
    restore = Restore(tmp_path, fault)
    error = restore.run()
    assert restore.live.read_text() == restore.db == "original"
    assert restore.state == {"web": "active", "worker": "active", "idle": "inactive"}
    assert not list(tmp_path.glob("fd-recovery-*"))
    if fault in ("successful rollback", "crashed writer"):
        assert "rollback completed: files=restored; database=restored" in error
    elif fault == "writer ran and stopped during snapshot":
        assert "idle started and stopped again during the safety snapshot" in error
    else:
        assert "files=untouched; database=untouched" in error


def test_disabled_rollback_reports_writer_state(tmp_path: Path) -> None:
    restore = Restore(tmp_path, "health")
    restore.runner.ROLLBACK_ON_FAILURE = False
    error = restore.run()
    assert "rollback failed: automatic rollback disabled" in error
    assert "files=restored; database=restored; writers=" in error
    assert str(restore.snapshot) in error


def test_interrupted_restore_keeps_the_snapshot(tmp_path: Path) -> None:
    restore = Restore(tmp_path, "interrupted switch")
    with pytest.raises(KeyboardInterrupt):
        restore.runner.restore(dict(RESTORE_ENV))
    assert (restore.snapshot / "services/value").read_text() == "original"
    assert restore.db == "original"
    assert set(restore.state.values()) == {"inactive"}


def test_interrupt_before_any_data_change_restarts_writers(tmp_path: Path) -> None:
    restore = Restore(tmp_path, "interrupted snapshot")
    with pytest.raises(KeyboardInterrupt):
        restore.runner.restore(dict(RESTORE_ENV))
    assert restore.state == {"web": "active", "worker": "active", "idle": "inactive"}
    assert restore.live.read_text() == restore.db == "original"


def test_interrupt_after_the_writers_restarted_stops_them(tmp_path: Path) -> None:
    restore = Restore(tmp_path, "interrupted health check")
    with pytest.raises(KeyboardInterrupt):
        restore.runner.restore(dict(RESTORE_ENV))
    assert set(restore.state.values()) == {"inactive"}
    assert restore.live.read_text() == restore.db == "replacement"
    assert (restore.snapshot / "config/fastdeploy.env").read_text() == "original"


@pytest.mark.parametrize(
    ("fault", "step", "moment"),
    [
        ("health", "error", "failure"),
        ("health", "rollback", "running"),
        ("health", "rollback", "success"),
        ("rollback stop", "rollback", "failure"),
    ],
)
def test_interrupted_failure_handling_stops_the_writers_and_keeps_the_snapshot(
    tmp_path: Path, fault: str, step: str, moment: str
) -> None:
    # Until the rollback stops them, the writers run on the rejected replacement.
    restore = Restore(tmp_path, fault)
    command = restore.command
    stop_failures = [1]

    def flaky_stop(args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
        if fault == "rollback stop" and args[:2] == ["systemctl", "stop"] and restore.rollback:
            if args[-1] == "worker" and stop_failures:
                stop_failures.pop()  # a transient failure: the interrupt handler's stop works
                raise RuntimeError("worker stop failed")
            restore.state[args[-1]] = "inactive"
            return subprocess.CompletedProcess(args, 0, "", "")
        return command(args, check)

    def emit(event: dict[str, Any]) -> None:
        restore.events.append(event)
        if event.get("name") == step and event.get("state") == moment:
            raise KeyboardInterrupt

    restore.runner.run_cmd = flaky_stop

    restore.runner._emit = emit
    assert restore.runner.CLEANUP_SAFETY_SNAPSHOT
    with pytest.raises(KeyboardInterrupt):
        restore.runner.restore(dict(RESTORE_ENV))
    assert set(restore.state.values()) == {"inactive"}
    assert (restore.snapshot / "config/fastdeploy.env").read_text() == "original"
