"""Existing-file semantics of the shared SQLite helper through the Graphyard runner."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest

from tests.test_echoport_runner_fresh_install import load_runner


@pytest.mark.parametrize("vanish_on", [1, 2], ids=["after-precheck", "before-retry"])
def test_disappearing_source_fails_backup(tmp_path: Path, vanish_on: int) -> None:
    runner = load_runner("graphyard-backup")
    source = tmp_path / "live.db"
    run_dir = tmp_path / "work"
    runner.DB_PATH = str(source)
    runner.create_run_dir = lambda prefix: run_dir
    runner.validate_config_paths = runner.ensure_binaries = runner.assert_influx_container_running = Mock()
    runner.SQLITE_BUSY_TIMEOUT_MS = runner.SQLITE_BACKUP_RETRY_DELAY_SECONDS = 0
    runner.run_influx_backup = lambda *args: pytest.fail("continued to InfluxDB after losing SQLite source")
    runner.upload_to_minio = Mock()
    runner.emit_result = Mock()
    errors: list[str | None] = []
    attempt = runner._sqlite_backup_attempt

    with closing(sqlite3.connect(source)) as writer:
        writer.execute("CREATE TABLE sample (value)")
        writer.execute("BEGIN EXCLUSIVE")

        def attempt_after_precheck(path: str, dest: Path) -> str | None:
            if len(errors) + 1 == vanish_on:
                writer.rollback()
                source.unlink()
            error: str | None = attempt(path, dest)
            errors.append(error)
            return error

        runner._sqlite_backup_attempt = attempt_after_precheck
        assert runner.backup_flow({}) == 1

    assert len(errors) == runner.SQLITE_BACKUP_ATTEMPTS
    if vanish_on == 2:
        assert "locked" in str(errors[0])
    assert not source.exists()
    assert not run_dir.exists()
    runner.upload_to_minio.assert_not_called()
    assert runner.emit_result.call_args.kwargs["success"] is False
    assert "sqlite3 backup failed" in runner.emit_result.call_args.kwargs["error"]


def test_integrity_check_rejects_missing_file(tmp_path: Path) -> None:
    runner = load_runner("graphyard-backup")
    missing = tmp_path / "missing.db"
    assert runner.sqlite_integrity_error(missing)
    assert not missing.exists()


def test_online_backup_reads_committed_wal(tmp_path: Path) -> None:
    runner = load_runner("graphyard-backup")
    source = tmp_path / "live #1?.db"
    dest = tmp_path / "online copy.db"
    with closing(sqlite3.connect(source)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE sample (value)")
        writer.execute("INSERT INTO sample VALUES ('committed')")
        writer.commit()
        assert Path(f"{source}-wal").stat().st_size > 0
        assert runner.backup_sqlite(str(source), dest) is None
    with closing(sqlite3.connect(dest.as_uri() + "?mode=ro", uri=True)) as copy:
        assert copy.execute("SELECT value FROM sample").fetchall() == [("committed",)]
