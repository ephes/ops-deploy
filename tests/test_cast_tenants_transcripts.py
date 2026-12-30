"""cast_tenants: transcripts by Voxhelm on every site, without holding anything up and without the key in sight."""

from __future__ import annotations

import datetime
import fcntl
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

from ops_deploy.core.secrets import SecretRef, SecretValues
from ops_deploy.services.cast_tenants import cli, site, status, transcripts
from ops_deploy.services.cast_tenants.config import CastTenantsConfig, HostSettings, HostVoxhelm, SourceDir
from ops_deploy.services.cast_tenants.deploy import deploy_cast_tenants
from ops_deploy.testing import run_deploy_fake
from tests import fakehost
from tests.test_cast_tenants import KEY, _no_lock, settings, tenant

TOKEN = "fixture-voxhelm-token"
ACCESS = {"api_base": "https://voxhelm.example.org"}
VOXHELM = HostVoxhelm(**ACCESS, key_mark="0" * 16)
SITE_NAMES = {"CAST_VOXHELM_API_BASE", "CAST_VOXHELM_API_KEY", "CAST_VOXHELM_MODEL", "CAST_VOXHELM_PRIORITY"}
SITE_NAMES |= {"TRANSCRIPTS_PER_DAY", "TRANSCRIPT_HOURS_PER_DAY"}

TABLES = """
CREATE TABLE django_tasks_database_dbtaskresult
    (status varchar, enqueued_at datetime, run_after datetime NOT NULL, backend_name varchar);
CREATE TABLE hosting_transcriptjob (started_at datetime)
"""


def queued(minutes: float = 0, status: str = "READY") -> str:
    """An order from so many minutes ago that no run has seen."""

    return row(status, f"datetime('now', '-{minutes} minutes') || '.123456'", "'9999-01-01 00:00:00'")


def next_look(minutes: float, status: str = "READY") -> str:
    return row(status, "'2020-01-01 00:00:00'", f"datetime('now', '{minutes} minutes') || '.123456'")


def row(status: str, enqueued: str, after: str, backend: str = "cast_transcripts") -> str:
    return f"INSERT INTO django_tasks_database_dbtaskresult VALUES ('{status}', {enqueued}, {after}, '{backend}')"


def job(when: str = "datetime('now')") -> str:
    return f"INSERT INTO hosting_transcriptjob VALUES ({when})"


class Host:
    """Some sites with real databases; systemd only notes what it should start."""

    def __init__(self, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.base = base
        self.report = base / "transcripts.json"
        self.started: list[tuple[str, bool]] = []
        self.commands: list[list[str]] = []
        self.at_work: list[str] = []
        self.locked = False
        (base / "tenants").mkdir()
        self.store = cli.Store(base)
        self.settings = settings(voxhelm=VOXHELM)
        self.write_settings()
        monkeypatch.setattr(site, "home", lambda t: base / t.slug)
        monkeypatch.setattr(site, "RELEASES", base / "releases")
        self.release(self.settings)
        real = subprocess.run

        def run(command: Any, **options: Any) -> Any:
            self.commands.append(command)
            if "-I" in command:  # the site's account; the script itself is the real one
                assert self.locked  # else a removal of the site could meet a process of its account
                return real([sys.executable, *command[command.index("-I") :]], **options)
            if command[:2] == ["systemctl", "list-units"]:
                lines = [f"{unit}.service loaded activating start Text of {unit}\n" for unit in self.at_work]
                return subprocess.CompletedProcess(command, 0, "".join(lines))
            assert command[0] == "systemd-run"
            slug = command[command.index("transcripts") + 1]
            assert f"--unit=cast-transcripts-{slug}" in command
            self.started.append((slug, "--no-new" not in command))
            return subprocess.CompletedProcess(command, 0)

        monkeypatch.setattr(subprocess, "run", run)

    def write_settings(self) -> None:
        (self.base / "config.json").write_text(self.settings.model_dump_json())

    def release(self, of: HostSettings) -> None:
        place = self.base / "releases" / of.release / "hosting"
        place.mkdir(parents=True)
        (place / "transcripts.py").touch()

    def add(self, slug: str, *statements: str, tables: str = TABLES, **changes: Any) -> None:
        port = 20000 + len(self.store.all())
        self.store.save(tenant(slug=slug, **{"port": port, "applied": self.settings.digest, **changes}))
        (self.base / slug).mkdir()
        with closing(sqlite3.connect(self.base / slug / "db.sqlite3")) as database:
            database.executescript(";".join(["PRAGMA journal_mode=WAL", tables, *statements]))

    @contextmanager
    def lock(self) -> Iterator[None]:
        self.locked = True
        yield
        self.locked = False

    def run(self) -> int:
        return transcripts.look_after_all(self.store, self.lock, report=self.report)

    def late(self) -> str:
        return status.late(self.report, time.time(), "the transcripts")


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Host:
    return Host(tmp_path, monkeypatch)


# --- which sites get a run ---


def test_only_sites_with_something_to_do_load_django(host: Host) -> None:
    host.add("quiet")
    host.add("later", next_look(+20))
    # What Mediahelm has to do is no matter of these runs.
    host.add("photos", queued(90).replace("cast_transcripts", "cast_conversions"))
    host.add("new", queued())
    host.add("due", next_look(-1), shared=True)
    host.add("stopped", next_look(-2, "RUNNING"))
    assert host.run() == 0
    assert sorted(host.started) == [("due", True), ("new", True), ("stopped", True)]
    assert host.late() == ""


def test_nothing_starts_where_nothing_may_happen(host: Host) -> None:
    host.add("suspended", queued(), suspended=True)
    host.add("copy", queued(), check_copy=True)
    host.add("importing", queued(), importing=True, applied="")
    host.add("replacing", queued(), replacing="replacing-20261229T120000", applied="interrupted")
    host.add("old-release", queued(), applied="other")
    assert host.run() == 0
    assert host.started == []


def test_the_run_itself_looks_again(host: Host) -> None:
    """The site may have been suspended since it was asked."""

    for changes in ({"suspended": True}, {"check_copy": True}, {"importing": True}, {"applied": "other"}):
        site_now = tenant(**{"applied": host.settings.digest, **changes})
        assert transcripts.look_after_site(site_now, host.settings, may_start=True) == 0
    assert host.commands == []


def test_a_site_at_work_is_left_alone(host: Host) -> None:
    host.add("uploads", next_look(-90, "RUNNING"))
    host.add("imports", queued(90))
    host.add("free", queued())
    host.at_work = ["cast-transcripts-uploads", "cast-import-uploads", "cast-import-imports"]
    assert host.run() == 0
    assert host.started == [("free", True)]
    assert host.late() == ""


def test_without_access_or_command_nobody_is_asked(host: Host, tmp_path: Path) -> None:
    host.add("one", queued(90))
    host.settings = settings(voxhelm=VOXHELM, release="c" * 40)  # from before the command
    host.write_settings()
    assert host.run() == 0
    host.settings = settings()
    host.write_settings()
    assert host.run() == 0
    assert host.commands == []
    assert host.late() == ""


def test_few_at_once_and_the_longest_waiting_first(host: Host) -> None:
    for number in range(1, 7):
        host.add(f"site-{number}", queued(number))
    host.at_work = ["cast-transcripts-other"]
    assert host.run() == 0
    assert [slug for slug, _ in host.started] == ["site-6", "site-5", "site-4"]


# --- the limit of the server ---


def test_the_server_has_a_limit_for_the_day(host: Host) -> None:
    host.settings = settings(voxhelm=HostVoxhelm(**ACCESS, key_mark="0" * 16, transcripts_per_day_all_sites=5))
    host.write_settings()
    yesterday = job("datetime('now', '-25 hours')")
    host.add("busy", job(), job(), yesterday)
    host.add("gone", job(), suspended=True)
    host.add("copy", job(), job(), check_copy=True)  # those of the original
    host.add("first", queued(3))
    host.add("second", queued(2))
    host.add("third", queued(1))
    assert host.run() == 0
    # Two are free. The others look after what runs and say that it goes on tomorrow.
    assert host.started == [("first", True), ("second", True), ("third", False)]
    host.started.clear()
    host.at_work = ["cast-transcripts-first"]  # may hand over one more
    assert host.run() == 0
    assert host.started == [("second", True), ("third", False)]


def test_the_day_begins_at_midnight_of_the_server(monkeypatch: pytest.MonkeyPatch) -> None:
    class Clock(datetime.datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            return datetime.datetime(2026, 7, 1, 22, 30, tzinfo=datetime.UTC).astimezone(tz)

    monkeypatch.setattr(datetime, "datetime", Clock)
    assert transcripts.today() == "2026-07-01 22:00:00"


# --- the monitoring ---


def test_orders_that_stay_where_they_are_are_reported(host: Host) -> None:
    host.add("stuck", queued(40))
    host.add("not-updated", next_look(-40), applied="interrupted")
    host.add("waiting-for-update", queued(), applied="interrupted")
    host.add("suspended", queued(40), suspended=True)
    host.add("other-tables", tables="CREATE TABLE t (v)")
    host.add("old-tables", tables="CREATE TABLE t (v)", applied="interrupted")
    # The first look starts a run. An order from the time of a suspension, for example, is on its way with it.
    assert host.run() == 0
    assert host.late() == ""
    assert host.started == [("stuck", True)]
    assert host.run() == 1
    assert host.late() == "3: not-updated, other-tables, stuck"
    host.at_work = ["cast-transcripts-stuck"]
    for _ in range(2):
        assert host.run() == 1
        assert host.late() == "2: not-updated, other-tables"
    # The run has ended, and the order is where it was.
    host.at_work = []
    assert host.run() == 1
    assert host.late() == "3: not-updated, other-tables, stuck"


def test_a_long_run_that_helps_is_no_trouble(host: Host) -> None:
    host.add("one", queued(40))
    assert host.run() == 0
    host.at_work = ["cast-transcripts-one"]
    assert host.run() == host.run() == 0
    host.at_work = []
    with closing(sqlite3.connect(host.base / "one" / "db.sqlite3")) as database:
        database.executescript(f"DELETE FROM django_tasks_database_dbtaskresult; {next_look(0)}")
    assert host.run() == 0
    assert host.late() == ""


def test_the_monitoring_hears_when_nobody_looks(host: Host) -> None:
    assert host.late() == "nobody has looked at the transcripts yet"
    host.report.write_text(json.dumps({"finished": int(time.time()) - 3600, "late": []}))
    assert host.late() == "nobody has looked at the transcripts for 60 minutes"


# --- one run ---


def test_a_run_has_the_limits_of_the_site_and_no_key_on_its_command_line(
    host: Host, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ran: list[Any] = []

    def run_unit_command(command: Any, unit: str, handle: Any) -> int:
        ran.append((command, unit))
        handle("Another run is still at work.\n")
        return 1

    monkeypatch.setattr(transcripts, "run_unit_command", run_unit_command)
    there = tenant(applied=host.settings.digest)
    assert transcripts.look_after_site(there, host.settings, may_start=False) == 1
    [(command, unit)] = ran
    assert unit == "cast-import-my-podcast"  # what a restore, a suspension and a removal stop
    assert command[-3:] == ["manage.py", "run_transcripts", "--no-new"]
    assert "--property=User=cast-20000" in command
    assert "--property=EnvironmentFile=/etc/cast-tenants/tenants/my-podcast.env" in command
    assert "ended with status 1" in capsys.readouterr().err


def test_a_run_and_everything_else_on_a_site_exclude_each_other(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "LOCK", host.base / "cast-tenants.lock")
    host.add("one", queued())
    seen: list[str] = []

    def free() -> bool:
        with cli.site_lock("one").open("w") as file:
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True

    def run_unit_command(command: Any, unit: str, handle: Any) -> int:
        seen.append("closed" if not free() else "open")
        return 0

    monkeypatch.setattr(transcripts, "run_unit_command", run_unit_command)
    with cli.locked(path=cli.site_lock("one")):  # an import, an update, a restore
        assert cli.run_transcripts(host.store, "one", may_start=True) == 0
    assert seen == []
    assert cli.run_transcripts(host.store, "one", may_start=True) == 0
    assert cli.run_transcripts(host.store, "gone", may_start=True) == 0
    assert seen == ["closed"]


# --- the key and the settings ---


def environment(store: cli.Store, **changes: Any) -> dict[str, str]:
    of = store.settings()
    lines = store.environment(tenant(**changes), of, "s" * 50).reveal().decode().splitlines()
    return dict(line.split("=", 1) for line in lines)


def test_every_site_but_a_copy_gets_the_access(host: Host) -> None:
    assert not SITE_NAMES & set(environment(host.store))  # no key on this host
    (host.base / "voxhelm-token").write_text(f"{TOKEN}\n")
    env = environment(host.store)
    assert {name: env[name] for name in SITE_NAMES} == {
        "CAST_VOXHELM_API_BASE": "https://voxhelm.example.org",
        "CAST_VOXHELM_API_KEY": TOKEN,
        "CAST_VOXHELM_MODEL": "cohere",
        "CAST_VOXHELM_PRIORITY": "low",
        "TRANSCRIPTS_PER_DAY": "5",
        "TRANSCRIPT_HOURS_PER_DAY": "8.0",
    }
    assert not SITE_NAMES & set(environment(host.store, check_copy=True))
    host.settings = settings(voxhelm=VOXHELM, release="c" * 40)  # from before the command, and would not start with it
    host.write_settings()
    assert not SITE_NAMES & set(environment(host.store))
    host.settings = settings()
    host.write_settings()
    assert not SITE_NAMES & set(environment(host.store))


def test_a_copy_that_becomes_a_site_gets_the_access(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    written: list[bytes] = []

    def converge(change: Any, report: Any, failures: Any, **arguments: Any) -> None:
        written.append(arguments["env"].reveal())

    monkeypatch.setattr(cli, "locked", _no_lock)
    monkeypatch.setattr(cli, "converge", converge)
    monkeypatch.setattr(cli, "ask_for_certificate", lambda tenant, settings: None)
    monkeypatch.setattr(cli, "keep_private", lambda tenant, settings: None)  # asks the database under the lock
    (host.base / "voxhelm-token").write_text(f"{TOKEN}\n")
    host.add("copy", check_copy=True)

    def fails(*_: Any, **__: Any) -> None:
        raise cli.OrderError("Your podcast site did not start.")

    host.add("other-copy", check_copy=True)
    with monkeypatch.context() as patch:
        patch.setattr(cli, "converge", fails)
        with pytest.raises(cli.OrderError, match="cast-tenants update goes on"):
            cli.activate_site(host.store, "other-copy")
    assert [tenant.slug for tenant in cli.stale(host.store)] == ["other-copy"]
    cli.activate_site(host.store, "copy")
    assert [TOKEN.encode() in env for env in written] == [True]
    record = host.store.load("copy")
    assert record is not None
    assert (record.check_copy, record.applied) == (False, host.settings.digest)


def config(**changes: Any) -> CastTenantsConfig:
    source = SourceDir(path=Path("/nonexistent"), commit="a" * 40)
    values = {"source": source, "tool": source, "domain": "example.org", "agent_url": "https://example.org"}
    return CastTenantsConfig(**{**values, "secrets": SecretRef("secrets/fixture.yml"), "voxhelm": ACCESS, **changes})


def test_a_new_key_or_limit_reaches_the_sites_that_exist() -> None:
    before = config().settings(KEY, TOKEN)
    assert before.voxhelm is not None
    assert TOKEN not in before.model_dump_json()
    assert config().settings(KEY, TOKEN).digest == before.digest
    assert config().settings(KEY, f"{TOKEN}-2").digest != before.digest
    assert config().settings(KEY, "").digest != before.digest
    assert config(voxhelm={**ACCESS, "transcripts_per_day": 6}).settings(KEY, TOKEN).digest != before.digest
    # No site knows this one, so none has to restart for it.
    more = config(voxhelm={**ACCESS, "transcripts_per_day_all_sites": 30}).settings(KEY, TOKEN)
    assert more.digest == before.digest


@pytest.mark.parametrize(
    "wrong",
    [
        {"api_base": "http://voxhelm.example.org"},  # the key in clear text
        {"api_base": "http://ts.net.example.org"},
        {"api_base": "https://voxhelm.example.org/v1"},
        {"api_base": "https://me@voxhelm.example.org"},
        {"api_base": "https://voxhelm.example.org$(id)"},
        {"model": "a b"},
        {"priority": "highest"},
        {"transcripts_per_day": 0},
        {"hours_per_day": 0},
    ],
    ids=str,
)
def test_settings_that_no_site_could_use_are_refused(wrong: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        HostVoxhelm(**{**ACCESS, "key_mark": "0" * 16, **wrong})


@pytest.mark.parametrize("address", ["http://voxhelm.tailnet.ts.net:8787", "http://127.0.0.1:8787", "https://v.test"])
def test_addresses_that_nobody_can_listen_to(address: str) -> None:
    assert HostVoxhelm(api_base=address, key_mark="0" * 16).api_base == address


@pytest.mark.parametrize("token", ["CHANGEME", "with a space inside it", "line\nCAST_VOXHELM_MODEL=other"])
def test_a_key_that_breaks_the_environment_is_refused_without_showing_it(token: str) -> None:
    with pytest.raises(ValueError, match="voxhelm_token") as error:
        config().settings(KEY, token)
    assert token not in str(error.value)


def deploy(**secrets: str) -> Any:
    values = {"agent_token": "fixture-token", "login_public_key": KEY, **secrets}
    ready = {f"test -e /srv/cast-tenants/{kind}": ["ready"] for kind in ("releases", "tools")}
    there = fakehost.file("/etc/cast-tenants/voxhelm-token", "old\n", mode="-rw-------")
    responses = {**fakehost.LINUX, **ready, **there}
    return run_deploy_fake(
        deploy_cast_tenants, config(), SecretValues(SecretRef("secrets/fixture.yml"), values), responses=responses
    )


def test_host_deploy_with_the_key() -> None:
    run = deploy(voxhelm_token=TOKEN)
    assert run.succeeded, run.error
    assert ("/etc/cast-tenants/voxhelm-token", f"{TOKEN}\n".encode()) in run.secret_files
    commands = "\n".join(run.executed_commands)
    assert TOKEN not in commands + run.upload("/etc/cast-tenants/config.json").decode()
    service = run.upload("/etc/systemd/system/cast-tenants-transcripts.service").decode()
    assert "ExecStart=/usr/local/sbin/cast-tenants transcripts\n" in service
    assert "cast-tenants-transcripts.timer" in commands


@pytest.mark.parametrize("secrets", [{}, {"voxhelm_token": ""}], ids=["missing", "empty"])
def test_host_deploy_without_the_key_sets_up_everything_else(secrets: dict[str, str]) -> None:
    run = deploy(**secrets)
    assert run.succeeded, run.error
    assert HostSettings.model_validate_json(run.upload("/etc/cast-tenants/config.json")).voxhelm is None
    assert "voxhelm-token" not in dict(run.secret_files)
    assert any("rm" in line and "/etc/cast-tenants/voxhelm-token" in line for line in run.executed_commands)
    assert any("cast-tenants update" in line for line in run.executed_commands)
