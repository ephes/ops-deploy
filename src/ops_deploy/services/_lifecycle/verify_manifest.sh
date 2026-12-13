# Check names against the extracted tree before opening them. GNU sha256sum
# escapes backslash, newline and carriage return in its line-oriented format.
verify_checksum_manifest() (
    if [ -L "$1" ]; then
        echo "Expected a real payload directory at $1" >&2
        exit 1
    fi
    cd -- "$1"
    if [ -L manifest.sha256 ] || [ ! -f manifest.sha256 ] || [ ! -s manifest.sha256 ]; then
        echo "Missing, empty or non-regular manifest.sha256" >&2
        exit 1
    fi
    python3 -I - <<'PYTHON'
import hashlib
import os
import re
import stat
import sys


def walk_error(error):
    raise error


remaining = set()
for root, _, names in os.walk(b".", onerror=walk_error):
    for name in names:
        path = os.path.join(root, name)
        if path != b"./manifest.sha256" and stat.S_ISREG(os.lstat(path).st_mode):
            remaining.add(path[2:])

backslash = bytes([92])
escapes = {b"n": b"\n", b"r": b"\r", backslash: backslash}
with open("manifest.sha256", "rb") as manifest:
    for number, line in enumerate(manifest, 1):
        escaped = line.startswith(backslash)
        match = re.fullmatch(rb"([0-9a-fA-F]{64}) [ *](.+)", line.removeprefix(backslash).removesuffix(b"\n"))
        if not match:
            sys.exit(f"Malformed manifest.sha256 line {number}")
        expected, path = match.groups()
        if escaped:
            try:
                path = re.sub(re.escape(backslash) + rb"(.|$)", lambda m: escapes[m[1]], path)
            except KeyError:
                sys.exit(f"Invalid filename escape in manifest.sha256 line {number}")
        path = path.removeprefix(b"./")
        if path not in remaining:
            sys.exit(f"Unexpected or repeated manifest.sha256 entry: {path!r}")
        remaining.remove(path)
        digest = hashlib.sha256()
        with open(path, "rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        if digest.hexdigest().encode() != expected.lower():
            sys.exit(f"Checksum mismatch: {path!r}")
if remaining:
    sys.exit(f"File missing from manifest.sha256: {min(remaining)!r}")
PYTHON
)
