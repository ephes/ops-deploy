"""Zulip against the fake connector, and its host scripts as far as they run without a host (synthetic data only)."""

from __future__ import annotations

import base64
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from ops_deploy.core import ConfigValidationError, SecretRef, SecretValues
from ops_deploy.services.zulip import ZulipConfig, deploy_zulip
from ops_deploy.services.zulip.deploy import (
    FILES,
    GROONGA_KEYRING,
    MASKED_UNITS,
    PACKAGES,
    RELEASE_SCRIPT,
    check_secrets,
    firewall_check,
    port_check,
    render_plain,
    render_secrets,
    render_units,
)
from ops_deploy.services.zulip.units import INTERNAL_PORTS, SERVICES, TASKS, TIMERS, UNITS
from ops_deploy.testing import FakeRun, run_deploy_fake
from tests import fakehost

SHA = "ab" * 32
P = "Deploy zulip service | "
RELEASE = "/home/zulip/deployments/13.5"
MARKER = "/var/lib/zulip-release/.ops-deploy-pending"
SETTINGS: dict[str, Any] = {
    "release_version": "13.5",
    "release_sha256": SHA,
    "secrets": SecretRef("secrets/prod/zulip.yml"),
    "host": "chat.example.invalid",
    "organisation": "Chat",
    "language": "de",
    "admin_name": "Admin",
    "admin_email": "admin@example.invalid",
    "port": 10078,
    "postgres_version": 19,
    "s3_endpoint": "https://s3.example.invalid",
    "uploads_bucket": "chat-uploads",
    "avatars_bucket": "chat-avatars",
    "allowed_networks": ("192.168.0.0/24", "100.64.0.0/10"),
    "check_address": "192.168.0.7",
}
CFG = ZulipConfig(**SETTINGS)


def values(**changes: str) -> SecretValues:
    assert CFG.secrets is not None
    made = {name: f"fixture-{name}-0123456789" for name in CFG.required_secret_keys}
    return SecretValues(CFG.secrets, {**made, **changes})


def fresh_host() -> dict[Any, Any]:
    units = ["Id=zfs-share.service", "UnitFileState=", "---", "Id=remote-fs-pre.target", "UnitFileState=static", "---"]
    return {**fakehost.UBUNTU, "show server_version": ["19.0"], "zfs-share.service": units}


def installed_host(*packages: str) -> dict[Any, Any]:
    return {**fresh_host(), **fakehost.deb_installed(*PACKAGES, *packages)}


def running_host() -> dict[Any, Any]:
    """Only the state of the release: files count as missing, so this is not a converged host."""

    return {
        **installed_host("postgresql-19-pgdg-pgroonga"),
        f"cat {RELEASE}/.ops-deploy/ready": [SHA],
        "readlink /home/zulip/deployments/current": [RELEASE],
        "from zerver_realm": ["Chat"],
    }


def deploy(responses: dict[Any, Any], cfg: ZulipConfig = CFG) -> FakeRun:
    run = run_deploy_fake(deploy_zulip, cfg, values(), responses=responses)
    assert run.succeeded, run.error
    return run


def index(commands: list[str], part: str) -> int:
    return next(number for number, command in enumerate(commands) if part in command)


def test_first_run_order() -> None:
    commands = deploy(fresh_host()).executed_commands

    order = [
        f"touch {MARKER}",
        "ln -s /dev/null /etc/systemd/system/rabbitmq-server.service",
        "apt-get install",
        "postgresql-19-pgdg-pgroonga",
        "systemctl daemon-reload",
        f"{RELEASE_SCRIPT} prepare 13.5 {SHA}",
        f"{RELEASE_SCRIPT} switch 13.5",
        "http://127.0.0.1:10078/health",
        f"{RELEASE_SCRIPT} bootstrap ",
        f"rm -f {MARKER}",
    ]
    found = [index(commands, part) for part in order]
    assert found == sorted(found)
    # PostgreSQL and the other services of the host must not restart because of a package.
    installs = [command for command in commands if "apt-get install" in command]
    assert len(installs) == 2
    assert all("NEEDRESTART_SUSPEND=1" in command for command in installs)
    assert any("apt-mark hold postgresql-19-pgdg-pgroonga libgroonga0" in command for command in commands)
    for shared in ("postgresql", "redis-server", "nginx", "traefik"):
        assert not any(re.search(rf"systemctl (re)?(start|load)[a-z-]* {shared}", command) for command in commands)


def test_secrets_only_travel_over_stdin() -> None:
    run = deploy(fresh_host())

    visible = "\n".join(run.executed_commands) + "".join(data.decode(errors="replace") for _, data in uploads(run))
    sent = "".join(base64.b64decode("".join(payload.split())).decode() for _, payload in run.stdin)
    for name in CFG.required_secret_keys:
        assert values()[name] not in visible
        assert values()[name] in sent


def uploads(run: FakeRun) -> list[tuple[str, bytes]]:
    return [(path, run.upload(path)) for path in dict.fromkeys(item[0] for item in run.uploads)]


def test_new_configuration_restarts_but_neither_builds_nor_migrates() -> None:
    commands = deploy(running_host()).executed_commands

    assert index(commands, f"{RELEASE_SCRIPT} refresh") < index(commands, "systemctl restart zulip.target")
    assert not any(f"{RELEASE_SCRIPT} prepare" in command or "switch" in command for command in commands)
    assert not any("manage.py shell" in command for command in commands)
    assert not any("apt-get install" in command for command in commands)


def test_another_version_is_built_beside_the_running_one() -> None:
    responses = {
        **running_host(),
        f"cat {RELEASE}/.ops-deploy/ready": [],
        "readlink /home/zulip/deployments/current": ["/home/zulip/deployments/13.4"],
    }
    commands = deploy(responses).executed_commands

    assert index(commands, f"prepare 13.5 {SHA}") < index(commands, "switch 13.5")
    assert not any("systemctl restart zulip.target" in command for command in commands)


def test_a_switch_that_broke_off_is_finished() -> None:
    commands = deploy({**running_host(), "/switching && echo yes": ["yes"]}).executed_commands
    assert any(f"{RELEASE_SCRIPT} switch 13.5" in command for command in commands)


def test_the_name_of_the_organisation_follows_the_configuration() -> None:
    commands = deploy({**running_host(), "from zerver_realm": ["Old name"]}).executed_commands
    assert any("zulip-release bootstrap" in command and '"name": "Chat"' in command for command in commands)


def test_needs_the_right_postgresql() -> None:
    run = run_deploy_fake(deploy_zulip, CFG, values(), responses=dict(fakehost.UBUNTU))
    assert not run.succeeded
    assert "PostgreSQL 19" in str(run.error)


@pytest.mark.parametrize(
    "change",
    [
        {"release_version": "13.5; id"},
        {"release_sha256": "latest"},
        {"user": "chat"},
        {"site_path": "/srv/zulip"},
        {"avatars_bucket": "chat-uploads"},
        {"port": 9800},
        {"s3_endpoint": "http://s3.example.invalid/path"},
        {"organisation": 'a"b'},
        {"allowed_networks": ()},
    ],
)
def test_refused_settings(change: dict[str, Any]) -> None:
    with pytest.raises(ConfigValidationError):
        ZulipConfig(**{**SETTINGS, **change})


@pytest.mark.parametrize("value", ["short", "with space 0123456789", 'quote"0123456789012', "line\nbreak0123456789"])
def test_secrets_that_would_break_the_files(value: str) -> None:
    with pytest.raises(ValueError, match="redis_password") as error:
        check_secrets(CFG, values(redis_password=value))
    assert value not in str(error.value)


def test_settings_keep_everything_at_home() -> None:
    scope: dict[str, Any] = {}
    exec(render_plain(CFG)["/etc/zulip/settings.py"], scope)

    assert scope["EXTERNAL_HOST"] == "chat.example.invalid"
    assert scope["ZULIP_SERVICE_PUSH_NOTIFICATIONS"] is False
    assert scope["ZULIP_SERVICE_SUBMIT_USAGE_STATISTICS"] is False
    assert scope["ENABLE_GRAVATAR"] is False
    assert scope["JITSI_SERVER_URL"] is None
    assert scope["NAVIGATION_TOUR_VIDEO_URL"] is None
    assert "EMAIL_HOST" not in scope
    assert scope["REDIS_PORT"] == 6380
    assert scope["USING_PGROONGA"] is True


def test_secrets_file() -> None:
    lines = render_secrets(CFG, values()).reveal().decode().splitlines()
    assert lines[1] == "[secrets]"
    assert "s3_key = fixture-s3_access_key-0123456789" in lines
    assert len(lines) == 2 + len(CFG.required_secret_keys)


def test_units() -> None:
    units = render_units(CFG)

    target = units["zulip.target"]
    for name in (*SERVICES, *TIMERS):
        assert name in target
        assert "PartOf=zulip.target" in units[name]
    for unit in UNITS:
        text = units[f"{unit.name}.service"]
        assert "User=zulip\n" in text
        assert "Slice=zulip.slice\n" in text
        assert f"MemoryMax={unit.memory}\n" in text
        assert "ProtectSystem=strict\n" in text
        # Redis, memcached and RabbitMQ run before the first release is linked as `current`.
        assert ("WorkingDirectory=/home/zulip/deployments/current\n" in text) == unit.app
    # Nothing listens on an address of the host.
    commands = " ".join(unit.command for unit in UNITS)
    assert set(re.findall(r"\d+\.\d+\.\d+\.\d+", commands)) == {"127.0.0.1"}
    assert set(TASKS) == {name.removeprefix("zulip-").removesuffix(".timer") for name in TIMERS}


def test_memory_of_all_units_together_is_limited() -> None:
    run = deploy(fresh_host())
    assert "[Slice]\nMemoryMax=6G\n" in run.upload("/etc/systemd/system/zulip.slice").decode()


def test_nothing_that_uses_the_database_starts_while_it_is_replaced() -> None:
    condition = "ConditionPathExists=!/var/lib/zulip-release/stopped"
    for unit in UNITS:
        assert (condition in render_units(CFG)[f"{unit.name}.service"]) == unit.app
    assert condition in render_units(CFG)["zulip-web.socket"]


def test_only_root_zulip_and_the_monitoring_get_to_the_ports() -> None:
    rules = render_plain(CFG, [1003])["/etc/zulip/firewall.nft"]
    front, behind = (line for line in rules.splitlines() if "reject" in line)
    assert "dport 10078 meta skuid != { root, zulip, 1003 }" in front
    assert "meta skuid != { root, zulip }" in behind
    for port in INTERNAL_PORTS:
        assert re.search(rf"[ {{]{port}[, ]", behind)
    units = render_units(CFG)
    for unit in UNITS:
        assert "Requires=zulip-firewall.service\nAfter=zulip-firewall.service" in units[f"{unit.name}.service"]


def test_the_monitoring_needs_a_user_on_the_host() -> None:
    cfg = ZulipConfig(**{**SETTINGS, "health_users": ("monitor",)})
    run = deploy({**fresh_host(), "id -u monitor": ["1003"]}, cfg)
    assert b"{ root, zulip, 1003 }" in run.upload("/etc/zulip/firewall.nft")
    run = run_deploy_fake(deploy_zulip, cfg, values(), responses=fresh_host())
    assert not run.succeeded
    assert "health_users not on this host: monitor" in str(run.error)
    with pytest.raises(ValueError, match="nobody"):
        ZulipConfig(**{**SETTINGS, "health_users": ("nobody",)})


@pytest.mark.parametrize(("runuser", "code"), [("true", 0), ("echo 6380", 1), ("exit 1", 1)])
def test_the_firewall_check_fails_for_an_open_port_and_without_a_probe(runuser: str, code: int) -> None:
    script = f"runuser() ( {runuser} ); {firewall_check(CFG)}"
    assert subprocess.run(["sh", "-c", script], capture_output=True).returncode == code


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_nginx_fetches_attachments_like_the_endpoint_says(scheme: str) -> None:
    cfg = CFG.model_copy(update={"s3_endpoint": f"{scheme}://s3.example.invalid:9000"})
    assert f'map "" $s3_scheme {{ default {scheme}; }}' in render_plain(cfg)["/etc/zulip/nginx/nginx.conf"]


def test_the_port_check_covers_nginx_and_is_valid_shell() -> None:
    check = port_check(CFG)
    assert "sport = :10078" in check
    assert "sport = :5672" in check
    subprocess.run(["sh", "-n", "-c", check], check=True)


@pytest.mark.parametrize("name", ["zulip-release.sh", "rabbitmq-user.sh"])
def test_scripts_parse(name: str) -> None:
    subprocess.run(["bash", "-n", str(FILES / name)], check=True)


def test_route_is_for_the_home_network_only() -> None:
    run = deploy(fresh_host())
    route = yaml.safe_load(run.upload("/etc/traefik/dynamic/zulip.yml"))
    for router in route["http"]["routers"].values():
        assert "ClientIP(`192.168.0.0/24`)" in router["rule"]
        assert "ClientIP(`100.64.0.0/10`)" in router["rule"]
    assert route["http"]["services"]["zulip"]["loadBalancer"]["servers"] == [{"url": "http://127.0.0.1:10078"}]


def test_only_groonga_comes_from_its_repository() -> None:
    run = deploy(fresh_host())
    preferences = run.upload("/etc/apt/preferences.d/groonga").decode()
    assert "Package: *\nPin: origin packages.groonga.org\nPin-Priority: -1\n" in preferences
    assert f"Signed-By: {GROONGA_KEYRING}" in run.upload("/etc/apt/sources.list.d/groonga.sources").decode()


def test_the_services_of_the_packages_are_masked_first() -> None:
    commands = deploy(fresh_host()).executed_commands
    install = index(commands, "apt-get install")
    for unit in MASKED_UNITS:
        assert index(commands, f"/dev/null /etc/systemd/system/{unit}") < install


def test_a_service_that_was_there_before_stays() -> None:
    there = installed_host("postgresql-19-pgdg-pgroonga", *MASKED_UNITS.values())
    commands = deploy({**running_host(), **there}).executed_commands
    assert not any("/dev/null" in command and "/etc/systemd/system" in command for command in commands)


COMMON_PP = """
  $versions = {
    'go-camo' => {
      'version'   => '2.7.3',
      'goversion' => '1260',
      'sha256'    => {
        'amd64'   => 'AMD',
        'aarch64' => 'ARM',
      },
    },

    'smokescreen-src' => {
      'version' => '464b',
      'sha256'  => 'SRC',
    },
"""


def test_tool_pins_come_from_the_release(tmp_path: Path) -> None:
    hashes = {"AMD": "a" * 64, "ARM": "b" * 64, "SRC": "c" * 64}
    text = COMMON_PP
    for name, value in hashes.items():
        text = text.replace(name, value)
    manifest = tmp_path / "puppet/zulip/manifests/common.pp"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(text)
    scripts = tmp_path / "scripts/lib"
    scripts.mkdir(parents=True)
    (scripts / "install-uv").write_text(f"version=0.13.4\ndeclare -A sha256=(\n    [x86_64]={'d' * 64}\n)\n")
    (scripts / "install-node").write_text(
        f'version=24.1.0\n    x86_64)\n        tarball="node-v$version-linux-x64.tar.xz"\n        sha256={"e" * 64}\n'
    )

    def pin(*args: str) -> subprocess.CompletedProcess[str]:
        command = [sys.executable, "-I", str(FILES / "tool-pin.py"), str(tmp_path), *args]
        return subprocess.run(command, capture_output=True, text=True, check=False)

    assert pin("go-camo", "x86_64").stdout.split() == ["2.7.3", "a" * 64, "1260"]
    assert pin("go-camo", "aarch64").stdout.split() == ["2.7.3", "b" * 64, "1260"]
    assert pin("smokescreen-src", "x86_64").stdout.split() == ["464b", "c" * 64]
    assert pin("uv", "x86_64").stdout.split() == ["0.13.4", "d" * 64]
    assert pin("node", "x64").stdout.split() == ["24.1.0", "e" * 64]
    assert pin("tusd", "x86_64").returncode != 0
    assert pin("uv", "aarch64").returncode != 0
