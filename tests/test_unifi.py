"""Existing-install admission, rendered files, no-op and secret regression tests."""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import shlex
import shutil
import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from pydantic import ValidationError
from pyinfra.api import Config

from ops_deploy.core.secrets import SecretRef, SecretValues
from ops_deploy.services.unifi import UnifiConfig, deploy_unifi
from ops_deploy.services.unifi.deploy import (
    FIREWALL_RULES,
    LOG_DIR,
    LOOSE_LOGS_PROBE,
    PREFLIGHT_COMMAND,
    PRIVATE_LOGS_CHECK,
    TIGHTEN_LOGS,
    payload,
)
from ops_deploy.services.unifi.render import render_template, role_vars
from ops_deploy.testing import run_deploy_fake
from tests import fakehost
from tests.goldens import assert_golden

ROOT = Path(__file__).parents[1]
PACKAGE = ROOT / "src/ops_deploy/services/unifi"
GOLDEN = Path(__file__).parent / "golden" / "unifi"
CFG = UnifiConfig(
    installed_package_version="9.5.21-31260-1",
    controller_bind_address="10.2.3.4",
    external_hostname="unifi.example.com",
)
SENTINEL = "unifi-probe-sentinel-4XvkZ"
SECRETS = SecretValues(SecretRef("secrets/test.yml"), {"mongodb_password": SENTINEL})
ARGS = "/etc/unifi-secrets/mongodb.jvmargs"
UNIT = "/etc/systemd/system/unifi.service"
ROUTE = "/etc/traefik/dynamic/unifi.yml"
# Fact matching uses substrings: this one is only in the loose-log probe.
LOOSE_PROBE_KEY = "-print -quit ) ||"
TIGHTEN_NAME = "Converge existing UniFi | Remove group write and other access from existing UniFi logs"


def host_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("unifi_preflight", PACKAGE / "files/preflight.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def converged(**overrides: Any) -> dict[str, Any]:
    content = render_template(CFG, "mongodb.jvmargs.j2", mongodb_password=SENTINEL)
    facts = {
        **fakehost.LINUX,
        "existing-install": ["ready"],
        # Fact matching uses substrings of the script's source, not operation names.
        "Only a private temporary mongosh HOME": ["ready"],
        "Is a UniFi restart owed?": ["current"],
        "show -p NeedDaemonReload --value unifi.service": ["no"],
        "ufw show added": [
            f"ufw allow {port}/{proto} comment {shlex.quote(comment)}" for port, proto, comment in FIREWALL_RULES
        ],
        **fakehost.directory("/etc/unifi-secrets", mode="drwxr-x---"),
        **fakehost.file(ARGS, content, mode="-rw-r-----"),
        **fakehost.stat(ARGS, group="unifi", mode="-rw-r-----"),
        **fakehost.file(UNIT, render_template(CFG, "unifi.service.j2")),
        **fakehost.directory("/etc/systemd/system"),
        **fakehost.directory("/etc/logrotate.d"),
        **fakehost.directory("/etc/cron.daily"),
        **fakehost.directory("/etc/traefik/dynamic"),
        **fakehost.file(ROUTE, render_template(CFG, "unifi.traefik.yml.j2")),
        **fakehost.file("/etc/logrotate.d/mongodb", render_template(CFG, "mongodb-logrotate.j2")),
        **fakehost.file(
            "/etc/cron.daily/mongodb-log-check", render_template(CFG, "mongodb-log-check.sh.j2"), mode="-rwxr-xr-x"
        ),
        **fakehost.service("unifi.service"),
        LOOSE_PROBE_KEY: [],
    }
    facts.update(fakehost.stat("/etc/unifi-secrets", group="unifi", mode="drwxr-x---"))
    facts.update(fakehost.stat(LOG_DIR, user="unifi", group="unifi", mode="drwxr-x---"))
    return {**overrides, **{key: value for key, value in facts.items() if key not in overrides}}


def test_converged_controller_has_zero_mutating_operations() -> None:
    run = run_deploy_fake(deploy_unifi, CFG, SECRETS, responses=converged())
    assert run.succeeded, run.error
    assert run.mutating_changed_ops == []
    assert run.uploads == []
    assert not any(command.startswith("systemctl") and "mongod" in command for command in run.executed_commands)


def test_open_log_directory_is_locked_without_restart() -> None:
    run = run_deploy_fake(
        deploy_unifi,
        CFG,
        SECRETS,
        responses=converged(**fakehost.stat(LOG_DIR, user="unifi", group="unifi", mode="drwxr-xr-x")),
    )
    assert run.succeeded, run.error
    assert run.mutating_changed_ops == ["Converge existing UniFi | Lock UniFi log directory"]
    assert f"chmod 750 {LOG_DIR}" in run.executed_commands
    assert not any(command.startswith("systemctl restart") for command in run.executed_commands)
    assert TIGHTEN_LOGS not in run.executed_commands


@pytest.mark.parametrize("probe_answer", [[f"{LOG_DIR}/server.log"], ["ops-deploy-probe-failed"]])
def test_existing_open_log_files_are_tightened_as_the_service_user(probe_answer: list[str]) -> None:
    run = run_deploy_fake(deploy_unifi, CFG, SECRETS, responses=converged(**{LOOSE_PROBE_KEY: probe_answer}))
    assert run.succeeded, run.error
    assert run.mutating_changed_ops == [TIGHTEN_NAME]
    assert TIGHTEN_LOGS in run.executed_commands
    assert not any(command.startswith("systemctl restart") for command in run.executed_commands)
    # After the rollout (files the previous process wrote), before the final check.
    names = [op.name.split(" | ", 1)[1] for op in run.ops]
    tighten = names.index(TIGHTEN_NAME.split(" | ", 1)[1])
    assert names.index("Restart unifi.service") < tighten < names.index("Probe again: UniFi logs private")


def test_log_commands_never_follow_links_or_widen_modes() -> None:
    probe = shlex.split(LOOSE_LOGS_PROBE.split("|| ", 1)[1])
    assert LOOSE_LOGS_PROBE.startswith(f"test ! -d {LOG_DIR} || ")
    assert probe[:5] == ["find", LOG_DIR, "-xdev", "-mindepth", "1"]
    assert "-L" not in probe
    assert "-follow" not in probe
    # Directories wider than 0750, files wider than 0640.
    assert probe[probe.index("d") + 2] == "/0027"
    assert probe[probe.index("f") + 2] == "/0137"
    assert TIGHTEN_LOGS.startswith("cd / && ")
    tighten = shlex.split(TIGHTEN_LOGS.removeprefix("cd / && "))
    assert tighten[:4] == ["runuser", "-u", "unifi", "--"]
    assert "-L" not in tighten
    assert "-follow" not in tighten
    modes = [tighten[i + 1] for i, word in enumerate(tighten) if word == "chmod"]
    assert modes == ["g-w,o-rwx", "u-x,g-wx,o-rwx"]
    assert all("+" not in mode for mode in modes)
    assert PRIVATE_LOGS_CHECK.startswith(f'[ "$(stat -c %a:%U:%G {LOG_DIR})" = 750:unifi:unifi ]')
    assert LOOSE_LOGS_PROBE in PRIVATE_LOGS_CHECK


def test_log_commands_on_a_real_tree(tmp_path: Path) -> None:
    """The probe's ``find`` selects exactly the entries that are too open."""

    if shutil.which("find") is None or subprocess.run(["find", "--version"], capture_output=True).returncode:
        pytest.skip("GNU find required")
    root = tmp_path / "logs"
    (root / "remote").mkdir(parents=True)
    entries = {
        "server.log": 0o644,
        "mongod.log": 0o600,
        "private.log": 0o640,
        "group-writable.log": 0o660,
        "executable.log": 0o740,
        "remote/device.log": 0o644,
    }
    for name, mode in entries.items():
        (root / name).write_text("x")
        (root / name).chmod(mode)
    (root / "remote").chmod(0o755)
    (root / "link").symlink_to(tmp_path / "outside")
    probe = shlex.split(LOOSE_LOGS_PROBE.split("|| ", 1)[1].replace(LOG_DIR, str(root)))
    probe.remove("-quit")
    found = {Path(line).relative_to(root).as_posix() for line in subprocess.check_output(probe, text=True).split()}
    assert found == {"server.log", "group-writable.log", "executable.log", "remote", "remote/device.log"}
    tighten = shlex.join(shlex.split(TIGHTEN_LOGS.removeprefix("cd / && ").replace(LOG_DIR, str(root)))[4:])
    # Start where the user cannot enter, like pyinfra's /root for unifi; the
    # command's own ``cd /`` must make find work anyway.
    closed = tmp_path / "closed"
    closed.mkdir()
    enter_and_close = f"cd {shlex.quote(str(closed))} && chmod 000 . && "
    try:
        if os.geteuid() != 0:
            # Without the ``cd /``, find fails there (root could enter anyway).
            failing = subprocess.run(["sh", "-c", enter_and_close + tighten], capture_output=True, text=True)
            assert failing.returncode != 0, failing
            closed.chmod(0o755)
        subprocess.run(["sh", "-c", enter_and_close + "cd / && " + tighten], check=True)
    finally:
        closed.chmod(0o755)
    assert subprocess.check_output(probe, text=True) == ""
    modes = {name: (root / name).stat().st_mode & 0o777 for name in [*entries, "remote"]}
    assert modes == {
        "server.log": 0o640,
        "mongod.log": 0o600,
        "private.log": 0o640,
        "group-writable.log": 0o640,
        "executable.log": 0o640,
        "remote/device.log": 0o640,
        "remote": 0o750,
    }


@pytest.mark.parametrize(
    ("stat_answer", "find_status", "find_output", "expected"),
    [
        ("750:unifi:unifi", 0, "", ("private", 0)),
        ("750:unifi:unifi", 0, f"{LOG_DIR}/server.log", ("", 1)),
        ("750:unifi:unifi", 1, "", ("", 1)),
        ("755:unifi:unifi", 0, "", ("", 1)),
    ],
)
def test_final_log_check_fails_closed(
    tmp_path: Path, stat_answer: str, find_status: int, find_output: str, expected: tuple[str, int]
) -> None:
    """The final check prints ``private`` only for a 0750 directory and a find that succeeded with no output."""

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "stat").write_text(f"#!/bin/sh\necho {stat_answer}\n")
    (bin_dir / "find").write_text(f"#!/bin/sh\nprintf '%s' '{find_output}'\nexit {find_status}\n")
    for tool in ("stat", "find"):
        (bin_dir / tool).chmod(0o755)
    script = PRIVATE_LOGS_CHECK.replace(f"test ! -d {LOG_DIR} || ", "")
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    result = subprocess.run(["sh", "-c", script], capture_output=True, text=True, env=env)
    assert (result.stdout.strip(), result.returncode) == expected


def test_unit_creates_private_logs() -> None:
    unit = render_template(CFG, "unifi.service.j2")
    service = unit.split("[Service]\n", 1)[1].split("\n[", 1)[0]
    assert "UMask=0027" in service.splitlines()


def test_unit_recreates_the_tmpfs_run_directory() -> None:
    # /usr/lib/unifi/run links to /run/unifi (tmpfs): without RuntimeDirectory=
    # it is gone after every reboot and admission refuses the layout.
    assert '"/usr/lib/unifi/run"' in (PACKAGE / "files/preflight.py").read_text()
    unit = render_template(CFG, "unifi.service.j2")
    service = unit.split("[Service]\n", 1)[1].split("\n[", 1)[0].splitlines()
    for line in ("RuntimeDirectory=unifi", "RuntimeDirectoryMode=0750", "RuntimeDirectoryPreserve=yes"):
        assert line in service


def test_unit_treats_the_sigterm_exit_as_a_clean_stop() -> None:
    # The JVM exits 143 (128 + SIGTERM) when systemd stops it; without this
    # every restart logged "Failed with result 'exit-code'".
    unit = render_template(CFG, "unifi.service.j2")
    service = unit.split("[Service]\n", 1)[1].split("\n[", 1)[0].splitlines()
    assert "KillSignal=SIGTERM" in service
    assert [line for line in service if line.startswith("SuccessExitStatus=")] == ["SuccessExitStatus=143"]


def test_route_drift_only_writes_route_and_does_not_restart() -> None:
    run = run_deploy_fake(deploy_unifi, CFG, SECRETS, responses=converged(**fakehost.file(ROUTE, "drift\n")))
    assert run.succeeded, run.error
    assert run.mutating_changed_ops == ["Converge existing UniFi | Configure /etc/traefik/dynamic/unifi.yml"]
    assert not any(command.startswith("systemctl restart") for command in run.executed_commands)


@pytest.mark.parametrize(
    "answer",
    [
        [],
        ["refused:mongodb_auth_config_drift"],
        ["refused:fresh_database_permissions_insufficient"],
        ["refused:fresh_controller_database_not_empty"],
        ["ops-deploy-probe-failed"],
    ],
)
def test_admission_refuses_before_any_mutation(answer: list[str]) -> None:
    run = run_deploy_fake(
        deploy_unifi, CFG, SECRETS, responses=converged(**{"Only a private temporary mongosh HOME": answer})
    )
    assert not run.succeeded
    assert run.executed_commands == []
    assert run.uploads == []


def test_argfile_drift_restarts_controller_without_leaking_secret(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    run = run_deploy_fake(
        deploy_unifi,
        CFG,
        SECRETS,
        responses=converged(**fakehost.file(ARGS, "drift", mode="-rw-r-----")),
        pyinfra_config=Config(DIFF=True),
    )
    assert run.succeeded, run.error
    assert "systemctl restart unifi.service" in run.executed_commands
    assert SENTINEL not in caplog.text
    assert not any(SENTINEL in command for command in run.executed_commands + run.fact_commands)


def test_lost_restart_is_recovered() -> None:
    run = run_deploy_fake(deploy_unifi, CFG, SECRETS, responses=converged(**{"Is a UniFi restart owed?": ["owed"]}))
    assert run.succeeded, run.error
    assert "systemctl restart unifi.service" in run.executed_commands


@pytest.mark.parametrize("password", ["", "CHANGEME", "with@delimiter", "with\nnewline", "with%20escape"])
def test_ambiguous_uri_credentials_refused_without_host_access(password: str) -> None:
    values = SecretValues(SecretRef("secrets/test.yml"), {"mongodb_password": password})
    with pytest.raises((ValueError, KeyError)):
        payload(CFG, values)


@pytest.mark.parametrize(
    "overrides",
    [
        {"mongodb_enable_auth": False},
        {"version": "9.5.21"},
        {"installed_package_version": "10.0.3-1"},
        {"installed_package_version": "9.5.21-31261-1"},
        {"installed_package_version": "9.5.21-31260-2"},
        {"installed_package_version": ""},
        {"installed_package_version": "9.5.21;echo bad"},
        {"installed_package_version": "9.5.21\n"},
        {"installed_package_version": 9},
        {"controller_bind_address": "host"},
        {"traefik_ip_allowlist": ['bad"yaml']},
        {"traefik_ip_allowlist": ['fe80::1%bad"yaml']},
        {"jvm_min_heap_mb": 4096, "jvm_max_heap_mb": 1024},
    ],
)
def test_unsupported_or_unsafe_config_refused(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        UnifiConfig(**{**CFG.model_dump(), **overrides})


def test_javascript_uses_json_encoding_and_never_writes_database() -> None:
    module = host_module()
    script = module.javascript(json.loads(payload(CFG, SECRETS)))
    assert json.dumps(SENTINEL) in script
    assert "getCmdLineOpts" in script
    assert 'config.get("disableLogging")' in script
    for write in ("createUser", "updateOne", "insertOne", "drop", "config.set"):
        assert write not in script
    assert SENTINEL not in PREFLIGHT_COMMAND


def test_host_failure_never_prints_child_credentials(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = host_module()
    monkeypatch.setattr(module.json, "load", lambda stream: {})

    def fail(payload: Any) -> None:
        raise RuntimeError(SENTINEL)

    monkeypatch.setattr(module, "check", fail)
    assert module.main() == 1
    output = capsys.readouterr()
    assert SENTINEL not in output.out + output.err
    assert output.out == "refused:preflight_failed_use_ansible\n"


@pytest.mark.parametrize("template", sorted(path.name for path in (PACKAGE / "templates").iterdir()))
def test_templates_match_golden(template: str) -> None:
    # Recorded when they equalled the unifi_deploy role's renders, as deployed.
    rendered = render_template(CFG, template, mongodb_password=SENTINEL)
    assert_golden(GOLDEN / template.removesuffix(".j2"), rendered)


def test_unit_runs_java_17_not_the_alternatives_link() -> None:
    # /usr/bin/java follows the alternatives link, which Minecraft's JDK 25
    # took over on macmini; UniFi 9.5 refuses Java outside 17-24 (exit 255).
    java = f"{role_vars(CFG)['unifi_java_home']}/bin/java"
    assert java == "/usr/lib/jvm/java-17-openjdk-amd64/bin/java"
    assert f'Path("{java}").is_file()' in (PACKAGE / "files/preflight.py").read_text()
    unit = render_template(CFG, "unifi.service.j2", mongodb_password=SENTINEL)
    execs = [line for line in unit.splitlines() if line.startswith("Exec")]
    assert [line.split("=", 1)[0] for line in execs] == ["ExecStart", "ExecStop"]
    assert all(line.split("=", 1)[1].startswith(f"{java} ") for line in execs)
    assert "/usr/bin/java" not in unit


def mongodb_state() -> dict[str, Any]:
    return {
        "opts": {
            "security": {"authorization": "enabled"},
            "net": {"bindIp": "127.0.0.1", "port": 27017},
            "systemLog": {"quiet": True, "verbosity": 0},
            "setParameter": {"suppressNoTLSPeerCertificateWarning": True, "diagnosticDataCollectionEnabled": False},
        },
        "parameters": {"suppressNoTLSPeerCertificateWarning": True, "diagnosticDataCollectionEnabled": False},
        "site": True,
        "ha": None,
        "privileges": [],
    }


@pytest.mark.parametrize(
    ("section", "key", "value", "reason"),
    [
        ("security", "authorization", "disabled", "mongodb_auth_config_drift"),
        ("net", "bindIp", "0.0.0.0", "mongodb_bind_config_drift"),
        ("net", "port", 12345, "mongodb_bind_config_drift"),
        ("systemLog", "quiet", False, "mongodb_logging_config_drift"),
        ("parameters", "diagnosticDataCollectionEnabled", True, "mongodb_parameter_drift"),
    ],
)
def test_mongodb_drift_is_refused(section: str, key: str, value: Any, reason: str) -> None:
    module = host_module()
    state = mongodb_state()
    module.check_mongodb_state(state, json.loads(payload(CFG, SECRETS)))
    if section == "parameters":
        state[section][key] = value
    else:
        state["opts"][section][key] = value
    with pytest.raises(ValueError, match=reason):
        module.check_mongodb_state(state, json.loads(payload(CFG, SECRETS)))


@pytest.mark.parametrize("fail", [False, True])
def test_mongosh_client_state_is_private_and_cleaned(monkeypatch: pytest.MonkeyPatch, fail: bool) -> None:
    module = host_module()
    homes: list[Path] = []

    def child(args: list[str], *, stdin: str, env: dict[str, str]) -> str:
        home = Path(env["HOME"])
        homes.append(home)
        assert home.stat().st_mode & 0o777 == 0o700
        settings = home / ".mongodb/mongosh/config"
        assert settings.stat().st_mode & 0o777 == 0o600
        assert json.loads(settings.read_text()) == {"disableLogging": True, "enableTelemetry": False, "updateURL": ""}
        assert SENTINEL not in " ".join(args)
        assert SENTINEL in stdin
        if fail:
            raise RuntimeError(SENTINEL)
        return "OPS_UNIFI=" + json.dumps(mongodb_state())

    monkeypatch.setattr(module, "run", child)
    if fail:
        with pytest.raises(RuntimeError):
            module.mongodb_state(json.loads(payload(CFG, SECRETS)))
    else:
        assert module.mongodb_state(json.loads(payload(CFG, SECRETS))) == mongodb_state()
    assert len(homes) == 1
    assert not homes[0].exists()


def test_missing_ha_site_or_user_refuses_instead_of_creating() -> None:
    module = host_module()
    data = json.loads(payload(CFG, SECRETS))
    data.update(create_homeassistant_user=True, homeassistant_password="fixture")
    state = mongodb_state()
    state["site"] = False
    with pytest.raises(ValueError, match="ha_default_site_missing"):
        module.check_mongodb_state(state, data)
    state["site"] = True
    with pytest.raises(ValueError, match="ha_user_missing"):
        module.check_mongodb_state(state, data)


@pytest.mark.parametrize("active", [True, False])
def test_pending_unit_reload_is_recovered_before_restart_or_start(active: bool) -> None:
    run = run_deploy_fake(
        deploy_unifi,
        CFG,
        SECRETS,
        responses=converged(
            **{
                "Is a UniFi restart owed?": ["owed" if active else "inactive"],
                "show -p NeedDaemonReload --value unifi.service": ["yes"],
                **fakehost.service("unifi.service", running=active),
            }
        ),
    )
    assert run.succeeded, run.error
    commands = run.executed_commands
    action = f"systemctl {'restart' if active else 'start'} unifi.service"
    assert "systemctl daemon-reload" in commands
    assert commands.index("systemctl daemon-reload") < commands.index(action)


def test_runtime_parameters_do_not_assume_getcmdlineopts_boolean_types() -> None:
    module = host_module()
    state = mongodb_state()
    state["opts"]["setParameter"] = {
        "suppressNoTLSPeerCertificateWarning": "true",
        "diagnosticDataCollectionEnabled": "false",
    }
    state["parameters"] = {
        "suppressNoTLSPeerCertificateWarning": True,
        "diagnosticDataCollectionEnabled": False,
    }
    module.check_mongodb_state(state, json.loads(payload(CFG, SECRETS)))
    assert "getParameter:1" in module.javascript(json.loads(payload(CFG, SECRETS)))


@pytest.mark.skipif(not shutil.which("node"), reason="node unavailable for generated Mongo JavaScript fixture")
@pytest.mark.parametrize("representation", ["object", "string"])
def test_generated_mongo_probe_reads_both_privilege_id_representations(representation: str) -> None:
    module = host_module()
    setup = r"""
class Id { constructor(hex) { this.hex=hex; } toString() { return this.hex; } }
const fixtureHa={_id:new Id("012345678901234567890123"),x_shadow:"fixture"};
const fixtureSite={_id:new Id("abcdefabcdefabcdefabcdef")};
const kind=REPRESENTATION;
const docs=[{admin_id:kind==="string"?fixtureHa._id.toString():fixtureHa._id,
             site_id:kind==="string"?fixtureSite._id.toString():fixtureSite._id,role:"readonly",permissions:[]}];
function equal(a,b) { return typeof a===typeof b && (a instanceof Id ? b instanceof Id && a.hex===b.hex : a===b); }
function field(q,v) { return q && q.$in ? q.$in.some(x=>equal(x,v)) : equal(q,v); }
function match(q,d) { return field(q.admin_id,d.admin_id) && field(q.site_id,d.site_id); }
const collection={findOne:q=>docs.find(d=>match(q,d))||null,
                  find:q=>({toArray:()=>docs.filter(d=>match(q,d))})};
const admin={auth:()=>true,runCommand:()=>({ok:1,parsed:{},
  suppressNoTLSPeerCertificateWarning:true,diagnosticDataCollectionEnabled:false})};
const unifi={admin:{findOne:()=>fixtureHa},site:{findOne:()=>fixtureSite},privilege:collection};
const db={getSiblingDB:name=>name==="admin"?admin:unifi};
const config={get:key=>({disableLogging:true,enableTelemetry:false,updateURL:""})[key]};
function quit(code) { process.exit(code); }
function print(value) { console.log(value); }
""".replace("REPRESENTATION", json.dumps(representation))
    script = module.javascript(json.loads(payload(CFG, SECRETS)))
    result = subprocess.run(["node"], input=setup + script, text=True, capture_output=True, check=True, timeout=10)
    state = json.loads(result.stdout.removeprefix("OPS_UNIFI="))
    privileges = state.get("privileges", [state.get("privilege")])
    assert len(privileges) == 1
    assert privileges[0] is not None
    assert privileges[0]["role"] == "readonly"


def test_conflicting_or_missing_ha_privileges_refuse_before_store_access(monkeypatch: pytest.MonkeyPatch) -> None:
    module = host_module()
    monkeypatch.setattr(module, "matches_password", lambda password, hashed: True)
    state = mongodb_state()
    state["ha"] = {"x_shadow": "fixture"}
    data = json.loads(payload(CFG, SECRETS))
    data.update(create_homeassistant_user=True, homeassistant_password="fixture")
    for privileges in ([], [{"role": "readonly", "permissions": []}, {"role": "admin", "permissions": []}]):
        state["privileges"] = privileges
        with pytest.raises(ValueError, match="ha_privilege_drift"):
            module.check_mongodb_state(state, data)


def test_unknown_pending_reload_state_refuses_before_mutation() -> None:
    run = run_deploy_fake(
        deploy_unifi,
        CFG,
        SECRETS,
        responses=converged(**{"show -p NeedDaemonReload --value unifi.service": ["unexpected"]}),
    )
    assert not run.succeeded
    assert run.executed_commands == []


def test_exact_package_version_is_required_and_reaches_admission_payload() -> None:
    values = CFG.model_dump()
    del values["installed_package_version"]
    with pytest.raises(ValidationError, match="installed_package_version"):
        UnifiConfig(**values)
    data = json.loads(payload(CFG, SECRETS))
    assert "version" not in data
    assert data["installed_package_version"] == "9.5.21-31260-1"


@pytest.mark.parametrize(
    ("installed", "expected_reason"),
    [
        ("ii |9.5.21-31260-1", "installation_missing_use_ansible"),
        ("ii |9.5.21-31261-1", "installed_version_mismatch_use_ansible"),
        ("ii |9.5.21-31260-2", "installed_version_mismatch_use_ansible"),
        ("ii |9.5.22-31260-1", "installed_version_mismatch_use_ansible"),
        ("ii |9.5.21", "installed_version_mismatch_use_ansible"),
        ("ii |9.5.21-31260-1~rc1", "installed_version_mismatch_use_ansible"),
        ("rc |9.5.21-31260-1", "installed_version_mismatch_use_ansible"),
        ("iF |9.5.21-31260-1", "installed_version_mismatch_use_ansible"),
        ("", "installed_version_mismatch_use_ansible"),
    ],
)
def test_host_package_admission_uses_exact_status_and_full_version(
    monkeypatch: pytest.MonkeyPatch, installed: str, expected_reason: str
) -> None:
    module = host_module()
    original_read = Path.read_text
    calls: list[list[str]] = []

    def read(path: Path, *args: Any, **kwargs: Any) -> str:
        if str(path) == "/etc/os-release":
            return "ID=ubuntu"
        if str(path) == "/proc/1/comm":
            return "systemd"
        return original_read(path, *args, **kwargs)

    def child(args: list[str], **kwargs: Any) -> str:
        calls.append(args)
        if args[0] == "uname":
            return "x86_64"
        if args[0] == "ip":
            return "8.8.8.8 dev eth0 src 10.2.3.4"
        assert args == ["dpkg-query", "-W", "-f=${db:Status-Abbrev}|${Version}", "unifi"]
        return installed

    monkeypatch.setattr(module.os, "geteuid", lambda: 0)
    monkeypatch.setattr(Path, "read_text", read)
    monkeypatch.setattr(Path, "is_file", lambda path: False)
    monkeypatch.setattr(module, "run", child)
    # The accepted package advances to the deliberately absent installation;
    # all other status/version values must stop at the earlier package guard.
    with pytest.raises(ValueError, match=expected_reason):
        module.check(json.loads(payload(CFG, SECRETS)))
    assert calls[-1][0] == "dpkg-query"


def _monitor(
    tmp_path: Path,
    size: int | None,
    *,
    open_targets: tuple[str, ...],
    on_kill: str,
    show: str = "cat pid",
    rotate_exit: int = 0,
    linked_dir: bool = False,
) -> int:
    """Run the rendered daily monitor against a fake mongod (its /proc fds), systemctl and logrotate.

    In ``open_targets`` and ``on_kill`` LOG is the log as the kernel reports it (the resolved
    path) and FD mongod's first descriptor; ``on_kill`` is what the fake ``systemctl kill`` runs.
    ``linked_dir`` puts the log directory behind a symlink.
    """

    cfg = CFG.model_copy(update={"mongodb_log_max_size_mb": 1})
    log_dir = tmp_path
    if linked_dir:
        (tmp_path / "volume").mkdir(exist_ok=True)
        log_dir = tmp_path / "logs"
        log_dir.symlink_to(tmp_path / "volume")
    log = log_dir / "mongod.log"
    resolved = os.path.realpath(log)
    if size is not None:
        with log.open("wb") as stream:
            stream.truncate(size)
    (tmp_path / "pid").write_text("4242\n")
    fd = tmp_path / "proc" / "4242" / "fd"
    fd.mkdir(parents=True)
    for number, target in enumerate(open_targets, start=3):
        (fd / str(number)).symlink_to(target.replace("LOG", resolved))
    on_kill = on_kill.replace("LOG", shlex.quote(resolved)).replace("FD", shlex.quote(str(fd / "3")))
    for tool, body in {
        # The two GNU stat forms the monitor uses, on top of BSD or GNU stat. Like the
        # kernel's /proc magic links, a descriptor of a renamed or deleted file resolves.
        "stat": 'case $1 in -c%s) wc -c < "$2"; exit ;; esac\n'
        'case $(readlink "$4") in *unreadable*) exit 1 ;; esac\n'
        '/usr/bin/stat -L -c %d:%i "$4" 2>/dev/null || /usr/bin/stat -L -f %d:%i "$4" 2>/dev/null'
        ' || { test -L "$4" && echo "gone:$4"; }',
        "logger": "cat >> messages",
        "sleep": ":",
        "systemctl": f'printf "%s\\n" "$*" >> systemctl.log\ncase $1 in show) {show} ;; kill) {on_kill} ;; esac',
        "logrotate": f'printf "%s\\n" "$@" >> calls\nexit {rotate_exit}',
    }.items():
        path = tmp_path / tool
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
    script = (
        render_template(cfg, "mongodb-log-check.sh.j2")
        .replace("/var/log/mongodb/mongod.log", str(log))
        .replace('PROC="/proc"', f'PROC="{tmp_path / "proc"}"')
        .replace("/usr/sbin/logrotate", "./logrotate")
    )
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    return subprocess.run(["bash", "-c", script], cwd=tmp_path, env=env, timeout=5).returncode


REOPEN = ": >> LOG; ln -sfn LOG FD"


@pytest.mark.parametrize(("offset", "exit_code"), [(-1, 0), (0, 0), (1, 0), (1, 17)])
def test_mongodb_log_monitor(tmp_path: Path, offset: int, exit_code: int) -> None:
    cfg = CFG.model_copy(update={"mongodb_log_max_size_mb": 1})
    assert "    maxsize 1M" in render_template(cfg, "mongodb-logrotate.j2").splitlines()

    returncode = _monitor(tmp_path, 1024 * 1024 + offset, open_targets=("LOG",), on_kill=REOPEN, rotate_exit=exit_code)

    assert returncode == exit_code
    calls = tmp_path / "calls"
    if offset > 0:
        assert calls.read_text().splitlines() == ["-f", "/etc/logrotate.d/mongodb"]
    else:
        assert not calls.exists()
    assert "kill" not in (tmp_path / "systemctl.log").read_text()


def test_mongodb_log_monitor_matches_the_log_by_identity(tmp_path: Path) -> None:
    """Behind a directory symlink /proc shows the resolved path; device and inode still match."""

    (tmp_path / "volume").mkdir()
    (tmp_path / "volume" / "mongod.log.1").write_text("")

    returncode = _monitor(tmp_path, 10, open_targets=("LOG", "LOG.1"), on_kill=REOPEN, linked_dir=True)

    assert returncode == 0
    assert "kill" not in (tmp_path / "systemctl.log").read_text()


# 2026-12-08 on macmini: the old hook signalled nothing, mongod kept writing the
# renamed mongod.log.1 and logrotate left the new empty mongod.log alone.
@pytest.mark.parametrize("size", [0, None, 10])
@pytest.mark.parametrize("target", ["LOG.1", "LOG.1 (deleted)", "LOG (deleted)"])
def test_mongodb_log_monitor_reopens_a_stranded_log(tmp_path: Path, size: int | None, target: str) -> None:
    returncode = _monitor(tmp_path, size, open_targets=(target,), on_kill="test -e LOG && : > present; " + REOPEN)

    assert returncode == 0
    assert "kill --signal=USR1 --kill-who=main mongod.service" in (tmp_path / "systemctl.log").read_text()
    # A leftover log is still there when mongod gets the signal: MongoDB renames it itself.
    assert (tmp_path / "present").exists() is (size is not None)
    if size is not None:
        assert (tmp_path / "mongod.log").stat().st_size == size
    assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize(
    ("on_kill", "state"), [(":", "stranded"), ("echo 0 > pid", "stopped")], ids=["ignored", "mongod exits"]
)
def test_mongodb_log_monitor_fails_when_mongod_does_not_reopen(tmp_path: Path, on_kill: str, state: str) -> None:
    returncode = _monitor(tmp_path, 0, open_targets=("LOG.1",), on_kill=on_kill)

    assert returncode == 1
    assert f"did not reopen {tmp_path / 'mongod.log'} ({state})" in (tmp_path / "messages").read_text()
    assert (tmp_path / "mongod.log").exists()


@pytest.mark.parametrize(
    ("open_target", "show"),
    [("/dev/null", "cat pid"), ("LOG.1", "echo 0"), ("LOG.1", "exit 1"), ("LOG.1", "echo ''")],
    ids=["starting without a log", "stopped", "systemctl fails", "no MainPID"],
)
def test_mongodb_log_monitor_signals_only_on_a_stranded_log(tmp_path: Path, open_target: str, show: str) -> None:
    returncode = _monitor(tmp_path, 0, open_targets=(open_target,), on_kill=REOPEN, show=show)

    assert returncode == (1 if show in {"exit 1", "echo ''"} else 0)
    assert "kill" not in (tmp_path / "systemctl.log").read_text()
    assert (tmp_path / "mongod.log").exists()


@pytest.mark.parametrize(
    ("open_target", "show"), [("/dev/null", "cat pid"), ("LOG.1", "echo 0")], ids=["starting", "stopped"]
)
def test_mongodb_log_monitor_rotates_only_an_open_log(tmp_path: Path, open_target: str, show: str) -> None:
    """Forced rotation signals mongod as well, so it waits until mongod writes the log itself."""

    returncode = _monitor(tmp_path, 2 * 1024 * 1024, open_targets=(open_target,), on_kill=REOPEN, show=show)

    assert returncode == 0
    assert not (tmp_path / "calls").exists()
    assert "kill" not in (tmp_path / "systemctl.log").read_text()


@pytest.mark.parametrize("unlistable", [False, True], ids=["descriptor unreadable", "fd directory unreadable"])
def test_mongodb_log_monitor_fails_when_it_cannot_inspect_mongod(tmp_path: Path, unlistable: bool) -> None:
    fd = tmp_path / "proc" / "4242" / "fd"
    if unlistable:
        try:
            returncode = _monitor_unlistable(tmp_path)
        finally:
            fd.chmod(0o755)
    else:
        returncode = _monitor(tmp_path, 10, open_targets=("/unreadable", "LOG.1"), on_kill=REOPEN)

    assert returncode == 1
    assert "kill" not in (tmp_path / "systemctl.log").read_text()


def _monitor_unlistable(tmp_path: Path) -> int:
    """The fd directory exists but cannot be listed (made so from inside the fake systemctl)."""

    fd = tmp_path / "proc" / "4242" / "fd"
    return _monitor(tmp_path, 10, open_targets=("LOG.1",), on_kill=REOPEN, show=f"chmod 0 {fd}; cat pid")


@pytest.mark.parametrize("enabled", [False, True])
def test_mongodb_monitor_toggle_with_external_policy(enabled: bool) -> None:
    cron = "/etc/cron.daily/mongodb-log-check"
    cfg = CFG.model_copy(update={"mongodb_logrotate_enabled": False, "mongodb_monitor_script_enabled": enabled})
    facts = converged(**fakehost.file("/etc/logrotate.d/mongodb", "# package policy"))
    if enabled:
        facts.update({key: [] for key in fakehost.file(cron, "")})
    run = run_deploy_fake(deploy_unifi, cfg, SECRETS, responses=facts)
    assert run.succeeded, run.error
    operation = f"Configure {cron}" if enabled else "Remove disabled MongoDB log monitor"
    assert run.mutating_changed_ops == [f"Converge existing UniFi | {operation}"]
    if enabled:
        assert any(data == render_template(cfg, "mongodb-log-check.sh.j2").encode() for _, data in run.uploads)
    else:
        assert any(command.startswith("rm ") and cron in command for command in run.executed_commands)


def test_mongodb_postrotate_reports_failed_reopen(tmp_path: Path) -> None:
    policy = render_template(CFG, "mongodb-logrotate.j2")
    # Scheduled logrotate inherits a global create. MongoDB must create its
    # own replacement or its default rename mode archives an empty file.
    assert "nocreate" in policy.split()
    hook = policy.split("    postrotate\n", 1)[1].split("    endscript", 1)[0]
    systemctl = tmp_path / "systemctl"
    systemctl.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > calls\nexit 19\n')
    systemctl.chmod(0o755)
    result = subprocess.run(["/bin/sh", "-c", hook], cwd=tmp_path, env={"PATH": str(tmp_path)}, timeout=5)
    assert result.returncode == 19
    assert (tmp_path / "calls").read_text().splitlines() == [
        "kill",
        "--signal=USR1",
        "--kill-who=main",
        "mongod.service",
    ]
