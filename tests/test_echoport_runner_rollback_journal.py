"""The marina runner template (marina staging/production, durchreiche) and a hot rollback journal.

A writer that dies in the middle of a transaction leaves ``<db>-journal``
next to a database file that may already hold the transaction's pages. The
backup must copy that journal too, so the local ``sqlite3 .backup`` rolls the
transaction back. The copy (``scp -f``) is also the existence check: only
scp's own "No such file or directory" for the journal means absent; any other
failure (a guard refusal, another lookup error, a lost connection) or a
journal that does not arrive fails the run.

The rendered script runs in-process against a fake host: a directory that
stands for the remote filesystem, with ``ssh``/``scp`` replaced by file
operations on it and ``mc`` by a local "bucket" directory.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import shlex
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import types
from pathlib import Path
from typing import Any

import pytest

from ops_deploy.base.echoport_command_guard import _guard_module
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

    def local(self, remote: str) -> Path:
        return self.root / remote.lstrip("/")

    def ssh(self, cmd: str) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        argv = shlex.split(cmd)
        if argv[0] == "systemctl":
            self.running = argv[1] == "start"
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0] == "readlink":
            return subprocess.CompletedProcess(argv, 0, argv[2] + "\n", "")
        if argv[0] == "test":
            path = self.local(argv[2])
            ok = path.is_dir() if argv[1] == "-d" else path.exists()
            return subprocess.CompletedProcess(argv, 0 if ok else 1, "", "")
        if argv[0] == "rm" and argv[1] == "-f":
            for path_name in argv[2:]:
                self.local(path_name).unlink(missing_ok=True)
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0] == "mv":
            self.local(argv[1]).replace(self.local(argv[2]))
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0] == "chown":
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0] == "mkdir":
            self.local(argv[2]).mkdir(exist_ok=True)
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(f"unexpected remote command: {argv}")


def _runner(tmp_path: Path, host: FakeHost, spec: Any = SPEC) -> Any:
    text = render_runner(spec["template"], spec["inputs"])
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

    def scp_to_remote(remote_host: str, remote_user: str, local_path: str, remote_path: str) -> None:
        host.calls.append(f"scp-to {remote_path}")
        shutil.copyfile(local_path, host.local(remote_path))

    real_run = subprocess.run

    def run(argv: Any, *args: Any, **kwargs: Any) -> Any:
        if argv and argv[0] == module.MC_PATH:
            host.calls.append(f"mc {argv[1]}")
            if argv[1] == "cp":
                if Path(argv[2]).is_file():
                    shutil.copyfile(argv[2], bucket / Path(argv[3]).name)
                else:
                    shutil.copyfile(bucket / Path(argv[2]).name, argv[3])
            return subprocess.CompletedProcess(argv, 0, "", "")
        return real_run(argv, *args, **kwargs)

    if hasattr(module, "run_bounded"):  # the marina template; villakunterbunt calls subprocess.run
        module.run_real = module.run_bounded
        module.run_bounded = lambda command: run(command, capture_output=True, text=True)
    module.open_run_dir = open_run_dir
    module.ssh = ssh
    module.scp_from_remote = scp_from_remote
    module.scp_to_remote = scp_to_remote
    module.subprocess = types.SimpleNamespace(**{**vars(subprocess), "run": run})
    module.emit_step = lambda name, state, message="": None
    module.emit_result = lambda **kw: None
    module.finish_stdout = lambda status, message=None: None
    module.bucket = bucket
    return module


ROWS = 400
COMMITTED = ["committed"] * ROWS


@functools.cache
def _crashed_files() -> tuple[bytes, bytes]:
    """The database file and its journal, for :func:`_crashed_database`: made once per process."""

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "db"
        writer = sqlite3.connect(path, isolation_level=None)
        writer.execute("PRAGMA journal_mode=DELETE")
        writer.execute("PRAGMA page_size=1024")
        writer.execute("CREATE TABLE t (v TEXT)")
        writer.executemany("INSERT INTO t VALUES (?)", [("committed",) for _ in range(ROWS)])
        writer.execute("PRAGMA cache_size=1")
        writer.execute("PRAGMA cache_spill=1")
        writer.execute("BEGIN")
        writer.execute("UPDATE t SET v = 'uncommitted-' || rowid || '-' || hex(randomblob(40))")
        database, journal = path.read_bytes(), Path(f"{path}-journal").read_bytes()
        writer.execute("ROLLBACK")
        writer.close()
        assert journal
        without_journal = Path(directory) / "without-journal"
        without_journal.write_bytes(database)
        with contextlib.suppress(sqlite3.DatabaseError):  # a torn file is just as wrong
            assert _rows(without_journal) != COMMITTED
    return database, journal


def _crashed_database(path: Path) -> None:
    """A rollback-journal database caught in the middle of a transaction.

    ``ROWS`` committed rows fill many pages; the open transaction rewrites
    every one of them, and a tiny page cache spills those changed pages into
    the database file. The files are read while the transaction is open,
    which is what a writer that dies at that moment leaves behind. The
    fixture checks that the database file without its journal does not read
    as the committed state, so the journal really matters.
    """
    database, journal = _crashed_files()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(database)
    Path(f"{path}-journal").write_bytes(journal)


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


class RestoreHost(FakeHost):
    """Run each simulated SSH/SCP action through the installed guard's policy."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.started_rows: list[str] | None = None
        self.guard = _guard_module()
        self.policy_values: dict[str, Any] = {
            "units": ["marina.service"],
            "path_roots": [{"path": "/home/marina/site", "owner": "marina:marina"}],
            "sqlite_snapshots": [
                {
                    "database": DB,
                    "owner": "marina:marina",
                    "temp_dir": "/var/tmp/echoport-marina-restore.XXXXXX",
                }
            ],
        }

    def check(self, cmd: str) -> None:
        try:
            self.guard.check(
                cmd,
                self.guard.Policy.from_dict(self.policy_values),
                realpath=self.realpath,
                lstat=lambda path: self.local(path).lstat(),
            )
        except self.guard.Refused as exc:
            raise subprocess.CalledProcessError(1, cmd, "", REFUSED) from exc

    def realpath(self, path: str) -> str:
        return "/" + self.local(path).resolve().relative_to(self.root.resolve()).as_posix()

    def ssh(self, cmd: str) -> subprocess.CompletedProcess[str]:
        self.check(cmd)
        argv = shlex.split(cmd)
        if argv[0] == "readlink":
            self.calls.append(cmd)
            canonical = self.realpath(argv[2])
            return subprocess.CompletedProcess(argv, 0, canonical + "\n", "")
        if argv[0] == "mktemp":
            self.calls.append(cmd)
            name = argv[2].removesuffix("XXXXXX") + "abc123"
            self.local(name).mkdir(mode=0o700, parents=True)
            return subprocess.CompletedProcess(argv, 0, name + "\n", "")
        if argv[0] == "runuser":
            self.calls.append(cmd)
            remote_dest = shlex.split(argv[7])[1]
            local = [argv[4], str(self.local(argv[5])), argv[6], f".backup '{self.local(remote_dest)}'"]
            return subprocess.run(local, capture_output=True, text=True, check=False)
        if argv[:3] == ["rm", "-rf", "--"]:
            self.calls.append(cmd)
            shutil.rmtree(self.local(argv[3]))
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] == ["systemctl", "start"]:
            self.started_rows = _rows(self.local(DB))
        return super().ssh(cmd)


@pytest.fixture
def restore_host(tmp_path: Path) -> RestoreHost:
    return RestoreHost(tmp_path / "remote")


def _restore_runner(tmp_path: Path, host: RestoreHost) -> Any:
    runner = _runner(tmp_path, host)
    for mode, name, path_index in (("-f", "scp_from_remote", 2), ("-t", "scp_to_remote", 3)):
        real = getattr(runner, name)

        def guarded(*args: str, mode: str = mode, path_index: int = path_index, real: Any = real) -> None:
            host.check(f"scp {mode} {shlex.quote(args[path_index])}")
            real(*args)

        setattr(runner, name, guarded)
    return runner


RESTORED = ["restored!"] * ROWS


def _restore_archive(tmp_path: Path, runner: Any, *, media: bool = False, invalid: str = "") -> Path:
    source = tmp_path / "source.sqlite3"
    with contextlib.closing(sqlite3.connect(source)) as db:
        db.execute("PRAGMA page_size=1024")
        db.execute("CREATE TABLE t (v TEXT)")
        db.executemany("INSERT INTO t VALUES (?)", [("restored!",)] * ROWS)
        db.commit()
    if invalid == "corrupt":
        source.write_bytes(b"not SQLite" * 100)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "database": {"filename": "db_backup.sqlite3"},
                "files": ["/home/marina/site/media"] if media else [],
            }
        )
    )
    archive = runner.bucket / "restore.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(source, arcname="db_backup.sqlite3")
        tar.add(manifest, arcname=manifest.name)
        if invalid == "sidecar":
            tar.add(source, arcname="db_backup.sqlite3-wal")
        if media:
            (tmp_path / "media").mkdir()
            tar.add(tmp_path / "media", arcname="media")
    return Path(archive)


def _restore(runner: Any, archive: Path) -> int:
    result: int = runner.restore(
        "marina.example.invalid",
        "root",
        DB,
        [],
        "marina.service",
        "marina:marina",
        "backups",
        f"marina-production/{archive.name}",
        hashlib.sha256(archive.read_bytes()).hexdigest(),
    )
    return result


def test_restore_reopens_only_rows_from_backup(tmp_path: Path, restore_host: RestoreHost) -> None:
    target = restore_host.local(DB)
    _crashed_database(target)
    runner = _restore_runner(tmp_path, restore_host)

    assert _restore(runner, _restore_archive(tmp_path, runner)) == 0
    assert restore_host.running
    assert restore_host.started_rows == RESTORED
    assert _rows(target) == RESTORED
    assert not Path(f"{target}-journal").exists()


@pytest.mark.parametrize("invalid", ["sidecar", "corrupt"])
def test_restore_rejects_an_invalid_image_before_contacting_host(
    tmp_path: Path, restore_host: RestoreHost, invalid: str
) -> None:
    runner = _restore_runner(tmp_path, restore_host)

    assert _restore(runner, _restore_archive(tmp_path, runner, invalid=invalid)) == 1
    assert restore_host.calls == ["mc cp"]
    assert restore_host.running


def test_restore_leaves_the_old_generation_intact_if_recovery_is_refused(
    tmp_path: Path, restore_host: RestoreHost
) -> None:
    target = restore_host.local(DB)
    _crashed_database(target)
    journal = Path(f"{target}-journal")
    old_files = target.read_bytes(), journal.read_bytes()
    runner = _restore_runner(tmp_path, restore_host)
    del restore_host.policy_values["sqlite_snapshots"]

    assert _restore(runner, _restore_archive(tmp_path, runner)) == 1
    assert (target.read_bytes(), journal.read_bytes()) == old_files
    assert not restore_host.running
    assert not any(call.startswith(("mv ", "scp-to ")) for call in restore_host.calls)


def test_restore_refuses_an_orphaned_sidecar(tmp_path: Path, restore_host: RestoreHost) -> None:
    target = restore_host.local(DB)
    _crashed_database(target)
    target.unlink()
    runner = _restore_runner(tmp_path, restore_host)

    assert _restore(runner, _restore_archive(tmp_path, runner)) == 1
    assert Path(f"{target}-journal").is_file()
    assert not target.exists()
    assert not restore_host.running


def test_restore_to_a_missing_database_without_sidecars(tmp_path: Path, restore_host: RestoreHost) -> None:
    restore_host.local(DB).parent.mkdir(parents=True)
    runner = _restore_runner(tmp_path, restore_host)

    assert _restore(runner, _restore_archive(tmp_path, runner)) == 0
    assert restore_host.started_rows == RESTORED


@pytest.mark.parametrize("when", ["before-switch", "lost-reply", "after-switch"])
def test_restore_restart_after_switch_failure(tmp_path: Path, restore_host: RestoreHost, when: str) -> None:
    target = restore_host.local(DB)
    _crashed_database(target)
    runner = _restore_runner(tmp_path, restore_host)
    real = runner.ssh

    def ssh(remote_host: str, remote_user: str, cmd: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        if when == "before-switch" and cmd.startswith("chown marina:marina /home/marina/site/db.sqlite3.tmp"):
            raise subprocess.CalledProcessError(1, cmd, "", REFUSED)
        if when == "after-switch" and cmd.startswith("mkdir -p "):
            raise subprocess.CalledProcessError(1, cmd, "", REFUSED)
        result: subprocess.CompletedProcess[str] = real(remote_host, remote_user, cmd, check=check)
        if when == "lost-reply" and cmd.startswith("mv "):
            raise subprocess.CalledProcessError(255, cmd, "", "Connection reset by peer")
        return result

    runner.ssh = ssh
    archive = _restore_archive(tmp_path, runner, media=when == "after-switch")
    assert _restore(runner, archive) == 1
    expected = COMMITTED if when == "before-switch" else RESTORED
    assert _rows(target) == expected
    assert restore_host.running is (when != "lost-reply")
    assert restore_host.started_rows == (None if when == "lost-reply" else expected)


def test_restore_refuses_to_discard_a_remaining_wal(tmp_path: Path, restore_host: RestoreHost) -> None:
    source = tmp_path / "source-wal.sqlite3"
    target = restore_host.local(DB)
    target.parent.mkdir(parents=True)
    with contextlib.closing(sqlite3.connect(source)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE t (v TEXT)")
        db.commit()
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        db.execute("INSERT INTO t VALUES ('committed-in-wal')")
        db.commit()
        for suffix in ("", "-wal", "-shm"):
            shutil.copyfile(f"{source}{suffix}", f"{target}{suffix}")
    runner = _restore_runner(tmp_path, restore_host)

    failures: list[str] = []

    def emit_step(name: str, state: str, message: str = "") -> None:
        if name == "clean_wal" and state == "failure":
            failures.append(message)

    runner.emit_step = emit_step
    with contextlib.closing(sqlite3.connect(target)) as reader:
        # A connection still holding a read lock keeps the old WAL in place.
        reader.execute("BEGIN")
        assert reader.execute("SELECT v FROM t").fetchall() == [("committed-in-wal",)]
        assert _restore(runner, _restore_archive(tmp_path, runner)) == 1
        assert Path(f"{target}-wal").is_file()
    assert len(failures) == 1
    assert "SQLite sidecars remain after recovery" in failures[0]
    assert not restore_host.running
    assert not any(call.startswith(("mv ", "scp-to ")) for call in restore_host.calls)
    assert _rows(target) == ["committed-in-wal"]


def test_live_operations_share_the_runner_lock(tmp_path: Path, host: FakeHost) -> None:
    runner = _runner(tmp_path, host)
    runner.WORK_DIR = str(tmp_path)
    runner.prepare_work_dir = lambda: tmp_path.stat().st_dev

    def first_operation() -> int:
        with pytest.raises(RuntimeError, match="already running"):
            runner.run_live(lambda: pytest.fail("overlapping operation ran"))
        return 0

    assert runner.run_live(first_operation) == 0
    assert runner.run_live(lambda: 0) == 0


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


def test_a_missing_journal_is_told_by_scp_and_skipped(tmp_path: Path, host: FakeHost) -> None:
    _clean_database(host.local(DB))
    runner = _runner(tmp_path, host)

    assert _backup(runner) == 0
    assert f"scp-from {DB}-journal" in host.calls
    assert not any(call.startswith("test -e") for call in host.calls)
    assert _archived_rows(tmp_path, runner) == ["committed"]


def _failing_journal_copy(runner: Any, returncode: int, stderr: str) -> None:
    real = runner.scp_from_remote

    def failing(remote_host: str, remote_user: str, remote_path: str, local_path: str) -> None:
        if remote_path == f"{DB}-journal":
            runner.journal_attempts = getattr(runner, "journal_attempts", 0) + 1
            raise subprocess.CalledProcessError(returncode, "scp", "", stderr)
        real(remote_host, remote_user, remote_path, local_path)

    runner.scp_from_remote = failing


WARNING = "** WARNING: connection is not using a post-quantum key exchange algorithm.\n"
ENOENT = f"scp: {DB}-journal: No such file or directory\n"


@pytest.mark.parametrize(
    ("returncode", "stderr"),
    [
        pytest.param(1, ENOENT, id="enoent"),
        pytest.param(1, WARNING + ENOENT, id="enoent-after-openssh-warning"),
        pytest.param(1, ENOENT + WARNING + "** this session may be decrypted later\n", id="enoent-before-warnings"),
    ],
)
def test_only_scps_enoent_for_the_journal_means_absent(
    tmp_path: Path, host: FakeHost, returncode: int, stderr: str
) -> None:
    _clean_database(host.local(DB))
    runner = _runner(tmp_path, host)
    _failing_journal_copy(runner, returncode, stderr)

    assert _backup(runner) == 0
    assert runner.journal_attempts == 1
    assert _archived_rows(tmp_path, runner) == ["committed"]


@pytest.mark.parametrize(
    ("returncode", "stderr"),
    [
        pytest.param(1, f"scp: {DB}-journal: Permission denied\n", id="eacces"),
        pytest.param(1, f"scp: {DB}-journal: Too many levels of symbolic links\n", id="eloop"),
        pytest.param(1, f"scp: {DB}-journal: Input/output error\n", id="eio"),
        pytest.param(1, "", id="exit-1-without-a-word"),
        pytest.param(1, WARNING, id="only-an-openssh-warning"),
        pytest.param(1, REFUSED + "\n", id="guard-refusal"),
        pytest.param(1, "echoport-remote-command-guard: policy error\n", id="guard-policy-error"),
        pytest.param(127, "echoport-remote-command-guard: cannot run scp: No such file or directory\n", id="no-scp"),
        pytest.param(1, "scp: /home/marina/site/other-journal: No such file or directory\n", id="enoent-other-path"),
        pytest.param(1, ENOENT + "lost connection\n", id="enoent-plus-more"),
        pytest.param(2, ENOENT, id="enoent-wrong-exit"),
        pytest.param(255, "Connection reset by peer\n", id="lost-connection"),
    ],
)
def test_any_other_failure_fails_the_backup(tmp_path: Path, host: FakeHost, returncode: int, stderr: str) -> None:
    _clean_database(host.local(DB))
    runner = _runner(tmp_path, host)
    _failing_journal_copy(runner, returncode, stderr)

    assert _backup(runner) == 1
    assert not (runner.bucket / "x.tar.gz").exists()
    assert host.running


def test_a_present_journal_that_cannot_be_looked_up_fails_the_backup(tmp_path: Path, host: FakeHost) -> None:
    """The review's case: `test -e` read an EACCES lookup as "absent"."""
    _crashed_database(host.local(DB))
    runner = _runner(tmp_path, host)
    _failing_journal_copy(runner, 1, f"scp: {DB}-journal: Permission denied\n")

    assert _backup(runner) == 1
    assert not (runner.bucket / "x.tar.gz").exists()
    assert host.running


def test_a_journal_that_does_not_arrive_fails_the_backup(tmp_path: Path, host: FakeHost) -> None:
    _crashed_database(host.local(DB))
    runner = _runner(tmp_path, host)
    real = runner.scp_from_remote

    def silent(remote_host: str, remote_user: str, remote_path: str, local_path: str) -> None:
        if remote_path.endswith("-journal"):
            return  # exit 0, nothing written
        real(remote_host, remote_user, remote_path, local_path)

    runner.scp_from_remote = silent
    assert _backup(runner) == 1
    assert not (runner.bucket / "x.tar.gz").exists()
    assert host.running


MEDIA = "/home/marina/site/media"


@pytest.mark.parametrize("probe", ["readlink", "test -e", "test -d", "missing", "present"])
def test_a_media_directory_that_cannot_be_checked_fails_the_backup(tmp_path: Path, host: FakeHost, probe: str) -> None:
    """Never a database-only archive that reports success."""
    _clean_database(host.local(DB))
    if probe != "missing":
        host.local(MEDIA).mkdir()
        (host.local(MEDIA) / "a..b.jpg").write_bytes(b"image")
    runner = _runner(tmp_path, host)
    results: list[dict[str, Any]] = []
    runner.emit_result = lambda **kw: results.append(kw)
    runner.rsync_from_remote = lambda h, u, src, dest: shutil.copytree(host.local(src), dest, dirs_exist_ok=True)
    real = runner.ssh

    def ssh(remote_host: str, remote_user: str, cmd: str, check: bool = True) -> Any:
        if cmd.startswith(probe) and cmd.endswith(MEDIA):
            raise subprocess.CalledProcessError(255, cmd, "", "Connection reset by peer")
        return real(remote_host, remote_user, cmd, check=check)

    runner.ssh = ssh
    code = runner.backup(
        "marina.example.invalid", "root", DB, [MEDIA], "marina.service", "backups", "marina-production/x", "x"
    )

    if probe == "present":
        assert code == 0
        with tarfile.open(runner.bucket / "x.tar.gz") as tar:
            manifest = tar.extractfile("manifest.json")
            assert manifest is not None
            assert json.load(manifest)["files"] == [MEDIA]
            assert "media/a..b.jpg" in tar.getnames()
        return
    assert code == 1
    assert [result["success"] for result in results] == [False]
    assert MEDIA in results[0]["error"]
    assert not any(call.startswith("systemctl") for call in host.calls)  # the site stays up
    assert list(runner.bucket.iterdir()) == []
