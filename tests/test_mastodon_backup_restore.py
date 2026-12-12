"""Mastodon backup and restore: planned operations and the host scripts against fake PostgreSQL tools.

The script tests run the planned scripts with bash in a temporary tree. The
PostgreSQL tools, ``systemctl`` and ``bundle`` are recording stand-ins on
``PATH``: a "database" is a file ``<name>.db`` below ``$PGDATA_DIR``, a dump is
``PGDMP`` plus that file's content. Nothing here reads a real secret.
"""

from __future__ import annotations

import logging
import os
import shlex
import shutil
import subprocess
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from pyinfra.connectors.fake import FakeConnector

from ops_deploy.core.secrets import SecretRef, SecretValues
from ops_deploy.services.mastodon import (
    MastodonBackupConfig,
    MastodonRestoreConfig,
    backup_restore,
    deploy_mastodon_backup,
    deploy_mastodon_restore,
)
from ops_deploy.services.mastodon.backup_restore import FILES, manifest
from ops_deploy.testing import FakeRun, run_deploy_fake
from tests import fakehost, stubs
from tests.lifecycle_scripts import assignments, calls, repack, run_script

STAMP = "20261104T120000"
LATER = "20261104T130000"
# A fixture password with the characters the passfile escapes.
PASSWORD = "fixture:pass\\word"
SECRETS = SecretValues(SecretRef("secrets/staging/mastodon.yml"), {"postgres_password": PASSWORD})
SERVICES = ["mastodon-web", "mastodon-sidekiq", "mastodon-streaming", "mastodon-nginx"]


def responses(stamp: str = STAMP) -> dict[str, Any]:
    return {"date +%Y%m%dT%H%M%S": [stamp], **fakehost.LINUX}


def body(result: FakeRun) -> tuple[str, str]:
    """The bash script of the ``secret_stdin`` operation and the stdin it got."""

    ((command, stdin),) = result.stdin
    assert command in result.executed_commands
    assert command.startswith("bash -c ")
    return shlex.split(command)[2], stdin


def backup(cfg: MastodonBackupConfig, secrets: SecretValues | None = SECRETS, stamp: str = STAMP) -> FakeRun:
    return run_deploy_fake(deploy_mastodon_backup, cfg, secrets, responses=responses(stamp))


def restore(cfg: MastodonRestoreConfig, secrets: SecretValues | None = SECRETS) -> FakeRun:
    return run_deploy_fake(deploy_mastodon_restore, cfg, secrets, responses=fakehost.LINUX)


# -- defaults and validation ------------------------------------------------------


def test_connection_flags_follow_the_role() -> None:
    r = MastodonRestoreConfig()
    assert r.conn_args() == ("--host=localhost", "--port=5432", "--username=mastodon")
    assert r.admin_args() == ("--port=5432",)
    remote = MastodonRestoreConfig(postgres_host="db.internal", postgres_port=None)
    assert remote.conn_args() == ("--host=db.internal", "--username=mastodon")
    assert remote.admin_args() == ("--host=db.internal",)


@pytest.mark.parametrize("archive", ["../x.tar.gz", "/opt/backups/mastodon/a.tar.gz", "a b.tar.gz", "x.tar.zst"])
def test_restore_archive_must_be_a_name_below_the_root(archive: str) -> None:
    with pytest.raises(ValidationError):
        MastodonRestoreConfig(archive=archive)


@pytest.mark.parametrize(
    "values",
    [
        {"staging_dir": "/opt/backups"},
        {"staging_dir": "/opt/backups/mastodon"},
        {"staging_dir": "/home/mastodon/live/tmp"},
        {"staging_dir": "/var/backups"},
        {"staging_dir": "/etc/systemd/system/x"},
        {"staging_dir": "/home"},
        {"media_safety_root": "/home/mastodon/live/public/system/pre"},
        {"media_safety_root": "/home/mastodon/live/public"},
        {"staging_dir": "/var/tmp/x/../y"},
    ],
)
def test_restore_paths_that_overlap_are_refused(values: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        MastodonRestoreConfig.model_validate(values)


def test_backup_root_must_lie_apart_from_the_site() -> None:
    with pytest.raises(ValidationError):
        MastodonBackupConfig(root="/home/mastodon/live/backups")


# -- planned operations -----------------------------------------------------------


def test_backup_plans_one_script_with_the_password_on_stdin(tmp_path: Path) -> None:
    cfg = MastodonBackupConfig(local_dir=tmp_path / "local")

    result = backup(cfg)

    assert result.succeeded, result.error
    script, stdin = body(result)
    assert stdin == f"{PASSWORD}\n"
    assert PASSWORD not in result.all_text()
    values = assignments(script)
    assert values["DIR"] == f"/opt/backups/mastodon/manual-{STAMP}"
    assert values["PG_BECOME"] == "root"
    assert values["SERVICES"] == "(mastodon-web mastodon-sidekiq mastodon-streaming mastodon-nginx)"
    assert values["EXCLUDES"] == "('/cache/***')"
    assert result.changed_ops == [
        f"Mastodon backup | Back up Mastodon into /opt/backups/mastodon/manual-{STAMP}",
        "Mastodon backup | Report unfinished Mastodon backups",
        f"Mastodon backup | Ensure {tmp_path / 'local'} (0700)",
        "Mastodon backup | Fetch the backup archive",
        "Mastodon backup | Restrict the local archive copy (0600)",
        "Mastodon backup | Keep the newest 7 Mastodon backups",
    ]
    prune = result.executed_commands[-1]
    assert assignments(prune)["GLOB"] == "manual-*"
    assert (tmp_path / "local").stat().st_mode & 0o777 == 0o700


def test_backup_retain_all_prefixes_and_no_pruning() -> None:
    every = backup(MastodonBackupConfig(fetch_local=False, retain_all_prefixes=True, prefix="pre-upgrade"))
    assert every.succeeded, every.error
    assert assignments(every.executed_commands[-1])["GLOB"] == "*"
    kept = backup(MastodonBackupConfig(fetch_local=False, retain=0))
    assert kept.succeeded, kept.error
    assert len(kept.executed_commands) == 1


def test_backup_without_secrets_sends_an_empty_line() -> None:
    result = backup(MastodonBackupConfig(fetch_local=False), secrets=None)

    assert result.succeeded, result.error
    assert body(result)[1] == "\n"


@pytest.mark.parametrize("action", ["backup", "restore"])
def test_password_with_a_line_break_is_refused(action: str) -> None:
    broken = SecretValues(SecretRef("secrets/staging/mastodon.yml"), {"postgres_password": "a\nb"})

    if action == "backup":
        result = backup(MastodonBackupConfig(fetch_local=False), secrets=broken)
    else:
        result = restore(MastodonRestoreConfig(), secrets=broken)

    assert "cannot contain line breaks" in str(result.error)
    assert result.executed_commands == []


def test_manifest_matches_the_role_content() -> None:
    cfg = MastodonBackupConfig()

    text = manifest(cfg, stamp=STAMP, version="")

    assert text.splitlines()[5] == 'media_rsync_excludes: ["/cache/***"]'
    assert yaml.safe_load(text) == {
        "version": "",
        "timestamp": STAMP,
        "archive": f"manual-{STAMP}.tar.gz",
        "database_dump": "mastodon.dump",
        "media_root": "/home/mastodon/live/public/system",
        "media_rsync_excludes": ["/cache/***"],
        "env_file": "/home/mastodon/live/.env.production",
        "traefik_config": "/etc/traefik/dynamic/mastodon.yml",
        "nginx_config": "/etc/mastodon/nginx.conf",
    }


def test_restore_plans_one_labelled_script() -> None:
    result = restore(MastodonRestoreConfig(archive="manual-1.tar.gz"))

    assert result.succeeded, result.error
    script, stdin = body(result)
    assert stdin == f"{PASSWORD}\n"
    assert PASSWORD not in result.all_text()
    values = assignments(script)
    assert values["ARCHIVE"] == "manual-1.tar.gz"
    assert values["CONN_ARGS"] == "(--host=localhost --port=5432 --username=mastodon)"
    assert values["ADMIN_ARGS"] == "(--port=5432)"
    assert values["SAFETY_DIR"].startswith("/var/backups/mastodon-pre-restore/2")
    assert values["SAFETY_DIR"].endswith("Z")
    assert values["MEDIA_SAFETY"] == "/home/mastodon/media-pre-restore/" + values["SAFETY_DIR"].rsplit("/", 1)[1]
    assert values["PG_BECOME"] == "postgres"
    assert values["EMPTY_MEDIA_CONFIRMED"] == "0"
    assert result.changed_ops == ["Mastodon restore | Restore Mastodon", "Mastodon restore | Show the restore report"]
    assert result.function_calls == ["report"]
    assert result.mutating_changed_ops == ["Mastodon restore | Restore Mastodon"]
    dry = restore(MastodonRestoreConfig(dry_run=True))
    assert dry.changed_ops == [
        "Mastodon restore | Restore Mastodon (dry run)",
        "Mastodon restore | Show the restore report",
    ]


def test_the_restore_report_is_logged_without_verbosity(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    # pyinfra prints a command's output only at -vvv; the report logs it at INFO.
    class Done:
        stdout_lines = (
            "Restore archive: /opt/backups/mastodon/manual-1.tar.gz",
            "Components: database=yes, media=EMPTY",
        )

    monkeypatch.setattr(backup_restore, "host", SimpleNamespace(print_prefix="[staging] "))
    with caplog.at_level(logging.INFO, logger="pyinfra"):
        backup_restore.report(Done())  # type: ignore[arg-type]

    assert [r.getMessage() for r in caplog.records if r.name == "pyinfra" and r.levelno == logging.INFO] == [
        "[staging] Restore archive: /opt/backups/mastodon/manual-1.tar.gz",
        "[staging] Components: database=yes, media=EMPTY",
    ]


# -- the host scripts ---------------------------------------------------------------

GNUBIN = Path("/opt/homebrew/opt/coreutils/libexec/gnubin")
PATH = f"{GNUBIN}:{os.environ['PATH']}" if GNUBIN.is_dir() else os.environ["PATH"]


def _tools() -> bool:
    if shutil.which("rsync", path=PATH) is None:
        return False
    probe = subprocess.run(
        ["bash", "-c", "stat -c %Y . && printf 'a\\0' | tail -z -n +1 && cp --version"],
        capture_output=True,
        env={"PATH": PATH},
    )
    return probe.returncode == 0


needs_tools = pytest.mark.skipif(not _tools(), reason="needs GNU stat, tail, cp and rsync, as on the Linux targets")

FAKE_TOOL = r"""#!/usr/bin/env bash
set -euo pipefail
name=${0##*/}
printf '%s %s\n' "$name" "$*" >>"$LOG"
if [ -n "${PGPASSFILE:-}" ]; then
    printf '%s\n' "$PGPASSFILE" >>"$LOG.passfiles"
    cat "$PGPASSFILE" >>"$LOG.pgpass"
fi
args=("$@")
db="" file="" list=0
for ((i = 0; i < ${#args[@]}; i++)); do
    case ${args[i]} in
        --dbname=*) db=${args[i]#--dbname=} ;;
        --file=*) file=${args[i]#--file=} ;;
        --file) file=${args[i + 1]}; i=$((i + 1)) ;;
        --set=target=*) target=${args[i]#--set=target=} ;;
        --list) list=1 ;;
        --*) ;;
        *) last=${args[i]} ;;
    esac
done
valid() { [ "$(head -n 1 "$1")" = PGDMP ]; }
case $name in
    pg_dump)
        [ -z "${PG_DUMP_FAILS:-}" ] || exit 1
        [ -n "$db" ] || db=$last
        [ -e "$PGDATA_DIR/$db.db" ] || { echo "pg_dump: database \"$db\" does not exist" >&2; exit 1; }
        { echo PGDMP; cat "$PGDATA_DIR/$db.db"; } >"$file"
        if [ -n "${CORRUPT_SAFETY_DUMP:-}" ]; then echo TRUNCATED >>"$file"; fi
        ;;
    pg_restore)
        dump=$last
        valid "$dump" || { echo "pg_restore: input file does not appear to be a valid archive" >&2; exit 1; }
        if [ "$list" = 1 ]; then
            echo ";"
            [ -n "${NO_TABLE_DATA:-}" ] || echo "4123; 0 16385 TABLE DATA public statuses mastodon"
        elif [ "$(tail -n 1 "$dump")" = TRUNCATED ]; then
            echo "pg_restore: unexpected end of data" >&2
            exit 1
        elif [ -n "$db" ]; then
            if [ -n "${PG_RESTORE_FAILS_FOR:-}" ] && [[ $dump == *"$PG_RESTORE_FAILS_FOR"* ]]; then
                [ -z "${ACTIVE_AFTER_FAILURE:-}" ] || echo active >"$LOG.state"
                echo "pg_restore: error: could not execute query" >&2
                exit 1
            fi
            tail -n +2 "$dump" >"$PGDATA_DIR/$db.db"
        fi
        ;;
    psql)
        if [ -n "${target:-}" ]; then
            [ "$db" = postgres ]
            if [ -e "$PGDATA_DIR/$target.db" ]; then echo t; else echo "${PSQL_ABSENT_REPLY-f}"; fi
        else
            if [ -n "${PSQL_FAILS:-}" ]; then echo "psql: error: connection refused" >&2; exit 2; fi
            [ -e "$PGDATA_DIR/$db.db" ] || { echo "psql: error: FATAL:  database \"$db\" does not exist" >&2; exit 2; }
            echo "${PSQL_PRESENT_REPLY-1}"
        fi
        ;;
    dropdb) rm -f "$PGDATA_DIR/$last.db" ;;
    createdb)
        [ ! -e "$PGDATA_DIR/$last.db" ] || { echo "createdb: database exists" >&2; exit 1; }
        : >"$PGDATA_DIR/$last.db"
        ;;
    systemctl) ;;
    bundle) [ -z "${MIGRATE_FAILS:-}" ] || exit 1 ;;
esac
"""

# The parent shell's systemctl and runuser (child bash processes use the PATH stand-ins).
STUBS = r"""
runuser() { printf 'runuser %s\n' "$*" >>"$LOG"; shift 3; "$@"; }
systemctl() {
    printf 'systemctl %s\n' "$*" >>"$LOG"
    case $1 in
        stop) [ -z "${SYSTEMCTL_STOP_FAILS:-}" ] ;;
        is-active) if [ -e "$LOG.state" ]; then cat "$LOG.state"; else printf 'inactive\n'; fi ;;
        show) printf 'loaded\n' ;;
        *) return 0 ;;
    esac
}
"""


BACKUP_STUBS = (
    STUBS
    + r"""
systemctl() {
    printf 'systemctl %s\n' "$*" >>"$LOG"
    local unit=${!#} state="$LOG.${!#}"
    case $1 in
        show)
            [ "$2" = "--property=ActiveState,Job" ] || return 1
            if [ -f "$state" ]; then echo "ActiveState=$(cat "$state")"; else echo ActiveState=inactive; fi
            if [ "$unit" = "${JOB_PENDING:-}" ]; then echo Job=663; else echo Job=; fi ;;
        stop)
            [ "$unit" != "${STOP_FAILS:-}" ] || return 1
            [ "$unit" = "${STAYS_ACTIVE:-}" ] || echo inactive >"$state" ;;
        start)
            if [ -n "${INTERRUPT_START:-}" ] && [ ! -e "$LOG.interrupted" ]; then
                touch "$LOG.interrupted"
                exit 23
            fi
            [ "$unit" != "${START_FAILS:-}" ] && [ -f "$state" ] || return 1
            echo active >"$state" ;;
        daemon-reload) ;;
        *) return 1 ;;
    esac
}
rsync() { printf 'rsync %s\n' "$*" >>"$LOG"; command rsync "$@"; }
"""
)


def tools(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name in ("pg_dump", "pg_restore", "psql", "dropdb", "createdb", "systemctl"):
        stubs.install(bin_dir / name, FAKE_TOOL)
    return bin_dir


def make_site(p: dict[str, Path], marker: str) -> None:
    media = p["site"] / "public" / "system"
    for sub in ("accounts/avatars", "cache/remote"):
        (media / sub).mkdir(parents=True, exist_ok=True)
    (media / "accounts" / "avatars" / "me.png").write_text(f"{marker}\n")
    (media / "cache" / "remote" / "x.png").write_text(f"{marker}\n")
    (p["site"] / ".env.production").write_text(f"MARKER={marker}\n")
    (p["pgdata"] / "mastodon.db").write_text(f"rows {marker}\n")


def tree(tmp_path: Path) -> dict[str, Path]:
    names = ("site", "etc", "units", "backups", "staging", "safety", "msafety", "pgdata", "rbenv", "home")
    p = {name: tmp_path / name for name in names}
    for name in ("etc", "units", "pgdata", "home"):
        p[name].mkdir()
    (p["rbenv"] / "bin").mkdir(parents=True)
    stubs.install(p["rbenv"] / "bin" / "bundle", FAKE_TOOL)
    make_site(p, "original")
    for name in SERVICES:
        (tmp_path / f"calls.log.{name}").write_text("active\n")
        (p["units"] / f"{name}.service").write_text(f"[Service]\n# {name}\n")
    (p["etc"] / "mastodon.yml").write_text("http: {}\n")
    (p["etc"] / "nginx.conf").write_text("events {}\n")
    return p


def site(p: dict[str, Path]) -> dict[str, Any]:
    return {
        "site_path": str(p["site"]),
        "env_file": str(p["site"] / ".env.production"),
        "media_path": str(p["site"] / "public" / "system"),
        "systemd_units": tuple(str(p["units"] / f"{name}.service") for name in SERVICES),
        "traefik_config_path": str(p["etc"] / "mastodon.yml"),
        "nginx_config_path": str(p["etc"] / "nginx.conf"),
    }


def env(p: dict[str, Path], tmp_path: Path, **extra: str) -> dict[str, str]:
    return {"PATH": f"{tools(tmp_path)}:{PATH}", "PGDATA_DIR": str(p["pgdata"]), **extra}


def take_backup(p: dict[str, Path], tmp_path: Path, *, stamp: str = STAMP, **extra: Any) -> Path:
    cfg = MastodonBackupConfig(root=str(p["backups"]), fetch_local=False, retain=0, **site(p), **extra)
    result = backup(cfg, stamp=stamp)
    assert result.succeeded, result.error
    script, stdin = body(result)
    done = run_script(script, FILES / "backup.sh", tmp_path, stubs=BACKUP_STUBS, stdin=stdin, **env(p, tmp_path))
    assert done.returncode == 0, done.stderr
    return p["backups"] / f"manual-{stamp}"


def restore_script(p: dict[str, Path], **extra: Any) -> tuple[str, str]:
    cfg = MastodonRestoreConfig(
        root=str(p["backups"]),
        staging_dir=str(p["staging"]),
        safety_root=str(p["safety"]),
        media_safety_root=str(p["msafety"]),
        systemd_unit_dir=str(p["units"]),
        home_path=str(p["home"]),
        rbenv_root=str(p["rbenv"]),
        **site(p),
        **extra,
    )
    return body(restore(cfg))


def run_restore(p: dict[str, Path], tmp_path: Path, *, stubs: str = "", env_extra: Any = None, **extra: Any) -> Any:
    script, stdin = restore_script(p, **extra)
    (tmp_path / "calls.log").unlink(missing_ok=True)
    return run_script(
        script,
        FILES / "restore.sh",
        tmp_path,
        stubs=STUBS + stubs,
        stdin=stdin,
        **env(p, tmp_path, **(env_extra or {})),
    )


def events(tmp_path: Path) -> list[str]:
    """The recorded calls without the ``runuser`` wrappers (their commands are recorded too)."""

    return [line for line in calls(tmp_path) if not line.startswith("runuser ")]


def media(p: dict[str, Path]) -> Path:
    return p["site"] / "public" / "system"


def live_files(p: dict[str, Path]) -> dict[str, str]:
    """The live media's files (relative path: content)."""

    return {path.relative_to(media(p)).as_posix(): path.read_text() for path in media(p).rglob("*") if path.is_file()}


def safety_dirs(p: dict[str, Path]) -> list[Path]:
    return sorted(p["safety"].iterdir()) if p["safety"].exists() else []


@needs_tools
def test_backup_script_writes_the_role_layout(tmp_path: Path) -> None:
    p = tree(tmp_path)
    (p["backups"]).mkdir()
    old = p["backups"] / "old.tar.gz"
    old.write_text("x")
    old.chmod(0o644)

    directory = take_backup(p, tmp_path)

    assert (directory / "database" / "mastodon.dump").read_text() == "PGDMP\nrows original\n"
    assert (directory / "media" / "accounts" / "avatars" / "me.png").exists()
    assert not (directory / "media" / "cache" / "remote").exists()
    assert (directory / "config" / "mastodon.env").read_text() == "MARKER=original\n"
    assert sorted(path.name for path in (directory / "systemd").iterdir()) == sorted(f"{s}.service" for s in SERVICES)
    assert (directory / "traefik" / "mastodon.yml").read_text() == "http: {}\n"
    assert (directory / "nginx" / "nginx.conf").read_text() == "events {}\n"
    meta = yaml.safe_load((directory / "manifest.yml").read_text())
    assert meta["timestamp"] == STAMP
    assert meta["version"] == ""  # no VERSION file: the role's empty stdout
    assert not (directory / "manifest.yml.new").exists()
    archive = p["backups"] / f"manual-{STAMP}.tar.gz"
    assert archive.stat().st_mode & 0o777 == 0o600
    assert old.stat().st_mode & 0o777 == 0o600
    with tarfile.open(archive) as tar:
        assert {name.split("/")[0] for name in tar.getnames()} == {f"manual-{STAMP}"}
    log = events(tmp_path)
    stops = [f"systemctl stop {s}" for s in SERVICES]
    starts = [f"systemctl start {s}" for s in SERVICES]
    shows = [f"systemctl show --property=ActiveState,Job {s}" for s in SERVICES]
    assert log[:12] == [*shows, *stops, *shows]
    assert log[12].startswith("pg_dump --host=localhost --port=5432 --username=mastodon --format=custom --compress=9")
    assert log[13].startswith("rsync ")
    assert log[14:] == ["systemctl daemon-reload", *(line for pair in zip(starts, shows, strict=True) for line in pair)]
    # The password went through a private passfile only, removed afterwards.
    assert (tmp_path / "calls.log.pgpass").read_text() == "*:*:*:*:fixture\\:pass\\\\word\n"
    (passfile,) = (tmp_path / "calls.log.passfiles").read_text().split()
    assert "/mastodon_backup-pgpass-" in passfile
    assert not Path(passfile).exists()


@needs_tools
def test_backup_script_reads_the_version_file(tmp_path: Path) -> None:
    p = tree(tmp_path)
    (p["site"] / "VERSION").write_text(" 4.7.4\n")

    directory = take_backup(p, tmp_path)

    assert yaml.safe_load((directory / "manifest.yml").read_text())["version"] == "4.7.4"


@needs_tools
@pytest.mark.parametrize("failure", ["dump", "env"])
def test_backup_script_starts_the_services_again_after_a_failure(tmp_path: Path, failure: str) -> None:
    p = tree(tmp_path)
    if failure == "env":
        (p["site"] / ".env.production").unlink()
    cfg = MastodonBackupConfig(root=str(p["backups"]), fetch_local=False, retain=0, **site(p))
    script, stdin = body(backup(cfg))

    extra = {"PG_DUMP_FAILS": "1"} if failure == "dump" else {}
    done = run_script(
        script, FILES / "backup.sh", tmp_path, stubs=BACKUP_STUBS, stdin=stdin, **env(p, tmp_path, **extra)
    )

    assert done.returncode != 0
    log = events(tmp_path)
    assert [line for line in log if line.startswith("systemctl start")] == [f"systemctl start {s}" for s in SERVICES]
    assert not (p["backups"] / f"manual-{STAMP}.tar.gz").exists()


@needs_tools
@pytest.mark.parametrize(
    "failure", ["none", "partial-stop", "still-active", "initial-unknown", "queued-start", "dump", "restart"]
)
def test_backup_preserves_mixed_service_states(tmp_path: Path, failure: str) -> None:
    p = tree(tmp_path)
    web, worker, streaming, nginx = SERVICES
    (tmp_path / f"calls.log.{streaming}").write_text("inactive")
    (tmp_path / f"calls.log.{nginx}").unlink()  # Optional unit missing.
    extra = {}
    if failure == "partial-stop":
        extra["STOP_FAILS"] = worker
    elif failure == "still-active":
        extra["STAYS_ACTIVE"] = worker
    elif failure == "initial-unknown":
        (tmp_path / f"calls.log.{worker}").write_text("activating")
    elif failure == "queued-start":
        (tmp_path / f"calls.log.{worker}").write_text("inactive")
        extra["JOB_PENDING"] = worker
    elif failure == "dump":
        extra["PG_DUMP_FAILS"] = "1"
    elif failure == "restart":
        extra["START_FAILS"] = web

    cfg = MastodonBackupConfig(root=str(p["backups"]), fetch_local=False, retain=0, **site(p))
    script, stdin = body(backup(cfg))
    done = run_script(
        script, FILES / "backup.sh", tmp_path, stubs=BACKUP_STUBS, stdin=stdin, **env(p, tmp_path, **extra)
    )
    log = events(tmp_path)
    assert (done.returncode == 0) == (failure == "none")
    assert (p["backups"] / f"manual-{STAMP}.tar.gz").exists() == (failure == "none")
    if failure in ("partial-stop", "still-active", "initial-unknown", "queued-start"):
        assert not any(line.startswith(("pg_dump ", "rsync ")) for line in log)
        assert worker in done.stderr
    if failure in ("initial-unknown", "queued-start"):
        assert not any(line.startswith(("systemctl stop ", "systemctl start ")) for line in log)
    else:
        assert [line for line in log if line.startswith("systemctl start ")] == [
            f"systemctl start {web}",
            f"systemctl start {worker}",
        ]
        assert (tmp_path / f"calls.log.{worker}").read_text().strip() == "active"
    if failure == "restart":
        assert web in done.stderr
    assert (tmp_path / f"calls.log.{streaming}").read_text() == "inactive"
    assert not (tmp_path / f"calls.log.{nginx}").exists()


@needs_tools
def test_backup_script_recovers_after_interrupted_resume(tmp_path: Path) -> None:
    p = tree(tmp_path)
    cfg = MastodonBackupConfig(root=str(p["backups"]), fetch_local=False, retain=0, **site(p))
    script, stdin = body(backup(cfg))
    # Exit the script mid-resume, entering its EXIT trap as a disconnect would.
    done = run_script(
        script, FILES / "backup.sh", tmp_path, stubs=BACKUP_STUBS, stdin=stdin, **env(p, tmp_path, INTERRUPT_START="1")
    )
    assert done.returncode == 23
    assert all((tmp_path / f"calls.log.{unit}").read_text().strip() == "active" for unit in SERVICES)
    assert not (p["backups"] / f"manual-{STAMP}.tar.gz").exists()


@needs_tools
def test_backup_script_without_stopping_or_media(tmp_path: Path) -> None:
    p = tree(tmp_path)

    directory = take_backup(p, tmp_path, stop_services=False, include_media=False, storage_driver="local")

    assert list((directory / "media").iterdir()) == []
    assert not any(line.startswith("systemctl") for line in events(tmp_path))


def prune_command(root: Path, **extra: Any) -> str:
    cfg = MastodonBackupConfig(root=str(root), fetch_local=False, **extra)
    result = backup(cfg)
    assert result.succeeded, result.error
    return result.executed_commands[-1]


@needs_tools
@pytest.mark.parametrize("existing", ["archive", "directory", "reservation"])
def test_backup_claim_precedes_service_stop(tmp_path: Path, existing: str) -> None:
    p = tree(tmp_path)
    root = p["backups"]
    root.mkdir()
    name = f"manual-{STAMP}"
    path = root / {"archive": f"{name}.tar.gz", "directory": name, "reservation": f".{name}.work"}[existing]
    if existing == "archive":
        path.write_bytes(b"finished")
    else:
        path.mkdir()
        (path / "marker").touch()

    cfg = MastodonBackupConfig(root=str(root), fetch_local=False, **site(p))
    script, stdin = body(backup(cfg))
    done = run_script(script, FILES / "backup.sh", tmp_path, stubs=BACKUP_STUBS, stdin=stdin, **env(p, tmp_path))
    assert done.returncode != 0
    assert events(tmp_path) == []
    assert list(root.iterdir()) == [path]
    if existing == "archive":
        assert path.read_bytes() == b"finished"
    else:
        assert (path / "marker").is_file()


@needs_tools
def test_short_tar_write_keeps_previous_generation_and_allows_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = tree(tmp_path)
    old = take_backup(p, tmp_path)
    archive = old.with_suffix(".tar.gz")
    original = archive.read_bytes()
    cfg = MastodonBackupConfig(root=str(p["backups"]), local_dir=tmp_path / "local", prefix="-staging", **site(p))
    script, stdin = body(backup(cfg, stamp=LATER))
    short_write = """
tar() {
    printf partial > "$4"
    find "$ROOT" -mindepth 1 -maxdepth 1 ! -name '.*' > "$LOG.visible"
    return 17
}
"""
    done = run_script(
        script, FILES / "backup.sh", tmp_path, stubs=BACKUP_STUBS + short_write, stdin=stdin, **env(p, tmp_path)
    )
    assert done.returncode == 17
    assert set((tmp_path / "calls.log.visible").read_text().splitlines()) == {str(old), str(archive)}
    prune = prune_command(p["backups"], retain=1, retain_all_prefixes=True)
    assert run_script(prune, FILES / "prune.sh", tmp_path, PATH=PATH).returncode == 0
    assert set(p["backups"].iterdir()) == {old, archive}
    assert archive.read_bytes() == original
    selected = run_restore(p, tmp_path, dry_run=True)
    assert selected.returncode == 0, selected.stderr
    assert f"Restore archive: {archive}" in selected.stdout

    done = run_script(script, FILES / "backup.sh", tmp_path, stubs=BACKUP_STUBS, stdin=stdin, **env(p, tmp_path))
    assert done.returncode == 0, done.stderr

    def fetch(self: FakeConnector, remote_filename: str, filename_or_io: str, **kwargs: Any) -> bool:
        shutil.copyfile(remote_filename, filename_or_io)
        return True

    monkeypatch.setattr(FakeConnector, "get_file", fetch)
    result = backup(cfg, stamp=LATER)
    assert result.succeeded, result.error
    fetched = tmp_path / "local" / f"-staging-{LATER}.tar.gz"
    with tarfile.open(fetched) as packed:
        assert f"-staging-{LATER}/database/mastodon.dump" in packed.getnames()
    assert archive.read_bytes() == original


@needs_tools
def test_backup_keeps_archive_created_during_packing(tmp_path: Path) -> None:
    p = tree(tmp_path)
    cfg = MastodonBackupConfig(root=str(p["backups"]), fetch_local=False, **site(p))
    script, stdin = body(backup(cfg))
    competing_archive = """
tar() {
    command tar "$@" || return
    printf 'other generation' > "$DIR.tar.gz"
}
"""
    done = run_script(
        script, FILES / "backup.sh", tmp_path, stubs=BACKUP_STUBS + competing_archive, stdin=stdin, **env(p, tmp_path)
    )
    assert done.returncode != 0
    archive = p["backups"] / f"manual-{STAMP}.tar.gz"
    assert list(p["backups"].iterdir()) == [archive]
    assert archive.read_bytes() == b"other generation"


@needs_tools
@pytest.mark.parametrize("failure", ["killed", "occupied"])
def test_backup_publishes_the_archive_before_the_payload(tmp_path: Path, failure: str) -> None:
    p = tree(tmp_path)
    old = take_backup(p, tmp_path)
    cfg = MastodonBackupConfig(root=str(p["backups"]), fetch_local=False, **site(p))
    script, stdin = body(backup(cfg, stamp=LATER))
    directory = p["backups"] / f"manual-{LATER}"
    stub = {
        "killed": "mv() { trap - EXIT; exit 137; }\n",
        "occupied": 'mv() { mkdir "$DIR"; command mv "$@"; }\n',
    }[failure]
    done = run_script(script, FILES / "backup.sh", tmp_path, stubs=BACKUP_STUBS + stub, stdin=stdin, **env(p, tmp_path))
    assert done.returncode != 0
    archive = directory.with_suffix(".tar.gz")
    # The complete archive is visible and stays; retention keeps the older payload.
    with tarfile.open(archive) as packed:
        assert f"manual-{LATER}/database/mastodon.dump" in packed.getnames()
    if failure == "killed":
        assert not directory.exists()
        prune = prune_command(p["backups"], retain=1)
        assert run_script(prune, FILES / "prune.sh", tmp_path, PATH=PATH).returncode == 0
        assert old.is_dir()
    else:
        assert "Could not publish the backup directory" in done.stderr
        assert list(directory.iterdir()) == []


@needs_tools
def test_backup_reports_leftover_work_without_disturbing_it(tmp_path: Path) -> None:
    p = tree(tmp_path)
    leftover = p["backups"] / f".manual-{STAMP}.work"
    leftover.mkdir(parents=True)
    (leftover / "payload").write_text("interrupted or still active")
    cfg = MastodonBackupConfig(root=str(p["backups"]), fetch_local=False, **site(p))
    script, stdin = body(backup(cfg, stamp=LATER))
    done = run_script(script, FILES / "backup.sh", tmp_path, stubs=BACKUP_STUBS, stdin=stdin, **env(p, tmp_path))
    assert done.returncode == 0, done.stderr
    assert str(leftover) in done.stderr
    assert (leftover / "payload").read_text() == "interrupted or still active"
    assert (p["backups"] / f"manual-{LATER}.tar.gz").is_file()


@needs_tools
def test_directory_only_backup_publishes_payload(tmp_path: Path) -> None:
    p = tree(tmp_path)
    directory = take_backup(p, tmp_path, create_archive=False)
    assert list(p["backups"].iterdir()) == [directory]
    assert (directory / "database/mastodon.dump").read_text() == "PGDMP\nrows original\n"


@needs_tools
@pytest.mark.parametrize("all_prefixes", [False, True])
def test_prune_script_keeps_the_newest_by_mtime(tmp_path: Path, all_prefixes: bool) -> None:
    root = tmp_path / "backups"
    root.mkdir()
    names = ["manual-1", "manual-2", "manual-3", "pre-upgrade-1", ".hidden"]
    for age, name in enumerate(names):
        (root / name).mkdir()
        (root / f"{name}.tar.gz").write_text("x")
        for path in (root / name, root / f"{name}.tar.gz"):
            os.utime(path, (1_000_000_000 - age * 100, 1_000_000_000 - age * 100))

    command = prune_command(root, retain=2, retain_all_prefixes=all_prefixes)
    done = run_script(command, FILES / "prune.sh", tmp_path, PATH=PATH)

    assert done.returncode == 0, done.stderr
    left = sorted(path.name for path in root.iterdir())
    if all_prefixes:
        kept = [".hidden", "manual-1", "manual-2"]
        assert left == sorted([*kept, *(f"{name}.tar.gz" for name in kept)])
    else:
        expected = ["manual-1", "manual-2", "pre-upgrade-1", ".hidden"]
        assert left == sorted([*expected, *(f"{name}.tar.gz" for name in expected)])


@needs_tools
def test_restore_script_puts_the_backup_back_with_safety_copies(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    make_site(p, "changed")
    (media(p) / "accounts" / "new.png").write_text("new\n")
    (p["units"] / "mastodon-web.service").write_text("[Service]\n# changed\n")

    done = run_restore(p, tmp_path)

    assert done.returncode == 0, done.stderr + done.stdout
    assert (p["pgdata"] / "mastodon.db").read_text() == "rows original\n"
    assert not (media(p) / "accounts" / "new.png").exists()
    assert (media(p) / "accounts" / "avatars" / "me.png").read_text() == "original\n"
    # The backup left the cache out; the restore keeps the live one.
    assert (media(p) / "cache" / "remote" / "x.png").read_text() == "changed\n"
    assert "Media excludes: /cache/*** (from the archive's manifest.yml);" in done.stdout
    assert (p["site"] / ".env.production").read_text() == "MARKER=original\n"
    assert (p["units"] / "mastodon-web.service").read_text() == "[Service]\n# mastodon-web\n"
    (safety,) = safety_dirs(p)
    assert (safety / "database" / "mastodon.dump").read_text() == "PGDMP\nrows changed\n"
    assert (p["msafety"] / safety.name / "accounts" / "new.png").read_text() == "new\n"
    assert (p["msafety"] / safety.name / "accounts" / "avatars" / "me.png").read_text() == "changed\n"
    copies = safety / "files"
    assert (copies / str(p["site"] / ".env.production").lstrip("/")).read_text() == "MARKER=changed\n"
    assert len((safety / "files.manifest").read_text().splitlines()) == 3 + len(SERVICES)
    assert not p["staging"].exists()
    log = events(tmp_path)
    stops = [f"systemctl stop {s}" for s in SERVICES]
    assert log.index("systemctl stop mastodon-web") < min(i for i, line in enumerate(log) if line.startswith("dropdb"))
    assert all(line in log for line in stops)
    db = [line.split()[0] for line in log if line.split()[0] in ("psql", "pg_dump", "dropdb", "createdb")]
    assert db == ["psql", "pg_dump", "dropdb", "createdb"]
    assert any(line.startswith("bundle exec rails db:migrate") for line in log)
    assert log[-3:] == [
        "systemctl daemon-reload",
        "systemctl enable mastodon-nginx",
        "systemctl restart mastodon-nginx",
    ]
    assert "Pre-restore database dump:" in done.stdout
    for passfile in (tmp_path / "calls.log.passfiles").read_text().split():
        assert not Path(passfile).exists()


@needs_tools
def test_restore_script_dry_run_changes_nothing(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    make_site(p, "changed")

    done = run_restore(p, tmp_path, dry_run=True)

    assert done.returncode == 0, done.stderr
    assert "Dry run" in done.stdout
    assert (p["pgdata"] / "mastodon.db").read_text() == "rows changed\n"
    log = events(tmp_path)
    listed, checked = [line for line in log if line.startswith("pg_restore")]
    dump = Path(listed.removeprefix("pg_restore --list "))
    workspace = dump.parents[2]
    assert workspace.parent == p["staging"].parent
    assert workspace.name.startswith(p["staging"].name + ".")
    assert dump == workspace / f"manual-{STAMP}" / "database" / "mastodon.dump"
    assert checked == f"pg_restore --file=/dev/null {dump}"
    assert not any(line.startswith(("systemctl", "psql", "pg_dump", "dropdb", "createdb")) for line in log)
    assert safety_dirs(p) == []
    assert check_dirs(p) == []


def check_dirs(p: dict[str, Path]) -> list[Path]:
    """The staging directory and every restore check workspace next to it."""
    return sorted(p["staging"].parent.glob(p["staging"].name + "*"))


@needs_tools
def test_restore_check_leaves_an_existing_staging_directory_alone(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    p["staging"].mkdir(mode=0o700)
    (p["staging"] / "mastodon.env").write_text("left by an interrupted restore\n")
    done = run_restore(p, tmp_path, dry_run=True)
    assert done.returncode == 0, done.stderr
    assert p["staging"].stat().st_mode & 0o777 == 0o700
    assert (p["staging"] / "mastodon.env").read_text() == "left by an interrupted restore\n"
    assert check_dirs(p) == [p["staging"]]


@needs_tools
def test_restore_check_cancelled_during_cleanup_still_removes_its_workspace(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    cancel = 'rm() { if [[ ${!#} == "$STAGING" ]]; then kill -TERM "$$"; fi; command rm "$@"; }\n'
    done = run_restore(p, tmp_path, dry_run=True, stubs=cancel)
    assert done.returncode == 0, done.stderr
    assert check_dirs(p) == []


@needs_tools
def test_restore_check_reports_a_workspace_it_cannot_remove(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    stuck = 'rm() { if [[ ${!#} == "$STAGING" ]]; then return 1; fi; command rm "$@"; }\n'
    done = run_restore(p, tmp_path, dry_run=True, stubs=stuck)
    (left,) = check_dirs(p)
    assert done.returncode != 0
    assert f"Could not remove the restore check workspace: {left}" in done.stderr


@needs_tools
def test_restore_check_interrupted_while_claiming_workspace(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    # Signal the restore shell after mkdir but before the substitution returns its path.
    interrupt = """
mktemp() {
    local created
    created=$(command mktemp "$@") || return 1
    kill -TERM "$$"
    printf '%s\\n' "$created"
}
"""
    done = run_restore(p, tmp_path, dry_run=True, stubs=interrupt)
    assert done.returncode != 0
    assert check_dirs(p) == []


@needs_tools
def test_overlapping_restore_checks_survive_interruption(tmp_path: Path) -> None:
    p = tree(tmp_path)
    first = take_backup(p, tmp_path)
    make_site(p, "second")
    second = take_backup(p, tmp_path, stamp=LATER)
    waiting = tmp_path / "waiting"
    waiting.mkdir()
    ready = waiting / "dump-path"
    release = waiting / "resume"
    # Pause the first check at the postgres-user boundary, before either dump read.
    pause = """
runuser() {
    printf '%s' "${!#}" > "$READY.tmp"
    mv "$READY.tmp" "$READY"
    for ((i=0; i<400; i++)); do
        if [ -f "$RELEASE" ]; then shift 3; "$@"; return; fi
        sleep 0.05
    done
    return 1
}
"""
    interrupt = """
runuser() {
    shift 3
    "$@"
    cat "${!#}"
    kill -TERM "$$"
}
"""
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(
            run_restore,
            p,
            waiting,
            archive=first.name + ".tar.gz",
            dry_run=True,
            stubs=pause,
            env_extra={"READY": str(ready), "RELEASE": str(release)},
        )
        try:
            deadline = time.monotonic() + 10
            while not ready.exists() and not running.done() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert ready.exists()
            first_dump = Path(ready.read_text())
            done = run_restore(p, tmp_path, archive=second.name + ".tar.gz", dry_run=True, stubs=interrupt)
            assert done.returncode != 0
            assert "PGDMP\nrows second\n" in done.stdout
            assert first_dump.read_text() == "PGDMP\nrows original\n"
            assert check_dirs(p) == [first_dump.parents[2]]
        finally:
            release.touch()
        done = running.result()
    assert done.returncode == 0, done.stderr
    assert check_dirs(p) == []


def empty_media_backup(p: dict[str, Path], tmp_path: Path, *, skeleton: bool = False) -> Path:
    """A backup taken without media (its media/ is empty), the live media changed afterwards."""

    directory = take_backup(p, tmp_path, include_media=False)
    if skeleton:
        # Directories only still hold no media file.
        (directory / "media" / "accounts" / "avatars").mkdir(parents=True)
        repack(directory)
    make_site(p, "changed")
    return directory


@needs_tools
@pytest.mark.parametrize("skeleton", [False, True])
def test_restore_script_refuses_an_empty_media_archive_before_anything_stops(tmp_path: Path, skeleton: bool) -> None:
    p = tree(tmp_path)
    empty_media_backup(p, tmp_path, skeleton=skeleton)

    done = run_restore(p, tmp_path)

    assert done.returncode != 0
    assert "refused before anything was stopped or changed" in done.stderr
    assert "MASTODON_RESTORE_EMPTY_MEDIA_CONFIRMED=true" in done.stderr
    assert "media=EMPTY" in done.stdout
    assert not any(line.startswith(("systemctl", "psql", "pg_dump", "dropdb", "createdb")) for line in events(tmp_path))
    assert (media(p) / "accounts" / "avatars" / "me.png").read_text() == "changed\n"
    assert (p["pgdata"] / "mastodon.db").read_text() == "rows changed\n"
    assert safety_dirs(p) == []
    assert not p["msafety"].exists()
    assert not p["staging"].exists()


@needs_tools
@pytest.mark.parametrize("confirmed", [False, True])
def test_restore_script_dry_run_reports_an_empty_media_archive(tmp_path: Path, confirmed: bool) -> None:
    p = tree(tmp_path)
    empty_media_backup(p, tmp_path)

    done = run_restore(p, tmp_path, dry_run=True, empty_media_confirmed=confirmed)

    assert done.returncode == 0, done.stderr
    assert "media=EMPTY" in done.stdout
    assert "Media excludes: /cache/*** (from the archive's manifest.yml)" in done.stdout
    assert f"deletes the 1 file(s) outside them in the live media {media(p)}" in done.stdout
    assert ("A restore refuses this archive" in done.stdout) is not confirmed
    assert "Dry run" in done.stdout
    assert not any(line.startswith("systemctl") for line in events(tmp_path))
    assert (media(p) / "accounts" / "avatars" / "me.png").read_text() == "changed\n"


@needs_tools
def test_restore_script_restores_a_confirmed_empty_media_archive(tmp_path: Path) -> None:
    p = tree(tmp_path)
    empty_media_backup(p, tmp_path)

    done = run_restore(p, tmp_path, empty_media_confirmed=True)

    assert done.returncode == 0, done.stderr + done.stdout
    assert "confirmed with empty_media_confirmed" in done.stdout
    # The role's behaviour: the live media outside the excludes is emptied,
    # the snapshot keeps it; the excluded cache stays.
    assert live_files(p) == {"cache/remote/x.png": "changed\n"}
    (safety,) = safety_dirs(p)
    assert (p["msafety"] / safety.name / "accounts" / "avatars" / "me.png").read_text() == "changed\n"
    assert (p["pgdata"] / "mastodon.db").read_text() == "rows original\n"


@needs_tools
@pytest.mark.parametrize("case", ["s3", "no-media-dir"])
def test_restore_script_without_local_media_needs_no_confirmation(tmp_path: Path, case: str) -> None:
    p = tree(tmp_path)
    directory = empty_media_backup(p, tmp_path)
    extra: dict[str, Any] = {}
    if case == "s3":
        extra["storage_driver"] = "s3"
    else:
        (directory / "media").rmdir()
        repack(directory)

    done = run_restore(p, tmp_path, **extra)

    assert done.returncode == 0, done.stderr + done.stdout
    assert "media=no" in done.stdout
    assert "holds no files" not in done.stdout + done.stderr
    assert (media(p) / "accounts" / "avatars" / "me.png").read_text() == "changed\n"


@needs_tools
def test_restore_script_a_failing_media_check_changes_nothing(tmp_path: Path) -> None:
    p = tree(tmp_path)
    directory = empty_media_backup(p, tmp_path)
    (directory / "media").rmdir()
    (directory / "media").write_text("not a directory\n")
    repack(directory)

    done = run_restore(p, tmp_path, empty_media_confirmed=True)

    assert done.returncode != 0
    assert "cannot read the archive's media/" in done.stderr
    assert not any(line.startswith(("systemctl", "psql", "pg_dump", "dropdb", "createdb")) for line in events(tmp_path))
    assert (media(p) / "accounts" / "avatars" / "me.png").read_text() == "changed\n"
    assert not p["staging"].exists()


@needs_tools
def test_restore_script_media_with_files_needs_no_confirmation(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)

    done = run_restore(p, tmp_path, dry_run=True)

    assert done.returncode == 0, done.stderr
    assert "media=yes" in done.stdout
    assert "holds no files" not in done.stdout


@needs_tools
@pytest.mark.parametrize("break_dump", ["no-header", "no-table-data"])
def test_restore_script_refuses_a_bad_dump_before_anything_stops(tmp_path: Path, break_dump: str) -> None:
    p = tree(tmp_path)
    directory = take_backup(p, tmp_path)
    extra = {}
    if break_dump == "no-header":
        (directory / "database" / "mastodon.dump").write_text("garbage\n")
        repack(directory)
    else:
        extra = {"NO_TABLE_DATA": "1"}
    make_site(p, "changed")

    done = run_restore(p, tmp_path, env_extra=extra)

    assert done.returncode != 0
    assert not any(line.startswith("systemctl") for line in events(tmp_path))
    assert (p["pgdata"] / "mastodon.db").read_text() == "rows changed\n"
    assert not p["staging"].exists()


@needs_tools
def test_restore_script_refuses_an_unexpected_database_probe(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    make_site(p, "changed")
    db = p["pgdata"] / "mastodon.db"
    before = db.read_bytes()

    done = run_restore(p, tmp_path, env_extra={"PSQL_PRESENT_REPLY": "unexpected"})

    assert done.returncode != 0
    assert "Unexpected response" in done.stderr
    assert db.read_bytes() == before
    assert not any(line.startswith(("systemctl", "dropdb")) for line in events(tmp_path))


@needs_tools
def test_restore_script_requires_catalog_confirmation_of_absence(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    db = p["pgdata"] / "mastodon.db"
    db.unlink()

    done = run_restore(p, tmp_path, env_extra={"PSQL_ABSENT_REPLY": "unexpected"})

    assert done.returncode != 0
    assert "Could not confirm absence" in done.stderr
    assert not db.exists()
    assert not any(line.startswith(("systemctl", "dropdb", "createdb")) for line in events(tmp_path))


@needs_tools
def test_restore_script_refuses_a_truncated_safety_dump(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    make_site(p, "changed")
    db = p["pgdata"] / "mastodon.db"
    before = db.read_bytes()

    done = run_restore(p, tmp_path, env_extra={"CORRUPT_SAFETY_DUMP": "1"})

    assert done.returncode != 0
    assert "unexpected end of data" in done.stderr
    assert "Check the safety dump" in done.stderr
    assert db.read_bytes() == before
    assert not any(line.startswith("dropdb") for line in events(tmp_path))


@needs_tools
def test_restore_script_a_failed_stop_drops_nothing(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    make_site(p, "changed")

    done = run_restore(p, tmp_path, env_extra={"SYSTEMCTL_STOP_FAILS": "1"})

    assert done.returncode != 0
    assert "aborted before anything was dropped or overwritten (Stop mastodon-web before restore)" in done.stderr
    assert not any(line.startswith(("dropdb", "pg_dump")) for line in events(tmp_path))
    assert (p["pgdata"] / "mastodon.db").read_text() == "rows changed\n"


@needs_tools
def test_restore_script_rolls_back_after_a_failed_restore(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    make_site(p, "changed")
    (media(p) / "accounts" / "new.png").write_text("new\n")

    done = run_restore(p, tmp_path, env_extra={"PG_RESTORE_FAILS_FOR": str(p["staging"])})

    assert done.returncode != 0
    assert "Mastodon restore failed (Restore PostgreSQL dump)." in done.stderr
    assert "Database rollback: done." in done.stderr
    assert "Media and config rollback: done." in done.stderr
    assert (p["pgdata"] / "mastodon.db").read_text() == "rows changed\n"
    assert (media(p) / "accounts" / "new.png").read_text() == "new\n"
    assert (p["site"] / ".env.production").read_text() == "MARKER=changed\n"
    log = events(tmp_path)
    assert not any(line.startswith(("systemctl start", "systemctl restart")) for line in log)
    assert not p["staging"].exists()


@needs_tools
def test_restore_script_a_failed_migration_rolls_back_media_and_files(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    make_site(p, "changed")
    (media(p) / "accounts" / "new.png").write_text("new\n")

    done = run_restore(p, tmp_path, env_extra={"MIGRATE_FAILS": "1"})

    assert done.returncode != 0
    assert "(Run migrations after restore)" in done.stderr
    assert (p["pgdata"] / "mastodon.db").read_text() == "rows changed\n"
    assert (media(p) / "accounts" / "new.png").read_text() == "new\n"
    assert (media(p) / "accounts" / "avatars" / "me.png").read_text() == "changed\n"
    assert (p["site"] / ".env.production").read_text() == "MARKER=changed\n"


@needs_tools
def test_restore_script_rolls_nothing_back_while_a_service_runs(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    make_site(p, "changed")

    done = run_restore(p, tmp_path, env_extra={"PG_RESTORE_FAILS_FOR": str(p["staging"]), "ACTIVE_AFTER_FAILURE": "1"})

    assert done.returncode != 0
    assert "NOTHING was rolled back" in done.stderr
    assert "Database rollback: skipped." in done.stderr
    # The failed restore left the recreated (empty) database; nothing restored the safety dump.
    assert (p["pgdata"] / "mastodon.db").read_text() == ""


@needs_tools
def test_restore_script_without_a_live_database_skips_the_safety_dump(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    (p["pgdata"] / "mastodon.db").unlink()

    done = run_restore(p, tmp_path)

    assert done.returncode == 0, done.stderr
    assert (p["pgdata"] / "mastodon.db").read_text() == "rows original\n"
    assert "Pre-restore database dump: none (no live database)" in done.stdout
    assert not any(line.startswith(("pg_dump", "dropdb")) for line in events(tmp_path))


@needs_tools
def test_restore_script_stops_on_another_database_error(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)

    done = run_restore(p, tmp_path, env_extra={"PSQL_FAILS": "1"})

    assert done.returncode != 0
    assert "connection refused" in done.stderr
    assert not any(line.startswith("systemctl") for line in events(tmp_path))


@needs_tools
def test_restore_script_latest_is_the_newest_archive(tmp_path: Path) -> None:
    p = tree(tmp_path)
    old = take_backup(p, tmp_path)
    os.utime(p["backups"] / f"{old.name}.tar.gz", (1_000_000_000, 1_000_000_000))
    take_backup(p, tmp_path, stamp=LATER)

    done = run_restore(p, tmp_path, dry_run=True)

    assert done.returncode == 0, done.stderr
    assert f"Restore archive: {p['backups']}/manual-{LATER}.tar.gz" in done.stdout


@needs_tools
def test_restore_script_without_archives_names_the_root(tmp_path: Path) -> None:
    p = tree(tmp_path)

    done = run_restore(p, tmp_path)

    assert done.returncode == 1
    assert f"No Mastodon backup archives found in {p['backups']}" in done.stderr


@needs_tools
def test_restore_script_a_held_route_lock_changes_nothing(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    (p["etc"] / "mastodon.yml").write_text("changed: 1\n")
    make_site(p, "changed")

    done = run_restore(p, tmp_path, stubs="ROUTE_GUARD=(false)\n")

    assert done.returncode == 1
    assert "holds its lock" in done.stderr
    assert not any(line.startswith("systemctl") for line in events(tmp_path))
    assert (p["pgdata"] / "mastodon.db").read_text() == "rows changed\n"


@needs_tools
def test_restore_script_a_route_lock_taken_later_restores_the_rest_and_fails(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    (p["etc"] / "mastodon.yml").write_text("changed: 1\n")
    make_site(p, "changed")
    later = 'guard() { [ -e "$LOG.guard" ] && return 1; : >"$LOG.guard"; }\nROUTE_GUARD=(guard)\n'

    done = run_restore(p, tmp_path, stubs=later)

    assert done.returncode == 1
    assert "was not restored" in done.stderr
    assert (p["etc"] / "mastodon.yml").read_text() == "changed: 1\n"
    assert (p["pgdata"] / "mastodon.db").read_text() == "rows original\n"
    assert "systemctl restart mastodon-web" in events(tmp_path)
    assert "Database rollback" not in done.stderr


@needs_tools
def test_restore_script_refuses_an_existing_media_snapshot(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    script, stdin = restore_script(p)
    stamp = assignments(script)["MEDIA_SAFETY"].rsplit("/", 1)[1]
    (p["msafety"] / stamp).mkdir(parents=True)
    make_site(p, "changed")

    done = run_script(script, FILES / "restore.sh", tmp_path, stubs=STUBS, stdin=stdin, **env(p, tmp_path))

    assert done.returncode != 0
    assert "media safety directory already exists" in done.stderr
    assert "aborted before anything was dropped" in done.stderr
    assert (p["pgdata"] / "mastodon.db").read_text() == "rows changed\n"


def test_archives_and_safety_copies_must_lie_outside_the_media() -> None:
    for field in ("root", "safety_root"):
        with pytest.raises(ValidationError, match="must lie apart"):
            MastodonRestoreConfig.model_validate({field: "/home/mastodon/live/public/system/x"})


@needs_tools
def test_restore_script_an_unreadable_unit_state_must_still_stop(tmp_path: Path) -> None:
    # `systemctl show` fails and every unit still runs: the stop check fails closed.
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    make_site(p, "changed")
    (tmp_path / "calls.log.state").write_text("active\n")
    unreadable = (
        'systemctl() { printf "systemctl %s\\n" "$*" >>"$LOG"; '
        "case $1 in show) return 1 ;; is-active) echo active ;; esac; }\n"
    )

    done = run_restore(p, tmp_path, stubs=unreadable)

    assert done.returncode != 0
    assert "(Confirm mastodon-web is stopped)" in done.stderr
    assert "systemctl stop mastodon-web" in events(tmp_path)
    assert not any(line.startswith(("dropdb", "pg_dump")) for line in events(tmp_path))
    assert (p["pgdata"] / "mastodon.db").read_text() == "rows changed\n"


def _route_failure(tmp_path: Path, stubs: str = "") -> tuple[dict[str, Path], Any]:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    make_site(p, "changed")
    (p["etc"] / "mastodon.yml").write_text("changed: 1\n")
    return p, run_restore(p, tmp_path, stubs=stubs, env_extra={"MIGRATE_FAILS": "1"})


@needs_tools
def test_restore_script_rolls_back_a_route_it_wrote_behind_the_guard(tmp_path: Path) -> None:
    counted = 'guard() { printf "guard\\n" >>"$LOG"; }\nROUTE_GUARD=(guard)\n'

    p, done = _route_failure(tmp_path, counted)

    assert done.returncode != 0
    assert "Traefik route rollback: done." in done.stderr
    assert (p["etc"] / "mastodon.yml").read_text() == "changed: 1\n"
    # Before the stop, before the write and before the rollback.
    assert events(tmp_path).count("guard") == 3


@needs_tools
def test_restore_script_leaves_the_route_while_a_transaction_holds_the_lock(tmp_path: Path) -> None:
    # Free for the first check and the write, held when the rollback comes.
    later = 'guard() { local n; n=$(cat "$LOG.n" 2>/dev/null || echo 0); echo $((n + 1)) >"$LOG.n"; [ "$n" -lt 2 ]; }\n'

    p, done = _route_failure(tmp_path, later + "ROUTE_GUARD=(guard)\n")

    assert done.returncode != 0
    assert "Traefik route rollback: not rolled back: a Traefik transaction holds its lock" in done.stderr
    assert (p["etc"] / "mastodon.yml").read_text() == "http: {}\n"
    assert (p["site"] / ".env.production").read_text() == "MARKER=changed\n"


@needs_tools
def test_restore_script_reports_a_failed_files_rollback(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    make_site(p, "changed")
    broken = tmp_path / "bin-broken"
    broken.mkdir()
    # The restore's rsync works; the rollback's (--checksum) fails.
    real = shutil.which("rsync", path=PATH)
    stubs.install(
        broken / "rsync",
        "#!/usr/bin/env bash\n"
        'case " $* " in *" --checksum "*) echo "rsync: broken" >&2; exit 23 ;; esac\n'
        f'exec {real} "$@"\n',
    )

    done = run_restore(p, tmp_path, env_extra={"MIGRATE_FAILS": "1", "PATH": f"{broken}:{tools(tmp_path)}:{PATH}"})

    assert done.returncode != 0
    assert "Database rollback: done." in done.stderr
    assert "Media and config rollback: FAILED: rsync: broken" in done.stderr


@needs_tools
def test_restore_script_without_a_live_database_needs_no_database_rollback(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    (p["pgdata"] / "mastodon.db").unlink()

    done = run_restore(p, tmp_path, env_extra={"MIGRATE_FAILS": "1"})

    assert done.returncode != 0
    assert "Database rollback: not needed (no live database before the restore)." in done.stderr
    assert "Safety dump: none." in done.stderr


@pytest.mark.parametrize("exclude", ["a\\*b", "foo\\", 'a"b', "a\nb", "a\tb", "/caché/***", ""])
def test_excludes_that_would_break_the_manifest_or_fish_are_refused(exclude: str) -> None:
    with pytest.raises(ValidationError):
        MastodonBackupConfig(media_rsync_excludes=(exclude,))


def test_unusual_excludes_plan_fish_safe_commands() -> None:
    result = backup(MastodonBackupConfig(fetch_local=False, media_rsync_excludes=("/cache/*.tmp", "it's [x]")))

    assert result.succeeded, result.error
    assert result.fish_unsafe_commands == []


@pytest.mark.parametrize("staging", ["/tmp", "/var/tmp", "/srv"])
def test_restore_staging_must_be_a_directory_of_its_own(staging: str) -> None:
    with pytest.raises(ValidationError, match="directory of its own"):
        MastodonRestoreConfig(staging_dir=staging)


@needs_tools
def test_restore_script_stops_a_running_unit_whose_file_is_gone(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    gone = (
        'systemctl() { printf "systemctl %s\\n" "$*" >>"$LOG"; case $1 in '
        "show) echo not-found ;; "
        'is-active) if [ -e "$LOG.stopped" ]; then echo inactive; else echo active; fi ;; '
        'stop) : >"$LOG.stopped" ;; esac; }\n'
    )

    done = run_restore(p, tmp_path, stubs=gone, run_migrations=False)

    assert done.returncode == 0, done.stderr
    log = events(tmp_path)
    assert "systemctl stop mastodon-web" in log
    assert log.index("systemctl stop mastodon-web") < next(i for i, line in enumerate(log) if line.startswith("dropdb"))


@needs_tools
def test_restore_script_a_failed_safety_dump_drops_nothing(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)
    make_site(p, "changed")

    done = run_restore(p, tmp_path, env_extra={"PG_DUMP_FAILS": "1"})

    assert done.returncode != 0
    assert "aborted before anything was dropped or overwritten (Take safety dump of the live database)" in done.stderr
    assert not any(line.startswith(("dropdb", "systemctl start", "systemctl restart")) for line in events(tmp_path))
    assert (p["pgdata"] / "mastodon.db").read_text() == "rows changed\n"
    assert not p["staging"].exists()


@needs_tools
def test_restore_script_without_cleanup_keeps_the_staging_directory(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path)

    done = run_restore(p, tmp_path, dry_run=True, cleanup=False)

    assert done.returncode == 0, done.stderr
    (retained,) = check_dirs(p)
    assert f"Retained restore check: {retained}" in done.stdout.splitlines()
    assert (retained / f"manual-{STAMP}" / "database" / "mastodon.dump").exists()
    assert retained.stat().st_mode & 0o777 == 0o700


# -- media excludes (the manifest's media_rsync_excludes) -----------------------------


def cache_only_backup(p: dict[str, Path], tmp_path: Path, **extra: Any) -> Path:
    """A backup of a live media that holds only the remote-media cache: its media/ is empty."""

    shutil.rmtree(media(p) / "accounts")
    directory = take_backup(p, tmp_path, **extra)
    assert [path for path in (directory / "media").rglob("*") if not path.is_dir()] == []
    (media(p) / "cache" / "remote" / "y.png").write_text("fetched later\n")
    return directory


def set_manifest(directory: Path, text: str | None) -> None:
    """Replace (or with ``None`` remove) the backup's manifest.yml and pack it again."""

    manifest_file = directory / "manifest.yml"
    if text is None:
        manifest_file.unlink()
    else:
        manifest_file.write_text(text)
    repack(directory)


def without_excludes_line(directory: Path) -> str:
    lines = (directory / "manifest.yml").read_text().splitlines(keepends=True)
    return "".join(line for line in lines if not line.startswith("media_rsync_excludes:"))


@needs_tools
def test_restore_script_cache_only_media_needs_no_confirmation_and_keeps_the_cache(tmp_path: Path) -> None:
    p = tree(tmp_path)
    cache_only_backup(p, tmp_path)
    (p["pgdata"] / "mastodon.db").write_text("rows changed\n")

    dry = run_restore(p, tmp_path, dry_run=True)

    assert dry.returncode == 0, dry.stderr
    assert "media=EMPTY" in dry.stdout
    assert f"neither does the live media {media(p)}: the media restore deletes no file." in dry.stdout
    assert "refuses" not in dry.stdout

    done = run_restore(p, tmp_path)

    assert done.returncode == 0, done.stderr + done.stdout
    assert "refused" not in done.stderr
    assert live_files(p) == {"cache/remote/x.png": "original\n", "cache/remote/y.png": "fetched later\n"}
    assert (p["pgdata"] / "mastodon.db").read_text() == "rows original\n"


@needs_tools
@pytest.mark.parametrize("dry_run", [False, True])
def test_restore_script_refuses_while_live_files_outside_the_excludes_would_go(tmp_path: Path, dry_run: bool) -> None:
    p = tree(tmp_path)
    cache_only_backup(p, tmp_path)
    (media(p) / "accounts" / "avatars").mkdir(parents=True)
    (media(p) / "accounts" / "avatars" / "me.png").write_text("uploaded\n")
    (media(p) / "media_attachments").mkdir()
    (media(p) / "media_attachments" / "link").symlink_to("../accounts/avatars/me.png")
    (p["pgdata"] / "mastodon.db").write_text("rows changed\n")

    done = run_restore(p, tmp_path, dry_run=dry_run)

    assert "media=EMPTY" in done.stdout
    text = f"deletes the 2 file(s) outside them in the live media {media(p)}"
    if dry_run:
        assert done.returncode == 0, done.stderr
        assert text in done.stdout
        assert "A restore refuses this archive unless empty_media_confirmed" in done.stdout
    else:
        assert done.returncode != 0
        assert "refused before anything was stopped or changed" in done.stderr
        assert text in done.stderr
    assert not any(line.startswith(("systemctl", "psql", "pg_dump", "dropdb", "createdb")) for line in events(tmp_path))
    assert live_files(p)["accounts/avatars/me.png"] == "uploaded\n"
    assert (p["pgdata"] / "mastodon.db").read_text() == "rows changed\n"
    assert check_dirs(p) == []


@needs_tools
def test_restore_script_keeps_every_excluded_pattern(tmp_path: Path) -> None:
    p = tree(tmp_path)
    (media(p) / "imports").mkdir()
    (media(p) / "imports" / "a.part").write_text("partial\n")
    directory = take_backup(p, tmp_path, media_rsync_excludes=("/cache/***", "/imports/*.part"))
    assert 'media_rsync_excludes: ["/cache/***", "/imports/*.part"]' in (directory / "manifest.yml").read_text()
    (media(p) / "imports" / "b.part").write_text("partial\n")
    (media(p) / "imports" / "c.txt").write_text("not excluded\n")

    done = run_restore(p, tmp_path)

    assert done.returncode == 0, done.stderr + done.stdout
    assert "Media excludes: /cache/***, /imports/*.part (from the archive's manifest.yml);" in done.stdout
    files = live_files(p)
    assert files["imports/a.part"] == files["imports/b.part"] == "partial\n"
    assert "imports/c.txt" not in files
    assert files["cache/remote/x.png"] == "original\n"


@needs_tools
@pytest.mark.parametrize("manifest_case", ["no-manifest", "no-line", "empty-list"])
def test_restore_script_without_excludes_restores_as_before(tmp_path: Path, manifest_case: str) -> None:
    p = tree(tmp_path)
    directory = take_backup(p, tmp_path)
    text = {
        "no-manifest": None,
        "no-line": without_excludes_line(directory),
        "empty-list": without_excludes_line(directory) + "media_rsync_excludes: []\n",
    }[manifest_case]
    set_manifest(directory, text)
    make_site(p, "changed")

    done = run_restore(p, tmp_path)

    assert done.returncode == 0, done.stderr + done.stdout
    reason = "the archive has no manifest.yml" if text is None else "the archive's manifest.yml lists none"
    deletes = "the restore deletes every live media file the archive lacks."
    assert f"Media excludes: none ({reason}); {deletes}" in done.stdout
    # Without excludes, rsync --delete removes the live cache the archive lacks.
    assert live_files(p) == {"accounts/avatars/me.png": "original\n"}


@needs_tools
def test_restore_script_without_a_manifest_counts_the_cache(tmp_path: Path) -> None:
    # No manifest, no excludes: the live cache counts and the guard refuses (fail closed).
    p = tree(tmp_path)
    set_manifest(cache_only_backup(p, tmp_path), None)

    done = run_restore(p, tmp_path)

    assert done.returncode != 0
    assert f"deletes the 2 file(s) outside them in the live media {media(p)}" in done.stderr
    assert not any(line.startswith("systemctl") for line in events(tmp_path))
    assert set(live_files(p)) == {"cache/remote/x.png", "cache/remote/y.png"}


@needs_tools
@pytest.mark.parametrize(
    "line",
    [
        'media_rsync_excludes: "/cache/***"',
        "media_rsync_excludes: [/cache/***]",
        "media_rsync_excludes: ['/cache/***']",
        'media_rsync_excludes: ["/cache/***",]',
        'media_rsync_excludes: ["/cache/***" "/x"]',
        'media_rsync_excludes: ["/cache/\\u002a**"]',
        'media_rsync_excludes: [""]',
        "media_rsync_excludes: null",
        "media_rsync_excludes:",
        'media_rsync_excludes: ["/cache/***"]\nmedia_rsync_excludes: []',
        "manifest.yml is a directory",
    ],
)
def test_restore_script_stops_on_unreadable_excludes(tmp_path: Path, line: str) -> None:
    p = tree(tmp_path)
    directory = cache_only_backup(p, tmp_path)
    if line == "manifest.yml is a directory":
        (directory / "manifest.yml").unlink()
        (directory / "manifest.yml").mkdir()
        repack(directory)
    else:
        set_manifest(directory, without_excludes_line(directory) + line + "\n")

    for dry_run in (True, False):
        done = run_restore(p, tmp_path, dry_run=dry_run, empty_media_confirmed=True)

        assert done.returncode != 0
        assert "Mastodon restore stopped before anything was stopped or changed:" in done.stderr
        assert "manifest.yml" in done.stderr
        assert "Components:" not in done.stdout
        assert not any(line.startswith(("systemctl", "psql", "pg_dump", "dropdb")) for line in events(tmp_path))
        assert set(live_files(p)) == {"cache/remote/x.png", "cache/remote/y.png"}
        assert check_dirs(p) == []


@needs_tools
def test_restore_script_a_failing_live_media_count_changes_nothing(tmp_path: Path) -> None:
    p = tree(tmp_path)
    cache_only_backup(p, tmp_path)
    shutil.rmtree(media(p))
    media(p).write_text("not a directory\n")

    done = run_restore(p, tmp_path, empty_media_confirmed=True)

    assert done.returncode != 0
    assert f"cannot read the live media {media(p)}" in done.stderr
    assert not any(line.startswith(("systemctl", "psql", "pg_dump", "dropdb")) for line in events(tmp_path))
    assert not p["staging"].exists()


@needs_tools
def test_restore_script_refuses_a_symlinked_manifest(tmp_path: Path) -> None:
    p = tree(tmp_path)
    directory = cache_only_backup(p, tmp_path)
    (directory / "elsewhere.yml").write_text("media_rsync_excludes: []\n")
    (directory / "manifest.yml").unlink()
    (directory / "manifest.yml").symlink_to("elsewhere.yml")
    repack(directory)

    done = run_restore(p, tmp_path, empty_media_confirmed=True)

    assert done.returncode != 0
    assert "the archive's manifest.yml is not a file" in done.stderr
    assert not any(line.startswith("systemctl") for line in events(tmp_path))


@needs_tools
def test_restore_script_without_live_media_restores_an_empty_archive(tmp_path: Path) -> None:
    p = tree(tmp_path)
    cache_only_backup(p, tmp_path)
    shutil.rmtree(media(p))

    done = run_restore(p, tmp_path)

    assert done.returncode == 0, done.stderr + done.stdout
    assert "media=EMPTY" in done.stdout
    assert "the media restore deletes no file." in done.stdout
    assert media(p).is_dir()


@needs_tools
def test_restore_script_keeps_excluded_files_in_a_directory_the_archive_lacks(tmp_path: Path) -> None:
    p = tree(tmp_path)
    take_backup(p, tmp_path, media_rsync_excludes=("/cache/***", "*.part"))
    (media(p) / "imports").mkdir()
    (media(p) / "imports" / "a.part").write_text("partial\n")
    (media(p) / "imports" / "b.txt").write_text("gone\n")

    done = run_restore(p, tmp_path)

    assert done.returncode == 0, done.stderr + done.stdout
    files = live_files(p)
    assert files["imports/a.part"] == "partial\n"
    assert "imports/b.txt" not in files


@needs_tools
@pytest.mark.parametrize("status", [24, 23])
def test_restore_script_counts_through_vanished_files_only(tmp_path: Path, status: int) -> None:
    # rsync exit 24 (files vanished while listing a running instance) still counts; any other failure stops.
    p = tree(tmp_path)
    cache_only_backup(p, tmp_path)
    broken = tmp_path / "rsync-bin"
    broken.mkdir()
    real = shutil.which("rsync", path=PATH)
    wrapper = broken / "rsync"
    wrapper.write_text(
        "#!/usr/bin/env bash\n"
        f'case " $* " in *" --list-only "*"{media(p)}/"*) "{real}" "$@"; exit {status} ;; esac\n'
        f'exec "{real}" "$@"\n'
    )
    wrapper.chmod(0o755)

    done = run_restore(p, tmp_path, dry_run=True, env_extra={"PATH": f"{broken}:{tools(tmp_path)}:{PATH}"})

    if status == 24:
        assert done.returncode == 0, done.stderr
        assert "the media restore deletes no file." in done.stdout
    else:
        assert done.returncode != 0
        assert f"cannot read the live media {media(p)}" in done.stderr
