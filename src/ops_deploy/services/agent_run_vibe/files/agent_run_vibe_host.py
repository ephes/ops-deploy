"""Standalone macOS convergence for the agent-run starter; Python 3.9+, stdlib only.

status and disabled-status are read-only. apply installs the program and its
config root-owned, creates the run directory and installs the sudoers rule
only after ``visudo`` accepted it (alone and with the whole policy). verify
proves the rule, runs a self-check worker as the agent account and stops a
worker that sleeps; it never starts a model.
"""

import base64
import grp
import hashlib
import json
import os
import platform
import pwd
import re
import stat
import subprocess
import sys
import tempfile
import time
import uuid

WHEEL = None


def wheel():
    global WHEEL
    if WHEEL is None:
        WHEEL = grp.getgrnam("wheel").gr_gid
    return WHEEL


def run(args, check=True, **kwargs):
    kwargs.setdefault("capture_output", True)
    result = subprocess.run(args, cwd="/", timeout=300, **kwargs)
    if check and result.returncode:
        err = result.stderr if isinstance(result.stderr, str) else (result.stderr or b"").decode("utf-8", "replace")
        raise RuntimeError("agent-run-vibe command failed: %s: %s" % (args[0], err.strip()[-400:]))
    return result


def sha(data):
    return hashlib.sha256(data).hexdigest()


ACL_WRITE = re.compile(
    r"\ballow\b.*\b(write|append|add_file|add_subdirectory|delete|delete_child|writeattr|writeextattr|writesecurity|chown)\b"
)


def write_acl(path):
    listing = run(["/bin/ls", "-lde", path], text=True).stdout.splitlines()[1:]
    return any(ACL_WRITE.search(line) for line in listing)


def _root_dir(path):
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise RuntimeError("%s must be a root-owned directory not writable by others" % path)
    if write_acl(path):
        raise RuntimeError("%s has an ACL that lets others change it" % path)


def trusted_dir(path, depth=0):
    """The real path of an existing directory nobody but root can redirect: every directory
    passed through is root-owned, not writable by others and without a write ACL; every
    symlink is root's."""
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


def resolved(cfg):
    """The paths below their trusted, resolved parents (the parents must exist)."""
    cfg = dict(cfg)
    install_parent = trusted_dir(os.path.dirname(cfg["install_dir"]))
    install_dir = os.path.join(install_parent, os.path.basename(cfg["install_dir"]))
    cfg["install_dir"] = install_dir
    cfg["program"] = os.path.join(install_dir, os.path.basename(cfg["program"]))
    cfg["config_path"] = os.path.join(install_dir, os.path.basename(cfg["config_path"]))
    cfg["state_dir"] = os.path.join(trusted_dir(os.path.dirname(cfg["state_dir"])), os.path.basename(cfg["state_dir"]))
    cfg["audit_log"] = os.path.join(trusted_dir(os.path.dirname(cfg["audit_log"])), os.path.basename(cfg["audit_log"]))
    cfg["sudoers_dir"] = trusted_dir(os.path.dirname(cfg["sudoers_path"]))
    cfg["sudoers_path"] = os.path.join(cfg["sudoers_dir"], os.path.basename(cfg["sudoers_path"]))
    return cfg


def file_state(path, digest, mode):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode):
        raise RuntimeError("%s is not a regular file" % path)
    with open(path, "rb") as handle:
        same = sha(handle.read()) == digest
    owned = (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (0, wheel(), mode)
    return same and owned and not write_acl(path)


def dir_state(path, mode):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        raise RuntimeError("%s is not a real directory" % path)
    return (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (0, wheel(), mode) and not write_acl(path)


def ensure_dir(path, mode):
    """Create a root-owned directory, or fix the mode of root's own one. One that exists under
    another owner is refused: its contents (run records) cannot be trusted."""
    if os.path.islink(path):
        raise RuntimeError("%s is a symlink" % path)
    if not os.path.lexists(path):
        os.mkdir(path, mode)
    if os.lstat(path).st_uid != 0:
        raise RuntimeError("%s exists and is not root's: refusing to take it over" % path)
    if not dir_state(path, mode):
        os.lchown(path, 0, wheel())
        os.chmod(path, mode)
        run(["/bin/chmod", "-N", path])  # drop any ACL
    if not dir_state(path, mode):
        raise RuntimeError("%s could not be made root-owned %o" % (path, mode))


def write_file(path, content, mode, prefix=".agent-run-vibe-"):
    """Atomic replace; the temporary name starts with a dot (sudo skips such files in
    sudoers.d)."""
    fd, temporary = tempfile.mkstemp(prefix=prefix, dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
            os.fchown(handle.fileno(), 0, wheel())
            os.fchmod(handle.fileno(), mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def parts(cfg):
    """(path, content, mode) of the managed files, sudoers last."""
    hashes = cfg["hashes"]
    return [
        (cfg["program"], hashes["program"], 0o755),
        (cfg["config_path"], hashes["config"], 0o644),
        (cfg["sudoers_path"], hashes["sudoers"], 0o440),
    ]


def current(cfg):
    if not dir_state(cfg["install_dir"], 0o755) or not dir_state(cfg["state_dir"], 0o700):
        return False
    if not dir_state(os.path.join(cfg["state_dir"], "runs"), 0o700):
        return False
    return all(file_state(path, digest, mode) for path, digest, mode in parts(cfg))


def visudo(path):
    checked = run(["/usr/sbin/visudo", "-c", "-q", "-f", path], check=False, text=True)
    return checked.returncode == 0


def apply(cfg, contents):
    pwd.getpwnam(cfg["user"])  # the agent account must exist (agent_user)
    pwd.getpwnam(cfg["caller"])
    ensure_dir(cfg["install_dir"], 0o755)
    ensure_dir(cfg["state_dir"], 0o700)
    ensure_dir(os.path.join(cfg["state_dir"], "runs"), 0o700)
    write_file(cfg["program"], contents["program"].encode(), 0o755)
    write_file(cfg["config_path"], contents["config"].encode(), 0o644)
    if not os.path.lexists(cfg["audit_log"]):
        fd = os.open(cfg["audit_log"], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        os.fchown(fd, 0, wheel())
        os.close(fd)
    # The rule last, and only after visudo accepted the file on its own and the whole policy
    # with it; a policy visudo refuses loses the new file again.
    fd, candidate = tempfile.mkstemp(prefix=".agent-run-vibe-", dir=cfg["sudoers_dir"])
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(contents["sudoers"].encode())
            handle.flush()
            os.fsync(handle.fileno())
            os.fchown(handle.fileno(), 0, wheel())
            os.fchmod(handle.fileno(), 0o440)
        if not visudo(candidate):
            raise RuntimeError("visudo refused the new sudoers rule; nothing installed")
        previous = None
        if os.path.lexists(cfg["sudoers_path"]):
            with open(cfg["sudoers_path"], "rb") as handle:
                previous = handle.read()
        os.replace(candidate, cfg["sudoers_path"])
    finally:
        if os.path.exists(candidate):
            os.unlink(candidate)
    try:
        accepted = visudo("/private/etc/sudoers")
    except BaseException:
        accepted = False
    if not accepted:
        if previous is None:
            os.unlink(cfg["sudoers_path"])
        else:
            write_file(cfg["sudoers_path"], previous, 0o440)
        raise RuntimeError("visudo did not accept the whole policy with the new rule; the rule was taken back")


def token_files(cfg):
    """The Claude tokens the program keeps (its ``token-store``)."""
    folder = os.path.join(cfg["state_dir"], "tokens")
    if os.path.islink(folder) or not os.path.isdir(folder):
        return []
    return [os.path.join(folder, name) for name in sorted(os.listdir(folder))]


def disabled_current(cfg):
    managed = any(os.path.lexists(cfg[key]) for key in ("sudoers_path", "program", "config_path"))
    return not managed and not token_files(cfg)


def disable(cfg):
    # The rule first: it must never name a missing program.
    for key in ("sudoers_path", "program", "config_path"):
        if os.path.lexists(cfg[key]):
            os.unlink(cfg[key])
    for path in token_files(cfg):  # copies; agent-auth sync brings them back
        os.unlink(path)


# --- verify ---------------------------------------------------------------------------------


def starter(cfg, verb, data, timeout=180):
    """The program as root, without the environment of this connection (a deploy over sudo
    would otherwise look like a call of the caller through the sudoers rule)."""
    return subprocess.run([cfg["program"], verb], input=data, capture_output=True, cwd="/", env={},
                          timeout=timeout)


def check(ok, text):
    print("%s %s" % ("PASS" if ok else "FAIL", text))
    return ok


def spec(attempt, run_name, profile):
    return json.dumps({"attempt": attempt, "run": run_name, "profile": profile, "brief": "verify"}).encode()


def verify(cfg):
    results = []
    results.append(check(visudo("/private/etc/sudoers"), "visudo accepts the whole policy"))
    listing = run(["/usr/bin/sudo", "-n", "-l", "-U", cfg["caller"]], check=False, text=True).stdout
    results.append(check(all("%s %s" % (cfg["program"], verb) in listing for verb in cfg["verbs"]),
                         "sudo lists the rule for %s" % cfg["caller"]))
    # Through the rule as the caller: sudo -n must not ask for a password.
    probe = str(uuid.uuid4())
    through = subprocess.run(["/usr/bin/sudo", "-n", "-u", cfg["caller"], "/usr/bin/sudo", "-n", cfg["program"],
                              "status"], input=probe.encode(), capture_output=True, cwd="/", env={}, timeout=60)
    results.append(check(through.returncode == 0 and b'"unknown"' in through.stdout,
                         "%s runs status through sudo -n" % cfg["caller"]))
    other = subprocess.run(["/usr/bin/sudo", "-n", "-u", cfg["caller"], "/usr/bin/sudo", "-n", cfg["program"],
                            "start", "extra"], input=b"", capture_output=True, cwd="/", env={}, timeout=60)
    results.append(check(other.returncode != 0 and b"agent-run-vibe: " not in other.stderr,
                         "sudo refuses the program with another argument"))
    store = subprocess.run(["/usr/bin/sudo", "-n", "-u", cfg["caller"], "/usr/bin/sudo", "-n", cfg["program"],
                            "token-store", "claude-main"], input=b"", capture_output=True, cwd="/", env={}, timeout=60)
    results.append(check(store.returncode != 0 and b"agent-run-vibe: " not in store.stderr,
                         "sudo refuses token-store (root only)"))

    # One self-check worker: as the account, in its launchd context, cannot list the
    # caller's home, no foreign environment, no ssh agent; it plants a symlink trap.
    attempt = str(uuid.uuid4())
    started = starter(cfg, "start", spec(attempt, "agent-run-vibe-verify", "selfcheck"))
    lines = started.stdout.decode("utf-8", "replace").splitlines()
    for line in lines:
        if line.startswith(("PASS ", "FAIL ")):
            results.append(check(line.startswith("PASS "), "worker: " + line[5:]))
    results.append(check(started.returncode == 0 and sum(1 for line in lines if line.startswith("PASS ")) >= 6,
                         "self-check worker ran (exit %d)" % started.returncode))
    collected = starter(cfg, "collect", attempt.encode())
    try:
        report = json.loads(collected.stdout[: 1 << 20].decode("utf-8"))["files"]["report.out"]
    except (ValueError, KeyError, TypeError):
        report = {}
    results.append(check(collected.returncode == 0 and "skipped" in report and "text" not in report,
                         "collect does not follow the symlink trap"))
    cleaned = starter(cfg, "cleanup", attempt.encode())
    results.append(check(cleaned.returncode == 0 and not os.path.lexists(os.path.join(cfg["state_dir"], "runs", attempt)),
                         "cleanup removes the workspace and the record"))

    # A worker that sleeps (with a child) is stopped through stop; nothing is left.
    attempt = str(uuid.uuid4())
    sleeper = subprocess.Popen([cfg["program"], "start"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, cwd="/", env={})
    sleeper.stdin.write(spec(attempt, "agent-run-vibe-verify", "selfcheck-sleep"))
    sleeper.stdin.close()
    running = None
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        state = json.loads(starter(cfg, "status", attempt.encode()).stdout or b"{}")
        # sudo leader, sh, a sleep in its own process group, a sleep in the worker's
        if state.get("state") == "running" and (state.get("processes") or 0) >= 4:
            running = state
            break
        time.sleep(0.5)
    results.append(check(running is not None, "a sleeping worker runs (%s processes)"
                         % ((running or {}).get("processes"),)))
    stopped = starter(cfg, "stop", attempt.encode())
    try:
        sleeper.wait(timeout=cfg["stop_grace_s"] + 30)
    except subprocess.TimeoutExpired:
        sleeper.kill()
    state = json.loads(starter(cfg, "status", attempt.encode()).stdout or b"{}")
    results.append(check(stopped.returncode == 0 and state.get("state") == "exited" and state.get("processes") == 0,
                         "stop ends the worker and its children (also one in its own process group)"))
    results.append(check(starter(cfg, "cleanup", attempt.encode()).returncode == 0, "cleanup after stop"))

    # Refusals before anything starts.
    big = b"x" * (cfg["max_input_bytes"] + 1)
    results.append(check(starter(cfg, "start", big).returncode == 65, "oversized input refused"))
    if cfg["blocked_name_tokens"]:
        token = cfg["blocked_name_tokens"][0]
        lane = starter(cfg, "start", spec(str(uuid.uuid4()), "x-%s-y" % token, "selfcheck"))
        results.append(check(lane.returncode == 65 and b"lane" in lane.stderr, "lane run name refused"))
    if not all(results):
        raise SystemExit("agent-run-vibe verify failed")


def main():
    action = sys.argv[1]
    cfg = json.loads(base64.b64decode(sys.argv[2]))
    if platform.system() != "Darwin" or os.geteuid() != 0:
        raise RuntimeError("agent_run_vibe requires Darwin and a privileged connection")
    cfg = resolved(cfg)
    contents = cfg.pop("contents", {})
    cfg["hashes"] = {key: sha(value.encode()) for key, value in contents.items()}
    if action == "status":
        print("current" if current(cfg) else "changed")
    elif action == "apply":
        apply(cfg, contents)
    elif action == "verify":
        verify(cfg)
    elif action == "disabled-status":
        print("current" if disabled_current(cfg) else "changed")
    elif action == "disable":
        disable(cfg)
    else:
        raise ValueError("unknown agent_run_vibe operation")


if __name__ == "__main__":
    main()
