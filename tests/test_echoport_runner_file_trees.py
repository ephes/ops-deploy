"""Backup and restore of whole directories (``_file_trees.py.j2``) with real ``rsync`` and ``tar``.

Every rendered runner that uses it backs up live directories below a temporary
directory into a bucket that is a directory, too, and restores from it.
systemd, ownership and the dumps of PostgreSQL, MongoDB and InfluxDB are
replaced.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import types
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.lifecycle_scripts import damage
from tests.test_echoport_runner_fresh_install import load_runner

TREES = {
    "fastdeploy-backup": ("SERVICES_PATH", "RUNNER_ROOT"),
    "weeknotes-home-backup": ("SERVICES_PATH", "RUNNER_ROOT"),
    "paperless-backup": ("MEDIA_PATH", "DATA_PATH"),
    "snappymail-backup": ("DATA_DIR", "APP_DIR"),
    "vaultwarden-backup": ("ATTACHMENTS_DIR", "SENDS_DIR"),
    "homeassistant-backup": ("CONFIG_PATH", "DATA_PATH"),
    "minecraft-java-backup": ("SERVER_DIR/world", "SERVER_DIR/mods"),
    "graphyard-backup": ("INFLUX_CONFIG_DIR",),
    "delve-backup": ("DATA_DIR/feedback-attachments",),
    "unifi-backup": ("DATA_DIR",),
}
STOPPED = "unifi-backup"  # the only one that copies with its service stopped
NAME = "2026-12-29.tar.gz"


class Host:
    def __init__(self, name: str, base: Path) -> None:
        self.name, self.base = name, base
        self.events: list[dict[str, Any]] = []
        self.calls: list[list[str]] = []
        self.runner = r = load_runner(name)
        self.live, self.bucket = base / "live", base / "bucket"
        self.live.mkdir()
        self.bucket.mkdir()
        for key, value in list(vars(r).items()):
            if key.isupper() and isinstance(value, str) and value.startswith("/") and key != "MC_PATH":
                setattr(r, key, str(self.live / key))
        self.trees = [Path(getattr(r, key.split("/")[0]), *key.split("/")[1:]) for key in TREES[name]]
        for tree in self.trees:
            tree.mkdir(parents=True)
            (tree / "value").write_text("original")
        for key in ("ENV_FILE", "CONFIG_FILE", "NGINX_SITE", "TRAEFIK_CONFIG"):
            if hasattr(r, key):
                Path(getattr(r, key)).write_text("original")
        if name == "snappymail-backup":
            (Path(r.DATA_DIR) / "_data_").mkdir()
            (Path(r.APP_DIR) / "index.php").touch()
            (Path(r.APP_DIR) / "data").symlink_to(r.DATA_DIR)
            self.pool = Path(r.PHP_ROOT) / "8.3/fpm/pool.d/snappymail.conf"
            self.pool.parent.mkdir(parents=True)
            self.pool.write_text("original")
        if name == "delve-backup":
            r.DB_PATH = f"{r.DATA_DIR}/delve.sqlite"
        if name == "minecraft-java-backup":
            Path(r.BACKUP_LOCK_DIR).mkdir()
            Path(r.SERVER_PROPERTIES).write_text("level-name=world\n")
            r.ALLOWED_ROOTS = [str(base)]
            r.service_is_active = lambda: False
        for key in ("DB_PATH", "MAIN_DB_PATH", "HEALTH_DB_PATH"):
            if name not in ("fastdeploy-backup", "weeknotes-home-backup") and getattr(r, key, None):
                sql = "CREATE TABLE t (v); INSERT INTO t VALUES (1);"
                subprocess.run(["sqlite3", getattr(r, key), sql], check=True)
        r.assert_influx_container_running = r.wait_service_active = lambda *args: None
        r.run_influx_backup = lambda path, label: path.mkdir()
        r.read_mongo_credentials = lambda: {"database": "unifi"}
        r.mongo_dump = lambda creds, path: None
        r.SUDOERS_GLOB = str(base / "none-*")
        r._emit = self.events.append
        r.create_run_dir = lambda prefix: Path(tempfile.mkdtemp(prefix=prefix, dir=base))
        r.validate_config_paths = r.disk_space_precheck = lambda *args: None
        r.ensure_binaries = lambda: None
        r.run_pg_dump = lambda path: path.write_text("dump")
        r.time = types.SimpleNamespace(sleep=lambda seconds: None)
        self.real = r.run_cmd
        r.run_cmd = self.command

    def command(self, args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        if args[0] == self.runner.MC_PATH and args[1] == "cp":
            store = self.runner.MINIO_ALIAS + "/"
            source, target = (self.bucket / Path(a).name if a.startswith(store) else Path(a) for a in args[-2:])
            shutil.copy(source, target)
        if args[0] in (self.runner.MC_PATH, "systemctl", "chown", "python3"):
            return subprocess.CompletedProcess(args, 0, "", "")
        done: subprocess.CompletedProcess[str] = self.real(args, check=check)
        return done

    def result(self) -> dict[str, Any]:
        (step,) = [e for e in self.events if e.get("name") == "result"]
        found: dict[str, Any] = json.loads(step["message"].removeprefix("ECHOPORT_RESULT:"))
        return found

    def finished(self) -> str:
        (event,) = [e for e in self.events if e.get("event") == "finish"]
        return str(event["message"])

    def backup(self) -> dict[str, Any]:
        self.events.clear()
        prefix = f"t/{NAME.removesuffix('.tar.gz')}"
        flow = getattr(self.runner, "backup_flow", None) or self.runner.backup
        flow({"ECHOPORT_KEY_PREFIX": prefix, "ECHOPORT_BUCKET": "b", "ECHOPORT_TARGET": "t"})
        return self.result()

    def archive(self) -> Path:
        """The extracted archive, with every link, as ``tar`` on the host would extract it."""
        target = self.base / "archive"
        target.mkdir()
        subprocess.run(["tar", "xzf", str(self.bucket / NAME), "-C", str(target)], check=True)
        return target

    def extract(self) -> tuple[Path, list[str]]:
        """What a restore extracts and checks before it touches anything."""
        target = self.base / "extracted"
        target.mkdir()
        left_out: list[str] = self.runner.safe_extract_tarball(self.bucket / NAME, target)
        self.runner.verify_checksum_manifest(target, target / "manifest.sha256", left_out)
        return target, left_out


@pytest.fixture(autouse=True)
def keep_umask() -> Iterator[None]:
    """UniFi's backup sets one for the rest of its process."""
    before = os.umask(0o022)
    os.umask(before)
    yield
    os.umask(before)


@pytest.fixture(params=sorted(TREES))
def host(request: pytest.FixtureRequest, tmp_path: Path) -> Host:
    return Host(request.param, tmp_path)


def test_a_plain_backup_has_no_warning(host: Host) -> None:
    assert host.backup()["success"] is True
    assert "WARNING" not in json.dumps(host.events)
    target, left_out = host.extract()
    assert left_out == []
    assert sum(path.name == "value" for path in target.rglob("*")) == len(host.trees)


def venv(tree: Path) -> None:
    """A virtual environment's links: only `python` leads out, `python3` points to it."""
    (tree / "venv").mkdir()
    (tree / "venv" / "python").symlink_to(shutil.which("tar") or "/bin/sh")
    (tree / "venv" / "python3").symlink_to("python")
    (tree / "venv" / "up").symlink_to("../../../../../elsewhere")
    os.mkfifo(tree / "venv" / "pipe")


def test_links_out_of_the_archive_are_reported_and_left_out(host: Host) -> None:
    venv(host.trees[0])
    assert host.backup()["success"] is True
    finish = host.finished()
    assert "WARNING: a restore will leave out 3 link(s) out of the archive or special file(s)" in finish
    assert all(f"venv/{name}" in finish for name in ("pipe", "python", "up"))
    assert "venv/python3" not in finish

    target, left_out = host.extract()
    assert sorted(Path(name).name for name in left_out) == ["pipe", "python", "up"]
    (folder,) = target.rglob("venv")
    assert [path.name for path in folder.iterdir()] == ["python3"]
    assert (folder.parent / "value").read_text() == "original"


def test_an_archive_from_before_the_change_is_restorable(host: Host) -> None:
    """Its manifest lists the links with the checksum of what they pointed to on the host."""
    venv(host.trees[0])
    host.backup()
    stage = host.archive()
    lines = []
    for path in stage.rglob("*"):
        if path.is_file() and path.name != "manifest.sha256":
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            lines.append(f"{digest}  ./{path.relative_to(stage).as_posix()}")
    assert sum(line.endswith(("/python", "/python3")) for line in lines) == 2
    (stage / "manifest.sha256").write_text("\n".join(lines) + "\n")
    with tarfile.open(host.bucket / NAME, "w:gz") as tar:
        for item in stage.iterdir():
            tar.add(item, arcname=item.name)

    _, left_out = host.extract()
    assert len(left_out) == 3


@pytest.mark.parametrize("change", ["other content", None])
def test_a_changed_or_missing_file_is_still_refused(host: Host, change: str | None) -> None:
    host.backup()
    target, left_out = host.extract()
    value = next(target.rglob("value"))
    if change is None:
        value.unlink()
    else:
        value.write_text(change)
    with pytest.raises((ValueError, FileNotFoundError), match="Checksum"):
        host.runner.verify_checksum_manifest(target, target / "manifest.sha256", left_out)


@pytest.mark.parametrize("name", ["ends in a space ", "Icon\r", "next\u2028line", "two\nlines\\n"])
def test_unusual_names_survive(host: Host, name: str) -> None:
    (host.trees[0] / name).write_text("x")
    assert host.backup()["success"] is True
    target, _ = host.extract()
    assert [path.read_text() for path in target.rglob("*") if path.name == name] == ["x"]


def test_a_reported_name_is_printable(tmp_path: Path) -> None:
    runner = load_runner("fastdeploy-backup")
    note = runner.left_out_note([os.fsdecode(b"caf\xe9")])
    assert "caf\\udce9" in note
    note.encode()


def vanishing(host: Host, times: int, code: int = 24) -> Callable[..., subprocess.CompletedProcess[str]]:
    """rsync that ends with `code` for the first live directory, `times` times; the file goes the first time."""
    left = [times]
    command = host.command

    def run_cmd(args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
        done = command(args, check=check)
        if args[0] == "rsync" and args[-2] == f"{host.trees[0]}/" and left[0]:
            left[0] -= 1
            (host.trees[0] / "old").unlink(missing_ok=True)
            return subprocess.CompletedProcess(args, code, "", 'file has vanished: "old"')
        return done

    return run_cmd


def test_a_file_that_vanishes_during_the_backup_is_a_warning(host: Host) -> None:
    (host.trees[0] / "old").write_text("x")
    host.runner.run_cmd = vanishing(host, 1)
    if host.name == STOPPED:
        assert "exit status 24" in host.backup()["error"]
        return
    assert host.backup()["success"] is True
    assert f"WARNING: files vanished from {host.trees[0]} during the copy, complete after 2 passes" in host.finished()
    target, _ = host.extract()
    assert not list(target.rglob("old"))
    assert sum(path.name == "value" for path in target.rglob("*")) == len(host.trees)


@pytest.mark.parametrize(("times", "code"), [(100, 24), (1, 23), (1, 11)])
def test_a_file_that_never_turns_up_or_another_error_fails_the_backup(host: Host, times: int, code: int) -> None:
    host.runner.run_cmd = vanishing(host, times, code)
    try:
        host.backup()
        error = host.result()["error"]
    except RuntimeError as exc:  # some flows leave the report to main()
        error = str(exc)
    assert f"exit status {code}" in error
    assert not list(host.bucket.iterdir())
    copies = [args for args in host.calls if args[0] == "rsync" and args[-2] == f"{host.trees[0]}/"]
    assert len(copies) == (host.runner.COPY_PASSES if code == 24 and host.name != STOPPED else 1)


def test_a_file_that_vanishes_with_the_service_stopped_is_an_error(host: Host) -> None:
    host.runner.run_cmd = vanishing(host, 1)
    with pytest.raises(RuntimeError, match="exit status 24"):
        host.runner.rsync_dir(host.trees[0], host.base / "copy")


def test_a_filled_target_is_compared_by_content(host: Host) -> None:
    """rsync's quick check would leave a damaged live file with the size and time of the restored one."""
    source, live = host.base / "source", host.base / "target"
    host.runner.rsync_dir(host.trees[0], source)
    assert "--checksum" not in host.calls[-1]  # an empty target needs no second reading
    host.runner.rsync_dir(source, live)
    damage(live / "value")
    (live / "new").touch()
    host.runner.rsync_dir(source, live, add_only=True)
    assert (live / "value").read_text() == "########"
    host.runner.rsync_dir(source, live)
    assert (live / "value").read_text() == "original"
    assert not (live / "new").exists()


@pytest.mark.parametrize("name", ["fastdeploy-backup", "weeknotes-home-backup", "paperless-backup"])
def test_a_restored_unit_file_is_loaded(name: str, tmp_path: Path) -> None:
    host = Host(name, tmp_path)
    paperless = name == "paperless-backup"
    unit = Path(host.runner.SYSTEMD_UNIT_PAPERLESS if paperless else host.runner.SYSTEMD_UNIT_PATH)
    stage = tmp_path / "stage" / "systemd"
    stage.mkdir(parents=True)
    (stage / ("paperless.service" if paperless else "fastdeploy.service")).write_text("restored")
    host.runner.restore_files_from_stage(stage.parent, *([{}] if paperless else []))
    assert unit.read_text() == "restored"
    assert host.calls[-1] == ["systemctl", "daemon-reload"]


def test_an_older_archive_does_not_take_the_data_disk_out_of_paperless_units(tmp_path: Path) -> None:
    host = Host("paperless-backup", tmp_path)
    r = host.runner
    names = {
        "paperless": r.SYSTEMD_UNIT_PAPERLESS,
        "paperless-worker": r.SYSTEMD_UNIT_WORKER,
        "paperless-scheduler": r.SYSTEMD_UNIT_SCHEDULER,
        "paperless-consumer": r.SYSTEMD_UNIT_CONSUMER,
    }
    stage = tmp_path / "stage" / "systemd"
    stage.mkdir(parents=True)
    today = "[Unit]\nRequiresMountsFor=/mnt/cryptdata\n"
    for name, path in names.items():
        (stage / f"{name}.service").write_text("[Unit]\n")
        Path(path).write_text(today)
    r.restore_files_from_stage(stage.parent, {})
    assert {Path(path).read_text() for path in names.values()} == {today}


def test_a_rollback_removes_a_sudoers_file_the_restore_created(tmp_path: Path) -> None:
    host = Host("fastdeploy-backup", tmp_path)
    r = host.runner
    r.SUDOERS_DIR = str(tmp_path / "sudoers.d")
    Path(r.SUDOERS_DIR).mkdir()
    kept = Path(r.SUDOERS_DIR) / "fastdeploy_kept"
    kept.write_text("original")
    stage = tmp_path / "stage"
    (stage / "sudoers").mkdir(parents=True)
    rule = "fastdeploy ALL=(root) NOPASSWD: /usr/local/libexec/fastdeploy/gone/gone.py *\n"
    for name in ("fastdeploy_kept", "fastdeploy_gone"):
        (stage / "sudoers" / f"{name}.rule").write_text(rule)

    absent = r.absent_before_restore(stage)
    r.restore_files_from_stage(stage)
    assert sorted(path.name for path in Path(r.SUDOERS_DIR).iterdir()) == ["fastdeploy_gone", "fastdeploy_kept"]
    r.remove_created(absent)
    assert list(Path(r.SUDOERS_DIR).iterdir()) == [kept]


def test_snappymail_needs_its_php_pool_and_reports_a_missing_route(tmp_path: Path) -> None:
    host = Host("snappymail-backup", tmp_path)
    Path(host.runner.TRAEFIK_CONFIG).unlink()
    assert host.backup()["success"] is True
    assert f"WARNING: not in the archive: {host.runner.TRAEFIK_CONFIG} is missing" in host.finished()

    host.pool.unlink()
    (host.bucket / NAME).unlink()
    result = host.backup()
    assert result["success"] is False
    assert "Required config file missing" in result["error"]
    assert not list(host.bucket.iterdir())


@pytest.mark.parametrize("present", [True, False])
def test_vaultwarden_backs_up_the_saved_settings(tmp_path: Path, present: bool) -> None:
    host = Host("vaultwarden-backup", tmp_path)
    if present:
        Path(host.runner.SAVED_SETTINGS).write_text('{"signups_allowed": false}')
    assert host.backup()["file_count"] == 7 + present
    target, _ = host.extract()
    saved = target / "data" / "config.json"
    assert saved.exists() == present
    assert json.loads((target / "manifest.json").read_text())["saved_settings"] is present
    assert ("./data/config.json" in (target / "manifest.sha256").read_text()) == present


@pytest.mark.parametrize("moment", ["before", "after"])
def test_an_interrupted_vaultwarden_restore(tmp_path: Path, moment: str) -> None:
    """Ctrl-C before the first change starts Vaultwarden again, after it Vaultwarden stays stopped."""
    host = Host("vaultwarden-backup", tmp_path)
    host.backup()
    host.calls.clear()

    def interrupt(*args: Any) -> None:
        raise KeyboardInterrupt

    setattr(host.runner, "create_safety_snapshot" if moment == "before" else "set_owner_and_mode", interrupt)
    checksum = hashlib.sha256((host.bucket / NAME).read_bytes()).hexdigest()
    with pytest.raises(KeyboardInterrupt):
        host.runner.restore_flow({"ECHOPORT_KEY": f"t/{NAME}", "ECHOPORT_BUCKET": "b", "ECHOPORT_CHECKSUM": checksum})
    systemctl = [args[1] for args in host.calls if args[0] == "systemctl"]
    assert systemctl == (["stop", "start"] if moment == "before" else ["stop", "stop"])
    assert len(list(tmp_path.glob("vaultwarden-recovery-*"))) == (moment == "after")
