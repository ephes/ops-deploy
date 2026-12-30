"""``cast-tenants report``: what the host has at which address, for the management site.

The number of a site (``site_id``) is that of its podcast on the management site. It is made there and comes with the
order. It tells two sites with the same name apart: the name of a removed site is free again, and a backup of the host
or of the management site may bring the former one back. The site compares it with that of a login link, the management
site with what is reported here.

A site without a number is from before there were any, or came back from a copy of that time. The management site
answers with the number of its podcast at that name if the mail address is the same, too. A site that the management
site does not know, for example one that an operator has set up, gets one of its own.

``suspended`` is what the record says, and so what the site is: after a restore of the host that may be older than the
last order. The management site then sends the order again. ``feeds`` are the addresses for the podcast apps
(:mod:`~ops_deploy.services.cast_tenants.feeds`).
"""

from __future__ import annotations

import json
import sys
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from typing import Any

from ops_deploy.services.cast_tenants.agent import Api, ApiError
from ops_deploy.services.cast_tenants.config import NUMBERING, Tenant
from ops_deploy.services.cast_tenants.feeds import Feeds

# The management site takes 64 KiB at once.
MAX_BODY = 48 * 1024
# What one report spends on bringing numbers to sites, some seconds for each. The unit has half an hour.
SECONDS = 600


def batches(sites: list[dict[str, Any]]) -> Iterator[list[dict[str, Any]]]:
    batch: list[dict[str, Any]] = []
    size = 0
    for site in sites:
        length = len(json.dumps(site)) + 2
        if batch and size + length > MAX_BODY:
            yield batch
            batch, size = [], 0
        batch.append(site)
        size += length
    if batch:
        yield batch


def tell_management(store: Any, api: Api, feeds: Mapping[str, Feeds], give: Callable[[Tenant, str], bool]) -> int:
    """Send the report, and hand the numbers that come back to ``give``, which says whether the site has its number now.

    ``feeds``: those that are known. What cannot be done now, the next run does.
    """

    # A copy to look at is no podcast of the management site, and has its number from the beginning.
    tenants = [tenant for tenant in store.all() if tenant.applied and not tenant.importing and not tenant.check_copy]
    todo = [tenant for tenant in tenants if tenant.applied == NUMBERING or not store.known_id(tenant)]
    sites = []
    for tenant in tenants:
        found: dict[str, Any] = {"slug": tenant.slug, "site_id": store.known_id(tenant), "suspended": tenant.suspended}
        if not found["site_id"]:
            found["email"] = tenant.email
        if tenant.slug in feeds:
            found["feeds"] = feeds[tenant.slug]
        sites.append(found)
    ids: dict[str, str] = {}
    try:
        for batch in batches(sites):
            ids.update(api.sites(batch))
    except ApiError as error:
        if error.status == 404:
            print("cast-tenants: the management site does not know this report yet", file=sys.stderr)
            return 0
        print(f"cast-tenants: no report: {error}", file=sys.stderr)
        return 1
    end = time.monotonic() + SECONDS
    for tenant in todo:
        if time.monotonic() > end:
            break
        if give(tenant, store.known_id(tenant) or ids.get(tenant.slug) or str(uuid.uuid4())):
            print(f"cast-tenants: {tenant.slug} has a number now", file=sys.stderr)
    return 0
