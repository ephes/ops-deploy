#!/usr/bin/env python3
"""Dynamic DNS updater with pluggable provider backends.

Deployed by the ops-library ``dns_deploy`` role. Reads non-secret settings from a
JSON config file (``--config``) and credentials from the environment.

For every configured record (name x A/AAAA) it compares the provider's current
value with the detected WAN address, writes it when it differs and reads it back.
Optional ``static_records`` pin further names to fixed A/AAAA sets (an empty set
means the type must not exist on that name) with the same write and read-back.
Any non-2xx API answer, an unreadable address or a read-back mismatch fails the
run (exit 1). After the provider step it asks the zone's authoritative
nameservers what the public sees and records that, plus how long a mismatch has
lasted, in a status JSON file for monitoring.

An optional ``local_name`` (an mDNS name and the LAN address it must have) is
looked up on this host and reported the same way. It never fails a run.

Several providers can be written in one run (``providers`` list), e.g. the old
and the new DNS host while a delegation moves; the run fails if any of them fails.

Secrets are never logged: request headers and bodies are not written anywhere,
and the RFC 2136 TSIG secret reaches nsupdate on stdin, never in argv or a file.

Adding a backend: subclass ``Backend``, implement ``get(name, rtype)`` (returns a
sorted list of values, empty when the record does not exist) and
``set(name, rtype, values)``, then register it in ``BACKENDS``.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Optional

HttpFunc = Callable[[str, str, dict, Optional[bytes]], "tuple[int, bytes]"]
# (argv, stdin text) -> (exit code, combined output)
CommandFunc = Callable[[list, Optional[str]], "tuple[int, str]"]
ResolveFunc = Callable[[str, str, Optional[str]], "Optional[list[str]]"]
LookupFunc = Callable[[str], "list[str]"]

USER_AGENT = "ops-library-ddns/2"
HTTP_TIMEOUT = 20
# nss-mdns gives up on an unanswered name after 5 s.
LOCAL_LOOKUP_TIMEOUT = 10


class DdnsError(Exception):
    """A failure that must fail the run."""


def http_request(method: str, url: str, headers: dict, body: Optional[bytes]) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, method=method)
    for key, value in headers.items():
        request.add_header(key, value)
    request.add_header("User-Agent", USER_AGENT)
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as err:
        return err.code, err.read()
    except (urllib.error.URLError, OSError) as err:
        raise DdnsError(f"{method} {redact_url(url)} failed: {err}") from None


def redact_url(url: str) -> str:
    """URLs never carry credentials here; drop any query string anyway."""
    return url.split("?", 1)[0]


def short_body(body: bytes) -> str:
    text = body.decode("utf-8", "replace").strip().replace("\n", " ")
    return text[:300]


def idna_zone(zone: str) -> str:
    return ".".join(
        label if label.isascii() else label.encode("idna").decode("ascii")
        for label in zone.rstrip(".").split(".")
    ).lower()


def fqdn(name: str, zone: str) -> str:
    return zone if name in ("", "@") else f"{name}.{zone}"


RECORD_TYPES = {"A": 4, "AAAA": 6}
DIG_ANSWER_FLAGS = ["+noall", "+comments", "+answer"]


def parse_dig(output: str, rtype: str, authoritative: bool) -> list[str]:
    """Sorted ``rtype`` answers from ``dig +noall +comments +answer`` output.

    An empty ``dig +short`` output cannot tell NODATA from SERVFAIL or REFUSED, so
    the header decides: NOERROR gives the answers (possibly none), NXDOMAIN gives
    none, anything else -- or no header, or no ``aa`` flag where an authoritative
    answer is required -- is a failed query.
    """
    statuses = re.findall(r"->>HEADER<<-.*\bstatus: ([A-Z]+)", output)
    if not statuses:
        raise DdnsError("no DNS answer")
    status = statuses[-1]
    if status not in ("NOERROR", "NXDOMAIN"):
        raise DdnsError(f"DNS status {status}")
    if authoritative:
        flags = re.findall(r"^;; flags: ([a-z ]*);", output, re.MULTILINE)
        if not flags or "aa" not in flags[-1].split():
            raise DdnsError("answer is not authoritative")
    values = []
    for line in output.splitlines():
        parts = line.split()
        if not parts or parts[0].startswith(";"):
            continue
        # owner TTL class type rdata; skip CNAMEs on the way to an answer.
        if len(parts) < 5 or parts[2].upper() != "IN":
            continue
        answer_type = parts[3].upper()
        if rtype.upper() in RECORD_TYPES and answer_type in RECORD_TYPES and answer_type != rtype.upper():
            raise DdnsError(f"received {answer_type} in {rtype} answer")
        if answer_type == rtype.upper():
            value = " ".join(parts[4:])
            values.append(value if answer_type in RECORD_TYPES else value.rstrip("."))
    return [] if status == "NXDOMAIN" else sorted(values)  # the family check above also covers NXDOMAIN


class Backend:
    provider = "base"

    def __init__(self, zone: str, ttl: int, settings: dict, env: dict, http: HttpFunc):
        self.zone = zone
        self.ttl = ttl
        self.settings = settings
        self.env = env
        self.http = http

    def get(self, name: str, rtype: str) -> list[str]:
        raise NotImplementedError

    def set(self, name: str, rtype: str, values: list[str]) -> None:
        raise NotImplementedError

    def _require_env(self, key: str) -> str:
        value = self.env.get(key, "").strip()
        if not value:
            raise DdnsError(f"credential {key} is not set in the environment")
        return value


class GandiBackend(Backend):
    """Gandi LiveDNS v5. Auth: Personal Access Token (Bearer) or legacy API key (Apikey)."""

    provider = "gandi"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        scheme = str(self.settings.get("auth_scheme", "bearer")).lower()
        if scheme not in ("bearer", "apikey"):
            raise DdnsError(f"unsupported Gandi auth_scheme {scheme!r} (bearer|apikey)")
        self.scheme = "Bearer" if scheme == "bearer" else "Apikey"
        self.token = self._require_env("GANDI_API_TOKEN")
        self.base = self.settings.get("api_base", "https://api.gandi.net/v5/livedns").rstrip("/")

    def _url(self, name: str, rtype: str) -> str:
        return (
            f"{self.base}/domains/{urllib.parse.quote(self.zone)}/records/"
            f"{urllib.parse.quote(name, safe='*.@')}/{rtype}"
        )

    def _headers(self) -> dict:
        return {"Authorization": f"{self.scheme} {self.token}", "Accept": "application/json"}

    def get(self, name: str, rtype: str) -> list[str]:
        status, body = self.http("GET", self._url(name, rtype), self._headers(), None)
        if status == 404:
            return []
        if not 200 <= status < 300:
            raise DdnsError(f"gandi GET {name} {rtype}: HTTP {status} {short_body(body)}")
        try:
            values = json.loads(body).get("rrset_values", [])
        except (ValueError, AttributeError):
            raise DdnsError(f"gandi GET {name} {rtype}: unparseable answer") from None
        return sorted(str(v) for v in values)

    def set(self, name: str, rtype: str, values: list[str]) -> None:
        if not values:
            status, body = self.http("DELETE", self._url(name, rtype), self._headers(), None)
            if not (200 <= status < 300 or status == 404):
                raise DdnsError(f"gandi DELETE {name} {rtype}: HTTP {status} {short_body(body)}")
            return
        headers = dict(self._headers(), **{"Content-Type": "application/json"})
        payload = json.dumps({"rrset_ttl": self.ttl, "rrset_values": values}).encode()
        status, body = self.http("PUT", self._url(name, rtype), headers, payload)
        if not 200 <= status < 300:
            raise DdnsError(f"gandi PUT {name} {rtype}: HTTP {status} {short_body(body)}")


def run_command(argv: list, stdin: Optional[str]) -> tuple[int, str]:
    try:
        result = subprocess.run(argv, input=stdin, capture_output=True, text=True,
                                timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as err:
        return 127, str(err)
    return result.returncode, (result.stdout + result.stderr).strip()


class Rfc2136Backend(Backend):
    """RFC 2136 DNS UPDATE signed with TSIG (nsupdate), read back from the same server.

    Settings: server (address or name of the primary), port (53), key_name,
    key_algorithm (hmac-sha256), update_zone (optional; nsupdate finds the zone by
    SOA otherwise). Credential: DDNS_TSIG_SECRET (base64) in the environment.
    """

    provider = "rfc2136"
    algorithms = ("hmac-sha256", "hmac-sha384", "hmac-sha512")
    command: CommandFunc = staticmethod(run_command)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.server = str(self.settings.get("server", "")).strip()
        self.port = int(self.settings.get("port", 53))
        self.key_name = str(self.settings.get("key_name", "")).strip()
        self.algorithm = str(self.settings.get("key_algorithm", "hmac-sha256")).lower()
        self.update_zone = str(self.settings.get("update_zone", "") or "").strip()
        if not self.server or not self.key_name:
            raise DdnsError("rfc2136: settings server and key_name are required")
        if self.algorithm not in self.algorithms:
            raise DdnsError(f"rfc2136: unsupported key_algorithm {self.algorithm!r}")
        for value in (self.server, self.key_name, self.update_zone):
            if any(ch.isspace() for ch in value):
                raise DdnsError("rfc2136: settings must not contain whitespace")
        self.secret = self._require_env("DDNS_TSIG_SECRET")
        if any(ch.isspace() for ch in self.secret):
            raise DdnsError("rfc2136: DDNS_TSIG_SECRET must be a single base64 token")

    def _fqdn(self, name: str) -> str:
        return fqdn(name, self.zone) + "."

    def get(self, name: str, rtype: str) -> list[str]:
        argv = ["dig", "+norecurse", *DIG_ANSWER_FLAGS, "+time=3", "+tries=2", "-p",
                str(self.port), f"@{self.server}", self._fqdn(name), rtype]
        code, output = self.command(argv, None)
        try:
            if code != 0:
                raise DdnsError(f"dig exit {code}")
            # A wildcard owner is queried literally and answers with its own record set.
            return parse_dig(output, rtype, authoritative=True)
        except DdnsError as err:
            raise DdnsError(f"rfc2136 query {name} {rtype} @{self.server}: {err}: "
                            f"{short_body(output.encode())}") from None

    def set(self, name: str, rtype: str, values: list[str]) -> None:
        owner = self._fqdn(name)
        script = [f"server {self.server} {self.port}"]
        if self.update_zone:
            script.append(f"zone {self.update_zone}")
        script.append(f"key {self.algorithm}:{self.key_name} {self.secret}")
        script.append(f"update delete {owner} {rtype}")
        script += [f"update add {owner} {self.ttl} {rtype} {value}" for value in values]
        script.append("send")
        code, output = self.command(["nsupdate", "-v"], "\n".join(script) + "\n")
        if code != 0:
            output = output.replace(self.secret, "<redacted>")
            raise DdnsError(f"rfc2136 update {name} {rtype}: nsupdate exit {code}: "
                            f"{short_body(output.encode())}")


BACKENDS = {GandiBackend.provider: GandiBackend, Rfc2136Backend.provider: Rfc2136Backend}


def detect_ip(url: str, version: int, http: HttpFunc) -> str:
    status, body = http("GET", url, {}, None)
    if not 200 <= status < 300:
        raise DdnsError(f"IPv{version} detection via {url}: HTTP {status}")
    text = body.decode("ascii", "replace").strip()
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        raise DdnsError(f"IPv{version} detection via {url}: not an address") from None
    if address.version != version or not address.is_global:
        raise DdnsError(f"IPv{version} detection via {url}: unusable address {address}")
    return str(address)


def dig(name: str, rtype: str, server: Optional[str]) -> Optional[list[str]]:
    """Query with dig. Returns sorted answers, or None when the query failed.

    With ``server`` the query goes non-recursively to that nameserver and only an
    authoritative NOERROR/NXDOMAIN answer counts.
    """
    cmd = ["dig", *DIG_ANSWER_FLAGS, "+time=3", "+tries=2"]
    if server:
        cmd += ["+norecurse", f"@{server}"]
    cmd += [name, rtype]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    try:
        return parse_dig(result.stdout, rtype, authoritative=bool(server))
    except DdnsError:
        return None


def address_values(name: str, rtype: str, values: list[str]) -> list[str]:
    """Canonical RRset for comparison with the desired A or AAAA values."""
    parsed = set()
    for value in values:
        try:
            address = ipaddress.ip_address(str(value))
        except ValueError:
            raise DdnsError(f"{name} {rtype} value {value!r} is not an address") from None
        if address.version != RECORD_TYPES[rtype]:
            raise DdnsError(f"{name} {rtype} value {value} is not IPv{RECORD_TYPES[rtype]}")
        parsed.add(str(address))
    return sorted(parsed)


def parse_static_records(raw: object, names: list[str]) -> tuple[list[tuple[str, dict]], list[str]]:
    """Validated ``static_records``: [(name, {"A": [...], "AAAA": [...]})] plus errors.

    A bad entry is reported and skipped; the others still run.
    """
    if raw in (None, []):
        return [], []
    if not isinstance(raw, list):
        return [], ["static_records must be a list"]
    taken = {n.lower() for n in names}
    entries: list[tuple[str, dict]] = []
    errors: list[str] = []
    for index, item in enumerate(raw):
        try:
            # Both sets are required: an empty set deletes that type, so a forgotten
            # key must not silently mean "remove".
            if not isinstance(item, dict) or set(item) != {"name", "a", "aaaa"}:
                raise DdnsError("entry needs exactly name, a and aaaa")
            name = item.get("name")
            if (not isinstance(name, str) or not name or name in ("@",) or name.endswith(".")
                    or any(ch.isspace() for ch in name) or "*" in name):
                raise DdnsError(f"invalid name {name!r}")
            if name.lower() in taken:
                raise DdnsError(f"name {name} is already managed")
            values: dict[str, list[str]] = {}
            for rtype in RECORD_TYPES:
                given = item[rtype.lower()]
                if not isinstance(given, list):
                    raise DdnsError(f"{name} {rtype} must be a list")
                values[rtype] = address_values(name, rtype, given)
            if not any(values.values()):
                # No record at all would remove the name and let the wildcard answer.
                raise DdnsError(f"{name} needs at least one A or AAAA value")
            taken.add(name.lower())
            entries.append((name, values))
        except DdnsError as err:
            errors.append(f"static_records[{index}]: {err}")
    return entries, errors


class Logger:
    def __init__(self, path: Optional[str], max_bytes: int):
        self.path = path
        self.max_bytes = max_bytes

    def __call__(self, message: str) -> None:
        line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}"
        print(line, flush=True)
        if not self.path:
            return
        try:
            if os.path.exists(self.path) and os.path.getsize(self.path) > self.max_bytes:
                os.replace(self.path, self.path + ".old")
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError as err:
            print(f"log file {self.path} not writable: {err}", file=sys.stderr)


class HeldLog:
    """A run that changes nothing and finds every record public logs only its result line.

    Routine detail lines (``detail``) are held back; the first line that matters (``say``)
    writes them first, and detail lines after it are written as they come.
    """

    def __init__(self, log: Callable[[str], None]):
        self.log = log
        self.held: list[str] = []
        self.loud = False

    def detail(self, message: str) -> None:
        if self.loud:
            self.log(message)
        else:
            self.held.append(message)

    def say(self, message: str) -> None:
        self.loud = True
        while self.held:
            self.log(self.held.pop(0))
        self.log(message)

    def __call__(self, message: str) -> None:
        self.say(message)


def load_previous_status(path: Optional[str]) -> dict:
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as handle:
            # An absurdly long integer would fail the whole file; None is dropped as its field alone.
            data = json.load(handle, parse_int=lambda digits: int(digits) if len(digits) <= 20 else None)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def previous_integer(value: object, maximum: int) -> Optional[int]:
    """Accept nonnegative JSON integers, up to the supplied limit."""
    if type(value) is int and value >= 0 and value <= maximum:
        return value
    return None


def write_status(path: Optional[str], status: dict) -> None:
    if not path:
        return
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(status, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def system_lookup(name: str) -> list[str]:
    """IPv4 addresses of ``name`` from the system resolver (mDNS for ``.local``), empty when it has none."""
    try:
        result = subprocess.run(["getent", "ahostsv4", name], capture_output=True, text=True,
                                timeout=LOCAL_LOOKUP_TIMEOUT, check=False)
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    return sorted({line.split()[0] for line in result.stdout.splitlines() if line.strip()})


def mismatch_start(ok: bool, previous: object, timestamp: int) -> Optional[int]:
    """When the current mismatch began: carried over from the last status, else now; None while ``ok``."""
    if ok:
        return None
    since = previous_integer(previous, timestamp)
    return timestamp if since is None else since


def run(config: dict, env: dict, http: HttpFunc = http_request, resolve: ResolveFunc = dig,
        log: Callable[[str], None] = print, now: Callable[[], float] = time.time,
        lookup: LookupFunc = system_lookup) -> tuple[int, dict]:
    providers = list(config.get("providers") or [config.get("provider", "gandi")])
    provider = providers[0]
    zone = idna_zone(config["zone"])
    names = list(config.get("names", []))
    ttl = int(config.get("ttl", 300))
    families = {4: bool(config.get("ipv4", True)), 6: bool(config.get("ipv6", True))}
    errors: list[str] = []
    records: dict[str, dict] = {}
    wan: dict[str, Optional[str]] = {"ipv4": None, "ipv6": None}
    statics, static_errors = parse_static_records(config.get("static_records"), names)
    out = log if isinstance(log, HeldLog) else HeldLog(log)
    detail, say = out.detail, out.say

    provider_label = (f"provider={provider}" if len(providers) == 1
                      else f"providers={','.join(providers)}")
    static_label = f" static={','.join(n for n, _ in statics)}" if statics else ""
    detail(f"DDNS run: {provider_label} zone={zone} names={','.join(names)}{static_label}")
    for err in static_errors:
        errors.append(err)
        say(f"ERROR: {err}")

    backends: dict[str, Optional[Backend]] = {}
    for name_ in providers:
        backends[name_] = None
        try:
            backend_cls = BACKENDS.get(name_)
            if backend_cls is None:
                raise DdnsError(f"unknown provider {name_!r} (known: {', '.join(sorted(BACKENDS))})")
            backends[name_] = backend_cls(zone, ttl, config.get(name_, {}), env, http)
        except DdnsError as err:
            errors.append(str(err))
            say(f"ERROR: {err}")

    sources = config.get("ip_sources", {})
    for version, enabled in families.items():
        if not enabled:
            continue
        try:
            wan[f"ipv{version}"] = detect_ip(
                sources.get(f"ipv{version}", f"https://ipv{version}.icanhazip.com"), version, http
            )
            detail(f"WAN IPv{version}: {wan[f'ipv{version}']}")
        except DdnsError as err:
            errors.append(str(err))
            say(f"ERROR: {err}")

    def converge(name: str, rtype: str, desired, want: Optional[list[str]], static: bool) -> None:
        """Bring one record set to ``want`` at every provider and read it back."""
        record = {"name": fqdn(name, zone), "type": rtype, "desired": desired,
                  "provider_values": None, "action": "skipped", "public_values": None,
                  "public_ok": False, "providers": {}}
        if static:
            record["static"] = True
        records[f"{name}_{rtype}"] = record
        for provider_name, backend in backends.items():
            tag = f"{provider_name} " if len(backends) > 1 else ""
            result = {"values": None, "action": "skipped"}
            record["providers"][provider_name] = result
            if backend is None or want is None:
                continue
            try:
                current = backend.get(name, rtype)
                result["values"] = current
                if address_values(name, rtype, current) == want:
                    result["action"] = "unchanged"
                    detail(f"unchanged {tag}{rtype} {record['name']} = {desired}")
                else:
                    backend.set(name, rtype, want)
                    after = backend.get(name, rtype)
                    result["values"] = after
                    if address_values(name, rtype, after) != want:
                        raise DdnsError(
                            f"{tag}{rtype} {record['name']}: read-back {after} != {want}"
                        )
                    result["action"] = "updated"
                    say(f"updated {tag}{rtype} {record['name']}: "
                        f"{current or '[]'} -> {desired}")
            except DdnsError as err:
                result["action"] = "failed"
                errors.append(str(err))
                say(f"ERROR: {err}")
        # Summary fields keep their single-provider meaning: the first provider's
        # values, and the worst action across providers.
        actions = [r["action"] for r in record["providers"].values()]
        record["provider_values"] = record["providers"][provider]["values"]
        for action in ("failed", "skipped", "updated", "unchanged"):
            if action in actions:
                record["action"] = action
                break

    targets = [(4, "A"), (6, "AAAA")]
    for name in names:
        for version, rtype in targets:
            if not families[version]:
                continue
            desired = wan[f"ipv{version}"]
            converge(name, rtype, desired, None if desired is None else [desired], static=False)

    # Static names do not follow the WAN address or the family switches. Types with
    # values go first: until the name owns a record, the zone's wildcard answers
    # for it and an empty type could never read back empty.
    for name, values in statics:
        for rtype in sorted(values, key=lambda t: (not values[t], t)):
            converge(name, rtype, values[rtype], values[rtype], static=True)

    # Public view: ask the authoritative nameservers directly. Without an explicit
    # list, use the NS set of the closest enclosing zone that has one, so a record
    # in a delegated child zone (home.example.com) is checked at the child's servers
    # once the delegation exists, and at the parent's servers before that.
    configured = list(config.get("verify_nameservers") or [])
    ns_cache: dict[str, Optional[list[str]]] = {}

    def nameservers_for(owner: str) -> list[str]:
        if configured:
            return configured
        labels = owner.split(".")
        if labels[0] == "*":
            labels = labels[1:]
        candidates = [".".join(labels[i:]) for i in range(len(labels))]
        candidates = [c for c in candidates if c == zone or c.endswith("." + zone)] or [zone]
        for candidate in candidates:
            if candidate not in ns_cache:
                ns_cache[candidate] = resolve(candidate, "NS", None)
                if ns_cache[candidate] is None:
                    say(f"public NS lookup failed for {candidate}")
            servers = ns_cache[candidate]
            if servers is None:
                return []
            if servers:
                return servers
        return []

    used_nameservers: list[str] = []
    for record in records.values():
        if record["desired"] is None:
            continue
        want = record["desired"] if record.get("static") else [record["desired"]]
        nameservers = nameservers_for(record["name"])
        used_nameservers += [ns for ns in nameservers if ns not in used_nameservers]
        answers = [resolve(record["name"], record["type"], ns) for ns in nameservers]
        seen = [a for a in answers if a is not None]
        record["public_values"] = seen[0] if seen else None
        try:
            record["public_ok"] = bool(seen) and len(seen) == len(answers) and all(
                address_values(record["name"], record["type"], a) == want for a in seen
            )
        except DdnsError as err:
            say(f"public query: {err}")
        if not record["public_ok"]:
            say(f"public {record['type']} {record['name']} = {seen or 'no answer'}"
                f" (want {record['desired']}) via {','.join(nameservers) or 'no nameservers'}")

    local = config.get("local_name")
    if local:
        local_values = lookup(local["name"])
        local_ok = local_values == [local["ipv4"]]
        if not local_ok:
            say(f"local name {local['name']} = {local_values or 'no answer'} (want {local['ipv4']})")

    timestamp = int(now())
    previous = load_previous_status(config.get("status_path"))
    prev_summary = previous.get("summary", {}) if isinstance(previous.get("summary"), dict) else {}
    public_ok = bool(records) and all(r["public_ok"] for r in records.values())
    mismatch_since = mismatch_start(public_ok, prev_summary.get("public_mismatch_since_epoch"), timestamp)
    run_ok = not errors
    previous_failures = previous_integer(prev_summary.get("consecutive_failures"), sys.maxsize)
    consecutive = 0 if run_ok else min((previous_failures or 0) + 1, sys.maxsize)
    last_success = timestamp if run_ok else previous_integer(prev_summary.get("last_success_epoch"), timestamp)

    status = {
        "provider": provider,
        "providers": providers,
        "zone": zone,
        "wan": wan,
        "records": records,
        "errors": errors,
        "nameservers": used_nameservers if ns_cache else configured or nameservers_for(zone),
        "summary": {
            "run_ok": run_ok,
            "finished_at_epoch": timestamp,
            "last_success_epoch": last_success,
            "consecutive_failures": consecutive,
            "records_total": len(records),
            "records_updated": sum(1 for r in records.values() if r["action"] == "updated"),
            "records_public_ok": sum(1 for r in records.values() if r["public_ok"]),
            "public_ok": public_ok,
            "public_mismatch_since_epoch": mismatch_since,
            "public_mismatch_seconds": 0 if mismatch_since is None else timestamp - mismatch_since,
        },
    }
    summary = status["summary"]
    if local:
        local_since = mismatch_start(local_ok, prev_summary.get("local_name_mismatch_since_epoch"), timestamp)
        status["local_name"] = {"name": local["name"], "desired": local["ipv4"], "values": local_values}
        summary.update({
            "local_name_ok": local_ok,
            "local_name_mismatch_since_epoch": local_since,
            "local_name_mismatch_seconds": 0 if local_since is None else timestamp - local_since,
        })
    wan_label = ",".join(v for v in (wan["ipv4"], wan["ipv6"]) if v) or "none"
    out.log(
        f"DDNS result: run_ok={run_ok} updated={summary['records_updated']} "
        f"public_ok={summary['records_public_ok']}/{summary['records_total']} errors={len(errors)} "
        f"wan={wan_label}"
    )
    return (0 if run_ok else 1), status


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", required=True, help="JSON settings file")
    args = parser.parse_args(argv)
    with open(args.config, encoding="utf-8") as handle:
        config = json.load(handle)
    log = HeldLog(Logger(config.get("log_file"), int(config.get("log_max_bytes", 10 * 1048576))))
    try:
        _code, status = run(config, dict(os.environ), http=http_request, resolve=dig, log=log)
    except Exception as err:  # noqa: BLE001 - any crash must fail the unit loudly
        log.say(f"ERROR: unexpected {type(err).__name__}: {err}")
        return 1
    try:
        write_status(config.get("status_path"), status)
    except OSError as err:
        log.say(f"ERROR: cannot write status file: {err}")
        return 1
    # A run that wrote its status exits 0 even when it failed: status.json carries
    # ``consecutive_failures`` to Nyxmon's "DDNS public records match WAN" check,
    # which tolerates a short nameserver outage. A failed unit would also page
    # through obs_daily's "Systemd restart loops" (one cause, two pages).
    return 0


if __name__ == "__main__":
    sys.exit(main())
