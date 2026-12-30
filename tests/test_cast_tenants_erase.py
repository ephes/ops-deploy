"""cast_tenants: a customer has left and wants everything deleted. Only a suspended site, and only this very one."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from ops_deploy.services.cast_tenants import backup, cli, site
from ops_deploy.services.cast_tenants.config import Tenant
from ops_deploy.testing import run_deploy_fake
from tests.test_cast_tenants import _host, order, tenant
from tests.test_cast_tenants_backup import World, world

__all__ = ["world"]

ONE, TWO = "1b0e3a4c-6f0f-4c59-9f57-1d0f2f7f3f55", "2b0e3a4c-6f0f-4c59-9f57-1d0f2f7f3f55"
SITE, EMAIL = "site-one", "site-one@example.org"


class Host:
    """A host with a backup, where the deploy ``erase`` deletes for real and may stop before a file is gone."""

    def __init__(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
        self.world, self.store = world, world.store
        self.stop_before = ""
        self.erased: list[str] = []
        monkeypatch.setattr(cli, "converge", self.converge)

    def add(self, slug: str = SITE, port: int = 20000, *, site_id: str = ONE, **changes: Any) -> Path:
        home = self.world.add(slug, port, **{"test": False, "suspended": True, **changes})
        path = self.store.tenants / f"{slug}.env"
        path.write_text(path.read_text() + (f"PDCST_SITE_ID={site_id}\n" if site_id else ""))
        return home

    def converge(self, change: Any, report: Any, failures: dict[str, str], *, tenant: Tenant) -> None:
        assert change is site.erase
        assert set(failures.values()) == {cli.ERASE_FAILURE}
        self.erased.append(tenant.slug)
        home, env = self.world.srv / "sites" / tenant.slug, self.store.tenants / f"{tenant.slug}.env"
        for name, path in (("home", home), ("env", env), ("record", None)):  # as the commands of the deploy
            if self.stop_before == name:
                self.stop_before = ""
                raise SystemExit(143)
            if path is not None:
                shutil.rmtree(path, ignore_errors=True) if path.is_dir() else path.unlink(missing_ok=True)

    def erase(self, **changes: Any) -> str:
        given = order(**{"kind": "erase", "slug": SITE, "email": EMAIL, "site_id": ONE, "test": False, **changes})
        return cli.carry_out(given, self.store, lambda step: None)

    def left(self) -> list[str]:
        """Every place below the two directories of the host that has the name of the site."""

        roots = (self.world.srv, self.store.root)
        return [str(path.relative_to(root)) for root in roots for path in root.rglob("*") if SITE in str(path)]


@pytest.fixture
def host(world: World, monkeypatch: pytest.MonkeyPatch) -> Host:
    return Host(world, monkeypatch)


def test_nothing_of_a_suspended_site_is_left_and_the_others_stay(host: Host) -> None:
    host.add()
    host.add("site-one-more", 20001, site_id=TWO)
    host.world.back_up()
    replaced = host.world.srv / "replaced"
    for name in ("site-one-20261229T101112", "site-one-more-20261229T101112"):
        (replaced / name / "media").mkdir(parents=True)

    assert host.erase() == ""

    assert host.store.load(SITE) is None
    left = [name for name in host.left() if "site-one-more" not in name]
    assert all(name.startswith("export/site-one") for name in left)
    assert "export/site-one/site/db.sqlite3" in left  # the runner may be fetching it
    assert host.store.load("site-one-more") is not None
    assert sorted(path.name for path in replaced.iterdir()) == ["site-one-more-20261229T101112"]
    assert (host.world.srv / "export/site-one-more/site/db.sqlite3").exists()
    # The next backup is one of the others alone.
    host.world.back_up("2026-12-25T05-30-00")
    assert host.world.result["success"]
    assert list(backup.read_state(host.store.root)) == ["site-one-more"]
    assert [name for name in host.left() if "site-one-more" not in name] == []


@pytest.mark.parametrize("before", ["home", "env", "record"])
def test_an_order_that_stopped_may_come_again(host: Host, before: str) -> None:
    host.add()
    host.add("site-two", 20001, site_id=TWO)
    host.world.back_up()
    host.stop_before = before
    with pytest.raises(SystemExit):
        host.erase()
    # Until then nothing sets up, copies or reports what is left of it.
    left = host.store.load(SITE)
    assert left is not None
    assert (left.suspended, left.applied) == (True, "")
    assert cli.stale(host.store) == []
    host.world.back_up("2026-12-25T05-30-00")
    assert host.world.result["success"]

    # And nothing opens it again, or sets up an empty one.
    for kind in ("resume", "suspend"):
        with pytest.raises(cli.OrderError, match="has begun"):
            host.erase(kind=kind)
    with pytest.raises(cli.OrderError, match="is suspended"):
        host.erase(kind="create")
    with pytest.raises(backup.RestoreError, match="being deleted"):
        cli.restore_site(host.store, json.dumps({"source": SITE, "slug": SITE, "replace": True}))

    host.erase()
    assert host.left() == []
    host.erase()  # its result did not arrive
    assert host.erased == [SITE, SITE]


def test_an_update_that_had_the_site_on_its_list_leaves_it(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    host.add()
    host.stop_before = "home"
    listed = host.store.all()
    with pytest.raises(SystemExit):
        host.erase()
    monkeypatch.setattr(cli, "stale", lambda store: listed)
    monkeypatch.setattr(cli, "set_up", lambda *args, **more: pytest.fail("set up again"))
    assert cli.update_sites(host.store) == 0


def test_what_a_restore_has_kept_is_deleted_also_when_the_record_was_the_last_thing_that_went(host: Host) -> None:
    host.add()
    kept = host.world.srv / "replaced" / f"{SITE}-20261229T101112"
    kept.mkdir(parents=True)
    host.store.path(SITE).unlink()
    host.store.set_never_private(SITE, 1)
    host.erase()
    assert not kept.exists()
    assert host.store.never_private() == {}
    assert host.erased == []


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"email": "other@example.org"}, "somebody else"),
        ({"site_id": TWO}, "somebody else"),
    ],
)
def test_only_this_very_site(host: Host, changes: dict[str, str], reason: str) -> None:
    home = host.add()
    before = host.store.load(SITE)
    with pytest.raises(cli.OrderError, match=reason):
        host.erase(**changes)
    assert (host.store.load(SITE), host.erased) == (before, [])
    assert (home / "db.sqlite3").exists()


def test_an_order_without_a_number_is_none() -> None:
    with pytest.raises(ValueError, match="by its number"):
        order(kind="erase")


def test_only_a_suspended_site(host: Host) -> None:
    for slug, port, test in ((SITE, 20000, False), ("site-two", 20001, True)):
        host.add(slug, port, suspended=False, test=test)
        with pytest.raises(cli.OrderError, match="not suspended"):
            host.erase(slug=slug, email=f"{slug}@example.org")
    assert host.erased == []
    with pytest.raises(ValueError, match="only suspended"):
        run_deploy_fake(site.erase, tenant(), responses=_host(user=True))


def test_a_site_whose_number_nobody_knows_waits_for_it(host: Host) -> None:
    """From before there were numbers, or from a copy without one; the next report brings it."""

    host.add(site_id="")
    with pytest.raises(cli.OrderError, match="does not know the number"):
        host.erase()
    path = host.store.tenants / f"{SITE}.env"
    path.write_text(path.read_text() + f"PDCST_SITE_ID={cli.UNKNOWN}\n")
    with pytest.raises(cli.OrderError, match="does not know the number"):
        host.erase()
    assert host.erased == []


def test_a_copy_to_look_at_would_be_left(host: Host) -> None:
    host.add()
    host.add("site-copy", 20001, site_id=TWO, check_copy=True)
    copy = host.store.load("site-copy")
    assert copy is not None
    host.store.save(copy.model_copy(update={"email": EMAIL}))
    host.add("site-other", 20002, site_id=TWO, check_copy=True)
    with pytest.raises(cli.OrderError, match=r"remove them first: site-copy$"):
        host.erase()
    assert host.erased == []


def test_remove_still_refuses_what_erase_takes(host: Host) -> None:
    host.add(test=True)
    with pytest.raises(cli.OrderError, match="resume it first"):
        host.erase(kind="remove")


@pytest.mark.parametrize("shared", [False, True])
def test_the_deploy_waits_for_a_backup_and_then_deletes_everything(shared: bool) -> None:
    run = run_deploy_fake(site.erase, tenant(suspended=True, test=False, shared=shared), responses=_host(user=True))
    assert run.succeeded, run.error
    assert list(dict.fromkeys(op.name.split(" | ")[1] for op in run.ops)) == ["address", "service", "data"]
    commands = "\n".join(run.executed_commands)
    places = [
        commands.index(part)
        for part in (
            "systemctl disable --now cast-tenant-my-podcast.service",
            "! pgrep -u cast-20000",
            "userdel cast-20000",
            "rm -rf --one-file-system -- /srv/cast-tenants/sites/my-podcast /srv/cast-tenants/packages/my-podcast",
            # Last: it has the number, by which an order that comes again knows the site.
            "rm -f -- /etc/cast-tenants/tenants/my-podcast.env",
        )
    ]
    assert places == sorted(places)
