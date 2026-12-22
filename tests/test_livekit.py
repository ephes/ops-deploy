"""livekit on compose_app against the fake connector (tests/livekit_fixtures.py).

The restart and recreate rules are what matters here: a converged host gets
no mutating operation and no container command at all; a changed config file
restarts only its reader; an image bump recreates through ``up``.
"""

from __future__ import annotations

import base64
import json
import re
from pathlib import PurePosixPath
from typing import Any

import pytest
import yaml

from ops_deploy.core import ConfigValidationError, SecretValues
from ops_deploy.services.compose_app.render import render_compose
from ops_deploy.services.livekit import LivekitConfig, deploy_livekit, render_route
from ops_deploy.testing import FakeRun, run_deploy_fake
from tests import fakehost
from tests.livekit_fixtures import (
    EGRESS_IMAGE,
    EGRESS_YAML,
    HOST,
    IMAGE_IDS,
    NODE_IP,
    RESERVED,
    ROUTE,
    SECRET_VALUES,
    SERVER_IMAGE,
    SERVER_YAML,
    STATE,
    TURN_DOMAIN,
    configs,
    converged,
    livekit_config,
    reservation,
    turn_config,
    unstamped,
    values,
)

PREFIX = "Deploy livekit | "
PENDING = f"{PREFIX}Mark livekit pending"
RELOAD = f"{PREFIX}Reload livekit.service"
STAMP = f"{PREFIX}Record the applied livekit state"
WRITE_SERVER = f"{PREFIX}Write {SERVER_YAML}"
WRITE_EGRESS = f"{PREFIX}Write {EGRESS_YAML}"
RESTART_SERVER = f"{PREFIX}Restart livekit-server for their config files"
RESTART_EGRESS = f"{PREFIX}Restart livekit-egress for their config files"
RESTART_BOTH = f"{PREFIX}Restart livekit-egress, livekit-server for their config files"
ROUTE_WRITE = "Deploy livekit route | Write Traefik route livekit"
NEW_SERVER = "example.org/livekit/livekit-server:v1.12.1@sha256:" + "c" * 64


@pytest.fixture
def cfg() -> LivekitConfig:
    return livekit_config()


@pytest.fixture
def secrets(cfg: LivekitConfig) -> SecretValues:
    return values(cfg)


def deploy(cfg: LivekitConfig, secrets: SecretValues, responses: dict[str, Any], *, succeed: bool = True) -> FakeRun:
    run = run_deploy_fake(deploy_livekit, cfg, secrets, responses=responses)
    if succeed:
        assert run.succeeded, run.error
    return run


def container_commands(run: FakeRun) -> list[str]:
    """Everything that could stop, recreate or restart a container or Traefik."""

    words = ("compose -p", "systemctl reload", "systemctl restart", "systemctl start", "systemctl stop", "docker pull")
    return [c for c in run.executed_commands if any(w in c for w in words)]


# -- the model ---------------------------------------------------------------------


def test_the_compose_app_keeps_the_roles_names_privileges_and_mounts(cfg: LivekitConfig) -> None:
    app = cfg.compose_app()
    server, egress = app.services

    assert (app.service_name, app.unit_name, app.project) == ("livekit", "livekit", "livekit")
    assert str(app.compose_path) == "/opt/livekit/docker-compose.yml"
    assert (app.user, app.users, app.groups) == ("root", (), ())
    assert (server.name, server.container_name, egress.name, egress.container_name) == (
        "livekit-server",
        "livekit-server",
        "livekit-egress",
        "livekit-egress",
    )
    assert server.network_mode == egress.network_mode == "host"
    assert server.host_network_reason
    assert egress.host_network_reason
    assert server.ports == egress.ports == ()
    assert server.command == ("--config", "/etc/livekit/livekit.yaml")
    assert (server.cap_add, egress.cap_add) == ((), ("SYS_ADMIN",))
    assert (server.shm_size, egress.shm_size) == (None, "1g")
    assert [(str(b.source), str(b.container_path), b.read_only) for b in server.binds] == [
        (SERVER_YAML, "/etc/livekit/livekit.yaml", True)
    ]
    assert [(str(b.source), str(b.container_path), b.read_only) for b in egress.binds] == [
        (EGRESS_YAML, "/etc/egress.yaml", True)
    ]
    assert [(e.key, e.value) for e in egress.environment] == [("EGRESS_CONFIG_FILE", "/etc/egress.yaml")]
    assert server.restart == egress.restart == "unless-stopped"
    assert [(str(c.path), c.mode, c.owner, c.group, c.restarts) for c in app.config_files] == [
        (SERVER_YAML, "0600", "root", "root", ("livekit-server",)),
        (EGRESS_YAML, "0640", "root", "root", ("livekit-egress",)),
    ]
    assert app.stop == "down"
    assert app.route is None  # the role's own route, written by deploy_livekit
    assert set(app.required_secret_keys) == set(cfg.required_secret_keys)
    assert [(c.url, c.retries) for c in app.checks.http] == [("http://127.0.0.1:7880/", 60)]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"server_image": "livekit/livekit-server:v1.12.0"}, "server_image"),
        ({"egress_image": "livekit/egress:latest"}, "egress_image"),
        ({"node_ip": "fd00::1"}, "node_ip must be an IPv4 address"),
        ({"node_ip": "192.0.2.300"}, "node_ip must be an IPv4 address"),
        ({"webhook_url": 'https://x.example.invalid/"hook'}, "webhook_url"),
        ({"webhook_url": "ftp://x.example.invalid/hook"}, "webhook_url"),
        ({"s3_endpoint": "http://127.0.0.1:9001/$x"}, "s3_endpoint"),
        ({"s3_bucket": "Recorder"}, "s3_bucket"),
        ({"redis_address": "127.0.0.1"}, "redis_address"),
        ({"rtc_port_range_start": 50200}, "rtc_port_range_start must not be above"),
        ({"user": "livekit"}, "user must be root"),
        ({"config_dir": "/opt/livekit"}, "must differ"),
        ({"traefik_host": "bad host"}, "traefik_host"),
        ({"secrets": None}, "requires a secrets file"),
    ],
)
def test_unsafe_or_incomplete_inputs_are_refused(change: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigValidationError, match=message):
        livekit_config(**change)


def test_json_and_string_inputs_validate_with_the_defaults(cfg: LivekitConfig) -> None:
    data = {
        "secrets": "secrets/prod/livekit.yml",
        "server_image": SERVER_IMAGE,
        "egress_image": EGRESS_IMAGE,
        "node_ip": "192.0.2.10",
        "webhook_url": "https://recorder.example.invalid/api/livekit/webhook",
        "traefik_host": "livekit.example.invalid",
    }

    assert LivekitConfig.model_validate_json(json.dumps(data)) == cfg
    assert LivekitConfig.model_validate_strings(data) == cfg
    assert LivekitConfig.model_validate(data) == cfg
    explicit = {**data, "site_path": "/opt/livekit", "config_dir": "/etc/livekit"}
    assert LivekitConfig.model_validate_json(json.dumps(explicit)) == cfg
    with pytest.raises(ConfigValidationError, match="config_dir"):
        LivekitConfig.model_validate_json(json.dumps({**data, "config_dir": "/etc/live kit"}))


@pytest.mark.parametrize("key", sorted(SECRET_VALUES))
def test_an_empty_or_missing_secret_stops_the_run_before_any_operation(cfg: LivekitConfig, key: str) -> None:
    assert cfg.secrets is not None
    missing = SecretValues(cfg.secrets, {k: v for k, v in SECRET_VALUES.items() if k != key})
    for secrets in (values(cfg, **{key: ""}), values(cfg, **{key: "   "}), missing):
        # Raised while the deploy is added, before pyinfra plans any operation.
        with pytest.raises((KeyError, ValueError), match=key) as raised:
            run_deploy_fake(deploy_livekit, cfg, secrets, responses=converged(cfg, values(cfg)))
        assert SECRET_VALUES[key] not in str(raised.value)


def test_a_placeholder_secret_is_refused_by_key(cfg: LivekitConfig) -> None:
    with pytest.raises(ValueError, match="secret api_secret must be set and not a placeholder"):
        run_deploy_fake(deploy_livekit, cfg, values(cfg, api_secret="CHANGEME"), responses=converged(cfg, values(cfg)))


# -- converged: nothing is recreated or restarted ---------------------------------------


def test_a_converged_host_gets_no_mutating_operation_and_no_container_command(
    cfg: LivekitConfig, secrets: SecretValues
) -> None:
    run = deploy(cfg, secrets, converged(cfg, secrets))

    assert run.mutating_changed_ops == []
    assert container_commands(run) == []
    read_only = [op.name for op in run.ops if op.changed]
    assert f"{PREFIX}Check the livekit services run" in read_only
    assert f"{PREFIX}Check http://127.0.0.1:7880/" in read_only


def test_the_run_after_a_first_apply_is_a_no_op(cfg: LivekitConfig, secrets: SecretValues) -> None:
    first = deploy(cfg, secrets, unstamped(cfg))
    assert RELOAD in first.mutating_changed_ops

    # The host as the first run left it: its uploads, its stamp.
    second = deploy(cfg, secrets, converged(cfg, secrets))

    assert second.mutating_changed_ops == []
    assert container_commands(second) == []


def test_secrets_never_reach_commands_or_op_arguments(cfg: LivekitConfig, secrets: SecretValues) -> None:
    run = deploy(cfg, secrets, unstamped(cfg))
    text = run.all_text()

    for key, value in SECRET_VALUES.items():
        assert value not in text, key
    stamp = [stdin for command, stdin in run.stdin if command.endswith("' stamp")]
    assert len(stamp) == 1


# -- what a change restarts ------------------------------------------------------------


def test_a_server_only_change_restarts_only_the_server(cfg: LivekitConfig, secrets: SecretValues) -> None:
    changed = livekit_config(webhook_url="https://recorder.example.invalid/api/livekit/other")

    run = deploy(changed, secrets, converged(cfg, secrets))

    assert run.mutating_changed_ops == [PENDING, WRITE_SERVER, RELOAD, RESTART_SERVER, STAMP]
    restart = "docker compose -p livekit -f /opt/livekit/docker-compose.yml restart livekit-server"
    assert restart in run.executed_commands


def test_an_egress_only_change_restarts_only_egress(cfg: LivekitConfig, secrets: SecretValues) -> None:
    changed = livekit_config(s3_bucket="recordings")

    run = deploy(changed, secrets, converged(cfg, secrets))

    assert run.mutating_changed_ops == [PENDING, WRITE_EGRESS, RELOAD, RESTART_EGRESS, STAMP]


def test_a_rotated_api_secret_restarts_both(cfg: LivekitConfig, secrets: SecretValues) -> None:
    rotated = values(cfg, api_secret="fixture-rotated-secret-0123456789")

    run = deploy(cfg, rotated, converged(cfg, secrets))

    assert run.mutating_changed_ops == [PENDING, WRITE_SERVER, WRITE_EGRESS, RELOAD, RESTART_BOTH, STAMP]


PREVIOUS = {"previous_api_key": "APIfixturePrevious0", "previous_api_secret": "fixture-previous-secret-0123456789"}


def test_the_previous_key_is_accepted_only_during_a_rotation(cfg: LivekitConfig, secrets: SecretValues) -> None:
    old = {"api_key": SECRET_VALUES["api_key"], "api_secret": SECRET_VALUES["api_secret"]}
    new = {"api_key": "APIfixtureRotated0", "api_secret": "fixture-rotated-secret-0123456789"}
    overlap_cfg = livekit_config(accept_previous_key=True)
    overlap = values(cfg, **new, previous_api_key=old["api_key"], previous_api_secret=old["api_secret"])

    # Step 1: the server takes both keys; Egress and the webhook use the new one.
    texts = {path: yaml.safe_load(text) for path, text in configs(overlap_cfg, overlap).items()}
    server, egress = texts[SERVER_YAML], texts[EGRESS_YAML]
    assert list(server["keys"].items()) == [
        (new["api_key"], new["api_secret"]),
        (old["api_key"], old["api_secret"]),
    ]
    assert server["webhook"]["api_key"] == new["api_key"]
    assert (egress["api_key"], egress["api_secret"]) == (new["api_key"], new["api_secret"])
    assert set(overlap_cfg.required_secret_keys) == {*cfg.required_secret_keys, *PREVIOUS}
    assert set(overlap_cfg.compose_app().required_secret_keys) == set(overlap_cfg.required_secret_keys)
    first = deploy(overlap_cfg, overlap, converged(cfg, secrets))
    assert first.mutating_changed_ops == [PENDING, WRITE_SERVER, WRITE_EGRESS, RELOAD, RESTART_BOTH, STAMP]
    for value in (*old.values(), *new.values()):
        assert value not in first.all_text()

    # Step 2: without the previous pair only the server changes, and the old key is gone.
    rotated = values(cfg, **new)
    second = deploy(cfg, rotated, converged(overlap_cfg, overlap))
    assert second.mutating_changed_ops == [PENDING, WRITE_SERVER, RELOAD, RESTART_SERVER, STAMP]
    assert yaml.safe_load(configs(cfg, rotated)[SERVER_YAML])["keys"] == {new["api_key"]: new["api_secret"]}


@pytest.mark.parametrize(
    ("change", "key"),
    [
        ({"previous_api_key": ""}, "previous_api_key"),
        ({"previous_api_secret": "  "}, "previous_api_secret"),
        ({"previous_api_key": SECRET_VALUES["api_key"]}, "previous_api_key must differ"),
    ],
)
def test_an_unusable_previous_key_stops_the_run(change: dict[str, str], key: str) -> None:
    cfg = livekit_config(accept_previous_key=True)
    secrets = values(cfg, **{**PREVIOUS, **change})
    with pytest.raises((KeyError, ValueError), match=key) as raised:
        run_deploy_fake(deploy_livekit, cfg, secrets, responses={})
    for value in (*SECRET_VALUES.values(), *PREVIOUS.values()):
        assert value not in str(raised.value)


def test_an_image_bump_recreates_through_up_and_restarts_nothing(cfg: LivekitConfig, secrets: SecretValues) -> None:
    bumped = livekit_config(server_image=NEW_SERVER)

    run = deploy(bumped, secrets, converged(cfg, secrets))

    assert run.mutating_changed_ops == [
        PENDING,
        f"{PREFIX}Write docker-compose.yml",
        f"{PREFIX}Pull {NEW_SERVER}",
        RELOAD,
        STAMP,
    ]
    assert not any(" restart " in c for c in run.executed_commands)


def test_a_hand_edited_config_file_is_rewritten_and_its_reader_restarted(
    cfg: LivekitConfig, secrets: SecretValues
) -> None:
    responses = converged(cfg, secrets)
    responses.update(fakehost.file(EGRESS_YAML, "# edited\n", mode="-rw-r-----"))

    run = deploy(cfg, secrets, responses)

    assert run.mutating_changed_ops == [PENDING, WRITE_EGRESS, RELOAD, RESTART_EGRESS, STAMP]


def test_a_stopped_container_is_started_by_up_without_a_restart(cfg: LivekitConfig, secrets: SecretValues) -> None:
    responses = converged(cfg, secrets)
    responses["docker inspect --format"] = [
        f"livekit-server running {IMAGE_IDS[SERVER_IMAGE]} False",
        f"livekit-egress exited {IMAGE_IDS[EGRESS_IMAGE]} False",
    ]

    run = deploy(cfg, secrets, responses)

    assert run.mutating_changed_ops == [PENDING, RELOAD, STAMP]


def test_a_pending_run_is_finished_and_restarts_both_readers(cfg: LivekitConfig, secrets: SecretValues) -> None:
    responses = converged(cfg, secrets, **{f"test -e {STATE}/pending": ["pending"]})

    run = deploy(cfg, secrets, responses)

    assert run.mutating_changed_ops == [PENDING, RELOAD, RESTART_BOTH, STAMP]


# -- the route --------------------------------------------------------------------------


def test_route_drift_rewrites_only_the_route_and_never_restarts_traefik(
    cfg: LivekitConfig, secrets: SecretValues
) -> None:
    responses = converged(cfg, secrets)
    responses.update(fakehost.file(ROUTE, "http: {}\n"))

    run = deploy(cfg, secrets, responses)

    assert run.mutating_changed_ops == [ROUTE_WRITE]
    assert container_commands(run) == []
    assert run.upload(ROUTE).decode().startswith("# Managed by Ansible (livekit_deploy).")


def test_without_a_traefik_host_no_route_is_written(secrets: SecretValues) -> None:
    cfg = livekit_config(traefik_host=None)

    run = deploy(cfg, secrets, converged(cfg, secrets))

    assert run.mutating_changed_ops == []
    assert not any(op.name.startswith("Deploy livekit route") for op in run.ops)


def test_the_stamp_records_the_pins_and_both_config_files(cfg: LivekitConfig, secrets: SecretValues) -> None:
    run = deploy(cfg, secrets, unstamped(cfg))
    stdin = next(text for command, text in run.stdin if command.endswith("' stamp"))

    stamp = json.loads(base64.b64decode(stdin))["stamp"]
    assert stamp["images"] == [SERVER_IMAGE, EGRESS_IMAGE]
    assert set(stamp["files"]) == {"/opt/livekit/docker-compose.yml", SERVER_YAML, EGRESS_YAML}
    assert set(stamp["services"]) == {"livekit-server", "livekit-egress"}
    assert render_compose(cfg.compose_app()).count("@sha256:") == 2


def test_replacement_ca_store_keeps_images_and_mounts(cfg: LivekitConfig) -> None:
    original = cfg.compose_app()
    protected = cfg.model_copy(update={"ca_store_root": PurePosixPath("/var/lib/managed-container-ca")}).compose_app()
    for before, after in zip(original.services, protected.services, strict=True):
        assert after.image == before.image
        assert after.binds[:-1] == before.binds
        assert after.binds[-1].read_only
        assert str(after.binds[-1].source).endswith(after.name)
        assert {entry.key: entry.value for entry in after.environment}["SSL_CERT_DIR"] == "/run/managed-ca/empty"


def test_chrome_policy_only_binds_egress(cfg: LivekitConfig) -> None:
    path = PurePosixPath("/var/lib/managed-container-ca/chrome/99-emudhra.json")
    protected = cfg.model_copy(update={"egress_chrome_policy_path": path}).compose_app()
    baseline = cfg.compose_app()
    assert protected.services[0] == baseline.services[0]
    assert protected.services[1].image == baseline.services[1].image
    assert protected.services[1].binds[:-1] == baseline.services[1].binds
    policy = protected.services[1].binds[-1]
    assert policy.source == path
    assert policy.target == PurePosixPath("/etc/opt/chrome/policies/managed/99-emudhra.json")
    assert policy.read_only

    assert protected.paths_required[0].path == path
    assert protected.directories == baseline.directories
    combined = cfg.model_copy(update={"ca_store_root": path.parent, "egress_chrome_policy_path": path}).compose_app()
    assert combined.paths_required[0].path == path
    assert len({entry.path for entry in combined.directories}) == len(combined.directories)


def test_native_ca_stores_are_required_before_service_changes(cfg: LivekitConfig) -> None:
    protected = cfg.model_copy(update={"ca_store_root": PurePosixPath("/var/lib/managed-container-ca")}).compose_app()
    required = {str(item.path) for item in protected.paths_required}
    assert required == {
        f"/var/lib/managed-container-ca/{container}/{name}"
        for container in ("livekit-server", "livekit-egress")
        for name in ("bundle.pem", "empty", "manifest.json")
    }


def test_missing_native_store_stops_before_compose_changes(cfg: LivekitConfig, secrets: SecretValues) -> None:
    import re

    protected = cfg.model_copy(update={"ca_store_root": PurePosixPath("/var/lib/managed-container-ca")})
    responses: dict[Any, Any] = dict(fakehost.UBUNTU)
    responses[re.compile(r"test -s /var/lib/managed-container-ca/.*")] = {"success": False}
    run = run_deploy_fake(deploy_livekit, protected, secrets, responses=responses)
    assert not run.succeeded
    assert not run.mutating_changed_ops
    assert not container_commands(run)


# --- the internal-only HTTP route -------------------------------------------


def test_the_route_is_public_by_default_and_internal_with_ranges(cfg: LivekitConfig) -> None:
    import yaml

    doc = yaml.safe_load(render_route(cfg))
    assert "tcp" not in doc
    assert doc["http"]["routers"]["livekit"]["rule"] == f"Host(`{cfg.traefik_host}`)"

    home = ("192.168.178.0/24", "100.64.0.0/10")
    internal = yaml.safe_load(render_route(livekit_config(traefik_internal_ip_ranges=home)))
    assert internal["http"]["routers"]["livekit"]["rule"] == (
        "Host(`livekit.example.invalid`) && (ClientIP(`192.168.178.0/24`) || ClientIP(`100.64.0.0/10`))"
    )
    # Nothing but the router rule changes; LiveKit's own config is untouched.
    assert "turn" not in livekit_config(traefik_internal_ip_ranges=home).server_config()


def test_internal_ranges_are_validated() -> None:
    for bad in ({"traefik_internal_ip_ranges": ()}, {"traefik_internal_ip_ranges": ("nonsense",)}):
        with pytest.raises(ConfigValidationError):
            livekit_config(**bad)


# --- TURN over TLS on 443 ----------------------------------------------------


def test_turn_is_off_by_default_and_the_files_stay_as_before(cfg: LivekitConfig) -> None:
    import yaml

    assert "turn" not in cfg.server_config()
    assert "tcp" not in yaml.safe_load(render_route(cfg))


def test_turn_domain_adds_tls_only_turn_that_relays_to_the_sfu_alone() -> None:
    import ipaddress

    turn = turn_config().server_config()["turn"]
    deny = turn.pop("deny_peer_cidrs")
    assert turn == {
        "enabled": True,
        "domain": TURN_DOMAIN,
        "tls_port": 5349,
        "external_tls": True,
        "proxy_protocol": True,
        "allow_restricted_peer_cidrs": [f"{NODE_IP}/32"],
    }
    # No udp_port: LiveKit then opens no UDP TURN listener.
    assert "udp_port" not in turn
    assert "::/0" in deny
    v4 = [ipaddress.ip_network(n) for n in deny if n != "::/0"]
    # The denied networks are exactly every IPv4 address except node_ip.
    assert sum(n.num_addresses for n in v4) == 2**32 - 1
    assert not any(ipaddress.ip_address(NODE_IP) in n for n in v4)
    for other in ("192.0.2.9", "192.0.2.11", "192.168.178.1", "100.100.100.100", "127.0.0.1", "8.8.8.8"):
        assert any(ipaddress.ip_address(other) in n for n in v4), other


def test_turn_domain_adds_one_tcp_router_for_that_name_only() -> None:
    import yaml

    plain = yaml.safe_load(render_route(livekit_config()))
    doc = yaml.safe_load(render_route(turn_config(turn_tls_port=5350)))
    assert doc["http"] == plain["http"]
    assert doc["tcp"] == {
        "routers": {
            "livekit-turn": {
                "rule": "HostSNI(`turn.example.invalid`)",
                "entryPoints": ["web-secure"],
                "service": "livekit-turn",
                "tls": {},
            }
        },
        "services": {
            "livekit-turn": {
                "loadBalancer": {"serversTransport": "livekit-turn", "servers": [{"address": "127.0.0.1:5350"}]}
            }
        },
        # LiveKit's proxy_protocol needs the header on every connection.
        "serversTransports": {"livekit-turn": {"proxyProtocol": {"version": 2}}},
    }


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"turn_domain": "turn.example.invalid", "traefik_host": None}, "turn_domain needs traefik_host"),
        ({"turn_domain": HOST}, "turn_domain must differ"),
        ({"turn_domain": HOST.upper()}, "turn_domain must differ"),
        ({"turn_domain": "turn"}, "dotted DNS name"),
        ({"turn_domain": "192.0.2.1"}, "dotted DNS name"),
        ({"turn_domain": "192.0.2.01"}, "dotted DNS name"),
        ({"turn_domain": "192.0.513"}, "dotted DNS name"),
        ({"turn_domain": "turn.example.invalid", "turn_tls_port": 7880}, "turn_tls_port collides"),
        ({"turn_domain": "turn.example.invalid", "turn_tls_port": 7881}, "turn_tls_port collides"),
        ({"turn_domain": "bad host"}, "turn_domain"),
    ],
)
def test_unsafe_turn_inputs_are_refused(change: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigValidationError, match=message):
        turn_config(**change)


@pytest.mark.parametrize(
    "image",
    [
        SERVER_IMAGE,  # v1.12.0
        "example.org/livekit/livekit-server:v1.13.9@sha256:" + "e" * 64,
        "example.org/livekit/livekit-server:v1.9.99@sha256:" + "e" * 64,
        "example.org/livekit/livekit-server:latest@sha256:" + "e" * 64,
        "example.org/livekit/livekit-server@sha256:" + "e" * 64,
        "example.org:5000/livekit/livekit-server@sha256:" + "e" * 64,
    ],
)
def test_turn_refuses_a_server_older_than_v1_13_10_or_without_a_version_tag(image: str) -> None:
    with pytest.raises(ConfigValidationError, match=r"v1\.13\.10 or newer"):
        turn_config(server_image=image)


def test_turn_accepts_v1_13_10_and_newer_and_old_servers_without_turn() -> None:
    for tag in ("v1.13.10", "v1.13.11", "1.14.0", "v2.0.0"):
        turn_config(server_image=f"example.org:5000/livekit/livekit-server:{tag}@sha256:" + "e" * 64)
    # The documented rollback runs v1.12.0 with TURN off.
    assert livekit_config(server_image=SERVER_IMAGE).turn_domain is None


# --- the media port reservation (with TURN) -----------------------------------------

RESERVE = "Reserve livekit media ports | "
INSTALL_RESERVED = f"{RESERVE}Install /etc/sysctl.d/60-livekit-reserved-ports.conf"
SET_RESERVED = f"{RESERVE}Set net.ipv4.ip_local_reserved_ports to 50000-50100"


def test_without_turn_no_port_reservation_is_planned(cfg: LivekitConfig, secrets: SecretValues) -> None:
    run = deploy(cfg, secrets, converged(cfg, secrets))

    assert not any("reserved_ports" in c or "ss -H" in c for c in run.executed_commands)
    assert not [op.name for op in run.ops if op.name.startswith(RESERVE)]


def test_turn_writes_and_applies_the_reservation_before_the_server_changes() -> None:
    cfg = turn_config()
    secrets = values(cfg)
    # The file in place, the value not (set back by hand): only the value is applied.
    run = deploy(cfg, secrets, converged(cfg, secrets, **reservation(cfg, running="")))

    assert run.mutating_changed_ops == [SET_RESERVED]
    assert "sysctl -w net.ipv4.ip_local_reserved_ports=50000-50100" in run.executed_commands

    # A host without the file and without the value: both, before compose_app's operations.
    fresh = {k: v for k, v in unstamped(cfg, **reservation(cfg, running="")).items() if RESERVED not in k}
    first = deploy(cfg, secrets, fresh)
    names = first.mutating_changed_ops
    assert names[:2] == [INSTALL_RESERVED, SET_RESERVED]
    assert RELOAD in names


def test_the_reservation_file_sets_the_media_range() -> None:
    from ops_deploy.services.livekit.deploy import render_reserved_ports, reserved_ports

    cfg = turn_config()
    assert render_reserved_ports(cfg).splitlines()[1] == "net.ipv4.ip_local_reserved_ports = 50000-50100"
    assert reserved_ports(turn_config(rtc_port_range_start=50010, rtc_port_range_end=50010)) == "50010"


def test_a_reserved_host_with_turn_is_a_no_op() -> None:
    cfg = turn_config()
    secrets = values(cfg)
    run = deploy(cfg, secrets, converged(cfg, secrets))

    assert run.mutating_changed_ops == []
    assert container_commands(run) == []


def test_livekits_own_sockets_in_the_range_are_allowed() -> None:
    cfg = turn_config()
    secrets = values(cfg)
    own = 'UNCONN 0 0 192.0.2.10:50007 0.0.0.0:* users:(("livekit-server",pid=812,fd=31))'
    run = deploy(cfg, secrets, converged(cfg, secrets, **reservation(cfg, sockets=(own,))))

    assert run.mutating_changed_ops == []


@pytest.mark.parametrize(
    ("facts", "message"),
    [
        (
            {"sockets": ('UNCONN 0 0 0.0.0.0:50042 0.0.0.0:* users:(("matter-server",pid=90,fd=12))',)},
            "other programs hold ports in 50000-50100.*matter-server",
        ),
        ({"sockets": ("UNCONN 0 0 0.0.0.0:50042 0.0.0.0:*",)}, "other programs hold ports"),
        ({"running": "8080"}, "ip_local_reserved_ports is 8080, not 50000-50100"),
        ({"running": "49000-50100"}, "merge the ranges by hand"),
    ],
)
def test_the_reservation_refuses_before_any_operation(facts: dict[str, Any], message: str) -> None:
    cfg = turn_config()
    secrets = values(cfg)
    run = deploy(cfg, secrets, converged(cfg, secrets, **reservation(cfg, **facts)), succeed=False)

    assert not run.succeeded
    assert run.error is not None
    assert re.search(message, str(run.error))
    assert run.mutating_changed_ops == []


@pytest.mark.parametrize(
    "drift",
    [
        {"cat /proc/sys/net/ipv4/ip_local_reserved_ports": []},
        {"test -x /usr/bin/ss": []},
        {"/usr/bin/ss -Hnlup": []},
    ],
)
def test_unreadable_reservation_facts_are_refused(drift: dict[str, Any]) -> None:
    cfg = turn_config()
    secrets = values(cfg)
    run = deploy(cfg, secrets, converged(cfg, secrets, **drift), succeed=False)

    assert not run.succeeded
    assert run.mutating_changed_ops == []
