"""Delve's rendered restore runner with real SQLite files and simulated systemd."""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest

from tests.test_echoport_runner_fresh_install import Restore

MAIN = "delve"
COLLECTOR = "delve-discovery-collect.service"
TIMER = "delve-discovery-collect.timer"


def insert(path: Path, value: str) -> None:
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS sample(value)")
        db.execute("INSERT INTO sample VALUES (?)", (value,))
        db.commit()


def values(path: Path) -> list[str]:
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return [row[0] for row in db.execute("SELECT value FROM sample ORDER BY rowid")]


class Delve(Restore):
    def __init__(self, base: Path) -> None:
        super().__init__("delve-backup", base)
        runner = self.runner
        self.live = base / "live.db"
        self.archived = base / "archive.db"
        insert(self.live, "original")
        insert(self.archived, "archive")
        self.states = {MAIN: "active", TIMER: "active", COLLECTOR: "activating"}
        self.refuse_stop = ""
        self.refuse_start = ""
        self.snapshot: list[str] = []
        runner.DATA_DIR = str(base)
        runner.DB_PATH = str(self.live)
        runner.CONFIG_FILE, runner.SYSTEMD_UNIT, runner.TRAEFIK_CONFIG = (
            str(base / p) for p in ("env", "unit", "route")
        )
        runner.validate_config_paths = runner.set_owner_and_mode = Mock()
        runner.run_cmd = self.systemctl
        runner.run_health_check = Mock()
        runner.safe_extract_tarball = self.extract
        snapshot = runner.create_safety_snapshot

        def take_snapshot(dest: Path) -> None:
            assert set(self.states.values()) <= {"inactive", "failed", "absent"}
            snapshot(dest)
            self.snapshot = values(dest / "data" / self.live.name)

        runner.create_safety_snapshot = take_snapshot

    def extract(self, tar: Path, dest: Path) -> None:
        (dest / "data").mkdir()
        if self.archived.exists():
            shutil.copyfile(self.archived, dest / "data" / self.live.name)

    def systemctl(self, args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
        self.commands.append(args)
        assert args[0] == "systemctl"
        unit = args[-1]
        if args[1] == "show":
            if self.states[unit] == "absent":
                return subprocess.CompletedProcess(args, 4, "LoadState=not-found\nActiveState=inactive", "")
            return subprocess.CompletedProcess(args, 0, f"LoadState=loaded\nActiveState={self.states[unit]}", "")
        if args[1] == "stop" and unit != self.refuse_stop:
            if unit == MAIN and self.states[unit] == "active":
                insert(self.live, "last commit")
            if self.states[unit] != "failed":
                self.states[unit] = "inactive"
        if args[1] == "start":
            if unit == self.refuse_start:
                raise RuntimeError(f"start refused for {unit}")
            assert unit != COLLECTOR
            self.states[unit] = "active"
        return subprocess.CompletedProcess(args, 0, "", "")


@pytest.fixture
def delve(tmp_path: Path) -> Delve:
    return Delve(tmp_path)


def test_quiescent_snapshot(delve: Delve) -> None:
    assert delve.run() == 0
    assert delve.snapshot == ["original", "last commit"]
    assert values(delve.live) == ["archive"]
    assert delve.states == {MAIN: "active", TIMER: "active", COLLECTOR: "inactive"}
    assert [cmd[-1] for cmd in delve.commands if cmd[1] == "stop"] == [TIMER, COLLECTOR, MAIN]


@pytest.mark.parametrize("timer", ["absent", "inactive"])
def test_stopped_service_and_optional_collector(delve: Delve, timer: str) -> None:
    delve.states = {MAIN: "inactive", TIMER: timer, COLLECTOR: "absent"}
    assert delve.run() == 0
    assert delve.snapshot == ["original"]
    assert values(delve.live) == ["archive"]
    assert [cmd for cmd in delve.commands if cmd[1] == "start"] == []
    delve.runner.run_health_check.assert_not_called()


@pytest.mark.parametrize("unit", [TIMER, COLLECTOR, MAIN])
def test_unconfirmed_stop_aborts_before_snapshot(delve: Delve, unit: str) -> None:
    delve.refuse_stop = unit
    assert delve.run() == 1
    assert f"Stop not confirmed for {unit}" in delve.error()
    assert not delve.snapshot
    assert values(delve.live) == ["original"]
    assert delve.states[MAIN] == delve.states[TIMER] == "active"


def test_failed_snapshot_resumes_original_units(delve: Delve) -> None:
    delve.runner.create_safety_snapshot = Mock(side_effect=RuntimeError("snapshot failed"))
    assert delve.run() == 1
    assert "snapshot failed" in delve.error()
    assert values(delve.live) == ["original", "last commit"]
    assert delve.states == {MAIN: "active", TIMER: "active", COLLECTOR: "inactive"}


def test_health_failure_rolls_back_last_commit(delve: Delve) -> None:
    delve.runner.run_health_check = Mock(side_effect=[RuntimeError("restore unhealthy"), None])
    assert delve.run() == 1
    assert "rollback executed" in delve.error()
    assert values(delve.live) == ["original", "last commit"]
    assert delve.states == {MAIN: "active", TIMER: "active", COLLECTOR: "inactive"}


@pytest.mark.parametrize("archive", ["missing", "corrupt", "empty"])
def test_archive_db_preflight_before_maintenance(delve: Delve, archive: str) -> None:
    if archive == "missing":
        delve.archived.unlink()
    else:
        delve.archived.write_bytes(b"corrupt" if archive == "corrupt" else b"")
    assert delve.run() == 1
    assert not delve.commands
    assert values(delve.live) == ["original"]


@pytest.mark.parametrize("unit", [MAIN, COLLECTOR, TIMER])
def test_previously_failed_unit_remains_stopped(delve: Delve, unit: str) -> None:
    delve.states[unit] = "failed"
    assert delve.run() == 0
    assert values(delve.live) == ["archive"]
    assert delve.states[unit] == "failed"
    assert ["systemctl", "start", unit] not in delve.commands


@pytest.mark.parametrize("rollback", [True, False])
def test_timer_error_reports_actual_database(delve: Delve, rollback: bool) -> None:
    delve.refuse_start = TIMER
    if rollback:
        delve.runner.run_health_check = Mock(side_effect=[RuntimeError("unhealthy"), None])
    assert delve.run() == 1
    assert f"resuming {TIMER} failed" in delve.error()
    assert ("rollback executed" if rollback else "Data restored") in delve.error()
    assert values(delve.live) == (["original", "last commit"] if rollback else ["archive"])


def test_failed_service_resume_keeps_snapshot_error_and_resumes_timer(delve: Delve) -> None:
    delve.refuse_start = MAIN
    delve.runner.create_safety_snapshot = Mock(side_effect=RuntimeError("snapshot failed"))
    assert delve.run() == 1
    assert "snapshot failed" in delve.error()
    assert "start refused for delve" in delve.error()
    assert delve.states[TIMER] == "active"


def test_interrupt_before_the_first_write_resumes_original_units(delve: Delve) -> None:
    emit = delve.runner.emit_step

    def interrupt_at_restore(name: str, state: str, message: str = "") -> None:
        emit(name, state, message)
        if (name, state) == ("restore_db", "running"):
            raise KeyboardInterrupt

    delve.runner.emit_step = interrupt_at_restore
    with pytest.raises(KeyboardInterrupt):
        delve.run()
    assert values(delve.live) == ["original", "last commit"]
    assert delve.states == {MAIN: "active", TIMER: "active", COLLECTOR: "inactive"}
