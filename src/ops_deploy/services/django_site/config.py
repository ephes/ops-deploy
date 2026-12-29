"""Typed configuration of one Django/Wagtail site (the parts, then :class:`DjangoSiteConfig`).

Everything specific to a site is a value here; the deploy code never branches
on the site's name. Values that come from the site's secrets file are
:class:`Secret` references, so the keys a site needs follow from its config
(:attr:`DjangoSiteConfig.required_secret_keys`) instead of a separate list.
"""

from __future__ import annotations

import ipaddress
import re
import tomllib
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator

from ops_deploy.core.config import BaseServiceConfig, ServiceName, UnixUser
from ops_deploy.core.git_source import CommitSha
from ops_deploy.helpers.traefik import Hostname

# A Traefik rule; lands in double quotes in the route file.
TraefikRule = Annotated[str, Field(min_length=1, pattern=r'^[^"\\\r\n]+$')]
# Lands in single quotes in the route file.
RedirectPart = Annotated[str, Field(pattern=r"^[^'\r\n]*$")]
# Lands in a comment (route, unit) or a systemd ``Description=``: one plain line.
Label = Annotated[str, Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9 .,:;()/_+-]+$")]
EnvKey = Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_]*$")]
SecretKey = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]
DottedName = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_.]*(:[A-Za-z_][A-Za-z0-9_]*)?$")]
ManageArg = Annotated[str, Field(min_length=1, pattern=r"^[A-Za-z0-9_.,:/=@+-]+$")]
# A relative directory inside the synced tree ("" is the tree itself).
RelDir = Annotated[str, Field(pattern=r"^([A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*)?$")]
# A marker file name (in the site's root-only state directory).
MarkerName = Annotated[str, Field(pattern=r"^\.ops-deploy-[a-z0-9-]+$")]
UrlPath = Annotated[str, Field(pattern=r"^/[A-Za-z0-9._~/%-]*$")]
# A route prefix: at least one segment, no trailing slash (``/app``, not ``/app/``).
PathPrefix = Annotated[str, Field(pattern=r"^(/[A-Za-z0-9_~%-][A-Za-z0-9._~%-]*)+$")]
# A path segment: no quotes, spaces or shell syntax, never ``.`` or ``..``.
Name = Annotated[str, Field(pattern=r"^\.?[A-Za-z0-9_-][A-Za-z0-9._-]*$")]
# A relative ``find``/``grep`` path (globs allowed); no ``.``/``..`` segment.
FindPattern = Annotated[str, Field(pattern=r"^\.?[A-Za-z0-9_*-][A-Za-z0-9._*-]*(/\.?[A-Za-z0-9_*-][A-Za-z0-9._*-]*)*$")]
Token = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]+$")]
# A literal environment value on a command line or in a launcher: no blanks, quotes, ``~`` or other shell syntax.
PlainValue = Annotated[str, Field(min_length=1, pattern=r"^[A-Za-z0-9_.,:/@%+=-]+$")]

# The deploy's own files in the home directory (and the site): not step-group markers.
RESERVED_MARKERS = frozenset({".ops-deploy-pending", ".ops-deploy-admin", ".ops-deploy-source", ".ops-deploy-regroup"})
UNIT_PATTERN = r"^[a-z][a-z0-9-]{0,62}$"
# One directory per ``keep_success`` timer. Its own namespace: ``/var/lib/<unit>`` can be a site's data.
TIMER_STATE_DIR = PurePosixPath("/var/lib/ops-deploy-timers")
# The keys django_site writes itself; ``env.extra`` may not repeat them.
BASE_ENV_KEYS = (
    "DJANGO_SETTINGS_MODULE",
    "DJANGO_SECRET_KEY",
    "DJANGO_ADMIN_URL",
    "DJANGO_ALLOWED_HOSTS",
    "DJANGO_CACHE_LOCATION",
)
DEFAULT_UV_ARGS = ("--frozen", "--no-dev")


def env_value_problem(value: str) -> str | None:
    r"""Why ``value`` cannot be one line ``KEY='value'`` of ``.env``, or ``None``.

    The file is read by ``sh`` (``set -a; . .env``), by systemd's
    ``EnvironmentFile=``, by django-environ's ``read_env`` and by
    python-dotenv. Inside single quotes ``sh`` and systemd take every
    character as it is but ``'`` and a line break. The other two need more:
    django-environ strips a second pair of double quotes and resolves a
    leading ``$`` as a reference to another variable; python-dotenv expands
    ``${NAME}`` and reads ``\\`` as one backslash (and a final ``\`` as an
    escaped quote). Such values are refused, so all four read the same value.
    """

    if "'" in value:
        return "contains a single quote"
    if any(c in value for c in "\r\n\0"):
        return "is not a single line"
    if value.startswith("$"):
        return "starts with $"
    if "${" in value:
        return "contains ${"
    if "\\\\" in value or value.endswith("\\"):
        return "contains a double backslash or ends with a backslash"
    if len(value) >= 2 and value[0] == value[-1] == '"':
        return "is wrapped in double quotes"
    return None


def plain_path(value: PurePosixPath) -> PurePosixPath:
    """An absolute path below ``/`` that templates and shell lines can carry unquoted."""

    if not re.fullmatch(r"(/[A-Za-z0-9_.-]+)+", str(value)) or ".." in value.parts:
        raise ValueError("must be an absolute path of letters, digits and _ . -")
    return value


class Part(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class Secret(Part):
    """A value taken from the site's secrets file by key.

    ``strip``: characters removed from both ends of the value (``"/"`` turns
    a URL path secret into a path segment). ``min_length`` and ``equals``
    are checked before any operation (``equals``: a value kept with the
    secrets that must be exactly the configured one, a relay URL say).
    """

    secret: SecretKey
    allow_empty: bool = False
    strip: Literal["", "/"] = ""
    min_length: int = Field(default=0, ge=0)
    equals: Annotated[str, Field(min_length=1)] | None = None


class Joined(Part):
    """Literal parts and secrets, concatenated (``https://<fqdn>/`` + a path secret)."""

    parts: tuple[str | Secret, ...] = Field(min_length=1)


EnvValue = str | Secret | Joined


class EnvEntry(Part):
    key: EnvKey
    value: EnvValue
    omit_empty: bool = False


class SourceSpec(Part):
    """The tree synced to ``site_path`` and how."""

    path: Path
    # The commit ``path`` was checked out at (a git source), recorded on the
    # host; None: a local working tree, and the host's record is removed.
    commit: CommitSha | None = None
    excludes: tuple[str, ...] = ()
    # Remove files the source no longer has (host state must then be excluded).
    delete: bool = False
    # Files (relative to the app directory) a checkout of this site must have.
    required_files: tuple[str, ...] = ("manage.py", "pyproject.toml", "uv.lock")
    # Repair the owner of anything in the site tree that is not the service user's.
    repair_ownership: bool = True
    forbid_local_dependencies: bool = False


class AppSpec(Part):
    app_dir: RelDir = ""
    # Where ``.env`` and the cache live, relative to the site; None: the app directory.
    env_dir: RelDir | None = None
    settings_module: DottedName
    wsgi_app: DottedName = "config.wsgi"
    port: int = Field(ge=1024, le=65535)
    workers: int = Field(default=4, ge=1, le=64)
    timeout: int = Field(default=3600, ge=1)
    python: Annotated[str, Field(pattern=r"^3\.[0-9]{1,2}(\.[0-9]{1,2})?$")] | None = None
    uv_args: tuple[Annotated[str, Field(pattern=r"^--[a-z-]+$")], ...] = DEFAULT_UV_ARGS
    uv_env: tuple[EnvLiteral, ...] = ()
    assert_python_version: bool = False
    # Install ``python`` (an exact version such as 3.15.3) for the service user
    # with ``uv python install`` before the dependency sync, when uv's managed
    # store lacks it, from ``helpers.python.PYTHON_CATALOG_URL``. The explicit
    # runtime step for a sync that refuses downloads (``UV_PYTHON_DOWNLOADS=never``
    # in ``uv_env``), and the way to an interpreter the shared uv cannot download.
    install_python: bool = False
    # False: gunicorn runs with ``--forwarder-headers ''`` and so drops a
    # client-sent ``SCRIPT_NAME`` request header instead of taking it as the
    # mount prefix when the peer (the local Traefik) is in forwarded_allow_ips.
    # Needs gunicorn 23 or newer (22.0 refuses the option). True keeps gunicorn's default.
    accept_forwarder_headers: bool = True
    # Pages that the parent process calls before it forks the workers, which then
    # share the memory of the loaded site. Empty: every worker loads the site itself.
    preload: tuple[UrlPath, ...] = ()


class SqliteDb(Part):
    kind: Literal["sqlite"] = "sqlite"
    # Default: ``<app dir>/db.sqlite3``.
    path: PurePosixPath | None = None

    @field_validator("path")
    @classmethod
    def _plain(cls, value: PurePosixPath | None) -> PurePosixPath | None:
        return None if value is None else plain_path(value)


class PostgresDb(Part):
    """Local PostgreSQL role/database; installation remains a host concern."""

    kind: Literal["postgres"] = "postgres"
    name: Annotated[str, Field(pattern=r"^[a-z_][a-z0-9_-]{0,62}$")]
    user: Annotated[str, Field(pattern=r"^[a-z_][a-z0-9_-]{0,62}$")]
    host: Literal["localhost", "127.0.0.1"] = "localhost"
    port: int = Field(default=5432, ge=1, le=65535)
    password: Secret = Secret(secret="postgres_password")


class LocalMedia(Part):
    kind: Literal["local"] = "local"
    # Default: ``<app dir>/media``. Never synced or deleted by the deploy.
    root: PurePosixPath | None = None
    # Uploads Django serves only through a view (``DJANGO_PRIVATE_MEDIA_ROOT`` in ``env.extra``).
    private_root: PurePosixPath | None = None

    @field_validator("root", "private_root")
    @classmethod
    def _plain(cls, value: PurePosixPath | None) -> PurePosixPath | None:
        return None if value is None else plain_path(value)


class PathSecrets(Part):
    """Secrets holding URL paths the site serves (admin paths), checked before any operation.

    Each must be a URL path (letters, digits and ``. _ ~ / -``, not only
    slashes), none of ``refused`` (development defaults, say), not under one
    of ``reserved`` or a frontend path prefix (Traefik sends those to the
    frontend), and no two the same. Paths compare as ``/<path>/``.
    """

    secrets: tuple[Secret, ...] = Field(min_length=1)
    refused: tuple[UrlPath, ...] = ()
    reserved: tuple[UrlPath, ...] = ()


class EnvSpec(Part):
    secret_key: Secret = Secret(secret="django_secret_key")
    url_paths: PathSecrets | None = None
    admin_url: EnvValue | None = None
    # None: ``<fqdn>,localhost``.
    allowed_hosts: Annotated[str, Field(pattern=r"^[A-Za-z0-9.,:*\[\]-]+$")] | None = None
    extra: tuple[EnvEntry, ...] = ()


class ManageStep(Part):
    name: Label
    argv: tuple[ManageArg, ...] = Field(min_length=1)
    stdin_env: tuple[EnvEntry, ...] = ()


Trigger = Literal["source", "deps", "migrate"]


class StepGroup(Part):
    """Management commands run as one group, in order.

    ``when="changes"`` runs the group when one of ``triggers`` happened in this
    run (the source or the dependencies changed, migrations ran);
    ``"always"`` on every deploy. With ``marker`` (a file in the service
    user's home) the group is marked pending before it runs and the marker is
    removed only after every step succeeded; while it is there, the next
    deploy runs the group again. ``after`` places the group right after the
    migrations or after ``collectstatic`` (the default).
    """

    name: Label
    steps: tuple[ManageStep, ...] = Field(min_length=1)
    when: Literal["changes", "first", "always"] = "changes"
    triggers: frozenset[Trigger] = frozenset({"source", "deps", "migrate"})
    marker: MarkerName | None = None
    after: Literal["migrate", "collectstatic"] = "collectstatic"


class Steps(Part):
    migrate_args: tuple[ManageArg, ...] = ()
    collectstatic_args: tuple[ManageArg, ...] = ("--noinput",)
    # collectstatic also restarts the main unit (a manifest the process caches).
    restart_after_collectstatic: bool = False
    extra: tuple[StepGroup, ...] = ()
    required_static: tuple[
        Annotated[str, Field(pattern=r"^\.?[A-Za-z0-9_-][A-Za-z0-9._-]*(/\.?[A-Za-z0-9_-][A-Za-z0-9._-]*)*$")], ...
    ] = ()


class EnsureSuperuser(Part):
    """The site's own idempotent ``manage.py <command>`` reading ``ADMIN_*`` from its environment."""

    kind: Literal["ensure"] = "ensure"
    command: ManageArg = "ensure_superuser"
    username: Secret = Secret(secret="admin_username")
    email: Secret = Secret(secret="admin_email")
    password: Secret = Secret(secret="admin_password")


class BootstrapSuperuser(Part):
    """Django's ``createsuperuser`` when the account is missing, and its password set once.

    The password is set on the first deploy only (``marker`` records it); a
    password changed in the admin afterwards stays. ``username`` and
    ``email`` are literals, the password reaches the host only on stdin.
    """

    kind: Literal["bootstrap"] = "bootstrap"
    username: Annotated[str, Field(pattern=r"^[A-Za-z0-9_.@+-]{1,150}$")] = "admin"
    email: Annotated[str, Field(pattern=r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+$")]
    password: Secret = Secret(secret="bootstrap_admin_password")
    # Default: ``.bootstrap-admin-password-applied`` next to the database.
    marker: PurePosixPath | None = None

    @field_validator("marker")
    @classmethod
    def _plain(cls, value: PurePosixPath | None) -> PurePosixPath | None:
        return None if value is None else plain_path(value)


class EnvLiteral(Part):
    """A literal ``KEY=value`` for a command line or a launcher (no secrets there)."""

    key: EnvKey
    value: PlainValue


class LegacyGuard(Part):
    """Code that must never be served: fails the deploy before any restart.

    ``tokens`` (fixed strings) are searched in the ``*.{js,ts,tsx,mjs,cjs}``
    files under ``search`` (``node_modules`` excluded); ``dirs`` are ``find
    -path`` patterns of directories that must not exist there. Paths are
    relative to the site.
    """

    tokens: tuple[Token, ...] = ()
    dirs: tuple[FindPattern, ...] = ()
    search: tuple[FindPattern, ...] = Field(min_length=1)


class NextStandalone(Part):
    """A Next.js app built with ``output: "standalone"``, served by its own unit.

    ``package.json`` and ``package-lock.json`` are at the site root, the app
    in ``app_dir``. ``npm ci`` and ``npm run build`` run when the source
    changed or the build environment (``NODE_ENV=production`` plus
    ``build_env``) differs from the last complete build. Traefik routes
    ``path_prefixes`` (each as ``Path(p) || PathPrefix(p/)``) to it.
    """

    unit: Annotated[str, Field(pattern=UNIT_PATTERN)]
    port: int = Field(ge=1024, le=65535)
    app_dir: RelDir = Field(min_length=1)
    # Its routers are ``<fqdn>-<router>-router`` and ``<fqdn>-<router>-secure-router``.
    router: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,30}$")] = "next"
    path_prefixes: tuple[PathPrefix, ...] = Field(min_length=1)
    # Baked into the build; a change rebuilds.
    build_env: tuple[EnvLiteral, ...] = ()
    # Exported by the launcher, after NODE_ENV, PORT and HOSTNAME.
    runtime_env: tuple[EnvLiteral, ...] = ()
    node: PurePosixPath = PurePosixPath("/usr/bin/node")
    # A file in ``app_dir`` installed as ``<app_dir>/middleware.ts`` after each sync.
    middleware_from: Name | None = None
    # ``<app_dir>/public/<name>`` directories whose files are never served.
    purged_public_dirs: tuple[Name, ...] = ()
    legacy_guard: LegacyGuard | None = None
    check_path: UrlPath = "/"
    check_statuses: tuple[Annotated[int, Field(ge=100, le=599)], ...] = Field(
        default=(200, 301, 302, 307), min_length=1
    )

    @field_validator("node")
    @classmethod
    def _plain(cls, value: PurePosixPath) -> PurePosixPath:
        return plain_path(value)

    @field_validator("router")
    @classmethod
    def _not_the_sites_router(cls, value: str) -> str:
        # "<fqdn>-secure-router", "<fqdn>-unlogged-router" and
        # "<fqdn>-unlogged-secure-router" are the site's own.
        if value in {"secure", "unlogged", "unlogged-secure"}:
            raise ValueError(f"frontend.router must not be {value}")
        return value

    @property
    def standalone_dir(self) -> str:
        """Where ``next build`` puts ``server.js`` for an app in a subdirectory of the workspace."""

        return f"{self.app_dir}/.next/standalone/{self.app_dir}"

    @property
    def build_argv(self) -> tuple[str, ...]:
        return ("NODE_ENV=production", *(f"{e.key}={e.value}" for e in self.build_env))

    @property
    def build_stamp(self) -> str:
        return " ".join(self.build_argv)


class RouteAuth(Part):
    """The dual router of docs/TRAEFIK_SECURITY.md (private repo) on a Wagtail route.

    Clients in ``internal_ip_ranges`` reach the site without Basic Auth
    (router ``<unit>-int``, priority 120), everyone else must pass Basic Auth
    first (``<unit>-secure``, priority 100). User and password come from the
    site's secrets (the shared Traefik credentials).
    """

    internal_ip_ranges: tuple[str, ...] = Field(min_length=1)
    user: Secret = Secret(secret="basic_auth_user")
    password: Secret = Secret(secret="basic_auth_password")

    @field_validator("internal_ip_ranges")
    @classmethod
    def _networks(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """Canonical CIDRs, as Traefik's ``ClientIP`` reads them (no netmasks, no zones)."""

        networks = []
        for item in value:
            if "%" in item:
                raise ValueError("internal_ip_ranges must not contain scoped IPv6 addresses")
            try:
                networks.append(str(ipaddress.ip_network(item, strict=True)))
            except ValueError:
                raise ValueError("internal_ip_ranges must contain IP networks") from None
        return tuple(networks)


class RestoreScrub(Part):
    """``<unit>-restore-scrub.service``: a oneshot that runs ``sql`` in the site's database.

    For a host that receives another environment's database (a staging copy of
    production). It runs ``manage.py dbshell`` as the site's user: the
    site's own database role (a guard in that session refuses another
    endpoint, database or role and a superuser role), the
    password in libpq's environment, ``psql --single-transaction`` and
    ``ON_ERROR_STOP``, so a failing statement changes nothing and fails the
    start. The web and worker units require it (``Requires=``/``After=``):
    every start of the site runs it first, and a failed scrub keeps the site
    down, also after a reboot or a deploy. ``sql`` must be idempotent and must
    leave transaction control to psql (no ``BEGIN``/``COMMIT``). The SQL is
    written to ``/etc/ops-deploy/<unit>-restore-scrub.sql``, the command to
    ``/etc/ops-deploy/<unit>-restore-scrub.sh``.

    After the scrub the same unit runs ``manage.py migrate --noinput`` with
    ``steps.migrate_args`` (``/etc/ops-deploy/<unit>-restore-migrate.sh``): the
    other environment may run older code, and its schema must fit the code here
    before the site starts. A failed migration counts like a failed scrub.

    The site also gets the two oneshots the Echoport runners switch the
    restored database with, ``<unit>-restore-switch.service`` and
    ``<unit>-restore-switch-back.service``.
    """

    sql: Annotated[str, Field(min_length=1, max_length=20000)]

    @field_validator("sql")
    @classmethod
    def _plain_text(cls, value: str) -> str:
        if "\0" in value or not value.strip():
            raise ValueError("restore scrub SQL must be non-blank text without NUL")
        return value


class Route(Part):
    """``<name>.traefik.yml``: HTTP and HTTPS routers for a public website.

    With a ``frontend``, two more routers send its path prefixes to it
    (priority 200, the site's routers 100) and the Django service is named
    ``<fqdn>-django``.
    """

    fqdn: Hostname
    # Preserve externally referenced Wagtail router/middleware names.
    wagtail: bool = False
    extra_middlewares: tuple[Annotated[str, Field(pattern=r"^[A-Za-z0-9_.@-]+$")], ...] = ()
    noindex: bool = False
    # The route file's name; None: the unit.
    name: Annotated[str, Field(pattern=UNIT_PATTERN)] | None = None
    # The address in the service URLs (gunicorn and Next.js listen on 127.0.0.1).
    backend: Literal["localhost", "127.0.0.1"] = "localhost"
    host_rule: TraefikRule
    # The HTTPS router's rule; None: ``host_rule``.
    tls_host_rule: TraefikRule | None = None
    cert_resolver: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]*$")] = "letsencrypt"
    # The certificate's names, rendered as the HTTPS router's ``tls.domains`` (the first is
    # ``main``, the rest ``sans``); empty: Traefik takes them from the rule. Each must occur
    # in the HTTPS rule. Setting it changes the router, so Traefik orders a missing
    # certificate again; that is how a deploy retries an order that failed while DNS
    # still pointed elsewhere (Traefik does not retry an unchanged configuration).
    cert_domains: tuple[Hostname, ...] = ()
    # Both set: a permanent redirect to the canonical host on the HTTPS router
    # (regex and replacement land in single quotes).
    canonical_redirect_regex: RedirectPart = ""
    canonical_redirect_replacement: RedirectPart = ""
    # Why this route has no Basic Auth (docs/TRAEFIK_SECURITY.md in the private repo);
    # required unless ``auth`` puts the site behind Basic Auth.
    public_reason: Label | None = None
    auth: RouteAuth | None = None
    # Requests with a secret in the path go through routers of their own, same
    # middlewares, service and TLS, with Traefik's access log off
    # (``observability.accessLogs: false``), so the path never reaches the access
    # log or what ships it. Password reset links and signed values are always
    # covered (``render.SECRET_PATH_PATTERNS``); this adds path prefixes whose
    # deeper paths carry secrets (login or invite tokens): ``<prefix>/`` and at
    # least one more character. ``<prefix>/`` itself stays logged.
    unlogged_path_prefixes: tuple[PathPrefix, ...] = ()

    @model_validator(mode="after")
    def _redirect_is_complete(self) -> Self:
        # Traefik matches the decoded path, so an escape in the prefix would miss it.
        if any("%" in prefix for prefix in self.unlogged_path_prefixes):
            raise ValueError("unlogged_path_prefixes must not contain percent escapes")
        if self.wagtail and (
            self.tls_host_rule or self.canonical_redirect_regex or self.canonical_redirect_replacement
        ):
            raise ValueError("Wagtail routes do not support classic TLS rules or canonical redirects")
        if not self.wagtail and (not self.cert_resolver or self.noindex or self.extra_middlewares):
            raise ValueError("optional TLS, noindex and extra middlewares require a Wagtail route")
        if bool(self.canonical_redirect_regex) != bool(self.canonical_redirect_replacement):
            raise ValueError("canonical_redirect_regex and canonical_redirect_replacement go together")
        if self.cert_domains:
            if not self.cert_resolver:
                raise ValueError("cert_domains requires a cert_resolver")
            if len({d.lower() for d in self.cert_domains}) != len(self.cert_domains):
                raise ValueError("cert_domains must not repeat a name")
            rule = self.tls_host_rule or self.host_rule
            missing = [d for d in self.cert_domains if f"`{d}`" not in rule]
            if missing:
                raise ValueError(f"cert_domains not in the HTTPS rule: {', '.join(missing)}")
        if (self.auth is None) == (self.public_reason is None):
            raise ValueError("a route needs exactly one of public_reason (public website) and auth (Basic Auth)")
        if self.auth is not None and not self.wagtail:
            raise ValueError("Basic Auth (route.auth) requires a Wagtail route")
        return self


class UrlCheck(Part):
    """One check through Traefik: curl ``https://<fqdn><path>`` on the host."""

    path: UrlPath
    status: int = Field(default=200, ge=100, le=599)
    # Follow redirects; off to check a redirect itself.
    follow: bool = True
    # Every string must occur in the body (fixed strings).
    contains: tuple[Annotated[str, Field(pattern=r"^[^'\\\r\n]+$")], ...] = ()
    retries: int = Field(default=1, ge=1)
    delay: int = Field(default=5, ge=0)


class Checks(Part):
    """Read-only checks after the rollout: the port opens, the site answers locally and publicly."""

    port_retries: int = Field(default=30, ge=1)
    path: Annotated[str, Field(pattern=r"^/[A-Za-z0-9/_.-]*$")] = "/"
    # Production settings redirect plain HTTP to HTTPS.
    statuses: tuple[Annotated[int, Field(ge=100, le=599)], ...] = Field(default=(200, 301, 302), min_length=1)
    public: tuple[UrlCheck, ...] = ()
    # A session endpoint answering ``{"csrfToken": ...}``: a POST with that
    # token and the site's Origin must get 400 (the view's validation), not
    # 403 (Django's CSRF refusal).
    csrf_path: UrlPath | None = None


class DbWorker(Part):
    """A Django Tasks db_worker sharing the web app and its environment."""

    unit: Annotated[str, Field(pattern=UNIT_PATTERN)]
    backend: Token = "default"
    worker_id: Token | None = None
    queue: Token | None = None
    interval: int = Field(default=5, ge=1)
    extra_args: tuple[ManageArg, ...] = ()


Calendar = Annotated[str, Field(pattern=r"^[A-Za-z0-9*:/ ,.~-]{1,64}$")]


class ManageTimer(Part):
    """A management command run on a schedule: ``<unit>.timer`` starts the oneshot ``<unit>.service``.

    The command runs as the site's user with the site's environment, never
    during a deploy. A command that fails or exceeds ``timeout_sec`` leaves a
    failed unit. ``Persistent=true``: a run missed while the host was down is
    made up after the boot. A timer that leaves the config is removed from the
    host by the next deploy.
    """

    unit: Annotated[str, Field(pattern=UNIT_PATTERN)]
    # ``Description=<title> <description>``.
    description: Label
    argv: tuple[ManageArg, ...] = Field(min_length=1)
    # systemd's calendar format, in the host's time zone unless it names one:
    # ``*-*-* 04:40:00``. Several entries add up, for example other hours at the weekend.
    on_calendar: Calendar | Annotated[tuple[Calendar, ...], Field(min_length=1)]
    randomized_delay_sec: int = Field(default=0, ge=0)
    # systemd may start a timer up to a minute late (AccuracySec=1min), so a schedule of seconds
    # needs a smaller value here. None keeps systemd's default.
    accuracy_sec: int | None = Field(default=None, ge=1)
    # False installs the units and keeps the timer stopped and disabled, for a command that is
    # not ready yet; ``systemctl start <unit>.service`` still runs it once.
    enabled: bool = True
    # A oneshot has no start timeout by default, so a hanging command would never fail.
    timeout_sec: int = Field(default=900, ge=1)
    # For a schedule of minutes. A run is skipped while the web unit is down or a deploy
    # of the site is unfinished; it does not scrub (``restore_scrub``), as the web unit did
    # when it started; and the journal gets only standard error and failures.
    frequent: bool = False
    # For a ``frequent`` timer with hours between its runs: the time of the last success
    # survives a reboot, and counts from the deploy that set the timer up until the first run.
    keep_success: bool = False

    @model_validator(mode="after")
    def _success(self) -> Self:
        if self.keep_success and not self.frequent:
            raise ValueError("keep_success needs frequent: other timers record no success")
        return self


class TasksEndpoint(Part):
    """Figures about the db_worker's queue and the ``frequent`` timers, for monitoring.

    JSON over HTTP with Basic Auth on the host's Tailscale address
    (``tasks_endpoint.py``); it needs a PostgreSQL database and one worker.
    """

    port: int = Field(ge=1024, le=65535)
    auth_user: Annotated[str, Field(pattern=r"^[A-Za-z0-9._@-]{1,64}$")]
    password: Secret
    # The pinned metrics-httpd release that serves it.
    httpd_rust_version: Annotated[str, Field(min_length=1)]
    httpd_rust_sha256: Annotated[str, Field(min_length=1)]
    # Key below ``counts`` -> a query for one number about the site's own tables.
    counts: dict[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")], Annotated[str, Field(min_length=1)]] = {}


# The prefixes Echoport accepts for a target's paths (its default
# ``ECHOPORT_ALLOWED_PATH_PREFIXES``); checked here so a wrong path fails before any operation.
ECHOPORT_PATH_PREFIXES = ("/home/", "/opt/", "/var/lib/", "/mnt/cryptdata/")


class EchoportTarget(Part):
    """An optional generic-paths target on an existing Echoport installation.

    SQLite databases use online backup; backup_files are copied as-is.
    Restore stops service_name and chowns restored paths to restore_owner.
    """

    name: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,62}$")]
    description: Label
    icon: Annotated[str, Field(pattern=r"^[a-z0-9-]{1,50}$")] = "archive"
    db_path: Annotated[PurePosixPath, AfterValidator(plain_path)] | None = None
    backup_files: tuple[Annotated[PurePosixPath, AfterValidator(plain_path)], ...] = ()
    # Default: the app's unit.
    service_name: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,62}\.service$")] | None = None
    # ``user:group``; default: the site's user and resolved group.
    restore_owner: Annotated[str, Field(pattern=r"^[a-z_][a-z0-9_-]{0,31}:[a-z_][a-z0-9_-]{0,31}$")] | None = None
    schedule: Annotated[str, Field(pattern=r"^[0-9*/,-]+( [0-9*/,-]+){4}$")]
    # A schedule changed in the Echoport UI is kept unless this is set.
    update_schedule: bool = False

    @model_validator(mode="after")
    def _paths(self) -> Self:
        paths = self.paths
        if not paths:
            raise ValueError("an echoport target needs a db_path or backup_files")
        if len({p.name for p in paths}) != len(paths):
            raise ValueError("echoport paths must have unique basenames")
        for path in paths:
            # A directory around another path (the database above all) copies it raw and restores it twice.
            outer = next((o for o in paths if o != path and path.is_relative_to(o)), None)
            if outer is not None:
                raise ValueError(f"echoport: {path} is inside {outer}")
        if self.db_path is not None:
            sidecars = {self.db_path.with_name(self.db_path.name + s) for s in ("-wal", "-shm", "-journal")}
            if sidecars & set(self.backup_files):
                raise ValueError("echoport: the database's -wal/-shm/-journal files come from the online backup")
        for path in paths:
            if path.name == "manifest.json":
                raise ValueError("echoport: manifest.json is the archive's own file")
            if not any(str(path).startswith(prefix) for prefix in ECHOPORT_PATH_PREFIXES):
                raise ValueError(f"echoport: {path} is outside {', '.join(ECHOPORT_PATH_PREFIXES)}")
        return self

    @property
    def paths(self) -> tuple[PurePosixPath, ...]:
        return ((self.db_path,) if self.db_path is not None else ()) + self.backup_files


class DjangoSiteConfig(BaseServiceConfig):
    service_name: ServiceName
    # systemd ``Description=<title> web application``.
    title: Label
    # The unit and the Traefik file; None: ``service_name``.
    unit: Annotated[str, Field(pattern=UNIT_PATTERN)] | None = None
    user: UnixUser
    group: UnixUser | None = None
    home: PurePosixPath
    site_path: PurePosixPath
    # Close the home, the site and its cache to every other user of the host (0750 instead of 0755).
    private_home: bool = False
    shell: Literal["/usr/bin/fish", "/bin/bash"] = "/bin/bash"
    # Debian packages the site needs on the host, installed first (no cache update).
    apt_packages: tuple[Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9.+-]+$")], ...] = ()
    # ``~/.config/fish/config.fish`` (venv on PATH, cd to the site) and the ``venv`` link.
    fish: bool = False
    source: SourceSpec
    app: AppSpec
    database: Annotated[SqliteDb | PostgresDb, Field(discriminator="kind")] = SqliteDb()
    media: LocalMedia = LocalMedia()
    env: EnvSpec = EnvSpec()
    steps: Steps = Steps()
    admin: Annotated[EnsureSuperuser | BootstrapSuperuser, Field(discriminator="kind")] | None = None
    workers: tuple[DbWorker, ...] = ()
    timers: tuple[ManageTimer, ...] = ()
    tasks_endpoint: TasksEndpoint | None = None
    repair_cache_ownership: bool = False
    frontend: NextStandalone | None = None
    route: Route
    checks: Checks = Checks()
    echoport: EchoportTarget | None = None
    restore_scrub: RestoreScrub | None = None
    # The systemd sandbox (ProtectSystem=strict and friends); "strict" also
    # makes the home read-only and adds the kernel and address-family limits.
    hardening: bool | Literal["strict"] = False

    @field_validator("database", mode="before")
    @classmethod
    def _database_kind(cls, value: Any) -> Any:
        # Existing SQLite SiteSpecs predate the discriminated union.
        return {"kind": "sqlite", **value} if isinstance(value, dict) else value

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        missing = [p for p in self.source.required_files if not (self.source.path / self.app.app_dir / p).exists()]
        if missing:
            raise ValueError(f"source.path is not a {self.service_name} checkout (missing {', '.join(missing)})")
        if isinstance(self.database, PostgresDb) and self.admin is not None:
            raise ValueError("PostgreSQL sites use management step groups for admin bootstrap")
        if self.route.noindex and f"{self.route_name}-noindex@file" not in self.route.extra_middlewares:
            raise ValueError("noindex middleware must be attached to the Wagtail route")
        if self.route.wagtail and self.frontend is not None:
            raise ValueError("Wagtail route does not support a frontend")
        if self.route.auth is not None and (self.checks.public or self.checks.csrf_path):
            raise ValueError("public checks run without credentials and cannot pass Basic Auth (route.auth)")
        if self.restore_scrub is not None:
            if not isinstance(self.database, PostgresDb):
                raise ValueError("restore_scrub requires a PostgreSQL database")
            if len(self.database.name) > 63 - len("_pre_restore"):
                raise ValueError("restore_scrub needs a database name of at most 51 characters")
        if self.tasks_endpoint is not None:
            if not isinstance(self.database, PostgresDb) or len(self.workers) != 1:
                raise ValueError("tasks_endpoint requires a PostgreSQL database and exactly one worker")
            if self.database.user != self.user:
                raise ValueError("tasks_endpoint logs in by peer: database.user must be the site's user")
        for group in self.steps.extra:
            if group.when == "first" and not group.marker:
                raise ValueError("first step groups require a stable marker")
            for step in group.steps:
                names = [entry.key for entry in step.stdin_env]
                if any(any(c in str(entry.value) for c in "\r\n\0") for entry in step.stdin_env):
                    raise ValueError("step stdin_env must contain single-line values")
                if len(names) != len(set(names)):
                    raise ValueError("step stdin_env repeats keys")
        if self.source.forbid_local_dependencies:
            project = tomllib.loads((self.source.path / self.app.app_dir / "pyproject.toml").read_text())
            sources = project.get("tool", {}).get("uv", {}).get("sources", {})
            for dependency, entries in sources.items():
                entries = entries if isinstance(entries, list) else [entries]
                if any(isinstance(entry, dict) and ("path" in entry or entry.get("workspace")) for entry in entries):
                    raise ValueError(f"source uses local dependency {dependency}")
        protected = (self.database, self.admin, self.env.secret_key, self.env.url_paths, self.env.admin_url)
        if any(ref.allow_empty for part in protected for ref in _secrets(part)):
            raise ValueError("database, auth and admin secret references must stay required")
        storage_keys = {
            "DJANGO_AWS_ACCESS_KEY_ID",
            "DJANGO_AWS_SECRET_ACCESS_KEY",
            "DJANGO_AWS_STORAGE_BUCKET_NAME",
            "CLOUDFRONT_DOMAIN",
        }
        if any(
            ref.allow_empty for entry in self.env.extra if entry.key in storage_keys for ref in _secrets(entry.value)
        ):
            raise ValueError("object storage secret references must stay required")
        units = self.service_units
        if len(units) != len(set(units)):
            raise ValueError("worker, timer, endpoint, frontend, restore and web units must differ")
        if any(w.unit in {"gunicorn", "next"} for w in self.workers):
            raise ValueError("worker launcher collides with a reserved launcher")
        uv_keys = [e.key for e in self.app.uv_env]
        if len(uv_keys) != len(set(uv_keys)) or any(k in {"HOME", "UV_PROJECT_ENVIRONMENT"} for k in uv_keys):
            raise ValueError("uv_env repeats or overrides a reserved key")
        if self.app.assert_python_version:
            pin = self.source.path / self.app.app_dir / ".python-version"
            if not self.app.python or not pin.is_file() or pin.read_text().strip() != self.app.python:
                raise ValueError("source .python-version must match app.python")
        if self.app.install_python and not re.fullmatch(r"3\.[0-9]{1,2}\.[0-9]{1,2}", self.app.python or ""):
            raise ValueError("install_python needs an exact app.python (3.X.Y)")
        if self.app.install_python and (
            any(e.key.startswith(("UV_", "XDG_")) and e.key != "UV_PYTHON_DOWNLOADS" for e in self.app.uv_env)
            or self.python_store.is_relative_to(self.site_path)
            or self.site_path.is_relative_to(self.python_store)
        ):
            # Install and sync must use uv's default store (no uv or XDG setting
            # may move it or uv's configuration), and the store must lie outside
            # the synced, possibly deleting, site tree.
            raise ValueError("install_python needs uv's default store outside site_path")
        keys = [entry.key for entry in self.env.extra]
        repeated = sorted(
            {
                k
                for k in keys
                if keys.count(k) > 1
                or k in (*BASE_ENV_KEYS, *(["DATABASE_URL"] if isinstance(self.database, PostgresDb) else []))
            }
        )
        if repeated:
            raise ValueError(f"env.extra repeats {', '.join(repeated)}")
        for key, value in self.env_entries_unresolved():
            problem = env_value_problem(value) if isinstance(value, str) else None
            if problem:
                raise ValueError(f"env value of {key} {problem}")
        markers = [g.marker for g in self.steps.extra if g.marker]
        markers += [f"{g.marker}-done" for g in self.steps.extra if g.when == "first" and g.marker]
        if len(markers) != len(set(markers)):
            raise ValueError("steps.extra markers must differ")
        reserved = [m for m in markers if m in RESERVED_MARKERS or m.startswith(".ops-deploy-restart-")]
        if reserved:
            raise ValueError(f"steps.extra markers {', '.join(reserved)} are the deploy's own files")
        if self.frontend is not None:
            self._frontend_consistent(self.frontend)
        return self

    def _frontend_consistent(self, front: NextStandalone) -> None:
        if front.unit == self.unit_name:
            raise ValueError("frontend.unit must differ from the site's unit")
        if front.port == self.app.port:
            raise ValueError("frontend.port must differ from app.port")
        needed = ["package.json", "package-lock.json"]
        if front.middleware_from:
            needed.append(f"{front.app_dir}/{front.middleware_from}")
        missing = [p for p in needed if not (self.source.path / p).is_file()]
        if missing:
            raise ValueError(f"source.path has no {', '.join(missing)} for the frontend")

    @field_validator("home", "site_path")
    @classmethod
    def _plain_paths(cls, value: PurePosixPath) -> PurePosixPath:
        return plain_path(value)

    @property
    def python_store(self) -> PurePosixPath:
        """The service user's managed-Python store (uv's default path), pinned for ``install_python``."""

        return self.home / ".local/share/uv/python"

    # -- derived names and paths ------------------------------------------

    @property
    def unit_name(self) -> str:
        return self.unit or self.service_name.replace("_", "-")

    @property
    def service_units(self) -> tuple[str, ...]:
        """Every ``.service`` unit the deploy writes, without the suffix."""

        restore = (self.restore_scrub_unit, self.restore_switch_unit, self.restore_switch_back_unit)
        return (
            self.unit_name,
            *([self.frontend.unit] if self.frontend else []),
            *(w.unit for w in self.workers),
            *(t.unit for t in self.timers),
            *([self.tasks_endpoint_unit] if self.tasks_endpoint else []),
            *(restore if self.restore_scrub else ()),
        )

    @property
    def group_name(self) -> str:
        return self.group or self.user

    @property
    def app_path(self) -> PurePosixPath:
        return self.site_path / self.app.app_dir if self.app.app_dir else self.site_path

    @property
    def venv_path(self) -> PurePosixPath:
        return self.app_path / ".venv"

    @property
    def venv_bin(self) -> PurePosixPath:
        return self.venv_path / "bin"

    @property
    def env_dir(self) -> PurePosixPath:
        env_dir = self.app.env_dir
        return self.app_path if env_dir is None else self.site_path / env_dir if env_dir else self.site_path

    @property
    def cache_dir(self) -> PurePosixPath:
        return self.env_dir / "cache"

    @property
    def env_path(self) -> PurePosixPath:
        return self.env_dir / ".env"

    @property
    def db_path(self) -> PurePosixPath:
        if not isinstance(self.database, SqliteDb):
            raise ValueError("PostgreSQL has no SQLite file")
        return self.database.path or self.app_path / "db.sqlite3"

    @property
    def media_root(self) -> PurePosixPath:
        return self.media.root or self.app_path / "media"

    @property
    def route_name(self) -> str:
        return self.route.name or self.unit_name

    @property
    def preload_path(self) -> PurePosixPath:
        """gunicorn's configuration (``app.preload``)."""

        return PurePosixPath("/etc/ops-deploy") / f"{self.unit_name}-gunicorn.py"

    @property
    def restore_scrub_unit(self) -> str:
        """The restore scrub's oneshot unit (``restore_scrub``)."""

        return f"{self.unit_name}-restore-scrub"

    @property
    def restore_switch_unit(self) -> str:
        """The oneshot that puts a restored database in place (``restore_scrub``)."""

        return f"{self.unit_name}-restore-switch"

    @property
    def restore_switch_back_unit(self) -> str:
        """The oneshot that returns the database the restore replaced."""

        return f"{self.unit_name}-restore-switch-back"

    @property
    def restore_scrub_sql_path(self) -> PurePosixPath:
        return PurePosixPath("/etc/ops-deploy") / f"{self.unit_name}-restore-scrub.sql"

    def restore_switch_sql_path(self, unit: str) -> PurePosixPath:
        return PurePosixPath("/etc/ops-deploy") / f"{unit}.sql"

    @property
    def tasks_endpoint_unit(self) -> str:
        return f"{self.unit_name}-tasks-endpoint"

    @staticmethod
    def timer_success_path(timer: ManageTimer) -> PurePosixPath:
        """Touched after every successful run of a ``frequent`` timer."""

        return (TIMER_STATE_DIR if timer.keep_success else PurePosixPath("/run")) / timer.unit / "last-success"

    def timer_script_path(self, timer: ManageTimer) -> PurePosixPath:
        return PurePosixPath("/etc/ops-deploy") / f"{timer.unit}.sh"

    @property
    def restore_scrub_script_path(self) -> PurePosixPath:
        return PurePosixPath("/etc/ops-deploy") / f"{self.unit_name}-restore-scrub.sh"

    @property
    def restore_migrate_script_path(self) -> PurePosixPath:
        return PurePosixPath("/etc/ops-deploy") / f"{self.unit_name}-restore-migrate.sh"

    @property
    def outside_dirs(self) -> tuple[PurePosixPath, ...]:
        """Directories outside the site the site writes to (database, media), the home included."""

        dirs = (
            *([self.db_path.parent] if isinstance(self.database, SqliteDb) else []),
            self.media_root,
            *([self.media.private_root] if self.media.private_root else []),
        )
        return tuple(dict.fromkeys(d for d in dirs if not d.is_relative_to(self.site_path)))

    @property
    def data_dirs(self) -> tuple[PurePosixPath, ...]:
        """:attr:`outside_dirs` but the home: created ``0750``."""

        return tuple(d for d in self.outside_dirs if d != self.home)

    @property
    def bootstrap_marker(self) -> PurePosixPath:
        admin = self.admin
        assert isinstance(admin, BootstrapSuperuser)
        return admin.marker or self.db_path.parent / ".bootstrap-admin-password-applied"

    @property
    def sync_excludes(self) -> tuple[str, ...]:
        """``source.excludes`` plus what the host writes inside the site, which no sync may touch.

        ``.env``, the cache, the collected static files, the SQLite database
        with everything SQLite keeps next to it (``-wal``, ``-shm``,
        ``-journal``: ``<db>*``), the media (private ones too), the bootstrap
        admin's marker, the launchers, the ``venv`` link, the frontend's
        ``node_modules`` (anywhere) and build output
        and the frontend's installed middleware and purged public
        directories, each anchored at the site root; plus ``.ruff_cache``
        directories at any depth. rsync neither overwrites
        nor deletes an excluded path.
        """

        host_files = [self.env_path, self.cache_dir, self.app_path / "staticfiles", self.media_root]
        if self.media.private_root:
            host_files.append(self.media.private_root)
        if isinstance(self.admin, BootstrapSuperuser):
            host_files.append(self.bootstrap_marker)
        host_files.append(self.site_path / "gunicorn.sh")
        host_files.extend(self.site_path / f"{w.unit}.sh" for w in self.workers)
        # Wagtail also creates this alias when the account does not use fish.
        host_files.append(self.app_path / "venv")
        front = self.frontend
        if front is not None:
            host_files.append(self.site_path / "next.sh")
            if front.middleware_from:
                host_files.append(self.site_path / front.app_dir / "middleware.ts")
        anchored = [f"/{p.relative_to(self.site_path)}" for p in host_files if p.is_relative_to(self.site_path)]
        if isinstance(self.database, SqliteDb) and self.db_path.is_relative_to(self.site_path):
            anchored.append(f"/{self.db_path.relative_to(self.site_path)}*")
        if front is not None:
            # Built on the host: the installed dependencies and the build output.
            anchored += ["node_modules", f"/{front.app_dir}/.next"]
            # Never shipped, so the purge does not fight the sync.
            anchored += [f"/{front.app_dir}/public/{name}/***" for name in front.purged_public_dirs]
        return tuple(dict.fromkeys((*self.source.excludes, ".ruff_cache", *anchored)))

    @property
    def allowed_hosts(self) -> str:
        return self.env.allowed_hosts or f"{self.route.fqdn},localhost"

    @property
    def required_secret_keys(self) -> tuple[str, ...]:  # type: ignore[override]
        """Every secret key the config refers to, in order of first use."""

        return tuple(dict.fromkeys(secret.secret for secret in _secrets(self) if not secret.allow_empty))

    @property
    def secret_refs(self) -> tuple[Secret, ...]:
        """Every :class:`Secret` in the config, with its own checks."""

        return tuple(dict.fromkeys(_secrets(self)))

    def env_entries_unresolved(self) -> list[tuple[str, EnvValue]]:
        """``.env`` in file order, secrets still as references."""

        entries: list[tuple[str, EnvValue]] = [
            ("DJANGO_SETTINGS_MODULE", self.app.settings_module),
            ("DJANGO_SECRET_KEY", self.env.secret_key),
        ]
        if self.env.admin_url is not None:
            entries.append(("DJANGO_ADMIN_URL", self.env.admin_url))
        entries += [
            ("DJANGO_ALLOWED_HOSTS", self.allowed_hosts),
            ("DJANGO_CACHE_LOCATION", str(self.cache_dir)),
        ]
        entries += [(entry.key, entry.value) for entry in self.env.extra]
        return entries


def _secrets(value: Any) -> Iterator[Secret]:
    if isinstance(value, Secret):
        yield value
    elif isinstance(value, BaseModel):
        for name in type(value).model_fields:
            yield from _secrets(getattr(value, name))
    elif isinstance(value, (tuple, list)):
        for item in value:
            yield from _secrets(item)


AppSpec.model_rebuild()
