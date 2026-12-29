"""Open a site that a restore has closed only because nobody could tell what it was at last. Runs as the site's own account.

Arguments: the site's database, the time of the backup it came from (seconds since 1970), and ``open`` to do it or ``look``.
Prints ``open`` (it is public), ``closed`` (it would open), ``signed-in`` (somebody has signed in to the CMS since the backup,
and may want it closed) and, with ``open``, ``opened``.

The row of the switch goes, as if nobody had ever touched it (cast_hosting's ``SiteAccess``). So the next backup says, too, that the site
never was private.
"""

import contextlib
import datetime
import sqlite3
import sys

PRIVATE = "SELECT EXISTS (SELECT 1 FROM hosting_siteaccess WHERE private)"
SIGNED_IN = "SELECT EXISTS (SELECT 1 FROM auth_user WHERE last_login >= ?)"


def main(path: str, taken_at: str, wish: str) -> str:
    # As Django writes it.
    since = datetime.datetime.fromtimestamp(int(taken_at), datetime.UTC).strftime("%Y-%m-%d %H:%M:%S")
    with contextlib.closing(sqlite3.connect(f"file:{path}?mode=rw", uri=True, timeout=20)) as database, database:
        database.execute("BEGIN IMMEDIATE")
        if not database.execute(PRIVATE).fetchone()[0]:
            return "open"
        if database.execute(SIGNED_IN, (since,)).fetchone()[0]:
            return "signed-in"
        if wish != "open":
            return "closed"
        database.execute("DELETE FROM hosting_siteaccess")
        return "opened"


if __name__ == "__main__":
    print(main(*sys.argv[1:]))
