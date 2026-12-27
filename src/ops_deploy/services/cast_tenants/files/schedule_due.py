"""Print ``nothing`` if no page of a podcast site has a date that has come. Runs as the site's own account.

Argument: the site's database. Reads what Wagtail's ``publish_scheduled`` looks at, without loading Django, which
takes seconds. Whatever else happens here, an error included, means: let ``publish_scheduled`` look itself.
"""

import contextlib
import sqlite3
import sys

# To the second: what is due in this very second is due when Wagtail has loaded.
DUE = """
SELECT EXISTS (SELECT 1 FROM wagtailcore_revision WHERE approved_go_live_at <= datetime('now'))
    OR EXISTS (SELECT 1 FROM wagtailcore_page WHERE live AND expire_at <= datetime('now'))
"""

with contextlib.closing(sqlite3.connect(f"file:{sys.argv[1]}?mode=rw", uri=True, timeout=20)) as database:
    print("due" if database.execute(DUE).fetchone()[0] else "nothing")
