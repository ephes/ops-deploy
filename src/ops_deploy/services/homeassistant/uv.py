"""Original Home Assistant UV dependency; shared installer defaults stay unchanged."""

from __future__ import annotations

import shlex
from collections.abc import Generator
from typing import Self

from pydantic import Field, model_validator
from pyinfra import host
from pyinfra.api import operation
from pyinfra.facts.files import File, Link
from pyinfra.operations import files, server

from ops_deploy.base._common import Sha256, Version
from ops_deploy.base.uv_install import UvInstallConfig, deploy_uv_install, installed_version, release, trusted_file
from ops_deploy.helpers.checks import mark_read_only

from .planning import executing


class HomeAssistantUvConfig(UvInstallConfig):
    """Resolved include inputs; the original inert ``uv_install_user`` is absent.

    The private mapper must resolve the HA include's version/path/update/force
    variables and the generic role's owner/group/checksum variables separately.
    The include disables deprecated symlinks, so this component creates none.
    """

    version: Version = "0.13.15"
    checksums: dict[str, Sha256] = Field(
        default_factory=lambda: {
            "x86_64-unknown-linux-gnu": "0bfe1e1319fcf977189b2cae1e39de6525f9412714a580b5c6d209d03e7dceab",
            "aarch64-unknown-linux-gnu": "9c7ffc5ef480251577f6388ef1c09b5d717a61df5b23bdbd03ebf63ee9102767",
            "x86_64-apple-darwin": "75e3ab5a3697d6dcc63c1a164d22e1737b7f3d14f81ee0a139eae6727f95def5",
            "aarch64-apple-darwin": "fd5de59c5e2bb987ee79ecfc4176973a0ad0befa8a8833e2dbf09a17678a6c21",
        }
    )

    @model_validator(mode="after")
    def linux_dependency(self) -> Self:
        if self.darwin:
            raise ValueError("Home Assistant requires the Linux uv dependency")
        return self


@operation()
def _verify_uv(binary: str) -> Generator[str, None, None]:
    if not executing():
        return  # Read-only check: listed without a change in a dry run.
    yield from server.shell._inner(commands=[f"{binary} --version && {binary} --help >/dev/null"])


def install_uv(cfg: HomeAssistantUvConfig, *, manage: bool) -> bool:
    """Call at the original UV include boundary, after account/layout tasks.

    Return whether a UV installation is registered: later steps that run UV
    cannot be inspected while planning before it has run.
    """
    if not manage:
        return False
    binary_path = cfg.install_dir + "/uv"
    is_link = bool(host.get_fact(Link, path=binary_path))
    exists = is_link or bool(host.get_fact(File, path=binary_path))
    # Never run a foreign-owned, writable or non-executable uv; such a file counts as missing.
    exists = exists and (is_link or trusted_file(binary_path, cfg.owner))
    current = installed_version(binary_path) if exists and not is_link else ""
    # Match the original role before delegating installation. The shared helper
    # additionally repairs a missing uvx/broken uv even with updates disabled;
    # those repairs were not part of this role's include contract.
    # A newer uv is kept, never downgraded (as deploy_uv_install does).
    # A broken uv (no parseable version) still counts as needing the update.
    older = not current or release(current) < release(cfg.version)
    needed = not exists or is_link or cfg.force_reinstall or (cfg.update_existing and older)
    if needed:
        deploy_uv_install(cfg=cfg)
    else:
        files.directory(name=f"Ensure {cfg.install_dir}", path=cfg.install_dir, mode="0755")
    binary = shlex.quote(cfg.install_dir + "/uv")
    mark_read_only(_verify_uv(name="Verify Home Assistant UV version and functionality", binary=binary))
    return needed
