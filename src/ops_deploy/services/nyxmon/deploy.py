"""nyxmon: Django dashboard (``nyxmon``) plus monitoring agent (``nyxmon-monitor``).

Port of the ``nyxmon_deploy`` Ansible role, rsync method only. The files it
writes are byte-identical to the retired role's (goldens:
``tests/test_nyxmon_golden.py``). The SQLite database and the other host-side
state in the site directory survive every sync (``persistent_excludes``).
"""

from __future__ import annotations

import re
import shlex
from io import StringIO
from pathlib import Path, PurePosixPath
from typing import Annotated, ClassVar, Literal, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pyinfra import host
from pyinfra.api import deploy
from pyinfra.api.operation import OperationMeta
from pyinfra.facts.files import File
from pyinfra.operations import files, server, systemd
from pyinfra.operations.util import any_changed

from ops_deploy.core.config import BaseServiceConfig, ServiceName, UnixUser
from ops_deploy.core.rsync import RsyncRunner, subprocess_rsync_runner
from ops_deploy.core.secrets import SecretContent, SecretValues
from ops_deploy.core.templates import render
from ops_deploy.helpers import (
    BasicAuth,
    TraefikRoute,
    django_manage,
    http_check,
    mark_read_only,
    service_rollout,
    system_user,
    systemd_unit,
    traefik_route,
    uv_sync,
    wait_port,
)
from ops_deploy.helpers.probes import probe, when_present
from ops_deploy.helpers.traefik import _MIDDLEWARE, DEFAULT_INTERNAL_IP_RANGES, Hostname
from ops_deploy.ops import secret_file, sync_tree
from ops_deploy.services._python_runtime import PYTHON_PIN_PATTERN, ensure_python, venv_python_differs
from ops_deploy.services._python_security import require_lock_floors, verify_trust
from ops_deploy.services._traefik_routes import route_absent
from ops_deploy.services.nyxmon.agent import check_agent, install_agent, prune_agents, retire_dropin

TEMPLATE_PACKAGE = "ops_deploy.services.nyxmon"

Count = Annotated[int, Field(ge=1, le=100)]
Interval = Annotated[int, Field(ge=60, le=2592000)]
# No whitespace, quotes, ``$``, backticks or backslashes: rendered unquoted into .env.
Url = Annotated[str, Field(pattern=r"^(https?://[^\s'\"$`\\]+)?$")]

# Source directories synced next to the Django tree, and single files copied from the source root.
EXTRA_DIRS = ("src/nyxmon", "src/nyxboard")
SOURCE_FILES = ("pyproject.toml", "uv.lock", "README.md")
SQLITE_PRIVACY = "[Service]\nUMask=0077\n"
WARNING_DIGEST = "nyxmon-warning-digest"
RECOVERY_NOTICE = "nyxmon-recovery-notice"
RECOVERY_NOTICE_SCRIPT = f"/usr/local/libexec/{RECOVERY_NOTICE}.py"
# The role's nyxmon_agent_rust_release_url, with {version} for the version.
RELEASE_URL = (
    "https://github.com/ephes/nyxmon/releases/download/agent-rs-v{version}/"
    "nyxmon-agent-{version}-x86_64-unknown-linux-gnu.tar.gz"
)
# Lands in a quoted systemd ``Environment=`` value, one name per ``|``.
CheckName = Annotated[str, Field(pattern=r"^[A-Za-z0-9 ().:/_-]{1,255}$")]
# A file name in /etc/traefik/dynamic (no directory part).
RouteFileName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*[.](yml|yaml|toml)$")]
# Development values the role refuses (CHANGEME is refused everywhere).
PLACEHOLDERS = {
    "django_secret_key": "development-secret-key-change-in-production",
    "telegram_bot_token": "development-token",
    "telegram_chat_id": "-1001234567890",
}


class NyxmonConfig(BaseServiceConfig):
    required_secret_keys: ClassVar[tuple[str, ...]] = (
        "django_secret_key",
        "telegram_bot_token",
        "telegram_chat_id",
        "basic_auth_password",
    )

    service_name: ServiceName = "nyxmon"
    monitor_service_name: ServiceName = "nyxmon-monitor"
    user: UnixUser = "nyxmon"
    site_path: PurePosixPath = PurePosixPath("/home/nyxmon/site")
    # A nyxmon checkout; src/django/ becomes the site root.
    source_path: Path
    # Never shipped (the role's nyxmon_rsync_excludes minus host state).
    source_excludes: tuple[str, ...] = (
        ".vault_password",
        "*.pyc",
        ".pytest_cache",
        ".coverage",
        "htmlcov",
        ".tox",
        ".mypy_cache",
        "node_modules",
    )
    # Host-side state in the site tree that --delete must never remove: the
    # database and its sidecars, cache, rendered env files, media and static
    # files, and the site-root files this deploy writes after the sync.
    persistent_excludes: tuple[str, ...] = (
        "cache",
        ".env*",
        "db.sqlite3*",
        "*.sqlite3",
        "media/",
        "staticfiles/",
        "/src/",
        "/venv",
        "/.env.shell",
        *(f"/{name}" for name in SOURCE_FILES),
    )
    python_version: Annotated[str, Field(pattern=PYTHON_PIN_PATTERN)] = "3.15.3"
    app_host: Annotated[str, Field(pattern=r"^[0-9.]+$")] = "127.0.0.1"
    app_port: int = Field(default=10017, ge=1024, le=65535)
    workers: int = Field(default=4, ge=1, le=64)
    django_settings_module: Annotated[str, Field(pattern=r"^[A-Za-z0-9_.]+$")] = "config.settings.production"
    django_allowed_hosts: Annotated[str, Field(pattern=r"^[A-Za-z0-9.,:*\[\]-]+$")] = "127.0.0.1"
    django_admin_url: Annotated[str, Field(pattern=r"^[A-Za-z0-9_/-]+$")] = "admin/"
    django_debug: bool = False
    require_login: bool = False
    notify_consecutive_failures: Count = 2
    notify_repeat_interval_seconds: Interval = 21600
    notify_warning_repeat_interval_seconds: Interval = 86400
    # digest (needs Rust agent 0.1.2): warnings send nothing, a timer reports them together.
    notify_warning_delivery: Literal["individual", "digest"] = "individual"
    warning_digest_on_calendar: str = "Mon *-*-* 09:00:00"
    # Repeat an alert whose send failed, with the next failing sample this much
    # later; 0 waits for the reminder. The agent accepts 0 or 60 to 3600.
    notify_delivery_retry_seconds: int = Field(default=0, ge=0, le=3600)
    # A timer that sends one message when a check that had alerted is ok again
    # (the agent itself clears the incident silently).
    notify_recovery: bool = False
    # Only for the checks with these names; empty: for every check.
    notify_recovery_checks: tuple[CheckName, ...] = ()
    processing_lease_seconds: int = Field(default=900, ge=30)
    check_batch_size: Count = 5
    # The role's nyxmon_agent_rust_*: the pinned Rust release installed below
    # the install root, which nyxmon-monitor runs. deploy_nyxmon requires a
    # version; the lifecycle (backup, restore, remove) does not use it. The
    # Python agent fallback (the role's nyxmon_agent_impl) is retired.
    agent_rust_version: Annotated[str, Field(pattern=r"^([0-9]+[.][0-9]+[.][0-9]+(-[0-9A-Za-z.-]+)?)?$")] = ""
    # sha256 of the release archive; required with a version unless a local archive is set.
    agent_rust_sha256: Annotated[str, Field(pattern=r"^([0-9a-f]{64})?$")] = ""
    agent_rust_release_url: str = RELEASE_URL
    # A controller-side archive with the release layout replaces the download.
    agent_rust_local_archive: Path | None = None
    agent_rust_install_root: Annotated[str, Field(pattern=r"^/[A-Za-z0-9._/+-]*[A-Za-z0-9._+-]$")] = "/opt/nyxmon-agent"
    agent_rust_keep_versions: Annotated[int, Field(ge=1)] = 3
    # Empty disables the OpsGate producer; otherwise the secret opsgate_submit_token is required.
    opsgate_submit_base_url: Url = ""
    opsgate_approval_base_url: Url = ""  # empty: same as the submit URL
    opsgate_ticket_expires_seconds: int = Field(default=14400, ge=0)
    opsgate_submit_timeout_seconds: int = Field(default=10, ge=0)
    opsgate_submit_include_warnings: bool = False
    traefik_host: Hostname = "nyxmon.example.com"
    traefik_cert_resolver: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]*$")] = ""
    traefik_middlewares: tuple[Annotated[str, Field(pattern=_MIDDLEWARE)], ...] = ()
    internal_ip_ranges: tuple[str, ...] = DEFAULT_INTERNAL_IP_RANGES
    basic_auth_user: Annotated[str, Field(pattern=r"^[A-Za-z0-9._@-]{1,64}$")] = "admin"
    # An earlier, unmanaged install on the host that this deploy takes over
    # (staging's Ansible-era nyxmon 0.1.3): its systemd units (names without
    # ``.service``) are stopped, disabled and their unit files removed before
    # anything else runs, so two agents never share the database; its Traefik
    # route files are removed right after the managed route is written.
    retired_units: tuple[ServiceName, ...] = ()
    retired_route_files: tuple[RouteFileName, ...] = ()

    @field_validator("warning_digest_on_calendar")
    @classmethod
    def _calendar_is_one_line(cls, value: str) -> str:
        if not value.strip() or re.search(r"[\x00-\x1f\x7f]", value):
            raise ValueError("warning_digest_on_calendar must be nonblank without controls")
        return value

    @field_validator("notify_delivery_retry_seconds")
    @classmethod
    def _retry_is_off_or_a_minute(cls, value: int) -> int:
        if 0 < value < 60:
            raise ValueError("notify_delivery_retry_seconds must be 0 or 60 to 3600")
        return value

    @field_validator("source_path")
    @classmethod
    def _source_is_a_nyxmon_checkout(cls, value: Path) -> Path:
        missing = [p for p in ("src/django", *EXTRA_DIRS, *SOURCE_FILES) if not (value / p).exists()]
        if missing:
            raise ValueError(f"source_path is not a nyxmon checkout (missing {', '.join(missing)})")
        return value

    @field_validator("agent_rust_release_url")
    @classmethod
    def _release_url_takes_the_version(cls, value: str) -> str:
        try:
            url = value.format(version="0.0.0")
        except (IndexError, KeyError, ValueError):
            raise ValueError("agent_rust_release_url may hold no placeholder but {version}") from None
        if not re.fullmatch(r"https?://[^\s'\"$`\\{}]+", url):
            raise ValueError("agent_rust_release_url must be an http(s) URL without whitespace, quotes, $, ` or \\")
        return value

    @field_validator("agent_rust_keep_versions", mode="before")
    @classmethod
    def _keep_versions_is_a_whole_number(cls, value: object) -> object:
        # The role refuses booleans and anything but digits; pydantic would take True or 1.0 as 1.
        if isinstance(value, bool) or not re.fullmatch(r"[0-9]+", str(value)):
            raise ValueError("agent_rust_keep_versions must be a whole number")
        return value

    @model_validator(mode="after")
    def _retired_names_are_not_managed(self) -> Self:
        managed = {self.service_name, self.monitor_service_name, WARNING_DIGEST, RECOVERY_NOTICE}
        if clash := sorted(managed.intersection(self.retired_units)):
            raise ValueError(f"retired_units must not name a unit this deploy manages: {', '.join(clash)}")
        if f"{self.service_name}.yml" in self.retired_route_files:
            raise ValueError("retired_route_files must not name the managed route file")
        return self

    @model_validator(mode="after")
    def _lease_covers_a_batch(self) -> Self:
        if self.processing_lease_seconds < (self.check_batch_size + 5) * 60:
            raise ValueError("processing_lease_seconds must be at least five minutes plus one per claimed check")
        return self

    @model_validator(mode="after")
    def _agent_settings(self) -> Self:
        """The role's "Validate monitoring agent settings" (the version itself: deploy_nyxmon)."""

        version, local = self.agent_rust_version, self.agent_rust_local_archive
        if version and not self.agent_rust_sha256 and local is None:
            raise ValueError("agent_rust_version needs agent_rust_sha256 (or agent_rust_local_archive)")
        if (self.agent_rust_sha256 or local is not None) and not version:
            raise ValueError("agent_rust_sha256 and agent_rust_local_archive need agent_rust_version")
        if local is not None and not local.is_file():
            raise ValueError("agent_rust_local_archive is not a file")
        return self

    @property
    def home(self) -> PurePosixPath:
        return PurePosixPath("/home") / self.user

    @property
    def venv_path(self) -> PurePosixPath:
        return self.site_path / ".venv"

    @property
    def env_path(self) -> PurePosixPath:
        return self.site_path / ".env"

    @property
    def cache_dir(self) -> PurePosixPath:
        return self.site_path / "cache"

    @property
    def agent_rust_binary(self) -> str:
        return f"{self.agent_rust_install_root}/{self.agent_rust_version}/nyxmon-agent"

    @property
    def agent_rust_url(self) -> str:
        return self.agent_rust_release_url.format(version=self.agent_rust_version)

    @property
    def opsgate_enabled(self) -> bool:
        return bool(self.opsgate_submit_base_url)

    @property
    def opsgate_approval_url(self) -> str:
        return self.opsgate_approval_base_url or self.opsgate_submit_base_url


def traefik_config(cfg: NyxmonConfig, secrets: SecretValues) -> TraefikRoute:
    return TraefikRoute(
        name=cfg.service_name,
        title="Nyxmon",
        host=cfg.traefik_host,
        app_port=cfg.app_port,
        app_host=cfg.app_host,
        basic_auth=BasicAuth(
            # The shared Traefik secrets may name the user; the config default applies otherwise.
            user=secrets.get("basic_auth_user") or cfg.basic_auth_user,
            password=SecretStr(secrets["basic_auth_password"]),
        ),
        internal_ip_ranges=cfg.internal_ip_ranges,
        middlewares=cfg.traefik_middlewares,
        cert_resolver=cfg.traefik_cert_resolver,
    )


def render_env(cfg: NyxmonConfig, secrets: SecretValues, *, shell: bool) -> SecretContent:
    """``.env`` (systemd ``EnvironmentFile``) or, with ``shell``, the quoted ``.env.shell``."""

    if cfg.opsgate_enabled and len(secrets.get("opsgate_submit_token", "").strip()) < 20:
        raise ValueError("opsgate_submit_token must have at least 20 characters when OpsGate is enabled")
    if any("\n" in value or "\r" in value for value in secrets.values()):
        raise ValueError("secret values must be single lines")
    placeholders = [k for k, v in secrets.items() if "CHANGEME" in v or PLACEHOLDERS.get(k) == v]
    if placeholders:
        raise ValueError(f"secrets still hold placeholder values: {', '.join(sorted(placeholders))}")
    return SecretContent(render(TEMPLATE_PACKAGE, "nyxmon.env.j2", cfg=cfg, secrets=secrets, shell=shell))


def _sqlite_private(cfg: NyxmonConfig) -> OperationMeta:
    """Database and sidecars ``0600 user:user`` (the role's sqlite_privacy.yml)."""

    site, owner = shlex.quote(str(cfg.site_path)), f"{cfg.user}:{cfg.user}"
    files_ = f"find {site} -maxdepth 1 -type f -name 'db.sqlite3*'"
    exposed = f"{files_} \\( ! -user {cfg.user} -o ! -group {cfg.user} -o ! -perm 600 \\) -print"
    check = when_present([cfg.site_path], f"test -f {site}/db.sqlite3 || echo missing; {exposed}", otherwise="missing")
    # Planned from what the host looks like now; on a first deploy migrate creates the database later.
    # A failed probe runs the step, whose last command checks the result.
    pending = probe(check, name="nyxmon SQLite privacy")
    return server.shell(
        name="Restrict SQLite database and sidecars",
        commands=[
            f"test -f {site}/db.sqlite3 || {{ echo 'nyxmon database is missing' >&2; exit 1; }}",
            # Only files that need it, one at a time: a journal SQLite removes
            # between find and chown counts as done (the role's recursive
            # chown fails on exactly that race).
            f'{exposed} | while read -r f; do {{ chown -h {owner} "$f" && chmod 0600 "$f"; }} 2>/dev/null '
            '|| { case "$f" in */db.sqlite3-*) ! test -e "$f" ;; *) false ;; esac; } || exit 1; done',
            f'test -f {site}/db.sqlite3 && test -z "$({exposed} 2>/dev/null)"',
        ],
        _if=lambda: pending is None or bool(pending.strip()),
    )


def _opsgate_check(cfg: NyxmonConfig) -> OperationMeta:
    """The monitor runs with the rendered OpsGate URLs (the role's validate_opsgate_smoke.yml)."""

    unit = shlex.quote(cfg.monitor_service_name)
    wanted = [
        f"OPSGATE_SUBMIT_BASE_URL={cfg.opsgate_submit_base_url}",
        f"OPSGATE_APPROVAL_BASE_URL={cfg.opsgate_approval_url}",
    ]
    greps = " && ".join(f"printf '%s' \"$env\" | grep -qxF {shlex.quote(line)}" for line in wanted)
    script = (
        f"for i in $(seq 1 10); do systemctl is-active -q {unit} && break; sleep 3; done; "
        f"pid=$(systemctl show --property=MainPID --value {unit}); "
        f'[ "${{pid:-0}}" -gt 0 ] || {{ echo "{cfg.monitor_service_name} has no main PID" >&2; exit 1; }}; '
        f"env=$(tr '\\0' '\\n' < /proc/$pid/environ); "
        f'{greps} || {{ echo "{cfg.monitor_service_name} runs with stale OpsGate settings" >&2; exit 1; }}'
    )
    return mark_read_only(
        server.shell(
            name=f"Check {cfg.monitor_service_name} OpsGate settings", commands=[f"sh -c {shlex.quote(script)}"]
        )
    )


def _retire_units(cfg: NyxmonConfig) -> None:
    """Stop, disable and remove the units of the earlier install (``retired_units``)."""

    removed = []
    for unit in cfg.retired_units:
        path = f"/etc/systemd/system/{unit}.service"
        # Only a unit this host still has a file for is stopped; a gone one is converged.
        if host.get_fact(File, path=path) is not None:
            systemd.service(
                name=f"Stop retired {unit}.service", service=f"{unit}.service", running=False, enabled=False
            )
        removed.append(files.file(name=f"Remove retired {unit}.service", path=path, present=False))
    if removed:
        systemd.daemon_reload(name="Reload systemd for retired units", _if=any_changed(*removed))


def _warning_digest(cfg: NyxmonConfig) -> None:
    """The digest timer (the role's monitoring.yml); other delivery modes retire it."""

    if cfg.notify_warning_delivery == "digest":
        units = [
            systemd_unit(f"{WARNING_DIGEST}.{kind}", render(TEMPLATE_PACKAGE, f"{WARNING_DIGEST}.{kind}.j2", cfg=cfg))
            for kind in ("service", "timer")
        ]
        service_rollout(f"{WARNING_DIGEST}.timer", units=units)
        return
    _retire_timer(WARNING_DIGEST)


def _recovery_notice(cfg: NyxmonConfig) -> None:
    """The recovery notice timer and its script; without ``notify_recovery`` both go."""

    if not cfg.notify_recovery:
        _retire_timer(RECOVERY_NOTICE)
        files.file(name=f"Remove {RECOVERY_NOTICE_SCRIPT}", path=RECOVERY_NOTICE_SCRIPT, present=False)
        return
    directory = str(PurePosixPath(RECOVERY_NOTICE_SCRIPT).parent)
    files.directory(name=f"Create {directory}", path=directory, user="root", group="root", mode="0755")
    files.put(
        name=f"Install {RECOVERY_NOTICE_SCRIPT}",
        src=str(Path(__file__).with_name("files") / "recovery_notice.py"),
        dest=RECOVERY_NOTICE_SCRIPT,
        user="root",
        group="root",
        mode="0755",
    )
    units = [
        systemd_unit(
            f"{RECOVERY_NOTICE}.{kind}",
            render(TEMPLATE_PACKAGE, f"{RECOVERY_NOTICE}.{kind}.j2", cfg=cfg, script=RECOVERY_NOTICE_SCRIPT),
        )
        for kind in ("service", "timer")
    ]
    service_rollout(f"{RECOVERY_NOTICE}.timer", units=units)


def _retire_timer(name: str) -> None:
    """Stop, disable and remove an optional timer and its service."""

    if host.get_fact(File, path=f"/etc/systemd/system/{name}.timer"):
        systemd.service(name=f"Stop {name}.timer", service=f"{name}.timer", running=False, enabled=False)
    removed = [
        files.file(name=f"Remove {name}.{kind}", path=f"/etc/systemd/system/{name}.{kind}", present=False)
        for kind in ("timer", "service")
    ]
    systemd.daemon_reload(name=f"Reload removed {name} units", _if=any_changed(*removed))


@deploy("Deploy nyxmon")
def deploy_nyxmon(cfg: NyxmonConfig, secrets: SecretValues, rsync: RsyncRunner = subprocess_rsync_runner) -> None:
    secrets.require(cfg.required_secret_keys)
    if not cfg.agent_rust_version:
        # The role requires it while nyxmon_monitoring_enabled; this port always deploys the monitor.
        raise ValueError("nyxmon-monitor runs the Rust agent: pin agent_rust_version (and agent_rust_sha256)")
    env_content, shell_env = render_env(cfg, secrets, shell=False), render_env(cfg, secrets, shell=True)
    _retire_units(cfg)

    site_dirs = [cfg.site_path / d for d in ("src", *EXTRA_DIRS)]
    system_user(cfg.user, home=cfg.home, directories=[cfg.site_path, cfg.cache_dir, cfg.home / "logs", *site_dirs])

    excludes = (*cfg.source_excludes, *cfg.persistent_excludes)
    # A stale certifi/pip lock fails here, before any operation.
    require_lock_floors(cfg.source_path, "nyxmon source")
    code = [
        sync_tree(
            name="Sync Django source",
            src=cfg.source_path / "src/django",
            dest=cfg.site_path,
            excludes=excludes,
            runner=rsync,
            user=cfg.user,
            group=cfg.user,
        ),
        *(
            sync_tree(
                name=f"Sync {d}",
                src=cfg.source_path / d,
                dest=cfg.site_path / d,
                excludes=excludes,
                runner=rsync,
                user=cfg.user,
                group=cfg.user,
            )
            for d in EXTRA_DIRS
        ),
        *(
            files.put(
                name=f"Copy {f}",
                src=str(cfg.source_path / f),
                dest=str(cfg.site_path / f),
                mode="0644",
                user=cfg.user,
                group=cfg.user,
            )
            for f in SOURCE_FILES
        ),
    ]
    env = secret_file(
        name="Write .env", path=cfg.env_path, content=env_content, mode="0600", user=cfg.user, group=cfg.user
    )
    secret_file(
        name="Write .env.shell",
        path=cfg.site_path / ".env.shell",
        content=shell_env,
        mode="0600",
        user=cfg.user,
        group=cfg.user,
    )

    # The interpreter first: a failed download leaves the running venv in place.
    installed = ensure_python(
        user=cfg.user,
        home=cfg.home,
        version=cfg.python_version,
        cwd=cfg.site_path,
        name=f"Install Python {cfg.python_version} for nyxmon",
    )
    deps = uv_sync(
        cfg.site_path,
        user=cfg.user,
        home=cfg.home,
        venv=cfg.venv_path,
        python=cfg.python_version,
        when_changed=[*code, *([installed] if installed else [])],
        # uv sync --python replaces a venv on another Python.
        force=venv_python_differs(cfg.venv_path, cfg.python_version, user=cfg.user, home=cfg.home),
    )
    verify_trust(cfg.venv_path / "bin/python", user=cfg.user, home=cfg.home, name="nyxmon")
    files.link(
        name="Link venv to .venv",
        path=str(cfg.site_path / "venv"),
        target=str(cfg.venv_path),
        user=cfg.user,
        group=cfg.user,
    )
    for command in (("migrate", "--noinput"), ("collectstatic", "--noinput")):
        django_manage(
            cfg.site_path,
            *command,
            user=cfg.user,
            home=cfg.home,
            venv=cfg.venv_path,
            env_file=cfg.site_path / ".env.shell",
            when_changed=[deps, *code],
        )
    # The role's agent_rust.yml: after the migrations, so --check-schema sees the schema the agent runs against.
    installed = install_agent(cfg)
    monitor_unit = retired = None

    # Traefik's file provider watches the dynamic directory; like the role
    # (ops-library 2.31.47), no Traefik restart.
    traefik_route(traefik_config(cfg, secrets), restart="none")
    for name in cfg.retired_route_files:
        route_absent(name=f"Remove retired Traefik route {name}", path=f"/etc/traefik/dynamic/{name}")
    for name, template in (
        (cfg.service_name, "nyxmon.service.j2"),
        (cfg.monitor_service_name, "nyxmon-monitor.service.j2"),
    ):
        unit = systemd_unit(name, render(TEMPLATE_PACKAGE, template, cfg=cfg))
        dropin_dir = f"/etc/systemd/system/{name}.service.d"
        files.directory(name=f"Create {dropin_dir}", path=dropin_dir, user="root", group="root", mode="0755")
        dropin = files.put(
            name=f"SQLite umask for {name}",
            src=StringIO(SQLITE_PRIVACY),
            dest=f"{dropin_dir}/sqlite-privacy.conf",
            user="root",
            group="root",
            mode="0644",
        )
        units = [unit, dropin]
        if name == cfg.monitor_service_name:
            # A version change rewrites the unit; removing a pre-2.75.0 agent-impl.conf
            # also reloads and restarts (after the unit is written).
            monitor_unit = unit
            retired = retire_dropin(cfg, f"/etc/systemd/system/{name}.service", dropin_dir)
            units.append(retired)
        service_rollout(name, units=units, restart_when=[deps, env, *code])
    _warning_digest(cfg)
    _recovery_notice(cfg)
    _sqlite_private(cfg)

    wait_port(cfg.app_port, host=cfg.app_host)
    # Production settings redirect plain HTTP (301); with require_login, pages redirect to the login (302).
    http_check(f"http://{cfg.app_host}:{cfg.app_port}/", status=(200, 301, 302), host_header=cfg.traefik_host)
    check_agent(cfg)
    prune_agents(cfg, [installed, monitor_unit, retired])
    if cfg.opsgate_enabled:
        _opsgate_check(cfg)
