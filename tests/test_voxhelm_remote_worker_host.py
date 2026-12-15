"""Remote-worker host script: Cohere extra and model, without root or a real download."""

from __future__ import annotations

import grp
import hashlib
import importlib.util
import io
import os
import pwd
from pathlib import Path
from typing import Any

import pytest

HOST = Path(__file__).parents[1] / "src/ops_deploy/services/voxhelm_remote_worker/files/voxhelm_remote_worker_host.py"
WEIGHTS = b"synthetic weights"
CONFIG = b"{}"


def load_host() -> Any:
    spec = importlib.util.spec_from_file_location("voxhelm_remote_worker_host_under_test", HOST)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def artifacts() -> list[dict[str, str]]:
    return [
        {
            "url": "https://example.test/config.json",
            "sha256": hashlib.sha256(CONFIG).hexdigest(),
            "dest": "config.json",
        },
        {
            "url": "https://example.test/model.safetensors",
            "sha256": hashlib.sha256(WEIGHTS).hexdigest(),
            "dest": "model.safetensors",
        },
    ]


def worker(tmp_path: Path, **overrides: Any) -> dict[str, Any]:
    return {
        "service_user": pwd.getpwuid(os.getuid()).pw_name,
        "service_group": grp.getgrgid(os.getgid()).gr_name,
        "config_dir": str(tmp_path / "config"),
        "cohere_enabled": True,
        "cohere_model_source": "",
        "cohere_model_dir": str(tmp_path / "models" / "cohere"),
        "cohere_artifacts": artifacts(),
        "preserved_artifacts": {},
        **overrides,
    }


@pytest.mark.parametrize(
    ("enabled", "extras", "expected"),
    [
        (False, ["diarization"], "voxhelm[diarization]==0.1.17"),
        (True, ["diarization"], "voxhelm[diarization,cohere]==0.1.17"),
        (True, ["cohere", "diarization"], "voxhelm[cohere,diarization]==0.1.17"),
        (True, [], "voxhelm[cohere]==0.1.17"),
        (False, [], "voxhelm==0.1.17"),
        (False, ["diarization", "diarization"], "voxhelm[diarization,diarization]==0.1.17"),
    ],
)
def test_package_spec_adds_the_cohere_extra_only_when_enabled(enabled: bool, extras: list[str], expected: str) -> None:
    host = load_host()
    c = {"package_name": "voxhelm", "package_version": "0.1.17", "package_extras": extras, "cohere_enabled": enabled}
    assert host.package_spec(c) == expected


def test_cohere_model_is_current_when_disabled(tmp_path: Path) -> None:
    host = load_host()
    assert host.cohere_model(worker(tmp_path, cohere_enabled=False), apply=True)
    assert not (tmp_path / "models").exists()


def test_cohere_model_source_is_used_in_place(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host = load_host()
    source = tmp_path / "control-model"
    source.mkdir()
    (source / "config.json").write_bytes(CONFIG)
    (source / "model.safetensors").write_bytes(WEIGHTS)
    monkeypatch.setattr(host, "fetch_pinned", lambda *args: pytest.fail("a source is never downloaded"))
    c = worker(tmp_path, cohere_model_source=str(source))
    assert host.cohere_model(c)
    assert host.cohere_model(c, apply=True)
    assert not (tmp_path / "models").exists()


def test_cohere_model_source_must_be_complete(tmp_path: Path) -> None:
    host = load_host()
    source = tmp_path / "control-model"
    source.mkdir()
    (source / "config.json").write_bytes(CONFIG)
    with pytest.raises(RuntimeError, match="Cohere model source is incomplete"):
        host.cohere_model(worker(tmp_path, cohere_model_source=str(source)))


def test_cohere_model_downloads_only_owed_artifacts_on_apply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host = load_host()
    c = worker(tmp_path)
    model_dir = Path(c["cohere_model_dir"])
    model_dir.mkdir(parents=True)
    (model_dir / "config.json").write_bytes(CONFIG)
    pins = {str(model_dir / "config.json"): artifacts()[0]["sha256"]}
    monkeypatch.setattr(host, "model_pin", lambda c, path: pins.get(str(path)))
    fetched: list[tuple[str, str, str]] = []
    monkeypatch.setattr(host, "fetch_pinned", lambda c, path, url, sha: fetched.append((str(path), url, sha)))
    assert not host.cohere_model(c)
    assert fetched == []
    assert host.cohere_model(c, apply=True)
    weights = artifacts()[1]
    assert fetched == [(str(model_dir / "model.safetensors"), weights["url"], weights["sha256"])]


def serve(monkeypatch: pytest.MonkeyPatch, host: Any, body: bytes) -> None:
    monkeypatch.setattr(host.urllib.request, "urlopen", lambda url, timeout: io.BytesIO(body))


def test_fetch_pinned_replaces_the_file_and_records_its_pin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host = load_host()
    c = worker(tmp_path)
    written: dict[str, dict[str, Any]] = {}
    monkeypatch.setattr(host, "put", lambda path, resource: written.update({path: resource}))
    serve(monkeypatch, host, WEIGHTS)
    target = tmp_path / "model.safetensors"
    target.write_bytes(b"old")
    host.fetch_pinned(c, target, "https://example.test/model.safetensors", artifacts()[1]["sha256"])
    assert target.read_bytes() == WEIGHTS
    assert (target.stat().st_mode & 0o777) == 0o640
    record = written[str(tmp_path / "config" / ".native-artifacts.json")]
    assert record["owner"] == "root"
    assert '"pin": "' + artifacts()[1]["sha256"] + '"' in record["content"]
    assert sorted(path.name for path in tmp_path.iterdir()) == ["model.safetensors"]


def test_fetch_pinned_keeps_the_current_file_on_a_checksum_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = load_host()
    monkeypatch.setattr(host, "put", lambda *args: pytest.fail("no pin is recorded"))
    serve(monkeypatch, host, b"tampered")
    target = tmp_path / "model.safetensors"
    target.write_bytes(b"old")
    with pytest.raises(RuntimeError, match="checksum differs"):
        host.fetch_pinned(worker(tmp_path), target, "https://example.test/model.safetensors", artifacts()[1]["sha256"])
    assert target.read_bytes() == b"old"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["model.safetensors"]


def test_cohere_runtime_asks_the_installed_worker_interpreter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host = load_host()
    tool = tmp_path / "tools" / "voxhelm" / "bin"
    tool.mkdir(parents=True)
    (tool / "python").write_text("")
    (tool / "voxhelm-remote-worker").write_text("")
    calls: list[list[str]] = []
    returncode = 0

    def fake_run(argv: list[str], c: dict[str, Any], user: Any = None, check: bool = True, extra: Any = None) -> Any:
        calls.append(argv)
        return type("R", (), {"returncode": returncode})()

    monkeypatch.setattr(host, "run", fake_run)
    c = worker(tmp_path, binary_path=str(tool / "voxhelm-remote-worker"))
    assert host.cohere_runtime(c)
    assert calls[0][0] == str((tool / "python").resolve())
    assert "-P" in calls[0]
    assert "mlx_audio" in calls[0][-1]
    returncode = 1
    assert not host.cohere_runtime(c)
    assert host.cohere_runtime({**c, "cohere_enabled": False})
    assert not host.cohere_runtime({**c, "binary_path": str(tmp_path / "missing")})
