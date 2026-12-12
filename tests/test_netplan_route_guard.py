"""Execute the rendered timer guard with isolated network and systemd facts."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from ops_deploy.infra.netplan.config import NetplanConfig, NetplanInterface, NetplanRoute, NetplanRouteGuard
from ops_deploy.infra.netplan.render import render

GATEWAY = "192.0.2.17"
STATIC = {"gateway": GATEWAY, "dev": "eth0", "protocol": "static"}
WRONG = {**STATIC, "gateway": "192.0.2.99"}


def run_guard(tmp: Path, cfg: NetplanConfig, *, carrier: bool = True) -> tuple[int, list[str]]:
    for interface in cfg.interfaces:
        directory = tmp / interface.name
        directory.mkdir()
        (directory / "carrier").write_text(str(int(carrier)))
    commands = {
        "ip": """case "$*" in
        '-j -4 route show default') cat routes ;;
        '-4 route show default dev eth'[01]) echo "default dev ${6}" ;;
        *) exit 2 ;;
        esac""",
        "networkctl": """case "$1" in
        status) cat setup ;;
        reconfigure) cp recovered routes && echo '{"AdministrativeState":"configured"}' > setup ;;
        *) exit 2 ;;
        esac""",
        "logger": ":",
        "systemctl": "exit 2",
        "sleep": "if test -f later; then cp later routes; fi; if test -f later-setup; then mv later-setup setup; fi",
        "install": ":",
        "flock": ":",
    }
    if not (tmp / "setup").exists():
        (tmp / "setup").write_text(json.dumps({"AdministrativeState": "configured"}))
    for name, body in commands.items():
        path = tmp / name
        path.write_text(f'#!/bin/sh\necho "{name} $*" >> calls\n{body}\n')
        path.chmod(0o700)
    script = render(cfg, "netplan-route-guard.sh").replace("/sys/class/net", str(tmp))
    script = script.replace("/run/netplan-route-guard/lock", str(tmp / "lock"))
    result = subprocess.run(
        ["bash", "-c", script], cwd=tmp, env={**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}"}, timeout=10
    )
    return result.returncode, (tmp / "calls").read_text().splitlines()


def strict_config() -> NetplanConfig:
    interface = NetplanInterface(
        name="eth0", dhcp4=False, addresses=("192.0.2.21/24",), routes=(NetplanRoute(to="0.0.0.0/0", via=GATEWAY),)
    )
    return NetplanConfig(
        interfaces=(interface,),
        single_static_default=True,
        route_guard=NetplanRouteGuard(enabled=True, interfaces=("eth0",)),
    )


@pytest.mark.parametrize(
    ("routes", "later", "carrier", "status", "probes"),
    [
        ([STATIC], None, True, 0, 1),
        ([WRONG], None, True, 1, 2),
        ([STATIC, {**STATIC, "dev": "eth1"}], None, True, 1, 2),
        ([{**STATIC, "protocol": "dhcp"}], None, True, 1, 2),
        ([{**STATIC, "dev": "eth1"}], None, True, 1, 2),
        ([WRONG], [STATIC], True, 0, 2),
        ([WRONG], [], True, 1, 2),
        ([WRONG], None, False, 0, 0),
    ],
)
def test_strict_timer(
    tmp_path: Path,
    routes: list[dict[str, str]],
    later: list[dict[str, str]] | None,
    carrier: bool,
    status: int,
    probes: int,
) -> None:
    cfg = strict_config()
    (tmp_path / "routes").write_text(json.dumps(routes))
    if later is not None:
        (tmp_path / "later").write_text(json.dumps(later))
    code, calls = run_guard(tmp_path, cfg, carrier=carrier)
    assert code == status
    probe = "ip -j -4 route show default"
    expected_calls = {0: [], 1: [probe], 2: [probe, "sleep 5", probe]}
    assert [call for call in calls if call.startswith(("ip ", "sleep "))] == expected_calls[probes]
    assert not any(call.startswith(("networkctl reconfigure", "systemctl ")) for call in calls)
    if status:
        assert any(call.startswith("logger ") and f"via {GATEWAY} dev eth0" in call for call in calls)
    if not carrier:
        assert not any(call.startswith("networkctl ") for call in calls)


def test_general_timer_checks_each_interface_separately(tmp_path: Path) -> None:
    names = ("eth0", "eth1")
    cfg = NetplanConfig(
        interfaces=tuple(NetplanInterface(name=name, dhcp4=True) for name in names),
        route_guard=NetplanRouteGuard(enabled=True, interfaces=names),
    )
    code, calls = run_guard(tmp_path, cfg)
    assert code == 0
    assert [call for call in calls if call.startswith("ip ")] == [
        f"ip -4 route show default dev {name}" for name in names
    ]
    assert not any(call.startswith(("networkctl reconfigure", "systemctl ", "sleep ")) for call in calls)


@pytest.mark.parametrize("setup_path", ["setup", "later-setup"])
def test_failed_setup_recovery_returns_verified_result(tmp_path: Path, setup_path: str) -> None:
    (tmp_path / setup_path).write_text(json.dumps({"AdministrativeState": "failed"}))
    (tmp_path / "routes").write_text(json.dumps([WRONG]))
    (tmp_path / "recovered").write_text(json.dumps([STATIC]))
    code, calls = run_guard(tmp_path, strict_config())
    assert code == 0
    assert calls.count("networkctl reconfigure eth0") == 1
    assert any("recovered eth0" in call for call in calls)
