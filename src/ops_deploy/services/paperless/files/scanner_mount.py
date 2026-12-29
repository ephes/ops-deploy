"""Declared scanner bind mount/fstab only; healthy mounts are never remounted.

The fstab entry has ``nofail``: the host starts without the storage. The
directory under the mount then lies open, so it belongs to root, and an upload
fails instead of staying unseen on the system disk.
"""

import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile


class Refusal(ValueError):
    pass


def paths(settings):
    if not isinstance(settings, dict) or set(settings) != {"source", "target", "apply"}:
        raise Refusal("invalid scanner mount payload")
    for name in ("source", "target"):
        value = settings[name]
        if not isinstance(value, str) or not re.fullmatch(r"(?:/[A-Za-z0-9_.+-]+)+", value):
            raise Refusal("invalid scanner mount path")
        if any(part in {".", ".."} for part in value.split("/")[1:]):
            raise Refusal("invalid scanner mount path")
    source, target = Path(settings["source"]), Path(settings["target"])
    if source == target or source in target.parents or target in source.parents or type(settings["apply"]) is not bool:
        raise Refusal("scanner source and target must be disjoint")
    return source, target


def mounted(source, target):
    result = subprocess.run(
        ["findmnt", "-rn", "--mountpoint", str(target), "-o", "TARGET"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, check=False,
    )
    if result.returncode == 1 and not result.stdout.strip():
        return False
    if result.returncode or result.stdout.strip() != str(target):
        raise Refusal("scanner mount identity query failed")
    a, b = source.stat(), target.stat()
    if (a.st_dev, a.st_ino) != (b.st_dev, b.st_ino):
        raise Refusal("scanner inbox has a foreign mount")
    return True


# In a private mount namespace the bind mount of the parent onto itself hides
# the inbox mount; the host's mounts do not change.
BENEATH = 'mount --bind "$1" "$1" && cd "$1" && if [ "$3" = apply ]; then chown root:root "$2" && chmod 0755 "$2"; fi '\
    '&& stat -c "%u:%g:%a" "$2"'


def closed_beneath(target, apply):
    """Whether the directory under the inbox mount is ``root:root 0755``; ``apply`` makes it so."""
    result = subprocess.run(
        ["unshare", "--mount", "--propagation", "private", "sh", "-c", BENEATH, "sh",
         str(target.parent), target.name, "apply" if apply else "check"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, check=False,
    )
    if result.returncode or not re.fullmatch(r"[0-9]+:[0-9]+:[0-7]+", result.stdout.strip()):
        raise Refusal("directory under the scanner inbox mount is unreadable")
    return result.stdout.strip() == "0:0:755"


def fstab_change(path, source, target, apply):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 1024 * 1024:
            raise Refusal("fstab must be a bounded regular file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            body = stream.read(1024 * 1024 + 1)
        if len(body) > 1024 * 1024:
            raise Refusal("fstab exceeded size limit")
    finally:
        os.close(fd)
    lines = body.decode().splitlines(keepends=True)
    wanted = [str(source), str(target), "none", "bind,nofail", "0", "0"]
    selected = []
    for index, line in enumerate(lines):
        fields = line.split("#", 1)[0].split()
        if len(fields) > 1 and fields[1] == str(target):
            if fields[0] != str(source):
                raise Refusal("scanner fstab target belongs to another source")
            selected.append((index, fields))
    if len(selected) > 1:
        raise Refusal("scanner fstab target has duplicate entries")
    if selected and selected[0][1] == wanted:
        return False
    if not apply:
        return True
    replacement = " ".join(wanted) + "\n"
    if selected:
        lines[selected[0][0]] = replacement
    else:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines.append(replacement)
    temporary = None
    try:
        descriptor, temporary = tempfile.mkstemp(prefix=".paperless-fstab-", dir=path.parent)
        with os.fdopen(descriptor, "wb") as stream:
            os.fchown(stream.fileno(), metadata.st_uid, metadata.st_gid)
            os.fchmod(stream.fileno(), stat.S_IMODE(metadata.st_mode))
            stream.write("".join(lines).encode())
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None and os.path.exists(temporary):
            os.unlink(temporary)
    return True


def reconcile(settings):
    source, target = paths(settings)
    for path in (source, target):
        if path.is_symlink():
            raise Refusal("scanner mount roots must not be symlinks")
        if not path.is_dir():
            if not path.exists() and not settings["apply"]:
                return {"beneath": True, "fstab": True, "mount": True}
            raise Refusal("scanner mount directories must exist")
    active = mounted(source, target)
    beneath_change = not closed_beneath(target, False)
    if beneath_change and settings["apply"] and not closed_beneath(target, True):
        raise Refusal("directory under the scanner inbox mount stayed open")
    config_change = fstab_change(Path("/etc/fstab"), source, target, settings["apply"])
    if not settings["apply"]:
        return {"beneath": beneath_change, "fstab": config_change, "mount": not active}
    if not active:
        result = subprocess.run(
            ["mount", "--bind", str(source), str(target)], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
        )
        if result.returncode or not mounted(source, target):
            raise Refusal("scanner bind mount failed after fstab convergence")
    return {"beneath_changed": beneath_change, "fstab_changed": config_change, "mount_changed": not active}


def main():
    try:
        body = sys.stdin.buffer.read(65537)
        if len(body) > 65536:
            raise Refusal("scanner mount payload exceeds size limit")
        result = reconcile(json.loads(body))
    except (ValueError, OSError, RecursionError):
        print("Paperless scanner bind mount check/update failed", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
