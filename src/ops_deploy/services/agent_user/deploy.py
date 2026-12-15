"""Converge the agent account on macOS and prove it cannot read the owner's files."""

from __future__ import annotations

import base64
import json
import shlex
from importlib.resources import files
from typing import Any

from pyinfra import host
from pyinfra.api import StringCommand, deploy, operation
from pyinfra.facts.server import Command
from pyinfra.operations import server

from ops_deploy.helpers import mark_read_only

from .config import AgentUserConfig

PACKAGE = "ops_deploy.services.agent_user"


def seed_files(cfg: AgentUserConfig) -> dict[str, str]:
    """Files created in the agent's home only when missing (never overwritten)."""
    seeds = {
        ".zshrc": (
            "# Created once by ops-deploy agent_user; yours to edit.\n"
            "umask 077\n"
            f"export PATH={shlex.quote(cfg.path or '')}\n"
            "export HOMEBREW_NO_AUTO_UPDATE=1\n"
        ),
        ".zprofile": "# Created once by ops-deploy agent_user.\numask 077\n",
        # Codex keeps its login in a file: this account has no usable keychain.
        ".codex/config.toml": '# Created once by ops-deploy agent_user.\ncli_auth_credentials_store = "file"\n',
    }
    if cfg.git_name and cfg.git_email:
        seeds[".gitconfig"] = (
            "# Created once by ops-deploy agent_user.\n"
            f"[user]\n\tname = {json.dumps(cfg.git_name, ensure_ascii=False)}\n"
            f"\temail = {json.dumps(cfg.git_email, ensure_ascii=False)}\n"
            "[init]\n\tdefaultBranch = main\n"
        )
    return seeds


def payload(cfg: AgentUserConfig) -> dict[str, Any]:
    data = cfg.model_dump(mode="json")
    data["seeds"] = seed_files(cfg)
    data["check_source"] = files(PACKAGE).joinpath("files/isolation_check.py").read_text()
    return data


def host_command(cfg: AgentUserConfig, action: str) -> str:
    script = files(PACKAGE).joinpath("files/agent_user_host.py").read_bytes()
    launcher = (
        "import base64;exec(compile(base64.b64decode('"
        + base64.b64encode(script).decode()
        + "'),'<agent-user-host>','exec'))"
    )
    encoded = base64.b64encode(json.dumps(payload(cfg)).encode()).decode()
    return shlex.join(["/usr/bin/python3", "-B", "-c", launcher, action, encoded])


@operation()
def _converge(cfg: AgentUserConfig) -> Any:
    if host.get_fact(Command, command=host_command(cfg, "status")) != "current":
        yield StringCommand(host_command(cfg, "apply"))


@deploy("Deploy the macOS agent user")
def deploy_agent_user(cfg: AgentUserConfig) -> None:
    if not cfg.enabled:
        return
    _converge(name="Converge agent account, home, owner permissions and isolation check", cfg=cfg)
    mark_read_only(
        server.shell(
            name="Verify the agent account cannot reach the owner's files (in its launchd context)",
            commands=[host_command(cfg, "verify")],
        )
    )
