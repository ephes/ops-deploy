"""The Zulip backup runner's own parts: attachments, counting rows of large tables, checking the restore."""

from __future__ import annotations

import stat
from pathlib import Path
from types import ModuleType

import pytest

from ops_deploy.services._echoport_runner.render import render_runner
from tests.echoport_runner_data import INPUTS

SECRET = "fixture-s3-secret"
FAKE_RCLONE = """#!/usr/bin/env python3
import json, os, shutil, sys
from pathlib import Path
root = Path(__file__).parent.parent / "s3"
assert os.environ["RCLONE_CONFIG_AVATARS_SECRET_ACCESS_KEY"] == "fixture-s3-secret"
assert "fixture-s3-secret" not in " ".join(sys.argv)
args = [arg for arg in sys.argv[1:] if not arg.startswith("--")]
bucket = root / args[1].removeprefix("avatars:")
files = [path for path in bucket.rglob("*") if path.is_file()]
if args[0] == "size":
    print(json.dumps({"count": len(files), "bytes": sum(path.stat().st_size for path in files)}))
elif args[0] == "copy":
    shutil.copytree(bucket, args[2], dirs_exist_ok=True)
else:
    sys.exit("unexpected " + args[0])
"""


def executable(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@pytest.fixture
def runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = INPUTS["zulip-backup"]
    module = ModuleType("zulip_backup")
    module.__file__ = str(tmp_path / "zulip_backup.py")
    exec(compile(render_runner(spec["template"], spec["inputs"]), "zulip_backup.py", "exec"), module.__dict__)
    (tmp_path / "bin").mkdir()
    for bucket, name, text in (("zulip-uploads", "2/ab/note.txt", "hello"), ("zulip-avatars", "2/face.png", "png")):
        path = tmp_path / "s3" / bucket / name
        path.parent.mkdir(parents=True)
        path.write_text(text)
    executable(tmp_path / "bin/rclone", FAKE_RCLONE)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin")
    env = tmp_path / "avatars.env"
    env.write_text(f"RCLONE_CONFIG_AVATARS_TYPE=s3\nRCLONE_CONFIG_AVATARS_SECRET_ACCESS_KEY={SECRET}\nOTHER=no\n")
    monkeypatch.setattr(module, "RCLONE_ENV_FILE", env)
    return module


def test_copies_both_buckets(runner: ModuleType, tmp_path: Path) -> None:
    sizes = runner.copy_files(tmp_path / "files")
    assert sizes == {"uploads": {"objects": 1, "bytes": 5}, "avatars": {"objects": 1, "bytes": 3}}
    assert (tmp_path / "files/uploads/2/ab/note.txt").read_text() == "hello"
    assert (tmp_path / "files/avatars/2/face.png").read_text() == "png"


def test_more_than_the_limit_fails_instead_of_leaving_files_out(
    runner: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner, "MAX_FILES_BYTES", 7)
    with pytest.raises(RuntimeError, match="more than the limit"):
        runner.copy_files(tmp_path / "files")
    assert not (tmp_path / "files").exists()


def test_names_attachments_the_archive_lacks(
    runner: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner.copy_files(tmp_path / "files")
    monkeypatch.setattr(runner, "psql_value", lambda sql, database: "2/ab/note.txt\n2/cd/lost.pdf")
    assert runner.missing_attachments("scratch", tmp_path / "files/uploads") == ["2/cd/lost.pdf"]


def test_counts_rows_as_copy_writes_them(runner: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A value can hold U+2028 or a carriage return, which are no line ends for COPY.
    text = "SET x;\nCOPY zulip.{table} (id, content) FROM stdin;\n1\ta\u2028b\n2\tc\rd\n\\.\n\nSELECT 1;\n"
    script = (
        "#!/usr/bin/env python3\nimport sys\n"
        "table = next(a for a in sys.argv if a.startswith('--table=')).split('=')[1]\n"
        "if table == 'broken': sys.exit(1)\n"
        f"sys.stdout.buffer.write({text!r}.replace('{{table}}', table).encode())\n"
    )
    executable(tmp_path / "bin/pg_restore", script)
    monkeypatch.setattr(runner, "COUNTED_TABLES", ["zerver_message", "zerver_realm"])
    assert runner.dump_row_counts(tmp_path / "dump") == {"zerver_message": 2, "zerver_realm": 2}
    monkeypatch.setattr(runner, "COUNTED_TABLES", ["broken"])
    with pytest.raises(RuntimeError, match="broken"):
        runner.dump_row_counts(tmp_path / "dump")


def test_configuration_is_copied_for_root_only(
    runner: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "etc"
    source.mkdir()
    for name in runner.CONFIG_FILES:
        (source / name).write_text(name)
    monkeypatch.setattr(runner, "CONFIG_DIR", source)
    runner.copy_config(tmp_path / "config")
    assert {path.name for path in (tmp_path / "config").iterdir()} == set(runner.CONFIG_FILES)
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in (tmp_path / "config").iterdir())
