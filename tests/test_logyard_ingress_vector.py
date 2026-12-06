"""Deploy-level scenarios for logyard ingress, the Vector producer and the whole stack."""

import base64
import hashlib
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from ops_deploy.infra.vector_apt_install import repository_line
from ops_deploy.services.logyard import (
    AllowedPath,
    LogyardIngressConfig,
    LogyardVectorConfig,
    Match,
    deploy_logyard,
    deploy_logyard_ingress,
    deploy_logyard_vector,
)
from ops_deploy.services.logyard import ingress as ingress_module
from ops_deploy.services.logyard import vector as vector_module
from ops_deploy.testing import FakeRun, RecordingRsyncRunner, run_deploy_fake
from tests import fakehost
from tests.hsts import hsts_headers
from tests.logyard_fixtures import ingress_config, make_source, secrets_values, stack_config, vector_config
from tests.test_infra_docker_vector import vector_converged
from tests.test_logyard import converged as core_converged

ROUTE = "/etc/traefik/dynamic/logyard.yml"
INGRESS = "Deploy logyard ingress | "
VECTOR = "Deploy logyard vector | "
FRAGMENT = "/etc/vector/config.d/30-logyard-journald.yaml"
GLOBAL = "/etc/vector/config.d/00-global.yaml"
DEFAULTS = "/etc/default/vector"
VERSION = "vector 0.58.1 (x86_64-unknown-linux-gnu 1a2b3c4 2026-05-01 12:00:00.123456789)"


# -- ingress ------------------------------------------------------------------------


def ingress_converged(cfg: LogyardIngressConfig) -> dict[str, Any]:
    return {
        **fakehost.LINUX,
        **fakehost.directory("/etc/traefik/dynamic"),
        **fakehost.file(ROUTE, ingress_module.render_route(cfg)),
    }


def run_ingress(cfg: LogyardIngressConfig, responses: dict[str, Any] | None = None) -> FakeRun:
    result = run_deploy_fake(deploy_logyard_ingress, cfg, responses=responses or dict(fakehost.LINUX))
    assert result.succeeded, result.error
    return result


def test_ingress_first_run_writes_the_route() -> None:
    cfg = ingress_config()

    run = run_ingress(cfg)

    assert run.upload(ROUTE).decode() == ingress_module.render_route(cfg)
    assert "mkdir -p /etc/traefik/dynamic" in run.executed_commands
    # Like the role: Traefik's file provider picks the route up, nothing restarts it.
    assert not any("traefik" in c and "systemctl" in c for c in run.executed_commands)


def test_ingress_second_run_changes_nothing() -> None:
    cfg = ingress_config()

    run = run_ingress(cfg, ingress_converged(cfg))

    assert run.mutating_changed_ops == []
    assert run.uploaded_paths == []


def test_ingress_change_rewrites_only_the_route() -> None:
    old, new = ingress_config(), ingress_config(middlewares=("auth@file",))

    run = run_ingress(new, ingress_converged(old))

    assert run.mutating_changed_ops == [INGRESS + "Write Traefik route logyard"]
    assert "- auth@file" in run.upload(ROUTE).decode()


def test_ingress_routes_only_the_producer_paths() -> None:
    routers = yaml.safe_load(ingress_module.render_route(ingress_config()))["http"]["routers"]

    rule = routers["logyard-int"]["rule"]
    assert "Path(`/loki/api/v1/push`)" in rule
    assert "Path(`/ready`)" in rule
    assert "Method(`POST`)" in rule
    assert "/query" not in rule
    assert routers["logyard-root"]["middlewares"] == ["logyard-root-redirect"]


def test_ingress_without_resolver_or_redirect() -> None:
    text = ingress_module.render_route(ingress_config(traefik_cert_resolver="", root_redirect_enabled=False))

    parsed = yaml.safe_load(text)["http"]
    assert "logyard-root" not in parsed["routers"]
    assert parsed["routers"]["logyard-int"]["tls"] == {}
    assert "logyard-root-redirect" not in parsed["middlewares"]


@pytest.mark.parametrize(
    "bad",
    [
        {"host": "logyard.example.com"},
        {"host": "bad host"},
        {"backend_url": "ftp://127.0.0.1:3101"},
        {"backend_url": "http://127.0.0.1"},
        {"internal_ip_ranges": ()},
        {"internal_ip_ranges": ("not-a-network",)},
        {"allowed_paths": ()},
        {"allowed_paths": ({"path": "no-slash", "methods": ("GET",)},)},
        {"allowed_paths": ({"path": "/ok", "methods": ()},)},
        {"allowed_paths": ({"path": "/ok", "methods": ("get",)},)},
        {"root_redirect_url": ""},
        {"middlewares": ("bad middleware",)},
        {"unknown": 1},
    ],
)
def test_ingress_config_rejects_bad_inputs(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ingress_config(**bad)


def test_ingress_allowed_path_model() -> None:
    entry = AllowedPath(path="/ready", methods=("GET",))
    assert ingress_config(allowed_paths=(entry,)).allowed_paths == (entry,)


# -- vector ---------------------------------------------------------------------------


def file_as(path: str, text: str, *, group: str, mode: str) -> dict[str, Any]:
    return {**fakehost.file(path, text), **fakehost.stat(path, group=group, mode=mode)}


def vector_host(cfg: LogyardVectorConfig, **drift: str) -> dict[str, Any]:
    """A host where Vector and the Logyard fragment are deployed; ``drift`` overrides file content."""

    content = {
        FRAGMENT: vector_module.render_fragment(cfg),
        GLOBAL: vector_module.render_global(cfg),
    }
    content.update(drift)
    responses: dict[str, Any] = {
        **vector_converged(cfg.apt),
        "vector --version": [VERSION],
        **fakehost.stat("/var/lib/vector", user="vector", mode="drwxr-x---"),
        **fakehost.stat("/etc/vector/config.d", group="vector", mode="drwxr-x---"),
        **fakehost.directory("/etc/default"),
        **file_as(DEFAULTS, "# vector\nVECTOR_CONFIG_DIR=/etc/vector/config.d\n", group="root", mode="-rw-r--r--"),
        **fakehost.service("vector.service"),
    }
    for path, text in content.items():
        responses.update(file_as(path, text, group="vector", mode="-rw-r-----"))
    return responses


def run_vector(cfg: LogyardVectorConfig, responses: dict[str, Any] | None = None) -> FakeRun:
    result = run_deploy_fake(deploy_logyard_vector, cfg, responses=responses or dict(fakehost.UBUNTU))
    assert result.succeeded, (result.error, [op.name for op in result.ops if not op.succeeded])
    return result


def test_vector_first_run_installs_configures_and_starts() -> None:
    cfg = vector_config()

    run = run_vector(cfg)
    commands = run.executed_commands

    assert run.upload(FRAGMENT).decode() == vector_module.render_fragment(cfg)
    assert run.upload(GLOBAL).decode() == 'data_dir: "/var/lib/vector"\n'
    assert run.upload(DEFAULTS).decode() == "VECTOR_CONFIG_DIR=/etc/vector/config.d\n"
    assert "chown vector:vector /var/lib/vector" in commands
    assert "chown root:vector /etc/vector/config.d" in commands
    # The package may have started Vector with its stock config: restart once configured.
    assert "systemctl restart vector.service" in commands
    assert "systemctl enable vector.service" in commands
    assert "systemctl start vector.service" in commands
    # Validation happens before the live files are replaced.
    validate = next(i for i, c in enumerate(commands) if "vector validate" in c)
    assert validate < commands.index("systemctl restart vector.service")
    assert "'/usr/bin/vector' validate" in commands[validate] or "/usr/bin/vector validate" in commands[validate]
    assert not any(c.startswith("mv ") and "30-logyard" in c for c in commands)


def test_vector_second_run_changes_nothing_but_the_validation() -> None:
    cfg = vector_config()

    run = run_vector(cfg, vector_host(cfg))

    assert run.mutating_changed_ops == []
    assert run.uploaded_paths == []
    assert run.changed_ops == [VECTOR + "Validate the live Vector configuration"]
    assert not any("mktemp" in command for command in run.executed_commands)
    # The binary vector.service runs, not whichever ``vector`` comes first on PATH.
    assert any(c.startswith("/usr/bin/vector validate --skip-healthchecks") for c in run.executed_commands)
    assert run.stdin == []


@pytest.mark.parametrize("path", [FRAGMENT, GLOBAL])
@pytest.mark.parametrize(
    "drift",
    [
        {"user": "vector"},
        {"group": "root"},
        {"mode": "-rw-r--r--"},
    ],
)
def test_vector_metadata_drift_stages_before_repair(path: str, drift: dict[str, str]) -> None:
    cfg = vector_config()
    responses = vector_host(cfg)
    attrs = {"user": "root", "group": "vector", "mode": "-rw-r-----", **drift}
    responses.update(fakehost.stat(path, user=attrs["user"], group=attrs["group"], mode=attrs["mode"]))
    run = run_vector(cfg, responses)
    staged = VECTOR + "Validate the staged Vector configuration"
    assert staged in run.mutating_changed_ops
    assert VECTOR + "Validate the live Vector configuration" not in run.changed_ops
    assert any("mktemp" in command for command in run.executed_commands)


def test_vector_rejected_staging_never_replaces_live_fragments() -> None:
    cfg = vector_config()
    responses = {
        "vector validate": {"success": False, "stderr": ["invalid candidate"]},
        **vector_host(cfg, **{FRAGMENT: "sources: {}\n"}),
    }
    run = run_deploy_fake(deploy_logyard_vector, cfg, responses=responses)
    assert not run.succeeded
    assert any("vector validate" in command for command in run.executed_commands)
    assert run.uploaded_paths == []
    assert not any("systemctl restart" in command for command in run.executed_commands)


def test_vector_fragment_change_restarts_vector_once() -> None:
    cfg = vector_config()

    run = run_vector(cfg, vector_host(cfg, **{FRAGMENT: "sources: {}\n"}))

    assert run.mutating_changed_ops == [
        VECTOR + "Validate the staged Vector configuration",
        VECTOR + "Deploy the Logyard Vector config fragment",
        VECTOR + "Restart vector.service",
    ]
    assert run.executed_commands.count("systemctl restart vector.service") == 1


def test_vector_env_line_is_set_when_missing_or_different() -> None:
    cfg = vector_config()
    responses = vector_host(cfg)
    responses.update(
        file_as(DEFAULTS, "# vector\nVECTOR_CONFIG_DIR=/etc/vector\nOTHER=1\n", group="root", mode="-rw-r--r--")
    )

    run = run_vector(cfg, responses)

    assert run.mutating_changed_ops == [
        VECTOR + "Point Vector at its config directory",
        VECTOR + "Restart vector.service",
    ]
    assert run.upload(DEFAULTS).decode() == "# vector\nVECTOR_CONFIG_DIR=/etc/vector/config.d\nOTHER=1\n"


def test_lineinfile_matches_the_modules_behaviour() -> None:
    line = "VECTOR_CONFIG_DIR=/x"
    pattern = "^VECTOR_CONFIG_DIR="
    lineinfile = vector_module.lineinfile

    assert lineinfile("p", pattern, line, current=None) == "VECTOR_CONFIG_DIR=/x\n"
    assert lineinfile("p", pattern, line, current=["A=1"]) == "A=1\nVECTOR_CONFIG_DIR=/x\n"
    # The last match is replaced, earlier ones stay.
    assert lineinfile("p", pattern, line, current=["VECTOR_CONFIG_DIR=a", "B=2", "VECTOR_CONFIG_DIR=b"]) == (
        "VECTOR_CONFIG_DIR=a\nB=2\nVECTOR_CONFIG_DIR=/x\n"
    )
    # A commented-out assignment is not a match.
    assert (
        lineinfile("p", pattern, line, current=["#VECTOR_CONFIG_DIR=a"])
        == "#VECTOR_CONFIG_DIR=a\nVECTOR_CONFIG_DIR=/x\n"
    )


def test_other_global_data_dir_stops_the_deploy_before_any_change() -> None:
    cfg = vector_config()
    responses = vector_host(cfg, **{GLOBAL: 'data_dir: "/srv/vector"\n'})

    run = run_deploy_fake(deploy_logyard_vector, cfg, responses=responses)

    assert not run.succeeded
    assert "uses data_dir=/srv/vector" in str(run.error)
    assert run.executed_commands == []


def test_global_data_dir_helper() -> None:
    from pathlib import PurePosixPath

    default = PurePosixPath("/var/lib/vector")
    assert vector_module.global_data_dir(None, default) == "/var/lib/vector"
    assert vector_module.global_data_dir(["sources: {}"], default) == "/var/lib/vector"
    assert vector_module.global_data_dir(['data_dir: "/x"'], default) == "/x"
    assert vector_module.global_data_dir(["data_dir: /y", "api:", "  enabled: true"], default) == "/y"


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        (VERSION, False),
        ("vector 0.54.0 (x86_64)", False),
        ("vector 0.56.9 (x86_64)", False),
        ("vector 0.57.0 (x86_64)", True),
        ("vector 0.57.3 (x86_64)", True),
        ("vector 0.58.0 (x86_64)", False),
        ("vector 1.0.0", False),
        ("", False),
        ("command not found", False),
    ],
)
def test_only_vector_0_57_confines_loki_labels(output: str, expected: bool) -> None:
    assert vector_module.confines_loki_labels(output) is expected


@pytest.mark.parametrize("version", ["vector 0.45.0 (x86_64-unknown-linux-gnu)", VERSION, "vector 0.63.0 (x86_64)"])
def test_no_vector_gets_the_unconfined_opt_out(version: str) -> None:
    cfg = vector_config(files=({"service": "a", "paths": ("/x.log",)},))
    responses = vector_host(cfg, **{FRAGMENT: "sources: {}\n"})
    responses["vector --version"] = [version]

    run = run_vector(cfg, responses)

    assert run.succeeded
    fragment = run.upload(FRAGMENT).decode()
    assert "dangerously_allow_unconfined_template_resolution" not in fragment
    sinks = yaml.safe_load(fragment)["sinks"]
    for sink in sinks.values():
        assert sorted(sink["labels"]) == ["environment", "host", "level", "service", "source_type"]


def test_vector_0_57_stops_the_deploy_before_any_change() -> None:
    cfg = vector_config()
    # Matchers are tried in order: the packaged binary runs 0.57, a newer
    # ``vector`` earlier on PATH must not let the deploy through.
    responses = {"/usr/bin/vector --version": ["vector 0.57.1 (x86_64-unknown-linux-gnu)"], **vector_host(cfg)}

    run = run_deploy_fake(deploy_logyard_vector, cfg, responses=responses)

    assert not run.succeeded
    assert "upgrade Vector to 0.58 or newer" in str(run.error)
    assert run.executed_commands == []


def test_the_gate_asks_the_packaged_binary_not_path() -> None:
    cfg = vector_config()
    # 0.57 first on PATH, a current packaged binary: vector.service runs the latter.
    # The PATH answer is set after the fixture so vector_host's default cannot
    # replace it; the packaged-path matcher stays first.
    responses = {"/usr/bin/vector --version": [VERSION], **vector_host(cfg)}
    responses["vector --version"] = ["vector 0.57.1 (x86_64-unknown-linux-gnu)"]

    run = run_vector(cfg, responses)

    assert run.succeeded


def test_validation_stages_the_directory_and_validates_it() -> None:
    cfg = vector_config()

    run = run_vector(cfg, vector_host(cfg, **{FRAGMENT: "sources: {}\n"}))

    command = next(c for c in run.executed_commands if "vector validate" in c)
    assert "mktemp -d /tmp/logyard-vector-validate-" in command
    assert 'rm -rf "$dir"' in command
    assert "! -name 30-logyard-journald.yaml ! -name 00-global.yaml" in command
    assert "/usr/bin/vector validate --skip-healthchecks --config-dir" in command
    # A missing config directory (first install) is no reason to fail before validating.
    assert "if [ -d /etc/vector/config.d ]; then find /etc/vector/config.d" in command
    decoded = [base64.b64decode(part).decode() for part in re.findall(r"printf %s (\S+) \| base64 -d", command)]
    assert 'data_dir: "/var/lib/vector"\n' in decoded
    assert vector_module.render_fragment(cfg) in decoded


def test_vector_options_reach_the_fragment() -> None:
    cfg = vector_config(
        include_units=("ssh.service",),
        include_matches=(Match(key="_COMM", value="sshd"),),
        current_boot_only=True,
        ingest_endpoint="https://logyard.example.invalid",
        host_id="fractal",
        environment="staging",
    )

    fragment = yaml.safe_load(vector_module.render_fragment(cfg))

    assert fragment["sources"]["journald_logs"] == {
        "type": "journald",
        "current_boot_only": True,
        "include_units": ["ssh.service"],
        "include_matches": {"_COMM": "sshd"},
    }
    sink = fragment["sinks"]["logyard_loki"]
    assert sink["endpoint"] == "https://logyard.example.invalid"
    assert sink["labels"]["host"] == "fractal"
    assert sink["labels"]["environment"] == "staging"
    assert "dangerously_allow_unconfined_template_resolution" not in sink


@pytest.mark.parametrize(
    "bad",
    [
        {"host_id": "has space"},
        {"host_id": ""},
        {"source_type": "file"},
        {"ingest_endpoint": "ftp://x"},
        {"data_dir": "var/lib/vector"},
        {"config_name": "30-logyard.txt"},
        {"buffer_max_size": 0},
        {"unknown": 1},
    ],
)
def test_vector_config_rejects_bad_inputs(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        vector_config(**bad)


def test_vector_installs_from_the_configured_repository() -> None:
    cfg = vector_config()

    run = run_vector(cfg)

    assert run.upload(cfg.apt.repo_list_file).decode() == repository_line(cfg.apt)


# -- the stack ----------------------------------------------------------------------------


def test_stack_runs_core_ingress_and_vector_in_the_playbooks_order(tmp_path: Path) -> None:
    cfg = stack_config(make_source(tmp_path))

    run = run_deploy_fake(
        deploy_logyard,
        cfg,
        secrets_values(),
        RecordingRsyncRunner(),
        responses={**fakehost.UBUNTU},
    )

    assert run.succeeded, run.error
    uploads = run.uploaded_paths
    order = [
        uploads.index("/etc/logyard/loki-config.yml"),
        uploads.index("/etc/traefik/dynamic/logyard.yml"),
        uploads.index("/etc/vector/config.d/30-logyard-journald.yaml"),
    ]
    assert order == sorted(order)


def test_converged_stack_changes_nothing(tmp_path: Path) -> None:
    cfg = stack_config(make_source(tmp_path))
    core, vector = core_converged(cfg.core), vector_host(cfg.vector)
    responses = {**core, **ingress_converged(cfg.ingress), **vector}
    # Facts that list several hosts' worth of state are the union of both.
    for key in ("dpkg -l", "cat /etc/group", "cat /etc/passwd | cut"):
        responses[key] = list(dict.fromkeys([*core[key], *vector.get(key, [])]))

    run = run_deploy_fake(deploy_logyard, cfg, secrets_values(), RecordingRsyncRunner(), responses=responses)

    assert run.succeeded, run.error
    assert run.mutating_changed_ops == []
    assert run.uploaded_paths == []


def test_ingress_route_sends_hsts_without_preload() -> None:
    assert len(hsts_headers(ingress_module.render_route(ingress_config()))) == 1


# -- vector file sources -----------------------------------------------------------------


RSPAMD = {"service": "rspamd", "paths": ("/var/log/rspamd/rspamd.log",), "acl": "dir"}
ECHOPORT = {
    "service": "echoport-scheduler",
    "paths": ("/home/echoport/logs/scheduler.log", "/home/echoport/logs/cleanup*.log"),
    "kind": "echoport",
    "acl": "files",
}


def test_file_sources_reach_the_fragment_with_their_own_sink() -> None:
    cfg = vector_config(
        files=(
            {
                "service": "traefik-access",
                "paths": ("/var/log/traefik/access.log",),
                "kind": "traefik",
                "sample_rate": 50,
            },
            {"service": "agent", "paths": ("/Users/example/Library/Logs/agent.log",), "fingerprint": "inode"},
        )
    )

    fragment = yaml.safe_load(vector_module.render_fragment(cfg))

    source = fragment["sources"]["logyard_file_traefik_2daccess"]
    assert source["include"] == ["/var/log/traefik/access.log"]
    assert source["read_from"] == "end"
    assert source["fingerprint"] == {"strategy": "checksum"}
    assert fragment["sources"]["logyard_file_agent"]["fingerprint"] == {"strategy": "device_and_inode"}
    sample = fragment["transforms"]["logyard_file_traefik_2daccess_sample"]
    assert sample["rate"] == 50
    assert sample["exclude"] == {"type": "vrl", "source": ".logyard_keep == true"}
    assert fragment["transforms"]["logyard_files_out"]["inputs"] == [
        "logyard_file_traefik_2daccess_sample",
        "logyard_file_agent_parse",
    ]
    sink = fragment["sinks"]["logyard_loki_files"]
    assert sink["inputs"] == ["logyard_files_out"]
    assert sink["labels"]["source_type"] == "file"
    assert sink["buffer"]["type"] == "disk"
    # The journald pipeline stays as it was.
    assert fragment["sinks"]["logyard_loki"]["inputs"] == ["normalize_logs"]
    assert fragment["sinks"]["logyard_loki"]["labels"]["source_type"] == "journald"


TRAEFIK_SOURCE: dict[str, Any] = {
    "service": "traefik-access",
    "paths": ("/var/log/traefik/access.log",),
    "kind": "traefik",
}


@pytest.mark.parametrize(
    "bad",
    [
        {**TRAEFIK_SOURCE, "kind": "plain", "websocket_routes": ({"router": "x@file", "path": "/"},)},
        {**TRAEFIK_SOURCE, "websocket_routes": ({"router": "x@file", "path": "ws"},)},
        {**TRAEFIK_SOURCE, "websocket_routes": ({"router": "x@file", "path": '/a"b'},)},
        {**TRAEFIK_SOURCE, "websocket_routes": ({"router": "x file", "path": "/"},)},
        {**TRAEFIK_SOURCE, "websocket_routes": ({"router": "x@file"},)},
        {**TRAEFIK_SOURCE, "min_level": "warning", "websocket_routes": ({"router": "x@file", "path": "/"},)},
    ],
)
def test_websocket_routes_are_exact_and_for_traefik_only(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        vector_config(files=(bad,))


def test_websocket_routes_reach_the_traefik_parser_only_when_set() -> None:
    plain = vector_module.render_fragment(vector_config(files=(TRAEFIK_SOURCE,)), True)
    routes = ({"router": "openclaw@file", "path": "/"}, {"router": "ha@file", "path": "/api/websocket"})
    listed = vector_module.render_fragment(vector_config(files=({**TRAEFIK_SOURCE, "websocket_routes": routes},)), True)

    assert "websocket" not in plain
    parser = yaml.safe_load(listed)["transforms"]["logyard_file_traefik_2daccess_parse"]["source"]
    assert 'includes(["openclaw@file /", "ha@file /api/websocket"], router + " " + path)' in parser
    assert "(status == 0 && !websocket)" in parser


def test_without_file_sources_the_fragment_has_no_file_pipeline() -> None:
    fragment = yaml.safe_load(vector_module.render_fragment(vector_config()))

    assert list(fragment["sources"]) == ["journald_logs"]
    assert list(fragment["transforms"]) == ["normalize_logs"]
    assert list(fragment["sinks"]) == ["logyard_loki"]


ACL_CHECK = "<logyard-vector-acl>','exec'))\" check"


def acl_host(cfg: LogyardVectorConfig, state: str) -> dict[str, Any]:
    responses = vector_host(cfg)
    request = vector_module.acl_request(cfg)
    assert request is not None
    responses[vector_module.acl_command(request, "check")] = [state]
    return responses


def test_acl_grants_run_before_the_restart_and_only_where_asked() -> None:
    cfg = vector_config(files=(RSPAMD, ECHOPORT, {"service": "pg", "paths": ("/var/log/postgresql/x.log",)}))
    responses = acl_host(cfg, "needed")
    responses.update(file_as(FRAGMENT, "sources: {}\n", group="vector", mode="-rw-r-----"))

    run = run_vector(cfg, responses)

    request = vector_module.acl_request(cfg)
    assert request == {
        "user": "vector",
        "dirs": [
            {"path": "/home/echoport/logs", "files": True, "patterns": ["scheduler.log", "cleanup*.log"]},
            {"path": "/var/log/rspamd", "files": False, "patterns": []},
        ],
    }
    apply = vector_module.acl_command(request, "apply")
    assert apply in run.executed_commands
    assert run.executed_commands.index(apply) < run.executed_commands.index("systemctl restart vector.service")


def test_acl_grants_are_skipped_when_the_check_says_current() -> None:
    cfg = vector_config(files=(RSPAMD,))

    run = run_vector(cfg, acl_host(cfg, "current"))

    assert run.mutating_changed_ops == []
    assert not any(c.endswith(" apply " + c.rsplit(" ", 1)[-1]) and "acl" in c for c in run.executed_commands)


def test_no_acl_step_without_acl_sources() -> None:
    cfg = vector_config(files=({"service": "pg", "paths": ("/var/log/postgresql/x.log",)},))

    run = run_vector(cfg, vector_host(cfg))

    assert vector_module.acl_request(cfg) is None
    assert not any("logyard-vector-acl" in command for command in run.executed_commands)


def test_source_ids_are_stable_and_distinct() -> None:
    assert vector_module.source_id("traefik-access") == "traefik_2daccess"
    assert vector_module.source_id("a.b") != vector_module.source_id("a-b")
    assert vector_module.source_id("Ab") != vector_module.source_id("ab")
    first = vector_module.render_fragment(vector_config(files=(RSPAMD, ECHOPORT)))
    second = vector_module.render_fragment(vector_config(files=(ECHOPORT, RSPAMD)))
    assert "logyard_file_rspamd:" in first
    assert "logyard_file_rspamd:" in second


@pytest.mark.parametrize(
    "bad",
    [
        {"files": ({"service": "a", "paths": ("/x.log",)}, {"service": "a", "paths": ("/y.log",)})},
        {"files": ({"service": "a", "paths": ()},)},
        {"files": ({"service": "a", "paths": ("relative.log",)},)},
        {"files": ({"service": "a", "paths": ("/var/log/../etc/shadow",)},)},
        {"files": ({"service": "a", "paths": ("/var/log/with space.log",)},)},
        {"files": ({"service": "a", "paths": ("/var/log/x.log; rm",)},)},
        {"files": ({"service": "a b", "paths": ("/x.log",)},)},
        {"files": ({"service": "a", "paths": ("/x.log",), "drop": ("it's",)},)},
        {"files": ({"service": "a", "paths": ("/x.log",), "drop": ("(unclosed",)},)},
        {"files": ({"service": "a", "paths": ("/x.log",), "sample_rate": 10},)},
        {"files": ({"service": "a", "paths": ("/var/*/x.log",), "acl": "dir"},)},
        {"files": ({"service": "a", "paths": ("/x.log",), "kind": "apache"},)},
        {"journald": False},
        {"darwin": {}},
        {"allow_unconfined_label_templates": True},
        {"supports_template_confinement": True},
        {"journald": False, "darwin": {}, "files": ({"service": "a", "paths": ("/x.log",), "acl": "dir"},)},
        {"journald": False, "darwin": {"binary_path": "vector"}, "files": ({"service": "a", "paths": ("/x.log",)},)},
    ],
)
def test_file_source_config_rejects_bad_inputs(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        vector_config(**bad)


# -- vector on Darwin ------------------------------------------------------------------------

DARWIN_BINARY = "/opt/homebrew/bin/vector"
KICKSTART = "/bin/launchctl kickstart -k system/de.wersdoerfer.graphyard.vector"
DARWIN_FILES = ({"service": "coord-watchdog", "paths": ("/Users/example/Library/Logs/coord-watchdog.log",)},)


def darwin_config(**changes: Any) -> LogyardVectorConfig:
    return vector_config(host_id="studio", journald=False, darwin={}, files=DARWIN_FILES, **changes)


def darwin_host(cfg: LogyardVectorConfig, fragment: str | None = None, job: str = "current") -> dict[str, Any]:
    responses: dict[str, Any] = {
        "uname -s": ["Darwin"],
        f"{DARWIN_BINARY} --version": [VERSION],
        f"test -x {DARWIN_BINARY}": ["present"],
        **file_as(GLOBAL, vector_module.render_global(cfg), group="wheel", mode="-rw-r-----"),
    }
    if fragment is not None:
        responses.update(file_as(FRAGMENT, fragment, group="wheel", mode="-rw-r-----"))
    applied = hashlib.sha256(vector_module.render_fragment(cfg).encode()).hexdigest()
    responses[
        "/bin/launchctl print system/de.wersdoerfer.graphyard.vector | grep -q 'state = running'"
        " && cat /var/lib/vector/logyard-fragment.applied"
    ] = [applied] if job == "current" else ([job] if job else [])
    return responses


def test_darwin_first_run_writes_the_fragment_and_restarts_the_job() -> None:
    cfg = darwin_config()

    run = run_vector(cfg, darwin_host(cfg))
    commands = run.executed_commands

    assert run.upload(FRAGMENT).decode() == vector_module.render_fragment(cfg)
    assert GLOBAL not in run.uploaded_paths
    validate = next(i for i, c in enumerate(commands) if "validate --skip-healthchecks" in c)
    assert DARWIN_BINARY in commands[validate]
    restart = next(i for i, c in enumerate(commands) if c.startswith(KICKSTART))
    digest = hashlib.sha256(vector_module.render_fragment(cfg).encode()).hexdigest()
    assert commands[restart].endswith(f"&& printf '%s\\n' {digest} > /var/lib/vector/logyard-fragment.applied")
    assert validate < restart
    assert not any("apt" in c or "systemctl" in c or "setfacl" in c for c in commands)


def test_darwin_second_run_changes_nothing_but_the_validation() -> None:
    cfg = darwin_config()

    run = run_vector(cfg, darwin_host(cfg, vector_module.render_fragment(cfg)))

    assert run.mutating_changed_ops == []
    assert run.uploaded_paths == []
    assert not any("kickstart" in command for command in run.executed_commands)


@pytest.mark.parametrize("job", ["0" * 64, ""])
def test_darwin_restarts_until_a_restart_on_this_fragment_succeeded(job: str) -> None:
    cfg = darwin_config()

    run = run_vector(cfg, darwin_host(cfg, vector_module.render_fragment(cfg), job=job))

    assert run.uploaded_paths == []
    assert any(c.startswith(KICKSTART) and "logyard-fragment.applied" in c for c in run.executed_commands)


def test_darwin_converges_on_its_own_fragment_whatever_the_global_holds() -> None:
    cfg = darwin_config()
    responses = darwin_host(cfg, vector_module.render_fragment(cfg), job="0" * 64)
    responses.update(
        file_as(GLOBAL, "# graphyard's\n" + vector_module.render_global(cfg), group="wheel", mode="-rw-r-----")
    )

    run = run_vector(cfg, responses)

    assert run.uploaded_paths == []
    assert not any("mktemp" in command for command in run.executed_commands)
    assert any(c.startswith(KICKSTART) for c in run.executed_commands)


def test_darwin_staged_validation_keeps_the_live_global() -> None:
    command = vector_module.validate_command(darwin_config(), "x: 1\n", DARWIN_BINARY, own_global=False)

    assert "00-global.yaml" not in command
    assert "/opt/homebrew/bin/vector validate" in command


def test_darwin_needs_the_graphyard_vector_first() -> None:
    cfg = darwin_config()
    responses = darwin_host(cfg)
    responses[f"test -x {DARWIN_BINARY}"] = []

    run = run_deploy_fake(deploy_logyard_vector, cfg, responses=responses)

    assert not run.succeeded
    assert "graphyard_vector" in str(run.error)
    assert run.uploaded_paths == []
