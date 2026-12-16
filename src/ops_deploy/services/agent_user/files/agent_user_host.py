"""Standalone macOS convergence for the agent account; Python 3.9+, stdlib only.

status and verify are read-only. apply converges the group, the user record,
the home directory, the owner's private paths, the orphaned paths of deleted
accounts and the root-owned isolation check, and ends the account's processes
that still hold a forbidden group (a macOS update can reset the primary group
to staff). Root creates only the home directory itself (in a root-owned parent);
everything below it is created by a child that runs as the account, so the
kernel checks those paths as the account.
"""

import base64
import ctypes
import grp
import json
import os
import platform
import pwd
import plistlib
import re
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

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
    if result.returncode or not result.stdout.strip():
        raise RuntimeError("cannot list processes to check UID %s" % uid)
    return [line for line in result.stdout.split() if line.strip() == str(uid)]


# struct kinfo_proc (sys/sysctl.h, LP64 macOS on arm64 and x86_64): 648 bytes;
# kp_proc.p_starttime (timeval) at 0, kp_proc.p_pid at 40,
# kp_eproc.e_pcred.p_ruid at 392, p_rgid/p_svgid at 400/404,
# kp_eproc.e_ucred.cr_uid/cr_ngroups/cr_groups at 420/424/428 (cr_groups[0]
# is the effective GID).
KINFO_PROC = {"size": 648, "pid": 40, "ruid": 392, "rgid": 400, "svgid": 404, "uid": 420, "ngroups": 424, "groups": 428}


def credentials(pid):
    """(set of UIDs, set of GIDs, start time) of a running process: its
    effective and real UID (a setuid program the account started keeps its real
    UID), its effective, real and saved GID and the supplementary list the
    kernel keeps; the start time tells a reused PID apart. None when the process
    is gone."""
    libc = ctypes.CDLL(None, use_errno=True)
    mib = (ctypes.c_int * 4)(1, 14, 1, pid)  # CTL_KERN, KERN_PROC, KERN_PROC_PID
    buf = ctypes.create_string_buffer(KINFO_PROC["size"] * 2)
    size = ctypes.c_size_t(len(buf))
    if libc.sysctl(mib, 4, buf, ctypes.byref(size), None, 0):
        raise RuntimeError("cannot read the credentials of process %d" % pid)
    if size.value == 0:
        return None
    raw = buf.raw[: size.value]
    layout = KINFO_PROC
    ngroups = struct.unpack_from("h", raw, layout["ngroups"])[0]
    if size.value != layout["size"] or struct.unpack_from("i", raw, layout["pid"])[0] != pid or not 0 < ngroups <= 16:
        raise RuntimeError("unexpected kinfo_proc layout; cannot check process credentials")
    gids = set(struct.unpack_from("%dI" % ngroups, raw, layout["groups"]))
    gids.update(struct.unpack_from("2I", raw, layout["rgid"]))
    uids = {struct.unpack_from("I", raw, layout["uid"])[0], struct.unpack_from("I", raw, layout["ruid"])[0]}
    return uids, gids, struct.unpack_from("qi", raw, 0)


def pids_of(uid):
    """PIDs whose effective or real UID is ``uid``."""
    result = run(["/bin/ps", "-axo", "pid=,uid=,ruid="], check=False)
    if result.returncode or not result.stdout.strip():
        raise RuntimeError("cannot list processes to check UID %s" % uid)
    pids = []
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) == 3 and str(uid) in parts[1:] and parts[0].isdigit():
            pids.append(int(parts[0]))
    return pids


def forbidden_gids(cfg):
    """The GIDs of forbidden_groups as the directory resolves them (aliases included)."""
    found = set()
    for name in cfg["forbidden_groups"]:
        try:
            found.add(grp.getgrnam(name).gr_gid)
        except KeyError:
            pass
    return found


def _stale(cfg, forbidden, pid):
    """The process's identity (pid, start time) while it runs as the account
    (effective or real UID) and holds a forbidden GID, else None."""
    creds = credentials(pid)
    if creds is not None and cfg["uid"] in creds[0] and creds[1] & forbidden:
        return pid, creds[2]
    return None


def stale_processes(cfg):
    """Processes of the account that still hold a forbidden group (granted while
    the record said so, e.g. after a macOS update reset the primary group to
    staff): a fixed record does not change a running process's credentials.
    A list of (pid, start time)."""
    forbidden = forbidden_gids(cfg)
    found = []
    for pid in pids_of(cfg["uid"]):
        ident = _stale(cfg, forbidden, pid)
        if ident is not None:
            found.append(ident)
    return found


def _pids(idents):
    return " ".join(str(pid) for pid, _ in idents)


def end_stale_processes(cfg, grace=30.0, poll=0.5, settle=12.0):
    """SIGTERM, then SIGKILL, every process of the account with a forbidden group;
    each target's identity (start time), UID and groups are read again right
    before its signal (this narrows, but cannot close, the window in which a
    PID is reused). launchd restarts its jobs with the corrected groups; a job
    it restarts after an empty scan is caught by a second scan ``settle``
    seconds later (launchd's default restart throttle is 10 s; a bounded
    check, not a guarantee), and gets the phase's signal even past its
    deadline. Refuses when such processes keep appearing."""
    # The membership cache must forget the old primary group before launchd respawns.
    run(["/usr/bin/dscacheutil", "-flushcache"])
    run(["/usr/bin/dsmemberutil", "flushcache"])
    forbidden = forbidden_gids(cfg)
    if not stale_processes(cfg):
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        deadline = time.monotonic() + grace
        signalled = set()
        overtime = False
        while True:
            for ident in stale_processes(cfg):
                if ident in signalled or _stale(cfg, forbidden, ident[0]) != ident:
                    continue
                try:
                    os.kill(ident[0], sig)
                except ProcessLookupError:
                    pass
                signalled.add(ident)
            time.sleep(poll)
            if not stale_processes(cfg):
                time.sleep(settle)
                if not stale_processes(cfg):
                    return
                if not overtime:  # a job restarted during the settle wait: signal it once more
                    overtime = True
                    continue
            if time.monotonic() >= deadline:
                break
    raise RuntimeError(
        "processes of %s still hold one of %s: %s"
        % (cfg["user"], ", ".join(cfg["forbidden_groups"]), _pids(stale_processes(cfg)))
    )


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
    """Forbidden groups that list the user explicitly, by short name or by GeneratedUID."""
    guid = first(record("Users", cfg["user"]), "GeneratedUID")
    found = []
    for name in cfg["forbidden_groups"]:
        group = record("Groups", name)
        if group and (
            cfg["user"] in (group.get("GroupMembership") or [])
            or (guid is not None and guid in (group.get("GroupMembers") or []))
        ):
            found.append(name)
    return found


def user_current(cfg):
    user = record("Users", cfg["user"])
    if user is None:
        return False
    if any(first(user, key) != value for key, value in desired_user(cfg).items()):
        return False
    return "AuthenticationAuthority" not in user and cfg["user"] in hidden_users() and not memberships(cfg)


def renumber_precheck(cfg):
    """Refuse before anything changes while the record to renumber still has processes."""
    user = record("Users", cfg["user"])
    current = first(user, "UniqueID")
    if current is not None and current != str(cfg["uid"]) and current == str(cfg.get("replace_uid")):
        if processes_of(current):
            raise RuntimeError("processes still run as UID %s; move them to their own account first" % current)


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

ACL_WRITE = re.compile(r"\ballow\b.*\b(write|append|add_file|add_subdirectory|delete|delete_child|writeattr|writeextattr|writesecurity|chown)\b")


def acl_lines(path):
    """The ACL entries macOS's ls -lde prints under the path (none elsewhere)."""
    if sys.platform != "darwin":
        return []
    return run(["/bin/ls", "-lde", path]).stdout.splitlines()[1:]


def root_parent(path):
    """Refuse unless every directory above ``path`` is a real root-owned directory
    without group/other write bits or a write ACL: nobody else can swap ``path``."""
    current = os.path.dirname(os.path.normpath(path))
    while True:
        info = os.lstat(current)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError("%s must be a real root-owned directory not writable by others" % current)
        listing = acl_lines(current)
        if any(ACL_WRITE.search(line) for line in listing):
            raise RuntimeError("%s has an ACL that lets others change it" % current)
        parent = os.path.dirname(current)
        if parent == current:  # "/" and "//" alike
            return
        current = parent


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
    root_parent(archive)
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


# Runs as the account (sudo -u, env -i): its directories and seed files.
AGENT_SEED = r"""
import json, os, stat, sys
plan = json.load(sys.stdin)
home = os.environ["HOME"]
for rel in plan["dirs"]:
    current = home
    for part in rel.split("/"):
        current = os.path.join(current, part)
        try:
            os.mkdir(current, 0o700)
        except FileExistsError:
            pass
        if not stat.S_ISDIR(os.lstat(current).st_mode):
            sys.exit("%s is not a real directory" % current)
        os.chmod(current, 0o700)
for rel, content in sorted(plan["seeds"].items()):
    try:
        fd = os.open(os.path.join(home, rel), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        continue  # the account's own file (or link) now; never replaced
    with os.fdopen(fd, "w") as handle:
        handle.write(content)
"""


def as_account(cfg, code, data):
    result = subprocess.run(
        [
            "/usr/bin/sudo", "-n", "-u", cfg["user"], "/usr/bin/env", "-i", "HOME=" + cfg["home"],
            "USER=" + cfg["user"], "PATH=/usr/bin:/bin", "/usr/bin/python3", "-I", "-B", "-c", code,
        ],
        input=data, text=True, capture_output=True, cwd="/",
    )
    if result.returncode:
        raise RuntimeError("account-side step failed: %s" % result.stderr.strip()[-300:])


def ensure_home(cfg):
    uid, gid, home = cfg["uid"], cfg["gid"], cfg["home"]
    root_parent(home)  # root creates and fixes the home itself: its parents must be root's
    if os.path.lexists(home):
        archive_home(cfg)
    # The home's parent (/Users) is root-owned: root may create and fix the home itself.
    make_dir(home, uid, gid)
    dirs = sorted(set(cfg["home_dirs"]) | {os.path.dirname(r) for r in cfg["seeds"] if os.path.dirname(r)})
    as_account(cfg, AGENT_SEED, json.dumps({"dirs": dirs, "seeds": cfg["seeds"]}))


# --- the owner's side -------------------------------------------------------


def _ancestors_trusted(path, owner_uid):
    """False when a directory of ``path`` is missing (nothing to tighten). Refuse
    when one is a symlink, belongs to anyone but root or the owner, or lets other
    accounts write (group/other bits or an allow-write ACL): chmod must hit the
    named object, and no third account can swap a directory on the way."""
    parents = []
    current = os.path.dirname(os.path.normpath(path))
    while True:
        parents.append(current)
        parent = os.path.dirname(current)
        if parent == current:  # "/" and "//" alike
            break
        current = parent
    for current in reversed(parents):  # from the root down
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            return False
        if stat.S_ISLNK(info.st_mode):
            raise RuntimeError("owner path %s runs through the symlink %s" % (path, current))
        if info.st_uid not in (0, owner_uid):
            raise RuntimeError("owner path %s runs through %s of UID %d" % (path, current, info.st_uid))
        if info.st_mode & 0o022 and not (info.st_mode & stat.S_ISVTX and info.st_uid == 0):
            raise RuntimeError("owner path %s runs through %s, writable by others" % (path, current))
        listing = acl_lines(current)
        if any(ACL_WRITE.search(line) for line in listing):
            raise RuntimeError("owner path %s runs through %s, which an ACL lets others change" % (path, current))
    return True


def private_changes(cfg):
    changes = []
    owner_uid = pwd.getpwnam(cfg["owner"]).pw_uid
    for path in cfg["owner_private_paths"]:
        if not _ancestors_trusted(path, owner_uid):
            continue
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
        root_parent(target)
    except (OSError, RuntimeError):
        return False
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
    # Created one component at a time, each only below a parent already checked.
    current = "/"
    for part in [p for p in directory.split("/") if p]:
        current = os.path.join(current, part)
        root_parent(current)
        if not os.path.lexists(current):
            os.mkdir(current, 0o755)
            os.chown(current, 0, wheel)
    root_parent(os.path.join(directory, "isolation-check"))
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
    # Only a root-owned script below root-owned, unwritable directories counts.
    root_parent(check_path(cfg))
    if not check_current(cfg):
        raise RuntimeError("the isolation check at %s is not the deployed root-owned script" % check_path(cfg))
    # The account's sudo policy as root sees it (no listing password involved).
    policy = run(["/usr/bin/sudo", "-n", "-l", "-U", cfg["user"]], check=False)
    if "is not allowed to run sudo" not in policy.stdout + policy.stderr:
        raise RuntimeError("sudoers grants %s commands; the agent account must have none" % cfg["user"])
    print("PASS sudoers grants %s nothing (sudo -l -U as root)" % cfg["user"])
    primary = first(record("Users", cfg["user"]), "PrimaryGroupID")
    if primary != str(cfg["gid"]):
        raise RuntimeError("the primary group of %s is %s, not %d" % (cfg["user"], primary, cfg["gid"]))
    print("PASS primary group of %s is %s (%d)" % (cfg["user"], cfg["group"], cfg["gid"]))
    stale = stale_processes(cfg)
    if stale:
        raise RuntimeError(
            "processes of %s still hold one of %s: %s"
            % (cfg["user"], ", ".join(cfg["forbidden_groups"]), _pids(stale))
        )
    print("PASS no running process of %s holds %s" % (cfg["user"], ", ".join(cfg["forbidden_groups"])))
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


# --- orphaned paths of deleted accounts -------------------------------------


def _has_account(uid, known):
    if uid not in known:
        try:
            pwd.getpwuid(uid)
            known[uid] = True
        except KeyError:
            known[uid] = False
    return known[uid]


def _raise(error):
    raise error


def _orphaned(info, dev, known):
    return info.st_dev == dev and not _has_account(info.st_uid, known)


def foreign_entries(path):
    """None for a missing path; else every entry (the directory included) that
    belongs to an existing account or lies on another file system. A directory
    that is itself a mount point counts as foreign."""
    try:
        top = os.lstat(path)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(top.st_mode) or not stat.S_ISDIR(top.st_mode):
        raise RuntimeError("orphaned path %s is not a real directory" % path)
    dev = os.lstat(os.path.dirname(os.path.normpath(path))).st_dev
    known, foreign = {}, []
    for parent, dirs, names in os.walk(path, onerror=_raise):
        entries = [parent] if parent == path else []
        entries += [os.path.join(parent, name) for name in dirs + names]
        for entry in entries:
            info = os.lstat(entry)
            if not _orphaned(info, dev, known):
                foreign.append(entry)
    return foreign


def _delete_below(dir_fd, dev, label):
    """Delete everything below an open directory, checking each entry again
    right before it goes; nothing is followed, nothing foreign is touched."""
    for entry in list(os.scandir(dir_fd)):
        info = os.stat(entry.name, dir_fd=dir_fd, follow_symlinks=False)
        where = os.path.join(label, entry.name)
        if not _orphaned(info, dev, {}):  # no cached lookup: checked as it goes
            raise RuntimeError("orphaned path changed during the cleanup: %s belongs to an existing account" % where)
        if stat.S_ISDIR(info.st_mode):
            fd = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
            try:
                opened = os.fstat(fd)
                if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                    raise RuntimeError("orphaned path changed during the cleanup: %s" % where)
                _delete_below(fd, dev, where)
            finally:
                os.close(fd)
            os.rmdir(entry.name, dir_fd=dir_fd)
        else:
            os.unlink(entry.name, dir_fd=dir_fd)


def orphans_current(cfg):
    return not any(os.path.lexists(path) for path in cfg["orphaned_paths"])


def remove_orphans(cfg):
    """Check every path first; delete only when all of them are clean."""
    targets = []
    for path in cfg["orphaned_paths"]:
        if not os.path.lexists(path):
            continue
        root_parent(path)
        foreign = foreign_entries(path)
        if foreign:
            raise RuntimeError(
                "orphaned path %s holds %d entries of existing accounts or other file systems, e.g. %s"
                % (path, len(foreign), foreign[0])
            )
        info = os.lstat(path)
        targets.append((path, info.st_dev, info.st_ino))
    # A process that can still change a tree (one left running under the
    # deleted UID) can only move in what it may already delete itself: a
    # rename needs write access to the source directory, and unlinking a hard
    # link removes only that name. Every entry is checked again right before
    # it goes, and nothing is followed.
    for path, dev, ino in targets:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino) != (dev, ino) or _has_account(opened.st_uid, {}):
                raise RuntimeError("orphaned path %s changed during the cleanup" % path)
            _delete_below(fd, dev, path)
            if _has_account(os.fstat(fd).st_uid, {}):
                raise RuntimeError("orphaned path %s changed during the cleanup" % path)
        finally:
            os.close(fd)
        os.rmdir(path)


def current(cfg):
    return (
        group_current(cfg)
        and user_current(cfg)
        and home_current(cfg)
        and not private_changes(cfg)
        and orphans_current(cfg)
        and check_current(cfg)
        and not stale_processes(cfg)
    )


def refuse_forbidden_group(cfg):
    """Before any change or signal: neither the configured gid nor the managed
    group as it exists now (a forbidden name may be an alias of it) may be a
    forbidden group."""
    forbidden = forbidden_gids(cfg)
    if cfg["gid"] in forbidden:
        raise RuntimeError("gid %d is one of the forbidden groups" % cfg["gid"])
    current = first(record("Groups", cfg["group"]), "PrimaryGroupID")
    if current is not None and current.lstrip("-").isdigit() and int(current) in forbidden:
        raise RuntimeError("group %s is one of the forbidden groups (GID %s)" % (cfg["group"], current))


def apply(cfg):
    refuse_forbidden_group(cfg)
    renumber_precheck(cfg)
    ensure_group(cfg)
    ensure_user(cfg)
    end_stale_processes(cfg)
    ensure_home(cfg)
    tighten_private(cfg)
    remove_orphans(cfg)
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
