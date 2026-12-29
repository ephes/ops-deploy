"""Helpers for the backup/restore port tests: planned settings and the host scripts run locally.

The script tests run a planned ``backup.sh``/``restore.sh`` with bash in a
temporary tree. Commands that need root or a service manager are recording
stubs inserted between the shared helpers and the script body. They need GNU
find, sha256sum, stat and rsync, as on the Linux targets.
"""

from __future__ import annotations

import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tarfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

import pytest


def lock_stub() -> str:
    """macOS has the same advisory lock syscall, without the util-linux CLI."""
    if shutil.which("flock") is not None:
        return ""
    return (
        f"flock() {{ {shlex.quote(sys.executable)} -c 'import fcntl, sys; "
        'fcntl.flock(int(sys.argv[1]), fcntl.LOCK_EX | fcntl.LOCK_NB)\' "$2"; }\n'
    )


def _gnu() -> bool:
    if shutil.which("rsync") is None or shutil.which("sqlite3") is None:
        return False
    probe = subprocess.run(["find", ".", "-maxdepth", "0", "-printf", "%p"], capture_output=True, text=True)
    return probe.returncode == 0 and probe.stdout == "."


needs_gnu = pytest.mark.skipif(not _gnu(), reason="needs GNU find, rsync and sqlite3, as on the Linux targets")

needs_sqlite = pytest.mark.skipif(shutil.which("sqlite3") is None, reason="needs the sqlite3 CLI")
needs_rsync = pytest.mark.skipif(shutil.which("rsync") is None, reason="needs rsync")

# Root-only helpers and service commands, recorded in $LOG.
STUBS = r"""
ensure_dir() { mkdir -p "$4"; chmod "$3" "$4"; }
set_attrs() { chmod "$3" "$4"; }
copy_file() { local dest=$5; [ -d "$dest" ] && dest="$dest/$(basename "$4")"; cp "$4" "$dest"; chmod "$3" "$dest"; }
chown_tree() { printf 'chown_tree %s\n' "$*" >>"$LOG"; }
chown() { printf 'chown %s\n' "$*" >>"$LOG"; }
systemctl() {
    printf 'systemctl %s\n' "$*" >>"$LOG"
    case $1 in
        stop) [ -z "${SYSTEMCTL_STOP_FAILS:-}" ] ;;
        is-active) printf 'active\n' ;;
        *) return 0 ;;
    esac
}
curl() {
    printf 'curl %s\n' "$*" >>"$LOG"
    local out=""
    while [ $# -gt 0 ]; do [ "$1" = -o ] && out=$2; shift; done
    [ -z "$out" ] || printf '%s' "${CURL_BODY:-}" >"$out"
    printf '%s' "${CURL_CODE:-200}"
}
runuser() { printf 'runuser %s\n' "$*" >>"$LOG"; shift 3; [ -z "${RUNUSER_FAILS:-}" ] || return 1; }
ROUTE_GUARD=(true)
"""


# Run the SQLite reader as this test user and record the requested identity.
SQLITE_READER = r"""
stat() { if [[ "$1 $2" == '-Lc %U' ]]; then echo dbowner; else command stat "$@"; fi; }
runuser() {
    [[ "$1 $2 $3" == '-u dbowner --' ]] || return 1
    printf '%s\n' "$2" >>"${LOG}.sqlite-user"
    shift 3
    export TMPDIR="${LOG%/*}"
    if declare -F sqlite3 >/dev/null; then export -f sqlite3; fi
    "$@"
}
"""


def damage(path: Path) -> None:
    """Other content with the same size and time, which rsync's quick check takes for the same file."""
    before = path.stat()
    path.write_bytes(b"#" * before.st_size)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))


def assignments(command: str) -> dict[str, str]:
    """The ``NAME=value`` lines in front of a script body (arrays as their raw text)."""

    values = {}
    for line in command.splitlines():
        name, sep, value = line.partition("=")
        if sep and name.isidentifier() and name.isupper():
            try:
                values[name] = value if value.startswith("(") else shlex.split(value)[0] if value else ""
            except ValueError:  # the first line of a multi-line value
                continue
    return values


def run_script(
    command: str, body: Path, tmp_path: Path, *, stubs: str = "", stdin: str | None = None, **env: str
) -> subprocess.CompletedProcess[str]:
    """``command`` (as planned) with :data:`STUBS` and ``stubs`` between the shared helpers and ``body``.

    ``stdin``: what the script reads on its standard input (a ``secret_stdin`` password line).
    """

    text = body.read_text().rstrip()
    head, sep, tail = command.rpartition(text)
    assert sep, "script body not found"
    return subprocess.run(
        ["bash", "-c", head + STUBS + stubs + sep + tail],
        capture_output=True,
        text=True,
        # A test file name may be invalid UTF-8 and appear in an error message.
        errors="surrogateescape",
        input=stdin,
        # COPYFILE_DISABLE: macOS tar would add AppleDouble ``._`` entries.
        # LANG: without a locale, macOS bash's ``LC_ALL=C sort`` may crash (tests/conftest.py).
        env={
            "PATH": os.environ["PATH"],
            "LANG": "C",
            "LOG": str(tmp_path / "calls.log"),
            "COPYFILE_DISABLE": "1",
            **env,
        },
    )


def archive_selection(archive: Path, case: str) -> str:
    """Only the supplied archive can pass the dry run."""
    root = archive.parent
    if case == "search-error":
        archive.unlink()
        root.rename(root.with_name("elsewhere"))
        root.touch()  # ENOTDIR even when the tests run as root.
    elif case == "empty":
        archive.unlink()
    elif case == "explicit":
        newer = root / "newer.tar.gz"
        newer.touch()
        os.utime(archive, (1, 1))
        return archive.name
    else:
        # Long names push the old ls/find output well past a pipe buffer.
        for n in range(1024):
            (root / f"{n:04}-{'x' * 128}.tar.gz").touch()
        (root / "zz older but last by name.tar.gz").touch()
        timestamp = 2_000_000_000_000_000_000
        for path in (root / "runner up.tar.gz", archive):
            path.touch()
            os.utime(path, ns=(timestamp, timestamp))
        nested = root / "nested.tar.gz"
        nested.mkdir()
        (nested / "newer.tar.gz").touch()
        link = root / "symlink.tar.gz"
        link.symlink_to(archive)
        hidden = root / ".upload.tar.gz"
        hidden.touch()
        for path in (nested, nested / "newer.tar.gz", link, hidden):
            os.utime(path, ns=(timestamp + 1000, timestamp + 1000), follow_symlinks=False)
    return "latest"


def check_archive_selection(done: subprocess.CompletedProcess[str], case: str) -> None:
    if case in ("empty", "search-error"):
        assert done.returncode != 0
        message = "No backup archives were found" if case == "empty" else "Cannot search for backup archives"
        assert message in done.stderr, done.stderr
    else:
        assert done.returncode == 0, done.stderr


def check_archive_publication(command: str, root: Path, name: str) -> None:
    """Exercise the planned pack step with a short write, a successful retry and a name collision."""
    directory = root / name
    directory.mkdir(parents=True)
    (directory / "payload").write_text("first")
    old = root / "manual-20000101T000000.tar.gz"
    old.write_bytes(b"previous")
    archive = root / f"{name}.tar.gz"

    # Write a few bytes to tar's actual output, then simulate a full disk.
    # While the partial file exists, record what a concurrent restore would see.
    short_write = """
tar() {
    while [ "$1" != -czf ]; do shift; done
    printf partial > "$2"
    ls -l "$2" > "$PROBE.mode"
    ls -A > "$PROBE.listing"
    return 17
}
"""
    probe = root.parent / f"{root.name}-probe"
    failed = subprocess.run(
        ["sh", "-c", short_write + command], capture_output=True, env={**os.environ, "PROBE": str(probe)}
    )
    assert failed.returncode == 17, failed.stderr
    visible = Path(f"{probe}.listing").read_text().split()
    assert [entry for entry in visible if entry.endswith(".tar.gz")] == [old.name]
    assert Path(f"{probe}.mode").read_text().startswith("-rw-------")
    assert list(root.glob("*.tar.gz")) == [old]
    assert old.read_bytes() == b"previous"
    assert set(root.iterdir()) == {old, directory}

    env = {**os.environ, "COPYFILE_DISABLE": "1"}
    subprocess.run(["sh", "-c", command], check=True, env=env)
    assert archive.stat().st_mode & 0o777 == 0o600
    with tarfile.open(archive) as packed:
        assert set(packed.getnames()) == {name, f"{name}/payload"}
    original = archive.read_bytes()
    (directory / "payload").write_text("second")
    collision = subprocess.run(["sh", "-c", command], capture_output=True, env=env)
    assert collision.returncode != 0
    assert archive.read_bytes() == original
    assert set(root.iterdir()) == {old, directory, archive}


@contextmanager
def committed_wal(db: Path) -> Iterator[None]:
    """Keep the last commit in the WAL until the backup finishes."""
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        conn.execute("CREATE TABLE backup_probe(value TEXT)")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("INSERT INTO backup_probe VALUES ('last commit')")
        conn.commit()
        yield


def assert_archived_commit(directory: Path, tmp_path: Path) -> None:
    with tarfile.open(directory.with_suffix(".tar.gz")) as archive:
        member = archive.extractfile(f"{directory.name}/database/db.sqlite3")
        assert member is not None
        db = tmp_path / "archived.sqlite3"
        db.write_bytes(member.read())
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT value FROM backup_probe").fetchall() == [("last commit",)]


def write_restore_pair(archived: Path, live: Path) -> None:
    """Different bytes that rsync's size and timestamp check considers identical."""
    for path, content in ((archived, b"saved"), (live, b"local")):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        os.utime(path, (1_000_000_000, 1_000_000_000))


def repack(directory: Path) -> Path:
    """Pack an edited backup directory again as ``<directory>.tar.gz`` (the only top-level entry)."""

    archive = directory.parent / f"{directory.name}.tar.gz"
    archive.unlink(missing_ok=True)
    subprocess.run(
        ["tar", "-C", str(directory.parent), "-czf", str(archive), directory.name],
        check=True,
        env={**os.environ, "COPYFILE_DISABLE": "1"},
    )
    return archive


def calls(tmp_path: Path) -> list[str]:
    log = tmp_path / "calls.log"
    return log.read_text().splitlines() if log.exists() else []


__all__ = ["STUBS", "assignments", "calls", "check_archive_publication", "needs_gnu", "repack", "run_script"]
