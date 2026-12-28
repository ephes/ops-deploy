"""``timer_watch``: a collector for the host's own systemd timers and the endpoint Nyxmon reads.

A timer that stops, fails or hangs is silent: systemd says so only to somebody
who asks. ``files/timer_watch.py`` (its header has the rules) asks every ten
minutes and writes one JSON report; an authenticated metrics-httpd endpoint
serves it. Every timer whose unit file lies in ``unit_dirs`` is watched, so a
new one needs no configuration. ``timers`` lists the ones a rule names:
:func:`watch_rules` makes one rule per listed timer, because Nyxmon's message
carries the path of a failed rule, not its value, and one rule for the rest.

:func:`deploy_timer_watch_checks` upserts the checks on the Nyxmon host.
"""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Iterable
from io import StringIO
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, ClassVar

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator, model_validator
from pyinfra.api import deploy
from pyinfra.operations import apt, files, server, systemd
from pyinfra.operations.util import any_changed

from ops_deploy.core.config import BaseServiceConfig, ServiceName, UnixUser
from ops_deploy.core.secrets import SecretValues
from ops_deploy.helpers.probes import probe
from ops_deploy.helpers.systemd import service_rollout, systemd_unit
from ops_deploy.services import _metrics_httpd as httpd
from ops_deploy.services._nyxmon_json_metrics import JsonMetricsCheck, upsert_json_metrics_check
from ops_deploy.services.metrics_endpoint.common import (
    CREDENTIAL_FIELD,
    Bind,
    EndpointConfig,
    Package,
    PlainPath,
    Port,
    UrlPath,
    account,
    bind_address,
    credentials,
    password,
    port_preflight,
)

SCRIPT = (Path(__file__).parent / "files" / "timer_watch.py").read_text()
REALM = "timer-watch"
COLLECTOR = "timer-watch-collector"
SCRIPT_PATH = PurePosixPath("/usr/local/lib/timer-watch/timer_watch.py")
CONFIG_PATH = PurePosixPath("/etc/timer-watch/config.json")
SANDBOX = ("NoNewPrivileges=yes", "ProtectSystem=strict", "ProtectHome=yes", "PrivateTmp=yes")
ALLOW = ("localhost", "100.64.0.0/10")
# The collector runs every ten minutes: three missing reports are a dead collector.
REPORT_MAX_AGE_SECONDS = 2400

# A unit name without ".timer". No dot: the name is one step of a rule's path.
TimerName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_@-]{0,127}$")]
Hours = Annotated[StrictInt, Field(ge=1, le=24 * 366)]


class _Part(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class TimerPolicy(_Part):
    """What differs from the collector's rules for one timer, and whether its rule only warns."""

    # A run may take this long (for a service without a time limit of its own).
    max_runtime_hours: Hours | None = None
    # The last run may have failed for this long.
    failing_hours: Hours | None = None
    minor: StrictBool = False


class LoggedJob(_Part):
    """A job without a unit (cron): the last ``success`` line of ``log`` must be recent.

    ``success`` with a group ``time`` (an ISO 8601 time) dates itself; without
    one it must match the log's last line, and the file's time counts.
    """

    log: PlainPath
    success: Annotated[str, Field(min_length=1, max_length=500)]
    max_age_hours: Hours

    @field_validator("success")
    @classmethod
    def _pattern(cls, value: str) -> str:
        try:
            re.compile(value)
        except re.error as error:
            raise ValueError(f"success is no regular expression: {error}") from None
        return value


class TimerWatchConfig(EndpointConfig, httpd.HttpdReleaseFields):
    service_name: ServiceName = "timer-watch-endpoint"
    site_path: PlainPath = PurePosixPath("/var/lib/timer-watch")
    bind: Bind = "tailscale"
    port: Port = 9111
    path: UrlPath = "/.well-known/timers"
    packages: tuple[Package, ...] = ("python3", "apache2-utils")
    htpasswd_dir: PlainPath = PurePosixPath("/etc/timer-watch-endpoint")
    # Where the operator's own units lie; the distribution's are in /usr/lib/systemd/system.
    unit_dirs: tuple[PlainPath, ...] = Field(default=(PurePosixPath("/etc/systemd/system"),), min_length=1)
    timers: dict[TimerName, TimerPolicy] = Field(default_factory=dict)
    jobs: dict[TimerName, LoggedJob] = Field(default_factory=dict)

    @property
    def report_path(self) -> PurePosixPath:
        return self.site_path / "report.json"


class TimerWatchChecksConfig(BaseServiceConfig):
    """The Nyxmon checks of every watched host, upserted on the Nyxmon host."""

    required_secret_keys: ClassVar[tuple[str, ...]] = (CREDENTIAL_FIELD,)

    service_name: ServiceName = "timer-watch-checks"
    user: UnixUser = "nyxmon"
    site_path: PurePosixPath = PurePosixPath("/home/nyxmon/site")
    checks: tuple[JsonMetricsCheck, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _logins_and_names(self) -> TimerWatchChecksConfig:
        if any(check.auth_username is None for check in self.checks):
            raise ValueError("every check needs auth_username: the endpoint asks for a login")
        if len({(check.service_name, check.name) for check in self.checks}) != len(self.checks):
            raise ValueError("check names must be unique per Nyxmon service")
        return self


def watch_rules(timers: dict[str, TimerPolicy], jobs: Iterable[str] = ()) -> list[dict[str, Any]]:
    """The rules on one host's report: fresh, each listed timer and job, and no problem in the rest."""

    def rule(path: str, op: str, value: Any, severity: str = "critical") -> dict[str, Any]:
        return {"path": path, "op": op, "value": value, "severity": severity}

    return [
        rule("$.meta.age_seconds", "<", REPORT_MAX_AGE_SECONDS),
        *(rule(f"$.timers.{name}", "==", "ok", "warning" if p.minor else "critical") for name, p in timers.items()),
        *(rule(f"$.jobs.{name}", "==", "ok") for name in jobs),
        rule("$.unlisted", "==", "none"),
    ]


def render_config(cfg: TimerWatchConfig) -> str:
    config = {
        "unit_dirs": [str(path) for path in cfg.unit_dirs],
        "timers": {name: p.model_dump(exclude_none=True, exclude={"minor"}) for name, p in cfg.timers.items()},
        "jobs": {name: job.model_dump(mode="json") for name, job in cfg.jobs.items()},
    }
    return json.dumps(config, indent=2, sort_keys=True) + "\n"


def render_collector_service(cfg: TimerWatchConfig) -> str:
    command = ["/usr/bin/python3", "-I", str(SCRIPT_PATH), "--config", str(CONFIG_PATH)]
    lines = [
        "[Unit]",
        "Description=Check this host's own systemd timers",
        "",
        "[Service]",
        "Type=oneshot",
        "User=root",
        f"ExecStart={shlex.join([*command, '--state-dir', str(cfg.site_path)])}",
        "TimeoutStartSec=300",
        "NoNewPrivileges=yes",
        "PrivateTmp=yes",
        # Logged jobs keep their logs under /home.
        "ProtectHome=read-only",
        "ProtectSystem=strict",
        f"ReadWritePaths={cfg.site_path}",
        "",
    ]
    return "\n".join(lines)


def render_collector_timer() -> str:
    return (
        "[Unit]\nDescription=Check this host's own systemd timers every ten minutes\n\n"
        "[Timer]\nOnCalendar=*:3/10\nAccuracySec=30\n\n"
        "[Install]\nWantedBy=timers.target\n"
    )


def endpoint_argv(cfg: TimerWatchConfig, bind: str) -> tuple[str, ...]:
    return (
        *("json-file", "--bind", bind, "--port", str(cfg.port), "--path", cfg.path),
        *("--json-path", str(cfg.report_path), "--htpasswd-file", str(cfg.htpasswd_path)),
        *("--realm", REALM, "--server-name", "timer-watch-httpd/1"),
    )


def render_endpoint_unit(cfg: TimerWatchConfig, bind: str) -> str:
    lines = [
        "[Unit]",
        "Description=Endpoint of the timer report",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=exec",
        f"User={cfg.user}",
        f"Group={cfg.group_name}",
        f"ExecStart={httpd.exec_start(cfg, endpoint_argv(cfg, bind))}",
        "Restart=always",
        "RestartSec=5",
        *SANDBOX,
        "ProtectControlGroups=yes",
        "ProtectKernelTunables=yes",
        "ProtectKernelModules=yes",
        "LockPersonality=yes",
        "IPAddressDeny=any",
        *(f"IPAddressAllow={entry}" for entry in ALLOW),
        f"ReadOnlyPaths={cfg.site_path}",
        "",
        "[Install]",
        "WantedBy=multi-user.target",
        "",
    ]
    return "\n".join(lines)


def httpd_endpoint(cfg: TimerWatchConfig, bind: str) -> httpd.Endpoint:
    return httpd.Endpoint(
        service_name=cfg.service_name,
        argv=endpoint_argv(cfg, bind),
        user=cfg.user,
        group=cfg.group_name,
        sandbox=(*SANDBOX, f"ReadOnlyPaths={cfg.site_path}"),
        probe_bind=bind,
        probe_port=cfg.port,
        probe_path=cfg.path,
        probe_realm=REALM,
        ip_address_allow=ALLOW,
    )


@deploy("Timer watch")
def deploy_timer_watch(cfg: TimerWatchConfig, secrets: SecretValues) -> None:
    value = password(secrets)
    bind = bind_address(cfg)
    port_preflight(cfg, bind)
    apt.packages(name="Install the timer watch packages", packages=list(cfg.packages))
    account(cfg)
    files.directory(
        name=f"Ensure {cfg.site_path}", path=str(cfg.site_path), user="root", group=cfg.group_name, mode="0750"
    )
    for directory in (SCRIPT_PATH.parent, CONFIG_PATH.parent):
        files.directory(name=f"Ensure {directory}", path=str(directory), user="root", group="root", mode="0755")
    inputs = [
        files.put(name=f"Write {path}", src=StringIO(content), dest=str(path), user="root", group="root", mode="0644")
        for path, content in ((SCRIPT_PATH, SCRIPT), (CONFIG_PATH, render_config(cfg)))
    ]
    auth = credentials(cfg, value)
    service = systemd_unit(f"{COLLECTOR}.service", render_collector_service(cfg))
    timer = systemd_unit(f"{COLLECTOR}.timer", render_collector_timer())
    selection = httpd.select(httpd_endpoint(cfg, bind), cfg)
    endpoint = systemd_unit(cfg.service_name, render_endpoint_unit(cfg, bind))
    systemd.daemon_reload(
        name="Reload systemd for the timer watch", _if=any_changed(service, timer, endpoint, selection.dropin)
    )
    report = shlex.quote(str(cfg.report_path))
    state = probe(f"if test -e {report}; then echo present; else echo absent; fi", name="Timer report")
    missing = (state or "").strip() != "present"
    server.shell(
        name="Write the timer report once",
        commands=[shlex.join(["systemctl", "start", f"{COLLECTOR}.service"])],
        _if=lambda: missing or any(meta.did_change() for meta in (*inputs, service)),
    )
    service_rollout(f"{COLLECTOR}.timer", restart_when=[timer])
    service_rollout(cfg.service_name, restart_when=[endpoint, selection.dropin, *auth])
    httpd.verify(selection)


@deploy("Timer watch Nyxmon checks")
def deploy_timer_watch_checks(cfg: TimerWatchChecksConfig, secrets: SecretValues) -> None:
    value = password(secrets)
    for check in cfg.checks:
        upsert_json_metrics_check(check, value)
