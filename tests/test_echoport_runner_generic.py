"""``_echoport_runner.generic``: the generic runner ``echoport-backup`` and its per-target accesses, on the fake host.

The script is compared with the recorded render for macmini's sixteen targets.
The config and sudoers rule are compared with the deployed configuration.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

import pytest
from pyinfra.api import DeployError

from ops_deploy.services._echoport.mc import MC_SHA256
from ops_deploy.services._echoport_runner import RunnerConfig, runner_script, service_config, sudoers_rule
from ops_deploy.services._echoport_runner.access import MinioAccess, alias_digest
from ops_deploy.services._echoport_runner.generic import (
    GenericRunnerRegistration,
    install_generic_registration,
    register_generic_runner,
)
from ops_deploy.testing import run_deploy_fake
from tests import fakehost
from tests.echoport_runner_data import INPUTS, runner_sha256

CASE = "echoport-backup-macmini"
LIVE_CONFIG = (
    '{\n    "deploy_script": "/usr/local/libexec/fastdeploy/echoport-backup/backup.py",\n'
    '    "description": "Echoport backup service - backs up SQLite databases and files to MinIO",\n'
    '    "name": "echoport-backup",\n    "steps": [\n'
    + ",\n".join(
        f'        {{\n            "name": "{step}"\n        }}'
        for step in ("init", "backup", "download", "upload", "verify", "extract", "stop", "restore", "start", "result")
    )
    + "\n    ]\n}\n"
)
LIVE_SUDOERS = (
    "# FastDeploy runner echoport-backup (ops-library fastdeploy_runner).\n"
    "# The script and every directory above it are root-owned; NOSETENV because\n"
    "# FastDeploy passes the context in the --config file, not the environment.\n"
    "fastdeploy ALL=(deploy) NOPASSWD:NOSETENV: /usr/local/libexec/fastdeploy/echoport-backup/backup.py *\n"
    "deploy ALL=(root) NOPASSWD:NOSETENV: /usr/local/libexec/fastdeploy/echoport-backup/backup.py *\n"
)
STEPS = ("init", "backup", "download", "upload", "verify", "extract", "stop", "restore", "start", "result")
ANCESTORS = {"LC_ALL=C LANG=C stat -c '%u %g %a %F'": ["0 0 755 directory"] * 3}
MC_PRESENT = fakehost.mc_installed()
STORED = "select data::text from service where name"


def secret(target: str) -> str:
    return f"fixture-secret-{target}-0123456789abcdef"[:40]  # pragma: allowlist secret


def runner() -> RunnerConfig:
    return RunnerConfig(
        service="echoport-backup",
        description="Echoport backup service - backs up SQLite databases and files to MinIO",
        steps=STEPS,
        template="backup.py.j2",
        run_as="root",
        sudoers_file="/etc/sudoers.d/echoport_backup",
    )


def access(target: str, alias: str, *, retired: tuple[str, ...] = ("minio",)) -> MinioAccess:
    # Every target is on RustFS; the recorded macmini case keeps its alias names.
    return MinioAccess(target=target, os_user="root", alias=alias, url="http://127.0.0.1:9020", retired_aliases=retired)


def registration(aliases: dict[str, str] | None = None, **changes: Any) -> GenericRunnerRegistration:
    variables = dict(INPUTS[CASE]["inputs"])
    if aliases is not None:
        variables["echoport_backup_minio_prefix_aliases"] = aliases
    accesses = tuple(
        access(target, alias) for target, alias in variables["echoport_backup_minio_prefix_aliases"].items()
    )
    values: dict[str, Any] = {"runner": runner(), "accesses": accesses, "variables": variables, **changes}
    return GenericRunnerRegistration(**values)


def secrets(cfg: GenericRunnerRegistration) -> dict[str, str]:
    return {a.target: secret(a.target) for a in cfg.accesses}


def _file(path: str, content: str, *, group: str, mode: str) -> dict[str, Any]:
    return {
        f"sha1sum {path} ": [f"{hashlib.sha1(content.encode()).hexdigest()}  {path}"],
        f"sha256sum {path} ": [f"{hashlib.sha256(content.encode()).hexdigest()}  {path}"],
        **fakehost.stat(path, user="root", group=group, mode=mode),
    }


def converged(cfg: GenericRunnerRegistration) -> dict[Any, Any]:
    """macmini as the playbook left it: sqlite3, pinned mc, runner, accounts and aliases."""

    run = cfg.runner
    responses: dict[Any, Any] = {
        **ANCESTORS,
        **MC_PRESENT,
        **fakehost.deb_installed(*cfg.packages),
        re.compile(r"alias list minio \)"): ["none"],
    }
    for a in cfg.accesses:
        responses[re.compile(rf"alias list {a.alias} \)")] = [alias_digest(a.url, a.account.user, secret(a.target))]
    for path in ("/usr/local/libexec", run.libexec_root, run.runner_dir, run.services, run.service_dir):
        responses.update(fakehost.directory(path))
    responses.update(fakehost.directory("/etc/sudoers.d"))
    responses.update(_file(run.script, runner_script(run, cfg.variables), group="deploy", mode="-rwxr-x---"))
    config = service_config(run)
    responses.update(_file(f"{run.service_dir}/config.json", config, group="root", mode="-rw-r--r--"))
    responses.update(_file(run.sudoers, sudoers_rule(run), group="root", mode="-r--r-----"))
    responses[STORED] = [json.dumps(json.loads(config))]
    return responses


def deploy(cfg: GenericRunnerRegistration, given: dict[str, str] | None = None) -> Any:
    def run() -> None:
        install_generic_registration(cfg, secrets=secrets(cfg) if given is None else given)

    return run


def refused(run: Any) -> str:
    assert isinstance(run.error, DeployError), run.error
    assert run.executed_commands == []
    return str(run.error)


def test_the_runner_config_and_sudoers_match_the_macmini_fixtures() -> None:
    cfg = registration()
    script = runner_script(cfg.runner, cfg.variables)

    assert hashlib.sha256(script.encode()).hexdigest() == runner_sha256()[CASE]
    assert service_config(cfg.runner) == LIVE_CONFIG
    assert sudoers_rule(cfg.runner) == LIVE_SUDOERS
    assert cfg.runner.script == "/usr/local/libexec/fastdeploy/echoport-backup/backup.py"
    assert cfg.runner.service_dir == "/home/fastdeploy/site/services/echoport-backup"


def test_the_macmini_case_lists_the_sixteen_targets_in_the_playbooks_order() -> None:
    aliases = INPUTS[CASE]["inputs"]["echoport_backup_minio_prefix_aliases"]

    assert len(aliases) == 16
    assert list(aliases)[-1] == "echoport"
    assert all(alias == f"backup-{target}" for target, alias in aliases.items())


def test_a_converged_host_gets_no_mutating_operation() -> None:
    cfg = registration()
    run = run_deploy_fake(deploy(cfg), responses=converged(cfg))

    assert run.succeeded, run.error
    assert run.mutating_changed_ops == []
    assert not any(s in run.all_text() for s in secrets(cfg).values())


def test_a_first_run_follows_the_playbooks_order() -> None:
    cfg = registration({"archive": "rustfs-backup-archive", "nyxmon": "rustfs-backup-nyxmon"})
    responses: dict[Any, Any] = {
        **ANCESTORS,
        **MC_PRESENT,
        re.compile(r"alias list minio \)"): ["present-digest"],
    }
    run = run_deploy_fake(register_generic_runner, cfg, secrets=secrets(cfg), responses=responses)

    assert run.succeeded, run.error
    names = [n.removeprefix("Echoport generic runner registration | ") for n in run.changed_ops]
    order = [
        "Install the packages of echoport-backup",
        "Install the echoport-backup runner script",
        "Write config.json of echoport-backup",
        "Sync FastDeploy services for echoport-backup",
        "Configure mc alias rustfs-backup-archive of root",
        "Remove retired mc alias minio of root",
        "Configure mc alias rustfs-backup-nyxmon of root",
    ]
    assert [n for n in names if n in order] == order
    # RustFS creates the accounts; the retired alias goes once.
    assert not any("MinIO user" in n or "MinIO policy" in n for n in names)
    assert names.count("Remove retired mc alias minio of root") == 1
    assert not any(s in run.all_text() for s in secrets(cfg).values())


def test_a_missing_mc_is_downloaded_and_verified() -> None:
    cfg = registration()
    responses = {k: v for k, v in converged(cfg).items() if k not in MC_PRESENT}
    run = run_deploy_fake(deploy(cfg), responses=responses)

    assert run.succeeded, run.error
    assert [n.split(" | ", 1)[-1] for n in run.mutating_changed_ops] == ["Download pinned MinIO client"]
    assert any(MC_SHA256 in command and "sha256sum -c" in command for command in run.executed_commands)


def test_the_secrets_must_be_exactly_the_targets() -> None:
    cfg = registration()
    given = secrets(cfg)
    del given["archive"]

    assert "exactly the secrets of its targets" in refused(
        run_deploy_fake(deploy(cfg, given), responses=converged(cfg))
    )


def test_a_bad_secret_refuses_before_any_write() -> None:
    cfg = registration()
    given = {**secrets(cfg), "nyxmon": "CHANGEME"}

    assert "placeholder CHANGEME" in refused(run_deploy_fake(deploy(cfg, given), responses=converged(cfg)))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            lambda v, a: (
                {
                    **v,
                    "echoport_backup_minio_prefix_aliases": dict(
                        reversed(v["echoport_backup_minio_prefix_aliases"].items())
                    ),
                },
                a,
            ),
            "in order",
        ),
        (lambda v, a: (v, a[:-1]), "in order"),
        (lambda v, a: ({**v, "echoport_backup_default_bucket": "other"}, a), "every access's bucket"),
        (lambda v, a: ({**v, "echoport_backup_minio_require_prefix_alias": "yes"}, a), "must be a bool"),
        (lambda v, a: (v, (*a[:-1], a[-1].model_copy(update={"retired_aliases": ()}))), "same aliases"),
    ],
)
def test_the_playbooks_values_are_enforced(change: Any, message: str) -> None:
    cfg = registration()
    variables, accesses = change(dict(cfg.variables), cfg.accesses)

    with pytest.raises(ValueError, match=message):
        GenericRunnerRegistration(runner=cfg.runner, accesses=accesses, variables=variables)


def test_another_template_is_refused() -> None:
    cfg = registration()

    with pytest.raises(ValueError, match=r"renders backup\.py\.j2"):
        GenericRunnerRegistration(
            runner=cfg.runner.model_copy(update={"template": "delve_backup.py.j2"}),
            accesses=cfg.accesses,
            variables=cfg.variables,
        )


SCRATCH_FLAG = "Allow Echoport scratch restores of archive"


def test_a_scratch_target_gets_the_flag_after_the_runner() -> None:
    cfg = registration(scratch_targets=("archive",))
    responses = {**converged(cfg), "/home/echoport/site/manage.py": ["pending"]}
    run = run_deploy_fake(deploy(cfg), responses=responses)

    assert run.succeeded, run.error
    names = [n.split(" | ", 1)[-1] for n in run.mutating_changed_ops]
    assert names == [SCRATCH_FLAG]
    [apply] = [c for c in run.executed_commands if "scratch_restore_enabled" in c and '"mode": "apply"' in c]
    assert '"name": "archive"' in apply
    assert '"fastdeploy_service": "echoport-backup"' in apply


def test_a_set_flag_plans_nothing() -> None:
    cfg = registration(scratch_targets=("archive",))
    responses = {**converged(cfg), "/home/echoport/site/manage.py": ["unchanged"]}
    run = run_deploy_fake(deploy(cfg), responses=responses)

    assert run.succeeded, run.error
    assert run.mutating_changed_ops == []


@pytest.mark.parametrize("targets", [("unknown",), ("archive", "archive")])
def test_scratch_targets_must_be_distinct_targets_of_the_runner(targets: tuple[str, ...]) -> None:
    with pytest.raises(ValueError, match="scratch targets"):
        registration(scratch_targets=targets)
