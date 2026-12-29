"""Copy one podcast site for the backup. Runs as the site's own account, so it reaches nothing else.

Standard input: {"home", "out", "known": {path: [size, mtime_ns, sha256]}, "columns", "lost"}. Writes
``out/db.sqlite3``, a consistent copy, and ``out/objects/<sha256>``, a hard link
for every other file of the site, and prints {"files", "missing"} as JSON. Files whose size
and time are known are not read again.

The database comes first, so a file may be deleted before it has its link. ``columns`` (``file_columns.py``) say
which files the copy needs. If one is not there, all is done again: the next copy of the database does not name a
deleted file any more. One that it still names is lost for good and ``missing``. ``lost`` were so before.
"""

import contextlib
import fcntl
import hashlib
import json
import os
import sqlite3
import stat
import sys
import time
from typing import Any

# How often, a second apart, before somebody who deletes one file after the other has to wait for the next backup.
TAKES = 5

# Below the site's directory: made again by the site, or meaningless in a copy. Unfinished files
# must be here: one that grows while the backup fetches it fails the backup of all sites.
SKIP = {
    "cache",
    "upload-locks",
    "tmp",  # the place for everything unfinished, see docs/services/cast_tenants.md
    # cast_hosting's import of a feed, and its import and export of a whole site
    "import.lock",
    "import.tmp",
    "import-site",
    "export.lock",
    "export-site",
    "transcripts.lock",
}


def copy_database(source: str, target: str) -> None:
    with (
        contextlib.closing(sqlite3.connect(f"file:{source}?mode=rw", uri=True, timeout=60)) as live,
        contextlib.closing(sqlite3.connect(target)) as copy,
    ):
        live.backup(copy)
        # One file, without the live database's WAL mode.
        copy.execute("PRAGMA journal_mode=DELETE")
        if (result := copy.execute("PRAGMA integrity_check").fetchone()[0]) != "ok":
            raise SystemExit(f"the copy of the database is damaged: {result}")


def files_below(home: str) -> list[str]:
    def failed(error: OSError) -> None:
        if not isinstance(error, FileNotFoundError):  # deleted meanwhile
            raise error

    found = []
    for directory, names, files in os.walk(home, onerror=failed):
        if directory == home:
            names[:] = [name for name in names if name not in SKIP]
            files = [name for name in files if name not in SKIP and not name.startswith("db.sqlite3")]
        found += [os.path.relpath(os.path.join(directory, name), home) for name in files]
    return sorted(found)


def state(path: str) -> tuple[int, int] | None:
    """Size and time of a plain file; symbolic links and missing files are no part of a site."""

    try:
        found = os.lstat(path)
    except FileNotFoundError:
        return None
    return (found.st_size, found.st_mtime_ns) if stat.S_ISREG(found.st_mode) else None


def digest(path: str) -> str | None:
    """The SHA-256, or nothing while Django's storage writes the file: it holds a lock until the file is complete."""

    with open(path, "rb") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        return hashlib.file_digest(file, "sha256").hexdigest()


def named_files(database: str, columns: list[list[str]]) -> set[str]:
    """The files that the rows of the site name, by their path below its directory."""

    found = set()
    with contextlib.closing(sqlite3.connect(database)) as copy:
        for table, column, directory in columns:
            # A site that waits for its update may not have it yet. A view could go on for ever.
            table_there = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?"
            column_there = "SELECT 1 FROM pragma_table_info(?) WHERE name = ?"
            if copy.execute(table_there, (table,)).fetchone() and copy.execute(column_there, (table, column)).fetchone():
                rows = copy.execute(f"""SELECT DISTINCT "{column}" FROM "{table}" WHERE "{column}" <> ''""")
                found |= {os.path.normpath(f"{directory}/{name}") for (name,) in rows}
    return found


def link_files(home: str, out: str, known: dict[str, Any]) -> list[dict[str, Any]]:
    files = []
    for name in files_below(home):
        path = f"{home}/{name}"
        if (before := state(path)) is None:
            continue
        old = known.get(name)
        with contextlib.suppress(FileNotFoundError):  # deleted meanwhile
            checksum = old[2] if old and tuple(old[:2]) == before else digest(path)
            if checksum is None:
                continue
            target = f"{out}/objects/{checksum}"
            with contextlib.suppress(FileExistsError):
                os.link(path, target, follow_symlinks=False)
            files.append({"path": name, "size": before[0], "mtime_ns": before[1], "sha256": checksum})
    # A file that somebody still writes is not in the copied database yet; the next backup has it.
    done = [file for file in files if state(f"{home}/{file['path']}") in (None, (file["size"], file["mtime_ns"]))]
    kept = {file["sha256"] for file in done}
    for name in os.listdir(f"{out}/objects"):
        if name not in kept:
            os.unlink(f"{out}/objects/{name}")
    return done


def main() -> None:
    job = json.load(sys.stdin)
    home, out, known, lost = job["home"], job["out"], job["known"], set(job["lost"])
    os.mkdir(f"{out}/objects")
    for _ in range(TAKES):
        # First: every file that the copy names was complete before.
        copy_database(f"{home}/db.sqlite3", f"{out}/db.sqlite3")
        files = link_files(home, out, known)
        missing = named_files(f"{out}/db.sqlite3", job["columns"]) - {file["path"] for file in files}
        if missing <= lost:
            break
        lost |= missing
        known.update({file["path"]: [file["size"], file["mtime_ns"], file["sha256"]] for file in files})
        time.sleep(1)
    else:
        raise SystemExit("files of the site disappear faster than it can be copied")
    json.dump({"files": files, "missing": sorted(missing)}, sys.stdout)


if __name__ == "__main__":
    main()
