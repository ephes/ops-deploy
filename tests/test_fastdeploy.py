"""Deploy-level scenarios for fastdeploy against the fake connector."""

import hashlib
import json
import re
import shlex
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from ops_deploy.core import ConfigValidationError, SecretRef, SecretValues
from ops_deploy.core.rsync import RsyncResult, RsyncRunner, subprocess_rsync_runner
from ops_deploy.core.templates import render
from ops_deploy.helpers.postgres import scram_verifier, state_command
from ops_deploy.helpers.probes import FAILED
from ops_deploy.helpers.python import PYTHON_CATALOG_URL
from ops_deploy.helpers.traefik import hash_password, render_route
from ops_deploy.services.fastdeploy import FastdeployConfig, deploy_fastdeploy
from ops_deploy.services.fastdeploy.deploy import (
    BUILD_STAMP,
    TEMPLATE_PACKAGE,
    check_secrets,
    frontend_digest,
    render_env,
    traefik_config,
)
from ops_deploy.testing import FakeRun, RecordingRsyncRunner, run_deploy_fake
from tests import fakehost
from tests.fastdeploy_fixtures import make_source
from tests.hsts import hsts_headers

SITE = "/home/fastdeploy/site"
SECRET_VALUES = {
    "secret_key": "fastdeploy-fixture-secret-key-0123456789",
    "initial_user_name": "fixture-admin",
    "initial_user_password_hash": "$2b$12$fastdeployfixturehashvalue",
    "postgres_password": "fastdeploy-fixture-pg-password",
    "basic_auth_password": "fastdeploy-fixture-basic-auth",
}
LEGACY = ("credential-rotation", "ops-control")
UNIT = "/etc/systemd/system/fastdeploy.service"
ROUTE = "/etc/traefik/dynamic/fastdeploy.yml"
SUDOERS = "/etc/sudoers.d/fastdeploy"
STAMP = f"{SITE}/frontend/dist/{BUILD_STAMP}"
USERS_FACT = "runuser -u postgres -- psql -XAtq -d fastdeploy -c 'select encode(sha256"
PYTHON_PROBE = f"runuser -u fastdeploy -- env HOME=/home/fastdeploy {SITE}/.venv/bin/python --version"
PYTHON_FIND = "uv python find --managed-python --system --no-python-downloads --no-cache 3.15.3"
DEPS_CHECK = "/usr/local/bin/uv sync --frozen --no-dev --python 3.15.3 --no-python-downloads --check"
ITEMIZED_CHANGE = [">f.st...... src/deploy/views.py"]
SALT = b"fixture-salt-16b"
_HASH = hash_password(SECRET_VALUES["basic_auth_password"])

READ_ONLY = [
    "Deploy fastdeploy | Check that no FastDeploy deployment is open",
    "Deploy fastdeploy | Verify FastDeploy certifi/pip trust",
    "Deploy fastdeploy | Wait for port 127.0.0.1:9999",
    "Deploy fastdeploy | Check FastDeploy auth with a minted token",
]
OPEN_CHECK = "Deploy fastdeploy | Check that no FastDeploy deployment is open"
ALWAYS = ["Deploy fastdeploy | Restart fastdeploy.service"]


@pytest.fixture
def cfg(tmp_path: Path) -> FastdeployConfig:
    return FastdeployConfig(
        source_path=make_source(tmp_path),
        secrets=SecretRef("secrets/prod/fastdeploy.yml"),
        api_url="https://deploy.example.com",
        legacy_token_users=LEGACY,
        legacy_service_tokens_accepted_until="2026-10-31T00:00:00+00:00",
    )


def values(cfg: FastdeployConfig, **changes: str) -> SecretValues:
    assert cfg.secrets is not None
    return SecretValues(cfg.secrets, {**SECRET_VALUES, **changes})


@pytest.fixture
def secrets(cfg: FastdeployConfig) -> SecretValues:
    return values(cfg)


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def postgres_state(password: str, *, login: str = "true", owner: str = "fastdeploy") -> list[str]:
    verifier = scram_verifier(password, salt=SALT)
    salt_spec = verifier.split("$")[1]
    return [f"role|{login}|{salt_spec}|{digest(verifier)}", f"db|{owner}", f"schema|{owner}"]


def account(user: str, home: str, uid: int, *, groups: str = "", comment: str = "") -> str:
    return f"{user}:x:{uid}:{uid}:{comment}:{home}:/bin/bash|{user}|{groups}||!"


def converged(cfg: FastdeployConfig, secrets: SecretValues, **drift: str) -> dict[str, Any]:
    """Facts of a host where fastdeploy is fully deployed; ``drift`` overrides file content by path."""

    content = {
        f"{SITE}/.env": render_env(cfg, secrets, shell=False).reveal().decode(),
        f"{SITE}/.env.shell": render_env(cfg, secrets, shell=True).reveal().decode(),
        UNIT: render(TEMPLATE_PACKAGE, "fastdeploy.service.j2", cfg=cfg),
        ROUTE: render_route(traefik_config(cfg, secrets), _HASH),
        STAMP: f"{frontend_digest(cfg)}\n",
    }
    content.update(drift)
    responses: dict[str, Any] = {
        DEPS_CHECK: ["current"],
        **fakehost.LINUX,
        state_command("fastdeploy", "fastdeploy", "postgres"): postgres_state(secrets["postgres_password"]),
        USERS_FACT: [digest(name) for name in (secrets["initial_user_name"], *LEGACY, "someone-else")],
        "node --version": ["v24.13.1"],
        "cat /etc/group": ["root:x:0:", "deploy:x:1001:", "fastdeploy:x:1002:deploy"],
        "cat /etc/passwd | cut": [
            "root:x:0:0:root:/root:/bin/bash|root|root||!",
            account("deploy", "/home/deploy", 1001, groups="fastdeploy", comment="Deployment Service Account"),
            account("fastdeploy", "/home/fastdeploy", 1002, comment="FastDeploy Service Account"),
        ],
    }
    for path in ("", "/site", "/site/bin", "/site/logs", "/site/frontend/dist"):
        responses.update(fakehost.directory(f"/home/fastdeploy{path}", user="fastdeploy"))
    for path in (
        "/etc/systemd/system",
        "/etc/traefik/dynamic",
        "/etc/sudoers.d",
        "/home/fastdeploy/site/services",
        "/usr/local/libexec",
        "/usr/local/libexec/fastdeploy",
    ):
        responses.update(fakehost.directory(path))
    for path, text in content.items():
        owner = "fastdeploy" if path.startswith(SITE) else "root"
        mode = "-rw-r--r--"
        if path.endswith((".env", ".env.shell")):
            mode = "-rw-------"
        responses.update(fakehost.file(path, text, user=owner, mode=mode))
    responses.update(fakehost.venv(f"{SITE}/.venv"))
    for unit in ("fastdeploy.service", "traefik.service", "postgresql.service"):
        responses.update(fakehost.service(unit))
    responses[PYTHON_PROBE] = ["Python 3.15.3"]
    responses[PYTHON_FIND] = ["present"]
    return responses


def first_host() -> dict[str, Any]:
    return {**fakehost.LINUX}


def deploy(
    cfg: FastdeployConfig,
    secrets: SecretValues,
    responses: dict[str, Any] | None = None,
    rsync: RsyncRunner | None = None,
) -> FakeRun:
    run = run_deploy_fake(
        deploy_fastdeploy, cfg, secrets, rsync=rsync or RecordingRsyncRunner(), responses=responses or first_host()
    )
    assert run.succeeded, run.error
    return run


def test_first_run_installs_everything(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    run = deploy(cfg, secrets, rsync=RecordingRsyncRunner(responses={"--dry-run": ITEMIZED_CHANGE}))

    commands = run.executed_commands
    psql = "runuser -u postgres -- psql -XAtq -v ON_ERROR_STOP=1 -p 5432"
    create_db = f'{psql} -c \'CREATE DATABASE "fastdeploy" OWNER "fastdeploy"\''
    assert create_db in commands
    assert "useradd -d /home/deploy -s /bin/bash -g deploy -G fastdeploy -c 'Deployment Service Account' -m deploy" in (
        commands
    )
    uv = next(c for c in commands if "/usr/local/bin/uv sync --frozen --no-dev --python 3.15.3" in c)
    build = next(c for c in commands if "npm run build" in c)
    createuser = next(c for c in commands if "commands.py createuser" in c)
    start = commands.index("systemctl start fastdeploy.service")
    assert commands.index(create_db) < commands.index(uv) < commands.index(build) < commands.index(createuser) < start
    assert start < commands.index("systemctl restart fastdeploy.service")
    assert "Deploy fastdeploy | Install Node.js" in run.mutating_changed_ops
    assert [op.name for op in run.ops if op.read_only] == READ_ONLY
    # The env files go over stdin via secret_file, never as uploads.
    assert not any(path.endswith((".env", ".env.shell")) for path in run.uploaded_paths)


def test_second_run_only_restarts(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    run = deploy(cfg, secrets, converged(cfg, secrets))

    assert run.mutating_changed_ops == ALWAYS
    # The open-deployment check comes first; the trust check follows the dependency step, before the restart.
    assert run.changed_ops == [*READ_ONLY[:2], *ALWAYS, *READ_ONLY[2:]]
    assert run.uploads == []
    # Only the read-only auth check reads stdin.
    assert [command for command, _ in run.stdin] == [run.executed_commands[-1]]
    # Only the open-deployment check asks the database.
    assert not any("npm" in c or "uv sync" in c or "psql" in c for c in run.executed_commands[1:])


def test_code_change_syncs_deps_and_services_but_does_not_build(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    rsync = RecordingRsyncRunner(responses={"--dry-run": ITEMIZED_CHANGE})

    run = deploy(cfg, secrets, converged(cfg, secrets), rsync=rsync)

    assert run.mutating_changed_ops == [
        "Deploy fastdeploy | Sync FastDeploy source",
        "Deploy fastdeploy | uv sync /home/fastdeploy/site",
        "Deploy fastdeploy | Sync services from filesystem",
        *ALWAYS,
    ]


def test_frontend_change_rebuilds(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    responses = converged(cfg, secrets)
    (cfg.source_path / "frontend" / "src" / "main.ts").write_text("console.log('changed')\n")

    run = deploy(cfg, secrets, responses)

    assert run.mutating_changed_ops == [
        "Deploy fastdeploy | Build frontend",
        "Deploy fastdeploy | Record frontend build inputs",
        *ALWAYS,
    ]
    build = [c for c in run.executed_commands if "npm" in c]
    assert build[0].endswith("npm ci")
    assert "NODE_ENV=production VITE_API_BASE_PROD=https://deploy.example.com" in build[1]
    assert run.upload(STAMP).decode() == f"{frontend_digest(cfg)}\n"


def test_build_url_change_rebuilds(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    moved = cfg.model_copy(update={"websocket_url": "wss://elsewhere.example.com/deployments/ws"})

    run = deploy(moved, secrets, converged(cfg, secrets))

    assert "Deploy fastdeploy | Build frontend" in run.mutating_changed_ops


def test_build_artifacts_do_not_count_as_frontend_changes(cfg: FastdeployConfig) -> None:
    before = frontend_digest(cfg)
    for path in ("node_modules/x/index.js", "dist/index.html", ".DS_Store"):
        target = cfg.source_path / "frontend" / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("noise")

    assert frontend_digest(cfg) == before


def test_old_node_is_upgraded_from_nodesource(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    responses = {**converged(cfg, secrets), "node --version": ["v22.11.0"]}

    run = deploy(cfg, secrets, responses)

    assert "Deploy fastdeploy | Install Node.js" in run.mutating_changed_ops
    repo = run.upload("/etc/apt/sources.list.d/nodesource.list").decode()
    assert (
        repo == "deb [signed-by=/etc/apt/keyrings/nodesource.gpg] https://deb.nodesource.com/node_24.x nodistro main\n"
    )


def test_secret_rotation_rewrites_both_env_files(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    rotated = values(cfg, secret_key="rotated-fixture-secret-key-0123456789")

    run = deploy(cfg, rotated, converged(cfg, secrets))

    assert run.mutating_changed_ops == [
        "Deploy fastdeploy | Write .env",
        "Deploy fastdeploy | Write .env.shell",
        *ALWAYS,
    ]
    assert "rotated-fixture-secret-key" not in run.all_text()


def test_postgres_password_rotation_updates_role_and_env(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    rotated = values(cfg, postgres_password="rotated-fixture-pg-password")

    run = deploy(cfg, rotated, converged(cfg, secrets))

    assert run.mutating_changed_ops == [
        "Deploy fastdeploy | Ensure PostgreSQL role fastdeploy",
        "Deploy fastdeploy | Write .env",
        "Deploy fastdeploy | Write .env.shell",
        *ALWAYS,
    ]
    sql = next(s for c, s in run.stdin if c == "runuser -u postgres -- psql -XAtq -v ON_ERROR_STOP=1 -p 5432")
    assert sql.startswith('ALTER ROLE "fastdeploy" WITH LOGIN PASSWORD \'SCRAM-SHA-256$4096:')
    assert "rotated-fixture-pg-password" not in sql
    assert "rotated-fixture-pg-password" not in run.all_text()


def test_role_without_login_or_scram_password_is_fixed(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    for state in (
        postgres_state(secrets["postgres_password"], login="false"),
        ["role|true||", "db|fastdeploy", "schema|fastdeploy"],  # md5 or no password
    ):
        responses = {**converged(cfg, secrets), state_command("fastdeploy", "fastdeploy", "postgres"): state}

        run = deploy(cfg, secrets, responses)

        assert run.mutating_changed_ops == ["Deploy fastdeploy | Ensure PostgreSQL role fastdeploy", *ALWAYS]


@pytest.mark.parametrize("reported", ["Python 3.14.3", "Python 3.15.2"])
def test_python_version_change_syncs_the_venv(cfg: FastdeployConfig, secrets: SecretValues, reported: str) -> None:
    # 3.15.2 is in the pinned series but not the pinned release.
    responses = {**converged(cfg, secrets), PYTHON_PROBE: [reported]}

    run = deploy(cfg, secrets, responses)

    assert run.mutating_changed_ops == [
        "Deploy fastdeploy | uv sync /home/fastdeploy/site",
        "Deploy fastdeploy | Sync services from filesystem",
        *ALWAYS,
    ]


def test_a_missing_interpreter_is_installed_before_the_sync(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    responses = {**converged(cfg, secrets), PYTHON_PROBE: ["Python 3.14.3"], PYTHON_FIND: []}

    run = deploy(cfg, secrets, responses)

    commands = run.executed_commands
    (install,) = [c for c in commands if "uv python install" in c]
    assert install == (
        "cd / && runuser -u fastdeploy -- env HOME=/home/fastdeploy UV_PYTHON_DOWNLOADS=manual "
        f"UV_PYTHON_DOWNLOADS_JSON_URL={PYTHON_CATALOG_URL} "
        f"""sh -c 'cd "$1" && shift && exec "$@"' sh {SITE} /usr/local/bin/uv python install --no-bin 3.15.3"""
    )
    sync = next(c for c in commands if "/usr/local/bin/uv sync --frozen --no-dev --python 3.15.3" in c)
    assert commands.index(install) < commands.index(sync)
    assert run.mutating_changed_ops[:2] == [
        "Deploy fastdeploy | Install Python 3.15.3 for FastDeploy",
        "Deploy fastdeploy | uv sync /home/fastdeploy/site",
    ]


def test_venv_with_dev_packages_is_synced_without_them(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    # No source change, but the venv still holds the dev group a former
    # ``uv sync --frozen`` installed: ``--check`` reports it pending.
    responses = {**converged(cfg, secrets), DEPS_CHECK: ["pending"]}

    run = deploy(cfg, secrets, responses)

    assert run.mutating_changed_ops == [
        "Deploy fastdeploy | uv sync /home/fastdeploy/site",
        "Deploy fastdeploy | Sync services from filesystem",
        *ALWAYS,
    ]
    sync = next(c for c in run.executed_commands if "uv sync" in c)
    assert "UV_PROJECT_ENVIRONMENT=/home/fastdeploy/site/.venv /usr/local/bin/uv sync --frozen --no-dev" in sync
    assert "--check" not in sync
    # The check itself is a fact as the service user, never an operation.
    check = next(c for c in run.fact_commands if DEPS_CHECK in c)
    assert "runuser -u fastdeploy --" in check


def test_failed_dependency_probe_syncs_and_verifies(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    responses = {**converged(cfg, secrets), DEPS_CHECK: [FAILED]}

    run = deploy(cfg, secrets, responses)

    assert "Deploy fastdeploy | uv sync /home/fastdeploy/site" in run.mutating_changed_ops
    assert f"Deploy fastdeploy | Probe again: dependencies of {SITE}" in [op.name for op in run.ops if op.read_only]


def test_unit_hardening_leaves_sudo_and_writes_to_runners(cfg: FastdeployConfig) -> None:
    unit = render(TEMPLATE_PACKAGE, "fastdeploy.service.j2", cfg=cfg)
    settings = {line.split("=", 1)[0]: line.split("=", 1)[1] for line in unit.splitlines() if "=" in line}

    # Runners need sudo (no NoNewPrivileges), the shared /tmp, and write
    # access across the file system for restores.
    assert settings["NoNewPrivileges"] == "false"
    assert settings["PrivateTmp"] == "false"
    assert not {"ProtectSystem", "ProtectHome", "ReadWritePaths", "RestrictNamespaces", "UMask"} & settings.keys()
    for option in (
        "PrivateDevices",
        "ProtectKernelModules",
        "ProtectKernelLogs",
        "ProtectKernelTunables",
        "ProtectControlGroups",
        "ProtectHostname",
        "LockPersonality",
        "RestrictRealtime",
    ):
        assert settings[option] == "yes", option
    assert settings["RestrictAddressFamilies"] == "AF_UNIX AF_INET AF_INET6 AF_NETLINK"


def test_a_restart_ends_only_the_api(cfg: FastdeployConfig) -> None:
    # Deploy tasks and their scripts share the unit's control group (tests/smoke
    # restarts the service under a running script).
    unit = render(TEMPLATE_PACKAGE, "fastdeploy.service.j2", cfg=cfg)
    service = unit.split("[Service]\n")[1].split("[Install]")[0]

    assert "KillMode=process" in service.splitlines()


@pytest.mark.parametrize("shell", [False, True])
def test_the_runtime_limit_is_rendered_only_when_set(
    cfg: FastdeployConfig, secrets: SecretValues, *, shell: bool
) -> None:
    limited = cfg.model_copy(update={"deployment_max_runtime_seconds": 3900})
    value = '"3900"' if shell else "3900"

    assert "DEPLOYMENT_MAX_RUNTIME" not in render_env(cfg, secrets, shell=shell).reveal().decode()
    env = render_env(limited, secrets, shell=shell).reveal().decode()
    assert f"DEPLOYMENT_MAX_RUNTIME_SECONDS={value}" in env.splitlines()


def open_check(cfg: FastdeployConfig, secrets: SecretValues) -> str:
    """The script of the open-deployment check, the deploy's first command."""

    command = deploy(cfg, secrets, converged(cfg, secrets)).executed_commands[0]
    assert "finished is null" in command
    return command


def test_open_deployments_are_checked_before_anything_changes(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    for responses in (None, converged(cfg, secrets)):
        run = deploy(cfg, secrets, responses)

        assert run.ops[0].name == OPEN_CHECK
        assert run.ops[0].read_only


def test_a_refused_check_stops_the_deploy(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    rsync = RecordingRsyncRunner(responses={"--dry-run": ITEMIZED_CHANGE})
    # The new database password must not reach PostgreSQL either.
    old = converged(cfg, values(cfg, postgres_password="previous-password"))
    responses: dict[Any, Any] = {re.compile("finished is null"): {"success": False}, **old}

    run = run_deploy_fake(deploy_fastdeploy, cfg, secrets, rsync=rsync, responses=responses)

    assert not run.succeeded
    assert len(run.executed_commands) == 1
    assert run.stdin == []
    assert run.uploads == []
    assert all("--dry-run" in call for call in rsync.calls)


def test_the_override_skips_the_check(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    cfg = cfg.model_copy(update={"allow_open_deployments": True})
    run = deploy(cfg, secrets, converged(cfg, secrets))

    assert OPEN_CHECK not in run.changed_ops
    assert not any("finished is null" in command for command in run.executed_commands)
    assert run.mutating_changed_ops == ALWAYS


@pytest.mark.parametrize(
    ("unit", "answers", "code", "message"),
    [
        # First deploy: no PostgreSQL to ask, then no database, then no table yet.
        (False, None, 0, ""),
        (True, {"pg_database": ""}, 0, ""),
        (True, {"pg_database": "1", "to_regclass": "f"}, 0, ""),
        (True, {"pg_database": "1", "to_regclass": "t", "finished is null": ""}, 0, ""),
        (True, {"pg_database": "1", "to_regclass": "t", "finished is null": "7 12"}, 1, "open deployments: 7 12;"),
        # A removal that stopped halfway: the unit is gone, the database is not.
        (False, {"pg_database": "1", "to_regclass": "t", "finished is null": "7"}, 1, "open deployments: 7;"),
        # An error is not an answer.
        (True, {}, 1, "cannot check for open deployments"),
        (True, {"pg_database": "1"}, 1, "cannot check for open deployments"),
        (True, {"pg_database": "1", "to_regclass": "t"}, 1, "cannot check for open deployments"),
    ],
)
def test_the_open_deployment_check_reads_the_database(
    cfg: FastdeployConfig,
    secrets: SecretValues,
    tmp_path: Path,
    unit: bool,
    answers: dict[str, str] | None,
    code: int,
    message: str,
) -> None:
    # A stand-in for runuser answers the psql queries; a query without an answer fails.
    unit_file = tmp_path / "fastdeploy.service"
    if unit:
        unit_file.touch()
    cases = "".join(f"*{shlex.quote(key)}*) echo {shlex.quote(text)};; " for key, text in (answers or {}).items())
    runuser = tmp_path / "bin" / "runuser"
    runuser.parent.mkdir()
    runuser.write_text(f'#!/bin/sh\ncase "$*" in {cases}*) exit 2;; esac\n')
    runuser.chmod(0o755)
    command = open_check(cfg, secrets)
    assert UNIT in command

    done = subprocess.run(
        ["sh", "-c", command.replace(UNIT, str(unit_file))],
        env={"PATH": f"{runuser.parent}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.returncode == code
    assert message in done.stderr
    assert ("allow_open_deployments" in done.stderr) is (code == 1)


def test_database_and_schema_owners_are_fixed(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    state = postgres_state(secrets["postgres_password"], owner="postgres")
    responses = {**converged(cfg, secrets), state_command("fastdeploy", "fastdeploy", "postgres"): state}

    run = deploy(cfg, secrets, responses)

    assert run.mutating_changed_ops == ["Deploy fastdeploy | Ensure PostgreSQL database fastdeploy", *ALWAYS]
    assert any('ALTER DATABASE "fastdeploy" OWNER TO "fastdeploy"' in c for c in run.executed_commands)
    assert any("-d fastdeploy -c 'ALTER SCHEMA public OWNER TO \"fastdeploy\"'" in c for c in run.executed_commands)


def test_missing_legacy_user_is_created_from_stdin(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    responses = {**converged(cfg, secrets), USERS_FACT: [digest(SECRET_VALUES["initial_user_name"]), digest(LEGACY[0])]}

    run = deploy(cfg, secrets, responses)

    assert run.mutating_changed_ops == ["Deploy fastdeploy | Create legacy token user ops-control", *ALWAYS]
    command, payload = run.stdin[0]
    assert payload == "ops-control\n"
    assert "runuser -u fastdeploy" in command
    assert "output withheld" in command


def test_initial_user_name_and_hash_only_on_stdin(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    responses = {**converged(cfg, secrets), USERS_FACT: [digest(name) for name in LEGACY]}

    run = deploy(cfg, secrets, responses)

    assert run.mutating_changed_ops == ["Deploy fastdeploy | Create initial FastDeploy user", *ALWAYS]
    command, payload = run.stdin[0]
    assert payload == f"{SECRET_VALUES['initial_user_name']}\n{SECRET_VALUES['initial_user_password_hash']}\n"
    assert "createuser" in command
    assert "PRODUCTION=true" in command


def test_rollout_check_request_rides_on_stdin(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    run = deploy(cfg, secrets, converged(cfg, secrets))

    command, payload = run.stdin[-1]
    assert json.loads(payload) == {
        "user": SECRET_VALUES["initial_user_name"],
        "ttl_seconds": 300,
        "url": "http://127.0.0.1:9999/users/me",
        "retries": 15,
        "delay": 2,
    }
    assert "create_access_token" in command
    assert "tail -n 1" in command


def test_basic_auth_rotation_only_touches_traefik(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    run = deploy(cfg, values(cfg, basic_auth_password="rotated-fixture-password"), converged(cfg, secrets))

    # Traefik's file provider loads the new route; no restart (ops-library 2.31.47).
    assert run.mutating_changed_ops == ["Deploy fastdeploy | Write Traefik route fastdeploy", *ALWAYS]
    assert not any("traefik" in command for command in run.executed_commands if command.startswith("systemctl"))


def test_unit_change_reloads_systemd(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    run = deploy(cfg, secrets, converged(cfg, secrets, **{UNIT: "[Unit]\n"}))

    assert run.mutating_changed_ops == [
        "Deploy fastdeploy | Install systemd unit fastdeploy.service",
        "Deploy fastdeploy | Reload systemd for fastdeploy.service",
        *ALWAYS,
    ]


def test_systemd_reloads_right_after_the_unit_is_written(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    # A step that fails between them would leave the next run without a reload.
    names = [op.name for op in deploy(cfg, secrets, converged(cfg, secrets, **{UNIT: "[Unit]\n"})).ops]

    written = names.index("Deploy fastdeploy | Install systemd unit fastdeploy.service")
    assert names[written + 1] == "Deploy fastdeploy | Reload systemd for fastdeploy.service"


def test_retired_wildcard_sudoers_rule_is_removed(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    rule = "fastdeploy ALL=(deploy) NOPASSWD: /home/fastdeploy/site/services/*/deploy.sh *\n"
    responses = {**converged(cfg, secrets), **fakehost.file(SUDOERS, rule, mode="-r--r-----")}

    run = deploy(cfg, secrets, responses)

    # Like fastdeploy_deploy 2.35.0: each registered service brings its own narrow rule.
    assert run.mutating_changed_ops == ["Deploy fastdeploy | Remove the retired wildcard sudoers rule", *ALWAYS]
    assert f"rm -f {SUDOERS}" in run.executed_commands


def test_no_sudoers_rule_is_installed(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    for responses in (first_host(), converged(cfg, secrets)):
        run = deploy(cfg, secrets, responses)

        assert not any(path.startswith("/etc/sudoers.d") for path in run.uploaded_paths)
        assert not any("visudo" in command or "sudoers" in command for command in run.executed_commands)


def test_sync_protects_host_state(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    rsync = RecordingRsyncRunner(responses={"--dry-run": ITEMIZED_CHANGE})

    deploy(cfg, secrets, converged(cfg, secrets), rsync=rsync)

    sync = next(call for call in rsync.calls if "--dry-run" not in call)
    assert "--delete" in sync
    assert sync[-1].endswith(f":{SITE}/")
    protected = ("/services/", "/.env.shell", "/bin/", "/logs/", "/db.sqlite3", ".env", "databases")
    for pattern in (*protected, "frontend/node_modules", "frontend/dist", ".git", ".venv", ".ops-deploy-*"):
        assert f"--exclude={pattern}" in sync


@pytest.mark.skipif(shutil.which("rsync") is None, reason="needs rsync")
def test_source_sync_on_install_and_redeploy(cfg: FastdeployConfig, secrets: SecretValues, tmp_path: Path) -> None:
    site = tmp_path / "site"
    app = "src/deploy/entrypoints/fastapi_app.py"
    callback = "ansible/callback_plugins/json_cb.py"
    frontend_test = "frontend/tests/build.test.ts"
    notebook = "notebooks/example.ipynb"
    backend_test = "tests/unit/example_test.py"
    for name in (app, callback, frontend_test, notebook, backend_test):
        path = cfg.source_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)

    def local_rsync(argv: Sequence[str]) -> RsyncResult:
        # Use the deploy's filters and source, with a local receiver and no service account.
        flags = [arg for arg in argv[: argv.index("-e")] if not arg.startswith("--chown=")]
        return subprocess_rsync_runner([*flags, argv[-2], f"{site}/"])

    deploy(cfg, secrets, rsync=local_rsync)

    for name in (app, callback, "frontend/src/main.ts", frontend_test):
        assert (site / name).read_bytes() == (cfg.source_path / name).read_bytes()
    assert not (site / "notebooks").exists()
    assert not (site / "tests").exists()

    # An upgraded site can also have notebooks and tests from an earlier release.
    preserved = ("services/example/config.json", "logs/example.log", notebook, backend_test)
    for name in preserved:
        path = site / name
        path.parent.mkdir(parents=True)
        path.write_text("existing on host\n")
    (cfg.source_path / app).write_text("updated app\n")
    deploy(cfg, secrets, converged(cfg, secrets), rsync=local_rsync)

    assert (site / app).read_text() == "updated app\n"
    for name in preserved:
        assert (site / name).read_text() == "existing on host\n"


@pytest.mark.parametrize("scenario", ["first", "converged", "rotated"])
def test_secrets_never_recorded(cfg: FastdeployConfig, secrets: SecretValues, scenario: str) -> None:
    responses = None if scenario == "first" else converged(cfg, secrets)
    used = values(cfg, postgres_password="rotated-fixture-pg-password") if scenario == "rotated" else secrets

    run = deploy(cfg, used, responses)

    text = run.all_text() + repr(run.ops)
    for value in (*SECRET_VALUES.values(), "rotated-fixture-pg-password"):
        assert value not in text


def test_env_files_ride_on_stdin_only(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    run = deploy(cfg, secrets)

    env_payloads = [content for path, content in run.secret_files if path.endswith((".env", ".env.shell"))]
    assert len(env_payloads) == 2
    for payload in env_payloads:
        assert SECRET_VALUES["postgres_password"].encode() in payload


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("secret_key", "CHANGEME", "placeholder values: secret_key"),
        ("postgres_password", "xCHANGEMEx", "placeholder values: postgres_password"),
        ("secret_key", "k" * 31, "at least 32 characters"),
        ("secret_key", "ä" * 16, "at least 32 characters"),
        ("secret_key", " " + "k" * 32, "at least 32 characters"),
        ("secret_key", "k" * 32 + "\u00a0", "at least 32 characters"),
        ("secret_key", "k" * 32 + " #comment", "at least 32 characters"),
        ("secret_key", "k" * 32 + "${UNSET}", "at least 32 characters"),
        ("secret_key", "k" * 32 + '"', "at least 32 characters"),
        ("initial_user_name", "a\nb", "single lines: initial_user_name"),
        ("secret_key", "k" * 32 + "\r", "single lines: secret_key"),
        ("initial_user_name", "admin; rm", "plain user name"),
        ("postgres_password", "pässword", "letters, digits"),
        ("postgres_password", "fixture@password", "letters, digits"),
    ],
)
def test_bad_secret_fails_before_any_operation(cfg: FastdeployConfig, key: str, value: str, message: str) -> None:
    with pytest.raises(ValueError, match=message) as excinfo:
        run_deploy_fake(deploy_fastdeploy, cfg, values(cfg, **{key: value}), responses=first_host())
    if key != "initial_user_name":
        assert value not in str(excinfo.value)


@pytest.mark.parametrize("key", ["k" * 32, "Az09._~+/=-" * 3])
def test_secret_key_of_32_safe_characters_passes(cfg: FastdeployConfig, key: str) -> None:
    check_secrets(values(cfg, secret_key=key))


def test_missing_secret_key_fails(cfg: FastdeployConfig) -> None:
    assert cfg.secrets is not None
    with pytest.raises(KeyError, match="postgres_password"):
        run_deploy_fake(deploy_fastdeploy, cfg, SecretValues(cfg.secrets, {"secret_key": "x"}))


def test_source_must_be_a_fastdeploy_checkout(tmp_path: Path) -> None:
    with pytest.raises(ConfigValidationError, match="not a FastDeploy checkout"):
        FastdeployConfig(source_path=tmp_path, secrets=SecretRef("secrets/prod/fastdeploy.yml"))


@pytest.mark.parametrize(
    "overrides",
    [
        {"legacy_service_tokens_accepted_until": "2026-02-30T00:00:00+00:00"},
        {"legacy_service_tokens_accepted_until": "2026-10-31"},
        {"service_token_max_expire_days": 0},
        {"deployment_max_runtime_seconds": 0},
        # Beyond the deployment token's lifetime FastDeploy refuses to start.
        {"deployment_max_runtime_seconds": 26070},
        {"legacy_token_users": ("bad name",)},
        {"forwarded_allow_ips": ()},
        {"forwarded_allow_ips": ("*",)},
        {"forwarded_allow_ips": ("10.0.0.0/8",)},
        {"api_url": "https://x y"},
        {"postgres_user": "Fast-Deploy"},
        {"postgres_host": "db.example.com"},
        {"postgres_port": 5433},
        {"service_token_admin_users": ("it's",)},
        {"service_token_admin_users": ("admin\n",)},
        {"restore_policies": {"svc": {"bucket": "backups", "prefixes": ()}}},
        {"restore_policies": {"svc": {"bucket": "backups", "prefixes": ("archive",)}}},
        {"restore_policies": {"svc": {"bucket": "backups", "prefixes": ("/archive/",)}}},
        {"restore_policies": {"svc": {"bucket": "backups", "prefixes": ("../archive/",)}}},
        {"restore_policies": {"svc": {"bucket": "backups", "prefixes": ("a//b/",)}}},
        {"restore_policies": {"svc": {"bucket": "backups", "prefixes": ("it's/",)}}},
        {"restore_policies": {"svc": {"bucket": "backups", "prefixes": ("archive/\n",)}}},
        {"restore_policies": {"svc": {"bucket": "Backups", "prefixes": ("archive/",)}}},
        {"restore_policies": {"svc": {"prefixes": ("archive/",)}}},
        {"restore_policies": {"svc": {"bucket": "backups", "prefix": "archive/"}}},
        {"restore_policies": {"svc": {"bucket": "backups", "prefixes": ("archive/",), "extra": 1}}},
        {"restore_policies": {"svc'": {"bucket": "backups", "prefixes": ("archive/",)}}},
        {"restore_policies": {"-svc": {"bucket": "backups", "prefixes": ("archive/",)}}},
    ],
)
def test_role_validations(tmp_path: Path, overrides: dict[str, Any]) -> None:
    with pytest.raises(ConfigValidationError):
        FastdeployConfig(
            source_path=make_source(tmp_path), secrets=SecretRef("secrets/prod/fastdeploy.yml"), **overrides
        )


def test_a_failing_users_probe_creates_the_users_and_probes_again(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    responses = {**converged(cfg, secrets), USERS_FACT: [FAILED]}

    run = deploy(cfg, secrets, responses)

    assert "Deploy fastdeploy | Create initial FastDeploy user" in run.changed_ops
    assert run.op("Deploy fastdeploy | Probe again: FastDeploy users").read_only


LEFTOVERS = "{ find /home/fastdeploy/site/services -mindepth 1 ! -user root -print;"


def test_services_root_and_runner_directory_are_root_owned(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    run = deploy(cfg, secrets)

    for path in ("/home/fastdeploy/site/services", "/usr/local/libexec", "/usr/local/libexec/fastdeploy"):
        assert f"Deploy fastdeploy | Ensure directory {path}" in run.mutating_changed_ops
    assert "Hand everything below the services root to root" not in run.mutating_changed_ops


def test_fastdeploy_owned_leftovers_below_the_services_root_go_to_root(
    cfg: FastdeployConfig, secrets: SecretValues
) -> None:
    responses = converged(cfg, secrets)
    responses[LEFTOVERS] = ["/home/fastdeploy/site/services/delve-backup/backup.py"]
    run = deploy(cfg, secrets, responses)

    assert "Deploy fastdeploy | Hand everything below the services root to root" in run.mutating_changed_ops
    services = "/home/fastdeploy/site/services"
    assert f"find {services} -mindepth 1 ! -user root -exec chown -h root {{}} +" in run.executed_commands
    assert f"find {services} -mindepth 1 -group fastdeploy -exec chgrp -h root {{}} +" in run.executed_commands


def test_admins_and_restore_policies_reach_both_env_files_intact(tmp_path: Path) -> None:
    cfg = FastdeployConfig(
        source_path=make_source(tmp_path),
        secrets=SecretRef("secrets/prod/fastdeploy.yml"),
        service_token_admin_initial_user=True,
        service_token_admin_users=("ops@example.com",),
        restore_policies={"echoport-backup": {"bucket": "backups", "prefixes": ("archive/", "nyxmon/")}},
    )
    expected = {
        "SERVICE_TOKEN_ADMIN_USERS": ["admin", "ops@example.com"],
        "RESTORE_POLICIES": {"echoport-backup": {"bucket": "backups", "prefixes": ["archive/", "nyxmon/"]}},
    }
    env = render_env(cfg, values(cfg, initial_user_name="admin"), shell=False).reveal().decode()
    # systemd EnvironmentFile and dotenv strip the single quotes and keep the rest literally.
    plain = dict(line.split("=", 1) for line in env.splitlines() if line.startswith(tuple(expected)))
    assert {key: json.loads(value.removeprefix("'").removesuffix("'")) for key, value in plain.items()} == expected
    assert all(value.startswith("'") and value.endswith("'") for value in plain.values())

    shell_env = tmp_path / ".env.shell"
    shell_env.write_bytes(render_env(cfg, values(cfg, initial_user_name="admin"), shell=True).reveal())
    script = 'set -a; . "$1"; printf "%s\\n%s" "$SERVICE_TOKEN_ADMIN_USERS" "$RESTORE_POLICIES"'
    out = subprocess.run(["sh", "-c", script, "sh", str(shell_env)], capture_output=True, text=True, check=True)
    admins, restore = out.stdout.split("\n")
    assert {"SERVICE_TOKEN_ADMIN_USERS": json.loads(admins), "RESTORE_POLICIES": json.loads(restore)} == expected


def test_admins_and_restore_policies_are_not_rendered_by_default(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    for shell in (False, True):
        env = render_env(cfg, secrets, shell=shell).reveal().decode()
        assert "SERVICE_TOKEN_ADMIN_USERS" not in env
        assert "RESTORE_POLICIES" not in env
        assert "# Restores" not in env


def test_route_sends_hsts_without_preload(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    assert len(hsts_headers(render_route(traefik_config(cfg, secrets), _HASH))) == 1


def test_stale_lock_fails_before_any_operation(cfg: FastdeployConfig, secrets: SecretValues) -> None:
    # certifi/pip below the security floor: refused on the controller, nothing planned or run.
    (cfg.source_path / "uv.lock").write_text('[[package]]\nname = "certifi"\nversion = "2026.7.22"\n')
    with pytest.raises(ValueError, match="security floor"):
        deploy(cfg, secrets, rsync=RecordingRsyncRunner(responses={"--dry-run": ITEMIZED_CHANGE}))
