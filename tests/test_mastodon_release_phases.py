"""Upstream's two migration phases and Corepack for Node >= 25 (Mastodon 5.0)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ops_deploy.services.mastodon import deploy_mastodon
from ops_deploy.testing import run_deploy_fake
from tests.test_mastodon import secrets
from tests.test_mastodon_release import inspection, responses
from tests.test_mastodon_release_source import host_module, release_config

PRE = "20260101000000"
POST = "20260102000000"


def phased(tmp_path: Path) -> tuple[Any, dict[str, Any], list[list[str]], dict[str, list[str]]]:
    module = host_module(tmp_path)
    cfg = release_config(migration_versions=[PRE, POST]).model_dump()
    cfg["source_tracked_paths"] = [
        "db/migrate/" + PRE + "_add_table.rb",
        "db/post_migrate/" + POST + "_drop_column.rb",
        "db/post_migrate/README.md",
    ]
    db: dict[str, list[str]] = {"versions": []}
    calls: list[list[str]] = []

    def user(_cfg: Any, argv: list[str], **_kwargs: Any) -> Any:
        calls.append(argv)
        if argv[-1] == "db:migrate":
            db["versions"] = [PRE] if "SKIP_POST_DEPLOYMENT_MIGRATIONS=true" in argv else [PRE, POST]
        return SimpleNamespace(returncode=0, stdout="")

    module.user = user
    module.database_versions = lambda _payload: list(db["versions"])
    return module, cfg, calls, db


def test_pre_phase_skips_post_deployment_migrations_and_post_phase_completes(tmp_path: Path) -> None:
    module, cfg, calls, db = phased(tmp_path)
    module.migrate({"config": cfg})
    assert db["versions"] == [PRE]
    assert calls[-1] == ["env", "SKIP_POST_DEPLOYMENT_MIGRATIONS=true", "bundle", "exec", "rails", "db:migrate"]
    assert module.state_read("pending-rollout") is True
    module.migrate_post({"config": cfg})
    assert db["versions"] == [PRE, POST]
    assert calls[-1] == ["bundle", "exec", "rails", "db:migrate"]


def test_pre_phase_refuses_a_missing_pre_deployment_identity(tmp_path: Path) -> None:
    module, cfg, _calls, db = phased(tmp_path)
    module.user = lambda *_args, **_kwargs: None
    with pytest.raises(ValueError, match="pre-deployment migrations remain pending"):
        module.migrate({"config": cfg})
    assert db["versions"] == []


def test_post_phase_refuses_remaining_post_identity(tmp_path: Path) -> None:
    module, cfg, _calls, db = phased(tmp_path)
    db["versions"] = [PRE]
    module.user = lambda *_args, **_kwargs: None
    with pytest.raises(ValueError, match="post-deployment identities"):
        module.migrate_post({"config": cfg})


def test_retry_after_failed_post_phase_runs_no_pre_migration_but_owes_rollout(tmp_path: Path) -> None:
    module, cfg, calls, db = phased(tmp_path)
    db["versions"] = [PRE]
    module.migrate({"config": cfg})
    assert calls == []
    assert module.state_read("pending-rollout") is True
    assert module.state_read("pending-cache-clear") is True
    module.migrate_post({"config": cfg})
    assert db["versions"] == [PRE, POST]


@pytest.mark.parametrize("shipped", [True, False])
def test_corepack_is_installed_only_when_the_node_has_none(tmp_path: Path, shipped: bool) -> None:
    module = host_module(tmp_path)
    cfg = release_config().model_dump()
    cfg["nvm_dir"] = str(tmp_path / "nvm")
    bin_dir = module.node_bin(cfg)
    bin_dir.mkdir(parents=True)
    if shipped:
        (bin_dir / "corepack").write_text("")
    calls: list[list[str]] = []
    module.user = lambda _cfg, argv, **_kwargs: calls.append(argv)
    module.verify_source = lambda _cfg: None
    module.yarn_output = lambda _cfg: True
    module.yarn(cfg)
    expected = [] if shipped else [["npm", "install", "--global", "corepack@0.37.0"]]
    assert calls[: len(expected) + 1] == [*expected, ["corepack", "enable"]]


def test_corepack_package_is_an_exact_version() -> None:
    with pytest.raises(ValueError, match="corepack_npm_package"):
        release_config(corepack_npm_package="corepack@latest")


def test_release_runs_post_migrations_after_restart_and_before_health() -> None:
    cfg = release_config()
    observed = inspection(source=True, pending_migrations=[POST])
    run = run_deploy_fake(deploy_mastodon, cfg=cfg, secrets=secrets(), responses=responses(cfg, observed))
    assert run.succeeded, run.error
    commands = run.executed_commands
    pre = next(i for i, value in enumerate(commands) if value.endswith(" migrate"))
    post = next(i for i, value in enumerate(commands) if value.endswith(" migrate_post"))
    health = next(i for i, value in enumerate(commands) if value.endswith(" health"))
    restarts = [i for i, value in enumerate(commands) if "systemctl restart mastodon-" in value]
    assert restarts
    assert pre < min(restarts)
    assert max(restarts) < post < health


def test_release_without_pending_migrations_plans_no_migration_phase() -> None:
    cfg = release_config()
    observed = inspection(source=True)
    run = run_deploy_fake(deploy_mastodon, cfg=cfg, secrets=secrets(), responses=responses(cfg, observed))
    assert run.succeeded, run.error
    assert not any(value.endswith((" migrate", " migrate_post")) for value in run.executed_commands)
