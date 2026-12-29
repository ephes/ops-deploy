"""Automatic saving around a world copy in the rendered Echoport runner."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.test_echoport_runner_fresh_install import load_runner
from tests.test_minecraft_java_lifecycle import host

Backup = tuple[Any, list[str], dict[str, str | int]]


@pytest.fixture
def backup(tmp_path: Path) -> Backup:
    runner = load_runner("minecraft-java-backup")
    (tmp_path / "world").mkdir()
    props = tmp_path / "server.properties"
    props.write_text("enable-rcon=true\nlevel-name=world\n")
    runner.BACKUP_LOCK_DIR = str(tmp_path)
    runner.SERVER_DIR = str(tmp_path)
    runner.SERVER_PROPERTIES = str(props)
    runner.ENV_FILE = str(tmp_path / "env")
    runner.SYSTEMD_UNIT = str(tmp_path / "minecraft.service")
    runner.ALLOWED_ROOTS = [str(tmp_path)]
    runner.SAVE_FLUSH_DELAY = 0
    runner.validate_config_paths = runner.ensure_binaries = lambda: None
    runner.create_run_dir = lambda prefix: tmp_path / "work"
    runner.read_rcon_password = lambda: "fixture"
    runner.service_is_active = lambda: True
    events: list[str] = []
    replies: dict[str, str | int] = {
        "save-off": "Automatic saving is now disabled",
        "save-all": "Saved the game",
        "save-all flush": "Saving the game...Saved the game",
        "save-on": "Automatic saving is now enabled",
    }

    def run_cmd(args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
        if args[0] == "timeout":
            command = args[-1]
            events.append(command)
            answer = replies[command]
            rc = answer if isinstance(answer, int) else 0
            if check and rc:
                raise subprocess.CalledProcessError(rc, args)
            output = answer if isinstance(answer, str) else ""
            if "-c" not in args and output:
                output += "\x1b[0m"  # mcrcon resets terminal colors after each reply
            return subprocess.CompletedProcess(args, rc, output, "")
        assert args[0] == runner.MC_PATH
        events.append(args[1])
        return subprocess.CompletedProcess(args, 0, "", "")

    runner.run_cmd = run_cmd
    runner.rsync_dir = lambda src, dst, live: events.append(src.name)

    def archive(payload: Path, dest: Path) -> None:
        events.append("archive")
        dest.write_bytes(b"archive")

    runner.create_tarball = archive
    runner.emit_result = lambda success, **kwargs: events.append(f"result {success}")
    runner.finish_stdout = lambda status, message: events.append(f"finish {status}")
    return runner, events, replies


def test_echoport_and_manual_backups_share_the_server_lock(backup: Backup, tmp_path: Path) -> None:
    runner, events, _ = backup
    manual = host(tmp_path)
    with runner.maintenance_lock(), pytest.raises(manual.Failure, match="Another Minecraft backup"):
        manual.backup({"server_dir": str(tmp_path)})
    (lock_file,) = tmp_path.glob("minecraft-backup-*.lock")
    assert lock_file.stat().st_mode & 0o077 == 0
    lock_file.unlink()  # also check the mode when the manual helper creates it

    state_probe = runner.service_is_active
    runner.service_is_active = lambda: pytest.fail("state probed before acquiring lock")

    def try_echoport(cfg: dict[str, Any]) -> None:
        with pytest.raises(RuntimeError, match="Another Minecraft backup"):
            runner.backup_flow({})
        assert events == []  # no RCON, world copy, or publication
        assert lock_file.stat().st_mode & 0o077 == 0

    manual.backup_locked = try_echoport
    manual.backup({"server_dir": str(tmp_path)})
    runner.service_is_active = state_probe
    assert runner.backup_flow({}) == 0


@pytest.mark.parametrize("active", [True, False])
def test_world_copy_precedes_resume_and_publication(backup: Backup, active: bool) -> None:
    runner, events, _ = backup
    runner.service_is_active = lambda: active

    assert runner.backup_flow({}) == 0
    copies = ["world", *runner.OPTIONAL_DIRS]
    assert events == [
        *(["save-off", "save-all flush", *copies, "save-on"] if active else copies),
        "archive",
        "cp",
        "stat",
        "result True",
        "finish success",
    ]


@pytest.mark.parametrize(
    ("command", "reply", "error"),
    [
        ("save-off", 124, "save-off failed"),
        ("save-off", "", "save-off did not confirm"),
        ("save-all flush", "Unable to save the game", "flush did not confirm"),
        # A late "Saved the game" from an earlier save-all before this flush's failure.
        (
            "save-all flush",
            "Saved the gameUnable to save the game (is there enough disk space?)",
            "flush did not confirm",
        ),
        ("save-on", 124, "Auto-save unconfirmed"),
        ("save-on", "", "Auto-save unconfirmed"),
    ],
)
def test_rcon_failure_recovers_without_publishing(backup: Backup, command: str, reply: str | int, error: str) -> None:
    runner, events, replies = backup
    replies[command] = reply
    with pytest.raises(RuntimeError, match=error):
        runner.backup_flow({})
    expected = ["save-off"]
    if command != "save-off":
        expected.append("save-all flush")
    if command == "save-on":
        expected.extend(["world", *runner.OPTIONAL_DIRS])
    assert events == [*expected, "save-on"]


def test_failed_world_copy_still_resumes(backup: Backup) -> None:
    runner, events, _ = backup

    def fail_copy(src: Path, dst: Path, live: list[str]) -> None:
        events.append(src.name)
        raise OSError("copy failed")

    runner.rsync_dir = fail_copy
    with pytest.raises(OSError, match="copy failed"):
        runner.backup_flow({})
    assert events == ["save-off", "save-all flush", "world", "save-on"]


def test_late_reply_before_the_resume_confirmation_counts(backup: Backup) -> None:
    runner, events, replies = backup
    replies["save-on"] = "Saved the gameAutomatic saving is now enabled"
    assert runner.backup_flow({}) == 0
    assert "result True" in events


def test_resume_failure_keeps_the_copy_failure_in_its_message(backup: Backup) -> None:
    runner, _events, replies = backup
    replies["save-on"] = 124

    def fail_copy(src: Path, dst: Path, live: list[str]) -> None:
        raise OSError("copy failed")

    runner.rsync_dir = fail_copy
    with pytest.raises(RuntimeError, match=r"Auto-save unconfirmed.*already failed: copy failed"):
        runner.backup_flow({})


def test_resume_failure_names_an_interruption_without_a_message(backup: Backup) -> None:
    runner, _events, replies = backup
    replies["save-on"] = 124

    def interrupt(src: Path, dst: Path, live: list[str]) -> None:
        raise KeyboardInterrupt

    runner.rsync_dir = interrupt
    with pytest.raises(RuntimeError, match="already failed: KeyboardInterrupt"):
        runner.backup_flow({})
