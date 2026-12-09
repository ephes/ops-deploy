"""``_echoport_runner``: the fastdeploy_runner port and the runner's host access parts, on the fake host."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

import pytest
from pyinfra.api import DeployError

from ops_deploy.services._echoport_runner import (
    RunnerConfig,
    deploy_runner,
    install_runner,
    libexec_ancestors,
    service_config,
    sudoers_rule,
)
from ops_deploy.services._echoport_runner.access import (
    KnownHost,
    MinioAccess,
    WorkDir,
    alias_check,
    alias_digest,
    host_keys,
    known_host,
    known_hosts_entries,
    minio_access,
    work_dir,
)
from ops_deploy.testing import run_deploy_fake
from tests import fakehost

SCRIPT = "#!/usr/bin/env python3\nprint('runner')\n"
ANCESTORS = {"LC_ALL=C LANG=C stat -c '%u %g %a %F'": ["0 0 755 directory"] * 3}
STORED = "select data::text from service where name"


def runner(**changes: Any) -> RunnerConfig:
    values: dict[str, Any] = {
        "service": "paperless-backup",
        "description": "Paperless backup",
        "steps": ("init", "upload", "result"),
        "content": SCRIPT,
        "run_as": "root",
        **changes,
    }
    return RunnerConfig(**values)


def _file(path: str, content: str, *, group: str, mode: str) -> dict[str, Any]:
    return {
        f"sha1sum {path} ": [f"{hashlib.sha1(content.encode()).hexdigest()}  {path}"],
        f"sha256sum {path} ": [f"{hashlib.sha256(content.encode()).hexdigest()}  {path}"],
        **fakehost.stat(path, user="root", group=group, mode=mode),
    }


def refused(run: Any) -> str:
    """The deploy stopped while planning, before any command ran; the refusal's text."""

    assert isinstance(run.error, DeployError), run.error
    assert run.executed_commands == []
    return str(run.error)


def converged(cfg: RunnerConfig, **changes: Any) -> dict[str, Any]:
    """A host the role (or a first run) left: every path as the role writes it, FastDeploy in step."""

    responses: dict[str, Any] = {**ANCESTORS}
    for path in ("/usr/local/libexec", cfg.libexec_root, cfg.runner_dir, cfg.services, cfg.service_dir):
        responses.update(fakehost.directory(path))
    responses.update(fakehost.directory("/etc/sudoers.d"))
    responses.update(_file(cfg.script, SCRIPT, group=cfg.group, mode="-rwxr-x---"))
    responses.update(_file(f"{cfg.service_dir}/config.json", service_config(cfg), group="root", mode="-rw-r--r--"))
    responses.update(_file(cfg.sudoers, sudoers_rule(cfg), group="root", mode="-r--r-----"))
    responses[STORED] = [json.dumps(json.loads(service_config(cfg)))]
    responses.update(changes)
    return responses


# -- settings: the role's assert ----------------------------------------------------


def test_defaults_follow_the_role() -> None:
    cfg = runner(description=None, run_as="")

    assert cfg.runner_description == "paperless-backup"
    assert cfg.script == "/usr/local/libexec/fastdeploy/paperless-backup/backup.py"
    assert cfg.group == "deploy"
    assert cfg.service_dir == "/home/fastdeploy/site/services/paperless-backup"
    assert cfg.sudoers == "/etc/sudoers.d/paperless_backup"
    assert cfg.legacy == ("/home/fastdeploy/site/services/paperless-backup/backup.py",)
    assert cfg.python == "/home/fastdeploy/site/.venv/bin/python"


@pytest.mark.parametrize(
    "changes",
    [
        {"service": "Paperless"},
        {"service": "-backup"},
        {"script_name": ".hidden"},
        {"steps": ()},
        {"template": "paperless_backup.py.j2"},
        {"content": None},
        {"content": ""},
        {"libexec_root": "relative/root"},
        {"libexec_root": "/usr/local/../libexec"},
        {"dir": "/usr/local/libexec/fastdeploy/a/b"},
        {"dir": "/elsewhere/paperless-backup"},
        {"libexec_root": "/home/fastdeploy/site/libexec"},
        {"fastdeploy_user": "Fast"},
        {"deploy_user": "1deploy"},
        {"script_group": "Deploy"},
        {"run_as": "Root"},
        {"sudoers_file": "/etc/sudoers.d/paperless.backup"},
        {"sudoers_file": "/etc/sudoers.d/sub/paperless"},
        {"script_mode": "0777"},
    ],
)
def test_settings_the_role_refuses_are_refused(changes: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="validation error"):
        runner(**changes)


def test_ancestors_are_the_roles() -> None:
    assert libexec_ancestors("/usr/local/libexec/fastdeploy") == ["/", "/usr", "/usr/local", "/usr/local/libexec"]
    assert libexec_ancestors("/opt") == ["/"]


# -- the role's steps ----------------------------------------------------------------


def test_first_run_writes_every_path_in_the_roles_order() -> None:
    cfg = runner()
    run = run_deploy_fake(deploy_runner, cfg, responses={**ANCESTORS})

    assert run.succeeded, run.error
    names = [name.removeprefix("Echoport backup runner | ") for name in run.changed_ops]
    assert names == [
        "Ensure directory /usr/local/libexec",
        "Ensure directory /usr/local/libexec/fastdeploy",
        "Ensure directory /usr/local/libexec/fastdeploy/paperless-backup",
        "Install the paperless-backup runner script",
        "Ensure directory /home/fastdeploy/site/services",
        "Ensure directory /home/fastdeploy/site/services/paperless-backup",
        "Write config.json of paperless-backup",
        "Install sudoers rule paperless_backup",
        "Sync FastDeploy services for paperless-backup",
    ]
    commands = run.executed_commands
    for path in ("/usr/local/libexec", cfg.libexec_root, cfg.runner_dir, cfg.services, cfg.service_dir):
        assert f"chmod 755 {path}" in commands
        assert f"chown root:root {path}" in commands
    assert f"chown root:deploy {cfg.script}" in commands
    assert f"chmod 750 {cfg.script}" in commands
    assert f"chmod 644 {cfg.service_dir}/config.json" in commands
    # No directory is handed to another owner by the uploads.
    assert not any(c.startswith("chown root:deploy") and not c.endswith("backup.py") for c in commands)
    assert run.upload(cfg.script) == SCRIPT.encode()
    assert run.upload(f"{cfg.service_dir}/config.json") == service_config(cfg).encode()
    assert run.upload("/etc/sudoers.d/.ops-deploy-paperless_backup") == sudoers_rule(cfg).encode()
    sync = commands.index(
        "cd /home/fastdeploy/site && runuser -u fastdeploy -- env HOME=/home/fastdeploy "
        "/home/fastdeploy/site/.venv/bin/python commands.py syncservices"
    )
    assert sync > next(i for i, c in enumerate(commands) if c.startswith("visudo -cqf"))


def test_a_converged_host_gets_no_mutating_operation() -> None:
    cfg = runner()
    run = run_deploy_fake(deploy_runner, cfg, responses=converged(cfg))

    assert run.succeeded, run.error
    assert run.mutating_changed_ops == []
    assert not any("syncservices" in c for c in run.executed_commands)


def test_a_changed_config_json_is_synced() -> None:
    old = runner(steps=("init", "result"))
    cfg = runner()
    responses = converged(cfg)
    responses.update(_file(f"{cfg.service_dir}/config.json", service_config(old), group="root", mode="-rw-r--r--"))
    run = run_deploy_fake(deploy_runner, cfg, responses=responses)

    assert [n.removeprefix("Echoport backup runner | ") for n in run.mutating_changed_ops] == [
        "Write config.json of paperless-backup",
        "Sync FastDeploy services for paperless-backup",
    ]


@pytest.mark.parametrize("stored", [[], ['{"name": "paperless-backup"}'], ["not json"]])
def test_a_stale_fastdeploy_service_is_synced(stored: list[str]) -> None:
    cfg = runner()
    run = run_deploy_fake(deploy_runner, cfg, responses=converged(cfg, **{STORED: stored}))

    assert [n.removeprefix("Echoport backup runner | ") for n in run.mutating_changed_ops] == [
        "Sync FastDeploy services for paperless-backup",
    ]


def test_a_failed_service_probe_syncs_and_probes_again() -> None:
    cfg = runner()
    run = run_deploy_fake(deploy_runner, cfg, responses=converged(cfg, **{STORED: ["ops-deploy-probe-failed"]}))

    assert run.succeeded, run.error
    assert "Echoport backup runner | Sync FastDeploy services for paperless-backup" in run.changed_ops
    assert "Echoport backup runner | Probe again: FastDeploy service paperless-backup" in [op.name for op in run.ops]


def test_sync_false_leaves_fastdeploy_alone() -> None:
    cfg = runner(sync=False)
    run = run_deploy_fake(deploy_runner, cfg, responses={**ANCESTORS})

    assert not any("syncservices" in c or "psql" in c for c in run.executed_commands + run.fact_commands)


def test_legacy_copies_are_removed_after_the_sync() -> None:
    cfg = runner(legacy_files=("/home/fastdeploy/site/services/paperless-backup/backup.py", "/tmp/old.py"))
    responses = converged(cfg, **{STORED: []})
    for path in cfg.legacy:
        responses.update(fakehost.file(path, "old\n"))
    run = run_deploy_fake(deploy_runner, cfg, responses=responses)

    commands = run.executed_commands
    sync = next(i for i, c in enumerate(commands) if "syncservices" in c)
    removals = [i for i, c in enumerate(commands) if c.startswith("rm -f")]
    assert [commands[i] for i in removals] == [f"rm -f {path}" for path in cfg.legacy]
    assert min(removals) > sync


def test_the_installed_script_is_never_removed_as_legacy() -> None:
    cfg = runner(legacy_files=("/usr/local/libexec/fastdeploy/paperless-backup/backup.py",))
    responses = converged(cfg)
    run = run_deploy_fake(deploy_runner, cfg, responses=responses)

    assert not any(c.startswith("rm ") for c in run.executed_commands)


@pytest.mark.parametrize(
    "lines",
    [
        ["0 0 755 directory", "1000 0 755 directory", "0 0 755 directory"],
        ["0 0 755 directory", "0 50 775 directory", "0 0 755 directory"],
        ["0 0 755 directory", "0 0 757 directory", "0 0 755 directory"],
        ["0 0 755 directory", "0 0 777 symbolic link", "0 0 755 directory"],
        ["0 0 755 directory", "missing", "0 0 755 directory"],
        ["0 0 755 directory"],
        ["ops-deploy-probe-failed"],
    ],
)
def test_an_unsafe_directory_above_the_libexec_root_refuses_before_any_write(lines: list[str]) -> None:
    refused(run_deploy_fake(deploy_runner, runner(), responses={"LC_ALL=C LANG=C stat -c '%u %g %a %F'": lines}))


def test_group_writable_by_root_group_is_accepted() -> None:
    cfg = runner()
    lines = ["0 0 755 directory", "0 0 775 directory", "0 0 755 directory"]
    run = run_deploy_fake(
        deploy_runner, cfg, responses=converged(cfg, **{"LC_ALL=C LANG=C stat -c '%u %g %a %F'": lines})
    )

    assert run.succeeded, run.error


def test_a_template_is_rendered_with_the_plays_variables() -> None:
    from tests.echoport_runner_data import INPUTS, runner_sha256

    spec = INPUTS["snappymail-backup"]
    cfg = runner(service="snappymail-backup", content=None, template=spec["template"])

    def deploy() -> None:
        install_runner(cfg, spec["inputs"])

    run = run_deploy_fake(deploy, responses={**ANCESTORS})

    assert hashlib.sha256(run.upload(cfg.script)).hexdigest() == runner_sha256()["snappymail-backup"]


# -- object-store account and mc alias ------------------------------------------------

ACCOUNT_SECRET = "fixture-account-secret-0123456789abcdef"  # pragma: allowlist secret


def access(**changes: Any) -> MinioAccess:
    values: dict[str, Any] = {
        "target": "paperless",
        "os_user": "root",
        "alias": "rustfs-backup-paperless",
        "url": "http://127.0.0.1:9020",
        **changes,
    }
    return MinioAccess(**values)


def alias_probe(alias: str) -> re.Pattern[str]:
    return re.compile(rf"alias list {alias} \)")


MC_PRESENT = fakehost.mc_installed()


def access_converged(cfg: MinioAccess, access_key: str, secret: str) -> dict[Any, Any]:
    return {
        **MC_PRESENT,
        alias_probe(cfg.alias): [alias_digest(cfg.url, access_key, secret)],
        **{alias_probe(retired): ["none"] for retired in cfg.retired_aliases},
    }


def test_converged_access_is_a_noop() -> None:
    cfg = access()
    user = cfg.account.user

    def deploy() -> None:
        minio_access(cfg, access_key=user, secret_key=ACCOUNT_SECRET)

    run = run_deploy_fake(deploy, responses=access_converged(cfg, user, ACCOUNT_SECRET))

    assert run.succeeded, run.error
    assert run.mutating_changed_ops == []
    assert ACCOUNT_SECRET not in run.all_text()
    # RustFS created the account: nothing is administered, the alias proves it.
    assert not any("admin" in c for c in run.executed_commands)
    assert run.executed_commands[-1] == (
        "runuser -u root -- env HOME=/root /usr/local/bin/mc ls rustfs-backup-paperless/backups/paperless/ >/dev/null"
    )


def test_the_alias_is_imported_from_stdin_and_retired_ones_removed() -> None:
    cfg = access(retired_aliases=("minio",))
    user = cfg.account.user

    def deploy() -> None:
        minio_access(cfg, access_key=user, secret_key=ACCOUNT_SECRET)

    responses: dict[Any, Any] = {**MC_PRESENT, alias_probe(cfg.alias): ["none"], alias_probe("minio"): ["0" * 64]}
    run = run_deploy_fake(deploy, responses=responses)

    assert run.succeeded, run.error
    assert user == "bk-" + hashlib.sha256(b"paperless").hexdigest()[:17]
    assert run.mutating_changed_ops == [
        "Configure mc alias rustfs-backup-paperless of root",
        "Remove retired mc alias minio of root",
    ]
    stdin = dict(run.stdin)
    imported = next(command for command in stdin if "alias import" in command)
    assert json.loads(stdin[imported]) == {
        "url": cfg.url,
        "accessKey": user,
        "secretKey": ACCOUNT_SECRET,
        "api": "s3v4",
        "path": "auto",
    }
    assert "runuser -u root -- env HOME=/root /usr/local/bin/mc alias import rustfs-backup-paperless" in imported
    assert ACCOUNT_SECRET not in "\n".join(run.executed_commands + run.fact_commands)


def test_rclone_runner_gets_no_alias_and_changes_nothing() -> None:
    cfg = access(os_user="none")
    user = cfg.account.user

    def deploy() -> None:
        minio_access(cfg, access_key=user, secret_key=ACCOUNT_SECRET)

    run = run_deploy_fake(deploy, responses=access_converged(cfg, user, ACCOUNT_SECRET))

    assert run.succeeded, run.error
    assert run.ops == []
    assert not any("alias list" in c for c in run.fact_commands)


def test_without_mc_the_alias_reads_as_missing() -> None:
    # The registrations install mc first; while planning a host without it has no alias yet.
    check = alias_check(access(), "rustfs-backup-paperless")

    assert check.startswith("if test -e /root && test -e /usr/local/bin/mc; then ")
    assert check.endswith("else echo none; fi")


@pytest.mark.parametrize(
    "changes",
    [
        {"store": "minio"},
        {"scoped": False},
        {"rustfs_account": False},
        {"retired_aliases": ("rustfs-backup-paperless",)},
        {"alias": "1bad"},
        {"url": "ftp://x"},
        {"os_user": "Root"},
    ],
)
def test_access_the_include_refuses_is_refused(changes: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="validation error"):
        access(**changes)


@pytest.mark.parametrize(
    ("key", "secret"),
    [("", ACCOUNT_SECRET), ("bk-other", ACCOUNT_SECRET), (None, "")],
)
def test_bad_credentials_refuse_without_showing_them(key: str | None, secret: str) -> None:
    cfg = access()

    def deploy() -> None:
        minio_access(cfg, access_key=cfg.account.user if key is None else key, secret_key=secret)

    message = refused(run_deploy_fake(deploy, responses={**MC_PRESENT}))
    if secret:
        assert secret not in message


# -- work dir -------------------------------------------------------------------------

WORK = "/mnt/cryptdata/backups/tmp/homepage-staging-backup"
KINDS = "if [ -L"


def test_work_dir_parents_are_the_includes() -> None:
    cfg = WorkDir(path=WORK, owner="deploy")

    assert cfg.parents == ["/mnt/cryptdata/backups", "/mnt/cryptdata/backups/tmp"]


@pytest.mark.parametrize(
    "changes",
    [
        {"path": "relative/dir"},
        {"path": "/mnt/cryptdata/backups/../etc"},
        {"path": "/mnt/cryptdata/backups//tmp"},
        {"path": "/mnt/cryptdata/backups/tmp/"},
        {"path": "/mnt/cryptdata"},
        {"path": "/srv/elsewhere"},
        {"mount": "/"},
        {"owner": "root"},
    ],
)
def test_work_dir_the_include_refuses_is_refused(changes: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="validation error"):
        WorkDir(**{"path": WORK, "owner": "deploy", **changes})


def test_work_dir_on_a_fresh_disk() -> None:
    cfg = WorkDir(path=WORK, owner="deploy")
    responses = {"mountpoint -q": ["mounted"], KINDS: ["dir", "missing", "missing"], "getfacl": ["missing"]}
    run = run_deploy_fake(work_dir, cfg, responses=responses)

    assert run.succeeded, run.error
    commands = run.executed_commands
    # The existing parent keeps owner and mode; the new one is root-only.
    assert "chmod 700 /mnt/cryptdata/backups" not in commands
    assert "chmod 700 /mnt/cryptdata/backups/tmp" in commands
    assert "setfacl -P -m user:deploy:--x /mnt/cryptdata/backups" in commands
    assert "setfacl -P -m user:deploy:--x /mnt/cryptdata/backups/tmp" in commands
    assert f"chown deploy:deploy {WORK}" in commands
    assert f"chmod 700 {WORK}" in commands
    assert commands.index("chmod 700 /mnt/cryptdata/backups/tmp") < commands.index(
        "setfacl -P -m user:deploy:--x /mnt/cryptdata/backups/tmp"
    )


def test_work_dir_converged_is_a_noop() -> None:
    cfg = WorkDir(path=WORK, owner="deploy")
    responses = {
        "mountpoint -q": ["mounted"],
        KINDS: ["dir", "dir", "dir"],
        "getfacl": ["ok"],
        **fakehost.stat(WORK, user="deploy", mode="drwx------"),
    }
    run = run_deploy_fake(work_dir, cfg, responses=responses)

    assert run.succeeded, run.error
    assert run.mutating_changed_ops == []


@pytest.mark.parametrize(
    "responses",
    [
        {"mountpoint -q": ["missing"]},
        {"mountpoint -q": ["mounted"], KINDS: ["link", "dir", "dir"]},
        {"mountpoint -q": ["mounted"], KINDS: ["dir", "dir", "other"]},
        {"mountpoint -q": ["mounted"], KINDS: ["dir"]},
    ],
)
def test_work_dir_refuses_before_any_write(responses: dict[str, Any]) -> None:
    refused(run_deploy_fake(work_dir, WorkDir(path=WORK, owner="deploy"), responses=responses))


# -- known host -------------------------------------------------------------------------

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
OTHER = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
KNOWN = "/home/deploy/.ssh/known_hosts"


def _no_scan(name: str) -> str:
    raise AssertionError("a pinned key is never scanned")


def test_a_pin_is_used_without_scanning() -> None:
    cfg = KnownHost(name="staging.example.invalid", pin=KEY, pin_address="staging.example.invalid")

    assert host_keys(cfg, _no_scan) == [KEY]


def test_scanned_keys_are_filtered_to_the_names_ed25519_lines() -> None:
    cfg = KnownHost(name="staging.example.invalid")
    output = "\n".join(
        [
            "# staging.example.invalid:22 SSH-2.0-OpenSSH_9.8",
            f"staging.example.invalid {KEY}",
            f"staging.example.invalid {KEY}",
            f"other.example.invalid {OTHER}",
            "staging.example.invalid ssh-rsa AAAAB3Nza",
        ]
    )

    assert host_keys(cfg, lambda name: output) == [KEY]


@pytest.mark.parametrize(
    ("cfg", "scan"),
    [
        (KnownHost(name="staging.example.invalid"), ""),
        (KnownHost(name="staging.example.invalid"), f"staging.example.invalid {KEY}\nstaging.example.invalid {OTHER}"),
        (KnownHost(name="staging.example.invalid", pin="", pin_address="staging.example.invalid"), ""),
        (KnownHost(name="staging.example.invalid", pin="ssh-ed25519 AAAA", pin_address="staging.example.invalid"), ""),
        (KnownHost(name="staging.example.invalid", pin=KEY, pin_address="10.0.0.1"), ""),
    ],
)
def test_anything_but_one_good_key_refuses_before_writing(cfg: KnownHost, scan: str) -> None:
    def deploy() -> None:
        known_host(cfg, lambda name: scan)

    assert "Nothing was written" in refused(run_deploy_fake(deploy))


def test_a_missing_entry_is_appended_keeping_the_file() -> None:
    cfg = KnownHost(name="staging.example.invalid", pin=KEY, pin_address="staging.example.invalid")
    current = f"other.example.invalid {OTHER}\n"
    encoded = __import__("base64").b64encode(current.encode()).decode()

    def deploy() -> None:
        known_host(cfg, _no_scan)

    responses = {
        "base64 -w0": ["present", encoded],
        **fakehost.stat(KNOWN, user="deploy", mode="-rw-r--r--"),
    }
    run = run_deploy_fake(deploy, responses=responses)

    assert run.succeeded, run.error
    assert run.upload(KNOWN) == (current + f"staging.example.invalid {KEY}\n").encode()
    assert f"chown deploy:deploy {KNOWN}" in run.executed_commands


PRODUCTION_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAICcccccccccccccccccccccccccccccccccccccccccc"
HASHED = "|1|qn0Q8LqHG80/WEnfQft0MlKwpXM=|ztmfDHyV48mtFj6IFeMmQNf3Dao= ssh-rsa AAAAB3NzaC1yc2E"


def _entries(cfgs: list[KnownHost], current: str, lookups: dict[str, list[str]]) -> Any:
    encoded = __import__("base64").b64encode(current.encode()).decode()
    responses: dict[Any, Any] = {
        "base64 -w0": ["present", encoded],
        **{f"ssh-keygen -F {name} ": answer for name, answer in lookups.items()},
        **fakehost.stat(KNOWN, user="deploy", mode="-rw-r--r--"),
    }

    def deploy() -> None:
        known_hosts_entries(cfgs, _no_scan)

    return run_deploy_fake(deploy, responses=responses)


def test_repeated_key_lines_and_keyscan_banners_collapse_to_one_line() -> None:
    # What the register playbooks left on macmini until 2026-10-22: every run
    # appended a banner comment and another copy of the same key line.
    staging, production = "staging.example.invalid", "production.example.invalid"
    cfgs = [
        KnownHost(name=production, pin=PRODUCTION_KEY, pin_address=production),
        KnownHost(name=staging, pin=KEY, pin_address=staging),
    ]
    current = (
        f"{HASHED}\n"
        f"# {production}:22 SSH-2.0-OpenSSH_9.8\n"
        f"{production} {PRODUCTION_KEY}\n"
        f"# {staging}:22 SSH-2.0-OpenSSH_10.0\n"
        f"{staging} {KEY}\n"
        f"other.example.invalid {OTHER}\n"
        f"# other.example.invalid:22 SSH-2.0-OpenSSH_9.8\n"
        f"# {staging}:22 SSH-2.0-OpenSSH_10.0\n"
        f"{staging}  {KEY}\n"
        f"# {production}:22 SSH-2.0-OpenSSH_9.8\n"
        f"{production} {PRODUCTION_KEY}\n"
        f"{staging} ssh-rsa AAAAB3NzaC1yc2E\n"
        f"# {staging}:22 SSH-2.0-OpenSSH_10.0\n"
        f"{staging} {KEY}\n"
    )
    lookups = {
        production: [f"# Host {production} found: line 3", f"{production} {PRODUCTION_KEY}"],
        staging: [f"# Host {staging} found: line 5", f"{staging} {KEY}"],
    }

    run = _entries(cfgs, current, lookups)

    assert run.succeeded, run.error
    assert run.upload(KNOWN).decode() == (
        f"{HASHED}\n"
        f"{production} {PRODUCTION_KEY}\n"
        f"{staging} {KEY}\n"
        f"other.example.invalid {OTHER}\n"
        f"# other.example.invalid:22 SSH-2.0-OpenSSH_9.8\n"
        f"{staging} ssh-rsa AAAAB3NzaC1yc2E\n"
    )
    assert f"chown deploy:deploy {KNOWN}" in run.executed_commands
    assert [op for op in run.changed_ops if "known_hosts" in op or KNOWN in op] == [
        f"Remove duplicate known_hosts lines of {production}, {staging} from {KNOWN}"
    ]


STAGING = "staging.example.invalid"
# A real hashed entry of STAGING (HMAC-SHA1 of the name with this salt), as ssh-keygen -F matches it.
HASHED_STAGING = "|1|qn0Q8LqHG80/WEnfQft0MlKwpXM=|rUK5iX4/8iylb2L46UaGi2Ppeis="


@pytest.mark.parametrize(
    "lookup",
    [
        [f"# Host {STAGING} found: line 2", f"{STAGING} {OTHER}"],
        [
            f"# Host {STAGING} found: line 4",
            f"{STAGING} {KEY}",
            f"# Host {STAGING} found: line 2",
            f"{STAGING} {OTHER}",
        ],
    ],
)
def test_a_pin_never_replaces_another_ed25519_key(lookup: list[str]) -> None:
    cfgs = [KnownHost(name=STAGING, pin=KEY, pin_address=STAGING)]
    current = f"{HASHED}\n{STAGING} {OTHER}\nother.example.invalid {OTHER}\n{STAGING} {KEY}\n"

    message = refused(_entries(cfgs, current, {STAGING: lookup}))

    assert f"another ed25519 key for {STAGING} than its pin" in message
    assert "Nothing was written" in message


def test_a_pin_never_replaces_a_hashed_ed25519_entry() -> None:
    cfgs = [KnownHost(name=STAGING, pin=KEY, pin_address=STAGING)]
    current = f"other.example.invalid {OTHER}\n{HASHED_STAGING} {OTHER}\n"
    lookup = [f"# Host {STAGING} found: line 2", f"{HASHED_STAGING} {OTHER}"]

    message = refused(_entries(cfgs, current, {STAGING: lookup}))

    assert f"another ed25519 key for {STAGING} than its pin (line 2)" in message


def test_a_failed_lookup_refuses() -> None:
    cfgs = [KnownHost(name=STAGING, pin=KEY, pin_address=STAGING)]
    failed = ["", "ops-deploy-probe-failed"]

    message = refused(_entries(cfgs, f"{STAGING} {OTHER}\n", {STAGING: failed}))

    assert f"ssh-keygen -F {STAGING} could not read {KNOWN}" in message


def test_a_name_must_be_lowercase() -> None:
    # OpenSSH looks up the lowercased name; ssh-keygen -F would miss a hashed conflict otherwise.
    with pytest.raises(ValueError, match="String should match pattern"):
        KnownHost(name=STAGING.upper(), pin=KEY, pin_address=STAGING.upper())


def test_a_pin_keeps_other_key_types_and_markers() -> None:
    cfgs = [KnownHost(name=STAGING, pin=KEY, pin_address=STAGING)]
    current = f"{STAGING} ssh-rsa AAAAB3NzaC1yc2E\n@revoked {STAGING} {OTHER}\n"
    lookup = [
        f"# Host {STAGING} found: line 1",
        f"{STAGING} ssh-rsa AAAAB3NzaC1yc2E",
        f"# Host {STAGING} found: line 2",
        f"@revoked {STAGING} {OTHER}",
    ]

    run = _entries(cfgs, current, {STAGING: lookup})

    assert run.succeeded, run.error
    assert run.upload(KNOWN).decode() == current + f"{STAGING} {KEY}\n"


def test_a_scanned_key_still_replaces_the_old_one() -> None:
    # Trust on first use (no pin): the scan's key replaces the entry in place, as before.
    encoded = __import__("base64").b64encode(f"{STAGING} {OTHER}\n".encode()).decode()

    def deploy() -> None:
        known_host(KnownHost(name=STAGING), lambda name: f"{STAGING} {KEY}\n")

    responses = {
        "base64 -w0": ["present", encoded],
        f"ssh-keygen -F {STAGING} ": [f"# Host {STAGING} found: line 1", f"{STAGING} {OTHER}"],
        **fakehost.stat(KNOWN, user="deploy", mode="-rw-r--r--"),
    }
    run = run_deploy_fake(deploy, responses=responses)

    assert run.succeeded, run.error
    assert run.upload(KNOWN).decode() == f"{STAGING} {KEY}\n"


def test_a_deduplicated_file_stays_unchanged() -> None:
    staging = "staging.example.invalid"
    cfgs = [KnownHost(name=staging, pin=KEY, pin_address=staging)]
    current = f"{HASHED}\n{staging} {KEY}\nother.example.invalid {OTHER}\n"

    run = _entries(cfgs, current, {staging: [f"# Host {staging} found: line 2", f"{staging} {KEY}"]})

    assert run.succeeded, run.error
    assert run.changed_ops == []


def test_a_present_key_changes_nothing() -> None:
    cfg = KnownHost(name="staging.example.invalid", pin=KEY, pin_address="staging.example.invalid")
    current = f"staging.example.invalid {KEY}\n"
    encoded = __import__("base64").b64encode(current.encode()).decode()

    def deploy() -> None:
        known_host(cfg, _no_scan)

    responses = {
        "base64 -w0": ["present", encoded],
        "ssh-keygen -F": ["# Host staging.example.invalid found: line 1", f"staging.example.invalid {KEY}"],
    }
    run = run_deploy_fake(deploy, responses=responses)

    assert run.succeeded, run.error
    assert run.changed_ops == []
