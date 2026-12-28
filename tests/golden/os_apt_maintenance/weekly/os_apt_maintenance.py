#!/usr/bin/env python3
"""Run host-local apt maintenance and record durable JSON state."""
from __future__ import annotations

import argparse
import fcntl
import grp
import json
import os
import re
import selectors
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


HOST_ID = "fixture-host"
STATE_DIR = Path("/var/lib/os-apt-maintenance")
STATE_FILE = Path("/var/lib/os-apt-maintenance/state.json")
LOCK_FILE = Path("/run/os-apt-maintenance.lock")
APT_GET = "/usr/bin/apt-get"
SYSTEMCTL = "/usr/bin/systemctl"
COMMAND_TIMEOUT = 7200
REFRESH_COMMAND_TIMEOUT = 900
FRESHNESS_MAX_AGE_SECONDS = 1209600
AUTO_REBOOT = False

# The monitoring endpoint runs as an unprivileged user and only ever reads this
# file.  systemd skips ExecStartPost= when ExecStart= exits non-zero, so the
# unit alone cannot guarantee the state file stays readable after a failed apt
# run - and an unreadable state file makes the endpoint answer 503, which hides
# the very failure the run just recorded.  The writer therefore stamps the
# final group and mode itself, on every write, success or failure.
STATE_FILE_GROUP = "metrics"
STATE_FILE_MODE = 0o640


REBOOT_REQUIRED_FLAG = Path("/var/run/reboot-required")
# A reboot after updates is routine work for the next days; Nyxmon warns only after this long.
REBOOT_OVERDUE_SECONDS = 14 * 86400
UPTIME = Path("/proc/uptime")
# Keep the release and package comparison in sync with os_lifecycle_status.
_KERNEL = re.compile(r"(\d+\.\d+\.\d+(?:-\d+|\+deb\d+))")


def _installed_kernel_versions() -> list[str]:
    """Versions of every installed linux-image package, newest last.

    This deliberately does not go through run_command(): that helper is for
    the recorded apt steps and keeps only a 4000-character *tail* of stdout
    under ``stdout_tail``. A host that has been upgraded across several
    releases lists dozens of removed-but-not-purged kernels, so the lines that
    matter can fall outside such a tail - and reading a key the helper never
    sets silently yields no kernels at all, which is exactly the "confident no
    signal" this function exists to prevent.
    """
    completed = subprocess.run(
        ["dpkg-query", "-W", "-f", "${Package} ${Status}\n", "linux-image-*"],
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=60,
        check=False,
    )
    if completed.returncode == 1:  # no matching package
        return []
    completed.check_returncode()
    return _parse_installed_kernel_versions(completed.stdout or "")


def _parse_installed_kernel_versions(dpkg_output: str) -> list[str]:
    """Parse ``dpkg-query -W -f '${Package} ${Status}\n'`` output."""
    versions = []
    for line in dpkg_output.splitlines():
        parts = line.split()
        if len(parts) < 4 or parts[-1] != "installed":
            continue
        match = _KERNEL.search(parts[0])
        if match:
            versions.append(match.group(1))
    return sorted(set(versions), key=_version_key)


def _version_key(version: str) -> tuple:
    return tuple(int(part) for part in re.findall(r"\d+", version))


def reboot_required_details() -> dict[str, Any]:
    """Record the live marker independently of the kernel comparison."""
    flag = REBOOT_REQUIRED_FLAG.exists()
    reasons = ["reboot_required_flag"] if flag else []
    details: dict[str, Any] = {"flag_present": flag, "reasons": reasons, "required": flag}
    try:
        installed = _installed_kernel_versions()
        running_release = os.uname().release
    except (OSError, subprocess.SubprocessError) as exc:
        message = str(exc)
        if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
            message += f": {exc.stderr.strip()[-1000:]}"
        details.update(kernel_check="error", kernel_check_error=message)
        return details
    match = _KERNEL.search(running_release)
    if not installed:
        details["kernel_check"] = "no-dpkg-kernels"
    elif not match:
        details.update(kernel_check="error", kernel_check_error=f"unrecognized kernel release: {running_release}")
    else:
        running = match.group(1)
        newest = installed[-1]
        details["kernel_check"] = "compared"
        if _version_key(newest) > _version_key(running):
            reasons.append("stale_kernel")
            details.update(
                required=True, running_kernel=running_release,
                running_kernel_version=running, newest_installed_kernel=newest,
            )
    return details


def reboot_age(previous: dict[str, Any], details: dict[str, Any]) -> dict[str, Any]:
    """Since when a reboot has been pending, and whether that is too long."""
    now = epoch_now()
    try:
        booted = now - int(float(UPTIME.read_text(encoding="ascii").split()[0]))
    except (OSError, ValueError, IndexError):
        booted = 0
    since = previous.get("reboot_required_since_epoch")
    noted = isinstance(since, int) and booted <= since <= now
    # A failed kernel comparison is no proof that the reboot noted before is no longer pending.
    if not details["required"] and not (noted and details.get("kernel_check") == "error"):
        return {"reboot_required_since_epoch": None, "reboot_overdue": False}
    if not noted:
        # Not noted since this boot. Later updates touch the marker again, so it is only the first estimate.
        try:
            since = min(now, max(booted, int(REBOOT_REQUIRED_FLAG.stat().st_mtime)))
        except OSError:
            since = now
    return {"reboot_required_since_epoch": since, "reboot_overdue": now - since >= REBOOT_OVERDUE_SECONDS}


APT_UPDATE_ARGS = ["-o", "APT::Update::Error-Mode=any", "update"]

STEPS = [
    {
        "id": "update_cache",
        "enabled": True,
        "argv": [APT_GET, "-o", "Dpkg::Lock::Timeout=300", *APT_UPDATE_ARGS],
    },
    {
        "id": "dist_upgrade",
        "enabled": True,
        "argv": [
            APT_GET,
            "-o",
            "Dpkg::Lock::Timeout=300",
            "-o",
            "Dpkg::Options::=--force-confold",
            "-y",
            "dist-upgrade",
        ],
    },
    {
        "id": "autoremove",
        "enabled": True,
        "argv": [APT_GET, "-o", "Dpkg::Lock::Timeout=300", "-y", "autoremove"],
    },
    {
        "id": "autoclean",
        "enabled": True,
        "argv": [APT_GET, "-o", "Dpkg::Lock::Timeout=300", "-y", "autoclean"],
    },
]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")


def epoch_now() -> int:
    return int(utc_now().timestamp())


def read_previous_state() -> dict[str, Any]:
    try:
        with STATE_FILE.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict):
            return data
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    return {}


def apply_state_file_permissions(fileno: int) -> None:
    """Stamp the monitoring-readable group and mode onto an open state fd.

    Best effort: a permission problem here must never abort an apt run, but it
    must also never be silently skipped the way ExecStartPost= is after a
    failed ExecStart=.
    """
    try:
        os.fchmod(fileno, STATE_FILE_MODE)
    except OSError:
        pass
    try:
        gid = grp.getgrnam(STATE_FILE_GROUP).gr_gid
    except KeyError:
        return
    try:
        os.fchown(fileno, -1, gid)
    except OSError:
        pass


def atomic_write_json(path: Path, payload: dict[str, Any], mtime_ns: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
            apply_state_file_permissions(handle.fileno())
            if mtime_ns is not None:
                os.utime(handle.fileno(), ns=(mtime_ns, mtime_ns))
        os.replace(tmp_name, path)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass


def base_state(previous: dict[str, Any]) -> dict[str, Any]:
    reboot_details = reboot_required_details()
    return {
        "schema_version": 1,
        "host_id": HOST_ID,
        "hostname": socket.gethostname(),
        "generated_at": iso_now(),
        "generated_epoch": epoch_now(),
        "freshness_max_age_seconds": FRESHNESS_MAX_AGE_SECONDS,
        "last_run_started_at": previous.get("last_run_started_at"),
        "last_run_started_epoch": previous.get("last_run_started_epoch"),
        "last_run_finished_at": previous.get("last_run_finished_at"),
        "last_run_finished_epoch": previous.get("last_run_finished_epoch"),
        "last_success_at": previous.get("last_success_at"),
        "last_success_epoch": previous.get("last_success_epoch"),
        "last_exit_code": previous.get("last_exit_code"),
        "last_status": previous.get("last_status", "never_run"),
        "last_error": previous.get("last_error"),
        "last_skipped_at": previous.get("last_skipped_at"),
        "last_skipped_epoch": previous.get("last_skipped_epoch"),
        "last_skipped_reason": previous.get("last_skipped_reason"),
        "reboot_required": reboot_details["required"],
        "reboot_required_details": reboot_details,
        **reboot_age(previous, reboot_details),
        "auto_reboot_enabled": AUTO_REBOOT,
        "auto_reboot_attempted": False,
        "auto_reboot_result": None,
        "steps": previous.get("steps", {}),
        "summary": {
            "last_run_ok": previous.get("last_status") == "success",
            "reboot_required": reboot_details["required"],
        },
    }


def init_state() -> int:
    with maintenance_lock(blocking=True):
        if STATE_FILE.exists():
            return 0
        state = base_state({})
        state["last_status"] = "never_run"
        state["last_error"] = "apt maintenance has not run yet"
        state["steps"] = {step["id"]: {"enabled": step["enabled"], "attempted": False} for step in STEPS}
        atomic_write_json(STATE_FILE, state)
    return 0


def update_reboot_age() -> None:
    """Bring only the reboot's age in the state up to date; the caller holds the lock.

    The file keeps its modification time: the endpoint takes it for the time
    of the last maintenance run.
    """
    state = read_previous_state()
    if not state:
        return
    age = reboot_age(state, reboot_required_details())
    if any(key not in state or state[key] != value for key, value in age.items()):
        atomic_write_json(STATE_FILE, {**state, **age}, mtime_ns=STATE_FILE.stat().st_mtime_ns)


def run_update_reboot_age() -> int:
    with maintenance_lock() as acquired:
        if not acquired:
            # Never wait: the endpoint starts after this. The lock's holder records the age itself.
            print("os-apt-maintenance lock is busy; reboot age not updated", file=sys.stderr)
            return 75
        update_reboot_age()
    return 0


def run_command(argv: list[str], timeout: int | None = None) -> dict[str, Any]:
    """Run one recorded apt step.

    ``timeout`` defaults to the full maintenance budget. The index-only refresh
    passes a much shorter one: an `apt-get update` that has not finished in
    minutes is a network or mirror problem, and inheriting the two-hour upgrade
    budget would let a daily timer sit blocked well into the next day's run.
    """
    if timeout is None:
        timeout = COMMAND_TIMEOUT
    started = time.monotonic()
    started_at = iso_now()
    result: dict[str, Any] = {
        "attempted": True,
        "started_at": started_at,
        "finished_at": None,
        "duration_seconds": None,
        "exit_code": None,
        "status": "failed",
        "stdout_tail": "",
        "stderr_tail": "",
        "error": None,
    }
    env = os.environ.copy()
    env["DEBIAN_FRONTEND"] = "noninteractive"
    tails = {"stdout_tail": b"", "stderr_tail": b""}
    try:
        with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env) as process:
            deadline = time.monotonic() + timeout
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ, "stdout_tail")
                    selector.register(process.stderr, selectors.EVENT_READ, "stderr_tail")
                    while selector.get_map():
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise subprocess.TimeoutExpired(argv, timeout)
                        for key, _ in selector.select(remaining):
                            chunk = os.read(key.fd, 65536)
                            if chunk:
                                # Four bytes suffice for any UTF-8 character.
                                tails[key.data] = (tails[key.data] + chunk)[-16000:]
                            else:
                                selector.unregister(key.fd)
                code = process.wait(timeout=max(0, deadline - time.monotonic()))
            finally:
                if process.poll() is None:
                    process.kill()
        result["exit_code"] = code
        result["status"] = "success" if code == 0 else "failed"
    except subprocess.TimeoutExpired:
        result["exit_code"] = 124
        result["error"] = f"command timed out after {timeout} seconds"
    except OSError as exc:
        result["exit_code"] = 127
        result["status"] = "failed"
        result["error"] = str(exc)
    finally:
        for name, tail in tails.items():
            output = tail.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
            result[name] = output[-4000:]
        result["finished_at"] = iso_now()
        result["duration_seconds"] = round(time.monotonic() - started, 3)
    return result


@contextmanager
def maintenance_lock(*, blocking: bool = False) -> Iterator[bool]:
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOCK_FILE.open("a", encoding="utf-8") as handle:
        flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
        try:
            fcntl.flock(handle.fileno(), flags)
        except BlockingIOError:
            if blocking:
                raise
            yield False
            return
        handle.truncate(0)
        handle.write(str(os.getpid()))
        handle.flush()
        yield True


def run_maintenance() -> int:
    with maintenance_lock() as acquired:
        if not acquired:
            print("os-apt-maintenance lock is busy; skipping maintenance", file=sys.stderr)
            return 75
        previous = read_previous_state()
        run_started_at = iso_now()
        run_started_epoch = epoch_now()
        state = base_state(previous)
        state.update(
            {
                "last_run_started_at": run_started_at,
                "last_run_started_epoch": run_started_epoch,
                "last_run_finished_at": None,
                "last_run_finished_epoch": None,
                "last_exit_code": None,
                "last_status": "running",
                "invocation_id": os.environ.get("INVOCATION_ID"),
                "last_error": None,
                "steps": {},
            }
        )
        atomic_write_json(STATE_FILE, state)

        first_error = None
        exit_code = 0
        for step in STEPS:
            step_id = step["id"]
            if not step["enabled"]:
                state["steps"][step_id] = {"enabled": False, "attempted": False, "status": "skipped"}
                atomic_write_json(STATE_FILE, state)
                continue
            result = run_command(step["argv"])
            result["enabled"] = True
            state["steps"][step_id] = result
            atomic_write_json(STATE_FILE, state)
            if result["status"] != "success":
                exit_code = int(result["exit_code"] or 1)
                first_error = result.get("error") or f"{step_id} failed with exit code {exit_code}"
                break

        reboot_details = reboot_required_details()
        reboot_required = reboot_details["required"]
        finished_at = iso_now()
        finished_epoch = epoch_now()
        status = "success" if exit_code == 0 else "failed"

        state.update(
            {
                "generated_at": finished_at,
                "generated_epoch": finished_epoch,
                "last_run_finished_at": finished_at,
                "last_run_finished_epoch": finished_epoch,
                "last_exit_code": exit_code,
                "last_status": status,
                "last_error": first_error,
                "reboot_required": reboot_required,
                "reboot_required_details": reboot_details,
                **reboot_age(state, reboot_details),
                "summary": {
                    "last_run_ok": status == "success",
                    "reboot_required": reboot_required,
                },
            }
        )
        if status == "success":
            state["last_success_at"] = finished_at
            state["last_success_epoch"] = finished_epoch

        if status == "success" and reboot_required and AUTO_REBOOT:
            state["auto_reboot_attempted"] = True
            # Shutdown may stop this unit as soon as the reboot is queued.
            atomic_write_json(STATE_FILE, state)
            reboot_result = run_command([SYSTEMCTL, "reboot"])
            state["auto_reboot_result"] = reboot_result
            if reboot_result["status"] != "success":
                state["last_status"] = "failed"
                state["summary"]["last_run_ok"] = False
                state["last_exit_code"] = int(reboot_result["exit_code"] or 1)
                state["last_error"] = reboot_result.get("error") or "automatic reboot command failed"
                exit_code = int(state["last_exit_code"])

        atomic_write_json(STATE_FILE, state)
        return exit_code


# Below TimeoutStopSec= of the unit, which also bounds how long a shutdown waits for stuck apt children.
FINALIZE_LOCK_WAIT_SECONDS = 60


def finalize_unit() -> int:
    invocation_id = os.environ.get("INVOCATION_ID")
    if not invocation_id:
        return 0

    def unfinished(state: dict[str, Any]) -> bool:
        return state.get("invocation_id") == invocation_id and state.get("last_status") == "running"

    # A lock loser or a completed run has nothing to finalize. In particular,
    # do not wait for another maintenance run to finish just to find that out.
    deadline = time.monotonic() + FINALIZE_LOCK_WAIT_SECONDS
    while unfinished(read_previous_state()):
        with maintenance_lock() as acquired:
            # A maintenance run replaces this state as soon as it has the lock, and again after each step.
            # A lock still held with the state still unfinished is an index refresh, which leaves the run's result.
            if acquired or time.monotonic() >= deadline:
                state = read_previous_state()
                if unfinished(state):
                    result = os.environ.get("SERVICE_RESULT", "unknown")
                    status = os.environ.get("EXIT_STATUS")
                    finished_at = iso_now()
                    finished_epoch = epoch_now()
                    state.update(
                        last_status="failed",
                        last_error=f"systemd unit ended before completion ({result}{', ' + status if status else ''})",
                        generated_at=finished_at,
                        generated_epoch=finished_epoch,
                        last_run_finished_at=finished_at,
                        last_run_finished_epoch=finished_epoch,
                    )
                    state["summary"]["last_run_ok"] = False
                    atomic_write_json(STATE_FILE, state)
                return 0
        # A concurrent index refresh may hold the lock without replacing state.
        time.sleep(0.25)
    return 0


def run_refresh() -> int:
    """Refresh apt indexes only, without changing a single installed package.

    This deliberately records no result in STATE_FILE, only how long a reboot
    has been pending, which has to grow between two weekly runs.
    ``last_success_at`` there means
    "a full maintenance run succeeded" and feeds the 14-day freshness check; if
    index refreshes stamped it too, that check would stay green on a host whose
    weekly upgrade run had been failing for a month. Refresh health is observed
    through the apt index age that software_live already reports, and through
    this unit's own systemd result.
    """
    with maintenance_lock() as acquired:
        if not acquired:
            print(
                "os-apt-maintenance holds the lock; skipping index refresh",
                file=sys.stderr,
            )
            return 0
        result = run_command([APT_GET, *APT_UPDATE_ARGS], timeout=REFRESH_COMMAND_TIMEOUT)
        update_reboot_age()

    if result["status"] == "success":
        print(f"apt-get update succeeded in {result['duration_seconds']}s")
        return 0

    tail = result["stderr_tail"].strip() or result["stdout_tail"].strip()
    detail = ": ".join(part for part in (result.get("error"), tail) if part)
    print(
        f"apt-get update failed (exit {result['exit_code']}): {detail}",
        file=sys.stderr,
    )
    return 1


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run apt maintenance and write state JSON")
    parser.add_argument("--init-state", action="store_true", help="Create placeholder state and exit")
    parser.add_argument(
        "--refresh-only",
        action="store_true",
        help="Run apt-get update only; do not upgrade, remove or record a result",
    )
    parser.add_argument(
        "--update-reboot-age", action="store_true", help="Record how long a reboot has been pending, without apt"
    )
    parser.add_argument("--finalize-unit", action="store_true", help="Record an unfinished systemd run as failed")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.finalize_unit:
        return finalize_unit()
    if args.init_state:
        return init_state()
    if args.update_reboot_age:
        return run_update_reboot_age()
    if args.refresh_only:
        return run_refresh()
    return run_maintenance()


if __name__ == "__main__":
    sys.exit(main())
