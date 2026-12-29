"""Restores that replace a PostgreSQL database, against a throwaway cluster.

The rendered runners run their real ``pg_restore``, ``psql``, ``createdb`` and
``dropdb``; systemd, ssh, MinIO and the files are replaced. ``systemctl start``
records the rows a service would read from the live database at that moment, so
each test says on which data the service ran. On staging every command also
passes the real command guard with the policy the runners need, and the two
switch units run the SQL files django_site installs.

The mail runners: PostfixAdmin restores rows into Postfix's live database, in
one transaction; SnappyMail has no database, only files.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import types
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from ops_deploy.base.echoport_command_guard import _guard_module
from ops_deploy.services.django_site import PostgresDb, RestoreScrub
from ops_deploy.services.django_site.deploy import restore_switch_back_sql, restore_switch_sql
from tests.django_site_fixtures import site_config
from tests.echoport_runner_signals import ENDED, first, own_process, terminate
from tests.marina_fixtures import make_source
from tests.test_echoport_runner_fresh_install import load_runner
from tests.throwaway_postgres import PG_BIN, Cluster, cluster

CHECKSUM = "0" * 64
ENV = {"ECHOPORT_KEY": "t/key.tar.gz", "ECHOPORT_CHECKSUM": CHECKSUM, "ECHOPORT_BUCKET": "backups"}
BROKEN = "no database"


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Cluster]:
    with cluster(tmp_path_factory.mktemp("pg"), "fixture") as running:
        yield running


@pytest.fixture(autouse=True)
def client_env(server: Cluster, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for key, value in server.env.items():
        monkeypatch.setenv(key, value)
    yield
    for name in databases(server):
        server.sql(f'DROP DATABASE "{name}" WITH (FORCE);')


def databases(server: Cluster) -> list[str]:
    return server.sql(
        "SELECT datname FROM pg_database WHERE NOT datistemplate AND datname <> 'postgres' ORDER BY 1;"
    ).split()


def tool(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    assert PG_BIN is not None
    return subprocess.run([str(PG_BIN / args[0]), *args[1:]], capture_output=True, text=True, **kwargs)


class Site:
    """A database with one table, its dumps and what systemd would do with the service."""

    def __init__(self, server: Cluster, base: Path, name: str, owner: str) -> None:
        self.server, self.base, self.name, self.owner = server, base, name, owner
        self.events: list[dict[str, Any]] = []
        self.actions: list[str] = []
        self.started_on: list[str] = []
        self.state: dict[str, str] = {}
        if not server.sql(f"SELECT 1 FROM pg_roles WHERE rolname = '{owner}';"):
            server.sql(f'CREATE ROLE "{owner}" LOGIN;')
        self.create(name, "original")
        self.oid = self.live_oid()

    def create(self, name: str, value: str | None) -> None:
        self.server.sql(f'CREATE DATABASE "{name}" OWNER "{self.owner}";')
        if value is not None:
            self.server.sql(
                f'SET ROLE "{self.owner}"; CREATE TABLE t (v text); CREATE TABLE u (v text UNIQUE);'
                f"INSERT INTO t VALUES ('{value}'); INSERT INTO u VALUES ('a'), ('b');",
                db=name,
            )

    def dump(self, path: Path, kind: str, *options: str) -> None:
        """`good`, `empty` (loads without an error) or `broken` (an error after rows were loaded)."""
        self.create("source", None if kind == "empty" else "restored")
        if kind == "broken":  # the index build fails after the data was loaded
            self.server.sql(
                "SET allow_system_table_mods = on; DELETE FROM pg_index WHERE indrelid = 'u'::regclass;"
                "DELETE FROM pg_constraint WHERE conrelid = 'u'::regclass; INSERT INTO u VALUES ('a');"
                "CREATE FUNCTION f(text) RETURNS text LANGUAGE sql IMMUTABLE AS 'SELECT $1';"
                "CREATE INDEX z ON t (f(v)); "
                "CREATE OR REPLACE FUNCTION f(text) RETURNS text LANGUAGE sql IMMUTABLE AS 'SELECT (1/0)::text';",
                db="source",
            )
        done = tool(["pg_dump", "--dbname=source", f"--file={path}", *options])
        assert done.returncode == 0, done.stderr
        self.server.sql("DROP DATABASE source;")

    def value(self, database: str | None = None) -> str:
        done = tool(["psql", "-XAtq", "-U", self.owner, "-d", database or self.name, "-c", "SELECT v FROM t"])
        return done.stdout.strip() if done.returncode == 0 else BROKEN

    def live_oid(self) -> str:
        return self.server.sql(f"SELECT oid FROM pg_database WHERE datname = '{self.name}';").strip()

    def kept(self) -> list[str]:
        return [name for name in databases(self.server) if name.startswith(f"{self.name}_pre_restore")]

    def leftovers(self) -> list[str]:
        return [name for name in databases(self.server) if name.startswith(f"{self.name}_restore")]

    def running(self) -> bool:
        return bool(self.state) and set(self.state.values()) == {"active"}

    def systemctl(self, action: str, unit: str) -> None:
        self.actions.append(f"{action} {unit}")
        if action == "start":
            self.started_on.append(self.value())
            self.state[unit] = "active"
        elif action == "stop":
            self.state[unit] = "inactive"

    @property
    def error(self) -> str:
        results = [e["message"] for e in self.events if e.get("name") == "result"]
        assert len(results) == 1
        return str(json.loads(results[0].removeprefix("ECHOPORT_RESULT:")).get("error", ""))


# -- on the same host: FastDeploy (also weeknotes.home) and Paperless --------------


LOCAL_PATHS = {
    "fastdeploy-backup": ("SERVICES_PATH", "RUNNER_ROOT", "ENV_FILE", "SYSTEMD_UNIT_PATH", "TRAEFIK_CONFIG_PATH"),
    "paperless-backup": (
        *("MEDIA_PATH", "DATA_PATH", "ENV_FILE", "GUNICORN_CONFIG_PATH", "EXTERNAL_ROOT"),
        *("SYSTEMD_UNIT_PAPERLESS", "SYSTEMD_UNIT_WORKER", "SYSTEMD_UNIT_SCHEDULER", "SYSTEMD_UNIT_CONSUMER"),
        *("TRAEFIK_CONFIG_PATH", "SSH_CONFIG_PATH"),
    ),
}


class Local(Site):
    def __init__(self, server: Cluster, base: Path, runner: str) -> None:
        self.runner = r = load_runner(runner)
        super().__init__(server, base, r.DB_NAME, r.DB_NAME)
        self.kind = runner
        self.stage = base / "stage"
        self.dirs = (
            ("services", "deploy_runners") if runner == "fastdeploy-backup" else ("storage/media", "storage/data")
        )
        for name in LOCAL_PATHS[runner]:
            setattr(r, name, str(base / "live" / name))
        self.file = Path(getattr(r, LOCAL_PATHS[runner][0])) / "value"
        for index in (0, 1):
            tree = Path(getattr(r, LOCAL_PATHS[runner][index]))
            tree.mkdir(parents=True)
            (tree / "value").write_text("original")
        Path(r.ENV_FILE).write_text("original")
        Path(getattr(r, "EXTERNAL_ROOT", str(base))).mkdir(exist_ok=True)
        r.SUDOERS_GLOB = str(base / "none-*")
        r.ENFORCE_HOST_MATCH = False
        self.work = base / "work"
        self.work.mkdir()
        r.create_run_dir = lambda prefix: self.directory(f"locked-{prefix}1")
        r.create_recovery_dir = lambda: self.directory("fd-recovery-1")
        r._emit = self.events.append
        r.validate_config_paths = r.ensure_binaries = lambda: None
        r.disk_space_precheck = lambda *args: None
        r.calculate_sha256 = lambda path: CHECKSUM
        r.verify_checksum_manifest = lambda *args: None
        r.safe_extract_tarball = self.extract
        r.rsync_dir = self.rsync
        r.build_postgres_command = lambda args: [str(PG_BIN / args[0]), *args[1:]]
        r.build_db_owner_command = lambda args: [str(PG_BIN / args[0]), "-U", self.owner, *args[1:]]
        r.DB_CHECK_QUERY = "SELECT count(*) FROM t;"
        r.VERIFY_HTTP = True
        r.run_health_check = lambda: None
        r.run_cmd = self.command
        self.units = list(getattr(r, "WRITER_SERVICES", None) or r.START_SERVICES)
        self.state = dict.fromkeys(self.units, "active")
        self.fail: Callable[[list[str]], bool] = lambda args: False

    def extract(self, archive: Path, target: Path) -> list[str]:
        shutil.copytree(self.stage, target, dirs_exist_ok=True)
        return []

    def directory(self, name: str) -> Path:
        path = self.work / name
        path.mkdir(mode=0o700)
        return path

    def rsync(self, src: Path, dst: Path, **kwargs: Any) -> None:
        shutil.rmtree(dst, ignore_errors=True)
        shutil.copytree(src, dst)

    def command(self, args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
        done = subprocess.CompletedProcess(args, 0, "", "")
        if self.fail(args):
            done = subprocess.CompletedProcess(args, 1, "", "refused")
        elif args[0].startswith(str(PG_BIN)):
            done = subprocess.run(args, capture_output=True, text=True)
        elif args[0] == "systemctl":
            unit = args[-1]
            if args[1] == "show" and "--value" in args:
                done.stdout = self.state[unit]
            elif args[1] == "show":
                done.stdout = f"ActiveState={self.state[unit]}\nInactiveExitTimestampMonotonic=0\n"
            elif args[1] == "is-active":
                done.stdout = self.state[unit]
            else:
                self.systemctl(args[1], unit)
        elif args[1:2] == ["cp"]:
            Path(args[-1]).touch()
        if check and done.returncode:
            raise subprocess.CalledProcessError(done.returncode, args, done.stdout, done.stderr)
        return done

    def restore(self, kind: str = "good") -> int:
        for name in (*self.dirs, "database", "config"):
            (self.stage / name).mkdir(parents=True, exist_ok=True)
        for name in self.dirs:
            (self.stage / name / "value").write_text("restored")
        (self.stage / "config" / "fastdeploy.env").write_text("restored")
        (self.stage / "manifest.json").write_text("{}")
        (self.stage / "manifest.sha256").touch()
        if self.kind == "fastdeploy-backup":
            self.dump(self.stage / "database" / "fastdeploy.dump", kind, "--format=custom")
        else:
            self.dump(self.stage / "database" / "paperless.sql", kind, "--clean", "--if-exists", "--no-owner")
        code: int = self.runner.restore(dict(ENV))
        return code

    def unhealthy(self) -> None:
        def check() -> None:
            raise RuntimeError("health check failed")

        self.runner.run_health_check = check
        if self.kind == "paperless-backup":
            self.runner.VERIFY_HTTP = True


@pytest.fixture(params=["fastdeploy-backup", "paperless-backup"])
def local(request: pytest.FixtureRequest, server: Cluster, tmp_path: Path) -> Local:
    return Local(server, tmp_path, request.param)


def test_local_restore_keeps_the_old_database(local: Local) -> None:
    assert local.restore() == 0, local.error
    assert set(local.started_on) == {"restored"}
    assert local.running()
    (kept,) = local.kept()
    assert local.value(kept) == "original"
    assert any(kept in str(event.get("message", "")) for event in local.events)
    assert not local.leftovers()
    assert not list(local.work.iterdir())


@pytest.mark.parametrize("dump", ["broken", "empty"])
def test_local_bad_dump_never_touches_the_service(local: Local, dump: str) -> None:
    assert local.restore(dump) == 1
    assert local.actions == []
    assert (local.live_oid(), local.value(), local.file.read_text()) == (local.oid, "original", "original")
    assert not local.leftovers()
    assert not local.kept()


def test_local_failed_health_check_returns_the_old_database(local: Local) -> None:
    local.unhealthy()
    assert local.restore() == 1
    assert "health check failed" in local.error
    assert local.live_oid() == local.oid
    assert local.started_on[-1] == "original"
    assert local.running()
    assert local.file.read_text() == "original"
    assert not local.leftovers()
    assert not local.kept()
    assert not list(local.work.iterdir())


@pytest.mark.parametrize("healthy", [True, False])
def test_fastdeploy_restore_on_a_machine_without_runner_root(server: Cluster, tmp_path: Path, healthy: bool) -> None:
    local = Local(server, tmp_path, "fastdeploy-backup")
    runner_root = Path(local.runner.RUNNER_ROOT)
    shutil.rmtree(runner_root)
    local.runner.rsync_dir = load_runner("fastdeploy-backup").rsync_dir  # the real one, which skips a missing source
    if not healthy:
        local.unhealthy()
    assert local.restore() == (0 if healthy else 1), local.error
    assert local.running()
    if healthy:
        assert (runner_root / "value").read_text() == "restored"
    else:
        assert "rollback completed: files=restored; database=restored" in local.error
        assert not list(runner_root.iterdir())
        assert local.file.read_text() == "original"


def test_fastdeploy_restore_ends_the_runs_the_archive_holds_as_open(server: Cluster, tmp_path: Path) -> None:
    local = Local(server, tmp_path, "fastdeploy-backup")
    create = local.create

    def with_runs(name: str, value: str | None) -> None:
        create(name, value)
        server.sql(
            f'SET ROLE "{local.owner}"; CREATE TABLE deployment (id int, finished timestamptz);'
            "INSERT INTO deployment VALUES (7, '2026-01-01 00:00+00'), (8, NULL);",
            db=name,
        )

    local.create = with_runs  # type: ignore[method-assign]
    assert local.restore() == 0, local.error
    runs = "SELECT id FROM deployment WHERE finished {} ORDER BY id;"
    assert server.sql(runs.format("IS NULL"), db=local.name).split() == []
    assert server.sql(runs.format("= '2026-01-01 00:00+00'"), db=local.name).split() == ["7"]
    assert server.sql(runs.format("> now() - interval '1 hour'"), db=local.name).split() == ["8"]


def test_local_failed_switch_starts_on_the_old_database(local: Local) -> None:
    local.fail = lambda args: "RENAME" in args[-1] and "_pre_restore_" in args[-1]
    assert local.restore() == 1
    assert (local.live_oid(), set(local.started_on)) == (local.oid, {"original"})
    assert local.running()
    assert local.file.read_text() == "original"
    assert not local.leftovers()


def test_local_service_stays_stopped_when_the_old_database_cannot_go_back(local: Local) -> None:
    local.unhealthy()
    renames: list[str] = []

    def second_rename(args: list[str]) -> bool:
        if "RENAME" in args[-1]:
            renames.append(args[-1])
        return "RENAME" in args[-1] and len(renames) > 1

    local.fail = second_rename
    assert local.restore() == 1
    assert set(local.state.values()) == {"inactive"}
    (kept,) = local.kept()
    assert local.value(kept) == "original"
    (snapshot,) = local.work.iterdir()  # the old files
    assert "rollback failed" in local.error
    assert kept in local.error
    assert str(snapshot) in local.error


def test_local_service_stops_when_the_rollback_cannot_start_it(local: Local) -> None:
    local.unhealthy()
    starts: list[str] = []

    def second_start(args: list[str]) -> bool:
        if args[:2] == ["systemctl", "start"] and args[-1] == local.units[0]:
            starts.append(args[-1])
        return len(starts) > 1 and args[:2] == ["systemctl", "start"] and args[-1] == local.units[0]

    local.fail = second_start
    assert local.restore() == 1
    assert "rollback failed" in local.error
    assert "all services stopped" in local.error
    assert set(local.state.values()) == {"inactive"}
    assert (local.live_oid(), local.value()) == (local.oid, "original")


def test_local_restore_drops_only_the_database_it_created(local: Local) -> None:
    switch = local.runner.PostgresSwitch
    taken: list[str] = []

    class Taken(switch):  # type: ignore[misc,valid-type]
        def __init__(self, live: str, owner: str) -> None:
            super().__init__(live, owner)
            local.create(self.new, "another restore")
            taken.append(self.new)

    local.runner.PostgresSwitch = Taken
    assert local.restore() == 1
    assert "already exists" in local.error
    assert local.value(taken[0]) == "another restore"
    assert local.actions == []


def test_local_restore_ends_open_sessions(local: Local) -> None:
    assert PG_BIN is not None
    with subprocess.Popen(
        [PG_BIN / "psql", "-XAtq", "-d", local.name],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as session:
        assert session.stdin is not None
        assert session.stdout is not None
        session.stdin.write(b"SELECT 1;\n")
        session.stdin.flush()
        assert session.stdout.readline() == b"1\n"
        assert local.restore() == 0, local.error
        session.stdin.close()


def test_local_restore_without_an_old_database(local: Local) -> None:
    local.server.sql(f'DROP DATABASE "{local.name}";')
    if local.kind == "fastdeploy-backup":
        local.state = dict.fromkeys(local.units, "inactive")
    assert local.restore() == 0, local.error
    assert local.value() == "restored"
    assert not local.kept()


# -- on staging, over ssh and the command guard -------------------------------------

STAGING = {
    "homepage-staging-backup": "homepage",
    "homepage-production-db-backup": "homepage",
    "python-podcast-staging-backup": "python-podcast",
    "python-podcast-production-db-backup": "python-podcast",
}


class Staging(Site):
    def __init__(self, server: Cluster, base: Path, runner: str) -> None:
        name = STAGING[runner]
        super().__init__(server, base, name, name)
        self.scrubs = "production" in runner
        self.units = [f"{name}.service" if self.scrubs else name, f"{name}-db-worker"]
        self.state = dict.fromkeys(self.units, "active")
        cfg = site_config(
            make_source(base),
            admin=None,
            fish=False,
            database=PostgresDb(name=name, user=name),
            restore_scrub=RestoreScrub(sql="SELECT 1;"),
        )
        self.switches = {
            f"{name}-restore-switch.service": restore_switch_sql(cfg),
            f"{name}-restore-switch-back.service": restore_switch_back_sql(cfg),
        }
        self.missing: set[str] = set()
        self.fail: Callable[[str], bool] = lambda remote: False
        self.fail_after: Callable[[str], bool] = lambda remote: False
        self.host = base / "host"
        self.host.mkdir()
        self.uploaded_modes: list[int] = []
        self.tmp_during_dump = ["not dumped"]
        self.runner = r = load_runner(runner)
        guard: Any = _guard_module()
        policy = guard.Policy.from_dict(
            {
                "postgres": {
                    "dump_databases": [name],
                    "restore_databases": {f"{name}_restore": name, f"{name}_pre_restore": name},
                    "temp_file_prefixes": ["homepage", "pp"],
                },
                "units": [*self.units, f"{name}-restore-scrub.service", *self.switches],
            }
        )
        self.guard: Callable[[str], Any] = lambda command: guard.check(command, policy)
        self.archive = base / "dump"
        r.subprocess = types.SimpleNamespace(**{**vars(subprocess), "run": self.command})
        r.RESTORE_LOCK_DIR = str(base)
        r.PRIVATE_MEDIA_PATH = ""
        r.open_run_dir = lambda prefix, label: self.directory()
        r.calculate_sha256 = lambda path: CHECKSUM
        r.safe_extract_tarball = self.extract
        r._emit = self.events.append

    def directory(self) -> Path:
        path = self.base / "run"
        path.mkdir()
        return path

    def extract(self, archive: Path, target: Path, **kwargs: Any) -> None:
        (target / "database").mkdir()
        shutil.copy(self.archive, target / "database" / f"{self.name}.dump")

    def command(self, cmd: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        done = subprocess.CompletedProcess(cmd, 0, "", "")
        if isinstance(cmd, list):
            if cmd[0] == "pg_restore":  # on macmini
                return tool(cmd)
            if cmd[1] == "cp" and not Path(cmd[-2]).is_file():  # mc, a download
                Path(cmd[-1]).touch()
            return done
        words = shlex.split(cmd)
        if words[0] == "scp":
            target = words[-1].split(":", 1)[1]
            # As the guard's receiver does: postgres writes it, with the sender's mode.
            assert self.guard(f"scp -t {target}").argv[:3] == ["runuser", "-u", "postgres"]
            assert target not in self.tmp, "scp keeps the mode of a file that is there"
            shutil.copy(words[-2], self.host / Path(target).name)
            self.uploaded_modes.append((self.host / Path(target).name).stat().st_mode & 0o777)
            return done
        remote = words[-1]
        self.guard(remote)
        if self.fail(remote):
            return subprocess.CompletedProcess(cmd, 1, "", "refused")
        args = shlex.split(remote)
        if args[:3] == ["sudo", "-u", "postgres"]:
            args = [str(self.host / Path(a).name) if a.startswith("/tmp/echoport_") else a for a in args[3:]]
            if args[0] == "pg_dump":
                assert PG_BIN is not None
                assert "text" in kwargs
                done = subprocess.run([str(PG_BIN / args[0]), *args[1:]], **{**kwargs, "shell": False})
                self.tmp_during_dump = self.tmp
            else:
                done = tool(args)
        elif args[:2] == ["rm", "-f"]:
            (self.host / Path(args[2]).name).unlink(missing_ok=True)
        elif args[:2] == ["systemctl", "show"]:
            done.stdout = "not-found" if args[-1] in self.missing else "loaded"
        elif args[0] == "systemctl" and args[-1] in self.switches:
            self.actions.append(f"{args[1]} {args[-1]}")
            psql = ["psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-d", "postgres", "-f", "-"]
            done = tool(psql, input=self.switches[args[-1]])
        elif args[0] == "systemctl" and args[-1].endswith("-restore-scrub.service"):
            self.actions.append(f"scrub {self.value()}")
        elif args[0] == "systemctl":
            self.systemctl(args[1], args[-1])
        if self.fail_after(remote):
            return subprocess.CompletedProcess(cmd, 255, "", "connection lost")
        return done

    @property
    def tmp(self) -> list[str]:
        """What lies in the host's /tmp."""
        return [f"/tmp/{path.name}" for path in sorted(self.host.iterdir())]

    def message(self, step: str) -> str:
        return str([e.get("message", "") for e in self.events if e.get("name") == step][-1])

    def restore(self, kind: str = "good") -> int:
        self.dump(self.archive, kind, "--format=custom")
        self.events.clear()
        code: int = self.runner.restore("backups", "t/key.tar.gz", CHECKSUM)
        return code


@pytest.fixture(params=["homepage-staging-backup", "python-podcast-production-db-backup"])
def staging(request: pytest.FixtureRequest, server: Cluster, tmp_path: Path) -> Staging:
    return Staging(server, tmp_path, request.param)


@pytest.mark.parametrize("staging", sorted(STAGING), indirect=True)
def test_a_remote_backup_leaves_no_file_on_the_source(staging: Staging) -> None:
    kept: list[bytes] = []
    archive = staging.runner.tarfile.open

    def keep(path: Path, mode: str) -> Any:
        kept.append((path.parent / f"{staging.name}.dump").read_bytes())
        return archive(path, mode)

    staging.runner.tarfile = types.SimpleNamespace(**{**vars(staging.runner.tarfile), "open": keep})

    assert staging.runner.backup("backups", "t/key", "x") == 0
    assert staging.tmp_during_dump == staging.tmp == []
    assert staging.message("cleanup") == "Temporary files cleaned"
    # The streamed dump holds the data.
    staging.archive.write_bytes(kept[0])
    listing = tool(["pg_restore", "--data-only", "--table=t", "--file=-", str(staging.archive)])
    assert "\noriginal\n" in listing.stdout


@pytest.mark.parametrize("staging", sorted(STAGING), indirect=True)
def test_a_dump_that_breaks_off_fails_the_backup(staging: Staging) -> None:
    staging.fail_after = lambda remote: "pg_dump" in remote  # every byte came, but not its exit code

    assert staging.runner.backup("backups", "t/key", "x") == 1
    assert "pg_dump failed: connection lost" in staging.error


@pytest.mark.parametrize("staging", sorted(STAGING), indirect=True)
def test_the_uploaded_dump_is_private_and_removed(staging: Staging) -> None:
    assert staging.restore() == 0
    assert staging.uploaded_modes == [0o600]
    assert staging.tmp == []


@pytest.mark.parametrize("staging", sorted(STAGING), indirect=True)
@pytest.mark.parametrize("later", ["backup", "restore"])
def test_a_later_run_removes_the_dump_a_restore_left(staging: Staging, later: str) -> None:
    def refuse_last_rm(remote: str) -> bool:
        return remote.startswith("rm ") and bool(staging.tmp)

    staging.fail = refuse_last_rm
    assert staging.restore() == 0  # the restore itself worked
    (left,) = staging.tmp
    assert staging.message("cleanup").startswith("WARNING: could not remove ")
    assert left in staging.message("cleanup")

    staging.fail = lambda remote: False
    if later == "backup":
        shutil.rmtree(staging.base / "run", ignore_errors=True)
        assert staging.runner.backup("backups", "t/key", "x") == 0
    else:
        assert staging.restore() == 0
        assert staging.uploaded_modes == [0o600, 0o600]
    assert staging.tmp == []


def test_private_media_that_cannot_be_removed_is_named() -> None:
    runner = load_runner("python-podcast-production-db-backup")
    stays, gone = (f"/tmp/echoport-pp-private-media.{suffix}" for suffix in ("AAAAAAAA", "BBBBBBBB"))

    def run(cmd: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, int(stays in cmd), "", "refused")

    runner.subprocess = types.SimpleNamespace(**{**vars(subprocess), "run": run})
    left = runner.remove_remote_private_dirs("host.example.invalid", "root", [stays, gone, "/tmp/other"])
    assert left == [f"host.example.invalid:{stays} (remove it by hand)"]
    assert runner.cleanup_message(left) == f"WARNING: could not remove {left[0]}"


@pytest.mark.parametrize(("private_media", "mode"), [(False, 0o600), (True, 0o644)])
def test_without_the_guard_postgres_can_read_the_dump(
    server: Cluster, tmp_path: Path, private_media: bool, mode: int
) -> None:
    """Private media can only be restored on a host without the guard, where the dump belongs to root."""
    staging = Staging(server, tmp_path, "python-podcast-production-db-backup")
    staging.runner.prepare_private_media_restore = lambda directory: None  # none in this archive
    staging.dump(staging.archive, "good", "--format=custom")

    assert staging.runner.restore("backups", "t/key.tar.gz", CHECKSUM, private_media) == 0
    assert staging.uploaded_modes == [mode]


def test_the_restores_of_one_site_use_different_names() -> None:
    names = [load_runner(runner).RESTORE_DUMP for runner in STAGING]
    assert len(set(names)) == len(STAGING)


@pytest.mark.parametrize("staging", sorted(STAGING), indirect=True)
def test_staging_restore_keeps_one_old_database(staging: Staging) -> None:
    assert staging.restore() == 0, staging.error
    assert staging.started_on == ["restored", "restored"]
    assert staging.running()
    if staging.scrubs:
        assert staging.actions.index("scrub restored") < staging.actions.index(f"start {staging.units[0]}")
    assert staging.kept() == [f"{staging.name}_pre_restore"]
    assert not staging.leftovers()
    assert staging.value(staging.kept()[0]) == "original"
    # The nightly run: the kept database is now the one restored before.
    assert staging.restore() == 0, staging.error
    assert staging.kept() == [f"{staging.name}_pre_restore"]
    assert staging.value(staging.kept()[0]) == "restored"


def test_staging_broken_dump_leaves_the_site_running(staging: Staging) -> None:
    assert staging.restore("broken") == 1
    assert staging.actions == []
    assert staging.running()
    assert (staging.live_oid(), staging.value()) == (staging.oid, "original")
    assert not staging.leftovers()


def test_staging_empty_database_is_not_switched_in(staging: Staging) -> None:
    assert staging.restore("empty") == 1
    assert "holds no rows" in staging.error
    assert set(staging.started_on) == {"original"}
    assert staging.running()
    assert staging.live_oid() == staging.oid
    assert not staging.leftovers()


@pytest.mark.parametrize("lost", [False, True])
def test_staging_failure_after_the_switch_returns_the_old_database(staging: Staging, lost: bool) -> None:
    if lost:  # the switch happened, the runner does not know
        staging.fail_after = lambda remote: remote.endswith("-restore-switch.service") and "start" in remote
    else:
        failures = iter([True])  # the first start of the worker
        worker = f"systemctl start {staging.units[-1]}"
        staging.fail = lambda remote: remote == worker and next(failures, False)
    assert staging.restore() == 1
    assert staging.live_oid() == staging.oid
    assert staging.started_on[-1] == "original"
    assert staging.running()
    assert "old database in place" in staging.error
    assert not staging.leftovers()
    assert not staging.kept()


def test_staging_site_stays_stopped_when_the_old_database_cannot_go_back(staging: Staging) -> None:
    staging.fail = lambda remote: (
        (remote.endswith("-restore-switch-back.service") and "start" in remote)
        or remote == f"systemctl start {staging.units[-1]}"
    )
    assert staging.restore() == 1
    assert set(staging.state.values()) == {"inactive"}
    assert "rollback failed" in staging.error
    assert f"{staging.name}_pre_restore" in staging.error
    assert staging.value(f"{staging.name}_pre_restore") == "original"


def test_staging_site_stays_stopped_when_a_unit_does_not_start_again(staging: Staging) -> None:
    assert staging.restore() == 0
    worker = staging.units[-1]
    staging.fail = lambda remote: remote in (f"systemctl stop {worker}", f"systemctl start {worker}")
    staging.actions.clear()
    assert staging.restore() == 1
    assert staging.state[staging.units[0]] == "inactive"
    # No switch happened: the kept database is the earlier restore's old copy.
    assert f"the old database is {staging.name}, unchanged" in staging.error
    assert f"{worker} was not stopped" in staging.error


def test_staging_restores_of_one_site_exclude_each_other(staging: Staging) -> None:
    with staging.runner.restore_lock():
        assert staging.restore() == 1
        assert "another restore" in staging.error
        assert staging.actions == []
        assert staging.live_oid() == staging.oid
    assert staging.restore() == 0, staging.error


def test_staging_a_failure_before_the_switch_keeps_the_previous_copy_out(staging: Staging) -> None:
    """The kept database of an earlier restore is not this restore's old one."""
    assert staging.restore() == 0
    oid = staging.live_oid()
    staging.fail = lambda remote: remote == f"systemctl stop {staging.units[-1]}"
    assert staging.restore() == 1
    assert staging.live_oid() == oid
    assert staging.running()
    staging.fail = lambda remote: "dropdb" in remote and "_pre_restore" in remote
    assert staging.restore() == 1
    assert staging.live_oid() == oid
    assert staging.running()


def test_staging_without_the_switch_units_nothing_happens(staging: Staging) -> None:
    staging.missing = set(staging.switches)
    assert staging.restore() == 1
    assert "deploy the site first" in staging.error
    assert staging.actions == []
    assert staging.live_oid() == staging.oid


# -- the mail runners ----------------------------------------------------------------

MAIL_SCHEMA = """
CREATE TABLE admin (username varchar(255) PRIMARY KEY, password varchar(255) NOT NULL,
    created timestamptz NOT NULL DEFAULT now(), modified timestamptz NOT NULL DEFAULT now(),
    active boolean NOT NULL DEFAULT true);
CREATE TABLE domain_admins (username varchar(255) NOT NULL, domain varchar(255) NOT NULL,
    created timestamptz NOT NULL DEFAULT now(), active boolean NOT NULL DEFAULT true, CHECK (domain <> 'refused.org'));
CREATE TABLE config (name varchar(20), value varchar(20));
INSERT INTO config VALUES ('version', '1851');
INSERT INTO admin (username, password) VALUES ('a@example.org', 'original');
"""


class Mail:
    """postfixadmin-backup or snappymail-backup with nginx and php-fpm replaced."""

    def __init__(self, server: Cluster, base: Path, name: str) -> None:
        self.server, self.name, self.base = server, name, base
        self.events: list[dict[str, Any]] = []
        self.running = {"nginx": True, "php-fpm": True}
        self.started_on: list[str] = []
        self.fail: Callable[[list[str]], bool] = lambda args: False
        self.stage, self.work, live = base / "stage", base / "work", base / "live"
        for path in (self.stage, self.work, live):
            path.mkdir()
        self.runner = r = load_runner(name)
        r._emit = self.events.append
        r.validate_config_paths = lambda *args: None
        r.ensure_binaries = lambda: None
        r.disk_space_precheck = lambda *args: None
        r.verify_checksum_manifest = lambda *args: None
        r.calculate_sha256 = lambda path: CHECKSUM
        r.detect_php_service = lambda: "php-fpm"
        r.wait_service_active = lambda *args: None
        r.run_health_check = lambda: None
        r.create_run_dir = self.run_dir
        r.safe_extract_tarball = self.extract
        r.run_cmd = self.command
        r.NGINX_SITE, r.TRAEFIK_CONFIG = str(live / "nginx.conf"), str(live / "traefik.yml")
        pool = live / "pool.conf"
        r.pool_file_for_service = r.get_php_pool_file = lambda service: pool
        for path in (Path(r.NGINX_SITE), Path(r.TRAEFIK_CONFIG), pool):
            path.write_text("original")
        if name == "postfixadmin-backup":
            self.server.sql("CREATE DATABASE mail;")
            self.server.sql(MAIL_SCHEMA, db="mail")
            r.CONFIG_FILE = str(live / "config.local.php")
            Path(r.CONFIG_FILE).write_text("original")
            r.read_db_credentials = lambda: {}
            r.psql_env = lambda creds: {**os.environ, "PGDATABASE": "mail"}
            self.archive([{"username": "a@example.org", "password": "restored"}], [])
        else:
            r.APP_DIR, r.DATA_DIR = str(live / "app"), str(live / "data")
            for tree, root in ((live, ("app", "data")), (self.stage / "data", ("snappymail-app", "snappymail-data"))):
                for part in root:
                    (tree / part / "_data_").mkdir(parents=True)
                    (tree / part / "_data_" / "value").write_text("original" if tree == live else "restored")
            (self.stage / "data" / "snappymail-app" / "index.php").touch()
            (live / "app" / "data").symlink_to(live / "data")
            r.rsync_dir = self.rsync

    def extract(self, archive: Path, target: Path) -> list[str]:
        shutil.copytree(self.stage, target, dirs_exist_ok=True)
        return []

    def archive(self, admins: list[dict[str, Any]], domain_admins: list[dict[str, Any]]) -> None:
        for name in ("config.local.php", "nginx-postfixadmin.conf", "php-postfixadmin.conf"):
            (self.stage / "config").mkdir(exist_ok=True)
            (self.stage / "config" / name).write_text("restored")
        (self.stage / "db").mkdir(exist_ok=True)
        (self.stage / "db" / "admin.json").write_text(json.dumps(admins))
        (self.stage / "db" / "domain_admins.json").write_text(json.dumps(domain_admins))
        tables = {"tables": ["admin", "domain_admins"], "schema_version": 1851}
        (self.stage / "manifest.json").write_text(json.dumps({"db": tables}))

    def run_dir(self, prefix: str) -> Path:
        path = self.work / f"locked-{prefix}1"
        path.mkdir()
        return path

    def rsync(self, src: Path, dst: Path, **kwargs: Any) -> None:
        if self.fail(["rsync", str(src), str(dst)]):
            (dst / "_data_" / "value").write_text("half")
            raise RuntimeError("rsync broke off")
        for path in src.rglob("value"):
            target = dst / path.relative_to(src)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(path, target)

    def command(self, args: list[str], check: bool = True, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        done = subprocess.CompletedProcess(args, 0, "", "")
        if self.fail(args):
            done = subprocess.CompletedProcess(args, 1, "", "refused")
        elif args[0] == "psql":
            done = tool(args, input=kwargs.get("stdin"), env=kwargs.get("env"))
        elif args[:2] == ["systemctl", "is-active"]:
            done.stdout = "active" if self.running[args[-1]] else "inactive"
        elif args[0] == "systemctl":
            self.running[args[-1]] = args[1] == "start"
            if args[1] == "start":
                self.started_on.append(self.state())
        elif args[1:2] == ["cp"]:
            Path(args[-1]).touch()
        if check and done.returncode:
            raise subprocess.CalledProcessError(done.returncode, args, done.stdout, done.stderr)
        return done

    def state(self) -> str:
        if self.name == "postfixadmin-backup":
            rows = self.server.sql("SELECT username || '=' || password FROM admin ORDER BY 1;", db="mail").split()
            rows += self.server.sql(
                "SELECT username || '@' || domain FROM domain_admins ORDER BY 1;", db="mail"
            ).split()
            return " ".join([*rows, Path(self.runner.CONFIG_FILE).read_text()])
        return (Path(self.runner.DATA_DIR) / "_data_" / "value").read_text()

    def restore(self) -> str:
        """The error of the reported result ("" after a success)."""
        code = self.runner.restore_flow(dict(ENV))
        (message,) = [e["message"] for e in self.events if e.get("name") == "result"]
        error = json.loads(message.removeprefix("ECHOPORT_RESULT:")).get("error", "")
        assert bool(error) == bool(code)
        return str(error)

    def unhealthy(self) -> None:
        checks = iter([False])

        def check() -> None:
            if not next(checks, True):
                raise RuntimeError("health check failed")

        self.runner.run_health_check = check


ORIGINAL = {"postfixadmin-backup": "a@example.org=original original", "snappymail-backup": "original"}
RESTORED = {"postfixadmin-backup": "a@example.org=restored restored", "snappymail-backup": "restored"}


@pytest.fixture(params=["postfixadmin-backup", "snappymail-backup"])
def mail(request: pytest.FixtureRequest, server: Cluster, tmp_path: Path) -> Mail:
    return Mail(server, tmp_path, request.param)


def test_mail_restore(mail: Mail) -> None:
    assert mail.restore() == ""
    assert mail.state() == RESTORED[mail.name]
    assert all(mail.running.values())
    assert not list(mail.work.iterdir())


def test_mail_failed_health_check_returns_the_old_state(mail: Mail) -> None:
    mail.unhealthy()
    assert "rollback executed" in mail.restore()
    assert mail.state() == mail.started_on[-1] == ORIGINAL[mail.name]
    assert all(mail.running.values())
    assert not list(mail.work.iterdir())


def test_mail_services_stay_stopped_after_a_failed_rollback(mail: Mail) -> None:
    def broken(args: list[str]) -> bool:
        # The restore fails, and so does putting the old state back.
        if args[0] == "psql":
            return "--single-transaction" in args and mail.state() == RESTORED[mail.name]
        return args[0] == "rsync" and args[-1] == mail.runner.DATA_DIR

    mail.fail = broken
    if mail.name == "postfixadmin-backup":
        mail.unhealthy()
    error = mail.restore()
    assert "rollback failed" in error
    assert "stay stopped" in error
    assert mail.running == {"nginx": False, "php-fpm": False}
    (snapshot,) = mail.work.iterdir()
    assert str(snapshot) in error
    assert any(path.is_file() and "original" in path.read_text() for path in snapshot.rglob("*"))


def test_mail_services_stop_when_the_rollback_is_not_healthy(mail: Mail) -> None:
    def check() -> None:
        raise RuntimeError("health check failed")

    mail.runner.run_health_check = check
    error = mail.restore()
    assert "rollback failed" in error
    assert "stay stopped" in error
    assert mail.state() == ORIGINAL[mail.name]
    assert mail.running == {"nginx": False, "php-fpm": False}
    (snapshot,) = mail.work.iterdir()
    assert str(snapshot) in error


def test_mail_failed_rollback_names_a_service_that_does_not_stop(mail: Mail) -> None:
    def check() -> None:
        raise RuntimeError("health check failed")

    mail.runner.run_health_check = check
    started: list[str] = []

    def stuck(args: list[str]) -> bool:
        started.extend(args[1:2] if args[-1] == "nginx" else [])
        return args == ["systemctl", "stop", "nginx"] and started.count("start") > 1

    mail.fail = stuck
    error = mail.restore()
    assert "could not stop nginx;" in error
    assert "stay stopped" not in error


def test_snappymail_archive_without_the_app_changes_nothing(server: Cluster, tmp_path: Path) -> None:
    mail = Mail(server, tmp_path, "snappymail-backup")
    (mail.stage / "data" / "snappymail-app" / "index.php").unlink()
    assert "missing: data/snappymail-app/index.php" in mail.restore()
    assert mail.started_on == []
    assert mail.state() == "original"


def test_mail_failure_before_a_change_starts_the_services_again(mail: Mail) -> None:
    mail.runner.create_safety_snapshot = lambda *args: mail.runner.run_cmd(["false-snapshot"])
    mail.fail = lambda args: args == ["false-snapshot"]
    assert mail.restore() == "refused"
    assert mail.state() == ORIGINAL[mail.name]
    assert all(mail.running.values())


@pytest.fixture
def postfixadmin(server: Cluster, tmp_path: Path) -> Mail:
    return Mail(server, tmp_path, "postfixadmin-backup")


def test_postfixadmin_restores_every_row_or_none(postfixadmin: Mail) -> None:
    postfixadmin.archive(
        [{"username": "a@example.org", "password": "secret-hash"}, {"username": "b@example.org", "password": "x"}],
        [{"username": "b@example.org", "domain": "refused.org", "active": True}],
    )
    assert "violates check constraint" in postfixadmin.restore()
    assert set(postfixadmin.started_on) == {ORIGINAL["postfixadmin-backup"]}
    assert postfixadmin.state() == ORIGINAL["postfixadmin-backup"]


def test_postfixadmin_rollback_removes_the_rows_the_restore_added(postfixadmin: Mail) -> None:
    postfixadmin.archive(
        [{"username": "a@example.org", "password": "it's :x \\ $1"}, {"username": "b@example.org", "password": "x"}],
        [{"username": "b@example.org", "domain": "example.org", "active": True}],
    )
    postfixadmin.unhealthy()
    assert "rollback executed" in postfixadmin.restore()
    assert "it's :x \\ $1".replace(" ", "") in postfixadmin.started_on[0].replace(" ", "")
    assert postfixadmin.state() == ORIGINAL["postfixadmin-backup"]


def test_postfixadmin_errors_do_not_quote_password_hashes(postfixadmin: Mail) -> None:
    postfixadmin.archive([{"username": "a@example.org", "password": "secret-hash", "active": None}], [])
    postfixadmin.restore()
    assert "secret-hash" not in json.dumps(postfixadmin.events)


# -- early failures, interrupts and what a rollback removes, all four runners -------


def test_paperless_starts_every_service_when_the_first_does_not(server: Cluster, tmp_path: Path) -> None:
    site = Local(server, tmp_path, "paperless-backup")
    first, *others = site.units
    create = site.runner.create_safety_snapshot

    def snapshot(path: Path, components: dict[str, bool], live: list[str] | None = None) -> None:
        create(path, components, live)
        if live is None:  # the one after the stop
            raise RuntimeError("snapshot failed")

    site.runner.create_safety_snapshot = snapshot
    site.fail = lambda args: args == ["systemctl", "start", first]
    assert site.restore() == 1
    assert site.state == {first: "inactive", **dict.fromkeys(others, "active")}
    assert "snapshot failed; service start failed" in site.error
    assert first in site.error


@pytest.mark.parametrize("broken", ["nginx", "php-fpm"])
def test_mail_reports_a_service_that_does_not_start_again(mail: Mail, broken: str) -> None:
    mail.runner.create_safety_snapshot = lambda *args: mail.runner.run_cmd(["snapshot"])
    mail.fail = lambda args: args in (["snapshot"], ["systemctl", "start", broken])
    assert f"not running again: {broken}" in mail.restore()
    assert mail.running == {"nginx": broken != "nginx", "php-fpm": broken != "php-fpm"}


@pytest.mark.parametrize("unit", ["nginx", "php-fpm"])
def test_mail_starts_a_service_again_whose_stop_failed_but_took_effect(mail: Mail, unit: str) -> None:
    def fail(args: list[str]) -> bool:
        if args == ["systemctl", "stop", unit]:
            mail.running[unit] = False
            return True
        return False

    mail.fail = fail
    assert mail.restore() == "refused"
    assert all(mail.running.values())
    assert mail.state() == ORIGINAL[mail.name]


def test_mail_leaves_a_service_stopped_that_did_not_run(mail: Mail) -> None:
    mail.running["nginx"] = False
    mail.runner.create_safety_snapshot = lambda *args: mail.runner.run_cmd(["snapshot"])
    mail.fail = lambda args: args == ["snapshot"]
    assert mail.restore() == "refused"
    assert mail.running == {"nginx": False, "php-fpm": True}


def interrupted(*args: Any, **kwargs: Any) -> None:
    raise KeyboardInterrupt


@pytest.mark.parametrize("moment", ["before", "after"])
def test_mail_interrupt(mail: Mail, moment: str) -> None:
    """Before the first change both services run again, after it both stay stopped and the snapshot stays."""
    setattr(mail.runner, "create_safety_snapshot" if moment == "before" else "run_health_check", interrupted)
    with pytest.raises(KeyboardInterrupt):
        mail.restore()
    assert set(mail.running.values()) == {moment == "before"}
    assert len(list(mail.work.iterdir())) == (moment == "after")


@pytest.mark.parametrize("moment", ["before", "after"])
def test_paperless_interrupt(server: Cluster, tmp_path: Path, moment: str) -> None:
    site = Local(server, tmp_path, "paperless-backup")
    setattr(site.runner, "hold_safety_snapshot" if moment == "before" else "run_health_check", interrupted)
    with pytest.raises(KeyboardInterrupt):
        site.restore()
    assert site.running() == (moment == "before")
    assert set(site.state.values()) == {"active" if moment == "before" else "inactive"}
    assert len(list(site.work.iterdir())) == (moment == "after")


@pytest.mark.parametrize("name", ["fastdeploy-backup", "paperless-backup", "postfixadmin-backup", "snappymail-backup"])
def test_a_rollback_removes_a_route_that_only_the_restore_created(server: Cluster, tmp_path: Path, name: str) -> None:
    site: Local | Mail
    if name in ORIGINAL:
        site = Mail(server, tmp_path, name)
        route = Path(site.runner.TRAEFIK_CONFIG)
        route.unlink()
        archived = site.stage / "config" / f"traefik-{name.split('-')[0]}.yml"
    else:
        site = Local(server, tmp_path, name)
        route = Path(site.runner.TRAEFIK_CONFIG_PATH)
        archived = site.stage / "traefik" / f"{name.split('-')[0]}.yml"
    archived.parent.mkdir(parents=True, exist_ok=True)
    archived.write_text("restored")
    seen: list[bool] = []

    def check() -> None:
        seen.append(route.exists())
        if len(seen) == 1:
            raise RuntimeError("health check failed")

    site.runner.run_health_check = check
    site.restore()
    assert seen[0] is True
    assert [e["state"] for e in site.events if e.get("name") == "rollback"][-1] == "success"
    assert not route.exists()


class Consume(Local):
    """Paperless with a consume directory in the archive, none in today's settings, and real rsync."""

    def __init__(self, server: Cluster, base: Path) -> None:
        rsync = load_runner("paperless-backup").rsync_dir
        super().__init__(server, base, "paperless-backup")
        assert self.runner.INCLUDE_CONSUME is False
        self.runner.rsync_dir = rsync
        self.consume = base / "live" / "consume"
        self.runner.CONSUME_PATH = str(self.consume)
        self.consume.mkdir()
        (self.consume / "new scan.pdf").write_text("not in Paperless yet")
        archived = self.stage / "storage" / "consume"
        archived.mkdir(parents=True)
        (archived / "old scan.pdf").write_text("archived")

    def extract(self, archive: Path, target: Path) -> list[str]:
        super().extract(archive, target)
        (target / "manifest.json").write_text(json.dumps({"components": {"consume": True}}))
        return []

    def scans(self) -> list[str]:
        return sorted(path.name for path in self.consume.iterdir())


def test_paperless_restore_keeps_a_scan_that_is_not_in_paperless_yet(server: Cluster, tmp_path: Path) -> None:
    site = Consume(server, tmp_path)
    assert site.restore() == 0, site.error
    assert site.scans() == ["new scan.pdf", "old scan.pdf"]
    assert "WARNING" not in json.dumps(site.events)


def test_paperless_restore_does_not_replace_a_scan_of_the_same_name(server: Cluster, tmp_path: Path) -> None:
    """Scanners start their numbering again."""
    site = Consume(server, tmp_path)
    (site.consume / "old scan.pdf").write_text("another document")
    assert site.restore() == 0, site.error
    assert (site.consume / "old scan.pdf").read_text() == "another document"
    (finish,) = [e["message"] for e in site.events if e.get("event") == "finish"]
    assert finish.endswith("the archived one was left out: old scan.pdf")


def test_paperless_rollback_keeps_a_scan_that_came_in_meanwhile(server: Cluster, tmp_path: Path) -> None:
    site = Consume(server, tmp_path)

    def check() -> None:
        # Paperless on the restored data read one document, the scanner brought another.
        (site.consume / "new scan.pdf").unlink()
        (site.consume / "late scan.pdf").write_text("uploaded during the restore")
        raise RuntimeError("health check failed")

    site.runner.run_health_check = check
    assert site.restore() == 1
    assert "rollback failed" not in site.error
    assert site.scans() == ["late scan.pdf", "new scan.pdf"]


@pytest.mark.parametrize("healthy", [True, False])
def test_paperless_reads_consume_only_on_checked_data(server: Cluster, tmp_path: Path, healthy: bool) -> None:
    """A document the consumer read during the check would go with the rollback."""
    site = Local(server, tmp_path, "paperless-backup")
    consumer = site.runner.CONSUMER
    assert consumer in site.units
    states: list[dict[str, str]] = []

    def check() -> None:
        states.append(dict(site.state))
        if not healthy:
            raise RuntimeError("health check failed")

    site.runner.run_health_check = check
    assert site.restore() == (0 if healthy else 1)
    assert states == [{unit: "inactive" if unit == consumer else "active" for unit in site.units}]
    assert site.running()
    assert site.value() == ("restored" if healthy else "original")


@pytest.mark.parametrize("existed", [True, False])
def test_paperless_rollback_returns_a_directory_the_settings_leave_out(
    server: Cluster, tmp_path: Path, existed: bool
) -> None:
    site = Consume(server, tmp_path)
    if not existed:
        shutil.rmtree(site.consume)
    site.unhealthy()
    assert site.restore() == 1
    assert "rollback failed" not in site.error
    assert site.scans() == (["new scan.pdf"] if existed else [])


def finish_message(mail: Mail) -> str:
    (event,) = [e for e in mail.events if e.get("event") == "finish"]
    return str(event["message"])


def domain_admins(mail: Mail) -> list[str]:
    return mail.server.sql(
        "SELECT username || '@' || domain || '=' || active FROM domain_admins ORDER BY 1;", db="mail"
    ).split()


def test_postfixadmin_restores_active_and_names_what_the_archive_lacks(postfixadmin: Mail) -> None:
    postfixadmin.server.sql(
        "INSERT INTO admin (username, password) VALUES ('new@example.org', 'x');"
        "INSERT INTO domain_admins (username, domain, active) VALUES"
        " ('a@example.org', 'example.org', false), ('new@example.org', 'example.net', true);",
        db="mail",
    )
    postfixadmin.archive(
        [{"username": "a@example.org", "password": "restored"}],
        [{"username": "a@example.org", "domain": "example.org", "active": True}],
    )
    assert postfixadmin.restore() == ""
    # Postfix and Dovecot share the database: nothing is deleted, the operator decides.
    assert domain_admins(postfixadmin) == ["a@example.org@example.org=true", "new@example.org@example.net=true"]
    warning = "WARNING: not in the archive, left in place: admin new@example.org, new@example.org for example.net"
    assert finish_message(postfixadmin).endswith(warning)


def test_postfixadmin_without_extra_rows_has_no_warning(postfixadmin: Mail) -> None:
    assert postfixadmin.restore() == ""
    assert finish_message(postfixadmin) == "Restore completed"


def test_postfixadmin_rollback_returns_active(postfixadmin: Mail) -> None:
    postfixadmin.server.sql(
        "INSERT INTO domain_admins (username, domain, active) VALUES ('a@example.org', 'example.org', false);",
        db="mail",
    )
    postfixadmin.archive(
        [{"username": "a@example.org", "password": "restored"}],
        [{"username": "a@example.org", "domain": "example.org", "active": True}],
    )
    postfixadmin.unhealthy()
    assert "rollback executed" in postfixadmin.restore()
    assert domain_admins(postfixadmin) == ["a@example.org@example.org=false"]


# -- SIGTERM: like an error, not like Ctrl-C ----------------------------------------


@pytest.fixture
def own_process_again() -> Iterator[None]:
    with own_process():
        yield


def end_run(host: Local | Mail, moment: str) -> None:
    """The signal arrives when the first service has stopped, at the health check, or with the result."""
    r = host.runner
    r.fail_on_sigterm()
    end = first(terminate)
    if moment == "stop":
        command = r.run_cmd

        def run_cmd(args: list[str], **kwargs: Any) -> Any:
            done = command(args, **kwargs)
            if args[:2] == ["systemctl", "stop"]:
                end()
            return done

        r.run_cmd = run_cmd
    elif moment == "health check":
        r.run_health_check = end
    else:
        emit = r.emit_result

        def emit_result(*args: Any, **kwargs: Any) -> None:
            end()
            emit(*args, **kwargs)

        r.emit_result = emit_result


@pytest.mark.usefixtures("own_process_again")
@pytest.mark.parametrize("moment", ["stop", "health check", "result"])
def test_a_terminated_local_restore(local: Local, moment: str) -> None:
    end_run(local, moment)
    assert local.restore() == (moment != "result")
    assert local.running()
    assert local.value() == ("restored" if moment == "result" else "original")
    assert local.file.read_text() == local.value()
    assert (ENDED in local.error) == (moment != "result")
    assert not local.leftovers()


@pytest.mark.usefixtures("own_process_again")
@pytest.mark.parametrize("moment", ["stop", "health check", "result"])
def test_a_terminated_mail_restore(mail: Mail, moment: str) -> None:
    end_run(mail, moment)
    error = mail.restore()
    assert (ENDED in error) == (moment != "result")
    assert mail.running == {"nginx": True, "php-fpm": True}
    assert mail.state() == (RESTORED if moment == "result" else ORIGINAL)[mail.name]


@pytest.mark.usefixtures("own_process_again")
@pytest.mark.parametrize("staging", sorted(STAGING), indirect=True)
@pytest.mark.parametrize("moment", ["stop", "switch", "start", "rm"])
def test_a_terminated_staging_restore(staging: Staging, moment: str) -> None:
    """After the units stopped, during the switch (which is awaited), at the start, or in the final cleanup."""
    staging.runner.fail_on_sigterm()
    end = first(terminate)
    word = {"switch": "-restore-switch.service", "rm": "rm -f"}.get(moment, f"systemctl {moment} {staging.units[0]}")

    def signal_after(remote: str) -> bool:
        if word in remote and "show" not in remote and (moment != "rm" or bool(staging.started_on)):
            end()
        return False

    staging.fail_after = signal_after
    finished = moment == "rm"
    assert staging.restore() == (not finished)
    assert (ENDED in staging.error) == (not finished)
    assert staging.value() == ("restored" if finished else "original")
    assert staging.running()
    assert staging.tmp == []
    assert not staging.leftovers()
