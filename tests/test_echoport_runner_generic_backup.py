"""Registered files must all reach the generic runner's archive."""

from __future__ import annotations

import json
import sqlite3
import tarfile
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from tests.test_echoport_runner_fresh_install import load_runner


@pytest.fixture
def runner(tmp_path: Path) -> Any:
    module = load_runner("echoport-backup-macmini")
    module.ALLOWED_BACKUP_ROOTS = [str(tmp_path / "source")]
    (tmp_path / "source").mkdir()
    module.open_run_dir = lambda prefix: tmp_path / "work"
    module.MC_PATH = "/usr/bin/true"  # stand in for mc stat after upload
    module.minio_object = Mock(return_value="local/bucket/key")
    module.upload_to_minio = Mock(return_value=True)
    return module


@pytest.mark.parametrize("case", ["missing", "vanished-with-db", "file-link", "directory-link", "swapped-for-link"])
def test_incomplete_backup_fails_before_upload(
    runner: Any, tmp_path: Path, case: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    first = source / "first"
    first.touch()
    second = source / "second"
    env = {}
    if case == "vanished-with-db":
        db = source / "live.db"
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("CREATE TABLE sample (value)")
        env["ECHOPORT_DB_PATH"] = str(db)
        second.touch()
        copy = runner.shutil.copy2

        def vanish(src: Path, dest: Path, **kwargs: Any) -> Any:
            if src == second:
                src.unlink()
            return copy(src, dest, **kwargs)

        monkeypatch.setattr(runner.shutil, "copy2", vanish)

    elif case == "swapped-for-link":
        second.touch()
        is_file = Path.is_file

        def swap(path: Path, **kwargs: Any) -> bool:
            found = is_file(path, **kwargs)
            if path == second and not path.is_symlink():
                path.unlink()
                path.symlink_to(tmp_path / "outside")
            return found

        (tmp_path / "outside").write_bytes(b"outside")
        monkeypatch.setattr(Path, "is_file", swap)
    elif case.endswith("-link"):
        other = source / "other"
        other.touch() if case == "file-link" else other.mkdir()
        second.symlink_to(other)

    env["ECHOPORT_BACKUP_FILES"] = f"{first},{second}"
    runner.create_tarball = Mock(wraps=runner.create_tarball)
    assert runner.main_backup(None, {}, env) == 1
    runner.create_tarball.assert_not_called()
    runner.upload_to_minio.assert_not_called()
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(e["name"], e["state"]) for e in events if "name" in e][-3:] == [
        ("backup", "running"),
        ("backup", "failure"),
        ("result", "failure"),
    ]
    assert str(second) in events[-3]["message"]
    assert json.loads(events[-2]["message"].removeprefix("ECHOPORT_RESULT:"))["success"] is False
    assert events[-1]["status"] == "failure"


@pytest.mark.parametrize("with_db", [False, True], ids=["files", "sqlite-and-files"])
def test_complete_directory_backup_uploads_registered_paths(runner: Any, tmp_path: Path, with_db: bool) -> None:
    source = tmp_path / "source"
    first = source / "first"
    first.write_bytes(b"first")
    directory = source / "media"
    directory.mkdir()
    (directory / "photo").write_bytes(b"photo")
    (directory / "inside").symlink_to("photo")
    outside = tmp_path / "outside"
    outside.touch()
    (directory / "outside").symlink_to(outside)

    env = {"ECHOPORT_BACKUP_FILES": f"{first},{directory}"}
    db = source / "live.db"
    if with_db:
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("CREATE TABLE sample (value)")
        env["ECHOPORT_DB_PATH"] = str(db)

    def upload(path: Path, bucket: str, key: str) -> bool:
        with tarfile.open(path) as archive:
            expected = {"first", "media", "media/photo", "media/inside", "manifest.json"}
            if with_db:
                expected.add(db.name)
            assert set(archive.getnames()) == expected
            assert archive.getmember("media/inside").issym()
            for name, contents in [("first", b"first"), ("media/photo", b"photo")]:
                member = archive.extractfile(name)
                assert member
                assert member.read() == contents
            manifest = archive.extractfile("manifest.json")
            assert manifest
            data = json.load(manifest)
            assert data["files"] == [str(first), str(directory)]
            if with_db:
                assert data["database"] == {
                    "source": str(db),
                    "filename": db.name,
                    "size": archive.getmember(db.name).size,
                }
            else:
                assert data["database"] is None
        return True

    runner.upload_to_minio.side_effect = upload
    assert runner.main_backup(None, {}, env) == 0
    runner.upload_to_minio.assert_called_once()
