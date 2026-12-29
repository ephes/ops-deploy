"""Action dispatch at the entry point of every rendered Echoport runner."""

import json
import signal
from functools import cache
from pathlib import Path
from types import CodeType
from typing import Any, NamedTuple

import pytest

from ops_deploy.services._echoport_runner.render import render_runner
from tests.echoport_runner_data import INPUTS

MAIN_GUARD = 'if __name__ == "__main__":'
# The names under which the templates define the two flows.
FLOWS = {
    "backup_flow": "backup",
    "restore_flow": "restore",
    "backup": "backup",
    "restore": "restore",
    "main_backup": "backup",
    "main_restore": "restore",
    "scratch_restore_from_context": "restore-scratch",
    "main_restore_scratch": "restore-scratch",
}
SCRATCH_TEMPLATES = {"backup.py.j2", "marina_staging_backup.py.j2", "villakunterbunt_staging_backup.py.j2"}
SCRATCH_RUNNERS = {name for name, spec in INPUTS.items() if spec["template"] in SCRATCH_TEMPLATES}


class Job(NamedTuple):
    exit_code: object
    flows: list[str]
    events: list[dict[str, Any]]


@cache
def _script(name: str) -> tuple[CodeType, CodeType]:
    """The rendered runner up to its main guard, and the guard itself."""

    spec = INPUTS[name]
    before, guard, after = render_runner(spec["template"], spec["inputs"]).partition(MAIN_GUARD)
    assert guard
    return compile(before, name, "exec", dont_inherit=True), compile(guard + after, name, "exec", dont_inherit=True)


@pytest.fixture
def run_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Any:
    """Run a runner as FastDeploy starts it, with every flow stubbed (the rendered paths are real)."""

    def run(name: str, env: dict[str, object]) -> Job:
        config = tmp_path / "job.json"
        config.write_text(json.dumps({"context": {"env": env}}))
        monkeypatch.setattr("sys.argv", [name, "--config", str(config)])
        monkeypatch.setattr("os.getuid", lambda: 0)
        monkeypatch.setattr("os.geteuid", lambda: 0)
        monkeypatch.setattr("os.umask", lambda mask: 0o022)
        monkeypatch.setattr(signal, "signal", lambda *args: None)
        monkeypatch.delenv("ECHOPORT_ACTION", raising=False)

        definitions, entry_point = _script(name)
        module: dict[str, Any] = {"__name__": "__main__", "__file__": name}
        exec(definitions, module)
        flows: list[str] = []

        def stub(flow: str) -> Any:
            def start(*args: Any, **kwargs: Any) -> int:
                flows.append(flow)
                return 0

            return start

        stubbed = {defined: stub(flow) for defined, flow in FLOWS.items() if defined in module}
        assert {"backup", "restore"} <= {FLOWS[defined] for defined in stubbed}
        module.update(stubbed)
        # Read or created before the dispatch by some runners.
        module["load_credentials"] = dict
        module["run_live"] = lambda flow, **kwargs: flow(**kwargs)
        if "TEMP_DIR" in module:
            module["TEMP_DIR"] = str(tmp_path / "temp")

        capsys.readouterr()
        with pytest.raises(SystemExit) as exit_status:
            exec(entry_point, module)
        events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        return Job(exit_status.value.code, flows, events)

    return run


@pytest.mark.parametrize("name", sorted(INPUTS))
def test_supported_actions_start_their_flow(name: str, run_job: Any) -> None:
    # Some entry points check the object before they start the restore.
    key = {"ECHOPORT_KEY": "gotosocial/x.tar.gz", "ECHOPORT_CHECKSUM": "0" * 64}
    if name == "remote-files-backup":
        key |= {"ECHOPORT_KEY": "club-media/2026-01-02T03-04-05", "ECHOPORT_RESTORE_ID": "1"}

    assert run_job(name, {})[:2] == (0, ["backup"])
    assert run_job(name, {"ECHOPORT_ACTION": "backup"})[:2] == (0, ["backup"])
    assert run_job(name, {"ECHOPORT_ACTION": "restore", **key})[:2] == (0, ["restore"])
    if name in SCRATCH_RUNNERS:
        assert run_job(name, {"ECHOPORT_ACTION": "restore-scratch"})[:2] == (0, ["restore-scratch"])


@pytest.mark.parametrize("name", sorted(INPUTS))
def test_other_actions_fail_the_job_before_any_flow(name: str, run_job: Any) -> None:
    actions: list[object] = ["restroe", "", "RESTORE", " backup ", None, False, 1, [], {}]
    if name not in SCRATCH_RUNNERS:
        actions.append("restore-scratch")

    for action in actions:
        job = run_job(name, {"ECHOPORT_ACTION": action})

        assert (job.exit_code, job.flows) == (1, []), action
        results = [
            json.loads(event["message"].removeprefix("ECHOPORT_RESULT:"))
            for event in job.events
            if str(event.get("message")).startswith("ECHOPORT_RESULT:")
        ]
        assert [result["success"] for result in results] == [False], action
        assert "ECHOPORT_ACTION must be backup or restore" in results[0]["error"], action
        assert (job.events[-1]["event"], job.events[-1]["status"]) == ("finish", "failure"), action
