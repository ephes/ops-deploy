"""Voice session proxy deploy.

A loopback proxy on the Home Assistant host between HA's built-in voice
bridge and the OpenClaw gateway: all voice turns of one day share one warm
OpenClaw session, and HA's per-second date/time prompt line is dropped. See
``files/voice_session_proxy.py``. It holds no secrets: HA's Authorization
header passes through.
"""

from __future__ import annotations

import shlex
from pathlib import Path, PurePosixPath

from pydantic import Field, field_validator
from pyinfra.api import deploy
from pyinfra.operations import files, server

from ops_deploy.core.config import BaseServiceConfig, ServiceName, UnixUser
from ops_deploy.core.templates import render
from ops_deploy.helpers.checks import mark_read_only, wait_port
from ops_deploy.helpers.systemd import UNIT_DIR, service_rollout, systemd_unit
from ops_deploy.services._login_app import port_preflight

TEMPLATE_PACKAGE = "ops_deploy.services.voice_session_proxy"
ROOT = Path(__file__).parent
# Longer than the unit's RestartSec=2 plus a start: a script that listens and
# then exits within this window is seen restarting.
SETTLE_SECONDS = 5


class VoiceSessionProxyConfig(BaseServiceConfig):
    service_name: ServiceName = "voice-session-proxy"
    # Name of the systemd DynamicUser; no account is created on the host.
    user: UnixUser = "voice-session-proxy"
    site_path: PurePosixPath = PurePosixPath("/usr/local/lib/voice-session-proxy")
    listen_port: int = Field(default=18790, ge=1024, le=65535)
    upstream_url: str = "http://127.0.0.1:18789"
    session_prefix: str = Field(default="voice-wohnzimmer", pattern=r"^[a-z0-9][a-z0-9-]{0,40}$")
    rollover_hour: int = Field(default=4, ge=0, le=23)
    timezone: str = Field(default="Europe/Berlin", pattern=r"^[A-Za-z_]+(/[A-Za-z_]+)*$")

    @field_validator("upstream_url")
    @classmethod
    def _loopback_http(cls, value: str) -> str:
        if not (value.startswith("http://127.0.0.1:") or value.startswith("http://localhost:")):
            raise ValueError("upstream_url must be a loopback http:// URL")
        return value

    @property
    def script_path(self) -> PurePosixPath:
        return self.site_path / "voice_session_proxy.py"

    @property
    def unit_path(self) -> PurePosixPath:
        return UNIT_DIR / f"{self.service_name}.service"


@deploy("Deploy voice session proxy")
def deploy_voice_session_proxy(cfg: VoiceSessionProxyConfig) -> None:
    # Only this unit may hold the port, so the port check below cannot be
    # answered by some other listener while the proxy fails to bind.
    port_preflight(cfg.service_name, cfg.listen_port)
    files.directory(
        name="Create script directory",
        path=str(cfg.site_path),
        user="root",
        group="root",
        mode="0755",
    )
    script = files.put(
        name="Install proxy script",
        src=str(ROOT / "files/voice_session_proxy.py"),
        dest=str(cfg.script_path),
        user="root",
        group="root",
        mode="0644",
    )
    unit = systemd_unit(cfg.service_name, render(TEMPLATE_PACKAGE, "voice-session-proxy.service.j2", cfg=cfg))
    service_rollout(cfg.service_name, units=[unit], restart_when=[script])
    # A script that fails at start leaves the unit in its Restart=always loop;
    # the port never opens and the deploy fails here instead of reporting success.
    wait_port(cfg.listen_port, name=f"Wait for {cfg.service_name} on 127.0.0.1:{cfg.listen_port}")
    # A restart loop can open the port for a moment: the unit must still be
    # active, without another restart, a few seconds after the port opened.
    unit_file = shlex.quote(cfg.unit_path.name)
    stays_active = (
        f"before=$(systemctl show {unit_file} -p NRestarts --value) && sleep {SETTLE_SECONDS} && "
        f"systemctl is-active --quiet {unit_file} && "
        f"after=$(systemctl show {unit_file} -p NRestarts --value) && "
        f'[ "$before" = "$after" ] || {{ echo "{cfg.service_name} did not stay active" >&2; exit 1; }}'
    )
    mark_read_only(
        server.shell(
            name=f"Check {cfg.service_name} stays active",
            commands=[shlex.join(["sh", "-c", stays_active])],
        )
    )
