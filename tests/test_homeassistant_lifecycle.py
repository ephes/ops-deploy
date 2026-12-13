"""Home Assistant backup and restore: planned operations and the host scripts end to end.

The script tests run ``backup.sh`` and ``restore.sh`` locally in a temporary
tree. ``systemctl``, ``curl`` and the account commands are recording stubs,
``ensure_dir``/``copy_file``/``chown_tree`` stand in for the root-only
helpers, and the Traefik route guard is ``true``. They need GNU find/sha256sum
and rsync, as on the Linux targets.
"""

from __future__ import annotations

import gzip
import os
import shlex
import shutil
import sqlite3
import subprocess
import tarfile
import time
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from ops_deploy.services.homeassistant import (
    HomeAssistantBackupConfig,
    HomeAssistantRestoreConfig,
    deploy_homeassistant_backup,
    deploy_homeassistant_restore,
)
from ops_deploy.services.homeassistant.lifecycle import FILES, backup_metadata
from ops_deploy.testing import FakeRun, run_deploy_fake
from tests.lifecycle_scripts import (
    archive_selection,
    check_archive_publication,
    check_archive_selection,
    lock_stub,
    needs_rsync,
    repack,
    write_restore_pair,
)

STAMP = "20261103T120000"
LATER = "20261103T130000"
CONFIG = "/home/homeassistant/site/config"


def _gnu() -> bool:
    if shutil.which("rsync") is None or shutil.which("sqlite3") is None:
        return False
    probe = subprocess.run(["find", ".", "-maxdepth", "0", "-printf", "%p"], capture_output=True, text=True)
    return probe.returncode == 0 and probe.stdout == "."


needs_gnu = pytest.mark.skipif(not _gnu(), reason="needs GNU find, rsync and sqlite3, as on the Linux targets")


needs_restore_bash = pytest.mark.skipif(
    subprocess.run(["bash", "-c", "((BASH_VERSINFO[0] >= 4))"], check=False).returncode != 0,
    reason="the restore script needs bash 4 (mapfile)",
)


def assignments(command: str) -> dict[str, str]:
    values = {}
    for line in command.splitlines():
        name, sep, value = line.partition("=")
        if sep and name.isidentifier() and name.isupper():
            values[name] = value if value.startswith("(") else shlex.split(value)[0] if value else ""
    return values


def split(result: FakeRun) -> tuple[str, str, str]:
    """The backup script, the manifest command and the archive command."""

    commands = result.executed_commands
    script = next(c for c in commands if c.startswith("set -euo pipefail"))
    manifest = next(c for c in commands if "manifest.sha256" in c and "sha256sum" in c)
    archive = next(c for c in commands if "tar -czf" in c)
    return script, manifest, archive


def backup(cfg: HomeAssistantBackupConfig, *, stamp: str = STAMP) -> FakeRun:
    return run_deploy_fake(deploy_homeassistant_backup, cfg, responses={"date +%Y%m%dT%H%M%S": [stamp]})


def restore(cfg: HomeAssistantRestoreConfig, stamp: str = LATER) -> FakeRun:
    return run_deploy_fake(deploy_homeassistant_restore, cfg, responses={"date +%Y%m%dT%H%M%S": [stamp]})


# -- planned operations ---------------------------------------------------------


def test_archive_publication(tmp_path: Path) -> None:
    cfg = HomeAssistantBackupConfig(host_name="macmini", root=str(tmp_path), fetch_local=False)
    result = backup(cfg)
    assert result.succeeded, result.error
    check_archive_publication(result.executed_commands[-1], tmp_path, f"manual-{STAMP}")


@pytest.mark.skipif(shutil.which("sha256sum") is None, reason="needs sha256sum")
def test_archive_checks_nested_manifest(tmp_path: Path) -> None:
    cfg = HomeAssistantBackupConfig(host_name="macmini", root=str(tmp_path), fetch_local=False)
    _, manifest, archive = split(backup(cfg))
    directory = tmp_path / f"manual-{STAMP}"
    payload = directory / "nested space\ttab" / "manifest.sha256"
    payload.parent.mkdir(parents=True)
    payload.write_text("original")
    (directory / "manifest.sha256").write_text("previous manifest")

    subprocess.run(["bash", "-ec", manifest + "\n" + archive], check=True)
    with tarfile.open(tmp_path / f"{directory.name}.tar.gz") as packed:
        packed.extractall(tmp_path / "restore", filter="data")
    restored = tmp_path / "restore" / directory.name
    check = ["sha256sum", "-c", "manifest.sha256"]
    subprocess.run(check, cwd=restored, check=True)
    (restored / payload.relative_to(directory)).write_text("changed")
    assert subprocess.run(check, cwd=restored).returncode != 0


@pytest.mark.parametrize("stage", ["find", "sort", "sha256sum"])
@pytest.mark.skipif(shutil.which("sha256sum") is None, reason="needs sha256sum")
def test_failed_checksum_stage_stops_archive(tmp_path: Path, stage: str) -> None:
    cfg = HomeAssistantBackupConfig(host_name="macmini", root=str(tmp_path), fetch_local=False)
    _, manifest, archive = split(backup(cfg))
    directory = tmp_path / f"manual-{STAMP}"
    directory.mkdir()
    (directory / "payload").write_text("data")
    # Emit real output before failing, so a partial listing could pass a downstream stage.
    stub = tmp_path / stage
    stub.write_text(f'#!/bin/sh\n"{shutil.which(stage)}" "$@"\nexit 1\n')
    stub.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    result = subprocess.run(["bash", "-ec", manifest + "\n" + archive], env=env)
    assert result.returncode != 0
    assert list(directory.iterdir()) == [directory / "payload"]
    assert not (tmp_path / f"{directory.name}.tar.gz").exists()


def test_backup_plans_the_role_steps(tmp_path: Path) -> None:
    cfg = HomeAssistantBackupConfig(host_name="macmini", local_dir=tmp_path / "local")

    result = backup(cfg)

    assert result.succeeded, result.error
    script, manifest, _ = split(result)
    values = assignments(script)
    assert values["DIR"] == f"/opt/backups/homeassistant/manual-{STAMP}"
    assert values["DB"] == f"{CONFIG}/home-assistant_v2.db"
    # Matter storage below the data directory and the /data chip factory are not extra.
    assert values["EXTRAS"] == "(thread:/var/lib/thread)"
    assert values["COPIES"] == (
        "(/etc/systemd/system/homeassistant.service:homeassistant.service "
        "/etc/traefik/dynamic/homeassistant.yml:homeassistant.traefik.yml)"
    )
    assert f"write_checksum_manifest {cfg.root}/manual-{STAMP}" in manifest
    assert "Home Assistant backup | Fetch the backup archive" in result.changed_ops
    assert (tmp_path / "local").stat().st_mode & 0o777 == 0o700


def test_backup_refuses_a_host_without_the_config_directory(tmp_path: Path) -> None:
    p = tree(tmp_path)
    (p["site"] / "config").rename(p["site"] / "missing")
    cfg = HomeAssistantBackupConfig(host_name="macmini", root=str(p["backups"]), fetch_local=False, **path_settings(p))
    command, _, _ = split(backup(cfg))
    done = run_script(command, "backup.sh", tmp_path)

    assert done.returncode != 0
    assert f"required source directory missing or not a directory: {p['site'] / 'config'}" in done.stderr
    assert not p["backups"].exists()


def test_backup_retention_records_and_prunes() -> None:
    cfg = HomeAssistantBackupConfig(
        host_name="macmini", required_mount="/opt/backups", retain_count=3, retain_days=14, fetch_local=False
    )

    result = backup(cfg)

    assert result.succeeded, result.error
    assert assignments(result.executed_commands[0])["REQUIRED_MOUNT"] == "/opt/backups"
    assert assignments(result.executed_commands[0])["RECORD"] == "1"
    assert any("prune_snapshots /opt/backups/homeassistant 3" in c for c in result.executed_commands)


def test_backup_extra_directories_follow_the_role_include_rules() -> None:
    cfg = HomeAssistantBackupConfig(
        host_name="m", matter_server_storage_path="/srv/matter", matter_server_chip_factory_dir="/srv/chip"
    )

    assert cfg.extra_dirs() == [
        ("thread", "/var/lib/thread"),
        ("matter-server", "/srv/matter"),
        ("matter-chip-factory", "/srv/chip"),
    ]
    inside = HomeAssistantBackupConfig(host_name="m", matter_server_chip_factory_dir=f"{cfg.data_path}/chip")
    assert inside.extra_dirs() == [("thread", "/var/lib/thread")]


def test_backup_metadata_is_valid_yaml_with_the_role_keys() -> None:
    cfg = HomeAssistantBackupConfig(host_name="macmini", ansible_user="root")

    text = backup_metadata(cfg, stamp=STAMP)

    assert yaml.safe_load(text) == {
        "timestamp": STAMP,
        "host": "macmini",
        "config_path": CONFIG,
        "data_path": "/home/homeassistant/site/data",
        "logs_included": True,
        "traefik_config": "/etc/traefik/dynamic/homeassistant.yml",
        "service_unit": "/etc/systemd/system/homeassistant.service",
        "extra_paths": [{"name": "thread", "path": "/var/lib/thread"}],
        "ansible_user": "root",
    }
    assert "logs_included: True\n" in text
    none = HomeAssistantBackupConfig(host_name="m", include_thread=False)
    assert yaml.safe_load(backup_metadata(none, stamp=STAMP))["extra_paths"] == []


def test_restore_runs_one_labelled_script() -> None:
    cfg = HomeAssistantRestoreConfig(host_name="macmini", archive="manual-1.tar.gz", manage_matter_server=True)

    result = restore(cfg)

    assert result.succeeded, result.error
    (script,) = result.executed_commands
    values = assignments(script)
    assert values["ARCHIVE"] == "manual-1.tar.gz"
    assert values["REQUIRED_FIELDS"] == "(timestamp host config_path data_path)"
    assert values["EXTRAS"] == "(thread:/var/lib/thread:root:root:0750)"
    assert values["START_RETRIES"] == "20"
    assert values["FORWARDED_FOR"] == "@default-ipv4"
    assert values["VERIFY_HTTP"] == "0"
    assert values["SYSTEM_FILES"] == "0"
    assert result.changed_ops == ["Home Assistant restore | Restore Home Assistant"]
    dry = restore(cfg.model_copy(update={"dry_run": True}))
    assert dry.changed_ops == ["Home Assistant restore | Restore Home Assistant (dry run)"]


@pytest.mark.parametrize("archive", ["../x.tar.gz", "/opt/backups/homeassistant/a.tar.gz", "a b.tar.gz", "x"])
def test_restore_archive_must_be_a_name_below_the_root(archive: str) -> None:
    with pytest.raises(ValidationError):
        HomeAssistantRestoreConfig(host_name="m", archive=archive)


@pytest.mark.parametrize("path", ["/tmp/x/", "/tmp/./x", "/tmp//x", "/tmp/../etc", "/", "//", "//tmp/x"])
@pytest.mark.parametrize("field", ["staging_dir", "data_path", "site_root"])
def test_restore_paths_must_be_canonical(field: str, path: str) -> None:
    with pytest.raises(ValidationError):
        HomeAssistantRestoreConfig.model_validate({"host_name": "m", field: path})


@pytest.mark.parametrize("path", ["/", "//", "//x", "/x/../y"])
def test_backup_local_dir_and_root_must_be_canonical(path: str) -> None:
    for field in ("local_dir", "root"):
        with pytest.raises(ValidationError):
            HomeAssistantBackupConfig.model_validate({"host_name": "m", field: path})


def test_restore_staging_must_lie_below_the_required_mount() -> None:
    with pytest.raises(ValidationError):
        HomeAssistantRestoreConfig(host_name="m", required_mount="/opt/backups")


# -- the host scripts -----------------------------------------------------------

STUBS = r"""
ensure_dir() { mkdir -p "$4"; }
copy_file() { local dest=$5; [ -d "$dest" ] && dest="$dest/$(basename "$4")"; cp "$4" "$dest"; chmod "$3" "$dest"; }
chown_tree() { printf 'chown_tree %s\n' "$*" >>"$LOG"; }
systemctl() {
    printf 'systemctl %s\n' "$*" >>"$LOG"
    case $1 in
        is-active)
            if [ "$2" != homeassistant ] && [ -z "${LOAD_STATE:-}" ]; then echo inactive; return 3; fi
            if [ "$2" = "${INITIALLY_INACTIVE:-}" ] && ! grep -Fxq "systemctl start $2" "$LOG"; then
                echo "${INITIAL_STOP_STATE:-inactive}"; return 3
            fi
            if [ "$2" = homeassistant ] && [ -n "${INITIAL_START_STATE:-}" ] &&
                ! grep -Fxq "systemctl start $2" "$LOG"; then
                echo "$INITIAL_START_STATE"; return 3
            fi
            printf '%s\n' "$ACTIVE"; [ "$ACTIVE" = active ] ;;
        start) [ "$2" != "${FAIL_ROLLBACK_START:-}" ] || ! grep -q "^curl " "$LOG" ;;
        stop)
            if [ "$2" = homeassistant ] && [ -n "${STOP_WRITE:-}" ] && ! grep -q '^curl ' "$LOG"; then
                echo shutdown >"$STOP_WRITE"
            fi
            [ "$2" != "${FAIL_INITIAL_STOP:-}" ] || return 1
            [ -z "${SYSTEMCTL_STOP_FAILS:-}" ] || return 1
            [ "$2" != "${FAIL_ROLLBACK_STOP:-}" ] || ! grep -q "^curl " "$LOG" ;;
        show)
            if [ "$5" = homeassistant.service ] && [ -z "${HA_LOAD_STATE:-}" ]; then
                if [ -e "$UNIT_PATH" ]; then echo loaded; else echo not-found; fi
            elif [ "$5" = homeassistant.service ]; then
                echo "$HA_LOAD_STATE"
            else
                printf '%s\n' "${LOAD_STATE:-not-found}"
            fi ;;
        *) return 0 ;;
    esac
}
curl() {
    printf 'curl %s\n' "$*" >>"$LOG"
    # What the restore installed, and a same-size write that keeps the old mtime.
    [ -z "${INSTALLED:-}" ] || cp "$INSTALLED" "$LOG.installed"
    [ -z "${TAMPER:-}" ] || { printf 'name: TAMPERED\n' >"$TAMPER"; touch -r "$TAMPER_REF" "$TAMPER"; }
    printf %s "${HTTP_STATUS:-200}"
}
getent() { [ -z "${NO_ACCOUNT:-}" ]; }
groupadd() { printf 'groupadd %s\n' "$*" >>"$LOG"; }
useradd() { printf 'useradd %s\n' "$*" >>"$LOG"; }
route_guard() { [ -z "${LOCK_ROLLBACK_ROUTE:-}" ] || ! grep -q "^curl " "$LOG"; }
ROUTE_GUARD=(route_guard)
"""


def stubbed_script(command: str, body: str, tmp_path: Path, stubs: str = "") -> str:
    """``command`` (as planned) with the stubs between the shared helpers and ``body``."""

    text = (FILES / body).read_text().rstrip()
    head, sep, tail = command.rpartition(text)
    assert sep, "script body not found"
    head = head.replace("/run/ops-deploy-homeassistant.lock", shlex.quote(str(tmp_path / "homeassistant.lock")))
    return head + STUBS + lock_stub() + stubs + sep + tail


def run_script(command: str, body: str, tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", stubbed_script(command, body, tmp_path)],
        timeout=30,
        capture_output=True,
        text=True,
        # A test file name may be invalid UTF-8 and appear in an error message.
        errors="surrogateescape",
        env={"PATH": os.environ["PATH"], "LOG": str(tmp_path / "calls.log"), "ACTIVE": "active", **env},
    )


def calls(tmp_path: Path) -> list[str]:
    log = tmp_path / "calls.log"
    return log.read_text().splitlines() if log.exists() else []


def make_site(site: Path, marker: str) -> None:
    for sub in ("config", "data", "logs"):
        (site / sub).mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(site / "config" / "home-assistant_v2.db")
    conn.executescript(f"CREATE TABLE IF NOT EXISTS t(v TEXT); DELETE FROM t; INSERT INTO t VALUES ('{marker}');")
    conn.commit()
    conn.close()
    (site / "config" / "configuration.yaml").write_text(f"name: {marker}\n")
    (site / "data" / "state.json").write_text(f'"{marker}"\n')
    (site / "logs" / "home-assistant.log").write_text(f"{marker}\n")


def tree(tmp_path: Path) -> dict[str, Path]:
    paths = {name: tmp_path / name for name in ("site", "thread", "etc", "backups", "staging", "local")}
    make_site(paths["site"], "original")
    (paths["thread"]).mkdir()
    (paths["thread"] / "settings").write_text("thread-original\n")
    paths["etc"].mkdir()
    (paths["etc"] / "homeassistant.service").write_text("[Service]\n")
    (paths["etc"] / "homeassistant.yml").write_text("http: {}\n")
    return paths


def path_settings(p: dict[str, Path]) -> dict[str, Any]:
    site = p["site"]
    return {
        "config_path": str(site / "config"),
        "data_path": str(site / "data"),
        "logs_path": str(site / "logs"),
        "otbr_state_path": str(p["thread"]),
        "service_unit_path": str(p["etc"] / "homeassistant.service"),
        "traefik_config_path": str(p["etc"] / "homeassistant.yml"),
    }


def take_backup(p: dict[str, Path], tmp_path: Path, **extra: Any) -> Path:
    cfg = HomeAssistantBackupConfig(
        host_name="macmini", root=str(p["backups"]), fetch_local=False, **path_settings(p), **extra
    )
    result = backup(cfg)
    assert result.succeeded, result.error
    script, manifest, archive = split(result)
    done = run_script(script, "backup.sh", tmp_path)
    assert done.returncode == 0, done.stderr
    directory = p["backups"] / f"manual-{STAMP}"
    (directory / "metadata.yml").write_bytes(result.upload(f"{directory}/metadata.yml"))
    for command in (manifest, archive):
        done = subprocess.run(["bash", "-c", command], capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
    return directory


def test_backup_script_refuses_a_snapshot_directory_of_another_run(tmp_path: Path) -> None:
    p = tree(tmp_path)
    cfg = HomeAssistantBackupConfig(host_name="macmini", root=str(p["backups"]), fetch_local=False, **path_settings(p))
    result = backup(cfg)
    assert result.succeeded, result.error
    script, _, _ = split(result)
    # Another run with the same timestamp already owns this directory.
    other = p["backups"] / f"manual-{STAMP}"
    other.mkdir(parents=True)
    (other / "marker").write_text("other run\n")

    done = run_script(script, "backup.sh", tmp_path)

    assert done.returncode != 0
    assert [entry.name for entry in other.iterdir()] == ["marker"]
    assert (other / "marker").read_text() == "other run\n"


def restore_command(p: dict[str, Path], *, stamp: str = LATER, **extra: Any) -> str:
    cfg = HomeAssistantRestoreConfig(
        host_name="macmini",
        search_root=str(p["backups"]),
        staging_dir=str(p["staging"]),
        site_root=str(p["site"]),
        manage_matter_server=True,
        start_timeout=0,
        **path_settings(p),
        **extra,
    )
    result = restore(cfg, stamp)
    assert result.succeeded, result.error
    (command,) = result.executed_commands
    return command


def test_missing_data_aborts_before_creating_snapshot(tmp_path: Path) -> None:
    p = tree(tmp_path)
    shutil.rmtree(p["site"] / "data")
    cfg = HomeAssistantBackupConfig(host_name="macmini", root=str(p["backups"]), fetch_local=False, **path_settings(p))
    script, _, _ = split(backup(cfg))
    done = run_script(script, "backup.sh", tmp_path)
    assert done.returncode != 0
    assert str(p["site"] / "data") in done.stderr
    assert not p["backups"].exists()


@needs_restore_bash
@needs_gnu
@pytest.mark.parametrize("legacy", [False, True])
def test_restore_preserves_unconfirmed_empty_directories(tmp_path: Path, legacy: bool) -> None:
    p = tree(tmp_path)
    shutil.rmtree(p["thread"])
    matter = tmp_path / "matter"
    matter.mkdir()
    chip = tmp_path / "chip"
    chip.mkdir()
    (chip / ".settings").write_text("archived")
    settings = dict(matter_server_storage_path=str(matter), matter_server_chip_factory_dir=str(chip))
    (p["site"] / "data" / "state.json").unlink()

    directory = take_backup(p, tmp_path, **settings)
    archive = directory.with_suffix(".tar.gz")
    if legacy:
        (directory / "empty-directories").unlink(missing_ok=True)
        (directory / "thread").mkdir(exist_ok=True)
        with tarfile.open(archive, "w:gz") as packed:
            packed.add(directory, arcname=directory.name)
    else:
        assert not (directory / "thread").exists()
        assert set((directory / "empty-directories").read_text().splitlines()) == {"data", "matter-server"}
        assert "./empty-directories" in (directory / "manifest.sha256").read_text()

    p["thread"].mkdir()
    for dest in (p["thread"], matter, chip, p["site"] / "data"):
        (dest / "live").write_text("keep")
    (chip / ".settings").unlink()
    done = run_script(
        restore_command(p, archive=archive.name, validate_checksums=not legacy, **settings), "restore.sh", tmp_path
    )
    assert done.returncode == 0, done.stderr
    assert (p["thread"] / "live").read_text() == "keep"
    assert (matter / "live").exists() == legacy
    assert (p["site"] / "data" / "live").exists() == legacy
    assert not (chip / "live").exists()
    assert (chip / ".settings").read_text() == "archived"


@needs_restore_bash
def test_restore_rejects_copy_over_skipped_nested_thread(tmp_path: Path) -> None:
    p = tree(tmp_path)
    archive = preflight_archive(p)
    p["thread"] = p["site"] / "config" / "thread"
    p["thread"].mkdir()
    (p["thread"] / "state").touch()
    done = run_script(restore_command(p, archive=archive, validate_checksums=False), "restore.sh", tmp_path)
    assert done.returncode != 0
    assert "overlapping directory" in done.stderr
    assert (p["thread"] / "state").exists()
    assert calls(tmp_path) == []


@needs_restore_bash
def test_restore_creates_missing_site_with_skipped_nested_thread(tmp_path: Path) -> None:
    p = tree(tmp_path)
    archive = preflight_archive(p)
    shutil.rmtree(p["site"])
    p["thread"] = p["site"] / "config" / "thread"
    done = run_script(restore_command(p, archive=archive, validate_checksums=False), "restore.sh", tmp_path)
    assert done.returncode == 0, done.stderr
    assert (p["site"] / "logs").is_dir()
    assert (p["site"] / "data").is_dir()
    assert (p["site"] / "config" / "payload").is_file()


@needs_restore_bash
def test_rollback_removes_nested_thread_installed_by_parent_copy(tmp_path: Path) -> None:
    p = tree(tmp_path)
    archive = preflight_archive(p)
    snapshot = p["backups"] / "snapshot"
    archived_thread = snapshot / "config" / "thread"
    archived_thread.mkdir()
    (archived_thread / "state").write_text("archived")
    with tarfile.open(p["backups"] / archive, "w:gz") as packed:
        packed.add(snapshot, arcname=snapshot.name)
    p["thread"] = p["site"] / "config" / "thread"

    done = run_script(
        restore_command(
            p, archive=archive, validate_checksums=False, verify_http=True, health_forwarded_for="", health_retries=0
        ),
        "restore.sh",
        tmp_path,
        HTTP_STATUS="503",
        INSTALLED=str(p["thread"] / "state"),
    )
    assert done.returncode == 1
    assert (tmp_path / "calls.log.installed").read_text() == "archived"
    assert "rollback: complete" in done.stdout
    assert not p["thread"].exists()


@needs_restore_bash
@pytest.mark.parametrize("target", ["thread", "data", "logs"])
def test_failed_restore_preserves_writes_to_skipped_trees(tmp_path: Path, target: str) -> None:
    p = tree(tmp_path)
    archive = preflight_archive(p)
    dest = p["thread"] if target == "thread" else p["site"] / target
    if target == "logs":
        # Neither the archive nor the live site has logs; the restore creates them.
        shutil.rmtree(dest)
    written = dest / "new-state"
    done = run_script(
        restore_command(
            p, archive=archive, validate_checksums=False, verify_http=True, health_forwarded_for="", health_retries=0
        ),
        "restore.sh",
        tmp_path,
        HTTP_STATUS="503",
        TAMPER=str(written),
        TAMPER_REF=str(dest),
    )
    assert done.returncode == 1
    assert "rollback: complete" in done.stdout
    assert written.read_text() == "name: TAMPERED\n"


@needs_gnu
def test_backup_script_snapshots_state_and_excludes_the_live_database(tmp_path: Path) -> None:
    p = tree(tmp_path)
    (p["site"] / "config" / "home-assistant_v2.db-wal").write_text("live wal\n")
    (p["site"] / "config" / "home-assistant_v2.db-shm").write_text("live shm\n")

    directory = take_backup(p, tmp_path)

    assert (directory / "config" / "configuration.yaml").read_text() == "name: original\n"
    assert not (directory / "config" / "home-assistant_v2.db-wal").exists()
    assert not (directory / "config" / "home-assistant_v2.db-shm").exists()
    copy = sqlite3.connect(directory / "config" / "home-assistant_v2.db")
    assert copy.execute("SELECT v FROM t").fetchall() == [("original",)]
    copy.close()
    assert (directory / "data" / "state.json").exists()
    assert (directory / "logs" / "home-assistant.log").exists()
    assert (directory / "thread" / "settings").read_text() == "thread-original\n"
    assert (directory / "homeassistant.service").read_text() == "[Service]\n"
    assert (directory / "homeassistant.traefik.yml").read_text() == "http: {}\n"
    manifest = (directory / "manifest.sha256").read_text()
    assert "./metadata.yml" in manifest
    assert "./manifest.sha256" not in manifest
    with tarfile.open(p["backups"] / f"manual-{STAMP}.tar.gz") as tar:
        assert {name.split("/")[0] for name in tar.getnames()} == {f"manual-{STAMP}"}
    assert calls(tmp_path) == []


def preflight_archive(p: dict[str, Path], *, data: str = "directory", thread_symlink: bool = False) -> str:
    snapshot = p["backups"] / "snapshot"
    (snapshot / "config").mkdir(parents=True)
    if thread_symlink:
        empty = p["backups"].parent / "empty"
        empty.mkdir()
        (snapshot / "thread").symlink_to(empty)
    (snapshot / "config" / "payload").write_bytes(bytes(16384))
    (snapshot / "metadata.yml").write_text("host: macmini\ntimestamp: now\nconfig_path: config\ndata_path: data\n")
    if data == "directory":
        (snapshot / "data").mkdir()
    elif data == "file":
        (snapshot / "data").touch()
    elif data == "symlink":
        outside = p["backups"].parent / "outside"
        outside.mkdir()
        (snapshot / "data").symlink_to(outside)
    archive = snapshot.with_suffix(".tar.gz")
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(snapshot, arcname=snapshot.name)
    return archive.name


@pytest.mark.parametrize("low_space", ["staging", "site"])
@needs_restore_bash
def test_restore_checks_each_filesystem_at_the_point_of_use(tmp_path: Path, low_space: str) -> None:
    p = tree(tmp_path)
    archive = preflight_archive(p)
    # Free space covers the compressed file but not its unpacked payload.
    free = (p["backups"] / archive).stat().st_size
    assert free < 16384
    (tmp_path / "sitecustomize.py").write_text(
        "import os\nfrom pathlib import Path\nfrom types import SimpleNamespace\n"
        "def probe(path):\n"
        "    target = Path(path)\n"
        "    location = 'site' if target == Path(os.environ['SITE_PATH']) else 'staging'\n"
        "    with open(os.environ['LOG'], 'a') as log:\n"
        "        print(location, file=log)\n"
        "    free = int(os.environ['LOW_BYTES']) if location == os.environ['LOW_SPACE'] else 2**30\n"
        "    return SimpleNamespace(f_bavail=free, f_frsize=1)\n"
        "os.statvfs = probe\n"
    )
    tar = tmp_path / "tar"
    real_tar = shutil.which("tar")
    assert real_tar
    tar.write_text(f'#!/bin/sh\necho extract >> "$LOG"\nexec {shlex.quote(real_tar)} "$@"\n')
    tar.chmod(0o755)
    done = run_script(
        restore_command(p, archive=archive, dry_run=True, validate_checksums=False),
        "restore.sh",
        tmp_path,
        PATH=f"{tmp_path}:{os.environ['PATH']}",
        PYTHONPATH=str(tmp_path),
        SITE_PATH=str(p["site"]),
        LOW_SPACE=low_space,
        LOW_BYTES=str(free),
    )
    assert done.returncode == 1
    assert "INSUFFICIENT_DISK" in done.stderr
    assert str(p[low_space]) in done.stderr
    assert calls(tmp_path) == (["staging"] if low_space == "staging" else ["staging", "extract", "site"])
    assert list(p["staging"].iterdir()) == []


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("data", ["absent", "file", "symlink"])
@needs_restore_bash
def test_restore_requires_data_directory_before_service_calls(tmp_path: Path, dry_run: bool, data: str) -> None:
    p = tree(tmp_path)
    archive = preflight_archive(p, data=data)
    done = run_script(
        restore_command(p, archive=archive, validate_checksums=False, dry_run=dry_run), "restore.sh", tmp_path
    )
    assert done.returncode == 1
    assert "irectory 'data'" in done.stderr
    assert ("is missing" if data == "absent" else "symlink or not a directory") in done.stderr
    assert calls(tmp_path) == []
    assert not list(tmp_path.glob("site.pre-restore-*"))


@needs_restore_bash
def test_restore_rejects_a_symlinked_extra_directory_before_service_calls(tmp_path: Path) -> None:
    p = tree(tmp_path)
    # rsync --delete through the link would empty the live Thread state.
    archive = preflight_archive(p, thread_symlink=True)
    done = run_script(
        restore_command(p, archive=archive, validate_checksums=False, dry_run=True), "restore.sh", tmp_path
    )
    assert done.returncode == 1
    assert "Directory 'thread' in the backup snapshot is a symlink" in done.stderr
    assert calls(tmp_path) == []


@needs_restore_bash
def test_restore_sizes_an_archive_of_several_gzip_members(tmp_path: Path) -> None:
    p = tree(tmp_path)
    archive = p["backups"] / preflight_archive(p)
    raw = gzip.decompress(archive.read_bytes())
    # tar and gzip accept concatenated members; the size scan must too.
    archive.write_bytes(gzip.compress(raw[:1024]) + gzip.compress(raw[1024:]))
    done = run_script(
        restore_command(p, archive=archive.name, validate_checksums=False, dry_run=True), "restore.sh", tmp_path
    )
    assert done.returncode == 0, done.stderr
    assert "OK:" in done.stdout


@needs_restore_bash
def test_restore_dry_run_allows_missing_optional_directories(tmp_path: Path) -> None:
    p = tree(tmp_path)
    archive = preflight_archive(p)
    done = run_script(
        restore_command(p, archive=archive, validate_checksums=False, dry_run=True), "restore.sh", tmp_path
    )
    assert done.returncode == 0, done.stderr
    assert calls(tmp_path) == []


@needs_restore_bash
@needs_rsync
def test_restore_compares_file_contents(tmp_path: Path) -> None:
    p = tree(tmp_path)
    snapshot = p["backups"] / "snapshot"
    config = p["site"] / "config"
    write_restore_pair(snapshot / "config/configuration.yaml", config / "configuration.yaml")
    write_restore_pair(snapshot / "thread/settings", p["thread"] / "settings")
    (snapshot / "data").mkdir()
    (snapshot / "metadata.yml").write_text("host: macmini\ntimestamp: now\nconfig_path: config\ndata_path: data\n")
    archive = repack(snapshot)
    command = restore_command(p, archive=archive.name, validate_checksums=False)
    done = run_script(command, "restore.sh", tmp_path)

    assert done.returncode == 0, done.stderr
    assert (config / "configuration.yaml").read_bytes() == b"saved"
    assert (p["thread"] / "settings").read_bytes() == b"saved"
    assert (p["site"] / "logs/home-assistant.log").read_text() == "original\n"


@needs_gnu
def test_restore_script_puts_the_snapshot_back_and_starts_the_services(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    make_site(p["site"], "changed")
    (p["site"] / "config" / "new.yaml").write_text("x\n")
    (p["thread"] / "settings").write_text("thread-changed\n")
    (tmp_path / "calls.log").unlink(missing_ok=True)

    done = run_script(restore_command(p), "restore.sh", tmp_path, LOAD_STATE="loaded")

    assert done.returncode == 0, done.stderr + done.stdout
    assert (p["site"] / "config" / "configuration.yaml").read_text() == "name: original\n"
    assert not (p["site"] / "config" / "new.yaml").exists()
    db = sqlite3.connect(p["site"] / "config" / "home-assistant_v2.db")
    assert db.execute("SELECT v FROM t").fetchall() == [("original",)]
    db.close()
    assert (p["thread"] / "settings").read_text() == "thread-original\n"
    log = calls(tmp_path)
    assert log.index("systemctl stop homeassistant") < log.index("systemctl start otbr-agent")
    assert "systemctl stop matter-server" in log
    assert "systemctl stop otbr-agent" in log
    assert log[-2:] == ["systemctl start homeassistant", "systemctl is-active homeassistant"]
    assert f"chown_tree homeassistant homeassistant {p['site']}" in log
    # Staging and the safety snapshot are gone after success.
    assert list(p["staging"].iterdir()) == []
    assert not list(tmp_path.glob("site.pre-restore-*"))
    assert "completed" in done.stdout


def gps_database(site: Path, marker: str) -> sqlite3.Connection:
    """GPS Timeline's WAL database with an uncheckpointed row; the caller closes it."""

    (site / "config" / "gps_timeline").mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(site / "config" / "gps_timeline" / "gps_timeline.db")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.executescript(f"CREATE TABLE IF NOT EXISTS p(v TEXT); DELETE FROM p; INSERT INTO p VALUES ('{marker}');")
    conn.commit()
    return conn


def test_backup_covers_the_gps_timeline_database_by_default() -> None:
    cfg = HomeAssistantBackupConfig(host_name="macmini", fetch_local=False)
    assert cfg.config_sqlite_databases == ("gps_timeline/gps_timeline.db",)
    script, _, _ = split(backup(cfg))
    assert assignments(script)["CONFIG_DBS"] == "(gps_timeline/gps_timeline.db)"
    for bad in ("../x.db", "/abs.db", "a/../b.db", ".hidden/x.db", "a//b.db", "a/b.db/"):
        with pytest.raises(ValidationError):
            HomeAssistantBackupConfig(host_name="macmini", config_sqlite_databases=(bad,))


@needs_gnu
def test_backup_and_restore_handle_the_gps_timeline_wal_database(tmp_path: Path) -> None:
    p = tree(tmp_path)
    live = gps_database(p["site"], "original")
    gps = p["site"] / "config" / "gps_timeline"
    assert (gps / "gps_timeline.db-wal").stat().st_size > 0  # the row lives only in the WAL

    directory = take_backup(p, tmp_path)
    live.close()

    snapshot = directory / "config" / "gps_timeline"
    assert sorted(path.name for path in snapshot.iterdir()) == ["gps_timeline.db"]
    copy = sqlite3.connect(snapshot / "gps_timeline.db")
    assert copy.execute("SELECT v FROM p").fetchall() == [("original",)]
    copy.close()

    changed = gps_database(p["site"], "changed")
    changed.close()
    os.utime(gps / "gps_timeline.db", (1_000_000_000, 1_000_000_000))
    (gps / "gps_timeline.db-wal").write_bytes(b"stale wal")
    (gps / "gps_timeline.db-shm").write_bytes(b"stale shm")

    done = run_script(restore_command(p), "restore.sh", tmp_path, LOAD_STATE="loaded")

    assert done.returncode == 0, done.stderr + done.stdout
    # The restore's rsync --delete drops the stale sidecars with the database.
    assert sorted(path.name for path in gps.iterdir()) == ["gps_timeline.db"]
    db = sqlite3.connect(gps / "gps_timeline.db")
    assert db.execute("SELECT v FROM p").fetchall() == [("original",)]
    db.close()


@needs_gnu
def test_restore_script_reads_an_archive_whose_metadata_the_role_wrote(tmp_path: Path) -> None:
    p = tree(tmp_path)
    directory = take_backup(p, tmp_path)
    # The role's rendering: the extra_paths list lands on the key's line.
    (directory / "metadata.yml").write_text(
        'timestamp: "x"\nhost: "macmini"\nconfig_path: "c"\ndata_path: "d"\n'
        'extra_paths:  - name: "thread"\n    path: "/var/lib/thread"\nansible_user: ""\n'
    )
    with pytest.raises(yaml.YAMLError):
        yaml.safe_load((directory / "metadata.yml").read_text())
    (p["backups"] / f"manual-{STAMP}.tar.gz").unlink()
    subprocess.run(["tar", "-C", str(p["backups"]), "-czf", f"{directory}.tar.gz", directory.name], check=True)

    done = run_script(restore_command(p, validate_checksums=False), "restore.sh", tmp_path)

    assert done.returncode == 0, done.stderr


@needs_restore_bash
@pytest.mark.parametrize("failure", ["health", "stop", "copy", "deactivating"])
def test_restore_preserves_shutdown_state(tmp_path: Path, failure: str) -> None:
    p = tree(tmp_path)
    archive = preflight_archive(p)
    # Only a tree the archive contains is copied to the safety snapshot.
    (p["backups"] / "snapshot" / "thread").mkdir()
    (p["backups"] / "snapshot" / "thread" / "settings").write_text("archived\n")
    repack(p["backups"] / "snapshot")
    last_write = p["site"] / "config" / "configuration.yaml"
    thread = p["thread"] / "settings"
    if failure == "copy":
        # The external Thread copy succeeded. Leave the site copy half written.
        rsync = tmp_path / "rsync"
        rsync.write_text(
            '#!/usr/bin/env bash\ncase "$*" in *"/site/ "*)\n'
            '  touch "${!#}/partial"; echo "copy interrupted" >&2; exit 1 ;;\nesac\n'
            f'exec {shlex.quote(str(shutil.which("rsync")))} "$@"\n'
        )
        rsync.chmod(0o755)
    done = run_script(
        restore_command(
            p, archive=archive, validate_checksums=False, verify_http=True, health_retries=0, health_forwarded_for=""
        ),
        "restore.sh",
        tmp_path,
        PATH=f"{tmp_path}:{os.environ['PATH']}",
        STOP_WRITE=str(last_write),
        LOAD_STATE="loaded",
        INITIALLY_INACTIVE="otbr-agent",
        INITIAL_STOP_STATE="deactivating" if failure == "deactivating" else "inactive",
        INITIAL_START_STATE={"stop": "activating", "copy": "refreshing"}.get(failure, ""),
        FAIL_INITIAL_STOP="matter-server" if failure == "stop" else "",
        HTTP_STATUS="503",
    )
    assert done.returncode != 0
    if failure == "deactivating":
        assert "otbr-agent (deactivating)" in done.stderr
        assert last_write.read_text() == "name: original\n"
        assert not any(line.startswith(("systemctl start ", "systemctl stop ")) for line in calls(tmp_path))
        return
    assert last_write.read_text() == "shutdown\n"
    assert thread.read_text() == "thread-original\n"
    log = calls(tmp_path)
    starts = [line for line in log if line.startswith("systemctl start")]
    if failure == "health":
        assert "answered 503" in done.stderr
        assert "rollback: complete." in done.stdout
        assert starts == [
            "systemctl start otbr-agent",
            "systemctl start matter-server",
            "systemctl start homeassistant",
            "systemctl start matter-server",
            "systemctl start homeassistant",
        ]
    else:
        assert "rollback: not attempted." in done.stdout
        assert starts == ["systemctl start matter-server", "systemctl start homeassistant"]
        assert log.index("systemctl stop otbr-agent", log.index(starts[-1]))
        if failure == "stop":
            assert "systemctl stop otbr-agent" not in log[: log.index(starts[0])]
        else:
            assert "copy interrupted" in done.stderr
            safety = tmp_path / f"site.pre-restore-{LATER}"
            assert (safety / "partial").exists()
            assert not (p["site"] / "partial").exists()
            assert (tmp_path / f"{safety.name}.extra" / "dirs/thread/settings").read_text() == "thread-original\n"


@needs_restore_bash
@needs_rsync
def test_rollback_keeps_matter_stopped(tmp_path: Path) -> None:
    p = tree(tmp_path)
    archive = preflight_archive(p)
    done = run_script(
        restore_command(
            p, archive=archive, validate_checksums=False, verify_http=True, health_retries=0, health_forwarded_for=""
        ),
        "restore.sh",
        tmp_path,
        LOAD_STATE="loaded",
        INITIALLY_INACTIVE="matter-server",
        HTTP_STATUS="503",
    )

    assert done.returncode != 0
    assert "rollback: complete." in done.stdout
    log = calls(tmp_path)
    recovery = log[next(i for i, line in enumerate(log) if line.startswith("curl ")) :]
    starts = [line for line in recovery if line.startswith("systemctl start ")]
    assert starts == ["systemctl start otbr-agent", "systemctl start homeassistant"]
    assert "systemctl stop matter-server" in recovery[recovery.index(starts[-1]) :]


@needs_restore_bash
@pytest.mark.parametrize(
    ("states", "message"),
    [
        ({"HA_LOAD_STATE": "not-found", "LOAD_STATE": "loaded"}, "homeassistant is active without a unit file"),
        ({"HA_LOAD_STATE": "masked", "LOAD_STATE": "loaded"}, "cannot start homeassistant (LoadState masked)"),
        ({"LOAD_STATE": "not-found"}, "matter-server is active without a unit file"),
        ({"LOAD_STATE": "masked"}, "cannot start matter-server (LoadState masked)"),
    ],
)
def test_restore_refuses_a_unit_it_could_not_start_again(tmp_path: Path, states: dict[str, str], message: str) -> None:
    p = tree(tmp_path)
    archive = preflight_archive(p)
    done = run_script(
        restore_command(p, archive=archive, validate_checksums=False), "restore.sh", tmp_path, NO_ACCOUNT="1", **states
    )

    assert done.returncode != 0
    assert message in done.stderr
    assert not list(tmp_path.glob("site.pre-restore-*"))
    assert (p["site"] / "config" / "configuration.yaml").read_text() == "name: original\n"
    assert not any(
        line.startswith(("systemctl start ", "systemctl stop ", "groupadd ", "useradd ")) for line in calls(tmp_path)
    )


@needs_restore_bash
@needs_rsync
def test_restore_starts_a_unit_installed_outside_the_configured_path(tmp_path: Path) -> None:
    p = tree(tmp_path)
    archive = preflight_archive(p)
    (p["etc"] / "homeassistant.service").unlink()
    done = run_script(
        restore_command(p, archive=archive, validate_checksums=False), "restore.sh", tmp_path, HA_LOAD_STATE="loaded"
    )

    assert done.returncode == 0, done.stderr
    log = calls(tmp_path)
    assert log.index("systemctl stop homeassistant") < log.index("systemctl start homeassistant")


@pytest.mark.parametrize("failure", ["route", "otbr-agent", "none", "tampered"])
def test_rollback_cleanup_requires_every_step(tmp_path: Path, failure: str) -> None:
    p = tree(tmp_path)
    snapshot = tmp_path / "snapshot"
    make_site(snapshot, "archived-from-backup")
    (snapshot / "metadata.yml").write_text("timestamp: backup\nhost: macmini\nconfig_path: config\ndata_path: data\n")
    (snapshot / "homeassistant.service").write_text("[Service]\n# archived\n")
    (snapshot / "homeassistant.traefik.yml").write_text("http: {routers: {}}\n")
    p["backups"].mkdir()
    with tarfile.open(p["backups"] / "snapshot.tar.gz", "w:gz") as archive:
        archive.add(snapshot, arcname="snapshot")

    done = run_script(
        restore_command(
            p,
            archive="snapshot.tar.gz",
            validate_checksums=False,
            cleanup_after_rollback=True,
            restore_system_files=True,
            verify_http=True,
            health_forwarded_for="",
            health_retries=0,
        ),
        "restore.sh",
        tmp_path,
        LOAD_STATE="loaded",
        HTTP_STATUS="503",
        LOCK_ROLLBACK_ROUTE="1" if failure == "route" else "",
        FAIL_ROLLBACK_START=failure if failure == "otbr-agent" else "",
        INSTALLED=str(p["site"] / "config" / "configuration.yaml"),
        **(
            {
                "TAMPER": str(p["site"] / "config" / "configuration.yaml"),
                "TAMPER_REF": str(tmp_path / f"site.pre-restore-{LATER}" / "config" / "configuration.yaml"),
            }
            if failure == "tampered"
            else {}
        ),
    )

    assert done.returncode == 1
    assert "answered 503" in done.stderr
    assert (tmp_path / "calls.log.installed").read_text() == "name: archived-from-backup\n"
    assert (p["site"] / "config" / "configuration.yaml").read_text() == "name: original\n"
    assert calls(tmp_path)[-4:] == [
        "systemctl start matter-server",
        "systemctl is-active matter-server",
        "systemctl start homeassistant",
        "systemctl is-active homeassistant",
    ]
    route = p["etc"] / "homeassistant.yml"
    assert route.read_text() == ("http: {routers: {}}\n" if failure == "route" else "http: {}\n")
    if failure in ("none", "tampered"):
        assert "rollback: complete." in done.stdout
        assert not list(tmp_path.glob("site.pre-restore-*"))
    else:
        step = f"restore {route}" if failure == "route" else "start otbr-agent"
        assert f"Rollback incomplete: {step}" in done.stderr
        assert "rollback: incomplete." in done.stdout
        safety = tmp_path / f"site.pre-restore-{LATER}"
        assert (safety / "config" / "configuration.yaml").read_text() == "name: original\n"
        assert (tmp_path / f"{safety.name}.extra" / "system" / route.name).read_text() == "http: {}\n"


def test_rollback_leaves_the_state_of_a_unit_that_refused_to_stop(tmp_path: Path) -> None:
    p = tree(tmp_path)
    snapshot = tmp_path / "snapshot"
    make_site(snapshot, "archived-from-backup")
    (snapshot / "metadata.yml").write_text("timestamp: backup\nhost: macmini\nconfig_path: config\ndata_path: data\n")
    p["backups"].mkdir()
    with tarfile.open(p["backups"] / "snapshot.tar.gz", "w:gz") as archive:
        archive.add(snapshot, arcname="snapshot")

    done = run_script(
        restore_command(
            p,
            archive="snapshot.tar.gz",
            validate_checksums=False,
            cleanup_after_rollback=True,
            verify_http=True,
            health_forwarded_for="",
            health_retries=0,
        ),
        "restore.sh",
        tmp_path,
        LOAD_STATE="loaded",
        HTTP_STATUS="503",
        FAIL_ROLLBACK_STOP="homeassistant",
    )

    assert done.returncode == 1
    assert "Rollback incomplete: stop homeassistant" in done.stderr
    assert f"Rollback incomplete: restore {p['site']} skipped" in done.stderr
    assert "rollback: incomplete." in done.stdout
    # The running writer's files stay as the restore left them; the snapshot stays.
    assert (p["site"] / "config" / "configuration.yaml").read_text() == "name: archived-from-backup\n"
    safety = tmp_path / f"site.pre-restore-{LATER}"
    assert (safety / "config" / "configuration.yaml").read_text() == "name: original\n"
    assert (tmp_path / f"{safety.name}.extra").is_dir()
    # The independent steps still ran: the starts follow the rollback's refused stop.
    log = calls(tmp_path)
    rollback = len(log) - 1 - log[::-1].index("systemctl stop homeassistant")
    starts = [line for line in log[rollback:] if line.startswith("systemctl start ")]
    assert starts == ["systemctl start otbr-agent", "systemctl start matter-server", "systemctl start homeassistant"]


@pytest.mark.parametrize("held", ["homeassistant", "otbr-agent", "matter-server"])
def test_rollback_copies_no_state_back_while_any_unit_runs(tmp_path: Path, held: str) -> None:
    p = tree(tmp_path)
    snapshot = tmp_path / "snapshot"
    make_site(snapshot, "archived-from-backup")
    (snapshot / "thread").mkdir()
    (snapshot / "thread" / "settings").write_text("thread-from-backup\n")
    (snapshot / "metadata.yml").write_text("timestamp: backup\nhost: macmini\nconfig_path: config\ndata_path: data\n")
    p["backups"].mkdir()
    with tarfile.open(p["backups"] / "snapshot.tar.gz", "w:gz") as archive:
        archive.add(snapshot, arcname="snapshot")

    done = run_script(
        restore_command(
            p,
            archive="snapshot.tar.gz",
            validate_checksums=False,
            verify_http=True,
            health_forwarded_for="",
            health_retries=0,
        ),
        "restore.sh",
        tmp_path,
        LOAD_STATE="loaded",
        HTTP_STATUS="503",
        FAIL_ROLLBACK_STOP=held,
    )

    assert done.returncode == 1
    assert f"Rollback incomplete: stop {held}" in done.stderr
    assert f"Rollback incomplete: restore {p['site']} skipped" in done.stderr
    assert (p["site"] / "config" / "configuration.yaml").read_text() == "name: archived-from-backup\n"
    # The Thread directory may hold (or lie in) the running unit's state too.
    assert f"Rollback incomplete: restore {p['thread']} skipped" in done.stderr
    assert (p["thread"] / "settings").read_text() == "thread-from-backup\n"


def test_rollback_keeps_thread_state_nested_in_separate_matter_storage(tmp_path: Path) -> None:
    p = tree(tmp_path)
    aux = tmp_path / "aux"
    p["thread"] = aux / "thread"
    p["thread"].mkdir(parents=True)
    (p["thread"] / "settings").write_text("thread-original\n")
    snapshot = tmp_path / "snapshot"
    make_site(snapshot, "archived-from-backup")
    for sub in ("thread", "matter-server"):
        (snapshot / sub).mkdir()
        (snapshot / sub / "state").touch()
    (snapshot / "matter-server" / "thread").mkdir()
    (snapshot / "matter-server" / "thread" / "settings").touch()
    (snapshot / "metadata.yml").write_text("timestamp: backup\nhost: macmini\nconfig_path: config\ndata_path: data\n")
    p["backups"].mkdir()
    with tarfile.open(p["backups"] / "snapshot.tar.gz", "w:gz") as archive:
        archive.add(snapshot, arcname="snapshot")
    live = p["thread"] / "written-during-verification"

    done = run_script(
        restore_command(
            p,
            archive="snapshot.tar.gz",
            validate_checksums=False,
            verify_http=True,
            health_forwarded_for="",
            health_retries=0,
            matter_server_storage_path=str(aux),
        ),
        "restore.sh",
        tmp_path,
        LOAD_STATE="loaded",
        HTTP_STATUS="503",
        FAIL_ROLLBACK_STOP="otbr-agent",
        TAMPER=str(live),
        TAMPER_REF=str(p["thread"] / "settings"),
    )

    assert done.returncode == 1
    assert "Rollback incomplete: stop otbr-agent" in done.stderr
    assert f"Rollback incomplete: restore {aux} skipped" in done.stderr
    # The running Thread agent's new file, absent from the safety snapshot, survives.
    assert live.read_text() == "name: TAMPERED\n"


@needs_gnu
def test_restore_script_rolls_back_everything_it_overwrote(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    make_site(p["site"], "current")
    (p["thread"] / "settings").write_text("thread-current\n")
    (p["etc"] / "homeassistant.yml").unlink()
    # Same bytes as the archived unit, but a mode the restore's copy changes.
    (p["etc"] / "homeassistant.service").chmod(0o600)
    (tmp_path / "calls.log").unlink(missing_ok=True)

    # HTTP verification fails after the copy.
    done = run_script(
        restore_command(p, restore_system_files=True, verify_http=True, health_retries=0, health_forwarded_for=""),
        "restore.sh",
        tmp_path,
        HTTP_STATUS="503",
        LOAD_STATE="loaded",
    )

    assert done.returncode == 1
    assert "Rollback completed" in done.stdout
    assert (p["site"] / "config" / "configuration.yaml").read_text() == "name: current\n"
    assert (p["thread"] / "settings").read_text() == "thread-current\n"
    assert (p["etc"] / "homeassistant.service").stat().st_mode & 0o777 == 0o600
    # The route did not exist before the restore, so the rollback removes it again.
    assert not (p["etc"] / "homeassistant.yml").exists()
    log = calls(tmp_path)
    assert [line for line in log if line.startswith("systemctl start ")][-3:] == [
        "systemctl start otbr-agent",
        "systemctl start matter-server",
        "systemctl start homeassistant",
    ]
    # The role keeps the safety snapshot after a rollback (cleanup_after_rollback false).
    assert sorted(path.name.endswith(".extra") for path in tmp_path.glob("site.pre-restore-*")) == [False, True]
    assert list(p["staging"].iterdir()) == []


@needs_gnu
@pytest.mark.parametrize("file_present", [False, True])
def test_rollback_recovers_files_when_systemd_has_no_unit(tmp_path: Path, file_present: bool) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    # Fail the data copy after config was restored. Safety and rollback copies
    # use different source paths and still run the real rsync.
    rsync = tmp_path / "rsync"
    rsync.write_text(
        '#!/bin/sh\ncase "$*" in *"/staging/"*"/data/ "*) echo "data copy failed" >&2; exit 1 ;; esac\n'
        f'exec {shlex.quote(str(shutil.which("rsync")))} "$@"\n'
    )
    rsync.chmod(0o755)
    make_site(p["site"], "current")
    if not file_present:
        (p["etc"] / "homeassistant.service").unlink()

    stubs = {
        "SYSTEMCTL_STOP_FAILS": "1",
        "HA_LOAD_STATE": "not-found",
        "INITIALLY_INACTIVE": "homeassistant",
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
    }
    done = run_script(restore_command(p, validate_checksums=False), "restore.sh", tmp_path, **stubs)

    assert done.returncode == 1
    assert "data copy failed" in done.stderr
    assert "Rollback completed" in done.stdout
    assert (p["site"] / "config" / "configuration.yaml").read_text() == "name: current\n"
    assert "systemctl start homeassistant" not in calls(tmp_path)


@needs_gnu
def test_restore_refuses_a_linked_staging_directory(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    target = tmp_path / "elsewhere"
    target.mkdir()
    p["staging"].symlink_to(target)

    done = run_script(restore_command(p, dry_run=True), "restore.sh", tmp_path)

    assert done.returncode == 1
    assert "not a plain directory" in done.stderr
    assert list(target.iterdir()) == []


@needs_gnu
def test_restore_dry_run_validates_and_changes_nothing(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    make_site(p["site"], "current")

    done = run_script(restore_command(p, dry_run=True), "restore.sh", tmp_path)

    assert done.returncode == 0, done.stderr
    assert (p["site"] / "config" / "configuration.yaml").read_text() == "name: current\n"
    assert calls(tmp_path) == []
    assert not list(tmp_path.glob("site.pre-restore-*"))
    assert list(p["staging"].iterdir()) == []


# "odd  .": its manifest line ends in "  ./manifest.sha256" like the root entry the
# restore skips. "bad\xff": invalid UTF-8, which GNU grep treats as binary in a UTF-8 locale.
@needs_gnu
@pytest.mark.parametrize("name", ["odd  .", os.fsdecode(b"bad\xff"), "nul", "malformed"])
def test_restore_checks_every_nested_manifest_entry(tmp_path: Path, name: str) -> None:
    p = tree(tmp_path)
    nested = p["site"] / "data" / name / "manifest.sha256"
    nested.parent.mkdir()
    nested.write_text("original\n")
    directory = take_backup(p, tmp_path)
    record = b"  ./data/" + os.fsencode(name) + b"/manifest.sha256\n"
    assert record in (directory / "manifest.sha256").read_bytes()

    (directory / "data" / name / "manifest.sha256").write_text("tampered\n")
    if name == "malformed":
        # Without --strict, sha256sum skips an improperly formatted record with a warning.
        manifest = directory / "manifest.sha256"
        lines = manifest.read_bytes().splitlines(keepends=True)
        manifest.write_bytes(b"".join(b"g" + line[1:] if line.endswith(record) else line for line in lines))
    if name == "nul":
        # sha256sum would cut this name at the NUL and check the intact data/state.json instead.
        manifest = directory / "manifest.sha256"
        lines = manifest.read_bytes().splitlines(keepends=True)
        intact = next(line for line in lines if line.endswith(b"  ./data/state.json\n"))
        forged = intact[:-1] + b"\0" + record[2:]
        manifest.write_bytes(b"".join(forged if line.endswith(record) else line for line in lines))
    (p["backups"] / f"manual-{STAMP}.tar.gz").unlink()
    subprocess.run(["tar", "-C", str(p["backups"]), "-czf", f"{directory}.tar.gz", directory.name], check=True)
    done = run_script(restore_command(p), "restore.sh", tmp_path, LC_ALL="C.UTF-8")
    assert done.returncode == 1
    assert calls(tmp_path) == []


@needs_gnu
def test_restore_refuses_an_archive_of_another_host_or_with_a_bad_checksum(tmp_path: Path) -> None:
    p = tree(tmp_path)
    directory = take_backup(p, tmp_path)

    other = restore_command(p).replace("HOST_NAME=macmini", "HOST_NAME=studio")
    done = run_script(other, "restore.sh", tmp_path)
    assert done.returncode == 1
    assert "does not match current inventory host studio" in done.stderr

    (directory / "data" / "state.json").write_text("tampered\n")
    (p["backups"] / f"manual-{STAMP}.tar.gz").unlink()
    subprocess.run(["tar", "-C", str(p["backups"]), "-czf", f"{directory}.tar.gz", directory.name], check=True)
    done = run_script(restore_command(p), "restore.sh", tmp_path)
    assert done.returncode == 1
    assert calls(tmp_path) == []
    assert list(p["staging"].iterdir()) == []


@needs_restore_bash
@pytest.mark.parametrize("holder", ["backup", "rollback"])
def test_concurrent_homeassistant_runs(tmp_path: Path, holder: str) -> None:
    p = tree(tmp_path)
    archive = preflight_archive(p)
    settings: dict[str, Any] = {"archive": archive, "validate_checksums": False, "check_disk_space": False}
    cfg = HomeAssistantBackupConfig(
        host_name="macmini", root=str(p["backups"]), fetch_local=False, use_sqlite_backup=False, **path_settings(p)
    )
    if holder == "backup":
        command, _, _ = split(backup(cfg))
        body = "backup.sh"
        # Pause just before the last live source (the route) is copied.
        stubs = 'copy_file() { if [[ $4 == "$ROUTE" ]]; then pause_copy; fi; cp "$4" "$5"; }\n'
    else:
        command = restore_command(p, verify_http=True, health_retries=0, **settings)
        body = "restore.sh"
        stubs = 'rsync() { if [[ " $* " == *" $safety/ $SITE/ " ]]; then pause_copy; fi; command rsync "$@"; }\n'
    ready = tmp_path / "ready"
    stubs += 'pause_copy() { if [[ ! -e "$READY" ]]; then touch "$READY"; read -r -t 30; fi; }\n'
    with subprocess.Popen(
        ["bash", "-c", stubbed_script(command, body, tmp_path, stubs)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={
            "PATH": os.environ["PATH"],
            "LOG": str(tmp_path / "holder.log"),
            "ACTIVE": "active",
            "HTTP_STATUS": "503",
            "READY": str(ready),
            "ROUTE": str(p["etc"] / "homeassistant.yml"),
        },
    ) as proc:
        try:
            deadline = time.monotonic() + 10
            while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert ready.exists(), proc.communicate(timeout=1) if proc.poll() is not None else "copy did not pause"
            other_stamp = "20261103T140000"
            other_backup, _, _ = split(backup(cfg, stamp=other_stamp))
            other_restore = restore_command(p, stamp=other_stamp, **settings)
            for contender, script in [(other_backup, "backup.sh"), (other_restore, "restore.sh")]:
                refused = run_script(contender, script, tmp_path)
                assert refused.returncode != 0
                assert "retry after the active run finishes" in refused.stderr
            assert not (p["backups"] / f"manual-{other_stamp}").exists()
            assert calls(tmp_path) == []
            dry = run_script(restore_command(p, dry_run=True, **settings), "restore.sh", tmp_path)
            assert dry.returncode == 0, dry.stderr
            if holder == "backup":
                proc.terminate()
            out, err = proc.communicate(input="continue\n", timeout=10)
            assert proc.returncode != 0
            if holder == "rollback":
                assert "rollback: complete" in out, err
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
    retry = run_script(other_restore, "restore.sh", tmp_path)
    assert retry.returncode == 0, retry.stderr


@needs_restore_bash
@pytest.mark.parametrize("case", ["large-tie", "explicit", "empty", "search-error"])
def test_restore_archive_selection(tmp_path: Path, case: str) -> None:
    paths = tree(tmp_path)
    archive = paths["backups"] / preflight_archive(paths)
    name = archive_selection(archive, case)
    done = run_script(
        restore_command(paths, archive=name, validate_checksums=False, dry_run=True), "restore.sh", tmp_path
    )
    check_archive_selection(done, case)
    assert calls(tmp_path) == []
