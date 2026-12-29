"""The marina runner template: a failing backup or restore costs the run, not the site.

The template stops the unit of a remote site (marina, durchreiche, nina). The
fake host of ``test_echoport_runner_rollback_journal`` runs the rendered
script; here its connection, its store or the runner's own output fails.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Any

import pytest

from ops_deploy.services._echoport_runner.render import render_runner
from tests.test_echoport_runner_rollback_journal import (
    COMMITTED,
    DB,
    RESTORED,
    SPEC,
    FakeHost,
    RestoreHost,
    _clean_database,
    _crashed_database,
    _restore,
    _restore_archive,
    _restore_runner,
    _rows,
    _runner,
)

MEDIA = "/home/marina/site/media"
STOP = "systemctl stop marina.service"
START = "systemctl start marina.service"
LOST = "Connection reset by peer"


@pytest.fixture
def host(tmp_path: Path) -> FakeHost:
    return FakeHost(tmp_path / "remote")


@pytest.fixture
def runner(tmp_path: Path, host: FakeHost) -> Any:
    _crashed_database(host.local(DB))
    host.local(MEDIA).mkdir()
    module = _runner(tmp_path, host)
    _record(module)

    def rsync_from_remote(remote_host: str, remote_user: str, remote_path: str, local_path: str) -> None:
        host.calls.append(f"rsync-from {remote_path}")
        (Path(local_path) / "boat.jpg").write_bytes(b"jpg")

    module.rsync_from_remote = rsync_from_remote
    return module


def _record(module: Any) -> None:
    module.START_RETRY_DELAY_SECONDS = 0
    module.results = []
    module.emit_result = lambda **kw: module.results.append(kw)


def _backup(runner: Any) -> int:
    result: int = runner.backup(
        "marina.example.invalid", "root", DB, [MEDIA], "marina.service", "backups", "marina-production/x", "x"
    )
    return result


def _lose_replies(runner: Any, command: str, times: int, *, reached: bool = True) -> None:
    """The host runs (or never sees) the first ``times`` calls of ``command``; its answer is lost."""
    real = runner.ssh
    left = [times]

    def ssh(remote_host: str, remote_user: str, cmd: str, check: bool = True) -> Any:
        if cmd != command or not left[0]:
            return real(remote_host, remote_user, cmd, check=check)
        left[0] -= 1
        if reached:
            real(remote_host, remote_user, cmd, check=check)
        raise subprocess.CalledProcessError(255, cmd, "", LOST)

    runner.ssh = ssh


def test_the_unit_runs_again_before_anything_local_or_uploaded(tmp_path: Path, host: FakeHost, runner: Any) -> None:
    running: list[tuple[str, bool]] = []
    snapshot, mc = runner.backup_sqlite, runner.run_bounded

    def backup_sqlite(*args: Any) -> Any:
        running.append(("snapshot", host.running))
        return snapshot(*args)

    def run_bounded(command: Any) -> Any:
        running.append((command[1], host.running))
        return mc(command)

    runner.backup_sqlite, runner.run_bounded = backup_sqlite, run_bounded

    assert _backup(runner) == 0
    assert running == [("snapshot", True), ("cp", True), ("stat", True)]
    # The database and the files are still one set, both copied while the unit is stopped.
    window = host.calls[host.calls.index(STOP) + 1 : host.calls.index(START)]
    assert window == [f"scp-from {DB}{suffix}" for suffix in ("", "-wal", "-shm", "-journal")] + [f"rsync-from {MEDIA}"]
    assert host.calls.count(START) == 1
    with tarfile.open(runner.bucket / "x.tar.gz") as tar:
        assert "media/boat.jpg" in tar.getnames()
        tar.extractall(tmp_path / "extract", filter="data")
    assert _rows(tmp_path / "extract" / "db_backup.sqlite3") == COMMITTED


def test_a_lost_reply_to_the_stop_starts_the_unit_again(host: FakeHost, runner: Any) -> None:
    _lose_replies(runner, STOP, 1)

    assert _backup(runner) == 1
    assert host.running
    assert [r["error"] for r in runner.results] == [f"Failed to stop service: {LOST}"]


def test_a_failed_start_is_tried_again(host: FakeHost, runner: Any) -> None:
    # Five attempts fail before the archive is made, the first one after it works.
    _lose_replies(runner, START, runner.START_ATTEMPTS, reached=False)
    states: list[str] = []
    runner.emit_step = lambda name, state, message="": states.append(state) if name == "start_service" else None

    assert _backup(runner) == 0
    assert host.running
    # A failed step would fail the whole run in Echoport.
    assert "failure" not in states
    assert states[-1] == "success"


def test_a_start_that_keeps_failing_fails_the_run_but_keeps_the_archive(host: FakeHost, runner: Any) -> None:
    _lose_replies(runner, START, 1000, reached=False)

    assert _backup(runner) == 1
    assert (runner.bucket / "x.tar.gz").exists()
    assert [r["error"] for r in runner.results] == ["Backup succeeded but service restart failed"]


@pytest.mark.parametrize("where", ["scp_from_remote", "rsync_from_remote", "backup_sqlite"])
def test_a_closed_output_does_not_keep_the_unit_stopped(
    host: FakeHost, runner: Any, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """FastDeploy closes the pipe at its runtime limit, but the runner's process goes on."""
    read, write = os.pipe()
    os.close(read)

    def fail(*args: Any) -> Any:
        monkeypatch.setattr(sys, "stdout", os.fdopen(os.dup(write), "w", buffering=1))
        monkeypatch.setattr(sys, "stderr", os.fdopen(os.dup(write), "w", buffering=1))
        raise subprocess.CalledProcessError(255, "copy", "", LOST)

    real_ssh = runner.ssh

    def ssh(remote_host: str, remote_user: str, cmd: str, check: bool = True) -> Any:
        runner.log(f"[SSH] {cmd}")  # as the real one does
        return real_ssh(remote_host, remote_user, cmd, check=check)

    fresh: dict[str, Any] = {}
    text = render_runner(SPEC["template"], SPEC["inputs"]).replace('if __name__ == "__main__":', "if False:")
    exec(compile(text, "runner", "exec"), fresh)
    for name in ("emit_step", "emit_result", "finish_stdout"):
        setattr(runner, name, fresh[name])
    runner.ssh = ssh
    setattr(runner, where, fail)

    try:
        assert _backup(runner) == 1
    except OSError:
        pass  # what the run itself reports is lost either way
    finally:
        monkeypatch.undo()
        os.close(write)
    assert STOP in host.calls
    assert host.running


def test_a_command_that_hangs_is_stopped_with_its_children(tmp_path: Path, runner: Any) -> None:
    """scp and rsync start ssh: a child that survives would keep the output open and the run waiting."""
    runner.COMMAND_TIMEOUT_SECONDS = 1
    pid_file = tmp_path / "child"

    started = time.monotonic()
    result = runner.run_real([sys.executable, "-c", _HANG, str(pid_file)])

    assert time.monotonic() - started < 25
    assert result.returncode == 124
    assert "stopped after 1 s" in result.stderr
    pid = int(pid_file.read_text())
    for _ in range(100):
        # Gone, or a zombie until init reaps it.
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        if not state or state.startswith("Z"):
            break
        time.sleep(0.05)
    else:
        raise AssertionError("the child is still running")


_HANG = """
import pathlib, subprocess, sys, time
child = subprocess.Popen(["sleep", "30"])
pathlib.Path(sys.argv[1]).write_text(str(child.pid))
time.sleep(30)
"""


def test_every_command_notices_a_dead_connection_and_has_a_limit() -> None:
    text = render_runner(SPEC["template"], SPEC["inputs"])
    options = re.search(r"SSH_OPTS = \((.*?)\n\)", text, re.S)
    assert options
    assert "ServerAliveInterval=15" in options[1]
    assert "ServerAliveCountMax=4" in options[1]
    # Only the shared parts (local sqlite3, the scratch restore, which stops no unit) call it directly.
    shared = ("_sqlite_backup.py.j2", "_restore_scratch.py.j2")
    package = Path(sys.modules[render_runner.__module__].__file__ or "").parent / "templates"
    allowed = sum((package / name).read_text().count("subprocess.run(") for name in shared)
    assert text.count("subprocess.run(") == allowed


# -- the live restore ----------------------------------------------------------------------


@pytest.fixture
def restore_host(tmp_path: Path) -> RestoreHost:
    return RestoreHost(tmp_path / "remote")


def test_a_lost_reply_to_the_restores_stop_starts_the_untouched_site(tmp_path: Path, restore_host: RestoreHost) -> None:
    target = restore_host.local(DB)
    _clean_database(target)
    runner = _restore_runner(tmp_path, restore_host)
    _record(runner)
    _lose_replies(runner, STOP, 1)

    assert _restore(runner, _restore_archive(tmp_path, runner)) == 1
    assert restore_host.running
    assert _rows(target) == ["committed"]
    assert not any(call.startswith(("mv ", "scp-to ")) for call in restore_host.calls)


def test_a_restore_tries_a_failed_start_again(tmp_path: Path, restore_host: RestoreHost) -> None:
    _clean_database(restore_host.local(DB))
    runner = _restore_runner(tmp_path, restore_host)
    _record(runner)
    _lose_replies(runner, START, 2, reached=False)

    assert _restore(runner, _restore_archive(tmp_path, runner)) == 0
    assert restore_host.started_rows == RESTORED
