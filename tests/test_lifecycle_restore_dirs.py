"""How ``plan_dirs`` (``_lifecycle/restore_dirs.sh``) reads an archive's include flags.

A ``restore`` decision ends in ``rsync --delete`` on the live directory, so
the flag counts only in the one-line form the backup writers produce; any
other form of ``metadata.yml`` makes the optional directory ambiguous.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from ops_deploy.services.homelab.backup_restore import HomelabBackupConfig
from ops_deploy.services.homelab.backup_restore import backup_metadata as homelab_metadata
from ops_deploy.services.nyxmon.lifecycle import NyxmonBackupConfig
from ops_deploy.services.nyxmon.lifecycle import backup_metadata as nyxmon_metadata

RESTORE_DIRS = Path(__file__).parents[1] / "src/ops_deploy/services/_lifecycle/restore_dirs.sh"
RESTORE = "media: restore"
EXCLUDED = "media: skipped (excluded)"
AMBIGUOUS = "media: skipped (ambiguous metadata)"


def plan(tmp_path: Path, metadata: bytes) -> str:
    root = tmp_path / "payload"
    (root / "media").mkdir(parents=True)
    (root / "metadata.yml").write_bytes(metadata)
    script = f'{RESTORE_DIRS.read_text()}\nDIRS=("media:{tmp_path}/live")\nplan_dirs "$1"\n'
    done = subprocess.run(["bash", "-c", script, "plan", str(root)], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.mark.parametrize(
    ("metadata", "decision"),
    [
        (b"include_media: True\n", RESTORE),
        (b"include_media: true\n", RESTORE),
        (b"include_media: TRUE\n", RESTORE),
        (b"include_media: False\n", EXCLUDED),
        (b"include_media: True\n   \nhost: m\n", RESTORE),
        (b"include_media: True\nservices:\n- a\n- b\n", RESTORE),
        (b"version: '0.1'\ninclude_media: True\n", RESTORE),
        # Plain scalars as PyYAML writes them, e.g. a PEP 440 epoch version.
        (b"version: 1!2.0\nnote: a b:c\ninclude_media: True\n", RESTORE),
        (b"services:\n-   a\n-   b\ninclude_media: True\n", RESTORE),
        (b"host: -archive\nnote: ?x\ninclude_media: True\n", RESTORE),
        # Not YAML booleans, or not a boolean at all.
        (b"include_media: TrUe\n", AMBIGUOUS),
        (b"include_media: yes\n", AMBIGUOUS),
        (b'include_media: "True"\n', AMBIGUOUS),
        (b"include_media:\n- True\n", AMBIGUOUS),
        (b"include_media: True # comment\n", AMBIGUOUS),
        (b"host: m\n", AMBIGUOUS),
        # A second spelling of the key.
        (b"include_media: True\ninclude_media: False\n", AMBIGUOUS),
        (b"include_media: True\ninclude_media : False\n", AMBIGUOUS),
        (b'include_media: True\n"include_media": False\n', AMBIGUOUS),
        (b'include_media: True\n"include_\\x6dedia": False\n', AMBIGUOUS),
        (b"include_media: True\n? include_media\n: False\n", AMBIGUOUS),
        (b"k: &k include_media\ninclude_media: True\n*k : False\n", AMBIGUOUS),
        (b"include_media: True\n!!str include_media: False\n", AMBIGUOUS),
        (b"include_media: True\n---\ninclude_media: False\n", AMBIGUOUS),
        # The value continues on the next line: YAML reads the string "True more".
        (b"include_media: True\n  more\n", AMBIGUOUS),
        (b"include_media: True\n\n  more\n", AMBIGUOUS),
        # A multi-line quoted value hides a line that looks like the key.
        (b'note: "x\ninclude_media: True\nend: y"\n', AMBIGUOUS),
        # Line breaks YAML knows besides LF: CR, and LS (U+2028).
        (b"host: m\rinclude_media: False\ninclude_media: True\n", AMBIGUOUS),
        (b"include_media: True\r\n", AMBIGUOUS),
        (b"note: x\xe2\x80\xa8include_media: False\ninclude_media: True\n", AMBIGUOUS),
        (b"include_media: True\n\thost: m\n", AMBIGUOUS),
        # YAML the writers never produce and PyYAML rejects.
        (b"version: -\ninclude_media: True\n", AMBIGUOUS),
        (b"services:\n- a\n  - b\ninclude_media: True\n", AMBIGUOUS),
        (b"services:\n  - a\ninclude_media: True\n", AMBIGUOUS),
        (b"note: a: b\ninclude_media: True\n", AMBIGUOUS),
        (b"note: - x\ninclude_media: True\n", AMBIGUOUS),
        # Some awks end a record at a NUL byte and would not see the second key.
        (b"include_media: True\n\x00include_media: False\n", AMBIGUOUS),
        (b"host: m\x00\ninclude_media: True\n", AMBIGUOUS),
    ],
)
def test_include_flag(tmp_path: Path, metadata: bytes, decision: str) -> None:
    assert plan(tmp_path, metadata) == decision


@pytest.mark.parametrize("included", [True, False])
def test_the_writers_metadata_decides(tmp_path: Path, included: bool) -> None:
    expected = RESTORE if included else EXCLUDED
    homelab = homelab_metadata(
        HomelabBackupConfig(host_name="m", include_media=included), stamp="s", commit="c", sqlite_mode="hot"
    )
    assert plan(tmp_path / "homelab", homelab.encode()) == expected
    nyxmon = nyxmon_metadata(NyxmonBackupConfig(host_name="m"), stamp="s", version="0.1").replace(
        "include_cache:", f"include_media: {str(included).lower()}\ninclude_cache:"
    )
    assert plan(tmp_path / "nyxmon", nyxmon.encode()) == expected


@pytest.mark.parametrize(
    ("first", "second", "conflict"),
    [
        ("tree", "tree", True),
        ("tree", "tree/child", True),
        ("tree/child", "tree", True),
        ("tree", "alias", True),
        ("tree", "tree-sibling", False),
    ],
)
def test_two_planned_copies(tmp_path: Path, first: str, second: str, conflict: bool) -> None:
    root = tmp_path / "payload"
    (root / "media").mkdir(parents=True)
    (root / "cache").mkdir()
    (root / "metadata.yml").write_text("include_media: True\ninclude_cache: True\n")
    (tmp_path / "tree").mkdir()
    (tmp_path / "alias").symlink_to(tmp_path / "tree")
    script = 'set -eu\nsource "$1"\nDIRS=("media:$3" "cache:$4")\nplan_dirs "$2"\nprintf "%s\\n" "${planned_dirs[@]}"'
    done = subprocess.run(
        ["bash", "-c", script, "plan", RESTORE_DIRS, root, tmp_path / first, tmp_path / second],
        capture_output=True,
        text=True,
        check=False,
    )
    if conflict:
        assert done.returncode != 0
        assert "media (" in done.stderr
        assert "cache (" in done.stderr
    else:
        assert done.returncode == 0, done.stderr
        assert done.stdout.splitlines()[-2:] == [f"media:{tmp_path / first}", f"cache:{tmp_path / second}"]
