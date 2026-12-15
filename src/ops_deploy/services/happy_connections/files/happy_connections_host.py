"""Owner-side convergence of remote Happy Agent connections; stdlib only.

Runs as the owner of the Happy Agent configuration, under a Python with
tomllib (3.11+, the config's ``python``). Started as root (with the system
Python), it only starts itself again with sudo as the owner under that Python,
so the kernel checks every file and socket as the owner and root never runs
the owner's interpreter; started as the owner, it switches to that Python when
the current one lacks tomllib; any other account is refused. status and verify
are read-only. apply reads the planned block (it holds the tokens) as JSON on
stdin and checks it against the planned hash; nothing secret is ever in argv
or printed.

The block sits between two marker lines in the owner's happy.toml. Everything
outside them stays byte for byte; chezmoi's modify template of that file keeps
the block in turn. TOML is read with tomllib only, never with a hand-made
scanner: a managed ID defined outside the block, in any spelling, is refused.
"""

import base64
import hashlib
import http.client
import json
import os
import platform
import pwd
import re
import socket
import stat
import subprocess
import sys
import tempfile
import time

BEGIN = "# BEGIN ops-deploy happy_connections"
END = "# END ops-deploy happy_connections"
WORD = re.compile(r"[A-Za-z0-9_-]{1,40}")


def clean(value):
    """A daemon value fit for a deploy log, else "?"."""
    text = str(value)
    return text if WORD.fullmatch(text) else "?"


# --- identity -----------------------------------------------------------------


def has_tomllib():
    try:
        import tomllib  # noqa: F401
    except ImportError:
        return False
    return True


def delegated(cfg, action, encoded, stdin):
    """None when this process may do the work; else the exit status of the
    process that did it (the owner, under the configured Python)."""
    entry = pwd.getpwnam(cfg["owner"])
    if entry.pw_uid == 0:
        raise RuntimeError("the owner must not be root")
    euid = os.geteuid()
    if euid == entry.pw_uid and has_tomllib():
        return None
    if euid not in (0, entry.pw_uid):
        raise RuntimeError("happy_connections runs as root or as %s" % cfg["owner"])
    if os.environ.get("HAPPY_CONNECTIONS_HANDOFF") == "1":
        # One handoff only: the configured Python itself lacks tomllib.
        raise RuntimeError("%s has no tomllib; configure a Python 3.11+" % cfg["python"])
    launcher = "import base64;SOURCE=%r;exec(compile(base64.b64decode(SOURCE),'<happy-connections-host>','exec'))" % (
        SOURCE,  # noqa: F821 - set by the launcher
    )
    env = [
        "HOME=" + cfg["home"],
        "USER=" + cfg["owner"],
        "LOGNAME=" + cfg["owner"],
        "PATH=/usr/bin:/bin",
        "HAPPY_CONNECTIONS_HANDOFF=1",
    ]
    prefix = ["/usr/bin/sudo", "-n", "-u", cfg["owner"]] if euid == 0 else []
    result = subprocess.run(
        [*prefix, "/usr/bin/env", "-i", *env, cfg["python"], "-I", "-B", "-c", launcher, action, encoded],
        input=stdin,
        cwd="/",
        # The check's own budget per remote plus one last request (30 s) on each,
        # and room for the daemon's roster.
        timeout=120 + (cfg["health_timeout"] + 35) * max(1, len(cfg["connections"])),
    )
    if result.returncode == 0 or euid == 0 or os.path.exists(cfg["python"]):
        return result.returncode
    raise RuntimeError("%s (a Python with tomllib) is missing" % cfg["python"])


# --- the file -----------------------------------------------------------------


def config_file(cfg):
    """The real path of the owner's happy.toml and its text (None when missing),
    line endings as they are."""
    path = os.path.realpath(cfg["config_path"])
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return path, None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
        raise RuntimeError("%s must be a regular file of %s" % (cfg["config_path"], cfg["owner"]))
    with open(path, encoding="utf-8", newline="") as handle:
        return path, handle.read()


def lines_of(text):
    """Lines split at LF only, each with its LF (the last one without, if missing)."""
    parts = text.split("\n")
    return [part + "\n" for part in parts[:-1]] + ([parts[-1]] if parts[-1] else [])


def split_block(text):
    """(before, block, after); block is None without markers.

    The rule chezmoi's modify template applies too: every occurrence of a marker
    text is a whole line ending in LF (or the end of the file), at most one pair,
    END after BEGIN. Anything else is refused, never guessed."""
    lines = lines_of(text)
    begins = [i for i, line in enumerate(lines) if line in (BEGIN, BEGIN + "\n")]
    ends = [i for i, line in enumerate(lines) if line in (END, END + "\n")]
    loose = text.count(BEGIN) != len(begins) or text.count(END) != len(ends)
    if not begins and not ends and not loose:
        return text, None, ""
    if loose or len(begins) != 1 or len(ends) != 1 or ends[0] < begins[0]:
        raise RuntimeError("the managed block's markers in happy.toml are broken; fix the file by hand")
    b, e = begins[0], ends[0]
    return "".join(lines[:b]), "".join(lines[b : e + 1]), "".join(lines[e + 1 :])


def parsed(text, what):
    import tomllib

    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise RuntimeError("%s is not valid TOML (%s)" % (what, error))


def defined_ids(document):
    connections = document.get("connections", {})
    if not isinstance(connections, dict):
        raise RuntimeError("`connections` is not a table")
    return set(connections)


def check_outside(text, ids):
    """The text outside the block parses and defines none of the managed IDs."""
    before, _, after = split_block(text)
    clash = sorted(defined_ids(parsed(before + after, "happy.toml outside the managed block")) & set(ids))
    if clash:
        raise RuntimeError(
            "happy.toml defines [connections.%s] outside the managed block; fix the file by hand" % ", ".join(clash)
        )


def normalized(block):
    if block is None:
        return ""
    return block if block.endswith("\n") else block + "\n"


def has_acl(path):
    """macOS ACL entries on the file (`ls -le` lists them below the file's line)."""
    listing = subprocess.run(["/bin/ls", "-led", path], capture_output=True, text=True, check=True)
    return len(listing.stdout.strip().splitlines()) > 1


def private(path):
    return not os.lstat(path).st_mode & 0o077 and not has_acl(path)


def make_private(path):
    os.chmod(path, 0o600)
    subprocess.run(["/bin/chmod", "-N", path], check=True)
    if not private(path):
        raise RuntimeError("%s stays readable for others" % path)


def current(cfg):
    path, text = config_file(cfg)
    if text is None:
        return cfg["block_sha256"] == hashlib.sha256(b"").hexdigest()
    if cfg["connections"]:
        check_outside(text, [c["id"] for c in cfg["connections"]])
    _, block, _ = split_block(text)
    if hashlib.sha256(normalized(block).encode()).hexdigest() != cfg["block_sha256"]:
        # apply replaces (or removes) the block and validates the result.
        return False
    if block is not None:
        if not private(path):
            return False
        # The installed file as Happy Agent reads it: valid, with every managed ID.
        ids = [c["id"] for c in cfg["connections"]]
        if not set(ids) <= defined_ids(parsed(text, "happy.toml")):
            return False
    return True


def merged(text, block):
    before, old, after = split_block(text)
    if old is None:
        if not block:
            return text
        if not text:
            return block
        # One blank line before the block, the layout chezmoi's modify template renders.
        return text + ("" if text.endswith("\n") else "\n") + "\n" + block
    if not block:
        # Drop the block and the blank line the deploy put before it.
        return (before[:-1] if before.endswith("\n\n") else before) + after
    return before + block + after


def write_atomically(path, text):
    directory = os.path.dirname(path)
    info = os.lstat(directory)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or has_acl(directory):
        # Nobody else may reach the temporary file between its creation and chmod.
        raise RuntimeError("%s must be a directory only %s can enter (0700, no ACL)" % (directory, "its owner"))
    descriptor, temporary = tempfile.mkstemp(prefix=".happy-connections-", dir=directory)
    try:
        # Private before the first secret byte: no inherited ACL, owner only.
        make_private(temporary)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def apply(cfg, contents):
    block = contents["block"]
    if hashlib.sha256(block.encode()).hexdigest() != cfg["block_sha256"]:
        raise RuntimeError("the block differs from its planned hash")
    path, text = config_file(cfg)
    if text is None:
        if not block:
            return
        if not os.path.isdir(os.path.dirname(path)):
            raise RuntimeError("%s has no directory yet; start Happy Agent once first" % cfg["config_path"])
        text = ""
    ids = [c["id"] for c in cfg["connections"]]
    new = merged(text, block)
    if block:
        # Only a kept or added block can clash with the rest; removing it never does.
        check_outside(text, ids)
    if new != text or block:
        # Table scope runs on past the markers: the result must parse either way,
        # also when only the mode of an unchanged block is repaired below.
        document = parsed(new, "happy.toml with the block" if block else "happy.toml without the block")
        if not set(ids) <= defined_ids(document):
            raise RuntimeError("happy.toml with the block lacks a managed connection")
    if new != text:
        write_atomically(path, new)
        print("happy.toml: managed block written")
    if block and not private(path):
        make_private(path)
        print("happy.toml: made private (0600, no ACL)")


# --- the owner's daemon -------------------------------------------------------


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self.socket_path = path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self.socket_path)
        self.sock = sock


def agent_path(cfg, name):
    return os.path.join(cfg["home"], ".happy", "agent", name)


class DaemonAbsent(Exception):
    """No socket, or nobody listening on it: the owner's daemon is not running."""


def api(cfg, path, timeout):
    socket_path = agent_path(cfg, "server.sock")
    conn = UnixConnection(socket_path, timeout)
    try:
        try:
            os.lstat(socket_path)
            conn.connect()
        except (FileNotFoundError, ConnectionRefusedError):
            raise DaemonAbsent()
        # Read after connecting: a token that cannot be read is an error, never "not running".
        with open(agent_path(cfg, "token"), encoding="utf-8") as handle:
            token = handle.read().strip()
        conn.request("GET", path, headers={"Authorization": "Bearer " + token})
        response = conn.getresponse()
        raw = response.read()
    finally:
        conn.close()
    try:
        body = json.loads(raw) if raw else {}
    except ValueError:
        body = {}
    return response.status, body if isinstance(body, dict) else {}


def remote_ready(cfg, connection_id):
    """(ready, detail) for one remote, asked through the owner's daemon. health_timeout
    is the retry budget: no request starts after it, and each one is bounded by
    what is left of it (per socket operation)."""
    deadline = time.monotonic() + cfg["health_timeout"]
    detail = "no answer"
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, detail
        try:
            status, body = api(cfg, "/v0/connections/%s/api/v0/health" % connection_id, min(30.0, remaining))
            if status == 200 and body.get("status") == "ready":
                return True, "ready"
            detail = "HTTP %d %s" % (status, clean(body.get("code") or body.get("status")))
        except (OSError, http.client.HTTPException, DaemonAbsent) as error:
            detail = type(error).__name__
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, detail
        time.sleep(min(3.0, remaining))


def mtime(path):
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None


def runtime_overrides(cfg, ids):
    """Managed IDs the daemon-owned runtime.toml also has: those entries (an admin
    bot's set_remote_connection) win over happy.toml, so the block would not count."""
    try:
        with open(agent_path(cfg, "runtime.toml"), encoding="utf-8") as handle:
            text = handle.read()
    except FileNotFoundError:
        return []
    return sorted(defined_ids(parsed(text, "~/.happy/agent/runtime.toml")) & set(ids))


def roster(body):
    items = body.get("connections")
    if not isinstance(items, list) or not all(
        isinstance(item, dict) and isinstance(item.get("id"), str) and isinstance(item.get("name"), str)
        for item in items
    ):
        raise RuntimeError("the owner's Happy Agent answered with an unreadable roster")
    live = {item["id"]: item["name"] for item in items}
    if len(live) != len(items):
        raise RuntimeError("the owner's Happy Agent lists a connection twice")
    return live


def verify(cfg):
    wanted = cfg["connections"]
    ids = [c["id"] for c in wanted]
    overridden = runtime_overrides(cfg, ids)
    if overridden:
        raise RuntimeError(
            "~/.happy/agent/runtime.toml has its own [connections.%s] (an earlier hand registration), which wins "
            "over happy.toml: remove that entry (remove_remote_connection), then reload Happy Agent" % ", ".join(overridden)
        )
    try:
        status, body = api(cfg, "/v0/connections", 15)
    except DaemonAbsent:
        print("Happy Agent of %s is not running here: the connections apply when it starts" % cfg["owner"])
        return
    except (OSError, http.client.HTTPException) as error:
        raise RuntimeError("the owner's Happy Agent did not answer (%s)" % type(error).__name__)
    if status != 200:
        raise RuntimeError("reading the owner's connections failed: HTTP %d" % status)
    live = roster(body)
    # A block written after the daemon started is not what it runs with (it reads
    # happy.toml only at startup), even where ID and name are unchanged.
    started = mtime(agent_path(cfg, "daemon.pid"))
    written = mtime(os.path.realpath(cfg["config_path"]))
    newer = started is not None and written is not None and written > started
    failed, pending = [], 0
    for connection in wanted:
        connection_id = connection["id"]
        if connection_id not in live:
            pending += 1
            print("%s: in happy.toml, not loaded yet" % connection_id)
            continue
        stale = newer or live[connection_id] != connection["name"]
        ready, detail = remote_ready(cfg, connection_id)
        if stale:
            pending += 1
            print("%s: loaded from an older happy.toml (remote %s)" % (connection_id, detail))
        elif ready:
            print("%s: ok, remote %s" % (connection_id, detail))
        else:
            print("%s: remote not ready (%s)" % (connection_id, detail))
            failed.append(connection_id)
    if pending:
        print("Owner step: reload Happy Agent from Happy Desktop once, so it reads happy.toml again")
    if failed:
        raise RuntimeError("remote Happy Agent not reachable through the owner's daemon: %s" % ", ".join(failed))


def main():
    action = sys.argv[1]
    encoded = sys.argv[2]
    cfg = json.loads(base64.b64decode(encoded))
    if platform.system() != "Darwin":
        raise RuntimeError("happy_connections requires macOS")
    stdin = sys.stdin.buffer.read() if action == "apply" else b""
    status = delegated(cfg, action, encoded, stdin)
    if status is not None:
        sys.exit(status)
    os.umask(0o077)
    os.chdir("/")
    if action == "status":
        print("current" if current(cfg) else "changed")
    elif action == "apply":
        apply(cfg, json.loads(stdin.decode().splitlines()[0]))
    elif action == "verify":
        verify(cfg)
    else:
        raise ValueError("unknown happy_connections operation")


if __name__ == "__main__":
    main()
