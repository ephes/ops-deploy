"""Uploaded files into the backup and back, with the rendered runner, real files and real rsync.

The other host and the bucket are directories below ``tmp_path``; only ssh and mc are
stand-ins. All files are made up.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.test_echoport_runner_fresh_install import load_runner

ROOT = Path(__file__).resolve().parents[1]
FIRST, SECOND = "2026-12-29T05-40-00", "2026-12-30T05-40-00"
HOST = "root@staging.example.invalid:"


class World:
    """The host with the uploads, the runner's host and the bucket."""

    def __init__(self, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.base, self.host, self.bucket = base, base / "host", base / "bucket"
        self.media, self.private = self.host / "home/club/site/media", self.host / "home/club/site/private"
        for path in (self.media / "images", self.private, self.bucket):
            path.mkdir(parents=True)
        (self.media / "images/sommerfest ü.jpg").write_bytes(bytes(range(256)) * 50)
        (self.media / "images/copy.jpg").write_bytes(bytes(range(256)) * 50)
        (self.media / "empty.txt").touch()
        (self.private / "list.pdf").write_bytes(b"%PDF made up")
        os.utime(self.private / "list.pdf", ns=(1_700_000_000_123_456_789,) * 2)

        self.runner = load_runner("remote-files-backup")
        self.runner.run_cmd = self.run_cmd
        self.events: list[dict[str, Any]] = []
        self.runner._emit = self.events.append
        self.runner.WORK_DIR = str(base / "work")
        (base / "work").mkdir(mode=0o700)
        self.runner.work_mount_device = lambda: base.stat().st_dev
        self.runner.prepare_work_dir = self.runner.work_mount_device
        self.runner.WORK_MOUNT = str(base)
        self.uploaded: list[str] = []
        self.finish: dict[str, Any] = {}
        self.monkeypatch = monkeypatch

    def local(self, word: str) -> str:
        return word.replace(HOST, str(self.host)).replace("rustfs-backup-club-media", str(self.bucket))

    def run_cmd(self, args: list[str]) -> str:
        if args[0] == "rsync":
            shell = args.index("-e")
            command = [*args[:shell], *args[shell + 2 : -2], *map(self.local, args[-2:])]
            return subprocess.run(command, check=True, capture_output=True, text=True).stdout
        assert args[0] == self.runner.MC_PATH
        words = [self.local(word) for word in args[1:] if not word.startswith("--")]
        if words[0] == "ls":
            files = [path for path in Path(words[1]).rglob("*") if path.is_file()]
            return "\n".join(
                json.dumps({"status": "success", "key": str(path.relative_to(words[1])), "size": path.stat().st_size})
                for path in files
            )
        assert words[0] == "cp"
        *sources, target = words[1:]
        for source in sources:
            if source.endswith("/"):
                self.uploaded += [path.name for path in Path(source).iterdir()]
                shutil.copytree(source, target, dirs_exist_ok=True)
            else:
                place = Path(target, Path(source).name) if target.endswith("/") else Path(target)
                place.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, place)
        return ""

    def run(self, **env: str) -> dict[str, Any]:
        """One FastDeploy job; what Echoport reads as its result."""
        config = self.base / "job.json"
        config.write_text(json.dumps({"context": {"env": env}}))
        self.events.clear()
        self.uploaded.clear()
        self.monkeypatch.setattr(sys, "argv", ["backup.py", "--config", str(config)])
        before = os.umask(0o022)
        try:
            code = self.runner.main()
        finally:
            os.umask(before)
        (line,) = [event["message"] for event in self.events if event.get("name") == "result"]
        result: dict[str, Any] = json.loads(line.removeprefix("ECHOPORT_RESULT:"))
        (self.finish,) = [event for event in self.events if event.get("event") == "finish"]
        assert code == (0 if self.finish["status"] == "success" else 1)
        assert result["success"] or code == 1
        return result

    def back_up(self, timestamp: str = FIRST) -> dict[str, Any]:
        return self.run(
            ECHOPORT_ACTION="backup",
            ECHOPORT_BUCKET="backups",
            ECHOPORT_TIMESTAMP=timestamp,
            ECHOPORT_KEY_PREFIX=f"club-media/{timestamp}",
        )

    def restore(self, backup: dict[str, Any], restore_id: str = "7") -> dict[str, Any]:
        return self.run(
            ECHOPORT_ACTION="restore",
            ECHOPORT_BUCKET=backup["bucket"],
            ECHOPORT_KEY=backup["key"],
            ECHOPORT_CHECKSUM=backup["checksum_sha256"],
            ECHOPORT_RESTORE_ID=restore_id,
        )

    def restored(self, restore_id: str = "7") -> Path:
        return self.base / "work" / f"restored-{restore_id}"


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    if shutil.which("rsync") is None:
        pytest.skip("rsync")
    return World(tmp_path, monkeypatch)


def content(folder: Path) -> dict[str, bytes]:
    return {str(path.relative_to(folder)): path.read_bytes() for path in folder.rglob("*") if path.is_file()}


def test_all_files_come_back_into_a_new_directory(world: World) -> None:
    before = content(world.media), content(world.private)
    backup = world.back_up()
    assert backup["success"]
    assert backup["key"] == f"club-media/{FIRST}"
    assert backup["file_count"] == 3  # equal files are stored once
    manifest = (world.bucket / "backups/club-media" / FIRST / "manifest.json").read_bytes()
    assert backup["checksum_sha256"] == world.runner.hashlib.sha256(manifest).hexdigest()
    assert json.loads(manifest)["bytes"] == backup["size_bytes"]

    shutil.rmtree(world.media)  # everything on the host is lost
    assert world.restore(backup)["file_count"] == 4

    copy = world.restored()
    assert (content(copy / "media"), content(copy / "private")) == before
    assert (copy / "private/list.pdf").stat().st_mtime_ns // 1000 == 1_700_000_000_123_456
    assert {stat.S_IMODE(path.stat().st_mode) for path in copy.rglob("*") if path.is_file()} == {0o644}
    assert {stat.S_IMODE(path.stat().st_mode) for path in copy.rglob("*") if path.is_dir()} == {0o755}
    assert not world.media.exists()  # the host itself is never written
    assert [path.name for path in (world.base / "work").iterdir()] == [copy.name]


def test_files_are_stored_once_and_old_backups_stay_whole(world: World) -> None:
    before = content(world.media)
    first = world.back_up()
    (world.media / "images/sommerfest ü.jpg").write_bytes(b"another picture with the same name")
    (world.media / "images/copy.jpg").unlink()
    second = world.back_up(SECOND)
    assert len(world.uploaded) == 1
    assert second["file_count"] == 4  # everything below objects_prefix, as Echoport's manifest check counts

    assert world.restore(first, "1")["success"]
    assert content(world.restored("1") / "media") == before
    assert world.restore(second, "2")["success"]
    assert content(world.restored("2") / "media") == content(world.media)


def test_nothing_new_uploads_no_file(world: World) -> None:
    world.back_up()
    assert world.back_up(SECOND)["success"]
    assert world.uploaded == []


def test_an_empty_directory_is_no_backup(world: World) -> None:
    (world.private / "list.pdf").unlink()
    result = world.back_up()
    assert "private has no files" in result["error"]
    assert not (world.bucket / "backups/club-media" / FIRST).exists()


@pytest.mark.parametrize("target", ["empty.txt", "/etc/hosts", "../private/list.pdf", None])
def test_a_link_is_named_and_not_left_out_silently(world: World, target: str | None) -> None:
    # rsync --safe-links does not copy the ones that lead outside; None: a named pipe.
    entry = world.media / "images/entry.jpg"
    entry.symlink_to(target) if target else os.mkfifo(entry)
    assert "media holds a link or another entry" in world.back_up()["error"]


@pytest.mark.parametrize("damage", ["object", "list", "manifest"])
def test_a_damaged_backup_is_not_restored(world: World, damage: str) -> None:
    backup = world.back_up()
    top = world.bucket / "backups/club-media"
    path = {
        "object": next(p for p in (top / "current/objects").iterdir() if p.stat().st_size),
        "list": top / FIRST / "files.json",
        "manifest": top / FIRST / "manifest.json",
    }[damage]
    path.write_bytes(b"x" * path.stat().st_size)
    assert not world.restore(backup)["success"]
    assert list((world.base / "work").iterdir()) == []


def stored(world: World, content: bytes) -> Path:
    return world.bucket / "backups/club-media/current/objects" / hashlib.sha256(content).hexdigest()


def next_runs(count: int = 7) -> list[str]:
    """The daily runs after FIRST."""
    first = datetime.strptime(FIRST, "%Y-%m-%dT%H-%M-%S")
    return [(first + timedelta(days=day)).strftime("%Y-%m-%dT%H-%M-%S") for day in range(1, count + 1)]


@pytest.mark.parametrize("damage", ["content", "unreadable"])
def test_a_damaged_stored_file_is_replaced_within_a_week(world: World, damage: str) -> None:
    backup = world.back_up()
    pdf = (world.private / "list.pdf").read_bytes()
    path = stored(world, pdf)
    path.write_bytes(b"x" * len(pdf))
    copy = world.run_cmd

    def unreadable(args: list[str]) -> str:
        """mc breaks off at an object the store cannot read, as after a bad sector."""
        if args[1] == "cp" and any(word.endswith(path.name) for word in args) and path.read_bytes() != pdf:
            raise RuntimeError("mc failed (1)")
        return copy(args)

    if damage == "unreadable":
        world.runner.run_cmd = unreadable
    finished = []
    for timestamp in next_runs():
        assert world.back_up(timestamp)["success"]
        assert world.uploaded in ([], [path.name])
        finished.append(world.finish["message"])
    assert [message for message in finished if "WARNING" in message] == [
        "Backup of 4 files, 0 new; WARNING: 1 damaged stored files replaced"
    ]
    assert path.read_bytes() == pdf
    assert world.restore(backup)["success"]


def test_a_damaged_file_that_the_host_no_longer_has_fails_one_run_a_week(world: World) -> None:
    pdf = (world.private / "list.pdf").read_bytes()
    world.back_up()
    (world.private / "list.pdf").write_bytes(b"%PDF newer")
    stored(world, pdf).write_bytes(b"x" * len(pdf))
    failures = []
    for timestamp in next_runs():
        assert world.back_up(timestamp)["success"]  # the result names the stored backup, also of a failed run
        if world.finish["status"] == "failure":
            failures.append(timestamp)
            (error,) = [event["message"] for event in world.events if event.get("state") == "failure"]
            assert error == world.finish["message"]
            assert error.endswith(f"1 damaged stored files are no longer on the host. Backups: {FIRST}")
        assert (world.bucket / "backups/club-media" / timestamp / "manifest.json").exists()
    assert len(failures) == 1

    # Once no backup names it any more, nothing is lost.
    shutil.rmtree(world.bucket / "backups/club-media" / FIRST)
    world.back_up(failures[0])
    assert world.finish["status"] == "success"


@pytest.mark.parametrize("damage", ["content", "unreadable"])
def test_a_damaged_list_of_an_old_backup_does_not_stop_the_run(world: World, damage: str) -> None:
    pdf = (world.private / "list.pdf").read_bytes()
    world.back_up()
    (world.private / "list.pdf").write_bytes(b"%PDF newer")
    stored(world, pdf).write_bytes(b"x" * len(pdf))
    names = world.bucket / "backups/club-media" / FIRST / "files.json"
    names.write_bytes(b"\xff" * names.stat().st_size)
    copy = world.run_cmd

    def unreadable(args: list[str]) -> str:
        if any(word.endswith(f"{FIRST}/files.json") for word in args):
            raise RuntimeError("mc failed (1)")
        return copy(args)

    if damage == "unreadable":
        world.runner.run_cmd = unreadable
    failures = []
    for timestamp in next_runs():
        assert world.back_up(timestamp)["success"]
        assert (world.bucket / "backups/club-media" / timestamp / "manifest.json").exists()
        if world.finish["status"] == "failure":
            failures.append(world.finish["message"])
    (failure,) = failures
    assert failure.endswith(f"Backups: {FIRST} (its list cannot be read)")


def test_a_run_reads_a_part_of_the_stored_files(world: World) -> None:
    names = [hashlib.sha256(str(number).encode()).hexdigest() for number in range(700)]
    turns = [world.runner.due_for_check(names, turn, 7) for turn in range(7)]
    assert sorted(name for turn in turns for name in turn) == sorted(names)
    assert max(map(len, turns)) < 140


def test_an_upload_that_got_lost_is_no_backup(world: World) -> None:
    copy = world.run_cmd

    def lossy(args: list[str]) -> str:
        output = copy(args)
        if "--recursive" in args and "cp" in args:
            next((world.bucket / "backups/club-media/current/objects").iterdir()).unlink()
        return output

    world.runner.run_cmd = lossy
    assert "did not arrive" in world.back_up()["error"]
    assert not (world.bucket / "backups/club-media" / FIRST / "manifest.json").exists()


@pytest.mark.parametrize("path", ["media/../../x", "/etc/x", "media//x", "x", ""])
def test_a_list_cannot_name_files_elsewhere(world: World, tmp_path: Path, path: str) -> None:
    (tmp_path / "files.json").write_text(json.dumps([{"path": path, "size": 0, "mtime_ns": 0, "sha256": "0" * 64}]))
    with pytest.raises(ValueError, match="list of files"):
        world.runner.read_files(tmp_path / "files.json")


def test_an_existing_copy_is_not_overwritten(world: World) -> None:
    backup = world.back_up()
    world.restored().mkdir()
    assert "exists already" in world.restore(backup)["error"]
    assert list(world.restored().iterdir()) == []


@pytest.mark.parametrize(
    "env",
    [
        {"ECHOPORT_ACTION": "restore", "ECHOPORT_KEY": f"other/{FIRST}", "ECHOPORT_RESTORE_ID": "7"},
        {"ECHOPORT_ACTION": "restore", "ECHOPORT_KEY": "club-media/current", "ECHOPORT_RESTORE_ID": "7"},
        {"ECHOPORT_ACTION": "restore", "ECHOPORT_KEY": f"club-media/{FIRST}", "ECHOPORT_RESTORE_ID": "../7"},
        {"ECHOPORT_ACTION": "backup", "ECHOPORT_KEY_PREFIX": "other/x"},
        {"ECHOPORT_ACTION": "backup", "ECHOPORT_BUCKET": "other"},
    ],
)
def test_jobs_for_other_places_are_refused(world: World, env: dict[str, str]) -> None:
    assert "Unexpected" in world.run(**env)["error"]
    assert list(world.bucket.iterdir()) == []


def test_the_guard_on_the_host_accepts_the_copy(world: World, tmp_path: Path) -> None:
    # What rsync really sends to the host for this copy; the guard's list holds exactly that.
    shell = tmp_path / "ssh"
    shell.write_text(f'#!/bin/sh\necho "$@" > {tmp_path}/sent\nexit 1\n')
    shell.chmod(0o755)
    world.runner.SSH = [str(shell)]
    world.runner.run_cmd = lambda args: subprocess.run(args, capture_output=True, text=True).stdout
    with pytest.raises(RuntimeError, match="no files"):
        world.runner.copy_directories(tmp_path / "copy")
    sent = (tmp_path / "sent").read_text().split()
    server = sent[sent.index("rsync") + 1 :]
    guard = (ROOT / "src/ops_deploy/base/files/echoport_remote_command_guard.py.txt").read_text()
    assert json.dumps(server[:-2])[1:-1] in guard
    assert server[-2:] == [".", "/home/club/site/media/"]
