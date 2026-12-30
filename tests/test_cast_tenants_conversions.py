"""cast_tenants: photos and videos by Mediahelm, with a key of its own for each site and no process for idle ones."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from ops_deploy.core.secrets import SecretContent, SecretRef, SecretValues
from ops_deploy.services.cast_tenants import cli, conversions, site, status
from ops_deploy.services.cast_tenants.config import CastTenantsConfig, HostMediahelm, HostSettings, SourceDir
from ops_deploy.services.cast_tenants.deploy import deploy_cast_tenants
from ops_deploy.testing import run_deploy_fake
from tests import fakehost
from tests.test_cast_tenants import KEY, _host, settings, tenant
from tests.test_cast_tenants_access import SITE, Hosting, world
from tests.test_cast_tenants_site_id import EMAIL, ONE, TWO, Management, add, management

__all__ = ["management", "world"]

# The same example is in the tests of Mediahelm: what one signs, the other takes.
SECRET = "0123456789012345678901234567890123456789012"
NUMBER = "0b7f3c1e-5d2a-4c68-9e41-7a1d2f6b8c90"
SIGNATURE = "138772a964c688000f3abf186a7c6cfa87c5e285c9aa12d4118c9065cb29764c"
ACCESS = {"api_base": "https://mediahelm.example.org", "group": "pdcst_staging"}
MEDIAHELM = HostMediahelm(**ACCESS, secret_mark="0" * 16)

TABLES = """
CREATE TABLE django_tasks_database_dbtaskresult
    (status varchar, enqueued_at datetime, run_after datetime NOT NULL, backend_name varchar);
CREATE TABLE cast_conversionjob (state varchar, created_at datetime)
"""


def task(minutes: float = 0, backend: str = "cast_conversions", status: str = "READY") -> str:
    """What django-cast has queued so many minutes ago, to be done at once."""

    enqueued = f"datetime('now', '-{minutes} minutes') || '.123456'"
    values = f"'{status}', {enqueued}, '9999-01-01 00:00:00', '{backend}'"
    return f"INSERT INTO django_tasks_database_dbtaskresult VALUES ({values})"


def next_look(minutes: float) -> str:
    after = f"datetime('now', '{minutes} minutes') || '.123456'"
    return (
        f"INSERT INTO django_tasks_database_dbtaskresult VALUES ('READY', '2020-01-01 00:00:00', {after},"
        " 'cast_conversions')"
    )


def job(state: str = "waiting", created: str = "2026-12-29 10:00:00.123456") -> str:
    return f"INSERT INTO cast_conversionjob VALUES ('{state}', '{created}')"


class Host:
    """Some sites with real databases; systemd only notes what it should start."""

    def __init__(self, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.base = base
        self.report = base / "conversions.json"
        self.commands: list[list[str]] = []
        self.at_work: list[str] = []
        self.locked = False
        (base / "tenants").mkdir()
        self.store = cli.Store(base)
        self.write_settings(mediahelm=MEDIAHELM)
        monkeypatch.setattr(site, "home", lambda t: base / t.slug)
        monkeypatch.setattr(site, "RELEASES", base / "releases")
        place = base / "releases" / self.settings.release / "hosting/management/commands"
        place.mkdir(parents=True)
        (place / "run_conversions.py").touch()
        real = subprocess.run

        def run(command: Any, **options: Any) -> Any:
            self.commands.append(command)
            if command[:2] == ["systemctl", "list-units"]:
                lines = [f"{unit}.service loaded active running Text of {unit}\n" for unit in self.at_work]
                return subprocess.CompletedProcess(command, 0, "".join(lines))
            # Nobody can suspend or remove the site between the last look at its record and this.
            assert self.locked
            if "-I" in command:  # the site's account; the script itself is the real one
                return real([sys.executable, *command[command.index("-I") :]], **options)
            assert command[0] == "systemd-run"
            return subprocess.CompletedProcess(command, 0)

        monkeypatch.setattr(subprocess, "run", run)

    def write_settings(self, **changes: Any) -> None:
        self.settings: HostSettings = settings(**changes)
        (self.base / "config.json").write_text(self.settings.model_dump_json())

    def add(self, slug: str, *statements: str, tables: str = TABLES, key: bool = True, **changes: Any) -> None:
        port = 20000 + len(self.store.all())
        self.store.save(tenant(slug=slug, **{"port": port, "applied": self.settings.digest, **changes}))
        env = "CAST_MEDIAHELM_API_KEY=pdcst_staging.fixture\n" if key else "A=b\n"
        (self.store.tenants / f"{slug}.env").write_text(env)
        (self.base / slug).mkdir()
        self.sql(slug, "PRAGMA journal_mode=WAL", tables, *statements)

    def sql(self, slug: str, *statements: str) -> None:
        with closing(sqlite3.connect(self.base / slug / "db.sqlite3")) as database:
            database.executescript(";".join(statements))

    @contextmanager
    def lock(self) -> Iterator[None]:
        self.locked = True
        yield
        self.locked = False

    def look(self) -> list[str]:
        """The sites that got a run."""

        self.commands.clear()
        assert conversions.look_after_all(self.store, self.lock, report=self.report) == 0
        units = [part for command in filter(self.starts, self.commands) for part in command if "--unit=" in part]
        return [unit.removeprefix("--unit=cast-conversions-") for unit in units]

    @staticmethod
    def starts(command: list[str]) -> bool:
        return command[0] == "systemd-run"

    def late(self) -> str:
        return status.late(self.report, time.time(), "the photos and videos")


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Host:
    return Host(tmp_path, monkeypatch)


# --- which sites get a run ---


def test_only_sites_with_something_due_get_a_run(host: Host) -> None:
    host.add("quiet")
    host.add("later", next_look(+1), job())
    host.add("transcripts", task(5, backend="cast_transcripts"))
    host.add("ended", task(5, status="SUCCESSFUL"), job("done"))
    host.add("new", task(1), job())
    host.add("due", next_look(-2), job("running"), shared=True)
    host.add("copy", task(3), check_copy=True)  # somebody looks at a photo there
    assert host.look() == ["copy", "due", "new"]
    assert host.late() == ""


def test_nothing_starts_where_nothing_may_happen(host: Host) -> None:
    host.add("suspended", task(90), job(), suspended=True)
    host.add("no-number", task(90), key=False)
    host.add("importing", task(), importing=True)
    host.add("replacing", task(), replacing="replacing-20261229T120000")
    host.add("restored", task(), restored="private")
    host.add("old-release", task(), applied="other")
    assert host.look() == []
    assert host.late() == ""
    # Nobody even reads the database of the first two.
    asked = {Path(command[-1]).parent.name for command in host.commands if "-I" in command}
    assert asked == {"importing", "replacing", "restored", "old-release"}


def test_a_site_that_was_suspended_meanwhile_is_left_alone(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    host.add("one", task())
    ask = conversions.ask

    def suspended_after(asked: Any, settings: HostSettings) -> Any:
        need = ask(asked, settings)
        host.store.save(asked.model_copy(update={"suspended": True}))
        return need

    monkeypatch.setattr(conversions, "ask", suspended_after)
    assert host.look() == []


def test_a_site_at_work_is_left_alone_and_few_run_at_once(host: Host) -> None:
    for number in range(1, 7):
        host.add(f"site-{number}", task(number))
    host.at_work = ["cast-conversions-site-6"]
    assert host.look() == ["site-5", "site-4", "site-3"]


def test_without_access_or_command_nobody_is_asked(host: Host) -> None:
    host.add("one", task(90))
    for changes in ({"mediahelm": MEDIAHELM, "release": "c" * 40}, {}):  # from before the command; no Mediahelm
        host.write_settings(**changes)
        assert host.look() == []
        assert host.commands == []
        assert host.late() == ""


def test_a_run_has_the_sandbox_of_the_site_and_a_limit_of_its_own(host: Host) -> None:
    host.add("one", task())
    host.look()
    (command,) = filter(host.starts, host.commands)
    assert command[-3:] == [f"{site.release_dir(host.settings)}/.venv/bin/python", "manage.py", "run_conversions"]
    given = [part.removeprefix("--property=") for part in command if part.startswith("--property=")]
    assert len({part.split("=")[0] for part in given}) == len(given)
    assert {"User=cast-20000", "MemoryMax=512M", "RuntimeMaxSec=900", "ProtectSystem=strict"} <= set(given)
    assert "EnvironmentFile=/etc/cast-tenants/tenants/one.env" in given
    assert "fixture" not in " ".join(command)  # the key


# --- the monitoring ---


def test_what_nobody_works_on_is_reported(host: Host) -> None:
    host.add("stuck", task(40))
    host.add("other-tables", tables="CREATE TABLE t (v)")
    host.add("old-tables", tables="CREATE TABLE t (v)", applied="interrupted")
    # The first look starts a run, which may help.
    assert host.look() == ["stuck"]
    assert host.late() == ""
    host.look()
    assert host.late() == "2: other-tables, stuck"
    host.at_work = ["cast-conversions-stuck"]
    for _ in range(2):
        host.look()
        assert host.late() == "1: other-tables"
    host.at_work = []
    host.look()
    assert host.late() == "2: other-tables, stuck"


def test_orders_that_wait_for_mediahelm_for_hours_are_reported(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    """The runs look again and again, so nothing is overdue. Only the order itself is old."""

    host.add("one", next_look(+1), job(created="2026-12-29 10:00:00.1"), job(created="2026-12-29 11:00:00.1"))
    now, clock = time.time(), [0.0]
    monkeypatch.setattr(time, "time", lambda: now + clock[0] * 3600)

    def late_after(hours: float) -> bool:
        clock[0] = hours
        host.look()
        return bool(json.loads(host.report.read_text())["late"])

    # Counted from the first look, not from the order: that may be from before a suspension.
    assert [late_after(hours) for hours in (0, 5.9, 6.1)] == [False, False, True]
    host.at_work = ["cast-conversions-one"]  # which runs every two minutes, and changes nothing
    assert late_after(6.2)
    host.sql("one", "UPDATE cast_conversionjob SET state = 'done' WHERE created_at < '2026-12-29 11'")
    assert not late_after(6.3)
    assert late_after(12.4)
    host.store.save(host.store.load("one").model_copy(update={"suspended": True}))  # type: ignore[union-attr]
    assert not late_after(12.5)
    host.store.save(host.store.load("one").model_copy(update={"suspended": False}))  # type: ignore[union-attr]
    assert not late_after(20)
    assert late_after(26.1)


def test_the_monitoring_hears_when_nobody_looks(host: Host) -> None:
    assert host.late() == "nobody has looked at the photos and videos yet"


# --- the key ---


def key(store: cli.Store, slug: str = SITE) -> str:
    return store._value(tenant(slug=slug), "CAST_MEDIAHELM_API_KEY")


def test_the_key_is_the_one_that_mediahelm_expects() -> None:
    assert site.mediahelm_env(settings(mediahelm=MEDIAHELM), SECRET, NUMBER) == {
        "CAST_MEDIAHELM_API_BASE": "https://mediahelm.example.org",
        "CAST_MEDIAHELM_API_KEY": f"pdcst_staging.{NUMBER}.{SIGNATURE}",
    }


@pytest.mark.parametrize("number", ["", cli.UNKNOWN, NUMBER.upper(), f"{NUMBER}\n", NUMBER[:-1], f" {NUMBER}"])
def test_without_a_number_there_is_no_key(host: Host, number: str) -> None:
    (host.base / "mediahelm-site-secret").write_text(f"{SECRET}\n")
    env = host.store.environment(tenant(), host.settings, "s" * 50, number).reveal().decode()
    assert "MEDIAHELM" not in env


def test_only_a_host_with_access_and_a_release_that_can_use_it_gives_keys(host: Host) -> None:
    def names() -> set[str]:
        env = host.store.environment(tenant(), host.store.settings(), "s" * 50, NUMBER).reveal().decode()
        assert SECRET not in env
        return {line.split("=")[0] for line in env.splitlines() if "MEDIAHELM" in line}

    assert names() == set()  # no secret on this host
    (host.base / "mediahelm-site-secret").write_text(f"{SECRET}\n")
    assert names() == {"CAST_MEDIAHELM_API_BASE", "CAST_MEDIAHELM_API_KEY"}
    host.write_settings(mediahelm=MEDIAHELM, release="c" * 40)  # from before the command: nobody would send them
    assert names() == set()
    host.write_settings()
    assert names() == set()


@pytest.fixture
def signing(world: Hosting, monkeypatch: pytest.MonkeyPatch) -> Hosting:
    """A host whose sites may have keys."""

    path = world.store.root / "config.json"
    path.write_text(settings(mediahelm=MEDIAHELM).model_dump_json())
    (world.store.root / "mediahelm-site-secret").write_text(f"{SECRET}\n")
    monkeypatch.setattr(conversions, "available", lambda settings: settings.mediahelm is not None)
    return world


def test_a_site_gets_its_key_together_with_its_number(signing: Hosting, management: Management) -> None:
    add(signing)
    signing.store.save(signing.record().model_copy(update={"applied": "older"}))
    # The deploy that brings the access comes to a site without a number first.
    management.status = 500
    cli.update_sites(signing.store)
    assert key(signing.store) == ""
    management.status = 200
    management.known = {SITE: (ONE, EMAIL)}
    assert cli.report_sites(signing.store) == 0
    first = key(signing.store)
    assert first.startswith(f"pdcst_staging.{ONE}.")
    # With another number, as after a restore, it has another key.
    path = signing.store.tenants / f"{SITE}.env"
    path.write_text(path.read_text().replace(f"PDCST_SITE_ID={ONE}", f"PDCST_SITE_ID={TWO}"))
    signing.store.save(signing.record().model_copy(update={"applied": "older"}))
    assert cli.update_sites(signing.store) == 0
    second = key(signing.store)
    assert second.startswith(f"pdcst_staging.{TWO}.")
    assert second.split(".")[-1] != first.split(".")[-1]


# --- a restored site ---


def test_a_restored_site_forgets_the_orders_of_the_former_one(host: Host) -> None:
    host.add("one", task(), job(), job("done"))
    host.add("old", tables="CREATE TABLE t (v)")
    for slug in ("one", "old"):
        command = [sys.executable, "-I", "-c", site.FORGET_CONVERSIONS.read_text(), f"{host.base / slug}/db.sqlite3"]
        subprocess.Popen(command).wait(timeout=30)
    with closing(sqlite3.connect(host.base / "one" / "db.sqlite3")) as database:
        assert database.execute("SELECT count(*) FROM cast_conversionjob").fetchone() == (0,)
        # Django-cast orders with it what the site still needs.
        assert database.execute("SELECT count(*) FROM django_tasks_database_dbtaskresult").fetchone() == (1,)


def test_the_orders_are_gone_before_the_site_starts() -> None:
    env = SecretContent("A=b\n")
    done = run_deploy_fake(site.close_restored, tenant(), settings(), env, (), responses=_host(user=True))
    assert done.succeeded, done.error
    commands = done.executed_commands
    (forget,) = [number for number, command in enumerate(commands) if "DELETE FROM cast_conversionjob" in command]
    assert "runuser -u cast-20000" in commands[forget]
    assert max(number for number, command in enumerate(commands) if "migrate" in command) < forget


def test_whatever_changes_or_closes_a_site_stops_its_run_first() -> None:
    env, host = SecretContent("A=b\n"), _host(user=True)
    for run in (
        run_deploy_fake(site.set_up, tenant(), settings(), env, responses=host),
        run_deploy_fake(site.close_restored, tenant(), settings(), env, (), responses=host),
        run_deploy_fake(site.close_site, tenant(suspended=True), settings(), responses=host),
        run_deploy_fake(site.take_down, tenant(), responses=host),
    ):
        assert run.succeeded, run.error
        commands = run.executed_commands
        stop = next(n for n, command in enumerate(commands) if "stop cast-conversions-my-podcast.service" in command)
        for later in ("migrate", "cast-tenant-my-podcast.service", "userdel"):
            assert all(n > stop for n, command in enumerate(commands) if later in command), later


# --- the host ---


def config(**changes: Any) -> CastTenantsConfig:
    source = SourceDir(path=Path("/nonexistent"), commit="a" * 40)
    values = {"source": source, "tool": source, "domain": "example.org", "agent_url": "https://example.org"}
    return CastTenantsConfig(**{**values, "secrets": SecretRef("secrets/fixture.yml"), "mediahelm": ACCESS, **changes})


def test_a_new_secret_or_group_reaches_the_sites_that_exist() -> None:
    def digest(secret: str = SECRET, **access: str) -> str:
        found = config(mediahelm={**ACCESS, **access}).settings(KEY, mediahelm_site_secret=secret)
        assert not secret or secret not in found.model_dump_json()
        return found.digest

    assert digest() == digest()
    assert len({digest(), digest(SECRET[::-1]), digest(""), digest(group="pdcst_production")}) == 4
    # Production has no group of its own yet.
    assert config(mediahelm=None).settings(KEY, mediahelm_site_secret=SECRET).mediahelm is None


@pytest.mark.parametrize(
    "wrong",
    [
        {"api_base": "http://mediahelm.example.org"},  # the key in clear text
        {"api_base": "https://mediahelm.example.org/api"},
        {"api_base": "https://me@mediahelm.example.org"},
        {"api_base": "https://mediahelm.example.org$(id)"},
        {"group": "pdcst-staging"},
        {"group": "pdcst.staging"},
        {"group": ""},
    ],
    ids=str,
)
def test_settings_that_mediahelm_does_not_know_are_refused(wrong: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        HostMediahelm(**{**ACCESS, "secret_mark": "0" * 16, **wrong})


@pytest.mark.parametrize("secret", ["CHANGEME", SECRET + " x", SECRET + "\nA=b"])
def test_a_secret_that_is_none_is_refused_without_showing_it(secret: str) -> None:
    with pytest.raises(ValueError, match="mediahelm_site_secret") as error:
        config().settings(KEY, mediahelm_site_secret=secret)
    assert secret not in str(error.value)


def deploy(**secrets: str) -> Any:
    values = {"agent_token": "fixture-token", "login_public_key": KEY, **secrets}
    ready = {f"test -e /srv/cast-tenants/{kind}": ["ready"] for kind in ("releases", "tools")}
    there = fakehost.file("/etc/cast-tenants/mediahelm-site-secret", "old\n", mode="-rw-------")
    responses = {**fakehost.LINUX, **ready, **there}
    return run_deploy_fake(
        deploy_cast_tenants, config(), SecretValues(SecretRef("secrets/fixture.yml"), values), responses=responses
    )


def test_host_deploy_with_the_secret() -> None:
    run = deploy(mediahelm_site_secret=SECRET)
    assert run.succeeded, run.error
    assert ("/etc/cast-tenants/mediahelm-site-secret", f"{SECRET}\n".encode()) in run.secret_files
    commands = "\n".join(run.executed_commands)
    assert SECRET not in commands + run.upload("/etc/cast-tenants/config.json").decode()
    service = run.upload("/etc/systemd/system/cast-tenants-conversions.service").decode()
    assert "ExecStart=/usr/local/sbin/cast-tenants conversions\n" in service
    assert "cast-tenants-conversions.timer" in commands


@pytest.mark.parametrize("secrets", [{}, {"mediahelm_site_secret": ""}], ids=["missing", "empty"])
def test_host_deploy_without_the_secret_sets_up_everything_else(secrets: dict[str, str]) -> None:
    run = deploy(**secrets)
    assert run.succeeded, run.error
    assert HostSettings.model_validate_json(run.upload("/etc/cast-tenants/config.json")).mediahelm is None
    assert "mediahelm-site-secret" not in dict(run.secret_files)
    assert any("rm" in line and "/etc/cast-tenants/mediahelm-site-secret" in line for line in run.executed_commands)
    assert any("cast-tenants update" in line for line in run.executed_commands)
