#!/usr/bin/env python3
"""Deletes from the backups what is over: the media of podcast sites that were erased, and backups that failed.

Echoport's retention deletes the backups it knows as successful when they are KEEP_DAYS old. Two things stay for ever:
the media, which all backups of a site share, and backups that failed on the way, with the databases of customers in them.
This script runs once a day beside it, as the same user and with the same account; the account of the backup itself
cannot delete. Names are explained in backup.py beside this file.

It deletes the files of a place (``<site>.<number>``) only if all of this is true:

- the bucket has a note that an order ``erase`` deleted this very site, and the note is KEEP_DAYS old. A site that is
  gone for another reason has none: a lost host, a removed test site, no list from the host. The note goes when a
  restore has brought the site back;
- no backup that is still there, complete or not, needs the place. Two sites never share one, not even with one name;
- the newest complete backup is recent. When the backups stand still or the clock is wrong, nothing at all is deleted.

What is not clear stays and makes the run fail, which the monitoring of the timers shows. The backup does not notice.
``--dry-run`` only says what would go. Lines name sites by their number alone.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import re
import signal
import subprocess
import sys
import time
from calendar import timegm
from pathlib import Path
from typing import IO, Any

SETTINGS = Path(__file__).with_name("cleanup.json")
DAY = 24 * 3600
# Echoport had its turn with everything that is older, also after a day without it.
LEFT_DAYS = 2
# From here on somebody has to look why something is still there.
LATE_DAYS = 7
NEWEST_MAX = 2 * DAY
# In one run. More at once is rather a mistake than a day's work; the rest waits, and the run fails.
MAX_SITES = 10
MAX_BACKUPS = 50
# A backup may take as long as Echoport lets it, an hour. It waits for this script in turn, so that gets a limit, too.
WAIT, WORK = 3600, 900

RUN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}-[0-9]{2}-[0-9]{2}")
PLACE = re.compile(r"([a-z][a-z0-9-]{1,30}[a-z0-9])\.([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})")


class Unclear(Exception):
    """Nothing was deleted, and somebody has to look."""


def when(run: str) -> int:
    return timegm(time.strptime(run[:19], "%Y-%m-%dT%H-%M-%S"))


class Store:
    def __init__(self, settings: dict[str, Any], *, dry_run: bool) -> None:
        self.mc, self.dry_run = settings["mc"], dry_run
        self.bucket = f"{settings['alias']}/{settings['bucket']}"

    def run(self, *arguments: str) -> str:
        result = subprocess.run([self.mc, *arguments], capture_output=True, text=True, errors="replace")
        if result.returncode != 0:
            # The paths have names of sites in them.
            said = re.sub(r"`[^`]*`|\S*/\S*|\S*\.tar\.gz\S*", "…", result.stderr.strip())
            raise RuntimeError(f"mc {arguments[0]} failed ({result.returncode}): {said[-300:]}")
        return result.stdout

    def listing(self, prefix: str) -> dict[str, int]:
        """Sizes of everything below a prefix, by the rest of the key."""

        lines = self.run("ls", "--recursive", "--json", f"{self.bucket}/{prefix}").splitlines()
        entries = [json.loads(line) for line in lines if line.startswith("{")]
        if any(entry.get("status") != "success" for entry in entries):
            raise RuntimeError("The bucket cannot be listed")
        return {entry["key"]: entry["size"] for entry in entries}

    def read(self, key: str) -> Any:
        return json.loads(self.run("cat", f"{self.bucket}/{key}"))

    def delete_note(self, key: str) -> None:
        if not self.dry_run:
            self.run("rm", "--quiet", f"{self.bucket}/{key}")

    def delete(self, prefix: str) -> None:
        assert prefix.endswith("/")  # else it would also take what only begins like it
        if self.dry_run:
            return
        self.run("rm", "--recursive", "--force", "--quiet", f"{self.bucket}/{prefix}")
        if self.listing(prefix):
            raise RuntimeError("Not everything was deleted")


class Cleanup:
    def __init__(self, settings: dict[str, Any], *, dry_run: bool, now: float) -> None:
        self.store, self.now = Store(settings, dry_run=dry_run), now
        self.target, self.keep_days = settings["target"], int(settings["keep_days"])
        self.watch: list[str] = settings["watch"]
        self.done = "would be deleted" if dry_run else "deleted"
        self.problems: list[str] = []
        self.keys: dict[str, int] = {}
        # What each backup has, without the shared files.
        self.runs: dict[str, set[str]] = {}
        self.manifests: dict[str, Any] = {}
        # The places of the sites that the newest backup has.
        self.present: set[str | None] = set()

    def older(self, run: str, days: int) -> bool:
        return self.now - when(run) >= days * DAY

    def manifest(self, run: str) -> Any:
        if run not in self.manifests:
            self.manifests[run] = self.store.read(f"{self.target}/{run}/manifest.json")
        return self.manifests[run]

    def look(self) -> None:
        self.keys = self.store.listing(f"{self.target}/")
        for key in self.keys:
            run, _, name = key.partition("/")
            if RUN.fullmatch(run):
                self.runs.setdefault(run, set()).add(name)
        complete = [run for run, names in self.runs.items() if "manifest.json" in names]
        newest = max(complete, default=None)
        if newest is None or not -DAY < self.now - when(newest) < NEWEST_MAX:
            raise Unclear(f"The newest complete backup is {newest or 'not there'}. Nothing is deleted.")
        self.present = {entry.get("objects") for entry in self.manifest(newest)["sites"].values()}
        if self.manifest(newest).get("erased_list") is not True:
            self.problems.append("The newest backup got no list of erased sites from the host.")

    def failed_backups(self) -> None:
        """Echoport keeps a failed backup for ever. Without a manifest, or with damaged files, a backup has failed."""

        left = []
        for run in sorted(run for run in self.runs if self.older(run, self.keep_days + LEFT_DAYS)):
            try:
                if "manifest.json" not in self.runs[run] or self.manifest(run).get("damaged"):
                    left.append(run)
            except (RuntimeError, ValueError) as error:
                self.problems.append(f"The manifest of {run} cannot be read: {error}")
        for run in left[:MAX_BACKUPS]:
            try:
                self.store.delete(f"{self.target}/{run}/")
            except RuntimeError as error:
                self.problems.append(f"The failed backup {run} is still there: {error}")
                continue
            print(f"Failed backup {run}: {len(self.runs.pop(run))} files {self.done}")
        if len(left) > MAX_BACKUPS:
            self.problems.append(f"{len(left) - MAX_BACKUPS} more failed backups wait for the next run.")

    def users(self, site: str, place: str) -> list[str]:
        """The backups that need the place. One without a readable manifest may."""

        found = []
        for run in sorted(run for run, names in self.runs.items() if f"{site}.tar.gz" in names):
            try:
                if self.manifest(run)["sites"][site].get("objects", site) == place:
                    found.append(run)
            except (RuntimeError, ValueError, LookupError, TypeError, AttributeError):
                found.append(run)
        return found

    def files_in(self, place: str) -> list[int]:
        return [size for key, size in self.keys.items() if key.startswith(f"current/objects/{place}/")]

    def erased_sites(self) -> None:
        cleaned = 0
        for key in sorted(key for key in self.keys if key.startswith("erased/")):
            match = PLACE.fullmatch(key.removeprefix("erased/").removesuffix(".json"))
            if match is None:
                self.problems.append("There is a note about an erased site that names none.")
                continue
            (site, number), place = match.groups(), match[0]
            sizes, unnumbered = self.files_in(place), self.files_in(site)
            try:
                if place in self.present:  # a backup with the site writes no note, so this one is older
                    self.store.delete_note(f"{self.target}/{key}")
                    print(f"Site {number}: note {self.done}, the site is back")
                    continue
                if not sizes and not unnumbered:
                    continue  # done
                since = str(self.store.read(f"{self.target}/{key}")["since"])
                if when(since) > self.now + DAY:
                    self.problems.append(f"Site {number}: it was erased in the future. Its files stay.")
                    continue
                if not self.older(since, self.keep_days):
                    continue
                if unnumbered and not self.users(site, site):
                    self.problems.append(
                        f"Site {number}: {len(unnumbered)} files lie under its name alone, from a time without numbers or "
                        "of another site. Look at them and delete them by hand."
                    )
                if not sizes:
                    continue
                if users := self.users(site, place):
                    text = f"Site {number}: {len(sizes)} files stay, {len(users)} backups may need them, last {users[-1]}"
                    print(text)
                    if self.older(since, self.keep_days + LATE_DAYS):
                        self.problems.append(f"{text}. It was erased long ago.")
                    continue
                cleaned += 1
                if cleaned > MAX_SITES:
                    self.problems.append(f"Site {number}: {len(sizes)} files wait for the next run.")
                    continue
                self.store.delete(f"{self.target}/current/objects/{place}/")
                print(f"Site {number}: {len(sizes)} files with {sum(sizes)} bytes {self.done}")
            except (RuntimeError, ValueError, LookupError, TypeError) as error:
                self.problems.append(f"Site {number}: its files are not all gone: {type(error).__name__}: {error}")

    def forgotten_backups(self) -> None:
        """What neither the retention nor this script has deleted may hold customers who left long ago."""

        old = {self.target: [run for run in self.runs if self.older(run, self.keep_days + LATE_DAYS)]}
        for target in self.watch:
            names = {match[0] for key in self.store.listing(f"{target}/") if (match := RUN.match(key))}
            old[target] = [run for run in names if self.older(run, self.keep_days + LATE_DAYS)]
        for target, runs in old.items():
            if runs:
                self.problems.append(f"{target}: {len(runs)} backups are too old, from {min(runs)}. Nobody deletes them.")

    def __call__(self) -> int:
        try:
            self.look()
            self.failed_backups()
            self.erased_sites()
            self.forgotten_backups()
        except (Unclear, RuntimeError, ValueError, LookupError) as error:
            self.problems.append(str(error))
        for problem in self.problems:
            print(problem, file=sys.stderr)
        if not self.problems:
            print("Nothing is left that should be gone")
        return 1 if self.problems else 0


def wait_for(lock: IO[str]) -> bool:
    end = time.monotonic() + WAIT
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() > end:
                return False
            time.sleep(1)


def main() -> int:
    parser = argparse.ArgumentParser(description="Deletes the media of erased podcast sites and failed backups.")
    parser.add_argument("--dry-run", action="store_true", help="only say what would be deleted")
    options = parser.parse_args()
    settings = json.loads(SETTINGS.read_text())
    # No backup may count on a file that goes in this moment.
    with open(settings["lock"]) as lock:
        if not wait_for(lock):
            print("A backup is still running. Nothing is deleted.", file=sys.stderr)
            return 1
        signal.alarm(WORK)
        return Cleanup(settings, dry_run=options.dry_run, now=time.time())()


if __name__ == "__main__":
    sys.exit(main())
