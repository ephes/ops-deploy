"""Install one Mediahelm worker on a Mac. Runs as root with macOS' own Python 3.9: standard library only.

``status`` prints ``current`` or ``drift``, ``apply`` reads the source and the files from stdin, ``verify`` fails
unless everything is current. ``apply`` stops the worker first; it hands its jobs back, and others go on with them.
The state file is removed before the first change and written after the worker has said that it is ready, so an
interrupted run is repeated.
"""

import base64
import hashlib
import io
import json
import os
import platform
import pwd
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

READY = re.compile(r"Ready for (.+)$", re.M)
READY_SECONDS = 150
STOP_SECONDS = 60


class Problem(Exception):
    """Something the operator should read. Never contains a secret."""


def run(argv, c, user=False, check=True, env=None, cwd="/"):
    if user:
        values = {"PATH": c["path"], "HOME": c["home"], **(env or {})}
        argv = ["/usr/bin/sudo", "-H", "-u", c["user"], "--", "/usr/bin/env"] + [
            key + "=" + value for key, value in values.items()] + argv
    result = subprocess.run(argv, capture_output=True, text=True, cwd=cwd, timeout=3600)
    if check and result.returncode:
        # Only programs that never see the key are started here, so their last words can be shown.
        raise Problem("%s failed: %s" % (" ".join(argv[-3:]), result.stderr.strip()[-800:]))
    return result


def fingerprint(c):
    return hashlib.sha256(json.dumps(c, sort_keys=True).encode()).hexdigest() + "\n"


def put(path, content, mode, uid, gid):
    """Write a file in a directory that only root can change."""
    fd, temporary = tempfile.mkstemp(prefix=".new-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            os.fchown(stream.fileno(), uid, gid)
            os.fchmod(stream.fileno(), mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def places(c):
    """Where the job can live: session -> (launchd domain, property list)."""
    name = c["label"] + ".plist"
    return {
        "daemon": ("system", Path("/Library/LaunchDaemons") / name),
        "agent": ("gui/%d" % pwd.getpwnam(c["user"]).pw_uid, Path(c["home"]) / "Library/LaunchAgents" / name),
    }


def job(c, domain):
    """Whether the job is loaded in the domain, and whether it runs."""
    result = run(["/bin/launchctl", "print", domain + "/" + c["label"]], c, check=False)
    return result.returncode == 0, bool(re.search(r"^\s*state = running$", result.stdout, re.M))


def digest(path):
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def offered(text):
    """What the worker said last about what it can do, or None."""
    lines = READY.findall(text)
    return lines[-1] if lines else None


def missing_kinds(c, ready):
    return [kind for kind in c["kinds"] if not re.search(r"x %s\b" % kind, ready)]


def differences(c):
    """What is not as it should be, in words."""
    root, found = Path(c["root"]), []
    state = root / ".ops-deploy-state"
    if not state.is_file() or state.read_text() != fingerprint(c):
        found.append("another version or an unfinished run")
    for name, wanted in c["files"].items():
        path = root / name
        if digest(path) != wanted["sha256"]:
            found.append(name)
            continue
        info = path.stat()
        if (info.st_mode & 0o7777, info.st_uid) != (wanted["mode"], pwd.getpwnam(wanted["owner"]).pw_uid):
            found.append("rights of " + name)
    for path in (root / "local/venv/bin/mediahelm", Path(c["homebrew"]) / "bin/ffmpeg"):
        if not os.access(path, os.X_OK):
            found.append(str(path))
    for session, (domain, plist) in places(c).items():
        loaded, running = job(c, domain)
        if session != c["session"]:
            if loaded or os.path.lexists(plist):
                found.append("a second job as " + session)
        elif digest(plist) != c["files"]["worker.plist"]["sha256"]:
            found.append(str(plist))
        elif not running:
            found.append("the job does not run")
    # The worker may have started again since the last deploy, in a session or with an ffmpeg that has no encoder.
    # Without such a line, because the log was trimmed, a restart brings one.
    log = Path(c["log"])
    ready = offered(log.read_text(errors="replace")) if log.is_file() else None
    if ready is None or missing_kinds(c, ready):
        found.append("the worker did not offer " + " and ".join(c["kinds"]))
    return found


def stop(c):
    for domain, _ in places(c).values():
        if not job(c, domain)[0]:
            continue
        run(["/bin/launchctl", "bootout", domain + "/" + c["label"]], c, check=False)
        end = time.monotonic() + STOP_SECONDS
        while job(c, domain)[0]:
            if time.monotonic() > end:
                raise Problem("the running worker does not stop")
            time.sleep(0.5)


def unpack(c, archive):
    """Replace the source. Root owns it, so the worker cannot change its own program."""
    root = Path(c["root"])
    fresh = Path(tempfile.mkdtemp(prefix=".source-", dir=root))
    try:
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            for member in tar:
                target = fresh / member.name
                if not member.isfile() or ".." in target.parts or fresh not in target.parents:
                    raise Problem("the source contains an unexpected entry")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(tar.extractfile(member).read())
        for path in [fresh, *fresh.rglob("*")]:
            path.chmod(0o755 if path.is_dir() else 0o644)
        shutil.rmtree(root / "source", ignore_errors=True)
        fresh.rename(root / "source")
    finally:
        shutil.rmtree(fresh, ignore_errors=True)


def install(c):
    """The locked packages, as the user."""
    catalog = {"UV_PYTHON_DOWNLOADS": "manual", "UV_PYTHON_DOWNLOADS_JSON_URL": c["python_catalog"]}
    run([c["uv"], "python", "install", "--no-bin", c["python"]], c, user=True, env=catalog)
    run([c["uv"], "sync", "--project", c["root"] + "/source", "--frozen", "--no-dev", "--no-default-groups",
         "--extra", "worker", "--managed-python", "--python", c["python"]],
        c, user=True, env={"UV_PROJECT_ENVIRONMENT": c["root"] + "/local/venv"})


def start(c):
    source = c["root"] + "/worker.plist"
    for session, (domain, plist) in places(c).items():
        as_user = session == "agent"  # its directory belongs to the user, so root keeps out
        if session != c["session"]:
            if os.path.lexists(plist):
                run(["/bin/rm", "-f", str(plist)], c, user=as_user)
            continue
        if as_user:
            run(["/bin/mkdir", "-p", str(plist.parent)], c, user=True)
        run(["/usr/bin/install", "-m", "0644", source, str(plist)], c, user=as_user)
        log = Path(c["log"])
        begin = log.stat().st_size
        run(["/bin/launchctl", "enable", domain + "/" + c["label"]], c)
        for attempt in range(5):  # launchd may still be tidying up the old job
            result = run(["/bin/launchctl", "bootstrap", domain, str(plist)], c, check=False)
            if result.returncode == 0:
                break
            time.sleep(2)
        else:
            raise Problem("launchd does not take the job: " + result.stderr.strip()[-300:])
        wait_ready(c, log, begin)


def wait_ready(c, log, begin):
    end = time.monotonic() + READY_SECONDS
    while time.monotonic() < end:
        with log.open("rb") as stream:
            stream.seek(begin)
            ready = offered(stream.read(1024 * 1024).decode(errors="replace"))
        if ready:
            missing = missing_kinds(c, ready)
            if missing:
                raise Problem("the worker runs, but offers no %s in this session (%s)" % (
                    " and no ".join(missing), c["session"]))
            return
        time.sleep(1)
    raise Problem("the worker did not become ready, see " + c["log"])


def apply(c, private):
    account, root, log = pwd.getpwnam(c["user"]), Path(c["root"]), Path(c["log"])
    archive = base64.b64decode(private["source"])
    if hashlib.sha256(archive).hexdigest() != c["source_sha256"]:
        raise Problem("the source arrived damaged")
    # Before anything stops: a refused change leaves the running worker alone.
    domain = places(c)[c["session"]][0]
    if c["session"] == "agent" and run(["/bin/launchctl", "print", domain], c, check=False).returncode:
        raise Problem("nobody is logged in at the screen as " + c["user"])
    for path in (root, log.parent):
        path.mkdir(mode=0o755, parents=True, exist_ok=True)
        if path.is_symlink() or path.stat().st_uid != 0:
            raise Problem(str(path) + " must belong to root")
        path.chmod(0o755)
    (root / ".ops-deploy-state").unlink(missing_ok=True)
    if not os.access(Path(c["homebrew"]) / "bin/ffmpeg", os.X_OK):
        run([c["homebrew"] + "/bin/brew", "install", "ffmpeg"], c, user=True, env={"HOMEBREW_NO_AUTO_UPDATE": "1"})
    stop(c)
    unpack(c, archive)
    local = root / "local"
    local.mkdir(mode=0o700, exist_ok=True)
    os.chown(local, account.pw_uid, account.pw_gid)
    install(c)
    run(["/bin/mkdir", "-p", "-m", "0700", str(local / "work")], c, user=True)
    for name, item in c["files"].items():
        owner = pwd.getpwnam(item["owner"])
        put(root / name, private["files"][name].encode(), item["mode"], owner.pw_uid, owner.pw_gid)
    if not log.exists():
        put(log, b"", 0o640, account.pw_uid, account.pw_gid)
    start(c)
    put(root / ".ops-deploy-state", fingerprint(c).encode(), 0o644, 0, 0)


def main():
    action, c = sys.argv[1], json.loads(base64.b64decode(sys.argv[2]))
    if platform.system() != "Darwin" or os.geteuid() != 0:
        raise Problem("this needs root on a Mac")
    if pwd.getpwnam(c["user"]).pw_uid == 0:
        raise Problem("the worker must not run as root")
    if pwd.getpwnam(c["user"]).pw_dir != c["home"]:
        raise Problem("the home of %s is not %s" % (c["user"], c["home"]))
    if action == "status":
        print("drift" if differences(c) else "current")
    elif action == "apply":
        apply(c, json.loads(sys.stdin.read()))
    elif action == "verify":
        found = differences(c)
        if found:
            raise Problem("not as deployed: " + ", ".join(found))
    else:
        raise Problem("unknown action")


if __name__ == "__main__":
    try:
        main()
    except Problem as problem:
        sys.exit("mediahelm worker: %s" % problem)
    except Exception as error:
        sys.exit("mediahelm worker: unexpected %s" % type(error).__name__)
