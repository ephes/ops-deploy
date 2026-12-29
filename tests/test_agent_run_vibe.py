"""The agent-run starter: config rules, sudoers rule, plan shape and the program's own checks."""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pydantic
import pytest

from ops_deploy.services.agent_run_vibe import AgentRunVibeConfig, deploy_agent_run_vibe
from ops_deploy.services.agent_run_vibe.deploy import host_command, payload, program_config, render_sudoers
from ops_deploy.testing import run_deploy_fake

ROOT = Path(__file__).resolve().parents[1]
FILES = ROOT / "src/ops_deploy/services/agent_run_vibe/files"
ATTEMPT = "0b6c3f4e-8f52-4a43-9a51-0f7d2c1e9a11"


def load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"agent_run_vibe_{name}_test", FILES / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def config(**changes: Any) -> AgentRunVibeConfig:
    values: dict[str, Any] = {"caller": "owner", "caller_home": "/Users/owner"}
    values.update(changes)
    return AgentRunVibeConfig(**values)


def starter_cfg(**changes: Any) -> dict[str, Any]:
    cfg = program_config(config())
    cfg.update(uid=600, gid=600)
    cfg.update(changes)
    return cfg


def spec(**changes: Any) -> bytes:
    values: dict[str, Any] = {
        "attempt": ATTEMPT,
        "run": "scout-ops-1216",
        "profile": "codex-scout",
        "model": "gpt-6.2-sol",
        "effort": "medium",
        "brief": "Read the README.",
    }
    values.update(changes)
    return json.dumps({k: v for k, v in values.items() if v is not None}).encode()


# --- config ----------------------------------------------------------------------------------


def test_defaults() -> None:
    cfg = config()
    assert str(cfg.home) == "/Users/vibe"
    assert str(cfg.workspaces) == "/Users/vibe/workspaces"
    assert str(cfg.program) == "/usr/local/libexec/agent-run-vibe/agent-run-vibe"
    assert cfg.profiles == ("codex-scout",)
    assert cfg.path is not None
    assert cfg.path.startswith("/Users/vibe/.local/bin:")
    assert cfg.max_collect_bytes > 6 * cfg.max_report_bytes


@pytest.mark.parametrize(
    "changes",
    [
        {"user": "owner"},
        {"user": "root"},
        {"caller": "root"},
        {"profiles": ("claude-impl",)},
        {"claude_accounts": ("someone",)},
        {"profiles": ("codex-scout", "codex-scout")},
        {"install_dir": "/Users/vibe/bin"},
        {"state_dir": "/Users/owner/state"},
        {"audit_log": "/tmp/agent-run-vibe.log"},
        {"install_dir": "relative/dir"},
        {"blocked_name_tokens": ("ws-mail",)},
        {"codex_models": ("GPT 6",)},
        {"max_runtime_s": 10},
        {"forbidden_groups": ()},
        {"forbidden_groups": ("staff;admin",)},
    ],
)
def test_invalid_config_rejected(changes: dict[str, Any]) -> None:
    with pytest.raises(pydantic.ValidationError):
        config(**changes)


# --- sudoers and plan --------------------------------------------------------------------


def test_sudoers_names_each_verb_without_further_arguments() -> None:
    text = render_sudoers(config())
    program = "/usr/local/libexec/agent-run-vibe/agent-run-vibe"
    for verb in ("start", "stop", "status", "collect", "cleanup"):
        assert f"{program} {verb}" in text
    assert "token-store" not in text  # root only
    assert "*" not in text  # no wildcard: the attempt id and the job come on stdin
    assert "owner ALL = (root) NOPASSWD: AGENT_RUN_VIBE" in text
    assert "env_reset, !setenv" in text
    rules = [line for line in text.splitlines() if "NOPASSWD" in line]
    assert rules == ["owner ALL = (root) NOPASSWD: AGENT_RUN_VIBE"]  # one rule, the agent account gets none


@pytest.mark.skipif(not Path("/usr/sbin/visudo").exists(), reason="needs visudo")
def test_sudoers_rule_passes_visudo(tmp_path: Path) -> None:
    rule = tmp_path / "agent-run-vibe"
    rule.write_text(render_sudoers(config()))
    rule.chmod(0o440)
    assert subprocess.run(["/usr/sbin/visudo", "-c", "-q", "-f", str(rule)], check=False).returncode == 0


def test_payload_carries_program_config_and_rule_and_no_secret() -> None:
    data = payload(config())
    contents = data["contents"]
    assert contents["program"].startswith("#!/usr/bin/python3 -I\n")
    assert json.loads(contents["config"])["profiles"] == ["codex-scout"]
    assert json.loads(contents["config"])["forbidden_groups"] == ["staff", "admin", "com.apple.access_ssh"]
    assert contents["sudoers"] == render_sudoers(config())
    command = host_command(config(), "status")
    encoded = command.rsplit(" ", 1)[-1]
    assert json.loads(base64.b64decode(encoded))["sudoers_path"] == "/private/etc/sudoers.d/agent-run-vibe"
    assert "contents" not in payload(config(enabled=False))


def test_converged_host_only_verifies() -> None:
    run = run_deploy_fake(deploy_agent_run_vibe, config(), responses={" status ": ["current"]})
    assert run.succeeded
    assert run.mutating_changed_ops == []
    assert len(run.executed_commands) == 1
    assert " verify " in run.executed_commands[0]


def test_drift_applies_then_verifies_and_a_failed_apply_stops() -> None:
    run = run_deploy_fake(deploy_agent_run_vibe, config(), responses={" status ": ["changed"]})
    assert run.succeeded
    assert [" apply " in c for c in run.executed_commands] == [True, False]
    failed = run_deploy_fake(
        deploy_agent_run_vibe,
        config(),
        responses={" status ": ["changed"], " apply ": {"success": False, "stderr": "fixture"}},
    )
    assert not failed.succeeded
    assert not any(" verify " in c for c in failed.executed_commands)


def test_disabled_removes_rule_and_program_only_when_present() -> None:
    run = run_deploy_fake(deploy_agent_run_vibe, config(enabled=False), responses={" disabled-status ": ["changed"]})
    assert run.succeeded
    assert [" disable " in c for c in run.executed_commands] == [True]
    gone = run_deploy_fake(deploy_agent_run_vibe, config(enabled=False), responses={" disabled-status ": ["current"]})
    assert gone.executed_commands == []


def test_disable_removes_the_rule_before_the_program(tmp_path: Path) -> None:
    host = load("agent_run_vibe_host")
    paths = {key: tmp_path / key for key in ("sudoers_path", "program", "config_path")}
    for path in paths.values():
        path.write_text("x")
    removed: list[str] = []
    real_unlink = os.unlink

    def unlink(path: Any) -> None:
        removed.append(Path(path).name)
        real_unlink(path)

    tokens = tmp_path / "state" / "tokens"
    tokens.mkdir(parents=True)
    (tokens / "claude-main").write_text("x")
    cfg = {key: str(path) for key, path in paths.items()} | {"state_dir": str(tmp_path / "state")}
    original = host.os.unlink
    host.os.unlink = unlink
    try:
        assert not host.disabled_current(cfg)
        host.disable(cfg)
    finally:
        host.os.unlink = original
    assert removed == ["sudoers_path", "program", "config_path", "claude-main"]
    assert host.disabled_current(cfg)


# --- the program -------------------------------------------------------------------------


@pytest.fixture
def prog() -> ModuleType:
    return load("agent_run_vibe")


def parse(prog: ModuleType, data: bytes, caller: str = "owner", **cfg: Any) -> dict[str, Any]:
    result: dict[str, Any] = prog.parse_spec(starter_cfg(**cfg), data, caller)
    return result


def test_spec_accepts_a_codex_scout(prog: ModuleType) -> None:
    assert parse(prog, spec())["profile"] == "codex-scout"


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (b"not json", 65),
        (json.dumps([1]).encode(), 65),
        (spec(extra="x"), 65),
        (spec(attempt="../../etc"), 64),
        (spec(run="../x"), 64),
        (spec(run="a..b"), 64),
        (spec(run="Upper"), 64),
        (spec(run="ws-mail-x"), 65),
        (spec(run="bookkeeping"), 65),
        (spec(brief=""), 65),
        (spec(brief="a\x00b"), 65),
        (spec(model="gpt-5"), 65),
        (spec(effort="low"), 65),
        (spec(profile="codex-impl"), 69),
        (spec(profile="claude-scout"), 69),
        (spec(profile="selfcheck"), 64),
        (spec(profile="selfcheck-sleep"), 64),
    ],
)
def test_spec_refusals(prog: ModuleType, data: bytes, code: int) -> None:
    with pytest.raises(prog.Refused) as refused:
        parse(prog, data)
    assert refused.value.code == code


def test_lane_tokens_are_whole_tokens(prog: ModuleType) -> None:
    assert parse(prog, spec(run="mailgun-relay-scout"))["run"] == "mailgun-relay-scout"
    with pytest.raises(prog.Refused):
        parse(prog, spec(run="scout.mail_x"))


def test_selfcheck_profiles_only_for_root(prog: ModuleType) -> None:
    assert parse(prog, spec(profile="selfcheck"), caller="root")["profile"] == "selfcheck"


def test_caller_check(prog: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = SimpleNamespace(pw_uid=501)
    monkeypatch.setattr(prog.pwd, "getpwnam", lambda name: owner)
    monkeypatch.setattr(prog.os, "geteuid", lambda: 0)
    cfg = starter_cfg()
    monkeypatch.delenv("SUDO_USER", raising=False)
    assert prog.check_caller(cfg) == "root"
    monkeypatch.setenv("SUDO_USER", "owner")
    monkeypatch.setenv("SUDO_UID", "501")
    assert prog.check_caller(cfg) == "owner"
    monkeypatch.setenv("SUDO_UID", "502")
    with pytest.raises(prog.Refused):
        prog.check_caller(cfg)
    monkeypatch.setenv("SUDO_USER", "other")
    monkeypatch.setenv("SUDO_UID", "501")
    with pytest.raises(prog.Refused):
        prog.check_caller(cfg)
    monkeypatch.setattr(prog.os, "geteuid", lambda: 501)
    with pytest.raises(prog.Refused):
        prog.check_caller(cfg)


def test_codex_scout_is_read_only_ephemeral_and_starts_as_the_account(prog: ModuleType) -> None:
    cfg = starter_cfg()
    ws = prog.workspace(cfg, "scout-x", ATTEMPT)
    assert ws == "/Users/vibe/workspaces/ws-scout-x-0b6c3f4e"
    command = prog.worker_command(cfg, json.loads(spec()), ws)
    assert command[:3] == ["/bin/launchctl", "asuser", "600"]
    assert command[3:9] == ["/usr/bin/sudo", "-n", "-u", "vibe", "/usr/bin/env", "-i"]
    env = [item for item in command if "=" in item.split("/")[0] and not item.startswith("-")]
    names = {item.split("=", 1)[0] for item in env if item[0].isupper()}
    assert names == {"HOME", "USER", "LOGNAME", "SHELL", "LANG", "PATH", "TMPDIR", "CODEX_HOME"}
    codex = command[command.index("/opt/homebrew/bin/codex") :]
    assert codex[1:3] == ["exec", "--ephemeral"]
    assert codex[codex.index("-s") + 1] == "read-only"
    assert "approval_policy=never" in codex
    assert codex[codex.index("-o") + 1] == ws + "/.agent-run/report.out"
    assert codex[-1] == "-"
    assert not any("bypass" in item or "danger" in item for item in command)


CLAUDE = {"profile": "claude-scout", "model": "claude-opus-5-6", "account": "claude-main"}
BOTH = ("codex-scout", "claude-scout")
TOKEN = "sk-ant-oat01-" + "x" * 40


@pytest.mark.parametrize(
    "changes",
    [{"model": "gpt-6.2-sol"}, {"effort": "max"}, {"account": "other"}, {"account": None}, {"account": "../x"}],
)
def test_claude_scout_spec(prog: ModuleType, changes: dict[str, Any]) -> None:
    assert parse(prog, spec(**CLAUDE), profiles=BOTH)["account"] == "claude-main"
    with pytest.raises(prog.Refused):
        parse(prog, spec(**{**CLAUDE, **changes}), profiles=BOTH)
    with pytest.raises(prog.Refused):
        parse(prog, spec(account="claude-main"), profiles=BOTH)  # a Codex job names none


def test_claude_scout_has_only_web_tools_and_its_token_is_on_no_command_line(prog: ModuleType, tmp_path: Path) -> None:
    fake = tmp_path / "claude"
    # Like the real one it reads its stdin from the start, where that can be rewound.
    fake.write_text(
        f"#!{sys.executable}\nimport os, sys\n"
        "try:\n    os.lseek(0, 0, 0)\nexcept OSError:\n    pass\n"
        "print('token=' + os.environ['CLAUDE_CODE_OAUTH_TOKEN'])\n"
        "print('brief=' + sys.stdin.read(), end='')\nsys.exit(int(os.environ.get('FAKE_RC', 0)))\n"
    )
    fake.chmod(0o755)
    cfg = starter_cfg(claude=str(fake))
    ws = tmp_path / "ws"
    (ws / ".agent-run").mkdir(parents=True)
    job = json.loads(spec(**CLAUDE, brief="line one\nline two"))
    command = prog.worker_command(cfg, job, str(ws))
    assert command[:3] == ["/bin/launchctl", "asuser", "600"]
    claude = command[command.index(str(fake)) :]
    assert claude[claude.index("--tools") + 1] == claude[claude.index("--allowedTools") + 1] == "WebSearch,WebFetch"
    assert claude[claude.index("--permission-mode") + 1] == "dontAsk"
    assert claude[claude.index("--setting-sources") + 1] == ""
    assert {"--strict-mcp-config", "--no-session-persistence", "--disable-slash-commands"} <= set(claude)
    assert f"CLAUDE_CONFIG_DIR={ws}/.agent-run/claude" in command
    assert not any("sk-ant" in item or "bypass" in item for item in command)
    # The shell part as it runs after the switch to the account.
    with tempfile.TemporaryFile() as stdin:
        stdin.write(prog.worker_input(job, TOKEN))
        stdin.seek(0)
        shell = command[command.index("/bin/sh") :]
        assert subprocess.run(shell, stdin=stdin, check=False).returncode == 0
        assert (ws / ".agent-run/report.out").read_text() == f"token={TOKEN}\nbrief=line one\nline two"
        stdin.seek(0)  # Claude's exit code is the worker's
        assert subprocess.run(shell, stdin=stdin, check=False, env={"FAKE_RC": "3"}).returncode == 3


CODE = {"profile": "claude-code", "model": "claude-opus-5-6", "account": "claude-main", "repo": "ephes/homepage"}
AUTHOR = {"name": "A Person", "email": "a@example.org"}
CODE_CFG: dict[str, Any] = {"profiles": ("codex-scout", "claude-scout", "claude-code"), "repo_owners": ["ephes"]}
CODE_CFG["private_repos"] = ["ephes/secret"]


@pytest.mark.parametrize(
    "changes",
    [
        {"repo": "other/homepage"},
        {"repo": "ephes/../x"},
        {"repo": "ephes/homepage\n"},
        {"repo": "https://github.com/ephes/homepage"},
        {"repo": None},
        {"base": "--upload-pack=x"},
        {"base": "a..b"},
        {"base": 1},
        {"author": {"name": "x"}},
        {"author": {"name": "x\ny", "email": "a@example.org"}},
        {"account": None},
    ],
)
def test_claude_code_spec(prog: ModuleType, changes: dict[str, Any]) -> None:
    job = {**CODE, "base": "develop", "author": AUTHOR}
    assert parse(prog, spec(**job), **CODE_CFG)["repo"] == "ephes/homepage"
    with pytest.raises(prog.Refused):
        parse(prog, spec(**{**job, **changes}), **CODE_CFG)
    with pytest.raises(prog.Refused):
        parse(prog, spec(**CLAUDE, repo="ephes/homepage"), **CODE_CFG)  # a scout names none


def test_claude_code_runs_every_command_in_claudes_sandbox(prog: ModuleType) -> None:
    ws = "/Users/vibe/workspaces/ws-x-0b6c3f4e"
    command = prog.worker_command(starter_cfg(**CODE_CFG), json.loads(spec(**CODE)), ws)
    assert command[command.index("agent-run-vibe") + 1 :][:2] == [ws + "/repo", ws + "/.agent-run/report.out"]
    assert {f"HOME={ws}/home", f"CLAUDE_CODE_TMPDIR={ws}/.agent-run/tmp"} <= set(command)
    assert command[command.index("--permission-mode") + 1] == "dontAsk"
    assert command[command.index("--setting-sources") + 1] == ""
    assert command[command.index("--add-dir") + 1] == ws + "/cache"
    settings = json.loads(command[command.index("--settings") + 1])
    box = settings["sandbox"]
    assert (box["enabled"], box["failIfUnavailable"], box["allowUnsandboxedCommands"]) == (True, True, False)
    assert box["excludedCommands"] == []
    # Claude's own zsh runs $HOME/.zshenv outside the sandbox: no command may write there.
    assert box["filesystem"]["denyWrite"] == [ws + "/home"]
    assert box["credentials"]["envVars"] == [{"name": "CLAUDE_CODE_OAUTH_TOKEN", "mode": "deny"}]
    assert box["network"]["strictAllowlist"] is True
    assert "pypi.org" in box["network"]["allowedDomains"]
    assert settings["permissions"]["blockReadsOutsideWorkingDirectories"] is True
    assert settings["permissions"]["blockWritesOutsideWorkingDirectories"] is True
    assert not any("bypass" in item for item in command)


@pytest.mark.parametrize(
    "changes",
    [{"repo": "ephes/homepage"}, {"source": 0}, {"source": True}, {"source": "9"}, {"source": 10**12}, {"base": ""}],
)
def test_code_is_sent_along_only_for_a_listed_private_repository(prog: ModuleType, changes: dict[str, Any]) -> None:
    job = {**CODE, "repo": "ephes/secret", "base": "main", "source": 9}
    assert parse(prog, spec(**job), **CODE_CFG)["source"] == 9
    with pytest.raises(prog.Refused):
        parse(prog, spec(**{**job, **changes}), **CODE_CFG)
    with pytest.raises(prog.Refused):
        parse(prog, spec(**job), **{**CODE_CFG, "private_repos": []})


@pytest.mark.parametrize("rest", [b"", b"PACK\n\x00" * 40000])
def test_the_job_is_the_first_line_and_the_code_goes_on_to_the_helper(
    prog: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rest: bytes
) -> None:
    (tmp_path / "in").write_bytes(b'{"a": 1}\n' + rest + b"not the caller's to send")
    fd, real = os.open(tmp_path / "in", os.O_RDONLY), os.read
    monkeypatch.setattr(prog.os, "read", lambda _fd, count: real(fd, count))
    line, read = prog.read_job(100)
    assert line == b'{"a": 1}'
    with open(tmp_path / "out", "wb") as pipe:
        prog.feed(read, len(rest), pipe)
    assert (tmp_path / "out").read_bytes() == rest
    os.lseek(fd, 0, os.SEEK_SET)
    with pytest.raises(prog.Refused):
        prog.read_job(5)
    os.close(fd)


def test_claude_code_needs_repo_owners() -> None:
    with pytest.raises(pydantic.ValidationError):
        config(profiles=("claude-code",), repo_owners=("ephes",), private_repos=("other/x",))
    with pytest.raises(pydantic.ValidationError):
        config(profiles=("claude-code",))
    cfg = config(profiles=("claude-code",), repo_owners=("ephes",))
    assert cfg.max_collect_bytes > config().max_collect_bytes + cfg.max_bundle_bytes


GIT = Path("/opt/homebrew/bin/git")


@pytest.mark.skipif(not (GIT.exists() and Path("/usr/bin/sandbox-exec").exists()), reason="macOS with Homebrew git")
def test_commits_come_back_as_a_bundle_and_the_clones_configuration_runs_nothing(
    prog: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}

    def git(where: Path, *args: str) -> str:
        identity = ["-c", "user.name=x", "-c", "user.email=x@example.org"]
        done = subprocess.run([GIT, *identity, "-C", where, *args], env=env, check=True, capture_output=True, text=True)
        return done.stdout.strip()

    source = tmp_path / "remote/ephes/demo.git"
    source.mkdir(parents=True)
    git(source, "init", "--quiet", "--initial-branch=main")
    (source / "a.txt").write_text("one\n")
    git(source, "add", ".")
    git(source, "commit", "--quiet", "-m", "one")
    home = tmp_path / "home/vibe"
    ws = home / "workspaces/ws-x-0b6c3f4e"
    (ws / ".agent-run").mkdir(parents=True)
    cfg = starter_cfg(home=str(home), git=str(GIT), clone_base=f"file://{tmp_path}/remote", clone_protocol="file")
    job = {"repo": "ephes/demo", "base": "", "branch": "impl/x", "author": AUTHOR}
    assert prog.helper_clone(cfg, str(ws), job) == 0
    code = {"base": capsys.readouterr().out.strip(), "branch": "impl/x"}
    clone = ws / "repo"
    assert code["base"] == git(source, "rev-parse", "HEAD")
    assert git(clone, "config", "--local", "user.email") == AUTHOR["email"]
    assert prog.collect_bundle(cfg, str(ws), code)["state"] == "none"

    (clone / "a.txt").write_text("two\n")
    git(clone, "commit", "--quiet", "-am", "two")
    marker = tmp_path / "ran"
    trap = tmp_path / "trap"
    trap.write_text(f"#!/bin/sh\ntouch {marker}\n")
    trap.chmod(0o755)
    (clone / ".gitattributes").write_text("* filter=trap\n")
    for key in ("core.fsmonitor", "filter.trap.clean", "uploadpack.packObjectsHook", "core.sshCommand", "core.pager"):
        git(clone, "config", key, str(trap))
    os.utime(clone / "a.txt", (1, 1))  # status has to look at the content, through the filter
    out = prog.collect_bundle(cfg, str(ws), code)
    assert (out["state"], out["head"], out["clean"]) == ("bundle", git(clone, "rev-parse", "impl/x"), False)
    marker.unlink(missing_ok=True)  # the plain git calls above may have run it
    assert prog.collect_bundle(cfg, str(ws), code)["data"] == out["data"]
    assert not marker.exists()
    bundle = tmp_path / "x.bundle"
    bundle.write_bytes(base64.b64decode(out["data"]))
    git(source, "fetch", "--quiet", str(bundle), "refs/heads/impl/x")
    assert git(source, "rev-parse", "FETCH_HEAD") == out["head"]
    assert prog.collect_bundle({**cfg, "max_bundle_bytes": 10}, str(ws), code)["state"] == "failed"


@pytest.mark.skipif(not GIT.exists(), reason="Homebrew git")
@pytest.mark.parametrize("missing", [0, 5])
def test_private_code_arrives_as_a_bundle_without_any_login(
    prog: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: int
) -> None:
    source, home = tmp_path / "source", tmp_path / "home/vibe"
    git = [str(GIT), "-C", str(source), "-c", "user.name=x", "-c", "user.email=x@example.org"]
    source.mkdir()
    for step in (["init", "-q", "-b", "trunk"], ["commit", "-q", "--allow-empty", "-m", "one"], ["tag", "v1"]):
        subprocess.run([*git, *step], check=True)
    subprocess.run([*git, "bundle", "create", "-q", str(tmp_path / "b"), "refs/heads/trunk", "--tags"], check=True)
    ws, rdir = home / "workspaces/ws-x-0b6c3f4e", tmp_path / "run"
    (ws / ".agent-run").mkdir(parents=True)
    rdir.mkdir()
    cfg = starter_cfg(home=str(home), git=str(GIT), uid=os.getuid())
    script = (
        "import json, runpy, sys; p = runpy.run_path(sys.argv[1]);"
        "sys.exit(p['helper_clone'](json.loads(sys.argv[2]), sys.argv[3], json.loads(sys.argv[4])))"
    )
    argv = [sys.executable, "-c", script, prog.__file__, json.dumps(cfg)]
    monkeypatch.setattr(prog, "helper", lambda cfg, verb, ws, job: [*argv, ws, json.dumps(job)])
    data = (tmp_path / "b").read_bytes()
    empty = os.open("/dev/null", os.O_RDONLY)
    real = os.read
    monkeypatch.setattr(prog.os, "read", lambda fd, count: real(empty if fd == 0 else fd, count))
    job = json.loads(spec(**{**CODE, "repo": "ephes/secret", "base": "trunk", "source": len(data), "author": AUTHOR}))
    args: Any = (cfg, job, str(ws), {"signal": None}, {}, str(rdir), data[: len(data) - missing])
    if missing:
        with pytest.raises(prog.Refused):
            prog.clone(*args)
        assert not (ws / "repo").exists()
        return
    code = prog.clone(*args)
    head = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    assert (code["base"], code["branch"]) == (head, "impl/" + job["run"])
    assert not (ws / "source.bundle").exists()
    config_text = (ws / "repo/.git/config").read_text()
    assert "https://github.com/ephes/secret.git" in config_text
    assert "bundle" not in config_text


def test_a_stop_while_cloning_ends_git_too(prog: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pid_file = tmp_path / "pid"
    script = f"sleep 60 & echo $! > {pid_file}; wait"
    monkeypatch.setattr(prog, "helper", lambda *args: ["/bin/sh", "-c", script])

    class Stop(dict[str, Any]):
        def __getitem__(self, key: str) -> Any:
            return signal.SIGTERM if pid_file.exists() and pid_file.read_text().strip() else None

    cfg = starter_cfg(uid=os.getuid())
    prog.clone(cfg, json.loads(spec(**CODE)), str(tmp_path), Stop(), {}, str(tmp_path))
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


def test_cleanup_removes_a_folder_without_write_permission(prog: ModuleType, tmp_path: Path) -> None:
    ws, outside = tmp_path / "ws-x", tmp_path / "outside"
    locked = ws / "repo/a/locked"
    locked.mkdir(parents=True)
    outside.mkdir(mode=0o500)
    (ws / "repo/link").symlink_to(outside)
    (locked / "file").write_text("x")
    locked.chmod(0o000)
    (ws / "repo/a").chmod(0o500)
    assert prog.helper_cleanup({}, str(ws)) == 0
    assert not ws.exists()
    assert outside.stat().st_mode & 0o777 == 0o500


def test_token_store(prog: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    logged: list[dict[str, Any]] = []
    monkeypatch.setattr(prog, "tokens_dir", lambda cfg: str(tmp_path))
    monkeypatch.setattr(prog, "audit", lambda cfg, **fields: logged.append(fields))
    monkeypatch.setattr(prog, "read_stdin", lambda limit: (TOKEN + "\n").encode())
    cfg = starter_cfg(profiles=BOTH)
    with pytest.raises(prog.Refused) as missing:
        prog.read_token(cfg, "claude-main")
    assert missing.value.code == 69
    assert prog.cmd_token_store(cfg, "root", "claude-main") == 0
    stored = tmp_path / "claude-main"
    assert (stored.read_text(), stored.stat().st_mode & 0o777) == (TOKEN + "\n", 0o600)
    assert [path.name for path in tmp_path.iterdir()] == ["claude-main"]
    assert "sk-ant" not in json.dumps(logged)
    with pytest.raises(prog.Refused):  # not root's file here
        prog.read_token(cfg, "claude-main")
    real = os.fstat
    monkeypatch.setattr(prog.os, "fstat", lambda fd: SimpleNamespace(st_uid=0, st_mode=real(fd).st_mode))
    assert prog.read_token(cfg, "claude-main") == TOKEN
    for bad_cfg, account in ((cfg, "../x"), (starter_cfg(), "claude-main")):
        with pytest.raises(prog.Refused):
            prog.cmd_token_store(bad_cfg, "root", account)
    monkeypatch.setattr(prog, "read_stdin", lambda limit: b"nonsense")
    with pytest.raises(prog.Refused):
        prog.cmd_token_store(cfg, "root", "claude-main")
    assert stored.read_text() == TOKEN + "\n"


def test_helpers_run_only_as_the_account_and_only_in_its_workspaces(
    prog: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = starter_cfg()
    monkeypatch.setattr(prog.os, "getuid", lambda: 0)
    monkeypatch.setattr(prog.os, "geteuid", lambda: 0)
    with pytest.raises(prog.Refused):
        prog.run_helper(cfg, "_cleanup", "/Users/vibe/workspaces/ws-x")
    monkeypatch.setattr(prog.os, "getuid", lambda: 600)
    monkeypatch.setattr(prog.os, "geteuid", lambda: 600)
    for path in (
        "/Users/vibe/workspaces",
        "/Users/vibe/workspaces/other",
        "/Users/owner/workspaces/ws-x",
        "/Users/vibe/workspaces/ws-x/../../.ssh",
    ):
        with pytest.raises(prog.Refused):
            prog.run_helper(cfg, "_cleanup", path)


def test_collect_reads_regular_files_only_and_caps_them(prog: ModuleType, tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_text("never")
    (tmp_path / "link").symlink_to(secret)
    assert "skipped" in prog.read_result_file(str(tmp_path / "link"), 100)
    assert prog.read_result_file(str(tmp_path / "missing"), 100) == {"skipped": "missing"}
    os.mkfifo(tmp_path / "fifo")
    assert prog.read_result_file(str(tmp_path / "fifo"), 100) == {"skipped": "not a regular file"}
    (tmp_path / "big").write_text("x" * 150)
    assert prog.read_result_file(str(tmp_path / "big"), 100) == {"text": "x" * 100, "truncated": True}
    (tmp_path / "ok").write_text("report")
    assert prog.read_result_file(str(tmp_path / "ok"), 100) == {"text": "report", "truncated": False}


def test_collect_writes_one_json_object(prog: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path / "ws-x"
    (ws / ".agent-run").mkdir(parents=True)
    (ws / ".agent-run" / "report.out").write_text("done")
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    assert prog.helper_collect(starter_cfg(), str(ws)) == 0
    assert json.loads(out.getvalue()) == {"files": {"report.out": {"text": "done", "truncated": False}}}


def test_members_are_group_descendants_and_known_processes_of_the_account(
    prog: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = starter_cfg()
    t = "Wed Dec 16 08:00:00 2026"
    record: dict[str, Any] = {"pgid": 4000, "leader_start": t}
    rows = [
        (4000, 3999, 4000, 0, 0.1, t),  # the sudo leader (root)
        (4001, 4000, 4000, 600, 2.0, t),  # codex
        (4002, 4001, 4100, 600, 1.0, t),  # a command in its own group
        (4003, 4002, 4100, 600, 1.0, t),  # its child
        (4004, 4002, 4100, 0, 0.0, t),  # a setuid child of the worker: never signalled
        (4005, 1, 4000, 600, 0.5, t),  # left behind, still in the group
        (9, 1, 9, 501, 5.0, t),  # someone else
        (4200, 1, 4200, 600, 1.0, t),  # another process of the account (its Happy daemon)
        (4300, 1, 4300, 600, 1.0, t),  # an orphan seen before as the worker's
        (4301, 4300, 4300, 600, 1.0, t),  # and its child
    ]
    monkeypatch.setattr(prog, "processes", lambda: rows)
    assert [row[0] for row in prog.members(cfg, record)] == [4000, 4001, 4002, 4003, 4005]
    record["known"] = {"4300": t, "4200": "another start"}
    assert [row[0] for row in prog.members(cfg, record)] == [4000, 4001, 4002, 4003, 4005, 4300, 4301]
    # The leader's pid now belongs to another process: its group is no longer the worker's,
    # but remembered processes (and their descendants) still are.
    reused = [(4000, 1, 4000, 0, 0.0, "another process"), *rows[1:]]
    assert [row[0] for row in prog.members(cfg, record, reused)] == [4300, 4301]
    record["known"]["4001"] = t
    assert [row[0] for row in prog.members(cfg, record, reused)] == [4001, 4002, 4003, 4300, 4301]


def test_remember_keeps_the_accounts_processes_but_not_the_leader(prog: ModuleType) -> None:
    known: dict[str, str] = {}
    rows = [(4000, 1, 4000, 0, 0.0, "a"), (4001, 4000, 4000, 600, 0.0, "b")]
    assert prog.remember(known, rows, 4000)
    assert known == {"4001": "b"}
    assert not prog.remember(known, rows, 4000)
    assert not prog.remember(known, [], 4000)
    # pid 4001 handed out again to a new worker process: its new start time counts
    assert prog.remember(known, [(4001, 4000, 4000, 600, 0.0, "c")], 4000)
    assert known == {"4001": "c"}


def test_stop_keeps_signalling_a_process_whose_parent_exited(prog: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = starter_cfg()
    t = "t"
    record: dict[str, Any] = {"pgid": 4000, "leader_start": t}
    scans = [
        [(4000, 1, 4000, 0, 0.0, t), (4001, 4000, 4000, 600, 0.0, t), (4100, 4001, 4100, 600, 0.0, t)],
        # codex ended on TERM; its command (own group, ignores TERM) now hangs below launchd
        [(4100, 1, 4100, 600, 0.0, t)],
    ]
    monkeypatch.setattr(prog, "processes", lambda: scans[0] if len(scans) == 1 else scans.pop(0))
    monkeypatch.setattr(prog.time, "sleep", lambda s: None)
    signals: list[tuple[int, int]] = []
    monkeypatch.setattr(prog.os, "kill", lambda pid, sig: signals.append((pid, sig)))
    assert not prog.stop_group(cfg, record, 0.01)
    assert (4100, 9) in signals  # still found after its parent was gone: KILL


def test_main_refuses_extra_arguments_and_unknown_verbs(prog: ModuleType) -> None:
    assert prog.main(["start", "extra"]) == 64
    assert prog.main(["exec"]) == 64
    assert prog.main([]) == 64
    assert prog.main(["_mkws"]) == 64


def test_program_is_valid_python_39() -> None:
    source = (FILES / "agent_run_vibe.py").read_text()
    compile(source, "agent_run_vibe.py", "exec")
    assert source.startswith("#!/usr/bin/python3 -I\n")
    # No syntax newer than the macOS system Python 3.9 (no match, no X | Y at runtime).
    assert "\nmatch " not in source


# --- review round 1 regressions ------------------------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {"install_dir": "/usr/local/libexec/agent run"},
        {"install_dir": "/usr/local/libexec/agent*"},
        {"install_dir": "/usr/local/libexec/a,b"},
        {"blocked_name_tokens": ("verify",)},
        {"blocked_name_tokens": ("vibe", "mail")},
    ],
)
def test_sudoers_unsafe_paths_and_verify_blocking_tokens_are_refused(changes: dict[str, Any]) -> None:
    with pytest.raises(pydantic.ValidationError):
        config(**changes)


def test_host_launcher_runs_python_isolated() -> None:
    assert host_command(config(), "status").startswith("/usr/bin/python3 -I -B -c ")


def test_names_with_a_trailing_newline_are_refused(prog: ModuleType) -> None:
    for data in (spec(run="scout\n"), spec(attempt=ATTEMPT + "\n")):
        with pytest.raises(prog.Refused):
            parse(prog, data)


@pytest.mark.skipif(os.geteuid() == 0, reason="the fixture must belong to another account than root")
def test_state_dirs_of_another_owner_are_refused(tmp_path: Path) -> None:
    host = load("agent_run_vibe_host")
    foreign = tmp_path / "state"
    foreign.mkdir(mode=0o700)  # owned by the test user, not root
    with pytest.raises(RuntimeError, match="not root's"):
        host.ensure_dir(str(foreign), 0o700)


@pytest.mark.skipif(os.geteuid() == 0, reason="the fixture must belong to another account than root")
def test_records_outside_a_root_directory_are_not_read(
    prog: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rdir = tmp_path / ATTEMPT
    rdir.mkdir(mode=0o700)
    (rdir / "record.json").write_text('{"pgid": 1}')
    monkeypatch.setattr(prog, "run_dir", lambda cfg, attempt: str(rdir))
    with pytest.raises(prog.Refused) as refused:
        prog.read_record(starter_cfg(), ATTEMPT)
    assert refused.value.code == 70


@pytest.fixture
def start_env(prog: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    import signal

    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    monkeypatch.setattr(prog, "state_root", lambda cfg: str(tmp_path))
    monkeypatch.setattr(prog, "start_time", lambda pid: "t")
    monkeypatch.setattr(prog, "audit", lambda cfg, **fields: None)
    monkeypatch.setattr(prog, "read_job", lambda limit: (spec(), b""))
    real_read = os.read  # only stdin: subprocess reads its own pipe to wait for the exec
    monkeypatch.setattr(prog.os, "read", lambda fd, count: b"" if fd == 0 else real_read(fd, count))
    monkeypatch.setattr(prog.os, "getgrouplist", lambda user, gid: [600, 12])
    monkeypatch.setattr(prog, "forbidden_gids", lambda cfg: {20, 80})
    yield {"cfg": starter_cfg(), "tmp": tmp_path}
    for sig, handler in saved.items():
        signal.signal(sig, handler)


def test_a_stop_during_the_start_launches_no_worker(
    prog: ModuleType, start_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import signal

    def make_workspace(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        os.kill(os.getpid(), signal.SIGTERM)  # `stop` arrives while the workspace is made
        return subprocess.CompletedProcess(args, 0, "", "")

    def popen(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the worker must not start")

    monkeypatch.setattr(prog.subprocess, "run", make_workspace)
    monkeypatch.setattr(prog.subprocess, "Popen", popen)
    assert prog.cmd_start(start_env["cfg"], "owner") == 128 + signal.SIGTERM
    record = json.loads((start_env["tmp"] / ATTEMPT / "record.json").read_text())
    assert record["state"] == "exited"
    assert record["workspace_made"] is True  # cleanup can still remove it


def test_the_worker_does_not_outlive_a_starter_error(
    prog: ModuleType, start_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(prog.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""))
    monkeypatch.setattr(prog, "worker_command", lambda cfg, spec, ws: ["/bin/sleep", "30"])
    started: list[Any] = []
    real_popen = subprocess.Popen

    def popen(*args: Any, **kwargs: Any) -> Any:
        child = real_popen(*args, **kwargs)
        started.append(child)
        return child

    real_write = prog.write_record

    def write_record(rdir: str, record: dict[str, Any]) -> None:
        if record.get("state") == "running":
            raise OSError("disk full")
        real_write(rdir, record)

    monkeypatch.setattr(prog.subprocess, "Popen", popen)
    monkeypatch.setattr(prog, "write_record", write_record)
    with pytest.raises(OSError, match="disk full"):
        prog.cmd_start(dict(start_env["cfg"], stop_grace_s=2), "owner")
    assert started[0].returncode == -9  # killed and reaped


def test_a_stop_while_the_brief_is_prepared_launches_no_worker(
    prog: ModuleType, start_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import signal
    import tempfile

    real = tempfile.TemporaryFile

    def brief_file(*args: Any, **kwargs: Any) -> Any:
        os.kill(os.getpid(), signal.SIGTERM)  # `stop` arrives after the workspace exists
        return real(*args, **kwargs)

    def popen(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the worker must not start")

    monkeypatch.setattr(prog.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""))
    monkeypatch.setattr(prog.tempfile, "TemporaryFile", brief_file)
    monkeypatch.setattr(prog.subprocess, "Popen", popen)
    assert prog.cmd_start(start_env["cfg"], "owner") == 128 + signal.SIGTERM


def test_a_finished_attempt_has_no_processes(prog: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    t = "t"
    rows = [(4000, 1, 4000, 600, 0.0, "a reused group id"), (4001, 1, 4000, 600, 0.0, t)]
    monkeypatch.setattr(prog, "processes", lambda: rows)
    record: dict[str, Any] = {"pgid": 4000, "leader_start": t, "state": "exited", "known": {"4001": t}}
    assert prog.members(starter_cfg(), record) == []
    record["left"] = True  # the starter could not end everything: still looked for
    assert [row[0] for row in prog.members(starter_cfg(), record)] == [4001]


def test_stop_sends_term_once_per_process(prog: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    t = "t"
    record: dict[str, Any] = {"pgid": 4000, "leader_start": t}
    first = [(4000, 1, 4000, 0, 0.0, t), (4001, 4000, 4000, 600, 0.0, t)]
    later = [*first, (4002, 4001, 4002, 600, 0.0, t)]
    scans = [first, later, later, later]
    monkeypatch.setattr(prog, "processes", lambda: scans.pop(0) if len(scans) > 1 else scans[0])
    monkeypatch.setattr(prog.time, "sleep", lambda s: None)
    signals: list[tuple[int, int]] = []
    monkeypatch.setattr(prog.os, "kill", lambda pid, sig: signals.append((pid, sig)))
    prog.stop_group(starter_cfg(), record, 0.05)
    terms = [pid for pid, sig in signals if sig == 15]
    assert sorted(terms) == [4000, 4001, 4002]  # the new child got TERM, nobody got it twice


def test_end_worker_remembers_descendants_before_the_kill(prog: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    t = "t"
    record: dict[str, Any] = {"pgid": 4000, "leader_start": t}
    before = [(4000, 1, 4000, 0, 0.0, t), (4001, 4000, 4000, 600, 0.0, t), (4100, 4001, 4100, 600, 0.0, t)]
    after = [(4100, 1, 4100, 600, 0.0, t)]  # the group is dead, its command was reparented
    scans = [before, after]
    monkeypatch.setattr(prog, "processes", lambda: scans.pop(0) if len(scans) > 1 else scans[0])
    monkeypatch.setattr(prog.time, "sleep", lambda s: None)
    monkeypatch.setattr(prog.os, "killpg", lambda pgid, sig: None)
    signals: list[tuple[int, int]] = []
    monkeypatch.setattr(prog.os, "kill", lambda pid, sig: signals.append((pid, sig)))
    child = SimpleNamespace(returncode=-9, pid=4000, wait=lambda: None)
    prog.end_worker(starter_cfg(), record, child, 0.05)
    assert (4100, 15) in signals


def test_start_refuses_while_the_account_is_in_staff(
    prog: ModuleType, start_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # A macOS update reset the account's primary group to staff: sudo would hand it to the worker.
    def never(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("nothing may run")

    monkeypatch.setattr(prog.os, "getgrouplist", lambda user, gid: [20, 12])
    monkeypatch.setattr(prog.subprocess, "run", never)
    monkeypatch.setattr(prog.subprocess, "Popen", never)
    with pytest.raises(prog.Refused, match=r"in forbidden group\(s\) 20; run `just deploy-one agent_user`") as refused:
        prog.cmd_start(start_env["cfg"], "owner")
    assert refused.value.code == prog.EX_UNAVAILABLE
    assert not (start_env["tmp"] / ATTEMPT).exists()  # no attempt record, no workspace
    # An older config.json without the key still refuses the defaults.
    cfg = {k: v for k, v in start_env["cfg"].items() if k != "forbidden_groups"}
    with pytest.raises(prog.Refused, match="forbidden group"):
        prog.check_groups(cfg)


def test_forbidden_groups_compare_by_gid(prog: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    import grp

    seen: list[tuple[str, int]] = []

    def grouplist(user: str, gid: int) -> list[int]:
        seen.append((user, gid))
        return [20, 12]

    # An alias name resolves to the same GID: the check compares numbers, not names.
    gids = {"staff": 20, "admin": 80, "staff-alias": 20}

    def getgrnam(name: str) -> Any:
        if name not in gids:
            raise KeyError(name)
        return grp.struct_group((name, "*", gids[name], []))

    monkeypatch.setattr(prog.os, "getgrouplist", grouplist)
    monkeypatch.setattr(prog.grp, "getgrnam", getgrnam)
    assert prog.forbidden_gids({"forbidden_groups": ["staff-alias", "missing"]}) == {20}
    assert prog.forbidden_gids({}) == {20, 80}  # an older config.json: the defaults
    with pytest.raises(prog.Refused, match="forbidden group"):
        prog.check_groups(starter_cfg(gid=20, forbidden_groups=["staff-alias"]))
    assert seen == [("vibe", 20)]
    prog.check_groups(starter_cfg(forbidden_groups=["admin"]))  # 80 not held: passes
