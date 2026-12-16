"""A separate, unprivileged macOS account that coding agents run as."""

from __future__ import annotations

import unicodedata
from pathlib import PurePosixPath
from typing import Annotated

from pydantic import Field, field_validator, model_validator

from ops_deploy.base import RoleConfig
from ops_deploy.core.config import UnixUser

Line = Annotated[str, Field(pattern=r"^[^\r\n\x00]*$")]
GroupName = Annotated[str, Field(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$")]
RelativePath = Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$")]


def _folded(path: PurePosixPath) -> PurePosixPath:
    """The spelling macOS volumes usually treat as the same name (case- and
    normalization-insensitive)."""
    return PurePosixPath(unicodedata.normalize("NFD", str(path)).casefold())


class AgentUserConfig(RoleConfig):
    """See ``docs/services/agent_user.md``."""

    enabled: bool = True
    user: UnixUser = "vibe"
    group: UnixUser = "vibe"
    # A regular account (UID >= 501): tools such as Little Snitch treat lower
    # UIDs as system accounts.
    uid: int = Field(ge=501)
    gid: int = Field(ge=501)
    real_name: Line = "Coding agents"
    home: PurePosixPath | None = None
    shell: PurePosixPath = PurePosixPath("/bin/zsh")
    # The UID of an older record with the same name that may be renumbered
    # (only while no process runs under it).
    replace_uid: int | None = Field(default=None, ge=1)
    # Where a home directory owned by another UID is moved (root-only).
    legacy_home_archive: PurePosixPath | None = None
    # Groups the account must not be an explicit member of.
    forbidden_groups: tuple[GroupName, ...] = ("staff", "admin", "com.apple.access_ssh")
    # The owner's account whose files the agents must not read.
    owner: UnixUser
    owner_home: PurePosixPath
    # Paths of the owner whose group and other permission bits are removed
    # (never added); missing paths and symlinks are skipped.
    owner_private_paths: tuple[PurePosixPath, ...] = ()
    home_dirs: tuple[RelativePath, ...] = ("projects", "workspaces", ".config", ".local/bin")
    git_name: Line | None = None
    git_email: Line | None = None
    # PATH for the agent's shells; default: ~/.local/bin, Homebrew, the system.
    path: Line | None = None
    check_dir: PurePosixPath = PurePosixPath("/usr/local/libexec/agent-user")
    # Files the isolation check must fail to open (all below owner_home).
    probe_paths: tuple[PurePosixPath, ...] = ()
    keychain_services: tuple[Line, ...] = ("Claude Code-credentials",)
    # Directory the agent user must not be able to write to.
    write_probe_dir: PurePosixPath = PurePosixPath("/opt/homebrew/bin")
    # Directories a deleted account left behind (e.g. a removed service
    # account's home): deleted when everything in them belongs to UIDs without
    # an account; anything else stops the deploy. Missing paths are skipped.
    orphaned_paths: tuple[PurePosixPath, ...] = ()

    @field_validator(
        "home",
        "shell",
        "legacy_home_archive",
        "owner_home",
        "check_dir",
        "write_probe_dir",
        "owner_private_paths",
        "probe_paths",
        "orphaned_paths",
    )
    @classmethod
    def _absolute(cls, value: object) -> object:
        values = value if isinstance(value, tuple) else (value,)
        for item in values:
            if item is None:
                continue
            assert isinstance(item, PurePosixPath)
            if not item.is_absolute() or str(item).startswith("//") or item == PurePosixPath("/") or ".." in item.parts:
                raise ValueError("paths must be absolute non-root paths without traversal")
            if any(c in str(item) for c in "\r\n\x00"):
                raise ValueError("paths must not contain control characters")
        return value

    @field_validator("home_dirs")
    @classmethod
    def _relative(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(part in (".", "..") for item in value for part in item.split("/")):
            raise ValueError("home_dirs must not contain . or .. components")
        return value

    @model_validator(mode="after")
    def _consistent(self) -> AgentUserConfig:
        if self.home is None:
            object.__setattr__(self, "home", PurePosixPath("/Users") / self.user)
        assert self.home is not None
        if self.path is None:
            object.__setattr__(
                self, "path", f"{self.home}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
            )
        if self.user == self.owner:
            raise ValueError("the agent user must differ from the owner")
        if self.home == self.owner_home or self.owner_home in self.home.parents or self.home in self.owner_home.parents:
            raise ValueError("agent and owner homes must not contain each other")
        if self.legacy_home_archive is not None and (
            self.legacy_home_archive == self.home or self.home in self.legacy_home_archive.parents
        ):
            raise ValueError("legacy_home_archive must lie outside the new home")
        if self.replace_uid == self.uid:
            raise ValueError("replace_uid must differ from uid")
        for probe in self.probe_paths:
            if self.owner_home not in probe.parents:
                raise ValueError("probe_paths must lie below owner_home")
        kept = [
            _folded(p) for p in (self.home, self.owner_home, self.legacy_home_archive, self.check_dir) if p is not None
        ]
        orphans = [_folded(p) for p in self.orphaned_paths]
        for index, orphan in enumerate(self.orphaned_paths):
            if len(orphan.parts) < 3:
                raise ValueError("orphaned_paths must lie at least two levels below /")
            folded = orphans[index]
            others = orphans[:index] + orphans[index + 1 :]
            if any(folded == p or folded in p.parents or p in folded.parents for p in others):
                raise ValueError("orphaned_paths must not repeat or contain each other")
            if any(folded == p or folded in p.parents or p in folded.parents for p in kept):
                raise ValueError("orphaned_paths must not overlap the homes, the archive or check_dir")
        if self.group in self.forbidden_groups:
            raise ValueError("group must not be one of forbidden_groups")
        if self.owner_home not in self.owner_private_paths:
            raise ValueError("owner_private_paths must include owner_home")
        for private in self.owner_private_paths:
            if private != self.owner_home and self.owner_home not in private.parents:
                raise ValueError("owner_private_paths must lie below owner_home")
        return self
