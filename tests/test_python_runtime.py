"""Pin comparison of ops_deploy.services._python_runtime."""

import re

import pytest

from ops_deploy.services._python_runtime import PYTHON_PIN_PATTERN, is_release, pin_matches


@pytest.mark.parametrize(
    ("pin", "reported", "matches"),
    [
        ("3.15.3", "Python 3.15.3", True),
        ("3.15.3", "Python 3.15.3\n", True),
        ("3.15.3", "Python 3.15.2", False),
        ("3.15.3", "Python 3.15.30", False),
        ("3.15.3", "Python 3.15.3+", True),
        ("3.15.3", "Python 3.15.3rc1", False),
        # A series pin takes any interpreter of the series, pre-releases too.
        ("3.15", "Python 3.15.3", True),
        ("3.15", "Python 3.15.0rc1", True),
        ("3.15", "Python 3.14.9", False),
        ("3.1", "Python 3.15.3", False),
        ("3.15.3", "", False),
        ("3.15.3", "runuser: failed to execute /home/x/.venv/bin/python: No such file or directory", False),
    ],
)
def test_pin_matches(pin: str, reported: str, matches: bool) -> None:
    assert pin_matches(pin, reported) is matches


@pytest.mark.parametrize("pin", ["3.14", "3.15.3", "3.15.0", "3.9", "3.0"])
def test_pins_accepted(pin: str) -> None:
    assert re.fullmatch(PYTHON_PIN_PATTERN, pin)


@pytest.mark.parametrize("pin", ["3.15.03", "3.015", "3", "3.15.3.1", "3.15rc1", "cpython@3.15", "4.0"])
def test_pins_refused(pin: str) -> None:
    assert re.fullmatch(PYTHON_PIN_PATTERN, pin) is None


def test_is_release() -> None:
    assert is_release("3.15.3")
    assert not is_release("3.15")
