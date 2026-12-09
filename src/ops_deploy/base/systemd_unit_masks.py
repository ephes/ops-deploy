"""Mask systemd units that cannot work on a host (the ``systemd_unit_masks`` role).

Besides system units it keeps chosen user units (``systemctl --user``) out of
root's user manager: one drop-in per unit, ``ConditionUser=!root`` under
``/etc/systemd/user/<unit>.d/``. Every other account's user manager starts
them unchanged.
"""

from __future__ import annotations

import shlex
from io import StringIO
from pathlib import PurePosixPath
from typing import Annotated

from pydantic import Field, model_validator
from pyinfra import host
from pyinfra.api import deploy
from pyinfra.facts.server import Command
from pyinfra.operations import files, server

from ops_deploy.base._common import RoleConfig, require_systemd
from ops_deploy.base._units import ACTIVE, unit_states

# The type suffix is required: a bare name silently means ``<name>.service``,
# which makes it easy to mask something other than what was intended.
MaskedUnit = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.@:\\-]+\.[a-z]+$")]


class UnitMask(RoleConfig):
    unit: MaskedUnit
    # Documentation only: why the unit cannot work on this host.
    reason: str = ""


# One line of text: it is written into a unit file as a comment, and systemd
# splits lines on CR and NUL as well as LF.
Reason = Annotated[str, Field(pattern=r"^[^\x00-\x1f\x7f]*$")]

USER_UNIT_DIR = PurePosixPath("/etc/systemd/user")
# The drop-in's file name: the deploy owns every file of this name below
# USER_UNIT_DIR and removes the ones no longer configured.
NOT_ROOT_DROPIN = "ops-deploy-not-root.conf"


class RootExcludedUserUnit(RoleConfig):
    """A user unit root's user manager must not start (``ConditionUser=!root``)."""

    unit: MaskedUnit
    reason: Reason = ""


class SystemdUnitMasksConfig(RoleConfig):
    units: tuple[UnitMask, ...] = ()
    # Units to unmask again, so dropping a mask is reversible through the deploy.
    unmask: tuple[MaskedUnit, ...] = ()
    # Stop a unit before masking it (a masked unit keeps running until reboot).
    stop_now: bool = True
    # Clear a lingering ``failed`` state, which masking does not reset.
    reset_failed: bool = True
    # User units that every user manager except root's may start. Dropping an
    # entry removes its drop-in on the next deploy.
    root_excluded_user_units: tuple[RootExcludedUserUnit, ...] = ()

    @model_validator(mode="after")
    def _mask_and_unmask_are_disjoint(self) -> SystemdUnitMasksConfig:
        if {mask.unit for mask in self.units} & set(self.unmask):
            raise ValueError("a unit cannot be both masked and unmasked")
        return self

    @model_validator(mode="after")
    def _user_units_listed_once(self) -> SystemdUnitMasksConfig:
        names = [entry.unit for entry in self.root_excluded_user_units]
        if len(names) != len(set(names)):
            raise ValueError("a user unit is listed twice in root_excluded_user_units")
        return self


def not_root_dropin(unit: str) -> PurePosixPath:
    return USER_UNIT_DIR / f"{unit}.d" / NOT_ROOT_DROPIN


def render_not_root_dropin(entry: RootExcludedUserUnit) -> str:
    reason = f": {entry.reason}" if entry.reason else ""
    return f"# Managed by ops-deploy (systemd unit masks){reason}\n[Unit]\nConditionUser=!root\n"


def _is_masked(state: dict[str, str]) -> bool:
    return state.get("LoadState") == "masked" or state.get("UnitFileState") in {"masked", "masked-runtime"}


@deploy("systemd unit masks")
def deploy_systemd_unit_masks(cfg: SystemdUnitMasksConfig) -> None:
    require_systemd("systemd_unit_masks")
    masks = [mask.unit for mask in cfg.units]
    states = unit_states([*cfg.unmask, *masks])

    for unit in cfg.unmask:
        if _is_masked(states[unit]):
            server.shell(name=f"Unmask {unit}", commands=[f"systemctl unmask {shlex.quote(unit)}"])

    for mask in cfg.units:
        unit, state = mask.unit, states[mask.unit]
        quoted = shlex.quote(unit)
        commands = []
        # Stop first: once masked, systemd refuses to act on the unit. A stop
        # that fails does not stop the deploy (the role ignores it too).
        stopping = cfg.stop_now and state.get("ActiveState") in ACTIVE
        if stopping:
            commands.append(f"systemctl stop {quoted} || true")
        # Only a persistent mask counts: a runtime mask (/run) is gone after reboot.
        if state.get("UnitFileState") != "masked":
            commands.append(f"systemctl mask {quoted}")
        if cfg.reset_failed and state.get("ActiveState") == "failed":
            commands.append(f"systemctl reset-failed {quoted}")
        elif cfg.reset_failed and stopping:
            # It may have failed while stopping; if not, systemd has already
            # unloaded the masked unit and reset-failed says "not loaded".
            commands.append(f"systemctl reset-failed {quoted} 2>/dev/null || true")
        if commands:
            label = f"Mask {unit}" + (f" ({mask.reason})" if mask.reason else "")
            server.shell(name=label, commands=commands)

    _root_excluded_user_units(cfg.root_excluded_user_units)


def _root_excluded_user_units(entries: tuple[RootExcludedUserUnit, ...]) -> None:
    """Write a ``ConditionUser=!root`` drop-in per entry; remove this deploy's stale ones.

    User managers read unit files when they start. Root's starts with every
    root login and stops after the last one ends, so no reload is needed.
    """

    wanted = {str(not_root_dropin(entry.unit)) for entry in entries}
    pattern = shlex.quote(str(USER_UNIT_DIR)) + f"/*.d/{NOT_ROOT_DROPIN}"
    present = host.get_fact(Command, command=f"ls -1d {pattern} 2>/dev/null || true") or ""
    for stale in sorted(set(present.split()) - wanted):
        quoted = shlex.quote(stale)
        folder = shlex.quote(str(PurePosixPath(stale).parent))
        server.shell(
            name=f"Remove {stale}",
            commands=[f"rm -f {quoted}", f"rmdir --ignore-fail-on-non-empty {folder}"],
        )
    for entry in entries:
        path = not_root_dropin(entry.unit)
        files.directory(name=f"Ensure {path.parent}", path=str(path.parent), user="root", group="root", mode="0755")
        label = f"Keep {entry.unit} out of root's user manager" + (f" ({entry.reason})" if entry.reason else "")
        files.put(
            name=label,
            src=StringIO(render_not_root_dropin(entry)),
            dest=str(path),
            user="root",
            group="root",
            mode="0644",
        )
