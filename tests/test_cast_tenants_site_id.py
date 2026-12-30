"""cast_tenants: two sites that had the same name, one after the other, are never taken for the same one."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

from ops_deploy.services.cast_tenants import agent, backup, cli, feeds, site, site_report
from ops_deploy.services.cast_tenants.config import INTERRUPTED, NUMBERING
from tests.test_cast_tenants import order, settings, tenant
from tests.test_cast_tenants_access import SITE, Hosting, lose, world

__all__ = ["world"]

ONE, TWO = "1b0e3a4c-6f0f-4c59-9f57-1d0f2f7f3f55", "2b0e3a4c-6f0f-4c59-9f57-1d0f2f7f3f55"
EMAIL = "site-one@example.org"


class Management:
    """The other side of the report: what it knows, and what it was told."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, store: cli.Store) -> None:
        (store.root / "agent-token").write_text("fixture-token\n")
        self.known: dict[str, tuple[str, str]] = {}
        self.told: list[dict[str, Any]] = []
        self.status = 200
        monkeypatch.setattr(agent.Api, "_request", self.request)

    def request(self, method: str, path: str, body: dict[str, Any]) -> tuple[int, bytes]:
        assert (method, path) == ("PUT", "/agent/sites")
        if self.status != 200:
            raise agent.ApiError("no", self.status)
        self.told = body["sites"]
        ids = {
            found["slug"]: self.known[found["slug"]][0]
            for found in self.told
            if not found["site_id"] and self.known.get(found["slug"], ("", ""))[1] == found["email"]
        }
        return 200, json.dumps({"ids": ids}).encode()


@pytest.fixture
def management(world: Hosting, monkeypatch: pytest.MonkeyPatch) -> Management:
    return Management(monkeypatch, world.store)


def number(world: Hosting, slug: str = SITE) -> str:
    return world.store.site_id(tenant(slug=slug))


def add(world: Hosting, site_id: str = "", slug: str = SITE, port: int = 20000, **changes: Any) -> None:
    world.add(slug, port, **changes)
    if site_id:
        path = world.store.tenants / f"{slug}.env"
        path.write_text(path.read_text() + f"PDCST_SITE_ID={site_id}\n")


def send(world: Hosting, kind: str, site_id: str = "", **changes: Any) -> str:
    given = order(**{"kind": kind, "slug": SITE, "email": EMAIL, "site_id": site_id, **changes})
    return cli.carry_out(given, world.store, lambda step: None)


def test_a_new_site_gets_the_number_of_its_order_and_keeps_it(world: Hosting) -> None:
    send(world, "create", ONE)
    assert number(world) == ONE
    send(world, "create", ONE)
    send(world, "create")  # typed by an operator
    world.store.save(world.record().model_copy(update={"applied": "older"}))
    assert cli.update_sites(world.store) == 0
    assert number(world) == ONE


@pytest.mark.parametrize("kind", ["create", "remove", "suspend", "resume", "export"])
def test_an_order_for_another_site_with_the_same_name_is_refused(world: Hosting, kind: str) -> None:
    """The same customer may have had both, so the mail address does not tell them apart."""

    add(world, ONE)
    before = world.record()
    given = order(kind=kind, slug=SITE, email=EMAIL, site_id=TWO)
    carry_out = cli.export_order if kind == "export" else cli.carry_out
    with pytest.raises(cli.OrderError, match=r"already taken|somebody else"):
        carry_out(given, world.store, lambda step: None)
    assert world.record() == before
    assert world.done == []


@pytest.mark.parametrize("bad", ["one", ONE.upper(), ONE + "\nDJANGO_DEBUG=true", None])
def test_a_number_that_is_none_is_refused(bad: Any) -> None:
    with pytest.raises(ValueError, match="site_id"):
        order(site_id=bad)


def test_sites_from_before_get_their_numbers_without_an_order(world: Hosting, management: Management) -> None:
    """The podcast of a customer, and one that an operator has set up, which the management site does not know."""

    add(world)
    add(world, slug="site-two", port=20001, suspended=True)
    add(world, TWO, slug="site-three", port=20002)
    add(world, slug="site-copy", port=20003, check_copy=True)
    management.known = {SITE: (ONE, EMAIL)}
    assert cli.report_sites(world.store) == 0
    assert management.told == [
        {"slug": SITE, "site_id": "", "suspended": False, "email": EMAIL},
        {"slug": "site-three", "site_id": TWO, "suspended": False},
        {"slug": "site-two", "site_id": "", "suspended": True, "email": "site-two@example.org"},
    ]
    assert number(world) == ONE
    own = number(world, "site-two")
    assert str(uuid.UUID(own)) == own != ONE
    assert number(world, "site-three") == TWO
    # Each restarted once: only so it reads its environment again. A suspended one stays closed.
    assert world.done == ["set_up site-one", "keep_closed site-two"]
    assert world.record().applied == settings().digest
    cli.report_sites(world.store)
    assert [found["site_id"] for found in management.told] == [ONE, TWO, own]
    assert len(world.done) == 2


def test_the_number_comes_with_the_restart_of_the_deploy(world: Hosting, management: Management) -> None:
    add(world)
    world.store.save(world.record().model_copy(update={"applied": "older"}))
    management.known = {SITE: (ONE, EMAIL)}
    assert cli.update_sites(world.store) == 0
    assert number(world) == ONE
    assert world.done == ["set_up site-one"]


@pytest.mark.parametrize(("status", "code"), [(404, 0), (0, 1), (500, 1)])
def test_without_the_management_site_nothing_is_guessed(
    world: Hosting, management: Management, status: int, code: int
) -> None:
    """404: it is older than the report. The host may be the first one to be updated."""

    add(world)
    management.status = status
    assert cli.report_sites(world.store) == code
    assert world.done == []
    world.store.save(world.record().model_copy(update={"applied": "older"}))
    assert cli.update_sites(world.store) == 0
    assert number(world) == ""


def test_a_number_that_did_not_reach_its_site_is_brought_again(
    world: Hosting, management: Management, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nobody watches the report, and until then the site publishes nothing. But not every five minutes."""

    add(world)
    management.known = {SITE: (ONE, EMAIL)}
    world.breaks = "set_up"
    assert cli.report_sites(world.store) == 1
    # Its environment has the number, but the process may not.
    assert (number(world), world.record().applied) == (ONE, NUMBERING)
    world.breaks = ""
    world.done.clear()
    assert cli.report_sites(world.store) == 0
    assert world.done == []
    record = world.store.path(SITE)
    os.utime(record, (0, record.stat().st_mtime - cli.NUMBER_AGAIN - 1))
    assert cli.report_sites(world.store) == 0
    assert world.done == ["set_up site-one"]
    assert (number(world), world.record().applied) == (ONE, settings().digest)


def test_another_setup_that_fails_leaves_the_number_to_the_report(world: Hosting) -> None:
    add(world, ONE)
    world.store.save(world.record().model_copy(update={"applied": NUMBERING}))
    world.breaks = "set_up"
    with pytest.raises(cli.OrderError):
        cli.set_up(world.record(), settings(), world.store, lambda step: None)
    assert world.record().applied == NUMBERING


def test_what_an_update_owes_is_left_to_the_update(world: Hosting, management: Management) -> None:
    add(world)
    world.store.save(world.record().model_copy(update={"applied": INTERRUPTED}))
    cli.report_sites(world.store)
    assert (world.done, number(world)) == ([], "")
    assert cli.update_sites(world.store) == 0
    cli.report_sites(world.store)
    assert number(world) != ""


def test_many_sites_get_their_numbers_in_several_reports(
    world: Hosting, management: Management, monkeypatch: pytest.MonkeyPatch
) -> None:
    for port, slug in enumerate(("site-one", "site-three", "site-two"), 20000):
        add(world, slug=slug, port=port)
    clock = iter(range(0, 10**6, site_report.SECONDS))
    monkeypatch.setattr("time.monotonic", lambda: next(clock))  # time for one of them
    for done in (1, 2, 3):
        cli.report_sites(world.store)
        assert len(world.done) == done


def test_a_suspension_from_a_backup_is_reported(world: Hosting, management: Management) -> None:
    """The management site has long resumed the site, or suspended it since, and would never know."""

    add(world, ONE, suspended=True)
    world.back_up()
    send(world, "resume", ONE)
    cli.report_sites(world.store)
    assert [found["suspended"] for found in management.told] == [False]
    lose(world)
    world.restore(SITE, SITE)
    cli.report_sites(world.store)
    assert [found["suspended"] for found in management.told] == [True]


# --- the feeds ---

MANAGE = """
import json, sys
print(json.dumps([{"title": "Blog", "kind": "blog", "feeds": ["https://x/blog"]},
    {"title": "Mein Podcast", "kind": "podcast", "feeds": ["https://x/mein/rss.xml", "https://x/other"]}]))
"""


@pytest.fixture
def asked(world: Hosting, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    """The sites whose ``feed_addresses`` ran; in a release that has the command, a script takes its place."""

    path = world.release / feeds.COMMAND
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    ran: list[str] = []
    script = tmp_path / "manage.py"
    script.write_text(MANAGE)

    def command(tenant: Any, settings: Any, name: str) -> str:
        assert name == "feed_addresses"
        ran.append(tenant.slug)
        return f"{sys.executable} {script}"

    monkeypatch.setattr(site, "manage_command", command)
    real = subprocess.run

    def run(words: Any, **options: Any) -> Any:
        # macOS has no timeout(1)
        return real(words[3:] if words[0] == "timeout" and words[3] == "sh" else words, **options)

    monkeypatch.setattr(subprocess, "run", run)
    return ran


def test_the_report_has_the_feeds_and_asks_only_after_a_change(
    world: Hosting, management: Management, asked: list[str]
) -> None:
    add(world, ONE)
    add(world, TWO, slug="site-two", port=20001, suspended=True)
    add(world, TWO, slug="site-copy", port=20002, check_copy=True)
    wanted = [{"title": "Mein Podcast", "url": "https://x/mein/rss.xml"}]
    for _ in range(3):
        cli.report_sites(world.store)
        assert [found.get("feeds") for found in management.told] == [wanted, None]
    assert asked == [SITE]
    world.sql(SITE, "INSERT INTO t VALUES ('renamed')")
    cli.report_sites(world.store)
    cli.report_sites(world.store)
    assert asked == [SITE, SITE]


def test_a_site_that_gives_no_answer_keeps_its_feeds_and_is_asked_again(
    world: Hosting, management: Management, asked: list[str], tmp_path: Path
) -> None:
    add(world, ONE)
    cli.report_sites(world.store)
    before = management.told
    world.sql(SITE, "INSERT INTO t VALUES ('changed')")
    for answer in ("", "print('[{}]')", "print('x' * 10**6)", "print('[1]')"):
        (tmp_path / "manage.py").write_text(answer)
        assert cli.report_sites(world.store) == 0
        assert management.told == before
    assert len(asked) == 5
    nothing = "[]", '[{"title": "Neu", "kind": "podcast", "feeds": []}]'  # it is private now, or has no episode yet
    for answer in nothing:
        world.sql(SITE, "INSERT INTO t VALUES ('changed')")
        (tmp_path / "manage.py").write_text(f"print({answer!r})")
        for _ in range(2):
            cli.report_sites(world.store)
            assert [found["feeds"] for found in management.told] == [[]]
    assert len(asked) == 7


def test_a_release_without_the_command_is_not_asked(world: Hosting, management: Management, asked: list[str]) -> None:
    add(world, ONE)
    (world.release / feeds.COMMAND).unlink()
    cli.report_sites(world.store)
    assert asked == []
    assert "feeds" not in management.told[0]


def test_all_sites_get_their_turn(
    world: Hosting, management: Management, asked: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for port, slug in enumerate(("site-one", "site-three", "site-two"), 20000):
        add(world, ONE, slug=slug, port=port)
    clock = iter(range(0, 10**6, feeds.SECONDS))
    monkeypatch.setattr("time.monotonic", lambda: next(clock))  # time for one of them
    for _ in range(3):
        cli.report_sites(world.store)
    assert sorted(asked) == ["site-one", "site-three", "site-two"]


# --- in parts ---


def test_a_report_is_sent_in_parts(world: Hosting, monkeypatch: pytest.MonkeyPatch) -> None:
    sites = [{"slug": f"site-{n}", "site_id": ONE} for n in range(2000)]
    parts = list(site_report.batches(sites))
    assert len(parts) > 1
    assert [found for part in parts for found in part] == sites
    assert all(len(json.dumps({"sites": part})) < 64 * 1024 for part in parts)


# --- backup and restore ---


def test_a_former_site_does_not_become_the_present_one(world: Hosting) -> None:
    """Backed up, removed, and the name given to the next podcast of the same customer; then the former comes back."""

    add(world, ONE)
    world.back_up()
    lose(world)
    add(world, TWO)
    with pytest.raises(backup.RestoreError, match="another site that had this name"):
        world.restore(SITE, SITE, replace=True)
    assert number(world) == TWO
    # The host is lost, too, and set up from the older backup.
    lose(world)
    world.restore(SITE, SITE)
    assert number(world) == ONE
    for kind in ("create", "remove", "suspend", "resume"):
        with pytest.raises(cli.OrderError):
            send(world, kind, TWO)


def test_a_copy_to_look_at_is_another_site(world: Hosting) -> None:
    add(world, ONE)
    world.back_up()
    world.restore(SITE, "site-copy")
    assert number(world, "site-copy") not in ("", ONE, cli.UNKNOWN)
    assert number(world) == ONE
    world.restore(SITE, SITE, replace=True)
    assert number(world) == ONE


def test_a_copy_without_a_number_opens_to_nobody_before_the_report(world: Hosting, management: Management) -> None:
    add(world)
    world.back_up()
    lose(world)
    world.restore(SITE, SITE)
    assert number(world) == cli.UNKNOWN
    world.back_up("2026-12-24T06-30-00")
    assert json.loads((world.srv / f"export/{SITE}/site/site.json").read_text())["site_id"] == ""
    management.known = {SITE: (ONE, "somebody@example.org")}  # the name has another owner by now
    cli.report_sites(world.store)
    assert number(world) not in ("", ONE, cli.UNKNOWN)

    lose(world)
    world.restore(SITE, SITE)
    management.known = {SITE: (ONE, EMAIL)}
    cli.report_sites(world.store)
    assert number(world) == ONE


@pytest.mark.parametrize(("copied", "wanted"), [(ONE, ONE), ("", cli.UNKNOWN)])
def test_a_site_without_files_gets_the_number_of_its_copy(world: Hosting, copied: str, wanted: str) -> None:
    """As after a restore that broke off before the account was there."""

    add(world, copied)
    world.back_up()
    (world.store.tenants / f"{SITE}.env").unlink()
    shutil.rmtree(world.srv / "sites" / SITE)
    world.restore(SITE, SITE, replace=True)
    assert number(world) == wanted


def test_a_former_site_with_the_same_name_says_nothing_about_a_copy(
    world: Hosting, capsys: pytest.CaptureFixture[str]
) -> None:
    """The copy to look at is of the former site, and the present one is public: nobody knows what the former was."""

    add(world, ONE)
    world.sql(SITE, "CREATE TABLE hosting_siteaccess (id, private); CREATE TABLE hosting_device (name)")
    world.back_up()
    lose(world)
    add(world, TWO)
    world.restore(SITE, "site-copy")
    assert world.state("site-copy")[0]
    assert "nobody can tell here whether it was private" in capsys.readouterr().err


def test_a_name_that_changed_hands_during_the_backup_is_left_out(
    world: Hosting, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    add(world, ONE)
    env = world.store.tenants / f"{SITE}.env"
    world.meanwhile = f"pathlib.Path({str(env)!r}).write_text('PDCST_SITE_ID={TWO}\\n')"
    assert backup.snapshot(world.store, export=world.srv / "export") == backup.SOME_FAILED
    assert not (world.srv / "export" / SITE).exists()


def test_the_environment_has_the_number_only_when_there_is_one() -> None:
    assert "PDCST_SITE_ID" not in site.render_env(tenant(), settings(), "key").reveal().decode()
    assert f"PDCST_SITE_ID={ONE}\n" in site.render_env(tenant(), settings(), "key", "", ONE).reveal().decode()
