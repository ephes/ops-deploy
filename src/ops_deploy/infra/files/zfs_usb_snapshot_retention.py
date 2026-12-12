#!/usr/bin/env python3
"""Prune old managed target-only snapshots before USB replication.

Target snapshots whose GUID is still held by a source snapshot or bookmark are
incremental anchors (for example of a rotated drive) and are never pruned.
"""

from __future__ import annotations

import argparse
import os
import re
from dataclasses import dataclass
import subprocess
import time
from typing import Iterable


@dataclass(frozen=True)
class Snapshot:
    name: str
    creation_epoch: int
    guid: str


def _dataset_probe(dataset: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["zfs", "list", "-H", "-o", "name", dataset],
        check=False,
        capture_output=True,
        text=True,
        errors="backslashreplace",
        env={**os.environ, "LC_ALL": "C"},
    )


def dataset_exists(dataset: str) -> bool:
    result = _dataset_probe(dataset)
    if result.returncode == 0 and result.stdout.splitlines() == [dataset] and not result.stderr:
        return True
    pool = dataset.partition("/")[0]
    if (
        pool != dataset
        and result.returncode == 1
        and not result.stdout
        and result.stderr.rstrip("\n") == f"cannot open '{dataset}': dataset does not exist"
    ):
        pool_result = _dataset_probe(pool)
        if pool_result.returncode == 0 and pool_result.stdout.splitlines() == [pool] and not pool_result.stderr:
            return False
        raise RuntimeError(f"target lookup for {dataset}: cannot confirm pool {pool}: {pool_result.stderr.strip()}")
    raise RuntimeError(f"target lookup for {dataset} failed: {result.stderr.strip() or 'unexpected zfs list output'}")


def list_snapshots(dataset: str, kind: str = "snapshot") -> list[Snapshot]:
    """List in pool order (createtxg); creation times follow the clock, which can jump."""
    separator = "#" if kind == "bookmark" else "@"
    result = subprocess.run(
        [
            "zfs",
            "list",
            "-H",
            "-p",
            "-t",
            kind,
            "-o",
            "name,creation,guid",
            "-s",
            "createtxg",
            "-d",
            "1",
            dataset,
        ],
        check=False,
        capture_output=True,
    )
    # Bytes, not text mode: universal newlines would turn a stray "\r" into a
    # line end before the checks below.
    stdout = result.stdout.decode("utf-8", "backslashreplace")
    stderr = result.stderr.decode("utf-8", "backslashreplace")
    query = f"{kind} inventory for {dataset}"
    if result.returncode or stderr:
        raise RuntimeError(f"{query} failed (exit {result.returncode}): {stderr.strip()}")
    if stdout and not stdout.endswith("\n"):
        raise RuntimeError(f"{query} is truncated: its last line has no newline")
    snapshots: list[Snapshot] = []
    names: set[str] = set()
    for number, line in enumerate(stdout.split("\n")[:-1], 1):
        fields = line.split("\t")
        full_name = fields[0]
        owner, marker, name = full_name.partition(separator)
        if marker and owner.startswith(f"{dataset}/"):
            continue  # an entry of a child dataset
        # No "%": zfs destroy reads it as a snapshot range.
        if (
            owner != dataset
            or not marker
            or len(full_name) >= 256
            or name in {".", ".."}
            or not re.fullmatch(r"[a-zA-Z0-9_.: -]+", name)
            or len(fields) != 3
            or not re.fullmatch(r"[0-9]{1,20}", fields[1])
            or not int(fields[1]) < 2**64
            or not re.fullmatch(r"[0-9]{1,20}", fields[2])
            or not 0 < int(fields[2]) < 2**64
        ):
            raise RuntimeError(f"invalid {query} at line {number}")
        if name in names:  # zfs destroy goes by name: a second row would make the GUID ambiguous
            raise RuntimeError(f"duplicate name in {query} at line {number}")
        names.add(name)
        snapshots.append(Snapshot(name=name, creation_epoch=int(fields[1]), guid=str(int(fields[2]))))
    return snapshots


def select_prunable_snapshots(
    *,
    source_names: set[str],
    target_snapshots: Iterable[Snapshot],
    cutoff_epoch: int,
    prefixes: tuple[str, ...],
    anchor_guids: frozenset[str] = frozenset(),
) -> list[Snapshot]:
    return [
        snapshot
        for snapshot in target_snapshots
        if snapshot.creation_epoch < cutoff_epoch
        and snapshot.name not in source_names
        and snapshot.guid not in anchor_guids
        and snapshot.name.startswith(prefixes)
    ]


def prune(
    *,
    source: str,
    target: str,
    keep_days: int,
    prefixes: tuple[str, ...],
    now_epoch: int | None = None,
    dry_run: bool = False,
) -> list[Snapshot]:
    if not prefixes or any(
        not isinstance(prefix, str) or not prefix for prefix in prefixes
    ):
        raise ValueError("retention prefixes must be non-empty strings")

    if not dataset_exists(target):
        # Nothing to prune before the first (re)seed creates the target.
        print(f"retention skipped for {target}: target does not exist yet")
        return []

    source_snapshots = list_snapshots(source)
    source_bookmarks = list_snapshots(source, kind="bookmark")
    target_snapshots = list_snapshots(target)
    source_by_name = {snapshot.name: snapshot.guid for snapshot in source_snapshots}
    bookmark_guids = frozenset(bookmark.guid for bookmark in source_bookmarks)
    snapshot_guids = frozenset(source_by_name.values())
    anchor_guids = snapshot_guids | bookmark_guids
    common = [s for s in target_snapshots if s.guid in anchor_guids]
    if not common:
        raise RuntimeError(
            f"refusing retention for {target}: no common snapshot with {source}"
        )

    # Syncoid continues from its newest match by creation time: a snapshot with
    # the same name and GUID, else a bookmark. A renamed match must lie strictly
    # before it, or a rollback could remove it. Where the clock went back, creation
    # times disagree with the pool order and cannot show that.
    named = [s for s in common if source_by_name.get(s.name) == s.guid]
    bases = named or [s for s in common if s.guid not in snapshot_guids]
    renamed = [s for s in common if s.guid in snapshot_guids and s not in named]
    epochs = [s.creation_epoch for s in common]
    if renamed and (
        epochs != sorted(epochs)
        or max(s.creation_epoch for s in renamed) >= max((s.creation_epoch for s in bases), default=-1)
    ):
        raise RuntimeError(
            f"refusing retention for {target}: renamed snapshots match {source} by GUID; "
            "restore a matching snapshot name before running Syncoid"
        )

    current_epoch = now_epoch if now_epoch is not None else int(time.time())
    cutoff_epoch = current_epoch - (keep_days * 86400)
    selected = select_prunable_snapshots(
        source_names=set(source_by_name),
        target_snapshots=target_snapshots,
        cutoff_epoch=cutoff_epoch,
        prefixes=prefixes,
        anchor_guids=anchor_guids,
    )
    for snapshot in selected:
        full_name = f"{target}@{snapshot.name}"
        if dry_run:
            print(f"would destroy {full_name}")
        else:
            subprocess.run(["zfs", "destroy", full_name], check=True)
            print(f"destroyed {full_name}")
    print(
        f"retention complete for {target}: keep_days={keep_days}, "
        f"common={len(common)}, pruned={len(selected)}, dry_run={dry_run}"
    )
    return selected


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--keep-days", required=True, type=int)
    parser.add_argument("--prefix", action="append", dest="prefixes", required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.keep_days < 1:
        parser.error("--keep-days must be at least 1")
    prune(
        source=args.source,
        target=args.target,
        keep_days=args.keep_days,
        prefixes=tuple(args.prefixes),
        dry_run=args.dry_run,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
