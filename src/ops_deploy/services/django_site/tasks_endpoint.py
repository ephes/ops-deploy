"""``tasks_endpoint``: figures about background work, read by monitoring over the tailnet.

metrics-httpd (``script`` mode, as in ``services.metrics_endpoint``) runs one
small query per request as the site's user, over PostgreSQL's local socket.
"""

from __future__ import annotations

import shlex
from io import StringIO
from pathlib import PurePosixPath
from typing import Annotated

from pydantic import Field
from pyinfra.operations import files, server

from ops_deploy.core.secrets import SecretValues
from ops_deploy.helpers import service_rollout, systemd_unit
from ops_deploy.helpers.checks import mark_read_only
from ops_deploy.services import _metrics_httpd as httpd
from ops_deploy.services.django_site.config import UNIT_PATTERN, DjangoSiteConfig, TasksEndpoint
from ops_deploy.services.django_site.render import render, resolve
from ops_deploy.services.metrics_endpoint.common import (
    CREDENTIAL_FIELD,
    EndpointConfig,
    bind_address,
    credentials,
    password,
    port_preflight,
)

PATH = "/.well-known/tasks"
REALM = "tasks"
SCRIPT_TIMEOUT = 10
SANDBOX = (
    "NoNewPrivileges=true",
    "ProtectSystem=strict",
    "ProtectHome=true",
    "PrivateTmp=true",
    "ProtectControlGroups=true",
    "ProtectKernelTunables=true",
    "ProtectKernelModules=true",
    "LockPersonality=true",
    "RestrictRealtime=true",
)


class _Endpoint(EndpointConfig, httpd.HttpdReleaseFields):
    """The shared endpoint settings (bind address, credentials, release) of one site."""

    # The site's unit with a suffix can be longer than a service name.
    service_name: Annotated[str, Field(pattern=UNIT_PATTERN)]


def tasks_endpoint_password(cfg: DjangoSiteConfig, secrets: SecretValues) -> str:
    """The endpoint's password; it and the settings are checked before any operation. "" without an endpoint."""

    if cfg.tasks_endpoint is None:
        return ""
    _settings(cfg, cfg.tasks_endpoint)
    return password(SecretValues(secrets.ref, {CREDENTIAL_FIELD: resolve(cfg.tasks_endpoint.password, secrets)}))


def script_path(cfg: DjangoSiteConfig) -> PurePosixPath:
    return PurePosixPath("/etc/ops-deploy") / f"{cfg.tasks_endpoint_unit}.sh"


def tasks_script(cfg: DjangoSiteConfig) -> str:
    """The script behind the endpoint; a timer's key is its unit without the site's prefix."""

    assert cfg.tasks_endpoint is not None
    timers = [
        (t.unit.removeprefix(f"{cfg.unit_name}-").replace("-", "_"), cfg.timer_success_path(t))
        for t in cfg.timers
        if t.frequent
    ]
    return render("tasks-endpoint.sh.j2", cfg, worker=cfg.workers[0], timers=timers, counts=cfg.tasks_endpoint.counts)


def _settings(cfg: DjangoSiteConfig, endpoint: TasksEndpoint) -> _Endpoint:
    return _Endpoint(
        service_name=cfg.tasks_endpoint_unit,
        secrets=cfg.secrets,
        user=cfg.user,
        group=cfg.group_name,
        bind="tailscale",
        port=endpoint.port,
        path=PATH,
        auth_user=endpoint.auth_user,
        htpasswd_dir=PurePosixPath("/etc") / cfg.tasks_endpoint_unit,
        packages=(),
        httpd_rust_version=endpoint.httpd_rust_version,
        httpd_rust_sha256=endpoint.httpd_rust_sha256,
    )


def httpd_endpoint(cfg: DjangoSiteConfig, settings: _Endpoint, bind: str) -> httpd.Endpoint:
    return httpd.Endpoint(
        service_name=settings.service_name,
        argv=(
            "script",
            *("--bind", bind, "--port", str(settings.port), "--path", settings.path),
            *("--script", str(script_path(cfg)), "--script-timeout", str(SCRIPT_TIMEOUT)),
            *("--htpasswd-file", str(settings.htpasswd_path), "--realm", REALM, "--server-name", "metrics-httpd/0.1"),
        ),
        user=settings.user,
        group=settings.group_name,
        sandbox=SANDBOX,
        probe_bind=bind,
        probe_port=settings.port,
        probe_path=settings.path,
        probe_realm=REALM,
        ip_address_allow=("localhost", "100.64.0.0/10"),
    )


def deploy_tasks_endpoint(cfg: DjangoSiteConfig, endpoint: TasksEndpoint, secret: str) -> None:
    settings = _settings(cfg, endpoint)
    bind = bind_address(settings)
    web = httpd_endpoint(cfg, settings, bind)
    port_preflight(settings, bind)
    files.directory(
        name=f"Ensure {settings.htpasswd_dir}",
        path=str(settings.htpasswd_dir),
        user="root",
        group=settings.group_name,
        mode="0750",
    )
    # Read per request: a new script needs no restart.
    files.directory(name="Ensure /etc/ops-deploy", path="/etc/ops-deploy", user="root", group="root", mode="0755")
    files.put(
        name=f"Write {script_path(cfg)}",
        src=StringIO(tasks_script(cfg)),
        dest=str(script_path(cfg)),
        user="root",
        group="root",
        mode="0755",
    )
    mark_read_only(
        server.shell(
            name=f"Check that {script_path(cfg)} answers",
            commands=[shlex.join(["runuser", "-u", cfg.user, "--", str(script_path(cfg))])],
        )
    )
    auth = credentials(settings, secret)
    selection = httpd.select(web, settings)
    unit = systemd_unit(
        settings.service_name,
        render("tasks-endpoint.service.j2", cfg, exec_start=httpd.exec_start(settings, web.argv), sandbox=web.sandbox),
    )
    service_rollout(settings.service_name, units=[unit, selection.dropin], restart_when=auth)
    httpd.verify(selection)
