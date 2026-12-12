from __future__ import annotations

import subprocess
from typing import Any

import pytest

from ops_deploy.infra.files import zfs_usb_snapshot_retention as retention


@pytest.fixture(autouse=True)
def refuse_host_zfs(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test reaches host ZFS; a test that expects a command installs a fake."""

    def refuse(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise AssertionError(f"unexpected host command: {args!r}")

    monkeypatch.setattr(subprocess, "run", refuse)


def test_select_prunes_only_old_managed_target_only_snapshots() -> None:
    snapshots = [
        retention.Snapshot("autosnap_old", 100, "1"),
        retention.Snapshot("syncoid_fractal_old", 110, "2"),
        retention.Snapshot("syncoid_usb_common", 120, "3"),
        retention.Snapshot("manual_keep", 90, "4"),
        retention.Snapshot("autosnap_recent", 300, "5"),
    ]

    selected = retention.select_prunable_snapshots(
        source_names={"syncoid_usb_common"},
        target_snapshots=snapshots,
        cutoff_epoch=200,
        prefixes=("autosnap_", "syncoid_fractal_", "syncoid_usb_"),
    )

    assert [snapshot.name for snapshot in selected] == [
        "autosnap_old",
        "syncoid_fractal_old",
    ]


def test_prune_refuses_when_replica_has_no_common_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_list(dataset: str, kind: str = "snapshot") -> list[retention.Snapshot]:
        if kind == "bookmark":
            return []
        if dataset == "source":
            return [retention.Snapshot("source_only", 100, "1")]
        return [retention.Snapshot("target_only", 100, "2")]

    monkeypatch.setattr(retention, "list_snapshots", fake_list)
    monkeypatch.setattr(retention, "dataset_exists", lambda dataset: True)

    with pytest.raises(RuntimeError, match="no common snapshot"):
        retention.prune(
            source="source",
            target="target",
            keep_days=60,
            prefixes=("autosnap_",),
            now_epoch=10_000_000,
        )


def test_dry_run_preserves_common_and_does_not_destroy(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_list(dataset: str, kind: str = "snapshot") -> list[retention.Snapshot]:
        if kind == "bookmark":
            return []
        if dataset == "source":
            return [retention.Snapshot("syncoid_usb_common", 100, "7")]
        return [
            retention.Snapshot("autosnap_old", 50, "6"),
            retention.Snapshot("syncoid_usb_common", 100, "7"),
        ]

    monkeypatch.setattr(retention, "list_snapshots", fake_list)
    monkeypatch.setattr(retention, "dataset_exists", lambda dataset: True)
    calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: calls.append(args))

    selected = retention.prune(
        source="source",
        target="target",
        keep_days=1,
        prefixes=("autosnap_", "syncoid_usb_"),
        now_epoch=200_000,
        dry_run=True,
    )

    assert [snapshot.name for snapshot in selected] == ["autosnap_old"]
    assert calls == []


def test_prune_refuses_same_name_with_different_guid(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_list(dataset: str, kind: str = "snapshot") -> list[retention.Snapshot]:
        if kind == "bookmark":
            return []
        guid = "source-guid" if dataset == "source" else "target-guid"
        return [retention.Snapshot("syncoid_usb_same_name", 100, guid)]

    monkeypatch.setattr(retention, "list_snapshots", fake_list)
    monkeypatch.setattr(retention, "dataset_exists", lambda dataset: True)

    with pytest.raises(RuntimeError, match="no common snapshot"):
        retention.prune(
            source="source",
            target="target",
            keep_days=60,
            prefixes=("syncoid_usb_",),
            now_epoch=10_000_000,
        )


@pytest.mark.parametrize("prefixes", [(), ("",)])
def test_prune_refuses_empty_prefixes(prefixes: tuple[str, ...]) -> None:
    with pytest.raises(ValueError, match="non-empty strings"):
        retention.prune(
            source="source",
            target="target",
            keep_days=60,
            prefixes=prefixes,
            now_epoch=10_000_000,
        )


def test_select_keeps_old_target_snapshot_held_by_a_source_bookmark() -> None:
    snapshots = [
        retention.Snapshot("syncoid_fractal_anchor", 100, "anchor-guid"),
        retention.Snapshot("autosnap_old", 110, "old-guid"),
    ]

    selected = retention.select_prunable_snapshots(
        source_names=set(),
        target_snapshots=snapshots,
        cutoff_epoch=200,
        prefixes=("autosnap_", "syncoid_fractal_"),
        anchor_guids=frozenset({"anchor-guid"}),
    )

    assert [snapshot.name for snapshot in selected] == ["autosnap_old"]


def test_prune_accepts_a_bookmark_as_the_only_common_anchor(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_list(dataset: str, kind: str = "snapshot") -> list[retention.Snapshot]:
        if dataset == "source":
            if kind == "bookmark":
                return [retention.Snapshot("syncoid_fractal_anchor", 100, "anchor-guid")]
            return [retention.Snapshot("autosnap_new", 900_000, "new-guid")]
        return [
            retention.Snapshot("autosnap_old", 50, "old-guid"),
            retention.Snapshot("syncoid_fractal_anchor", 100, "anchor-guid"),
        ]

    monkeypatch.setattr(retention, "list_snapshots", fake_list)
    monkeypatch.setattr(retention, "dataset_exists", lambda dataset: True)

    selected = retention.prune(
        source="source",
        target="target",
        keep_days=1,
        prefixes=("autosnap_", "syncoid_fractal_"),
        now_epoch=1_000_000,
        dry_run=True,
    )

    assert [snapshot.name for snapshot in selected] == ["autosnap_old"]


def test_prune_skips_a_target_that_does_not_exist_yet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(retention, "dataset_exists", lambda dataset: False)

    def fail_list(*args: object, **kwargs: object) -> None:
        raise AssertionError("must not list snapshots of a missing target")

    monkeypatch.setattr(retention, "list_snapshots", fail_list)

    assert retention.prune(source="source", target="target", keep_days=60, prefixes=("autosnap_",), now_epoch=10) == []


Inventory = tuple[dict[tuple[str, str], tuple[int, str, str]], list[str]]


@pytest.fixture
def zfs_inventory(monkeypatch: pytest.MonkeyPatch) -> Inventory:
    replies = {
        ("vault/data", "name"): (0, "vault/data\n", ""),
        ("vault", "name"): (0, "vault\n", ""),
        ("tank/data", "snapshot"): (0, "tank/data@common\t20\t7\n", ""),
        ("tank/data", "bookmark"): (0, "tank/data#held\t30\t8\ntank/data/child#other\t5\t9\n", ""),
        ("vault/data", "snapshot"): (
            0,
            "vault/data@autosnap_old\t10\t9\nvault/data@common\t20\t7\nvault/data@autosnap_anchor\t30\t8\n",
            "",
        ),
    }
    destroyed: list[str] = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[Any]:
        if argv[1] == "destroy":
            destroyed.append(argv[-1])
            return subprocess.CompletedProcess(argv, 0)
        query = argv[argv.index("-t") + 1] if "-t" in argv else "name"
        assert query == "name" or argv[argv.index("-s") + 1] == "createtxg"
        code, stdout, stderr = replies[argv[-1], query]
        if code and kwargs.get("check"):
            raise subprocess.CalledProcessError(code, argv, stdout, stderr)
        if kwargs.get("text"):  # universal newlines, as a real pipe in text mode
            stdout, stderr = (v.replace("\r\n", "\n").replace("\r", "\n") for v in (stdout, stderr))
            return subprocess.CompletedProcess(argv, code, stdout, stderr)
        return subprocess.CompletedProcess(argv, code, stdout.encode(), stderr.encode())

    monkeypatch.setattr(subprocess, "run", run)
    return replies, destroyed


def rotate(dry_run: bool) -> list[str]:
    return [
        snapshot.name
        for snapshot in retention.prune(
            source="tank/data",
            target="vault/data",
            keep_days=1,
            prefixes=("autosnap_",),
            now_epoch=200_000,
            dry_run=dry_run,
        )
    ]


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize(
    ("dataset", "kind", "line"),
    [
        ("tank/data", "bookmark", "tank/data#held\tunreadable\t8"),
        ("tank/data", "bookmark", "tank/data#held\t30\t-"),
        ("tank/data", "bookmark", "tank/data#held\t30\t8\textra"),
        ("tank/data", "snapshot", "tank/data@broken\t20"),
        ("vault/data", "snapshot", "vault/data@\t30\t8"),
        ("vault/data", "snapshot", "other@foreign\t30\t8"),
        ("vault/data", "snapshot", "vault/data@autosnap_a%autosnap_z\t10\t5"),  # a zfs destroy range
        ("tank/data", "bookmark", "tank/data/held\t30\t8"),  # no separator: not a child entry
        ("tank/data", "bookmark", f"tank/data#held\t{2**64}\t8"),
        ("vault/data", "snapshot", "vault/data@autosnap_anchor\t30\t6"),  # the protected name again
    ],
)
def test_incomplete_inventory_stops_rotation(
    zfs_inventory: Inventory,
    dataset: str,
    kind: str,
    line: str,
    dry_run: bool,
) -> None:
    replies, destroyed = zfs_inventory
    valid = "" if kind == "bookmark" else replies[dataset, kind][1]
    replies[dataset, kind] = (0, valid + line + "\n", "")
    with pytest.raises(RuntimeError, match=rf"{kind}.*{dataset}"):
        rotate(dry_run)
    assert destroyed == []


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("error", ["permission denied", "pool I/O error", "missing pool", "first seed"])
def test_target_probe(zfs_inventory: Inventory, error: str, dry_run: bool) -> None:
    replies, destroyed = zfs_inventory
    reason = "dataset does not exist" if error in {"missing pool", "first seed"} else error
    replies["vault/data", "name"] = (1, "", f"cannot open 'vault/data': {reason}\n")
    replies["vault", "name"] = (1, "", "pool unavailable") if error == "missing pool" else (0, "vault\n", "")
    if error == "first seed":
        assert rotate(dry_run) == []
    else:
        with pytest.raises(RuntimeError, match="vault/data"):
            rotate(dry_run)
    assert destroyed == []


@pytest.mark.parametrize("dry_run", [True, False])
def test_readable_rotation_preserves_bookmark_target(zfs_inventory: Inventory, dry_run: bool) -> None:
    assert rotate(dry_run) == ["autosnap_old"]
    assert zfs_inventory[1] == ([] if dry_run else ["vault/data@autosnap_old"])


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize(
    ("bookmark_renamed", "independent_epoch", "can_prune"),
    [(False, None, False), (True, None, False), (False, 30, True), (True, 30, True), (False, 15, False)],
)
def test_rotation_keeps_renamed_source_snapshot(
    zfs_inventory: Inventory, dry_run: bool, bookmark_renamed: bool, independent_epoch: int | None, can_prune: bool
) -> None:
    replies, destroyed = zfs_inventory
    replies["tank/data", "snapshot"] = (0, "tank/data@renamed\t20\t7\n", "")
    rows = [(10, "vault/data@autosnap_old\t10\t9\n"), (20, "vault/data@autosnap_original\t20\t7\n")]
    bookmarks = "tank/data#renamed\t20\t7\n" if bookmark_renamed else ""
    if independent_epoch is not None:
        bookmarks += f"tank/data#held\t{independent_epoch}\t8\n"
        rows.append((independent_epoch, f"vault/data@autosnap_anchor\t{independent_epoch}\t8\n"))
    target = "".join(row for _, row in sorted(rows))
    replies["tank/data", "bookmark"] = (0, bookmarks, "")
    replies["vault/data", "snapshot"] = (0, target, "")

    if not can_prune:
        with pytest.raises(RuntimeError, match="restore a matching snapshot name"):
            rotate(dry_run)
        assert destroyed == []
        return

    assert rotate(dry_run) == ["autosnap_old"]
    assert destroyed == ([] if dry_run else ["vault/data@autosnap_old"])


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("named_epoch", [15, 25])
def test_named_base_takes_priority_over_newer_bookmark(
    zfs_inventory: Inventory, dry_run: bool, named_epoch: int
) -> None:
    replies, destroyed = zfs_inventory
    replies["tank/data", "snapshot"] = (0, f"tank/data@common\t{named_epoch}\t6\ntank/data@renamed\t20\t7\n", "")
    rows = [
        (10, "autosnap_old", 9),
        (named_epoch, "common", 6),
        (20, "autosnap_original", 7),
        (30, "autosnap_anchor", 8),
    ]
    target = "".join(f"vault/data@{name}\t{epoch}\t{guid}\n" for epoch, name, guid in sorted(rows))
    replies["vault/data", "snapshot"] = (0, target, "")
    if named_epoch < 20:
        with pytest.raises(RuntimeError, match="restore a matching snapshot name"):
            rotate(dry_run)
        assert destroyed == []
    else:
        assert rotate(dry_run) == ["autosnap_old"]
        assert destroyed == ([] if dry_run else ["vault/data@autosnap_old"])


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize(
    "rows",
    [
        [(25, "common", 6), (20, "autosnap_original", 7)],  # the clock went back
        [(100, "autosnap_original", 7), (90, "autosnap_second", 5), (95, "autosnap_anchor", 8)],
        [(20, "common", 6), (20, "autosnap_original", 7)],  # the same second
    ],
)
def test_renamed_match_needs_a_clearly_newer_base(
    zfs_inventory: Inventory, dry_run: bool, rows: list[tuple[int, str, int]]
) -> None:
    replies, destroyed = zfs_inventory
    source = "tank/data@common\t25\t6\ntank/data@renamed\t20\t7\ntank/data@moved\t90\t5\n"
    replies["tank/data", "snapshot"] = (0, source, "")
    replies["tank/data", "bookmark"] = (0, "tank/data#first\t100\t7\ntank/data#held\t95\t8\n", "")
    target = "".join(f"vault/data@{name}\t{epoch}\t{guid}\n" for epoch, name, guid in [(10, "autosnap_old", 9), *rows])
    replies["vault/data", "snapshot"] = (0, target, "")
    with pytest.raises(RuntimeError, match="restore a matching snapshot name"):
        rotate(dry_run)
    assert destroyed == []


@pytest.mark.parametrize("dry_run", [True, False])
def test_truncated_inventory_stops_rotation(zfs_inventory: Inventory, dry_run: bool) -> None:
    replies, destroyed = zfs_inventory
    # Cut inside the last GUID: "8" would still parse, as another bookmark's GUID.
    replies["tank/data", "bookmark"] = (0, "tank/data#held\t30\t8", "")
    with pytest.raises(RuntimeError, match="bookmark inventory for tank/data is truncated"):
        rotate(dry_run)
    assert destroyed == []


@pytest.mark.parametrize("dry_run", [True, False])
def test_carriage_return_does_not_end_an_inventory_line(zfs_inventory: Inventory, dry_run: bool) -> None:
    replies, destroyed = zfs_inventory
    replies["tank/data", "bookmark"] = (0, "tank/data#held\t30\t8\r", "")
    with pytest.raises(RuntimeError, match="bookmark inventory for tank/data"):
        rotate(dry_run)
    assert destroyed == []
