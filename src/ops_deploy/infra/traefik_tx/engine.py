"""Fail-closed Traefik binary and ordinary resource transactions on a Linux host. Requests are trusted operator policy.

A port of ops-library's transaction engine (``roles/traefik_deploy/files/traefik_transaction.py``
at 3110a0f1) for all its actions (``inspect``, ``enroll``, ``binary``, ``alias``,
``metrics_bind``, ``acme_storage`` and ``resume``), plus ``rebaseline``, ``routine`` and
``acme_key_type``, which only this engine has. It runs on the host as
root, with the standard library only, under ``/usr/bin/python3`` 3.11 or newer::

    python3 engine.py --request request.json

and prints one JSON object. Exit 0: done (``changed`` says whether anything was written);
1: the transaction failed and was rolled back (``state.phase`` is ``recovery``) or the
rollback did not verify (``degraded``); 2: refused or an error, with ``error``.

``rebaseline`` reconciles route-only drift without a review: when the record is ``clear`` and
the live identity differs from it only in ``dynamic_sha256`` (the ``/etc/traefik/dynamic``
tree that service deploys rewrite), and the baseline probe passes, it writes a new ``clear``
record for the live identity. Any other drift and any other phase stay with a reviewed
``resume``.

It keeps the reference engine's state directory, lock, record schema, request format and
refusal messages, so records written by either engine load unchanged in the other, both
serialize on the same lock, and the controller journal pairs with either one.

``alias``, ``metrics_bind`` and ``acme_storage`` replace only the static configuration with an
operator-reviewed candidate (``candidate_config_base64``) whose delta the engine re-derives
from the live file: the alias header strategy on every entrypoint, the loopback metrics
entrypoint, or the misplaced ACME resolver email/storage (which also copies the populated
store to its new path and requires every stored certificate to be served unchanged
afterwards). ``acme_key_type`` sets the resolver's ``keyType`` to ``EC256`` and replaces the
stored certificates, which Traefik would keep until their next renewal: a second Traefik
on loopback (:func:`shadow_renewal`) renews a copy of the store first against Let's
Encrypt's staging environment, then once for real, while the live Traefik keeps serving the
old certificates; only a complete, verified new store is switched in, with one restart. With
``rehearse_only`` it stops after the staging renewal and changes nothing. ``enroll`` writes
the first ``clear`` record and never overwrites one.

Where ``binary`` (and each static configuration change) keeps its full pre-change archive is
the policy's choice: in the transaction
directory, as the reference engine does, or, with ``rollback_archive`` (``root`` below
``mount``), as ``<root>/<transaction>.tar.gz`` on an external disk. Then the transaction is
refused before anything is written unless ``mount`` is mounted read-write there; nothing
falls back to the root file system. The transaction directory keeps the small rollback
artifact either way (``original``, ``request.json``, ``backup.json``).
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import copy
import fcntl
import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import ssl
import stat
import subprocess
import tarfile
import tempfile
import time
import tomllib
import uuid
import zlib
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

STATE_ROOT = Path("/var/lib/traefik-transactions")
LOCK = Path("/run/lock/traefik-transaction.lock")
# The reference engine's actions; all of them are ported.
ACTIONS = ("inspect", "enroll", "binary", "alias", "metrics_bind", "acme_storage", "resume")
PORTED = ACTIONS
# The actions that replace the static configuration (the reference engine's non-binary branch,
# and ``acme_key_type``).
CONFIG_ACTIONS = ("alias", "metrics_bind", "acme_storage", "acme_key_type")
# Actions only this engine has; the reference engine refuses them as unknown.
# Routine uses the same state/lock and adds a complete file/metadata restore manifest.
OWN = ("rebaseline", "routine", "acme_key_type")
# Per-file digests of the route tree at the last rebaseline, the basis for the next one's file list.
ROUTE_INVENTORY = "route-inventory.json"
# The last real renewal of acme_key_type, written before it starts; outside the prunable transactions.
ISSUANCE = "acme-issuance.json"
PHASES = frozenset({"clear", "pending", "recovery", "degraded"})
# A plain absolute path: no empty or dot-led component (so no "." or ".."), no trailing slash.
PLAIN_PATH = re.compile(r"(/[A-Za-z0-9_+@-][A-Za-z0-9._+@-]*)+")
# Who must own the external archive disk's root and the directories below it.
ARCHIVE_OWNER = 0
# ``acme_key_type``: the second Traefik that renews a copy of the ACME store (shadow_renewal).
ACME_DIRECTORIES = {
    "staging": "https://acme-staging-v02.api.letsencrypt.org/directory",
    "production": "https://acme-v02.api.letsencrypt.org/directory",
}
SHADOW_UNIT = "traefik-acme-shadow.service"
SHADOW_HTTP, SHADOW_TLS = 18080, 18443  # loopback only
SHADOW_MAX = 330  # the unit's hard limit; its end always removes the detour
SHADOW_RENEWAL = 240  # seconds for all renewals of one run
DETOUR = "acme-shadow-detour.yml"  # in the live dynamic directory while a shadow runs


class Refused(RuntimeError):
    """An invariant or acceptance check did not pass."""


def require(ok: object, message: str) -> None:
    if not ok:
        raise Refused(message)


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def canonical(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def run(argv: list[str], timeout: int = 30, input: str | None = None) -> str:
    result = subprocess.run(argv, input=input, capture_output=True, text=True, timeout=timeout, check=False)
    require(result.returncode == 0, f"command failed: {Path(argv[0]).name} (exit {result.returncode})")
    return result.stdout


def atomic(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Replace ``path`` with ``data`` through a synced temporary file in the same directory."""

    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            os.fchmod(stream.fileno(), mode)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def save(path: Path, value: Any) -> None:
    atomic(path, (json.dumps(value, sort_keys=True, indent=2) + "\n").encode())


def trusted_file(path: Path) -> None:
    info = path.lstat()
    require(
        stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_gid == 0 and not info.st_mode & 0o022,
        f"not a root-owned, non-writable regular file: {path}",
    )
    for parent in path.parents:
        info = parent.stat()
        require(info.st_uid == 0 and not info.st_mode & 0o022, f"unsafe parent: {parent}")


def load_state(path: Path) -> dict[str, Any] | None:
    """The host record, or ``None`` before enrollment."""

    if not path.exists():
        require(not path.is_symlink(), "dangling state symlink")
        return None
    trusted_file(path)
    value = json.loads(path.read_text())
    # The reference engine fails with AttributeError on a record that is not an object.
    require(
        isinstance(value, dict) and value.get("schema") == 1 and value.get("phase") in PHASES,
        "invalid recovery state",
    )
    state: dict[str, Any] = value
    return state


def version(path: Path) -> tuple[int, int, int]:
    match = re.search(r"^Version:\s+v?(\d+)\.(\d+)\.(\d+)\s*$", run([str(path), "version"]), re.MULTILINE)
    if match is None:
        raise Refused("unparseable Traefik version")
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


def route_files(root: Path) -> list[tuple[str, str]]:
    """Relative path and SHA256 of every file below ``root``, sorted; symlinks are refused."""

    require(root.is_dir() and not root.is_symlink(), f"expected ordinary directory: {root}")
    items = []
    for path in sorted(root.rglob("*")):
        require(not path.is_symlink(), f"symlink in managed configuration: {path}")
        if path.is_file():
            trusted_file(path)
            items.append((str(path.relative_to(root)), digest(path)))
    return items


def inventory_tree(root: Path) -> str:
    """Digest of every file below ``root`` (relative path and content); symlinks are refused."""

    return canonical(route_files(root))


def validate_arguments(args: list[bytes], binary: Path, config: Path) -> None:
    require(len(args) == 2 and args[0] == os.fsencode(binary), "unsupported effective startup arguments")
    key, separator, value = args[1].partition(b"=")
    require(
        separator == b"=" and key.lower() == b"--configfile" and value == os.fsencode(config),
        "unsupported effective startup arguments",
    )


def main_pid() -> int:
    return int(run(["systemctl", "show", "traefik.service", "-p", "MainPID", "--value"]).strip())


def identity(policy: dict[str, Any]) -> dict[str, Any]:
    """Content identity of the installed and running Traefik; refuses anything unmanaged."""

    binary, config = Path(policy["binary_path"]), Path(policy["config_path"])
    trusted_file(binary)
    trusted_file(config)
    static_config = tomllib.loads(config.read_text())
    providers = static_config.get("providers", {})
    require(
        set(providers) == {"file"}
        and providers["file"].get("directory") == policy["dynamic_path"]
        and not providers["file"].get("filename"),
        "only the approved directory file provider is supported",
    )
    pid = main_pid()
    require(pid > 1, "Traefik is not running")
    proc = Path(f"/proc/{pid}")
    require(os.readlink(proc / "exe") == str(binary), "running executable path differs from managed path")
    args = (proc / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
    validate_arguments(args, binary, config)
    env = (proc / "environ").read_bytes().split(b"\0")
    require(not any(item.startswith(b"TRAEFIK_") for item in env), "Traefik environment overrides are unsupported")
    binary_hash = digest(binary)
    require(digest(proc / "exe") == binary_hash, "running/installed executable hash drift")
    unit = run(["systemctl", "cat", "traefik.service"])
    result = {
        "machine_id": Path("/etc/machine-id").read_text().strip(),
        "binary_path": str(binary),
        "binary_sha256": binary_hash,
        "version": ".".join(map(str, version(binary))),
        "config_path": str(config),
        "config_sha256": digest(config),
        "dynamic_sha256": inventory_tree(Path(policy["dynamic_path"])),
        "unit_sha256": hashlib.sha256(unit.encode()).hexdigest(),
    }
    require(main_pid() == pid, "Traefik restarted during observation")
    return result


def state_for(policy: dict[str, Any], phase: str, live: dict[str, Any], **fields: Any) -> dict[str, Any]:
    return {
        "schema": 1,
        "host": policy["host"],
        "phase": phase,
        "identity": live,
        "revision": str(uuid.uuid4()),
        "updated_at": int(time.time()),
        **fields,
    }


def validate_policy(policy: dict[str, Any]) -> None:
    require(re.fullmatch(r"[a-z][a-z0-9-]{0,62}", policy["host"]), "invalid canonical host")
    for key in ["binary_path", "config_path", "dynamic_path"]:
        path = Path(policy[key])
        require(path.is_absolute() and ".." not in path.parts and str(path) == policy[key], f"invalid {key}")
    require(policy["binary_path"] in ["/usr/bin/traefik", "/usr/local/bin/traefik"], "unsupported binary location")
    require(policy["config_path"] == "/etc/traefik/traefik.toml", "unsupported static config source")
    require(policy["dynamic_path"] == "/etc/traefik/dynamic", "unsupported dynamic provider directory")


def evidence(request: dict[str, Any], live: dict[str, Any]) -> None:
    """Fresh operator evidence tied to the exact live identity."""

    proof = request["evidence"]
    require(proof["baseline"] == live, "reviewed baseline does not match live state")
    age = time.time() - proof["verified_at"]
    require(0 <= age <= 3600, "preflight evidence must be at most one hour old")
    if proof.get("kind") == "ordinary":
        # Automatic observations are not historical manual observer attestations.
        require(request["action"] in {"routine", "rebaseline"}, "ordinary evidence action mismatch")
        for key in ("owner", "review_reference", "recovery_access"):
            require(isinstance(proof.get(key), str) and bool(proof[key].strip()), f"missing evidence: {key}")
        observations = proof.get("observations")
        require(isinstance(observations, dict), "missing automatic observations")
        require(observations.get("identity") == live, "automatic observation identity mismatch")
        probes = observations.get("probes")
        require(isinstance(probes, list) and bool(probes), "missing automatic ingress observations")
        require(
            all(
                isinstance(item, dict)
                and item.get("exit") == 0
                and isinstance(item.get("status"), str)
                and re.fullmatch(r"[1-5][0-9]{2}", item["status"])
                for item in probes
            ),
            "invalid automatic ingress observations",
        )
        return
    # The legacy ``console_recovery`` counts only when ``recovery_access`` is absent.
    recovery = proof.get("recovery_access", proof.get("console_recovery"))
    require(
        isinstance(recovery, str) and bool(recovery.strip()) and "CHANGEME" not in recovery,
        "missing evidence: recovery_access",
    )
    for key in ["owner", "review_reference", "independent_observer", "observer_delivery_test"]:
        require(
            isinstance(proof.get(key), str) and proof[key].strip() and "CHANGEME" not in proof[key],
            f"missing evidence: {key}",
        )
    require(proof.get("observer_watch_active") is True, "independent observer must be watching")


def check_probe(spec: dict[str, Any]) -> None:
    """Run a root-owned probe program whose exact SHA256 the request approves."""

    argv = spec["argv"]
    require(
        isinstance(argv, list) and argv and all(isinstance(arg, str) for arg in argv),
        "invalid probe command",
    )
    path = Path(argv[0])
    require(path.is_absolute(), "probe executable must be absolute")
    trusted_file(path)
    require(digest(path) == spec["sha256"], "probe program identity changed")
    run(argv, timeout=120)


def validate_alias(before: bytes, after: bytes, approved: dict[str, str]) -> None:
    """The candidate is the live config with ``aliasHeadersStrategy = "delete"`` on every entrypoint, nothing else."""

    old, new = tomllib.loads(before.decode()), tomllib.loads(after.decode())
    entries = old.get("entryPoints", {})
    require(entries and set(entries) == set(approved), "alias map must cover every entrypoint")
    expected = copy.deepcopy(old)
    for name, setting in approved.items():
        require(setting == "delete", "only the approved delete strategy is supported")
        require(not str(entries[name]["address"]).endswith("/udp"), "UDP requires a separately reviewed policy")
        http = expected["entryPoints"][name].setdefault("http", {})
        require("underscoreHeadersStrategy" not in http, "legacy underscore strategy needs separate reconciliation")
        http["aliasHeadersStrategy"] = setting
    require(new == expected, "alias candidate changes unrelated configuration")


def validate_metrics_bind(before: bytes, after: bytes, approved: dict[str, str]) -> None:
    """Allow only the loopback metrics entrypoint repair."""

    old, new = tomllib.loads(before.decode()), tomllib.loads(after.decode())
    entries = old.get("entryPoints")
    if not isinstance(entries, dict) or not entries:
        raise Refused("entrypoints are required")
    require("traefik" not in entries, "metrics entrypoint already exists")
    require(set(approved) == set(entries) | {"traefik"}, "metrics binding policy must cover every resulting entrypoint")
    for name, setting in approved.items():
        require(setting == "delete", "only the approved delete strategy is supported")
        if name != "traefik":
            require(
                entries[name].get("http", {}).get("aliasHeadersStrategy") == "delete",
                "existing entrypoint alias policy is incomplete",
            )
    metrics = old.get("metrics")
    if not isinstance(metrics, dict):
        raise Refused("Prometheus metrics must already be enabled")
    prometheus = metrics.get("prometheus")
    if not isinstance(prometheus, dict) or "entryPoint" in prometheus:
        raise Refused("Prometheus must use the implicit entrypoint before repair")
    expected = copy.deepcopy(old)
    expected["entryPoints"]["traefik"] = {"address": "127.0.0.1:8080", "http": {"aliasHeadersStrategy": "delete"}}
    expected["metrics"]["prometheus"]["entryPoint"] = "traefik"
    require(new == expected, "metrics binding candidate changes unrelated static configuration")


def validate_acme_storage(before: bytes, after: bytes, policy: dict[str, Any]) -> None:
    """Accept only the misplaced resolver email/storage repair, without reserializing."""

    require(policy.get("acme_source") == "/acme.json", "unsupported ACME source")
    require(policy.get("acme_target") == "/etc/traefik/acme/acme.json", "unsupported ACME target")
    old, new = tomllib.loads(before.decode()), tomllib.loads(after.decode())
    expected = copy.deepcopy(old)
    misplaced = expected.pop("acme", None)
    require(
        isinstance(misplaced, dict) and set(misplaced) == {"email", "storage"},
        "expected only misplaced email and storage",
    )
    require(isinstance(misplaced["email"], str), "email must be a string")
    if expected.get("letsencrypt") == {}:
        del expected["letsencrypt"]
    resolver = expected["certificatesResolvers"]["letsencrypt"]["acme"]
    require("email" not in resolver and "storage" not in resolver, "resolver already has email or storage")
    resolver.update(email=misplaced["email"], storage=policy["acme_target"])
    require(new == expected, "ACME candidate changes unrelated configuration")


def certificate_set(data: bytes) -> list[tuple[tuple[str, ...], str]]:
    """Public certificate identities only; never serialize account or key material."""

    store = json.loads(data)
    require(set(store) == {"letsencrypt"}, "expected one letsencrypt resolver")
    certificates = store["letsencrypt"]["Certificates"]
    require(isinstance(certificates, list) and certificates, "empty certificate store")
    result = []
    for item in certificates:
        domain = item["domain"]
        names = tuple(sorted({domain["main"], *domain.get("sans", [])}))
        require(all(isinstance(name, str) and name for name in names), "invalid certificate domains")
        pem = base64.b64decode(item["certificate"], validate=True)
        # OpenSSL parses the leaf at the start of Traefik's PEM chain.
        expiry = run(["openssl", "x509", "-noout", "-enddate"], input=pem.decode("ascii")).strip()
        require(expiry.startswith("notAfter="), "missing certificate expiry")
        result.append((names, expiry))
    return sorted(result)


def acme_preflight(policy: dict[str, Any]) -> tuple[bytes, list[tuple[tuple[str, ...], str]]]:
    """The ACME source's bytes and certificate set; the target must be absent, empty or an exact copy."""

    source, target = Path(policy["acme_source"]), Path(policy["acme_target"])
    trusted_file(source)
    require(stat.S_IMODE(source.stat().st_mode) == 0o600, "ACME source must be 0600")
    for parent in (target.parent.parent, target.parent):
        info = parent.lstat()
        require(
            stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
            "unsafe ACME parent directory",
        )
    data = source.read_bytes()
    if target.exists() or target.is_symlink():
        trusted_file(target)
        # An exact copy is what a rolled-back attempt leaves; anything else is foreign.
        require(
            target.stat().st_size == 0 or target.read_bytes() == data,
            "ACME target must be absent, empty or an exact copy of the source",
        )
    return data, certificate_set(data)


def tls_fingerprints(names: list[str], port: int = 443, trusted: bool = False) -> dict[str, str]:
    """Probe every stored hostname directly on local Traefik using SNI.

    ``trusted`` also requires a chain to the system's CAs and a certificate for the name.
    """

    context = ssl.create_default_context() if trusted else ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    if not trusted:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    result = {}
    for name in names:
        with (
            socket.create_connection(("127.0.0.1", port), timeout=10) as connection,
            context.wrap_socket(connection, server_hostname=name) as connection_tls,
        ):
            cert = connection_tls.getpeercert(binary_form=True)
            if not cert:
                raise Refused("missing served certificate")
            result[name] = hashlib.sha256(cert).hexdigest()
    return result


def verify_tls_fingerprints(names: list[str], baseline: dict[str, str]) -> None:
    """Allow bounded resolver startup settling; never accept a different leaf."""

    last: Exception | None = None
    for attempt in range(5):
        try:
            require(tls_fingerprints(names) == baseline, "served certificate fingerprint changed")
            return
        except (OSError, Refused) as exc:
            last = exc
            if attempt < 4:
                time.sleep(2)
    raise Refused("TLS fingerprint verification failed") from last


def validate_acme_key_type(before: bytes, after: bytes, rehearse: bool = False) -> None:
    """The candidate is the live config with the resolver's ``keyType = "EC256"``, nothing else.

    A rehearsal may also run the live config as it is, once that has EC256.
    """

    old, new = tomllib.loads(before.decode()), tomllib.loads(after.decode())
    resolvers = old.get("certificatesResolvers", {})
    require(set(resolvers) == {"letsencrypt"}, "expected one letsencrypt resolver")
    expected = copy.deepcopy(old)
    resolver = expected["certificatesResolvers"]["letsencrypt"].get("acme")
    require(isinstance(resolver, dict), "expected one letsencrypt resolver")
    entry = resolver.get("httpChallenge", {}).get("entryPoint")
    require(
        entry in old.get("entryPoints", {}) and "dnsChallenge" not in resolver and "tlsChallenge" not in resolver,
        "only the HTTP challenge is supported",
    )
    require("caServer" not in resolver, "only the default ACME directory is supported")
    # A long one would renew the new certificates again at the next start, as it does in the shadow.
    require("certificatesDuration" not in resolver, "only the default certificatesDuration is supported")
    require(rehearse or resolver.get("keyType") != "EC256", "the resolver already uses EC256")
    resolver["keyType"] = "EC256"
    require(new == expected, "key type candidate changes unrelated configuration")


def acme_store(policy: dict[str, Any], static: dict[str, Any]) -> Path:
    """The live store: the resolver's, relative to the unit's working directory, and the policy's only one."""

    cwd = run(["systemctl", "show", "traefik.service", "-p", "WorkingDirectory", "--value"]).strip() or "/"
    store = Path(cwd) / str(static["certificatesResolvers"]["letsencrypt"]["acme"].get("storage", "acme.json"))
    require(policy["acme_paths"] == [str(store)], "the resolver's store is not the policy's ACME path")
    require(str(store) in policy["backup_paths"], "source backup is required")
    trusted_file(store)
    require(stat.S_IMODE(store.stat().st_mode) == 0o600, "ACME source must be 0600")
    return store


def leaf_facts(item: dict[str, Any]) -> dict[str, Any]:
    """Public facts of one stored certificate; its key must be the leaf's, on P-256. Keys only pass through stdin."""

    pem = base64.b64decode(item["certificate"], validate=True).decode("ascii")
    public = run(["openssl", "x509", "-noout", "-pubkey"], input=pem)
    require("prime256v1" in run(["openssl", "pkey", "-pubin", "-noout", "-text"], input=public), "not a P-256 key")
    key = base64.b64decode(item["key"], validate=True).decode("ascii")
    require(run(["openssl", "pkey", "-pubout"], input=key) == public, "stored key does not match its certificate")
    names = re.findall(r"DNS:([^,\s]+)", run(["openssl", "x509", "-noout", "-ext", "subjectAltName"], input=pem))
    fields = run(["openssl", "x509", "-noout", "-nameopt", "RFC2253", "-issuer", "-enddate"], input=pem).splitlines()
    leaf = pem[: pem.index("-----END CERTIFICATE-----")] + "-----END CERTIFICATE-----\n"
    return {
        "names": sorted(names),
        "issuer": fields[0].removeprefix("issuer="),
        "not_after": fields[1].removeprefix("notAfter="),
        "sha256": hashlib.sha256(ssl.PEM_cert_to_DER_cert(leaf)).hexdigest(),
    }


def stored_certificates(data: bytes) -> dict[tuple[str, ...], dict[str, Any]]:
    """The letsencrypt resolver's entries by their domains; a domain set must not repeat."""

    entries = json.loads(data)["letsencrypt"]["Certificates"]
    result = {tuple(sorted({e["domain"]["main"], *e["domain"].get("sans", [])})): e for e in entries}
    require(result and len(result) == len(entries), "empty certificate store or repeated domains")
    return result


def shadow_settings(static: dict[str, Any], workdir: Path, ca: str) -> dict[str, Any]:
    """The candidate as the shadow runs it: same resolver, loopback addresses, everything due for renewal.

    ``certificatesDuration`` of a year makes Traefik renew whatever expires within 120 days,
    so its own renewal runs at once; ``delay`` leaves time for the detour to become active.
    """

    resolver = copy.deepcopy(static["certificatesResolvers"]["letsencrypt"]["acme"])
    web = resolver["httpChallenge"]["entryPoint"]
    entries = copy.deepcopy(static["entryPoints"])
    ports = iter(range(SHADOW_TLS, SHADOW_TLS + len(entries)))
    https = [name for name, entry in entries.items() if str(entry["address"]).endswith(":443")]
    require(len(https) == 1 and https[0] != web, "expected one HTTPS entrypoint")
    for name in [web, *https, *sorted(set(entries) - {web, *https})]:
        require("redirections" not in entries[name].get("http", {}), "entrypoint redirections are unsupported")
        entries[name]["address"] = f"127.0.0.1:{SHADOW_HTTP if name == web else next(ports)}"
    resolver.update(caServer=ACME_DIRECTORIES[ca], storage=str(workdir / "acme.json"), certificatesDuration=8760)
    resolver["httpChallenge"]["delay"] = "10s"
    return {
        "global": {"checkNewVersion": False, "sendAnonymousUsage": False},
        "log": {"level": "INFO", "format": "json", "filePath": str(workdir / "traefik.log")},
        "api": {"dashboard": True},
        "ping": {"manualRouting": True},
        "entryPoints": entries,
        "providers": {"file": {"directory": str(workdir / "dynamic"), "watch": False}},
        "certificatesResolvers": {"letsencrypt": {"acme": resolver}},
    }


def refuse_second_issuance() -> None:
    """Refuse a real renewal within a week of the last one started here, whatever became of that.

    A lost answer may have issued certificates that no store shows; a second run must not
    spend another issuance (and Let's Encrypt's weekly limit) on the same names.
    """

    marker = STATE_ROOT / ISSUANCE
    if not os.path.lexists(marker):
        return
    trusted_file(marker)
    started = json.loads(marker.read_text())
    require(
        time.time() - started["started_at"] > 7 * 86400,
        f"transaction {started['transaction']} already ordered real certificates; reconcile it first",
    )


def answers(port: int, path: str) -> bool | None:
    """Whether the shadow answers its marker ``path`` on this local port; ``None`` without any HTTP answer."""

    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status == 200 and response.read(16) == b"OK"
    except (OSError, http.client.HTTPException):
        return None
    finally:
        connection.close()


def wait_for(ready: Callable[[], bool | None], seconds: int, message: str) -> None:
    for _ in range(seconds * 2):
        if ready():
            return
        time.sleep(0.5)
    raise Refused(message)


def shadow_log_failure(workdir: Path) -> str | None:
    """Why the shadow could not renew, as ACME error types only; ``None`` while there is no error."""

    try:
        log = (workdir / "traefik.log").read_text(errors="replace")
    except OSError:
        return None
    if "Error renewing ACME certificate" not in log:
        return None
    kinds = sorted(set(re.findall(r"urn:ietf:params:acme:error:([A-Za-z]+)", log)))
    return ", ".join(kinds) or "see the shadow's log"


def renewed_store(workdir: Path, before: dict[tuple[str, ...], dict[str, Any]]) -> bytes | None:
    """The shadow's store once every certificate in it was replaced; ``None`` until then."""

    failure = shadow_log_failure(workdir)
    require(failure is None, f"ACME renewal failed: {failure}")
    try:
        data = (workdir / "acme.json").read_bytes()
        after = stored_certificates(data)
    except ValueError:  # Traefik is writing it
        return None
    require(set(after) == set(before), "the shadow changed the certificates' domains")
    return data if all(after[names]["certificate"] != before[names]["certificate"] for names in before) else None


def end_detour(detour: Path, port: int, marker: str) -> None:
    """Remove the detour and see the live Traefik answer HTTP itself, while the shadow still runs."""

    detour.unlink(missing_ok=True)
    try:
        wait_for(lambda: answers(port, marker) is False, 10, "the HTTP challenge detour is still active")
    except Refused:
        # The live Traefik missed the removal: a start reads the routes without the detour.
        run(["systemctl", "restart", "traefik.service"], timeout=60)
        wait_for(lambda: answers(port, marker) is False, 10, "the live Traefik does not answer HTTP")


def stop_shadow(policy: dict[str, Any]) -> None:
    """End a detour that is left, then the shadow; safe to repeat, and without either."""

    detour = Path(policy["dynamic_path"]) / DETOUR
    if os.path.lexists(detour):
        detour.unlink()
        time.sleep(4)  # the file provider throttles 2 s; port 80 needs the shadow until then
    subprocess.run(["systemctl", "stop", SHADOW_UNIT], capture_output=True, timeout=60, check=False)


def shadow_renewal(
    policy: dict[str, Any], directory: Path, candidate: bytes, stored: bytes, ca: str
) -> tuple[bytes, dict[str, str], dict[str, Any]]:
    """Renew a copy of the store with a second Traefik: its new store, the leaf it serves per name, a report.

    The installed executable runs the candidate resolver on loopback in its own transient
    unit, on copies of the store and the routes. A catch-all TCP router in the live dynamic
    directory (:data:`DETOUR`) hands port 80 to it meanwhile, so it answers the HTTP
    challenge and the usual redirects; HTTPS stays with the live Traefik throughout. The
    unit's ``ExecStopPost`` removes the detour however it ends. Every new certificate must
    be on P-256, match its key and name exactly the stored domains; for ``production`` the
    shadow must also serve each name with a chain the system trusts.
    """

    static = tomllib.loads(candidate.decode())
    dynamic = Path(policy["dynamic_path"])
    detour = dynamic / DETOUR
    require(not os.path.lexists(detour), "a detour of another run is active")
    before, routes = stored_certificates(stored), inventory_tree(dynamic)
    names = sorted({name for domains in before for name in domains})
    workdir = directory / f"shadow-{ca}"
    workdir.mkdir(mode=0o700)
    settings = shadow_settings(static, workdir, ca)
    for entry in settings["entryPoints"].values():
        with socket.socket() as free:
            free.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            free.bind(("127.0.0.1", int(entry["address"].rpartition(":")[2])))
    web = settings["certificatesResolvers"]["letsencrypt"]["acme"]["httpChallenge"]["entryPoint"]
    port = int(str(static["entryPoints"][web]["address"]).rpartition(":")[2])
    marker = f"/acme-shadow-{uuid.uuid4().hex}"
    shutil.copytree(dynamic, workdir / "dynamic")
    router = {"rule": f"Path(`{marker}`)", "entryPoints": [web], "service": "ping@internal"}
    # JSON is YAML; Traefik reads neither from a .json file.
    save(workdir / "dynamic" / "acme-shadow-marker.yml", {"http": {"routers": {"acme-shadow-marker": router}}})
    atomic(workdir / "acme.json", stored)
    save(workdir / "traefik.yml", settings)
    tcp = {
        "routers": {"acme-shadow": {"entryPoints": [web], "rule": "HostSNI(`*`)", "service": "acme-shadow"}},
        "services": {"acme-shadow": {"loadBalancer": {"servers": [{"address": f"127.0.0.1:{SHADOW_HTTP}"}]}}},
    }
    started = time.time()
    try:
        run(
            [
                "systemd-run",
                f"--unit={SHADOW_UNIT}",
                "--description=Traefik ACME renewal on a copy of the store",
                "--collect",
                "--quiet",
                "--property=Type=exec",
                f"--property=RuntimeMaxSec={SHADOW_MAX}",
                "--property=TimeoutStopSec=15",
                "--property=UMask=0077",
                "--property=ProtectSystem=strict",
                f"--property=ReadWritePaths={workdir}",
                f"--property=WorkingDirectory={workdir}",
                f"--property=ExecStopPost=+/usr/bin/rm -f {detour}",
                "--",
                policy["binary_path"],
                f"--configFile={workdir / 'traefik.yml'}",
            ],
            timeout=60,
        )
        wait_for(lambda: answers(SHADOW_HTTP, marker), 8, "the shadow Traefik did not start")
        atomic(detour, json.dumps({"tcp": tcp}).encode(), 0o644)
        wait_for(lambda: answers(port, marker), 10, "the HTTP challenge detour did not become active")
        found: list[bytes] = []

        def complete() -> bool:
            data = renewed_store(workdir, before)
            if data is not None:
                found.append(data)
            return data is not None

        wait_for(complete, SHADOW_RENEWAL, "ACME renewal did not finish in time")
        issued = found[0]
        facts = {domains: leaf_facts(item) for domains, item in stored_certificates(issued).items()}
        require(
            all(fact["names"] == list(domains) for domains, fact in facts.items()),
            "a new certificate does not name exactly its stored domains",
        )
        leaves = {fact["sha256"] for fact in facts.values()}
        served: dict[str, str] = {}

        def serving() -> bool:
            served.update(tls_fingerprints(names, SHADOW_TLS))
            return set(served.values()) <= leaves

        wait_for(serving, 10, "the shadow does not serve the new certificates")
        if ca == "production":
            require(
                tls_fingerprints(names, SHADOW_TLS, trusted=True) == served, "the new certificates changed while served"
            )
    finally:
        try:
            end_detour(detour, port, marker)
        finally:
            stop_shadow(policy)
    require(inventory_tree(dynamic) == routes, "route tree changed during the shadow renewal")
    if ca != "production":
        shutil.rmtree(workdir)
    report = {"ca": ca, "certificates": list(facts.values()), "seconds": round(time.time() - started)}
    return issued, served, report


def issued_acceptance(probe: dict[str, Any], directory: Path, served: dict[str, str]) -> dict[str, Any]:
    """The acceptance probe with a copy of its baseline that expects the new leaves, everything else unchanged."""

    baseline = Path(probe["argv"][-1])
    trusted_file(baseline)
    config = json.loads(baseline.read_text())
    for item, observation in zip(config["probes"], config["observations"], strict=True):
        if observation.get("tls_sha256") is not None and item["host"] in served:
            observation["tls_sha256"] = served[item["host"]]
    save(directory / "acceptance.json", config)
    return {**probe, "argv": [*probe["argv"][:-1], str(directory / "acceptance.json")]}


def candidate_binary(archive: Path, checksum: str, destination: Path, target: str) -> Path:
    """The release's ``traefik`` executable as ``destination/candidate``, checksum and version checked."""

    require(re.fullmatch(r"[0-9a-f]{64}", checksum), "exact SHA256 is required")
    require(digest(archive) == checksum, "release archive checksum mismatch")
    require(re.fullmatch(r"3\.\d+\.\d+", target), "unsupported release")
    with tarfile.open(archive) as bundle:
        members = [member for member in bundle.getmembers() if member.name == "traefik"]
        require(
            len(members) == 1 and members[0].isfile() and 0 < members[0].size < 512 * 1024 * 1024,
            "archive must contain one bounded regular traefik executable",
        )
        stream = bundle.extractfile(members[0])
        if stream is None:  # a regular member always has a stream
            raise Refused("archive must contain one bounded regular traefik executable")
        output = destination / "candidate"
        atomic(output, stream.read(), 0o755)
    require(version(output) == tuple(map(int, target.split("."))), "candidate version mismatch")
    return output


def plain_path(value: object) -> bool:
    return isinstance(value, str) and PLAIN_PATH.fullmatch(value) is not None


def archive_settings(policy: dict[str, Any]) -> tuple[Path, Path] | None:
    """The external archive ``(root, mount)`` from ``policy["rollback_archive"]``, or ``None``."""

    value = policy.get("rollback_archive")
    if value is None:
        return None
    require(
        isinstance(value, dict)
        and set(value) == {"root", "mount"}
        and plain_path(value["root"])
        and plain_path(value["mount"]),
        "invalid rollback_archive",
    )
    root, mount = PurePosixPath(value["root"]), PurePosixPath(value["mount"])
    require(root != mount and root.is_relative_to(mount), "rollback archive root must be below its mount")
    return Path(root), Path(mount)


def archive_mounted(mount: Path) -> bool:
    """Whether ``findmnt`` reports a read-write file system mounted at ``mount`` itself."""

    argv = ["findmnt", "--mountpoint", str(mount), "--noheadings", "--first-only", "--output", "TARGET,OPTIONS"]
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    fields = result.stdout.split()
    return result.returncode == 0 and len(fields) == 2 and fields[0] == str(mount) and "rw" in fields[1].split(",")


def mount_root(mount: Path, opened: os.stat_result) -> bool:
    """Whether the directory opened as ``opened`` is the root of the file system mounted read-write at ``mount``.

    It must be what ``mount`` names now and sit on another device than its parent: a
    descriptor taken while the disk was not mounted names a directory on ``/``.
    """

    now, parent = os.stat(mount, follow_symlinks=False), os.stat(mount.parent)
    same = (now.st_dev, now.st_ino) == (opened.st_dev, opened.st_ino)
    return same and parent.st_dev != opened.st_dev and archive_mounted(mount)


def archive_dir(policy: dict[str, Any]) -> tuple[int, Path] | None:
    """The external archive directory, opened (descriptor, path); ``None``: the archive stays local.

    The mount point is opened first (no symlink) and must be the root of the read-write
    file system mounted there, root's and writable by nobody else; a refusal here comes
    before anything is created. Each directory below it is then created ``0700`` if
    missing and opened through its parent's descriptor without following a symlink; it
    must be root's, writable by nobody else and on the same file system, and ``root``
    private. The descriptors pin the disk: an unmount after the checks cannot redirect
    the archive to the system disk (a mounted disk with an open descriptor is busy, and a
    lazily detached one still receives it).
    """

    settings = archive_settings(policy)
    if settings is None:
        return None
    root, mount = settings
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        current = os.open(mount, flags)
    except OSError:
        raise Refused("rollback archive mount is not mounted") from None
    try:
        disk = os.fstat(current)
        require(mount_root(mount, disk), "rollback archive mount is not mounted")
        require(disk.st_uid == ARCHIVE_OWNER and not disk.st_mode & 0o022, f"unsafe rollback archive mount: {mount}")
        path = mount
        for part in root.relative_to(mount).parts:
            path = path / part
            try:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, 0o700, dir_fd=current)
                child = os.open(part, flags, dir_fd=current)
            except OSError:
                raise Refused(f"unsafe rollback archive directory: {path}") from None
            os.close(current)
            current = child
            info = os.fstat(current)
            require(
                info.st_uid == ARCHIVE_OWNER and not info.st_mode & 0o022 and info.st_dev == disk.st_dev,
                f"unsafe rollback archive directory: {path}",
            )
        require(not os.fstat(current).st_mode & 0o077, f"rollback archive directory is not private: {root}")
        return current, root
    except BaseException:
        os.close(current)
        raise


def tar_to(stream: BinaryIO, paths: list[str]) -> None:
    """``tar`` of ``paths`` (as the local archive) written to ``stream``."""

    argv = ["tar", "--acls", "--xattrs", "--numeric-owner", "-czf", "-", "--", *paths]
    result = subprocess.run(argv, stdout=stream, stderr=subprocess.PIPE, timeout=120, check=False)
    require(result.returncode == 0, f"command failed: tar (exit {result.returncode})")


def external_backup(opened: tuple[int, Path], name: str, paths: list[str]) -> tuple[Path, str]:
    """The archive as ``name`` in the opened directory (created exclusively, ``0600``): its path and SHA256.

    A failure removes the partial archive again.
    """

    directory, root = opened
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    try:
        try:
            output = os.open(name, flags, 0o600, dir_fd=directory)
        except FileExistsError:
            raise Refused("rollback archive exists already") from None
        try:
            with os.fdopen(output, "w+b") as stream:
                tar_to(stream, paths)
                stream.flush()
                os.fsync(stream.fileno())
                stream.seek(0)
                sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
            os.fsync(directory)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(name, dir_fd=directory)
            raise
    finally:
        os.close(directory)
    return root / name, sha256


def backup(policy: dict[str, Any], directory: Path) -> None:
    """The full pre-change archive of the configured rollback set, which must cover binary, config and unit.

    ``prechange.tar.gz`` in ``directory``, or ``<root>/<transaction>.tar.gz`` with a
    ``rollback_archive`` (see :func:`archive_dir`); ``backup.json`` names it then.
    """

    paths = policy["backup_paths"]
    required = {policy["binary_path"], "/etc/traefik", "/etc/systemd/system/traefik.service"}
    if Path("/etc/letsencrypt").exists():
        required.add("/etc/letsencrypt")
    if Path("/etc/systemd/system/traefik.service.d").exists():
        required.add("/etc/systemd/system/traefik.service.d")
    require(required.issubset(set(paths)), "backup set omits binary, config, unit or external certificates")
    require(set(policy["acme_paths"]).issubset(set(paths)), "backup set omits approved active ACME stores")
    require(all(Path(p).is_absolute() and ".." not in Path(p).parts for p in paths), "invalid backup path")
    # An ACME target that does not exist yet (before its adoption) is the only allowed gap.
    require(all(Path(p).exists() or p == policy.get("acme_target") for p in paths), "required backup path absent")
    paths = [p for p in paths if Path(p).exists()]
    opened = archive_dir(policy)
    if opened is not None:
        archive, sha256 = external_backup(opened, f"{directory.name}.tar.gz", paths)
        save(directory / "backup.json", {"paths": paths, "sha256": sha256, "archive": str(archive)})
        return
    archive = directory / "prechange.tar.gz"
    run(["tar", "--acls", "--xattrs", "--numeric-owner", "-czf", str(archive), "--", *paths], timeout=120)
    save(directory / "backup.json", {"paths": paths, "sha256": digest(archive)})


def restart_verify(
    policy: dict[str, Any], expected: dict[str, Any], probe: dict[str, Any], cleanup: dict[str, Any]
) -> dict[str, Any]:
    """Restart, wait for ``expected`` to run, then probe; cleanup runs even when the probe fails."""

    run(["systemctl", "restart", "traefik.service"], timeout=60)
    last: Exception | None = None
    for _ in range(15):
        try:
            live = identity(policy)
            require(live == expected, "post-start identity differs from expected state")
            break
        except (Refused, OSError, ValueError, subprocess.SubprocessError) as exc:
            last = exc
            time.sleep(1)
    else:
        raise Refused("post-start identity verification failed") from last
    try:
        check_probe(probe)
    finally:
        check_probe(cleanup)
    require(identity(policy) == expected, "identity changed during acceptance probe")
    return live


def resume(
    request: dict[str, Any], policy: dict[str, Any], state: dict[str, Any], live: dict[str, Any], state_path: Path
) -> dict[str, Any]:
    """Reviewed reconciliation: a new clear record for the live identity once the baseline probe passes."""

    require(
        state["phase"] in ["clear", "recovery", "degraded", "pending"],
        "resume requires an explicit recovery record",
    )
    require(request.get("recovery_review_reference"), "reviewed recovery reference required")
    check_probe(request["baseline_probe"])
    resumed = state_for(
        policy,
        "clear",
        live,
        owner=request["evidence"]["owner"],
        resumed_from=state["revision"],
        recovery_review_reference=request["recovery_review_reference"],
    )
    save(state_path, resumed)
    return {"changed": True, "state": resumed}


def recorded_route_files(dynamic_sha256: str) -> list[tuple[str, str]] | None:
    """The route files the last rebaseline saw, if they are exactly the tree ``dynamic_sha256`` names."""

    path = STATE_ROOT / ROUTE_INVENTORY
    try:
        if not path.exists():
            return None
        trusted_file(path)
        value = json.loads(path.read_text())
    except (OSError, ValueError, Refused):
        return None
    files = value.get("files") if isinstance(value, dict) else None
    if not isinstance(files, list) or not all(
        isinstance(item, list) and len(item) == 2 and all(isinstance(part, str) for part in item) for item in files
    ):
        return None
    if canonical(files) != dynamic_sha256:
        return None
    return [(name, sha) for name, sha in files]


def prechange_archive(directory: Path) -> Path | None:
    """The transaction's full pre-change archive: local, or external as ``backup.json`` names it."""

    local = directory / "prechange.tar.gz"
    if os.path.lexists(local):
        return local
    record = directory / "backup.json"
    if not os.path.lexists(record):
        return None
    trusted_file(record)
    value = json.loads(record.read_text())
    named = value.get("archive") if isinstance(value, dict) else None
    if not plain_path(named) or PurePosixPath(str(named)).name != f"{directory.name}.tar.gz":
        return None
    return Path(str(named))


def archived_route_files(record: dict[str, Any], dynamic: str) -> list[tuple[str, str]] | None:
    """The route files in the record's transaction ``prechange.tar.gz``, if they are its exact tree.

    A ``clear`` record from ``binary`` names its transaction directory, whose archive holds
    ``/etc/traefik`` as it was when that record's identity was taken: ``prechange.tar.gz``
    there, or the external archive its ``backup.json`` names.
    """

    transaction = record.get("transaction")
    if not isinstance(transaction, str):
        return None
    directory = Path(transaction)
    uuid_name = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    if str(directory.parent) != str(STATE_ROOT) or not re.fullmatch(uuid_name, directory.name):
        return None
    prefix = dynamic.lstrip("/") + "/"
    files: dict[str, str] = {}
    try:
        archive = prechange_archive(directory)
        if archive is None:
            return None
        trusted_file(archive)
        with tarfile.open(archive, "r:gz") as bundle:
            for member in bundle:
                if member.isfile() and member.name.startswith(prefix):
                    stream = bundle.extractfile(member)
                    if stream is None:
                        return None
                    content = hashlib.sha256()
                    while chunk := stream.read(1 << 20):
                        content.update(chunk)
                    files[member.name[len(prefix) :]] = content.hexdigest()
    except (OSError, EOFError, ValueError, tarfile.TarError, zlib.error, Refused):
        return None
    # In ``route_files`` order: by path components, as ``sorted`` orders paths ("a/b" before "a.yml").
    items = sorted(files.items(), key=lambda item: PurePosixPath(item[0]))
    return items if canonical(items) == record["identity"]["dynamic_sha256"] else None


def rebaseline(
    request: dict[str, Any], policy: dict[str, Any], state: dict[str, Any], live: dict[str, Any], state_path: Path
) -> dict[str, Any]:
    """Route-only reconciliation: a new clear record when only the dynamic tree differs and the baseline passes."""

    require(state["phase"] == "clear", "rebaseline requires a clear record; anything else needs a reviewed resume")
    recorded = state["identity"]
    require(isinstance(recorded, dict) and isinstance(recorded.get("dynamic_sha256"), str), "invalid recovery state")
    drift = sorted(
        key for key in set(recorded) | set(live) if key != "dynamic_sha256" and recorded.get(key) != live.get(key)
    )
    require(not drift, f"rebaseline reconciles route drift only; also differs: {', '.join(drift)}")
    require(recorded.get("dynamic_sha256") != live["dynamic_sha256"], "no route drift to rebaseline")
    check_probe(request["baseline_probe"])
    files = route_files(Path(policy["dynamic_path"]))
    require(canonical(files) == live["dynamic_sha256"], "route tree changed during rebaseline")
    require(identity(policy) == live, "identity changed during rebaseline probe")
    basis, before = "route_inventory", recorded_route_files(recorded["dynamic_sha256"])
    if before is None:
        basis, before = "prechange_archive", archived_route_files(state, policy["dynamic_path"])
    if before is None:
        basis = "unavailable"
    changed: dict[str, list[str]] | None = None
    if before is not None:
        old, new = dict(before), dict(files)
        changed = {
            "added": sorted(new.keys() - old.keys()),
            "modified": sorted(name for name in old.keys() & new.keys() if old[name] != new[name]),
            "removed": sorted(old.keys() - new.keys()),
        }
    metadata = request.get("metadata", {})
    require(isinstance(metadata, dict) and set(metadata) <= {"probe_config"}, "invalid rebaseline metadata")
    if "probe_config" in metadata:
        config = metadata["probe_config"]
        require(isinstance(config, dict) and config.get("dynamic") == dict(files), "rebaseline probe tree mismatch")
        trusted_file(PROBE_CONFIG)
    # Inventory and captured probe precede clear; interrupted publication cannot look paired/clear.
    save(STATE_ROOT / ROUTE_INVENTORY, {"dynamic_sha256": live["dynamic_sha256"], "files": files})
    if "probe_config" in metadata:
        save(PROBE_CONFIG, metadata["probe_config"])
    rebaselined = state_for(
        policy,
        "clear",
        live,
        owner=request["evidence"]["owner"],
        rebaselined_from=state["revision"],
        rebaseline={
            "previous_dynamic_sha256": recorded["dynamic_sha256"],
            "dynamic_sha256": live["dynamic_sha256"],
            "changed_files": changed,
            "changed_files_basis": basis,
            "review_reference": request["evidence"]["review_reference"],
        },
    )
    save(state_path, rebaselined)
    return {"changed": True, "state": rebaselined}


def replace_binary(
    request: dict[str, Any], policy: dict[str, Any], state: dict[str, Any], live: dict[str, Any], state_path: Path
) -> dict[str, Any]:
    """Replace only the executable; roll back to the original on any failure."""

    require(state["phase"] == "clear" and state["identity"] == live, "active recovery or unreviewed baseline drift")
    # An external archive disk that is not mounted refuses the transaction before anything is written.
    settings = archive_settings(policy)
    require(settings is None or archive_mounted(settings[1]), "rollback archive mount is not mounted")
    check_probe(request["baseline_probe"])
    compatibility = request["compatibility"]
    require(
        compatibility["baseline"] == live and compatibility["architecture"] == os.uname().machine,
        "isolated preflight must match baseline and native architecture",
    )
    require(
        compatibility.get("passed") is True
        and compatibility.get("baseline_pair_passed") is True
        and compatibility.get("report_reference"),
        "isolated preflight proof required",
    )
    directory = STATE_ROOT / str(uuid.uuid4())
    directory.mkdir(mode=0o700)
    save(directory / "request.json", request)
    expected = dict(live)
    target = request["release"]["version"]
    require(
        tuple(map(int, target.split("."))) >= tuple(map(int, live["version"].split("."))),
        "ordinary downgrade refused",
    )
    candidate = candidate_binary(Path(request["archive_path"]), request["release"]["sha256"], directory, target)
    expected["binary_sha256"], expected["version"] = digest(candidate), target
    require(
        compatibility["candidate_binary_sha256"] == expected["binary_sha256"], "candidate differs from isolated test"
    )
    require(
        compatibility["candidate_config_sha256"] == live["config_sha256"],
        "binary-only operation must preserve static config",
    )
    destination = Path(policy["binary_path"])
    if expected == live:
        try:
            check_probe(request["acceptance_probe"])
        finally:
            check_probe(request["cleanup_probe"])
        require(identity(policy) == live, "identity changed during no-op verification")
        return {"changed": False, "state": state}
    backup(policy, directory)
    original = directory / "original"
    shutil.copy2(destination, original)
    mode = stat.S_IMODE(destination.stat().st_mode)
    require(identity(policy) == live, "baseline changed during preparation")
    pending = state_for(
        policy,
        "pending",
        live,
        owner=request["evidence"]["owner"],
        operation="binary",
        transaction=str(directory),
        intended_identity=expected,
        previous_revision=state["revision"],
    )
    save(state_path, pending)
    replaced = False
    try:
        replaced = True
        atomic(destination, candidate.read_bytes(), mode)
        accepted = restart_verify(policy, expected, request["acceptance_probe"], request["cleanup_probe"])
        complete = state_for(policy, "clear", accepted, owner=request["evidence"]["owner"], transaction=str(directory))
        save(state_path, complete)
        return {"changed": True, "state": complete}
    except BaseException as failure:
        # Interrupted operations are recovered too; the journal stays active for review.
        recovery = state_for(
            policy,
            "recovery",
            live,
            owner=request["evidence"]["owner"],
            transaction=str(directory),
            reason=type(failure).__name__,
            review_due=int(time.time()) + 3600,
        )
        try:
            cleanup_failure: BaseException | None = None
            try:
                check_probe(request["cleanup_probe"])
            except BaseException as exc:
                cleanup_failure = exc
            if replaced:
                atomic(destination, original.read_bytes(), mode)
                restart_verify(policy, live, request["baseline_probe"], request["cleanup_probe"])
            if cleanup_failure is not None:
                raise cleanup_failure
            recovery["identity"] = identity(policy)
        except BaseException as restore_failure:
            # Any interrupted or unverified recovery is degraded.
            recovery["phase"] = "degraded"
            recovery["recovery_error"] = type(restore_failure).__name__
        save(state_path, recovery)
        return {"changed": replaced, "failed": True, "state": recovery}


def enroll(
    request: dict[str, Any],
    policy: dict[str, Any],
    state: dict[str, Any] | None,
    live: dict[str, Any],
    state_path: Path,
) -> dict[str, Any]:
    """The first clear record for the live identity; never overwrites any record."""

    require(state is None, "enrollment cannot overwrite any existing recovery record")
    enrolled = state_for(policy, "clear", live, owner=request["evidence"]["owner"])
    save(state_path, enrolled)
    return {"changed": True, "state": enrolled}


def config_candidate(request: dict[str, Any], policy: dict[str, Any], action: str, before: bytes) -> bytes:
    """The reviewed static configuration candidate, its delta from ``before`` checked for ``action``."""

    after = base64.b64decode(request["candidate_config_base64"], validate=True)
    if action == "alias":
        validate_alias(before, after, policy["alias_policy"])
    elif action == "acme_storage":
        validate_acme_storage(before, after, policy)
    elif action == "acme_key_type":
        validate_acme_key_type(before, after, request.get("rehearse_only") is True)
    else:
        validate_metrics_bind(before, after, policy["alias_policy"])
    return after


def replace_config(
    request: dict[str, Any],
    policy: dict[str, Any],
    state: dict[str, Any],
    live: dict[str, Any],
    state_path: Path,
    action: str,
) -> dict[str, Any]:
    """Replace only the static configuration (:data:`CONFIG_ACTIONS`); roll back on failure.

    The reference engine's non-binary branch, step for step; ``acme_key_type`` also switches
    the ACME store to the one its shadow renewed, and back on failure.
    """

    require(state["phase"] == "clear" and state["identity"] == live, "active recovery or unreviewed baseline drift")
    # As for binary: an external archive disk that is not mounted refuses before anything is written.
    settings = archive_settings(policy)
    require(settings is None or archive_mounted(settings[1]), "rollback archive mount is not mounted")
    check_probe(request["baseline_probe"])
    compatibility = request["compatibility"]
    require(
        compatibility["baseline"] == live and compatibility["architecture"] == os.uname().machine,
        "isolated preflight must match baseline and native architecture",
    )
    require(
        compatibility.get("passed") is True
        and compatibility.get("baseline_pair_passed") is True
        and compatibility.get("report_reference"),
        "isolated preflight proof required",
    )
    directory = STATE_ROOT / str(uuid.uuid4())
    directory.mkdir(mode=0o700)
    save(directory / "request.json", request)
    old_config = Path(policy["config_path"]).read_bytes()
    expected = dict(live)
    require(
        tuple(map(int, live["version"].split("."))) >= (3, 7, 12),
        "alias policy requires a compatible running and installed binary",
    )
    require(
        live["binary_sha256"] == request["approved_binary_sha256"], "alias operation requires approved executable hash"
    )
    after = config_candidate(request, policy, action, old_config)
    candidate = directory / "candidate.toml"
    atomic(candidate, after)
    expected["config_sha256"] = digest(candidate)
    require(
        compatibility["candidate_binary_sha256"] == live["binary_sha256"]
        and compatibility["candidate_config_sha256"] == expected["config_sha256"],
        "alias candidate differs from isolated test",
    )
    destination = Path(policy["config_path"])
    if action == "acme_key_type":
        require(type(request.get("rehearse_only", False)) is bool, "rehearse_only must be true or false")
        if not request.get("rehearse_only"):
            refuse_second_issuance()
        store = acme_store(policy, tomllib.loads(after.decode()))
        stored = store.read_bytes()
        _, _, rehearsal = shadow_renewal(policy, directory, after, stored, "staging")
        require(identity(policy) == live, "identity changed during the rehearsal")
        if request.get("rehearse_only") is True:
            return {"changed": False, "state": state, "rehearsal": rehearsal}
    if expected == live:
        try:
            check_probe(request["acceptance_probe"])
        finally:
            check_probe(request["cleanup_probe"])
        require(identity(policy) == live, "identity changed during no-op verification")
        return {"changed": False, "state": state}
    names: list[str] = []
    fingerprints: dict[str, str] = {}
    if action == "acme_storage":
        require(
            policy["acme_source"] in policy["acme_paths"] and policy["acme_source"] in policy["backup_paths"],
            "source backup is required",
        )
        source_bytes, certificates = acme_preflight(policy)
        source_hash = hashlib.sha256(source_bytes).hexdigest()
        names = sorted({name for domains, _ in certificates for name in domains})
        fingerprints = tls_fingerprints(names)
        save(
            directory / "acme-baseline.json",
            {"source_sha256": source_hash, "certificates": certificates, "tls_fingerprints": fingerprints},
        )
    report: dict[str, Any] = {}
    acceptance = request["acceptance_probe"]
    if action == "acme_key_type":
        names = sorted({name for domains in stored_certificates(stored) for name in domains})
        fingerprints = tls_fingerprints(names)
        require(store.read_bytes() == stored, "ACME store changed during the rehearsal")
        save(directory / "acme-baseline.json", {"tls_fingerprints": fingerprints, "store": str(store)})
        atomic(directory / "acme-original.json", stored)
        save(STATE_ROOT / ISSUANCE, {"started_at": int(time.time()), "transaction": directory.name})
        issued, served, issuance = shadow_renewal(policy, directory, after, stored, "production")
        atomic(directory / "acme-issued.json", issued)
        shutil.rmtree(directory / "shadow-production")
        acceptance = issued_acceptance(acceptance, directory, served)
        report = {"rehearsal": rehearsal, "issuance": issuance}
    backup(policy, directory)
    original = directory / "original"
    shutil.copy2(destination, original)
    mode = stat.S_IMODE(destination.stat().st_mode)
    require(identity(policy) == live, "baseline changed during preparation")
    pending = state_for(
        policy,
        "pending",
        live,
        owner=request["evidence"]["owner"],
        operation=action,
        transaction=str(directory),
        intended_identity=expected,
        previous_revision=state["revision"],
    )
    save(state_path, pending)
    replaced = False
    try:
        if action == "acme_storage":
            # Recheck after backup and baseline capture, before any live write.
            latest, _ = acme_preflight(policy)
            require(hashlib.sha256(latest).hexdigest() == source_hash, "ACME source changed before copy")
            target = Path(policy["acme_target"])
            if target.exists():
                atomic(directory / "acme-target.orig", target.read_bytes())
            target.parent.chmod(0o700)
            atomic(target, source_bytes, 0o600)
            require(digest(target) == source_hash, "ACME copy hash mismatch")
        if action == "acme_key_type":
            require(store.read_bytes() == stored, "ACME store changed before the switch")
        replaced = True
        if action == "acme_key_type":
            atomic(store, issued)
        atomic(destination, candidate.read_bytes(), mode)
        accepted = restart_verify(policy, expected, acceptance, request["cleanup_probe"])
        if action == "acme_key_type":
            verify_tls_fingerprints(names, served)
            require(tls_fingerprints(names, trusted=True) == served, "served certificate fingerprint changed")
        if action == "acme_storage":
            require(digest(Path(policy["acme_source"])) == source_hash, "ACME source changed since copy")
            require(
                certificate_set(Path(policy["acme_target"]).read_bytes()) == certificates,
                "ACME certificate set changed",
            )
            verify_tls_fingerprints(names, fingerprints)
        complete = state_for(policy, "clear", accepted, owner=request["evidence"]["owner"], transaction=str(directory))
        save(state_path, complete)
        return {"changed": True, "state": complete, **report}
    except BaseException as failure:
        # Interrupted operations are recovered too; the journal stays active for review.
        recovery = state_for(
            policy,
            "recovery",
            live,
            owner=request["evidence"]["owner"],
            transaction=str(directory),
            reason=type(failure).__name__,
            review_due=int(time.time()) + 3600,
        )
        try:
            cleanup_failure: BaseException | None = None
            try:
                check_probe(request["cleanup_probe"])
            except BaseException as exc:
                cleanup_failure = exc
            if replaced:
                if action == "acme_key_type":
                    atomic(store, stored)
                atomic(destination, original.read_bytes(), mode)
                restart_verify(policy, live, request["baseline_probe"], request["cleanup_probe"])
                if action in ("acme_storage", "acme_key_type"):
                    verify_tls_fingerprints(names, fingerprints)
            if cleanup_failure is not None:
                raise cleanup_failure
            recovery["identity"] = identity(policy)
        except BaseException as restore_failure:
            # Any interrupted or unverified recovery is degraded.
            recovery["phase"] = "degraded"
            recovery["recovery_error"] = type(restore_failure).__name__
        save(state_path, recovery)
        return {"changed": replaced, "failed": True, "state": recovery}


# Routine transactions extend the same journal, lock and detached recovery protocol.
UNIT_PATH = Path("/etc/systemd/system/traefik.service")
PROBE_CONFIG = Path("/var/lib/traefik-update-probes/checks.json")


def routine_paths(policy: dict[str, Any]) -> dict[str, Path]:
    return {
        "binary": Path(policy["binary_path"]),
        "static": Path(policy["config_path"]),
        "unit": UNIT_PATH,
        "certificates": Path(policy["dynamic_path"]) / "certificates.yml",
        "probe_config": PROBE_CONFIG,
        "route_inventory": STATE_ROOT / ROUTE_INVENTORY,
    }


def routine_files(request: dict[str, Any], policy: dict[str, Any]) -> dict[str, bytes | None]:
    """Decode only declared owned text resources; absence is explicit for certificates."""

    supplied = request.get("files", {})
    require(isinstance(supplied, dict) and set(supplied) <= {"static", "unit", "certificates"}, "invalid routine files")
    result: dict[str, bytes | None] = {}
    for name, value in supplied.items():
        require(isinstance(value, str) or (name == "certificates" and value is None), "invalid routine content")
        result[name] = value.encode() if isinstance(value, str) else None
    if "static" in supplied:
        before = tomllib.loads(Path(policy["config_path"]).read_text())
        after = tomllib.loads(supplied["static"])
        require(after.get("providers") == before.get("providers"), "routine cannot change provider ownership")
        require(
            after.get("certificatesResolvers") == before.get("certificatesResolvers"),
            "routine cannot change ACME resolver/account/storage",
        )
    return result


def snapshot_file(path: Path) -> dict[str, Any]:
    if not os.path.lexists(path):
        trusted_file_parent(path)
        return {"exists": False}
    trusted_file(path)
    info = path.stat()
    return {
        "exists": True,
        "sha256": digest(path),
        "mode": stat.S_IMODE(info.st_mode),
        "uid": info.st_uid,
        "gid": info.st_gid,
    }


def trusted_file_parent(path: Path) -> None:
    for parent in path.parents:
        info = parent.lstat()
        require(
            stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022, f"unsafe parent: {parent}"
        )


def manifest_snapshot(directory: Path, policy: dict[str, Any], values: dict[str, bytes | None]) -> dict[str, Any]:
    paths = routine_paths(policy)
    require(set(values) <= set(paths), "unknown routine resource")
    entries = {}
    for name, content in values.items():
        path = paths[name]
        old = snapshot_file(path)
        if old["exists"]:
            atomic(directory / f"original-{name}", path.read_bytes())
        entries[name] = {
            "path": str(path),
            "original": old,
            "candidate_sha256": hashlib.sha256(content).hexdigest() if content is not None else None,
        }
    manifest = {"schema": 1, "policy": policy, "entries": entries}
    save(directory / "manifest.json", manifest)
    return manifest


def restore_manifest(policy: dict[str, Any], directory: Path, expected_digest: str) -> None:
    """Shared synchronous/OnFailure restoration; validate every original before any write."""

    path = directory / "manifest.json"
    trusted_file(path)
    require(digest(path) == expected_digest, "restore manifest changed")
    manifest = json.loads(path.read_text())
    require(manifest.get("schema") == 1 and manifest.get("policy") == policy, "restore manifest policy mismatch")
    entries, paths = manifest["entries"], routine_paths(policy)
    require(isinstance(entries, dict) and bool(entries) and set(entries) <= set(paths), "invalid restore resources")
    for name, entry in entries.items():
        require(entry["path"] == str(paths[name]), "restore destination mismatch")
        trusted_file_parent(paths[name])
        if os.path.lexists(paths[name]):
            trusted_file(paths[name])
        old = entry["original"]
        if old["exists"]:
            original = directory / f"original-{name}"
            trusted_file(original)
            require(digest(original) == old["sha256"] and old["uid"] == old["gid"] == 0, "restore original changed")
    # Restore the watched file first, metadata after the core resources.
    for name in ("certificates", "binary", "static", "unit", "probe_config", "route_inventory"):
        if name not in entries:
            continue
        old, target = entries[name]["original"], paths[name]
        if old["exists"]:
            atomic(target, (directory / f"original-{name}").read_bytes(), old["mode"])
        elif os.path.lexists(target):
            target.unlink()
            fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    if "unit" in entries:
        run(["systemctl", "daemon-reload"])


def routine_expected(policy: dict[str, Any], live: dict[str, Any], values: dict[str, bytes | None]) -> dict[str, Any]:
    expected = dict(live)
    if "static" in values:
        expected["config_sha256"] = hashlib.sha256(values["static"] or b"").hexdigest()
    if "unit" in values:
        current = run(["systemctl", "cat", "traefik.service"])
        prefix = f"# {UNIT_PATH}\n"
        require(current == prefix + UNIT_PATH.read_text(), "unit drop-ins or noncanonical unit source unsupported")
        expected["unit_sha256"] = hashlib.sha256(prefix.encode() + (values["unit"] or b"")).hexdigest()
    files = dict(route_files(Path(policy["dynamic_path"])))
    if "certificates" in values:
        content = values["certificates"]
        if content is None:
            files.pop("certificates.yml", None)
        else:
            files["certificates.yml"] = hashlib.sha256(content).hexdigest()
    expected["dynamic_sha256"] = canonical(sorted(files.items(), key=lambda item: PurePosixPath(item[0])))
    return expected


def replace_routine(
    request: dict[str, Any], policy: dict[str, Any], state: dict[str, Any], live: dict[str, Any], state_path: Path
) -> dict[str, Any]:
    """One full owned-file change through the existing transaction protocol."""

    require(state["phase"] == "clear" and state["identity"] == live, "active recovery or baseline drift")
    values = routine_files(request, policy)
    expected = routine_expected(policy, live, values)
    compatibility = request["compatibility"]
    require(
        compatibility.get("baseline") == live and compatibility.get("architecture") == os.uname().machine,
        "routine proof baseline mismatch",
    )
    require(
        compatibility.get("passed") is True and compatibility.get("baseline_pair_passed") is True,
        "routine isolated proof required",
    )
    require(
        compatibility.get("routine_files")
        == {k: hashlib.sha256(v).hexdigest() if v is not None else None for k, v in values.items()},
        "routine proof files mismatch",
    )
    if "certificates" in values:
        require(compatibility.get("mixed_pairs_passed") is True, "watched-file mixed proof required")
    release = request.get("release")
    if release is not None:
        require(
            tuple(map(int, release["version"].split("."))) >= tuple(map(int, live["version"].split("."))),
            "ordinary downgrade refused",
        )
    check_probe(request["baseline_probe"])
    settings = archive_settings(policy)
    require(settings is None or archive_mounted(settings[1]), "rollback archive mount is not mounted")
    directory = STATE_ROOT / str(uuid.uuid4())
    directory.mkdir(mode=0o700)
    save(directory / "request.json", request)
    if release is not None:
        candidate = candidate_binary(Path(request["archive_path"]), release["sha256"], directory, release["version"])
        values["binary"] = candidate.read_bytes()
        expected.update(binary_sha256=digest(candidate), version=release["version"])
    require(compatibility.get("candidate_binary_sha256") == expected["binary_sha256"], "routine binary proof mismatch")
    require(compatibility.get("candidate_config_sha256") == expected["config_sha256"], "routine config proof mismatch")
    require(
        compatibility.get("candidate_dynamic_sha256") == expected["dynamic_sha256"], "routine dynamic proof mismatch"
    )
    require(compatibility.get("candidate_unit_sha256") == expected["unit_sha256"], "routine unit proof mismatch")
    require(expected != live, "routine unchanged; admission must bypass staging")
    backup(policy, directory)
    metadata = request.get("metadata", {})
    require(isinstance(metadata, dict) and set(metadata) <= {"probe_config", "route_inventory"}, "invalid metadata")
    if "probe_config" in metadata:
        config = metadata["probe_config"]
        require(isinstance(config, dict) and isinstance(config.get("dynamic"), dict), "invalid candidate probe tree")
        require(
            canonical(sorted(config["dynamic"].items(), key=lambda item: PurePosixPath(item[0])))
            == expected["dynamic_sha256"],
            "candidate probe tree mismatch",
        )
    if "route_inventory" in metadata:
        inventory = metadata["route_inventory"]
        require(
            isinstance(inventory, dict)
            and inventory.get("dynamic_sha256") == expected["dynamic_sha256"]
            and canonical(inventory.get("files")) == expected["dynamic_sha256"],
            "candidate route inventory mismatch",
        )
    for name, value in metadata.items():
        require(isinstance(value, dict), "invalid metadata content")
        values[name] = (json.dumps(value, sort_keys=True, indent=2) + "\n").encode()
    manifest_snapshot(directory, policy, values)
    manifest_digest = digest(directory / "manifest.json")
    require(identity(policy) == live, "baseline changed during routine preparation")
    pending = state_for(
        policy,
        "pending",
        live,
        owner=request["evidence"]["owner"],
        operation="routine",
        transaction=str(directory),
        intended_identity=expected,
        previous_revision=state["revision"],
        manifest_sha256=manifest_digest,
    )
    save(state_path, pending)
    paths = routine_paths(policy)
    try:
        for name in ("binary", "static", "unit", "certificates"):
            if name not in values:
                continue
            data = values[name]
            if data is None:
                paths[name].unlink(missing_ok=True)
            else:
                atomic(paths[name], data, 0o755 if name == "binary" else 0o644)
        if "unit" in values:
            run(["systemctl", "daemon-reload"])
        accepted = restart_verify(policy, expected, request["acceptance_probe"], request["cleanup_probe"])
        for name in ("probe_config", "route_inventory"):
            if name in values:
                atomic(paths[name], values[name] or b"")
        complete = state_for(policy, "clear", accepted, owner=request["evidence"]["owner"], transaction=str(directory))
        save(state_path, complete)
        return {"changed": True, "state": complete}
    except BaseException as failure:
        recovery = state_for(
            policy,
            "recovery",
            live,
            owner=request["evidence"]["owner"],
            transaction=str(directory),
            manifest_sha256=manifest_digest,
            reason=type(failure).__name__,
            review_due=int(time.time()) + 3600,
        )
        try:
            restore_manifest(policy, directory, manifest_digest)
            restart_verify(policy, live, request["baseline_probe"], request["cleanup_probe"])
        except BaseException as restore_failure:
            recovery.update(phase="degraded", recovery_error=type(restore_failure).__name__)
        save(state_path, recovery)
        return {"changed": True, "failed": True, "state": recovery}


def execute(request: dict[str, Any]) -> dict[str, Any]:
    policy, action = request["policy"], request["action"]
    validate_policy(policy)
    require(action in ACTIONS or action in OWN, "unknown action")
    state_path = STATE_ROOT / "state.json"
    if action == "inspect":
        return {"identity": identity(policy), "state": load_state(state_path)}
    require(os.geteuid() == 0, "root is required")
    STATE_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(
        not STATE_ROOT.is_symlink()
        and STATE_ROOT.stat().st_uid == 0
        and stat.S_IMODE(STATE_ROOT.stat().st_mode) == 0o700,
        "unsafe state directory",
    )
    with LOCK.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = load_state(state_path)
        live = identity(policy)
        evidence(request, live)
        supplied = request.get("controller_state")
        require(state == supplied, "controller and host recovery records disagree")
        if action == "enroll":
            return enroll(request, policy, state, live, state_path)
        if state is None or state["host"] != policy["host"]:
            raise Refused("missing or wrong host enrollment")
        if action in CONFIG_ACTIONS:
            return replace_config(request, policy, state, live, state_path, action)
        if action == "resume":
            return resume(request, policy, state, live, state_path)
        if action == "rebaseline":
            return rebaseline(request, policy, state, live, state_path)
        if action == "routine":
            return replace_routine(request, policy, state, live, state_path)
        return replace_binary(request, policy, state, live, state_path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Guarded Traefik transaction (every reference action, rebaseline, routine)."
    )
    parser.add_argument("--request", type=Path, required=True)
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        request = json.loads(args.request.read_text())
        result = execute(request)
        print(json.dumps(result, sort_keys=True))
        return 1 if result.get("failed") else 0
    except (Refused, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print(json.dumps({"failed": True, "error": str(exc)}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
