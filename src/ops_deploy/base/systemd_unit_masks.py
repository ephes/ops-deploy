"""Mask systemd units that cannot work on a host (the ``systemd_unit_masks`` role).

Besides system units it keeps chosen user units (``systemctl --user``) out of
root's user manager: one drop-in per unit, ``ConditionUser=!root`` under
``/etc/systemd/user/<unit>.d/``. Every other account's user manager starts
them unchanged. ``root_linger`` keeps root's user manager running between
logins (``loginctl enable-linger root``).
"""

from __future__ import annotations

import re
import shlex
from io import StringIO
from pathlib import PurePosixPath
from typing import Annotated

from pydantic import Field, field_validator, model_validator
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
# The drop-in's file name: the deploy owns every file of this name in a
# ``<unit>.d`` directory of USER_UNIT_DIR and removes the ones no longer configured.
NOT_ROOT_DROPIN = "ops-deploy-not-root.conf"
# logind's record of a lingering root; `loginctl show-user` fails without a session.
ROOT_LINGER_FILE = "/var/lib/systemd/linger/root"
_OWNED_DROPIN = re.compile(rf"{re.escape(str(USER_UNIT_DIR))}/(?P<unit>[^/]+)\.d/{re.escape(NOT_ROOT_DROPIN)}")


def user_unit_problem(unit: str) -> str | None:
    """Why ``unit``'s drop-in directory would not belong to that unit alone, or ``None``.

    systemd also reads ``<prefix>-.<type>.d`` for every unit whose name (the
    part before ``@`` for templates and instances) starts with ``<prefix>-``,
    so a prefix ending in ``-`` would reach other units. A leading dot would
    make the directory hidden. A template (``name@.service``) covers all its
    instances, as systemd intends.
    """

    if unit.startswith("."):
        return "a user unit may not start with a dot"
    stem = unit.rsplit(".", 1)[0]
    if stem.split("@", 1)[0].endswith("-"):
        return "a user unit whose name before '@' or the type ends in '-' is a prefix drop-in for other units"
    return None


class RootExcludedUserUnit(RoleConfig):
    """A user unit root's user manager must not start (``ConditionUser=!root``)."""

    unit: MaskedUnit
    reason: Reason = ""

    @field_validator("unit")
    @classmethod
    def _names_one_unit(cls, value: str) -> str:
        problem = user_unit_problem(value)
        if problem:
            raise ValueError(problem)
        return value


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
    # ``True``: root's user manager starts at boot and stays up between logins.
    # ``False``: it stops after the last session. ``None``: left as it is.
    root_linger: bool | None = None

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


def _is_owned(path: str) -> bool:
    match = _OWNED_DROPIN.fullmatch(path)
    if match is None:
        return False
    unit = match["unit"]
    return re.fullmatch(r"[A-Za-z0-9_.@:\\-]+\.[a-z]+", unit) is not None and user_unit_problem(unit) is None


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

    # Drop-ins first: a manager that linger starts then reads them.
    _root_excluded_user_units(cfg.root_excluded_user_units)
    _root_linger(cfg.root_linger)


def _root_linger(wanted: bool | None) -> None:
    if wanted is None:
        return
    command = f"if test -e {ROOT_LINGER_FILE}; then echo yes; else echo no; fi"
    if (host.get_fact(Command, command=command) or "").strip() == ("yes" if wanted else "no"):
        return
    verb = "enable" if wanted else "disable"
    server.shell(name=f"{verb.capitalize()} linger for root", commands=[f"loginctl {verb}-linger root"])


def _root_excluded_user_units(entries: tuple[RootExcludedUserUnit, ...]) -> None:
    """Write a ``ConditionUser=!root`` drop-in per entry; remove this deploy's stale ones.

    User managers read unit files when they start. Without linger root's starts
    with a root login and stops after the last one ends, so no reload is needed;
    a lingering one needs ``systemctl --user -M root@ daemon-reload`` (docs/base.md).
    """

    wanted = {str(not_root_dropin(entry.unit)) for entry in entries}
    # One path per line, hidden directories included. Only paths this deploy
    # can have written are removed; anything else of that name is left alone.
    directory = shlex.quote(str(USER_UNIT_DIR))
    # -H: follow the start directory if it is a symlink, as the writes do.
    listing = f"find -H {directory} -mindepth 2 -maxdepth 2 -path '*.d/{NOT_ROOT_DROPIN}' -print 2>/dev/null || true"
    present = host.get_fact(Command, command=listing) or ""
    owned = {line for line in present.splitlines() if _is_owned(line)}
    for stale in sorted(owned - wanted):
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
