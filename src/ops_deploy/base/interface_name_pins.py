"""Network interface names pinned to permanent MAC addresses with systemd ``.link`` files (no ops-library role).

udev names a NIC by its PCI path (``enp1s0f0``). A new PCIe card can renumber
the bus and with it the name, and then netplan, ``ip=`` on the kernel command
line and anything else that names the interface no longer match. A ``.link``
file in ``/etc/systemd/network`` with ``[Match] PermanentMACAddress=`` and
``[Link] Name=`` keeps the name tied to the card instead.

The deploy writes one such file per pin (``root:root 0644``) and, only when a
file changed, runs ``update-initramfs -u -k all``: Debian/Ubuntu's initramfs
``udev`` hook copies every ``/etc/systemd/network/*.link`` into the initramfs,
where the interface is named first (for a host that brings it up there, such as
remote LUKS unlock). Interfaces are not renamed while the host runs; the
pinned name applies at the next boot. Every pinned MAC must belong to an
interface on the host (current or ``permaddr`` in ``ip -o link``), otherwise the
deploy refuses before writing anything. A file whose pin was removed from the
config is left in place. A converged host plans no change.
"""

from __future__ import annotations

import re
from io import StringIO
from typing import Annotated

from pydantic import Field, StringConstraints, model_validator
from pyinfra import host, logger
from pyinfra.api import DeployError, deploy
from pyinfra.operations import files, server
from pyinfra.operations.util import any_changed

from ops_deploy.base._common import RoleConfig, output, require_linux, require_systemd

LINK_DIR = "/etc/systemd/network"
UPDATE_INITRAMFS = "update-initramfs -u -k all"

# A kernel interface name (at most 15 bytes); no ``:`` alias labels, no ``/``.
Interface = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,14}$")]
# Lower-case colon form, as ``ip link`` prints it.
Mac = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")]
# ``NN-name.link``: the number orders it before ``99-default.link``.
LinkFile = Annotated[str, StringConstraints(pattern=r"^[0-9]{2}-[A-Za-z0-9_.-]+\.link$")]
CommentLine = Annotated[str, StringConstraints(pattern=r"^[^\r\n]*$")]

_LINK = re.compile(
    r"^\d+: (?P<name>[^:@\s]+)[@:].*?link/ether (?P<mac>[0-9a-f:]{17})(?:.*? permaddr (?P<perm>[0-9a-f:]{17}))?"
)


class InterfaceNamePin(RoleConfig):
    """One ``.link`` file: the interface with ``permanent_mac`` is named ``name``."""

    file: LinkFile
    name: Interface
    permanent_mac: Mac
    # Written as ``# <line>`` above ``[Match]``; why the pin exists.
    comment: tuple[CommentLine, ...] = ()


class InterfaceNamePinsConfig(RoleConfig):
    pins: tuple[InterfaceNamePin, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique(self) -> InterfaceNamePinsConfig:
        for field in ("file", "name", "permanent_mac"):
            values = [getattr(pin, field) for pin in self.pins]
            if len(set(values)) != len(values):
                raise ValueError(f"interface name pins list a {field} twice")
        return self


def render_link(pin: InterfaceNamePin) -> str:
    comment = "".join(f"# {line}".rstrip() + "\n" for line in pin.comment)
    return f"{comment}[Match]\nPermanentMACAddress={pin.permanent_mac}\n\n[Link]\nName={pin.name}\n"


def link_path(pin: InterfaceNamePin) -> str:
    return f"{LINK_DIR}/{pin.file}"


def interfaces_by_mac(shown: str) -> dict[str, str]:
    """Interface name per permanent MAC in ``ip -o link show`` output (``permaddr`` when given)."""

    found = {}
    for line in shown.splitlines():
        match = _LINK.match(line.strip())
        if match:
            found[match["perm"] or match["mac"]] = match["name"]
    return found


@deploy("Interface name pins")
def deploy_interface_name_pins(cfg: InterfaceNamePinsConfig) -> None:
    require_linux("interface_name_pins")
    require_systemd("interface_name_pins")
    if not output("command -v update-initramfs").strip():
        raise DeployError("interface_name_pins needs update-initramfs (initramfs-tools)")
    present = interfaces_by_mac(output("ip -o link show"))
    for pin in cfg.pins:
        current = present.get(pin.permanent_mac)
        if current is None:
            raise DeployError(f"interface_name_pins: no interface on this host has MAC {pin.permanent_mac}")
        if current != pin.name:
            logger.warning(
                f"{host.print_prefix}interface_name_pins: {pin.permanent_mac} is {current} now, "
                f"{pin.name} after the next boot"
            )

    files.directory(name=f"Ensure {LINK_DIR}", path=LINK_DIR, user="root", group="root", mode="0755")
    written = [
        files.put(
            name=f"Install {link_path(pin)}",
            src=StringIO(render_link(pin)),
            dest=link_path(pin),
            user="root",
            group="root",
            mode="0644",
        )
        for pin in cfg.pins
    ]
    # The initramfs udev hook copies the .link files; rebuild only when one changed.
    server.shell(
        name="Rebuild the initramfs with the .link files", commands=[UPDATE_INITRAMFS], _if=any_changed(*written)
    )
