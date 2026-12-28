#!/usr/bin/env python3
"""Watch the host's own systemd timers (ops-deploy ``services.timer_watch``), stdlib only, read-only.

``timer_watch.py --config FILE --state-dir DIR`` looks at every enabled or
active timer whose unit file lies in one of ``unit_dirs`` (the operator's own
units, not the distribution's) and writes ``DIR/report.json``:

- ``timers.<name>``: ``"ok"`` or what is wrong, for each timer in ``timers``.
  A monitoring rule on that path names the timer when it fails;
- ``unlisted``: ``"none"``, or name and problem of every other own timer, so a
  timer that is new on the host is watched before anybody lists it;
- ``jobs.<name>``: the same as ``timers`` for jobs that only leave a log
  (cron): the age of the last success the log showed.

A timer has a problem when

- its last run failed: at once for a job that runs every few hours or less
  often (after two hours while systemd still retries it), otherwise once it has
  been failing for two periods (30 minutes at least);
- it fires, but its service does not start, for two hours: a unit the service
  requires failed;
- it is overdue: the next run after the last one is late by a period (30
  minutes to 6 hours) on top of the timer's own random delay;
- its run takes too long: longer than the service's own time limit and a
  margin, or without one 12 periods (1 to 6 hours);
- it is enabled, but not active, or a listed timer is missing or disabled, for
  two hours;
- its unit file cannot be loaded.

``DIR/state.json`` remembers since when a timer has been failing or missing,
because systemd forgets a unit's last result at a reboot, and when a logged job
last succeeded.
"""

from __future__ import annotations

import argparse
import calendar
import json
import os
import re
import subprocess
import sys
import time
from typing import Any

HOUR = 3600
MINUTE = 60
GONE_SECONDS = 2 * HOUR
FREQUENT = 3 * HOUR
UNREADABLE = (subprocess.SubprocessError, ValueError, TypeError, OverflowError, OSError)
OK_RESULTS = ("success", "exec-condition", "")
LOG_TAIL = 512 * 1024
UNITS = {
    "us": 1e-6, "ms": 1e-3, "s": 1, "min": 60, "h": HOUR, "d": 86400, "day": 86400, "days": 86400,
    "w": 604800, "week": 604800, "weeks": 604800, "month": 2629800, "months": 2629800, "y": 31557600,
    "year": 31557600, "years": 31557600,
}  # fmt: skip
TIMER_KEYS = (
    "Id", "LoadState", "ActiveState", "SubState", "UnitFileState", "FragmentPath", "Unit", "LastTriggerUSec",
    "TimersCalendar", "TimersMonotonic", "RandomizedDelayUSec", "AccuracyUSec", "ActiveEnterTimestamp",
    "InactiveEnterTimestamp",
)  # fmt: skip
SERVICE_KEYS = (
    "Id", "ActiveState", "SubState", "Type", "Result", "TimeoutStartUSec", "InactiveExitTimestamp",
    "InactiveEnterTimestamp", "ConditionTimestamp",
)  # fmt: skip


# -- reading systemd ----------------------------------------------------------------------------


def run(argv: list[str], **env: str) -> str:
    return subprocess.run(
        argv, check=True, capture_output=True, text=True, timeout=60, env={**os.environ, "LC_ALL": "C", **env}
    ).stdout


def seconds(text: str) -> float | None:
    """``5min 7s`` as seconds; None for ``infinity`` and what is no time span."""

    total = 0.0
    parts = text.split()
    for part in parts:
        match = re.fullmatch(r"([0-9.]+)([a-z]*)", part)
        if match is None or (match[2] and match[2] not in UNITS):
            return None
        total += float(match[1]) * UNITS.get(match[2], 1)
    return total if parts else None


def epoch(text: str) -> float:
    """``@1766000000`` or ``Mon 2026-12-28 01:07:51 UTC`` as epoch seconds; 0 when it never happened."""

    if text.startswith("@"):
        return float(text[1:])
    match = re.search(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)(?:\.\d+)? UTC$", text)
    return float(calendar.timegm(time.strptime(match[1], "%Y-%m-%d %H:%M:%S"))) if match else 0.0


def show(units: list[str], keys: tuple[str, ...]) -> dict[str, dict[str, list[str]]]:
    """``systemctl show`` per unit; a key that is printed several times keeps every value."""

    if not units:
        return {}
    # TZ: some properties are printed as a date whatever --timestamp says.
    out = run(["systemctl", "show", "--timestamp=unix", "--property=" + ",".join(keys), "--", *units], TZ="UTC")
    found: dict[str, dict[str, list[str]]] = {}
    for block in out.split("\n\n"):
        values: dict[str, list[str]] = {}
        for line in block.splitlines():
            key, _, value = line.partition("=")
            values.setdefault(key, []).append(value)
        if "Id" in values:
            found[values["Id"][0]] = values
    return found


def timer_names() -> list[str]:
    """Every timer systemd wants at boot, has installed or has loaded."""

    wants = run(["systemctl", "show", "--property=Wants", "--value", "timers.target"]).split()
    listed = [
        line.split()[0]
        for verb in (["list-unit-files"], ["list-units", "--all"])
        for line in run(["systemctl", *verb, "--type=timer", "--no-legend", "--plain"]).splitlines()
        if line.split()
    ]
    return sorted({name for name in (*wants, *listed) if name.endswith(".timer") and not name.endswith("@.timer")})


def next_runs(spec: str, after: float) -> list[float]:
    """The next two times of an ``OnCalendar=`` expression after ``after`` (systemd's own arithmetic)."""

    out = run(["systemd-analyze", "calendar", "--iterations=2", f"--base-time=@{int(after)}", spec])
    # In the host's zone, and in UTC as well unless that is the host's zone.
    lines = re.findall(r"^\s*(?:Next elapse|Iter[^:]*#\d+|\(in UTC\)): (.* UTC)$", out, re.M)
    return [epoch(line) for line in lines][:2]


# -- judging one timer --------------------------------------------------------------------------


def first(values: dict[str, list[str]], key: str) -> str:
    return values.get(key, [""])[0]


def span(age: float) -> str:
    return f"{age / HOUR:.0f} h" if age >= 2 * HOUR else f"{age / MINUTE:.0f} min"


def schedule(timer: dict[str, list[str]], last: float) -> tuple[float | None, float | None]:
    """When the timer is due after ``last``, and its shortest period; None without a recurring schedule."""

    due, periods = [], []
    for value in timer.get("TimersCalendar", []):
        for spec in re.findall(r"OnCalendar=(.*?) ; next_elapse=", value):
            runs = next_runs(spec, last)
            due += runs[:1]
            periods += [runs[1] - runs[0]] if len(runs) == 2 else []
    for value in timer.get("TimersMonotonic", []):
        for text in re.findall(r"OnUnit(?:Active|Inactive)USec=(.*?) ; next_elapse=", value):
            interval = seconds(text)
            if interval:
                due.append(last + interval)
                periods.append(interval)
    return min(due, default=None), min(periods, default=None)


def is_running(service: dict[str, list[str]]) -> bool:
    active, sub = first(service, "ActiveState"), first(service, "SubState")
    if sub.startswith("auto-restart"):
        return False
    return active in ("activating", "deactivating", "reloading") or (active == "active" and sub != "exited")


def runtime_limit(service: dict[str, list[str]], period: float | None, policy: dict[str, Any]) -> float:
    if policy.get("max_runtime_hours"):
        return float(policy["max_runtime_hours"]) * HOUR
    limit = seconds(first(service, "TimeoutStartUSec")) if first(service, "Type") == "oneshot" else None
    if limit:
        # systemd ends such a run itself; this only sees one that survives it.
        return limit + max(10 * MINUTE, min(limit, 2 * HOUR))
    return min(max(12 * period, HOUR), 6 * HOUR) if period else 6 * HOUR


def failure_tolerance(period: float | None, policy: dict[str, Any]) -> float:
    if policy.get("failing_hours"):
        return float(policy["failing_hours"]) * HOUR
    return max(2 * period, 30 * MINUTE) if period and period <= FREQUENT else 0.0


def judge(
    timer: dict[str, list[str]],
    service: dict[str, list[str]],
    policy: dict[str, Any],
    record: dict[str, Any],
    now: float,
    boot: float,
) -> tuple[str, dict[str, Any]]:
    """``"ok"`` or the problem, and what to remember about the timer."""

    started = epoch(first(service, "InactiveExitTimestamp"))
    ended = epoch(first(service, "InactiveEnterTimestamp"))
    activated = epoch(first(timer, "ActiveEnterTimestamp"))
    # systemd checks the conditions right before every start, met or not. The end counts
    # because a timer that fires during a run started by hand joins that run.
    attempted = max(started, ended, epoch(first(service, "ConditionTimestamp")))
    triggered = epoch(first(timer, "LastTriggerUSec"))
    running = is_running(service)
    # The end of the last run counts too: a timer skips what came due while its service was running.
    last = max(triggered, activated, ended)
    due, period = schedule(timer, last)

    keep: dict[str, Any] = {}
    if not running and (first(service, "ActiveState") == "failed" or first(service, "Result") not in OK_RESULTS):
        # A service that could not even be spawned has no start or end time.
        keep = {"failing_since": record.get("failing_since") or (ended if ended >= started else 0) or now, "result": first(service, "Result")}
    elif running or not started:
        # Nothing new: systemd has no finished run since the boot, or none yet.
        keep = {key: record[key] for key in ("failing_since", "result") if key in record}
    # A persistent timer's stamp file supplies a trigger from before its activation (a boot, an
    # install without a run yet): that one says nothing about the service.
    if not running and triggered > max(activated, attempted + MINUTE):
        keep["blocked_since"] = record.get("blocked_since") or triggered

    if first(timer, "ActiveState") != "active":
        down = now - (epoch(first(timer, "InactiveEnterTimestamp")) or boot)
        if down >= GONE_SECONDS:
            return f"timer enabled but not active for {span(down)}", keep
        return "ok", keep
    if running and now - started > runtime_limit(service, period, policy):
        return f"running for {span(now - started)}", keep
    if "blocked_since" in keep and now - keep["blocked_since"] >= GONE_SECONDS:
        return f"service does not start for {span(now - keep['blocked_since'])}", keep
    tolerance = failure_tolerance(period, policy)
    if running or first(service, "SubState").startswith("auto-restart"):
        tolerance = max(tolerance, GONE_SECONDS)  # the retry may still succeed
    if "failing_since" in keep and now - keep["failing_since"] >= tolerance:
        return f"failing for {span(now - keep['failing_since'])} ({keep.get('result') or 'failed'})", keep
    if due is not None and period is not None and not running:
        slack = sum(seconds(first(timer, key)) or 0 for key in ("RandomizedDelayUSec", "AccuracyUSec"))
        if now > due + slack + min(max(period, 30 * MINUTE), 6 * HOUR):
            return f"overdue for {span(now - due)}", keep
    return "ok", keep


# -- jobs that only leave a log -----------------------------------------------------------------


def tail(path: str) -> tuple[list[str], float]:
    try:
        with open(path, "rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            handle.seek(max(0, size - LOG_TAIL))
            lines = handle.read().decode(errors="replace").splitlines()
            return lines, os.fstat(handle.fileno()).st_mtime
    except OSError:
        return [], 0.0


def last_success(job: dict[str, Any]) -> float:
    """When the log says the job last succeeded; 0 when it does not say.

    ``success`` with a group ``time`` (ISO 8601) dates itself; without one the
    log's last line must match and the file's own time counts. The rotated
    ``<log>.1`` is read when the log itself says nothing yet.
    """

    pattern = re.compile(job["success"])
    last = 0.0
    for path in (job["log"], job["log"] + ".1"):
        lines, changed = tail(path)
        lines = [line for line in lines if line.strip()]
        if "time" in pattern.groupindex:
            for match in filter(None, map(pattern.search, lines)):
                last = max(last, iso(match["time"]))
        elif lines and pattern.search(lines[-1]):
            last = changed
        if last or (lines and "time" not in pattern.groupindex):
            break
    return last


def judge_job(job: dict[str, Any], record: dict[str, Any], now: float) -> tuple[str, dict[str, Any]]:
    """``"ok"`` or the problem, and what to remember: a running job's log does not show its last success."""

    last = max(last_success(job), record.get("success", 0.0))
    since = last or record.get("watched_since", now)
    keep = {"success": last} if last else {"watched_since": since}
    if now - since <= float(job["max_age_hours"]) * HOUR:
        return "ok", keep
    return f"last success {span(now - last)} ago" if last else f"no success in the log for {span(now - since)}", keep


def iso(text: str) -> float:
    from datetime import datetime

    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return 0.0


# -- the report ---------------------------------------------------------------------------------


def load(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def store(path: str, data: dict[str, Any], gid: int) -> None:
    temporary = f"{path}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(data, handle, sort_keys=True)
        os.fchown(handle.fileno(), 0 if os.geteuid() == 0 else -1, gid)
        os.fchmod(handle.fileno(), 0o640)
    os.replace(temporary, path)


def own(timer: dict[str, list[str]], unit_dirs: list[str]) -> bool:
    return (
        first(timer, "LoadState") not in ("masked", "not-found")
        and os.path.dirname(first(timer, "FragmentPath")) in unit_dirs
        and (first(timer, "UnitFileState").startswith("enabled") or first(timer, "ActiveState") == "active")
    )


def collect(config: dict[str, Any], state: dict[str, Any], now: float, boot: float) -> tuple[dict[str, Any], ...]:
    def remember(name: str) -> dict[str, Any]:
        record = state.get(name)
        return record if isinstance(record, dict) else {}

    policies = config["timers"]
    shown = show(timer_names(), TIMER_KEYS)
    timers = {
        name.removesuffix(".timer"): values for name, values in shown.items() if own(values, config["unit_dirs"])
    }
    services = show(sorted({first(values, "Unit") for values in timers.values()} - {""}), SERVICE_KEYS)
    remembered: dict[str, Any] = {}
    found: dict[str, str] = {}
    for name, timer in timers.items():
        if first(timer, "LoadState") != "loaded":
            found[name] = f"unit file cannot be loaded ({first(timer, 'LoadState')})"
            continue
        service = services.get(first(timer, "Unit"), {})
        record = remember(name)
        try:
            found[name], keep = judge(timer, service, policies.get(name, {}), record, now, boot)
        except UNREADABLE as error:
            # One timer that cannot be judged must not hide the others.
            found[name], keep = f"unreadable ({type(error).__name__})", record
        if keep:
            remembered[name] = keep
    for name in sorted(set(policies) - set(timers)):
        since = remember(name).get("missing_since") or now
        remembered[name] = {"missing_since": since}
        gone = now - since >= GONE_SECONDS
        found[name] = f"not installed or disabled for {span(now - since)}" if gone else "ok"
    jobs: dict[str, str] = {}
    for name, job in config["jobs"].items():
        key = f"job {name}"  # no timer's name: it has a space
        try:
            jobs[name], remembered[key] = judge_job(job, remember(key), now)
        except UNREADABLE as error:
            jobs[name], remembered[key] = f"unreadable ({type(error).__name__})", remember(key)
    unlisted = {name: text for name, text in found.items() if name not in policies}
    report = {
        "generated_at": int(now),
        "watched": len(timers),
        "timers": {name: found[name] for name in policies},
        "unlisted": "; ".join(f"{n}: {t}" for n, t in sorted(unlisted.items()) if t != "ok") or "none",
        "unlisted_names": sorted(unlisted),
        "jobs": jobs,
    }
    return report, remembered


def boot_time() -> float:
    with open("/proc/stat", encoding="ascii") as handle:
        return float(next(line.split()[1] for line in handle if line.startswith("btime ")))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--state-dir", required=True)
    args = parser.parse_args()
    with open(args.config, encoding="utf-8") as handle:
        config = json.load(handle)
    state_path = os.path.join(args.state_dir, "state.json")
    report, remembered = collect(config, load(state_path), time.time(), boot_time())
    gid = os.stat(args.state_dir).st_gid
    store(state_path, remembered, gid)
    store(os.path.join(args.state_dir, "report.json"), report, gid)
    return 0


if __name__ == "__main__":
    sys.exit(main())
