"""services._metrics_httpd: check, select, verify, pin and prune one endpoint's HTTP server (PLAN.md 7.2, 10.6).

- the ``ExecStart=`` value of the Rust server;
- the plans of select/verify against the fake connector, for both
  implementations and the failure paths, with the former drop-in and the
  retired Python script;
- the per-service inputs (argv, sandbox, probe) and their place in each deploy;
- ``files/verify_host.py`` run locally against a fake ``systemctl``, a fake
  ``/proc`` and a local HTTP server.
"""

from __future__ import annotations

import http.server
import json
import os
import re
import shlex
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, ClassVar

import pytest
from pyinfra.api import DeployError, deploy

from ops_deploy.core import ConfigValidationError
from ops_deploy.helpers.probes import FAILED
from ops_deploy.services import _metrics_httpd as switch
from ops_deploy.services._metrics_httpd import Endpoint, HttpdReleaseFields, HttpdSwitchFields, rules
from ops_deploy.services.logyard import HealthEndpoint
from ops_deploy.services.logyard import core as logyard_core
from ops_deploy.services.static_site import StaticSiteConfig
from ops_deploy.services.static_site import deploy as static_site
from ops_deploy.services.thermal_monitoring import deploy as thermal
from ops_deploy.testing import FakeRun, run_deploy_fake
from tests import fakehost, stubs
from tests.logyard_fixtures import core_config, make_source
from tests.metrics_httpd_fixtures import BINARY, PIN, ROOT, SHA, VERSION, installed, running, verify_op
from tests.static_site_fixtures import make_source as make_site
from tests.test_logyard import PREFIX as LOGYARD_P
from tests.test_logyard import converged as logyard_converged
from tests.test_logyard import deploy as logyard_deploy
from tests.test_static_site import converged as static_converged
from tests.test_static_site import deploy as static_deploy
from tests.test_thermal_monitoring import TAILSCALE_IP as THERMAL_TS
from tests.test_thermal_monitoring import P as THERMAL_P
from tests.test_thermal_monitoring import converged as thermal_converged
from tests.test_thermal_monitoring import make_cfg as thermal_make_cfg
from tests.test_thermal_monitoring import run as thermal_run

PACKAGE = Path(__file__).parents[1] / "src/ops_deploy"
PY = "/usr/bin/python3 -I -"
P = "Switch | "
UNIT = "demo-endpoint"
DROPIN = f"/etc/systemd/system/{UNIT}.service.d/metrics-httpd-impl.conf"
ENDPOINT = Endpoint(
    service_name=UNIT,
    argv=(
        *("json-file", "--bind", "100.64.0.7", "--port", "9104", "--path", "/.well-known/demo"),
        *("--json-path", "/var/lib/demo/demo.json", "--htpasswd-file", "/etc/demo/htpasswd"),
        *("--realm", "demo-metrics", "--server-name", "demo-metrics-httpd/0.1"),
    ),
    user="metrics",
    group="metrics",
    sandbox=("NoNewPrivileges=yes", "ProtectSystem=strict", "ReadOnlyPaths=/var/lib/demo"),
    python_script="/usr/local/bin/demo_httpd.py",
    retired_script="/usr/local/bin/demo_httpd.py",
    probe_bind="100.64.0.7",
    probe_port=9104,
    probe_path="/.well-known/demo",
    probe_realm="demo-metrics",
    ip_address_allow=("localhost", "100.64.0.0/10"),
)
PYTHON = HttpdSwitchFields()
PYTHON_PINNED = HttpdSwitchFields(httpd_rust_version=VERSION, httpd_rust_sha256=SHA)
RUST = HttpdSwitchFields(httpd_impl="rust", httpd_rust_version=VERSION, httpd_rust_sha256=SHA)
RELEASE = HttpdReleaseFields(httpd_rust_version=VERSION, httpd_rust_sha256=SHA)
UNIT_FILE = f"/etc/systemd/system/{UNIT}.service"
RETIRED = "/usr/local/bin/demo_httpd.py"
PIN_CHECK = f"pin --name metrics-httpd --root {ROOT} --consumer {UNIT}"
LIVE = f"systemctl show --property=MainPID --value {UNIT}"


def unit_text(binary: str = BINARY) -> str:
    """A unit file naming ``binary`` as ``exec_start`` does."""

    return f"[Service]\nExecStart={switch.exec_start(RUST, ENDPOINT.argv).replace(BINARY, binary)}\n"


def dropin_text(binary: str) -> str:
    """The drop-in that selected ``binary`` before the Python servers were retired."""

    return f"[Service]\nExecStart=\nExecStart={binary} json-file\n"


def run(
    fields: switch.HttpdFields,
    responses: dict[str, Any] | None = None,
    endpoint: Endpoint = ENDPOINT,
    *,
    check: bool = True,
) -> FakeRun:
    @deploy("Switch")
    def body() -> None:
        switch.verify(switch.select(endpoint, fields, check=check))

    return run_deploy_fake(body, responses={**fakehost.LINUX, **(responses or {})})


def argv_of(result: FakeRun, marker: str) -> list[str]:
    (command,) = [c for c in result.executed_commands if marker in c]
    return shlex.split(command)


def ran(result: FakeRun, marker: str) -> bool:
    return any(marker in c for c in result.executed_commands)


# -- ExecStart= and the rules -------------------------------------------------------------


def test_exec_start_names_the_versioned_binary_and_quotes_what_systemd_would_split() -> None:
    argv = ("json-file", "--missing-message", "not found", "--x", "a;b", "--realm", "it's", "--y", "plain")

    assert switch.exec_start(RELEASE, argv) == (
        f'{BINARY} json-file --missing-message "not found" --x "a;b" --realm "it\'s" --y plain'
    )


def test_exec_start_without_a_pinned_release_is_refused() -> None:
    with pytest.raises(DeployError, match="needs httpd_rust_version"):
        switch.exec_start(HttpdReleaseFields(), ("static",))


def test_release_grammar_is_the_vendored_rust_release_decisions() -> None:
    namespace: dict[str, Any] = {}
    exec(  # the vendored ops-library filter (text), as the host script uses it
        (PACKAGE / "helpers/templates/rust_release.py.txt").read_text(), namespace
    )
    assert switch.VERSION_RE.pattern == namespace["VERSION_RE"].pattern
    assert switch.SHA256_RE.pattern == namespace["SHA256_RE"].pattern
    assert switch.CONSUMER_RE.pattern == namespace["CONSUMER_RE"].pattern


def test_rules_reject_what_systemd_would_interpret() -> None:
    assert rules.metrics_httpd_argv_problems(list(ENDPOINT.argv)) == []
    for bad in ("100%", "$HOME", 'a"b', "a\\b", "a\nb", ""):
        assert rules.metrics_httpd_argv_problems(["json-file", "--realm", bad]), bad
    assert rules.metrics_httpd_argv_problems(["json-file", "--check-config"])
    assert rules.metrics_httpd_argv_problems(["serve"])
    assert rules.metrics_httpd_sandbox_problems(["User=root"])


# -- config fields -------------------------------------------------------------------------


def test_python_is_the_default_and_needs_no_release() -> None:
    assert PYTHON.httpd_impl == "python"
    assert HttpdSwitchFields(httpd_rust_version="not a version").httpd_rust_version == "not a version"


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"httpd_impl": "rust"}, "needs httpd_rust_version"),
        ({"httpd_impl": "rust", "httpd_rust_version": "v0.1.0", "httpd_rust_sha256": SHA}, "needs httpd_rust_ver"),
        ({"httpd_impl": "rust", "httpd_rust_version": VERSION}, "needs httpd_rust_sha256"),
        ({"httpd_impl": "rust", "httpd_rust_version": VERSION, "httpd_rust_sha256": SHA.upper()}, "sha256"),
    ],
)
def test_rust_needs_a_release_version_and_sha256(fields: dict[str, Any], message: str, tmp_path: Path) -> None:
    with pytest.raises(ConfigValidationError, match=message) as error:
        static_cfg(tmp_path, **fields)
    assert "v0.1.0" not in str(error.value)


def test_impl_is_python_or_rust(tmp_path: Path) -> None:
    with pytest.raises(ConfigValidationError, match="httpd_impl"):
        static_cfg(tmp_path, httpd_impl="go")


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"httpd_rust_version": "v0.1.0", "httpd_rust_sha256": SHA}, "needs httpd_rust_version"),
        ({"httpd_rust_version": VERSION}, "needs httpd_rust_sha256"),
        ({"httpd_rust_sha256": SHA}, "needs httpd_rust_version"),
        ({**PIN, "httpd_impl": "python"}, "httpd_impl"),
        ({**PIN, "server_path": "/usr/local/bin/thermal_metrics_httpd.py"}, "server_path"),
    ],
)
def test_a_ported_endpoint_takes_a_complete_release_and_no_python_choice(fields: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigValidationError, match=message):
        thermal.ThermalMonitoringConfig.model_validate({"auth_user": "nyxmon", "secrets": "s.yml", **fields})


def test_a_ported_endpoint_without_a_release_stops_before_any_operation() -> None:
    result = run(HttpdReleaseFields())

    assert isinstance(result.error, DeployError)
    assert f"{UNIT} needs httpd_rust_version" in str(result.error)
    assert result.executed_commands == []


# -- select and verify on the fake connector ---------------------------------------------


def test_python_without_a_release_only_checks_the_unit() -> None:
    result = run(PYTHON)

    assert result.succeeded, result.error
    assert result.mutating_changed_ops == []
    assert [op.name for op in result.ops if op.changed] == [verify_op(P, UNIT, "python")]
    (verify,) = result.executed_commands
    assert shlex.split(verify) == [
        *PY.split(),
        *("--unit", UNIT, "--impl", "python", "--python-script", "/usr/local/bin/demo_httpd.py"),
        *("--host", "100.64.0.7", "--port", "9104", "--path", "/.well-known/demo"),
        *("--expect", "unauthorized", "--timeout", "5", "--realm", "demo-metrics"),
        *("--retries", "15", "--delay", "2"),
    ]
    assert dict(result.stdin)[verify] == switch.VERIFY_SCRIPT
    assert result.op(verify_op(P, UNIT, "python")).read_only
    # The pin is removed (none here) and old versions pruned, both planned by probes.
    assert any(f"{PIN_CHECK} --absent --check" in c for c in result.fact_commands)
    assert any("prune --name metrics-httpd" in c and "--check" in c for c in result.fact_commands)


def test_python_with_an_installed_release_validates_and_checks_it_read_only() -> None:
    result = run(PYTHON_PINNED, installed())

    assert result.succeeded, result.error
    assert result.mutating_changed_ops == []
    assert [op.name for op in result.ops if op.changed] == [
        f"{P}Validate metrics-httpd {VERSION}",
        f"{P}Check the metrics-httpd {VERSION} configuration of {UNIT}",
        verify_op(P, UNIT, "python"),
    ]
    assert argv_of(result, "--check-config") == [
        *("systemd-run", "--wait", "--pipe", "--collect", "--quiet"),
        *("--property=User=metrics", "--property=Group=metrics"),
        *("--property=NoNewPrivileges=yes", "--property=ProtectSystem=strict"),
        "--property=ReadOnlyPaths=/var/lib/demo",
        BINARY,
        *ENDPOINT.argv,
        "--check-config",
    ]
    # A validated release is no change: prune runs only when its probe asks for it.
    assert not ran(result, "prune --name")


def test_python_installs_a_new_release_soft_and_prunes_after_it() -> None:
    result = run(PYTHON_PINNED)

    assert result.succeeded, result.error
    assert result.mutating_changed_ops == [
        f"{P}Install metrics-httpd {VERSION}",
        f"{P}Prune old metrics-httpd versions",
    ]
    install = argv_of(result, "install --name")
    assert install[-1] == "--soft"
    assert install[install.index("--validate-user") + 1] == "metrics"
    assert ran(result, "--check-config")
    assert not ran(result, DROPIN)
    assert not ran(result, f"rm -f {RETIRED}")
    prune = argv_of(result, "prune --name")
    assert "--protect" not in prune


def test_python_keeps_going_when_the_release_refuses_the_configuration() -> None:
    result = run(PYTHON_PINNED, {**installed(), "--check-config": {"success": False, "stderr": ["bad htpasswd"]}})

    assert result.error is None
    check = result.op(f"{P}Check the metrics-httpd {VERSION} configuration of {UNIT}")
    assert not check.succeeded
    # Ignored, as the role's warning: the unit is still verified on Python.
    assert ran(result, "--impl python")


def test_python_skips_the_check_after_a_failed_soft_install() -> None:
    result = run(PYTHON_PINNED, {"install --name metrics-httpd": {"stdout": ["failed bad archive"]}})

    assert result.succeeded, result.error
    assert not ran(result, "--check-config")
    assert not ran(result, "prune --name")
    assert ran(result, "--impl python")


@pytest.mark.parametrize(
    "fields",
    [
        HttpdSwitchFields(httpd_rust_version="0.1", httpd_rust_sha256=SHA),
        HttpdSwitchFields(httpd_rust_version=VERSION),
        HttpdSwitchFields(httpd_rust_version=VERSION, httpd_rust_sha256="abc"),
    ],
)
def test_python_with_a_malformed_pin_warns_and_installs_nothing(
    fields: HttpdSwitchFields, caplog: pytest.LogCaptureFixture
) -> None:
    result = run(fields)

    assert result.succeeded, result.error
    assert not ran(result, "install --name")
    assert not ran(result, "--check-config")
    assert "release pin is not a version with a 64-hex sha256" in caplog.text


def test_python_with_inputs_rust_would_refuse_warns_and_skips_the_check(caplog: pytest.LogCaptureFixture) -> None:
    endpoint = Endpoint(**{**ENDPOINT.__dict__, "argv": (*ENDPOINT.argv, "--realm", "100%")})
    result = run(PYTHON_PINNED, installed(), endpoint)

    assert result.succeeded, result.error
    assert not ran(result, "--check-config")
    assert "stays on Python, but a switch to Rust would be refused" in caplog.text
    assert "which systemd would interpret" in caplog.text


def test_rust_refuses_inputs_it_cannot_run_before_any_operation() -> None:
    endpoint = Endpoint(**{**ENDPOINT.__dict__, "sandbox": ("User=root",)})
    result = run(RUST, endpoint=endpoint)

    assert isinstance(result.error, DeployError)
    assert "impl rust for demo-endpoint refused, nothing switched" in str(result.error)
    assert "sets User; use validate_user/validate_group" in str(result.error)
    assert result.executed_commands == []


def test_a_unit_name_that_is_no_pin_consumer_is_refused() -> None:
    endpoint = Endpoint(**{**ENDPOINT.__dict__, "service_name": "Demo.Endpoint"})
    result = run(PYTHON, endpoint=endpoint)

    assert isinstance(result.error, DeployError)
    assert "not usable as a pin consumer" in str(result.error)
    assert result.executed_commands == []


def rust_responses(**extra: Any) -> dict[str, Any]:
    return {f"{PIN_CHECK} --version {VERSION} --check": [f"change {ROOT}/.pins/{UNIT}"], **extra}


@pytest.mark.parametrize("fields", [RUST, RELEASE])
def test_rust_installs_checks_verifies_retires_pins_and_prunes_in_that_order(fields: switch.HttpdFields) -> None:
    """A host on Python: no drop-in, the retired script still there."""

    result = run(fields, rust_responses(**fakehost.file(RETIRED, "#!/usr/bin/python3\n")))

    assert result.succeeded, result.error
    assert result.mutating_changed_ops == [
        f"{P}Install metrics-httpd {VERSION}",
        f"{P}Remove the retired Python server {RETIRED}",
        f"{P}Pin metrics-httpd for {UNIT}",
        f"{P}Prune old metrics-httpd versions",
    ]
    names = [op.name for op in result.ops]
    check = names.index(f"{P}Check the metrics-httpd {VERSION} configuration of {UNIT}")
    verify_index = names.index(verify_op(P, UNIT))
    assert check < verify_index < names.index(f"{P}Remove the retired Python server {RETIRED}")
    install = argv_of(result, "install --name")
    assert "--soft" not in install
    verify = argv_of(result, "--impl rust")
    assert verify[verify.index("--binary") + 1] == BINARY
    assert "--python-script" not in verify
    assert argv_of(result, f"{PIN_CHECK} --version")[-2:] == ["--version", VERSION]
    prune = argv_of(result, "prune --name")
    assert prune[prune.index("--protect") :] == ["--protect", BINARY]


def test_the_former_drop_in_goes_after_the_check_and_its_binary_is_protected() -> None:
    """The hosts before the retirement: Python in the unit file, Rust from the drop-in."""

    other = f"{ROOT}/0.0.9/metrics-httpd"
    responses = rust_responses(**{**fakehost.file(DROPIN, dropin_text(other)), LIVE: [other]})
    result = run(RELEASE, responses)

    assert result.succeeded, result.error
    assert result.mutating_changed_ops == [
        f"{P}Install metrics-httpd {VERSION}",
        f"{P}Remove the former metrics-httpd-impl.conf of {UNIT}",
        f"{P}Remove {DROPIN.rpartition('/')[0]} if it is empty",
        f"{P}Pin metrics-httpd for {UNIT}",
        f"{P}Prune old metrics-httpd versions",
    ]
    names = [op.name for op in result.ops]
    assert names.index(f"{P}Check the metrics-httpd {VERSION} configuration of {UNIT}") < names.index(
        f"{P}Remove the former metrics-httpd-impl.conf of {UNIT}"
    )
    assert f"rmdir --ignore-fail-on-non-empty {DROPIN.rpartition('/')[0]}" in result.executed_commands
    prune = argv_of(result, "prune --name")
    assert prune[prune.index("--protect") :] == ["--protect", BINARY, "--protect", other]


def test_rust_stops_before_the_switch_when_the_release_refuses_the_configuration() -> None:
    responses = {**fakehost.file(DROPIN, dropin_text(BINARY)), **fakehost.file(RETIRED, "#!/usr/bin/python3\n")}
    refused = {"--check-config": {"success": False, "stderr": ["bad"]}}
    result = run(RELEASE, rust_responses(**responses, **refused))

    assert not result.succeeded
    assert not ran(result, "rm -f")
    assert not ran(result, "--impl rust")
    assert not ran(result, f"{PIN_CHECK} --version")
    assert not ran(result, "prune --name")


def test_rust_keeps_the_python_script_and_the_pin_when_the_unit_does_not_run_it() -> None:
    failed = {"--impl rust": {"success": False, "stderr": ["does not run"]}}
    result = run(RELEASE, rust_responses(**fakehost.file(RETIRED, "#!/usr/bin/python3\n"), **failed))

    assert not result.succeeded
    assert not ran(result, "rm -f")
    assert not ran(result, f"{PIN_CHECK} --version")
    assert not ran(result, "prune --name")


def test_a_first_deploy_without_credentials_skips_the_configuration_check() -> None:
    result = run(RELEASE, rust_responses(), check=False)

    assert result.succeeded, result.error
    assert not ran(result, "--check-config")
    assert ran(result, "--impl rust")


def test_converged_rust_changes_nothing() -> None:
    result = run(RELEASE, {**running(UNIT), **fakehost.file(UNIT_FILE, unit_text())})

    assert result.succeeded, result.error
    assert result.mutating_changed_ops == []
    assert result.uploaded_paths == []


def test_switch_back_to_python_unpins_and_protects_the_last_rust_binary() -> None:
    """A deploy with its own Python server; the caller has the unit file name it again."""

    other = f"{ROOT}/0.0.9/metrics-httpd"
    responses = {
        **installed(),
        **fakehost.file(UNIT_FILE, unit_text(other)),
        **fakehost.file(DROPIN, dropin_text(other)),
        **fakehost.file(RETIRED, "#!/usr/bin/python3\n"),
        LIVE: [other],
        f"{PIN_CHECK} --absent --check": [f"change {ROOT}/.pins/{UNIT}"],
    }
    result = run(PYTHON_PINNED, responses)

    assert result.succeeded, result.error
    assert result.mutating_changed_ops == [
        f"{P}Remove the former metrics-httpd-impl.conf of {UNIT}",
        f"{P}Remove {DROPIN.rpartition('/')[0]} if it is empty",
        f"{P}Pin metrics-httpd for {UNIT}",
        f"{P}Prune old metrics-httpd versions",
    ]
    names = [op.name for op in result.ops]
    # First the drop-in: the switch back never waits on the release.
    assert names.index(f"{P}Remove the former metrics-httpd-impl.conf of {UNIT}") < names.index(
        f"{P}Validate metrics-httpd {VERSION}"
    )
    assert argv_of(result, f"{PIN_CHECK} --absent")[-1] == "--absent"
    prune = argv_of(result, "prune --name")
    # The binary the unit named before this run, once (it is also the live executable).
    assert prune[prune.index("--protect") :] == ["--protect", other]


def test_an_unreadable_live_state_blocks_the_prune() -> None:
    result = run(PYTHON_PINNED, {LIVE: [FAILED]})

    assert result.succeeded, result.error
    assert "--live-state-unknown" in argv_of(result, "prune --name")


@pytest.mark.parametrize(("pid", "readable"), [("0", True), ("", True), ("999999999", False)])
def test_the_live_probe_fails_when_a_running_executable_cannot_be_read(
    tmp_path: Path, pid: str, readable: bool
) -> None:
    stubs.install(tmp_path / "systemctl", f"#!/bin/sh\necho '{pid}'\n")
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}

    result = subprocess.run(
        ["sh", "-c", switch.live_command(UNIT)], capture_output=True, text=True, env=env, check=False
    )

    # No main process: nothing runs. A main process without a readable /proc/<pid>/exe: unknown.
    assert (result.returncode == 0) is readable
    if readable:
        assert result.stdout == ""


@pytest.mark.parametrize(
    ("bind", "allow", "host"),
    [("0.0.0.0", ("any",), "127.0.0.1"), ("::", ("any",), "::1"), ("127.0.0.1", ("localhost",), "127.0.0.1")],
)
def test_the_probe_address(bind: str, allow: tuple[str, ...], host: str) -> None:
    endpoint = Endpoint(**{**ENDPOINT.__dict__, "probe_bind": bind, "ip_address_allow": allow})
    command = shlex.split(switch.verify_command(switch.Selection(endpoint, "python", "", None, None, "", "", False)))  # type: ignore[arg-type]

    assert command[command.index("--host") + 1] == host


@pytest.mark.parametrize(
    ("bind", "allow"), [("100.64.0.7", ("localhost",)), ("localhost", ("any",)), ("10.0.0.1", ("100.64.0.0/10",))]
)
def test_a_probe_the_ip_filter_would_drop_is_skipped(
    bind: str, allow: tuple[str, ...], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    endpoint = Endpoint(**{**ENDPOINT.__dict__, "probe_bind": bind, "ip_address_allow": allow})
    result = run(PYTHON, endpoint=endpoint)

    assert result.succeeded, result.error
    verify = argv_of(result, "--impl python")
    assert "--no-probe" in verify
    assert "--host" not in verify
    assert f"Skipping the HTTP probe of {UNIT}" in caplog.text


def test_a_unit_or_drop_in_names_the_metrics_httpd_binary_it_runs() -> None:
    assert switch.named_binary(dropin_text(BINARY).splitlines()) == BINARY
    assert switch.named_binary(unit_text().splitlines()) == BINARY
    assert switch.named_binary(["[Service]", "ExecStart=/usr/bin/python3 -I /x.py"]) == ""
    assert switch.named_binary(None) == ""
    assert switch.named_binary(["ExecStart="]) == ""


# -- the three ports ----------------------------------------------------------------------

TS = "100.64.0.10"


def thermal_cfg(**changes: Any) -> thermal.ThermalMonitoringConfig:
    return thermal.ThermalMonitoringConfig.model_validate({"auth_user": "nyxmon", "secrets": "s.yml", **PIN, **changes})


def static_cfg(tmp_path: Path, **changes: Any) -> StaticSiteConfig:
    return StaticSiteConfig(source_path=make_site(tmp_path), traefik_host="static.test.example", **changes)


def service_lines(unit: str) -> list[str]:
    """The ``[Service]`` lines of a unit without identity, command and restart policy."""

    lines: list[str] = []
    section = ""
    for line in unit.splitlines():
        if line.startswith("["):
            section = line
        elif (
            section == "[Service]"
            and "=" in line
            and not line.startswith("#")
            and line.split("=", 1)[0] not in ("Type", "User", "Group", "ExecStart", "Restart", "RestartSec")
        ):
            lines.append(line)
    return lines


def test_thermal_inputs_mirror_its_unit() -> None:
    cfg = thermal_cfg()
    endpoint = thermal.httpd_endpoint(cfg, TS)

    assert endpoint.argv == (
        *("json-file", "--bind", TS, "--port", "9104", "--path", "/.well-known/thermal"),
        *("--json-path", "/var/lib/thermal-metrics/thermal.json"),
        *("--htpasswd-file", "/etc/thermal-metrics-endpoint/htpasswd"),
        *("--realm", "thermal-metrics", "--server-name", "thermal-metrics-httpd/0.1"),
    )
    unit = thermal.render_endpoint_unit(cfg, TS)
    assert "IPAddressAllow=localhost\nIPAddressAllow=100.64.0.0/10\n" in unit
    assert endpoint.ip_address_allow == ("localhost", "100.64.0.0/10")
    assert f"ReadOnlyPaths={cfg.site_path}\n" in unit
    assert f"ExecStart={switch.exec_start(cfg, endpoint.argv)}\n" in unit
    assert (endpoint.user, endpoint.group) == ("metrics", "metrics")
    assert (endpoint.python_script, endpoint.retired_script) == ("", "/usr/local/bin/thermal_metrics_httpd.py")
    assert switch.problems(endpoint) == []


def test_static_site_sandbox_is_its_units_service_lines(tmp_path: Path) -> None:
    cfg = static_cfg(tmp_path, service_name="benchmarks-static", site_path="/srv/benchmarks-static/site")
    endpoint = static_site.httpd_endpoint(cfg)

    assert list(endpoint.sandbox) == service_lines(static_site.render_unit(cfg))
    assert endpoint.argv == (
        "static",
        "--bind",
        "127.0.0.1",
        "--port",
        "10061",
        "--root",
        "/srv/benchmarks-static/site",
    )
    assert (endpoint.probe_expect, endpoint.probe_path, endpoint.ip_address_allow) == ("static", "/", ("any",))
    assert switch.problems(endpoint) == []


def test_logyard_sandbox_is_its_units_environment(tmp_path: Path) -> None:
    cfg = core_config(make_source(tmp_path))
    health = HealthEndpoint(
        **PIN, selector='{host="macmini",source_type="journald"}', units=({"id": "vector", "unit": "vector.service"},)
    )
    cfg = cfg.model_copy(update={"health": health})
    endpoint = logyard_core.health_httpd_endpoint(cfg, health)

    environment = [line for line in service_lines(logyard_core.render_health_unit(cfg)) if line != "Type=simple"]
    assert list(endpoint.sandbox) == environment
    assert len(environment) == 10
    assert 'Environment="LOGYARD_HEALTH_SELECTOR={host=\\"macmini\\",source_type=\\"journald\\"}"' in environment
    assert endpoint.argv == ("logyard-health",)
    # Loki /ready and two queries (10 s each), systemctl per unit (5 s), 5 s on top.
    assert endpoint.probe_timeout == 10 * 3 + 5 * 1 + 5
    assert (endpoint.user, endpoint.group, endpoint.probe_expect) == ("logyard", "logyard", "logyard-health")
    assert switch.problems(endpoint) == []


def before_the_retirement(unit: str, script: str, unit_file: str) -> dict[str, Any]:
    """The facts every host had: the unit file names the Python script, the drop-in the Rust binary."""

    dropin = f"/etc/systemd/system/{unit}.service.d/metrics-httpd-impl.conf"
    python_unit = re.sub(r"(?m)^ExecStart=.*$", f"ExecStart=/usr/bin/python3 {script}", unit_file)
    return {
        **running(unit),
        **fakehost.file(f"/etc/systemd/system/{unit}.service", python_unit),
        **fakehost.file(dropin, dropin_text(BINARY)),
        **fakehost.file(script, "#!/usr/bin/python3\n", mode="-rwxr-xr-x"),
    }


def test_thermal_retires_the_drop_in_and_the_script_with_one_restart_of_the_endpoint() -> None:
    cfg = thermal_make_cfg()
    unit, script = "thermal-metrics-endpoint", "/usr/local/bin/thermal_metrics_httpd.py"
    before = before_the_retirement(unit, script, thermal.render_endpoint_unit(cfg, THERMAL_TS))
    result = thermal_run({**thermal_converged(cfg), **before}, cfg)

    assert result.mutating_changed_ops == [
        f"{THERMAL_P}Remove the former metrics-httpd-impl.conf of {unit}",
        f"{THERMAL_P}Remove /etc/systemd/system/{unit}.service.d if it is empty",
        f"{THERMAL_P}Install systemd unit {unit}.service",
        f"{THERMAL_P}Reload systemd for the thermal metrics units",
        f"{THERMAL_P}Restart {unit}.service",
        f"{THERMAL_P}Remove the retired Python server {script}",
        f"{THERMAL_P}Prune old metrics-httpd versions",
    ]
    names = [op.name for op in result.ops]
    assert names.index(f"{THERMAL_P}Restart {unit}.service") < names.index(verify_op(THERMAL_P, unit))
    assert names.index(verify_op(THERMAL_P, unit)) < names.index(
        f"{THERMAL_P}Remove the retired Python server {script}"
    )
    check = argv_of(result, "--check-config")
    assert check[check.index("--property=User=metrics") : check.index(BINARY)] == [
        *("--property=User=metrics", "--property=Group=metrics", "--property=NoNewPrivileges=yes"),
        *("--property=ProtectSystem=strict", "--property=ProtectHome=yes", "--property=PrivateTmp=yes"),
        "--property=ReadOnlyPaths=/var/lib/thermal-metrics",
    ]


def test_static_site_on_rust_retires_the_drop_in_and_the_script(tmp_path: Path) -> None:
    cfg = static_cfg(tmp_path, httpd_impl="rust", **PIN)
    script = "/usr/local/libexec/static-site-httpd.py"
    before = before_the_retirement("static-site", script, static_site.render_unit(cfg))
    result = static_deploy(cfg, {**static_converged(cfg), **before})

    prefix = "Deploy static site | "
    assert result.mutating_changed_ops == [
        f"{prefix}Remove the former metrics-httpd-impl.conf of static-site",
        f"{prefix}Remove /etc/systemd/system/static-site.service.d if it is empty",
        f"{prefix}Install systemd unit static-site.service",
        f"{prefix}Reload systemd for static-site.service",
        f"{prefix}Restart static-site.service",
        f"{prefix}Remove the retired Python server {script}",
        f"{prefix}Prune old metrics-httpd versions",
    ]
    names = [op.name for op in result.ops]
    assert names.index(verify_op(prefix, "static-site")) < names.index(f"{prefix}Check loopback static service")


def test_static_site_switched_to_python_installs_its_server_and_names_it(tmp_path: Path) -> None:
    rust = static_cfg(tmp_path, httpd_impl="rust", **PIN)
    cfg = rust.model_copy(update={"httpd_impl": "python"})
    unit = fakehost.file("/etc/systemd/system/static-site.service", static_site.render_unit(rust))
    missing = {k: v for k, v in static_converged(cfg).items() if "static-site-httpd.py" not in k}
    result = static_deploy(cfg, {**missing, **unit, **running("static-site")})

    names = result.mutating_changed_ops
    assert "Deploy static site | Install static HTTP server" in names
    assert "Deploy static site | Restart static-site.service" in names
    assert not any("retired" in name for name in names)
    assert b"ExecStart=/usr/bin/python3 /usr/local/libexec/static-site-httpd.py\n" in result.upload(
        "/etc/systemd/system/static-site.service"
    )


def test_logyard_checks_the_health_endpoint_in_its_environment(tmp_path: Path) -> None:
    base = core_config(make_source(tmp_path))
    health = HealthEndpoint(**PIN)
    cfg = base.model_copy(update={"health": health})
    unit, script = "logyard-health-endpoint", "/usr/local/bin/logyard_health_httpd.py"
    before = before_the_retirement(unit, script, logyard_core.render_health_unit(cfg))
    result = logyard_deploy(cfg, {**logyard_converged(cfg), **before})

    assert result.mutating_changed_ops == [
        f"{LOGYARD_P}Remove the former metrics-httpd-impl.conf of {unit}",
        f"{LOGYARD_P}Remove /etc/systemd/system/{unit}.service.d if it is empty",
        f"{LOGYARD_P}Install systemd unit {unit}.service",
        f"{LOGYARD_P}Reload systemd for {unit}.service",
        f"{LOGYARD_P}Restart {unit}.service",
        f"{LOGYARD_P}Remove the retired Python server {script}",
        f"{LOGYARD_P}Prune old metrics-httpd versions",
    ]
    environment = [f"--property={line}" for line in logyard_core.health_httpd_endpoint(cfg, health).sandbox]
    assert argv_of(result, "--check-config") == [
        *("systemd-run", "--wait", "--pipe", "--collect", "--quiet"),
        *("--property=User=logyard", "--property=Group=logyard", *environment),
        *(BINARY, "logyard-health", "--check-config"),
    ]
    verify = argv_of(result, "--impl rust")
    assert verify[verify.index("--expect") :][:4] == ["--expect", "logyard-health", "--timeout", "35"]


# -- files/verify_host.py ----------------------------------------------------------------


class Answer(http.server.BaseHTTPRequestHandler):
    status = 401
    headers_out: ClassVar[dict[str, str]] = {"WWW-Authenticate": 'Basic realm="demo-metrics"'}
    body = b""

    def do_GET(self) -> None:
        self.send_response(self.status)
        for key, value in self.headers_out.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def server() -> Iterator[Callable[..., int]]:
    servers: list[http.server.HTTPServer] = []

    def start(status: int, headers: dict[str, str] | None = None, body: bytes = b"") -> int:
        handler = type("Handler", (Answer,), {"status": status, "headers_out": headers or {}, "body": body})
        httpd = http.server.HTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        servers.append(httpd)
        return int(httpd.server_address[1])

    yield start
    for httpd in servers:
        httpd.shutdown()
        httpd.server_close()


class FakeHost:
    """A fake ``systemctl`` and ``/proc`` for one unit's main process (pid 4242)."""

    def __init__(self, base: Path) -> None:
        self.base = base
        self.proc = base / "proc"
        self.binary = base / "opt/metrics-httpd/0.1.0/metrics-httpd"
        self.binary.parent.mkdir(parents=True)
        self.binary.write_text("#!/bin/sh\n")
        self.systemctl = base / "systemctl"
        self.unit("active", "4242")

    def unit(self, state: str, pid: str) -> None:
        stubs.install(
            self.systemctl,
            f'#!/bin/sh\ncase "$1" in is-active) echo {state} ;; show) echo {pid} ;; *) exit 1 ;; esac\n',
        )

    def process(self, exe: Path | str, *words: str) -> None:
        directory = self.proc / "4242"
        directory.mkdir(parents=True, exist_ok=True)
        if (directory / "exe").is_symlink():
            (directory / "exe").unlink()
        (directory / "exe").symlink_to(exe)
        (directory / "cmdline").write_bytes(b"\0".join(w.encode() for w in words) + b"\0")

    def verify(self, *args: str) -> subprocess.CompletedProcess[str]:
        argv = [sys.executable, "-I", "-", "--unit", "demo", "--systemctl", str(self.systemctl)]
        argv += ["--proc-root", str(self.proc), "--retries", "1", "--delay", "0", *args]
        env = {**os.environ, "HOME": str(self.base)}
        return subprocess.run(
            argv, input=switch.VERIFY_SCRIPT, capture_output=True, text=True, timeout=60, check=False, env=env
        )


@pytest.fixture
def fake(tmp_path: Path) -> FakeHost:
    return FakeHost(tmp_path)


def probe_args(port: int, expect: str = "unauthorized", realm: str = "demo-metrics") -> list[str]:
    args = ["--host", "127.0.0.1", "--port", str(port), "--path", "/x", "--expect", expect, "--timeout", "5"]
    return args + (["--realm", realm] if expect == "unauthorized" else [])


def test_verify_rust_by_its_executable_and_a_401_with_the_realm(fake: FakeHost, server: Callable[..., int]) -> None:
    port = server(401, {"WWW-Authenticate": 'Basic realm="demo-metrics"'})
    fake.process(fake.binary, str(fake.binary), "json-file")

    result = fake.verify("--impl", "rust", "--binary", str(fake.binary), *probe_args(port))

    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("ok demo runs impl rust")


def test_verify_rust_accepts_the_resolved_binary(fake: FakeHost) -> None:
    link = fake.base / "opt/current"
    link.symlink_to(fake.binary.parent)
    fake.process(os.path.realpath(fake.binary))

    result = fake.verify("--impl", "rust", "--binary", str(link / "metrics-httpd"), "--no-probe")

    assert result.returncode == 0, result.stderr
    assert "probe skipped" in result.stdout


def test_verify_rust_refuses_another_executable(fake: FakeHost) -> None:
    fake.process("/usr/bin/python3.12", "/usr/bin/python3", "/usr/local/bin/demo.py")

    result = fake.verify("--impl", "rust", "--binary", str(fake.binary), "--no-probe")

    assert result.returncode == 1
    assert "does not run the selected implementation (impl rust" in result.stderr
    assert "exe=/usr/bin/python3.12" in result.stderr


def test_verify_python_by_its_script_word(fake: FakeHost) -> None:
    fake.process("/usr/bin/python3.12", "/usr/bin/python3", "/usr/local/bin/demo.py", "--port", "9104")

    assert fake.verify("--impl", "python", "--python-script", "/usr/local/bin/demo.py", "--no-probe").returncode == 0
    wrong = fake.verify("--impl", "python", "--python-script", "/usr/local/bin/other.py", "--no-probe")
    assert wrong.returncode == 1
    assert "a command line with /usr/local/bin/other.py" in wrong.stderr


@pytest.mark.parametrize(("state", "pid"), [("failed", "4242"), ("active", "0"), ("activating", "")])
def test_verify_needs_an_active_unit_with_a_main_process(fake: FakeHost, state: str, pid: str) -> None:
    fake.process("/usr/bin/python3.12", "/usr/bin/python3", "/usr/local/bin/demo.py")
    fake.unit(state, pid)

    result = fake.verify("--impl", "python", "--python-script", "/usr/local/bin/demo.py", "--no-probe")

    assert result.returncode == 1
    assert f"state={state} pid={pid}" in result.stderr


@pytest.mark.parametrize(
    ("status", "headers", "body", "expect", "ok"),
    [
        (401, {"WWW-Authenticate": 'Basic realm="demo-metrics"'}, b"", "unauthorized", True),
        (401, {"WWW-Authenticate": 'Basic realm="other"'}, b"", "unauthorized", False),
        (401, {}, b"", "unauthorized", False),
        (200, {}, b"{}", "unauthorized", False),
        (200, {}, json.dumps({"status": "ok"}).encode(), "logyard-health", True),
        (200, {}, json.dumps({"loki": {}}).encode(), "logyard-health", False),
        (200, {}, b"[1]", "logyard-health", False),
        (200, {}, b"not json", "logyard-health", False),
        (503, {}, json.dumps({"status": "critical"}).encode(), "logyard-health", False),
        (200, {}, b"<html></html>", "static", True),
        (301, {"Location": "/x/"}, b"", "static", False),
        (404, {}, b"", "static", False),
    ],
)
def test_verify_probe_answers(
    fake: FakeHost,
    server: Callable[..., int],
    status: int,
    headers: dict[str, str],
    body: bytes,
    expect: str,
    ok: bool,
) -> None:
    port = server(status, headers, body)
    fake.process("/usr/bin/python3.12", "/usr/bin/python3", "/usr/local/bin/demo.py")

    result = fake.verify("--impl", "python", "--python-script", "/usr/local/bin/demo.py", *probe_args(port, expect))

    assert result.returncode == (0 if ok else 1), result.stderr
    if not ok:
        assert f"answered status {status}" in result.stderr
        assert "Nothing was pinned or pruned." in result.stderr


def test_verify_reports_an_endpoint_that_does_not_answer(fake: FakeHost, server: Callable[..., int]) -> None:
    port = server(200)
    fake.process("/usr/bin/python3.12", "/usr/bin/python3", "/usr/local/bin/demo.py")

    result = fake.verify("--impl", "python", "--python-script", "/usr/local/bin/demo.py", *probe_args(port + 1))

    assert result.returncode == 1
    assert "ConnectionRefusedError" in result.stderr or "answered" in result.stderr


def test_verify_sends_no_credentials(fake: FakeHost) -> None:
    seen: list[str | None] = []

    class Recorder(Answer):
        def do_GET(self) -> None:
            seen.append(self.headers.get("Authorization"))
            super().do_GET()

    httpd = http.server.HTTPServer(("127.0.0.1", 0), Recorder)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        fake.process("/usr/bin/python3.12", "/usr/bin/python3", "/usr/local/bin/demo.py")
        # A login for every host in the HOME the script runs with: never used.
        (fake.base / ".netrc").write_text("default login user password fixture\n")
        result = fake.verify(
            "--impl", "python", "--python-script", "/usr/local/bin/demo.py", *probe_args(httpd.server_address[1])
        )
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert result.returncode == 0, result.stderr
    assert seen == [None]


@pytest.mark.parametrize("inputs_changed", [False, True])
def test_dns_optin_only_runs_transient_check_for_actual_input_change(inputs_changed: bool) -> None:
    @deploy("Switch")
    def body() -> None:
        switch.verify(
            switch.select(ENDPOINT, PYTHON_PINNED, check_when=lambda: inputs_changed, transient_check_is_mutation=True)
        )

    result = run_deploy_fake(body, responses={**fakehost.LINUX, **installed()})
    assert result.succeeded, result.error
    assert ran(result, "--check-config") is inputs_changed
    label = f"{P}Check the metrics-httpd {VERSION} configuration of {UNIT}"
    assert (label in result.mutating_changed_ops) is inputs_changed


@pytest.mark.parametrize("fields", [PYTHON_PINNED, RUST])
def test_dns_optin_cannot_skip_new_binary_or_rust_switch(fields: HttpdSwitchFields) -> None:
    @deploy("Switch")
    def body() -> None:
        switch.verify(switch.select(ENDPOINT, fields, check_when=lambda: False, transient_check_is_mutation=True))

    for responses in ({}, installed() if fields.httpd_impl == "rust" else {}):
        result = run_deploy_fake(body, responses={**fakehost.LINUX, **responses})
        assert result.succeeded, result.error
        assert ran(result, "--check-config")
        assert f"{P}Check the metrics-httpd {VERSION} configuration of {UNIT}" in result.mutating_changed_ops


def test_dns_optin_failed_rust_check_never_removes_the_dropin() -> None:
    @deploy("Switch")
    def body() -> None:
        switch.select(ENDPOINT, RUST, check_when=lambda: False, transient_check_is_mutation=True)

    result = run_deploy_fake(
        body,
        responses={
            **fakehost.LINUX,
            **installed(),
            **fakehost.file(DROPIN, dropin_text(BINARY)),
            "--check-config": {"success": False, "stderr": ["fixture failure"]},
        },
    )
    assert not result.succeeded
    assert not ran(result, "rm -f")
