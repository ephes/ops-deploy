"""The optional default-site ops admin account, reconciled like the HA account."""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError

from ops_deploy.core.secrets import SecretRef, SecretValues
from ops_deploy.services.unifi import UnifiConfig
from ops_deploy.services.unifi.deploy import payload
from ops_deploy.services.unifi.routine import OPS_ADMIN
from tests.test_unifi import CFG, SENTINEL
from tests.test_unifi_routine import SELECTION

OPS_SENTINEL = "ops-admin-sentinel-Qm7tW2xLp9Vr4Kz8"
ROUTINE = {**CFG.model_dump(), "routine": SELECTION, "create_ops_admin_user": True}
SECRETS = SecretValues(
    SecretRef("secrets/test.yml"), {"mongodb_password": SENTINEL, "ops_admin_password": OPS_SENTINEL}
)


def namespace() -> dict[str, Any]:
    scope: dict[str, Any] = {"__name__": "fixture"}
    exec(OPS_ADMIN.split("\ntry:\n    ops_main")[0], scope)
    return scope


def state(**overrides: Any) -> dict[str, Any]:
    return {
        "opts": {"security": {"authorization": "enabled"}},
        "ops": {"_id": "a1", "x_shadow": "hash"},
        "site": True,
        "privileges": [{"admin_id": "a1", "site_id": "s1", "role": "admin", "permissions": []}],
        "site_access": True,
        **overrides,
    }


def test_ops_admin_requires_routine_and_distinct_name() -> None:
    with pytest.raises(ValidationError, match="requires routine"):
        UnifiConfig(**{**CFG.model_dump(), "create_ops_admin_user": True})
    with pytest.raises(ValidationError, match="must differ"):
        UnifiConfig(**{**ROUTINE, "ops_admin_username": "homeassistant"})
    assert UnifiConfig(**ROUTINE).ops_admin_username == "ops-admin"


def test_payload_requires_strong_ops_admin_password() -> None:
    cfg = UnifiConfig(**ROUTINE)
    data = json.loads(payload(cfg, SECRETS))
    assert data["create_ops_admin_user"] is True
    assert data["ops_admin_password"] == OPS_SENTINEL
    for weak in ("short", "CHANGEME-" + "x" * 20):
        weak_secrets = SecretValues(
            SecretRef("secrets/test.yml"), {"mongodb_password": SENTINEL, "ops_admin_password": weak}
        )
        with pytest.raises(ValueError, match="ops_admin_password"):
            payload(cfg, weak_secrets)
    with pytest.raises(Exception, match="ops_admin_password"):
        payload(cfg, SecretValues(SecretRef("secrets/test.yml"), {"mongodb_password": SENTINEL}))
    # Disabled by default: no key needed, nothing transported.
    assert json.loads(payload(CFG, SECRETS))["ops_admin_password"] == ""


def test_pending_only_for_missing_drifted_or_non_admin_account() -> None:
    scope = namespace()
    scope["matches_password"] = lambda *_: True
    data = {"ops_admin_password": OPS_SENTINEL}
    assert scope["ops_pending"](state(), data) is False
    assert scope["ops_pending"](state(ops=None), data) is True
    assert scope["ops_pending"](state(privileges=[]), data) is True
    assert scope["ops_pending"](state(site_access=False), data) is True
    readonly = [{"role": "readonly", "permissions": []}]
    assert scope["ops_pending"](state(privileges=readonly), data) is True
    scope["matches_password"] = lambda *_: False
    assert scope["ops_pending"](state(), data) is True


def test_scripts_touch_only_the_named_account_with_admin_role() -> None:
    scope = namespace()
    data = json.loads(payload(UnifiConfig(**ROUTINE), SECRETS))
    probe = scope["ops_probe"](data)
    assert 'a.auth("unifi"' in probe
    assert '"ops-admin"' in probe
    assert "insertOne" not in probe
    assert ".update" not in probe
    script = scope["ops_javascript"](data, "$6$fixture$hash")
    assert 'role:"admin"' in script
    assert "readonly" not in script
    assert "drop" not in script
    assert "deleteMany" not in script
    assert "remove(" not in script
    assert "homeassistant" not in script.split("const ops=u.admin.findOne(")[1]
    assert OPS_SENTINEL not in script


def test_apply_writes_once_then_verifies(monkeypatch: pytest.MonkeyPatch) -> None:
    scope = namespace()
    data = json.loads(payload(UnifiConfig(**ROUTINE), SECRETS))
    scripts: list[str] = []
    answers = [state(ops=None, privileges=[], site_access=False), {"changed": True}, state()]

    def fake_state(_: dict[str, Any]) -> dict[str, Any]:
        scripts.append(scope["javascript"](data))
        return answers.pop(0)

    scope["mongodb_state"] = fake_state
    scope["password_hash"] = lambda password, existing: "$6$fixture$hash"
    scope["matches_password"] = lambda password, hashed: hashed == "hash" and password == OPS_SENTINEL
    scope["ops_main"]("apply", data)
    assert len(scripts) == 3
    assert "insertOne" in scripts[1]
    assert "insertOne" not in scripts[0] + scripts[2]
    # The client's original script generator is restored afterwards.
    assert "const ha=" in scope["javascript"](data)


def test_check_reports_without_writing() -> None:
    scope = namespace()
    data = json.loads(payload(UnifiConfig(**ROUTINE), SECRETS))
    scripts: list[str] = []

    def fake_state(_: dict[str, Any]) -> dict[str, Any]:
        scripts.append(scope["javascript"](data))
        return state(ops=None)

    scope["mongodb_state"] = fake_state
    scope["ops_main"]("check", data)
    assert len(scripts) == 1
    assert "insertOne" not in scripts[0]


def test_ops_admin_source_compiles() -> None:
    compile(OPS_ADMIN, "ops_admin", "exec")


def test_deploy_applies_pending_account_with_secret_on_stdin_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from ops_deploy.services.unifi import deploy_unifi, routine
    from ops_deploy.testing import run_deploy_fake
    from tests.test_unifi import converged

    monkeypatch.setattr(routine, "prepare_routine", lambda *_: (False, False))
    monkeypatch.setattr(routine, "reconcile_ha", lambda **_: None)
    responses = {"UniFi ops admin reconciliation refused": ["pending"], **converged()}
    run = run_deploy_fake(deploy_unifi, UnifiConfig(**ROUTINE), SECRETS, responses=responses)
    assert run.succeeded, run.error
    applies = [stdin for command, stdin in run.stdin if "ops_main" in command and command.rstrip().endswith("apply")]
    assert len(applies) == 1
    assert json.loads(applies[0])["ops_admin_password"] == OPS_SENTINEL
    assert not any(OPS_SENTINEL in command for command in run.executed_commands + run.fact_commands)
