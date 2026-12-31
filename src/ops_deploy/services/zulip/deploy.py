"""zulip: a team chat with topics, run natively under a user of its own.

Zulip's installer wants a machine of its own: it runs Puppet, which takes over nginx, Redis, supervisor and
PostgreSQL. This deploy uses neither. The release is unpacked unchanged, and its own files say which tools it
needs; everything around it is here:

- ``/home/zulip/deployments`` with a directory for each release, its virtualenv and its tools, and the links
  ``<version>``, ``current`` and ``last``;
- ``/etc/zulip`` with the settings and secrets, readable by root and zulip;
- ``zulip.target`` with the units of :mod:`.units`. Redis, memcached, RabbitMQ and nginx run as instances of
  Zulip's own on loopback, so the shared ones of the host stay as they are. Gunicorn takes the place of uWSGI;
- the database ``zulip`` in the PostgreSQL of the host, reached over the socket without a password, with the
  extension PGroonga for the search;
- attachments and avatars in two private S3 buckets;
- a Traefik route for the home network and the tailnet, and none for anybody else.

Another version is a new ``release_version`` and ``release_sha256``. ``zulip-release`` on the host builds it beside
the running one, dumps the database, migrates and switches; ``zulip-release back <version>`` is the way back.

The paths and the name of the user are fixed, because Zulip has them in its code.
"""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Sequence
from importlib.resources import files as files_of
from io import StringIO
from ipaddress import IPv4Address
from pathlib import PurePosixPath
from typing import Annotated, ClassVar, Self

from pydantic import Field, model_validator
from pyinfra import host
from pyinfra.api import DeployError, deploy
from pyinfra.api.operation import OperationMeta
from pyinfra.facts.deb import DebPackages
from pyinfra.facts.server import Command
from pyinfra.operations import files, server

from ops_deploy.base._packages import install_packages
from ops_deploy.core.config import BaseServiceConfig, ServiceName, UnixUser
from ops_deploy.core.secrets import SecretContent, SecretValues
from ops_deploy.core.templates import render
from ops_deploy.helpers import (
    TraefikRoute,
    http_check,
    mark_read_only,
    system_user,
    systemd_unit,
    traefik_route,
)
from ops_deploy.helpers.traefik import Hostname
from ops_deploy.infra._common import deb822_sources, sources_path
from ops_deploy.ops import secret_file
from ops_deploy.services.zulip.units import FIREWALL, INTERNAL_PORTS, REDIS_PORT, SERVICES, SOCKET, TASKS, TIMERS, UNITS

TEMPLATE_PACKAGE = "ops_deploy.services.zulip"
FILES = files_of(TEMPLATE_PACKAGE) / "files"
HOME = PurePosixPath("/home/zulip")
RELEASES = HOME / "deployments"
ETC = PurePosixPath("/etc/zulip")
LIB = PurePosixPath("/usr/local/lib/zulip-release")
RELEASE_SCRIPT = "/usr/local/sbin/zulip-release"
STATE = PurePosixPath("/var/lib/zulip-release")
MARKER = STATE / ".ops-deploy-pending"
GROONGA_KEYRING = "/usr/share/keyrings/groonga-archive-keyring.asc"
# Debian starts these as services of the host when the packages arrive. Zulip runs instances of its own.
MASKED_UNITS = {
    "rabbitmq-server.service": "rabbitmq-server",
    "memcached.service": "memcached",
    "epmd.service": "erlang-base",
    "epmd.socket": "erlang-base",
}
# To run the release and to build its virtualenv (scripts/lib/setup_venv.py of the release).
PACKAGES = (
    "build-essential",
    "ca-certificates",
    "crudini",
    "curl",
    "git",
    "hunspell-en-us",
    "libcrypt-dev",
    "libffi-dev",
    "libicu-dev",
    "libldap-common",
    "libldap2-dev",
    "libmagic1t64",
    "libpq-dev",
    "libsasl2-dev",
    "libssl-dev",
    "libvips-tools",
    "libvips42t64",
    "libxml2-dev",
    "libxmlsec1-dev",
    "libxslt1-dev",
    "libyaml-dev",
    "memcached",
    "nftables",
    "nginx",
    "pkg-config",
    "python3-dev",
    "rabbitmq-server",
    "rclone",
    "redis-server",
    "rsync",
    "xz-utils",
)
# Goes into files of ``name = value`` lines and into environment files, so nothing that needs quotes.
SECRET_VALUE = re.compile(r"[A-Za-z0-9_-]{16,}")

Bucket = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")]


class ZulipConfig(BaseServiceConfig):
    required_secret_keys: ClassVar[tuple[str, ...]] = (
        "s3_access_key",
        "s3_secret_key",
        "bootstrap_admin_password",
        "secret_key",
        "avatar_salt",
        "shared_secret",
        "rabbitmq_password",
        "redis_password",
        "camo_key",
        "zulip_org_key",
        "zulip_org_id",
    )

    service_name: ServiceName = "zulip"
    user: UnixUser = "zulip"
    site_path: PurePosixPath = RELEASES / "current"
    release_version: Annotated[str, Field(pattern=r"^[0-9]+\.[0-9]+$")]
    # Of zulip-server-<version>.tar.gz, from https://download.zulip.com/server/SHA256SUMS.txt.
    release_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    host: Hostname
    # The organisation: its name follows this setting, language and owner are only used to create it.
    organisation: Annotated[str, Field(pattern=r"^[^\n\"'\\]{1,40}$")]
    language: Annotated[str, Field(pattern=r"^[a-z]{2}(-[a-z]{2})?$")] = "en"
    admin_name: Annotated[str, Field(pattern=r"^[^\n\"'\\*`>@]{2,100}$")]
    admin_email: Annotated[str, Field(pattern=r"^[A-Za-z0-9._+-]+@[A-Za-z0-9.-]+$")]
    port: int = Field(ge=1024, le=65535)
    postgres_version: int = Field(ge=14)
    # Directly, not through a proxy that drops headers with an underscore: Zulip's metadata have them (docs).
    s3_endpoint: Annotated[str, Field(pattern=r"^https?://[a-z0-9.-]+(:[0-9]{1,5})?$")]
    s3_region: Annotated[str, Field(pattern=r"^[a-z0-9-]+$")] = "us-east-1"
    uploads_bucket: Bucket
    avatars_bucket: Bucket
    max_upload_mib: int = Field(default=100, ge=1, le=2000)
    # nginx resolves the S3 endpoint itself.
    resolver: IPv4Address = IPv4Address("127.0.0.1")
    # Sending to phones goes through Zulip's servers: only after somebody accepted their terms (docs).
    push_notifications: bool = False
    allowed_networks: tuple[str, ...] = Field(min_length=1)
    # Besides root (Traefik) and zulip, who may ask ``port`` on the host: the user of the monitoring, for ``/health``.
    health_users: tuple[UnixUser, ...] = ()
    # An address of this host inside ``allowed_networks``, for the check of the route.
    check_address: IPv4Address
    memory_max: Annotated[str, Field(pattern=r"^[0-9]+[MG]$")] = "6G"

    @model_validator(mode="after")
    def _fixed(self) -> Self:
        if (self.service_name, self.user, self.site_path) != ("zulip", "zulip", RELEASES / "current"):
            raise ValueError("Zulip has the user zulip and /home/zulip/deployments/current in its code")
        if self.uploads_bucket == self.avatars_bucket:
            raise ValueError("attachments and avatars need a bucket each")
        if self.port in INTERNAL_PORTS:
            raise ValueError("port is one that Zulip uses internally")
        if "nobody" in self.health_users:
            raise ValueError("nobody is the user that must not get to Zulip's ports; give the monitoring a user")
        return self

    @property
    def release_path(self) -> PurePosixPath:
        return RELEASES / self.release_version


def check_secrets(cfg: ZulipConfig, secrets: SecretValues) -> None:
    secrets.require(cfg.required_secret_keys)
    bad = [
        name
        for name in cfg.required_secret_keys
        if name != "s3_access_key" and not SECRET_VALUE.fullmatch(secrets[name])
    ]
    if bad or not re.fullmatch(r"[A-Za-z0-9_-]+", secrets["s3_access_key"]):
        raise ValueError(f"at least 16 letters, digits, _ or -: {', '.join(bad or ['s3_access_key'])}")


def _render(template: str, **context: object) -> str:
    return render(TEMPLATE_PACKAGE, template, **context)


def render_secrets(cfg: ZulipConfig, secrets: SecretValues) -> SecretContent:
    names = {"s3_access_key": "s3_key"}
    pairs = [(names.get(key, key), secrets[key]) for key in cfg.required_secret_keys]
    return SecretContent(_render("secrets.conf.j2", secrets=pairs))


def render_redis(secrets: SecretValues) -> SecretContent:
    return SecretContent(_render("redis.conf.j2", redis_port=REDIS_PORT, password=secrets["redis_password"]))


def render_avatars_env(cfg: ZulipConfig, secrets: SecretValues) -> SecretContent:
    prefix = "RCLONE_CONFIG_AVATARS"
    values = {
        f"{prefix}_TYPE": "s3",
        f"{prefix}_PROVIDER": "Other",
        f"{prefix}_ENDPOINT": cfg.s3_endpoint,
        f"{prefix}_REGION": cfg.s3_region,
        f"{prefix}_ACCESS_KEY_ID": secrets["s3_access_key"],
        f"{prefix}_SECRET_ACCESS_KEY": secrets["s3_secret_key"],
        "AVATARS_BUCKET": cfg.avatars_bucket,
    }
    return SecretContent("".join(f"{key}={value}\n" for key, value in values.items()))


def render_plain(cfg: ZulipConfig, health_uids: Sequence[int] = ()) -> dict[str, str]:
    """The configuration without secrets, by its path."""

    context = {"cfg": cfg, "redis_port": REDIS_PORT}
    return {
        f"{ETC}/zulip.conf": _render("zulip.conf.j2", **context),
        f"{ETC}/settings.py": _render("settings.py.j2", **context),
        f"{ETC}/rabbitmq.config": (FILES / "rabbitmq.config").read_text(),
        f"{ETC}/rabbitmq-plugins": "[].\n",
        f"{ETC}/firewall.nft": _render("firewall.nft.j2", cfg=cfg, health_uids=health_uids, ports=INTERNAL_PORTS),
        f"{ETC}/nginx/nginx.conf": _render("nginx.conf.j2", **context),
        **{
            f"{ETC}/nginx/{name}": (FILES / "nginx" / name).read_text()
            for name in (
                "uwsgi_params",
                "zulip-include/trusted-proto",
                "zulip-include/upstreams",
                "zulip-include/app.d/avatars.conf",
                "zulip-include/app.d/healthcheck.conf",
            )
        },
        **{f"{ETC}/tasks/{name}": f"COMMAND={command}\n" for name, (command, _) in TASKS.items()},
    }


def render_units(cfg: ZulipConfig) -> dict[str, str]:
    units = {f"{unit.name}.service": _render("service.j2", unit=unit) for unit in UNITS}
    for name, (command, schedule) in TASKS.items():
        units[f"zulip-{name}.timer"] = _render("timer.j2", name=name, command=command, schedule=schedule)
    units["zulip-web.socket"] = _render("web.socket.j2")
    units[FIREWALL] = _render("firewall.service.j2")
    wanted = " ".join((FIREWALL, *SERVICES, SOCKET, *TIMERS))
    units["zulip.target"] = (
        "# Managed by ops-deploy (zulip service), do not edit.\n"
        f"[Unit]\nDescription=Zulip\nWants={wanted}\nAfter=network-online.target\n\n"
        "[Install]\nWantedBy=multi-user.target\n"
    )
    return units


def render_slice(cfg: ZulipConfig) -> str:
    return (
        "# Managed by ops-deploy (zulip service), do not edit.\n"
        f"[Unit]\nDescription=Zulip\n\n[Slice]\nMemoryMax={cfg.memory_max}\nTasksMax=2000\n"
    )


def port_check(cfg: ZulipConfig) -> str:
    """Nothing but Zulip may listen on its ports. Unlike a bind error, this comes before the first change."""

    ports = " or ".join(f"sport = :{port}" for port in (cfg.port, *INTERNAL_PORTS))
    return (
        f"for pid in $(ss -Hltnp '( {ports} )' | grep -o 'pid=[0-9]*' | cut -d= -f2 | sort -u); do "
        'grep -q "^0::/zulip.slice/" "/proc/$pid/cgroup" || '
        '{ echo "a port of Zulip is in use by $(cat /proc/$pid/comm)" >&2; exit 1; }; done'
    )


def route_check(cfg: ZulipConfig) -> str:
    """Traefik answers with this version for the home network, and with its own 404 for any other address."""

    url = f"https://{cfg.host}/api/v1/server_settings"

    def ask(address: IPv4Address, expected: str) -> str:
        curl = shlex.join(["curl", "-sS", "--max-time", "10", "--resolve", f"{cfg.host}:443:{address}", url])
        # The file provider picks a new route up a moment after it was written.
        return (
            f"ok=; for i in $(seq 1 20); do answer=$({curl} 2>/dev/null || true); "
            f'case "$answer" in *{shlex.quote(expected)}*) ok=1; break ;; esac; sleep 1; done; '
            f'[ -n "$ok" ] || {{ echo "{address}: not the expected answer" >&2; exit 1; }}'
        )

    version = f'"zulip_version":"{cfg.release_version}"'
    return f"{ask(cfg.check_address, version)}; {ask(IPv4Address('127.0.0.1'), '404 page not found')}"


def firewall_check(cfg: ZulipConfig) -> str:
    """Another user of the host gets to none of the ports, not even with a port that has a listener."""

    ports = " ".join(str(port) for port in (cfg.port, *INTERNAL_PORTS))
    probe = f"for port in {ports}; do if (: < /dev/tcp/127.0.0.1/$port) 2>/dev/null; then echo $port; fi; done"
    return (
        f'open=$(runuser -u nobody -- bash -c {shlex.quote(probe)}) || {{ echo "cannot try the ports" >&2; exit 1; }}; '
        '[ -z "$open" ] || { echo "other users get to these ports of Zulip:" $open >&2; exit 1; }'
    )


def bootstrap_command(cfg: ZulipConfig) -> str:
    want = {
        "name": cfg.organisation,
        "language": cfg.language,
        "admin_name": cfg.admin_name,
        "admin_email": cfg.admin_email,
    }
    return shlex.join([RELEASE_SCRIPT, "bootstrap", json.dumps(want)])


def _fact(command: str) -> str:
    return str(host.get_fact(Command, command=f"{command} 2>/dev/null || true") or "").strip()


def _health_uids(cfg: ZulipConfig) -> list[int]:
    """As numbers: nft refuses the whole file for a name that is gone, and Zulip would not start any more."""

    uids = {user: _fact(f"id -u {user}") for user in cfg.health_users}
    if missing := [user for user, uid in uids.items() if not uid.isdigit()]:
        raise DeployError(f"health_users not on this host: {', '.join(missing)}")
    return [int(uid) for uid in uids.values()]


def _install_packages(cfg: ZulipConfig) -> None:
    installed = host.get_fact(DebPackages) or {}
    for unit, package in MASKED_UNITS.items():
        # A package that is there already belongs to somebody else, who may want its service.
        if package not in installed:
            files.link(name=f"Mask {unit}", path=f"/etc/systemd/system/{unit}", target="/dev/null")
    install_packages(PACKAGES, what="zulip")

    pgroonga = f"postgresql-{cfg.postgres_version}-pgdg-pgroonga"
    codename = _fact('. /etc/os-release && echo "$VERSION_CODENAME"')
    sources = deb822_sources(
        name="groonga",
        uris="https://packages.groonga.org/ubuntu/",
        suites=(codename,),
        components=("universe",),
        signed_by=GROONGA_KEYRING,
    )
    preferences = (
        "# Managed by ops-deploy (zulip service): only PGroonga, Groonga and their libraries come from there.\n"
        "Package: *\nPin: origin packages.groonga.org\nPin-Priority: -1\n\n"
        f"Package: {pgroonga} libgroonga0 libarrow* libparquet*\nPin: origin packages.groonga.org\nPin-Priority: 500\n"
    )
    for path, text in (
        (GROONGA_KEYRING, (FILES / "groonga-archive-keyring.asc").read_text()),
        ("/etc/apt/preferences.d/groonga", preferences),
        (sources_path("groonga"), sources),
    ):
        files.put(name=f"Write {path}", src=StringIO(text), dest=path, user="root", group="root", mode="0644")
    if pgroonga not in installed:
        install_packages([pgroonga], what="zulip")
    if pgroonga not in _fact("apt-mark showhold").split():
        # A newer library with the old extension in the database can crash PostgreSQL. So its update is a step of
        # its own (docs/services/zulip.md), not one of the nightly ones.
        server.shell(name=f"Hold {pgroonga}", commands=[f"apt-mark hold {pgroonga} libgroonga0"])


def _write(path: str, text: str, *, group: str = "root", mode: str = "0644") -> OperationMeta:
    return files.put(name=f"Write {path}", src=StringIO(text), dest=path, user="root", group=group, mode=mode)


@deploy("Deploy zulip service")
def deploy_zulip(cfg: ZulipConfig, secrets: SecretValues) -> None:
    check_secrets(cfg, secrets)
    if not _fact(
        f"runuser -u postgres -- psql -XAtqc 'show server_version' -d postgres | grep '^{cfg.postgres_version}[.]'"
    ):
        raise DeployError(f"PostgreSQL {cfg.postgres_version} has to run on this host")
    health_uids = _health_uids(cfg)
    mark_read_only(server.shell(name="Port preflight", commands=[f"sh -c {shlex.quote(port_check(cfg))}"]))

    ready = _fact(f"cat {cfg.release_path}/.ops-deploy/ready") == cfg.release_sha256
    running = _fact(f"readlink {RELEASES}/current") == str(cfg.release_path)
    unfinished = _fact(f"test -e {MARKER} -o -e {STATE}/switching && echo pending") == "pending"
    organisation = _fact(
        "runuser -u zulip -- psql -XAtq -d zulip -c "
        + shlex.quote(
            "select r.name from zerver_realm r where r.string_id = '' and exists "
            "(select from zerver_userprofile u where u.realm_id = r.id and not u.is_bot)"
        )
    )
    watched: list[OperationMeta] = []
    files.directory(name=f"Ensure {STATE}", path=str(STATE), user="root", group="root", mode="0700")
    pending = server.shell(
        name="Mark the rollout pending",
        commands=[f"touch {MARKER}"],
        _if=lambda: unfinished or not (ready and running) or any(meta.will_change for meta in watched),
    )

    _install_packages(cfg)
    system_user("zulip", home=HOME, directories=[RELEASES, *(HOME / name for name in ("prod-static", "local-static"))])
    for path in ("/var/lib/zulip", "/srv/zulip-locks"):
        files.directory(name=f"Ensure {path}", path=path, user="zulip", group="zulip", mode="0755")
    for path in (
        f"{HOME}/cache",
        f"{HOME}/rabbitmq",
        "/var/log/zulip",
        "/var/log/zulip/nginx",
        "/var/log/zulip/rabbitmq",
    ):
        files.directory(name=f"Ensure {path}", path=path, user="zulip", group="zulip", mode="0750")
    for directory in (ETC, ETC / "tasks", ETC / "nginx/zulip-include/app.d"):
        files.directory(name=f"Ensure {directory}", path=str(directory), user="root", group="zulip", mode="0750")
    files.directory(name=f"Ensure {LIB}", path=str(LIB), user="root", group="root", mode="0755")

    for name in ("database.sql", "tool-pin.py", "bootstrap.py", "invite.py"):
        _write(f"{LIB}/{name}", (FILES / name).read_text())
    _write(RELEASE_SCRIPT, (FILES / "zulip-release.sh").read_text(), mode="0755")
    # Zulip's stop words. PostgreSQL reads them when the first migration creates the search configuration.
    _write(
        f"/usr/share/postgresql/{cfg.postgres_version}/tsearch_data/zulip_english.stop",
        (FILES / "zulip_english.stop").read_text(),
    )
    _write("/etc/logrotate.d/zulip", _render("logrotate.j2"))
    tmpfiles = _write("/etc/tmpfiles.d/zulip.conf", "d /run/zulip 0700 zulip zulip\n")
    server.shell(
        name="Create /run/zulip",
        commands=["systemd-tmpfiles --create zulip.conf"],
        _if=lambda: unfinished or tmpfiles.did_change(),
    )

    watched.append(_write(f"{LIB}/gunicorn-requirements.txt", (FILES / "gunicorn-requirements.txt").read_text()))
    watched.append(_write(f"{LIB}/rabbitmq-user.sh", (FILES / "rabbitmq-user.sh").read_text(), mode="0755"))
    watched += [_write(path, text, group="zulip", mode="0640") for path, text in render_plain(cfg, health_uids).items()]
    for target, content in (
        (ETC / "zulip-secrets.conf", render_secrets(cfg, secrets)),
        (ETC / "redis.conf", render_redis(secrets)),
        (ETC / "avatars.env", render_avatars_env(cfg, secrets)),
    ):
        watched.append(
            secret_file(name=f"Write {target}", path=target, content=content, user="root", group="zulip", mode="0640")
        )
    units = [
        _write("/etc/systemd/system/zulip.slice", render_slice(cfg)),
        *(systemd_unit(name, text) for name, text in render_units(cfg).items()),
    ]
    watched += units
    server.shell(
        name="Reload systemd and enable zulip.target",
        commands=["systemctl daemon-reload", "systemctl enable zulip.target"],
        _if=lambda: unfinished or any(meta.did_change() for meta in units),
    )

    if not ready:
        server.shell(
            name=f"Build Zulip {cfg.release_version}",
            commands=[f"{RELEASE_SCRIPT} prepare {cfg.release_version} {cfg.release_sha256}"],
        )
    if not (running and ready) or _fact(f"test -e {STATE}/switching && echo yes"):
        server.shell(
            name=f"Migrate to Zulip {cfg.release_version} and start it",
            commands=[f"{RELEASE_SCRIPT} switch {cfg.release_version}"],
        )
    else:
        server.shell(
            name="Restart Zulip",
            commands=[f"{RELEASE_SCRIPT} refresh", "systemctl restart zulip.target", "systemctl start zulip.target"],
            _if=lambda: unfinished or any(meta.did_change() for meta in watched),
        )
    if not _fact("nft list table inet zulip"):
        server.shell(name="Load the firewall of Zulip", commands=[f"nft -f {ETC}/firewall.nft"])
    http_check(f"http://127.0.0.1:{cfg.port}/health", retries=60, delay=2)
    mark_read_only(
        server.shell(
            name="Check that no other user gets to Zulip's ports",
            commands=[f"sh -c {shlex.quote(firewall_check(cfg))}"],
        )
    )
    if organisation != cfg.organisation:
        server.shell(name=f"Set up the organisation {cfg.organisation}", commands=[bootstrap_command(cfg)])

    traefik_route(
        TraefikRoute(
            name="zulip",
            title="Zulip",
            host=cfg.host,
            app_port=cfg.port,
            internal_ip_ranges=cfg.allowed_networks,
            internal_only=True,
        ),
        restart="none",
    )
    mark_read_only(
        server.shell(
            name="Check the route: this version at home, nothing for others",
            commands=[f"sh -c {shlex.quote(route_check(cfg))}"],
        )
    )
    server.shell(
        name="Clear the pending rollout",
        commands=[f"rm -f {MARKER}"],
        _if=lambda: unfinished or pending.did_change(),
    )
