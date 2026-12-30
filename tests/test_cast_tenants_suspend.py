"""cast_tenants: a site is closed to visitors and comes back as it was, whatever happens in between."""

from __future__ import annotations

import http.client
import json
import runpy
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from ops_deploy.core.secrets import SecretContent
from ops_deploy.services.cast_tenants import agent, backup, cli, shared, site, status
from ops_deploy.services.cast_tenants.config import INTERRUPTED, CastTenantsConfig, Tenant
from ops_deploy.services.cast_tenants.deploy import deploy_cast_tenants
from ops_deploy.testing import run_deploy_fake
from tests import fakehost
from tests.test_cast_tenants import BUSY, SECRETS, _host, _no_lock, cfg, order, settings, store, tenant
from tests.test_cast_tenants_backup import World, content, world
from tests.test_cast_tenants_publish import GO_LIVE, Host
from tests.test_cast_tenants_publish import host as dates
from tests.test_cast_tenants_status import Web, collect

__all__ = ["cfg", "dates", "store", "world"]  # fixtures

SLUG = "my-podcast"
MODES = pytest.mark.parametrize("shared_mode", [False, True], ids=["own", "shared"])


class Machine:
    """What the pyinfra deploys would do to the site; ``stop`` or ``broken`` ends the next one of that name."""

    def __init__(self, store: cli.Store) -> None:
        self.store = store
        self.ran: list[str] = []
        self.open = False
        self.stop: str = ""
        self.broken: set[str] = set()

    def converge(self, change: Any, report: cli.Reporter, failures: dict[str, str], **arguments: Any) -> None:
        name = change.__name__
        self.ran.append(name)
        if name == self.stop:
            self.stop = ""
            raise SystemExit(143)  # a restart of the agent
        if name in self.broken:
            raise cli.OrderError(failures["database"])
        assert name in {"set_up", "close_site", "keep_closed"}
        self.open = name == "set_up"
        assert arguments["tenant"].suspended is not self.open
        if "env" in arguments:
            (self.store.tenants / f"{SLUG}.env").write_bytes(arguments["env"].reveal())

    def order(self, kind: str, **changes: Any) -> str:
        return cli.carry_out(order(kind=kind, **changes), self.store, lambda step: None)

    @property
    def record(self) -> Tenant:
        found = self.store.load(SLUG)
        assert found is not None
        return found


@pytest.fixture
def machine(store: cli.Store, monkeypatch: pytest.MonkeyPatch) -> Machine:
    machine = Machine(store)
    monkeypatch.setattr(cli, "converge", machine.converge)
    monkeypatch.setattr(cli, "locked", _no_lock)
    monkeypatch.setattr(cli, "port_free", lambda port: True)
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    machine.order("create", test=False)
    machine.ran.clear()
    return machine


def new_release(store: cli.Store) -> None:
    (store.root / "config.json").write_text(settings(release="c" * 40).model_dump_json())


# --- the orders ---


@MODES
def test_a_suspended_site_comes_back_as_it_was(machine: Machine, shared_mode: bool) -> None:
    machine.store.save(machine.record.model_copy(update={"shared": shared_mode}))
    before, key = machine.record, machine.store.secret_key(tenant())

    assert machine.order("suspend") == ""
    assert not machine.open
    assert machine.record == before.model_copy(update={"suspended": True})

    assert machine.order("resume") == "https://my-podcast.staging.example.org/"
    assert machine.open
    assert machine.record == before
    assert machine.store.secret_key(tenant()) == key


def test_both_orders_may_come_again(machine: Machine) -> None:
    for kind, is_open in (("suspend", False), ("resume", True)):
        machine.order(kind)
        once = machine.record
        machine.order(kind)
        assert (machine.record, machine.open) == (once, is_open)


@pytest.mark.parametrize("again", ["order", "update"])
@pytest.mark.parametrize(("kind", "deploy"), [("suspend", "close_site"), ("resume", "set_up")])
def test_an_interrupted_order_ends_the_same_way(machine: Machine, kind: str, deploy: str, again: str) -> None:
    if kind == "resume":
        machine.order("suspend")
    machine.stop = deploy
    with pytest.raises(SystemExit):
        machine.order(kind)
    # The next deploy knows, even if nobody sends the order again.
    assert [t.slug for t in cli.stale(machine.store)] == [SLUG]
    if again == "order":
        machine.order(kind)
    else:
        assert cli.update_sites(machine.store) == 0
    assert machine.open == (kind == "resume")
    assert (machine.record.suspended, machine.record.applied) == (kind == "suspend", settings().digest)


def test_an_update_keeps_a_suspended_site_closed_and_up_to_date(machine: Machine) -> None:
    machine.order("suspend")
    new_release(machine.store)
    machine.ran.clear()
    assert cli.update_sites(machine.store) == 0
    assert machine.ran == ["keep_closed"]
    assert machine.record.suspended
    assert cli.stale(machine.store) == []


def test_a_site_whose_last_update_failed_can_be_suspended(machine: Machine) -> None:
    new_release(machine.store)
    machine.broken = {"set_up", "keep_closed"}
    assert cli.update_sites(machine.store) == 1
    machine.order("suspend")
    assert not machine.open
    assert machine.record.suspended
    # The update is still owed.
    assert [t.slug for t in cli.stale(machine.store)] == [SLUG]
    machine.broken = set()
    assert cli.update_sites(machine.store) == 0
    assert not machine.open


def test_a_site_that_does_not_come_back_is_tried_again_by_the_next_deploy(machine: Machine) -> None:
    machine.order("suspend")
    machine.broken = {"set_up"}
    with pytest.raises(cli.OrderError, match="database"):
        machine.order("resume")
    assert [t.slug for t in cli.stale(machine.store)] == [SLUG]


def test_a_site_that_was_never_finished_can_be_suspended_and_resumed(machine: Machine) -> None:
    machine.store.save(machine.record.model_copy(update={"applied": ""}))
    machine.order("suspend")
    # Finished behind the notice, so updates and backups include it.
    assert machine.ran == ["close_site", "keep_closed"]
    assert (machine.record.suspended, machine.record.applied) == (True, settings().digest)
    machine.order("resume")
    assert machine.record.applied == settings().digest


@pytest.mark.parametrize("kind", ["create", "import", "remove"])
def test_nothing_but_resume_opens_or_deletes_a_suspended_site(machine: Machine, kind: str) -> None:
    machine.store.save(machine.record.model_copy(update={"test": True}))
    machine.order("suspend")
    machine.ran.clear()
    before = machine.record
    with pytest.raises(cli.OrderError, match=r"^This podcast is suspended\. Please resume it first\.$"):
        machine.order(kind, feed_url="https://example.org/feed.xml")
    assert (machine.record, machine.ran) == (before, [])


@pytest.mark.parametrize("kind", ["suspend", "resume"])
def test_only_a_known_site_of_the_same_customer(machine: Machine, kind: str) -> None:
    before = machine.record
    with pytest.raises(cli.OrderError, match="somebody else"):
        machine.order(kind, email="other@example.org")
    with pytest.raises(cli.OrderError, match="no such podcast"):
        machine.order(kind, slug="unknown")
    assert (machine.record, machine.ran) == (before, [])


def test_a_change_of_the_mode_leaves_it_closed(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shared, "available", lambda release_dir: True)
    machine.order("suspend")
    cli.set_mode(machine.store, SLUG, "shared")
    assert (machine.open, machine.record.shared, machine.record.suspended) == (False, True, True)


def test_an_older_tool_reads_every_record_but_that_of_a_suspended_site() -> None:
    assert "suspended" not in json.loads(tenant().model_dump_json())
    assert json.loads(tenant(suspended=True).model_dump_json())["suspended"] is True
    # The same for a copy to look at, which an older tool would let publish.
    assert "check_copy" not in json.loads(tenant().model_dump_json())
    assert json.loads(tenant(check_copy=True).model_dump_json())["check_copy"] is True


@pytest.mark.parametrize(
    ("kind", "step"),
    [
        ("create", "account"),
        ("import", "account"),
        ("remove", "address"),
        ("suspend", "address"),
        ("resume", "account"),
        ("export", "content"),
    ],
)
def test_the_sign_of_life_names_the_first_step(kind: str, step: str) -> None:
    said: list[dict[str, Any]] = []

    class Site(agent.Api):
        def step(self, job: int, step: dict[str, Any]) -> None:
            said.append(step)

    assert agent.goes_on(Site("https://example.org", "token"), {"id": 1, "kind": kind})
    assert said == [{"name": step, "state": "running"}]


# --- on the host ---


def deployed(change: Callable[..., Any], *more: Any, **changes: Any) -> list[str]:
    run = run_deploy_fake(change, tenant(suspended=True, **changes), settings(), *more, responses=_host(user=True))
    assert run.succeeded, run.error
    steps = list(dict.fromkeys(op.name.split(" | ")[1] for op in run.ops))
    assert steps[:2] == ["address", "service"]
    commands = run.executed_commands
    # Nothing is deleted but the unit and the entry of the parent process.
    assert not any(word in command for command in commands for word in ("userdel", "groupdel", "rm -rf", "names.json"))
    assert not any(str(site.home(tenant())) in command and "rm " in command for command in commands)
    # Nothing starts, and nobody waits for the site itself.
    assert not any("cast-parent@" + settings().release in command for command in commands)
    assert not any(f"restart {tenant().unit}" in c or f"start {tenant().unit}" in c for c in commands)
    assert not any(":20000/health/" in command for command in commands)
    return commands


@MODES
def test_closing_a_site_deletes_nothing(shared_mode: bool) -> None:
    commands = "\n".join(deployed(site.close_site, shared=shared_mode))
    parts = (
        "systemctl stop cast-import-my-podcast.service",
        "in /etc/cast-tenants/parents/*;",
        "systemctl disable --now cast-tenant-my-podcast.service",
        # Last, so a trouble on the way from outside does not leave the site running.
        "https://my-podcast.staging.example.org/ | grep -qF",
    )
    places = [commands.index(part) for part in parts]
    assert places == sorted(places)
    assert "manage.py" not in commands


@MODES
def test_an_update_migrates_a_closed_site_without_starting_it(shared_mode: bool) -> None:
    commands = "\n".join(deployed(site.keep_closed, SecretContent("A=b\n"), shared=shared_mode))
    assert "manage.py migrate" in commands
    places = [commands.index(part) for part in ("disable --now", "manage.py migrate", "| grep -qF")]
    assert places == sorted(places)


def test_the_deploys_refuse_what_they_are_not_for() -> None:
    with pytest.raises(ValueError, match="only suspended"):
        run_deploy_fake(site.close_site, tenant(), settings(), responses=_host(user=True))
    with pytest.raises(ValueError, match="is kept"):
        run_deploy_fake(site.take_down, tenant(suspended=True), responses=_host(user=True))
    copy = run_deploy_fake(site.take_down, tenant(suspended=True, check_copy=True), responses=_host(user=True))
    assert copy.succeeded, copy.error


def test_every_address_of_a_suspended_site_leads_to_the_notice(cfg: CastTenantsConfig) -> None:
    before = yaml.safe_load(site.render_route(tenant(), settings()))["http"]
    http = yaml.safe_load(site.render_route(tenant(suspended=True), settings()))["http"]
    ready = {f"test -e /srv/cast-tenants/{kind}": ["ready"] for kind in ("releases", "tools")}
    run = run_deploy_fake(deploy_cast_tenants, cfg, SECRETS, responses={**fakehost.LINUX, **ready})
    common = yaml.safe_load(run.written("/etc/traefik/dynamic/cast-tenants-busy.yml"))["http"]
    assert set(http["routers"]) == set(before["routers"])
    for name, router in http["routers"].items():
        # The same names, and the resolver that renews the certificate.
        assert (router["rule"], router["tls"]) == (before["routers"][name]["rule"], before["routers"][name]["tls"])
        assert router["service"] in common["services"]
        assert set(router["middlewares"]) <= {*http["middlewares"], *common["middlewares"]}
        if name == "package-cast-tenant-my-podcast":
            assert router == before["routers"][name]  # the owner may fetch the export of a closed site
        else:
            assert "cast-tenants-suspended" in router["middlewares"]
    assert "services" not in http
    path = common["middlewares"]["cast-tenants-suspended"]["replacePath"]["path"]
    assert path == site.NOTICE_PATH == runpy.run_path(str(BUSY))["NOTICE_PATH"]


ACCOUNT = "https://example.org/dashboard/"


@pytest.fixture
def page() -> Iterator[http.client.HTTPConnection]:
    listener = socket.create_server(("127.0.0.1", 0))
    server = runpy.run_path(str(BUSY))["serve"](listener, ACCOUNT)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield http.client.HTTPConnection("127.0.0.1", listener.getsockname()[1], timeout=10)
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("method", ["GET", "HEAD", "POST", "PUT", "DELETE", "OPTIONS"])
def test_the_notice_is_neutral_and_not_for_good(page: http.client.HTTPConnection, method: str) -> None:
    page.request(method, f"{site.NOTICE_PATH}?next=/", headers={"Cookie": "a=b"})
    answer = page.getresponse()
    text = answer.read().decode()
    assert (answer.status, answer.headers["Retry-After"]) == (503, "3600")
    assert answer.headers["Cache-Control"] == "no-store"
    if method == "HEAD":
        assert text == ""
        return
    assert "Dieser Podcast ist zurzeit nicht verfügbar." in text
    assert site.NOTICE_WORDS in text


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_who_writes_in_the_cms_reads_why_and_where_to_go(page: http.client.HTTPConnection, method: str) -> None:
    page.putrequest(method, site.NOTICE_PATH)
    page.putheader("X-Replaced-Path", "/")  # from the visitor; Traefik adds its own behind it
    page.putheader("X-Replaced-Path", "/cms/pages/3/edit/")
    page.endheaders()
    answer = page.getresponse()
    text = answer.read().decode()
    assert (answer.status, answer.headers["Retry-After"]) == (503, "3600")
    for words in ("Der Tarif ist ausgelaufen", "Gelöscht ist nichts", "The plan is over", "Nothing has been deleted"):
        assert words in text
    # In a tab of its own: this one has what was sent.
    assert text.count(f'<a href="{ACCOUNT}" target="_blank">') == 2
    for words in ("ist noch nicht gespeichert", "is not saved yet"):
        assert (words in text) == (method == "POST")


@pytest.mark.parametrize("path", ["/", "/show/feed/podcast/mp3/rss.xml", "/cmsx/", "/show/cms/"])
def test_visitors_read_nothing_about_the_plan(page: http.client.HTTPConnection, path: str) -> None:
    page.request("GET", site.NOTICE_PATH, headers={"X-Replaced-Path": path})
    text = page.getresponse().read().decode()
    assert site.NOTICE_WORDS in text
    assert "Tarif" not in text
    assert ACCOUNT not in text


def test_without_a_public_management_site_there_is_no_link(cfg: CastTenantsConfig) -> None:
    text = runpy.run_path(str(BUSY))["cms_notice"]("", sent=True).decode()
    assert "Gelöscht ist nichts" in text
    assert "<a " not in text
    ready = {f"test -e /srv/cast-tenants/{kind}": ["ready"] for kind in ("releases", "tools")}
    for url, ending in (("https://example.org", f"busy.py {ACCOUNT}\n"), ("http://127.0.0.1:8000", "busy.py\n")):
        run = run_deploy_fake(
            deploy_cast_tenants,
            cfg.model_copy(update={"agent_url": url}),
            SECRETS,
            responses={**fakehost.LINUX, **ready},
        )
        assert ending in run.upload("/etc/systemd/system/cast-tenants-busy.service").decode()


def test_a_site_that_starts_does_not_show_the_notice(page: http.client.HTTPConnection) -> None:
    page.request("GET", "/")
    answer = page.getresponse()
    assert answer.headers["Retry-After"] == "5"
    assert site.NOTICE_WORDS not in answer.read().decode()


def test_a_boot_does_not_start_it(store: cli.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    store.save(tenant(slug="closed", applied="x", suspended=True))
    store.save(tenant(slug="open", port=20001, applied="x"))
    started: list[str] = []
    monkeypatch.setattr(cli, "start_site", lambda tenant, settings: started.append(tenant.slug))
    cli.start_sites(store)
    assert started == ["open"]


# --- dates, monitoring, backup ---


def test_what_becomes_due_waits_for_the_resumed_site(dates: Host) -> None:
    dates.add("closed", GO_LIVE, suspended=True)
    dates.add("open", GO_LIVE)
    assert dates.run() == 0
    assert dates.published == ["open"]
    assert dates.late() == ""

    record = dates.store.load("closed")
    assert record is not None
    dates.store.save(record.model_copy(update={"suspended": False}))
    dates.published.clear()
    assert dates.run() == 0
    assert "closed" in dates.published


def test_a_suspended_site_is_no_outage(store: cli.Store) -> None:
    store.save(tenant(slug="closed", applied="x", suspended=True))
    store.save(tenant(slug="open", port=20001, applied="x"))
    web = Web()
    web.broken["https://closed.staging.example.org/"] = None
    # Its backup is watched like that of every other site.
    store.write(store.root / backup.STATE, json.dumps({"closed": int(time.time()) - 2 * status.BACKUP_MAX_AGE}))
    report = collect(store, web)
    assert report["sites"] == {"total": 2, "suspended": 1, "down": ""}
    assert report["backup"]["old"] == "1: closed"
    assert not any("closed" in url for url in web.asked)


def test_a_site_suspended_during_the_look_is_no_outage(store: cli.Store) -> None:
    store.save(tenant(slug="closing", applied="x"))

    class Closing(Web):
        def __call__(self, url: str, headers: dict[str, str]) -> bytes:
            store.save(tenant(slug="closing", applied="x", suspended=True))
            raise OSError("503")

    assert collect(store, Closing())["sites"]["down"] == ""


@pytest.mark.parametrize("name", ["site-one", "site-copy"])
def test_the_backup_has_it_and_brings_it_back_closed(world: World, name: str) -> None:
    home = world.add("site-one", 20000, test=False, suspended=True)
    before = content(home)
    world.back_up()
    if name == "site-one":
        shutil.rmtree(home)
        world.store.forget(tenant(slug="site-one"))
    world.restore("site-one", name)
    record = world.store.load(name)
    assert record is not None
    assert record.suspended
    assert content(world.srv / "sites" / name) == before


def test_a_restored_site_is_never_open_in_between(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    home = world.add("site-one", 20000, suspended=True)
    world.back_up()
    shutil.rmtree(home)
    world.store.forget(tenant(slug="site-one"))
    saved: list[bool] = []
    save = cli.Store.save

    def watch(store: cli.Store, record: Tenant) -> None:
        saved.append(record.suspended)
        save(store, record)

    monkeypatch.setattr(cli.Store, "save", watch)
    world.restore("site-one", "site-one")
    assert saved
    assert all(saved)


@pytest.mark.parametrize("again", ["order", "update"])
def test_a_restore_that_stops_after_the_data_is_finished_behind_the_notice(
    world: World, monkeypatch: pytest.MonkeyPatch, again: str
) -> None:
    home = world.add("site-one", 20000, suspended=True)
    before = content(home)
    world.back_up()
    shutil.rmtree(home)
    world.store.forget(tenant(slug="site-one"))

    def broken(change: Any, report: Any, failures: Any, **arguments: Any) -> None:
        if change is site.keep_closed:
            raise cli.OrderError("no certificate yet")
        world.converge(change, report, failures, **arguments)

    with monkeypatch.context() as patch:
        patch.setattr(cli, "converge", broken)
        with pytest.raises(cli.OrderError):
            world.restore("site-one", "site-one")
    assert [t.slug for t in cli.stale(world.store)] == ["site-one"]
    if again == "order":
        cli.carry_out(order(kind="suspend", slug="site-one", email="site-one@example.org"), world.store, print)
    else:
        assert cli.update_sites(world.store) == 0
    record = world.store.load("site-one")
    assert record is not None
    assert (record.suspended, record.applied) == (True, settings().digest)
    assert content(home) == before


@pytest.mark.parametrize(("curl", "again"), [(60, True), (0, False), (6, False), (22, False)])
@pytest.mark.parametrize("kind", ["suspend", "resume", "create"])
def test_a_missing_certificate_is_ordered_again(
    machine: Machine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, curl: int, again: bool
) -> None:
    if kind == "resume":
        machine.order("suspend")
    (tmp_path / "route.yml").touch()
    monkeypatch.setattr(site, "route_path", lambda tenant: tmp_path / "route.yml")
    monkeypatch.setattr("subprocess.run", lambda command, check: subprocess.CompletedProcess(command, curl))
    done: list[str] = []

    def converge(change: Any, report: Any, failures: Any, **arguments: Any) -> None:
        # Stopped here, an update has to finish the site.
        assert machine.record.applied == INTERRUPTED
        done.append(change.__name__)

    monkeypatch.setattr(cli, "converge", converge)
    machine.order(kind)
    deploy = "close_site" if kind == "suspend" else "set_up"
    assert done == (["withdraw_route", deploy] if again else [deploy])


def test_the_record_never_says_that_a_site_is_open_and_finished_before_it_is(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    machine.order("suspend")
    saved: list[tuple[bool, str]] = []
    save = cli.Store.save

    def watch(store: cli.Store, record: Tenant) -> None:
        saved.append((record.suspended, record.applied))
        save(store, record)

    monkeypatch.setattr(cli.Store, "save", watch)
    machine.order("resume")
    assert saved == [(False, "interrupted"), (False, settings().digest)]


@pytest.mark.parametrize("suspended", [True, False])
def test_going_back_to_a_copy_does_not_change_whether_it_is_closed(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suspended: bool
) -> None:
    monkeypatch.setattr(shared, "PARENTS", tmp_path / "parents")
    world.add("site-one", 20000, suspended=not suspended)
    world.back_up()
    record = world.store.load("site-one")
    assert record is not None
    world.store.save(record.model_copy(update={"suspended": suspended}))
    world.restore("site-one", "site-one", replace=True)
    now = world.store.load("site-one")
    assert now is not None
    assert now.suspended == suspended
