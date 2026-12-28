"""Install the agent-run starter root-owned, with one sudoers rule for the caller."""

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

from .config import AgentRunVibeConfig

PACKAGE = "ops_deploy.services.agent_run_vibe"
VERBS = ("start", "stop", "status", "collect", "cleanup")
SUDOERS_PATH = "/private/etc/sudoers.d/agent-run-vibe"


def program_config(cfg: AgentRunVibeConfig) -> dict[str, Any]:
    """config.json next to the program (no secrets)."""
    return {
        "user": cfg.user,
        "home": str(cfg.home),
        "workspaces": str(cfg.workspaces),
        "path": cfg.path,
        "codex": str(cfg.codex),
        "caller": cfg.caller,
        "owner_home": str(cfg.caller_home),
        "state_dir": str(cfg.state_dir),
        "audit_log": str(cfg.audit_log),
        "profiles": list(cfg.profiles),
        "codex_models": list(cfg.codex_models),
        "codex_efforts": list(cfg.codex_efforts),
        "claude": str(cfg.claude),
        "claude_models": list(cfg.claude_models),
        "claude_efforts": list(cfg.claude_efforts),
        "claude_accounts": list(cfg.claude_accounts),
        "repo_owners": list(cfg.repo_owners),
        "private_repos": list(cfg.private_repos),
        "max_source_bytes": cfg.max_source_bytes,
        "git": str(cfg.git),
        "code_domains": list(cfg.code_domains),
        "max_bundle_bytes": cfg.max_bundle_bytes,
        "blocked_name_tokens": list(cfg.blocked_name_tokens),
        "forbidden_groups": list(cfg.forbidden_groups),
        "max_input_bytes": cfg.max_input_bytes,
        "max_report_bytes": cfg.max_report_bytes,
        "max_collect_bytes": cfg.max_collect_bytes,
        "max_runtime_s": cfg.max_runtime_s,
        "stop_grace_s": cfg.stop_grace_s,
        "leftover_grace_s": cfg.leftover_grace_s,
    }


def render_sudoers(cfg: AgentRunVibeConfig) -> str:
    """One rule: the caller may run the program as root with exactly one verb and no other
    argument (the attempt id and the job come on stdin). No other account, no other user to
    run as, no environment passed through."""
    commands = ", ".join(f"{cfg.program} {verb}" for verb in VERBS)
    return (
        "# Managed by ops-deploy agent_run_vibe (docs/services/agent_run_vibe.md).\n"
        "# The caller's agent-run runner starts workers as the agent account through this one program.\n"
        f"Cmnd_Alias AGENT_RUN_VIBE = {commands}\n"
        "Defaults!AGENT_RUN_VIBE env_reset, !setenv, !use_pty, !log_output\n"
        f"{cfg.caller} ALL = (root) NOPASSWD: AGENT_RUN_VIBE\n"
    )


def payload(cfg: AgentRunVibeConfig) -> dict[str, Any]:
    data: dict[str, Any] = {
        "enabled": cfg.enabled,
        "user": cfg.user,
        "caller": cfg.caller,
        "install_dir": str(cfg.install_dir),
        "program": str(cfg.program),
        "config_path": str(cfg.config_path),
        "state_dir": str(cfg.state_dir),
        "audit_log": str(cfg.audit_log),
        "sudoers_path": SUDOERS_PATH,
        "verbs": list(VERBS),
        "max_input_bytes": cfg.max_input_bytes,
        "stop_grace_s": cfg.stop_grace_s,
        "blocked_name_tokens": list(cfg.blocked_name_tokens),
    }
    if cfg.enabled:
        data["contents"] = {
            "program": files(PACKAGE).joinpath("files/agent_run_vibe.py").read_text(),
            "config": json.dumps(program_config(cfg), indent=2, sort_keys=True) + "\n",
            "sudoers": render_sudoers(cfg),
        }
    return data


def host_command(cfg: AgentRunVibeConfig, action: str) -> str:
    script = files(PACKAGE).joinpath("files/agent_run_vibe_host.py").read_bytes()
    launcher = (
        "import base64;exec(compile(base64.b64decode('"
        + base64.b64encode(script).decode()
        + "'),'<agent-run-vibe-host>','exec'))"
    )
    encoded = base64.b64encode(json.dumps(payload(cfg)).encode()).decode()
    # -I: no PYTHONPATH and no current directory on sys.path (a deploy through sudo may start
    # in a directory its login account can write).
    return shlex.join(["/usr/bin/python3", "-I", "-B", "-c", launcher, action, encoded])


@operation()
def _converge(cfg: AgentRunVibeConfig, status: str, action: str) -> Any:
    if host.get_fact(Command, command=host_command(cfg, status)) != "current":
        yield StringCommand(host_command(cfg, action))


@deploy("Deploy the agent-run starter for the agent account")
def deploy_agent_run_vibe(cfg: AgentRunVibeConfig) -> None:
    if not cfg.enabled:
        _converge(
            name="Remove the agent-run starter's sudoers rule and program",
            cfg=cfg,
            status="disabled-status",
            action="disable",
        )
        return
    _converge(
        name="Converge the agent-run starter, its config, run directory and sudoers rule",
        cfg=cfg,
        status="status",
        action="apply",
    )
    mark_read_only(
        server.shell(
            name="Verify the starter: sudoers rule, a self-check worker as the agent account, stop, refusals",
            commands=[host_command(cfg, "verify")],
        )
    )
