"""Exercise competing rendered runners against the same status file and real flock."""

import fcntl
import json
import multiprocessing
import runpy
import sys
import time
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


@pytest.mark.parametrize(("result", "status"), [("signal", "TERM"), ("timeout", "KILL"), ("success", "TERM")])
def test_stop_hook_finalizes_interrupted_owner(
    result: str, status: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = runner(tmp_path)
    state_file = script["STATE_FILE"]
    previous = {"last_success_epoch": int(time.time()), "last_success_at": script["iso_now"]()}
    state_file.write_text(json.dumps(previous))
    monkeypatch.setenv("INVOCATION_ID", "weekly-owner")
    script["STEPS"].append({"id": "dist_upgrade", "enabled": True, "argv": ["interrupted"]})

    def run_step(argv: list[str]) -> dict[str, Any]:
        if argv == ["interrupted"]:
            raise KeyboardInterrupt
        return {"status": "success", "exit_code": 0}

    script["run_command"] = run_step
    with pytest.raises(KeyboardInterrupt):
        script["run_maintenance"]()
    before = json.loads(state_file.read_bytes())
    assert before["last_status"] == "running"
    assert before["steps"]["update_cache"]["status"] == "success"
    monkeypatch.setattr(sys, "argv", ["runner", "--finalize-unit"])
    monkeypatch.setenv("SERVICE_RESULT", result)
    monkeypatch.setenv("EXIT_STATUS", status)
    # A refresh can acquire the lock between runner exit and ExecStopPost.
    # Release it on the hook's first retry, without relying on wall-clock timing.
    with script["LOCK_FILE"].open("a") as refresh_lock:
        fcntl.flock(refresh_lock, fcntl.LOCK_EX)

        def finish_refresh(delay: float) -> None:
            assert state_file.read_bytes() == snapshot
            fcntl.flock(refresh_lock, fcntl.LOCK_UN)

        snapshot = state_file.read_bytes()
        monkeypatch.setattr(time, "sleep", finish_refresh)
        assert script["main"]() == 0
    after = json.loads(state_file.read_bytes())
    assert after["last_status"] == "failed"
    assert after["summary"]["last_run_ok"] is False
    assert result in after["last_error"]
    assert status in after["last_error"]
    assert after["last_run_finished_at"] == after["generated_at"]
    assert after["last_run_finished_epoch"] >= previous["last_success_epoch"]
    assert after["steps"] == before["steps"]
    assert all(after[k] == v for k, v in previous.items())


def test_stop_hook_stops_waiting_for_a_long_refresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = runner(tmp_path)
    state = {"last_status": "running", "invocation_id": "owner", "summary": {"last_run_ok": False}}
    script["STATE_FILE"].write_text(json.dumps(state))
    monkeypatch.setenv("INVOCATION_ID", "owner")
    waited = 0.0

    def sleep(delay: float) -> None:
        nonlocal waited
        waited += delay
        assert waited <= 60

    monkeypatch.setattr(time, "monotonic", lambda: waited)
    monkeypatch.setattr(time, "sleep", sleep)
    with script["maintenance_lock"]():
        assert script["finalize_unit"]() == 0
    assert waited == 60
    assert json.loads(script["STATE_FILE"].read_bytes())["last_status"] == "failed"


@pytest.mark.parametrize(
    ("state", "invocation"),
    [
        ({"last_status": "failed", "invocation_id": "owner", "last_error": "apt error"}, "owner"),
        ({"last_status": "success", "invocation_id": "owner"}, "owner"),
        ({"last_status": "running", "invocation_id": "successor"}, "owner"),
        ({"last_status": "running"}, "owner"),
        ({"last_status": "running"}, ""),
    ],
)
def test_stop_hook_ignores_other_state(
    state: dict[str, str], invocation: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = runner(tmp_path)
    snapshot = json.dumps(state).encode()
    script["STATE_FILE"].write_bytes(snapshot)
    monkeypatch.setenv("INVOCATION_ID", invocation)
    with script["maintenance_lock"]():
        assert script["finalize_unit"]() == 0
    assert script["STATE_FILE"].read_bytes() == snapshot


def test_stop_hook_rechecks_owner_after_taking_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = runner(tmp_path)
    state = script["STATE_FILE"]
    monkeypatch.setenv("INVOCATION_ID", "owner")
    state.write_text(json.dumps({"last_status": "running", "invocation_id": "owner"}))
    successor = b'{"last_status":"running","invocation_id":"successor"}'
    flock = fcntl.flock

    def successor_wins(fd: int, flags: int) -> None:
        state.write_bytes(successor)
        flock(fd, flags)

    monkeypatch.setattr(fcntl, "flock", successor_wins)
    assert script["finalize_unit"]() == 0
    assert state.read_bytes() == successor


@pytest.mark.parametrize("interrupted", [False, True])
def test_auto_reboot_keeps_completed_apt_result(
    interrupted: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = runner(tmp_path)
    script.update(AUTO_REBOOT=True, reboot_required_details=lambda: {"required": True})
    monkeypatch.setenv("INVOCATION_ID", "reboot-owner")

    def run_step(argv: list[str]) -> dict[str, Any]:
        if argv == [script["SYSTEMCTL"], "reboot"]:
            if interrupted:
                raise KeyboardInterrupt
            return {"status": "failed", "error": "reboot refused", "exit_code": 13}
        return {"status": "success", "exit_code": 0}

    script["run_command"] = run_step
    if interrupted:
        with pytest.raises(KeyboardInterrupt):
            script["run_maintenance"]()
    else:
        assert script["run_maintenance"]() == 13
    assert script["finalize_unit"]() == 0
    state = json.loads(script["STATE_FILE"].read_bytes())
    assert state["last_success_at"] == state["last_run_finished_at"]
    assert state["last_success_epoch"] > 0
    assert state["steps"]["update_cache"]["status"] == "success"
    assert state["auto_reboot_attempted"] is True
    assert state["summary"]["last_run_ok"] is interrupted
    if interrupted:
        assert state["last_status"] == "success"
        assert state["auto_reboot_result"] is None
    else:
        assert state["last_status"] == "failed"
        assert state["last_error"] == "reboot refused"
        assert state["auto_reboot_result"]["exit_code"] == 13
