from typing import Any

import pytest
from pydantic import ValidationError

from ops_deploy.base import TimerSchedule, TimerSchedulesConfig, deploy_timer_schedules
from ops_deploy.base.timer_schedules import dropin_path, render_dropin
from ops_deploy.testing import run_deploy_fake
from tests import fakehost
from tests.test_base_headless_mode import SYSTEMD, units

TIMER = TimerSchedule(unit="mdcheck_start.timer", on_calendar="Sun *-*-1..7 05:00:00")
CFG = TimerSchedulesConfig(timers=(TIMER,))
PATH = "/etc/systemd/system/mdcheck_start.timer.d/ops-deploy-schedule.conf"


def host(*, load: str = "loaded", valid: bool = True, content: str | None = None) -> dict[str, Any]:
    folder = PATH.rpartition("/")[0]
    present = {**fakehost.directory(folder), **fakehost.file(PATH, content)} if content is not None else {}
    return {
        **SYSTEMD,
        **units((load, "active", "enabled")),
        "systemd-analyze calendar 'Sun *-*-1..7 05:00:00'": ["valid"] if valid else [],
        **fakehost.directory("/etc/systemd/system"),
        **present,
    }


def test_the_dropin_replaces_calendar_and_random_delay() -> None:
    assert dropin_path(TIMER) == PATH
    assert render_dropin(TIMER).splitlines()[1:] == [
        "[Timer]",
        "OnCalendar=",  # without it systemd would add the time to the packaged one
        "OnCalendar=Sun *-*-1..7 05:00:00",
        "RandomizedDelaySec=0",
    ]


def test_writes_and_reloads_without_starting_anything() -> None:
    run = run_deploy_fake(deploy_timer_schedules, CFG, responses=host())

    assert run.succeeded, run.error
    assert run.upload(PATH).decode() == render_dropin(TIMER)
    assert [command for command in run.executed_commands if "systemctl" in command] == ["systemctl daemon-reload"]


def test_converged_host_changes_nothing() -> None:
    run = run_deploy_fake(deploy_timer_schedules, CFG, responses=host(content=render_dropin(TIMER)))

    assert run.succeeded, run.error
    assert run.changed_ops == []


@pytest.mark.parametrize(
    ("state", "message"),
    [({"load": "not-found"}, "does not exist"), ({"valid": False}, "does not understand")],
)
def test_a_missing_timer_or_an_unreadable_time_is_refused(state: dict[str, Any], message: str) -> None:
    run = run_deploy_fake(deploy_timer_schedules, CFG, responses=host(**state))

    assert message in str(run.error)
    assert run.executed_commands == []


def test_config_accepts_timers_and_single_lines_only() -> None:
    with pytest.raises(ValidationError):
        TimerSchedule(unit="mdcheck_start.service", on_calendar="daily")
    with pytest.raises(ValidationError):
        TimerSchedule(unit="a.timer", on_calendar="daily\nPersistent=no")
    with pytest.raises(ValidationError):
        TimerSchedulesConfig(timers=())
    with pytest.raises(ValidationError, match="listed twice"):
        TimerSchedulesConfig(timers=(TIMER, TimerSchedule(unit=TIMER.unit, on_calendar="daily")))
