"""Print what ``cast-tenants conversions`` wants to know of a site. Runs as the site's own account.

Argument: the site's database. Prints, without loading Django, which takes seconds, two times in Unix seconds or null:

- ``due``: when ``run_conversions`` has something to do;
- ``oldest``: when the oldest photo or video was ordered that is not converted yet.
"""

import contextlib
import json
import sqlite3
import sys

# The question of cast_hosting's docs/deployment.md. A new order has a date far away, which means "at once".
# RUNNING does not count, unlike in transcripts_due.py: before django-cast begins a step, it queues the next look for ten
# minutes later. So after a killed run there is always one that is READY, and that run removes what the other left.
DUE = """
SELECT min(unixepoch(CASE WHEN run_after < '9998-01-01' THEN run_after ELSE enqueued_at END))
FROM django_tasks_database_dbtaskresult
WHERE backend_name = 'cast_conversions' AND status = 'READY'
"""
OLDEST = "SELECT min(unixepoch(created_at)) FROM cast_conversionjob WHERE state IN ('waiting', 'running')"

with contextlib.closing(sqlite3.connect(f"file:{sys.argv[1]}?mode=rw", uri=True, timeout=20)) as database:
    due, oldest = (database.execute(question).fetchone()[0] for question in (DUE, OLDEST))
    print(json.dumps({"due": due, "oldest": oldest}))
