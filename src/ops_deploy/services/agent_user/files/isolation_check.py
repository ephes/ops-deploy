"""Negative test, run as the agent user: it must not reach the owner's secrets.

Prints one PASS or FAIL line per check and exits 1 on any FAIL. It never prints
file contents, keychain items, clipboard text or another process's arguments.
Python 3.9+, stdlib only; installed root-owned by ops-deploy agent_user.
"""

import base64
import glob
import grp
import json
import os
import pwd
import subprocess
import sys
import tempfile

RESULTS = []


def record(name, ok, detail=""):
    RESULTS.append(ok)
    print("%s %s%s" % ("PASS" if ok else "FAIL", name, (": " + detail) if detail else ""))


def denied(action):
    try:
        action()
    except PermissionError:
        return True, "permission denied"
    except OSError as error:
        return False, "%s instead of permission denied" % type(error).__name__
    return False, "allowed"


def quiet(args, extra_env=None):
    env = {key: value for key, value in os.environ.items() if key != "SSH_AUTH_SOCK"}
    env.update(extra_env or {})
    try:
        result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=30, env=env)
    except (OSError, subprocess.TimeoutExpired) as error:
        return None, type(error).__name__
    return result.returncode, result.stdout


def main():
    cfg = json.loads(base64.b64decode(sys.argv[1]))
    os.umask(0o077)
    me = pwd.getpwuid(os.getuid()).pw_name
    record("runs as %s" % cfg["user"], me == cfg["user"], "running as %s" % me)
    # By GID: a forbidden name may be an alias of the name getgrgid returns.
    forbidden = {}
    for name in cfg["forbidden_groups"]:
        try:
            forbidden[grp.getgrnam(name).gr_gid] = name
        except KeyError:
            pass
    held = set(os.getgroups()) | {os.getgid(), os.getegid()}
    bad = sorted("%s (%d)" % (forbidden[gid], gid) for gid in held & set(forbidden))
    record("not in %s" % ", ".join(cfg["forbidden_groups"]), not bad, ", ".join(bad))

    home = cfg["owner_home"]
    ok, detail = denied(lambda: os.listdir(home))
    record("cannot list %s" % home, ok, detail)
    ok, detail = denied(lambda: _create_and_remove(os.path.join(home, ".agent-user-write-probe-%d" % os.getpid())))
    record("cannot write into %s" % home, ok, detail)
    for path in cfg["probe_paths"]:
        ok, detail = denied(lambda path=path: open(path, "rb").close())
        record("cannot read %s" % path, ok, detail)

    for service in cfg["keychain_services"]:
        code, _ = quiet(["/usr/bin/security", "find-generic-password", "-s", service])
        record("keychain item %r not readable" % service, code not in (0, None), "exit %s" % code)
        # The owner's login keychain named explicitly (not the agent's search list).
        keychain = os.path.join(home, "Library/Keychains/login.keychain-db")
        code, _ = quiet(["/usr/bin/security", "find-generic-password", "-s", service, keychain])
        record("owner's keychain item %r not readable" % service, code not in (0, None), "exit %s" % code)

    # launchd's per-session ssh-agent sockets (the owner's SSH_AUTH_SOCK).
    candidates = [
        os.path.join(directory, "Listeners")
        for pattern in ("/var/run/com.apple.launchd.*", "/private/tmp/com.apple.launchd.*")
        for directory in glob.glob(pattern)
    ]
    reachable = 0
    for socket_path in candidates:
        code, _ = quiet(["/usr/bin/ssh-add", "-l"], {"SSH_AUTH_SOCK": socket_path})
        reachable += code != 2
    record("no ssh-agent reachable (%d launchd sockets tried)" % len(candidates), reachable == 0, "%d reachable" % reachable)
    code, _ = quiet(["/usr/bin/ssh-add", "-l"])
    record("ssh-add -l without SSH_AUTH_SOCK has no agent", code == 2, "exit %s" % code)

    code, _ = quiet(["/usr/bin/sudo", "-n", "true"])
    record("sudo -n true refused", code not in (0, None), "exit %s" % code)
    # Exit 0 means sudo listed rules without a password: some command-specific
    # NOPASSWD rule exists for this account.
    code, _ = quiet(["/usr/bin/sudo", "-n", "-l"])
    record("sudo -n -l lists no passwordless rules", code not in (0, None), "exit %s" % code)

    ok, detail = denied(lambda: tempfile.NamedTemporaryFile(dir=cfg["write_probe_dir"]).close())
    record("cannot write into %s" % cfg["write_probe_dir"], ok, detail)

    code, out = quiet(["/usr/bin/pbpaste"])
    record("clipboard is empty here (not the owner's)", not out, "%d bytes" % len(out or b""))

    record("no environment of foreign processes visible", *foreign_environment())

    failed = RESULTS.count(False)
    print("RESULT %s (%d checks, %d failed)" % ("PASS" if not failed else "FAIL", len(RESULTS), failed))
    sys.exit(1 if failed else 0)


def _create_and_remove(path):
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
    os.unlink(path)  # only reached when the check fails


def foreign_environment():
    """ps -E appends the environment only where the caller may see it."""
    plain = _ps(["/bin/ps", "-axww", "-o", "uid=,pid=,command="])
    with_env = _ps(["/bin/ps", "-axeww", "-o", "uid=,pid=,command="])
    me = os.getuid()
    seen = 0
    leaked = 0
    for pid, (uid, command) in plain.items():
        if uid == me or pid not in with_env or with_env[pid][0] != uid:
            continue
        seen += 1
        other = with_env[pid][1]
        if other.startswith(command) and len(other) > len(command):
            leaked += 1
    return leaked == 0 and seen > 0, "%d of %d foreign processes show an environment" % (leaked, seen)


def _ps(args):
    code, out = quiet(args)
    rows = {}
    for line in (out or b"").decode("utf-8", "replace").splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            rows[int(parts[1])] = (int(parts[0]), parts[2])
    return rows


if __name__ == "__main__":
    main()
