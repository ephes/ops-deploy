"""Whom a customer has let in, or shut out, a restore must not turn back.

cast_hosting's private site (its ``docs/deployment.md``, "A private site") keeps the switch, the guests with their
devices and the open invitations in the site's database, and so are the accounts of the CMS. A copy of the backup has
them as they were then. So every restore

1. finds out whether the site was private at last (:func:`last_known`) and writes that into the record as ``restored``,
   before the files of the copy are in place;
2. closes the site with cast_hosting's ``close_restored_site``, switches off all accounts but the owner's with
   ``switch_off_restored_accounts`` and gives it a new Django key before it answers again (``cli.finish_restore``).
   The accesses for programs hang on that key. Only then ``restored`` goes.

As long as the record has it, nothing starts or opens the site.

After the loss of a host nobody can tell what its sites were at last, so all of them come back private. The host keeps a
list of those that never were private in their backup (``cli.Store.never_private``). The operator can open them, because
somebody has to say that they are for the public: :func:`open_again`.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ops_deploy.services.cast_tenants import site
from ops_deploy.services.cast_tenants.config import HostSettings, Restored, Tenant

SITE_ACCESS = Path(__file__).parent / "files" / "site_access.py"
OPEN_SITE = Path(__file__).parent / "files" / "open_site.py"
# In a release: it has private sites, and it has the command that closes them after a restore.
PRIVATE_SITES = "hosting/private_site.py"
CLOSE = "hosting/management/commands/close_restored_site.py"
# And the one that leaves only the owner's account. A release that has it has the others, too.
SWITCH_OFF = "hosting/management/commands/switch_off_restored_accounts.py"


@dataclass(frozen=True)
class Access:
    # The database has the tables for guests.
    knows_guests: bool
    private: bool
    # Now or at any time before.
    ever_private: bool


def knows_private_sites(settings: HostSettings) -> bool:
    """Any other release would show a private site to everybody."""

    return Path(site.release_dir(settings), PRIVATE_SITES).exists()


def can_shut_out(settings: HostSettings) -> bool:
    """Whether the release can finish a restore."""

    return all(Path(site.release_dir(settings), command).exists() for command in (CLOSE, SWITCH_OFF))


def _ask(tenant: Tenant, settings: HostSettings, script: Path, *arguments: str) -> str:
    """What a script says that runs as the site's account."""

    command = ["timeout", "60", "runuser", "-u", tenant.user, "--", "env", "-i", "LANG=C.UTF-8"]
    command += [f"{site.release_dir(settings)}/.venv/bin/python", "-I", "-c", script.read_text(), *arguments]
    return subprocess.run(command, stdout=subprocess.PIPE, text=True, cwd="/").stdout


def ask_access(tenant: Tenant, settings: HostSettings, database: Path) -> Access | None:
    """What this database of the site says; None if there is none or it gives no answer."""

    if not database.exists():
        return None
    try:
        answer = json.loads(_ask(tenant, settings, SITE_ACCESS, str(database)))
        return Access(**{name: bool(answer[name]) for name in ("knows_guests", "private", "ever_private")})
    except (ValueError, TypeError, KeyError):
        return None


def open_again(tenant: Tenant, settings: HostSettings, taken_at: int, wish: Literal["open", "look"]) -> str:
    """Open a site whose backup of ``taken_at`` says that it never was private; the answers are in ``OPEN_SITE``.

    Not after somebody has signed in: from then on it may be closed because its owner wants it so.
    """

    return _ask(tenant, settings, OPEN_SITE, f"{site.home(tenant)}/db.sqlite3", str(taken_at), wish).strip()


def last_known(original: Tenant | None, copied: Tenant, copy: Access | None, settings: HostSettings) -> Restored:
    """What to write into the record: was the site private at last?

    ``original`` is the site itself if it is still on this host, ``copied`` its record in the backup and ``copy`` what
    the copied database says. Only the site itself knows what changed after the backup. If nobody can tell, the site
    counts as private, unless the copy is from before there were private sites.
    """

    if original is not None:
        database = Path(site.home(original)) / "db.sqlite3"
        # Without files a restore broke off before it had any: then the copy decides, as for a lost site.
        if original.restored == "private" or (original.restored == "unknown" and database.exists()):
            return original.restored
        present = ask_access(original, settings, database)
        if present is not None:
            return "private" if present.private else "public"
    if copied.restored == "private":
        return "private"
    return "public" if copy is not None and not copy.knows_guests else "unknown"


def never_private(original: Tenant | None, copied: Tenant, copy: Access | None, settings: HostSettings) -> bool:
    """Whether nothing says that the site ever was private: neither its copy nor what is left of the site itself."""

    if original is not None:
        present = ask_access(original, settings, Path(site.home(original)) / "db.sqlite3")
        if present is not None and present.ever_private:
            return False
    return copy is not None and not copy.ever_private and not copied.restored


def in_words(copied: Tenant, copy: Access | None) -> str:
    """What the copy says, for the operator."""

    if copy is None:
        return "nobody can tell whether it was private: the database gives no answer"
    if copied.restored:
        return "a restore of it had not come to its end"
    if not copy.knows_guests:
        return "it could not be private yet"
    if copy.private:
        return "it was private"
    return "it was public, but private once" if copy.ever_private else "it never was private"
