"""The marina runner template (marina staging/production, durchreiche) and a hot rollback journal.

A writer that dies in the middle of a transaction leaves ``<db>-journal``
next to a database file that may already hold the transaction's pages. The
backup must copy that journal too, so the local ``sqlite3 .backup`` rolls the
transaction back; a journal that exists but does not arrive, or an existence
check the guard refuses, fails the run.

The rendered script runs in-process against a fake host: a directory that
stands for the remote filesystem, with ``ssh``/``scp`` replaced by file
operations on it and ``mc`` by a local "bucket" directory.
"""

from __future__ import annotations

import contextlib
import shlex
import shutil
import sqlite3
import subprocess
import types
from pathlib import Path
from typing import Any

import pytest

from ops_deploy.services._echoport_runner.render import render_runner
from tests.echoport_runner_data import INPUTS

SPEC = INPUTS["marina-production-backup"]
DB = "/home/marina/site/db.sqlite3"
REFUSED = "echoport-remote-command-guard: command not allowed"


class FakeHost:
    """The remote side: paths under ``root``, the unit's state and a call log."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.calls: list[str] = []
        self.running = True
        self.refuse: list[str] = []

    def local(self, remote: str) -> Path:
        return self.root / remote.lstrip("/")

    def ssh(self, cmd: str) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        argv = shlex.split(cmd)
        if any(cmd.startswith(prefix) for prefix in self.refuse):
            return subprocess.CompletedProcess(argv, 1, "", REFUSED + "\n")
        if argv[0] == "systemctl":
            self.running = argv[1] == "start"
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0] == "readlink":
            return subprocess.CompletedProcess(argv, 0, argv[2] + "\n", "")
        if argv[0] == "test":
            path = self.local(argv[2])
            ok = path.is_dir() if argv[1] == "-d" else path.exists()
            return subprocess.CompletedProcess(argv, 0 if ok else 1, "", "")
        raise AssertionError(f"unexpected remote command: {argv}")


def _runner(tmp_path: Path, host: FakeHost) -> Any:
    text = render_runner(SPEC["template"], SPEC["inputs"])
    module: Any = types.ModuleType("marina_runner")
    exec(compile(text.replace('if __name__ == "__main__":', "if False:"), "runner", "exec"), module.__dict__)
    work = tmp_path / "work"
    bucket = tmp_path / "bucket"
    bucket.mkdir()

    def open_run_dir(prefix: str, label: str) -> Path:
        path = work / prefix.rstrip("-")
        path.mkdir(parents=True)
        return path

    def ssh(remote_host: str, remote_user: str, cmd: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        result = host.ssh(cmd)
        if check and result.returncode != 0:
            raise subprocess.CalledProcessError(result.returncode, cmd, result.stdout, result.stderr)
        return result

    def scp_from_remote(remote_host: str, remote_user: str, remote_path: str, local_path: str) -> None:
        host.calls.append(f"scp-from {remote_path}")
        source = host.local(remote_path)
        if not source.exists():
            raise subprocess.CalledProcessError(1, "scp", "", f"scp: {remote_path}: No such file or directory")
        shutil.copyfile(source, local_path)

    real_run = subprocess.run

    def run(argv: Any, *args: Any, **kwargs: Any) -> Any:
        if argv and argv[0] == module.MC_PATH:
            host.calls.append(f"mc {argv[1]}")
            if argv[1] == "cp":
                shutil.copyfile(argv[2], bucket / Path(argv[3]).name)
            return subprocess.CompletedProcess(argv, 0, "", "")
        return real_run(argv, *args, **kwargs)

    module.open_run_dir = open_run_dir
    module.ssh = ssh
    module.scp_from_remote = scp_from_remote
    module.subprocess = types.SimpleNamespace(**{**vars(subprocess), "run": run})
    module.emit_step = lambda name, state, message="": None
    module.emit_result = lambda **kw: None
    module.finish_stdout = lambda status, message=None: None
    module.bucket = bucket
    return module


ROWS = 400
COMMITTED = ["committed"] * ROWS


def _crashed_database(path: Path) -> None:
    """A rollback-journal database caught in the middle of a transaction.

    ``ROWS`` committed rows fill many pages; the open transaction rewrites
    every one of them, and a tiny page cache spills those changed pages into
    the database file. The files are copied while the transaction is open,
    which is what a writer that dies at that moment leaves behind. The
    fixture checks that the database file without its journal does not read
    as the committed state, so the journal really matters.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    writer = sqlite3.connect(path, isolation_level=None)
    writer.execute("PRAGMA journal_mode=DELETE")
    writer.execute("PRAGMA page_size=1024")
    writer.execute("CREATE TABLE t (v TEXT)")
    writer.executemany("INSERT INTO t VALUES (?)", [("committed",) for _ in range(ROWS)])
    writer.execute("PRAGMA cache_size=1")
    writer.execute("PRAGMA cache_spill=1")
    writer.execute("BEGIN")
    writer.execute("UPDATE t SET v = 'uncommitted-' || rowid || '-' || hex(randomblob(40))")
    snapshot = path.parent.with_name("snapshot")
    shutil.copytree(path.parent, snapshot)
    writer.execute("ROLLBACK")
    writer.close()
    shutil.rmtree(path.parent)
    snapshot.rename(path.parent)
    assert Path(f"{path}-journal").stat().st_size > 0
    without_journal = path.parent.with_name("without-journal")
    without_journal.mkdir()
    shutil.copyfile(path, without_journal / path.name)
    with contextlib.suppress(sqlite3.DatabaseError):  # a torn file is just as wrong
        assert _rows(without_journal / path.name) != COMMITTED
    shutil.rmtree(without_journal)


def _clean_database(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE t (v TEXT)")
    connection.execute("INSERT INTO t VALUES ('committed')")
    connection.commit()
    connection.close()


def _rows(path: Path) -> list[str]:
    connection = sqlite3.connect(path)
    try:
        return [row[0] for row in connection.execute("SELECT v FROM t ORDER BY rowid")]
    finally:
        connection.close()


def _backup(runner: Any) -> int:
    result: int = runner.backup(
        "marina.example.invalid", "root", DB, [], "marina.service", "backups", "marina-production/x", "x"
    )
    return result


def _archived_rows(tmp_path: Path, runner: Any) -> list[str]:
    extract = tmp_path / "extract"
    shutil.unpack_archive(runner.bucket / "x.tar.gz", extract, filter="data")
    return _rows(extract / "db_backup.sqlite3")


@pytest.fixture
def host(tmp_path: Path) -> FakeHost:
    return FakeHost(tmp_path / "remote")


def test_a_hot_journal_is_copied_and_rolled_back(tmp_path: Path, host: FakeHost) -> None:
    _crashed_database(host.local(DB))
    runner = _runner(tmp_path, host)

    assert _backup(runner) == 0
    assert f"scp-from {DB}-journal" in host.calls
    assert _archived_rows(tmp_path, runner) == COMMITTED
    assert host.running


def test_without_a_journal_nothing_more_is_copied(tmp_path: Path, host: FakeHost) -> None:
    _clean_database(host.local(DB))
    runner = _runner(tmp_path, host)

    assert _backup(runner) == 0
    assert f"test -e {DB}-journal" in host.calls
    assert f"scp-from {DB}-journal" not in host.calls
    assert _archived_rows(tmp_path, runner) == ["committed"]


def test_a_journal_that_does_not_arrive_fails_the_backup(tmp_path: Path, host: FakeHost) -> None:
    _crashed_database(host.local(DB))
    runner = _runner(tmp_path, host)
    real = runner.scp_from_remote

    def flaky(remote_host: str, remote_user: str, remote_path: str, local_path: str) -> None:
        if remote_path.endswith("-journal"):
            raise subprocess.CalledProcessError(1, "scp", "", "lost connection")
        real(remote_host, remote_user, remote_path, local_path)

    runner.scp_from_remote = flaky
    assert _backup(runner) == 1
    assert not (runner.bucket / "x.tar.gz").exists()
    assert host.running


def test_a_refused_existence_check_fails_instead_of_skipping(tmp_path: Path, host: FakeHost) -> None:
    _clean_database(host.local(DB))
    host.refuse.append(f"test -e {DB}-journal")
    runner = _runner(tmp_path, host)

    assert _backup(runner) == 1
    assert not (runner.bucket / "x.tar.gz").exists()
    assert host.running


def test_a_guard_policy_error_fails_instead_of_skipping(tmp_path: Path, host: FakeHost) -> None:
    _crashed_database(host.local(DB))
    runner = _runner(tmp_path, host)
    real = runner.ssh

    def policy_error(remote_host: str, remote_user: str, cmd: str, check: bool = True) -> Any:
        if cmd == f"test -e {DB}-journal":
            return subprocess.CompletedProcess(cmd, 1, "", "echoport-remote-command-guard: policy error\n")
        return real(remote_host, remote_user, cmd, check)

    runner.ssh = policy_error
    assert _backup(runner) == 1
    assert not (runner.bucket / "x.tar.gz").exists()
    assert host.running


def test_openssh_warnings_alone_still_mean_absent(tmp_path: Path, host: FakeHost) -> None:
    _clean_database(host.local(DB))
    runner = _runner(tmp_path, host)
    real = runner.ssh

    def warning(remote_host: str, remote_user: str, cmd: str, check: bool = True) -> Any:
        if cmd == f"test -e {DB}-journal":
            text = "** WARNING: connection is not using a post-quantum key exchange algorithm.\n"
            return subprocess.CompletedProcess(cmd, 1, "", text)
        return real(remote_host, remote_user, cmd, check)

    runner.ssh = warning
    assert _backup(runner) == 0
    assert _archived_rows(tmp_path, runner) == ["committed"]


def test_a_lost_connection_on_the_check_fails_the_backup(tmp_path: Path, host: FakeHost) -> None:
    _clean_database(host.local(DB))
    runner = _runner(tmp_path, host)
    real = runner.ssh

    def dropping(remote_host: str, remote_user: str, cmd: str, check: bool = True) -> Any:
        if cmd == f"test -e {DB}-journal":
            return subprocess.CompletedProcess(cmd, 255, "", "Connection reset")
        return real(remote_host, remote_user, cmd, check)

    runner.ssh = dropping
    assert _backup(runner) == 1
    assert host.running
