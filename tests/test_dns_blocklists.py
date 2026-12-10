"""Run the deployed Bash script with synthetic downloads and a recording systemctl."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from ops_deploy.services.dns.config import DnsConfig
from ops_deploy.services.dns.render import render, role_vars

URLS = ("https://fixture.invalid/hosts", "https://fixture.invalid/filter")
RULES = ("custom.example",)
OLD = b'# preserved bytes\nlocal-zone: "old.example" always_nxdomain\n'
Update = Callable[[DnsConfig, str], subprocess.CompletedProcess[str]]


@pytest.fixture
def update(tmp_path: Path) -> Update:
    commands = tmp_path / "bin"
    commands.mkdir()
    for name, body in {
        "curl": 'set -eu\ncp "${2##*/}" "$4"',
        "chown": 'test "$1" = unbound:unbound',
        "systemctl": (
            'set -eu\nif [ "$1" = is-active ]; then\n'
            '  test "$2" = --quiet && test "$3" = unbound && test "$MODE" != inactive\n  exit $?\nfi\n'
            'test "$2" = unbound\necho "$1" >> calls\n'
            "cat state/blocklist.conf >> \"seen-$(wc -l < calls | tr -d ' ')\"\n"
            'case "$MODE:$1" in\n'
            "  *:reload|ok:restart|inactive:restart) exit 0 ;;\n"
            "  recover:restart) cmp -s old state/blocklist.conf ;;\n"
            "  *) exit 1 ;;\nesac"
        ),
    }.items():
        command = commands / name
        command.write_text("#!/bin/sh\n" + body + "\n")
        command.chmod(0o755)
    (tmp_path / "state").mkdir()
    (tmp_path / "old").write_bytes(OLD)
    (tmp_path / "state/blocklist.conf").write_bytes(OLD)
    (tmp_path / "hosts").write_text("127.0.0.1 hosts.example\n0.0.0.0 custom.example\n")
    (tmp_path / "filter").write_text("! marker\n||filter.example^\n")

    def run(config: DnsConfig, mode: str) -> subprocess.CompletedProcess[str]:
        variables = role_vars(config, "192.0.2.1", "100.64.0.1", 2)
        variables["dns_unbound_blocklist_dir"] = str(tmp_path / "state")
        return subprocess.run(
            ["bash"],
            input=render("update-blocklists.sh.j2", variables),
            cwd=tmp_path,
            env={**os.environ, "PATH": f"{commands}:{os.environ['PATH']}", "MODE": mode},
            capture_output=True,
            text=True,
            timeout=10,
        )

    return run


@pytest.mark.parametrize("second", [None, "", "! comment\n127.0.0.1 localhost\n"])
def test_failed_source_keeps_active_file(tmp_path: Path, update: Update, second: str | None) -> None:
    source = tmp_path / "filter"
    if second is None:
        source.unlink()
    else:
        source.write_text(second)
    result = update(DnsConfig(blocklists=URLS, custom_blocked_domains=RULES), "ok")
    assert result.returncode != 0
    assert "filter" in result.stderr
    assert (tmp_path / "state/blocklist.conf").read_bytes() == OLD
    assert not (tmp_path / "calls").exists()


def test_complete_candidate(tmp_path: Path, update: Update) -> None:
    result = update(DnsConfig(blocklists=URLS, custom_blocked_domains=(*RULES, "local.example")), "ok")
    assert result.returncode == 0, result.stderr
    expected = "".join(
        f'local-zone: "{domain}.example" always_nxdomain\n' for domain in ("custom", "filter", "hosts", "local")
    )
    assert (tmp_path / "state/blocklist.conf").read_text() == (tmp_path / "seen-1").read_text() == expected
    assert (tmp_path / "calls").read_text().splitlines() == ["restart"]
    assert (tmp_path / "state/blocklist.conf.backup").read_bytes() == OLD


@pytest.mark.parametrize("mode", ["recover", "fail"])
def test_activation_failure_restores_and_restarts(tmp_path: Path, update: Update, mode: str) -> None:
    # A signal-only reload would report success even with this invalid DNS label.
    (tmp_path / "filter").write_text(f"||{'x' * 64}.example^\n")
    result = update(DnsConfig(blocklists=URLS), mode)
    assert result.returncode != 0
    assert "successfully" not in result.stdout
    assert "rolling back" in result.stderr
    assert ("restored blocklist failed" in result.stderr) == (mode == "fail")
    assert (tmp_path / "calls").read_text().splitlines() == ["restart", "restart"]
    assert (tmp_path / "seen-1").read_bytes() != OLD
    assert (tmp_path / "state/blocklist.conf").read_bytes() == (tmp_path / "seen-2").read_bytes() == OLD


def test_failed_first_activation_discards_candidate(tmp_path: Path, update: Update) -> None:
    active = tmp_path / "state/blocklist.conf"
    active.unlink()
    (tmp_path / "state/blocklist.conf.backup").write_bytes(b"stale")
    result = update(DnsConfig(blocklists=URLS), "fail")
    assert result.returncode != 0
    assert not active.exists()
    assert (tmp_path / "calls").read_text().splitlines() == ["restart"]


@pytest.mark.parametrize("rules", [RULES, ()])
def test_local_only(tmp_path: Path, update: Update, rules: tuple[str, ...]) -> None:
    result = update(DnsConfig(blocklists=(), custom_blocked_domains=rules), "ok")
    active = (tmp_path / "state/blocklist.conf").read_bytes()
    if rules:
        assert result.returncode == 0, result.stderr
        assert active == b'local-zone: "custom.example" always_nxdomain\n'
    else:
        assert result.returncode != 0
        assert active == OLD
        assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize("mode", ["ok", "inactive"])
def test_repeat_with_identical_list(tmp_path: Path, update: Update, mode: str) -> None:
    config = DnsConfig(blocklists=(), custom_blocked_domains=RULES)
    assert update(config, "ok").returncode == 0
    active = tmp_path / "state/blocklist.conf"
    previous_inode = active.stat().st_ino
    result = update(config, mode)
    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "calls").read_text().splitlines()
    if mode == "ok":
        assert calls == ["restart"]
        assert active.stat().st_ino == previous_inode
        assert (tmp_path / "state/blocklist.conf.backup").read_bytes() == OLD
    else:
        assert calls == ["restart", "restart"]


@pytest.mark.parametrize("mode", ["ok", "recover"])
def test_retry_interrupted_activation(tmp_path: Path, update: Update, mode: str) -> None:
    config = DnsConfig(blocklists=(), custom_blocked_domains=RULES)
    state = tmp_path / "state"
    # Installed candidate, running resolver still using OLD, no readiness acknowledgement.
    candidate = b'local-zone: "custom.example" always_nxdomain\n'
    (state / "blocklist.conf").write_bytes(candidate)
    (state / "blocklist.conf.backup").write_bytes(OLD)
    pending = state / "blocklist.activation-pending"
    pending.touch()
    result = update(config, mode)
    assert (tmp_path / "seen-1").read_bytes() == candidate
    assert (state / "blocklist.conf.backup").read_bytes() == OLD
    assert not pending.exists()
    if mode == "ok":
        assert result.returncode == 0
        assert (state / "blocklist.conf").read_bytes() == candidate
    else:
        assert result.returncode != 0
        assert (state / "blocklist.conf").read_bytes() == (tmp_path / "seen-2").read_bytes() == OLD
