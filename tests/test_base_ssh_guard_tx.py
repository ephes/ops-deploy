"""``files/ssh_guard_tx.py`` (the timed revert's host program) against stub ``systemctl``/``systemd-run``/apt.

The program runs as a subprocess on files in a temporary directory, with stub
binaries first on ``PATH`` that keep unit, timer and package state in a
``world`` directory and log every call. A timer is recorded, not started: a
test fires it by running the recorded command, which is how the revert's
ordering against apply, confirm and later transactions is exercised.
``tests/test_base_ssh_guard_docker.py`` runs the same program under real systemd.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from tests import stubs
from tests.processes import limit_for, wait_ended, wait_until

PROGRAM = Path(__file__).parents[1] / "src" / "ops_deploy" / "base" / "files" / "ssh_guard_tx.py"
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX only")

SYSTEMCTL = r"""#!/bin/sh
echo "systemctl $*" >> "$WORLD/log"
quiet=; cmd=$1; unit=$2
if [ "$1" = "is-active" ] && [ "$2" = "--quiet" ]; then quiet=1; unit=$3; fi
case "$cmd" in show) unit=$5;; esac
unit=${unit%.service}
case "$unit" in
  *.timer) name=${unit%.timer}
    case "$cmd" in
      is-active) [ -f "$WORLD/timers/$name" ] && { [ -n "$quiet" ] || echo active; exit 0; }
                 [ -n "$quiet" ] || echo inactive; exit 3;;
      stop) rm -f "$WORLD/timers/$name"; exit 0;;
    esac; exit 0;;
esac
u="$WORLD/units/$unit"
case "$cmd" in
  is-active) if [ -f "$u.active" ]; then [ -n "$quiet" ] || echo active; exit 0; fi
             if [ -f "$WORLD/running/$unit" ]; then [ -n "$quiet" ] || echo active; exit 0; fi
             [ -n "$quiet" ] || echo inactive; exit 3;;
  is-enabled) if [ -f "$u.enabled" ]; then echo enabled; exit 0; fi
              if [ -f "$u.loaded" ]; then echo disabled; else echo not-found; fi; exit 1;;
  show) if [ "$3" = ActiveState ] && [ -f "$WORLD/fail-show" ]; then exit 1
        elif [ "$3" = ActiveState ]; then
          if [ -f "$WORLD/running/$unit" ]; then echo active; else echo inactive; fi
        elif [ -f "$u.loaded" ]; then echo loaded; else echo not-found; fi;;
  enable) touch "$u.enabled";; disable) rm -f "$u.enabled";;
  start|restart) [ -f "$WORLD/fail-$cmd-$unit" ] && exit 1; touch "$u.active";;
  stop) rm -f "$u.active";;
  reload) [ -f "$WORLD/fail-reload-$unit" ] && exit 1; :;;
esac
exit 0
"""

SYSTEMD_RUN = r"""#!/bin/sh
echo "systemd-run $*" >> "$WORLD/log"
unit=; timer=
while [ $# -gt 0 ]; do
  case "$1" in
    --unit=*) unit=${1#--unit=};;
    --on-active=*) timer=1;;
    --*) ;;
    *) break;;
  esac
  shift
done
[ -f "$WORLD/fail-systemd-run" ] && exit 1
if [ -n "$timer" ]; then
  [ -f "$WORLD/fail-timer" ] && exit 1
  shift  # /usr/bin/python3 -> the test's interpreter
  printf '%s\n' "$TEST_PYTHON" "$@" > "$WORLD/timers/$unit"
  exit 0
fi
shift
# The unit's cgroup as systemd would make it (unified hierarchy; hybrid with fail-v1).
root=$(dirname "$WORLD")
mkdir -p "$root/proc/self" "$root/cgroup/test/$unit.service"
touch "$root/cgroup/cgroup.controllers" "$root/cgroup/test/$unit.service/cgroup.procs"
if [ -f "$WORLD/fail-v1" ]; then
  printf '1:name=systemd:/test/%s.service\n0::/test/%s.service\n' "$unit" "$unit" > "$root/proc/self/cgroup"
else
  printf '0::/test/%s.service\n' "$unit" > "$root/proc/self/cgroup"
fi
touch "$WORLD/running/$unit"
"$TEST_PYTHON" "$@" > "$WORLD/apply.out" 2> "$WORLD/apply.err"
echo $? > "$WORLD/apply.exit"
rm -f "$WORLD/running/$unit"
exit 0
"""

DPKG_QUERY = r"""#!/bin/sh
for last; do :; done
[ -f "$WORLD/pkgs/$last" ] && { printf 'install ok installed'; exit 0; }
exit 1
"""

APT_GET = r"""#!/bin/sh
echo "apt-get $*" >> "$WORLD/log"
for last; do :; done
[ -f "$WORLD/fail-apt" ] && exit 100
touch "$WORLD/pkgs/$last"
mkdir -p "$WORLD/units" && touch "$WORLD/units/$last.loaded" "$WORLD/units/$last.enabled" "$WORLD/units/$last.active"
"""


class World:
    """A temporary host: managed files under ``etc``, stub binaries, the program's state dir."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.root = tmp / "world"
        self.etc = tmp / "etc"
        self.state_dir = tmp / "state"
        self.program = PROGRAM
        for sub in ("timers", "units", "pkgs", "running"):
            (self.root / sub).mkdir(parents=True)
        self.bin = tmp / "bin"
        self.bin.mkdir()
        for name, text in (
            ("systemctl", SYSTEMCTL),
            ("systemd-run", SYSTEMD_RUN),
            ("dpkg-query", DPKG_QUERY),
            ("apt-get", APT_GET),
        ):
            stubs.install(self.bin / name, text)
        (self.etc / "ssh").mkdir(parents=True)
        (self.etc / "f2b").mkdir(parents=True)
        self.dropin = str(self.etc / "ssh" / "99-guard.conf")
        self.jail = str(self.etc / "f2b" / "jail.local")
        self.uid, self.gid = os.getuid(), os.getgid()
        self.env = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "WORLD": str(self.root),
            "TEST_PYTHON": sys.executable,
        }

    def unit(self, name: str, *, loaded: bool = True, enabled: bool = True, active: bool = True) -> None:
        for flag, on in (("loaded", loaded), ("enabled", enabled), ("active", active)):
            path = self.root / "units" / f"{name}.{flag}"
            if on:
                path.touch()
            else:
                path.unlink(missing_ok=True)

    def unit_flags(self, name: str) -> tuple[bool, bool]:
        units = self.root / "units"
        return ((units / f"{name}.enabled").exists(), (units / f"{name}.active").exists())

    def bundle(self, steps: list[dict[str, Any]], *, generation: int = 0, after: int = 900) -> dict[str, Any]:
        owner = {"uid": self.uid, "gid": self.gid}
        return {
            "schema": 1,
            "revert_after": after,
            "expect_generation": generation,
            "files": [
                {"path": self.dropin, **owner, "mode": 0o644},
                {"path": self.jail, **owner, "mode": 0o644},
            ],
            "dirs": [{"path": str(self.etc / "ssh" / "conf.d"), **owner, "mode": 0o755}],
            "services": [
                {"role": "fail2ban", "unit": "fail2ban", "files": [self.jail]},
                {"role": "ssh", "unit": "ssh", "files": [self.dropin], "check": f"test ! -e {self.root}/bad-check"},
            ],
            "steps": steps,
        }

    def standard(self, dropin: str = "PerSourceMaxStartups 5\n", **kwargs: Any) -> dict[str, Any]:
        return self.bundle(
            [
                {"id": "s1", "kind": "dir", "name": "Ensure conf.d", "path": str(self.etc / "ssh" / "conf.d")},
                {
                    "id": "s2",
                    "kind": "package",
                    "name": "Install fail2ban",
                    "package": "fail2ban",
                    "no_recommends": True,
                },
                {"id": "s3", "kind": "file", "name": "Write jail", "path": self.jail, "content": "[sshd]\n"},
                {
                    "id": "s4",
                    "kind": "shell",
                    "name": "Restart fail2ban",
                    "command": "systemctl restart fail2ban",
                    "when": ["s2", "s3"],
                    "always": False,
                },
                {"id": "s5", "kind": "service", "name": "Ensure fail2ban", "unit": "fail2ban"},
                {"id": "s6", "kind": "file", "name": "Write drop-in", "path": self.dropin, "content": dropin},
                {
                    "id": "s7",
                    "kind": "shell",
                    "name": "Validate",
                    "command": "test ! -e " + shlex.quote(str(self.root / "bad")),
                    "when": ["s6"],
                    "always": False,
                },
                {
                    "id": "s8",
                    "kind": "shell",
                    "name": "Reload ssh",
                    "command": "systemctl reload ssh",
                    "when": ["s6"],
                    "always": False,
                },
            ],
            **kwargs,
        )

    def tx(self, *args: str, caller: str | None = None, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        env = dict(self.env)
        if caller is not None:
            env["SSH_CONNECTION"] = caller
        roots = ["--proc-root", str(self.tmp / "proc"), "--cgroup-root", str(self.tmp / "cgroup")]
        return subprocess.run(
            [sys.executable, "-I", str(self.program), "--state-dir", str(self.state_dir), *roots, *args],
            capture_output=True,
            text=True,
            env=env,
            input=stdin,
            timeout=120,
            check=False,
        )

    def confirm(
        self, generation: int, *, caller: str | None = None, session: str | None = "new"
    ) -> subprocess.CompletedProcess[str]:
        """``confirm`` as if run in an SSH session: ``new`` (opened now), ``old`` (before the change) or none.

        A fake ``/proc`` holds the test process (the program's parent) as the
        connection's ``sshd-session`` with that start time.
        """

        proc = self.tmp / "proc"
        entry = proc / str(os.getpid())
        entry.mkdir(parents=True, exist_ok=True)
        if session is None:
            (entry / "stat").unlink(missing_ok=True)
        else:
            tick = os.sysconf("SC_CLK_TCK")
            seconds = uptime() + 5 if session == "new" else 1.0
            fields = ["S", "1", *["0"] * 17, str(int(seconds * tick)), "0", "0"]
            (entry / "stat").write_text(f"{os.getpid()} (sshd-session) {' '.join(fields)}\n")
        return self.tx("confirm", "--generation", str(generation), caller=NEW if caller is None else caller)

    def run(
        self, bundle: dict[str, Any], caller: str = "198.51.100.1 50000 192.0.2.1 22"
    ) -> subprocess.CompletedProcess[str]:
        encoded = base64.b64encode(json.dumps(bundle).encode()).decode()
        return self.tx("run", "--bundle-b64", encoded, "--caller", caller)

    def plan(self, bundle: dict[str, Any]) -> dict[str, Any]:
        encoded = base64.b64encode(json.dumps(bundle).encode()).decode()
        result = self.tx("plan", "--bundle-b64", encoded)
        assert result.returncode == 0, result.stderr
        answer: dict[str, Any] = json.loads(result.stdout)
        return answer

    def state(self) -> dict[str, Any]:
        state: dict[str, Any] = json.loads((self.state_dir / "state.json").read_text())
        return state

    def status_line(self) -> str:
        return (self.state_dir / "status").read_text()

    def timers(self) -> list[str]:
        return sorted(path.name for path in (self.root / "timers").iterdir())

    def fire(self, name: str | None = None) -> subprocess.CompletedProcess[str]:
        """Run a recorded timer's command, as systemd would when it elapses (the timer stays recorded)."""

        name = name or self.timers()[0]
        argv = (self.root / "timers" / name).read_text().splitlines()
        return subprocess.run(argv, capture_output=True, text=True, env=self.env, timeout=120, check=False)

    def log(self) -> list[str]:
        path = self.root / "log"
        return path.read_text().splitlines() if path.exists() else []

    def expire(self) -> None:
        state = self.state()
        state["deadline_monotonic"] = 0
        (self.state_dir / "state.json").write_text(json.dumps(state))


def uptime() -> float:
    return time.clock_gettime(getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC))


def mode(path: str) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


NEW = "198.51.100.2 50001 192.0.2.1 22"


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def test_plan_lists_the_steps_that_would_run(world: World) -> None:
    bundle = world.standard()
    assert world.plan(bundle) == {
        "pending": True,
        "steps": [
            "Ensure conf.d",
            "Install fail2ban",
            "Write jail",
            "Restart fail2ban",
            "Ensure fail2ban",
            "Write drop-in",
            "Validate",
            "Reload ssh",
        ],
    }
    assert not world.state_dir.exists()
    assert all(line.startswith(("systemctl is-", "systemctl show")) for line in world.log())


def test_apply_arms_before_the_first_change_and_the_timer_restores_everything(world: World) -> None:
    Path(world.dropin).write_text("PerSourceMaxStartups 9\n")
    os.chmod(world.dropin, 0o600)
    world.unit("ssh")

    result = world.run(world.standard())

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["status"] == "armed"
    assert report["generation"] == 1
    state = world.state()
    assert state["changed"] == [
        "Ensure conf.d",
        "Install fail2ban",
        "Write jail",
        "Restart fail2ban",
        "Write drop-in",
        "Validate",
        "Reload ssh",
    ]
    assert world.status_line() == f"armed 1 {state['txid']}\n"
    assert Path(world.dropin).read_text() == "PerSourceMaxStartups 5\n"
    assert mode(world.dropin) == 0o644
    # The timer was armed before the first change (the package install).
    log = world.log()
    armed = next(i for i, line in enumerate(log) if "--on-active=900" in line)
    first_change = next(i for i, line in enumerate(log) if line.startswith("apt-get"))
    assert armed < first_change
    assert world.timers() == [f"ssh-guard-tx-revert-{state['txid'][:12]}"]
    # The timer's command runs the transaction's own copy of the program.
    timer = world.timers()[0]
    argv = (world.root / "timers" / timer).read_text().splitlines()
    assert argv[2] == str(world.state_dir / "tx" / state["txid"] / "ssh-guard-tx.py")
    assert argv[-4:] == ["revert", state["txid"], "--reason", "timer"]

    fired = world.fire()

    assert fired.returncode == 0, fired.stderr
    assert Path(world.dropin).read_text() == "PerSourceMaxStartups 9\n"
    assert mode(world.dropin) == 0o600
    assert not Path(world.jail).exists()
    assert not (world.etc / "ssh" / "conf.d").exists()
    state = world.state()
    assert state["status"] == "reverted"
    assert state["packages_left_installed"] == ["fail2ban"]
    # fail2ban was not there before: stopped and disabled; ssh reloaded onto the old drop-in.
    assert world.unit_flags("fail2ban") == (False, False)
    assert world.log()[-3:] == [
        "systemctl is-active --quiet ssh",
        "systemctl reload ssh",
        f"systemctl stop {timer}.timer",
    ]
    (world.root / "timers" / timer).write_text("\n".join(argv))

    # A revert fires at most once: the timer again, or by hand, changes nothing.
    Path(world.dropin).write_text("later\n")
    again = world.fire()
    assert again.returncode == 0
    assert "nothing to do (reverted)" in again.stdout
    assert Path(world.dropin).read_text() == "later\n"


def test_confirm_needs_a_new_connection_in_time_then_the_timer_does_nothing(world: World) -> None:
    world.unit("ssh")
    assert world.run(world.standard()).returncode == 0
    timer = world.timers()[0]

    assert "new SSH connection" in world.confirm(1, caller="").stderr
    same = world.confirm(1, caller="198.51.100.1 50000 192.0.2.1 22")
    assert same.returncode == 3
    assert "new SSH connection" in same.stderr
    # A multiplexed or kept-open connection from before the change does not count.
    older = world.confirm(1, session="old")
    assert older.returncode == 3
    assert "opened before the change" in older.stderr
    outside = world.confirm(1, session=None)
    assert outside.returncode == 3
    assert "must run in an SSH session" in outside.stderr
    wrong = world.confirm(2)
    assert wrong.returncode == 3
    assert "not armed" in wrong.stderr
    assert world.state()["status"] == "armed"

    ok = world.confirm(1)

    assert ok.returncode == 0, ok.stderr
    assert world.state()["status"] == "confirmed"
    assert world.timers() == []
    # The revert service may already have been waiting for the lock: it finds the transaction confirmed.
    (world.root / "timers" / timer).write_text(
        "\n".join(
            [sys.executable, "-I", str(PROGRAM), "--state-dir", str(world.state_dir), "revert", world.state()["txid"]]
        )
    )
    late = world.fire(timer)
    assert late.returncode == 0
    assert "nothing to do (confirmed)" in late.stdout
    assert Path(world.dropin).read_text() == "PerSourceMaxStartups 5\n"


def test_confirm_after_the_deadline_is_refused(world: World) -> None:
    world.unit("ssh")
    assert world.run(world.standard()).returncode == 0
    world.expire()

    late = world.confirm(1)

    assert late.returncode == 3
    assert "deadline has passed" in late.stderr
    assert world.state()["status"] == "armed"
    assert world.fire().returncode == 0
    assert world.state()["status"] == "reverted"


def test_an_open_transaction_or_a_moved_generation_refuses_a_new_run(world: World) -> None:
    world.unit("ssh")
    assert world.run(world.standard()).returncode == 0

    second = world.run(world.standard(dropin="PerSourceMaxStartups 7\n", generation=1))
    assert second.returncode == 3
    assert "is armed; confirm or revert it" in second.stderr

    assert world.confirm(1).returncode == 0
    stale_plan = world.run(world.standard(dropin="PerSourceMaxStartups 7\n", generation=0))
    assert stale_plan.returncode == 3
    assert "generation changed since planning" in stale_plan.stderr
    assert Path(world.dropin).read_text() == "PerSourceMaxStartups 5\n"


def test_an_old_timer_cannot_touch_a_newer_transaction(world: World) -> None:
    world.unit("ssh")
    assert world.run(world.standard()).returncode == 0
    old_timer = world.timers()[0]
    old_argv = (world.root / "timers" / old_timer).read_text()
    assert world.confirm(1).returncode == 0
    (world.root / "timers" / old_timer).write_text(old_argv)

    newer = world.run(world.standard(dropin="PerSourceMaxStartups 7\n", generation=1))
    assert newer.returncode == 0, newer.stderr
    assert world.state()["generation"] == 2

    stale = world.fire(old_timer)

    assert stale.returncode == 0
    assert "nothing to do (armed)" in stale.stdout
    assert Path(world.dropin).read_text() == "PerSourceMaxStartups 7\n"
    assert world.state()["status"] == "armed"
    # The newer transaction's own timer still restores generation 1's result.
    new_timer = next(name for name in world.timers() if name != old_timer)
    assert world.fire(new_timer).returncode == 0
    assert Path(world.dropin).read_text() == "PerSourceMaxStartups 5\n"


def test_a_file_changed_after_the_transaction_is_not_overwritten(world: World) -> None:
    world.unit("ssh")
    assert world.run(world.standard()).returncode == 0
    Path(world.dropin).write_text("written by someone else\n")

    fired = world.fire()

    assert fired.returncode == 2
    assert world.state()["status"] == "superseded"
    assert Path(world.dropin).read_text() == "written by someone else\n"
    assert Path(world.jail).exists()
    assert world.timers() == []


def test_a_failing_step_reverts_at_once(world: World) -> None:
    Path(world.dropin).write_text("PerSourceMaxStartups 9\n")
    world.unit("ssh")
    world.unit("fail2ban", enabled=False, active=True)
    (world.root / "pkgs" / "fail2ban").touch()
    (world.root / "bad").touch()  # the validate step fails

    result = world.run(world.standard())

    assert result.returncode == 1
    state = world.state()
    assert state["status"] == "reverted"
    assert state["reason"] == "step failed: Validate"
    assert Path(world.dropin).read_text() == "PerSourceMaxStartups 9\n"
    assert not Path(world.jail).exists()
    assert world.timers() == []
    assert state["errors"] == []
    # fail2ban was active and disabled: the enable of "Ensure" is undone, it is restarted onto the old files.
    assert world.unit_flags("fail2ban") == (False, True)
    log = world.log()
    undo = log.index("systemctl disable fail2ban")
    assert "systemctl restart fail2ban" in log[undo:]
    # The drop-in is back, checked and ssh reloaded onto it (the apply never reloaded).
    assert log[-3:] == [
        "systemctl is-active --quiet ssh",
        "systemctl reload ssh",
        f"systemctl stop {state['timer']}.timer",
    ]


def test_a_restored_ssh_configuration_that_fails_its_check_is_not_reloaded(world: World) -> None:
    Path(world.dropin).write_text("PerSourceMaxStartups 9\n")
    world.unit("ssh")
    assert world.run(world.standard()).returncode == 0
    (world.root / "bad-check").touch()

    fired = world.fire()

    assert fired.returncode == 1
    state = world.state()
    assert state["status"] == "revert-failed"
    assert state["errors"] == ["ssh not reloaded: the restored configuration fails its check"]
    assert Path(world.dropin).read_text() == "PerSourceMaxStartups 9\n"
    reverted = world.log()[world.log().index("systemctl stop fail2ban") :]
    assert "systemctl reload ssh" not in reverted


def test_restore_failures_are_reported_and_nothing_is_reloaded_onto_them(world: World) -> None:
    Path(world.dropin).write_text("PerSourceMaxStartups 9\n")
    world.unit("ssh")
    world.unit("fail2ban")
    (world.root / "pkgs" / "fail2ban").touch()
    assert world.run(world.standard()).returncode == 0
    for directory in (world.etc / "ssh", world.etc / "f2b"):
        directory.chmod(0o555)
    try:
        fired = world.fire()
    finally:
        for directory in (world.etc / "ssh", world.etc / "f2b"):
            directory.chmod(0o755)

    assert fired.returncode == 1
    state = world.state()
    assert state["status"] == "revert-failed"
    assert any(error.startswith("restoring ") for error in state["errors"])
    assert "ssh not reloaded: its files were not restored" in state["errors"]
    # fail2ban's file could not be restored: it is stopped (its bans go), not restarted onto it.
    assert world.unit_flags("fail2ban") == (True, False)
    log = world.log()
    reverted = log[log.index("systemctl stop fail2ban") :]
    assert "systemctl restart fail2ban" not in reverted
    assert "systemctl reload ssh" not in reverted
    # Final: a later timer or manual revert does nothing.
    again = world.tx("revert", state["txid"])
    assert "nothing to do (revert-failed)" in again.stdout


def test_a_died_apply_is_reverted_by_the_timer_without_the_digest_check(world: World) -> None:
    world.unit("ssh")
    bundle = world.standard()
    bundle["steps"].insert(
        6,
        {"id": "s9", "kind": "shell", "name": "Die", "command": "kill -9 $PPID", "when": [], "always": True},
    )

    result = world.run(bundle)

    assert result.returncode == 1
    assert "the revert timer restores the snapshot" in result.stderr
    assert world.state()["status"] == "applying"
    assert Path(world.dropin).read_text() == "PerSourceMaxStartups 5\n"
    fired = world.fire()
    assert fired.returncode == 0, fired.stderr
    assert world.state()["status"] == "reverted"
    assert not Path(world.dropin).exists()


def test_the_revert_waits_for_a_running_apply(world: World) -> None:
    world.unit("ssh")
    bundle = world.standard()
    slow, go_on = world.tmp / "slow", world.tmp / "go-on"
    # The step before the reload lasts until the test lets it end.
    command = f"touch {shlex.quote(str(slow))}; until [ -e {shlex.quote(str(go_on))} ]; do sleep 0.05; done"
    bundle["steps"].insert(
        6,
        {"id": "s9", "kind": "shell", "name": "Slow", "command": command, "when": [], "always": True},
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        run = pool.submit(world.run, bundle)
        try:
            wait_until(lambda: slow.exists() or run.done(), "the slow step")
            assert world.timers()
            # Blocks on the lock until the apply has finished (without it, on the end of the apply unit).
            fire = pool.submit(world.fire)
            with pytest.raises(TimeoutError):
                fire.result(timeout=0.7)
            assert world.state()["status"] == "applying"
        finally:
            go_on.touch()
        outcome, fired = run.result(), fire.result()

    # The run may report "armed" or, if the revert won the race to its poll, "reverted".
    assert outcome.returncode in (0, 1)
    assert fired.returncode == 0
    state = world.state()
    assert state["status"] == "reverted"
    # Every step of the apply ran before the revert restored anything.
    log = world.log()
    assert log.index("systemctl reload ssh") < log.index("systemctl stop fail2ban")
    assert not Path(world.dropin).exists()


def test_a_timer_that_cannot_be_armed_changes_nothing(world: World) -> None:
    (world.root / "fail-timer").touch()

    result = world.run(world.standard())

    assert result.returncode == 1
    assert world.state()["status"] == "aborted"
    assert not Path(world.dropin).exists()
    assert not any(line.startswith("apt-get") for line in world.log())


def test_an_apply_unit_that_does_not_start_changes_nothing(world: World) -> None:
    (world.root / "fail-systemd-run").touch()
    result = world.run(world.standard())
    assert result.returncode == 3
    assert world.state()["status"] == "aborted"
    assert "nothing was changed" in result.stderr
    assert not Path(world.dropin).exists()


def test_a_staged_transaction_is_aborted_by_its_revert(world: World) -> None:
    txid = "0123456789abcdef0123456789abcdef"
    world.state_dir.mkdir()
    (world.state_dir / "state.json").write_text(json.dumps({"status": "staged", "generation": 4, "txid": txid}))

    other = world.tx("revert", "f" * 32)
    assert "nothing to do (staged)" in other.stdout
    result = world.tx("revert", txid)

    assert result.returncode == 0
    assert world.state()["status"] == "aborted"
    assert world.status_line() == f"aborted 4 {txid}\n"


def test_nothing_to_change_arms_nothing(world: World) -> None:
    world.unit("ssh")
    world.unit("fail2ban")
    (world.root / "pkgs" / "fail2ban").touch()
    (world.etc / "ssh" / "conf.d").mkdir()
    Path(world.jail).write_text("[sshd]\n")
    Path(world.dropin).write_text("PerSourceMaxStartups 5\n")
    # A new file's group follows its directory on some systems (BSD): set exactly what the bundle expects.
    for path, mode_ in ((str(world.etc / "ssh" / "conf.d"), 0o755), (world.jail, 0o644), (world.dropin, 0o644)):
        os.chown(path, world.uid, world.gid)
        os.chmod(path, mode_)

    assert world.plan(world.standard()) == {"pending": False, "steps": []}
    result = world.run(world.standard())

    assert result.returncode == 0
    assert json.loads(result.stdout)["status"] == "unchanged"
    assert not (world.state_dir / "state.json").exists()
    assert world.timers() == []


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda b: b.update(revert_after=59), "revert_after must be"),
        (lambda b: b.update(revert_after=True), "revert_after must be"),
        (lambda b: b["steps"][2].update(path="/etc/passwd"), "outside the managed set"),
        (lambda b: b["steps"][3].update(when=["s8"]), "only depend on earlier steps"),
        (lambda b: b["steps"].append(dict(b["steps"][0])), "unique"),
        (lambda b: b["files"].append(dict(b["files"][0])), "listed twice"),
        (lambda b: b["services"][1].update(files=["/etc/other"]), "not managed"),
        (lambda b: b.update(schema=2), "unknown schema"),
    ],
)
def test_a_malformed_bundle_is_refused_before_anything_runs(world: World, change: Any, message: str) -> None:
    bundle = world.standard()
    change(bundle)

    result = world.run(bundle)

    assert result.returncode == 3
    assert message in result.stderr
    assert not (world.state_dir / "state.json").exists()
    assert world.log() == []


def test_status_hides_the_callers(world: World) -> None:
    world.unit("ssh")
    assert world.run(world.standard()).returncode == 0
    assert world.confirm(1).returncode == 0

    shown = json.loads(world.tx("status").stdout)

    assert shown["status"] == "confirmed"
    assert "caller" not in shown
    assert "confirmed_by" not in shown
    assert "198.51.100" not in json.dumps(shown)


def test_a_timed_out_step_and_its_children_are_killed_before_the_revert(world: World) -> None:
    Path(world.dropin).write_text("PerSourceMaxStartups 9\n")
    world.unit("ssh")
    pid_file = world.tmp / "child.pid"
    # The step must get as far as writing the pid before its time is up.
    limit = limit_for(["sh", "-c", f"true & echo $! > {shlex.quote(str(world.tmp / 'measured'))}"])
    bundle = world.standard()
    bundle["steps"].insert(
        6,
        {
            "id": "s9",
            "kind": "shell",
            "name": "Hang",
            # A child in the step's process group that would write after the rollback.
            "command": f"(sleep 60; echo late > {shlex.quote(world.dropin)}) & "
            f"echo $! > {shlex.quote(str(pid_file))}; sleep 60",
            "when": [],
            "always": True,
            "timeout": limit,
        },
    )

    result = world.run(bundle)

    assert result.returncode == 1
    assert world.state()["reason"] == "step failed: Hang"
    assert world.state()["status"] == "reverted"
    wait_ended(int(pid_file.read_text()))
    assert Path(world.dropin).read_text() == "PerSourceMaxStartups 9\n"


def test_a_step_leaves_no_process_behind(world: World) -> None:
    world.unit("ssh")
    pid_file = world.tmp / "child.pid"
    bundle = world.standard()
    bundle["steps"].insert(
        6,
        {
            "id": "s9",
            "kind": "shell",
            "name": "Background",
            "command": f"sleep 60 & echo $! > {shlex.quote(str(pid_file))}; exit 0",
            "when": [],
            "always": True,
        },
    )

    assert world.run(bundle).returncode == 0
    wait_ended(int(pid_file.read_text()))


@pytest.mark.parametrize("limit", [0, 901, True, "5"])
def test_a_step_timeout_out_of_range_is_refused(world: World, limit: object) -> None:
    bundle = world.standard()
    bundle["steps"][3]["timeout"] = limit

    result = world.run(bundle)

    assert result.returncode == 3
    assert "invalid timeout" in result.stderr


def test_a_hybrid_or_v1_cgroup_layout_is_refused_before_any_change(world: World) -> None:
    (world.root / "fail-v1").touch()

    result = world.run(world.standard())

    assert result.returncode == 1
    state = world.state()
    assert state["status"] == "aborted"
    assert "unified cgroup hierarchy" in state["reason"]
    assert world.timers() == []
    assert not Path(world.dropin).exists()
    assert not any(line.startswith("apt-get") for line in world.log())


def with_quiesce_wait(world: World, seconds: int) -> None:
    """Run a copy of the program whose ``QUIESCE_WAIT`` is ``seconds`` instead of 60.

    The program copies itself into the transaction, so the timers run the copy too.
    """

    source = PROGRAM.read_text()
    patched, replaced = re.subn(r"^QUIESCE_WAIT = (\d+)$", f"QUIESCE_WAIT = {seconds}", source, flags=re.MULTILINE)
    assert replaced == 1
    assert re.search(r"^QUIESCE_WAIT = 60$", source, flags=re.MULTILINE)
    world.program = world.tmp / PROGRAM.name
    world.program.write_text(patched)


def test_a_revert_that_cannot_see_the_apply_unit_end_restores_nothing(world: World) -> None:
    # The real wait is 60 s; the behaviour is the same with a shorter one.
    quiesce = 1
    with_quiesce_wait(world, quiesce)
    world.unit("ssh")
    assert world.run(world.standard()).returncode == 0
    (world.root / "fail-show").touch()
    timer = world.timers()[0]
    argv = (world.root / "timers" / timer).read_text().splitlines()
    # A failing query never counts as "ended": the revert waits its full QUIESCE_WAIT, then gives up.
    started = time.monotonic()
    fired = subprocess.run(argv, capture_output=True, text=True, env=world.env, timeout=120, check=False)

    assert fired.returncode == 1
    assert "nothing restored yet" in fired.stderr
    assert time.monotonic() - started >= quiesce
    assert world.state()["status"] == "armed"
    assert Path(world.dropin).read_text() == "PerSourceMaxStartups 5\n"
    # Once systemd answers again, the same revert completes.
    (world.root / "fail-show").unlink()
    assert world.fire(timer).returncode == 0
    assert world.state()["status"] == "reverted"


def test_a_removed_file_comes_back_with_its_mode_on_revert(world: World) -> None:
    """``sshd_remove_cloud_init_dropin``: an ``absent`` step on a managed 0600 file, then the drop-in."""

    cloud = str(world.etc / "ssh" / "50-cloud-init.conf")
    Path(cloud).write_text("PasswordAuthentication yes\n")
    os.chmod(cloud, 0o600)
    world.unit("ssh")
    bundle = world.bundle(
        [
            {"id": "s1", "kind": "absent", "name": "Remove cloud-init", "path": cloud},
            {"id": "s2", "kind": "file", "name": "Write drop-in", "path": world.dropin, "content": "X no\n"},
            {
                "id": "s3",
                "kind": "shell",
                "name": "Reload ssh",
                "command": "systemctl reload ssh",
                "when": ["s1", "s2"],
                "always": False,
            },
        ]
    )
    owner = {"uid": world.uid, "gid": world.gid}
    bundle["files"].append({"path": cloud, **owner, "mode": 0o644})
    bundle["services"] = [
        {"role": "ssh", "unit": "ssh", "files": [world.dropin, cloud], "check": "true"},
    ]
    assert world.plan(bundle)["steps"] == ["Remove cloud-init", "Write drop-in", "Reload ssh"]

    result = world.run(bundle)

    assert result.returncode == 0, result.stderr
    assert world.state()["changed"] == ["Remove cloud-init", "Write drop-in", "Reload ssh"]
    assert not Path(cloud).exists()

    fired = world.fire()

    assert fired.returncode == 0, fired.stderr
    assert world.state()["status"] == "reverted"
    assert Path(cloud).read_text() == "PasswordAuthentication yes\n"
    assert mode(cloud) == 0o600
    assert not Path(world.dropin).exists()
    assert "systemctl reload ssh" in world.log()[-2:]


def test_a_removed_file_that_reappears_supersedes_the_transaction(world: World) -> None:
    cloud = str(world.etc / "ssh" / "50-cloud-init.conf")
    Path(cloud).write_text("PasswordAuthentication yes\n")
    world.unit("ssh")
    bundle = world.bundle([{"id": "s1", "kind": "absent", "name": "Remove cloud-init", "path": cloud}])
    bundle["files"].append({"path": cloud, "uid": world.uid, "gid": world.gid, "mode": 0o644})
    bundle["services"] = [{"role": "ssh", "unit": "ssh", "files": [world.dropin, cloud], "check": "true"}]
    assert world.run(bundle).returncode == 0

    # Something (cloud-init) writes the file again inside the window.
    Path(cloud).write_text("PasswordAuthentication yes\n")
    fired = world.fire()

    assert world.state()["status"] == "superseded"
    assert "nothing restored" in fired.stderr
    assert Path(cloud).read_text() == "PasswordAuthentication yes\n"


def removal_bundle(world: World, cloud: str, expect: str) -> dict[str, Any]:
    bundle = world.bundle(
        [
            {"id": "s1", "kind": "absent", "name": "Remove cloud-init", "path": cloud, "expect_sha256": expect},
            {"id": "s2", "kind": "file", "name": "Write drop-in", "path": world.dropin, "content": "X no\n"},
        ]
    )
    bundle["files"].append({"path": cloud, "uid": world.uid, "gid": world.gid, "mode": 0o644})
    bundle["services"] = [{"role": "ssh", "unit": "ssh", "files": [world.dropin, cloud], "check": "true"}]
    return bundle


def test_a_file_changed_before_the_apply_is_refused_before_anything_is_armed(world: World) -> None:
    cloud = str(world.etc / "ssh" / "50-cloud-init.conf")
    planned = b"PasswordAuthentication yes\n"
    Path(cloud).write_bytes(planned + b"AllowUsers someone\n")
    world.unit("ssh")
    bundle = removal_bundle(world, cloud, hashlib.sha256(planned).hexdigest())

    assert world.plan(bundle)["steps"] == [f"Remove cloud-init: refused, {cloud} changed since planning"]
    result = world.run(bundle)

    assert result.returncode != 0
    assert world.state()["status"] == "aborted"
    assert "changed since planning; nothing changed" in world.state()["reason"]
    assert Path(cloud).read_bytes() == planned + b"AllowUsers someone\n"
    assert not Path(world.dropin).exists()
    assert world.timers() == []


def test_a_digest_bound_removal_of_a_symlink_is_refused(world: World) -> None:
    cloud = str(world.etc / "ssh" / "50-cloud-init.conf")
    target = world.etc / "target.conf"
    target.write_bytes(b"PasswordAuthentication yes\n")
    os.symlink(target, cloud)
    world.unit("ssh")

    result = world.run(removal_bundle(world, cloud, hashlib.sha256(target.read_bytes()).hexdigest()))

    assert result.returncode != 0
    assert os.path.islink(cloud)
    assert target.exists()
    assert world.state()["status"] == "aborted"


def test_a_file_changed_after_the_snapshot_is_not_removed(world: World) -> None:
    """The step itself compares the digest right before it removes the file; the failure reverts at once."""

    cloud = str(world.etc / "ssh" / "50-cloud-init.conf")
    planned = b"PasswordAuthentication yes\n"
    Path(cloud).write_bytes(planned)
    world.unit("ssh")
    bundle = removal_bundle(world, cloud, hashlib.sha256(planned).hexdigest())
    edit = {
        "id": "s0",
        "kind": "shell",
        "name": "Someone edits it",
        "command": f"echo 'AllowUsers someone' >> {shlex.quote(cloud)}",
        "when": [],
        "always": True,
    }
    bundle["steps"].insert(0, edit)

    result = world.run(bundle)

    assert result.returncode != 0
    assert "changed since planning; not removed" in (world.root / "apply.err").read_text()
    # The revert restores the snapshot (as for every managed file): the planned content.
    assert world.state()["status"] == "reverted"
    assert Path(cloud).read_bytes() == planned
    assert not Path(world.dropin).exists()


def test_a_planned_removal_of_a_file_already_gone_is_refused_before_anything_is_armed(world: World) -> None:
    cloud = str(world.etc / "ssh" / "50-cloud-init.conf")
    Path(world.dropin).write_text("X no\n")
    os.chown(world.dropin, world.uid, world.gid)
    os.chmod(world.dropin, 0o644)
    world.unit("ssh")
    bundle = removal_bundle(world, cloud, hashlib.sha256(b"PasswordAuthentication yes\n").hexdigest())
    reload_ = {
        "id": "s3",
        "kind": "shell",
        "name": "Reload ssh",
        "command": "systemctl reload ssh",
        "when": ["s1", "s2"],
        "always": False,
    }
    bundle["steps"].append(reload_)

    assert world.plan(bundle) == {
        "pending": True,
        "steps": [f"Remove cloud-init: refused, {cloud} disappeared since planning"],
    }
    result = world.run(bundle)

    assert result.returncode != 0
    assert world.state()["status"] == "aborted"
    assert "disappeared since planning; nothing changed" in world.state()["reason"]
    assert world.timers() == []
    assert not any("reload" in line for line in world.log())


def test_a_planned_file_that_disappears_during_the_apply_is_restored(world: World) -> None:
    cloud = str(world.etc / "ssh" / "50-cloud-init.conf")
    planned = b"PasswordAuthentication yes\n"
    Path(cloud).write_bytes(planned)
    world.unit("ssh")
    bundle = removal_bundle(world, cloud, hashlib.sha256(planned).hexdigest())
    gone = {
        "id": "s0",
        "kind": "shell",
        "name": "Someone deletes it",
        "command": f"rm -f {shlex.quote(cloud)}",
        "when": [],
        "always": True,
    }
    bundle["steps"].insert(0, gone)

    result = world.run(bundle)

    assert result.returncode != 0
    assert "disappeared since planning; not removed" in (world.root / "apply.err").read_text()
    assert world.state()["status"] == "reverted"
    assert Path(cloud).read_bytes() == planned


def test_the_plan_refuses_a_large_special_or_unreadable_replacement(world: World) -> None:
    cloud = str(world.etc / "ssh" / "50-cloud-init.conf")
    bundle = removal_bundle(world, cloud, hashlib.sha256(b"PasswordAuthentication yes\n").hexdigest())

    # The bundle expects exactly this oversized content: only a bounded read refuses it.
    big = b"#" * (65536 + 1)
    Path(cloud).write_bytes(big)
    big_bundle = removal_bundle(world, cloud, hashlib.sha256(big).hexdigest())
    assert world.plan(big_bundle)["steps"] == [f"Remove cloud-init: refused, {cloud} changed since planning"]
    os.unlink(cloud)
    os.mkfifo(cloud)
    assert world.plan(bundle)["steps"] == [f"Remove cloud-init: refused, {cloud} changed since planning"]
    os.unlink(cloud)
    os.symlink(world.etc / "missing-target", cloud)
    assert world.plan(bundle)["steps"] == [f"Remove cloud-init: refused, {cloud} changed since planning"]
    os.unlink(cloud)
    Path(cloud).write_text("x")
    os.chmod(cloud, 0)
    if os.geteuid() != 0:
        assert world.plan(bundle)["steps"] == [f"Remove cloud-init: refused, {cloud} cannot be read"]
    os.chmod(cloud, 0o600)


def absent_bundle(world: World, cloud: str) -> dict[str, Any]:
    bundle = world.bundle(
        [
            {"id": "s1", "kind": "absent", "name": "Remove cloud-init", "path": cloud, "expect_absent": True},
            {"id": "s2", "kind": "file", "name": "Write drop-in", "path": world.dropin, "content": "X no\n"},
        ]
    )
    bundle["files"].append({"path": cloud, "uid": world.uid, "gid": world.gid, "mode": 0o644})
    bundle["services"] = [{"role": "ssh", "unit": "ssh", "files": [world.dropin, cloud], "check": "true"}]
    return bundle


def test_an_expected_absence_changes_nothing_while_the_file_stays_missing(world: World) -> None:
    cloud = str(world.etc / "ssh" / "50-cloud-init.conf")
    Path(world.dropin).write_text("X no\n")
    # A new file's group follows its directory on some systems (BSD): set exactly what the bundle expects.
    os.chown(world.dropin, world.uid, world.gid)
    os.chmod(world.dropin, 0o644)
    world.unit("ssh")
    bundle = absent_bundle(world, cloud)

    assert world.plan(bundle) == {"pending": False, "steps": []}
    result = world.run(bundle)

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["status"] == "unchanged"


def test_a_file_that_appeared_since_planning_is_refused_before_anything_is_armed(world: World) -> None:
    cloud = str(world.etc / "ssh" / "50-cloud-init.conf")
    Path(world.dropin).write_text("X no\n")
    # A new file's group follows its directory on some systems (BSD): set exactly what the bundle expects.
    os.chown(world.dropin, world.uid, world.gid)
    os.chmod(world.dropin, 0o644)
    Path(cloud).write_text("PasswordAuthentication yes\n")
    world.unit("ssh")
    bundle = absent_bundle(world, cloud)

    assert world.plan(bundle)["steps"] == [f"Remove cloud-init: refused, {cloud} appeared since planning"]
    result = world.run(bundle)

    assert result.returncode != 0
    assert world.state()["status"] == "aborted"
    assert "appeared since planning" in world.state()["reason"]
    assert Path(cloud).read_text() == "PasswordAuthentication yes\n"
    assert world.timers() == []


def test_a_file_that_appears_during_the_apply_fails_the_step(world: World) -> None:
    cloud = str(world.etc / "ssh" / "50-cloud-init.conf")
    world.unit("ssh")
    bundle = absent_bundle(world, cloud)
    create = {
        "id": "s0",
        "kind": "shell",
        "name": "cloud-init writes it",
        "command": f"echo 'PasswordAuthentication yes' > {shlex.quote(cloud)}",
        "when": [],
        "always": True,
    }
    bundle["steps"].insert(0, create)

    result = world.run(bundle)

    assert result.returncode != 0
    assert "appeared since planning; not removed" in (world.root / "apply.err").read_text()
    assert world.state()["status"] == "reverted"
    assert not Path(world.dropin).exists()


@pytest.mark.parametrize(
    "step_fields",
    [{"expect_absent": False}, {"expect_absent": 1}, {"expect_absent": True, "expect_sha256": "a" * 64}],
)
def test_an_invalid_expect_absent_is_refused(world: World, step_fields: dict[str, Any]) -> None:
    cloud = str(world.etc / "ssh" / "50-cloud-init.conf")
    bundle = absent_bundle(world, cloud)
    del bundle["steps"][0]["expect_absent"]
    bundle["steps"][0].update(step_fields)

    result = world.run(bundle)

    assert result.returncode != 0
    assert "expect_absent must be true and alone" in result.stderr


@pytest.mark.parametrize("expect", ["", "ABC", "g" * 64, 5, None])
def test_an_invalid_removal_digest_is_refused(world: World, expect: Any) -> None:
    cloud = str(world.etc / "ssh" / "50-cloud-init.conf")
    Path(cloud).write_text("PasswordAuthentication yes\n")

    result = world.run(removal_bundle(world, cloud, expect))

    assert result.returncode != 0
    assert "invalid expect_sha256" in result.stderr
    assert Path(cloud).exists()
    assert not world.state_dir.joinpath("state.json").exists()
