"""cast_tenants: what is over leaves the backups, and nothing else: media of erased sites, backups that failed.

The real scripts of the host, the runner and the cleanup; the bucket is a directory, and ``mc`` a small script on it.
"""

from __future__ import annotations

import contextlib
import datetime
import fcntl
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from ops_deploy.services import _echoport_runner
from ops_deploy.services._echoport_runner.cleanup import CleanupTimer, cleanup_settings
from ops_deploy.services.cast_tenants import backup, cli, site
from tests.test_cast_tenants import order
from tests.test_cast_tenants_backup import AUDIO, World, content, world

__all__ = ["world"]

SCRIPT = Path(_echoport_runner.__file__).parent / "files/cast_tenants_cleanup/cleanup.py"
ONE, TWO = "1b0e3a4c-6f0f-4c59-9f57-1d0f2f7f3f55", "2b0e3a4c-6f0f-4c59-9f57-1d0f2f7f3f55"
SITE, EMAIL = "site-one", "site-one@example.org"
START = datetime.datetime(2026, 12, 24, 5, 17, tzinfo=datetime.UTC)
FORM = "%Y-%m-%dT%H-%M-%S"
MC = """#!{python}
import json, pathlib, shutil, sys
command, words = sys.argv[1], [word for word in sys.argv[2:] if not word.startswith("--")]
path = pathlib.Path({bucket!r}, words[0].removeprefix("store/"))
if command == "cat":
    print(path.read_text())
elif command == "ls":
    for file in path.rglob("*"):
        if file.is_file():
            size = file.stat().st_size
            print(json.dumps({{"status": "success", "key": str(file.relative_to(path)), "size": size}}))
elif command == "rm" and "--recursive" not in sys.argv:
    path.unlink()
elif command == "rm":
    assert words[0].endswith("/")
    if (path / "stays").exists():
        sys.exit(f"mc: <ERROR> Failed to remove `{{words[0]}}site`. Access Denied http://store.test/{{words[0]}}")
    shutil.rmtree(path)
"""


class Days:
    """A world whose clock is moved by hand, and the cleanup in it."""

    def __init__(self, world: World, base: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
        self.world, self.store, self.capsys, self.now = world, world.store, capsys, START
        self.top = world.bucket / "backups/cast-tenants"
        mc = base / "mc"
        mc.write_text(MC.format(python=sys.executable, bucket=str(world.bucket)))
        mc.chmod(0o755)
        cfg = CleanupTimer(
            unit="cast-tenants-cleanup",
            user="echoport",
            home="/home/echoport",
            alias="store",
            keep_days=30,
            at="03:40",
            watch=("accounts",),
        )
        text = cleanup_settings(cfg, folder=str(base), mc=str(mc), bucket="backups", target="cast-tenants")
        self.settings = json.loads(text)
        self.script: Any = ModuleType("cleanup")
        self.script.__file__ = str(SCRIPT)
        exec(compile(SCRIPT.read_text(), str(SCRIPT), "exec"), vars(self.script))
        converge = world.converge

        def erase(change: Any, report: Any, failures: Any, **arguments: Any) -> None:
            if change not in (site.erase, site.take_down):
                return converge(change, report, failures, **arguments)
            shutil.rmtree(site.home(arguments["tenant"]))
            (self.store.tenants / f"{arguments['tenant'].slug}.env").unlink()

        monkeypatch.setattr(cli, "converge", erase)

    def add(self, slug: str = SITE, port: int = 20000, site_id: str = ONE, **changes: Any) -> Path:
        home = self.world.add(slug, port, **changes)
        env = self.store.tenants / f"{slug}.env"
        env.write_text(env.read_text() + (f"PDCST_SITE_ID={site_id}\n" if site_id else ""))
        return home

    def back_up(self, days: float = 0) -> str:
        """The next backup, after so many days; and Echoport's retention."""

        self.now += datetime.timedelta(days=days, hours=1)
        run = self.now.strftime(FORM)
        assert self.world.back_up(run) == 0
        for path in list(self.top.iterdir()):
            with contextlib.suppress(ValueError):
                when = datetime.datetime.strptime(path.name, FORM).replace(tzinfo=datetime.UTC)
                if self.now - when > datetime.timedelta(days=30) and (path / "manifest.json").exists():
                    shutil.rmtree(path)
        return run

    def erase(self, slug: str = SITE, site_id: str = ONE) -> None:
        record = self.store.load(slug)
        assert record is not None
        self.store.save(record.model_copy(update={"suspended": True}))
        given = order(kind="erase", slug=slug, email=f"{slug}@example.org", site_id=site_id, test=False)
        cli.carry_out(given, self.store, lambda step: None)

    def remove(self, slug: str, email: str = EMAIL, site_id: str = "") -> None:
        cli.remove_site(order(kind="remove", slug=slug, email=email, site_id=site_id), self.store, lambda step: None)

    def clean(self, days: float = 0, *, dry_run: bool = False) -> tuple[int, str, str]:
        now = (self.now + datetime.timedelta(days=days)).timestamp()
        self.capsys.readouterr()
        code: int = self.script.Cleanup(self.settings, dry_run=dry_run, now=now)()
        said = self.capsys.readouterr()
        return code, said.out, said.err

    def places(self) -> list[str]:
        return sorted(path.name for path in (self.top / "current/objects").iterdir())


@pytest.fixture
def days(world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Days:
    return Days(world, tmp_path, monkeypatch, capsys)


NOTHING = (0, "Nothing is left that should be gone\n", "")
GONE = f"site-one.{ONE}"


def test_the_media_of_an_erased_site_go_with_its_last_backup(days: Days) -> None:
    home = days.add()
    (home / "media/deleted-long-ago.mp3").write_bytes(b"ID3 old")
    two = days.add("site-two", 20001, TWO)  # has the same recording
    before = content(two)
    days.back_up()
    (home / "media/deleted-long-ago.mp3").unlink()
    days.back_up(40)  # no backup names that file any more
    days.erase()
    days.back_up()
    assert days.places() == [GONE, f"site-two.{TWO}"]
    assert days.clean() == NOTHING

    days.back_up(29.9)
    assert days.clean() == NOTHING
    assert GONE in days.places()

    days.back_up(1)
    size = len(AUDIO) + len(b"ID3 old") + len("only site-one")
    said = f"Site {ONE}: 4 files with {size} bytes would be deleted\n"
    assert days.clean(dry_run=True) == (0, said + NOTHING[1], "")
    assert GONE in days.places()
    assert days.clean() == (0, said.replace("would be ", "") + NOTHING[1], "")
    assert days.places() == [f"site-two.{TWO}"]
    assert days.clean() == NOTHING

    days.world.restore("site-two", "site-copy")
    assert content(days.world.srv / "sites/site-copy") == before


@pytest.mark.parametrize("lost", ["host", "removed", "list"])
def test_a_site_that_is_gone_for_another_reason_keeps_its_media(days: Days, lost: str) -> None:
    days.add()
    days.add("site-two", 20001, TWO)
    days.back_up()
    if lost == "removed":
        days.remove(SITE, site_id=ONE)
    else:
        if lost == "list":  # erased, but the host died before a backup heard of it
            days.erase()
            (days.store.root / backup.ERASED).unlink()
        days.store.forget(SITE)
    days.back_up(40)
    days.back_up(40)
    assert days.clean() == NOTHING
    assert GONE in days.places()


def test_the_bucket_remembers_an_erased_site_when_the_host_is_lost(days: Days) -> None:
    days.add()
    days.add("site-two", 20001, TWO)
    days.back_up()
    days.erase()
    days.back_up()
    (days.store.root / backup.ERASED).unlink()
    days.back_up(31)
    assert days.clean()[0] == 0
    assert days.places() == [f"site-two.{TWO}"]


def test_the_next_site_with_the_name_keeps_its_own(days: Days) -> None:
    days.add()
    days.back_up()
    days.erase()
    before = content(days.add(site_id=TWO))  # the same files under the same name
    for _ in range(5):
        days.back_up(8)
    assert days.places() == [GONE, f"site-one.{TWO}"]
    code, said, problems = days.clean()
    assert (code, problems) == (0, "")
    assert f"Site {ONE}: 3 files" in said
    assert days.places() == [f"site-one.{TWO}"]
    days.store.forget(SITE)
    shutil.rmtree(days.world.srv / "sites" / SITE)
    days.world.restore(SITE, SITE)
    assert content(days.world.srv / "sites" / SITE) == before


def test_a_backup_that_may_need_the_files_keeps_them_and_somebody_hears_of_it(days: Days) -> None:
    days.add()
    days.add("site-two", 20001, TWO)
    first = days.back_up()
    kept = days.world.bucket / "kept"
    shutil.copytree(days.top / first, kept)
    days.erase()
    days.back_up()
    days.back_up(31)
    shutil.copytree(kept, days.top / first)  # the retention did not delete it
    code, said, problems = days.clean()
    assert (code, problems) == (0, "")
    assert f"3 files stay, 1 backups may need them, last {first}" in said

    days.back_up(7)
    shutil.copytree(kept, days.top / first)
    code, _, problems = days.clean()
    assert code == 1
    assert "It was erased long ago" in problems
    assert f"cast-tenants: 1 backups are too old, from {first}" in problems
    (days.top / first / "manifest.json").write_text("{")
    assert days.clean()[0] == 1
    assert GONE in days.places()


def test_a_site_that_a_restore_has_brought_back_keeps_its_media(days: Days) -> None:
    days.add()
    days.back_up()
    days.erase()
    days.world.restore(SITE, SITE)
    before = content(days.world.srv / "sites" / SITE)
    days.back_up()
    assert not (days.top / "erased").exists()  # it is there, whatever the list of the host says
    for _ in range(5):
        days.back_up(8)
        assert days.clean()[0] == 0
    days.world.restore(SITE, "site-copy")
    assert content(days.world.srv / "sites/site-copy") == before


def test_a_site_that_is_back_and_lost_later_keeps_its_media(days: Days) -> None:
    days.add()
    days.add("site-two", 20001, TWO)
    days.back_up()
    days.erase()
    days.back_up()
    note = days.top / "erased" / f"{GONE}.json"
    assert note.exists()
    days.world.restore(SITE, SITE)
    assert backup.read_erased(days.store.root) == {}
    days.back_up()
    said = f"Site {ONE}: note {{}}, the site is back\n{NOTHING[1]}"
    assert days.clean(dry_run=True) == (0, said.format("would be deleted"), "")
    assert note.exists()
    assert days.clean() == (0, said.format("deleted"), "")
    days.store.forget(SITE)
    shutil.rmtree(days.world.srv / "sites" / SITE)
    days.back_up(40)
    days.back_up(40)
    assert days.clean() == NOTHING
    assert GONE in days.places()

    days.add()  # and a second order to erase it counts from then on
    days.back_up()
    days.erase()
    days.back_up()
    days.back_up(29)
    assert days.clean() == NOTHING
    days.back_up(2)
    assert days.clean()[0] == 0
    assert days.places() == [f"site-two.{TWO}"]


def test_backups_that_failed_go_when_the_others_of_their_time_are_gone(days: Days) -> None:
    days.add()
    first = days.back_up()
    broken, damaged = "2026-12-24T05-17-00", "2026-12-24T07-17-00"
    for run in (broken, damaged):
        shutil.copytree(days.top / first, days.top / run)
    (days.top / broken / "manifest.json").unlink()
    path = days.top / damaged / "manifest.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "damaged": [[GONE, "0" * 64, 1]]}))
    kept = shutil.copytree(days.top / damaged, days.world.bucket / "kept")
    days.back_up(31)
    shutil.copytree(kept, days.top / damaged)  # Echoport does not touch it
    assert days.clean() == NOTHING
    days.back_up(1.5)
    shutil.copytree(kept, days.top / damaged)
    dry, real = days.clean(dry_run=True), days.clean()
    assert dry == (0, real[1].replace("deleted", "would be deleted"), "")
    assert real[1].splitlines()[:2] == [
        f"Failed backup {broken}: 1 files deleted",
        f"Failed backup {damaged}: 2 files deleted",
    ]
    assert not (days.top / broken).exists()
    assert not (days.top / damaged).exists()


@pytest.mark.parametrize("trouble", ["backups stand still", "no backup", "no bucket"])
def test_nothing_is_deleted_while_the_backups_do_not_work(days: Days, trouble: str) -> None:
    days.add()
    days.add("site-two", 20001, TWO)
    days.back_up()
    days.erase()
    days.back_up()
    days.back_up(31)
    if trouble == "no backup":
        for path in days.top.glob("2*/manifest.json"):
            path.unlink()
    elif trouble == "no bucket":
        days.settings["mc"] = "/usr/bin/false"
    code, said, problems = days.clean(3 if trouble == "backups stand still" else 0)
    assert (code, said) == (1, "")
    assert ("mc ls failed" if trouble == "no bucket" else "Nothing is deleted") in problems
    assert GONE in days.places()


def test_a_note_from_the_future_is_not_believed(days: Days) -> None:
    days.add()
    days.add("site-two", 20001, TWO)
    days.back_up()
    days.erase()
    days.back_up()
    (days.top / "erased" / f"{GONE}.json").write_text('{"since": "2036-12-24T05-17-00"}')
    days.back_up(31)
    code, _, problems = days.clean()
    assert (code, problems) == (1, f"Site {ONE}: it was erased in the future. Its files stay.\n")
    assert GONE in days.places()


def test_more_than_a_day_can_bring_waits_and_is_reported(days: Days) -> None:
    days.script.MAX_SITES = 2
    numbers = [ONE.replace("1b0e", f"{number}b0e") for number in range(4)]
    for number, site_id in enumerate(numbers):
        days.add(f"site-{number}", 20000 + number, site_id)
    days.back_up()
    for number in range(3):
        days.erase(f"site-{number}", numbers[number])
    days.back_up()
    days.back_up(31)
    code, _, problems = days.clean()
    assert (code, len(days.places())) == (1, 2)
    assert problems == f"Site {numbers[2]}: 3 files wait for the next run.\n"
    assert days.clean()[0] == 0
    assert days.places() == [f"site-3.{numbers[3]}"]


def test_one_that_cannot_be_deleted_stops_no_other(days: Days) -> None:
    days.add()
    days.add("site-two", 20001, TWO)
    days.add("site-more", 20002, "")
    days.back_up()
    days.erase()
    days.erase("site-two", TWO)
    days.back_up()
    days.back_up(31)
    (days.top / "current/objects" / GONE / "stays").touch()
    code, said, problems = days.clean()
    assert code == 1
    assert f"Site {TWO}: 3 files" in said
    assert f"Site {ONE}: its files are not all gone: RuntimeError: mc rm failed (1): mc:" in problems
    assert "Access Denied" in problems
    assert SITE not in problems
    assert days.places() == ["site-more", GONE]


def test_files_from_before_the_site_had_a_number_are_left_to_a_human(days: Days) -> None:
    days.add(site_id="")
    days.add("site-two", 20001, "")
    first = days.back_up()
    env = days.store.tenants / f"{SITE}.env"
    env.write_text(env.read_text() + f"PDCST_SITE_ID={ONE}\n")
    days.back_up()
    assert days.places() == ["site-one", GONE, "site-two"]
    days.world.restore(SITE, "site-early", run=first)
    days.remove("site-early")
    days.erase()
    days.back_up()
    days.back_up(31)
    code, said, problems = days.clean()
    assert code == 1
    assert f"Site {ONE}: 3 files with" in said
    assert problems.startswith(f"Site {ONE}: 3 files lie under its name alone")
    assert days.places() == ["site-one", "site-two"]


@pytest.mark.parametrize("trouble", ["old tool", "not valid"])
def test_a_backup_without_the_list_works_and_the_cleanup_says_so(days: Days, trouble: str) -> None:
    days.add()
    days.back_up()
    run_cmd = days.world.run_cmd

    def without(args: list[str]) -> str:
        found = run_cmd(args)
        if args[0] == "rsync" and args[-1].endswith("/export/"):
            path = Path(args[-1]) / ".erased.json"
            path.unlink() if trouble == "old tool" else path.write_text('{"../x": 1}')
        return found

    days.world.runner.run_cmd = without
    days.back_up()
    assert days.world.finish[0] == "success"
    code, _, problems = days.clean()
    assert (code, problems) == (1, "The newest backup got no list of erased sites from the host.\n")


def test_old_backups_of_the_accounts_are_reported_and_stay(days: Days) -> None:
    days.add()
    days.back_up()
    old = days.world.bucket / "backups/accounts/2026-11-01T05-50-02/database.tar.gz"
    old.parent.mkdir(parents=True)
    old.touch()
    old.with_name("manifest.json").touch()
    code, _, problems = days.clean()
    assert code == 1
    assert problems == "accounts: 1 backups are too old, from 2026-11-01T05-50-02. Nobody deletes them.\n"
    assert old.exists()


def test_no_name_of_a_site_is_in_the_lines(days: Days) -> None:
    days.add()
    days.add("site-two", 20001, TWO)
    days.back_up()
    days.erase()
    days.back_up()
    days.back_up(31)
    _, said, problems = days.clean()
    assert ONE in said
    assert SITE not in said + problems


def test_backup_and_cleanup_wait_for_each_other(days: Days, tmp_path: Path) -> None:
    days.add()
    (tmp_path / "cleanup.py").write_text(SCRIPT.read_text())
    (tmp_path / "cleanup.json").write_text(json.dumps(days.settings))
    held = []
    run_cmd = days.world.run_cmd

    def look(args: list[str]) -> str:
        with (tmp_path / "lock").open() as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                held.append(True)
            else:
                held.append(False)
        return run_cmd(args)

    days.world.runner.run_cmd = look
    days.back_up()
    assert held
    assert all(held)
    command = [sys.executable, str(tmp_path / "cleanup.py"), "--dry-run"]
    with (tmp_path / "lock").open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=dict(os.environ))
        with pytest.raises(subprocess.TimeoutExpired):
            process.wait(1)
    said, problems = process.communicate(timeout=20)
    # The clock of this test is not that of the script.
    assert b"Nothing is deleted" in problems or b"Nothing is left" in said


def test_a_backup_that_takes_too_long_is_not_waited_for(days: Days, tmp_path: Path) -> None:
    days.script.WAIT = 0
    with (tmp_path / "lock").open("w") as held, (tmp_path / "lock").open() as lock:
        assert days.script.wait_for(lock)
        fcntl.flock(lock, fcntl.LOCK_UN)
        fcntl.flock(held, fcntl.LOCK_EX)
        assert not days.script.wait_for(lock)
