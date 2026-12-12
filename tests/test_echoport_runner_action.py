"""Action dispatch at the entry points of the three rendered host runners."""

import json
import runpy
from pathlib import Path
from unittest.mock import Mock

import pytest

from ops_deploy.services._echoport_runner.render import render_runner
from tests.echoport_runner_data import INPUTS
from tests.test_echoport_runner_fresh_install import load_runner

RUNNERS = ("delve-backup", "minecraft-java-backup", "unifi-backup")


@pytest.mark.parametrize("name", RUNNERS)
@pytest.mark.parametrize(
    ("env", "flow"),
    [({}, "backup"), ({"ECHOPORT_ACTION": "backup"}, "backup"), ({"ECHOPORT_ACTION": "restore"}, "restore")],
)
def test_dispatch(name: str, env: dict[str, str], flow: str, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = load_runner(name)
    runner.read_config_file = lambda: {"context": {"env": env}}
    # Delve installs process-wide signal handlers before a restore.
    monkeypatch.setattr("signal.signal", Mock())
    runner.backup_flow = Mock(return_value=10)
    runner.restore_flow = Mock(return_value=11)

    if flow == "backup":
        assert runner.main() == 10
        runner.backup_flow.assert_called_once_with(env)
        runner.restore_flow.assert_not_called()
    else:
        assert runner.main() == 11
        runner.restore_flow.assert_called_once_with(env)
        runner.backup_flow.assert_not_called()


@pytest.mark.parametrize("name", RUNNERS)
@pytest.mark.parametrize("action", ["restroe", "", "RESTORE", " backup ", None, False, 1, [], {}])
def test_invalid_action_starts_neither_flow(name: str, action: object) -> None:
    runner = load_runner(name)
    runner.read_config_file = lambda: {"context": {"env": {"ECHOPORT_ACTION": action}}}
    runner.backup_flow = Mock()
    runner.restore_flow = Mock()

    with pytest.raises(ValueError, match="ECHOPORT_ACTION"):
        runner.main()
    runner.backup_flow.assert_not_called()
    runner.restore_flow.assert_not_called()


@pytest.mark.parametrize("name", RUNNERS)
def test_typo_reports_failed_job(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = INPUTS[name]
    script = tmp_path / "runner.py"
    main_guard = 'if __name__ == "__main__":'
    before, guard, after = render_runner(spec["template"], spec["inputs"]).partition(main_guard)
    assert guard
    # The rendered paths are real; a regression must not reach either flow.
    stubs = "def backup_flow(cenv):\n    raise AssertionError('a flow started')\n\n\nrestore_flow = backup_flow\n\n\n"
    script.write_text(before + stubs + guard + after)
    config = tmp_path / "job.json"
    config.write_text(json.dumps({"context": {"env": {"ECHOPORT_ACTION": "restroe"}}}))
    monkeypatch.setattr("sys.argv", [str(script), "--config", str(config)])
    monkeypatch.setattr("os.getuid", lambda: 0)

    with pytest.raises(SystemExit) as exit_status:
        runpy.run_path(str(script), run_name="__main__")

    assert exit_status.value.code == 1
    error, result, finish = (json.loads(line) for line in capsys.readouterr().out.splitlines())
    assert (error["name"], error["state"]) == ("error", "failure")
    assert result["message"].startswith("ECHOPORT_RESULT:")
    payload = json.loads(result["message"].removeprefix("ECHOPORT_RESULT:"))
    assert payload["success"] is False
    assert "ECHOPORT_ACTION" in payload["error"]
    assert (finish["event"], finish["status"]) == ("finish", "failure")
