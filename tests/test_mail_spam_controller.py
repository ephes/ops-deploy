"""The Rspamd controller credential script (``mail_spam_controller.py``), without ``rspamadm``.

The script keeps the stored controller hash while the deploy's password still
verifies against it, and creates a new one only when it does not. ``check``
and ``encrypt`` (the ``rspamadm pw`` calls through a pty) are patched here; the
nspawn harness in ``tests/integration/mail_core`` runs them against real
Rspamd. The script itself stays byte for byte what the harness checked.
"""

from __future__ import annotations

import grp
import importlib.util
import io
import json
import os
import pwd
import stat
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

SCRIPT = Path(__file__).parents[1] / "src/ops_deploy/services/mail_spam/files/mail_spam_controller.py"
WITHHELD = "Mail spam controller operation failed; protected details withheld\n"
# Synthetic credentials only.
PASSWORD = "synthetic-controller-password"
STORED = "$2$synthetichash$abcdefghijklmnopqrstuvwxyz"
NEW = "$2$freshsynthetic$zyxwvutsrqponmlkjihgfedcba"
MARKER = "__OPS_DEPLOY_STABLE_CONTROLLER_PASSWORD__"
TEMPLATE = f'bind_socket = "localhost:11334";\npassword = "{MARKER}";\n'


@pytest.fixture
def controller(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location("owned_mail_spam_controller", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Rspamadm:
    """Stands in for ``check``/``encrypt``: the hash that verifies, and the calls made."""

    def __init__(self, verifies: str | None) -> None:
        self.verifies = verifies
        self.calls: list[tuple[str, str]] = []

    def check(self, stored: str, password: str) -> str:
        assert password == PASSWORD
        self.calls.append(("check", stored))
        return "current" if stored == self.verifies else "pending"

    def encrypt(self, password: str) -> str:
        assert password == PASSWORD
        self.calls.append(("encrypt", ""))
        return NEW


def run_main(
    controller: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    payload: dict[str, Any],
    rspamadm: Rspamadm,
) -> list[tuple[int, int, int]]:
    """Run ``main()`` in-process; returns the ``fchown`` calls (owner ``_rspamd``)."""

    owners: list[tuple[int, int, int]] = []
    monkeypatch.setattr(controller, "check", rspamadm.check)
    monkeypatch.setattr(controller, "encrypt", rspamadm.encrypt)
    monkeypatch.setattr(pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid={"_rspamd": 991}[name]))
    monkeypatch.setattr(grp, "getgrnam", lambda name: SimpleNamespace(gr_gid={"_rspamd": 992}[name]))
    monkeypatch.setattr(os, "fchown", lambda fd, uid, gid: owners.append((fd, uid, gid)))
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.setattr(sys, "argv", ["mail_spam_controller.py", action])
    controller.main()
    return owners


def payload(tmp_path: Path, **overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "path": str(tmp_path / "worker-controller.inc"),
        "password": PASSWORD,
        "content": TEMPLATE,
        "restart_marker": str(tmp_path / "state" / "rspamd.restart"),
    }
    data.update(overrides)
    return data


def installed(tmp_path: Path, stored: str = STORED, template: str = TEMPLATE) -> Path:
    path = tmp_path / "worker-controller.inc"
    path.write_text(template.replace(MARKER, stored))
    return path


# --- the existing file ---------------------------------------------------------------


def test_existing_reads_the_stored_hash_or_nothing(controller: ModuleType, tmp_path: Path) -> None:
    assert controller.existing(tmp_path / "absent.inc") == (None, None)
    path = installed(tmp_path)
    assert controller.existing(path) == (path.read_text(), STORED)
    plain = tmp_path / "plain.inc"
    plain.write_text('bind_socket = "localhost:11334";\n')
    assert controller.existing(plain) == (plain.read_text(), None)


@pytest.mark.parametrize(
    "content",
    [
        f'password = "{STORED}";\npassword = "{NEW}";\n',  # two credentials
        f'password = "{STORED}"\n',  # no semicolon: not the role's line
        f'  password = "{STORED}";\n',  # indented
        "enable_password = 'x';\n",  # "password" without the role's line
        'password = "";\n',  # empty hash
    ],
)
def test_existing_refuses_an_ambiguous_credential(controller: ModuleType, tmp_path: Path, content: str) -> None:
    path = tmp_path / "worker-controller.inc"
    path.write_text(content)
    with pytest.raises(RuntimeError, match="ambiguous"):
        controller.existing(path)


def test_existing_refuses_a_symlink_or_directory(controller: ModuleType, tmp_path: Path) -> None:
    link = tmp_path / "linked.inc"
    link.symlink_to(installed(tmp_path))
    with pytest.raises(RuntimeError, match="not a regular file"):
        controller.existing(link)
    with pytest.raises(RuntimeError, match="not a regular file"):
        controller.existing(tmp_path)


# --- path and password validation ----------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"path": "worker-controller.inc"}, "invalid controller path"),
        ({"path": "/etc/rspamd/../rspamd/local.d/worker-controller.inc"}, "invalid controller path"),
        ({"password": ""}, "invalid controller credential"),
        ({"password": None}, "invalid controller credential"),
        ({"password": 12345}, "invalid controller credential"),
        ({"password": PASSWORD + "\n"}, "invalid controller credential"),
        ({"password": "a\rb"}, "invalid controller credential"),
        ({"password": "a\0b"}, "invalid controller credential"),
        ({"password": "x" * 1025}, "invalid controller credential"),
        ({"password": "ä" * 513}, "invalid controller credential"),  # 1026 bytes
        ({"content": "password = none;\n"}, "invalid controller template"),
        ({"content": TEMPLATE + MARKER}, "invalid controller template"),
    ],
)
def test_invalid_input_is_refused_before_rspamadm_or_a_write(
    controller: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overrides: dict[str, Any], message: str
) -> None:
    rspamadm = Rspamadm(verifies=STORED)
    for action in ("check", "apply"):
        with pytest.raises(ValueError, match=message):
            run_main(controller, monkeypatch, action, payload(tmp_path, **overrides), rspamadm)
    assert rspamadm.calls == []
    assert sorted(path.name for path in tmp_path.iterdir()) == []


def test_the_longest_admitted_password_is_1024_bytes(
    controller: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class Any1024(Rspamadm):
        def check(self, stored: str, password: str) -> str:
            assert len(password.encode()) == 1024
            return "current"

    installed(tmp_path)
    run_main(controller, monkeypatch, "check", payload(tmp_path, password="x" * 1024), Any1024(STORED))
    assert capsys.readouterr().out == "current\n"


# --- check ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("setup", "verifies", "expected", "calls"),
    [
        ("absent", STORED, "pending", []),
        ("current", STORED, "current", [("check", STORED)]),
        ("current", None, "pending", [("check", STORED)]),
        ("drifted", STORED, "pending", [("check", STORED)]),
        ("no-credential", STORED, "pending", []),
    ],
)
def test_check_never_writes_or_encrypts(
    controller: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    setup: str,
    verifies: str | None,
    expected: str,
    calls: list[tuple[str, str]],
) -> None:
    if setup == "current":
        installed(tmp_path)
    elif setup == "drifted":
        installed(tmp_path, template="# an older layout\n" + TEMPLATE)
    elif setup == "no-credential":
        (tmp_path / "worker-controller.inc").write_text('bind_socket = "localhost:11334";\n')
    before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}
    rspamadm = Rspamadm(verifies)
    assert run_main(controller, monkeypatch, "check", payload(tmp_path), rspamadm) == []
    assert capsys.readouterr().out == expected + "\n"
    assert rspamadm.calls == calls
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == before


# --- apply ---------------------------------------------------------------------------------------


def test_apply_on_a_current_file_changes_nothing(
    controller: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = installed(tmp_path)
    rspamadm = Rspamadm(verifies=STORED)
    assert run_main(controller, monkeypatch, "apply", payload(tmp_path), rspamadm) == []
    assert rspamadm.calls == [("check", STORED)]
    assert path.read_text() == TEMPLATE.replace(MARKER, STORED)
    assert not (tmp_path / "state").exists()
    assert capsys.readouterr() == ("", "")


def test_apply_keeps_a_verifying_hash_when_only_the_layout_changed(
    controller: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = installed(tmp_path, template="# an older layout\n" + TEMPLATE)
    rspamadm = Rspamadm(verifies=STORED)
    owners = run_main(controller, monkeypatch, "apply", payload(tmp_path), rspamadm)
    assert rspamadm.calls == [("check", STORED)]
    assert path.read_text() == TEMPLATE.replace(MARKER, STORED)
    assert [owner[1:] for owner in owners] == [(991, 992)]
    assert (tmp_path / "state" / "rspamd.restart").is_file()


@pytest.mark.parametrize("setup", ["absent", "stale-hash"])
def test_apply_encrypts_a_new_hash_when_none_verifies(
    controller: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setup: str
) -> None:
    if setup == "stale-hash":
        installed(tmp_path)
    rspamadm = Rspamadm(verifies=None)
    owners = run_main(controller, monkeypatch, "apply", payload(tmp_path), rspamadm)
    assert rspamadm.calls == ([("check", STORED)] if setup == "stale-hash" else []) + [("encrypt", "")]
    path = tmp_path / "worker-controller.inc"
    assert path.read_text() == TEMPLATE.replace(MARKER, NEW)
    assert PASSWORD not in path.read_text()
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert [owner[1:] for owner in owners] == [(991, 992)]
    marker = tmp_path / "state" / "rspamd.restart"
    assert marker.is_file()
    assert stat.S_IMODE(marker.stat().st_mode) & 0o077 == 0
    assert [entry.name for entry in tmp_path.iterdir() if entry.name.startswith(".mail-controller-")] == []


def test_apply_leaves_the_restart_marker_before_a_failed_encryption(
    controller: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Failing(Rspamadm):
        def encrypt(self, password: str) -> str:
            raise RuntimeError("controller credential creation failed")

    path = installed(tmp_path)
    with pytest.raises(RuntimeError, match="creation failed"):
        run_main(controller, monkeypatch, "apply", payload(tmp_path), Failing(verifies=None))
    assert (tmp_path / "state" / "rspamd.restart").is_file()
    assert path.read_text() == TEMPLATE.replace(MARKER, STORED)


@pytest.mark.parametrize("marker", ["state/rspamd.restart", "/var/lib/ops-deploy/../rspamd.restart"])
def test_apply_refuses_a_relative_or_traversing_marker_before_writing(
    controller: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marker: str
) -> None:
    rspamadm = Rspamadm(verifies=None)
    with pytest.raises(ValueError, match="invalid restart marker"):
        run_main(controller, monkeypatch, "apply", payload(tmp_path, restart_marker=marker), rspamadm)
    assert rspamadm.calls == []
    assert list(tmp_path.iterdir()) == []


def test_an_unknown_action_is_refused(controller: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="invalid controller action"):
        run_main(controller, monkeypatch, "rotate", payload(tmp_path), Rspamadm(verifies=STORED))


# --- as the host runs it: only the fixed line --------------------------------------------------


@pytest.mark.parametrize(
    ("action", "overrides"),
    [
        ("check", {"path": "relative.inc"}),
        ("check", {"password": PASSWORD + "\n"}),
        ("check", {"content": "no marker " + PASSWORD}),
        ("apply", {"restart_marker": "relative/" + PASSWORD}),
        ("rotate", {"path": "relative.inc"}),
    ],
)
def test_host_run_failures_print_only_the_withheld_line(tmp_path: Path, action: str, overrides: dict[str, Any]) -> None:
    if action == "apply":
        # A file whose hash does not parse keeps rspamadm out of reach either way.
        (tmp_path / "worker-controller.inc").write_text('bind_socket = "localhost:11334";\n')
    result = subprocess.run(
        [sys.executable, "-I", "-c", SCRIPT.read_text(), action],
        input=json.dumps(payload(tmp_path, **overrides)),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert (result.returncode, result.stdout, result.stderr) == (1, "", WITHHELD)
    assert PASSWORD not in result.stdout + result.stderr
