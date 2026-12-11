from __future__ import annotations

from pathlib import Path

import pytest

from ops_deploy.infra.files import zfs_usb_replication_state as state_module
from ops_deploy.services.fractal_monitoring.files import backup_metrics_usb_health as health_module


def test_absent_skip_preserves_last_present_result_and_success(tmp_path: Path) -> None:
    path = tmp_path / "status.json"
    state_module.record_state(
        path,
        result="success",
        exit_code=0,
        device_path="/dev/test",
        pool="vault",
        occurred_at="2026-07-01T04:00:00+00:00",
        size_bytes=1000,
        alloc_bytes=700,
        free_bytes=300,
    )
    state = state_module.record_state(
        path,
        result="skipped_absent",
        exit_code=0,
        device_path="/dev/test",
        pool="vault",
        occurred_at="2026-07-02T04:00:00+00:00",
    )

    assert state["last_attempt_result"] == "skipped_absent"
    assert state["last_present_attempt_result"] == "success"
    assert state["last_success_at"] == "2026-07-01T04:00:00+00:00"
    assert state["last_known_used_ratio"] == 0.7
    assert state["last_known_observed_iso"] == "2026-07-01T04:00:00+00:00"


def test_failed_present_attempt_is_durable_across_later_absent_skip(tmp_path: Path) -> None:
    path = tmp_path / "status.json"
    state_module.record_state(
        path,
        result="failed",
        exit_code=2,
        device_path="/dev/test",
        pool="vault",
        occurred_at="2026-07-03T04:00:00+00:00",
    )
    state = state_module.record_state(
        path,
        result="skipped_absent",
        exit_code=0,
        device_path="/dev/test",
        pool="vault",
        occurred_at="2026-07-04T04:00:00+00:00",
    )

    assert state["last_present_attempt_result"] == "failed"
    assert state["last_present_attempt_exit_code"] == 2


def test_health_combines_attempt_capacity_and_freshness() -> None:
    health = health_module.build_usb_replication_health(
        enabled=True,
        device_present=True,
        unit_ok=False,
        state={
            "last_present_attempt_result": "failed",
            "last_present_attempt_at": "2026-07-12T04:24:17+00:00",
            "last_success_at": "2026-06-25T04:42:30+00:00",
        },
        state_error=None,
        selected_usage={"last_known_used_ratio": 0.9923},
        warning_ratio=0.90,
        critical_ratio=0.95,
        protection_max_age_hours=1080,
        now_epoch=1783833600,
    )

    assert health["last_present_attempt_ok"] is False
    assert health["capacity_warning_ok"] is False
    assert health["capacity_critical_ok"] is False
    assert health["protection_fresh"] is True
    assert health["ok"] is False
    assert health["issues"] == [
        "last_present_attempt_not_successful",
        "capacity_critical_or_unknown",
    ]


def test_live_unit_failure_bootstraps_health_before_first_state_file() -> None:
    health = health_module.build_usb_replication_health(
        enabled=True,
        device_present=True,
        unit_ok=False,
        state={},
        state_error="state_file_missing",
        selected_usage={"last_known_used_ratio": 0.99},
        warning_ratio=0.90,
        critical_ratio=0.95,
        protection_max_age_hours=0,
        now_epoch=1783833600,
    )

    assert health["last_present_attempt_source"] == "live_unit_failure"
    assert health["last_present_attempt_ok"] is False
    assert health["ok"] is False


def test_live_attached_failure_overrides_stale_durable_success() -> None:
    health = health_module.build_usb_replication_health(
        enabled=True,
        device_present=True,
        unit_ok=False,
        state={
            "last_present_attempt_result": "success",
            "last_success_at": "2026-07-12T03:00:00+00:00",
            "last_known_used_ratio": 0.80,
        },
        state_error=None,
        selected_usage={"last_known_used_ratio": 0.80},
        warning_ratio=0.90,
        critical_ratio=0.95,
        protection_max_age_hours=1080,
        now_epoch=1783833600,
    )

    assert health["last_present_attempt_source"] == "live_unit_failure"
    assert health["last_present_attempt_ok"] is False
    assert health["ok"] is False


def test_durable_capacity_sample_wins_after_pool_export() -> None:
    health = health_module.build_usb_replication_health(
        enabled=True,
        device_present=False,
        unit_ok=True,
        state={
            "last_present_attempt_result": "success",
            "last_success_at": "2026-07-12T03:00:00+00:00",
            "last_known_used_ratio": 0.97,
            "last_known_size_bytes": 1000,
            "last_known_alloc_bytes": 970,
            "last_known_free_bytes": 30,
        },
        state_error=None,
        selected_usage={
            "last_known_used_ratio": 0.97,
            "last_known_size_bytes": 1000,
            "last_known_alloc_bytes": 970,
            "last_known_free_bytes": 30,
        },
        warning_ratio=0.90,
        critical_ratio=0.95,
        protection_max_age_hours=1080,
        now_epoch=1783833600,
    )

    assert health["last_known_used_ratio"] == 0.97
    assert health["capacity_critical_ok"] is False
    assert health["ok"] is False


def test_live_capacity_sample_wins_even_over_newer_durable_state() -> None:
    live = {"usage_pool_guid": "111", "last_known_used_ratio": 0.97, "last_known_observed_epoch": 100}
    durable = {
        "device_path": "/dev/a",
        "usage_device_path": "/dev/a",
        "pool_guid": "111",
        "last_known_used_ratio": 0.80,
        "last_known_observed_epoch": 200,
    }

    assert health_module.select_usb_usage(live, durable, live_observed=True)["last_known_used_ratio"] == 0.97
    assert health_module.select_usb_usage(live, durable, live_observed=False)["last_known_used_ratio"] == 0.80


def test_live_capacity_sample_wins_over_older_durable_state() -> None:
    selected = health_module.select_usb_usage(
        {
            "usage_pool_guid": "111",
            "last_known_used_ratio": 0.97,
            "last_known_size_bytes": 1000,
            "last_known_alloc_bytes": 970,
            "last_known_free_bytes": 30,
            "last_known_observed_epoch": 200,
            "last_known_observed_iso": "live",
        },
        {
            "device_path": "/dev/a",
            "usage_device_path": "/dev/a",
            "pool_guid": "111",
            "last_known_used_ratio": 0.80,
            "last_known_size_bytes": 1000,
            "last_known_alloc_bytes": 800,
            "last_known_free_bytes": 200,
            "last_known_observed_epoch": 100,
            "last_known_observed_iso": "durable",
        },
        live_observed=True,
    )
    health = health_module.build_usb_replication_health(
        enabled=True,
        device_present=True,
        unit_ok=True,
        state={"last_present_attempt_result": "success"},
        state_error=None,
        selected_usage=selected,
        warning_ratio=0.90,
        critical_ratio=0.95,
        protection_max_age_hours=0,
        now_epoch=300,
    )

    assert {field: health[field] for field in health_module.USB_USAGE_FIELDS} == {
        "last_known_used_ratio": 0.97,
        "last_known_size_bytes": 1000,
        "last_known_alloc_bytes": 970,
        "last_known_free_bytes": 30,
        "last_known_observed_epoch": 200,
        "last_known_observed_iso": "live",
    }


def test_newer_durable_capacity_wins_over_exporter_cache() -> None:
    selected = health_module.select_usb_usage(
        {
            "usage_pool_guid": "111",
            "last_known_used_ratio": 0.70,
            "last_known_size_bytes": 1000,
            "last_known_alloc_bytes": 700,
            "last_known_free_bytes": 300,
            "last_known_observed_epoch": 100,
            "last_known_observed_iso": "cache",
        },
        {
            "device_path": "/dev/a",
            "usage_device_path": "/dev/a",
            "pool_guid": "111",
            "last_known_used_ratio": 0.97,
            "last_known_size_bytes": 1000,
            "last_known_alloc_bytes": 970,
            "last_known_free_bytes": 30,
            "last_known_observed_epoch": 200,
            "last_known_observed_iso": "durable",
        },
        live_observed=False,
    )
    health = health_module.build_usb_replication_health(
        enabled=True,
        device_present=False,
        unit_ok=True,
        state={"last_present_attempt_result": "success"},
        state_error=None,
        selected_usage=selected,
        warning_ratio=0.90,
        critical_ratio=0.95,
        protection_max_age_hours=0,
        now_epoch=300,
    )

    assert {field: health[field] for field in health_module.USB_USAGE_FIELDS} == {
        "last_known_used_ratio": 0.97,
        "last_known_size_bytes": 1000,
        "last_known_alloc_bytes": 970,
        "last_known_free_bytes": 30,
        "last_known_observed_epoch": 200,
        "last_known_observed_iso": "durable",
    }


def test_disabled_usb_health_is_ok_without_state_or_capacity() -> None:
    health = health_module.build_usb_replication_health(
        enabled=False,
        device_present=None,
        unit_ok=None,
        state={},
        state_error="state_file_missing",
        selected_usage={},
        warning_ratio=0.90,
        critical_ratio=0.95,
        protection_max_age_hours=1080,
        now_epoch=1783833600,
    )

    assert health["ok"] is True
    assert health["issues"] == []


def test_rotation_state_keeps_per_drive_history_and_a_summary(tmp_path: Path) -> None:
    path = tmp_path / "status.json"
    state_module.record_state(
        path,
        result="success",
        exit_code=0,
        device_path="/dev/a",
        pool="vault",
        device_name="a",
        pool_guid="111",
        occurred_at="2026-09-26T04:00:00+00:00",
        size_bytes=1000,
        alloc_bytes=800,
        free_bytes=200,
    )
    # Drive a leaves, drive b is attached: a is recorded absent without
    # overwriting the summary, then b fails.
    state_module.record_state(
        path,
        result="skipped_absent",
        exit_code=0,
        device_path="/dev/a",
        pool="vault",
        device_name="a",
        device_only=True,
        occurred_at="2026-09-29T04:00:00+00:00",
    )
    state = state_module.record_state(
        path,
        result="failed",
        exit_code=2,
        device_path="/dev/b",
        pool="vault",
        device_name="b",
        occurred_at="2026-09-29T04:00:01+00:00",
    )

    assert all(field not in state for field in health_module.USB_USAGE_FIELDS)
    assert state["device_name"] == "b"
    assert state["device_path"] == "/dev/b"
    assert "pool_guid" not in state
    assert state["last_present_attempt_result"] == "failed"
    assert state["last_success_at"] == "2026-09-26T04:00:00+00:00"
    assert state["devices"]["a"]["last_attempt_result"] == "skipped_absent"
    assert state["devices"]["a"]["last_success_at"] == "2026-09-26T04:00:00+00:00"
    assert state["devices"]["a"]["pool_guid"] == "111"
    assert state["devices"]["a"]["last_known_used_ratio"] == 0.8
    assert state["devices"]["b"]["last_present_attempt_exit_code"] == 2
    assert "last_success_at" not in state["devices"]["b"]

    cache = {"last_known_used_ratio": 0.9, "usage_pool_guid": "111", "last_known_observed_epoch": 2_000_000_000}
    assert health_module.select_usb_usage(cache, state, live_observed=False)["last_known_used_ratio"] is None
    state = state_module.record_state(
        path, result="failed", exit_code=1, device_name="a", device_path="/dev/a", pool="vault"
    )
    assert state["last_known_used_ratio"] == 0.8
    assert health_module.select_usb_usage(cache, state, live_observed=False)["last_known_used_ratio"] == 0.9


def test_device_only_record_requires_a_drive_name(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="device_only requires device_name"):
        state_module.record_state(
            tmp_path / "status.json",
            result="skipped_absent",
            exit_code=0,
            device_path="/dev/a",
            pool="vault",
            device_only=True,
        )


def test_health_passes_through_per_drive_state() -> None:
    devices = {"a": {"last_success_at": "2026-09-26T04:00:00+00:00"}}
    health = health_module.build_usb_replication_health(
        enabled=True,
        device_present=False,
        unit_ok=True,
        state={
            "last_present_attempt_result": "success",
            "last_success_at": "2026-09-26T04:00:00+00:00",
            "device_name": "a",
            "devices": devices,
        },
        state_error=None,
        selected_usage={"last_known_used_ratio": 0.5},
        warning_ratio=0.9,
        critical_ratio=0.95,
        protection_max_age_hours=0,
        now_epoch=1_790_500_000,
    )

    assert health["ok"] is True
    assert health["device_name"] == "a"
    assert health["devices"] == devices


@pytest.mark.parametrize("data", [b"{", b"[]", b"\xff", b'{"devices":{"a":42}}'])
def test_damaged_state_survives_absence(tmp_path: Path, data: bytes) -> None:
    path = tmp_path / "status.json"
    path.write_bytes(data)
    with pytest.raises(ValueError, match=r"status\.json"):
        state_module.record_state(path, result="skipped_absent", exit_code=0, device_path="/dev/b", pool="vault")
    assert path.read_bytes() == data
    state, error = health_module.load_replication_state(str(path))
    assert error is not None
    assert error.startswith("state_file_invalid")
    assert (
        health_module.select_usb_usage({"last_known_used_ratio": 0.9}, state, live_observed=False)[
            "last_known_used_ratio"
        ]
        is None
    )


def test_old_summary_without_sample_identity_keeps_only_success(tmp_path: Path) -> None:
    path = tmp_path / "status.json"
    path.write_text('{"last_success_at":"yesterday","last_known_used_ratio":0.95,"device_path":"/dev/b"}')
    state, error = health_module.load_replication_state(str(path))
    assert error is None
    assert health_module.select_usb_usage(state, state, live_observed=False)["last_known_used_ratio"] is None
    state = state_module.record_state(path, result="skipped_absent", exit_code=0, device_path="/dev/b", pool="vault")
    assert "last_known_used_ratio" not in state
    assert state["last_success_at"] == "yesterday"


def test_all_drives_absent_preserves_attributed_capacity_and_health(tmp_path: Path) -> None:
    path = tmp_path / "status.json"
    state_module.record_state(
        path,
        result="success",
        exit_code=0,
        device_name="a",
        device_path="/dev/a",
        pool="vault",
        pool_guid="111",
        size_bytes=1000,
        alloc_bytes=700,
        free_bytes=300,
    )
    for _ in range(2):
        for name in ("a", "b"):
            state_module.record_state(
                path,
                result="skipped_absent",
                exit_code=0,
                device_name=name,
                device_path=f"/dev/{name}",
                pool="vault",
                device_only=True,
            )
        state = state_module.record_state(
            path, result="skipped_absent", exit_code=0, device_path="/dev/a,/dev/b", pool="vault"
        )
        assert state["device_path"] == "/dev/a,/dev/b"
        assert state["usage_device_path"] == "/dev/a"
        usage = health_module.select_usb_usage({}, state, live_observed=False)
        health = health_module.build_usb_replication_health(
            enabled=True,
            device_present=False,
            unit_ok=True,
            state=state,
            state_error=None,
            selected_usage=usage,
            warning_ratio=0.9,
            critical_ratio=0.95,
            protection_max_age_hours=0,
            now_epoch=0,
        )
        assert health["ok"] is True
        assert health["last_known_used_ratio"] == 0.7
        assert health["usage_pool_guid"] == "111"


@pytest.mark.parametrize("old_state", [{}, {"device_name": "a", "pool_guid": "111"}])
def test_live_capacity_identifies_imported_pool_before_writer_finishes(old_state: dict[str, str]) -> None:
    current = {"usage_pool_guid": "222", "last_known_used_ratio": 0.6}
    selected = health_module.select_usb_usage(current, old_state, live_observed=True)
    assert selected["last_known_used_ratio"] == 0.6
    assert selected["usage_pool_guid"] == "222"


def test_capacity_sample_keeps_only_the_guid_it_was_read_with(tmp_path: Path) -> None:
    path = tmp_path / "status.json"

    def record(guid: str | None, *, sample: bool) -> dict[str, object]:
        return state_module.record_state(
            path,
            result="success",
            exit_code=0,
            device_name="a",
            device_path="/dev/a",
            pool="vault",
            pool_guid=guid,
            size_bytes=1000 if sample else None,
            alloc_bytes=700 if sample else None,
            free_bytes=300 if sample else None,
        )

    record("111", sample=True)
    # A sample taken while the pool GUID could not be read is unidentified.
    state = record(None, sample=True)
    devices = state["devices"]
    assert isinstance(devices, dict)
    assert "last_known_pool_guid" not in devices["a"]
    assert "usage_pool_guid" not in state
    # A later GUID without a new sample does not adopt the older sample.
    state = record("111", sample=False)
    devices = state["devices"]
    assert isinstance(devices, dict)
    assert devices["a"]["pool_guid"] == "111"
    assert "usage_pool_guid" not in state
    usage = health_module.select_usb_usage({}, state, live_observed=False)
    assert usage["last_known_used_ratio"] == 0.7
    assert usage["usage_pool_guid"] is None


def test_all_absent_summary_validates_the_cache_with_the_drive_guid(tmp_path: Path) -> None:
    path = tmp_path / "status.json"
    state_module.record_state(
        path, result="success", exit_code=0, device_name="a", device_path="/dev/a", pool="vault", pool_guid="111"
    )
    # The sample was taken while the GUID could not be read.
    state_module.record_state(
        path,
        result="success",
        exit_code=0,
        device_name="a",
        device_path="/dev/a",
        pool="vault",
        size_bytes=1000,
        alloc_bytes=700,
        free_bytes=300,
    )
    state = state_module.record_state(
        path, result="skipped_absent", exit_code=0, device_path="/dev/a,/dev/b", pool="vault"
    )
    # A renamed drive leaves an older entry at the same path without a GUID.
    devices = state["devices"]
    assert isinstance(devices, dict)
    state["devices"] = {
        "old": {"device_path": "/dev/a"},
        "odd": {"device_path": "/dev/a", "pool_guid": ["not", "a", "guid"]},
        **devices,
    }
    cache = {"usage_pool_guid": "111", "last_known_used_ratio": 0.97, "last_known_observed_epoch": 10**12}
    usage = health_module.select_usb_usage(cache, state, live_observed=False)
    assert usage["last_known_used_ratio"] == 0.97
    assert usage["usage_pool_guid"] == "111"


@pytest.mark.parametrize(
    ("timestamp", "age", "fresh"),
    [
        ("1970-01-01T01:00:00+01:00", 1.0, True),
        ("1969-12-31T23:59:59Z", 3601 / 3600, False),
        ("1970-01-01T01:01:00Z", 0.0, True),
        ("1970-01-01T01:01:00.001Z", None, False),
        ("1970-01-01T01:00:00", None, False),
        ("invalid", None, False),
    ],
)
def test_summary_success_age_uses_the_check_clock(timestamp: str, age: float | None, fresh: bool) -> None:
    health = health_module.build_usb_replication_health(
        enabled=True,
        device_present=True,
        unit_ok=True,
        state={"last_present_attempt_result": "success", "last_success_at": timestamp},
        state_error=None,
        selected_usage={"last_known_used_ratio": 0.5},
        warning_ratio=0.9,
        critical_ratio=0.95,
        protection_max_age_hours=1,
        now_epoch=3600,
    )
    assert health["last_success_at"] == timestamp
    assert health["last_success_age_hours"] == age
    assert health["protection_fresh"] is fresh
    assert health["ok"] is fresh
    assert health["issues"] == ([] if fresh else ["protection_stale_or_unknown"])
