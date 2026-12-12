"""Run the rendered oneshot commands against doubles in systemd phase order."""

from __future__ import annotations

import shlex
import subprocess
from pathlib import Path

import pytest
from pydantic import ValidationError

from ops_deploy.infra.backup import SyncoidConfig, SyncoidJob
from ops_deploy.infra.backup.render import render
from tests import stubs


@pytest.mark.parametrize(
    ("fail_at", "completed"),
    [("", 5), ("transfer fast/a tank/a", 2), ("prune fast/b tank/b false false", 3)],
    ids=["success", "first-transfer-fails", "second-preparation-fails"],
)
def test_syncoid_job_sequence(tmp_path: Path, fail_at: str, completed: int) -> None:
    for name in ("abort", "prune", "transfer", "spindown"):
        stubs.install(
            tmp_path / name,
            '#!/bin/sh\ncall="${0##*/}${1:+ }$*"\necho "$call" >> calls\n[ "$call" != "$FAIL_AT" ]\n',
        )
    cfg = SyncoidConfig(
        jobs=(
            SyncoidJob(source="fast/a", target="tank/a", abort_partial_receive=True),
            SyncoidJob(source="fast/b", target="tank/b", prune_conflicting_snapshots=True),
        ),
        default_args=(),
        abort_partial_receive_script_path=str(tmp_path / "abort"),
        prune_script_path=str(tmp_path / "prune"),
        syncoid_path=str(tmp_path / "transfer"),
        spindown_devices=("/dev/test",),
        spindown_script_path=str(tmp_path / "spindown"),
    )
    unit = render(cfg, "zfs-syncoid-replication.service").splitlines()
    assert "Type=oneshot" in unit
    commands = [
        shlex.split(line.removeprefix(phase))
        for phase in ("ExecStartPre=", "ExecStart=", "ExecStartPost=")
        for line in unit
        if line.startswith(phase)
    ]
    for argv in commands:
        result = subprocess.run(argv, cwd=tmp_path, env={"FAIL_AT": fail_at}, timeout=5)
        if result.returncode:
            break

    assert result.returncode == int(bool(fail_at))
    assert (tmp_path / "calls").read_text().splitlines() == [
        "abort tank/a false",
        "transfer fast/a tank/a",
        "prune fast/b tank/b false false",
        "transfer fast/b tank/b",
        "spindown",
    ][:completed]


@pytest.mark.parametrize(
    ("target_a", "recursive_a", "target_b", "recursive_b", "overlap"),
    [
        ("tank/a", False, "tank/a", False, True),
        ("tank/a", True, "tank/a/sub", False, True),
        ("tank/a/sub", False, "tank/a", True, True),
        ("tank/a", False, "tank/a/sub", True, False),
        ("tank/a/sub", True, "tank/a", False, False),
        ("tank/a", True, "tank/ab", True, False),
    ],
)
def test_pruning_must_leave_earlier_replicas_intact(
    target_a: str, recursive_a: bool, target_b: str, recursive_b: bool, overlap: bool
) -> None:
    jobs = (
        SyncoidJob(source="fast/a", target=target_a, recursive=recursive_a),
        SyncoidJob(source="fast/b", target=target_b, recursive=recursive_b, prune_conflicting_snapshots=True),
    )
    if overlap:
        with pytest.raises(ValidationError, match="overlaps earlier Syncoid transfer"):
            SyncoidConfig(jobs=jobs)
    else:
        SyncoidConfig(jobs=jobs)


@pytest.mark.parametrize("use_defaults", [True, False])
@pytest.mark.parametrize("option", ["--recursive", "--r", "--ReCuRsIvE", "--sendoptions=R"])
def test_recursive_transfer_option_also_protects_descendants(use_defaults: bool, option: str) -> None:
    args = (option,)
    jobs = (
        SyncoidJob(source="fast/a", target="tank/a", extra_args=() if use_defaults else args),
        SyncoidJob(source="fast/b", target="tank/a/sub", prune_conflicting_snapshots=True),
    )
    with pytest.raises(ValidationError, match="overlaps earlier Syncoid transfer"):
        SyncoidConfig(jobs=jobs, default_args=args if use_defaults else ())


@pytest.mark.parametrize("prune_target", ["tank/a", "localhost:tank/a"])
def test_ambiguous_host_prefix_protects_both_local_target_names(prune_target: str) -> None:
    with pytest.raises(ValidationError, match="overlaps earlier Syncoid transfer"):
        SyncoidConfig(
            jobs=(
                SyncoidJob(source="fast/a", target="localhost:tank/a"),
                SyncoidJob(source="fast/b", target=prune_target, prune_conflicting_snapshots=True),
            )
        )


def test_root_only_pruning_after_children_only_transfer() -> None:
    earlier = SyncoidJob(source="fast/a", target="tank/a", recursive=True, extra_args=("--skip-parent",))
    pruning = SyncoidJob(source="fast/b", target="tank/a", prune_conflicting_snapshots=True)
    SyncoidConfig(jobs=(earlier, pruning))
    with pytest.raises(ValidationError, match="overlaps earlier Syncoid transfer"):
        SyncoidConfig(jobs=(earlier, pruning.model_copy(update={"recursive": True})))


def test_option_value_named_skip_parent_does_not_exempt_the_root() -> None:
    with pytest.raises(ValidationError, match="overlaps earlier Syncoid transfer"):
        SyncoidConfig(
            jobs=(
                SyncoidJob(source="fast/a", target="tank/a", recursive=True, extra_args=("--exclude", "--skip-parent")),
                SyncoidJob(source="fast/b", target="tank/a", prune_conflicting_snapshots=True),
            )
        )
