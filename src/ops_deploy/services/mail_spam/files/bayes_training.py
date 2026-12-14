"""One-shot Rspamd Bayes training from Dovecot mailboxes; payload on stdin, counts only on stdout.

``check`` reads: whether this training ran (its record exists) and how many
messages each source selects. ``apply`` selects the same messages, optionally
backs up and resets the Bayes statistics, learns every message through the
local controller and writes the record. Output never contains message data,
addresses or the Redis credential.
"""
import concurrent.futures
import fcntl
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request

ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C"}
SEARCH_LINE = re.compile(r"([0-9a-f]{32}) ([0-9]+)")
TOKEN_KEY = re.compile(rb"RS_[0-9]+")
CACHE_KEY = re.compile(rb"learned_idsX*")
# The Bayes data of Rspamd's default classifier without per-user statistics.
STATFILE_SETS = (b"BAYES_SPAM_keys", b"BAYES_HAM_keys")
MAX_FAILED_SHARE = 0.05
# Loopback only: never through a proxy from the environment.
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class Refused(Exception):
    """A fixed, data-free reason to stop."""


def record_path(payload):
    return Path(payload["state_dir"]) / (payload["id"] + ".json")


def select(source):
    command = ["doveadm", "search", "-u", source["user"], *source["query"]]
    proc = subprocess.run(command, capture_output=True, env=ENV, timeout=600)
    if proc.returncode != 0:
        raise Refused("doveadm search failed for a training source")
    found = []
    for line in proc.stdout.decode("ascii", "replace").splitlines():
        match = SEARCH_LINE.fullmatch(line.strip())
        if not match:
            raise Refused("doveadm search printed an unexpected line")
        found.append((match.group(1), match.group(2)))
    return found[-source["limit"] :]


def fetch(user, guid, uid):
    command = ["doveadm", "-f", "pager", "fetch", "-u", user, "text", "mailbox-guid", guid, "uid", uid]
    proc = subprocess.run(command, capture_output=True, env=ENV, timeout=120)
    if proc.returncode != 0 or not proc.stdout.startswith(b"text:\n"):
        return None
    return proc.stdout[len(b"text:\n") :]


def learn(controller, learn_class, message):
    """``learned``, ``skipped`` (already learned as this class) or ``failed``."""
    # Learn-Type: bulk skips Rspamd's "already in this class" probability check:
    # a training corpus is learned whole, also once the classifier agrees.
    request = urllib.request.Request(
        f"http://{controller}/learn{learn_class}", data=message, method="POST", headers={"Learn-Type": "bulk"}
    )
    try:
        with OPENER.open(request, timeout=60) as response:
            status, body = response.status, response.read(65536)
    except urllib.error.HTTPError as exc:
        status, body = exc.code, exc.read(65536)
    except (OSError, ValueError):
        return "failed"
    try:
        answer = json.loads(body or b"{}")
    except ValueError:
        answer = {}
    if status == 200 and isinstance(answer, dict) and answer.get("success") is True:
        return "learned"
    if status == 208 or "already learned" in str(answer.get("error", "") if isinstance(answer, dict) else ""):
        return "skipped"
    return "failed"


class Redis:
    """The few RESP commands the reset needs, without a client library."""

    def __init__(self, host, port, password):
        self.sock = socket.create_connection((host, port), timeout=30)
        self.file = self.sock.makefile("rb")
        if password:
            self.call(b"AUTH", password.encode())

    def call(self, *args):
        out = b"*%d\r\n" % len(args) + b"".join(b"$%d\r\n%s\r\n" % (len(arg), arg) for arg in args)
        self.sock.sendall(out)
        return self.read()

    def read(self):
        line = self.file.readline()
        if not line.endswith(b"\r\n"):
            raise Refused("Redis connection closed")
        kind, rest = line[:1], line[1:-2]
        if kind == b"-":
            raise Refused("Redis refused a command")
        if kind in (b"+", b":"):
            return int(rest) if kind == b":" else rest
        if kind == b"$":
            size = int(rest)
            if size < 0:
                return None
            data = self.file.read(size + 2)
            return data[:-2]
        if kind == b"*":
            return [self.read() for _ in range(int(rest))]
        raise Refused("Redis sent an unexpected reply")

    def scan(self, pattern):
        cursor = b"0"
        while True:
            cursor, keys = self.call(b"SCAN", cursor, b"MATCH", pattern, b"COUNT", b"1000")
            yield from keys
            if cursor == b"0":
                return


def bayes_keys(redis):
    """Every key of the Bayes statistics; refuses a layout other than the default one."""
    for name in STATFILE_SETS:
        if not set(redis.call(b"SMEMBERS", name)) <= {b"RS"}:
            raise Refused("Bayes statistics use per-user or custom prefixes; reset refused")
    # SCAN may return a key more than once.
    keys = {key for key in redis.scan(b"RS_*") if TOKEN_KEY.fullmatch(key)}
    keys |= {key for key in redis.scan(b"learned_ids*") if CACHE_KEY.fullmatch(key)}
    return sorted(keys) + [b"RS", *STATFILE_SETS]


def controller_learns(controller):
    """Learn counts per statfile symbol as the running Rspamd reports them."""
    with OPENER.open(f"http://{controller}/stat", timeout=30) as response:
        answer = json.loads(response.read(1 << 20))
    return {entry.get("symbol"): entry.get("revision") for entry in answer.get("statfiles", [])}


# Settings that point Rspamd (or rspamadm) at a Redis instance, database or key prefix.
REDIS_TARGET_KEYS = {
    "server",
    "servers", "read_servers", "write_servers", "sentinels", "sentinel_watch_time",
    "db", "database", "dbname", "prefix", "redis",
}


def configdump(section):
    """Rspamd's effective settings for ``section`` as JSON, ``None`` when the section is absent."""
    proc = subprocess.run(["rspamadm", "configdump", "-j", section], capture_output=True, env=ENV, timeout=120)
    if proc.returncode != 0:
        raise Refused("rspamadm configdump failed; reset refused")
    if proc.stdout.strip() == b"Section " + section.encode() + b" NOT FOUND":
        return None
    try:
        return json.loads(proc.stdout or b"null")
    except ValueError:
        raise Refused("rspamadm configdump printed no JSON; reset refused") from None


def redis_targets(value):
    """Every Redis target setting anywhere below ``value`` (nested sections, statfiles)."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key in REDIS_TARGET_KEYS:
                yield key, item
            yield from redis_targets(item)
    elif isinstance(value, list):
        for item in value:
            yield from redis_targets(item)


def check_redis_target(payload):
    """Rspamd's effective Redis for Bayes (and for statistics_dump) must be the one the reset connects to.

    Returns the classifier's effective ``min_learns``.
    """
    redis = configdump("redis")
    classifier = configdump("classifier")
    bayes = classifier.get("bayes") if isinstance(classifier, dict) else None
    if not isinstance(redis, dict) or not isinstance(bayes, dict) or set(classifier) != {"bayes"}:
        raise Refused("Rspamd's Redis or classifier settings are not the single default Bayes classifier; reset refused")
    expected = ("servers", f"{payload['redis_host']}:{payload['redis_port']}")
    if [target for target in redis_targets(redis) if target[0] != "redis"] != [expected]:
        raise Refused("Rspamd's Redis is not the configured single server, database 0; reset refused")
    dump = configdump("statistics_dump")
    for target in [*redis_targets(bayes), *redis_targets(dump)]:
        if target != expected:
            raise Refused("Rspamd's Bayes statistics or their dump use their own Redis target; reset refused")
    for section in (bayes, bayes.get("cache") if isinstance(bayes.get("cache"), dict) else {}):
        if section.get("cache_prefix", "learned_ids") != "learned_ids":
            raise Refused("Rspamd's learn cache uses its own prefix; reset refused")
    effective = bayes.get("min_learns", 200)
    if not isinstance(effective, int):
        raise Refused("Rspamd's classifier min_learns is unreadable; reset refused")
    return effective


def durable(path):
    """fsync a file and its directory."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


DUMP_LINE = re.compile(rb'"([^"]+)": (.*)')


def dump_summary(path):
    """The learn counters and the set of token hashes in a statistics_dump file.

    Every line must be ``"KEY": <JSON>``; a token hash must be a nonempty JSON
    object, and a key may appear only once.
    """
    counters, tokens = None, set()
    with open(path, "rb") as dump:
        for line in dump:
            match = DUMP_LINE.fullmatch(line.rstrip(b"\n"))
            if not match:
                raise Refused("the Bayes backup has an unexpected line; reset refused")
            key = match.group(1)
            try:
                value = json.loads(match.group(2))
            except ValueError:
                raise Refused("the Bayes backup has an unreadable value; reset refused") from None
            if key == b"RS":
                if counters is not None:
                    raise Refused("the Bayes backup has two counter records; reset refused")
                counters = [int(value.get("learns_spam", 0)), int(value.get("learns_ham", 0))]
            elif TOKEN_KEY.fullmatch(key):
                if not isinstance(value, dict) or not value or key in tokens:
                    raise Refused("the Bayes backup has an empty or repeated token hash; reset refused")
                tokens.add(key)
    return counters, tokens


def dump_statistics(payload, directory, stored, tokens):
    """Dump the statistics to the next numbered file; it must hold exactly ``stored`` and ``tokens``.

    Attempts are numbered (under the training lock), so the lowest number is
    the state before the first reset; no dump is ever overwritten.
    """
    pattern = re.compile(re.escape(payload["id"]) + r"\.([0-9]+)\.dump(\.partial)?")
    numbers = []
    for entry in os.listdir(directory):
        match = pattern.fullmatch(entry)
        if match and match.group(2):
            os.unlink(directory / entry)  # an interrupted attempt's leftover, never published as is
        elif match:
            numbers.append(int(match.group(1)))
    name = f"{payload['id']}.{max(numbers, default=0) + 1:03d}"
    partial, backup = directory / (name + ".dump.partial"), directory / (name + ".dump")
    try:
        # A fresh file: a writer an interrupted attempt left behind keeps only the unlinked one.
        with open(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb") as out:
            proc = subprocess.run(
                ["rspamadm", "statistics_dump", "dump"], stdout=out, stderr=subprocess.DEVNULL, env=ENV, timeout=600
            )
        if proc.returncode != 0 or partial.stat().st_size == 0:
            raise Refused("Bayes statistics backup failed; nothing was reset")
        if dump_summary(partial) != (stored, tokens):
            raise Refused("the Bayes backup does not match the statistics in Redis; nothing was reset")
        durable(partial)
        os.link(partial, backup)  # fails rather than replace an existing dump
        durable(backup)
    finally:
        if partial.exists():
            partial.unlink()
        durable(directory / ".")
    return backup


def reset(payload, directory):
    """Back up, prove the backup holds exactly the statistics in Redis, then delete them.

    Every attempt writes its own dump and never touches an earlier one: the
    first dump of a training is the state before any reset.
    """
    effective = check_redis_target(payload)
    if payload["min_learns"] < effective:
        raise Refused("min_learns is below Rspamd's classifier min_learns; reset refused")
    redis = Redis(payload["redis_host"], payload["redis_port"], payload.get("redis_password", ""))
    stored = redis.call(b"HMGET", b"RS", b"learns_spam", b"learns_ham")
    stored = [int(value) if value is not None else 0 for value in stored]
    running = controller_learns(payload["controller"])
    # The same numbers also show that this database is the one Rspamd learns into.
    if stored != [running.get("BAYES_SPAM"), running.get("BAYES_HAM")]:
        raise Refused("Redis does not hold the statistics Rspamd reports; reset refused")
    keys = bayes_keys(redis)
    tokens = {key for key in keys if TOKEN_KEY.fullmatch(key)}
    backup = None
    if tokens or any(stored):
        backup = dump_statistics(payload, directory, stored, tokens)
    deleted = 0
    for start in range(0, len(keys), 500):
        deleted += redis.call(b"DEL", *keys[start : start + 500])
    return (str(backup) if backup else None), deleted, redis


def train(payload, selections):
    counts = []

    def one(user, learn_class, guid, uid):
        message = fetch(user, guid, uid)
        return "failed" if message is None else learn(payload["controller"], learn_class, message)

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        for source, found in zip(payload["sources"], selections):
            results = list(pool.map(lambda item: one(source["user"], source["learn"], *item), found))
            counts.append({key: results.count(key) for key in ("learned", "skipped", "failed")})
    return counts


def trusted(info):
    return stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022


def state_directory(path, create=True):
    """The record/backup directory, checked from / down before anything is created or trusted.

    Every existing component must be a real directory owned by root that nobody
    else can write. Missing ones are created 0700 (with ``create``) and their
    entries synced. Returns ``None`` when it does not exist and ``create`` is off.
    """
    current = Path("/")
    for part in ("", *path.parts[1:]):
        current = current / part if part else current
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            if not create:
                return None
            try:
                os.mkdir(current, 0o700)
                durable(current)
            except FileExistsError:
                pass  # a concurrent apply created it; checked below like any existing one
            info = os.lstat(current)
        if not trusted(info):
            raise Refused("training state directory must lie in root-owned directories nobody else can write")
    return path


def class_totals(payload, selected):
    totals = {"spam": 0, "ham": 0}
    for source, count in zip(payload["sources"], selected):
        totals[source["learn"]] += count
    return totals


def check_selection(payload, selected):
    """A reset must be able to reach ``min_learns`` per class before anything is deleted."""
    if not all(selected):
        raise Refused("a training source selects no messages; nothing was changed")
    if payload["reset"] and min(class_totals(payload, selected).values()) < payload["min_learns"]:
        raise Refused("the sources select fewer than min_learns messages of a class; nothing was changed")


def check_classes(payload, redis):
    """After a reset the learn counters must reach ``min_learns`` per class, or Bayes never decides.

    Read from Redis, where each learn counts at once; the controller's /stat
    refreshes them only periodically.
    """
    if redis is None:
        return
    for count in redis.call(b"HMGET", b"RS", b"learns_spam", b"learns_ham"):
        if count is None or int(count) < payload["min_learns"]:
            raise Refused("Rspamd counts too few learns of a class; the training is not recorded as done")


def main(mode):
    payload = json.loads(sys.stdin.read())
    record = record_path(payload)
    if mode == "check":
        if state_directory(record.parent, create=False) is not None and record.exists():
            print(json.dumps({"state": "done"}))
            return
        selected = [len(select(source)) for source in payload["sources"]]
        totals = class_totals(payload, selected)
        print(json.dumps({"state": "pending", "selected": selected, "enough": not payload["reset"] or min(totals.values()) >= payload["min_learns"]}))
        return
    directory = state_directory(record.parent)
    with open(os.open(directory / ".lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)) as lock:
        # One training at a time; the record is read under the lock.
        fcntl.flock(lock, fcntl.LOCK_EX)
        if record.exists():
            print(json.dumps({"state": "done"}))
            return
        selections = [select(source) for source in payload["sources"]]
        selected = [len(found) for found in selections]
        check_selection(payload, selected)
        result = {"id": payload["id"], "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "selected": selected}
        redis = None
        if payload["reset"]:
            result["backup"], result["deleted_keys"], redis = reset(payload, directory)
        result["counts"] = train(payload, selections)
        result["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        print(json.dumps(result))
        failed = sum(count["failed"] for count in result["counts"])
        if failed > MAX_FAILED_SHARE * sum(selected):
            raise Refused("too many messages failed to learn; the training is not recorded as done")
        check_classes(payload, redis)
        partial = directory / (payload["id"] + ".json.partial")
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
        with open(os.open(partial, flags, 0o600), "w") as out:
            json.dump(result, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(partial, record)
        durable(record)


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in {"check", "apply"}:
        sys.exit(64)
    try:
        main(sys.argv[1])
    except Refused as exc:
        print("Bayes training refused: " + str(exc), file=sys.stderr)
        sys.exit(1)
    except Exception as exc:  # fixed output: no payload, no message data
        print("Bayes training failed: " + type(exc).__name__, file=sys.stderr)
        sys.exit(1)
