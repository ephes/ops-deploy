"""Delve's rendered restore runner, using local SQLite and a recorded systemctl."""

from __future__ import annotations

import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest

from tests.test_echoport_runner_fresh_install import Restore, prunable


def write_db(path: Path, value: str) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE state (value TEXT)")
        db.execute("INSERT INTO state VALUES (?)", (value,))


def read_db(path: Path) -> str:
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        (value,) = db.execute("SELECT value FROM state").fetchone()
        return str(value)


@pytest.fixture
def delve(tmp_path: Path) -> Restore:
    case = Restore("delve-backup", tmp_path)
    r = case.runner
    r.DATA_DIR = str(tmp_path / "live")
    Path(r.DATA_DIR).mkdir()
    r.DB_PATH = str(Path(r.DATA_DIR) / "delve.sqlite")
    r.CONFIG_FILE = str(tmp_path / "delve.env")
    r.SYSTEMD_UNIT = str(tmp_path / "delve.service")
    r.TRAEFIK_CONFIG = str(tmp_path / "delve.yml")
    write_db(Path(r.DB_PATH), "original")
    for path in (r.CONFIG_FILE, r.SYSTEMD_UNIT, r.TRAEFIK_CONFIG):
        Path(path).write_text("original")
    r.validate_config_paths = lambda action: None
    r.run_health_check = lambda: None
    # Only Delve itself is installed: no discovery collector or timer.
    states = {r.SERVICE_NAME: "active"}
    record = r.run_cmd

    def run_cmd(args: list[str], check: bool = True) -> object:
        if args[:2] in (["systemctl", "start"], ["systemctl", "stop"]):
            states[args[-1]] = "active" if args[1] == "start" else "inactive"
        return record(args, check)

    r.run_cmd = run_cmd
    r.unit_state = lambda unit: states.get(unit, "absent")

    def extract(archive: Path, dest: Path) -> None:
        (dest / "data").mkdir()
        write_db(dest / "data/delve.sqlite", "archive")
        (dest / "config").mkdir()
        (dest / "config/delve.env").write_text("archive")

    r.safe_extract_tarball = extract
    return case


@pytest.fixture(autouse=True)
def keep_signal_handlers() -> Iterator[None]:
    """The runner's final stop ignores SIGINT and SIGTERM for the rest of its process."""
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    yield
    for sig, handler in previous.items():
        signal.signal(sig, handler)


def service_calls(case: Restore) -> list[str]:
    return [cmd[1] for cmd in case.commands if cmd[0] == "systemctl" and cmd[1] in {"start", "stop"}]


@pytest.mark.parametrize("rollback", [False, True])
def test_confirmed_data_is_started_and_snapshot_cleaned(delve: Restore, tmp_path: Path, rollback: bool) -> None:
    if rollback:
        delve.runner.run_health_check = Mock(side_effect=[RuntimeError("unhealthy"), None])
    assert delve.run() == int(rollback)
    expected = "original" if rollback else "archive"
    assert read_db(Path(delve.runner.DB_PATH)) == expected
    assert Path(delve.runner.CONFIG_FILE).read_text() == expected
    assert service_calls(delve) == (["stop", "start"] * (2 if rollback else 1))
    assert list((tmp_path / "work").iterdir()) == []


@pytest.mark.parametrize("failure", ["snapshot", "rollback-copy", "rollback-stop", "interrupt", "disabled"])
def test_failed_copy_or_stop_never_starts_unverified_data(
    delve: Restore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    r = delve.runner
    copy = shutil.copy2

    def copy_file(src: Path, dst: Path | str) -> object:
        if failure == "snapshot" and Path(src) == Path(r.CONFIG_FILE):
            raise OSError("snapshot copy failed")
        if Path(dst) == Path(r.DB_PATH):
            Path(dst).write_bytes(b"partial")
            if failure == "interrupt":
                raise KeyboardInterrupt
            raise OSError("database copy failed")
        return copy(src, dst)

    monkeypatch.setattr(shutil, "copy2", copy_file)
    if failure == "disabled":
        r.ROLLBACK_ON_FAILURE = False
    if failure == "rollback-stop":
        r.stop_service = Mock(side_effect=[None, RuntimeError("unit still active")])
        r.restore_from_safety_snapshot = Mock()
    if failure == "interrupt":
        with pytest.raises(KeyboardInterrupt):
            delve.run()
    else:
        assert delve.run() == 1
    work = tmp_path / "work"
    if failure != "snapshot":
        assert "start" not in service_calls(delve)
    if failure == "snapshot":
        assert list(work.iterdir()) == []
        assert service_calls(delve) == ["stop", "start"]  # quiesced, then resumed on the untouched data
        assert read_db(Path(r.DB_PATH)) == "original"
        return
    if failure == "rollback-stop":
        r.restore_from_safety_snapshot.assert_not_called()
        assert "unit still active" in delve.error()
    (saved,) = work.iterdir()
    assert not saved.name.startswith(prunable(r) + r.RUN_DIR_PREFIXES)
    assert saved.stat().st_mode & 0o777 == 0o700
    assert str(saved) in delve.steps("safety_snapshot")[-1][1]
    if failure != "interrupt":
        assert f"recover manually from {saved}" in delve.error()
    assert read_db(saved / "data/delve.sqlite") == "original"
    for name in ("config/delve.env", "system/delve.service", "system/delve.yml"):
        assert (saved / name).read_text() == "original"


def test_failed_health_check_stops_even_after_rollback_start(delve: Restore, tmp_path: Path) -> None:
    delve.runner.run_health_check = Mock(side_effect=RuntimeError("unhealthy"))
    assert delve.run() == 1
    assert service_calls(delve) == ["stop", "start", "stop", "start", "stop"]
    (saved,) = (tmp_path / "work").iterdir()
    assert str(saved) in delve.error()


def test_interrupt_during_final_stop_reports_manual_recovery(
    delve: Restore, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    r = delve.runner
    r.run_health_check = Mock(side_effect=KeyboardInterrupt)
    r.stop_service = Mock(side_effect=[None, KeyboardInterrupt()])
    with pytest.raises(KeyboardInterrupt):
        delve.run()
    (saved,) = (tmp_path / "work").iterdir()
    stderr = capsys.readouterr().err
    assert "Manual stop required" in stderr
    assert str(saved) in stderr
    assert read_db(saved / "data/delve.sqlite") == "original"


# Stands in for systemctl: the signals a Ctrl-C or a process-group SIGTERM would send.
SIGNALED_CHILD = (
    "import os, signal; [os.kill(os.getpid(), s) for s in (signal.SIGTERM, signal.SIGINT)]; print('stopped')"
)


def test_signals_end_a_restore_but_not_its_final_cleanup(delve: Restore, capsys: pytest.CaptureFixture[str]) -> None:
    r = delve.runner
    with pytest.raises(KeyboardInterrupt):
        r.interrupt_restore(signal.SIGTERM, None)
    stops = 0

    def stop() -> None:
        nonlocal stops
        stops += 1
        if stops == 3:  # the final stop: neither signal may interrupt it or systemctl
            for sig in (signal.SIGTERM, signal.SIGINT):
                # The runner is single-threaded; pytest may not be, so target this thread.
                signal.pthread_kill(threading.get_ident(), sig)
            child = subprocess.run([sys.executable, "-c", SIGNALED_CHILD], capture_output=True, text=True, check=False)
            assert (child.returncode, child.stdout) == (0, "stopped\n")

    r.run_health_check = Mock(side_effect=RuntimeError("unhealthy"))  # restore and rollback
    r.stop_service = stop
    previous = {sig: signal.signal(sig, r.interrupt_restore) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        assert delve.run() == 1
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    assert stops == 3
    assert "Manual stop required" not in capsys.readouterr().err
    assert "rollback failed: unhealthy" in delve.error()


def test_failed_publish_keeps_an_existing_recovery_directory(delve: Restore, tmp_path: Path) -> None:
    r = delve.runner
    work = tmp_path / "work"
    run_dir: Path = work / (r._LOCKED_PREFIX + "delve_restore_reused")
    earlier = work / f"delve-recovery-{run_dir.name}"
    (earlier / "data").mkdir(parents=True)
    (earlier / "data/delve.sqlite").write_text("earlier run")

    def create_run_dir(prefix: str) -> Path:
        run_dir.mkdir(mode=0o700)
        return run_dir

    r.create_run_dir = create_run_dir
    assert delve.run() == 1
    assert service_calls(delve) == ["stop", "start"]  # nothing replaced: Delve resumed
    assert (earlier / "data/delve.sqlite").read_text() == "earlier run"
    assert read_db(Path(r.DB_PATH)) == "original"
    assert sorted(work.iterdir()) == [earlier]
