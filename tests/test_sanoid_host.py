import json
import os
import stat
import tempfile
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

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
        "service_name": "custom.service",
        "timer_name": "custom.timer",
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
            return "LoadState=loaded\nUnitFileState=enabled\nActiveState=" + ("active" if active else "inactive")
        elif argv not in (
            ["systemctl", "enable", "custom.timer"],
            ["systemctl", "restart", "custom.timer"],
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
        "service": "custom.service",
        "timer": "custom.timer",
        "manage_systemd": True,
    }
    installed = (unit_dir / "custom.timer").stat()
    active = True
    assert invoke(script, "check", config, monkeypatch, capsys) == "pending"
    commands.reset_mock()
    assert invoke(script, "apply", config, monkeypatch, capsys) == "current"
    commands.assert_has_calls(
        [
            call(["systemctl", "daemon-reload"]),
            call(["systemctl", "enable", "custom.timer"]),
            call(["systemctl", "restart", "custom.timer"]),
        ]
    )
    assert not debt.exists()
    assert os.path.samestat(installed, (unit_dir / "custom.timer").stat())
    assert invoke(script, "check", config, monkeypatch, capsys) == "current"
