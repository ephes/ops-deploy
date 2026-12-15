"""mail_backend: Dovecot's address space limits leave room for a large mailbox cache.

An IMAP process mmap()s a mailbox's whole ``dovecot.index.cache``; at 256M a
250 MB cache failed with "Cannot allocate memory".
"""

from __future__ import annotations

from ops_deploy.core.secrets import SecretRef, SecretValues
from ops_deploy.services.mail_backend import MailBackendConfig
from ops_deploy.services.mail_backend.render import render_role


def master() -> str:
    cfg = MailBackendConfig(domains=("example.test",))
    return render_role("dovecot/conf.d/10-master.conf.j2", cfg, SecretValues(SecretRef("mail-secrets.yml"), {}))


def test_imap_gets_one_gigabyte() -> None:
    text = master()

    assert "service imap {\n  # Most" in text
    imap = text.split("service imap {", 1)[1].split("}", 1)[0]
    assert "  vsz_limit = 1G\n" in imap


def test_other_services_default_to_512m() -> None:
    assert "\ndefault_vsz_limit = 512M\n" in master()
