"""``deploy_redis_install`` against the fake connector."""

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from ops_deploy.infra import RedisInstallConfig, deploy_redis_install
from ops_deploy.infra._common import keyring_state_command
from ops_deploy.infra.redis_install import (
    REDIS_KEY,
    REDIS_KEY_FINGERPRINT,
    needs_restart,
    parse_revoked_scan,
    refresh_stamp,
    render_config,
    render_preferences,
    revoked_key_scan_command,
    runs_replaced_binary,
    without_repository,
)
from ops_deploy.testing import FakeRun, run_deploy_fake
from tests import fakehost
from tests.fakehost import LINUX

PASSWORD = SecretStr("redis-fixture-password")
CFG = RedisInstallConfig(requirepass_enabled=True)
CONF = "/etc/redis/redis.conf"
NOAUTH = "(error) NOAUTH Authentication required."
WRITE = "Redis | Write /etc/redis/redis.conf"
PING = "Redis | Check redis-server answers PING"
NEW_KEY = "/usr/share/keyrings/redis-archive-keyring.asc"


def config_file(content: str, mode: str = "-rw-r-----", group: str = "redis") -> dict[str, Any]:
    return {**fakehost.file(CONF, content), **fakehost.stat(CONF, group=group, mode=mode)}


def converged(cfg: RedisInstallConfig = CFG, password: SecretStr | None = PASSWORD, **probe: str) -> dict[str, Any]:
    state = {"ping": NOAUTH, "conf": "1000", "start": "2000", **probe}
    return {
        **LINUX,
        "command -v apt-get": ["/usr/bin/apt-get"],
        **fakehost.apt_cache_fresh(),
        **fakehost.deb_installed("redis-server", "redis-tools"),
        **fakehost.stat("/var/lib/redis", user="redis", mode="drwxr-x---"),
        **fakehost.stat("/var/log/redis", user="redis", mode="drwxr-xr-x"),
        **fakehost.directory("/etc/redis"),
        **config_file(render_config(cfg, password)),
        **fakehost.service("redis-server.service"),
        "printf 'ping|%s": [f"{key}|{value}" for key, value in state.items()],
        "stat -c %a ": ["755"],
    }


def run(responses: dict[str, Any], cfg: RedisInstallConfig = CFG, password: SecretStr | None = PASSWORD) -> FakeRun:
    result = run_deploy_fake(deploy_redis_install, cfg, password, responses=responses)
    assert result.succeeded, result.error
    return result


def test_converged_host_changes_nothing_but_the_check() -> None:
    result = run(converged())

    assert result.mutating_changed_ops == []
    assert result.changed_ops == [PING]
    # The check reads the password from stdin; nothing else carries it.
    assert result.stdin == [(result.stdin[0][0], PASSWORD.get_secret_value() + "\n")]
    assert "REDISCLI_AUTH" in result.stdin[0][0]
    assert "redis-cli -h 127.0.0.1 -p 6379 PING" in result.stdin[0][0]
    assert PASSWORD.get_secret_value() not in result.all_text()


def test_changed_config_is_backed_up_written_and_applied() -> None:
    responses = converged()
    responses.update(config_file("# apt default\n"))

    result = run(responses)

    assert result.mutating_changed_ops == [
        "Redis | Back up /etc/redis/redis.conf",
        WRITE,
        "Redis | Restart redis-server for the new configuration",
    ]
    backup = next(c for c in result.executed_commands if "umask 077" in c)
    assert backup == (
        'b=/etc/redis/redis.conf."$$".$(date +%Y-%m-%d@%H:%M:%S)~ && (umask 077 && cp /etc/redis/redis.conf "$b") '
        '&& chown root:redis "$b" && chmod 0640 "$b"'
    )
    # The file itself goes over stdin to the secret installer, never as an upload.
    assert result.uploaded_paths == []
    assert PASSWORD.get_secret_value() not in result.all_text()


def test_restart_can_be_turned_off() -> None:
    cfg = RedisInstallConfig(requirepass_enabled=True, restart_on_change=False)
    responses = converged(cfg)
    responses.update(config_file("# apt default\n"))

    result = run(responses, cfg)

    assert not any("restart" in command for command in result.executed_commands)


def test_server_answering_without_password_is_restarted() -> None:
    result = run(converged(ping="PONG"))

    assert result.mutating_changed_ops == ["Redis | Restart redis-server if it runs an older configuration"]
    assert "systemctl restart redis-server" in result.executed_commands


def test_config_newer_than_server_is_applied() -> None:
    result = run(converged(conf="3000"))

    assert result.mutating_changed_ops == ["Redis | Restart redis-server if it runs an older configuration"]


def test_needs_restart() -> None:
    cfg = RedisInstallConfig()
    assert needs_restart(cfg, ["ping|PONG", "conf|1", "start|2"]) is None
    assert needs_restart(cfg, ["ping|PONG", "conf|2", "start|2"]) is None
    assert needs_restart(cfg, ["ping|PONG", "conf|3", "start|2"]) == "redis.conf is newer than the running server"
    # Unknown times (stopped server, missing file) never trigger a restart.
    assert needs_restart(cfg, ["ping|", "conf|3", "start|"]) is None
    assert needs_restart(RedisInstallConfig(restart_on_change=False), ["conf|3", "start|2"]) is None
    assert needs_restart(CFG, ["ping|PONG", "conf|1", "start|2"]) == "Redis answers without a password"


def test_loose_backups_are_restricted() -> None:
    responses = converged()
    responses["find /etc/redis -maxdepth 1"] = ["/etc/redis/redis.conf.1.2025-01-01@00:00:00~"]

    result = run(responses)

    assert result.mutating_changed_ops == ["Redis | Restrict earlier Redis configuration backups"]
    assert "chmod 0640 '/etc/redis/redis.conf.1.2025-01-01@00:00:00~'" in result.executed_commands


def test_without_password() -> None:
    cfg = RedisInstallConfig(bind_addresses=("127.0.0.1",), check_host="::1")

    result = run(converged(cfg, None), cfg, None)

    assert result.mutating_changed_ops == []
    assert result.stdin == []
    assert "redis-cli -h ::1 -p 6379 PING" in "\n".join(result.executed_commands)


def test_fresh_host() -> None:
    result = run({**LINUX, "command -v apt-get": ["/usr/bin/apt-get"]})

    commands = "\n".join(result.executed_commands)
    assert "redis-server redis-tools" in commands
    assert "umask 077" not in commands  # nothing to back up yet
    # The package may create them setgid after planning; cleared after creation.
    assert commands.index("mkdir -p /etc/redis") < commands.index("chmod u-s,g-s,o-t /etc/redis")
    assert any(name == WRITE for name in result.changed_ops)


def test_official_repository() -> None:
    cfg = RedisInstallConfig(add_official_repo=True, apt_suite="noble")

    result = run({**LINUX, "command -v apt-get": ["/usr/bin/apt-get"]}, cfg, None)

    # The shipped key, never one downloaded on the host.
    assert not any("curl" in c or "dearmor" in c for c in result.executed_commands)
    assert result.upload(NEW_KEY) == REDIS_KEY.read_bytes()
    assert result.upload("/etc/apt/sources.list.d/redis-official.sources").decode() == (
        "Components: main\nEnabled: yes\nX-Repolib-Name: redis-official\n"
        f"Signed-By: {NEW_KEY}\n"
        "Suites: noble\nTypes: deb\nURIs: https://packages.redis.io/deb\n"
    )
    assert "Redis | Update apt cache for the Redis repository" in result.mutating_changed_ops


@pytest.mark.parametrize(
    ("password", "message"),
    [
        (None, "a password is required"),
        (SecretStr(""), "a password is required"),
        (SecretStr("ChangeMe"), "placeholder"),
        (SecretStr("two words"), "whitespace"),
        (SecretStr("line\nbreak"), "whitespace"),
        (SecretStr('quote"broken'), "quotes"),
        (SecretStr("'single'"), "quotes"),
    ],
)
def test_refuses_bad_passwords(password: SecretStr | None, message: str) -> None:
    result = run_deploy_fake(deploy_redis_install, CFG, password, responses=converged())

    assert not result.succeeded
    assert message in str(result.error)
    assert result.executed_commands == []


@pytest.mark.parametrize(
    "fields",
    [
        {"bind_addresses": ()},
        {"bind_addresses": ("127.0.0.1 0.0.0.0",)},
        {"port": 70000},
        {"databases": 0},
        {"maxmemory": "1 gb"},
        {"maxmemory_policy": "lru"},
        {"appendfsync": "sometimes"},
        {"tcp_backlog": 0},
        {"timeout": -1},
        {"save_rules": ("900",)},
        {"validate_config": True},
        {"package_version": "7.4.12 "},
        {"package_version": "redis-server=7.4.12"},
        {"package_version": ""},
        {"unknown": 1},
    ],
)
def test_config_rejects(fields: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        RedisInstallConfig(**fields)


def test_setgid_directories_are_cleared_like_ansible() -> None:
    # The Ubuntu package creates /etc/redis setgid; Ansible's chmod clears it.
    # First match wins: the specific response goes before the generic one.
    responses = {"stat -c %a /etc/redis": ["2755"], **converged()}

    result = run(responses)

    assert "chmod u-s,g-s,o-t /etc/redis" in result.executed_commands
    assert result.mutating_changed_ops == ["Redis | Clear special mode bits on /etc/redis"]


@pytest.mark.skipif(shutil.which("od") is None, reason="needs od")
@pytest.mark.parametrize(
    ("content", "state"),
    [
        (None, "missing"),
        (b"", "missing"),
        (b"-----BEGIN PGP PUBLIC KEY BLOCK-----\n", "armored"),
        (b"\x99\x01\x8d\x04\x5e", "binary"),  # old-format public-key packet, as gpg --dearmor writes it
        (b"\xc6\x01\x0d", "binary"),  # new-format public-key packet
        (b"<html>", "other"),
    ],
)
def test_keyring_state_command_prints_only_a_word(tmp_path: Path, content: bytes | None, state: str) -> None:
    keyring = tmp_path / "keyring.gpg"
    if content is not None:
        keyring.write_bytes(content)

    done = subprocess.run(["sh", "-c", keyring_state_command(str(keyring))], capture_output=True, check=True)

    assert done.stdout == f"{state}\n".encode()


OLD = "6:7.4.1-1rl1~bullseye1"
NEW = "6:7.4.12-1rl1~noble1"
PINNED = RedisInstallConfig(add_official_repo=True, apt_suite="noble", package_version=NEW)
PREFS = "/etc/apt/preferences.d/redis"
SOURCES = "/etc/apt/sources.list.d/redis-official.sources"
KEY = NEW_KEY
RESTORE = "Redis | Restore Redis directory owners and modes after the package change"


def pinned_host(version: str, *, repo: bool = True, prefs: bool = True, binary: str = "1500") -> dict[str, Any]:
    """Converged for ``PINNED`` except for the installed version (and, optionally, repo and pin)."""

    responses = {
        **fakehost.directory("/usr/share/keyrings"),
        **fakehost.directory("/etc/apt/sources.list.d"),
        **fakehost.directory("/etc/apt/preferences.d"),
        "printf 'binary|%s": [f"binary|{binary}", "start|2000"],
        **converged(PINNED, None),
    }
    responses["dpkg -l"] = [f"ii  {name}  {version}  amd64  {name}" for name in ("redis-server", "redis-tools")] + [
        f"ii  {name}  1.0  amd64  {name}" for name in ("curl", "gnupg")
    ]
    if repo:
        sources = (
            "Components: main\nEnabled: yes\nX-Repolib-Name: redis-official\n"
            f"Signed-By: {KEY}\nSuites: noble\nTypes: deb\nURIs: https://packages.redis.io/deb\n"
        )
        responses = {
            "cat /var/lib/ops-deploy/redis-apt-refresh": [refresh_stamp(PINNED, "noble")],
            **fakehost.file(KEY, REDIS_KEY.read_text()),
            **fakehost.file(SOURCES, sources),
            **responses,
        }
    if prefs:
        responses = {**fakehost.file(PREFS, render_preferences(PINNED)), **responses}
    return responses


def test_preferences_pin_both_packages() -> None:
    assert render_preferences(PINNED) == (
        "Package: redis-server redis-tools\nPin: version 6:7.4.12-1rl1~noble1\nPin-Priority: 1001\n"
    )


def test_package_version_converged_host_changes_nothing() -> None:
    result = run(pinned_host(NEW), PINNED, None)

    assert result.mutating_changed_ops == []
    assert not any("apt-get update" in c or "install" in c for c in result.executed_commands)


def test_package_version_replaces_another_installed_version() -> None:
    # A host on a local build of another suite, the repository and pin not there yet.
    result = run(pinned_host(OLD, repo=False, prefs=False), PINNED, None)

    assert result.mutating_changed_ops == [
        "Redis | Install the Redis package signing key",
        "Redis | Configure redis-official apt repository",
        "Redis | Update apt cache for the Redis repository",
        "Redis | Pin the Redis packages to 6:7.4.12-1rl1~noble1",
        "Redis | Update apt cache for Redis 6:7.4.12-1rl1~noble1",
        "Redis | Install Redis packages",
        RESTORE,
    ]
    assert result.upload(PREFS).decode() == render_preferences(PINNED)
    commands = result.executed_commands
    install = next(i for i, c in enumerate(commands) if "redis-server=6:7.4.12-1rl1~noble1" in c)
    assert "--allow-downgrades" in commands[install]
    assert "redis-tools=6:7.4.12-1rl1~noble1" in commands[install]
    # The postinst resets them while installing; restored afterwards, in the same run.
    tail = commands[install + 1 :]
    assert "chown redis:redis /var/lib/redis && chmod 0750 /var/lib/redis && chmod u-s,g-s,o-t /var/lib/redis" in tail
    assert "chown redis:redis /var/log/redis && chmod 0755 /var/log/redis && chmod u-s,g-s,o-t /var/log/redis" in tail
    assert "chown root:root /etc/redis && chmod 0755 /etc/redis && chmod u-s,g-s,o-t /etc/redis" in tail
    conf = "/etc/redis/redis.conf"
    assert f"[ ! -e {conf} ] || {{ chown root:redis {conf} && chmod 0640 {conf}; }}" in tail
    # Same redis.conf: neither written nor restarted by the deploy (the package restarts it).
    assert WRITE not in result.changed_ops
    assert "systemctl restart redis-server" not in commands


def test_package_version_downgrade_and_repo_change() -> None:
    # Back to an older build through the deploy (the rollback route): same steps, downgrade allowed.
    older = PINNED.model_copy(update={"package_version": "6:7.4.1-1rl1~noble1"})
    result = run(pinned_host(NEW), older, None)

    assert result.mutating_changed_ops == [
        "Redis | Pin the Redis packages to 6:7.4.1-1rl1~noble1",
        "Redis | Update apt cache for Redis 6:7.4.1-1rl1~noble1",
        "Redis | Install Redis packages",
        RESTORE,
    ]
    assert any("--allow-downgrades" in c and "redis-server=6:7.4.1-1rl1~noble1" in c for c in result.executed_commands)


def test_package_version_fresh_host_needs_no_restore() -> None:
    result = run({**LINUX, "command -v apt-get": ["/usr/bin/apt-get"]}, PINNED, None)

    assert RESTORE not in result.changed_ops
    assert "redis-server=6:7.4.12-1rl1~noble1" in "\n".join(result.executed_commands)
    # The new repository's index is fetched before the pinned install.
    commands = result.executed_commands
    update = max(i for i, c in enumerate(commands) if "apt-get update" in c)
    install = next(i for i, c in enumerate(commands) if "redis-server=6:7.4.12-1rl1~noble1" in c)
    assert update < install


def test_without_package_version_nothing_new_is_planned() -> None:
    # The default keeps the role's behaviour: no pin, no versioned install, no restore.
    cfg = RedisInstallConfig(add_official_repo=True, apt_suite="noble")
    responses = {**LINUX, "command -v apt-get": ["/usr/bin/apt-get"], "dpkg -l": [f"ii  redis-server  {OLD}  amd64  x"]}

    result = run(responses, cfg, None)

    names = [op.name for op in result.ops]
    assert not any("Pin the Redis" in n or "Restore Redis" in n or "Update apt cache for Redis " in n for n in names)
    assert not any(PREFS in c or "--allow-downgrades" in c for c in result.executed_commands)


REPLACED = "Redis | Restart redis-server if it runs a replaced binary"


def test_server_started_before_its_binary_was_replaced_is_restarted() -> None:
    # A policy-rc.d (containers) refuses the package's own restart.
    result = run(pinned_host(NEW, binary="3000"), PINNED, None)

    assert result.mutating_changed_ops == [REPLACED]
    assert "systemctl restart redis-server" in result.executed_commands


def test_runs_replaced_binary() -> None:
    assert runs_replaced_binary(["binary|3", "start|2"])
    assert not runs_replaced_binary(["binary|2", "start|2"])
    assert not runs_replaced_binary(["binary|1", "start|2"])
    # Unknown times (no binary, stopped server) never trigger a restart.
    assert not runs_replaced_binary(["binary|", "start|2"])
    assert not runs_replaced_binary(["binary|3", "start|"])
    assert not runs_replaced_binary([])


def test_replaced_binary_is_only_checked_with_a_package_version() -> None:
    result = run(converged())

    assert not any("binary|" in c for c in result.executed_commands)
    assert REPLACED not in [op.name for op in result.ops]


# --- packages.redis.io signing key change (2026-12-16) ---------------------------------

STAGING_SOURCES = "/etc/apt/sources.list.d/staging-trixie.sources"
REDIS_STANZA = (
    "Types: deb\nURIs: https://packages.redis.io/deb\nSuites: trixie\nComponents: main\n"
    "Signed-By: /etc/apt/keyrings/redis.gpg"
)
OTHER_STANZA = (
    "Types: deb\nURIs: https://apt.postgresql.org/pub/repos/apt\nSuites: trixie-pgdg\nComponents: main\n"
    "Signed-By: /etc/apt/keyrings/postgresql.asc"
)
# Two blank lines before the Redis paragraph, as in staging's live file.
CONSOLIDATED = f"{OTHER_STANZA}\n\n\n{REDIS_STANZA}\n\n{OTHER_STANZA.replace('postgresql', 'other')}\n"
REPO_ONLY = RedisInstallConfig(
    add_official_repo=True, apt_suite="trixie", install_server=False, repo_legacy_deb822_files=(STAGING_SOURCES,)
)
SCAN = "command -v gpg >/dev/null 2>&1 || {"
STAMP = "cat /var/lib/ops-deploy/redis-apt-refresh"


@pytest.mark.skipif(shutil.which("gpg") is None, reason="needs gpg")
def test_shipped_key_is_the_published_redis_key() -> None:
    shown = subprocess.run(
        ["gpg", "--batch", "--show-keys", "--with-colons", str(REDIS_KEY)], capture_output=True, text=True, check=True
    ).stdout
    fingerprints = [line.split(":")[9] for line in shown.splitlines() if line.startswith("fpr:")]
    # The fingerprint https://redis.io/docs/latest/operate/oss_and_stack/install/install-stack/apt/ publishes.
    assert fingerprints == [REDIS_KEY_FINGERPRINT] == ["7D18B3118601AE8E7164060C1DAFBC586C45B649"]


def test_without_repository_drops_only_the_matching_paragraph() -> None:
    cleaned = without_repository(CONSOLIDATED, REPO_ONLY, "trixie")

    assert cleaned == f"{OTHER_STANZA}\n\n{OTHER_STANZA.replace('postgresql', 'other')}\n"
    assert without_repository(cleaned, REPO_ONLY, "trixie") == cleaned
    # Last in the file, after two blank lines (staging's live layout).
    assert without_repository(f"{OTHER_STANZA}\n\n\n{REDIS_STANZA}\n", REPO_ONLY, "trixie") == f"{OTHER_STANZA}\n"
    # First in the file: the blank line after it goes.
    assert without_repository(f"{REDIS_STANZA}\n\n{OTHER_STANZA}\n", REPO_ONLY, "trixie") == f"{OTHER_STANZA}\n"
    # Valid deb822 spellings of the same paragraph: other whitespace, field
    # order and case, a trailing slash, Enabled: yes, an inline key.
    for variant in (
        "Types:deb\nURIs:   https://packages.redis.io/deb/\nsuites: trixie\nComponents: main\nSigned-By: /k.gpg",
        "Signed-By: /k.gpg\nEnabled: yes\nComponents: main\nSuites: trixie\n"
        "URIs: https://packages.redis.io/deb\nTypes: deb",
        "Types: deb\nURIs: https://packages.redis.io/deb\nSuites: trixie\nComponents: main\n"
        "Signed-By:\n -----BEGIN PGP PUBLIC KEY BLOCK-----\n .\n xx\n -----END PGP PUBLIC KEY BLOCK-----",
    ):
        assert without_repository(f"{OTHER_STANZA}\n\n{variant}\n", REPO_ONLY, "trixie") == f"{OTHER_STANZA}\n"
    # Another suite, an extra field or Enabled: no: not ours, kept.
    for text in (
        REDIS_STANZA.replace("trixie", "bookworm") + "\n",
        REDIS_STANZA + "\nArchitectures: amd64\n",
        REDIS_STANZA + "\nEnabled: no\n",
    ):
        assert without_repository(text, REPO_ONLY, "trixie") == text


def _repo_only(current: str | None, scan: list[str] | None = None) -> FakeRun:
    import base64

    found = [line.rpartition("|")[0] for line in scan or []]
    answer = ["absent"] if current is None else ["present", base64.b64encode(current.encode()).decode()]
    responses: dict[str, Any] = {
        **LINUX,
        "command -v apt-get": ["/usr/bin/apt-get"],
        f"if [ -e {STAGING_SOURCES} ]": answer,
        **fakehost.stat(STAGING_SOURCES, user="root", mode="-rw-r--r--"),
        SCAN: scan or [],
    }
    for path in found:
        responses.update(fakehost.file(path, "x"))
    return run(responses, REPO_ONLY, None)


def test_repo_only_moves_the_stanza_and_touches_no_server() -> None:
    result = _repo_only(CONSOLIDATED, ["/etc/apt/keyrings/redis.gpg|only"])

    assert result.upload(STAGING_SOURCES).decode() == (
        f"{OTHER_STANZA}\n\n{OTHER_STANZA.replace('postgresql', 'other')}\n"
    )
    (backup,) = [path for path, _ in result.uploads if path.startswith(STAGING_SOURCES + ".pre-redis-")]
    assert backup.endswith("~")
    assert result.upload(backup).decode() == CONSOLIDATED
    assert result.upload("/etc/apt/sources.list.d/redis-official.sources").decode().startswith("Components: main\n")
    names = result.mutating_changed_ops
    # The new key and source first, the old stanza and key after, then one refresh.
    assert names.index("Redis | Configure redis-official apt repository") < names.index(
        f"Redis | Remove the packages.redis.io stanza from {STAGING_SOURCES}"
    )
    assert names[-2:] == [
        "Redis | Remove /etc/apt/keyrings/redis.gpg: it holds only the revoked Redis signing key",
        "Redis | Update apt cache for the Redis repository",
    ]
    commands = "\n".join(result.executed_commands)
    assert "rm -f /etc/apt/keyrings/redis.gpg" in commands
    assert "redis-server" not in commands
    assert "redis.conf" not in commands
    assert not any("Redis packages" in n or "redis-server" in n for n in names)


def test_repo_only_without_the_stanza_or_file_keeps_the_file() -> None:
    for current in (OTHER_STANZA + "\n", None):
        result = _repo_only(current)
        assert not any(path.startswith(STAGING_SOURCES) for path, _ in result.uploads)


def test_revoked_trusted_gpg_is_removed_or_cleaned() -> None:
    only = _repo_only(None, ["/etc/apt/trusted.gpg|only"])
    assert (
        "Redis | Remove /etc/apt/trusted.gpg: it holds only the revoked Redis signing key" in only.mutating_changed_ops
    )

    mixed = _repo_only(None, ["/etc/apt/trusted.gpg|mixed"])
    commands = "\n".join(mixed.executed_commands)
    assert "--keyring /etc/apt/trusted.gpg --delete-keys 54318FA4052D1E61A6B6F7BB5F4349D6BF53AA0C" in commands
    assert 'GNUPGHOME="$home"' in commands  # never the deploy user's key database
    assert "rm -f '/etc/apt/trusted.gpg~'" in commands


def test_a_mixed_keyring_elsewhere_is_refused() -> None:
    import base64

    responses: dict[str, Any] = {
        **LINUX,
        "command -v apt-get": ["/usr/bin/apt-get"],
        f"if [ -e {STAGING_SOURCES} ]": ["present", base64.b64encode(OTHER_STANZA.encode()).decode()],
        SCAN: ["/etc/apt/trusted.gpg.d/misc.gpg|mixed"],
    }
    result = run_deploy_fake(deploy_redis_install, REPO_ONLY, None, responses=responses)
    assert not result.succeeded
    assert "next to other keys" in str(result.error)


def test_converged_repository_does_not_refresh() -> None:
    sources = (
        "Components: main\nEnabled: yes\nX-Repolib-Name: redis-official\n"
        f"Signed-By: {NEW_KEY}\nSuites: trixie\nTypes: deb\nURIs: https://packages.redis.io/deb\n"
    )
    responses: dict[str, Any] = {
        **LINUX,
        "command -v apt-get": ["/usr/bin/apt-get"],
        **fakehost.directory("/usr/share/keyrings"),
        **fakehost.directory("/etc/apt/sources.list.d"),
        **fakehost.file(NEW_KEY, REDIS_KEY.read_text()),
        **fakehost.file("/etc/apt/sources.list.d/redis-official.sources", sources),
        f"if [ -e {STAGING_SOURCES} ]": ["absent"],
        STAMP: [refresh_stamp(REPO_ONLY, "trixie")],
    }
    result = run(responses, REPO_ONLY, None)
    assert result.mutating_changed_ops == []

    # A refresh that never succeeded (no stamp, or one for another key) is
    # repeated although every file has converged; the stamp follows success only.
    for stamp in ([], ["0" * 64]):
        again = run({**responses, STAMP: stamp}, REPO_ONLY, None)
        assert again.mutating_changed_ops == ["Redis | Update apt cache for the Redis repository"]
        (command,) = [c for c in again.executed_commands if "apt-get -o" in c]
        # A source that fails to download fails the update, so no stamp is written.
        assert command.startswith("if apt-get -o APT::Update::Error-Mode=any update; then ")
        assert f"{refresh_stamp(REPO_ONLY, 'trixie')} > /var/lib/ops-deploy/redis-apt-refresh; else" in command
        # A failed refresh drops the stamp, so the next run tries again.
        assert command.endswith("else rm -f /var/lib/ops-deploy/redis-apt-refresh; exit 1; fi")


def test_without_gpg_the_keyring_check_refuses() -> None:
    responses: dict[str, Any] = {
        **LINUX,
        "command -v apt-get": ["/usr/bin/apt-get"],
        f"if [ -e {STAGING_SOURCES} ]": ["absent"],
        SCAN: ["-|nogpg"],
    }
    result = run_deploy_fake(deploy_redis_install, REPO_ONLY, None, responses=responses)
    assert not result.succeeded
    assert "gpg is missing" in str(result.error)


def test_own_keyring_holding_the_old_key_is_simply_overwritten() -> None:
    result = _repo_only(None, [f"{NEW_KEY}|only"])
    assert result.upload(NEW_KEY) == REDIS_KEY.read_bytes()
    assert not any("Remove /usr/share/keyrings/redis-archive-keyring.asc" in n for n in result.mutating_changed_ops)


def test_repo_only_needs_no_password() -> None:
    cfg = REPO_ONLY.model_copy(update={"requirepass_enabled": True})
    result = run_deploy_fake(
        deploy_redis_install,
        cfg,
        None,
        responses={**LINUX, "command -v apt-get": ["/usr/bin/apt-get"], f"if [ -e {STAGING_SOURCES} ]": ["absent"]},
    )
    assert result.succeeded, result.error


def test_an_unremovable_redis_paragraph_is_refused_before_any_change() -> None:
    for text in (REDIS_STANZA + "\nArchitectures: amd64\n", REDIS_STANZA.replace("main", "main extra") + "\n"):
        import base64

        responses: dict[str, Any] = {
            **LINUX,
            "command -v apt-get": ["/usr/bin/apt-get"],
            f"if [ -e {STAGING_SOURCES} ]": ["present", base64.b64encode(text.encode()).decode()],
        }
        result = run_deploy_fake(deploy_redis_install, REPO_ONLY, None, responses=responses)
        assert not result.succeeded
        assert "does not remove" in str(result.error)
        assert result.uploads == []


def test_parse_revoked_scan() -> None:
    assert parse_revoked_scan("/a|only\n/b c|mixed\n\nnoise\n/c|other\n") == [("/a", "only"), ("/b c", "mixed")]


@pytest.mark.parametrize(
    "fields",
    [
        {"install_server": False},
        {"add_official_repo": True, "repo_legacy_deb822_files": ("/etc/apt/sources.list.d/x.list",)},
        {"add_official_repo": True, "repo_legacy_deb822_files": ("/etc/apt/sources.list.d/redis-official.sources",)},
        {"add_official_repo": True, "repo_keyring_path": "/usr/share/keyrings/redis.gpg"},
    ],
)
def test_repository_config_rejects(fields: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        RedisInstallConfig(**fields)


@pytest.mark.skipif(shutil.which("gpg") is None, reason="needs gpg")
def test_revoked_key_scan_command_on_real_keyrings(tmp_path: Path) -> None:
    import os
    import tempfile

    # A short home: gpg-agent's socket path must fit into sun_path.
    home = Path(tempfile.mkdtemp(prefix="g"))
    env = {**os.environ, "GNUPGHOME": str(home)}

    def gpg(*args: str) -> str:
        return subprocess.run(["gpg", "--batch", *args], capture_output=True, text=True, check=True, env=env).stdout

    fprs = []
    for name in ("old", "other"):
        gpg("--passphrase", "", "--quick-gen-key", f"{name} <{name}@example.invalid>", "ed25519", "sign", "never")
        listing = gpg("--with-colons", "--list-keys", f"{name}@example.invalid")
        fprs.append(next(line.split(":")[9] for line in listing.splitlines() if line.startswith("fpr:")))
    old, other = fprs
    keys = tmp_path / "keys"
    keys.mkdir()
    (keys / "only.asc").write_text(gpg("--armor", "--export", old))
    (keys / "mixed.gpg").write_bytes(
        subprocess.run(["gpg", "--batch", "--export", old, other], capture_output=True, check=True, env=env).stdout
    )
    (keys / "clean.asc").write_text(gpg("--armor", "--export", other))
    (keys / "junk").write_text("<html>")

    command = revoked_key_scan_command((old,), (f"{keys}/*",))
    done = subprocess.run(["sh", "-c", command], capture_output=True, text=True, check=False, env=env)

    subprocess.run(["gpgconf", "--kill", "gpg-agent"], check=False, env=env)
    shutil.rmtree(home, ignore_errors=True)
    assert sorted(parse_revoked_scan(done.stdout)) == [(f"{keys}/mixed.gpg", "mixed"), (f"{keys}/only.asc", "only")]


def test_a_matching_stamp_still_refreshes_when_the_source_is_rewritten() -> None:
    result = run(
        {
            **LINUX,
            "command -v apt-get": ["/usr/bin/apt-get"],
            f"if [ -e {STAGING_SOURCES} ]": ["absent"],
            STAMP: [refresh_stamp(REPO_ONLY, "trixie")],
        },
        REPO_ONLY,
        None,
    )
    assert "Redis | Update apt cache for the Redis repository" in result.mutating_changed_ops


def test_own_keyring_mixing_the_old_key_with_others_is_refused() -> None:
    import base64

    responses: dict[str, Any] = {
        **LINUX,
        "command -v apt-get": ["/usr/bin/apt-get"],
        f"if [ -e {STAGING_SOURCES} ]": ["present", base64.b64encode(OTHER_STANZA.encode()).decode()],
        SCAN: [f"{NEW_KEY}|mixed"],
    }
    result = run_deploy_fake(deploy_redis_install, REPO_ONLY, None, responses=responses)
    assert not result.succeeded
    assert "next to other keys" in str(result.error)


def test_a_redis_paragraph_without_signed_by_is_refused() -> None:
    unsigned = REDIS_STANZA.rpartition("\n")[0]
    assert without_repository(unsigned + "\n", REPO_ONLY, "trixie") == unsigned + "\n"
    import base64

    responses: dict[str, Any] = {
        **LINUX,
        "command -v apt-get": ["/usr/bin/apt-get"],
        f"if [ -e {STAGING_SOURCES} ]": ["present", base64.b64encode((unsigned + "\n").encode()).decode()],
    }
    result = run_deploy_fake(deploy_redis_install, REPO_ONLY, None, responses=responses)
    assert not result.succeeded
    assert "does not remove" in str(result.error)


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs sh")
def test_failed_refresh_drops_the_stamp(tmp_path: Path) -> None:
    from ops_deploy.infra import redis_install

    stamp = tmp_path / "stamp"
    stamp.write_text("old\n")
    responses: dict[str, Any] = {
        **LINUX,
        "command -v apt-get": ["/usr/bin/apt-get"],
        f"if [ -e {STAGING_SOURCES} ]": ["absent"],
    }
    result = run(responses, REPO_ONLY, None)
    (command,) = [c for c in result.executed_commands if "apt-get -o" in c]
    script = command.replace(redis_install.REFRESH_STAMP, str(stamp)).replace(
        "apt-get -o APT::Update::Error-Mode=any update", "false"
    )
    assert subprocess.run(["sh", "-c", script], check=False).returncode == 1
    assert not stamp.exists()


def test_cleanup_alone_also_refreshes_and_own_keyring_is_scanned() -> None:
    sources = (
        "Components: main\nEnabled: yes\nX-Repolib-Name: redis-official\n"
        f"Signed-By: {NEW_KEY}\nSuites: trixie\nTypes: deb\nURIs: https://packages.redis.io/deb\n"
    )
    responses: dict[str, Any] = {
        **LINUX,
        "command -v apt-get": ["/usr/bin/apt-get"],
        **fakehost.directory("/usr/share/keyrings"),
        **fakehost.directory("/etc/apt/sources.list.d"),
        **fakehost.file(NEW_KEY, REDIS_KEY.read_text()),
        **fakehost.file("/etc/apt/sources.list.d/redis-official.sources", sources),
        **fakehost.file("/etc/apt/keyrings/redis.gpg", "x"),
        f"if [ -e {STAGING_SOURCES} ]": ["absent"],
        STAMP: [refresh_stamp(REPO_ONLY, "trixie")],
        SCAN: ["/etc/apt/keyrings/redis.gpg|only"],
    }
    result = run(responses, REPO_ONLY, None)
    assert result.mutating_changed_ops == [
        "Redis | Remove /etc/apt/keyrings/redis.gpg: it holds only the revoked Redis signing key",
        "Redis | Update apt cache for the Redis repository",
    ]
    scans = [c for c in result.fact_commands if c.startswith(SCAN)]
    assert scans
    assert all(NEW_KEY in c for c in scans)
