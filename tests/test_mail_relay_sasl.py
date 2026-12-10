"""Exercise the mail helper's CLI with a temporary store and local Cyrus command doubles."""

import io
import json
import runpy
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).parents[1] / "src/ops_deploy/services/mail_relay/files/mail_relay_sasl.py"
MARKERS = "/var/lib/ops-deploy/mail-core/"
WITHHELD = "Mail relay SASL operation failed; protected details withheld\n"


@pytest.fixture
def payload(tmp_path: Path) -> dict[str, str]:
    return dict(
        path=str(tmp_path / "store"),
        user="relay",
        realm="example.test",
        password="fixture-pass",
        restart_marker=MARKERS + "postfix.restart",
        reload_marker=MARKERS + "postfix.reload",
    )


@pytest.fixture
def helper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    module: dict[str, Any] = runpy.run_path(str(SCRIPT))["main"].__globals__

    def local_path(value: str) -> Path:
        return tmp_path / value.removeprefix(MARKERS) if value.startswith(MARKERS) else Path(value)

    def verify(path: Path, user: bytes, password: bytes, realm: bytes) -> int:
        assert (user, realm) == (b"relay", b"example.test")
        stored = path.read_bytes()
        if not stored:
            return -20
        return 0 if stored == password else -13

    module.update(Path=local_path, check=verify)
    binaries = {
        "sasldblistusers2": """test "$#" = 2 && test "$1" = -f || exit 1
if test -s "$2"; then echo 'relay@example.test: userPassword'; fi""",
        "saslpasswd2": """test "$#" = 7 && test "$1 $2 $3 $5 $6 $7" = '-p -c -f -u example.test relay' || exit 1
IFS= read -r password || exit 1
printf %s "$password" > "$4" """,
    }
    for name, body in binaries.items():
        binary = tmp_path / name
        binary.write_text("#!/bin/sh\n" + body + "\n")
        binary.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    return module


@pytest.mark.parametrize(
    ("initial", "state", "out", "marker"),
    [
        (None, "pending-create", "created", "postfix.restart"),
        ("", "pending-create", "created", "postfix.restart"),
        ("old", "pending-password", "updated", "postfix.reload"),
        ("fixture-pass", "current", "", None),
    ],
)
def test_reconcile(
    helper: dict[str, Any],
    payload: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    initial: str | None,
    state: str,
    out: str,
    marker: str | None,
) -> None:
    path = Path(payload["path"])
    if initial is not None:
        path.write_text(initial)
    for mode, output in [("check", state), ("apply", out)]:
        monkeypatch.setattr(sys, "argv", [str(SCRIPT), mode])
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        helper["main"]()
        assert capsys.readouterr() == (output + "\n" if output else "", "")
        if mode == "check":
            assert (path.read_text() if path.exists() else None) == initial
            assert list(tmp_path.glob("postfix.*")) == []
    assert path.read_text() == payload["password"]
    assert [p.name for p in tmp_path.glob("postfix.*")] == ([marker] if marker else [])


@pytest.mark.parametrize(
    ("key", "invalid"),
    [
        ("path", "relative"),
        ("user", "bad user"),
        ("realm", "bad realm"),
        ("password", "bad\nline"),
        ("password", ""),
        ("restart_marker", "invalid.restart"),
        ("path", "directory"),
    ],
)
def test_rejects_input(payload: dict[str, str], key: str, invalid: str, tmp_path: Path) -> None:
    payload[key] = str(tmp_path) if invalid == "directory" else invalid
    # A fake updater records if an invalid request proceeds beyond validation.
    canary = tmp_path / "called"
    for name in ("sasldblistusers2", "saslpasswd2"):
        binary = tmp_path / name
        binary.write_text(f'#!/bin/sh\n: > "{canary}"\n')
        binary.chmod(0o700)
    mode = "apply" if key == "restart_marker" else "check"
    if mode == "apply":
        payload[key] = str(tmp_path / invalid)
        # Keep the other marker out of the live directory too, should a regression pick it.
        payload["reload_marker"] = str(tmp_path / "invalid.reload")
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), mode],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env={"PATH": str(tmp_path)},
        timeout=10,
    )
    assert (result.returncode, result.stdout, result.stderr) == (1, "", WITHHELD)
    assert not canary.exists()
    assert not (tmp_path / "invalid.restart").exists()
    assert not (tmp_path / "invalid.reload").exists()


@pytest.mark.parametrize(
    ("updater", "stored"),
    [
        # saslpasswd2 writes the password but reports failure
        ('IFS= read -r password; printf %s "$password" > "$4"; exit 1', "fixture-pass"),
        # saslpasswd2 reports success but leaves the store unchanged
        ("IFS= read -r password", "old"),
    ],
)
def test_failed_update(
    helper: dict[str, Any],
    payload: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    updater: str,
    stored: str,
) -> None:
    path = Path(payload["path"])
    path.write_text("old")
    (tmp_path / "saslpasswd2").write_text("#!/bin/sh\n" + updater + "\n")
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "apply"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    with pytest.raises(RuntimeError, match="credential update failed"):
        helper["main"]()
    assert capsys.readouterr() == ("", "")
    assert path.read_text() == stored
