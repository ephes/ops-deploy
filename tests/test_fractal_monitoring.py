"""Bounded collector gates, original resources and alerting input contracts."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import time
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from pydantic import ValidationError

from ops_deploy.infra.mail_relay_client import MailRelayClientConfig
from ops_deploy.infra.smartd import SmartdConfig, SmartdDevice
from ops_deploy.infra.smartd.render import render as smartd_render
from ops_deploy.infra.zed import ZedConfig
from ops_deploy.services.fractal_monitoring.config import BackupEndpointConfig, SchemaRule, StorageEndpointConfig
from ops_deploy.services.fractal_monitoring.deploy import render_endpoint_unit
from ops_deploy.services.fractal_monitoring.render import render
from tests.goldens import assert_golden
from tests.metrics_httpd_fixtures import PIN

ROOT = Path(__file__).parents[1]
FILES = ROOT / "src/ops_deploy/services/fractal_monitoring/files"


def script(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location("owned_monitoring_helper", FILES / name)
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_smartd_overrides_keep_original_command_policy() -> None:
    cfg = SmartdConfig(
        mail_to="root",
        devices=(
            SmartdDevice(name="owned", device="/dev/owned", type="sat", no_spinup=True, short_schedule="S/../.././05"),
        ),
        opts="--interval=7200",
    )
    text = smartd_render(cfg)
    assert "/dev/owned -d sat -n standby -a -o on -S on -s (S/../.././05|L/../../6/03) -W 4,40,45 -m root\n" in text
    assert "smartctl" not in text


def test_smartd_per_device_temperature_overrides_only_change_that_device() -> None:
    cfg = SmartdConfig(
        mail_to="root",
        devices=(
            SmartdDevice(name="ssd", device="/dev/ssd", type="nvme", temp_info=70, temp_crit=80),
            SmartdDevice(name="hdd", device="/dev/hdd", type="sat", no_spinup=True, temp_diff=0),
            SmartdDevice(name="plain", device="/dev/plain", type="sat"),
        ),
    )
    text = smartd_render(cfg)
    assert "/dev/ssd -d nvme -a -o on -S on -s (S/../.././02|L/../../6/03) -W 4,70,80 -m root\n" in text
    assert "/dev/hdd -d sat -n standby -a -o on -S on -s (S/../.././02|L/../../6/03) -W 0,40,45 -m root\n" in text
    assert "/dev/plain -d sat -a -o on -S on -s (S/../.././02|L/../../6/03) -W 4,40,45 -m root\n" in text


@pytest.mark.parametrize("value", [-1, True, "45", 45.0])
def test_smartd_per_device_temperature_rejects_invalid_values(value: object) -> None:
    with pytest.raises(ValidationError):
        SmartdDevice.model_validate(dict(name="hdd", device="/dev/hdd", type="sat", temp_crit=value))


@pytest.mark.parametrize(
    "override",
    [
        dict(relayhost="mail; touch /tmp/x"),
        dict(relayhost="ok", port=0),
        dict(relayhost="ok", myorigin="localhost"),
        dict(relayhost="ok", postfix_settings={"invalid key": "value"}),
    ],
)
def test_relay_rejects_unsafe_or_invalid_settings(override: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        MailRelayClientConfig(**override)


def test_tls_false_preserves_unowned_tls_level() -> None:
    cfg = MailRelayClientConfig(relayhost="127.0.0.1", myhostname="owned", myorigin="owned.invalid")
    assert "smtp_tls_security_level" not in cfg.desired()
    assert cfg.desired()["inet_interfaces"] == "loopback-only"
    assert cfg.model_copy(update={"use_tls": True}).desired()["smtp_tls_security_level"] == "may"


@pytest.mark.parametrize(
    "value",
    [
        dict(scrub_pools=("pool/child",)),
        dict(email_to="a\nZED_EMAIL_PROG=evil"),
        dict(scrub_spindown_enabled=True),
        dict(scrub_pools=("fast",), scrub_pool_on_calendar={"tank": "monthly"}),
        dict(scrub_pools=("tank",), scrub_pool_on_calendar={"tank": " "}),
        dict(
            scrub_pools=("tank",),
            scrub_pool_on_calendar={"tank": "monthly"},
            scrub_timer_template="zpool-scrub@tank.timer",
        ),
        dict(scrub_pools=("tank",), scrub_pool_on_calendar={"tank": "monthly\nPersistent=false"}),
    ],
)
def test_zed_rejects_invalid_policy_before_operations(value: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ZedConfig(**{"email_to": "root", **value})


@pytest.mark.parametrize(
    "value",
    [
        dict(service_name="../evil"),
        dict(timer_name="bad timer"),
        dict(port=0),
        dict(path="/foo;bad"),
        dict(json_path="/tmp/../bad"),
        dict(timer_interval=0),
    ],
)
def test_endpoint_rejects_unsafe_template_values(value: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        StorageEndpointConfig(**value)


def test_endpoint_derived_paths_and_account_follow_original_defaults() -> None:
    cfg = BackupEndpointConfig(user="owned", data_dir="/var/lib/owned", htpasswd_dir="/etc/owned")
    assert (cfg.group, cfg.json_path, cfg.cache_json_path, cfg.htpasswd_path) == (
        "owned",
        "/var/lib/owned/backup.json",
        "/var/lib/owned/backup.json",
        "/etc/owned/htpasswd",
    )


def test_the_backup_collector_compiles_without_hardware_calls() -> None:
    name = "backup_metrics_exporter.py"
    compile(render(BackupEndpointConfig(), name), name, "exec")


@pytest.mark.parametrize(
    ("initial", "expected_probes"),
    [
        (
            {"usb": {"usage_pool_guid": "123", "last_known_used_ratio": 0.25, "last_known_observed_epoch": 9999}},
            ["tank/a", "tank/b"],
        ),
        (b"[]", ["tank/a", "tank/b"]),
        (b"\xff", ["tank/a", "tank/b"]),
        (b'{"snapshots":[],"usb":[]}', ["tank/a", "tank/b"]),
        (b'{"snapshots":{"local":{}}}', ["tank/a", "tank/b"]),
        (
            {
                "snapshots": {
                    "local": [
                        {"dataset": "tank/a", "snapshot": "tank/a@old", "creation_epoch": "100"},
                        {"dataset": "tank/b", "ok": True},
                    ]
                },
                "usb": {"usage_pool_guid": "123", "last_known_used_ratio": 0.25, "last_known_size_bytes": True},
            },
            ["tank/b"],
        ),
    ],
)
def test_backup_collector_recovers_and_reuses_report(
    initial: bytes | dict[str, Any],
    expected_probes: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cache = tmp_path / "backup.json"
    cache.write_bytes(initial if isinstance(initial, bytes) else json.dumps(initial).encode())
    state = tmp_path / "state.json"
    durable: dict[str, Any] = {"usage_device_path": "/dev/test", "pool_guid": "123"}
    future_sample = isinstance(initial, dict) and "last_known_observed_epoch" in initial["usb"]
    if future_sample:
        durable.update(last_known_used_ratio=0.97, last_known_observed_epoch=900, last_known_pool_guid="123")
    state.write_text(json.dumps(durable))
    cfg = BackupEndpointConfig(
        local_datasets=("tank/a", "tank/b"),
        cache_json_path=str(cache),
        usb_replication_status_path=str(state),
        quiet_hours_enabled=True,
    )
    collector = ModuleType("backup_collector")
    monkeypatch.syspath_prepend(str(FILES))
    exec(render(cfg, "backup_metrics_exporter.py"), collector.__dict__)
    monkeypatch.setattr(collector, "_now_epoch", lambda: 1000)
    probes: list[str] = []

    def run(argv: list[str], timeout: int) -> tuple[int, str, str]:
        if "systemctl" in argv:
            return 0, "LoadState=loaded\nActiveState=active", ""
        assert argv[:2] == ["zfs", "list"]
        dataset = argv[-1]
        probes.append(dataset)
        return 0, f"{dataset}@new\t200", ""

    monkeypatch.setattr(collector, "_run", run)
    monkeypatch.setattr(collector, "_in_quiet_hours", lambda: True)
    for expected in (expected_probes, []):
        probes.clear()
        assert collector.main() == 0
        output = capsys.readouterr().out
        report = json.loads(output)
        assert probes == expected
        assert report["summary"]["local_snapshots_ok"] is True
        for item in report["snapshots"]["local"]:
            assert (item.get("source") == "cache") == (item["dataset"] not in expected)
            old = isinstance(initial, dict) and "snapshots" in initial and item["dataset"] == "tank/a"
            assert item["snapshot"] == item["dataset"] + ("@old" if old else "@new")
            assert item["creation_epoch"] == (100 if old else 200)
        if isinstance(initial, dict):
            assert report["usb"]["last_known_used_ratio"] == (0.97 if future_sample else 0.25)
            assert report["usb"]["last_known_size_bytes"] is None
        cache.write_text(output)


@pytest.mark.parametrize(
    ("raw", "epoch"),
    [
        ("@1798459200", 1798459200),
        ("Mon 2026-12-28 12:00:00 UTC", 1798459200),
        ("", None),
        (None, None),
        ("@0", None),
        ("n/a", None),
        # A zone it did not ask for is unknown, not wrong by an hour.
        ("Mon 2026-12-28 13:00:00 CET", None),
    ],
)
def test_backup_collector_reads_systemd_times(monkeypatch: pytest.MonkeyPatch, raw: str | None, epoch: int) -> None:
    collector = ModuleType("backup_collector")
    monkeypatch.syspath_prepend(str(FILES))
    exec(render(BackupEndpointConfig(), "backup_metrics_exporter.py"), collector.__dict__)

    assert collector._systemd_epoch(raw) == epoch


@pytest.mark.parametrize("quiet", [False, True])
def test_backup_collector_reports_the_age_of_snapshots_and_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], quiet: bool
) -> None:
    cfg = BackupEndpointConfig(
        local_datasets=("tank/a", "tank/b"),
        sanoid_datasets=("fast/a", "fast/b"),
        cache_json_path=str(tmp_path / "cache.json"),
        quiet_hours_enabled=True,
    )
    collector = ModuleType("backup_collector")
    monkeypatch.syspath_prepend(str(FILES))
    exec(render(cfg, "backup_metrics_exporter.py"), collector.__dict__)
    now = 1798459200
    snapshots = {
        "tank/a": f"tank/a@syncoid_x\t{now - 2 * 3600}",
        "tank/b": f"tank/b@autosnap_x\t{now - 5 * 3600}",
        # Newest first; sanoid's own is the second.
        "fast/a": f"fast/a@syncoid_x\t{now - 60}\nfast/a@autosnap_x\t{now - 31 * 3600}",
        "fast/b": f"fast/b@autosnap_x\t{now - 3600}",
    }
    units: list[list[str]] = []

    def run(argv: list[str], timeout: int) -> tuple[int, str, str]:
        if argv[:2] == ["zfs", "list"]:
            return 0, snapshots[argv[-1]], ""
        units.append(argv)
        times = "LastTriggerUSec=Mon 2026-12-28 11:00:00 UTC\nExecMainStartTimestamp=@1798455600"
        return 0, f"LoadState=loaded\nActiveState=active\n{times}", ""

    monkeypatch.setattr(collector, "_run", run)
    monkeypatch.setattr(collector, "_now_epoch", lambda: now)
    monkeypatch.setattr(collector, "_in_quiet_hours", lambda: quiet)

    def summary() -> dict[str, Any]:
        assert collector.main() == 0
        report = json.loads(capsys.readouterr().out)
        assert [item["snapshot"] for item in report["snapshots"]["sanoid"]][1:] == ["fast/b@autosnap_x"]
        epochs = {
            value
            for unit in report["units"].values()
            for part in unit.values()
            if isinstance(part, dict)
            for key, value in part.items()
            if key in {"last_trigger_epoch", "exec_main_start_epoch"}
        }
        assert epochs == {1798455600}
        result: dict[str, Any] = report["summary"]
        return result

    first = summary()
    assert (first["local_snapshot_age_hours"], first["sanoid_snapshot_age_hours"]) == (5.0, 31.0)
    assert all(argv[:2] == ["env", "TZ=UTC"] for argv in units)

    # Only foreign snapshots left: unknown, which fails an age rule.
    snapshots["fast/a"] = f"fast/a@syncoid_x\t{now - 60}"
    assert summary()["sanoid_snapshot_age_hours"] is None


def test_backup_collector_drops_unusable_cache_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    collector = ModuleType("backup_collector")
    monkeypatch.syspath_prepend(str(FILES))
    exec(render(BackupEndpointConfig(), "backup_metrics_exporter.py"), collector.__dict__)

    def cached(name: str) -> dict[str, Any]:
        row = {"dataset": "tank/a", "snapshot": f"tank/a@{name}", "creation_epoch": 100}
        result: dict[str, Any] = collector._cached_local_snapshots({"snapshots": {"local": [row]}}, 1000)
        return result

    for name in ("autosnap_2026-12-12_01:00:00_hourly", "manual snapshot"):
        assert cached(name)["tank/a"]["snapshot"] == f"tank/a@{name}"
    for name in ("", " ", "bad\nname", "a@b", "a/b"):
        assert cached(name) == {}

    sample = {"usage_pool_guid": "123", "last_known_used_ratio": 0.25}
    assert collector._cached_usb_metrics({"usb": sample}, 1000) == sample
    for observed in (9999, 9999.0, "9999", "900", True, 0):
        usb = {**sample, "last_known_observed_epoch": observed}
        assert collector._cached_usb_metrics({"usb": usb}, 1000) == {}


def test_fresh_compatible_error_payload_does_not_force_recollection(tmp_path: Path) -> None:
    helper = script("endpoint_host.py")
    cache = tmp_path / "cached.json"
    cache.write_text(json.dumps({"summary": {"ok": False}, "error": "owned unavailable dataset"}))
    cfg = dict(
        json_path=str(cache),
        freshness_sec=600,
        schema=[SchemaRule(path=("summary", "ok"), kind="boolean", equals_true=True).model_dump()],
    )
    before = cache.stat()
    assert helper.cache_current(cfg) is True
    assert helper.schema_valid({"summary": {"ok": False}}, cfg["schema"]) is False
    after = cache.stat()
    assert (before.st_ino, before.st_mtime_ns, before.st_ctime_ns) == (
        after.st_ino,
        after.st_mtime_ns,
        after.st_ctime_ns,
    )
    os.utime(cache, (time.time() - 700, time.time() - 700))
    assert helper.cache_current(cfg) is False
    cache.write_text('{"summary":{"ok":1}}')
    assert helper.cache_current(cfg) is False
    cache.write_text('{"summary":{"ok":false},"meta":"old incompatible meta"}')
    assert helper.cache_current(cfg) is True  # HTTP derives meta from mtime, replacing that field.


@pytest.mark.parametrize("body", ["null", "[]", "invalid", '{"summary":{}}'])
def test_missing_or_incompatible_report_requires_refresh(tmp_path: Path, body: str) -> None:
    helper = script("endpoint_host.py")
    path = tmp_path / "report.json"
    cfg = dict(json_path=str(path), freshness_sec=600, schema=[dict(path=["summary", "ok"], kind="boolean")])
    assert helper.cache_current(cfg) is False
    path.write_text(body)
    assert helper.cache_current(cfg) is False


@pytest.mark.parametrize("value", [True, False, None, 1, 1.5, "1", float("inf")])
def test_schema_distinguishes_booleans_from_numbers(value: Any) -> None:
    helper = script("endpoint_host.py")
    rule = dict(path=["value"], kind="number_or_none")
    assert helper.schema_valid(dict(value=value), [rule]) is (
        value is None or (type(value) in (int, float) and value != float("inf"))
    )


def test_symlinked_cache_is_refused_without_following(tmp_path: Path) -> None:
    helper = script("endpoint_host.py")
    target = tmp_path / "target"
    target.write_text("{}")
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(ValueError, match="symlink"):
        helper.cache_current(dict(json_path=str(link), freshness_sec=600, schema=[]))


def test_unknown_rollout_debt_refuses_instead_of_claiming_current(tmp_path: Path) -> None:
    helper = script("endpoint_host.py")
    path = tmp_path / "debt"
    path.write_text('{"unknown":true}')
    with pytest.raises(ValueError, match="unknown rollout debt"):
        helper.debt(dict(debt=str(path)))


def test_credential_database_failure_is_not_a_password_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    helper = script("endpoint_host.py")
    path = tmp_path / "htpasswd"
    path.write_text("malformed owned fixture\n")
    before = hashlib.sha256(path.read_bytes()).hexdigest()

    class Result:
        returncode = 7

    monkeypatch.setattr(helper.subprocess, "run", lambda *a, **kw: Result())
    with pytest.raises(ValueError, match="left intact"):
        helper.auth_current(dict(htpasswd_path=str(path), auth_user="owned", password="unused-owned-fixture"))
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def nyxmon_fixture(path: Path) -> None:
    import sqlite3

    with sqlite3.connect(path) as conn:
        conn.executescript("""
        CREATE TABLE service(id INTEGER PRIMARY KEY,name TEXT);
        CREATE TABLE health_check(id INTEGER PRIMARY KEY,name TEXT,service_id INTEGER,
          check_type TEXT,url TEXT,check_interval INTEGER,data TEXT,disabled INTEGER,
          status TEXT,next_check_time INTEGER,processing_started_at INTEGER);
        INSERT INTO service VALUES(1,'other');
        INSERT INTO health_check VALUES(1,'unrelated',1,'http','http://unrelated.invalid',50,'{}',0,'running',88,99);
        INSERT INTO health_check VALUES(2,'Fractal Storage Health (HTTP)',1,'http','http://legacy.invalid',50,'{}',0,'critical',88,99);
        """)


def test_original_nyxmon_global_legacy_retirement_and_current_row_continuity(tmp_path: Path) -> None:
    import sqlite3

    helper = script("nyxmon_check.py")
    path = tmp_path / "checks.sqlite3"
    nyxmon_fixture(path)
    data: dict[str, Any] = dict(
        url="http://owned.invalid",
        auth=dict(username="nyxmon", password="owned-unused"),
        checks=[dict(path="$.value", op=">", value="2.5")],
    )
    assert helper.upsert_check(str(path), "Fractal Storage", data) is True
    assert data["checks"][0]["value"] == 2.5
    with sqlite3.connect(path) as conn:
        legacy = conn.execute(
            "SELECT disabled,status,next_check_time,processing_started_at FROM health_check WHERE id=2"
        ).fetchone()
        assert legacy == (1, "idle", 0, 0)
        unrelated = conn.execute(
            "SELECT status,next_check_time,processing_started_at FROM health_check WHERE id=1"
        ).fetchone()
        assert unrelated == ("running", 88, 99)
        conn.execute(
            "UPDATE health_check SET status='running',next_check_time=123,processing_started_at=456 "
            "WHERE name='Fractal Storage'"
        )
    assert helper.current(str(path), "Fractal Storage", data) is True
    assert helper.upsert_check(str(path), "Fractal Storage", data) is False
    with sqlite3.connect(path) as conn:
        row = conn.execute(
            "SELECT status,next_check_time,processing_started_at FROM health_check WHERE name='Fractal Storage'"
        ).fetchone()
        assert row == ("running", 123, 456)
        # A short-lived boolean probe leaves no database keeper/lock behind.
        conn.execute("BEGIN EXCLUSIVE")
        conn.rollback()


def test_original_nyxmon_changed_or_disabled_row_resets_processing_only_when_updated(tmp_path: Path) -> None:
    import sqlite3

    helper = script("nyxmon_check.py")
    path = tmp_path / "checks.sqlite3"
    nyxmon_fixture(path)
    data = dict(url="http://owned.invalid", checks=[dict(path="$.value", op="==", value=True)])
    helper.upsert_check(str(path), "Fractal Backup", data)
    with sqlite3.connect(path) as conn:
        conn.execute(
            "UPDATE health_check SET disabled=1,status='running',next_check_time=123,processing_started_at=456 "
            "WHERE name='Fractal Backup'"
        )
    assert helper.current(str(path), "Fractal Backup", data) is False
    assert helper.upsert_check(str(path), "Fractal Backup", data) is True
    with sqlite3.connect(path) as conn:
        row = conn.execute(
            "SELECT disabled,status,next_check_time,processing_started_at FROM health_check WHERE name='Fractal Backup'"
        ).fetchone()
        assert row == (0, "idle", 0, 0)
    data["url"] = "http://changed.invalid"
    assert helper.current(str(path), "Fractal Backup", data) is False
    assert helper.upsert_check(str(path), "Fractal Backup", data) is True


def test_original_nyxmon_numeric_string_validation_does_not_accept_string_boolean(tmp_path: Path) -> None:
    helper = script("nyxmon_check.py")
    path = tmp_path / "checks.sqlite3"
    nyxmon_fixture(path)
    data = dict(url="http://owned.invalid", checks=[dict(path="$.value", op=">", value="true")])
    with pytest.raises(ValueError, match="numeric"):
        helper.upsert_check(str(path), "Fractal Storage", data)


def test_nyxmon_missing_database_refuses_without_creating_or_echoing_login(tmp_path: Path) -> None:
    import subprocess

    path = tmp_path / "absent.sqlite3"
    password = "owned-unused-sensitive-control"
    result = subprocess.run(
        ["python3", str(FILES / "nyxmon_check.py"), "apply", str(path), "Fractal Storage"],
        input=json.dumps(dict(url="http://owned.invalid", auth=dict(username="nyxmon", password=password))),
        text=True,
        capture_output=True,
    )
    assert result.returncode != 0
    assert not path.exists()
    assert password not in result.stdout + result.stderr


GOLDEN = Path(__file__).parent / "golden" / "fractal_monitoring"
MONITORING_TEMPLATES = sorted(
    path.name.removesuffix(".j2")
    for path in (ROOT / "src/ops_deploy/services/fractal_monitoring/templates").glob("*.j2")
)


def test_host_files_are_golden() -> None:
    """Collectors, endpoints, units, smartd.conf and the scrub units, as the storage host has them.

    A changed byte reruns a collector, restarts an endpoint or smartd, or reschedules a scrub.
    """

    from ops_deploy.infra.zed.render import render as zed_render
    from ops_deploy.services.fractal_monitoring.config import StorageExporterConfig

    configs: dict[str, StorageExporterConfig | StorageEndpointConfig | BackupEndpointConfig] = {
        "backup": BackupEndpointConfig(**PIN),
        "nyxmon": StorageExporterConfig(),
        "storage": StorageEndpointConfig(**PIN),
    }
    for name in MONITORING_TEMPLATES:
        cfg = configs[name.replace("_", "-").split("-")[0]]
        if name in {"backup-metrics-endpoint.service", "storage-metrics-endpoint.service"}:
            assert not isinstance(cfg, StorageExporterConfig)
            assert_golden(GOLDEN / name, render_endpoint_unit(cfg))
        else:
            assert_golden(GOLDEN / name, render(cfg, name))
    smartd = SmartdConfig(
        mail_to="root",
        devices=(
            SmartdDevice(name="owned", device="/dev/owned", type="sat", no_spinup=True, short_schedule="S/../.././05"),
        ),
        opts="--interval=7200",
    )
    assert_golden(GOLDEN / "smartd.conf", smartd_render(smartd))
    zed = ZedConfig(email_to="root")
    for unit in ("zpool-scrub@.service", "zpool-scrub@.timer"):
        assert_golden(GOLDEN / unit, zed_render(zed, unit + ".j2"))


@pytest.mark.parametrize("pending", [False, True])
@pytest.mark.parametrize("dropin_present", [False, True])
@pytest.mark.parametrize("family", ["storage", "backup"])
def test_endpoint_default_plan_and_execute_never_read_incomplete_results(
    pending: bool, dropin_present: bool, family: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ops_deploy.services.fractal_monitoring import deploy as implementation
    from ops_deploy.testing import run_deploy_fake
    from tests import fakehost

    cfg = StorageEndpointConfig(**PIN) if family == "storage" else BackupEndpointConfig(**PIN)

    def states(command: str, *, name: str, stdin: str | None = None) -> str:
        if name in {"Declared monitoring path metadata admission", "Endpoint account metadata"}:
            return "current"
        if name == "Cached metrics endpoint configuration/auth/refresh state":
            return "pending" if pending else "current"
        if name == "Selected cached HTTP endpoint rollout state":
            assert stdin is not None
            return "pending" if pending or json.loads(stdin)["force_restart"] else "current"
        raise AssertionError(name)

    monkeypatch.setattr(implementation, "probe", states)
    responses = {
        **fakehost.UBUNTU,
        **fakehost.deb_installed("python3", "apache2-utils"),
        **fakehost.system_account("metrics", "/home/metrics", shell="/usr/sbin/nologin"),
        **fakehost.stat(cfg.data_dir, group="metrics", mode="drwxr-x---"),
        **fakehost.stat(cfg.htpasswd_dir, group="metrics", mode="drwxr-x---"),
    }
    if dropin_present:
        responses.update(
            fakehost.file(f"/etc/systemd/system/{cfg.service_name}.service.d/metrics-httpd-impl.conf", "[Service]\n")
        )
    rows = [dict(path=cfg.exporter_path, content="owned fake exporter\n", mode=0o755, refresh=True)]
    run = run_deploy_fake(
        lambda: implementation.deploy_endpoint(cfg, rows, (), "owned-unused-wiring-login"), responses=responses
    )
    assert run.succeeded
    assert not any("/etc/shadow" in event.value for event in run.events)
    finish = next(op for op in run.ops if "HTTP server once" in op.name)
    assert finish.changed is (pending or dropin_present)
    assert all("owned-unused-wiring-login" not in " ".join(op.args) for op in run.ops)


@pytest.mark.parametrize(
    "value",
    [
        dict(pools=("owned",), pool_capacity_thresholds={"other": {"warning_ratio": 0.8, "critical_ratio": 0.9}}),
        dict(pools=("owned",), pool_capacity_thresholds={"owned": {"warning_ratio": 0.9, "critical_ratio": 0.8}}),
        dict(
            pool_capacity_thresholds={"owned": {"warning_ratio": 0.8, "critical_ratio": 0.9, "warning_free_bytes": 10}}
        ),
        dict(disks=({"name": "owned", "device": "/dev/owned", "type": "typo"},)),
        dict(filesystems=({"name": "owned", "path": "relative"},)),
        dict(zfs_datasets=({"name": "owned", "dataset": "pool/a"}, {"name": "owned", "dataset": "pool/b"})),
        dict(zfs_datasets=({"name": "owned"},)),
        dict(timemachine_bundle_dirs=("/owned", "/owned")),
        dict(timemachine_bundle_dirs=("/",)),
        dict(quiet_hours_cache_max_age_sec=0),
    ],
)
def test_exporter_restores_original_admission_contracts(value: dict[str, Any]) -> None:
    from ops_deploy.services.fractal_monitoring.config import StorageExporterConfig

    with pytest.raises(ValidationError):
        StorageExporterConfig(**value)


def test_declared_path_admission_refuses_links_and_nonregular_scratch_before_bodies(tmp_path: Path) -> None:
    helper = script("endpoint_host.py")
    root = tmp_path / "root"
    root.mkdir()
    target = tmp_path / "other"
    target.mkdir()
    (root / "linked").symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match="linked"):
        helper.admit([dict(path=str(root / "linked/report.json"), kind="file", required=False)])
    helper.admit([dict(path=str(root / "missing/report.json"), kind="file", required=False)])
    with pytest.raises(ValueError, match="required existing exporter"):
        helper.admit([dict(path=str(root / "missing-exporter"), kind="file", required=True)])


def test_enabled_exporter_is_independent_of_disabled_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    from ops_deploy.core.secrets import SecretRef, SecretValues
    from ops_deploy.infra.mail_relay_client import MailRelayClientConfig
    from ops_deploy.services.fractal_monitoring import deploy as implementation
    from ops_deploy.services.fractal_monitoring.config import FractalMonitoringConfig, StorageExporterConfig
    from ops_deploy.testing import run_deploy_fake
    from tests import fakehost

    def states(command: str, *, name: str, stdin: str | None = None) -> str:
        return "100.64.0.7" if name == "Fractal alert relay Tailscale identity" else "current"

    monkeypatch.setattr(implementation, "probe", states)
    cfg = FractalMonitoringConfig(
        relay=MailRelayClientConfig(enabled=False),
        smartd=SmartdConfig(enabled=False),
        zed=ZedConfig(enabled=False),
        exporter=StorageExporterConfig(bin_path="/usr/local/bin/owned-exporter"),
        storage=StorageEndpointConfig(enabled=False),
        backup=BackupEndpointConfig(enabled=False),
        expected_tailscale_ipv4="100.64.0.7",
        expected_relay_ipv4="100.64.0.2",
        storage_schema=(),
        backup_schema=(),
    )
    secrets = SecretValues(
        SecretRef("secrets/owned.yml"), {implementation.CREDENTIAL_FIELD: "owned-unused-independent-login"}
    )
    run = run_deploy_fake(
        implementation.deploy_fractal_monitoring,
        cfg=cfg,
        secrets=secrets,
        responses={**fakehost.UBUNTU, **fakehost.deb_installed("python3")},
    )
    assert run.succeeded
    assert any(path == cfg.exporter.bin_path for path, body in run.uploads)
    assert any(op.name.endswith("Ensure original exporter pool-cache directory") for op in run.ops)
    assert not any("Reconcile storage cached resources" in op.name for op in run.ops)


def _retired_mc_run(monkeypatch: pytest.MonkeyPatch, *, enabled: bool, mc: dict[str, Any]) -> Any:
    from ops_deploy.core.secrets import SecretRef, SecretValues
    from ops_deploy.infra.mail_relay_client import MailRelayClientConfig
    from ops_deploy.services.fractal_monitoring import deploy as implementation
    from ops_deploy.services.fractal_monitoring.config import FractalMonitoringConfig, StorageExporterConfig
    from ops_deploy.testing import run_deploy_fake
    from tests import fakehost

    def states(command: str, *, name: str, stdin: str | None = None) -> str:
        return "100.64.0.7" if name == "Fractal alert relay Tailscale identity" else "current"

    monkeypatch.setattr(implementation, "probe", states)
    cfg = FractalMonitoringConfig(
        relay=MailRelayClientConfig(enabled=False),
        smartd=SmartdConfig(enabled=False),
        zed=ZedConfig(enabled=False),
        exporter=StorageExporterConfig(enabled=False),
        storage=StorageEndpointConfig(enabled=False),
        backup=BackupEndpointConfig(enabled=False),
        expected_tailscale_ipv4="100.64.0.7",
        expected_relay_ipv4="100.64.0.2",
        storage_schema=(),
        backup_schema=(),
        retired_mc_absent=enabled,
    )
    secrets = SecretValues(SecretRef("secrets/owned.yml"), {implementation.CREDENTIAL_FIELD: "owned-unused-mc-login"})
    return run_deploy_fake(
        implementation.deploy_fractal_monitoring,
        cfg=cfg,
        secrets=secrets,
        responses={**fakehost.UBUNTU, **mc},
    )


def test_retired_mc_is_removed_only_when_opted_in(monkeypatch: pytest.MonkeyPatch) -> None:
    from ops_deploy.services._echoport.mc import MC_SHA256
    from ops_deploy.services.fractal_monitoring.config import FractalMonitoringConfig
    from ops_deploy.services.fractal_monitoring.deploy import RETIRED_MC_PATH, RETIRED_MC_SHA256
    from tests import fakehost

    assert FractalMonitoringConfig.model_fields["retired_mc_absent"].default is False
    # The release the lag monitor pinned (removed in 307fa27); Echoport pins the same one today.
    assert RETIRED_MC_SHA256 == "01f866e9c5f9b87c2b09116fa5d7c06695b106242d829a8bb32990c00312e891" == MC_SHA256
    kept = _retired_mc_run(monkeypatch, enabled=False, mc=fakehost.mc_installed())
    assert kept.succeeded
    assert not any(RETIRED_MC_PATH in command for command in kept.executed_commands)
    removed = _retired_mc_run(monkeypatch, enabled=True, mc=fakehost.mc_installed())
    assert removed.succeeded, removed.error
    assert [c for c in removed.executed_commands if RETIRED_MC_PATH in c] == [f"rm -f {RETIRED_MC_PATH}"]


def test_retired_mc_absent_is_a_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    run = _retired_mc_run(monkeypatch, enabled=True, mc={})
    assert run.succeeded, run.error
    assert not any("/usr/local/bin/mc" in command for command in run.executed_commands)


@pytest.mark.parametrize("kind", ["other-binary", "symlink", "directory"])
def test_retired_mc_refuses_anything_else_at_the_path(monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    from ops_deploy.services.fractal_monitoring.deploy import RETIRED_MC_PATH
    from tests import fakehost

    mc = {
        "other-binary": fakehost.file(RETIRED_MC_PATH, "another mc build", mode="-rwxr-xr-x"),
        "symlink": fakehost.symlink(RETIRED_MC_PATH, "/opt/mc/bin/mc"),
        "directory": fakehost.directory(RETIRED_MC_PATH),
    }[kind]
    run = _retired_mc_run(monkeypatch, enabled=True, mc=mc)
    assert not run.succeeded
    assert run.executed_commands == []


def test_backup_collector_isolates_corrupt_replication_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    device = tmp_path / "drive"
    state_path = tmp_path / "history.json"
    cfg = BackupEndpointConfig(
        local_datasets=("tank/a",),
        usb_enabled=True,
        usb_device=str(device),
        usb_rotation_device_names=("a",),
        usb_protection_max_age_hours=1,
        usb_replication_status_path=str(state_path),
        cache_json_path=str(tmp_path / "cache.json"),
    )
    collector = ModuleType("backup_collector")
    monkeypatch.syspath_prepend(str(FILES))
    exec(render(cfg, "backup_metrics_exporter.py"), collector.__dict__)

    def run(argv: list[str], timeout: int) -> tuple[int, str, str]:
        if argv[:2] == ["zfs", "list"]:
            return 0, "tank/a@latest\t200", ""
        if argv[:2] == ["zpool", "list"]:
            return 1, "", "pool offline"
        assert "systemctl" in argv
        active = "failed" if device.exists() and "zfs-usb-replication.service" in argv else "active"
        return 0, f"LoadState=loaded\nActiveState={active}", ""

    monkeypatch.setattr(collector, "_run", run)
    success = "1970-01-01T00:15:00Z"
    history = {
        "last_present_attempt_result": [],
        "last_attempt_result": "skipped_absent",
        "devices": {"a": {"last_success_at": success}},
        "last_success_at": success,
        "usage_device_path": str(device),
        "last_known_used_ratio": 0.5,
    }

    def collect(epoch: int) -> dict[str, Any]:
        before = json.dumps(history).encode()
        state_path.write_bytes(before)
        monkeypatch.setattr(collector, "_now_epoch", lambda: epoch)
        assert collector.main() == 0
        report = json.loads(capsys.readouterr().out)
        assert report["ts"] == epoch
        assert report["summary"]["local_snapshots_ok"] is True
        assert report["snapshots"]["local"][0]["snapshot"] == "tank/a@latest"
        assert state_path.read_bytes() == before
        usb: dict[str, Any] = report["usb_replication"]
        assert usb["rotation_fresh"] is True
        assert usb["capacity_critical_ok"] is True
        return usb

    usb = collect(1000)
    assert usb["ok"] is False
    assert usb["last_present_attempt_ok"] is None
    assert usb["last_present_attempt_result"] is None
    assert usb["last_attempt_result"] == "skipped_absent"
    assert "last_present_attempt_result" in usb["state_error"]

    history["last_present_attempt_result"] = "success"
    history["last_attempt_result"] = "unexpected"
    usb = collect(1001)
    assert usb["ok"] is False
    assert usb["last_present_attempt_ok"] is True
    assert usb["last_attempt_result"] is None
    assert "last_attempt_result" in usb["state_error"]

    history["last_attempt_result"] = "skipped_absent"
    usb = collect(1002)
    assert usb["ok"] is True
    assert usb["state_error"] is None

    device.touch()
    usb = collect(1003)
    assert usb["ok"] is False
    assert usb["last_present_attempt_ok"] is False
    assert usb["last_present_attempt_source"] == "live_unit_failure"
