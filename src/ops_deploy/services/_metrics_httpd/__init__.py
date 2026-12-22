"""metrics-httpd: the HTTP server of one endpoint unit, checked, pinned and verified.

Shared by every deploy with a metrics endpoint. The endpoints ported to the
Rust ``metrics-httpd`` run it directly (:class:`HttpdReleaseFields`; their
Python scripts are retired, ``rust/metrics-httpd/PLAN.md`` 10.6). Deploys with
a Python server of their own (``os_lifecycle``, ``nfs_tls_status``,
``static_site``) choose with ``httpd_impl`` (:class:`HttpdSwitchFields`).

The unit file names the server itself: for Rust its ``ExecStart=`` is
:func:`exec_start`, the versioned binary and the argv. The drop-in
``metrics-httpd-impl.conf`` that selected Rust before the retirement is only
removed.

:func:`select`, called before the unit file is written, so that a refused
release or configuration leaves the unit as it was:

- with a release version set (``python`` may install one ahead of a switch):
  ``helpers.rust_release`` installs it under ``/opt/metrics-httpd/<version>/``,
  and ``<binary> <argv> --check-config`` runs through ``systemd-run`` as the
  unit's user and group with the unit's sandbox. For ``rust`` a failure stops
  the deploy before anything is switched; for ``python`` it only warns (an
  ignored error), as does an input only the Rust path uses;
- the former drop-in is removed: after the check for ``rust``, first for
  ``python``, so a switch back never waits on a download or a check.

:func:`verify` (after the restart): the unit runs the selected implementation
and answers an unauthenticated ``GET`` as expected (``files/verify_host.py``);
only then the retired Python script is deleted, the unit's pin moves
(``rust``: the version; ``python``: removed, its version kept as the rollback
pin) and old versions are pruned, keeping every pin, the selected binary, the
one the unit named before this run and the executable it ran while planning.

The argv, sandbox and probe-coverage rules (``rules.py``) came from
ops-library's ``plugins/filter/metrics_httpd.py``; ops-deploy owns them now.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, model_validator
from pyinfra import host, logger
from pyinfra.api import DeployError
from pyinfra.api.operation import OperationMeta
from pyinfra.facts.files import File, FileContents
from pyinfra.operations import files, server

from ops_deploy.helpers.checks import mark_read_only
from ops_deploy.helpers.probes import probe, stdin_arguments
from ops_deploy.helpers.rust_release import HOST_PYTHON, Install, install_release, pin_release, prune_releases
from ops_deploy.services._metrics_httpd import rules

NAME = "metrics-httpd"
INSTALL_ROOT = f"/opt/{NAME}"
# The drop-in that selected Rust before the Python servers were retired; only removed now.
DROPIN = "metrics-httpd-impl.conf"
SYSTEMD_DIR = "/etc/systemd/system"
KEEP_VERSIONS = 3
# The role's verify: up to about 30 s for the process, then for the answer.
VERIFY_RETRIES = 15
VERIFY_DELAY = 2
VERIFY_SCRIPT = (Path(__file__).parent / "files" / "verify_host.py").read_text()
# ops-library plugins/filter/rust_release.py: the grammar of a version, a
# sha256 and a pin consumer (tests compare them with the vendored copy).
VERSION_RE = re.compile(r"^(0|[1-9][0-9]*)[.](0|[1-9][0-9]*)[.](0|[1-9][0-9]*)(-[0-9A-Za-z-]+([.][0-9A-Za-z-]+)*)?$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
CONSUMER_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
# The probe expectations of the role's verify (metrics_httpd_switch_probe_expect).
Expect = Literal["unauthorized", "logyard-health", "static"]
Impl = Literal["python", "rust"]


def _release_problem(version: str, sha256: str) -> str:
    """What keeps ``version`` and ``sha256`` from naming a release ("" when they do)."""

    if not VERSION_RE.fullmatch(version):
        return "needs httpd_rust_version, a release version such as 0.1.0"
    if not SHA256_RE.fullmatch(sha256):
        return "needs httpd_rust_sha256, the 64-hex sha256 of the release archive"
    return ""


class HttpdReleaseFields(BaseModel):
    """The metrics-httpd release a deploy's endpoint runs: the fleet pin
    ``metrics_httpd_rust_version`` and ``metrics_httpd_rust_sha256``.

    A malformed pin is refused here, a missing one by the deploy before any
    operation (a disabled endpoint needs none).
    """

    model_config = ConfigDict(extra="forbid", frozen=True, validate_default=True, hide_input_in_errors=True)

    httpd_rust_version: str = ""
    httpd_rust_sha256: str = ""

    @model_validator(mode="after")
    def _a_set_release_is_complete(self) -> HttpdReleaseFields:
        if self.httpd_rust_version or self.httpd_rust_sha256:
            problem = _release_problem(self.httpd_rust_version, self.httpd_rust_sha256)
            if problem:
                raise ValueError(f"metrics-httpd {problem}")
        return self


class HttpdSwitchFields(BaseModel):
    """The choice of a deploy that still has its own Python server.

    ``httpd_rust_version`` and ``httpd_rust_sha256`` are the fleet pin
    ``metrics_httpd_rust_version`` and ``metrics_httpd_rust_sha256``. ``rust``
    needs both; ``python`` with a version installs and checks the release
    without switching (empty: nothing is installed), and a malformed version
    or sha256 only warns there, so it never blocks the switch back.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, validate_default=True, hide_input_in_errors=True)

    httpd_impl: Impl = "python"
    httpd_rust_version: str = ""
    httpd_rust_sha256: str = ""

    @model_validator(mode="after")
    def _rust_needs_a_release(self) -> HttpdSwitchFields:
        if self.httpd_impl == "rust":
            problem = _release_problem(self.httpd_rust_version, self.httpd_rust_sha256)
            if problem:
                raise ValueError(f"httpd_impl rust {problem}")
        return self


HttpdFields = HttpdReleaseFields | HttpdSwitchFields


def implementation(cfg: HttpdFields) -> Impl:
    return cfg.httpd_impl if isinstance(cfg, HttpdSwitchFields) else "rust"


@dataclass(frozen=True)
class Endpoint:
    """One endpoint unit: its metrics-httpd command line, sandbox and probe."""

    service_name: str
    # The metrics-httpd command line after the binary (PLAN.md 7.3).
    argv: tuple[str, ...]
    # The unit's User= and Group=: --check-config runs as them.
    user: str
    group: str
    # systemd-run --property values mirroring the rest of the unit's sandbox.
    sandbox: tuple[str, ...]
    probe_bind: str
    probe_port: int
    probe_path: str
    probe_expect: Expect = "unauthorized"
    probe_realm: str = ""
    # Whole seconds the probe waits for an answer.
    probe_timeout: int = 5
    # The unit's IPAddressAllow= values; ("any",): no IP filter.
    ip_address_allow: tuple[str, ...] = ("any",)
    # With impl python the live process's command line holds this path.
    python_script: str = ""
    # The Python server Rust replaced: deleted once the unit runs Rust.
    retired_script: str = ""

    @property
    def unit_path(self) -> str:
        return f"{SYSTEMD_DIR}/{self.service_name}.service"

    @property
    def dropin_dir(self) -> str:
        return f"{SYSTEMD_DIR}/{self.service_name}.service.d"

    @property
    def dropin_path(self) -> str:
        return f"{self.dropin_dir}/{DROPIN}"


@dataclass(frozen=True)
class Selection:
    """What :func:`select` planned for one unit; :func:`verify` takes it from there."""

    endpoint: Endpoint
    impl: Impl
    # The release this deploy installs or validates ("" when none or malformed).
    version: str
    # The former drop-in's removal: a change reloads and restarts the unit.
    dropin: OperationMeta
    install: Install | None
    # The binary the unit named before this run, and the executable the unit ran while planning.
    before_binary: str
    live_executable: str
    live_state_unknown: bool

    @property
    def binary(self) -> str:
        return f"{INSTALL_ROOT}/{self.version}/{NAME}" if self.version else ""


def exec_start(cfg: HttpdFields, argv: tuple[str, ...]) -> str:
    """The unit's ``ExecStart=`` value for the pinned release: the versioned binary and ``argv``.

    Words with a space, ``'`` or ``;`` are double-quoted; :func:`select`
    refuses what systemd would still interpret inside the quotes.
    """

    problem = _release_problem(cfg.httpd_rust_version, cfg.httpd_rust_sha256)
    if problem:
        raise DeployError(f"metrics-httpd {problem}")
    words = [f'"{word}"' if re.search(r"[ ';]", word) else word for word in argv]
    return " ".join([f"{INSTALL_ROOT}/{cfg.httpd_rust_version}/{NAME}", *words])


def problems(endpoint: Endpoint) -> list[str]:
    """What would make the Rust path refuse ``endpoint`` (the role's select checks)."""

    found = rules.metrics_httpd_argv_problems(list(endpoint.argv))
    found += rules.metrics_httpd_sandbox_problems(list(endpoint.sandbox))
    found += [] if endpoint.user else ["validate_user must be the unit's User="]
    found += [] if endpoint.group else ["validate_group must be the unit's Group="]
    return found


def named_binary(lines: list[str] | None) -> str:
    """The metrics-httpd binary the last ``ExecStart=`` of a unit file or drop-in names, else ""."""

    found = re.findall(r"(?m)^ExecStart=(\S+)", "\n".join(lines or ()))
    return found[-1] if found and found[-1].startswith(f"{INSTALL_ROOT}/") else ""


def unit_differs(endpoint: Endpoint, text: str) -> bool:
    """Whether the host's unit file is not ``text`` yet (for ``select``'s ``check_when``)."""

    return bool(host.get_fact(FileContents, path=endpoint.unit_path) != text.splitlines())


def live_command(unit: str) -> str:
    """Probe printing the executable of the unit's main process (nothing when none runs).

    It fails when the executable of a running main process cannot be read
    (also when the process went away in between), so the prune treats the
    live state as unknown instead of as "nothing runs".
    """

    show = shlex.join(["systemctl", "show", "--property=MainPID", "--value", unit])
    return f'pid=$({show}) || exit 1; case "$pid" in ""|*[!0-9]*|0) exit 0 ;; esac; readlink "/proc/$pid/exe"'


def check_config_command(endpoint: Endpoint, binary: str) -> str:
    """``systemd-run`` of ``<binary> <argv> --check-config`` as the unit's user in the unit's sandbox."""

    argv = [
        "systemd-run",
        *("--wait", "--pipe", "--collect", "--quiet"),
        f"--property=User={endpoint.user}",
        f"--property=Group={endpoint.group}",
        *(f"--property={value}" for value in endpoint.sandbox),
        binary,
        *endpoint.argv,
        "--check-config",
    ]
    return shlex.join(argv)


def _release(cfg: HttpdFields, unit: str) -> str:
    """The version to install, "" when none is pinned or (impl python) the pin is malformed."""

    version = cfg.httpd_rust_version
    problem = _release_problem(version, cfg.httpd_rust_sha256)
    if not problem:
        return version
    if implementation(cfg) == "rust":
        raise DeployError(f"metrics-httpd: {unit} {problem}; nothing switched")
    if not version:
        return ""
    logger.warning(
        f"{host.print_prefix}{unit} stays on Python, but its metrics-httpd release pin is not a version "
        "with a 64-hex sha256; nothing is installed or checked. Fix it before switching to Rust."
    )
    return ""


def _remove_dropin(endpoint: Endpoint, present: bool) -> OperationMeta:
    """Remove the former drop-in, and its directory when nothing else is in it."""

    removed = files.file(
        name=f"Remove the former {DROPIN} of {endpoint.service_name}", path=endpoint.dropin_path, present=False
    )
    if present:
        server.shell(
            name=f"Remove {endpoint.dropin_dir} if it is empty",
            commands=[shlex.join(["rmdir", "--ignore-fail-on-non-empty", endpoint.dropin_dir])],
        )
    return removed


def select(
    endpoint: Endpoint,
    cfg: HttpdFields,
    *,
    check: bool = True,
    check_when: Callable[[], bool] | None = None,
    transient_check_is_mutation: bool = False,
) -> Selection:
    """Install and check the release for ``endpoint``'s unit; call it before the unit file is written.

    ``check=False`` skips ``--check-config``: for a first deploy whose
    credentials file does not exist yet (nothing runs that could break).
    """

    unit, impl = endpoint.service_name, implementation(cfg)
    if not CONSUMER_RE.fullmatch(unit):
        raise DeployError(f"metrics-httpd: {unit!r} is not usable as a pin consumer (lower-case, digits, - and _)")
    version = _release(cfg, unit)
    found = problems(endpoint)
    if found and impl == "rust":
        raise DeployError(f"metrics-httpd: impl rust for {unit} refused, nothing switched: {'; '.join(found)}")
    if found:
        logger.warning(
            f"{host.print_prefix}{unit} stays on Python, but a switch to Rust would be refused: "
            f"{'; '.join(found)}. --check-config is skipped."
        )

    has_dropin = bool(host.get_fact(File, path=endpoint.dropin_path))
    dropin_lines = host.get_fact(FileContents, path=endpoint.dropin_path) if has_dropin else None
    unit_lines = host.get_fact(FileContents, path=endpoint.unit_path)
    before = named_binary(dropin_lines) or named_binary(unit_lines)
    live = probe(live_command(unit), name=f"the executable {unit} runs")
    dropin: OperationMeta | None = None
    if impl == "python":
        dropin = _remove_dropin(endpoint, has_dropin)

    install = None
    if version:
        install = install_release(
            NAME, version, sha256=cfg.httpd_rust_sha256, validate_user=endpoint.user, fail_hard=impl == "rust"
        )
    if install is not None and not found and check:
        checked = install
        switch_needed = impl == "rust" and (
            has_dropin
            or f"ExecStart={exec_start(cfg, endpoint.argv)}" not in (unit_lines or ())
            or (live or "").strip() != install.binary
        )

        def needs_check() -> bool:
            if checked.failed():
                return False
            # A newly installed/repaired binary or an actual Rust switch always
            # validates, even if a caller's already-executed input operations did
            # not change. A read-only release validation is not an installation.
            return (
                check_when is None
                or (not checked.validated and checked.op.did_change())
                or switch_needed
                or check_when()
            )

        # Binds nothing, sends nothing, prints no hash or password.
        operation = server.shell(
            name=f"Check the {NAME} {version} configuration of {unit}",
            commands=[check_config_command(endpoint, install.binary)],
            _if=needs_check,
            _ignore_errors=impl == "python",
        )
        if not transient_check_is_mutation:
            mark_read_only(operation)
    if dropin is None:
        dropin = _remove_dropin(endpoint, has_dropin)
    return Selection(
        endpoint=endpoint,
        impl=impl,
        version=version,
        dropin=dropin,
        install=install,
        before_binary=before,
        live_executable=(live or "").strip(),
        live_state_unknown=live is None,
    )


def verify_command(selection: Selection) -> str:
    """The host script's command line: what to expect from the unit and its endpoint."""

    endpoint = selection.endpoint
    argv = [HOST_PYTHON, "-I", "-", "--unit", endpoint.service_name, "--impl", selection.impl]
    argv += ["--binary", selection.binary] if selection.impl == "rust" else ["--python-script", endpoint.python_script]
    if rules.metrics_httpd_probe_covered(endpoint.probe_bind, list(endpoint.ip_address_allow)):
        argv += [
            *("--host", rules.metrics_httpd_probe_address(endpoint.probe_bind)),
            *("--port", str(endpoint.probe_port), "--path", endpoint.probe_path),
            *("--expect", endpoint.probe_expect, "--timeout", str(endpoint.probe_timeout)),
        ]
        argv += ["--realm", endpoint.probe_realm] if endpoint.probe_expect == "unauthorized" else []
    else:
        argv.append("--no-probe")
    argv += ["--retries", str(VERIFY_RETRIES), "--delay", str(VERIFY_DELAY)]
    return shlex.join(argv)


def _probe_skipped(endpoint: Endpoint) -> str:
    if rules.metrics_httpd_probe_covered(endpoint.probe_bind, ["any"]):
        allowed = ", ".join(endpoint.ip_address_allow)
        return (
            f"its IPAddressAllow= ({allowed}) does not cover {endpoint.probe_bind}, "
            "the source address of a probe from this host"
        )
    return f"its bind address {endpoint.probe_bind} is not an IP address, so the address to probe is unknown"


def verify(selection: Selection) -> None:
    """Prove the unit runs the selected implementation and answers; then retire, pin and prune.

    Call it after the unit's reload and restart. A failed check stops the
    deploy before the Python script goes, a pin moves or anything is pruned.
    """

    endpoint, impl = selection.endpoint, selection.impl
    unit = endpoint.service_name
    if not rules.metrics_httpd_probe_covered(endpoint.probe_bind, list(endpoint.ip_address_allow)):
        logger.info(f"{host.print_prefix}Skipping the HTTP probe of {unit}: {_probe_skipped(endpoint)}.")
    label = "Rust" if impl == "rust" else "Python"
    mark_read_only(
        server.shell(
            name=f"Check {unit} runs the {label} HTTP server and answers",
            commands=[verify_command(selection)],
            **stdin_arguments(VERIFY_SCRIPT),
        )
    )
    if impl == "rust" and endpoint.retired_script:
        files.file(
            name=f"Remove the retired Python server {endpoint.retired_script}",
            path=endpoint.retired_script,
            present=False,
        )
    # The unit runs the selected implementation: move its pin (the version it
    # ran before stays as the rollback pin).
    pin_release(NAME, unit, selection.version if impl == "rust" else None)
    protect = [selection.binary if impl == "rust" else "", selection.before_binary, selection.live_executable]
    prune_releases(
        NAME,
        keep_versions=KEEP_VERSIONS,
        protect=list(dict.fromkeys(entry for entry in protect if entry)),
        live_state_unknown=selection.live_state_unknown,
        after=[step for step in (selection.install, selection.dropin) if step is not None],
    )


__all__ = [
    "DROPIN",
    "INSTALL_ROOT",
    "NAME",
    "Endpoint",
    "HttpdReleaseFields",
    "HttpdSwitchFields",
    "Selection",
    "check_config_command",
    "exec_start",
    "select",
    "unit_differs",
    "verify",
    "verify_command",
]
