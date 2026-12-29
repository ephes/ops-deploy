"""Close leftover files and directories to the other users of a host.

For what no service deploy manages any more: the data of a removed service, the
home of a site that is kept but no longer deployed, old dumps. A service that is
still deployed sets the modes of its own files.
"""

from __future__ import annotations

import shlex

from pydantic import Field, model_validator
from pyinfra import host, logger
from pyinfra.api import DeployError, deploy
from pyinfra.operations import server

from ops_deploy.base._common import AbsolutePath, RoleConfig, output, require_linux


class PrivatePathsConfig(RoleConfig):
    # A directory closes everything below it.
    paths: tuple[AbsolutePath, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _plain_paths(self) -> PrivatePathsConfig:
        for path in self.paths:
            parts = path.split("/")[1:]
            # Two levels at least: closing /home or /etc would lock every service out.
            if len(parts) < 2 or any(part in ("", ".", "..") for part in parts):
                raise ValueError(f"{path} must be a normalized path below a top-level directory")
        if len(set(self.paths)) != len(self.paths):
            raise ValueError("a path is listed twice")
        return self


def close_command(path: str) -> str:
    """Take the access of others away, with the user and group ID of ``path``.

    Not as root: the owner may be a service that could put a link to a system
    directory in its place, and ``chmod`` follows links. For the same reason a
    path that leads elsewhere through a link is refused right here. Numeric IDs,
    because the account of a removed service may be gone.
    """

    quoted = shlex.quote(path)
    return (
        f'test "$(realpath {quoted})" = {quoted} && ids=$(stat -c "--reuid=%u --regid=%g" {quoted}) && '
        f"cd / && setpriv $ids --clear-groups chmod o= {quoted}"
    )


@deploy("Private paths")
def deploy_private_paths(cfg: PrivatePathsConfig) -> None:
    require_linux("private_paths")
    states = {path: output(f"stat -c '%a %F' {shlex.quote(path)}").strip() for path in cfg.paths}
    for path, state in states.items():
        if state and output(f"realpath {shlex.quote(path)}").strip() != path:
            raise DeployError(f"private_paths: {path} is or contains a symbolic link")
    for path, state in states.items():
        if not state:
            logger.warning(f"{host.name}: {path} does not exist; nothing to close")
        elif int(state.split()[0], 8) & 0o007:
            server.shell(name=f"Close {path} to other users", commands=[close_command(path)])
