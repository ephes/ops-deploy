"""``cast-tenants snapshot`` and ``restore``: what the backup of the sites needs on this host.

``snapshot`` lays every finished site out below ``/srv/cast-tenants/export/<slug>``,
where the backup runner fetches it (``_echoport_runner/templates/cast_tenants_backup.py.j2``):

- ``site/db.sqlite3``, ``site/files.json`` and ``site/site.json`` (record, key, release);
- ``objects/<sha256>``, a hard link for every other file, so nothing is copied.

The account of the site makes its own copy (``files/snapshot_site.py``); then the
directory becomes root's. A site that fails is left out and does not stop the others;
``backups.json`` has the time of each site's last good copy for the monitoring, ``missing-files.json`` the files
that its database names and that are lost. ``export/.erased.json`` is the list of the sites that an order ``erase`` has
deleted for good: only their media may go from the bucket, too.

``restore`` sets a site up from such a copy that the runner has laid out below
``/srv/cast-tenants/incoming``. It never touches an existing site, unless it is told to
replace that very site, and then it keeps the replaced files. Who was let in at the time of the copy
is shut out again before the site answers (:mod:`~ops_deploy.services.cast_tenants.access`).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, field_validator

from ops_deploy.services.cast_tenants import shared, site
from ops_deploy.services.cast_tenants.config import HostSettings, Order, Restored, SiteId, Slug, Tenant

SNAPSHOT = Path(__file__).parent / "files" / "snapshot_site.py"
FILE_COLUMNS = Path(__file__).parent / "files" / "file_columns.py"
EXPORT = Path(site.SRV / "export")
INCOMING = Path(site.SRV / "incoming")
REPLACED = Path(site.SRV / "replaced")
STATE = "backups.json"
MISSING = "missing-files.json"
# Below /etc/cast-tenants, and with a dot, which no site has, in the export. Shortened only when a site is back.
ERASED = "erased.json"
# The unit takes this as a success; a crash is none.
SOME_FAILED = 3
# How often a copy begins again because a restore has exchanged the files of the site meanwhile.
TAKES = 3
# For the copy of one site, whose database and files are not ours: whatever is in them, the others get theirs.
SITE_LIMITS = ("timeout", "1500", "prlimit", f"--as={2**30}")
Sha256 = Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{64}$")]


class SiteFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    path: StrictStr
    size: Annotated[StrictInt, Field(ge=0)]
    mtime_ns: StrictInt
    sha256: Sha256

    @field_validator("path")
    @classmethod
    def _inside_the_site(cls, value: str) -> str:
        parts = value.split("/")
        if any(part in ("", ".", "..") for part in parts) or "\0" in value or parts[0].startswith("db.sqlite3"):
            raise ValueError("not a file of the site")
        return value


class Answer(BaseModel):
    """What ``snapshot_site.py`` prints."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    files: list[SiteFile]
    missing: Annotated[list[Annotated[StrictStr, Field(max_length=1000)]], Field(max_length=10_000)]


class SiteCopy(BaseModel):
    """``site.json``: what a site is, besides its files."""

    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True)

    tenant: Tenant
    secret_key: Annotated[StrictStr, Field(pattern=r"^\S{20,200}$")]
    release: str
    taken_at: StrictInt
    # Empty: it had none, or nobody knew it. Copies from before there were any lack it.
    site_id: SiteId = ""


class Restore(BaseModel):
    """The order for ``cast-tenants restore``."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    # Name of the directory below INCOMING.
    source: Annotated[StrictStr, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,120}$")]
    slug: Slug
    replace: StrictBool = False


class RestoreError(Exception):
    """Refused; the text is for the operator."""


def read_files(path: Path) -> list[SiteFile]:
    return [SiteFile.model_validate(item) for item in json.loads(path.read_text())]


def read_state(root: Path) -> dict[str, int]:
    path = root / STATE
    return dict(json.loads(path.read_text())) if path.exists() else {}


def read_missing(root: Path) -> dict[str, dict[str, int]]:
    """For each site the lost files and when that was noticed; 0 for those that its first copy lacked already."""

    path = root / MISSING
    return dict(json.loads(path.read_text())) if path.exists() else {}


def read_erased(root: Path) -> dict[str, int]:
    """``<slug>.<number>`` of every site that was erased, with the time; the name alone may be another site's by now."""

    path = root / ERASED
    return dict(json.loads(path.read_text())) if path.exists() else {}


def note_erased(store: Any, slug: str, site_id: str) -> None:
    known, name = read_erased(store.root), f"{slug}.{site_id}"
    if name not in known:
        store.write(store.root / ERASED, json.dumps({**known, name: int(time.time())}, indent=2) + "\n")


def note_back(store: Any, slug: str, site_id: str) -> None:
    """A restore has set an erased site up again. If it is lost later, its media have to stay."""

    known = read_erased(store.root)
    if known.pop(f"{slug}.{site_id}", None) is not None:
        store.write(store.root / ERASED, json.dumps(known, indent=2) + "\n")


def file_columns(settings: HostSettings) -> list[list[str]]:
    """Where the databases of the release name files. No account of a site has a part in the answer."""

    release = site.release_dir(settings)
    command = ["runuser", "-u", "nobody", "--", "env", "-i", "LANG=C.UTF-8", f"{release}/.venv/bin/python", "-I", "-c"]
    result = subprocess.run(
        [*command, FILE_COLUMNS.read_text()], stdout=subprocess.PIPE, text=True, check=True, cwd=release
    )
    return list(json.loads(result.stdout))


def _known(export: Path) -> dict[str, list[int | str]]:
    """The files of the last copy, which need not be read again."""

    try:
        files = read_files(export / "site" / "files.json")
    except (OSError, ValueError):
        return {}
    return {file.path: [file.size, file.mtime_ns, file.sha256] for file in files}


def snapshot_site(
    tenant: Tenant,
    settings: HostSettings,
    key: str,
    now: int,
    *,
    columns: list[list[str]],
    lost: list[str],
    restored: Callable[[], Restored],
    site_id: str = "",
    export: Path = EXPORT,
) -> list[str]:
    """Replace the site's export by a new one, or leave none. Returns the files that its database names in vain.

    ``restored`` reads that field of the present record: a restore may have begun since ``tenant`` was read.
    """

    final, work, home = export / tenant.slug, export / f".new-{tenant.slug}", Path(site.home(tenant))
    job = {"home": str(home), "out": str(work), "known": _known(final), "columns": columns, "lost": lost}
    shutil.rmtree(final, ignore_errors=True)
    python = f"{site.release_dir(settings)}/.venv/bin/python"
    command = [*SITE_LIMITS, "runuser", "-u", tenant.user, "--", "env", "-i", "LANG=C.UTF-8", python, "-I", "-c"]
    for _ in range(TAKES):
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(mode=0o700)
        shutil.chown(work, tenant.user, tenant.user)
        directory = home.stat().st_ino
        # After that and before the copy: a restore writes it down before its files are in place, and takes it away when
        # it has closed the site. So the copy never has its open database without the word that nobody may trust it.
        unfinished = restored()
        result = subprocess.run(
            [*command, SNAPSHOT.read_text()],
            input=json.dumps(job),
            stdout=subprocess.PIPE,
            text=True,
            check=True,
            cwd="/",
        )
        # No lock: a restore puts another directory there (``exchange``), and nobody has to wait for the other.
        if home.stat().st_ino == directory:
            break
    else:
        raise OSError("a restore exchanged its files again and again")
    # From here on the site's account cannot change what the backup reads.
    os.chown(work, 0, 0)
    answer = Answer.model_validate_json(result.stdout)
    folder = work / "site"
    folder.mkdir(mode=0o700)
    (work / "db.sqlite3").rename(folder / "db.sqlite3")
    record = tenant.model_copy(update={"restored": unfinished})
    copy = SiteCopy(tenant=record, secret_key=key, release=settings.release, taken_at=now, site_id=site_id)
    for name, text in (
        ("files.json", json.dumps([file.model_dump() for file in answer.files])),
        ("site.json", copy.model_dump_json(indent=2)),
    ):
        with open(os.open(folder / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as target:
            target.write(text)
    work.rename(final)
    return answer.missing


def snapshot(store: Any, *, export: Path = EXPORT) -> int:
    """Copy every finished site; SOME_FAILED when a site could not be copied, the others are there then."""

    settings: HostSettings = store.settings()
    tenants = [tenant for tenant in store.all() if tenant.applied]
    slugs = {tenant.slug for tenant in tenants}
    state = {slug: when for slug, when in read_state(store.root).items() if slug in slugs}
    missing = {slug: files for slug, files in read_missing(store.root).items() if slug in slugs}
    columns = file_columns(settings) if tenants else []
    for path in export.iterdir():
        # Of a site that is gone, or left by a run that was stopped.
        if path.name not in state and path.name != f".{ERASED}":
            shutil.rmtree(path, ignore_errors=True)
    failed = []

    def restored(slug: str) -> Restored:
        present = store.load(slug)
        return "" if present is None else present.restored  # removed: then the copy goes, too

    for tenant in tenants:
        now, before = int(time.time()), missing.get(tenant.slug)
        try:
            key, site_id, lost = store.secret_key(tenant), store.known_id(tenant), list(before or {})
            found = snapshot_site(
                tenant,
                settings,
                key,
                now,
                columns=columns,
                lost=lost,
                restored=partial(restored, tenant.slug),
                site_id=site_id,
                export=export,
            )
            current = store.load(tenant.slug)
            same = current is not None and (current.port, current.email) == (tenant.port, tenant.email)
            if not same or (site_id and store.known_id(tenant) != site_id):
                raise LookupError("the site was removed meanwhile, and the name may be somebody else's")
        # LookupError: the account is gone, as after a removal.
        except (OSError, ValueError, LookupError, subprocess.CalledProcessError) as error:
            shutil.rmtree(export / tenant.slug, ignore_errors=True)
            shutil.rmtree(export / f".new-{tenant.slug}", ignore_errors=True)
            if store.load(tenant.slug) is None:
                state.pop(tenant.slug, None)
                missing.pop(tenant.slug, None)
                continue  # removed meanwhile
            print(f"cast-tenants: no copy of {tenant.slug}: {type(error).__name__}: {error}", file=sys.stderr)
            failed.append(tenant.slug)
            # A site that never had a copy counts from the first attempt.
            state.setdefault(tenant.slug, now)
        else:
            state[tenant.slug] = now
            # What the first copy lacks was never in a backup, for example because a package came without it.
            since = 0 if before is None else now
            missing[tenant.slug] = {path: (before or {}).get(path, since) for path in found}
            if new := [path for path in found if path not in lost]:
                print(f"cast-tenants: {tenant.slug} has lost {len(new)} files, first {new[0]!r}", file=sys.stderr)
    store.write(store.root / STATE, json.dumps(state, indent=2) + "\n")
    store.write(store.root / MISSING, json.dumps(missing, indent=2) + "\n")
    # Also when it is empty: the runner tells no list from an empty one.
    store.write(export / f".{ERASED}", json.dumps(read_erased(store.root)) + "\n")
    print(f"cast-tenants: {len(tenants) - len(failed)} of {len(tenants)} sites copied", file=sys.stderr)
    return SOME_FAILED if failed else 0


# --- restore ---


def take_in(source: str, *, incoming: Path = INCOMING) -> Path:
    """Make a copy that the runner has uploaded root's and check it."""

    folder = incoming / source
    if folder.is_symlink() or not folder.is_dir():
        raise RestoreError(f"There is no copy {source}.")
    private = incoming.parent / f".restoring-{source}"
    folder.rename(private)
    try:
        _check(private)
    except BaseException:
        clean_up(private)
        raise
    return private


def _check(private: Path) -> None:
    for directory, names, files in os.walk(private):
        for path in (directory, *(os.path.join(directory, name) for name in (*names, *files))):
            if os.path.islink(path) or not (os.path.isdir(path) or os.path.isfile(path)):
                raise RestoreError("The copy contains something else than files.")
            os.chown(path, 0, 0)
    try:
        SiteCopy.model_validate_json((private / "site.json").read_text())
        files_wanted = read_files(private / "files.json")
        if not (private / "db.sqlite3").is_file():
            raise RestoreError("The copy has no database.")
    except (OSError, ValueError) as error:
        raise RestoreError(f"The copy cannot be read: {type(error).__name__}.") from None
    data = private / "data"
    there = {str(path.relative_to(data)): path.stat().st_size for path in data.rglob("*") if path.is_file()}
    # Nothing is missing, and nothing came along that the site did not have.
    if there != {file.path: file.size for file in files_wanted}:
        raise RestoreError("The files of the copy differ from its list.")


def prepare(private: Path, tenant: Tenant) -> Path:
    """The whole directory of a site from the copy, beside the present one. The account has to be there."""

    ready = private / "home"
    ready.mkdir(mode=0o700)
    os.rename(private / "db.sqlite3", ready / "db.sqlite3")
    if (private / "data").is_dir():
        for entry in (private / "data").iterdir():
            os.rename(entry, ready / entry.name)
    for directory, names, files in os.walk(ready):
        for name in names:
            os.chmod(os.path.join(directory, name), 0o700)
        for name in files:
            os.chmod(os.path.join(directory, name), 0o600)
        for name in (*names, *files):
            shutil.chown(os.path.join(directory, name), tenant.user, tenant.user)
    shutil.chown(ready, tenant.user, tenant.user)
    # The account may look into the database before it is in its place, and at nothing else.
    for name in ("site.json", "files.json"):
        os.chmod(private / name, 0o600)
    os.chmod(private, 0o711)
    # Else a power cut after the exchange could leave the names of the files without their content.
    os.sync()
    return ready


def put_in_place(ready: Path, home: Path) -> None:
    """The directory of a new site, which is empty."""

    if any(home.iterdir()):
        raise RestoreError(f"{home} is not empty; nothing was changed there.")
    os.rename(ready, home)


def kept_name(tenant: Tenant) -> str:
    return f"{tenant.slug}-{time.strftime('%Y%m%dT%H%M%S')}"


def stop_site(tenant: Tenant) -> None:
    subprocess.run(["systemctl", "stop", f"{tenant.import_unit}.service"], check=False, stderr=subprocess.DEVNULL)
    shared.stop(tenant)


def exchange(ready: Path, tenant: Tenant, home: Path, mark: Callable[[], None]) -> None:
    """Keep the files of a site that was stopped and put others in their place; its account and address stay.

    The record has to say ``replacing`` before: whenever this stops, :func:`settle` finds a whole directory. ``mark`` is
    called while there is none: it writes down that the next one is that of the copy.
    """

    REPLACED.mkdir(mode=0o700, exist_ok=True)
    with contextlib.suppress(FileNotFoundError):  # lost, and therefore restored
        os.rename(home, REPLACED / tenant.replacing)
    mark()
    os.rename(ready, home)
    os.sync()


def settle(tenant: Tenant, home: Path) -> bool:
    """After an :func:`exchange` that may have stopped: the new files if they are in place, else the former ones.

    Returns whether there are any.
    """

    kept = REPLACED / tenant.replacing
    if not (home / "db.sqlite3").exists() and kept.is_dir():
        os.rename(kept, home)  # which is not there, or empty
    return (home / "db.sqlite3").exists()


def forget_replaced(slug: str) -> None:
    """Delete the files that restores have kept of a site that is gone. Its export is for the next ``snapshot`` to
    delete: the runner may be fetching it, and would fail for all sites."""

    for path in REPLACED.glob(f"{slug}-*"):
        # Not those of a site whose name only begins like this one.
        if re.fullmatch(rf"{re.escape(slug)}-[0-9]{{8}}T[0-9]{{6}}", path.name):
            shutil.rmtree(path)


def order_for(copy: SiteCopy, slug: str) -> Order:
    """The site as it was; under another name it is a copy to look at, which may be removed again."""

    old = copy.tenant
    return Order(
        kind="create",
        slug=slug,
        title=old.title,
        language=old.language,
        theme=old.theme,
        email=old.email,
        test=old.test or slug != old.slug,
    )


def clean_up(private: Path | None) -> None:
    if private is not None:
        with contextlib.suppress(OSError):
            shutil.rmtree(private)
