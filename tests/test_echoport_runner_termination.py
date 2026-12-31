"""A runner that receives SIGTERM (``_termination.py.j2``): its services run again.

A real signal reaches the test's own process while the rendered runner is at
the step in question. Before the first change the run only starts what it
stopped; after it, it rolls back like after an error; once the restored state
is confirmed, it finishes. The runners with a PostgreSQL database have the
same tests in ``test_echoport_runner_postgres_restore.py``; Delve has its own
handling (``test_echoport_runner_delve_restore.py``).
"""

from __future__ import annotations

import signal
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from ops_deploy.services._echoport_runner import render
from tests.echoport_runner_signals import ENDED, first, own_process, terminate
from tests.test_echoport_runner_fresh_install import Minecraft, Unifi, load_runner
from tests.test_echoport_runner_marina_downtime import _record
from tests.test_echoport_runner_restore_switch import Case, GoToSocial
from tests.test_echoport_runner_rollback_journal import (
    COMMITTED,
    DB,
    RESTORED,
    RestoreHost,
    _crashed_database,
    _restore,
    _restore_archive,
    _restore_runner,
    _rows,
)
from tests.test_graphyard_echoport_restore import Restore as Graphyard

CASES = [
    "echoport-backup",
    "vaultwarden-backup",
    "echoport-self-backup",
    "graphyard-backup",
    "homeassistant-backup",
]


@pytest.fixture(autouse=True)
def own_process_again() -> Iterator[None]:
    with own_process():
        yield


@pytest.fixture(params=CASES)
def case(request: pytest.FixtureRequest, tmp_path: Path) -> Case:
    case = Case(request.param, tmp_path)
    case.runner.fail_on_sigterm()
    return case


def at_first(case: Case, action: str, act: Callable[[list[str]], None]) -> None:
    """`act` right after the first ``systemctl <action>`` took effect."""
    real = case.command
    seen: list[list[str]] = []

    def command(args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
        done = real(args, check)
        if args[:2] == ["systemctl", action] and not seen:
            seen.append(args)
            act(args)
        return done

    case.command = case.runner.run_cmd = command  # type: ignore[method-assign]


def test_before_the_first_change_the_service_starts_again(case: Case) -> None:
    at_first(case, "stop", terminate)
    assert case.restore() == 1
    assert ENDED in case.result()["error"]
    assert case.started_on == [COMMITTED]
    assert case.running
    assert not case.kept()


def test_after_a_change_the_old_state_comes_back(case: Case) -> None:
    if case.name == "echoport-backup":  # no health check: it ends while the service starts
        at_first(case, "start", terminate)
    else:
        case.runner.run_health_check = first(terminate)
    assert case.restore() == 1
    assert ENDED in case.result()["error"]
    assert case.started_on == [RESTORED, COMMITTED]
    assert case.running


def test_a_confirmed_restore_is_finished(case: Case) -> None:
    report = "emit_echoport_result" if case.name == "echoport-backup" else "emit_result"
    real = getattr(case.runner, report)

    def emit(*args: Any, **kwargs: Any) -> None:
        terminate()
        real(*args, **kwargs)

    setattr(case.runner, report, emit)
    assert case.restore() == 0
    assert case.result()["success"] is True
    assert case.started_on == [RESTORED]


def test_a_second_signal_does_not_cut_the_rollback_short(case: Case) -> None:
    at_first(case, "stop", terminate)
    at_first(case, "start", terminate)
    assert case.restore() == 1
    assert case.running
    assert case.result()["success"] is False


def refuse_stop(case: Case) -> None:
    """The stop takes effect, but reports a failure."""

    def refuse(args: list[str]) -> None:
        raise subprocess.CalledProcessError(1, args, "", "stop timed out")

    if case.name == "echoport-backup":  # it reads the exit status
        real = case.runner.stop_service
        case.runner.stop_service = lambda name: real(name) and False
    else:
        at_first(case, "stop", refuse)


def test_a_failed_stop_that_took_effect_starts_the_service_again(case: Case) -> None:
    refuse_stop(case)
    assert case.restore() == 1
    assert case.started_on == [COMMITTED]
    assert case.running


@pytest.mark.parametrize("failed_stop", [False, True])
@pytest.mark.parametrize("name", ["echoport-backup", "homeassistant-backup"])
def test_a_service_that_does_not_start_again_is_named(tmp_path: Path, name: str, failed_stop: bool) -> None:
    case = Case(name, tmp_path)
    case.runner.fail_on_sigterm()
    if failed_stop:
        refuse_stop(case)
    else:
        at_first(case, "stop", terminate)
    real = case.command

    def command(args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["systemctl", "start"]:
            return subprocess.CompletedProcess(args, 1, "", "refused")
        return real(args, check)

    case.command = case.runner.run_cmd = command  # type: ignore[method-assign]
    assert case.restore() == 1
    assert "did not start again" in case.result()["error"]


# -- UniFi and Minecraft ---------------------------------------------------------------------------


def service(host: Unifi | Minecraft) -> list[str]:
    return [args[1] for args in host.commands if args[0] == "systemctl" and args[1] in ("start", "stop")]


def running(host: Unifi | Minecraft) -> None:
    """The service runs and its stop takes effect."""
    host.runner.service_is_active = lambda: service(host)[-1:] != ["stop"]
    host.runner.fail_on_sigterm()


def test_unifi_restore(tmp_path: Path) -> None:
    host = Unifi(tmp_path)
    host.count = 3
    running(host)
    host.runner.mongo_dump = terminate  # the safety snapshot
    assert host.run() == 1
    assert ENDED in host.error()
    assert service(host)[0] == "stop"
    assert service(host)[-1] == "start"
    assert host.mongo == []


def test_unifi_restore_after_a_change(tmp_path: Path) -> None:
    host = Unifi(tmp_path)
    host.count = 3
    running(host)
    host.runner.run_health_check = first(terminate)
    assert host.run() == 1
    assert [call[1] for call in host.mongo if call[0] == "restore"] == ["database", "safety_db"]
    assert service(host)[-1] == "start"


@pytest.mark.parametrize("moment", ["data", "config"])
def test_unifi_copies_its_files_completely(tmp_path: Path, moment: str) -> None:
    """A rollback returns MongoDB only, so UniFi must not start on half-copied files."""
    host = Unifi(tmp_path)
    host.count = 3
    running(host)
    done: list[str] = []

    def step(name: str) -> Callable[..., bool]:
        def copy(*args: Any, **kwargs: Any) -> bool:
            if name == moment and name not in done:
                terminate()
            done.append(name)
            return False

        return copy

    host.runner.rsync_dir, host.runner.copy_file_optional = step("data"), step("config")
    host.runner.apply_ownership = lambda path: done.append("ownership")
    assert host.run() == 1
    assert ENDED in host.error()
    assert "reconcile" in host.error()
    assert done == ["data", *["config"] * 5, "ownership"]
    assert service(host) == ["stop", "start"]


def test_unifi_backup(tmp_path: Path) -> None:
    host = Unifi(tmp_path)
    running(host)
    host.runner.rsync_dir = terminate
    before = host.runner.os.umask(0o022)
    try:
        assert host.runner.backup_flow({}) == 1
    finally:
        host.runner.os.umask(before)
    assert ENDED in host.error()
    assert service(host) == ["stop", "start"]


@pytest.mark.parametrize("changed", [False, True])
def test_minecraft_restore(tmp_path: Path, changed: bool) -> None:
    host = Minecraft(tmp_path)
    running(host)
    mod = host.server / "mods"
    setattr(host.runner, "wait_tcp_port" if changed else "create_safety_snapshot", first(terminate))
    assert host.run() == 1
    assert ENDED in host.error()
    assert service(host)[-1] == "start"
    assert [path.name for path in mod.iterdir()] == ["live.jar"]


@pytest.mark.parametrize("moment", ["save-off", "copy", "save-on"])
def test_minecraft_backup_saves_automatically_again(tmp_path: Path, moment: str) -> None:
    """Also when the signal arrives during ``save-on`` itself: its answer is awaited."""
    host = Minecraft(tmp_path)
    running(host)
    (host.server / "world").mkdir()
    Path(host.runner.SERVER_PROPERTIES).write_text("level-name=world\nenable-rcon=true\n")
    host.runner.SAVE_FLUSH_DELAY = 0
    host.runner.read_rcon_password = lambda: "fixture"
    done: list[str] = []

    def rcon_cmd(port: int, password: str, command: str, timeout_seconds: int = 30) -> str:
        if command == moment:
            terminate()
        done.append(command)
        return {
            "save-off": "Automatic saving is now disabled",
            "save-all flush": "Saved the game",
            "save-on": "Automatic saving is now enabled",
        }[command]

    host.runner.rcon_cmd = rcon_cmd
    if moment == "copy":
        host.runner.rsync_dir = terminate
    with pytest.raises(host.runner.Terminated):
        host.runner.backup_flow({})
    assert done[-1] == "save-on"
    assert not any(args[0] == host.runner.MC_PATH for args in host.commands)


# -- Graphyard: a database restore inside a container ----------------------------------------------


def test_graphyard_does_not_write_next_to_a_restore_that_may_still_run(tmp_path: Path) -> None:
    """Only the docker client ends with the run, not what it started in the container."""
    run = Graphyard(tmp_path)
    run.runner.fail_on_sigterm()

    def influx(path: Path, label: str) -> None:
        run.writes.append(("influx", label))
        terminate()

    run.runner.run_influx_restore = influx
    message = run.failure()
    assert "may still be running in the container" in message
    assert run.writes == [("influx", "restore")]
    assert not run.active
    (recovery,) = tmp_path.glob("graphyard-recovery-*")
    assert str(recovery) in message


# -- remote sites: marina and GoToSocial -----------------------------------------------------------


@pytest.mark.parametrize("moment", ["systemctl stop", "rm", "mv", "systemctl start"])
def test_marina_restore(tmp_path: Path, moment: str) -> None:
    """The site runs again on a whole database; once everything is in place, the run finishes."""
    host = RestoreHost(tmp_path / "remote")
    _crashed_database(host.local(DB))
    runner = _restore_runner(tmp_path, host)
    _record(runner)
    runner.fail_on_sigterm()
    real, end = runner.ssh, first(terminate)

    def ssh(remote_host: str, remote_user: str, cmd: str, check: bool = True) -> Any:
        done = real(remote_host, remote_user, cmd, check=check)
        if cmd.startswith(moment):
            end()
        return done

    runner.ssh = ssh
    code = _restore(runner, _restore_archive(tmp_path, runner))
    assert host.running
    (result,) = runner.results
    if moment == "systemctl start":
        assert (code, result["success"]) == (0, True)
    else:
        assert (code, result["error"]) == (1, ENDED)
    assert host.started_rows == (RESTORED if moment in ("mv", "systemctl start") else COMMITTED)


@pytest.mark.parametrize("moment", ["stop", "mv", "start"])
def test_gotosocial_restore(tmp_path: Path, moment: str) -> None:
    host = GoToSocial(tmp_path)
    host.runner.fail_on_sigterm()
    failures: list[tuple[str, str]] = []

    def fail(step: str, message: str) -> int:
        failures.append((step, message))
        return 1

    host.runner.fail = fail
    end = first(terminate)
    host.on_call = lambda argv: end() if moment in argv[:2] else None
    assert host.restore() == 1
    assert failures == [("error", ENDED)]
    assert host.systemctl()[-1] == "start"
    assert _rows(host.db) == COMMITTED


# -- the shared part -------------------------------------------------------------------------------


def test_every_runner_that_stops_a_service_handles_it() -> None:
    folder = Path(render.__file__).parent / "templates"
    without = set()
    for path in folder.glob("[!_]*.j2"):
        text = path.read_text()
        assert text.count("{% include '_termination.py.j2' %}") == text.count("fail_on_sigterm()") <= 1, path.name
        if "fail_on_sigterm()" not in text:
            without.add(path.name.removesuffix("_backup.py.j2"))
    own_rule, customers = {"delve"}, {"heis_production", "villakunterbunt_staging"}
    stop_nothing = {
        "cast_tenants",
        "django_chat_staging_db",
        "homepage_media",
        "mail_db",
        "python_podcast_media",
        "zulip",
    }
    assert without == own_rule | customers | stop_nothing | {"remote_files"}


def test_commands_do_not_inherit_a_deferred_signal(tmp_path: Path) -> None:
    """``timeout`` ends a hanging command with SIGTERM, also on the failure path."""
    runner = load_runner("minecraft-java-backup")
    runner.fail_on_sigterm()
    runner.ignore_sigterm()
    terminate()
    child = subprocess.Popen(["sleep", "30"])
    child.terminate()
    assert child.wait(timeout=10) == -signal.SIGTERM


CLOSED = """
import os, sys
{include}
read, write = os.pipe()
os.close(read)
os.dup2(write, 1)
os.dup2(write, 2)
{on}
for _ in range(2000):
    print("a step that nobody reads", flush=True)
    print("and an error", file=sys.stderr)
open(sys.argv[1], "w").close()
"""


@pytest.mark.parametrize("on", [True, False])
def test_a_closed_output_does_not_end_the_run(tmp_path: Path, on: bool) -> None:
    """FastDeploy closes it at its time limit, while the runner goes on as root."""
    include = (Path(render.__file__).parent / "templates/_termination.py.j2").read_text()
    script = tmp_path / "run.py"
    script.write_text(CLOSED.format(include=include, on="fail_on_sigterm()" if on else ""))
    code = subprocess.run([sys.executable, str(script), str(tmp_path / "end")], check=False).returncode
    assert (tmp_path / "end").exists() == on
    assert (code == 0) == on
