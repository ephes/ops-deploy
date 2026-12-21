"""``VibeCodingConfig``: the ``vibe_coding_deploy`` role's variables without the prefix."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, ClassVar

from pydantic import Field, field_validator, model_validator

from ops_deploy.base._common import AbsolutePath, Sha256, Version
from ops_deploy.base.shell_basics import Package, ShellBasicsConfig
from ops_deploy.core.config import BaseServiceConfig, ServiceName, UnixUser
from ops_deploy.core.git_source import CommitSha, GitSource

# One authorized_keys line: no line break, no NUL.
AuthorizedKey = Annotated[str, Field(pattern=r"^[^\r\n\x00]+$", max_length=16384)]
# An npm package spec as the role passes it to ``npm install -g --``: a name,
# optionally scoped, without version or path syntax.
NpmPackage = Annotated[str, Field(pattern=r"^(@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*$", max_length=214)]
BranchName = Annotated[str, Field(pattern=r"^[A-Za-z0-9._/-]+$", max_length=255)]

# vibe_coding_deploy/defaults/main.yml (ops-library 8c5060e2, 2.75.x).
NPM_TOOLS = ("@anthropic-ai/claude-code", "@openai/codex", "opencode-ai", "@mariozechner/pi-coding-agent")
NEOVIM_CHECKSUMS = {
    "x86_64": "c5729f72f4e1928b5a986237f6b9e0751471724734389c3d6110dab857a805a0",
    "arm64": "2b7008f7f7dbf794b5d9e9a21422d629b4e46df98954b67eca1e0700c21f98b8",
}
LAZYGIT_CHECKSUMS = {
    "x86_64": "a6d8b2b1e193f5a51cd69d7f33009d38842e57740a38099deb0a2865cd7c58a4",
    "arm64": "13b33efd07da18bb72728c794aafbcd5a5f6dd21ad427a235e4edf161660ccce",
}
ZELLIJ_CHECKSUMS = {
    "x86_64": "1633211357c236053b51d1ae6415c23f7ff71aaae8e087315e499ceca1b17fa4",
    "aarch64": "5371af1eae34a22da0fdc0a2d4c4bff648e3e75345adb341f14d93d678487c5c",
}
ZELLIJ_BINARY_CHECKSUMS = {
    "x86_64": "9310e14d31621ff23fc14bed2244e348f72bafe6c75f2871825d0f4708fb6ce7",
    "aarch64": "4f22fb5f9afe44af77f512ef19b531359158136c82098419f6281d1e13692c36",
}
RUSTUP_CHECKSUMS = {
    "x86_64": "dd881cd289f588cae10e098b675fe77e2dc66cba7246a2ef2381f33a0f363c13",
    "aarch64": "62688ed6e38d7331725d3d7d6029811188350be85d74f07f6edf22929a8a9125",
}


class Dotfiles(GitSource):
    """The chezmoi source repository, fetched on the controller (:func:`prepare_dotfiles`).

    ``repo`` is the URL the host's checkout keeps as ``origin`` (the role's
    ``vibe_coding_dotfiles_repo``); ``bundle`` is a ``git bundle`` of every
    branch and tag on the controller, ``branch`` the remote's default branch
    and ``commit`` its tip, which the host's checkout ends up on.
    """

    bundle: Path
    branch: BranchName
    commit: CommitSha

    @field_validator("branch")
    @classmethod
    def _plain_branch(cls, value: str) -> str:
        if value.startswith(("-", "/", ".")) or value.endswith(("/", ".", ".lock")) or ".." in value:
            raise ValueError("branch must be a plain branch name")
        return value


class VibeCodingConfig(BaseServiceConfig):
    """The ``vibe_coding_*`` variables the deploy reads, without the prefix (the role's defaults).

    ``secrets`` (optional) names the file with ``github_username`` and
    ``github_token``; the GitHub CLI login is managed when the token is set
    (the playbook's ``vibe_coding_github_cli_auth_enabled``).
    """

    required_secret_keys: ClassVar[tuple[str, ...]] = ()

    service_name: ServiceName = "vibe_coding"
    user: UnixUser = "vibe"
    group: UnixUser = "vibe"
    # The user's home (``vibe_coding_user_home``).
    site_path: PurePosixPath = PurePosixPath("/mnt/cryptdata/vibe")
    shell: AbsolutePath = "/usr/bin/fish"
    # None: ``<home>/projects``.
    projects_dir: PurePosixPath | None = None
    ssh_authorized_keys: tuple[AuthorizedKey, ...] = ()
    # None: the role's chezmoi tasks are skipped (no ``vibe_coding_dotfiles_repo``).
    dotfiles: Dotfiles | None = None
    shell_basics_extra_packages: tuple[Package, ...] = ("gh", "zoxide")
    # shell_basics_deploy's own settings (host vars and role defaults); the
    # role's include always sets user, home, extra packages, no fish config
    # and the shell switch, so those five fields are replaced.
    shell_basics: ShellBasicsConfig = Field(default_factory=ShellBasicsConfig)
    install_node: bool = True
    node_major_version: Version = "22"
    neovim_version: Version = "0.13.0"
    lazygit_version: Version = "0.68.0"
    install_rust: bool = True
    rustup_version: Version = "1.29.4"
    # None: ``<home>/.npm-global``.
    npm_prefix: PurePosixPath | None = None
    npm_tools: tuple[NpmPackage, ...] = NPM_TOOLS
    zellij_install: bool = True
    zellij_version: Version = "0.46.1"
    sshd_hardening: bool = True
    # False: the sshd Match block says ``AllowAgentForwarding no`` and, with the
    # GitHub CLI login managed, git reaches github.com over HTTPS through
    # ``gh auth git-credential`` (``~/.config/git/config``) instead of the
    # operator's forwarded agent.
    agent_forwarding: bool = True
    neovim_checksums: dict[str, Sha256] = Field(default_factory=lambda: dict(NEOVIM_CHECKSUMS))
    lazygit_checksums: dict[str, Sha256] = Field(default_factory=lambda: dict(LAZYGIT_CHECKSUMS))
    zellij_checksums: dict[str, Sha256] = Field(default_factory=lambda: dict(ZELLIJ_CHECKSUMS))
    zellij_binary_checksums: dict[str, Sha256] = Field(default_factory=lambda: dict(ZELLIJ_BINARY_CHECKSUMS))
    rustup_checksums: dict[str, Sha256] = Field(default_factory=lambda: dict(RUSTUP_CHECKSUMS))

    @field_validator("projects_dir", "npm_prefix")
    @classmethod
    def _absolute(cls, value: PurePosixPath | None) -> PurePosixPath | None:
        if value is not None and (not value.is_absolute() or ".." in value.parts or value == PurePosixPath("/")):
            raise ValueError("must be an absolute path below /")
        return value

    @field_validator("site_path")
    @classmethod
    def _plain_home(cls, value: PurePosixPath) -> PurePosixPath:
        # Rendered into the sshd Match block's neighbours, ~/.ssh/rc and shell
        # scripts: no characters a shell or template would read specially.
        if not re.fullmatch(r"/[A-Za-z0-9._/+-]*", str(value)):
            raise ValueError("site_path may only use letters, digits and . _ / + -")
        return value

    @model_validator(mode="after")
    def _role_asserts(self) -> VibeCodingConfig:
        if not self.agent_forwarding and not self.sshd_hardening:
            # The forwarding switch lives in the sshd Match block: without it the
            # deploy would neither close nor verify agent forwarding.
            raise ValueError("agent_forwarding=False needs sshd_hardening=True")
        # tasks/main.yml "Validate required variables" (the GitHub part is
        # checked against the secrets when the deploy starts).
        if not self.ssh_authorized_keys:
            raise ValueError(
                "ssh_authorized_keys must not be empty: the user has a locked password "
                "and needs at least one SSH key to be reachable"
            )
        if self.group != self.user:
            # shell_basics gives the user's files to the group named like the
            # user (as its role does), which would not exist.
            raise ValueError("group must be named like user: shell_basics uses the user's own group")
        if self.npm_tools and not self.install_node:
            raise ValueError("npm_tools requires install_node: the tools are installed with npm")
        return self

    @property
    def home(self) -> PurePosixPath:
        return self.site_path

    @property
    def projects_path(self) -> PurePosixPath:
        return self.projects_dir or self.home / "projects"

    @property
    def npm_prefix_path(self) -> PurePosixPath:
        return self.npm_prefix or self.home / ".npm-global"

    @property
    def chezmoi_source(self) -> PurePosixPath:
        return self.home / ".local/share/chezmoi"

    def effective_shell_basics(self) -> ShellBasicsConfig:
        """tasks/shell.yml: the include's five variables over shell_basics' own settings."""

        data: dict[str, Any] = self.shell_basics.model_dump()
        data.update(
            user=self.user,
            user_home=str(self.home),
            extra_packages=self.shell_basics_extra_packages,
            manage_fish_config=False,
            switch_shell=True,
            # Not set by the role's include (shell_basics' default is fish):
            # one login shell for both steps, so they never undo each other.
            shell_path=self.shell,
        )
        return ShellBasicsConfig(**data)
