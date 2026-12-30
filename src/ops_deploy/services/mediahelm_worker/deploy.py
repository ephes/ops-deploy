"""mediahelm_worker: a Mac that converts images and videos for the intake (:mod:`ops_deploy.services.mediahelm`).

One launchd job runs ``mediahelm work`` as an existing user, with low priority. It asks the intake for work, so
nothing on the Mac listens, and a Mac that is switched off is no fault: others take over, or the jobs wait.

Below ``site_path``: ``source/`` (as sent by the controller), ``worker.sh`` and ``worker.env`` (the key, only for
the user) belong to root; ``local/`` (the venv and the files of the present jobs) belongs to the user.

``session`` says where the job runs: ``daemon`` starts it with the machine, ``agent`` with the login of the user.
Changing it moves the job. The host program (``files/mediahelm_worker_host.py``) does everything in one go,
because a Mac without a root login only offers sudo, which rsync and pyinfra's uploads cannot use.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import shlex
import tarfile
from importlib.resources import files
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, ClassVar, Literal, Self

import jinja2
from pydantic import Field, field_validator, model_validator
from pyinfra import host
from pyinfra.api import deploy
from pyinfra.facts.server import Command
from pyinfra.operations import server

from ops_deploy.core.config import BaseServiceConfig, ServiceName, UnixUser
from ops_deploy.core.secrets import SecretContent, SecretValues
from ops_deploy.helpers import mark_read_only
from ops_deploy.helpers.python import PYTHON_CATALOG_URL
from ops_deploy.ops import secret_stdin

PACKAGE = "ops_deploy.services.mediahelm_worker"
KEY = re.compile(r"^[A-Za-z0-9_-]{40,}$")
PLAIN_PATH = re.compile(r"^/[A-Za-z0-9._/-]+$")
SOURCE_FILES = ("pyproject.toml", "uv.lock", ".python-version", "README.md", "LICENSE")
SOURCE_PACKAGE = "src/mediahelm"


class MediahelmWorkerConfig(BaseServiceConfig):
    required_secret_keys: ClassVar[tuple[str, ...]] = ("worker_key",)

    service_name: ServiceName = "mediahelm_worker"
    # An existing account. The worker does nothing with root's rights.
    user: UnixUser
    home: PurePosixPath
    site_path: PurePosixPath = PurePosixPath("/opt/apps/mediahelm-worker")
    source_path: Path
    python_version: Annotated[str, Field(pattern=r"^3\.[0-9]{1,2}\.[0-9]{1,2}$")]
    url: Annotated[str, Field(pattern=r"^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?$")]
    session: Literal["daemon", "agent"] = "daemon"
    # Never "auto": a Mac whose encoder does not work would quietly compute videos with its processor.
    video_encoder: Literal["h264_videotoolbox", "libx264"] = "h264_videotoolbox"
    video_jobs: int = Field(default=1, ge=0, le=8)
    # None: a quarter of the cores.
    image_jobs: int | None = Field(default=None, ge=0, le=64)
    nice: int = Field(default=10, ge=0, le=19)
    label: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9.-]+$")] = "de.wersdoerfer.mediahelm-worker"
    log_path: PurePosixPath = PurePosixPath("/private/var/log/mediahelm-worker/worker.log")
    homebrew: PurePosixPath = PurePosixPath("/opt/homebrew")
    uv: PurePosixPath = PurePosixPath("/usr/local/bin/uv")

    @field_validator("source_path")
    @classmethod
    def _source_is_mediahelm(cls, value: Path) -> Path:
        needed = (*SOURCE_FILES, f"{SOURCE_PACKAGE}/cli.py")
        missing = [name for name in needed if not (value / name).is_file()]
        if missing:
            raise ValueError(f"source_path is not a Mediahelm checkout (missing {', '.join(missing)})")
        return value

    @field_validator("home", "site_path", "log_path", "homebrew", "uv")
    @classmethod
    def _plain(cls, value: PurePosixPath) -> PurePosixPath:
        if not PLAIN_PATH.match(str(value)) or ".." in value.parts or len(value.parts) < 3:
            raise ValueError("paths must be absolute, plain and not at the top of the disk")
        return value

    @model_validator(mode="after")
    def _does_something(self) -> Self:
        if not self.expected_kinds:
            raise ValueError("a worker without images and videos does nothing")
        return self

    @property
    def expected_kinds(self) -> tuple[str, ...]:
        """What the worker has to offer after its start, or the deploy fails."""

        return (*(["image"] if self.image_jobs != 0 else []), *(["video"] if self.video_jobs else []))

    @property
    def env_path(self) -> PurePosixPath:
        return self.site_path / "worker.env"

    @property
    def launcher_path(self) -> PurePosixPath:
        return self.site_path / "worker.sh"

    @property
    def venv_path(self) -> PurePosixPath:
        return self.site_path / "local" / "venv"

    @property
    def work_dir(self) -> PurePosixPath:
        return self.site_path / "local" / "work"

    @property
    def path(self) -> str:
        return f"{self.homebrew}/bin:/usr/bin:/bin:/usr/sbin:/sbin"


def source_archive(source: Path) -> bytes:
    """The program and its lock as a tar file that is the same for the same content."""

    package = [path for path in (source / SOURCE_PACKAGE).rglob("*") if path.is_file() and path.suffix != ".pyc"]
    names = sorted([*SOURCE_FILES, *(path.relative_to(source).as_posix() for path in package)])
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for name in names:
            content = (source / name).read_bytes()
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            archive.addfile(entry, io.BytesIO(content))
    return buffer.getvalue()


def render_files(cfg: MediahelmWorkerConfig, secrets: SecretValues) -> dict[str, dict[str, Any]]:
    """The files root writes below ``site_path``: name -> content and mode; ``worker.env`` is the user's."""

    environment = jinja2.Environment(
        loader=jinja2.PackageLoader(PACKAGE, "templates"),
        undefined=jinja2.StrictUndefined,
        trim_blocks=True,
        keep_trailing_newline=True,
    )
    environment.filters["quote"] = shlex.quote

    def render(name: str) -> str:
        return environment.get_template(f"{name}.j2").render(cfg=cfg, worker_key=secrets["worker_key"])

    return {
        "worker.env": {"content": render("worker.env"), "mode": 0o400, "owner": cfg.user},
        "worker.sh": {"content": render("worker.sh"), "mode": 0o755, "owner": "root"},
        "worker.plist": {"content": render("worker.plist"), "mode": 0o644, "owner": "root"},
    }


def check_secrets(secrets: SecretValues) -> None:
    secrets.require(MediahelmWorkerConfig.required_secret_keys)
    if not KEY.match(secrets["worker_key"]):
        raise ValueError("make worker_key with `mediahelm new-key`")


def payload(cfg: MediahelmWorkerConfig, secrets: SecretValues) -> tuple[dict[str, Any], SecretContent]:
    """What the host may see on a command line, and the content that travels on stdin."""

    contents = render_files(cfg, secrets)
    archive = source_archive(cfg.source_path)
    public = {
        "user": cfg.user,
        "home": str(cfg.home),
        "root": str(cfg.site_path),
        "session": cfg.session,
        "label": cfg.label,
        "log": str(cfg.log_path),
        "path": cfg.path,
        "homebrew": str(cfg.homebrew),
        "uv": str(cfg.uv),
        "python": cfg.python_version,
        "python_catalog": PYTHON_CATALOG_URL,
        "kinds": list(cfg.expected_kinds),
        "source_sha256": hashlib.sha256(archive).hexdigest(),
        "files": {
            name: {
                "sha256": hashlib.sha256(item["content"].encode()).hexdigest(),
                "mode": item["mode"],
                "owner": item["owner"],
            }
            for name, item in contents.items()
        },
    }
    private = {
        "source": base64.b64encode(archive).decode(),
        "files": {name: item["content"] for name, item in contents.items()},
    }
    return public, SecretContent(json.dumps(private) + "\n")


def host_command(public: dict[str, Any], action: str) -> str:
    script = files(PACKAGE).joinpath("files/mediahelm_worker_host.py").read_bytes()
    encoded = base64.b64encode(script).decode()
    launcher = f"import base64;exec(compile(base64.b64decode('{encoded}'),'<mediahelm-worker>','exec'))"
    config = base64.b64encode(json.dumps(public).encode()).decode()
    return shlex.join(["/usr/bin/python3", "-I", "-B", "-c", launcher, action, config])


@deploy("Deploy mediahelm worker")
def deploy_mediahelm_worker(cfg: MediahelmWorkerConfig, secrets: SecretValues) -> None:
    check_secrets(secrets)
    public, private = payload(cfg, secrets)
    if host.get_fact(Command, command=host_command(public, "status")) != "current":
        secret_stdin(
            name="Install the worker and start it",
            command=host_command(public, "apply"),
            content=private,
        )
    mark_read_only(server.shell(name="Check the worker", commands=[host_command(public, "verify")]))
