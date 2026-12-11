"""Exercise competing rendered runners against the same status file and real flock."""

import fcntl
import json
import multiprocessing
import runpy
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any

import pytest

WEEKLY = Path(__file__).parent / "golden/os_apt_maintenance/weekly/os_apt_maintenance.py"


def runner(directory: Path) -> dict[str, Any]:
    script: dict[str, Any] = runpy.run_path(str(WEEKLY))["main"].__globals__
    script.update(
        STATE_FILE=directory / "state.json",
        LOCK_FILE=directory / "maintenance.lock",
        STEPS=[{"id": "update_cache", "enabled": True, "argv": ["fixture-apt"]}],
        reboot_required_details=lambda: {"required": False},
    )
    return script


def owner(directory: Path, pipe: Connection, pause_at: str, exit_code: int) -> None:
    script = runner(directory)
    write = script["atomic_write_json"]

    def write_state(path: Path, state: dict[str, Any]) -> None:
        if state["last_status"] == pause_at:
            pipe.send("writing")
            assert pipe.poll(15)
            assert pipe.recv() == "finish"
            script["atomic_write_json"] = write
        write(path, state)

    script["atomic_write_json"] = write_state
    script["run_command"] = lambda argv: {"status": "failed" if exit_code else "success", "exit_code": exit_code}
    result = script["run_maintenance"]()
    pipe.send((result, script["STATE_FILE"].read_bytes()))


@pytest.mark.parametrize("exit_code", [0, 42])
@pytest.mark.parametrize("action", ["maintenance", "init", "refresh", "next"])
def test_concurrent_state_writers(
    action: str, exit_code: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    script = runner(tmp_path)
    state = script["STATE_FILE"]
    if action != "init":
        state.write_text(json.dumps({"last_success_at": "previous success", "last_success_epoch": 123}))
    pause = "running" if action == "init" else ("failed" if exit_code else "success")
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    process = ctx.Process(target=owner, args=(tmp_path, child, pause, exit_code))
    process.start()
    child.close()
    try:
        assert parent.poll(15)
        assert parent.recv() == "writing"
        flock = fcntl.flock
        snapshot = b""

        def finish_owner() -> None:
            nonlocal snapshot
            parent.send("finish")
            assert parent.poll(15)
            result, snapshot = parent.recv()
            assert result == exit_code

        def contend(fd: int, flags: int) -> None:
            assert bool(flags & fcntl.LOCK_NB) == (action != "init")
            if action in ("next", "init"):
                # Owner finishes between contender's start and its lock acquisition.
                finish_owner()
                flock(fd, flags)
            else:
                try:
                    flock(fd, flags)
                except BlockingIOError:
                    # Owner publishes its result before the contender handles the miss.
                    assert script["LOCK_FILE"].read_text() == str(process.pid)
                    finish_owner()
                    raise

        monkeypatch.setattr(fcntl, "flock", contend)
        if action == "next":
            # A subsequent failure must carry forward the owner's most recent success.
            script["run_command"] = lambda argv: {"status": "failed", "exit_code": 7}
            assert script["run_maintenance"]() == 7
            latest = json.loads(state.read_bytes())
            assert latest["last_status"] == "failed"
            assert latest["last_success_at"] == json.loads(snapshot)["last_success_at"]
            assert latest["last_success_epoch"] == json.loads(snapshot)["last_success_epoch"]
        else:
            script["run_command"] = lambda *args, **kwargs: pytest.fail("contender started apt")
            entry, expected = {
                "init": ("init_state", 0),
                "maintenance": ("run_maintenance", 75),
                "refresh": ("run_refresh", 0),
            }[action]
            assert script[entry]() == expected
            if action != "init":
                assert "skipping" in capsys.readouterr().err
            assert state.read_bytes() == snapshot
        completed = json.loads(snapshot)
        assert completed["last_status"] == ("failed" if exit_code else "success")
        assert completed["last_run_finished_at"]
        assert bool(completed["last_error"]) == bool(exit_code)
        assert completed["steps"]["update_cache"]["exit_code"] == exit_code
    finally:
        parent.close()
        process.join(timeout=20)
        assert not process.is_alive()
