"""``deploy_traefik`` against the fake connector, and its host files against golden renders."""

import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from ops_deploy.infra import (
    FileCertificate,
    TraefikDeployConfig,
    TraefikLogFilesConfig,
    deploy_traefik,
    deploy_traefik_log_files,
    traefik_deploy,
)
from ops_deploy.infra.traefik_deploy import (
    render_certificates,
    render_logrotate,
    render_static,
    render_unit,
)
from ops_deploy.testing import FakeRun, run_deploy_fake
from tests import fakehost
from tests.fakehost import LINUX
from tests.goldens import assert_golden

CHECKSUM = "sha256:" + "a" * 64
CFG = TraefikDeployConfig(version="3.7.13", checksum=CHECKSUM, letsencrypt_email="ops@example.org")
STATIC = "/etc/traefik/traefik.toml"
UNIT = "/etc/systemd/system/traefik.service"
LOGROTATE = "/etc/logrotate.d/traefik"
CERTS = "/etc/traefik/dynamic/certificates.yml"
RESTART = "Traefik | Restart Traefik for the new configuration"
CHECKS = ["Traefik | Wait for Traefik on port 80", "Traefik | Check Traefik is active"]
WEB = ("nginx.service", "apache2.service", "caddy.service", "lighttpd.service")
CERT = FileCertificate(
    cert_file="/etc/letsencrypt/live/x/fullchain.pem", key_file="/etc/letsencrypt/live/x/privkey.pem"
)


def web_units(**states: dict[str, str]) -> dict[str, Any]:
    lines: list[str] = []
    for unit in WEB:
        state = {"LoadState": "not-found", "ActiveState": "inactive", "UnitFileState": "", **states.get(unit, {})}
        lines += [f"Id={unit}", *(f"{key}={value}" for key, value in state.items()), "---"]
    return {"for unit in nginx.service": lines}


def converged(cfg: TraefikDeployConfig = CFG, /, **extra: Any) -> dict[str, Any]:
    responses = {
        **LINUX,
        "cat /proc/1/comm": ["systemd"],
        "/usr/local/bin/traefik version": ["Version:      3.7.13", "Codename:     x"],
        "command -v ufw": ["/usr/sbin/ufw"],
        "command -v apt-get": ["/usr/bin/apt-get"],
        "ufw show added": [
            "Added user rules (see 'ufw status' for running firewall):",
            "ufw allow 80/tcp",
            "ufw allow 443/tcp",
        ],
        **web_units(),
        **fakehost.file(STATIC, render_static(cfg)),
        **fakehost.file(UNIT, render_unit(cfg)),
        **fakehost.file(LOGROTATE, render_logrotate(cfg)),
        **fakehost.stat("/etc/traefik/acme/acme.json", mode="-rw-------"),
        **fakehost.directory("/etc/traefik/acme", mode="drwx------"),
        **fakehost.directory("/etc/traefik/dynamic"),
        **fakehost.directory("/etc/traefik"),
        **fakehost.directory("/var/log/traefik"),
        **fakehost.directory("/etc/systemd/system"),
        **fakehost.directory("/etc/logrotate.d"),
        "stat -c %a ": ["755"],
        "getent group adm": ["adm:x:4:syslog,vector"],
        **fakehost.stat("/var/log/traefik/access.log", group="adm", mode="-rw-r-----"),
        **fakehost.stat("/var/log/traefik/traefik.log", group="adm", mode="-rw-r-----"),
        **fakehost.service("traefik.service"),
    }
    responses.update(extra)
    return responses


def run(responses: dict[str, Any], cfg: TraefikDeployConfig = CFG) -> FakeRun:
    return run_deploy_fake(deploy_traefik, cfg, responses=responses)


def ok(responses: dict[str, Any], cfg: TraefikDeployConfig = CFG) -> FakeRun:
    result = run(responses, cfg)
    assert result.succeeded, result.error
    return result


def test_converged_host_changes_nothing() -> None:
    result = ok(converged())

    assert result.mutating_changed_ops == []
    assert result.changed_ops == CHECKS
    assert not any("restart" in command for command in result.executed_commands)


LOG_FIND = "find /var/log/traefik -maxdepth 1 -type f"
ACCESS_LOG = "/var/log/traefik/access.log"


def test_world_readable_log_files_are_restricted_without_a_restart() -> None:
    # The access log carries client addresses and paths: root and adm only.
    result = ok(
        converged(
            **fakehost.stat(ACCESS_LOG, mode="-rw-r--r--"),
            **{LOG_FIND: [ACCESS_LOG, "/var/log/traefik/access.log-20261216.gz"]},
        )
    )

    assert result.mutating_changed_ops == [
        "Traefik | Ensure Traefik log file access.log",
        "Traefik | Restrict Traefik log files to root and adm",
    ]
    assert f"chown root:adm {ACCESS_LOG}" in result.executed_commands
    assert f"chmod 640 {ACCESS_LOG}" in result.executed_commands
    [command] = [c for c in result.executed_commands if c.startswith(LOG_FIND)]
    # Current files, numbered and dateext archives alike, matched when the
    # find runs (a rotation after planning is covered).
    assert "\\( -name 'access.log*' -o -name 'traefik.log*' \\)" in command
    assert "\\( ! -user root -o ! -group adm -o ! -perm 0640 \\)" in command
    assert command.endswith("-exec chown root:adm {} + -exec chmod 0640 {} +")
    assert not any("restart" in c for c in result.executed_commands)


def test_log_files_take_the_configured_group() -> None:
    cfg = CFG.model_copy(update={"log_group": "loggers"})
    result = ok(
        converged(
            cfg,
            **{"getent group loggers": ["loggers:x:990:"]},
            **fakehost.stat(ACCESS_LOG, group="loggers", mode="-rw-r-----"),
            **fakehost.stat("/var/log/traefik/traefik.log", group="loggers", mode="-rw-r-----"),
        ),
        cfg,
    )

    assert result.mutating_changed_ops == []
    assert "    create 0640 root loggers\n" in render_logrotate(cfg)


def test_missing_log_group_is_refused_before_any_change() -> None:
    result = run(converged(**{"getent group adm": []}))

    assert "log group adm does not exist" in str(result.error)
    assert result.executed_commands == []


def test_log_group_must_be_a_group_name() -> None:
    with pytest.raises(ValueError, match="log_group"):
        CFG.model_validate({**CFG.model_dump(), "log_group": "adm; rm -rf /"})


def log_files_host(**extra: Any) -> dict[str, Any]:
    """A hand-managed Traefik: no traefik.log, its own lines go to the journal."""

    return {
        **LINUX,
        **fakehost.directory("/etc/logrotate.d"),
        **fakehost.file(LOGROTATE, render_logrotate(TraefikLogFilesConfig())),
        "getent group adm": ["adm:x:4:syslog,vector"],
        **fakehost.stat(ACCESS_LOG, group="adm", mode="-rw-r-----"),
        **extra,
    }


def test_log_files_alone_touch_neither_traefik_nor_its_configuration() -> None:
    cfg = TraefikLogFilesConfig()
    old = render_logrotate(cfg).replace("create 0640 root adm", "create 0644 root root")
    result = run_deploy_fake(
        deploy_traefik_log_files,
        cfg,
        responses=log_files_host(
            **fakehost.file(LOGROTATE, old),
            **fakehost.stat(ACCESS_LOG, mode="-rw-r--r--"),
            **{LOG_FIND: [ACCESS_LOG, f"{ACCESS_LOG}.2.gz"]},
        ),
    )

    assert result.succeeded, result.error
    # No traefik.log is created on a host whose Traefik does not write one.
    assert result.mutating_changed_ops == [
        "Traefik log files | Configure Traefik log rotation",
        "Traefik log files | Ensure Traefik log file access.log",
        "Traefik log files | Restrict Traefik log files to root and adm",
    ]
    assert result.upload(LOGROTATE).decode() == render_logrotate(CFG)
    assert not any("systemctl" in command or "/etc/traefik" in command for command in result.executed_commands)


def test_log_files_alone_converge() -> None:
    result = run_deploy_fake(deploy_traefik_log_files, TraefikLogFilesConfig(), responses=log_files_host())

    assert result.succeeded, result.error
    assert result.changed_ops == []


def test_log_files_alone_need_the_log_group() -> None:
    result = run_deploy_fake(
        deploy_traefik_log_files, TraefikLogFilesConfig(), responses=log_files_host(**{"getent group adm": []})
    )

    assert "log group adm does not exist" in str(result.error)
    assert result.executed_commands == []


def test_changed_static_config_is_written_then_traefik_restarts() -> None:
    result = ok(converged(**fakehost.file(STATIC, "# old\n")))

    assert result.mutating_changed_ops == ["Traefik | Write the Traefik static config", RESTART]
    assert result.upload(STATIC).decode() == render_static(CFG)
    assert "systemctl restart traefik.service" in result.executed_commands


def test_changed_unit_reloads_systemd_and_restarts() -> None:
    result = ok(converged(**fakehost.file(UNIT, "[Unit]\n")))

    assert result.mutating_changed_ops == [
        "Traefik | Write the Traefik unit",
        "Traefik | Reload systemd for the Traefik unit",
        RESTART,
    ]


def test_invalid_static_config_never_reaches_the_host(monkeypatch: pytest.MonkeyPatch) -> None:
    # Whatever produces it, a static config that does not parse stops the
    # deploy while planning: nothing is written and Traefik is not restarted.
    monkeypatch.setattr(traefik_deploy, "render_static", lambda cfg: '[entryPoints\n  address = ":80"\n')

    result = run(converged(**fakehost.file(STATIC, "# old\n")))

    assert not result.succeeded
    assert "not valid TOML" in str(result.error)
    assert result.executed_commands == []
    assert result.uploaded_paths == []


def test_static_config_without_entrypoints_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(traefik_deploy, "render_static", lambda cfg: "[global]\n")

    result = run(converged())

    assert "has no [entryPoints]" in str(result.error)
    assert result.executed_commands == []


def test_invalid_certificate_list_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = CFG.model_copy(update={"file_certificates": (CERT,)})
    monkeypatch.setattr(traefik_deploy, "render_certificates", lambda cfg: "tls:\n  certificates: {certFile: x}\n")

    result = run(converged(cfg), cfg)

    assert "malformed" in str(result.error)
    assert result.executed_commands == []


def test_missing_certificate_file_is_refused() -> None:
    cfg = CFG.model_copy(update={"file_certificates": (CERT,)})

    result = run(converged(cfg, **{f"test -f {CERT.cert_file}": ["present"]}), cfg)

    assert f"{CERT.key_file} is missing" in str(result.error)
    assert result.uploaded_paths == []


def test_certificates_are_written_when_configured() -> None:
    cfg = CFG.model_copy(update={"file_certificates": (CERT,)})
    present = {f"test -f {path}": ["present"] for path in (CERT.cert_file, CERT.key_file)}

    result = ok(converged(cfg, **present), cfg)

    assert result.mutating_changed_ops == ["Traefik | Write the file-provider certificates", RESTART]
    assert yaml.safe_load(result.upload(CERTS)) == {
        "tls": {"certificates": [{"certFile": CERT.cert_file, "keyFile": CERT.key_file}]}
    }


@pytest.mark.parametrize(
    "responses",
    [{"test -e /var/lib/traefik-transactions": ["enrolled"]}, {}],
    ids=["enrolled host", "transaction_required"],
)
def test_transaction_managed_hosts_are_refused(responses: dict[str, Any]) -> None:
    cfg = CFG if responses else CFG.model_copy(update={"transaction_required": True})

    result = run(converged(**responses, **fakehost.file(STATIC, "# old\n")), cfg)

    assert "guarded Traefik transaction workflow" in str(result.error)
    assert result.executed_commands == []
    assert result.uploaded_paths == []


def test_new_version_is_verified_before_the_restart() -> None:
    cfg = CFG.model_copy(update={"version": "3.7.14"})

    result = ok(converged(cfg, **{"uname -m": ["x86_64"]}), cfg)

    assert result.mutating_changed_ops == [
        "Traefik | Install Traefik 3.7.14",
        "Traefik | Check the installed Traefik is 3.7.14",
        RESTART,
    ]
    install, check, restart = result.executed_commands[:3]
    assert "traefik_v3.7.14_linux_amd64.tar.gz" in install
    assert "a" * 64 in install
    assert "sha256sum -c" in install
    assert check == "/usr/local/bin/traefik version | grep -Eq 'Version:[[:space:]]+v?3\\.7\\.14$'"
    assert restart == "systemctl restart traefik.service"


def test_failed_version_check_stops_before_the_restart() -> None:
    cfg = CFG.model_copy(update={"version": "3.7.14"})
    responses = {"version | grep -Eq": {"success": False}, **converged(cfg, **{"uname -m": ["x86_64"]})}

    result = run(responses, cfg)

    assert not result.succeeded
    assert "systemctl restart traefik.service" not in result.executed_commands


def test_fresh_host_installs_and_starts_without_restart() -> None:
    responses = {
        **LINUX,
        "cat /proc/1/comm": ["systemd"],
        "uname -m": ["aarch64"],
        **web_units(),
        "getent group adm": ["adm:x:4:"],
        **fakehost.service("traefik.service", running=False, enabled=False),
    }

    result = ok(responses)

    changed = result.mutating_changed_ops
    # Created 0640 before Traefik's first start, which would create them 0644.
    for name in ("access.log", "traefik.log"):
        assert changed.index(f"Traefik | Ensure Traefik log file {name}") < changed.index("Traefik | Ensure Traefik")
    assert f"touch {ACCESS_LOG}" in result.executed_commands
    for path in ("/etc/traefik", "/etc/traefik/dynamic", "/etc/traefik/acme", "/var/log/traefik"):
        assert f"Traefik | Ensure {path}" in changed
    assert changed.index("Traefik | Install Traefik 3.7.13") < changed.index(
        "Traefik | Write the Traefik static config"
    )
    assert any("traefik_v3.7.13_linux_arm64.tar.gz" in command for command in result.executed_commands)
    assert "Traefik | Ensure Traefik" in result.mutating_changed_ops
    assert "systemctl start traefik.service" in result.executed_commands
    # Not running before: the start picks up the new files, no restart.
    assert "systemctl restart traefik.service" not in result.executed_commands


def test_unknown_architecture_is_refused() -> None:
    responses = converged(**{"/usr/local/bin/traefik version": [], "uname -m": ["riscv64"]})

    assert "unknown host architecture" in str(run(responses).error)


def test_force_update_reinstalls_the_same_version() -> None:
    cfg = CFG.model_copy(update={"force_update": True, "arch": "amd64"})

    result = ok(converged(cfg), cfg)

    assert result.mutating_changed_ops[0] == "Traefik | Install Traefik 3.7.13"


def test_conflicting_web_servers_are_disarmed() -> None:
    responses = converged(
        **web_units(
            **{
                "nginx.service": {"LoadState": "loaded", "ActiveState": "active", "UnitFileState": "enabled"},
                "lighttpd.service": {"LoadState": "masked", "ActiveState": "failed", "UnitFileState": "masked"},
                "caddy.service": {"LoadState": "masked", "ActiveState": "inactive", "UnitFileState": "masked"},
            }
        )
    )

    result = ok(responses)

    assert result.mutating_changed_ops == ["Traefik | Disarm nginx.service", "Traefik | Disarm lighttpd.service"]
    assert result.executed_commands[:4] == [
        "systemctl stop nginx.service",
        "systemctl disable nginx.service",
        "systemctl mask nginx.service",
        "systemctl reset-failed lighttpd.service",
    ]


def test_web_servers_are_left_alone_when_masking_is_off() -> None:
    cfg = CFG.model_copy(update={"mask_conflicting_web_services": False})
    nginx = {"LoadState": "loaded", "ActiveState": "active", "UnitFileState": "enabled"}

    result = ok(converged(cfg, **web_units(**{"nginx.service": nginx})), cfg)

    assert result.mutating_changed_ops == []


def test_missing_firewall_rules_are_added() -> None:
    cfg = CFG.model_copy(update={"dashboard_firewall_open": True})

    result = ok(converged(cfg, **{"ufw show added": ["ufw allow 80/tcp"]}), cfg)

    assert [c for c in result.executed_commands if c.startswith("ufw")] == ["ufw allow 443/tcp", "ufw allow 8090/tcp"]


def test_firewall_is_left_alone_without_ufw_or_when_off() -> None:
    no_ufw = converged(**{"command -v ufw": [], "ufw show added": []})
    off = CFG.model_copy(update={"configure_firewall": False})

    assert ok(no_ufw).mutating_changed_ops == []
    assert ok(converged(off, **{"ufw show added": []}), off).mutating_changed_ops == []


@pytest.mark.parametrize(
    "update",
    [
        {"https_port": 80},
        {"dashboard_port": 443},
        {"dashboard_enabled": False, "metrics_port": 80},
        {"dashboard_enabled": False, "metrics_bind_address": "::1"},
    ],
)
def test_listeners_traefik_cannot_bind_are_refused(update: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        TraefikDeployConfig(checksum=CHECKSUM, letsencrypt_email="a@example.org", **update)


def test_bracketed_ipv6_metrics_bind_is_accepted() -> None:
    cfg = TraefikDeployConfig(
        checksum=CHECKSUM, letsencrypt_email="a@example.org", dashboard_enabled=False, metrics_bind_address="[::1]"
    )
    assert 'address = "[::1]:8080"' in render_static(cfg)


def test_config_validation() -> None:
    with pytest.raises(ValidationError):
        TraefikDeployConfig(letsencrypt_email="ops@example.org")  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        TraefikDeployConfig(checksum="", letsencrypt_email="ops@example.org")
    with pytest.raises(ValidationError):
        TraefikDeployConfig(checksum=CHECKSUM, letsencrypt_email='a"b@example.org')
    with pytest.raises(ValidationError, match="cover exactly"):
        TraefikDeployConfig(checksum=CHECKSUM, letsencrypt_email="a@example.org", alias_policy={"web": "delete"})
    with pytest.raises(ValidationError, match=r"3\.7\.12"):
        TraefikDeployConfig(
            checksum=CHECKSUM,
            letsencrypt_email="a@example.org",
            version="3.7.11",
            alias_policy={"web": "delete", "web-secure": "delete", "traefik": "delete"},
        )
    without_traefik = TraefikDeployConfig(
        checksum=CHECKSUM,
        letsencrypt_email="a@example.org",
        dashboard_enabled=False,
        metrics_enabled=False,
        alias_policy={"web": "delete", "web-secure": "delete"},
    )
    assert "traefik" not in without_traefik.alias_policy


# -- the host files, byte for byte -------------------------------------------

GOLDEN = Path(__file__).parent / "golden" / "traefik"
ALL_ALIASES = {"web": "delete", "web-secure": "delete", "traefik": "delete"}
GOLDEN_CASES = {
    "defaults": CFG,
    "aliases-and-certificates": CFG.model_copy(
        update={"version": "3.7.14", "alias_policy": ALL_ALIASES, "file_certificates": (CERT, CERT)}
    ),
    "nothing-on-the-traefik-entrypoint": CFG.model_copy(
        update={
            "dashboard_enabled": False,
            "metrics_enabled": False,
            "log_level": "DEBUG",
            "log_format": "common",
            "config_dir": "/srv/traefik",
            "log_dir": "/srv/log",
            "binary_path": "/usr/bin/traefik",
            "http_port": 8000,
            "https_port": 8443,
        }
    ),
    "https-read-timeout": CFG.model_copy(update={"alias_policy": ALL_ALIASES, "https_read_timeout_seconds": 600}),
}


@pytest.mark.parametrize("name", GOLDEN_CASES)
def test_host_files_are_golden(name: str) -> None:
    """The static config, the unit and logrotate: a changed byte restarts Traefik on every host."""

    cfg = GOLDEN_CASES[name]
    assert_golden(GOLDEN / name / "traefik.toml", render_static(cfg))
    assert_golden(GOLDEN / name / "traefik.service", render_unit(cfg))
    assert_golden(GOLDEN / name / "traefik.logrotate", render_logrotate(cfg))
    if cfg.file_certificates:
        assert_golden(GOLDEN / name / "certificates.yml", render_certificates(cfg))


def test_https_read_timeout_is_set_on_the_https_entrypoint_alone() -> None:
    cfg = GOLDEN_CASES["https-read-timeout"]
    plain = tomllib.loads(render_static(cfg.model_copy(update={"https_read_timeout_seconds": None})))
    static = tomllib.loads(render_static(cfg))

    # An integer is seconds for Traefik.
    assert static["entryPoints"]["web-secure"].pop("transport") == {"respondingTimeouts": {"readTimeout": 600}}
    assert static == plain
    with pytest.raises(ValidationError):  # 0 would switch the limit off
        TraefikDeployConfig(checksum=CHECKSUM, letsencrypt_email="a@example.org", https_read_timeout_seconds=0)


def test_the_access_log_keeps_the_user_agent_only_when_asked() -> None:
    plain = tomllib.loads(render_static(CFG))
    static = tomllib.loads(render_static(CFG.model_copy(update={"access_log_user_agent": True})))

    assert static["accessLog"].pop("fields") == {"headers": {"names": {"User-Agent": "keep"}}}
    assert static == plain


def test_default_release_upgrades_old_binary_with_verified_checksum() -> None:
    checksum = "sha256:363fd1d499dd6a17b9acab8650a254f9d3581f115c0d46c8f6ad21fc98743cd1"
    cfg = TraefikDeployConfig(checksum=checksum, letsencrypt_email="ops@example.org", arch="amd64")
    assert cfg.version == "3.8.3"
    result = ok(converged(cfg), cfg)
    install = next(command for command in result.executed_commands if "traefik_v3.8.3_linux_amd64.tar.gz" in command)
    assert "traefik_v3.8.3_linux_amd64.tar.gz" in install
    assert checksum.removeprefix("sha256:") in install
    assert "Traefik | Check the installed Traefik is 3.8.3" in result.mutating_changed_ops


@pytest.mark.parametrize(
    ("machine", "arch", "checksum"),
    [
        ("x86_64", "amd64", "363fd1d499dd6a17b9acab8650a254f9d3581f115c0d46c8f6ad21fc98743cd1"),
        ("aarch64", "arm64", "eba6d6d2ba625e757aa1c4eb0556aff69427939defa769199e45792d4b6dea23"),
    ],
)
def test_smoke_bootstrap_selects_the_verified_patch(machine: str, arch: str, checksum: str) -> None:
    source = (Path(__file__).parents[1] / "smoke/provision.sh").read_text()
    # Execute only variable selection, stopping before any provisioning command.
    selection, marker, _ = source.partition("install -d -m 700 /root/.ssh")
    assert marker, "smoke bootstrap variable-selection boundary is missing"
    result = subprocess.run(
        ["bash", "-s", "--", "synthetic-key"],
        input=f"uname() {{ echo {machine}; }}\n"
        + selection
        + '\nprintf "%s\\n" "$TRAEFIK_VERSION" "$ARCH" "$TRAEFIK_SHA256"\n',
        text=True,
        capture_output=True,
        check=True,
    )
    assert result.stdout.splitlines() == ["3.8.3", arch, checksum]
