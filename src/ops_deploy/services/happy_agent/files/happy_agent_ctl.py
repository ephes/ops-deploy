#!/usr/bin/python3 -I
"""happy-agent-ctl: owner tool for a Happy Agent daemon that runs as an agent account.

Installed root-owned by ops-deploy happy_agent; run it with sudo. Before it
touches anything of the daemon (token, socket, Tailcat files, projects) it drops
to the agent account for good, so the account's files never steer root. It
never prints a token, except into the private file `connection` writes, and
prints only validated short values from the daemon (and, for `connection
--json`, the daemon's Tailcat address, which the deploy controller reads).

  health [--wait SECONDS]        launchd state, API readiness, Tailcat, accounts
  claude-token [ACCOUNT|--new]   save a `claude setup-token` token (read from stdin);
                                 --new: a further account (a free declared one, or
                                 POST /v0/providers where the daemon offers it)
  codex-login                    Codex device login as the agent account
  verify [ACCOUNT ...]           one inference check per account
  connection --output FILE       [connections.<id>] entry for the owner's Happy
  connection --json              id, name, Tailcat address and port as JSON on
                                 stdout (no token), for the deploy controller
  node-name [--check [--name N]] set the daemon's display name (config.node.name);
                                 --check: print current/changed against the
                                 configured (or planned) name, change nothing
  selftest                       a terminal in the daemon proves who it runs as

Python 3.9+, stdlib only.
"""

import argparse
import base64
import contextlib
import fcntl
import getpass
import glob
import http.client
import json
import os
import pwd
import re
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
# Daemon values that may reach a terminal or deploy log: short and of the
# expected shape, never long enough to carry a 43-character API token.
WORD = re.compile(r"[a-z0-9_-]{1,32}")
SHAPES = {
    "word": WORD,
    "version": re.compile(r"[0-9]{4}\.[0-9]{1,2}\.[0-9]{1,3}([.+-][A-Za-z0-9]{1,12})?"),
    "model": re.compile(r"[A-Za-z0-9._:/-]{1,32}"),
    "bool": re.compile(r"True|False|true|false"),
    "number": re.compile(r"[0-9]{1,6}"),
}


def clean(value, shape="word"):
    """A daemon value of the expected shape, else "?"."""
    text = str(value)
    return text if SHAPES[shape].fullmatch(text) else "?"


def daemon_version(value):
    """The version from GET /v0/health: {"protocol": 22, "daemon": "2026.12.3"} (a plain string before)."""
    if not isinstance(value, dict):
        return clean(value, "version")
    text = clean(value.get("daemon", "?"), "version")
    if "protocol" in value:
        text += ", protocol %s" % clean(value["protocol"], "number")
    return text


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout=60):
        super().__init__("localhost", timeout=timeout)
        self.socket_path = path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self.socket_path)
        self.sock = sock


def load(instance):
    if instance:
        path = os.path.join(HERE, instance + ".json")
    else:
        found = sorted(glob.glob(os.path.join(HERE, "*.json")))
        if len(found) != 1:
            sys.exit("happy-agent-ctl: pass --instance (configured: %s)" % ", ".join(
                os.path.basename(p)[:-5] for p in found))
        path = found[0]
    with open(path) as handle:
        return json.load(handle)


def agent_dir(cfg):
    return os.path.join(cfg["home"], ".happy", "agent")


def token(cfg):
    with open(os.path.join(agent_dir(cfg), "token")) as handle:
        return handle.read().strip()


def api(cfg, method, path, body=None, timeout=60):
    conn = UnixConnection(os.path.join(agent_dir(cfg), "server.sock"), timeout=timeout)
    headers = {"Authorization": "Bearer " + token(cfg)}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=data, headers=headers)
    response = conn.getresponse()
    raw = response.read()
    conn.close()
    try:
        parsed = json.loads(raw) if raw else {}
    except ValueError:
        parsed = {"raw": raw[:200].decode("utf-8", "replace")}
    return response.status, parsed


def as_user(cfg, args, **kwargs):
    env = [
        "HOME=" + cfg["home"], "USER=" + cfg["user"], "LOGNAME=" + cfg["user"], "SHELL=/bin/zsh",
        "PATH=" + cfg["path"], "CODEX_HOME=" + os.path.join(cfg["home"], ".codex"),
    ]
    uid = str(pwd.getpwnam(cfg["user"]).pw_uid)
    command = ["/bin/launchctl", "asuser", uid, "/usr/bin/sudo", "-n", "-u", cfg["user"], "/usr/bin/env", "-i", *env]
    return subprocess.run([*command, *args], cwd=cfg["home"], **kwargs)


def need_root():
    if os.geteuid() != 0:
        sys.exit("happy-agent-ctl: run with sudo")


def become_agent(cfg):
    """Drop root for good: from here on the kernel checks every file and socket as the agent."""
    entry = pwd.getpwnam(cfg["user"])
    if entry.pw_uid == 0 or entry.pw_gid == 0:
        sys.exit("happy-agent-ctl: the agent account must not be root")
    os.setgroups([])
    os.setgid(entry.pw_gid)
    os.setuid(entry.pw_uid)
    if os.getuid() != entry.pw_uid or os.geteuid() != entry.pw_uid:
        sys.exit("happy-agent-ctl: could not drop to %s" % cfg["user"])
    os.environ.update(HOME=cfg["home"], USER=cfg["user"], LOGNAME=cfg["user"])
    os.chdir("/")


def launchd_state(cfg):
    result = subprocess.run(["/bin/launchctl", "print", "system/" + cfg["label"]], capture_output=True, text=True)
    if result.returncode:
        return "not loaded"
    for line in result.stdout.splitlines():
        if line.strip().startswith("state = "):
            return line.strip()[8:]
    return "loaded"


def health(cfg, wait, state):
    deadline = time.time() + wait
    last = "no answer"
    while True:
        try:
            status, body = api(cfg, "GET", "/v0/health", timeout=10)
            if status == 200 and body.get("status") == "ready" and body.get("ready", True):
                break
            last = "HTTP %d %s" % (status, clean(body.get("status")))
        except (OSError, http.client.HTTPException) as error:
            last = type(error).__name__
        if time.time() >= deadline:
            print("launchd: %s" % state)
            sys.exit("happy-agent-ctl: daemon not ready (%s)" % last)
        time.sleep(2)
    print("launchd: %s" % state)
    print("api: ready (version %s)" % daemon_version(body.get("version", "?")))
    if cfg["tailcat_enabled"]:
        address = os.path.join(agent_dir(cfg), "tailcat", "address")
        while not os.path.exists(address) and time.time() < deadline:
            time.sleep(2)
        if not os.path.exists(address):
            sys.exit("happy-agent-ctl: Tailcat has no address yet")
        print("tailcat: open on port %d" % cfg["tailcat_port"])
    status, config = api(cfg, "GET", "/v0/config")
    if status != 200:
        sys.exit("happy-agent-ctl: reading the daemon config failed: HTTP %d" % status)
    for provider in providers(config):
        print("account %s: type=%s enabled=%s credential=%s" % (
            clean(provider["id"]), clean(provider["type"]), clean(provider["enabled"], "bool"),
            clean(provider["credential"])))


def providers(config):
    found = config.get("providers") or config.get("config", {}).get("providers") or []
    if isinstance(found, dict):
        found = [dict(value, id=key) for key, value in found.items()]
    rows = []
    for item in found:
        if not isinstance(item, dict):
            continue
        credential = item.get("credential")
        if isinstance(credential, dict):
            credential = credential.get("source") or credential.get("status")
        rows.append({
            "id": item.get("id") or item.get("providerId"),
            "type": item.get("type"),
            "enabled": item.get("enabled"),
            "credential": credential,
        })
    return rows


def read_secret(prompt):
    if sys.stdin.isatty():
        value = getpass.getpass(prompt)
    else:
        value = sys.stdin.readline()
    value = value.strip()
    if not value:
        sys.exit("happy-agent-ctl: nothing read")
    return value


def verify_accounts(cfg, accounts):
    failed = False
    for account in accounts:
        status, body = api(cfg, "POST", "/v0/providers/%s/verify" % account, {"level": "inference"}, timeout=180)
        outcome = clean(body.get("status")) if status == 200 else "HTTP %d" % status
        model = (" (%s)" % clean(body.get("modelId", ""), "model")) if outcome == "passed" else ""
        print("verify %s: %s%s" % (clean(account), outcome, model))
        failed = failed or outcome != "passed"
    return not failed


def capabilities(cfg):
    status, body = api(cfg, "GET", "/v0/health", timeout=10)
    if status != 200:
        sys.exit("happy-agent-ctl: reading the daemon health failed: HTTP %d" % status)
    found = body.get("capabilities")
    return found if isinstance(found, dict) else {}


def free_claude_account(cfg):
    """The first declared further Claude account the daemon still has switched off.

    Daemons without `POST /v0/providers` (Happy Agent 2026.12.3) cannot add an
    account; the deploy declares them in happy.toml (`claude_accounts`), and an
    account turns on once it has a token.
    """
    status, config = api(cfg, "GET", "/v0/config")
    if status != 200:
        sys.exit("happy-agent-ctl: reading the daemon config failed: HTTP %d" % status)
    rows = {row["id"]: row for row in providers(config)}
    for account in cfg.get("claude_accounts", []):
        row = rows.get(account)
        if row is not None and row["type"] == "claude" and row["enabled"] is False:
            return account
    sys.exit(
        "happy-agent-ctl: this daemon cannot add accounts and has no free Claude account; "
        "add an ID to claude_accounts in the deploy config and deploy (declared: %s)"
        % (", ".join(clean(a) for a in cfg.get("claude_accounts", [])) or "none"))


@contextlib.contextmanager
def account_lock(cfg):
    """One account change at a time per daemon: choosing and filling an account."""
    fd = os.open(os.path.join(agent_dir(cfg), "happy-agent-ctl.lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def claude_token(cfg, account, new):
    declared = new and not capabilities(cfg).get("providerAccounts")
    if declared:
        # Before reading the token, so a missing account is reported at once.
        free_claude_account(cfg)
    secret = read_secret("Token from `claude setup-token`: ")
    with account_lock(cfg):
        if declared:
            # Chosen again under the lock: a run that filled an account
            # meanwhile has turned it on.
            account = free_claude_account(cfg)
            print("new account: %s" % account)
        elif new:
            status, body = api(cfg, "POST", "/v0/providers", {"type": "claude"})
            if status != 201:
                sys.exit("happy-agent-ctl: adding a Claude account failed: HTTP %d %s" % (
                    status, clean(body.get("code"))))
            account = body.get("providerId")
            if not isinstance(account, str) or not WORD.fullmatch(account):
                sys.exit("happy-agent-ctl: the daemon returned no usable account id")
            print("new account: %s" % account)
        status, body = api(cfg, "PUT", "/v0/providers/%s/token" % account, {"token": secret})
    if status != 200:
        sys.exit("happy-agent-ctl: saving the token failed: HTTP %d %s" % (status, clean(body.get("code"))))
    print("token saved for %s" % account)
    return verify_accounts(cfg, [account])


def codex_device_login(cfg):
    codex = None
    for directory in cfg["path"].split(":"):
        candidate = os.path.join(directory, "codex")
        if os.access(candidate, os.X_OK):
            codex = candidate
            break
    if codex is None:
        sys.exit("happy-agent-ctl: codex is not on the agent account's PATH")
    result = as_user(cfg, [codex, "login", "--device-auth"])
    if result.returncode:
        sys.exit("happy-agent-ctl: codex login failed")


def codex_scan(cfg):
    api(cfg, "POST", "/v0/providers/scan", {})
    return verify_accounts(cfg, ["codex"])


def toml_string(value):
    # DEL is the one control character JSON leaves literal; TOML rejects it.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def read_as_agent(cfg):
    """Tailcat address and token, read by a child that runs as the agent."""
    reader, writer = os.pipe()
    child = os.fork()
    if child == 0:
        try:
            os.close(reader)
            become_agent(cfg)
            with open(os.path.join(agent_dir(cfg), "tailcat", "address")) as handle:
                address = handle.read().strip()
            os.write(writer, json.dumps({"address": address, "token": token(cfg)}).encode())
            os._exit(0)
        except BaseException:
            os._exit(1)
    os.close(writer)
    chunks = []
    while True:
        chunk = os.read(reader, 65536)
        if not chunk:
            break
        chunks.append(chunk)
    os.close(reader)
    _, status = os.waitpid(child, 0)
    if status:
        sys.exit("happy-agent-ctl: reading the Tailcat address and token as %s failed" % cfg["user"])
    values = json.loads(b"".join(chunks))
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,200}", values["token"]) or not re.fullmatch(r"[!#-\[\]-~]{1,512}", values["address"]):
        sys.exit("happy-agent-ctl: the daemon's token or Tailcat address looks wrong")
    return values


def connection(cfg, output):
    owner_uid = int(os.environ.get("SUDO_UID", "0"))
    owner_gid = int(os.environ.get("SUDO_GID", "0"))
    if not owner_uid:
        sys.exit("happy-agent-ctl: run connection with sudo from the owner's account")
    values = read_as_agent(cfg)
    entry = "[connections.%s]\nname = %s\naddress = %s\nport = %d\ntoken = %s\n" % (
        cfg["connection_id"], toml_string(cfg["connection_name"]), toml_string(values["address"]),
        cfg["tailcat_port"], toml_string(values["token"]),
    )
    # Write as the invoking owner, not as root: the path is theirs.
    os.setgroups([])
    os.setgid(owner_gid)
    os.setuid(owner_uid)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
    descriptor = os.open(output, flags, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(entry)
    print("wrote %s (mode 0600); it holds the daemon token" % output)


def connection_json(cfg):
    """The owner's connection entry without its token: the deploy takes the
    token from its own secrets and reads only the live Tailcat address here."""
    if not cfg["tailcat_enabled"]:
        sys.exit("happy-agent-ctl: Tailcat is off for this daemon")
    values = read_as_agent(cfg)
    json.dump({
        "id": cfg["connection_id"], "name": cfg["connection_name"],
        "address": values["address"], "port": cfg["tailcat_port"],
    }, sys.stdout)
    sys.stdout.write("\n")


def wait_ready(cfg, wait):
    deadline = time.time() + wait
    while True:
        try:
            status, body = api(cfg, "GET", "/v0/health", timeout=10)
            if status == 200 and body.get("status") == "ready":
                return
        except (OSError, http.client.HTTPException):
            pass
        if time.time() >= deadline:
            sys.exit("happy-agent-ctl: daemon not ready")
        time.sleep(2)


def node_section(body):
    config = body.get("config") if isinstance(body.get("config"), dict) else body
    node = config.get("node") if isinstance(config, dict) else None
    return node if isinstance(node, dict) else {}


def node_name(cfg, check, wait, name=None):
    """The daemon's display name (`config.node.name`) through PATCH /v0/config.

    Happy Agent keeps the name in its database once it has started; `[node] name`
    in happy.toml only names a fresh installation, so the deploy sets it here.
    `name` (check only) compares with a planned name instead of the installed
    config, which a deploy rewrites only after its plan."""
    want = name if check and name else cfg.get("node_name")
    if not want:
        sys.exit("happy-agent-ctl: no node_name configured")
    if not check:
        wait_ready(cfg, wait)
    status, body = api(cfg, "GET", "/v0/config")
    if status != 200:
        sys.exit("happy-agent-ctl: reading the daemon config failed: HTTP %d" % status)
    if node_section(body).get("name") == want:
        print("current")
        return True
    if check:
        print("changed")
        return True
    status, body = api(cfg, "PATCH", "/v0/config", {"node": {"name": want}})
    if status != 200:
        sys.exit("happy-agent-ctl: setting the node name failed: HTTP %d %s" % (status, clean(body.get("code"))))
    if node_section(body).get("name") != want:
        status, body = api(cfg, "GET", "/v0/config")
        if status != 200 or node_section(body).get("name") != want:
            sys.exit("happy-agent-ctl: the daemon did not keep the node name")
    print("node name set")
    return True


def probe(output, paths):
    """Runs inside the daemon's terminal, as the agent account."""
    result = {"user": pwd.getpwuid(os.getuid()).pw_name, "umask": oct(os.umask(0o077)), "probes": {}}
    for path in paths:
        try:
            open(path, "rb").close()
            result["probes"][path] = "readable"
        except PermissionError:
            result["probes"][path] = "denied"
        except OSError as error:
            result["probes"][path] = type(error).__name__
    with open(output + ".tmp", "w") as handle:
        json.dump(result, handle)
    os.rename(output + ".tmp", output)


def selftest_checks(cfg, result):
    probes = result.get("probes") if isinstance(result.get("probes"), dict) else {}
    checks = [("session runs as %s" % cfg["user"], result.get("user") == cfg["user"], clean(result.get("user")))]
    # Every configured path must have been tried and denied; a missing entry fails.
    for path in cfg["probe_paths"]:
        outcome = probes.get(path, "not tried")
        checks.append(("cannot read %s" % path, outcome == "denied", clean(outcome)))
    return checks


def selftest(cfg):
    """Runs as the agent (become_agent): every path below is the agent's own."""
    folder = os.path.join(cfg["home"], "projects", "happy-selftest")
    os.makedirs(folder, mode=0o700, exist_ok=True)
    output = os.path.join(folder, "result-%d.json" % int(time.time()))
    status, body = api(cfg, "POST", "/v0/projects", {"path": folder})
    if status != 200:
        sys.exit("happy-agent-ctl: registering the selftest project failed: HTTP %d %s" % (status, clean(body.get("code"))))
    project = body["project"]["id"]
    try:
        workspace = project
        for _ in range(30):
            status, body = api(cfg, "GET", "/v0/workspaces/%s" % project)
            if status == 200:
                workspace = body["workspace"]["id"]
                break
            time.sleep(1)
        encoded = base64.b64encode(json.dumps(cfg["probe_paths"]).encode()).decode()
        command = "/usr/bin/python3 -I -B %s selftest-probe %s %s" % (os.path.join(HERE, "happy-agent-ctl"), output, encoded)
        status, body = api(cfg, "POST", "/v0/workspaces/%s/terminals" % workspace, {"command": command})
        if status not in (200, 201):
            sys.exit("happy-agent-ctl: opening a terminal failed: HTTP %d %s" % (status, clean(body.get("code"))))
        terminal = body["terminal"]["id"]
        for _ in range(60):
            if os.path.exists(output):
                break
            time.sleep(1)
        api(cfg, "DELETE", "/v0/workspaces/%s/terminals/%s" % (workspace, terminal))
    finally:
        api(cfg, "POST", "/v0/projects/%s/archive" % project, {})
    if not os.path.exists(output):
        sys.exit("happy-agent-ctl: the terminal wrote no result")
    with open(output) as handle:
        result = json.load(handle)
    os.unlink(output)
    checks = selftest_checks(cfg, result)
    for name, ok, detail in checks:
        print("%s %s: %s" % ("PASS" if ok else "FAIL", name, detail))
    print("umask in the session: %s" % clean(result.get("umask")))
    return all(ok for _, ok, _ in checks)


def main():
    parser = argparse.ArgumentParser(prog="happy-agent-ctl", description=__doc__.split("\n\n")[0])
    parser.add_argument("--instance", help="LaunchDaemon label (default: the only configured one)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("health").add_argument("--wait", type=int, default=0)
    token_parser = sub.add_parser("claude-token")
    token_parser.add_argument("account", nargs="?", default="claude")
    token_parser.add_argument("--new", action="store_true", help="use a further Claude account, never `claude`")
    sub.add_parser("codex-login")
    sub.add_parser("verify").add_argument("accounts", nargs="*")
    connection_parser = sub.add_parser("connection")
    connection_target = connection_parser.add_mutually_exclusive_group(required=True)
    connection_target.add_argument("--output")
    connection_target.add_argument("--json", action="store_true")
    name_parser = sub.add_parser("node-name")
    name_parser.add_argument("--check", action="store_true")
    name_parser.add_argument("--name", help="with --check: the planned name to compare with")
    name_parser.add_argument("--wait", type=int, default=120)
    sub.add_parser("selftest")
    probe_parser = sub.add_parser("selftest-probe")
    probe_parser.add_argument("output")
    probe_parser.add_argument("paths")
    args = parser.parse_args()
    if args.command == "selftest-probe":
        probe(args.output, json.loads(base64.b64decode(args.paths)))
        return
    need_root()
    os.umask(0o077)
    cfg = load(args.instance)
    if args.command == "connection":
        if args.json:
            connection_json(cfg)
        else:
            connection(cfg, args.output)
        sys.exit(0)
    # Root-only steps first, then root is dropped for every daemon call.
    state = launchd_state(cfg)
    if args.command == "codex-login":
        codex_device_login(cfg)
    become_agent(cfg)
    if args.command == "health":
        health(cfg, args.wait, state)
        return
    if args.command == "claude-token":
        ok = claude_token(cfg, args.account, args.new)
    elif args.command == "codex-login":
        ok = codex_scan(cfg)
    elif args.command == "node-name":
        if args.name is not None and not args.check:
            sys.exit("happy-agent-ctl: --name only goes with --check")
        ok = node_name(cfg, args.check, args.wait, args.name)
    elif args.command == "verify":
        status, config = api(cfg, "GET", "/v0/config")
        if status != 200:
            sys.exit("happy-agent-ctl: reading the daemon config failed: HTTP %d" % status)
        accounts = args.accounts or [p["id"] for p in providers(config) if p["enabled"] and p["credential"]]
        if not accounts:
            sys.exit("happy-agent-ctl: no account to verify")
        ok = verify_accounts(cfg, accounts)
    else:
        ok = selftest(cfg)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
