"""uv-managed Python apps and Django management commands.

Both helpers run their command as the service user via ``runuser`` inside the
command string. The ``_sudo``/``_sudo_user`` global arguments are banned (see
``tests/test_policy.py``), so the deploy connects as root and drops privileges
per command. ``HOME`` is set explicitly so uv's cache and Python's user paths
belong to the service user, not root.
"""

from __future__ import annotations

import shlex
from collections.abc import Callable, Sequence
from pathlib import PurePosixPath

from pyinfra import host
from pyinfra.api.operation import OperationMeta
from pyinfra.facts.server import Command
from pyinfra.operations import server

from ops_deploy.helpers.probes import probe, uv_sync_state, verify_probe

DEFAULT_UV = PurePosixPath("/usr/local/bin/uv")
# What the Ansible roles run: locked, runtime dependencies only.
DEFAULT_UV_SYNC_ARGS = ("--frozen", "--no-dev", "--no-default-groups")

# uv's Python download catalog at a fixed commit of astral-sh/uv: d228b22
# (astral-sh/uv#23535) added CPython 3.15.3 and 3.14.11 after the 0.13.14
# release; uv 0.13.14 and older cannot download them ("No download found"),
# 0.13.15 lists them itself. uv
# reads the catalog only when it has to download an interpreter (an installed
# one is found without it) and checks every archive against the SHA-256 the
# catalog lists; the commit id fixes the catalog's content. While it is set,
# uv knows no Python newer than this catalog: drop it (and its users) once the
# uv the hosts run lists the pinned interpreters itself.
PYTHON_CATALOG_URL = (
    "https://raw.githubusercontent.com/astral-sh/uv/"
    "d228b22887770685ad2c1110e4d07105c0e3026a/crates/uv-python-managed/download-metadata.json"
)
PYTHON_CATALOG_ENV = {"UV_PYTHON_DOWNLOADS_JSON_URL": PYTHON_CATALOG_URL}


# Writes a service's ``uv sync`` with extra arguments and extra environment.
SyncCommand = Callable[[Sequence[str], dict[str, str]], str]


def _as_user(user: str, home: PurePosixPath, env: dict[str, str], argv: Sequence[str]) -> str:
    assignments = [f"{key}={value}" for key, value in {"HOME": str(home), **env}.items()]
    return shlex.join(["runuser", "-u", user, "--", "env", *assignments, *argv])


def _gate(when_changed: Sequence[OperationMeta] | None, force: bool = False) -> Callable[[], bool]:
    def run() -> bool:
        if force or when_changed is None:
            return True
        return any(meta.did_change() for meta in when_changed)

    return run


def sync_check(command: SyncCommand) -> str:
    """Read-only probe ``current``/``pending``: the venv matches the lock as deployed (``uv sync --check``)."""

    return uv_sync_state(command(["--no-python-downloads", "--check"], {"PYTHONDONTWRITEBYTECODE": "1"}))


def gated_sync(
    project_dir: PurePosixPath,
    command: SyncCommand,
    *,
    venv: PurePosixPath,
    when_changed: Sequence[OperationMeta] | None,
    force: bool,
) -> OperationMeta:
    """The ``uv sync`` that ``command(extra arguments, extra environment)`` writes, behind the gate of :func:`uv_sync`.

    A sync that failed after it replaced the venv or after the source was
    copied leaves nothing for the next run's triggers to see. So an unforced
    gated sync also asks ``uv sync --check`` whether the venv matches the lock.
    """

    # ``test -x`` follows symlinks, so a venv whose interpreter is gone counts as missing.
    interpreter = shlex.quote(str(venv / "bin" / "python"))
    present = host.get_fact(Command, command=f"test -x {interpreter} && echo present || true") == "present"
    check = sync_check(command)
    name = f"dependencies of {project_dir}"
    ask = present and not force and when_changed is not None
    state = probe(check, name=name) if ask else "pending"
    sync = server.shell(
        name=f"uv sync {project_dir}",
        commands=[command([], {})],
        _if=_gate(when_changed, force=state != "current"),
    )
    if state is None:
        verify_probe(check, name=name, expect="current")
    return sync


def own_venv(venv: PurePosixPath, user: str) -> None:
    """Hand every directory of ``venv`` that another user owns to ``user``, before its ``uv sync``.

    A ``__pycache__`` that root wrote (its Python once ran a module of the
    venv) keeps the service user from replacing a package or the venv: the sync
    then stops with the venv half removed. Planned only when there is such a
    directory. Files keep their owner: the owner of the directory can remove
    them, and one may be a hard link into root's uv cache. The service user can
    rename every directory on the way, so the repair enters the venv first,
    refuses one reached through a symlink, and walks from where it stands.
    """

    path, owner = shlex.quote(str(venv)), shlex.quote(user)
    # An account this deploy still has to create owns nothing yet. The slash looks behind a symlinked venv.
    known = f"if id -u {owner} >/dev/null 2>&1; then find -P {path}/ -type d ! -user {owner} -print -quit"
    if host.get_fact(Command, command=f"test ! -d {path} || {known}; else echo pending; fi"):
        refused = shlex.quote(f"{venv} is reached through a symlink: not repaired")
        enter = f'cd {path} && {{ test "$(pwd -P)" = {path} || {{ echo {refused} >&2; exit 1; }}; }}'
        repair = f"{enter} && find -P . -type d ! -user {owner} -execdir chown -h {owner} -- {{}} +"
        server.shell(name=f"Hand {venv} to {user}", commands=[f"test ! -d {path} || {{ {repair}; }}"])


def uv_sync(
    project_dir: PurePosixPath,
    *,
    user: str,
    home: PurePosixPath,
    venv: PurePosixPath | None = None,
    python: str | None = None,
    args: Sequence[str] = DEFAULT_UV_SYNC_ARGS,
    uv: PurePosixPath = DEFAULT_UV,
    when_changed: Sequence[OperationMeta] | None = None,
    force: bool = False,
) -> OperationMeta:
    """Run ``uv sync`` in ``project_dir`` as ``user``.

    ``venv`` sets ``UV_PROJECT_ENVIRONMENT`` (default: ``<project_dir>/.venv``).
    With ``when_changed`` the sync runs only if one of those operations
    changed, if ``<venv>/bin/python`` is not executable (first deploy, a
    venv removed by hand, or a dangling interpreter symlink), or if ``uv sync
    --check`` finds the venv out of step (an earlier sync failed). Without it, the
    sync runs on every deploy. ``force=True`` runs it regardless (a venv on
    another Python than ``python``: ``services._python_runtime.venv_python_differs``;
    ``uv sync --python`` then replaces the venv). :func:`own_venv` runs first.
    """

    environment = venv or project_dir / ".venv"
    own_venv(environment, user)
    argv = [str(uv), "sync", *args, *(["--python", python] if python is not None else [])]

    def command(extra: Sequence[str], env: dict[str, str]) -> str:
        variables = {"UV_PROJECT_ENVIRONMENT": str(environment), **env}
        return f"cd {shlex.quote(str(project_dir))} && {_as_user(user, home, variables, [*argv, *extra])}"

    return gated_sync(project_dir, command, venv=environment, when_changed=when_changed, force=force)


def django_manage(
    project_dir: PurePosixPath,
    *command: str,
    user: str,
    home: PurePosixPath,
    venv: PurePosixPath,
    env_file: PurePosixPath | None = None,
    when_changed: Sequence[OperationMeta] | None = None,
    name: str | None = None,
) -> OperationMeta:
    """Run ``./manage.py <command>`` in ``project_dir`` as ``user``.

    ``env_file`` (a shell-sourceable ``KEY=value`` file, like the roles'
    ``.env.shell``) is sourced on the target with ``set -a``, so secret values
    never appear on the command line. ``venv``'s ``bin`` is put first on
    ``PATH``. ``when_changed`` gates the run as in :func:`uv_sync`.
    """

    if not command:
        raise ValueError("django_manage needs a management command")
    lines = []
    if env_file is not None:
        lines += ["set -a", f". {shlex.quote(str(env_file))}", "set +a"]
    lines += [
        f'export PATH={shlex.quote(str(venv / "bin"))}:"$PATH"',
        f"export VIRTUAL_ENV={shlex.quote(str(venv))}",
        f"exec {shlex.join(['./manage.py', *command])}",
    ]
    script = "; ".join(lines)
    shell = f"cd {shlex.quote(str(project_dir))} && {_as_user(user, home, {}, ['sh', '-c', script])}"
    return server.shell(
        name=name or f"manage.py {' '.join(command)}",
        commands=[shell],
        _if=_gate(when_changed),
    )
