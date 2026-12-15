"""Darwin workload user for coding agents (the ``vibe`` account on a Mac)."""

from .config import AgentUserConfig
from .deploy import deploy_agent_user

__all__ = ["AgentUserConfig", "deploy_agent_user"]
