"""Write the managed ``[connections.<id>]`` block into the owner's happy.toml."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import shlex
from collections.abc import Mapping
from importlib.resources import files
from typing import Any

from pyinfra import host
from pyinfra.api import deploy
from pyinfra.facts.server import Command
from pyinfra.operations import server

from ops_deploy.core.secrets import SecretContent
from ops_deploy.helpers import mark_read_only
from ops_deploy.ops import secret_stdin

from .config import HappyConnectionsConfig

PACKAGE = "ops_deploy.services.happy_connections"
# The markers chezmoi's modify template of the owner's happy.toml keeps (see the docs).
BEGIN = "# BEGIN ops-deploy happy_connections"
END = "# END ops-deploy happy_connections"
TOKEN = re.compile(r"^[A-Za-z0-9_-]{20,200}$")
# Tailcat addresses are opaque printable blobs; no quote or backslash, so the
# TOML string needs no escape.
ADDRESS = re.compile(r"^[!#-\[\]-~]{1,512}$")


def _toml(value: object) -> str:
    # JSON strings are valid TOML basic strings when non-ASCII stays literal;
    # DEL is the one control character JSON leaves literal and TOML rejects.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def render_block(cfg: HappyConnectionsConfig, secrets: Mapping[str, str]) -> str:
    """The managed block, or "" when nothing is managed (disabled or no connection)."""
    if not cfg.enabled or not cfg.connections:
        return ""
    lines = [
        BEGIN,
        "# Remote Happy Agents, written by the happy_connections deploy. A deploy",
        "# rewrites this block and chezmoi keeps it; edits here do not last.",
    ]
    for connection in cfg.connections:
        address = secrets.get(f"{connection.id}_address", "").strip()
        token = secrets.get(f"{connection.id}_token", "").strip()
        if not ADDRESS.fullmatch(address):
            raise ValueError(f"connection {connection.id}: the Tailcat address is missing or malformed")
        if not TOKEN.fullmatch(token):
            raise ValueError(f"connection {connection.id}: the token is missing or malformed")
        lines += [
            "",
            f"[connections.{connection.id}]",
            f"name = {_toml(connection.name)}",
            f"address = {_toml(address)}",
            f"port = {connection.port}",
            f"token = {_toml(token)}",
        ]
    lines += ["", END]
    block = "\n".join(lines) + "\n"
    if block.count(BEGIN) != 1 or block.count(END) != 1:
        raise ValueError("a connection name or address contains a marker line's text")
    return block


def public_config(cfg: HappyConnectionsConfig, block: str) -> dict[str, Any]:
    return {
        "owner": cfg.owner,
        "home": str(cfg.home),
        "config_path": str(cfg.config_path),
        "connections": [{"id": c.id, "name": c.name} for c in cfg.connections] if cfg.enabled else [],
        "block_sha256": hashlib.sha256(block.encode()).hexdigest(),
        "health_timeout": cfg.health_timeout,
        "python": str(cfg.python),
    }


def host_command(public: dict[str, Any], action: str) -> str:
    script = files(PACKAGE).joinpath("files/happy_connections_host.py").read_bytes()
    # SOURCE stays a global of the program, so it can start itself again as the owner.
    launcher = (
        "import base64;SOURCE='"
        + base64.b64encode(script).decode()
        + "';exec(compile(base64.b64decode(SOURCE),'<happy-connections-host>','exec'))"
    )
    encoded = base64.b64encode(json.dumps(public).encode()).decode()
    return shlex.join(["/usr/bin/python3", "-B", "-c", launcher, action, encoded])


@deploy("Register remote Happy Agents in the owner's Happy Agent")
def deploy_happy_connections(cfg: HappyConnectionsConfig, secrets: Mapping[str, str]) -> None:
    block = render_block(cfg, secrets)
    public = public_config(cfg, block)
    if host.get_fact(Command, command=host_command(public, "status")) != "current":
        secret_stdin(
            name="Write the remote connections into the owner's happy.toml",
            command=host_command(public, "apply"),
            content=SecretContent(json.dumps({"block": block}) + "\n"),
        )
    if public["connections"]:
        mark_read_only(
            server.shell(
                name="Check the remote connections through the owner's Happy Agent",
                commands=[host_command(public, "verify")],
            )
        )
