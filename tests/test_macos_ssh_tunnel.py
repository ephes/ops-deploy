"""Owner-local role resources, explicit port extension and unchanged mutation oracle."""

from __future__ import annotations

import base64
import hashlib
import json
import plistlib
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import jinja2
import pytest
from pydantic import ValidationError

from ops_deploy.services.macos_ssh_tunnel import MacosSshTunnelConfig, deploy_macos_ssh_tunnel
from ops_deploy.services.macos_ssh_tunnel.deploy import host_command, payload
from ops_deploy.testing import run_deploy_fake
from tests.goldens import assert_golden

ROOT = Path(__file__).resolve().parents[1]


def config(**overrides: Any) -> MacosSshTunnelConfig:
    return MacosSshTunnelConfig(
        owner="operator",
        home=Path("/Users/operator"),
        host="relay.example.test",
        user="operator",
        target="backend.example.test",
        **overrides,
    )


@pytest.mark.parametrize("port", [22, 21222])
def test_default_role_ssh_config_and_explicit_port_are_one_host_block(port: int) -> None:
    cfg = config(ssh_port=port)
    data = payload(cfg)
    template = ROOT / "src/ops_deploy/services/macos_ssh_tunnel/templates/ssh_config.j2"
    context = {"macos_ssh_tunnel_" + name: value for name, value in cfg.model_dump(mode="json").items()}
    role = (
        jinja2.Environment(trim_blocks=True, keep_trailing_newline=True)
        .from_string(template.read_text())
        .render(context)
    )
    expected = role if port == 22 else role + f"    Port {port}\n"
    assert cfg.directory is not None
    text = data["contents"][str(cfg.directory / "ssh_config")]
    assert text == expected
    assert text.count("Host ") == 1
    assert "ControlMaster no" in text


def test_plist_and_health_configuration_keep_owner_gui_stopped_model() -> None:
    cfg = config()
    data = payload(cfg)
    parsed = plistlib.loads(data["contents"][str(cfg.plist)].encode())
    assert parsed["Disabled"] is True
    assert parsed["RunAtLoad"] is True
    assert parsed["LimitLoadToSessionType"] == "Aqua"
    assert "UserName" not in parsed
    assert parsed["ProgramArguments"][:2] == ["/usr/bin/ssh", "-F"]
    assert cfg.directory is not None
    health = json.loads(data["contents"][str(cfg.directory / "config.json")])
    assert health["ignore_ssl_errors"] is False
    assert health["local_port"] == 18443
    assert health["ca_file"] == ""


@pytest.mark.parametrize(
    "changes",
    [
        {"ssh_port": 0},
        {"ssh_port": 65536},
        {"local_port": 443},
        {"directory": "/outside/home"},
        {"directory": "/Users/operator/../other"},
        {"label": "invalid/label"},
        {"ignore_ssl_errors": "false"},
        {"relay_home": "/Users/operator"},
    ],
)
def test_invalid_tunnel_configuration_fails_before_connection(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        config(**changes)


def test_exact_unchanged_mutation_resource_hash() -> None:
    base = ROOT / "src/ops_deploy/services/macos_ssh_tunnel/files"
    assert hashlib.sha256((base / "forwarding_identity_host.py").read_bytes()).hexdigest() == (
        "6b41198477b0015984af506625694b2c7ebb2dd3180995497a909c7860a4fb3a"
    )


ABSENT = 'Bad request.\nCould not find service "org.example.ssh-tunnel" in domain for user gui: 501\n'
QUERY_ERROR = (113, "Operation not permitted")
TIMEOUT = -1


@pytest.mark.parametrize(
    ("action", "probes", "operations", "success"),
    [
        ("stop", [(113, ABSENT)], ["disable", "print"], True),
        ("stop", [(0, ""), (113, ABSENT)], ["disable", "print", "bootout", "print"], True),
        ("stop", [QUERY_ERROR], ["disable", "print"], False),
        ("stop", [(TIMEOUT, "")], ["disable", "print"], False),
        ("stop", [(0, ""), QUERY_ERROR], ["disable", "print", "bootout", "print"], False),
        ("stop", [(113, ABSENT.replace("501", "5010"))], ["disable", "print"], False),
        ("stop", [(1, ABSENT)], ["disable", "print"], False),
        ("start", [QUERY_ERROR], ["print"], False),
        ("restart", [QUERY_ERROR], ["disable", "print"], False),
        ("status", [QUERY_ERROR], ["print"], False),
        ("check", [QUERY_ERROR], ["print"], False),
        ("start", [(0, "")], ["print", "enable"], True),
    ],
)
def test_controller_requires_known_job_state(
    action: str,
    probes: list[tuple[int, str]],
    operations: list[str],
    success: bool,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = config()
    assert cfg.directory is not None
    contents = payload(cfg)["contents"]
    namespace: dict[str, Any] = {"__name__": "controller_test"}
    exec(contents[str(cfg.directory / "tunnel_control.py")], namespace)
    config_path = tmp_path / "config.json"
    config_path.write_text(contents[str(cfg.directory / "config.json")])
    monkeypatch.setattr(namespace["os"], "getuid", lambda: 501)
    monkeypatch.setattr(sys, "argv", ["tunnel_control", "--config", str(config_path), action])
    replies = iter(probes)
    calls: list[str] = []

    def launchctl(binary: str, op: str, service: str, *, check: bool = True) -> subprocess.CompletedProcess[str]:
        assert binary == "/bin/launchctl"
        assert service == f"gui/501/{cfg.label}"
        calls.append(op)
        rc, err = (0, "")
        if op == "print":
            rc, err = next(replies)
            if rc == TIMEOUT:
                raise subprocess.TimeoutExpired([binary, op, service], 20)
        elif op == "bootout":
            rc, err = 3, "Boot-out failed: 3: No such process"
        result = subprocess.CompletedProcess([binary, op, service], rc, "", err)
        if check:
            result.check_returncode()
        return result

    namespace["run"] = launchctl
    assert namespace["main"]() == (0 if success else 1)
    assert calls == operations
    captured = capsys.readouterr()
    assert ("Tunnel stopped" in captured.out) == (action == "stop" and success)
    if not success:
        assert "Cannot determine tunnel state" in captured.err
        assert f"launchctl print gui/501/{cfg.label}" in captured.err


def test_tunnel_files_are_golden() -> None:
    """The LaunchAgent, its ssh_config and health config: a changed byte reloads the tunnel."""

    cfg = config()
    assert cfg.directory is not None
    contents = payload(cfg)["contents"]
    golden = Path(__file__).parent / "golden" / "macos_ssh_tunnel"
    assert_golden(golden / "launchagent.plist", contents[str(cfg.plist)])
    assert_golden(golden / "ssh_config", contents[str(cfg.directory / "ssh_config")])
    assert_golden(golden / "config.json", contents[str(cfg.directory / "config.json")])


def test_bundled_original_module_can_load_dataclasses_without_execution() -> None:
    command = shlex.split(host_command(config(), "status"))
    assert command[:3] == ["/usr/bin/python3", "-B", "-c"]
    assert len(command[3].encode()) < 120000
    namespace: dict[str, Any] = {"__name__": "unit_probe_not_main"}
    try:
        exec(compile(command[3], "<owned-unit-loader>", "exec"), namespace)
        assert namespace["ns"]["RegularBinding"].__module__ == "ops_forwarding_identity"
        assert callable(namespace["ns"]["manage"])
        assert callable(namespace["probe_ns"]["probe_identity"])
    finally:
        sys.modules.pop("ops_forwarding_identity", None)
        sys.modules.pop("ops_identity_probe", None)
    data = json.loads(base64.b64decode(command[-1]))
    assert data["manage_identity"] is False
    assert "private_key" not in data


def test_converged_install_stopped_does_not_mutate_or_stage() -> None:
    run = run_deploy_fake(deploy_macos_ssh_tunnel, config(), responses={" status ": ["current"]})
    assert run.succeeded
    assert run.mutating_changed_ops == []
    assert run.uploads == []
    assert len(run.executed_commands) == 1
    assert " verify " in run.executed_commands[0]


def test_failed_relay_or_apply_stops_before_success_verification() -> None:
    run = run_deploy_fake(
        deploy_macos_ssh_tunnel,
        config(),
        responses={" status ": ["drift"], " apply ": {"success": False, "stderr": "owned relay fault"}},
    )
    assert not run.succeeded
    assert not any(" verify " in command for command in run.executed_commands)
