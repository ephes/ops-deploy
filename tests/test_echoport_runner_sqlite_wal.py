"""The runners that stop a remote unit and copy its SQLite files: what SQLite keeps next to the database.

``<db>-wal`` holds committed transactions that are not in ``<db>`` yet. A copy
without it opens cleanly and passes ``PRAGMA integrity_check``, but lacks those
transactions, so the backup may skip the file only when scp says it is not
there (a cleanly closed database). The same holds for a hot ``<db>-journal``:
without it the copy keeps the pages of a transaction that never committed. The
fake host is the one of ``test_echoport_runner_rollback_journal``, which covers
the marina template's journal in more detail.
"""

from __future__ import annotations

import contextlib
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
from pathlib import Path
from typing import Any

import pytest

from tests.echoport_runner_data import INPUTS
from tests.test_echoport_runner_rollback_journal import (
    COMMITTED,
    REFUSED,
    FakeHost,
    _crashed_database,
    _rows,
    _runner,
)

DATABASES = {
    "marina-staging-backup": "/home/marina/site/db.sqlite3",
    "villakunterbunt-staging-backup": "/home/villakunterbunt/data/db.sqlite3",
}


@pytest.fixture(params=sorted(DATABASES))
def name(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture
def host(tmp_path: Path) -> FakeHost:
    return FakeHost(tmp_path / "remote")


@pytest.fixture
def runner(tmp_path: Path, host: FakeHost, name: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    # The Villa Kunterbunt runner makes its run dir with tempfile.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    module = _runner(tmp_path, host, INPUTS[name])
    module.TEMP_DIR = str(tmp_path)
    module.results = []
    module.emit_result = lambda **kw: module.results.append(kw)
    return module


def _wal_database(path: Path, *, clean: bool) -> None:
    """A WAL database with one row in ``<db>``; the second is only in ``-wal`` unless closed cleanly."""
    path.parent.mkdir(parents=True)
    source = path.parent.parent / "source.sqlite3"
    with contextlib.closing(sqlite3.connect(source)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE t (v TEXT)")
        writer.execute("INSERT INTO t VALUES ('checkpointed')")
        writer.commit()
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        writer.execute("INSERT INTO t VALUES ('committed-in-wal')")
        writer.commit()
        if not clean:
            for suffix in ("", "-wal", "-shm"):
                shutil.copyfile(f"{source}{suffix}", f"{path}{suffix}")
    if clean:
        shutil.copyfile(source, path)
    assert Path(f"{path}-wal").exists() is not clean


def _backup(runner: Any, name: str) -> int:
    units: Any = "marina.service"
    if name.startswith("villakunterbunt"):
        units = ["villakunterbunt-next.service", "villakunterbunt-django.service"]
    result: int = runner.backup("host.example.invalid", "root", DATABASES[name], [], units, "backups", "target/x", "x")
    return result


def _archived_rows(tmp_path: Path, runner: Any) -> list[str]:
    with tarfile.open(runner.bucket / "x.tar.gz") as tar:
        assert sorted(tar.getnames()) == ["db_backup.sqlite3", "manifest.json"]
        tar.extractall(tmp_path / "extract", filter="data")
    return _rows(tmp_path / "extract" / "db_backup.sqlite3")


def test_transactions_in_the_wal_are_backed_up(tmp_path: Path, host: FakeHost, runner: Any, name: str) -> None:
    _wal_database(host.local(DATABASES[name]), clean=False)

    assert _backup(runner, name) == 0
    assert _archived_rows(tmp_path, runner) == ["checkpointed", "committed-in-wal"]
    assert host.running


def test_a_transaction_that_never_committed_is_rolled_back(
    tmp_path: Path, host: FakeHost, runner: Any, name: str
) -> None:
    _crashed_database(host.local(DATABASES[name]))

    assert _backup(runner, name) == 0
    assert f"scp-from {DATABASES[name]}-journal" in host.calls
    assert _archived_rows(tmp_path, runner) == COMMITTED
    assert host.running


def test_a_cleanly_closed_database_has_no_sidecars(tmp_path: Path, host: FakeHost, runner: Any, name: str) -> None:
    _wal_database(host.local(DATABASES[name]), clean=True)

    assert _backup(runner, name) == 0
    for suffix in ("-wal", "-shm", "-journal"):
        assert f"scp-from {DATABASES[name]}{suffix}" in host.calls
    assert _archived_rows(tmp_path, runner) == ["checkpointed", "committed-in-wal"]
    assert host.running


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
@pytest.mark.parametrize(
    ("returncode", "stderr"),
    [
        pytest.param(1, "scp: {path}: Permission denied\n", id="eacces"),
        pytest.param(1, REFUSED + "\n", id="guard-refusal"),
        pytest.param(1, "scp: /elsewhere: No such file or directory\n", id="enoent-other-path"),
        pytest.param(255, "Connection reset by peer\n", id="lost-connection"),
        pytest.param(0, "", id="nothing-arrived"),
    ],
)
def test_a_file_that_cannot_be_copied_fails_the_backup(
    host: FakeHost, runner: Any, name: str, suffix: str, returncode: int, stderr: str
) -> None:
    path = DATABASES[name] + suffix
    _wal_database(host.local(DATABASES[name]), clean=False)
    real = runner.scp_from_remote

    def failing(remote_host: str, remote_user: str, remote_path: str, local_path: str) -> None:
        if remote_path != path:
            real(remote_host, remote_user, remote_path, local_path)
        elif returncode:
            raise subprocess.CalledProcessError(returncode, "scp", "", stderr.format(path=path))

    runner.scp_from_remote = failing

    assert _backup(runner, name) == 1
    assert [(r["success"], path in r["error"]) for r in runner.results] == [(False, True)]
    assert not (runner.bucket / "x.tar.gz").exists()
    assert host.running
