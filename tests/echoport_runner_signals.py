"""SIGTERM for a rendered Echoport runner that runs in the test's own process."""

from __future__ import annotations

import contextlib
import signal
import sys
from collections.abc import Callable, Iterator
from typing import Any

ENDED = "ended by SIGTERM"


@contextlib.contextmanager
def own_process() -> Iterator[None]:
    """fail_on_sigterm() is for the whole process, which here is the test run's: undo it."""
    handler, streams = signal.getsignal(signal.SIGTERM), (sys.stdout, sys.stderr)
    yield
    signal.signal(signal.SIGTERM, handler)
    sys.stdout, sys.stderr = streams


def terminate(*args: Any, **kwargs: Any) -> None:
    signal.raise_signal(signal.SIGTERM)


def first(action: Callable[[], None]) -> Callable[..., None]:
    """`action` at the first call only."""
    left = [action]

    def call(*args: Any, **kwargs: Any) -> None:
        if left:
            left.pop()()

    return call
