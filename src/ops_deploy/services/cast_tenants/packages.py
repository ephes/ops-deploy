"""A whole site as one file, a package: made for its owner or an operator, and put into a new site.

Below ``/srv/cast-tenants/packages/<slug>``, which no backup has:

- ``<number of the order>.zip`` for the owner. ``files/send_package.py`` sends it to whoever has a link with that
  number, and systemd-tmpfiles removes it (``templates/packages.tmpfiles.j2``);
- ``<number of the order>.notes`` beside it, root's alone: what the customer should know, should the order come again;
- ``by-hand.zip`` and ``import.zip`` only while an operator's command works with them.

What is in a package is up to ``export_site`` and ``import_site`` of cast_hosting (its ``docs/site-package.md``).
They run as the site's account, and the directory belongs to that account only for as long.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import sys
import zipfile
import zlib
import zoneinfo
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, get_args

from pydantic import TypeAdapter, ValidationError

from ops_deploy.services.cast_tenants import site
from ops_deploy.services.cast_tenants.agent import CRASHED
from ops_deploy.services.cast_tenants.config import HostSettings, Language, Tenant, Theme, TimeZone, Title
from ops_deploy.services.cast_tenants.site_unit import as_step, progress_line, run_unit_command, unit_command

PACKAGES = Path(site.PACKAGES)
# The group of the service that sends the files.
SENDER = "cast-packages"
BY_HAND = "by-hand"
MANIFEST = "manifest.json"
# It names every file of the site, about five thousand in a megabyte.
MAX_MANIFEST = 64 * 1024 * 1024
# export_site and import_site leave as much.
MIN_FREE_BYTES = 5 * 10**9
MEGABYTE = 10**6

Reporter = Callable[[dict[str, Any]], None]


class PackageError(Exception):
    """Refused or failed; the text is for the customer, or for the operator who typed the command."""


def package_path(tenant: Tenant, name: str) -> Path:
    return PACKAGES / tenant.slug / f"{name}.zip"


def in_megabytes(step: dict[str, Any]) -> dict[str, Any]:
    """The bytes of a large site are too many for the management site, whose counts end at 2,147,483,647."""

    return {key: -(-value // MEGABYTE) if key in {"current", "total"} else value for key, value in step.items()}


def _package_command(
    tenant: Tenant, settings: HostSettings, report: Reporter, *arguments: str, writable: str = ""
) -> str:
    """Run one of the two commands; returns its notes, or raises what it says went wrong."""

    result: dict[str, Any] = {}

    def handle(line: str) -> None:
        data = progress_line(line)
        if data is None:
            print(line, end="", file=sys.stderr)
        elif data["name"] == "result":
            result.update(data)
        else:
            report(as_step(data))

    command = unit_command(tenant, settings, "manage.py", *arguments, "--progress-json", writable=writable)
    status = run_unit_command(command, tenant.import_unit, handle)
    if result.get("state") == "ok" and status == 0:
        return " ".join(str(note["en"]) for note in result.get("notes", []))
    if result.get("state") == "failed" and result.get("code") != "target":
        raise PackageError(str(result["texts"]["en"]))
    # Killed, or a mistake in here: nothing that the customer could do about it.
    print(f"cast-tenants: {arguments[0]} ended with status {status}: {result.get('code')}", file=sys.stderr)
    raise PackageError(str(CRASHED["message"]))


# --- export ---


def _discard(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def notes_path(tenant: Tenant, name: str) -> Path:
    """Written last: without its notes an export is not finished."""

    return package_path(tenant, name).with_suffix(".notes")


def finished(tenant: Tenant, name: str) -> str | None:
    """The notes of this very export if it is there: its result did not reach the management site."""

    path = package_path(tenant, name)
    notes = notes_path(tenant, name)
    try:
        found = notes.lstat()
    except FileNotFoundError:
        return None  # stopped before its end, or by a tool that kept no notes
    # An export that was killed leaves the directory to the site's account, which could put a link here.
    if not stat.S_ISREG(found.st_mode) or found.st_uid != os.geteuid() or found.st_nlink != 1 or not path.is_file():
        return None
    _hand_over(path)
    for place in (path, notes):
        os.utime(place)  # the seven days begin with the result
    return notes.read_text()


def _hand_over(path: Path) -> None:
    """From here on the site's account cannot change the file, and the service may read it."""

    shutil.chown(path.parent, "root", SENDER)
    path.parent.chmod(0o710)
    found = path.lstat()
    if not stat.S_ISREG(found.st_mode) or found.st_nlink != 1:
        raise PackageError(str(CRASHED["message"]))
    shutil.chown(path, "root", SENDER)
    path.chmod(0o640)


def write_package(tenant: Tenant, settings: HostSettings, name: str, report: Reporter) -> str:
    """Write the site into ``<name>.zip`` and return the notes for the customer.

    Earlier exports go first. One by hand leaves that of the owner alone, who was promised it for seven days.
    """

    path = package_path(tenant, name)
    folder = path.parent
    folder.mkdir(mode=0o700, exist_ok=True)
    for old in list(folder.iterdir()):
        if name != BY_HAND or old.name.startswith(path.name):
            _discard(old)
    # The site may write here, the service may still open what it sends, and nobody else gets in.
    shutil.chown(folder, tenant.user, SENDER)
    folder.chmod(0o710)

    def passed_on(step: dict[str, Any]) -> None:
        report(in_megabytes(step) if step["name"] == "files" else step)

    try:
        notes = _package_command(tenant, settings, passed_on, "export_site", str(path), writable=str(folder))
    finally:
        shutil.chown(folder, "root", SENDER)
    _hand_over(path)
    return notes


# --- import into a new site ---


@dataclass(frozen=True)
class Description:
    """What a new site for a package is set up with."""

    title: str
    language: str
    time_zone: str
    theme: str


def _valid(kind: Any, value: Any) -> Any:
    try:
        return TypeAdapter(kind).validate_python(value)
    except ValidationError:
        return None


def describe(path: Path) -> Description:
    """Read ``site`` of the manifest. Everything else in the package is checked by ``import_site``."""

    try:
        with zipfile.ZipFile(path) as package, package.open(MANIFEST) as file:
            text = file.read(MAX_MANIFEST + 1)
        data = json.loads(text) if len(text) <= MAX_MANIFEST else {}
        found = data["site"]
        title, language, zone, theme = (str(found[key]) for key in ("title", "language", "time_zone", "theme"))
    except (OSError, ValueError, LookupError, TypeError, RuntimeError, zipfile.BadZipFile, zlib.error):
        raise PackageError("This file is no package of a podcast site, or it is incomplete.") from None
    try:
        zoneinfo.ZoneInfo(zone)
    except (OSError, ValueError, zoneinfo.ZoneInfoNotFoundError):
        zone = ""
    if _valid(TimeZone, zone) is None:
        raise PackageError("This server does not know the time zone of the package.")
    # The package brings its own title and theme, and import_site says when the theme or the language does not fit.
    title = re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+", " ", title).strip()[:200].strip()
    language = language.lower().replace("_", "-").partition("-")[0]
    return Description(
        title=title if _valid(Title, title) else "Podcast",
        language=language if language in get_args(Language) else "en",
        time_zone=zone,
        theme=theme if theme in get_args(Theme) else "bootstrap5",
    )


def enough_space(size: int) -> bool:
    """For the package and, besides it, what is in it."""

    return shutil.disk_usage(PACKAGES).free >= 2 * size + MIN_FREE_BYTES


def receive(source: IO[bytes], size: int, slug: str) -> Path:
    """Write what arrives to ``import.zip``."""

    folder = PACKAGES / slug
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / "import.zip"
    _discard(path)
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as target:
        shutil.copyfileobj(source, target, 1024 * 1024)
        arrived = target.tell()
    if arrived != size:
        raise PackageError(f"Only {arrived} of {size} bytes of the package arrived.")
    return path


def drop_received(slug: str) -> None:
    shutil.rmtree(PACKAGES / slug, ignore_errors=True)


def fill_new_site(tenant: Tenant, settings: HostSettings, path: Path, report: Reporter) -> str:
    """Check the whole package, then import it; returns the notes."""

    for place in (path.parent, path):
        shutil.chown(place, tenant.user, tenant.user)
    _package_command(tenant, settings, report, "import_site", "--check", str(path))
    return _package_command(tenant, settings, report, "import_site", str(path))
