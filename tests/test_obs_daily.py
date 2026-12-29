"""obs_daily: config, rendered files, evidence pack, status endpoint, hand-over point and the deploy plan."""

from __future__ import annotations

import base64
import errno
import importlib.util
import io
import json
import os
import re
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import closing, suppress
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from ops_deploy.core import ConfigValidationError
from ops_deploy.services.obs_daily import (
    ObsDailyConfig,
    YellowReport,
    deploy_obs_daily,
    render_config,
    render_pack_service,
    render_pack_timer,
    render_status_service,
)
from ops_deploy.services.obs_daily import deploy as od
from ops_deploy.testing import FakeRun, fish_unsafe, run_deploy_fake
from tests import fakehost

FILES = Path(od.__file__).parent / "files"
SENDER = FILES / "obs_daily_send.py"
NOW = 1_795_000_000.0  # 2026-11-18 11:06:40 UTC
DAY = 86400
NS = 1_000_000_000


def cfg(**changes: Any) -> ObsDailyConfig:
    return ObsDailyConfig.model_validate(
        {"sleeping_hosts": ["atlas"], "tls_hosts": ["example.org", "mail.example.org:993"], **changes}
    )


def load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, FILES / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def _ctl_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ctl, "LOCK", str(tmp_path / "ctl.lock"))
    monkeypatch.setattr(ctl, "LAUNCHD_LOCK", str(tmp_path / "launchd.lock"))
    monkeypatch.setattr(ctl, "TIMEMACHINE_LOCK", str(tmp_path / "timemachine.lock"))
    monkeypatch.setattr(ctl, "WEEKNOTES_LOGIN_LOCK", str(tmp_path / "login-weeknotes.lock"))
    monkeypatch.setattr(ctl, "OPENCLAW_LOGIN_LOCK", str(tmp_path / "login-openclaw.lock"))
    monkeypatch.setattr(ctl, "HEARTBEATS_LOCK", str(tmp_path / "heartbeats.lock"))


pack = load("obs_pack")
status_mod = load("obs_status")
ctl = load("obs_ctl")
yellow = load("obs_yellow")


# -- config ----------------------------------------------------------------------------------------


def test_defaults() -> None:
    config = cfg()

    assert (config.pack_unit, config.status_unit, config.user, str(config.site_path)) == (
        "obs-daily-pack",
        "obs-daily-status",
        "nyxmon",
        "/var/lib/obs-daily",
    )
    assert config.loki_exclude_lines == ('"syslog_identifier":"logyard-loki"',)
    assert config.status_url == "http://127.0.0.1:9123/.well-known/obs-daily"
    assert config.on_calendar == "*-*-* 06:30:00"
    assert config.openclaw_state_db == ""
    assert config.ctl_command("pack") == (
        "/usr/bin/python3 -I /usr/local/lib/obs-daily/obs_ctl.py --config /etc/obs-daily/config.json pack"
    )


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"sleeping_hosts": ["a", "a"]}, "distinct"),
        ({"non_systemd_hosts": ["studio", "studio"]}, "distinct"),
        ({"tls_hosts": ["bad host"]}, "tls_hosts"),
        ({"status_listen": "0.0.0.0:9123"}, "status_listen"),
        ({"loki_url": "http://loki.example:3100"}, "loki_url"),
        ({"backfill_days": 10, "signature_retention_days": 10}, "backfill_days"),
        ({"loki_exclude_lines": ["a\nb"]}, "loki_exclude_lines"),
        ({"lib_dir": "/var/lib/obs-daily/bin"}, "must not overlap"),
        ({"config_dir": "//etc/obs-daily"}, "single slash"),
        ({"config_dir": "/home/nyxmon/site/conf"}, "must not overlap"),
        ({"openclaw_state_db": "state.sqlite"}, "must be an absolute path"),
        ({"openclaw_state_db": "/state.sqlite"}, "below a directory"),
        ({"openclaw_state_db": "/srv/open claw/state.sqlite"}, "must be an absolute path"),
        ({"openclaw_state_db": "/srv/../state.sqlite"}, "must be an absolute path"),
        ({"openclaw_state_db": "//srv/state.sqlite"}, "must be an absolute path"),
        ({"work_app_db": "/home/work/my site/db.sqlite3"}, "work_app_db must be an absolute path"),
        ({"work_app_db": "/db.sqlite3"}, "work_app_db must be an absolute path"),
        ({"watchdog_hosts": ["studio"]}, "watchdog_hosts needs work_app_db"),
        ({"work_app_db": "/home/work/site/db.sqlite3", "watchdog_hosts": ["a", "a"]}, "distinct"),
        ({"work_app_db": "/home/work/site/db.sqlite3", "watchdog_hosts": ["bad host"]}, "watchdog_hosts"),
        (
            {
                "work_app_db": "/home/work/site/db.sqlite3",
                "watchdog_hosts": ["atlas.local"],
                "launchd_hosts": ["atlas.local"],
            },
            "launchd_hosts",
        ),
        ({"launchd_hosts": ["atlas"]}, "launchd_hosts must be listed in watchdog_hosts"),
        (
            {"work_app_db": "/home/work/site/db.sqlite3", "watchdog_hosts": [f"h{i}" for i in range(17)]},
            "watchdog_hosts",
        ),
    ],
)
def test_bad_configs_are_refused(changes: dict[str, Any], message: str) -> None:
    with pytest.raises((ConfigValidationError, ValueError), match=message):
        cfg(**changes)


def test_the_rendered_config_is_what_all_three_scripts_load(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text(render_config(cfg()))

    config = pack.load_config(str(path))

    assert config["state_dir"] == "/var/lib/obs-daily"
    assert config["influx"]["token_file"] == "/etc/obs-daily/influx-token"
    assert config["nyxmon_db"] == "/home/nyxmon/site/db.sqlite3"
    assert config["sender"] == {
        "user": "nyxmon",
        "python": "/home/nyxmon/site/.venv/bin/python",
        "script": "/usr/local/lib/obs-daily/obs_daily_send.py",
        "env_file": "/home/nyxmon/site/.env",
        "cwd": "/home/nyxmon/site",
    }
    assert {"status_listen", "loop_window_seconds", "loop_events", "cache_seconds"} <= set(config)


def test_the_units_run_as_nyxmon_read_only_except_the_state() -> None:
    service = render_pack_service(cfg()).splitlines()
    for line in (
        "Type=oneshot",
        "User=nyxmon",
        "UMask=0027",
        "ExecStart=/usr/bin/python3 -I /usr/local/lib/obs-daily/obs_pack.py --config /etc/obs-daily/config.json",
        "TimeoutStartSec=3600",
        "ProtectSystem=strict",
        "ProtectHome=read-only",
        "ReadWritePaths=/var/lib/obs-daily",
        "NoNewPrivileges=yes",
    ):
        assert line in service
    assert not any(line.startswith("Restart=") for line in service)
    timer = render_pack_timer(cfg(on_calendar="Mon *-*-* 06:00:00")).splitlines()
    assert "OnCalendar=Mon *-*-* 06:00:00" in timer
    assert "Persistent=true" in timer
    endpoint = render_status_service(cfg()).splitlines()
    assert (
        "ExecStart=/usr/bin/python3 -I /usr/local/lib/obs-daily/obs_status.py --config /etc/obs-daily/config.json"
        in endpoint
    )
    assert "ProtectSystem=strict" in endpoint
    assert not any(line.startswith("ReadWritePaths") for line in endpoint)


def test_commands_shipped_as_arguments_are_fish_safe() -> None:
    assert "\\" not in od.TOKEN_SCRIPT
    for command in (od.token_command(cfg(), "check"), od.sender_check_command(cfg()), od.status_probe_command(cfg())):
        assert not fish_unsafe(command), command
    assert od.token_command(cfg(), "check").endswith(
        "check http://127.0.0.1:8086 graphyard graphyard graphyard-influxdb /etc/obs-daily/influx-token nyxmon "
        "'obs-daily read-only /etc/obs-daily/influx-token'"
    )


# -- templates -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "template"),
    [
        (
            "Failed password for invalid user admin from 203.0.113.9 port 4242 ssh2",
            "Failed password for <id> user <id> from <ip> port # ssh#",
        ),
        ("mail for someone@example.org bounced", "mail for <email> bounced"),
        ("delivery to someone@example.org failed", "delivery to <email> failed"),
        ("login token=abc123def password: hunter2 done", "login <id> password: <redacted> done"),
        ("cannot open /srv/data/x-17.json: No such file", "cannot open <path>: No such file"),
        ("GET https://peer.example/api/v1/x?id=7 failed", "GET <url> failed"),
        ("10.0.0.1 - - [18/Nov/2026 14:09:20] Request timed out", "<ip> - - [<time>] Request timed out"),
        ("Time jumped backwards, rotating.", "Time jumped backwards, rotating."),
        (
            '{"timestamp":"2026-11-18T10:00:00Z","level":"ERROR","event":"replication_failed","bucket":"b",'
            '"object":"x/y.json","error":"Access Denied"}',
            "timestamp=<v> level=ERROR event=replication_failed bucket=b object=<v> error=Access Denied",
        ),
        (
            "level=ERROR method=GET url=https://x.example/a attempt=3 requestID=7e9ya1g msg=boom",
            "level=ERROR method=GET url=<v> attempt=<v> requestID=<v> msg=boom",
        ),
        ("worker 9f86d081884c7d659a2feaa0c55ad015 died", "worker <hex> died"),
        ("Payment from customer Erika Mustermann failed", "Payment from <id> Erika Mustermann failed"),
        ("Authorization: Bearer abc.def.ghi rejected", "Authorization: <redacted> <redacted> rejected"),
        ("api key ab12cd34ef56gh78ij90kl12 invalid", "api key <hex> invalid"),
        ("AccessDenied: Access Denied", "AccessDenied: Access Denied"),
        ('{"msg":"login failed","password":"correct horse battery"}', "msg=login <id> password=<redacted>"),
        ('password="correct horse battery" rejected', "password=<redacted> rejected"),
        ("Cookie: sid=abc; theme=dark; other=1", "Cookie: <redacted>"),
        ("api_key='correct horse battery' sent", "api_key=<v> sent"),
        ("credential=hunter2 used", "credential=<redacted> used"),
        ('password="ab\\"cd ef" rejected', "password=<redacted> rejected"),
        ("Cookie: sid=abc;\n theme=secretvalue", "Cookie: <redacted>"),
    ],
)
def test_templates_mask_what_varies_and_what_identifies(line: str, template: str) -> None:
    assert pack.mask(line) == template


def test_templates_never_carry_addresses_or_mail() -> None:
    text = pack.mask("user bob@example.org from 2001:db8::1 and 192.0.2.4:8080 at 2026-11-18T10:00:00.123Z")
    for leak in ("bob", "example.org", "2001", "192.0.2.4", "10:00"):
        assert leak not in text


# -- the pack against stub APIs --------------------------------------------------------------------


class Loki:
    """Answers by query substring; records every call."""

    def __init__(self) -> None:
        self.volume: dict[float, dict[str, dict[str, float]]] = {}  # end -> host -> service -> count
        self.problem: dict[str, list[Any]] = {}  # host -> [(epoch, raw line[, service label])]
        self.honour_limit = False
        self.restarts: dict[str, list[tuple[float, str]]] = {}
        self.untrusted: dict[str, dict[str, float]] = {}
        self.calls: list[tuple[str, dict[str, str]]] = []

    def __call__(self, path: str, params: dict[str, str]) -> Any:
        self.calls.append((path, params))
        query = params.get("query", "")
        assert (
            "!= " + json.dumps('"syslog_identifier":"logyard-loki"') in query
            or path.startswith("label")
            or ("[1h]" in query)
        )
        if path.startswith("label/host"):
            return sorted({*self.problem, *self.restarts, *(h for d in self.volume.values() for h in d)})
        host = query.split('host="')[1].split('"')[0] if 'host="' in query else None
        if path == "query" and query.startswith("sum by (host)"):
            hosts = sorted({*self.problem, *self.restarts, *(h for d in self.volume.values() for h in d)})
            return {"resultType": "vector", "result": [{"metric": {"host": h}, "value": [0, "5"]} for h in hosts]}
        if path == "query" and "[1h]" in query:
            return {"result": [{"metric": {}, "value": [0, "5"]}]}
        if path == "query":
            end = int(params["time"]) / NS
            if 'or unit = ""' in query:  # lines without a systemd unit (or not JSON at all)
                services = self.untrusted.get(host or "", {}) if end == NOW else {}
                return {"result": [{"metric": {"service": k}, "value": [0, str(c)]} for k, c in services.items()]}
            services = self.volume.get(end, {}).get(host or "", {})
            return {
                "result": [{"metric": {"service": s, "unit": s}, "value": [0, str(c)]} for s, c in services.items()]
            }
        start, end = int(params["start"]) / NS, int(params["end"]) / NS
        source = self.restarts if "Scheduled restart" in query else self.problem
        hosts = [host] if host else list(source)
        selector = query.split("}")[0]
        without = {part.split('"')[1] for part in selector.split("service!=")[1:]}
        limit = int(params.get("limit", 0)) if self.honour_limit else 0
        result = []
        for h in hosts:
            streams: dict[str, list[list[str]]] = {}
            for line in source.get(h, []):
                t, raw, service = (*line, "svc")[:3]
                if start <= t < end and service not in without:
                    streams.setdefault(service, []).append([str(int(t * NS)), raw])
            if limit:  # Loki keeps the newest ``limit`` lines across all streams
                newest = sorted((v for vs in streams.values() for v in vs), key=lambda v: -int(v[0]))[:limit]
                streams = {k: [v for v in vs if v in newest] for k, vs in streams.items()}
            result += [{"stream": {"host": h, "service": k}, "values": vs} for k, vs in streams.items()]
        return {"resultType": "streams", "result": result}


def journald(message: str, identifier: str = "app", pid: str = "77", unit: str = "app.service") -> str:
    # Compact, as Vector writes the line.
    fields = {"message": message, "syslog_identifier": identifier, "host": "h", "pid": pid, "unit": unit}
    return json.dumps(fields, separators=(",", ":"))


def pid1(message: str) -> str:
    return journald(message, "systemd", "1", "init.scope")


def context(tmp_path: Path, loki: Any, flux: Callable[[str], list[dict[str, str]]] | None = None) -> Any:
    config = json.loads(render_config(cfg(backfill_days=2)))
    config["state_dir"] = str(tmp_path)
    config["nyxmon_db"] = ""
    config["tls_hosts"] = []
    return pack.Context(config=config, now=NOW, loki=loki, flux=flux or (lambda q: []), state_dir=str(tmp_path))


def test_volume_reports_changed_appeared_and_vanished_services(tmp_path: Path) -> None:
    loki = Loki()
    for day in range(8):
        services = {"steady": 1000.0, "gone": 200.0, "loud": 1000.0}
        if day == 0:
            services = {"steady": 1000.0, "loud": 9000.0, "fresh": 40.0, "session-12": 5.0}
        loki.volume[NOW - day * DAY] = {"web": services}
    ctx = context(tmp_path, loki)

    section = pack.section_volume(ctx, ["web"])

    assert section["changed"] == [
        {"host": "web", "service": "loud", "lines_24h": 9000, "median_7d": 1000, "factor": 9.0}
    ]
    assert section["appeared"] == [{"host": "web", "service": "fresh", "lines_24h": 40}]
    assert section["vanished"] == [{"host": "web", "service": "gone", "median_7d": 200}]
    assert section["hosts"] == [{"host": "web", "lines_24h": 10045, "median_7d": 2200}]
    selector = next(p["query"] for path, p in loki.calls if path == "query" and "sum by (service)" in p["query"])
    assert 'service!~"(session|run)|(session|run-u)-?[0-9].*"' in selector


def test_volume_leaves_out_login_sessions_under_their_collapsed_label(tmp_path: Path) -> None:
    """Vector labels every ``session-<n>.scope`` line ``service="session"``; grouped by unit they
    broke Loki's limit of 500 series (packs of 26.-30.11.2026)."""

    streams = [("session", f"session-{n}.scope") for n in range(600)]
    streams += [("run", f"run-u{n}.service") for n in range(600)]
    streams += [("session-12", "session-12.scope"), ("sshd", "sshd.service")]

    class SeriesLimit(Loki):
        def __call__(self, path: str, params: dict[str, str]) -> Any:
            query = params.get("query", "")
            if path != "query" or not query.startswith("sum by (unit)"):
                return super().__call__(path, params)
            self.calls.append((path, params))
            # Loki anchors label regexes at both ends.
            skip = re.compile(query.split('service!~"')[1].split('"}')[0])
            units = [unit for service, unit in streams if not skip.fullmatch(service)]
            if len(units) > 500:
                raise RuntimeError("HTTP 400: maximum of series (500) reached for a single query")
            return {"result": [{"metric": {"unit": unit}, "value": [0, "7"]} for unit in units]}

    assert pack.volume_by_service(context(tmp_path, SeriesLimit()), "web", NOW) == {"sshd.service": 7.0}


def test_signatures_fill_the_baseline_then_report_only_new_and_surging_templates(tmp_path: Path) -> None:
    loki = Loki()
    old = [(NOW - 2 * DAY + 60 + i, journald(f"disk {i} is slow")) for i in range(3)]
    old += [(NOW - DAY - 3000, journald("cache miss for key 1 timeout"))]
    today = [(NOW - 100 - i, journald(f"disk {i} is slow")) for i in range(2)]
    today += [(NOW - 200 - i, journald(f"cache miss for key {i} timeout")) for i in range(60)]
    today += [(NOW - 300 - i, journald(f"brand new failure in worker {i}")) for i in range(4)]
    today += [(NOW - 400, journald("rare failure once"))]
    loki.problem = {"web": old + today}
    ctx = context(tmp_path, loki)

    section = pack.section_signatures(ctx, ["web"])

    assert section["baseline_days"] == 2
    assert [(e["template"], e["count"]) for e in section["new"]] == [("brand new failure in worker #", 4)]
    assert [(e["template"], e["count"]) for e in section["surging"]] == [("cache miss for <id> # timeout", 60)]
    assert "signature baseline filled from 2 earlier days" in ctx.notes[0]
    stored = json.loads((tmp_path / "signatures.json").read_text())
    assert len(stored["covered_days"]) == 3
    assert stored["schema"] == 2

    again = pack.section_signatures(context(tmp_path, loki), ["web"])

    assert [(e["template"], e["count"]) for e in again["new"]] == [("brand new failure in worker #", 4)]
    assert [(e["template"], e["count"]) for e in again["surging"]] == [("cache miss for <id> # timeout", 60)]
    assert json.loads((tmp_path / "signatures.json").read_text())["covered_days"] == stored["covered_days"]


def test_a_window_at_the_line_limit_is_split(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pack, "PROBLEM_LINES", 4)
    monkeypatch.setattr(pack, "MAX_SPLIT", 3)
    loki = Loki()
    loki.problem = {"web": [(NOW - 6 * 3600 + i * 600, journald("boom failed")) for i in range(30)]}
    ctx = context(tmp_path, loki)

    found = pack.problem_lines(ctx, "web", NOW - 6 * 3600, NOW)

    assert len(found) >= 16
    # Split down to the last level, then read without the one loud stream: nothing is skipped.
    assert len([c for c in loki.calls if c[0] == "query_range"]) > 8
    assert ctx.crowded[("web", "svc")] > 0
    assert ctx.skipped_windows == 0


def test_unit_restarts_skip_transient_units(tmp_path: Path) -> None:
    loki = Loki()
    loki.restarts = {
        "web": [(NOW - 10 - i, pid1("api.service: Scheduled restart job, restart counter is at 3.")) for i in range(3)]
        + [(NOW - 50, pid1("api.service: Start request repeated too quickly."))]
        + [(NOW - 60, pid1("run-u77.service: Failed with result 'exit-code'."))]
    }

    found = pack.section_unit_restarts(context(tmp_path, loki), ["web"])

    assert found == [{"host": "web", "unit": "api.service", "restart": 3, "gave_up": 1}]


def flux_rows(query: str) -> list[dict[str, str]]:
    def row(metric: str, value: float, when: float, **tags: str) -> dict[str, str]:
        return {"host": tags.pop("host", "web"), "metric": metric, "_value": str(value), "_time": iso(when), **tags}

    def iso(epoch: float) -> str:
        return str(pack.iso(epoch))

    if "|> last()" in query:
        return [
            row("host.load1", 2.0, NOW - 60),
            row("host.filesystem_used_ratio", 0.9, NOW - 60, mountpoint="/data"),
            row("host.filesystem_used_ratio", 0.5, NOW - 60, mountpoint="/private/tmp/x"),
            row("host.temperature_celsius", 50.0, NOW - 5 * 3600, sensor_label="cpu"),
            row("host.network_receive_bytes_total", 1.0, NOW - 9 * 3600, device="veth12"),
            row("host.load1", 1.0, NOW - 5 * 3600, host="atlas"),
            row("host.memory_used_bytes", 1.0, NOW - 60, host="new"),
        ]
    if "|> first()" in query:
        return [
            row("host.load1", 2.0, NOW - 14 * DAY),
            row("host.memory_used_bytes", 1.0, NOW - 3600, host="new"),
        ]
    if "aggregateWindow" in query:
        fn = "max" if "fn: max" in query else "mean"
        base = {"mean": 2.0, "max": 4.0}[fn]
        rows = [row("host.load1", base + 0.1 * (i % 3), NOW - (i + 2) * DAY) for i in range(10)]
        rows += [
            row("host.filesystem_used_ratio", 0.8 + 0.01 * (9 - i), NOW - (i + 2) * DAY, mountpoint="/data")
            for i in range(10)
        ]
        return rows
    if "|> mean()" in query:
        return [row("host.load1", 2.1, NOW), row("host.filesystem_used_ratio", 0.9, NOW, mountpoint="/data")]
    if "|> max()" in query:
        return [row("host.load1", 40.0, NOW)]
    raise AssertionError(query)


def test_metrics_report_deviations_silent_and_new_series_and_filling_disks(tmp_path: Path) -> None:
    section = pack.section_metrics(context(tmp_path, Loki(), flux_rows))

    assert [(d["series"], d["stat"]) for d in section["deviations"]] == [("web host.load1", "max")]
    assert section["silent"] == [
        {"host": "web", "subject": "{sensor_label=cpu}", "metrics": ["host.temperature_celsius"], "silent_hours": 5}
    ]
    assert section["appeared"] == ["new host.memory_used_bytes"]
    assert section["filesystems"] == [
        {"series": "web host.filesystem_used_ratio {mountpoint=/data}", "used": 0.9, "days_to_full": 11}
    ]


def swap_rows(swap_in_per_hour: dict[str, Callable[[int], float]]) -> Callable[[str], list[dict[str, str]]]:
    """A metric feed with a swap level that jumps and a swap-in counter per host.

    ``swap_in_per_hour[host](hours_ago)`` is the counter's increase in the hour ending then.
    """

    def row(metric: str, value: float, when: float, host: str = "web") -> dict[str, str]:
        return {"host": host, "metric": metric, "_value": str(value), "_time": pack.iso(when)}

    def rows(query: str) -> list[dict[str, str]]:
        if pack.SWAP_IN_COUNTER in query:
            assert "every: 1h" in query
            assert f"offset: {int(NOW % DAY) % 3600}s" in query
            assert "fn: max" in query
            out = []
            for host, increase in swap_in_per_hour.items():
                total = 0.0
                for hours_ago in range(16 * 24, -1, -1):
                    total = 0.0 if hours_ago == 100 else total + increase(hours_ago)  # a reboot resets the counter
                    out.append(row(pack.SWAP_IN_COUNTER, total, NOW - hours_ago * 3600, host))
            return out
        if "|> last()" in query or "|> first()" in query:
            return [row("host.memory_swap_free_bytes", 1e8, NOW - 60)]
        if "aggregateWindow" in query:
            levels = [("host.memory_swap_free_bytes", 2e9), ("host.memory_swap_total_bytes", 2e9)]
            return [row(metric, value, NOW - (i + 2) * DAY) for metric, value in levels for i in range(10)]
        if "|> mean()" in query or "|> max()" in query:
            return [row("host.memory_swap_free_bytes", 1e8, NOW), row("host.memory_swap_total_bytes", 3e10, NOW)]
        raise AssertionError(query)

    return rows


def swap_context(tmp_path: Path, feed: Callable[[str], list[dict[str, str]]], *hosts: str) -> Any:
    ctx = context(tmp_path, Loki(), feed)
    ctx.config["swap_in_hosts"] = list(hosts)
    return ctx


def test_swap_levels_are_no_deviation_but_a_rising_swap_in_rate_is(tmp_path: Path) -> None:
    floor = pack.SWAP_IN_FLOOR * 3600
    feed = swap_rows(
        {
            # Never swapped in, now one busy hour above the floor: news.
            "web": lambda h: 2 * floor if h == 3 else 0.0,
            # Swaps in steadily, today a little more but below the floor: noise.
            "steady": lambda h: 1000.0 if h > 24 else 5000.0,
            # Swaps in a lot, today far less: no news either.
            "busy": lambda h: 3 * floor if h > 24 else 10.0,
        }
    )
    section = pack.section_metrics(swap_context(tmp_path, feed, "web", "steady", "busy"))

    assert [(d["series"], d["stat"]) for d in section["deviations"]] == [
        ("web host.memory_swapped_in_bytes_per_second", "max")
    ]
    deviation = section["deviations"][0]
    assert deviation["last_24h"] == 2 * pack.SWAP_IN_FLOOR
    assert deviation["median_14d"] == 0


def test_a_gap_in_the_swap_in_counter_is_no_busy_hour(tmp_path: Path) -> None:
    floor = pack.SWAP_IN_FLOOR * 3600
    feed = swap_rows({"web": lambda h: 2 * floor if 3 < h < 38 else 0.0})

    def with_gap(query: str) -> list[dict[str, str]]:
        rows = feed(query)
        if pack.SWAP_IN_COUNTER not in query:
            return rows
        # The host slept for 35 hours: no points, then the counter shows the whole increase at once.
        return [r for r in rows if not NOW - 38 * 3600 < pack._epoch(r["_time"]) < NOW - 3 * 3600]

    section = pack.section_metrics(swap_context(tmp_path, with_gap, "web"))
    assert not any("swapped_in" in d["series"] for d in section["deviations"])
    assert [d["series"] for d in pack.section_metrics(swap_context(tmp_path, feed, "web"))["deviations"]] == [
        "web host.memory_swapped_in_bytes_per_second"
    ]


def test_the_swap_in_floor_is_configurable(tmp_path: Path) -> None:
    ctx = swap_context(tmp_path, swap_rows({"steady": lambda h: 1000.0 if h > 24 else 5000.0}), "steady")
    ctx.config["swap_in_floor_bytes_per_second"] = 1
    section = pack.section_metrics(ctx)
    assert [d["series"] for d in section["deviations"]] == ["steady host.memory_swapped_in_bytes_per_second"]
    assert od.ObsDailyConfig().swap_in_floor_bytes_per_second == pack.SWAP_IN_FLOOR
    assert json.loads(render_config(cfg()))["swap_in_floor_bytes_per_second"] == pack.SWAP_IN_FLOOR


def test_only_listed_swap_in_hosts_are_judged(tmp_path: Path) -> None:
    # On macOS the counter is Mach page-ins, file-backed paging included: a Mac that reads
    # many files today looks like a host swapping hard, so only listed (Linux) hosts count.
    floor = pack.SWAP_IN_FLOOR * 3600
    feed = swap_rows({"web": lambda h: 2 * floor if h == 3 else 0.0, "mac": lambda h: 20 * floor if h == 3 else 0.0})

    section = pack.section_metrics(swap_context(tmp_path, feed, "web"))
    assert [d["series"] for d in section["deviations"]] == ["web host.memory_swapped_in_bytes_per_second"]

    queries: list[str] = []

    def recorded(query: str) -> list[dict[str, str]]:
        queries.append(query)
        return feed(query)

    # Without swap_in_hosts (the default) there is no swap-in check and no counter query.
    assert od.ObsDailyConfig().swap_in_hosts == ()
    assert json.loads(render_config(cfg(swap_in_hosts=["web"])))["swap_in_hosts"] == ["web"]
    section = pack.section_metrics(context(tmp_path, Loki(), recorded))
    assert not any("swapped_in" in d["series"] for d in section["deviations"])
    assert not any(pack.SWAP_IN_COUNTER in query for query in queries)
    with pytest.raises(ValueError, match="swap_in_hosts must be distinct"):
        cfg(swap_in_hosts=["web", "web"])


def test_robust_deviation_ignores_flat_noise_but_sees_a_jump() -> None:
    z_noise, _ = pack.robust_deviation(100.4, [100.0] * 10)
    z_jump, relative = pack.robust_deviation(400.0, [100.0, 101.0, 99.0, 100.0, 102.0, 98.0, 100.0])
    assert abs(z_noise) < 1
    assert z_jump > 50
    assert relative == 3.0


def test_a_broken_section_is_an_error_not_a_crash(tmp_path: Path) -> None:
    def broken(path: str, params: dict[str, str]) -> Any:
        raise RuntimeError("unreachable: refused")

    def broken_flux(query: str) -> list[dict[str, str]]:
        raise RuntimeError("InfluxDB reported a query error")

    result = pack.build_pack(context(tmp_path, broken, broken_flux))

    assert result["logs"] == {}
    assert result["metrics"] is None
    assert any(e.startswith("log hosts: RuntimeError") for e in result["errors"])
    assert any(e.startswith("metrics: RuntimeError") for e in result["errors"])


def test_main_writes_pack_latest_and_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = json.loads(render_config(cfg()))
    config.update({"state_dir": str(tmp_path), "nyxmon_db": "", "tls_hosts": []})
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    monkeypatch.setattr(pack, "loki_client", lambda base: Loki())
    monkeypatch.setattr(pack, "flux_client", lambda *a: lambda q: [])
    (tmp_path / "packs").mkdir()
    (tmp_path / "packs/2026-01-01.json").write_text("{}")

    assert pack.main(["--config", str(path), "--now", str(NOW)]) == 0

    latest = json.loads((tmp_path / "packs/latest.json").read_text())
    assert latest["date"] == pack.day_of(NOW)
    assert (tmp_path / f"packs/{latest['date']}.json").exists()
    assert not (tmp_path / "packs/2026-01-01.json").exists()
    assert json.loads((tmp_path / "status.json").read_text())["pack_epoch"] == int(NOW)


def test_a_bad_config_exits_2(tmp_path: Path) -> None:
    (tmp_path / "c.json").write_text("{}")
    assert pack.main(["--config", str(tmp_path / "c.json")]) == 2


def test_nyxmon_section_lists_checks_whose_last_result_is_not_ok(tmp_path: Path) -> None:
    import sqlite3

    db = sqlite3.connect(tmp_path / "db.sqlite3")
    db.executescript(
        "create table service (id integer primary key, name text);"
        "create table health_check (id integer primary key, name text, service_id int, disabled bool,"
        " check_interval int default 300);"
        "create table check_result (id integer primary key, status text, health_check_id int, created_at datetime,"
        " data text);"
        "insert into service values (1, 'svc');"
        "insert into health_check (id, name, service_id, disabled) values"
        " (1, 'good', 1, 0), (2, 'bad', 1, 0), (3, 'off', 1, 1),"
        " (4, 'pending', 1, 0), (5, 'tied', 1, 0);"
        "insert into check_result (id, status, health_check_id, created_at) values"
        " (1, 'ok', 1, '2026-12-02'), (2, 'error', 1, '2026-12-01'),"
        " (3, 'error', 2, '2026-12-02'), (4, 'ok', 2, '2026-12-01'),"
        " (5, 'error', 3, '2026-12-02'),"
        " (6, 'ok', 5, '2026-12-02'), (7, 'warning', 5, '2026-12-02');"
    )
    db.commit()
    db.close()
    ctx = context(tmp_path, Loki())
    ctx.config["nyxmon_db"] = str(tmp_path / "db.sqlite3")

    assert pack.section_nyxmon(ctx) == [
        {"service": "svc", "check": "bad", "status": "error", "failing": [], "recovered": False},
        {"service": "svc", "check": "tied", "status": "warning", "failing": [], "recovered": False},
    ]


@pytest.mark.parametrize(
    ("interval", "results", "recovered"),
    [
        # Minutes before NOW and the status; one result covers its interval.
        (300, [(65, "ok"), (35, "ok"), (10, "ok"), (5, "warning")], True),
        (300, [(60, "ok"), (10, "ok"), (5, "warning")], False),
        (300, [(120, "ok"), (90, "warning"), (60, "ok"), (10, "ok"), (5, "warning")], False),
        (3600, [(120, "warning"), (60, "ok"), (5, "warning")], True),
        # An hour of ok more than a day ago is the pack before's business.
        (300, [(1600, "ok"), (1500, "ok"), (5, "warning")], False),
        (300, [(1500, "ok"), (1430, "ok"), (1400, "ok"), (5, "warning")], False),
        (300, [(600, "warning"), (5, "error")], False),
    ],
)
def test_the_nyxmon_section_says_whether_a_check_was_ok_for_an_hour(
    tmp_path: Path, interval: int, results: list[tuple[int, str]], recovered: bool
) -> None:
    db = sqlite3.connect(tmp_path / "db.sqlite3")
    db.executescript(
        "create table service (id integer primary key, name text);"
        "create table health_check (id integer primary key, name text, service_id int, disabled bool,"
        " check_interval int);"
        "create table check_result (id integer primary key, status text, health_check_id int, created_at datetime,"
        " data text);"
        f"insert into service values (1, 'svc'); insert into health_check values (1, 'c', 1, 0, {interval});"
    )
    failures = {"failures": [{"path": "$.b", "actual": 1, "severity": "warning"}, {"path": "$.a"}, {"path": "$.a"}]}
    for minutes, status in results:
        at = pack.iso(NOW - minutes * 60).replace("T", " ").rstrip("Z") + ".250000"
        db.execute(
            "insert into check_result (status, health_check_id, created_at, data) values (?, 1, ?, ?)",
            (status, at, json.dumps(failures)),
        )
    db.commit()
    db.close()
    ctx = context(tmp_path, Loki())
    ctx.config["nyxmon_db"] = str(tmp_path / "db.sqlite3")

    (entry,) = pack.section_nyxmon(ctx)

    assert (entry["recovered"], entry["failing"]) == (recovered, ["$.a", "$.b"])


@pytest.mark.parametrize("data", [None, "", "no json", "[]", '{"failures": 3}', '{"failures": [{}]}', '{"error": "x"}'])
def test_a_result_without_rules_names_no_failing_ones(data: str | None) -> None:
    assert pack.nyxmon_failing(data) == []


# -- checks that stay yellow -------------------------------------------------------------------------


def yellow_config(tmp_path: Path, **changes: Any) -> dict[str, Any]:
    (tmp_path / "packs").mkdir(exist_ok=True)
    settings = {"days": 3, "texts": [["Disk*", "Platten und Pools"]], "ignore_paths": ["$.atlas"], **changes}
    return {"state_dir": str(tmp_path), "yellow": settings}


def day_pack(tmp_path: Path, day: int, *entries: dict[str, Any]) -> None:
    listed = [{"service": "svc", "check": "Disk health", "status": "warning", **entry} for entry in entries]
    (tmp_path / "packs" / f"2026-12-{day:02d}.json").write_text(json.dumps({"nyxmon_not_ok": listed}))


def as_in_the_newest_pack(config: dict[str, Any]) -> Callable[[], list[dict[str, Any]]]:
    newest = max((Path(config["state_dir"]) / "packs").glob("2026-*.json"))
    listed = json.loads(newest.read_text())["nyxmon_not_ok"]
    return lambda: [{"recovered": False, **entry} for entry in listed]


def yellow_run(config: dict[str, Any], current: list[dict[str, Any]] | None = None) -> list[str]:
    """One run; Nyxmon now says what the newest pack says, or ``current``."""

    sent: list[str] = []

    def deliver(text: str) -> bool:
        sent.append(text)
        return True

    now = as_in_the_newest_pack(config) if current is None else lambda: current
    assert yellow.run(config, NOW, now, deliver) == 0
    return sent


def test_a_check_yellow_on_the_third_day_is_reported_once(tmp_path: Path) -> None:
    config = yellow_config(tmp_path)
    counted = []
    for day in range(20, 28):
        day_pack(tmp_path, day, {"failing": ["$.pools.tank.ok", "$.b", "$.c", "$.d"]})
        counted.append(yellow_run(config) + yellow_run(config))

    assert [len(sent) for sent in counted] == [0, 0, 1, 0, 0, 0, 0, 0]
    assert counted[2] == [
        "🟡 Disk health\nGelb seit So 20.12. (3 Tage).\nMisst: Platten und Pools\n"
        "Auffällig: pools.tank.ok, b, c und 1 weitere"
    ]
    # Pruned packs move the first day forward; that is not a new streak.
    for day in range(20, 25):
        (tmp_path / "packs" / f"2026-12-{day}.json").unlink()
    assert yellow_run(config) == []


def test_a_green_day_or_an_hour_of_ok_starts_a_new_streak(tmp_path: Path) -> None:
    config = yellow_config(tmp_path)
    sent = []
    days: tuple[list[dict[str, Any]], ...] = ([{}], [{}], [{"recovered": True}], [{}], [{}], [], [{}], [{}], [{}])
    for day, entries in enumerate(days, start=1):
        day_pack(tmp_path, day, *entries)
        sent.append(len(yellow_run(config)))

    # Green within day 2 and all of day 6: due on days 5 (3rd to 5th) and 9 (7th to 9th).
    assert sent == [0, 0, 0, 0, 1, 0, 0, 0, 1]


def test_a_missing_or_unusable_pack_neither_counts_nor_ends_a_streak(tmp_path: Path) -> None:
    config = yellow_config(tmp_path)
    day_pack(tmp_path, 1, {})
    (tmp_path / "packs" / "2026-12-02.json").write_text(json.dumps({"nyxmon_not_ok": None}))
    (tmp_path / "packs" / "2026-12-03.json").write_text("broken")
    (tmp_path / "packs" / "latest.json").write_text(json.dumps({"nyxmon_not_ok": []}))
    day_pack(tmp_path, 5, {})
    assert yellow_run(config) == []
    day_pack(tmp_path, 6, {})

    (text,) = yellow_run(config)

    assert "Gelb seit Di 01.12. (6 Tage)." in text


def test_red_counts_as_a_day_but_only_yellow_is_reported(tmp_path: Path) -> None:
    config = yellow_config(tmp_path)
    for day in (1, 2, 3):
        day_pack(tmp_path, day, {"status": "error"})
    assert yellow_run(config) == []
    day_pack(tmp_path, 4, {})
    assert len(yellow_run(config)) == 1


def test_a_check_that_is_green_red_or_only_ignored_by_now_is_not_reported(tmp_path: Path) -> None:
    config = yellow_config(tmp_path)
    for day in (1, 2, 3):
        day_pack(tmp_path, day, {})
    now = {"service": "svc", "check": "Disk health", "status": "warning", "failing": ["$.new"], "recovered": False}

    assert yellow_run(config, []) == []
    assert yellow_run(config, [{**now, "status": "error"}]) == []
    assert yellow_run(config, [{**now, "failing": ["$.atlas"]}]) == []
    # Ok for an hour since the pack, yellow again: tomorrow's pack starts a new streak.
    assert yellow_run(config, [{**now, "recovered": True}]) == []
    (text,) = yellow_run(config, [now])
    assert text.endswith("Auffällig: new")


def test_nyxmon_is_asked_again_before_each_message(tmp_path: Path) -> None:
    config = yellow_config(tmp_path)
    for day in (1, 2, 3):
        day_pack(tmp_path, day, {"check": "a"}, {"check": "b"})
    listed = as_in_the_newest_pack(config)()
    sent = []

    def deliver(text: str) -> bool:
        sent.append(text.splitlines()[0])
        listed.pop()  # "b" turns green while the message about "a" is on its way
        return True

    assert yellow.run(config, NOW, lambda: listed, deliver) == 0
    assert sent == ["🟡 a"]


def test_only_ignored_rules_are_not_yellow(tmp_path: Path) -> None:
    config = yellow_config(tmp_path)
    for day in (1, 2, 3):
        day_pack(tmp_path, day, {"check": "asleep", "failing": ["$.atlas"]}, {"failing": ["$.atlas", "$.pool"]})

    (text,) = yellow_run(config)

    assert text.startswith("🟡 Disk health")


def test_an_undelivered_message_is_sent_by_the_next_run(tmp_path: Path) -> None:
    config = yellow_config(tmp_path, texts=[])
    for day in (1, 2, 3):
        day_pack(tmp_path, day, {"check": "a"}, {"check": "b"})
    (tmp_path / "yellow.json").write_text(json.dumps({"reported": {}, "epoch": 5}))

    assert yellow.run(config, NOW, as_in_the_newest_pack(config), lambda text: "🟡 a" in text) == 1
    state = json.loads((tmp_path / "yellow.json").read_text())
    assert (list(state["reported"]), state["epoch"]) == (["svc / a"], 5)
    (tmp_path / "yellow.json").unlink()
    assert yellow.run(config, NOW - 9, as_in_the_newest_pack(config), lambda text: "🟡 a" in text) == 1
    assert json.loads((tmp_path / "yellow.json").read_text())["epoch"] == int(NOW - 9)
    assert yellow_run(config) == ["🟡 b\nGelb seit Di 01.12. (3 Tage).\nDienst in Nyxmon: svc"]
    assert json.loads((tmp_path / "yellow.json").read_text())["epoch"] == int(NOW)
    assert stat.S_IMODE((tmp_path / "yellow.json").stat().st_mode) == 0o640


def test_an_unusable_state_sends_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = {**yellow_config(tmp_path), "sender": {}, "nyxmon_db": str(tmp_path / "db.sqlite3")}
    db = sqlite3.connect(tmp_path / "db.sqlite3")
    db.executescript(
        "create table service (id integer primary key, name text);"
        "create table health_check (id integer primary key, name text, service_id int, disabled bool,"
        " check_interval int);"
        "create table check_result (id integer primary key, status text, health_check_id int, created_at datetime,"
        " data text);"
        "insert into service values (1, 'svc'); insert into health_check values (1, 'Disk health', 1, 0, 300);"
        "insert into check_result values (1, 'warning', 1, '2026-12-03 10:00:00', null);"
    )
    db.close()
    (tmp_path / "config.json").write_text(json.dumps(config))
    for day in (1, 2, 3):
        day_pack(tmp_path, day, {})
    (tmp_path / "yellow.json").write_text("[]")

    assert yellow.main(["--config", str(tmp_path / "config.json")]) == 1
    (tmp_path / "yellow.json").unlink()
    assert yellow.main(["--config", str(tmp_path / "config.json"), "--dry-run"]) == 0
    assert "🟡 Disk health" in capsys.readouterr().out
    assert not (tmp_path / "yellow.json").exists()
    (tmp_path / "db.sqlite3").unlink()
    assert yellow.main(["--config", str(tmp_path / "config.json"), "--dry-run"]) == 1


@pytest.mark.parametrize(("status", "delivered"), [(0, True), (3, False)])
def test_the_sender_gets_the_message_on_stdin(tmp_path: Path, status: int, delivered: bool) -> None:
    script = tmp_path / "send.py"
    script.write_text(
        "import pathlib, sys\n"
        f"pathlib.Path({str(tmp_path / 'got')!r}).write_text(' '.join(sys.argv[1:]) + '|' + sys.stdin.read())\n"
        f"sys.exit({status})\n"
    )
    sender = {"python": sys.executable, "script": str(script), "env_file": "/x/.env", "cwd": str(tmp_path)}

    assert yellow.send(sender, "🟡 Text") is delivered
    assert (tmp_path / "got").read_text() == "--env-file /x/.env --high|🟡 Text"


def test_the_endpoint_serves_the_last_complete_yellow_run_only_when_enabled(tmp_path: Path) -> None:
    config = status_config(tmp_path)
    assert "yellow" not in status_mod.Status(config).document(NOW)
    config["yellow"] = {"days": 3}
    assert status_mod.Status(config).document(NOW)["yellow"] == {"age_seconds": status_mod.NEVER}
    (tmp_path / "yellow.json").write_text(json.dumps({"reported": {}, "epoch": NOW - 60}))
    assert status_mod.Status(config).document(NOW)["yellow"] == {"age_seconds": 60}


def test_the_yellow_timer_is_installed_only_when_enabled() -> None:
    config = cfg(yellow=YellowReport(texts=(("Disk*", "Platten"),), ignore_paths=("$.atlas",)))
    assert json.loads(render_config(config))["yellow"] == {
        "days": 3,
        "texts": [["Disk*", "Platten"]],
        "ignore_paths": ["$.atlas"],
    }
    assert json.loads(render_config(cfg()))["yellow"] is None

    result = run(converged(cfg()), config)

    assert f"{P}Install systemd unit obs-daily-yellow.timer" in result.mutating_changed_ops
    assert f"{P}Start obs-daily-yellow.timer" in result.mutating_changed_ops
    assert not any("obs_yellow.py --config" in c for c in result.executed_commands)
    service = od._render_yellow_service(config).splitlines()
    for line in ("User=nyxmon", "ProtectSystem=strict", "ReadWritePaths=/var/lib/obs-daily"):
        assert line in service
    assert "OnCalendar=*-*-* 08..20:05:00" in od._render_yellow_timer("*-*-* 08..20:05:00")


# -- the status endpoint ---------------------------------------------------------------------------


def status_config(tmp_path: Path) -> dict[str, Any]:
    config: dict[str, Any] = json.loads(render_config(cfg()))
    config.update({"state_dir": str(tmp_path), "status_listen": "127.0.0.1:0"})
    return config


def test_unit_loops_need_enough_events_or_systemd_giving_up(tmp_path: Path) -> None:
    loki = Loki()
    restart = "a.service: Scheduled restart job, restart counter is at 9."
    loki.restarts = {
        "web": [(NOW - 10 - i, pid1(restart)) for i in range(5)]
        + [(NOW - 20 - i, pid1("b.service: Failed with result 'exit-code'.")) for i in range(4)]
        + [(NOW - 30, pid1("c.service: Start request repeated too quickly."))]
        + [(NOW - 40 - i, pid1("session-4.scope: Failed with result 'x'.")) for i in range(9)],
        "db": [(NOW - 5000, pid1(restart)) for _ in range(9)],
    }

    config = status_config(tmp_path)
    config["log_hosts"] = ["db", "web"]
    result = status_mod.unit_loops(config, NOW, loki)

    assert result["count"] == 2
    assert [(e["host"], e["unit"]) for e in result["loops"]] == [("web", "a.service"), ("web", "c.service")]


def test_unit_loops_are_not_ok_without_full_host_coverage(tmp_path: Path) -> None:
    class Partial(Loki):
        def __call__(self, path: str, params: dict[str, str]) -> Any:
            if path == "query" and params["query"].startswith("sum by (host)"):
                hosts = ["atlas", "db", "web"] if "[86400s]" in params["query"] else ["web"]
                return {"resultType": "vector", "result": [{"metric": {"host": h}, "value": [0, "3"]} for h in hosts]}
            return super().__call__(path, params)

    status = status_mod.Status(status_config(tmp_path))
    status.loki = Partial()
    status.refresh(NOW)
    section = status.document(NOW)["unit_loops"]
    assert (section["ok"], section["missing_hosts"]) == (False, ["db"])  # atlas sleeps by design

    class Empty(Loki):
        def __call__(self, path: str, params: dict[str, str]) -> Any:
            if path == "query" and params["query"].startswith("sum by (host)"):
                return {"resultType": "vector", "result": []}
            return super().__call__(path, params)

    status.loki = Empty()
    status.refresh(NOW)
    assert status.document(NOW)["unit_loops"]["ok"] is False


def test_long_unit_names_are_counted_apart(tmp_path: Path) -> None:
    loki = Loki()
    names = [f"{'x' * 50}-{i}.service" for i in range(5)]
    loki.restarts = {
        "web": [(NOW - 10 - i, pid1(f"{name}: Failed with result 'exit-code'.")) for i, name in enumerate(names)]
    }

    assert status_mod.unit_loops(status_config(tmp_path), NOW, loki)["count"] == 0
    units = pack.section_unit_restarts(context(tmp_path, loki), ["web"])
    assert len(units) == 5
    assert sorted(u["unit"] for u in units) == sorted(names)
    assert all(u["failed"] == 1 for u in units)


def test_the_endpoint_reports_ages_and_never_for_missing_files(tmp_path: Path) -> None:
    config = status_config(tmp_path)
    (tmp_path / "status.json").write_text(
        json.dumps({"pack_date": "2026-11-18", "pack_epoch": NOW - 100, "pack_errors": 0})
    )
    status = status_mod.Status(config)
    status.loki = Loki()
    status.loki.restarts = {"web": []}

    assert status.document(NOW)["unit_loops"]["ok"] is False  # not checked yet
    status.refresh(NOW)
    document = status.document(NOW + 5)

    assert document["pack"] == {"date": "2026-11-18", "errors": 0, "age_seconds": 105}
    assert document["triage"]["age_seconds"] == status_mod.NEVER
    assert document["unit_loops"]["ok"] is True
    assert document["unit_loops"]["age_seconds"] == 5
    assert status.document(NOW + 3600)["unit_loops"]["ok"] is False  # stale

    def down(path: str, params: dict[str, str]) -> Any:
        raise RuntimeError("unreachable")

    status.loki = down
    status.refresh(NOW)
    assert status.document(NOW)["unit_loops"]["ok"] is False


@pytest.mark.parametrize(
    ("section", "field", "bad"),
    [
        ("launchd", "loops", 7),
        ("launchd", "loops", {"job": "broken"}),
        ("launchd", "loops", [False]),
        ("launchd", "loops", [{"label": "future", "last_seen": NOW + 61}]),
        ("launchd", "loops", [{"label": "expired", "last_seen": NOW - 1801, "runs": None}]),
        ("launchd", "errors", False),
        ("pack", "pack_epoch", NOW + 61),
        ("pack", "pack_epoch", 10**400),
        ("pack", "pack_epoch", float("nan")),
        ("pack", "pack_errors", False),
        ("triage", "ok_epoch", float("inf")),
        ("triage", "epoch", NOW + 61),
        ("triage", "delivered", []),
    ],
)
def test_bad_local_measurement_only_fails_its_own_check(tmp_path: Path, section: str, field: str, bad: Any) -> None:
    reports: dict[str, dict[str, Any]] = {
        "pack": {"pack_epoch": NOW - 12, "pack_errors": 0, "pack_date": "2026-11-18"},
        "triage": {"ok_epoch": NOW - 34, "epoch": NOW - 5, "date": "2026-11-18", "status": "ok", "delivered": True},
        "launchd": {"epoch": NOW - 56, "loops": [], "host": "studio", "checked": 3, "errors": 0},
    }
    names = {"pack": "status", "triage": "triage", "launchd": "launchd"}
    for key, report in reports.items():
        (tmp_path / f"{names[key]}.json").write_text(json.dumps(report))
    status = status_mod.Status(status_config(tmp_path))
    status.loki = Loki()
    status.refresh(NOW)
    before = status.document(NOW)
    assert [before[key]["age_seconds"] for key in reports] == [12, 34, 56]
    reports[section][field] = bad
    (tmp_path / f"{names[section]}.json").write_text(json.dumps(reports[section]))
    after = json.loads(json.dumps(status.document(NOW), allow_nan=False))
    assert after.pop(section)["age_seconds"] == status_mod.NEVER
    before.pop(section)
    assert after == before


def test_local_status_tolerates_clock_skew_and_keeps_confirmed_launchd_loops(tmp_path: Path) -> None:
    (tmp_path / "status.json").write_text(
        json.dumps({"pack_epoch": NOW + 60, "pack_errors": 0, "pack_date": "2026-11-18"})
    )
    loop = {"label": "job", "last_seen": NOW + 60}
    report = {"epoch": NOW + 60, "loops": [loop], "host": "studio", "checked": 1, "errors": 0}
    path = tmp_path / "launchd.json"
    path.write_text(json.dumps(report))
    status = status_mod.Status(status_config(tmp_path))
    document = status.document(NOW)
    assert document["pack"]["age_seconds"] == document["launchd"]["age_seconds"] == 0
    assert document["launchd"]["count"] == 1
    path.write_text(json.dumps({**report, "loops": [loop, None]}))
    section = status.document(NOW)["launchd"]
    assert (section["age_seconds"], section["count"], section["loops"]) == (status_mod.NEVER, 1, [loop])


def test_only_systemds_own_lines_count_as_restarts(tmp_path: Path) -> None:
    loki = Loki()
    quoted = "a.service: Scheduled restart job, restart counter is at 9."
    # An application may set SYSLOG_IDENTIFIER=systemd; journald's _PID and _SYSTEMD_UNIT it cannot fake.
    loki.restarts = {"web": [(NOW - 10 - i, journald(quoted, "systemd")) for i in range(9)]}

    assert status_mod.unit_loops(status_config(tmp_path), NOW, loki)["count"] == 0
    assert pack.section_unit_restarts(context(tmp_path, loki), ["web"]) == []


@pytest.fixture
def server(tmp_path: Path) -> Iterator[str]:
    from http.server import ThreadingHTTPServer

    status = status_mod.Status(status_config(tmp_path))
    status.loki = Loki()
    status.refresh(NOW)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), status_mod.handler(status))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def test_the_endpoint_serves_only_its_path(server: str) -> None:
    with urllib.request.urlopen(f"{server}/.well-known/obs-daily", timeout=5) as response:
        assert {"pack", "triage", "unit_loops", "logins"} <= set(json.load(response))
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(f"{server}/other", timeout=5)


# -- the hand-over point ---------------------------------------------------------------------------


def ctl_config(tmp_path: Path) -> Path:
    config = json.loads(render_config(cfg()))
    config["state_dir"] = str(tmp_path)
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    return path


def test_pack_prints_the_latest_pack_or_exits_3(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = ctl_config(tmp_path)
    assert ctl.main(["--config", str(path), "pack"]) == 3
    (tmp_path / "packs").mkdir()
    (tmp_path / "packs/latest.json").write_text('{"date": "2026-11-18"}')
    assert ctl.main(["--config", str(path), "pack"]) == 0
    assert '"2026-11-18"' in capsys.readouterr().out


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("[]", "not an object"),
        ('{"date": "18.11.", "status": "ok"}', "YYYY-MM-DD"),
        ('{"date": "2026-11-18", "status": "maybe"}', "status"),
        ('{"date": "2026-11-18", "status": "ok", "ran_at": 1, "new_items": "x"}', "new_items"),
    ],
)
def test_unusable_triage_results_are_refused(raw: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        ctl.parse_result(raw)


def test_deliver_sends_the_message_and_records_freshness_only_on_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[str] = []
    outcome = {"ok": True}

    def fake_send(config: dict[str, Any], message: str) -> tuple[bool, str]:
        sent.append(message)
        return (True, "delivered") if outcome["ok"] else (False, "sender exit 1: refused")

    monkeypatch.setattr(ctl, "send", fake_send)
    config = json.loads(ctl_config(tmp_path).read_text())
    result = {
        "date": "2026-11-18",
        "status": "ok",
        "ran_at": NOW,
        "message": "Neu: x" + "y" * 5000,
        "new_items": [{"slug": "a"}],
    }

    assert ctl.deliver(config, json.dumps(result), NOW) == 0

    assert len(sent[0]) <= ctl.MAX_MESSAGE
    triage = json.loads((tmp_path / "triage.json").read_text())
    assert (triage["epoch"], triage["delivered"], triage["new_items"]) == (int(NOW), True, 1)
    archived = list((tmp_path / "triage").glob("2026-11-18-*.json"))
    assert len(archived) == 1
    assert json.loads(archived[0].read_text())["status"] == "ok"
    assert oct(os.stat(tmp_path / "triage.json").st_mode)[-3:] == "640"

    outcome["ok"] = False
    assert ctl.deliver(config, json.dumps(result), NOW + 100) == 1
    triage = json.loads((tmp_path / "triage.json").read_text())
    assert (triage["epoch"], triage["delivered"]) == (int(NOW), False)

    outcome["ok"] = True
    quiet = {"date": "2026-11-19", "status": "ok", "ran_at": NOW, "message": "", "new_items": []}
    assert ctl.deliver(config, json.dumps(quiet), NOW + 200) == 0
    assert len(sent) == 2  # no queue here: the caller sends a refused digest again
    assert json.loads((tmp_path / "triage.json").read_text())["epoch"] == int(NOW + 200)


def test_send_runs_the_sender_as_nyxmon_through_systemd_run(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        assert kwargs["input"] == "hallo"
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(ctl.subprocess, "run", fake_run)
    config = json.loads(render_config(cfg()))

    assert ctl.send(config, "hallo") == (True, "delivered")
    assert calls[0][:5] == ["systemd-run", "--quiet", "--wait", "--pipe", "--collect"]
    assert "--uid=nyxmon" in calls[0]
    assert calls[0][-5:] == [
        "/home/nyxmon/site/.venv/bin/python",
        "-I",
        "/usr/local/lib/obs-daily/obs_daily_send.py",
        "--env-file",
        "/home/nyxmon/site/.env",
    ]
    assert not any("EnvironmentFile" in arg for arg in calls[0])


# -- the sender ------------------------------------------------------------------------------------


def test_the_sender_needs_nyxmon() -> None:
    done = subprocess.run([sys.executable, "-I", str(SENDER), "--check"], capture_output=True, text=True, check=False)
    assert done.returncode == 2
    assert "not importable: nyxmon" in done.stderr


def test_the_sender_uses_nyxmons_notifier(tmp_path: Path) -> None:
    package = tmp_path / "nyxmon/adapters"
    package.mkdir(parents=True)
    (tmp_path / "nyxmon/__init__.py").write_text("")
    (package / "__init__.py").write_text("")
    (package / "notification.py").write_text(
        "import json, os\n"
        "class AsyncTelegramNotifier:\n"
        "    def __init__(self):\n"
        "        self.token, self.chat_id = os.environ.get('T'), 'chat'\n"
        "    @staticmethod\n"
        "    def escape_markdown_v2(text):\n"
        "        return text.replace('.', '\\\\.')\n"
        "    async def async_send(self, text, high_priority=False):\n"
        f"        open({str(tmp_path / 'out.json')!r}, 'w').write(json.dumps([text, high_priority]))\n"
        "        return os.environ.get('RESULT') == 'ok'\n"
    )

    def send(*args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SENDER), *args],
            input="a.b",
            capture_output=True,
            text=True,
            env={"PYTHONPATH": str(tmp_path), **env},
            check=False,
        )

    assert send("--check").returncode == 2
    assert send("--check", T="x").stdout.strip() == "obs-daily-send: notifier ready"
    assert send("--high", T="x", RESULT="ok").returncode == 0
    assert json.loads((tmp_path / "out.json").read_text()) == ["a\\.b", True]
    assert send(T="x", RESULT="no").returncode == 1
    (tmp_path / "env").write_text("# nyxmon\nexport T='from-file'\nOTHER=1\n")
    assert send("--env-file", str(tmp_path / "env"), "--check").returncode == 0
    assert send("--env-file", str(tmp_path / "missing"), "--check").returncode == 2


# -- the deploy ------------------------------------------------------------------------------------

P = "Observability routine: daily evidence pack and status endpoint | "
UNITS = "/etc/systemd/system"
LIB = "/usr/local/lib/obs-daily"


def converged(config: ObsDailyConfig, token: str = "present") -> dict[str, Any]:
    return {
        **fakehost.UBUNTU,
        "check http://127.0.0.1:8086": [token],
        "/.well-known/obs-daily": ["sections ok"],
        "while True:": ["trusted"],
        **fakehost.directory(LIB),
        **fakehost.directory(UNITS),
        **fakehost.stat("/etc/obs-daily", group="nyxmon", mode="drwxr-x---"),
        **fakehost.stat("/var/lib/obs-daily", user="nyxmon", group="adm", mode="drwxr-s---"),
        **fakehost.file(f"{LIB}/obs_pack.py", od.PACK_SCRIPT),
        **fakehost.file(f"{LIB}/obs_status.py", od.STATUS_SCRIPT),
        **fakehost.file(f"{LIB}/obs_ctl.py", od.CTL_SCRIPT),
        **fakehost.file(f"{LIB}/obs_daily_send.py", od.SEND_SCRIPT),
        **fakehost.file(f"{LIB}/obs_yellow.py", od.YELLOW_SCRIPT),
        **fakehost.file("/etc/obs-daily/config.json", render_config(config)),
        **fakehost.file(f"{UNITS}/obs-daily-pack.service", render_pack_service(config)),
        **fakehost.file(f"{UNITS}/obs-daily-pack.timer", render_pack_timer(config)),
        **fakehost.file(f"{UNITS}/obs-daily-status.service", render_status_service(config)),
        **fakehost.service("obs-daily-pack.timer"),
        **fakehost.service("obs-daily-status.service"),
    }


def run(responses: dict[str, Any], config: ObsDailyConfig) -> FakeRun:
    result = run_deploy_fake(deploy_obs_daily, config, None, responses=responses)
    assert result.succeeded, result.error
    return result


def test_a_converged_host_changes_nothing_and_runs_nothing() -> None:
    config = cfg()

    result = run(converged(config), config)

    assert result.mutating_changed_ops == []
    assert not any("ensure http" in c or "obs_pack.py --config" in c for c in result.executed_commands)
    assert any(
        "systemd-run" in c and "obs_daily_send.py --env-file /home/nyxmon/site/.env --check" in c
        for c in result.executed_commands
    )
    assert not any("EnvironmentFile" in c for c in result.executed_commands)
    assert all(not fish_unsafe(c) for c in result.executed_commands)


def test_a_fresh_host_installs_everything_and_makes_the_token() -> None:
    config = cfg()

    result = run(
        {
            **fakehost.UBUNTU,
            "check http://127.0.0.1:8086": ["missing"],
            "/.well-known/obs-daily": ["sections ok"],
            "while True:": ["trusted"],
        },
        config,
    )

    assert result.mutating_changed_ops == [
        f"{P}Ensure {LIB}",
        f"{P}Ensure /etc/obs-daily",
        f"{P}Ensure /var/lib/obs-daily",
        f"{P}Install {LIB}/obs_pack.py",
        f"{P}Install {LIB}/obs_status.py",
        f"{P}Install {LIB}/obs_ctl.py",
        f"{P}Install {LIB}/obs_daily_send.py",
        f"{P}Install {LIB}/obs_yellow.py",
        f"{P}Install /etc/obs-daily/config.json",
        f"{P}Create the read-only InfluxDB token",
        f"{P}Install systemd unit obs-daily-pack.service",
        f"{P}Install systemd unit obs-daily-pack.timer",
        f"{P}Reload systemd for obs-daily-pack.timer",
        f"{P}Enable obs-daily-pack.timer",
        f"{P}Start obs-daily-pack.timer",
        f"{P}Install systemd unit obs-daily-status.service",
        f"{P}Reload systemd for obs-daily-status.service",
        f"{P}Enable obs-daily-status.service",
        f"{P}Start obs-daily-status.service",
    ]
    assert not any("obs_pack.py --config" in c for c in result.executed_commands)


def test_a_changed_config_restarts_the_endpoint_but_not_the_timer() -> None:
    config = cfg(loop_events=7)

    result = run(converged(cfg()), config)

    assert result.mutating_changed_ops == [
        f"{P}Install /etc/obs-daily/config.json",
        f"{P}Restart obs-daily-status.service",
    ]


def test_a_changed_calendar_restarts_only_the_timer() -> None:
    config = cfg(on_calendar="*-*-* 05:00:00")

    result = run(converged(cfg()), config)

    assert result.mutating_changed_ops == [
        f"{P}Install systemd unit obs-daily-pack.timer",
        f"{P}Reload systemd for obs-daily-pack.timer",
        f"{P}Restart obs-daily-pack.timer",
    ]


def test_openclaw_login_units_are_installed_only_when_configured() -> None:
    db = "/srv/openclaw/data/state/openclaw.sqlite"
    config = cfg(openclaw_state_db=db)
    service = f"{config.login_openclaw_unit}.service"
    timer = f"{config.login_openclaw_unit}.timer"
    service_text = od._render_login_openclaw_service(config)
    timer_text = od._render_login_openclaw_timer()

    assert json.loads(render_config(config))["openclaw_state_db"] == db
    assert {
        "Type=oneshot",
        "User=root",
        f"ExecStart={config.ctl_command('login-openclaw')}",
        "ProtectHome=read-only",
        # SQLite may create -wal/-shm next to the database (the probe drops to its directory's owner first).
        "ReadWritePaths=/var/lib/obs-daily -/srv/openclaw/data/state",
    } <= set(service_text.splitlines())
    assert {"OnBootSec=5min", "OnUnitActiveSec=1h", "RandomizedDelaySec=30s"} <= set(timer_text.splitlines())
    enabled = run(converged(config), config)
    assert {f"{UNITS}/{service}", f"{UNITS}/{timer}"} <= set(enabled.uploaded_paths)
    assert f"{P}Enable {timer}" in enabled.mutating_changed_ops
    assert f"{P}Start {timer}" in enabled.mutating_changed_ops

    installed = {
        **converged(config),
        **fakehost.file(f"{UNITS}/{service}", service_text),
        **fakehost.file(f"{UNITS}/{timer}", timer_text),
        **fakehost.service(timer),
        **fakehost.service(service, enabled=False),
    }
    assert run(installed, config).mutating_changed_ops == []
    disabled = run(installed, cfg())
    assert {f"{UNITS}/{service}", f"{UNITS}/{timer}"}.isdisjoint(disabled.uploaded_paths)
    assert {
        f"{P}Stop {timer}",
        f"{P}Stop {service}",
        f"{P}Remove {timer}",
        f"{P}Remove {service}",
        f"{P}Reload removed OpenClaw login units",
    } <= set(disabled.mutating_changed_ops)


def test_heartbeat_units_are_installed_only_when_configured() -> None:
    db = "/home/work/site/db.sqlite3"
    config = cfg(work_app_db=db, watchdog_hosts=["studio", "atlas"], launchd_hosts=["atlas"])
    service = f"{config.heartbeats_unit}.service"
    timer = f"{config.heartbeats_unit}.timer"
    service_text = od._render_heartbeats_service(config)
    timer_text = od._render_heartbeats_timer()

    rendered = json.loads(render_config(config))
    assert (rendered["work_app_db"], rendered["watchdog_hosts"]) == (db, ["studio", "atlas"])
    assert rendered["launchd_hosts"] == ["atlas"]
    assert {
        "Type=oneshot",
        "User=root",
        f"ExecStart={config.ctl_command('heartbeats')}",
        "ProtectHome=read-only",
        "ReadWritePaths=/var/lib/obs-daily -/home/work/site",
    } <= set(service_text.splitlines())
    assert {"OnBootSec=2min", "OnUnitActiveSec=2min"} <= set(timer_text.splitlines())
    enabled = run(converged(config), config)
    assert {f"{UNITS}/{service}", f"{UNITS}/{timer}"} <= set(enabled.uploaded_paths)
    assert f"{P}Enable {timer}" in enabled.mutating_changed_ops
    assert f"{P}Start {timer}" in enabled.mutating_changed_ops

    installed = {
        **converged(config),
        **fakehost.file(f"{UNITS}/{service}", service_text),
        **fakehost.file(f"{UNITS}/{timer}", timer_text),
        **fakehost.service(timer),
        **fakehost.service(service, enabled=False),
    }
    assert run(installed, config).mutating_changed_ops == []
    disabled = run(installed, cfg())
    assert {f"{UNITS}/{service}", f"{UNITS}/{timer}"}.isdisjoint(disabled.uploaded_paths)
    assert {
        f"{P}Stop {timer}",
        f"{P}Stop {service}",
        f"{P}Remove {timer}",
        f"{P}Remove {service}",
        f"{P}Reload removed heartbeat probe units",
    } <= set(disabled.mutating_changed_ops)


def test_a_missing_nyxmon_stops_the_deploy() -> None:
    result = run_deploy_fake(
        deploy_obs_daily, cfg(), None, responses={"id -u nyxmon": {"success": False}, **converged(cfg())}
    )

    assert not result.succeeded


def test_a_silent_endpoint_fails_the_deploy() -> None:
    result = run_deploy_fake(
        deploy_obs_daily, cfg(), None, responses={**converged(cfg()), "/.well-known/obs-daily": {"success": False}}
    )

    assert not result.succeeded


def test_launchd_reports_are_kept_with_their_arrival_time(tmp_path: Path) -> None:
    config = json.loads(ctl_config(tmp_path).read_text())
    report = {
        "host": "studio",
        "checked": 3,
        "loops": [{"label": "x.y", "runs_since_last_sample": 9, "last_exit": "1"}],
    }

    assert ctl.launchd_report(config, json.dumps(report), NOW) == 0

    kept = json.loads((tmp_path / "launchd.json").read_text())
    assert kept == {
        "host": "studio",
        "checked": 3,
        "errors": 0,
        "loops": [{"label": "x.y", "runs": 9, "last_exit": "1", "state": "", "last_seen": int(NOW)}],
        "missing": [],
        "epoch": int(NOW),
    }
    assert ctl.launchd_report(config, '{"host": "bad host", "loops": []}', NOW) == 2
    assert ctl.launchd_report(config, '{"host": "studio"}', NOW) == 2
    assert ctl.launchd_report(config, '{"host": "studio", "checked": 0, "loops": []}', NOW) == 2

    status = status_mod.Status(status_config(tmp_path))
    status.loki = Loki()
    section = status.document(NOW + 60)["launchd"]
    assert (section["count"], section["age_seconds"], section["host"]) == (1, 60, "studio")
    assert (section["missing_count"], section["missing"]) == (0, [])


def test_missing_launchd_jobs_stay_until_the_next_report(tmp_path: Path) -> None:
    config = json.loads(ctl_config(tmp_path).read_text())
    status = status_mod.Status(status_config(tmp_path))
    report = {"host": "studio", "checked": 3, "loops": [], "missing": ["x.b", "x.a", "x.b"]}

    assert ctl.launchd_report(config, json.dumps(report), NOW) == 0
    section = status.document(NOW + 10 * ctl.LOOP_HOLD)["launchd"]
    assert (section["missing_count"], section["missing"]) == (2, ["x.a", "x.b"])

    assert ctl.launchd_report(config, json.dumps({**report, "missing": []}), NOW + 600) == 0
    assert status.document(NOW + 601)["launchd"]["missing_count"] == 0


@pytest.mark.parametrize("missing", ["x.a", [""], [7], {"x.a": 1}])
def test_malformed_missing_jobs_are_refused_and_fail_a_stored_report(tmp_path: Path, missing: Any) -> None:
    config = json.loads(ctl_config(tmp_path).read_text())
    report = {"host": "studio", "checked": 3, "errors": 0, "loops": [], "missing": missing}
    assert ctl.launchd_report(config, json.dumps(report), NOW) == 2

    (tmp_path / "launchd.json").write_text(json.dumps({**report, "epoch": NOW}))
    section = status_mod.Status(status_config(tmp_path)).document(NOW)["launchd"]
    assert (section["missing_count"], section["age_seconds"]) == (0, status_mod.NEVER)


def test_a_second_mac_has_its_own_launchd_report(tmp_path: Path) -> None:
    db = "/home/work/site/db.sqlite3"
    macs = {"launchd_hosts": ["atlas"]}
    config = {**json.loads(ctl_config(tmp_path).read_text()), **macs}
    status = status_mod.Status(
        {**status_config(tmp_path), **macs, "work_app_db": db, "watchdog_hosts": ["studio", "atlas"]}
    )

    def beat(seen: int = 0, state: str = "ok", source: str = db) -> None:
        marks = {"watchdogs": {"studio": int(NOW), "atlas": seen}} if state == "ok" else {}
        ctl._write_heartbeats(
            str(tmp_path / "heartbeats.json"), {"source": source, "status": state, "epoch": NOW, **marks}
        )

    def atlas(now: float) -> dict[str, Any]:
        section: dict[str, Any] = status.document(now)["launchd_hosts"]["atlas"]
        return section

    beat(int(NOW))
    assert (atlas(NOW)["age_seconds"], atlas(NOW)["behind_seconds"]) == (status_mod.NEVER, status_mod.NEVER)

    studio = {"host": "studio", "checked": 3, "loops": []}
    assert ctl.launchd_report(config, json.dumps(studio), NOW) == 0
    assert ctl.launchd_report(config, json.dumps({**studio, "host": "atlas", "missing": ["x.a"]}), NOW) == 0
    assert status.document(NOW)["launchd"]["missing_count"] == 0
    assert (atlas(NOW)["host"], atlas(NOW)["missing"], atlas(NOW)["behind_seconds"]) == ("atlas", ["x.a"], 0)

    # Asleep for nine hours, then awake again before the first report: nothing is late.
    beat(int(NOW) + 200)
    assert atlas(NOW + 9 * 3600)["behind_seconds"] == 200
    wake = int(NOW) + 9 * 3600
    beat(wake)
    assert atlas(wake)["behind_seconds"] == 0
    # Awake without a report: late by the waking time, also when a reading in between failed.
    for minutes in range(5, 125, 5):
        if minutes in (60, 65):
            beat(state="unknown")
            assert atlas(wake + minutes * 60)["behind_seconds"] == status_mod.NEVER
        else:
            beat(wake + minutes * 60)
    assert atlas(wake + 7200)["behind_seconds"] == 7200
    assert ctl.launchd_report(config, json.dumps({**studio, "host": "atlas"}), wake + 7200) == 0
    assert atlas(wake + 7200)["behind_seconds"] == 0

    beat(0)  # the watchdog never reported
    assert atlas(NOW)["behind_seconds"] == status_mod.NEVER
    # The marks of another database do not count.
    beat(wake + 7500, source="/srv/other.sqlite3")
    beat(wake + 7800)
    assert json.loads((tmp_path / "heartbeats.json").read_text())["awake_since"]["atlas"] == wake + 7800


def test_tls_checks_configured_hosts_and_every_https_host_nyxmon_probes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    db = sqlite3.connect(tmp_path / "db.sqlite3")
    db.executescript(
        "create table health_check (id integer primary key, url text, data text, disabled bool);"
        "insert into health_check values (1, 'https://a.example/x', '{}', 0), (2, 'http://127.0.0.1:1/', '{}', 0),"
        " (3, 'https://b.example:8443/', '{}', 0), (4, 'https://off.example/', '{}', 1);"
    )
    db.commit()
    db.close()
    days = {"a.example": 40.0, "b.example": 5.0, "c.example": 90.0}

    def fake_days(host: str, port: int, now: float) -> float:
        if host not in days:
            raise OSError("refused")
        return days[host]

    monkeypatch.setattr(pack, "certificate_days", fake_days)
    ctx = context(tmp_path, Loki())
    ctx.config.update(nyxmon_db=str(tmp_path / "db.sqlite3"), tls_hosts=["c.example", "d.example:993"])

    section = pack.section_tls(ctx)

    assert section["checked"] == 4
    assert section["findings"] == [
        {"host": "b.example:8443", "days_left": 5.0},
        {"host": "d.example:993", "error": "OSError: refused"},
    ]


def test_deliver_never_follows_or_overwrites_a_planted_link(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ctl, "send", lambda config, message: (True, "delivered"))
    outside = tmp_path / "outside.txt"
    outside.write_text("keep")
    state = tmp_path / "state"
    state.mkdir()
    (state / "triage.json").symlink_to(outside)
    config = json.loads(render_config(cfg()))
    config["state_dir"] = str(state)

    assert ctl.deliver(config, json.dumps({"date": "2026-11-18", "status": "ok", "ran_at": NOW}), NOW) == 1

    assert outside.read_text() == "keep"
    assert (state / "triage.json").is_symlink()  # refused, neither followed nor replaced
    assert not list(state.glob(".obs-ctl-*"))


def test_silent_host_check_ignores_lokis_own_lines(tmp_path: Path) -> None:
    loki = Loki()
    ctx = context(tmp_path, loki)
    pack.section_volume(ctx, ["web"])
    silence = [p["query"] for path, p in loki.calls if path == "query" and "[1h]" in p["query"]]
    assert silence
    assert all('!= "\\"syslog_identifier\\":\\"logyard-loki\\""' in q for q in silence)


def test_the_transient_filter_is_anchored() -> None:
    import re

    transient = re.compile(pack.TRANSIENT_LINES)
    assert transient.search(pid1("run-u77.service: Failed with result 'exit-code'."))
    assert not transient.search(pid1("backup-session-4.service: Failed with result 'exit-code'."))


def test_expired_days_do_not_count_as_baseline(tmp_path: Path) -> None:
    key = pack.signature_key("web", "app", "boom failed")
    old_day = pack.day_of(NOW - 40 * DAY)
    store = {"schema": 2, "signatures": {key: {"days": {old_day: 9}}}, "covered_days": [old_day]}
    (tmp_path / "signatures.json").write_text(json.dumps(store))
    loki = Loki()
    loki.problem = {"web": [(NOW - 100 - i, journald("boom failed")) for i in range(5)]}

    first = pack.section_signatures(context(tmp_path, loki), ["web"])
    again = pack.section_signatures(context(tmp_path, loki), ["web"])

    assert [e["template"] for e in first["new"]] == ["boom failed"]
    assert [e["template"] for e in again["new"]] == ["boom failed"]


def test_a_configured_log_host_stays_missing_however_long_it_is_silent(tmp_path: Path) -> None:
    config = status_config(tmp_path)
    config["log_hosts"] = ["gone", "web"]
    loki = Loki()
    loki.restarts = {"web": []}

    result = status_mod.unit_loops(config, NOW, loki)

    assert result["missing_hosts"] == ["gone"]


def test_failures_that_render_alike_stay_separate_findings(tmp_path: Path) -> None:
    loki = Loki()
    loki.problem = {
        "a": [(NOW - 100 - i, journald("OpenSSL handshake failed")) for i in range(4)],
        "b": [(NOW - 100 - i, journald("Redis handshake failed")) for i in range(4)],
    }

    section = pack.section_signatures(context(tmp_path, loki), ["a", "b"])

    assert [(e["template"], e["hosts"], e["count"]) for e in section["new"]] == [
        ("OpenSSL handshake failed", ["a"], 4),
        ("Redis handshake failed", ["b"], 4),
    ]
    assert section["new_total"] == 2


def test_caller_named_services_are_marked_as_such(tmp_path: Path) -> None:
    loki = Loki()
    for day in range(8):
        loki.volume[NOW - day * DAY] = {"web": {"steady": 1000.0}}
    loki.untrusted = {"web": {"alice": 40.0}}
    loki.problem = {"web": [(NOW - 10 - i, json.dumps({"message": "boom failed", "unit": ""})) for i in range(4)]}

    volume = pack.section_volume(context(tmp_path, loki), ["web"])
    signatures = pack.section_signatures(context(tmp_path, loki), ["web"])

    assert volume["appeared"] == [{"host": "web", "service": "ident:alice", "lines_24h": 40}]
    assert signatures["new"][0]["source"] == "ident:svc"


def test_a_busy_lock_sends_nothing_and_exits_3(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import fcntl

    monkeypatch.setattr(ctl, "LOCK_WAIT", 0)
    config = json.loads(ctl_config(tmp_path).read_text())
    holder = os.open(ctl.LOCK, os.O_RDWR | os.O_CREAT)
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        assert (
            ctl.deliver(config, json.dumps({"date": "2026-11-18", "status": "ok", "ran_at": NOW, "message": "x"}), NOW)
            == 3
        )
    finally:
        os.close(holder)
    assert not (tmp_path / "triage.json").exists()


def test_masking_long_words_is_bounded() -> None:
    started = time.thread_time()  # its own CPU time: a busy machine does not count
    for _ in range(50):
        pack.mask("x" * 8000 + " failed")
    assert time.thread_time() - started < 2


def test_only_a_triage_that_ran_refreshes_its_freshness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ctl, "send", lambda config, message: (True, "delivered"))
    config = json.loads(ctl_config(tmp_path).read_text())
    ok = {"date": "2026-11-18", "status": "ok", "ran_at": NOW, "message": ""}
    skipped = {"date": "2026-11-19", "status": "skipped", "message": "übersprungen"}

    assert ctl.deliver(config, json.dumps(ok), NOW) == 0
    assert ctl.deliver(config, json.dumps(skipped), NOW + DAY) == 0

    triage = json.loads((tmp_path / "triage.json").read_text())
    assert (triage["epoch"], triage["ok_epoch"]) == (int(NOW + DAY), int(NOW))
    status = status_mod.Status(status_config(tmp_path))
    section = status.document(NOW + DAY + 10)["triage"]
    assert (section["age_seconds"], section["delivery_age_seconds"]) == (DAY + 10, 10)


def test_pack_hosts_and_notes_keep_their_real_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pack, "PROBLEM_LINES", 2)
    loki = Loki()
    loki.problem = {"odd host": [(NOW - 100 - i, journald("boom failed")) for i in range(9)]}
    ctx = context(tmp_path, loki)
    ctx.config["log_hosts"] = ["web"]

    result = pack.build_pack(ctx)

    assert result["log_hosts"] == ["odd host", "web"]
    assert any(note.startswith('odd host: service="svc" filled ') for note in result["notes"])


def test_a_replayed_old_result_does_not_refresh_the_triage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ctl, "send", lambda config, message: (True, "delivered"))
    config = json.loads(ctl_config(tmp_path).read_text())
    assert ctl.deliver(config, json.dumps({"date": "2026-11-18", "status": "ok", "ran_at": NOW}), NOW) == 0
    old = {"date": "2026-11-14", "status": "ok", "ran_at": NOW - 4 * DAY}
    assert ctl.deliver(config, json.dumps(old), NOW + 60) == 0
    assert json.loads((tmp_path / "triage.json").read_text())["ok_epoch"] == int(NOW)
    with pytest.raises(ValueError, match="ran_at"):
        ctl.parse_result('{"date": "2026-11-18", "status": "ok"}')


def test_a_launchd_loop_is_held_for_nyxmons_polling(tmp_path: Path) -> None:
    config = json.loads(ctl_config(tmp_path).read_text())
    loop = {"host": "studio", "checked": 3, "loops": [{"label": "x", "runs_since_last_sample": 9, "last_exit": "1"}]}
    clean = {"host": "studio", "checked": 3, "loops": []}

    assert ctl.launchd_report(config, json.dumps(loop), NOW) == 0
    assert ctl.launchd_report(config, json.dumps(clean), NOW + 600) == 0
    assert len(json.loads((tmp_path / "launchd.json").read_text())["loops"]) == 1
    assert ctl.launchd_report(config, json.dumps(clean), NOW + ctl.LOOP_HOLD + 1) == 0
    assert json.loads((tmp_path / "launchd.json").read_text())["loops"] == []


def test_a_fifo_in_the_state_directory_does_not_hang_a_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    os.mkfifo(tmp_path / "fifo")
    with pytest.raises(ctl.Unreadable):
        ctl.read_as("nobody", str(tmp_path / "fifo"))
    assert ctl.read_as("nobody", str(tmp_path / "missing")) == {}
    os.mkfifo(tmp_path / "triage.json")
    config = json.loads(ctl_config(tmp_path).read_text())
    monkeypatch.setattr(ctl, "send", lambda config, message: (True, "delivered"))
    assert ctl.deliver(config, json.dumps({"date": "2026-11-18", "status": "skipped", "message": "x"}), NOW) == 1
    with pytest.raises(ctl.Unreadable):
        ctl._read_regular(str(tmp_path / "fifo"))


def test_untrusted_target_paths_stop_the_deploy_while_planning() -> None:
    result = run_deploy_fake(
        deploy_obs_daily, cfg(), None, responses={**converged(cfg()), "while True:": ["untrusted: /usr/local/lib"]}
    )

    assert not result.succeeded
    assert "not root-only" in str(result.error)


def test_new_launchd_report_recovers_after_a_clock_step(tmp_path: Path) -> None:
    config = json.loads(ctl_config(tmp_path).read_text())
    clean = {"host": "studio", "checked": 2, "loops": []}
    loop = {"label": "old.job", "runs_since_last_sample": 9}
    assert ctl.launchd_report(config, json.dumps({**clean, "loops": [loop]}), NOW + 61) == 0
    status = status_mod.Status(status_config(tmp_path))
    assert status.document(NOW)["launchd"]["age_seconds"] == status_mod.NEVER
    assert ctl.launchd_report(config, json.dumps(clean), NOW) == 0
    section = status.document(NOW)["launchd"]
    assert (section["age_seconds"], section["count"]) == (0, 0)


@pytest.mark.parametrize(
    "stored", [7, {"job": "broken"}, [False, {"last_seen": int(NOW)}, {"label": 3, "last_seen": 0}]]
)
def test_new_launchd_report_replaces_damaged_loops(tmp_path: Path, stored: Any) -> None:
    config = json.loads(ctl_config(tmp_path).read_text())
    (tmp_path / "launchd.json").write_text(json.dumps({"loops": stored}))
    assert ctl.launchd_report(config, json.dumps({"host": "studio", "checked": 2, "loops": []}), NOW) == 0
    section = status_mod.Status(status_config(tmp_path)).document(NOW)["launchd"]
    assert (section["age_seconds"], section["count"]) == (0, 0)


def test_new_launchd_report_keeps_a_damaged_loop_by_its_valid_fields(tmp_path: Path) -> None:
    config = json.loads(ctl_config(tmp_path).read_text())
    seen = int(NOW) - 60
    damaged = {"label": "job", "last_seen": seen, "runs": None, "state": "waiting", "last_exit": 1}
    empty = {"label": "", "last_seen": seen}
    (tmp_path / "launchd.json").write_text(json.dumps({"loops": [damaged, empty]}))
    assert ctl.launchd_report(config, json.dumps({"host": "studio", "checked": 2, "loops": []}), NOW) == 0
    section = status_mod.Status(status_config(tmp_path)).document(NOW)["launchd"]
    assert section["age_seconds"] == 0
    assert section["loops"] == [{"label": "job", "last_seen": seen, "state": "waiting"}]


def test_an_oversized_stored_loop_does_not_hide_a_new_one(tmp_path: Path) -> None:
    config = json.loads(ctl_config(tmp_path).read_text())
    huge = {"label": "old", "last_seen": NOW + 30.0, "state": "x" * (ctl.MAX_STATE // 2)}
    (tmp_path / "launchd.json").write_text(json.dumps({"loops": [huge]}))
    report = {"host": "studio", "checked": 2, "loops": [{"label": "new", "runs_since_last_sample": 9}]}
    assert ctl.launchd_report(config, json.dumps(report), NOW) == 0
    section = status_mod.Status(status_config(tmp_path)).document(NOW)["launchd"]
    assert section["age_seconds"] == 0
    assert [loop["label"] for loop in section["loops"]] == ["new", "old"]


def test_a_stored_future_triage_time_does_not_outlast_the_next_result() -> None:
    now = int(NOW)
    result = {"status": "ok", "ran_at": now - 10}
    assert ctl._ok_epoch(now + 61, result, now) == now - 10
    assert ctl._ok_epoch(now - 5, result, now) == now - 5


def test_each_launchd_loop_is_held_on_its_own(tmp_path: Path) -> None:
    config = json.loads(ctl_config(tmp_path).read_text())

    def report(*labels: str) -> str:
        loops = [{"label": label, "runs_since_last_sample": 9, "last_exit": "1"} for label in labels]
        return json.dumps({"host": "studio", "checked": 3, "loops": loops})

    assert ctl.launchd_report(config, report("a"), NOW) == 0
    assert ctl.launchd_report(config, report("b"), NOW + 600) == 0
    kept = json.loads((tmp_path / "launchd.json").read_text())
    assert [loop["label"] for loop in kept["loops"]] == ["a", "b"]


def test_the_pack_is_read_without_following_links(tmp_path: Path) -> None:
    (tmp_path / "secret.txt").write_text("raw log line")
    (tmp_path / "packs").mkdir()
    (tmp_path / "packs/latest.json").symlink_to(tmp_path / "secret.txt")
    assert ctl.read_pack(str(tmp_path)) is None
    (tmp_path / "packs/latest.json").unlink()
    (tmp_path / "packs/latest.json").write_text('{"date": "x"}')
    assert ctl.read_pack(str(tmp_path)) == b'{"date": "x"}'


def test_the_endpoint_ignores_a_fifo_state_file(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "status.json")
    assert status_mod._read(str(tmp_path / "status.json")) == {}


def test_future_run_times_are_refused(tmp_path: Path) -> None:
    config = json.loads(ctl_config(tmp_path).read_text())
    future = {"date": "2026-11-18", "status": "ok", "ran_at": NOW + DAY}
    assert ctl.deliver(config, json.dumps(future), NOW) == 2
    assert not (tmp_path / "triage.json").exists()


def test_the_trusted_path_check_refuses_a_linked_state_directory(tmp_path: Path) -> None:
    import shlex
    import subprocess as sp

    (tmp_path / "real").mkdir()
    (tmp_path / "state").symlink_to(tmp_path / "real")
    argv = shlex.split(od.trusted_paths_command(cfg(site_path=str(tmp_path / "state"))))
    out = sp.run([*argv[:4], "/usr/bin/env", "--", str(tmp_path / "state")], capture_output=True, text=True)
    assert "untrusted" in out.stdout
    assert str(tmp_path / "state") in out.stdout


def test_series_that_render_alike_are_calculated_apart(tmp_path: Path) -> None:
    def rows(query: str) -> list[dict[str, str]]:
        def row(value: float, when: float, source: str) -> dict[str, str]:
            return {"host": "web", "metric": "host.filesystem_used_ratio", "mountpoint": "/data",
                    "source_instance": source, "_value": str(value), "_time": pack.iso(when)}  # fmt: skip

        if "|> last()" in query or "|> first()" in query:
            return [row(0.92, NOW - 60, "a"), row(0.51, NOW - 60, "b")]
        return []

    section = pack.section_metrics(context(tmp_path, Loki(), rows))

    assert [d["used"] for d in section["filesystems"]] == [0.92]


def test_a_host_without_pid1_lines_is_not_covered(tmp_path: Path) -> None:
    class NoInit(Loki):
        def __call__(self, path: str, params: dict[str, str]) -> Any:
            if path == "query" and 'service="init"' in params.get("query", "") and "sum by (host)" in params["query"]:
                return {"resultType": "vector", "result": []}
            return super().__call__(path, params)

    loki = NoInit()
    loki.restarts = {"web": []}
    result = status_mod.unit_loops(status_config(tmp_path), NOW, loki)
    assert result["no_pid1_hosts"] == ["web"]


def test_a_host_without_systemd_is_neither_a_gap_nor_queried(tmp_path: Path) -> None:
    class InitOnLinux(Loki):
        def __call__(self, path: str, params: dict[str, str]) -> Any:
            query = params.get("query", "")
            if path == "query" and 'service="init"' in query and "sum by (host)" in query:
                return {"resultType": "vector", "result": [{"metric": {"host": "web"}, "value": [0, "5"]}]}
            return super().__call__(path, params)

    loki = InitOnLinux()
    loki.restarts = {"web": [], "studio": [], "db": []}
    config = status_config(tmp_path)
    config["non_systemd_hosts"] = ["studio", "retired"]
    result = status_mod.unit_loops(config, NOW, loki)
    # db is a systemd host without PID 1's lines: still a gap; studio runs launchd.
    assert result["no_pid1_hosts"] == ["db"]
    assert result["non_systemd_hosts"] == ["studio"]
    assert result["hosts"] == 3
    ranged = [p["query"] for path, p in loki.calls if path == "query_range"]
    assert not any('host="studio"' in q for q in ranged)
    assert any('host="db"' in q for q in ranged)

    status = status_mod.Status(config)
    status.loki = InitOnLinux()
    status.loki.restarts = {"web": [], "studio": []}
    status.refresh(NOW)
    assert status.document(NOW)["unit_loops"]["ok"] is True


def test_held_launchd_loops_expire_in_the_endpoint_too(tmp_path: Path) -> None:
    report = {
        "host": "studio",
        "checked": 3,
        "epoch": int(NOW),
        "loops": [{"label": "x", "last_seen": int(NOW - 1790)}],
    }
    (tmp_path / "launchd.json").write_text(json.dumps(report))
    status = status_mod.Status(status_config(tmp_path))
    assert status.document(NOW)["launchd"]["count"] == 1
    assert status.document(NOW + 20)["launchd"]["count"] == 0


def test_provenance_is_parsed_in_loki_not_matched_as_text(tmp_path: Path) -> None:
    loki = Loki()
    pack.volume_by_service(context(tmp_path, loki), "web", NOW)
    queries = [p["query"] for path, p in loki.calls if path == "query"]
    assert any('| json unit="unit" | __error__ = "" | unit != ""' in q for q in queries)
    assert any('| __error__ != "" or unit = "" | drop __error__, __error_details__' in q for q in queries)
    assert '| __error__ = "" | pid="1" | unit="init.scope"' in pack.restart_selector("web", "")


def test_flux_windows_follow_the_packs_clock(tmp_path: Path) -> None:
    seen: list[str] = []

    def record(query: str) -> list[dict[str, str]]:
        seen.append(query)
        return []

    pack.section_metrics(context(tmp_path, Loki(), record))
    assert seen
    assert all("now()" not in q and "-15d" not in q for q in seen)
    assert any(f"stop: {pack.iso(NOW)}" in q for q in seen)


def test_the_token_file_holds_token_and_id_and_the_pack_uses_the_first_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []

    def fake_http(request: Any, timeout: float = 60, max_body: int = 0, wall: bool = False) -> bytes:
        seen.append(request.headers["Authorization"])
        return b""

    (tmp_path / "token").write_text("secret-token\nauth-id\n")
    monkeypatch.setattr(pack, "_http", fake_http)
    pack.flux_client("http://127.0.0.1:1", "org", str(tmp_path / "token"))("buckets()")
    assert seen == ["Token secret-token"]


def test_a_steep_decline_is_a_change_even_below_500_lines_today(tmp_path: Path) -> None:
    loki = Loki()
    for day in range(8):
        loki.volume[NOW - day * DAY] = {"web": {"api": 25.0 if day == 0 else 2000.0}}
    section = pack.section_volume(context(tmp_path, loki), ["web"])
    assert [(c["service"], c["lines_24h"]) for c in section["changed"]] == [("api", 25)]


def test_a_malformed_nyxmon_url_does_not_hide_the_others(tmp_path: Path) -> None:
    import sqlite3

    db = sqlite3.connect(tmp_path / "db.sqlite3")
    db.executescript(
        "create table health_check (id integer primary key, url text, data text, disabled bool);"
        "insert into health_check values (1, 'https://a.example:99999/', '{}', 0), (2, 'https://b.example/', '{}', 0);"
    )
    db.commit()
    db.close()
    assert pack.nyxmon_https_hosts(str(tmp_path / "db.sqlite3")) == ["b.example:443"]


def test_odd_ran_at_values_are_dropped_and_items_trimmed() -> None:
    result = ctl.parse_result(
        json.dumps(
            {"date": "2026-11-18", "status": "skipped", "ran_at": "x" * 1000, "new_items": [{"slug": "a" * 900}]}
        )
    )
    assert result["ran_at"] is None
    assert result["new_items"] == [{"slug": "a" * 200, "title": ""}]


@pytest.mark.parametrize(
    "report",
    [
        {"host": "studio", "checked": True, "loops": []},
        {"host": "studio", "checked": 3, "loops": ["invalid"]},
        {"host": "studio", "checked": 3, "errors": -1, "loops": []},
        {"host": "studio", "checked": 3, "loops": [{"label": "x", "runs_since_last_sample": "9"}]},
    ],
)
def test_malformed_launchd_reports_are_refused(tmp_path: Path, report: dict[str, Any]) -> None:
    config = json.loads(ctl_config(tmp_path).read_text())
    assert ctl.launchd_report(config, json.dumps(report), NOW) == 2
    assert not (tmp_path / "launchd.json").exists()


def test_an_empty_metric_feed_is_a_pack_error(tmp_path: Path) -> None:
    ctx = context(tmp_path, Loki(), lambda q: [])
    pack.section_metrics(ctx)
    assert ctx.errors == ["metrics: 0 series in 15 days, 0 updated within 2 h"]


def test_day_windows_end_at_the_packs_time_of_day(tmp_path: Path) -> None:
    seen: list[str] = []

    def record(query: str) -> list[dict[str, str]]:
        seen.append(query)
        return []

    pack.section_metrics(context(tmp_path, Loki(), record))
    assert any(f"offset: {int(NOW % DAY)}s" in q for q in seen)


def test_a_stalled_launchd_merge_releases_the_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ctl, "READ_TIMEOUT", 0.5)
    monkeypatch.setattr(ctl, "_launchd_merge", lambda *args: __import__("time").sleep(30))
    config = json.loads(ctl_config(tmp_path).read_text())
    report = {"host": "studio", "checked": 3, "loops": []}
    assert ctl.launchd_report(config, json.dumps(report), NOW) == 1
    monkeypatch.undo()
    monkeypatch.setattr(ctl, "LAUNCHD_LOCK", str(tmp_path / "launchd.lock"))
    assert ctl.launchd_report(config, json.dumps(report), NOW) == 0


def test_more_than_twenty_loops_are_counted_and_kept_in_part(tmp_path: Path) -> None:
    config = json.loads(ctl_config(tmp_path).read_text())
    loops = [{"label": f"job{i}", "runs_since_last_sample": 9, "last_exit": "1"} for i in range(25)]
    assert ctl.launchd_report(config, json.dumps({"host": "studio", "checked": 30, "loops": loops}), NOW) == 0
    assert len(json.loads((tmp_path / "launchd.json").read_text())["loops"]) == 25
    assert len(status_mod.Status(status_config(tmp_path)).document(NOW)["launchd"]["loops"]) == 20


def test_loops_beyond_twenty_keep_their_own_history(tmp_path: Path) -> None:
    config = json.loads(ctl_config(tmp_path).read_text())

    def report(start: int) -> str:
        loops = [{"label": f"job{i}", "runs_since_last_sample": 9, "last_exit": "1"} for i in range(start, start + 25)]
        return json.dumps({"host": "studio", "checked": 60, "loops": loops})

    assert ctl.launchd_report(config, report(0), NOW) == 0
    assert ctl.launchd_report(config, report(25), NOW + 60) == 0
    status = status_mod.Status(status_config(tmp_path))
    section = status.document(NOW + 120)["launchd"]
    assert (section["count"], len(section["loops"])) == (50, 20)


def test_no_log_host_is_an_error_and_records_no_baseline(tmp_path: Path) -> None:
    ctx = context(tmp_path, Loki())
    ctx.config["log_hosts"] = ["web"]
    result = pack.build_pack(ctx)
    assert any(e.startswith("log hosts:") for e in result["errors"])
    assert result["logs"]["volume"]["silent_last_hour"] == ["web"]
    assert not (tmp_path / "signatures.json").exists()


def test_a_configured_silent_host_stays_in_the_pack(tmp_path: Path) -> None:
    loki = Loki()
    loki.volume[NOW] = {"web": {"api": 10.0}}
    ctx = context(tmp_path, loki)
    ctx.config["log_hosts"] = ["gone", "web"]
    assert pack.log_hosts(ctx) == ["gone", "web"]


def test_an_oversized_launchd_state_fails_visibly_instead_of_being_erased(tmp_path: Path) -> None:
    config = json.loads(ctl_config(tmp_path).read_text())
    (tmp_path / "launchd.json").write_text(json.dumps({"loops": [], "pad": "x" * (ctl.MAX_STATE + 10)}))
    assert ctl.launchd_report(config, json.dumps({"host": "studio", "checked": 3, "loops": []}), NOW) == 1
    assert len((tmp_path / "launchd.json").read_text()) > ctl.MAX_STATE


def test_merged_launchd_state_stays_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ctl, "MAX_STORED_LOOPS", 30)
    config = json.loads(ctl_config(tmp_path).read_text())
    for round_ in range(3):
        loops = [{"label": f"j{round_}-{i}", "runs_since_last_sample": 9, "last_exit": "1"} for i in range(30)]
        assert ctl.launchd_report(config, json.dumps({"host": "s", "checked": 99, "loops": loops}), NOW + round_) == 0
    kept = json.loads((tmp_path / "launchd.json").read_text())["loops"]
    assert len(kept) == 30
    assert all(loop["label"].startswith("j2-") for loop in kept)


def test_a_lone_surrogate_cannot_stop_signature_analysis(tmp_path: Path) -> None:
    loki = Loki()
    raw = '{"message":"boom failed \\ud800 here","unit":"app.service"}'
    loki.problem = {"web": [(NOW - 100 - i, raw) for i in range(4)]}
    section = pack.section_signatures(context(tmp_path, loki), ["web"])
    assert section["new_total"] == 1


def test_the_url_a_json_metrics_check_really_fetches_is_probed(tmp_path: Path) -> None:
    import sqlite3

    db = sqlite3.connect(tmp_path / "db.sqlite3")
    db.executescript(
        "create table health_check (id integer primary key, url text, data text, disabled bool);"
        "insert into health_check values (1, 'https://shown.example/', '{\"url\": \"https://real.example/x\"}', 0);"
    )
    db.commit()
    db.close()
    assert pack.nyxmon_https_hosts(str(tmp_path / "db.sqlite3")) == ["shown.example:443", "real.example:443"]


def test_an_empty_or_oversized_queue_file_is_unreadable_not_missing(tmp_path: Path) -> None:
    (tmp_path / "empty.json").write_text("")
    with pytest.raises(ctl.Unreadable, match="empty"):
        ctl.read_as("nobody", str(tmp_path / "empty.json"))
    (tmp_path / "big.json").write_text("{}" + " " * (ctl.MAX_STATE + 10))
    with pytest.raises(ctl.Unreadable, match="larger"):
        ctl.read_as("nobody", str(tmp_path / "big.json"))


def test_huge_counts_are_refused_and_merged_state_stays_small(tmp_path: Path) -> None:
    config = json.loads(ctl_config(tmp_path).read_text())
    huge = {"host": "s", "checked": 10**12, "loops": []}
    assert ctl.launchd_report(config, json.dumps(huge), NOW) == 2
    loops = [{"label": "x" * 120 + str(i), "runs_since_last_sample": 9, "last_exit": "1"} for i in range(500)]
    for round_ in range(4):
        report = {
            "host": "s",
            "checked": 999,
            "loops": [{**loop, "label": f"{round_}{loop['label']}"} for loop in loops],
        }
        assert ctl.launchd_report(config, json.dumps(report), NOW + round_) == 0
    assert (tmp_path / "launchd.json").stat().st_size <= ctl.MAX_STATE


def test_volume_groups_trusted_lines_by_their_full_unit(tmp_path: Path) -> None:
    loki = Loki()
    pack.volume_by_service(context(tmp_path, loki), "web", NOW)
    queries = [p["query"] for path, p in loki.calls if path == "query"]
    assert any(q.startswith("sum by (unit)") for q in queries)
    assert any(q.startswith("sum by (service)") and 'or unit = ""' in q for q in queries)


def test_a_failing_host_keeps_the_other_hosts_loops(tmp_path: Path) -> None:
    class OneDown(Loki):
        def __call__(self, path: str, params: dict[str, str]) -> Any:
            if path == "query_range" and 'host="db"' in params.get("query", ""):
                raise RuntimeError("timed out")
            return super().__call__(path, params)

    loki = OneDown()
    loki.restarts = {"web": [(NOW - 10, pid1("c.service: Start request repeated too quickly."))], "db": []}
    result = status_mod.unit_loops(status_config(tmp_path), NOW, loki)
    assert result["count"] == 1
    assert result["failed_hosts"]


@pytest.mark.parametrize("broken_host", ["a", "z"])
@pytest.mark.parametrize(
    "broken",
    [
        {},
        {"resultType": "streams"},
        {"resultType": "matrix", "result": []},
        {"resultType": "streams", "result": {}},
        {"resultType": "streams", "result": [None]},
        {"resultType": "streams", "result": [{"stream": {}}]},
    ],
)
def test_incomplete_restart_stream_keeps_peer_loop(tmp_path: Path, broken_host: str, broken: Any) -> None:
    _check_partial_restart_cache(tmp_path, broken_host, broken)


@pytest.mark.parametrize("values", [None, {}, [["1"]], ["12"], [["bad", "text"]], [["1", None]]])
def test_malformed_restart_rows_keep_peer_loop(tmp_path: Path, values: Any) -> None:
    for host in ("a", "z"):
        _check_partial_restart_cache(
            tmp_path, host, {"resultType": "streams", "result": [{"stream": {"host": host}, "values": values}]}
        )


def _check_partial_restart_cache(tmp_path: Path, broken_host: str, broken: Any) -> None:
    loki = Loki()
    loki.restarts = {broken_host: [], "peer": [(NOW - 10, pid1("c.service: Start request repeated too quickly."))]}

    def partial(path: str, params: dict[str, str]) -> Any:
        if path == "query_range" and f'host="{broken_host}"' in params["query"]:
            return broken
        return loki(path, params)

    config = status_config(tmp_path)
    config["log_hosts"] = list(loki.restarts)
    status = status_mod.Status(config)
    status.loki = partial
    status.refresh(NOW)
    result = status.document(NOW)["unit_loops"]
    assert result["count"] == 1
    assert [(entry["host"], entry["unit"]) for entry in result["loops"]] == [("peer", "c.service")]
    assert (result["ok"], result["failed_hosts"], result["error"]) == (False, [broken_host], None)

    status.loki = loki  # The recovered host answers with a valid empty result.
    status.refresh(NOW + 1)
    result = status.document(NOW + 1)["unit_loops"]
    assert (result["ok"], result["failed_hosts"], result["count"]) == (True, [], 1)


@pytest.mark.parametrize(
    "broken",
    [
        {},
        {"result": []},
        {"resultType": "streams", "result": [{"stream": {"host": "web"}, "values": []}]},
        {"resultType": "vector", "result": [{"stream": {"host": "web"}}]},
        {"resultType": "vector", "result": [{"metric": {"host": "web"}}]},
    ],
)
def test_malformed_host_discovery_is_an_error_not_an_empty_host_list(tmp_path: Path, broken: Any) -> None:
    loki = Loki()
    loki.restarts = {"web": []}

    def malformed(path: str, params: dict[str, str]) -> Any:
        return broken if path == "query" and "[86400s]" in params["query"] else loki(path, params)

    status = status_mod.Status({**status_config(tmp_path), "log_hosts": ["web"]})
    status.loki = malformed
    status.refresh(NOW)
    result = status.document(NOW)["unit_loops"]
    assert result["ok"] is False
    assert result["error"]


def test_long_launchd_labels_stay_distinct(tmp_path: Path) -> None:
    config = json.loads(ctl_config(tmp_path).read_text())
    loops = [{"label": "x" * 250 + suffix, "runs_since_last_sample": 9, "last_exit": "1"} for suffix in "ab"]
    assert ctl.launchd_report(config, json.dumps({"host": "s", "checked": 2, "loops": loops}), NOW) == 0
    assert len(json.loads((tmp_path / "launchd.json").read_text())["loops"]) == 2


def test_an_oversized_loki_answer_narrows_the_window(tmp_path: Path) -> None:
    calls: list[tuple[float, float]] = []

    def huge(path: str, params: dict[str, str]) -> Any:
        calls.append((int(params["start"]) / NS, int(params["end"]) / NS))
        raise pack.TooLarge("too big")

    ctx = context(tmp_path, huge)
    assert pack.problem_lines(ctx, "web", NOW - 6 * 3600, NOW) == []
    assert len(calls) > 1
    assert any("too large" in note for note in ctx.notes)


@pytest.mark.parametrize("wrapped", [False, True])
def test_a_connection_loki_closes_without_an_answer_is_dropped(monkeypatch: pytest.MonkeyPatch, wrapped: bool) -> None:
    import http.client
    import urllib.error

    def closed(request: Any, timeout: float) -> Any:
        error = http.client.RemoteDisconnected("Remote end closed connection without response")
        raise urllib.error.URLError(error) if wrapped else error

    monkeypatch.setattr(pack.urllib.request, "urlopen", closed)
    with pytest.raises(pack.Dropped, match="unreachable: Remote end closed"):
        pack.loki_client("http://loki")("query_range", {})


def test_a_refused_connection_still_fails_the_section(monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(request: Any, timeout: float) -> Any:
        raise ConnectionRefusedError(61, "Connection refused")

    monkeypatch.setattr(pack.urllib.request, "urlopen", refused)
    with pytest.raises(RuntimeError) as caught:
        pack.loki_client("http://loki")("query_range", {})
    assert not isinstance(caught.value, pack.TooLarge)


def test_a_window_loki_does_not_answer_is_split_and_the_rest_is_read(tmp_path: Path) -> None:
    loki = Loki()
    loki.problem = {"web": [(NOW - 3600 * h - 30, journald("boom failed")) for h in range(6)]}
    calls: list[tuple[float, float]] = []

    def dropping(path: str, params: dict[str, str]) -> Any:
        if path == "query_range" and "|~" in params["query"]:
            start, end = int(params["start"]) / NS, int(params["end"]) / NS
            calls.append((start, end))
            # Loki drops every answer that covers the newest half hour.
            if end > NOW - 1800:
                raise pack.Dropped("unreachable: Remote end closed connection without response")
        return loki(path, params)

    ctx = context(tmp_path, dropping)
    found = pack.problem_lines(ctx, "web", NOW - 6 * 3600, NOW)

    assert len(found) == 5  # the line inside the unanswered newest window is the one missing
    assert len(calls) > 2
    assert any("connection closed without an answer" in note for note in ctx.notes)
    assert ctx.skipped_windows == 3  # the three 11-minute windows that end in the newest half hour


def test_an_unanswered_window_keeps_the_day_out_of_the_baseline_without_failing_the_section(
    tmp_path: Path,
) -> None:
    loki = Loki()
    loki.problem = {"web": [(NOW - 100 - i, journald("brand new failure in worker 7")) for i in range(5)]}

    def dropping(path: str, params: dict[str, str]) -> Any:
        if path == "query_range" and "|~" in params["query"] and int(params["end"]) / NS > NOW - 60:
            raise pack.Dropped("unreachable: Remote end closed connection without response")
        return loki(path, params)

    ctx = context(tmp_path, dropping)
    section = pack.section_signatures(ctx, ["web"])

    assert isinstance(section, dict)
    assert pack.day_of(NOW) not in json.loads((tmp_path / "signatures.json").read_text())["covered_days"]
    assert any("today incomplete" in e and "not answered" in e for e in ctx.errors)


def test_a_loki_that_answers_no_problem_query_fails_the_section_after_a_bounded_number(tmp_path: Path) -> None:
    calls = 0

    def outage(path: str, params: dict[str, str]) -> Any:
        nonlocal calls
        if path == "query_range":
            calls += 1
            raise pack.Dropped("unreachable: Remote end closed connection without response")
        return Loki()(path, params)

    with pytest.raises(RuntimeError, match="windows not answered; giving up"):
        pack.section_signatures(context(tmp_path, outage), ["web"])
    assert calls == pack.MAX_DROPPED + 1


def test_a_pass_that_gives_up_keeps_the_backfilled_days_it_read_completely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pack, "MAX_DROPPED", 3)
    loki = Loki()

    def dropping(path: str, params: dict[str, str]) -> Any:
        if path == "query_range" and int(params["end"]) / NS > NOW - 1.5 * DAY:
            raise pack.Dropped("unreachable: Remote end closed connection without response")
        return loki(path, params)

    expired = pack.day_of(NOW - 40 * DAY)
    key = pack.signature_key("web", "app.service", "old failure")
    store = {"schema": 2, "signatures": {key: {"days": {expired: 3}}}, "covered_days": [expired]}
    (tmp_path / "signatures.json").write_text(json.dumps(store))
    ctx = context(tmp_path, dropping)
    ctx.activity = {"web": {pack.day_of(NOW - back * DAY): True for back in range(8)}}

    with pytest.raises(RuntimeError, match="giving up"):
        pack.section_signatures(ctx, ["web"])
    stored = json.loads((tmp_path / "signatures.json").read_text())
    # The completely read day is kept, the expired one is pruned, and the activity is merged.
    assert stored["covered_days"] == [pack.day_of(NOW - 2 * DAY)]
    assert stored["signatures"] == {}
    assert stored["host_active"]["web"] == sorted(pack.day_of(NOW - back * DAY) for back in range(8))


def test_the_problem_line_limit_leaves_the_unit_restart_limit_alone() -> None:
    assert pack.PROBLEM_LINES * 1200 < 4 * 1024 * 1024
    assert pack.MAX_LINES == 5000


def test_a_day_with_a_skipped_window_stays_out_of_the_baseline(tmp_path: Path) -> None:
    def huge(path: str, params: dict[str, str]) -> Any:
        if path == "query_range":
            raise pack.TooLarge("too big")
        return Loki()(path, params)

    ctx = context(tmp_path, huge)
    section = pack.section_signatures(ctx, ["web"])

    assert section["baseline_days"] == 0
    stored = json.loads((tmp_path / "signatures.json").read_text())
    assert stored["covered_days"] == []
    assert any("incomplete" in e for e in ctx.errors)


@pytest.mark.parametrize("log_lines", [20, 1000], ids=["checks-longest", "logs-longest"])
def test_a_trimmed_pack_keeps_every_nyxmon_check(log_lines: int) -> None:
    checks = [{"service": "s", "check": f"check {i}", "failing": ["$.a", "$.b"]} for i in range(100)]
    big: dict[str, Any] = {"errors": [], "logs": {"x": ["y" * 100] * log_lines}, "nyxmon_not_ok": list(checks)}

    pack.fit_pack(big, limit=11_000)

    assert big["errors"] == ["pack: lists trimmed to fit 11000 bytes"]
    assert big["nyxmon_not_ok"] == checks


def test_an_oversized_pack_is_trimmed_and_flagged() -> None:
    big = {"errors": [], "metrics": {"filesystems": [{"series": "x" * 1000} for _ in range(100)]}}
    pack.fit_pack(big, limit=20_000)
    assert len(json.dumps(big)) <= 20_000
    assert big["errors"] == ["pack: lists trimmed to fit 20000 bytes"]


def test_a_pack_that_cannot_be_trimmed_becomes_an_error_pack() -> None:
    big: dict[str, Any] = {
        "schema": 1,
        "date": "d",
        "generated_at": "t",
        "errors": [],
        "metrics": {"x": ["y" * 50_000]},
    }
    pack.fit_pack(big, limit=20_000)
    assert len(json.dumps(big)) <= 20_000
    assert big["errors"][-1].startswith("pack: larger than 20000 bytes")
    assert "metrics" not in big


def test_a_window_still_at_the_line_limit_keeps_the_day_out_of_the_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pack, "PROBLEM_LINES", 2)
    monkeypatch.setattr(pack, "MAX_SPLIT", 0)
    loki = Loki()
    # Four loud streams: after leaving out MAX_CROWDING (3) of them, the fourth still fills the window.
    loki.problem = {"web": [(NOW - 100 - i, journald("boom failed"), f"svc{i % 4}") for i in range(16)]}
    ctx = context(tmp_path, loki)
    pack.section_signatures(ctx, ["web"])
    assert pack.day_of(NOW) not in json.loads((tmp_path / "signatures.json").read_text())["covered_days"]
    assert any("today incomplete" in e and "line limit" in e for e in ctx.errors)
    assert any("2-line limit reached" in note and "sampled" in note for note in ctx.notes)


def test_a_loud_stream_is_sampled_and_the_others_read_in_full(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pack, "PROBLEM_LINES", 5)
    monkeypatch.setattr(pack, "MAX_SPLIT", 0)
    loki = Loki()
    loki.honour_limit = True
    storm = [
        (NOW - 10 - i, journald("Replication failed for object", unit="rustfs.service"), "rustfs") for i in range(50)
    ]
    # Older than the storm: a newest-first answer at the limit never reaches it.
    quiet = [(NOW - 5 * 3600 - i, journald("disk error on sda", unit="smartd.service"), "smartd") for i in range(3)]
    loki.problem = {"fractal": storm + quiet}
    ctx = context(tmp_path, loki)

    section = pack.section_signatures(ctx, ["fractal"])

    templates = {(e["source"], e["template"]): e["count"] for e in section["new"]}
    assert templates[("smartd.service", "disk error on sda")] == 3
    # The storm's count is what the sample held: a lower bound.
    assert 0 < templates[("rustfs.service", "Replication failed for <id>")] <= 5
    assert not [e for e in ctx.errors if "incomplete" in e]
    assert pack.day_of(NOW) in json.loads((tmp_path / "signatures.json").read_text())["covered_days"]
    assert any(
        note.startswith('fractal: service="rustfs" filled ') and "lower-bound counts" in note for note in ctx.notes
    )
    assert any('service!="rustfs"' in c[1]["query"] for c in loki.calls if c[0] == "query_range")


def test_streams_without_a_service_label_are_left_out_together(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pack, "PROBLEM_LINES", 2)
    monkeypatch.setattr(pack, "MAX_SPLIT", 0)
    queries = []

    def loki(path: str, params: dict[str, str]) -> Any:
        queries.append(params["query"])
        line = journald("boom failed")
        if 'service!=""' in params["query"]:
            return {"result": [{"stream": {"host": "web", "service": "worker\U0001f600"}, "values": [["1", line]]}]}
        return {"result": [{"stream": {"host": "web"}, "values": [["1", line], ["2", line]]}]}

    ctx = context(tmp_path, loki)
    assert len(pack.problem_lines(ctx, "web", NOW - 600, NOW)) == 3
    assert ctx.skipped_windows == 0
    assert ctx.crowded[("web", "")] == 1


def test_a_service_matcher_keeps_utf_8(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pack, "PROBLEM_LINES", 1)
    loki = Loki()
    ctx = context(tmp_path, loki)
    pack._problem_answer(ctx, "web", NOW - 600, NOW, ["worker\U0001f600"])
    assert 'service!="worker\U0001f600"' in loki.calls[0][1]["query"]


def test_a_label_left_out_that_comes_back_is_not_counted_twice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pack, "PROBLEM_LINES", 2)
    monkeypatch.setattr(pack, "MAX_SPLIT", 0)

    def loki(path: str, params: dict[str, str]) -> Any:
        line = journald("boom failed")
        # Loki still returns ``api`` lines: the label is structured metadata on another stream.
        values = [["1", line]] if 'service!="api"' in params["query"] else [["1", line], ["2", line]]
        return {"result": [{"stream": {"host": "web", "service": "api"}, "values": values}]}

    ctx = context(tmp_path, loki)
    assert len(pack.problem_lines(ctx, "web", NOW - 600, NOW)) == 2
    assert ctx.skipped_windows == 0


def test_a_window_read_again_without_a_loud_stream_may_still_be_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pack, "PROBLEM_LINES", 2)
    monkeypatch.setattr(pack, "MAX_SPLIT", 0)
    calls = []

    def loki(path: str, params: dict[str, str]) -> Any:
        calls.append(params["query"])
        if "service!=" in params["query"]:
            raise pack.Dropped("closed")
        line = journald("boom failed")
        return {"result": [{"stream": {"host": "web", "service": "loud"}, "values": [["1", line], ["2", line]]}]}

    ctx = context(tmp_path, loki)
    assert pack.problem_lines(ctx, "web", NOW - 600, NOW) == []
    assert ctx.skipped_windows == 1
    assert ctx.dropped_windows == 1
    assert not ctx.crowded  # the skipped window reports no sample
    assert any("connection closed without an answer" in note for note in ctx.notes)


def test_a_new_host_is_not_measured_against_days_before_it_shipped(tmp_path: Path) -> None:
    old_days = [pack.day_of(NOW - d * DAY) for d in range(19, 0, -1)]
    key = pack.signature_key("new", "app.service", "boom failed")
    store = {"schema": 2, "signatures": {key: {"days": {old_days[-1]: 60}}}, "covered_days": old_days}
    (tmp_path / "signatures.json").write_text(json.dumps(store))
    loki = Loki()
    loki.problem = {"new": [(NOW - 100 - i, journald("boom failed")) for i in range(60)]}

    def run(inactive_before: bool) -> list[Any]:
        (tmp_path / "signatures.json").write_text(json.dumps(store))
        ctx = context(tmp_path, loki)
        ctx.config["backfill_days"] = 0
        # logs.volume saw the host only from yesterday on (or on every day).
        ctx.activity = {"new": {day: not inactive_before or day == old_days[-1] for day in old_days}}
        return list(pack.section_signatures(ctx, ["new"])["surging"])

    assert run(inactive_before=True) == []
    assert run(inactive_before=False) != []  # an established host with a jump does surge


def test_the_most_urgent_filesystems_survive_the_cap(tmp_path: Path) -> None:
    def rows(query: str) -> list[dict[str, str]]:
        def row(mount: str, value: float) -> dict[str, str]:
            return {"host": "web", "metric": "host.filesystem_used_ratio", "mountpoint": mount,
                    "_value": str(value), "_time": pack.iso(NOW - 60)}  # fmt: skip

        if "|> last()" in query or "|> first()" in query:
            return [row("/a", 0.86), row("/b", 0.999)]
        return []

    ctx = context(tmp_path, Loki(), rows)
    ctx.config["caps"]["series"] = 1
    assert [d["used"] for d in pack.section_metrics(ctx)["filesystems"]] == [0.999]


def test_an_invisible_message_is_refused() -> None:
    with pytest.raises(ValueError, match="visible"):
        ctl.parse_result(json.dumps({"date": "2026-11-18", "status": "skipped", "message": chr(0x200B)}))


# -- raw lines for the triage (owner decision 2026-11-19) ------------------------------------------


def test_new_templates_carry_raw_example_lines(tmp_path: Path) -> None:
    loki = Loki()
    loki.problem = {
        "web": [(NOW - 10 - i, journald(f"upload of /srv/{i}.bin failed for bob " + "x" * 500)) for i in range(5)]
    }

    signatures = pack.section_signatures(context(tmp_path, loki), ["web"])

    examples = signatures["new"][0]["examples"]
    assert len(examples) == pack.EXAMPLES
    assert examples[0].startswith("upload of /srv/0.bin failed for bob")
    assert len(examples[0]) == pack.EXAMPLE_CHARS
    store = json.loads((tmp_path / "signatures.json").read_text())
    assert "bob" not in json.dumps(store)  # the baseline keeps counts only


class SampleLoki:
    """Lines per (host, service) for ``logs.samples``."""

    def __init__(self, lines: dict[tuple[str, str], list[tuple[float, str]]], broken: str = "") -> None:
        self.lines = lines
        self.broken = broken
        self.calls: list[dict[str, str]] = []

    def __call__(self, path: str, params: dict[str, str]) -> Any:
        query = params["query"]
        host = query.split('host="')[1].split('"')[0]
        if path == "query":
            counts = {s: len(v) for (h, s), v in self.lines.items() if h == host}
            return {"result": [{"metric": {"service": s}, "value": [0, str(c)]} for s, c in counts.items()]}
        self.calls.append(params)
        service = query.split('service="')[1].split('"')[0]
        if service == self.broken:
            raise RuntimeError("HTTP 500: boom")
        start, end, limit = int(params["start"]) / NS, int(params["end"]) / NS, int(params["limit"])
        found = sorted((t for t in self.lines[(host, service)] if start <= t[0] < end), reverse=True)[:limit]
        stream = {"host": host, "service": service, "level": "info"}
        return {"result": [{"stream": stream, "values": [[str(int(t * NS)), raw] for t, raw in found]}]}


def test_samples_show_every_service_at_any_level_grouped_with_raw_examples(tmp_path: Path) -> None:
    lines = {
        ("web", "nginx"): [(NOW - 60 - i, journald(f"GET /page/{i} 200")) for i in range(40)]
        + [(NOW - 5000, journald("worker pid 4711 exited on signal 11"))],
        ("web", "quiet"): [(NOW - 7200, json.dumps({"message": "token rotated", "level": "info"}))],
        ("db", "postgres"): [(NOW - 300, "plain text checkpoint complete")],
    }
    ctx = context(tmp_path, SampleLoki(lines))

    section = pack.section_samples(ctx, ["db", "web"])

    by_name = {(s["host"], s["service"]): s for s in section["services"]}
    assert list(by_name) == [("db", "postgres"), ("web", "nginx"), ("web", "quiet")]
    nginx = by_name[("web", "nginx")]
    assert (nginx["lines_24h"], nginx["sampled"], nginx["groups"]) == (41, 41, 2)
    assert nginx["lines"][0].endswith("n=40 info GET /page/0 200")
    assert nginx["lines"][1].endswith("n=1 info worker pid 4711 exited on signal 11")
    assert by_name[("web", "quiet")]["lines"][0].endswith("n=1 info token rotated")
    assert by_name[("db", "postgres")]["lines"][0].endswith("plain text checkpoint complete")
    assert section["detail"] == {"top": 6, "rare": 3, "chars": 400}


def test_samples_read_each_window_up_to_the_limit(tmp_path: Path) -> None:
    loki = SampleLoki({("web", "app"): [(NOW - 60 * i, journald(f"event {i}")) for i in range(1, 1400)]})
    ctx = context(tmp_path, loki)
    ctx.config["sample_lines_per_window"] = 10

    section = pack.section_samples(ctx, ["web"])

    assert len(loki.calls) == 4
    assert {c["limit"] for c in loki.calls} == {"10"}
    assert section["services"][0]["sampled"] == 40


def test_samples_shrink_their_detail_to_the_budget(tmp_path: Path) -> None:
    lines = {
        ("web", f"svc{n}"): [(NOW - 60 - i, journald(f"message kind {chr(97 + i)} " + "y" * 600)) for i in range(9)]
        for n in range(20)
    }
    ctx = context(tmp_path, SampleLoki(lines))
    ctx.config["sample_budget_bytes"] = 20_000

    section = pack.section_samples(ctx, ["web"])

    assert len(json.dumps(section["services"]).encode()) <= 20_000
    assert section["detail"]["top"] < 6
    assert len(section["services"]) == 20


def test_a_failing_service_sample_is_an_error_and_the_rest_stays(tmp_path: Path) -> None:
    lines = {("web", "good"): [(NOW - 60, journald("fine"))], ("web", "bad"): [(NOW - 60, journald("x"))]}
    ctx = context(tmp_path, SampleLoki(lines, broken="bad"))

    section = pack.section_samples(ctx, ["web"])

    entries = {s["service"]: s for s in section["services"]}
    assert entries["bad"]["error"] == "not (completely) read"
    assert entries["good"]["lines"][0].endswith("fine")
    assert ctx.errors == ["logs.samples: web bad: RuntimeError: HTTP 500: boom"]


# -- drill-down queries ----------------------------------------------------------------------------


class QueryLoki:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str]]] = []

    def __call__(self, path: str, params: dict[str, str]) -> Any:
        self.calls.append((path, params))
        if "rate(" in params["query"]:
            return {"resultType": "matrix", "result": [{"metric": {"host": "web"}, "values": [[NOW - 60, "1.5"]]}]}
        return {
            "resultType": "streams",
            "result": [
                {
                    "stream": {"host": "web", "service": "app", "level": "info"},
                    "values": [
                        [str(int((NOW - 10) * NS)), journald("second line, password=hunter2", "app")],
                        [str(int((NOW - 20) * NS)), "plain first line"],
                    ],
                }
            ],
        }


def run_queries(specs: Any, capsys: pytest.CaptureFixture[str], **clients: Any) -> tuple[int, Any]:
    clients = {"loki": QueryLoki(), "flux": lambda q: [], **clients}
    code = ctl.queries({"influx": {"bucket": "graphyard"}}, json.dumps(specs), NOW, clients)
    out = capsys.readouterr().out
    return code, json.loads(out) if out else None


def test_log_queries_return_raw_records_in_time_order(capsys: pytest.CaptureFixture[str]) -> None:
    loki = QueryLoki()
    spec = {"kind": "loki", "query": '{host="web"} |= "line"', "start": "-2h", "limit": 50}

    code, answer = run_queries({"queries": [spec]}, capsys, loki=loki)

    assert code == 0
    result = answer["results"][0]
    assert result["lines"] == [
        "2026-11-18T11:06:20Z web/app info plain first line",
        "2026-11-18T11:06:30Z web/app info second line, password=hunter2"
        ' | {"syslog_identifier":"app","host":"h","pid":"77","unit":"app.service"}',
    ]
    path, params = loki.calls[0]
    assert (path, params["limit"]) == ("query_range", "50")
    assert int(params["end"]) - int(params["start"]) == 2 * 3600 * NS


def test_metric_queries_return_series(capsys: pytest.CaptureFixture[str]) -> None:
    spec = {"kind": "loki", "query": 'sum(rate({host="web"}[5m]))', "start": "-1d", "step": 300}
    _code, answer = run_queries({"queries": [spec]}, capsys)
    assert answer["results"][0]["series"] == [{"metric": {"host": "web"}, "values": [["2026-11-18T11:05:40Z", "1.5"]]}]


def test_a_long_series_keeps_its_newest_points_within_the_budget(capsys: pytest.CaptureFixture[str]) -> None:
    def loki(path: str, params: dict[str, str]) -> Any:
        values = [[NOW - 60 * i, str(i) * 30] for i in range(1000, 0, -1)]
        return {"resultType": "matrix", "result": [{"metric": {"host": "web"}, "values": values}]}

    spec = {"kind": "loki", "query": 'sum(rate({host="web"}[5m]))', "start": "-1d", "step": 60}
    _code, answer = run_queries({"queries": [spec]}, capsys, loki=loki)

    result = answer["results"][0]
    points = result["series"][0]["values"]
    assert 0 < len(points) < 1000
    assert result["points_cut"] == 1000 - len(points)
    assert points[-1][1] == "1" * 30  # the newest point stays
    assert len(json.dumps(result["series"]).encode()) <= ctl.MAX_RESULT


def test_influx_queries_are_built_from_a_selector(capsys: pytest.CaptureFixture[str]) -> None:
    seen: list[str] = []

    def flux(query: str) -> list[dict[str, str]]:
        seen.append(query)
        return [{"_time": "t", "_value": "1.5", "metric": "host.load5", "table": "0", "_field": "value"}]

    specs = [
        {"kind": "influx", "query": "metric=host.load5 subject_id=fractal", "start": "-3d", "fn": "max"},
        {"kind": "influx_series", "query": "metric=~^host\\.temp subject_id!=atlas", "start": "-1d"},
    ]
    _code, answer = run_queries({"queries": specs}, capsys, flux=flux)

    assert answer["results"][0]["rows"] == [{"_time": "t", "_value": "1.5", "metric": "host.load5"}]
    aggregated, latest = seen
    assert aggregated.startswith(
        'from(bucket: "graphyard") |> range(start: 2026-11-15T11:06:40.000000Z, stop: 2026-11-18T11:06:40.000000Z)'
    )
    assert 'r["metric"] == "host.load5" and r["subject_id"] == "fractal"' in aggregated
    assert "aggregateWindow(every: 519s, fn: max, createEmpty: false)" in aggregated
    assert 'r["metric"] =~ /^host\\.temp/ and r["subject_id"] != "atlas"' in latest
    assert latest.endswith("|> last() |> group()")


@pytest.mark.parametrize(
    ("spec", "reason"),
    [
        ({"kind": "loki", "query": "{}", "limit": 5000}, "limit must be"),
        ({"kind": "loki", "query": "{}", "start": "-40d"}, "at most 31 days"),
        ({"kind": "influx", "query": "metric=host.load5", "start": "-60d"}, "at most 31 days"),
        ({"kind": "loki", "query": "{}", "start": "yesterday"}, "unreadable time"),
        ({"kind": "loki", "query": ""}, "non-empty string"),
        ({"kind": "flux", "query": 'from(bucket: "b")'}, '"kind"'),
        ({"kind": "influx", "query": 'metric=x") |> to(bucket: "y'}, "unreadable selector term"),
        ({"kind": "influx", "query": "metric=~a/b"}, "unreadable selector term"),
        ({"kind": "influx", "query": "metric=~a\\sb"}, "backslashes other than"),
        ({"kind": "influx", "query": "metric=~a\\\\.d"}, "backslashes other than"),
        ({"kind": "influx", "query": "metric=~("}, "bad regex"),
        ({"kind": "influx", "query": "metric=x", "fn": "drop"}, "fn must be one of"),
        ({"kind": "influx", "query": "metric x"}, "unreadable selector term"),
        ({"kind": "influx", "query": "metric=${string(v: 1)}"}, "unreadable selector term"),
        ({"kind": "influx", "query": 'metric=a"b'}, "unreadable selector term"),
        ({"kind": "influx", "query": "metric=a\\b"}, "unreadable selector term"),
    ],
)
def test_unsafe_or_unbounded_queries_are_refused(
    spec: dict[str, Any], reason: str, capsys: pytest.CaptureFixture[str]
) -> None:
    ran: list[str] = []

    def flux(query: str) -> list[dict[str, str]]:
        ran.append(query)
        return []

    _code, answer = run_queries({"queries": [spec]}, capsys, flux=flux)
    assert reason in answer["results"][0]["error"]
    assert answer["results"][0]["error"].startswith("refused")
    assert ran == []


def test_influx_rows_are_bounded_and_one_failure_does_not_cost_the_others(capsys: pytest.CaptureFixture[str]) -> None:
    rows = [{"_time": f"t{i}", "_value": "x" * 100, "table": "0", "result": "_result"} for i in range(1000)]

    def flux(query: str) -> list[dict[str, str]]:
        if "boom" in query:
            raise RuntimeError("HTTP 400: bad query")
        return rows

    specs = [{"kind": "influx", "query": "metric=a"}, {"kind": "influx", "query": "metric=boom"}]
    _code, answer = run_queries({"queries": specs}, capsys, flux=flux)

    first, second = answer["results"]
    assert first["rows"][0] == {"_time": "t0", "_value": "x" * 100}
    assert first["cut"] > 0
    assert len(json.dumps(first["rows"]).encode()) <= ctl.MAX_RESULT
    assert second["error"] == "RuntimeError: HTTP 400: bad query"


@pytest.mark.parametrize("raw", ["not json", "{}", json.dumps({"queries": []}), json.dumps({"queries": [{}] * 11})])
def test_unusable_query_input_exits_2(raw: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert ctl.queries({}, raw, NOW, {"loki": QueryLoki(), "flux": lambda q: []}) == 2


def test_queries_stop_starting_after_the_deadline(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ctl, "QUERY_DEADLINE", -1)
    _code, answer = run_queries({"queries": [{"kind": "loki", "query": "{}"}]}, capsys)
    assert answer["results"][0]["error"].startswith("not run")


def test_a_lone_surrogate_in_a_query_answer_is_escaped(capsys: pytest.CaptureFixture[str]) -> None:
    def loki(path: str, params: dict[str, str]) -> Any:
        raw = '{"message":"bad \\udc80 byte"}'
        return {"resultType": "streams", "result": [{"stream": {"host": "h"}, "values": [[str(int(NOW * NS)), raw]]}]}

    _code, answer = run_queries({"queries": [{"kind": "loki", "query": "{}"}]}, capsys, loki=loki)
    assert answer["results"][0]["lines"][0].endswith("bad \\udc80 byte")


def test_the_query_action_drops_to_nyxmon_before_reading_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    dropped: list[str] = []
    monkeypatch.setattr(ctl, "drop_privileges", dropped.append)
    seen: list[str] = []

    def queries(config: dict[str, Any], raw: str, now: float) -> int:
        seen.append(raw)
        return 0

    monkeypatch.setattr(ctl, "queries", queries)
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO('{"queries": []}'))

    assert ctl.main(["--config", str(ctl_config(tmp_path)), "query"]) == 0
    assert dropped == ["nyxmon"]
    assert seen == ['{"queries": []}']


def test_a_hanging_query_is_abandoned_at_the_wall_clock_limit(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ctl, "QUERY_TIMEOUT", -4.7)  # joins for 0.3 s
    release = threading.Event()
    answered = threading.Event()

    def loki(path: str, params: dict[str, str]) -> Any:
        release.wait(60)  # a server that keeps trickling
        answered.set()

    specs = [{"kind": "loki", "query": "{}"}, {"kind": "influx", "query": "metric=a"}]
    _code, answer = run_queries({"queries": specs}, capsys, loki=loki)

    abandoned = not answered.is_set()
    release.set()
    assert abandoned
    assert answer["results"][0]["error"].startswith("no answer within")
    assert answer["results"][1]["rows"] == []


def test_quoted_blank_lines_do_not_end_a_flux_table() -> None:
    text = ',result,table,_value\r\n,_result,0,"a\r\n\r\nb"\r\n,_result,0,c\r\n\r\n,result,table,x\r\n,_result,1,y\r\n'
    assert pack.parse_flux_csv(text) == [
        {"": "", "result": "_result", "table": "0", "_value": "a\r\n\r\nb"},
        {"": "", "result": "_result", "table": "0", "_value": "c"},
        {"": "", "result": "_result", "table": "1", "x": "y"},
    ]


def test_a_lone_surrogate_in_an_example_does_not_stop_the_pack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    loki = Loki()
    loki.problem = {
        "web": [(NOW - 10 - i, '{"message":"boom failed \\udc80","unit":"a\\udc81.service"}') for i in range(4)]
    }
    ctx = context(tmp_path, loki)
    result = pack.build_pack(ctx)
    pack.fit_pack(result)
    pack._write_json(str(tmp_path / "latest.json"), result)
    assert "\\udc80" in result["logs"]["signatures"]["new"][0]["examples"][0]
    assert result["logs"]["signatures"]["new"][0]["source"] == "a\\udc81.service"


def test_the_sample_section_is_capped_as_published(tmp_path: Path) -> None:
    lines = {("web", f"svc{n}"): [(NOW - 60, journald("m " * 300))] for n in range(250)}
    ctx = context(tmp_path, SampleLoki(lines))
    ctx.config["sample_budget_bytes"] = 50_000

    section = pack.section_samples(ctx, ["web"])

    published = json.dumps({"logs": {"samples": section}}, indent=1, sort_keys=True, ensure_ascii=False)
    assert len(published.encode()) <= 50_000
    assert any(note.startswith("logs.samples: over 50000 bytes") for note in ctx.notes)


def test_a_kept_host_field_that_differs_from_the_label(capsys: pytest.CaptureFixture[str]) -> None:
    def loki(path: str, params: dict[str, str]) -> Any:
        raw = '{"message":"m","host":"real-host","service":"app"}'
        stream = {"stream": {"service": "app"}, "values": [[str(int(NOW * NS)), raw]]}
        return {"resultType": "streams", "result": [stream]}

    _code, answer = run_queries({"queries": [{"kind": "loki", "query": "{}"}]}, capsys, loki=loki)
    assert answer["results"][0]["lines"][0].endswith('?/app - m | {"host":"real-host"}')


def test_the_surge_average_counts_template_days_and_active_days_together(tmp_path: Path) -> None:
    today = pack.day_of(NOW)
    days = [pack.day_of(NOW - back * DAY) for back in range(1, 9)]
    key = pack.signature_key("web", "app.service", "disk slow")
    store = {"schema": 2, "covered_days": days, "signatures": {key: {"days": {days[-1]: 40}}},
             "host_active": {"web": days[:7]}}  # fmt: skip
    (tmp_path / "signatures.json").write_text(json.dumps(store))
    loki = Loki()
    loki.problem = {"web": [(NOW - 10 - i, journald("disk slow")) for i in range(50)]}
    ctx = context(tmp_path, loki)
    ctx.config["backfill_days"] = 0

    section = pack.section_signatures(ctx, ["web"])

    assert today not in days
    assert [(e["count"], e["daily_average_before"]) for e in section["surging"]] == [(50, 5.0)]


def test_a_tiny_range_is_checked_at_the_precision_sent(capsys: pytest.CaptureFixture[str]) -> None:
    seen: list[str] = []

    def flux(query: str) -> list[dict[str, str]]:
        seen.append(query)
        return []

    specs = [
        {"kind": "influx", "query": "metric=a", "start": NOW - 0.00000025, "end": NOW},
        {"kind": "influx", "query": "metric=a", "start": NOW + 0.0000002, "end": NOW + 0.0000004},
    ]
    _code, answer = run_queries({"queries": specs}, capsys, flux=flux)
    assert "range(start: 2026-11-18T11:06:39.999999Z, stop: 2026-11-18T11:06:40.000000Z)" in seen[0]
    assert "start must lie before end" in answer["results"][1]["error"]


def test_a_null_host_field_without_a_label_is_kept(capsys: pytest.CaptureFixture[str]) -> None:
    def loki(path: str, params: dict[str, str]) -> Any:
        stream = {"stream": {"service": "app"}, "values": [[str(int(NOW * NS)), '{"message":"m","host":null}']]}
        return {"resultType": "streams", "result": [stream]}

    _code, answer = run_queries({"queries": [{"kind": "loki", "query": "{}"}]}, capsys, loki=loki)
    assert answer["results"][0]["lines"][0].endswith('?/app - m | {"host":null}')


def test_a_31_day_window_is_sent_exactly(capsys: pytest.CaptureFixture[str]) -> None:
    loki = QueryLoki()
    spec = {"kind": "loki", "query": "{}", "start": NOW + 0.3 - 31 * DAY, "end": NOW + 0.3}
    _code, answer = run_queries({"queries": [spec]}, capsys, loki=loki)
    assert "error" not in answer["results"][0]
    params = loki.calls[0][1]
    assert int(params["end"]) == int(NOW * 1e6) * 1000
    assert 0 < int(params["end"]) - int(params["start"]) <= 31 * DAY * NS


def test_delivered_is_printed_only_after_telegram_acknowledged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = json.loads(ctl_config(tmp_path).read_text())
    result = {"date": "2026-11-18", "status": "ok", "ran_at": NOW, "message": "neu"}
    monkeypatch.setattr(ctl, "send", lambda config, message: (False, "sender exit 1: timeout"))
    assert ctl.deliver(config, json.dumps(result), NOW) == 1
    assert "obs-ctl: delivered" not in capsys.readouterr().out
    assert json.loads((tmp_path / "triage.json").read_text()).get("ok_epoch") is None

    monkeypatch.setattr(ctl, "send", lambda config, message: (True, "delivered"))
    assert ctl.deliver(config, json.dumps(result), NOW + 60) == 0
    assert "obs-ctl: delivered" in capsys.readouterr().out
    assert json.loads((tmp_path / "triage.json").read_text())["ok_epoch"] == int(NOW)


def test_a_fractional_clock_never_moves_the_window_end_into_the_future(capsys: pytest.CaptureFixture[str]) -> None:
    loki = QueryLoki()
    now = 1795000000.000002
    ctl.queries({}, json.dumps({"queries": [{"kind": "loki", "query": "{}"}]}), now, {"loki": loki, "flux": None})
    capsys.readouterr()
    assert int(loki.calls[0][1]["end"]) <= 1795000000000002000
    assert int(loki.calls[0][1]["end"]) == ctl._micros(now) * 1000


def test_an_rfc3339_microsecond_is_kept_exactly(capsys: pytest.CaptureFixture[str]) -> None:
    loki = QueryLoki()
    spec = {"kind": "loki", "query": "{}", "start": "2026-11-18T11:06:39.000000Z", "end": "2026-11-18T11:06:39.000001Z"}
    _code, answer = run_queries({"queries": [spec]}, capsys, loki=loki)
    assert "error" not in answer["results"][0]
    params = loki.calls[0][1]
    assert int(params["end"]) - int(params["start"]) == 1000


def test_stdout_carries_only_the_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = json.loads(ctl_config(tmp_path).read_text())
    monkeypatch.setattr(ctl, "send", lambda config, message: (False, "sender exit 1: obs-ctl: delivered"))
    result = {"date": "2026-11-18", "status": "ok", "ran_at": NOW, "message": "neu"}
    assert ctl.deliver(config, json.dumps(result), NOW) == 1
    assert capsys.readouterr().out == ""


# -- Time Machine probe report ---------------------------------------------------------------------


def tm_report(**changes: Any) -> dict[str, Any]:
    report: dict[str, Any] = {
        "host": "studio",
        "tmutil": "ok",
        "tmutil_detail": "",
        "running": True,
        "stopping": False,
        "phase": "ThinningPostBackup",
        "percent": 0.25,
        "bytes": 1000,
        "files": 10,
        "total_bytes": 4000,
        "total_files": 40,
        "auto_backup": False,
        "stalled_seconds": 600,
        "band_check": "ok",
        "band_detail": "",
        "band_newest_epoch": int(NOW) - 900,
        "cross_check_ok": True,
        "probe_epoch": int(NOW) - 5,
    }
    report.update(changes)
    return report


def test_timemachine_reports_reach_the_endpoint(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = ctl_config(tmp_path)
    config = json.loads(path.read_text())

    assert ctl.timemachine_report(config, json.dumps(tm_report()), NOW) == 0

    kept = json.loads((tmp_path / "timemachine.json").read_text())
    assert kept == {**tm_report(), "epoch": int(NOW)}
    status = status_mod.Status(status_config(tmp_path))
    section = status.document(NOW + 60)["timemachine"]
    assert section["age_seconds"] == 65
    assert section["tmutil_ok"] is True
    assert section["stalled_seconds"] == 600
    assert section["cross_check_ok"] is True
    assert section["band_age_seconds"] == 960
    assert section["state"] == "running ThinningPostBackup"
    assert (section["phase"], section["bytes"], section["auto_backup"]) == ("ThinningPostBackup", 1000, False)


def test_timemachine_delayed_and_replayed_reports(tmp_path: Path) -> None:
    config = json.loads(ctl_config(tmp_path).read_text())
    status = status_mod.Status(status_config(tmp_path))
    measured = int(NOW) - 9000
    stalled = tm_report(probe_epoch=measured, stalled_seconds=3600)
    assert ctl.timemachine_report(config, json.dumps(stalled), NOW) == 0
    assert status.document(NOW)["timemachine"]["age_seconds"] == 9000

    for epoch in (measured - 1, measured, measured):
        idle = tm_report(probe_epoch=epoch, running=False, stalled_seconds=0)
        assert ctl.timemachine_report(config, json.dumps(idle), NOW + 60) == 0
    assert json.loads((tmp_path / "timemachine.json").read_text()) == {**stalled, "epoch": int(NOW)}
    section = status.document(NOW + 60)["timemachine"]
    assert (section["stalled_seconds"], section["age_seconds"]) == (3600, 9060)

    idle = tm_report(running=False, stalled_seconds=0)
    assert ctl.timemachine_report(config, json.dumps(idle), NOW + 61) == 0
    assert status.document(NOW + 61)["timemachine"]["stalled_seconds"] == 0


@pytest.mark.parametrize(
    "previous",
    [
        {"epoch": int(NOW)},
        {"epoch": int(NOW) - 9000, "probe_epoch": int(NOW)},
        {"epoch": int(NOW) + 3600, "probe_epoch": int(NOW) + 3600},
    ],
)
def test_timemachine_recovers_after_legacy_state_or_clock_step(tmp_path: Path, previous: dict[str, int]) -> None:
    config = json.loads(ctl_config(tmp_path).read_text())
    (tmp_path / "timemachine.json").write_text(json.dumps(previous))
    status = status_mod.Status(status_config(tmp_path))
    assert status.document(NOW)["timemachine"] == {"age_seconds": status_mod.NEVER, "state": "no report"}
    assert ctl.timemachine_report(config, json.dumps(tm_report(probe_epoch=int(NOW) + 60)), NOW) == 0
    assert status.document(NOW)["timemachine"]["age_seconds"] == 0
    assert status.document(NOW + 61)["timemachine"]["age_seconds"] == 1


@pytest.mark.parametrize(
    "old", ["", "{", "[]", "[" * 2000 + "]" * 2000, None], ids=["empty", "partial", "list", "deep", "link"]
)
def test_valid_timemachine_report_replaces_unusable_file(tmp_path: Path, old: str | None) -> None:
    config = json.loads(ctl_config(tmp_path).read_text())
    path = tmp_path / "timemachine.json"
    if old is None:
        path.symlink_to(tmp_path / "missing")
    else:
        path.write_text(old)
    assert ctl.timemachine_report(config, json.dumps(tm_report()), NOW) == 0
    assert not path.is_symlink()
    assert json.loads(path.read_text()) == {**tm_report(), "epoch": int(NOW)}


def test_valid_timemachine_report_replaces_a_file_that_fails_to_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing(path: str) -> dict[str, Any]:
        raise OSError(errno.EIO, "Input/output error")

    config = json.loads(ctl_config(tmp_path).read_text())
    path = tmp_path / "timemachine.json"
    path.write_text(json.dumps({**tm_report(probe_epoch=int(NOW) - 900), "epoch": int(NOW) - 900}))
    monkeypatch.setattr(ctl, "_read_regular", failing)
    assert ctl.timemachine_report(config, json.dumps(tm_report()), NOW) == 0
    assert json.loads(path.read_text()) == {**tm_report(), "epoch": int(NOW)}


def test_timemachine_main_reads_the_report_from_stdin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io

    path = ctl_config(tmp_path)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(tm_report(running=False, phase=""))))
    assert ctl.main(["--config", str(path), "timemachine"]) == 0
    assert json.loads((tmp_path / "timemachine.json").read_text())["running"] is False


@pytest.mark.parametrize(
    ("changes", "state", "tmutil_ok"),
    [
        ({"running": False, "phase": "", "auto_backup": False, "stalled_seconds": 0}, "disabled", True),
        ({"running": False, "phase": "", "auto_backup": True, "stalled_seconds": 0}, "idle", True),
        ({"running": False, "phase": "", "auto_backup": None, "stalled_seconds": 0}, "idle", True),
        ({"tmutil": "timeout", "running": None}, "tmutil timeout", False),
        ({"tmutil": "hung", "running": None}, "tmutil hung", False),
        ({"tmutil": "error", "running": None}, "tmutil error", False),
    ],
)
def test_timemachine_states(tmp_path: Path, changes: dict[str, Any], state: str, tmutil_ok: bool) -> None:
    config = json.loads(ctl_config(tmp_path).read_text())
    assert ctl.timemachine_report(config, json.dumps(tm_report(**changes)), NOW) == 0
    section = status_mod.timemachine_section(json.loads((tmp_path / "timemachine.json").read_text()), NOW)
    assert (section["state"], section["tmutil_ok"]) == (state, tmutil_ok)


def test_a_missing_timemachine_report_fails_every_rule() -> None:
    section = status_mod.timemachine_section({}, NOW)
    assert section == {"age_seconds": status_mod.NEVER, "state": "no report"}


def test_a_failed_band_read_while_running_fails_the_cross_check(tmp_path: Path) -> None:
    config = json.loads(ctl_config(tmp_path).read_text())
    report = tm_report(band_check="failed", band_detail="ssh exit 255", band_newest_epoch=None, cross_check_ok=False)
    assert ctl.timemachine_report(config, json.dumps(report), NOW) == 0
    section = status_mod.timemachine_section(json.loads((tmp_path / "timemachine.json").read_text()), NOW)
    assert (section["cross_check_ok"], section["band_age_seconds"], section["band_detail"]) == (
        False,
        None,
        "ssh exit 255",
    )


def test_timemachine_texts_are_cut_to_printable_ascii(tmp_path: Path) -> None:
    config = json.loads(ctl_config(tmp_path).read_text())
    report = tm_report(tmutil="error", running=None, tmutil_detail="bad\x1b[31m\u00e4" + "x" * 300)
    assert ctl.timemachine_report(config, json.dumps(report), NOW) == 0
    detail = json.loads((tmp_path / "timemachine.json").read_text())["tmutil_detail"]
    assert detail.startswith("bad?[31m?x")
    assert len(detail) == 200


@pytest.mark.parametrize(
    "changes",
    [
        {"host": "bad host"},
        {"tmutil": "maybe"},
        {"band_check": "unknown"},
        {"running": None},
        {"running": "yes"},
        {"percent": float("inf")},
        {"percent": 101},
        {"percent": True},
        {"bytes": -1},
        {"bytes": "9"},
        {"bytes": 10**16},
        {"stalled_seconds": None},
        {"stalled_seconds": True},
        {"cross_check_ok": None},
        {"probe_epoch": None},
        {"probe_epoch": 0},
        {"probe_epoch": int(NOW) + 61},
        {"phase": "Copying; rm -rf"},
        {"phase": "x" * 61},
        {"phase": 17},
        {"host": None},
        {"tmutil_detail": 5},
        {"band_detail": ["x"]},
        {"percent": 10**400},
        {"percent": -(10**400)},
    ],
)
def test_malformed_timemachine_reports_are_refused(tmp_path: Path, changes: dict[str, Any]) -> None:
    config = json.loads(ctl_config(tmp_path).read_text())
    # json.dumps writes inf as Infinity, which json.loads reads back.
    assert ctl.timemachine_report(config, json.dumps(tm_report(**changes)), NOW) == 2
    assert not (tmp_path / "timemachine.json").exists()


def test_timemachine_refuses_non_objects(tmp_path: Path) -> None:
    config = json.loads(ctl_config(tmp_path).read_text())
    for raw in ("[]", "null", "not json"):
        assert ctl.timemachine_report(config, raw, NOW) == 2


def test_a_held_timemachine_lock_keeps_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import fcntl

    config = json.loads(ctl_config(tmp_path).read_text())
    monkeypatch.setattr(ctl, "LOCK_WAIT", 0)
    with open(ctl.TIMEMACHINE_LOCK, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert ctl.timemachine_report(config, json.dumps(tm_report()), NOW) == 3
    assert not (tmp_path / "timemachine.json").exists()


def test_a_broken_timemachine_file_never_breaks_the_endpoint(tmp_path: Path) -> None:
    status = status_mod.Status(status_config(tmp_path))
    raw = (
        f'{{"probe_epoch": {int(NOW)}, "epoch": EPOCH,'
        ' "stalled_seconds": 1e400, "band_newest_epoch": 1e400, "percent": 1e400, "phase": {"a": 1}}'
    )
    for epoch in ("1e400", "true", '"x"', "-5", str(10**12)):
        (tmp_path / "timemachine.json").write_text(raw.replace("EPOCH", epoch))
        document = status.document(NOW)
        assert document["timemachine"] == {"age_seconds": status_mod.NEVER, "state": "no report"}
        assert "launchd" in document
    (tmp_path / "timemachine.json").write_text(raw.replace("EPOCH", str(int(NOW))))
    section = status.document(NOW)["timemachine"]
    assert (section["stalled_seconds"], section["band_age_seconds"], section["age_seconds"]) == (
        status_mod.NEVER,
        None,
        0,
    )
    assert (section["percent"], section["phase"]) == (None, None)
    # The document with the 1e400 report is strict JSON (no Infinity).
    json.loads(json.dumps(status.document(NOW)), parse_constant=lambda c: pytest.fail(f"non-standard JSON {c}"))
    (tmp_path / "timemachine.json").write_text(
        json.dumps({"probe_epoch": int(NOW), "epoch": int(NOW), "tmutil": {"x": "y" * 4000}})
    )
    section = status.document(NOW)["timemachine"]
    assert (section["state"], section["tmutil"], section["tmutil_ok"]) == ("tmutil unknown", None, False)
    (tmp_path / "timemachine.json").write_text("[" * 100_000 + "]" * 100_000)
    assert status.document(NOW)["timemachine"]["state"] == "no report"


def test_a_stuck_timemachine_writer_does_not_hold_the_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import time as time_mod

    config = json.loads(ctl_config(tmp_path).read_text())
    monkeypatch.setattr(ctl, "READ_TIMEOUT", 0.2)
    real_waitpid = os.waitpid
    blocking: list[int] = []

    def waitpid(pid: int, options: int) -> tuple[int, int]:
        if options != os.WNOHANG:
            blocking.append(pid)  # would hang on a writer stuck in uninterruptible I/O
        return real_waitpid(pid, options)

    monkeypatch.setattr(ctl, "_write_json", lambda path, data: time_mod.sleep(30))
    monkeypatch.setattr(ctl.os, "waitpid", waitpid)
    started = time_mod.monotonic()
    assert ctl.timemachine_report(config, json.dumps(tm_report()), NOW) == 1
    assert time_mod.monotonic() - started < 10
    assert blocking == []


def test_an_abandoned_timemachine_writer_lets_go_of_the_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A writer that survives SIGKILL (simulated: the kill is not sent) must not keep the lock or the streams."""

    import fcntl
    import signal as signal_mod
    import time as time_mod

    config = json.loads(ctl_config(tmp_path).read_text())
    monkeypatch.setattr(ctl, "READ_TIMEOUT", 0.2)
    survivors: list[int] = []

    def kill(pid: int, sig: int) -> None:
        survivors.append(pid)  # left alive: as a child stuck in uninterruptible I/O

    write_as = ctl.write_as

    def write_with_less_grace(*args: Any, grace: float, **options: Any) -> None:
        assert grace == 5.0
        write_as(*args, grace=0.3, **options)

    monkeypatch.setattr(ctl, "write_as", write_with_less_grace)
    monkeypatch.setattr(ctl, "_write_json", lambda path, data: time_mod.sleep(30))
    monkeypatch.setattr(ctl.os, "kill", kill)
    try:
        assert ctl.timemachine_report(config, json.dumps(tm_report()), NOW) == 1
        assert survivors
        with open(ctl.TIMEMACHINE_LOCK, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises BlockingIOError if the child held it
    finally:
        monkeypatch.undo()
        for pid in survivors:  # the children this test let live
            os.kill(pid, signal_mod.SIGKILL)
            os.waitpid(pid, 0)


# -- Login expiry reports --------------------------------------------------------------------------

LOGIN_EXPIRY = "2026-11-25T11:06:00.123000Z"
WEEKNOTES_OK = {"status": "ok", "expires_at": LOGIN_EXPIRY, "days_remaining": 6.9, "warn_below_days": 5}
OPENCLAW_EMAIL = "synthetic@example.invalid"
OPENCLAW_PROFILE = f"openai:{OPENCLAW_EMAIL}"


@pytest.mark.parametrize(
    "report",
    [
        WEEKNOTES_OK,
        {**WEEKNOTES_OK, "status": "expiring", "days_remaining": 4.9},
        {**WEEKNOTES_OK, "status": "expired", "days_remaining": -0.1},
        {"status": "unknown", "reason": "auth_missing", "warn_below_days": 5},
    ],
)
def test_weeknotes_login_reports_reach_the_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, report: dict[str, Any]
) -> None:
    path = ctl_config(tmp_path)
    monkeypatch.setattr(ctl.time, "time", lambda: NOW)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(report)))

    assert ctl.main(["--config", str(path), "login-weeknotes"]) == 0
    assert json.loads((tmp_path / "login-weeknotes.json").read_text()) == {**report, "epoch": int(NOW)}

    logins = status_mod.Status(status_config(tmp_path)).document(NOW + 60)["logins"]
    assert logins["weeknotes"] == {
        "age_seconds": 60,
        "status": report["status"],
        "days_remaining": report.get("days_remaining"),
        "expires_at": report.get("expires_at"),
        "reason": report.get("reason"),
        "expiring": report["status"] in ("expiring", "expired"),
        "known": report["status"] != "unknown",
    }
    assert logins["openclaw"] == {"age_seconds": status_mod.NEVER, "state": "no report"}


@pytest.mark.parametrize(
    "raw",
    [
        "[]",
        '{"status":"unknown","status":"unknown","reason":"auth_missing","warn_below_days":5}',
        json.dumps({**WEEKNOTES_OK, "epoch": int(NOW)}),
        json.dumps({**WEEKNOTES_OK, "reason": "auth_missing"}),
        json.dumps({key: value for key, value in WEEKNOTES_OK.items() if key != "days_remaining"}),
        json.dumps({**WEEKNOTES_OK, "status": "ready"}),
        json.dumps({**WEEKNOTES_OK, "status": ["ok"]}),
        json.dumps({**WEEKNOTES_OK, "expires_at": "2026-02-30T12:00:00Z"}),
        json.dumps({**WEEKNOTES_OK, "expires_at": "2026-11-25T11:06:00+00:00"}),
        json.dumps({**WEEKNOTES_OK, "expires_at": 15}),
        json.dumps({**WEEKNOTES_OK, "days_remaining": True}),
        json.dumps({**WEEKNOTES_OK, "days_remaining": "6.9"}),
        json.dumps({**WEEKNOTES_OK, "days_remaining": float("inf")}),
        json.dumps({**WEEKNOTES_OK, "days_remaining": float("nan")}),
        json.dumps({**WEEKNOTES_OK, "warn_below_days": 5.0}),
        json.dumps({**WEEKNOTES_OK, "warn_below_days": 6}),
        json.dumps({"status": "unknown", "reason": "bad@example.invalid", "warn_below_days": 5}),
        json.dumps({"status": "unknown", "reason": "x" * 41, "warn_below_days": 5}),
        json.dumps({"status": "unknown", "reason": "synthetic_login_name", "warn_below_days": 5}),
        json.dumps({"status": "unknown", "reason": "db_unreadable", "warn_below_days": 5}),
        json.dumps({"status": "unknown", "reason": ["auth_missing"], "warn_below_days": 5}),
        json.dumps({"status": "unknown", "reason": {"auth_missing": 1}, "warn_below_days": 5}),
        json.dumps({"status": "unknown", "reason": 6, "warn_below_days": 5}),
        json.dumps({**WEEKNOTES_OK, "status": "unknown", "reason": "auth_missing"}),
    ],
)
def test_bad_weeknotes_login_reports_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], raw: str
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
    assert ctl.main(["--config", str(ctl_config(tmp_path)), "login-weeknotes"]) == 2
    assert capsys.readouterr().err.startswith("obs-ctl: unusable login-weeknotes report:")
    assert not (tmp_path / "login-weeknotes.json").exists()


def test_the_endpoint_serves_only_the_reason_codes_obs_ctl_accepts(tmp_path: Path) -> None:
    assert status_mod.LOGIN_REASONS == {
        "weeknotes": ctl.WEEKNOTES_LOGIN_REASONS,
        "openclaw": ctl.OPENCLAW_LOGIN_REASONS,
    }
    for reason in ("synthetic_login_name", ["auth_missing"], {"auth_missing": 1}):
        saved = {"status": "unknown", "reason": reason, "warn_below_days": 5, "epoch": int(NOW)}
        (tmp_path / "login-weeknotes.json").write_text(json.dumps(saved))

        weeknotes = status_mod.Status(status_config(tmp_path)).document(NOW)["logins"]["weeknotes"]

        assert (weeknotes["status"], weeknotes["reason"]) == ("unknown", None)


def test_an_openclaw_report_about_another_database_is_not_served(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = openclaw_profile(int((NOW - 23 * DAY - 40) * 1000) + 123)
    db = openclaw_db(tmp_path, json.dumps({"version": 1, "profiles": {OPENCLAW_PROFILE: profile}}))
    run_openclaw_login(tmp_path, db, monkeypatch)

    def openclaw(path: str) -> dict[str, Any]:
        config = {**status_config(tmp_path), "openclaw_state_db": path}
        section: dict[str, Any] = status_mod.Status(config).document(NOW)["logins"]["openclaw"]
        return section

    assert openclaw(str(db))["status"] == "ok"
    assert openclaw(str(tmp_path / "other.sqlite")) == {"age_seconds": status_mod.NEVER, "state": "no report"}


def test_an_oversized_weeknotes_login_report_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(WEEKNOTES_OK) + " " * ctl.MAX_INPUT))
    assert ctl.main(["--config", str(ctl_config(tmp_path)), "login-weeknotes"]) == 2
    assert "input too large" in capsys.readouterr().err
    assert not (tmp_path / "login-weeknotes.json").exists()


def openclaw_profile(signed_in_ms: Any, **changes: Any) -> dict[str, Any]:
    claims = {"pwd_auth_time": signed_in_ms, "email": OPENCLAW_EMAIL, "exp": int(NOW + DAY)}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return {
        "provider": "openai",
        "type": "oauth",
        "access": f"header.{payload}.synthetic_signature",
        "refresh": "synthetic_refresh",
        "accountId": "synthetic_account",
        "expires": int((NOW + DAY) * 1000),
        **changes,
    }


def openclaw_db(tmp_path: Path, value: str | None = None, *, table: bool = True) -> Path:
    if tmp_path.stat().st_uid == 0:
        pytest.skip("the probe requires a non-root database directory owner")
    if tmp_path.stat().st_gid == 0 and os.getgid() != 0:
        with suppress(OSError):
            os.chown(tmp_path, -1, os.getgid())  # a directory may inherit group root from its parent
    if tmp_path.stat().st_gid == 0:
        pytest.skip("the probe requires a non-root database directory group")
    path = tmp_path / "openclaw?#%.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        if table:
            db.execute("CREATE TABLE config_machine_state (state_key TEXT PRIMARY KEY, value_json TEXT)")
        if value is not None:
            db.execute("INSERT INTO config_machine_state VALUES (?, ?)", ("authProfiles.store", value))
    return path


def run_openclaw_login(tmp_path: Path, db: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    config = ctl_config(tmp_path)
    config.write_text(json.dumps({**json.loads(config.read_text()), "openclaw_state_db": str(db)}))
    monkeypatch.setattr(ctl.time, "time", lambda: NOW)
    monkeypatch.setattr(sys, "stdin", None)  # the action must never read stdin
    assert ctl.main(["--config", str(config), "login-openclaw"]) == 0
    kept: dict[str, Any] = json.loads((tmp_path / "login-openclaw.json").read_text())
    assert kept.pop("source") == str(db)
    return kept


def test_openclaw_login_uses_the_password_deadline_and_keeps_no_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = openclaw_profile(int((NOW - 23 * DAY - 40) * 1000) + 123)
    db = openclaw_db(tmp_path, json.dumps({"version": 1, "profiles": {OPENCLAW_PROFILE: profile}}))
    before = db.read_bytes(), db.stat().st_mtime_ns
    parent_pid, owner = os.getpid(), db.parent.stat().st_uid
    read_profiles = ctl._openclaw_profiles

    def read_as_owner(path: str) -> list[dict[str, Any]]:
        if os.getpid() == parent_pid or os.geteuid() != owner:
            pytest.fail("the profile store must be read by the child as the directory owner")
        profiles: list[dict[str, Any]] = read_profiles(path)
        return profiles

    monkeypatch.setattr(ctl, "_openclaw_profiles", read_as_owner)

    kept = run_openclaw_login(tmp_path, db, monkeypatch)

    assert kept == {**WEEKNOTES_OK, "epoch": int(NOW)}
    assert (db.read_bytes(), db.stat().st_mtime_ns) == before
    config = {**status_config(tmp_path), "openclaw_state_db": str(db)}
    logins = status_mod.Status(config).document(NOW + 30)["logins"]
    assert logins["openclaw"] == {
        "status": "ok",
        "days_remaining": 6.9,
        "expires_at": LOGIN_EXPIRY,
        "reason": None,
        "expiring": False,
        "known": True,
        "age_seconds": 30,
    }
    captured = capsys.readouterr()
    output = captured.out + captured.err + json.dumps(kept) + json.dumps(logins)
    for secret in (OPENCLAW_EMAIL, OPENCLAW_PROFILE, profile["access"], profile["refresh"], profile["accountId"]):
        assert secret not in output


@pytest.mark.parametrize(
    ("seconds_left", "status", "days"),
    [
        (10 * DAY, "ok", 10.0),
        (5 * DAY, "ok", 5.0),
        (5 * DAY - 1, "expiring", 4.9),
        (4 * DAY, "expiring", 4.0),
        (0, "expired", 0.0),
        (-1, "expired", -0.1),
    ],
)
def test_openclaw_login_uses_the_five_day_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seconds_left: int, status: str, days: float
) -> None:
    profile = openclaw_profile(int((NOW - 30 * DAY + seconds_left) * 1000))
    db = openclaw_db(tmp_path, json.dumps({"version": 1, "profiles": {OPENCLAW_PROFILE: profile}}))

    kept = run_openclaw_login(tmp_path, db, monkeypatch)

    assert (kept["status"], kept["days_remaining"]) == (status, days)


def test_openclaw_login_with_an_elapsed_access_token_remains_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = openclaw_profile(int((NOW - 23 * DAY - 40) * 1000) + 123, expires=int((NOW - 60) * 1000))
    db = openclaw_db(tmp_path, json.dumps({"version": 1, "profiles": {OPENCLAW_PROFILE: profile}}))

    assert run_openclaw_login(tmp_path, db, monkeypatch) == {**WEEKNOTES_OK, "epoch": int(NOW)}


def test_openclaw_login_uses_the_latest_live_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    profiles = {
        OPENCLAW_PROFILE: openclaw_profile(int((NOW - 23 * DAY - 40) * 1000) + 123),
        "older": openclaw_profile(int((NOW - 28 * DAY) * 1000)),
        "dead": openclaw_profile(int(NOW * 1000), expires=1),
        "other_provider": openclaw_profile(int(NOW * 1000), provider="other"),
        "other_type": openclaw_profile(int(NOW * 1000), type="api_key"),
    }
    db = openclaw_db(tmp_path, json.dumps({"version": 1, "profiles": profiles}))

    assert run_openclaw_login(tmp_path, db, monkeypatch) == {**WEEKNOTES_OK, "epoch": int(NOW)}


def test_a_dead_openclaw_login_reports_zero_days(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    profile = openclaw_profile(int((NOW - 23 * DAY - 40) * 1000) + 123, expires=1)
    db = openclaw_db(tmp_path, json.dumps({"version": 1, "profiles": {OPENCLAW_PROFILE: profile}}))

    assert run_openclaw_login(tmp_path, db, monkeypatch) == {
        **WEEKNOTES_OK,
        "status": "expired",
        "days_remaining": 0,
        "epoch": int(NOW),
    }


@pytest.mark.parametrize(
    ("table", "value", "reason"),
    [
        (False, None, "store_missing"),
        (True, None, "store_missing"),
        (True, "not JSON", "store_invalid"),
        (True, '{"version":1,"profiles":{}}', "no_openai_profile"),
        (
            True,
            json.dumps({"version": 1, "profiles": {OPENCLAW_PROFILE: openclaw_profile(0, access="bad.jwt!.token")}}),
            "token_unreadable",
        ),
        (
            True,
            json.dumps({"version": 1, "profiles": {OPENCLAW_PROFILE: openclaw_profile("1795000000000")}}),
            "login_time_missing",
        ),
    ],
)
def test_openclaw_login_unknown_uses_a_fixed_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, table: bool, value: str | None, reason: str
) -> None:
    db = openclaw_db(tmp_path, value, table=table)
    assert run_openclaw_login(tmp_path, db, monkeypatch) == {
        "status": "unknown",
        "reason": reason,
        "warn_below_days": 5,
        "epoch": int(NOW),
    }


def test_an_unreadable_openclaw_database_is_never_created(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "missing.sqlite"
    kept = run_openclaw_login(tmp_path, db, monkeypatch)
    assert (kept["status"], kept["reason"]) == ("unknown", "db_unreadable")
    assert not db.exists()


@pytest.mark.parametrize("field", [stat.ST_UID, stat.ST_GID])
def test_openclaw_refuses_a_root_owned_database_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: int
) -> None:
    db = tmp_path / "state.sqlite"
    db.touch()
    real_lstat = Path.lstat

    def lstat(path: Path) -> os.stat_result:
        info = real_lstat(path)
        if path != db.parent:
            return info
        fields = list(info)
        fields[field] = 0
        return os.stat_result(fields)

    monkeypatch.setattr(Path, "lstat", lstat)
    kept = run_openclaw_login(tmp_path, db, monkeypatch)
    assert (kept["status"], kept["reason"]) == ("unknown", "db_unreadable")


@pytest.mark.parametrize("symlink_parent", [False, True])
def test_openclaw_refuses_a_symlink_to_the_database_or_its_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, symlink_parent: bool
) -> None:
    db = openclaw_db(tmp_path)
    link = tmp_path / "link"
    if symlink_parent:
        link.symlink_to(db.parent, target_is_directory=True)
        path = link / db.name
    else:
        link.symlink_to(db)
        path = link

    kept = run_openclaw_login(tmp_path, path, monkeypatch)
    assert (kept["status"], kept["reason"]) == ("unknown", "db_unreadable")


def test_a_stuck_openclaw_probe_is_killed_by_pid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_fork, real_kill = os.fork, os.kill
    children: list[int] = []
    killed: list[int] = []

    def fork() -> int:
        pid = real_fork()
        if pid:
            children.append(pid)
        return pid

    def kill(pid: int, sig: int) -> None:
        assert pid == children[0]
        assert sig == signal.SIGKILL
        real_kill(pid, sig)
        killed.append(pid)

    monkeypatch.setattr(ctl.os, "fork", fork)
    monkeypatch.setattr(ctl.os, "kill", kill)
    monkeypatch.setattr(ctl, "_openclaw_report_as_owner", lambda path, now: time.sleep(30))
    monkeypatch.setattr(ctl, "READ_TIMEOUT", 0.2)

    report = ctl._read_openclaw_login_report(str(tmp_path / "state.sqlite"), NOW)

    assert (report["status"], report["reason"]) == ("unknown", "db_unreadable")
    assert killed == children
    assert len(killed) == 1
    with pytest.raises(ChildProcessError):
        os.waitpid(killed[0], os.WNOHANG)


def test_disabling_openclaw_login_hides_an_old_report(tmp_path: Path) -> None:
    path = ctl_config(tmp_path)
    report = tmp_path / "login-openclaw.json"
    assert ctl.main(["--config", str(path), "login-openclaw"]) == 0
    assert not report.exists()
    report.write_text(json.dumps({**WEEKNOTES_OK, "epoch": int(NOW)}))
    assert status_mod.Status(status_config(tmp_path)).document(NOW)["logins"] == {
        name: {"age_seconds": status_mod.NEVER, "state": "no report"} for name in ("weeknotes", "openclaw")
    }


# -- heartbeats ------------------------------------------------------------------------------------

HOSTS = ["studio", "atlas"]


def sql_time(epoch: float) -> str:
    """A time as Django stores it in SQLite (UTC, microseconds)."""

    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(epoch)) + ".123456"


def work_app_db(
    tmp_path: Path,
    beats: list[tuple[str, float, int | None]],
    coordinations: list[tuple[str, int, str, float | None, float]],
    *,
    tables: bool = True,
) -> Path:
    """Rows of ``runs_heartbeat`` (agent, seen, version) and ``work_coordination`` (slug, version, lead, ...)."""

    if tmp_path.stat().st_uid == 0:
        pytest.skip("the probe requires a non-root database directory owner")
    if tmp_path.stat().st_gid == 0 and os.getgid() != 0:
        with suppress(OSError):
            os.chown(tmp_path, -1, os.getgid())
    if tmp_path.stat().st_gid == 0:
        pytest.skip("the probe requires a non-root database directory group")
    path = tmp_path / "db.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        if not tables:
            db.execute("CREATE TABLE other (x)")
            return path
        db.execute(
            "CREATE TABLE runs_heartbeat (id INTEGER PRIMARY KEY, agent TEXT UNIQUE, last_seen DATETIME,"
            " note TEXT, reported_by TEXT, coordination_version INTEGER)"
        )
        db.execute(
            "CREATE TABLE work_coordination (id INTEGER PRIMARY KEY, slug TEXT UNIQUE, version INTEGER,"
            " lead_client TEXT, archived_at DATETIME, updated_at DATETIME, state TEXT)"
        )
        for agent, seen, version in beats:
            db.execute(
                "INSERT INTO runs_heartbeat (agent, last_seen, note, reported_by, coordination_version)"
                " VALUES (?, ?, 'private note', 'api:x', ?)",
                (agent, sql_time(seen), version),
            )
        for slug, version, lead, archived, updated in coordinations:
            db.execute(
                "INSERT INTO work_coordination (slug, version, lead_client, archived_at, updated_at, state)"
                " VALUES (?, ?, ?, ?, ?, 'private state')",
                (slug, version, lead, None if archived is None else sql_time(archived), sql_time(updated)),
            )
    return path


def run_heartbeats(tmp_path: Path, db: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    config = ctl_config(tmp_path)
    data = json.loads(config.read_text())
    config.write_text(json.dumps({**data, "work_app_db": str(db), "watchdog_hosts": HOSTS}))
    monkeypatch.setattr(ctl.time, "time", lambda: NOW)
    monkeypatch.setattr(sys, "stdin", None)  # the action must never read stdin
    assert ctl.main(["--config", str(config), "heartbeats"]) == 0
    kept: dict[str, Any] = json.loads((tmp_path / "heartbeats.json").read_text())
    assert kept.pop("source") == str(db)
    return kept


def heartbeats_config(tmp_path: Path, db: Path) -> dict[str, Any]:
    return {**status_config(tmp_path), "work_app_db": str(db), "watchdog_hosts": HOSTS}


def test_heartbeats_report_times_only_and_the_endpoint_turns_them_into_ages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = work_app_db(
        tmp_path,
        [
            ("coordinator", NOW - 600, None),
            ("watchdog-studio", NOW - 60, None),
            ("coord-stamm", NOW - 9000, 1),  # the Stamm's topic: covered by coordinator
            ("coord-secret-topic", NOW - 1200, 2),
            ("coord-replaced", NOW - 100, 1),  # admitted with an older version: no sign of life
            ("coord-archived", NOW - 99999, 1),
            ("watchdog-elsewhere", NOW - 5, None),
            ("agent-run-studio", NOW - 1, None),
        ],
        [
            ("stamm", 1, "desktop", None, NOW - 50000),
            ("secret-topic", 2, "happy", None, NOW - 30),
            ("replaced", 2, "desktop", None, NOW - 3000),
            ("archived", 1, "desktop", NOW - 5000, NOW - 5000),
            ("no-lead", 1, "", None, NOW - 99999),
        ],
    )
    parent_pid, owner = os.getpid(), db.parent.stat().st_uid
    read = ctl._work_app_heartbeats

    def read_as_owner(path: str, hosts: list[str]) -> dict[str, Any]:
        if os.getpid() == parent_pid or os.geteuid() != owner:
            pytest.fail("the work app database must be read by the child as the directory owner")
        result: dict[str, Any] = read(path, hosts)
        return result

    monkeypatch.setattr(ctl, "_work_app_heartbeats", read_as_owner)
    before = db.read_bytes(), db.stat().st_mtime_ns

    kept = run_heartbeats(tmp_path, db, monkeypatch)

    assert kept == {
        "status": "ok",
        "coordinator": int(NOW - 600),
        "watchdogs": {"studio": int(NOW - 60), "atlas": 0},
        "awake_since": {"studio": int(NOW - 60), "atlas": 0},
        "coordinations": 2,
        # replaced: no heartbeat of its current version, so the time it last changed counts
        "coordinations_oldest": int(NOW - 3000),
        "epoch": int(NOW),
    }
    assert (db.read_bytes(), db.stat().st_mtime_ns) == before
    section = status_mod.Status(heartbeats_config(tmp_path, db)).document(NOW + 30)["heartbeats"]
    never = status_mod.NEVER
    assert section == {
        "ok": True,
        "reason": None,
        "age_seconds": 30,
        "coordinator": {"age_seconds": 630},
        "watchdogs": {"studio": {"age_seconds": 90}, "atlas": {"age_seconds": never}},
        "coordinations": {"count": 2, "oldest_age_seconds": 3030},
    }
    captured = capsys.readouterr()
    output = captured.out + captured.err + (tmp_path / "heartbeats.json").read_text() + json.dumps(section)
    for private in ("secret-topic", "private note", "private state", "elsewhere", "happy"):
        assert private not in output


def test_no_registered_topic_coordination_is_never_silent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = work_app_db(tmp_path, [("coordinator", NOW - 5, None)], [("stamm", 1, "desktop", None, NOW)])
    kept = run_heartbeats(tmp_path, db, monkeypatch)
    assert (kept["coordinations"], kept["coordinations_oldest"]) == (0, None)
    section = status_mod.Status(heartbeats_config(tmp_path, db)).document(NOW)["heartbeats"]
    assert section["coordinations"] == {"count": 0, "oldest_age_seconds": 0}


def test_an_unknown_schema_or_missing_database_fails_every_age(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = work_app_db(tmp_path, [], [], tables=False)
    kept = run_heartbeats(tmp_path, db, monkeypatch)
    assert kept == {"status": "unknown", "reason": "schema_unknown", "epoch": int(NOW)}
    section = status_mod.Status(heartbeats_config(tmp_path, db)).document(NOW)["heartbeats"]
    never = status_mod.NEVER
    assert section == {
        "ok": False,
        "reason": "schema_unknown",
        "age_seconds": never,
        "coordinator": {"age_seconds": never},
        "watchdogs": {host: {"age_seconds": never} for host in HOSTS},
        "coordinations": {"count": None, "oldest_age_seconds": never},
    }

    missing = tmp_path / "missing.sqlite3"
    kept = run_heartbeats(tmp_path, missing, monkeypatch)
    assert (kept["status"], kept["reason"]) == ("unknown", "db_unreadable")
    assert not missing.exists()


def test_the_heartbeats_section_is_served_only_for_the_configured_database(tmp_path: Path) -> None:
    (tmp_path / "heartbeats.json").write_text(
        json.dumps(
            {
                "status": "ok",
                "coordinator": int(NOW),
                "watchdogs": {"studio": int(NOW), "atlas": int(NOW)},
                "coordinations": 0,
                "coordinations_oldest": None,
                "epoch": int(NOW),
                "source": "/srv/other.sqlite3",
            }
        )
    )
    assert "heartbeats" not in status_mod.Status(status_config(tmp_path)).document(NOW)
    section = status_mod.Status(heartbeats_config(tmp_path, tmp_path / "db.sqlite3")).document(NOW)["heartbeats"]
    assert (section["ok"], section["age_seconds"], section["coordinator"]) == (
        False,
        status_mod.NEVER,
        {"age_seconds": status_mod.NEVER},
    )


@pytest.mark.parametrize(
    "report",
    [
        {
            "status": "ok",
            "coordinator": 1,
            "watchdogs": {"studio": 1},
            "coordinations": 0,
            "coordinations_oldest": None,
        },
        {
            "status": "ok",
            "coordinator": 1,
            "watchdogs": {"studio": 1, "atlas": 1},
            "coordinations": 1,
            "coordinations_oldest": None,
        },
        {
            "status": "ok",
            "coordinator": 1.5,
            "watchdogs": {"studio": 1, "atlas": 1},
            "coordinations": 0,
            "coordinations_oldest": None,
        },
        {
            "status": "ok",
            "coordinator": 1,
            "watchdogs": {"studio": 1, "atlas": 1},
            "coordinations": 0,
            "coordinations_oldest": None,
            "topic": "x",
        },
        {"status": "unknown", "reason": "other"},
        {"status": "unknown", "reason": "db_unreadable", "detail": "x"},
        {"status": "unknown", "reason": ["db_unreadable"]},
    ],
)
def test_bad_heartbeat_reports_are_refused(report: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match=r"needs|must|unknown"):
        ctl.parse_heartbeats(json.dumps(report), HOSTS)


def test_the_largest_heartbeat_report_fits_the_child_limit() -> None:
    hosts = [f"{i:02d}" + "h" * 61 for i in range(16)]
    config = cfg(work_app_db="/home/work/site/db.sqlite3", watchdog_hosts=hosts)
    report = {
        "status": "ok",
        "coordinator": ctl.MAX_EPOCH - 1,
        "watchdogs": dict.fromkeys(config.watchdog_hosts, ctl.MAX_EPOCH - 1),
        "coordinations": 10_000,
        "coordinations_oldest": ctl.MAX_EPOCH - 1,
    }
    raw = json.dumps(report, allow_nan=False)
    assert len(raw.encode("ascii")) <= ctl.MAX_HEARTBEAT_REPORT
    assert ctl.parse_heartbeats(raw, list(config.watchdog_hosts)) == report


def test_a_stuck_heartbeat_probe_is_killed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ctl, "_heartbeats_as_owner", lambda path, hosts: time.sleep(30))
    monkeypatch.setattr(ctl, "READ_TIMEOUT", 0.2)
    started = time.monotonic()
    report = ctl._read_heartbeats(str(tmp_path / "db.sqlite3"), HOSTS)
    assert report == {"status": "unknown", "reason": "db_unreadable"}
    assert time.monotonic() - started < 5
