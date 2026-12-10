"""Run own_tree on real directories as their owner and observe the affected inodes."""

import errno
import grp
import os
import pwd
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "src/ops_deploy/services/vibe_coding/files/own_tree.py"
# Even a chown to the current owner must never reach the outside inode.
TRACE = """
import os, runpy, sys
chown = os.chown
def record(path, uid, gid, **kwargs):
    info = os.fstat(path) if isinstance(path, int) else os.stat(path, **kwargs)
    chown(path, uid, gid, **kwargs)
    print(info.st_ino)
os.chown = record
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def own(path: Path, *flags: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            TRACE,
            str(SCRIPT),
            str(path),
            pwd.getpwuid(os.getuid()).pw_name,
            grp.getgrgid(os.getgid()).gr_name,
            *flags,
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )


def test_symlink_component(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    (root / "real" / "child").mkdir(parents=True)
    (root / "alias").symlink_to(root / "real")
    control = own(root / "real" / "child")
    assert control.returncode == 0, control.stderr
    result = own(root / "alias" / "child")
    assert result.returncode != 0
    assert result.stdout == ""
    assert any(f"[Errno {err}]" in result.stderr for err in (errno.ELOOP, errno.ENOTDIR))
    assert result.stderr.rstrip().endswith("'alias'")


@pytest.mark.parametrize("top_only", [False, True])
def test_tree_ownership(tmp_path: Path, top_only: bool) -> None:
    root = tmp_path.resolve() / "tree"
    child = root / "child"
    child.mkdir(parents=True)
    leaf = child / "leaf"
    leaf.touch()
    outside = tmp_path / "outside"
    outside.mkdir()
    link = child / "link"
    link.symlink_to(outside)
    result = own(root, *(["--top"] if top_only else []))
    assert result.returncode == 0, result.stderr
    entries = [root] if top_only else [root, child, leaf, link]
    assert sorted(map(int, result.stdout.splitlines())) == sorted(p.lstat().st_ino for p in entries)
