"""Print what ``cast-tenants publish`` wants to know of a site every minute. Runs as the site's own account.

Argument: the site's database. Two lines, read without loading Django, which takes seconds:

- ``nothing`` if no page has a date that has come. It is what Wagtail's ``publish_scheduled`` looks at. Whatever
  else happens here, an error included, means: let ``publish_scheduled`` look itself;
- JSON for the monitoring: ``private`` says whether the whole site is closed to strangers, ``podcasts`` has the names of
  the podcasts whose feeds everybody gets. A database from before private sites is public.
"""

import contextlib
import json
import sqlite3
import sys

# To the second: what is due in this very second is due when Wagtail has loaded.
DUE = """
SELECT EXISTS (SELECT 1 FROM wagtailcore_revision WHERE approved_go_live_at <= datetime('now'))
    OR EXISTS (SELECT 1 FROM wagtailcore_page WHERE live AND expire_at <= datetime('now'))
"""
# As django-cast finds the podcast for a feed: online, below the start page and behind no password.
PODCASTS = """
SELECT page.slug FROM cast_podcast JOIN wagtailcore_page page ON page.id = cast_podcast.blog_ptr_id
WHERE page.live
    AND EXISTS (SELECT 1 FROM wagtailcore_site site JOIN wagtailcore_page top ON top.id = site.root_page_id
        WHERE site.is_default_site AND substr(page.path, 1, length(top.path)) = top.path)
    AND NOT EXISTS (SELECT 1 FROM wagtailcore_pageviewrestriction JOIN wagtailcore_page closed ON closed.id = page_id
        WHERE substr(page.path, 1, length(closed.path)) = closed.path)
ORDER BY page.path LIMIT 20
"""

# The switch of cast_hosting for the whole site.
SWITCH = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'hosting_siteaccess'"
PRIVATE = "SELECT 1 FROM hosting_siteaccess WHERE private"

with contextlib.closing(sqlite3.connect(f"file:{sys.argv[1]}?mode=rw", uri=True, timeout=20)) as database:
    print("due" if database.execute(DUE).fetchone()[0] else "nothing", flush=True)
    private = bool(database.execute(SWITCH).fetchone() and database.execute(PRIVATE).fetchone())
    podcasts = [] if private else [slug for (slug,) in database.execute(PODCASTS)]
    print(json.dumps({"podcasts": podcasts, "private": private}))
