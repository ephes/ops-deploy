"""Restores that replace a SQLite database (``_restore_switch.py.j2``) in every runner that has one.

The old database is one a writer left in the middle of a transaction: SQLite
needs its ``-journal`` to read the committed rows, and would apply a journal
left in place to the restored file. Three outcomes are checked with real
files: the restored rows are what the service starts on and the old files stay
usable next to them; a copy that breaks off puts the old files back; and when
that fails too, the service stays stopped and the error names the old files.

The host's commands are replaced: ``systemctl start`` records the rows a
service would read at that moment.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import types
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ops_deploy.services._echoport_runner.render import render_runner
from tests.echoport_runner_data import INPUTS
from tests.test_echoport_runner_rollback_journal import COMMITTED, ROWS, RestoreHost, _crashed_database, _rows

RESTORED = ["restored!"] * ROWS
KEY = "t/2026-12-22T02-00-00.tar.gz"


def _archive_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("PRAGMA page_size=1024")
    db.execute("CREATE TABLE t (v TEXT)")
    db.executemany("INSERT INTO t VALUES (?)", [("restored!",)] * ROWS)
    db.commit()
    db.close()


def _module(name: str) -> Any:
    spec = INPUTS[name]
    module = types.ModuleType(name.replace("-", "_") + "_switch_test")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        exec(compile(render_runner(spec["template"], spec["inputs"]), spec["template"], "exec"), module.__dict__)
    return module


def _tar(source: Path, archive: Path) -> None:
    with tarfile.open(archive, "w:gz") as tar:
        for path in sorted(source.iterdir()):
            tar.add(path, arcname=path.name)


class Case:
    """One runner on temporary directories."""

    def __init__(self, name: str, base: Path) -> None:
        self.name = name
        self.site = base / "site"
        self.work = base / "work"
        self.work.mkdir()
        self.stage = base / "stage"
        self.events: list[dict[str, Any]] = []
        self.systemctl: list[tuple[str, str]] = []
        self.started_on: list[list[str]] = []
        self.runner = r = _module(name)
        r._emit = self.events.append
        r.ensure_binaries = lambda: None
        r.validate_config_paths = lambda *args: None
        r.disk_space_precheck = lambda *args: None
        r.wait_service_active = lambda *args: None
        r.run_health_check = lambda: None

        def run_dir(prefix: str) -> Path:
            path = self.work / f"locked-{prefix}test"
            path.mkdir()
            return path

        r.create_run_dir = r.open_run_dir = run_dir
        r.run_cmd = self.command
        self.db = self.site / "data" / "db.sqlite3"
        getattr(self, "_" + name.replace("-", "_"))()
        _crashed_database(self.db)

    def _echoport_backup(self) -> None:
        """The generic runner; it calls subprocess itself."""
        r = self.runner
        self.settings = self.site / "settings"
        r.ALLOWED_BACKUP_ROOTS = [str(self.site)]
        r.minio_object = lambda bucket, key: key

        def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if args[0] == "sqlite3":
                return subprocess.run(args, **kwargs)
            return self.command(args, check=False)

        r.subprocess = types.SimpleNamespace(**{**vars(subprocess), "run": run})
        _archive_db(self.stage / "db.sqlite3")
        (self.stage / "settings").mkdir()
        (self.stage / "settings" / "app.toml").write_text("archive")

    def _vaultwarden_backup(self) -> None:
        r = self.runner
        r.DATA_DIR, r.DB_PATH = str(self.db.parent), str(self.db)
        r.ATTACHMENTS_DIR, r.SENDS_DIR = str(self.db.parent / "attachments"), str(self.db.parent / "sends")
        for name in ("RSA_KEY_PATH", "RSA_PUB_PATH", "CONFIG_FILE", "SYSTEMD_OVERRIDE", "TRAEFIK_CONFIG"):
            setattr(r, name, str(self.site / name.lower()))
        r.SAVED_SETTINGS = str(self.db.parent / "config.json")
        self.settings = Path(r.CONFIG_FILE).parent
        _archive_db(self.stage / "data" / "db.sqlite3")
        r.make_checksum_manifest(self.stage, self.stage / "manifest.sha256")

    def _echoport_self_backup(self) -> None:
        r = self.runner
        r.SITE_ROOT, r.DB_PATH, r.ENV_FILE = str(self.site), str(self.db), str(self.site / ".env")
        r.SYSTEMD_UNIT_PATH = r.TRAEFIK_CONFIG_PATH = str(self.site / "absent")
        r.ENFORCE_HOST_MATCH = False
        r.get_current_crontab = lambda: ""
        _archive_db(self.stage / "database" / "db.sqlite3")
        (self.stage / "config").mkdir()
        (self.stage / "config" / "echoport.env").write_text("archive")
        (self.stage / "manifest.json").write_text("{}")
        r.make_checksum_manifest(self.stage, self.stage / "manifest.sha256")

    def _delve_backup(self) -> None:
        r = self.runner
        r.DATA_DIR, r.DB_PATH = str(self.db.parent), str(self.db)
        r.CONFIG_FILE = r.SYSTEMD_UNIT = r.TRAEFIK_CONFIG = ""
        r.unit_state = lambda unit: "absent" if unit != r.SERVICE_NAME else "active" if self.running else "inactive"
        _archive_db(self.stage / "data" / "db.sqlite3")
        r.make_checksum_manifest(self.stage, self.stage / "manifest.sha256")

    def _graphyard_backup(self) -> None:
        r = self.runner
        r.DB_PATH = str(self.db)
        for name in ("assert_influx_container_running", "run_influx_restore", "run_influx_backup"):
            setattr(r, name, lambda *args: None)
        r.restore_config_from_stage = r.validate_archive = lambda *args: None
        r.validate_graphyard_agent_once = lambda: None
        r.active_graphyard_services = lambda: [r.WEB_SERVICE] if self.running else []
        r.graphyard_unit_activity = lambda: {r.WEB_SERVICE: ("inactive", "0")}
        r.create_recovery_dir = self._recovery_dir
        r.ENV_FILE = r.WEB_UNIT = r.AGENT_UNIT = str(self.site / "absent")
        r.INCLUDE_INFLUX_CONFIG = False
        _archive_db(self.stage / "sqlite" / "db.sqlite3")
        r.make_checksum_manifest(self.stage, self.stage / "manifest.sha256")

    def _recovery_dir(self) -> Path:
        path = self.work / "graphyard-recovery-test"
        path.mkdir()
        return path

    def _homeassistant_backup(self) -> None:
        r = self.runner
        self.db = self.site / "config" / "home-assistant_v2.db"
        r.SITE_ROOT, r.CONFIG_PATH, r.DATA_PATH = str(self.site), str(self.site / "config"), str(self.site / "data")
        r.LOGS_PATH, r.THREAD_STATE_PATH = str(self.site / "logs"), str(self.site / "thread")
        r.MAIN_DB_PATH, r.ZIGBEE_DB_PATH = str(self.db), str(self.site / "config" / "zigbee.db")
        r.ENFORCE_HOST_MATCH = False
        r.service_exists = lambda name: name == r.SERVICE_NAME
        (self.site / "data").mkdir(parents=True)
        (self.stage / "data").mkdir(parents=True)
        (self.stage / "config" / "gps_timeline").mkdir(parents=True)
        (self.stage / "config" / "configuration.yaml").write_text("archive")
        _archive_db(self.stage / "database" / self.db.name)
        (self.stage / "manifest.json").write_text("{}")
        r.make_checksum_manifest(self.stage, self.stage / "manifest.sha256")

    @property
    def running(self) -> bool:
        return not self.systemctl or self.systemctl[-1][0] == "start"

    def command(self, args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
        if args[0] == "systemctl" and args[1] in ("start", "stop"):
            self.systemctl.append((args[1], args[-1]))
            rows = _rows(self.db) if args[1] == "start" else []
            if rows and rows not in self.started_on[-1:]:  # Graphyard starts two units
                self.started_on.append(rows)
        elif args[0] == self.runner.MC_PATH and args[1] == "cp":
            shutil.copyfile(self.archive, args[3])
        elif args[0] == "rsync":
            return subprocess.run(args, check=check, capture_output=True, text=True)
        return subprocess.CompletedProcess(args, 0, "", "")

    def restore(self) -> int:
        self.archive = self.work.parent / "archive.tar.gz"
        _tar(self.stage, self.archive)
        env = {
            "ECHOPORT_KEY": KEY,
            "ECHOPORT_CHECKSUM": hashlib.sha256(self.archive.read_bytes()).hexdigest(),
            "ECHOPORT_ACTION": "restore",
        }
        r = self.runner
        if self.name == "echoport-backup":
            env |= {
                "ECHOPORT_DB_PATH": str(self.db),
                "ECHOPORT_BACKUP_FILES": str(self.settings),
                "ECHOPORT_SERVICE_NAME": "app.service",
            }
            return int(r.main_restore({}, {}, env))
        if hasattr(r, "restore_flow"):
            return int(r.restore_flow(env))
        return int(r.restore(env))

    def result(self) -> dict[str, Any]:
        (message,) = [e["message"] for e in self.events if e.get("name") == "result"]
        parsed: dict[str, Any] = json.loads(message.removeprefix("ECHOPORT_RESULT:"))
        return parsed

    def kept(self) -> list[Path]:
        """Database files moved aside, wherever this runner keeps them."""
        found = [*self.site.rglob("*.pre-restore-*"), *self.site.parent.glob("site.pre-restore-databases-*/*")]
        return sorted(path for path in found if self.db.name in path.name)


LOCAL = [
    "echoport-backup",
    "vaultwarden-backup",
    "echoport-self-backup",
    "delve-backup",
    "graphyard-backup",
    "homeassistant-backup",
]
# Their safety snapshot is a SQLite backup, which rolls the journal back first.
SNAPSHOT_RECOVERS_JOURNAL = {"delve-backup", "graphyard-backup"}


@pytest.fixture(params=LOCAL)
def case(request: pytest.FixtureRequest, tmp_path: Path) -> Case:
    return Case(request.param, tmp_path)


def _fail_copy_onto_live(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    """The copy of the archive's database breaks off halfway, as on a full disk."""
    real = shutil.copy2

    def copy2(src: Any, dst: Any, **kwargs: Any) -> Any:
        if str(dst).startswith(str(case.db)) and str(src).startswith(str(case.work)):
            Path(dst).write_bytes(Path(src).read_bytes()[:3000])
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(src, dst, **kwargs)

    monkeypatch.setattr(shutil, "copy2", copy2)


def _fail_rename(monkeypatch: pytest.MonkeyPatch, refuse: Callable[[str, str], bool]) -> None:
    real = os.rename

    def rename(src: Any, dst: Any, **kwargs: Any) -> None:
        if refuse(str(src), str(dst)):
            raise OSError(errno.EIO, "Input/output error")
        real(src, dst, **kwargs)

    monkeypatch.setattr(os, "rename", rename)


def test_a_leftover_journal_is_kept_with_its_database(case: Case) -> None:
    assert case.restore() == 0
    assert case.result()["success"] is True
    assert case.started_on == [RESTORED]
    assert not Path(f"{case.db}-journal").exists()
    kept = case.kept()
    assert len(kept) == (1 if case.name in SNAPSHOT_RECOVERS_JOURNAL else 2), kept
    assert _rows(kept[0]) == COMMITTED


@pytest.mark.parametrize("mode", [0o600, 0o640])
def test_the_restored_database_keeps_the_mode_of_the_old_one(case: Case, mode: int) -> None:
    # The archive's copy is 0644; Nyxmon refuses to open a database others can read.
    case.db.chmod(mode)
    assert case.restore() == 0
    assert _rows(case.db) == RESTORED
    assert case.db.stat().st_mode & 0o777 == mode


def test_a_database_without_a_predecessor_is_private(tmp_path: Path) -> None:
    case = Case("echoport-backup", tmp_path)
    for path in case.db.parent.iterdir():
        path.unlink()
    assert case.restore() == 0
    assert case.db.stat().st_mode & 0o777 == 0o600


def test_a_copy_that_breaks_off_leaves_the_old_database(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    _fail_copy_onto_live(case, monkeypatch)
    assert case.restore() == 1
    assert "No space left" in case.result()["error"]
    assert case.started_on == [COMMITTED]
    assert case.running
    assert not case.kept()
    assert not list(case.site.rglob("*.restore-*"))


def test_a_failed_switch_puts_database_and_journal_back(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    _fail_rename(monkeypatch, lambda src, dst: ".restore-" in src and dst == str(case.db))
    assert case.restore() == 1
    assert case.started_on == [COMMITTED]
    assert case.running
    assert not case.kept()


def test_the_service_stays_stopped_when_the_old_database_cannot_go_back(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = str(case.db)
    _fail_rename(monkeypatch, lambda src, dst: dst == live)
    assert case.restore() == 1
    assert case.started_on == []
    assert not case.running
    kept = case.kept()
    error = case.result()["error"]
    assert "stopped" in error
    assert str(kept[0]) in error or str(kept[0].parent) in error or "recovery" in error
    assert _rows(kept[0]) == COMMITTED


def test_a_failed_health_check_puts_the_old_database_back(case: Case) -> None:
    if case.name == "echoport-backup":
        pytest.skip("the generic runner has no health check")
    checks = iter([RuntimeError("unhealthy"), None])

    def health() -> None:
        if error := next(checks):
            raise error

    case.runner.run_health_check = health
    assert case.restore() == 1
    assert case.started_on == [RESTORED, COMMITTED]
    assert case.running


# -- the generic runner ------------------------------------------------------------------------


@pytest.fixture
def generic(tmp_path: Path) -> Case:
    case = Case("echoport-backup", tmp_path)
    case.settings.mkdir()
    (case.settings / "app.toml").write_text("live")
    return case


def test_generic_success_names_and_keeps_all_previous_data(generic: Case) -> None:
    assert generic.restore() == 0
    assert (generic.settings / "app.toml").read_text() == "archive"
    (old,) = generic.site.glob("settings.pre-restore-*")
    assert (old / "app.toml").read_text() == "live"
    assert str(old) in generic.events[-1]["message"]


def test_generic_file_failure_puts_the_database_back_too(generic: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    def copytree(src: Any, dst: Any, **kwargs: Any) -> None:
        Path(dst).mkdir()
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(shutil, "copytree", copytree)
    assert generic.restore() == 1
    assert generic.started_on == [COMMITTED]
    assert (generic.settings / "app.toml").read_text() == "live"
    assert sorted(path.name for path in generic.site.iterdir()) == ["data", "settings"]


@pytest.mark.parametrize("failure", ["ownership", "start"])
def test_generic_late_failure_puts_everything_back(generic: Case, failure: str) -> None:
    r = generic.runner
    if failure == "ownership":
        r.apply_ownership = lambda paths, owner: False
        real = r.install_restored
        r.install_restored = lambda *args: real(*args[:3], "app:app", *args[4:])
    else:
        real_start = r.start_service
        answers = iter([False, True])
        r.start_service = lambda name: real_start(name) and next(answers)
    assert generic.restore() == 1
    assert generic.started_on[-1] == COMMITTED
    assert (generic.settings / "app.toml").read_text() == "live"
    assert "previous data restored" in generic.result()["error"]


def test_generic_restore_onto_a_fresh_install(generic: Case) -> None:
    shutil.rmtree(generic.site)
    assert generic.restore() == 0
    assert generic.started_on == [RESTORED]
    assert not list(generic.site.rglob("*.pre-restore-*"))


def test_generic_restore_keeps_the_owner_and_follows_a_link(generic: Case, tmp_path: Path) -> None:
    real_db = generic.db.with_name("real.sqlite3")
    generic.db.rename(real_db)
    Path(f"{generic.db}-journal").rename(f"{real_db}-journal")
    generic.db.symlink_to(real_db)
    owners: list[tuple[str, int, int]] = []
    chown = os.chown
    try:
        os.chown = lambda path, uid, gid, **kw: owners.append((str(path), uid, gid))
        assert generic.restore() == 0
    finally:
        os.chown = chown
    assert generic.db.is_symlink()
    assert _rows(real_db) == RESTORED
    ((path, uid, gid),) = owners
    assert path.startswith(f"{real_db}.restore-")
    assert (uid, gid) == (os.getuid(), real_db.parent.stat().st_gid)


# -- the switch itself -------------------------------------------------------------------------


def test_a_kept_name_that_is_taken_is_never_taken_for_the_old_state(case: Case) -> None:
    case.runner.restore_stamp = lambda: "S"
    taken = Path(f"{case.db}.pre-restore-S")
    if case.name == "homeassistant-backup":
        taken = Path(f"{case.site}.pre-restore-databases-S") / case.db.name
        taken.parent.mkdir()
    taken.write_bytes(b"from an earlier restore")
    assert case.restore() == 1
    assert _rows(case.db) == COMMITTED
    assert taken.read_bytes() == b"from an earlier restore"


@pytest.mark.parametrize("suffix", ["", "-wal", "-journal"])
def test_a_lookup_error_is_not_an_absent_file(case: Case, monkeypatch: pytest.MonkeyPatch, suffix: str) -> None:
    real, name = os.lstat, f"{case.db}{suffix}"
    armed = [True]

    def lstat(path: Any, **kwargs: Any) -> os.stat_result:
        # realpath() resolves links with lstat, too, and ignores its errors.
        asked_by_switch = sys._getframe(1).f_code.co_name == "_exists_local"
        if armed and asked_by_switch and str(path) == name and not case.running:
            armed.clear()
            raise OSError(errno.EIO, "Input/output error", name)
        return real(path, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat)
    assert case.restore() == 1
    assert not armed
    assert _rows(case.db) == COMMITTED


@pytest.mark.parametrize("name", ["echoport-backup", "vaultwarden-backup", "echoport-self-backup"])
def test_a_failed_restore_onto_a_fresh_install_does_not_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    case = Case(name, tmp_path)
    for path in (case.db, Path(f"{case.db}-journal")):
        path.unlink()
    _fail_rename(monkeypatch, lambda src, dst: dst == str(case.db))
    assert case.restore() == 1
    assert not case.running
    assert "there was no database before" in case.result()["error"]


def test_vaultwarden_without_a_database_is_not_started_by_an_early_failure(tmp_path: Path) -> None:
    case = Case("vaultwarden-backup", tmp_path)
    for path in (case.db, Path(f"{case.db}-journal")):
        path.unlink()

    def broken(_path: Path) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    case.runner.create_safety_snapshot = broken
    assert case.restore() == 1
    assert [action for action, _ in case.systemctl] == ["stop"]


def test_vaultwarden_keeps_the_snapshot_until_the_old_service_runs(tmp_path: Path) -> None:
    case = Case("vaultwarden-backup", tmp_path)

    def unhealthy() -> None:
        raise RuntimeError("unhealthy")

    case.runner.run_health_check = unhealthy
    assert case.restore() == 1
    assert case.started_on == [RESTORED, COMMITTED]
    (saved,) = case.work.iterdir()
    assert str(saved) in case.result()["error"]


def test_echoport_gets_its_crontab_back_when_the_stop_fails(tmp_path: Path) -> None:
    case = Case("echoport-self-backup", tmp_path)
    r = case.runner
    crontabs: list[str] = []
    r.get_current_crontab = lambda: "* * * * * scheduled"
    r.disable_managed_cron_entries = lambda text: "disabled"
    r.set_crontab = crontabs.append

    def stop() -> None:
        raise RuntimeError("stop timed out")

    r.stop_service = stop
    assert case.restore() == 1
    assert crontabs == ["disabled", "* * * * * scheduled"]
    assert case.running
    assert _rows(case.db) == COMMITTED
    assert not list(case.work.iterdir())


@pytest.mark.parametrize("name", ["vaultwarden-backup", "echoport-self-backup"])
def test_an_interrupted_restore_keeps_the_safety_snapshot(tmp_path: Path, name: str) -> None:
    case = Case(name, tmp_path)
    settings = Path(case.runner.CONFIG_FILE if name == "vaultwarden-backup" else case.runner.ENV_FILE)
    settings.write_text("live")

    def interrupted() -> None:
        raise KeyboardInterrupt

    case.runner.start_service = interrupted
    with pytest.raises(KeyboardInterrupt):
        case.restore()
    (saved,) = case.work.iterdir()
    assert [path.read_text() for path in (saved / "config").iterdir()] == ["live"]


@pytest.mark.parametrize("name", ["vaultwarden-backup", "echoport-self-backup"])
def test_no_safety_snapshot_is_left_behind_without_need(tmp_path: Path, name: str) -> None:
    case = Case(name, tmp_path)
    assert case.restore() == 0
    assert not list(case.work.iterdir())


# -- one runner's own rules --------------------------------------------------------------------


def _unhealthy_once(case: Case) -> None:
    checks = iter([RuntimeError("unhealthy"), None])

    def health() -> None:
        if error := next(checks):
            raise error

    case.runner.run_health_check = health


def test_vaultwarden_rollback_removes_what_the_restore_created(tmp_path: Path) -> None:
    case = Case("vaultwarden-backup", tmp_path)
    r = case.runner
    (case.stage / "data" / "attachments").mkdir()
    (case.stage / "data" / "attachments" / "new").touch()
    for name in ("data/rsa_key.pem", "system/override.conf"):
        (case.stage / name).parent.mkdir(exist_ok=True)
        (case.stage / name).write_text("archive")
    r.make_checksum_manifest(case.stage, case.stage / "manifest.sha256")
    _unhealthy_once(case)
    assert case.restore() == 1
    assert case.started_on == [RESTORED, COMMITTED]
    for path in (r.ATTACHMENTS_DIR, r.RSA_KEY_PATH, r.SYSTEMD_OVERRIDE):
        assert not Path(path).exists()


def _finish(case: Case) -> str:
    (message,) = [e["message"] for e in case.events if e.get("event") == "finish"]
    return str(message)


CLOSED = '{"signups_allowed": false}'
OPEN = '{"admin_token": "fixture-token", "signups_allowed": true}'


@pytest.mark.parametrize("live", [OPEN, None])
@pytest.mark.parametrize("archived", [CLOSED, None])
def test_vaultwarden_saved_settings_are_those_of_the_archive(
    tmp_path: Path, archived: str | None, live: str | None
) -> None:
    """Also none, as in archives from before 2026-12-29: the host's file never stays in force."""
    case = Case("vaultwarden-backup", tmp_path)
    r = case.runner
    saved = Path(r.SAVED_SETTINGS)
    Path(r.CONFIG_FILE).write_text("SIGNUPS_ALLOWED=false\n")
    if archived:
        (case.stage / "data" / "config.json").write_text(archived)
        r.make_checksum_manifest(case.stage, case.stage / "manifest.sha256")
    if live:
        saved.write_text(live)
    owners: list[tuple[str, str, str | None]] = []
    real = r.set_owner_and_mode

    def set_owner_and_mode(path: Path, owner: str, mode: str | None = None, recursive: bool = False) -> None:
        owners.append((str(path), owner, mode))
        real(path, owner, mode, recursive)

    r.set_owner_and_mode = set_owner_and_mode
    assert case.restore() == 0
    assert (saved.read_text() if saved.exists() else None) == archived
    assert ((str(saved), r.DATA_OWNER, "0600") in owners) == bool(archived)
    assert [path.read_text() for path in saved.parent.glob("config.json.pre-restore-*")] == [live] * bool(live)
    assert not list(saved.parent.glob("*.restore-*"))
    assert ("the archive has no data/config.json" in _finish(case)) == (live is not None and archived is None)
    assert "restored settings open" not in _finish(case)
    assert "fixture-token" not in str(case.events)


@pytest.mark.parametrize("live", [OPEN, None])
@pytest.mark.parametrize("archived", [CLOSED, None])
def test_vaultwarden_rollback_puts_the_saved_settings_back(
    tmp_path: Path, archived: str | None, live: str | None
) -> None:
    case = Case("vaultwarden-backup", tmp_path)
    saved = Path(case.runner.SAVED_SETTINGS)
    if archived:
        (case.stage / "data" / "config.json").write_text(archived)
        case.runner.make_checksum_manifest(case.stage, case.stage / "manifest.sha256")
    if live:
        saved.write_text(live)
        saved.chmod(0o600)
    _unhealthy_once(case)
    assert case.restore() == 1
    assert "rollback executed" in case.result()["error"]
    assert (saved.read_text() if saved.exists() else None) == live
    if live:
        assert saved.stat().st_mode & 0o777 == 0o600
    assert not list(saved.parent.glob("config.json.*"))


def test_vaultwarden_safety_snapshot_holds_the_saved_settings(tmp_path: Path) -> None:
    case = Case("vaultwarden-backup", tmp_path)
    Path(case.runner.SAVED_SETTINGS).write_text(OPEN)

    def interrupted() -> None:
        raise KeyboardInterrupt

    case.runner.start_service = interrupted
    with pytest.raises(KeyboardInterrupt):
        case.restore()
    (kept,) = case.work.iterdir()
    assert (kept / "data" / "config.json").read_text() == OPEN


ADMIN, REGISTRATION = "the restored settings open the admin panel", "the restored settings open registration"


@pytest.mark.parametrize(
    ("environment", "saved", "expected"),
    [
        ("SIGNUPS_ALLOWED=false\n# ADMIN_TOKEN=\n", None, []),
        ("SIGNUPS_ALLOWED=false\nADMIN_TOKEN=x\n", None, [ADMIN]),
        ("SIGNUPS_ALLOWED=false\n", OPEN, [ADMIN, REGISTRATION]),
        ("SIGNUPS_ALLOWED=true\nADMIN_TOKEN=x\n", '{"admin_token": "", "signups_allowed": false}', []),
        ("SIGNUPS_ALLOWED=false\n", '{"disable_admin_token": true, "signups_allowed": null}', [ADMIN]),
        ("SIGNUPS_ALLOWED=false\n", '{"signups_domains_whitelist": "example.com"}', [REGISTRATION]),
        ("SIGNUPS_ALLOWED='false'\n", "{", []),
        ("SIGNUPS_ALLOWED=false\n", "[]", []),
        ("", None, [REGISTRATION]),
        (None, None, [REGISTRATION]),
    ],
)
def test_vaultwarden_restore_reports_open_access(
    tmp_path: Path, environment: str | None, saved: str | None, expected: list[str]
) -> None:
    case = Case("vaultwarden-backup", tmp_path)
    for name, text in (("config/config_file", environment), ("data/config.json", saved)):
        if text is not None:
            (case.stage / name).parent.mkdir(exist_ok=True)
            (case.stage / name).write_text(text)
    case.runner.make_checksum_manifest(case.stage, case.stage / "manifest.sha256")
    assert case.restore() == 0
    assert _finish(case) == "Restore completed" + case.runner.warning_note(expected)


def test_homeassistant_ignores_journals_of_the_live_files_in_an_archive(tmp_path: Path) -> None:
    case = Case("homeassistant-backup", tmp_path)
    for name in (case.db.name, "zigbee.db"):
        shutil.copyfile(f"{case.db}-journal", case.stage / "config" / f"{name}-journal")
    case.runner.make_checksum_manifest(case.stage, case.stage / "manifest.sha256")
    assert case.restore() == 0
    assert case.started_on == [RESTORED]
    assert not list(case.site.rglob("*-journal"))


def test_homeassistant_checks_the_other_databases_before_the_stop(tmp_path: Path) -> None:
    case = Case("homeassistant-backup", tmp_path)
    (case.stage / "config" / "gps_timeline" / "gps_timeline.db").write_bytes(b"not SQLite" * 100)
    case.runner.make_checksum_manifest(case.stage, case.stage / "manifest.sha256")
    assert case.restore() == 1
    assert "gps_timeline.db" in case.result()["error"]
    assert not case.systemctl


@pytest.mark.parametrize("healthy", [True, False])
def test_homeassistant_databases_may_share_a_name(tmp_path: Path, healthy: bool) -> None:
    case = Case("homeassistant-backup", tmp_path)
    case.runner.CONFIG_SQLITE_DATABASES = ["one/x.db", "two/x.db"]
    for name in case.runner.CONFIG_SQLITE_DATABASES:
        path = case.site / "config" / name
        path.parent.mkdir()
        shutil.copyfile(case.db, path)
    if not healthy:
        _unhealthy_once(case)
    assert case.restore() == int(not healthy)
    kept = sorted(path.parent.name for path in tmp_path.glob("site.pre-restore-databases-*/*/x.db"))
    assert kept == (["one", "two"] if healthy else [])
    assert bool(list(tmp_path.glob("site.pre-restore-databases-*"))) is healthy


def test_vaultwarden_restores_over_a_damaged_database(tmp_path: Path) -> None:
    case = Case("vaultwarden-backup", tmp_path)
    case.db.write_bytes(b"damaged" * 100)
    Path(f"{case.db}-journal").unlink()
    assert case.restore() == 0
    assert case.started_on == [RESTORED]
    assert [path.read_bytes() for path in case.kept()] == [b"damaged" * 100]


def test_vaultwarden_keeps_the_safety_snapshot_when_the_rollback_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = Case("vaultwarden-backup", tmp_path)
    attachments = Path(case.runner.ATTACHMENTS_DIR)
    attachments.mkdir()
    (attachments / "file").write_text("live")
    _fail_rename(monkeypatch, lambda src, dst: dst == str(case.db))
    assert case.restore() == 1
    (saved,) = case.work.iterdir()
    assert str(saved) in case.result()["error"]
    assert not saved.name.startswith(("locked-", *case.runner.RUN_DIR_PREFIXES))
    assert (saved / "data" / "attachments" / "file").read_text() == "live"


@pytest.mark.parametrize("healthy", [True, False])
def test_homeassistant_keeps_every_database_outside_the_site(tmp_path: Path, healthy: bool) -> None:
    case = Case("homeassistant-backup", tmp_path)
    others = [case.site / "config" / "zigbee.db", case.site / "config" / "gps_timeline" / "gps_timeline.db"]
    for path in others:
        path.parent.mkdir(exist_ok=True)
        for suffix in ("", "-journal"):
            shutil.copyfile(f"{case.db}{suffix}", f"{path}{suffix}")
    _archive_db(case.stage / "config" / "gps_timeline" / "gps_timeline.db")
    case.runner.make_checksum_manifest(case.stage, case.stage / "manifest.sha256")
    if not healthy:
        checks = iter([RuntimeError("unhealthy"), None])

        def health() -> None:
            if error := next(checks):
                raise error

        case.runner.run_health_check = health
    assert case.restore() == int(not healthy)
    kept = [path for path in tmp_path.glob("site.pre-restore-databases-*/**/*.db")]
    if healthy:
        assert len(kept) == 3
        assert all(_rows(path) == COMMITTED for path in kept)
        assert not list(case.site.rglob("*-journal"))
        assert _rows(others[1]) == RESTORED
        assert not others[0].exists()  # the archive has none
    else:
        assert not list(tmp_path.glob("site.pre-restore-databases-*"))
        assert all(_rows(path) == COMMITTED for path in others)


def test_homeassistant_snapshot_is_completed_after_the_stop(tmp_path: Path) -> None:
    case = Case("homeassistant-backup", tmp_path)
    late = case.site / "config" / "late.yaml"
    real = case.runner.stop_service

    def stop(name: str) -> None:
        if not late.exists():
            late.write_text("written before the stop took effect")
        real(name)

    case.runner.stop_service = stop
    checks = iter([RuntimeError("unhealthy"), None])

    def health() -> None:
        if error := next(checks):
            raise error

    case.runner.run_health_check = health
    assert case.restore() == 1
    assert late.exists()


def _thread_case(tmp_path: Path, name: str, *, existing: bool = True) -> tuple[Case, Path]:
    """Thread or Matter state outside the site, as on a host; the archive holds another network."""
    case = Case("homeassistant-backup", tmp_path)
    live = tmp_path / "var" / "lib" / name
    live.parent.mkdir(parents=True)
    if name == "thread":
        case.runner.THREAD_STATE_PATH = str(live)
    else:
        case.runner.THREAD_STATE_PATH, case.runner.MATTER_CHIP_FACTORY_PATH = "", str(live)
    if existing:
        live.mkdir(mode=0o700)
        (live / "network.data").write_text("live")
        (live / "only-live.data").write_text("live")
    (case.stage / name).mkdir()
    (case.stage / name / "network.data").write_text("archive")
    case.runner.make_checksum_manifest(case.stage, case.stage / "manifest.sha256")
    return case, live


def _state(directory: Path) -> dict[str, str]:
    return {path.name: path.read_text() for path in directory.iterdir()}


OUTSIDE = ["thread", "matter-chip-factory"]
PREVIOUS = {"network.data": "live", "only-live.data": "live"}


@pytest.mark.parametrize("name", OUTSIDE)
def test_homeassistant_rollback_returns_state_outside_the_site(tmp_path: Path, name: str) -> None:
    case, live = _thread_case(tmp_path, name)
    _unhealthy_once(case)

    assert case.restore() == 1
    assert "rollback executed" in case.result()["error"]
    assert _state(live) == PREVIOUS
    assert live.stat().st_mode & 0o777 == 0o700
    assert [path.name for path in live.parent.iterdir()] == [name]


@pytest.mark.parametrize("name", OUTSIDE)
def test_homeassistant_rollback_removes_state_only_the_restore_created(tmp_path: Path, name: str) -> None:
    case, live = _thread_case(tmp_path, name, existing=False)
    _unhealthy_once(case)

    assert case.restore() == 1
    assert not list(live.parent.iterdir())


@pytest.mark.parametrize("cleanup", [True, False])
def test_homeassistant_replaces_the_thread_state(tmp_path: Path, cleanup: bool) -> None:
    case, live = _thread_case(tmp_path, "thread")
    case.runner.CLEANUP_SAFETY_SNAPSHOT = cleanup

    assert case.restore() == 0
    assert _state(live) == {"network.data": "archive"}
    kept = list(live.parent.glob("thread.pre-restore-*"))
    assert [_state(path) for path in kept] == ([] if cleanup else [PREVIOUS])


def test_homeassistant_names_the_thread_state_when_the_rollback_fails(tmp_path: Path) -> None:
    case, live = _thread_case(tmp_path, "thread")
    _unhealthy_once(case)
    stops: list[str] = []
    real = case.runner.stop_service

    def stop(name: str) -> None:
        stops.append(name)
        if len(stops) > 1:
            raise RuntimeError("does not stop")
        real(name)

    case.runner.stop_service = stop

    assert case.restore() == 1
    (kept,) = live.parent.glob("thread.pre-restore-*")
    assert _state(kept) == PREVIOUS
    assert str(kept) in case.result()["error"]


@pytest.mark.parametrize("name", ["config", "data"])
def test_homeassistant_refuses_an_archive_without_a_directory_it_replaces(tmp_path: Path, name: str) -> None:
    case = Case("homeassistant-backup", tmp_path)
    shutil.rmtree(case.stage / name)
    case.runner.make_checksum_manifest(case.stage, case.stage / "manifest.sha256")

    assert case.restore() == 1
    assert f"Directory missing in archive: {name}" in case.result()["error"]
    assert not case.systemctl


def test_homeassistant_restores_an_archive_with_a_link_out_of_it(tmp_path: Path) -> None:
    case = Case("homeassistant-backup", tmp_path)
    (case.stage / "config" / "outside").symlink_to("/etc/hosts")

    assert case.restore() == 0
    (finish,) = [e["message"] for e in case.events if e.get("event") == "finish"]
    assert "WARNING: left out 1 link(s) out of the archive or special file(s): config/outside" in finish
    assert (case.site / "config" / "configuration.yaml").read_text() == "archive"
    assert not (case.site / "config" / "outside").is_symlink()


class GoToSocial:
    """The runner with its remote host in a directory."""

    def __init__(self, tmp_path: Path) -> None:
        self.runner = r = _module("gotosocial-backup")
        self.root = tmp_path / "host"
        self.calls: list[list[str]] = []
        self.on_call: Callable[[list[str]], None] = lambda argv: None
        self.db = self.local(r.DB_PATH)
        _crashed_database(self.db)
        self.local(r.STORAGE_DIR).mkdir(parents=True)
        source = tmp_path / "archive.sqlite3"
        _archive_db(source)

        def extract(_tarball: Path, payload: Path) -> None:
            shutil.copyfile(source, payload / r.ARCHIVE_DB)
            (payload / r.ARCHIVE_STORAGE).mkdir(exist_ok=True)
            (payload / "manifest.json").write_text(json.dumps({"domain_layout": "x"}))
            (payload / "manifest.sha256").write_text("")

        def open_run_dir(*_args: str) -> Path:
            path = tmp_path / "run"
            path.mkdir()
            return path

        def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if argv[0] == r.MC_PATH:
                Path(argv[-1]).write_bytes(b"archive")
                return subprocess.CompletedProcess(argv, 0, "", "")
            return subprocess.run(argv, **kwargs)

        r.subprocess = types.SimpleNamespace(**{**vars(subprocess), "run": run})
        r.remote, r.open_run_dir, r.safe_extract = self.remote, open_run_dir, extract
        r.checksum_lines = lambda payload: []
        r.scp_from = lambda _path, target: target.write_text("x")
        r.scp_to = lambda src, target: shutil.copyfile(src, self.local(target))
        r.rsync_to = r.wait_ready = lambda *args: None

    def local(self, path: str) -> Path:
        return self.root / path.lstrip("/")

    def remote(self, argv: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        code = 0
        if argv[0] == "test":
            code = int(not self.local(argv[2]).exists())
        elif argv[0] == "mv":
            self.local(argv[1]).rename(self.local(argv[2]))
        elif argv[0] == "mkdir":
            self.local(argv[2]).mkdir()
        self.on_call(argv)
        if code and check:
            raise subprocess.CalledProcessError(code, argv, "", "")
        return subprocess.CompletedProcess(argv, code, "", "")

    def restore(self) -> int:
        return int(self.runner.restore("b", KEY, hashlib.sha256(b"archive").hexdigest()))

    def systemctl(self) -> list[str]:
        return [argv[1] for argv in self.calls if argv[0] == "systemctl"]


def test_gotosocial_moves_the_journal_aside(tmp_path: Path) -> None:
    host = GoToSocial(tmp_path)
    db = host.db
    assert host.restore() == 0
    assert _rows(db) == RESTORED
    kept = sorted(db.parent.glob(f"{db.name}.pre-restore-*"))
    assert len(kept) == 2
    assert _rows(kept[0]) == COMMITTED


# -- Villa Kunterbunt: every remote command goes through the guard's policy -----------------------

VK_DB = "/home/villakunterbunt/data/db.sqlite3"
VK_UNITS = ["villakunterbunt-next.service", "villakunterbunt-django.service"]


class VillaHost(RestoreHost):
    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.policy_values = {
            "units": VK_UNITS,
            "path_roots": [{"path": "/home/villakunterbunt/data", "owner": "villakunterbunt:villakunterbunt"}],
        }
        self.fail: Callable[[str], bool] = lambda cmd: False
        self.rows_at_start: list[list[str]] = []

    def ssh(self, cmd: str) -> subprocess.CompletedProcess[str]:
        self.check(cmd)
        if self.fail(cmd):
            raise subprocess.CalledProcessError(255, cmd, "", "Connection closed")
        argv = shlex.split(cmd)
        if argv[:2] == ["systemctl", "start"]:
            self.rows_at_start.append(_rows(self.local(VK_DB)))
            self.running = True
            return subprocess.CompletedProcess(argv, 0, "", "")
        return super().ssh(cmd)


@pytest.fixture
def villa(tmp_path: Path) -> tuple[Any, VillaHost, Callable[[], int]]:
    host = VillaHost(tmp_path / "remote")
    _crashed_database(host.local(VK_DB))
    r = _module("villakunterbunt-staging-backup")
    r.TEMP_DIR = str(tmp_path)
    r.emit_result = lambda **kwargs: setattr(host, "result", kwargs)
    r.emit_step = lambda *args: None
    r.finish_stdout = lambda *args: None

    def ssh(_host: str, _user: str, cmd: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        try:
            result = host.ssh(cmd)
        except subprocess.CalledProcessError as exc:
            result = subprocess.CompletedProcess(cmd, exc.returncode, "", exc.stderr)
        if check and result.returncode:
            raise subprocess.CalledProcessError(result.returncode, cmd, result.stdout, result.stderr)
        return result

    def scp_to(_host: str, _user: str, local: str, remote: str) -> None:
        host.check(f"scp -t {remote}")
        shutil.copyfile(local, host.local(remote))

    def scp_from(_host: str, _user: str, remote: str, local: str) -> None:
        host.check(f"scp -f {remote}")
        shutil.copyfile(host.local(remote), local)

    r.ssh, r.scp_to_remote, r.scp_from_remote = ssh, scp_to, scp_from
    stage = tmp_path / "stage"
    _archive_db(stage / "db_backup.sqlite3")
    (stage / "manifest.json").write_text(json.dumps({"database": {"filename": "db_backup.sqlite3"}, "files": []}))
    archive = tmp_path / "archive.tar.gz"
    real_run = subprocess.run

    def run(argv: Any, *args: Any, **kwargs: Any) -> Any:
        if argv[0] == r.MC_PATH:
            shutil.copyfile(archive, argv[3])
            return subprocess.CompletedProcess(argv, 0, "", "")
        return real_run(argv, *args, **kwargs)

    r.subprocess = types.SimpleNamespace(**{**vars(subprocess), "run": run})

    def restore() -> int:
        _tar(stage, archive)
        checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
        owner = "villakunterbunt:villakunterbunt"
        return int(r.restore("h.invalid", "root", VK_DB, [], VK_UNITS, owner, "b", KEY, checksum))

    return r, host, restore


def _villa_kept(host: VillaHost) -> list[Path]:
    return sorted(host.local(VK_DB).parent.glob("db.sqlite3.pre-restore-*"))


def test_villa_moves_the_journal_aside_within_the_guards_rules(villa: Any) -> None:
    _, host, restore = villa
    assert restore() == 0
    assert host.rows_at_start[0] == RESTORED
    kept = _villa_kept(host)
    assert [path.name.endswith("-journal") for path in kept] == [False, True]
    assert _rows(kept[0]) == COMMITTED
    assert not any(call.startswith("rm ") for call in host.calls)


def test_villa_puts_the_old_files_back_after_a_failed_switch(villa: Any) -> None:
    _, host, restore = villa
    host.fail = lambda cmd: cmd.startswith(f"mv {VK_DB}.tmp ")
    assert restore() == 1
    assert host.rows_at_start[0] == COMMITTED
    assert "old database put back" in host.result["error"]
    assert not _villa_kept(host)


@pytest.mark.parametrize("probe", ["refused", "lost"])
def test_villa_does_not_take_a_failed_probe_for_an_absent_journal(villa: Any, probe: str) -> None:
    r, host, restore = villa
    ssh = r.ssh

    def failing(h: str, u: str, cmd: str, check: bool = True) -> Any:
        if cmd == f"test -e {VK_DB}-journal":
            code, text = (1, "echoport-remote-command-guard: command not allowed") if probe == "refused" else (255, "")
            return subprocess.CompletedProcess(cmd, code, "", text)
        return ssh(h, u, cmd, check)

    r.ssh = failing
    assert restore() == 1
    assert host.rows_at_start[0] == COMMITTED


def test_villa_stays_stopped_when_the_old_files_cannot_go_back(villa: Any) -> None:
    _, host, restore = villa
    host.fail = lambda cmd: cmd.startswith("mv ") and cmd.endswith(f" {VK_DB}")
    assert restore() == 1
    assert host.rows_at_start == []
    assert not host.running
    assert "left stopped" in host.result["error"]
    assert _rows(_villa_kept(host)[0]) == COMMITTED


def test_villa_without_a_database_is_not_started_by_a_failed_upload(villa: Any) -> None:
    r, host, restore = villa
    for path in host.local(VK_DB).parent.glob("db.sqlite3*"):
        path.unlink()

    def scp(*args: str) -> None:
        raise subprocess.CalledProcessError(1, "scp", "", "No space left on device")

    r.scp_to_remote = scp
    assert restore() == 1
    assert host.rows_at_start == []
    assert not host.running


def test_villa_checks_the_archived_database_before_the_stop(villa: Any, tmp_path: Path) -> None:
    _, host, restore = villa
    (tmp_path / "stage" / "db_backup.sqlite3").write_bytes(b"not SQLite" * 100)
    assert restore() == 1
    assert not any("systemctl" in call for call in host.calls)


# -- Heis: the remote script, run by bash on this machine -------------------------------------------


@pytest.fixture
def heis(tmp_path: Path) -> Any:
    r = _module("heis-production-backup")
    site = tmp_path / "site"
    db = site / "db.sqlite3"
    _crashed_database(db)
    (site / "media").mkdir()
    (site / "media" / "old").touch()
    stage = tmp_path / "stage"
    _archive_db(stage / "db.sqlite3")
    (stage / "media").mkdir()
    (stage / "media" / "new").touch()
    manifest = {"database": {"source": str(db), "filename": "db.sqlite3"}, "files": [str(site / "media")]}
    (stage / "manifest.json").write_text(json.dumps(manifest))
    archive = tmp_path / "archive.tar.gz"
    _tar(stage, archive)
    tools = tmp_path / "bin"
    tools.mkdir()
    calls = tmp_path / "calls"
    for tool, body in {
        "systemctl": f'echo "$@" >> {calls}',
        "systemd-run": "",
        "chown": "",
        "runuser": "",
        "curl": 'printf %s "${HEALTH:-200}"',
    }.items():
        (tools / tool).write_text(f"#!/bin/sh\n{body}\n")
        (tools / tool).chmod(0o755)
    state = types.SimpleNamespace(
        runner=r, site=site, db=db, calls=calls, tools=tools, health="200", home=tmp_path / "home", result={}
    )

    def run(argv: Any, *args: Any, **kwargs: Any) -> Any:
        if argv[0] == r.MC_PATH:
            shutil.copyfile(archive, argv[3])
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.run(argv, *args, **kwargs)

    def ssh(_host: str, _user: str, cmd: str, check: bool = True) -> Any:
        cmd = cmd.replace("/home/heis/", f"{state.home}/")
        env = {**os.environ, "PATH": f"{tools}:{os.environ['PATH']}", "HEALTH": state.health}
        result = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, env=env, check=False)
        if check and result.returncode:
            raise subprocess.CalledProcessError(result.returncode, "ssh", result.stdout, result.stderr)
        return result

    def upload(_host: str, _user: str, local: str, remote: str) -> None:
        target = remote.replace("/home/heis/", f"{state.home}/")
        if Path(local).is_dir():
            shutil.copytree(local, target, dirs_exist_ok=True)
        else:
            shutil.copyfile(local, target)

    r.subprocess = types.SimpleNamespace(**{**vars(subprocess), "run": run})
    r.ssh, r.scp_to_remote, r.rsync_to_remote = ssh, upload, upload
    r.TEMP_DIR = str(tmp_path)
    r.validate_restore_path = lambda *args: None
    r.emit_step = r.finish_stdout = lambda *args: None
    r.emit_result = lambda **kwargs: state.result.update(kwargs)
    checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
    state.restore = lambda: r.restore(
        "h.invalid", "root", str(db), [str(site / "media")], ["heis.service"], "heis:heis", "b", KEY, checksum
    )
    return state


def test_heis_keeps_the_journal_with_the_old_database(heis: Any) -> None:
    assert heis.restore() == 0
    assert _rows(heis.db) == RESTORED
    (safety,) = (heis.home / "restore-safety").iterdir()
    assert (safety / "db.sqlite3-journal").is_file()
    assert _rows(safety / "db.sqlite3") == COMMITTED


def test_heis_rolls_database_journal_and_media_back(heis: Any) -> None:
    heis.health = "500"
    assert heis.restore() == 1
    assert "rolled back" in heis.result["error"]
    assert Path(f"{heis.db}-journal").is_file()
    assert _rows(heis.db) == COMMITTED
    assert [path.name for path in (heis.site / "media").iterdir()] == ["old"]
    assert "start heis.service" in heis.calls.read_text().splitlines()


def test_heis_stays_stopped_when_the_rollback_fails(heis: Any) -> None:
    heis.health = "500"
    mv = heis.tools / "mv"
    mv.write_text(f'#!/bin/sh\ncase "$1$2" in *restore-safety*{heis.db}) exit 1;; esac\nexec /bin/mv "$@"\n')
    mv.chmod(0o755)
    assert heis.restore() == 1
    assert "left stopped" in heis.result["error"]
    calls = heis.calls.read_text().splitlines()
    after_rollback = calls[len(calls) - 1 - calls[::-1].index("stop heis.service") :]
    assert not any(call.startswith("start ") for call in after_rollback)
    assert any(call.startswith("stop heis-restore-watchdog-") for call in after_rollback)


def test_heis_moves_nothing_when_the_service_does_not_stop_for_the_rollback(heis: Any) -> None:
    heis.health = "500"
    # The stop before the switch works, the one in the rollback does not.
    (heis.tools / "systemctl").write_text(
        f'#!/bin/sh\necho "$@" >> {heis.calls}\n'
        f'test "$*" != "stop heis.service" || test "$(grep -cx "stop heis.service" {heis.calls})" = 1\n'
    )
    assert heis.restore() == 1
    assert "did not stop" in heis.result["error"]
    assert _rows(heis.db) == RESTORED
    (safety,) = (heis.home / "restore-safety").iterdir()
    assert _rows(safety / "db.sqlite3") == COMMITTED
    calls = heis.calls.read_text().splitlines()
    assert "start heis.service" not in calls[calls.index("start heis.service") + 1 :]
    assert any(call.startswith("stop heis-restore-watchdog-") for call in calls)
