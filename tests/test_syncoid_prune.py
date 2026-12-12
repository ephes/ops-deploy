"""Exercise the Syncoid pre-start helper with recorded ZFS inventories and failures."""

import os
import subprocess
from pathlib import Path

import pytest

from ops_deploy.infra.backup.render import ENV

pytestmark = pytest.mark.skipif(
    subprocess.run(["bash", "-c", "((BASH_VERSINFO[0] * 100 + BASH_VERSINFO[1] >= 404))"]).returncode != 0,
    reason="the Linux prune helper uses empty arrays under nounset (bash 4.4+)",
)

ZFS = r"""#!/usr/bin/env bash
set -eu
case "$*" in
  'list -H -o name tank/data')
    case "$SCENARIO" in
      missing) echo "cannot open 'tank/data': dataset does not exist" >&2; exit 1 ;;
      unreadable) echo "permission denied" >&2; exit 1 ;;
      noisy-probe) echo "I/O error probing" >&2 ;;
      missing-exit-0) echo "cannot open 'tank/data': dataset does not exist" >&2; exit 0 ;;
    esac
    echo tank/data ;;
  'list -H -o name fast/data/child')
    if [[ "$SCENARIO" == retired ]]; then
      echo "cannot open 'fast/data/child': dataset does not exist" >&2
      exit 1
    fi
    echo fast/data/child ;;
  'list -H -o name fast/data/sibling') echo fast/data/sibling ;;
  'list -r -H -t filesystem,volume -o name tank/data')
    echo tank/data
    [[ "$SCENARIO" != partial-tree ]] || exit 1
    [[ "$SCENARIO" != silent-tree ]] || echo "cannot iterate filesystems: I/O error" >&2
    echo tank/data/child
    if [[ "$SCENARIO" == multi-* ]]; then echo tank/data/sibling; fi ;;
  'list -H -p -d 1 -t snapshot -o name,guid -s creation '*)
    ds=${!#}
    case "$ds" in
      fast/data|tank/data) exit 0 ;;
      fast/data/child)
        touch source-listed
        printf '%s\n' "$ds@common"$'\t42' "$ds@fork"$'\t123'
        if [[ "$SCENARIO" == partial-source ]]; then
          echo "I/O error reading snapshots" >&2
          exit 1
        fi
        [[ "$SCENARIO" != bad-source ]] || printf '%s\n' "$ds@extra"$'\t-'
        [[ "$SCENARIO" != silent-source ]] || echo "cannot iterate snapshots: I/O error" >&2 ;;
      tank/data/child)
        printf '%s\n' "$ds@offsite"$'\t99' "$ds@fork"$'\t321'
        [[ "$SCENARIO" == no-anchor ]] || printf '%s\n' "$ds@common"$'\t42'
        printf '%s\n' "$ds@new"$'\t100'
        # A concurrent send that lands on both sides after the source listing.
        [[ "$SCENARIO" != race || ! -e source-listed ]] || printf '%s\n' "$ds@race"$'\t555'
        [[ "$SCENARIO" != partial-target ]] || exit 1
        [[ "$SCENARIO" != bad-target ]] || printf '%s\n' "$ds@extra"$'\t'
        [[ "$SCENARIO" != range-target ]] || printf '%s\n' "$ds@fork%new"$'\t7' ;;
      fast/data/sibling)
        [[ "$SCENARIO" != multi-read-error ]] || exit 1
        printf '%s\n' "$ds@fork"$'\t23' ;;
      tank/data/sibling) printf '%s\n' "$ds@fork"$'\t32' ;;
      *) exit 88 ;;
    esac ;;
  'destroy '*)
    echo "$2" >> destroyed
    [[ "$2" != "tank/data/child@${SCENARIO}" ]] || exit 1
    [[ "$SCENARIO" != multi-destroy-error || "$2" != tank/data/child@new ]] ;;
  *) exit 88 ;;
esac
"""


@pytest.mark.parametrize(
    ("scenario", "prune_only", "success", "destroyed", "diagnostic"),
    [
        ("ok", True, True, ["child@fork", "child@new"], ""),
        ("ok", False, True, ["child@fork"], ""),
        ("multi-ok", True, True, ["child@fork", "child@new", "sibling@fork"], ""),
        ("multi-read-error", True, False, [], "Cannot list snapshots of fast/data/sibling"),
        ("multi-destroy-error", True, False, ["child@fork", "child@new"], "Failed to destroy tank/data/child@new"),
        ("race", True, True, ["child@fork", "child@new"], ""),
        ("no-anchor", True, True, ["child@fork"], "No common snapshot"),
        ("missing", True, True, [], "not found"),
        ("unreadable", True, False, [], "permission denied"),
        ("noisy-probe", True, False, [], "Cannot check dataset tank/data: I/O error probing"),
        ("missing-exit-0", True, False, [], "Cannot check dataset tank/data: cannot open"),
        ("retired", True, True, [], "Dataset fast/data/child not found"),
        ("partial-tree", True, False, [], "Cannot enumerate"),
        ("partial-source", True, False, [], "I/O error reading snapshots"),
        ("partial-target", True, False, [], "Cannot list snapshots of tank/data/child"),
        ("bad-source", True, False, [], "Invalid snapshot name or GUID"),
        ("bad-target", True, False, [], "Invalid snapshot name or GUID"),
        ("range-target", True, False, [], "Invalid snapshot name or GUID"),
        ("silent-source", True, False, [], "cannot iterate snapshots"),
        ("silent-tree", True, False, [], "cannot iterate filesystems"),
        ("fork", True, False, ["child@fork"], "Failed to destroy"),
        ("new", True, False, ["child@fork", "child@new"], "Failed to destroy"),
    ],
)
def test_prune(
    tmp_path: Path, scenario: str, prune_only: bool, success: bool, destroyed: list[str], diagnostic: str
) -> None:
    for name, script in (("zfs", ZFS), ("logger", '#!/bin/sh\necho "$*" >&2\n')):
        command = tmp_path / name
        command.write_text(script)
        command.chmod(0o755)
    (tmp_path / "destroyed").touch()
    helper = tmp_path / "prune.sh"
    helper.write_text(ENV.get_template("zfs-syncoid-prune-conflicts.sh.j2").render())
    result = subprocess.run(
        ["bash", str(helper), "fast/data", "tank/data", "true", str(prune_only).lower()],
        cwd=tmp_path,
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "SCENARIO": scenario},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert (result.returncode == 0) == success, result.stderr
    assert diagnostic in result.stderr
    assert "fast/data/child@common" not in result.stderr
    assert (tmp_path / "destroyed").read_text().splitlines() == [f"tank/data/{name}" for name in destroyed]


def test_prune_ignores_source_snapshots_an_earlier_pair_will_destroy(tmp_path: Path) -> None:
    """In an overlapping job the first target is the source of the next pair."""
    zfs = r"""#!/usr/bin/env bash
case "$*" in
  'list -H -o name '*) echo "${!#}" ;;
  'list -r -H -t filesystem,volume -o name tank/data/replica') printf '%s\n' tank/data/replica{,/replica} ;;
  *' tank/data') printf '%s\n' tank/data@base$'\t1' ;;
  *' tank/data/replica') printf '%s\n' tank/data/replica@base$'\t1' tank/data/replica@extra$'\t5' ;;
  *' tank/data/replica/replica') printf '%s\n' "${!#}@extra"$'\t5' "${!#}@newer"$'\t6' ;;
  'destroy '*) echo "$2" >> destroyed ;;
  *) exit 88 ;;
esac
"""
    for name, script in (("zfs", zfs), ("logger", '#!/bin/sh\necho "$*" >&2\n')):
        command = tmp_path / name
        command.write_text(script)
        command.chmod(0o755)
    helper = tmp_path / "prune.sh"
    helper.write_text(ENV.get_template("zfs-syncoid-prune-conflicts.sh.j2").render())
    result = subprocess.run(
        ["bash", str(helper), "tank/data", "tank/data/replica", "true", "true"],
        cwd=tmp_path,
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "destroyed").read_text().splitlines() == ["tank/data/replica@extra"]
