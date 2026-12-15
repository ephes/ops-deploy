"""Standalone macOS convergence for a Happy Agent LaunchDaemon; Python 3.9+, stdlib only.

status, disabled-status and verify are read-only. apply reads the rendered
files (the daemon config holds the API token) as JSON on stdin; nothing secret
is ever in argv or printed. The binary is a pinned, checksum-verified release
installed root-owned; the daemon runs as the unprivileged account. Root never
opens a path inside the account's home: the daemon config is read and written
by a child running as the account, so the kernel checks those paths as it.
"""

import base64
import grp
import hashlib
import json
import os
import platform
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time

WHEEL = None


def wheel():
    global WHEEL
    if WHEEL is None:
        WHEEL = grp.getgrnam("wheel").gr_gid
    return WHEEL


def run(args, check=True):
    result = subprocess.run(args, text=True, capture_output=True, cwd="/", timeout=120)
    if check and result.returncode:
        raise RuntimeError("Happy Agent command failed: %s: %s" % (args[0], result.stderr.strip()[-400:]))
    return result


def ids(cfg):
    uid, gid = pwd.getpwnam(cfg["user"]).pw_uid, grp.getgrnam(cfg["group"]).gr_gid
    if uid == 0 or gid == 0:
        raise RuntimeError("the Happy Agent account must not be root or in group 0")
    return uid, gid


def sha(data):
    return hashlib.sha256(data).hexdigest()


def file_state(path, digest, owner, mode):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode):
        raise RuntimeError("%s is not a regular file" % path)
    with open(path, "rb") as handle:
        same = sha(handle.read()) == digest
    owned = (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (owner[0], owner[1], mode)
    return same and owned and not write_acl(path)  # an ACL grant: rewritten without one


def dir_state(path, owner, mode):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        raise RuntimeError("%s is not a real directory" % path)
    return (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (owner[0], owner[1], mode)


def ensure_dir(path, owner, mode):
    if os.path.islink(path):
        raise RuntimeError("%s is a symlink" % path)
    if not os.path.lexists(path):
        os.mkdir(path, mode)
    if not dir_state(path, owner, mode):
        os.lchown(path, *owner)
        os.chmod(path, mode)


ACL_WRITE = re.compile(r"\ballow\b.*\b(write|append|add_file|add_subdirectory|delete|delete_child|writeattr|writeextattr|writesecurity|chown)\b")


def write_acl(path):
    """Whether a macOS ACL entry lets anyone change ``path`` (POSIX bits miss those grants)."""
    listing = run(["/bin/ls", "-lde", path]).stdout.splitlines()[1:]
    return any(ACL_WRITE.search(line) for line in listing)


def _root_dir(path):
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise RuntimeError("%s must be a root-owned directory not writable by others" % path)
    if write_acl(path):
        raise RuntimeError("%s has an ACL that lets others change it" % path)


def trusted_dir(path, depth=0):
    """The real path of an existing directory nobody but root can redirect.

    Resolves the path component by component: every directory passed through,
    including those inside symlink targets, is root-owned, not writable by
    group or others and without a write ACL; every symlink is root's.
    """
    if depth > 8 or not path.startswith("/"):
        raise RuntimeError("cannot resolve %s safely" % path)
    current = "/"
    _root_dir(current)
    for part in [p for p in path.split("/") if p not in ("", ".")]:
        if part == "..":
            raise RuntimeError("%s must not contain .." % path)
        candidate = os.path.join(current, part)
        info = os.lstat(candidate)
        if stat.S_ISLNK(info.st_mode):
            target = os.readlink(candidate)
            if info.st_uid != 0 or ".." in target.split("/"):
                raise RuntimeError("%s must be a root-owned symlink without .. in its target" % candidate)
            current = trusted_dir(os.path.normpath(os.path.join(current, target)), depth + 1)
        else:
            _root_dir(candidate)
            current = candidate
    return current


# Run as the agent account (sudo -u, env -i, HOME set): read or write its daemon config.
AGENT_STATUS = r"""
import hashlib, json, os, stat
home = os.environ["HOME"]
out = {}
for rel in ("Happy", "Happy/Config"):
    try:
        info = os.lstat(os.path.join(home, rel))
        out[rel] = stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700 and info.st_uid == os.getuid()
    except FileNotFoundError:
        out[rel] = False
try:
    fd = os.open(os.path.join(home, "Happy", "Config", "happy.toml"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
except OSError:
    out["config"] = None
else:
    info = os.fstat(fd)
    with os.fdopen(fd, "rb") as handle:
        data = handle.read() if stat.S_ISREG(info.st_mode) else b""
    out["config"] = [hashlib.sha256(data).hexdigest(), stat.S_IMODE(info.st_mode), stat.S_ISREG(info.st_mode)]
print(json.dumps(out))
"""

AGENT_WRITE = r"""
import os, stat, sys, tempfile
content = sys.stdin.buffer.read()
MANAGED = b"# Managed by ops-deploy happy_agent"
home = os.environ["HOME"]
target = os.path.join(home, "Happy", "Config", "happy.toml")
# Classify before changing anything. Never replace a Happy configuration this
# deploy did not write (for example a real installation of a misnamed account);
# the check and the replace are not atomic, which only the account itself could
# exploit, against its own file.
def classify():
    try:
        existing = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return
    with os.fdopen(existing, "rb") as handle:
        if not handle.read(len(MANAGED)) == MANAGED:
            sys.exit("%s exists and is not managed by ops-deploy happy_agent" % target)
try:
    classify()
    classified = True
except PermissionError:
    classified = False  # a directory mode of the account's own; repaired below, then classified
current = home
for part in ("Happy", "Config"):
    current = os.path.join(current, part)
    try:
        os.mkdir(current, 0o700)
    except FileExistsError:
        pass
    if not stat.S_ISDIR(os.lstat(current).st_mode):
        sys.exit("%s is not a directory" % current)
    os.chmod(current, 0o700)
if not classified:
    classify()
fd, temporary = tempfile.mkstemp(prefix=".happy-agent-", dir=current)
try:
    with os.fdopen(fd, "wb") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
        os.fchmod(handle.fileno(), 0o600)
    os.replace(temporary, target)
finally:
    if os.path.exists(temporary):
        os.unlink(temporary)
"""


def as_agent(cfg, code, data=b""):
    ids(cfg)
    result = subprocess.run(
        [
            "/usr/bin/sudo", "-n", "-u", cfg["user"], "/usr/bin/env", "-i", "HOME=" + cfg["home"],
            "USER=" + cfg["user"], "PATH=/usr/bin:/bin", "/usr/bin/python3", "-I", "-B", "-c", code,
        ],
        input=data, capture_output=True, cwd="/", timeout=120,
    )
    if result.returncode:
        raise RuntimeError("agent-side step failed: %s" % result.stderr.decode("utf-8", "replace").strip()[-300:])
    return result.stdout.decode()


def write_file(path, content, owner, mode):
    directory = os.path.dirname(path)
    descriptor, temporary = tempfile.mkstemp(prefix=".happy-agent-", dir=directory)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
            os.fchown(handle.fileno(), *owner)
            os.fchmod(handle.fileno(), mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


# --- paths ------------------------------------------------------------------


def refuse_protected(cfg, log_dir):
    """By identity, not by name (case, firmlinks, root symlinks): the account's log
    directory is neither the install dir, the plist dir nor one of their ancestors."""
    protected = set()
    for path in (cfg["install_dir"], os.path.dirname(cfg["plist_path"])):
        path = os.path.normpath(path)
        while True:
            info = os.stat(path)
            protected.add((info.st_dev, info.st_ino))
            parent = os.path.dirname(path)
            if parent == path:
                break
            path = parent
    if os.path.lexists(log_dir) and not os.path.islink(log_dir):
        info = os.lstat(log_dir)
        if (info.st_dev, info.st_ino) in protected:
            raise RuntimeError("log_dir %s is a root-owned directory of this deploy" % log_dir)


# The filesystem fields resolved() may rebase; names and other strings stay as planned.
PATH_KEYS = ("install_dir", "binary", "ctl", "plist_path", "log_dir", "connection_path")


def resolved(cfg):
    """``cfg`` with every root-side path below install_dir, the plist directory and the log
    parent rebased onto its validated real path: privileged work uses what was checked."""
    cfg = dict(cfg)
    for key, base in (("install_dir", os.path.dirname(cfg["install_dir"])),
                      ("plist_path", os.path.dirname(cfg["plist_path"])),
                      ("log_dir", os.path.dirname(cfg["log_dir"]))):
        real = trusted_dir(base)
        if real == base:
            continue
        for name in PATH_KEYS:
            value = cfg.get(name)
            if isinstance(value, str) and value.startswith(base + "/"):
                cfg[name] = real + value[len(base):]
    return cfg


def ctl_config_path(cfg):
    return os.path.join(cfg["install_dir"], cfg["launchd_label"] + ".json")


def marker_path(cfg):
    return os.path.join(cfg["install_dir"], cfg["version"], ".archive-sha256")


def pending_path(cfg):
    # Present from the first changed file until the daemon was (re)started on it.
    return os.path.join(cfg["install_dir"], ".restart-pending-" + cfg["launchd_label"])


def install_trusted(cfg):
    """False while install_dir is missing; raises when someone but root could redirect it."""
    try:
        trusted_dir(cfg["install_dir"])
    except FileNotFoundError:
        return False
    return True


# --- binary -----------------------------------------------------------------


def binary_current(cfg):
    root = (0, wheel())
    if not dir_state(os.path.join(cfg["install_dir"], cfg["version"]), root, 0o755):
        return False
    try:
        info = os.lstat(cfg["binary"])
        with open(marker_path(cfg)) as handle:
            marker = handle.read().strip()
    except FileNotFoundError:
        return False
    return (
        stat.S_ISREG(info.st_mode)
        and (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (0, wheel(), 0o755)
        and marker == cfg["archive_sha256"]
    )


def install_binary(cfg):
    root = (0, wheel())
    staging = tempfile.mkdtemp(prefix=".staging-", dir=cfg["install_dir"])
    try:
        archive = os.path.join(staging, "release.tar.gz")
        # curl uses the system trust store; the checksum decides, not TLS alone.
        subprocess.run(
            ["/usr/bin/curl", "-fsSL", "--proto", "=https", "--max-time", "900", "-o", archive, cfg["archive_url"]],
            check=True, capture_output=True, cwd="/", timeout=960,
        )
        digest = hashlib.sha256()
        with open(archive, "rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
        if digest.hexdigest() != cfg["archive_sha256"]:
            raise RuntimeError("Happy Agent release archive does not match archive_sha256")
        extracted = os.path.join(staging, "happy-agent")
        with tarfile.open(archive, "r:gz") as bundle:
            member = bundle.getmember(cfg["archive_member"])
            if not member.isfile():
                raise RuntimeError("Happy Agent release member is not a regular file")
            source = bundle.extractfile(member)
            with open(extracted, "wb") as out:
                shutil.copyfileobj(source, out)
        os.chown(extracted, *root)
        os.chmod(extracted, 0o755)
        run(["/usr/bin/codesign", "--verify", "--strict", extracted])
        version_dir = os.path.join(cfg["install_dir"], cfg["version"])
        ensure_dir(version_dir, root, 0o755)
        os.replace(extracted, cfg["binary"])
        write_file(marker_path(cfg), (cfg["archive_sha256"] + "\n").encode(), root, 0o644)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


# --- launchd ----------------------------------------------------------------


def launchd(cfg):
    result = run(["/bin/launchctl", "print", "system/" + cfg["launchd_label"]], check=False)
    if result.returncode == 0:
        return True, bool(re.search(r"^\s*state = running$", result.stdout, re.MULTILINE))
    if result.returncode == 113:
        return False, False
    raise RuntimeError("cannot determine launchd state of system/" + cfg["launchd_label"])


def bootout(cfg):
    run(["/bin/launchctl", "bootout", "system/" + cfg["launchd_label"]], check=False)
    for _ in range(60):
        if not launchd(cfg)[0]:
            return
        time.sleep(1)
    raise RuntimeError("Happy Agent LaunchDaemon did not unload")


# --- actions ----------------------------------------------------------------


def parts(cfg):
    user, root = ids(cfg), (0, wheel())
    hashes = cfg["hashes"]
    agent = json.loads(as_agent(cfg, AGENT_STATUS))
    config = agent["config"]
    installed = install_trusted(cfg)
    return {
        "binary": installed and binary_current(cfg),
        "config_dir": agent["Happy"] and agent["Happy/Config"],
        "config": config is not None and config == [hashes["config"], 0o600, True],
        "log_dir": dir_state(cfg["log_dir"], user, 0o700),
        "plist": file_state(cfg["plist_path"], hashes["plist"], root, 0o644),
        "ctl": installed and file_state(cfg["ctl"], hashes["ctl"], root, 0o755),
        "ctl_config": installed and file_state(ctl_config_path(cfg), hashes["ctl_config"], root, 0o644),
        "no_restart_pending": not os.path.lexists(pending_path(cfg)),
        # Without a reader no entry is published; one left from before goes.
        "no_stale_connection": bool(cfg.get("connection_reader")) or not os.path.lexists(cfg["connection_path"]),
    }


def current(cfg):
    if not os.path.isdir(cfg["home"]):
        raise RuntimeError("home %s is missing; deploy agent_user first" % cfg["home"])
    loaded, running = launchd(cfg)
    return all(parts(cfg).values()) and loaded and running


def apply(cfg, contents):
    user, root = ids(cfg), (0, wheel())
    for key, value in contents.items():
        if sha(value.encode()) != cfg["hashes"][key]:
            raise RuntimeError("stdin content %s does not match its planned hash" % key)
    state = parts(cfg)
    parent = trusted_dir(os.path.dirname(cfg["install_dir"]))
    ensure_dir(os.path.join(parent, os.path.basename(cfg["install_dir"])), root, 0o755)
    trusted_dir(cfg["install_dir"])
    restart = not (state["binary"] and state["config"] and state["no_restart_pending"])
    if restart:
        write_file(pending_path(cfg), b"", root, 0o600)
    if not state["binary"]:
        install_binary(cfg)
    if not (state["config"] and state["config_dir"]):
        as_agent(cfg, AGENT_WRITE, contents["config"].encode())
    log_parent = trusted_dir(os.path.dirname(cfg["log_dir"]))
    # The config keeps log_dir a happy-agent-* entry directly in /var/log: no overlap with
    # install_dir or /Library/LaunchDaemons is possible, and ensure_dir refuses a symlink.
    log_dir = os.path.join(log_parent, os.path.basename(cfg["log_dir"]))
    refuse_protected(cfg, log_dir)
    ensure_dir(log_dir, user, 0o700)
    if not state["ctl"]:
        write_file(cfg["ctl"], contents["ctl"].encode(), root, 0o755)
    if not state["ctl_config"]:
        write_file(ctl_config_path(cfg), contents["ctl_config"].encode(), root, 0o644)
    loaded, running = launchd(cfg)
    if not state["plist"]:
        if loaded:
            bootout(cfg)
            loaded = False
        trusted_dir(os.path.dirname(cfg["plist_path"]))
        write_file(cfg["plist_path"], contents["plist"].encode(), root, 0o644)
    if not loaded:
        run(["/bin/launchctl", "bootstrap", "system", cfg["plist_path"]])
        run(["/bin/launchctl", "enable", "system/" + cfg["launchd_label"]])
    elif restart or not running:
        # The daemon reads its config only at startup; SIGTERM shuts it down gracefully.
        run(["/bin/launchctl", "kickstart", "-k", "system/" + cfg["launchd_label"]])
    if os.path.lexists(pending_path(cfg)):
        os.unlink(pending_path(cfg))
    if not state["no_stale_connection"]:
        os.unlink(cfg["connection_path"])  # install_dir is resolved and validated above


def trusted_ctl(cfg):
    ctl = os.path.join(trusted_dir(cfg["install_dir"]), os.path.basename(cfg["ctl"]))
    for path in (ctl, ctl_config_path(cfg)):
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022 or write_acl(path):
            raise RuntimeError("%s must be a root-owned file nobody else can change" % path)
    return ctl


def run_ctl(cfg, ctl, *args):
    return subprocess.run(
        ["/usr/bin/python3", "-I", "-B", ctl, "--instance", cfg["launchd_label"], *args],
        text=True,
        capture_output=True,
        cwd="/",
        timeout=180,
    )


def verify(cfg):
    result = run_ctl(cfg, trusted_ctl(cfg), "health", "--wait", "120")
    sys.stdout.write(result.stdout)
    if result.returncode:
        raise RuntimeError("Happy Agent is not healthy: %s" % result.stderr.strip()[-400:])


def node_status(cfg):
    """`current` when the running daemon already has the configured node name.
    Anything else (no control tool or daemon yet, an unreadable answer) is
    `changed`, so the deploy sets the name after converging."""
    try:
        ctl = trusted_ctl(cfg)
    except (OSError, RuntimeError):
        return "changed"
    # The planned name: the installed control tool's config may still hold the
    # previous one, which the converge replaces only after this check.
    result = run_ctl(cfg, ctl, "node-name", "--check", "--name=" + cfg["node_name"])
    return "current" if result.returncode == 0 and result.stdout.strip() == "current" else "changed"


def set_node_name(cfg):
    result = run_ctl(cfg, trusted_ctl(cfg), "node-name")
    sys.stdout.write(result.stdout)
    if result.returncode:
        raise RuntimeError("setting the node name failed: %s" % result.stderr.strip()[-400:])


CONNECTION_KEYS = {"id", "name", "address", "port"}


def reader_ids(cfg):
    uid = pwd.getpwnam(cfg["connection_reader"]).pw_uid
    if uid == 0 or uid == ids(cfg)[0]:
        raise RuntimeError("connection_reader must be another account than root or the agent account")
    return uid, wheel()


def connection_entry(cfg):
    """The daemon's entry as the control tool prints it (`connection --json`, no token),
    refused unless id, name and port are the planned ones (the installed tool's config
    may still be the previous deploy's)."""
    result = run_ctl(cfg, trusted_ctl(cfg), "connection", "--json")
    if result.returncode:
        raise RuntimeError("reading the connection entry failed: %s" % result.stderr.strip()[-300:])
    lines = result.stdout.strip().splitlines()
    entry = json.loads(lines[-1]) if lines else None
    if not isinstance(entry, dict) or set(entry) != CONNECTION_KEYS:
        raise RuntimeError("the control tool printed no connection entry")
    planned = {"id": cfg["connection_id"], "name": cfg["connection_name"], "port": cfg["tailcat_port"]}
    if any(entry[key] != value for key, value in planned.items()):
        raise RuntimeError("the control tool's connection entry is not the planned one")
    return (json.dumps(entry, sort_keys=True) + "\n").encode()


def any_acl(path):
    """Whether ``path`` carries any macOS ACL entry (a read grant would expose it too)."""
    return len(run(["/bin/ls", "-lde", path]).stdout.splitlines()) > 1


def connection_file(cfg):
    """The entry's path below the validated install_dir; None while that is missing."""
    try:
        base = trusted_dir(cfg["install_dir"])
    except FileNotFoundError:
        return None
    return os.path.join(base, os.path.basename(cfg["connection_path"]))


def connection_status(cfg):
    """`current` when the published entry matches the daemon's planned entry (or, without
    a reader, none is published). Anything unreadable (no tool or daemon yet) is `changed`."""
    path = connection_file(cfg)
    if not cfg.get("connection_reader"):
        return "changed" if path and os.path.lexists(path) else "current"
    try:
        content = connection_entry(cfg)
        owner = reader_ids(cfg)
        current = path is not None and file_state(path, sha(content), owner, 0o400) and not any_acl(path)
    except (OSError, KeyError, RuntimeError, ValueError):
        return "changed"
    return "current" if current else "changed"


def publish_connection(cfg):
    path = connection_file(cfg)
    if not cfg.get("connection_reader"):
        if path and os.path.lexists(path):
            os.unlink(path)
        return
    if path is None:
        raise RuntimeError("install_dir %s is missing" % cfg["install_dir"])
    content, owner = connection_entry(cfg), reader_ids(cfg)
    # A root-only staging directory, its ACL (inherited from install_dir) cleared
    # before the file exists: nobody else can open the file while it is written.
    staging = tempfile.mkdtemp(prefix=".staging-connection-", dir=os.path.dirname(path))
    try:
        run(["/bin/chmod", "-N", staging])
        os.chmod(staging, 0o700)
        temporary = os.path.join(staging, "entry")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
        with os.fdopen(descriptor, "wb") as handle:
            os.fchown(handle.fileno(), *owner)
            os.fchmod(handle.fileno(), 0o400)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        run(["/bin/chmod", "-N", temporary])
        os.replace(temporary, path)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def disabled_current(cfg):
    entry = connection_file(cfg)
    return (
        not os.path.lexists(cfg["plist_path"])
        and not (entry and os.path.lexists(entry))
        and not launchd(cfg)[0]
    )


def disable(cfg):
    if launchd(cfg)[0]:
        bootout(cfg)
    if os.path.lexists(cfg["plist_path"]):
        os.unlink(cfg["plist_path"])
    entry = connection_file(cfg)  # below the validated install_dir only
    if entry and os.path.lexists(entry):
        os.unlink(entry)


def main():
    action = sys.argv[1]
    cfg = json.loads(base64.b64decode(sys.argv[2]))
    if platform.system() != "Darwin" or os.geteuid() != 0:
        raise RuntimeError("happy_agent requires Darwin and a privileged connection")
    if action in ("status", "apply", "verify", "node-status", "node-name", "connection-status", "connection-publish"):
        cfg = resolved(cfg)
    if action == "status":
        print("current" if current(cfg) else "changed")
    elif action == "apply":
        apply(cfg, json.loads(sys.stdin.readline()))
    elif action == "verify":
        verify(cfg)
    elif action == "node-status":
        print(node_status(cfg))
    elif action == "node-name":
        set_node_name(cfg)
    elif action == "connection-status":
        print(connection_status(cfg))
    elif action == "connection-publish":
        publish_connection(cfg)
    elif action == "disabled-status":
        print("current" if disabled_current(cfg) else "changed")
    elif action == "disable":
        disable(cfg)
    else:
        raise ValueError("unknown happy_agent operation")


if __name__ == "__main__":
    main()
