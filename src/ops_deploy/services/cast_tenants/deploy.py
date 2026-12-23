"""The host itself: shared release, ``cast-tenants`` command, agent. Runs from the controller."""

from __future__ import annotations

import shlex
from io import StringIO
from pathlib import PurePosixPath

from pyinfra import host
from pyinfra.api import deploy
from pyinfra.api.operation import OperationMeta
from pyinfra.facts.server import Command
from pyinfra.operations import apt, files, server

from ops_deploy.core.rsync import RsyncRunner, subprocess_rsync_runner
from ops_deploy.core.secrets import SecretContent, SecretValues
from ops_deploy.core.templates import render
from ops_deploy.helpers import service_rollout, systemd_unit
from ops_deploy.ops import secret_file, sync_tree
from ops_deploy.services.cast_tenants.config import CastTenantsConfig, SourceDir
from ops_deploy.services.cast_tenants.site import ETC, PACKAGE, PYTHON_STORE, RELEASES, SRV, TOOLS

COMMAND = PurePosixPath("/usr/local/sbin/cast-tenants")
AGENT = "cast-tenants-agent"
# sync_tree neither transfers nor deletes ``.ops-deploy-*``.
READY = ".ops-deploy-ready"

UV_SYNC = "/usr/local/bin/uv sync --frozen --no-dev --compile-bytecode --managed-python"
COLLECT_STATIC = (
    "env SITE_URL=http://localhost DJANGO_SECRET_KEY=unused DJANGO_READ_DOT_ENV_FILE=false "
    ".venv/bin/python manage.py collectstatic --noinput"
)


def _tree(name: str, source: SourceDir, root: PurePosixPath, *build: str, rsync: RsyncRunner) -> PurePosixPath:
    """A commit's code with its virtual environment, root's and never changed once complete."""

    path = root / source.commit
    ready = path / READY
    if host.get_fact(Command, command=f"test -e {ready} && echo ready || true") == "ready":
        return path
    files.directory(name=f"Ensure directory {path}", path=str(path), user="root", group="root", mode="0755")
    sync_tree(name=f"Sync {name}", src=source.path, dest=path, user="root", chmod="D755,F644", runner=rsync)
    steps = [f"cd {path}", f"export UV_PYTHON_INSTALL_DIR={PYTHON_STORE}", "umask 022", *build, f"touch {ready}"]
    server.shell(name=f"Build {name}", commands=[shlex.join(["sh", "-c", " && ".join(steps)])])
    return path


@deploy("Deploy cast_tenants")
def deploy_cast_tenants(
    cfg: CastTenantsConfig, secrets: SecretValues, rsync: RsyncRunner = subprocess_rsync_runner
) -> None:
    secrets.require(cfg.required_secret_keys)
    settings = cfg.settings(secrets["login_public_key"])
    apt.packages(name="Install ffmpeg", packages=["ffmpeg"])
    # Customers may enter, but not list, what holds the others' names.
    for path, mode in ((SRV, "0755"), (RELEASES, "0755"), (TOOLS, "0755"), (SRV / "sites", "0711"), (ETC, "0755")):
        files.directory(name=f"Ensure directory {path}", path=str(path), user="root", group="root", mode=mode)
    files.directory(
        name="Ensure directory for the sites' records",
        path=str(ETC / "tenants"),
        user="root",
        group="root",
        mode="0711",
    )
    _tree("cast_hosting", cfg.source, RELEASES, UV_SYNC, COLLECT_STATIC, rsync=rsync)
    tool = _tree("the site tool", cfg.tool, TOOLS, UV_SYNC, rsync=rsync)
    changed: list[OperationMeta] = [
        files.put(
            name="Write the host's settings",
            src=StringIO(settings.model_dump_json(indent=2) + "\n"),
            dest=str(ETC / "config.json"),
            user="root",
            group="root",
            mode="0644",
        ),
        secret_file(
            name="Write the agent's token",
            path=ETC / "agent-token",
            content=SecretContent(secrets["agent_token"] + "\n"),
            user="root",
            group="root",
        ),
        files.put(
            name=f"Write {COMMAND}",
            src=StringIO(f'#!/bin/sh\nexec {tool}/.venv/bin/python -m {PACKAGE} "$@"\n'),
            dest=str(COMMAND),
            user="root",
            group="root",
            mode="0755",
        ),
    ]
    unit = systemd_unit(AGENT, render(PACKAGE, "agent.service.j2", command=COMMAND))
    service_rollout(AGENT, units=[unit], restart_when=changed)
    # Last: a site that cannot be updated must not keep the agent on the old code.
    # An update that an earlier deploy did not finish is still owed.
    owed = host.get_fact(Command, command=f"if test -x {COMMAND}; then {COMMAND} stale; fi")
    settings_op, command_op = changed[0], changed[2]
    server.shell(
        name="Update the sites",
        commands=[f"{COMMAND} update"],
        _if=lambda: bool(owed) or settings_op.did_change() or command_op.did_change(),
    )
