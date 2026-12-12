"""Exact CPython releases for services that sync their venv with ``uv sync --python``.

uv downloads a missing interpreter during ``uv sync`` from the catalog built
into the host's uv. A patch pin newer than that catalog (CPython 3.15.3 on uv
0.13.x) cannot be downloaded that way, so :func:`ensure_python` installs it
first from :data:`~ops_deploy.helpers.python.PYTHON_CATALOG_URL`, into the
store the sync uses (the service user's uv configuration, read from the site).
:func:`venv_python_differs` tells a service that its venv runs another
release than the pin, so the venv is rebuilt even without a source change.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath

from pyinfra import host
from pyinfra.api.operation import OperationMeta
from pyinfra.facts.server import Command
from pyinfra.operations import server

from ops_deploy.helpers.python import DEFAULT_UV, PYTHON_CATALOG_ENV, _as_user

# A pin a service config accepts: a minor series (3.14) or a release (3.15.3),
# without leading zeros (uv would read 3.15.03 as 3.15.3, the comparison not).
PYTHON_PIN_PATTERN = r"^3\.(0|[1-9][0-9]?)(\.(0|[1-9][0-9]?))?$"
_RELEASE = re.compile(r"3\.(0|[1-9][0-9]?)\.(0|[1-9][0-9]?)")
# ``Python 3.15.3``; a pre-release or a local build adds a suffix (``3.15.0rc1``, ``3.15.3+``).
_REPORTED = re.compile(r"Python (3\.[0-9]+)\.([0-9]+)(\S*)")


def is_release(pin: str) -> bool:
    """Whether ``pin`` names one release (``3.15.3``) rather than a series."""

    return _RELEASE.fullmatch(pin) is not None


def pin_matches(pin: str, reported: str) -> bool:
    """Whether ``python --version`` output ``reported`` satisfies ``pin``.

    A release pin (``3.15.3``) takes only that final release (a local build's
    bare ``+``, ``3.15.3+``, counts as that release, as it does for uv), a
    minor pin (``3.14``) any interpreter of the series, pre-releases included
    (as the services' former major.minor comparison did). Anything else (an
    error, no output) does not match.
    """

    found = _REPORTED.fullmatch(reported.strip())
    if found is None:
        return False
    series, patch, suffix = found.groups()
    if _RELEASE.fullmatch(pin) is None:
        return series == pin
    return f"{series}.{patch}" == pin and suffix in ("", "+")


def venv_python_differs(venv: PurePosixPath, pin: str, *, user: str, home: PurePosixPath) -> bool:
    """Whether the venv's interpreter, run as ``user``, reports a release other than ``pin``.

    False when no interpreter answers with ``Python ...`` (no venv yet, or a
    broken one: callers sync while ``<venv>/bin/python`` is not executable).
    """

    probe = _as_user(user, home, {}, [str(venv / "bin" / "python"), "--version"])
    reported = str(host.get_fact(Command, command=f"{probe} 2>&1 || true") or "").strip()
    return reported.startswith("Python ") and not pin_matches(pin, reported)


def python_present(
    *, user: str, home: PurePosixPath, version: str, cwd: PurePosixPath, uv: PurePosixPath = DEFAULT_UV
) -> bool:
    """Read-only: whether uv finds release ``version`` in ``user``'s managed store (as the sync would)."""

    find = [str(uv), "python", "find", "--managed-python", "--system", "--no-python-downloads", "--no-cache"]
    lookup = f"{{ {_in_dir(user, home, {}, cwd, [*find, version])}; }} >/dev/null 2>&1 && echo present || true"
    return host.get_fact(Command, command=lookup) == "present"


def ensure_python(
    *, user: str, home: PurePosixPath, version: str, cwd: PurePosixPath, name: str, uv: PurePosixPath = DEFAULT_UV
) -> OperationMeta | None:
    """Install CPython ``version`` for ``user`` with ``uv python install`` unless uv finds it.

    Only for a release pin: a minor pin keeps uv's own download during the
    sync. Lookup and install run in ``cwd`` (the site the sync runs in), so they
    read the same uv configuration as the sync and use its store. The install
    allows downloads (``UV_PYTHON_DOWNLOADS=manual`` over a configured
    ``never``) and reads the pinned catalog; uv checks each archive against the
    SHA-256 the catalog lists. ``--no-bin`` leaves ``~/.local/bin`` alone.
    ``uv`` is the binary the service's sync runs (homelab's ``uv_path``).
    """

    if _RELEASE.fullmatch(version) is None or python_present(user=user, home=home, version=version, cwd=cwd, uv=uv):
        return None
    env = {"UV_PYTHON_DOWNLOADS": "manual", **PYTHON_CATALOG_ENV}
    install = [str(uv), "python", "install", "--no-bin", version]
    return server.shell(name=name, commands=[_in_dir(user, home, env, cwd, install)])


def _in_dir(user: str, home: PurePosixPath, env: dict[str, str], cwd: PurePosixPath, argv: list[str]) -> str:
    # Root leaves its own directory (cd /); the user enters cwd, never root.
    enter = ["sh", "-c", 'cd "$1" && shift && exec "$@"', "sh", str(cwd)]
    return f"cd / && {_as_user(user, home, env, [*enter, *argv])}"
