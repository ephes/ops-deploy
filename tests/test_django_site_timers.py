"""``timers``: scheduled management commands, and the removal of timers that left the config."""

from pathlib import Path
from typing import Any

import pytest

from ops_deploy.core import ConfigValidationError
from ops_deploy.services.django_site import DbWorker, DjangoSiteConfig, ManageTimer, PostgresDb, RestoreScrub
from ops_deploy.services.django_site.deploy import restore_units, timer_files, timer_marker
from tests import fakehost
from tests.django_site_fixtures import converged, site_config, values
from tests.marina_fixtures import make_source
from tests.test_django_site import deploy

UNIT = "marina-newsletter-cleanup"
SCRIPT = f"/etc/ops-deploy/{UNIT}.sh"
SERVICE = f"/etc/systemd/system/{UNIT}.service"
TIMER = f"/etc/systemd/system/{UNIT}.timer"
CLEANUP = ManageTimer(
    unit=UNIT,
    description="newsletter cleanup",
    argv=("newsletter_cleanup",),
    on_calendar="*-*-* 04:40:00",
    randomized_delay_sec=600,
)
FREQUENT = CLEANUP.model_copy(update={"frequent": True, "on_calendar": "*:0/5", "randomized_delay_sec": 0})
FIND = "grep -H '^# django_site timer: '"
OWNED = f"{TIMER}:# django_site timer: marina"


def timed(tmp_path: Path, **changes: Any) -> DjangoSiteConfig:
    return site_config(make_source(tmp_path), **{"timers": (CLEANUP,), **changes})


def installed(cfg: DjangoSiteConfig) -> dict[str, Any]:
    script, service, timer = timer_files(cfg, CLEANUP)
    return {
        **converged(cfg, values(cfg)),
        **fakehost.directory("/etc/ops-deploy"),
        **fakehost.file(SCRIPT, script),
        **fakehost.file(SERVICE, service),
        **fakehost.file(TIMER, timer),
        **fakehost.service(f"{UNIT}.timer"),
        FIND: [OWNED],
    }


def test_the_command_runs_as_the_site_with_its_environment(tmp_path: Path) -> None:
    cfg = timed(tmp_path, hardening=True)
    script, service, timer = timer_files(cfg, CLEANUP)

    assert "cd /home/marina/site || exit 1" in script
    assert ". /home/marina/site/.env" in script
    assert script.endswith("exec /home/marina/site/.venv/bin/python manage.py newsletter_cleanup\n")
    lines = service.splitlines()
    for line in ("Type=oneshot", "User=marina", f"ExecStart=/bin/sh {SCRIPT}", "TimeoutStartSec=900"):
        assert line in lines
    assert "Description=Marina newsletter cleanup" in lines
    assert "ProtectSystem=strict" in lines
    # Started by the timer alone, never at boot; no scrub unit without restore_scrub.
    assert "[Install]" not in lines
    assert "Requires=" not in service
    for line in (timer_marker("marina"), "OnCalendar=*-*-* 04:40:00", "RandomizedDelaySec=600", "Persistent=true"):
        assert line in timer.splitlines()


def test_a_restored_copy_is_scrubbed_before_the_command(tmp_path: Path) -> None:
    cfg = timed(
        tmp_path,
        admin=None,
        database=PostgresDb(name="marina", user="marina"),
        restore_scrub=RestoreScrub(sql="SELECT 1;"),
    )
    lines = timer_files(cfg, CLEANUP)[1].splitlines()
    units = restore_units(cfg)
    switches = "marina-restore-switch.service marina-restore-switch-back.service"

    assert "Requires=marina-restore-scrub.service" in lines
    # A run that comes due during a switch waits for it, and so does its scrub.
    assert f"After=marina-restore-scrub.service {switches}" in lines
    scrub = units["marina-restore-scrub"].splitlines()
    assert f"After=network.target postgresql.service {switches}" in scrub
    # One that is under way ends before the databases change places.
    switch = units["marina-restore-switch"]
    assert switch.index(f"systemctl stop {UNIT}.service || ") < switch.index("ExecStart=/usr/bin/psql")
    # A service that is not installed is no reason to refuse the restore.
    assert f"show -p LoadState {UNIT}.service | grep -qx LoadState=not-found" in switch
    # The way back needs nothing that could fail.
    back = units["marina-restore-switch-back"]
    assert all(line.startswith("ExecStartPre=-") for line in back.splitlines() if "ExecStartPre=" in line)


def test_a_frequent_command_runs_only_beside_the_running_site_and_does_not_scrub(tmp_path: Path) -> None:
    cfg = timed(
        tmp_path,
        admin=None,
        database=PostgresDb(name="marina", user="marina"),
        restore_scrub=RestoreScrub(sql="SELECT 1;"),
        timers=(FREQUENT,),
    )
    service = timer_files(cfg, FREQUENT)[1]
    lines = service.splitlines()

    # The web unit scrubbed when it started; a scrub per run would empty the sessions every time.
    assert "Requires=" not in service
    assert "After=marina.service" in lines
    switches = "marina-restore-switch.service marina-restore-switch-back.service"
    assert f"After=marina-restore-scrub.service {switches}" in lines
    condition = (
        "ExecCondition=+/bin/sh -c 'systemctl is-active --quiet marina.service"
        " && ! test -e /var/lib/ops-deploy/marina/.ops-deploy-pending'"
    )
    assert lines.index(condition) < lines.index(f"ExecStart=/bin/sh {SCRIPT}")
    # Tracebacks have to pass the filter that drops systemd's info lines.
    for setting in ("StandardOutput=null", "StandardError=journal", "SyslogLevel=notice", "LogLevelMax=notice"):
        assert setting in lines
    # Monitoring reads the time of the last success; a failed or skipped run leaves it alone.
    for setting in (
        f"ExecStartPost=/usr/bin/touch /run/{UNIT}/last-success",
        f"RuntimeDirectory={UNIT}",
        "RuntimeDirectoryPreserve=yes",
    ):
        assert setting in lines
    # The switch still ends a run that is under way.
    assert f"systemctl stop {UNIT}.service || " in restore_units(cfg)["marina-restore-switch"]


def test_other_commands_keep_their_unit(tmp_path: Path) -> None:
    service = timer_files(timed(tmp_path), CLEANUP)[1]
    for setting in (
        "ExecCondition=",
        "LogLevelMax=",
        "SyslogLevel=",
        "ExecStartPost=",
        "Standard",
        "After=marina.service",
    ):
        assert setting not in service


def test_the_first_deploy_starts_the_timer_and_not_the_command(tmp_path: Path) -> None:
    cfg = timed(tmp_path)
    run = deploy(cfg, values(cfg), converged(cfg, values(cfg)))

    commands = "\n".join(run.executed_commands)
    assert commands.index("systemctl daemon-reload") < commands.index(f"systemctl enable {UNIT}.timer")
    assert f"systemctl start {UNIT}.timer" in commands
    assert f"{UNIT}.service" not in commands.replace(SERVICE, "")
    assert "manage.py newsletter_cleanup" not in commands
    assert "systemctl restart marina.service" not in commands


def test_a_converged_timer_changes_nothing(tmp_path: Path) -> None:
    cfg = timed(tmp_path)
    assert not deploy(cfg, values(cfg), installed(cfg)).mutating_changed_ops


def test_a_schedule_of_seconds_can_ask_for_accuracy(tmp_path: Path) -> None:
    cfg = timed(tmp_path)
    exact = FREQUENT.model_copy(update={"on_calendar": "*:*:0/30", "accuracy_sec": 1})
    assert "AccuracySec=1" in timer_files(cfg, exact)[2].splitlines()
    assert "AccuracySec" not in timer_files(cfg, FREQUENT)[2]


def test_a_timer_can_have_several_schedules(tmp_path: Path) -> None:
    calendars = ("Mon..Fri *-*-* 08,17:00:00 Europe/Berlin", "Sat,Sun *-*-* 11:00:00 Europe/Berlin")
    timer = ManageTimer.model_validate({**CLEANUP.model_dump(), "on_calendar": calendars})
    lines = timer_files(timed(tmp_path), timer)[2].splitlines()
    assert [line for line in lines if line.startswith("OnCalendar=")] == [f"OnCalendar={c}" for c in calendars]
    for bad in ((), ("x\ny",)):
        with pytest.raises(ValueError, match=r"at least 1 item|pattern"):
            ManageTimer.model_validate({**CLEANUP.model_dump(), "on_calendar": bad})


def test_a_kept_success_survives_a_reboot_and_counts_from_the_first_deploy(tmp_path: Path) -> None:
    kept = FREQUENT.model_copy(update={"keep_success": True})
    cfg = timed(tmp_path, timers=(kept,))
    script, service, timer = timer_files(cfg, kept)
    success = f"/var/lib/ops-deploy-timers/{UNIT}/last-success"
    lines = service.splitlines()
    assert f"StateDirectory=ops-deploy-timers/{UNIT}" in lines
    assert f"ExecStartPost=/usr/bin/touch {success}" in lines
    assert "RuntimeDirectory" not in service

    first = "\n".join(deploy(cfg, values(cfg), converged(cfg, values(cfg))).executed_commands)
    # As the site's user: root would follow a link the user put there.
    assert first.index(f"runuser -u marina -- touch {success}") < first.index(f"systemctl start {UNIT}.timer")

    # A later deploy leaves the time alone.
    facts = {
        **installed(cfg),
        **fakehost.file(SCRIPT, script),
        **fakehost.file(SERVICE, service),
        **fakehost.file(TIMER, timer),
        f"test -e {success}": ["present"],
    }
    assert not deploy(cfg, values(cfg), facts).mutating_changed_ops

    # A timer that is off counts nothing.
    off = timed(tmp_path, timers=(kept.model_copy(update={"enabled": False}),))
    assert success not in "\n".join(deploy(off, values(off), converged(off, values(off))).executed_commands)

    with pytest.raises(ValueError, match="keep_success needs frequent"):
        ManageTimer.model_validate({**CLEANUP.model_dump(), "keep_success": True})


def test_a_timer_that_is_off_is_installed_and_stopped(tmp_path: Path) -> None:
    cfg = timed(tmp_path, timers=(CLEANUP.model_copy(update={"enabled": False}),))
    first = "\n".join(deploy(cfg, values(cfg), converged(cfg, values(cfg))).executed_commands)
    assert TIMER in first
    assert "systemctl daemon-reload" in first
    assert f"systemctl start {UNIT}" not in first
    assert f"systemctl enable {UNIT}" not in first

    # Switched off later: the running timer stops and does not come back at boot.
    old = {**installed(cfg), **fakehost.file(SCRIPT, "old")}
    off = "\n".join(deploy(cfg, values(cfg), old).executed_commands)
    assert off.index(f"systemctl stop {UNIT}.timer") < off.index(SCRIPT)
    assert f"systemctl disable {UNIT}.timer" in off

    stopped = {**installed(cfg), **fakehost.service(f"{UNIT}.timer", running=False, enabled=False)}
    assert not deploy(cfg, values(cfg), stopped).mutating_changed_ops


def test_a_new_schedule_reloads_and_restarts_the_timer(tmp_path: Path) -> None:
    cfg = timed(tmp_path)
    run = deploy(cfg, values(cfg), {**installed(cfg), **fakehost.file(TIMER, "old")})

    commands = "\n".join(run.executed_commands)
    assert commands.index("systemctl daemon-reload") < commands.index(f"systemctl restart {UNIT}.timer")


def test_an_interrupted_rollout_is_finished(tmp_path: Path) -> None:
    cfg = timed(tmp_path)
    marker = f".ops-deploy-restart-{UNIT}"
    run = deploy(cfg, values(cfg), {**installed(cfg), "grep -x -e .ops-deploy-pending": [marker]})

    commands = "\n".join(run.executed_commands)
    assert commands.index("systemctl daemon-reload") < commands.index(f"systemctl restart {UNIT}.timer")
    assert f"/var/lib/ops-deploy/marina/{marker}" in commands[commands.rindex("rm -f ") :]


def test_a_timer_that_left_the_config_is_removed(tmp_path: Path) -> None:
    before = timed(tmp_path)
    cfg = before.model_copy(update={"timers": ()})
    run = deploy(cfg, values(cfg), installed(before))

    commands = run.executed_commands
    order = [
        next(i for i, command in enumerate(commands) if wanted in command)
        for wanted in (
            f"systemctl disable --now {UNIT}.timer",
            f"systemctl clean --what=state {UNIT}.timer",
            f"systemctl stop {UNIT}.service",
            # Also when the timer kept its success only in an earlier config.
            f"rm -rf /var/lib/ops-deploy-timers/{UNIT}",
            f"rm -f {SERVICE} {SCRIPT}",
            f"rm -f {TIMER}",
        )
    ]
    assert order == sorted(order)
    assert any("systemctl daemon-reload" in command for command in commands[order[-1] :])


def test_a_worker_may_take_over_the_name_of_a_retired_timer(tmp_path: Path) -> None:
    before = timed(tmp_path)
    cfg = timed(tmp_path, timers=(), workers=(DbWorker(unit=UNIT),))
    run = deploy(cfg, values(cfg), installed(before))

    commands = "\n".join(run.executed_commands)
    assert commands.index(f"rm -f {TIMER}") < commands.index(f"systemctl enable {UNIT}.service")


def test_the_timer_of_another_site_is_left_alone(tmp_path: Path) -> None:
    cfg = timed(tmp_path)
    facts = {**converged(cfg, values(cfg)), FIND: [f"{TIMER}:# django_site timer: heis"]}
    with pytest.raises(ValueError, match="belongs to the site heis"):
        deploy(cfg, values(cfg), facts)

    worker = timed(tmp_path, timers=(), workers=(DbWorker(unit=UNIT),))
    with pytest.raises(ValueError, match="belongs to the site heis"):
        deploy(worker, values(worker), facts)

    without = timed(tmp_path, timers=())
    assert not deploy(without, values(without), facts).mutating_changed_ops


def test_a_timer_file_with_an_unexpected_name_stops_the_deploy(tmp_path: Path) -> None:
    cfg = timed(tmp_path, timers=())
    with pytest.raises(ValueError, match="unexpected name"):
        deploy(
            cfg,
            values(cfg),
            {**converged(cfg, values(cfg)), FIND: ["/etc/systemd/system/a;b.timer:# django_site timer: marina"]},
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"timers": (CLEANUP, CLEANUP)},
        {"workers": (DbWorker(unit=UNIT),)},
        {"timers": (CLEANUP.model_copy(update={"unit": "marina"}),)},
    ],
)
def test_timer_units_must_be_unique(tmp_path: Path, changes: dict[str, Any]) -> None:
    with pytest.raises(ConfigValidationError, match="must differ"):
        timed(tmp_path, **changes)


@pytest.mark.parametrize("field", ["unit", "on_calendar", "argv", "description"])
def test_a_value_that_would_leave_its_line_is_refused(field: str) -> None:
    bad: Any = ("x\ny",) if field == "argv" else "x\ny"
    with pytest.raises(ValueError, match="pattern"):
        ManageTimer.model_validate({**CLEANUP.model_dump(), field: bad})
