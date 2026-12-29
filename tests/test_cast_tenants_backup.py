"""cast_tenants: a site into the backup and back, with the real scripts, files and rsync.

The host's directories and the bucket are directories below ``tmp_path``; only
accounts, systemd, ssh and mc are stand-ins.
"""

from __future__ import annotations

import datetime
import fcntl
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

from ops_deploy.services.cast_tenants import backup, cli, shared, site
from tests.test_cast_tenants import _no_lock, settings, tenant
from tests.test_echoport_runner_fresh_install import load_runner

RUN = "2026-12-24T05-30-00"
AUDIO = b"ID3" + bytes(range(256)) * 40


class World:
    """The hosting host, the runner's host and the bucket."""

    def __init__(self, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.srv, self.bucket = base / "srv", base / "bucket"
        self.transferred: list[str] = []
        for path in (self.srv / "sites", self.srv / "export", self.srv / "incoming", self.bucket, base / "etc/tenants"):
            path.mkdir(parents=True)
        (base / "etc/config.json").write_text(settings().model_dump_json())
        self.store = cli.Store(base / "etc")
        monkeypatch.setattr(site, "home", lambda t: self.srv / "sites" / t.slug)
        monkeypatch.setattr(backup, "INCOMING", self.srv / "incoming")
        monkeypatch.setattr(backup.take_in, "__kwdefaults__", {"incoming": self.srv / "incoming"})
        monkeypatch.setattr(backup.set_aside, "__kwdefaults__", {"replaced": self.srv / "replaced"})
        monkeypatch.setattr(os, "chown", lambda *_: None)
        monkeypatch.setattr(shutil, "chown", lambda *_: None)
        self.stopped: list[str] = []
        real = subprocess.run

        def run(command: list[str], **options: Any) -> Any:
            if command[0] == "runuser":  # the site's account; the script itself is the real one
                return real([sys.executable, *command[command.index("-I") :]], **options)
            if command[0] == "systemctl":
                self.stopped.append(command[-1])
                return subprocess.CompletedProcess(command, 0)
            return real(command, **options)

        monkeypatch.setattr(subprocess, "run", run)
        # pyinfra's part of a restore: accounts, units and routes.
        monkeypatch.setattr(cli, "locked", _no_lock)
        monkeypatch.setattr(cli, "port_free", lambda port: True)
        monkeypatch.setattr(cli, "converge", self.converge)
        monkeypatch.setattr("time.sleep", lambda seconds: None)

        self.runner = load_runner("cast-tenants-backup")
        self.runner.run_cmd = self.run_cmd
        self.runner._emit = lambda obj: None
        self.result: dict[str, Any] = {}
        self.runner.emit_result = lambda success, **values: self.result.update(success=success, **values)
        self.works = 0

        def work_dir(prefix: str) -> Path:
            self.works += 1
            path = base / f"work-{self.works}"
            path.mkdir()
            return path

        self.runner.create_run_dir = work_dir

    def converge(self, change: Any, report: Any, failures: Any, **arguments: Any) -> None:
        if change is site.set_up_account:
            site.home(arguments["tenant"]).mkdir()  # type: ignore[attr-defined]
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
            database.executescript(f"PRAGMA journal_mode=WAL; CREATE TABLE t (v); INSERT INTO t VALUES ('{slug}');")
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

    def back_up(self, run: str = RUN) -> None:
        self.transferred.clear()
        self.runner.backup("backups", f"cast-tenants/{run}", run)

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


def test_a_lost_site_comes_back_as_it_was(world: World) -> None:
    home = world.add("site-one", 20000, test=False)
    before = content(home)
    world.back_up()
    shutil.rmtree(home)
    world.store.forget(tenant(slug="site-one"))
    (world.store.tenants / "site-one.env").unlink()

    world.restore("site-one", "site-one")

    assert content(home) == before
    record = world.store.load("site-one")
    assert record is not None
    assert not record.test
    assert "key-of-site-one" in (world.store.tenants / "site-one.env").read_text()


def test_a_lost_host_gets_all_its_sites_back_in_one_week(world: World) -> None:
    (world.store.root / "config.json").write_text(settings(new_names_per_week=1).model_dump_json())
    for number, slug in enumerate(("site-one", "site-two", "site-three")):
        world.add(slug, 20000 + number)
    world.back_up()
    for slug in ("site-one", "site-two", "site-three"):
        shutil.rmtree(world.srv / "sites" / slug)
        world.store.forget(tenant(slug=slug))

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
    assert world.stopped == ["cast-import-site-one.service", "cast-tenant-site-one.service"]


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
            world.store.forget(tenant(slug="site-one"))
            raise LookupError("no such user")

    monkeypatch.setattr(shutil, "chown", chown)
    world.back_up()
    assert list(backup.read_state(world.store.root)) == ["site-two"]


def test_a_name_that_changes_hands_during_the_copy_is_left_out(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.add("site-one", 20000)
    world.add("site-two", 20001)
    copy = backup.snapshot_site

    def slow(site: Any, *arguments: Any, **options: Any) -> None:
        copy(site, *arguments, **options)
        if site.slug == "site-one":
            world.store.save(site.model_copy(update={"email": "somebody-else@example.org"}))

    monkeypatch.setattr(backup, "snapshot_site", slow)
    world.back_up()
    assert [path.name for path in (world.srv / "export").iterdir()] == ["site-two"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_a_folder_that_cannot_be_read_fails_the_copy(world: World) -> None:
    home = world.add("site-one", 20000)
    world.add("site-two", 20001)
    (home / "media/cast_audio").chmod(0)
    try:
        world.back_up()
    finally:
        (home / "media/cast_audio").chmod(0o700)
    assert [path.name for path in (world.srv / "export").iterdir()] == ["site-two"]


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


def test_removed_sites_leave_the_export(world: World) -> None:
    world.add("site-one", 20000)
    world.add("site-two", 20001)
    world.back_up()
    world.store.forget(tenant(slug="site-one"))
    world.back_up("2026-12-25T05-30-00")
    assert [path.name for path in (world.srv / "export").iterdir()] == ["site-two"]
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
