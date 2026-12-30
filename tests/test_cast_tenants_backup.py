"""cast_tenants: a site into the backup and back, with the real scripts, files and rsync.

The host's directories and the bucket are directories below ``tmp_path``; only
accounts, systemd, ssh and mc are stand-ins.
"""

from __future__ import annotations

import contextlib
import datetime
import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from ops_deploy.services.cast_tenants import access, backup, cli, publish, shared, site, status
from tests.test_cast_tenants import _no_lock, order, settings, tenant
from tests.test_echoport_runner_fresh_install import load_runner

RUN = "2026-12-24T05-30-00"
AUDIO = b"ID3" + bytes(range(256)) * 40
# Where the sites name their files, as ``file_columns`` finds it out; the last table comes with their next update.
COLUMNS = [["audio", "mp3", "media"], ["transcript", "vtt", "private-media"], ["later", "file", "media"]]


START = '\n\nif __name__ == "__main__":'
MEANWHILE = """

import pathlib, time
copy_only, takes = copy_database, []
time.sleep = lambda seconds: None

def copy_database(source, target):
    copy_only(source, target)
    takes.append(1)
    take, home = len(takes), pathlib.Path(source).parent
    """


class World:
    """The hosting host, the runner's host and the bucket."""

    def __init__(self, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.srv, self.bucket = base / "srv", base / "bucket"
        self.transferred: list[str] = []
        for path in (self.srv / "sites", self.srv / "export", self.srv / "incoming", self.bucket, base / "etc/tenants"):
            path.mkdir(parents=True)
        (base / "etc/config.json").write_text(settings().model_dump_json())
        self.store = cli.Store(base / "etc")
        self.release = base / "release"
        monkeypatch.setattr(site, "release_dir", lambda settings: self.release)
        self.install()
        monkeypatch.setattr(site, "home", lambda t: self.srv / "sites" / t.slug)
        monkeypatch.setattr(backup, "INCOMING", self.srv / "incoming")
        monkeypatch.setattr(backup.take_in, "__kwdefaults__", {"incoming": self.srv / "incoming"})
        monkeypatch.setattr(backup, "REPLACED", self.srv / "replaced")
        monkeypatch.setattr(os, "chown", lambda *_: None)
        monkeypatch.setattr(shutil, "chown", lambda *_: None)
        self.stopped: list[str] = []
        # What happens on the site right after its database was copied: Python that has ``home`` and ``take`` (1, 2, …).
        self.meanwhile = "pass"
        real = subprocess.run

        def run(command: list[str], **options: Any) -> Any:
            if "runuser" in command[:5]:  # the site's account; the script itself is the real one
                *words, script = command[command.index("-I") :]
                return real(
                    [sys.executable, *words, script.replace(START, MEANWHILE + self.meanwhile + START)], **options
                )
            if command[0] == "systemctl":
                self.stopped.append(command[-1])
                return subprocess.CompletedProcess(command, 0)
            return real(command, **options)

        monkeypatch.setattr(subprocess, "run", run)
        # pyinfra's part of a restore: accounts, units and routes.
        monkeypatch.setattr(backup, "file_columns", lambda settings: COLUMNS, raising=False)
        monkeypatch.setattr(cli, "locked", _no_lock)
        monkeypatch.setattr(cli, "port_free", lambda port: True)
        monkeypatch.setattr(cli, "converge", self.converge)
        monkeypatch.setattr("time.sleep", lambda seconds: None)

        self.runner = load_runner("cast-tenants-backup")
        self.runner.LOCK_FILE = str(base / "lock")
        (base / "lock").touch()
        self.runner.run_cmd = self.run_cmd
        self.runner._emit = lambda obj: None
        self.result: dict[str, Any] = {}
        self.runner.emit_result = lambda success, **values: self.result.update(success=success, **values)
        self.finish = ("", "")
        self.runner.finish_stdout = lambda status, message: setattr(self, "finish", (status, message))
        self.works = 0

        def work_dir(prefix: str) -> Path:
            self.works += 1
            path = base / f"work-{self.works}"
            path.mkdir()
            return path

        self.runner.create_run_dir = work_dir

    def install(self, *, private_sites: bool = True, shuts_out: bool = True) -> None:
        """What of a cast_hosting the command looks at."""

        shutil.rmtree(self.release, ignore_errors=True)
        parts = [access.PRIVATE_SITES] if private_sites else []
        for name in (*parts, *((access.CLOSE, access.SWITCH_OFF) if shuts_out else ())):
            (self.release / name).parent.mkdir(parents=True, exist_ok=True)
            (self.release / name).touch()

    def converge(self, change: Any, report: Any, failures: Any, **arguments: Any) -> None:
        if change is site.set_up_account:
            site.home(arguments["tenant"]).mkdir(exist_ok=True)  # type: ignore[attr-defined]
        if change in (site.set_up_account, site.set_up, site.keep_closed):
            path = self.store.tenants / f"{arguments['tenant'].slug}.env"
            path.write_bytes(arguments["env"].reveal())

    def add(self, slug: str, port: int, **changes: Any) -> Path:
        home = self.srv / "sites" / slug
        (home / "media/cast_audio").mkdir(parents=True)
        (home / "media/cast_audio/folge eins ü.mp3").write_bytes(AUDIO)
        (home / "media/leer.txt").touch()
        (home / "private-media").mkdir()
        (home / "private-media/transkript.vtt").write_text(f"only {slug}")
        (home / "cache").mkdir()
        (home / "cache/page").write_text("not in the backup")
        with closing(sqlite3.connect(home / "db.sqlite3")) as database:
            database.executescript(
                f"""PRAGMA journal_mode=WAL; CREATE TABLE t (v); INSERT INTO t VALUES ('{slug}');
                CREATE TABLE audio (title, mp3); CREATE TABLE transcript (vtt);
                INSERT INTO audio VALUES ('one', 'cast_audio/folge eins ü.mp3'), ('without a file', '');
                INSERT INTO transcript VALUES ('transkript.vtt');"""
            )
        record = tenant(slug=slug, port=port, applied=settings().digest, email=f"{slug}@example.org", **changes)
        self.store.save(record)
        (self.store.tenants / f"{slug}.env").write_text(f"DJANGO_SECRET_KEY=key-of-{slug}-{'x' * 30}\n")
        return home

    # the commands of the runner

    def local(self, path: str) -> str:
        path = path.removeprefix("root@staging.example.invalid:")
        return path.replace("/srv/cast-tenants", str(self.srv)).replace("backup-cast-tenants", str(self.bucket))

    def run_cmd(self, args: list[str]) -> str:
        if args[0] == "ssh":
            if args[-1] == "systemctl start cast-tenants-snapshot.service":
                assert backup.snapshot(self.store, export=self.srv / "export") in (0, backup.SOME_FAILED)
                return ""
            subprocess.run(["mkdir", "-p", self.local(args[-1].removeprefix("mkdir -p "))], check=True)
            return ""
        if args[0] == "rsync":
            shell = args.index("-e")
            command = [*args[:shell], "-v", *args[shell + 2 : -2], *map(self.local, args[-2:])]
            output = subprocess.run(command, check=True, capture_output=True, text=True).stdout
            self.transferred += [line for line in output.splitlines() if self.runner.SHA256.fullmatch(line)]
            return output
        assert args[0] == self.runner.MC_PATH
        words = [self.local(word) for word in args[1:] if not word.startswith("--")]
        if words[0] == "cat":
            return Path(words[1]).read_text()
        if words[0] == "ls":
            top = Path(words[1])
            files = [path for path in top.rglob("*") if path.is_file()]
            entries = [
                {"status": "success", "key": str(path.relative_to(top)), "size": path.stat().st_size} for path in files
            ]
            return "\n".join(json.dumps(entry) for entry in entries)
        *sources, target = words[1:]
        for source in sources:
            if source.endswith("/"):
                shutil.copytree(source, target, dirs_exist_ok=True)
            else:
                place = Path(target, Path(source).name) if target.endswith("/") else Path(target)
                place.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, place)
        return ""

    def back_up(self, run: str = RUN) -> int:
        self.transferred.clear()
        code: int = self.runner.backup("backups", f"cast-tenants/{run}", run)
        return code

    def restore(self, slug: str, new: str, *, run: str | None = None, replace: bool = False) -> str:
        self.runner.fetch("backups", slug, run, "upload")
        order = {"source": "upload", "slug": new, "replace": replace}
        return cli.restore_site(self.store, json.dumps(order))


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    if shutil.which("rsync") is None:
        pytest.skip("rsync")
    return World(tmp_path, monkeypatch)


def content(home: Path) -> dict[str, Any]:
    """What visitors and editors see of a site: rows and files, without the cache."""

    with closing(sqlite3.connect(home / "db.sqlite3")) as database:
        rows = database.execute("SELECT v FROM t").fetchall()
    files = {
        str(path.relative_to(home)): path.read_bytes()
        for folder in ("media", "private-media")
        for path in (home / folder).rglob("*")
        if path.is_file()
    }
    return {"rows": rows, **files}


def exported(world: World, slug: str) -> list[str]:
    return [file["path"] for file in json.loads((world.srv / "export" / slug / "site/files.json").read_text())]


def test_a_site_comes_back_under_another_name(world: World) -> None:
    one, two = world.add("site-one", 20000, test=False), world.add("site-two", 20001)
    before = content(one)
    world.back_up()
    assert world.result["success"]
    assert world.result["key"] == f"cast-tenants/{RUN}"

    assert world.restore("site-one", "site-copy") == "https://site-copy.staging.example.org/"

    copy = world.srv / "sites/site-copy"
    assert content(copy) == before == content(one)
    assert content(two)["rows"] == [("site-two",)]
    assert not (copy / "cache").exists()
    record = world.store.load("site-copy")
    assert record is not None
    assert record.test
    assert record.email == "site-one@example.org"
    assert record.port not in (20000, 20001)
    assert "key-of-site-one" not in (world.store.tenants / "site-copy.env").read_text()
    assert list((world.srv / "incoming").iterdir()) == []
    assert list(world.srv.glob(".restoring*")) == []


def due(world: World, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The sites on which a run of the timer lets Wagtail publish."""

    published: list[str] = []
    monkeypatch.setattr(publish, "publish_site", lambda tenant, settings: published.append(tenant.slug))
    assert publish.publish(world.store, _no_lock, report=world.store.root / "publish.json") == 0
    return published


@pytest.mark.parametrize("suspended", [False, True])
def test_a_copy_to_look_at_publishes_nothing_and_can_always_go(
    world: World, monkeypatch: pytest.MonkeyPatch, suspended: bool
) -> None:
    """The backup has a date for an episode that was called off since."""

    home = world.add("site-one", 20000, test=False, suspended=suspended)
    with closing(sqlite3.connect(home / "db.sqlite3")) as database:
        database.executescript(
            """CREATE TABLE wagtailcore_revision (approved_go_live_at datetime);
            CREATE TABLE wagtailcore_page (live bool, expire_at datetime);
            INSERT INTO wagtailcore_revision VALUES (datetime('now', '-1 minute'));"""
        )
    world.back_up()
    with closing(sqlite3.connect(home / "db.sqlite3")) as database:
        database.execute("DELETE FROM wagtailcore_revision")
        database.commit()

    world.restore("site-one", "site-copy")
    assert due(world, monkeypatch) == []
    # Its own backup, an update and "resume" leave it what it is.
    world.back_up("2026-12-25T05-30-00")
    email = "site-one@example.org"
    if suspended:
        cli.carry_out(order(kind="resume", slug="site-copy", email=email), world.store, print)
    (world.store.root / "config.json").write_text(settings(release="c" * 40).model_dump_json())
    assert cli.update_sites(world.store) == 0
    assert due(world, monkeypatch) == []

    if suspended:
        cli.carry_out(order(kind="suspend", slug="site-copy", email=email), world.store, print)
    cli.carry_out(order(kind="remove", slug="site-copy", email=email), world.store, print)
    assert world.store.load("site-copy") is None
    shutil.rmtree(world.srv / "sites/site-copy")
    # Lost and restored under its own name it is still a copy.
    world.restore("site-copy", "site-copy", run="2026-12-25T05-30-00")
    assert due(world, monkeypatch) == []


def test_only_a_decision_of_its_own_makes_a_copy_publish(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    home = world.add("site-one", 20000)
    with closing(sqlite3.connect(home / "db.sqlite3")) as database:
        database.executescript(
            """CREATE TABLE wagtailcore_revision (approved_go_live_at datetime);
            CREATE TABLE wagtailcore_page (live bool, expire_at datetime);
            INSERT INTO wagtailcore_revision VALUES (datetime('now', '-1 minute'));"""
        )
    world.back_up()
    world.restore("site-one", "site-copy")
    assert due(world, monkeypatch) == ["site-one"]  # a test site, but no copy

    monkeypatch.setattr(cli, "Store", lambda: world.store)
    assert cli.main(["activate", "site-copy"]) == 0
    assert due(world, monkeypatch) == ["site-copy", "site-one"]
    record = world.store.load("site-copy")
    assert record is not None
    assert (record.test, record.check_copy) == (True, False)
    # Neither a site that is none nor one that is not there.
    assert [cli.main(["activate", slug]) for slug in ("site-one", "site-copy", "nobody")] == [1, 1, 1]


def test_a_lost_site_comes_back_as_it_was(world: World) -> None:
    home = world.add("site-one", 20000, test=False)
    before = content(home)
    world.back_up()
    shutil.rmtree(home)
    world.store.forget("site-one")
    (world.store.tenants / "site-one.env").unlink()

    world.restore("site-one", "site-one")

    assert content(home) == before
    record = world.store.load("site-one")
    assert record is not None
    assert not record.test


def test_a_lost_host_gets_all_its_sites_back_in_one_week(world: World) -> None:
    (world.store.root / "config.json").write_text(settings(new_names_per_week=1).model_dump_json())
    for number, slug in enumerate(("site-one", "site-two", "site-three")):
        world.add(slug, 20000 + number)
    world.back_up()
    for slug in ("site-one", "site-two", "site-three"):
        shutil.rmtree(world.srv / "sites" / slug)
        world.store.forget(slug)

    for slug in ("site-one", "site-two", "site-three"):
        world.restore(slug, slug)
    # They are known now: removed and ordered again they are no new names either.
    world.store.add_name("site-two.staging.example.org", datetime.date.today(), 0)
    # A copy has a new name, which needs a new certificate.
    world.restore("site-one", "copy-one")
    with pytest.raises(cli.OrderError, match="this week"):
        world.restore("site-one", "copy-two")


def test_an_existing_site_is_only_replaced_on_demand_and_kept(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shared, "PARENTS", tmp_path / "parents")  # no site of this machine
    home = world.add("site-one", 20000)
    world.add("site-two", 20001)
    world.back_up()
    (home / "media/neu.txt").write_text("after the backup")
    now = content(home)

    for slug, replace in (("site-two", False), ("site-one", False), ("site-two", True), ("site-new", True)):
        with pytest.raises(backup.RestoreError):
            world.restore("site-one", slug, replace=replace)
        assert list((world.srv / "incoming").iterdir()) == []
    assert content(home) == now
    assert world.stopped == []

    world.restore("site-one", "site-one", replace=True)
    assert "media/neu.txt" not in content(home)
    (kept,) = (world.srv / "replaced").iterdir()
    assert content(kept) == now
    # Stopped, and not enabled for the next boot either.
    unit = "cast-tenant-site-one.service"
    assert world.stopped == ["cast-import-site-one.service", unit, unit]


@pytest.fixture
def damaged(world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, dict[str, Any], list[Any]]:
    """A site that has changed since its backup: its directory, its content, and what every set-up finds there."""

    monkeypatch.setattr(shared, "PARENTS", tmp_path / "parents")
    home = world.add("site-one", 20000)
    world.back_up()
    (home / "media/neu.txt").write_text("after the backup")
    found: list[Any] = []

    def converge(change: Any, report: Any, failures: Any, **arguments: Any) -> None:
        if change is not site.close_restored:
            found.append(content(home) if (home / "db.sqlite3").exists() else "nothing")

    monkeypatch.setattr(cli, "converge", converge)
    return home, content(home), found


@pytest.mark.parametrize("error", [OSError(5, "the disk"), SystemExit(143)], ids=["disk", "terminal"])
@pytest.mark.parametrize("step", [1, 2])
def test_a_replacement_that_breaks_off_leaves_the_site_as_it_was(
    world: World, damaged: Any, monkeypatch: pytest.MonkeyPatch, step: int, error: BaseException
) -> None:
    home, now, found = damaged
    rename, moves = os.rename, []

    def breaks(source: Any, target: Any, **options: Any) -> None:
        if home in (Path(source), Path(target), *Path(target).parents):
            moves.append(target)
            if len(moves) == step:
                raise error
        rename(source, target, **options)

    monkeypatch.setattr(os, "rename", breaks)
    with pytest.raises(type(error)):
        world.restore("site-one", "site-one", replace=True)
    assert len(moves) >= step
    assert content(home) == now
    assert found == [now]  # it runs again
    assert cli.update_sites(world.store) == 0
    assert set(map(str, found)) == {str(now)}
    assert list(world.srv.glob(".restoring*")) == []

    monkeypatch.setattr(os, "rename", rename)
    world.restore("site-one", "site-one", replace=True)
    assert "media/neu.txt" not in content(home)


def test_a_replacement_goes_on_when_nobody_listens_any_more(
    world: World, damaged: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The connection is gone, and with it the terminal that the messages go to."""

    home, _, found = damaged
    reader, writer = os.pipe()
    os.close(reader)
    with os.fdopen(writer, "w") as nobody, monkeypatch.context() as patch:
        patch.setattr(sys, "stderr", nobody)
        world.restore("site-one", "site-one", replace=True)
        os.dup2(os.open(os.devnull, os.O_WRONLY), writer)  # so that it can be closed
    assert found == [content(home)]
    record = world.store.load("site-one")
    assert record is not None
    assert (record.replacing, record.applied) == ("", settings().digest)


@pytest.mark.parametrize("killed", ["before", "between", "after"])
def test_an_update_after_a_killed_replacement_finds_a_whole_site(
    world: World, damaged: Any, monkeypatch: pytest.MonkeyPatch, killed: str
) -> None:
    """Nothing cleans up after a power cut."""

    home, now, found = damaged
    copy_of = {key: value for key, value in now.items() if key != "media/neu.txt"}
    exchange = backup.exchange

    class Killed(BaseException):
        pass

    def power_cut(ready: Path, *arguments: Any) -> None:
        if killed == "after":
            exchange(ready, *arguments)
        if killed == "between":
            ready.rename(ready.with_name("gone"))
            with contextlib.suppress(OSError):
                exchange(ready, *arguments)
        monkeypatch.setattr(cli, "set_up", lambda *_: None)
        raise Killed

    set_up = cli.set_up
    monkeypatch.setattr(backup, "exchange", power_cut)
    with pytest.raises(Killed):
        world.restore("site-one", "site-one", replace=True)
    monkeypatch.setattr(cli, "set_up", set_up)
    assert home.exists() == (killed != "between")

    assert [tenant.slug for tenant in cli.stale(world.store)] == ["site-one"]
    assert cli.update_sites(world.store) == 0
    assert found == [copy_of if killed == "after" else now]
    record = world.store.load("site-one")
    assert record is not None
    assert (record.replacing, record.applied) == ("", settings().digest)


def test_a_site_without_its_files_is_not_set_up_as_an_empty_one(world: World, damaged: Any) -> None:
    home, _, found = damaged
    record = world.store.load("site-one")
    assert record is not None
    world.store.save(record.model_copy(update={"applied": "interrupted", "replacing": "site-one-20261229T120000"}))
    shutil.rmtree(home)
    assert cli.update_sites(world.store) == 1
    assert found == []
    # Only the backup helps.
    world.restore("site-one", "site-one", replace=True)
    assert content(home)["rows"] == [("site-one",)]


def test_an_unfinished_import_is_not_replaced(world: World) -> None:
    """The name of a site that is in the backup, but was removed since."""

    world.add("site-one", 20000)
    world.back_up()
    now = tenant(slug="site-one", port=20000, importing=True, email="site-one@example.org")
    world.store.save(now)
    with pytest.raises(backup.RestoreError, match="did not come to its end"):
        world.restore("site-one", "site-one", replace=True)
    assert (world.stopped, world.store.load("site-one")) == ([], now)


def test_a_name_that_changed_hands_does_not_get_the_old_data(world: World) -> None:
    world.add("site-one", 20000)
    world.back_up()
    now = tenant(slug="site-one", port=20000, applied=settings().digest, email="somebody-else@example.org")
    world.store.save(now)
    with pytest.raises(backup.RestoreError, match="another customer"):
        world.restore("site-one", "site-one", replace=True)
    assert world.stopped == []
    assert world.store.load("site-one") == now


def test_files_that_are_not_in_the_list_are_refused(world: World) -> None:
    world.add("site-one", 20000)
    world.back_up()
    (world.srv / "incoming/upload/data/media").mkdir(parents=True)
    (world.srv / "incoming/upload/data/media/of-another-site").touch()
    with pytest.raises(backup.RestoreError, match="differ from its list"):
        world.restore("site-one", "site-copy")
    assert world.store.load("site-copy") is None


def test_an_unfinished_backup_is_not_offered(world: World) -> None:
    world.add("site-one", 20000)
    world.back_up()
    world.back_up("2026-12-25T05-30-00")
    (world.bucket / "backups/cast-tenants/2026-12-25T05-30-00/manifest.json").unlink()
    assert world.runner.runs_with("backups", "site-one") == [RUN]


def test_a_site_removed_meanwhile_does_not_stop_the_others(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.add("site-one", 20000)
    world.add("site-two", 20001)

    def chown(path: Any, user: str, group: str) -> None:
        if user == "cast-20000":
            world.store.forget("site-one")
            raise LookupError("no such user")

    monkeypatch.setattr(shutil, "chown", chown)
    world.back_up()
    assert list(backup.read_state(world.store.root)) == ["site-two"]


def test_a_name_that_changes_hands_during_the_copy_is_left_out(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.add("site-one", 20000)
    world.add("site-two", 20001)
    copy = backup.snapshot_site

    def slow(site: Any, *arguments: Any, **options: Any) -> Any:
        found = copy(site, *arguments, **options)
        if site.slug == "site-one":
            world.store.save(site.model_copy(update={"email": "somebody-else@example.org"}))
        return found

    monkeypatch.setattr(backup, "snapshot_site", slow)
    world.back_up()
    assert [path.name for path in (world.srv / "export").glob("[!.]*")] == ["site-two"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_a_folder_that_cannot_be_read_fails_the_copy(world: World) -> None:
    home = world.add("site-one", 20000)
    world.add("site-two", 20001)
    (home / "media/cast_audio").chmod(0)
    try:
        world.back_up()
    finally:
        (home / "media/cast_audio").chmod(0o700)
    assert [path.name for path in (world.srv / "export").glob("[!.]*")] == ["site-two"]


def test_files_are_stored_once_and_old_backups_stay_whole(world: World) -> None:
    home = world.add("site-one", 20000)
    before = content(home)
    world.back_up()
    assert len(world.transferred) == 3

    (home / "media/leer.txt").unlink()
    (home / "media/cast_audio/folge eins ü.mp3").write_bytes(b"another file with the same name")
    world.back_up("2026-12-25T05-30-00")
    assert len(world.transferred) == 1
    manifest = json.loads((world.bucket / "backups/cast-tenants/2026-12-25T05-30-00/manifest.json").read_text())
    assert manifest["count"] == world.result["file_count"] == 4  # everything below objects_prefix
    assert manifest["objects_prefix"] == "cast-tenants/current"

    world.restore("site-one", "site-old", run=RUN)
    assert content(world.srv / "sites/site-old") == before
    world.restore("site-one", "site-newest")
    assert content(world.srv / "sites/site-newest") == content(home)


def test_a_broken_site_does_not_stop_the_others_and_is_known(world: World) -> None:
    broken, _ = world.add("site-one", 20000), world.add("site-two", 20001)
    world.back_up()
    first = backup.read_state(world.store.root)
    (broken / "db.sqlite3").write_bytes(b"no database")
    for suffix in ("-wal", "-shm"):
        (broken / f"db.sqlite3{suffix}").unlink(missing_ok=True)

    world.back_up("2026-12-25T05-30-00")

    manifest = json.loads((world.bucket / "backups/cast-tenants/2026-12-25T05-30-00/manifest.json").read_text())
    assert list(manifest["sites"]) == ["site-two"]
    assert backup.read_state(world.store.root)["site-one"] == first["site-one"]
    assert world.runner.runs_with("backups", "site-one") == [RUN]


@pytest.mark.parametrize(
    "name",
    ["import.tmp", "import-site/files/1", "export-site/files/1", "tmp/site.zip.part", "media/cast_audio/neu.mp3"],
)
def test_a_file_that_still_grows_does_not_stop_the_backup(name: str, world: World) -> None:
    """An import, a package and an upload go on while the runner fetches the files."""

    home = world.add("site-one", 20000)
    world.add("site-two", 20001)
    (home / name).parent.mkdir(parents=True, exist_ok=True)
    run_cmd: Callable[[list[str]], str] = world.run_cmd
    with open(home / name, "wb") as file:
        if name.startswith("media/"):
            fcntl.flock(file, fcntl.LOCK_EX)  # Django's storage does so while it writes
        file.write(b"half")
        file.flush()

        def goes_on(args: list[str]) -> str:
            output = run_cmd(args)
            if args[0] == "ssh":
                file.write(b"more")
                file.flush()
            return output

        world.runner.run_cmd = goes_on
        world.back_up()

    manifest = json.loads((world.bucket / f"backups/cast-tenants/{RUN}/manifest.json").read_text())
    assert list(manifest["sites"]) == ["site-one", "site-two"]
    assert name not in exported(world, "site-one")

    # Complete now. Only what belongs to the site is in the next backup.
    world.runner.run_cmd = run_cmd
    world.back_up("2026-12-25T05-30-00")
    assert (name in exported(world, "site-one")) == name.startswith("media/")


# As Wagtail does: the file goes after the transaction.
DELETE = (
    "live = sqlite3.connect(source); live.execute('DELETE FROM audio WHERE mp3 = ?', (name,)); live.commit(); "
    "live.close(); (home / 'media' / name).unlink()"
)


def named(database: Path) -> set[str]:
    with closing(sqlite3.connect(database)) as copy:
        return {f"media/{name}" for (name,) in copy.execute("SELECT mp3 FROM audio WHERE mp3 <> ''")}


def test_a_file_deleted_during_the_copy_is_in_neither_part_of_it(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    home = world.add("site-one", 20000)
    world.meanwhile = f"if take == 1: name = 'cast_audio/folge eins ü.mp3'; {DELETE}"
    world.back_up()

    assert named(world.srv / "export/site-one/site/db.sqlite3") == set()
    assert exported(world, "site-one") == ["media/leer.txt", "private-media/transkript.vtt"]
    objects = {path.name for path in (world.srv / "export/site-one/objects").iterdir()}
    listed = json.loads((world.srv / "export/site-one/site/files.json").read_text())
    assert objects == {file["sha256"] for file in listed}
    assert backup.read_missing(world.store.root) == {"site-one": {}}
    assert "lost" not in capsys.readouterr().err
    world.restore("site-one", "site-copy")
    assert content(world.srv / "sites/site-copy") == content(home)


@pytest.mark.parametrize("exchanges", [1, 9])
def test_a_copy_is_never_of_two_states(world: World, tmp_path: Path, exchanges: int) -> None:
    """A restore exchanges the files of the site between its database and the list of its files."""

    home = world.add("site-one", 20000)
    world.add("site-two", 20001)
    for number in range(exchanges):
        shutil.copytree(home, tmp_path / f"copy-{number}")
        with closing(sqlite3.connect(tmp_path / f"copy-{number}/db.sqlite3")) as database:
            database.execute("UPDATE t SET v = ?", (f"state {number}",))
            database.commit()
        (tmp_path / f"copy-{number}/media/leer.txt").write_text(f"state {number}")
    world.meanwhile = f"""if home.name == 'site-one':
        copies = sorted(pathlib.Path({str(tmp_path)!r}).glob('copy-*'))
        if copies:
            home.rename(copies[0].with_name(f'former-{{copies[0].name}}'))
            copies[0].rename(home)
    """
    world.back_up()

    assert world.runner.runs_with("backups", "site-two") == [RUN]
    if exchanges == 9:  # no copy rather than a mixed one; the next backup tries again
        assert world.runner.runs_with("backups", "site-one") == []
        return
    world.restore("site-one", "site-copy")
    copy = content(world.srv / "sites/site-copy")
    assert (copy["rows"], copy["media/leer.txt"]) == ([("state 0",)], b"state 0")


def test_a_site_whose_files_go_on_disappearing_waits_for_the_next_backup(world: World) -> None:
    home = world.add("site-one", 20000)
    world.add("site-two", 20001)
    world.back_up()
    first = backup.read_state(world.store.root)
    with closing(sqlite3.connect(home / "db.sqlite3")) as database:
        for number in range(1, 10):
            (home / f"media/{number}.mp3").write_bytes(b"ID3")
            database.execute("INSERT INTO audio VALUES ('', ?)", (f"{number}.mp3",))
        database.commit()
    world.meanwhile = f"if home.name == 'site-one': name = f'{{take}}.mp3'; {DELETE}"

    world.back_up("2026-12-25T05-30-00")

    # No half copy, and the last whole one stays. The status reports it when this goes on for three hours.
    assert world.runner.runs_with("backups", "site-one") == [RUN]
    assert world.runner.runs_with("backups", "site-two") == ["2026-12-25T05-30-00", RUN]
    assert backup.read_state(world.store.root)["site-one"] == first["site-one"]


def test_a_lost_file_stops_no_backup_and_is_reported_once(
    world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home, lost = world.add("site-one", 20000), "media/cast_audio/folge eins ü.mp3"
    world.back_up()
    assert backup.read_missing(world.store.root) == {"site-one": {}}
    (home / lost).unlink()  # not by the site: its database still names it
    world.meanwhile = f"open({str(tmp_path / 'takes')!r}, 'a').write('x')"

    for run, takes in (("2026-12-25T05-30-00", "xx"), ("2026-12-25T06-30-00", "xxx")):
        world.back_up(run)
        # A second look the first time only.
        assert (tmp_path / "takes").read_text() == takes
        assert world.result["success"]
        assert lost not in exported(world, "site-one")
        since = backup.read_missing(world.store.root)["site-one"]
        assert list(since) == [lost]
        assert time.time() - since[lost] < 60
    assert capsys.readouterr().err.count("site-one has lost 1 files, first 'media/cast_audio/folge eins ü.mp3'") == 1

    # For a day in the monitoring. The copy before has the file.
    sites, missing = world.store.all(), backup.read_missing(world.store.root)
    assert status.incomplete_copies(sites, missing, time.time()) == ["site-one"]
    assert status.incomplete_copies(sites, missing, time.time() + 86400) == []
    world.restore("site-one", "site-copy", run=RUN)
    shutil.copy(world.srv / "sites/site-copy" / lost, home / lost)
    world.back_up("2026-12-25T07-30-00")
    assert backup.read_missing(world.store.root)["site-one"] == {}


@pytest.mark.parametrize(
    "trick",
    [
        # What the site's account may do to its database, or to the process that copies it.
        "live = sqlite3.connect(source); live.executescript('DROP TABLE audio; CREATE VIEW audio AS WITH RECURSIVE "
        "e(mp3) AS (SELECT 1 UNION ALL SELECT mp3 + 1 FROM e) SELECT mp3 FROM e'); live.close(); "
        "copy_only(source, target)",
        "print('null'); sys.exit()",
        """print('{"files": [], "missing": 5}'); sys.exit()""",
    ],
    ids=["endless", "nothing", "wrong"],
)
def test_no_site_can_stop_the_backup_of_the_others(world: World, trick: str) -> None:
    world.add("site-one", 20000)
    world.add("site-two", 20001)
    world.meanwhile = f"if home.name == 'site-one': {trick}"
    world.back_up()
    assert world.runner.runs_with("backups", "site-two") == [RUN]
    assert set(backup.read_state(world.store.root)) == {"site-one", "site-two"}


def test_what_the_first_copy_lacks_is_no_news(world: World) -> None:
    """A site from before this check, or from a package that came without some files."""

    (world.add("site-one", 20000) / "private-media/transkript.vtt").unlink()
    world.back_up()
    assert world.runner.runs_with("backups", "site-one") == [RUN]
    missing = backup.read_missing(world.store.root)
    assert missing == {"site-one": {"private-media/transkript.vtt": 0}}
    assert status.incomplete_copies(world.store.all(), missing, time.time()) == []


def test_the_release_says_where_its_files_are(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With a stand-in for Django, which is not here."""

    (tmp_path / "django/db").mkdir(parents=True)
    for name, text in {
        "__init__": "def setup(): pass",
        "conf": "class settings: DATA_DIR = '/nonexistent'",
        "db/__init__": "",
        "db/models": "class FileField: pass",
        "apps": """
from types import SimpleNamespace as Some
from django.db.models import FileField

def path(name): return "/nonexistent/private-media/" + name
def bucket(name): raise NotImplementedError

def file(column, path):
    field = FileField()
    field.column, field.storage = column, Some(path=path)
    return field

fields = [file("mp3", path), Some(column="title"), file("far", bucket)]
class apps:
    def get_models(include_auto_created): return [Some(_meta=Some(db_table="audio", local_concrete_fields=fields))]
""",
    }.items():
        (tmp_path / f"django/{name}.py").write_text(text)
    monkeypatch.setattr(site, "release_dir", lambda settings: tmp_path)
    ran: list[list[str]] = []
    real = subprocess.run

    def run(command: list[str], **options: Any) -> Any:
        ran.append(command)
        return real([sys.executable, *command[command.index("-I") :]], **options)

    monkeypatch.setattr(subprocess, "run", run)
    assert backup.file_columns(settings()) == [["audio", "mp3", "private-media"]]
    assert ran[0][:6] == ["runuser", "-u", "nobody", "--", "env", "-i"]
    assert f"{tmp_path}/.venv/bin/python" in ran[0]


def test_removed_sites_leave_the_export(world: World) -> None:
    world.add("site-one", 20000)
    world.add("site-two", 20001)
    world.back_up()
    world.store.forget("site-one")
    world.back_up("2026-12-25T05-30-00")
    assert [path.name for path in (world.srv / "export").glob("[!.]*")] == ["site-two"]
    assert list(backup.read_state(world.store.root)) == ["site-two"]


def test_links_out_of_a_site_are_not_followed(world: World, tmp_path: Path) -> None:
    home = world.add("site-one", 20000)
    (tmp_path / "secret").mkdir()
    (tmp_path / "secret/key").write_text("of somebody else")
    (home / "media/link").symlink_to(tmp_path / "secret/key")
    (home / "media/folder").symlink_to(tmp_path / "secret")
    world.back_up()
    files = json.loads((world.srv / "export/site-one/site/files.json").read_text())
    assert not [file for file in files if "link" in file["path"] or "folder" in file["path"]]


def test_a_stale_export_is_no_backup(world: World) -> None:
    world.add("site-one", 20000)
    world.back_up()
    path = world.srv / "export/site-one/site/site.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "taken_at": int(time.time()) - 86400}))
    ssh: Callable[[list[str]], str] = world.run_cmd
    world.runner.run_cmd = lambda args: "" if args[0] == "ssh" else ssh(args)
    with pytest.raises(RuntimeError, match="only an old copy"):
        world.back_up("2026-12-25T05-30-00")
    assert not (world.bucket / "backups/cast-tenants/2026-12-25T05-30-00").exists()


def test_a_damaged_object_is_not_restored(world: World) -> None:
    world.add("site-one", 20000)
    world.back_up()
    stored = next(
        p for p in (world.bucket / "backups/cast-tenants/current/objects/site-one").iterdir() if p.stat().st_size
    )
    stored.write_bytes(b"x" * stored.stat().st_size)
    with pytest.raises(RuntimeError, match="damaged"):
        world.restore("site-one", "site-copy")
    assert world.store.load("site-copy") is None


def stored(world: World, data: bytes, slug: str = "site-one") -> Path:
    return world.bucket / "backups/cast-tenants/current/objects" / slug / hashlib.sha256(data).hexdigest()


def later(hours: int, run: str = RUN) -> str:
    form = "%Y-%m-%dT%H-%M-%S"
    return (datetime.datetime.strptime(run, form) + datetime.timedelta(hours=hours)).strftime(form)


def its_turn(world: World, path: Path) -> int:
    """How many hours after RUN an hourly backup reads this stored file."""

    hours = range(1, 169)
    return next(h for h in hours if world.runner.due_for_check([path.name], world.runner.hour_of(later(h)), 168))


@pytest.mark.parametrize("damage", ["content", "unreadable"])
def test_a_damaged_stored_file_is_replaced_within_a_week(world: World, damage: str) -> None:
    before = content(world.add("site-one", 20000))
    world.back_up()
    path = stored(world, AUDIO)
    path.write_bytes(b"x" * len(AUDIO))
    copy: Callable[[list[str]], str] = world.run_cmd

    def unreadable(args: list[str]) -> str:
        """mc breaks off at an object the store cannot read, as after a bad sector."""
        if args[1] == "cp" and any(word.endswith(path.name) for word in args) and path.read_bytes() != AUDIO:
            raise RuntimeError("mc failed (1)")
        return copy(args)

    if damage == "unreadable":
        world.runner.run_cmd = unreadable
    finished = []
    for day in range(1, 8):
        assert world.back_up(later(24 * day)) == 0
        assert world.transferred in ([], [path.name])
        finished.append(world.finish[1])
    warning = "Backup of 1 sites, 0 new files; WARNING: 1 damaged stored files replaced"
    assert [message for message in finished if "WARNING" in message] == [warning]
    # The first backup, too.
    world.restore("site-one", "site-copy", run=RUN)
    assert content(world.srv / "sites/site-copy") == before


def test_a_damaged_file_that_the_host_no_longer_has_is_reported_until_somebody_hears_it(world: World) -> None:
    home = world.add("site-one", 20000)
    (home / "media/alt.mp3").write_bytes(b"ID3 old")
    world.add("site-two", 20001)
    world.back_up()
    (home / "media/alt.mp3").unlink()
    path = stored(world, b"ID3 old")
    path.write_bytes(b"x" * 7)
    turn = its_turn(world, path)
    if turn > 1:
        assert world.back_up(later(turn - 1)) == 0

    # The monitoring takes a single failed run of an hourly backup for bad luck.
    for hour in range(turn, turn + 6):
        assert world.back_up(later(hour)) == 1
        assert world.result["success"]  # this backup is stored
        assert world.runner.runs_with("backups", "site-one")[0] == later(hour)
        status, message = world.finish
        assert status == "failure"
        assert message.endswith(f"1 damaged stored files are not in the copy from the host. site-one: 1 backups, {RUN}")
    assert world.back_up(later(turn + 6)) == 0
    assert world.back_up(later(turn + 7)) == 0
    world.restore("site-one", "site-copy")

    # A week later once more, unless no backup names it any more.
    (world.bucket / f"backups/cast-tenants/{RUN}/site-one.tar.gz").write_bytes(b"damaged, too")
    assert world.back_up(later(turn + 168)) == 1
    assert world.finish[1].endswith(f"site-one: 1 backups, {RUN}")
    shutil.rmtree(world.bucket / "backups/cast-tenants" / RUN)
    assert world.back_up(later(turn + 169)) == 0


def test_a_damaged_file_of_a_site_without_a_copy_waits_for_the_next_one(world: World) -> None:
    home = world.add("site-one", 20000)
    world.add("site-two", 20001)
    world.back_up()
    path = stored(world, AUDIO)
    path.write_bytes(b"x" * len(AUDIO))
    turn = its_turn(world, path)
    (home / "db.sqlite3").rename(home / "away")
    assert world.back_up(later(turn)) == 1
    assert world.finish[1].endswith(f"site-one: 1 backups, {RUN} (this run has no copy of the site)")
    (home / "away").rename(home / "db.sqlite3")
    assert world.back_up(later(turn + 1)) == 0
    assert path.read_bytes() == AUDIO


def test_every_stored_file_has_its_turn_whatever_the_schedule(world: World) -> None:
    names = [hashlib.sha256(str(number).encode()).hexdigest() for number in range(700)]
    world.add("site-one", 20000)
    for step in (1, 24):
        parts = []
        for number in range(168 // step):
            last, now = later(step * number), later(step * (number + 1))
            hours = world.runner.hours_since(last, now)
            parts.append([name for hour in hours for name in world.runner.due_for_check(names, hour, 168)])
        assert sorted(name for part in parts for name in part) == sorted(names)
        assert max(map(len, parts)) < 2 * 700 * step / 168 + 10
    # After a pause a run stays short: what it leaves out has its turn a week later.
    assert len(world.runner.hours_since(RUN, later(1000))) == 24
    assert len(world.runner.hours_since(None, RUN)) == 24


@pytest.mark.parametrize("path", ["../x", "/etc/x", "media//x", "media/../../x", "db.sqlite3", "db.sqlite3-wal", ""])
def test_a_copy_cannot_name_files_outside_the_site(path: str, world: World, tmp_path: Path) -> None:
    entry = {"path": path, "size": 0, "mtime_ns": 0, "sha256": "0" * 64}
    with pytest.raises(ValueError, match="not a file of the site"):
        backup.SiteFile.model_validate(entry)
    (tmp_path / "files.json").write_text(json.dumps([entry]))
    with pytest.raises(ValueError, match="list of files"):
        world.runner.read_site_files(tmp_path)


def test_echoport_cannot_restore_all_sites(world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "job.json"
    config.write_text(json.dumps({"context": {"env": {"ECHOPORT_ACTION": "restore"}}}))
    monkeypatch.setattr(sys, "argv", ["backup.py", "--config", str(config)])
    assert world.runner.main() == 1
    assert not world.result["success"]
    assert "just cast-tenant-restore" in world.result["error"]
