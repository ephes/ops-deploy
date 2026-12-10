import datetime as dt
import importlib.util
import json
import shlex
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar
from urllib.request import Request, urlopen

import pytest

from ops_deploy.core.templates import render
from ops_deploy.services.voice_session_proxy import VoiceSessionProxyConfig, deploy_voice_session_proxy
from ops_deploy.services.voice_session_proxy.deploy import ROOT, TEMPLATE_PACKAGE
from ops_deploy.testing import run_deploy_fake

from . import fakehost

SCRIPT = ROOT / "files/voice_session_proxy.py"
HOST_DATA = {"ssh_hostname": "macmini.example.invalid", "ssh_user": "deploy"}
HA_SYSTEM = (
    "You answer questions from the family's shared voice satellite.\n"
    "Current time is 15:42:07. Today's date is 2026-11-25.\n"
)


def _load_proxy() -> Any:
    spec = importlib.util.spec_from_file_location("voice_session_proxy", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


proxy = _load_proxy()


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (dt.datetime(2026, 11, 25, 15, 0), "voice-wohnzimmer-2026-11-25"),
        (dt.datetime(2026, 11, 26, 3, 59), "voice-wohnzimmer-2026-11-25"),
        (dt.datetime(2026, 11, 26, 4, 0), "voice-wohnzimmer-2026-11-26"),
    ],
)
def test_session_day_rolls_over_at_rollover_hour(now: dt.datetime, expected: str) -> None:
    assert proxy.session_user("voice-wohnzimmer", now, 4) == expected


def test_rewrite_keeps_system_without_time_and_only_the_last_user_turn() -> None:
    payload = {
        "model": "openclaw",
        "user": "01HACONVERSATIONID",
        "stream": True,
        "messages": [
            {"role": "system", "content": HA_SYSTEM},
            {"role": "user", "content": "Wie hoch ist die Zugspitze?"},
            {"role": "assistant", "content": "2962 Meter."},
            {"role": "user", "content": "Und der Watzmann?"},
        ],
    }

    out = proxy.rewrite_chat_request(payload, "voice-wohnzimmer-2026-11-25")

    assert out["user"] == "voice-wohnzimmer-2026-11-25"
    assert out["stream"] is True
    assert out["messages"] == [
        {"role": "system", "content": "You answer questions from the family's shared voice satellite."},
        {"role": "user", "content": "Und der Watzmann?"},
    ]
    assert payload["user"] == "01HACONVERSATIONID"  # input not mutated


@pytest.mark.parametrize(
    "messages",
    [
        [],
        [{"role": "user", "content": "x"}, {"role": "tool", "content": "y", "tool_call_id": "1"}],
        "not a list",
    ],
)
def test_rewrite_leaves_unusual_requests_alone(messages: Any) -> None:
    payload = {"model": "openclaw", "user": "u", "messages": messages}
    assert proxy.rewrite_chat_request(payload, "voice-x") is payload


class _Upstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen: ClassVar[list[dict[str, Any]]] = []

    def log_message(self, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        body = b'{"data": [{"id": "openclaw"}]}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _Upstream.seen.append({"auth": self.headers.get("Authorization"), "body": body})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for event in (b'data: {"choices":[{"delta":{"content":"Hallo"}}]}\n\n', b"data: [DONE]\n\n"):
            self.wfile.write(f"{len(event):x}\r\n".encode() + event + b"\r\n")
            self.wfile.flush()
        self.wfile.write(b"0\r\n\r\n")


def _serve(server: ThreadingHTTPServer) -> None:
    threading.Thread(target=server.serve_forever, daemon=True).start()


def test_proxy_rewrites_chat_requests_and_streams_responses_through() -> None:
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    _serve(upstream)
    settings = proxy.Settings(
        {"VOICE_PROXY_UPSTREAM": f"http://127.0.0.1:{upstream.server_address[1]}", "VOICE_PROXY_LISTEN_PORT": "0"}
    )
    front = ThreadingHTTPServer(("127.0.0.1", 0), proxy.make_handler(settings))
    _serve(front)
    base = f"http://127.0.0.1:{front.server_address[1]}"
    try:
        with urlopen(Request(base + "/v1/models", headers={"Authorization": "Bearer t"}), timeout=5) as resp:
            assert json.load(resp)["data"][0]["id"] == "openclaw"

        request = {
            "model": "openclaw",
            "user": "01HA",
            "stream": True,
            "messages": [{"role": "system", "content": HA_SYSTEM}, {"role": "user", "content": "Hallo?"}],
        }
        req = Request(
            base + "/v1/chat/completions",
            data=json.dumps(request).encode(),
            headers={"Authorization": "Bearer t", "Content-Type": "application/json"},
        )
        with urlopen(req, timeout=5) as resp:
            assert resp.headers["Content-Type"] == "text/event-stream"
            streamed = resp.read()
    finally:
        front.shutdown()
        upstream.shutdown()

    assert streamed == b'data: {"choices":[{"delta":{"content":"Hallo"}}]}\n\ndata: [DONE]\n\n'
    forwarded = _Upstream.seen[-1]
    assert forwarded["auth"] == "Bearer t"
    assert forwarded["body"]["user"].startswith("voice-wohnzimmer-")
    assert "Current time" not in json.dumps(forwarded["body"])


def test_config_rejects_non_loopback_upstream() -> None:
    with pytest.raises(ValueError, match="loopback"):
        VoiceSessionProxyConfig(upstream_url="http://example.com:18789")


UNIT = "voice-session-proxy.service"
PORT_PROBE = "/dev/tcp/127.0.0.1/18790"
WAIT_OP = "Deploy voice session proxy | Wait for voice-session-proxy on 127.0.0.1:18790"
ACTIVE_PROBE = "NRestarts"
ACTIVE_OP = "Deploy voice session proxy | Check voice-session-proxy stays active"


def _converged(cfg: VoiceSessionProxyConfig, *, script: str | None = None) -> dict[str, Any]:
    """The host after a deploy of ``cfg``; ``script`` replaces the installed proxy script."""

    return {
        **fakehost.directory(str(cfg.site_path)),
        **fakehost.directory(str(cfg.unit_path.parent)),
        **fakehost.file(str(cfg.script_path), SCRIPT.read_text() if script is None else script),
        **fakehost.file(str(cfg.unit_path), render(TEMPLATE_PACKAGE, "voice-session-proxy.service.j2", cfg=cfg)),
        **fakehost.service(UNIT),
    }


def test_first_deploy_installs_script_and_unit_and_starts_service() -> None:
    cfg = VoiceSessionProxyConfig()

    run = run_deploy_fake(deploy_voice_session_proxy, cfg, host_data=HOST_DATA)

    assert run.succeeded, run.error
    assert run.uploaded_paths == [str(cfg.script_path), str(cfg.unit_path)]
    assert run.upload(str(cfg.script_path)) == SCRIPT.read_bytes()
    unit = render(TEMPLATE_PACKAGE, "voice-session-proxy.service.j2", cfg=cfg)
    assert run.upload(str(cfg.unit_path)) == unit.encode()
    assert "Environment=VOICE_PROXY_UPSTREAM=http://127.0.0.1:18789" in unit
    assert "DynamicUser=yes" in unit
    commands = run.executed_commands
    assert "systemctl daemon-reload" in commands
    assert f"systemctl enable {UNIT}" in commands
    assert f"systemctl start {UNIT}" in commands
    # Started by this run: no restart right after the start.
    assert f"systemctl restart {UNIT}" not in commands
    # The port check and then the stays-active check run last, after the start.
    assert PORT_PROBE in commands[-2]
    assert ACTIVE_PROBE in commands[-1]
    assert Path(cfg.script_path).name == "voice_session_proxy.py"


def test_converged_deploy_changes_nothing_and_still_checks_the_port() -> None:
    cfg = VoiceSessionProxyConfig()

    run = run_deploy_fake(deploy_voice_session_proxy, cfg, responses=_converged(cfg), host_data=HOST_DATA)

    assert run.succeeded, run.error
    assert run.uploaded_paths == []
    assert run.mutating_changed_ops == []
    commands = run.executed_commands
    assert not any(command.startswith("systemctl") for command in commands)
    assert len(commands) == 3
    assert "ss -Hltnp" in commands[0]
    assert "sport = :18790" in commands[0]
    assert run.op("Deploy voice session proxy | Port preflight tcp/18790").read_only
    assert PORT_PROBE in commands[1]
    assert run.op(WAIT_OP).read_only
    assert ACTIVE_PROBE in commands[2]
    assert run.op(ACTIVE_OP).read_only


def test_changed_script_restarts_the_running_service_without_daemon_reload() -> None:
    cfg = VoiceSessionProxyConfig()

    run = run_deploy_fake(
        deploy_voice_session_proxy, cfg, responses=_converged(cfg, script="# older proxy\n"), host_data=HOST_DATA
    )

    assert run.succeeded, run.error
    assert run.uploaded_paths == [str(cfg.script_path)]
    commands = run.executed_commands
    assert "systemctl daemon-reload" not in commands
    assert commands.index(f"systemctl restart {UNIT}") < next(
        index for index, command in enumerate(commands) if PORT_PROBE in command
    )


def test_deploy_fails_when_the_port_never_opens() -> None:
    cfg = VoiceSessionProxyConfig()
    responses = {
        "/dev/tcp/127.0.0.1/18790": {"success": False, "stderr": "port 127.0.0.1:18790 did not open"},
        **_converged(cfg, script="# broken proxy\n"),
    }

    run = run_deploy_fake(deploy_voice_session_proxy, cfg, responses=responses, host_data=HOST_DATA)

    assert not run.succeeded
    assert f"systemctl restart {UNIT}" in run.executed_commands
    # The deploy stops at the port check; the stays-active check never runs.
    assert [op.name for op in run.ops if not op.succeeded] == [WAIT_OP, ACTIVE_OP]
    assert not any(ACTIVE_PROBE in command for command in run.executed_commands)


def test_deploy_fails_when_the_unit_restarts_after_the_port_opened() -> None:
    cfg = VoiceSessionProxyConfig()
    responses = {
        ACTIVE_PROBE: {"success": False, "stderr": "voice-session-proxy did not stay active"},
        **_converged(cfg, script="# proxy that exits after listening\n"),
    }

    run = run_deploy_fake(deploy_voice_session_proxy, cfg, responses=responses, host_data=HOST_DATA)

    assert not run.succeeded
    commands = run.executed_commands
    assert commands.index(f"systemctl restart {UNIT}") < next(
        index for index, command in enumerate(commands) if PORT_PROBE in command
    )
    assert [op.name for op in run.ops if not op.succeeded] == [ACTIVE_OP]


def test_stays_active_check_compares_restart_counts_around_a_settle_window() -> None:
    cfg = VoiceSessionProxyConfig()

    run = run_deploy_fake(deploy_voice_session_proxy, cfg, responses=_converged(cfg), host_data=HOST_DATA)

    check = run.executed_commands[-1]
    assert check.startswith("sh -c ")
    script = shlex.split(check)[2]
    assert script == (
        f"before=$(systemctl show {UNIT} -p NRestarts --value) && sleep 5 && "
        f"systemctl is-active --quiet {UNIT} && "
        f"after=$(systemctl show {UNIT} -p NRestarts --value) && "
        '[ "$before" = "$after" ] || { echo "voice-session-proxy did not stay active" >&2; exit 1; }'
    )


def test_foreign_listener_on_the_port_stops_the_deploy_before_any_change() -> None:
    cfg = VoiceSessionProxyConfig()
    responses = {"ss -Hltnp": {"success": False, "stderr": "port in use"}, **_converged(cfg, script="# older\n")}

    run = run_deploy_fake(deploy_voice_session_proxy, cfg, responses=responses, host_data=HOST_DATA)

    assert not run.succeeded
    assert run.uploaded_paths == []
    commands = run.executed_commands
    assert len(commands) == 1
    assert "ss -Hltnp" in commands[0]
