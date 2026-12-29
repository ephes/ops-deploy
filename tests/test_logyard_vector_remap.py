"""The Logyard Vector remap, run through ``vector test`` with journald-shaped events.

Covers the level taken from the application's own output (JSON, logfmt,
gunicorn, OpenThread) over journald's PRIORITY, the per-service floors that
keep Loki's own logs and OTBR's chatter out of Loki, and the service label
normalisation (Docker containers, login sessions, transient units). Skipped
where no ``vector`` binary is installed.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from ops_deploy.services.logyard import vector
from tests.logyard_fixtures import vector_config

VECTOR = shutil.which("vector")


pytestmark = pytest.mark.skipif(VECTOR is None, reason="no vector binary")


def event(message: str, *, unit: str = "", priority: str = "6", identifier: str = "", **fields: str) -> dict[str, str]:
    return {
        "message": message,
        "_SYSTEMD_UNIT": unit,
        "SYSLOG_IDENTIFIER": identifier,
        "PRIORITY": priority,
        **fields,
    }


def kept(name: str, log: dict[str, str], *, level: str, service: str) -> dict[str, Any]:
    check = f"assert_eq!(.level, {json.dumps(level)}); assert_eq!(.service, {json.dumps(service)})"
    return {
        "name": name,
        "inputs": [{"insert_at": "normalize_logs", "type": "log", "log_fields": log}],
        "outputs": [{"extract_from": "normalize_logs", "conditions": [{"type": "vrl", "source": check}]}],
    }


def dropped(name: str, log: dict[str, str]) -> dict[str, Any]:
    return {
        "name": name,
        "inputs": [{"insert_at": "normalize_logs", "type": "log", "log_fields": log}],
        "no_outputs_from": ["normalize_logs"],
    }


def loki(message: str) -> dict[str, str]:
    return event(
        message,
        unit="docker.service",
        priority="3",
        identifier="logyard-loki",
        CONTAINER_NAME="logyard-loki",
    )


def otbr(message: str) -> dict[str, str]:
    return event(message, unit="otbr-agent.service", identifier="otbr-agent")


LONG = "a-very-long-unit-name-" + "x" * 60
CASES: list[dict[str, Any]] = [
    # Loki's own logs: Docker's journald driver files stderr as PRIORITY 3.
    dropped("loki info query log", loki('level=info ts=2026-11-19T10:57:15Z caller=metrics.go:409 msg="x"')),
    dropped("loki debug", loki("level=debug ts=2026-11-19T10:57:15Z msg=y")),
    kept("loki warning", loki("level=warn ts=2026-11-19T10:57:15Z msg=z"), level="warning", service="logyard-loki"),
    kept("loki error", loki("level=error ts=2026-11-19T10:57:15Z msg=z"), level="error", service="logyard-loki"),
    # A cancelled query is no error of Loki's.
    dropped(
        "loki cancelled by the scheduler",
        loki(
            'level=error ts=2026-12-28T05:32:19.79Z caller=scheduler_processor.go:111 component=querier msg="error '
            'processing requests from scheduler" err="rpc error: code = Canceled desc = context canceled" addr=[::1]:1'
        ),
    ),
    dropped(
        "loki cancelled iterator",
        loki('level=error ts=2026-12-28T05:33:47.49Z org_id=fake message="closing iterator" error="context canceled"'),
    ),
    dropped(
        "loki cancelled query plan",
        loki('ts=2026-12-28T05:30:31Z level=warn msg="failed mapping AST" err="context canceled" query="{a=\\"b\\"}"'),
    ),
    kept(
        "loki failure of a query about cancelled queries",
        loki('level=error msg="query failed" err="disk full" query="{a=\\"b\\"} |= \\"err=\\\\\\"context canceled\\""'),
        level="error",
        service="logyard-loki",
    ),
    kept(
        "a cancelled context elsewhere stays an error",
        event('level=error msg=x err="context canceled"', unit="app.service"),
        level="error",
        service="app",
    ),
    kept(
        "dockerd itself stays docker",
        event("Container failed to exit", unit="docker.service", priority="4", identifier="dockerd"),
        level="warning",
        service="docker",
    ),
    kept(
        "another container under journald",
        event(
            "plain output",
            unit="docker.service",
            priority="3",
            identifier="web-1",
            CONTAINER_NAME="web-1",
        ),
        level="error",
        service="web-1",
    ),
    # JSON bodies.
    kept(
        "rustfs json ERROR on stdout",
        event('{"timestamp":"x","level":"ERROR","message":"Replication failed"}', unit="rustfs.service"),
        level="error",
        service="rustfs",
    ),
    kept(
        "json WARN",
        event('{"level":"WARN","message":"slow"}', unit="rustfs.service"),
        level="warning",
        service="rustfs",
    ),
    kept(
        "json severity",
        event('{"severity":"critical","msg":"x"}', unit="app.service"),
        level="critical",
        service="app",
    ),
    kept(
        "pino numeric error",
        event('{"level":50,"msg":"x"}', unit="mastodon-streaming.service"),
        level="error",
        service="mastodon-streaming",
    ),
    kept(
        "pino numeric info on stderr",
        event('{"level":30,"msg":"x"}', unit="mastodon-streaming.service", priority="3"),
        level="info",
        service="mastodon-streaming",
    ),
    kept(
        "json without a level keeps PRIORITY",
        event('{"msg":"x"}', unit="app.service", priority="4"),
        level="warning",
        service="app",
    ),
    kept(
        "broken json keeps PRIORITY",
        event("{not json", unit="app.service", priority="3"),
        level="error",
        service="app",
    ),
    # logfmt bodies.
    kept(
        "gotosocial logfmt ERROR",
        event('timestamp="19/11/2026 11:57:34.246" func=x level=ERROR method=GET', unit="gotosocial.service"),
        level="error",
        service="gotosocial",
    ),
    kept(
        "logfmt quoted level",
        event('ts=1 level="warning" msg=x', unit="app.service", priority="3"),
        level="warning",
        service="app",
    ),
    kept(
        "unknown level word keeps PRIORITY",
        event("battery level=low now", unit="upower.service", priority="4"),
        level="warning",
        service="upower",
    ),
    kept(
        "level= inside a word is not logfmt",
        event("loglevel=debug requested", unit="app.service", priority="3"),
        level="error",
        service="app",
    ),
    # gunicorn.
    kept(
        "gunicorn ERROR on stdout",
        event("[2026-11-19 05:15:13 +0100] [353435] [ERROR] Control server error", unit="homepage.service"),
        level="error",
        service="homepage",
    ),
    kept(
        "gunicorn INFO on stderr",
        event("[2026-11-19 05:15:13 +0100] [353435] [INFO] Booting worker", unit="homepage.service", priority="3"),
        level="info",
        service="homepage",
    ),
    # OpenThread.
    dropped("otbr info", otbr("2d.16:49:00.639 [I] DataPollHandlr: Rx data poll, src:0x2003")),
    dropped("otbr debug", otbr("2d.16:49:00.639 [D] Mle-----------: x")),
    kept(
        "otbr note",
        otbr("2d.16:49:00.639 [N] Mle-----------: Role child -> router"),
        level="notice",
        service="otbr-agent",
    ),
    kept(
        "otbr warning",
        otbr("2d.16:49:00.639 [W] Mac-----------: Frame tx failed"),
        level="warning",
        service="otbr-agent",
    ),
    kept("otbr critical", otbr("2d.16:49:00.639 [C] Platform------: x"), level="critical", service="otbr-agent"),
    kept(
        "otbr plain syslog line keeps PRIORITY",
        event("Thread is up", unit="otbr-agent.service", identifier="otbr-agent", priority="5"),
        level="notice",
        service="otbr-agent",
    ),
    kept(
        "bracket letter elsewhere is not OpenThread",
        event("2d.16:49:00.639 [I] something", unit="other.service", identifier="other", priority="3"),
        level="error",
        service="other",
    ),
    # Review counterexamples: prefix formats before logfmt, top-level keys only.
    kept(
        "otbr warning mentioning level=info",
        otbr("2d.16:49:00.639 [W] Settings-----: stored level=info"),
        level="warning",
        service="otbr-agent",
    ),
    kept(
        "quoted msg does not hide the top-level level",
        event('ts=1 msg="retry with level=info" level=error', unit="app.service"),
        level="error",
        service="app",
    ),
    kept(
        "quoted msg alone does not set the level",
        event('ts=1 msg="level=error in text"', unit="app.service", priority="5"),
        level="notice",
        service="app",
    ),
    kept(
        "gunicorn line mentioning level=debug",
        event("[2026-11-19 05:15:13 +0100] [1] [ERROR] bad level=debug", unit="homepage.service"),
        level="error",
        service="homepage",
    ),
    kept(
        "indented json",
        event('  {"level":"ERROR","msg":"x"}', unit="app.service"),
        level="error",
        service="app",
    ),
    kept(
        "unknown json level falls back to severity",
        event('{"level":"unclassified","severity":"error"}', unit="app.service"),
        level="error",
        service="app",
    ),
    kept(
        "non-pino number keeps PRIORITY",
        event('{"level":3,"msg":"x"}', unit="app.service", priority="3"),
        level="error",
        service="app",
    ),
    kept(
        "container names are kept verbatim",
        event("x", unit="docker.service", priority="3", identifier="api", CONTAINER_NAME="api.service"),
        level="error",
        service="api.service",
    ),
    kept(
        "container named like a transient unit",
        event("x", unit="docker.service", priority="3", identifier="r", CONTAINER_NAME="run-u1"),
        level="error",
        service="run-u1",
    ),
    kept(
        "ordinary run- unit keeps its name", event("x", unit="run-backup.service"), level="info", service="run-backup"
    ),
    kept(
        "tab-separated logfmt keeps quoted text quoted",
        loki('ts=1\tmsg="retry with level=debug later"\tcaller=x'),
        level="error",
        service="logyard-loki",
    ),
    kept(
        "logfmt key with @",
        event("@timestamp=2026-11-19T10:57:15Z level=error msg=hello", unit="app.service"),
        level="error",
        service="app",
    ),
    kept(
        "hex-looking ordinary unit keeps its name", event("x", unit="run-red.service"), level="info", service="run-red"
    ),
    kept("systemd 257 transient unit", event("x", unit="run-p935-i12345.service"), level="info", service="run"),
    kept("logind c-session", event("x", unit="session-c1.scope"), level="info", service="session"),
    # PRIORITY fallback and service names.
    kept("plain stderr line", event("boom", unit="app.service", priority="3"), level="error", service="app"),
    kept("plain notice", event("hello", unit="app.service", priority="5"), level="notice", service="app"),
    kept("login session", event("x", unit="session-5072.scope", priority="6"), level="info", service="session"),
    kept("transient run unit", event("x", unit="run-u19023.service", priority="6"), level="info", service="run"),
    kept(
        "transient run scope",
        event("x", unit="run-r0f3a9c0d1e2f3a4b5c6d7e8f9a0b1c2d.scope", priority="6"),
        level="info",
        service="run",
    ),
    kept(
        "user manager keeps its name",
        event("x", unit="user@1000.service", priority="6"),
        level="info",
        service="user@1000",
    ),
    kept(
        "sessionless name keeps it", event("x", unit="session-cleanup.service"), level="info", service="session-cleanup"
    ),
    kept("identifier when no unit", event("x", identifier="kernel", priority="4"), level="warning", service="kernel"),
    # The service label value is bounded (a caller sets SYSLOG_IDENTIFIER itself).
    kept(
        "transient unit loses its UUID",
        event("x", unit="traefik-tx-1ad480da-8457-43df-9cc6-6e552ef44e1f.service"),
        level="info",
        service="traefik-tx",
    ),
    kept(
        "uppercase UUID is cut too",
        event("x", unit="job-1AD480DA-8457-43DF-9CC6-6E552EF44E1F.service"),
        level="info",
        service="job",
    ),
    kept(
        "template instance loses its UUID",
        event("x", unit="traefik-tx-safe-restore@1ad480da-8457-43df-9cc6-6e552ef44e1f.service"),
        level="info",
        service="traefik-tx-safe-restore",
    ),
    kept(
        "other instances keep their name",
        event("x", unit="zpool-scrub@fast.service"),
        level="info",
        service="zpool-scrub@fast",
    ),
    kept("identifier in parentheses stays", event("x", identifier="(sd-pam)"), level="info", service="(sd-pam)"),
    kept(
        "identifier with a path stays",
        event("x", identifier="/etc/mysql/debian-start"),
        level="info",
        service="/etc/mysql/debian-start",
    ),
    kept(
        "escaped unit name stays",
        event("x", unit="systemd-fsck@dev-disk-by\\x2dlabel-data.service"),
        level="info",
        service="systemd-fsck@dev-disk-by\\x2dlabel-data",
    ),
    kept("identifier with a space", event("x", identifier="evil label"), level="info", service="journald"),
    kept("identifier with a quote", event("x", identifier='a"b'), level="info", service="journald"),
    kept("identifier with braces", event("x", identifier="{{ x }}"), level="info", service="journald"),
    kept("non-ascii identifier", event("x", identifier="d\u00e9mon"), level="info", service="journald"),
    kept("64 characters stay", event("x", identifier="a" * 64), level="info", service="a" * 64),
    kept("65 characters do not", event("x", identifier="a" * 65), level="info", service="journald"),
    kept(
        "long container name",
        event("x", unit="docker.service", CONTAINER_NAME="c" * 80),
        level="info",
        service="journald",
    ),
    # zap's console encoder (InfluxDB 2): the level column wins over PRIORITY 3.
    kept(
        "zap info on stderr",
        event(
            "2026-11-29T06:15:59.823883837Z\tinfo\tfound existing boltdb file, skipping setup wrapper"
            '\t{"system": "docker"}',
            unit="docker.service",
            priority="3",
            CONTAINER_NAME="graphyard-influxdb",
        ),
        level="info",
        service="graphyard-influxdb",
    ),
    kept(
        "zap warn",
        event("2026-11-29T06:15:59+01:00\twarn\tdisk is slow", unit="app.service", priority="3"),
        level="warning",
        service="app",
    ),
    kept(
        "zap-like line with an unknown word keeps PRIORITY",
        event("2026-11-29T06:15:59Z\tstarting\tx", unit="app.service", priority="3"),
        level="error",
        service="app",
    ),
]


def run_vector_test(tmp_path: Path, fragment: str, cases: list[dict[str, Any]]) -> subprocess.CompletedProcess[str]:
    config = tmp_path / "logyard.yaml"
    config.write_text(fragment)
    tests = tmp_path / "tests.yaml"
    tests.write_text(json.dumps({"tests": cases}))
    assert VECTOR is not None
    return subprocess.run(
        [VECTOR, "test", str(config), str(tests)], capture_output=True, text=True, timeout=120, check=False
    )


def test_remap_levels_floors_and_service_names(tmp_path: Path) -> None:
    result = run_vector_test(tmp_path, vector.render_fragment(vector_config()), CASES)

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert output.count("... passed") == len(CASES), output


def test_floors_follow_the_configuration(tmp_path: Path) -> None:
    cfg = vector_config(min_levels={"app": "error", "mnt-team\\x2ddata": "warning", LONG: "warning", "job": "error"})
    cases = [
        kept("loki info is shipped without its floor", loki("level=info msg=x"), level="info", service="logyard-loki"),
        kept(
            "otbr info is shipped without its floor",
            otbr("1d.00:00:00.000 [I] x: y"),
            level="info",
            service="otbr-agent",
        ),
        dropped("app warning below its floor", event("careful", unit="app.service", priority="4")),
        kept("app error at its floor", event("boom", unit="app.service", priority="3"), level="error", service="app"),
        dropped("escaped unit name floor", event("x", unit="mnt-team\\x2ddata.mount", priority="6")),
        dropped("floor keyed by a name the bound replaces", event("x", unit=LONG + ".service", priority="6")),
        dropped("floor keyed by the bounded name", event("x", unit="job-1ad480da-8457-43df-9cc6-6e552ef44e1f.service")),
    ]

    result = run_vector_test(tmp_path, vector.render_fragment(cfg), cases)

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert output.count("... passed") == len(cases), output


def test_min_levels_reject_unknown_levels_and_label_values() -> None:
    with pytest.raises(ValueError, match="literal_error"):
        vector_config(min_levels={"app": "verbose"})
    with pytest.raises(ValueError, match="string_pattern_mismatch"):
        vector_config(min_levels={'app"} ; abort': "info"})


def redacted(name: str, message: str, expected: str) -> dict[str, Any]:
    check = f"assert_eq!(.message, {json.dumps(expected)})"
    return {
        "name": name,
        "inputs": [
            {
                "insert_at": "normalize_logs",
                "type": "log",
                "log_fields": event(message, unit="matter-server.service", priority="6"),
            }
        ],
        "outputs": [{"extract_from": "normalize_logs", "conditions": [{"type": "vrl", "source": check}]}],
    }


# Dummy codes only (the Matter SDK's well-known test PIN and made-up digits).
REDACTION_CASES: list[dict[str, Any]] = [
    redacted(
        "chip commissioning window pincode",
        "[chip.ChipDeviceCtrl] Open Commissioning Window complete setting nodeid 25 pincode to 20202021",
        "[chip.ChipDeviceCtrl] Open Commissioning Window complete setting nodeid 25 pincode to REDACTED",
    ),
    redacted("setup pin code with colon", "Setup Pin Code: 20202021", "Setup Pin Code: REDACTED"),
    redacted("setup_pin_code field", "setup_pin_code=20202021 node=3", "setup_pin_code=REDACTED node=3"),
    redacted("manual pairing code", "Manual pairing code: [3497-011-2332]", "Manual pairing code: [REDACTED]"),
    redacted("passcode is", "passcode is 12345678", "passcode is REDACTED"),
    redacted("qr payload", "SetupQRCode: [MT:Y.K9042C00KA0648G00]", "SetupQRCode: [MT:REDACTED]"),
    redacted("node ids stay", "Commissioning node 25 complete", "Commissioning node 25 complete"),
    redacted("short numbers stay", "pincode length 8", "pincode length 8"),
]


def test_matter_setup_codes_are_redacted(tmp_path: Path) -> None:
    result = run_vector_test(tmp_path, vector.render_fragment(vector_config()), REDACTION_CASES)

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert output.count("... passed") == len(REDACTION_CASES), output
