"""Observability routine: a daily evidence pack for an LLM triage, and a status endpoint for Nyxmon.

Native to ops-deploy. The daily job looks for problems nobody knows about yet,
so it holds no list of known problems:

- ``<service_name>-pack.timer`` runs ``files/obs_pack.py`` (Python stdlib
  only) once a day as the Nyxmon user. It writes an evidence pack from Loki
  and InfluxDB that maps the day for an open-ended LLM review (raw log
  samples of every service at any level, log templates new to a stored
  baseline with raw examples, volume changes per service, metric series
  that deviate from their own two weeks, series that fell silent or
  appeared, filesystems filling up, certificates expiring, systemd restarts,
  Nyxmon checks not ok) to ``site_path/packs``. Raw log text leaves the host
  for the review (owner decision 2026-11-19, docs/services/obs_daily.md).
- The LLM triage runs elsewhere (the Studio). It fetches the pack, drills
  down with bounded read-only queries and hands its result back over root
  SSH through ``files/obs_ctl.py`` (``pack``, ``query``, ``deliver``,
  ``launchd``, ``timemachine``); ``deliver`` sends the digest as one Telegram message through
  Nyxmon's own notifier (``files/obs_daily_send.py`` with Nyxmon's Python and
  environment file) and records the result in ``site_path/triage.json``.
- ``<service_name>-status.service`` (``files/obs_status.py``) serves
  ``GET /.well-known/obs-daily`` on loopback for Nyxmon: age of the last pack
  and of the last delivered triage, systemd units in a restart or failure
  loop on any log-shipping host (from Loki), and the last launchd and Time
  Machine reports from the Studio, as well as the Weeknotes and OpenClaw
  login expiry reports and, with ``work_app_db``, the coordination system's
  signs of life.
- With ``work_app_db``, ``<service_name>-heartbeats.timer`` runs
  ``obs_ctl.py heartbeats`` every two minutes as root: a child dropped to the
  owner of the work app's database directory reads when the coordinator, the
  coord-watchdog of each of ``watchdog_hosts`` and the oldest registered
  topic coordination were last seen (read-only, times only), and the report
  goes to ``site_path/heartbeats.json`` as the Nyxmon user.

- With ``yellow``, ``<service_name>-yellow.timer`` runs ``files/obs_yellow.py``
  as the Nyxmon user: a Nyxmon check that was yellow in the daily packs for
  ``yellow.days`` days running gets one Telegram message (no LLM involved).

The deploy also provisions the read-only InfluxDB token
(``files/influx_read_token.py``: ``influx auth create --read-bucket`` inside
the InfluxDB container; the token never leaves the host) and checks once that
Nyxmon's notifier loads with credentials. It never runs the pack or sends a
message itself.
"""

from __future__ import annotations

import json
import re
import shlex
from io import StringIO
from pathlib import Path, PurePosixPath
from typing import Annotated, Any

from pydantic import Field, StrictFloat, StrictInt, model_validator
from pyinfra import host
from pyinfra.api import DeployError, deploy
from pyinfra.api.operation import OperationMeta
from pyinfra.facts.files import File
from pyinfra.operations import files, server, systemd
from pyinfra.operations.util import any_changed

from ops_deploy.base import RoleConfig
from ops_deploy.core.config import BaseServiceConfig, ServiceName, UnixUser
from ops_deploy.core.secrets import SecretValues
from ops_deploy.helpers import service_rollout, systemd_unit
from ops_deploy.helpers.checks import mark_read_only
from ops_deploy.helpers.probes import probe, verify_probe
from ops_deploy.helpers.systemd import UNIT_DIR
from ops_deploy.services.nyxmon_site_checks.deploy import PlainPath

FILES = Path(__file__).parent / "files"
PACK_SCRIPT = (FILES / "obs_pack.py").read_text()
STATUS_SCRIPT = (FILES / "obs_status.py").read_text()
CTL_SCRIPT = (FILES / "obs_ctl.py").read_text()
SEND_SCRIPT = (FILES / "obs_daily_send.py").read_text()
YELLOW_SCRIPT = (FILES / "obs_yellow.py").read_text()
TOKEN_SCRIPT = (FILES / "influx_read_token.py").read_text()
PYTHON = "/usr/bin/python3"
# At least a directory and a file below /, no "." or ".." part, no character systemd's path lists split or unquote.
STATE_DB = re.compile(r"(?:/(?!\.\.?(?:/|$))[A-Za-z0-9_.-]+){2,}")
TOKEN_DESCRIPTION = "obs-daily read-only"  # followed by the token file: one deployment's tokens only

Name = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")]
ShortHost = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9-]{0,62}$")]
TlsHost = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}(:[0-9]{1,5})?$")]
LocalUrl = Annotated[str, Field(pattern=r"^http://(127\.0\.0\.1|localhost):[0-9]{1,5}$")]
Listen = Annotated[str, Field(pattern=r"^127\.0\.0\.1:[0-9]{1,5}$")]
LineFilter = Annotated[str, Field(min_length=3, max_length=200, pattern=r"^[^\x00-\x1f]+$")]
OnCalendar = Annotated[str, Field(pattern=r"^[A-Za-z0-9*:/ ,.~-]{1,64}$")]
Text = Annotated[str, Field(min_length=1, max_length=300, pattern=r"^[^\x00-\x1f]+$")]
Positive = Annotated[StrictInt, Field(ge=1)]


class Caps(RoleConfig):
    """How many entries each list of the pack keeps (the LLM reads the pack in one go)."""

    volume: Annotated[StrictInt, Field(ge=1, le=200)] = 20
    signatures: Annotated[StrictInt, Field(ge=1, le=200)] = 40
    units: Annotated[StrictInt, Field(ge=1, le=200)] = 15
    deviations: Annotated[StrictInt, Field(ge=1, le=200)] = 25
    series: Annotated[StrictInt, Field(ge=1, le=200)] = 30


class YellowReport(RoleConfig):
    """One Telegram message per Nyxmon check and yellow streak, from the ``days``-th daily pack on.

    ``texts`` say what a check measures, as ``(check name pattern, text)``;
    the first matching ``fnmatch`` pattern wins, and a check without one names
    its Nyxmon service. A check whose failing rules are all in
    ``ignore_paths`` (the rules' JSON paths as Nyxmon has them) is not yellow
    here: for states that are normal and stay in Nyxmon's digest.
    """

    days: Annotated[StrictInt, Field(ge=2, le=7)] = 3
    texts: tuple[tuple[Text, Text], ...] = ()
    ignore_paths: tuple[Text, ...] = ()
    on_calendar: OnCalendar = "*-*-* 08..20:05:00"


class ObsDailyConfig(BaseServiceConfig):
    """The pack, the hand-over point and the status endpoint on the host that runs Loki, InfluxDB and Nyxmon.

    ``service_name`` prefixes the units (``-pack`` service and timer at
    ``on_calendar``, local time, ``Persistent=true``; ``-status`` service).
    ``user`` is the Nyxmon user: the pack reads Nyxmon's database read-only
    and the sender uses Nyxmon's notifier. ``site_path`` holds packs, the
    template baseline and the status files (``user:state_group``, setgid).
    ``sleeping_hosts`` pause their logs and metrics by design (atlas).
    ``log_hosts`` must ship logs every hour; the status endpoint reports one
    that does not until it is removed here. ``non_systemd_hosts`` ship logs
    but run no systemd (the Studio, macOS: its launchd has its own check);
    the restart-loop check neither queries them nor expects PID 1's lines
    from them. Every other host without those lines is a coverage gap.
    ``loki_exclude_lines`` drop Loki's own logs, which come back through
    journald as errors. ``tls_hosts`` are ``host[:port]`` whose certificate
    the pack checks. ``sample_lines_per_window`` lines per service and
    6-hour window go into ``logs.samples``, which shrinks its detail to fit
    ``sample_budget_bytes``; ``pack_max_bytes`` bounds the whole pack (the
    triage model reads it in one go). ``swap_in_hosts`` are the Linux hosts
    whose swap-in rate the pack judges: there Vector's
    ``memory_swapped_in_bytes_total`` counts pages read back from swap
    (``pswpin``). On macOS it counts every page-in, file-backed paging
    included, so a Mac must not be listed; without hosts there is no swap-in
    check. ``swap_in_floor_bytes_per_second`` is the swap-in rate below which
    a rise against the host's own past is not reported (swap levels are never
    a deviation). ``openclaw_state_db`` enables the hourly OpenClaw login
    expiry probe when set to an absolute path. ``work_app_db`` (the work
    app's SQLite database, an absolute path) enables the heartbeat probe;
    ``watchdog_hosts`` are the hosts whose ``watchdog-<host>`` heartbeat the
    endpoint reports. ``launchd_hosts`` are the Macs besides the first one
    whose launchd report is kept and served on its own, by the short host name
    the report carries; each must be a ``watchdog_hosts`` entry, because its heartbeat tells a silent reporter
    from a sleeping Mac. ``yellow`` enables the messages about checks that
    stay yellow.
    """

    service_name: ServiceName = "obs-daily"
    user: UnixUser = "nyxmon"
    site_path: PlainPath = PurePosixPath("/var/lib/obs-daily")
    state_group: UnixUser = "adm"
    config_dir: PlainPath = PurePosixPath("/etc/obs-daily")
    lib_dir: PlainPath = PurePosixPath("/usr/local/lib/obs-daily")
    on_calendar: OnCalendar = "*-*-* 06:30:00"
    nyxmon_site: PlainPath = PurePosixPath("/home/nyxmon/site")
    loki_url: LocalUrl = "http://127.0.0.1:3101"
    influx_url: LocalUrl = "http://127.0.0.1:8086"
    influx_container: Name = "graphyard-influxdb"
    influx_org: Name = "graphyard"
    influx_bucket: Name = "graphyard"
    status_listen: Listen = "127.0.0.1:9123"
    openclaw_state_db: str = ""
    work_app_db: str = ""
    # Bounded so the worst-case heartbeat report fits obs_ctl.py's 4 KiB limit (16 x 63-character names).
    watchdog_hosts: Annotated[tuple[Name, ...], Field(max_length=16)] = ()
    launchd_hosts: tuple[ShortHost, ...] = ()
    sleeping_hosts: tuple[Name, ...] = ()
    log_hosts: tuple[Name, ...] = ()
    non_systemd_hosts: tuple[Name, ...] = ()
    swap_in_hosts: tuple[Name, ...] = ()
    tls_hosts: tuple[TlsHost, ...] = ()
    loki_exclude_lines: tuple[LineFilter, ...] = ('"syslog_identifier":"logyard-loki"',)
    yellow: YellowReport | None = None
    caps: Caps = Caps()
    backfill_days: Annotated[StrictInt, Field(ge=0, le=13)] = 7
    new_signature_min: Positive = 3
    deviation_z: Annotated[StrictFloat, Field(ge=2)] = 6.0
    deviation_relative: Annotated[StrictFloat, Field(gt=0)] = 0.3
    swap_in_floor_bytes_per_second: Annotated[StrictInt, Field(ge=4096)] = 262_144
    pack_retention_days: Annotated[StrictInt, Field(ge=7, le=400)] = 35
    signature_retention_days: Annotated[StrictInt, Field(ge=7, le=90)] = 30
    loop_window_seconds: Annotated[StrictInt, Field(ge=300, le=86400)] = 3600
    loop_events: Annotated[StrictInt, Field(ge=2)] = 5
    cache_seconds: Annotated[StrictInt, Field(ge=30, le=900)] = 60
    sample_lines_per_window: Annotated[StrictInt, Field(ge=10, le=500)] = 100
    sample_budget_bytes: Annotated[StrictInt, Field(ge=50_000, le=1_500_000)] = 500_000
    pack_max_bytes: Annotated[StrictInt, Field(ge=200_000, le=2_000_000)] = 1_200_000

    @model_validator(mode="after")
    def _distinct(self) -> ObsDailyConfig:
        for name in (
            "sleeping_hosts",
            "tls_hosts",
            "log_hosts",
            "non_systemd_hosts",
            "swap_in_hosts",
            "watchdog_hosts",
            "launchd_hosts",
        ):
            values = getattr(self, name)
            if len(set(values)) != len(values):
                raise ValueError(f"{name} must be distinct")
        if self.backfill_days >= self.signature_retention_days:
            raise ValueError("backfill_days must be shorter than signature_retention_days")
        for path in (self.site_path, self.lib_dir, self.config_dir, self.nyxmon_site):
            if str(path).startswith("//"):
                raise ValueError(f"{path} must start with a single slash")
        db = self.openclaw_state_db
        # It also goes into the probe unit's ReadWritePaths=, which splits on whitespace and reads quotes.
        if db and not STATE_DB.fullmatch(db):
            raise ValueError(
                "openclaw_state_db must be an absolute path to a file below a directory,"
                " of letters, digits, '.', '_', '-' and single slashes"
            )
        # Also in the heartbeat unit's ReadWritePaths=.
        if self.work_app_db and not STATE_DB.fullmatch(self.work_app_db):
            raise ValueError(
                "work_app_db must be an absolute path to a file below a directory,"
                " of letters, digits, '.', '_', '-' and single slashes"
            )
        if self.watchdog_hosts and not self.work_app_db:
            raise ValueError("watchdog_hosts needs work_app_db")
        if not set(self.launchd_hosts) <= set(self.watchdog_hosts):
            raise ValueError("launchd_hosts must be listed in watchdog_hosts")
        # Root runs obs_ctl.py from lib_dir with config_dir's config: neither may sit in (or hold)
        # a directory the Nyxmon user can change.
        for trusted in (self.lib_dir, self.config_dir):
            for writable in (self.site_path, self.nyxmon_site):
                if trusted.is_relative_to(writable) or writable.is_relative_to(trusted):
                    raise ValueError(f"{trusted} must not overlap {writable}")
        return self

    @property
    def pack_unit(self) -> str:
        return f"{self.service_name}-pack"

    @property
    def status_unit(self) -> str:
        return f"{self.service_name}-status"

    @property
    def login_openclaw_unit(self) -> str:
        return f"{self.service_name}-login-openclaw"

    @property
    def heartbeats_unit(self) -> str:
        return f"{self.service_name}-heartbeats"

    @property
    def yellow_unit(self) -> str:
        return f"{self.service_name}-yellow"

    @property
    def config_path(self) -> PurePosixPath:
        return self.config_dir / "config.json"

    @property
    def token_path(self) -> PurePosixPath:
        return self.config_dir / "influx-token"

    def script(self, name: str) -> PurePosixPath:
        return self.lib_dir / name

    @property
    def nyxmon_python(self) -> PurePosixPath:
        return self.nyxmon_site / ".venv/bin/python"

    @property
    def nyxmon_env(self) -> PurePosixPath:
        return self.nyxmon_site / ".env"

    @property
    def nyxmon_db(self) -> PurePosixPath:
        return self.nyxmon_site / "db.sqlite3"

    @property
    def status_url(self) -> str:
        return f"http://{self.status_listen}/.well-known/obs-daily"

    def ctl_command(self, action: str) -> str:
        """The hand-over command for root SSH or the local probe service."""

        return shlex.join([PYTHON, "-I", str(self.script("obs_ctl.py")), "--config", str(self.config_path), action])


# -- rendered files ------------------------------------------------------------------------


def render_config(cfg: ObsDailyConfig) -> str:
    """The shared ``config.json`` of the pack, the status endpoint and the hand-over point."""

    config: dict[str, Any] = {
        "state_dir": str(cfg.site_path),
        "loki_url": cfg.loki_url,
        "influx": {
            "url": cfg.influx_url,
            "org": cfg.influx_org,
            "bucket": cfg.influx_bucket,
            "token_file": str(cfg.token_path),
        },
        "nyxmon_db": str(cfg.nyxmon_db),
        "openclaw_state_db": cfg.openclaw_state_db,
        "work_app_db": cfg.work_app_db,
        "watchdog_hosts": list(cfg.watchdog_hosts),
        "launchd_hosts": list(cfg.launchd_hosts),
        "sleeping_hosts": list(cfg.sleeping_hosts),
        "log_hosts": list(cfg.log_hosts),
        "non_systemd_hosts": list(cfg.non_systemd_hosts),
        "swap_in_hosts": list(cfg.swap_in_hosts),
        "tls_hosts": list(cfg.tls_hosts),
        "loki_exclude_lines": list(cfg.loki_exclude_lines),
        "yellow": cfg.yellow and cfg.yellow.model_dump(mode="json", exclude={"on_calendar"}),
        "caps": cfg.caps.model_dump(mode="json"),
        "backfill_days": cfg.backfill_days,
        "new_signature_min": cfg.new_signature_min,
        "deviation_z": cfg.deviation_z,
        "deviation_relative": cfg.deviation_relative,
        "swap_in_floor_bytes_per_second": cfg.swap_in_floor_bytes_per_second,
        "pack_retention_days": cfg.pack_retention_days,
        "signature_retention_days": cfg.signature_retention_days,
        "status_listen": cfg.status_listen,
        "loop_window_seconds": cfg.loop_window_seconds,
        "loop_events": cfg.loop_events,
        "cache_seconds": cfg.cache_seconds,
        "sample_lines_per_window": cfg.sample_lines_per_window,
        "sample_budget_bytes": cfg.sample_budget_bytes,
        "pack_max_bytes": cfg.pack_max_bytes,
        "sender": {
            "user": cfg.user,
            "python": str(cfg.nyxmon_python),
            "script": str(cfg.script("obs_daily_send.py")),
            "env_file": str(cfg.nyxmon_env),
            "cwd": str(cfg.nyxmon_site),
        },
    }
    return json.dumps(config, indent=2, sort_keys=True) + "\n"


def _sandbox(cfg: ObsDailyConfig, *, writable: bool) -> list[str]:
    lines = ["NoNewPrivileges=yes", "PrivateTmp=yes", "ProtectSystem=strict", "ProtectHome=read-only"]
    if writable:
        lines.append(f"ReadWritePaths={cfg.site_path}")
    return lines


def render_pack_service(cfg: ObsDailyConfig) -> str:
    """The Nyxmon user, a read-only system, writing only ``site_path``."""

    command = shlex.join([PYTHON, "-I", str(cfg.script("obs_pack.py")), "--config", str(cfg.config_path)])
    return "\n".join(
        [
            "[Unit]",
            "Description=Daily observability evidence pack for the LLM triage",
            "After=network-online.target docker.service",
            "Wants=network-online.target",
            "",
            "[Service]",
            "Type=oneshot",
            f"User={cfg.user}",
            f"Group={cfg.user}",
            "UMask=0027",
            f"ExecStart={command}",
            "# The first run fills the template baseline from earlier days first.",
            "TimeoutStartSec=3600",
            "Nice=10",
            *_sandbox(cfg, writable=True),
            "",
        ]
    )


def render_pack_timer(cfg: ObsDailyConfig) -> str:
    return "\n".join(
        [
            "[Unit]",
            "Description=Build the daily observability evidence pack",
            "",
            "[Timer]",
            f"OnCalendar={cfg.on_calendar}",
            "Persistent=true",
            "AccuracySec=1min",
            "",
            "[Install]",
            "WantedBy=timers.target",
            "",
        ]
    )


def render_status_service(cfg: ObsDailyConfig) -> str:
    command = shlex.join([PYTHON, "-I", str(cfg.script("obs_status.py")), "--config", str(cfg.config_path)])
    return "\n".join(
        [
            "[Unit]",
            "Description=Observability routine status endpoint for Nyxmon",
            "After=network-online.target",
            "Wants=network-online.target",
            "",
            "[Service]",
            f"User={cfg.user}",
            f"Group={cfg.user}",
            f"ExecStart={command}",
            "Restart=on-failure",
            "RestartSec=10",
            *_sandbox(cfg, writable=False),
            "",
            "[Install]",
            "WantedBy=multi-user.target",
            "",
        ]
    )


def _render_login_openclaw_service(cfg: ObsDailyConfig) -> str:
    return "\n".join(
        [
            "[Unit]",
            "Description=Check OpenClaw login expiry",
            "",
            "[Service]",
            "Type=oneshot",
            "User=root",
            "UMask=0027",
            f"ExecStart={cfg.ctl_command('login-openclaw')}",
            "TimeoutStartSec=120",
            "NoNewPrivileges=yes",
            "ProtectSystem=full",  # the probe's lock is in /run
            "ProtectHome=read-only",
            # SQLite creates -wal/-shm next to a WAL database the gateway closed cleanly, even for a read-only
            # reader; the child that opens it runs as the directory's owner.
            f"ReadWritePaths={cfg.site_path} -{PurePosixPath(cfg.openclaw_state_db).parent}",
            "",
        ]
    )


def _render_login_openclaw_timer() -> str:
    return "\n".join(
        [
            "[Unit]",
            "Description=Check OpenClaw login expiry hourly",
            "",
            "[Timer]",
            "OnBootSec=5min",
            "OnUnitActiveSec=1h",
            "RandomizedDelaySec=30s",
            "",
            "[Install]",
            "WantedBy=timers.target",
            "",
        ]
    )


def _render_heartbeats_service(cfg: ObsDailyConfig) -> str:
    return "\n".join(
        [
            "[Unit]",
            "Description=Read the coordination system's signs of life from the work app",
            "",
            "[Service]",
            "Type=oneshot",
            "User=root",
            "UMask=0027",
            f"ExecStart={cfg.ctl_command('heartbeats')}",
            "TimeoutStartSec=120",
            "NoNewPrivileges=yes",
            "ProtectSystem=full",  # the probe's lock is in /run
            "ProtectHome=read-only",
            # A read-only SQLite reader may still need -shm next to a WAL database; the child runs as its owner.
            f"ReadWritePaths={cfg.site_path} -{PurePosixPath(cfg.work_app_db).parent}",
            "",
        ]
    )


def _render_heartbeats_timer() -> str:
    return "\n".join(
        [
            "[Unit]",
            "Description=Read the coordination system's signs of life every two minutes",
            "",
            "[Timer]",
            "OnBootSec=2min",
            "OnUnitActiveSec=2min",
            "AccuracySec=10s",
            "",
            "[Install]",
            "WantedBy=timers.target",
            "",
        ]
    )


def _render_yellow_service(cfg: ObsDailyConfig) -> str:
    command = shlex.join([PYTHON, "-I", str(cfg.script("obs_yellow.py")), "--config", str(cfg.config_path)])
    return "\n".join(
        [
            "[Unit]",
            "Description=Report Nyxmon checks that stay yellow",
            "After=network-online.target",
            "Wants=network-online.target",
            "",
            "[Service]",
            "Type=oneshot",
            f"User={cfg.user}",
            f"Group={cfg.user}",
            "UMask=0027",
            f"ExecStart={command}",
            "TimeoutStartSec=1800",
            *_sandbox(cfg, writable=True),
            "",
        ]
    )


def _render_yellow_timer(on_calendar: str) -> str:
    return "\n".join(
        [
            "[Unit]",
            "Description=Report Nyxmon checks that stay yellow",
            "",
            "[Timer]",
            f"OnCalendar={on_calendar}",
            "Persistent=true",
            "AccuracySec=1min",
            "",
            "[Install]",
            "WantedBy=timers.target",
            "",
        ]
    )


def token_command(cfg: ObsDailyConfig, mode: str) -> str:
    args = [
        mode,
        cfg.influx_url,
        cfg.influx_org,
        cfg.influx_bucket,
        cfg.influx_container,
        str(cfg.token_path),
        cfg.user,
        f"{TOKEN_DESCRIPTION} {cfg.token_path}",
    ]
    return shlex.join([PYTHON, "-I", "-c", TOKEN_SCRIPT, *args])


def sender_check_command(cfg: ObsDailyConfig) -> str:
    """Load Nyxmon's notifier as ``obs_ctl.py deliver`` will (user, environment file, Python); sends nothing.

    The sender reads Nyxmon's environment file itself, as the Nyxmon user:
    ``--property=EnvironmentFile=`` would have systemd open that Nyxmon-writable
    path as root.
    """

    return shlex.join(
        [
            "systemd-run",
            "--quiet",
            "--wait",
            "--pipe",
            "--collect",
            f"--uid={cfg.user}",
            f"--gid={cfg.user}",
            f"--working-directory={cfg.nyxmon_site}",
            "--property=RuntimeMaxSec=60",
            str(cfg.nyxmon_python),
            "-I",
            str(cfg.script("obs_daily_send.py")),
            "--env-file",
            str(cfg.nyxmon_env),
            "--check",
        ]
    )


def trusted_paths_command(cfg: ObsDailyConfig) -> str:
    """Prints ``trusted`` when every file the deploy writes as root (scripts, config, token) and
    every directory above them belong to root and are not writable by group or others (a link
    counts as writable: its mode is 0777); paths that do not exist yet are skipped (their existing
    ancestors are checked). Run while planning, before the first privileged access, and again
    after the writes."""

    program = (
        "import os,sys\n"
        "bad=[]\n"
        "cut=sys.argv.index('--')\n"
        "for link in sys.argv[cut+1:]:\n"
        "    if os.path.islink(link):\n"
        "        bad.append(link)\n"
        "for target in sys.argv[1:cut]:\n"
        "    path=target\n"
        "    while True:\n"
        "        try:\n"
        "            st=os.lstat(path)\n"
        "        except FileNotFoundError:\n"
        "            parent=os.path.dirname(path)\n"
        "            if parent==path:\n"
        "                break\n"
        "            path=parent\n"
        "            continue\n"
        "        if st.st_uid!=0 or st.st_mode&0o022:\n"
        "            bad.append(path)\n"
        "        parent=os.path.dirname(path)\n"
        "        if parent==path:\n"
        "            break\n"
        "        path=parent\n"
        "print('trusted' if not bad else 'untrusted: '+' '.join(sorted(set(bad))))\n"
    )
    scripts = ("obs_pack.py", "obs_status.py", "obs_ctl.py", "obs_daily_send.py", "obs_yellow.py")
    paths = [str(cfg.script(name)) for name in scripts]
    # site_path itself belongs to the Nyxmon user; everything above it must be root's, and it is no link.
    paths += [str(cfg.config_path), str(cfg.token_path), str(cfg.site_path.parent)]
    return shlex.join([PYTHON, "-I", "-c", program, *paths, "--", str(cfg.site_path)])


def status_probe_command(cfg: ObsDailyConfig) -> str:
    """The endpoint answers with the three sections (retried while the unit starts)."""

    program = (
        "import json,sys,time,urllib.request\n"
        "for _ in range(20):\n"
        "    try:\n"
        "        d=json.load(urllib.request.urlopen(sys.argv[1],timeout=30))\n"
        "        print('sections ok' if {'pack','triage','unit_loops'}<=set(d) else 'sections missing')\n"
        "        break\n"
        "    except OSError:\n"
        "        time.sleep(1)\n"
        "else:\n"
        "    print('unreachable')\n"
    )
    return shlex.join([PYTHON, "-I", "-c", program, cfg.status_url])


# -- the deploy ----------------------------------------------------------------------------


def _put(path: PurePosixPath, content: str, *, group: str = "root", mode: str = "0644") -> OperationMeta:
    return files.put(name=f"Install {path}", src=StringIO(content), dest=str(path), user="root", group=group, mode=mode)


def _nyxmon_present(cfg: ObsDailyConfig) -> None:
    paths = (cfg.nyxmon_python, cfg.nyxmon_env, cfg.nyxmon_db)
    tests = " && ".join(f"test -e {shlex.quote(str(path))}" for path in paths)
    message = shlex.quote(f"obs_daily needs Nyxmon on this host ({cfg.nyxmon_site})")
    mark_read_only(
        server.shell(
            name="Require Nyxmon's Python, environment file and database",
            commands=[f"id -u {shlex.quote(cfg.user)} >/dev/null && {tests} || {{ echo {message} >&2; exit 1; }}"],
        )
    )


def _optional_timer(unit: str, units: tuple[str, str] | None, what: str) -> None:
    """Install ``unit``'s service and timer (their texts in ``units``), or stop and remove them when None."""

    service, timer = f"{unit}.service", f"{unit}.timer"
    if units is not None:
        service_file = systemd_unit(service, units[0])
        timer_file = systemd_unit(timer, units[1])
        service_rollout(timer, units=[service_file, timer_file])
        return

    if host.get_fact(File, path=str(UNIT_DIR / timer)):
        systemd.service(name=f"Stop {timer}", service=timer, running=False, enabled=False)
    if host.get_fact(File, path=str(UNIT_DIR / service)):
        systemd.service(name=f"Stop {service}", service=service, running=False)
    removed = [files.file(name=f"Remove {unit}", path=str(UNIT_DIR / unit), present=False) for unit in (timer, service)]
    systemd.daemon_reload(name=f"Reload removed {what} units", _if=any_changed(*removed))


def _login_openclaw_units(cfg: ObsDailyConfig) -> None:
    units = (_render_login_openclaw_service(cfg), _render_login_openclaw_timer()) if cfg.openclaw_state_db else None
    _optional_timer(cfg.login_openclaw_unit, units, "OpenClaw login")


def _heartbeats_units(cfg: ObsDailyConfig) -> None:
    units = (_render_heartbeats_service(cfg), _render_heartbeats_timer()) if cfg.work_app_db else None
    _optional_timer(cfg.heartbeats_unit, units, "heartbeat probe")


def _yellow_units(cfg: ObsDailyConfig) -> None:
    units = (_render_yellow_service(cfg), _render_yellow_timer(cfg.yellow.on_calendar)) if cfg.yellow else None
    _optional_timer(cfg.yellow_unit, units, "yellow report")


@deploy("Observability routine: daily evidence pack and status endpoint")
def deploy_obs_daily(cfg: ObsDailyConfig, secrets: SecretValues | None = None) -> None:
    del secrets  # no deploy secrets: the InfluxDB token is made on the host, Telegram is Nyxmon's
    _nyxmon_present(cfg)
    # While planning, before any fact about the target files is read (files.put reads them as root),
    # and again when the operations run.
    planned = (probe(trusted_paths_command(cfg), name="root's target paths are root-only") or "").strip()
    if planned != "trusted":
        raise DeployError(f"obs_daily: root's target paths are not root-only: {planned or 'probe failed'}")
    verify_probe(trusted_paths_command(cfg), name="root's target paths are root-only", expect="trusted")
    files.directory(name=f"Ensure {cfg.lib_dir}", path=str(cfg.lib_dir), user="root", group="root", mode="0755")
    files.directory(name=f"Ensure {cfg.config_dir}", path=str(cfg.config_dir), user="root", group=cfg.user, mode="0750")
    files.directory(
        name=f"Ensure {cfg.site_path}", path=str(cfg.site_path), user=cfg.user, group=cfg.state_group, mode="2750"
    )
    pack_script = _put(cfg.script("obs_pack.py"), PACK_SCRIPT)
    status_script = _put(cfg.script("obs_status.py"), STATUS_SCRIPT)
    _put(cfg.script("obs_ctl.py"), CTL_SCRIPT)
    _put(cfg.script("obs_daily_send.py"), SEND_SCRIPT)
    _put(cfg.script("obs_yellow.py"), YELLOW_SCRIPT)
    config = _put(cfg.config_path, render_config(cfg))

    # The read-only InfluxDB token, made only when the file is missing or no longer works.
    state = probe(token_command(cfg, "check"), name="read-only InfluxDB token")
    if (state or "").strip() != "present":
        server.shell(name="Create the read-only InfluxDB token", commands=[token_command(cfg, "ensure")])
    verify_probe(token_command(cfg, "check"), name="read-only InfluxDB token", expect="present")
    ready = "obs-daily-send: notifier ready"
    verify_probe(sender_check_command(cfg), name="Nyxmon's notifier loads with credentials", expect=ready)

    verify_probe(trusted_paths_command(cfg), name="root's scripts and config sit in root-only paths", expect="trusted")

    pack_service = systemd_unit(f"{cfg.pack_unit}.service", render_pack_service(cfg))
    pack_timer = systemd_unit(f"{cfg.pack_unit}.timer", render_pack_timer(cfg))
    service_rollout(f"{cfg.pack_unit}.timer", units=[pack_service, pack_timer])
    status_service = systemd_unit(f"{cfg.status_unit}.service", render_status_service(cfg))
    # The endpoint imports obs_pack.py and reads the config at start: either change restarts it.
    service_rollout(
        f"{cfg.status_unit}.service", units=[status_service], restart_when=[pack_script, status_script, config]
    )
    _login_openclaw_units(cfg)
    _heartbeats_units(cfg)
    _yellow_units(cfg)
    verify_probe(status_probe_command(cfg), name="status endpoint answers", expect="sections ok")


__all__ = [
    "Caps",
    "ObsDailyConfig",
    "YellowReport",
    "deploy_obs_daily",
    "render_config",
    "render_pack_service",
    "render_pack_timer",
    "render_status_service",
]
