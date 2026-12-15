"""Install a pinned Happy Agent release root-owned and run it as the agent account."""

from __future__ import annotations

import base64
import hashlib
import json
import plistlib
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

from .config import HappyAgentConfig

PACKAGE = "ops_deploy.services.happy_agent"
TOKEN = re.compile(r"^[A-Za-z0-9_-]{43}$")


def _toml(value: object) -> str:
    # JSON strings, arrays and booleans are valid TOML when non-ASCII stays
    # literal (JSON's surrogate-pair escapes are not valid TOML).
    # DEL is the one control character JSON leaves literal; TOML rejects it.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def render_config(cfg: HappyAgentConfig, api_token: str) -> str:
    lines = [
        "# Managed by ops-deploy happy_agent and replaced on every deploy that changes it.",
        "# Account tables here never hold a credential: happy-agent-ctl saves setup tokens",
        "# through the API into the daemon-owned ~/.happy/agent/runtime.toml.",
        "",
        "[profile]",
        f"name = {_toml(cfg.profile_name)}",
        f"email = {_toml(cfg.profile_email)}",
        "",
        "[feature.team]",
        "enabled = false",
        "",
        "[api]",
        f"token = {_toml(api_token)}",
        "",
        "[feature.tailcat]",
        f"enabled = {_toml(cfg.tailcat_enabled)}",
        f"port = {cfg.tailcat_port}",
        "",
        "[defaults]",
        f"permission_mode = {_toml(cfg.permission_mode)}",
        "",
        "[harnesses.happy]",
        f"providers = {_toml(list(cfg.happy_harness_providers))}",
        "",
        "[harnesses.claude_code]",
        "enabled = true",
        "",
        "[harnesses.codex_cli]",
        "enabled = true",
        "",
    ]
    for account in cfg.claude_accounts:
        # Isolated: without its own setup token the account must not fall back
        # to the account user's Claude login, which belongs to `claude`.
        lines += [f"[providers.{account}]", 'type = "claude"', "credential_isolation = true", ""]
    return "\n".join(lines)


def render_plist(cfg: HappyAgentConfig) -> str:
    home = str(cfg.home)
    data = {
        "Label": cfg.launchd_label,
        "ProgramArguments": [str(cfg.binary), "run"],
        "UserName": cfg.user,
        "GroupName": cfg.group,
        "WorkingDirectory": home,
        "EnvironmentVariables": {
            "HOME": home,
            "USER": cfg.user,
            "LOGNAME": cfg.user,
            "SHELL": "/bin/zsh",
            "PATH": cfg.path,
            "CODEX_HOME": f"{home}/.codex",
        },
        "Umask": 0o077,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ProcessType": "Interactive",
        "StandardOutPath": f"{cfg.log_dir}/happy-agent.log",
        "StandardErrorPath": f"{cfg.log_dir}/happy-agent.err.log",
    }
    return plistlib.dumps(data, sort_keys=True).decode()


def ctl_config(cfg: HappyAgentConfig) -> dict[str, Any]:
    return {
        "user": cfg.user,
        "group": cfg.group,
        "home": str(cfg.home),
        "binary": str(cfg.binary),
        "label": cfg.launchd_label,
        "path": cfg.path,
        "probe_paths": [str(p) for p in cfg.selftest_probe_paths],
        "connection_id": cfg.connection_id,
        "connection_name": cfg.connection_name,
        "node_name": cfg.node_name,
        "tailcat_enabled": cfg.tailcat_enabled,
        "tailcat_port": cfg.tailcat_port,
        "claude_accounts": list(cfg.claude_accounts),
    }


def payload(cfg: HappyAgentConfig, secrets: Mapping[str, str]) -> dict[str, Any]:
    data = cfg.model_dump(mode="json")
    data.update(
        binary=str(cfg.binary),
        ctl=str(cfg.ctl),
        plist_path=str(cfg.plist_path),
        connection_path=str(cfg.connection_path),
        archive_url=f"{cfg.release_base_url}/v{cfg.version}/happy-agent-{cfg.version}-{cfg.target}.tar.gz",
        archive_member=f"happy-agent-{cfg.target}",
    )
    if not cfg.enabled:
        return data
    token = secrets.get("api_token", "").strip()
    if not TOKEN.fullmatch(token):
        raise ValueError("Happy Agent API token is missing or not 43 base64url characters")
    data["contents"] = {
        "config": render_config(cfg, token),
        "plist": render_plist(cfg),
        "ctl": files(PACKAGE).joinpath("files/happy_agent_ctl.py").read_text(),
        "ctl_config": json.dumps(ctl_config(cfg), indent=2, sort_keys=True) + "\n",
    }
    return data


def host_command(data: dict[str, Any], action: str) -> str:
    public = {k: v for k, v in data.items() if k != "contents"}
    public["hashes"] = {
        key: hashlib.sha256(value.encode()).hexdigest() for key, value in data.get("contents", {}).items()
    }
    script = files(PACKAGE).joinpath("files/happy_agent_host.py").read_bytes()
    launcher = (
        "import base64;exec(compile(base64.b64decode('"
        + base64.b64encode(script).decode()
        + "'),'<happy-agent-host>','exec'))"
    )
    encoded = base64.b64encode(json.dumps(public).encode()).decode()
    return shlex.join(["/usr/bin/python3", "-B", "-c", launcher, action, encoded])


@deploy("Deploy Happy Agent for an agent account")
def deploy_happy_agent(cfg: HappyAgentConfig, secrets: Mapping[str, str]) -> None:
    data = payload(cfg, secrets)
    if not cfg.enabled:
        if host.get_fact(Command, command=host_command(data, "disabled-status")) != "current":
            server.shell(name="Unload the Happy Agent LaunchDaemon", commands=[host_command(data, "disable")])
        return
    converged = host.get_fact(Command, command=host_command(data, "status")) == "current"
    if not converged:
        secret_stdin(
            name="Converge Happy Agent binary, config, LaunchDaemon and control tool",
            command=host_command(data, "apply"),
            content=SecretContent(json.dumps(data["contents"]) + "\n"),
        )
    # Checked before the converge runs: a fresh install (no control tool or
    # daemon yet) reads as changed and gets its name once the daemon is up.
    if host.get_fact(Command, command=host_command(data, "node-status")) != "current":
        server.shell(name="Set the Happy Agent display name", commands=[host_command(data, "node-name")])
    mark_read_only(server.shell(name="Verify Happy Agent health and Tailcat", commands=[host_command(data, "verify")]))
    # After the check, which waits for the Tailcat address. The probe compares
    # with the planned id, name and port; a converge (new config, restart) may
    # change the address, so it always publishes again.
    if cfg.connection_reader is not None and (
        not converged or host.get_fact(Command, command=host_command(data, "connection-status")) != "current"
    ):
        server.shell(
            name=f"Publish the connection entry for {cfg.connection_reader}",
            commands=[host_command(data, "connection-publish")],
        )
