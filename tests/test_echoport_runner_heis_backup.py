"""heis-production and villakunterbunt-staging: which databases a backup accepts.

The rendered heis runner runs in-process against a directory that stands for
the host: its ssh commands run without a shell and with ``/home/heis`` mapped
there, systemd calls are only recorded and ``mc`` copies into a local bucket.
"""

from __future__ import annotations

import shlex
import shutil
import sqlite3
import subprocess
import tarfile
import types
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from tests.echoport_runner_data import INPUTS
from tests.test_echoport_runner_fresh_install import load_runner
from tests.test_echoport_runner_rollback_journal import FakeHost
from tests.test_echoport_runner_rollback_journal import _clean_database as clean_database
from tests.test_echoport_runner_rollback_journal import _runner as remote_copy_runner

HOME = "/home/heis"
DB = f"{HOME}/site/db.sqlite3"
MEDIA = f"{HOME}/site/media"
# An index named after a key: the message contains "ok", the database is damaged.
DAMAGED = "row 4 missing from index authtoken_token_key"


class Heis:
    def __init__(self, base: Path) -> None:
        self.home = base / "host" / "heis"
        self.bucket = base / "bucket"
        self.bucket.mkdir()
        self.systemd: list[str] = []
        self.integrity: str | None = None
        self.result: dict[str, Any] = {}
        clean_database(self.db)
        (self.home / "site/media").mkdir()
        (self.home / "site/media/a..b.jpg").write_bytes(b"image")
        self.runner = load_runner("heis-production-backup")
        self.runner.TEMP_DIR = str(base)
        self.runner._emit = lambda obj: None
        self.runner.emit_result = lambda **kw: self.result.update(kw)
        self.runner.ssh = self.ssh
        self.runner.scp_from_remote = lambda host, user, src, dest: shutil.copyfile(self.local(src), dest)
        self.runner.rsync_from_remote = lambda host, user, src, dest: shutil.copytree(
            self.local(src), dest, dirs_exist_ok=True
        )
        self.runner.subprocess = types.SimpleNamespace(**{**vars(subprocess), "run": self.run})

    @property
    def db(self) -> Path:
        return self.home / "site/db.sqlite3"

    def local(self, text: str) -> str:
        return text.replace(HOME, str(self.home))

    def step(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        """One remote command without a shell; deletions and copies stay below ``home``."""
        if argv[0] in {"rm", "rsync"}:
            target = Path(argv[-1])
            assert target.resolve().is_relative_to(self.home.resolve())
            if argv[0] == "rm":
                shutil.rmtree(target, ignore_errors=True)
            else:
                shutil.copytree(argv[-2], target, dirs_exist_ok=True)
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.run(argv, capture_output=True, text=True)

    def ssh(self, host: str, user: str, cmd: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        if cmd.startswith(("systemctl ", "systemd-run ")):
            self.systemd.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd.startswith("readlink -f "):
            return subprocess.CompletedProcess(cmd, 0, shlex.split(cmd)[2] + "\n", "")
        result = subprocess.CompletedProcess(cmd, 0, "", "")
        for step in cmd.split(" && "):
            result = self.step([self.local(word) for word in shlex.split(step)])
            if result.returncode != 0:
                break
        if check and result.returncode != 0:
            raise subprocess.CalledProcessError(result.returncode, cmd, result.stdout, result.stderr)
        return result

    def run(self, argv: Any, *args: Any, **kwargs: Any) -> Any:
        if argv[0] == self.runner.MC_PATH:
            if argv[1] == "cp":
                shutil.copyfile(argv[2], self.bucket / Path(argv[3]).name)
            return subprocess.CompletedProcess(argv, 0, "", "")
        if self.integrity is not None and "integrity_check" in argv[-1]:
            return subprocess.CompletedProcess(argv, 0, self.integrity + "\n", "")
        return subprocess.run(argv, *args, **kwargs)

    def backup(self) -> int:
        result: int = self.runner.backup(
            "heis.example.invalid", "root", DB, [MEDIA], ["heis.service"], "backups", "heis-production/x", "x"
        )
        return result


@pytest.fixture
def heis(tmp_path: Path) -> Heis:
    return Heis(tmp_path)


def test_heis_backs_up_database_and_media(heis: Heis, tmp_path: Path) -> None:
    assert heis.backup() == 0
    assert heis.result["success"] is True

    extracted = tmp_path / "extracted"
    with tarfile.open(heis.bucket / "x.tar.gz") as tar:
        tar.extractall(extracted, filter="data")
    with closing(sqlite3.connect(extracted / "db_backup.sqlite3")) as copy:
        assert copy.execute("SELECT v FROM t").fetchall() == [("committed",)]
    assert (extracted / "media/a..b.jpg").read_bytes() == b"image"


@pytest.mark.parametrize("state", ["missing", "empty"])
def test_heis_refuses_a_lost_database_before_the_service_stops(heis: Heis, state: str) -> None:
    heis.db.unlink()
    if state == "empty":
        heis.db.touch()

    assert heis.backup() == 1
    assert heis.result["success"] is False
    assert "Database file is missing" in heis.result["error"]
    assert heis.db.exists() is (state == "empty")
    assert not any("heis.service" in call for call in heis.systemd)
    assert list(heis.bucket.iterdir()) == []


def test_heis_never_creates_a_database_that_vanishes_after_the_check(heis: Heis) -> None:
    def vanish(host: str, user: str, path: str) -> None:
        heis.db.unlink()

    heis.runner.require_database_file = vanish

    assert heis.backup() == 1
    assert "Remote snapshot failed" in heis.result["error"]
    assert not heis.db.exists()
    assert "systemctl start heis.service" in heis.systemd
    assert list(heis.bucket.iterdir()) == []


def test_heis_refuses_a_damaged_database_whose_message_contains_ok(heis: Heis) -> None:
    heis.integrity = DAMAGED

    assert heis.backup() == 1
    assert heis.result["error"] == f"Database integrity check failed: {DAMAGED}"
    assert list(heis.bucket.iterdir()) == []


@pytest.mark.parametrize(("output", "expected"), [("ok", 0), (DAMAGED, 1)])
def test_villakunterbunt_accepts_only_exactly_ok(tmp_path: Path, output: str, expected: int) -> None:
    db = "/home/villakunterbunt/data/db.sqlite3"
    host = FakeHost(tmp_path / "remote")
    clean_database(host.local(db))
    runner = remote_copy_runner(tmp_path, host, INPUTS["villakunterbunt-staging-backup"])
    runner.TEMP_DIR = str(tmp_path)
    results: dict[str, Any] = {}
    runner.emit_result = lambda **kw: results.update(kw)
    run = runner.subprocess.run

    def answer(argv: Any, *args: Any, **kwargs: Any) -> Any:
        if "integrity_check" in argv[-1]:
            return subprocess.CompletedProcess(argv, 0, output + "\n", "")
        return run(argv, *args, **kwargs)

    runner.subprocess.run = answer

    code = runner.backup(
        "staging.example.invalid", "root", db, [], ["vk.service"], "backups", "villakunterbunt-staging/x", "x"
    )

    assert code == expected
    assert results["success"] is (expected == 0)
    if expected:
        assert results["error"] == f"Database integrity check failed: {DAMAGED}"
        assert list(runner.bucket.iterdir()) == []
