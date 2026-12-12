"""Restores onto a fresh install through the UniFi and Minecraft Java runners: nothing to snapshot is no error.

Both runners take a safety snapshot before a restore changes anything. On a
fresh install there is nothing to snapshot: the UniFi database has no
collections (``mongodump --db`` then writes no dump directory, Echoport
restore run 306) and the Minecraft world directory does not exist (restore
run 307). The restore logs "nothing to snapshot (fresh install)" for the
``safety_snapshot`` step and goes on; when it fails later, the rollback
restores that empty state (the UniFi database is dropped; the restored world
is removed and Minecraft's snapshotted runtime directories and config are put
back) instead of failing on a missing snapshot. A snapshot source that is
present but cannot be snapshotted still fails the restore before anything is
changed.

The scripts are the runners rendered with the fixture's values
(``tests/fixtures/echoport_runner/inputs.json``), loaded as modules, with the
host's commands replaced.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import types
import warnings
from pathlib import Path
from typing import Any

import pytest

from ops_deploy.services._echoport_runner.render import render_runner
from tests.echoport_runner_data import INPUTS

CHECKSUM = "0" * 64
RESTORE_ENV = {
    "ECHOPORT_ACTION": "restore",
    "ECHOPORT_KEY": "t/2026-11-09T02-00-00.tar.gz",
    "ECHOPORT_CHECKSUM": CHECKSUM,
    "ECHOPORT_RESTORE_ID": "306",
}
PASSWORD = "fixture-value"  # pragma: allowlist secret
CREDS: dict[str, Any] = {
    "host": "127.0.0.1",
    "port": 27017,
    "database": "unifi",
    "username": "unifi",
    "password": PASSWORD,
    "auth_db": "admin",
}
FRESH = "nothing to snapshot (fresh install)"


def prunable(runner: Any) -> tuple[str, ...]:
    """The run dir prefixes prune_stale_run_dirs removes (the lock-aware generation)."""
    return tuple(runner._LOCKED_PREFIX + prefix for prefix in runner.RUN_DIR_PREFIXES)


def load_runner(name: str) -> Any:
    """The rendered runner as a module (``Any``: its names come from the template)."""

    spec = INPUTS[name]
    module = types.ModuleType(name.replace("-", "_") + "_fresh_install_test")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        exec(compile(render_runner(spec["template"], spec["inputs"]), spec["template"], "exec"), module.__dict__)
    return module


def _fail(message: str) -> Any:
    def fail(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError(message)

    return fail


class Restore:
    """A runner whose host commands are recorded and whose run dir is a temporary directory."""

    def __init__(self, name: str, base: Path) -> None:
        runner = load_runner(name)
        self.events: list[dict[str, Any]] = []
        self.commands: list[list[str]] = []
        work = base / "work"
        work.mkdir()

        def run_cmd(args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
            self.commands.append(list(args))
            return subprocess.CompletedProcess(args, 0, "", "")

        runner._emit = self.events.append
        runner.run_cmd = run_cmd
        # The real run dir name; prune_stale_run_dirs only matches this generation.
        runner.create_run_dir = lambda prefix: Path(tempfile.mkdtemp(prefix=runner._LOCKED_PREFIX + prefix, dir=work))
        runner.validate_config_paths = lambda: None
        runner.ensure_binaries = lambda: None
        runner.download_from_minio = lambda bucket, key, dest: dest.write_bytes(b"archive")
        runner.calculate_sha256 = lambda path: CHECKSUM
        runner.disk_space_precheck = lambda *args: None
        runner.verify_checksum_manifest = lambda *args: None
        runner.service_is_active = lambda: False
        runner.wait_service_active = lambda *args: None
        self.runner = runner

    def run(self) -> int:
        result: int = self.runner.restore_flow(dict(RESTORE_ENV))
        return result

    def steps(self, name: str) -> list[tuple[str, str]]:
        return [(e["state"], e.get("message", "")) for e in self.events if e.get("name") == name]

    def error(self) -> str:
        (failure,) = self.steps("error")
        return failure[1]


# -- UniFi: an empty database ----------------------------------------------------------------------


class Unifi(Restore):
    def __init__(self, base: Path) -> None:
        super().__init__("unifi-backup", base)
        runner = self.runner
        self.mongo: list[Any] = []
        self.count = 0
        runner.read_mongo_credentials = lambda: dict(CREDS)

        def extract(tarball: Path, extract_dir: Path) -> None:
            (extract_dir / "database/unifi").mkdir(parents=True)
            (extract_dir / "data").mkdir()

        def dump(creds: dict[str, Any], out: Path) -> None:
            self.mongo.append("dump")
            db = out / creds["database"]
            db.mkdir(parents=True)
            (db / "devices.bson").write_bytes(b"before restore")

        runner.safe_extract_tarball = extract
        runner.mongo_collection_count = lambda creds: self.count
        runner.mongo_dump = dump
        runner.mongo_drop_database = lambda creds: self.mongo.append("drop")
        runner.mongo_restore = lambda creds, path: self.mongo.append(("restore", path.parent.name))
        runner.rsync_dir = lambda *args, **kwargs: None
        runner.copy_file_optional = lambda src, dst: False
        runner.restore_private_file = lambda src, dst: False
        runner.apply_ownership = lambda path: None
        runner.wait_tcp_port = lambda *args: None
        runner.mongo_dump_check = lambda creds: None
        runner.run_health_check = lambda: None


@pytest.fixture
def unifi(tmp_path: Path) -> Unifi:
    return Unifi(tmp_path)


def test_unifi_an_empty_database_is_not_snapshotted_and_the_restore_goes_on(unifi: Unifi) -> None:
    assert unifi.run() == 0
    assert unifi.steps("safety_snapshot") == [
        ("running", "Creating pre-restore MongoDB safety snapshot"),
        ("success", f"Database unifi has no collections: {FRESH}"),
    ]
    assert unifi.mongo == ["drop", ("restore", "database")]
    assert unifi.steps("rollback") == [("success", "Rollback not required")]


def test_unifi_a_failing_fresh_restore_drops_the_restored_database(unifi: Unifi, tmp_path: Path) -> None:
    config = tmp_path / "system.properties"
    unifi.runner.SYSTEM_PROPERTIES = str(config)

    def copy_config(src: Path, dst: Path) -> bool:
        if dst == config:
            dst.write_text("restored config")
            return True
        return False

    unifi.runner.copy_file_optional = copy_config
    unifi.runner.run_health_check = _fail("controller not healthy")

    assert unifi.run() == 1
    assert unifi.mongo == ["drop", ("restore", "database"), "drop"]
    assert unifi.steps("rollback") == [
        ("running", "Restore failed; dropping the restored database (fresh install, no snapshot)"),
        ("success", "MongoDB rollback completed: empty database restored"),
    ]
    assert config.read_text() == "restored config"
    assert f"reconcile {unifi.runner.DATA_DIR}" in unifi.error()
    assert "empty database restored" in unifi.error()
    assert "reconcile config/system files" in unifi.error()


def test_unifi_a_failing_drop_in_the_fresh_rollback_is_reported(unifi: Unifi) -> None:
    drops: list[int] = []

    def drop(creds: dict[str, Any]) -> None:
        drops.append(1)
        if len(drops) > 1:
            raise RuntimeError("drop refused")

    unifi.runner.mongo_drop_database = drop
    unifi.runner.mongo_restore = _fail("restore failed")

    assert unifi.run() == 1
    assert unifi.steps("rollback")[-1][0] == "failure"
    assert "restore failed; MongoDB rollback failed: drop refused" in unifi.error()
    assert "previous empty state (no dump)" in unifi.error()
    assert "data sync did not start" in unifi.error()


def test_unifi_a_database_with_collections_is_snapshotted_and_rolled_back(unifi: Unifi, tmp_path: Path) -> None:
    unifi.count = 3
    unifi.runner.run_health_check = _fail("unhealthy")

    assert unifi.run() == 1
    assert unifi.mongo == ["dump", "drop", ("restore", "database"), "drop", ("restore", "safety_db")]
    assert list((tmp_path / "work").iterdir()) == []
    assert unifi.steps("safety_snapshot")[-1] == ("success", "MongoDB safety snapshot created")
    assert unifi.steps("rollback")[-1] == ("success", "MongoDB rollback completed from safety snapshot")


@pytest.mark.parametrize("rollback_fails", [False, True])
def test_unifi_partial_data_sync_reports_recovery(unifi: Unifi, tmp_path: Path, rollback_fails: bool) -> None:
    unifi.count = 1

    def partial_sync(src: Path, dst: Path, **kwargs: Any) -> None:
        (dst / "keystore").write_bytes(b"partially applied")
        raise RuntimeError("rsync interrupted")

    unifi.runner.DATA_DIR = str(tmp_path)
    unifi.runner.rsync_dir = partial_sync
    if rollback_fails:

        def restore(creds: dict[str, Any], path: Path) -> None:
            if path.parent.name != "database":
                raise RuntimeError("rollback interrupted")

        unifi.runner.mongo_restore = restore

    assert unifi.run() == 1
    assert (tmp_path / "keystore").read_bytes() == b"partially applied"
    message = unifi.error()
    assert "rsync interrupted" in message
    assert f"reconcile {tmp_path}" in message
    assert "separate config/system copy did not start" in message
    assert unifi.events[-1]["status"] == "failure"
    state, result = unifi.steps("result")[-1]
    assert state == "failure"
    assert json.loads(result.removeprefix("ECHOPORT_RESULT:"))["error"] == message
    work = tmp_path / "work"
    if rollback_fails:
        (saved,) = work.iterdir()
        assert saved.stat().st_mode & 0o777 == 0o700
        assert not saved.name.startswith(prunable(unifi.runner))
        assert f"safety dump at {saved / 'unifi'}" in message
        assert "MongoDB rollback failed: rollback interrupted" in message
        assert (saved / "unifi/devices.bson").read_bytes() == b"before restore"
    else:
        assert "MongoDB rollback completed from safety snapshot" in message
        assert list(work.iterdir()) == []


def test_unifi_interrupted_dump_uses_prunable_scratch(unifi: Unifi) -> None:
    unifi.count = 1

    def interrupt(creds: dict[str, Any], out: Path) -> None:
        assert out.parent.name.startswith(prunable(unifi.runner))
        assert out.name == "safety_db"
        raise KeyboardInterrupt

    unifi.runner.mongo_dump = interrupt
    with pytest.raises(KeyboardInterrupt):
        unifi.run()


def test_unifi_interrupted_database_restore_keeps_dump(unifi: Unifi, tmp_path: Path) -> None:
    unifi.count = 1

    def interrupt(creds: dict[str, Any], path: Path) -> None:
        raise KeyboardInterrupt

    unifi.runner.mongo_restore = interrupt
    with pytest.raises(KeyboardInterrupt):
        unifi.run()
    (scratch,) = (tmp_path / "work").iterdir()
    (dump,) = scratch.iterdir()
    assert (dump / "unifi/devices.bson").read_bytes() == b"before restore"


def test_unifi_failed_dump_move_preserves_original(
    unifi: Unifi, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unifi.count = 1
    unifi.runner.mongo_restore = _fail("restore refused")

    def refuse_move(src: Path, dst: Path) -> None:
        raise OSError("move refused")

    monkeypatch.setattr(Path, "rename", refuse_move)
    assert unifi.run() == 1
    (scratch,) = (tmp_path / "work").iterdir()
    (saved,) = scratch.iterdir()
    assert (saved / "unifi/devices.bson").read_bytes() == b"before restore"
    assert f"safety dump at {saved / 'unifi'}" in unifi.error()
    assert "copy it before stale-run cleanup" in unifi.error()


def test_unifi_a_failing_snapshot_of_a_present_database_fails_before_any_change(unifi: Unifi) -> None:
    unifi.count = 3
    unifi.runner.mongo_dump = _fail("mongodump completed but dump directory missing")

    assert unifi.run() == 1
    assert unifi.mongo == []
    assert unifi.steps("rollback") == [("success", "Rollback not required")]
    assert unifi.error() == "mongodump completed but dump directory missing"


def test_unifi_an_unreadable_collection_count_fails_before_any_change(unifi: Unifi) -> None:
    unifi.runner.mongo_collection_count = _fail("Could not read the MongoDB collection count for the safety snapshot")

    assert unifi.run() == 1
    assert unifi.mongo == []
    assert "collection count" in unifi.error()


class Call:
    """One host command: argv, stdin, environment and the private files it could read while it ran."""

    def __init__(self, args: list[str], kwargs: dict[str, Any]) -> None:
        self.args = args
        self.input: str = kwargs.get("input") or ""
        self.env: dict[str, str] = kwargs.get("env") or {}
        self.config = ""
        self.config_mode = 0
        self.dir_mode = 0
        for arg in args:
            if arg.startswith("--config="):
                path = Path(arg.removeprefix("--config="))
                self.config = path.read_text()
                self.config_mode = path.stat().st_mode & 0o777
                self.dir_mode = path.parent.stat().st_mode & 0o777
        settings = Path(self.env["HOME"]) / ".mongodb" / "mongosh" / "config"
        self.mongosh_config = json.loads(settings.read_text())
        self.home_dir_mode = Path(self.env["HOME"]).parent.stat().st_mode & 0o777


def _counting(work: Path, stdout: str, returncode: int = 0, stderr: str = "") -> tuple[Any, list[Call]]:
    runner = load_runner("unifi-backup")
    (work / "work").mkdir(exist_ok=True)
    runner.WORK_DIR = str(work / "work")
    calls: list[Call] = []

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(Call(list(args), kwargs))
        return subprocess.CompletedProcess(args, returncode, stdout, stderr or ("auth failed" if returncode else ""))

    runner.subprocess = types.SimpleNamespace(
        run=run, CalledProcessError=subprocess.CalledProcessError, DEVNULL=subprocess.DEVNULL
    )
    return runner, calls


def test_unifi_the_collection_count_comes_from_mongosh_for_the_database(tmp_path: Path) -> None:
    runner, calls = _counting(tmp_path, "0\n")

    assert runner.mongo_collection_count(dict(CREDS)) == 0
    (call,) = calls
    assert call.args[0] == "mongosh"
    assert call.args[-2:] == ["--file", "/dev/stdin"]
    assert 'db.getSiblingDB("admin")' in call.input
    assert 'db.getSiblingDB("unifi")' in call.input
    assert "getCollectionNames().length" in call.input
    runner, _ = _counting(tmp_path, "Some notice\n42\n")
    assert runner.mongo_collection_count(dict(CREDS)) == 42


@pytest.mark.parametrize("stdout", ["", "MongoServerError: not authorized\n", "-1\n"])
def test_unifi_an_unreadable_answer_is_not_an_empty_database(stdout: str, tmp_path: Path) -> None:
    runner, _ = _counting(tmp_path, stdout)

    with pytest.raises(RuntimeError, match="collection count"):
        runner.mongo_collection_count(dict(CREDS))


def test_unifi_a_failing_mongosh_is_not_an_empty_database(tmp_path: Path) -> None:
    runner, _ = _counting(tmp_path, "", returncode=1)

    with pytest.raises(subprocess.CalledProcessError):
        runner.mongo_collection_count(dict(CREDS))


# -- UniFi: the MongoDB password stays off argv and the environment ----------------------------------


def _all_mongo_calls(runner: Any, base: Path) -> None:
    dump = base / "dump"
    (dump / "unifi").mkdir(parents=True)
    runner.mongo_dump(dict(CREDS), dump)
    runner.mongo_restore(dict(CREDS), dump / "unifi")
    runner.mongo_dump_check(dict(CREDS))
    runner.mongo_collection_count(dict(CREDS))
    runner.mongo_drop_database(dict(CREDS))


def test_unifi_the_mongo_password_is_never_on_argv_or_in_the_environment(tmp_path: Path) -> None:
    runner, calls = _counting(tmp_path, "OPS_UNIFI_DROPPED\n3\n")

    _all_mongo_calls(runner, tmp_path / "calls")

    assert [c.args[0] for c in calls] == ["mongodump", "mongorestore", "mongodump", "mongosh", "mongosh"]
    for call in calls:
        assert not any(PASSWORD in arg for arg in call.args), call.args
        assert not any(arg.startswith("--password") for arg in call.args), call.args
        assert not any(PASSWORD in value for value in call.env.values())
        assert set(call.env) == {"HOME", "PATH", "LC_ALL"}
        assert call.mongosh_config == {"disableLogging": True, "enableTelemetry": False, "updateURL": ""}
        assert call.home_dir_mode == 0o700


def test_unifi_mongodump_and_mongorestore_read_the_password_from_a_private_config_file(tmp_path: Path) -> None:
    runner, calls = _counting(tmp_path, "OPS_UNIFI_DROPPED\n3\n")

    _all_mongo_calls(runner, tmp_path / "calls")

    tools = [c for c in calls if c.args[0] != "mongosh"]
    assert len(tools) == 3
    for call in tools:
        assert call.config == f'password: "{PASSWORD}"\n'
        assert call.config_mode == 0o600
        assert call.dir_mode == 0o700
        assert "--username=unifi" in call.args
        assert "--authenticationDatabase=admin" in call.args
        assert call.input == ""


def test_unifi_mongosh_gets_the_password_in_its_script_on_stdin(tmp_path: Path) -> None:
    runner, calls = _counting(tmp_path, "OPS_UNIFI_DROPPED\n3\n")

    _all_mongo_calls(runner, tmp_path / "calls")

    shells = [c for c in calls if c.args[0] == "mongosh"]
    assert len(shells) == 2
    for call in shells:
        assert call.config == ""
        assert call.input.startswith('if (config.get("disableLogging") !== true')
        assert f'.auth("unifi", "{PASSWORD}")' in call.input
    assert "dropDatabase()" in shells[1].input


def test_unifi_the_private_auth_directories_are_removed_after_each_call(tmp_path: Path) -> None:
    runner, calls = _counting(tmp_path, "OPS_UNIFI_DROPPED\n3\n")

    _all_mongo_calls(runner, tmp_path / "calls")

    assert len(calls) == 5
    assert list(Path(runner.WORK_DIR).iterdir()) == []
    assert runner.MONGO_AUTH_PREFIX.startswith(runner.RUN_DIR_PREFIXES)


def test_unifi_a_failing_tool_reports_without_the_password(tmp_path: Path) -> None:
    runner, _ = _counting(tmp_path, "", returncode=1, stderr=f"Failed: bad login {PASSWORD}")

    with pytest.raises(subprocess.CalledProcessError) as raised:
        runner.mongo_dump_check(dict(CREDS))

    assert PASSWORD not in runner.safe_error(raised.value)
    assert not any(PASSWORD in arg for arg in raised.value.cmd)
    assert list(Path(runner.WORK_DIR).iterdir()) == []


def test_unifi_a_drop_without_confirmation_fails(tmp_path: Path) -> None:
    runner, _ = _counting(tmp_path, "")

    with pytest.raises(RuntimeError, match="did not confirm dropping"):
        runner.mongo_drop_database(dict(CREDS))


def test_unifi_the_escaped_password_is_redacted_too(tmp_path: Path) -> None:
    runner, _ = _counting(tmp_path, "")
    creds = dict(CREDS, password='fixture"pass\\word')  # pragma: allowlist secret
    escaped = json.dumps(creds["password"])[1:-1]

    text = runner.redact(f"raw {creds['password']} script {escaped}", creds)

    assert text == "raw ******** script ********"


# -- Minecraft Java: a missing world ---------------------------------------------------------------

WORLD = "world_forge_2026_02_22"


class Minecraft(Restore):
    def __init__(self, base: Path) -> None:
        super().__init__("minecraft-java-backup", base)
        runner = self.runner
        self.server = base / "server"
        self.server.mkdir()
        (self.server / "server.properties").write_text("level-name=world\n")
        (self.server / "mods").mkdir()
        (self.server / "mods/live.jar").write_text("live")
        runner.ALLOWED_ROOTS = [str(base)]
        runner.SERVER_DIR = str(self.server)
        runner.BACKUP_LOCK_DIR = str(base)
        runner.SERVER_PROPERTIES = str(self.server / "server.properties")
        runner.ENV_FILE = str(base / "minecraft.env")
        runner.SYSTEMD_UNIT = str(base / "minecraft-java.service")
        runner.read_manifest_from_tarball = lambda path: {"world_name": WORLD}

        def extract(tarball: Path, extract_dir: Path) -> None:
            world = extract_dir / "world" / WORLD
            world.mkdir(parents=True)
            (world / "level.dat").write_text("restored")
            (extract_dir / "world/mods").mkdir()
            (extract_dir / "world/mods/restored.jar").write_text("restored")
            (extract_dir / "world/defaultconfigs").mkdir()
            (extract_dir / "world/defaultconfigs/restored.toml").write_text("restored")
            (extract_dir / "config").mkdir()
            (extract_dir / "config/server.properties").write_text(f"level-name={WORLD}\n")
            (extract_dir / "config/ops.json").write_text("[]")
            (extract_dir / "manifest.json").write_text(json.dumps({"world_name": WORLD}))

        def rsync_dir(src: Path, dst: Path, delete: bool = True) -> None:
            if src.is_dir():
                if delete and dst.exists():
                    shutil.rmtree(dst)
                shutil.copytree(src, dst, dirs_exist_ok=True)

        runner.safe_extract_tarball = extract
        runner.rsync_dir = rsync_dir
        runner.wait_tcp_port = lambda *args: None

    @property
    def target(self) -> Path:
        return self.server / WORLD

    def fail_start(self) -> None:
        """The restored server never opens its port; the rollback's start succeeds."""

        calls: list[int] = []

        def wait_tcp_port(*args: Any) -> None:
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("port 25565 not reachable")

        self.runner.wait_tcp_port = wait_tcp_port


@pytest.fixture
def minecraft(tmp_path: Path) -> Minecraft:
    return Minecraft(tmp_path)


def test_minecraft_a_missing_world_is_not_snapshotted_and_the_restore_goes_on(minecraft: Minecraft) -> None:
    assert minecraft.run() == 0
    assert minecraft.steps("safety_snapshot") == [
        ("running", "Creating pre-restore safety snapshot"),
        (
            "success",
            f"World {WORLD} not present: nothing to snapshot (fresh install, or a world this server"
            " does not have yet); runtime directories and config snapshotted",
        ),
    ]
    assert (minecraft.target / "level.dat").read_text() == "restored"
    assert (minecraft.server / "server.properties").read_text() == f"level-name={WORLD}\n"


def test_minecraft_competing_writers_wait_for_restore_recovery(minecraft: Minecraft) -> None:
    runner = minecraft.runner
    starts: list[int] = []

    def check_contention(*args: Any) -> None:
        starts.append(1)
        commands = minecraft.commands.copy()
        with pytest.raises(RuntimeError, match="Another Minecraft backup or restore"):
            runner.backup_flow({})
        with pytest.raises(RuntimeError, match="Another Minecraft backup or restore"):
            minecraft.run()
        assert minecraft.commands == commands
        if len(starts) == 1:
            raise RuntimeError("port not ready")

    runner.wait_tcp_port = check_contention
    assert minecraft.run() == 1
    assert len(starts) == 2  # restart after replacement and again during rollback
    assert not minecraft.target.exists()
    runner.wait_tcp_port = lambda *args: None
    assert minecraft.run() == 0
    assert (minecraft.target / "level.dat").read_text() == "restored"


def test_minecraft_a_failing_fresh_restore_removes_the_world_and_restores_the_config(minecraft: Minecraft) -> None:
    minecraft.fail_start()

    assert minecraft.run() == 1
    assert not minecraft.target.exists()
    assert minecraft.server.is_dir()
    assert (minecraft.server / "server.properties").read_text() == "level-name=world\n"
    assert sorted(p.name for p in (minecraft.server / "mods").iterdir()) == ["live.jar"]
    # Absent before the restore: removed again.
    assert not (minecraft.server / "defaultconfigs").exists()
    assert not (minecraft.server / "ops.json").exists()
    assert minecraft.steps("rollback") == [
        (
            "running",
            f"Restore failed; removing the restored world {WORLD} (fresh install, no world snapshot)"
            " and restoring the snapshotted config",
        ),
        ("success", f"Rollback completed: restored world {WORLD} removed"),
    ]
    assert minecraft.error() == "port 25565 not reachable (rollback executed)"


def test_minecraft_a_present_world_is_snapshotted_and_rolled_back(minecraft: Minecraft) -> None:
    minecraft.target.mkdir()
    (minecraft.target / "level.dat").write_text("live")
    minecraft.fail_start()

    assert minecraft.run() == 1
    assert minecraft.steps("safety_snapshot")[-1] == ("success", "Safety snapshot created")
    assert minecraft.steps("rollback") == [
        ("running", "Restore failed; attempting rollback from safety snapshot"),
        ("success", "Rollback completed"),
    ]
    assert (minecraft.target / "level.dat").read_text() == "live"
    assert not (minecraft.server / "defaultconfigs").exists()
    assert not (minecraft.server / "ops.json").exists()


def test_minecraft_an_entry_that_existed_but_could_not_be_snapshotted_is_kept(minecraft: Minecraft) -> None:
    # ops.json as a directory: copy_file_optional skips it; the rollback must not remove it.
    (minecraft.server / "ops.json").mkdir()
    (minecraft.server / "ops.json/keep").write_text("keep")
    minecraft.fail_start()

    assert minecraft.run() == 1
    assert (minecraft.server / "ops.json/keep").read_text() == "keep"


@pytest.mark.parametrize("active", [True, False])
def test_minecraft_a_world_that_is_not_a_directory_fails_before_any_change(minecraft: Minecraft, active: bool) -> None:
    minecraft.runner.service_is_active = lambda: active
    minecraft.target.write_text("not a world")

    assert minecraft.run() == 1
    assert "not a directory" in minecraft.error()
    assert minecraft.target.read_text() == "not a world"
    assert ["systemctl", "stop", "minecraft-java"] not in minecraft.commands
    assert minecraft.steps("rollback") == []


@pytest.mark.parametrize("active", [True, False])
def test_minecraft_a_failing_snapshot_of_a_present_world_fails_before_any_change(
    minecraft: Minecraft, active: bool
) -> None:
    minecraft.runner.service_is_active = lambda: active
    minecraft.target.mkdir()
    (minecraft.target / "level.dat").write_text("live")

    def failing_rsync(src: Path, dst: Path, delete: bool = True) -> None:
        raise subprocess.CalledProcessError(23, ["rsync"], "", "rsync error")

    minecraft.runner.rsync_dir = failing_rsync

    assert minecraft.run() == 1
    assert (minecraft.target / "level.dat").read_text() == "live"
    assert [cmd[1] for cmd in minecraft.commands] == (["stop", "start"] if active else ["stop"])
    assert list((minecraft.server.parent / "work").iterdir()) == []
    assert minecraft.steps("rollback") == []
    assert minecraft.steps("safety_snapshot") == [("running", "Creating pre-restore safety snapshot")]


def test_minecraft_copies_the_last_save_after_stop_before_replacing_the_world(minecraft: Minecraft) -> None:
    runner = minecraft.runner
    minecraft.target.mkdir()
    level = minecraft.target / "level.dat"
    level.write_text("before stop")
    events: list[str] = []
    runner.service_is_active = lambda: True
    run_cmd = runner.run_cmd
    rsync_dir = runner.rsync_dir

    def command(args: list[str], check: bool = True) -> Any:
        if args[:2] == ["systemctl", "stop"] and "stop" not in events:
            assert minecraft.steps("extract")[-1][0] == "success"
            level.write_text("final save")
            events.append("stop")
        return run_cmd(args, check)

    def sync(src: Path, dst: Path, delete: bool = True) -> None:
        if src == minecraft.target:
            events.append("snapshot")
        if dst == minecraft.target:
            events.append("write")
        rsync_dir(src, dst, delete)

    runner.run_cmd = command
    runner.rsync_dir = sync
    minecraft.fail_start()
    assert minecraft.run() == 1
    assert events == ["stop", "snapshot", "write", "write"]
    assert level.read_text() == "final save"
    assert list((minecraft.server.parent / "work").iterdir()) == []


@pytest.mark.parametrize("existing", [True, False])
def test_minecraft_failed_rollback_retains_only_the_private_originals(minecraft: Minecraft, existing: bool) -> None:
    if existing:
        minecraft.target.mkdir()
        (minecraft.target / "level.dat").write_text("original")
    minecraft.runner.service_is_active = lambda: True
    minecraft.fail_start()
    minecraft.runner.restore_from_safety_snapshot = _fail("disk full")

    assert minecraft.run() == 1
    work = minecraft.server.parent / "work"
    (snapshot,) = work.iterdir()
    assert not snapshot.name.startswith(prunable(minecraft.runner))
    assert snapshot.stat().st_mode & 0o777 == 0o700
    assert (snapshot / "config/server.properties").read_text() == "level-name=world\n"
    assert (snapshot / "world/mods/live.jar").read_text() == "live"
    if existing:
        assert (snapshot / "world" / WORLD / "level.dat").read_text() == "original"
    else:
        assert not (snapshot / "world" / WORLD).exists()
    assert minecraft.commands[-1][:2] == ["systemctl", "stop"]
    assert "port 25565 not reachable; rollback failed: disk full" in minecraft.error()
    assert str(snapshot) in minecraft.error()


def test_minecraft_preserves_snapshot_for_manual_rollback(minecraft: Minecraft) -> None:
    minecraft.runner.ROLLBACK_ON_FAILURE = False
    minecraft.runner.service_is_active = lambda: True
    minecraft.runner.wait_tcp_port = _fail("restore start failed")

    assert minecraft.run() == 1
    (snapshot,) = (minecraft.server.parent / "work").iterdir()
    assert f"automatic rollback disabled; safety snapshot retained at {snapshot}" in minecraft.error()
    assert (snapshot / "world/mods/live.jar").read_text() == "live"
    assert minecraft.steps("rollback") == []
    assert [cmd[1] for cmd in minecraft.commands if cmd[:2] == ["systemctl", "start"]] == ["start"]


def test_minecraft_an_interrupted_replacement_keeps_the_safety_copy(minecraft: Minecraft) -> None:
    minecraft.target.mkdir()
    (minecraft.target / "level.dat").write_text("original")
    rsync_dir = minecraft.runner.rsync_dir

    def interrupted(src: Path, dst: Path, delete: bool = True) -> None:
        if dst == minecraft.target:
            raise KeyboardInterrupt
        rsync_dir(src, dst, delete)

    minecraft.runner.rsync_dir = interrupted
    with pytest.raises(KeyboardInterrupt):
        minecraft.run()
    (snapshot,) = (minecraft.server.parent / "work").iterdir()
    assert (snapshot / "world" / WORLD / "level.dat").read_text() == "original"


def test_minecraft_an_archive_without_server_properties_fails_before_the_stop(minecraft: Minecraft) -> None:
    minecraft.runner.service_is_active = lambda: True
    extract = minecraft.runner.safe_extract_tarball

    def without_properties(tarball: Path, extract_dir: Path) -> None:
        extract(tarball, extract_dir)
        (extract_dir / "config/server.properties").unlink()

    minecraft.runner.safe_extract_tarball = without_properties
    assert minecraft.run() == 1
    assert "missing config/server.properties" in minecraft.error()
    assert minecraft.commands == []


def test_minecraft_a_rollback_failing_after_its_start_leaves_the_server_stopped(minecraft: Minecraft) -> None:
    minecraft.target.mkdir()
    (minecraft.target / "level.dat").write_text("original")
    minecraft.runner.service_is_active = lambda: True
    minecraft.runner.wait_tcp_port = _fail("port 25565 not reachable")

    assert minecraft.run() == 1
    assert minecraft.commands[-1][:2] == ["systemctl", "stop"]
    assert "rollback failed: port 25565 not reachable" in minecraft.error()
    (snapshot,) = (minecraft.server.parent / "work").iterdir()
    assert (snapshot / "world" / WORLD / "level.dat").read_text() == "original"


def test_minecraft_a_failing_success_report_keeps_the_copy_when_rollback_fails(minecraft: Minecraft) -> None:
    minecraft.target.mkdir()
    (minecraft.target / "level.dat").write_text("original")
    minecraft.runner.service_is_active = lambda: True
    finish = minecraft.runner.finish_stdout

    def failing_success(status: str, *args: Any) -> None:
        if status == "success":
            raise BrokenPipeError("progress pipe closed")
        finish(status, *args)

    minecraft.runner.finish_stdout = failing_success
    minecraft.runner.restore_from_safety_snapshot = _fail("disk full")

    assert minecraft.run() == 1
    (snapshot,) = (minecraft.server.parent / "work").iterdir()
    assert (snapshot / "world" / WORLD / "level.dat").read_text() == "original"
    assert minecraft.commands[-1][:2] == ["systemctl", "stop"]


def test_minecraft_without_snapshot_or_rollback_a_failed_replacement_stays_stopped(minecraft: Minecraft) -> None:
    minecraft.runner.CREATE_SAFETY_SNAPSHOT = False
    minecraft.runner.ROLLBACK_ON_FAILURE = False
    minecraft.runner.service_is_active = lambda: True
    minecraft.runner.wait_tcp_port = _fail("port 25565 not reachable")

    assert minecraft.run() == 1
    assert minecraft.commands[-1][:2] == ["systemctl", "stop"]
    assert "stop for manual recovery failed" not in minecraft.error()


def _stop_fails(minecraft: Minecraft, load_state: str, active_state: str = "inactive") -> None:
    run_cmd = minecraft.runner.run_cmd

    def command(args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
        result: subprocess.CompletedProcess[str] = run_cmd(args, check)
        if args[:2] == ["systemctl", "stop"] and len(minecraft.commands) == 1:
            return subprocess.CompletedProcess(args, 5, "", "stop failed")
        if args[:2] == ["systemctl", "show"]:
            return subprocess.CompletedProcess(args, 0, f"LoadState={load_state}\nActiveState={active_state}\n", "")
        return result

    minecraft.runner.run_cmd = command


def test_minecraft_restores_when_the_inactive_unit_is_not_installed(minecraft: Minecraft) -> None:
    _stop_fails(minecraft, "not-found")
    assert minecraft.run() == 0
    assert (minecraft.target / "level.dat").read_text() == "restored"


@pytest.mark.parametrize(("load_state", "active_state"), [("loaded", "active"), ("not-found", "active")])
def test_minecraft_a_failing_stop_of_a_running_or_installed_unit_aborts_before_the_copy(
    minecraft: Minecraft, load_state: str, active_state: str
) -> None:
    minecraft.target.mkdir()
    (minecraft.target / "level.dat").write_text("original")
    _stop_fails(minecraft, load_state, active_state)

    assert minecraft.run() == 1
    assert "systemctl stop minecraft-java failed" in minecraft.error()
    assert minecraft.steps("safety_snapshot") == []
    assert (minecraft.target / "level.dat").read_text() == "original"
    assert list((minecraft.server.parent / "work").iterdir()) == []


def test_minecraft_an_interrupt_after_the_start_stops_the_server(minecraft: Minecraft) -> None:
    minecraft.runner.service_is_active = lambda: True

    def interrupted(*args: Any) -> None:
        raise KeyboardInterrupt

    minecraft.runner.wait_tcp_port = interrupted
    with pytest.raises(KeyboardInterrupt):
        minecraft.run()
    assert minecraft.commands[-1][:2] == ["systemctl", "stop"]
    assert len(list((minecraft.server.parent / "work").iterdir())) == 1


def test_minecraft_an_interrupted_recovery_stop_is_retried(minecraft: Minecraft) -> None:
    minecraft.runner.service_is_active = lambda: True
    minecraft.runner.ROLLBACK_ON_FAILURE = False
    minecraft.runner.wait_tcp_port = _fail("port 25565 not reachable")
    run_cmd = minecraft.runner.run_cmd
    stops: list[int] = []

    def command(args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
        result: subprocess.CompletedProcess[str] = run_cmd(args, check)
        if args[:2] == ["systemctl", "stop"]:
            stops.append(1)
            if len(stops) == 2:
                raise KeyboardInterrupt
        return result

    minecraft.runner.run_cmd = command
    with pytest.raises(KeyboardInterrupt):
        minecraft.run()
    assert len(stops) == 3
    assert minecraft.commands[-1][:2] == ["systemctl", "stop"]


@pytest.mark.parametrize("stop_fails", [False, True])
def test_unifi_a_failed_health_check_stops_unifi_before_the_rollback(unifi: Unifi, stop_fails: bool) -> None:
    unifi.count = 3
    unifi.runner.service_is_active = lambda: True
    unifi.runner.run_health_check = _fail("controller unhealthy")
    run_cmd = unifi.runner.run_cmd
    order: list[str] = []

    def command(args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
        result: subprocess.CompletedProcess[str] = run_cmd(args, check)
        if args[:2] == ["systemctl", "stop"]:
            order.append("stop")
            if stop_fails and order.count("stop") == 2:
                raise subprocess.CalledProcessError(1, args, "", "stop timed out")
        if args[:2] == ["systemctl", "start"]:
            order.append("start")
        return result

    unifi.runner.run_cmd = command
    unifi.runner.mongo_drop_database = lambda creds: order.append("drop")
    assert unifi.run() == 1
    if stop_fails:
        assert order == ["stop", "drop", "start", "stop"]
        assert "MongoDB rollback failed" in unifi.error()
        assert "recover MongoDB manually from the safety dump" in unifi.error()
    else:
        assert order == ["stop", "drop", "start", "stop", "drop", "start"]
        assert "MongoDB rollback completed from safety snapshot" in unifi.error()


@pytest.mark.parametrize("rollback_fails", [False, True])
def test_unifi_starts_again_only_on_a_rolled_back_database(unifi: Unifi, rollback_fails: bool) -> None:
    unifi.count = 1
    unifi.runner.service_is_active = lambda: True
    unifi.runner.rsync_dir = _fail("rsync failed")
    if rollback_fails:

        def restore(creds: dict[str, Any], path: Path) -> None:
            if path.parent.name != "database":
                raise RuntimeError("rollback interrupted")

        unifi.runner.mongo_restore = restore

    assert unifi.run() == 1
    starts = [cmd for cmd in unifi.commands if cmd[:2] == ["systemctl", "start"]]
    assert starts == ([] if rollback_fails else [["systemctl", "start", unifi.runner.SERVICE_NAME]])


def test_unifi_an_unreadable_dump_path_is_still_preserved(
    unifi: Unifi, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unifi.count = 1
    unifi.runner.rsync_dir = _fail("rsync failed")
    real_stat = os.stat

    def flaky_stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        p = Path(path)
        if p.name == "unifi" and p.parent.name == "safety_db":
            raise OSError(5, "Input/output error")
        return real_stat(path, *args, **kwargs)

    # Below Path.is_dir(), which from Python 3.14 swallows the error.
    monkeypatch.setattr(os, "stat", flaky_stat)
    assert unifi.run() == 1
    (saved,) = (tmp_path / "work").iterdir()
    assert saved.name.startswith("unifi-recovery-")
    assert (saved / "unifi/devices.bson").read_bytes() == b"before restore"
    assert f"safety dump at {saved / 'unifi'}" in unifi.error()
