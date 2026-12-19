"""Self-contained Django/Granian site on the existing Graphyard runtime host."""

import json
import re
from pathlib import Path, PurePosixPath

from pydantic import Field
from pyinfra.api import deploy

from ops_deploy.base import RoleConfig
from ops_deploy.core.git_source import CommitSha
from ops_deploy.core.rsync import RsyncRunner, subprocess_rsync_runner
from ops_deploy.core.secrets import SecretContent, SecretValues
from ops_deploy.helpers import (
    TraefikRoute,
    record_source,
    service_rollout,
    system_user,
    systemd_unit,
    traefik_route,
    wait_port,
)
from ops_deploy.helpers.probes import probe, verify_probe, when_present
from ops_deploy.ops import secret_file, secret_stdin, sync_tree
from ops_deploy.services.graphyard._common import Hostname, Word, present, render_role, runuser
from ops_deploy.services.graphyard.access import Login, reader_command
from ops_deploy.services.graphyard.core import HEALTH_EXPORT_BUCKET, GraphyardConfig, sync_python

SERVICE = "graphyard-health"
HOME = PurePosixPath("/opt/apps/graphyard-health")
SITE = HOME / "site"
DATA = PurePosixPath("/var/lib/graphyard-health")
PORT = 8064


class GraphyardHealthConfig(RoleConfig):
    source_path: Path
    source_commit: CommitSha | None = None
    login: Login
    host: Hostname
    cert_resolver: Word
    internal_ip_ranges: tuple[str, ...] = Field(min_length=1)

    def route(self) -> TraefikRoute:
        return TraefikRoute(
            name=SERVICE,
            host=self.host,
            app_port=PORT,
            cert_resolver=self.cert_resolver,
            internal_ip_ranges=self.internal_ip_ranges,
            internal_only=True,
        )


def environment(cfg: GraphyardHealthConfig, secrets: SecretValues) -> str:
    key, token = secrets["health_secret_key"], secrets["health_read_token"]
    if not all(re.fullmatch(r"[a-zA-Z0-9_+/=-]{32,}", value) for value in (key, token)):
        raise ValueError("invalid health credential format")
    accounts = {cfg.login: {"bucket": HEALTH_EXPORT_BUCKET, "token": token}}
    return (
        f"HEALTH_HOST={cfg.host}\nHEALTH_ORG=graphyard\nHEALTH_DATABASE={DATA}/db.sqlite3\n"
        f"HEALTH_SECRET_KEY={key}\nHEALTH_ACCOUNTS='{json.dumps(accounts)}'\n"
    )


# No application or operator credentials in the management environment.
ACCOUNT = """\
import django, json, os, secrets, sys
os.environ["HEALTH_SECRET_KEY"] = secrets.token_urlsafe(48)
django.setup()
from django.core.management import call_command
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password
login, password = json.loads(sys.stdin.readline())
if sys.argv[1] == "ensure":
    call_command("migrate", interactive=False, verbosity=0)
else:
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor
    executor = MigrationExecutor(connection)
    if executor.migration_plan(executor.loader.graph.leaf_nodes()):
        print("pending")
        sys.exit(0)
user = get_user_model().objects.filter(username=login).first()
if user and (user.is_staff or user.is_superuser or not user.is_active):
    sys.exit("expected an active unprivileged user")
if user and check_password(password, user.password):
    print("ok")
elif sys.argv[1] == "ensure":
    if user:
        user.set_password(password)
        user.save(update_fields=["password"])
    else:
        get_user_model().objects.create_user(username=login, password=password)
else:
    print("pending")
"""


def account_command(mode: str) -> str:
    return runuser(
        SERVICE,
        [str(SITE / ".venv/bin/python"), "-c", ACCOUNT, mode],
        env={
            "DJANGO_SETTINGS_MODULE": "graphyard.health_site.settings",
            "HEALTH_ACCOUNTS": "{}",
            "HEALTH_HOST": "localhost",
            "HEALTH_ORG": "graphyard",
            "HEALTH_DATABASE": str(DATA / "db.sqlite3"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "HOME": str(HOME),
        },
    )


@deploy("Deploy Graphyard health")
def deploy_graphyard_health(
    cfg: GraphyardHealthConfig, secrets: SecretValues, rsync: RsyncRunner = subprocess_rsync_runner
) -> None:
    secrets.require(("health_login_password", "health_secret_key", "health_read_token", "influx_token"))
    route = cfg.route()
    content = SecretContent(environment(cfg, secrets))
    if not (cfg.source_path / "src/graphyard/health_site/wsgi.py").is_file():
        raise ValueError("source has no health site")
    project = GraphyardConfig(
        source_path=cfg.source_path,
        secrets=secrets.ref,
        home=HOME,
        site_path=SITE,
        user=SERVICE,
        group=SERVICE,
        runtime=None,
        uv_sync_args=("--frozen", "--no-dev", "--no-default-groups"),
    )
    # Verify the exact grant before any file is installed. No query for samples.
    verify_probe(
        reader_command("verify"),
        name="health read scope",
        expect="ok",
        stdin=secrets["influx_token"] + "\n" + secrets["health_read_token"] + "\n",
    )
    system_user(SERVICE, home=HOME, directories=[SITE, DATA], mode="0700")
    code = sync_tree(
        name="Sync private site",
        src=cfg.source_path,
        dest=SITE,
        user=SERVICE,
        group=SERVICE,
        excludes=(*project.source_excludes, ".env", "*.sqlite3*", ".ruff_cache/", ".ops-deploy-source"),
        runner=rsync,
    )
    venv, deps = sync_python(project, [code])
    env = secret_file(
        name="Install health environment", path="/etc/graphyard-health.env", content=content, user="root", group="root"
    )
    payload = json.dumps([cfg.login, secrets["health_login_password"]]) + "\n"
    check = when_present(
        [SITE / ".venv/bin/python", DATA / "db.sqlite3"], account_command("check"), otherwise="missing"
    )
    if code.will_change or probe(check, name="health account", stdin=payload) != "ok":
        secret_stdin(
            name="Migrate and reconcile the health account",
            command="umask 077; " + account_command("ensure"),
            content=SecretContent(payload),
        )
        verify_probe(check, name="health account", expect="ok", stdin=payload)
    unit = systemd_unit(SERVICE, render_role("graphyard-health.service.j2", {"port": PORT}))
    service_rollout(SERVICE, units=[unit], restart_when=present([code, venv, deps, env]))
    wait_port(PORT)
    traefik_route(
        route, renderer=lambda route, _: render_role("traefik-health.yml.j2", {"route": route}), restart="none"
    )
    record_source(SITE, cfg.source_commit, user=SERVICE, group=SERVICE)
