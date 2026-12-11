"""Standalone Python sent to the restore target over SSH."""

import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path


def has_archive(root: Path) -> bool:
    try:
        entries = list(root.iterdir())
    except FileNotFoundError:
        # A dangling backup-root symlink is a configuration error.
        if root.is_symlink():
            raise
        return False
    # Read every candidate so an unreadable entry always fails the inventory.
    # Hidden names do not count: restore selectors skip dotfiles too.
    kinds = [
        entry.lstat().st_mode
        for entry in entries
        if not entry.name.startswith(".") and entry.name.endswith((".tar.gz", ".tar.zst"))
    ]
    return any(stat.S_ISREG(mode) for mode in kinds)


def publish(staging: Path, root: Path) -> None:
    entries = sorted(staging.iterdir())
    if not entries:
        raise ValueError("empty upload")
    for entry in entries:
        if not stat.S_ISREG(entry.lstat().st_mode) or not entry.match("*.tar.*"):
            raise ValueError("expected a regular archive")
        try:
            (root / entry.name).lstat()
        except FileNotFoundError:
            continue
        raise FileExistsError("archive name already in use")

    owner = root.stat()
    for entry in entries:
        # Prepare a complete root-only file on the destination filesystem.
        # link() creates exactly the final name or fails, including on dangling
        # links. The root's owner may rename the working entry, so timestamps
        # go through the descriptor, link() never follows a substituted
        # symlink, and the owner receives the file only once it is published.
        with tempfile.NamedTemporaryFile(dir=root, prefix=".restore-upload-") as candidate:
            with entry.open("rb") as source:
                shutil.copyfileobj(source, candidate)
            candidate.flush()
            os.fchmod(candidate.fileno(), 0o600)
            times = entry.stat()
            os.utime(candidate.fileno(), ns=(times.st_atime_ns, times.st_mtime_ns))
            os.fsync(candidate.fileno())
            final = root / entry.name
            os.link(candidate.name, final, follow_symlinks=False)
            prepared = os.fstat(candidate.fileno())
            published = final.lstat()
            if (published.st_dev, published.st_ino) != (prepared.st_dev, prepared.st_ino):
                # Someone else holds the name now; leave it for inspection.
                raise FileExistsError("published entry is not the prepared archive")
            os.fchown(candidate.fileno(), owner.st_uid, owner.st_gid)
    for entry in entries:
        entry.unlink()
    staging.rmdir()


if __name__ == "__main__":
    if sys.argv[1] == "check":
        print("present" if has_archive(Path(sys.argv[2])) else "upload")
    else:
        publish(Path(sys.argv[2]), Path(sys.argv[3]))
