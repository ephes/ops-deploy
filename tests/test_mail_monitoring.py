"""Monitor provisioning renders and invalid-input protection."""

from pathlib import Path

import pytest

from ops_deploy.core.secrets import SecretRef, SecretValues
from ops_deploy.services.mail_monitoring import MailMonitoringConfig
from ops_deploy.services.mail_monitoring.deploy import render_role, validate_secrets


def test_all_six_templates_are_packaged() -> None:
    cfg = MailMonitoringConfig(
        address="monitor@example.test",
        relay_probe_enabled=True,
        relay_probe_url="https://relay.example.test",
        relay_probe_domain="mg.example.test",
        relay_probe_from="probe@example.test",
    )
    directory = Path(__file__).parents[1] / "src/ops_deploy/services/mail_monitoring/templates"
    assert len(list(directory.glob("*.j2"))) == 6
    for template in directory.glob("*.j2"):
        assert "{{" not in render_role(template.name, cfg)
    cleanup = render_role("mail-monitoring-cleanup.service.j2", cfg)
    assert "TimeoutStartSec=1h\n" in cleanup
    assert "\nRequiresMountsFor=/mnt/cryptdata/vmail\n\n[Service]\n" in cleanup
    script = render_role("mailgun-relay-probe.sh.j2", cfg)
    assert "curl --config -" in script
    assert "/v3/${domain}/messages" in script


@pytest.mark.parametrize("password", ["", "CHANGE_ME", "fixture\nvalue", "fixture\rvalue", "fixture\0value"])
def test_password_controls_are_refused(password: str) -> None:
    cfg = MailMonitoringConfig(address="monitor@example.test")
    secrets = SecretValues(SecretRef("fixture.yml"), {"monitor_password": password})
    with pytest.raises(ValueError, match="monitor_password"):
        validate_secrets(cfg, secrets)


def test_existing_relay_account_without_home_stays_unchanged() -> None:
    from unittest.mock import patch

    from ops_deploy.services.mail_monitoring import deploy_mail_monitoring
    from ops_deploy.testing import run_deploy_fake
    from tests import fakehost

    cfg = MailMonitoringConfig(
        address="monitor@example.test",
        cleanup_enabled=False,
        relay_probe_enabled=True,
        relay_probe_url="https://relay.example.test",
        relay_probe_domain="mg.example.test",
        relay_probe_from="probe@example.test",
    )
    secrets = SecretValues(
        SecretRef("fixture.yml"),
        {"monitor_password": "fixture-value", "relay_probe_token": "fixture-token"},
    )
    responses = {
        **fakehost.LINUX,
        **fakehost.system_account("mailgun-relay-probe", "/home/mailgun-relay-probe", shell="/usr/sbin/nologin"),
    }
    # No home directory exists, matching the original role's create_home:false.
    with patch("ops_deploy.services.mail_monitoring.deploy.probe", return_value="changed=false"):
        run = run_deploy_fake(deploy_mail_monitoring, cfg, secrets, responses=responses)
    assert run.succeeded, str(run.error)
    assert not any("/home/mailgun-relay-probe" in command for command in run.executed_commands)
    assert not any("usermod" in command or "useradd" in command for command in run.executed_commands)
