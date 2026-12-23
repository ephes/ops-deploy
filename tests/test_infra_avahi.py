"""avahi: the allow-interfaces line of the packaged avahi-daemon.conf."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from ops_deploy.infra.avahi import CONF, SERVICE, AvahiConfig, deploy_avahi
from ops_deploy.testing import run_deploy_fake
from tests import fakehost

PACKAGED = """[server]
#host-name=foo
use-ipv4=yes
use-ipv6=yes
#allow-interfaces=eth0
#deny-interfaces=eth1
ratelimit-burst=1000

[publish]
publish-workstation=no
"""
RESTRICTED = PACKAGED.replace("#allow-interfaces=eth0", "allow-interfaces=enp4s0")
LAN = AvahiConfig(allow_interfaces=("enp4s0",))
RESTART = f"systemctl restart {SERVICE}"


def interface(name: str) -> dict[str, Any]:
    # As on a real host: the entry is a symlink into /sys/devices.
    path = f"/sys/class/net/{name}"
    return {**fakehost.symlink(path, f"../../devices/{name}"), f"test -d {path} ": ["present"]}


def host(content: str, *, running: bool = True) -> dict[str, Any]:
    return {
        **fakehost.UBUNTU,
        **fakehost.service(SERVICE, running=running, enabled=running),
        **fakehost.file(CONF, content),
        **fakehost.directory("/etc/avahi"),
        **interface("enp4s0"),
    }


@pytest.mark.parametrize(
    ("cfg", "before", "after"), [(LAN, PACKAGED, RESTRICTED), (AvahiConfig(), RESTRICTED, PACKAGED)]
)
def test_a_changed_line_is_written_and_restarts_avahi_once(cfg: AvahiConfig, before: str, after: str) -> None:
    run = run_deploy_fake(deploy_avahi, cfg, responses=host(before))
    assert run.succeeded, run.error
    assert run.uploaded_paths == [CONF]
    assert run.written(CONF) == after.encode()
    assert [c for c in run.executed_commands if c.startswith("systemctl")] == [RESTART]


@pytest.mark.parametrize(("cfg", "content"), [(LAN, RESTRICTED), (AvahiConfig(), PACKAGED)])
def test_a_converged_host_changes_nothing(cfg: AvahiConfig, content: str) -> None:
    run = run_deploy_fake(deploy_avahi, cfg, responses=host(content))
    assert run.succeeded, run.error
    assert run.changed_ops == []
    assert run.executed_commands == []


def test_a_stopped_avahi_stays_stopped() -> None:
    run = run_deploy_fake(deploy_avahi, LAN, responses=host(PACKAGED, running=False))
    assert run.succeeded, run.error
    assert run.written(CONF) == RESTRICTED.encode()
    assert not [c for c in run.executed_commands if c.startswith("systemctl")]


def test_several_interfaces_share_the_line() -> None:
    cfg = AvahiConfig(allow_interfaces=("enp4s0", "wlan0"))
    responses = {**host(PACKAGED), **interface("wlan0")}
    run = run_deploy_fake(deploy_avahi, cfg, responses=responses)
    assert b"\nallow-interfaces=enp4s0,wlan0\n" in run.written(CONF)


@pytest.mark.parametrize(
    ("cfg", "content", "message"),
    [
        (AvahiConfig(allow_interfaces=("eth9",)), PACKAGED, "no interface eth9"),
        (LAN, PACKAGED.replace("#allow-interfaces=eth0\n", ""), "found 0"),
        (LAN, PACKAGED + "allow-interfaces=eth1\n", "found 2"),
    ],
)
def test_refusals_change_nothing(cfg: AvahiConfig, content: str, message: str) -> None:
    run = run_deploy_fake(deploy_avahi, cfg, responses=host(content))
    assert not run.succeeded
    assert message in str(run.error)
    assert run.executed_commands == []


@pytest.mark.parametrize("name", ["", "a,b", "eth0\n[publish]", "../eth0", "x" * 16])
def test_interface_names_are_plain(name: str) -> None:
    with pytest.raises(ValidationError):
        AvahiConfig(allow_interfaces=(name,))
