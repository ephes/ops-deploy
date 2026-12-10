"""The Postfix host scripts of the mail stack, run locally against a fake ``postmap``/``postconf``.

``mail_postfix_maps.py`` decides whether the role's hash maps are rebuilt (and
leaves the restart marker first); ``mail_postfix_health.py`` checks the actual
Postfix master. Both run on the host as ``python3 -I -c <script>``; the nspawn
harness in ``tests/integration/mail_core`` covers them against real Postfix.
These tests pin their decisions without a host or Docker. The scripts
themselves stay byte for byte what the harness checked.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import runpy
import shlex
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).parents[1] / "src/ops_deploy/services"
MAPS = ROOT / "_mail_postfix/files/mail_postfix_maps.py"
HEALTH = ROOT / "_mail_postfix/files/mail_postfix_health.py"
MARKER = "/var/lib/ops-deploy/mail-core/postfix.reload"
MAPS_WITHHELD = "Mail Postfix map operation failed; protected details withheld\n"
HEALTH_WITHHELD = "Actual Postfix master process check failed\n"
# Synthetic credential only: map sources hold relay passwords on hosts.
SECRET = "relay-user:synthetic-map-secret"

# A stand-in for ``postmap``: ``-s hash:<path>`` lists ``<path>.db`` (kept as
# a plain listing), ``postmap <path>`` compiles the source the way the real
# tool keys it (first field lowercased). FAKE_POSTMAP_MODE breaks either step.
# Compiling fails unless the restart marker was left first (FAKE_POSTMAP_MARKER).
FAKE_POSTMAP = """\
import os, pathlib, sys
mode = os.environ.get("FAKE_POSTMAP_MODE", "")
with open(os.environ["FAKE_POSTMAP_LOG"], "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
if sys.argv[1] == "-s":
    if mode == "list-error":
        sys.exit(1)
    if mode == "list-stderr":
        print("postmap: warning: something", file=sys.stderr)
    sys.stdout.write(pathlib.Path(sys.argv[2].removeprefix("hash:") + ".db").read_text())
    sys.exit(0)
source = pathlib.Path(sys.argv[1])
if not os.path.exists(os.environ["FAKE_POSTMAP_MARKER"]):
    sys.exit(3)
if mode == "compile-error":
    sys.exit(1)
lines = []
for line in source.read_text().splitlines():
    if line.strip() and not line.lstrip().startswith("#"):
        key, value = line.split(None, 1)
        lines.append(key.lower() + "\\t" + value.strip() + "\\n")
if mode == "compile-stale":
    lines = lines[:-1]
pathlib.Path(str(source) + ".db").write_text("".join(lines))
"""


def install_tool(bin_dir: Path, name: str, body: str) -> None:
    """A stand-in command: a sh launcher, so an interpreter path with spaces still runs."""

    script = bin_dir / (name + ".py")
    script.write_text(body)
    tool = bin_dir / name
    tool.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(script))} "$@"\n')
    tool.chmod(0o755)


def module(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location("owned_" + path.stem, path)
    assert spec is not None
    assert spec.loader is not None
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


@pytest.fixture
def maps() -> ModuleType:
    return module(MAPS)


@pytest.fixture
def postmap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[], list[str]]:
    """Put the fake ``postmap`` first on PATH; returns a reader of its calls."""

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    install_tool(bin_dir, "postmap", FAKE_POSTMAP)
    log = tmp_path / "postmap.log"
    log.touch()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_POSTMAP_LOG", str(log))
    monkeypatch.setenv("FAKE_POSTMAP_MARKER", str(tmp_path / "marker-left"))
    monkeypatch.delenv("FAKE_POSTMAP_MODE", raising=False)
    return lambda: log.read_text().splitlines()


def source(tmp_path: Path, text: str = f"[smtp.example.test]:587 {SECRET}\n") -> Path:
    path = tmp_path / "relay_password"
    path.write_text(text)
    return path


def compiled(path: Path, listing: str) -> None:
    Path(str(path) + ".db").write_text(listing)


def record_markers(maps: ModuleType, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Replace ``remember``: record the marker and leave the file the fake ``postmap`` checks."""

    remembered: list[str] = []

    def remember(marker: str) -> None:
        remembered.append(marker)
        Path(os.environ["FAKE_POSTMAP_MARKER"]).touch()

    monkeypatch.setattr(maps, "remember", remember)
    return remembered


def run_main(maps: ModuleType, monkeypatch: pytest.MonkeyPatch, action: str, payload: dict[str, Any]) -> list[str]:
    """Run ``main()`` in-process; ``remember`` is recorded instead of touching /var/lib."""

    remembered = record_markers(maps, monkeypatch)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.setattr(sys, "argv", ["mail_postfix_maps.py", action])
    maps.main()
    return remembered


# --- source lines ---------------------------------------------------------------


def test_source_entries_skip_comments_and_blank_lines_and_lowercase_keys(maps: ModuleType) -> None:
    text = "# relay credentials\n\n   \n  # indented comment\n[SMTP.Example.TEST]:587   user:pass  \n"
    assert maps.source_entries(text) == {"[smtp.example.test]:587": "user:pass"}


def test_source_entries_keep_the_value_after_the_first_whitespace(maps: ModuleType) -> None:
    assert maps.source_entries("key a value with spaces\n") == {"key": "a value with spaces"}


@pytest.mark.parametrize(
    "text",
    [
        "key value\nKEY other\n",  # duplicate key, case-insensitively
        "key value\n  continued\n",  # continuation line: not a simple map
        "\tkey value\n",  # leading whitespace
        "lonely-key\n",  # no value
    ],
)
def test_source_entries_refuse_what_the_role_never_writes(maps: ModuleType, text: str) -> None:
    with pytest.raises(ValueError, match=r"role map source format|duplicate role map key"):
        maps.source_entries(text)


# --- current(): source and compiled map -------------------------------------------


def test_current_is_false_without_a_compiled_map(
    maps: ModuleType, postmap: Callable[[], list[str]], tmp_path: Path
) -> None:
    assert maps.current(source(tmp_path)) is False
    assert postmap() == []


def test_current_compares_the_native_listing_with_the_source(
    maps: ModuleType, postmap: Callable[[], list[str]], tmp_path: Path
) -> None:
    path = source(tmp_path)
    compiled(path, f"[smtp.example.test]:587\t{SECRET}\n")
    assert maps.current(path) is True
    compiled(path, "[smtp.example.test]:587\trelay-user:old-secret\n")
    assert maps.current(path) is False
    assert postmap() == [f"-s hash:{path}", f"-s hash:{path}"]


@pytest.mark.parametrize("mode", ["list-error", "list-stderr"])
def test_current_refuses_a_failed_or_noisy_listing(
    maps: ModuleType, postmap: Callable[[], list[str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    path = source(tmp_path)
    compiled(path, f"[smtp.example.test]:587\t{SECRET}\n")
    monkeypatch.setenv("FAKE_POSTMAP_MODE", mode)
    with pytest.raises(RuntimeError, match="native Postfix map inspection failed"):
        maps.current(path)


def test_current_refuses_relative_and_traversing_paths(maps: ModuleType, tmp_path: Path) -> None:
    source(tmp_path)
    with pytest.raises(ValueError, match="invalid role map source"):
        maps.current(Path("relay_password"))
    with pytest.raises(ValueError, match="invalid role map source"):
        maps.current(tmp_path / "sub" / ".." / "relay_password")


def test_current_refuses_a_symlinked_source(maps: ModuleType, postmap: Callable[[], list[str]], tmp_path: Path) -> None:
    target = source(tmp_path)
    link = tmp_path / "linked_password"
    link.symlink_to(target)
    with pytest.raises(ValueError, match="invalid role map source"):
        maps.current(link)
    directory = tmp_path / "a_directory"
    directory.mkdir()
    with pytest.raises(ValueError, match="invalid role map source"):
        maps.current(directory)
    assert postmap() == []


def test_current_refuses_a_compiled_map_that_is_no_regular_file(
    maps: ModuleType, postmap: Callable[[], list[str]], tmp_path: Path
) -> None:
    path = source(tmp_path)
    elsewhere = tmp_path / "elsewhere.db"
    elsewhere.write_text(f"[smtp.example.test]:587\t{SECRET}\n")
    Path(str(path) + ".db").symlink_to(elsewhere)
    with pytest.raises(ValueError, match="invalid compiled role map"):
        maps.current(path)
    assert postmap() == []


# --- main(): check and apply --------------------------------------------------------


def test_check_reports_pending_and_current_without_compiling(
    maps: ModuleType,
    postmap: Callable[[], list[str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = source(tmp_path)
    payload = {"paths": [str(path)], "restart_marker": MARKER}
    assert run_main(maps, monkeypatch, "check", payload) == []
    assert capsys.readouterr().out == "pending\n"
    compiled(path, f"[smtp.example.test]:587\t{SECRET}\n")
    assert run_main(maps, monkeypatch, "check", payload) == []
    assert capsys.readouterr().out == "current\n"
    assert all(call.startswith("-s ") for call in postmap())


def test_apply_leaves_the_marker_then_compiles_only_pending_maps(
    maps: ModuleType,
    postmap: Callable[[], list[str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pending = source(tmp_path)
    fresh = tmp_path / "sender_relay"
    fresh.write_text("sender@example.test [smtp.example.test]:587\n")
    compiled(fresh, "sender@example.test\t[smtp.example.test]:587\n")
    payload = {"paths": [str(pending), str(fresh)], "restart_marker": MARKER}
    # The fake postmap refuses to compile unless the marker is already there.
    assert run_main(maps, monkeypatch, "apply", payload) == [MARKER]
    assert capsys.readouterr().out == ""
    assert f"{pending}" in postmap()
    assert f"{fresh}" not in postmap()
    assert maps.current(pending) is True
    # Nothing pending: no marker, no compilation.
    before = len(postmap())
    assert run_main(maps, monkeypatch, "apply", payload) == []
    assert [call for call in postmap()[before:] if not call.startswith("-s ")] == []


@pytest.mark.parametrize("mode", ["compile-error", "compile-stale"])
def test_apply_refuses_a_compilation_that_does_not_end_current(
    maps: ModuleType,
    postmap: Callable[[], list[str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    path = source(tmp_path, f"[smtp.example.test]:587 {SECRET}\n[backup.example.test]:587 other:secret\n")
    monkeypatch.setenv("FAKE_POSTMAP_MODE", mode)
    remembered = record_markers(maps, monkeypatch)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"paths": [str(path)], "restart_marker": MARKER})))
    monkeypatch.setattr(sys, "argv", ["mail_postfix_maps.py", "apply"])
    with pytest.raises(RuntimeError, match="native Postfix map compilation failed"):
        maps.main()
    # The marker came first: a retry after the failure still restarts Postfix.
    assert remembered == [MARKER]
    assert str(path) in postmap()


def test_an_unknown_action_is_refused(maps: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="invalid map action"):
        run_main(maps, monkeypatch, "rebuild", {"paths": [], "restart_marker": MARKER})


# --- marker paths ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "marker",
    [
        "/var/lib/ops-deploy/mail-core/postfix.restart.extra",
        "/var/lib/ops-deploy/mail-core/Postfix.reload",
        "/var/lib/ops-deploy/mail-core/postfix.stop",
        "/var/lib/ops-deploy/mail-core/../postfix.reload",
        "/var/lib/ops-deploy/mail-core/sub/postfix.reload",
        "/tmp/postfix.reload",
        "var/lib/ops-deploy/mail-core/postfix.reload",
        "/var/lib/ops-deploy/mail-core/-postfix.reload",
    ],
)
def test_remember_refuses_markers_outside_the_mail_core_state(
    maps: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, marker: str
) -> None:
    monkeypatch.setattr(maps, "Path", lambda value: tmp_path / value.lstrip("/"))
    with pytest.raises(ValueError, match="invalid map restart marker"):
        maps.remember(marker)
    assert not (tmp_path / "var").exists()


@pytest.mark.parametrize("marker", [MARKER, "/var/lib/ops-deploy/mail-core/postfix-backend.restart"])
def test_remember_creates_a_private_marker_and_keeps_an_existing_one(
    maps: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, marker: str
) -> None:
    monkeypatch.setattr(maps, "Path", lambda value: tmp_path / value.lstrip("/"))
    maps.remember(marker)
    created = tmp_path / marker.lstrip("/")
    assert stat.S_IMODE(created.stat().st_mode) == 0o600 & ~current_umask()
    assert stat.S_IMODE(created.parent.stat().st_mode) == 0o700 & ~current_umask()
    created.write_text("kept")
    maps.remember(marker)
    assert created.read_text() == "kept"


def test_remember_does_not_follow_a_symlinked_marker(
    maps: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(maps, "Path", lambda value: tmp_path / value.lstrip("/"))
    created = tmp_path / MARKER.lstrip("/")
    created.parent.mkdir(parents=True)
    victim = tmp_path / "victim"
    created.symlink_to(victim)
    with pytest.raises(OSError):  # noqa: PT011 - ELOOP is the platform's refusal
        maps.remember(MARKER)
    assert not victim.exists()


def current_umask() -> int:
    mask = os.umask(0)
    os.umask(mask)
    return mask


# --- as the host runs it ----------------------------------------------------------------


def host_run(script: Path, *args: str, stdin: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-c", script.read_text(), *args],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_host_run_checks_a_map_through_the_real_entry_point(postmap: Callable[[], list[str]], tmp_path: Path) -> None:
    path = source(tmp_path)
    compiled(path, f"[smtp.example.test]:587\t{SECRET}\n")
    result = host_run(MAPS, "check", stdin=json.dumps({"paths": [str(path)], "restart_marker": MARKER}))
    assert (result.returncode, result.stdout, result.stderr) == (0, "current\n", "")


@pytest.mark.parametrize(
    ("args", "payload"),
    [
        (("check",), "not json " + SECRET),
        (("check",), json.dumps({"paths": ["relative/" + SECRET], "restart_marker": MARKER})),
        (("apply",), json.dumps({"paths": ["/nonexistent/" + SECRET], "restart_marker": MARKER})),
        (("rebuild",), json.dumps({"paths": [], "restart_marker": MARKER})),
    ],
)
def test_host_run_failures_print_only_the_withheld_line(
    postmap: Callable[[], list[str]], args: tuple[str, ...], payload: str
) -> None:
    result = host_run(MAPS, *args, stdin=payload)
    assert (result.returncode, result.stdout, result.stderr) == (1, "", MAPS_WITHHELD)


def test_host_run_does_not_echo_a_duplicate_source_line(postmap: Callable[[], list[str]], tmp_path: Path) -> None:
    path = source(tmp_path, f"key {SECRET}\nKEY {SECRET}\n")
    result = host_run(MAPS, "check", stdin=json.dumps({"paths": [str(path)], "restart_marker": MARKER}))
    assert (result.returncode, result.stdout, result.stderr) == (1, "", MAPS_WITHHELD)


# --- the Postfix master check ------------------------------------------------------------


def run_health(
    monkeypatch: pytest.MonkeyPatch,
    settings: dict[str, tuple[int, str, str]],
    *,
    exe: str = "/usr/lib/postfix/sbin/master",
    alive: bool = True,
) -> list[tuple[str, Any]]:
    """Run the health script in-process with ``postconf``, ``/proc`` and ``kill`` faked."""

    calls: list[tuple[str, Any]] = []

    def postconf(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(("postconf", args))
        assert args[:2] == ["postconf", "-h"]
        code, out, err = settings[args[2]]
        return subprocess.CompletedProcess(args, code, out, err)

    def readlink(path: str) -> str:
        calls.append(("readlink", path))
        return exe

    def kill(pid: int, signal: int) -> None:
        calls.append(("kill", (pid, signal)))
        if not alive:
            raise ProcessLookupError(pid)

    monkeypatch.setattr(subprocess, "run", postconf)
    monkeypatch.setattr(os, "readlink", readlink)
    monkeypatch.setattr(os, "kill", kill)
    runpy.run_path(str(HEALTH), run_name="__main__")
    return calls


def pid_file(directory: Path, content: str = "  4321\n") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "master.pid").write_text(content)
    return directory


def test_health_accepts_the_live_master_from_an_absolute_pid_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pids = pid_file(tmp_path / "pid")
    calls = run_health(monkeypatch, {"process_id_directory": (0, f"{pids}\n", "")})
    assert calls == [
        ("postconf", ["postconf", "-h", "process_id_directory"]),
        ("readlink", "/proc/4321/exe"),
        ("kill", (4321, 0)),
    ]
    assert capsys.readouterr() == ("", "")


def test_health_resolves_a_relative_pid_directory_under_the_queue(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pid_file(tmp_path / "spool" / "pid")
    calls = run_health(
        monkeypatch,
        {"process_id_directory": (0, "pid\n", ""), "queue_directory": (0, f"{tmp_path / 'spool'}\n", "")},
    )
    assert ("postconf", ["postconf", "-h", "queue_directory"]) in calls
    assert ("kill", (4321, 0)) in calls


@pytest.mark.parametrize(
    ("settings", "pid", "exe", "alive"),
    [
        ({"process_id_directory": (1, "", "")}, "4321", "/usr/lib/postfix/sbin/master", True),
        ({"process_id_directory": (0, "{pids}", "postconf: warning")}, "4321", "/usr/lib/postfix/sbin/master", True),
        ({"process_id_directory": (0, "{pids}", "")}, "1", "/usr/lib/postfix/sbin/master", True),
        ({"process_id_directory": (0, "{pids}", "")}, "not-a-pid", "/usr/lib/postfix/sbin/master", True),
        ({"process_id_directory": (0, "{pids}", "")}, "4321", "/usr/sbin/sshd", True),
        ({"process_id_directory": (0, "{pids}", "")}, "4321", "/usr/lib/postfix/sbin/master", False),
        ({"process_id_directory": (0, "{missing}", "")}, "4321", "/usr/lib/postfix/sbin/master", True),
    ],
)
def test_health_failures_exit_with_the_fixed_line(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    settings: dict[str, tuple[int, str, str]],
    pid: str,
    exe: str,
    alive: bool,
) -> None:
    pids = pid_file(tmp_path / "pid", pid + "\n")
    resolved = {
        name: (code, out.format(pids=pids, missing=tmp_path / "missing"), err)
        for name, (code, out, err) in settings.items()
    }
    with pytest.raises(SystemExit) as exit_info:
        run_health(monkeypatch, resolved, exe=exe, alive=alive)
    assert exit_info.value.code == 1
    assert capsys.readouterr() == ("", HEALTH_WITHHELD)
