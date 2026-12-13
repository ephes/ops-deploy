"""Small restore archives with checksums matching even deliberately damaged payloads."""

import hashlib
import sqlite3
from contextlib import closing
from pathlib import Path

from tests.lifecycle_scripts import repack

# Simulate integrity_check returning diagnostic rows with a successful exit.
ERROR_ROWS = "sqlite3() { printf 'ok\\ncorrupt page\\n'; }\n"
NO_SQLITE = 'command() { if [[ $* == "-v sqlite3" ]]; then return 1; fi; builtin command "$@"; }\n'


def committed_wal_bytes(db: Path, table: str = "archived") -> bytes:
    """A WAL for ``db`` (a database with ``table``) holding one committed row.

    ``db`` is rewritten as the matching main file in WAL mode without that row.
    """
    work = db.parent / ".wal-work"
    work.mkdir()
    copy = work / db.name
    copy.write_bytes(db.read_bytes())
    with closing(sqlite3.connect(copy)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        # The main file in WAL mode, before the change that stays in the WAL.
        main = copy.read_bytes()
        conn.execute(f"INSERT INTO {table} VALUES ('from the WAL')")
        conn.commit()
        data = (work / f"{db.name}-wal").read_bytes()
    db.write_bytes(main)
    for leftover in work.iterdir():
        leftover.unlink()
    work.rmdir()
    return data


def make_archive(root: Path, database: str) -> Path:
    payload = root / "snapshot"
    db = payload / "database" / "db.sqlite3"
    if database == "linked":
        # The archive's database directory points at a database outside staging.
        outside = root / "outside"
        outside.mkdir(parents=True)
        with closing(sqlite3.connect(outside / "db.sqlite3")) as conn:
            conn.execute("CREATE TABLE elsewhere (v TEXT)")
        payload.mkdir(parents=True)
        (payload / "database").symlink_to(outside)
    else:
        db.parent.mkdir(parents=True)
    metadata = payload / "metadata.yml"
    metadata.write_text("slug: homelab\ntimestamp: now\nhost: m\nsite_path: /site\nops_library_version: 2.60.0\n")
    files = [metadata]
    if database != "absent":
        if database == "corrupt":
            db.write_bytes(b"damaged database payload")
        elif database == "empty":
            db.touch()
        elif database == "nul":
            db.write_bytes(b"\0")
        elif database == "zip":
            db.write_bytes(b"PK\x05\x06" + b"\0" * 18)
        elif database == "linked":
            pass
        elif database == "damaged":
            # A real SQLite header over a damaged table page: only SQLite itself can tell.
            with closing(sqlite3.connect(db)) as conn:
                conn.execute("PRAGMA page_size=4096")
                conn.execute("CREATE TABLE archived (v TEXT)")
                conn.executemany("INSERT INTO archived VALUES (?)", [(f"row {i}" * 20,) for i in range(200)])
                conn.commit()
            data = bytearray(db.read_bytes())
            # Page 2 (the table's first page) starts at the fixed 4096-byte page size.
            data[4096 + 8 : 4096 + 1024] = b"\xff" * (1024 - 8)
            db.write_bytes(bytes(data))
        else:
            with closing(sqlite3.connect(db)) as conn:
                if database == "wal":
                    conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("CREATE TABLE archived (v TEXT)")
        if database != "linked":
            files.append(db)
        if database == "sidecar":
            # A valid WAL with a committed, uncheckpointed change that SQLite
            # would replay into the staged database.
            wal = db.with_name(db.name + "-wal")
            wal.write_bytes(committed_wal_bytes(db))
            files.append(wal)
    (payload / "manifest.sha256").write_text(
        "".join(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.relative_to(payload)}\n" for path in files)
    )
    return repack(payload)
