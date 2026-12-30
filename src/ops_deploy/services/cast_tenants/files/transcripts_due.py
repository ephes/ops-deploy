"""Print what ``cast-tenants transcripts`` wants to know of a site every minute. Runs as the site's own account.

Arguments: the site's database and a moment in UTC. Prints, without loading Django, which takes seconds,

- ``waits``: for how many seconds ``run_transcripts`` has had something to do, or null when it has nothing to do;
- ``jobs``: how many jobs the site has given to Voxhelm since that moment.
"""

import contextlib
import json
import sqlite3
import sys

# The question of cast_hosting's docs/deployment.md. A new order has a date far away, which means "at once"; one that
# a stopped run has left is RUNNING.
WAITS = """
SELECT max(0, julianday('now') - min(julianday(
    CASE WHEN run_after < '9998-01-01' THEN run_after ELSE enqueued_at END
))) * 86400
FROM django_tasks_database_dbtaskresult
WHERE backend_name = 'cast_transcripts'
    AND (status = 'RUNNING' OR run_after <= datetime('now') OR run_after >= '9998-01-01')
"""
JOBS = "SELECT count(*) FROM hosting_transcriptjob WHERE started_at >= ?"

with contextlib.closing(sqlite3.connect(f"file:{sys.argv[1]}?mode=rw", uri=True, timeout=20)) as database:
    waits = database.execute(WAITS).fetchone()[0]
    print(json.dumps({"waits": waits, "jobs": database.execute(JOBS, (sys.argv[2],)).fetchone()[0]}))
