"""A standalone Happy Agent daemon for one unprivileged macOS account."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator

from ops_deploy.base import RoleConfig
from ops_deploy.base._common import Sha256
from ops_deploy.core.config import UnixUser

Line = Annotated[str, Field(min_length=1, pattern=r"^[^\r\n\x00]*$")]
ProviderId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
# Happy's node name: 1-128 printable characters (`PATCH /v0/config`).
NodeName = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[^\x00-\x1f\x7f]+$")]
# Accounts every Happy Agent has; a claude_accounts entry must not redefine one.
BUILT_IN_ACCOUNTS = frozenset({"antigravity", "bedrock", "claude", "codex", "grok"})


class HappyAgentConfig(RoleConfig):
    """See ``docs/services/happy_agent.md``."""

    enabled: bool = True
    user: UnixUser = "vibe"
    group: UnixUser = "vibe"
    home: PurePosixPath | None = None
    version: Annotated[str, Field(pattern=r"^[0-9]{4}\.[0-9]{1,2}\.[0-9]{1,3}$")]
    archive_sha256: Sha256
    target: Literal["darwin-arm64", "darwin-x64"] = "darwin-arm64"
    release_base_url: Annotated[str, Field(pattern=r"^https://[^\s]+[^/]$")] = (
        "https://github.com/slopus/happy-agent/releases/download"
    )
    install_dir: PurePosixPath = PurePosixPath("/usr/local/libexec/happy-agent")
    launchd_label: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]+$")] | None = None
    log_dir: PurePosixPath | None = None
    path: Line | None = None
    profile_name: Line
    profile_email: Annotated[str, Field(pattern=r"^[^\s@]+@[^\s@]+$")]
    permission_mode: Literal["auto", "ask"] = "auto"
    tailcat_enabled: bool = True
    tailcat_port: int = Field(default=24779, ge=1, le=65535)
    # Providers Happy's own agent loop may use. Claude subscriptions run only
    # through the unmodified Claude Code (the claude_code harness).
    happy_harness_providers: tuple[ProviderId, ...] = ("codex",)
    # Further Claude subscription accounts (IDs such as "claude_2"), declared in
    # happy.toml without a credential; `happy-agent-ctl claude-token --new` saves
    # a setup token for the first one still switched off.
    claude_accounts: tuple[ProviderId, ...] = ()
    # Paths of another account the selftest session must fail to read.
    selftest_probe_paths: tuple[PurePosixPath, ...] = ()
    connection_id: ProviderId | None = None
    connection_name: Line | None = None
    # The installation's own display name (`config.node.name`), set through the
    # daemon's API. Happy Desktop labels a remote machine with it and, without a
    # node avatar, shows its first letter in the connection rail. Default:
    # connection_name.
    node_name: NodeName | None = None
    # The login account of a host without root SSH (atlas: the owner, whose sudo
    # asks for a password) that may read the daemon's connection entry (id, name,
    # Tailcat address and port; never the token) without sudo. The deploy keeps
    # it current in ``connection_path``, owned by that account, mode 0400.
    connection_reader: UnixUser | None = None

    @field_validator("home", "install_dir", "log_dir", "selftest_probe_paths")
    @classmethod
    def _absolute(cls, value: object) -> object:
        for item in value if isinstance(value, tuple) else (value,):
            if item is None:
                continue
            assert isinstance(item, PurePosixPath)
            if not item.is_absolute() or str(item).startswith("//") or item == PurePosixPath("/") or ".." in item.parts:
                raise ValueError("paths must be absolute non-root paths without traversal")
            if any(c in str(item) for c in "\r\n\x00"):
                raise ValueError("paths must not contain control characters")
        return value

    @model_validator(mode="after")
    def _defaults(self) -> HappyAgentConfig:
        defaults = {
            "home": PurePosixPath("/Users") / self.user,
            "launchd_label": f"de.wersdoerfer.happy-agent.{self.user}",
            "log_dir": PurePosixPath(f"/var/log/happy-agent-{self.user}"),
            "connection_id": f"{self.user}-agent",
            "connection_name": f"{self.user} (Happy Agent)",
        }
        for key, value in defaults.items():
            if getattr(self, key) is None:
                object.__setattr__(self, key, value)
        if self.node_name is None:
            object.__setattr__(self, "node_name", self.connection_name)
        assert self.node_name is not None
        if not 1 <= len(self.node_name) <= 128 or any(ord(c) < 32 or ord(c) == 127 for c in self.node_name):
            raise ValueError("node_name must be 1-128 printable characters")
        if self.path is None:
            object.__setattr__(
                self, "path", f"{self.home}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
            )
        assert self.home is not None
        if len(set(self.claude_accounts)) != len(self.claude_accounts):
            raise ValueError("claude_accounts must not repeat an ID")
        if set(self.claude_accounts) & BUILT_IN_ACCOUNTS:
            raise ValueError("claude_accounts must not name a built-in account")
        if self.connection_reader is not None:
            if self.connection_reader in ("root", self.user):
                raise ValueError("connection_reader must be another account than root or the agent account")
            if not self.tailcat_enabled:
                raise ValueError("connection_reader needs Tailcat: the entry carries its address")
        if self.user == "root" or self.group in ("wheel", "root"):
            raise ValueError("the Happy Agent account must not be root")
        if self.install_dir == self.home or self.home in self.install_dir.parents:
            raise ValueError("install_dir must be outside the account's home (root-owned)")
        assert self.log_dir is not None
        # The account owns log_dir: keep it a happy-agent-* entry directly in /var/log, so it
        # cannot overlap install_dir or /Library/LaunchDaemons under any alias.
        logs = (PurePosixPath("/var/log"), PurePosixPath("/private/var/log"))
        if self.log_dir.parent not in logs or not self.log_dir.name.startswith("happy-agent-"):
            raise ValueError("log_dir must be /var/log/happy-agent-<name>")
        if any(base == self.install_dir or base in self.install_dir.parents for base in logs):
            raise ValueError("install_dir must not be in /var/log")
        return self

    @property
    def binary(self) -> PurePosixPath:
        return self.install_dir / self.version / "happy-agent"

    @property
    def ctl(self) -> PurePosixPath:
        return self.install_dir / "happy-agent-ctl"

    @property
    def connection_path(self) -> PurePosixPath:
        # Not *.json: happy-agent-ctl finds an instance's config as <label>.json
        # (the only one without --instance), and no label's config can be named
        # like another label's entry.
        assert self.launchd_label is not None
        return self.install_dir / f"{self.launchd_label}.connection"

    @property
    def plist_path(self) -> PurePosixPath:
        return PurePosixPath("/Library/LaunchDaemons") / f"{self.launchd_label}.plist"
