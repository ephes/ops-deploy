from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest

HOST = Path(__file__).parents[1] / "src/ops_deploy/services/voxhelm/files/voxhelm_host.py"


def load_host() -> Any:
    spec = importlib.util.spec_from_file_location("voxhelm_host_under_test", HOST)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_wait_unloaded_polls_until_bootout_finished(monkeypatch: pytest.MonkeyPatch) -> None:
    host = load_host()
    states = iter([(True, False), (True, False), (False, False)])
    sleeps: list[float] = []
    monkeypatch.setattr(host, "job", lambda c, unit: next(states))
    monkeypatch.setattr(host.time, "sleep", sleeps.append)
    host.wait_unloaded({}, {"label": "x"})
    assert sleeps == [0.5, 0.5]


def test_wait_unloaded_fails_when_job_stays_loaded(monkeypatch: pytest.MonkeyPatch) -> None:
    host = load_host()
    monkeypatch.setattr(host, "job", lambda c, unit: (True, True))
    monkeypatch.setattr(host.time, "sleep", lambda seconds: None)
    with pytest.raises(RuntimeError, match="did not unload"):
        host.wait_unloaded({}, {"label": "x"}, timeout=0.0)


@pytest.mark.parametrize(
    ("backend", "enabled", "expected"),
    [("parakeet-mlx", True, True), ("mlx", True, False), ("parakeet-mlx", False, False)],
)
def test_selected_extras_adds_parakeet_for_the_inprocess_wyoming_backend(
    backend: str, enabled: bool, expected: bool
) -> None:
    host = load_host()
    c = {
        "uv_extras": [],
        "diarization_backend": "none",
        "tts_kokoro_enabled": False,
        "tts_language_routing_enabled": False,
        "wyoming_stt_enabled": enabled,
        "wyoming_stt_backend": backend,
    }
    assert ("parakeet" in host.selected_extras(c)) is expected


@pytest.mark.parametrize(("enabled", "expected"), [(True, True), (False, False)])
def test_selected_extras_adds_parakeet_for_the_cli(enabled: bool, expected: bool) -> None:
    host = load_host()
    c = {
        "uv_extras": [],
        "diarization_backend": "none",
        "tts_kokoro_enabled": False,
        "tts_language_routing_enabled": False,
        "wyoming_stt_enabled": True,
        "wyoming_stt_backend": "mlx",
        "parakeet_cli_enabled": enabled,
    }
    assert ("parakeet" in host.selected_extras(c)) is expected


def test_parakeet_cli_ready_needs_an_executable_cli_only_when_enabled(tmp_path: Path) -> None:
    host = load_host()
    c = {"app_dir": str(tmp_path), "parakeet_cli_enabled": True}
    assert host.parakeet_cli_ready({**c, "parakeet_cli_enabled": False})
    assert not host.parakeet_cli_ready(c)
    cli = tmp_path / ".venv/bin/parakeet-mlx"
    cli.parent.mkdir(parents=True)
    cli.write_text("#!/bin/sh\n")
    cli.chmod(0o644)
    assert not host.parakeet_cli_ready(c)
    cli.chmod(0o755)
    assert host.parakeet_cli_ready(c)


def test_runtime_current_is_stale_without_the_enabled_parakeet_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = load_host()
    python = tmp_path / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text("")
    c = {
        "app_dir": str(tmp_path),
        "project_version": "1",
        "python_version": "3.14",
        "uv_extras": [],
        "diarization_backend": "none",
        "tts_kokoro_enabled": False,
        "tts_language_routing_enabled": False,
        "parakeet_cli_enabled": True,
    }
    monkeypatch.setattr(host, "pending", lambda c: tmp_path / "pending")
    monkeypatch.setattr(host, "run", lambda *a, **k: type("R", (), {"returncode": 0, "stdout": '["1", "3.14", []]'})())
    assert host.runtime_current(c) is False
    assert host.runtime_current({**c, "parakeet_cli_enabled": False}) is True


def test_runtime_apply_reinstalls_a_missing_parakeet_launcher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host = load_host()
    calls: list[list[str]] = []
    cli = tmp_path / ".venv/bin/parakeet-mlx"
    (tmp_path / ".venv/bin").mkdir(parents=True)

    def fake_run(argv: list[str], c: dict[str, Any], check: bool = True, cwd: Any = None, extra: Any = None) -> Any:
        calls.append(list(argv))
        if "--reinstall-package" in argv:
            cli.write_text("#!/bin/sh\n")
            cli.chmod(0o755)
        return type("R", (), {"returncode": 0, "stdout": "/py\n"})()

    monkeypatch.setattr(host, "run", fake_run)
    monkeypatch.setattr(host, "mark", lambda c: None)
    c = {
        "app_dir": str(tmp_path),
        "uv_bin": "uv",
        "python_version": "3.14",
        "uv_extras": [],
        "diarization_backend": "none",
        "tts_kokoro_enabled": False,
        "tts_language_routing_enabled": False,
        "parakeet_cli_enabled": True,
    }
    host.runtime_apply(c)
    syncs = [argv for argv in calls if argv[1:2] == ["sync"]]
    assert syncs[-1][-2:] == ["--reinstall-package", "parakeet-mlx"]
    assert len(syncs) == 2

    cli.unlink()
    monkeypatch.setattr(host, "run", lambda *a, **k: type("R", (), {"returncode": 0, "stdout": "/py\n"})())
    with pytest.raises(RuntimeError, match="no executable parakeet-mlx"):
        host.runtime_apply(c)
