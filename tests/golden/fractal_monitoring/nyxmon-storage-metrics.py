#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import plistlib
import re
import subprocess
import sys
from datetime import datetime, timezone
from typing import Any

SMARTCTL_ARGS = ["smartctl", "-H", "-A"]

QUIET_HOURS_ENABLED = False
QUIET_HOURS_START = "06:00"
QUIET_HOURS_END = "22:00"
QUIET_SKIP_POOLS = json.loads(r'''[]''')
QUIET_SKIP_DISK_TYPES = json.loads(r'''["sat"]''')
QUIET_SPINDOWN_ENABLED = False
QUIET_SPINDOWN_SCRIPT = ""
QUIET_SPINDOWN_MIN_INTERVAL_SEC = 300
QUIET_SPINDOWN_STATE_FILE = "/run/nyxmon-storage-metrics-spindown.ts"
POOL_CACHE_PATH = "/var/lib/nyxmon-storage-metrics/pool-cache.json"
QUIET_CACHE_MAX_AGE_SEC = 172800
POOL_CAPACITY_THRESHOLDS = {
}
# Critical Warning byte of the NVMe SMART / Health Information log page
# (NVMe Base Specification 2.x). Bit 1 is a temperature condition, not media
# or controller damage, so it is reported separately from health_failed. Every
# other set bit, including the reserved bits 6-7, counts as a health failure.
NVME_CRITICAL_WARNING_FLAGS = {
    0: "available_spare_low",
    1: "temperature",
    2: "reliability_degraded",
    3: "read_only",
    4: "volatile_backup_failed",
    5: "pmr_read_only",
}
NVME_CRITICAL_WARNING_TEMPERATURE_MASK = 0x02
ZFS_DATASET_PROPERTIES = {
    "used": "used_bytes",
    "available": "available_bytes",
    "referenced": "referenced_bytes",
    "usedbysnapshots": "used_by_snapshots_bytes",
    "usedbydataset": "used_by_dataset_bytes",
    "usedbychildren": "used_by_children_bytes",
    "usedbyrefreservation": "used_by_refreservation_bytes",
    "quota": "quota_bytes",
    "refquota": "refquota_bytes",
    "reservation": "reservation_bytes",
    "refreservation": "refreservation_bytes",
}
TIMEMACHINE_BUNDLE_DIRS: list[str] = json.loads(
    r'''[]'''
)
TIMEMACHINE_BUNDLE_SUFFIX = ".sparsebundle"
TIMEMACHINE_INFO_PLIST = "Info.plist"
TIMEMACHINE_RESULTS_PLIST = "com.apple.TimeMachine.Results.plist"
TIMEMACHINE_HISTORY_PLIST = "com.apple.TimeMachine.SnapshotHistory.plist"
TIMEMACHINE_HISTORY_DATE_KEY = "com.apple.backupd.SnapshotCompletionDate"
TIMEMACHINE_BUNDLE_NUMERIC_KEYS = (
    "bytes_used",
    "client_bytes_available",
    "last_bytes_to_copy",
    "band_count",
    "band_size_bytes",
    "bands_bytes",
    "backup_count",
    "oldest_backup_ts",
    "newest_backup_ts",
    "newest_backup_age_days",
    "history_days",
)


def _run(argv: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(argv, check=False, capture_output=True, text=True)
    except FileNotFoundError as err:
        # Return a fake CompletedProcess with an error message
        return subprocess.CompletedProcess(
            args=argv,
            returncode=127,
            stdout="",
            stderr=f"command not found: {argv[0] if argv else 'unknown'}",
        )


def _now_ts() -> int:
    return int(datetime.now(tz=timezone.utc).timestamp())


def _parse_zpool_scan_ts(zpool_status_output: str) -> int | None:
    """Parse scrub timestamp from zpool status output.

    zpool outputs timestamps in local time (e.g., 'Sun Dec 14 07:24:50 2025'),
    so we parse without timezone and let mktime() interpret as local time.

    Handles both:
    - Completed scrubs: "scan: scrub repaired 0B in 00:00:01 ... on Sun Dec 14 07:24:50 2025"
    - In-progress or paused scrubs: "scan: scrub in progress since Sun Dec 14 07:24:50 2025"
    """
    import time

    for line in zpool_status_output.splitlines():
        line = line.strip()
        if not line.startswith("scan:"):
            continue
        match = (
            re.search(r"\bscrub (?:in progress|paused) since (.*)$", line)
            or re.search(r"\bscrub .* with .* errors on (.*)$", line)
            or re.search(r"\bscrub .* on (.*)$", line)
        )
        if not match:
            continue
        raw = match.group(1).strip()
        try:
            # Parse as naive datetime, then convert to timestamp using local timezone
            dt = datetime.strptime(raw, "%a %b %d %H:%M:%S %Y")
            # Use time.mktime to interpret as local time
            return int(time.mktime(dt.timetuple()))
        except ValueError:
            return None
    return None


def _parse_size_to_bytes(value: str) -> int | None:
    match = re.match(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([KMGTPEZ]?)(?:i?B?)?\s*$", value)
    if not match:
        return None
    number = float(match.group(1))
    suffix = match.group(2).upper()
    units = {
        "": 1,
        "K": 1024,
        "M": 1024**2,
        "G": 1024**3,
        "T": 1024**4,
        "P": 1024**5,
        "E": 1024**6,
        "Z": 1024**7,
    }
    multiplier = units.get(suffix)
    if multiplier is None:
        return None
    return int(number * multiplier)


def _parse_percent_ratio(value: str) -> float | None:
    match = re.match(r"^\s*([0-9]+(?:\.[0-9]+)?)%?\s*$", value)
    if not match:
        return None
    return float(match.group(1)) / 100.0


def _read_json_file(path: str) -> dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json_file(path: str, data: dict[str, Any]) -> bool:
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, sort_keys=True)
            f.write("\n")
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def _probe_cache_sample(probe_payload: dict[str, Any]) -> dict[str, Any]:
    cache_metadata_keys = {
        "cached",
        "cache_age_seconds",
        "cache_timestamp",
        "cache_write_error",
        "reason",
        "skipped",
    }
    return {
        key: value
        for key, value in probe_payload.items()
        if key not in cache_metadata_keys
    }


def _cached_probe_payload(
    section: str, name: str, probe_cache: dict[str, Any], now_ts: int
) -> dict[str, Any] | None:
    section_cache = probe_cache.get(section)
    if not isinstance(section_cache, dict):
        return None
    entry = section_cache.get(name)
    if not isinstance(entry, dict):
        return None
    sample = entry.get("sample")
    cache_ts = entry.get("ts")
    if not isinstance(sample, dict) or not isinstance(cache_ts, int):
        return None
    cache_age_seconds = max(0, now_ts - cache_ts)
    if cache_age_seconds > QUIET_CACHE_MAX_AGE_SEC:
        return None

    payload = dict(sample)
    payload["skipped"] = True
    payload["reason"] = "quiet_hours"
    payload["cached"] = True
    payload["cache_timestamp"] = cache_ts
    payload["cache_age_seconds"] = cache_age_seconds
    return payload


def _cached_pool_payload(name: str, pool_cache: dict[str, Any], now_ts: int) -> dict[str, Any] | None:
    payload = _cached_probe_payload("pools", name, pool_cache, now_ts)
    if payload is None:
        return None
    normalized = _unknown_pool_payload(name)
    normalized.update(payload)
    if "health_known" not in payload:
        normalized["health_known"] = isinstance(payload.get("health"), str)
    if "health_failed" not in payload:
        normalized["health_failed"] = (
            isinstance(payload.get("health"), str)
            and payload.get("health") != "ONLINE"
        )
    _apply_pool_capacity_policy(normalized, name)
    return normalized


def _unknown_pool_payload(name: str) -> dict[str, Any]:
    return {
        "name": name,
        "health": None,
        "health_known": False,
        "health_failed": False,
        "cached": False,
        "cache_timestamp": None,
        "cache_age_seconds": None,
        "size": None,
        "alloc": None,
        "free": None,
        "cap": None,
        "size_bytes": None,
        "alloc_bytes": None,
        "free_bytes": None,
        "cap_ratio": None,
        "capacity_known": False,
        "capacity_warning_failed": False,
        "capacity_critical_failed": False,
        "last_scrub_ts": None,
        "last_scrub_age_days": None,
    }


def _apply_pool_capacity_policy(payload: dict[str, Any], name: str) -> None:
    thresholds = POOL_CAPACITY_THRESHOLDS.get(name)
    if not isinstance(thresholds, dict):
        return
    cap_ratio = payload.get("cap_ratio")
    free_bytes = payload.get("free_bytes")
    warning_free_bytes = thresholds.get("warning_free_bytes")
    critical_free_bytes = thresholds.get("critical_free_bytes")
    uses_free_bytes = isinstance(warning_free_bytes, int) and isinstance(
        critical_free_bytes, int
    )
    capacity_known = isinstance(cap_ratio, (int, float)) and (
        not uses_free_bytes or isinstance(free_bytes, int)
    )
    payload["capacity_known"] = capacity_known
    if not capacity_known:
        payload["capacity_warning_failed"] = False
        payload["capacity_critical_failed"] = False
        return
    payload["capacity_warning_failed"] = (
        cap_ratio >= thresholds["warning_ratio"]
        or (uses_free_bytes and free_bytes <= warning_free_bytes)
    )
    payload["capacity_critical_failed"] = (
        cap_ratio >= thresholds["critical_ratio"]
        or (uses_free_bytes and free_bytes <= critical_free_bytes)
    )


def _cached_disk_payload(
    name: str,
    device: str,
    probe_cache: dict[str, Any],
    now_ts: int,
    disk_type: str | None = None,
) -> dict[str, Any] | None:
    payload = _cached_probe_payload("disks", name, probe_cache, now_ts)
    if payload is None or payload.get("device") != device:
        return None
    normalized = _unknown_disk_payload(device, disk_type)
    normalized.update(payload)
    if "health_known" not in payload:
        normalized["health_known"] = isinstance(payload.get("ok"), bool)
    if "health_failed" not in payload:
        normalized["health_failed"] = payload.get("ok") is False
    crit = payload.get("critical_warning")
    if isinstance(crit, int) and not isinstance(crit, bool):
        # Re-derive from the raw byte so a sample cached before the temperature
        # split cannot replay a heat trip as health_failed.
        normalized.update(
            _nvme_critical_warning_fields(
                crit,
                normalized.get("temp_c"),
                normalized.get("warning_temp_c"),
                normalized.get("critical_temp_c"),
            )
        )
    return normalized


def _unknown_disk_payload(device: str, disk_type: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "device": device,
        "temp_c": None,
        "ok": None,
        "health_known": False,
        "health_failed": False,
        "cached": False,
        "cache_timestamp": None,
        "cache_age_seconds": None,
    }
    if disk_type == "nvme":
        payload.update(
            {
                "critical_warning_flags": [],
                "temperature_threshold_exceeded": False,
                "temperature_warning": False,
                "temperature_critical": False,
                "warning_temp_c": None,
                "critical_temp_c": None,
                "warning_temp_time_minutes": None,
                "critical_comp_time_minutes": None,
            }
        )
    return payload


def _cached_dataset_payload(
    name: str, dataset: str, probe_cache: dict[str, Any], now_ts: int
) -> dict[str, Any] | None:
    payload = _cached_probe_payload("datasets", name, probe_cache, now_ts)
    if payload is None or payload.get("dataset") != dataset:
        return None
    normalized = _unknown_dataset_payload(dataset)
    normalized.update(payload)
    if "metrics_known" not in payload:
        normalized["metrics_known"] = payload.get("ok") is True
    if "quota_headroom_bytes" not in payload:
        # Sample cached by an exporter that predates the derived field.
        normalized["quota_headroom_bytes"] = _quota_headroom_bytes(normalized)
    return normalized


def _disk_sample_cacheable(payload: dict[str, Any]) -> bool:
    """Cache completed evidence, including an observed failure with probe errors."""
    return not payload.get("skipped") and (
        "error" not in payload or payload.get("health_known") is True
    )


def _dataset_sample_cacheable(payload: dict[str, Any]) -> bool:
    """Cache only successfully observed dataset metrics."""
    return not payload.get("skipped") and "error" not in payload


def _unknown_dataset_payload(dataset: str) -> dict[str, Any]:
    return {
        "dataset": dataset,
        "ok": None,
        "metrics_known": False,
        "cached": False,
        "cache_timestamp": None,
        "cache_age_seconds": None,
        **{output_name: None for output_name in ZFS_DATASET_PROPERTIES.values()},
        "quota_headroom_bytes": None,
    }


def _quota_headroom_bytes(payload: dict[str, Any]) -> int | None:
    """Bytes left under `quota` (data plus snapshots and children), or None.

    `available_bytes` is the minimum of every limit (refquota, quota, pool
    free), so a dataset that sits at its refquota by design reports almost
    nothing available even when its quota still has room. This is the quota
    limit on its own. It is not clamped: a negative value means `used` already
    exceeds `quota`.
    """
    quota = payload.get("quota_bytes")
    used = payload.get("used_bytes")
    if any(isinstance(v, bool) or not isinstance(v, int) for v in (quota, used)):
        return None
    return quota - used


def _cached_timemachine_bundle_payload(
    name: str, path: str, probe_cache: dict[str, Any], now_ts: int
) -> dict[str, Any] | None:
    payload = _cached_probe_payload("timemachine_bundles", name, probe_cache, now_ts)
    if payload is None or payload.get("path") != path:
        return None
    normalized = _unknown_timemachine_bundle_payload(name, path)
    normalized.update(payload)
    if "metrics_known" not in payload:
        normalized["metrics_known"] = payload.get("ok") is True
    newest_ts = normalized.get("newest_backup_ts")
    if isinstance(newest_ts, int):
        # Age keeps advancing while the cached sample is reused.
        normalized["newest_backup_age_days"] = round((now_ts - newest_ts) / 86400, 2)
    return normalized


def _timemachine_bundle_sample_cacheable(payload: dict[str, Any]) -> bool:
    """Cache only successfully observed bundle metrics."""
    return not payload.get("skipped") and payload.get("ok") is True


def _unknown_timemachine_bundle_payload(name: str, path: str) -> dict[str, Any]:
    return {
        "name": name,
        "bundle": os.path.basename(path),
        "path": path,
        "ok": None,
        "metrics_known": False,
        "running": None,
        "cached": False,
        "cache_timestamp": None,
        "cache_age_seconds": None,
        **{key: None for key in TIMEMACHINE_BUNDLE_NUMERIC_KEYS},
    }


def _zpool_list(pools: list[str], skip_pools: set[str]) -> dict[str, dict[str, Any]]:
    if not pools:
        result = _run(["zpool", "list", "-H", "-p", "-o", "name,health,size,alloc,free,cap"])
        if result.returncode != 0:
            return {"_error": {"error": result.stderr.strip() or "zpool list failed"}}
        pools = [line.split()[0] for line in result.stdout.splitlines() if line.split()]

    now_ts = _now_ts()
    pool_cache = _read_json_file(POOL_CACHE_PATH)
    pools_cache = pool_cache.get("pools")
    if not isinstance(pools_cache, dict):
        pools_cache = {}
        pool_cache["pools"] = pools_cache
    cache_changed = False
    cache_write_error = False

    payload: dict[str, dict[str, Any]] = {}
    for name in pools:
        if name in skip_pools:
            cached_payload = _cached_pool_payload(name, pool_cache, now_ts)
            payload[name] = (
                cached_payload
                if cached_payload is not None
                else {
                    **_unknown_pool_payload(name),
                    "skipped": True,
                    "reason": "quiet_hours",
                }
            )
            continue
        result = _run(["zpool", "list", "-H", "-p", "-o", "name,health,size,alloc,free,cap", name])
        if result.returncode != 0:
            payload[name] = {
                **_unknown_pool_payload(name),
                "error": result.stderr.strip() or "zpool list failed",
            }
            continue
        parts = result.stdout.split()
        if len(parts) != 6:
            payload[name] = {
                **_unknown_pool_payload(name),
                "error": "unexpected zpool list output",
            }
            continue
        _, health, size, alloc, free, cap = parts
        payload[name] = {
            **_unknown_pool_payload(name),
            "health": health,
            "health_known": True,
            "health_failed": health != "ONLINE",
            "size": size,
            "alloc": alloc,
            "free": free,
            "cap": cap,
        }
        size_bytes = _parse_size_to_bytes(size)
        alloc_bytes = _parse_size_to_bytes(alloc)
        free_bytes = _parse_size_to_bytes(free)
        cap_ratio = (
            alloc_bytes / size_bytes
            if size_bytes is not None
            and size_bytes > 0
            and alloc_bytes is not None
            else _parse_percent_ratio(cap)
        )
        if size_bytes is not None:
            payload[name]["size_bytes"] = size_bytes
        if alloc_bytes is not None:
            payload[name]["alloc_bytes"] = alloc_bytes
        if free_bytes is not None:
            payload[name]["free_bytes"] = free_bytes
        if cap_ratio is not None:
            payload[name]["cap_ratio"] = cap_ratio
        _apply_pool_capacity_policy(payload[name], name)

        status = _run(["zpool", "status", name])
        if status.returncode == 0:
            scrub_ts = _parse_zpool_scan_ts(status.stdout)
            payload[name]["last_scrub_ts"] = scrub_ts
            payload[name]["last_scrub_age_days"] = (
                None
                if scrub_ts is None
                else round((_now_ts() - scrub_ts) / 86400, 2)
            )
        else:
            payload[name]["status_error"] = status.stderr.strip()

        payload[name]["cached"] = False
        pools_cache[name] = {"ts": now_ts, "sample": _probe_cache_sample(payload[name])}
        cache_changed = True

    if cache_changed:
        cache_write_error = not _write_json_file(POOL_CACHE_PATH, pool_cache)
    if cache_write_error:
        for pool_payload in payload.values():
            if not pool_payload.get("skipped") and "error" not in pool_payload:
                pool_payload["cache_write_error"] = True

    return payload


def _parse_hhmm(value: str) -> tuple[int, int] | None:
    try:
        parts = value.split(":")
        if len(parts) != 2:
            return None
        hour = int(parts[0])
        minute = int(parts[1])
        if hour < 0 or hour > 23 or minute < 0 or minute > 59:
            return None
        return hour, minute
    except (TypeError, ValueError):
        return None


def _in_quiet_hours() -> bool:
    if not QUIET_HOURS_ENABLED:
        return False
    start = _parse_hhmm(QUIET_HOURS_START)
    end = _parse_hhmm(QUIET_HOURS_END)
    if not start or not end:
        return False
    now = datetime.now().time()
    now_min = now.hour * 60 + now.minute
    start_min = start[0] * 60 + start[1]
    end_min = end[0] * 60 + end[1]
    if start_min == end_min:
        return False
    if start_min < end_min:
        return start_min <= now_min < end_min
    return now_min >= start_min or now_min < end_min


def _read_ts(path: str) -> int | None:
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read().strip()
        if not raw:
            return None
        return int(raw)
    except (OSError, ValueError):
        return None


def _write_ts(path: str, ts: int) -> bool:
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(str(ts))
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def _run_quiet_hours_spindown(quiet_active: bool) -> dict[str, Any]:
    status: dict[str, Any] = {"enabled": QUIET_SPINDOWN_ENABLED, "attempted": False}
    if not QUIET_SPINDOWN_ENABLED:
        status["reason"] = "disabled"
        return status
    if not quiet_active:
        status["reason"] = "outside_quiet_hours"
        return status
    if not QUIET_SPINDOWN_SCRIPT:
        status["reason"] = "missing_script"
        return status
    if not os.path.isfile(QUIET_SPINDOWN_SCRIPT):
        status["reason"] = "script_not_found"
        return status
    if not os.access(QUIET_SPINDOWN_SCRIPT, os.X_OK):
        status["reason"] = "script_not_executable"
        return status

    now_ts = _now_ts()
    last_ts = _read_ts(QUIET_SPINDOWN_STATE_FILE)
    status["last_run_ts"] = last_ts
    if last_ts is not None and now_ts - last_ts < QUIET_SPINDOWN_MIN_INTERVAL_SEC:
        status["reason"] = "cooldown"
        status["next_eligible_ts"] = last_ts + QUIET_SPINDOWN_MIN_INTERVAL_SEC
        return status

    result = _run([QUIET_SPINDOWN_SCRIPT])
    status["attempted"] = True
    status["returncode"] = result.returncode
    if result.returncode != 0:
        status["reason"] = "spindown_failed"
        status["error"] = result.stderr.strip() or result.stdout.strip() or "spindown command failed"
        return status

    status["reason"] = "ok"
    status["ok"] = True
    status["run_ts"] = now_ts
    if not _write_ts(QUIET_SPINDOWN_STATE_FILE, now_ts):
        status["state_write_error"] = True
    return status


def _smartctl_health(device: str) -> dict[str, Any]:
    out = _run(SMARTCTL_ARGS + [device])
    payload = _unknown_disk_payload(device)
    health_match = re.search(
        r"^(?:SMART overall-health self-assessment test result|SMART Health Status):[ ]*"
        r"(PASSED|OK|FAILED!?|FAILING|FAILURE)",
        out.stdout,
        re.IGNORECASE | re.MULTILINE,
    )
    # smartctl bits 3-4 are current failures. Bits 5-7 describe historical
    # attribute, error-log, or self-test records and must not create a permanent
    # critical health state.
    # Negative signal return codes and conventional launcher failure codes are
    # not smartctl bitmasks. Treat them as missing evidence, never disk damage.
    bitmask_valid = (
        0 <= out.returncode <= 255 and out.returncode not in {124, 126, 127}
    )
    if not bitmask_valid:
        if health_match and health_match.group(1).upper().rstrip("!") not in {
            "PASSED",
            "OK",
        }:
            payload["ok"] = False
            payload["health_known"] = True
            payload["health_failed"] = True
            payload["smartctl_exit_status"] = out.returncode
        payload["error"] = (
            out.stderr.strip() or out.stdout.strip() or "smartctl failed"
        )
        return payload
    if re.search(r"^Device is in (?:STANDBY|SLEEP)", out.stdout, re.MULTILINE):
        # "-n standby" keeps the disk asleep: nothing was measured, nothing failed.
        payload["standby"] = True
        payload["error"] = out.stdout.strip()
        return payload
    current_failure_bits = out.returncode & 0b00011000
    historical_failure_bits = out.returncode & 0b11100000
    if current_failure_bits:
        payload["ok"] = False
        payload["health_known"] = True
        payload["health_failed"] = True
    elif health_match:
        health_status = health_match.group(1).upper().rstrip("!")
        payload["ok"] = health_status in {"PASSED", "OK"}
        payload["health_known"] = True
        payload["health_failed"] = not payload["ok"]
    elif out.returncode != 0:
        payload["error"] = out.stderr.strip() or out.stdout.strip() or "smartctl failed"
        return payload
    else:
        payload["error"] = "smartctl health status unavailable"
        return payload

    if out.returncode != 0:
        payload["smartctl_exit_status"] = out.returncode
    if historical_failure_bits:
        payload["smartctl_historical_failure_bits"] = historical_failure_bits
    temp_match = re.search(
        r"^194\s+Temperature_Celsius\s+\S+\s+\S+\s+\S+\s+\S+\s+\S+\s+\S+\s+\S+\s+(\d+)",
        out.stdout,
        re.MULTILINE,
    )
    if temp_match:
        payload["temp_c"] = int(temp_match.group(1))
    return payload


def _kelvin_to_celsius(value: Any) -> float | None:
    # NVMe reports temperatures in Kelvin; 0 means "not reported".
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return round(float(value) - 273.15, 1)


def _optional_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _nvme_critical_warning_fields(
    crit: int,
    temp_c: Any,
    warning_temp_c: Any,
    critical_temp_c: Any,
) -> dict[str, Any]:
    """Split the Critical Warning byte into health and temperature signals."""
    flags = [
        NVME_CRITICAL_WARNING_FLAGS.get(bit, f"reserved_bit_{bit}")
        for bit in range(8)
        if crit & (1 << bit)
    ]
    health_failed = (crit & ~NVME_CRITICAL_WARNING_TEMPERATURE_MASK & 0xFF) != 0
    threshold_exceeded = bool(crit & NVME_CRITICAL_WARNING_TEMPERATURE_MASK)
    temp_known = isinstance(temp_c, (int, float)) and not isinstance(temp_c, bool)

    def _reached(limit: Any) -> bool:
        return (
            temp_known
            and isinstance(limit, (int, float))
            and not isinstance(limit, bool)
            and float(temp_c) >= float(limit)
        )

    return {
        "critical_warning_flags": flags,
        "health_failed": health_failed,
        "ok": not health_failed,
        "temperature_threshold_exceeded": threshold_exceeded,
        "temperature_warning": threshold_exceeded or _reached(warning_temp_c),
        "temperature_critical": _reached(critical_temp_c),
    }


def _nvme_temperature_thresholds(device: str) -> dict[str, Any]:
    """Read the drive's own WCTEMP/CCTEMP. Missing values never fail health."""
    out = _run(["nvme", "id-ctrl", "-o", "json", device])
    if out.returncode != 0:
        return {"temperature_thresholds_error": "nvme id-ctrl failed"}
    try:
        data = json.loads(out.stdout)
    except json.JSONDecodeError:
        return {"temperature_thresholds_error": "nvme id-ctrl returned non-JSON output"}
    if not isinstance(data, dict):
        return {"temperature_thresholds_error": "nvme id-ctrl returned non-object JSON"}
    return {
        "warning_temp_c": _kelvin_to_celsius(data.get("wctemp")),
        "critical_temp_c": _kelvin_to_celsius(data.get("cctemp")),
    }


def _nvme_smart(device: str) -> dict[str, Any]:
    out = _run(["nvme", "smart-log", "-o", "json", device])
    payload = _unknown_disk_payload(device, "nvme")
    if out.returncode != 0:
        payload["error"] = out.stderr.strip() or out.stdout.strip() or "nvme smart-log failed"
        return payload
    try:
        data = json.loads(out.stdout)
    except json.JSONDecodeError:
        payload["error"] = "nvme smart-log returned non-JSON output"
        return payload
    if not isinstance(data, dict):
        payload["error"] = "nvme smart-log returned non-object JSON"
        return payload

    crit = int(data.get("critical_warning", 0))
    payload["health_known"] = True
    payload["temp_c"] = _kelvin_to_celsius(data.get("temperature"))
    payload["critical_warning"] = crit
    # Cumulative lifetime minutes above WCTEMP / CCTEMP, for context only.
    payload["warning_temp_time_minutes"] = _optional_int(data.get("warning_temp_time"))
    payload["critical_comp_time_minutes"] = _optional_int(data.get("critical_comp_time"))
    payload.update(_nvme_temperature_thresholds(device))
    payload.update(
        _nvme_critical_warning_fields(
            crit,
            payload["temp_c"],
            payload.get("warning_temp_c"),
            payload.get("critical_temp_c"),
        )
    )
    return payload


def _edac_status() -> dict[str, Any]:
    modules = ""
    try:
        with open("/proc/modules", "r", encoding="utf-8") as f:
            modules = f.read()
    except OSError:
        modules = ""

    edac_loaded = "amd64_edac" in modules or "edac_mce_amd" in modules
    status: dict[str, Any] = {
        "loaded": edac_loaded,
        "counters_available": False,
        "ce": None,
        "ue": None,
        "correctable_ok": True,
        "uncorrectable_ok": True,
    }

    base = "/sys/devices/system/edac/mc"
    if not os.path.isdir(base):
        return status

    ce = 0
    ue = 0
    ce_samples = 0
    ue_samples = 0
    controllers = [entry for entry in os.listdir(base) if entry.startswith("mc")]
    if not controllers:
        return status
    all_counters_available = True
    for entry in controllers:
        for counter, total in (("ce_count", "ce"), ("ue_count", "ue")):
            path = os.path.join(base, entry, counter)
            try:
                with open(path, "r", encoding="utf-8") as f:
                    val = int(f.read().strip() or "0")
                if total == "ce":
                    ce += val
                    ce_samples += 1
                else:
                    ue += val
                    ue_samples += 1
            except (OSError, ValueError):
                all_counters_available = False
    status["counters_available"] = all_counters_available
    if ce_samples:
        status["ce"] = ce
        status["correctable_ok"] = ce == 0
    if ue_samples:
        status["ue"] = ue
        status["uncorrectable_ok"] = ue == 0
    return status


def _filesystem_stats(path: str) -> dict[str, Any]:
    result = _run(
        [
            "df",
            "-B1",
            "--output=source,size,used,avail,pcent,target",
            path,
        ]
    )
    payload: dict[str, Any] = {"path": path, "ok": False}
    if result.returncode != 0:
        payload["error"] = result.stderr.strip() or result.stdout.strip() or "df failed"
        return payload

    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if len(lines) < 2:
        payload["error"] = "unexpected df output"
        return payload

    parts = lines[-1].rsplit(maxsplit=5)
    if len(parts) != 6:
        payload["error"] = "unexpected df output"
        return payload

    source, size_bytes, used_bytes, avail_bytes, percent, _target = parts
    payload["source"] = source
    try:
        payload["size_bytes"] = int(size_bytes)
        payload["used_bytes"] = int(used_bytes)
        payload["avail_bytes"] = int(avail_bytes)
    except ValueError:
        payload["error"] = "df size fields were not numeric"
        return payload

    used_ratio = _parse_percent_ratio(percent)
    if used_ratio is not None:
        payload["used_ratio"] = used_ratio
    payload["ok"] = "error" not in payload
    return payload


def _zfs_dataset_stats(dataset: str) -> dict[str, Any]:
    properties = ZFS_DATASET_PROPERTIES
    result = _run(
        [
            "zfs",
            "get",
            "-H",
            "-p",
            "-o",
            "property,value",
            ",".join(properties),
            dataset,
        ]
    )
    payload = _unknown_dataset_payload(dataset)
    if result.returncode != 0:
        payload["ok"] = False
        payload["error"] = result.stderr.strip() or result.stdout.strip() or "zfs get failed"
        return payload

    values: dict[str, str] = {}
    for line in result.stdout.splitlines():
        parts = line.split("\t", maxsplit=1)
        if len(parts) == 2:
            values[parts[0]] = parts[1]

    missing = sorted(set(properties) - set(values))
    if missing:
        payload["ok"] = False
        payload["error"] = f"missing ZFS properties: {', '.join(missing)}"
        return payload

    for property_name, output_name in properties.items():
        raw = values[property_name]
        if raw in {"none", "-"} or (
            raw == "0"
            and property_name in {"quota", "refquota", "reservation", "refreservation"}
        ):
            payload[output_name] = None
            continue
        try:
            payload[output_name] = int(raw)
        except ValueError:
            payload["ok"] = False
            payload["error"] = f"ZFS property {property_name} was not numeric: {raw}"
            return payload

    payload["quota_headroom_bytes"] = _quota_headroom_bytes(payload)
    payload["ok"] = True
    payload["metrics_known"] = True
    return payload


def _timemachine_bundle_name(bundle_basename: str) -> str:
    """Stable `timemachine_bundles_by_name` key for a sparsebundle directory.

    Strips the `.sparsebundle` suffix and replaces remaining dots so the name
    can be addressed with dotted JSONPaths such as
    `$.timemachine_bundles_by_name.<name>.ok`.
    """
    name = bundle_basename
    if name.endswith(TIMEMACHINE_BUNDLE_SUFFIX):
        name = name[: -len(TIMEMACHINE_BUNDLE_SUFFIX)]
    return name.replace(".", "_")


def _read_plist(path: str) -> dict[str, Any]:
    with open(path, "rb") as f:
        data = plistlib.load(f)
    if not isinstance(data, dict):
        raise ValueError("plist root is not a dictionary")
    return data


def _plist_int(data: dict[str, Any], key: str) -> int | None:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _plist_datetime_ts(value: Any) -> int | None:
    """Return the UTC epoch of a plist date; plistlib yields naive UTC datetimes."""
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return int(value.timestamp())


def _timemachine_bundle_stats(path: str, now_ts: int) -> dict[str, Any]:
    """Read-only probe of one Time Machine sparsebundle.

    Reads the two small Time Machine plists plus `Info.plist` and counts the
    `bands/` directory entries. It never opens a band, mounts the bundle, or
    walks the bundle tree.
    """
    name = _timemachine_bundle_name(os.path.basename(path))
    payload = _unknown_timemachine_bundle_payload(name, path)
    errors: list[str] = []

    try:
        info = _read_plist(os.path.join(path, TIMEMACHINE_INFO_PLIST))
        payload["band_size_bytes"] = _plist_int(info, "band-size")
        if payload["band_size_bytes"] is None:
            errors.append(f"{TIMEMACHINE_INFO_PLIST}: band-size missing or non-numeric")
    except Exception as err:  # noqa: BLE001 - one bad plist must not sink the payload
        errors.append(f"{TIMEMACHINE_INFO_PLIST}: {err}")

    try:
        with os.scandir(os.path.join(path, "bands")) as entries:
            payload["band_count"] = sum(1 for _ in entries)
    except OSError as err:
        errors.append(f"bands: {err}")

    if isinstance(payload["band_count"], int) and isinstance(
        payload["band_size_bytes"], int
    ):
        payload["bands_bytes"] = payload["band_count"] * payload["band_size_bytes"]

    try:
        results = _read_plist(os.path.join(path, TIMEMACHINE_RESULTS_PLIST))
        payload["bytes_used"] = _plist_int(results, "BytesUsed")
        payload["client_bytes_available"] = _plist_int(results, "BytesAvailable")
        payload["last_bytes_to_copy"] = _plist_int(results, "BytesToCopy")
        running = results.get("Running")
        payload["running"] = running if isinstance(running, bool) else None
        if payload["bytes_used"] is None:
            errors.append(f"{TIMEMACHINE_RESULTS_PLIST}: BytesUsed missing or non-numeric")
    except Exception as err:  # noqa: BLE001 - one bad plist must not sink the payload
        errors.append(f"{TIMEMACHINE_RESULTS_PLIST}: {err}")

    try:
        history = _read_plist(os.path.join(path, TIMEMACHINE_HISTORY_PLIST))
        snapshots = history.get("Snapshots")
        if not isinstance(snapshots, list):
            raise ValueError("Snapshots is not a list")
        completion_ts = sorted(
            ts
            for ts in (
                _plist_datetime_ts(item.get(TIMEMACHINE_HISTORY_DATE_KEY))
                for item in snapshots
                if isinstance(item, dict)
            )
            if ts is not None
        )
        payload["backup_count"] = len(completion_ts)
        if completion_ts:
            payload["oldest_backup_ts"] = completion_ts[0]
            payload["newest_backup_ts"] = completion_ts[-1]
            payload["newest_backup_age_days"] = round(
                (now_ts - completion_ts[-1]) / 86400, 2
            )
            payload["history_days"] = round(
                (completion_ts[-1] - completion_ts[0]) / 86400, 2
            )
        else:
            payload["history_days"] = 0.0
    except Exception as err:  # noqa: BLE001 - one bad plist must not sink the payload
        errors.append(f"{TIMEMACHINE_HISTORY_PLIST}: {err}")

    if errors:
        payload["ok"] = False
        payload["error"] = "; ".join(errors)
        return payload

    payload["ok"] = True
    payload["metrics_known"] = True
    return payload


def _scan_timemachine_bundle_dirs(dirs: list[str]) -> tuple[dict[str, Any], list[str]]:
    """List `*.sparsebundle` directories directly under each configured directory."""
    scan: dict[str, Any] = {"ok": True, "bundle_count": 0, "dirs": []}
    bundle_paths: list[str] = []
    for directory in dirs:
        entry: dict[str, Any] = {"path": directory, "ok": False, "bundle_count": 0}
        try:
            with os.scandir(directory) as entries:
                found = sorted(
                    os.path.join(directory, item.name)
                    for item in entries
                    if item.name.endswith(TIMEMACHINE_BUNDLE_SUFFIX)
                    and item.is_dir(follow_symlinks=False)
                )
        except OSError as err:
            entry["error"] = str(err)
            scan["ok"] = False
            scan["dirs"].append(entry)
            continue
        entry["ok"] = True
        entry["bundle_count"] = len(found)
        scan["bundle_count"] += len(found)
        scan["dirs"].append(entry)
        bundle_paths.extend(found)
    return scan, bundle_paths


def main() -> int:
    pools: list[str] = json.loads(r'''[]''')
    disks: list[dict[str, Any]] = json.loads(r'''[]''')
    filesystems: list[dict[str, Any]] = json.loads(r'''[]''')
    zfs_datasets: list[dict[str, Any]] = json.loads(r'''[]''')

    quiet = _in_quiet_hours()
    skip_pools = set(QUIET_SKIP_POOLS) if quiet else set()
    skip_disk_types = set(QUIET_SKIP_DISK_TYPES) if quiet else set()

    payload: dict[str, Any] = {
        "ts": _now_ts(),
        "quiet_hours": {"enabled": QUIET_HOURS_ENABLED, "active": quiet},
    }
    payload["pools"] = _zpool_list(pools, skip_pools)

    now_ts = _now_ts()
    probe_cache = _read_json_file(POOL_CACHE_PATH)
    disks_cache = probe_cache.get("disks")
    if not isinstance(disks_cache, dict):
        disks_cache = {}
        probe_cache["disks"] = disks_cache
    disk_cache_changed = False
    disk_results: list[dict[str, Any]] = []
    disks_by_name: dict[str, dict[str, Any]] = {}
    for disk in disks:
        device = disk.get("device")
        dtype = disk.get("type")
        name = disk.get("name")
        if not device:
            continue
        if quiet and dtype in skip_disk_types:
            cached_payload = (
                _cached_disk_payload(str(name), device, probe_cache, now_ts, dtype)
                if name
                else None
            )
            res = (
                cached_payload
                if cached_payload is not None
                else {
                    **_unknown_disk_payload(device, dtype),
                    "skipped": True,
                    "reason": "quiet_hours",
                }
            )
        elif dtype == "nvme":
            res = _nvme_smart(device)
        else:
            res = _smartctl_health(device)
            if res.get("standby") and name:
                # Its last sample stands while it sleeps, as long as the cache allows; after that it is unknown.
                cached_payload = _cached_disk_payload(str(name), device, probe_cache, now_ts, dtype)
                if cached_payload is not None:
                    res = {**cached_payload, "reason": "standby"}
        res["name"] = name
        res["pool"] = disk.get("pool")
        res["type"] = dtype
        disk_results.append(res)
        if name:
            disks_by_name[name] = res
            if _disk_sample_cacheable(res):
                disks_cache[name] = {"ts": now_ts, "sample": _probe_cache_sample(res)}
                disk_cache_changed = True
    payload["disks"] = disk_results
    payload["disks_by_name"] = disks_by_name

    filesystem_results: list[dict[str, Any]] = []
    filesystems_by_name: dict[str, dict[str, Any]] = {}
    for filesystem in filesystems:
        name = str(filesystem.get("name", "")).strip()
        path = str(filesystem.get("path", "")).strip()
        if not name or not path:
            continue
        result = _filesystem_stats(path)
        result["name"] = name
        filesystem_results.append(result)
        filesystems_by_name[name] = result
    payload["filesystems"] = filesystem_results
    payload["filesystems_by_name"] = filesystems_by_name

    zfs_dataset_results: list[dict[str, Any]] = []
    zfs_datasets_by_name: dict[str, dict[str, Any]] = {}
    datasets_cache = probe_cache.get("datasets")
    if not isinstance(datasets_cache, dict):
        datasets_cache = {}
        probe_cache["datasets"] = datasets_cache
    dataset_cache_changed = False
    for item in zfs_datasets:
        name = str(item.get("name", "")).strip()
        dataset = str(item.get("dataset", "")).strip()
        if not name or not dataset:
            continue
        pool_name = dataset.split("/", maxsplit=1)[0]
        if quiet and pool_name in skip_pools:
            cached_payload = _cached_dataset_payload(
                name, dataset, probe_cache, now_ts
            )
            result = (
                cached_payload
                if cached_payload is not None
                else {
                    **_unknown_dataset_payload(dataset),
                    "skipped": True,
                    "reason": "quiet_hours",
                }
            )
        else:
            result = _zfs_dataset_stats(dataset)
        result["name"] = name
        zfs_dataset_results.append(result)
        zfs_datasets_by_name[name] = result
        if _dataset_sample_cacheable(result):
            datasets_cache[name] = {"ts": now_ts, "sample": _probe_cache_sample(result)}
            dataset_cache_changed = True
    timemachine_bundle_results: list[dict[str, Any]] = []
    timemachine_bundles_by_name: dict[str, dict[str, Any]] = {}
    bundles_cache = probe_cache.get("timemachine_bundles")
    if not isinstance(bundles_cache, dict):
        bundles_cache = {}
        probe_cache["timemachine_bundles"] = bundles_cache
    bundle_cache_changed = False
    timemachine_scan, timemachine_bundle_paths = _scan_timemachine_bundle_dirs(
        TIMEMACHINE_BUNDLE_DIRS
    )
    for bundle_path in timemachine_bundle_paths:
        name = _timemachine_bundle_name(os.path.basename(bundle_path))
        # Bundles on a skipped pool follow the dataset quiet-hours rule; the
        # pool is taken from the first path component (ZFS default mountpoints).
        pool_name = bundle_path.strip("/").split("/", maxsplit=1)[0]
        if quiet and pool_name in skip_pools:
            cached_payload = _cached_timemachine_bundle_payload(
                name, bundle_path, probe_cache, now_ts
            )
            result = (
                cached_payload
                if cached_payload is not None
                else {
                    **_unknown_timemachine_bundle_payload(name, bundle_path),
                    "skipped": True,
                    "reason": "quiet_hours",
                }
            )
        else:
            result = _timemachine_bundle_stats(bundle_path, now_ts)
        if name in timemachine_bundles_by_name:
            result["ok"] = False
            result["metrics_known"] = False
            result["error"] = f"duplicate bundle name {name}"
            timemachine_scan["ok"] = False
        timemachine_bundle_results.append(result)
        timemachine_bundles_by_name[name] = result
        if _timemachine_bundle_sample_cacheable(result):
            bundles_cache[name] = {"ts": now_ts, "sample": _probe_cache_sample(result)}
            bundle_cache_changed = True
    cache_changed = disk_cache_changed or dataset_cache_changed or bundle_cache_changed
    if cache_changed and not _write_json_file(POOL_CACHE_PATH, probe_cache):
        for disk_payload in disk_results:
            if _disk_sample_cacheable(disk_payload):
                disk_payload["cache_write_error"] = True
        for dataset_payload in zfs_dataset_results:
            if _dataset_sample_cacheable(dataset_payload):
                dataset_payload["cache_write_error"] = True
        for bundle_payload in timemachine_bundle_results:
            if _timemachine_bundle_sample_cacheable(bundle_payload):
                bundle_payload["cache_write_error"] = True
    payload["zfs_datasets"] = zfs_dataset_results
    payload["zfs_datasets_by_name"] = zfs_datasets_by_name
    payload["timemachine_bundle_scan"] = timemachine_scan
    payload["timemachine_bundles"] = timemachine_bundle_results
    payload["timemachine_bundles_by_name"] = timemachine_bundles_by_name

    payload["quiet_hours"]["spindown"] = _run_quiet_hours_spindown(quiet)
    payload["ecc"] = _edac_status()

    print(json.dumps(payload, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
