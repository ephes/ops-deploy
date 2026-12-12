#!/usr/bin/env python3
"""NFS-over-TLS status report (ops-deploy ``services.nfs_tls_status``), Python stdlib only.

``nfs_tls_status.py --config FILE --out FILE [--mountinfo FILE] [--proc DIR]`` reads its
configuration (JSON: ``units``, ``mounts``, ``certificates``, each entry with
its ``id``, plus ``warn_days`` and ``state_group``) and writes one JSON report
atomically (temporary file and rename, ``<owner>:<state_group> 0640``):

- ``units.<id>``: ``systemctl show`` of the unit; ``ok`` when ``ActiveState``
  is ``active``;
- ``mounts.<id>``: the topmost mount at ``where`` in the mount table (default
  ``/proc/1/mountinfo``: the host's view, not the sandboxed one of this
  process); ``ok`` when it is mounted with the expected file system type and
  source, carries every required option (mount and superblock options) and,
  with a ``unit``, that unit is active;
- ``certificates.<id>``: ``openssl x509 -noout -dates`` of the first
  certificate in the file; ``days_left`` are whole days, rounded down
  (negative once expired); validity must have begun and enough whole days must remain;
- ``tlshd_trust`` (only with a ``tlshd_trust`` config entry, else ``null``):
  the CA bundle as the running ``tlshd`` sees it, read through
  ``/proc/<MainPID>/root`` (its mount namespace); ``ok`` when its directory is
  ``trust_dir`` itself (same device and inode: the directory bind is in place)
  and the bundle matches a nonempty, readable private CA bundle byte for byte. A ``ca-certificates`` update once left tlshd with
  the public bundle while the mount still looked fine.

Every entry keeps its unit or path, carries ``problems`` (empty when ``ok``)
and is checked on its own: a missing unit, mount or file, or a failing tool,
is ``ok: false``, never a crash. The exit status is non-zero only when the
configuration cannot be read or the report cannot be written.
"""

from __future__ import annotations

import argparse
import base64
import grp
import json
import math
import os
import re
import ssl
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any

TIMEOUT = 20
SCHEMA = 1
# mountinfo escapes space, tab, newline and backslash as a backslash and three octal digits
# (written without a backslash pair, which fish would read differently in a quoted -c source).
_ESCAPE = re.compile(re.escape(chr(92)) + "([0-7]{3})")


def run(argv: list[str]) -> tuple[int, str, str]:
    """Exit status, stdout and the first line of stderr of ``argv`` (127 when it cannot run)."""

    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=TIMEOUT, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        return 127, "", str(error)[:200]
    lines = done.stderr.strip().splitlines()
    return done.returncode, done.stdout, (lines[0][:200] if lines else "")


def unit_status(unit: str) -> dict[str, Any]:
    code, out, err = run(["systemctl", "show", "--property=LoadState,ActiveState,SubState", unit])
    values = {key: value for key, _, value in (line.partition("=") for line in out.splitlines())}
    entry: dict[str, Any] = {
        "unit": unit,
        "load_state": values.get("LoadState"),
        "active_state": values.get("ActiveState"),
        "sub_state": values.get("SubState"),
    }
    problems = []
    if code != 0:
        problems.append(f"systemctl show failed: {err or code}")
    elif entry["active_state"] != "active":
        problems.append(f"{entry['active_state'] or 'unknown'} (load state {entry['load_state'] or 'unknown'})")
    return {**entry, "ok": not problems, "problems": problems}


def _unescape(text: str) -> str:
    return _ESCAPE.sub(lambda match: chr(int(match.group(1), 8)), text)


def parse_mountinfo(text: str) -> list[dict[str, Any]]:
    """The mounts of a ``mountinfo`` table with their IDs, parents and combined mount and superblock options."""

    mounts = []
    for line in text.splitlines():
        fields = line.split(" ")
        if "-" not in fields[6:]:
            continue
        sep = fields.index("-", 6)
        if len(fields) < sep + 3:
            continue
        options = fields[5].split(",") + (fields[sep + 3].split(",") if len(fields) > sep + 3 else [])
        mounts.append(
            {
                "id": fields[0],
                "parent": fields[1],
                "where": _unescape(fields[4]),
                "fstype": fields[sep + 1],
                "source": _unescape(fields[sep + 2]),
                "options": list(dict.fromkeys(option for option in options if option)),
            }
        )
    return mounts


def visible_mount(where: str, mounts: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, str]:
    """Follow the mount visible at each component and through stacks at the same path."""

    path = PurePosixPath(where)
    prefixes = [str(prefix) for prefix in reversed(path.parents)] + [where]
    levels: dict[str, list[dict[str, Any]]] = {prefix: [] for prefix in prefixes}
    for mount in mounts:
        if mount["where"] in levels:
            levels[mount["where"]].append(mount)
    if not levels[where]:
        return None, "not mounted"

    ids = {mount["id"] for mount in mounts}
    roots = [mount for mount in levels["/"] if mount["parent"] not in ids or mount["id"] == mount["parent"]]
    if len(roots) != 1:
        return None, "ambiguous mount hierarchy at /"
    current = roots[0]
    ancestors: set[str] = set()
    for prefix, rows in levels.items():
        by_id = {row["id"]: row for row in rows}
        if len(by_id) != len(rows) or ancestors.intersection(by_id):
            return None, f"ambiguous mount hierarchy at {prefix}"
        # Every stack must attach to a mount on this path, even a covered one.
        attached = ancestors.copy()
        if prefix == "/":
            attached.add(current["id"])
        for row in rows:
            chain: set[str] = set()
            parent = row["id"]
            while parent not in attached:
                if parent in chain or parent not in by_id:
                    return None, f"ambiguous mount hierarchy at {prefix}"
                chain.add(parent)
                parent = by_id[parent]["parent"]
            attached.update(chain)
        ancestors = attached
        if prefix == "/":  # lookups start at PID 1's root itself, beneath anything mounted over it later
            continue
        while children := [row for row in rows if row["parent"] == current["id"] and row is not current]:
            if len(children) != 1:
                return None, f"ambiguous mount hierarchy at {prefix}"
            current = children[0]
    if current["where"] != where:
        return None, "mount hidden by an overmounted ancestor"
    return current, ""


def mount_status(spec: dict[str, Any], mounts: list[dict[str, Any]] | None, table_error: str) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "where": spec["where"],
        "expected_fstype": spec["fstype"],
        "expected_source": spec["source"],
        "required_options": spec["required_options"],
        "present": False,
        "fstype": None,
        "source": None,
        "options": [],
        "missing_options": [],
        "unit": spec.get("unit"),
        "unit_active_state": None,
    }
    problems = []
    top = None
    if mounts is None:
        problems.append(f"cannot read the mount table: {table_error}")
    else:
        top, problem = visible_mount(spec["where"], mounts)
        if problem:
            problems.append(problem)
    if top is not None:
        missing = [option for option in spec["required_options"] if option not in top["options"]]
        entry.update(present=True, fstype=top["fstype"], source=top["source"], options=top["options"])
        entry["missing_options"] = missing
        if top["fstype"] != spec["fstype"]:
            problems.append(f"file system type {top['fstype']}, expected {spec['fstype']}")
        if top["source"] != spec["source"]:
            problems.append(f"source {top['source']}, expected {spec['source']}")
        if missing:
            problems.append(f"missing options: {','.join(missing)}")
    if spec.get("unit"):
        unit = unit_status(spec["unit"])
        entry["unit_active_state"] = unit["active_state"]
        problems += [f"{spec['unit']}: {problem}" for problem in unit["problems"]]
    return {**entry, "ok": not problems, "problems": problems}


def certificate_status(path: str, warn_days: int, now: float) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "path": path,
        "not_before": None,
        "not_before_epoch": None,
        "not_after": None,
        "not_after_epoch": None,
        "days_left": None,
    }
    problems = []
    if not os.path.isfile(path):
        problems.append("missing")
    else:
        code, out, err = run(["openssl", "x509", "-noout", "-dates", "-in", path])
        if code:
            problems.append(f"openssl could not read certificate dates: {err or code}")
        else:
            dates = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
            for key, field in (("notBefore", "not_before"), ("notAfter", "not_after")):
                try:
                    date = datetime.strptime(dates[key], "%b %d %H:%M:%S %Y GMT").replace(tzinfo=timezone.utc)
                except (KeyError, ValueError):
                    problems.append(f"cannot read {key}")
                    continue
                entry[field] = date.isoformat()
                entry[field + "_epoch"] = int(date.timestamp())
            start, end = entry["not_before_epoch"], entry["not_after_epoch"]
            if start is not None and now < start:
                problems.append("not yet valid")
            if end is not None:
                days = math.floor((end - now) / 86400)
                entry["days_left"] = days
                if days <= 0:
                    problems.append("expired" if end <= now else "expires within a day")
                elif days < warn_days:
                    problems.append(f"expires in {days} days (warning below {warn_days})")
    return {**entry, "ok": not problems, "problems": problems}


def _single_der_certificate(der: bytes) -> bool:
    """OpenSSL can stop after one certificate. Require its DER SEQUENCE to span the payload."""

    if len(der) < 2 or der[0] != 0x30:
        return False
    length = der[1]
    if length < 128:
        return len(der) == 2 + length
    size = length - 128
    return 0 < size < len(der) - 2 and int.from_bytes(der[2 : 2 + size], "big") == len(der) - 2 - size


# GnuTLS (tlshd) starts a certificate at either prefix, without the closing dashes.
_PEM_BEGIN = re.compile(rb"-----BEGIN (X509 )?CERTIFICATE")


def _check_bundle(data: bytes) -> tuple[int, str]:
    """Count readable PEM certificates, stopping at the first malformed entry.

    Blocks are found the way GnuTLS (tlshd) finds them: a block starts at every
    ``-----BEGIN CERTIFICATE`` anywhere in the data, also inside a comment or a
    truncated header; its payload runs from the next ``-----`` to the next
    ``-----END ``. Text outside the blocks is ignored. GnuTLS may skip a legacy
    ``X509 CERTIFICATE`` block, so the bundle may not contain one.
    """

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    count = 0
    invalid = "contains invalid PEM certificate data"
    for match in _PEM_BEGIN.finditer(data):
        if match.group(1):
            return count, "contains a legacy X509 CERTIFICATE header"
        start = data.find(b"-----", match.end())
        end = data.find(b"-----END ", start + 5) if start != -1 else -1
        if end == -1:
            return count, invalid
        try:
            der = base64.b64decode(b"".join(data[start + 5 : end].split()), validate=True)
            if not _single_der_certificate(der):
                return count, invalid
            context.load_verify_locations(cadata=der)
        except (ssl.SSLError, ValueError):
            return count, invalid
        count += 1
    return count, "" if count else "contains no certificates"


def tlshd_trust_status(spec: dict[str, Any], proc: str) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "unit": spec["unit"],
        "ca_path": spec["ca_path"],
        "bundle": spec["bundle"],
        "trust_dir": spec["trust_dir"],
        "pid": None,
        "dir_bound": None,
        "bundle_certificates": None,
    }
    problems = []
    code, out, err = run(["systemctl", "show", "--property=MainPID", "--value", spec["unit"]])
    pid = out.strip()
    if code != 0:
        problems.append(f"systemctl show failed: {err or code}")
    elif not pid.isdigit() or int(pid) <= 0:
        problems.append(f"{spec['unit']} has no main process")
    else:
        entry["pid"] = int(pid)
        try:
            with open(spec["ca_path"], "rb") as handle:
                expected = handle.read()
        except OSError as error:
            problems.append(f"cannot read the CA file: {type(error).__name__}")
            expected = None
        else:
            expected_count, expected_problem = _check_bundle(expected)
            if expected_problem:
                problems.append(f"CA file {expected_problem}")
        root = f"{proc}/{int(pid)}/root"
        try:
            seen_dir = os.stat(root + os.path.dirname(spec["bundle"]))
            want_dir = os.stat(spec["trust_dir"])
        except OSError as error:
            problems.append(f"cannot compare the trust directory: {type(error).__name__}")
        else:
            entry["dir_bound"] = (seen_dir.st_dev, seen_dir.st_ino) == (want_dir.st_dev, want_dir.st_ino)
            if not entry["dir_bound"]:
                problems.append(f"tlshd's {os.path.dirname(spec['bundle'])} is not {spec['trust_dir']}")
        try:
            with open(root + spec["bundle"], "rb") as handle:
                seen = handle.read()
        except OSError as error:
            problems.append(f"cannot read the bundle tlshd sees: {type(error).__name__}")
        else:
            if seen == expected:
                entry["bundle_certificates"] = expected_count
            else:
                count, problem = _check_bundle(seen)
                entry["bundle_certificates"] = count
                if problem:
                    problems.append(f"tlshd bundle {problem}")
                elif expected is not None:
                    problems.append(f"tlshd sees a bundle of {count} certificates, not the CA file")
    return {**entry, "ok": not problems, "problems": problems}


def _guarded(build: Callable[[], dict[str, Any]], keep: dict[str, Any]) -> dict[str, Any]:
    """One entry; an unexpected error becomes ``ok: false`` instead of losing the report."""

    try:
        return build()
    except Exception as error:  # noqa: BLE001 - the report must survive any single check
        return {**keep, "ok": False, "problems": [f"internal error: {type(error).__name__}: {str(error)[:200]}"]}


def build_report(config: dict[str, Any], mountinfo_path: str, now: float, proc: str = "/proc") -> dict[str, Any]:
    warn_days = int(config["warn_days"])
    mounts: list[dict[str, Any]] | None = None
    table_error = ""
    if config["mounts"]:
        try:
            with open(mountinfo_path, encoding="utf-8", errors="replace") as handle:
                mounts = parse_mountinfo(handle.read())
        except OSError as error:
            table_error = str(error)[:200]
    report: dict[str, Any] = {
        "schema": SCHEMA,
        "collected_at": datetime.fromtimestamp(int(now), timezone.utc).isoformat(),
        "collected_at_epoch": int(now),
        "warn_days": warn_days,
        "units": {
            spec["id"]: _guarded(lambda spec=spec: unit_status(spec["unit"]), {"unit": spec["unit"]})
            for spec in config["units"]
        },
        "mounts": {
            spec["id"]: _guarded(lambda spec=spec: mount_status(spec, mounts, table_error), {"where": spec["where"]})
            for spec in config["mounts"]
        },
        "certificates": {
            spec["id"]: _guarded(
                lambda spec=spec: certificate_status(spec["path"], warn_days, now), {"path": spec["path"]}
            )
            for spec in config["certificates"]
        },
    }
    trust = config.get("tlshd_trust")
    report["tlshd_trust"] = (
        _guarded(lambda: tlshd_trust_status(trust, proc), {"unit": trust["unit"], "ca_path": trust["ca_path"]})
        if trust
        else None
    )
    sections = ("units", "mounts", "certificates")
    entries = [entry for section in sections for entry in report[section].values()]
    entries += [report["tlshd_trust"]] if report["tlshd_trust"] else []
    report["ok"] = all(entry["ok"] for entry in entries)
    return report


def write_atomic(path: str, text: str, group: str | None) -> None:
    tmp = os.path.join(os.path.dirname(path) or ".", f".{os.path.basename(path)}.tmp")
    descriptor = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    if group:
        os.chown(tmp, -1, grp.getgrnam(group).gr_gid)
    os.chmod(tmp, 0o640)
    os.replace(tmp, path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write the NFS-over-TLS status report")
    parser.add_argument("--config", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--mountinfo", default="/proc/1/mountinfo")
    parser.add_argument("--proc", default="/proc")
    args = parser.parse_args(argv)
    try:
        with open(args.config, encoding="utf-8") as handle:
            config = json.load(handle)
        report = build_report(config, args.mountinfo, time.time(), args.proc)
        write_atomic(args.out, json.dumps(report, indent=2, sort_keys=True) + "\n", config.get("state_group"))
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"nfs-tls-status: {type(error).__name__}: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
