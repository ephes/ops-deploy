"""The root-owned starter that runs agent-run workers as the agent account."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator

from ops_deploy.base import RoleConfig
from ops_deploy.core.config import UnixUser

Line = Annotated[str, Field(min_length=1, pattern=r"^[^\r\n\x00]*$")]
Model = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9.-]{0,63}$")]
Effort = Annotated[str, Field(pattern=r"^[a-z]{1,16}$")]
# One token of a run name (agent-run splits names at ".", "_" and "-").
GroupName = Annotated[str, Field(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$")]
NameToken = Annotated[str, Field(pattern=r"^[a-z0-9]{1,64}$")]
GitHubOwner = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}$")]
GitHubRepo = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_][A-Za-z0-9._-]{0,99}$")]
Domain = Annotated[str, Field(pattern=r"^(\*\.)?[a-z0-9-]+(\.[a-z0-9-]+)+$")]
# The Claude profiles also need a token per account (`token-store`, handed over by agent-auth).
Profile = Literal["codex-scout", "claude-scout", "claude-code"]
ClaudeAccount = Literal["claude-main", "claude-katharina"]


class AgentRunVibeConfig(RoleConfig):
    """See ``docs/services/agent_run_vibe.md``."""

    enabled: bool = True
    user: UnixUser = "vibe"
    home: PurePosixPath | None = None
    # The one account whose processes may call the program through sudo (the
    # owner's agent-run runner).
    caller: UnixUser
    # The caller's home: the verify step proves the worker cannot list it.
    caller_home: PurePosixPath
    install_dir: PurePosixPath = PurePosixPath("/usr/local/libexec/agent-run-vibe")
    state_dir: PurePosixPath = PurePosixPath("/var/db/agent-run-vibe")
    audit_log: PurePosixPath = PurePosixPath("/var/log/agent-run-vibe.log")
    # PATH of the worker; default: the account's ~/.local/bin, Homebrew, the system.
    path: Line | None = None
    codex: PurePosixPath = PurePosixPath("/opt/homebrew/bin/codex")
    profiles: tuple[Profile, ...] = ("codex-scout",)
    codex_models: tuple[Model, ...] = ("gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.3-astra")
    codex_efforts: tuple[Effort, ...] = ("medium", "high", "xhigh")
    claude: PurePosixPath = PurePosixPath("/opt/homebrew/bin/claude")
    claude_models: tuple[Model, ...] = ("claude-opus-5-6", "claude-opus-5-5", "claude-sonnet-5-6")
    claude_efforts: tuple[Effort, ...] = ("low", "medium", "high", "xhigh")
    # agent-auth's account names; each needs its token in the starter's store.
    claude_accounts: tuple[ClaudeAccount, ...] = ("claude-main", "claude-katharina")
    # claude-code: whose public repositories it may clone (without a login), with which git, and the
    # hosts its commands may reach (package registries and GitHub's public files).
    repo_owners: tuple[GitHubOwner, ...] = ()
    # Private repositories whose code the caller may send along; the account gets no login for them.
    private_repos: tuple[GitHubRepo, ...] = ()
    max_source_bytes: int = Field(default=256 << 20, ge=4096, le=2 << 30)
    git: PurePosixPath = PurePosixPath("/opt/homebrew/bin/git")
    code_domains: tuple[Domain, ...] = (
        "pypi.org",
        "files.pythonhosted.org",
        "registry.npmjs.org",
        "index.crates.io",
        "static.crates.io",
        "github.com",
        "raw.githubusercontent.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    )
    max_bundle_bytes: int = Field(default=20 << 20, ge=4096, le=50 << 20)
    # Run names with one of these tokens are refused: lane work needs the
    # owner's own access and never runs as the agent account.
    blocked_name_tokens: tuple[NameToken, ...] = ("bookkeeping", "mail", "paperless", "remarkable")
    # Groups the account must not be in (agent_user's forbidden_groups): start
    # refuses while sudo would give the worker one of them.
    forbidden_groups: tuple[GroupName, ...] = Field(default=("staff", "admin", "com.apple.access_ssh"), min_length=1)
    max_input_bytes: int = Field(default=1 << 20, ge=4096, le=64 << 20)
    max_report_bytes: int = Field(default=256 << 10, ge=4096, le=16 << 20)
    max_runtime_s: int = Field(default=12 * 3600, ge=300, le=48 * 3600)
    stop_grace_s: int = Field(default=30, ge=1, le=600)
    leftover_grace_s: int = Field(default=300, ge=1, le=3600)

    @field_validator("install_dir")
    @classmethod
    def _sudoers_literal(cls, value: PurePosixPath) -> PurePosixPath:
        # The program path goes into a sudoers command: no wildcard, escape or separator.
        if not re.fullmatch(r"/[A-Za-z0-9._/-]+", str(value)):
            raise ValueError("install_dir may only contain letters, digits, '.', '_', '-' and '/'")
        return value

    @field_validator("blocked_name_tokens")
    @classmethod
    def _verify_names(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        # The deploy's self-check runs as `agent-run-vibe-verify`.
        if set(value) & {"agent", "run", "vibe", "verify"}:
            raise ValueError("blocked_name_tokens must not block the verify run name agent-run-vibe-verify")
        return value

    @field_validator("home", "caller_home", "install_dir", "state_dir", "audit_log", "codex", "claude", "git")
    @classmethod
    def _absolute(cls, value: PurePosixPath | None) -> PurePosixPath | None:
        if value is None:
            return value
        if not value.is_absolute() or str(value).startswith("//") or value == PurePosixPath("/") or ".." in value.parts:
            raise ValueError("paths must be absolute non-root paths without traversal")
        if any(c in str(value) for c in "\r\n\x00 "):
            raise ValueError("paths must not contain spaces or control characters")
        return value

    @model_validator(mode="after")
    def _consistent(self) -> AgentRunVibeConfig:
        if self.home is None:
            object.__setattr__(self, "home", PurePosixPath("/Users") / self.user)
        assert self.home is not None
        if self.path is None:
            object.__setattr__(self, "path", f"{self.home}/.local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin")
        if self.user in ("root", self.caller):
            raise ValueError("the agent account must be neither root nor the caller")
        if self.caller == "root":
            raise ValueError("the caller must not be root")
        for path in (self.install_dir, self.state_dir, self.audit_log):
            if any(path == home or home in path.parents for home in (self.home, self.caller_home)):
                raise ValueError("install_dir, state_dir and audit_log must lie outside both homes (root-owned)")
        if self.audit_log.parent not in (PurePosixPath("/var/log"), PurePosixPath("/private/var/log")):
            raise ValueError("audit_log must be a file directly in /var/log")
        if len(set(self.profiles)) != len(self.profiles):
            raise ValueError("profiles must not repeat")
        if "claude-code" in self.profiles and not self.repo_owners:
            raise ValueError("claude-code needs repo_owners")
        if {repo.partition("/")[0] for repo in self.private_repos} - set(self.repo_owners):
            raise ValueError("private_repos must belong to repo_owners")
        return self

    @property
    def program(self) -> PurePosixPath:
        return self.install_dir / "agent-run-vibe"

    @property
    def config_path(self) -> PurePosixPath:
        return self.install_dir / "config.json"

    @property
    def workspaces(self) -> PurePosixPath:
        assert self.home is not None
        return self.home / "workspaces"

    @property
    def max_collect_bytes(self) -> int:
        # JSON escapes can grow text sixfold (\\u0001); plus room for the keys.
        # A bundle travels as base64.
        bundle = 4 * self.max_bundle_bytes // 3 + 4 if "claude-code" in self.profiles else 0
        return 6 * self.max_report_bytes + 65536 + bundle
