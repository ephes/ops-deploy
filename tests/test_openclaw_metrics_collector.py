"""Exercise the deployed collector with synthetic state and session files."""

import argparse
import json
import os
import stat
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from ops_deploy.services.openclaw import layout
from ops_deploy.services.openclaw.validate import ValidationError, validate
from tests.test_openclaw_golden import role_variables


@pytest.fixture
def collector() -> ModuleType:
    script = layout.metrics_files(role_variables("production"), "")["collector"]
    module = ModuleType("metrics_collector")
    exec(compile(script.content, script.path, "exec"), module.__dict__)
    return module


def test_cleanup_only_expired_attempts(collector: ModuleType, tmp_path: Path) -> None:
    base = role_variables("production")["openclaw_metrics_endpoint_synthetic_canary_session_id"]
    attempt = collector.build_canary_attempt_session_id(base, 123, 2)
    assert attempt == f"{base}-123-a2"
    expired = {attempt + ".jsonl", f"{base}-42-a1.jsonl.deleted.123"}
    old_neighbors = {
        base,
        base + ".jsonl",
        base + "-main.jsonl",
        base + "-123-a0.jsonl",
        base + "-123-a1",
        base + "-123-a1-copy.jsonl",
        "probe-other-123-a2.jsonl",
        "sessions.json",
    }
    fresh = f"{base}-124-a1.jsonl"
    now = 200000
    for name in expired | old_neighbors | {fresh}:
        path = tmp_path / name
        path.touch()
        timestamp = now - 86400 + int(name == fresh)
        os.utime(path, (timestamp, timestamp))
    assert collector.cleanup_synthetic_canary_sessions(str(tmp_path), base, 0, now) == 0
    assert collector.cleanup_synthetic_canary_sessions(str(tmp_path), base, 86400, now) == len(expired)
    assert {p.name for p in tmp_path.iterdir()} == old_neighbors | {fresh}


def test_session_id_validated_before_collection(
    collector: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    variables = role_variables("production")
    variables["openclaw_metrics_endpoint_synthetic_canary_session_id"] = "main"
    with pytest.raises(ValidationError, match="synthetic_canary_session_id"):
        validate(variables)
    monkeypatch.setattr(
        collector.sys,
        "argv",
        [
            "collector",
            "--output",
            str(tmp_path / "out"),
            "--container",
            "fixture",
            "--synthetic-canary-session-id",
            "main",
        ],
    )
    monkeypatch.setattr(collector, "run_json_command", lambda *a, **kw: pytest.fail("unexpected docker command"))
    with pytest.raises(SystemExit) as exc:
        collector.main()
    assert exc.value.code == 2
    assert "--synthetic-canary-session-id" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


def test_json_mode_at_publication(collector: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "state.json"
    replace = os.replace

    def observe(source: str, dest: str) -> None:
        assert stat.S_IMODE(Path(source).stat().st_mode) == 0o640
        replace(source, dest)

    monkeypatch.setattr(collector.os, "replace", observe)
    collector.save_json_atomic(str(path), {"ok": True}, mode=0o640)
    assert json.loads(path.read_text()) == {"ok": True}


@pytest.mark.parametrize(
    ("observed", "expected", "ok"),
    [
        ("OK", "OK", True),
        ("note\n OK \nend", "OK", True),
        ("not OK", "OK", False),
        ("", "", False),
    ],
)
def test_canary_reply(collector: ModuleType, observed: str, expected: str, ok: bool) -> None:
    assert collector.canary_expected_match(observed, expected) is ok


@pytest.mark.parametrize(
    ("telegram", "ok"),
    [
        ({"running": True, "connected": True}, True),
        ({"accounts": {"one": {"running": True, "connected": True}}}, True),
        ({"running": True, "probe": {"ok": True}}, True),
        ({"connected": True}, False),
    ],
)
def test_telegram_health(collector: ModuleType, telegram: dict[str, Any], ok: bool) -> None:
    assert collector.resolve_telegram_probe_ok({"channels": {"telegram": telegram}}) is ok


def test_broken_state(collector: ModuleType, tmp_path: Path) -> None:
    path = tmp_path / "canary.json"
    path.write_text("{")
    assert collector.load_canary_state(str(path)) == collector.default_canary_state()


@pytest.mark.parametrize("service", ["calendar", "paperless"])
@pytest.mark.parametrize(("epochs", "count", "repeated"), [([899, 900], 1, False), ([899, 900, 999], 2, True)])
def test_auth_window(
    collector: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    service: str,
    epochs: list[int],
    count: int,
    repeated: bool,
) -> None:
    monkeypatch.setattr(collector.time, "time", lambda: 1000)
    state = {"auth_failure_epochs": epochs}
    path = tmp_path / "health.json"
    path.write_text(json.dumps({"calendars": {"work": state}} if service == "calendar" else state))
    args = argparse.Namespace(
        **{
            f"{service}_auth_enabled": True,
            f"{service}_auth_window_seconds": 100,
            f"{service}_auth_failure_threshold": 2,
            f"{service}_health_state_path": str(path),
        }
    )
    payload = collector.build_payload()
    getattr(collector, f"apply_{service}_auth_health")(args, payload)
    auth = payload["openclaw"][service]["auth"]
    assert auth["total_recent_failures"] == count
    assert auth["has_repeated_failures"] is repeated
