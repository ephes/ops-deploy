"""Sites in shared mode: copies of the parent process of their release."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

from ops_deploy.core.secrets import SecretContent
from ops_deploy.services.cast_tenants import cli, deploy, shared, site
from ops_deploy.services.cast_tenants.config import CastTenantsConfig
from ops_deploy.testing import RecordingRsyncRunner, run_deploy_fake
from tests import fakehost
from tests.test_cast_tenants import SECRETS, _host, cfg, host, order, settings, store, tenant

__all__ = ["cfg", "host", "store"]  # fixtures

RELEASE = settings().release
OLD = "b" * 40


def _set_up(**changes: Any) -> str:
    run = run_deploy_fake(
        site.set_up, tenant(**changes), settings(), SecretContent("A=b\n"), responses=_host(user=True)
    )
    assert run.succeeded, run.error
    return "\n".join(run.executed_commands)


def _in_order(commands: str, *parts: str) -> None:
    places = [commands.index(part) for part in parts]
    assert places == sorted(places)


def test_a_shared_site_moves_to_the_parent_of_its_release() -> None:
    _in_order(
        _set_up(shared=True),
        "manage.py migrate",
        # The parent is warm before the site loses its process, and the port is free before the parent opens it.
        f"systemctl enable --now cast-parent@{RELEASE}.service",
        "systemctl disable --now cast-tenant-my-podcast.service",
        f"systemctl reload cast-parent@{RELEASE}.service",
        "pkill -TERM --parent",
        "in /etc/cast-tenants/parents/*;",
        "http://127.0.0.1:20000/health/",
    )


def test_a_site_of_its_own_leaves_the_parents_first() -> None:
    commands = _set_up()
    _in_order(commands, "in /etc/cast-tenants/parents/*;", "restart cast-tenant-my-podcast")
    assert "cast-parent@" + RELEASE not in commands


def test_a_removed_site_leaves_the_parents_before_its_user_goes() -> None:
    run = run_deploy_fake(site.take_down, tenant(shared=True), responses=_host(user=True))
    _in_order("\n".join(run.executed_commands), "in /etc/cast-tenants/parents/*;", "userdel cast-20000")


def test_the_record_names_user_directory_and_environment() -> None:
    text = shared.record(tenant(), data=PurePosixPath("/data"), env=PurePosixPath("/env"))
    assert json.loads(text) == {"user": "cast-20000", "data": "/data", "env": "/env"}


@pytest.fixture
def leave(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., list[str]]:
    """Run the script with a ``systemctl`` that only writes down what it was asked."""

    parents, log = tmp_path / "parents", tmp_path / "log"
    monkeypatch.setattr(shared, "PARENTS", parents)
    fake = tmp_path / "bin" / "systemctl"
    fake.parent.mkdir()
    fake.write_text(f'#!/bin/sh\necho "$@" >> {log}\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:/usr/bin:/bin")

    def run(records: dict[str, list[int]], **arguments: str) -> list[str]:
        for release, ports in records.items():
            (parents / release).mkdir(parents=True)
            for port in ports:
                (parents / release / f"{port}.json").touch()
        subprocess.run(shared.leave(tenant(shared=True), **arguments), shell=True, check=True)
        assert [path.name for path in parents.glob("*/20000.json")] == (["20000.json"] if arguments else [])
        assert all(any(directory.iterdir()) for directory in parents.glob("*"))
        lines = log.read_text().splitlines() if log.exists() else []
        return [line for line in lines if not line.startswith("is-active")]

    return run


def test_leaving_keeps_a_parent_that_has_other_sites(leave: Callable[..., list[str]]) -> None:
    assert leave({OLD: [20000, 20001]}) == [f"reload cast-parent@{OLD}.service"]


def test_a_parent_without_sites_stops_after_the_last_answer(leave: Callable[..., list[str]]) -> None:
    unit = f"cast-parent@{OLD}.service"
    assert leave({OLD: [20000], RELEASE: [20000]}, but=RELEASE) == [f"reload {unit}", f"disable --now {unit}"]


def test_a_parent_that_never_got_its_first_site_stops(leave: Callable[..., list[str]]) -> None:
    unit = f"cast-parent@{OLD}.service"
    assert leave({OLD: []}) == [f"reload {unit}", f"disable --now {unit}"]


def test_the_lock_of_the_deploy_is_that_of_the_command() -> None:
    assert str(cli.LOCK) == deploy.HOST_LOCK


def test_only_the_parents_care_about_their_own_settings() -> None:
    assert settings(shared_idle=5, shared_max_awake=3).digest == settings().digest


def test_leaving_without_a_parent_does_nothing(leave: Callable[..., list[str]]) -> None:
    assert leave({}) == []


@pytest.fixture
def finished(store: cli.Store, host: list[str], monkeypatch: pytest.MonkeyPatch) -> cli.Store:
    cli.carry_out(order(), store, lambda step: None)
    monkeypatch.setattr(shared, "available", lambda release_dir: True)
    return store


def test_mode_moves_a_site_and_back(finished: cli.Store) -> None:
    for mode in ("shared", "own"):
        cli.set_mode(finished, "my-podcast", mode)
        found = finished.load("my-podcast")
        assert found is not None
        assert (found.shared, found.applied) == (mode == "shared", finished.settings().digest)


def test_a_site_that_does_not_work_as_shared_goes_back(finished: cli.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    real = cli.set_up

    def set_up(tenant: Any, *arguments: Any) -> None:
        if tenant.shared:
            raise cli.OrderError("no answer")
        real(tenant, *arguments)

    monkeypatch.setattr(cli, "set_up", set_up)
    with pytest.raises(cli.OrderError, match="back in its old mode"):
        cli.set_mode(finished, "my-podcast", "shared")
    found = finished.load("my-podcast")
    assert found is not None
    assert not found.shared
    assert found.applied == finished.settings().digest


def test_mode_refuses_what_cannot_work(finished: cli.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(cli.OrderError, match="no finished site"):
        cli.set_mode(finished, "unknown", "shared")
    monkeypatch.setattr(shared, "available", lambda release_dir: False)
    with pytest.raises(cli.OrderError, match="cannot run many sites"):
        cli.set_mode(finished, "my-podcast", "shared")


def test_an_older_tool_can_read_the_record_of_a_site_of_its_own() -> None:
    assert "shared" not in tenant().model_dump_json()
    assert json.loads(tenant(shared=True).model_dump_json())["shared"] is True


def test_a_new_release_gets_its_empty_site_before_the_command_changes(cfg: CastTenantsConfig) -> None:
    """While the deploy is planned the release is not on the host, so nothing there may be taken as settled."""

    responses = fakehost.LINUX
    rsync = RecordingRsyncRunner(responses={"--dry-run": [">f+++++++++ manage.py"]})
    run = run_deploy_fake(deploy.deploy_cast_tenants, cfg, SECRETS, rsync=rsync, responses=responses)
    assert run.succeeded, run.error
    names = [op.name for op in run.ops]
    places = [
        next(i for i, name in enumerate(names) if part in name)
        for part in ("Build cast_hosting", "Set up the empty site", "Write the host's settings")
    ]
    assert places == sorted(places)
    assert any("template-site.new" in command for command in run.executed_commands)


def test_a_complete_release_is_left_alone(cfg: CastTenantsConfig) -> None:
    ready = {f"test -e /srv/cast-tenants/{kind}": ["ready"] for kind in ("releases", "tools")}
    done = {f"test -e /srv/cast-tenants/releases/{'a' * 40}/.ops-deploy-ready && ! (": ["done"]}
    run = run_deploy_fake(deploy.deploy_cast_tenants, cfg, SECRETS, responses={**fakehost.LINUX, **done, **ready})
    assert run.succeeded, run.error
    assert not any("template-site.new" in command for command in run.executed_commands)


def test_unit_of_the_parents(cfg: CastTenantsConfig) -> None:
    responses = fakehost.LINUX
    rsync = RecordingRsyncRunner(responses={"--dry-run": [">f+++++++++ manage.py"]})
    run = run_deploy_fake(deploy.deploy_cast_tenants, cfg, SECRETS, rsync=rsync, responses=responses)
    unit = run.upload("/etc/systemd/system/cast-parent@.service").decode()
    assert "--hide /srv/cast-tenants/sites --hide /etc/cast-tenants " in unit
    assert "--max-awake 60 --idle 120 --threads 4 --memory-max 768M\n" in unit
    assert "Type=notify-reload\n" in unit
    assert "Environment=MALLOC_MMAP_THRESHOLD_=131072\n" in unit
