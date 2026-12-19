"""Private dashboard provisioning, using only synthetic credentials and rows."""

import io
import json
import shlex
import sqlite3
import sys
import urllib.request
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from ops_deploy.services.graphyard import access, health
from ops_deploy.testing import RecordingRsyncRunner, run_deploy_fake
from tests import fakehost
from tests.graphyard_fixtures import make_source, secrets_values
from tests.test_echoport_runner_fresh_install import load_runner


def test_private_deploy(tmp_path: Path) -> None:
    source = make_source(tmp_path)
    site = source / "src/graphyard/health_site"
    site.mkdir()
    (site / "wsgi.py").touch()
    cfg = health.GraphyardHealthConfig(
        source_path=source,
        host="health.example.org",
        login="alice",
        internal_ip_ranges=("192.0.2.0/24",),
        cert_resolver="example",
    )
    secrets = secrets_values(
        health_secret_key="key_" * 12, health_login_password="example-password", health_read_token="read_" * 10
    )
    env = health.environment(cfg, secrets)
    assert 'HEALTH_ACCOUNTS=\'{"alice": {"bucket": "graphyard_health"' in env
    assert secrets["influx_token"] not in env
    assert secrets["health_login_password"] not in env
    run = run_deploy_fake(
        health.deploy_graphyard_health, cfg, secrets, RecordingRsyncRunner(), responses=fakehost.UBUNTU
    )
    assert run.succeeded, run.error
    route = yaml.safe_load(run.written("/etc/traefik/dynamic/graphyard-health.yml"))["http"]
    assert list(route["routers"]) == ["graphyard-health"]
    router = route["routers"]["graphyard-health"]
    assert router["rule"] == "Host(`health.example.org`)"
    assert router["middlewares"] == ["graphyard-health-sources", "graphyard-health-headers"]
    assert route["middlewares"]["graphyard-health-sources"] == {"ipAllowList": {"sourceRange": ["192.0.2.0/24"]}}
    assert route["middlewares"]["graphyard-health-headers"]["headers"]["customFrameOptionsValue"] == "DENY"
    assert router["observability"] == {"accessLogs": False}
    unit = run.written("/etc/systemd/system/graphyard-health.service").decode()
    assert "User=graphyard-health" in unit
    assert "--host 127.0.0.1 --port 8064" in unit
    assert "--access-log" not in unit
    for name in ("influx_token", "health_read_token", "health_secret_key", "health_login_password"):
        assert secrets[name] not in run.all_text()


@pytest.mark.parametrize("role", ["Viewer", "Editor", "server-admin"])
def test_viewer_reconcile(role: str, monkeypatch: pytest.MonkeyPatch) -> None:
    db = Mock()
    db.execute.return_value.fetchone.return_value = (42, role == "server-admin", False, "salt", "old")
    db.execute.side_effect = [db.execute.return_value, [(1, role)]]
    monkeypatch.setattr(sqlite3, "connect", Mock(return_value=db))
    opener = Mock()
    calls = []

    def request(req: urllib.request.Request, timeout: int) -> io.BytesIO:
        assert isinstance(req.data, bytes)
        calls.append((req.get_method(), req.full_url.split("/api/")[1], json.loads(req.data)))
        return io.BytesIO()

    opener.open.side_effect = request
    monkeypatch.setattr(urllib.request, "build_opener", Mock(return_value=opener))
    monkeypatch.setattr(sys, "argv", ["viewer", "alice", "ensure"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(["operator", "example"])))
    if role == "server-admin":
        with pytest.raises(SystemExit):
            exec(access.VIEWER, {})
        assert not calls
        return
    exec(access.VIEWER, {})
    assert calls[-1] == ("PUT", "admin/users/42/password", {"password": "example"})
    if role == "Editor":
        assert calls[0] == ("PATCH", "orgs/1/users/42", {"role": "Viewer"})
    else:
        assert len(calls) == 1


@pytest.mark.parametrize("extra", [False, True])
def test_check_exact_read_scope(extra: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    argv = shlex.split(access.reader_command("verify"))
    monkeypatch.setattr(sys, "argv", argv[3:])
    monkeypatch.setattr(sys, "stdin", io.StringIO("operator\nreader\n"))
    resource = {"type": "buckets", "id": "private", "orgID": "demo"}
    grants = [{"action": "read", "resource": resource}]
    if extra:
        grants.append({"action": "write", "resource": resource})
    auth = {"description": "graphyard-health-read", "status": "active", "permissions": grants, "token": "reader"}
    bucket = {"buckets": [{"id": "private"}]}
    opener = Mock()
    opener.open.side_effect = [
        io.BytesIO(json.dumps(item).encode())
        for item in ({"orgs": [{"id": "demo"}]}, bucket, {"authorizations": [auth]}, bucket)
    ]
    monkeypatch.setattr(urllib.request, "build_opener", Mock(return_value=opener))
    with pytest.raises(SystemExit) as result:
        exec(argv[3], {})
    assert (result.value.code == 0) is (not extra)


def test_account_snapshot_can_be_restored_in_isolation(tmp_path: Path) -> None:
    runner = load_runner("graphyard-backup")
    runner.HEALTH_DB_PATH = str(tmp_path / "accounts.db")
    runner.DB_PATH = str(tmp_path / "ops.db")
    for path, name in [(runner.HEALTH_DB_PATH, "example"), (runner.DB_PATH, "ops")]:
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE auth_user(username TEXT)")
            db.execute("INSERT INTO auth_user VALUES (?)", (name,))
            db.commit()
    work = tmp_path / "work"
    runner.create_run_dir = lambda prefix: work
    runner.validate_config_paths = runner.ensure_binaries = runner.assert_influx_container_running = Mock()
    runner.emit_result = Mock()
    restored = tmp_path / "restored.sqlite3"

    def restore(directory: Path, label: str) -> None:
        snapshot = directory.parent / "sqlite" / "health.sqlite3"
        runner.sqlite_backup(str(snapshot), restored)
        raise RuntimeError("end synthetic drill before Influx")

    runner.run_influx_backup = restore
    assert runner.backup_flow({}) == 1
    assert restored.exists()
    with closing(sqlite3.connect(restored)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("SELECT username FROM auth_user").fetchall() == [("example",)]


def test_access_never_sends_plaintext_on_command_line() -> None:
    credentials = secrets_values(grafana_viewer_password="viewer-fixture")
    run = run_deploy_fake(
        access.deploy_graphyard_access,
        access.GraphyardAccessConfig(login="alice"),
        credentials,
        responses=fakehost.UBUNTU,
    )
    assert run.succeeded, run.error
    for name in ("grafana_viewer_password", "grafana_admin_password", "influx_token"):
        assert credentials[name] not in run.all_text()
    assert any("orgs/1/users" in command for command in run.executed_commands)
    assert any("reader-ensure" in command for command in run.executed_commands)
