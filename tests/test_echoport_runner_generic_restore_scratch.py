"""The generic runner's local ``restore-scratch`` action with a real archive and SQLite image."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tarfile
import types
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from ops_deploy.services._echoport_runner.render import render_runner
from tests.echoport_runner_data import INPUTS
from tests.processes import count_timeouts_from, wait_ended, written


def _results(runner: Any) -> list[dict[str, Any]]:
    out = []
    for call in runner.update_step.call_args_list:
        name, _state, message = ([*list(call.args), "", ""])[:3]
        if name == "result" and message.startswith("ECHOPORT_RESULT:"):
            out.append(json.loads(message.removeprefix("ECHOPORT_RESULT:")))
    return out


@pytest.fixture
def scratch(tmp_path: Path) -> Any:
    live = tmp_path / "site"
    live.mkdir()
    db = live / "db.sqlite3"
    db.write_bytes(b"live database")
    stage = tmp_path / "stage"
    stage.mkdir()
    with closing(sqlite3.connect(stage / db.name)) as conn:
        conn.execute("create table items (id integer)")
        conn.execute("insert into items values (1)")
        conn.commit()
    manifest = {"target": "app", "database": {"source": str(db), "filename": db.name}, "files": []}
    (stage / "manifest.json").write_text(json.dumps(manifest))
    archive = tmp_path / "source.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for path in stage.iterdir():
            tar.add(path, arcname=path.name)

    spec = INPUTS["echoport-backup-macmini"]
    runner: Any = types.ModuleType("generic_restore_scratch")
    exec(compile(render_runner(spec["template"], spec["inputs"]), "backup.py", "exec"), runner.__dict__)
    runner.ALLOWED_BACKUP_ROOTS = [str(tmp_path)]
    runner.minio_object = Mock()
    runner.stop_service = Mock(side_effect=AssertionError("no service stop"))
    runner.start_service = Mock(side_effect=AssertionError("no service start"))
    runner.install_restored = Mock(side_effect=AssertionError("no live restore"))
    runner.update_step = Mock()
    runner.finish_deployment = Mock()
    work = tmp_path / "work"
    runner.open_run_dir = Mock(side_effect=lambda prefix: work)
    runner.download_from_minio = lambda bucket, key, dest: shutil.copyfile(archive, dest)
    me = os.getuid()
    runner.scratch_owner = Mock(return_value=("app", "app", me, os.getgid()))
    runner.scratch_as_owner = Mock(side_effect=lambda user, group, argv: list(argv))
    env = {
        "ECHOPORT_ACTION": "restore-scratch",
        "ECHOPORT_TARGET": "app",
        "ECHOPORT_RESTORE_ID": "42",
        "ECHOPORT_KEY": "app/backup",
        "ECHOPORT_CHECKSUM": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "ECHOPORT_RESTORE_DESTINATION": "scratch",
        "ECHOPORT_RESTORE_KEEP_SCRATCH": "0",
        "ECHOPORT_RESTORE_SCRATCH_DB_PATH": str(db),
        "ECHOPORT_RESTORE_OWNER": "app:app",
        "ECHOPORT_DB_PATH": "/nonexistent/echoport-restore-scratch-needs-a-scratch-runner/db.sqlite3",
        "ECHOPORT_SERVICE_NAME": "echoport-restore-scratch-needs-a-scratch-runner!",
        "ECHOPORT_BACKUP_FILES": "",
    }
    runner.read_config_file = lambda: {"context": {"env": env}}
    return runner, live, db, env


def _scratch_dirs(live: Path) -> list[Path]:
    return sorted(p for p in live.iterdir() if p.name.startswith(".restore-scratch-"))


def test_scratch_restore_verifies_and_removes_the_copy(scratch: Any) -> None:
    runner, live, db, env = scratch
    assert runner.main() == 0
    assert db.read_bytes() == b"live database"
    assert _scratch_dirs(live) == []
    [result] = _results(runner)
    assert result["success"] is True
    assert result["destination"] == "scratch"
    assert (result["kept"], result["cleaned"]) == (False, True)
    assert result["scratch_path"].startswith(f"{live}/.restore-scratch-")
    assert result["scratch_path"].endswith("-42")
    verification = result["verification"]
    assert verification["ok"] is True
    assert verification["integrity"] == "ok"
    assert verification["tables"] == 1
    assert verification["archive_sha256"] == env["ECHOPORT_CHECKSUM"]
    runner.stop_service.assert_not_called()
    assert runner.finish_deployment.call_args.args[0] == "success"


def test_scratch_restore_keeps_the_copy_on_request(scratch: Any) -> None:
    runner, live, db, env = scratch
    env["ECHOPORT_RESTORE_KEEP_SCRATCH"] = "1"
    assert runner.main() == 0
    [result] = _results(runner)
    assert (result["kept"], result["cleaned"]) == (True, False)
    [kept] = _scratch_dirs(live)
    assert str(kept) == result["scratch_path"]
    assert [p.name for p in kept.iterdir()] == [db.name]
    assert oct(kept.stat().st_mode & 0o777) == oct(0o700)
    with closing(sqlite3.connect(f"file:{kept / db.name}?mode=ro", uri=True)) as conn:
        assert conn.execute("select count(*) from items").fetchone() == (1,)
    assert db.read_bytes() == b"live database"


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("ECHOPORT_RESTORE_DESTINATION", "live"),
        ("ECHOPORT_RESTORE_KEEP_SCRATCH", "yes"),
        ("ECHOPORT_BACKUP_FILES", "/x/settings"),
        ("ECHOPORT_RESTORE_ID", "4x"),
        ("ECHOPORT_RESTORE_SCRATCH_DB_PATH", "/etc/../x/db.sqlite3"),
        ("ECHOPORT_RESTORE_SCRATCH_DB_PATH", ""),
        ("ECHOPORT_CHECKSUM", ""),
    ],
)
def test_scratch_restore_refuses_before_any_write(scratch: Any, key: str, value: str) -> None:
    runner, live, _db, env = scratch
    env[key] = value
    assert runner.main() == 1
    assert _scratch_dirs(live) == []
    runner.scratch_as_owner.assert_not_called()
    runner.open_run_dir.assert_not_called()
    [result] = _results(runner)
    assert result["success"] is False
    assert "scratch_path" not in result


def test_scratch_restore_refuses_a_path_outside_the_roots(scratch: Any, tmp_path: Path) -> None:
    runner, _live, _db, _env = scratch
    runner.ALLOWED_BACKUP_ROOTS = [str(tmp_path / "elsewhere")]
    assert runner.main() == 1
    runner.scratch_as_owner.assert_not_called()


def test_checksum_mismatch_creates_nothing(scratch: Any) -> None:
    runner, live, _db, env = scratch
    env["ECHOPORT_CHECKSUM"] = "0" * 64
    assert runner.main() == 1
    assert _scratch_dirs(live) == []
    runner.scratch_as_owner.assert_not_called()


def test_a_differing_copy_fails_and_is_removed(scratch: Any) -> None:
    runner, live, _db, env = scratch
    env["ECHOPORT_RESTORE_KEEP_SCRATCH"] = "1"
    real_write = runner.scratch_write

    def tamper(layout: dict[str, str], archived_db: Path, user: str, group: str) -> None:
        real_write(layout, archived_db, user, group)
        with open(layout["db"], "ab") as handle:
            handle.write(b"x")

    runner.scratch_write = tamper
    assert runner.main() == 1
    assert _scratch_dirs(live) == []
    [result] = _results(runner)
    assert result["success"] is False
    assert (result["kept"], result["cleaned"]) == (False, True)


def test_an_extra_entry_fails_the_verification(scratch: Any) -> None:
    runner, live, _db, _env = scratch
    real_write = runner.scratch_write

    def extra(layout: dict[str, str], archived_db: Path, user: str, group: str) -> None:
        real_write(layout, archived_db, user, group)
        Path(layout["scratch"], "other").write_text("x")

    runner.scratch_write = extra
    assert runner.main() == 1
    assert _scratch_dirs(live) == []


def test_a_symlinked_database_is_not_followed(scratch: Any, tmp_path: Path) -> None:
    runner, live, db, _env = scratch
    outside = tmp_path / "outside.sqlite3"
    shutil.copyfile(db, outside)

    def link(layout: dict[str, str], archived_db: Path, user: str, group: str) -> None:
        os.symlink(outside, layout["db"])

    runner.scratch_write = link
    assert runner.main() == 1
    assert _scratch_dirs(live) == []
    assert outside.exists()


def test_an_existing_scratch_name_is_never_removed(scratch: Any) -> None:
    runner, _live, db, _env = scratch
    fixed = runner.scratch_layout(str(db), "42")
    Path(fixed["scratch"]).mkdir()
    (Path(fixed["scratch"]) / "keep").write_text("someone else's")
    runner.scratch_layout = Mock(return_value=fixed)
    assert runner.main() == 1
    assert (Path(fixed["scratch"]) / "keep").read_text() == "someone else's"


def test_the_owner_must_not_be_root(scratch: Any) -> None:
    _runner, *_ = scratch
    fresh: Any = types.ModuleType("fresh")
    spec = INPUTS["echoport-backup-macmini"]
    exec(compile(render_runner(spec["template"], spec["inputs"]), "backup.py", "exec"), fresh.__dict__)
    with pytest.raises(fresh.ScratchError):
        fresh.scratch_owner("root:root")
    with pytest.raises(fresh.ScratchError):
        fresh.scratch_owner("work")
    assert fresh.scratch_as_owner("work", "work", ["mkdir", "x"]) == [
        "runuser",
        "-u",
        "work",
        "-g",
        "work",
        "--",
        "mkdir",
        "x",
    ]


def test_backups_report_the_capability(scratch: Any) -> None:
    runner, *_ = scratch
    assert runner.RUNNER_CAPABILITIES == ["restore-scratch"]
    spec = INPUTS["echoport-backup-macmini"]
    assert "capabilities=RUNNER_CAPABILITIES" in render_runner(spec["template"], spec["inputs"])


def _replace_db(replacement: Any) -> Any:
    def write(layout: dict[str, str], archived_db: Path, user: str, group: str) -> None:
        replacement(Path(layout["db"]), archived_db)

    return write


def test_a_larger_copy_is_refused_without_reading_it_all(scratch: Any) -> None:
    runner, live, _db, _env = scratch
    runner.scratch_write = _replace_db(lambda path, archived: path.write_bytes(archived.read_bytes() + b"\0" * 4096))
    assert runner.main() == 1
    assert _scratch_dirs(live) == []
    [result] = _results(runner)
    assert "bytes, the archive's database" in result["error"]


def test_a_fifo_does_not_block_and_is_removed(scratch: Any) -> None:
    runner, live, _db, _env = scratch
    runner.scratch_write = _replace_db(lambda path, archived: os.mkfifo(path))
    assert runner.main() == 1
    assert _scratch_dirs(live) == []
    [result] = _results(runner)
    assert "not a regular file" in result["error"]


def test_an_archive_without_manifest_is_refused(scratch: Any, tmp_path: Path) -> None:
    runner, live, db, env = scratch
    archive = tmp_path / "legacy.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(tmp_path / "stage" / db.name, arcname=db.name)
    runner.download_from_minio = lambda bucket, key, dest: shutil.copyfile(archive, dest)
    env["ECHOPORT_CHECKSUM"] = hashlib.sha256(archive.read_bytes()).hexdigest()
    assert runner.main() == 1
    assert _scratch_dirs(live) == []
    runner.scratch_as_owner.assert_not_called()
    [result] = _results(runner)
    assert "manifest" in result["error"]


def test_a_fifo_at_the_destination_fails_at_once(scratch: Any) -> None:
    runner, live, _db, _env = scratch
    real_mkdir = runner.scratch_mkdir

    def mkdir_then_fifo(layout: dict[str, str], user: str, group: str) -> None:
        real_mkdir(layout, user, group)
        os.mkfifo(layout["db"])

    runner.scratch_mkdir = mkdir_then_fifo
    assert runner.main() == 1
    assert _scratch_dirs(live) == []
    [result] = _results(runner)
    assert "failed" in result["error"]


def test_the_read_back_streams_within_the_size(scratch: Any, tmp_path: Path) -> None:
    runner, *_ = scratch
    layout = runner.scratch_layout(str(tmp_path / "site" / "db.sqlite3"), "9")
    Path(layout["scratch"]).mkdir(mode=0o700)
    Path(layout["db"]).write_bytes(b"x" * (3 << 20))
    verify = tmp_path / "verify"
    verify.mkdir()
    with pytest.raises(runner.ScratchError, match="more than"):
        runner.scratch_read_back(layout, os.getuid(), verify, 1 << 20)
    assert (verify / "db.sqlite3").stat().st_size == (1 << 20) + 1


def test_a_step_over_time_is_killed_with_its_group(
    scratch: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, *_ = scratch
    runner.SCRATCH_STEP_TIMEOUT = 0.2
    pid_file = tmp_path / "pid"
    count_timeouts_from(monkeypatch, lambda: written(pid_file))
    script = f"sleep 60 & echo $! > {pid_file}; wait"
    with pytest.raises(runner.ScratchError, match="took longer"):
        runner._scratch_run("app", "app", ["sh", "-c", script])
    wait_ended(int(pid_file.read_text()))
