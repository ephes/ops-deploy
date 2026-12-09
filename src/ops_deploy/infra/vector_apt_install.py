"""Install Vector from its suite-independent, signed apt repository."""

from __future__ import annotations

import shlex
from io import StringIO
from pathlib import Path, PurePosixPath

from pyinfra import host
from pyinfra.api import deploy
from pyinfra.facts.files import File
from pyinfra.operations import apt, files, server

from ops_deploy.base._common import AbsolutePath, RoleConfig, require_linux
from ops_deploy.infra.postgres_install import PackageName, RepoWord, Url

VECTOR_KEY = Path(__file__).with_name("files") / "vector-packages.asc"
VECTOR_KEYRING = "/usr/share/keyrings/vector-packages.asc"
PREREQUISITES = ["apt-transport-https", "ca-certificates", "curl", "gnupg"]


class VectorAptInstallConfig(RoleConfig):
    """The role's variables without the ``vector_apt_install_`` prefix (its defaults)."""

    package_name: PackageName = "vector"
    repo_url: Url = "https://apt.vector.dev/"
    repo_channel: RepoWord = "stable"
    repo_version: RepoWord = "vector-0"
    repo_key_url: Url = "https://keys.datadoghq.com/DATADOG_APT_KEY_CURRENT.public"
    repo_key_tmp: AbsolutePath = "/tmp/vector-datadog-archive-keyring.public"
    repo_keyring_path: AbsolutePath = "/usr/share/keyrings/datadog-archive-keyring.gpg"
    repo_list_file: AbsolutePath = "/etc/apt/sources.list.d/vector.list"


def repository_line(cfg: VectorAptInstallConfig) -> str:
    """Scope both archive keys to the configured Vector source."""

    keys = f"{cfg.repo_keyring_path},{VECTOR_KEYRING}"
    return f"deb [signed-by={keys}] {cfg.repo_url} {cfg.repo_channel} {cfg.repo_version}\n"


def vector_apt_steps(cfg: VectorAptInstallConfig) -> None:
    """The role's operations, for deploys that run the Vector install as a step of their own."""

    require_linux("vector_apt_install")
    keyring_exists = bool(host.get_fact(File, path=cfg.repo_keyring_path))
    source_exists = bool(host.get_fact(File, path=cfg.repo_list_file))
    bootstrap = not source_exists or not keyring_exists
    if bootstrap:
        # A fresh host can refresh distribution indexes to bootstrap curl and GnuPG.
        # An existing Vector source must first acquire its new signing key.
        apt.packages(
            name="Install apt prerequisites for Vector",
            packages=PREREQUISITES,
            update=not source_exists,
            cache_time=3600,
        )

    if not keyring_exists:
        keyring_dir = str(PurePosixPath(cfg.repo_keyring_path).parent)
        files.directory(name=f"Ensure {keyring_dir}", path=keyring_dir, user="root", group="root", mode="0755")
        files.download(
            name="Download Datadog repository key",
            src=cfg.repo_key_url,
            dest=cfg.repo_key_tmp,
            user="root",
            group="root",
            mode="0644",
        )
        staged = shlex.quote(cfg.repo_keyring_path + ".tmp")
        server.shell(
            name="Convert Datadog repository key to an apt keyring",
            commands=[
                f"gpg --dearmor --yes --output {staged} {shlex.quote(cfg.repo_key_tmp)}"
                f" && mv -f {staged} {shlex.quote(cfg.repo_keyring_path)}"
            ],
        )
    legacy = files.file(
        name="Ensure apt can read the Datadog keyring",
        path=cfg.repo_keyring_path,
        user="root",
        group="root",
        mode="0644",
    )
    key = files.put(
        name="Install Vector package signing key",
        src=str(VECTOR_KEY),
        dest=VECTOR_KEYRING,
        user="root",
        group="root",
        mode="0644",
    )
    repo = files.put(
        name="Add Vector apt repository",
        src=StringIO(repository_line(cfg)),
        dest=cfg.repo_list_file,
        user="root",
        group="root",
        mode="0644",
    )
    trust_changed = not keyring_exists or legacy.will_change or key.will_change or repo.will_change
    apt.update(name="Update apt cache for the Vector repository", cache_time=None if trust_changed else 3600)
    packages = [cfg.package_name] if bootstrap else [*PREREQUISITES, cfg.package_name]
    apt.packages(name=f"Install {cfg.package_name}", packages=packages)


@deploy("Install Vector from apt")
def deploy_vector_apt_install(cfg: VectorAptInstallConfig) -> None:
    vector_apt_steps(cfg)
