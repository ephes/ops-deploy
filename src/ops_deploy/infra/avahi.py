"""Restrict avahi-daemon to chosen interfaces (``allow-interfaces``).

By default avahi publishes the host name on every interface, so a Docker host
announces it on each bridge and veth pair as well. When addresses change it
withdraws and probes them all again; a late packet of its own then looks like
another host with the same name, and avahi renames itself (``<host>-2.local``)
until it is restarted. See ``docs/avahi.md``.

Only the ``allow-interfaces`` line of the packaged ``avahi-daemon.conf`` is
touched (avahi reads no drop-in directory). An empty ``allow_interfaces`` puts
the packaged comment back; on an untouched host that changes nothing.
"""

from __future__ import annotations

import re
from io import StringIO
from typing import Annotated

from pydantic import Field
from pyinfra import host
from pyinfra.api import DeployError, deploy
from pyinfra.facts.files import FileContents
from pyinfra.operations import files, systemd

from ops_deploy.base._common import RoleConfig, output, require_linux, require_systemd

SERVICE = "avahi-daemon.service"
CONF = "/etc/avahi/avahi-daemon.conf"
# The line as Debian and Ubuntu ship it.
PACKAGED_LINE = "#allow-interfaces=eth0"
LINE = re.compile(r"#?\s*allow-interfaces\s*=.*")

Interface = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,14}$")]


class AvahiConfig(RoleConfig):
    # Interfaces avahi uses; empty means all of them (the packaged behaviour).
    allow_interfaces: tuple[Interface, ...] = ()


def render(current: list[str], cfg: AvahiConfig) -> str:
    """``avahi-daemon.conf`` with the wanted ``allow-interfaces`` line, all else kept."""

    found = [index for index, line in enumerate(current) if LINE.fullmatch(line.strip())]
    # Replacing the packaged line keeps the setting inside [server]; avahi
    # refuses to start with a key in the wrong section.
    if len(found) != 1:
        raise DeployError(f"{CONF}: expected one allow-interfaces line (active or commented), found {len(found)}")
    wanted = f"allow-interfaces={','.join(cfg.allow_interfaces)}" if cfg.allow_interfaces else PACKAGED_LINE
    lines = [*current[: found[0]], wanted, *current[found[0] + 1 :]]
    return "\n".join(lines) + "\n"


@deploy("Configure avahi")
def deploy_avahi(cfg: AvahiConfig) -> None:
    require_linux("avahi")
    require_systemd("avahi")
    current = host.get_fact(FileContents, path=CONF)
    if not current:
        raise DeployError(f"{CONF} is missing: this deploy configures an installed avahi-daemon")
    for name in cfg.allow_interfaces:
        # With only unknown names avahi would run but answer nobody.
        # A symlink into /sys/devices, which pyinfra's Directory fact rejects.
        if output(f"test -d /sys/class/net/{name} && echo present") != "present":
            raise DeployError(f"avahi: the host has no interface {name}")
    conf = files.put(
        name=f"Set allow-interfaces in {CONF}",
        src=StringIO(render(current, cfg)),
        dest=CONF,
        user="root",
        group="root",
        mode="0644",
    )
    # Restarts a running avahi only; one that is stopped or disabled stays so.
    systemd.service(name=f"Restart {SERVICE}", service=SERVICE, running=None, restarted=True, _if=conf.did_change)
