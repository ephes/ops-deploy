"""nyxmon backup, restore and removal against the fake connector."""

from __future__ import annotations

import fcntl
import os
import shlex
import sqlite3
import stat
import subprocess
import tarfile
from contextlib import closing, nullcontext
from pathlib import Path
from typing import Any

import pytest
import yaml

from ops_deploy.helpers.traefik import route_guard_command
from ops_deploy.services.nyxmon import (
    NyxmonBackupConfig,
    NyxmonRemoveConfig,
    NyxmonRestoreConfig,
    deploy_nyxmon_backup,
    deploy_nyxmon_remove,
    deploy_nyxmon_restore,
)
from ops_deploy.services.nyxmon.lifecycle import FILES
from ops_deploy.testing import FakeRun, run_deploy_fake
from tests.lifecycle_scripts import (
    SQLITE_READER,
    archive_selection,
    assert_archived_commit,
    calls,
    check_archive_publication,
    check_archive_selection,
    committed_wal,
    needs_sqlite,
    repack,
    run_script,
    write_restore_pair,
)
from tests.sqlite_restore_archive import ERROR_ROWS, NO_SQLITE, committed_wal_bytes, make_archive

STAMP = "20261014T120000"
SITE = "/home/nyxmon/site"
DIR = f"/opt/backups/nyxmon/manual-{STAMP}"
PRESENT = (SITE, f"{SITE}/.env", f"{SITE}/db.sqlite3", f"{SITE}/staticfiles", "/home/nyxmon/logs")


def deployed(*missing: str, **extra: Any) -> dict[str, Any]:
    return {
        "date +%Y%m%dT%H%M%S": [STAMP],
        **{f"test -e {path} &&": ["yes"] for path in PRESENT if path not in missing},
        **extra,
    }


def backup(cfg: NyxmonBackupConfig, responses: dict[str, Any]) -> FakeRun:
    return run_deploy_fake(deploy_nyxmon_backup, cfg, responses=responses)


def assignments(command: str) -> dict[str, str]:
    """The ``NAME=value`` lines in front of a script body (arrays as their raw text)."""

    values = {}
    for line in command.splitlines():
        name, sep, value = line.partition("=")
        if sep and name.isidentifier() and name.isupper():
            values[name] = value if value.startswith("(") else shlex.split(value)[0] if value else ""
    return values


def test_archive_publication(tmp_path: Path) -> None:
    cfg = NyxmonBackupConfig(host_name="macmini", root=str(tmp_path), fetch_local=False)
    result = backup(cfg, deployed())
    assert result.succeeded, result.error
    check_archive_publication(result.executed_commands[-1], tmp_path, f"manual-{STAMP}")


def test_backup_copies_state_writes_metadata_and_fetches(tmp_path: Path) -> None:
    local = tmp_path / "backups"
    cfg = NyxmonBackupConfig(host_name="macmini", local_dir=local)

    result = backup(cfg, deployed())

    assert result.succeeded, result.error
    script = next(c for c in result.executed_commands if "backup.sh" in c or "STOP_ORDER=" in c)
    values = assignments(script)
    assert values["DIR"] == DIR
    assert values["STOP_ORDER"] == "(nyxmon-monitor.service nyxmon.service)"
    assert values["DIRS"] == (
        f"(1:{SITE}/media:media 1:{SITE}/staticfiles:static 0:{SITE}/cache:cache 1:/home/nyxmon/logs:logs)"
    )
    assert "trap start_services EXIT" in script
    metadata = yaml.safe_load(result.upload(f"{DIR}/metadata.yml"))
    assert metadata == {
        "timestamp": STAMP,
        "host": "macmini",
        "site_path": SITE,
        "database": f"{SITE}/db.sqlite3",
        "version": "unknown",
        "stop_services": True,
        "include_logs": True,
        "include_cache": False,
        "include_static": True,
        "services": ["nyxmon-monitor.service", "nyxmon.service"],
    }
    assert "nyxmon backup | Fetch the backup archive" in result.changed_ops
    assert local.stat().st_mode & 0o777 == 0o700


def run_backup(command: str, tmp_path: Path, *, stubs: str, **env: str) -> subprocess.CompletedProcess[str]:
    # macOS has flock(2) but no flock CLI. Lock the shell's inherited descriptor.
    doubles = """
flock() {
    [ "$1" = -n ] && python3 -c 'import fcntl, sys; fcntl.flock(int(sys.argv[1]), fcntl.LOCK_EX | fcntl.LOCK_NB)' "$2"
}
systemctl() { if [ "$1" = show ]; then echo active; fi; }
"""
    return run_script(
        command,
        FILES / "backup.sh",
        tmp_path,
        stubs=doubles + stubs,
        NYXMON_RESTORE_LOCK=str(tmp_path / "restore.lock"),
        **env,
    )


@pytest.mark.parametrize(
    "scenario", ["mixed", "copy-error", "stop-error", "lost-stop", "start-error", "hot", "locked", "hot-locked"]
)
def test_backup_preserves_service_state(tmp_path: Path, scenario: str) -> None:
    monitor, web = "nyxmon-monitor.service", "nyxmon.service"
    monitor_state = "inactive" if scenario == "mixed" else "active"
    (tmp_path / monitor).write_text(monitor_state)
    (tmp_path / web).write_text("active")
    cfg = NyxmonBackupConfig(
        host_name="m", root=str(tmp_path / "backups"), stop_services=not scenario.startswith("hot"), fetch_local=False
    )
    result = backup(cfg, deployed())
    command = next(c for c in result.executed_commands if "STOP_ORDER=" in c)
    doubles = r"""
systemctl() {
    echo "$*" >>"$LOG"
    case "$1" in
        daemon-reload) ;;
        show) cat "${LOG%/*}/$5" ;;
        stop)
            [[ "$SCENARIO:$2" != stop-error:nyxmon.service ]] || return 1
            printf inactive >"${LOG%/*}/$2"
            [[ "$SCENARIO:$2" != lost-stop:nyxmon.service ]] ;;
        start)
            # A competing opener must still be excluded on the final restart.
            (exec 8>>"$NYXMON_RESTORE_LOCK"; flock -n 8) 2>/dev/null && return 1
            [[ "$SCENARIO:$2" != start-error:nyxmon.service ]] || return 1
            printf active >"${LOG%/*}/$2" ;;
        *) return 1 ;;
    esac
}
verified_sqlite_backup() {
    echo copy >>"$LOG"
    [ "$SCENARIO" != copy-error ]
}
"""
    with (tmp_path / "restore.lock").open("a") as lock:
        if scenario.endswith("locked"):
            fcntl.flock(lock, fcntl.LOCK_EX)
        done = run_backup(command, tmp_path, stubs=doubles, SCENARIO=scenario)

    log = calls(tmp_path)
    assert (done.returncode == 0) == (scenario in ("mixed", "hot")), done.stderr
    if scenario.endswith("locked"):
        assert "backup/restore lock" in done.stderr
        assert log == []
        assert not Path(cfg.root).exists()
    elif scenario == "hot":
        assert log == ["copy"]
    else:
        expected = ["daemon-reload", *(f"show -p ActiveState --value {unit}" for unit in (monitor, web))]
        if scenario != "mixed":
            expected.append(f"stop {monitor}")
        expected.append(f"stop {web}")
        if scenario not in ("stop-error", "lost-stop"):
            expected.append("copy")
        # Registered before its stop: a unit whose stop failed is started again (a no-op if still active).
        expected.append(f"start {web}")
        if scenario != "mixed":
            expected.append(f"start {monitor}")
        assert log == expected
    assert (tmp_path / monitor).read_text() == monitor_state
    assert (tmp_path / web).read_text() == ("inactive" if scenario == "start-error" else "active")


@needs_sqlite
@pytest.mark.parametrize(
    ("stop", "close_writer", "spelling"),
    [(False, False, ""), (True, False, ""), (True, True, ""), (False, False, "/")],
)
def test_backup_archives_the_last_committed_wal_value(
    tmp_path: Path, stop: bool, close_writer: bool, spelling: str
) -> None:
    site = tmp_path / "site"
    site.mkdir()
    # "//path" is a valid Linux path; SQLite must not read it as a URI authority.
    spelled = spelling + str(site)
    cfg = NyxmonBackupConfig(
        host_name="m",
        site_path=spelled,
        root=str(tmp_path / "backups"),
        stop_services=stop,
        fetch_local=False,
        include_static=False,
        include_logs=False,
        generate_checksums=False,
    )
    responses = {f"test -e {spelled}{suffix} &&": ["yes"] for suffix in ("", "/.env", "/db.sqlite3")}
    result = backup(cfg, deployed(**responses))
    assert result.succeeded, result.error
    command = next(c for c in result.executed_commands if "STOP_ORDER=" in c)
    pack = next(c for c in result.executed_commands if "tar -czf" in c)
    db = site / "db.sqlite3"
    writer = committed_wal(db)
    if close_writer:
        with writer:
            pass
        assert not Path(f"{db}-wal").exists()
        assert not Path(f"{db}-shm").exists()
    with nullcontext() if close_writer else writer:
        original = db.read_bytes()
        done = run_backup(command, tmp_path, stubs=SQLITE_READER)
        assert done.returncode == 0, done.stderr
        assert (tmp_path / "calls.log.sqlite-user").read_text().splitlines() == ["dbowner"]
        assert db.read_bytes() == original
        subprocess.run(["bash", "-c", pack], check=True)
    if close_writer:
        with closing(sqlite3.connect(db)) as restarted:
            restarted.execute("INSERT INTO backup_probe VALUES ('after restart')")
            restarted.commit()
    directory = Path(cfg.root) / f"manual-{STAMP}"
    assert not (directory / "media").exists()  # The included source was absent.
    assert_archived_commit(directory, tmp_path)


@needs_sqlite
def test_backup_never_recreates_a_source_that_vanished(tmp_path: Path) -> None:
    site = tmp_path / "site"
    site.mkdir()
    cfg = NyxmonBackupConfig(
        host_name="m",
        site_path=str(site),
        root=str(tmp_path / "backups"),
        stop_services=False,
        fetch_local=False,
        include_static=False,
        include_logs=False,
        generate_checksums=False,
    )
    responses = {f"test -e {site}{suffix} &&": ["yes"] for suffix in ("", "/.env", "/db.sqlite3")}
    result = backup(cfg, deployed(**responses))
    assert result.succeeded, result.error
    command = next(c for c in result.executed_commands if "STOP_ORDER=" in c)
    db = site / "db.sqlite3"
    with committed_wal(db):
        pass
    # The source goes away after the existence checks, right before SQLite opens it.
    vanish = r"""
sqlite3() {
    if [[ "$*" == *".backup snapshot"* ]]; then
        local path=${3#file:}
        path=${path%%\?mode=rw}
        path=${path//%3f/?}; path=${path//%23/#}; path=${path//%25/%}
        rm -f -- "$path"
    fi
    command sqlite3 "$@"
}
"""
    done = run_backup(command, tmp_path, stubs=SQLITE_READER + vanish)
    assert done.returncode != 0
    assert not db.exists()
    assert not list((Path(cfg.root) / f"manual-{STAMP}" / "database").iterdir())


@needs_sqlite
def test_backup_opens_the_source_name_byte_for_byte(tmp_path: Path) -> None:
    site = tmp_path / "site"
    site.mkdir()
    cfg = NyxmonBackupConfig(
        host_name="m",
        site_path=str(site),
        root=str(tmp_path / "backups"),
        stop_services=False,
        fetch_local=False,
        include_static=False,
        include_logs=False,
        generate_checksums=False,
    )
    responses = {f"test -e {site}{suffix} &&": ["yes"] for suffix in ("", "/.env", "/db.sqlite3")}
    result = backup(cfg, deployed(**responses))
    assert result.succeeded, result.error
    command = next(c for c in result.executed_commands if "STOP_ORDER=" in c)
    pack = next(c for c in result.executed_commands if "tar -czf" in c)
    # The database is a link to a name ending in a newline; a decoy has the trimmed name.
    real = site / "real\n"
    with committed_wal(real):
        pass
    with closing(sqlite3.connect(site / "real")) as decoy:
        decoy.execute("CREATE TABLE decoy (v TEXT)")
        decoy.commit()
    (site / "db.sqlite3").symlink_to(real.name)

    done = run_backup(command, tmp_path, stubs=SQLITE_READER)

    assert done.returncode == 0, done.stderr
    subprocess.run(["bash", "-c", pack], check=True)
    assert_archived_commit(Path(cfg.root) / f"manual-{STAMP}", tmp_path)


def test_backup_metadata_is_the_role_yaml() -> None:
    result = backup(NyxmonBackupConfig(host_name="macmini", fetch_local=False), deployed())

    # to_nice_yaml: sorted keys, block style.
    assert result.upload(f"{DIR}/metadata.yml").decode().splitlines()[:3] == [
        f"database: {SITE}/db.sqlite3",
        "host: macmini",
        "include_cache: false",
    ]


def test_backup_reports_the_installed_version() -> None:
    version = {
        f"test -e {SITE}/.venv/bin/python &&": ["yes"],
        f"{SITE}/.venv/bin/python -c": ["0.4.2"],
    }

    result = backup(NyxmonBackupConfig(host_name="macmini", fetch_local=False), deployed(**version))

    assert yaml.safe_load(result.upload(f"{DIR}/metadata.yml"))["version"] == "0.4.2"


def test_backup_without_archive_stops_after_the_manifest() -> None:
    cfg = NyxmonBackupConfig(host_name="macmini", create_archive=False, generate_checksums=False)

    result = backup(cfg, deployed())

    assert result.succeeded, result.error
    assert not any("tar -czf" in c for c in result.executed_commands)
    assert not any("sha256sum" in c for c in result.executed_commands)
    assert "nyxmon backup | Fetch the backup archive" not in result.changed_ops


def test_backup_refuses_a_host_without_the_database() -> None:
    result = backup(NyxmonBackupConfig(host_name="macmini"), deployed(f"{SITE}/db.sqlite3"))

    assert "Nyxmon SQLite database not found" in str(result.error)
    assert result.executed_commands == []


def test_backup_needs_logs_only_when_included() -> None:
    missing_logs = deployed("/home/nyxmon/logs")

    assert "Nyxmon logs not found" in str(backup(NyxmonBackupConfig(host_name="m"), missing_logs).error)
    assert backup(NyxmonBackupConfig(host_name="m", include_logs=False, fetch_local=False), missing_logs).succeeded


def restore(cfg: NyxmonRestoreConfig) -> FakeRun:
    return run_deploy_fake(deploy_nyxmon_restore, cfg, responses={"date +%Y%m%dT%H%M%S": [STAMP]})


def test_restore_runs_the_role_phases_in_one_script() -> None:
    result = restore(NyxmonRestoreConfig(host_name="macmini", archive="manual-1.tar.gz"))

    assert result.succeeded, result.error
    (script,) = result.executed_commands
    values = assignments(script)
    assert values["ARCHIVE"] == "manual-1.tar.gz"
    assert values["STAMP"] == STAMP
    assert values["SAFETY"] == "1"
    assert values["REQUIRED_FIELDS"] == "(timestamp host site_path)"
    assert values["HEALTH_URL"] == "http://127.0.0.1:10017/admin/login/"
    assert values["HEALTH_HEADERS"] == "(-H 'X-Forwarded-Proto: https')"
    for phase in ("# -- validate", "# -- prepare", "# -- restore", "# -- verify", "trap cleanup EXIT"):
        assert phase in script
    assert result.changed_ops == ["nyxmon restore | Restore nyxmon"]


def test_restore_dry_run_is_labelled() -> None:
    result = restore(NyxmonRestoreConfig(host_name="macmini", dry_run=True))

    assert result.changed_ops == ["nyxmon restore | Restore nyxmon (dry run)"]
    assert assignments(result.executed_commands[0])["DRY_RUN"] == "1"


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
        "absent",
        "absent_unchecked",
        "valid",
        "wal",
        "unchecked",
    ],
)
def test_restore_staged_database(tmp_path: Path, dry_run: bool, database: str) -> None:
    archive = make_archive(tmp_path / "backups", database.removesuffix("_unchecked"))
    site = tmp_path / "site"
    site.mkdir()
    live = site / "db.sqlite3"
    live.write_bytes(b"original")
    cfg = NyxmonRestoreConfig(
        host_name="m",
        site_path=str(site),
        logs_path=str(tmp_path / "logs"),
        search_root=str(archive.parent),
        archive=archive.name,
        staging_dir=str(tmp_path / "staging"),
        dry_run=dry_run,
        check_disk_space=False,
        create_safety_backup=False,
        verify_sqlite=not database.endswith("unchecked"),
    )
    # The target uses GNU du for the disk-space estimate.
    # The host-wide lock lives under /run on the target; macOS has no flock CLI.
    stubs = "du() { echo 4096; }\nflock() { :; }\n" + {
        "error_rows": ERROR_ROWS,
        "missing_tool": NO_SQLITE,
        "unchecked": NO_SQLITE,
        "absent_unchecked": NO_SQLITE,
    }.get(database, "")
    done = run_script(
        restore(cfg).executed_commands[0],
        FILES / "restore.sh",
        tmp_path,
        stubs=stubs,
        NYXMON_RESTORE_LOCK=str(tmp_path / "restore.lock"),
    )
    valid = database in ("valid", "wal", "unchecked")
    assert (done.returncode == 0) == valid, done.stderr
    if not valid or dry_run:
        assert calls(tmp_path) == []
        assert live.read_bytes() == b"original"
    else:
        assert live.read_bytes() == (archive.parent / "snapshot/database/db.sqlite3").read_bytes()


def test_restore_drops_the_replaced_databases_wal(tmp_path: Path) -> None:
    archive = make_archive(tmp_path / "backups", "valid")
    site = tmp_path / "site"
    site.mkdir()
    live = site / "db.sqlite3"
    # The replaced database left a WAL with a committed change (an interrupted shutdown).
    with closing(sqlite3.connect(live)) as conn:
        conn.execute("CREATE TABLE replaced (v TEXT)")
        conn.commit()
    (site / "db.sqlite3-wal").write_bytes(committed_wal_bytes(live.rename(site / "seed"), "replaced"))
    (site / "seed").rename(live)
    cfg = NyxmonRestoreConfig(
        host_name="m",
        site_path=str(site),
        logs_path=str(tmp_path / "logs"),
        search_root=str(archive.parent),
        archive=archive.name,
        staging_dir=str(tmp_path / "staging"),
        check_disk_space=False,
        create_safety_backup=False,
    )
    done = run_script(
        restore(cfg).executed_commands[0],
        FILES / "restore.sh",
        tmp_path,
        stubs="du() { echo 4096; }\nflock() { :; }\n",
        NYXMON_RESTORE_LOCK=str(tmp_path / "restore.lock"),
    )
    assert done.returncode == 0, done.stderr
    assert not (site / "db.sqlite3-wal").exists()
    with closing(sqlite3.connect(live)) as conn:
        tables = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert tables == {"archived"}


def test_a_failed_database_copy_keeps_the_live_wal(tmp_path: Path) -> None:
    archive = make_archive(tmp_path / "backups", "valid")
    site = tmp_path / "site"
    site.mkdir()
    live = site / "db.sqlite3"
    with closing(sqlite3.connect(live)) as conn:
        conn.execute("CREATE TABLE replaced (v TEXT)")
        conn.commit()
    wal = committed_wal_bytes(live.rename(site / "seed"), "replaced")
    (site / "seed").rename(live)
    (site / "db.sqlite3-wal").write_bytes(wal)
    cfg = NyxmonRestoreConfig(
        host_name="m",
        site_path=str(site),
        logs_path=str(tmp_path / "logs"),
        search_root=str(archive.parent),
        archive=archive.name,
        staging_dir=str(tmp_path / "staging"),
        check_disk_space=False,
        create_safety_backup=False,
    )
    # Installing the archived database beside the live one fails (e.g. an unknown owner).
    failing_copy = 'copy_file() { case "$5" in *.restore.*) return 1 ;; esac; cp "$4" "$5"; chmod "$3" "$5"; }\n'
    done = run_script(
        restore(cfg).executed_commands[0],
        FILES / "restore.sh",
        tmp_path,
        stubs="du() { echo 4096; }\nflock() { :; }\n" + failing_copy,
        NYXMON_RESTORE_LOCK=str(tmp_path / "restore.lock"),
    )
    assert done.returncode != 0
    assert (site / "db.sqlite3-wal").read_bytes() == wal
    assert not list(site.glob("db.sqlite3.restore.*"))
    with closing(sqlite3.connect(live)) as conn:
        assert conn.execute("SELECT v FROM replaced").fetchall() == [("from the WAL",)]


def test_restore_refuses_a_non_file_at_a_database_companion_name(tmp_path: Path) -> None:
    archive = make_archive(tmp_path / "backups", "valid")
    site = tmp_path / "site"
    site.mkdir()
    live = site / "db.sqlite3"
    live.write_bytes(b"original")
    (site / "db.sqlite3-wal").write_bytes(b"live wal")
    (site / "db.sqlite3-journal").mkdir()
    cfg = NyxmonRestoreConfig(
        host_name="m",
        site_path=str(site),
        logs_path=str(tmp_path / "logs"),
        search_root=str(archive.parent),
        archive=archive.name,
        staging_dir=str(tmp_path / "staging"),
        check_disk_space=False,
        create_safety_backup=False,
        verify_sqlite=False,
    )
    done = run_script(
        restore(cfg).executed_commands[0],
        FILES / "restore.sh",
        tmp_path,
        stubs="du() { echo 4096; }\nflock() { :; }\n",
        NYXMON_RESTORE_LOCK=str(tmp_path / "restore.lock"),
    )
    assert done.returncode != 0
    assert "is not a regular file" in done.stderr
    assert live.read_bytes() == b"original"
    assert (site / "db.sqlite3-wal").read_bytes() == b"live wal"
    assert not list(site.glob("db.sqlite3.restore.*"))


def test_restore_archive_must_be_a_name_below_the_root() -> None:
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        NyxmonRestoreConfig(host_name="m", archive="/etc/shadow.tar.gz")


@pytest.mark.parametrize(
    "failure",
    [
        "none",
        "http",
        "http/",
        "http/./",
        "rollback",
        "snapshot",
        "locked",
        "disabled",
        "unit-copy",
        "reload",
        "stop-live",
        "bad-unit",
        "enable",
    ],
)
def test_restore_snapshot_survives_failure(tmp_path: Path, failure: str) -> None:
    # "http/", "http/./": unresolved site spellings keep the snapshot beside the site.
    suffix = failure[len("http") :] if failure.startswith("http") else ""
    failure = failure.removesuffix(suffix)
    site = tmp_path / "site"
    site.mkdir()
    db = site / "db.sqlite3"
    db.write_text("before")
    archive_root = tmp_path / "backup"
    write_restore_pair(archive_root / "media/logo", site / "media/logo")
    (archive_root / "database").mkdir(parents=True)
    (archive_root / "database/db.sqlite3").write_text("after!")
    (archive_root / "metadata.yml").write_text("timestamp: now\nhost: test\nsite_path: site\n")
    primary = "nyxmon.service"
    monitor = "nyxmon-monitor.service"
    unit_dir = tmp_path / "units"
    unit_dir.mkdir()
    original = tmp_path / "original"
    original.write_text("original")
    (unit_dir / primary).symlink_to(original)
    (archive_root / "systemd").mkdir()
    for name in (primary, monitor):
        (archive_root / "systemd" / name).write_text("replacement")
    with tarfile.open(tmp_path / "backup.tar.gz", "w:gz") as archive:
        archive.add(archive_root, arcname="backup")

    cfg = NyxmonRestoreConfig(
        host_name="test",
        archive="backup.tar.gz",
        search_root=str(tmp_path),
        site_path=f"{site}{suffix}",
        staging_dir=str(tmp_path / "stage"),
        logs_path=str(tmp_path / "logs"),
        validate_checksums=False,
        check_disk_space=False,
        verify_sqlite=False,
        fix_ownership=False,
        restore_system_files=failure != "disabled",
        health_retries=0,
    )
    (script,) = restore(cfg).executed_commands
    # Exercise the generated Bash with real tar/rsync and no host operations.
    doubles = r"""
UNITS=("$SEARCH_ROOT/units/nyxmon.service" "$SEARCH_ROOT/units/nyxmon-monitor.service")
ensure_dir() { mkdir -p "$4"; }
flock() {
    # Fail the run unless fd 9 is the host-wide lock, whatever the staging directory.
    echo probe >&9 && [ "$*" = "-n 9" ] && grep -q probe "$NYXMON_RESTORE_LOCK" || exit 99
    [ "$FAILURE" != locked ]
}
copy_file() { cp "$4" "$5"; }
du() { echo 1; }
missing_monitor() {
    # With system file restore disabled the monitor uses its vendor definition.
    [ "$FAILURE" != disabled ] && [ "$1" = nyxmon-monitor.service ] && [ ! -e "$SEARCH_ROOT/units/$1" ]
}
bad_monitor() {
    # systemd neither starts nor stops a unit whose definition it cannot load.
    [ "$FAILURE" = bad-unit ] && [ "$1" = nyxmon-monitor.service ] && [ -e "$SEARCH_ROOT/units/$1" ]
}
systemctl() {
    case "$1" in
        show)
            if [ "$3" = LoadState ]; then
                if bad_monitor "$5"; then echo bad-setting; return 0; fi
                if missing_monitor "$5"; then
                    echo not-found; return 4
                fi
                echo loaded
            else cat "$SEARCH_ROOT/$5"; fi ;;
        is-active) cat "$SEARCH_ROOT/$2" ;;
        stop)
            if missing_monitor "$2"; then return 5; fi
            if bad_monitor "$2"; then return 1; fi
            echo inactive > "$SEARCH_ROOT/$2" ;;
        start)
            if [ "$FAILURE" = snapshot ] && [ -e "$SITE.$SAFETY_PREFIX-$STAMP/partial" ]; then return 1; fi
            if bad_monitor "$2"; then return 1; fi
            echo "$2 $(cat "$SEARCH_ROOT/loaded")" >> "$SEARCH_ROOT/starts"
            echo active > "$SEARCH_ROOT/$2" ;;
        is-enabled) echo disabled; return 1 ;;
        enable) echo "$3" > "$SEARCH_ROOT/enabled"; [ "$FAILURE" != enable ] ;;
        disable) rm "$SEARCH_ROOT/enabled" ;;
        daemon-reload)
            if [ -e "$SEARCH_ROOT/probed" ] && [ "$FAILURE" = reload ]; then return 1; fi
            cat "${UNITS[0]}" > "$SEARCH_ROOT/loaded" ;;
        *) return 1 ;;
    esac
}
rsync() {
    local unit
    for unit in nyxmon.service nyxmon-monitor.service nyxmon-warning-digest.{timer,service}; do
        [ "$(cat "$SEARCH_ROOT/$unit")" = inactive ] || return 1
    done
    if [ "$FAILURE" = snapshot ]; then
        echo partial > "${!#}/partial"
        return 1
    fi
    if [ "$FAILURE" = rollback ] && [ "${!#}" = "$SITE/" ]; then
        return 1
    fi
    command rsync "$@"
}
curl() {
    if [ "$FAILURE" != disabled ]; then
        for unit in "${UNITS[@]}"; do cat "$unit" >> "$SEARCH_ROOT/probed-units"; done
    fi
    if [ "$FAILURE" = unit-copy ]; then
        rm "${UNITS[1]}" && mkdir "${UNITS[1]}"
    fi
    cat "$DB" > "$SEARCH_ROOT/probed"
    if [[ "$FAILURE" = none || "$FAILURE" = enable ]]; then echo 200; else echo 503; fi
}
"""
    units = ("nyxmon.service", "nyxmon-monitor.service", "nyxmon-warning-digest.timer")
    for unit in (*units, "nyxmon-warning-digest.service"):
        (tmp_path / unit).write_text("inactive\n" if unit == monitor and failure != "stop-live" else "active\n")
    script = script.replace("# nyxmon_restore:", doubles + "\n# nyxmon_restore:", 1)
    # A concurrent run with the same timestamp, and a lock left readable by an earlier version.
    other_run = tmp_path / "stage" / STAMP / "backup"
    other_run.mkdir(parents=True)
    (other_run / "metadata.yml").write_text("other run\n")
    lock = tmp_path / "run" / "restore.lock"
    lock.parent.mkdir()
    lock.write_text("")
    lock.chmod(0o644)
    result = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        timeout=15,
        env={**os.environ, "FAILURE": failure, "NYXMON_RESTORE_LOCK": str(lock)},
    )
    snapshot = tmp_path / f"site.pre-restore-{STAMP}"
    assert (result.returncode == 0) == (failure == "none"), result.stderr
    # Each run extracts into its own staging directory and removes only that one.
    assert list((tmp_path / "stage").iterdir()) == [tmp_path / "stage" / STAMP]
    assert (other_run / "metadata.yml").read_text() == "other run\n"
    assert stat.S_IMODE(lock.stat().st_mode) == 0o600
    assert (tmp_path / "enabled").exists() == (failure == "none")
    if failure == "stop-live":
        assert f"Could not stop {monitor}" in result.stderr
        assert db.read_text() == "before"
        assert not snapshot.exists()
        assert not (tmp_path / "probed").exists()
        return
    if failure == "locked":
        assert "Could not acquire the Nyxmon backup/restore lock" in result.stderr
        assert db.read_text() == "before"
        assert not snapshot.exists()
        assert not (tmp_path / "probed").exists()
        assert all((tmp_path / unit).read_text().strip() == "active" for unit in (primary, units[2]))
        return
    if failure == "bad-unit":
        assert snapshot.exists()
        assert db.read_text() == "before"
        assert (unit_dir / primary).readlink() == original
        assert not (unit_dir / monitor).exists()
        assert f"{primary} original" in (tmp_path / "starts").read_text()
        return
    if failure != "snapshot":
        assert (tmp_path / "probed").read_text() == "after!"
    assert db.read_text() == ("after!" if failure in ("none", "rollback") else "before")
    unit_snapshot = snapshot.with_name(snapshot.name + ".systemd")
    assert original.read_text() == "original"
    if failure not in ("snapshot", "disabled"):
        assert (tmp_path / "probed-units").read_text() == "replacementreplacement"
    if failure == "none":
        assert (site / "media/logo").read_bytes() == b"saved"
        assert not unit_snapshot.exists()
        assert not snapshot.exists()
    else:
        assert str(snapshot) in result.stderr
        assert "External logs" in result.stderr
        if failure in ("disabled", "snapshot"):
            assert not unit_snapshot.exists()
        else:
            assert str(unit_snapshot) in result.stderr
            assert (unit_snapshot / primary).readlink() == original
            assert (unit_snapshot / (monitor + ".absent")).is_file()
        if failure != "rollback":
            assert (unit_dir / primary).readlink() == original
            if failure != "unit-copy":
                assert not (unit_dir / monitor).exists()
        if failure in ("unit-copy", "reload"):
            assert str(unit_dir / monitor) in result.stderr
            assert "original" not in (tmp_path / "starts").read_text()
        elif failure != "rollback":
            assert f"{primary} original" in (tmp_path / "starts").read_text()
        if failure == "snapshot":
            assert "Snapshot incomplete" in result.stderr
            assert not snapshot.exists()
        else:
            assert (snapshot / db.name).read_text() == "before"
        for unit in units:
            state = "inactive" if failure in ("rollback", "reload", "unit-copy") or unit == monitor else "active"
            assert (tmp_path / unit).read_text().strip() == state
            assert f"{unit}: {state}" in result.stderr


def installed() -> dict[str, Any]:
    return {
        "for unit in nyxmon.service": [
            *("Id=nyxmon.service", "LoadState=loaded", "ActiveState=active", "UnitFileState=enabled", "---"),
            *("Id=nyxmon-monitor.service", "LoadState=loaded", "ActiveState=failed", "UnitFileState=enabled", "---"),
            *("Id=nyxmon-warning-digest.timer", "LoadState=not-found", "ActiveState=inactive", "---"),
            *("Id=nyxmon-recovery-notice.timer", "LoadState=not-found", "ActiveState=inactive", "---"),
        ],
        **{
            f"test -e {path} &&": ["yes"]
            for path in (
                "/etc/systemd/system/nyxmon.service",
                "/etc/systemd/system/nyxmon-monitor.service",
                "/etc/traefik/dynamic/nyxmon.yml",
                "/home/nyxmon",
            )
        },
        "find /home/nyxmon": [f"{SITE}/db.sqlite3"],
        "ps -u nyxmon": ["  1234"],
        "getent passwd nyxmon": ["nyxmon:x:999:999::/home/nyxmon:/bin/bash"],
        "getent group nyxmon": ["nyxmon:x:999:"],
        "find /tmp -mindepth 1": ["/tmp/nyxmon-restore"],
    }


def test_remove_takes_units_route_data_user_and_temp_files() -> None:
    result = run_deploy_fake(deploy_nyxmon_remove, NyxmonRemoveConfig(confirm=True), responses=installed())

    assert result.succeeded, result.error
    commands = result.executed_commands
    assert commands[:5] == [
        "systemctl stop nyxmon.service || true",
        "systemctl disable nyxmon.service || true",
        "systemctl disable nyxmon-monitor.service || true",
        "rm -rf /etc/systemd/system/nyxmon.service",
        "rm -rf /etc/systemd/system/nyxmon-monitor.service",
    ]
    # The route goes only while no Traefik transaction holds its host lock.
    assert commands[5:7] == [route_guard_command(), "rm -rf /etc/traefik/dynamic/nyxmon.yml"]
    assert commands[7].startswith("for pid in $(ps -u nyxmon")
    assert commands[8:] == [
        "rm -rf /home/nyxmon",
        "userdel -r nyxmon || true",
        "groupdel nyxmon || true",
        "rm -rf /tmp/nyxmon-restore",
        "systemctl daemon-reload",
    ]


def test_remove_takes_the_warning_digest_timer() -> None:
    responses = {
        **installed(),
        "for unit in nyxmon.service": [
            *("Id=nyxmon.service", "LoadState=not-found", "ActiveState=inactive", "---"),
            *("Id=nyxmon-monitor.service", "LoadState=not-found", "ActiveState=inactive", "---"),
            *(
                "Id=nyxmon-warning-digest.timer",
                "LoadState=loaded",
                "ActiveState=active",
                "UnitFileState=enabled",
                "---",
            ),
            *("Id=nyxmon-recovery-notice.timer", "LoadState=not-found", "ActiveState=inactive", "---"),
        ],
        "test -e /etc/systemd/system/nyxmon-warning-digest.timer &&": ["yes"],
        "test -e /etc/systemd/system/nyxmon-warning-digest.service &&": ["yes"],
    }
    result = run_deploy_fake(deploy_nyxmon_remove, NyxmonRemoveConfig(confirm=True), responses=responses)
    assert result.succeeded, result.error
    for command in (
        "systemctl stop nyxmon-warning-digest.timer || true",
        "systemctl disable nyxmon-warning-digest.timer || true",
        "rm -rf /etc/systemd/system/nyxmon-warning-digest.timer",
        "rm -rf /etc/systemd/system/nyxmon-warning-digest.service",
    ):
        assert command in result.executed_commands


def test_remove_takes_the_recovery_notice() -> None:
    paths = (
        "/etc/systemd/system/nyxmon-recovery-notice.timer",
        "/etc/systemd/system/nyxmon-recovery-notice.service",
        "/usr/local/libexec/nyxmon-recovery-notice.py",
        "/var/lib/nyxmon-recovery-notice",
    )
    responses = {
        **installed(),
        "for unit in nyxmon.service": [
            *("Id=nyxmon.service", "LoadState=not-found", "ActiveState=inactive", "---"),
            *("Id=nyxmon-monitor.service", "LoadState=not-found", "ActiveState=inactive", "---"),
            *("Id=nyxmon-warning-digest.timer", "LoadState=not-found", "ActiveState=inactive", "---"),
            "Id=nyxmon-recovery-notice.timer",
            *("LoadState=loaded", "ActiveState=active", "UnitFileState=enabled", "---"),
        ],
        **{f"test -e {path} &&": ["yes"] for path in paths},
    }

    result = run_deploy_fake(deploy_nyxmon_remove, NyxmonRemoveConfig(confirm=True), responses=responses)

    assert result.succeeded, result.error
    assert "systemctl stop nyxmon-recovery-notice.timer || true" in result.executed_commands
    for path in paths:
        assert f"rm -rf {path}" in result.executed_commands


def test_second_removal_changes_nothing() -> None:
    gone = {
        "for unit in nyxmon.service": [
            *("Id=nyxmon.service", "LoadState=not-found", "ActiveState=inactive", "---"),
            *("Id=nyxmon-monitor.service", "LoadState=not-found", "ActiveState=inactive", "---"),
            *("Id=nyxmon-warning-digest.timer", "LoadState=not-found", "ActiveState=inactive", "---"),
            *("Id=nyxmon-recovery-notice.timer", "LoadState=not-found", "ActiveState=inactive", "---"),
        ]
    }

    result = run_deploy_fake(deploy_nyxmon_remove, NyxmonRemoveConfig(confirm=True), responses=gone)

    assert result.succeeded, result.error
    assert result.changed_ops == []


def test_removal_needs_confirmation() -> None:
    result = run_deploy_fake(deploy_nyxmon_remove, NyxmonRemoveConfig(), responses=installed())

    assert "removal not confirmed" in str(result.error)
    assert result.executed_commands == []


def test_remove_only_owned_privacy_dropin_and_keep_operator_directory() -> None:
    directory = "/etc/systemd/system/nyxmon.service.d"
    responses = {
        **installed(),
        f"test -e {directory}/sqlite-privacy.conf &&": ["yes"],
        f"test -e {directory} &&": ["yes"],
        f"find {directory} -mindepth 1": [f"{directory}/operator.conf"],
    }
    run = run_deploy_fake(deploy_nyxmon_remove, NyxmonRemoveConfig(confirm=True), responses=responses)
    assert run.succeeded, run.error
    assert f"rm -rf {directory}/sqlite-privacy.conf" in run.executed_commands
    assert not any(f"rmdir -- {directory}" in command for command in run.executed_commands)
    assert not any(command == f"rm -rf {directory}" for command in run.executed_commands)


def test_remove_empty_privacy_directory_uses_nonrecursive_rmdir() -> None:
    directory = "/etc/systemd/system/nyxmon.service.d"
    run = run_deploy_fake(
        deploy_nyxmon_remove,
        NyxmonRemoveConfig(confirm=True),
        responses={**installed(), f"test -e {directory} &&": ["yes"]},
    )
    assert run.succeeded, run.error
    assert f"rmdir -- {directory}" in run.executed_commands
    assert f"rm -rf {directory}" not in run.executed_commands


def test_remove_directory_after_its_only_owned_dropin() -> None:
    directory = "/etc/systemd/system/nyxmon.service.d"
    run = run_deploy_fake(
        deploy_nyxmon_remove,
        NyxmonRemoveConfig(confirm=True),
        responses={
            **installed(),
            f"test -e {directory}/sqlite-privacy.conf &&": ["yes"],
            f"test -e {directory} &&": ["yes"],
        },
    )
    assert run.succeeded, run.error
    commands = run.executed_commands
    assert commands.index(f"rm -rf {directory}/sqlite-privacy.conf") < commands.index(f"rmdir -- {directory}")


@pytest.mark.parametrize(
    "flag_value",
    [
        "false",
        "true",
        "",
        "true\ninclude_cache: false",
        "true\ninclude_cache : false",
        "true\n'include_cache': false",
        # Not a YAML boolean; YAML reads it as a string.
        "TrUe",
        # The same key spelled with an escape or as an explicit key.
        'true\n"include_\\x63ache": false',
        "true\n? include_cache\n: false",
        # An indented line continues the value: YAML reads the string "true more".
        "true\n  more",
    ],
)
def test_restore_optional_cache(tmp_path: Path, flag_value: str) -> None:
    archive = make_archive(tmp_path / "backups", "valid")
    payload = archive.parent / "snapshot"
    (payload / "cache").mkdir()
    if flag_value:
        with (payload / "metadata.yml").open("a") as metadata:
            metadata.write(f"include_cache: {flag_value}\n")
    else:
        (payload / "cache/legacy").touch()
    repack(payload)
    site = tmp_path / "site"
    cache = site / "cache"
    cache.mkdir(parents=True, mode=0o700)
    live = cache / "live"
    live.write_text("keep")
    for dry_run in (True, False):
        cfg = NyxmonRestoreConfig(
            host_name="m",
            site_path=str(site),
            logs_path=str(tmp_path / "logs"),
            archive=archive.name,
            search_root=str(archive.parent),
            staging_dir=str(tmp_path / "stage"),
            dry_run=dry_run,
            validate_checksums=False,
            check_disk_space=False,
            create_safety_backup=False,
        )
        done = run_script(
            restore(cfg).executed_commands[0],
            FILES / "restore.sh",
            tmp_path,
            stubs="du() { echo 4096; }\nflock() { :; }\n",
            NYXMON_RESTORE_LOCK=str(tmp_path / "restore.lock"),
        )
        assert done.returncode == 0, done.stderr
        included = flag_value == "true"
        assert ("cache: restore" if included else "cache: skipped") in done.stdout
        if dry_run or not included:
            assert live.read_text() == "keep"
            assert cache.stat().st_mode & 0o777 == 0o700
            assert not (cache / "legacy").exists()
            assert not any(line.startswith("chown_tree") for line in calls(tmp_path))
        else:
            assert list(cache.iterdir()) == []
            assert cache.stat().st_mode & 0o777 == 0o755


def test_restore_refuses_a_dangling_skipped_logs_link_with_a_trailing_slash(tmp_path: Path) -> None:
    archive = make_archive(tmp_path / "backups", "valid")
    logs = tmp_path / "logs-link"
    logs.symlink_to(tmp_path / "gone")
    (tmp_path / "site").mkdir()
    cfg = NyxmonRestoreConfig(
        host_name="m",
        site_path=str(tmp_path / "site"),
        logs_path=f"{logs}/",
        archive=archive.name,
        search_root=str(archive.parent),
        staging_dir=str(tmp_path / "stage"),
        validate_checksums=False,
        check_disk_space=False,
        create_safety_backup=False,
    )
    done = run_script(
        restore(cfg).executed_commands[0],
        FILES / "restore.sh",
        tmp_path,
        stubs="du() { echo 4096; }\nflock() { :; }\n",
        NYXMON_RESTORE_LOCK=str(tmp_path / "restore.lock"),
    )
    assert done.returncode != 0
    assert "dangling symlink" in done.stderr
    assert not any(line.startswith("systemctl") for line in calls(tmp_path))


@pytest.mark.parametrize("dry_run", [True, False])
def test_restore_refuses_two_planned_copies_before_service_stop(tmp_path: Path, dry_run: bool) -> None:
    archive = make_archive(tmp_path / "backups", "valid")
    payload = archive.parent / "snapshot"
    for name in ("media", "logs"):
        (payload / name).mkdir()
    with (payload / "metadata.yml").open("a") as metadata:
        metadata.write("include_logs: true\n")
    repack(payload)
    site = tmp_path / "site"
    media = site / "media"
    logs = media / "logs"
    logs.mkdir(parents=True)
    for dest in (media, logs):
        (dest / "marker").write_text(dest.name)
    cfg = NyxmonRestoreConfig(
        host_name="m",
        site_path=str(site),
        logs_path=str(logs),
        archive=archive.name,
        search_root=str(archive.parent),
        staging_dir=str(tmp_path / "stage"),
        dry_run=dry_run,
        validate_checksums=False,
        check_disk_space=False,
    )
    done = run_script(
        restore(cfg).executed_commands[0],
        FILES / "restore.sh",
        tmp_path,
        NYXMON_RESTORE_LOCK=str(tmp_path / "restore.lock"),
    )
    assert done.returncode != 0
    assert "media (" in done.stderr
    assert "logs (" in done.stderr
    assert not any(line.startswith("systemctl") for line in calls(tmp_path))
    for dest in (media, logs):
        assert (dest / "marker").read_text() == dest.name


@pytest.mark.parametrize("case", ["large-tie", "explicit", "empty", "search-error"])
def test_restore_archive_selection(tmp_path: Path, case: str) -> None:
    archive = make_archive(tmp_path / "backups", "valid")
    cfg = NyxmonRestoreConfig(
        host_name="m",
        site_path=str(tmp_path),
        search_root=str(archive.parent),
        archive=archive_selection(archive, case),
        staging_dir=str(tmp_path / "staging"),
        check_disk_space=False,
        dry_run=True,
    )
    done = run_script(restore(cfg).executed_commands[0], FILES / "restore.sh", tmp_path, stubs="du() { echo 4096; }\n")
    check_archive_selection(done, case)
    assert calls(tmp_path) == []
