"""Tell the owner once when a Nyxmon check has been yellow for days (ops-deploy ``services.obs_daily``), stdlib only.

Nyxmon sends a warning only in its weekly digest, so a check that stays yellow
reaches nobody for up to a week. ``obs_yellow.py --config FILE`` (a timer, as
the Nyxmon user) reads the daily evidence packs, whose ``nyxmon_not_ok`` lists
the checks that were not ok that morning, and sends one Telegram message per
check and yellow streak, through the routine's sender
(``obs_daily_send.py``). No language model takes part.

- A streak is the run of newest packs that all list the check. A pack that
  does not exist or could not read Nyxmon neither counts nor ends it.
- A check that was ok for an hour without a break since the pack before
  (``recovered``) starts its streak anew: a security update that waits for the
  same morning's installation is not a warning that nobody looks at.
- A check whose failing rules are all in ``ignore_paths`` is not yellow (a Mac
  that sleeps by design).
- The message goes out from the ``days``-th pack of the streak on, while
  Nyxmon's latest result still is a warning: a check that is green again needs
  nobody (nor one that was ok for an hour since the newest pack), and a red
  one already alerts on its own.

``yellow.json`` keeps which streaks were reported and ``epoch``, the last run
after which nothing was left to send (or the first run at all); the status endpoint serves its age. A
message Telegram refused is sent by the next run. ``--dry-run`` prints what
would be sent and writes nothing.
Exit status: 0 done, 1 a message was not delivered or the state is unusable, 2 bad config.
"""

from __future__ import annotations

import argparse
import fnmatch
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import date
from types import ModuleType
from typing import Any

SENDER_TIMEOUT = 120
WEEKDAYS = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")
MAX_PATHS = 3

Pack = tuple[str, dict[str, dict[str, Any]]]


def _pack_module() -> ModuleType:
    """``obs_pack.py`` from this directory (``-I`` keeps it off ``sys.path``)."""

    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "obs_pack.py")
    spec = importlib.util.spec_from_file_location("obs_pack", path)
    if spec is None or spec.loader is None:
        raise ImportError(path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def key_of(entry: dict[str, Any]) -> str:
    return f"{entry['service']} / {entry['check']}"


def load_packs(directory: str) -> list[Pack]:
    """``(date, not-ok entries by key)`` of every usable pack, oldest first."""

    packs = []
    for name in sorted(os.listdir(directory)):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.json", name):
            continue
        try:
            with open(os.path.join(directory, name), encoding="utf-8") as handle:
                listed = json.load(handle).get("nyxmon_not_ok")
            if isinstance(listed, list):
                packs.append((name[:10], {key_of(entry): entry for entry in listed}))
        except (OSError, ValueError, AttributeError, KeyError, TypeError) as error:
            print(f"obs-yellow: {name} skipped: {type(error).__name__}", file=sys.stderr)
    return packs


def counts(entry: dict[str, Any] | None, ignore_paths: list[str]) -> bool:
    """Whether the pack's entry makes the day a yellow (or red) one."""

    if entry is None:
        return False
    failing = entry.get("failing")
    return not (failing and all(path in ignore_paths for path in failing))


def streak(packs: list[Pack], key: str, ignore_paths: list[str]) -> tuple[str, int] | None:
    """``(first day, packs)`` of the streak that reaches the newest pack."""

    found = None
    for day, entries in reversed(packs):
        entry = entries.get(key)
        if not counts(entry, ignore_paths):
            break
        found = (day, found[1] + 1 if found else 1)
        if entry and entry.get("recovered"):
            break
    return found


def german_day(day: str) -> str:
    value = date.fromisoformat(day)
    return f"{WEEKDAYS[value.weekday()]} {value.day:02d}.{value.month:02d}."


def message(entry: dict[str, Any], since: str, today: str, texts: list[list[str]]) -> str:
    days = (date.fromisoformat(today) - date.fromisoformat(since)).days + 1
    measures = next((text for pattern, text in texts if fnmatch.fnmatchcase(entry["check"], pattern)), None)
    lines = [
        f"🟡 {entry['check']}",
        f"Gelb seit {german_day(since)} ({days} Tage).",
        f"Misst: {measures}" if measures else f"Dienst in Nyxmon: {entry['service']}",
    ]
    failing = entry.get("failing") or []
    if failing:
        more = f" und {len(failing) - MAX_PATHS} weitere" if len(failing) > MAX_PATHS else ""
        lines.append("Auffällig: " + ", ".join(path.removeprefix("$.") for path in failing[:MAX_PATHS]) + more)
    return "\n".join(lines)


def evaluate(
    packs: list[Pack], reported: dict[str, Any], *, days: int, ignore_paths: list[str]
) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, str]]]:
    """The reported streaks that still run, and those the packs make due, by check.

    Without a single pack nothing is known, so what was reported stays."""

    if not packs:
        return reported, {}
    today = packs[-1][0]
    running, due = {}, {}
    for key in sorted(packs[-1][1]):
        found = streak(packs, key, ignore_paths)
        if found is None:
            continue
        since, seen = found
        before = reported.get(key)
        # ``seen`` is the last pack that listed the reported streak: old packs are pruned, so its first day moves.
        if isinstance(before, dict) and since <= str(before.get("seen", "")):
            running[key] = {"since": str(before.get("since", since)), "seen": today}
        elif seen >= days:
            due[key] = {"since": since, "seen": today}
    return running, due


def still_yellow(entry: dict[str, Any] | None, ignore_paths: list[str]) -> bool:
    """Whether Nyxmon's own answer now (an entry as in a pack) still is the streak's warning."""

    return (
        entry is not None
        and entry["status"] == "warning"
        and not entry["recovered"]
        and counts(entry, ignore_paths)
    )


def read_state(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as handle:
            state = json.load(handle)
    except FileNotFoundError:
        return {}
    if not isinstance(state, dict) or not isinstance(state.get("reported"), dict):
        raise ValueError("not a yellow report state")
    return state


def write_state(path: str, state: dict[str, Any]) -> None:
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".obs-yellow-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o640)
            json.dump(state, handle, indent=1, sort_keys=True, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def send(sender: dict[str, Any], text: str) -> bool:
    """One Telegram message with sound, through Nyxmon's notifier (this process already is the Nyxmon user)."""

    argv = [sender["python"], "-I", sender["script"], "--env-file", sender["env_file"], "--high"]
    try:
        done = subprocess.run(
            argv, input=text, cwd=sender["cwd"], capture_output=True, text=True, timeout=SENDER_TIMEOUT, check=False
        )
    except (OSError, subprocess.SubprocessError) as error:
        print(f"obs-yellow: sender did not run: {type(error).__name__}", file=sys.stderr)
        return False
    if done.returncode != 0:
        last = done.stderr.strip().splitlines()[-1:] or [""]
        print(f"obs-yellow: sender exit {done.returncode}: {last[0][:160]}", file=sys.stderr)
    return done.returncode == 0


def run(
    config: dict[str, Any],
    now: float,
    not_ok: Callable[[], list[dict[str, Any]]],
    deliver: Callable[[str], bool],
    *,
    dry_run: bool = False,
) -> int:
    yellow = config["yellow"]
    path = os.path.join(config["state_dir"], "yellow.json")
    state = read_state(path)
    reported, due = evaluate(
        load_packs(os.path.join(config["state_dir"], "packs")),
        state.get("reported", {}),
        days=yellow["days"],
        ignore_paths=yellow["ignore_paths"],
    )
    sent = failed = 0
    for key, record in due.items():
        # Asked again for every message: one that hangs takes minutes.
        entry = {key_of(found): found for found in not_ok()}.get(key)
        if entry is None or not still_yellow(entry, yellow["ignore_paths"]):
            continue
        text = message(entry, record["since"], record["seen"], yellow["texts"])
        if dry_run:
            print(text, end="\n\n")
        elif deliver(text):
            sent += 1
            reported[key] = record
            # After every message: a stop in between repeats none of those already sent.
            write_state(path, {**state, "reported": reported})
        else:
            failed += 1
    if dry_run:
        return 0
    # A first run that fails starts the clock too: its age must grow into an alarm.
    write_state(path, {"reported": reported, "epoch": state.get("epoch", int(now)) if failed else int(now)})
    print(f"obs-yellow: {sent} sent, {failed} not delivered, {len(reported)} streak(s) reported")
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Report Nyxmon checks that stay yellow")
    parser.add_argument("--config", required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        with open(args.config, encoding="utf-8") as handle:
            config = json.load(handle)
        sender = config["sender"]
        config["yellow"]
    except (OSError, ValueError, KeyError) as error:
        print(f"obs-yellow: config unusable: {type(error).__name__}", file=sys.stderr)
        return 2
    try:
        nyxmon_not_ok = _pack_module().nyxmon_not_ok
        return run(
            config,
            time.time(),
            lambda: nyxmon_not_ok(config["nyxmon_db"], time.time()),
            lambda text: send(sender, text),
            dry_run=args.dry_run,
        )
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"obs-yellow: {type(error).__name__}: {str(error)[:200]}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
