"""The backend's SQL lookup configuration: rendered bytes, where the password goes, what is refused.

Postfix's six ``postfix/sql/*.cf`` lookups and Dovecot's
``dovecot-sql.conf.ext`` carry the database password. They are recorded under
``tests/golden/mail_backend`` for both schema modes (``tests/goldens.py``): a
change to their bytes rewrites protected files on the mail host. The password
must appear in these protected files and nowhere else the role renders.

Dovecot puts the password unquoted into libpq's connect string
(``connect = host=... password=...``), so ``_password`` refuses for
``postgres_password`` what would break that string, without echoing it.
A fake deploy checks that each protected file is installed through
``secret_file`` with its owner group and mode.
"""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import Any

import pytest
from pyinfra.connectors.fake import FakeConnector

from ops_deploy.core.secrets import SecretRef, SecretValues
from ops_deploy.helpers.probes import probe_command
from ops_deploy.services import _mail_database, _mail_postfix
from ops_deploy.services.mail_backend import MailBackendConfig
from ops_deploy.services.mail_backend import deploy as backend_deploy
from ops_deploy.services.mail_backend.deploy import _password, catalog_command, deploy_mail_backend
from ops_deploy.services.mail_backend.render import render_role
from ops_deploy.testing import run_deploy_fake
from ops_deploy.testing.harness import secret_file_destination, wire_command
from tests.goldens import assert_golden

GOLDEN = Path(__file__).parent / "golden" / "mail_backend"
TEMPLATES = Path(__file__).parents[1] / "src/ops_deploy/services/mail_backend/templates"
# Synthetic credentials only, distinct so each can be traced to the files it reaches.
POSTGRES_PASSWORD = "synthetic-pg-Secret_0815"
RELAY_PASSWORD = "synthetic-relay-Secret_4711"
INITIAL_PASSWORD = "synthetic-initial-Secret_42"
SQL_LOOKUPS = (
    "postfix/sql/virtual_domains.cf.j2",
    "postfix/sql/virtual_mailboxes.cf.j2",
    "postfix/sql/virtual_aliases.cf.j2",
    "postfix/sql/virtual_catchall.cf.j2",
    "postfix/sql/virtual_domain_aliases.cf.j2",
    "postfix/sql/sender_login.cf.j2",
    "dovecot/dovecot-sql.conf.ext.j2",
)
MODES = ("legacy", "postfixadmin")


def secrets(postgres_password: str = POSTGRES_PASSWORD) -> SecretValues:
    return SecretValues(
        SecretRef("mail-secrets.yml"),
        {
            "postgres_password": postgres_password,
            "relay_password": RELAY_PASSWORD,
            "initial_user_password": INITIAL_PASSWORD,
        },
    )


def config(mode: str) -> MailBackendConfig:
    return MailBackendConfig(
        domains=("example.test", "example.org"),
        schema_mode=mode,
        initial_user="postmaster",
        initial_user_domain="example.test",
        dkim_enabled=True,
        sieve_enabled=True,
        spam_to_junk_enabled=True,
        local_delivery_clients=("192.0.2.10/32",),
        dovecot_time_sync_wait_seconds=0,
    )


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("template", SQL_LOOKUPS)
def test_sql_lookups_render_their_recorded_bytes(mode: str, template: str) -> None:
    rendered = render_role(template, config(mode), secrets())
    assert_golden(GOLDEN / mode / template.removesuffix(".j2"), rendered)


@pytest.mark.parametrize("mode", MODES)
def test_dovecot_connect_string_carries_the_password_as_its_last_value(mode: str) -> None:
    rendered = render_role("dovecot/dovecot-sql.conf.ext.j2", config(mode), secrets())
    connect = [line for line in rendered.splitlines() if line.startswith("connect = ")]
    assert connect == [f"connect = host=localhost dbname=mail user=mail password={POSTGRES_PASSWORD}"]


@pytest.mark.parametrize("mode", MODES)
def test_the_passwords_reach_only_the_protected_files(mode: str) -> None:
    # Every template the role renders, rendered with all three credentials:
    # the database password lands only in the seven protected SQL lookups
    # (installed 0640/0600 through secret_file), the relay password only in
    # the protected relay map. The initial mailbox password is in none: it
    # goes to the catalog as stdin, never into a file.
    cfg, values = config(mode), secrets()
    reached: dict[str, set[str]] = {POSTGRES_PASSWORD: set(), RELAY_PASSWORD: set(), INITIAL_PASSWORD: set()}
    templates = sorted(str(path.relative_to(TEMPLATES)) for path in TEMPLATES.rglob("*.j2"))
    assert len(templates) > len(SQL_LOOKUPS) + 10
    for template in templates:
        rendered = render_role(template, cfg, values)
        for password, files in reached.items():
            if password in rendered:
                files.add(template)
    assert reached == {
        POSTGRES_PASSWORD: set(SQL_LOOKUPS),
        RELAY_PASSWORD: {"postfix/relay_password.j2"},
        INITIAL_PASSWORD: set(),
    }


# Where each protected file goes on the host: owner group and mode.
PROTECTED = {
    **{
        "/etc/postfix/sql/" + Path(template).name.removesuffix(".j2"): (template, "postfix", "0640")
        for template in SQL_LOOKUPS[:-1]
    },
    "/etc/dovecot/dovecot-sql.conf.ext": ("dovecot/dovecot-sql.conf.ext.j2", "root", "0600"),
    "/etc/postfix/relay_password": ("postfix/relay_password.j2", "root", "0600"),
}


def deploy_run(schema_mode: str, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, list[str]]:
    """A whole fake deploy of a converged backend (every state probe answers current).

    Also returns every command as the SSH connector would send it (unmasked,
    with ``_env`` and the like), so a masked password is still found.
    """

    sent: list[str] = []
    original = FakeConnector.run_shell_command

    def run_shell_command(self: FakeConnector, command: Any, *args: Any, **kwargs: Any) -> Any:
        sent.append(wire_command(self.state, self.host, command, kwargs))
        return original(self, command, *args, **kwargs)

    monkeypatch.setattr(FakeConnector, "run_shell_command", run_shell_command)
    responses = {
        probe_command(_mail_database.command("role-check")): ["current"],
        probe_command(_mail_database.command("database-check")): ["current"],
        probe_command(catalog_command("check")): ['{"state": "current"}'],
        probe_command(_mail_postfix.command("check")): ["current"],
    }
    run = run_deploy_fake(deploy_mail_backend, config(schema_mode), secrets(), responses=responses)
    assert run.error is None, run.error
    assert sent
    return run, sent


@pytest.mark.parametrize("schema_mode", MODES)
def test_the_password_files_are_installed_only_through_secret_file(
    schema_mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, values = config(schema_mode), secrets()
    run, sent = deploy_run(schema_mode, monkeypatch)
    installs: dict[str, tuple[str, str]] = {}
    for command, _ in run.stdin:
        destination = secret_file_destination(command)
        if destination is not None:
            *_, mode, user, group = shlex.split(command)
            assert user == "root"
            assert destination not in installs
            installs[destination] = (group, mode)
    # Each protected file once, root-owned, with its group and mode, and the
    # rendered bytes recorded above.
    assert {path: (group, mode) for path, (_, group, mode) in PROTECTED.items()} == {
        path: installs[path] for path in PROTECTED
    }
    for path, (template, _, _) in PROTECTED.items():
        assert run.written(path) == render_role(template, cfg, values).encode()
    # Every protected payload, not only the expected ones: each password only
    # where it belongs (the initial mailbox password goes to the catalog's stdin).
    allowed = {
        POSTGRES_PASSWORD: {path for path, (template, _, _) in PROTECTED.items() if template in SQL_LOOKUPS},
        RELAY_PASSWORD: {"/etc/postfix/relay_password"},
        INITIAL_PASSWORD: set(),
    }
    for destination, content in run.secret_files:
        for password, paths in allowed.items():
            assert password.encode() not in content or destination in paths, (password, destination)
    # No password in a command as sent, an op argument or an ordinary upload.
    text = run.all_text() + "\n".join(sent)
    for password in allowed:
        assert password not in text


# --- _password(): what the connect string cannot carry ---------------------------------------


@pytest.mark.parametrize(
    "value",
    ["a b", "a\tb", " leading", "trailing ", "'quoted'", "'a", "a\\b", "a#b", "a\u00a0b", "a\x0bb", "a\x0cb"],
)
def test_postgres_password_refuses_connect_string_syntax_without_the_value(value: str) -> None:
    with pytest.raises(ValueError, match="postgres_password must not contain") as refused:
        _password(secrets(value), "postgres_password", connect_string=True)
    assert value.strip() not in str(refused.value)
    assert refused.value.__cause__ is None


class Untouched:
    """Stands in for pyinfra's host and operations: any use fails the test."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"the host was touched ({name}) before the password was checked")


def test_a_space_in_the_postgres_password_stops_the_deploy_before_the_host(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("host", "apt", "files", "server", "systemd"):
        monkeypatch.setattr(backend_deploy, name, Untouched())
    monkeypatch.setattr(backend_deploy, "ensure_mail_database", lambda *args, **kwargs: Untouched().database)
    with pytest.raises(ValueError, match="postgres_password must not contain") as refused:
        run_deploy_fake(deploy_mail_backend, config("legacy"), secrets("a b"))
    assert "a b" not in str(refused.value)


@pytest.mark.parametrize(
    "value",
    [POSTGRES_PASSWORD, 'Aa0-_.~!$%&()*+,/:;<=>?@[]^`{|}"', "ünïcödé-ok", "x" * 200, "a=b", "demo'safe", "a'"],
)
def test_postgres_password_admits_what_the_connect_string_carries(value: str) -> None:
    # libpq keeps an inner ' of an unquoted value, and Dovecot keeps the line.
    assert _password(secrets(value), "postgres_password", connect_string=True) == value


@pytest.mark.parametrize("name", ["relay_password", "initial_user_password"])
def test_other_credentials_keep_their_admission(name: str) -> None:
    # The relay and initial mailbox passwords never reach the connect string.
    values = SecretValues(SecretRef("mail-secrets.yml"), {name: "with space ' and \\ #"})
    assert _password(values, name) == "with space ' and \\ #"


@pytest.mark.parametrize("value", ["", "a\nb", "a\rb", "a\0b"])
@pytest.mark.parametrize("connect_string", [False, True])
def test_empty_and_line_breaking_credentials_stay_refused(value: str, connect_string: bool) -> None:
    with pytest.raises(ValueError, match="nonempty credentials without CR/LF/NUL"):
        _password(secrets(value), "postgres_password", connect_string=connect_string)
