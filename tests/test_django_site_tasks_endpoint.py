"""``tasks_endpoint``: the figures from a real PostgreSQL, and the plan of a deploy."""

import json
import os
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from ops_deploy.core import ConfigValidationError
from ops_deploy.helpers.postgres import state_command
from ops_deploy.helpers.traefik import hash_password
from ops_deploy.services.django_site import (
    DbWorker,
    DjangoSiteConfig,
    ManageTimer,
    PostgresDb,
    Secret,
    TasksEndpoint,
)
from ops_deploy.services.django_site.render import render
from ops_deploy.services.django_site.tasks_endpoint import httpd_endpoint, tasks_endpoint_password, tasks_script
from tests import fakehost
from tests.django_site_fixtures import site_config, values
from tests.marina_fixtures import make_source
from tests.metrics_httpd_fixtures import PIN, running
from tests.test_django_site import deploy
from tests.test_postgres import stored
from tests.throwaway_postgres import PG_BIN, Cluster, cluster

UNIT = "marina-tasks-endpoint"
SCRIPT = f"/etc/ops-deploy/{UNIT}.sh"
PASSWORD = "fixture-endpoint-password"
BIND = "100.64.0.7"
PUBLISH = ManageTimer(
    unit="marina-publish-scheduled",
    description="scheduled publishing",
    argv=("publish_scheduled",),
    on_calendar="*:0/5",
    frequent=True,
)
CLEANUP = ManageTimer(unit="marina-cleanup", description="cleanup", argv=("cleanup",), on_calendar="*-*-* 04:40:00")


def tasks_endpoint(**changes: Any) -> TasksEndpoint:
    fields = {"port": 9115, "auth_user": "nyxmon", "password": Secret(secret="endpoint_password"), **PIN, **changes}
    return TasksEndpoint(**fields)


def config(tmp_path: Path, **changes: Any) -> DjangoSiteConfig:
    fields = {
        "admin": None,
        "fish": False,
        "database": PostgresDb(name="marina", user="marina"),
        "workers": (DbWorker(unit="marina-db-worker", backend="transcripts"),),
        "timers": (CLEANUP, PUBLISH),
        "tasks_endpoint": tasks_endpoint(),
        **changes,
    }
    return site_config(make_source(tmp_path), **fields)


# -- the figures ----------------------------------------------------------


@pytest.fixture(scope="module")
def postgres(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Cluster]:
    with cluster(tmp_path_factory.mktemp("pg"), "fixture") as server:
        for sql in ("CREATE ROLE marina LOGIN", "CREATE DATABASE marina OWNER marina"):
            psql(server, "postgres", "postgres", sql)
        # The columns of django-tasks-db 0.12 the query reads.
        psql(
            server,
            "marina",
            "marina",
            "CREATE TABLE django_tasks_database_dbtaskresult (status varchar(10) NOT NULL, run_after timestamptz"
            " NOT NULL, enqueued_at timestamptz NOT NULL, started_at timestamptz, finished_at timestamptz)",
        )
        yield server


def psql(server: Cluster, user: str, database: str, sql: str) -> None:
    assert PG_BIN is not None
    command: list[str | Path] = [
        PG_BIN / "psql",
        "-X",
        "-q",
        "-v",
        "ON_ERROR_STOP=1",
        "-h",
        server.socket_dir,
        "-p",
        str(server.port),
    ]
    subprocess.run([*command, "-U", user, "-d", database, "-c", sql], check=True, capture_output=True)


class Site:
    """The rendered script beside a database, a fake ``systemctl`` and a fake ``stat``."""

    def __init__(self, server: Cluster, tmp_path: Path, **endpoint: Any) -> None:
        self.server = server
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        database = PostgresDb(name="marina", user="marina", port=server.port)
        cfg = config(tmp_path, database=database, tasks_endpoint=tasks_endpoint(**endpoint))
        self.script = tmp_path / "script.sh"
        self.script.write_text(tasks_script(cfg))
        self.now = int(subprocess.check_output(["date", "+%s"]))
        self.worker_started(3600)
        self.published(60)
        psql(server, "marina", "marina", "TRUNCATE django_tasks_database_dbtaskresult")

    def _tool(self, name: str, body: str) -> None:
        (self.bin / name).write_text(f"#!/bin/sh\n{body}\n")
        (self.bin / name).chmod(0o755)

    def worker_started(self, ago: int | None) -> None:
        self._tool("systemctl", f"echo {'' if ago is None else f'@{self.now - ago}'}")

    def published(self, ago: int | None) -> None:
        self._tool("stat", "exit 1" if ago is None else f"echo {self.now - ago}")

    def task(
        self, status: str, *, enqueued: int, run_after: int | None = None, started: int = 0, finished: int = 0
    ) -> None:
        """One task; every time in seconds ago, ``run_after`` negative for the future, None for "at once"."""

        def ago(seconds: int) -> str:
            return f"now() - interval '{seconds} seconds'"

        due = "'9999-01-01 00:00:00+00'" if run_after is None else ago(run_after)
        times = [ago(enqueued), ago(started) if started else "NULL", ago(finished) if finished else "NULL"]
        psql(
            self.server,
            "marina",
            "marina",
            "INSERT INTO django_tasks_database_dbtaskresult (status, run_after, enqueued_at, started_at, finished_at)"
            f" VALUES ('{status}', {due}, {', '.join(times)})",
        )

    def figures(self) -> dict[str, Any]:
        env = {**os.environ, "PATH": f"{self.bin}:{PG_BIN}:/usr/bin:/bin", "PGHOST": str(self.server.socket_dir)}
        output = subprocess.check_output(["/bin/sh", self.script], env=env, text=True)
        found: dict[str, Any] = json.loads(output)
        return found


@pytest.fixture
def site(postgres: Cluster, tmp_path: Path) -> Site:
    return Site(postgres, tmp_path)


def near(value: int) -> Any:
    return pytest.approx(value, abs=20)


def test_an_idle_site_reports_zeros(site: Site) -> None:
    site.task("SUCCESSFUL", enqueued=90, started=80, finished=70)
    assert site.figures() == {
        "due_wait_seconds": 0,
        "running_seconds": 0,
        "failed_last_6_hours": 0,
        "abandoned": 0,
        "counts": {},
        # Only the frequent timer; the daily one has a unit state of its own.
        "timers": {"publish_scheduled": near(60)},
    }


def test_an_empty_table_reports_zeros(site: Site) -> None:
    assert site.figures()["due_wait_seconds"] == 0


def test_a_due_task_waits_and_a_deferred_one_does_not(site: Site) -> None:
    site.task("READY", enqueued=5000, run_after=-30)
    assert site.figures()["due_wait_seconds"] == 0
    # Deferred for a long time and due since two minutes: only those count.
    site.task("READY", enqueued=5000, run_after=120)
    assert site.figures()["due_wait_seconds"] == near(120)
    site.task("READY", enqueued=1200)
    assert site.figures()["due_wait_seconds"] == near(1200)


def test_a_running_task_counts_only_for_the_worker_that_runs_it(site: Site) -> None:
    site.task("RUNNING", enqueued=2010, started=2000)
    figures = site.figures()
    assert (figures["running_seconds"], figures["abandoned"]) == (near(2000), 0)
    # The worker was killed and started anew: nobody runs the task any more.
    site.worker_started(100)
    figures = site.figures()
    assert (figures["running_seconds"], figures["abandoned"], figures["failed_last_6_hours"]) == (0, 1, 0)
    # Not started since the boot.
    site.worker_started(None)
    figures = site.figures()
    assert (figures["running_seconds"], figures["abandoned"]) == (0, 1)


def test_an_abandoned_task_counts_until_somebody_settles_it(site: Site) -> None:
    site.task("RUNNING", enqueued=9_000_010, started=9_000_000)
    figures = site.figures()
    assert (figures["abandoned"], figures["failed_last_6_hours"]) == (1, 0)
    psql(
        site.server,
        "marina",
        "marina",
        "UPDATE django_tasks_database_dbtaskresult SET status = 'FAILED', finished_at = started_at",
    )
    figures = site.figures()
    assert (figures["abandoned"], figures["failed_last_6_hours"]) == (0, 0)


def test_failures_count_for_six_hours(site: Site) -> None:
    for finished in (100, 21000, 22000):
        site.task("FAILED", enqueued=finished + 10, started=finished + 5, finished=finished)
    assert site.figures()["failed_last_6_hours"] == 2


def test_a_site_adds_counts_of_its_own_tables(postgres: Cluster, tmp_path: Path) -> None:
    # The first query ends in a comment.
    counts = {"unsent": "SELECT count(*) FROM (VALUES ('a'), ('b')) AS mail -- both", "none": "SELECT 0"}
    site = Site(postgres, tmp_path, counts=counts)
    site.task("SUCCESSFUL", enqueued=90, started=80, finished=70)
    site.task("SUCCESSFUL", enqueued=60, started=50, finished=40)
    assert site.figures()["counts"] == {"unsent": 2, "none": 0}


def test_a_count_reads_the_sites_own_table_called_task(postgres: Cluster, tmp_path: Path) -> None:
    site = Site(postgres, tmp_path, counts={"open": "SELECT count(*) FROM task", "all": "SELECT count(*) FROM worker"})
    site.task("SUCCESSFUL", enqueued=90, started=80, finished=70)
    for sql in ("CREATE TABLE task ()", "CREATE TABLE worker ()"):
        psql(postgres, "marina", "marina", sql)
    assert site.figures()["counts"] == {"open": 0, "all": 0}


def test_a_timer_that_never_succeeded_is_null(site: Site) -> None:
    site.published(None)
    assert site.figures()["timers"] == {"publish_scheduled": None}


def test_a_failing_query_fails_the_script(site: Site) -> None:
    site.script.write_text(site.script.read_text().replace("dbtaskresult", "missing"))
    with pytest.raises(subprocess.CalledProcessError):
        site.figures()


# -- the deploy -----------------------------------------------------------


def facts() -> dict[str, Any]:
    return {
        **fakehost.LINUX,
        "pg_isready": ["ready"],
        "test -L /home/marina/site/media": ["missing"],
        "migrate --check": ["current"],
        "--dry-run": ["current"],
        "staticfiles.json": ["present"],
        "tailscale ip --4": [BIND],
        state_command("marina", "marina", "postgres"): [
            stored("fixture-password"),
            "db|marina",
            "schema|marina",
        ],
    }


def endpoint_facts(cfg: DjangoSiteConfig) -> dict[str, Any]:
    """The endpoint as an earlier deploy left it."""

    assert cfg.tasks_endpoint is not None
    unit = render_unit(cfg)
    return {
        **facts(),
        **fakehost.directory("/etc/ops-deploy"),
        **fakehost.directory("/etc/systemd/system"),
        **fakehost.stat(f"/etc/{UNIT}", group="marina", mode="drwxr-x---"),
        **fakehost.file(f"/etc/{UNIT}/htpasswd", f"nyxmon:{hash_password(PASSWORD)}\n"),
        **fakehost.stat(f"/etc/{UNIT}/htpasswd", group="marina", mode="-rw-r-----"),
        **fakehost.file(SCRIPT, tasks_script(cfg), mode="-rwxr-xr-x"),
        **fakehost.file(f"/etc/systemd/system/{UNIT}.service", unit),
        **fakehost.service(f"{UNIT}.service"),
        **running(UNIT),
    }


def render_unit(cfg: DjangoSiteConfig) -> str:
    from ops_deploy.services import _metrics_httpd as httpd
    from ops_deploy.services.django_site.tasks_endpoint import _settings

    assert cfg.tasks_endpoint is not None
    settings = _settings(cfg, cfg.tasks_endpoint)
    web = httpd_endpoint(cfg, settings, BIND)
    assert httpd.problems(web) == []
    return render(
        "tasks-endpoint.service.j2", cfg, exec_start=httpd.exec_start(settings, web.argv), sandbox=web.sandbox
    )


def secrets(cfg: DjangoSiteConfig, **changes: str) -> Any:
    return values(cfg, postgres_password="fixture-password", **{"endpoint_password": PASSWORD, **changes})


def about(names: list[str]) -> list[str]:
    return [name for name in names if UNIT in name]


def test_the_unit_runs_as_the_site_and_listens_on_the_tailnet_only(tmp_path: Path) -> None:
    lines = render_unit(config(tmp_path)).splitlines()
    start = next(line for line in lines if line.startswith("ExecStart="))
    assert f" script --bind {BIND} --port 9115 --path /.well-known/tasks --script {SCRIPT} " in start
    for line in ("User=marina", "ProtectSystem=strict", "IPAddressDeny=any", "IPAddressAllow=100.64.0.0/10"):
        assert line in lines


def test_the_first_deploy_installs_the_endpoint_after_the_site_is_done(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    run = deploy(cfg, secrets(cfg), facts())
    commands = "\n".join(run.executed_commands)
    assert "endpoint_password" in cfg.required_secret_keys
    assert commands.index("rm -f /var/lib/ops-deploy/marina/.ops-deploy-pending") < commands.index(
        f"systemctl start {UNIT}.service"
    )
    assert f"runuser -u marina -- {SCRIPT}" in commands
    assert PASSWORD not in commands


def test_a_converged_endpoint_changes_nothing(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    run = deploy(cfg, secrets(cfg), endpoint_facts(cfg))
    assert not about(run.mutating_changed_ops)


def test_a_new_password_restarts_the_endpoint(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    run = deploy(cfg, secrets(cfg, endpoint_password="another-password"), endpoint_facts(cfg))
    assert f"systemctl restart {UNIT}.service" in "\n".join(run.executed_commands)


@pytest.mark.parametrize(
    "changes",
    [
        {"workers": ()},
        {"database": PostgresDb(name="marina", user="somebody-else")},
        {"workers": (DbWorker(unit=UNIT),)},
    ],
)
def test_unsupported_sites_are_refused(tmp_path: Path, changes: dict[str, Any]) -> None:
    with pytest.raises(ConfigValidationError):
        config(tmp_path, **changes)


def test_a_count_needs_a_plain_name() -> None:
    with pytest.raises(ValidationError):
        tasks_endpoint(counts={"it's": "SELECT 0"})


def test_a_long_unit_name_is_fine_and_a_malformed_release_stops_before_any_probe(tmp_path: Path) -> None:
    render_unit(config(tmp_path, unit="a-rather-long-unit-name-for-a-site"))
    endpoint = TasksEndpoint(
        port=9115,
        auth_user="nyxmon",
        password=Secret(secret="endpoint_password"),
        httpd_rust_version="latest",
        httpd_rust_sha256="x",
    )
    cfg = config(tmp_path, tasks_endpoint=endpoint)
    with pytest.raises(ConfigValidationError):
        tasks_endpoint_password(cfg, secrets(cfg))
