"""Happy Agent for an agent account: rendered files, secret handling, host safety."""

from __future__ import annotations

import base64
import importlib.util
import json
import plistlib
import tomllib
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch

import pydantic
import pytest

from ops_deploy.services.happy_agent import HappyAgentConfig, deploy_happy_agent
from ops_deploy.services.happy_agent.deploy import host_command, payload, render_config, render_plist
from ops_deploy.testing import run_deploy_fake

ROOT = Path(__file__).resolve().parents[1]
FILES = ROOT / "src/ops_deploy/services/happy_agent/files"
TOKEN = "A" * 42 + "b"
SECRETS = {"api_token": TOKEN}


def load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"happy_agent_{name}_test", FILES / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def config(**changes: Any) -> HappyAgentConfig:
    values: dict[str, Any] = {
        "version": "2026.12.3",
        "archive_sha256": "a" * 64,
        "profile_name": "Agent Owner",
        "profile_email": "owner@example.org",
        "selftest_probe_paths": ("/Users/owner/.ssh/config",),
    }
    values.update(changes)
    return HappyAgentConfig(**values)


def test_config_is_valid_toml_without_accounts() -> None:
    parsed = tomllib.loads(render_config(config(profile_name='Ä "quoted"'), TOKEN))
    assert parsed["api"]["token"] == TOKEN
    assert parsed["profile"]["name"] == 'Ä "quoted"'
    assert parsed["feature"]["team"]["enabled"] is False
    assert parsed["feature"]["tailcat"] == {"enabled": True, "port": 24779}
    assert parsed["defaults"]["permission_mode"] == "auto"
    # Claude subscriptions only through the unmodified Claude Code harness.
    assert parsed["harnesses"]["happy"]["providers"] == ["codex"]
    # Account tables would be moved by the daemon into providers.toml.
    assert "providers" not in parsed


def test_plist_runs_the_root_owned_binary_as_the_account() -> None:
    parsed = plistlib.loads(render_plist(config()).encode())
    assert parsed["ProgramArguments"] == ["/usr/local/libexec/happy-agent/2026.12.3/happy-agent", "run"]
    assert (parsed["UserName"], parsed["GroupName"], parsed["Umask"]) == ("vibe", "vibe", 0o077)
    assert parsed["EnvironmentVariables"]["HOME"] == "/Users/vibe"
    assert parsed["Label"] == "de.wersdoerfer.happy-agent.vibe"


@pytest.mark.parametrize("token", ["", "short", "A" * 42 + "!", "A" * 44])
def test_invalid_token_is_refused(token: str) -> None:
    with pytest.raises(ValueError, match="43 base64url"):
        payload(config(), {"api_token": token})


@pytest.mark.parametrize(
    "changes", [{"install_dir": "/Users/vibe/bin"}, {"version": "latest"}, {"archive_sha256": "x"}]
)
def test_invalid_config_rejected(changes: dict[str, Any]) -> None:
    with pytest.raises(pydantic.ValidationError):
        config(**changes)


def test_token_never_reaches_a_command_line() -> None:
    run = run_deploy_fake(deploy_happy_agent, config(), SECRETS, responses={" status ": ["changed"]})
    assert run.succeeded
    assert [" apply " in c for c in run.executed_commands] == [True, False]
    for command in run.executed_commands + run.fact_commands:
        assert TOKEN not in command
        encoded = command.split()[-1].strip("'")
        try:
            decoded = base64.b64decode(encoded).decode()
        except ValueError:
            continue
        assert TOKEN not in decoded


def test_converged_host_only_verifies() -> None:
    run = run_deploy_fake(deploy_happy_agent, config(), SECRETS, responses={" status ": ["current"]})
    assert run.succeeded
    assert run.mutating_changed_ops == []
    assert len(run.executed_commands) == 1
    assert " verify " in run.executed_commands[0]


def test_disabled_unloads_without_needing_the_token() -> None:
    run = run_deploy_fake(deploy_happy_agent, config(enabled=False), {}, responses={" disabled-status ": ["changed"]})
    assert run.succeeded
    assert len(run.executed_commands) == 1
    assert " disable " in run.executed_commands[0]


def test_apply_refuses_content_that_differs_from_the_plan() -> None:
    module = load("happy_agent_host")
    data = payload(config(), SECRETS)
    public = json.loads(base64.b64decode(host_command(data, "status").split()[-1].strip("'")))
    contents = dict(data["contents"], config="tampered")
    with (
        patch.object(module, "ids", return_value=(600, 600)),
        patch.object(module, "wheel", return_value=0),
        pytest.raises(RuntimeError, match="planned hash"),
    ):
        module.apply(public, contents)


def test_kickstart_only_when_binary_or_config_changed() -> None:
    module = load("happy_agent_host")
    data = payload(config(), SECRETS)
    public = json.loads(base64.b64decode(host_command(data, "status").split()[-1].strip("'")))
    state = {k: True for k in ("binary", "config_dir", "config", "log_dir", "plist", "ctl", "ctl_config")}
    state["config"] = False
    with (
        patch.object(module, "ids", return_value=(600, 600)),
        patch.object(module, "wheel", return_value=0),
        patch.object(module, "parts", return_value=state),
        patch.object(module, "root_parents"),
        patch.object(module, "ensure_dir"),
        patch.object(module.os, "makedirs"),
        patch.object(module.os, "lstat", return_value=type("S", (), {"st_mode": 0o040700, "st_uid": 600})()),
        patch.object(module, "write_file") as write,
        patch.object(module, "launchd", return_value=(True, True)),
        patch.object(module, "run") as run,
    ):
        module.apply(public, data["contents"])
    assert [call.args[0] for call in write.call_args_list] == ["/Users/vibe/Happy/Config/happy.toml"]
    assert [call.args[0] for call in run.call_args_list] == [
        ["/bin/launchctl", "kickstart", "-k", "system/de.wersdoerfer.happy-agent.vibe"]
    ]


def test_ctl_reads_accounts_without_credentials_and_probe_reports_denials(tmp_path: Path) -> None:
    ctl = load("happy_agent_ctl")
    rows = ctl.providers(
        {"providers": [{"id": "codex", "type": "codex", "enabled": True, "credential": {"source": "cli"}}]}
    )
    assert rows == [{"id": "codex", "type": "codex", "enabled": True, "credential": "cli"}]
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "secret").write_text("x")
    locked.chmod(0)
    try:
        ctl.probe(str(tmp_path / "result.json"), [str(locked / "secret"), str(tmp_path / "missing")])
    finally:
        locked.chmod(0o700)
    result = json.loads((tmp_path / "result.json").read_text())
    assert result["probes"] == {str(locked / "secret"): "denied", str(tmp_path / "missing"): "FileNotFoundError"}
