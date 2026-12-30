"""cast_tenants: a restore lets nobody back in who was shut out, and shows no private site to strangers."""

from __future__ import annotations

import datetime
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from ops_deploy.core.secrets import SecretContent, SecretRef
from ops_deploy.services.cast_tenants import access, backup, cli, packages, publish, shared, site, transcripts
from ops_deploy.services.cast_tenants.config import CastTenantsConfig, SourceDir
from ops_deploy.services.cast_tenants.deploy import LIST_PRIVATE_SITES, deploy_cast_tenants
from ops_deploy.testing import run_deploy_fake
from tests import fakehost
from tests.test_cast_tenants import SECRETS, _host, _no_lock, order, settings, tenant
from tests.test_cast_tenants_backup import World

GUESTS = "CREATE TABLE hosting_siteaccess (id integer PRIMARY KEY, private bool); CREATE TABLE hosting_device (name)"
SITE = "site-one"


class Hosting(World):
    """With a stand-in for cast_hosting: ``migrate`` makes the tables, the command closes the site as the real one."""

    def __init__(self, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(base, monkeypatch)
        self.release = base / "release"
        monkeypatch.setattr(site, "release_dir", lambda settings: self.release)
        monkeypatch.setattr(shared, "PARENTS", base / "parents")
        self.install()
        # What pyinfra did, each with what a stranger would have seen at that moment; and where it breaks off.
        self.done: list[str] = []
        self.breaks = ""

    def install(self, *, private_sites: bool = True, closes: bool = True) -> None:
        shutil.rmtree(self.release, ignore_errors=True)
        for name, there in ((access.PRIVATE_SITES, private_sites), (access.CLOSE, closes)):
            if there:
                (self.release / name).parent.mkdir(parents=True, exist_ok=True)
                (self.release / name).touch()

    def sql(self, slug: str, *statements: str) -> None:
        with closing(sqlite3.connect(self.srv / "sites" / slug / "db.sqlite3")) as database:
            database.executescript(";".join(statements))

    def switch(self, slug: str, *, private: bool) -> None:
        self.sql(slug, f"INSERT OR REPLACE INTO hosting_siteaccess VALUES (1, {int(private)})")

    def state(self, slug: str) -> tuple[bool, list[str]]:
        """Whether it is private, and whom it lets in."""

        with closing(sqlite3.connect(self.srv / "sites" / slug / "db.sqlite3")) as database:
            private = database.execute("SELECT 1 FROM hosting_siteaccess WHERE private").fetchone()
            return bool(private), [name for (name,) in database.execute("SELECT name FROM hosting_device")]

    def key(self, slug: str) -> str:
        text = (self.store.tenants / f"{slug}.env").read_text()
        return next(line for line in text.splitlines() if line.startswith("DJANGO_SECRET_KEY="))

    def converge(self, change: Any, report: Any, failures: Any, **arguments: Any) -> None:
        super().converge(change, report, failures, **arguments)
        name, record = change.__name__, arguments["tenant"]
        if name == self.breaks == "close_restored":
            raise cli.OrderError("it breaks off")
        if name == "close_restored":
            (self.store.tenants / f"{record.slug}.env").write_bytes(arguments["env"].reveal())
            home = self.srv / "sites" / record.slug
            with closing(sqlite3.connect(home / "db.sqlite3")) as database:
                if (self.release / access.PRIVATE_SITES).exists():
                    database.executescript(GUESTS.replace("TABLE", "TABLE IF NOT EXISTS"))
                options = arguments["options"]
                if options is not None and (options or database.execute("SELECT 1 FROM hosting_siteaccess").fetchone()):
                    assert options in ((), ("--private",))
                    database.executescript(
                        "DELETE FROM hosting_device; INSERT OR REPLACE INTO hosting_siteaccess VALUES (1, 1)"
                    )
        if name != "set_up_account":
            self.done.append(f"{name} {record.slug}")
        if name == self.breaks:
            raise cli.OrderError("it breaks off")

    def order(self, kind: str, slug: str = SITE) -> str:
        email = "site-one@example.org"
        return cli.carry_out(order(kind=kind, slug=slug, email=email), self.store, lambda step: None)

    def record(self, slug: str = SITE) -> Any:
        found = self.store.load(slug)
        assert found is not None
        return found


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Hosting:
    if shutil.which("rsync") is None:
        pytest.skip("rsync")
    return Hosting(tmp_path, monkeypatch)


@pytest.fixture
def closed(world: Hosting) -> Hosting:
    """Open to the public in the backup, with a device that was let in; since then private, and the device is out."""

    world.add(SITE, 20000)
    world.sql(SITE, GUESTS, "INSERT INTO hosting_device VALUES ('phone of a guest')")
    world.back_up()
    world.switch(SITE, private=True)
    world.sql(SITE, "DELETE FROM hosting_device")
    return world


def test_a_site_that_was_closed_since_stays_closed(closed: Hosting, capsys: pytest.CaptureFixture[str]) -> None:
    key = closed.key(SITE)
    closed.restore(SITE, SITE, replace=True)
    assert closed.state(SITE) == (True, [])
    assert closed.record().restored == ""
    # Closed first, and only then does it answer.
    assert closed.done == ["close_restored site-one", "set_up site-one"]
    # The accesses of programs and the sessions hang on the key.
    assert closed.key(SITE) != key
    said = capsys.readouterr().err
    assert "every program needs a new access" in said
    assert "site-one is closed to strangers, because it was private at last" in said


@pytest.mark.parametrize("touched", [False, True])
def test_a_public_podcast_stays_online(world: Hosting, capsys: pytest.CaptureFixture[str], touched: bool) -> None:
    """Once private and open again, it is closed: nobody knows which guests of the copy are still welcome."""

    world.add(SITE, 20000)
    world.sql(SITE, GUESTS)
    if touched:
        world.switch(SITE, private=False)
    world.back_up()
    world.restore(SITE, SITE, replace=True)
    assert world.state(SITE) == (touched, [])
    assert ("closed to strangers, because it was private once" in capsys.readouterr().err) == touched


def lose(world: Hosting, slug: str = SITE) -> None:
    shutil.rmtree(world.srv / "sites" / slug)
    world.store.forget(tenant(slug=slug))
    (world.store.tenants / f"{slug}.env").unlink()


@pytest.mark.parametrize("lost", ["host", "database", "broken"])
def test_without_the_present_state_a_copy_counts_as_private(
    closed: Hosting, capsys: pytest.CaptureFixture[str], lost: str
) -> None:
    key = closed.key(SITE)
    home = closed.srv / "sites" / SITE
    if lost == "host":
        lose(closed)
    else:
        for path in home.glob("db.sqlite3*"):
            path.unlink()
        if lost == "broken":
            (home / "db.sqlite3").write_bytes(b"no database")
    closed.restore(SITE, SITE, replace=lost != "host")
    assert closed.state(SITE) == (True, [])
    assert closed.key(SITE) != key
    said = capsys.readouterr().err
    assert "nobody can tell here whether it was private at last" in said
    assert "Settings > Private site" in said


TAKEN = 1798000000


@pytest.fixture
def lost(world: Hosting) -> Hosting:
    """Three podcasts of a lost host: one never private, one private once, and one that was private in the backup."""

    for number, slug in enumerate(("site-one", "site-two", "site-three")):
        world.add(slug, 20000 + number)
        world.sql(slug, GUESTS, "CREATE TABLE auth_user (last_login)")
        world.sql(slug, "INSERT INTO auth_user VALUES ('2026-12-20 10:00:00'), (NULL)")
        world.sql(slug, f"INSERT INTO hosting_device VALUES ('phone of {slug}')")
    world.switch("site-two", private=False)
    world.switch("site-three", private=True)
    world.back_up()
    for slug in ("site-one", "site-two", "site-three"):
        lose(world, slug)
    return world


def opened(world: Hosting, *slugs: str) -> tuple[int, list[bool]]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(cli, "Store", lambda: world.store)
        code = cli.main(["open-restored", *slugs])
    return code, [world.state(slug)[0] for slug in slugs]


def test_the_operator_opens_the_podcasts_for_the_public_of_a_lost_host(
    lost: Hosting, capsys: pytest.CaptureFixture[str]
) -> None:
    slugs = ("site-one", "site-two", "site-three")
    taken = cli.when(backup.read_state(lost.store.root)[SITE])
    for slug in slugs:
        lost.restore(slug, slug)
        assert lost.state(slug) == (True, [])
    said = capsys.readouterr().err
    assert f"site-one: in the backup of {taken} it never was private" in said
    assert f"site-two: in the backup of {taken} it was public, but private once" in said
    assert f"site-three: in the backup of {taken} it was private" in said
    assert "cast-tenants open-restored site-one\n" in said
    assert "open-restored site-two" not in said
    assert "open-restored site-three" not in said

    assert opened(lost) == (0, [])
    listed = capsys.readouterr().out.splitlines()
    assert listed[0] == f"site-one: closed by its restore; in the backup of {taken} it never was private"
    assert listed[1:] == ["Those that you know to be for the public: cast-tenants open-restored site-one"]

    key = lost.key("site-one")
    # Whatever the operator says, the other two stay closed, and do not keep the first one from opening.
    assert opened(lost, *reversed(slugs)) == (1, [True, True, False])
    # Nobody from the backup is back, and no key that would let in programs or sessions.
    assert lost.state("site-one") == (False, [])
    assert lost.key("site-one") == key
    # The next backup does not say either that it was private once.
    found = access.ask_access(lost.record(), settings(), lost.srv / "sites/site-one/db.sqlite3")
    assert found == access.Access(knows_guests=True, private=False, ever_private=False)
    assert lost.store.never_private() == {}
    capsys.readouterr()
    opened(lost)
    assert "no site that a restore has closed" in capsys.readouterr().out


def test_nobody_opens_a_site_whose_owner_was_there(lost: Hosting, capsys: pytest.CaptureFixture[str]) -> None:
    """They may have seen that it is closed, and want it so."""

    lost.restore(SITE, SITE)
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)  # as Django writes it
    lost.sql(SITE, f"UPDATE auth_user SET last_login = '{now}' WHERE last_login IS NOT NULL")
    assert opened(lost) == (0, [])
    assert SITE not in capsys.readouterr().out
    assert opened(lost, SITE) == (1, [True])
    assert "somebody has signed in there since" in capsys.readouterr().err


def test_what_one_restore_allows_ends_with_the_next(lost: Hosting) -> None:
    """The next one finds a closed site, and nobody can tell any more whether its owner wants it so."""

    lost.restore(SITE, SITE)
    assert list(lost.store.never_private()) == [SITE]
    lost.restore(SITE, SITE, replace=True)
    assert lost.store.never_private() == {}
    assert opened(lost, SITE) == (1, [True])


def test_a_site_is_not_opened_before_its_restore_has_come_to_its_end(
    lost: Hosting, capsys: pytest.CaptureFixture[str]
) -> None:
    lost.breaks = "close_restored"
    with pytest.raises(cli.OrderError):
        lost.restore(SITE, SITE)
    assert opened(lost, SITE)[0] == 1
    assert "has not come to its end" in capsys.readouterr().err
    assert lost.record().restored == "unknown"
    # Then an update closes it, says how to open it, and what the backup said still holds.
    lost.breaks = ""
    assert cli.update_sites(lost.store) == 0
    assert "cast-tenants open-restored site-one" in capsys.readouterr().err
    assert opened(lost, SITE) == (0, [False])


def test_a_backup_of_an_unfinished_restore_never_counts_as_public(world: Hosting) -> None:
    world.add(SITE, 20000)
    world.sql(SITE, GUESTS)
    world.store.save(world.record().model_copy(update={"restored": "unknown"}))
    world.back_up()
    lose(world)
    world.restore(SITE, SITE)
    assert world.state(SITE) == (True, [])
    assert world.store.never_private() == {}


def test_a_backup_during_a_restore_does_not_say_that_the_site_never_was_private(
    closed: Hosting, tmp_path: Path
) -> None:
    """The restore of an old copy puts its files in place while the snapshot runs, and has not closed them yet."""

    shutil.copytree(closed.srv / "export" / SITE / "site", tmp_path / "copy")
    record = closed.store.path(SITE)
    marked = closed.record().model_copy(update={"restored": "private"}).model_dump_json()
    closed.meanwhile = f"""copy = pathlib.Path({str(tmp_path / "copy")!r})
    if home.name == {SITE!r} and copy.exists():
        home.rename(copy.with_name('former'))
        pathlib.Path({str(record)!r}).write_text({marked!r})
        copy.rename(home)
    """
    closed.back_up("2026-12-25T05-30-00")
    assert closed.record().restored == "private"
    lose(closed)
    closed.restore(SITE, SITE, run="2026-12-25T05-30-00")
    assert closed.state(SITE) == (True, [])
    assert closed.store.never_private() == {}


def test_a_private_copy_in_between_is_not_forgotten(lost: Hosting) -> None:
    """A restore of a private copy broke off; then comes an older copy of the same site that never was private."""

    lost.breaks = "close_restored"
    with pytest.raises(cli.OrderError):
        lost.restore(SITE, SITE)
    lost.switch(SITE, private=True)
    lost.breaks = ""
    lost.restore(SITE, SITE, replace=True)
    assert lost.state(SITE) == (True, [])
    assert lost.store.never_private() == {}


def test_the_name_of_a_removed_site_says_nothing_about_the_next_one(world: Hosting) -> None:
    world.add(SITE, 20000)
    world.store.set_never_private(SITE, TAKEN)
    world.store.set_never_private("site-two", TAKEN)
    world.store.forget(world.record())
    assert world.store.never_private() == {"site-two": TAKEN}


def test_a_copy_from_before_private_sites_comes_back_as_it_was(
    world: Hosting, capsys: pytest.CaptureFixture[str]
) -> None:
    world.add(SITE, 20000)
    world.back_up()
    lose(world)
    world.restore(SITE, SITE)
    assert world.state(SITE) == (False, [])
    assert "closed to strangers" not in capsys.readouterr().err


def test_a_copy_to_look_at_is_as_closed_as_the_original(closed: Hosting) -> None:
    closed.restore(SITE, "site-copy")
    assert closed.state("site-copy") == (True, [])
    assert closed.key("site-copy") != closed.key(SITE)

    closed.switch(SITE, private=False)
    closed.restore(SITE, "copy-of-public")
    assert closed.state("copy-of-public") == (False, ["phone of a guest"])

    # The name of the original belongs to somebody else by now, whose site says nothing about this one.
    closed.store.save(closed.record().model_copy(update={"email": "somebody-else@example.org"}))
    closed.restore(SITE, "copy-of-lost")
    assert closed.state("copy-of-lost") == (True, [])


@pytest.mark.parametrize("suspended", [False, True])
def test_a_restore_that_breaks_off_opens_nothing(
    closed: Hosting, monkeypatch: pytest.MonkeyPatch, suspended: bool
) -> None:
    closed.breaks = "close_restored"
    if suspended:
        closed.store.save(closed.record().model_copy(update={"suspended": True}))
    with pytest.raises(cli.OrderError):
        closed.restore(SITE, SITE, replace=True)
    record = closed.record()
    assert (record.restored, record.applied) == ("private", "interrupted")

    # An update, "create", "resume", the start after a boot and the timers: none gets past it.
    assert cli.update_sites(closed.store) == 1
    for kind in ("create", "resume"):
        with pytest.raises(cli.OrderError):
            closed.order(kind)
    assert closed.record().restored == "private"
    monkeypatch.setattr(cli, "start_site", lambda tenant, settings: closed.done.append("started"))
    cli.start_sites(closed.store)
    asked: list[str] = []
    monkeypatch.setattr(publish, "look", lambda tenant, settings: asked.append(tenant.slug))
    assert publish.publish(closed.store, _no_lock, report=closed.store.root / "publish.json") == 0
    monkeypatch.setattr(transcripts, "available", lambda settings: True)
    current = closed.record().model_copy(update={"suspended": False, "applied": settings().digest})
    assert not transcripts.may_work(current, settings())
    assert transcripts.may_work(current.model_copy(update={"restored": ""}), settings())
    # Its package would say that the site is public.
    monkeypatch.setattr(packages, "write_package", lambda *_: closed.done.append("package"))
    with pytest.raises(cli.OrderError, match="restore"):
        cli.export_by_hand(closed.store, SITE, lambda step: None)
    assert (closed.done, asked) == ([], [])

    # The next update finishes the restore, and only then opens the site.
    closed.breaks = ""
    closed.store.save(closed.record().model_copy(update={"suspended": suspended}))
    assert cli.update_sites(closed.store) == 0
    assert closed.state(SITE) == (True, [])
    assert closed.done == ["close_restored site-one", f"{'keep_closed' if suspended else 'set_up'} site-one"]
    assert (closed.record().restored, closed.record().applied) == ("", settings().digest)


def test_whoever_is_let_in_after_the_restore_stays_in(closed: Hosting) -> None:
    """The site was closed, but did not start. The update after it does not close it again."""

    closed.breaks = "set_up"
    with pytest.raises(cli.OrderError):
        closed.restore(SITE, SITE, replace=True)
    key = closed.key(SITE)
    closed.sql(SITE, "INSERT INTO hosting_device VALUES ('new phone')")
    closed.breaks = ""
    assert cli.update_sites(closed.store) == 0
    assert (closed.state(SITE), closed.key(SITE)) == ((True, ["new phone"]), key)


def test_a_lost_site_whose_restore_breaks_off_is_finished_by_an_update(closed: Hosting) -> None:
    lose(closed)
    closed.breaks = "close_restored"
    with pytest.raises(cli.OrderError):
        closed.restore(SITE, SITE)
    # In the next backup it is what it is: a site of which nobody knows whether it was private.
    closed.back_up("2026-12-25T05-30-00")
    closed.breaks = ""
    assert cli.update_sites(closed.store) == 0
    assert closed.state(SITE) == (True, [])
    lose(closed)
    closed.restore(SITE, SITE, run="2026-12-25T05-30-00")
    assert closed.state(SITE) == (True, [])


def test_a_backup_of_an_unfinished_restore_knows_that_the_site_was_private(world: Hosting) -> None:
    """The copy itself is from before private sites, so only its record can tell."""

    world.add(SITE, 20000)
    world.back_up()
    world.sql(SITE, GUESTS)
    world.switch(SITE, private=True)
    world.breaks = "close_restored"
    with pytest.raises(cli.OrderError):
        world.restore(SITE, SITE, replace=True)
    world.back_up("2026-12-25T05-30-00")
    lose(world)
    world.breaks = ""
    world.restore(SITE, SITE, run="2026-12-25T05-30-00")
    assert world.state(SITE) == (True, [])


def test_an_unfinished_restore_is_not_forgotten_by_the_next_one(
    closed: Hosting, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its files say "public", as they did in the backup."""

    closed.breaks = "close_restored"
    with pytest.raises(cli.OrderError):
        closed.restore(SITE, SITE, replace=True)
    shutil.rmtree(closed.srv / "replaced")  # else two of the same second
    rename = os.rename

    def full(source: Any, target: Any) -> None:
        if Path(target) == closed.srv / "sites" / SITE and Path(source).name == "home":
            raise OSError(28, "the disk is full")
        rename(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(os, "rename", full)
        with pytest.raises(OSError, match="full"):
            closed.restore(SITE, SITE, replace=True)
    assert (closed.record().restored, closed.done) == ("private", [])
    closed.breaks = ""
    closed.restore(SITE, SITE, replace=True)
    assert closed.state(SITE) == (True, [])


def test_files_that_come_back_keep_their_guests(closed: Hosting, monkeypatch: pytest.MonkeyPatch) -> None:
    """The exchange failed, so nothing of the backup is there."""

    closed.sql(SITE, "INSERT INTO hosting_device VALUES ('present phone')")
    key, rename = closed.key(SITE), os.rename

    def full(source: Any, target: Any) -> None:
        if Path(source).name == "home":
            raise OSError(28, "the disk is full")
        rename(source, target)

    monkeypatch.setattr(os, "rename", full)
    with pytest.raises(OSError, match="full"):
        closed.restore(SITE, SITE, replace=True)
    assert (closed.state(SITE), closed.key(SITE)) == ((True, ["present phone"]), key)
    assert (closed.record().restored, closed.done) == ("", ["set_up site-one"])


# --- a cast_hosting without the command, or without private sites ---


@pytest.mark.parametrize("private_sites", [False, True])
def test_without_the_command_a_podcast_from_before_private_sites_comes_back(
    world: Hosting, private_sites: bool
) -> None:
    world.install(private_sites=private_sites, closes=False)
    world.add(SITE, 20000)
    world.back_up()
    key = world.key(SITE)
    world.restore(SITE, SITE, replace=True)
    world.restore(SITE, "site-copy")
    lose(world)
    world.restore(SITE, SITE)
    assert world.record().applied == settings().digest
    assert world.record().restored == world.record("site-copy").restored == ""
    assert world.key(SITE) != key  # no access of a program in any case


@pytest.mark.parametrize("step", ["account", "files"])
def test_a_restore_that_never_had_files_can_begin_again(
    world: Hosting, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """Also with a cast_hosting of today, and it comes back as the copy is."""

    world.install(private_sites=False, closes=False)
    world.add(SITE, 20000)
    world.back_up()
    lose(world)

    def full(*_: Any, **__: Any) -> None:
        raise OSError(28, "the disk is full")

    def chown(path: Any, user: str, group: str) -> None:
        if not (world.store.tenants / f"{SITE}.env").exists():  # written together with the account
            raise LookupError(f"no such user: {user!r}")

    monkeypatch.setattr(shutil, "chown", chown)
    with monkeypatch.context() as patch:
        patch.setattr(*((cli, "converge") if step == "account" else (backup, "prepare")), full)
        with pytest.raises(OSError, match="full"):
            world.restore(SITE, SITE)
    assert world.record().restored == "unknown"
    with pytest.raises(cli.OrderError, match="files"):
        world.order("create")  # no empty podcast in its place
    world.restore(SITE, SITE, replace=True)
    assert (world.record().restored, world.record().applied) == ("", settings().digest)


def test_without_the_command_a_copy_with_guests_stays_closed(
    closed: Hosting, capsys: pytest.CaptureFixture[str]
) -> None:
    closed.switch(SITE, private=False)
    closed.install(closes=False)
    # The present site is there and right, so it goes on.
    with pytest.raises(backup.RestoreError, match="no close_restored_site"):
        closed.restore(SITE, SITE, replace=True)
    assert closed.state(SITE) == (False, [])
    assert closed.record().restored == ""
    assert closed.done == ["set_up site-one"]

    closed.done.clear()
    lose(closed)
    with pytest.raises(cli.OrderError):
        closed.restore(SITE, SITE)
    assert cli.update_sites(closed.store) == 1
    assert "stays closed" in capsys.readouterr().err
    assert (closed.done, closed.record().restored) == ([], "unknown")
    closed.install()
    assert cli.update_sites(closed.store) == 0
    assert closed.state(SITE) == (True, [])


def test_a_release_without_private_sites_never_gets_a_private_one(
    closed: Hosting, capsys: pytest.CaptureFixture[str]
) -> None:
    """The deploy looks before it begins. This one was closed only after that."""

    before = closed.record()
    closed.install(private_sites=False, closes=False)
    (closed.store.root / "config.json").write_text(settings(release="c" * 40).model_dump_json())
    assert cli.update_sites(closed.store) == 1
    assert "site-one is private and was left as it is" in capsys.readouterr().err
    assert (closed.done, closed.record()) == ([], before)
    closed.switch(SITE, private=False)
    assert cli.update_sites(closed.store) == 0


def test_a_tool_from_before_cannot_read_the_record() -> None:
    assert "restored" not in tenant().model_dump_json()
    assert json.loads(tenant(restored="public").model_dump_json())["restored"] == "public"


def test_a_stopped_site_does_not_come_back_with_the_host(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``cast-tenants.target`` starts every enabled unit after a boot, whatever the record says."""

    monkeypatch.setattr(shared, "PARENTS", tmp_path)
    ran: list[str] = []
    codes = {"stop": 0}

    def run(command: Any, **options: Any) -> Any:
        if isinstance(command, list):
            ran.append(" ".join(command))
        return subprocess.CompletedProcess(command, codes.get(command[1], 0) if isinstance(command, list) else 0)

    monkeypatch.setattr(subprocess, "run", run)
    shared.stop(tenant())
    unit = "cast-tenant-my-podcast.service"
    assert ran == [f"systemctl stop {unit}", f"systemctl disable --quiet {unit}"]
    ran.clear()
    codes["stop"] = 5  # shared or suspended: no such unit
    shared.stop(tenant())
    assert ran == [f"systemctl stop {unit}"]


def test_the_steps_after_a_restore_start_nothing() -> None:
    def run(options: Any) -> Any:
        env = SecretContent("A=b\n")
        return run_deploy_fake(site.close_restored, tenant(), settings(), env, options, responses=_host(user=True))

    done = run(("--private",))
    assert done.succeeded, done.error
    assert list(dict.fromkeys(op.name.split(" | ")[1] for op in done.ops)) == ["account", "database", "access"]
    commands = done.executed_commands
    (close,) = [number for number, command in enumerate(commands) if "close_restored_site --private" in command]
    (migrate,) = [number for number, command in enumerate(commands) if "migrate" in command]
    assert migrate < close
    assert "runuser -u cast-20000" in commands[close]
    assert not [word for word in ("traefik", "systemctl", "/etc/systemd", "cast-parent") if word in " ".join(commands)]
    assert "close_restored_site" in " ".join(run(()).executed_commands)
    assert "close_restored_site" not in " ".join(run(None).executed_commands)


# --- the look before a deploy ---


@pytest.fixture
def ask(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., list[str]]:
    """Run the script of the deploy on directories below ``tmp_path``, without other accounts."""

    (tmp_path / "bin").mkdir()
    fake = tmp_path / "bin/timeout"
    fake.write_text('#!/bin/sh\nwhile [ "$1" != -I ]; do shift; done\nexec "$PYTHON" "$@"\n')
    fake.chmod(0o755)
    (tmp_path / "tenants").mkdir()
    monkeypatch.setenv("PATH", f"{tmp_path}/bin:{os.environ['PATH']}")
    monkeypatch.setenv("PYTHON", sys.executable)
    script = LIST_PRIVATE_SITES.read_text()
    script = script.replace("/etc/cast-tenants/tenants", str(tmp_path / "tenants"))
    script = script.replace("/srv/cast-tenants", str(tmp_path))

    def run() -> list[str]:
        command = [sys.executable, "-I", "-c", script, access.SITE_ACCESS.read_text()]
        return subprocess.run(command, check=True, capture_output=True, text=True).stdout.split()

    return run


def test_the_deploy_finds_every_private_site(ask: Callable[[], list[str]], tmp_path: Path) -> None:
    def add(slug: str, *statements: str, **changes: Any) -> None:
        record = tenant(slug=slug, **changes)
        (tmp_path / "tenants" / f"{slug}.json").write_text(record.model_dump_json())
        (tmp_path / "sites" / slug).mkdir(parents=True)
        if statements:
            with closing(sqlite3.connect(tmp_path / "sites" / slug / "db.sqlite3")) as database:
                database.executescript(";".join(statements))

    private, public = "INSERT INTO hosting_siteaccess VALUES (1, 1)", "INSERT INTO hosting_siteaccess VALUES (1, 0)"
    assert ask() == []
    add("before", "CREATE TABLE t (v)")
    add("never", GUESTS)
    add("opened", GUESTS, public)
    add("unfinished")
    add("broken")
    (tmp_path / "sites/broken/db.sqlite3").write_bytes(b"no database")
    assert ask() == []  # no release here has private sites
    add("without-files", restored="unknown")
    add("lost", GUESTS, restored="unknown")
    assert ask() == []
    add("unfinished-private", restored="private")
    assert ask() == ["unfinished-private"]
    path = tmp_path / "releases/abc" / access.PRIVATE_SITES
    path.parent.mkdir(parents=True)
    path.touch()
    add("closed", GUESTS, private)
    add("suspended", GUESTS, private, suspended=True)
    assert ask() == ["broken", "closed", "lost", "suspended", "unfinished-private"]


@pytest.mark.parametrize(
    ("known", "found", "refused"), [(False, ["a", "b"], True), (False, [], False), (True, ["a"], False)]
)
def test_a_deploy_that_would_open_private_sites_changes_nothing(
    tmp_path: Path, known: bool, found: list[str], refused: bool
) -> None:
    source = SourceDir(path=tmp_path, commit="a" * 40)
    if known:
        (tmp_path / "hosting").mkdir()
        (tmp_path / access.PRIVATE_SITES).touch()
    cfg = CastTenantsConfig(
        source=source, tool=source, domain="example.org", agent_url="https://example.org",
        secrets=SecretRef("secrets/fixture.yml"),
    )  # fmt: skip
    ready = {f"test -e /srv/cast-tenants/{kind}": ["ready"] for kind in ("releases", "tools")}
    responses = {**fakehost.LINUX, **ready, "if test -d /etc/cast-tenants/tenants": found}
    run = run_deploy_fake(deploy_cast_tenants, cfg, SECRETS, responses=responses)
    assert run.succeeded != refused
    if refused:
        assert "these to everybody: a, b. Nothing was changed" in str(run.error)
        assert run.executed_commands == run.uploaded_paths == []
