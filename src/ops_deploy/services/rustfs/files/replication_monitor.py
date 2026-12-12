#!/usr/bin/python3 -I
"""RustFS replication heartbeat writer (source) and lag/parity probe (replica).

Same contract as the MinIO replica monitor: the source writes one heartbeat
object per job with the replication queue and both sides' object count and
size; the replica judges lag by the age of the replicated object and keeps
``<state_root>/<job>/{status.json,lag.marker,parity.marker}`` for file-age
checks. Talks SigV4 through the RustFS deploy's helper (``rustfs_iam_host``
next to this script's library directory). Credentials come from the
environment and never reach argv, stdout, stderr or a status file; errors
carry only the helper's constant diagnostics.
"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

LIBRARY = "/usr/local/lib/rustfs-replication-monitor"
REGION = "us-east-1"
PAGE = 1000
CLOCK_SKEW_SECONDS = 60
# One run shares one monotonic budget: no attempt starts once it is spent, an
# attempt gets at most ATTEMPT_SECONDS of wall clock and never more than is
# left, and a retry pause is taken only when an attempt of MIN_ATTEMPT_SECONDS
# still fits after it. No answer is awaited after RUN_BUDGET, so a run ends
# within about RUN_BUDGET, inside the unit's TimeoutStartSec (900 s, which also covers up to 190 s of
# ExecStartPre's readiness wait); a normal heartbeat takes 1-2 min for several
# hundred requests (``backups``: about 125 listing pages per side).
RUN_BUDGET = 600
ATTEMPT_SECONDS = 30
MIN_ATTEMPT_SECONDS = 1
# A request lost in transport (refused, reset, stalled, or not complete within
# its attempt) is retried after these pauses; a complete HTTP answer never is.
# Single lost requests failed the heartbeat about ten times in a week
# (obs-2026-12-07-2). The heartbeat PUT is sent once per run (below).
RETRY_DELAYS = (3, 10)
TRANSPORT_FAILURE = "server request failed or timed out"


def library():
    sys.path.insert(0, os.environ.get("RUSTFS_MONITOR_LIBRARY", LIBRARY))
    import rustfs_iam_host

    return rustfs_iam_host


def credentials(prefix):
    access, secret = os.environ.get(prefix + "ACCESS_KEY"), os.environ.get(prefix + "SECRET_KEY")
    if not access or not secret:
        raise SystemExit(prefix + "ACCESS_KEY or " + prefix + "SECRET_KEY missing from environment")
    return access, secret


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Unanswered(Exception):
    """A request whose answer did not arrive in full; the message is constant."""


def lost_after(seconds):
    return Unanswered(f"no complete answer within {round(max(seconds, 0), 1):g} s")


def bounded(call, until):
    """``call()`` if it starts and finishes by ``until`` (``time.monotonic``), else ``Unanswered``.

    The call runs in a daemon thread, so name resolution and a trickling answer
    are bounded too (the helper's own 30 s apply per socket operation). A call
    is not started after ``until``, and an outcome that arrives later counts as
    lost. An abandoned call ends with its socket timeout or with the process.
    """
    started, outcome = time.monotonic(), {}

    def run():
        if time.monotonic() >= until:
            return
        try:
            result = (call(), None)
        except BaseException as error:  # noqa: BLE001 - handed to the waiting thread
            result = (None, error)
        # One assignment: the waiting thread sees the result with its time or nothing.
        outcome["done"] = (time.monotonic(), *result)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(max(0.0, until - time.monotonic()))
    # The recorded completion time decides, not whether the thread has exited yet.
    at, value, error = outcome.get("done", (math.inf, None, None))
    if at > until:
        raise lost_after(until - started)
    if error is not None:
        raise error
    return value


class Malformed(ValueError):
    """A value in a server answer that fails validation; the message is constant."""


def finite(value):
    """A finite JSON number (not a boolean or a string) as float."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise Malformed("not a finite number")
    try:
        number = float(value)  # an integer beyond float's range overflows
    except OverflowError:
        raise Malformed("not a finite number") from None
    if not math.isfinite(number):
        raise Malformed("not a finite number")
    return number


def whole(value):
    """A non-negative whole JSON number (``3`` or ``3.0``) as int; ``0.5`` or ``-1`` is malformed."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    if isinstance(value, float) and math.isfinite(value) and value >= 0 and value.is_integer():
        return int(value)
    raise Malformed("not a non-negative whole number")


def fields(casts, document, what):
    """``{name: cast(document.get(name, 0))}``; a malformed value names its field."""
    values = {}
    for name, cast in casts.items():
        try:
            values[name] = cast(document.get(name, 0))
        except Malformed as error:
            raise Malformed(f"{what} {name}: {error}") from None
    return values


def timestamp(value):
    """An S3 ``LastModified`` (``2026-12-08T10:00:00.000Z``) as an aware datetime."""
    try:
        modified = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
    except ValueError:
        raise Malformed("object listing has an entry without a valid LastModified") from None
    if modified.tzinfo is None:
        raise Malformed("object listing has an entry without a valid LastModified")
    return modified


class Run:
    """The run's time budget and its request policy.

    ``clock``, ``sleep`` and ``bound`` are the monotonic clock, the pause and
    the per-attempt bound (``bound(call, until)`` with ``until`` on ``clock``);
    tests replace all three together.
    """

    def __init__(self, iam, budget=RUN_BUDGET, clock=time.monotonic, sleep=time.sleep, bound=bounded):
        self.iam, self.budget, self.clock, self.sleep, self.bound = iam, budget, clock, sleep, bound
        self.deadline = clock() + budget
        self.run_id = secrets.token_hex(8)

    def left(self):
        return self.deadline - self.clock()

    def request(self, api, creds, method, path, attempts=None, **kwargs):
        """``(status, body)`` of one exchange; a lost one is retried within the budget.

        Raises ``Unanswered`` when the last allowed attempt was lost, and
        ``Refused`` when the budget was spent before an attempt or the helper
        refuses anything else. ``attempts`` defaults to one plus a retry per
        ``RETRY_DELAYS`` entry.
        """
        attempts = attempts or len(RETRY_DELAYS) + 1
        for attempt in range(1, attempts + 1):
            left = self.left()
            if left <= 0:
                # Nothing was sent: a refusal, not a lost request.
                raise self.iam.Refused(f"run budget of {self.budget} s spent before attempt {attempt}")
            until = min(self.clock() + ATTEMPT_SECONDS, self.deadline)
            try:
                return self.bound(lambda: api.request(method, path, *creds, **kwargs), until)
            except self.iam.Refused as error:
                if str(error) != TRANSPORT_FAILURE:
                    raise
                lost = f"{TRANSPORT_FAILURE} (attempt {attempt})"
            except Unanswered as error:
                lost = f"{error} (attempt {attempt})"
            # Decided before the pause: a pause the budget cannot follow with
            # another attempt is not taken.
            if attempt == attempts:
                raise Unanswered(lost)
            pause = RETRY_DELAYS[attempt - 1]
            if self.left() - pause < MIN_ATTEMPT_SECONDS:
                raise Unanswered(f"{lost}; run budget too short for a retry")
            self.sleep(pause)
        raise AssertionError("unreachable")


class Side:
    """One server through one identity, named in every diagnostic (``local`` or ``replica``)."""

    def __init__(self, run, name, api, creds):
        self.run, self.name, self.api, self.creds, self.iam = run, name, api, creds, run.iam

    @contextmanager
    def step(self, what):
        """Every failure inside, a malformed answer included, as ``Refused('<side> <what>: ...')``."""
        try:
            yield
        except Exception as error:  # noqa: BLE001 - one prefixed, constant diagnostic
            raise self.iam.Refused(f"{self.name} {what}: {safe(self.iam, error)}") from None

    def get(self, path, query=()):
        status, data = self.run.request(self.api, self.creds, "GET", path, query=list(query))
        if status != 200:
            raise self.iam.Refused(f"answered {status}")
        return data

    def pages(self, bucket, prefix=None):
        """Each page of a listing as a list of (key, size, last modified) of current objects.

        Every field the result depends on is validated on its page: a key, a
        decimal size and a timestamp per object, ``IsTruncated`` exactly
        ``true`` or ``false``, and a new continuation token on each truncated page.
        """
        seen_tokens = set()
        token, page = None, 0
        while True:
            page += 1
            with self.step(f"list {bucket} page {page}"):
                query = [("list-type", "2"), ("max-keys", str(PAGE))]
                if prefix is not None:
                    query.append(("prefix", prefix))
                if token:
                    query.append(("continuation-token", token))
                root = self.iam.parse_xml(self.get("/" + bucket, query), "object listing is malformed")
                text = self.iam.text
                rows = []
                for item in root.findall("Contents"):
                    key, size = text(item, "Key"), text(item, "Size")
                    if not key or not re.fullmatch(r"[0-9]+", size or ""):
                        raise self.iam.Refused("object listing has an entry without key or size")
                    rows.append((key, int(size), timestamp(text(item, "LastModified"))))
                truncated = {"true": True, "false": False}.get(text(root, "IsTruncated"))
                if truncated is None:
                    raise self.iam.Refused("object listing has no valid IsTruncated")
                token = text(root, "NextContinuationToken")
                if truncated:
                    if not token:
                        raise self.iam.Refused("truncated object listing without a continuation token")
                    if token in seen_tokens:
                        raise self.iam.Refused("object listing repeated a continuation token")
                    seen_tokens.add(token)
            yield rows
            if not truncated:
                return

    def usage(self, bucket):
        objects = size = 0
        for rows in self.pages(bucket):
            objects += len(rows)
            size += sum(length for _key, length, _modified in rows)
        return objects, size

    def queue(self, bucket):
        with self.step(f"replication metrics {bucket}"):
            data = self.get(self.iam.ADMIN + "replicationmetrics", [("bucket", bucket)])
            # Absent (or null) means nothing queued; any other non-object is malformed.
            queued = self.iam.parse_json(data, "replication metrics are malformed").get("queued")
            queued = {} if queued is None else queued
            current = queued.get("curr") if isinstance(queued, dict) else None
            current = {} if isinstance(queued, dict) and current is None else current
            if not isinstance(current, dict):
                raise Malformed("replication metrics have a malformed queued.curr")
            counters = fields({"count": whole, "bytes": whole}, current, "queued")
            return counters["count"], counters["bytes"]

    def put_heartbeat(self, bucket, key, payload):
        """Store ``payload`` (with the run's ``run_id``) once; a lost answer is settled by reading it back.

        The PUT is never repeated, so a run adds at most one version of each
        heartbeat object.
        When its answer is lost the object is read back: the run's id proves
        the write, anything else leaves the heartbeat unconfirmed (a failed
        job). A PUT still in flight may land after the read-back; it is still
        the run's only version.
        """
        path = f"/{bucket}/{key}"
        body = json.dumps(payload, separators=(",", ":")).encode()
        with self.step(f"PUT {bucket}"):
            try:
                status, _ = self.run.request(self.api, self.creds, "PUT", path, attempts=1, body=body,
                                             headers={"content-type": "application/json"})  # fmt: skip
            except Unanswered as error:
                lost = str(error)
            else:
                if status != 200:
                    raise self.iam.Refused(f"answered {status}")
                return "stored"
        try:
            stored = self.iam.parse_json(self.get(path), "heartbeat object is malformed")
            cause = None if stored.get("run_id") == payload["run_id"] else "the object is another run's"
        except Exception as error:  # noqa: BLE001 - every failed read-back leaves the write unconfirmed
            cause = safe(self.iam, error)
        if cause:
            raise self.iam.Refused(f"{self.name} PUT {bucket}: {lost}; heartbeat unconfirmed, read-back: {cause}")
        return "confirmed by read-back"


def size_delta(source, destination):
    difference = abs(destination - source)
    percent = difference * 100.0 / source if source else 100.0 if destination else 0.0
    return difference, percent


def heartbeat(iam, local_endpoint, replica_endpoint, jobs, run=None):
    run = run or Run(iam)
    local = Side(run, "local", iam.Api(local_endpoint, REGION), credentials("RUSTFS_"))
    replica = Side(run, "replica", iam.Api(replica_endpoint, REGION, remote=True), credentials("RUSTFS_MONITOR_"))
    exit_code = 0
    for job in jobs:
        bucket = job["bucket"]
        try:
            queued_count, queued_bytes = local.queue(bucket)
            src_objects, src_size = local.usage(bucket)
            dst_objects, dst_size = replica.usage(bucket)
            size_diff_bytes, size_diff_percent = size_delta(src_size, dst_size)
            object_delta = abs(dst_objects - src_objects)
            size_ok = size_diff_percent <= job["parity_tolerance_percent"]
            if job["parity_size_delta_tolerance_bytes"] > 0:
                size_ok = size_ok or size_diff_bytes <= job["parity_size_delta_tolerance_bytes"]
            payload = {
                "checked_at": utc_now(),
                "run_id": run.run_id,
                "job_name": job["name"],
                "bucket": bucket,
                "heartbeat": job["heartbeat"],
                "heartbeat_bucket": job["heartbeat_bucket"],
                "heartbeat_key": job["heartbeat_key"],
                "queued_count": queued_count,
                "queued_bytes": queued_bytes,
                "parity_ok": not (queued_count or queued_bytes)
                and object_delta <= job["parity_object_delta_tolerance"]
                and size_ok,
                "source_objects": src_objects,
                "destination_objects": dst_objects,
                "object_delta": object_delta,
                "object_delta_tolerance": job["parity_object_delta_tolerance"],
                "size_diff_bytes": size_diff_bytes,
                "source_size_bytes": src_size,
                "destination_size_bytes": dst_size,
                "size_diff_percent": size_diff_percent,
                "parity_tolerance_percent": job["parity_tolerance_percent"],
                "parity_size_delta_tolerance_bytes": job["parity_size_delta_tolerance_bytes"],
            }
            if local.put_heartbeat(job["heartbeat_bucket"], job["heartbeat_key"], payload) != "stored":
                print(f"heartbeat for bucket={bucket}: PUT answer lost, write confirmed by read-back", file=sys.stderr)
        except Exception as error:  # noqa: BLE001 - keep other jobs progressing on partial failure
            print(f"heartbeat job failed for bucket={bucket}: {safe(iam, error)}", file=sys.stderr)
            exit_code = 2
    return exit_code


def safe(iam, error):
    """Only this script's and the helper's constant diagnostics; anything else may carry data."""
    return str(error) if isinstance(error, (iam.Refused, Unanswered, Malformed)) else type(error).__name__


def atomic_write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def touch(path, epoch):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=True)
    os.utime(path, (epoch, epoch))


class FutureHeartbeat(Exception):
    """The listed heartbeat lies further ahead of the replica clock than ``CLOCK_SKEW_SECONDS``."""


def marker_age(path, now):
    """Seconds since ``path`` was modified; zero when absent, None when implausibly far ahead."""
    try:
        age = now - path.stat().st_mtime
        return None if age < -CLOCK_SKEW_SECONDS else max(0, int(age))
    except FileNotFoundError:
        return 0


def evaluate(job, payload, lag_seconds, breach_seconds=0):
    """Return level, critical and warning reasons, and whether this heartbeat proves parity."""
    warning, critical = int(job["warning_hours"] * 3600), int(job["critical_hours"] * 3600)
    level = "critical" if lag_seconds >= critical else "warning" if lag_seconds >= warning else "ok"
    reasons = ["lag_exceeds_critical_threshold"] if lag_seconds >= critical else []
    warnings = []
    if not isinstance(payload["parity_ok"], bool) or any(payload.get(name) is None for name in NUMBERS):
        return "critical", [*reasons, "parity_evidence_incomplete"], warnings, False

    causes = []
    if payload["queued_count"] or payload["queued_bytes"]:
        causes.append("replication_queue_nonzero")
    if payload["object_delta"] > payload["object_delta_tolerance"]:
        causes.append("object_delta_exceeds_tolerance")
    size_ok = payload["size_diff_percent"] <= payload["parity_tolerance_percent"]
    if payload["parity_size_delta_tolerance_bytes"] > 0:
        size_ok = size_ok or payload["size_diff_bytes"] <= payload["parity_size_delta_tolerance_bytes"]
    if not size_ok:
        causes.append("size_delta_exceeds_tolerance")

    if payload["parity_ok"]:
        measured_size = size_delta(payload["source_size_bytes"], payload["destination_size_bytes"])
        if (
            causes
            or payload["object_delta"] != abs(payload["source_objects"] - payload["destination_objects"])
            or measured_size != (payload["size_diff_bytes"], payload["size_diff_percent"])
        ):
            return "critical", [*reasons, "parity_evidence_conflicts", *causes], warnings, False
    elif not causes:
        return "critical", reasons or ["parity_not_ok"], warnings, False

    policy_matches = (
        payload["object_delta_tolerance"] == job["parity_object_delta_tolerance"]
        and payload["parity_tolerance_percent"] == job["parity_tolerance_percent"]
        and payload["parity_size_delta_tolerance_bytes"] == job["parity_size_delta_tolerance_bytes"]
    )
    if not policy_matches:
        causes.append("parity_policy_mismatch")
    if causes:
        # The same threshold as the status endpoint's parity_marker_stale.
        if breach_seconds < job["parity_critical_hours"] * 3600:
            warnings.extend(causes)
            # A jobs file written before queue_warning_minutes existed: its default.
            if breach_seconds >= int(job.get("queue_warning_minutes", 30) * 60) and level == "ok":
                level = "warning"
        else:
            level = "critical"
            reasons.extend(causes)
    return level, reasons, warnings, not causes


NUMBERS = {
    "queued_count": whole, "queued_bytes": whole, "object_delta": whole, "object_delta_tolerance": whole,
    "source_objects": whole, "destination_objects": whole, "size_diff_bytes": whole, "source_size_bytes": whole,
    "destination_size_bytes": whole, "size_diff_percent": finite, "parity_tolerance_percent": finite,
    "parity_size_delta_tolerance_bytes": whole,
}  # fmt: skip


def critical_exit():
    """Exit code of a probe run that wrote every status file and found a critical job.

    2 by default: the failed unit is the alert (Fractal Backup reads it). A
    replica whose status endpoint reports the level sets 0, so the unit does
    not fail on every critical run.
    """
    value = os.environ.get("RUSTFS_MONITOR_CRITICAL_EXIT", "2")
    if value not in ("0", "2"):
        raise SystemExit("RUSTFS_MONITOR_CRITICAL_EXIT must be 0 or 2")
    return int(value)


def probe_job(iam, replica, local_endpoint, state_root, job):
    state = Path(state_root) / job["name"]
    lag_marker, parity_marker, status_file = state / "lag.marker", state / "parity.marker", state / "status.json"
    status = {
        "checked_at": utc_now(),
        "destination_endpoint": local_endpoint,
        "job_name": job["name"],
        "bucket": job["bucket"],
        "heartbeat": job["heartbeat"],
        "heartbeat_bucket": job["heartbeat_bucket"],
        "heartbeat_key": job["heartbeat_key"],
        "lag_basis": "heartbeat_in_bucket" if job["heartbeat"] else "status_object_in_heartbeat_bucket",
        "warning_seconds": int(job["warning_hours"] * 3600),
        "critical_seconds": int(job["critical_hours"] * 3600),
        "required": job["required"],
        **{key: None for key in NUMBERS},
        "lag_seconds": None,
        "parity_ok": None,
        "parity_breach_seconds": None,
        "critical_reasons": [],
        "warning_reasons": [],
        "level": "critical",
        "error": None,
    }
    try:
        key, heartbeat_bucket = job["heartbeat_key"], job["heartbeat_bucket"]

        def listed():
            """The heartbeat's listing row and the replica time it was seen at; a far-future one is judged first."""
            found = [row for rows in replica.pages(heartbeat_bucket, key) for row in rows if row[0] == key]
            if not found:
                raise iam.Refused(f"replica list {heartbeat_bucket}: heartbeat object is absent on the replica")
            # Sampled once the listing is in, so a slow or retried LIST
            # does not make the heartbeat look further ahead than it was.
            seen = time.time()
            if seen - found[0][2].timestamp() < -CLOCK_SKEW_SECONDS:
                raise FutureHeartbeat
            return found[0], seen

        heartbeat, now = listed()
        heartbeat_epoch = heartbeat[2].timestamp()
        lag = now - heartbeat_epoch
        with replica.step(f"GET {heartbeat_bucket}"):
            body = iam.parse_json(replica.get(f"/{heartbeat_bucket}/{key}"), "heartbeat object is malformed")
            if body.get("bucket") != job["bucket"]:
                raise iam.Refused("heartbeat object describes another bucket")
            payload = fields({key: cast for key, cast in NUMBERS.items() if key in body}, body, "heartbeat field")
        payload["parity_ok"] = body.get("parity_ok")
        # The body must belong to the listed version: a heartbeat replaced
        # between LIST and GET would otherwise be judged by its
        # predecessor's timestamp.
        if listed()[0] != heartbeat:
            raise iam.Refused(f"replica list {heartbeat_bucket}: heartbeat object changed while it was read")
        lag_seconds = max(0, int(lag))
        breach_seconds = marker_age(parity_marker, now)
        level, reasons, warnings, confirmed = evaluate(job, payload, lag_seconds, breach_seconds or 0)
        touch(lag_marker, min(heartbeat_epoch, now))
        if confirmed:
            breach_seconds = 0
            touch(parity_marker, now)
        elif breach_seconds is None:
            level = "critical"
            reasons.append("parity_marker_in_future")
        payload["parity_ok"] = confirmed
        status.update(payload, lag_seconds=lag_seconds, parity_breach_seconds=breach_seconds,
                      critical_reasons=reasons, warning_reasons=warnings, level=level)  # fmt: skip
    except OSError:
        # S3 failures are wrapped by Side.step; filesystem errors fail publication.
        raise
    except FutureHeartbeat:
        status.update(
            parity_ok=False,
            critical_reasons=["heartbeat_in_future"],
            error="heartbeat modification time exceeds the replica clock tolerance",
        )
    except Exception as error:  # noqa: BLE001 - the status file records why this run failed
        status.update(parity_ok=False, critical_reasons=["probe_error"], error=safe(iam, error), level="critical")
    # A new job (or a wiped state dir) starts its parity grace at the first
    # run instead of paging at once while existing objects still replicate.
    if "heartbeat_in_future" not in status["critical_reasons"] and not parity_marker.exists():
        parity_marker.parent.mkdir(parents=True, exist_ok=True)
        parity_marker.touch()
    atomic_write_json(status_file, status)
    return status


def probe(iam, local_endpoint, state_root, jobs, run=None):
    critical = critical_exit()
    run = run or Run(iam)
    replica = Side(run, "replica", iam.Api(local_endpoint, REGION), credentials("RUSTFS_MONITOR_"))
    exit_code = 0
    for job in jobs:
        try:
            status = probe_job(iam, replica, local_endpoint, state_root, job)
        except OSError as error:
            print(f"job={job['name']} status publication failed: {type(error).__name__}", file=sys.stderr)
            exit_code = 2
            continue
        if status["level"] != "ok" or status["warning_reasons"]:
            print(
                "job={job_name} level={level} required={required} lag_seconds={lag_seconds} "
                "queued_count={queued_count} object_delta={object_delta}/{object_delta_tolerance} "
                "size_diff_bytes={size_diff_bytes} size_diff_percent={size_diff_percent} "
                "parity_breach_seconds={parity_breach_seconds} reasons={reasons} warnings={warnings} "
                "error={error}".format(**{**status, "reasons": ",".join(status["critical_reasons"]) or "-",
                                         "warnings": ",".join(status["warning_reasons"]) or "-",
                                         "error": status["error"] or "-"}),
                file=sys.stderr,
            )  # fmt: skip
        if job["required"] and status["level"] == "critical":
            exit_code = max(exit_code, critical)
    return exit_code


def main(argv):
    usage = "usage: rustfs-replication-monitor heartbeat LOCAL REPLICA JOBS | probe LOCAL STATE_ROOT JOBS"
    if len(argv) != 5 or argv[1] not in ("heartbeat", "probe"):
        print(usage, file=sys.stderr)
        return 1
    iam = library()
    jobs = json.loads(Path(argv[4]).read_text(encoding="utf-8"))
    if not jobs:
        raise SystemExit("no RustFS replication monitor jobs configured")
    if argv[1] == "heartbeat":
        return heartbeat(iam, argv[2], argv[3], jobs)
    return probe(iam, argv[2], argv[3], jobs)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
