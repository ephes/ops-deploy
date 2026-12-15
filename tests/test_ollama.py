"""The launchd plist and retained-state/no-restart behavior for native macOS Ollama."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import plistlib
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from ops_deploy.core.config import ConfigValidationError
from ops_deploy.services.ollama import OllamaConfig, deploy_ollama
from ops_deploy.services.ollama.deploy import render_plist
from ops_deploy.testing import run_deploy_fake
from tests.goldens import assert_golden

ROOT = Path(__file__).parents[1]
GOLDEN = Path(__file__).parent / "golden" / "ollama"


def host_script() -> Any:
    spec = importlib.util.spec_from_file_location(
        "ollama_host_test", ROOT / "src/ops_deploy/services/ollama/files/ollama_host.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("custom", [False, True])
def test_plist_matches_golden(custom: bool) -> None:
    cfg = OllamaConfig(
        user="vibe" if custom else "ollama",
        group="vibe" if custom else "ollama",
        site_path=Path("/opt/llm") if custom else Path("/usr/local/var/ollama"),
        models_dir=Path("/opt/llm/models") if custom else Path("/usr/local/var/ollama/models"),
        log_dir=Path("/var/log/ollama") if custom else Path("/usr/local/var/ollama/logs"),
        launchd_command_args=("--fixture", "argument with spaces") if custom else (),
    )
    name = "custom.plist" if custom else "defaults.plist"
    assert_golden(GOLDEN / name, render_plist(cfg, "/opt/homebrew/bin/ollama"))


def test_xml_arguments_and_environment_are_valid_not_interpreted() -> None:
    cfg = OllamaConfig(env={"A&B": '<literal>&"'}, launchd_command_args=("<x>&",))
    parsed = plistlib.loads(render_plist(cfg, "/path with &/ollama").encode())
    assert parsed["EnvironmentVariables"] == cfg.env
    assert parsed["ProgramArguments"] == ["/path with &/ollama", "serve", "<x>&"]


@pytest.mark.parametrize(
    "changes",
    [
        {"models_dir": "/"},
        {"log_dir": "/a/../b"},
        {"brew_user": "bad user"},
        {"launchd_label": "a/b"},
        {"env": {"A\nB": "x"}},
    ],
)
def test_invalid_config_rejected_before_host_access(changes: dict[str, Any]) -> None:
    with pytest.raises(ConfigValidationError):
        OllamaConfig(**changes)


def test_disabled_deploy_has_no_operations() -> None:
    run = run_deploy_fake(deploy_ollama, OllamaConfig(enabled=False))
    assert run.succeeded
    assert run.ops == []
    assert run.fact_commands == []


def test_converged_deploy_has_zero_mutations_uploads_or_staging() -> None:
    run = run_deploy_fake(deploy_ollama, OllamaConfig(brew_user="owner"), responses={" status ": ["current"]})
    assert run.succeeded
    assert run.mutating_changed_ops == []
    assert run.uploads == []
    assert len(run.executed_commands) == 1
    assert " verify " in run.executed_commands[0]


def test_failed_apply_stops_before_readiness() -> None:
    run = run_deploy_fake(
        deploy_ollama,
        OllamaConfig(brew_user="owner"),
        responses={" status ": ["changed"], " apply ": {"success": False, "stderr": "owned fault"}},
    )
    assert not run.succeeded
    assert not any(" verify " in command for command in run.executed_commands)


def test_directory_repair_never_changes_retained_children(tmp_path: Path) -> None:
    module = host_script()
    model = tmp_path / "models"
    model.mkdir(mode=0o755)
    child = model / "retained.bin"
    child.write_bytes(b"owned fixture bytes")
    child.chmod(0o640)
    before = child.stat()
    cfg = OllamaConfig(site_path=tmp_path, models_dir=model, log_dir=tmp_path / "logs", manage_user=False).model_dump(
        mode="json"
    )
    records = {"Users": {"UniqueID": str(os.getuid())}, "Groups": {"PrimaryGroupID": str(os.getgid())}}
    with patch.object(module, "record", side_effect=lambda kind, name: records[kind]):
        assert not module.directories(cfg)
        module.directories(cfg, apply=True)
        assert module.directories(cfg)
    assert child.read_bytes() == b"owned fixture bytes"
    after = child.stat()
    assert (after.st_ino, after.st_mtime_ns, after.st_mode, after.st_uid, after.st_gid) == (
        before.st_ino,
        before.st_mtime_ns,
        before.st_mode,
        before.st_uid,
        before.st_gid,
    )


@pytest.fixture
def converged_host() -> Any:
    module = host_script()
    with (
        patch.object(module, "installed", return_value=True),
        patch.object(module, "brew_job", return_value=False),
        patch.object(module, "ensure_identity"),
        patch.object(module, "directories", return_value=False),
        patch.object(module, "plist_current", return_value=True),
        patch.object(module, "launchd", return_value=(True, True)),
        patch.object(module, "foreign_processes", return_value=[]),
        patch.object(module.os, "access", return_value=True),
        patch.object(module, "brew") as brew,
        patch.object(module, "run") as run,
    ):
        yield module, brew, run


def test_metadata_only_repair_preserves_running_version_and_pid(converged_host: Any) -> None:
    module, brew, run = converged_host
    cfg = OllamaConfig(brew_user="owner").model_dump(mode="json")
    cfg["resolved_binary"] = "/installed/newer/ollama"
    module.apply(cfg)
    brew.assert_not_called()
    run.assert_not_called()
    module.directories.assert_called_once_with(cfg, apply=True)


def test_stopped_job_recovery_does_not_reinstall_or_replace_plist(converged_host: Any) -> None:
    module, brew, run = converged_host
    cfg = OllamaConfig(brew_user="owner").model_dump(mode="json")
    cfg["resolved_binary"] = "/installed/ollama"
    module.launchd.return_value = (True, False)
    module.apply(cfg)
    brew.assert_not_called()
    run.assert_called_once_with(["/bin/launchctl", "kickstart", "-k", "system/com.ollama.ollama"])


def test_changed_plist_reloads_only_its_system_label(converged_host: Any) -> None:
    module, brew, run = converged_host
    cfg = OllamaConfig(brew_user="owner", launchd_label="com.example.owned-ollama").model_dump(mode="json")
    cfg["resolved_binary"] = "/installed/ollama"
    module.plist_current.return_value = False
    with patch.object(module, "publish_plist") as publish, patch.object(module, "unload") as unload:
        module.apply(cfg)
    unload.assert_called_once_with(cfg)
    publish.assert_called_once_with(cfg)
    assert [call.args[0][1] for call in run.call_args_list] == ["bootstrap", "enable", "kickstart"]
    brew.assert_not_called()


@pytest.mark.parametrize(
    ("code", "diagnostic", "expected"),
    [
        (0, "", "loaded"),
        (113, 'Bad request.\nCould not find service "org.example.custom" in domain for system', "absent"),
        (113, 'Could not find service "other" in domain for system', None),
        (113, 'Could not find service "org.example.custom" in domain for user gui: 501', None),
        (1, "permission denied", None),
    ],
)
def test_remove_host_checks_launchd_before_and_after_bootout(
    code: int, diagnostic: str, expected: str | None, capsys: pytest.CaptureFixture[str]
) -> None:
    module = host_script()
    label = "org.example.custom"
    target = base64.b64encode(json.dumps({"launchd_label": label}).encode()).decode()
    status = SimpleNamespace(returncode=code, stdout="", stderr=diagnostic)
    loaded = SimpleNamespace(returncode=0, stdout="", stderr="")
    service = "system/" + label
    with (
        patch.object(sys, "argv", ["ollama", "launchd-status", target]),
        patch.object(module, "run", return_value=status) as run,
    ):
        if expected is None:
            with pytest.raises(RuntimeError, match="launchd state"):
                module.main()
        else:
            module.main()
            assert capsys.readouterr().out.strip() == expected
        run.assert_called_once_with(["/bin/launchctl", "print", service], check=False)
    if expected == "loaded":
        return
    with (
        patch.object(sys, "argv", ["ollama", "unload", target]),
        patch.object(module, "run", side_effect=[SimpleNamespace(returncode=36), loaded, status]) as run,
        patch.object(module.time, "sleep") as sleep,
    ):
        if expected is None:
            with pytest.raises(RuntimeError, match="launchd state"):
                module.main()
        else:
            module.main()
    assert [call.args[0] for call in run.call_args_list] == [
        ["/bin/launchctl", action, service] for action in ("bootout", "print", "print")
    ]
    sleep.assert_called_once_with(1)


def test_unload_waits_for_in_progress_job_before_returning() -> None:
    module = host_script()
    cfg = OllamaConfig(brew_user="owner").model_dump(mode="json")
    with (
        patch.object(module, "run", return_value=SimpleNamespace(returncode=36)) as run,
        patch.object(module, "launchd", side_effect=[(True, False), (True, False), (False, False)]) as state,
        patch.object(module.time, "sleep") as sleep,
    ):
        module.unload(cfg)
    run.assert_called_once_with(["/bin/launchctl", "bootout", "system/com.ollama.ollama"], check=False)
    assert state.call_count == 3
    assert sleep.call_count == 2


def test_slow_bootout_is_decided_by_polling() -> None:
    module = host_script()
    cfg = {"launchd_label": "org.example.custom"}
    with (
        patch.object(module, "run", side_effect=subprocess.TimeoutExpired("launchctl", 10)),
        patch.object(module, "launchd", side_effect=[(True, True), (False, False)]) as state,
        patch.object(module.time, "sleep"),
    ):
        module.unload(cfg)
    assert state.call_count == 2


def test_readiness_survives_a_launchd_probe_without_an_answer() -> None:
    module = host_script()
    cfg = {"launchd_label": "org.example.custom"}
    unknown = [subprocess.TimeoutExpired("launchctl", 10), RuntimeError("Cannot determine launchd state")]
    with (
        patch.object(module, "launchd", side_effect=[*unknown, (True, True)]) as state,
        patch.object(module.time, "sleep"),
    ):
        module.verify(cfg)
    assert state.call_count == 3


def test_failed_unload_preserves_old_plist_and_never_bootstraps(converged_host: Any) -> None:
    module, _brew, run = converged_host
    cfg = OllamaConfig(brew_user="owner").model_dump(mode="json")
    cfg["resolved_binary"] = "/installed/ollama"
    module.plist_current.return_value = False
    with (
        patch.object(module, "unload", side_effect=RuntimeError("owned unload fault")),
        patch.object(module, "publish_plist") as publish,
        pytest.raises(RuntimeError, match="owned unload fault"),
    ):
        module.apply(cfg)
    publish.assert_not_called()
    run.assert_not_called()


def test_incomplete_managed_user_gets_missing_uid_and_keeps_existing_ids() -> None:
    module = host_script()
    cfg = OllamaConfig(user="fixture", group="fixture", brew_user="owner").model_dump(mode="json")
    user = {"NFSHomeDirectory": cfg["site_path"], "PrimaryGroupID": "550", "IsHidden": "1"}
    group = {"PrimaryGroupID": "550"}
    with (
        patch.object(module, "record", side_effect=lambda kind, name: user if kind == "Users" else group),
        patch.object(module, "next_id", return_value=443),
        patch.object(module, "hidden_users", return_value=[]),
        patch.object(module, "run") as run,
    ):
        assert not module.identity_current(cfg)
        assert not module.directories(cfg)
        module.ensure_identity(cfg)
    calls = [call.args[0] for call in run.call_args_list]
    assert calls == [
        [
            "/usr/bin/defaults",
            "write",
            "/Library/Preferences/com.apple.loginwindow.plist",
            "HiddenUsersList",
            "-array-add",
            "fixture",
        ],
        ["/usr/bin/dscl", ".", "-create", "/Users/fixture", "UniqueID", "443"],
    ]


def test_missing_package_installs_without_upgrade(converged_host: Any) -> None:
    module, brew, _run = converged_host
    cfg = OllamaConfig(brew_user="owner").model_dump(mode="json")
    cfg["resolved_binary"] = "/installed/ollama"
    module.installed.return_value = False
    module.apply(cfg)
    brew.assert_called_once_with(cfg, "install", "ollama")


def test_darwin_and_brew_owner_fail_before_commands() -> None:
    module = host_script()
    with patch.object(module.platform, "system", return_value="Linux"), patch.object(module, "run") as run:
        with pytest.raises(RuntimeError, match="Darwin"):
            module.prepare(OllamaConfig().model_dump(mode="json"))
        run.assert_not_called()


def test_existing_hidden_account_preserves_legacy_loginwindow_preferences() -> None:
    module = host_script()
    cfg = OllamaConfig(user="vibe", group="vibe", site_path=Path("/opt/llm")).model_dump(mode="json")
    records = {
        "Users": {"UniqueID": "442", "PrimaryGroupID": "501", "NFSHomeDirectory": "/opt/llm", "IsHidden": "1"},
        "Groups": {"PrimaryGroupID": "501"},
    }
    with (
        patch.object(module, "record", side_effect=lambda kind, name: records[kind]),
        patch.object(module, "hidden_users", side_effect=AssertionError("existing preference must be untouched")),
        patch.object(module, "run") as run,
    ):
        assert module.identity_current(cfg)
        module.ensure_identity(cfg)
        run.assert_not_called()


def test_brew_owner_switch_uses_existing_owner_home_not_root_ssh_cwd() -> None:
    module = host_script()
    cfg = OllamaConfig(brew_user="owner", brew_bin=Path("/custom/bin/brew")).model_dump(mode="json")
    with (
        patch.object(module.pwd, "getpwnam", return_value=SimpleNamespace(pw_dir="/Users/owner")),
        patch.object(module, "run") as run,
    ):
        module.brew(cfg, "list", "--versions", "ollama")
    assert run.call_args.kwargs == {"check": True, "cwd": "/Users/owner"}
    args = run.call_args.args[0]
    assert args[:6] == ["/usr/bin/sudo", "-H", "-u", "owner", "--", "/usr/bin/env"]
    assert args[-4:] == ["/custom/bin/brew", "list", "--versions", "ollama"]


def test_reused_foreign_pid_is_not_killed(converged_host: Any) -> None:
    module, _brew, run = converged_host
    cfg = OllamaConfig(brew_user="owner").model_dump(mode="json")
    cfg["resolved_binary"] = "/installed/ollama"
    module.foreign_processes.return_value = [(123, "owner old-start /path/ollama serve")]
    run.return_value = SimpleNamespace(returncode=0, stdout="owner new-start unrelated-process")
    with patch.object(module.os, "kill") as kill:
        module.apply(cfg)
    kill.assert_not_called()


def test_no_activity_heuristics_or_model_store_enumeration() -> None:
    module = host_script()
    source = Path(module.__file__).read_text()
    for forbidden in ("/api/ps", "/api/pull", "/api/generate", "rglob", "walk(", "chown -R", "brew upgrade"):
        assert forbidden not in source


def test_adoption_reowns_only_old_uid_entries_without_following_symlinks(tmp_path: Path) -> None:
    module = host_script()
    site, outside = tmp_path / "site", tmp_path / "outside"
    (site / "models" / "blobs").mkdir(parents=True)
    (site / "models" / "blobs" / "sha256-x").write_bytes(b"model")
    outside.mkdir()
    (outside / "foreign.bin").write_bytes(b"not ours")
    (site / "link").symlink_to(outside)
    cfg = OllamaConfig(
        site_path=site, models_dir=site / "models", log_dir=site / "logs", adopt_from_uid=os.getuid()
    ).model_dump(mode="json")
    records = {"Users": {"UniqueID": "4242"}, "Groups": {"PrimaryGroupID": "4243"}}
    ps = subprocess.CompletedProcess([], 0, "0\n1\n", "")
    with (
        patch.object(module, "record", side_effect=lambda kind, name: records[kind]),
        patch.object(module, "run", return_value=ps),
        patch.object(module.os, "fchown") as fchown,
        patch.object(module.os, "chown") as chown,
    ):
        assert module.adopt_pending(cfg)
        changed_paths = module.adopt(cfg)
    calls = [Path(path) for path in changed_paths]
    # models_dir lies inside site_path (the default layout): every entry is changed exactly once.
    assert len(calls) == len(set(calls))
    assert set(calls) == {
        site,
        site / "models",
        site / "models" / "blobs",
        site / "models" / "blobs" / "sha256-x",
    }
    # Everything through its open descriptor; symlinks are skipped, their targets never touched.
    assert fchown.call_count == 4
    assert {call.args[1:] for call in fchown.call_args_list} == {(4242, 4243)}
    chown.assert_not_called()


def test_adoption_refuses_while_the_service_user_keeps_the_old_uid(tmp_path: Path) -> None:
    module = host_script()
    cfg = OllamaConfig(site_path=tmp_path, models_dir=tmp_path, log_dir=tmp_path, adopt_from_uid=442).model_dump(
        mode="json"
    )
    records = {"Users": {"UniqueID": "442"}, "Groups": {"PrimaryGroupID": "443"}}
    with patch.object(module, "record", side_effect=lambda kind, name: records[kind]), pytest.raises(RuntimeError):
        module.adopt(cfg)


def test_without_adoption_the_model_store_is_never_listed(tmp_path: Path) -> None:
    module = host_script()
    cfg = OllamaConfig(site_path=tmp_path, models_dir=tmp_path, log_dir=tmp_path).model_dump(mode="json")
    with patch.object(module.os, "scandir", side_effect=AssertionError("listed")):
        assert not module.adopt_pending(cfg)


def test_adoption_runs_after_unload_and_before_the_new_plist(converged_host: Any) -> None:
    module, _brew, _run = converged_host
    cfg = OllamaConfig(brew_user="owner", user="ollama", adopt_from_uid=442).model_dump(mode="json")
    cfg["resolved_binary"] = "/installed/ollama"
    order: list[str] = []
    module.plist_current.return_value = False
    with (
        patch.object(module, "adopt_pending", return_value=True),
        patch.object(module, "adoption_target", return_value=(443, 443)),
        patch.object(module, "unload", side_effect=lambda c: order.append("unload")),
        patch.object(module, "adopt", side_effect=lambda c: order.append("adopt")),
        patch.object(module, "publish_plist", side_effect=lambda c: order.append("publish")),
    ):
        module.directories.side_effect = lambda c, apply=False: order.append("directories")
        module.apply(cfg)
    assert order == ["unload", "adopt", "directories", "publish"]


def test_pending_adoption_unloads_even_with_an_unchanged_plist(converged_host: Any) -> None:
    # A renumbered account keeps its plist: the job must still stop before the store changes owner.
    module, _brew, _run = converged_host
    cfg = OllamaConfig(brew_user="owner", user="ollama", adopt_from_uid=442).model_dump(mode="json")
    cfg["resolved_binary"] = "/installed/ollama"
    order: list[str] = []
    module.plist_current.return_value = True
    with (
        patch.object(module, "adopt_pending", return_value=True),
        patch.object(module, "adoption_target", return_value=(443, 443)),
        patch.object(module, "unload", side_effect=lambda c: order.append("unload")),
        patch.object(module, "adopt", side_effect=lambda c: order.append("adopt")),
        patch.object(module, "publish_plist", side_effect=lambda c: order.append("publish")),
    ):
        module.directories.side_effect = lambda c, apply=False: order.append("directories")
        module.apply(cfg)
    assert order == ["unload", "adopt", "directories"]


def test_adoption_refuses_while_a_process_of_the_old_uid_runs(tmp_path: Path) -> None:
    module = host_script()
    cfg = OllamaConfig(site_path=tmp_path, models_dir=tmp_path, log_dir=tmp_path, adopt_from_uid=442).model_dump(
        mode="json"
    )
    records = {"Users": {"UniqueID": "443"}, "Groups": {"PrimaryGroupID": "443"}}
    ps = subprocess.CompletedProcess([], 0, "0\n442\n", "")
    with (
        patch.object(module, "record", side_effect=lambda kind, name: records[kind]),
        patch.object(module, "run", return_value=ps),
        patch.object(module.os, "fchown") as fchown,
        patch.object(module.os, "chown") as chown,
        pytest.raises(RuntimeError, match="still run"),
    ):
        module.adopt(cfg)
    fchown.assert_not_called()
    chown.assert_not_called()


@pytest.mark.parametrize("changes", [{"manage_user": False}, {"uid": 442}])
def test_adoption_needs_a_managed_new_uid(changes: dict[str, Any]) -> None:
    with pytest.raises(ConfigValidationError):
        OllamaConfig(adopt_from_uid=442, **changes)


def test_adoption_refuses_a_root_that_runs_through_a_symlink(tmp_path: Path) -> None:
    module = host_script()
    real = tmp_path / "real"
    (real / "models").mkdir(parents=True)
    (tmp_path / "alias").symlink_to(real)
    site = tmp_path / "alias"
    cfg = OllamaConfig(
        site_path=site, models_dir=site / "models", log_dir=site / "logs", adopt_from_uid=4242
    ).model_dump(mode="json")
    with pytest.raises(RuntimeError, match="symlink root does not control"):
        module.adopt_pending(cfg)


def test_apply_refuses_the_old_uid_even_without_entries_to_adopt(converged_host: Any) -> None:
    module, _brew, _run = converged_host
    cfg = OllamaConfig(brew_user="owner", user="ollama", adopt_from_uid=442).model_dump(mode="json")
    cfg["resolved_binary"] = "/installed/ollama"
    records = {"Users": {"UniqueID": "442"}, "Groups": {"PrimaryGroupID": "443"}}
    with (
        patch.object(module, "record", side_effect=lambda kind, name: records[kind]),
        patch.object(module, "adopt_pending", return_value=False),
        pytest.raises(RuntimeError, match="still has the UID"),
    ):
        module.apply(cfg)


def test_adoption_preflights_every_root_before_reporting_pending(tmp_path: Path) -> None:
    module = host_script()
    site = tmp_path / "site"
    site.mkdir()
    (site / "model").write_bytes(b"x")
    (tmp_path / "real-logs").mkdir()
    (tmp_path / "logs").symlink_to(tmp_path / "real-logs")
    cfg = OllamaConfig(
        site_path=site, models_dir=site, log_dir=tmp_path / "logs", adopt_from_uid=os.getuid()
    ).model_dump(mode="json")
    # The first root alone has old-UID entries; the symlinked last root still stops it up front.
    with pytest.raises(RuntimeError, match="symlink root does not control"):
        module.adopt_pending(cfg)


def test_adoption_keeps_descriptors_bounded_by_depth(tmp_path: Path) -> None:
    module = host_script()
    site = tmp_path / "site"
    for index in range(300):
        (site / f"d{index}").mkdir(parents=True)
    cfg = OllamaConfig(site_path=site, models_dir=site, log_dir=site, adopt_from_uid=os.getuid()).model_dump(
        mode="json"
    )
    opened: list[int] = []
    real_open = os.open

    def counting_open(*args: Any, **kwargs: Any) -> int:
        fd = real_open(*args, **kwargs)
        opened.append(fd)
        return fd

    with patch.object(module.os, "open", side_effect=counting_open):
        assert len(list(module._adopt_entries(cfg))) == 301
    # Siblings are opened one after the other: descriptor numbers are reused.
    assert len(set(opened)) < 20


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS /var symlink")
def test_adoption_roots_may_pass_root_owned_system_symlinks() -> None:
    module = host_script()
    fd = module._open_root("/var/log")
    try:
        assert os.path.samestat(os.fstat(fd), os.stat("/private/var/log"))
    finally:
        os.close(fd)
