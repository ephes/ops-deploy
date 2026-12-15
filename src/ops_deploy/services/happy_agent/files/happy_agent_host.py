"""Standalone macOS convergence for a Happy Agent LaunchDaemon; Python 3.9+, stdlib only.

status, disabled-status and verify are read-only. apply reads the rendered
files (the daemon config holds the API token) as JSON on stdin; nothing secret
is ever in argv or printed. The binary is a pinned, checksum-verified release
installed root-owned; the daemon runs as the unprivileged account.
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
    return pwd.getpwnam(cfg["user"]).pw_uid, grp.getgrnam(cfg["group"]).gr_gid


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
    return same and (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (owner[0], owner[1], mode)


def dir_state(path, owner, mode):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        raise RuntimeError("%s is not a real directory" % path)
    return (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (owner[0], owner[1], mode)


def ensure_dir(path, owner, mode):
    if not os.path.lexists(path):
        os.mkdir(path, mode)
    if not dir_state(path, owner, mode):
        os.lchown(path, *owner)
        os.chmod(path, mode)


def root_parents(path):
    current = os.path.dirname(path)
    while current not in ("", "/"):
        info = os.lstat(current)
        if stat.S_ISLNK(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError("%s must be a root-owned directory not writable by others" % current)
        current = os.path.dirname(current)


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


def config_dir(cfg):
    return os.path.join(cfg["home"], "Happy", "Config")


def config_path(cfg):
    return os.path.join(config_dir(cfg), "happy.toml")


def ctl_config_path(cfg):
    return os.path.join(cfg["install_dir"], cfg["launchd_label"] + ".json")


def marker_path(cfg):
    return os.path.join(cfg["install_dir"], cfg["version"], ".archive-sha256")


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
    return {
        "binary": binary_current(cfg),
        "config_dir": dir_state(os.path.join(cfg["home"], "Happy"), user, 0o700)
        and dir_state(config_dir(cfg), user, 0o700),
        "config": file_state(config_path(cfg), hashes["config"], user, 0o600),
        "log_dir": dir_state(cfg["log_dir"], user, 0o700),
        "plist": file_state(cfg["plist_path"], hashes["plist"], root, 0o644),
        "ctl": file_state(cfg["ctl"], hashes["ctl"], root, 0o755),
        "ctl_config": file_state(ctl_config_path(cfg), hashes["ctl_config"], root, 0o644),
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
    os.makedirs(cfg["install_dir"], mode=0o755, exist_ok=True)
    root_parents(os.path.join(cfg["install_dir"], "x"))
    ensure_dir(cfg["install_dir"], root, 0o755)
    if not state["binary"]:
        install_binary(cfg)
    home_info = os.lstat(cfg["home"])
    if stat.S_ISLNK(home_info.st_mode) or home_info.st_uid != user[0]:
        raise RuntimeError("home %s must be a real directory of %s" % (cfg["home"], cfg["user"]))
    ensure_dir(os.path.join(cfg["home"], "Happy"), user, 0o700)
    ensure_dir(config_dir(cfg), user, 0o700)
    if not state["config"]:
        write_file(config_path(cfg), contents["config"].encode(), user, 0o600)
    root_parents(os.path.join(cfg["log_dir"], "x"))
    ensure_dir(cfg["log_dir"], user, 0o700)
    if not state["ctl"]:
        write_file(cfg["ctl"], contents["ctl"].encode(), root, 0o755)
    if not state["ctl_config"]:
        write_file(ctl_config_path(cfg), contents["ctl_config"].encode(), root, 0o644)
    loaded, running = launchd(cfg)
    if not state["plist"]:
        if loaded:
            bootout(cfg)
            loaded = False
        root_parents(cfg["plist_path"])
        write_file(cfg["plist_path"], contents["plist"].encode(), root, 0o644)
    if not loaded:
        run(["/bin/launchctl", "bootstrap", "system", cfg["plist_path"]])
        run(["/bin/launchctl", "enable", "system/" + cfg["launchd_label"]])
    elif not (state["binary"] and state["config"]) or not running:
        # The daemon reads its config only at startup; SIGTERM shuts it down gracefully.
        run(["/bin/launchctl", "kickstart", "-k", "system/" + cfg["launchd_label"]])


def verify(cfg):
    result = subprocess.run(
        ["/usr/bin/python3", "-I", "-B", cfg["ctl"], "--instance", cfg["launchd_label"], "health", "--wait", "120"],
        text=True,
        capture_output=True,
        cwd="/",
        timeout=180,
    )
    sys.stdout.write(result.stdout)
    if result.returncode:
        raise RuntimeError("Happy Agent is not healthy: %s" % result.stderr.strip()[-400:])


def disabled_current(cfg):
    return not os.path.lexists(cfg["plist_path"]) and not launchd(cfg)[0]


def disable(cfg):
    if launchd(cfg)[0]:
        bootout(cfg)
    if os.path.lexists(cfg["plist_path"]):
        os.unlink(cfg["plist_path"])


def main():
    action = sys.argv[1]
    cfg = json.loads(base64.b64decode(sys.argv[2]))
    if platform.system() != "Darwin" or os.geteuid() != 0:
        raise RuntimeError("happy_agent requires Darwin and a privileged connection")
    if action == "status":
        print("current" if current(cfg) else "changed")
    elif action == "apply":
        apply(cfg, json.loads(sys.stdin.readline()))
    elif action == "verify":
        verify(cfg)
    elif action == "disabled-status":
        print("current" if disabled_current(cfg) else "changed")
    elif action == "disable":
        disable(cfg)
    else:
        raise ValueError("unknown happy_agent operation")


if __name__ == "__main__":
    main()
