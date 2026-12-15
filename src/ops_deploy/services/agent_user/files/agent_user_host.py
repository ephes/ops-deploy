"""Standalone macOS convergence for the agent account; Python 3.9+, stdlib only.

status and verify are read-only. apply converges the group, the user record,
the home directory, the owner's private paths and the root-owned isolation
check. Nothing the agent account owns is ever opened by following a symlink.
"""

import base64
import grp
import json
import os
import platform
import plistlib
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

NO_FOLLOW = os.O_NOFOLLOW | os.O_CLOEXEC


def run(args, check=True, cwd="/"):
    result = subprocess.run(args, text=True, capture_output=True, cwd=cwd)
    if check and result.returncode:
        raise RuntimeError("agent user command failed: %s: %s" % (args[0], result.stderr.strip()))
    return result


def record(kind, name):
    result = run(["/usr/bin/dscl", "-plist", ".", "-read", "/%s/%s" % (kind, name)], check=False)
    if result.returncode:
        if "eDSRecordNotFound" in result.stderr:
            return None
        raise RuntimeError("cannot inspect %s record %s" % (kind, name))
    values = plistlib.loads(result.stdout.encode())
    return {key.rsplit(":", 1)[-1]: [str(v) for v in value] for key, value in values.items()}


def first(rec, key):
    values = (rec or {}).get(key) or []
    return values[0] if values else None


def ids_in_use(kind, attribute):
    listed = run(["/usr/bin/dscl", ".", "-list", "/" + kind, attribute]).stdout
    found = {}
    for line in listed.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[-1].lstrip("-").isdigit():
            found.setdefault(int(parts[-1]), []).append(parts[0])
    return found


def hidden_users():
    path = Path("/Library/Preferences/com.apple.loginwindow.plist")
    if not path.exists():
        return []
    with path.open("rb") as handle:
        values = plistlib.load(handle).get("HiddenUsersList", [])
    return values if isinstance(values, list) else []


def processes_of(uid):
    result = run(["/bin/ps", "-axo", "uid="], check=False)
    return [line for line in result.stdout.split() if line.strip() == str(uid)]


def desired_user(cfg):
    return {
        "UniqueID": str(cfg["uid"]),
        "PrimaryGroupID": str(cfg["gid"]),
        "NFSHomeDirectory": cfg["home"],
        "UserShell": cfg["shell"],
        "RealName": cfg["real_name"],
        "IsHidden": "1",
        "Password": "*",
    }


# --- group and user -------------------------------------------------------


def group_current(cfg):
    group = record("Groups", cfg["group"])
    return group is not None and first(group, "PrimaryGroupID") == str(cfg["gid"])


def ensure_group(cfg):
    owners = ids_in_use("Groups", "PrimaryGroupID").get(cfg["gid"], [])
    if any(name != cfg["group"] for name in owners):
        raise RuntimeError("gid %d belongs to another group" % cfg["gid"])
    group = record("Groups", cfg["group"])
    if group is None:
        run(["/usr/sbin/dseditgroup", "-o", "create", "-i", str(cfg["gid"]), "-r", cfg["real_name"], cfg["group"]])
    elif first(group, "PrimaryGroupID") != str(cfg["gid"]):
        run(["/usr/sbin/dseditgroup", "-o", "edit", "-i", str(cfg["gid"]), cfg["group"]])


def memberships(cfg):
    """Forbidden groups that list the user explicitly."""
    found = []
    for name in cfg["forbidden_groups"]:
        group = record("Groups", name)
        if group and cfg["user"] in (group.get("GroupMembership") or []):
            found.append(name)
    return found


def user_current(cfg):
    user = record("Users", cfg["user"])
    if user is None:
        return False
    if any(first(user, key) != value for key, value in desired_user(cfg).items()):
        return False
    return "AuthenticationAuthority" not in user and cfg["user"] in hidden_users() and not memberships(cfg)


def ensure_user(cfg):
    owners = ids_in_use("Users", "UniqueID").get(cfg["uid"], [])
    if any(name != cfg["user"] for name in owners):
        raise RuntimeError("uid %d belongs to another user" % cfg["uid"])
    user = record("Users", cfg["user"])
    if user is not None:
        current = first(user, "UniqueID")
        if current is not None and current != str(cfg["uid"]):
            if cfg.get("replace_uid") is None or current != str(cfg["replace_uid"]):
                raise RuntimeError("user %s exists with an unexpected UID; set replace_uid to renumber it" % cfg["user"])
            if processes_of(current):
                raise RuntimeError("processes still run as UID %s; move them to their own account first" % current)
    else:
        run(["/usr/bin/dscl", ".", "-create", "/Users/" + cfg["user"]])
        user = {}
    if cfg["user"] not in hidden_users():
        run([
            "/usr/bin/defaults", "write", "/Library/Preferences/com.apple.loginwindow.plist",
            "HiddenUsersList", "-array-add", cfg["user"],
        ])
    for key, value in desired_user(cfg).items():
        if first(user, key) != value:
            run(["/usr/bin/dscl", ".", "-create", "/Users/" + cfg["user"], key, value])
    if "AuthenticationAuthority" in user:
        # No password and no other way to log in interactively.
        run(["/usr/bin/dscl", ".", "-delete", "/Users/" + cfg["user"], "AuthenticationAuthority"])
    for name in memberships(cfg):
        run(["/usr/sbin/dseditgroup", "-o", "edit", "-d", cfg["user"], "-t", "user", name])


# --- home -----------------------------------------------------------------


def _real_dir(path, uid, gid):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        raise RuntimeError("%s is not a real directory" % path)
    return (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (uid, gid, 0o700)


def home_current(cfg):
    home = cfg["home"]
    if not _real_dir(home, cfg["uid"], cfg["gid"]):
        return False
    for rel in cfg["home_dirs"]:
        if not _real_dir(os.path.join(home, rel), cfg["uid"], cfg["gid"]):
            return False
    return all(os.path.lexists(os.path.join(home, rel)) for rel in cfg["seeds"])


def archive_home(cfg):
    home, archive = cfg["home"], cfg.get("legacy_home_archive")
    info = os.lstat(home)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise RuntimeError("%s is not a real directory" % home)
    if info.st_uid == cfg["uid"]:
        return
    if not archive:
        raise RuntimeError("%s belongs to UID %d; set legacy_home_archive to move it aside" % (home, info.st_uid))
    if os.path.lexists(archive):
        raise RuntimeError("legacy_home_archive %s already exists" % archive)
    # Root-only first, then move: no window in which the old tree is open.
    # chmod -N drops the home's ACL (macOS sets "everyone deny delete").
    run(["/bin/chmod", "-N", home])
    os.chown(home, 0, 0)
    os.chmod(home, 0o700)
    os.rename(home, archive)


def make_dir(path, uid, gid):
    if not os.path.lexists(path):
        os.mkdir(path, 0o700)
    if _real_dir(path, uid, gid) is False:
        os.lchown(path, uid, gid)
        os.chmod(path, 0o700)


def ensure_home(cfg):
    uid, gid, home = cfg["uid"], cfg["gid"], cfg["home"]
    if os.path.lexists(home):
        archive_home(cfg)
    make_dir(home, uid, gid)
    for rel in sorted(set(cfg["home_dirs"]) | {os.path.dirname(r) for r in cfg["seeds"] if os.path.dirname(r)}):
        current = home
        for part in rel.split("/"):
            current = os.path.join(current, part)
            make_dir(current, uid, gid)
    for rel, content in sorted(cfg["seeds"].items()):
        target = os.path.join(home, rel)
        try:
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NO_FOLLOW, 0o600)
        except FileExistsError:
            continue  # the agent's own file (or link) now; never replaced
        with os.fdopen(fd, "w") as handle:
            handle.write(content)
            os.fchown(handle.fileno(), uid, gid)


# --- the owner's side -------------------------------------------------------


def private_changes(cfg):
    changes = []
    for path in cfg["owner_private_paths"]:
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode):
            continue
        mode = stat.S_IMODE(info.st_mode)
        if mode & 0o077:
            changes.append((path, mode & ~0o077))
    return changes


def tighten_private(cfg):
    for path, mode in private_changes(cfg):
        os.lchmod(path, mode) if hasattr(os, "lchmod") else os.chmod(path, mode)


# --- isolation check --------------------------------------------------------


def check_path(cfg):
    return os.path.join(cfg["check_dir"], "isolation-check")


def check_current(cfg):
    target = check_path(cfg)
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode):
        return False
    with open(target, "rb") as handle:
        same = handle.read() == cfg["check_source"].encode()
    return same and (info.st_uid, stat.S_IMODE(info.st_mode)) == (0, 0o755)


def install_check(cfg):
    wheel = grp.getgrnam("wheel").gr_gid
    directory = cfg["check_dir"]
    os.makedirs(directory, mode=0o755, exist_ok=True)
    for parent in [directory, *[str(p) for p in Path(directory).parents if str(p) != "/"]]:
        info = os.lstat(parent)
        if stat.S_ISLNK(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError("%s must be a root-owned directory not writable by others" % parent)
    os.chown(directory, 0, wheel)
    os.chmod(directory, 0o755)
    descriptor, temporary = tempfile.mkstemp(prefix=".isolation-check-", dir=directory)
    try:
        with os.fdopen(descriptor, "w") as handle:
            handle.write(cfg["check_source"])
            os.fchown(handle.fileno(), 0, wheel)
            os.fchmod(handle.fileno(), 0o755)
        os.replace(temporary, check_path(cfg))
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def check_config(cfg):
    keys = ("user", "owner", "owner_home", "probe_paths", "keychain_services", "write_probe_dir", "forbidden_groups")
    return base64.b64encode(json.dumps({key: cfg[key] for key in keys}).encode()).decode()


def verify(cfg):
    """Run the check as the agent user in its own launchd (Background) context."""
    result = run(
        [
            "/bin/launchctl", "asuser", str(cfg["uid"]),
            "/usr/bin/sudo", "-n", "-u", cfg["user"],
            "/usr/bin/env", "-i", "HOME=" + cfg["home"], "USER=" + cfg["user"], "LOGNAME=" + cfg["user"],
            "SHELL=" + cfg["shell"], "PATH=/usr/bin:/bin:/usr/sbin:/sbin",
            "/usr/bin/python3", "-I", "-B", check_path(cfg), check_config(cfg),
        ],
        check=False,
        cwd="/",
    )
    sys.stdout.write(result.stdout)
    if result.returncode:
        raise RuntimeError("agent isolation check failed: %s" % (result.stderr.strip() or "see FAIL lines"))


# --- actions ----------------------------------------------------------------


def current(cfg):
    return (
        group_current(cfg)
        and user_current(cfg)
        and home_current(cfg)
        and not private_changes(cfg)
        and check_current(cfg)
    )


def apply(cfg):
    ensure_group(cfg)
    ensure_user(cfg)
    ensure_home(cfg)
    tighten_private(cfg)
    install_check(cfg)


def main():
    action = sys.argv[1]
    cfg = json.loads(base64.b64decode(sys.argv[2]))
    if platform.system() != "Darwin" or os.geteuid() != 0:
        raise RuntimeError("agent_user requires Darwin and a privileged connection")
    if action == "status":
        print("current" if current(cfg) else "changed")
    elif action == "apply":
        apply(cfg)
    elif action == "verify":
        verify(cfg)
    else:
        raise ValueError("unknown agent_user operation")


if __name__ == "__main__":
    main()
