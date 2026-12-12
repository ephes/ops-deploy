#!/usr/bin/env python3
"""Derive stable USB replication health signals from durable host-local state."""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
from typing import Any


def load_replication_state(path: str) -> tuple[dict[str, Any], str | None]:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, "state_file_missing"
    except (OSError, ValueError) as exc:
        return {}, f"state_file_invalid: {exc}"
    if not isinstance(payload, dict):
        return {}, "state_file_invalid: root is not an object"
    devices = payload.get("devices", {})
    if not isinstance(devices, dict) or not all(isinstance(entry, dict) for entry in devices.values()):
        return {}, "state_file_invalid: invalid devices history"
    return payload, None


MAX_FUTURE_SKEW_SECONDS = 60


def _success_age_hours(value: Any, now_epoch: int) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        observed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        return None
    if observed.tzinfo is None:
        return None
    age_seconds = now_epoch - observed.timestamp()
    if age_seconds < -MAX_FUTURE_SKEW_SECONDS:
        return None
    return max(0.0, age_seconds) / 3600


USB_USAGE_FIELDS = (
    "last_known_used_ratio",
    "last_known_size_bytes",
    "last_known_alloc_bytes",
    "last_known_free_bytes",
    "last_known_observed_epoch",
    "last_known_observed_iso",
)


def select_usb_usage(
    current: dict[str, Any],
    durable: dict[str, Any],
    *,
    live_observed: bool,
) -> dict[str, Any]:
    """Prefer a live sample, otherwise the newest cached/durable observation."""
    if live_observed:
        return {field: current.get(field) for field in (*USB_USAGE_FIELDS, "usage_pool_guid")}

    path = durable.get("device_path")
    name = durable.get("device_name")
    devices = durable.get("devices")
    entry = devices.get(name) if isinstance(name, str) and isinstance(devices, dict) else None
    if isinstance(entry, dict) and path and entry.get("device_path") == path:
        durable = entry
        guid = entry.get("pool_guid")
    else:
        path = durable.get("usage_device_path")
        if not path:
            durable = {}
        guid = durable.get("usage_pool_guid") or durable.get("pool_guid")
        if not guid and path and isinstance(devices, dict):
            # The drive's recorded pool still validates the exporter cache, if
            # the entries at this path (a renamed drive leaves one) agree.
            guids = {
                e.get("pool_guid")
                for e in devices.values()
                if isinstance(e, dict) and e.get("device_path") == path and isinstance(e.get("pool_guid"), str)
                and e.get("pool_guid")
            }
            guid = guids.pop() if len(guids) == 1 else None

    present = current.get("present_device_paths")
    if present and path not in present:
        durable = {}
        guid = None

    cached_matches = bool(guid and current.get("usage_pool_guid") == guid)
    source = durable
    if cached_matches and isinstance(current.get("last_known_used_ratio"), (int, float)):
        current_epoch = current.get("last_known_observed_epoch")
        durable_epoch = durable.get("last_known_observed_epoch")
        if not isinstance(durable.get("last_known_used_ratio"), (int, float)) or (
            isinstance(current_epoch, (int, float))
            and (not isinstance(durable_epoch, (int, float)) or current_epoch > durable_epoch)
        ):
            source = current

    # Name the pool the chosen sample came from, not merely the drive's pool.
    sample_guid = source.get("usage_pool_guid") if source is current else source.get("last_known_pool_guid")
    return {**{field: source.get(field) for field in USB_USAGE_FIELDS}, "usage_pool_guid": sample_guid}


def build_usb_replication_health(
    *,
    enabled: bool,
    device_present: bool | None,
    unit_ok: bool | None,
    state: dict[str, Any],
    state_error: str | None,
    selected_usage: dict[str, Any],
    warning_ratio: float,
    critical_ratio: float,
    protection_max_age_hours: float,
    now_epoch: int,
) -> dict[str, Any]:
    present_results = ("success", "failed")
    invalid_fields = [
        field for field, allowed in (
            ("last_attempt_result", (*present_results, "skipped_absent")),
            ("last_present_attempt_result", present_results),
        )
        if field in state and state[field] not in allowed
    ]
    if invalid_fields:
        state_error = "state_file_invalid: invalid " + ", ".join(invalid_fields)
    last_present_result = state.get("last_present_attempt_result")
    if device_present is True and unit_ok is False:
        # A current attached-drive failure is newer operational evidence than a
        # possibly stale durable success (for example if state persistence was
        # interrupted). Missing-drive skips cannot take this path.
        last_present_attempt_ok = False
        last_present_source = "live_unit_failure"
    elif last_present_result in present_results:
        last_present_attempt_ok: bool | None = last_present_result == "success"
        last_present_source = "durable_state"
    elif "last_present_attempt_result" not in state and device_present is True and isinstance(unit_ok, bool):
        # Migration fallback: surface an already-failed live unit before the
        # first run has written the newly introduced durable state file.
        last_present_attempt_ok = unit_ok
        last_present_source = "live_unit_fallback"
    else:
        last_present_attempt_ok = None
        last_present_source = None

    used_ratio = selected_usage.get("last_known_used_ratio")
    ratio = float(used_ratio) if isinstance(used_ratio, (int, float)) else None
    capacity_warning_ok = ratio < warning_ratio if ratio is not None else None
    capacity_critical_ok = ratio < critical_ratio if ratio is not None else None

    last_success_age_hours = _success_age_hours(state.get("last_success_at"), now_epoch)

    if protection_max_age_hours <= 0:
        protection_fresh: bool | None = None
    elif last_success_age_hours is None:
        protection_fresh = False
    else:
        protection_fresh = last_success_age_hours <= protection_max_age_hours

    issues: list[str] = []
    if enabled:
        if invalid_fields:
            issues.append("invalid_attempt_result")
        if last_present_attempt_ok is not True:
            issues.append("last_present_attempt_not_successful")
        if capacity_critical_ok is not True:
            issues.append("capacity_critical_or_unknown")
        if protection_fresh is False:
            issues.append("protection_stale_or_unknown")

    devices = state.get("devices")
    return {
        "enabled": enabled,
        "ok": not issues,
        "device_name": state.get("device_name"),
        "devices": devices if isinstance(devices, dict) else {},
        "issues": issues,
        "state_error": state_error,
        "last_attempt_at": state.get("last_attempt_at"),
        "last_attempt_result": None if "last_attempt_result" in invalid_fields else state.get("last_attempt_result"),
        "last_attempt_exit_code": state.get("last_attempt_exit_code"),
        "last_present_attempt_at": state.get("last_present_attempt_at"),
        "last_present_attempt_result": last_present_result if last_present_result in present_results else None,
        "last_present_attempt_exit_code": state.get("last_present_attempt_exit_code"),
        "last_present_attempt_ok": last_present_attempt_ok,
        "last_present_attempt_source": last_present_source,
        "last_success_at": state.get("last_success_at"),
        "last_success_age_hours": last_success_age_hours,
        "protection_max_age_hours": protection_max_age_hours,
        "protection_fresh": protection_fresh,
        "usage_pool_guid": selected_usage.get("usage_pool_guid"),
        "last_known_used_ratio": ratio,
        "last_known_size_bytes": selected_usage.get("last_known_size_bytes"),
        "last_known_alloc_bytes": selected_usage.get("last_known_alloc_bytes"),
        "last_known_free_bytes": selected_usage.get("last_known_free_bytes"),
        "last_known_observed_epoch": selected_usage.get("last_known_observed_epoch"),
        "last_known_observed_iso": selected_usage.get("last_known_observed_iso"),
        "capacity_warning_ratio": warning_ratio,
        "capacity_critical_ratio": critical_ratio,
        "capacity_warning_ok": capacity_warning_ok,
        "capacity_critical_ok": capacity_critical_ok,
    }


def build_usb_rotation_health(
    *,
    enabled: bool,
    device_names: list[str] | tuple[str, ...],
    state: dict[str, Any],
    max_age_hours: float,
    now_epoch: int,
) -> dict[str, Any]:
    """Freshness of every configured rotation drive, judged by the oldest one.

    ``usb_replication.ok`` asks whether *some* drive was replicated within
    ``max_age_hours``; with two drives rotating, the one kept away can be
    forgotten for months without that changing. ``fresh`` is false when any
    configured drive's last successful replication (``devices.<name>`` in the
    replication state) is older than ``max_age_hours`` or unknown, and
    ``None`` when the check does not apply (USB disabled, no drive names
    configured, or no max age).
    """
    raw_devices = state.get("devices")
    known = raw_devices if isinstance(raw_devices, dict) else {}
    devices: dict[str, dict[str, Any]] = {}
    for name in device_names:
        entry = known.get(name)
        last_success_at = entry.get("last_success_at") if isinstance(entry, dict) else None
        devices[name] = {
            "last_success_at": last_success_at,
            "last_success_age_hours": _success_age_hours(last_success_at, now_epoch),
        }

    oldest_device: str | None = None
    oldest_age: float | None = None
    for name, entry in devices.items():
        age = entry["last_success_age_hours"]
        if age is None:
            oldest_device, oldest_age = name, None
            break
        if oldest_age is None or age > oldest_age:
            oldest_device, oldest_age = name, age

    fresh: bool | None
    if not enabled or not devices or max_age_hours <= 0:
        fresh = None
    else:
        fresh = oldest_age is not None and oldest_age <= max_age_hours
    return {
        "devices": devices,
        "oldest_device": oldest_device,
        "oldest_success_age_hours": oldest_age,
        "max_age_hours": max_age_hours,
        "fresh": fresh,
    }
