"""Interpreter/package recovery planning without installing any local package."""

from __future__ import annotations

import inspect
import shlex
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from pyinfra.api import DeployError

from ops_deploy.services.paperless import python_runtime
from ops_deploy.services.paperless.config import PaperlessConfig
from ops_deploy.services.paperless.django import stop_units_command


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


def _script(command: str) -> str:
    """The shell script a service-user command runs."""
    argv = shlex.split(command)
    assert argv[:3] == ["runuser", "-u", "paperless"]
    return argv[-1]


def test_packages_come_from_the_release_lock_exactly() -> None:
    cfg = PaperlessConfig(traefik_domain="home.example.test")
    keep, stop, leave, sync, check, gunicorn = python_runtime.install_commands(cfg)
    assert "cp -a .venv .venv.previous.new" in _script(keep)
    assert stop == stop_units_command(cfg)
    assert _script(leave).endswith("uv pip uninstall --python /home/paperless/site/.venv/bin/python gunicorn")
    assert shlex.split(_script(sync).removeprefix("cd /home/paperless/site && ")) == [
        "env",
        "UV_PROJECT_ENVIRONMENT=/home/paperless/site/.venv",
        *("/usr/local/bin/uv", "sync", "--project", "/home/paperless/site/paperless-ngx-v3.6.2"),
        *("--frozen", "--no-dev", "--no-default-groups", "--extra", "postgres"),
        *("--python", "3.14", "--no-python-downloads"),
    ]
    assert "--no-deps --require-hashes -r -" in _script(gunicorn)
    assert f"gunicorn=={python_runtime.GUNICORN_VERSION} --hash=sha256:" in _script(gunicorn)
    assert _script(check) == _script(sync) + " --check"


def test_a_forced_reinstall_replaces_every_package() -> None:
    forced = PaperlessConfig(traefik_domain="home.example.test", force_reinstall=True)
    plain = PaperlessConfig(traefik_domain="home.example.test")
    assert _script(python_runtime.install_commands(forced)[3]).endswith(" --reinstall")
    assert "--reinstall" not in " ".join(python_runtime.install_commands(plain))


def test_only_a_difference_to_the_lock_installs_packages(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = PaperlessConfig(traefik_domain="home.example.test")
    operation = inspect.unwrap(python_runtime.install_packages)
    commands = list(python_runtime.install_commands(cfg))
    for current in (True, False):
        monkeypatch.setattr(python_runtime, "packages_current", lambda cfg, answer=current: answer)
        monkeypatch.setattr(python_runtime, "state", SimpleNamespace(is_executing=True))
        planned = [] if current else commands
        assert [str(command) for command in operation(cfg)] == planned
        assert [str(command) for command in operation(cfg, deferred=True)] == planned
        monkeypatch.setattr(python_runtime, "state", SimpleNamespace(is_executing=False))
        assert [str(command) for command in operation(cfg)] == planned
        # A prerequisite is still planned: nothing to inspect yet.
        assert [str(command) for command in operation(cfg, deferred=True)] == commands


@pytest.mark.parametrize(("answer", "expected"), [("current", True), ("pending", False)])
def test_package_state_known_answers(answer: str, expected: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(python_runtime, "probe", lambda *args, **kwargs: answer)
    assert python_runtime.packages_current(PaperlessConfig(traefik_domain="home.example.test")) is expected


@pytest.mark.parametrize("answer", [None, "", "error", "current\npending"])
def test_package_inspection_error_cannot_trigger_an_installation(
    answer: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(python_runtime, "probe", lambda *args, **kwargs: answer)
    with pytest.raises(DeployError, match="unknown package changes"):
        python_runtime.packages_current(PaperlessConfig(traefik_domain="home.example.test"))


OWN = f" - gunicorn=={python_runtime.GUNICORN_VERSION}"


@pytest.mark.parametrize(
    ("plan", "expected"),
    [
        (f"Would uninstall 1 package\n{OWN}\nWould update installer metadata", "current"),
        (f"Would uninstall 2 packages\n - leftover==1.0\n{OWN}", "pending"),  # left over
        (f"{OWN}\n - example==1.0\n + example==2.0", "pending"),  # older than locked
        (f"{OWN}\n ~ example==2.0", "pending"),
        (" - gunicorn==22.0.0", "pending"),
        ("Would make no changes", "pending"),  # gunicorn missing
        ("an output of another uv", "pending"),
    ],
)
def test_the_package_probe_reads_uvs_plan(plan: str, expected: str, tmp_path: Path) -> None:
    assert _run_probe(plan, 0, tmp_path).stdout == expected + "\n"


def test_the_package_probe_fails_with_uv(tmp_path: Path) -> None:
    result = _run_probe("error: no lock", 2, tmp_path)
    assert (result.returncode, result.stdout, result.stderr) == (1, "", "error: no lock\n")


def _run_probe(plan: str, status: int, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    """Run the probe's script with a uv that prints ``plan`` on stderr, as the real one does."""
    uv = tmp_path / "uv"
    uv.write_text(f"#!/bin/sh\nprintf '%s\\n' {shlex.quote(plan)} >&2\nexit {status}\n")
    uv.chmod(0o755)
    cfg = PaperlessConfig(
        traefik_domain="home.example.test", uv_install_dir=str(tmp_path), site_root=str(tmp_path / "site")
    )
    (tmp_path / "site").mkdir()
    script = _script(python_runtime.packages_probe(cfg))
    return subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=False, timeout=30)


def test_the_environment_before_the_change_is_kept_until_the_change_is_complete(tmp_path: Path) -> None:
    cfg = PaperlessConfig(traefik_domain="home.example.test", site_root=str(tmp_path / "site"))
    venv = tmp_path / "site/.venv"
    (venv / "bin").mkdir(parents=True)
    keep = _script(python_runtime.install_commands(cfg)[0])

    def run(content: str) -> str:
        (venv / "marker").write_text(content)
        subprocess.run(["sh", "-c", keep], check=True, timeout=30)
        return (tmp_path / "site/.venv.previous/marker").read_text()

    server = venv / "bin/gunicorn"
    server.touch(mode=0o755)
    assert run("first") == "first"
    assert run("second") == "second"
    server.unlink()  # the change removed gunicorn and then failed
    assert run("half changed") == "second"
    assert sorted(path.name for path in (tmp_path / "site").iterdir()) == [".venv", ".venv.previous"]


def test_a_custom_uv_binary_is_used_by_every_package_command(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = PaperlessConfig(traefik_domain="home.example.test", uv_install_dir="/opt/owned-uv")
    assert cfg.uv_binary == "/opt/owned-uv/uv"
    commands = [command for command in python_runtime.install_commands(cfg) if "uv " in command]
    assert len(commands) == 4
    assert all("/opt/owned-uv/uv " in command and "/usr/local/bin/uv" not in command for command in commands)
    monkeypatch.setattr(python_runtime, "interpreter_state", lambda cfg: "missing")
    monkeypatch.setattr(python_runtime, "state", SimpleNamespace(is_executing=True))
    operations = list(inspect.unwrap(python_runtime.ensure_venv)(cfg))
    assert len(operations) == 1
    assert "/opt/owned-uv/uv venv" in str(operations[0])
