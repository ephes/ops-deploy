"""mail_backend: Rspamd learns from moves into and out of Junk (Dovecot IMAPSieve)."""

from __future__ import annotations

import os
import shlex
import subprocess
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from pyinfra.api import deploy
from pyinfra.api.operation import OperationMeta
from pyinfra.operations import files

from ops_deploy.core.config import ConfigValidationError
from ops_deploy.core.secrets import SecretRef, SecretValues
from ops_deploy.services.mail_backend import MailBackendConfig
from ops_deploy.services.mail_backend.deploy import (
    GLOBAL_SIEVEC,
    SPAM_LEARNING_CONF,
    SPAM_LEARNING_MARKER,
    sieve_outdated,
    spam_learning,
)
from ops_deploy.services.mail_backend.render import render_role
from ops_deploy.testing import run_deploy_fake
from tests import fakehost

SECRETS = SecretValues(SecretRef("mail-secrets.yml"), {})
LEARN = "/etc/dovecot/sieve/learn"
PIPE = "/usr/local/lib/dovecot/sieve-pipe/rspamd-learn"


def cfg(**changes: Any) -> MailBackendConfig:
    return MailBackendConfig(domains=("example.test",), **changes)


def render(template: str, **changes: Any) -> str:
    return render_role(template, cfg(spam_learning_enabled=True, **changes), SECRETS)


def test_off_by_default() -> None:
    assert cfg().spam_learning_enabled is False


def test_conf_triggers_on_moves_into_and_out_of_junk_with_pipe_only_for_global_scripts() -> None:
    lines = [line.strip() for line in render("dovecot/conf.d/95-spam-learning.conf.j2").splitlines()]
    for expected in (
        "mail_plugins = $mail_plugins imap_sieve",
        "sieve_plugins = sieve_imapsieve sieve_extprograms",
        "sieve_global_extensions = +vnd.dovecot.pipe +vnd.dovecot.environment",
        "sieve_pipe_bin_dir = /usr/local/lib/dovecot/sieve-pipe",
        "imapsieve_mailbox1_name = Junk",
        "imapsieve_mailbox1_causes = COPY APPEND",
        f"imapsieve_mailbox1_before = file:{LEARN}/learn-spam.sieve",
        "imapsieve_mailbox2_name = *",
        "imapsieve_mailbox2_from = Junk",
        "imapsieve_mailbox2_causes = COPY",
        f"imapsieve_mailbox2_before = file:{LEARN}/learn-ham.sieve",
    ):
        assert expected in lines
    assert "sieve_extensions" not in " ".join(lines).replace("sieve_global_extensions", "")


def test_scripts_learn_spam_and_ham_but_not_deletions() -> None:
    assert 'pipe :copy "rspamd-learn" ["spam"];' in render("dovecot/learn/learn-spam.sieve.j2")
    ham = render("dovecot/learn/learn-ham.sieve.j2")
    assert 'if string :is "${mailbox}" ["Junk", "Trash", "Deleted Messages"] {' in ham
    assert ham.rstrip().endswith('pipe :copy "rspamd-learn" ["ham"];')
    # A copy within Junk is never ham, also with no ignored mailboxes.
    plain = render("dovecot/learn/learn-ham.sieve.j2", spam_learning_ignore_mailboxes=())
    assert 'if string :is "${mailbox}" ["Junk"] {' in plain
    gmail = render("dovecot/learn/learn-ham.sieve.j2", spam_learning_ignore_mailboxes=("[Gmail]/Spam",))
    assert 'if string :is "${mailbox}" ["Junk", "[Gmail]/Spam"] {' in gmail
    for template in (
        "dovecot/conf.d/95-spam-learning.conf.j2",
        "dovecot/learn/learn-spam.sieve.j2",
        "dovecot/learn/learn-ham.sieve.j2",
        "dovecot/learn/rspamd-learn.j2",
    ):
        assert "# " + SPAM_LEARNING_MARKER in render(template).splitlines()


def test_pipe_accepts_only_spam_or_ham_and_never_fails_the_move(tmp_path: Path) -> None:
    body = render("dovecot/learn/rspamd-learn.j2").replace("/usr/bin/rspamc", str(tmp_path / "rspamc"))
    (tmp_path / "rspamc").write_text(
        '#!/bin/sh\necho "$@" >> "$0.args"\necho "error: <secret-id@example.test> has been already learned"\nexit 1\n'
    )
    (tmp_path / "logger").write_text('#!/bin/sh\necho "$@" >> "$0.args"\n')
    script = tmp_path / "rspamd-learn"
    script.write_text(body)
    for path in (tmp_path / "rspamc", tmp_path / "logger", script):
        path.chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin"}
    assert subprocess.run(["sh", str(script), "junk"], env=env, check=False).returncode == 64
    run = subprocess.run(["sh", str(script), "ham"], input=b"message", env=env, check=False)
    assert run.returncode == 0
    assert (tmp_path / "rspamc.args").read_text() == "-h 127.0.0.1:11334 -t 30 learn_ham\n"
    # A fixed outcome only: rspamc's output names the message.
    assert (tmp_path / "logger.args").read_text() == "-t rspamd-learn -p mail.info -- learn_ham: already-learned\n"


@pytest.mark.parametrize(
    ("reply", "code", "outcome"),
    [
        ("success = true;", 0, "learned"),
        ('error = "<secret-id@example.test> has been already learned as ham, ignore it";', 0, "already-learned"),
        # Verbatim reply of Rspamd 4.3 when Bayes already rates the message ham.
        ('error = "all learn conditions denied learning ham in default classifier";', 0, "skipped"),
        ("connection refused", 1, "failed (exit 1)"),
    ],
)
def test_pipe_logs_a_fixed_outcome_per_reply(tmp_path: Path, reply: str, code: int, outcome: str) -> None:
    body = render("dovecot/learn/rspamd-learn.j2").replace("/usr/bin/rspamc", str(tmp_path / "rspamc"))
    (tmp_path / "rspamc").write_text(f"#!/bin/sh\necho 'Results for file: stdin'\necho '{reply}'\nexit {code}\n")
    (tmp_path / "logger").write_text('#!/bin/sh\necho "$@" >> "$0.args"\n')
    script = tmp_path / "rspamd-learn"
    script.write_text(body)
    for path in (tmp_path / "rspamc", tmp_path / "logger", script):
        path.chmod(0o755)
    run = subprocess.run(["sh", str(script), "ham"], input=b"message", env={"PATH": f"{tmp_path}:/usr/bin:/bin"})
    assert run.returncode == 0
    assert (tmp_path / "logger.args").read_text() == f"-t rspamd-learn -p mail.info -- learn_ham: {outcome}\n"


@pytest.mark.parametrize(
    "changes",
    [
        {"sieve_enabled": False},
        {"spam_learning_controller": "127.0.0.1"},
        {"spam_learning_controller": "host:1; rm"},
        {"spam_learning_ignore_mailboxes": ('Trash"]; stop',)},
        {"spam_learning_ignore_mailboxes": ("Junk",)},
        {"spam_junk_mailbox": "[Junk]"},
        {"spam_junk_mailbox": "Junk\\x"},
        {"spam_learning_sieve_dir": "relative"},
        {"spam_learning_bin_dir": "/usr/../tmp"},
    ],
)
def test_unsafe_learning_settings_are_refused(changes: dict[str, Any]) -> None:
    with pytest.raises(ConfigValidationError, match="MailBackendConfig"):
        cfg(spam_learning_enabled=True, **changes)


def test_gmail_import_folders_can_be_ignored() -> None:
    names = ("Trash", "[Gmail]/Trash", "[Gmail]/Spam")
    assert cfg(spam_learning_enabled=True, spam_learning_ignore_mailboxes=names).spam_learning_ignore_mailboxes == names


def test_mailbox_rules_apply_only_with_learning() -> None:
    assert cfg(spam_junk_mailbox="Spam (filtered)").spam_junk_mailbox == "Spam (filtered)"
    assert cfg(spam_to_junk_enabled=True, spam_junk_mailbox="Spam (filtered)").spam_to_junk_enabled
    with pytest.raises(ConfigValidationError, match="MailBackendConfig"):
        cfg(spam_to_junk_enabled=True, spam_junk_mailbox='Junk"; discard; "')


OURS = "# " + SPAM_LEARNING_MARKER
TEXT_FILES = (SPAM_LEARNING_CONF, PIPE, f"{LEARN}/learn-spam.sieve", f"{LEARN}/learn-ham.sieve")


def _run(config: MailBackendConfig, responses: dict[str, Any] | None = None) -> tuple[Any, list[OperationMeta]]:
    inputs: list[OperationMeta] = []

    @deploy("spam learning")
    def step() -> None:
        def put(template: str, destination: str, **kwargs: Any) -> OperationMeta:
            return files.put(src=StringIO(render_role(template, config, SECRETS)), dest=destination)

        spam_learning(config, SECRETS, put, inputs)

    return run_deploy_fake(step, responses={**fakehost.LINUX, **(responses or {})}), inputs


def grep(path: str, line: str) -> dict[str, Any]:
    """The FindInFile answer for an existing ``path``: the marker line, or none (someone else's file)."""

    return {path: line or "__pyinfra_exists_" + path}


def test_enabled_installs_compiles_and_feeds_the_dovecot_restart() -> None:
    run, inputs = _run(cfg(spam_learning_enabled=True))
    assert run.succeeded, run.error
    assert run.upload(SPAM_LEARNING_CONF)
    assert run.upload(PIPE).startswith(b"#!/bin/sh\n")
    assert run.upload(f"{LEARN}/learn-spam.sieve")
    compiles = [command for command in run.executed_commands if "sievec -c" in command]
    assert compiles == [
        shlex.join(["sh", "-c", GLOBAL_SIEVEC, "sievec", f"{LEARN}/learn-{kind}.sieve"]) for kind in ("spam", "ham")
    ]
    assert len(inputs) == 6  # pipe, conf, two scripts and their compiles: Dovecot restarts on any change


@pytest.mark.parametrize(("offset", "outdated"), [(1, False), (0, True), (-1, True), (None, True)])
def test_a_compiled_script_must_be_newer_than_its_source(tmp_path: Path, offset: int | None, outdated: bool) -> None:
    # Within one second, too: a restored archive gives both files the same time.
    base = str(tmp_path / "script")
    Path(base + ".sieve").touch()
    os.utime(base + ".sieve", ns=(10**18, 10**18))
    if offset is not None:
        Path(base + ".svbin").touch()
        os.utime(base + ".svbin", ns=(10**18, 10**18 + offset * 1000))
    answers: list[bool] = []

    @deploy("sieve")
    def step() -> None:
        answers.append(sieve_outdated(base))

    command = shlex.join(["find", base + ".svbin", "-newer", base + ".sieve"])
    found = subprocess.run(shlex.split(command), capture_output=True, text=True, check=False).stdout.split()
    run = run_deploy_fake(step, responses={**fakehost.LINUX, command: found})
    assert run.succeeded, run.error
    assert answers[0] is outdated


@pytest.mark.parametrize("newer", [True, False])
def test_installed_scripts_are_compiled_again_only_when_outdated(newer: bool) -> None:
    config = cfg(spam_learning_enabled=True)
    templates = {
        SPAM_LEARNING_CONF: "dovecot/conf.d/95-spam-learning.conf.j2",
        PIPE: "dovecot/learn/rspamd-learn.j2",
        **{f"{LEARN}/learn-{kind}.sieve": f"dovecot/learn/learn-{kind}.sieve.j2" for kind in ("spam", "ham")},
    }
    responses: dict[str, Any] = {}
    for path, template in templates.items():
        responses |= {
            **fakehost.file(path, render_role(template, config, SECRETS)),
            **fakehost.stat(path, mode="-rwxr-xr-x" if path == PIPE else "-rw-r--r--"),
            **fakehost.directory(str(Path(path).parent)),
            f"grep -e {shlex.quote(SPAM_LEARNING_MARKER)} {path}": [OURS],
        }
    for kind in ("spam", "ham"):
        base = f"{LEARN}/learn-{kind}"
        responses[f"find {base}.svbin -newer"] = [base + ".svbin"] if newer else []
    run, _ = _run(config, responses)
    assert run.succeeded, run.error
    assert not run.uploads
    assert sum("sievec -c" in command for command in run.executed_commands) == (0 if newer else 2)


def test_disabled_and_nothing_installed_changes_nothing() -> None:
    run, inputs = _run(cfg())
    assert run.succeeded, run.error
    assert inputs == []
    assert not run.uploads


def test_disabled_removes_only_what_this_role_installed() -> None:
    responses: dict[str, Any] = {}
    for path in TEXT_FILES:
        responses |= grep(path, OURS if path != PIPE else "")
    run, inputs = _run(cfg(), responses)
    assert run.succeeded, run.error
    removed = [command for command in run.executed_commands if command.startswith("rm -f")]
    assert not any(PIPE in command for command in removed)
    assert len(inputs) == 5  # conf, two scripts and their compiled copies; not the foreign pipe


def test_enabled_refuses_to_replace_a_foreign_file() -> None:
    run, _ = _run(cfg(spam_learning_enabled=True), grep(SPAM_LEARNING_CONF, ""))
    assert run.error is not None
    assert "did not write" in str(run.error)
    assert not run.uploads


def test_enabled_refuses_a_compiled_script_without_its_source() -> None:
    svbin = f"{LEARN}/learn-ham.svbin"
    run, _ = _run(cfg(spam_learning_enabled=True), fakehost.stat(svbin, mode="-rw-r--r--"))
    assert run.error is not None
    assert "did not write" in str(run.error)
    assert not run.uploads


def test_global_compile_adds_the_global_extensions_for_this_compile_only(tmp_path: Path) -> None:
    conf = tmp_path / "throwaway.conf"
    for tool, body in {
        "mktemp": f': > "{conf}"\necho "{conf}"\n',
        "doveconf": 'echo "+fileinto +copy"\n',
        "sievec": 'cat "$2" > "$0.conf"\necho "$@" > "$0.args"\n',
    }.items():
        (tmp_path / tool).write_text("#!/bin/sh\n" + body)
        (tmp_path / tool).chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin"}
    run = subprocess.run(["sh", "-c", GLOBAL_SIEVEC, "sievec", "/x/learn-spam.sieve"], env=env, check=False)
    assert run.returncode == 0
    assert (tmp_path / "sievec.conf").read_text() == (
        "!include /etc/dovecot/dovecot.conf\nplugin {\n"
        "  sieve_extensions = +fileinto +copy +vnd.dovecot.pipe +vnd.dovecot.environment\n}\n"
    )
    assert (tmp_path / "sievec.args").read_text().split() == ["-c", str(conf), "/x/learn-spam.sieve"]
    assert not conf.exists()  # the throwaway configuration is removed
