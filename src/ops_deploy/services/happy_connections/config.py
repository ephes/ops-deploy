"""Remote Happy Agents (Tailcat connections) for the owner's Happy Agent."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ops_deploy.base import RoleConfig
from ops_deploy.core.config import UnixUser

# Happy Agent's connection IDs and names (`[connections.<id>]`, API.md "Remote connections").
ConnectionId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
ConnectionName = Annotated[str, Field(min_length=1, max_length=256, pattern=r"^[^\x00-\x1f\x7f]+$")]


class HappyConnection(BaseModel):
    """One remote standalone Happy Agent, reached over Tailcat with its bearer token.

    The Tailcat address and the token are secrets: the deploy takes them from
    ``secrets`` (``<id>_address``, ``<id>_token``), never from this config."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: ConnectionId
    name: ConnectionName
    port: int = Field(default=24779, ge=1, le=65535)


class HappyConnectionsConfig(RoleConfig):
    """See ``docs/services/happy_connections.md``."""

    enabled: bool = True
    owner: UnixUser
    home: PurePosixPath | None = None
    # The owner's user-wide Happy Agent configuration (a symlink to it is
    # followed: the host program runs as the owner, never as root).
    config_path: PurePosixPath | None = None
    connections: tuple[HappyConnection, ...] = ()
    # How long the check waits for each remote to answer through the owner's daemon.
    health_timeout: int = Field(default=60, ge=5, le=600)
    # A Python with tomllib (3.11+) that the host program runs under as the owner
    # (the system Python of macOS is 3.9). Root never runs it.
    python: PurePosixPath = PurePosixPath("/opt/homebrew/bin/python3")

    @field_validator("home", "config_path", "python")
    @classmethod
    def _absolute(cls, value: PurePosixPath | None) -> PurePosixPath | None:
        if value is None:
            return value
        text = str(value)
        if not value.is_absolute() or text.startswith("//") or value == PurePosixPath("/") or ".." in value.parts:
            raise ValueError("paths must be absolute non-root paths without traversal")
        if any(c in text for c in "\r\n\x00"):
            raise ValueError("paths must not contain control characters")
        return value

    @model_validator(mode="after")
    def _defaults(self) -> HappyConnectionsConfig:
        if self.owner == "root":
            raise ValueError("the owner must not be root")
        if self.home is None:
            object.__setattr__(self, "home", PurePosixPath("/Users") / self.owner)
        assert self.home is not None
        if self.config_path is None:
            object.__setattr__(self, "config_path", self.home / "Happy" / "Config" / "happy.toml")
        assert self.config_path is not None
        if self.home not in self.config_path.parents:
            raise ValueError("config_path must lie in the owner's home")
        ids = [connection.id for connection in self.connections]
        if len(set(ids)) != len(ids):
            raise ValueError("connections must not repeat an ID")
        if len(ids) > 100:
            raise ValueError("Happy Agent takes at most 100 connections")
        return self
