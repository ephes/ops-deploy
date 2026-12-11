"""USB rotation freshness: the oldest configured drive decides (backup_metrics_usb_health.py)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from pydantic import ValidationError

from ops_deploy.services.fractal_monitoring.config import BackupEndpointConfig

MODULE = Path(__file__).parents[1] / "src/ops_deploy/services/fractal_monitoring/files/backup_metrics_usb_health.py"
NOW = 1_796_186_562  # 2026-12-02T04:42:42Z
HOUR = 3600


def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("backup_metrics_usb_health_under_test", MODULE)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _iso(epoch: int) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(epoch, UTC).isoformat()


def _state(**ages_hours: float | None) -> dict[str, Any]:
    devices: dict[str, Any] = {}
    for name, age in ages_hours.items():
        devices[name] = {} if age is None else {"last_success_at": _iso(NOW - int(age * HOUR))}
    return {"devices": devices, "last_success_at": _iso(NOW)}


def _rotation(state: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = dict(
        enabled=True,
        device_names=("stkt39te", "sth2tsue"),
        state=state,
        max_age_hours=1080.0,
        now_epoch=NOW,
    )
    values.update(overrides)
    result: dict[str, Any] = _module().build_usb_rotation_health(**values)
    return result


def test_both_drives_recent_is_fresh() -> None:
    result = _rotation(_state(stkt39te=300, sth2tsue=0))
    assert result["fresh"] is True
    assert result["oldest_device"] == "stkt39te"
    assert result["oldest_success_age_hours"] == 300


def test_a_forgotten_drive_is_not_fresh_although_the_other_ran_today() -> None:
    # The live state of 2026-12-02: stkt39te last succeeded 2026-10-17.
    result = _rotation(_state(stkt39te=1104, sth2tsue=0))
    assert result["fresh"] is False
    assert result["oldest_device"] == "stkt39te"
    assert result["devices"]["sth2tsue"]["last_success_age_hours"] == 0


def test_the_limit_itself_is_still_fresh() -> None:
    assert _rotation(_state(stkt39te=1080, sth2tsue=1))["fresh"] is True


@pytest.mark.parametrize("state", [_state(sth2tsue=0), _state(stkt39te=None, sth2tsue=0), {}, {"devices": []}])
def test_a_drive_without_a_recorded_success_is_not_fresh(state: dict[str, Any]) -> None:
    result = _rotation(state)
    assert result["fresh"] is False
    assert result["oldest_device"] == "stkt39te"
    assert result["oldest_success_age_hours"] is None


@pytest.mark.parametrize(
    "overrides",
    [dict(enabled=False), dict(device_names=()), dict(max_age_hours=0.0)],
)
def test_rotation_does_not_apply(overrides: dict[str, Any]) -> None:
    assert _rotation(_state(stkt39te=5000, sth2tsue=0), **overrides)["fresh"] is None


def test_rotation_never_changes_the_replication_verdict() -> None:
    module = _module()
    state = _state(stkt39te=5000, sth2tsue=0)
    state.update(last_present_attempt_result="success")
    health = module.build_usb_replication_health(
        enabled=True,
        device_present=True,
        unit_ok=True,
        state=state,
        state_error=None,
        selected_usage={"last_known_used_ratio": 0.5},
        warning_ratio=0.9,
        critical_ratio=0.95,
        protection_max_age_hours=1080.0,
        now_epoch=NOW,
    )
    assert health["ok"] is True
    assert "rotation" not in health


@pytest.mark.parametrize("names", [("a b",), ("x", "x"), ("../x",)])
def test_rotation_names_are_plain_unique_words(names: tuple[str, ...]) -> None:
    with pytest.raises(ValidationError):
        BackupEndpointConfig(usb_rotation_device_names=names)


def test_clock_rollback_requires_a_plausible_success_for_each_drive() -> None:
    state = _state(stkt39te=1, sth2tsue=0)
    assert _rotation(state)["fresh"] is True

    now = NOW - HOUR
    result = _rotation(state, now_epoch=now)
    assert result["fresh"] is False
    assert result["oldest_device"] == "sth2tsue"
    assert result["devices"]["stkt39te"]["last_success_age_hours"] == 0
    assert result["devices"]["sth2tsue"] == {"last_success_at": _iso(NOW), "last_success_age_hours": None}
    assert _rotation(state, now_epoch=now, max_age_hours=0)["fresh"] is None

    state["devices"]["sth2tsue"]["last_success_at"] = _iso(now)
    assert _rotation(state, now_epoch=now)["fresh"] is True
