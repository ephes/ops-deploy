"""Happy Agent for an agent account: rendered files, secret handling, host safety."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import importlib.util
import json
import os
import platform
import plistlib
import stat
import subprocess
import sys
import tomllib
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import Any
from unittest.mock import patch

import pydantic
import pytest

from ops_deploy.services.happy_agent import HappyAgentConfig, deploy_happy_agent
from ops_deploy.services.happy_agent.deploy import ctl_config, host_command, payload, render_config, render_plist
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
    # No further Claude accounts configured: no account tables at all.
    assert "providers" not in parsed


def test_further_claude_accounts_are_declared_isolated_without_a_credential() -> None:
    cfg = config(claude_accounts=("claude_2", "claude_3"))
    parsed = tomllib.loads(render_config(cfg, TOKEN))
    assert parsed["providers"] == {
        "claude_2": {"type": "claude", "credential_isolation": True},
        "claude_3": {"type": "claude", "credential_isolation": True},
    }
    # The built-in account keeps its table in the daemon-owned runtime.toml only.
    assert "claude" not in parsed["providers"]
    assert ctl_config(cfg)["claude_accounts"] == ["claude_2", "claude_3"]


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
    "changes",
    [
        {"install_dir": "/Users/vibe/bin"},
        {"version": "latest"},
        {"archive_sha256": "x"},
        {"user": "root"},
        {"log_dir": "/usr/local/libexec/happy-agent"},
        {"log_dir": "/usr/local/libexec/happy-agent/logs"},
        {"log_dir": "/Library/LaunchDaemons"},
        {"log_dir": "/var/log/other"},
        {"log_dir": "/var/log/sub/happy-agent-vibe"},
        {"install_dir": "/var/log/happy-agent-bin"},
        {"claude_accounts": ("claude",)},
        {"claude_accounts": ("codex",)},
        {"claude_accounts": ("claude_2", "claude_2")},
        {"claude_accounts": ("Claude_2",)},
        {"claude_accounts": ("claude.2",)},
    ],
)
def test_invalid_config_rejected(changes: dict[str, Any]) -> None:
    with pytest.raises(pydantic.ValidationError):
        config(**changes)


def test_token_never_reaches_a_command_line() -> None:
    run = run_deploy_fake(
        deploy_happy_agent, config(), SECRETS, responses={" status ": ["changed"], " node-status ": ["current"]}
    )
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
    run = run_deploy_fake(
        deploy_happy_agent, config(), SECRETS, responses={" status ": ["current"], " node-status ": ["current"]}
    )
    assert run.succeeded
    assert run.mutating_changed_ops == []
    assert len(run.executed_commands) == 1
    assert " verify " in run.executed_commands[0]


def test_node_name_is_set_after_the_converge_and_before_the_check() -> None:
    run = run_deploy_fake(
        deploy_happy_agent, config(), SECRETS, responses={" status ": ["changed"], " node-status ": ["changed"]}
    )
    assert run.succeeded
    actions = [c.split()[-2] for c in run.executed_commands]
    assert actions == ["apply", "node-name", "verify"]


def test_node_name_defaults_to_the_connection_name() -> None:
    assert config().node_name == "vibe (Happy Agent)"
    assert config(connection_name="vibe@studio").node_name == "vibe@studio"
    cfg = config(connection_name="vibe@studio", node_name="Vibe Studio")
    assert ctl_config(cfg)["node_name"] == "Vibe Studio"


@pytest.mark.parametrize("name", ["", "x" * 129, "tab\there"])
def test_invalid_node_name_rejected(name: str) -> None:
    with pytest.raises(pydantic.ValidationError):
        config(node_name=name)


def test_a_connection_name_too_long_for_a_node_name_needs_its_own() -> None:
    with pytest.raises(pydantic.ValidationError, match="node_name"):
        config(connection_name="n" * 129)
    assert config(connection_name="n" * 129, node_name="short").node_name == "short"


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
    state["no_restart_pending"] = True
    state["no_stale_connection"] = True
    pending = "/usr/local/libexec/happy-agent/.restart-pending-de.wersdoerfer.happy-agent.vibe"
    with (
        patch.object(module, "ids", return_value=(600, 600)),
        patch.object(module, "wheel", return_value=0),
        patch.object(module, "parts", return_value=state),
        patch.object(module, "trusted_dir", side_effect=lambda path: path),
        patch.object(module, "refuse_protected"),
        patch.object(module, "ensure_dir"),
        patch.object(module, "as_agent") as as_agent,
        patch.object(module, "write_file") as write,
        patch.object(module, "launchd", return_value=(True, True)),
        patch.object(module, "run") as run,
        patch.object(module.os.path, "lexists", return_value=True),
        patch.object(module.os, "unlink") as unlink,
    ):
        module.apply(public, data["contents"])
    # The config is written by the account itself, never by root inside its home.
    assert [(call.args[1], call.args[2]) for call in as_agent.call_args_list] == [
        (module.AGENT_WRITE, data["contents"]["config"].encode())
    ]
    assert [call.args[0] for call in write.call_args_list] == [pending]
    assert [call.args[0] for call in run.call_args_list] == [
        ["/bin/launchctl", "kickstart", "-k", "system/de.wersdoerfer.happy-agent.vibe"]
    ]
    assert [call.args[0] for call in unlink.call_args_list] == [pending]


def test_a_pending_restart_is_retried_after_a_failed_kickstart() -> None:
    module = load("happy_agent_host")
    data = payload(config(), SECRETS)
    public = json.loads(base64.b64decode(host_command(data, "status").split()[-1].strip("'")))
    state = dict.fromkeys(("binary", "config_dir", "config", "log_dir", "plist", "ctl", "ctl_config"), True)
    state["no_restart_pending"] = False
    state["no_stale_connection"] = False
    with (
        patch.object(module, "ids", return_value=(600, 600)),
        patch.object(module, "wheel", return_value=0),
        patch.object(module, "parts", return_value=state),
        patch.object(module, "trusted_dir", side_effect=lambda path: path),
        patch.object(module, "refuse_protected"),
        patch.object(module, "ensure_dir"),
        patch.object(module, "as_agent") as as_agent,
        patch.object(module, "write_file"),
        patch.object(module, "launchd", return_value=(True, True)),
        patch.object(module, "run") as run,
        patch.object(module.os.path, "lexists", return_value=True),
        patch.object(module.os, "unlink") as unlink,
    ):
        module.apply(public, data["contents"])
    as_agent.assert_not_called()
    assert run.call_args_list[-1].args[0][:3] == ["/bin/launchctl", "kickstart", "-k"]
    # An entry published for a reader that is no longer configured goes too.
    assert unlink.call_args_list[-1].args[0] == data["connection_path"]


def test_trusted_dir_resolves_root_symlinks_and_refuses_user_directories(tmp_path: Path) -> None:
    module = load("happy_agent_host")
    assert module.trusted_dir("/usr/bin") == "/usr/bin"
    with pytest.raises(RuntimeError, match="root-owned"):
        module.trusted_dir(str(tmp_path))
    with pytest.raises(FileNotFoundError):
        module.trusted_dir("/usr/bin/does-not-exist-happy")
    if platform.system() == "Darwin":
        # /var is a symlink to /private/var on macOS: the default log_dir's parent.
        assert module.trusted_dir("/var/log") == "/private/var/log"


def test_root_account_is_refused_on_the_host() -> None:
    module = load("happy_agent_host")
    with (
        patch.object(module.pwd, "getpwnam", return_value=type("P", (), {"pw_uid": 0})()),
        patch.object(module.grp, "getgrnam", return_value=type("G", (), {"gr_gid": 600})()),
        pytest.raises(RuntimeError, match="must not be root"),
    ):
        module.ids({"user": "root", "group": "vibe"})


def test_agent_side_config_write_and_status(tmp_path: Path) -> None:
    module = load("happy_agent_host")
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    content = b'[profile]\nname = "x"\n'
    subprocess.run([sys.executable, "-I", "-c", module.AGENT_WRITE], input=content, env=env, check=True)
    written = tmp_path / "Happy/Config/happy.toml"
    assert written.read_bytes() == content
    assert stat.S_IMODE(written.stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp_path / "Happy").stat().st_mode) == 0o700
    out = subprocess.run(
        [sys.executable, "-I", "-c", module.AGENT_STATUS], env=env, check=True, capture_output=True, text=True
    ).stdout
    status = json.loads(out)
    assert status["Happy"]
    assert status["Happy/Config"]
    assert status["config"] == [hashlib.sha256(content).hexdigest(), 0o600, True]


def test_config_keeps_non_ascii_names_valid_toml() -> None:
    rendered = render_config(config(profile_name="Jöchen 🚀 \x7f"), TOKEN)
    assert tomllib.loads(rendered)["profile"]["name"] == "Jöchen 🚀 \x7f"


def test_selftest_requires_a_denial_for_every_configured_path() -> None:
    ctl = load("happy_agent_ctl")
    cfg = {"user": "vibe", "probe_paths": ["/Users/owner/.ssh/config", "/Users/owner/.codex/auth.json"]}
    empty = ctl.selftest_checks(cfg, {"user": "vibe", "probes": {}})
    assert [ok for _, ok, _ in empty] == [True, False, False]
    full = {path: "denied" for path in cfg["probe_paths"]}
    assert all(ok for _, ok, _ in ctl.selftest_checks(cfg, {"user": "vibe", "probes": full}))
    assert ctl.clean("2026.12.3", "version") == "2026.12.3"
    assert ctl.clean("ready") == "ready"
    assert ctl.clean("\x1b[31mred") == "?"
    # Nothing shaped like the 43-character API token reaches a log.
    assert ctl.clean(TOKEN) == "?"
    assert ctl.clean(TOKEN, "model") == "?"
    assert ctl.clean(TOKEN.lower()) == "?"


def test_health_prints_the_daemon_version_object(capsys: pytest.CaptureFixture[str]) -> None:
    # Happy Agent 2026.12.3 answers GET /v0/health with "version": {"protocol": 22, "daemon": ...}.
    ctl = load("happy_agent_ctl")
    health = {"status": "ready", "ready": True, "version": {"protocol": 22, "daemon": "2026.12.3"}}

    def daemon(cfg: Any, method: str, path: str, body: Any = None, timeout: int = 60) -> tuple[int, Any]:
        return (200, health) if path == "/v0/health" else (200, {"config": {"providers": {}}})

    with patch.object(ctl, "api", daemon):
        ctl.health({"tailcat_enabled": False}, 0, "loaded")
    assert "api: ready (version 2026.12.3, protocol 22)\n" in capsys.readouterr().out
    assert ctl.daemon_version("2026.12.3") == "2026.12.3"
    assert ctl.daemon_version({"daemon": "2026.12.3"}) == "2026.12.3"
    assert ctl.daemon_version({"protocol": True, "daemon": TOKEN}) == "?, protocol ?"
    assert ctl.daemon_version(None) == "?"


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


def test_log_dir_may_name_the_real_var_log() -> None:
    assert config(log_dir="/private/var/log/happy-agent-x").log_dir == PurePosixPath("/private/var/log/happy-agent-x")


def test_connection_export_escapes_del() -> None:
    ctl = load("happy_agent_ctl")
    assert tomllib.loads("name = " + ctl.toml_string("a\x7fb 🚀"))["name"] == "a\x7fb 🚀"


def test_trusted_dir_refuses_dotdot_in_a_symlink_target() -> None:
    host = load("happy_agent_host")
    real_lstat = os.lstat

    def lstat(path: str) -> os.stat_result:
        if path == "/usr/local":
            info = list(real_lstat("/usr"))
            info[0] = stat.S_IFLNK | 0o755
            info[4] = 0
            return os.stat_result(info)
        return real_lstat(path)

    with (
        patch.object(host.os, "lstat", side_effect=lstat),
        patch.object(host.os, "readlink", return_value="x/../../etc"),
        patch.object(host, "write_acl", return_value=False),
        pytest.raises(RuntimeError, match=r"without \.\. in its target"),
    ):
        host.trusted_dir("/usr/local/libexec")


def test_a_file_with_a_write_acl_is_not_current(tmp_path: Path) -> None:
    host = load("happy_agent_host")
    target = tmp_path / "ctl"
    target.write_bytes(b"x")
    owner = (os.getuid(), os.getgid())
    os.chmod(target, 0o644)
    digest = host.sha(b"x")
    with patch.object(host, "write_acl", return_value=False):
        assert host.file_state(str(target), digest, owner, 0o644)
    with patch.object(host, "write_acl", return_value=True):
        assert not host.file_state(str(target), digest, owner, 0o644)


def test_log_dir_must_not_be_a_protected_directory_by_identity(tmp_path: Path) -> None:
    module = load("happy_agent_host")
    data = payload(config(), SECRETS)
    public = json.loads(base64.b64decode(host_command(data, "status").split()[-1].strip("'")))
    install, plists = tmp_path / "inst", tmp_path / "plists"
    install.mkdir()
    plists.mkdir()
    (tmp_path / "logs").symlink_to(tmp_path)  # another name for the same directory
    public.update(install_dir=str(install), plist_path=str(plists / "x.plist"), log_dir=str(tmp_path / "logs" / "inst"))
    state = dict.fromkeys(("binary", "config_dir", "config", "log_dir", "plist", "ctl", "ctl_config"), True)
    state["no_restart_pending"] = True
    with (
        patch.object(module, "ids", return_value=(600, 600)),
        patch.object(module, "wheel", return_value=0),
        patch.object(module, "parts", return_value=state),
        patch.object(module, "trusted_dir", side_effect=lambda path: path),
        patch.object(module, "ensure_dir") as ensure_dir,
        pytest.raises(RuntimeError, match="root-owned directory of this deploy"),
    ):
        module.apply(public, data["contents"])
    assert [call.args[0] for call in ensure_dir.call_args_list] == [str(install)]


def test_protected_walk_ends_for_a_double_slash_root(tmp_path: Path) -> None:
    module = load("happy_agent_host")
    (tmp_path / "install").mkdir()
    (tmp_path / "plists").mkdir()
    root = "/" + str(tmp_path)  # "//..." keeps its two-slash root in Python
    cfg = {"install_dir": root + "/install", "plist_path": root + "/plists/x.plist"}
    module.refuse_protected(cfg, str(tmp_path / "nonexistent-log"))


def test_agent_write_never_replaces_an_unmanaged_happy_config(tmp_path: Path) -> None:
    module = load("happy_agent_host")
    config = tmp_path / "Happy" / "Config"
    config.mkdir(parents=True)
    (config / "happy.toml").write_text("[profile]\nname = 'owner'\n")
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    new = b"# Managed by ops-deploy happy_agent and replaced\n"
    refused = subprocess.run([sys.executable, "-I", "-c", module.AGENT_WRITE], input=new, env=env, capture_output=True)
    assert refused.returncode != 0
    assert (config / "happy.toml").read_text() == "[profile]\nname = 'owner'\n"
    (config / "happy.toml").write_bytes(b"# Managed by ops-deploy happy_agent (old)\n")
    replaced = subprocess.run([sys.executable, "-I", "-c", module.AGENT_WRITE], input=new, env=env)
    assert replaced.returncode == 0
    assert (config / "happy.toml").read_bytes() == new


class FakeDaemon:
    """Answers happy-agent-ctl's API calls like a daemon and records them."""

    def __init__(self, capabilities: dict[str, Any], accounts: list[dict[str, Any]]) -> None:
        self.capabilities = capabilities
        self.accounts = accounts
        self.calls: list[tuple[str, str, Any]] = []

    def __call__(self, cfg: Any, method: str, path: str, body: Any = None, timeout: int = 60) -> tuple[int, Any]:
        self.calls.append((method, path, body))
        if path == "/v0/health":
            return 200, {"status": "ready", "capabilities": self.capabilities}
        if path == "/v0/config":
            return 200, {"config": {"providers": {row["id"]: row for row in self.accounts}}}
        if (method, path) == ("POST", "/v0/providers"):
            return (201, {"providerId": "claude_4"}) if self.capabilities.get("providerAccounts") else (404, {})
        if method == "PUT" and path.endswith("/token"):
            return 200, {}
        if path.endswith("/verify"):
            return 200, {"status": "passed", "modelId": "claude-model"}
        return 404, {"code": "not_found"}

    def writes(self) -> list[tuple[str, str]]:
        return [(m, p) for m, p, _ in self.calls if m in ("POST", "PUT") and not p.endswith("/verify")]


def claude(account: str, enabled: bool) -> dict[str, Any]:
    return {"id": account, "type": "claude", "enabled": enabled, "credential": {"source": "configured"}}


@pytest.fixture
def ctl_cfg(tmp_path: Path) -> dict[str, Any]:
    (tmp_path / ".happy" / "agent").mkdir(parents=True)
    return {"home": str(tmp_path), "claude_accounts": ["claude_2", "claude_3"]}


def test_new_claude_token_uses_the_first_declared_account_still_switched_off(ctl_cfg: dict[str, Any]) -> None:
    # Happy Agent 2026.12.3: no POST /v0/providers (no providerAccounts capability).
    ctl = load("happy_agent_ctl")
    daemon = FakeDaemon({}, [claude("claude", True), claude("claude_2", True), claude("claude_3", False)])
    with patch.object(ctl, "api", daemon), patch.object(ctl, "read_secret", return_value="sk-ant-oat01-x"):
        assert ctl.claude_token(ctl_cfg, "claude", True)
    assert daemon.writes() == [("PUT", "/v0/providers/claude_3/token")]
    assert ("PUT", "/v0/providers/claude_3/token", {"token": "sk-ant-oat01-x"}) in daemon.calls


def test_new_claude_token_stops_before_reading_a_token_without_a_free_account(ctl_cfg: dict[str, Any]) -> None:
    ctl = load("happy_agent_ctl")
    # claude_3 is declared but the daemon does not list it yet (not deployed); a
    # switched-off undeclared or built-in account is never taken.
    daemon = FakeDaemon({}, [claude("claude", False), claude("claude_2", True), claude("claude_9", False)])
    with (
        patch.object(ctl, "api", daemon),
        patch.object(ctl, "read_secret") as secret,
        pytest.raises(SystemExit, match="no free Claude account"),
    ):
        ctl.claude_token(ctl_cfg, "claude", True)
    secret.assert_not_called()
    assert daemon.writes() == []


def test_new_claude_token_adds_an_account_where_the_daemon_offers_it(ctl_cfg: dict[str, Any]) -> None:
    ctl = load("happy_agent_ctl")
    daemon = FakeDaemon({"providerAccounts": True}, [claude("claude", True)])
    with patch.object(ctl, "api", daemon), patch.object(ctl, "read_secret", return_value="sk-ant-oat01-x"):
        assert ctl.claude_token(ctl_cfg, "claude", True)
    assert daemon.writes() == [("POST", "/v0/providers"), ("PUT", "/v0/providers/claude_4/token")]


def test_claude_token_without_new_saves_for_the_named_account(ctl_cfg: dict[str, Any]) -> None:
    ctl = load("happy_agent_ctl")
    daemon = FakeDaemon({}, [claude("claude", True)])
    with patch.object(ctl, "api", daemon), patch.object(ctl, "read_secret", return_value="sk-ant-oat01-x"):
        assert ctl.claude_token(ctl_cfg, "claude", False)
    assert daemon.writes() == [("PUT", "/v0/providers/claude/token")]


def lock_held(home: str) -> bool:
    fd = os.open(os.path.join(home, ".happy/agent/happy-agent-ctl.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def test_new_claude_token_chooses_again_under_the_lock(ctl_cfg: dict[str, Any]) -> None:
    # Another run fills claude_2 while this one waits for its token: this run
    # must not overwrite it but take claude_3, and must hold the lock from the
    # second choice through the token write.
    ctl = load("happy_agent_ctl")
    daemon = FakeDaemon({}, [claude("claude", True), claude("claude_2", False), claude("claude_3", False)])
    held: list[tuple[str, str, bool]] = []
    answer = daemon.__call__

    def observed(cfg: Any, method: str, path: str, body: Any = None, timeout: int = 60) -> tuple[int, Any]:
        held.append((method, path, lock_held(ctl_cfg["home"])))
        return answer(cfg, method, path, body, timeout)

    def token_arrives(prompt: str) -> str:
        daemon.accounts[1] = claude("claude_2", True)
        return "sk-ant-oat01-x"

    with patch.object(ctl, "api", observed), patch.object(ctl, "read_secret", side_effect=token_arrives):
        assert ctl.claude_token(ctl_cfg, "claude", True)
    assert daemon.writes() == [("PUT", "/v0/providers/claude_3/token")]
    assert held == [
        ("GET", "/v0/health", False),
        ("GET", "/v0/config", False),
        ("GET", "/v0/config", True),
        ("PUT", "/v0/providers/claude_3/token", True),
        ("POST", "/v0/providers/claude_3/verify", False),
    ]


class NodeDaemon:
    """GET and PATCH /v0/config for the node name, recorded."""

    def __init__(self, name: str, keeps: bool = True) -> None:
        self.name = name
        self.keeps = keeps
        self.patches: list[Any] = []

    def __call__(self, cfg: Any, method: str, path: str, body: Any = None, timeout: int = 60) -> tuple[int, Any]:
        if path == "/v0/health":
            return 200, {"status": "ready"}
        if (method, path) == ("PATCH", "/v0/config"):
            self.patches.append(body)
            if self.keeps:
                self.name = body["node"]["name"]
        if path == "/v0/config":
            return 200, {"config": {"node": {"name": self.name, "avatar": None}}}
        return 404, {}


def test_node_name_check_and_set(ctl_cfg: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> None:
    ctl = load("happy_agent_ctl")
    cfg = dict(ctl_cfg, node_name="vibe@studio")
    daemon = NodeDaemon("studio")
    with patch.object(ctl, "api", daemon):
        assert ctl.node_name(cfg, check=True, wait=0)
        assert capsys.readouterr().out.strip() == "changed"
        assert daemon.patches == []
        assert ctl.node_name(cfg, check=False, wait=0)
        assert daemon.patches == [{"node": {"name": "vibe@studio"}}]
        assert ctl.node_name(cfg, check=True, wait=0)
        assert ctl.node_name(cfg, check=False, wait=0)
    assert capsys.readouterr().out.split() == ["node", "name", "set", "current", "current"]
    assert len(daemon.patches) == 1


def test_node_name_check_compares_with_the_planned_name(
    ctl_cfg: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    # The installed config still names the old value, which the daemon has.
    ctl = load("happy_agent_ctl")
    with patch.object(ctl, "api", NodeDaemon("old name")):
        ctl.node_name(dict(ctl_cfg, node_name="old name"), check=True, wait=0, name="vibe@studio")
    assert capsys.readouterr().out.strip() == "changed"
    host = load("happy_agent_host")
    done = subprocess.CompletedProcess([], 0, stdout="current\n", stderr="")
    with (
        patch.object(host, "trusted_ctl", return_value="/ctl"),
        patch.object(host, "run_ctl", return_value=done) as run,
    ):
        host.node_status({"launchd_label": "x", "node_name": "vibe@studio"})
    assert run.call_args.args[2:] == ("node-name", "--check", "--name=vibe@studio")


def test_node_name_fails_when_the_daemon_does_not_keep_it(ctl_cfg: dict[str, Any]) -> None:
    ctl = load("happy_agent_ctl")
    with patch.object(ctl, "api", NodeDaemon("studio", keeps=False)), pytest.raises(SystemExit, match="did not keep"):
        ctl.node_name(dict(ctl_cfg, node_name="vibe@studio"), check=False, wait=0)


def test_connection_json_carries_the_address_but_never_the_token(
    ctl_cfg: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    ctl = load("happy_agent_ctl")
    cfg = dict(
        ctl_cfg, connection_id="vibe-studio", connection_name="vibe@studio", tailcat_enabled=True, tailcat_port=24779
    )
    with patch.object(ctl, "read_as_agent", return_value={"address": "tcADDRESS", "token": TOKEN}):
        ctl.connection_json(cfg)
    out = capsys.readouterr().out
    assert json.loads(out) == {"id": "vibe-studio", "name": "vibe@studio", "address": "tcADDRESS", "port": 24779}
    assert TOKEN not in out
    with pytest.raises(SystemExit, match="Tailcat is off"):
        ctl.connection_json(dict(cfg, tailcat_enabled=False))


def test_node_status_is_changed_until_the_control_tool_answers_current() -> None:
    host = load("happy_agent_host")
    cfg = {"launchd_label": "de.example.happy-agent.vibe", "node_name": "vibe@studio"}
    with patch.object(host, "trusted_ctl", side_effect=RuntimeError("no tool yet")):
        assert host.node_status(cfg) == "changed"
    for code, out, expected in ((0, "current\n", "current"), (0, "changed\n", "changed"), (1, "", "changed")):
        done = subprocess.CompletedProcess([], code, stdout=out, stderr="")
        with patch.object(host, "trusted_ctl", return_value="/ctl"), patch.object(host, "run_ctl", return_value=done):
            assert host.node_status(cfg) == expected


def test_connection_reader_is_validated_and_gets_its_own_file() -> None:
    cfg = config(connection_reader="jochen")
    # Not *.json: the control tool takes the only *.json there as its config.
    assert str(cfg.connection_path) == "/usr/local/libexec/happy-agent/de.wersdoerfer.happy-agent.vibe.connection"
    assert payload(cfg, SECRETS)["connection_path"] == str(cfg.connection_path)
    assert config().connection_reader is None
    for changes in ({"connection_reader": "root"}, {"connection_reader": "vibe"}):
        with pytest.raises(pydantic.ValidationError, match="another account"):
            config(**changes)
    with pytest.raises(pydantic.ValidationError, match="needs Tailcat"):
        config(connection_reader="jochen", tailcat_enabled=False)


def test_connection_entry_is_published_after_the_check_for_its_reader() -> None:
    fresh = {" status ": ["changed"], " node-status ": ["changed"], " connection-status ": ["changed"]}
    run = run_deploy_fake(deploy_happy_agent, config(connection_reader="jochen"), SECRETS, responses=fresh)
    assert run.succeeded
    assert [c.split()[-2] for c in run.executed_commands] == ["apply", "node-name", "verify", "connection-publish"]
    steady = {" status ": ["current"], " node-status ": ["current"], " connection-status ": ["current"]}
    run = run_deploy_fake(deploy_happy_agent, config(connection_reader="jochen"), SECRETS, responses=steady)
    assert run.succeeded
    assert [c.split()[-2] for c in run.executed_commands] == ["verify"]
    # A converge may restart the daemon (a new address): it publishes whatever the probe said.
    run = run_deploy_fake(
        deploy_happy_agent, config(connection_reader="jochen"), SECRETS, responses={**steady, " status ": ["changed"]}
    )
    assert [c.split()[-2] for c in run.executed_commands] == ["apply", "verify", "connection-publish"]
    run = run_deploy_fake(
        deploy_happy_agent,
        config(connection_reader="jochen"),
        SECRETS,
        responses={**steady, " connection-status ": ["changed"]},
    )
    assert [c.split()[-2] for c in run.executed_commands] == ["verify", "connection-publish"]
    # Without a reader the status probe never runs (the converge removes a stale entry).
    run = run_deploy_fake(
        deploy_happy_agent, config(), SECRETS, responses={" status ": ["current"], " node-status ": ["current"]}
    )
    assert not any(" connection-status " in c for c in run.fact_commands)


def test_connection_status_and_publish_on_the_host(tmp_path: Path) -> None:
    host = load("happy_agent_host")
    path = tmp_path / "vibe.connection"
    cfg = {
        "connection_reader": "jochen",
        "connection_path": str(path),
        "install_dir": str(tmp_path),
        "connection_id": "vibe-atlas",
        "connection_name": "Laptop vibe@atlas",
        "tailcat_port": 24779,
    }
    entry = {"id": "vibe-atlas", "name": "Laptop vibe@atlas", "address": "tcX", "port": 24779}
    owner = (os.getuid(), os.getgid())
    done = subprocess.CompletedProcess([], 0, stdout="note\n" + json.dumps(entry) + "\n", stderr="")
    with (
        patch.object(host, "trusted_ctl", return_value="/ctl"),
        patch.object(host, "trusted_dir", return_value=str(tmp_path)),
        patch.object(host, "run_ctl", return_value=done) as run_ctl,
        patch.object(host, "reader_ids", return_value=owner),
        # macOS ACL commands (chmod -N, ls -le) are not portable: faked here.
        patch.object(host, "run", return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")) as run,
        patch.object(host, "write_acl", return_value=False),
        patch.object(host, "any_acl", return_value=False),
    ):
        assert host.connection_status(cfg) == "changed"
        host.publish_connection(cfg)
        assert json.loads(path.read_text()) == entry
        assert stat.S_IMODE(path.stat().st_mode) == 0o400
        # Both the staging directory and the file lose their ACLs before the rename.
        chmods = [c.args[0] for c in run.call_args_list if c.args[0][0] == "/bin/chmod"]
        assert [c[:2] for c in chmods] == [["/bin/chmod", "-N"]] * 2
        assert os.path.basename(chmods[1][2]) == "entry"
        assert sorted(os.listdir(tmp_path)) == ["vibe.connection"]
        assert host.connection_status(cfg) == "current"
        assert run_ctl.call_args.args[2:] == ("connection", "--json")
        moved = dict(entry, address="tcY")
        run_ctl.return_value = subprocess.CompletedProcess([], 0, stdout=json.dumps(moved) + "\n", stderr="")
        assert host.connection_status(cfg) == "changed"
        run_ctl.return_value = subprocess.CompletedProcess([], 0, stdout=json.dumps(dict(entry, token="t")), stderr="")
        assert host.connection_status(cfg) == "changed"
        with pytest.raises(RuntimeError, match="no connection entry"):
            host.publish_connection(cfg)
        # The installed tool may still hold the previous deploy's id, name or port.
        for old in ({"id": "vibe-old"}, {"name": "vibe@atlas"}, {"port": 1}):
            stale = json.dumps(dict(entry, **old))
            run_ctl.return_value = subprocess.CompletedProcess([], 0, stdout=stale, stderr="")
            assert host.connection_status(cfg) == "changed"
            with pytest.raises(RuntimeError, match="not the planned one"):
                host.publish_connection(cfg)
        run_ctl.return_value = done
        assert host.connection_status(cfg) == "current"
        with patch.object(host, "any_acl", return_value=True):
            assert host.connection_status(cfg) == "changed"
    # Without a reader nothing is published, and an old entry counts as a change and goes.
    unread = dict(cfg, connection_reader=None)
    with patch.object(host, "trusted_dir", return_value=str(tmp_path)):
        assert host.connection_status(unread) == "changed"
        host.publish_connection(unread)
        assert not path.exists()
        assert host.connection_status(unread) == "current"


def test_entry_paths_follow_only_a_validated_install_dir(tmp_path: Path) -> None:
    host = load("happy_agent_host")
    entry = tmp_path / "x.connection"
    entry.write_text("{}")
    cfg = {
        "install_dir": "/usr/local/libexec/happy-agent",
        "connection_path": "/usr/local/libexec/happy-agent/x.connection",
    }
    with patch.object(host, "trusted_dir", side_effect=FileNotFoundError):
        assert host.connection_file(cfg) is None
    with patch.object(host, "trusted_dir", side_effect=RuntimeError("redirected")), pytest.raises(RuntimeError):
        host.connection_file(cfg)
    with (
        patch.object(host, "trusted_dir", return_value=str(tmp_path)),
        patch.object(host, "launchd", return_value=(False, False)),
    ):
        assert host.connection_file(cfg) == str(entry)
        assert not host.disabled_current(dict(cfg, plist_path=str(tmp_path / "none.plist")))
        host.disable(dict(cfg, plist_path=str(tmp_path / "none.plist")))
        assert not entry.exists()


def test_resolved_rebases_only_filesystem_fields() -> None:
    host = load("happy_agent_host")
    cfg = {
        "install_dir": "/var/libexec/happy-agent",
        "ctl": "/var/libexec/happy-agent/happy-agent-ctl",
        "connection_path": "/var/libexec/happy-agent/x.connection",
        "plist_path": "/Library/LaunchDaemons/x.plist",
        "log_dir": "/var/log/happy-agent-vibe",
        "connection_name": "/var/libexec/Atlas",
    }
    real = {"/var/libexec": "/private/var/libexec", "/var/log": "/private/var/log"}
    with patch.object(host, "trusted_dir", side_effect=lambda path: real.get(path, path)):
        out = host.resolved(cfg)
    assert out["ctl"] == "/private/var/libexec/happy-agent/happy-agent-ctl"
    assert out["connection_path"] == "/private/var/libexec/happy-agent/x.connection"
    assert out["log_dir"] == "/private/var/log/happy-agent-vibe"
    assert out["connection_name"] == "/var/libexec/Atlas"
