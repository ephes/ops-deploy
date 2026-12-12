"""Exercise the generic restore entry point with a real tarball and SQLite image."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import sqlite3
import subprocess
import tarfile
import types
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from ops_deploy.services._echoport_runner.render import render_runner
from tests.echoport_runner_data import INPUTS


@pytest.fixture
def restore(tmp_path: Path) -> Any:
    live = tmp_path / "live"
    live.mkdir()
    db = live / "app.sqlite"
    file = live / "settings"
    sidecars = [Path(f"{db}-{suffix}") for suffix in ("wal", "shm")]
    for path in [db, file, *sidecars]:
        path.write_bytes(b"live:" + path.name.encode())
    stage = tmp_path / "stage"
    stage.mkdir()
    with closing(sqlite3.connect(stage / db.name)) as conn:
        conn.execute("create table restored (id integer)")
    (stage / file.name).write_bytes(b"archived settings")
    spec = INPUTS["echoport-backup-macmini"]
    runner: Any = types.ModuleType("generic_restore")
    exec(compile(render_runner(spec["template"], spec["inputs"]), "backup.py", "exec"), runner.__dict__)
    runner.ALLOWED_BACKUP_ROOTS = [str(live)]
    runner.minio_object = Mock()
    runner.stop_service = Mock(return_value=True)
    runner.start_service = Mock(return_value=True)
    runner.cleanup_sqlite_wal = Mock(wraps=runner.cleanup_sqlite_wal)
    runner.restore_database = Mock(wraps=runner.restore_database)
    runner.restore_files = Mock(wraps=runner.restore_files)
    runner.emit_echoport_result = Mock()
    runner.open_run_dir = Mock(return_value=tmp_path / "scratch")
    archive = tmp_path / "source.tar.gz"
    runner.download_from_minio = lambda bucket, key, dest: shutil.copyfile(archive, dest)
    manifest = {
        "target": "app",
        "database": {"source": str(db), "filename": db.name},
        "files": [str(file)],
    }
    env = {
        "ECHOPORT_ACTION": "restore",
        "ECHOPORT_KEY": "app/backup",
        "ECHOPORT_TARGET": "app",
        "ECHOPORT_DB_PATH": str(db),
        "ECHOPORT_BACKUP_FILES": str(file),
        "ECHOPORT_SERVICE_NAME": "app",
    }
    runner.read_config_file = lambda: {"context": {"env": env}}

    def run(*, legacy: bool = False) -> int:
        if not legacy:
            (stage / "manifest.json").write_text(json.dumps(manifest))
        with tarfile.open(archive, "w:gz") as tar:
            for path in stage.iterdir():
                tar.add(path, arcname=path.name)
        env["ECHOPORT_CHECKSUM"] = hashlib.sha256(archive.read_bytes()).hexdigest()
        return int(runner.main())

    return runner, db, file, stage, manifest, env, run


@pytest.mark.parametrize(
    "defect",
    [
        "unlisted-db",
        "missing-db",
        "corrupt-db",
        "empty-db",
        "file-is-directory",
        "missing-file",
        "unlisted-file",
        "wrong-target",
        "wrong-db-source",
        "wrong-db-filename",
        "extra-file",
        "legacy-missing-file",
        "invalid-manifest-link",
        "registered-parent-of-database",
    ],
)
def test_invalid_archive_preserves_live_files(restore: Any, defect: str) -> None:
    runner, db, file, stage, manifest, env, run = restore
    before = {p: p.read_bytes() for p in db.parent.iterdir()}
    if defect == "unlisted-db":
        manifest["database"] = None
    elif defect == "missing-db":
        (stage / db.name).unlink()
    elif defect in ("corrupt-db", "empty-db"):
        (stage / db.name).write_bytes(b"broken image" if defect == "corrupt-db" else b"")
    elif defect in ("missing-file", "legacy-missing-file"):
        (stage / file.name).unlink()
    elif defect == "file-is-directory":
        (stage / file.name).unlink()
        (stage / file.name).mkdir()
    elif defect == "unlisted-file":
        manifest["files"] = []
    elif defect == "wrong-target":
        manifest["target"] = "other"
    elif defect == "wrong-db-source":
        manifest["database"]["source"] = str(file)
    elif defect == "wrong-db-filename":
        manifest["database"]["filename"] = file.name
    elif defect == "invalid-manifest-link":
        (stage / "manifest.json").symlink_to("/absent/manifest")
    elif defect == "registered-parent-of-database":
        (stage / db.parent.name).mkdir()
        manifest["files"] = [str(db.parent)]
        env["ECHOPORT_BACKUP_FILES"] = str(db.parent)
    elif defect == "extra-file":
        manifest["files"].append(str(db.parent / "other"))

    assert run(legacy=defect in ("legacy-missing-file", "invalid-manifest-link")) == 1
    for operation in (
        runner.stop_service,
        runner.start_service,
        runner.cleanup_sqlite_wal,
        runner.restore_database,
        runner.restore_files,
    ):
        operation.assert_not_called()
    assert runner.emit_echoport_result.call_args.args == (False,)
    assert {p: p.read_bytes() for p in db.parent.iterdir()} == before


@pytest.mark.parametrize(("status", "output"), [(1, "ok\n"), (0, "not ok\n"), (0, "ok\nextra\n")])
def test_sqlite_must_confirm_the_staged_image(
    restore: Any, monkeypatch: pytest.MonkeyPatch, status: int, output: str
) -> None:
    runner, db, _, _, _, _, run = restore
    check = Mock(return_value=subprocess.CompletedProcess([], status, stdout=output, stderr=""))
    monkeypatch.setattr(runner.subprocess, "run", check)
    assert run() == 1
    image = db.parent.parent / "scratch" / "restore" / db.name
    check.assert_called_once_with(
        ["sqlite3", image.as_uri() + "?mode=ro&immutable=1", "PRAGMA integrity_check;"], capture_output=True, text=True
    )
    runner.stop_service.assert_not_called()
    runner.cleanup_sqlite_wal.assert_not_called()


@pytest.mark.parametrize("layout", ["database-and-file", "file-only", "legacy-no-manifest"])
def test_valid_archive_restores_registered_payload(restore: Any, layout: str) -> None:
    runner, db, file, stage, manifest, env, run = restore
    if layout == "file-only":
        manifest["database"] = None
        env["ECHOPORT_DB_PATH"] = ""
        (stage / db.name).unlink()
    assert run(legacy=layout == "legacy-no-manifest") == 0
    runner.stop_service.assert_called_once_with("app")
    runner.start_service.assert_called_once_with("app")
    assert runner.emit_echoport_result.call_args.kwargs["success"] is True
    assert file.read_bytes() == b"archived settings"
    if layout == "file-only":
        assert db.read_bytes() == b"live:app.sqlite"
        runner.cleanup_sqlite_wal.assert_not_called()
    else:
        with closing(sqlite3.connect(db)) as conn:
            assert conn.execute("select count(*) from restored").fetchone() == (0,)


def test_directory_restore_skips_an_absolute_link_inside_the_directory(restore: Any) -> None:
    runner, _, target, stage, _, _, run = restore
    runner.update_step = Mock(wraps=runner.update_step)
    source = stage / target.name
    source.unlink()
    source.mkdir()
    (source / "config").write_bytes(b"archived")
    (source / "current").symlink_to(target / "config")
    target.unlink()
    target.mkdir()
    (target / "obsolete").touch()
    assert run() == 0
    runner.stop_service.assert_called_once_with("app")
    runner.update_step.assert_any_call(
        "extract",
        "success",
        "Backup extracted and contents verified; skipped 1 unsafe archive member(s), first: settings/current",
    )
    assert list(target.iterdir()) == [target / "config"]
    assert (target / "config").read_bytes() == b"archived"


def test_registration_with_a_trailing_slash_matches_its_own_backup(restore: Any) -> None:
    _, _, target, stage, _, env, run = restore
    source = stage / target.name
    source.unlink()
    source.mkdir()
    (source / "config").write_bytes(b"archived")
    target.unlink()
    env["ECHOPORT_BACKUP_FILES"] = f"{target}/"
    assert run() == 0
    assert (target / "config").read_bytes() == b"archived"


def _tar(path: Path, members: list[tuple[str, str | bytes]]) -> Path:
    """A tarball in exactly this member order; a ``str`` payload is a symlink target."""
    with tarfile.open(path, "w:gz") as tar:
        for name, payload in members:
            info = tarfile.TarInfo(name)
            if isinstance(payload, str):
                info.type, info.linkname = tarfile.SYMTYPE, payload
                tar.addfile(info)
            else:
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
    return path


@pytest.mark.parametrize("chain", [("d/up", "out"), ("out", "d/up")], ids=["link-first", "link-last"])
def test_extraction_does_not_follow_archived_links_out_of_staging(
    restore: Any, tmp_path: Path, chain: tuple[str, str]
) -> None:
    runner = restore[0]
    links = {"d/up": "..", "out": "d/up/.."}
    archive = _tar(
        tmp_path / "links.tar.gz",
        [*((name, links[name]) for name in chain), ("out/escaped", b"x"), ("manifest.json", b"{}")],
    )
    staging = tmp_path / "staging" / "restore"
    staging.mkdir(parents=True)
    summary = runner.extract_tarball(archive, staging)
    assert not (tmp_path / "staging" / "escaped").exists()
    assert "unsafe archive member(s)" in summary
    assert "first: out" in summary


@pytest.mark.parametrize("name", ["manifest.json", "subdir/../manifest.json", "alias/manifest.json"])
def test_skipped_member_without_a_manifest_fails_extraction(restore: Any, tmp_path: Path, name: str) -> None:
    runner = restore[0]
    archive = _tar(tmp_path / "manifest.tar.gz", [("alias", "."), (name, "/absent/manifest"), ("settings", b"x")])
    staging = tmp_path / "staging"
    staging.mkdir()
    assert runner.extract_tarball(archive, staging) is None


def test_extraction_keeps_modes_but_no_setuid_bit(restore: Any, tmp_path: Path) -> None:
    runner = restore[0]
    archive = tmp_path / "modes.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for name, kind, mode in (("media", tarfile.DIRTYPE, 0o750), ("media/tool", tarfile.REGTYPE, 0o4775)):
            info = tarfile.TarInfo(name)
            info.type, info.mode = kind, mode
            tar.addfile(info)
    staging = tmp_path / "staging"
    staging.mkdir()
    assert runner.extract_tarball(archive, staging)
    assert (staging / "media").stat().st_mode & 0o7777 == 0o750
    assert (staging / "media" / "tool").stat().st_mode & 0o7777 == 0o775


@pytest.mark.parametrize(
    "registered", ["parent", "parent-of-link", "hard-link", "journal", "duplicate-name", "nothing"]
)
def test_backup_refuses_a_registration_no_restore_accepts(restore: Any, tmp_path: Path, registered: str) -> None:
    runner, db, file, _, _, env, _ = restore
    path = {"parent": db.parent, "journal": Path(f"{db}-journal"), "duplicate-name": tmp_path / "live" / "x" / db.name}
    if registered == "parent-of-link":
        link = db.parent / "linked" / db.name
        link.parent.mkdir()
        link.symlink_to(db)
        env.update(ECHOPORT_DB_PATH=str(link), ECHOPORT_BACKUP_FILES=str(link.parent))
    elif registered == "hard-link":
        (db.parent / "copy").hardlink_to(db)
        env["ECHOPORT_BACKUP_FILES"] = str(db.parent / "copy")
    elif registered == "nothing":
        env.update(ECHOPORT_DB_PATH="", ECHOPORT_BACKUP_FILES="")
    else:
        env["ECHOPORT_BACKUP_FILES"] = f"{file},{path[registered]}"
    env["ECHOPORT_ACTION"] = "backup"
    runner.upload_to_minio = Mock()
    assert runner.main() == 1
    runner.open_run_dir.assert_not_called()
    runner.upload_to_minio.assert_not_called()
    assert runner.emit_echoport_result.call_args.args == (False,)
    files = [path for path in env["ECHOPORT_BACKUP_FILES"].split(",") if path]
    with pytest.raises(ValueError, match=r"[Rr]egist"):
        runner.check_restore_contents(tmp_path, "app", env["ECHOPORT_DB_PATH"], files)
