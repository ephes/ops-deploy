"""``cast-tenants``: the one way sites are set up, updated, suspended, removed and erased on the host.

- ``run`` carries out one order, a JSON object on standard input
  (:class:`~ops_deploy.services.cast_tenants.config.Order`). It writes one JSON
  line per step (``name``, ``state``, ``message``, ``current``, ``total``) and a
  last one ``{"finish": {"success", "url", "message"}}``.
- ``agent`` fetches orders, two at a time, and hands each to its own ``run``.
- ``snapshot`` and ``restore`` belong to the backup (:mod:`~ops_deploy.services.cast_tenants.backup`),
  ``status`` to the monitoring (:mod:`~ops_deploy.services.cast_tenants.status`).
- ``export`` and ``import-package`` are for operators: a site as one file, and a new site from such a file
  (:mod:`~ops_deploy.services.cast_tenants.packages`).
- ``start`` starts the sites after a boot, a few at a time.
- ``publish`` publishes what customers gave a date (:mod:`~ops_deploy.services.cast_tenants.publish`).
- ``transcripts`` goes on with the transcripts that customers ordered
  (:mod:`~ops_deploy.services.cast_tenants.transcripts`).
- ``report`` tells the management site which sites there are, and gives a number to those from before there were any
  (:mod:`~ops_deploy.services.cast_tenants.site_report`).
- ``open-restored`` opens podcasts for the public that a restore has closed because nobody could tell what they were
  (:mod:`~ops_deploy.services.cast_tenants.access`).
- ``update`` brings every finished site to the installed release and settings;
  ``stale`` lists the sites that need it.

Messages in these lines are for customers. Details go to standard error.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import fcntl
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Annotated, Any, NoReturn

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, ValidationError
from pyinfra.api import Config, Host, Inventory, State
from pyinfra.api.connect import connect_all, disconnect_all
from pyinfra.api.deploy import add_deploy
from pyinfra.api.exceptions import PyinfraError
from pyinfra.api.operations import run_ops
from pyinfra.api.state import BaseStateCallback

from ops_deploy.core.secrets import SecretContent
from ops_deploy.services.cast_tenants import (
    access,
    backup,
    feeds,
    packages,
    publish,
    shared,
    site,
    site_report,
    status,
    transcripts,
)
from ops_deploy.services.cast_tenants.agent import (
    COMMAND,
    WORKERS,
    Api,
    Desk,
    NoRedirect,
    first_step,
    serve_orders,
    serve_side_by_side,
)
from ops_deploy.services.cast_tenants.config import (
    DEFAULT_TIME_ZONE,
    INTERRUPTED,
    NUMBERING,
    Email,
    HostSettings,
    Order,
    Restored,
    Slug,
    Tenant,
    check_agent_url,
)
from ops_deploy.services.cast_tenants.site_unit import as_step, progress_line, run_unit_command, unit_command

# ``manage.py`` with one more argument from standard input, which then is on no command line.
MANAGE_WITH_STDIN = (
    "import os, sys; os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'; "
    "from django.core.management import execute_from_command_line; "
    "execute_from_command_line(['manage.py', *sys.argv[1:], '--', sys.stdin.readline().rstrip('\\n')])"
)

# What curl says when the certificate of an address is not valid for it, as that of Traefik's own making.
NO_CERTIFICATE = 60

Reporter = Callable[[dict[str, Any]], None]

# For changes of the host: users, ports, units, routes.
LOCK = Path("/run/cast-tenants.lock")
# With a dot, so that it is never the lock of a site called "import".
IMPORT_LOCK = LOCK.with_name("cast-tenants.import.lock")
# Outlives a restart of the host, unlike the locks.
DESK = Path("/var/lib/cast-tenants-agent")
# Below /etc/cast-tenants.
NEVER_PRIVATE = "never-private.json"
# What a customer reads when a step fails; the journal has the details.
FAILURES = {
    "account": "The account for your podcast could not be created.",
    "database": "The database of your podcast could not be set up.",
    "service": "Your podcast site did not start.",
    "address": "Your site is set up, but its address does not answer over HTTPS yet. Please try again in an hour.",
    "import": "The import stopped. Please try again.",
    "data": "The data of the site could not be removed.",
}
REMOVE_FAILURE = "The site could not be removed completely. Please try again."
ERASE_FAILURE = "The podcast could not be deleted completely. Please try again."
ERASING = "The deletion of this podcast has begun. All that is left to do is to delete the rest."
SUSPEND_FAILURE = "The podcast could not be suspended completely. Please try again."
NO_FILES = "The files of this podcast are not there."
UNFINISHED_IMPORT = "The import of this podcast has not come to its end."
TAKEN = "This address is already taken."
SOMEBODY_ELSES = "This address belongs to somebody else."
UNFINISHED_RESTORE = "The restore of this podcast has not come to its end."


# In the environment of a site that came back from a copy without a number: no login link has this one. Its number comes
# with the next report.
UNKNOWN = "unknown"
NUMBER_AGAIN = 3600


class OrderError(Exception):
    """Refused or failed; the text is for the customer."""


def new_secret_key() -> str:
    return secrets.token_urlsafe(50)


@dataclass(frozen=True)
class Store:
    """The records below ``/etc/cast-tenants``, root's alone."""

    root: Path = Path(site.ETC)

    @property
    def tenants(self) -> Path:
        return self.root / "tenants"

    def settings(self) -> HostSettings:
        return HostSettings.model_validate_json((self.root / "config.json").read_text())

    def path(self, slug: str) -> Path:
        return self.tenants / f"{slug}.json"

    def load(self, slug: str) -> Tenant | None:
        try:
            return Tenant.model_validate_json(self.path(slug).read_text())
        except FileNotFoundError:
            return None

    def all(self) -> list[Tenant]:
        # A site that is removed in this moment may be gone before it is read.
        found = [self.load(path.stem) for path in sorted(self.tenants.glob("*.json"))]
        return [tenant for tenant in found if tenant is not None]

    def save(self, tenant: Tenant) -> None:
        self.write(self.path(tenant.slug), tenant.model_dump_json(indent=2) + "\n")

    def forget(self, slug: str) -> None:
        self.path(slug).unlink(missing_ok=True)
        self.erasing(slug).unlink(missing_ok=True)
        self.set_never_private(slug, None)

    def erasing(self, slug: str) -> Path:
        """Is there as soon as a site may have lost a part for good. Not in the record: a tool from before it could not
        read that."""

        return self.tenants / f"{slug}.erasing"

    def never_private(self) -> dict[str, int]:
        """Sites that a restore closed though they never were private in their backup, with the time of that backup."""

        path = self.root / NEVER_PRIVATE
        return dict(json.loads(path.read_text())) if path.exists() else {}

    def set_never_private(self, slug: str, taken_at: int | None) -> None:
        known = self.never_private()
        others = {name: when for name, when in known.items() if name != slug}
        if (wanted := others if taken_at is None else {**others, slug: taken_at}) != known:
            self.write(self.root / NEVER_PRIVATE, json.dumps(wanted, indent=2) + "\n")

    def secret_key(self, tenant: Tenant) -> str:
        """The key the site already has, else a new one. Besides here it is only in the backup of the site."""

        return self._value(tenant, "DJANGO_SECRET_KEY") or new_secret_key()

    def site_id(self, tenant: Tenant) -> str:
        """What the site compares with a login link; empty if it takes any. Not in the record: a tool from before it
        could not read that."""

        return self._value(tenant, "PDCST_SITE_ID")

    def known_id(self, tenant: Tenant) -> str:
        """The number that tells this site from others with its name, or nothing."""

        found = self.site_id(tenant)
        return "" if found == UNKNOWN else found

    def _value(self, tenant: Tenant, name: str) -> str:
        path = self.tenants / f"{tenant.slug}.env"
        found = re.search(rf"^{name}=(\S+)$", path.read_text(), re.MULTILINE) if path.exists() else None
        return found[1] if found else ""

    def environment(
        self, tenant: Tenant, settings: HostSettings, secret_key: str, site_id: str | None = None
    ) -> SecretContent:
        """The site's environment file, with the key for Voxhelm if the host has one. Without ``site_id`` it keeps its
        own.

        With a release from before the command for transcripts nobody gets it: its django-cast finds the access in the
        environment, misses the queue for it and refuses to start.
        """

        token = ""
        if transcripts.available(settings):
            with contextlib.suppress(FileNotFoundError):
                token = (self.root / site.VOXHELM_TOKEN_FILE).read_text().strip()
        return site.render_env(
            tenant, settings, secret_key, token, self.site_id(tenant) if site_id is None else site_id
        )

    def names(self) -> dict[str, str]:
        """Every name that ever got a certificate order, with the day of the first one or, restored, an old one."""

        path = self.root / "names.json"
        return dict(json.loads(path.read_text())) if path.exists() else {}

    def add_name(self, name: str, today: datetime.date, limit: int, *, had_certificate: bool = False) -> None:
        """Count a new name against Let's Encrypt's weekly limit; Traefik keeps the certificates of old ones."""

        names = self.names()
        if name in names:
            return
        week_ago = today - datetime.timedelta(days=7)
        if had_certificate:
            today = week_ago  # on another host: Let's Encrypt does not count it as new
        elif sum(datetime.date.fromisoformat(day) > week_ago for day in names.values()) >= limit:
            raise OrderError("Too many new addresses this week. Please try again in a few days.")
        self.write(self.root / "names.json", json.dumps({**names, name: today.isoformat()}, indent=2) + "\n")

    def write(self, path: Path, content: str) -> None:
        temporary = path.with_name(f".{path.name}.new")
        temporary.unlink(missing_ok=True)
        with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(path)


@contextmanager
def locked(wait: Callable[[], None] = lambda: None, path: Path = LOCK) -> Iterator[None]:
    """One at a time: the agent's orders, an operator and a deploy wait for each other.

    ``wait`` is called before waiting for somebody else. Always taken in this order: the site, then the host
    or the imports.
    """

    with path.open("w") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            wait()
            fcntl.flock(file, fcntl.LOCK_EX)
        yield


def site_lock(slug: str) -> Path:
    """Held for a whole order, so that nothing else touches the site during its import."""

    return LOCK.with_name(f"cast-tenants-{slug}.lock")


def port_free(port: int) -> bool:
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def is_for(order: Order, tenant: Tenant, store: Store) -> bool:
    """Whether an order means this very site, and not another one that has its name before or after it."""

    if tenant.email.lower() != order.email.lower():
        return False
    return same_number(order.site_id, store.known_id(tenant))


def reserve(
    order: Order,
    settings: HostSettings,
    store: Store,
    *,
    had_certificate: bool = False,
    suspended: bool = False,
    importing: bool = False,
    check_copy: bool = False,
    restored: Restored = "",
    time_zone: str = DEFAULT_TIME_ZONE,
) -> Tenant:
    """The site's record: the existing one unchanged, else a new one with a port of its own."""

    existing = store.load(order.slug)
    if existing is not None:
        if not is_for(order, existing, store):
            raise OrderError(TAKEN)
        return existing
    used = {tenant.port for tenant in store.all()}
    ports = range(settings.port_base, settings.port_base + settings.max_tenants)
    port = next((p for p in ports if p not in used and port_free(p)), None)
    if port is None:
        raise OrderError("There is no room for another podcast at the moment.")
    fields = order.model_dump(include={"slug", "title", "language", "theme", "email", "test"})
    state = {"suspended": suspended, "importing": importing, "check_copy": check_copy, "restored": restored}
    tenant = Tenant(port=port, time_zone=time_zone, **state, **fields)
    today, limit = datetime.date.today(), settings.new_names_per_week
    store.add_name(tenant.host(settings), today, limit, had_certificate=had_certificate)
    store.save(tenant)
    return tenant


@dataclass
class Steps(BaseStateCallback):
    """Turns pyinfra's operations into steps: ``Set up | database | Migrate`` belongs to ``database``."""

    report: Reporter
    current: str = ""
    failed: str = ""

    def _name(self, state: State, op_hash: str) -> str:
        parts = min(state.get_op_meta(op_hash).names).split(" | ")
        return parts[1] if len(parts) > 2 else ""

    def operation_host_start(self, state: State, host: Host, op_hash: str) -> None:  # type: ignore[override]
        name = self._name(state, op_hash)
        if name and name != self.current:
            self.close()
            self.current = name
            self.report({"name": name, "state": "running"})

    def operation_host_error(  # type: ignore[override]
        self, state: State, host: Host, op_hash: str, retry_count: int = 0, max_retries: int = 0
    ) -> None:
        self.failed = self._name(state, op_hash)

    def close(self) -> None:
        if self.current:
            self.report({"name": self.current, "state": "ok"})
            self.current = ""


def converge(change: Callable[..., Any], report: Reporter, failures: dict[str, str], **arguments: Any) -> None:
    """Run one pyinfra deploy on this machine and report its steps."""

    state = State(Inventory((["@local"], {})), Config())
    steps = Steps(report)
    state.add_callback_handler(steps)
    try:
        connect_all(state)
        add_deploy(state, change, **arguments)
        run_ops(state)
    except PyinfraError as error:
        print(f"cast-tenants: {type(error).__name__}: {error}", file=sys.stderr)
        name = steps.failed or steps.current
        message = failures.get(name, "Something went wrong on the server. Please try again.")
        if name:
            report({"name": name, "state": "failed", "message": message})
        raise OrderError(message) from error
    finally:
        disconnect_all(state)
    steps.close()


def ask_for_certificate(tenant: Tenant, settings: HostSettings) -> None:
    """Traefik orders a certificate only when a route appears, so after an order that failed the route has to
    appear again."""

    if not Path(site.route_path(tenant)).exists():
        return
    probe = ["curl", "-s", "-o", "/dev/null", "--max-time", "5", f"{tenant.url(settings)}/health/"]
    if subprocess.run(probe, check=False).returncode == NO_CERTIFICATE:
        converge(site.withdraw_route, lambda step: None, FAILURES, tenant=tenant)
        time.sleep(3)


def settle_exchange(tenant: Tenant, store: Store) -> Tenant:
    """A restore exchanged the files of the site and may have stopped half-way. Never go on with an empty directory."""

    if not backup.settle(tenant, Path(site.home(tenant))):
        raise OrderError(NO_FILES)
    tenant = tenant.model_copy(update={"replacing": ""})
    store.save(tenant)
    return tenant


def keep_private(tenant: Tenant, settings: HostSettings) -> None:
    """A release that does not know private sites would open this one. It goes on with the release it has."""

    if access.knows_private_sites(settings):
        return
    found = access.ask_access(tenant, settings, Path(site.home(tenant)) / "db.sqlite3")
    if found is not None and found.private:
        say(f"cast-tenants: {tenant.slug} is private and was left as it is: the installed cast_hosting would open it")
        raise OrderError("This site is private, and the installed version would open it.")


def finish_restore(tenant: Tenant, settings: HostSettings, store: Store) -> Tenant:
    """Shut out who was let in at the time of the backup. Before that a restored site must not answer."""

    database = Path(site.home(tenant)) / "db.sqlite3"
    if not database.exists():
        raise OrderError(NO_FILES)
    if not access.can_shut_out(settings):
        say(
            f"cast-tenants: {tenant.slug} stays closed: the installed cast_hosting has no switch_off_restored_accounts "
            "to shut out who was removed since the backup. Deploy one that has it; that also finishes the restore."
        )
        raise OrderError(UNFINISHED_RESTORE)
    # With another key no access of a program is valid any more, and nobody is signed in.
    env = store.environment(tenant, settings, new_secret_key())
    options = () if tenant.restored == "public" else ("--private",)
    converge(
        site.close_restored, lambda step: None, FAILURES, tenant=tenant, settings=settings, env=env, options=options
    )
    after = access.ask_access(tenant, settings, database)
    done = tenant.model_copy(update={"restored": ""})
    store.save(done)
    say(f"cast-tenants: everybody has to sign in to {tenant.slug} again, and every program needs a new access")
    say(
        f"cast-tenants: all accounts of {tenant.slug} but the owner's are switched off, because nobody knows here who "
        "was removed since the backup. The owner has the password of that time again, and switches the others on in "
        "the CMS under Settings > Users."
    )
    if after is None or after.private:
        reason = {
            "public": "it was private once",
            "private": "it was private at last",
            "unknown": "nobody can tell here whether it was private at last",
        }[tenant.restored]
        say(
            f"cast-tenants: {tenant.slug} is closed to strangers, because {reason}, and nobody is let in yet. Its CMS "
            "has the new link for the family under Settings > Private site. A podcast for the public is opened there."
        )
        if tenant.slug in store.never_private():
            say(
                "cast-tenants: if you know that it is for the public, you can open it until somebody signs in there: "
                f"cast-tenants open-restored {tenant.slug}"
            )
    return done


def set_up(
    tenant: Tenant,
    settings: HostSettings,
    store: Store,
    report: Reporter,
    site_id: str = "",
    *,
    unfinished: str = INTERRUPTED,
) -> None:
    """Bring a site to what its record, the release and the settings say; a suspended one stays closed.

    ``site_id``: its number, if it has none yet. ``unfinished`` is in the record until this is done.
    """

    if tenant.importing:
        raise OrderError(UNFINISHED_IMPORT)
    if tenant.applied == NUMBERING:
        unfinished = NUMBERING  # when this fails, too, the next report still brings the number
    if tenant.replacing:
        tenant = settle_exchange(tenant, store)
    if tenant.restored:
        tenant = finish_restore(tenant, settings, store)
    keep_private(tenant, settings)
    if store.known_id(tenant) or not site_id:
        site_id = store.site_id(tenant)
    elif tenant.applied:
        tenant = tenant.model_copy(update={"applied": unfinished})  # only a restart brings it to the site
    if tenant.applied:
        # Should this run stop half-way, the site counts as stale for every release, the old one included.
        store.save(tenant.model_copy(update={"applied": unfinished}))
    ask_for_certificate(tenant, settings)
    env = store.environment(tenant, settings, store.secret_key(tenant), site_id)
    change = site.keep_closed if tenant.suspended else site.set_up
    converge(change, report, FAILURES, tenant=tenant, settings=settings, env=env)
    backup.note_back(store, tenant.slug, site_id)
    store.save(tenant.model_copy(update={"applied": settings.digest}))


def remove_site(order: Order, store: Store, report: Reporter) -> None:
    tenant = store.load(order.slug)
    if tenant is None:
        return  # done by an earlier run of the same order, or never there
    if not tenant.test:
        raise OrderError("Only test sites can be removed.")
    if not is_for(order, tenant, store):
        raise OrderError(SOMEBODY_ELSES)
    if tenant.suspended and not tenant.check_copy:
        # From a suspended site only ``erase`` leads to a deleted one.
        raise OrderError("This podcast is suspended. Please resume it first.")
    converge(site.take_down, report, dict.fromkeys(FAILURES, REMOVE_FAILURE), tenant=tenant)
    store.forget(tenant.slug)


def erase_site(order: Order, store: Store, report: Reporter) -> None:
    """Delete a suspended site of a customer for good. An order that stopped half-way may come again."""

    tenant = store.load(order.slug)
    if tenant is not None:
        number = store.known_id(tenant)
        if tenant.email.lower() != order.email.lower() or (number and number != order.site_id):
            raise OrderError(SOMEBODY_ELSES)
        # The number goes last of all files, so without any it is what an earlier run has left.
        if not number and Path(site.home(tenant)).exists():
            raise OrderError("The server does not know the number of this podcast yet. Please try again in a while.")
        if not tenant.suspended:
            raise OrderError("This podcast is not suspended. Please suspend it first.")
        copies = [other for other in store.all() if other.check_copy and other.email.lower() == tenant.email.lower()]
        if copies and not tenant.check_copy:
            names = ", ".join(other.slug for other in copies)
            raise OrderError(f"There are copies of podcasts of this customer. Please remove them first: {names}")
        # From here on nothing opens it again, and no update, backup or report looks at it, whatever is left of it.
        store.write(store.erasing(tenant.slug), "")
        store.save(tenant.model_copy(update={"applied": ""}))
        converge(site.erase, report, dict.fromkeys(FAILURES, ERASE_FAILURE), tenant=tenant)
    # Before the record goes: who gets the name next must not have them. Also when an earlier run came as far as here.
    backup.forget_replaced(order.slug)
    # The backup deletes the media of this number, and of no other site, when its last copy has run out.
    backup.note_erased(store, order.slug, order.site_id)
    store.forget(order.slug)


def _known(order: Order, store: Store) -> Tenant:
    tenant = store.load(order.slug)
    if tenant is None:
        raise OrderError("There is no such podcast.")
    if not is_for(order, tenant, store):
        raise OrderError(SOMEBODY_ELSES)
    if tenant.importing:
        raise OrderError(UNFINISHED_IMPORT)
    if store.erasing(tenant.slug).exists():
        raise OrderError(ERASING)
    return tenant


def suspend_site(order: Order, settings: HostSettings, store: Store, report: Reporter) -> None:
    """Close a site to visitors and keep all of it.

    First the record: from here on nothing starts the site again, and an update finishes what stops half-way.
    """

    before = _known(order, store)
    tenant = before.model_copy(update={"suspended": True, "applied": INTERRUPTED})
    store.save(tenant)
    ask_for_certificate(tenant, settings)
    failures = dict.fromkeys(FAILURES, SUSPEND_FAILURE)
    converge(site.close_site, report, failures, tenant=tenant, settings=settings)
    if before.applied == settings.digest:
        store.save(tenant.model_copy(update={"applied": before.applied}))
        return
    # An update, the first setup or an earlier run did not come to its end. The site is closed all the same;
    # should its database fail here, the next update tries again.
    with contextlib.suppress(OrderError):
        set_up(tenant, settings, store, lambda step: None)


def resume_site(order: Order, settings: HostSettings, store: Store, report: Reporter) -> Tenant:
    """The same site again. Visitors see the notice until it answers, also if this fails."""

    before = _known(order, store)
    # Never empty: then the record says that the site is open, and unfinished, before anything of it changes.
    tenant = before.model_copy(update={"suspended": False, "applied": before.applied or INTERRUPTED})
    set_up(tenant, settings, store, report, order.site_id)
    return tenant


def import_command(tenant: Tenant, settings: HostSettings, limit: int | None) -> list[str]:
    """``import_feed`` with the feed address on standard input.

    Other accounts can read command lines, and a private feed has its key in the address.
    """

    options = ["--progress-json", *([f"--limit={limit}"] if limit is not None else [])]
    return unit_command(tenant, settings, "-c", MANAGE_WITH_STDIN, "import_feed", *options)


def import_feed(command: Sequence[str], feed_url: str, unit: str, report: Reporter) -> None:
    reason = ""

    def handle(line: str) -> None:
        nonlocal reason
        if (data := progress_line(line)) is None:
            print(line, end="", file=sys.stderr)
            return
        if data["state"] == "failed":
            reason = str(data.get("message", ""))
        report(as_step(data))

    if run_unit_command(command, unit, handle, f"{feed_url}\n") != 0:
        raise OrderError(reason or FAILURES["import"])


def bring_up_to_date(tenant: Tenant, store: Store, wait: Callable[[], None]) -> HostSettings:
    """Between a deploy and the update of this site its database may be too old for the commands of the release.

    A suspended site stays closed. If this fails, the command that follows says whether it can work all the same. On a
    site whose restore has not come to its end it does not begin.
    Returns the settings for that command: a deploy may bring others while it waits, and an update waits for it.
    """

    settings = store.settings()
    if tenant.applied and tenant.applied != settings.digest:
        with contextlib.suppress(OrderError), locked(wait):
            settings = store.settings()
            set_up(tenant, settings, store, lambda step: None)
    current = store.load(tenant.slug)
    if current is not None and current.restored:
        # The package would have the switch of the backup, and with it a private site might be public elsewhere.
        raise OrderError(UNFINISHED_RESTORE)
    return settings


def export_order(order: Order, store: Store, report: Reporter) -> str:
    """Write the site into one file for its owner, open or suspended, and return the notes about it."""

    def wait() -> None:
        report({"name": first_step(order.kind), "state": "running"})

    with locked(wait, site_lock(order.slug)):
        tenant, name = _known(order, store), str(order.id)
        if (notes := packages.finished(tenant, name)) is not None:
            return notes
        settings = bring_up_to_date(tenant, store, wait)
        with locked(wait, IMPORT_LOCK):
            notes = packages.write_package(tenant, settings, name, report)
        store.write(packages.notes_path(tenant, name), notes)
        return notes


def export_by_hand(store: Store, slug: str, report: Reporter) -> tuple[IO[bytes], str]:
    """The package of any site, as an open file that is nowhere else any more, and the notes about it."""

    def wait() -> None:
        print("cast-tenants: waiting for another command", file=sys.stderr)

    with locked(wait, site_lock(slug)):
        tenant = store.load(slug)
        if tenant is None:
            raise OrderError(f"There is no site {slug}.")
        if tenant.importing:
            raise OrderError(UNFINISHED_IMPORT)
        settings = bring_up_to_date(tenant, store, wait)
        with locked(wait, IMPORT_LOCK):
            notes = packages.write_package(tenant, settings, packages.BY_HAND, report)
        path = packages.package_path(tenant, packages.BY_HAND)
        file = path.open("rb")
        path.unlink()
        return file, notes


def carry_out(order: Order, store: Store, report: Reporter) -> str:
    """Do what the order says and return the site's address; raises :class:`OrderError`."""

    # The agent keeps its job with a step; without one it would lose it while another order runs.
    def waiting(step: str) -> Callable[[], None]:
        return lambda: report({"name": step, "state": "running"})

    first = first_step(order.kind)
    with locked(waiting(first), site_lock(order.slug)):
        with locked(waiting(first)):
            settings = store.settings()
            if order.kind == "remove":
                remove_site(order, store, report)
                return ""
            if order.kind == "erase":
                erase_site(order, store, report)
                return ""
            if order.kind == "suspend":
                suspend_site(order, settings, store, report)
                return ""
            if order.kind == "resume":
                return f"{resume_site(order, settings, store, report).url(settings)}/"
            tenant = reserve(order, settings, store)
            if tenant.suspended:
                raise OrderError("This podcast is suspended. Please resume it first.")
            set_up(tenant, settings, store, report, order.site_id)
        if order.kind == "import" and order.feed_url is not None:
            command = import_command(tenant, settings, order.limit)
            # An import can take long: others may change the host meanwhile, but the disk gets one import at a time.
            with locked(waiting("feed"), IMPORT_LOCK):
                import_feed(command, order.feed_url, tenant.import_unit, report)
    return f"{tenant.url(settings)}/"


def emit(line: dict[str, Any]) -> None:
    print(json.dumps(line), flush=True)


def run_order(store: Store, text: str) -> int:
    url, message = "", ""
    try:
        order = Order.model_validate_json(text)
        if order.kind == "export":
            message = export_order(order, store, emit)
        else:
            url = carry_out(order, store, emit)
    except ValidationError as error:
        fields = ", ".join(sorted({str(part) for item in error.errors() for part in item["loc"][:1]}))
        print(f"cast-tenants: refused order: {fields or 'not a JSON object'}", file=sys.stderr)
        result = {"success": False, "url": "", "message": "This order is not valid."}
    except (OrderError, packages.PackageError) as error:
        result = {"success": False, "url": "", "message": str(error)}
    else:
        result = {"success": True, "url": url, "message": message}
    emit({"finish": result})
    return 0 if result["success"] else 1


def stale(store: Store) -> list[Tenant]:
    """Finished sites that another release or other settings were applied to."""

    digest = store.settings().digest
    return [tenant for tenant in store.all() if tenant.applied and tenant.applied != digest]


class Busy(Exception):
    """Another command has the site."""


def busy() -> NoReturn:
    raise Busy


def give_number(store: Store, asked: Tenant, site_id: str) -> bool:
    """The number for a site from before there were any, or from a copy without one. It restarts for that."""

    with locked(busy, site_lock(asked.slug)), locked():
        tenant = store.load(asked.slug)
        if tenant is None or (tenant.port, tenant.email) != (asked.port, asked.email):
            return False
        if tenant.applied == NUMBERING:
            # It holds up the orders of others, so what fails again and again has its turn once an hour.
            if time.time() - store.path(tenant.slug).stat().st_mtime < NUMBER_AGAIN:
                return False
        # What has to come first brings the next update; then the next report has the number again.
        elif store.known_id(tenant) or tenant.applied == INTERRUPTED or tenant.restored or tenant.importing:
            return False
        set_up(tenant, store.settings(), store, lambda step: None, site_id, unfinished=NUMBERING)
        return True


def report_sites(store: Store) -> int:
    """What ``cast-tenants-report.service`` does."""

    try:
        token = (store.root / "agent-token").read_text().strip()
    except FileNotFoundError:
        say("cast-tenants: no report: this host has no token for the management site")
        return 1
    failed = []

    def give(tenant: Tenant, site_id: str) -> bool:
        try:
            return give_number(store, tenant, site_id)
        except Busy:
            return False
        except OrderError:
            failed.append(tenant.slug)
            return False

    def ask(tenant: Tenant) -> feeds.Feeds | None:
        # Nobody removes or restores the site meanwhile.
        with contextlib.suppress(Busy), locked(busy, site_lock(tenant.slug)):
            present = store.load(tenant.slug)
            return feeds.ask(tenant, store.settings()) if present == tenant else None
        return None

    addresses = feeds.look(store, ask)
    code = site_report.tell_management(store, Api(store.settings().agent_url, token), addresses, give)
    if failed:
        say(f"cast-tenants: not set up with their number, tried again in an hour: {', '.join(failed)}")
    return 1 if failed else code


def update_sites(store: Store) -> int:
    """Every finished site that needs it. An import holds its site for long, but has brought it up to date before."""

    if any(not store.known_id(tenant) for tenant in stale(store)):
        # The number and the update with one restart. Without an answer the number comes later.
        report_sites(store)
    failed = []
    waited: set[str] = set()
    waiting = [tenant.slug for tenant in stale(store)]
    while waiting:
        slug = waiting.pop(0)
        try:
            with locked(busy, site_lock(slug)), locked():
                tenant = store.load(slug)
                if tenant is None or store.erasing(slug).exists():
                    continue
                set_up(tenant, store.settings(), store, lambda step: None)
        except Busy:
            tenant = store.load(slug)
            if tenant is not None and tenant.applied not in ("", store.settings().digest):
                waiting.append(slug)
                if slug not in waited:
                    waited.add(slug)
                    say(f"cast-tenants: {slug} is at work (import, export or transcript) and gets its update after it")
                time.sleep(1)
        except OrderError:
            failed.append(slug)
    if failed:
        print(f"cast-tenants: not updated: {', '.join(failed)}", file=sys.stderr)
    return 1 if failed else 0


def start_site(tenant: Tenant, settings: HostSettings, patience: float = 60) -> None:
    """Start the service of a site and wait until it has loaded, so that it answers."""

    subprocess.run(["systemctl", "start", f"{tenant.unit}.service"], check=False)
    headers = {"Host": tenant.host(settings), "X-Forwarded-Proto": "https"}
    request = urllib.request.Request(f"http://127.0.0.1:{tenant.port}/health/", headers=headers)
    opener = urllib.request.build_opener(NoRedirect)
    end = time.monotonic() + patience
    while time.monotonic() < end:
        try:
            opener.open(request, timeout=patience).close()
        except urllib.error.HTTPError:
            return  # an answer, too
        except OSError:
            time.sleep(0.2)
        else:
            return


def start_sites(store: Store) -> None:
    """After a boot: every site with a service of its own, as many at once as there are processors.

    All at once would take just as long, but nobody would get a page before the last one has loaded.
    """

    settings = store.settings()
    finished = [tenant for tenant in store.all() if tenant.applied and not tenant.restored]
    own = [tenant for tenant in finished if not tenant.shared and not tenant.suspended]
    with ThreadPoolExecutor(os.cpu_count() or 1) as pool:
        for _ in pool.map(lambda tenant: start_site(tenant, settings), own):
            pass


def set_mode(store: Store, slug: str, mode: str) -> None:
    """Move a finished site into the parent process of its release, or back into a service of its own.

    If it does not answer there, it goes back to where it was.
    """

    with locked(path=site_lock(slug)), locked():
        settings, before = store.settings(), store.load(slug)
        if before is None or not before.applied:
            raise OrderError(f"There is no finished site {slug}.")
        if mode == "shared" and not shared.available(site.release_dir(settings)):
            raise OrderError("The installed release cannot run many sites in one process.")
        after = before.model_copy(update={"shared": mode == "shared"})
        try:
            set_up(after, settings, store, lambda step: None)
        except OrderError:
            set_up(before, settings, store, lambda step: None)
            raise OrderError(f"{slug} did not work as {mode} and is back in its old mode.") from None


def activate_site(store: Store, slug: str) -> None:
    """Make a copy to look at a site like every other: what has a date is published, overdue episodes at once."""

    with locked(path=site_lock(slug)), locked():
        tenant = store.load(slug)
        if tenant is None or not tenant.check_copy:
            raise OrderError(f"{slug} is no copy that a restore has set up under another name.")
        # Its environment changes, too: a copy has no access to Voxhelm.
        tenant = tenant.model_copy(update={"check_copy": False, "applied": INTERRUPTED})
        store.save(tenant)
        try:
            set_up(tenant, store.settings(), store, lambda step: None)
        except OrderError as error:
            message = f"{slug} is no copy any more, but did not get its new settings. cast-tenants update goes on."
            raise OrderError(message) from error


def run_transcripts(store: Store, slug: str, *, may_start: bool) -> int:
    """What ``cast-transcripts-<slug>.service`` does. While something else is at work on the site: nothing."""

    try:
        with locked(busy, site_lock(slug)):
            tenant = store.load(slug)
            if tenant is None:
                return 0
            return transcripts.look_after_site(tenant, store.settings(), may_start=may_start)
    except Busy:
        return 0  # the next look is in a minute


def when(seconds: int) -> str:
    return datetime.datetime.fromtimestamp(seconds, datetime.UTC).strftime("%Y-%m-%d %H:%M UTC")


def say(message: str) -> None:
    """Tell the operator; without anybody who hears it, because the connection is gone, the work goes on."""

    with contextlib.suppress(OSError):
        print(message, file=sys.stderr, flush=True)


def judge_copy(
    tenant: Tenant,
    original: Tenant | None,
    site_copy: backup.SiteCopy,
    database: Path,
    settings: HostSettings,
    store: Store,
) -> Restored:
    """What the record gets as ``restored``, before the files of the copy are in place.

    Tells the operator, and keeps in mind whether they may open the site.
    """

    copied = site_copy.tenant
    copy = access.ask_access(tenant, settings, database)
    restored = access.last_known(original, copied, copy, settings)
    openable = restored == "unknown" and access.never_private(original, copied, copy, settings)
    # Also takes away what an earlier restore has left there.
    store.set_never_private(tenant.slug, site_copy.taken_at if openable else None)
    say(f"cast-tenants: {tenant.slug}: in the backup of {when(site_copy.taken_at)} {access.in_words(copied, copy)}")
    return restored


def replace_files(
    existing: Tenant, private: Path, site_copy: backup.SiteCopy, settings: HostSettings, store: Store, report: Reporter
) -> Tenant:
    """Give a site the files of a copy. If that breaks off, it goes on with those it had."""

    if not access.can_shut_out(settings):
        raise backup.RestoreError(
            "The installed cast_hosting has no switch_off_restored_accounts to shut out who was removed since the "
            "backup; nothing was changed. Deploy one that has it."
        )
    home = Path(site.home(existing))
    if existing.replacing:
        with contextlib.suppress(OrderError):
            existing = settle_exchange(existing, store)
    if not (home / "db.sqlite3").exists() or (site_copy.site_id and not store.known_id(existing)):
        # Also what is left of a restore that broke off before the account was there. The former files are of the same
        # site as the copy, so its number is right for them, too.
        number = store.known_id(existing) or site_copy.site_id or UNKNOWN
        env = store.environment(existing, settings, store.secret_key(existing), number)
        converge(site.set_up_account, report, FAILURES, tenant=existing, env=env)
    ready = backup.prepare(private, existing)
    # From here on every update finishes what stops half-way.
    tenant = existing.model_copy(update={"applied": INTERRUPTED, "replacing": backup.kept_name(existing)})
    store.save(tenant)
    kept = backup.REPLACED / tenant.replacing
    try:
        backup.stop_site(tenant)
        # Not earlier: until now somebody could make the site private.
        restored = judge_copy(existing, existing, site_copy, ready / "db.sqlite3", settings, store)
        marked = tenant.model_copy(update={"restored": restored})
        backup.exchange(ready, tenant, home, lambda: store.save(marked))
    except BaseException:
        with contextlib.suppress(OrderError, OSError):
            if not (home / "db.sqlite3").exists():
                store.save(tenant)  # its files come back, and nobody has to be shut out of those
            set_up(store.load(tenant.slug) or tenant, settings, store, report)
        now = "those of the copy" if kept.exists() else "those from before"
        say(f"cast-tenants: the exchange broke off; the files of {tenant.slug} are {now}")
        raise
    if kept.exists():
        say(f"The files until now are in {kept}")
    return settle_exchange(marked, store)


def same_number(one: str, other: str) -> bool:
    """Whether two sites with the same name and mail address may be the same; a missing number says nothing."""

    return not one or not other or one == other


def restore_site(store: Store, text: str, *, report: Reporter = lambda step: None) -> str:
    """Set a site up from a copy of the backup and return its address."""

    request = backup.Restore.model_validate_json(text)
    private: Path | None = None
    try:
        with locked(path=site_lock(request.slug)), locked():
            settings, existing = store.settings(), store.load(request.slug)
            if existing is not None and not request.replace:
                raise backup.RestoreError(f"{request.slug} exists; nothing was changed.")
            if existing is not None and existing.importing:
                raise backup.RestoreError(f"{request.slug} is an import that did not come to its end. Remove it first.")
            if store.erasing(request.slug).exists():
                raise backup.RestoreError(f"{request.slug} is being deleted. Send the order erase again first.")
            private = backup.take_in(request.source)
            copy = backup.SiteCopy.model_validate_json((private / "site.json").read_text())
            if request.replace and (existing is None or copy.tenant.slug != request.slug):
                raise backup.RestoreError("Only an existing site can be replaced, and only by its own copy.")
            if existing is not None and copy.tenant.email.lower() != existing.email.lower():
                # The name of a removed site may belong to somebody else by now.
                raise backup.RestoreError("The copy belongs to another customer.")
            if existing is not None and not same_number(copy.site_id, store.known_id(existing)):
                raise backup.RestoreError(
                    "The copy is of another site that had this name before; nothing was changed. "
                    "Restore it under another name."
                )
            if existing is not None:
                tenant = replace_files(existing, private, copy, settings, store, report)
            else:
                # After the loss of a host all its sites come back at once. Let's Encrypt does not count names
                # that had a certificate before.
                back = copy.tenant.slug == request.slug
                order, suspended = backup.order_for(copy, request.slug), copy.tenant.suspended
                # What was closed to the public stays so, also under another name.
                tenant = reserve(
                    order,
                    settings,
                    store,
                    had_certificate=back,
                    suspended=suspended,
                    check_copy=copy.tenant.check_copy or not back,
                    restored="unknown",
                    time_zone=copy.tenant.time_zone,
                )
                # A copy to look at is another site than the original.
                number = (copy.site_id or UNKNOWN) if back else str(uuid.uuid4())
                env = store.environment(tenant, settings, store.secret_key(tenant), number)
                converge(site.set_up_account, report, FAILURES, tenant=tenant, env=env)
                ready = backup.prepare(private, tenant)
                original = None if back else store.load(copy.tenant.slug)
                if original is not None and not (
                    original.email.lower() == copy.tenant.email.lower()
                    and same_number(copy.site_id, store.known_id(original))
                ):
                    original = None  # the name of a removed site belongs to another one by now
                restored = judge_copy(tenant, original, copy, ready / "db.sqlite3", settings, store)
                tenant = tenant.model_copy(update={"restored": restored})
                store.save(tenant)
                backup.put_in_place(ready, Path(site.home(tenant)))
                # Should the rest fail, the next update finishes it.
                tenant = tenant.model_copy(update={"applied": INTERRUPTED})
                store.save(tenant)
            set_up(tenant, settings, store, report)
            if tenant.suspended:
                say(f"cast-tenants: {tenant.slug} is suspended, as before")
            if tenant.check_copy:
                say(f"cast-tenants: {tenant.slug} is a copy to look at and publishes nothing")
            return f"{tenant.url(settings)}/"
    finally:
        backup.clean_up(private)
        # Uploaded for this order alone, also when it was refused.
        backup.clean_up(backup.INCOMING / request.source)


def list_restored(store: Store) -> None:
    """The sites that ``open-restored`` would open, and the command for all of them."""

    settings, found = store.settings(), []
    for slug, taken_at in sorted(store.never_private().items()):
        tenant = store.load(slug)
        if tenant is None or tenant.restored or access.open_again(tenant, settings, taken_at, "look") != "closed":
            continue
        found.append(slug)
        print(f"{slug}: closed by its restore; in the backup of {when(taken_at)} it never was private")
    if found:
        print(f"Those that you know to be for the public: cast-tenants open-restored {' '.join(found)}")
    else:
        print("There is no site that a restore has closed and that you can open.")


def open_restored(store: Store, slugs: Sequence[str]) -> int:
    """Open the podcasts for the public among the sites that a restore has closed; the operator says which they are.

    Whatever they say, a site stays closed that was private in its backup, or ever before.
    """

    left = 0
    for slug in slugs:
        with locked(path=site_lock(slug)), locked():
            tenant, taken_at = store.load(slug), store.never_private().get(slug)
            if tenant is None:
                answer = "there is no such site"
            elif taken_at is None:
                answer = (
                    "stays as it is: this opens only what a restore has closed and what never was private in its backup"
                )
            elif tenant.restored:
                answer = "its restore has not come to its end; run cast-tenants update first"
            else:
                result = access.open_again(tenant, store.settings(), taken_at, "open")
                if result in ("opened", "open"):
                    store.set_never_private(slug, None)
                    done = "is open to the public" if result == "opened" else "was open already"
                    say(f"cast-tenants: {slug}: {done}{', but still suspended' if tenant.suspended else ''}")
                    continue
                answer = "its database gives no answer"
                if result == "signed-in":
                    answer = "somebody has signed in there since; it is opened in its CMS under Settings > Private site"
        left += 1
        say(f"cast-tenants: {slug}: {answer}")
    return 1 if left else 0


class NewSite(BaseModel):
    """The first line for ``cast-tenants import-package``; the package itself follows."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    slug: Slug
    email: Email
    test: StrictBool = False
    # Bytes of the package.
    size: Annotated[StrictInt, Field(ge=1)]


def import_package(store: Store, source: IO[bytes], report: Reporter) -> tuple[str, str]:
    """Set a new site up for the package that arrives on ``source`` and fill it: its address and the notes.

    Until the package is in, the record says ``importing``: nobody can reach the site, and nothing opens it. It also
    says that it is a test site, so ``remove`` takes away what a failure leaves. The same import may come again.
    """

    request = NewSite.model_validate_json(source.readline(65536))
    values: dict[str, Any] = {"kind": "create", "slug": request.slug, "email": request.email, "test": True}
    # Refuses reserved names before anything arrives.
    order = Order(title="Podcast", language="en", theme="bootstrap5", **values)
    with locked(path=site_lock(request.slug)):
        existing = store.load(request.slug)
        if existing is not None:
            if not existing.importing or existing.email.lower() != request.email.lower():
                raise OrderError(f"{request.slug} exists; nothing was changed.")
            # An earlier run was stopped, perhaps between the files and the rows, perhaps with another package.
            with locked():
                remove_site(order, store, lambda step: None)
        if not packages.enough_space(request.size):
            raise OrderError("There is not enough free space on the server.")
        notes = ""
        try:
            path = packages.receive(source, request.size, request.slug)
            found = packages.describe(path)
            order = Order(title=found.title, language=found.language, theme=found.theme, **values)
            with locked():
                settings = store.settings()
                tenant = reserve(order, settings, store, time_zone=found.time_zone, importing=True)
                env = store.environment(tenant, settings, store.secret_key(tenant))
                converge(site.set_up_unopened, report, FAILURES, tenant=tenant, settings=settings, env=env)
            with locked(path=IMPORT_LOCK):
                notes = packages.fill_new_site(tenant, settings, path, report)
            # Never empty: from here on it is a site like every other, which an update opens if this run stops.
            tenant = tenant.model_copy(update={"importing": False, "test": request.test, "applied": INTERRUPTED})
            with locked():
                settings = store.settings()
                set_up(tenant, settings, store, report)
            return f"{tenant.url(settings)}/", notes
        except BaseException:
            left = store.load(request.slug)
            if left is not None and left.importing:
                print(
                    f"cast-tenants: the import into {request.slug} did not come to its end, and the site stays closed. "
                    f"The same command begins again from the beginning. "
                    f'The order "remove" with {request.email} takes it away.',
                    file=sys.stderr,
                )
            elif left is not None:
                print(
                    f"cast-tenants: the content of {request.slug} is there, but the site did not open. "
                    f'The order "create" with {request.email} or the next deploy goes on. {notes}',
                    file=sys.stderr,
                )
            raise
        finally:
            packages.drop_received(request.slug)


def run_import_package(store: Store) -> int:
    try:
        url, message = import_package(store, sys.stdin.buffer, emit)
    except (OrderError, packages.PackageError, ValidationError) as error:
        emit({"finish": {"success": False, "url": "", "message": str(error)}})
        return 1
    emit({"finish": {"success": True, "url": url, "message": message}})
    return 0


def run_export_by_hand(store: Store, slug: str) -> int:
    """The package goes to standard output, everything else to standard error."""

    with os.fdopen(os.dup(sys.stdout.fileno()), "wb") as target:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        try:
            file, message = export_by_hand(store, slug, emit)
        except (OrderError, packages.PackageError) as error:
            print(f"cast-tenants: {error}", file=sys.stderr)
            return 1
        with file:
            shutil.copyfileobj(file, target, 1024 * 1024)
    if message:
        print(f"cast-tenants: {message}", file=sys.stderr)
    return 0


# The second one: the terminal of an operator is gone.
ENDINGS = (signal.SIGTERM, signal.SIGHUP)


def _terminate(_signal: int, _frame: Any) -> NoReturn:
    # systemd stops every process of the agent, and each one stops those it started: the second
    # signal must not cut the cleaning up short.
    for ending in ENDINGS:
        signal.signal(ending, signal.SIG_IGN)
    raise SystemExit(143)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cast-tenants", description="Podcast sites of this host.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="carry out one order from standard input")
    commands.add_parser("stale", help="list the sites that need an update")
    commands.add_parser("update", help="update every finished site")
    commands.add_parser("start", help="start the services of all sites after a boot, a few at a time")
    mode = commands.add_parser("mode", help="run a site alone or as a copy of its release's parent process")
    mode.add_argument("slug")
    mode.add_argument("mode", choices=("own", "shared"))
    activate = commands.add_parser("activate", help="let a copy from a restore publish what has a date")
    activate.add_argument("slug")
    commands.add_parser("snapshot", help="lay every finished site out for the backup")
    commands.add_parser("restore", help="set a site up from a copy, as the order on standard input says")
    opening = commands.add_parser("open-restored", help="open podcasts for the public that a restore has closed")
    opening.add_argument("slugs", nargs="*", metavar="slug", help="none: list the sites that this can open")
    export = commands.add_parser("export", help="write the package of a site to standard output")
    export.add_argument("slug")
    commands.add_parser("import-package", help="set a new site up from a package, both from standard input")
    commands.add_parser("publish", help="publish on every site what has a date that has come")
    transcript = commands.add_parser("transcripts", help="go on with the transcripts that customers ordered")
    transcript.add_argument("slug", nargs="?", help="only this site, and wait for the end")
    transcript.add_argument("--no-new", action="store_true", help="only look after those that Voxhelm has already")
    commands.add_parser("report", help="tell the management site which sites there are")
    commands.add_parser("status", help="write the state of all sites for the monitoring")
    agent = commands.add_parser("agent", help="fetch and carry out orders")
    agent.add_argument("--url", type=check_agent_url, help="other address than the configured one, for a test")
    agent.add_argument("--token-file", type=Path, default=Path(site.ETC / "agent-token"))
    agent.add_argument("--once", action="store_true", help="one after the other, and stop when there is none left")
    agent.add_argument("--workers", type=int, default=WORKERS, help="orders at the same time (default: %(default)s)")
    options = parser.parse_args(argv)
    for ending in ENDINGS:
        if signal.getsignal(ending) != signal.SIG_IGN:  # as with nohup
            signal.signal(ending, _terminate)
    store = Store()
    if options.command == "run":
        return run_order(store, sys.stdin.read())
    if options.command == "stale":
        print("\n".join(tenant.slug for tenant in stale(store)))
        return 0
    if options.command == "update":
        return update_sites(store)
    if options.command == "start":
        start_sites(store)
        return 0
    if options.command == "mode":
        try:
            set_mode(store, options.slug, options.mode)
        except OrderError as error:
            print(f"cast-tenants: {error}", file=sys.stderr)
            return 1
        return 0
    if options.command == "activate":
        try:
            activate_site(store, options.slug)
        except OrderError as error:
            print(f"cast-tenants: {error}", file=sys.stderr)
            return 1
        return 0
    if options.command == "export":
        return run_export_by_hand(store, options.slug)
    if options.command == "import-package":
        return run_import_package(store)
    if options.command == "publish":
        return publish.publish(store, locked)
    if options.command == "report":
        return report_sites(store)
    if options.command == "transcripts":
        if options.slug is None:
            return transcripts.look_after_all(store, locked)
        return run_transcripts(store, options.slug, may_start=not options.no_new)
    if options.command == "snapshot":
        return backup.snapshot(store)
    if options.command == "restore":
        try:
            print(restore_site(store, sys.stdin.read()))
        except (backup.RestoreError, OrderError, ValidationError) as error:
            print(f"cast-tenants: {error}", file=sys.stderr)
            return 1
        return 0
    if options.command == "open-restored":
        if options.slugs:
            return open_restored(store, options.slugs)
        list_restored(store)
        return 0
    if options.command == "status":
        token = Path(site.ETC / "agent-token").read_text().strip()
        status.write_status(store, Api(store.settings().agent_url, token))
        return 0
    if options.workers > 1 and not options.once:
        serve_side_by_side((*COMMAND, *(sys.argv[1:] if argv is None else argv), "--workers=1"), options.workers)
    api = Api(options.url or store.settings().agent_url, options.token_file.read_text().strip())
    serve_orders(api, Desk(DESK, api.origin), once=options.once)
    return 0
