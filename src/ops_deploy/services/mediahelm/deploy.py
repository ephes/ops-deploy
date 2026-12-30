"""mediahelm: the intake of Mediahelm, a queue for images and videos that other machines convert.

Websites send files to it, workers (:mod:`ops_deploy.services.mediahelm_worker`) fetch them and bring the
results back. The intake computes nothing and calls nobody.

- ``/home/mediahelm`` (0700) with ``site/`` (the source and its uv project), ``venv/`` (only the ``server``
  extra, as locked), ``data/`` (database and files) and ``mediahelm.env`` (0600). It holds the hashes of the keys,
  and for a group of sites the secret itself, because the intake derives the keys of the group from it;
- one process under ``mediahelm.service`` on ``listen_host:port``, an address in the VPN. Workers use it
  directly, so no proxy limits how long a result may take;
- the Traefik route ``/etc/traefik/dynamic/mediahelm.yml`` for the websites. It knows ``/v1/`` only: the
  addresses of the workers (``/worker/``) have no router.

Nothing here is backed up, on purpose: the files are private pictures that disappear after a day, and the
database only knows the jobs of the moment. Websites send lost jobs again.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import shlex
from ipaddress import IPv4Address
from pathlib import Path, PurePosixPath
from typing import Annotated, Self

from pydantic import Field, field_validator, model_validator
from pyinfra import host
from pyinfra.api import deploy
from pyinfra.api.operation import OperationMeta
from pyinfra.facts.server import Command
from pyinfra.operations import server

from ops_deploy.core.config import BaseServiceConfig, ServiceName, UnixUser
from ops_deploy.core.rsync import RsyncRunner, subprocess_rsync_runner
from ops_deploy.core.secrets import SecretContent, SecretValues
from ops_deploy.core.templates import render
from ops_deploy.helpers import (
    TraefikRoute,
    http_check,
    mark_read_only,
    record_source,
    service_rollout,
    system_user,
    systemd_unit,
    traefik_route,
    uv_sync,
    wait_port,
)
from ops_deploy.helpers.traefik import Hostname
from ops_deploy.ops import secret_file, sync_tree
from ops_deploy.services._python_runtime import PYTHON_PIN_PATTERN, ensure_python, venv_python_differs

TEMPLATE_PACKAGE = "ops_deploy.services.mediahelm"
# Root's directory for the marker of an unfinished run.
STATE_ROOT = PurePosixPath("/var/lib/ops-deploy")
GIB = 1024**3
# What the uv project needs. Tests and documentation stay behind.
SOURCE_FILES = ("pyproject.toml", "uv.lock", ".python-version", "README.md", "LICENSE", "src/mediahelm/cli.py")
SOURCE_EXCLUDES = ("/tests", "/docs", "/var", "/dist", "/.github", "*.pyc", ".*_cache")
COMMIT = r"^[0-9a-f]{40}$"
# ``mediahelm new-key`` makes 43 characters; anything much shorter could be guessed.
KEY = re.compile(r"[A-Za-z0-9_-]{40,}")
# The id of a site in a group. Mediahelm takes no other.
SITE_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")

# Names that also fit into the name of a secret.
ClientName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_]{0,63}$")]
GroupName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_]{0,19}$")]


class MediahelmConfig(BaseServiceConfig):
    service_name: ServiceName = "mediahelm"
    user: UnixUser = "mediahelm"
    site_path: PurePosixPath = PurePosixPath("/home/mediahelm/site")
    source_path: Path
    source_commit: Annotated[str, Field(pattern=COMMIT)] | None = None
    python_version: Annotated[str, Field(pattern=PYTHON_PIN_PATTERN)]
    # Who may use it. The key of each is the secret ``site_key_<name>`` or ``worker_key_<name>``.
    sites: tuple[ClientName, ...] = Field(min_length=1)
    workers: tuple[ClientName, ...] = Field(min_length=1)
    # Groups of sites that come and go without a deploy. Whoever has the secret ``site_secret_<group>`` can make the
    # key of the site ``<group>.<id>``.
    site_groups: tuple[GroupName, ...] = ()
    # These get in no more: a name in ``sites``, or ``<group>.<id>``.
    blocked_sites: tuple[str, ...] = ()
    # An address of this host in the VPN: the workers use it directly, and so does Traefik.
    listen_host: IPv4Address
    port: int = Field(default=10077, ge=1024, le=65535)
    worker_networks: tuple[str, ...] = ("100.64.0.0/10", "fd7a:115c:a1e0::/48")
    traefik_host: Hostname
    traefik_entrypoint: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]+$")] = "web-secure"
    allowed_networks: tuple[str, ...] = Field(min_length=1)
    # Each site and each group as a whole has a limit, and new jobs are refused before the disk has less than
    # ``min_free_bytes`` left.
    site_max_bytes: int = Field(default=20 * GIB, ge=9 * GIB)
    group_max_bytes: int = Field(default=20 * GIB, ge=9 * GIB)
    min_free_bytes: int = Field(default=5 * GIB, ge=GIB)
    # An address of this host that is not in ``allowed_networks``: the route must refuse a request from there.
    refused_address: IPv4Address | None = None

    @field_validator("source_path")
    @classmethod
    def _source_is_mediahelm(cls, value: Path) -> Path:
        missing = [name for name in SOURCE_FILES if not (value / name).is_file()]
        if missing:
            raise ValueError(f"source_path is not a Mediahelm checkout (missing {', '.join(missing)})")
        return value

    @field_validator("worker_networks", "allowed_networks")
    @classmethod
    def _networks(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for item in value:
            try:
                network = ipaddress.ip_network(item)
            except ValueError:
                raise ValueError("networks must be CIDR ranges") from None
            if "/" not in item or network.prefixlen == 0:
                raise ValueError("networks must be CIDR ranges, and none of them the whole internet")
        return value

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.site_path.parent != self.home:
            raise ValueError("site_path must be a directory directly in the user's home")
        for names in (self.sites, self.workers):
            if len(set(names)) != len(names):
                raise ValueError("sites and workers must not repeat")
        if len({*self.sites, *self.site_groups}) != len(self.sites) + len(self.site_groups):
            raise ValueError("site_groups must not repeat, nor have the name of a site")
        for name in self.blocked_sites:
            group, _, site_id = name.partition(".")
            if name not in self.sites and (group not in self.site_groups or not SITE_ID.fullmatch(site_id)):
                raise ValueError("blocked_sites must be names in sites, or <group>.<id> with a UUID in lower case")
        if not any(self.listen_host in ipaddress.ip_network(network) for network in self.worker_networks):
            raise ValueError("listen_host must be an address in worker_networks")
        # The deploy asks Traefik from the host itself, with these two addresses as its source.
        allowed = [ipaddress.ip_network(network) for network in self.allowed_networks]
        if not any(self.listen_host in network for network in allowed):
            raise ValueError("listen_host must be in allowed_networks, or the check of the route is refused")
        if self.refused_address is not None and any(self.refused_address in network for network in allowed):
            raise ValueError("refused_address must not be in allowed_networks")
        return self

    @property
    def home(self) -> PurePosixPath:
        return PurePosixPath("/home") / self.user

    @property
    def data_path(self) -> PurePosixPath:
        return self.home / "data"

    @property
    def venv_path(self) -> PurePosixPath:
        return self.home / "venv"

    @property
    def env_path(self) -> PurePosixPath:
        return self.home / f"{self.service_name}.env"

    @property
    def rollout_marker(self) -> PurePosixPath:
        """Exists from before the first change of a run until the service has passed its checks."""

        return STATE_ROOT / self.service_name / ".ops-deploy-pending"

    @property
    def key_names(self) -> tuple[str, ...]:
        """The secrets this deploy needs."""

        return (
            *(f"site_key_{name}" for name in self.sites),
            *(f"site_secret_{group}" for group in self.site_groups),
            *(f"worker_key_{name}" for name in self.workers),
        )


def check_secrets(cfg: MediahelmConfig, secrets: SecretValues) -> None:
    secrets.require(cfg.key_names)
    weak = [name for name in cfg.key_names if not KEY.fullmatch(secrets[name])]
    if weak:
        raise ValueError(f"make these keys with `mediahelm new-key`: {', '.join(weak)}")
    if len({secrets[name] for name in cfg.key_names}) != len(cfg.key_names):
        raise ValueError("every site, every group and every worker needs a key of its own")


def _hashes(kind: str, names: tuple[str, ...], secrets: SecretValues) -> str:
    """What the intake wants to know: ``name=sha256 name=sha256``. The keys stay on the controller."""

    return " ".join(f"{name}={hashlib.sha256(secrets[f'{kind}_key_{name}'].encode()).hexdigest()}" for name in names)


def render_env(cfg: MediahelmConfig, secrets: SecretValues) -> SecretContent:
    return SecretContent(
        render(
            TEMPLATE_PACKAGE,
            "mediahelm.env.j2",
            cfg=cfg,
            site_hashes=_hashes("site", cfg.sites, secrets),
            worker_hashes=_hashes("worker", cfg.workers, secrets),
            # No hashes: the intake has to derive the keys of the sites itself.
            group_secrets=" ".join(f"{group}={secrets[f'site_secret_{group}']}" for group in cfg.site_groups),
        )
    )


def render_unit(cfg: MediahelmConfig) -> str:
    return render(TEMPLATE_PACKAGE, "mediahelm.service.j2", cfg=cfg)


def render_route(cfg: MediahelmConfig) -> str:
    return render(
        TEMPLATE_PACKAGE, "mediahelm.traefik.yml.j2", cfg=cfg, allowed_networks_json=json.dumps(cfg.allowed_networks)
    )


def port_check(cfg: MediahelmConfig) -> str:
    """Nothing but this service may listen on the port."""

    unit = f"0::/system.slice/{cfg.service_name}.service"
    return (
        f"for pid in $(ss -Hltnp 'sport = :{cfg.port}' | grep -o 'pid=[0-9]*' | cut -d= -f2); do "
        f'grep -qx {shlex.quote(unit)} "/proc/$pid/cgroup" || {{ echo "port {cfg.port} is in use" >&2; exit 1; }}; done'
    )


def route_check(cfg: MediahelmConfig) -> str:
    """Ask Traefik itself: sites get an answer, the API of the workers does not exist, other addresses are refused.

    Mediahelm answers ``/worker/`` with JSON. So a 404 with a different body is Traefik's own.
    """

    def ask(address: IPv4Address, path: str, expected: str) -> str:
        curl = ["curl", "-sS", "--max-time", "10", "--resolve", f"{cfg.traefik_host}:443:{address}"]
        curl += ["-w", "|%{http_code}", f"https://{cfg.traefik_host}{path}"]
        # The file provider picks a new route up a moment after it was written.
        return (
            f"ok=; for i in $(seq 1 20); do answer=$({shlex.join(curl)} 2>/dev/null || true); "
            f'case "$answer" in {expected}) ok=1; break ;; esac; sleep 1; done; '
            f'[ -n "$ok" ] || {{ echo "{path} at {address}: unexpected answer ${{answer##*|}}" >&2; exit 1; }}'
        )

    checks = [
        ask(cfg.listen_host, "/v1/health", "*'\"status\"'*'|200'"),
        ask(cfg.listen_host, "/worker/v1/claim", "'404 page not found'*'|404'"),
    ]
    if cfg.refused_address is not None:
        checks.append(ask(cfg.refused_address, "/v1/health", "*'|403'"))
        checks.append(ask(cfg.refused_address, "/worker/v1/claim", "'404 page not found'*'|404'"))
    return "; ".join(checks)


@deploy("Deploy mediahelm service")
def deploy_mediahelm(cfg: MediahelmConfig, secrets: SecretValues, rsync: RsyncRunner = subprocess_rsync_runner) -> None:
    check_secrets(cfg, secrets)
    mark_read_only(
        server.shell(name=f"Port preflight tcp/{cfg.port}", commands=[f"sh -c {shlex.quote(port_check(cfg))}"])
    )
    user, home, site = cfg.user, cfg.home, cfg.site_path

    # A run that broke off left files that look current, while the old service still runs, perhaps with a key that
    # was withdrawn. So the marker is there before the first change (``will_change`` is known once planning is
    # done), and the next run finishes what is missing.
    marker = shlex.quote(str(cfg.rollout_marker))
    state_dir = shlex.quote(str(cfg.rollout_marker.parent))
    found = host.get_fact(Command, command=f"test -e {marker} && echo pending || true")
    unfinished = str(found or "").strip() == "pending"
    stale_python = venv_python_differs(cfg.venv_path, cfg.python_version, user=user, home=home)
    watched: list[OperationMeta] = []
    pending = server.shell(
        name="Mark the rollout pending",
        commands=[f"install -d -o root -g root -m 0700 {state_dir} && touch {marker}"],
        _if=lambda: unfinished or stale_python or any(meta.will_change for meta in watched),
    )

    # Private pictures: nothing is readable by others.
    system_user(user, home=home, shell="/usr/sbin/nologin", mode="0700", directories=[site, cfg.data_path])
    code = sync_tree(
        name="Sync source",
        src=cfg.source_path,
        dest=site,
        user=user,
        group=user,
        excludes=SOURCE_EXCLUDES,
        runner=rsync,
    )
    installed = ensure_python(
        user=user,
        home=home,
        version=cfg.python_version,
        cwd=home,
        name=f"Install Python {cfg.python_version} for {cfg.service_name}",
    )
    deps = uv_sync(
        site,
        user=user,
        home=home,
        venv=cfg.venv_path,
        python=cfg.python_version,
        args=("--frozen", "--no-dev", "--no-default-groups", "--extra", "server"),
        when_changed=[code, *([installed] if installed else [])],
        force=unfinished or stale_python,
    )
    env = secret_file(
        name="Write environment file",
        path=cfg.env_path,
        content=render_env(cfg, secrets),
        user=user,
        group=user,
        mode="0600",
    )
    unit = systemd_unit(cfg.service_name, render_unit(cfg))
    watched += [code, env, unit]
    server.shell(
        name="Reload systemd to finish a pending rollout",
        commands=["systemctl daemon-reload"],
        _if=lambda: unfinished,
    )
    # Mediahelm migrates its database itself when it starts.
    service_rollout(cfg.service_name, units=[unit], restart_when=[code, deps, env], always_restart=unfinished)
    listen_host = str(cfg.listen_host)
    wait_port(cfg.port, host=listen_host)
    http_check(f"http://{listen_host}:{cfg.port}/v1/health")

    # After the service answers. Traefik watches the directory, so it needs no restart.
    traefik_route(
        TraefikRoute(name=cfg.service_name, host=cfg.traefik_host, app_port=cfg.port, app_host=listen_host),
        renderer=lambda _route, _hash: render_route(cfg),
        restart="none",
    )
    mark_read_only(
        server.shell(
            name="Check the route: /v1/ answers, /worker/ does not exist",
            commands=[f"sh -c {shlex.quote(route_check(cfg))}"],
        )
    )
    record_source(site, cfg.source_commit, user=user, group=user)
    server.shell(
        name="Clear the pending rollout",
        commands=[f"rm -f {marker}"],
        _if=lambda: unfinished or pending.did_change(),
    )
