"""Backup generations through the rendered runners, their mc calls and their result event."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from unittest.mock import Mock

import pytest

from tests.test_echoport_runner_fresh_install import load_runner


@pytest.mark.parametrize("name", ["minecraft-java-backup", "unifi-backup", "homeassistant-backup"])
def test_backup_object_keys(name: str, tmp_path: Path) -> None:
    runner = load_runner(name)
    runner.create_run_dir = lambda prefix: Path(tempfile.mkdtemp(prefix=prefix, dir=tmp_path))
    runner.ensure_binaries = runner.validate_config_paths = Mock()
    runner.service_is_active = lambda: False
    runner.copy_file_optional = runner.rsync_dir = Mock()
    runner.read_properties = lambda path: {}
    runner.resolve_world_target = lambda world: tmp_path
    runner.mongo_dump = Mock()
    runner.read_mongo_credentials = lambda: {"database": "unifi"}
    runner.CONFIG_PATH = str(tmp_path)
    runner.SERVER_DIR = runner.BACKUP_LOCK_DIR = str(tmp_path)
    runner.ZIGBEE_DB_PATH = str(tmp_path / "absent")
    runner.sqlite_backup = lambda source, dest: dest.write_bytes(b"fixture")
    runner.run_cmd = Mock()
    runner._emit = Mock()

    def backup(**env: str) -> str:
        runner.run_cmd.reset_mock()
        runner._emit.reset_mock()
        flow = runner.backup if name == "homeassistant-backup" else runner.backup_flow
        saved_umask = os.umask(0o077)
        try:
            assert flow({"ECHOPORT_TARGET": "site", "ECHOPORT_BUCKET": "archives", **env}) == 0
        finally:
            os.umask(saved_umask)
        events = [call.args[0] for call in runner._emit.call_args_list]
        (message,) = [event["message"] for event in events if event.get("name") == "result"]
        result = json.loads(message.removeprefix("ECHOPORT_RESULT:"))
        assert result["success"]
        assert result["bucket"] == "archives"
        key = str(result["key"])
        commands = [call.args[0] for call in runner.run_cmd.call_args_list]
        destination = f"{runner.MINIO_ALIAS}/archives/{key}"
        assert [(args[1], args[-1]) for args in commands if args[0] == runner.MC_PATH] == [
            ("cp", destination),
            ("stat", destination),
        ]
        return key

    stamp = "2026-12-11T12-00-00"
    first = backup(ECHOPORT_TIMESTAMP=stamp, ECHOPORT_RUN_ID="42")
    second = backup(ECHOPORT_TIMESTAMP=stamp, ECHOPORT_RUN_ID="43", ECHOPORT_KEY_PREFIX="")
    assert (first, second) == (f"site/at-{stamp}/run-42.tar.gz", f"site/at-{stamp}/run-43.tar.gz")
    assert backup(ECHOPORT_TIMESTAMP=stamp, ECHOPORT_RUN_ID="42", ECHOPORT_KEY_PREFIX="") == first
    assert backup(ECHOPORT_TIMESTAMP="2026-12-12", ECHOPORT_RUN_ID="42") != first
    assert backup(ECHOPORT_RUN_ID="a/../b") == "site/run-a%2F..%2Fb.tar.gz"
    assert backup(ECHOPORT_KEY_PREFIX="legacy/path", ECHOPORT_RUN_ID="42") == "legacy/path.tar.gz"
    anonymous = backup(ECHOPORT_TIMESTAMP=stamp)
    assert anonymous.startswith("site/backup-")
    assert anonymous.endswith(".tar.gz")
    assert backup(ECHOPORT_TIMESTAMP=stamp, ECHOPORT_RUN_ID="") != anonymous
    # A slash in the caller's timestamp neither breaks the local archive nor the key.
    assert backup(ECHOPORT_TIMESTAMP="2026/12/11", ECHOPORT_RUN_ID="7") == "site/at-2026%2F12%2F11/run-7.tar.gz"
    assert (
        runner.backup_storage_key({"ECHOPORT_TIMESTAMP": 0, "ECHOPORT_RUN_ID": 7}, "site") == "site/at-0/run-7.tar.gz"
    )
