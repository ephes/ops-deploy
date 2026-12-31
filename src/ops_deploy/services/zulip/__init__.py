"""Zulip, a team chat with topics, run natively under a user of its own (no Docker, no Puppet)."""

from ops_deploy.services.zulip.deploy import ZulipConfig, deploy_zulip

__all__ = ["ZulipConfig", "deploy_zulip"]
