"""Exercise the literal subject boundary emitted into rspamd's UCL settings."""

import json
import re

import pytest

from ops_deploy.core.secrets import SecretRef, SecretValues
from ops_deploy.services.mail_spam.config import MailSpamConfig, MonitoringProbe
from ops_deploy.services.mail_spam.render import render_role


def probe(source: str = "100.64.0.10", prefix: str = "[probe]") -> MonitoringProbe:
    return MonitoringProbe(
        source_ip=source, sender="probe@example.com", recipient="monitor@example.com", subject_prefix=prefix
    )


def render(cfg: MailSpamConfig) -> str:
    return render_role("local.d/settings.conf.j2", cfg, SecretValues(SecretRef("fixture.yml"), {}))


def test_empty_configuration_removes_exemption() -> None:
    assert "nyxmon_local_delivery_probe" not in render(MailSpamConfig())


@pytest.mark.parametrize("prefix", ["[nyxmon-local-inbound]", "[probe].*"])
def test_subject_is_literal_and_anchored(prefix: str) -> None:
    result = render(MailSpamConfig(monitoring_probe=probe(prefix=prefix)))
    match = re.search(r'"Subject" = (.+);', result)
    assert match
    encoded = match.group(1)
    pattern = json.loads(encoded)[1:-1]
    assert re.search(pattern, prefix + " 2026-10-08T12:00:00Z abc123")
    assert re.search(pattern, prefix)
    assert not re.search(pattern, "forged " + prefix)
    assert not re.search(pattern, prefix + "-forged")
    assert not re.search(pattern, prefix.replace("[", "").replace("]", ""))


@pytest.mark.parametrize(
    ("source", "allowed"),
    [
        ("100.64.0.10", True),
        ("100.64.0.20", False),
        ("192.168.1.20", False),
        ("127.0.1.1", False),
    ],
)
def test_config_rejects_trusted_relay_and_local_sources(source: str, allowed: bool) -> None:
    networks = ("100.64.0.20/32", "192.168.0.0/16")
    if allowed:
        assert MailSpamConfig(monitoring_probe=probe(source), local_addrs_extra=networks).monitoring_probe == probe(
            source
        )
    else:
        with pytest.raises(ValueError, match="local or trusted-relay"):
            MailSpamConfig(monitoring_probe=probe(source), local_addrs_extra=networks)
