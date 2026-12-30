"""The daily cleanup of a target's backups beside its runner (cast-tenants).

A backup account cannot delete. What has to go is deleted with the ``mc`` alias of
Echoport's retention, by the user who has it: this adds no account and no right.
``files/cast_tenants_cleanup/cleanup.py`` is the script; it and the runner hold one
lock file, which every user may open and only root may change.
"""

from __future__ import annotations

import json
from importlib.resources import files as package_files
from io import StringIO
from typing import Annotated

from pydantic import Field, model_validator
from pyinfra.operations import files

from ops_deploy.base._common import RoleConfig
from ops_deploy.helpers.systemd import service_rollout, systemd_unit
from ops_deploy.services._echoport_runner.access import Alias, PlainPath, User

PACKAGE = "ops_deploy.services._echoport_runner"
SCRIPT, SETTINGS, LOCK = "cleanup.py", "cleanup.json", "lock"


class CleanupTimer(RoleConfig):
    """When and with whose access the cleanup runs, and for how long backups are kept."""

    unit: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]*$")]
    # Echoport's user and the alias of its retention, which may delete in the bucket.
    user: User
    home: PlainPath
    alias: Alias
    # The target's ``retention_days``.
    keep_days: Annotated[int, Field(ge=1)]
    # After Echoport's own cleanup, in the time zone of the host.
    at: Annotated[str, Field(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")]
    # Other targets with data of the same customers: what is too old there is reported, never deleted.
    watch: tuple[Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")], ...] = ()

    @model_validator(mode="after")
    def _not_root(self) -> CleanupTimer:
        if self.user == "root":
            raise ValueError("the cleanup runs as Echoport's user, not as root")
        return self


def lock_path(folder: str) -> str:
    return f"{folder}/{LOCK}"


def cleanup_settings(cfg: CleanupTimer, *, folder: str, mc: str, bucket: str, target: str) -> str:
    settings = {
        "alias": cfg.alias,
        "bucket": bucket,
        "keep_days": cfg.keep_days,
        "lock": lock_path(folder),
        "mc": mc,
        "target": target,
        "watch": list(cfg.watch),
    }
    return json.dumps(settings, indent=2, sort_keys=True) + "\n"


def service_unit(cfg: CleanupTimer, *, folder: str) -> str:
    return f"""\
[Unit]
Description=Delete the media of erased podcast sites and failed backups from the backups
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User={cfg.user}
Environment=HOME={cfg.home} PYTHONUNBUFFERED=1
ExecStart=/usr/bin/python3 {folder}/{SCRIPT}
# The script waits an hour at most for a backup, and then has 15 minutes.
TimeoutStartSec=80min
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths={cfg.home}/.mc
"""


def timer_unit(cfg: CleanupTimer) -> str:
    return f"""\
[Unit]
Description=Daily run of {cfg.unit}.service

[Timer]
OnCalendar=*-*-* {cfg.at}:00
Persistent=true

[Install]
WantedBy=timers.target
"""


def install_lock(folder: str) -> None:
    """Before the runner that needs it: a backup may start at any moment."""

    files.directory(name=f"Ensure directory {folder}", path=folder, user="root", group="root", mode="0755")
    files.file(
        name=f"Ensure the lock of the backups {lock_path(folder)}",
        path=lock_path(folder),
        user="root",
        group="root",
        mode="0644",
        create_remote_dir=False,
    )


def install_cleanup(cfg: CleanupTimer, *, folder: str, mc: str, bucket: str, target: str) -> None:
    """The script, its settings and the timer (call inside a deploy); the runner's directory is there."""

    script = package_files(PACKAGE).joinpath("files", "cast_tenants_cleanup", SCRIPT).read_text()
    settings = cleanup_settings(cfg, folder=folder, mc=mc, bucket=bucket, target=target)
    for name, text, mode in ((SCRIPT, script, "0755"), (SETTINGS, settings, "0644")):
        files.put(
            name=f"Install {folder}/{name}",
            src=StringIO(text),
            dest=f"{folder}/{name}",
            user="root",
            group="root",
            mode=mode,
            create_remote_dir=False,
        )
    units = [
        systemd_unit(f"{cfg.unit}.service", service_unit(cfg, folder=folder)),
        systemd_unit(f"{cfg.unit}.timer", timer_unit(cfg)),
    ]
    service_rollout(f"{cfg.unit}.timer", units=units)


__all__ = [
    "CleanupTimer",
    "cleanup_settings",
    "install_cleanup",
    "install_lock",
    "lock_path",
    "service_unit",
    "timer_unit",
]
