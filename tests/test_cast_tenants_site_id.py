"""cast_tenants: two sites that had the same name, one after the other, are never taken for the same one."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest

from ops_deploy.services.cast_tenants import agent, backup, cli, site, site_report
from ops_deploy.services.cast_tenants.config import INTERRUPTED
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


def test_a_site_that_waits_for_its_update_or_is_busy_gets_its_number_later(
    world: Hosting, management: Management, monkeypatch: pytest.MonkeyPatch
) -> None:
    add(world)
    management.known = {SITE: (ONE, EMAIL)}
    world.breaks = "set_up"
    assert cli.report_sites(world.store) == 0
    # Its environment has the number, but the process may not: the update makes up for it.
    assert world.record().applied == INTERRUPTED
    world.breaks = ""
    assert cli.update_sites(world.store) == 0
    assert number(world) == ONE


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


def test_a_site_without_files_gets_the_number_of_its_copy(world: Hosting) -> None:
    add(world, ONE)
    world.back_up()
    (world.store.tenants / f"{SITE}.env").unlink()
    world.restore(SITE, SITE, replace=True)
    assert number(world) == ONE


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
