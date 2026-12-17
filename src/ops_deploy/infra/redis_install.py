"""Redis from apt with a managed ``redis.conf`` (the ``redis_install`` role).

The password is a deploy argument, not part of the config, so the config can
be logged and compared freely. ``redis.conf`` holds it, so it is written with
:func:`~ops_deploy.ops.secret_file` and never shown in a diff. The data
directory is only created and its owner and mode set; nothing in it is
touched.
"""

from __future__ import annotations

import base64
import hashlib
import shlex
from collections.abc import Generator, Mapping
from io import StringIO
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pyinfra import host
from pyinfra.api import DeployError, deploy, operation
from pyinfra.api.operation import OperationMeta
from pyinfra.facts.deb import DebPackages
from pyinfra.facts.files import File
from pyinfra.facts.server import Command, Date, Which
from pyinfra.operations import apt, files, server, systemd

from ops_deploy.base._common import AbsolutePath, RoleConfig, output, require_linux
from ops_deploy.core.config import UnixUser
from ops_deploy.core.secrets import SecretContent
from ops_deploy.helpers import mark_read_only
from ops_deploy.infra._common import codename, deb822_sources, directory, sources_path
from ops_deploy.infra.postgres_install import PackageName, RepoWord, Url
from ops_deploy.ops import secret_file, secret_stdin

# The packages.redis.io signing key, as served at https://packages.redis.io/keys/deb
# since the old key was revoked (2026-12-16) and checked against the fingerprint
# the Redis APT install page publishes. Shipped with ops-deploy and installed as
# is: a host never trusts a key it downloaded itself.
REDIS_KEY = Path(__file__).with_name("files") / "redis-packages.asc"
REDIS_KEY_FINGERPRINT = "7D18B3118601AE8E7164060C1DAFBC586C45B649"
# The key that signed packages.redis.io until 2026-12-16 (https://packages.redis.io/gpg).
# Redis declared it compromised and revoked; every apt keyring holding it is removed.
REDIS_REVOKED_FINGERPRINTS = ("54318FA4052D1E61A6B6F7BB5F4349D6BF53AA0C",)
# Where apt reads keys from; the scan for revoked keys looks only here.
APT_KEY_LOCATIONS = ("/usr/share/keyrings/*", "/etc/apt/keyrings/*", "/etc/apt/trusted.gpg", "/etc/apt/trusted.gpg.d/*")
APT_TRUSTED = "/etc/apt/trusted.gpg"
# Written after an ``apt-get update`` with the current key and source succeeded.
REFRESH_STAMP = "/var/lib/ops-deploy/redis-apt-refresh"

# A Debian package version: optional epoch, upstream version, optional revision.
DebVersion = Annotated[str, Field(pattern=r"^([0-9]+:)?[0-9][A-Za-z0-9.+~-]*$")]

MaxmemoryPolicy = Literal[
    "noeviction",
    "allkeys-lru",
    "volatile-lru",
    "allkeys-lfu",
    "volatile-lfu",
    "allkeys-random",
    "volatile-random",
    "volatile-ttl",
]


def _single_word(value: str) -> str:
    if not value or any(ch.isspace() or ch in "\"'" for ch in value):
        raise ValueError(f"not a single redis.conf word: {value!r}")
    return value


class RedisInstallConfig(RoleConfig):
    package_name: PackageName = "redis-server"
    add_official_repo: bool = False
    apt_repo: Url = "https://packages.redis.io/deb"
    # None: the host's release codename, as the role's ansible_distribution_release.
    apt_suite: RepoWord | None = None
    apt_components: tuple[RepoWord, ...] = ("main",)
    # The shipped :data:`REDIS_KEY`, armored (apt reads a ``.asc`` keyring as such).
    repo_keyring_path: AbsolutePath = "/usr/share/keyrings/redis-archive-keyring.asc"
    # Consolidated ``.sources`` files (staging's Debian 13 upgrade) that still
    # carry their own packages.redis.io stanza: once ``redis-official.sources``
    # is written, a paragraph there with this repository's Types, URIs, Suites
    # and Components is removed (a ``~`` backup of the file is kept), whatever
    # its Signed-By, so apt sees the repository once and with the new key.
    repo_legacy_deb822_files: tuple[AbsolutePath, ...] = ()
    # False: only the official repository (key, sources, revoked keys removed);
    # no package, ``redis.conf``, directory or service is touched. For a host
    # whose Redis another deploy set up (staging).
    install_server: bool = True
    # None (the role): apt installs the packages once and never changes an
    # installed version. A version: ``package_name`` and ``redis-tools`` are
    # installed at exactly that version (upgraded or downgraded) and pinned
    # there in ``preferences_path``, so ``apt upgrade`` keeps them.
    package_version: DebVersion | None = None
    preferences_path: AbsolutePath = "/etc/apt/preferences.d/redis"

    bind_addresses: tuple[str, ...] = Field(default=("127.0.0.1", "::1"), min_length=1)
    port: int = Field(default=6379, ge=1, le=65535)
    protected_mode: bool = True
    supervised_mode: Literal["systemd", "upstart", "auto", "no"] = "systemd"
    databases: int = Field(default=16, gt=0)
    requirepass_enabled: bool = False

    save_rules: tuple[str, ...] = ("900 1", "300 10", "60 10000")
    appendonly: bool = False
    appendfilename: str = Field(default="appendonly.aof", pattern=r"^[A-Za-z0-9._-]+$")
    appendfsync: Literal["always", "everysec", "no"] = "everysec"
    maxmemory: str = Field(default="0", pattern=r"^[0-9]+([kmgKMG]?[bB]?)?$")
    maxmemory_policy: MaxmemoryPolicy = "noeviction"
    tcp_backlog: int = Field(default=511, gt=0)
    timeout: int = Field(default=0, ge=0)
    tcp_keepalive: int = Field(default=300, ge=0)
    stop_writes_on_bgsave_error: bool = True
    loglevel: Literal["debug", "verbose", "notice", "warning", "nothing"] = "notice"
    log_dir: AbsolutePath = "/var/log/redis"
    # None: <log_dir>/redis-server.log.
    logfile: AbsolutePath | None = None

    # The role can try a candidate config in a throwaway redis-server first;
    # that is not ported (it is off in every inventory) and refused.
    validate_config: Literal[False] = False

    config_path: AbsolutePath = "/etc/redis/redis.conf"
    data_dir: AbsolutePath = "/var/lib/redis"
    user: UnixUser = "redis"
    group: UnixUser = "redis"
    service_name: str = Field(default="redis-server", pattern=r"^[A-Za-z0-9_.@-]+$")
    restart_on_change: bool = True
    # Address the final PING uses; None: the first bind address.
    check_host: str | None = None

    @field_validator("repo_keyring_path")
    @classmethod
    def _armored_keyring(cls, value: str) -> str:
        if not value.endswith(".asc"):
            raise ValueError("repo_keyring_path holds the armored key: apt reads it only as *.asc")
        return value

    @field_validator("repo_legacy_deb822_files")
    @classmethod
    def _legacy_sources(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for path in value:
            if not path.endswith(".sources") or path == sources_path("redis-official"):
                raise ValueError(f"legacy sources must be .sources files other than redis-official.sources: {path}")
        return value

    @model_validator(mode="after")
    def _repo_only_needs_repo(self) -> RedisInstallConfig:
        if not self.install_server and not self.add_official_repo:
            raise ValueError("install_server false only manages the official repository: set add_official_repo")
        return self

    @field_validator("bind_addresses")
    @classmethod
    def _bind_words(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(_single_word(item) for item in value)

    @field_validator("check_host")
    @classmethod
    def _check_word(cls, value: str | None) -> str | None:
        return None if value is None else _single_word(value)

    @field_validator("save_rules")
    @classmethod
    def _save_rules(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for rule in value:
            seconds, _, changes = rule.partition(" ")
            if not (seconds.isdigit() and changes.isdigit()):
                raise ValueError(f"save rule must be '<seconds> <changes>': {rule!r}")
        return value

    @property
    def log_path(self) -> str:
        return self.logfile or f"{self.log_dir}/redis-server.log"


def _yes(value: bool) -> str:
    return "yes" if value else "no"


def render_config(cfg: RedisInstallConfig, password: SecretStr | None) -> str:
    """``redis.conf.j2`` from the role, byte for byte."""

    auth = (
        f"requirepass {password.get_secret_value()}\n"
        if cfg.requirepass_enabled and password is not None
        else "# requirepass disabled\n"
    )
    if cfg.maxmemory in ("0", "0b", "0B"):
        memory = "# maxmemory unlimited\n"
    else:
        memory = f"maxmemory {cfg.maxmemory}\nmaxmemory-policy {cfg.maxmemory_policy}\n"
    save = "".join(f"save {rule}\n" for rule in cfg.save_rules) if cfg.save_rules else 'save ""\n'
    return (
        "# Managed by Ansible (redis_install role)\n\n"
        f"port {cfg.port}\ntcp-backlog {cfg.tcp_backlog}\ntimeout {cfg.timeout}\ntcp-keepalive {cfg.tcp_keepalive}\n\n"
        f"bind {' '.join(cfg.bind_addresses)}\n\n"
        f"protected-mode {_yes(cfg.protected_mode)}\ndaemonize no\nsupervised {cfg.supervised_mode}\n"
        f"databases {cfg.databases}\n\n"
        f"{auth}\n"
        f"dir {cfg.data_dir}\n\n"
        f"{memory}\n"
        f"{save}\n"
        f'appendonly {_yes(cfg.appendonly)}\nappendfilename "{cfg.appendfilename}"\nappendfsync {cfg.appendfsync}\n\n'
        f'loglevel {cfg.loglevel}\nlogfile "{cfg.log_path}"\n'
        f"stop-writes-on-bgsave-error {_yes(cfg.stop_writes_on_bgsave_error)}\n"
    )


def render_preferences(cfg: RedisInstallConfig) -> str:
    """The apt pin for ``package_version`` (priority 1001: also wins over a newer version)."""

    return f"Package: {cfg.package_name} redis-tools\nPin: version {cfg.package_version}\nPin-Priority: 1001\n"


def _version_changes(cfg: RedisInstallConfig) -> bool:
    """Whether an installed Redis package is not at ``package_version`` (decided while planning)."""

    installed = host.get_fact(DebPackages) or {}
    return any(
        set(installed[name]) != {cfg.package_version} for name in (cfg.package_name, "redis-tools") if name in installed
    )


def _install_pinned(cfg: RedisInstallConfig) -> bool:
    """Pin and install ``package_version``; True when it replaces an installed version."""

    files.put(
        name=f"Pin the Redis packages to {cfg.package_version}",
        src=StringIO(render_preferences(cfg)),
        dest=cfg.preferences_path,
        user="root",
        group="root",
        mode="0644",
    )
    changing = _version_changes(cfg)
    if changing:
        apt.update(name=f"Update apt cache for Redis {cfg.package_version}")
    apt.packages(
        name="Install Redis packages",
        packages=[f"{cfg.package_name}={cfg.package_version}", f"redis-tools={cfg.package_version}"],
        update=True,
        cache_time=3600,
        allow_downgrades=True,
    )
    return changing


def _restore_directories(cfg: RedisInstallConfig, config_dir: str) -> None:
    """Owners and modes the packages' maintainer scripts reset when they change version.

    ``files.directory`` puts owner and mode back, but ``chmod 0755`` keeps the
    setgid bit the package sets, and whether to clear it was decided from the
    directories as they were while planning; without this the next run would
    still change them.
    """

    commands = []
    for path, owner, mode in (
        (cfg.data_dir, f"{cfg.user}:{cfg.group}", "0750"),
        (cfg.log_dir, f"{cfg.user}:{cfg.group}", "0755"),
        (config_dir, "root:root", "0755"),
    ):
        quoted = shlex.quote(path)
        commands.append(f"chown {shlex.quote(owner)} {quoted} && chmod {mode} {quoted} && chmod u-s,g-s,o-t {quoted}")
    config = shlex.quote(cfg.config_path)
    # redis.conf is kept on an upgrade (``--force-confold``); a dpkg-statoverride may still own it.
    commands.append(f"[ ! -e {config} ] || {{ chown root:{shlex.quote(cfg.group)} {config} && chmod 0640 {config}; }}")
    server.shell(name="Restore Redis directory owners and modes after the package change", commands=commands)


def _check_password(cfg: RedisInstallConfig, password: SecretStr | None) -> None:
    if not cfg.requirepass_enabled:
        return
    secret = password.get_secret_value() if password is not None else ""
    if not secret:
        raise DeployError("redis_install: a password is required when requirepass_enabled is set")
    if secret.lower() in ("changeme", "password"):
        raise DeployError("redis_install: the password must not be a placeholder")
    if any(ch.isspace() or ch in "\"'" for ch in secret) or not secret.isprintable():
        # It goes into redis.conf unquoted: whitespace ends the directive and
        # Redis's parser treats quotes specially.
        raise DeployError("redis_install: the password must not contain whitespace, quotes or control characters")


def _stale_probe(cfg: RedisInstallConfig) -> str:
    """Prints ``ping|<reply>``, ``conf|<mtime>`` and ``start|<epoch>``; no secret involved."""

    unit = shlex.quote(cfg.service_name)
    return (
        f"printf 'ping|%s\\n' \"$(redis-cli -p {cfg.port} PING 2>&1)\"; "
        f"printf 'conf|%s\\n' \"$(stat -c %Y {shlex.quote(cfg.config_path)} 2>/dev/null)\"; "
        f"started=$(systemctl show -p ActiveEnterTimestamp --value {unit}); "
        f'printf \'start|%s\\n\' "$(date -d "$started" +%s 2>/dev/null)"'
    )


def needs_restart(cfg: RedisInstallConfig, lines: list[str]) -> str | None:
    """Why the running server does not match ``redis.conf``, or None."""

    values = dict(line.partition("|")[::2] for line in lines)
    if cfg.requirepass_enabled and values.get("ping", "").strip() == "PONG":
        return "Redis answers without a password"
    conf, start = values.get("conf", ""), values.get("start", "")
    if cfg.restart_on_change and conf.isdigit() and start.isdigit() and int(conf) > int(start):
        return "redis.conf is newer than the running server"
    return None


@operation()
def _restart_if_stale(cfg: RedisInstallConfig) -> Generator[str, None, None]:
    # The role checks this after starting the service: the package starts
    # Redis with its own config before ours is written, and a run that changes
    # nothing would otherwise leave it so. The role also tries the configured
    # password; that needs the secret in a probe, so the config file time is
    # compared with the server's start time instead.
    reason = needs_restart(cfg, (host.get_fact(Command, command=_stale_probe(cfg)) or "").splitlines())
    if reason is None:
        host.noop(f"{cfg.service_name} runs the current configuration")
        return
    yield f"systemctl restart {shlex.quote(cfg.service_name)}"


def _binary_probe(cfg: RedisInstallConfig) -> str:
    """Prints ``binary|<ctime>`` (when the installed ``redis-server`` was replaced) and ``start|<epoch>``."""

    unit = shlex.quote(cfg.service_name)
    return (
        'printf \'binary|%s\\n\' "$(stat -L -c %Z "$(command -v redis-server)" 2>/dev/null)"; '
        f"started=$(systemctl show -p ActiveEnterTimestamp --value {unit}); "
        f'printf \'start|%s\\n\' "$(date -d "$started" +%s 2>/dev/null)"'
    )


def runs_replaced_binary(lines: list[str]) -> bool:
    """Whether the server started before its binary was replaced (unknown times: no)."""

    values = dict(line.partition("|")[::2] for line in lines)
    binary, start = values.get("binary", ""), values.get("start", "")
    return binary.isdigit() and start.isdigit() and int(binary) > int(start)


@operation()
def _restart_if_replaced(cfg: RedisInstallConfig) -> Generator[str, None, None]:
    # The packages restart Redis after a version change only through
    # invoke-rc.d, which a policy-rc.d may refuse; checked when it runs, so a
    # restart the package did make is not repeated.
    if not runs_replaced_binary((host.get_fact(Command, command=_binary_probe(cfg)) or "").splitlines()):
        host.noop(f"{cfg.service_name} runs the installed redis-server")
        return
    yield f"systemctl restart {shlex.quote(cfg.service_name)}"


def _ping(cfg: RedisInstallConfig, password: SecretStr | None) -> None:
    target = shlex.join(["redis-cli", "-h", cfg.check_host or cfg.bind_addresses[0], "-p", str(cfg.port), "PING"])
    check = f'[ "$({target})" = PONG ]'
    label = f"Check {cfg.service_name} answers PING"
    if cfg.requirepass_enabled and password is not None:
        command = f"IFS= read -r REDISCLI_AUTH && export REDISCLI_AUTH && {check}"
        mark_read_only(
            secret_stdin(name=label, command=command, content=SecretContent(password.get_secret_value() + "\n"))
        )
    else:
        mark_read_only(server.shell(name=label, commands=[check]))


def _deb822_fields(lines: list[str]) -> dict[str, str] | None:
    """One deb822 paragraph as ``{lower-case field: whitespace-normalised value}``; None if malformed."""

    fields: dict[str, str] = {}
    last = ""
    for line in lines:
        if line.startswith("#"):
            continue
        if line[:1] in (" ", "\t"):
            if not last:
                return None
            fields[last] += " " + line.strip()
            continue
        key, colon, value = line.partition(":")
        if not colon or not key.strip() or key.strip().lower() in fields:
            return None
        last = key.strip().lower()
        fields[last] = value.strip()
    return {key: " ".join(value.split()) for key, value in fields.items()}


def _same_uri(left: str, right: str) -> bool:
    return left.rstrip("/") == right.rstrip("/")


def is_redis_paragraph(fields: dict[str, str] | None, cfg: RedisInstallConfig, suite: str) -> bool:
    """A paragraph for exactly this repository: deb, ``apt_repo``, ``suite``, ``apt_components``.

    Its Signed-By (a path or an inline key) does not matter; any further field
    except ``Enabled: yes`` makes it someone else's and it stays.
    """

    if fields is None or not set(fields) <= {"types", "uris", "suites", "components", "signed-by", "enabled"}:
        return False
    if not fields.get("signed-by"):
        # Trusted through apt's global keyrings: not the form this migration replaces.
        return False
    return (
        fields.get("types") == "deb"
        and _same_uri(fields.get("uris", ""), cfg.apt_repo)
        and fields.get("suites") == suite
        and fields.get("components") == " ".join(cfg.apt_components)
        and fields.get("enabled", "yes").lower() == "yes"
    )


def mentions_redis_repository(fields: dict[str, str] | None, cfg: RedisInstallConfig) -> bool:
    """A paragraph that still points apt at ``apt_repo`` (unparsable ones count)."""

    if fields is None:
        return True
    if fields.get("enabled", "yes").lower() == "no":
        return False
    return any(_same_uri(uri, cfg.apt_repo) for uri in fields.get("uris", "").split())


def _paragraphs(text: str) -> list[tuple[bool, list[str]]]:
    """``text`` as alternating runs: ``(True, lines)`` for a paragraph, ``(False, lines)`` for blank lines."""

    runs: list[tuple[bool, list[str]]] = []
    for line in text.split("\n"):
        filled = bool(line.strip())
        if runs and runs[-1][0] == filled:
            runs[-1][1].append(line)
        else:
            runs.append((filled, [line]))
    return runs


def without_repository(text: str, cfg: RedisInstallConfig, suite: str) -> str:
    """``text`` without each paragraph for this repository (:func:`is_redis_paragraph`).

    The blank lines before a removed paragraph go with it (after it, for the
    first one); every other paragraph and line stays byte for byte. A file
    without such a paragraph comes back unchanged.
    """

    runs = _paragraphs(text)
    drop = {
        i for i, (filled, lines) in enumerate(runs) if filled and is_redis_paragraph(_deb822_fields(lines), cfg, suite)
    }
    if not drop:
        return text
    for i in sorted(drop):
        if i > 0 and not runs[i - 1][0]:
            drop.add(i - 1)
        elif i + 1 < len(runs) and not runs[i + 1][0] and i + 1 != len(runs) - 1:
            drop.add(i + 1)
    kept = [line for i, (_, lines) in enumerate(runs) if i not in drop for line in lines]
    cleaned = "\n".join(kept)
    return "" if not cleaned.strip() else cleaned


def _still_listed(text: str, cfg: RedisInstallConfig) -> bool:
    return any(filled and mentions_redis_repository(_deb822_fields(lines), cfg) for filled, lines in _paragraphs(text))


def _read_text(path: str) -> str | None:
    quoted = shlex.quote(path)
    answer = output(f"if [ -e {quoted} ]; then echo present; base64 -w0 {quoted}; else echo absent; fi")
    status, _, data = answer.partition("\n")
    if status.strip() == "absent":
        return None
    if status.strip() != "present":
        raise DeployError(f"redis_install: could not read {path}")
    try:
        return base64.b64decode(data.strip()).decode()
    except (ValueError, UnicodeDecodeError):
        raise DeployError(f"redis_install: could not read {path} as UTF-8 text; nothing was changed") from None


def revoked_key_scan_command(
    fingerprints: tuple[str, ...] = REDIS_REVOKED_FINGERPRINTS, locations: tuple[str, ...] = APT_KEY_LOCATIONS
) -> str:
    """Shell that prints ``<path>|only`` or ``<path>|mixed`` for each apt keyring holding a revoked key.

    ``only``: every primary key in the file is revoked; ``mixed``: it holds
    other keys too. Only paths and that word come back, never key bytes.
    Without gpg it prints ``-|nogpg`` and nothing else: the keyrings cannot
    be read, and the deploy refuses rather than report a clean host.
    """

    revoked = "|".join(fingerprints)
    return (
        "command -v gpg >/dev/null 2>&1 || { echo '-|nogpg'; exit 0; }; "
        f'for f in {" ".join(locations)}; do [ -f "$f" ] || continue; '
        'keys=$(gpg --batch --show-keys --with-colons "$f" 2>/dev/null '
        '| awk -F: \'$1=="pub"{p=1;next} $1=="fpr"&&p{print $10;p=0}\'); '
        '[ -n "$keys" ] || continue; '
        f'hit=$(printf "%s\\n" "$keys" | grep -E -c -x \'{revoked}\'); '
        '[ "$hit" -gt 0 ] || continue; '
        'if [ "$hit" -eq "$(printf "%s\\n" "$keys" | wc -l)" ]; then echo "$f|only"; else echo "$f|mixed"; fi; '
        "done"
    )


def parse_revoked_scan(text: str) -> list[tuple[str, str]]:
    found = []
    for line in text.splitlines():
        path, _, kind = line.strip().rpartition("|")
        if path and kind in ("only", "mixed", "nogpg"):
            found.append((path, kind))
    return found


def _remove_revoked_keys(cfg: RedisInstallConfig) -> list[OperationMeta]:
    """Remove every apt keyring that trusts a revoked Redis key (Redis's own instruction).

    A keyring holding only revoked keys is deleted; ``/etc/apt/trusted.gpg``
    (where ``apt-key add`` put the key years ago) loses just the revoked keys,
    and is deleted when nothing else is left in it. Any other file that mixes
    a revoked key with others is refused: it is not ours to rewrite.
    """

    changed: list[OperationMeta] = []
    locations = (*APT_KEY_LOCATIONS, shlex.quote(cfg.repo_keyring_path))
    for path, kind in parse_revoked_scan(output(revoked_key_scan_command(locations=locations))):
        if kind == "nogpg":
            raise DeployError(
                "redis_install: gpg is missing, so the apt keyrings cannot be checked for the revoked "
                "Redis signing key; install gnupg first"
            )
        if path == cfg.repo_keyring_path and kind == "only":
            # Overwritten with the shipped key earlier in this run; a ring that
            # also holds other keys falls through to the refusal below.
            continue
        if path == APT_TRUSTED and kind == "mixed":
            trusted = shlex.quote(APT_TRUSTED)
            keys = " ".join(REDIS_REVOKED_FINGERPRINTS)
            revoked = "|".join(REDIS_REVOKED_FINGERPRINTS)
            changed.append(
                server.shell(
                    name=f"Remove the revoked Redis signing key from {APT_TRUSTED}",
                    # A throwaway GnuPG home: no agent, keyboxd or user key
                    # database takes the place of the explicit keyring. The
                    # result is read back; the run fails if the key is still there.
                    commands=[
                        "home=$(mktemp -d) && trap 'rm -rf \"$home\"' EXIT && "
                        f'GNUPGHOME="$home" gpg --batch --yes --no-default-keyring --keyring {trusted} '
                        f"--delete-keys {keys} && rm -f {shlex.quote(APT_TRUSTED + '~')} && "
                        f'! GNUPGHOME="$home" gpg --batch --show-keys --with-colons {trusted} '
                        f"| grep -E -q '^fpr:+({revoked}):'"
                    ],
                )
            )
        elif kind == "only":
            changed.append(
                files.file(name=f"Remove {path}: it holds only the revoked Redis signing key", path=path, present=False)
            )
        else:
            raise DeployError(
                f"redis_install: {path} holds the revoked Redis signing key next to other keys; remove it by hand"
            )
    return changed


def _remove_legacy_stanzas(cfg: RedisInstallConfig, suite: str) -> list[OperationMeta]:
    changed: list[OperationMeta] = []
    for path in cfg.repo_legacy_deb822_files:
        current = _read_text(path)
        if current is None:
            continue
        cleaned = without_repository(current, cfg, suite)
        if _still_listed(cleaned, cfg):
            # apt would see the repository twice with different keys and refuse every source.
            raise DeployError(
                f"redis_install: {path} lists {cfg.apt_repo} in a paragraph this deploy does not remove "
                "(another suite, component or field); fix it by hand, nothing was changed"
            )
        if cleaned == current:
            continue
        found = host.get_fact(File, path=path)
        info: Mapping[str, Any] = found or {}
        user, group = str(info.get("user", "root")), str(info.get("group", "root"))
        mode = str(info.get("mode", 644))
        files.put(
            name=f"Back up {path} before removing its packages.redis.io stanza",
            src=StringIO(current),
            dest=f"{path}.pre-redis-{host.get_fact(Date).strftime('%Y%m%dT%H%M%S')}~",
            user=user,
            group=group,
            mode=mode,
        )
        changed.append(
            files.put(
                name=f"Remove the packages.redis.io stanza from {path}",
                src=StringIO(cleaned),
                dest=path,
                user=user,
                group=group,
                mode=mode,
            )
        )
    return changed


def official_repository(cfg: RedisInstallConfig) -> None:
    """packages.redis.io with the shipped key, then a fresh index.

    Order: the new key, ``redis-official.sources`` pointing at it, the old
    stanzas elsewhere gone, every keyring with the revoked key removed, then
    ``apt-get update`` (:func:`_refresh_index`), so apt never sees the
    repository twice or without a key it can use.
    """

    suite = cfg.apt_suite or codename()
    if not suite:
        raise DeployError("redis_install: cannot tell the host's release codename; set apt_suite")
    keyring_dir = str(PurePosixPath(cfg.repo_keyring_path).parent)
    files.directory(name=f"Ensure {keyring_dir}", path=keyring_dir, mode="0755")
    key = files.put(
        name="Install the Redis package signing key",
        src=str(REDIS_KEY),
        dest=cfg.repo_keyring_path,
        user="root",
        group="root",
        mode="0644",
    )
    sources = files.put(
        name="Configure redis-official apt repository",
        src=StringIO(
            deb822_sources(
                name="redis-official",
                uris=cfg.apt_repo,
                suites=(suite,),
                components=cfg.apt_components,
                signed_by=cfg.repo_keyring_path,
            )
        ),
        dest=sources_path("redis-official"),
        user="root",
        group="root",
        mode="0644",
    )
    cleanup = [*_remove_legacy_stanzas(cfg, suite), *_remove_revoked_keys(cfg)]
    _refresh_index(cfg, suite, [key, sources, *cleanup])


def refresh_stamp(cfg: RedisInstallConfig, suite: str) -> str:
    """What the last successful refresh was made with: the shipped key, the keyring path and the source."""

    digest = hashlib.sha256(REDIS_KEY.read_bytes())
    digest.update(f"\0{cfg.repo_keyring_path}\0{cfg.apt_repo}\0{suite}\0{' '.join(cfg.apt_components)}".encode())
    return digest.hexdigest()


def _refresh_index(cfg: RedisInstallConfig, suite: str, trust: list[OperationMeta]) -> None:
    """``apt-get update`` until one succeeds with this key and source, recorded in :data:`REFRESH_STAMP`.

    A refresh that fails (the repository down, another source broken) leaves
    the stamp as it was, so the next run refreshes again instead of keeping a
    stale index because the files have converged.
    """

    stamp = refresh_stamp(cfg, suite)
    stale = output(f"cat {shlex.quote(REFRESH_STAMP)}").strip() != stamp
    directory_ = shlex.quote(str(PurePosixPath(REFRESH_STAMP).parent))
    server.shell(
        name="Update apt cache for the Redis repository",
        # Error-Mode=any: a source that fails to download fails the update
        # (plain apt-get update only warns and keeps the old index).
        commands=[
            # A failed refresh drops the stamp, so the next run refreshes even
            # when every file has converged by then.
            "if apt-get -o APT::Update::Error-Mode=any update; then "
            f"mkdir -p {directory_} && printf '%s\\n' {stamp} > {shlex.quote(REFRESH_STAMP)}; "
            f"else rm -f {shlex.quote(REFRESH_STAMP)}; exit 1; fi"
        ],
        # Also when the key or source file is (re)written in this run, e.g.
        # restored after something else removed it and apt dropped its index.
        _if=lambda: stale or any(op.did_change() for op in trust),
    )


@deploy("Redis")
def deploy_redis_install(cfg: RedisInstallConfig, password: SecretStr | None = None) -> None:
    """Install Redis, write ``redis.conf`` and keep the service running it."""

    require_linux("redis_install")
    if not host.get_fact(Which, command="apt-get"):
        raise DeployError("redis_install needs a Debian-family host")
    if cfg.install_server:
        _check_password(cfg, password)

    if cfg.add_official_repo:
        official_repository(cfg)
    if not cfg.install_server:
        return
    if cfg.package_version is None:
        # The role refreshes the cache on every run; an hour-old cache is enough here.
        apt.packages(
            name="Install Redis packages", packages=[cfg.package_name, "redis-tools"], update=True, cache_time=3600
        )
        changing = False
    else:
        changing = _install_pinned(cfg)

    for path, mode in ((cfg.data_dir, "0750"), (cfg.log_dir, "0755")):
        directory(path, user=cfg.user, group=cfg.group, mode=mode)
    config_dir = str(PurePosixPath(cfg.config_path).parent)
    directory(config_dir, user="root", group="root", mode="0755")
    if changing:
        _restore_directories(cfg, config_dir)

    rendered = render_config(cfg, password)
    content = SecretContent(rendered)
    config = shlex.quote(cfg.config_path)
    # The role keeps the replaced file (``backup: true``) under the same name pattern.
    current = output(f"sha256sum {config}").split(" ")[0]
    if current and current != hashlib.sha256(rendered.encode()).hexdigest():
        server.shell(
            name=f"Back up {cfg.config_path}",
            # Created private, then given the config's owner and mode: the
            # old file may hold the password and may be readable by others.
            commands=[
                f'b={config}."$$".$(date +%Y-%m-%d@%H:%M:%S)~ && (umask 077 && cp {config} "$b") '
                f'&& chown root:{shlex.quote(cfg.group)} "$b" && chmod 0640 "$b"'
            ],
        )
    written = secret_file(
        name=f"Write {cfg.config_path}",
        path=cfg.config_path,
        content=content,
        user="root",
        group=cfg.group,
        mode="0640",
    )
    # Earlier backups may hold the password too: root:<group> 0640, like the role.
    pattern = shlex.quote(f"{PurePosixPath(cfg.config_path).name}.*~")
    loose = output(
        f"find {shlex.quote(config_dir)} -maxdepth 1 -type f -name {pattern} "
        f"! \\( -user root -group {shlex.quote(cfg.group)} -perm 0640 \\)"
    ).split()
    if loose:
        quoted = " ".join(shlex.quote(path) for path in loose)
        server.shell(
            name="Restrict earlier Redis configuration backups",
            commands=[f"chown root:{shlex.quote(cfg.group)} {quoted}", f"chmod 0640 {quoted}"],
        )

    if cfg.restart_on_change:
        systemd.service(
            name=f"Restart {cfg.service_name} for the new configuration",
            service=cfg.service_name,
            restarted=True,
            _if=written.did_change,
        )
    systemd.service(name=f"Ensure {cfg.service_name}", service=cfg.service_name, running=True, enabled=True)
    _restart_if_stale(name=f"Restart {cfg.service_name} if it runs an older configuration", cfg=cfg)
    if cfg.package_version is not None:
        _restart_if_replaced(name=f"Restart {cfg.service_name} if it runs a replaced binary", cfg=cfg)
    _ping(cfg, password)
