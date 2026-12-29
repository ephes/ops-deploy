"""Close leftover files and directories to the other users of a host.

For what no service deploy manages any more: the data of a removed service, the
home of a site that is kept but no longer deployed, old dumps. A service that is
still deployed sets the modes of its own files.
"""

from __future__ import annotations

import shlex

from pydantic import model_validator
from pyinfra import host, logger
from pyinfra.api import DeployError, deploy
from pyinfra.operations import server

from ops_deploy.base._common import AbsolutePath, RoleConfig, output, require_linux


class PrivatePathsConfig(RoleConfig):
    # Closed to others; a directory closes everything below it.
    paths: tuple[AbsolutePath, ...] = ()
    # Closed to the group as well, and so is everything below (0700 and 0600).
    owner_only_paths: tuple[AbsolutePath, ...] = ()

    @model_validator(mode="after")
    def _plain_paths(self) -> PrivatePathsConfig:
        listed = (*self.paths, *self.owner_only_paths)
        if not listed:
            raise ValueError("no path is listed")
        for path in listed:
            parts = path.split("/")[1:]
            # Two levels at least: closing /home or /etc would lock every service out.
            if len(parts) < 2 or any(part in ("", ".", "..") for part in parts):
                raise ValueError(f"{path} must be a normalized path below a top-level directory")
        if len(set(listed)) != len(listed):
            raise ValueError("a path is listed twice")
        return self


def close_command(path: str, *, owner_only: bool = False) -> str:
    """Take the access of others away, with the user and group ID of ``path``.

    ``owner_only``: the group's access too, and of everything below as well
    (``chmod -R`` does not follow the links it meets there).

    Not as root: the owner may be a service that could put a link to a system
    directory in its place, and ``chmod`` follows links. For the same reason a
    path that leads elsewhere through a link is refused right here. Numeric IDs,
    because the account of a removed service may be gone.
    """

    quoted = shlex.quote(path)
    mode = "-R go=" if owner_only else "o="
    return (
        f'test "$(realpath {quoted})" = {quoted} && ids=$(stat -c "--reuid=%u --regid=%g" {quoted}) && '
        f"cd / && setpriv $ids --clear-groups chmod {mode} {quoted}"
    )


def foreign_command(path: str) -> str:
    """Print one entry below ``path`` that belongs to another account."""

    quoted = shlex.quote(path)
    return f'find {quoted} ! -type l ! -uid "$(stat -c %u {quoted})" -print -quit'


@deploy("Private paths")
def deploy_private_paths(cfg: PrivatePathsConfig) -> None:
    require_linux("private_paths")
    listed = (*cfg.paths, *cfg.owner_only_paths)
    states = {path: output(f"stat -c '%a %F' {shlex.quote(path)}").strip() for path in listed}
    for path, state in states.items():
        if state and output(f"realpath {shlex.quote(path)}").strip() != path:
            raise DeployError(f"private_paths: {path} is or contains a symbolic link")
        if state and path in cfg.owner_only_paths and (foreign := output(foreign_command(path)).strip()):
            # The command below acts as the owner of ``path`` and could not close it.
            raise DeployError(f"private_paths: {foreign} does not belong to the owner of {path}")
    for path, state in states.items():
        if not state:
            logger.warning(f"{host.name}: {path} does not exist; nothing to close")
        elif path in cfg.owner_only_paths:
            if output(f"find {shlex.quote(path)} ! -type l -perm /077 -print -quit").strip():
                server.shell(
                    name=f"Close {path} to everybody but its owner", commands=[close_command(path, owner_only=True)]
                )
        elif int(state.split()[0], 8) & 0o007:
            server.shell(name=f"Close {path} to other users", commands=[close_command(path)])
