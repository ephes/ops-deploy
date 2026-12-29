"""Timeouts and process ends in tests that do not depend on the machine's load.

A test of a timeout needs the child to have got somewhere (its pid written, its
trap set) before the time is up. On a busy machine starting a program takes
many times as long, so a fixed second is sometimes too short:

- :func:`count_timeouts_from` starts the clock of ``subprocess`` timeouts only
  once the child is ready, for code that runs in the test process;
- :func:`limit_for` measures what the child needs now, for code that runs in a
  process of its own and gets its limit as a setting.

Whether a child was killed is seen from the process (:func:`wait_ended`), not
from a file it did not write during a pause.
"""

from __future__ import annotations

import math
import os
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

# Only a test that fails waits this long.
LIMIT = 60.0


def wait_until(condition: Callable[[], object], what: str, limit: float = LIMIT) -> None:
    deadline = time.monotonic() + limit
    while not condition():
        assert time.monotonic() < deadline, f"{what}: not within {limit:g} s"
        time.sleep(0.01)


def written(path: Path) -> bool:
    """Whether a line has been written to ``path`` (a shell creates the file before it writes)."""

    return path.exists() and path.read_text().endswith("\n")


def process_ended(pid: int) -> bool:
    """Whether ``pid`` is gone or a zombie, i.e. can never run again."""

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    if Path("/proc/self/stat").exists():
        try:
            fields = (Path("/proc") / str(pid) / "stat").read_text().rpartition(")")[2].split()
        except (FileNotFoundError, ProcessLookupError):
            return True
        return fields[0] in ("Z", "X")
    ps = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False)
    state = ps.stdout.strip()
    if not state:
        # Gone between the two probes, or ps failed: only signal 0 can tell.
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False
    return state.startswith("Z")


def wait_ended(pid: int, limit: float = 30.0) -> None:
    """``pid`` was killed: a process that is only asleep still runs after ``limit`` seconds.

    A killed member of a process group is reparented when its leader dies;
    until its new parent reaps it, it still answers signal 0.
    """

    wait_until(lambda: process_ended(pid), f"process {pid} was not stopped", limit)


def count_timeouts_from(monkeypatch: pytest.MonkeyPatch, ready: Callable[[], object]) -> None:
    """From now on the timeout of ``Popen.communicate`` (and ``subprocess.run``) counts from ``ready()``.

    A child that ends before that is simply done.
    """

    original = subprocess.Popen.communicate
    was_ready = False

    def communicate(self: Any, input: Any = None, timeout: float | None = None) -> Any:
        nonlocal was_ready
        deadline = time.monotonic() + LIMIT
        while timeout is not None and not was_ready:
            if ready():
                was_ready = True
                break
            assert time.monotonic() < deadline, f"the child was not ready within {LIMIT:g} s"
            try:
                return original(self, input, 0.02)
            except subprocess.TimeoutExpired:
                input = None  # communicate() keeps what is left of it
        return original(self, input, timeout)

    monkeypatch.setattr(subprocess.Popen, "communicate", communicate)


def limit_for(argv: Sequence[str | Path], *, env: Mapping[str, str] | None = None) -> int:
    """Whole seconds that ``argv`` comfortably ends in as busy as the machine is now (at least 1).

    Running it here also pays the cost of a new file's first ``exec`` on macOS
    (``tests/stubs.py``).
    """

    subprocess.run(argv, env=env, capture_output=True, check=False)
    started = time.monotonic()
    subprocess.run(argv, env=env, capture_output=True, check=False)
    return max(1, math.ceil(10 * (time.monotonic() - started)))
