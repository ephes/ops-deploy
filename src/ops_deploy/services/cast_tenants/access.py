"""Private sites: whom a customer has let in, or shut out, a restore must not turn back.

cast_hosting's private site (its ``docs/deployment.md``, "A private site") keeps the switch, the guests with their
devices and the open invitations in the site's database. A copy of the backup has them as they were then. So every
restore

1. finds out whether the site was private at last (:func:`last_known`) and writes that into the record as ``restored``,
   before the files of the copy are in place;
2. closes the site with cast_hosting's ``close_restored_site`` and gives it a new Django key before it answers again
   (``cli.finish_restore``). The accesses for programs hang on that key. Only then ``restored`` goes.

As long as the record has it, nothing starts or opens the site.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

from ops_deploy.services.cast_tenants import site
from ops_deploy.services.cast_tenants.config import HostSettings, Restored, Tenant

SITE_ACCESS = Path(__file__).parent / "files" / "site_access.py"
# In a release: it has private sites, and it has the command that closes them after a restore.
PRIVATE_SITES = "hosting/private_site.py"
CLOSE = "hosting/management/commands/close_restored_site.py"


@dataclass(frozen=True)
class Access:
    # The database has the tables for guests.
    knows_guests: bool
    private: bool


def knows_private_sites(settings: HostSettings) -> bool:
    """Any other release would show a private site to everybody."""

    return Path(site.release_dir(settings), PRIVATE_SITES).exists()


def can_close(settings: HostSettings) -> bool:
    return Path(site.release_dir(settings), CLOSE).exists()


def ask_access(tenant: Tenant, settings: HostSettings, database: Path) -> Access | None:
    """What this database of the site says, asked as the site's account; None if there is none or it gives no answer."""

    if not database.exists():
        return None
    command = ["timeout", "60", "runuser", "-u", tenant.user, "--", "env", "-i", "LANG=C.UTF-8"]
    command += [f"{site.release_dir(settings)}/.venv/bin/python", "-I", "-c", SITE_ACCESS.read_text(), str(database)]
    result = subprocess.run(command, stdout=subprocess.PIPE, text=True, cwd="/")
    try:
        answer = json.loads(result.stdout)
        return Access(knows_guests=bool(answer["knows_guests"]), private=bool(answer["private"]))
    except (ValueError, TypeError, KeyError):
        return None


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
