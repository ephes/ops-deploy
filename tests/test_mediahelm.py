"""The intake of Mediahelm against the fake connector (synthetic data only)."""

from __future__ import annotations

import base64
import hashlib
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from ops_deploy.core import ConfigValidationError, SecretRef, SecretValues
from ops_deploy.core.secrets import MissingSecretKeysError
from ops_deploy.services.mediahelm import MediahelmConfig, deploy_mediahelm
from ops_deploy.services.mediahelm.deploy import render_env, render_route, render_unit, route_check
from ops_deploy.testing import FakeRun, RecordingRsyncRunner, run_deploy_fake
from tests import fakehost
from tests.mediahelm_fixtures import key, make_source

HOME = "/home/mediahelm"
COMMIT = "a" * 40
RECORD = f"{HOME}/site/.ops-deploy-source"
MARKER = "/var/lib/ops-deploy/mediahelm/.ops-deploy-pending"
UNIT = "/etc/systemd/system/mediahelm.service"
ROUTE = "/etc/traefik/dynamic/mediahelm.yml"
P = "Deploy mediahelm service | "
RESTART = "systemctl restart mediahelm.service"
ITEMIZED_CHANGE = [">f.st...... src/mediahelm/cli.py"]


def make_cfg(tmp_path: Path, **overrides: Any) -> MediahelmConfig:
    settings: dict[str, Any] = {
        "source_path": make_source(tmp_path),
        "source_commit": COMMIT,
        "python_version": "3.14.11",
        "secrets": SecretRef("secrets/prod/mediahelm.yml"),
        "sites": ("blog", "shop_staging"),
        "workers": ("studio", "laptop"),
        "listen_host": "100.64.0.7",
        "traefik_host": "mediahelm.example.invalid",
        "allowed_networks": ("100.64.0.0/10",),
        "refused_address": "192.168.0.7",
    }
    return MediahelmConfig(**{**settings, **overrides})


@pytest.fixture
def cfg(tmp_path: Path) -> MediahelmConfig:
    return make_cfg(tmp_path)


def values(cfg: MediahelmConfig, **changes: str) -> SecretValues:
    assert cfg.secrets is not None
    return SecretValues(cfg.secrets, {**{name: key(name) for name in cfg.key_names}, **changes})


def converged(cfg: MediahelmConfig, **drift: str) -> dict[Any, Any]:
    content = {
        f"{HOME}/mediahelm.env": render_env(cfg, values(cfg)).reveal().decode(),
        RECORD: f"{COMMIT}\n",
        UNIT: render_unit(cfg),
        ROUTE: render_route(cfg),
        **drift,
    }
    responses: dict[Any, Any] = {
        "uv python find": ["present"],
        "bin/python --version": ["Python 3.14.11"],
        **fakehost.LINUX,
        **fakehost.system_account("mediahelm", HOME, shell="/usr/sbin/nologin"),
    }
    for path in ("", "/site", "/data"):
        responses.update(fakehost.directory(f"{HOME}{path}", user="mediahelm", mode="drwx------"))
    for path in ("/etc/systemd/system", "/etc/traefik/dynamic"):
        responses.update(fakehost.directory(path))
    for path, text in content.items():
        owner = "mediahelm" if path.startswith(HOME) else "root"
        mode = "-rw-------" if path.endswith(".env") else "-rw-r--r--"
        responses.update(fakehost.file(path, text, user=owner, mode=mode))
    responses.update(fakehost.venv(f"{HOME}/venv"))
    responses.update(fakehost.service("mediahelm.service"))
    return responses


def deploy(cfg: MediahelmConfig, responses: dict[Any, Any], changed: bool = False) -> FakeRun:
    rsync = RecordingRsyncRunner(responses={"--dry-run": ITEMIZED_CHANGE}) if changed else RecordingRsyncRunner()
    run = run_deploy_fake(deploy_mediahelm, cfg, values(cfg), rsync=rsync, responses=responses)
    assert run.succeeded, run.error
    return run


def test_first_run_installs_only_the_server_half(cfg: MediahelmConfig) -> None:
    run = deploy(cfg, fakehost.LINUX, changed=True)

    commands = run.executed_commands
    sync = next(c for c in commands if "uv sync" in c and "--check" not in c)
    assert "--frozen --no-dev --no-default-groups --extra server" in sync
    assert "runuser -u mediahelm" in sync
    assert commands.index(sync) < commands.index("systemctl start mediahelm.service")
    assert run.upload(RECORD).decode() == f"{COMMIT}\n"
    # The environment goes over stdin, and no key does, only hashes.
    ((_, payload),) = run.stdin
    env = base64.b64decode("".join(payload.split())).decode()
    everything = env + "\n".join(commands) + "".join(run.upload(path).decode() for path in (UNIT, ROUTE))
    for name in cfg.key_names:
        assert key(name) not in everything
    digest = hashlib.sha256(key("site_key_shop_staging").encode()).hexdigest()
    assert f"shop_staging={digest}" in env


def test_second_run_changes_nothing(cfg: MediahelmConfig) -> None:
    run = deploy(cfg, converged(cfg))

    assert run.mutating_changed_ops == []
    assert run.uploads == []
    assert run.stdin == []


def test_new_source_restarts_the_service(cfg: MediahelmConfig) -> None:
    assert RESTART in deploy(cfg, converged(cfg), changed=True).executed_commands


def test_a_run_that_broke_off_is_finished_although_all_files_match(cfg: MediahelmConfig) -> None:
    """For example after a new key was written, but before the restart that makes the old one worthless."""

    run = deploy(cfg, {**converged(cfg), f"test -e {MARKER} && echo pending": ["pending"]})

    commands = run.executed_commands
    assert any("uv sync" in command and "--check" not in command for command in commands)
    assert commands.index("systemctl daemon-reload") < commands.index(RESTART) < commands.index(f"rm -f {MARKER}")


def test_the_marker_is_there_before_the_first_change(cfg: MediahelmConfig) -> None:
    run = deploy(cfg, converged(cfg, **{f"{HOME}/mediahelm.env": "MEDIAHELM_SITE_KEYS=old\n"}))

    names = run.mutating_changed_ops
    assert names[0] == f"{P}Mark the rollout pending"
    assert names.index(f"{P}Write environment file") < names.index(f"{P}Restart mediahelm.service")
    assert names[-1] == f"{P}Clear the pending rollout"


def test_environment_is_what_mediahelm_reads(cfg: MediahelmConfig) -> None:
    lines = render_env(cfg, values(cfg)).reveal().decode().splitlines()
    env = dict(line.split("=", 1) for line in lines if not line.startswith("#"))

    assert env["MEDIAHELM_LISTEN"] == "100.64.0.7:10077"
    assert env["MEDIAHELM_DATA_DIR"] == f"{HOME}/data"
    assert [entry.split("=")[0] for entry in env["MEDIAHELM_WORKER_KEYS"].strip('"').split()] == ["studio", "laptop"]
    assert int(env["MEDIAHELM_SITE_MAX_BYTES"]) == 20 * 1024**3
    assert int(env["MEDIAHELM_MIN_FREE_BYTES"]) == 5 * 1024**3


def test_unit_lets_only_the_vpn_in(cfg: MediahelmConfig) -> None:
    lines = render_unit(cfg).splitlines()

    assert "IPAddressDeny=any" in lines
    assert "IPAddressAllow=localhost 100.64.0.0/10 fd7a:115c:a1e0::/48" in lines
    assert f"ReadWritePaths={HOME}/data" in lines
    assert "ProtectSystem=strict" in lines


def test_route_has_no_way_to_the_api_of_the_workers(cfg: MediahelmConfig) -> None:
    http = yaml.safe_load(render_route(cfg))["http"]

    ((_, router),) = http["routers"].items()
    assert router["rule"] == "Host(`mediahelm.example.invalid`) && PathPrefix(`/v1/`)"
    assert router["middlewares"][0] == "mediahelm-allowlist"
    assert http["middlewares"]["mediahelm-allowlist"]["ipAllowList"]["sourceRange"] == ["100.64.0.0/10"]
    ((_, service),) = http["services"].items()
    assert service["loadBalancer"]["servers"] == [{"url": "http://100.64.0.7:10077"}]


HEALTHY = '{"status": "ok", "image": {}}|200'
TRAEFIK_404 = "404 page not found\n|404"
MEDIAHELM_401 = '{"error": {"code": "unauthorized"}}|401'
MEDIAHELM_404 = '{"error": {"code": "not_found"}}|404'


@pytest.mark.parametrize(
    ("health", "worker", "refused", "passes"),
    [
        (HEALTHY, TRAEFIK_404, "Forbidden|403", True),
        (HEALTHY, MEDIAHELM_401, "Forbidden|403", False),
        (HEALTHY, MEDIAHELM_404, "Forbidden|403", False),
        (HEALTHY, TRAEFIK_404, HEALTHY, False),
        ("Bad Gateway|502", TRAEFIK_404, "Forbidden|403", False),
    ],
)
def test_route_check(
    cfg: MediahelmConfig, tmp_path: Path, health: str, worker: str, refused: str, passes: bool
) -> None:
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "curl").write_text(
        f"#!/bin/sh\ncase \"$*\" in\n*/worker/*) printf '%s' '{worker}' ;;\n"
        f"*443:192.168.0.7*) printf '%s' '{refused}' ;;\n*) printf '%s' '{health}' ;;\nesac\n"
    )
    (stubs / "sleep").write_text("#!/bin/sh\n")
    for stub in stubs.iterdir():
        stub.chmod(0o755)
    env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}"}

    result = subprocess.run(["sh", "-c", route_check(cfg)], env=env, capture_output=True, text=True, timeout=60)

    assert (result.returncode == 0) is passes, result.stderr


@pytest.mark.parametrize(
    "overrides",
    [
        {"listen_host": "192.168.0.7"},  # outside of the VPN
        {"listen_host": "0.0.0.0"},
        {"allowed_networks": ()},
        {"allowed_networks": ("0.0.0.0/0",)},
        {"worker_networks": ("0.0.0.0/0",)},
        {"allowed_networks": ("100.64.0.7",)},
        {"allowed_networks": ("100.64.0.20/32",)},  # the check of the route would be refused
        {"refused_address": "100.64.0.9"},
        {"sites": ("blog", "blog")},
        {"sites": ("Blog Staging",)},
        {"workers": ()},
        {"site_max_bytes": 1024},
        {"site_path": "/srv/mediahelm"},
        {"source_commit": "main"},
    ],
)
def test_config_refuses(tmp_path: Path, overrides: dict[str, Any]) -> None:
    with pytest.raises(ConfigValidationError):
        make_cfg(tmp_path, **overrides)


def test_config_refuses_another_directory(tmp_path: Path) -> None:
    (tmp_path / "other").mkdir()
    with pytest.raises(ConfigValidationError, match="not a Mediahelm checkout"):
        make_cfg(tmp_path, source_path=tmp_path / "other")


def test_keys_are_checked_without_showing_them(cfg: MediahelmConfig) -> None:
    with pytest.raises(ValueError, match=r"mediahelm new-key.*worker_key_studio") as weak:
        run_deploy_fake(deploy_mediahelm, cfg, values(cfg, worker_key_studio="short-secret"))
    assert "short-secret" not in str(weak.value)
    with pytest.raises(ValueError, match="key of its own"):
        run_deploy_fake(deploy_mediahelm, cfg, values(cfg, worker_key_studio=key("site_key_blog")))
    with pytest.raises(MissingSecretKeysError, match="site_key_blog"):
        run_deploy_fake(deploy_mediahelm, cfg, values(cfg, site_key_blog=""))
