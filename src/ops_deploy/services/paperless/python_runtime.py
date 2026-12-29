"""Pinned-major Python environment, installed exactly as the release's ``uv.lock`` says."""

from __future__ import annotations

import shlex
from collections.abc import Generator

from pyinfra import state
from pyinfra.api import DeployError, StringCommand, operation

from ops_deploy.helpers.probes import probe

from .config import PaperlessConfig
from .django import stop_units_command
from .operations import as_service

# The one package the environment has besides the lock: the units run gunicorn,
# the release locks another web server. 23 is the first gunicorn that takes the
# unit's --forwarder-headers= (services/_gunicorn); its only dependency,
# packaging, is in the lock.
GUNICORN_VERSION = "23.0.0"
GUNICORN_SHA256 = "ec400d38950de4dfd418cff8328b2c8faed0edb0d517d3394e457c317908ca4d"


def interpreter_probe(cfg: PaperlessConfig) -> str:
    venv = shlex.quote(f"{cfg.site_root}/.venv")
    python = shlex.quote(f"{cfg.site_root}/.venv/bin/python")
    run = as_service(
        cfg,
        shlex.join(
            [f"{cfg.site_root}/.venv/bin/python", "-I", "-B", "-c", "import sys;print('%d.%d' % sys.version_info[:2])"]
        ),
    )
    script = (
        f"if [ -L {venv} ]; then echo unsafe; "
        f"elif [ ! -e {python} ] && [ ! -L {python} ]; then echo missing; "
        f"elif out=$({run} 2>/dev/null); then echo python=$out; else echo broken; fi"
    )
    return shlex.join(["sh", "-c", script])


def interpreter_state(cfg: PaperlessConfig) -> str:
    answer = probe(interpreter_probe(cfg), name="Paperless interpreter state")
    if answer == "python=3.14":
        return "current"
    if answer in {"missing", "broken"}:
        return answer
    if (
        answer is not None
        and answer.startswith("python=")
        and answer.removeprefix("python=").replace(".", "").isdigit()
    ):
        return "wrong-version"
    raise DeployError("Paperless interpreter inspection is unsafe or unknown")


@operation()
def ensure_venv(cfg: PaperlessConfig, deferred: bool = False) -> Generator[StringCommand, None, None]:
    if not (deferred and not state.is_executing) and interpreter_state(cfg) == "current":
        return
    yield StringCommand(
        as_service(
            cfg,
            shlex.join(
                [
                    cfg.uv_binary,
                    "venv",
                    "--clear",
                    "--python",
                    cfg.python_version,
                    f"{cfg.site_root}/.venv",
                ]
            ),
        )
    )


def sync_command(cfg: PaperlessConfig, *extra: str) -> str:
    """The release's locked runtime dependencies; without ``--inexact`` uv removes every other package.

    The release sets ``package = false``: the application itself is not
    installed, every command runs it from the release's ``src`` directory.
    """
    release = f"{cfg.site_root}/paperless-ngx-v{cfg.version}"
    argv = ["env", f"UV_PROJECT_ENVIRONMENT={cfg.site_root}/.venv", cfg.uv_binary, "sync", "--project", release]
    argv += ["--frozen", "--no-dev", "--no-default-groups", "--extra", "postgres"]
    argv += ["--python", cfg.python_version, "--no-python-downloads", *extra]
    return shlex.join(argv)


def packages_probe(cfg: PaperlessConfig) -> str:
    """Read-only: ``current`` when gunicorn is the only package ``uv sync`` would touch, else ``pending``.

    ``uv sync --check`` alone cannot answer this, since gunicorn is not in the lock.
    An output this does not recognise is ``pending``, never ``current``.
    """
    # uv prints one " - name==version", " + ..." or " ~ ..." line per package it would touch.
    expected = shlex.quote(f" - gunicorn=={GUNICORN_VERSION}")
    script = (
        f"plan=$({sync_command(cfg, '--dry-run', '--color', 'never')} 2>&1) || "
        "{ printf '%s\\n' \"$plan\" >&2; exit 1; }; "
        f"if [ \"$(printf '%s\\n' \"$plan\" | grep '^ [-+~] ')\" = {expected} ]; "
        "then echo current; else echo pending; fi"
    )
    return as_service(cfg, script)


def packages_current(cfg: PaperlessConfig) -> bool:
    answer = probe(packages_probe(cfg), name="Paperless locked packages")
    if answer not in {"current", "pending"}:
        raise DeployError("Paperless package inspection failed; refusing unknown package changes")
    return answer == "current"


def install_commands(cfg: PaperlessConfig) -> tuple[str, ...]:
    """Keep the environment, stop the units, install the lock, check it, add gunicorn.

    gunicorn leaves first and comes last, so an environment without it is one
    whose change did not finish: a retry then keeps the copy made before it.
    Nothing that can fail may follow gunicorn.
    """
    python = shlex.quote(f"{cfg.site_root}/.venv/bin/python")
    pip = f"{shlex.quote(cfg.uv_binary)} pip"
    keep = (
        "if [ -x .venv/bin/gunicorn ]; then rm -rf .venv.previous.new && cp -a .venv .venv.previous.new && "
        "rm -rf .venv.previous && mv .venv.previous.new .venv.previous; fi"
    )
    requirement = shlex.quote(f"gunicorn=={GUNICORN_VERSION} --hash=sha256:{GUNICORN_SHA256}")
    gunicorn = f"printf '%s\\n' {requirement} | {pip} install --python {python} --no-deps --require-hashes -r -"
    return (
        as_service(cfg, keep),
        stop_units_command(cfg),
        as_service(cfg, f"{pip} uninstall --python {python} gunicorn"),
        as_service(cfg, sync_command(cfg, *(["--reinstall"] if cfg.force_reinstall else []))),
        as_service(cfg, sync_command(cfg, "--check")),
        as_service(cfg, gunicorn),
    )


@operation()
def install_packages(cfg: PaperlessConfig, deferred: bool = False) -> Generator[StringCommand, None, None]:
    planning_change = deferred and not state.is_executing
    if not planning_change and not cfg.force_reinstall and packages_current(cfg):
        return
    for command in install_commands(cfg):
        yield StringCommand(command)
