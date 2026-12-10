import io
import json
import tempfile
from importlib import import_module
from pathlib import Path
from unittest.mock import Mock, call

import pytest

from tests import stubs
from tests.infra_host_cli import invoke

script = import_module("ops_deploy.infra.files.tailscale_host")


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    binary = tmp_path / "tailscale"
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("TS_CALLS", str(tmp_path / "calls"))
    monkeypatch.setenv("TS_SOCKET", str(tmp_path / "socket"))
    monkeypatch.setattr(script.os, "geteuid", lambda: 0)
    monkeypatch.setattr(script, "socket_metadata", lambda path: True)
    stubs.install(
        binary,
        """#!/bin/sh
[ "$1" = "--socket=$TS_SOCKET" ] || exit 2
shift
printf '%s\n' "$*" >> "$TS_CALLS"
case "$*" in
    version) echo '1.104.2' ;;
    'status --json') echo '{"BackendState":"Running","Peer":"private"}'; exit "${TS_STATUS_CODE:-0}" ;;
    'set --accept-dns=true --accept-routes=false') : > "$TS_CALLS.set" ;;
    up*)
        for arg in "$@"; do
            case "$arg" in --auth-key=file:*) keyfile=${arg#--auth-key=file:} ;; esac
        done
        IFS= read -r value < "$keyfile"
        [ "$value" = join-fixture ] || exit 2
        echo "$keyfile" > "$TS_CALLS.keyfile"
        echo 'private native details' >&2
        exit 1 ;;
    *) exit 2 ;;
esac
""",
    )
    return {"binary": str(binary), "socket": str(tmp_path / "socket"), "accept_dns": True, "accept_routes": False}


def test_prefs_converge_without_repeated_set(
    config: dict[str, object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = Mock()

    def response() -> Mock:
        prefs = {"CorpDNS": (tmp_path / "calls.set").exists(), "RouteAll": False, "PrivateKey": "private"}
        reply = Mock(status=200)
        reply.read = io.BytesIO(json.dumps(prefs).encode()).read
        return reply

    conn.getresponse.side_effect = response
    connection = Mock(return_value=conn)
    monkeypatch.setattr(script, "LocalConnection", connection)
    report = {
        "version": "1.104.2",
        "backend": "Running",
        "available": True,
        "selected": {"CorpDNS": False, "RouteAll": False},
        "needed": True,
        "changed": False,
    }
    assert json.loads(invoke(script, "check", config, monkeypatch, capsys)) == report
    report.update(selected={"CorpDNS": True, "RouteAll": False}, needed=False, changed=True)
    assert json.loads(invoke(script, "apply-prefs", config, monkeypatch, capsys)) == report
    report["changed"] = False
    assert json.loads(invoke(script, "apply-prefs", config, monkeypatch, capsys)) == report
    commands = (tmp_path / "calls").read_text().splitlines()
    assert [cmd for cmd in commands if cmd.startswith("set")] == ["set --accept-dns=true --accept-routes=false"]
    assert connection.call_args_list == [call(config["socket"])] * 4
    assert conn.request.call_args_list == [call("GET", "/localapi/v0/prefs")] * 4


def test_contradictory_status_refused_before_localapi(
    config: dict[str, object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TS_STATUS_CODE", "1")
    monkeypatch.setattr(script, "LocalConnection", Mock(side_effect=AssertionError("unexpected LocalAPI request")))
    with pytest.raises(script.Refused, match="contradicts its state"):
        invoke(script, "apply-prefs", config, monkeypatch, capsys)
    assert (tmp_path / "calls").read_text().splitlines() == ["version", "status --json"]


def test_failed_force_join_cleans_up_private_file(
    config: dict[str, object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config.update(
        manual_up=False,
        hostname="fixture",
        auth_key="join-fixture",
        exit_node="",
        advertise_exit_node=False,
        args_extra=[],
    )
    reply = Mock(status=200)
    reply.read.return_value = b'{"CorpDNS":true,"RouteAll":false}'
    connection = Mock()
    connection.getresponse.return_value = reply
    monkeypatch.setattr(script, "LocalConnection", Mock(return_value=connection))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    with pytest.raises(script.Refused, match=r"^native private-file Tailscale join failed$"):
        invoke(script, "force-join", config, monkeypatch, capsys)
    keyfile = Path((tmp_path / "calls.keyfile").read_text().strip())
    assert keyfile.parent == tmp_path
    assert not keyfile.exists()
    assert "join-fixture" not in (tmp_path / "calls").read_text()
    assert capsys.readouterr() == ("", "")
