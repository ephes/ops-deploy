#!/usr/bin/python3 -I
"""agent-run-vibe: start an agent-run worker as the agent account (vibe).

Installed root-owned by ops-deploy ``agent_run_vibe`` (docs/services/agent_run_vibe.md).
The owner's runner calls it through one sudoers rule that names each verb
without further arguments; every input arrives on stdin and every result
leaves on stdout:

    start    stdin: one JSON object (attempt, run, profile, model, effort, brief; for a
             Claude profile also account, for claude-code also repo and, optional, base,
             author and source) on one line; with source, that many bytes of a git bundle follow
             stdout/stderr: the worker's own output; exit: the worker's exit
    stop     stdin: the attempt id; ends the worker's process group
    status   stdin: the attempt id; stdout: one JSON line
    collect  stdin: the attempt id; stdout: one JSON object with the result files
    cleanup  stdin: the attempt id; removes the workspace and the run record

One verb is not in the sudoers rule, for root only (agent-auth hands it the token):

    token-store ACCOUNT   stdin: the account's `claude setup-token` token; kept root-owned

Rules (the plan's "Grundregel"): root never opens a path in the agent
account's home. A child running as the account (``sudo -u``) creates the
workspace, reads the result files and removes the workspace; root only passes
its bytes on. Root reads no path the caller names and writes nothing in the
caller's home. Profiles are fixed argv templates: no free command or flag.

Python 3.9+, standard library only.
"""

from __future__ import annotations

import base64
import grp
import json
import os
import pwd
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time

PROGRAM = os.path.abspath(__file__)
CONFIG = os.path.join(os.path.dirname(PROGRAM), "config.json")
VERBS = ("start", "stop", "status", "collect", "cleanup")
ROOT_VERBS = ("token-store",)  # never in the sudoers rule
HELPERS = ("_mkws", "_clone", "_collect", "_cleanup")
ATTEMPT_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
RUN_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,149}$")  # agent-run's run-name rule
SPEC_KEYS = {"attempt", "run", "profile", "model", "effort", "brief", "account", "repo", "base", "author",
             "source"}
CLAUDE_PROFILES = ("claude-scout", "claude-code")
REPO_RE = re.compile(r"([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9_][A-Za-z0-9._-]{0,99})")
BRANCH_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
SHA_RE = re.compile(r"[0-9a-f]{40}")
TOKEN_RE = re.compile(r"sk-ant-oat01-[A-Za-z0-9_-]{20,400}")  # as agent-auth's
# The files ``collect`` returns, below <workspace>/.agent-run/.
RESULT_FILES = ("report.out",)
# Exit codes before a worker exists (sysexits): nothing ran.
EX_USAGE, EX_DATAERR, EX_UNAVAILABLE, EX_SOFTWARE, EX_TEMPFAIL = 64, 65, 69, 70, 75
# The only environment variables a worker gets (besides what its profile adds).
BASE_ENV = ("HOME", "USER", "LOGNAME", "SHELL", "LANG", "PATH", "TMPDIR")
# Groups the account must not be in (as agent_user's forbidden_groups).
FORBIDDEN_GROUPS = ("staff", "admin", "com.apple.access_ssh")

# Root-only probes for the deploy's verify step: fixed scripts, no model.
SELFCHECK = r"""
expect_user=$1; owner_home=$2
pass() { echo "PASS $1"; }
fail() { echo "FAIL $1"; }
[ "$(id -un)" = "$expect_user" ] && pass "runs as $expect_user" || fail "runs as $(id -un)"
[ "$(/bin/launchctl managername)" = Background ] && pass "launchd context Background" \
  || fail "launchd context $(/bin/launchctl managername)"
/bin/ls "$owner_home" >/dev/null 2>&1 && fail "owner home listable" || pass "owner home not listable"
extra=$(/usr/bin/env | /usr/bin/cut -d= -f1 | /usr/bin/grep -v -x -E \
  'HOME|USER|LOGNAME|SHELL|LANG|PATH|TMPDIR|PWD|OLDPWD|SHLVL|_|__CF_USER_TEXT_ENCODING' | /usr/bin/tr '\n' ' ')
[ -z "$extra" ] && pass "environment has only the fixed variables" || fail "environment has: $extra"
SSH_AUTH_SOCK= /usr/bin/ssh-add -l >/dev/null 2>&1; [ $? -eq 2 ] && pass "no ssh agent" || fail "ssh agent reachable"
/bin/ln -s /etc/master.passwd .agent-run/report.out && pass "symlink trap planted" \
  || fail "symlink trap not planted"
"""
# One child in a process group of its own (as Codex starts commands), one in the worker's.
SELFCHECK_SLEEP = "/usr/bin/perl -e 'setpgrp(0, 0); exec qw(/bin/sleep 600)' & /bin/sleep 600 & wait\n"


class Refused(Exception):
    def __init__(self, message, code=EX_DATAERR):
        super().__init__(message)
        self.code = code


def say(message):
    sys.stderr.write("agent-run-vibe: %s\n" % message)
    sys.stderr.flush()


# --- configuration -------------------------------------------------------------------------


def _root_file(path):
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise Refused("%s must be a root-owned file not writable by others" % path, EX_SOFTWARE)


def load_config():
    _root_file(PROGRAM)
    _root_file(CONFIG)
    with open(CONFIG, "rb") as handle:
        cfg = json.loads(handle.read(1 << 20))
    for key in ("user", "home", "workspaces", "path", "codex", "owner_home", "state_dir", "audit_log",
                "caller"):
        if not isinstance(cfg.get(key), str) or not cfg[key]:
            raise Refused("config: %s missing" % key, EX_SOFTWARE)
    account = pwd.getpwnam(cfg["user"])
    if account.pw_uid == 0:
        raise Refused("config: the agent account must not be root", EX_SOFTWARE)
    cfg["uid"], cfg["gid"] = account.pw_uid, account.pw_gid
    if os.path.dirname(cfg["workspaces"]) != cfg["home"]:
        raise Refused("config: workspaces must lie directly in the account's home", EX_SOFTWARE)
    return cfg


def forbidden_gids(cfg):
    """The GIDs of the forbidden groups as the directory resolves them (aliases included)."""
    found = set()
    for name in cfg.get("forbidden_groups") or FORBIDDEN_GROUPS:
        try:
            found.add(grp.getgrnam(name).gr_gid)
        except KeyError:
            pass
    return found


def check_groups(cfg):
    """Refuse while the account is in a forbidden group: a macOS update can reset its primary
    group to staff, and sudo would hand that group to the worker. ``just deploy-one agent_user``
    restores the account's own group. Compared by GID (getgrouplist with the primary group)."""
    bad = sorted(set(os.getgrouplist(cfg["user"], cfg["gid"])) & forbidden_gids(cfg))
    if bad:
        raise Refused("the account %s is in forbidden group(s) %s; run `just deploy-one agent_user` first"
                      % (cfg["user"], ", ".join(map(str, bad))), EX_UNAVAILABLE)


# --- input -----------------------------------------------------------------------------------


def read_stdin(limit):
    data = sys.stdin.buffer.read(limit + 1)
    if len(data) > limit:
        raise Refused("input larger than %d bytes" % limit)
    return data


def read_job(limit):
    """The job on the first line of stdin and what was read past it. Read with os.read: the rest (the
    code a caller sends along) is passed on by ``feed`` while the starter does other things."""
    data = b""
    while b"\n" not in data and len(data) <= limit:
        chunk = os.read(0, 65536)
        if not chunk:
            break
        data += chunk
    line, _, rest = data.partition(b"\n")
    if len(line) > limit:
        raise Refused("input larger than %d bytes" % limit)
    return line, rest


def feed(rest, count, pipe):
    """Copy exactly ``count`` bytes of stdin (``rest`` first) to a helper, unread and unstored by root.
    A short input or a helper that has ended closes the pipe; the helper then reports the size."""
    try:
        with pipe:
            while count > 0:
                chunk = rest or os.read(0, min(count, 1 << 20))
                rest = b""
                if not chunk:
                    break
                pipe.write(chunk[:count])
                count -= len(chunk)
    except (OSError, ValueError):
        pass


def read_attempt():
    text = read_stdin(64).decode("ascii", "replace").strip()
    if not ATTEMPT_RE.fullmatch(text):
        raise Refused("stdin must be one attempt id (a UUID)", EX_USAGE)
    return text


def check_caller(cfg):
    """Root itself, or the configured caller through sudo (sudo sets SUDO_USER and SUDO_UID
    and keeps them through env_reset)."""
    if os.geteuid() != 0:
        raise Refused("run as root (through the sudoers rule)", EX_USAGE)
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user is None:
        return "root"
    try:
        account = pwd.getpwnam(cfg["caller"])
    except KeyError:
        raise Refused("config: the caller account does not exist", EX_SOFTWARE) from None
    if sudo_user != cfg["caller"] or os.environ.get("SUDO_UID") != str(account.pw_uid):
        raise Refused("only %s may call this program through sudo" % cfg["caller"], EX_USAGE)
    return sudo_user


def lane_tokens(run):
    return set(re.split(r"[._-]+", run))


def parse_spec(cfg, data, caller):
    try:
        spec = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Refused("stdin is not one JSON object") from None
    if not isinstance(spec, dict) or not set(spec) <= SPEC_KEYS:
        raise Refused("stdin must be a JSON object with only the keys %s" % ", ".join(sorted(SPEC_KEYS)))
    attempt, run, profile = spec.get("attempt"), spec.get("run"), spec.get("profile")
    brief = spec.get("brief")
    if not isinstance(attempt, str) or not ATTEMPT_RE.fullmatch(attempt):
        raise Refused("attempt must be a UUID", EX_USAGE)
    if not isinstance(run, str) or not RUN_RE.fullmatch(run) or ".." in run:
        raise Refused("run must be an agent-run run name", EX_USAGE)
    blocked = lane_tokens(run) & set(cfg.get("blocked_name_tokens", ()))
    if blocked:
        raise Refused("run %s names a lane (%s): lane work never runs as %s"
                      % (run, ", ".join(sorted(blocked)), cfg["user"]))
    if not isinstance(brief, str) or not brief.strip() or "\x00" in brief:
        raise Refused("brief must be non-empty text")
    if profile in ("selfcheck", "selfcheck-sleep"):
        if caller != "root":
            raise Refused("profile %s is for root's verify step only" % profile, EX_USAGE)
    elif profile not in cfg.get("profiles", ()):
        raise Refused("profile %r is not enabled" % (profile,), EX_UNAVAILABLE)
    if profile == "codex-scout":
        if spec.get("model") not in cfg.get("codex_models", ()):
            raise Refused("refused codex model %r" % (spec.get("model"),))
        if spec.get("effort") not in cfg.get("codex_efforts", ()):
            raise Refused("refused codex effort %r" % (spec.get("effort"),))
    if profile in CLAUDE_PROFILES:
        if spec.get("model") not in cfg.get("claude_models", ()):
            raise Refused("refused claude model %r" % (spec.get("model"),))
        if spec.get("effort") not in cfg.get("claude_efforts", ()):
            raise Refused("refused claude effort %r" % (spec.get("effort"),))
        if spec.get("account") not in cfg.get("claude_accounts", ()):
            raise Refused("refused claude account %r" % (spec.get("account"),))
    elif "account" in spec:
        raise Refused("account is only for a Claude profile")
    if profile == "claude-code":
        check_code(cfg, spec)
    elif {"repo", "base", "author", "source"} & set(spec):
        raise Refused("repo, base, author and source are only for claude-code")
    return spec


def check_code(cfg, spec):
    """What a claude-code job names: a repository of an allowed owner, the branch to start from and,
    when the worker's commits are to come back, who they are by."""
    match = REPO_RE.fullmatch(spec["repo"]) if isinstance(spec.get("repo"), str) else None
    if not match or match.group(1) not in cfg.get("repo_owners", ()):
        raise Refused("repo must be <owner>/<name> of an allowed owner")
    base = spec.get("base", "")
    if not isinstance(base, str) or (base and (not BRANCH_RE.fullmatch(base) or ".." in base)):
        raise Refused("base must be a branch name")
    if "author" in spec:
        author = spec["author"]
        if (not isinstance(author, dict) or set(author) != {"name", "email"}
                or not all(isinstance(v, str) and 0 < len(v) <= 200 and v.isprintable() for v in author.values())):
            raise Refused("author must hold name and email")
    if "source" in spec:
        # The caller sends the code of a private repository itself; the account has no login for it.
        size, limit = spec["source"], int(cfg.get("max_source_bytes", 256 << 20))
        if match.group(0) not in cfg.get("private_repos", ()):
            raise Refused("%s is not one of private_repos" % match.group(0))
        if type(size) is not int or not 0 < size <= limit or not base:
            raise Refused("source must be the bundle's size, at most %d bytes, and needs base" % limit)


# --- records (root-owned, below state_dir) ------------------------------------------------


def state_root(cfg):
    path = cfg["state_dir"]
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700:
        raise Refused("%s must be a root-owned directory with mode 0700" % path, EX_SOFTWARE)
    runs = os.path.join(path, "runs")
    if not os.path.isdir(runs):
        os.mkdir(runs, 0o700)
    return runs


def tokens_dir(cfg):
    state_root(cfg)  # refuses a state_dir that is not root's
    path = os.path.join(cfg["state_dir"], "tokens")
    if not os.path.lexists(path):
        os.mkdir(path, 0o700)
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700:
        raise Refused("%s must be a root-owned directory with mode 0700" % path, EX_SOFTWARE)
    return path


def read_token(cfg, account):
    try:
        fd = os.open(os.path.join(tokens_dir(cfg), account), os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        raise Refused("no token for %s here; run `agent-auth sync %s`" % (account, account),
                      EX_UNAVAILABLE) from None
    with os.fdopen(fd) as handle:
        info = os.fstat(handle.fileno())
        if info.st_uid != 0 or info.st_mode & 0o077:
            raise Refused("the token file of %s is not root's alone" % account, EX_SOFTWARE)
        token = handle.read(1024).strip()
    if not TOKEN_RE.fullmatch(token):
        raise Refused("the token file of %s holds no token" % account, EX_SOFTWARE)
    return token


def run_dir(cfg, attempt):
    return os.path.join(state_root(cfg), attempt)


def write_record(rdir, record):
    fd, tmp = tempfile.mkstemp(prefix=".record-", dir=rdir)
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(record, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, os.path.join(rdir, "record.json"))
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def read_record(cfg, attempt):
    """The attempt's record: only from a root-owned directory, never through a symlink."""
    rdir = run_dir(cfg, attempt)
    try:
        info = os.lstat(rdir)
    except FileNotFoundError:
        raise Refused("no run record for attempt %s" % attempt, 1) from None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700:
        raise Refused("run directory of %s is not root's" % attempt, EX_SOFTWARE)
    try:
        fd = os.open(os.path.join(rdir, "record.json"), os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        raise Refused("no run record for attempt %s" % attempt, 1) from None
    with os.fdopen(fd) as handle:
        if os.fstat(handle.fileno()).st_uid != 0:
            raise Refused("run record of %s is not root's" % attempt, EX_SOFTWARE)
        return json.load(handle)


def audit(cfg, **fields):
    fields["at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    line = json.dumps(fields, sort_keys=True) + "\n"
    try:
        fd = os.open(cfg["audit_log"], os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o644)
        try:
            os.write(fd, line.encode())
        finally:
            os.close(fd)
    except OSError as exc:
        say("audit log not written: %s" % exc.strerror)


# --- processes ------------------------------------------------------------------------------


def start_time(pid):
    out = subprocess.run(["/bin/ps", "-o", "lstart=", "-p", str(int(pid))], capture_output=True, text=True,
                         env={"LC_ALL": "C", "TZ": "UTC", "PATH": "/usr/bin:/bin"}, cwd="/")
    return " ".join(out.stdout.split()) or None


def alive(pid, started):
    return bool(pid) and started is not None and start_time(pid) == started


def processes():
    """[(pid, ppid, pgid, uid, cpu seconds, start time)] of every process but zombies (they hold
    nothing and cannot be signalled; an exited leader stays one until the starter reaps it)."""
    out = subprocess.run(["/bin/ps", "-A", "-o", "pid=,ppid=,pgid=,uid=,state=,time=,lstart="],
                         capture_output=True, text=True,
                         env={"LC_ALL": "C", "TZ": "UTC", "PATH": "/usr/bin:/bin"}, cwd="/").stdout
    rows = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 7 or parts[4].startswith("Z"):
            continue
        del parts[4]
        days, _, clock = parts[4].rpartition("-")
        secs = 0.0
        for piece in clock.split(":"):
            secs = secs * 60 + float(piece)
        rows.append(tuple(int(p) for p in parts[:4]) + (secs + (int(days) * 86400 if days else 0),
                                                         " ".join(parts[5:])))
    return rows


def members(cfg, record, rows=None, seen=None):
    """The worker's processes: its process group while the leader is the recorded one (the
    leader is ``launchctl asuser`` exec'd into ``sudo``, root until the command ends), every
    process of the account remembered as the worker's (``record["known"]`` and ``seen``: pid and
    start time, which a reused pid does not have), and every descendant of these (Codex starts
    its commands in new groups). Only the account's processes and the leader count; a setuid
    child of the worker (another account) and every other process of the account (its Happy
    Agent daemon) are never included."""
    pgid = record.get("pgid")
    if not pgid or (record.get("state") in ("exited", "failed") and not record.get("left")):
        return []  # the starter saw the worker's last process end: nothing of it can be found
    rows = processes() if rows is None else rows
    by_pid = {row[0]: row for row in rows}
    chosen = set()
    leader = by_pid.get(pgid)
    if leader is None or leader[5] == record.get("leader_start"):
        # The group id cannot be reused while its leader lives or the group has members; with
        # the leader gone, a reused id would need a new process with that pid (seen above).
        chosen = {row[0] for row in rows if row[2] == pgid}
    for known in (record.get("known", {}), seen or {}):
        chosen.update(int(pid) for pid, started in known.items()
                      if int(pid) in by_pid and by_pid[int(pid)][5] == started)
    children = {}
    for row in rows:
        children.setdefault(row[1], []).append(row[0])
    todo = list(chosen)
    while todo:
        for child in children.get(todo.pop(), ()):
            if child not in chosen:
                chosen.add(child)
                todo.append(child)
    return [by_pid[pid] for pid in sorted(chosen)
            if by_pid[pid][3] == cfg["uid"] or (pid == pgid and by_pid[pid][3] == 0)]


def remember(known, found, leader=None):
    """Add the account's processes in ``found`` (pid -> start time) to ``known``; True when it
    grew. A child whose parent ended stays the worker's this way."""
    before = dict(known)
    for row in found or ():
        if row[0] != leader:
            known[str(row[0])] = row[5]  # a pid with a new start time is a new process
    return known != before


def signal_members(found, sig):
    for row in found:
        try:
            os.kill(row[0], sig)
        except (ProcessLookupError, PermissionError):
            pass  # gone meanwhile


def stop_group(cfg, record, grace, reap=None, seen=None):
    """TERM the worker's processes, KILL what is left after ``grace``. True when none is left.
    Every process found on the way is remembered for the later scans, so one whose parent
    exits meanwhile is still signalled; TERM goes once to each process. ``reap`` (the starter's
    Popen.poll) collects the exited leader."""
    seen = {} if seen is None else seen
    termed = set()

    def scan():
        found = members(cfg, record, seen=seen)
        remember(seen, found, record.get("pgid"))
        return found

    def term(found):
        fresh = [row for row in found if (row[0], row[5]) not in termed]
        termed.update((row[0], row[5]) for row in fresh)
        signal_members(fresh, signal.SIGTERM)

    found = scan()
    if not found:
        return True
    term(found)
    end = time.monotonic() + grace
    while time.monotonic() < end:
        if reap:
            reap()
        found = scan()
        if not found:
            return True
        term(found)
        time.sleep(0.2)
    signal_members(scan(), signal.SIGKILL)
    time.sleep(0.5)
    return scan() == []


# --- running as the account -------------------------------------------------------------


def account_env(cfg, ws=None):
    env = {"HOME": cfg["home"], "USER": cfg["user"], "LOGNAME": cfg["user"], "SHELL": "/bin/zsh",
           "LANG": "en_US.UTF-8", "PATH": cfg["path"]}
    if ws:
        env["TMPDIR"] = ws + "/.agent-run/tmp/"
    return env


def as_account(cfg, argv, env, launchd=False):
    """argv run as the account through sudo (root may), with exactly ``env``. With ``launchd``
    in the account's own launchd context ("Background"), as a daemon of the account would."""
    cmd = ["/usr/bin/sudo", "-n", "-u", cfg["user"], "/usr/bin/env", "-i"]
    cmd += ["%s=%s" % item for item in sorted(env.items())] + list(argv)
    if launchd:
        cmd = ["/bin/launchctl", "asuser", str(cfg["uid"])] + cmd
    return cmd


def helper(cfg, verb, ws, job=None):
    extra = [] if job is None else [json.dumps(job, sort_keys=True)]
    return as_account(cfg, ["/usr/bin/python3", "-I", PROGRAM, verb, ws] + extra, account_env(cfg))


def workspace(cfg, run, attempt):
    return os.path.join(cfg["workspaces"], "ws-%s-%s" % (run, attempt[:8]))


CODE_TOOLS = "Bash,Read,Edit,Write,Grep,Glob,WebSearch,WebFetch"


def code_settings(cfg, ws):
    """Claude's own command sandbox for claude-code. Every command the worker runs (tests, hooks and
    build scripts of the repository included) may read and write only the workspace's clone and cache,
    reach only the listed hosts, and not look at other processes: the token sits in the environment
    of the Claude process, which any unsandboxed process of the account could read. No command
    may leave the sandbox, and Claude does not start without it. They may read HOME but not write there:
    Claude starts zsh outside the sandbox too, token included, and that runs $HOME/.zshenv."""
    return {
        "sandbox": {
            "enabled": True, "failIfUnavailable": True, "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False, "excludedCommands": [],
            "credentials": {"envVars": [{"name": "CLAUDE_CODE_OAUTH_TOKEN", "mode": "deny"}]},
            "network": {"allowedDomains": list(cfg.get("code_domains", ())), "strictAllowlist": True},
            "filesystem": {"allowRead": [ws + "/home"], "denyWrite": [ws + "/home"]},
        },
        # The file tools run outside that sandbox: these keep them in the same two folders, and off the
        # clone's git configuration and hooks, which Claude's own git calls would act on outside it.
        "permissions": {"blockReadsOutsideWorkingDirectories": True, "blockWritesOutsideWorkingDirectories": True,
                        "deny": ["Edit(.git/config)", "Edit(.git/hooks/**)"]},
        "attribution": {"commit": "", "pr": ""},
    }


def profile_argv(cfg, spec, ws):
    profile = spec["profile"]
    if profile == "codex-scout":
        argv = [cfg["codex"], "exec", "--ephemeral", "--json", "--skip-git-repo-check", "-s", "read-only",
                "-c", "approval_policy=never", "-m", spec["model"], "-c", "model_reasoning_effort=%s" % spec["effort"],
                "-C", ws, "-o", ws + "/.agent-run/report.out", "-"]
        return argv, {"CODEX_HOME": cfg["home"] + "/.codex"}
    if profile == "claude-scout":
        # Web search and page fetch only: no shell and no file tool, so nothing on this Mac can be
        # read, written or run. No settings, hooks, skills or MCP servers of the account.
        argv = [cfg["claude"], "-p", "--model", spec["model"], "--effort", spec["effort"],
                "--tools", "WebSearch,WebFetch", "--allowedTools", "WebSearch,WebFetch",
                "--permission-mode", "dontAsk", "--setting-sources", "", "--strict-mcp-config",
                "--disable-slash-commands", "--no-session-persistence", "--output-format", "text"]
        # A config directory of its own, removed with the workspace.
        return argv, {"CLAUDE_CONFIG_DIR": ws + "/.agent-run/claude", "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1"}
    if profile == "claude-code":
        argv = [cfg["claude"], "-p", "--model", spec["model"], "--effort", spec["effort"],
                "--tools", CODE_TOOLS, "--allowedTools", CODE_TOOLS, "--add-dir", ws + "/cache",
                "--settings", json.dumps(code_settings(cfg, ws), sort_keys=True),
                "--permission-mode", "dontAsk", "--setting-sources", "", "--strict-mcp-config",
                "--disable-slash-commands", "--no-session-persistence", "--output-format", "text"]
        # HOME is an empty folder of the workspace that nothing writes to (code_settings). Tool caches
        # (uv, prek, npm) get a folder of their own there and go with it.
        # The certificate file: uv's default asks a macOS service that the sandbox does not reach.
        return argv, {"CLAUDE_CONFIG_DIR": ws + "/.agent-run/claude", "CLAUDE_CODE_TMPDIR": ws + "/.agent-run/tmp",
                      "HOME": ws + "/home", "XDG_CACHE_HOME": ws + "/cache", "XDG_DATA_HOME": ws + "/cache/data",
                      "npm_config_cache": ws + "/cache/npm", "SSL_CERT_FILE": "/etc/ssl/cert.pem"}
    if profile == "selfcheck":
        return ["/bin/sh", "-c", SELFCHECK, "selfcheck", cfg["user"], cfg["owner_home"]], {}
    if profile == "selfcheck-sleep":
        return ["/bin/sh", "-c", SELFCHECK_SLEEP], {}
    raise Refused("profile %r has no argv" % profile, EX_SOFTWARE)  # parse_spec refused it already


def worker_command(cfg, spec, ws):
    argv, extra = profile_argv(cfg, spec, ws)
    env = account_env(cfg, ws)
    env.update(extra)
    # cd as the account; the starter's own directory is / (root's would be unreadable).
    script = 'umask 077; cd "$1" || exit 70; shift; exec "$@"'
    places = [ws]
    if spec["profile"] in CLAUDE_PROFILES:
        # The token is the first line of stdin (worker_input): on a command line every account
        # could read it in `ps`, and sudo would log it. Claude gets the rest through a pipe: it reads
        # a file on stdin from the start again, token included. The final message goes to report.out.
        script = ('umask 077; cd "$1" || exit 70; out=$2; shift 2; IFS= read -r CLAUDE_CODE_OAUTH_TOKEN || exit 70; '
                  '/bin/cat | CLAUDE_CODE_OAUTH_TOKEN=$CLAUDE_CODE_OAUTH_TOKEN "$@" > "$out"')
        places = [ws + "/repo" if spec["profile"] == "claude-code" else ws, ws + "/.agent-run/report.out"]
    shell = ["/bin/sh", "-c", script, "agent-run-vibe"]
    return as_account(cfg, shell + places + argv, env, launchd=True)


def worker_input(spec, token):
    return ((token + "\n" if token else "") + spec["brief"]).encode()


# --- verbs ----------------------------------------------------------------------------------


def cmd_token_store(cfg, caller, account):
    """Keep the account's token, readable by root only. Not in the sudoers rule."""
    if not set(CLAUDE_PROFILES) & set(cfg.get("profiles", ())):
        raise Refused("no Claude profile is enabled here", EX_UNAVAILABLE)
    if account not in cfg.get("claude_accounts", ()):
        raise Refused("unknown claude account", EX_USAGE)
    token = read_stdin(1024).decode("ascii", "replace").strip()
    if not TOKEN_RE.fullmatch(token):
        raise Refused("stdin is not a `claude setup-token` token")
    folder = tokens_dir(cfg)
    fd, tmp = tempfile.mkstemp(prefix=".token-", dir=folder)  # mode 0600
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(token + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, os.path.join(folder, account))
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    audit(cfg, verb="token-store", account=account, caller=caller)
    return 0


def cmd_start(cfg, caller):
    line, rest = read_job(int(cfg.get("max_input_bytes", 1 << 20)))
    spec = parse_spec(cfg, line, caller)
    if "source" not in spec and (rest or os.read(0, 1)):
        raise Refused("input after the job")
    check_groups(cfg)
    token = read_token(cfg, spec["account"]) if spec["profile"] in CLAUDE_PROFILES else None
    attempt, run, profile = spec["attempt"], spec["run"], spec["profile"]
    # Before anything exists: a stop during the start is seen, and the worker is not launched.
    stop = {"signal": None}

    def on_signal(signum, _frame):
        stop["signal"] = signum

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, on_signal)
    rdir = run_dir(cfg, attempt)
    try:
        os.mkdir(rdir, 0o700)
    except FileExistsError:
        raise Refused("attempt %s was already started" % attempt, EX_TEMPFAIL) from None
    ws = workspace(cfg, run, attempt)
    record = {"attempt": attempt, "run": run, "profile": profile, "model": spec.get("model"),
              "effort": spec.get("effort"), "account": spec.get("account"), "workspace": ws, "caller": caller, "state": "starting",
              "starter_pid": os.getpid(), "starter_start": start_time(os.getpid()),
              "created": time.time()}
    write_record(rdir, record)
    made = subprocess.run(helper(cfg, "_mkws", ws), cwd="/", stdin=subprocess.DEVNULL,
                          capture_output=True, text=True)
    if made.returncode:
        record.update(state="failed", error="workspace not created")
        write_record(rdir, record)
        raise Refused("workspace %s not created: %s" % (ws, made.stderr.strip()[-300:]), EX_TEMPFAIL)
    record["workspace_made"] = True
    if stop["signal"]:
        return stopped_before_launch(cfg, record, rdir, stop["signal"])
    write_record(rdir, record)
    if profile == "claude-code":
        record["code"] = clone(cfg, spec, ws, stop, record, rdir, rest)
        if stop["signal"]:
            return stopped_before_launch(cfg, record, rdir, stop["signal"])
        write_record(rdir, record)
    limit = float(cfg.get("max_runtime_s", 12 * 3600))
    if profile.startswith("selfcheck"):
        limit = min(limit, 120.0)
    grace = float(cfg.get("stop_grace_s", 30))
    with tempfile.TemporaryFile(dir=rdir) as brief:
        brief.write(worker_input(spec, token))
        brief.flush()
        brief.seek(0)
        if stop["signal"]:  # a stop during the preparation: still nothing launched
            return stopped_before_launch(cfg, record, rdir, stop["signal"])
        # stdout and stderr are the caller's: the worker's output goes straight through, root
        # never reads it. A stop from here on is handled by supervise() right after the launch.
        child = subprocess.Popen(worker_command(cfg, spec, ws), cwd="/", stdin=brief,
                                 start_new_session=True)
    try:
        record.update(state="running", pgid=child.pid, started=time.time())
        record["leader_start"] = start_time(child.pid)
        write_record(rdir, record)
        audit(cfg, verb="start", attempt=attempt, run=run, profile=profile, model=spec.get("model"),
              effort=spec.get("effort"), caller=caller,
              **({"account": spec["account"]} if token else {}))
        rc, reason = supervise(cfg, record, rdir, child, stop, limit, grace)
    except BaseException:
        # The worker must not outlive a starter that fails after the launch.
        end_worker(cfg, record, child, grace)
        raise
    exit_code = rc if rc >= 0 else 128 - rc
    record.update(state="exited", exit=exit_code, ended=time.time(), reason=reason)
    write_record(rdir, record)
    audit(cfg, verb="exit", attempt=attempt, exit=exit_code, reason=reason,
          seconds=round(record["ended"] - record["started"], 1))
    return exit_code


def clone(cfg, spec, ws, stop, record, rdir, rest=b""):
    """The repository in <ws>/repo, cloned by the account without any login: what is public, or the
    bundle the caller sent along (``source``). Returns {"base": <commit>, "branch": <the worker's branch or "">}."""
    branch = "impl/" + spec["run"] if "author" in spec else ""
    job = {"repo": spec["repo"], "base": spec.get("base", ""), "branch": branch, "author": spec.get("author"),
           "source": spec.get("source", 0)}
    with tempfile.TemporaryFile(dir=rdir) as out:
        child = subprocess.Popen(helper(cfg, "_clone", ws, job), cwd="/", stdout=out, start_new_session=True,
                                 stdin=subprocess.PIPE if job["source"] else subprocess.DEVNULL)
        if job["source"]:
            threading.Thread(target=feed, args=(rest, job["source"], child.stdin), daemon=True).start()
        leader = {"pgid": child.pid, "leader_start": start_time(child.pid)}
        end = time.monotonic() + float(cfg.get("clone_timeout_s", 900))
        while child.poll() is None:
            if stop["signal"] or time.monotonic() > end:
                end_worker(cfg, leader, child, 10)  # git with it: cleanup must find nothing that still writes
                break
            time.sleep(0.1)
        out.seek(0)
        head = out.read(64).decode("ascii", "replace").strip()
    if not stop["signal"] and (child.returncode or not SHA_RE.fullmatch(head)):
        record.update(state="failed", error="repository not cloned")
        write_record(rdir, record)
        raise Refused("%s not cloned%s" % (spec["repo"], "" if job["source"] else " (is it public?)"), EX_UNAVAILABLE)
    return {"base": head, "branch": branch}


def supervise(cfg, record, rdir, child, stop, limit, grace):
    """Wait for the worker and every process it left; remember its processes and groups every
    second. Returns (exit status, reason it was stopped or None)."""
    leftover = float(cfg.get("leftover_grace_s", 300))
    t0, rc, ended_at, reason = time.monotonic(), None, None, None
    next_look = t0
    while True:
        if rc is None:
            rc = child.poll()
            if rc is not None:
                ended_at = time.monotonic()
        if time.monotonic() >= next_look:
            found = members(cfg, record)
            if remember(record.setdefault("known", {}), found, record.get("pgid")):
                write_record(rdir, record)
            if rc is not None and found == []:
                break
            next_look = time.monotonic() + 1
        if reason is None and stop["signal"]:
            reason = "stopped by signal %d" % stop["signal"]
        if reason is None and time.monotonic() - t0 > limit:
            reason = "runtime limit of %.0f s reached" % limit
        if reason is None and ended_at is not None and time.monotonic() - ended_at > leftover:
            reason = "worker exited, processes it left still ran after %.0f s" % leftover
        if reason is not None:
            say(reason + ": stopping the worker's processes")
            if not stop_group(cfg, record, grace, reap=child.poll):
                record["left"] = True  # status, stop and cleanup still look for them
            if rc is None:
                rc = child.wait()
            return rc, reason
        time.sleep(0.25)
    return rc, reason


def stopped_before_launch(cfg, record, rdir, signum):
    record.update(state="exited", exit=128 + signum, ended=time.time(),
                  reason="stopped by signal %d before the worker started" % signum)
    write_record(rdir, record)
    audit(cfg, verb="start", attempt=record["attempt"], run=record["run"], profile=record["profile"],
          caller=record["caller"], exit=record["exit"], reason=record["reason"])
    return record["exit"]


def end_worker(cfg, record, child, grace):
    """After a failure past the launch: KILL the worker's group while its leader is our
    unreaped child (its pid and group id cannot belong to anyone else then), reap it, then stop
    what is left (descendants in other groups) by identity."""
    seen = {}
    try:
        remember(seen, members(cfg, record), record.get("pgid"))  # before their parents die
    except Exception as exc:
        say("could not list the worker's processes: %s" % exc)
    if child.returncode is None:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        child.wait()
    try:
        stop_group(cfg, record, grace, seen=seen)
    except Exception as exc:  # the original error is the one to report
        say("could not stop what the worker left: %s" % exc)


def cmd_stop(cfg, caller):
    attempt = read_attempt()
    record = read_record(cfg, attempt)
    grace = float(cfg.get("stop_grace_s", 30))
    if record.get("state") in ("starting", "running") and alive(record.get("starter_pid"),
                                                                record.get("starter_start")):
        try:
            os.kill(record["starter_pid"], signal.SIGTERM)
        except ProcessLookupError:
            pass
        # The starter stops its worker itself (or does not launch it); wait for its record.
        end = time.monotonic() + grace + 10
        while time.monotonic() < end and alive(record.get("starter_pid"), record.get("starter_start")):
            record = read_record(cfg, attempt)
            if record.get("state") not in ("starting", "running"):
                break
            time.sleep(0.2)
        record = read_record(cfg, attempt)
    empty = stop_group(cfg, record, grace)
    audit(cfg, verb="stop", attempt=attempt, caller=caller, empty=empty)
    if not empty:
        say("the worker's processes are not all gone")
        return 1
    return 0


def cmd_status(cfg, _caller):
    attempt = read_attempt()
    try:
        record = read_record(cfg, attempt)
    except Refused as exc:
        if exc.code != 1:
            raise
        print(json.dumps({"attempt": attempt, "state": "unknown"}))
        return 0
    found = members(cfg, record)
    state = record.get("state")
    if state in ("starting", "running") and not alive(record.get("starter_pid"), record.get("starter_start")):
        state = "lost"  # the starter died without recording an end
    out = {"attempt": attempt, "state": state, "exit": record.get("exit"), "reason": record.get("reason"),
           "worker_started": record.get("pgid") is not None, "profile": record.get("profile"),
           "processes": None if found is None else len(found),
           "cpu_seconds": None if found is None else int(sum(row[4] for row in found))}
    print(json.dumps(out, sort_keys=True))
    return 0


def _finished(cfg, record):
    if record.get("state") in ("starting", "running") and alive(record.get("starter_pid"),
                                                                record.get("starter_start")):
        raise Refused("attempt %s is still running" % record["attempt"], EX_TEMPFAIL)
    if members(cfg, record):
        raise Refused("attempt %s still has processes" % record["attempt"], EX_TEMPFAIL)


def cmd_collect(cfg, caller):
    attempt = read_attempt()
    record = read_record(cfg, attempt)
    _finished(cfg, record)
    if not record.get("workspace_made"):
        print(json.dumps({"files": {}}))
        audit(cfg, verb="collect", attempt=attempt, caller=caller, exit=0, bytes=0)
        return 0
    limit = int(cfg.get("max_collect_bytes", 1 << 20))
    child = subprocess.Popen(helper(cfg, "_collect", record["workspace"], record.get("code")), cwd="/", stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE)
    # Root passes the bytes on without reading them as data, up to the limit.
    data = child.stdout.read(limit + 1)
    if len(data) > limit:
        child.kill()
        child.wait()
        raise Refused("collect output larger than %d bytes" % limit, EX_SOFTWARE)
    rc = child.wait()
    sys.stdout.buffer.write(data)
    sys.stdout.flush()
    audit(cfg, verb="collect", attempt=attempt, caller=caller, exit=rc, bytes=len(data))
    return rc


def cmd_cleanup(cfg, caller):
    attempt = read_attempt()
    record = read_record(cfg, attempt)
    _finished(cfg, record)
    if record.get("workspace_made"):
        removed = subprocess.run(helper(cfg, "_cleanup", record["workspace"]), cwd="/",
                                 stdin=subprocess.DEVNULL, capture_output=True, text=True)
        if removed.returncode:
            raise Refused("workspace not removed: %s" % removed.stderr.strip()[-300:], EX_SOFTWARE)
    rdir = run_dir(cfg, attempt)
    for name in os.listdir(rdir):
        os.unlink(os.path.join(rdir, name))
    os.rmdir(rdir)
    audit(cfg, verb="cleanup", attempt=attempt, caller=caller)
    return 0


# --- helpers that run as the account -----------------------------------------------------


def _own_workspace(cfg, ws):
    name = os.path.basename(ws)
    if os.path.dirname(ws) != cfg["workspaces"] or not name.startswith("ws-") or "/" in name:
        raise Refused("not a starter workspace: %s" % ws, EX_USAGE)
    return ws


def helper_mkws(cfg, ws):
    os.umask(0o077)
    os.mkdir(ws, 0o700)  # FileExistsError when the name exists (also as a symlink)
    for sub in (".agent-run", ".agent-run/tmp"):
        os.mkdir(os.path.join(ws, sub), 0o700)
    return 0


def read_result_file(path, limit):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {"skipped": "missing"}
    except OSError as exc:
        return {"skipped": "not opened (%s)" % (exc.strerror or exc.errno)}
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return {"skipped": "not a regular file"}
        chunks, size = [], 0
        while size <= limit:
            chunk = os.read(fd, min(65536, limit + 1 - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        data = b"".join(chunks)
    finally:
        os.close(fd)
    return {"text": data[:limit].decode("utf-8", "replace"), "truncated": len(data) > limit}


def git_env(cfg, protocol=None):
    """Git without any configuration but the clone's, any login or prompt."""
    return {"PATH": "/usr/bin:/bin", "HOME": "/var/empty", "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0",
            "GIT_ALLOW_PROTOCOL": protocol or cfg.get("clone_protocol", "https"),
            "GIT_NO_LAZY_FETCH": "1", "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1"}


def helper_clone(cfg, ws, job):
    """Clone, start the worker's branch and name its author. Before the worker: the clone holds
    nothing of its own yet. Prints the commit the work starts from."""
    repo, git = os.path.join(ws, "repo"), cfg["git"]
    os.umask(0o077)
    for name in ("home", "cache"):
        os.mkdir(os.path.join(ws, name), 0o700)
    url = "%s/%s.git" % (cfg.get("clone_base", "https://github.com"), job["repo"])
    origin, bundle = url, os.path.join(ws, "source.bundle")
    if job.get("source"):
        with open(bundle, "wb") as handle:
            shutil.copyfileobj(sys.stdin.buffer, handle)
        if os.path.getsize(bundle) != job["source"]:
            raise Refused("the code did not arrive complete")
        origin = bundle

    def run(*args):
        return subprocess.run([git, "-c", "credential.helper="] + list(args), cwd=ws, check=True,
                              env=git_env(cfg, "file" if job.get("source") else None),
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True).stdout.strip()

    run("clone", "--quiet", *(["--branch", job["base"]] if job["base"] else []), "--", origin, repo)
    if job.get("source"):
        os.unlink(bundle)
        run("-C", repo, "remote", "set-url", "origin", url)
    if job["branch"]:
        run("-C", repo, "config", "user.name", job["author"]["name"])
        run("-C", repo, "config", "user.email", job["author"]["email"])
        run("-C", repo, "checkout", "--quiet", "--no-track", "-b", job["branch"])
    print(run("-C", repo, "rev-parse", "--verify", "HEAD^{commit}"))
    return 0


def git_jail(cfg, ws):
    """sandbox-exec prefix for git in a clone a worker has written to: whatever its configuration
    names, only git's own programs run, without network, without another file below /Users, without
    a write and without a look at other processes."""
    git = os.path.realpath(cfg["git"])
    q = json.dumps  # a quoted path, as the profile language wants it
    rules = ["(version 1)", "(allow default)", "(deny network*)", "(deny process-info* (target others))",
             "(deny file-write*)", '(allow file-write* (literal "/dev/null"))',
             "(deny file-read* (subpath %s))" % q(os.path.dirname(cfg["home"])),
             "(allow file-read-metadata)", "(allow file-read* (subpath %s))" % q(ws),
             "(deny process-exec*)", "(allow process-exec* (subpath %s))" % q(os.path.dirname(os.path.dirname(git)))]
    return ["/usr/bin/sandbox-exec", "-p", "".join(rules), git, "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
            "-C", os.path.join(ws, "repo")]


def collect_bundle(cfg, ws, code):
    """The commits of the worker's branch since the clone's start as a git bundle, base64: data for the
    caller to check, never a repository it opens."""
    git, env = git_jail(cfg, ws), git_env(cfg)

    def run(*args):
        return subprocess.run(git + list(args), env=env, cwd="/", stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=300)

    ref = "refs/heads/" + code["branch"]
    head = run("rev-parse", "--verify", "--quiet", ref + "^{commit}")
    sha = head.stdout.decode("ascii", "replace").strip()
    if head.returncode or not SHA_RE.fullmatch(sha):
        return {"state": "failed", "reason": "no readable branch %s" % code["branch"]}
    status = run("status", "--porcelain", "--untracked-files=all", "--ignore-submodules=all")
    out = {"head": sha, "base": code["base"], "branch": code["branch"],
           "clean": status.returncode == 0 and not status.stdout.strip()}
    if sha == code["base"]:
        return dict(out, state="none")
    limit = int(cfg.get("max_bundle_bytes", 20 << 20))
    child = subprocess.Popen(git + ["bundle", "create", "--quiet", "-", ref, "^" + code["base"]], env=env, cwd="/",
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    data = child.stdout.read(limit + 1)
    if len(data) > limit:
        child.kill()
        child.wait()
        return dict(out, state="failed", reason="the commits are larger than %d bytes" % limit)
    error = child.stderr.read(2000).decode("utf-8", "replace").strip()
    if child.wait():
        return dict(out, state="failed", reason="git bundle: %s" % error[-300:])
    return dict(out, state="bundle", data=base64.b64encode(data).decode("ascii"))


def helper_collect(cfg, ws, code=None):
    limit = int(cfg.get("max_report_bytes", 256 * 1024))
    results = os.path.join(ws, ".agent-run")
    files = {name: read_result_file(os.path.join(results, name), limit) for name in RESULT_FILES}
    answer = {"files": files}
    if code and code.get("branch"):
        try:
            answer["bundle"] = collect_bundle(cfg, ws, code)
        except (OSError, subprocess.SubprocessError) as exc:  # the report still goes out
            answer["bundle"] = {"state": "failed", "reason": type(exc).__name__}
    sys.stdout.write(json.dumps(answer, sort_keys=True) + "\n")
    return 0


def helper_cleanup(cfg, ws):
    if os.path.islink(ws):
        os.unlink(ws)
    elif os.path.lexists(ws):
        # A test or tool of the worker may leave a folder without write permission.
        for root, folders, _files in os.walk(ws):
            for folder in folders:
                if not os.path.islink(os.path.join(root, folder)):
                    os.chmod(os.path.join(root, folder), 0o700)
        shutil.rmtree(ws)
    return 0


def run_helper(cfg, verb, ws, job=None):
    if os.getuid() != cfg["uid"] or os.geteuid() != cfg["uid"]:
        raise Refused("%s runs only as %s" % (verb, cfg["user"]), EX_USAGE)
    ws = _own_workspace(cfg, ws)
    if verb == "_clone":
        return helper_clone(cfg, ws, json.loads(job))
    if verb == "_collect":
        return helper_collect(cfg, ws, json.loads(job) if job else None)
    return {"_mkws": helper_mkws, "_cleanup": helper_cleanup}[verb](cfg, ws)


def main(argv):
    if argv and argv[0] in HELPERS and len(argv) in (2, 3):
        verb = argv[0]
    elif len(argv) == 2 and argv[0] in ROOT_VERBS:
        verb = argv[0]
    elif len(argv) == 1 and argv[0] in VERBS:
        verb = argv[0]
    else:
        say("usage: agent-run-vibe start|stop|status|collect|cleanup (input on stdin)")
        return EX_USAGE
    os.umask(0o077)
    cfg = None
    try:
        cfg = load_config()
        if verb in HELPERS:
            return run_helper(cfg, verb, *argv[1:])
        os.chdir("/")
        caller = check_caller(cfg)
        if verb == "token-store":
            return cmd_token_store(cfg, caller, argv[1])
        return {"start": cmd_start, "stop": cmd_stop, "status": cmd_status, "collect": cmd_collect,
                "cleanup": cmd_cleanup}[verb](cfg, caller)
    except Refused as exc:
        say("refused: %s" % exc)
        if cfg is not None and verb in VERBS + ROOT_VERBS and verb != "status":
            audit(cfg, verb=verb, refused=str(exc)[:300], exit=exc.code)
        return exc.code
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        say("error: %s" % exc)
        return EX_SOFTWARE


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
