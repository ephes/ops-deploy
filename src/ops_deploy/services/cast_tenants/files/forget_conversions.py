"""Empty the table with the orders for Mediahelm in the database of a restored site. Runs as the site's own account.

Argument: the site's database. One from before there were any has no such table.
"""

import contextlib
import sqlite3
import sys

TABLE = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'cast_conversionjob'"

with contextlib.closing(sqlite3.connect(f"file:{sys.argv[1]}?mode=rw", uri=True, timeout=20)) as database, database:
    if database.execute(TABLE).fetchone():
        database.execute("DELETE FROM cast_conversionjob")
