"""Retired USB targets: replicas whose source is gone, destroyed on each drive before the sync."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from ops_deploy.infra.backup import SnapshotRetention, SyncoidConfig, SyncoidJob, UsbReplicationConfig
from ops_deploy.infra.backup.render import render
from tests import stubs

JOBS = (
    SyncoidJob(source="tank/photos", target="vault/photos", readonly=True),
    SyncoidJob(source="tank/replica/fast", target="vault/replica/fast", recursive=True, readonly=True),
)
RETENTION = (
    SnapshotRetention(source="tank/photos", target="vault/photos", keep_days=1, prefixes=("autosnap_",)),
    SnapshotRetention(
        source="tank/replica/fast/general", target="vault/replica/fast/general", keep_days=1, prefixes=("autosnap_",)
    ),
)
RETIRED = "vault/replica/fast/minio"


def config(**changes: Any) -> UsbReplicationConfig:
    values: dict[str, Any] = {
        "pool": "vault",
        "device": "/dev/disk/by-id/usb-owned",
        "jobs": JOBS,
        "snapshot_retention": RETENTION,
        "retired_targets": (RETIRED,),
        **changes,
    }
    return UsbReplicationConfig.model_validate(values)


def test_the_source_of_a_retired_target_is_its_place_below_the_recursive_job() -> None:
    assert config().retired_source(RETIRED) == "tank/replica/fast/minio"
    assert config(retired_targets=("vault/replica/fast/a/b",)).retired_source("vault/replica/fast/a/b") == (
        "tank/replica/fast/a/b"
    )


@pytest.mark.parametrize("outer_first", [True, False])
def test_conflicting_recursive_jobs_refuse_the_inventory_in_either_order(outer_first: bool) -> None:
    outer = SyncoidJob(source="tank/archive", target="vault/replica", recursive=True)
    inner = JOBS[1]
    with pytest.raises(ValidationError, match="conflicting recursive jobs") as exc:
        config(jobs=(outer, inner) if outer_first else (inner, outer))
    message = str(exc.value)
    assert RETIRED in message
    for job in (outer, inner):
        assert f"{job.source} -> {job.target}" in message


@pytest.mark.parametrize("outer_first", [True, False])
def test_agreeing_recursive_jobs_render_the_same_source_guard(outer_first: bool) -> None:
    outer = SyncoidJob(source="tank/replica", target="vault/replica", recursive=True)
    inner = JOBS[1]
    cfg = config(jobs=(outer, inner) if outer_first else (inner, outer))
    assert 'state=$(dataset_state "tank/replica/fast/minio")' in render(cfg, "zfs-usb-replication.sh")


@pytest.mark.parametrize(
    ("retired", "message"),
    [
        (("other/replica/fast/minio",), "not a dataset of the pool"),
        (("vaultx/replica/fast/minio",), "not a dataset of the pool"),
        (("vault/minio",), "not below a recursive job's target"),
        # A non-recursive job's target or anything inside it.
        (("vault/photos/old",), "not below a recursive job's target"),
        # The recursive job's target itself, or one of its ancestors.
        (("vault/replica/fast",), "not below a recursive job's target"),
        (("vault/replica",), "not below a recursive job's target"),
        # A retention target, inside one, or containing one.
        (("vault/replica/fast/general",), "overlaps"),
        (("vault/replica/fast/general/child",), "overlaps"),
        ((RETIRED, RETIRED + "/child"), "overlaps"),
        ((RETIRED, RETIRED), "unique"),
        (("vault/replica/fast/*",), "validation error"),
        (("vault/replica/fast/a b",), "validation error"),
        (("vault/replica/fast/",), "validation error"),
        (("vault/replica/fast/../x",), "validation error"),
    ],
)
def test_a_retired_target_that_could_hit_live_data_is_refused(retired: tuple[str, ...], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        config(retired_targets=retired)


def test_a_retired_target_containing_another_job_target_is_refused() -> None:
    nested = (*JOBS, SyncoidJob(source="tank/other", target="vault/replica/fast/minio/keep"))
    with pytest.raises(ValidationError, match="overlaps"):
        config(jobs=nested)


def test_retired_targets_need_the_pool() -> None:
    with pytest.raises(ValidationError, match="require the pool"):
        UsbReplicationConfig(enabled=False, retired_targets=(RETIRED,))


def test_without_retired_targets_the_script_is_unchanged() -> None:
    script = render(config(retired_targets=()), "zfs-usb-replication.sh")

    assert "destroy" not in script
    assert "dataset_state" not in script


def test_retired_targets_are_destroyed_after_the_import_and_before_any_sync() -> None:
    script = render(config(), "zfs-usb-replication.sh")

    body = script[script.index("replicate_device() {") :]
    order = [
        body.index('zfs load-key -L "file://${key_path}" "${pool}"'),
        body.index("  destroy_retired_targets\n"),
        body.index("  mount_transfer_filesystems\n"),
        body.index('"${retention_script}"'),
        body.index('"${syncoid_bin}"'),
    ]
    assert order == sorted(order)
    assert f'pending+=("{RETIRED}")' in script
    assert 'state=$(dataset_state "tank/replica/fast/minio")' in script


# -- the rendered script, run with stand-ins for zpool, zfs and syncoid ----------------------

BASH = shutil.which("bash")

ZPOOL = """#!/bin/sh
echo "zpool $*" >> "$FAKE_LOG"
case "$*" in
  "list -H -o name vault")
    if [ -e "$FAKE_DEVICE.synced" ]; then
      case "$FAKE_FINISH" in
        absent) echo "cannot open 'vault': no such pool" >&2; exit 1 ;;
        list-error) echo vault; exit 7 ;;
        list-diagnostic) echo vault; echo "cannot read pool configuration" >&2; exit 0 ;;
        absent-other-error) echo "cannot open 'vault': I/O error" >&2; exit 1 ;;
      esac
    elif [ -n "$FAKE_NEEDS_IMPORT" ] && [ ! -e "$FAKE_DEVICE.imported" ]; then
      echo "cannot open 'vault': no such pool" >&2
      exit 1
    fi
    echo vault ;;
  "import "*) touch "$FAKE_DEVICE.imported"; exit "${FAKE_IMPORT_RC:-0}" ;;
  "list -v -H -P vault")
    device=$FAKE_DEVICE
    if [ -n "$FAKE_IMPORT_FOREIGN" ] && [ -e "$FAKE_DEVICE.imported" ]; then
      device="$FAKE_DEVICE.other"; touch "$device"
    fi
    if [ -e "$FAKE_DEVICE.synced" ]; then
      case "$FAKE_FINISH" in
        vdev-error) printf 'vault\\t%s\\n' "$device"; exit 7 ;;
        vdev-diagnostic) printf 'vault\\t%s\\n' "$device"; echo "I/O error" >&2; exit 0 ;;
        missing-member) printf 'vault\\t%s\\n' "$device"; printf '\\t1234567890\\n'; exit 0 ;;
        empty-vdevs) exit 0 ;;
        partition) device="$FAKE_DEVICE.part"; touch "$device" ;;
        mixed) printf 'vault\\t%s\\n' "$device"; device="$FAKE_DEVICE.other"; touch "$device" ;;
        foreign) device="$FAKE_DEVICE.other"; touch "$device" ;;
      esac
    fi
    printf 'vault\\t%s\\n' "$device" ;;
  "get -H -o value guid vault")
    [ -z "$FAKE_GUID_FAILS" ] || exit 1
    if [ -e "$FAKE_DEVICE.synced" ] && [ "$FAKE_FINISH" = guid-change ]; then echo 99; else echo 42; fi ;;
  "export vault") exit "${FAKE_EXPORT_RC:-0}" ;;
  "list -Hp -o size,alloc,free vault") printf '100\\t10\\t90\\n' ;;
  *) ;;
esac
"""
ZFS = r"""#!/bin/sh
echo "zfs $*" >> "$FAKE_LOG"
case "$*" in
  "list -r -H -t filesystem -o name,mounted,canmount,keystatus,mountpoint vault")
    [ "$FAKE_INVENTORY" = missing-root ] || printf 'vault\tno\ton\tavailable\t/vault\n'
    case "$FAKE_INVENTORY" in
      partial) exit 7 ;;
      noisy) echo "iteration failed" >&2 ;;
      malformed) printf 'vault/photos\tno\ton\tavailable\n' ;;
      foreign) printf 'vault2/photos\tno\ton\tavailable\t/other\n' ;;
    esac
    printf 'vault/photos\tno\ton\tavailable\t/vault/photos\n'
    printf 'vault/photos/local\tno\ton\tavailable\t/vault/photos/local\n'
    printf 'vault/replica\tno\toff\tavailable\tnone\n'
    printf 'vault/replica/fast\tno\toff\tavailable\t/vault/fast\n'
    for child in late/sub late mounted manual legacy locked locked/sub; do
      mounted=no canmount=on key=available point="/vault/fast/$child"
      case "$child" in
        mounted) mounted=yes ;;
        manual) canmount=noauto ;;
        legacy) point=legacy ;;
        locked*) key=unavailable ;;
      esac
      printf 'vault/replica/fast/%s\t%s\t%s\t%s\t%s\n' "$child" "$mounted" "$canmount" "$key" "$point"
    done
    exit 0 ;;
  "--source tank/photos --target vault/photos "*) [ -z "$FAKE_INITIAL" ]; exit $? ;;
  "mount -a"|"mount vault2/"*) echo "vault2/photos unavailable" >&2; exit 1 ;;
  "mount "*)
    if [ "$2" = vault/photos ] && [ -n "$FAKE_INITIAL" ]; then
      echo "cannot mount '$2': Contains partially-completed state from \
\"zfs receive -s\", which can be resumed with \"zfs send -t\"" >&2
      [ "$FAKE_INITIAL" != noisy ] || echo "I/O error" >&2
      exit 1
    fi
    [ "$2" != "$FAKE_MOUNT_FAIL" ]; exit $? ;;
  "list -r -H -t filesystem,volume -o name,receive_resume_token vault/photos" | \
  "list -d 0 -H -t filesystem,volume -o name,receive_resume_token vault/photos")
    root=vault/photos
    case "$FAKE_RECEIVE" in
      absent) echo "cannot open '$root': dataset does not exist" >&2; exit 1 ;;
      unreadable) exit 2 ;;
      root-missing) printf '%s\t-\n' "$root/sub"; exit 0 ;;
    esac
    token=-
    [ "$FAKE_RECEIVE" = clean ] || token=1-abc
    printf '%s\t%s\n' "$root" "$token"
    [ "$2" = -r ] || exit 0
    case "$FAKE_RECEIVE" in
      partial) exit 1 ;;
      noisy) echo "iteration failed" >&2 ;;
      malformed) printf '%s\t\n' "$root/sub"; exit 0 ;;
    esac
    printf '%s\t%s\n' "$root/sub" "$token"
    printf '%s\t-\n' "$root/clean"
    exit 0 ;;
  "receive -A "*) [ "$FAKE_RECEIVE" != abort-error ]; exit $? ;;
esac
case "$1 $2 $3 $4 $5" in
  "list -H -o name "*)
    if [ "$5" = "$FAKE_PROBE_NAME" ]; then
      printf '%s' "$FAKE_PROBE_OUT"
      printf '%s' "$FAKE_PROBE_ERR" >&2
      exit "$FAKE_PROBE_RC"
    fi
    if [ -f "$FAKE_DEVICE.removed" ] && grep -Fxq "$5" "$FAKE_DEVICE.removed"; then
      echo "cannot open '$5': dataset does not exist" >&2; exit 1
    fi
    for name in $FAKE_EXISTING; do
      [ "$name" = "$5" ] && { echo "$5"; exit 0; }
    done
    if [ -n "$FAKE_LIST_ERROR" ]; then echo "$FAKE_LIST_ERROR" >&2; exit 1; fi
    echo "cannot open '$5': dataset does not exist" >&2
    exit 1 ;;
esac
case "$1 $2 $3 $4" in
  "get -H -o value") echo available ;;
  "destroy -r "*) [ -z "$FAKE_DESTROY_FAILS" ] || exit 1; echo "$3" >> "$FAKE_DEVICE.removed" ;;
esac
exit 0
"""
SYNCOID = """#!/bin/sh
touch "$FAKE_DEVICE.synced"
echo "syncoid $*" >> "$FAKE_LOG"
exit "${FAKE_SYNC_RC:-0}"
"""
LOGGER = """#!/bin/sh
shift 2
echo "logger $*" >> "$FAKE_LOG"
"""
WRITER = """#!/bin/sh
echo "state $*" >> "$FAKE_LOG"
"""


def run_script(
    tmp_path: Path,
    existing: str,
    *,
    force_export: bool = False,
    cleanup_job: SyncoidJob | None = None,
    retired: tuple[str, ...] = (RETIRED,),
    **env: str,
) -> tuple[int, list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, content in (("zpool", ZPOOL), ("zfs", ZFS), ("syncoid", SYNCOID), ("logger", LOGGER)):
        stubs.install(bin_dir / name, content)
    stubs.install(bin_dir / "lsblk", '#!/bin/sh\nif [ "$3" = "$FAKE_DEVICE.part" ]; then echo "$FAKE_DEVICE"; fi\n')
    writer = tmp_path / "writer"
    stubs.install(writer, WRITER)
    device = tmp_path / "usb-owned"
    device.write_text("")
    cfg = config(
        jobs=(cleanup_job,) if cleanup_job else JOBS,
        retired_targets=() if cleanup_job else retired,
        abort_partial_receive_script_path=str(tmp_path / "abort"),
        device=str(device),
        force_export=force_export,
        syncoid_path=str(bin_dir / "syncoid"),
        state_writer_path=str(writer),
        exportfs_lock_dir=str(tmp_path / "exports.d"),
        retention_script_path=str(bin_dir / "zfs"),
        wait_for_async_destroy=False,
    )
    script = tmp_path / "zfs-usb-replication.sh"
    script.write_text(render(cfg, "zfs-usb-replication.sh"))
    log = tmp_path / "log"
    log.write_text("")
    result = subprocess.run(
        [str(BASH), str(script)],
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            # See tests/conftest.py: without a locale, macOS bash's $(LC_ALL=C ...) may crash.
            "LANG": "C",
            "FAKE_LOG": str(log),
            "FAKE_DEVICE": str(device),
            "FAKE_EXISTING": f"tank {existing}",
            **env,
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result.returncode, log.read_text().splitlines()


needs_bash4 = pytest.mark.skipif(
    BASH is None or subprocess.run([BASH, "-c", "((BASH_VERSINFO[0] >= 4))"], check=False).returncode != 0,
    reason="the USB script needs bash 4 (mapfile)",
)


@needs_bash4
@pytest.mark.parametrize("needs_import", ["1", ""])
def test_mount_only_transfer_filesystems_in_mountpoint_order(tmp_path: Path, needs_import: str) -> None:
    rc, log = run_script(tmp_path, "", FAKE_NEEDS_IMPORT=needs_import)

    assert rc == 0, log
    assert [line for line in log if line.startswith("zfs mount ")] == [
        "zfs mount vault",
        "zfs mount vault/replica/fast/late",
        "zfs mount vault/replica/fast/late/sub",
        "zfs mount vault/photos",
    ]
    assert log.index("zfs mount vault/photos") < next(
        i for i, line in enumerate(log) if line.startswith("zfs --source")
    )
    assert any(line.startswith("syncoid ") for line in log)
    assert ("zpool export vault" in log) == bool(needs_import)
    assert any("--result success" in line for line in log)


@needs_bash4
@pytest.mark.parametrize("scenario", ["partial", "noisy", "malformed", "foreign", "missing-root", "mount"])
def test_mount_failure_stops_before_retention_and_sync(tmp_path: Path, scenario: str) -> None:
    rc, log = run_script(tmp_path, "", FAKE_NEEDS_IMPORT="1", FAKE_INVENTORY=scenario, FAKE_MOUNT_FAIL="vault/photos")

    assert rc != 0, log
    assert any(line.startswith("zfs mount ") for line in log) == (scenario == "mount")
    assert not any(line.startswith(("zfs --source", "syncoid ")) for line in log)
    assert "zpool export vault" in log
    assert any("--result failed" in line for line in log)
    assert not any("--result success" in line for line in log)


@needs_bash4
@pytest.mark.parametrize("abort", [True, False])
@pytest.mark.parametrize("initial", ["yes", "noisy"])
def test_interrupted_initial_receive_reaches_recovery_only_for_exact_error(
    tmp_path: Path, abort: bool, initial: str
) -> None:
    job = SyncoidJob(source="tank/photos", target="vault/photos", abort_partial_receive=abort)
    stubs.install(tmp_path / "abort", render(config(), "zfs-syncoid-abort-partial-receive.sh"))
    rc, log = run_script(tmp_path, "", cleanup_job=job, FAKE_RECEIVE="pending", FAKE_INITIAL=initial)

    success = initial == "yes"
    assert "zfs mount vault/photos" in log
    assert (rc == 0) == success, log
    assert not any(line.startswith("zfs --source tank/photos ") for line in log)
    assert any(line.startswith("zfs --source tank/replica/fast/general ") for line in log) == success
    assert ("zfs receive -A vault/photos" in log) == (abort and success)
    assert any(line.startswith("syncoid ") for line in log) == success
    assert any("--result success" in line for line in log) == success


@needs_bash4
def test_an_existing_retired_target_without_source_is_destroyed_and_logged(tmp_path: Path) -> None:
    rc, log = run_script(tmp_path, RETIRED)

    assert rc == 0, log
    destroy = log.index(f"zfs destroy -r {RETIRED}")
    assert f"logger Destroying retired target {RETIRED} on {tmp_path}/usb-owned" in log
    assert f"logger Destroyed retired target {RETIRED} on {tmp_path}/usb-owned" in log
    assert destroy < log.index("zfs mount vault")
    assert destroy < min(i for i, line in enumerate(log) if line.startswith("syncoid "))
    assert any(line.startswith("state ") and "--result success" in line for line in log)


@needs_bash4
@pytest.mark.parametrize(
    ("name", "status", "out", "err"),
    [
        ("tank/replica/fast/old", 1, "", "cannot open '{name}': dataset does not exist\nI/O error\n"),
        ("tank/replica/fast/old", 2, "", "cannot open '{name}': dataset does not exist\n"),
        ("tank/replica/fast/old", 1, "partial\n", "cannot open '{name}': dataset does not exist\n"),
        ("tank/replica/fast/old", 1, "", "cannot open 'other': dataset does not exist\n"),
        ("tank", 1, "", "cannot open '{name}': dataset does not exist\n"),
        ("tank", 0, "tank\n", "I/O error\n"),
        ("tank", 0, "other\n", ""),
        ("vault/replica/fast/old", 0, "other\n", ""),
    ],
)
def test_inconclusive_retirement_preserves_all_targets(
    tmp_path: Path, name: str, status: int, out: str, err: str
) -> None:
    targets = (RETIRED, "vault/replica/fast/old")
    rc, log = run_script(
        tmp_path,
        " ".join(targets),
        retired=targets,
        FAKE_PROBE_NAME=name,
        FAKE_PROBE_RC=str(status),
        FAKE_PROBE_OUT=out,
        FAKE_PROBE_ERR=err.format(name=name),
    )
    assert rc != 0, log
    assert not any(line.startswith(("zfs destroy", "syncoid ")) for line in log)
    assert any("--result failed" in line for line in log)


@needs_bash4
def test_retirement_retry_only_destroys_declared_targets_once(tmp_path: Path) -> None:
    targets = (RETIRED, "vault/replica/fast/old")
    for expected in [list(targets), []]:
        rc, log = run_script(tmp_path, " ".join((*targets, "vault/replica/fast/keep")), retired=targets)
        assert rc == 0, log
        assert [line.removeprefix("zfs destroy -r ") for line in log if line.startswith("zfs destroy")] == expected


@needs_bash4
def test_an_absent_retired_target_is_no_error(tmp_path: Path) -> None:
    rc, log = run_script(tmp_path, "")

    assert rc == 0, log
    assert not any("destroy" in line for line in log)
    assert any(line.startswith("syncoid ") for line in log)


@needs_bash4
def test_a_failed_destroy_fails_the_run_before_any_sync(tmp_path: Path) -> None:
    rc, log = run_script(tmp_path, RETIRED, FAKE_DESTROY_FAILS="1")

    assert rc != 0
    assert not any(line.startswith("syncoid ") for line in log)
    assert any(line.startswith("state ") and "--result failed" in line for line in log)


@needs_bash4
def test_a_retired_target_whose_source_still_exists_is_kept(tmp_path: Path) -> None:
    rc, log = run_script(tmp_path, f"{RETIRED} tank/replica/fast/minio")

    assert rc != 0
    assert not any(line.startswith("zfs destroy") for line in log)
    assert any("still has its source tank/replica/fast/minio; refusing" in line for line in log)


@needs_bash4
def test_an_unreadable_dataset_state_fails_without_destroying(tmp_path: Path) -> None:
    rc, log = run_script(tmp_path, "", FAKE_LIST_ERROR="cannot open: I/O error")

    assert rc != 0
    assert not any(line.startswith("zfs destroy") for line in log)
    assert any("Cannot check dataset" in line for line in log)


@needs_bash4
@pytest.mark.parametrize(
    ("finish", "state"),
    [
        ("vdev-error", "unknown"),
        ("list-error", "unknown"),
        ("list-diagnostic", "unknown"),
        ("absent-other-error", "unknown"),
        ("vdev-diagnostic", "unknown"),
        ("missing-member", "unknown"),
        ("empty-vdevs", "unknown"),
        ("foreign", "foreign"),
        ("mixed", "foreign"),
        ("guid-change", "foreign"),
    ],
)
def test_unconfirmed_finish_after_import_fails_without_export(tmp_path: Path, finish: str, state: str) -> None:
    rc, log = run_script(tmp_path, "", FAKE_NEEDS_IMPORT="1", FAKE_FINISH=finish)

    assert rc != 0
    assert any(line.startswith("syncoid ") for line in log)
    assert any(f"(state: {state})" in line for line in log)
    assert "zpool export vault" not in log
    assert "zfs unmount -r vault" not in log
    assert any("--result failed --exit-code 1" in line for line in log)
    assert not any("--result success" in line for line in log)


@needs_bash4
@pytest.mark.parametrize(
    ("import_needed", "force_export", "finish", "exports"),
    [
        ("1", False, "partition", 1),
        ("1", False, "", 1),
        ("", True, "", 1),
        ("", False, "", 0),
        ("1", False, "absent", 0),
    ],
)
def test_confirmed_finish_respects_import_and_export_policy(
    tmp_path: Path, import_needed: str, force_export: bool, finish: str, exports: int
) -> None:
    rc, log = run_script(tmp_path, "", force_export=force_export, FAKE_NEEDS_IMPORT=import_needed, FAKE_FINISH=finish)

    assert rc == 0, log
    assert log.count("zpool export vault") == exports
    assert any("--result success" in line for line in log)


@needs_bash4
def test_finish_failure_preserves_the_syncoid_error(tmp_path: Path) -> None:
    rc, log = run_script(tmp_path, "", FAKE_SYNC_RC="23", FAKE_FINISH="vdev-error")

    assert rc == 23
    assert any("--result failed --exit-code 23" in line for line in log)


@needs_bash4
def test_unreadable_guid_stops_before_replication(tmp_path: Path) -> None:
    rc, log = run_script(tmp_path, "", FAKE_NEEDS_IMPORT="1", FAKE_GUID_FAILS="1")

    assert rc != 0
    assert not any(line.startswith("syncoid ") for line in log)
    assert any("Cannot read the guid" in line for line in log)
    # Without any known guid the path check still cleans up the import.
    assert "zpool export vault" in log
    assert any("--result failed" in line for line in log)


@needs_bash4
def test_imported_pool_on_another_drive_stops_before_changes(tmp_path: Path) -> None:
    rc, log = run_script(tmp_path, "", FAKE_NEEDS_IMPORT="1", FAKE_IMPORT_FOREIGN="1")

    assert rc != 0
    assert any("is not confirmed" in line and "(state: foreign)" in line for line in log)
    assert not any(line.startswith(("syncoid ", "zfs load-key", "zfs mount")) for line in log)
    assert "zpool export vault" not in log
    assert any("--result failed" in line for line in log)


@needs_bash4
def test_failed_import_that_made_the_pool_visible_still_exports(tmp_path: Path) -> None:
    rc, log = run_script(tmp_path, "", FAKE_NEEDS_IMPORT="1", FAKE_IMPORT_RC="17")

    assert rc == 17
    assert "zpool export vault" in log
    assert not any(line.startswith("syncoid ") for line in log)
    assert any("--result failed --exit-code 17" in line for line in log)


@pytest.mark.parametrize("caller", ["unit", pytest.param("usb", marks=needs_bash4)])
@pytest.mark.parametrize(
    ("scenario", "recursive", "success", "aborted"),
    [
        ("clean", True, True, []),
        ("absent", True, True, []),
        ("pending", True, True, ["vault/photos", "vault/photos/sub"]),
        ("pending", False, True, ["vault/photos"]),
        ("partial", True, False, []),
        ("noisy", True, False, []),
        ("malformed", True, False, []),
        ("root-missing", True, False, []),
        ("unreadable", False, False, []),
        ("abort-error", True, False, ["vault/photos"]),
        ("missing-helper", True, False, []),
    ],
)
def test_partial_receive_preflight(
    tmp_path: Path, caller: str, scenario: str, recursive: bool, success: bool, aborted: list[str]
) -> None:
    job = SyncoidJob(source="tank/photos", target="vault/photos", recursive=recursive, abort_partial_receive=True)
    helper = tmp_path / "abort"
    cfg = SyncoidConfig(jobs=(job,), abort_partial_receive_script_path=str(helper))
    if scenario != "missing-helper":
        stubs.install(helper, render(cfg, "zfs-syncoid-abort-partial-receive.sh"))
    if caller == "usb":
        rc, lines = run_script(tmp_path, "", cleanup_job=job, FAKE_RECEIVE=scenario)
        assert any(line.startswith("syncoid ") for line in lines) == success
        assert any(f"--result {'success' if success else 'failed'} " in line for line in lines)
    else:
        unit = render(cfg, "zfs-syncoid-replication.service")
        pre = next(line.removeprefix("ExecStart=") for line in unit.splitlines() if line.startswith("ExecStart="))
        assert shlex.split(pre) == [str(helper), job.target, str(recursive).lower()]
        stubs.install(tmp_path / "zfs", ZFS)
        stubs.install(tmp_path / "logger", LOGGER)
        log = tmp_path / "log"
        log.touch()
        env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "FAKE_LOG": str(log), "FAKE_RECEIVE": scenario}
        if scenario == "missing-helper":
            with pytest.raises(FileNotFoundError):
                subprocess.run(shlex.split(pre), env=env, timeout=10)
            return
        rc = subprocess.run(shlex.split(pre), env=env, timeout=10).returncode
        lines = log.read_text().splitlines()
    assert (rc == 0) == success, lines
    assert [line.removeprefix("zfs receive -A ") for line in lines if line.startswith("zfs receive -A ")] == aborted


@pytest.mark.parametrize("cleanup", [True, False])
def test_usb_deploy_installs_the_partial_receive_helper_its_jobs_call(cleanup: bool) -> None:
    from ops_deploy.infra.backup import deploy_usb_replication
    from ops_deploy.testing import run_deploy_fake
    from tests import fakehost

    job = SyncoidJob(source="tank/photos", target="vault/photos", abort_partial_receive=cleanup)
    cfg = UsbReplicationConfig(
        pool="vault", device="/dev/test", jobs=(job,), key_manage=False, abort_partial_receive_script_path="/opt/abort"
    )
    run = run_deploy_fake(deploy_usb_replication, cfg, responses=fakehost.UBUNTU)
    assert run.succeeded, str(run.error)
    uploads = dict(run.uploads)
    if cleanup:
        assert uploads["/opt/abort"].decode() == render(cfg, "zfs-syncoid-abort-partial-receive.sh")
        assert b'fail "Failed to abort partial receive' in uploads["/opt/abort"]
    else:
        assert "/opt/abort" not in uploads
