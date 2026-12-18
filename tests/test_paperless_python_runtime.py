"""Interpreter/package recovery planning without installing any local package."""

from __future__ import annotations

import inspect
import shlex
from types import SimpleNamespace

import pytest
from pyinfra.api import DeployError

from ops_deploy.services.paperless import python_runtime
from ops_deploy.services.paperless.config import PaperlessConfig


@pytest.mark.parametrize(
    ("answer", "expected"),
    [("python=3.14", "current"), ("python=3.12", "wrong-version"), ("missing", "missing"), ("broken", "broken")],
)
def test_known_interpreter_recovery_states(answer: str, expected: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(python_runtime, "probe", lambda *args, **kwargs: answer)
    assert python_runtime.interpreter_state(PaperlessConfig(traefik_domain="home.example.test")) == expected


@pytest.mark.parametrize("answer", [None, "unsafe", "", "python=unknown"])
def test_unknown_interpreter_state_refuses(answer: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(python_runtime, "probe", lambda *args, **kwargs: answer)
    with pytest.raises(DeployError, match="unsafe or unknown"):
        python_runtime.interpreter_state(PaperlessConfig(traefik_domain="home.example.test"))


def test_original_install_commands_keep_all_constraints_and_order() -> None:
    cfg = PaperlessConfig(traefik_domain="home.example.test")
    commands = python_runtime.install_commands(cfg, application=True, supporting=True)
    assert len(commands) == 2
    scripts = [shlex.split(command)[-1] for command in commands]
    for script in scripts:
        assert script.startswith("cd /home/paperless/site && ")
        assert "--constraint /home/paperless/site/.python-security-constraints.txt" in script
    assert "-e '/home/paperless/site/paperless-ngx-v3.6.2[postgres]'" in scripts[0]
    assert scripts[1].endswith(" 'gunicorn>=23' whitenoise setproctitle")
    assert "--reinstall-package" not in scripts[1]
    # No install after the application may pin one of its dependencies: fido2
    # 1.1.3 pulled cryptography below Paperless 3.6.1's floor, so `uv pip check`
    # asked for the same installs, a reindex and a restart on every deploy.
    assert not any("==" in script or "--force-reinstall" in script for script in scripts)


def test_healthy_packages_skip_and_app_change_reapplies_supporting_packages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(python_runtime, "state", SimpleNamespace(is_executing=True))
    actual = {"python": True, "application": True, "supporting": True, "gunicorn_repair": False}
    monkeypatch.setattr(python_runtime, "package_state", lambda cfg: actual)
    cfg = PaperlessConfig(traefik_domain="home.example.test")
    operation = inspect.unwrap(python_runtime.install_packages)
    assert list(operation(cfg)) == []
    actual["application"] = False
    assert len(list(operation(cfg))) == 2
    actual["application"] = True
    actual["supporting"] = False
    assert len(list(operation(cfg))) == 1
    # gunicorn without readable version metadata: a targeted reinstall first.
    actual["gunicorn_repair"] = True
    first, *rest = list(operation(cfg))
    assert shlex.split(str(first))[-1].endswith("--reinstall-package gunicorn 'gunicorn>=23'")
    assert len(rest) == 1
    assert not any("--reinstall-package" in str(command) for command in rest)


def test_constraints_alone_never_force_package_install(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(python_runtime, "state", SimpleNamespace(is_executing=True))
    monkeypatch.setattr(
        python_runtime,
        "package_state",
        lambda cfg: {"python": True, "application": True, "supporting": True, "gunicorn_repair": False},
    )
    cfg = PaperlessConfig(traefik_domain="home.example.test")
    assert python_runtime.constraints_text() == "certifi>=2026.10.19\npip>=26.2.2\n"
    assert list(inspect.unwrap(python_runtime.install_packages)(cfg, deferred=True)) == []


@pytest.mark.parametrize(("answer", "expected"), [("current", True), ("pending", False)])
def test_dependency_consistency_known_states(
    answer: str | None, expected: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(python_runtime, "probe", lambda *args, **kwargs: answer)
    assert python_runtime.dependencies_current(PaperlessConfig(traefik_domain="home.example.test")) is expected


@pytest.mark.parametrize("answer", [None, "", "error", "current\npending"])
def test_dependency_inspection_error_cannot_trigger_package_repair(
    answer: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(python_runtime, "probe", lambda *args, **kwargs: answer)
    with pytest.raises(DeployError, match="unknown package changes"):
        python_runtime.dependencies_current(PaperlessConfig(traefik_domain="home.example.test"))


def test_missing_dependency_invalidates_otherwise_current_application(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        python_runtime,
        "probe",
        lambda *args, **kwargs: '{"python":true,"application":true,"supporting":true,"gunicorn_repair":false}',
    )
    monkeypatch.setattr(python_runtime, "dependencies_current", lambda cfg: False)
    assert python_runtime.package_state(PaperlessConfig(traefik_domain="home.example.test")) == {
        "python": True,
        "application": False,
        "supporting": True,
        "gunicorn_repair": False,
    }


def test_original_custom_uv_binary_is_used_by_every_package_command(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = PaperlessConfig(traefik_domain="home.example.test", uv_install_dir="/opt/owned-uv")
    assert cfg.uv_binary == "/opt/owned-uv/uv"
    commands = python_runtime.install_commands(cfg, application=True, supporting=True)
    assert all("/opt/owned-uv/uv pip install" in command for command in commands)
    observed = []

    def probe(command: str, **kwargs: object) -> str:
        observed.append(command)
        return "current"

    monkeypatch.setattr(python_runtime, "probe", probe)
    assert python_runtime.dependencies_current(cfg)
    assert "/opt/owned-uv/uv pip check" in observed[0]
    monkeypatch.setattr(python_runtime, "interpreter_state", lambda cfg: "missing")
    monkeypatch.setattr(python_runtime, "state", SimpleNamespace(is_executing=True))
    operations = list(inspect.unwrap(python_runtime.ensure_venv)(cfg))
    assert len(operations) == 1
    assert "/opt/owned-uv/uv venv" in str(operations[0])
