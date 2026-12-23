from typing import Any

import pytest
from pydantic import ValidationError

from ops_deploy.base import RootExcludedUserUnit, SystemdUnitMasksConfig, UnitMask, deploy_systemd_unit_masks
from ops_deploy.base.systemd_unit_masks import not_root_dropin, render_not_root_dropin
from ops_deploy.testing import run_deploy_fake
from tests import fakehost
from tests.fakehost import LINUX
from tests.test_base_headless_mode import SYSTEMD, units


def run(cfg: SystemdUnitMasksConfig, *states: tuple[str, str, str]) -> Any:
    return run_deploy_fake(deploy_systemd_unit_masks, cfg, responses={**SYSTEMD, **units(*states)})


def test_stops_masks_and_resets_a_running_unit() -> None:
    cfg = SystemdUnitMasksConfig(units=(UnitMask(unit="openipmi.service", reason="no BMC"),))

    result = run(cfg, ("loaded", "active", "enabled"))

    assert result.succeeded, result.error
    assert result.executed_commands == [
        "systemctl stop openipmi.service || true",
        "systemctl mask openipmi.service",
        "systemctl reset-failed openipmi.service 2>/dev/null || true",
    ]
    assert result.changed_ops == ["systemd unit masks | Mask openipmi.service (no BMC)"]


def test_masked_failed_unit_only_gets_its_failed_state_cleared() -> None:
    cfg = SystemdUnitMasksConfig(units=(UnitMask(unit="openipmi.service"),))

    result = run(cfg, ("masked", "failed", "masked"))

    assert result.executed_commands == ["systemctl reset-failed openipmi.service"]


def test_converged_host_changes_nothing() -> None:
    cfg = SystemdUnitMasksConfig(units=(UnitMask(unit="a.service"),), unmask=("b.timer",))

    # Order of the fact: unmask list first, then masks.
    result = run(cfg, ("loaded", "inactive", "enabled"), ("masked", "inactive", "masked"))

    assert result.succeeded, result.error
    assert result.changed_ops == []


def test_unmasks_a_unit_no_longer_listed() -> None:
    cfg = SystemdUnitMasksConfig(unmask=("b.timer",))

    result = run(cfg, ("masked", "inactive", "masked"))

    assert result.executed_commands == ["systemctl unmask b.timer"]


def test_options_off_only_mask() -> None:
    cfg = SystemdUnitMasksConfig(units=(UnitMask(unit="a.service"),), stop_now=False, reset_failed=False)

    result = run(cfg, ("loaded", "failed", "enabled"))

    assert result.executed_commands == ["systemctl mask a.service"]


def test_no_units_gathers_no_unit_facts() -> None:
    result = run_deploy_fake(deploy_systemd_unit_masks, SystemdUnitMasksConfig(), responses=SYSTEMD)

    assert result.succeeded, result.error
    assert not any("for unit in" in command for command in result.fact_commands)


def test_refuses_non_systemd_host() -> None:
    result = run_deploy_fake(deploy_systemd_unit_masks, SystemdUnitMasksConfig(), responses=LINUX)

    assert "requires a systemd-managed host" in str(result.error)


@pytest.mark.parametrize("unit", ["openipmi", "", "a b.service", "x.service;reboot"])
def test_rejects_units_without_a_type_suffix_or_with_odd_characters(unit: str) -> None:
    with pytest.raises(ValidationError):
        UnitMask(unit=unit)


def test_rejects_a_unit_in_both_lists() -> None:
    with pytest.raises(ValidationError, match="both masked and unmasked"):
        SystemdUnitMasksConfig(units=(UnitMask(unit="a.service"),), unmask=("a.service",))


def test_runtime_mask_gets_a_persistent_mask() -> None:
    cfg = SystemdUnitMasksConfig(units=(UnitMask(unit="a.service"),))

    result = run(cfg, ("masked", "inactive", "masked-runtime"))

    assert result.executed_commands == ["systemctl mask a.service"]


WIREPLUMBER = "/etc/systemd/user/wireplumber.service.d/ops-deploy-not-root.conf"
FILTER_CHAIN = "/etc/systemd/user/filter-chain.service.d/ops-deploy-not-root.conf"
STALE_LIST = "find -H /etc/systemd/user -mindepth 2 -maxdepth 2 -path '*.d/ops-deploy-not-root.conf'"


def user_units_cfg() -> SystemdUnitMasksConfig:
    return SystemdUnitMasksConfig(
        root_excluded_user_units=(
            RootExcludedUserUnit(unit="wireplumber.service", reason="bound to pipewire, which skips root"),
            RootExcludedUserUnit(unit="filter-chain.service"),
        )
    )


def converged_user_units(cfg: SystemdUnitMasksConfig) -> dict[str, Any]:
    responses: dict[str, Any] = {**SYSTEMD, STALE_LIST: [WIREPLUMBER, FILTER_CHAIN]}
    for entry in cfg.root_excluded_user_units:
        path = str(not_root_dropin(entry.unit))
        responses.update(fakehost.directory(path.rsplit("/", 1)[0]))
        responses.update(fakehost.file(path, render_not_root_dropin(entry)))
    return responses


def test_user_units_get_a_drop_in_that_only_skips_root() -> None:
    cfg = user_units_cfg()

    result = run_deploy_fake(deploy_systemd_unit_masks, cfg, responses=SYSTEMD)

    assert result.succeeded, result.error
    assert result.upload(WIREPLUMBER).decode() == (
        "# Managed by ops-deploy (systemd unit masks): bound to pipewire, which skips root\n"
        "[Unit]\n"
        "ConditionUser=!root\n"
    )
    assert result.upload(FILTER_CHAIN).decode() == (
        "# Managed by ops-deploy (systemd unit masks)\n[Unit]\nConditionUser=!root\n"
    )
    assert "systemd unit masks | Keep filter-chain.service out of root's user manager" in result.changed_ops
    # No system unit is touched and no unit facts are gathered.
    assert not any("systemctl" in command for command in result.executed_commands)
    assert not any("for unit in" in command for command in result.fact_commands)


def test_converged_user_unit_drop_ins_change_nothing() -> None:
    cfg = user_units_cfg()

    result = run_deploy_fake(deploy_systemd_unit_masks, cfg, responses=converged_user_units(cfg))

    assert result.succeeded, result.error
    assert result.changed_ops == []
    assert result.uploads == []


def test_drop_in_no_longer_listed_is_removed() -> None:
    cfg = SystemdUnitMasksConfig(
        root_excluded_user_units=(RootExcludedUserUnit(unit="filter-chain.service"),),
    )
    responses = converged_user_units(user_units_cfg())

    result = run_deploy_fake(deploy_systemd_unit_masks, cfg, responses=responses)

    assert result.succeeded, result.error
    assert result.executed_commands == [
        f"rm -f {WIREPLUMBER}",
        "rmdir --ignore-fail-on-non-empty /etc/systemd/user/wireplumber.service.d",
    ]


@pytest.mark.parametrize("reason", ["two\nlines", "carriage\rreturn", "nul\x00"])
def test_rejects_a_reason_that_could_add_a_directive(reason: str) -> None:
    with pytest.raises(ValidationError):
        RootExcludedUserUnit(unit="wireplumber.service", reason=reason)


def test_only_drop_ins_this_deploy_can_write_are_removed() -> None:
    responses = {
        **SYSTEMD,
        STALE_LIST: [
            "/etc/systemd/user/old unit.service.d/ops-deploy-not-root.conf",
            "/etc/systemd/user/.hidden.service.d/ops-deploy-not-root.conf",
            "/etc/systemd/user/worker-.service.d/ops-deploy-not-root.conf",
            "/etc/systemd/user/worker-@x.service.d/ops-deploy-not-root.conf",
            "/etc/systemd/user/gone@.service.d/ops-deploy-not-root.conf",
        ],
    }

    result = run_deploy_fake(deploy_systemd_unit_masks, SystemdUnitMasksConfig(), responses=responses)

    assert result.succeeded, result.error
    assert result.executed_commands == [
        "rm -f /etc/systemd/user/gone@.service.d/ops-deploy-not-root.conf",
        "rmdir --ignore-fail-on-non-empty /etc/systemd/user/gone@.service.d",
    ]


@pytest.mark.parametrize(
    "unit",
    ["wireplumber@.service", "x.service", "a-b.service", "a.b-c.socket", "-worker.service", "worker@special-.service"],
)
def test_accepts_plain_and_template_user_units(unit: str) -> None:
    assert RootExcludedUserUnit(unit=unit).unit == unit


@pytest.mark.parametrize(
    "unit",
    [
        "wireplumber",
        "../x.service",
        "a/b.service",
        ".hidden.service",
        "worker-.service",
        "-.service",
        "worker-@.service",
        "worker-@special.service",
    ],
)
def test_rejects_user_units_that_are_hidden_prefix_drop_ins_or_paths(unit: str) -> None:
    with pytest.raises(ValidationError):
        RootExcludedUserUnit(unit=unit)


def test_rejects_a_user_unit_listed_twice() -> None:
    with pytest.raises(ValidationError, match="listed twice"):
        SystemdUnitMasksConfig(
            root_excluded_user_units=(
                RootExcludedUserUnit(unit="wireplumber.service"),
                RootExcludedUserUnit(unit="wireplumber.service", reason="again"),
            )
        )


LINGER = "test -e /var/lib/systemd/linger/root"


@pytest.mark.parametrize(
    ("wanted", "present", "commands"),
    [
        (True, "no", ["loginctl enable-linger root"]),
        (True, "yes", []),
        (False, "yes", ["loginctl disable-linger root"]),
        (False, "no", []),
    ],
)
def test_root_linger_follows_the_config(wanted: bool, present: str, commands: list[str]) -> None:
    cfg = SystemdUnitMasksConfig(root_linger=wanted)

    result = run_deploy_fake(deploy_systemd_unit_masks, cfg, responses={**SYSTEMD, LINGER: [present]})

    assert result.succeeded, result.error
    assert result.executed_commands == commands


def test_root_linger_is_left_alone_by_default() -> None:
    result = run_deploy_fake(deploy_systemd_unit_masks, SystemdUnitMasksConfig(), responses=SYSTEMD)

    assert result.succeeded, result.error
    assert not any("linger" in command for command in result.fact_commands + result.executed_commands)


def test_root_linger_comes_after_the_drop_ins() -> None:
    cfg = SystemdUnitMasksConfig(
        root_linger=True, root_excluded_user_units=(RootExcludedUserUnit(unit="filter-chain.service"),)
    )

    result = run_deploy_fake(deploy_systemd_unit_masks, cfg, responses={**SYSTEMD, LINGER: ["no"]})

    assert result.succeeded, result.error
    assert result.changed_ops[-1] == "systemd unit masks | Enable linger for root"
