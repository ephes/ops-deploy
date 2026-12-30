"""Set up, update, suspend and remove one site: pyinfra operations on the host itself (``@local``).

The nested deploys ``account``, ``database``, ``service`` and ``address`` are
the steps a customer sees; each may run again at any time.
"""

from __future__ import annotations

import hashlib
import hmac
import shlex
from io import StringIO
from pathlib import Path, PurePosixPath

from pyinfra.api import deploy
from pyinfra.operations import files, server

from ops_deploy.core.secrets import SecretContent
from ops_deploy.core.templates import render
from ops_deploy.helpers import http_check, service_rollout, system_user, systemd_unit
from ops_deploy.helpers.systemd import UNIT_DIR
from ops_deploy.helpers.traefik import DYNAMIC_DIR
from ops_deploy.ops import secret_file
from ops_deploy.services._traefik_routes import route_absent, route_swap
from ops_deploy.services.cast_tenants import shared
from ops_deploy.services.cast_tenants.config import HostSettings, Tenant
from ops_deploy.services.django_site.django import stdin_env
from ops_deploy.services.mediahelm.deploy import SITE_ID

PACKAGE = "ops_deploy.services.cast_tenants"
ETC = PurePosixPath("/etc/cast-tenants")
SRV = PurePosixPath("/srv/cast-tenants")
RELEASES = SRV / "releases"
# Whole sites as one file each, below the name of the site. No backup has them.
PACKAGES = SRV / "packages"
TOOLS = SRV / "tools"
PYTHON_STORE = SRV / "python"
EDITOR = "editor"
# Below ETC: the key that all sites share.
VOXHELM_TOKEN_FILE = "voxhelm-token"
# And the secret from which the key of each site for Mediahelm follows. No site may read it.
MEDIAHELM_SECRET_FILE = "mediahelm-site-secret"
FORGET_CONVERSIONS = Path(__file__).parent / "files" / "forget_conversions.py"
# For a suspended site ``files/busy.py`` answers with a notice; the words are part of it.
NOTICE_PATH = "/suspended"
NOTICE_WORDS = "This podcast is currently unavailable."


def home(tenant: Tenant) -> PurePosixPath:
    return SRV / "sites" / tenant.slug


def env_path(tenant: Tenant) -> PurePosixPath:
    return ETC / "tenants" / f"{tenant.slug}.env"


def route_path(tenant: Tenant) -> PurePosixPath:
    return DYNAMIC_DIR / f"{tenant.unit}.yml"


def release_dir(settings: HostSettings) -> PurePosixPath:
    return RELEASES / settings.release


def unit_properties(tenant: Tenant, settings: HostSettings) -> tuple[tuple[str, str], ...]:
    """What the site's service and its import share: account, environment, limits and sandbox."""

    return (
        ("User", tenant.user),
        ("Group", tenant.user),
        ("WorkingDirectory", str(release_dir(settings))),
        ("EnvironmentFile", str(env_path(tenant))),
        ("UMask", "0077"),
        ("MemoryMax", settings.memory_max),
        ("MemorySwapMax", "0"),
        ("TasksMax", "128"),
        ("NoNewPrivileges", "yes"),
        ("PrivateTmp", "yes"),
        ("PrivateDevices", "yes"),
        # Command lines of other accounts may hold a private feed address.
        ("ProtectProc", "invisible"),
        ("ProtectSystem", "strict"),
        ("ProtectHome", "yes"),
        ("ReadWritePaths", str(home(tenant))),
        ("ProtectKernelTunables", "yes"),
        ("ProtectKernelModules", "yes"),
        ("ProtectControlGroups", "yes"),
        ("RestrictAddressFamilies", "AF_INET AF_INET6 AF_UNIX"),
        # No site can take the port of another one that has not started yet, and get its visitors.
        ("SocketBindDeny", "any"),
        ("SocketBindAllow", f"ipv4:tcp:{tenant.port}"),
        ("LockPersonality", "yes"),
        ("RestrictRealtime", "yes"),
    )


def voxhelm_env(tenant: Tenant, settings: HostSettings, token: str) -> dict[str, str]:
    """With these the CMS has its button for transcripts. A copy to look at gets none."""

    voxhelm = settings.voxhelm
    if voxhelm is None or not token or tenant.check_copy:
        return {}
    return {
        "CAST_VOXHELM_API_BASE": voxhelm.api_base,
        "CAST_VOXHELM_API_KEY": token,
        "CAST_VOXHELM_MODEL": voxhelm.model,
        "CAST_VOXHELM_PRIORITY": voxhelm.priority,
        "TRANSCRIPTS_PER_DAY": str(voxhelm.transcripts_per_day),
        "TRANSCRIPT_HOURS_PER_DAY": str(voxhelm.hours_per_day),
    }


def mediahelm_env(settings: HostSettings, secret: str, site_id: str) -> dict[str, str]:
    """With these the site has its photos and videos converted.

    Its key follows from its number, so it changes with it. Without a number there is none: Mediahelm refuses anything
    else, and all such sites would be the same one.
    """

    if settings.mediahelm is None or not secret or not SITE_ID.fullmatch(site_id):
        return {}
    name = f"{settings.mediahelm.group}.{site_id}"
    signature = hmac.new(secret.encode(), name.encode(), hashlib.sha256).hexdigest()
    return {
        "CAST_MEDIAHELM_API_BASE": settings.mediahelm.api_base,
        "CAST_MEDIAHELM_API_KEY": f"{name}.{signature}",
    }


def render_env(
    tenant: Tenant,
    settings: HostSettings,
    secret_key: str,
    voxhelm_token: str = "",
    site_id: str = "",
    mediahelm_secret: str = "",
) -> SecretContent:
    """Read by systemd and by ``sh``: every value is plain, none needs quotes."""

    return stdin_env(
        {
            # Without it the site takes every login link that is for its address.
            **({"PDCST_SITE_ID": site_id} if site_id else {}),
            "SITE_URL": tenant.url(settings),
            "DJANGO_SECRET_KEY": secret_key,
            "DATA_DIR": str(home(tenant)),
            "DJANGO_LANGUAGE_CODE": tenant.language,
            "DJANGO_TIME_ZONE": tenant.time_zone,
            "DJANGO_READ_DOT_ENV_FILE": "false",
            "PDCST_LOGIN_PUBLIC_KEY": settings.login_public_key,
            "ACCOUNT_URL": settings.account_url,
            "PYTHONDONTWRITEBYTECODE": "1",
            **voxhelm_env(tenant, settings, voxhelm_token),
            **mediahelm_env(settings, mediahelm_secret, site_id),
        }
    )


def render_unit(tenant: Tenant, settings: HostSettings) -> str:
    return render(
        PACKAGE,
        "tenant.service.j2",
        tenant=tenant,
        settings=settings,
        release=release_dir(settings),
        properties=unit_properties(tenant, settings),
    )


def render_route(tenant: Tenant, settings: HostSettings) -> str:
    return render(PACKAGE, "tenant.traefik.yml.j2", tenant=tenant, settings=settings)


def manage_command(tenant: Tenant, settings: HostSettings, *arguments: str) -> str:
    """``manage.py`` as the site's account with the site's environment."""

    env = shlex.quote(str(env_path(tenant)))
    script = f"set -a; . {env}; set +a; umask 077; exec .venv/bin/python manage.py {shlex.join(arguments)}"
    clean = ["env", "-i", "PATH=/usr/local/bin:/usr/bin:/bin", f"HOME={home(tenant)}", "LANG=C.UTF-8"]
    command = shlex.join(["runuser", "-u", tenant.user, "--", *clean, "sh", "-c", script])
    return f"cd {shlex.quote(str(release_dir(settings)))} && {command}"


def _stop_conversions(tenant: Tenant) -> str:
    """Nothing starts them again while the caller has the lock of the host; what is left goes on later."""

    return f"systemctl stop {tenant.conversions_unit}.service 2>/dev/null || true"


@deploy("account")
def _site_account(tenant: Tenant, env: SecretContent) -> None:
    # First: they have the old settings, and the database may be migrated next.
    server.shell(name="Stop the conversions", commands=[_stop_conversions(tenant)])
    system_user(tenant.user, home=home(tenant), shell="/usr/sbin/nologin", mode="0700")
    secret_file(
        name="Write the settings", path=env_path(tenant), content=env, user="root", group=tenant.user, mode="0640"
    )


@deploy("database")
def _site_database(tenant: Tenant, settings: HostSettings) -> None:
    server.shell(name="Migrate", commands=[manage_command(tenant, settings, "migrate", "--noinput")])
    setup = (f"--title={tenant.title}", f"--theme={tenant.theme}", f"--username={EDITOR}", f"--email={tenant.email}")
    server.shell(
        name="Create the podcast and the account", commands=[manage_command(tenant, settings, "setup_instance", *setup)]
    )


def _drop_unit(tenant: Tenant) -> list[str]:
    unit, path = f"{tenant.unit}.service", UNIT_DIR / f"{tenant.unit}.service"
    return [
        f"if test -e {path}; then systemctl disable --now {unit} && rm -f {path} && systemctl daemon-reload; fi",
        f"systemctl reset-failed {unit} 2>/dev/null || true",
    ]


@deploy("service")
def _site_service(tenant: Tenant, settings: HostSettings) -> None:
    if tenant.shared:
        record = shared.record_path(tenant, settings.release)
        files.directory(
            name="Ensure the directory of the parent process",
            path=str(record.parent),
            user="root",
            group="root",
            mode="0700",
        )
        # It gets warm while the site still runs elsewhere.
        server.shell(name="Start the parent process", commands=[shared.start(settings.release)])
        # Its port has to be free before the parent opens it.
        server.shell(name="Remove the service of its own", commands=_drop_unit(tenant))
        files.put(
            name="Write the record for the parent process",
            src=StringIO(shared.record(tenant, data=home(tenant), env=env_path(tenant))),
            dest=str(record),
            user="root",
            group="root",
            mode="0600",
        )
        # First the new parent, then the old one goes: both may hold the port, so no visitor is turned away.
        server.shell(name="Hand it to the parent process", commands=shared.join(tenant, settings.release))
        server.shell(name="Leave the parents before", commands=[shared.leave(tenant, but=settings.release)])
    else:
        server.shell(name="Leave the parent process", commands=[shared.leave(tenant)])
        unit = systemd_unit(tenant.unit, render_unit(tenant, settings))
        # Anything the process reads may have changed since the last complete setup.
        service_rollout(tenant.unit, units=[unit], always_restart=tenant.applied != settings.digest)
        # An enabled unit keeps its old place in the boot when only the file changes.
        old = UNIT_DIR / f"multi-user.target.wants/{tenant.unit}.service"
        server.shell(
            name="Put it in its place after a boot",
            commands=[f"if test -L {old}; then systemctl reenable --quiet {tenant.unit}; fi"],
        )
    http_check(
        f"http://127.0.0.1:{tenant.port}/health/", host_header=tenant.host(settings), retries=60, name="Wait for it"
    )


@deploy("address")
def _site_address(tenant: Tenant, settings: HostSettings) -> None:
    route_swap(name="Write the route", src=render_route(tenant, settings), dest=str(route_path(tenant)))
    # From outside, with a valid certificate: Traefik orders it when the route appears.
    http_check(f"{tenant.url(settings)}/health/", retries=60, delay=2, name="Open it over HTTPS")


@deploy("address")
def _site_notice(tenant: Tenant, settings: HostSettings) -> None:
    route_swap(name="Write the route", src=render_route(tenant, settings), dest=str(route_path(tenant)))


@deploy("Set up")
def set_up(tenant: Tenant, settings: HostSettings, env: SecretContent) -> None:
    _site_account(tenant=tenant, env=env)
    _site_database(tenant=tenant, settings=settings)
    _site_service(tenant=tenant, settings=settings)
    _site_address(tenant=tenant, settings=settings)


@deploy("Set up")
def set_up_unopened(tenant: Tenant, settings: HostSettings, env: SecretContent) -> None:
    """Account and database, but no process and no address: a package comes first."""

    _site_account(tenant=tenant, env=env)
    _site_database(tenant=tenant, settings=settings)


@deploy("Set up")
def set_up_account(tenant: Tenant, env: SecretContent) -> None:
    """Only the account and its settings, for a restore that puts the data in between."""

    _site_account(tenant=tenant, env=env)


@deploy("access")
def _close_to_former_guests(tenant: Tenant, settings: HostSettings, options: tuple[str, ...]) -> None:
    command = manage_command(tenant, settings, "close_restored_site", *options)
    server.shell(name="Forget who was let in", commands=[command])
    command = manage_command(tenant, settings, "switch_off_restored_accounts")
    server.shell(name="Switch off the accounts but the owner's", commands=[command])


@deploy("conversions")
def _forget_conversions(tenant: Tenant, settings: HostSettings) -> None:
    """The orders in the copy are those of the site at that time, whose files Mediahelm has or had."""

    command = ["runuser", "-u", tenant.user, "--", "env", "-i", "LANG=C.UTF-8"]
    command += [f"{release_dir(settings)}/.venv/bin/python", "-I", "-c", FORGET_CONVERSIONS.read_text()]
    # From a directory that the account may enter.
    script = f"cd / && {shlex.join([*command, f'{home(tenant)}/db.sqlite3'])}"
    server.shell(name="Forget what was ordered from Mediahelm", commands=[script])


@deploy("Close after a restore")
def close_restored(tenant: Tenant, settings: HostSettings, env: SecretContent, options: tuple[str, ...]) -> None:
    """The database of a copy for the installed release, without the guests and editors of that time. Starts nothing.

    ``options``: of ``close_restored_site``.
    """

    _site_account(tenant=tenant, env=env)
    _site_database(tenant=tenant, settings=settings)
    _forget_conversions(tenant=tenant, settings=settings)
    _close_to_former_guests(tenant=tenant, settings=settings, options=options)


@deploy("Withdraw")
def withdraw_route(tenant: Tenant) -> None:
    route_absent(name="Remove the route", path=str(route_path(tenant)))


@deploy("address")
def _drop_site_address(tenant: Tenant) -> None:
    route_absent(name="Remove the route", path=str(route_path(tenant)))


@deploy("service")
def _drop_site_service(tenant: Tenant) -> None:
    server.shell(
        name="Stop and remove the service",
        commands=[
            f"systemctl stop {tenant.import_unit}.service 2>/dev/null || true",
            _stop_conversions(tenant),
            shared.leave(tenant),
            *_drop_unit(tenant),
        ],
    )


@deploy("address")
def _notice_shown(tenant: Tenant, settings: HostSettings) -> None:
    # Not only the status: a site that does not answer has a 503, too.
    probe = f"curl -sS --max-time 5 {tenant.url(settings)}/ | grep -qF {shlex.quote(NOTICE_WORDS)}"
    server.shell(name="Open it over HTTPS", commands=[probe], _retries=60, _retry_delay=2)


def _close_site(tenant: Tenant, settings: HostSettings) -> None:
    if not tenant.suspended:
        raise ValueError("only suspended sites are closed")
    _site_notice(tenant=tenant, settings=settings)
    _drop_site_service(tenant=tenant)


@deploy("Suspend")
def close_site(tenant: Tenant, settings: HostSettings) -> None:
    """The notice instead of the site, and no process of it. Account, files, key and certificate stay."""

    _close_site(tenant, settings)
    # Last: whatever the way from outside looks like, the site itself is off.
    _notice_shown(tenant=tenant, settings=settings)


@deploy("Keep suspended")
def keep_closed(tenant: Tenant, settings: HostSettings, env: SecretContent) -> None:
    """A suspended site with the installed release and settings: like :func:`set_up`, but it stays closed."""

    _close_site(tenant, settings)
    _site_account(tenant=tenant, env=env)
    _site_database(tenant=tenant, settings=settings)
    _notice_shown(tenant=tenant, settings=settings)


@deploy("data")
def _drop_site_data(tenant: Tenant) -> None:
    user, where = tenant.user, shlex.quote(str(home(tenant)))
    # userdel refuses while a process of the account is left; nothing is deleted then.
    server.shell(
        name="Remove the account and its files",
        commands=[
            f"if id -u {user} >/dev/null 2>&1; then userdel {user}; fi",
            f"if getent group {user} >/dev/null; then groupdel {user}; fi",
            f"rm -rf --one-file-system -- {where} {shlex.quote(str(PACKAGES / tenant.slug))}",
            f"rm -f -- {shlex.quote(str(env_path(tenant)))}",
        ],
    )


@deploy("Remove")
def take_down(tenant: Tenant) -> None:
    if not tenant.test:
        raise ValueError("only test sites may be removed")
    if tenant.suspended and not tenant.check_copy:
        raise ValueError("a suspended site is kept")
    _drop_site_address(tenant=tenant)
    _drop_site_service(tenant=tenant)
    _drop_site_data(tenant=tenant)
