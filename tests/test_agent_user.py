"""The macOS agent account: config rules, plan shape and host-script safety."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import pwd
import stat
import subprocess
import sys
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import Any
from unittest.mock import patch

import pydantic
import pytest

from ops_deploy.services.agent_user import AgentUserConfig, deploy_agent_user
from ops_deploy.services.agent_user.deploy import payload, seed_files
from ops_deploy.testing import run_deploy_fake

ME = pwd.getpwuid(os.getuid()).pw_name
ROOT = Path(__file__).resolve().parents[1]
FILES = ROOT / "src/ops_deploy/services/agent_user/files"


def load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"agent_user_{name}_test", FILES / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def config(**changes: Any) -> AgentUserConfig:
    values: dict[str, Any] = {
        "uid": 600,
        "gid": 600,
        "owner": "owner",
        "owner_home": "/Users/owner",
        "owner_private_paths": ("/Users/owner", "/Users/owner/.happy"),
        "probe_paths": ("/Users/owner/.ssh/config",),
        "git_name": "Agent Owner",
        "git_email": "owner@example.org",
        "replace_uid": 442,
    }
    values.update(changes)
    return AgentUserConfig(**values)


def host_cfg(**changes: Any) -> dict[str, Any]:
    return payload(config(**changes))


def test_defaults_derive_home_and_path() -> None:
    cfg = config()
    assert str(cfg.home) == "/Users/vibe"
    assert cfg.path is not None
    assert cfg.path.startswith("/Users/vibe/.local/bin:")


@pytest.mark.parametrize(
    "changes",
    [
        {"uid": 442},
        {"user": "owner"},
        {"owner_private_paths": ("/Users/owner/.happy",)},
        {"owner_private_paths": ("/Users/owner", "/etc")},
        {"probe_paths": ("/etc/passwd",)},
        {"home": "/Users/owner/vibe"},
        {"legacy_home_archive": "/Users/vibe/old"},
        {"replace_uid": 600},
        {"orphaned_paths": ("/opt",)},
        {"orphaned_paths": ("/Users/owner/old",)},
        {"orphaned_paths": ("/Users/vibe",)},
        {"orphaned_paths": ("/usr/local",)},
        {"orphaned_paths": ("opt/llm",)},
        {"orphaned_paths": ("/USERS/Owner/old",)},
        {"orphaned_paths": ("/opt/Cafe\u0301", "/opt/caf\u00e9")},
        {"orphaned_paths": ("/opt/llm", "/opt/llm/models")},
        {"check_dir": "/opt/caf\u00e9/check", "orphaned_paths": ("/opt/Cafe\u0301",)},
    ],
)
def test_invalid_config_rejected(changes: dict[str, Any]) -> None:
    with pytest.raises(pydantic.ValidationError):
        config(**changes)


def test_seeds_quote_identity_and_keep_codex_login_in_a_file() -> None:
    seeds = seed_files(config(git_name='A "quoted" name'))
    assert 'name = "A \\"quoted\\" name"' in seeds[".gitconfig"]
    assert 'cli_auth_credentials_store = "file"' in seeds[".codex/config.toml"]
    assert "umask 077" in seeds[".zshrc"]


def test_converged_host_only_verifies() -> None:
    run = run_deploy_fake(deploy_agent_user, config(), responses={" status ": ["current"]})
    assert run.succeeded
    assert run.mutating_changed_ops == []
    assert len(run.executed_commands) == 1
    assert " verify " in run.executed_commands[0]


def test_drift_applies_then_verifies_and_a_failed_apply_stops() -> None:
    run = run_deploy_fake(deploy_agent_user, config(), responses={" status ": ["changed"]})
    assert run.succeeded
    assert [" apply " in c for c in run.executed_commands] == [True, False]
    failed = run_deploy_fake(
        deploy_agent_user,
        config(),
        responses={" status ": ["changed"], " apply ": {"success": False, "stderr": "fixture"}},
    )
    assert not failed.succeeded
    assert not any(" verify " in c for c in failed.executed_commands)


def test_disabled_has_no_operations() -> None:
    run = run_deploy_fake(deploy_agent_user, config(enabled=False))
    assert run.succeeded
    assert run.ops == []


def records(user: dict[str, list[str]] | None, groups: dict[str, dict[str, list[str]]] | None = None) -> Any:
    def read(kind: str, name: str) -> Any:
        if kind == "Users":
            return user
        return (groups or {}).get(name, {"PrimaryGroupID": ["600"]})

    return read


@pytest.mark.parametrize("replace", [None, 443])
def test_unexpected_uid_is_never_renumbered(replace: int | None) -> None:
    module = load("agent_user_host")
    cfg = host_cfg(replace_uid=replace)
    with (
        patch.object(module, "record", side_effect=records({"UniqueID": ["442"]})),
        patch.object(module, "ids_in_use", return_value={}),
        patch.object(module, "run") as run,
        pytest.raises(RuntimeError, match="unexpected UID"),
    ):
        module.ensure_user(cfg)
    run.assert_not_called()


def test_renumbering_waits_for_processes_of_the_old_uid() -> None:
    module = load("agent_user_host")
    with (
        patch.object(module, "record", side_effect=records({"UniqueID": ["442"]})),
        patch.object(module, "ids_in_use", return_value={}),
        patch.object(module, "processes_of", return_value=["442"]),
        patch.object(module, "run") as run,
        pytest.raises(RuntimeError, match="processes still run"),
    ):
        module.ensure_user(host_cfg())
    run.assert_not_called()


def test_renumbered_predecessor_loses_password_and_forbidden_groups() -> None:
    module = load("agent_user_host")
    user = {"UniqueID": ["442"], "AuthenticationAuthority": [";ShadowHash;"], "IsHidden": ["1"]}
    groups = {"com.apple.access_ssh": {"GroupMembership": ["vibe"]}, "admin": {"GroupMembership": ["root"]}}
    with (
        patch.object(module, "record", side_effect=records(user, groups)),
        patch.object(module, "ids_in_use", return_value={442: ["vibe"]}),
        patch.object(module, "processes_of", return_value=[]),
        patch.object(module, "hidden_users", return_value=["vibe"]),
        patch.object(module, "run") as run,
    ):
        module.ensure_user(host_cfg())
    calls = [call.args[0] for call in run.call_args_list]
    assert ["/usr/bin/dscl", ".", "-create", "/Users/vibe", "UniqueID", "600"] in calls
    assert ["/usr/bin/dscl", ".", "-create", "/Users/vibe", "Password", "*"] in calls
    assert ["/usr/bin/dscl", ".", "-delete", "/Users/vibe", "AuthenticationAuthority"] in calls
    assert ["/usr/sbin/dseditgroup", "-o", "edit", "-d", "vibe", "-t", "user", "com.apple.access_ssh"] in calls
    assert not any("admin" in call for call in calls)


def test_uid_of_another_account_is_refused() -> None:
    module = load("agent_user_host")
    with (
        patch.object(module, "ids_in_use", return_value={600: ["someone"]}),
        pytest.raises(RuntimeError, match="another user"),
    ):
        module.ensure_user(host_cfg())


def test_foreign_home_is_moved_aside_root_only(tmp_path: Path) -> None:
    module = load("agent_user_host")
    home, archive = tmp_path / "vibe", tmp_path / "vibe-legacy"
    (home / ".codex").mkdir(parents=True)
    cfg = host_cfg(home=str(home), legacy_home_archive=str(archive), uid=os.getuid() + 1 if os.getuid() >= 501 else 601)
    with (
        patch.object(module, "run"),
        patch.object(module, "root_parent") as root_parent,
        patch.object(module.os, "chown") as chown,
    ):
        module.archive_home(cfg)
    root_parent.assert_called_once_with(cfg["legacy_home_archive"])
    chown.assert_called_once_with(str(home), 0, 0)
    assert not home.exists()
    assert (archive / ".codex").is_dir()
    assert stat.S_IMODE(archive.stat().st_mode) == 0o700


def test_foreign_home_without_archive_is_refused(tmp_path: Path) -> None:
    module = load("agent_user_host")
    (tmp_path / "vibe").mkdir()
    cfg = host_cfg(home=str(tmp_path / "vibe"), uid=os.getuid() + 1 if os.getuid() >= 501 else 601)
    with pytest.raises(RuntimeError, match="legacy_home_archive"):
        module.archive_home(cfg)


def test_seed_files_never_replace_or_follow_existing_entries(tmp_path: Path) -> None:
    module = load("agent_user_host")
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    (home / ".zshrc").write_text("mine\n")
    target = tmp_path / "elsewhere"
    (home / ".gitconfig").symlink_to(target)
    cfg = host_cfg(home=str(home))
    cfg["uid"], cfg["gid"] = os.getuid(), os.getgid()

    def as_account(cfg: dict[str, Any], code: str, data: str) -> None:
        # The real step runs this code through sudo -u <account>; here as the test user.
        subprocess.run([sys.executable, "-I", "-c", code], input=data, text=True, env={"HOME": cfg["home"]}, check=True)

    with patch.object(module, "as_account", side_effect=as_account), patch.object(module, "root_parent"):
        module.ensure_home(cfg)
    assert (home / ".zshrc").read_text() == "mine\n"
    assert not target.exists()
    assert (home / ".codex/config.toml").read_text() == cfg["seeds"][".codex/config.toml"]
    assert stat.S_IMODE((home / ".codex/config.toml").stat().st_mode) == 0o600
    assert all(stat.S_IMODE((home / d).stat().st_mode) == 0o700 for d in ("projects", "workspaces", ".local/bin"))
    assert module.home_current(cfg)


def test_files_below_the_home_are_made_by_the_account_not_by_root() -> None:
    module = load("agent_user_host")
    cfg = host_cfg()
    with patch.object(module.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
        module.as_account(cfg, module.AGENT_SEED, "{}")
    argv = run.call_args.args[0]
    assert argv[:4] == ["/usr/bin/sudo", "-n", "-u", cfg["user"]]
    assert "HOME=" + cfg["home"] in argv


def test_owner_path_through_a_symlinked_directory_is_refused(tmp_path: Path) -> None:
    module = load("agent_user_host")
    real = tmp_path / "real"
    real.mkdir()
    (real / "key").write_text("x")
    (tmp_path / "alias").symlink_to(real)
    with pytest.raises(RuntimeError, match="runs through the symlink"):
        module.private_changes({"owner": ME, "owner_private_paths": [str(tmp_path / "alias" / "key")]})


def test_membership_by_generated_uid_counts_and_ps_failure_refuses() -> None:
    module = load("agent_user_host")
    records = {
        ("Users", "vibe"): {"GeneratedUID": ["GUID-1"]},
        ("Groups", "admin"): {"GroupMembers": ["GUID-1"]},
    }
    with patch.object(module, "record", side_effect=lambda kind, name: records.get((kind, name))):
        assert module.memberships({"user": "vibe", "forbidden_groups": ["staff", "admin"]}) == ["admin"]
    failed = subprocess.CompletedProcess([], 1, "", "ps: error")
    with patch.object(module, "run", return_value=failed), pytest.raises(RuntimeError, match="cannot list processes"):
        module.processes_of(442)


def test_owner_paths_only_lose_group_and_other_bits(tmp_path: Path) -> None:
    module = load("agent_user_host")
    folder, secret, missing, link = tmp_path / "home", tmp_path / "key", tmp_path / "none", tmp_path / "link"
    folder.mkdir(mode=0o750)
    folder.chmod(0o750)
    secret.write_text("x")
    secret.chmod(0o644)
    outside = tmp_path / "outside"
    outside.write_text("y")
    outside.chmod(0o644)
    link.symlink_to(outside)
    cfg = {"owner": ME, "owner_private_paths": [str(folder), str(secret), str(missing), str(link)]}
    assert {path for path, _ in module.private_changes(cfg)} == {str(folder), str(secret)}
    module.tighten_private(cfg)
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert stat.S_IMODE(secret.stat().st_mode) == 0o600
    assert stat.S_IMODE(outside.stat().st_mode) == 0o644
    assert module.private_changes(cfg) == []


def test_verify_runs_the_check_as_the_agent_in_its_launchd_context() -> None:
    module = load("agent_user_host")
    cfg = host_cfg()
    no_sudo = subprocess.CompletedProcess([], 1, "User vibe is not allowed to run sudo on studio.\n", "")
    passed = subprocess.CompletedProcess([], 0, "RESULT PASS\n", "")
    trusted = patch.object(module, "root_parent"), patch.object(module, "check_current", return_value=True)
    own_group = patch.object(module, "record", return_value={"PrimaryGroupID": ["600"]})
    no_stale = patch.object(module, "stale_processes", return_value=[])
    with (
        trusted[0],
        trusted[1],
        own_group,
        no_stale,
        patch.object(module, "run", side_effect=[no_sudo, passed]) as run,
    ):
        module.verify(cfg)
    assert run.call_args_list[0].args[0] == ["/usr/bin/sudo", "-n", "-l", "-U", "vibe"]
    args = run.call_args.args[0]
    assert args[:3] == ["/bin/launchctl", "asuser", "600"]
    assert args[3:7] == ["/usr/bin/sudo", "-n", "-u", "vibe"]
    assert "-i" in args
    assert "/usr/local/libexec/agent-user/isolation-check" in args
    with (
        patch.object(module, "root_parent"),
        patch.object(module, "check_current", return_value=True),
        patch.object(module, "record", return_value={"PrimaryGroupID": ["600"]}),
        patch.object(module, "stale_processes", return_value=[]),
        patch.object(module, "run", side_effect=[no_sudo, subprocess.CompletedProcess([], 1, "FAIL x\n", "")]),
        pytest.raises(RuntimeError, match="isolation check failed"),
    ):
        module.verify(cfg)
    granted = subprocess.CompletedProcess(
        [], 0, "User vibe may run the following commands:\n    (root) NOPASSWD: /x\n", ""
    )
    with (
        patch.object(module, "root_parent"),
        patch.object(module, "check_current", return_value=True),
        patch.object(module, "run", side_effect=[granted]),
        pytest.raises(RuntimeError, match="sudoers grants vibe commands"),
    ):
        module.verify(cfg)
    with (
        patch.object(module, "root_parent"),
        patch.object(module, "check_current", return_value=False),
        patch.object(module, "run") as never,
        pytest.raises(RuntimeError, match="not the deployed root-owned script"),
    ):
        module.verify(cfg)
    never.assert_not_called()


def test_owner_path_through_a_third_accounts_directory_is_refused(tmp_path: Path) -> None:
    module = load("agent_user_host")
    (tmp_path / "key").write_text("x")
    real_lstat = os.lstat

    def lstat(path: str) -> os.stat_result:
        info = real_lstat(path)
        if path == str(tmp_path):
            return os.stat_result((info.st_mode, 0, 0, 0, 4242, 0, 0, 0, 0, 0))
        return info

    with patch.object(module.os, "lstat", side_effect=lstat), pytest.raises(RuntimeError, match="of UID 4242"):
        module.private_changes({"owner": ME, "owner_private_paths": [str(tmp_path / "key")]})


def test_root_parent_ends_at_a_double_slash_root() -> None:
    module = load("agent_user_host")
    module.root_parent("//usr/bin/anything")


def test_isolation_check_reports_readable_owner_files(tmp_path: Path) -> None:
    import grp

    own_group = grp.getgrgid(os.getgid()).gr_name
    owner_home = tmp_path / "owner"
    owner_home.mkdir()
    (owner_home / "secret").write_text("never printed")
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "inner").write_text("x")
    locked.chmod(0)
    try:
        check = {
            "user": "nobody-here",
            "owner": "nobody-here",
            "owner_home": str(owner_home),
            "probe_paths": [str(owner_home / "secret"), str(locked / "inner")],
            "keychain_services": [],
            "write_probe_dir": str(tmp_path),
            # The test's own primary group stands in for staff (compared by GID).
            "forbidden_groups": [own_group, "no-such-group"],
        }
        encoded = base64.b64encode(json.dumps(check).encode()).decode()
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(FILES / "isolation_check.py"), encoded],
            capture_output=True,
            text=True,
            timeout=120,
        )
    finally:
        locked.chmod(0o700)
    assert result.returncode == 1
    assert f"FAIL cannot read {owner_home / 'secret'}: allowed" in result.stdout
    assert f"PASS cannot read {locked / 'inner'}: permission denied" in result.stdout
    assert f"FAIL not in {own_group}, no-such-group: {own_group} ({os.getgid()})" in result.stdout
    assert "never printed" not in result.stdout
    assert not any(name.startswith(".agent-user-write-probe") for name in os.listdir(owner_home))


def test_renumbering_with_live_processes_refuses_before_any_change() -> None:
    module = load("agent_user_host")
    cfg = host_cfg()
    cfg["replace_uid"] = 442
    with (
        patch.object(module, "record", return_value={"UniqueID": ["442"]}),
        patch.object(module, "processes_of", return_value=["442"]),
        patch.object(module, "ensure_group") as ensure_group,
        pytest.raises(RuntimeError, match="processes still run"),
    ):
        module.apply(cfg)
    ensure_group.assert_not_called()


def test_root_operations_need_root_owned_parents(tmp_path: Path) -> None:
    module = load("agent_user_host")
    module.root_parent("/usr/bin/anything")
    with pytest.raises(RuntimeError, match="root-owned"):
        module.root_parent(str(tmp_path / "home"))
    cfg = host_cfg(home=str(tmp_path / "home"))
    with patch.object(module, "make_dir") as make_dir, pytest.raises(RuntimeError, match="root-owned"):
        module.ensure_home(cfg)
    make_dir.assert_not_called()


def test_owner_path_below_a_missing_directory_is_skipped(tmp_path: Path) -> None:
    module = load("agent_user_host")
    cfg = {"owner": ME, "owner_private_paths": [str(tmp_path / "absent" / ".env")]}
    assert module.private_changes(cfg) == []


def test_owner_path_through_a_group_writable_directory_is_refused(tmp_path: Path) -> None:
    module = load("agent_user_host")
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o775)
    (shared / "key").write_text("x")
    with pytest.raises(RuntimeError, match="writable by others"):
        module.private_changes({"owner": ME, "owner_private_paths": [str(shared / "key")]})


def test_double_slash_paths_are_refused() -> None:
    with pytest.raises(pydantic.ValidationError):
        config(home="//Users/owner")


def test_orphaned_path_outside_the_homes_is_accepted() -> None:
    assert config(orphaned_paths=("/opt/llm",)).orphaned_paths == (PurePosixPath("/opt/llm"),)


def test_orphaned_tree_of_a_deleted_account_is_removed(tmp_path: Path) -> None:
    module = load("agent_user_host")
    orphan = tmp_path / "llm"
    (orphan / "Library/Preferences").mkdir(parents=True)
    (orphan / ".ollama").mkdir()
    (orphan / ".ollama/id").write_text("x")
    os.symlink("/etc/passwd", orphan / "link")
    cfg = {"orphaned_paths": [str(orphan), str(tmp_path / "absent" / "below")]}
    assert not module.orphans_current(cfg)
    with (
        patch.object(module, "_has_account", return_value=False),
        patch.object(module, "root_parent") as root_parent,
    ):
        module.remove_orphans(cfg)
    # The missing path (even with a missing parent) is skipped before any check.
    root_parent.assert_called_once_with(str(orphan))
    assert not orphan.exists()
    assert Path("/etc/passwd").exists()
    assert module.orphans_current(cfg)


def test_orphaned_tree_with_an_existing_accounts_file_is_refused(tmp_path: Path) -> None:
    module = load("agent_user_host")
    orphan = tmp_path / "llm"
    orphan.mkdir()
    (orphan / "kept").write_text("x")
    # The test's own files belong to an existing account (the runner's).
    assert module.foreign_entries(str(orphan)) == [str(orphan), str(orphan / "kept")]
    with patch.object(module, "root_parent"), pytest.raises(RuntimeError, match="existing accounts"):
        module.remove_orphans({"orphaned_paths": [str(orphan)]})
    assert (orphan / "kept").exists()


def test_orphaned_path_that_is_a_symlink_or_file_is_refused(tmp_path: Path) -> None:
    module = load("agent_user_host")
    target = tmp_path / "target"
    target.mkdir()
    os.symlink(target, tmp_path / "link")
    (tmp_path / "file").write_text("x")
    for name in ("link", "file"):
        with pytest.raises(RuntimeError, match="not a real directory"):
            module.foreign_entries(str(tmp_path / name))
    assert target.exists()


def test_orphaned_paths_need_root_owned_parents(tmp_path: Path) -> None:
    module = load("agent_user_host")
    orphan = tmp_path / "llm"
    orphan.mkdir()
    with pytest.raises(RuntimeError, match="root-owned"):
        module.remove_orphans({"orphaned_paths": [str(orphan)]})
    assert orphan.exists()


def test_no_orphaned_path_is_deleted_while_another_one_is_refused(tmp_path: Path) -> None:
    module = load("agent_user_host")
    first, second = tmp_path / "first", tmp_path / "second"
    (first / "a").mkdir(parents=True)
    (second / "b").mkdir(parents=True)
    owned = os.lstat(second / "b").st_uid
    with (
        patch.object(module, "_has_account", side_effect=lambda uid, known: False),
        patch.object(module, "foreign_entries", side_effect=[[], [str(second / "b")]]),
        patch.object(module, "root_parent"),
        patch.object(module, "run") as run,
        pytest.raises(RuntimeError, match="existing accounts"),
    ):
        module.remove_orphans({"orphaned_paths": [str(first), str(second)]})
    run.assert_not_called()
    assert (first / "a").is_dir()
    assert os.lstat(second / "b").st_uid == owned


def test_entry_of_an_existing_account_found_during_deletion_is_kept(tmp_path: Path) -> None:
    module = load("agent_user_host")
    orphan = tmp_path / "llm"
    orphan.mkdir()
    (orphan / "late").write_text("x")
    fd = os.open(orphan, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(RuntimeError, match="changed during the cleanup"):
            module._delete_below(fd, os.lstat(tmp_path).st_dev, str(orphan))
    finally:
        os.close(fd)
    assert (orphan / "late").exists()


def test_orphaned_path_on_another_file_system_is_foreign(tmp_path: Path) -> None:
    module = load("agent_user_host")
    orphan = tmp_path / "llm"
    orphan.mkdir()
    real = os.lstat

    def lstat(path: Any) -> Any:
        info = real(path)
        if str(path) == str(tmp_path):
            return os.stat_result((*info[:2], info.st_dev + 1, *info[3:]))
        return info

    with patch.object(module, "_has_account", return_value=False), patch.object(module.os, "lstat", side_effect=lstat):
        assert module.foreign_entries(str(orphan)) == [str(orphan)]


def test_top_that_gained_an_account_after_the_check_is_kept(tmp_path: Path) -> None:
    module = load("agent_user_host")
    orphan = tmp_path / "llm"
    orphan.mkdir()
    lookups = iter([False, True])  # orphaned in the check, an account by deletion time
    with (
        patch.object(module, "_has_account", side_effect=lambda uid, known: next(lookups)),
        patch.object(module, "root_parent"),
        pytest.raises(RuntimeError, match="changed during the cleanup"),
    ):
        module.remove_orphans({"orphaned_paths": [str(orphan)]})
    assert orphan.is_dir()


def test_verify_fails_on_the_staff_primary_group_or_processes_that_still_hold_it() -> None:
    module = load("agent_user_host")
    no_sudo = subprocess.CompletedProcess([], 1, "User vibe is not allowed to run sudo on studio.\n", "")
    cases: tuple[tuple[str, list[Any], str], ...] = (
        ("20", [], "primary group of vibe is 20"),
        ("600", [(954, (1, 0))], r"still hold.*: 954"),
    )
    for primary, stale, message in cases:
        with (
            patch.object(module, "root_parent"),
            patch.object(module, "check_current", return_value=True),
            patch.object(module, "record", return_value={"PrimaryGroupID": [primary]}),
            patch.object(module, "stale_processes", return_value=stale),
            patch.object(module, "run", side_effect=[no_sudo]) as run,
            pytest.raises(RuntimeError, match=message),
        ):
            module.verify(host_cfg())
        assert run.call_count == 1  # the isolation check never ran


def test_staff_primary_group_is_drift_and_apply_restores_the_own_group() -> None:
    module = load("agent_user_host")
    user = {
        "UniqueID": ["600"],
        "PrimaryGroupID": ["20"],  # what a macOS update's migration left
        "NFSHomeDirectory": ["/Users/vibe"],
        "UserShell": ["/bin/zsh"],
        "RealName": ["Coding agents"],
        "IsHidden": ["1"],
        "Password": ["*"],
    }
    with (
        patch.object(module, "record", side_effect=records(user)),
        patch.object(module, "hidden_users", return_value=["vibe"]),
    ):
        assert module.user_current(host_cfg()) is False
    with (
        patch.object(module, "record", side_effect=records(user)),
        patch.object(module, "ids_in_use", return_value={600: ["vibe"]}),
        patch.object(module, "hidden_users", return_value=["vibe"]),
        patch.object(module, "run") as run,
    ):
        module.ensure_user(host_cfg())
    calls = [call.args[0] for call in run.call_args_list]
    assert calls == [["/usr/bin/dscl", ".", "-create", "/Users/vibe", "PrimaryGroupID", "600"]]


def test_processes_holding_a_forbidden_group_are_stale() -> None:
    module = load("agent_user_host")
    creds = {
        10: ({600}, {600, 12, 20}, (7, 1)),
        11: ({600}, {600, 12}, (7, 2)),
        12: None,
        13: ({501}, {20}, (7, 3)),
        14: ({0, 600}, {600, 20}, (7, 4)),  # a setuid program vibe started keeps its real UID
    }
    with (
        patch.object(module, "pids_of", return_value=[10, 11, 12, 13, 14]),
        patch.object(module, "credentials", side_effect=creds.get),
        patch.object(module, "forbidden_gids", return_value={20, 80}),
    ):
        assert module.stale_processes(host_cfg()) == [(10, (7, 1)), (14, (7, 4))]
    listing = subprocess.CompletedProcess([], 0, "  954   600   600\n  955   501   501\n 1069     0   600\n", "")
    with patch.object(module, "run", return_value=listing):
        assert module.pids_of(600) == [954, 1069]
    with (
        patch.object(module, "run", return_value=subprocess.CompletedProcess([], 1, "", "")),
        pytest.raises(RuntimeError, match="cannot list processes"),
    ):
        module.pids_of(600)


def test_forbidden_groups_resolve_to_gids_and_a_forbidden_gid_is_refused() -> None:
    module = load("agent_user_host")
    gids = {"staff": 20, "admin": 80}

    def getgrnam(name: str) -> Any:
        if name not in gids:
            raise KeyError(name)
        return type("Group", (), {"gr_gid": gids[name]})()

    with patch.object(module.grp, "getgrnam", side_effect=getgrnam):
        assert module.forbidden_gids(host_cfg()) == {20, 80}
    with (
        patch.object(module, "forbidden_gids", return_value={20, 600}),
        patch.object(module, "ensure_user") as ensure_user,
        pytest.raises(RuntimeError, match="gid 600 is one of the forbidden groups"),
    ):
        module.apply(host_cfg())
    ensure_user.assert_not_called()
    with pytest.raises(pydantic.ValidationError, match="forbidden_groups"):
        config(group="staff")
    # A forbidden name that is an alias of the managed group: its current GID counts.
    with (
        patch.object(module, "forbidden_gids", return_value={20}),
        patch.object(module, "record", return_value={"PrimaryGroupID": ["20"]}),
        patch.object(module, "ensure_group") as ensure_group,
        pytest.raises(RuntimeError, match="group vibe is one of the forbidden groups"),
    ):
        module.apply(host_cfg())
    ensure_group.assert_not_called()


@pytest.mark.skipif(sys.platform != "darwin", reason="kinfo_proc is macOS's")
def test_credentials_of_a_process_match_its_groups() -> None:
    module = load("agent_user_host")
    uids, gids, started = module.credentials(os.getpid())
    assert uids == {os.geteuid(), os.getuid()}
    assert started == module.credentials(os.getpid())[2]  # stable identity
    assert module.credentials(os.getppid())[2] <= started
    assert {os.getegid(), os.getgid()} <= gids
    # The kernel keeps at most 16 of them; macOS resolves the rest through opendirectoryd.
    assert gids <= set(os.getgroups()) | {os.getegid(), os.getgid()}


def test_stale_processes_get_term_then_kill_and_apply_ends_them_after_the_record() -> None:
    import signal

    module = load("agent_user_host")
    sent: list[tuple[int, int]] = []
    old, respawn = (954, (1, 0)), (960, (2, 0))
    # 954 is replaced by 960 after SIGTERM (no grace left), which then gets SIGKILL.
    rounds = iter([[old], [old], [respawn], [respawn], [], []])
    current = {954: old, 960: respawn}
    with (
        patch.object(module, "run") as run,
        patch.object(module, "forbidden_gids", return_value={20}),
        patch.object(module, "stale_processes", side_effect=lambda cfg: next(rounds)),
        patch.object(module, "_stale", side_effect=lambda _cfg, _gids, pid: current.get(pid)),
        patch.object(module.os, "kill", side_effect=lambda pid, sig: sent.append((pid, sig))),
        patch.object(module.time, "sleep"),
    ):
        module.end_stale_processes(host_cfg(), grace=0)
    assert sent == [(954, signal.SIGTERM), (960, signal.SIGKILL)]
    assert [call.args[0] for call in run.call_args_list] == [
        ["/usr/bin/dscacheutil", "-flushcache"],
        ["/usr/bin/dsmemberutil", "flushcache"],
    ]  # checked: a failed flush stops the deploy before any signal
    # A PID reused by another process (another start time) is never signalled.
    with (
        patch.object(module, "run"),
        patch.object(module, "forbidden_gids", return_value={20}),
        patch.object(module, "stale_processes", return_value=[old]),
        patch.object(module, "_stale", return_value=(954, (9, 9))),
        patch.object(module.os, "kill") as kill,
        patch.object(module.time, "sleep"),
        pytest.raises(RuntimeError, match=r"still hold.*954"),
    ):
        module.end_stale_processes(host_cfg(), grace=0)
    kill.assert_not_called()
    # A job launchd restarts after an empty scan is caught by the settle scan.
    rounds = iter([[old], [old], [], [respawn], [respawn], [], []])
    sent.clear()
    with (
        patch.object(module, "run"),
        patch.object(module, "forbidden_gids", return_value={20}),
        patch.object(module, "stale_processes", side_effect=lambda cfg: next(rounds)),
        patch.object(module, "_stale", side_effect=lambda _cfg, _gids, pid: current.get(pid)),
        patch.object(module.os, "kill", side_effect=lambda pid, sig: sent.append((pid, sig))),
        patch.object(module.time, "sleep"),
    ):
        module.end_stale_processes(host_cfg(), grace=60)
    assert sent == [(954, signal.SIGTERM), (960, signal.SIGTERM)]
    # The same past the phase's deadline: a job restarted during the settle wait still gets the signal.
    rounds = iter([[old], [old], [], [respawn], [respawn], [], []])
    sent.clear()
    with (
        patch.object(module, "run"),
        patch.object(module, "forbidden_gids", return_value={20}),
        patch.object(module, "stale_processes", side_effect=lambda cfg: next(rounds)),
        patch.object(module, "_stale", side_effect=lambda _cfg, _gids, pid: current.get(pid)),
        patch.object(module.os, "kill", side_effect=lambda pid, sig: sent.append((pid, sig))),
        patch.object(module.time, "sleep"),
    ):
        module.end_stale_processes(host_cfg(), grace=0)
    assert sent == [(954, signal.SIGTERM), (960, signal.SIGTERM)]
    order: list[str] = []
    steps = [
        *("renumber_precheck", "ensure_group", "ensure_user", "end_stale_processes", "ensure_home"),
        *("tighten_private", "remove_orphans", "install_check"),
    ]
    patches = [patch.object(module, name, side_effect=lambda cfg, n=name: order.append(n)) for name in steps]
    for active in patches:
        active.start()
    try:
        with (
            patch.object(module, "forbidden_gids", return_value={20}),
            patch.object(module, "record", return_value={"PrimaryGroupID": ["600"]}),
        ):
            module.apply(host_cfg())
    finally:
        for active in patches:
            active.stop()
    assert order == steps
