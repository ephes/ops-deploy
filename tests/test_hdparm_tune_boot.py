"""The hdparm_tune boot oneshot: golden host files, enable-only rollout, removal."""

from __future__ import annotations

import errno
import os
import runpy
import stat
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import pytest
from pydantic import ValidationError

from ops_deploy.infra.hdparm_tune import HdparmDevice, HdparmTuneConfig, deploy_hdparm_tune
from ops_deploy.infra.hdparm_tune.render import render_block, render_boot
from ops_deploy.testing import run_deploy_fake
from tests import fakehost
from tests.goldens import assert_golden

GOLDEN = Path(__file__).parent / "golden" / "hdparm_tune"
GOLDEN_CASES: dict[str, dict[str, Any]] = {
    "three-disks": {
        "devices": [
            {"device": "/dev/disk/by-id/owned-a", "apm": 127, "spindown_time": 241},
            {"device": "/dev/disk/by-id/owned-b", "apm": 127, "acoustic_management": 128, "spindown_time": 241},
            {"device": "/dev/disk/by-id/owned-c", "spindown_time": 0},
        ]
    },
    "custom-path": {
        "devices": [{"device": "/dev/disk/by-id/owned+x", "acoustic_management": 254}],
        "boot_device_wait_sec": 5,
        "boot_script_path": "/opt/owned/apply",
    },
}
SCRIPT = "/usr/local/sbin/hdparm-tune-apply"
UNIT = "/etc/systemd/system/hdparm-tune.service"
SERVICE = "hdparm-tune.service"


def policy(**fields: Any) -> HdparmTuneConfig:
    devices = (
        HdparmDevice(device="/dev/disk/by-id/owned-a", apm=127, spindown_time=241),
        HdparmDevice(device="/dev/disk/by-id/owned-b", apm=127, spindown_time=241),
    )
    return HdparmTuneConfig(**{"devices": devices, "apply_now": True, **fields})


def host(cfg: HdparmTuneConfig, *, script: bool = False, unit: bool = False, enabled: bool = False) -> dict[str, Any]:
    """Systemd Ubuntu host with hdparm installed and a current hdparm.conf block."""

    responses: dict[str, Any] = {
        "Owned hdparm block reconciliation": ['{"state": "current", "physical_state": "not_queried"}'],
        **fakehost.UBUNTU,
        **fakehost.deb_installed("hdparm"),
        **fakehost.service(SERVICE, running=False, enabled=enabled),
        **fakehost.directory("/usr/local/sbin"),
        **fakehost.directory("/etc/systemd/system"),
    }
    if script:
        responses.update(fakehost.file(SCRIPT, render_boot(cfg, "script"), mode="-rwxr-xr-x"))
    if unit:
        responses.update(fakehost.file(UNIT, render_boot(cfg, "unit")))
    return responses


def never_wakes_a_disk(commands: list[str]) -> None:
    for command in commands:
        assert "hdparm -" not in command
        assert not any(f"systemctl {verb}" in command for verb in ("start", "restart", "reload-or", "try-restart"))


@pytest.mark.parametrize("name", GOLDEN_CASES)
def test_boot_resources_are_golden(name: str) -> None:
    """The boot script and unit, as the hosts have them (first recorded from the role's own render)."""

    cfg = HdparmTuneConfig.model_validate(GOLDEN_CASES[name])
    assert_golden(GOLDEN / name / "hdparm-tune-apply", render_boot(cfg, "script"))
    assert_golden(GOLDEN / name / "hdparm-tune.service", render_boot(cfg, "unit"))


def test_defaults() -> None:
    cfg = HdparmTuneConfig()
    assert (cfg.apply_on_boot, cfg.boot_service_name, cfg.boot_script_path, cfg.boot_device_wait_sec) == (
        True,
        SERVICE,
        SCRIPT,
        60,
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"boot_service_name": "hdparm-tune.timer"},
        {"boot_service_name": "../owned.service"},
        {"boot_service_name": ".service"},
        {"boot_script_path": "relative"},
        {"boot_script_path": "/usr/local/sbin/"},
        {"boot_script_path": "/usr/../owned"},
        {"boot_script_path": "/usr/./owned"},
        {"boot_script_path": "/"},
        {"boot_device_wait_sec": -1},
        {"boot_device_wait_sec": True},
        {"apply_on_boot": "yes"},
    ],
)
def test_invalid_boot_settings_refuse(fields: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        HdparmTuneConfig(**fields)


def test_fresh_host_installs_and_enables_the_unit_without_starting_it() -> None:
    cfg = policy()
    run = run_deploy_fake(deploy_hdparm_tune, cfg, responses=host(cfg))

    assert run.succeeded, run.error
    assert run.written(SCRIPT) == render_boot(cfg, "script").encode()
    assert run.written(UNIT) == render_boot(cfg, "unit").encode()
    commands = run.executed_commands
    assert "systemctl daemon-reload" in commands
    assert "systemctl enable hdparm-tune.service" in commands
    assert commands.index("systemctl daemon-reload") < commands.index("systemctl enable hdparm-tune.service")
    assert any(f"chmod 755 {SCRIPT}" in command for command in commands)
    assert any(f"chmod 644 {UNIT}" in command for command in commands)
    never_wakes_a_disk(commands)
    # The unchanged hdparm.conf block applies nothing now, despite apply_now.
    assert not any("Owned hdparm block reconciliation" in command for command in commands)


def test_second_run_is_a_noop() -> None:
    cfg = policy()
    run = run_deploy_fake(deploy_hdparm_tune, cfg, responses=host(cfg, script=True, unit=True, enabled=True))

    assert run.succeeded, run.error
    assert run.changed_ops == []
    assert run.executed_commands == []


def test_changed_script_only_reinstalls_the_script() -> None:
    cfg = policy()
    responses = host(cfg, unit=True, enabled=True)
    responses.update(fakehost.file(SCRIPT, "#!/bin/bash\nexit 0\n", mode="-rwxr-xr-x"))
    run = run_deploy_fake(deploy_hdparm_tune, cfg, responses=responses)

    assert run.succeeded, run.error
    assert run.written_paths == [SCRIPT]
    assert "systemctl daemon-reload" not in run.executed_commands
    never_wakes_a_disk(run.executed_commands)


@pytest.mark.parametrize("cfg", [policy(apply_on_boot=False), HdparmTuneConfig()])
def test_opt_out_or_no_devices_disables_and_removes_unit_and_script(cfg: HdparmTuneConfig) -> None:
    responses = host(policy(), script=True, unit=True, enabled=True)
    run = run_deploy_fake(deploy_hdparm_tune, cfg, responses=responses)

    assert run.succeeded, run.error
    assert run.written_paths == []
    commands = run.executed_commands
    assert commands.index("systemctl disable hdparm-tune.service") < next(
        n for n, command in enumerate(commands) if f"rm -f {UNIT}" in command
    )
    assert any(f"rm -f {SCRIPT}" in command for command in commands)
    assert commands[-1] == "systemctl daemon-reload"
    never_wakes_a_disk(commands)


def test_opt_out_on_a_host_without_the_unit_changes_nothing() -> None:
    cfg = policy(apply_on_boot=False)
    run = run_deploy_fake(deploy_hdparm_tune, cfg, responses=host(cfg))

    assert run.succeeded, run.error
    assert run.changed_ops == []
    assert not any("systemctl" in command for command in run.fact_commands if SERVICE in command)


def test_boot_unit_needs_systemd() -> None:
    cfg = policy()
    responses = {**host(cfg), "cat /proc/1/comm": ["init"]}
    run = run_deploy_fake(deploy_hdparm_tune, cfg, responses=responses)

    assert not run.succeeded
    assert "systemd" in str(run.error)


def test_boot_script_polls_all_devices_until_one_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    arrival = {"ready": 0, "late": 1, "last": 3, "too-late": 4, "missing": 100}
    cfg = HdparmTuneConfig(
        devices=tuple(
            HdparmDevice(device=f"/dev/{name}", apm=127, acoustic_management=128, spindown_time=241)
            for name in ("too-late", "missing", "ready", "late", "last")
        ),
        boot_device_wait_sec=3,
    )
    now = 0.0
    starts: list[tuple[float, list[str]]] = []
    sleeps = []

    def sleep(seconds: float) -> None:
        nonlocal now
        sleeps.append(seconds)
        assert 0 < seconds <= 1
        assert len(sleeps) <= 3
        now += seconds

    def lookup(path: Path) -> SimpleNamespace:
        if path.name == "missing":
            raise OSError(errno.EIO, "simulated device error")
        if now < arrival[path.name]:
            raise FileNotFoundError
        return SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=arrival[path.name])

    def submit(apply: Any, dev: str, args: list[str], device_number: int) -> Mock:
        starts.append((now, ["hdparm", *args, dev]))
        return Mock(result=Mock(return_value=0))

    script = tmp_path / "apply"
    script.write_text(render_boot(cfg, "script"))
    with patch("concurrent.futures.ThreadPoolExecutor") as executor:
        executor.return_value.__enter__.return_value.submit.side_effect = submit
        main = runpy.run_path(str(script))["main"]
    monkeypatch.setattr(time, "monotonic", lambda: now)
    monkeypatch.setattr(time, "sleep", sleep)
    monkeypatch.setattr(Path, "stat", lookup)
    # Back each synthetic block device with a harmless descriptor.
    path_only = 0x200000
    monkeypatch.setattr(os, "O_PATH", path_only, raising=False)

    def pin(dev: str, flags: int) -> int:
        assert flags == path_only  # Polling must never enter a hardware open.
        return arrival[Path(dev).name]

    monkeypatch.setattr(os, "open", pin)
    monkeypatch.setattr(os, "fstat", lambda fd: SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=fd))
    monkeypatch.setattr(os, "close", lambda fd: None)
    assert main() == 1
    assert sleeps == [1, 1, 1]
    assert starts == [
        (tick, ["hdparm", "-B", "127", "-M", "128", "-S", "241", f"/dev/{name}"])
        for tick, name in [(0, "ready"), (1, "late"), (3, "last")]
    ]
    assert capsys.readouterr().err.splitlines() == [
        "hdparm-tune: /dev/too-late not found after 3s",
        "hdparm-tune: /dev/missing not found after 3s",
    ]


@pytest.mark.parametrize("first_status", [0, 1])
def test_boot_script_orders_aliases_and_waits_for_slow_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_status: int
) -> None:
    script = tmp_path / "apply"
    first = "/dev/disk/by-id/first"
    second = "/dev/disk/by-id/second"
    cfg = policy(devices=(HdparmDevice(device=first, apm=127), HdparmDevice(device=second, apm=128)))
    script.write_text(render_boot(cfg, "script"))
    assert script.read_text().splitlines()[0] == "#!/usr/bin/python3 -I"
    main = runpy.run_path(str(script))["main"]
    completed: list[str] = []
    discovered_second = Event()
    targets = {first: os.makedev(8, 0), second: os.makedev(8, 0)}

    node = tmp_path / "original"
    node.touch()

    real_open = os.open

    def open_target(path: str | Path, flags: int) -> int:
        if str(path).startswith("/proc/self/fd/"):
            return os.dup(int(Path(path).name))
        return real_open(path, flags)

    monkeypatch.setattr(os, "open", open_target)

    def open_disk(dev: str, disks: ExitStack) -> tuple[int, int]:
        fd = os.open(node, os.O_RDONLY)
        disks.callback(os.close, fd)
        if dev == second:
            discovered_second.set()
        return fd, targets[dev]

    def run(args: list[str], *, stdout: int, pass_fds: tuple[int]) -> SimpleNamespace:
        setting, target = args[-2:]
        (fd,) = pass_fds
        if setting == "127":
            assert discovered_second.wait(timeout=2)
            targets[second] = os.makedev(8, 16)  # udev retargets the queued alias
        else:
            assert completed == ["127"]
        assert target == f"/proc/self/fd/{fd}"
        assert os.path.samestat(os.fstat(fd), node.stat())
        completed.append(setting)
        return SimpleNamespace(returncode=first_status if setting == "127" else 0)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setitem(main.__globals__, "open_disk", open_disk)
    monkeypatch.setattr(time, "sleep", lambda seconds: pytest.fail("unexpected wait"))
    assert main() == first_status
    assert completed == ["127", "128"]


def test_removed_queued_node_never_applies_settings_to_its_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = tmp_path / "apply"
    script.write_text(render_boot(policy(), "script"))
    apply = runpy.run_path(str(script))["apply"]
    node = tmp_path / "node"
    node.touch()
    with node.open("rb") as queued:
        node.unlink()
        node.touch()  # A replacement at the same path while the original is still held.
        monkeypatch.setattr(os, "open", lambda path, flags: os.dup(queued.fileno()))
        monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: pytest.fail("replacement tuned"))
        assert apply(str(node), ["-B", "127"], queued.fileno()) == 1


def test_boot_script_reports_missing_devices_without_waiting(tmp_path: Path) -> None:
    cfg = HdparmTuneConfig(
        devices=(
            HdparmDevice(device="/dev/owned-missing-hdparm-disk", apm=127),
            HdparmDevice(device="/dev/null", spindown_time=241),
        ),
        boot_device_wait_sec=0,
    )
    script = tmp_path / "apply"
    script.write_text(render_boot(cfg, "script"))
    result = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=5, check=False)
    assert result.returncode == 1
    assert "/dev/owned-missing-hdparm-disk not found after 0s" in result.stderr
    # /dev/null is a character device, not a block device: also reported, never passed to hdparm.
    assert "/dev/null not found after 0s" in result.stderr


def test_block_rendering_is_unchanged_by_boot_settings() -> None:
    assert render_block(policy(apply_on_boot=False, boot_device_wait_sec=1)) == render_block(policy())
