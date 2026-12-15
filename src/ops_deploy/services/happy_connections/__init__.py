"""Remote Happy Agent connections in the owner's own Happy Agent configuration."""

from .config import HappyConnection, HappyConnectionsConfig
from .deploy import deploy_happy_connections

__all__ = ["HappyConnection", "HappyConnectionsConfig", "deploy_happy_connections"]
