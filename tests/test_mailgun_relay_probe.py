"""Run the deployed Bash resources with an offline curl and local probe state."""

import json
import os
import stat
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from ops_deploy.core.secrets import SecretRef
from ops_deploy.services.mail_monitoring.deploy import MailMonitoringConfig
from ops_deploy.services.mail_monitoring.deploy import render_role as render_monitor
from ops_deploy.services.metrics_endpoint.deploy import MetricsEndpointConfig, ProbeState
from ops_deploy.services.metrics_endpoint.deploy import render_role as render_endpoint
from tests import stubs

TOKEN = "fixture-token"


def _controlled_env(directory: Path) -> dict[str, str]:
    """Only what the scripts need: no inherited BASH_ENV, temp files in the test dir."""

    return {
        "PATH": f"{directory}:{os.environ['PATH']}",
        "HOME": str(directory),
        "TMPDIR": str(directory),
        "LC_ALL": "C",
    }


@dataclass
class Probe:
    directory: Path
    script: Path
    state: Path
    token: Path
    argv_log: Path
    stdin_log: Path

    def run(
        self, *args: str, status: str = "200", curl_exit: int = 0, token: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        env = {
            **_controlled_env(self.directory),
            "ARGV_LOG": str(self.argv_log),
            "STDIN_LOG": str(self.stdin_log),
            "HTTP_CODE": status,
            "CURL_EXIT": str(curl_exit),
        }
        return subprocess.run(
            ["bash", str(self.script), "--token-file", str(token or self.token), *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )


@pytest.fixture
def probe(tmp_path: Path) -> Probe:
    cfg = MailMonitoringConfig(
        address="monitor@example.org",
        relay_probe_enabled=True,
        relay_probe_url="https://relay.invalid",
        relay_probe_domain="mg.example.org",
        relay_probe_from="probe@example.org",
        relay_probe_timeout=5,
    )
    script = tmp_path / "probe.sh"
    script.write_text(render_monitor("mailgun-relay-probe.sh.j2", cfg))
    token = tmp_path / "token"
    token.write_text(TOKEN)
    stubs.install(
        tmp_path / "curl",
        """#!/bin/sh
printf '%s\\0' "$@" >> "$ARGV_LOG"
cat > "$STDIN_LOG"
printf '%s' "$HTTP_CODE"
exit "$CURL_EXIT"
""",
    )
    return Probe(tmp_path, script, tmp_path / "state", token, tmp_path / "argv", tmp_path / "stdin")


def read_state(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text().splitlines())


def test_successful_probe_posts_mailgun_form_and_records_state(probe: Probe) -> None:
    result = probe.run("--state-file", str(probe.state))
    assert result.returncode == 0, result.stderr
    argv = probe.argv_log.read_bytes().decode().split("\0")[:-1]
    assert argv[-1] == "https://relay.invalid/v3/mg.example.org/messages"
    assert argv[argv.index("--config") + 1] == "-"
    assert probe.stdin_log.read_text() == f'user = "api:{TOKEN}"\n'
    form = dict(argv[i + 1].split("=", 1) for i, opt in enumerate(argv) if opt == "--form-string")
    assert form["from"] == "probe@example.org"
    assert form["to"] == "monitor@example.org"
    prefix, nonce = form["subject"].split(" ", 1)
    assert prefix == "[nyxmon-relay]"
    assert nonce
    assert nonce in form["text"]
    state = read_state(probe.state)
    assert state["last_status"] == "200"
    assert state["curl_exit"] == "0"
    assert abs(int(state["last_run"]) - time.time()) < 30
    assert stat.S_IMODE(probe.state.stat().st_mode) == 0o644
    assert "status=200" in result.stdout
    assert TOKEN not in result.stdout + result.stderr + probe.argv_log.read_text()


@pytest.mark.parametrize(("http", "curl_exit", "expected"), [("403", 0, "403"), ("000", 7, "0")])
def test_probe_failure_records_status(probe: Probe, http: str, curl_exit: int, expected: str) -> None:
    result = probe.run("--state-file", str(probe.state), status=http, curl_exit=curl_exit)
    assert result.returncode == 1
    state = read_state(probe.state)
    assert state["last_status"] == expected
    assert state["curl_exit"] == str(curl_exit)
    assert f"status={expected}" in result.stdout


def test_manual_run_passes_extra_form_and_leaves_state_alone(probe: Probe) -> None:
    result = probe.run(
        "--url",
        "https://other.invalid/",
        "--retries",
        "0",
        "--subject-suffix",
        "Grüße",
        "--",
        "--form-string",
        "html=<p>probe</p>",
    )
    assert result.returncode == 0, result.stderr
    argv = probe.argv_log.read_text().split("\0")[:-1]
    assert argv[-3:] == ["--form-string", "html=<p>probe</p>", "https://other.invalid/v3/mg.example.org/messages"]
    assert any(arg.startswith("subject=[nyxmon-relay] ") and arg.endswith(" Grüße") for arg in argv)
    assert "--retry" not in argv
    assert not probe.state.exists()


@pytest.mark.parametrize("content", ["", 'abc"\nuser = "x', "token with space"])
def test_unusable_token_is_refused_before_any_request(probe: Probe, content: str) -> None:
    probe.token.write_text(content)
    result = probe.run("--state-file", str(probe.state))
    assert result.returncode == 2
    assert not probe.state.exists()
    assert not probe.argv_log.exists()


@pytest.mark.parametrize("args", [["--url", "ftp://relay.invalid"], ["--url"], ["--retries", "-1"], ["--bogus"]])
def test_invalid_arguments_exit_with_usage_error(probe: Probe, args: list[str]) -> None:
    assert probe.run(*args).returncode == 2
    assert not probe.argv_log.exists()


def test_missing_token_file_is_a_usage_error(probe: Probe) -> None:
    result = probe.run(token=probe.directory / "absent")
    assert result.returncode == 2
    assert "token file not readable" in result.stderr
    assert not probe.argv_log.exists()


def render_metrics(tmp_path: Path, probe_states: tuple[ProbeState, ...]) -> tuple[Path, Callable[[], dict[str, Any]]]:
    stubs.install(tmp_path / "df", "#!/bin/sh\nprintf 'Use%%\\n 42%%\\n'\n")
    stubs.install(tmp_path / "systemctl", "#!/bin/sh\necho active\n")
    script = tmp_path / "mail-metrics.sh"
    cfg = MetricsEndpointConfig(
        secrets=SecretRef("fixture.yml"),
        auth_user="monitor",
        queue_path=tmp_path / "queue",
        vmail_path=tmp_path,
        services=("postfix",),
        probe_states=probe_states,
    )
    script.write_text(render_endpoint("mail-metrics.sh.j2", cfg, "127.0.0.1"))

    def run() -> dict[str, Any]:
        result = subprocess.run(
            ["bash", str(script)],
            capture_output=True,
            text=True,
            env=_controlled_env(tmp_path),
            check=True,
            timeout=10,
        )
        metrics: dict[str, Any] = json.loads(result.stdout)
        return metrics

    return script, run


def test_metrics_without_probe_states_has_no_probe_code(tmp_path: Path) -> None:
    script, run = render_metrics(tmp_path, ())

    assert "probe_section" not in script.read_text()
    assert set(run()) == {"hostname", "timestamp", "mail", "disk", "services"}


def test_metrics_export_probe_state_with_age(tmp_path: Path) -> None:
    state = tmp_path / "state"
    _, run = render_metrics(tmp_path, (ProbeState(name="mailgun_relay", path=state),))

    assert "mailgun_relay" not in run()

    state.write_text(f"last_status=200\nlast_run={int(time.time()) - 120}\ncurl_exit=0\n")
    section = run()["mailgun_relay"]
    assert section["last_status"] == 200
    assert 115 <= section["age_seconds"] <= 150

    state.write_text("last_status=000\nlast_run=1\ncurl_exit=7\n")
    assert run()["mailgun_relay"]["last_status"] == 0


@pytest.mark.parametrize(
    "content",
    [
        "last_status=200\n",
        "last_status=ok\nlast_run=1\n",
        'last_status=200\nlast_run=1"}\n',
    ],
)
def test_metrics_omit_malformed_probe_state(tmp_path: Path, content: str) -> None:
    state = tmp_path / "state"
    state.write_text(content)
    _, run = render_metrics(tmp_path, (ProbeState(name="mailgun_relay", path=state),))

    assert "mailgun_relay" not in run()
