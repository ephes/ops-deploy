#!/usr/bin/env python3
"""Collect Tailscale login state and node-key expiry metrics."""
from __future__ import annotations

import json
import re
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Any


TAILSCALE_BIN = "/usr/bin/tailscale"
IP_BIN = "/usr/sbin/ip"
DEFAULT_ROUTE_INTERFACE = ""
REQUIRE_DEFAULT_IPV4_ROUTE = False
REQUIRE_SELF_ONLINE = False
MDSTAT_PATH = "/proc/mdstat"
REQUIRE_MDRAID_HEALTHY = False
REQUIRED_MDRAID_ARRAYS = []
SMARTCTL_BIN = "/usr/sbin/smartctl"
SYSTEMD_RUN_BIN = "/usr/bin/systemd-run"
NVME_DEVICES = []
REQUIRE_NVME_HEALTHY = False
NVME_FIELDS = (
    "critical_warning",
    "temperature",
    "available_spare",
    "available_spare_threshold",
    "percentage_used",
    "media_errors",
    "num_err_log_entries",
)
WARNING_DAYS = 3
CRITICAL_DAYS = 1
WATCHED_PEERS = []
PEER_WARNING_DAYS = 21
PEER_CRITICAL_DAYS = 3


def parse_tailscale_time(value: str | None) -> datetime | None:
    if not value or value.startswith("0001-01-01T"):
        return None
    normalized = value.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(normalized).astimezone(timezone.utc)
    except ValueError:
        return None


def peer_key_expiry(status: dict[str, Any], now: datetime) -> dict[str, dict[str, Any]]:
    """Node-key expiry of each watched peer, found by the first MagicDNS label.

    A peer that is missing from the netmap (or matched twice) is reported
    with ``present: false``; that fails only the warning rule. A peer whose
    key expiry is disabled is fine; an expired key fails both rules.
    """
    by_label: dict[str, list[dict[str, Any]]] = {}
    peers = status.get("Peer")
    for peer in (peers.values() if isinstance(peers, dict) else ()):
        if not isinstance(peer, dict):
            continue
        dns_name = peer.get("DNSName")
        label = dns_name.split(".", 1)[0].lower() if isinstance(dns_name, str) else ""
        if label:
            by_label.setdefault(label, []).append(peer)
    report: dict[str, dict[str, Any]] = {}
    for name in WATCHED_PEERS:
        matches = by_label.get(name, [])
        if len(matches) != 1:
            report[name] = {
                "present": False,
                "matches": len(matches),
                "online": None,
                "key_expiry": None,
                "days_until_key_expiry": None,
                "key_expiry_disabled": None,
                "expired": None,
                "key_expiry_warning_ok": False,
                "key_expiry_critical_ok": True,
            }
            continue
        peer = matches[0]
        key_expiry = peer.get("KeyExpiry")
        expiry_dt = parse_tailscale_time(key_expiry)
        seconds = int((expiry_dt - now).total_seconds()) if expiry_dt else None
        disabled = expiry_dt is None
        expired = bool(peer.get("Expired")) or (seconds is not None and seconds <= 0)
        report[name] = {
            "present": True,
            "matches": 1,
            "online": bool(peer.get("Online")),
            "key_expiry": key_expiry,
            "days_until_key_expiry": seconds / 86400 if seconds is not None else None,
            "key_expiry_disabled": disabled,
            "expired": expired,
            "key_expiry_warning_ok": not expired
            and (disabled or (seconds is not None and seconds > PEER_WARNING_DAYS * 86400)),
            "key_expiry_critical_ok": not expired
            and (disabled or (seconds is not None and seconds > PEER_CRITICAL_DAYS * 86400)),
        }
    return report


def run_status() -> tuple[int, dict[str, Any], str]:
    try:
        completed = subprocess.run(
            [TAILSCALE_BIN, "status", "--json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except subprocess.TimeoutExpired:
        return -1, {}, "tailscale status --json timed out after 15 seconds"
    except OSError as err:
        return -1, {}, f"tailscale status --json failed: {err}"

    try:
        payload = json.loads(completed.stdout or "{}")
    except json.JSONDecodeError:
        payload = {}
    return completed.returncode, payload, completed.stderr.strip()


def probe_default_ipv4_route() -> tuple[bool, str]:
    if not REQUIRE_DEFAULT_IPV4_ROUTE:
        return True, ""
    try:
        completed = subprocess.run(
            [IP_BIN, "-4", "route", "show", "default", "dev", DEFAULT_ROUTE_INTERFACE],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except subprocess.TimeoutExpired:
        return False, "IPv4 default-route probe timed out after 5 seconds"
    except OSError as err:
        return False, f"IPv4 default-route probe failed: {err}"

    route = completed.stdout.strip()
    if completed.returncode != 0:
        return False, completed.stderr.strip() or f"ip exited with {completed.returncode}"
    if not route:
        return False, f"no IPv4 default route on {DEFAULT_ROUTE_INTERFACE}"
    return True, route


def probe_mdraid() -> tuple[bool | None, list[dict[str, Any]], str]:
    if not REQUIRE_MDRAID_HEALTHY:
        return None, [], "mdraid health not evaluated"
    try:
        with open(MDSTAT_PATH, encoding="utf-8") as handle:
            mdstat = handle.read()
    except OSError as err:
        return False, [], f"cannot read {MDSTAT_PATH}: {err}"

    arrays: list[dict[str, Any]] = []
    lines = mdstat.splitlines()
    for index, line in enumerate(lines):
        match = re.match(
            r"^(\S+)\s*:\s+active(?:\s+\([^)]*\))?\s+(\S+)", line
        )
        if not match:
            continue
        block_lines = [line]
        for following in lines[index + 1 :]:
            if following and not following[0].isspace():
                break
            block_lines.append(following)
        status_matches = re.findall(r"\[([U_]+)\]", "\n".join(block_lines))
        status = status_matches[-1] if status_matches else ""
        level = match.group(2)
        arrays.append(
            {
                "name": match.group(1),
                "level": level,
                "status": f"[{status}]" if status else None,
                "healthy": "_" not in status if status else level in {"raid0", "linear"},
            }
        )

    if not arrays:
        return False, [], f"no active mdraid arrays found in {MDSTAT_PATH}"
    active_names = {array["name"] for array in arrays}
    missing = sorted(set(REQUIRED_MDRAID_ARRAYS) - active_names)
    unhealthy = [array["name"] for array in arrays if not array["healthy"]]
    problems = []
    if missing:
        problems.append("missing mdraid arrays: " + ", ".join(missing))
    if unhealthy:
        problems.append("degraded mdraid arrays: " + ", ".join(unhealthy))
    if problems:
        return False, arrays, "; ".join(problems)
    return True, arrays, ""


NVME_DEADLINE_SECONDS = 25  # for all controllers together; they are read in parallel


def nvme_entry(device: str) -> dict[str, Any]:
    return {"device": device, "name": device.rsplit("/", 1)[-1], "healthy": False, "error": ""}


def parse_nvme_report(entry: dict[str, Any], stdout: str, stderr: str, returncode: int) -> None:
    """Fill ``entry`` from one ``smartctl -j -H -A -d nvme`` answer."""
    try:
        report = json.loads(stdout or "{}")
    except json.JSONDecodeError:
        report = {}
    log = report.get("nvme_smart_health_information_log") if isinstance(report, dict) else None
    if not isinstance(log, dict):
        # smartctl's exit status is a bit mask; bits 0-2 mean it could not read the device.
        entry["error"] = stderr.strip()[:200] or f"no NVMe health log (smartctl exit {returncode})"
        return
    values = {key: log.get(key) for key in NVME_FIELDS}
    missing = [key for key, value in values.items() if type(value) is not int]
    if missing:
        entry["error"] = "NVMe health log lacks " + ", ".join(missing)
        return
    entry.update(values)
    entry["temperature_c"] = entry.pop("temperature")
    # Critical Warning covers spare below threshold, temperature, reliability,
    # read-only media and a failed volatile backup; media errors are counted apart.
    entry["healthy"] = values["critical_warning"] == 0 and values["media_errors"] == 0


def probe_nvme() -> tuple[bool | None, list[dict[str, Any]], str]:
    if not NVME_DEVICES:
        return None, [], "no NVMe devices configured"
    devices = [nvme_entry(device) for device in NVME_DEVICES]
    running: list[tuple[dict[str, Any], subprocess.Popen[str]]] = []
    for entry in devices:
        try:
            child = subprocess.Popen(
                [
                    # Own transient scope (own cgroup): a smartctl left in
                    # uninterruptible I/O stays out of the collector unit, whose
                    # oneshot job would otherwise wait for it on deactivation.
                    # The stable name lets systemd refuse a second reader while
                    # a stuck one still holds the scope, so they never pile up.
                    SYSTEMD_RUN_BIN,
                    "--scope",
                    "--quiet",
                    "--collect",
                    "--unit=tailscale-metrics-nvme-" + entry["name"],
                    "--description=Tailscale metrics NVMe health read " + entry["name"],
                    SMARTCTL_BIN,
                    "-j",
                    "-H",
                    "-A",
                    "-d",
                    "nvme",
                    entry["device"],
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
            )
        except OSError as err:
            entry["error"] = f"smartctl failed: {err}"
            continue
        running.append((entry, child))
    deadline = time.monotonic() + NVME_DEADLINE_SECONDS
    for entry, child in running:
        try:
            # Half a second at least to collect an answer that is already there
            # (at most 4 s more for eight controllers past the deadline).
            stdout, stderr = child.communicate(timeout=max(0.5, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            # A controller stuck in an admin command can leave smartctl in
            # uninterruptible I/O: kill it, but never wait for it to exit, so
            # the report (with this disk unhealthy) is still written.
            child.kill()
            entry["error"] = f"smartctl did not answer within {NVME_DEADLINE_SECONDS} seconds"
            continue
        parse_nvme_report(entry, stdout, stderr, child.returncode)
    problems = []
    for entry in devices:
        if entry["error"]:
            problems.append(f"{entry['name']}: {entry['error']}")
        elif not entry["healthy"]:
            problems.append(
                f"{entry['name']}: critical_warning={entry['critical_warning']} media_errors={entry['media_errors']}"
            )
    return not problems, devices, "; ".join(problems)


def main() -> int:
    now = datetime.now(timezone.utc)
    status_rc, status, stderr = run_status()
    default_ipv4_route_present, default_ipv4_route_detail = probe_default_ipv4_route()
    mdraid_healthy, mdraid_arrays, mdraid_detail = probe_mdraid()
    nvme_healthy, nvme_devices, nvme_detail = probe_nvme()
    self_node = status.get("Self") or {}
    key_expiry = self_node.get("KeyExpiry")
    key_expiry_dt = parse_tailscale_time(key_expiry)
    key_expiry_epoch = int(key_expiry_dt.timestamp()) if key_expiry_dt else None
    seconds_until_key_expiry = (
        int((key_expiry_dt - now).total_seconds()) if key_expiry_dt else None
    )
    days_until_key_expiry = (
        seconds_until_key_expiry / 86400 if seconds_until_key_expiry is not None else None
    )

    backend_state = status.get("BackendState", "unknown")
    key_expiry_disabled = key_expiry_dt is None and backend_state == "Running"
    expired = bool(self_node.get("Expired")) or (
        seconds_until_key_expiry is not None and seconds_until_key_expiry <= 0
    )
    warning_seconds = WARNING_DAYS * 86400
    critical_seconds = CRITICAL_DAYS * 86400
    key_expiry_warning_ok = key_expiry_disabled or (
        seconds_until_key_expiry is not None and seconds_until_key_expiry > warning_seconds
    )
    key_expiry_critical_ok = key_expiry_disabled or (
        seconds_until_key_expiry is not None and seconds_until_key_expiry > critical_seconds
    )
    backend_running = backend_state == "Running"
    self_online = bool(self_node.get("Online"))
    peers = peer_key_expiry(status, now)

    payload: dict[str, Any] = {
        "hostname": socket.gethostname(),
        "timestamp": now.isoformat(),
        "timestamp_epoch": int(now.timestamp()),
        "tailscale": {
            "status_rc": status_rc,
            "status_stderr": stderr,
            "backend_state": backend_state,
            "have_node_key": bool(status.get("HaveNodeKey")),
            "magic_dns_suffix": status.get("MagicDNSSuffix"),
            "tailnet": (status.get("CurrentTailnet") or {}).get("Name"),
            "self": {
                "hostname": self_node.get("HostName"),
                "dns_name": self_node.get("DNSName"),
                "tailscale_ips": self_node.get("TailscaleIPs") or [],
                "online": bool(self_node.get("Online")),
                "active": bool(self_node.get("Active")),
                "in_engine": bool(self_node.get("InEngine")),
                "expired": expired,
                "key_expiry": key_expiry,
                "key_expiry_epoch": key_expiry_epoch,
                "seconds_until_key_expiry": seconds_until_key_expiry,
                "days_until_key_expiry": days_until_key_expiry,
                "key_expiry_disabled": key_expiry_disabled,
            },
            "peers_by_name": peers,
        },
        "network": {
            "default_ipv4_route_required": REQUIRE_DEFAULT_IPV4_ROUTE,
            "default_ipv4_route_interface": DEFAULT_ROUTE_INTERFACE or None,
            "default_ipv4_route_present": default_ipv4_route_present,
            "default_ipv4_route_detail": default_ipv4_route_detail,
        },
        "storage": {
            "mdraid_required": REQUIRE_MDRAID_HEALTHY,
            "mdraid_required_arrays": REQUIRED_MDRAID_ARRAYS,
            "mdraid_healthy": mdraid_healthy,
            "mdraid_detail": mdraid_detail,
            "mdraid_arrays": mdraid_arrays,
            "nvme_required": REQUIRE_NVME_HEALTHY,
            "nvme_healthy": nvme_healthy,
            "nvme_detail": nvme_detail,
            "nvme_devices": nvme_devices,
            "nvme_by_name": {entry["name"]: entry for entry in nvme_devices},
        },
        "thresholds": {
            "warning_days": WARNING_DAYS,
            "critical_days": CRITICAL_DAYS,
            "peer_warning_days": PEER_WARNING_DAYS,
            "peer_critical_days": PEER_CRITICAL_DAYS,
        },
        "summary": {
            "backend_running": backend_running,
            "self_online": self_online,
            "default_ipv4_route_present": default_ipv4_route_present,
            "mdraid_healthy": mdraid_healthy,
            "nvme_healthy": nvme_healthy,
            "key_expiry_disabled": key_expiry_disabled,
            "key_expiry_present": key_expiry_dt is not None,
            "key_expired": expired,
            "key_expiry_warning_ok": key_expiry_warning_ok,
            "key_expiry_critical_ok": key_expiry_critical_ok,
            "peer_key_expiry_warning_ok": all(p["key_expiry_warning_ok"] for p in peers.values()),
            "peer_key_expiry_critical_ok": all(p["key_expiry_critical_ok"] for p in peers.values()),
            "overall_ok": (
                backend_running
                and (self_online or not REQUIRE_SELF_ONLINE)
                and default_ipv4_route_present
                and (mdraid_healthy or not REQUIRE_MDRAID_HEALTHY)
                and (nvme_healthy or not REQUIRE_NVME_HEALTHY)
                and key_expiry_critical_ok
                and not expired
            ),
        },
    }

    print(json.dumps(payload, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
