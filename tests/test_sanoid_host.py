import json
import os
import stat
import subprocess
import tempfile
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from pyinfra.api import DeployError

from tests.infra_host_cli import invoke

script = import_module("ops_deploy.infra.files.sanoid_host")


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    base = tmp_path.resolve()
    # BSD and setgid directories can assign a different group than the process's.
    probe = base / "ownership-probe"
    probe.touch()
    file_gid = probe.stat().st_gid
    monkeypatch.setattr(script, "STATE", base / "state")
    monkeypatch.setattr(
        script, "pwd", SimpleNamespace(getpwnam={"backup": SimpleNamespace(pw_uid=os.getuid())}.__getitem__)
    )
    monkeypatch.setattr(
        script, "grp", SimpleNamespace(getgrnam={"backup": SimpleNamespace(gr_gid=file_gid)}.__getitem__)
    )
    monkeypatch.setattr(script.os, "fchown", lambda fd, uid, gid: None)
    monkeypatch.setattr(script, "run", Mock(side_effect=AssertionError("unexpected host command")))
    return {
        "config": "[pool/data]\nweekly = 3\n",
        "config_path": str(base / "sanoid.conf"),
        "config_owner": "backup",
        "config_group": "backup",
        "config_mode": "0640",
        "manage_systemd": False,
        "service_name": "backup.service",
        "timer_name": "nightly.timer",
    }


def test_policy_apply_is_idempotent(
    config: dict[str, object], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = Path(str(config["config_path"]))
    assert invoke(script, "check", config, monkeypatch, capsys) == "pending"
    assert not path.exists()
    assert not script.STATE.exists()
    assert invoke(script, "apply", config, monkeypatch, capsys) == "current"
    assert path.read_text() == config["config"]
    installed = path.stat()
    assert stat.S_IMODE(installed.st_mode) == 0o640
    assert invoke(script, "check", config, monkeypatch, capsys) == "current"
    assert invoke(script, "apply", config, monkeypatch, capsys) == "current"
    assert os.path.samestat(installed, path.stat())
    assert not (script.STATE / "restart-owed.json").exists()


def test_timer_failure_retains_debt_for_retry(
    config: dict[str, object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Stage verification and managed units below the temporary root.
    base = tmp_path.resolve()
    monkeypatch.setattr(
        script, "pathlib", SimpleNamespace(Path=lambda p: base / "units" if p == "/etc/systemd/system" else Path(p))
    )
    monkeypatch.setattr(script, "tempfile", Mock(wraps=tempfile))
    script.tempfile.TemporaryDirectory.side_effect = lambda *, prefix, dir: tempfile.TemporaryDirectory(
        prefix=prefix, dir=base
    )
    config.update(manage_systemd=True, disable_package_timers=False, service="service contents", timer="timer contents")
    unit_dir = base / "units"
    # Model ownership queries on the two root-owned unit files while retaining real mode/content checks.
    matches = script.matches

    def unit_matches(path: Path, content: str, uid: int, gid: int, mode: int) -> bool:
        if path.parent == unit_dir:
            assert (uid, gid) == (0, 0)
            uid, gid = os.getuid(), script.grp.getgrnam("backup").gr_gid
        return bool(matches(path, content, uid, gid, mode))

    monkeypatch.setattr(script, "matches", unit_matches)
    active = False

    def run(argv: list[str]) -> str:
        if argv[:2] == ["systemd-analyze", "verify"]:
            assert [Path(p).read_text() for p in argv[2:]] == ["service contents", "timer contents"]
        elif argv[:2] == ["systemctl", "show"]:
            if argv[2] == "backup.service":
                return "LoadState=loaded\nUnitFileState=static\nActiveState=inactive"
            assert argv[2] == "nightly.timer"
            assert "Triggers" in argv[3].split("=", 1)[1].split(",")
            state = "active" if active else "inactive"
            return f"LoadState=loaded\nTriggers=backup.service\nUnitFileState=enabled\nActiveState={state}"
        elif argv not in (
            ["systemctl", "enable", "nightly.timer"],
            ["systemctl", "restart", "nightly.timer"],
            ["systemctl", "daemon-reload"],
        ):
            pytest.fail(f"unexpected command {argv}")
        return ""

    commands = Mock(side_effect=run)
    monkeypatch.setattr(script, "run", commands)
    with pytest.raises(ValueError, match="timer did not become active"):
        invoke(script, "apply", config, monkeypatch, capsys)
    debt = script.STATE / "restart-owed.json"
    assert json.loads(debt.read_text()) == {
        "service": "backup.service",
        "timer": "nightly.timer",
        "manage_systemd": True,
    }
    installed = (unit_dir / "nightly.timer").stat()
    active = True
    assert invoke(script, "check", config, monkeypatch, capsys) == "pending"
    commands.reset_mock()
    assert invoke(script, "apply", config, monkeypatch, capsys) == "current"
    commands.assert_has_calls(
        [
            call(["systemctl", "enable", "nightly.timer"]),
            call(["systemctl", "restart", "nightly.timer"]),
        ]
    )
    assert not debt.exists()
    assert os.path.samestat(installed, (unit_dir / "nightly.timer").stat())
    assert invoke(script, "check", config, monkeypatch, capsys) == "current"
    commands.reset_mock()
    assert invoke(script, "apply", config, monkeypatch, capsys) == "current"
    assert all(c.args[0][:2] == ["systemctl", "show"] for c in commands.call_args_list)


@pytest.mark.parametrize(
    ("load_state", "triggers", "diagnostic"),
    [
        ("not-found", "backup.service", "backup.service has LoadState=not-found"),
        ("loaded", "nightly.service", "nightly.timer must trigger backup.service"),
        ("masked", "backup.service", "backup.service is masked"),
    ],
)
def test_active_timer_with_unusable_target(
    config: dict[str, object],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    load_state: str,
    triggers: str,
    diagnostic: str,
) -> None:
    config.update(manage_systemd=True, disable_package_timers=False, service="service contents", timer="timer contents")
    monkeypatch.setattr(script, "tempfile", Mock(wraps=tempfile))
    script.tempfile.TemporaryDirectory.side_effect = lambda *, prefix, dir: tempfile.TemporaryDirectory(dir=tmp_path)
    commands: list[list[str]] = []

    def run(argv: list[str]) -> str:
        commands.append(argv)
        if argv[:3] == ["systemctl", "show", "backup.service"]:
            if load_state == "not-found":
                raise subprocess.CalledProcessError(4, argv, output="LoadState=not-found")
            return f"LoadState={load_state}"
        if argv[:3] == ["systemctl", "show", "nightly.timer"]:
            return f"LoadState=loaded\nUnitFileState=enabled\nActiveState=active\nTriggers={triggers}"
        return ""

    monkeypatch.setattr(script, "run", run)
    if load_state == "masked":
        result = invoke(script, "check", config, monkeypatch, capsys)
        assert result == f"blocked: Sanoid target {diagnostic}"
        deploy = import_module("ops_deploy.services.sanoid.deploy")
        monkeypatch.setattr(deploy, "probe", Mock(return_value=result))
        with pytest.raises(DeployError, match=diagnostic):
            list(deploy._configure._inner(json.dumps(config)))
        assert not script.STATE.exists()
    else:
        assert script.pending(config, [])
        with pytest.raises(ValueError, match=diagnostic):
            script.apply(config, [])
        assert (script.STATE / "restart-owed.json").is_file()
    assert all(cmd[:2] != ["systemctl", "restart"] for cmd in commands)
