"""Remote Happy Agent connections in the owner's happy.toml: block, merge, secrets, checks."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
import platform
import pwd
import shutil
import socket
import subprocess
import tempfile
import tomllib
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import patch

import pydantic
import pytest

from ops_deploy.services.happy_connections import HappyConnection, HappyConnectionsConfig, deploy_happy_connections
from ops_deploy.services.happy_connections.deploy import BEGIN, END, host_command, public_config, render_block
from ops_deploy.testing import run_deploy_fake

ROOT = Path(__file__).resolve().parents[1]
HOST = ROOT / "src/ops_deploy/services/happy_connections/files/happy_connections_host.py"
TOKEN = "T" * 42 + "k"
ADDRESS = "tc" + "Ab-_" * 30
SECRETS = {"vibe-studio_address": ADDRESS, "vibe-studio_token": TOKEN}
STATIC = '[defaults]\nprovider = "claude"\n\n[feature.tailcat]\nenabled = true\n'


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("happy_connections_host_test", HOST)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def config(**changes: Any) -> HappyConnectionsConfig:
    values: dict[str, Any] = {
        "owner": "owner",
        "connections": (HappyConnection(id="vibe-studio", name="vibe@studio"),),
    }
    values.update(changes)
    return HappyConnectionsConfig(**values)


def test_block_is_valid_toml_and_holds_each_connection() -> None:
    block = render_block(config(), SECRETS)
    assert block.startswith(BEGIN + "\n")
    assert block.endswith(END + "\n")
    parsed = tomllib.loads(STATIC + "\n" + block)
    assert parsed["connections"] == {
        "vibe-studio": {"name": "vibe@studio", "address": ADDRESS, "port": 24779, "token": TOKEN}
    }


def test_defaults_follow_the_owner() -> None:
    cfg = config()
    assert str(cfg.home) == "/Users/owner"
    assert str(cfg.config_path) == "/Users/owner/Happy/Config/happy.toml"


@pytest.mark.parametrize(
    "changes",
    [
        {"owner": "root"},
        {"config_path": "/etc/happy.toml"},
        {"config_path": "/Users/owner/../x/happy.toml"},
        {"connections": (HappyConnection(id="a", name="A"), HappyConnection(id="a", name="B"))},
    ],
)
def test_invalid_config_rejected(changes: dict[str, Any]) -> None:
    with pytest.raises(pydantic.ValidationError):
        config(**changes)


@pytest.mark.parametrize("value", ["", "Bad Id", "-x", "x" * 65])
def test_connection_ids_follow_happy(value: str) -> None:
    with pytest.raises(pydantic.ValidationError):
        HappyConnection(id=value, name="n")


@pytest.mark.parametrize(
    "secrets",
    [
        {},
        {"vibe-studio_address": ADDRESS},
        {"vibe-studio_address": ADDRESS, "vibe-studio_token": "short"},
        {"vibe-studio_address": 'with"quote', "vibe-studio_token": TOKEN},
        {"vibe-studio_address": "", "vibe-studio_token": TOKEN},
    ],
)
def test_missing_or_malformed_secrets_are_refused(secrets: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="vibe-studio"):
        render_block(config(), secrets)


def test_disabled_or_empty_renders_no_block() -> None:
    assert render_block(config(enabled=False), {}) == ""
    assert render_block(config(connections=()), {}) == ""
    assert public_config(config(enabled=False), "")["connections"] == []


def test_secrets_never_reach_a_command_line() -> None:
    run = run_deploy_fake(deploy_happy_connections, config(), SECRETS, responses={" status ": ["changed"]})
    assert run.succeeded
    assert [" apply " in c for c in run.executed_commands] == [True, False]
    assert " verify " in run.executed_commands[1]
    for command in run.executed_commands + run.fact_commands:
        for secret in (TOKEN, ADDRESS):
            assert secret not in command
            decoded = base64.b64decode(command.split()[-1].strip("'")).decode()
            assert secret not in decoded


def test_converged_host_only_checks() -> None:
    run = run_deploy_fake(deploy_happy_connections, config(), SECRETS, responses={" status ": ["current"]})
    assert run.succeeded
    assert run.mutating_changed_ops == []
    assert len(run.executed_commands) == 1
    assert " verify " in run.executed_commands[0]


def test_disabled_removes_the_block_without_secrets_or_a_check() -> None:
    run = run_deploy_fake(deploy_happy_connections, config(enabled=False), {}, responses={" status ": ["changed"]})
    assert run.succeeded
    assert len(run.executed_commands) == 1
    assert " apply " in run.executed_commands[0]


def test_host_program_starts_itself_again_from_its_launcher() -> None:
    command = host_command(public_config(config(), ""), "status")
    launcher = command.split(" -c ")[1].rsplit(" status ", 1)[0].strip("'")
    assert launcher.startswith("import base64;SOURCE=")
    assert "SOURCE" in HOST.read_text()


# --- the merge ----------------------------------------------------------------


def block(name: str = "vibe@studio") -> str:
    return render_block(config(connections=(HappyConnection(id="vibe-studio", name=name),)), SECRETS)


def test_merge_appends_after_a_blank_line_and_keeps_everything_else() -> None:
    host = load()
    # The layout chezmoi's modify template renders: static text, a blank line, the block.
    assert host.merged(STATIC, block()) == STATIC + "\n" + block()
    assert host.merged(STATIC.rstrip("\n"), block()) == STATIC + "\n" + block()
    assert host.merged("", block()) == block()
    crlf = STATIC.replace("\n", "\r\n")
    assert host.merged(crlf, block()) == crlf + "\n" + block()
    assert host.merged(STATIC + "\n\n", block()) == STATIC + "\n\n\n" + block()


def test_merge_replaces_the_block_in_place_and_is_idempotent() -> None:
    host = load()
    tail = "\n[extra]\nkey = 1\n"
    first = host.merged(STATIC, block()) + tail
    second = host.merged(first, block("vibe (renamed)"))
    assert second == STATIC + "\n" + block("vibe (renamed)") + tail
    assert host.merged(second, block("vibe (renamed)")) == second


def test_merge_removes_the_block_and_its_blank_line() -> None:
    host = load()
    assert host.merged(STATIC + "\n" + block(), "") == STATIC
    assert host.merged(STATIC, "") == STATIC


@pytest.mark.parametrize(
    "text",
    [
        STATIC + BEGIN + "\n",
        STATIC + END + "\n" + BEGIN + "\n",
        STATIC + BEGIN + "\n" + END + "\n" + BEGIN + "\n" + END + "\n",
        STATIC + "\n" + block().replace(END, END + " (old)"),
        STATIC + "\n" + block().replace(BEGIN, "  " + BEGIN),
        STATIC + "\n" + block() + "# " + END + "\n",
        # CR before LF, or a bare CR at the end: not an LF marker line (chezmoi agrees).
        (STATIC + "\n" + block()).replace("\n", "\r\n"),
        STATIC + "\n" + block().rstrip("\n") + "\r",
        'name = "' + BEGIN + '"\n' + STATIC,
    ],
)
def test_broken_markers_are_refused(text: str) -> None:
    with pytest.raises(RuntimeError, match="markers"):
        load().merged(text, block())


def test_a_name_with_marker_text_is_refused_before_anything_is_planned() -> None:
    with pytest.raises(ValueError, match="marker"):
        block("x " + END)


@pytest.mark.parametrize(
    "text",
    [
        "[connections.vibe-studio]\nname = 'x'\n",
        '["connections".vibe-studio]\nname = "x"\n',
        '["connect' + chr(92) + 'u0069ons".vibe-studio]\nname = "x"\n',
        '[connections]\nvibe-studio = { name = "x" }\n',
        'connections.vibe-studio.name = "x"\n',
        '[[connections.vibe-studio]]\nname = "x"\n',
        'connections.vibe-studio."x=y" = 1\n',
    ],
)
def test_a_managed_id_outside_the_block_is_refused_in_any_spelling(text: str) -> None:
    host = load()
    with pytest.raises(RuntimeError, match=r"outside the managed block"):
        host.check_outside(text + STATIC, ["vibe-studio"])
    # Removing the block never needs the check, and other IDs are fine.
    assert host.merged(text + STATIC + "\n" + block(), "") == text + STATIC
    host.check_outside(text + STATIC, ["other"])


def test_lines_inside_values_are_not_read_as_tables() -> None:
    text = 'x = [\n  [1, 2],\n]\ns = """\n[connections.vibe-studio]\n"""\n' + STATIC
    load().check_outside(text, ["vibe-studio"])


def test_invalid_toml_outside_the_block_is_refused() -> None:
    with pytest.raises(RuntimeError, match="not valid TOML"):
        load().check_outside("[defaults\n", ["vibe-studio"])


def test_crlf_text_outside_the_markers_is_kept() -> None:
    host = load()
    crlf = STATIC.replace("\n", "\r\n")
    merged = host.merged(crlf, block())
    assert host.merged(merged, block("other")) == crlf + "\n" + block("other")


# --- status, apply and verify as the owner ------------------------------------


def owner_cfg(tmp_path: Path, wanted: str) -> dict[str, Any]:
    me = pwd.getpwuid(os.geteuid()).pw_name
    cfg = config(owner=me, home=str(tmp_path), config_path=str(tmp_path / "Happy/Config/happy.toml"))
    return public_config(cfg, wanted)


@pytest.mark.skipif(
    platform.system() != "Darwin" or os.geteuid() == 0 or not Path("/opt/homebrew/bin/python3").exists(),
    reason="runs as a non-root macOS owner with Homebrew Python",
)
def test_host_program_converges_through_a_symlink_as_the_owner(tmp_path: Path) -> None:
    real = tmp_path / ".config/happy/happy.toml"
    real.parent.mkdir(parents=True)
    real.parent.chmod(0o700)
    real.write_text(STATIC)
    real.chmod(0o600)
    (tmp_path / "Happy/Config").mkdir(parents=True)
    (tmp_path / "Happy/Config/happy.toml").symlink_to(real)
    wanted = block()
    public = owner_cfg(tmp_path, wanted)

    def run(action: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
        command = host_command(public, action)
        return subprocess.run(["/bin/sh", "-c", command], input=stdin, capture_output=True, text=True, check=False)

    assert run("status").stdout.strip() == "changed"
    applied = run("apply", json.dumps({"block": wanted}) + "\n")
    assert applied.returncode == 0, applied.stderr
    assert TOKEN not in applied.stdout + applied.stderr
    assert real.read_text() == STATIC + "\n" + wanted
    assert oct(real.stat().st_mode & 0o777) == "0o600"
    assert (tmp_path / "Happy/Config/happy.toml").is_symlink()
    assert run("status").stdout.strip() == "current"
    tampered = run("apply", json.dumps({"block": wanted.replace(TOKEN, "X" * 43)}) + "\n")
    assert tampered.returncode != 0
    assert "planned hash" in tampered.stderr
    assert real.read_text() == STATIC + "\n" + wanted
    # The owner's daemon is not running here: the check says so and passes.
    checked = run("verify")
    assert checked.returncode == 0, checked.stderr
    assert "not running" in checked.stdout
    # A missing interpreter is named, not hidden.
    missing = dict(public, python=str(tmp_path / "no-python"))
    failed = subprocess.run(
        ["/bin/sh", "-c", host_command(missing, "status")], capture_output=True, text=True, check=False
    )
    assert failed.returncode != 0
    assert "a Python with tomllib" in failed.stderr


def test_status_compares_the_block_by_hash_and_the_mode(tmp_path: Path) -> None:
    host = load()
    path = tmp_path / "happy.toml"
    path.write_text(STATIC + "\n" + block())
    path.chmod(0o600)
    cfg = {
        "config_path": str(path),
        "owner": "o",
        "connections": [{"id": "vibe-studio", "name": "vibe@studio"}],
        "block_sha256": hashlib.sha256(block().encode()).hexdigest(),
    }
    acl: list[str] = []
    with (
        # ACLs are macOS-only; the Darwin test below uses the real tools.
        patch.object(host, "has_acl", return_value=False),
        patch.object(host.subprocess, "run", side_effect=lambda argv, **kw: acl.append(argv[-1])),
    ):
        assert host.current(cfg)
        assert not host.current(dict(cfg, block_sha256=hashlib.sha256(block("other").encode()).hexdigest()))
        assert not host.current(dict(cfg, block_sha256=hashlib.sha256(b"").hexdigest()))
        # A token-bearing file others can read is not converged; apply repairs the mode only.
        path.chmod(0o644)
        assert not host.current(cfg)
        host.apply(cfg, {"block": block()})
        assert oct(path.stat().st_mode & 0o777) == "0o600"
        assert acl == [str(path)]
        assert path.read_text() == STATIC + "\n" + block()
        assert host.current(cfg)
        missing = dict(cfg, config_path=str(tmp_path / "missing.toml"))
        assert host.current(dict(missing, block_sha256=hashlib.sha256(b"").hexdigest()))
        assert not host.current(missing)
        # A conflicting table outside the block stops the status, not only the write.
        path.write_text(STATIC + '["connections".vibe-studio]\nname = "x"\n\n' + block())
        with pytest.raises(RuntimeError, match="outside the managed block"):
            host.current(cfg)


def status_cfg(path: Path, wanted_block: str) -> dict[str, Any]:
    return {
        "config_path": str(path),
        "owner": "o",
        "connections": [{"id": "vibe-studio", "name": "vibe@studio"}] if wanted_block else [],
        "block_sha256": hashlib.sha256(wanted_block.encode()).hexdigest(),
    }


def test_status_reads_the_whole_file_as_toml(tmp_path: Path) -> None:
    # Table scope runs on past END: a key after it lands in the managed table.
    host = load()
    path = tmp_path / "happy.toml"
    path.write_text(STATIC + "\n" + block() + 'name = "again"\n')
    path.chmod(0o600)
    with patch.object(host, "has_acl", return_value=False), pytest.raises(RuntimeError, match="not valid TOML"):
        host.current(status_cfg(path, block()))


def test_a_removal_that_breaks_the_file_is_refused(tmp_path: Path) -> None:
    host = load()
    path = tmp_path / "happy.toml"
    original = STATIC + "\n" + block() + "enabled = false\n"
    path.write_text(original)
    path.chmod(0o600)
    tmp_path.chmod(0o700)
    with (
        patch.object(host, "has_acl", return_value=False),
        pytest.raises(RuntimeError, match="without the block is not valid TOML"),
    ):
        host.apply(status_cfg(path, ""), {"block": ""})
    assert path.read_text() == original


def test_the_directory_must_be_private_before_a_temporary_file(tmp_path: Path) -> None:
    host = load()
    path = tmp_path / "happy.toml"
    path.write_text(STATIC)
    tmp_path.chmod(0o755)
    with patch.object(host, "has_acl", return_value=False), pytest.raises(RuntimeError, match="0700, no ACL"):
        host.apply(status_cfg(path, block()), {"block": block()})
    assert path.read_text() == STATIC


def test_the_interpreter_handoff_happens_once(tmp_path: Path) -> None:
    host = load()
    setattr(host, "SOURCE", "")  # noqa: B010 - set by the launcher on a host
    me = pwd.getpwuid(os.geteuid())
    cfg = {
        "owner": me.pw_name,
        "home": str(tmp_path),
        "python": "/usr/bin/python3",
        "health_timeout": 5,
        "connections": [],
    }
    with (
        patch.object(host, "has_tomllib", return_value=False),
        patch.dict(os.environ, {"HAPPY_CONNECTIONS_HANDOFF": "1"}),
        pytest.raises(RuntimeError, match="has no tomllib"),
    ):
        host.delegated(cfg, "status", "e30=", b"")


@pytest.mark.skipif(platform.system() != "Darwin", reason="macOS ACLs")
def test_an_acl_makes_the_file_not_private_and_apply_removes_it(tmp_path: Path) -> None:
    host = load()
    path = tmp_path / "happy.toml"
    path.write_text(STATIC + "\n" + block())
    path.chmod(0o600)
    cfg = {
        "config_path": str(path),
        "owner": "o",
        "connections": [{"id": "vibe-studio", "name": "vibe@studio"}],
        "block_sha256": hashlib.sha256(block().encode()).hexdigest(),
    }
    assert host.current(cfg)
    subprocess.run(["/bin/chmod", "+a", "everyone allow read", str(path)], check=True)
    assert not host.current(cfg)
    host.apply(cfg, {"block": block()})
    assert host.current(cfg)
    assert not host.has_acl(str(path))
    # The temporary file is private before the first byte: an inheriting
    # directory ACL never reaches the token.
    subprocess.run(["/bin/chmod", "+a", "everyone allow read,file_inherit", str(tmp_path)], check=True)
    # A directory with an ACL gets no temporary file at all.
    with pytest.raises(RuntimeError, match="0700, no ACL"):
        host.apply(dict(cfg, block_sha256=hashlib.sha256(block("new").encode()).hexdigest()), {"block": block("new")})
    assert not host.has_acl(str(path))


class Daemon:
    """The owner's daemon as the host program's ``api`` sees it."""

    def __init__(self, live: dict[str, str], health: dict[str, tuple[int, dict[str, Any]]]) -> None:
        self.live = live
        self.health = health

    def __call__(self, cfg: Any, path: str, timeout: float) -> tuple[int, dict[str, Any]]:
        if path == "/v0/connections":
            return 200, {"connections": [{"id": k, "name": v} for k, v in self.live.items()]}
        connection_id = path.split("/")[3]
        return self.health.get(connection_id, (503, {"code": "remote_unavailable"}))


@pytest.fixture
def short_home() -> Any:
    # AF_UNIX paths are limited to about 100 bytes; pytest's tmp_path is longer.
    home = Path(tempfile.mkdtemp(prefix="hc-", dir="/tmp"))
    yield home
    shutil.rmtree(home)


@pytest.fixture
def wanted(short_home: Path) -> dict[str, Any]:
    tmp_path = short_home
    agent = tmp_path / ".happy/agent"
    agent.mkdir(parents=True)
    config = tmp_path / "happy.toml"
    config.write_text(STATIC)
    (agent / "daemon.pid").write_text("1\n")
    # A socket file nobody listens on, as a stopped daemon leaves it.
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(agent / "server.sock"))
    stale.close()
    (agent / "token").write_text("owner-token\n")
    # The daemon started after the last write of happy.toml.
    os.utime(config, (1000, 1000))
    os.utime(agent / "daemon.pid", (2000, 2000))
    return {
        "owner": "o",
        "home": str(tmp_path),
        "config_path": str(config),
        "health_timeout": 1,
        "connections": [{"id": "vibe-studio", "name": "vibe@studio"}],
    }


def test_verify_passes_a_loaded_ready_remote(wanted: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> None:
    host = load()
    daemon = Daemon({"vibe-studio": "vibe@studio"}, {"vibe-studio": (200, {"status": "ready"})})
    with patch.object(host, "api", daemon):
        host.verify(wanted)
    out = capsys.readouterr().out
    assert "vibe-studio: ok, remote ready" in out
    assert "reload" not in out


def test_verify_asks_for_a_reload_when_the_entry_is_not_loaded(
    wanted: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    host = load()
    with (
        patch.object(host, "api", Daemon({"atlas": "Atlas"}, {})),
    ):
        host.verify(wanted)
    out = capsys.readouterr().out
    assert "not loaded yet" in out
    assert "reload Happy Agent from Happy Desktop" in out


def test_verify_asks_for_a_reload_after_a_change_under_the_same_id(
    wanted: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    # A new token or address with ID and name unchanged: the daemon still runs the old one.
    host = load()
    os.utime(wanted["config_path"], (3000, 3000))
    with (
        patch.object(host, "api", Daemon({"vibe-studio": "vibe@studio"}, {})),
    ):
        host.verify(wanted)
    out = capsys.readouterr().out
    assert "loaded from an older happy.toml" in out
    assert "reload Happy Agent from Happy Desktop" in out


def test_verify_fails_for_a_loaded_remote_that_does_not_answer(
    wanted: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    host = load()
    with (
        patch.object(host, "api", Daemon({"vibe-studio": "vibe@studio"}, {})),
        pytest.raises(RuntimeError, match="vibe-studio"),
    ):
        host.verify(wanted)
    assert "remote_unavailable" in capsys.readouterr().out


@pytest.mark.parametrize("socket_left", [False, True])
def test_verify_passes_when_the_owner_daemon_is_not_running(
    wanted: dict[str, Any], capsys: pytest.CaptureFixture[str], socket_left: bool
) -> None:
    host = load()
    if not socket_left:
        (Path(wanted["home"]) / ".happy/agent/server.sock").unlink()

    host.verify(wanted)
    assert "not running" in capsys.readouterr().out


def test_verify_fails_for_a_running_daemon_without_its_token(wanted: dict[str, Any]) -> None:
    (Path(wanted["home"]) / ".happy/agent/token").unlink()
    # A daemon that listens: the connection succeeds, the token read fails.
    agent = Path(wanted["home"]) / ".happy/agent"
    (agent / "server.sock").unlink()
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(agent / "server.sock"))
    server.listen(1)
    try:
        with pytest.raises(RuntimeError, match="did not answer"):
            load().verify(wanted)
    finally:
        server.close()


def test_verify_checks_runtime_overrides_even_when_the_daemon_is_off(wanted: dict[str, Any]) -> None:
    agent = Path(wanted["home"]) / ".happy/agent"
    (agent / "server.sock").unlink()
    (agent / "runtime.toml").write_text('[connections.vibe-studio]\nname = "old"\n')
    with pytest.raises(RuntimeError, match=r"runtime\.toml has its own"):
        load().verify(wanted)


def test_verify_refuses_malformed_roster_entries(wanted: dict[str, Any]) -> None:
    host = load()
    bad = (
        [None],
        [{"id": "vibe-studio", "name": 42}],
        [{"id": "vibe-studio", "name": "a"}, {"id": "vibe-studio", "name": "b"}],
    )
    for items in bad:
        with (
            patch.object(host, "api", lambda cfg, path, timeout, items=items: (200, {"connections": items})),
            pytest.raises(RuntimeError, match=r"unreadable roster|twice"),
        ):
            host.verify(wanted)


def test_verify_fails_for_a_daemon_that_hangs_or_answers_garbage(wanted: dict[str, Any]) -> None:
    host = load()

    def hangs(cfg: Any, path: str, timeout: float) -> tuple[int, dict[str, Any]]:
        raise TimeoutError

    with (
        patch.object(host, "api", hangs),
        pytest.raises(RuntimeError, match="did not answer"),
    ):
        host.verify(wanted)
    with (
        patch.object(host, "api", lambda cfg, path, timeout: (200, {})),
        pytest.raises(RuntimeError, match=r"unreadable roster"),
    ):
        host.verify(wanted)


def test_verify_refuses_a_runtime_entry_that_overrides_the_block(wanted: dict[str, Any]) -> None:
    host = load()
    runtime = Path(wanted["home"]) / ".happy/agent/runtime.toml"
    runtime.write_text('[node]\nname = "studio"\n\n[connections.vibe-studio]\nname = "old"\n')
    with (
        patch.object(host, "api", Daemon({"vibe-studio": "old"}, {})),
        pytest.raises(RuntimeError, match=r"runtime\.toml has its own"),
    ):
        host.verify(wanted)
    runtime.write_text('[connections.atlas]\nname = "Atlas"\n')
    daemon = Daemon({"vibe-studio": "vibe@studio"}, {"vibe-studio": (200, {"status": "ready"})})
    with patch.object(host, "api", daemon):
        host.verify(wanted)


def test_health_requests_stay_within_the_timeout(wanted: dict[str, Any]) -> None:
    host = load()
    seen: list[float] = []
    now = [100.0]

    def slow(cfg: Any, path: str, timeout: float) -> tuple[int, dict[str, Any]]:
        seen.append(timeout)
        now[0] += 0.5
        return 503, {}

    clock = SimpleNamespace(monotonic=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds))
    with patch.object(host, "api", slow), patch.object(host, "time", clock):
        assert host.remote_ready(dict(wanted, health_timeout=5), "vibe-studio")[0] is False
    # A request every 3 s, each bounded by what is left of the budget; none starts after it.
    assert seen == [5.0, 1.5]
    assert now[0] == 105.0
    seen.clear()
    with patch.object(host, "api", slow):
        assert host.remote_ready(dict(wanted, health_timeout=0), "vibe-studio")[0] is False
    assert seen == []


def test_host_program_refuses_a_foreign_account(tmp_path: Path) -> None:
    host = load()
    setattr(host, "SOURCE", "")  # noqa: B010 - set by the launcher on a host
    me = pwd.getpwuid(os.geteuid())
    with (
        patch.object(host.pwd, "getpwnam", return_value=me),
        patch.object(host.os, "geteuid", return_value=me.pw_uid + 1 if me.pw_uid else 4242),
        pytest.raises(RuntimeError, match="runs as root or as"),
    ):
        host.delegated({"owner": "o", "home": str(tmp_path)}, "status", "e30=", b"")


def test_a_mode_repair_still_validates_the_whole_file(tmp_path: Path) -> None:
    host = load()
    path = tmp_path / "happy.toml"
    broken = STATIC + "\n" + block() + 'name = "again"\n'
    path.write_text(broken)
    path.chmod(0o644)
    tmp_path.chmod(0o700)
    with patch.object(host, "has_acl", return_value=False):
        # Status reports changed (mode) before it parses; apply refuses.
        with pytest.raises(RuntimeError, match="not valid TOML"):
            host.apply(status_cfg(path, block()), {"block": block()})
        assert path.read_text() == broken
        # A stale block that does not parse is replaced, not a planning error.
        path.write_text(STATIC + "\n" + block().replace("port = 24779", "port = ="))
        assert host.current(status_cfg(path, block())) is False
