import json
import os
import subprocess
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from tests.infra_host_cli import invoke

script = import_module("ops_deploy.infra.files.monitoring_infra_host")
HEALTHY = "LoadState=loaded\nActiveState=active\nUnitFileState=enabled"


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state = tmp_path.resolve() / "monitoring"
    monkeypatch.setattr(script, "STATE", state)
    monkeypatch.setattr(script.os, "fchown", lambda fd, uid, gid: None)
    monkeypatch.setattr(
        script, "subprocess", SimpleNamespace(run=Mock(side_effect=AssertionError("unexpected command")))
    )
    return state


@pytest.mark.parametrize(("kind", "unit"), [("smartd", "smartmontools"), ("zed", "zfs-zed")])
def test_config_restart_and_retry(
    kind: str, unit: str, state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = state.parent / f"{kind}.conf"
    path.write_text("# local setting\nALERT=old\n")
    path.chmod(0o640)
    config: dict[str, object] = {
        "kind": kind,
        "units": [unit],
        "restart_units": [unit],
        "files": [],
        "lines": [{"path": str(path), "mode": None, "values": [{"regex": "^ALERT=", "value": "ALERT=new"}]}],
    }
    active = False

    def run(argv: list[str]) -> str:
        if argv == ["systemctl", "show", unit, "--property=LoadState,ActiveState,UnitFileState"]:
            return HEALTHY if active else "LoadState=loaded\nActiveState=inactive\nUnitFileState=enabled"
        assert argv == ["systemctl", "restart", unit]
        return ""

    commands = Mock(side_effect=run)
    monkeypatch.setattr(script, "run", commands)
    assert invoke(script, "check", config, monkeypatch, capsys) == "pending"
    assert not state.exists()
    assert path.read_text() == "# local setting\nALERT=old\n"
    with pytest.raises(ValueError, match="services did not converge"):
        invoke(script, "apply", config, monkeypatch, capsys)
    debt = state / f"{kind}-restart-owed.json"
    assert json.loads(debt.read_text()) == {"restart_units": [unit], "reload": False}
    assert path.read_text() == "# local setting\nALERT=new\n"
    installed = path.stat()
    assert installed.st_mode & 0o777 == 0o640
    active = True
    assert invoke(script, "check", config, monkeypatch, capsys) == "pending"
    commands.reset_mock()
    assert invoke(script, "apply", config, monkeypatch, capsys) == "current"
    assert call(["systemctl", "restart", unit]) in commands.call_args_list
    assert not debt.exists()
    commands.reset_mock()
    assert invoke(script, "check", config, monkeypatch, capsys) == "current"
    assert invoke(script, "apply", config, monkeypatch, capsys) == "current"
    assert os.path.samestat(installed, path.stat())
    assert all(c.args[0][:2] == ["systemctl", "show"] for c in commands.call_args_list)


def test_relay_applies_only_changed_postconf_settings(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config: dict[str, object] = {
        "kind": "relay",
        "units": ["postfix"],
        "restart_units": ["postfix"],
        "files": [],
        "postfix": {"relayhost": "relay.invalid", "inet_interfaces": "loopback-only"},
    }
    settings = {"relayhost": "", "inet_interfaces": "loopback-only"}

    def run(argv: list[str]) -> str:
        if argv[:2] == ["postconf", "-h"]:
            return settings[argv[2]]
        if argv[:2] == ["postconf", "-e"]:
            assert argv[2:] == ["relayhost=relay.invalid"]
            settings["relayhost"] = "relay.invalid"
        elif argv[:2] == ["systemctl", "show"]:
            return HEALTHY
        else:
            assert argv in (["postfix", "check"], ["systemctl", "restart", "postfix"])
        return ""

    commands = Mock(side_effect=run)
    monkeypatch.setattr(script, "run", commands)
    monkeypatch.setattr(script, "shutil", SimpleNamespace(which={"postconf": "/fake/postconf"}.get))

    def status(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert argv == ["postfix", "status"]
        return subprocess.CompletedProcess(argv, 0)

    script.subprocess.run.side_effect = status
    assert invoke(script, "check", config, monkeypatch, capsys) == "pending"
    assert invoke(script, "apply", config, monkeypatch, capsys) == "current"
    assert call(["systemctl", "restart", "postfix"]) in commands.call_args_list
    assert not (state / "relay-restart-owed.json").exists()
    commands.reset_mock()
    assert invoke(script, "check", config, monkeypatch, capsys) == "current"
    assert invoke(script, "apply", config, monkeypatch, capsys) == "current"
    assert call(["systemctl", "restart", "postfix"]) not in commands.call_args_list
    assert not any(c.args[0][:2] == ["postconf", "-e"] for c in commands.call_args_list)
