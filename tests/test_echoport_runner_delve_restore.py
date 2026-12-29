"""Delve's rendered restore runner, using local SQLite and a recorded systemctl."""

from __future__ import annotations

import json
import os
import resource
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from typing import BinaryIO
from unittest.mock import Mock

import pytest

from tests.test_echoport_runner_fresh_install import Restore, load_runner, prunable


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


@pytest.mark.parametrize("outcome", ["rollback", "unlink-error", "replaced"])
def test_rollback_of_a_new_route(delve: Restore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str) -> None:
    r = delve.runner
    env, unit, route = map(Path, (r.CONFIG_FILE, r.SYSTEMD_UNIT, r.TRAEFIK_CONFIG))
    route.unlink()
    extract = r.safe_extract_tarball

    def extract_with_system(archive: Path, dest: Path) -> None:
        extract(archive, dest)
        (dest / "system").mkdir()
        for path in (unit, route):
            (dest / "system" / path.name).write_text("archive")

    def fail_health_check() -> None:
        assert all(path.read_text() == "archive" for path in (env, unit, route))
        if outcome == "replaced":
            other = tmp_path / "replacement"
            other.write_text("external")
            other.replace(route)
        raise RuntimeError("unhealthy")

    def health_check() -> None:
        if not delve.steps("rollback"):
            fail_health_check()
        assert not route.exists()
        assert env.read_text() == unit.read_text() == "original"

    if outcome == "unlink-error":
        unlink = Path.unlink

        def fail_unlink(path: Path, missing_ok: bool = False) -> None:
            if path == route:
                raise PermissionError("route removal refused")
            unlink(path, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", fail_unlink)

    r.run_health_check = health_check
    r.safe_extract_tarball = extract_with_system
    assert delve.run() == 1
    assert read_db(Path(r.DB_PATH)) == "original"
    assert env.read_text() == unit.read_text() == "original"
    reloads = delve.commands.count(["systemctl", "daemon-reload"])
    if outcome == "rollback":
        assert delve.steps("rollback")[-1][0] == "success"
        assert not route.exists()
        assert reloads == 2
        assert list((tmp_path / "work").iterdir()) == []
    else:
        assert delve.steps("rollback")[-1][0] == "failure"
        assert reloads == 1
        assert service_calls(delve) == ["stop", "start", "stop"]
        assert route.read_text() == ("external" if outcome == "replaced" else "archive")
        (saved,) = (tmp_path / "work").iterdir()
        assert str(saved) in delve.error()
        assert json.loads((saved / "absent-config.json").read_text()) == ["system/delve.yml"]
        assert read_db(saved / "data/delve.sqlite") == "original"


def test_failed_removal_still_puts_the_other_files_back(
    delve: Restore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    r = delve.runner
    env, unit, route = map(Path, (r.CONFIG_FILE, r.SYSTEMD_UNIT, r.TRAEFIK_CONFIG))
    env.unlink()
    route.unlink()
    extract, unlink = r.safe_extract_tarball, Path.unlink

    def extract_with_system(archive: Path, dest: Path) -> None:
        extract(archive, dest)
        (dest / "system").mkdir()
        for path in (unit, route):
            (dest / "system" / path.name).write_text("archive")

    def fail_unlink(path: Path, missing_ok: bool = False) -> None:
        if path == env:
            raise PermissionError("env removal refused")
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", fail_unlink)
    r.safe_extract_tarball = extract_with_system
    r.run_health_check = Mock(side_effect=RuntimeError("unhealthy"))
    assert delve.run() == 1
    assert delve.steps("rollback")[-1][0] == "failure"
    assert str(env) in delve.error()
    assert env.read_text() == "archive"
    assert unit.read_text() == "original"
    assert not route.exists()
    (saved,) = (tmp_path / "work").iterdir()
    assert json.loads((saved / "absent-config.json").read_text()) == ["config/" + env.name, "system/" + route.name]


def test_short_write_rolls_back_new_config(delve: Restore, monkeypatch: pytest.MonkeyPatch) -> None:
    r = delve.runner
    env = Path(r.CONFIG_FILE)
    env.unlink()
    r.TRAEFIK_CONFIG = ""  # An optional path can be unconfigured.
    copy = shutil.copyfileobj

    def limited_copy(src: BinaryIO, dst: BinaryIO) -> None:
        # Exercise the real short write, limiting only this copy to four bytes.
        limits = resource.getrlimit(resource.RLIMIT_FSIZE)
        handler = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
        try:
            resource.setrlimit(resource.RLIMIT_FSIZE, (4, limits[1]))
            copy(src, dst)
            dst.flush()
        finally:
            resource.setrlimit(resource.RLIMIT_FSIZE, limits)
            signal.signal(signal.SIGXFSZ, handler)

    monkeypatch.setattr(shutil, "copyfileobj", limited_copy)
    assert delve.run() == 1
    assert delve.steps("rollback")[-1][0] == "success"
    assert not env.exists()
    assert read_db(Path(r.DB_PATH)) == "original"


def test_dangling_route_aborts_snapshot_before_replacement(delve: Restore, tmp_path: Path) -> None:
    route = Path(delve.runner.TRAEFIK_CONFIG)
    route.unlink()
    route.symlink_to(tmp_path / "missing")
    assert delve.run() == 1
    assert read_db(Path(delve.runner.DB_PATH)) == "original"
    assert route.is_symlink()
    assert not delve.steps("restore_db")


@pytest.mark.parametrize("failure", ["snapshot", "rollback-switch", "rollback-stop", "interrupt", "disabled"])
def test_failed_copy_or_stop_never_starts_unverified_data(
    delve: Restore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    r = delve.runner
    copy, rename = shutil.copy2, os.rename

    def copy_file(src: Path, dst: Path | str) -> object:
        if failure == "snapshot" and Path(src) == Path(r.CONFIG_FILE):
            raise OSError("snapshot copy failed")
        return copy(src, dst)

    def fail_switch(src: str, dst: str) -> None:
        # Neither the restored database nor, afterwards, the old one gets into place.
        if Path(dst) == Path(r.DB_PATH):
            if failure == "interrupt":
                raise KeyboardInterrupt
            raise OSError("database rename failed")
        rename(src, dst)

    monkeypatch.setattr(shutil, "copy2", copy_file)
    monkeypatch.setattr(os, "rename", fail_switch)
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


# -- feedback attachments ----------------------------------------------------------------------------


def attach(live: Path, key: str, content: bytes) -> None:
    path = live / "feedback-attachments" / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def attachments(live: Path) -> dict[str, bytes]:
    top = live / "feedback-attachments"
    return {str(path.relative_to(top)): path.read_bytes() for path in top.rglob("*") if path.is_file()}


@pytest.fixture
def round_trip(delve: Restore, tmp_path: Path) -> Restore:
    """The runner with its own archive code: a backup's upload is what the restore downloads."""
    real = load_runner("delve-backup")
    r = delve.runner
    for name in ("safe_extract_tarball", "calculate_sha256", "verify_checksum_manifest"):
        setattr(r, name, getattr(real, name))
    record = r.run_cmd
    r.run_cmd = lambda args, check=True: (real.run_cmd if args[0] == "rsync" else record)(args, check)
    r.upload_to_minio = lambda archive, bucket, key: shutil.copyfile(archive, tmp_path / "bucket.tar.gz")
    r.download_from_minio = lambda bucket, key, dest: shutil.copyfile(tmp_path / "bucket.tar.gz", dest)
    return delve


def back_up_and_restore(case: Restore, change: Callable[[], None]) -> int:
    assert case.runner.backup_flow({}) == 0
    change()
    (result,) = [json.loads(m.removeprefix("ECHOPORT_RESULT:")) for _, m in case.steps("result")]
    env = {"ECHOPORT_KEY": result["key"], "ECHOPORT_CHECKSUM": result["checksum_sha256"]}
    return int(case.runner.restore_flow(env))


@pytest.mark.parametrize("healthy", [True, False])
def test_feedback_attachments_come_back_with_the_database(round_trip: Restore, healthy: bool) -> None:
    r = round_trip.runner
    live = Path(r.DATA_DIR)
    attach(live, "ab/one.png", b"first picture")

    def change() -> None:
        shutil.rmtree(live / "feedback-attachments")
        attach(live, "cd/two.png", b"after the backup")
        if not healthy:
            r.run_health_check = Mock(side_effect=[RuntimeError("unhealthy"), None])

    assert back_up_and_restore(round_trip, change) == int(not healthy)
    assert attachments(live) == ({"ab/one.png": b"first picture"} if healthy else {"cd/two.png": b"after the backup"})
    kept = list(live.glob("feedback-attachments.pre-restore-*"))
    assert len(kept) == int(healthy)  # like the database, the replaced files stay until somebody deletes them


def test_attachments_of_an_archive_go_again_when_there_were_none(round_trip: Restore) -> None:
    r = round_trip.runner
    live = Path(r.DATA_DIR)
    attach(live, "ab/one.png", b"first picture")

    def change() -> None:
        shutil.rmtree(live / "feedback-attachments")
        r.run_health_check = Mock(side_effect=[RuntimeError("unhealthy"), None])

    assert back_up_and_restore(round_trip, change) == 1
    assert list(live.glob("feedback-attachments*")) == []


def test_an_archive_without_attachments_leaves_the_present_ones(round_trip: Restore) -> None:
    live = Path(round_trip.runner.DATA_DIR)
    assert back_up_and_restore(round_trip, lambda: attach(live, "ab/one.png", b"newer")) == 0
    assert attachments(live) == {"ab/one.png": b"newer"}


def test_a_failed_rollback_names_the_previous_attachments(round_trip: Restore) -> None:
    r = round_trip.runner
    live = Path(r.DATA_DIR)
    attach(live, "ab/one.png", b"first picture")
    r.run_health_check = Mock(side_effect=RuntimeError("unhealthy"))
    r.ROLLBACK_ON_FAILURE = False
    assert back_up_and_restore(round_trip, lambda: None) == 1
    (kept,) = live.glob("feedback-attachments.pre-restore-*")
    assert str(kept) in round_trip.error()
