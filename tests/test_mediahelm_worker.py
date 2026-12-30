"""A Mediahelm worker on a Mac: rendering, transport and the host program (no root, no launchd)."""

from __future__ import annotations

import ast
import importlib.util
import io
import json
import os
import plistlib
import pwd
import subprocess
import tarfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ops_deploy.core import ConfigValidationError, SecretRef, SecretValues
from ops_deploy.services.mediahelm_worker import MediahelmWorkerConfig, deploy_mediahelm_worker
from ops_deploy.services.mediahelm_worker.deploy import payload, render_files, source_archive
from ops_deploy.testing import run_deploy_fake
from tests.mediahelm_fixtures import SOURCE_FILES, key, make_source

HOST = Path(__file__).parents[1] / "src/ops_deploy/services/mediahelm_worker/files/mediahelm_worker_host.py"
ME = pwd.getpwuid(os.getuid())
SECRETS = SecretValues(SecretRef("secrets/prod/mediahelm.yml"), {"worker_key": key("worker_key_studio")})


def make_cfg(tmp_path: Path, **overrides: Any) -> MediahelmWorkerConfig:
    settings: dict[str, Any] = {
        "user": "worker",
        "home": "/Users/worker",
        "source_path": make_source(tmp_path),
        "python_version": "3.14.10",
        "url": "http://intake.example.invalid:10077",
        "secrets": SecretRef("secrets/prod/mediahelm.yml"),
    }
    return MediahelmWorkerConfig(**{**settings, **overrides})


def environment(text: str) -> dict[str, str]:
    return dict(line.split("=", 1) for line in text.splitlines() if not line.startswith("#"))


def test_environment_never_falls_back_to_the_processor(tmp_path: Path) -> None:
    env = environment(render_files(make_cfg(tmp_path), SECRETS)["worker.env"]["content"])

    assert env == {
        "MEDIAHELM_URL": "http://intake.example.invalid:10077",
        "MEDIAHELM_ALLOW_HTTP": "1",
        "MEDIAHELM_WORKER_KEY": SECRETS["worker_key"],
        "MEDIAHELM_WORK_DIR": "/opt/apps/mediahelm-worker/local/work",
        "MEDIAHELM_VIDEO_ENCODER": "h264_videotoolbox",
        "MEDIAHELM_VIDEO_JOBS": "1",
        "MEDIAHELM_NICE": "10",
    }
    https = make_cfg(tmp_path, url="https://intake.example.invalid", image_jobs=2)
    env = environment(render_files(https, SECRETS)["worker.env"]["content"])
    assert "MEDIAHELM_ALLOW_HTTP" not in env
    assert env["MEDIAHELM_IMAGE_JOBS"] == "2"


@pytest.mark.parametrize(("session", "user"), [("daemon", "worker"), ("agent", None)])
def test_property_list(tmp_path: Path, session: str, user: str | None) -> None:
    files = render_files(make_cfg(tmp_path, session=session), SECRETS)
    plist = plistlib.loads(files["worker.plist"]["content"].encode())

    # launchd refuses UserName in an agent of a user.
    assert plist.get("UserName") == user
    assert plist["KeepAlive"] is plist["RunAtLoad"] is plist["LowPriorityIO"] is True
    assert plist["EnvironmentVariables"]["PATH"].startswith("/opt/homebrew/bin:")
    assert SECRETS["worker_key"] not in files["worker.plist"]["content"] + files["worker.sh"]["content"]
    assert files["worker.env"]["mode"] == 0o400


def test_source_archive_has_the_program_only_and_is_stable(tmp_path: Path) -> None:
    source = make_source(tmp_path)
    archive = source_archive(source)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        assert tar.getnames() == sorted(name for name in SOURCE_FILES if not name.startswith("tests/"))
    os.utime(source / "uv.lock", (1, 1))
    assert source_archive(source) == archive
    (source / "src/mediahelm/worker/run.py").write_text("# changed\n")
    assert source_archive(source) != archive


def test_deploy_sends_the_key_on_stdin_only(tmp_path: Path) -> None:
    run = run_deploy_fake(deploy_mediahelm_worker, make_cfg(tmp_path), SECRETS, responses={" status ": ["drift"]})

    assert run.succeeded, run.error
    ((command, content),) = run.stdin
    assert " apply " in command
    assert SECRETS["worker_key"] in content
    commands = "\n".join(run.executed_commands)
    assert SECRETS["worker_key"] not in commands


def test_deploy_of_a_current_worker_only_checks(tmp_path: Path) -> None:
    run = run_deploy_fake(deploy_mediahelm_worker, make_cfg(tmp_path), SECRETS, responses={" status ": ["current"]})

    assert run.succeeded, run.error
    assert run.stdin == []
    assert run.mutating_changed_ops == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"url": "intake.example.invalid"},
        {"url": "http://intake.example.invalid/path;rm"},
        {"python_version": "3.14"},
        {"video_encoder": "auto"},
        {"video_jobs": 0, "image_jobs": 0},
        {"site_path": "/opt"},
        {"home": "/Users/../etc"},
        {"log_path": "/private/var/log/a b/worker.log"},
    ],
)
def test_config_refuses(tmp_path: Path, overrides: dict[str, Any]) -> None:
    with pytest.raises(ConfigValidationError):
        make_cfg(tmp_path, **overrides)


def test_a_weak_key_is_refused_without_showing_it(tmp_path: Path) -> None:
    weak = SecretValues(SecretRef("secrets/prod/mediahelm.yml"), {"worker_key": "short-secret"})
    with pytest.raises(ValueError, match="new-key") as error:
        run_deploy_fake(deploy_mediahelm_worker, make_cfg(tmp_path), weak)
    assert "short-secret" not in str(error.value)


class Mac:
    """Stands in for launchd, sudo, uv and Homebrew; everything else happens in a temporary directory."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session: str = "daemon") -> None:
        spec = importlib.util.spec_from_file_location("mediahelm_worker_host_under_test", HOST)
        assert spec is not None
        assert spec.loader is not None
        self.program: Any = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.program)
        self.tmp_path = tmp_path
        self.jobs: set[str] = set()
        self.calls: list[list[str]] = []
        self.ready = "Ready for 4x image, 1x video"
        self.failing = ""
        self.logged_in = True
        brew = tmp_path / "homebrew"
        (brew / "bin").mkdir(parents=True)
        (brew / "bin/ffmpeg").write_text("")
        (brew / "bin/ffmpeg").chmod(0o755)
        (tmp_path / "LaunchDaemons").mkdir()
        self.log = tmp_path / "log" / "worker.log"
        program = self.program
        self.agent = f"gui/{ME.pw_uid}"
        name = "de.wersdoerfer.mediahelm-worker.plist"
        monkeypatch.setattr(program, "run", self.run)
        monkeypatch.setattr(
            program,
            "places",
            lambda c: {
                "daemon": ("system", tmp_path / "LaunchDaemons" / name),
                "agent": (self.agent, tmp_path / "LaunchAgents" / name),
            },
        )
        monkeypatch.setattr(program, "READY_SECONDS", 1)
        monkeypatch.setattr(program.time, "sleep", lambda seconds: None)
        # Root is this user here.
        monkeypatch.setattr(program, "pwd", SimpleNamespace(getpwnam=lambda user: ME))
        monkeypatch.setattr(program, "put", lambda *args: self.put(*args))
        self._put = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self._put)
        real_stat = Path.stat
        roots = {tmp_path / "opt", tmp_path / "log"}

        def stat(path: Path, **kwargs: Any) -> Any:
            info = real_stat(path, **kwargs)
            return SimpleNamespace(st_uid=0, st_mode=info.st_mode) if path in roots else info

        monkeypatch.setattr(Path, "stat", stat)
        self.configure(session)

    def put(self, path: Path, content: bytes, mode: int, _uid: int, _gid: int) -> None:
        self._put.put(path, content, mode, os.getuid(), os.getgid())

    def configure(self, session: str = "daemon", **overrides: Any) -> None:
        cfg = make_cfg(
            self.tmp_path,
            session=session,
            user=ME.pw_name,
            home=str(self.tmp_path / "home"),
            site_path=str(self.tmp_path / "opt"),
            log_path=str(self.log),
            homebrew=str(self.tmp_path / "homebrew"),
            **overrides,
        )
        public, private = payload(cfg, SECRETS)
        self.public, self.private = json.loads(json.dumps(public)), json.loads(private.reveal())

    def run(self, argv: list[str], c: Any, user: bool = False, check: bool = True, **_: Any) -> Any:
        self.calls.append(argv)
        code, out = 0, ""
        name, verb = Path(argv[0]).name, argv[1]
        if self.failing and self.failing in argv:
            raise self.program.Problem("failed")
        if name == "launchctl":
            if verb == "print" and "/de." in argv[2]:
                code, out = (0, "\tstate = running\n") if argv[2].split("/de.")[0] in self.jobs else (113, "")
            elif verb == "print":
                code = 0 if self.logged_in else 113
            elif verb == "bootout":
                self.jobs.discard(argv[2].split("/de.")[0])
            elif verb == "bootstrap":
                self.jobs.add(argv[2])
                with self.log.open("a") as stream:
                    stream.write(f"2026-01-01 INFO {self.ready}\n")
        elif name == "uv" and verb == "sync":
            binary = Path(c["root"]) / "local/venv/bin/mediahelm"
            binary.parent.mkdir(parents=True, exist_ok=True)
            binary.write_text("")
            binary.chmod(0o755)
        elif name in ("mkdir", "install", "rm"):
            subprocess.run(argv, check=True)
        return SimpleNamespace(returncode=code, stdout=out, stderr="")

    def apply(self) -> None:
        self.program.apply(self.public, self.private)

    def differences(self) -> list[str]:
        found: list[str] = self.program.differences(self.public)
        return found


@pytest.mark.parametrize("session", ["daemon", "agent"])
def test_host_installs_and_then_finds_nothing_to_do(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session: str
) -> None:
    mac = Mac(tmp_path, monkeypatch, session)
    assert mac.differences()

    mac.apply()

    assert mac.differences() == []
    assert mac.jobs == {"system" if session == "daemon" else mac.agent}
    assert (tmp_path / "opt/source/src/mediahelm/cli.py").read_text() == "# cli\n"
    assert (tmp_path / "opt/worker.env").stat().st_mode & 0o777 == 0o400


def test_host_moves_the_job_to_the_other_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mac = Mac(tmp_path, monkeypatch)
    mac.apply()
    mac.configure("agent")
    assert "a second job as daemon" in mac.differences()

    mac.apply()

    assert mac.differences() == []
    assert mac.jobs == {mac.agent}
    assert list((tmp_path / "LaunchDaemons").iterdir()) == []


def test_host_refuses_a_worker_whose_encoder_does_not_work_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mac = Mac(tmp_path, monkeypatch)
    mac.ready = "Ready for 4x image"

    with pytest.raises(mac.program.Problem, match=r"offers no video in this session \(daemon\)"):
        mac.apply()

    assert "another version or an unfinished run" in mac.differences()


def test_host_notices_that_the_encoder_is_gone_since_the_last_deploy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mac = Mac(tmp_path, monkeypatch)
    mac.apply()
    with mac.log.open("a") as stream:
        stream.write("2026-01-02 INFO Ready for 4x image\n")
    assert mac.differences() == ["the worker did not offer image and video"]

    # A trimmed log says nothing, so the next deploy starts the worker again.
    mac.log.write_text("")
    assert mac.differences()
    mac.apply()
    assert mac.differences() == []


def test_host_leaves_the_worker_alone_if_nobody_is_logged_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mac = Mac(tmp_path, monkeypatch)
    mac.apply()
    installed = mac.public
    mac.configure("agent")
    mac.logged_in = False

    with pytest.raises(mac.program.Problem, match="nobody is logged in"):
        mac.apply()

    assert mac.jobs == {"system"}
    assert mac.program.differences(installed) == []


def test_host_repeats_a_run_that_broke_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mac = Mac(tmp_path, monkeypatch)
    mac.apply()
    mac.failing = "sync"
    with pytest.raises(mac.program.Problem):
        mac.apply()
    assert "another version or an unfinished run" in mac.differences()

    mac.failing = ""
    mac.apply()

    assert mac.differences() == []


def test_host_only_believes_what_the_new_worker_says(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mac = Mac(tmp_path, monkeypatch)
    mac.apply()
    mac.ready = "Traceback"
    ticks = iter(range(1000))
    monkeypatch.setattr(mac.program.time, "monotonic", lambda: next(ticks) / 10)
    with pytest.raises(mac.program.Problem, match="did not become ready"):
        mac.apply()


def test_host_refuses_paths_that_leave_the_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mac = Mac(tmp_path, monkeypatch)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        tar.addfile(tarfile.TarInfo("../escape"))
    (tmp_path / "opt").mkdir()
    with pytest.raises(mac.program.Problem, match="unexpected entry"):
        mac.program.unpack(mac.public, buffer.getvalue())
    assert not (tmp_path / "escape").exists()


def test_host_program_runs_on_the_python_of_macos() -> None:
    """macOS ships Python 3.9: no newer syntax."""

    ast.parse(HOST.read_text(), feature_version=(3, 9))
