"""Retention across overlapping processes using the rendered Graphyard runner."""

import multiprocessing
import os
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any

import pytest

from tests.test_echoport_runner_fresh_install import load_runner


def _runner(work: Path) -> Any:
    runner = load_runner("graphyard-backup")
    runner.WORK_DIR = str(work)
    runner.WORK_OWNER_UID = os.geteuid()
    runner.prepare_work_dir = lambda: work.stat().st_dev
    runner.emit_step = lambda *_: None
    return runner


def _writer(work: Path, channel: Connection) -> None:
    runner = _runner(work)
    path = runner.create_run_dir("graphyard-backup-")
    with (path / "archive").open("wb") as archive:
        channel.send(path)
        if channel.poll(30) and channel.recv() == "finish":
            archive.write(b"complete")


@pytest.mark.parametrize("crash", [False, True])
def test_expired_run_is_pruned_only_after_owner_exits(tmp_path: Path, crash: bool) -> None:
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    writer = ctx.Process(target=_writer, args=(tmp_path, child))
    legacy = tmp_path / "graphyard-backup-legacy"
    legacy.mkdir()
    os.utime(legacy, (1, 1))
    writer.start()
    child.close()
    try:
        assert parent.poll(15)
        path: Path = parent.recv()
        archive = path / "archive"
        inode = archive.stat().st_ino
        runner = _runner(tmp_path)
        os.utime(path, (1, 1))
        second = runner.create_run_dir("graphyard-backup-")
        assert second != path
        assert archive.stat().st_ino == inode
        assert not path.name.startswith(runner.RUN_DIR_PREFIXES)
        if crash:
            writer.kill()
        else:
            parent.send("finish")
        writer.join(10)
        assert writer.exitcode == (-9 if crash else 0)
        if not crash:
            assert archive.read_bytes() == b"complete"
        device = tmp_path.stat().st_dev
        cutoff_age = runner.WORK_RETENTION_HOURS * 3600
        assert runner.prune_stale_run_dirs(device, now=cutoff_age + 1) == ([], [])
        assert runner.prune_stale_run_dirs(device, now=cutoff_age + 2) == ([path.name], [])
        assert not path.exists()
        assert legacy.is_dir()
    finally:
        parent.close()
        if writer.is_alive():
            writer.kill()
        writer.join(10)


def test_the_notes_on_old_directories_leave_no_step_open(tmp_path: Path) -> None:
    runner = _runner(tmp_path)
    steps: list[tuple[str, str, str]] = []
    runner.emit_step = lambda *step: steps.append(step)
    runner.prune_stale_run_dirs = lambda device: (["locked-old"], ["locked-stuck: busy"])
    runner.create_run_dir("graphyard-backup-")
    assert [(name, state) for name, state, _ in steps] == [("init", "success")] * 2
    assert "Removed 1 stale" in steps[0][2]
    assert steps[1][2] == "WARNING: could not remove stale work dir(s): locked-stuck: busy"
