"""Admission failure, secret transport, configuration drift and no-op convergence."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from ops_deploy.core.secrets import SecretRef, SecretValues
from ops_deploy.helpers.probes import FAILED
from ops_deploy.helpers.traefik import route_guard_command
from ops_deploy.services.mastodon import MastodonConfig, deploy_mastodon
from ops_deploy.services.mastodon.render import SECRET_KEYS, render, render_env
from ops_deploy.testing import run_deploy_fake
from tests import fakehost
from tests.goldens import assert_golden

TEMPLATES = Path(__file__).parents[1] / "src/ops_deploy/services/mastodon/templates"
GOLDEN = Path(__file__).parent / "golden" / "mastodon"
SOURCE_FILES = ("Gemfile.lock", "yarn.lock", "package.json", ".ruby-version", ".nvmrc")


def config(**changes: Any) -> MastodonConfig:
    return MastodonConfig(
        **{
            "site_path": "/srv/mastodon/live",
            "home_path": "/srv/mastodon",
            "local_domain": "social.example.org",
            "web_domain": "social.example.org",
            "source_commit": "a" * 40,
            "ruby_version": "4.0.5",
            "node_version": "24.17.0",
            "source_files": dict.fromkeys(SOURCE_FILES, "a" * 64),
            "smtp_server": "smtp.example.org",
            "smtp_login": "sender@example.org",
            "smtp_from_address": "Sender <sender@example.org>",
            "smtp_domain": "example.org",
            **changes,
        }
    )


def secrets() -> SecretValues:
    return SecretValues(SecretRef("secrets/test/mastodon.yml"), dict.fromkeys(SECRET_KEYS, "fixture-secret-sentinel"))


def converged(cfg: MastodonConfig) -> dict[str, Any]:
    result = {
        **fakehost.UBUNTU,
        "def require(ok):": [cfg.node_version],
        "ActiveEnterTimestamp": ["current"],
        "NeedDaemonReload": ["no"],
    }
    for name in ("web", "sidekiq", "streaming", "nginx"):
        unit = f"mastodon-{name}.service"
        result.update(fakehost.file(f"/etc/systemd/system/{unit}", render(cfg, f"{name}.service.j2")))
        result.update(fakehost.service(unit))
    for directory in ("/etc/systemd/system", "/etc/mastodon", "/etc/traefik/dynamic"):
        result.update(fakehost.directory(directory))
    result.update(fakehost.file("/etc/mastodon/nginx.conf", render(cfg, "nginx.conf.j2")))
    result.update(fakehost.file("/etc/traefik/dynamic/mastodon.yml", render(cfg, "traefik.yml.j2")))
    return result


def test_converged_has_zero_mutations_and_no_secret_in_commands() -> None:
    cfg = config()
    run = run_deploy_fake(deploy_mastodon, cfg=cfg, secrets=secrets(), responses=converged(cfg))
    assert run.succeeded, run.error
    assert run.mutating_changed_ops == []
    assert route_guard_command() not in run.executed_commands
    assert "fixture-secret-sentinel" not in repr(run.events)
    assert "fixture-secret-sentinel" not in repr(run.ops)
    assert not any("db:migrate" in command or "assets:precompile" in command for command in run.executed_commands)


def test_transaction_lock_refuses_changed_route_before_upload() -> None:
    cfg = config()
    facts = {
        **converged(cfg),
        **fakehost.file("/etc/traefik/dynamic/mastodon.yml", "old route\n"),
        "traefik-route-guard": {"success": False},
    }
    run = run_deploy_fake(deploy_mastodon, cfg=cfg, secrets=secrets(), responses=facts)
    assert not run.succeeded
    assert route_guard_command() in run.executed_commands
    assert run.uploaded_paths == []


@pytest.mark.parametrize("federation_cache", [False, True])
def test_admission_failure_plans_no_operation(federation_cache: bool) -> None:
    cfg = config(nginx_federation_cache_enabled=federation_cache)
    facts = {**converged(cfg), "def require(ok):": [FAILED]}
    with patch("ops_deploy.services.mastodon.deploy.files.put") as put:
        run = run_deploy_fake(deploy_mastodon, cfg=cfg, secrets=secrets(), responses=facts)
        assert not run.succeeded
        assert not run.ops
        assert not run.executed_commands
        put.assert_not_called()


def test_unit_drift_restarts_only_its_service() -> None:
    cfg = config()
    facts = {**converged(cfg), **fakehost.file("/etc/systemd/system/mastodon-web.service", "old unit\n")}
    run = run_deploy_fake(deploy_mastodon, cfg=cfg, secrets=secrets(), responses=facts)
    assert run.succeeded, run.error
    assert "systemctl restart mastodon-web.service" in run.executed_commands
    assert not any(
        f"systemctl restart mastodon-{name}.service" in run.executed_commands
        for name in ("sidekiq", "streaming", "nginx")
    )
    assert all("/public/system" not in event.value for event in run.events if event.kind == "put")


def test_restart_debt_is_repaid_without_file_drift() -> None:
    cfg = config()
    facts = {**converged(cfg), "ActiveEnterTimestamp": ["owed"]}
    run = run_deploy_fake(deploy_mastodon, cfg=cfg, secrets=secrets(), responses=facts)
    assert run.succeeded, run.error
    assert "systemctl restart mastodon-web.service" in run.executed_commands


@pytest.mark.parametrize(
    "changes",
    [
        {"web_domain": "bad/domain"},
        {"db_pool": 4},
        {"web_concurrency": True},
        {"site_path": "/srv/mastodon/../live"},
        {"source_files": {}},
        {"ruby_version": "4.0;bad"},
        {"web_port": 10044},
    ],
)
def test_unsupported_configs_fail_locally(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        config(**changes)


def test_environment_keeps_default_account_and_storage_contract() -> None:
    text = render_env(config(), secrets()).reveal().decode()
    assert "REDIS_URL=redis://127.0.0.1:6379/0\n" in text
    assert "S3_ENABLED=false\n" in text
    assert "LOCAL_DOMAIN=social.example.org\n" in text
    assert 'SMTP_FROM_ADDRESS="Sender <sender@example.org>"\n' in text
    assert "{{" not in text


@pytest.mark.parametrize(
    "template",
    [
        "web.service.j2",
        "sidekiq.service.j2",
        "streaming.service.j2",
        "nginx.service.j2",
        "nginx.conf.j2",
        "traefik.yml.j2",
        "mastodon.env.j2",
    ],
)
def test_render_matches_golden(template: str) -> None:
    # The files on the existing install (recorded from ops-library 3110a0f1 / 2.68.0, as deployed).
    actual = (
        render_env(config(), secrets()).reveal().decode()
        if template == "mastodon.env.j2"
        else render(config(), template)
    )
    assert_golden(GOLDEN / template.removesuffix(".j2"), actual)


def test_supplied_secret_is_never_interpreted_as_template() -> None:
    values = dict(secrets())
    values["secret_key_base"] = "{{literal_fixture_value}}"
    text = render_env(config(), SecretValues(SecretRef("secrets/test/mastodon.yml"), values)).reveal().decode()
    assert "SECRET_KEY_BASE={{literal_fixture_value}}\n" in text


def test_existing_delegated_domain_and_process_sizing_are_preserved() -> None:
    cfg = config(
        local_domain="example.org",
        web_concurrency=1,
        max_threads=10,
        sidekiq_concurrency=5,
        db_pool=10,
        nginx_federation_cache_enabled=True,
        nginx_access_log_timing=True,
        traefik_local_domain_wellknown=True,
        traefik_local_domain_cert_resolver="letsencrypt",
    )
    text = render_env(cfg, secrets()).reveal().decode()
    for line in [
        "LOCAL_DOMAIN=example.org",
        "WEB_DOMAIN=social.example.org",
        "WEB_CONCURRENCY=1",
        "MAX_THREADS=10",
        "DB_POOL=10",
    ]:
        assert line + "\n" in text
    assert "-c 5" in render(cfg, "sidekiq.service.j2")
    nginx = render(cfg, "nginx.conf.j2")
    assert "$mastodon_federation_accept" in nginx
    assert "log_format mastodon_timing" in nginx
    route = render(cfg, "traefik.yml.j2")
    assert "mastodon-local-wellknown:" in route
    assert "Host(`example.org`)" in route
    assert "certResolver: letsencrypt" in route


def test_delegated_existing_install_is_converged_without_mutations() -> None:
    cfg = config(
        local_domain="example.org",
        web_concurrency=1,
        max_threads=10,
        sidekiq_concurrency=5,
        db_pool=10,
        nginx_federation_cache_enabled=True,
        nginx_access_log_timing=True,
        traefik_local_domain_wellknown=True,
        traefik_local_domain_cert_resolver="letsencrypt",
    )
    run = run_deploy_fake(deploy_mastodon, cfg=cfg, secrets=secrets(), responses=converged(cfg))
    assert run.succeeded, run.error
    assert run.mutating_changed_ops == []
    assert all("fixture-secret-sentinel" not in command for command in run.executed_commands)


def test_added_fields_keep_role_defaults() -> None:
    cfg = config()
    defaults = json.loads((TEMPLATES / "defaults.json").read_text())
    for field in [
        "web_concurrency",
        "max_threads",
        "sidekiq_concurrency",
        "db_pool",
        "nginx_federation_cache_enabled",
        "nginx_access_log_timing",
        "traefik_local_domain_wellknown",
        "traefik_local_domain_cert_resolver",
    ]:
        assert getattr(cfg, field) == defaults["mastodon_" + field]
    assert list(cfg.nginx_robots_disallowed_agents) == defaults["mastodon_nginx_robots_disallowed_agents"]


def test_extra_crawlers_are_added_to_mastodons_own_robots_txt() -> None:
    assert "robots" not in render(config(), "nginx.conf.j2")

    nginx = render(config(nginx_robots_disallowed_agents=("BotOne", "Bot-2.0")), "nginx.conf.j2")
    robots = nginx[nginx.index("location = /robots.txt {") :]
    robots = robots[: robots.index("}")]
    group = r"User-agent: BotOne\nUser-agent: Bot-2.0\nDisallow: /\n\n"
    assert f'sub_filter "User-agent: *" "{group}User-agent: *";' in robots
    assert "sub_filter_types text/plain;" in robots
    # Uncompressed, and never a 304 for the text without the group.
    for header in ("Accept-Encoding", "If-None-Match", "If-Modified-Since"):
        assert f'proxy_set_header {header} "";' in robots
    for agent in ("", "a b", 'a"', "$host", "a;", "*"):
        with pytest.raises(ValidationError):
            config(nginx_robots_disallowed_agents=(agent,))


def test_the_timing_log_names_the_client_behind_traefik() -> None:
    # $remote_addr is always Traefik on loopback.
    nginx = render(config(nginx_access_log_timing=True), "nginx.conf.j2")
    [log_format] = [line for line in nginx.splitlines() if "log_format" in line]
    assert log_format.endswith(""" cache=$upstream_cache_status client="$http_x_forwarded_for"';""")


def test_missing_local_media_is_answered_by_nginx_not_rails() -> None:
    # 2026-12-16: a client fetched one missing custom emoji ~40 times a second;
    # each miss went to Puma. Local media is served from disk or answered 404.
    nginx = render(config(), "nginx.conf.j2")
    system = nginx[nginx.index("location /system/ {") :]
    system = system[: system.index("}")]
    assert "try_files $uri =404;" in system
    assert "@proxy" not in system
