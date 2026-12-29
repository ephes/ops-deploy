"""os_apt_maintenance: the endpoint host deploy and the Nyxmon upsert (plans and the upsert script)."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from ops_deploy.core import ConfigValidationError
from ops_deploy.core.secrets import SecretRef, SecretValues
from ops_deploy.helpers.traefik import hash_password
from ops_deploy.services.os_apt_maintenance import (
    OsAptMaintenanceConfig,
    OsAptNyxmonConfig,
    deploy_os_apt_maintenance,
    deploy_os_apt_maintenance_nyxmon,
)
from ops_deploy.services.os_apt_maintenance import deploy as module
from ops_deploy.testing import FakeRun, run_deploy_fake
from tests import fakehost
from tests.metrics_httpd_fixtures import PIN, running
from tests.processes import limit_for

VALUE = "fixture-endpoint-password"
SECRETS = SecretValues(SecretRef("secrets/fixture.yml"), {"endpoint_password": VALUE})
BIND = "100.64.0.7"
PREFIX = "Deploy os apt maintenance | "
NYX = "Upsert Nyxmon OS apt maintenance checks | "
TEMPLATES = Path(module.__file__).parent / "templates"
SCRIPT = Path(module.__file__).parent / "files" / "nyxmon_checks.py"


def config(**changes: Any) -> OsAptMaintenanceConfig:
    return OsAptMaintenanceConfig.model_validate(
        {**PIN, "auth_user": "nyxmon", "host_id": "fractal", "secrets": "secrets/fixture.yml", **changes}
    )


PATHS = {
    "os_apt_maintenance.py.j2": "/usr/local/sbin/os-apt-maintenance",
    "os-apt-maintenance.service.j2": "/etc/systemd/system/os-apt-maintenance.service",
    "os-apt-maintenance.timer.j2": "/etc/systemd/system/os-apt-maintenance.timer",
    "os-apt-maintenance-refresh.service.j2": "/etc/systemd/system/os-apt-maintenance-refresh.service",
    "os-apt-maintenance-refresh.timer.j2": "/etc/systemd/system/os-apt-maintenance-refresh.timer",
    "os-apt-maintenance-endpoint.service.j2": "/etc/systemd/system/os-apt-maintenance-endpoint.service",
}


def converged(cfg: OsAptMaintenanceConfig) -> dict[Any, Any]:
    responses: dict[Any, Any] = {
        **fakehost.UBUNTU,
        "tailscale ip --4": [BIND],
        **fakehost.accounts({"metrics": "/home/metrics"}),
        **fakehost.deb_installed("python3", "apache2-utils"),
        **fakehost.directory("/usr/local/bin"),
        **fakehost.directory("/usr/local/sbin"),
        **fakehost.directory("/etc/systemd/system"),
        **fakehost.stat("/var/lib/os-apt-maintenance", group="metrics", mode="drwxr-x---"),
        **fakehost.stat("/etc/os-apt-maintenance-endpoint", group="metrics", mode="drwxr-x---"),
        **fakehost.file("/etc/os-apt-maintenance-endpoint/htpasswd", f"nyxmon:{hash_password(VALUE)}\n"),
        **fakehost.stat("/etc/os-apt-maintenance-endpoint/htpasswd", group="metrics", mode="-rw-r-----"),
        **fakehost.stat("/var/lib/os-apt-maintenance/state.json", group="metrics", mode="-rw-r-----"),
        "if test -e /var/lib/os-apt-maintenance/state.json": ["present"],
        "reboot_overdue": ["present"],
        **fakehost.service("os-apt-maintenance-endpoint.service"),
        **running("os-apt-maintenance-endpoint"),
        **fakehost.service("os-apt-maintenance.timer"),
        **fakehost.service("os-apt-maintenance-refresh.timer"),
    }
    for template, path in PATHS.items():
        mode = "-rw-r--r--" if path.startswith("/etc/systemd/") else "-rwxr-xr-x"
        if template == "os-apt-maintenance-endpoint.service.j2":
            text = module.render_endpoint_unit(cfg, BIND)
        else:
            text = module.render_role(template, cfg, BIND)
        responses.update(fakehost.file(path, text, mode=mode))
    return responses


def run(cfg: OsAptMaintenanceConfig, responses: dict[Any, Any], urls: list[str] | None = None) -> FakeRun:
    return run_deploy_fake(
        deploy_os_apt_maintenance, cfg, SECRETS, None if urls is None else urls.append, responses=responses
    )


def changed(result: FakeRun) -> list[str]:
    return [name.removeprefix(PREFIX) for name in result.mutating_changed_ops]


def test_converged_host_changes_nothing_reloads_nothing_and_runs_no_apt() -> None:
    cfg = config()
    urls: list[str] = []
    result = run(cfg, converged(cfg), urls)

    assert result.succeeded, result.error
    assert changed(result) == []
    commands = " ".join(result.executed_commands)
    assert "daemon-reload" not in commands
    assert "--init-state" not in commands
    assert "systemctl start os-apt-maintenance.service" not in commands
    assert urls == [f"http://{BIND}:9106/.well-known/os-apt-maintenance"]


def test_disabled_role_retains_pretask_url_without_managing_host_resources() -> None:
    urls: list[str] = []
    result = run(config(enabled=False), {**fakehost.UBUNTU, "tailscale ip --4": [BIND]}, urls)

    assert result.succeeded, result.error
    assert result.ops == []
    assert urls == [f"http://{BIND}:9106/.well-known/os-apt-maintenance"]


def test_first_deploy_initializes_state_then_runs_maintenance_once() -> None:
    cfg = config()
    responses = converged(cfg)
    responses["if test -e /var/lib/os-apt-maintenance/state.json"] = ["absent"]

    names = changed(run(cfg, responses))

    init = names.index("Initialize apt maintenance state file without running apt")
    assert names[init + 1] == "Run apt maintenance once on deploy"
    assert names[init + 2] == "Ensure apt maintenance state permissions for endpoint"


def test_first_deploy_without_run_on_first_deploy_only_initializes() -> None:
    cfg = config(run_on_first_deploy=False)
    responses = converged(cfg)
    responses["if test -e /var/lib/os-apt-maintenance/state.json"] = ["absent"]

    assert "Run apt maintenance once on deploy" not in changed(run(cfg, responses))


def test_an_unknown_state_fails_instead_of_running_apt() -> None:
    cfg = config()
    responses = converged(cfg)
    responses["if test -e /var/lib/os-apt-maintenance/state.json"] = ["ops-deploy-probe-failed"]

    result = run(cfg, responses)

    assert not result.succeeded
    assert "systemctl start os-apt-maintenance.service" not in " ".join(result.executed_commands)


def test_a_state_without_the_reboot_age_gets_it_without_apt() -> None:
    cfg = config()
    responses = converged(cfg)
    responses["reboot_overdue"] = ["absent"]

    result = run(cfg, responses)

    assert changed(result) == ["Record how long a reboot has been pending"]
    commands = " ".join(result.executed_commands)
    assert "/usr/local/sbin/os-apt-maintenance --update-reboot-age" in commands
    assert "systemctl start os-apt-maintenance.service" not in commands


def test_a_changed_timer_reloads_and_restarts_only_the_timer() -> None:
    cfg = config()
    responses = converged(cfg)
    responses.update(fakehost.file(PATHS["os-apt-maintenance.timer.j2"], "old", mode="-rw-r--r--"))

    names = changed(run(cfg, responses))

    assert "Install systemd unit os-apt-maintenance.timer" in names
    assert "Reload systemd for the apt maintenance units" in names
    assert "Restart os-apt-maintenance.timer" in names
    assert "Restart os-apt-maintenance-endpoint.service" not in names


def test_a_rotated_password_rewrites_htpasswd_and_restarts_the_endpoint() -> None:
    cfg = config()
    responses = converged(cfg)
    responses.update(fakehost.file("/etc/os-apt-maintenance-endpoint/htpasswd", "nyxmon:$2y$05$wrong\n"))

    names = changed(run(cfg, responses))

    assert "Write /etc/os-apt-maintenance-endpoint/htpasswd" in names
    assert "Restart os-apt-maintenance-endpoint.service" in names
    assert "Reload systemd for the apt maintenance units" not in names


def test_refresh_off_stops_and_removes_the_refresh_units() -> None:
    cfg = config(refresh_enabled=False)
    responses = converged(cfg)
    responses["test -e /etc/systemd/system/os-apt-maintenance-refresh.timer && echo present"] = ["present"]

    names = changed(run(cfg, responses))

    assert "Stop apt index refresh timer os-apt-maintenance-refresh.timer" in names
    assert "Remove /etc/systemd/system/os-apt-maintenance-refresh.timer" in names
    assert "Reload systemd for the endpoint" in names


@pytest.mark.parametrize("active", [True, False])
def test_refresh_off_checks_loaded_timer_even_when_unit_files_are_absent(active: bool) -> None:
    cfg = config(refresh_enabled=False)
    responses = converged(cfg)
    for kind in ("service", "timer"):
        responses[f"test -e /etc/systemd/system/os-apt-maintenance-refresh.{kind} ||"] = []
    responses.update(fakehost.service("os-apt-maintenance-refresh.timer", running=active, enabled=active))

    result = run(cfg, responses)

    assert result.succeeded, result.error
    commands = " ".join(result.executed_commands)
    assert ("systemctl stop os-apt-maintenance-refresh.timer" in commands) == active
    assert ("systemctl disable os-apt-maintenance-refresh.timer" in commands) == active
    assert "apt-get" not in commands
    if not active:
        assert changed(result) == []


def test_rust_endpoint_argv_and_sandbox_fit_the_switch() -> None:
    from ops_deploy.services._metrics_httpd import problems

    endpoint = module.httpd_endpoint(config(), BIND)

    assert problems(endpoint) == []
    assert endpoint.argv[:3] == ("apt-state", "--bind", BIND)
    assert "ReadOnlyPaths=/var/lib/os-apt-maintenance/state.json" in endpoint.sandbox
    assert endpoint.ip_address_allow == ("localhost", "100.64.0.0/10")


@pytest.mark.parametrize(
    "change",
    [
        {"host_id": ""},
        {"timer_on_calendar": "Sun\nExecStart=/bin/sh"},
        {"timer_state": "restarted"},
        {"refresh_service_name": "os-apt-maintenance"},
        {"auth_user": "CHANGE_ME"},
        {"unknown": True},
    ],
)
def test_invalid_config_never_reaches_the_host(change: dict[str, Any]) -> None:
    with pytest.raises(ConfigValidationError):
        config(**change)


# -- Nyxmon --------------------------------------------------------------------------

TARGETS = [
    {"display_name": "fractal", "url": "http://100.64.0.1:9106/.well-known/os-apt-maintenance"},
    {"display_name": "staging.wersdoerfer.de", "url": "http://100.64.0.3:9106/.well-known/os-apt-maintenance"},
]


def nyxmon_config(**changes: Any) -> OsAptNyxmonConfig:
    return OsAptNyxmonConfig.model_validate({"targets": TARGETS, "secrets": "secrets/fixture.yml", **changes})


def make_db(path: Path) -> None:
    db = sqlite3.connect(path)
    db.executescript(
        "CREATE TABLE service (id INTEGER PRIMARY KEY, name TEXT);"
        "CREATE TABLE health_check (id INTEGER PRIMARY KEY, name TEXT, service_id INT, check_type TEXT, url TEXT,"
        " check_interval INT, status TEXT, next_check_time INT, processing_started_at INT, disabled INT, data TEXT);"
    )
    db.commit()
    db.close()


def apply(path: Path, cfg: OsAptNyxmonConfig) -> str:
    payload = {"db": str(path), "service": cfg.nyxmon_service, "checks": module.nyxmon_checks(cfg, VALUE)}
    out = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "apply"], input=json.dumps(payload), capture_output=True, text=True
    )
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


def probe(path: Path, cfg: OsAptNyxmonConfig) -> str:
    names = [check["name"] for check in module.nyxmon_checks(cfg, VALUE)]
    args = [sys.executable, "-I", str(SCRIPT), "probe", str(path), cfg.nyxmon_service, *names]
    return subprocess.run(args, capture_output=True, text=True, check=True).stdout


def test_upsert_then_probe_is_current_and_a_repeat_writes_nothing(tmp_path: Path) -> None:
    db = tmp_path / "db.sqlite3"
    make_db(db)
    cfg = nyxmon_config()

    assert not module.nyxmon_current(probe(db, cfg), module.nyxmon_checks(cfg, VALUE))
    assert apply(db, cfg) == "changed=true"
    assert module.nyxmon_current(probe(db, cfg), module.nyxmon_checks(cfg, VALUE))
    assert apply(db, cfg) == "changed=false"
    rows = sqlite3.connect(db).execute("select name, status, disabled, next_check_time from health_check").fetchall()
    assert rows == [
        ("OS apt maintenance (fractal)", "idle", 0, 0),
        ("OS apt maintenance (staging.wersdoerfer.de)", "idle", 0, 0),
    ]


def test_disabled_is_not_compared_and_an_update_keeps_the_status(tmp_path: Path) -> None:
    """The playbook's semantics (D7): a manually disabled, current check stays disabled."""

    db = tmp_path / "db.sqlite3"
    make_db(db)
    cfg = nyxmon_config()
    apply(db, cfg)
    conn = sqlite3.connect(db)
    conn.execute("update health_check set disabled = 1, status = 'warning', next_check_time = 99")
    conn.commit()

    assert module.nyxmon_current(probe(db, cfg), module.nyxmon_checks(cfg, VALUE))
    assert apply(db, cfg) == "changed=false"
    # A real change re-enables it, but keeps status and schedule.
    moved = nyxmon_config(targets=[{**TARGETS[0], "url": "http://100.64.0.9:9106/x"}, TARGETS[1]])
    assert not module.nyxmon_current(probe(db, moved), module.nyxmon_checks(moved, VALUE))
    assert apply(db, moved) == "changed=true"
    row = conn.execute("select disabled, status, next_check_time from health_check where name like '%fractal%'")
    assert row.fetchone() == (0, "warning", 99)


def test_the_payload_is_the_playbooks() -> None:
    check = module.nyxmon_checks(nyxmon_config(), VALUE)[0]

    assert check["name"] == "OS apt maintenance (fractal)"
    assert check["data"]["timeout"] == 10.0
    assert check["data"]["retry_delay"] == 2.0
    assert check["data"]["auth"] == {"username": "nyxmon", "password": VALUE}
    assert [c["path"] for c in check["data"]["checks"]] == [
        "$.summary.last_run_ok",
        "$.summary.last_success_fresh",
        "$.meta.state_file_fresh",
        "$.summary.overall_ok",
        "$.reboot_overdue",
    ]


def nyxmon_run(found: list[str] | None, exists: str = "present") -> FakeRun:
    responses: dict[Any, Any] = {
        **fakehost.LINUX,
        "if test -e /home/nyxmon/site/db.sqlite3": [exists],
    }
    if found is not None:
        responses[" probe /home/nyxmon/site/db.sqlite3"] = found
    return run_deploy_fake(deploy_os_apt_maintenance_nyxmon, nyxmon_config(), SECRETS, responses=responses)


def current_lines() -> list[str]:
    cfg = nyxmon_config()
    lines = ["service present"]
    for check in module.nyxmon_checks(cfg, VALUE):
        state = json.dumps(
            [check["check_type"], check["url"], check["check_interval"], json.dumps(check["data"], sort_keys=True)]
        )
        lines.append(
            f"check {hashlib.sha256(check['name'].encode()).hexdigest()} {hashlib.sha256(state.encode()).hexdigest()}"
        )
    return lines


def test_a_current_database_is_not_written_and_the_password_stays_off_the_probe() -> None:
    result = nyxmon_run(current_lines())

    assert result.succeeded, result.error
    assert result.mutating_changed_ops == []
    assert not any(VALUE in command for command in result.executed_commands)


def test_a_stale_database_is_upserted_with_the_payload_on_stdin_only() -> None:
    lines = current_lines()
    lines[1] = lines[1].rsplit(" ", 1)[0] + " absent"

    result = nyxmon_run(lines)

    assert [n.removeprefix(NYX) for n in result.mutating_changed_ops] == [
        "Upsert Nyxmon OS apt maintenance json-metrics checks"
    ]
    assert not any(VALUE in command for command in result.executed_commands)
    assert any(VALUE in stdin for _, stdin in result.stdin)


def test_no_database_skips_the_upsert() -> None:
    result = nyxmon_run(None, exists="absent")

    assert result.succeeded
    assert result.mutating_changed_ops == []


@pytest.mark.parametrize(
    ("older", "newer", "flavour"),
    [
        ("6.12.107+deb13", "6.12.113+deb13", "cloud-amd64"),
        ("6.1.0-9", "6.1.0-10", "amd64"),
        ("6.8.0-99", "6.8.0-100", "generic"),
        ("7.2.9-2", "7.2.11-3", "t2-noble"),
    ],
)
def test_weekly_reboot_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, older: str, newer: str, flavour: str
) -> None:
    script = module.render_role("os_apt_maintenance.py.j2", config(state_dir=str(tmp_path)), BIND)
    runner: dict[str, Any] = {"__name__": "weekly_runner"}
    exec(compile(script, "os_apt_maintenance.py", "exec"), runner)
    marker = tmp_path / "reboot-required"
    runner.update(REBOOT_REQUIRED_FLAG=marker, LOCK_FILE=tmp_path / "maintenance.lock")
    installed = (
        f"linux-image-{newer}-{flavour} install ok installed\n"
        f"linux-image-{older}-{flavour} install ok installed\n"
        f"linux-image-99.0.0-1-{flavour} deinstall ok config-files\n"
        f"linux-image-{flavour} install ok installed\n"
    )
    query = Mock(return_value=subprocess.CompletedProcess([], 0, stdout=installed))
    runner["subprocess"] = SimpleNamespace(run=query, SubprocessError=subprocess.SubprocessError)
    runner["run_command"] = Mock(return_value={"status": "success", "exit_code": 0})
    monkeypatch.setattr(sys, "argv", ["os-apt-maintenance"])
    for version, flag, reasons in [
        (older, False, ["stale_kernel"]),
        (newer, False, []),
        (newer, True, ["reboot_required_flag"]),
    ]:
        release = f"{version}-{flavour}"
        monkeypatch.setattr(os, "uname", lambda release=release: SimpleNamespace(release=release))
        if flag:
            marker.touch()
        query.reset_mock()
        assert runner["main"]() == 0
        state = json.loads((tmp_path / "state.json").read_text())
        details = state["reboot_required_details"]
        assert details["kernel_check"] == "compared"
        assert details["reasons"] == reasons
        assert details["flag_present"] is flag
        assert state["reboot_required"] is details["required"] is state["summary"]["reboot_required"] is bool(reasons)
        if version == older:
            assert (details["running_kernel"], details["running_kernel_version"]) == (release, older)
            assert details["newest_installed_kernel"] == newer
        assert state["auto_reboot_attempted"] is False
        # One observation for the running snapshot, one after the APT steps.
        assert query.call_count == 2


def test_a_pending_reboot_is_overdue_after_two_weeks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = module.render_role("os_apt_maintenance.py.j2", config(state_dir=str(tmp_path)), BIND)
    runner: dict[str, Any] = {"__name__": "weekly_runner"}
    exec(compile(script, "os_apt_maintenance.py", "exec"), runner)
    marker, uptime, state_file = tmp_path / "reboot-required", tmp_path / "uptime", tmp_path / "state.json"
    clock = {"now": 1_800_000_000}
    day, start = 86400, clock["now"]
    pending: dict[str, Any] = {"required": True}
    runner.update(
        REBOOT_REQUIRED_FLAG=marker,
        UPTIME=uptime,
        LOCK_FILE=tmp_path / "lock",
        epoch_now=lambda: clock["now"],
        reboot_required_details=lambda: dict(pending),
        run_command=Mock(return_value={"status": "success", "exit_code": 0, "duration_seconds": 1}),
    )

    def observe(command: str, *, day_number: int, up_days: int) -> dict[str, Any]:
        clock["now"] = start + day_number * day
        uptime.write_text(f"{up_days * day}.25 1.0\n")
        monkeypatch.setattr(sys, "argv", ["os-apt-maintenance", *command.split()])
        assert runner["main"]() == 0
        state: dict[str, Any] = json.loads(state_file.read_text())
        return state

    # A state of an older runner: the marker's time is the first estimate, and the run's own fields stay.
    state_file.write_text(json.dumps({"last_status": "success", "last_success_epoch": 5}))
    os.utime(state_file, (1000, 1000))
    marker.touch()
    os.utime(marker, (start - 3 * day, start - 3 * day))
    state = observe("--update-reboot-age", day_number=0, up_days=30)
    assert state == {
        "last_status": "success",
        "last_success_epoch": 5,
        "reboot_required_since_epoch": start - 3 * day,
        "reboot_overdue": False,
    }
    assert state_file.stat().st_mtime == 1000

    # A failed kernel comparison (the marker is gone or was never there) does not clear the age.
    pending.update(required=False, kernel_check="error")
    state = observe("--refresh-only", day_number=1, up_days=31)
    assert (state["reboot_overdue"], state["reboot_required_since_epoch"]) == (False, start - 3 * day)
    pending.update(required=True, kernel_check="compared")

    # Later updates touch the marker again; the daily refresh counts on and leaves the file's time alone.
    os.utime(marker, (start + 9 * day, start + 9 * day))
    assert observe("--refresh-only", day_number=10, up_days=40)["reboot_overdue"] is False
    assert observe("--refresh-only", day_number=11, up_days=41)["reboot_overdue"] is True
    assert state_file.stat().st_mtime == 1000
    state = observe("", day_number=12, up_days=42)
    assert (state["reboot_overdue"], state["reboot_required_since_epoch"]) == (True, start - 3 * day)

    # A busy lock is left alone: its holder records the age.
    held = state_file.read_bytes()
    with runner["maintenance_lock"]():
        monkeypatch.setattr(sys, "argv", ["os-apt-maintenance", "--update-reboot-age"])
        assert runner["main"]() == 75
    assert state_file.read_bytes() == held

    # Rebooted on day 13, and the next update wants a reboot again: a new count from the new marker.
    os.utime(marker, (start + 14 * day, start + 14 * day))
    state = observe("--update-reboot-age", day_number=15, up_days=2)
    assert (state["reboot_overdue"], state["reboot_required_since_epoch"]) == (False, start + 14 * day)

    pending.update(required=False, kernel_check="error")
    state = observe("--refresh-only", day_number=40, up_days=1)
    assert (state["reboot_overdue"], state["reboot_required_since_epoch"]) == (False, None)


def test_weekly_kernel_query_failure_and_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = module.render_role("os_apt_maintenance.py.j2", config(state_dir=tmp_path, auto_reboot=True), BIND)
    runner: dict[str, Any] = {"__name__": "weekly_runner"}
    exec(compile(script, "os_apt_maintenance.py", "exec"), runner)
    marker = tmp_path / "reboot-required"
    query = Mock()
    command = Mock(return_value={"status": "success", "exit_code": 0})
    runner.update(REBOOT_REQUIRED_FLAG=marker, LOCK_FILE=tmp_path / "lock", run_command=command)
    monkeypatch.setattr(subprocess, "run", query)
    monkeypatch.setattr(os, "uname", lambda: SimpleNamespace(release="6.1.0-10-amd64"))

    for observation, flag, expected in [
        (subprocess.TimeoutExpired("dpkg-query", 60), False, "error"),
        (subprocess.TimeoutExpired("dpkg-query", 60), True, "error"),
        (subprocess.CompletedProcess(["dpkg-query"], 2, stderr="X" * 2000 + "invalid database"), False, "error"),
        (subprocess.CompletedProcess(["dpkg-query"], 1), False, "no-dpkg-kernels"),
        (
            subprocess.CompletedProcess(["dpkg-query"], 0, "linux-image-6.1.0-10-amd64 install ok installed"),
            False,
            "compared",
        ),
    ]:
        query.side_effect = observation if isinstance(observation, Exception) else None
        query.return_value = observation
        if flag:
            marker.touch()
        else:
            marker.unlink(missing_ok=True)
        command.reset_mock()
        assert runner["run_maintenance"]() == 0
        state = json.loads((tmp_path / "state.json").read_bytes())
        details = state["reboot_required_details"]
        assert details["kernel_check"] == expected
        if expected == "error":
            error = details["kernel_check_error"]
            assert "dpkg-query" in error
            if isinstance(observation, subprocess.CompletedProcess):
                assert error.endswith("invalid database")
                assert "X" * 1000 not in error
        else:
            assert "kernel_check_error" not in details
        assert state["reboot_required"] is details["required"] is state["auto_reboot_attempted"] is flag
        assert details["reasons"] == (["reboot_required_flag"] if flag else [])
        assert any(call.args[0] == [runner["SYSTEMCTL"], "reboot"] for call in command.call_args_list) is flag


def test_partial_index_download_and_retry(tmp_path: Path) -> None:
    apt = tmp_path / "apt-get"
    apt.write_text(
        """#!/bin/sh
for action do :; done
echo "$action" >> calls
case " $* " in
    *" -o APT::Update::Error-Mode=any "*)
        if [ "$action" = update ] && [ -f outage ]; then
            echo "mirror unavailable" >&2
            exit 100
        fi
        ;;
esac
exit 0
"""
    )
    apt.chmod(0o700)
    runner = tmp_path / "runner.py"
    state = tmp_path / "state.json"
    cfg = config(apt_get_path=apt, state_dir=tmp_path, lock_file=tmp_path / "lock")
    runner.write_text(module.render_role("os_apt_maintenance.py.j2", cfg, BIND))

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, runner, *args], cwd=tmp_path, capture_output=True, text=True, timeout=15)

    calls = tmp_path / "calls"
    outage = tmp_path / "outage"
    outage.touch()
    previous = {"last_success_at": "2026-01-01T00:00:00Z", "last_success_epoch": 1767225600}
    state.write_text(json.dumps(previous))
    assert run().returncode == 100
    failed = json.loads(state.read_bytes())
    assert failed["last_status"] == "failed"
    assert failed["steps"]["update_cache"]["exit_code"] == 100
    assert failed["steps"]["update_cache"]["stderr_tail"].strip() == "mirror unavailable"
    assert all(failed[k] == v for k, v in previous.items())
    assert calls.read_text().splitlines() == ["update"]

    weekly_state = state.read_bytes()
    refresh = run("--refresh-only")
    assert refresh.returncode == 1
    assert "mirror unavailable" in refresh.stderr
    assert state.read_bytes() == weekly_state

    outage.unlink()
    assert run("--refresh-only").returncode == 0
    assert state.read_bytes() == weekly_state
    assert run().returncode == 0
    recovered = json.loads(state.read_bytes())
    assert recovered["last_success_at"] == recovered["last_run_finished_at"]
    assert recovered["last_status"] == "success"
    assert calls.read_text().splitlines() == ["update"] * 4 + ["dist-upgrade", "autoremove", "autoclean"]

    outage.touch()
    calls.unlink()
    runner.write_text(
        module.render_role("os_apt_maintenance.py.j2", cfg.model_copy(update={"update_cache": False}), BIND)
    )
    assert run().returncode == 0
    assert json.loads(state.read_bytes())["steps"]["update_cache"]["status"] == "skipped"
    assert calls.read_text().splitlines() == ["dist-upgrade", "autoremove", "autoclean"]


@pytest.mark.parametrize("exit_code", [23, 124])
def test_weekly_run_records_noisy_step(tmp_path: Path, exit_code: int) -> None:
    apt = tmp_path / "apt"
    apt.write_text(
        f"#!{sys.executable}\n"
        "import os, sys, threading, time\n"
        "def emit(fd, label):\n"
        "    for _ in range(64):\n"
        "        os.write(fd, b'x' * 8192)\n"
        "    os.write(fd, '🌐'.encode() * 4000 + b'\\xff' + label + b'\\r\\n')\n"
        "writer = threading.Thread(target=emit, args=(2, b'stderr'))\n"
        "writer.start()\n"
        "emit(1, b'stdout')\n"
        "writer.join()\n"
        "if sys.argv[1:] == ['--measure']: raise SystemExit\n"
        + ("time.sleep(600)\n" if exit_code == 124 else "raise SystemExit(23)\n")
    )
    apt.chmod(0o755)
    # Long enough for the whole output: what the step's record keeps of it is the point here.
    timeout = limit_for([apt, "--measure"]) if exit_code == 124 else 60
    state_file = tmp_path / "state.json"
    cfg = config(
        apt_get_path=str(apt), lock_file=str(tmp_path / "lock"), state_file=str(state_file), command_timeout=timeout
    )
    runner = tmp_path / "maintenance.py"
    runner.write_text(module.render_role("os_apt_maintenance.py.j2", cfg, BIND))
    completed = subprocess.run([sys.executable, str(runner)], timeout=timeout + 60, check=False)
    assert completed.returncode == exit_code
    state = json.loads(state_file.read_text())
    assert state["last_status"] == "failed"
    assert state["last_run_finished_at"]
    assert state["last_exit_code"] == exit_code
    step = state["steps"]["update_cache"]
    assert step["exit_code"] == exit_code
    assert step["finished_at"]
    assert step["duration_seconds"] > 0
    if exit_code == 124:
        assert step["duration_seconds"] >= timeout
        assert "timed out" in state["last_error"]
    for stream in ("stdout", "stderr"):
        assert step[f"{stream}_tail"] == ("🌐" * 4000 + "�" + stream + "\n")[-4000:]


def test_refresh_timeout_logs_captured_diagnostics(tmp_path: Path) -> None:
    apt = tmp_path / "apt"
    apt.write_text(
        f"#!{sys.executable}\n"
        "import sys, time\n"
        "print('Err:1 mirror unreachable', flush=True)\n"
        "print(' ', file=sys.stderr, flush=True)\n"
        "if sys.argv[1:] == ['--measure']: raise SystemExit\n"
        "time.sleep(600)\n"
    )
    apt.chmod(0o755)
    limit = limit_for([apt, "--measure"])
    cfg = config(
        apt_get_path=str(apt), lock_file=str(tmp_path / "lock"), state_dir=str(tmp_path), refresh_command_timeout=limit
    )
    runner = tmp_path / "maintenance.py"
    runner.write_text(module.render_role("os_apt_maintenance.py.j2", cfg, BIND))
    completed = subprocess.run(
        [sys.executable, str(runner), "--refresh-only"],
        capture_output=True,
        text=True,
        timeout=limit + 60,
        check=False,
    )
    assert completed.returncode == 1
    assert "exit 124" in completed.stderr
    assert f"timed out after {limit} seconds" in completed.stderr
    assert "Err:1 mirror unreachable" in completed.stderr
