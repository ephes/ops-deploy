"""The host itself: shared release, ``cast-tenants`` command, agent. Runs from the controller."""

from __future__ import annotations

import shlex
from io import StringIO
from pathlib import Path, PurePosixPath

from pyinfra import host
from pyinfra.api import DeployError, deploy
from pyinfra.api.operation import OperationMeta
from pyinfra.facts.server import Command
from pyinfra.operations import apt, files, server, systemd
from pyinfra.operations.util import any_changed

from ops_deploy.core.rsync import RsyncRunner, subprocess_rsync_runner
from ops_deploy.core.secrets import SecretContent, SecretValues
from ops_deploy.core.templates import render
from ops_deploy.helpers import service_rollout, system_user, systemd_unit
from ops_deploy.helpers.traefik import DYNAMIC_DIR
from ops_deploy.ops import secret_file, sync_tree
from ops_deploy.services import _metrics_httpd as metrics_httpd
from ops_deploy.services._traefik_routes import route_swap
from ops_deploy.services.cast_tenants import shared
from ops_deploy.services.cast_tenants.access import PRIVATE_SITES, SITE_ACCESS
from ops_deploy.services.cast_tenants.backup import EXPORT, INCOMING
from ops_deploy.services.cast_tenants.config import CastTenantsConfig, HostSettings, SourceDir, StatusEndpointConfig
from ops_deploy.services.cast_tenants.packages import SENDER
from ops_deploy.services.cast_tenants.site import (
    ETC,
    MEDIAHELM_SECRET_FILE,
    NOTICE_PATH,
    PACKAGE,
    PACKAGES,
    PYTHON_STORE,
    RELEASES,
    SRV,
    TOOLS,
    VOXHELM_TOKEN_FILE,
)
from ops_deploy.services.cast_tenants.status import REPORT
from ops_deploy.services.metrics_endpoint import common

COMMAND = PurePosixPath("/usr/local/sbin/cast-tenants")
AGENT = "cast-tenants-agent"
# There from before the first file of the agent changes until it runs with all of them.
AGENT_RESTART = ETC / "agent-restart"
STATUS = "cast-tenants-status"
BUSY = "cast-tenants-busy"
SEND = "cast-tenants-packages"
START = "cast-tenants-start"
PUBLISH = "cast-tenants-publish"
TRANSCRIPTS = "cast-tenants-transcripts"
CONVERSIONS = "cast-tenants-conversions"
REPORT_SITES = "cast-tenants-report"
SNAPSHOT_UNIT = "cast-tenants-snapshot.service"
UPLOADER = "cast-restore"
TAILNET = ("localhost", "100.64.0.0/10")
HOST_LOCK = "/run/cast-tenants.lock"
MIGRATE_REQUESTS = "net.ipv4.tcp_migrate_req"
LIST_PRIVATE_SITES = Path(__file__).parent / "files" / "private_sites.py"
# sync_tree neither transfers nor deletes ``.ops-deploy-*``.
READY = ".ops-deploy-ready"

UV_SYNC = "/usr/local/bin/uv sync --frozen --no-dev --compile-bytecode --managed-python"
COLLECT_STATIC = (
    "env SITE_URL=http://localhost DJANGO_SECRET_KEY=unused DJANGO_READ_DOT_ENV_FILE=false "
    ".venv/bin/python manage.py collectstatic --noinput"
)


def _tree(name: str, source: SourceDir, root: PurePosixPath, *build: str, rsync: RsyncRunner) -> PurePosixPath:
    """A commit's code with its virtual environment, root's and never changed once complete."""

    path = root / source.commit
    ready = path / READY
    if host.get_fact(Command, command=f"test -e {ready} && echo ready || true") == "ready":
        return path
    files.directory(name=f"Ensure directory {path}", path=str(path), user="root", group="root", mode="0755")
    sync_tree(name=f"Sync {name}", src=source.path, dest=path, user="root", chmod="D755,F644", runner=rsync)
    steps = [f"cd {path}", f"export UV_PYTHON_INSTALL_DIR={PYTHON_STORE}", "umask 022", *build, f"touch {ready}"]
    server.shell(name=f"Build {name}", commands=[shlex.join(["sh", "-c", " && ".join(steps)])])
    return path


def _status_endpoint(cfg: StatusEndpointConfig, value: str) -> None:
    """The report over HTTP with a password, in the tailnet only."""

    bind = common.bind_address(cfg)
    common.port_preflight(cfg, bind)
    apt.packages(name="Install the endpoint's packages", packages=list(cfg.packages))
    common.account(cfg)
    login = common.credentials(cfg, value)
    sandbox = ("NoNewPrivileges=yes", "ProtectSystem=strict", "ProtectHome=yes", "PrivateTmp=yes")
    endpoint = metrics_httpd.Endpoint(
        service_name=cfg.service_name,
        argv=(
            *("json-file", "--bind", bind, "--port", str(cfg.port), "--path", cfg.path),
            *("--json-path", str(REPORT), "--htpasswd-file", str(cfg.htpasswd_path)),
            *("--realm", "cast-tenants", "--server-name", "cast-tenants-status/1"),
        ),
        user=cfg.user,
        group=cfg.group_name,
        sandbox=sandbox,
        probe_bind=bind,
        probe_port=cfg.port,
        probe_path=cfg.path,
        probe_realm="cast-tenants",
        ip_address_allow=TAILNET,
    )
    selection = metrics_httpd.select(endpoint, cfg)
    unit = systemd_unit(
        cfg.service_name,
        render(
            PACKAGE,
            "status-endpoint.service.j2",
            cfg=cfg,
            command=metrics_httpd.exec_start(cfg, endpoint.argv),
            sandbox=sandbox,
            allow=TAILNET,
        ),
    )
    service_rollout(cfg.service_name, units=[unit, selection.dropin], restart_when=login)
    metrics_httpd.verify(selection)


def _package_sender(settings: HostSettings, tool: PurePosixPath) -> None:
    """The directory for exports of whole sites, the service that sends them and the rules that remove what is old."""

    server.group(name=f"Ensure group {SENDER}", group=SENDER, system=True)
    files.directory(name=f"Ensure directory {PACKAGES}", path=str(PACKAGES), user="root", group="root", mode="0711")
    files.put(
        name="Write the rules that remove old exports and uploads",
        src=StringIO(render(PACKAGE, "tmpfiles.j2", packages=PACKAGES, incoming=INCOMING)),
        dest="/etc/tmpfiles.d/cast-tenants.conf",
        user="root",
        group="root",
        mode="0644",
    )
    socket = systemd_unit(f"{SEND}.socket", render(PACKAGE, "packages.socket.j2", port=settings.packages_port))
    service = systemd_unit(
        f"{SEND}.service",
        render(
            PACKAGE,
            "packages.service.j2",
            python=tool / ".venv/bin/python",
            script=tool / "src/ops_deploy/services/cast_tenants/files/send_package.py",
            group=SENDER,
        ),
    )
    systemd.daemon_reload(name="Reload systemd for the exports", _if=any_changed(socket, service))
    server.shell(
        name="Let go of an older version of the sender",
        commands=[f"systemctl stop {SEND}.service"],
        _if=any_changed(socket, service),
    )
    service_rollout(f"{SEND}.socket", restart_when=[socket])


def _visitors(settings: HostSettings, tool: PurePosixPath) -> None:
    """What the routes and services of all sites build on: a page for visitors who wait, and the start after a boot."""

    script = tool / "src/ops_deploy/services/cast_tenants/files/busy.py"
    socket = systemd_unit(f"{BUSY}.socket", render(PACKAGE, "busy.socket.j2", port=settings.busy_port))
    service = systemd_unit(
        f"{BUSY}.service", render(PACKAGE, "busy.service.j2", script=script, account_url=settings.account_url)
    )
    start = systemd_unit(f"{START}.service", render(PACKAGE, "start.service.j2", command=COMMAND))
    sites = systemd_unit("cast-tenants.target", render(PACKAGE, "sites.target.j2"))
    systemd.daemon_reload(name="Reload systemd for the visitors", _if=any_changed(socket, service, start, sites))
    server.shell(
        name="Let go of an older version of the page",
        commands=[f"systemctl stop {BUSY}.service"],
        _if=any_changed(socket, service),
    )
    service_rollout(f"{BUSY}.socket", restart_when=[socket])
    # Only for the next boot: now the sites run.
    systemd.service(name=f"Enable {START}", service=f"{START}.service", running=None, enabled=True)
    route_swap(
        name="Write what all routes share",
        src=render(
            PACKAGE,
            "busy.traefik.yml.j2",
            port=settings.busy_port,
            notice_path=NOTICE_PATH,
            packages_port=settings.packages_port,
        ),
        dest=str(DYNAMIC_DIR / f"{BUSY}.yml"),
    )


def _backup_and_status() -> None:
    """What the backup runner starts and reads, and the report every five minutes."""

    # The runner's uploads for a restore are written as this account; it owns nothing else.
    files.directory(name=f"Ensure directory {EXPORT}", path=str(EXPORT), user="root", group="root", mode="0711")
    system_user(UPLOADER, home=PurePosixPath(INCOMING), shell="/usr/sbin/nologin", mode="0700")
    snapshot = systemd_unit(SNAPSHOT_UNIT, render(PACKAGE, "snapshot.service.j2", command=COMMAND, export=EXPORT))
    status = systemd_unit(f"{STATUS}.service", render(PACKAGE, "status.service.j2", command=COMMAND))
    timer = systemd_unit(f"{STATUS}.timer", render(PACKAGE, "status.timer.j2"))
    systemd.daemon_reload(name="Reload systemd for the backup and the status", _if=any_changed(snapshot, status, timer))
    service_rollout(f"{STATUS}.timer", restart_when=[timer])


def _publish() -> None:
    """Episodes with a date, on all sites."""

    service = systemd_unit(f"{PUBLISH}.service", render(PACKAGE, "publish.service.j2", command=COMMAND))
    timer = systemd_unit(f"{PUBLISH}.timer", render(PACKAGE, "publish.timer.j2"))
    systemd.daemon_reload(name="Reload systemd for the publications", _if=any_changed(service, timer))
    service_rollout(f"{PUBLISH}.timer", restart_when=[timer])


def _report() -> None:
    """What the management site knows of the sites here."""

    service = systemd_unit(f"{REPORT_SITES}.service", render(PACKAGE, "report.service.j2", command=COMMAND))
    timer = systemd_unit(f"{REPORT_SITES}.timer", render(PACKAGE, "report.timer.j2"))
    systemd.daemon_reload(name="Reload systemd for the report", _if=any_changed(service, timer))
    service_rollout(f"{REPORT_SITES}.timer", restart_when=[timer])


def _transcripts() -> None:
    """Transcripts by Voxhelm, on all sites; without access to it the timer finds nothing to do."""

    service = systemd_unit(f"{TRANSCRIPTS}.service", render(PACKAGE, "transcripts.service.j2", command=COMMAND))
    timer = systemd_unit(f"{TRANSCRIPTS}.timer", render(PACKAGE, "transcripts.timer.j2"))
    systemd.daemon_reload(name="Reload systemd for the transcripts", _if=any_changed(service, timer))
    service_rollout(f"{TRANSCRIPTS}.timer", restart_when=[timer])


def _conversions() -> None:
    """Photos and videos by Mediahelm, on all sites; without access to it the timer finds nothing to do."""

    service = systemd_unit(f"{CONVERSIONS}.service", render(PACKAGE, "conversions.service.j2", command=COMMAND))
    timer = systemd_unit(f"{CONVERSIONS}.timer", render(PACKAGE, "conversions.timer.j2"))
    systemd.daemon_reload(name="Reload systemd for the conversions", _if=any_changed(service, timer))
    service_rollout(f"{CONVERSIONS}.timer", restart_when=[timer])


def _mediahelm_secret(settings: HostSettings, secret: str) -> None:
    """Root's alone. ``cast-tenants`` derives the key of each site from it."""

    path = ETC / MEDIAHELM_SECRET_FILE
    if settings.mediahelm is None:
        files.file(name="Remove the secret for Mediahelm", path=str(path), present=False)
        return
    content = SecretContent(secret + "\n")
    secret_file(name="Write the secret for Mediahelm", path=path, content=content, user="root", group="root")


def _voxhelm_token(settings: HostSettings, token: str) -> None:
    """Root's alone. ``cast-tenants`` writes it into the environment of each site."""

    path = ETC / VOXHELM_TOKEN_FILE
    if settings.voxhelm is None:
        files.file(name="Remove the key for Voxhelm", path=str(path), present=False)
        return
    content = SecretContent(token + "\n")
    secret_file(name="Write the key for Voxhelm", path=path, content=content, user="root", group="root")


def _template_site(release: PurePosixPath) -> None:
    """The empty site that ``cast-parent@`` warms up with. A release before that package gets none."""

    site = release / shared.TEMPLATE_SITE
    needed = f"test -e {release}/hosting/shared.py && ! test -e {site}"
    # Now a new release is not there yet, so the script looks again.
    if host.get_fact(Command, command=f"test -e {release / READY} && ! ({needed}) && echo done || true") == "done":
        return
    script = (
        f"if {needed}; then cd {release} && rm -rf {site}.new && mkdir {site}.new && umask 022 && "
        "export SITE_URL=https://template.invalid DJANGO_SECRET_KEY=unused DJANGO_READ_DOT_ENV_FILE=false "
        f"PYTHONDONTWRITEBYTECODE=1 DATA_DIR={site}.new && "
        ".venv/bin/python manage.py migrate --noinput && "
        ".venv/bin/python manage.py setup_instance --title=Template --username=editor && "
        f"mv {site}.new {site}; fi"
    )
    server.shell(name="Set up the empty site for the parent process", commands=[shlex.join(["sh", "-c", script])])


def _parents(settings: HostSettings) -> None:
    """What the parents of sites in shared mode need; they start with their first site."""

    for path, mode in ((shared.PARENTS, "0700"), (shared.DATA, "0755")):
        files.directory(name=f"Ensure directory {path}", path=str(path), user="root", group="root", mode=mode)
    sysctl = files.put(
        name="Keep connections when a site moves to another parent",
        src=StringIO(f"# Managed by ops-deploy (cast_tenants).\n{MIGRATE_REQUESTS} = 1\n"),
        dest="/etc/sysctl.d/60-cast-tenants.conf",
        user="root",
        group="root",
        mode="0644",
    )
    server.shell(name="Apply it", commands=[f"sysctl -w {MIGRATE_REQUESTS}=1"], _if=sysctl.did_change)
    unit = systemd_unit(
        f"{shared.UNIT}.service",
        render(
            PACKAGE,
            "parent@.service.j2",
            settings=settings,
            releases=RELEASES,
            parents=shared.PARENTS,
            data=shared.DATA,
            template_site=shared.TEMPLATE_SITE,
            sites=SRV / "sites",
            etc=ETC,
        ),
    )
    systemd.daemon_reload(name="Reload systemd for the parents", _if=unit.did_change)
    # Their sites wait meanwhile: systemd holds the ports.
    server.shell(
        name="Restart running parents with the new unit",
        # Not while a site moves between two of them (cli.locked).
        commands=[f"flock {HOST_LOCK} systemctl try-restart '{shared.UNIT}*.service'"],
        _if=unit.did_change,
    )


def _keep_private_sites(source: SourceDir) -> None:
    """Refuse a cast_hosting that does not know private sites as long as there is one: everybody could read it."""

    if (source.path / PRIVATE_SITES).exists():
        return
    script = shlex.join(["/usr/bin/python3", "-I", "-c", LIST_PRIVATE_SITES.read_text(), SITE_ACCESS.read_text()])
    found = host.get_fact(Command, command=f"if test -d {ETC / 'tenants'}; then {script}; fi")
    if names := ", ".join((found or "").split()):
        raise DeployError(
            f"cast_hosting {source.commit[:12]} does not know private sites and would open these to everybody: "
            f"{names}. Nothing was changed. Deploy one with hosting/private_site.py."
        )


@deploy("Deploy cast_tenants")
def deploy_cast_tenants(
    cfg: CastTenantsConfig, secrets: SecretValues, rsync: RsyncRunner = subprocess_rsync_runner
) -> None:
    secrets.require(cfg.required_secret_keys)
    _keep_private_sites(cfg.source)
    password = common.password(secrets) if cfg.status is not None else ""
    voxhelm_token = secrets.get("voxhelm_token", "").strip()
    mediahelm_secret = secrets.get("mediahelm_site_secret", "").strip()
    settings = cfg.settings(secrets["login_public_key"], voxhelm_token, mediahelm_secret)
    apt.packages(name="Install ffmpeg", packages=["ffmpeg"])
    # Customers may enter, but not list, what holds the others' names.
    for path, mode in ((SRV, "0755"), (RELEASES, "0755"), (TOOLS, "0755"), (SRV / "sites", "0711"), (ETC, "0755")):
        files.directory(name=f"Ensure directory {path}", path=str(path), user="root", group="root", mode=mode)
    files.directory(
        name="Ensure directory for the sites' records",
        path=str(ETC / "tenants"),
        user="root",
        group="root",
        mode="0711",
    )
    _tree("cast_hosting", cfg.source, RELEASES, UV_SYNC, COLLECT_STATIC, rsync=rsync)
    # Before the settings and the command, whose change restarts the agent.
    _template_site(RELEASES / settings.release)
    tool = _tree("the site tool", cfg.tool, TOOLS, UV_SYNC, rsync=rsync)
    owed_restart = host.get_fact(Command, command=f"test -e {AGENT_RESTART} && echo owed || true") == "owed"
    # What the agent reads, filled in below. The next deploy finds the files as they should be, and could not tell that
    # this one stopped before the restart.
    agent_reads: list[OperationMeta] = []
    mark = server.shell(
        name="Mark the agent for a restart",
        commands=[f"touch {AGENT_RESTART}"],
        _if=lambda: owed_restart or any(op.will_change for op in agent_reads),
    )
    # Before the settings, whose marks of the keys bring them to the sites.
    _voxhelm_token(settings, voxhelm_token)
    _mediahelm_secret(settings, mediahelm_secret)
    changed: list[OperationMeta] = [
        files.put(
            name="Write the host's settings",
            src=StringIO(settings.model_dump_json(indent=2) + "\n"),
            dest=str(ETC / "config.json"),
            user="root",
            group="root",
            mode="0644",
        ),
        secret_file(
            name="Write the agent's token",
            path=ETC / "agent-token",
            content=SecretContent(secrets["agent_token"] + "\n"),
            user="root",
            group="root",
        ),
        files.put(
            name=f"Write {COMMAND}",
            src=StringIO(f'#!/bin/sh\nexec {tool}/.venv/bin/python -m {PACKAGE} "$@"\n'),
            dest=str(COMMAND),
            user="root",
            group="root",
            mode="0755",
        ),
    ]
    _parents(settings)
    # The routes that follow lead to it.
    _package_sender(settings, tool)
    _visitors(settings, tool)
    unit = systemd_unit(AGENT, render(PACKAGE, "agent.service.j2", command=COMMAND))
    agent_reads += [*changed, unit]
    # The mark, too, as a unit: systemd may not have read the file that an earlier deploy wrote.
    service_rollout(AGENT, units=[unit, mark], restart_when=changed)
    process = f"/proc/$(systemctl show --property=MainPID --value {AGENT}.service)/cmdline"
    server.shell(
        name="The agent runs with this tool",
        commands=[shlex.join(["sh", "-c", f'grep -qF {tool}/ "{process}" && rm -f {AGENT_RESTART}'])],
        _if=mark.did_change,
        _retries=10,
        _retry_delay=1,
    )
    _publish()
    _transcripts()
    _conversions()
    _report()
    _backup_and_status()
    if cfg.status is not None:
        server.shell(
            name="Write the first status",
            commands=[f"test -e {REPORT} || systemctl start {STATUS}.service"],
        )
        _status_endpoint(cfg.status, password)
    # Last: a site that cannot be updated must not keep the agent on the old code.
    # An update that an earlier deploy did not finish is still owed.
    owed = host.get_fact(Command, command=f"if test -x {COMMAND}; then {COMMAND} stale; fi")
    settings_op, command_op = changed[0], changed[2]
    server.shell(
        name="Update the sites",
        commands=[f"{COMMAND} update"],
        _if=lambda: bool(owed) or settings_op.did_change() or command_op.did_change(),
    )
