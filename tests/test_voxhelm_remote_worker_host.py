"""Remote-worker host script: Cohere extra and model, without root or a real download."""

from __future__ import annotations

import grp
import hashlib
import importlib.util
import io
import json
import os
import platform
import pwd
import subprocess
import sys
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
        (False, ["diarization"], "voxhelm[diarization]"),
        (True, ["diarization"], "voxhelm[diarization,cohere]"),
        (True, ["cohere", "diarization"], "voxhelm[cohere,diarization]"),
        (True, [], "voxhelm[cohere]"),
        (False, [], "voxhelm"),
        (False, ["diarization", "diarization"], "voxhelm[diarization,diarization]"),
    ],
)
def test_package_spec_adds_the_cohere_extra_only_when_enabled(enabled: bool, extras: list[str], expected: str) -> None:
    host = load_host()
    c = {"package_name": "voxhelm", "package_commit": "a" * 40, "package_extras": extras, "cohere_enabled": enabled}
    assert host.package_spec(c) == expected + " @ git+https://github.com/ephes/voxhelm@" + "a" * 40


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


def test_worker_identity_uses_installed_git_source(tmp_path: Path) -> None:
    host = load_host()
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(tmp_path)], check=True)
    python = tmp_path / "bin/python"
    site = subprocess.check_output(
        [python, "-c", "import sysconfig;print(sysconfig.get_path('purelib'))"], text=True
    ).strip()
    info = Path(site) / "voxhelm-0.1.18.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Name: voxhelm\nVersion: 0.1.18\n")
    binary = tmp_path / "bin/voxhelm-remote-worker"
    binary.touch()
    c = worker(tmp_path, launchd_path=os.defpath)
    assert not host.tool_version(c, binary, "voxhelm")[0]
    source = {"url": "https://example.org/other", "vcs_info": {"vcs": "git", "commit_id": "a" * 40}}
    metadata = info / "direct_url.json"
    metadata.write_text(json.dumps(source))
    assert not host.tool_version(c, binary, "voxhelm")[0]
    source["url"] = "https://github.com/ephes/voxhelm"
    metadata.write_text(json.dumps(source))
    assert host.tool_version(c, binary, "voxhelm") == ("a" * 40, platform.python_version())


def test_worker_reinstalls_on_commit_drift_and_checks_before_recording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = load_host()
    transcript = tmp_path / "install.log"
    c = worker(
        tmp_path,
        package_commit="a" * 40,
        python_version="3.14.10",
        package_name="voxhelm",
        package_extras=["diarization"],
        force_install=False,
        public_index_url="https://pypi.org/simple",
        binary_path="worker",
        install_transcript_path=str(transcript),
        uv_bin="uv",
    )
    c["package_spec"] = host.package_spec(c)
    transcript.write_text("package=" + c["package_spec"] + "\n")
    installed = "b" * 40
    monkeypatch.setattr(host, "tool_version", lambda *args: (installed, "3.14.10"))
    calls: list[list[str]] = []

    def run(argv: list[str], *args: Any, **kwargs: Any) -> Any:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(host, "run", run)
    monkeypatch.setattr(host, "put", lambda *args: pytest.fail("must not record a failed install"))
    assert not host.runtime(c)
    with pytest.raises(RuntimeError, match="Git commit"):
        host.runtime(c, True)
    assert calls[0][-1] == "voxhelm[diarization,cohere] @ git+https://github.com/ephes/voxhelm@" + "a" * 40
    installed = "a" * 40
    assert host.runtime(c, True)
    assert len(calls) == 1
