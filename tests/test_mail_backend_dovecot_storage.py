"""mail_backend: Dovecot starts only with the filesystem that holds the mailboxes."""

from __future__ import annotations

from typing import Any

import pytest
from pyinfra.api import deploy

from ops_deploy.helpers.probes import probe_command
from ops_deploy.services.mail_backend import MailBackendConfig
from ops_deploy.services.mail_backend.deploy import (
    DOVECOT_STORAGE_DROPIN,
    LOADED_MOUNTS,
    dovecot_storage,
    render_dovecot_storage,
)
from ops_deploy.testing import FakeRun, run_deploy_fake
from tests import fakehost

VMAIL = "/mnt/cryptdata/vmail"


@deploy("dovecot storage")
def step(cfg: MailBackendConfig) -> None:
    dovecot_storage(cfg)


def run(responses: dict[str, Any], **changes: Any) -> FakeRun:
    cfg = MailBackendConfig(domains=("example.test",), **changes)
    return run_deploy_fake(step, cfg, responses={**fakehost.LINUX, **responses})


def installed(loaded: str) -> dict[str, Any]:
    return {
        **fakehost.directory("/etc/systemd/system/dovecot.service.d"),
        **fakehost.file(DOVECOT_STORAGE_DROPIN, render_dovecot_storage(VMAIL)),
        probe_command(LOADED_MOUNTS): [loaded],
    }


def test_first_run_installs_the_dropin_and_reloads_systemd_without_a_restart() -> None:
    result = run({})

    assert result.succeeded, result.error
    text = result.upload(DOVECOT_STORAGE_DROPIN).decode()
    assert text.endswith(f"[Unit]\nRequiresMountsFor={VMAIL}\n")
    assert "systemctl daemon-reload" in result.executed_commands
    assert not any("restart" in c for c in result.executed_commands)


def test_converged_host_changes_nothing() -> None:
    result = run(installed(f"/tmp {VMAIL} /var/tmp"))

    assert result.succeeded, result.error
    assert result.mutating_changed_ops == []


@pytest.mark.parametrize("loaded", ["/tmp /var/tmp", f"/tmp {VMAIL}-old"])
def test_a_reload_still_owed_from_an_earlier_run_is_done(loaded: str) -> None:
    result = run(installed(loaded))

    assert result.succeeded, result.error
    assert result.uploads == []
    assert "systemctl daemon-reload" in result.executed_commands


def test_the_path_follows_the_configuration() -> None:
    result = run({}, vmail_path="/srv//mail/")

    assert "RequiresMountsFor=/srv/mail\n" in result.upload(DOVECOT_STORAGE_DROPIN).decode()
