"""Native MeTube config and golden host files, including persistent-path guards."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from pydantic import SecretStr

from ops_deploy.core.config import ConfigValidationError
from ops_deploy.core.git_source import SourceTree
from ops_deploy.helpers import BasicAuth
from ops_deploy.services.metube import MetubeConfig, deploy_metube
from ops_deploy.services.metube.deploy import PACKAGE, render, render_env, render_unit, template_vars
from ops_deploy.testing import run_deploy_fake
from tests import fakehost
from tests.goldens import assert_golden

GOLDEN = Path(__file__).parent / "golden" / "metube"
AUTH = BasicAuth(user="admin", password=SecretStr("owned-fixture-password"))


@pytest.mark.parametrize(
    ("case", "changes"),
    [("defaults", {}), ("port-mounts", {"port": 8083, "mounts_required": ("/mnt/cryptdata/media",)})],
)
def test_env_and_unit_are_golden(case: str, changes: dict[str, Any]) -> None:
    """The host files stay what hosts have today (recorded while equal to the retired role's; tests/goldens.py)."""

    cfg = MetubeConfig(**changes)
    assert_golden(GOLDEN / case / "metube.env", render_env(cfg))
    assert_golden(GOLDEN / case / "metube.service", render_unit(cfg))


@pytest.mark.parametrize(("case", "auth"), [("no-auth", None), ("auth", AUTH)])
def test_route_is_golden(case: str, auth: BasicAuth | None) -> None:
    cfg = MetubeConfig()
    hashed = "$2y$05$fixture" if auth else None
    route = render(PACKAGE, "metube-traefik.yml.j2", **template_vars(cfg, auth, hashed))
    assert_golden(GOLDEN / case / "metube-traefik.yml", route)


def test_unit_without_mounts_has_no_mount_requirement() -> None:
    assert "RequiresMountsFor" not in render_unit(MetubeConfig())


def test_unit_requires_every_mount_in_its_unit_section() -> None:
    unit = render_unit(MetubeConfig(mounts_required=("/mnt/cryptdata/media", "/srv/extra")))
    assert unit.split("\n\n", 1)[0].splitlines() == [
        "[Unit]",
        "Description=MeTube (yt-dlp web UI)",
        "After=network.target",
        "RequiresMountsFor=/mnt/cryptdata/media /srv/extra",
    ]


@pytest.mark.parametrize("mount", ["relative/path", "/mnt/with space", "/mnt/a\nExecStartPre=/bin/x", "/mnt/%i", "/"])
def test_refuses_mounts_that_are_not_plain_paths(mount: str) -> None:
    with pytest.raises((ConfigValidationError, ValueError)):
        MetubeConfig(mounts_required=(mount,))


@pytest.mark.parametrize(
    "changes",
    [
        {"site_path": "/"},
        {"env_dir": "/var/lib/metube"},
        {"env_dir": "/srv/metube"},
        {"build_root": "/opt/metube/ui"},
        {"download_dir": "/opt/metube/downloads"},
        {"state_dir": "/var/cache/metube/state"},
        {"home": "/opt"},
        {"temp_dir": "/a/../tmp"},
    ],
)
def test_refuses_source_or_staging_overlap_with_retained_data(changes: dict[str, Any]) -> None:
    with pytest.raises(ConfigValidationError):
        MetubeConfig(**changes)


def test_stale_candidate_lock_refused_before_any_host_command(tmp_path: Path) -> None:
    (tmp_path / "uv.lock").write_text('[[package]]\nname="certifi"\nversion="2026.7.22"\n')
    with (
        patch("ops_deploy.services.metube.deploy.fetch_source", return_value=SourceTree(tmp_path, "a" * 40)),
        pytest.raises(ValueError, match="security floor"),
    ):
        run_deploy_fake(deploy_metube, MetubeConfig(), AUTH, responses=fakehost.LINUX)


def load_pipeline() -> Any:
    path = Path(__file__).parents[1] / "src/ops_deploy/services/metube/files/pipeline.py"
    spec = importlib.util.spec_from_file_location("metube_pipeline", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(("failure", "message"), [("failed", "build failed"), ("missing", "no browser/index.html")])
def test_ui_build_configuration_rollout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str, message: str
) -> None:
    pipeline = load_pipeline()
    stage, live = tmp_path / "stage", tmp_path / "live"
    commit = "a" * 40
    cfg = {
        "commit": commit,
        "ui_build_configuration": "production",
        "build_dir": str(stage),
        "site_path": str(live),
        "stage_venv": str(stage / "venv"),
        "venv_path": str(live / "venv"),
        "build_root": str(tmp_path),
        "protect_queue": False,
        "trust_script": "",
    }
    entry = Path("ui/dist/metube/browser/index.html")
    stamp = entry.parent.parent / ".metube-ui-rev"
    for path in (stage, live):
        (path / entry).parent.mkdir(parents=True)
        (path / entry).write_text("legacy")
        (path / stamp).write_text(commit + "\n")

    monkeypatch.setattr(pipeline, "checkout", lambda *args: None)
    monkeypatch.setattr(pipeline, "revision", lambda path: commit)
    monkeypatch.setattr(pipeline, "sync", lambda *args: None)
    monkeypatch.setattr(pipeline, "runtime_changed", lambda *args: False)
    builds: list[str] = []
    outcome = "ok"

    def run(argv: list[str], *, cwd: Path | None = None, **kwargs: Any) -> None:
        if argv[:3] == ["npm", "run", "build"]:
            assert cwd == stage / "ui"
            assert argv[-2] == "--configuration"
            builds.append(argv[-1])
            if outcome != "missing":
                (stage / entry).parent.mkdir(parents=True)
                (stage / entry).write_text(argv[-1])
            if outcome == "failed":
                raise RuntimeError("build failed")

    monkeypatch.setattr(pipeline, "run", run)

    def publish() -> None:
        assert pipeline.status(cfg, "live")
        pipeline.apply(cfg, "live")
        (live / ".ops-deploy-metube-pending").unlink()  # deploy clears this after health passes
        assert (live / entry).read_text() == cfg["ui_build_configuration"]
        assert not pipeline.status(cfg, "live")

    assert pipeline.status(cfg, "stage")
    pipeline.apply(cfg, "stage")
    publish()

    cfg["ui_build_configuration"] = "development"
    assert pipeline.status(cfg, "stage")
    assert pipeline.status(cfg, "live")
    outcome = failure
    with pytest.raises(RuntimeError, match=message):
        pipeline.apply(cfg, "stage")
    assert not (stage / stamp).exists()
    with pytest.raises(RuntimeError, match="staging is incomplete"):
        pipeline.apply(cfg, "live")
    assert (live / entry).read_text() == "production"
    assert not (live / ".ops-deploy-metube-pending").exists()

    outcome = "ok"
    pipeline.apply(cfg, "stage")
    publish()
    assert not pipeline.status(cfg, "stage")
    assert builds == ["production", "development", "development"]
    (live / entry).unlink()
    assert pipeline.status(cfg, "live")
    assert not pipeline.ui_good(stage, {**cfg, "commit": "b" * 40})


def test_queue_probe_refuses_pending_without_changing_history() -> None:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    history = {"queue": [], "pending": [{"owned": "fixture"}], "done": []}
    requests: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(history).encode())

        def log_message(self, _format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        with pytest.raises(RuntimeError, match="active/queued work"):
            load_pipeline().quiet({"health_url": f"http://127.0.0.1:{server.server_port}/"})
        assert requests == ["/history"]
        assert history["pending"] == [{"owned": "fixture"}]
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_pipeline_failure_stops_live_configuration_and_rollout(tmp_path: Path) -> None:
    (tmp_path / "uv.lock").write_text("version = 1\n")
    responses = {
        "apply stage": {"success": False, "stderr": "owned staged build failure"},
        "/usr/local/bin/uv --version": ["uv 0.13.10 (x86_64-unknown-linux-gnu)"],
        "/usr/local/bin/uvx --version": ["uvx 0.13.10 (x86_64-unknown-linux-gnu)"],
        "node --version": ["v24.22.1"],
        **fakehost.file("/usr/local/bin/uv", "binary", mode="-rwxr-xr-x"),
        **fakehost.file("/usr/local/bin/uvx", "binary", mode="-rwxr-xr-x"),
        **fakehost.LINUX,
    }
    with patch("ops_deploy.services.metube.deploy.fetch_source", return_value=SourceTree(tmp_path, "a" * 40)):
        run = run_deploy_fake(deploy_metube, MetubeConfig(extra_groups=()), AUTH, responses=responses)
    assert not run.succeeded
    commands = run.executed_commands
    assert any("apply stage" in command for command in commands)
    assert not any("apply live" in command for command in commands)
    assert not any("systemctl restart metube" in command for command in commands)
    assert not any(path == "/etc/metube/metube.env" for path, _data in run.uploads)
    assert not any(path == "/etc/traefik/dynamic/metube.yml" for path, _data in run.uploads)


@pytest.mark.parametrize("drift", ["none", "env-content", "env-mode", "mounts-added"])
def test_rollout_guard_only_queries_busy_queue_for_actual_live_drift(drift: str) -> None:
    from pyinfra.api import deploy

    from ops_deploy.services.metube.deploy import _rollout_guard, pipeline_config

    deployed = MetubeConfig(extra_groups=())
    # Adding a required mount changes the unit: a rollout, guarded like any other.
    cfg = (
        deployed.model_copy(update={"mounts_required": ("/mnt/cryptdata/media",)})
        if drift == "mounts-added"
        else deployed
    )
    env = render_env(cfg) if drift != "env-content" else "owned changed environment\n"
    responses = {
        "status live": ["current"],
        **fakehost.file(str(cfg.env_file), env, mode="-rw-------" if drift == "env-mode" else "-rw-r--r--"),
        **fakehost.file("/etc/systemd/system/metube.service", render_unit(deployed)),
    }

    @deploy("Guard fixture")
    def guard() -> None:
        _rollout_guard(cfg=cfg, data=pipeline_config(cfg, "a" * 40, "b" * 64))

    run = run_deploy_fake(guard, responses=responses)
    assert run.succeeded
    commands = [command for command in run.executed_commands if "quiet live" in command]
    if drift == "none":
        assert commands == []
    else:
        assert len(commands) == 1
        assert "systemctl is-active --quiet metube" in commands[0]


def test_explicit_metube_uv_pin_keeps_its_matching_checksums(tmp_path: Path) -> None:
    (tmp_path / "uv.lock").write_text("version = 1\n")
    responses = {
        "node --version": ["v24.22.1"],
        "uname -m": ["x86_64"],
        **fakehost.LINUX,
    }
    with patch("ops_deploy.services.metube.deploy.fetch_source", return_value=SourceTree(tmp_path, "a" * 40)):
        run = run_deploy_fake(deploy_metube, MetubeConfig(extra_groups=()), AUTH, responses=responses)
    assert run.succeeded, run.error
    install = next(command for command in run.executed_commands if "release.tar.gz" in command)
    assert "/download/0.13.10/uv-x86_64-unknown-linux-gnu.tar.gz" in install
    assert "bf65ac1a0af10f92c522d91ac096c7c0a39657647b155577e7836c2cbbb4526c" in install
    assert "/download/0.13.4/" not in install


PYTHON_FIND = "uv python find --managed-python --system --no-python-downloads --no-cache 3.15.3"


@pytest.mark.parametrize("present", [False, True])
def test_pinned_release_is_installed_for_the_service_user_before_staging(tmp_path: Path, present: bool) -> None:
    """uv 0.13.10's catalog lacks 3.15.3: ensure_python installs it from the pinned catalog, once."""

    (tmp_path / "uv.lock").write_text("version = 1\n")
    responses = {
        "node --version": ["v24.22.1"],
        "uname -m": ["x86_64"],
        **({PYTHON_FIND: ["present"]} if present else {}),
        **fakehost.LINUX,
    }
    with patch("ops_deploy.services.metube.deploy.fetch_source", return_value=SourceTree(tmp_path, "a" * 40)):
        run = run_deploy_fake(deploy_metube, MetubeConfig(extra_groups=()), AUTH, responses=responses)
    assert run.succeeded, run.error
    lookup = next(command for command in run.fact_commands if PYTHON_FIND in command)
    assert "runuser -u metube -- env HOME=/var/lib/metube" in lookup
    commands = run.executed_commands
    installs = [index for index, command in enumerate(commands) if "uv python install --no-bin 3.15.3" in command]
    if present:
        assert installs == []
        return
    [install] = installs
    assert "runuser -u metube -- env HOME=/var/lib/metube UV_PYTHON_DOWNLOADS=manual" in commands[install]
    assert "UV_PYTHON_DOWNLOADS_JSON_URL=https://raw.githubusercontent.com/astral-sh/uv/" in commands[install]
    stage = next(index for index, command in enumerate(commands) if "apply stage" in command)
    assert install < stage


def test_pipeline_syncs_with_the_configured_release() -> None:
    from ops_deploy.services.metube.deploy import pipeline_config

    data = pipeline_config(MetubeConfig(extra_groups=()), "a" * 40, "b" * 64)
    assert data["python_version"] == "3.15.3"
    module = load_pipeline()
    calls: list[list[str]] = []
    with patch.object(module, "run", side_effect=lambda argv, **_kwargs: calls.append(argv)):
        module.sync(data, Path("/opt/metube"), Path("/opt/metube/venv"))
    assert calls == [["/usr/local/bin/uv", "sync", "--frozen", "--no-dev", "--python", "3.15.3"]]
