"""interface_name_pins against the fake connector: first run, converged run, drift and refusals."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from ops_deploy.base import InterfaceNamePin, InterfaceNamePinsConfig, deploy_interface_name_pins
from ops_deploy.base.interface_name_pins import LINK_DIR, UPDATE_INITRAMFS, interfaces_by_mac, link_path, render_link
from ops_deploy.testing import FakeRun, run_deploy_fake
from tests.fakehost import LINUX, directory, file

P = "Interface name pins | "
COMMENT = ("Pin the 10 GbE port name to its permanent MAC.", "", "Copied into the initramfs by the udev hook.")
PIN_0 = InterfaceNamePin(
    file="10-host-enp1s0f0.link", name="enp1s0f0", permanent_mac="90:e2:ba:00:00:68", comment=COMMENT
)
PIN_1 = InterfaceNamePin(file="10-host-enp1s0f1.link", name="enp1s0f1", permanent_mac="90:e2:ba:00:00:69")
CFG = InterfaceNamePinsConfig(pins=(PIN_0, PIN_1))
IP_LINK = [
    "1: lo: <LOOPBACK,UP,LOWER_UP> mtu 65536 qdisc noqueue state UNKNOWN mode DEFAULT group default qlen 1000\\"
    "    link/loopback 00:00:00:00:00:00 brd 00:00:00:00:00:00",
    "4: enp1s0f0: <BROADCAST,MULTICAST> mtu 1500 qdisc noop state DOWN mode DEFAULT group default qlen 1000\\"
    "    link/ether 90:e2:ba:00:00:68 brd ff:ff:ff:ff:ff:ff",
    "5: enp1s0f1: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc mq state UP mode DEFAULT group default qlen 1000\\"
    "    link/ether 90:e2:ba:00:00:69 brd ff:ff:ff:ff:ff:ff",
    "7: tailscale0: <POINTOPOINT,MULTICAST,NOARP,UP,LOWER_UP> mtu 1280 qdisc fq_codel state UNKNOWN mode DEFAULT\\"
    "    link/none",
]


def host(*, installed: bool = True, ip_link: list[str] = IP_LINK, initramfs: bool = True) -> dict[str, Any]:
    responses: dict[str, Any] = {
        **LINUX,
        "cat /proc/1/comm": ["systemd"],
        "command -v update-initramfs": ["/usr/sbin/update-initramfs"] if initramfs else [],
        "ip -o link show": ip_link,
        **directory(LINK_DIR),
    }
    if installed:
        for pin in CFG.pins:
            responses |= file(link_path(pin), render_link(pin))
    return responses


def overlay(base: dict[str, Any], drift: dict[str, Any]) -> dict[str, Any]:
    return {**drift, **{key: value for key, value in base.items() if key not in drift}}


def deploy(responses: dict[str, Any], cfg: InterfaceNamePinsConfig = CFG) -> FakeRun:
    run = run_deploy_fake(deploy_interface_name_pins, cfg, responses=responses)
    assert run.succeeded, run.error
    return run


def actions(run: FakeRun) -> list[str]:
    return [c for c in run.executed_commands if not c.startswith(("chown ", "chmod ", "mv ", "rm -f /tmp"))]


def test_rendered_link_keeps_the_comment_lines() -> None:
    assert render_link(PIN_0) == (
        "# Pin the 10 GbE port name to its permanent MAC.\n"
        "#\n"
        "# Copied into the initramfs by the udev hook.\n"
        "[Match]\n"
        "PermanentMACAddress=90:e2:ba:00:00:68\n"
        "\n"
        "[Link]\n"
        "Name=enp1s0f0\n"
    )
    assert render_link(PIN_1) == "[Match]\nPermanentMACAddress=90:e2:ba:00:00:69\n\n[Link]\nName=enp1s0f1\n"
    assert link_path(PIN_0) == "/etc/systemd/network/10-host-enp1s0f0.link"


def test_interfaces_by_mac_prefers_permaddr() -> None:
    bonded = (
        "3: eno1: <BROADCAST,MULTICAST,SLAVE,UP> mtu 1500 qdisc mq master bond0 state UP\\"
        "    link/ether 02:00:00:00:00:01 brd ff:ff:ff:ff:ff:ff permaddr 90:e2:ba:00:00:68"
    )
    assert interfaces_by_mac("\n".join(IP_LINK)) == {
        "90:e2:ba:00:00:68": "enp1s0f0",
        "90:e2:ba:00:00:69": "enp1s0f1",
    }
    assert interfaces_by_mac(bonded) == {"90:e2:ba:00:00:68": "eno1"}
    assert interfaces_by_mac("4: br-lan@if3: <UP> mtu 1500\\    link/ether 90:e2:ba:00:00:01 brd x") == {
        "90:e2:ba:00:00:01": "br-lan"
    }


def test_first_run_writes_the_files_and_rebuilds_the_initramfs() -> None:
    run = deploy(host(installed=False))

    for pin in CFG.pins:
        assert run.upload(link_path(pin)).decode() == render_link(pin)
    assert actions(run) == [UPDATE_INITRAMFS]


def test_converged_host_plans_no_change() -> None:
    run = deploy(host())

    assert run.planned_changes == []
    assert run.changed_ops == []
    assert run.uploads == []
    assert run.executed_commands == []


def test_one_drifted_file_is_rewritten_and_rebuilds_once() -> None:
    run = deploy(overlay(host(), file(link_path(PIN_1), "[Link]\nName=eth1\n")))

    assert run.mutating_changed_ops == [
        f"{P}Install {link_path(PIN_1)}",
        f"{P}Rebuild the initramfs with the .link files",
    ]
    assert [path for path, _ in run.uploads] == [link_path(PIN_1)]
    assert actions(run) == [UPDATE_INITRAMFS]


def test_renamed_interface_is_pinned_for_the_next_boot() -> None:
    renamed = [line.replace("enp1s0f1", "enp2s0f1") for line in IP_LINK]

    run = deploy(host(ip_link=renamed))

    assert run.executed_commands == []


@pytest.mark.parametrize(
    ("responses", "message"),
    [
        (host(ip_link=IP_LINK[:2]), "no interface on this host has MAC 90:e2:ba:00:00:69"),
        (host(initramfs=False), "needs update-initramfs"),
        (overlay(host(), {"cat /proc/1/comm": ["init"]}), "requires a systemd-managed host"),
    ],
)
def test_refusals_change_nothing(responses: dict[str, Any], message: str) -> None:
    run = run_deploy_fake(deploy_interface_name_pins, CFG, responses=responses)

    assert not run.succeeded
    assert message in str(run.error)
    assert run.executed_commands == []


@pytest.mark.parametrize(
    "pins",
    [
        (),
        (PIN_0, PIN_0.model_copy(update={"name": "eth9", "permanent_mac": "90:e2:ba:00:00:01"})),
        (PIN_0, PIN_1.model_copy(update={"name": "enp1s0f0"})),
        (PIN_0, PIN_1.model_copy(update={"permanent_mac": PIN_0.permanent_mac})),
    ],
)
def test_pins_must_be_unique_and_nonempty(pins: tuple[InterfaceNamePin, ...]) -> None:
    with pytest.raises(ValidationError):
        InterfaceNamePinsConfig(pins=pins)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("file", "enp1s0f0.link"),
        ("file", "10-x.network"),
        ("file", "10-../x.link"),
        ("name", "an-interface-name-too-long"),
        ("name", "eth0:1"),
        ("permanent_mac", "90:E2:BA:00:00:68"),
        ("permanent_mac", "90e2ba000068"),
        ("comment", ("two\nlines",)),
    ],
)
def test_pin_fields_are_validated(field: str, value: Any) -> None:
    raw = {"file": "10-x.link", "name": "enp1s0f0", "permanent_mac": "90:e2:ba:00:00:68", field: value}
    with pytest.raises(ValidationError):
        InterfaceNamePin.model_validate(raw)
