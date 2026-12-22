"""livekit: the LiveKit SFU and its Egress on compose_app, plus the role's own Traefik route.

Port of the ``livekit_deploy`` Ansible role. :meth:`LivekitConfig.compose_app`
maps the role's inputs onto a :class:`~ops_deploy.services.compose_app.ComposeAppConfig`
(the same project, container names, host networking, ``SYS_ADMIN`` and 1 GiB
``/dev/shm`` for Egress's Chrome, the two config files as bind mounts), so a
run decides from the applied stamp and read-only probes like every Compose
app: a converged host gets no mutating operation, and no container is
recreated or restarted unless its inputs changed.

The route is not compose_app's (that one fronts a published loopback port; both
services use the host network): :func:`render_route` writes the role's
template byte for byte, one public router with the forwarded-header
middleware, and Traefik's file provider picks it up (no restart).

Redis and the S3 bucket are external services on the host; this deploy only
points the config files at them.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Callable
from io import StringIO
from pathlib import PurePath, PurePosixPath
from typing import Annotated, Any, Self, cast

from pydantic import Field, ValidationInfo, field_validator, model_validator
from pyinfra.api import DeployError, deploy
from pyinfra.operations import files, server

from ops_deploy.base._common import output, require_linux
from ops_deploy.core.config import BaseServiceConfig, ServiceName, UnixUser
from ops_deploy.core.secrets import SecretValues
from ops_deploy.core.templates import render
from ops_deploy.helpers import TraefikRoute, traefik_route
from ops_deploy.helpers.container_ca import require_container_ca_stores
from ops_deploy.helpers.traefik import Hostname
from ops_deploy.services.compose_app import (
    Bind,
    Checks,
    ComposeAppConfig,
    ComposeService,
    ConfigFile,
    Directory,
    EnvEntry,
    HttpCheck,
    RequiredPath,
    Secret,
    SecretKeyed,
    SecretMapping,
    deploy_compose_app,
)
from ops_deploy.services.compose_app.config import ComposeProject, ImageRef, PlainPath

TEMPLATE_PACKAGE = "ops_deploy.services.livekit"
ROUTE_NAME = "livekit"
SERVER = "livekit-server"
EGRESS = "livekit-egress"
# Where each container reads its config (the role's mount targets).
SERVER_CONFIG = PurePosixPath("/etc/livekit/livekit.yaml")
EGRESS_CONFIG = PurePosixPath("/etc/egress.yaml")
# With TURN the media range is reserved: the kernel then hands none of its ports
# to another program's unbound socket (a relay may reach every port in the range).
RESERVED_PORTS_KEY = "net.ipv4.ip_local_reserved_ports"
RESERVED_PORTS_RUNNING = "/proc/sys/net/ipv4/ip_local_reserved_ports"
RESERVED_PORTS_PATH = "/etc/sysctl.d/60-livekit-reserved-ports.conf"
RESERVED_PORTS_HEADER = "# Managed by ops-deploy livekit; local changes are overwritten.\n"
SS = "/usr/bin/ss"
# TURN needs v1.13.10+: older servers allow TCP relays and relays to any port of the host.
MIN_TURN_VERSION = (1, 13, 10)
_SERVER_TAG = re.compile(r":v?(?P<major>[0-9]+)\.(?P<minor>[0-9]+)\.(?P<patch>[0-9]+)@sha256:")

# One line in double quotes in YAML: no quotes, backslashes, ``$`` or whitespace.
Url = Annotated[str, Field(pattern=r"^https?://[^\s\"'\\$`]+$")]
Endpoint = Annotated[str, Field(pattern=r"^[A-Za-z0-9.-]+:[0-9]{1,5}$")]
Bucket = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")]
Port = Annotated[int, Field(ge=1, le=65535)]


class LivekitConfig(BaseServiceConfig):
    """The role's inputs. Images are digest-pinned; secrets come from ``secrets``.

    ``traefik_host`` ``None`` writes no route (the role's
    ``livekit_traefik_enabled: false``; an existing route file is left alone).
    """

    service_name: ServiceName = "livekit"
    # The containers run as root (the server) and as the image's ``egress`` user.
    user: UnixUser = "root"
    site_path: PlainPath = PurePosixPath("/opt/livekit")
    config_dir: PlainPath = PurePosixPath("/etc/livekit")
    project: ComposeProject = "livekit"
    title: Annotated[str, Field(pattern=r"^[A-Za-z0-9 ]{1,60}$")] = "LiveKit Stack"
    server_image: ImageRef
    egress_image: ImageRef
    http_port: Port = 7880
    rtc_tcp_port: Port = 7881
    rtc_port_range_start: Port = 50000
    rtc_port_range_end: Port = 50100
    # The LAN address written to ``rtc.node_ip`` (the ICE candidate clients receive).
    node_ip: str
    webhook_url: Url
    redis_address: Endpoint = "127.0.0.1:6379"
    s3_endpoint: Url = "http://127.0.0.1:9001"
    s3_bucket: Bucket = "recorder"
    traefik_host: Hostname | None
    # With ranges, the HTTP route answers only these clients (browsers then reach
    # the signalling through another route, e.g. the recorder's ``/rtc``).
    traefik_internal_ip_ranges: tuple[str, ...] | None = None
    # LiveKit's embedded TURN over TLS on 443 for clients that cannot reach the
    # media ports. With ``external_tls`` LiveKit listens for plain TCP on
    # ``turn_tls_port`` and hands clients ``turns:<turn_domain>:443``; the route
    # file gets a TCP router that terminates TLS for the name (a certificate in
    # Traefik's store must cover it) and forwards to that port with a PROXY
    # protocol v2 header (LiveKit's ``proxy_protocol``, trusted from loopback),
    # so TURN sees the client's address, not Traefik's. Relays may reach
    # ``node_ip`` only (the SFU's candidate); every other peer is denied.
    # Needs livekit-server v1.13.10 or newer (TCP relays refused, relays to
    # this host confined to the media ports). ``None`` leaves TURN off.
    turn_domain: Hostname | None = None
    turn_tls_port: Port = 5349
    # The overlap of a key rotation: the server also accepts the pair
    # ``previous_api_key``/``previous_api_secret``. Egress and the webhook
    # signature already use ``api_key``.
    accept_previous_key: bool = False
    # Optional prepared per-container CA stores, retaining pinned application images.
    ca_store_root: PlainPath | None = None
    egress_chrome_policy_path: PlainPath | None = None
    # Seconds the HTTP check waits for the server after a run that applied.
    healthcheck_timeout: int = Field(default=60, ge=1, le=600)

    @field_validator("config_dir", mode="before")
    @classmethod
    def _config_dir_from_path(cls, value: Any, info: ValidationInfo) -> Any:
        # JSON and strings mode reject path instances, the validated default too
        # (BaseServiceConfig does the same for site_path).
        if info.mode != "python" and isinstance(value, PurePath):
            return str(value)
        return value

    @field_validator("node_ip")
    @classmethod
    def _ipv4(cls, value: str) -> str:
        try:
            ipaddress.IPv4Address(value)
        except ValueError:
            raise ValueError("node_ip must be an IPv4 address") from None
        return value

    @field_validator("traefik_internal_ip_ranges")
    @classmethod
    def _valid_networks(cls, value: tuple[str, ...] | None) -> tuple[str, ...] | None:
        if value is None:
            return None
        if not value:
            raise ValueError("traefik_internal_ip_ranges must not be empty")
        for item in value:
            try:
                ipaddress.ip_network(item, strict=False)
            except ValueError:
                raise ValueError("traefik_internal_ip_ranges must contain IP networks") from None
        return value

    @model_validator(mode="after")
    def _ports(self) -> Self:
        if self.rtc_port_range_start > self.rtc_port_range_end:
            raise ValueError("rtc_port_range_start must not be above rtc_port_range_end")
        if self.user != "root":
            raise ValueError("livekit runs as root; user must be root")
        if self.site_path == self.config_dir:
            raise ValueError("site_path and config_dir must differ")
        if self.turn_domain is not None:
            if self.traefik_host is None:
                raise ValueError("turn_domain needs traefik_host: the TURN router lives in the route file")
            if self.turn_domain.lower() == self.traefik_host.lower():
                raise ValueError("turn_domain must differ from traefik_host")
            # A numeric last label (``192.0.513``, ``192.0.2.01``) is an IPv4
            # address to a browser, which then sends no SNI.
            last = self.turn_domain.rstrip(".").rpartition(".")[2]
            if "." not in self.turn_domain or _is_ip(self.turn_domain) or last.isdigit():
                raise ValueError("turn_domain must be a dotted DNS name (LiveKit and SNI need one)")
            if self.turn_tls_port in {self.http_port, self.rtc_tcp_port}:
                raise ValueError("turn_tls_port collides with http_port or rtc_tcp_port")
            version = server_version(self.server_image)
            if version is None or version < MIN_TURN_VERSION:
                raise ValueError("turn_domain needs a server_image tagged v1.13.10 or newer")
        return self

    @property
    def required_secret_keys(self) -> tuple[str, ...]:  # type: ignore[override]
        """The secrets a run needs: the previous pair too with ``accept_previous_key``."""

        previous = ("previous_api_key", "previous_api_secret") if self.accept_previous_key else ()
        return ("api_key", "api_secret", *previous, "redis_password", "s3_access_key", "s3_secret_key")

    @property
    def server_config_path(self) -> PurePosixPath:
        return self.config_dir / "livekit.yaml"

    @property
    def egress_config_path(self) -> PurePosixPath:
        return self.config_dir / "egress.yaml"

    def server_config(self) -> dict[str, Any]:
        """``livekit.yaml``: the role's template as data, plus ``turn`` and the previous key when set."""

        keys: SecretKeyed | SecretMapping = SecretKeyed(
            secret_key=Secret(secret="api_key"), value=Secret(secret="api_secret")
        )
        if self.accept_previous_key:
            previous = SecretKeyed(
                secret_key=Secret(secret="previous_api_key"), value=Secret(secret="previous_api_secret")
            )
            keys = SecretMapping(secret_entries=(keys, previous))
        config: dict[str, Any] = {
            "port": self.http_port,
            "rtc": {
                "tcp_port": self.rtc_tcp_port,
                "port_range_start": self.rtc_port_range_start,
                "port_range_end": self.rtc_port_range_end,
                "use_external_ip": False,
                "node_ip": self.node_ip,
            },
            "redis": {"address": self.redis_address, "password": Secret(secret="redis_password")},
            "keys": keys,
            "webhook": {"api_key": Secret(secret="api_key"), "urls": [self.webhook_url]},
            "logging": {"level": "info"},
        }
        if self.turn_domain is not None:
            config["turn"] = self.turn_config()
        return config

    def turn_config(self) -> dict[str, Any]:
        """The embedded TURN server: TLS-only behind Traefik, relays to the SFU's address only.

        ``allow_restricted_peer_cidrs`` lets relays reach ``node_ip`` (a private
        address, denied by default); ``deny_peer_cidrs`` takes precedence over it
        and covers every other IPv4 and IPv6 address, so relayed media can go
        nowhere but the SFU (LiveKit additionally confines relays to this host's
        addresses to the media UDP ports). No ``udp_port``: TURN over UDP stays off.
        ``proxy_protocol`` makes every connection on ``turn_tls_port`` carry the
        PROXY header Traefik sends (LiveKit trusts it from loopback only and
        closes connections without it).
        """

        node = ipaddress.IPv4Network(f"{self.node_ip}/32")
        others = sorted(ipaddress.IPv4Network("0.0.0.0/0").address_exclude(node))
        return {
            "enabled": True,
            "domain": self.turn_domain,
            "tls_port": self.turn_tls_port,
            "external_tls": True,
            "proxy_protocol": True,
            "allow_restricted_peer_cidrs": [str(node)],
            "deny_peer_cidrs": [*(str(n) for n in others), "::/0"],
        }

    def egress_config(self) -> dict[str, Any]:
        """``egress.yaml``: the role's template as data, with ``s3`` below ``storage``.

        Egress reads its upload target from ``storage`` only and ignores unknown
        keys. The role's top-level ``s3`` was therefore dropped without a message,
        and every recording that names no storage of its own failed on a local path.
        """

        return {
            "redis": {"address": self.redis_address, "password": Secret(secret="redis_password")},
            "api_key": Secret(secret="api_key"),
            "api_secret": Secret(secret="api_secret"),
            "ws_url": f"ws://127.0.0.1:{self.http_port}",
            "storage": {
                "s3": {
                    "access_key": Secret(secret="s3_access_key"),
                    "secret": Secret(secret="s3_secret_key"),
                    "region": "us-east-1",
                    "endpoint": self.s3_endpoint,
                    "bucket": self.s3_bucket,
                    "force_path_style": True,
                }
            },
            "logging": {"level": "info"},
        }

    def compose_app(self) -> ComposeAppConfig:
        """The Compose app: names, images, privileges and mounts of the role's compose file."""

        reason = "WebRTC media ports reach the NIC directly; Redis and S3 listen on host loopback"
        server = ComposeService(
            name=SERVER,
            image=self.server_image,
            container_name=SERVER,
            network_mode="host",
            host_network_reason=reason,
            command=("--config", str(SERVER_CONFIG)),
            binds=(Bind(source=self.server_config_path, target=SERVER_CONFIG, read_only=True),),
        )
        egress = ComposeService(
            name=EGRESS,
            image=self.egress_image,
            container_name=EGRESS,
            network_mode="host",
            host_network_reason=reason,
            environment=(EnvEntry(key="EGRESS_CONFIG_FILE", value=str(EGRESS_CONFIG)),),
            # Chrome (composite recordings) needs a large /dev/shm and its sandbox.
            shm_size="1g",
            cap_add=("SYS_ADMIN",),
            binds=(Bind(source=self.egress_config_path, target=EGRESS_CONFIG, read_only=True),),
        )
        if self.ca_store_root is not None:
            ca_root = self.ca_store_root

            def with_ca(service: ComposeService) -> ComposeService:
                return service.model_copy(
                    update={
                        "environment": (
                            *service.environment,
                            EnvEntry(key="SSL_CERT_FILE", value="/run/managed-ca/bundle.pem"),
                            EnvEntry(key="SSL_CERT_DIR", value="/run/managed-ca/empty"),
                        ),
                        "binds": (
                            *service.binds,
                            Bind(
                                source=ca_root / service.name,
                                target=PurePosixPath("/run/managed-ca"),
                                read_only=True,
                            ),
                        ),
                    }
                )

            server, egress = with_ca(server), with_ca(egress)
        if self.egress_chrome_policy_path is not None:
            egress = egress.model_copy(
                update={
                    "binds": (
                        *egress.binds,
                        Bind(
                            source=self.egress_chrome_policy_path,
                            target=PurePosixPath("/etc/opt/chrome/policies/managed/99-emudhra.json"),
                            read_only=True,
                        ),
                    )
                }
            )
        return ComposeAppConfig(
            service_name=self.service_name,
            title=self.title,
            project=self.project,
            compose_file="docker-compose.yml",
            user="root",
            site_path=self.site_path,
            secrets=self.secrets,
            directories=(
                Directory(path=self.site_path),
                Directory(path=self.config_dir),
                *((Directory(path=PurePosixPath(self.ca_store_root)),) if self.ca_store_root is not None else ()),
            ),
            config_files=(
                # The server runs as root.
                ConfigFile(
                    path=self.server_config_path,
                    format="yaml",
                    data=self.server_config(),
                    mode="0600",
                    restarts=(SERVER,),
                ),
                # The egress image's user has primary group root (gid 0): group read is enough.
                ConfigFile(
                    path=self.egress_config_path,
                    format="yaml",
                    data=self.egress_config(),
                    mode="0640",
                    restarts=(EGRESS,),
                ),
            ),
            paths_required=(
                *(
                    (RequiredPath(path=self.egress_chrome_policy_path, hint="prepare with chrome_ca_distrust"),)
                    if self.egress_chrome_policy_path is not None
                    else ()
                ),
                *(
                    tuple(
                        RequiredPath(
                            path=self.ca_store_root / container / name,
                            hint="prepare the per-image container CA store first",
                        )
                        for container in (SERVER, EGRESS)
                        for name in ("bundle.pem", "empty", "manifest.json")
                    )
                    if self.ca_store_root is not None
                    else ()
                ),
            ),
            services=(server, egress),
            checks=Checks(
                http=(HttpCheck(url=f"http://127.0.0.1:{self.http_port}/", retries=self.healthcheck_timeout),)
            ),
        )

    def route(self) -> TraefikRoute | None:
        if self.traefik_host is None:
            return None
        return TraefikRoute(name=ROUTE_NAME, host=self.traefik_host, app_port=self.http_port)


def server_version(image: str) -> tuple[int, int, int] | None:
    """The ``vX.Y.Z`` of the image's tag, or ``None`` without such a tag."""

    match = _SERVER_TAG.search(image)
    if match is None:
        return None
    return int(match["major"]), int(match["minor"]), int(match["patch"])


def reserved_ports(cfg: LivekitConfig) -> str:
    """The media range as the kernel prints ``ip_local_reserved_ports`` (one port alone, else ``a-b``)."""

    start, end = cfg.rtc_port_range_start, cfg.rtc_port_range_end
    return str(start) if start == end else f"{start}-{end}"


def render_reserved_ports(cfg: LivekitConfig) -> str:
    return f"{RESERVED_PORTS_HEADER}{RESERVED_PORTS_KEY} = {reserved_ports(cfg)}\n"


def foreign_sockets(shown: str) -> list[str]:
    """Lines of ``ss -p`` output whose socket belongs to no ``livekit-server`` process."""

    return [line.strip() for line in shown.splitlines() if line.strip() and '"livekit-server"' not in line]


def _reserve_media_ports(cfg: LivekitConfig) -> None:
    """Write and apply ``ip_local_reserved_ports`` = the media range, after the read-only checks.

    Refused (before any operation) when another value is already reserved (it
    would be overwritten; merge it by hand) or when a socket of another program
    listens on a UDP or TCP port in the range (an unconnected UDP socket takes
    datagrams from anyone; a connected one only from its peer and is ignored).
    """

    require_linux("livekit's media port reservation")
    want = reserved_ports(cfg)
    lines = output(f"cat {RESERVED_PORTS_RUNNING} && echo read").splitlines()
    if not lines or lines[-1].strip() != "read":
        raise DeployError(f"livekit: could not read {RESERVED_PORTS_KEY}")
    running = "".join(lines[:-1]).strip()
    if running not in ("", want):
        raise DeployError(f"livekit: {RESERVED_PORTS_KEY} is {running}, not {want}; merge the ranges by hand")
    if output(f"test -x {SS} && echo present").strip() != "present":
        raise DeployError(f"livekit needs {SS} (iproute2) to check the media ports")
    span = f"'( sport >= :{cfg.rtc_port_range_start} and sport <= :{cfg.rtc_port_range_end} )'"
    shown = output(f"{SS} -Hnlup {span} && {SS} -Hnltp {span} && echo checked").splitlines()
    if not shown or shown[-1].strip() != "checked":
        raise DeployError("livekit: could not list the sockets in the media port range")
    foreign = foreign_sockets("\n".join(shown[:-1]))
    if foreign:
        raise DeployError(
            f"livekit: other programs hold ports in {want}; free them before TURN goes on: " + "; ".join(foreign)
        )
    files.put(
        name=f"Install {RESERVED_PORTS_PATH}",
        src=StringIO(render_reserved_ports(cfg)),
        dest=RESERVED_PORTS_PATH,
        user="root",
        group="root",
        mode="0644",
    )
    if running != want:
        server.shell(
            name=f"Set {RESERVED_PORTS_KEY} to {want}",
            commands=[f"sysctl -w {RESERVED_PORTS_KEY}={want}"],
        )


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def render_route(cfg: LivekitConfig) -> str:
    """The role's ``livekit-traefik.yml.j2``, byte for byte."""

    return render(TEMPLATE_PACKAGE, "livekit-traefik.yml.j2", cfg=cfg)


def check_livekit_secrets(cfg: LivekitConfig, secrets: SecretValues) -> None:
    """The role's asserts (set, not ``CHANGEME``) plus a set Redis password. Errors name keys only."""

    secrets.require(cfg.required_secret_keys)
    for key in cfg.required_secret_keys:
        if not secrets[key].strip():
            raise ValueError(f"secret {key} must be set")
    if cfg.accept_previous_key and secrets["previous_api_key"] == secrets["api_key"]:
        raise ValueError("secret previous_api_key must differ from api_key")


def deploy_livekit(cfg: LivekitConfig, secrets: SecretValues) -> None:
    """The media port reservation (with TURN), the Compose app (``Deploy livekit | ...``), then the route."""

    check_livekit_secrets(cfg, secrets)
    if cfg.ca_store_root is not None:
        require_container_ca_stores(cfg.ca_store_root, (SERVER, EGRESS))
    app = cfg.compose_app()
    route = cfg.route()
    text = render_route(cfg) if route is not None else None
    if cfg.turn_domain is not None:
        # Before the server (and the TURN route) comes up with the new config.
        reserve = cast(
            Callable[[LivekitConfig], None], deploy(f"Reserve {cfg.service_name} media ports")(_reserve_media_ports)
        )
        reserve(cfg)
    deploy_compose_app(app, secrets)
    if route is not None and text is not None:
        named = cast(Callable[[TraefikRoute, str], None], deploy(f"Deploy {cfg.service_name} route")(_route))
        named(route, text)


def _route(route: TraefikRoute, text: str) -> None:
    # The file provider watches the directory: Traefik is never restarted.
    traefik_route(route, renderer=lambda _route, _hash: text, restart="none")
