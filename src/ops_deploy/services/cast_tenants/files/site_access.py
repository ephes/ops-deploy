"""Print whether a site is private. Runs as the site's own account, without loading Django.

Argument: the site's database. ``knows_guests`` says whether it has the tables for private sites (cast_hosting's migration
``0003_private_site``), ``private`` whether the site is closed to strangers at the moment, ``ever_private`` whether somebody
has ever used the switch: its row is there from then on.
"""

import contextlib
import json
import sqlite3
import sys

THERE = "SELECT EXISTS (SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'hosting_siteaccess')"
PRIVATE = "SELECT EXISTS (SELECT 1 FROM hosting_siteaccess WHERE private), EXISTS (SELECT 1 FROM hosting_siteaccess)"

with contextlib.closing(sqlite3.connect(f"file:{sys.argv[1]}?mode=rw", uri=True, timeout=20)) as database:
    there = bool(database.execute(THERE).fetchone()[0])
    private, ever = database.execute(PRIVATE).fetchone() if there else (0, 0)
    print(json.dumps({"knows_guests": there, "private": bool(private), "ever_private": bool(ever)}))
