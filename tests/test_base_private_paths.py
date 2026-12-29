import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from ops_deploy.base import PrivatePathsConfig, deploy_private_paths
from ops_deploy.base.private_paths import close_command, foreign_command
from ops_deploy.testing import run_deploy_fake
from tests import fakehost

DUMPS, SITE = "/srv/old/dumps", "/home/retired"
CFG = PrivatePathsConfig(paths=(DUMPS, SITE))


def host(**states: str) -> dict[str, Any]:
    paths = {"dumps": DUMPS, "site": SITE}
    responses = dict(fakehost.LINUX)
    for name, state in states.items():
        responses[f"'%a %F' {paths[name]}"] = [state]
        responses[f"realpath {paths[name]}"] = ["/etc" if "link" in state else paths[name]]
    return responses


def test_only_open_paths_are_closed() -> None:
    run = run_deploy_fake(deploy_private_paths, CFG, responses=host(dumps="755 directory", site="750 directory"))

    assert run.succeeded, run.error
    assert run.executed_commands == [close_command(DUMPS)]


def test_a_missing_path_is_no_error() -> None:
    run = run_deploy_fake(deploy_private_paths, CFG, responses=host(site="644 regular file"))

    assert run.succeeded, run.error
    assert run.executed_commands == [close_command(SITE)]


def test_a_link_is_refused_before_any_change() -> None:
    run = run_deploy_fake(deploy_private_paths, CFG, responses=host(dumps="755 directory", site="777 symbolic link"))

    assert f"{SITE} is or contains a symbolic link" in str(run.error)
    assert run.executed_commands == []


def close(target: Path, log: Path, *, owner_only: bool = False) -> int:
    """Run the command with stat as on Linux and a setpriv that notes its IDs."""

    # No account has this user ID: the service was removed, its data kept.
    fakes = (
        f'stat() {{ echo "--reuid=4242 --regid=4243"; }}; setpriv() {{ echo "$1 $2 $3" > "{log}"; shift 3; "$@"; }}; '
    )
    command = fakes + close_command(str(target), owner_only=owner_only)
    return subprocess.run(["sh", "-ec", command], check=False, timeout=10).returncode


def test_the_command_acts_with_the_owners_ids_and_keeps_owner_and_group_access(tmp_path: Path) -> None:
    target = tmp_path.resolve() / "with space"
    target.mkdir()
    target.chmod(0o2775)

    assert close(target, tmp_path / "log") == 0
    assert (tmp_path / "log").read_text() == "--reuid=4242 --regid=4243 --clear-groups\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o2770


def test_the_command_refuses_a_parent_that_became_a_link(tmp_path: Path) -> None:
    system = tmp_path.resolve() / "system"
    (system / "data").mkdir(parents=True)
    (system / "data").chmod(0o755)
    (tmp_path / "service").symlink_to(system)

    assert close(tmp_path.resolve() / "service" / "data", tmp_path / "log") != 0
    assert not (tmp_path / "log").exists()
    assert stat.S_IMODE((system / "data").stat().st_mode) == 0o755


def test_an_owner_only_path_is_closed_as_long_as_one_file_below_is_open() -> None:
    cfg = PrivatePathsConfig(owner_only_paths=(DUMPS,))
    find = f"find {DUMPS} ! -type l -perm /077 -print -quit"
    for opened, commands in (([f"{DUMPS}/a.gz"], [close_command(DUMPS, owner_only=True)]), ([], [])):
        responses = {**host(dumps="700 directory"), find: opened}
        run = run_deploy_fake(deploy_private_paths, cfg, responses=responses)

        assert run.succeeded, run.error
        assert run.executed_commands == commands


def test_a_foreign_file_below_an_owner_only_path_is_refused_before_any_change() -> None:
    cfg = PrivatePathsConfig(paths=(SITE,), owner_only_paths=(DUMPS,))
    responses = {**host(site="755 directory", dumps="777 directory"), foreign_command(DUMPS): [f"{DUMPS}/root.gz"]}
    run = run_deploy_fake(deploy_private_paths, cfg, responses=responses)

    assert "root.gz does not belong to the owner" in str(run.error)
    assert run.executed_commands == []


def test_the_owner_only_command_closes_the_directory_and_its_files_but_no_link_target(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.write_text("x")
    outside.chmod(0o644)
    target = tmp_path.resolve() / "dumps"
    target.mkdir()
    (target / "a.gz").write_text("x")
    (target / "a.gz").chmod(0o664)
    (target / "link").symlink_to(outside)
    target.chmod(0o777)

    assert close(target, tmp_path / "log", owner_only=True) == 0
    assert stat.S_IMODE(target.stat().st_mode) == 0o700
    assert stat.S_IMODE((target / "a.gz").stat().st_mode) == 0o600
    assert stat.S_IMODE(outside.stat().st_mode) == 0o644


def test_config_refuses_a_path_in_both_lists() -> None:
    with pytest.raises(ValidationError, match="listed twice"):
        PrivatePathsConfig(paths=(DUMPS,), owner_only_paths=(DUMPS,))


@pytest.mark.parametrize("paths", [(), ("/home",), ("/",), ("/home/../etc",), ("/home/a/",), ("home/a",), (SITE, SITE)])
def test_config_refuses_top_level_unnormalized_and_repeated_paths(paths: tuple[str, ...]) -> None:
    with pytest.raises(ValidationError):
        PrivatePathsConfig(paths=paths)
