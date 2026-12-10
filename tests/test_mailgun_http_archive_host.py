"""The HTTP mirror transport of the relay archive (``mailgun_http_archive_host.py``), with a fake ``curl``.

The script downloads the Rust release archive, then hands the checksum-pinned
installer (its stdin) to ``/usr/bin/python3 -I -``. A failed download removes
the partial upload; the Python implementation's rollback only warns and goes
on, the Rust implementation stops. The script itself stays byte for byte what
the integration harness checked.
"""

from __future__ import annotations

import io
import os
import runpy
import shlex
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).parents[1] / "src/ops_deploy/services/mailgun_relay/files/mailgun_http_archive_host.py"
URL = "https://mirror.example.test/mailgun-relay-1.2.3.tar.gz"

# Writes part of the archive to --output, then succeeds or fails as told.
FAKE_CURL = """\
import os, pathlib, sys
args = sys.argv[1:]
with open(os.environ["FAKE_CURL_LOG"], "a") as log:
    log.write(" ".join(args) + "\\n")
output = pathlib.Path(args[args.index("--output") + 1])
output.write_bytes(b"partial archive bytes")
if os.environ.get("FAKE_CURL_FAIL"):
    print("curl: (22) The requested URL returned error: 404", file=sys.stderr)
    sys.exit(22)
output.write_bytes(b"complete archive bytes")
"""

# The installer on stdin: it reports its arguments and the upload it found.
INSTALLER = """\
import pathlib, sys
upload = sys.argv[sys.argv.index("--upload") + 1]
print("installer", *sys.argv[1:], pathlib.Path(upload).read_bytes().decode())
sys.exit(7)
"""


@pytest.fixture
def curl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[], list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "curl.py"
    script.write_text(FAKE_CURL)
    tool = bin_dir / "curl"
    # A sh launcher, so an interpreter path with spaces still runs.
    tool.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(script))} "$@"\n')
    tool.chmod(0o755)
    log = tmp_path / "curl.log"
    log.touch()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_CURL_LOG", str(log))
    monkeypatch.delenv("FAKE_CURL_FAIL", raising=False)
    return lambda: log.read_text().splitlines()


def host_run(upload: Path, impl: str, *installer_args: str, stdin: str = INSTALLER) -> subprocess.CompletedProcess[str]:
    """As the deploy runs it: ``python3 -I -c <script> upload url impl <installer args>``."""

    return subprocess.run(
        [sys.executable, "-I", "-c", SCRIPT.read_text(), str(upload), URL, impl, *installer_args],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


@pytest.mark.parametrize(
    ("impl", "code", "warning"),
    [
        ("python", 0, "WARNING: Rust archive download failed; Python rollback continues\n"),
        ("rust", 1, "Rust archive download failed\n"),
    ],
)
def test_a_failed_download_removes_the_partial_upload(
    curl: Callable[[], list[str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    impl: str,
    code: int,
    warning: str,
) -> None:
    monkeypatch.setenv("FAKE_CURL_FAIL", "1")
    upload = tmp_path / ".upload-1.2.3.tar.gz"
    result = host_run(upload, impl, "install", "--upload", str(upload))
    assert result.returncode == code
    assert result.stdout == "failed download\n"
    # curl's own error line comes first; the script adds exactly one line.
    assert result.stderr.endswith(warning)
    assert result.stderr.count("\n") == 2
    assert not upload.exists()
    assert curl() == [
        f"--fail --silent --show-error --location --connect-timeout 15 --max-time 120 --output {upload} {URL}"
    ]


def run_inline(
    monkeypatch: pytest.MonkeyPatch, upload: Path, impl: str, *installer_args: str
) -> tuple[int | str | None, list[list[str]], list[int]]:
    """Run the script in-process; ``/usr/bin/python3`` becomes this interpreter.

    Returns the exit code, each command and how much of stdin was read when it started.
    """

    calls: list[list[str]] = []
    read: list[int] = []
    real_run = subprocess.run

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        calls.append(list(args))
        read.append(stdin.tell())
        if args[0] == "/usr/bin/python3":
            args = [sys.executable, *args[1:]]
        return real_run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    stdin = io.StringIO(INSTALLER)
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "argv", ["-c", str(upload), URL, impl, *installer_args])
    with pytest.raises(SystemExit) as exit_info:
        runpy.run_path(str(SCRIPT), run_name="__main__")
    return exit_info.value.code, calls, read


@pytest.mark.parametrize("impl", ["python", "rust"])
def test_a_complete_download_runs_the_installer_with_its_arguments(
    curl: Callable[[], list[str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    impl: str,
) -> None:
    upload = tmp_path / ".upload-1.2.3.tar.gz"
    args = ("install", "--name", "mailgun-relay", "--upload", str(upload))
    code, calls, read = run_inline(monkeypatch, upload, impl, *args)
    assert read == [len(INSTALLER), len(INSTALLER)]
    # The installer's exit status is the script's.
    assert code == 7
    assert [call[0] for call in calls] == ["curl", "/usr/bin/python3"]
    assert calls[1] == ["/usr/bin/python3", "-I", "-", *args]
    out = capfd.readouterr().out
    assert out == "installer " + " ".join(args) + " complete archive bytes\n"
    assert upload.read_bytes() == b"complete archive bytes"


@pytest.mark.parametrize(("impl", "expected"), [("python", 0), ("rust", 1)])
def test_a_failed_download_reads_the_whole_installer_and_never_starts_it(
    curl: Callable[[], list[str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, impl: str, expected: int
) -> None:
    monkeypatch.setenv("FAKE_CURL_FAIL", "1")
    upload = tmp_path / ".upload.tar.gz"
    code, calls, read = run_inline(monkeypatch, upload, impl, "install")
    assert code == expected
    assert [call[0] for call in calls] == ["curl"]
    assert not upload.exists()
    # stdin was read completely before curl started: an early exit must not cut
    # off the transfer while pyinfra is still writing the installer.
    assert read == [len(INSTALLER)]
