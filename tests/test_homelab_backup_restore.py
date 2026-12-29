"""homelab backup and restore: planned operations and the host scripts end to end."""

from __future__ import annotations

import hashlib
import os
import shlex
import shutil
import sqlite3
import subprocess
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from ops_deploy.services.homelab import (
    HomelabBackupConfig,
    HomelabRestoreConfig,
    deploy_homelab_backup,
    deploy_homelab_restore,
)
from ops_deploy.services.homelab.backup_restore import FILES, backup_metadata
from ops_deploy.testing import FakeRun, run_deploy_fake
from tests.lifecycle_scripts import (
    SQLITE_READER,
    assert_archived_commit,
    assignments,
    calls,
    check_archive_publication,
    committed_wal,
    lock_stub,
    needs_gnu,
    needs_rsync,
    needs_sqlite,
    repack,
    run_script,
    write_restore_pair,
)
from tests.sqlite_restore_archive import ERROR_ROWS, NO_SQLITE, make_archive

STAMP = "20261104T120000"
LATER = "20261104T130000"
SITE = "/home/homelab/site"


def backup(cfg: HomelabBackupConfig) -> FakeRun:
    return run_deploy_fake(deploy_homelab_backup, cfg, responses={"date +%Y%m%dT%H%M%S": [STAMP]})


def restore(cfg: HomelabRestoreConfig) -> FakeRun:
    return run_deploy_fake(deploy_homelab_restore, cfg, responses={"date +%Y%m%dT%H%M%S": [LATER]})


# -- planned operations ---------------------------------------------------------


def test_archive_publication(tmp_path: Path) -> None:
    cfg = HomelabBackupConfig(host_name="macmini", root=str(tmp_path), fetch_local=False)
    result = backup(cfg)
    assert result.succeeded, result.error
    check_archive_publication(result.executed_commands[-1], tmp_path, f"manual-{STAMP}")


def test_backup_plans_the_role_steps(tmp_path: Path) -> None:
    cfg = HomelabBackupConfig(host_name="macmini", local_dir=tmp_path / "local", ops_library_version="2.60.0")

    result = backup(cfg)

    assert result.succeeded, result.error
    script = result.executed_commands[0]
    values = assignments(script)
    assert values["DIR"] == f"/opt/backups/homelab/manual-{STAMP}"
    assert values["DB"] == f"{SITE}/db.sqlite3"
    assert values["SQLITE_ATTEMPTS"] == "4"
    assert values["DIRS"] == (f"(1:{SITE}/staticfiles:static 1:{SITE}/media:media 0:{SITE}/cache:cache)")
    assert values["COPIES"] == (
        f"(1:{SITE}/.env:env/.env 1:/etc/systemd/system/homelab.service:configs/homelab.service "
        "1:/etc/traefik/dynamic/homelab.yml:configs/traefik.yml)"
    )
    assert values["GIT_CHECK"] == "1"
    assert "homelab backup | Fetch the backup archive" in result.changed_ops
    assert (tmp_path / "local").stat().st_mode & 0o777 == 0o700


def test_backup_refuses_a_host_without_the_site(tmp_path: Path) -> None:
    cfg = HomelabBackupConfig(
        host_name="macmini", site_path=str(tmp_path / "absent"), root=str(tmp_path / "backup"), fetch_local=False
    )
    done = run_backup(backup(cfg).executed_commands[0], tmp_path)
    assert done.returncode != 0
    assert "must exist on the target host" in done.stderr
    assert not Path(cfg.root).exists()


def test_backup_retention_records_and_prunes() -> None:
    cfg = HomelabBackupConfig(
        host_name="macmini", required_mount="/opt/backups", retain_count=3, retain_days=14, fetch_local=False
    )

    result = backup(cfg)

    assert result.succeeded, result.error
    values = assignments(result.executed_commands[0])
    assert values["REQUIRED_MOUNT"] == "/opt/backups"
    assert values["RECORD"] == "1"
    assert any("prune_snapshots /opt/backups/homelab 3" in c for c in result.executed_commands)


def test_backup_metadata_matches_the_role_template() -> None:
    cfg = HomelabBackupConfig(host_name="macmini", ops_library_version="2.60.0")

    text = backup_metadata(cfg, stamp=STAMP, commit="unknown", sqlite_mode="hot")

    assert text.startswith(f'slug: "homelab"\ntimestamp: "{STAMP}"\nhost: "macmini"\n')
    assert "include_cache: False\ninclude_env: True\n" in text
    assert yaml.safe_load(text) == {
        "slug": "homelab",
        "timestamp": STAMP,
        "host": "macmini",
        "ops_library_version": "2.60.0",
        "source_commit": "unknown",
        "sqlite_mode": "hot",
        "include_static": True,
        "include_media": True,
        "include_cache": False,
        "include_env": True,
        "include_systemd": True,
        "include_traefik": True,
        "site_path": SITE,
        "database_path": f"{SITE}/db.sqlite3",
        "static_root": f"{SITE}/staticfiles",
        "media_root": f"{SITE}/media",
        "cache_dir": f"{SITE}/cache",
        "env_file": f"{SITE}/.env",
    }


def test_restore_runs_one_labelled_script() -> None:
    cfg = HomelabRestoreConfig(host_name="macmini", archive="manual-1.tar.gz")

    result = restore(cfg)

    assert result.succeeded, result.error
    (command,) = result.executed_commands
    values = assignments(command)
    assert values["ARCHIVE"] == "manual-1.tar.gz"
    assert values["REQUIRED_FIELDS"] == "(slug timestamp host)"
    assert values["HEALTH_URL"] == "http://127.0.0.1:10010/admin/"
    assert values["SAFETY_DELETE"] == "0"
    assert result.changed_ops == ["homelab restore | Restore homelab"]
    dry = restore(cfg.model_copy(update={"dry_run": True}))
    assert dry.changed_ops == ["homelab restore | Restore homelab (dry run)"]


@pytest.mark.parametrize("archive", ["../x.tar.gz", "/opt/backups/homelab/a.tar.gz", "a b.tar.gz", "x"])
def test_restore_archive_must_be_a_name_below_the_root(archive: str) -> None:
    with pytest.raises(ValidationError):
        HomelabRestoreConfig(host_name="m", archive=archive)


@pytest.mark.parametrize("path", ["/tmp/x/", "/tmp/./x", "/tmp//x", "/tmp/../etc", "/", "//tmp/x"])
@pytest.mark.parametrize("field", ["staging_dir", "site_path", "media_root"])
def test_restore_paths_must_be_canonical(field: str, path: str) -> None:
    with pytest.raises(ValidationError):
        HomelabRestoreConfig.model_validate({"host_name": "m", field: path})


def test_restore_staging_must_lie_below_the_required_mount() -> None:
    with pytest.raises(ValidationError):
        HomelabRestoreConfig(host_name="m", required_mount="/opt/backups")
    ok = HomelabRestoreConfig(host_name="m", required_mount="/opt/backups", staging_dir="/opt/backups/homelab/.w")
    assert ok.staging_dir == "/opt/backups/homelab/.w"


# -- the host scripts -----------------------------------------------------------


def make_site(site: Path, marker: str) -> None:
    for sub in ("staticfiles", "media/services/logos", "cache"):
        (site / sub).mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(site / "db.sqlite3")
    conn.executescript(f"CREATE TABLE IF NOT EXISTS t(v TEXT); DELETE FROM t; INSERT INTO t VALUES ('{marker}');")
    conn.commit()
    conn.close()
    (site / ".env").write_text(f"MARKER={marker}\n")
    (site / "staticfiles" / "app.css").write_text(f"/* {marker} */\n")
    (site / "media" / "services" / "logos" / "logo.png").write_text(f"{marker}\n")


def tree(tmp_path: Path) -> dict[str, Path]:
    paths = {name: tmp_path / name for name in ("site", "etc", "backups", "staging")}
    make_site(paths["site"], "original")
    paths["etc"].mkdir()
    (paths["etc"] / "homelab.service").write_text("[Service]\n")
    (paths["etc"] / "homelab.yml").write_text("http: {}\n")
    return paths


def site_settings(p: dict[str, Path]) -> dict[str, Any]:
    return {
        "site_path": str(p["site"]),
        "systemd_unit_path": str(p["etc"] / "homelab.service"),
        "traefik_config_path": str(p["etc"] / "homelab.yml"),
    }


def take_backup(p: dict[str, Path], tmp_path: Path, *, stubs: str = "", stamp: str = STAMP, **extra: Any) -> Path:
    cfg = HomelabBackupConfig(
        host_name="macmini",
        root=str(p["backups"]),
        fetch_local=False,
        ops_library_version="2.60.0",
        **site_settings(p),
        **extra,
    )
    result = run_deploy_fake(
        deploy_homelab_backup,
        cfg,
        responses={"date +%Y%m%dT%H%M%S": [stamp]},
    )
    assert result.succeeded, result.error
    done = run_backup(result.executed_commands[0], tmp_path, stubs=stubs)
    assert done.returncode == 0, done.stderr
    if cfg.create_archive:
        subprocess.run(
            ["sh", "-c", result.executed_commands[1]], check=True, env={**os.environ, "COPYFILE_DISABLE": "1"}
        )
    return p["backups"] / f"manual-{stamp}"


def restore_command(p: dict[str, Path], **extra: Any) -> str:
    settings = {"ops_library_version": "2.60.0", "healthcheck_delay": 0, **site_settings(p), **extra}
    cfg = HomelabRestoreConfig(
        host_name="macmini", search_root=str(p["backups"]), staging_dir=str(p["staging"]), **settings
    )
    result = restore(cfg)
    assert result.succeeded, result.error
    (command,) = result.executed_commands
    # Redirect the host's /run lock into the fixture's private directory.
    return command.replace("RESTORE_LOCK=/run/", f"RESTORE_LOCK={shlex.quote(str(p['site'].parent))}/")


def pack_minimal_payload(payload: Path) -> Path:
    manifest = payload / "manifest.sha256"
    files = sorted(path for path in payload.rglob("*") if path != manifest and path.is_file())
    manifest.write_text(
        "".join(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  ./{path.relative_to(payload)}\n" for path in files)
    )
    return repack(payload)


def minimal_archive(p: dict[str, Path]) -> Path:
    payload = p["backups"] / "manual"
    payload.mkdir(parents=True)
    (payload / "metadata.yml").write_text('slug: "homelab"\ntimestamp: now\nhost: m\nops_library_version: "2.60.0"\n')
    return pack_minimal_payload(payload)


def run_backup(command: str, tmp_path: Path, *, stubs: str = "") -> subprocess.CompletedProcess[str]:
    command = command.replace("RESTORE_LOCK=/run/", f"RESTORE_LOCK={shlex.quote(str(tmp_path))}/")
    return run_script(command, FILES / "backup.sh", tmp_path, stubs=lock_stub() + SQLITE_READER + stubs)


def run_restore(command: str, tmp_path: Path, *, stubs: str = "", **env: str) -> subprocess.CompletedProcess[str]:
    """The planned restore with the lock fallback, so writing restores run without util-linux too."""
    return run_script(command, FILES / "restore.sh", tmp_path, stubs=lock_stub() + stubs, **env)


def test_restore_refuses_an_existing_pre_restore_copy_before_any_service_call(tmp_path: Path) -> None:
    p = tree(tmp_path)
    archive = minimal_archive(p)
    command = restore_command(p, archive=archive.name)
    earlier = tmp_path / f"site.pre-restore-{assignments(command)['STAMP']}"
    earlier.mkdir()
    (earlier / ".env").write_text("MARKER=earlier\n")

    done = run_restore(command, tmp_path)

    assert done.returncode == 1
    assert "refusing to overwrite a pre-restore copy" in done.stderr
    assert calls(tmp_path) == []
    assert (earlier / ".env").read_text() == "MARKER=earlier\n"
    assert (p["site"] / ".env").read_text() == "MARKER=original\n"


@pytest.mark.parametrize(("state", "start_fails"), [("active", False), ("active", True), ("inactive", False)])
def test_restore_partial_snapshot_preserves_the_original_site(tmp_path: Path, state: str, start_fails: bool) -> None:
    p = tree(tmp_path)
    archive = minimal_archive(p)
    command = restore_command(p, archive=archive.name, safe_snapshot_delete=True)
    stubs = """
systemctl() {
    echo "$1" >>"$LOG"
    case $1 in is-active) echo "$STATE"; [ "$STATE" = active ] || return 3;; start) [ "$START_FAILS" = 0 ];; esac
}
rsync() { cp "$SITE/.env" "${@: -1}"; echo "No space left on device" >&2; return 23; }
"""
    done = run_restore(command, tmp_path, stubs=stubs, STATE=state, START_FAILS=str(int(start_fails)))

    assert done.returncode == 23
    assert "No space left on device" in done.stderr
    assert calls(tmp_path) == ["is-active", "stop"] + (["start"] if state == "active" else [])
    assert ("Failed to start homelab" in done.stderr) == start_fails
    (partial,) = tmp_path.glob("site.pre-restore-*")
    assert partial.suffix == ".incomplete"
    assert f"Incomplete pre-restore copy at {partial}" in done.stderr
    assert "database and .env included" not in done.stderr
    assert (partial / ".env").read_text() == (p["site"] / ".env").read_text() == "MARKER=original\n"
    assert not (partial / "db.sqlite3").exists()


@pytest.mark.parametrize(
    ("event", "code"),
    [
        ("kill -HUP $PPID", 129),
        ("kill -INT $PPID", 130),
        ("kill -TERM $PPID", 143),
        ('mkdir "${2%.incomplete/}"; touch "${2%.incomplete/}/other"', 1),
        ('mkdir "${2%.incomplete/}"', 1),
    ],
)
def test_restore_interrupted_copy_or_taken_name_restarts_the_service(tmp_path: Path, event: str, code: int) -> None:
    """The copy itself succeeds: the signal reaches only the script, or its final name appears meanwhile."""
    p = tree(tmp_path)
    archive = minimal_archive(p)
    stubs = f"rsync() {{ bash -c '{event}' copy \"${{@: -2}}\"; }}\n"
    done = run_restore(restore_command(p, archive=archive.name, safe_snapshot_delete=True), tmp_path, stubs=stubs)

    assert done.returncode == code, done.stderr
    assert calls(tmp_path) == [f"systemctl {action} homelab" for action in ("is-active", "stop", "start")]
    assert "database and .env included" not in done.stderr
    taken = [path for path in tmp_path.glob("site.pre-restore-*") if path.suffix != ".incomplete"]
    assert [[child.name for child in path.iterdir()] for path in taken] == (
        [["other"] if "touch" in event else []] if code == 1 else []
    )


def test_restore_unknown_service_stops_before_snapshot(tmp_path: Path) -> None:
    p = tree(tmp_path)
    archive = minimal_archive(p)
    stubs = 'systemctl() { echo "$1" >>"$LOG"; echo inactive; return 4; }\n'
    done = run_restore(restore_command(p, archive=archive.name), tmp_path, stubs=stubs)

    assert done.returncode != 0
    assert "Cannot determine activity of homelab (status=4" in done.stderr
    assert calls(tmp_path) == ["is-active"]
    assert not list(tmp_path.glob("site.pre-restore-*"))


@needs_rsync
def test_restore_live_write_failure_keeps_complete_snapshot_and_service_stopped(tmp_path: Path) -> None:
    p = tree(tmp_path)
    archive = minimal_archive(p)
    payload = archive.parent / "manual"
    (payload / "env").mkdir()
    (payload / "env/.env").write_text("MARKER=archive\n")
    pack_minimal_payload(payload)
    stubs = 'copy_file() { echo partial >"$5"; return 9; }\n'
    done = run_restore(restore_command(p, archive=archive.name, safe_snapshot_delete=True), tmp_path, stubs=stubs)

    assert done.returncode == 9
    assert calls(tmp_path) == ["systemctl is-active homelab", "systemctl stop homelab"]
    (snapshot,) = tmp_path.glob("site.pre-restore-*")
    assert snapshot.suffix != ".incomplete"
    assert f"kept at {snapshot}" in done.stderr
    assert (snapshot / ".env").read_text() == "MARKER=original\n"
    assert (p["site"] / ".env").read_text() == "partial\n"


def test_restore_refuses_a_staging_base_below_a_parent_others_can_write(tmp_path: Path) -> None:
    p = tree(tmp_path)
    archive = minimal_archive(p)
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    p["staging"] = shared / "staging"

    done = run_restore(restore_command(p, archive=archive.name), tmp_path)

    assert done.returncode == 1
    assert f"(at {shared})" in done.stderr
    assert not p["staging"].exists()
    assert calls(tmp_path) == []


def test_restore_refuses_a_symlinked_staging_parent_and_accepts_a_concurrent_base(tmp_path: Path) -> None:
    p = tree(tmp_path)
    archive = minimal_archive(p)
    (tmp_path / "real").mkdir(mode=0o700)
    (tmp_path / "link").symlink_to(tmp_path / "real")
    p["staging"] = tmp_path / "link" / "staging"

    done = run_restore(restore_command(p, archive=archive.name, dry_run=True), tmp_path)

    assert done.returncode == 1
    assert f"(at {tmp_path / 'link'})" in done.stderr
    assert not (tmp_path / "real" / "staging").exists()
    # A base another restore created between the existence test and mkdir is judged, not fatal.
    p["staging"] = tmp_path / "real" / "staging"
    racing = f'mkdir() {{ command mkdir "$@" && [ "${{@: -1}}" != {shlex.quote(str(p["staging"]))} ] || return 1; }}\n'
    done = run_restore(
        restore_command(p, archive=archive.name, dry_run=True),
        tmp_path,
        stubs=racing,
    )
    assert done.returncode == 0, done.stderr
    assert list(p["staging"].iterdir()) == []


def test_restore_staging_mode_must_not_let_others_write() -> None:
    for mode in ("0770", "0777", "0702"):
        with pytest.raises(ValidationError, match="staging_mode"):
            HomelabRestoreConfig(host_name="m", staging_mode=mode)
    assert HomelabRestoreConfig(host_name="m", staging_mode="0750").staging_mode == "0750"


def test_overlapping_restores_isolate_staging_and_exclude_another_writer(tmp_path: Path) -> None:
    p = tree(tmp_path)
    archive = minimal_archive(p)
    writer = restore_command(p, archive=archive.name)
    dry = restore_command(p, archive=archive.name, dry_run=True)
    barrier = """
systemctl() {
    echo "systemctl $*" >>"$LOG"
    if [ "$1" = is-active ]; then echo active; return 0; fi
    if [ "$1" != stop ]; then return 0; fi
    echo "$STAGING" >"$LOG.ready.tmp"
    mv "$LOG.ready.tmp" "$LOG.ready"
    for ((i=0; i<200; i++)); do
        [ ! -f "$LOG.release" ] || return 1
        sleep 0.05
    done
    return 1
}
"""
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(run_restore, writer, tmp_path, stubs=barrier)
        try:
            ready = tmp_path / "calls.log.ready"
            deadline = time.monotonic() + 10
            while not ready.exists() and not first.done() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert ready.exists()
            active = Path(ready.read_text().strip())
            marker = active / "first-writer"
            marker.touch()
            checked = run_restore(dry, tmp_path)
            assert checked.returncode == 0, checked.stderr
            # The dry run removed its own work directory, not the writer's.
            assert marker.is_file()
            assert set(p["staging"].iterdir()) == {active}
            # Another service name with the same targets meets the same host-wide lock.
            other = restore_command(p, archive=archive.name, service_name="homelab-other")
            second = run_restore(other, tmp_path)
            assert second.returncode != 0
            assert "Cannot lock" in second.stderr
            assert calls(tmp_path) == ["systemctl is-active homelab", "systemctl stop homelab"]
            cfg = HomelabBackupConfig(
                host_name="m", site_path=str(tmp_path / "absent"), root=str(tmp_path / "backup"), fetch_local=False
            )
            blocked = run_backup(backup(cfg).executed_commands[0], tmp_path)
            assert blocked.returncode != 0
            assert "Cannot lock" in blocked.stderr
            assert not Path(cfg.root).exists()
            assert calls(tmp_path) == ["systemctl is-active homelab", "systemctl stop homelab"]
            assert marker.is_file()
        finally:
            (tmp_path / "calls.log.release").touch()
        assert first.result().returncode != 0
    assert list(p["staging"].iterdir()) == []
    # The first stop failed. A retry can acquire the same lock immediately.
    retry = run_restore(writer, tmp_path, SYSTEMCTL_STOP_FAILS="1")
    assert retry.returncode != 0
    assert calls(tmp_path) == ["systemctl is-active homelab", "systemctl stop homelab", "systemctl start homelab"] * 2


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize(
    "database",
    [
        "corrupt",
        "damaged",
        "empty",
        "nul",
        "zip",
        "linked",
        "sidecar",
        "error_rows",
        "missing_tool",
        "valid",
        "wal",
        "absent",
    ],
)
def test_restore_staged_database(tmp_path: Path, dry_run: bool, database: str) -> None:
    p = tree(tmp_path)
    live = p["site"] / "db.sqlite3"
    before = live.read_bytes()
    archive = make_archive(p["backups"], database)
    command = restore_command(p, archive=archive.name, dry_run=dry_run, create_safe_snapshot=False)
    stubs = {"error_rows": ERROR_ROWS, "missing_tool": NO_SQLITE, "absent": NO_SQLITE}.get(database, "")
    done = run_restore(command, tmp_path, stubs=stubs)
    valid = database in ("valid", "wal", "absent")
    assert (done.returncode == 0) == valid, done.stderr
    if not valid or dry_run:
        assert calls(tmp_path) == []
    if not valid or dry_run or database == "absent":
        assert live.read_bytes() == before
    else:
        assert live.read_bytes() == (p["backups"] / "snapshot/database/db.sqlite3").read_bytes()


def test_restore_staged_database_must_stay_inside_its_own_run(tmp_path: Path) -> None:
    """A database in the shared staging base, beside this run's directory, is refused."""
    p = tree(tmp_path)
    shared = p["staging"] / "shared"
    shared.mkdir(parents=True, mode=0o700)
    p["staging"].chmod(0o700)
    with closing(sqlite3.connect(shared / "db.sqlite3")) as conn:
        conn.execute("CREATE TABLE elsewhere (v TEXT)")
    payload = p["backups"] / "snapshot"
    payload.mkdir(parents=True)
    # Extracted at <base>/run.*/snapshot/database, this resolves to <base>/shared.
    (payload / "database").symlink_to("../../shared")
    (payload / "metadata.yml").write_text('slug: "homelab"\ntimestamp: now\nhost: m\nops_library_version: "2.60.0"\n')
    live = p["site"] / "db.sqlite3"
    before = live.read_bytes()

    done = run_restore(restore_command(p, archive=pack_minimal_payload(payload).name), tmp_path)

    assert done.returncode != 0
    assert "resolves outside" in done.stderr
    assert calls(tmp_path) == []
    assert live.read_bytes() == before
    assert not (p["site"].parent / "ops-deploy-homelab-restore.lock").exists()
    assert not list(tmp_path.glob("site.pre-restore-*"))


@needs_gnu
def test_backup_script_writes_the_role_layout(tmp_path: Path) -> None:
    p = tree(tmp_path)

    missing_cache = tmp_path / "absent-cache"
    directory = take_backup(p, tmp_path, cache_dir=str(missing_cache), include_cache=True)

    copy = sqlite3.connect(directory / "database" / "db.sqlite3")
    assert copy.execute("SELECT v FROM t").fetchall() == [("original",)]
    copy.close()
    assert (directory / "env" / ".env").read_text() == "MARKER=original\n"
    assert (directory / "static" / "app.css").exists()
    assert (directory / "media" / "services" / "logos" / "logo.png").exists()
    assert not (directory / "cache").exists()
    assert (directory / "configs" / "homelab.service").read_text() == "[Service]\n"
    assert (directory / "configs" / "traefik.yml").read_text() == "http: {}\n"
    metadata = yaml.safe_load((directory / "metadata.yml").read_text())
    assert metadata["sqlite_mode"] == "hot"
    assert not (directory / "metadata.yml.new").exists()
    manifest = (directory / "manifest.sha256").read_text()
    assert "./metadata.yml" in manifest
    assert "./manifest.sha256" not in manifest
    archive = p["backups"] / f"manual-{STAMP}.tar.gz"
    assert archive.stat().st_mode & 0o777 == 0o600
    with tarfile.open(archive) as tar:
        assert {name.split("/")[0] for name in tar.getnames()} == {f"manual-{STAMP}"}
    # A hot backup never stops homelab.
    assert calls(tmp_path) == []


@needs_sqlite
@needs_rsync
@pytest.mark.parametrize("state", ["inactive", "failed"])
def test_offline_backup_keeps_stopped_service_down(tmp_path: Path, state: str) -> None:
    p = tree(tmp_path)
    stub = f'systemctl() {{ echo "systemctl $*" >>"$LOG"; echo {state}; return 3; }}\n'
    (p["site"] / ".git").mkdir()
    directory = take_backup(
        p, tmp_path, force_stop=True, manifest_enabled=False, stubs=stub + "git() { echo abc123; }\n"
    )
    metadata = yaml.safe_load((directory / "metadata.yml").read_text())
    assert metadata["source_commit"] == "abc123"
    assert metadata["sqlite_mode"] == "offline"
    assert calls(tmp_path) == ["systemctl is-active homelab"]


@needs_sqlite
@pytest.mark.parametrize(("state", "status", "stop_requested"), [("unknown", 4, False), ("active", 0, True)])
def test_offline_backup_aborts_on_state_or_stop_error(
    tmp_path: Path, state: str, status: int, stop_requested: bool
) -> None:
    p = tree(tmp_path)
    cfg = HomelabBackupConfig(
        host_name="m", root=str(p["backups"]), fetch_local=False, force_stop=True, **site_settings(p)
    )
    stub = f"""systemctl() {{
        echo "systemctl $*" >>"$LOG"
        if [ "$1" = is-active ]; then echo {state}; return {status}; fi
        [ "$1" = start ]
    }}
"""
    done = run_backup(backup(cfg).executed_commands[0], tmp_path, stubs=stub)
    assert done.returncode != 0
    assert ("failed to stop" if stop_requested else "state 'unknown'") in done.stderr
    assert calls(tmp_path) == ["systemctl is-active homelab"] + (
        ["systemctl stop homelab", "systemctl start homelab"] if stop_requested else []
    )
    assert not list(p["backups"].glob("*/database/*"))


@needs_gnu
def test_backup_script_offline_copy_starts_homelab_again(tmp_path: Path) -> None:
    p = tree(tmp_path)

    directory = take_backup(p, tmp_path, force_stop=True)

    assert yaml.safe_load((directory / "metadata.yml").read_text())["sqlite_mode"] == "offline"
    assert calls(tmp_path) == ["systemctl is-active homelab", "systemctl stop homelab", "systemctl start homelab"]


@needs_gnu
def test_restore_script_puts_the_backup_back_and_keeps_a_pre_restore_copy(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    make_site(p["site"], "changed")
    os.utime(p["site"] / "db.sqlite3", (1_000_000_000, 1_000_000_000))
    (p["site"] / "media" / "new.png").write_text("x\n")
    (p["site"] / "db.sqlite3-wal").write_text("stale\n")
    (tmp_path / "calls.log").unlink(missing_ok=True)

    # Django never receives the restore lock's descriptor.
    fd_probe = 'runuser() { [ ! -e /dev/fd/9 ] || echo "fd 9 inherited" >>"$LOG"; echo "runuser $*" >>"$LOG"; }\n'
    done = run_restore(restore_command(p), tmp_path, stubs=fd_probe)

    assert done.returncode == 0, done.stderr + done.stdout
    assert "fd 9 inherited" not in calls(tmp_path)
    db = sqlite3.connect(p["site"] / "db.sqlite3")
    assert db.execute("SELECT v FROM t").fetchall() == [("original",)]
    db.close()
    assert not (p["site"] / "db.sqlite3-wal").exists()
    assert not (p["site"] / "media" / "new.png").exists()
    assert (p["site"] / ".env").read_text() == "MARKER=original\n"
    assert (p["site"] / "media").stat().st_mode & 0o777 == 0o750
    assert (p["site"] / "db.sqlite3").stat().st_mode & 0o777 == 0o600
    log = calls(tmp_path)
    assert log[:2] == ["systemctl is-active homelab", "systemctl stop homelab"]
    assert any(
        line.startswith("runuser -u homelab -- env DJANGO_SETTINGS_MODULE=") and "check --deploy" in line
        for line in log
    )
    assert "systemctl restart homelab" in log
    assert any(line.startswith("curl ") for line in log)
    # Unchanged unit and route: no reloads.
    assert "systemctl daemon-reload" not in log
    assert not any(line.startswith("systemctl reload") for line in log)
    assert list(p["staging"].iterdir()) == []
    (snapshot,) = tmp_path.glob("site.pre-restore-*")
    assert (snapshot / ".env").read_text() == "MARKER=changed\n"
    assert "kept at" in done.stderr


@needs_gnu
def test_restore_script_dry_run_changes_nothing(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    make_site(p["site"], "changed")
    (tmp_path / "calls.log").unlink(missing_ok=True)

    done = run_restore(restore_command(p, dry_run=True), tmp_path)

    assert done.returncode == 0, done.stderr
    assert "Dry-run: True" in done.stdout
    assert (p["site"] / ".env").read_text() == "MARKER=changed\n"
    assert calls(tmp_path) == []
    assert not list(tmp_path.glob("site.pre-restore-*"))


@needs_gnu
@pytest.mark.parametrize(
    ("edit", "message"),
    [
        (lambda text: text.replace('slug: "homelab"', 'slug: "other"'), "does not match expected homelab slug"),
        (lambda text: text.replace('host: "macmini"\n', ""), "missing required field 'host'"),
        (lambda text: text.replace("2.60.0", "2.59.0"), "Archive was produced with ops-library 2.59.0"),
    ],
)
def test_restore_script_refuses_a_foreign_or_mismatched_archive(tmp_path: Path, edit: Any, message: str) -> None:
    p = tree(tmp_path)
    directory = take_backup(p, tmp_path)
    metadata = directory / "metadata.yml"
    metadata.write_text(edit(metadata.read_text()))
    repack(directory)
    (tmp_path / "calls.log").unlink(missing_ok=True)

    done = run_restore(restore_command(p, validate_checksums=False), tmp_path)

    assert done.returncode == 1
    assert message in done.stderr
    assert calls(tmp_path) == []
    assert list(p["staging"].iterdir()) == []


@needs_gnu
def test_restore_script_version_mismatch_can_be_allowed(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)

    command = restore_command(p, ops_library_version="2.61.0", allow_version_mismatch=True, dry_run=True)
    done = run_restore(command, tmp_path)

    assert done.returncode == 0, done.stderr
    assert "Version mismatch detected" in done.stderr


@needs_gnu
def test_restore_script_stops_on_a_bad_checksum_before_any_change(tmp_path: Path) -> None:
    p = tree(tmp_path)
    directory = take_backup(p, tmp_path)
    (directory / "env" / ".env").write_text("TAMPERED=1\n")
    repack(directory)
    (tmp_path / "calls.log").unlink(missing_ok=True)

    done = run_restore(restore_command(p), tmp_path)

    assert done.returncode != 0
    assert calls(tmp_path) == []
    assert (p["site"] / ".env").read_text() == "MARKER=original\n"


@needs_gnu
def test_restore_script_reports_a_failed_health_check_and_keeps_the_copy(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)

    done = run_restore(
        restore_command(p, healthcheck_retries=1, safe_snapshot_delete=True),
        tmp_path,
        CURL_CODE="502",
    )

    assert done.returncode == 1
    assert "answered 502" in done.stderr
    # Not a success: the pre-restore copy stays even with safe_snapshot_delete.
    assert len(list(tmp_path.glob("site.pre-restore-*"))) == 1


@needs_gnu
def test_restore_script_reloads_after_a_changed_unit_and_route_and_deletes_the_copy(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    (p["etc"] / "homelab.service").write_text("[Service]\nchanged\n")
    (p["etc"] / "homelab.yml").write_text("changed: 1\n")

    done = run_restore(restore_command(p, safe_snapshot_delete=True), tmp_path)

    assert done.returncode == 0, done.stderr
    assert (p["etc"] / "homelab.service").read_text() == "[Service]\n"
    log = calls(tmp_path)
    assert "systemctl daemon-reload" in log
    assert "systemctl reload traefik" in log
    assert not list(tmp_path.glob("site.pre-restore-*"))


@needs_sqlite
@needs_rsync
def test_backup_script_falls_back_to_the_offline_copy_when_every_hot_attempt_fails(tmp_path: Path) -> None:
    p = tree(tmp_path)
    failing = r"""
sqlite3() {
    if [[ "$*" == *.backup* ]] && ! [[ -e "$LOG" && "$(tail -1 "$LOG")" == 'systemctl stop homelab' ]]; then
        printf 'sqlite3 backup\n' >>"$LOG"
        return 1
    fi
    command sqlite3 "$@"
}
sleep() { :; }
"""
    with committed_wal(p["site"] / "db.sqlite3"):
        directory = take_backup(p, tmp_path, stubs=failing, manifest_enabled=False)
    assert_archived_commit(directory, tmp_path)
    assert yaml.safe_load((directory / "metadata.yml").read_text())["sqlite_mode"] == "offline"
    log = calls(tmp_path)
    assert log == ["sqlite3 backup"] * 4 + [
        "systemctl is-active homelab",
        "systemctl stop homelab",
        "systemctl start homelab",
    ]
    copy = sqlite3.connect(directory / "database" / "db.sqlite3")
    assert copy.execute("SELECT v FROM t").fetchall() == [("original",)]
    copy.close()


@needs_gnu
def test_restore_script_latest_is_the_newest_archive(tmp_path: Path) -> None:
    p = tree(tmp_path)
    old = take_backup(p, tmp_path)
    os.utime(p["backups"] / f"{old.name}.tar.gz", (1_000_000_000, 1_000_000_000))
    make_site(p["site"], "newer")
    take_backup(p, tmp_path, stamp=LATER)

    done = run_restore(restore_command(p, dry_run=True), tmp_path)

    assert done.returncode == 0, done.stderr
    assert f"Archive: manual-{LATER}.tar.gz" in done.stdout


@needs_gnu
def test_restore_script_without_the_search_root_names_it(tmp_path: Path) -> None:
    p = tree(tmp_path)

    done = run_restore(restore_command(p), tmp_path)

    assert done.returncode == 1
    assert f"No homelab backup archives found under {p['backups']}" in done.stderr


@needs_gnu
def test_restore_script_a_held_route_lock_changes_nothing(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    (p["etc"] / "homelab.yml").write_text("changed: 1\n")
    make_site(p["site"], "changed")
    (tmp_path / "calls.log").unlink(missing_ok=True)

    done = run_restore(restore_command(p), tmp_path, stubs="ROUTE_GUARD=(false)\n")

    assert done.returncode == 1
    assert "holds its lock" in done.stderr
    assert calls(tmp_path) == []
    assert (p["site"] / ".env").read_text() == "MARKER=changed\n"
    assert not list(tmp_path.glob("site.pre-restore-*"))


@needs_gnu
def test_restore_script_a_route_lock_taken_later_restores_the_rest_and_fails(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    (p["etc"] / "homelab.yml").write_text("changed: 1\n")
    make_site(p["site"], "changed")
    later = 'guard() { [ -e "$LOG.guard" ] && return 1; : >"$LOG.guard"; }\nROUTE_GUARD=(guard)\n'

    done = run_restore(restore_command(p), tmp_path, stubs=later)

    assert done.returncode == 1
    assert "was not restored" in done.stderr
    assert (p["etc"] / "homelab.yml").read_text() == "changed: 1\n"
    assert (p["site"] / ".env").read_text() == "MARKER=original\n"
    log = calls(tmp_path)
    assert "systemctl restart homelab" in log
    assert not any(line.startswith("systemctl reload") for line in log)
    assert len(list(tmp_path.glob("site.pre-restore-*"))) == 1


@needs_gnu
def test_restore_script_a_failed_stop_changes_nothing(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    make_site(p["site"], "changed")

    done = run_restore(restore_command(p), tmp_path, SYSTEMCTL_STOP_FAILS="1")

    assert done.returncode == 1
    assert (p["site"] / ".env").read_text() == "MARKER=changed\n"
    assert not list(tmp_path.glob("site.pre-restore-*"))


@needs_sqlite
@pytest.mark.parametrize("failure", ["integrity", "restart"])
def test_failed_offline_backup_attempts_restart_and_stops_before_archiving(tmp_path: Path, failure: str) -> None:
    p = tree(tmp_path)
    cfg = HomelabBackupConfig(
        host_name="macmini", root=str(p["backups"]), fetch_local=False, force_stop=True, **site_settings(p)
    )
    result = backup(cfg)
    assert result.succeeded, result.error
    stub = (
        'sqlite3() { if [[ "$*" == *integrity_check* ]]; then echo corrupt; else command sqlite3 "$@"; fi; }'
        if failure == "integrity"
        else """systemctl() {
            echo "systemctl $*" >>"$LOG"
            if [ "$1" = is-active ]; then echo active; else [ "$1" != start ]; fi
        }"""
    )
    done = run_backup(result.executed_commands[0], tmp_path, stubs=stub + "\n")

    assert done.returncode != 0
    assert calls(tmp_path) == ["systemctl is-active homelab", "systemctl stop homelab", "systemctl start homelab"]
    assert not list(p["backups"].glob("*.tar.gz"))
    if failure == "integrity":
        assert "integrity check: corrupt" in done.stderr
        assert not list(p["backups"].glob("*/database/*"))
    else:
        assert "failed to restart homelab" in done.stderr


@pytest.mark.parametrize(
    "staging", ["/opt/backups/homelab", "/opt/backups", "/home/homelab/site/tmp", "/home/homelab/site", "/home"]
)
def test_restore_staging_must_lie_apart_from_the_archives_and_the_site(staging: str) -> None:
    with pytest.raises(ValidationError):
        HomelabRestoreConfig(host_name="m", staging_dir=staging)


def test_restore_staging_must_lie_apart_from_relocated_data() -> None:
    with pytest.raises(ValidationError):
        HomelabRestoreConfig(host_name="m", media_root="/srv/m/media", staging_dir="/srv/m")
    with pytest.raises(ValidationError):
        HomelabRestoreConfig(host_name="m", media_root="/srv/m/media", staging_dir="/srv/m/media/w")
    for staging in ("/etc/systemd/system", "/etc/traefik/dynamic", "/etc"):
        with pytest.raises(ValidationError):
            HomelabRestoreConfig(host_name="m", staging_dir=staging)


@needs_rsync
@pytest.mark.parametrize(
    "flag_value",
    [
        "False",
        "True",
        "",
        "True\ninclude_media: False",
        "True\ninclude_media : False",
        'True\n"include_media": False',
        # Not a YAML boolean; YAML reads it as a string.
        "TrUe",
        # The same key spelled with an escape or as an explicit key.
        'True\n"include_\\x6dedia": False',
        "True\n? include_media\n: False",
        # An indented line continues the value: YAML reads the string "True more".
        "True\n  more",
    ],
)
def test_restore_optional_media(tmp_path: Path, flag_value: str) -> None:
    p = tree(tmp_path)
    archive = minimal_archive(p)
    payload = archive.parent / "manual"
    (payload / "media").mkdir()
    if flag_value:
        with (payload / "metadata.yml").open("a") as metadata:
            metadata.write(f"include_media: {flag_value}\n")
    else:
        (payload / "media/legacy").touch()
    pack_minimal_payload(payload)
    dest = tmp_path / "external-media"
    dest.mkdir(mode=0o700)
    live = dest / "live"
    live.write_text("keep")
    for dry_run in (True, False):
        command = restore_command(
            p, media_root=str(dest), archive=archive.name, dry_run=dry_run, create_safe_snapshot=False
        )
        done = run_restore(command, tmp_path)
        assert done.returncode == 0, done.stderr
        included = flag_value == "True"
        assert ("media: restore" if included else "media: skipped") in done.stdout
        if dry_run or not included:
            assert live.read_text() == "keep"
            assert dest.stat().st_mode & 0o777 == 0o700
            assert not (dest / "legacy").exists()
            assert not any(str(dest) in line for line in calls(tmp_path))
        else:
            assert list(dest.iterdir()) == []
            assert dest.stat().st_mode & 0o777 == 0o750


@needs_rsync
@pytest.mark.parametrize("delete", [False, True])
def test_restore_compares_file_contents(tmp_path: Path, delete: bool) -> None:
    p = tree(tmp_path)
    archive = minimal_archive(p)
    payload = archive.parent / "manual"
    with (payload / "metadata.yml").open("a") as metadata:
        metadata.write("include_media: true\n")
    media = p["site"] / "media"
    write_restore_pair(payload / "media/logo", media / "logo")
    stable = media / "unchanged"
    stable.write_bytes(b"same")
    shutil.copy2(stable, payload / "media/unchanged")
    inode = stable.stat().st_ino
    (media / "extra").touch()
    pack_minimal_payload(payload)
    command = restore_command(p, archive=archive.name, use_rsync_delete=delete, create_safe_snapshot=False)
    done = run_restore(command, tmp_path)

    assert done.returncode == 0, done.stderr
    assert (media / "logo").read_bytes() == b"saved"
    assert stable.read_bytes() == b"same"
    assert stable.stat().st_ino == inode
    assert (media / "extra").exists() == (not delete)


def test_restore_refuses_media_inside_skipped_cache(tmp_path: Path) -> None:
    p = tree(tmp_path)
    archive = minimal_archive(p)
    payload = archive.parent / "manual"
    (payload / "media").mkdir()
    with (payload / "metadata.yml").open("a") as metadata:
        metadata.write("include_media: True\n")
    pack_minimal_payload(payload)
    cache = p["site"] / "cache"
    media = cache / "uploads"
    media.mkdir()
    (media / "live").touch()
    done = run_restore(restore_command(p, media_root=str(media), archive=archive.name), tmp_path)
    assert done.returncode != 0
    assert "overlaps skipped directory" in done.stderr
    assert (media / "live").exists()
    assert calls(tmp_path) == []


@needs_rsync
def test_restore_creates_a_missing_skipped_directory(tmp_path: Path) -> None:
    p = tree(tmp_path)
    archive = minimal_archive(p)
    payload = archive.parent / "manual"
    (payload / "media").mkdir()
    with (payload / "metadata.yml").open("a") as metadata:
        metadata.write("include_media: False\n")
    pack_minimal_payload(payload)
    dest = tmp_path / "absent-media"
    done = run_restore(
        restore_command(p, media_root=str(dest), archive=archive.name, create_safe_snapshot=False), tmp_path
    )
    assert done.returncode == 0, done.stderr
    assert "media: skipped (excluded)" in done.stdout
    assert dest.is_dir()
    assert list(dest.iterdir()) == []


def test_restore_refuses_media_reached_through_a_skipped_cache_link(tmp_path: Path) -> None:
    p = tree(tmp_path)
    archive = minimal_archive(p)
    payload = archive.parent / "manual"
    (payload / "media").mkdir()
    with (payload / "metadata.yml").open("a") as metadata:
        metadata.write("include_media: True\n")
    pack_minimal_payload(payload)
    outside = tmp_path / "outside-cache"
    outside.mkdir()
    media = tmp_path / "media"
    media.mkdir()
    (media / "cache").symlink_to(outside)
    done = run_restore(
        restore_command(p, media_root=str(media), cache_dir=str(media / "cache"), archive=archive.name), tmp_path
    )
    assert done.returncode != 0
    assert "overlaps skipped directory" in done.stderr
    assert (media / "cache").is_symlink()
    assert calls(tmp_path) == []


def test_restore_refuses_a_skipped_cache_link_reached_through_a_parent_link(tmp_path: Path) -> None:
    p = tree(tmp_path)
    archive = minimal_archive(p)
    payload = archive.parent / "manual"
    (payload / "media").mkdir()
    with (payload / "metadata.yml").open("a") as metadata:
        metadata.write("include_media: True\n")
    pack_minimal_payload(payload)
    outside = tmp_path / "outside-cache"
    outside.mkdir()
    live = tmp_path / "live"
    live.mkdir()
    (live / "cache").symlink_to(outside)
    (tmp_path / "current").symlink_to(live)
    done = run_restore(
        restore_command(p, media_root=str(live), cache_dir=str(tmp_path / "current" / "cache"), archive=archive.name),
        tmp_path,
    )
    assert done.returncode != 0
    assert "overlaps skipped directory" in done.stderr
    assert (live / "cache").is_symlink()
    assert calls(tmp_path) == []


def test_restore_refuses_a_dangling_skipped_directory_link(tmp_path: Path) -> None:
    p = tree(tmp_path)
    archive = minimal_archive(p)
    cache = tmp_path / "cache-link"
    cache.symlink_to(tmp_path / "gone")
    done = run_restore(restore_command(p, cache_dir=str(cache), archive=archive.name), tmp_path)
    assert done.returncode != 0
    assert "dangling symlink" in done.stderr
    assert calls(tmp_path) == []


@pytest.mark.parametrize("dry_run", [True, False])
def test_restore_refuses_two_planned_copies_before_service_stop(tmp_path: Path, dry_run: bool) -> None:
    p = tree(tmp_path)
    archive = minimal_archive(p)
    payload = archive.parent / "manual"
    for name in ("media", "cache"):
        (payload / name).mkdir()
    with (payload / "metadata.yml").open("a") as metadata:
        metadata.write("include_media: True\ninclude_cache: True\n")
    pack_minimal_payload(payload)
    cache = p["site"] / "cache"
    media = cache / "uploads"
    media.mkdir()
    for dest in (media, cache):
        (dest / "marker").write_text(dest.name)
    done = run_restore(restore_command(p, media_root=str(media), archive=archive.name, dry_run=dry_run), tmp_path)
    assert done.returncode != 0
    assert "media (" in done.stderr
    assert "cache (" in done.stderr
    assert calls(tmp_path) == []
    for dest in (media, cache):
        assert (dest / "marker").read_text() == dest.name
