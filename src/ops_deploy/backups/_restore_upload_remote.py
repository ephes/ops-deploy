"""Standalone Python sent to the restore target over SSH."""

import contextlib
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
    # Prepare each complete file in a root-only directory on the destination
    # filesystem. The root's owner can rename entries of its own directory but
    # cannot change this one's contents, and link() resolves the working name
    # through the open directory descriptor, so the final name always gets the
    # prepared inode. link() creates exactly that name or fails, including on
    # dangling links; the owner receives the file only once it is published.
    private = tempfile.mkdtemp(dir=root, prefix=".restore-upload-")
    private_fd = os.open(private, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    acquired_private = False
    try:
        # Only this user can have created a directory it owns that nobody else
        # can even enter; the descriptor then holds a private directory, empty
        # like the one mkdtemp() just made.
        acquired = os.fstat(private_fd)
        if acquired.st_uid != os.geteuid() or acquired.st_mode & 0o077 or os.listdir(private_fd):
            raise PermissionError("working directory is not private")
        acquired_private = True
        os.fchmod(private_fd, 0o700)
        for entry in entries:
            fd = os.open("archive", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=private_fd)
            try:
                with os.fdopen(fd, "wb") as candidate, entry.open("rb") as source:
                    shutil.copyfileobj(source, candidate)
                    candidate.flush()
                    os.fchmod(candidate.fileno(), 0o600)
                    times = entry.stat()
                    os.utime(candidate.fileno(), ns=(times.st_atime_ns, times.st_mtime_ns))
                    os.fsync(candidate.fileno())
                    os.link("archive", root / entry.name, src_dir_fd=private_fd, follow_symlinks=False)
                    os.fchown(candidate.fileno(), owner.st_uid, owner.st_gid)
            finally:
                os.unlink("archive", dir_fd=private_fd)
    finally:
        # rmdir only removes an empty directory, and only one we acquired while
        # the name is still ours.
        if acquired_private:
            with contextlib.suppress(OSError):
                current = os.lstat(private)
                acquired = os.fstat(private_fd)
                if (current.st_dev, current.st_ino) == (acquired.st_dev, acquired.st_ino):
                    os.rmdir(private)
        os.close(private_fd)
    for entry in entries:
        entry.unlink()
    staging.rmdir()


if __name__ == "__main__":
    if sys.argv[1] == "check":
        print("present" if has_archive(Path(sys.argv[2])) else "upload")
    else:
        publish(Path(sys.argv[2]), Path(sys.argv[3]))
