# Print the newest regular archive directly in the search root.
latest_archive() {
    python3 -I - "$1" <<'PY'
import os
import stat
import sys

root = os.fsencode(sys.argv[1])
latest = None
try:
    with os.scandir(root) as entries:
        for entry in entries:
            if not entry.name.startswith(b".") and entry.name.endswith(b".tar.gz"):
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISREG(info.st_mode):
                    candidate = (info.st_mtime_ns, entry.name)
                    if latest is None or candidate > latest:
                        latest = candidate
except OSError as exc:
    sys.exit(f"Cannot search for backup archives under {sys.argv[1]}: {exc}")
if latest is None:
    sys.exit(f"No backup archives were found under {sys.argv[1]}.")
sys.stdout.buffer.write(os.path.join(root, latest[1]))
PY
}
