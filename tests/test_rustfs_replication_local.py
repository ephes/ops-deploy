"""Bucket replication and its monitor between two real RustFS servers of the pinned release.

Skipped unless ``RUSTFS_BINARY`` names the pinned release executable
(``just test-rustfs-replication <binary>``). Starts a source and a replica
server as the current user on free loopback ports with private data
directories, runs the IAM/replication helper (check, apply, check) on both as
the deploy does, then the heartbeat writer and the lag/parity probe, and
checks what the fake tests cannot: replicated objects, overwrites, deletes and
existing objects, paginated counts, the status files, replicator rotation, the
refusal of foreign lifecycle rules and that no credential reaches any output.
Loopback targets need ``RUSTFS_REPLICATION_ALLOW_LOOPBACK_TARGET`` on the
source; production replicates to a private address and never sets it.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import runpy
import socket
import subprocess
import sys
import threading
import time
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from ops_deploy.services.rustfs import (
    RustfsBucket,
    RustfsConfig,
    RustfsCredentials,
    RustfsIdentity,
    RustfsMonitorJob,
    RustfsPolicy,
    RustfsReplication,
    RustfsReplicationMonitor,
    RustfsUserCredentials,
)
from ops_deploy.services.rustfs.config import BINARY_SHA256
from ops_deploy.services.rustfs.deploy import RESOURCE, iam_payload, monitor_jobs

BINARY = os.environ.get("RUSTFS_BINARY", "")

FILES = Path(str(RESOURCE.joinpath("files")))
SECRETS = ("source-root-value", "replica-root-value", "replicator-value-1", "replicator-value-2", "monitor-value-1")


def user(access: str, secret: str) -> RustfsUserCredentials:
    return RustfsUserCredentials(access=SecretStr(access), secret=SecretStr(secret))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def relay(port: int, seen: bytearray) -> int:
    """A loopback port that passes every connection on to ``port`` and records what came in."""
    listener = socket.create_server(("127.0.0.1", 0))

    def pump(source: socket.socket, sink: socket.socket, record: bool) -> None:
        try:
            while data := source.recv(65536):
                if record:
                    seen.extend(data)
                sink.sendall(data)
            sink.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    def serve() -> None:
        while True:
            client, _ = listener.accept()
            server = socket.create_connection(("127.0.0.1", port))
            for args in ((client, server, True), (server, client, False)):
                threading.Thread(target=pump, args=args, daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    return int(listener.getsockname()[1])


def wait_ready(port: int) -> None:
    for _ in range(90):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1) as sock:
                sock.sendall(b"GET /health/ready HTTP/1.0\r\n\r\n")
                if b" 200 " in sock.recv(64):
                    return
        except OSError:
            pass
        time.sleep(1)
    raise AssertionError(f"RustFS on {port} did not become ready")


@pytest.fixture(scope="module")
def servers(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, int]]:
    assert hashlib.sha256(Path(BINARY).read_bytes()).hexdigest() in BINARY_SHA256, "not the pinned binary"
    processes = []
    ports = {"source": free_port(), "replica": free_port()}
    try:
        for name, port in ports.items():
            root = tmp_path_factory.mktemp(name)
            (root / "data").mkdir()
            env = {
                "PATH": "/usr/bin:/bin",
                "HOME": str(root),
                "RUSTFS_ACCESS_KEY": f"{name}-root",
                "RUSTFS_SECRET_KEY": f"{name}-root-value",
                "RUSTFS_VOLUMES": str(root / "data"),
                "RUSTFS_ADDRESS": f"127.0.0.1:{port}",
                "RUSTFS_REGION": "us-east-1",
                "RUSTFS_CONSOLE_ENABLE": "false",
                "RUSTFS_FTP_ENABLE": "false",
                "RUSTFS_FTPS_ENABLE": "false",
                "RUSTFS_SFTP_ENABLE": "false",
                "RUSTFS_WEBDAV_ENABLE": "false",
                "RUSTFS_CHECK_UPDATE": "false",
                "RUSTFS_OBS_ENDPOINT": "",
            }
            if name == "source":
                env["RUSTFS_REPLICATION_ALLOW_LOOPBACK_TARGET"] = "true"
            log = (root / "log").open("w")
            processes.append(
                subprocess.Popen([BINARY, "server"], cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT)
            )
        for port in ports.values():
            wait_ready(port)
        yield ports
    finally:
        for process in processes:
            process.terminate()
        for process in processes:
            process.wait(timeout=60)


JOBS = (
    RustfsMonitorJob(name="backups", bucket="backups"),
    RustfsMonitorJob(
        name="obsidian",
        bucket="obsidian",
        heartbeat=False,
        heartbeat_status_bucket="backups",
        heartbeat_key="_replication-health/jobs/obsidian.json",
    ),
)
BUCKETS = tuple(RustfsBucket(name=job.bucket, noncurrent_expiry_days=7) for job in JOBS)
REPLICATOR_POLICY = RustfsPolicy(
    name="replica-replicator",
    document={
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": [
                    "s3:GetReplicationConfiguration", "s3:ListBucket", "s3:ListBucketMultipartUploads",
                    "s3:GetBucketLocation", "s3:GetBucketVersioning", "s3:GetBucketObjectLockConfiguration",
                ],
                "Resource": [f"arn:aws:s3:::{job.bucket}" for job in JOBS],
            },
            {
                "Effect": "Allow",
                "Action": [
                    "s3:ReplicateTags", "s3:AbortMultipartUpload", "s3:GetObject", "s3:GetObjectVersion",
                    "s3:GetObjectVersionTagging", "s3:PutObject", "s3:PutObjectRetention", "s3:PutObjectLegalHold",
                    "s3:DeleteObject", "s3:DeleteObjectVersion", "s3:ReplicateObject", "s3:ReplicateDelete",
                ],
                "Resource": [f"arn:aws:s3:::{job.bucket}/*" for job in JOBS],
            },
        ],
    },
)  # fmt: skip
MONITOR_POLICY = RustfsPolicy(
    name="replica-monitor",
    document={
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": ["s3:ListBucket", "s3:GetBucketLocation"],
                "Resource": [f"arn:aws:s3:::{job.bucket}" for job in JOBS],
            },
            {
                "Effect": "Allow",
                "Action": ["s3:GetObject"],
                "Resource": [f"arn:aws:s3:::{job.heartbeat_bucket}/{job.heartbeat_key}" for job in JOBS],
            },
        ],
    },
)
MONITOR = user("replica-monitor", "monitor-value-1")


def replica_config(port: int) -> RustfsConfig:
    return RustfsConfig(
        api_port=port,
        buckets=BUCKETS,
        policies=(REPLICATOR_POLICY, MONITOR_POLICY),
        identities=(
            RustfsIdentity(name="replicator", policies=("replica-replicator",), proof="backups"),
            RustfsIdentity(name="monitor", policies=("replica-monitor",), proof="backups"),
        ),
        monitor=RustfsReplicationMonitor(role="replica", jobs=JOBS),
    )


def source_config(port: int, replica: int) -> RustfsConfig:
    return RustfsConfig(
        api_port=port,
        buckets=BUCKETS,
        replications=tuple(
            RustfsReplication(
                bucket=job.bucket,
                rule_id=f"replica-{job.bucket}",
                endpoint=f"127.0.0.1:{replica}",
                target_bucket=job.bucket,
            )
            for job in JOBS
        ),
        monitor=RustfsReplicationMonitor(role="source", jobs=JOBS, replica_endpoint=f"http://127.0.0.1:{replica}"),
    )


def helper(action: str, cfg: RustfsConfig, creds: RustfsCredentials) -> dict[str, Any]:
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(FILES / "iam_host.py"), action],
        input=iam_payload(cfg, creds),
        text=True,
        capture_output=True,
        timeout=120,
    )
    assert not any(secret in result.stdout + result.stderr for secret in SECRETS)
    assert result.returncode == 0, result.stdout
    return dict(json.loads(result.stdout))


def library() -> types.ModuleType:
    module = types.ModuleType("rustfs_iam_host")
    exec(compile((FILES / "iam_host.py").read_text(), "iam_host", "exec"), module.__dict__)
    return module


def monitor_run(args: list[str], env: dict[str, str], tmp_path: Path) -> subprocess.CompletedProcess[str]:
    lib = tmp_path / "lib"
    lib.mkdir(exist_ok=True)
    (lib / "rustfs_iam_host.py").write_text((FILES / "iam_host.py").read_text())
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(FILES / "replication_monitor.py"), *args],
        env={"PATH": "/usr/bin:/bin", "RUSTFS_MONITOR_LIBRARY": str(lib), **env},
        text=True,
        capture_output=True,
        timeout=300,
    )
    assert not any(secret in result.stdout + result.stderr for secret in SECRETS)
    return result


def wait_for(predicate: Any, what: str, timeout: int = 60) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(1)
    raise AssertionError(f"timed out waiting for {what}")


@pytest.mark.skipif(not BINARY, reason="set RUSTFS_BINARY to the pinned RustFS executable")
def test_replication_and_monitor_round_trip(servers: dict[str, int], tmp_path: Path) -> None:
    replica, source = replica_config(servers["replica"]), source_config(servers["source"], servers["replica"])
    replicator = user("replicator-1", "replicator-value-1")
    replica_creds = RustfsCredentials(
        root=user("replica-root", "replica-root-value"),
        identities={"replicator": replicator, "monitor": MONITOR},
        monitor=MONITOR,
    )
    source_creds = RustfsCredentials(
        root=user("source-root", "source-root-value"), replication=replicator, monitor=MONITOR
    )
    iam = library()
    src = iam.Api(source.endpoint, "us-east-1")
    dst = iam.Api(replica.endpoint, "us-east-1")
    src_root, dst_root = ("source-root", "source-root-value"), ("replica-root", "replica-root-value")

    # Replica first (buckets, identities), then the source with its targets and rules.
    for cfg, creds in ((replica, replica_creds), (source, source_creds)):
        pending = helper("check", cfg, creds)["pending"]
        assert pending > 0
        assert helper("apply", cfg, creds) == {"pending": pending, "changed": True}
        assert helper("check", cfg, creds) == {"pending": 0, "changed": False}

    # Existing, new, overwritten and deleted objects reach the replica.
    for index in range(1105):
        assert src.request("PUT", f"/backups/many/{index:05d} ä x", *src_root, body=b"y" * 10)[0] == 200
    src.request("PUT", "/obsidian/Notes/a.md", *src_root, body=b"first")
    src.request("PUT", "/obsidian/Notes/a.md", *src_root, body=b"second version")
    assert src.request("DELETE", "/backups/many/00000 ä x", *src_root)[0] == 204
    wait_for(lambda: dst.request("GET", "/obsidian/Notes/a.md", *dst_root)[1] == b"second version", "overwrite")
    wait_for(lambda: dst.request("GET", "/backups/many/00000 ä x", *dst_root)[0] == 404, "delete marker")

    # Heartbeat on the source, probe on the replica.
    jobs = tmp_path / "jobs.json"
    jobs.write_text(monitor_jobs(source))
    monitor_env = {"RUSTFS_MONITOR_ACCESS_KEY": "replica-monitor", "RUSTFS_MONITOR_SECRET_KEY": "monitor-value-1"}
    source_env = {**monitor_env, "RUSTFS_ACCESS_KEY": "source-root", "RUSTFS_SECRET_KEY": "source-root-value"}
    beat = monitor_run(["heartbeat", source.endpoint, f"http://127.0.0.1:{servers['replica']}", str(jobs)], source_env,
                       tmp_path)  # fmt: skip
    assert beat.returncode == 0, beat.stderr
    state = tmp_path / "state"
    wait_for(
        lambda: monitor_run(["probe", replica.endpoint, str(state), str(jobs)], monitor_env, tmp_path).returncode == 0,
        "probe ok",
    )
    backups = json.loads((state / "backups/status.json").read_text())
    obsidian = json.loads((state / "obsidian/status.json").read_text())
    assert backups["level"] == obsidian["level"] == "ok"
    assert backups["source_objects"] == backups["destination_objects"] == 1104
    assert obsidian["source_objects"] == obsidian["destination_objects"] == 1
    for job in ("backups", "obsidian"):
        assert (state / job / "lag.marker").exists()
        assert (state / job / "parity.marker").exists()

    # The monitor identity reads but cannot write or delete on the replica.
    monitor_creds = ("replica-monitor", "monitor-value-1")
    assert dst.request("PUT", "/backups/x", *monitor_creds, body=b"x")[0] == 403
    assert dst.request("DELETE", "/backups/_replication-health/heartbeat.json", *monitor_creds)[0] == 403

    # Rotating the replicator (new access key) updates the source's targets in place.
    rotated = user("replicator-2", "replicator-value-2")
    replica_rotated = replica_creds.model_copy(update={"identities": {"replicator": rotated, "monitor": MONITOR}})
    helper("apply", replica, replica_rotated)
    source_rotated = source_creds.model_copy(update={"replication": rotated})
    assert helper("check", source, source_rotated)["pending"] == 2
    helper("apply", source, source_rotated)
    assert helper("check", source, source_rotated) == {"pending": 0, "changed": False}
    src.request("PUT", "/backups/after-rotation", *src_root, body=b"z")
    wait_for(lambda: dst.request("GET", "/backups/after-rotation", *dst_root)[0] == 200, "replication after rotation")

    # Another address of the same replica updates the source's targets in place: same ARN, same rule,
    # and the objects take the new way.
    seen = bytearray()
    moved = f"127.0.0.1:{relay(servers['replica'], seen)}"
    server = iam.Server({"endpoint": source.endpoint, "region": "us-east-1", "root_access": src_root[0],
                         "root_secret": src_root[1]})  # fmt: skip
    before = {job.bucket: server.targets(job.bucket) for job in JOBS}
    source = source.model_copy(
        update={"replications": tuple(item.model_copy(update={"endpoint": moved}) for item in source.replications)}
    )
    assert helper("check", source, source_rotated)["pending"] == 2
    helper("apply", source, source_rotated)
    assert helper("check", source, source_rotated) == {"pending": 0, "changed": False}
    for bucket, (old,) in before.items():
        (new,) = server.targets(bucket)
        assert (new["arn"], new["endpoint"]) == (old["arn"], moved)
    src.request("PUT", "/backups/after-move", *src_root, body=b"z")
    wait_for(lambda: dst.request("GET", "/backups/after-move", *dst_root)[0] == 200, "replication after the move")
    assert b"PUT /backups/after-move" in seen

    # A lifecycle rule this deployment does not own refuses instead of being replaced.
    foreign = (
        b'<LifecycleConfiguration xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><Rule><ID>other</ID>'
        b"<Status>Enabled</Status><Filter><Prefix>tmp/</Prefix></Filter><Expiration><Days>3</Days></Expiration>"
        b"</Rule></LifecycleConfiguration>"
    )
    md5 = base64.b64encode(hashlib.md5(foreign).digest()).decode()
    assert src.request("PUT", "/obsidian", *src_root, query=[("lifecycle", "")], body=foreign,
                       headers={"content-md5": md5})[0] == 200  # fmt: skip
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(FILES / "iam_host.py"), "check"],
        input=iam_payload(source, source_rotated),
        text=True,
        capture_output=True,
        timeout=120,
    )
    assert result.returncode == 1
    assert (
        result.stdout.strip() == "refused: bucket has lifecycle rules outside this deployment; refusing to replace them"
    )


@pytest.mark.parametrize(
    ("filename", "required", "reason"),
    [
        ("status.json", True, "status_unreadable"),
        ("lag.marker", True, "lag_marker_unreadable"),
        ("parity.marker", False, "parity_marker_unreadable"),
    ],
)
def test_status_isolates_file_errors_and_recovers(tmp_path: Path, filename: str, required: bool, reason: str) -> None:
    summary = runpy.run_path(str(FILES / "replication_status.py"))["summary"]
    manifest = tmp_path / "jobs.json"
    jobs = []
    now = int(time.time())
    for name in ("backups", "obsidian"):
        jobs.append(
            dict(
                name=name,
                required=name == "obsidian" or required,
                critical_hours=2,
                parity_critical_hours=2,
                warning_hours=1,
            )
        )
        state = tmp_path / name
        state.mkdir()
        (state / "status.json").write_text(json.dumps({"level": "ok", "lag_seconds": 17, "parity_ok": True}))
        for path in (state / "status.json", state / "lag.marker", state / "parity.marker"):
            path.touch()
            os.utime(path, (now - 17, now - 17))
    manifest.write_text(json.dumps(jobs))
    healthy = summary(tmp_path, manifest, 960, now)
    assert healthy["ok"]
    assert not healthy["warning"]
    assert healthy["jobs"]["obsidian"]["lag_seconds"] == 17

    path = tmp_path / "backups" / filename
    saved = path.rename(path.with_suffix(".saved"))
    if filename == "status.json":
        path.mkdir()
    else:
        path.symlink_to(path.name)  # stat fails even when the test runs as root
    result = summary(tmp_path, manifest, 960, now)
    assert result["ok"] is (not required)
    assert result["critical_jobs"] == (["backups"] if required else [])
    assert result["warning"]
    assert result["jobs"]["backups"]["reasons"] == [reason]
    assert result["jobs"]["obsidian"] == healthy["jobs"]["obsidian"]

    if filename == "status.json":
        path.rmdir()
    else:
        path.unlink()
    saved.rename(path)
    assert summary(tmp_path, manifest, 960, now) == healthy


@pytest.mark.parametrize("broken", ["fifo", "directory", "nan", "overflow", "deep", "close"])
def test_status_rejects_odd_files_and_non_finite_numbers(
    tmp_path: Path, broken: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    summary = runpy.run_path(str(FILES / "replication_status.py"))["summary"]
    now = int(time.time())
    jobs = [dict(name="backups", required=True, critical_hours=2, parity_critical_hours=2, warning_hours=1)]
    manifest = tmp_path / "jobs.json"
    manifest.write_text(json.dumps(jobs))
    state = tmp_path / "backups"
    state.mkdir()
    for name in ("lag.marker", "parity.marker"):
        (state / name).touch()
    status = state / "status.json"
    if broken == "fifo":
        os.mkfifo(status)  # no writer: a blocking open would hang the request
    elif broken == "directory":
        status.mkdir()
    elif broken == "nan":
        status.write_text('{"level": "ok", "lag_seconds": NaN}')
    elif broken == "overflow":
        status.write_text('{"level": "ok", "lag_seconds": 1e400}')
    else:
        status.write_text('{"level": "ok", "lag_seconds": 17}')
    fds = len(os.listdir("/dev/fd"))
    if broken == "deep":  # whether deep nesting overflows depends on the Python version's decoder
        real_loads = json.loads

        def deep(*args: Any, **kwargs: Any) -> Any:
            if "parse_float" in kwargs:  # only the status file, not the manifest
                raise RecursionError
            return real_loads(*args, **kwargs)

        monkeypatch.setattr(json, "loads", deep)
    elif broken == "close":
        real_close = os.close

        def failing_close(fd: int) -> None:
            real_close(fd)
            raise OSError(5, "Input/output error")

        monkeypatch.setattr(os, "close", failing_close)
    results: list[dict[str, Any]] = []
    worker = threading.Thread(target=lambda: results.append(summary(tmp_path, manifest, 960, now)), daemon=True)
    worker.start()
    worker.join(10)
    assert results, "summary did not return within 10 s"
    monkeypatch.undo()
    result = results[0]
    assert len(os.listdir("/dev/fd")) == fds  # every descriptor was closed
    assert result["critical_jobs"] == ["backups"]
    assert result["jobs"]["backups"]["reasons"] == ["status_unreadable"]
    assert result["jobs"]["backups"]["lag_seconds"] is None
    json.loads(json.dumps(result), parse_constant=lambda name: pytest.fail(f"non-finite {name}"))


@pytest.mark.parametrize("content", ["[]", "{}", '"jobs"'])
def test_status_refuses_a_manifest_without_jobs(tmp_path: Path, content: str) -> None:
    summary = runpy.run_path(str(FILES / "replication_status.py"))["summary"]
    manifest = tmp_path / "jobs.json"
    manifest.write_text(content)
    with pytest.raises(ValueError, match="nonempty list"):
        summary(tmp_path, manifest, 960, int(time.time()))
