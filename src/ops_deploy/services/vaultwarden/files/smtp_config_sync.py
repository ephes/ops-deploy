"""Sync Vaultwarden settings and check its local HTTP routes.

Settings saved in the admin panel land in config.json and override the
environment file, so the role merges its SMTP settings into that file when it
exists. The vaultwarden deploy runs this on the host as root with
``python3 -I -c <this source> check|apply`` and a JSON request on stdin::

    {"path": "...", "owner": "vaultwarden", "group": "vaultwarden",
     "settings": {"smtp_host": "...", ...}, "remove": ["admin_token"]}

``remove`` (optional) names keys that must not be in the file: the deploy
sends ``admin_token`` and ``disable_admin_token`` while the panel is off.

``inspect`` and ``verify`` take the listener, fallback domain, check attempts
and forbidden keys from deploy.probe_request. They share the same strict
file reader with the merge.

``check`` (read-only) prints ``absent`` (no config.json: nothing to sync),
``current`` (every setting already has the requested value and type, no
removed key is present, and the file is owned by owner:group with mode 0600) or ``pending``. ``apply`` keeps
every other key: when a setting differs it writes the merged object the way
Ansible's ``to_nice_json`` does (sorted keys, indent 4, ASCII escapes, no
final newline) through a temporary file renamed over config.json, owner:group
0600; when only owner or mode differ it fixes those. It prints what it did.

The file holds the admin token and SMTP password once the admin panel saved
them: nothing here prints, logs or passes on its content, also not in errors.
A symlink, a non-regular file (a FIFO included, opened without blocking),
invalid JSON or JSON that is not an object fail.
The source has no backslashes: it travels on a command line that a fish login
shell must not change.
"""

import grp
import json
import os
import pwd
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote, urlsplit

MODE = 0o600
NEWLINE = chr(10)


def fail(message):
    sys.stderr.write("vaultwarden config.json: " + message + NEWLINE)
    sys.exit(1)


def canonical(value):
    # Type-strict: true and 1, 587 and 587.0, "587" and 587 all differ.
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def nice_json(value):
    # Ansible's to_nice_json: json.dumps(indent=4, sort_keys=True, separators=(",", ": ")).
    return json.dumps(value, indent=4, sort_keys=True, separators=(",", ": "))


def open_config(path):
    """A read-only descriptor of the regular file at path, or None when it is missing."""

    # O_NONBLOCK: opening a FIFO must not wait for a writer before fstat can refuse it.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        fail("cannot be opened without following a symlink (" + (exc.strerror or "error") + ")")
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        fail("is not a regular file")
    return fd


def load(fd):
    with os.fdopen(fd, "rb", closefd=False) as handle:
        raw = handle.read()
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        fail("is not valid JSON")
    if not isinstance(data, dict):
        fail("is not a JSON object")
    return data


def write(path, merged, uid, gid):
    fd, temp = tempfile.mkstemp(prefix=".config.json.ops-deploy-", dir=os.path.dirname(path))
    try:
        os.fchown(fd, uid, gid)
        os.fchmod(fd, MODE)
        with os.fdopen(fd, "wb") as handle:
            handle.write(nice_json(merged).encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass
        raise


# src/api/admin.rs, admin_disabled: with status 404 since Vaultwarden 1.38.0, before that 200.
DISABLED = b"The admin panel is disabled, please configure the 'ADMIN_TOKEN' variable to enable it"


def probe_target(request):
    fd = open_config(request["path"])
    saved = {}
    if fd is not None:
        try:
            saved = load(fd)
        finally:
            os.close(fd)

    domain = saved.get("domain")
    if domain is None:
        domain = request["domain"]
    try:
        if not isinstance(domain, str) or chr(92) in domain or not domain.isprintable():
            raise ValueError
        url = urlsplit(domain)
        if url.scheme not in ("http", "https") or not url.hostname or " " in url.netloc:
            raise ValueError
        # Accessing port also validates it. The listener always comes from the deploy.
        _ = url.port
        path = quote(url.path.rstrip("/"), safe="/%:@!$&'()*+,;=-._~")
    except ValueError:
        fail("invalid domain URL")
    return request["listener"] + path, any(key in saved for key in request["remove"])


def poll(url, attempts, body=None):
    # Keep the response as bytes, including any final newline. No user curl
    # settings, proxy, URL globbing or redirects. Never log the body or URL.
    command = [
        "curl",
        "-q",
        "-gs",
        "--noproxy",
        "*",
        "--max-time",
        "5" if body is None else "10",
        "-w",
        "%{http_code}",
    ]
    if body is None:
        command.extend(["-o", os.devnull])
    answers = [b"200"] if body is None else [body + b"200", body + b"404"]
    for attempt in range(attempts):
        if attempt:
            time.sleep(5)
        try:
            result = subprocess.run([*command, url], capture_output=True)
        except FileNotFoundError:
            # curl may not have been installed yet during first-deploy planning.
            return False
        if result.returncode == 0 and result.stdout in answers:
            return True
    return False


def probe(request, planning):
    base, overrides = probe_target(request)
    if planning:
        disabled = not overrides and poll(base + "/admin", 1, DISABLED)
        print("disabled" if disabled else "open")
        return
    if overrides:
        fail("admin overrides remain")
    if request["health_attempts"] and not poll(base + "/alive", request["health_attempts"]):
        fail("health check failed")
    if request["admin_attempts"] and not poll(base + "/admin", request["admin_attempts"], DISABLED):
        fail("admin panel did not return the disabled page")
    if probe_target(request) != (base, False):
        fail("domain path or admin overrides changed during verification")


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in ("check", "apply", "inspect", "verify"):
        fail("usage: check|apply|inspect|verify with the request on stdin")
    action = sys.argv[1]
    request = json.loads(sys.stdin.read())
    if action in ("inspect", "verify"):
        probe(request, action == "inspect")
        return
    path = request["path"]
    settings = request["settings"]
    remove = request.get("remove", [])
    if not isinstance(settings, dict) or not isinstance(remove, list):
        fail("the request is malformed")
    if not all(isinstance(key, str) and key and key not in settings for key in remove):
        fail("the request is malformed")
    if not settings and not remove:
        fail("the request has no settings")
    fd = open_config(path)
    if fd is None:
        print("absent")
        return
    try:
        current = load(fd)
        info = os.fstat(fd)
        try:
            uid = pwd.getpwnam(request["owner"]).pw_uid
            gid = grp.getgrnam(request["group"]).gr_gid
        except KeyError:
            # A restored config can predate the package that creates the account.
            if action == "check":
                print("pending")
                return
            fail("owner or group does not exist")
        merged = dict(current)
        merged.update(settings)
        for key in remove:
            merged.pop(key, None)
        content_ok = canonical(current) == canonical(merged)
        attributes_ok = info.st_uid == uid and info.st_gid == gid and stat.S_IMODE(info.st_mode) == MODE
        if action == "check":
            print("current" if content_ok and attributes_ok else "pending")
            return
        if not content_ok:
            write(path, merged, uid, gid)
            print("rewritten")
        elif not attributes_ok:
            os.fchown(fd, uid, gid)
            os.fchmod(fd, MODE)
            print("owner and mode fixed")
        else:
            print("current")
    finally:
        os.close(fd)


main()
