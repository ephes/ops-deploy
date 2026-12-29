"""A fixed time for a packaged systemd timer.

Distributions spread their timers over hours (``RandomizedDelaySec=``): the
monthly RAID check of ``mdadm`` may start at any time of a day. A drop-in
replaces all triggers of the timer (an empty ``OnCalendar=`` also clears
``OnBootSec=`` and the like) and switches that delay off. Nothing is started:
``daemon-reload`` makes systemd work out the next run.
"""

from __future__ import annotations

import shlex
from io import StringIO
from typing import Annotated

from pydantic import Field, model_validator
from pyinfra.api import DeployError, deploy
from pyinfra.operations import files, systemd
from pyinfra.operations.util import any_changed

from ops_deploy.base._common import RoleConfig, output, require_systemd
from ops_deploy.base._units import unit_states

DROPIN = "ops-deploy-schedule.conf"


class TimerSchedule(RoleConfig):
    unit: Annotated[str, Field(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.@-]*\.timer$")]
    # ``OnCalendar=``, e.g. ``Sun *-*-1..7 05:00:00`` (the first Sunday of a month).
    on_calendar: Annotated[str, Field(pattern=r"^[A-Za-z0-9*:.,/~ -]+$")]


class TimerSchedulesConfig(RoleConfig):
    timers: tuple[TimerSchedule, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _one_time_per_timer(self) -> TimerSchedulesConfig:
        if len({timer.unit for timer in self.timers}) != len(self.timers):
            raise ValueError("a timer is listed twice")
        return self


def dropin_path(timer: TimerSchedule) -> str:
    return f"/etc/systemd/system/{timer.unit}.d/{DROPIN}"


def render_dropin(timer: TimerSchedule) -> str:
    return (
        "# Managed by ops-deploy (base.timer_schedules). Local changes are overwritten.\n"
        f"[Timer]\nOnCalendar=\nOnCalendar={timer.on_calendar}\nRandomizedDelaySec=0\n"
    )


@deploy("Timer schedules")
def deploy_timer_schedules(cfg: TimerSchedulesConfig) -> None:
    require_systemd("timer_schedules")
    states = unit_states([timer.unit for timer in cfg.timers])
    for timer in cfg.timers:
        if states[timer.unit].get("LoadState") != "loaded":
            raise DeployError(f"timer_schedules: {timer.unit} does not exist on the host")
        # systemd ignores a calendar it cannot read, which would leave the timer without any.
        calendar = shlex.quote(timer.on_calendar)
        if output(f"systemd-analyze calendar {calendar} >/dev/null 2>&1 && echo valid").strip() != "valid":
            raise DeployError(f"timer_schedules: systemd does not understand {timer.on_calendar!r}")
    written = []
    for timer in cfg.timers:
        path = dropin_path(timer)
        folder = path.rpartition("/")[0]
        files.directory(name=f"Ensure {folder}", path=folder, user="root", group="root", mode="0755")
        written.append(
            files.put(
                name=f"Schedule {timer.unit}",
                src=StringIO(render_dropin(timer)),
                dest=path,
                user="root",
                group="root",
                mode="0644",
            )
        )
    systemd.daemon_reload(name="Reload systemd for the timer schedules", _if=any_changed(*written))
