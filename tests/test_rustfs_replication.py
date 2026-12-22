"""RustFS bucket replication, noncurrent expiry and the replication monitor.

Plans run against a fake host; the helper's inspection runs against a fake S3
answer table; the monitor script runs against a fake SigV4 client. The real
two-server round trip is ``tests/test_rustfs_replication_local.py``.
"""

from __future__ import annotations

import json
import os
import sys
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar

import pytest
import yaml
from pydantic import SecretStr, ValidationError

from ops_deploy.services.rustfs import (
    RustfsBucket,
    RustfsConfig,
    RustfsCredentials,
    RustfsHostsEntry,
    RustfsIdentity,
    RustfsMonitorJob,
    RustfsPolicy,
    RustfsReplication,
    RustfsReplicationMonitor,
    RustfsUserCredentials,
    deploy_rustfs,
)
from ops_deploy.services.rustfs.deploy import RESOURCE, iam_payload, monitor_jobs, render
from ops_deploy.testing import FakeRun, run_deploy_fake
from tests import fakehost
from tests.test_rustfs import facts

PREFIX = "Deploy RustFS | "
FILES = Path(str(RESOURCE.joinpath("files")))


def user(access: str, secret: str) -> RustfsUserCredentials:
    return RustfsUserCredentials(access=SecretStr(access), secret=SecretStr(secret))


ROOT = user("fixture-root", "fixture-root-value")
REPLICATOR = user("fixture-replicator", "fixture-replicator-value")
MONITOR = user("fixture-monitor", "fixture-monitor-value")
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
READ = RustfsPolicy(
    name="monitor",
    document={
        "Version": "2012-10-17",
        "Statement": [{"Effect": "Allow", "Action": ["s3:ListBucket"], "Resource": ["arn:aws:s3:::backups"]}],
    },
)
REPLICA = RustfsConfig(
    bind_host="100.64.0.10",
    required_mount="/fast/rustfs",
    data_dir="/fast/rustfs/data",
    buckets=BUCKETS,
    policies=(READ,),
    identities=(RustfsIdentity(name="monitor", policies=("monitor",), proof="backups"),),
    monitor=RustfsReplicationMonitor(role="replica", jobs=JOBS),
)
REPLICA_CREDS = RustfsCredentials(root=ROOT, identities={"monitor": MONITOR}, monitor=MONITOR)
SOURCE = RustfsConfig(
    buckets=BUCKETS,
    replications=tuple(
        RustfsReplication(
            bucket=job.bucket,
            rule_id=f"replica-{job.bucket}",
            endpoint="replica.example:9020",
            target_bucket=job.bucket,
        )
        for job in JOBS
    ),
    monitor=RustfsReplicationMonitor(role="source", jobs=JOBS, replica_endpoint="http://replica.example:9020"),
)
SOURCE_CREDS = RustfsCredentials(root=ROOT, replication=REPLICATOR, monitor=MONITOR)


def monitor_facts(cfg: RustfsConfig, creds: RustfsCredentials) -> dict[str, Any]:
    monitor = cfg.monitor
    assert monitor is not None
    result = {
        **facts(cfg, creds),
        **fakehost.directory("/fast/rustfs"),
        **fakehost.directory("/usr/local/bin"),
        **fakehost.directory("/etc"),
        **fakehost.directory(monitor.library_dir),
        **fakehost.file(f"{monitor.library_dir}/rustfs_iam_host.py", (FILES / "iam_host.py").read_text()),
        **fakehost.file(monitor.script_path, (FILES / "replication_monitor.py").read_text(), mode="-rwxr-xr-x"),
        **fakehost.file(monitor.jobs_path, monitor_jobs(cfg)),
        **fakehost.file(monitor.env_file, render("rustfs-replication-monitor.env.j2", cfg, creds), mode="-rw-------"),
        **fakehost.file(
            f"/etc/systemd/system/{monitor.unit}.service", render("rustfs-replication-monitor.service.j2", cfg)
        ),
        **fakehost.file(
            f"/etc/systemd/system/{monitor.unit}.timer", render("rustfs-replication-monitor.timer.j2", cfg)
        ),
        **fakehost.service(f"{monitor.unit}.timer"),
    }
    if monitor.role == "replica":
        result.update(fakehost.directory(monitor.state_root))
    return result


def execute(cfg: RustfsConfig, responses: dict[str, Any], creds: RustfsCredentials) -> FakeRun:
    return run_deploy_fake(deploy_rustfs, cfg, creds, responses=responses)


@pytest.mark.parametrize(("cfg", "creds"), [(REPLICA, REPLICA_CREDS), (SOURCE, SOURCE_CREDS)])
def test_converged_monitor_host_has_zero_managed_operations(cfg: RustfsConfig, creds: RustfsCredentials) -> None:
    run = execute(cfg, monitor_facts(cfg, creds), creds)
    assert run.succeeded, run.error
    assert run.mutating_changed_ops == []
    for command in run.executed_commands:
        for secret in ("fixture-root-value", "fixture-replicator-value", "fixture-monitor-value"):
            assert secret not in command


def test_fresh_monitor_installs_script_jobs_secret_and_enables_its_timer() -> None:
    response = facts(REPLICA, REPLICA_CREDS)
    response.update(fakehost.directory("/fast/rustfs"))
    run = execute(REPLICA, response, REPLICA_CREDS)
    assert run.succeeded, run.error
    names = [name.removeprefix(PREFIX) for name in run.mutating_changed_ops]
    for expected in (
        "Install /usr/local/lib/rustfs-replication-monitor/rustfs_iam_host.py",
        "Install /usr/local/bin/rustfs-replication-monitor",
        "Write RustFS replication monitor jobs",
        "Write RustFS replication monitor environment",
        "Ensure RustFS replication monitor state",
        "Install systemd unit rustfs-replication-lag-check.service",
        "Install systemd unit rustfs-replication-lag-check.timer",
        "Enable rustfs-replication-lag-check.timer",
    ):
        assert expected in names
    # The probe never runs during a deploy; only its timer starts.
    assert not any("start rustfs-replication-lag-check.service" in command for command in run.executed_commands)
    assert not any("fixture-monitor-value" in command for command in run.executed_commands)


def test_units_bind_the_right_credentials_and_arguments() -> None:
    source = render("rustfs-replication-monitor.service.j2", SOURCE)
    assert "EnvironmentFile=/etc/default/rustfs\n" in source
    assert "EnvironmentFile=/etc/default/rustfs-replication-monitor\n" in source
    assert (
        "ExecStart=/usr/bin/python3 -I -B /usr/local/bin/rustfs-replication-monitor heartbeat "
        "http://127.0.0.1:9020 http://replica.example:9020 /etc/rustfs-replication-monitor.json"
    ) in source
    assert "ReadWritePaths" not in source
    assert "Environment=RUSTFS_MONITOR_LIBRARY=/usr/local/lib/rustfs-replication-monitor\n" in source
    replica = render("rustfs-replication-monitor.service.j2", REPLICA)
    # The probe reads with the monitor identity only, never with root.
    assert "EnvironmentFile=/etc/default/rustfs\n" not in replica
    assert (
        "probe http://100.64.0.10:9020 /var/lib/rustfs-replication-monitor /etc/rustfs-replication-monitor.json"
    ) in replica
    assert "ReadWritePaths=/var/lib/rustfs-replication-monitor" in replica
    for unit in (source, replica):
        # A boot-time run (Persistent= catch-up) waits for NTP and a ready RustFS
        # instead of failing on a skewed clock or a store that is still starting.
        assert "Wants=network-online.target systemd-time-wait-sync.service\n" in unit
        assert "After=network-online.target time-sync.target systemd-time-wait-sync.service rustfs.service\n" in unit
        assert "ExecStartPre=/usr/bin/curl " in unit
        assert "--retry-all-errors http://" in unit
    assert "--retry-all-errors http://100.64.0.10:9020/health/ready\n" in replica
    # Without a status endpoint a critical job's exit 2 fails the unit (the alert).
    assert "RUSTFS_MONITOR_CRITICAL_EXIT" not in source
    assert "RUSTFS_MONITOR_CRITICAL_EXIT" not in replica
    timer = render("rustfs-replication-monitor.timer.j2", REPLICA)
    assert "OnUnitActiveSec=300" in timer
    assert "OnBootSec=120" in timer
    env = render("rustfs-replication-monitor.env.j2", REPLICA, REPLICA_CREDS)
    assert 'RUSTFS_MONITOR_ACCESS_KEY="fixture-monitor"' in env
    assert 'RUSTFS_MONITOR_SECRET_KEY="fixture-monitor-value"' in env
    assert "fixture-root" not in env
    rows = json.loads(monitor_jobs(SOURCE))
    assert [row["heartbeat_bucket"] for row in rows] == ["backups", "backups"]
    assert "fixture" not in monitor_jobs(SOURCE)


def test_replica_listens_on_its_peer_address() -> None:
    assert REPLICA.endpoint == "http://100.64.0.10:9020"
    assert 'RUSTFS_ADDRESS="100.64.0.10:9020"' in render("rustfs.env.j2", REPLICA, REPLICA_CREDS)


def test_payload_carries_replications_and_their_remote_identity() -> None:
    payload = json.loads(iam_payload(SOURCE, SOURCE_CREDS))
    assert payload["replication"] == {"access": "fixture-replicator", "secret": "fixture-replicator-value"}
    assert [item["rule_id"] for item in payload["replications"]] == ["replica-backups", "replica-obsidian"]
    assert {bucket["noncurrent_expiry_days"] for bucket in payload["buckets"]} == {7}


@pytest.mark.parametrize(
    ("cfg", "creds", "message"),
    [
        (SOURCE, RustfsCredentials(root=ROOT, monitor=MONITOR), "replication credentials"),
        (SOURCE, RustfsCredentials(root=ROOT, replication=REPLICATOR), "monitor credentials"),
        (REPLICA, RustfsCredentials(root=ROOT, identities={"monitor": MONITOR}), "monitor credentials"),
    ],
)
def test_credentials_must_match_declarations(cfg: RustfsConfig, creds: RustfsCredentials, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        execute(cfg, monitor_facts(cfg, SOURCE_CREDS if cfg is SOURCE else REPLICA_CREDS), creds)


@pytest.mark.parametrize(
    "change",
    [
        {"bind_host": "0.0.0.0"},
        {"bind_host": "replica.example"},
        {"bind_host": "100.064.0.1"},
        {"buckets": (RustfsBucket(name="backups", versioning=False), BUCKETS[1])},
        {"replications": (*SOURCE.replications, SOURCE.replications[0])},
        {"monitor": {"role": "source", "jobs": [job.model_dump() for job in JOBS]}},
        {"monitor": {"role": "replica", "jobs": [{"name": "x", "bucket": "other"}]}},
        {"replications": SOURCE.replications[:1]},
        {"replications": (SOURCE.replications[0].model_copy(update={"target_bucket": "elsewhere"}),
                          SOURCE.replications[1])},
        {"monitor": {"role": "source", "jobs": [job.model_dump() for job in JOBS],
                     "replica_endpoint": "https://replica.example:9020"}},
    ],
)  # fmt: skip
def test_incoherent_replication_configuration_refused(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        RustfsConfig(**{**SOURCE.model_dump(), **change})


PEER = RustfsHostsEntry(address="100.64.0.10", name="replica.example")
PINNED = SOURCE.model_copy(update={"peer_hosts_entries": (PEER,)})
HOSTS_ADD = PREFIX + "Add '100.64.0.10 replica.example' to /etc/hosts"


@pytest.mark.parametrize(
    ("hosts", "changed"),
    [
        ("127.0.0.1 localhost\n", [HOSTS_ADD]),
        ("127.0.0.1 localhost\n100.64.0.10 replica.example # pinned\n", []),
        ("100.64.0.10 REPLICA.example\n", []),
    ],
)
def test_peer_hosts_entry_is_appended_once(hosts: str, changed: list[str]) -> None:
    response = {**monitor_facts(PINNED, SOURCE_CREDS), **fakehost.file("/etc/hosts", hosts)}
    run = execute(PINNED, response, SOURCE_CREDS)
    assert run.succeeded, run.error
    assert run.mutating_changed_ops == changed
    if changed:
        (command,) = [c for c in run.executed_commands if "/etc/hosts" in c]
        assert "grep -qxF -- '100.64.0.10 replica.example' /etc/hosts" in command


@pytest.mark.parametrize(
    "hosts",
    [
        "100.64.0.11 replica.example\n",
        "100.64.0.10 replica.example other\n",
        "100.64.0.10 other\n",
        "100.64.0.11 Replica.Example\n",
    ],
)
def test_conflicting_hosts_lines_refuse_before_any_write(hosts: str) -> None:
    response = {**monitor_facts(PINNED, SOURCE_CREDS), **fakehost.file("/etc/hosts", hosts)}
    run = execute(PINNED, response, SOURCE_CREDS)
    assert not run.succeeded
    assert "/etc/hosts" in str(run.error)
    assert run.mutating_changed_ops == []


def test_peer_hosts_entry_names_ignore_case_and_allow_digit_labels() -> None:
    endpoint = SOURCE.replications[0].model_copy(update={"endpoint": "3NAS:9020"})
    cfg = RustfsConfig(
        **{
            **SOURCE.model_dump(),
            "replications": (endpoint, SOURCE.replications[1]),
            "peer_hosts_entries": ({"address": "100.64.0.12", "name": "3nas"},),
        }
    )
    assert [entry.line for entry in cfg.peer_hosts_entries] == ["100.64.0.12 3nas"]
    assert RustfsHostsEntry(address="100.64.0.12", name="Replica.Example").name == "replica.example"


def test_peer_hosts_entries_may_pin_the_monitors_replica_name_too() -> None:
    moved = tuple(
        item.model_copy(update={"endpoint": "lan.example:443", "secure": True}) for item in SOURCE.replications
    )
    entries = ({"address": "100.64.0.10", "name": "replica.example"}, {"address": "192.0.2.10", "name": "lan.example"})
    cfg = RustfsConfig(**{**SOURCE.model_dump(), "replications": moved, "peer_hosts_entries": entries})
    assert cfg.monitor is not None
    assert cfg.monitor.replica_endpoint == "http://replica.example:9020"
    assert [entry.name for entry in cfg.peer_hosts_entries] == ["replica.example", "lan.example"]


@pytest.mark.parametrize(
    "entries",
    [
        ({"address": "100.64.0.10", "name": "elsewhere.example"},),
        ({"address": "100.64.0.10", "name": "100.64.0.10"},),
        ({"address": "100.64.0.10", "name": "0x6464000a"},),
        ({"address": "127.0.0.1", "name": "replica.example"},),
        ({"address": "255.255.255.255", "name": "replica.example"},),
        ({"address": "100.064.0.10", "name": "replica.example"},),
        ({"address": "100.64.0.10", "name": "replica.example"}, {"address": "100.64.0.11", "name": "replica.example"}),
    ],
)
def test_peer_hosts_entries_only_for_replication_endpoints(entries: tuple[dict[str, str], ...]) -> None:
    with pytest.raises(ValidationError):
        RustfsConfig(**{**SOURCE.model_dump(), "peer_hosts_entries": entries})


@pytest.mark.parametrize(
    "job",
    [
        {"heartbeat": False},
        {"heartbeat": False, "heartbeat_status_bucket": "obsidian"},
        {"heartbeat": False, "heartbeat_status_bucket": "backups"},
        {"heartbeat_status_bucket": "backups"},
        {"heartbeat_key": "/abs"},
        {"heartbeat_key": "a/../b"},
        {"warning_hours": 6, "critical_hours": 2},
        {"queue_warning_minutes": -1},
    ],
)
def test_incoherent_monitor_jobs_refused(job: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        RustfsMonitorJob(name="obsidian", bucket="obsidian", **job)


def test_monitor_job_set_rules() -> None:
    with pytest.raises(ValidationError, match="another job's bucket"):
        RustfsReplicationMonitor(role="replica", jobs=JOBS[1:])
    with pytest.raises(ValidationError, match="unique"):
        RustfsReplicationMonitor(role="replica", jobs=(JOBS[0], JOBS[0]))
    with pytest.raises(ValidationError, match="two monitor intervals"):
        RustfsReplicationMonitor(
            role="replica",
            jobs=(RustfsMonitorJob(name="b", bucket="backups", parity_critical_hours=0.1),),
        )


# --- the helper's inspection against a fake S3/admin answer table ---------------------------------


def helper() -> types.ModuleType:
    module = types.ModuleType("rustfs_iam_host")
    exec(compile((FILES / "iam_host.py").read_text(), "iam_host", "exec"), module.__dict__)
    return module


ARN = "arn:rustfs:replication:us-east-1:dep:backups"
NS = 'xmlns="http://s3.amazonaws.com/doc/2006-03-01/"'
LIFECYCLE = (
    f"<LifecycleConfiguration {NS}><Rule><Expiration><ExpiredObjectDeleteMarker>true</ExpiredObjectDeleteMarker>"
    "</Expiration><Filter><Prefix></Prefix></Filter><ID>replicated-noncurrent-expiry</ID><NoncurrentVersionExpiration>"
    "<NoncurrentDays>7</NoncurrentDays></NoncurrentVersionExpiration><Status>Enabled</Status></Rule>"
    "</LifecycleConfiguration>"
)
VERSIONED = f"<VersioningConfiguration {NS}><Status>Enabled</Status></VersioningConfiguration>"


def replication_xml(rule_id: str = "replica-backups", arn: str = ARN, delete_markers: str = "Enabled") -> str:
    return (
        "<ReplicationConfiguration><Role></Role><Rule><DeleteMarkerReplication><Status>"
        f"{delete_markers}</Status></DeleteMarkerReplication><DeleteReplication><Status>Enabled</Status>"
        f"</DeleteReplication><Destination><Bucket>{arn}</Bucket></Destination><ExistingObjectReplication><Status>"
        "Enabled</Status></ExistingObjectReplication><Filter><Prefix></Prefix></Filter>"
        f"<ID>{rule_id}</ID><Priority>1</Priority><SourceSelectionCriteria><ReplicaModifications><Status>Enabled"
        "</Status></ReplicaModifications></SourceSelectionCriteria><Status>Enabled</Status></Rule>"
        "</ReplicationConfiguration>"
    )


def target(access: str = "fixture-replicator") -> dict[str, Any]:
    return {
        "arn": ARN,
        "type": "replication",
        "endpoint": "replica.example:9020",
        "targetbucket": "backups",
        "secure": False,
        "credentials": {"accessKey": access, "secretKey": ""},
    }


def converged() -> dict[tuple[str, str, str], tuple[int, bytes]]:
    return {
        ("HEAD", "/backups", ""): (200, b""),
        ("GET", "/backups", "versioning="): (200, VERSIONED.encode()),
        ("GET", "/backups", "lifecycle="): (200, LIFECYCLE.encode()),
        ("GET", "/rustfs/admin/v3/list-remote-targets", "bucket=backups"): (200, json.dumps([target()]).encode()),
        ("GET", "/backups", "replication="): (200, replication_xml().encode()),
    }


def inspect(answers: dict[tuple[str, str, str], tuple[int, bytes]]) -> list[str]:
    module = helper()
    cfg = RustfsConfig(buckets=BUCKETS[:1], replications=SOURCE.replications[:1])

    def request(
        self: Any,
        method: str,
        path: str,
        access: str,
        secret: str,
        query: Any = (),
        body: bytes = b"",
        headers: Any = None,
    ) -> tuple[int, bytes]:
        key = (method, path, "&".join(f"{k}={v}" for k, v in query))
        return answers[key]

    module.Api.request = request
    payload = json.loads(iam_payload(cfg, RustfsCredentials(root=ROOT, replication=REPLICATOR)))
    return [action for action, _ in module.inspect(module.Server(payload), payload)]


def test_converged_replication_has_nothing_pending() -> None:
    assert inspect(converged()) == []


@pytest.mark.parametrize(
    ("change", "pending"),
    [
        ({("GET", "/backups", "lifecycle="): (404, b"<Error><Code>NoSuchLifecycleConfiguration</Code></Error>")},
         ["lifecycle"]),
        ({("GET", "/backups", "lifecycle="): (200, LIFECYCLE.replace("<NoncurrentDays>7", "<NoncurrentDays>9")
                                              .encode())}, ["lifecycle"]),
        ({("GET", "/rustfs/admin/v3/list-remote-targets", "bucket=backups"): (200, b"[]")},
         ["target", "replication"]),
        ({("GET", "/rustfs/admin/v3/list-remote-targets", "bucket=backups"): (200, json.dumps([target("old")])
                                                                              .encode())}, ["target_credentials"]),
        ({("GET", "/backups", "replication="): (404, b"<Error><Code>ReplicationConfigurationNotFoundError</Code>"
                                                   b"</Error>")}, ["replication"]),
        ({("GET", "/backups", "replication="): (200, replication_xml(arn="arn:other").encode())}, ["replication"]),
        ({("GET", "/backups", "replication="): (200, replication_xml(delete_markers="Disabled").encode())},
         ["replication"]),
    ],
)  # fmt: skip
def test_drift_is_planned(change: dict[Any, Any], pending: list[str]) -> None:
    assert inspect({**converged(), **change}) == pending


@pytest.mark.parametrize(
    "change",
    [
        {("GET", "/backups", "lifecycle="): (200, LIFECYCLE.replace("replicated-noncurrent-expiry", "other").encode())},
        {("GET", "/backups", "replication="): (200, replication_xml(rule_id="foreign").encode())},
        {("GET", "/backups", "replication="): (200, replication_xml().replace("<Role></Role>", "<Role>arn:x</Role>")
                                               .encode())},
        {("GET", "/backups", "replication="): (500, b"<Error><Code>InternalError</Code></Error>")},
        {("GET", "/rustfs/admin/v3/list-remote-targets", "bucket=backups"): (200, json.dumps([target(), target()])
                                                                             .encode())},
        {("GET", "/rustfs/admin/v3/list-remote-targets", "bucket=backups"): (200, b"{")},
        {("GET", "/backups", "lifecycle="): (200, b"<not-xml")},
    ],
)  # fmt: skip
def test_foreign_or_unknown_state_refuses(change: dict[Any, Any]) -> None:
    with pytest.raises(Exception, match=r"refusing|failed|malformed|ambiguous") as error:
        inspect({**converged(), **change})
    assert type(error.value).__name__ == "Refused"


TARGETS = ("GET", "/rustfs/admin/v3/list-remote-targets", "bucket=backups")


@pytest.mark.parametrize(
    ("stored", "pending"),
    [
        # Another address or TLS setting of the managed rule's own target: updated in place, the rule stays.
        ({"endpoint": "old.example:9020"}, ["target_address"]),
        ({"secure": True}, ["target_address"]),
        ({"endpoint": "old.example:9020", "credentials": {"accessKey": "old"}}, ["target_address"]),
        # Not the managed rule's target, or another bucket: a new target and rule.
        ({"endpoint": "old.example:9020", "arn": "arn:other"}, ["target", "replication"]),
        ({"endpoint": "old.example:9020", "targetbucket": "elsewhere"}, ["target", "replication"]),
    ],
)
def test_a_changed_target_address_keeps_the_target(stored: dict[str, Any], pending: list[str]) -> None:
    assert inspect({**converged(), TARGETS: (200, json.dumps([{**target(), **stored}]).encode())}) == pending


def test_an_unused_target_at_the_declared_address_refuses_instead_of_losing_the_rules_arn() -> None:
    old = {**target(), "endpoint": "old.example:9020"}
    unused = {**target(), "arn": "arn:unused"}
    with pytest.raises(Exception, match="refusing to switch the rule"):
        inspect({**converged(), TARGETS: (200, json.dumps([old, unused]).encode())})


@pytest.mark.parametrize("action", ["target_address", "target_credentials"])
def test_an_existing_target_is_updated_by_its_arn(action: str) -> None:
    module = helper()
    calls: list[tuple[Any, ...]] = []

    class Server:
        api = types.SimpleNamespace(region="us-east-1")

        def ok(self, method: str, path: str, query: Any = (), body: bytes = b"", description: str = "") -> bytes:
            calls.append((method, path, list(query), json.loads(body)))
            return b""

    item = {
        "bucket": "backups",
        "rule_id": "replica-backups",
        "endpoint": "new.example:443",
        "target_bucket": "backups",
        "secure": True,
        "arn": ARN,
    }
    module.apply(Server(), [(action, item)], {"access": "a", "secret": "s"})
    ((method, path, query, body),) = calls
    assert (method, path) == ("PUT", "/rustfs/admin/v3/set-remote-target")
    assert query == [("bucket", "backups"), ("update", "true"), ("creds", "true")]
    assert (body["arn"], body["endpoint"], body["secure"]) == (ARN, "new.example:443", True)


def test_fresh_bucket_plans_everything_without_further_reads() -> None:
    answers = {("HEAD", "/backups", ""): (404, b"")}
    assert inspect(answers) == ["bucket", "lifecycle", "target", "replication"]


# --- the monitor script against a fake client -----------------------------------------------------


class FakeApi:
    """S3 and admin answers of both sides from one object table.

    ``absent_on_replica`` hides objects from the replica endpoint, ``fault``
    (``(endpoint, method, path, query) -> kind | None``) injects transport
    trouble: ``lost`` (refused at once), ``stall`` (no answer at all) or
    ``answer lost`` (executed, answer never arrives). With a ``clock`` every
    request takes 0.25 s of simulated time.
    """

    iam: ClassVar[Any] = None
    objects: ClassVar[dict[tuple[str, str], tuple[bytes, str]]] = {}
    absent_on_replica: ClassVar[set[tuple[str, str]]] = set()
    puts: ClassVar[list[tuple[str, bytes]]] = []
    calls: ClassVar[list[tuple[str, str, str, dict[str, str]]]] = []
    metrics: ClassVar[dict[str, Any]] = {"queued": {"curr": {"count": 0.0, "bytes": 0.0}}}
    fail: ClassVar[set[str]] = set()
    fault: ClassVar[Any] = None
    clock: ClassVar[Any] = None

    def __init__(self, endpoint: str, region: str, remote: bool = False) -> None:
        self.endpoint = endpoint

    def request(self, method: str, path: str, access: str, secret: str, query: Any = (), body: bytes = b"",
                headers: Any = None) -> tuple[int, bytes]:  # fmt: skip
        query = dict(query)
        self.calls.append((self.endpoint, method, path, query))
        kind = FakeApi.fault(self.endpoint, method, path, query) if FakeApi.fault else None
        if self.clock:
            self.clock.now += 3600 if kind in ("stall", "answer lost") else 0.25
        if self.endpoint in self.fail or kind in ("lost", "stall"):
            raise self.iam.Refused("server request failed or timed out")
        answer = self.answer(method, path, query, body)
        if kind == "answer lost":
            raise self.iam.Refused("server request failed or timed out")
        return answer

    def answer(self, method: str, path: str, query: dict[str, str], body: bytes) -> tuple[int, bytes]:
        if path.endswith("replicationmetrics"):
            return 200, json.dumps(self.metrics).encode()
        bucket, _, key = path.lstrip("/").partition("/")
        if method == "PUT":
            self.puts.append((path, body))
            self.objects[(bucket, key)] = (body, stamp(timedelta()))
            return 200, b""
        visible = {
            name: value
            for name, value in self.objects.items()
            if not (self.endpoint.startswith("http://replica") and name in self.absent_on_replica)
        }
        if key:
            found = visible.get((bucket, key))
            return (200, found[0]) if found else (404, b"<Error><Code>NoSuchKey</Code></Error>")
        rows = sorted((k, v) for (b, k), v in visible.items() if b == bucket and k.startswith(query.get("prefix", "")))
        start, size = int(query.get("continuation-token", 0)), int(query["max-keys"])
        contents = "".join(
            f"<Contents><Key>{k}</Key><Size>{len(v[0])}</Size><LastModified>{v[1]}</LastModified></Contents>"
            for k, v in rows[start : start + size]
        )
        more = start + size < len(rows)
        tail = f"<IsTruncated>true</IsTruncated><NextContinuationToken>{start + size}</NextContinuationToken>"
        tail = tail if more else "<IsTruncated>false</IsTruncated>"
        return 200, f"<ListBucketResult {NS}>{contents}{tail}</ListBucketResult>".encode()


class SimClock:
    """Simulated monotonic clock, pause and per-attempt bound for the monitor's ``Run``."""

    def __init__(self, monitor: types.ModuleType) -> None:
        self.monitor, self.now = monitor, 1000.0
        self.sleeps: list[float] = []
        self.limits: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def bound(self, call: Any, until: float) -> Any:
        """Like ``bounded``: an attempt still running at ``until`` ends exactly then."""
        start = self.now
        self.limits.append(until - start)
        try:
            return call()
        finally:
            if self.now > until:
                self.now = until
                raise self.monitor.lost_after(until - start)

    def run(self, budget: int = 600) -> Any:
        FakeApi.clock = self
        return self.monitor.Run(self.monitor.library(), budget=budget, clock=self, sleep=self.sleep, bound=self.bound)


@pytest.fixture
def monitor(monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    iam = helper()
    FakeApi.iam = iam
    FakeApi.objects, FakeApi.puts, FakeApi.calls, FakeApi.fail = {}, [], [], set()
    FakeApi.absent_on_replica, FakeApi.fault, FakeApi.clock = set(), None, None
    iam.Api = FakeApi  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "rustfs_iam_host", iam)
    module = types.ModuleType("replication_monitor")
    exec(compile((FILES / "replication_monitor.py").read_text(), "replication_monitor", "exec"), module.__dict__)
    for key, value in {
        "RUSTFS_ACCESS_KEY": "fixture-root",
        "RUSTFS_SECRET_KEY": "fixture-root-value",
        "RUSTFS_MONITOR_ACCESS_KEY": "fixture-monitor",
        "RUSTFS_MONITOR_SECRET_KEY": "fixture-monitor-value",
    }.items():
        monkeypatch.setenv(key, value)
    return module


def rows() -> list[dict[str, Any]]:
    return list(json.loads(monitor_jobs(SOURCE)))


def stamp(age: timedelta) -> str:
    return (datetime.now(UTC) - age).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def test_heartbeat_measures_both_sides_and_writes_status_objects(monitor: types.ModuleType) -> None:
    FakeApi.objects = {
        ("backups", "a"): (b"12345", stamp(timedelta())),
        ("obsidian", "n.md"): (b"x", stamp(timedelta())),
    }
    assert monitor.heartbeat(monitor.library(), "http://127.0.0.1:9020", "http://replica.example:9020", rows()) == 0
    written = {path: json.loads(body) for path, body in FakeApi.puts}
    assert set(written) == {
        "/backups/_replication-health/heartbeat.json",
        "/backups/_replication-health/jobs/obsidian.json",
    }
    obsidian = written["/backups/_replication-health/jobs/obsidian.json"]
    assert obsidian["bucket"] == "obsidian"
    assert obsidian["parity_ok"] is True
    assert obsidian["source_objects"] == obsidian["destination_objects"] == 1


def test_heartbeat_failure_names_the_bucket_but_no_secret(
    monitor: types.ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    FakeApi.fail = {"http://replica.example:9020"}
    run = SimClock(monitor).run()
    assert heartbeat(monitor, run) == 2
    err = capsys.readouterr().err
    assert (
        "heartbeat job failed for bucket=backups: replica list backups page 1: "
        "server request failed or timed out (attempt 3)\n"
    ) in err
    assert "fixture" not in err
    assert FakeApi.puts == []


def test_heartbeat_counts_an_empty_source_against_a_nonempty_replica(monitor: types.ModuleType) -> None:
    class Sides(FakeApi):
        def request(self, method: str, path: str, *args: Any, **kwargs: Any) -> tuple[int, bytes]:
            if method == "GET" and path == "/backups" and self.endpoint.startswith("http://replica"):
                FakeApi.objects[("backups", "left-behind")] = (b"x" * 10, stamp(timedelta()))
                try:
                    return super().request(method, path, *args, **kwargs)
                finally:
                    del FakeApi.objects[("backups", "left-behind")]
            return super().request(method, path, *args, **kwargs)

    monitor.library().Api = Sides
    assert monitor.heartbeat(monitor.library(), "http://127.0.0.1:9020", "http://replica.example:9020", rows()) == 0
    backups = json.loads(dict(FakeApi.puts)["/backups/_replication-health/heartbeat.json"])
    assert backups["source_size_bytes"] == 0
    assert backups["size_diff_percent"] == 100.0
    assert backups["parity_ok"] is False


def test_server_error_codes_stay_out_of_diagnostics(
    monitor: types.ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    class Denied(FakeApi):
        def request(self, *args: Any, **kwargs: Any) -> tuple[int, bytes]:
            return 403, b"<Error><Code>LeakedValue</Code></Error>"

    monitor.library().Api = Denied
    assert monitor.heartbeat(monitor.library(), "http://127.0.0.1:9020", "http://replica.example:9020", rows()) == 2
    err = capsys.readouterr().err
    assert "answered 403" in err
    assert "LeakedValue" not in err


def heartbeat(monitor: types.ModuleType, run: Any = None) -> int:
    return int(monitor.heartbeat(monitor.library(), "http://127.0.0.1:9020", "http://replica.example:9020", rows(),
                                 run))  # fmt: skip


def written(key: str = "_replication-health/heartbeat.json") -> dict[str, Any]:
    return dict(json.loads(FakeApi.objects[("backups", key)][0]))


def backups_with(count: int) -> None:
    FakeApi.objects = {("backups", f"obj-{n}"): (b"x" * 100, stamp(timedelta())) for n in range(count)}


def page(query: dict[str, str]) -> int:
    return int(query.get("continuation-token", 0)) // int(query["max-keys"]) + 1


@pytest.mark.parametrize(("side", "tokens"), [("local", ["A", "A"]), ("replica", ["A", "B", "A"])])
def test_listing_cycle_only_fails_its_job(
    monitor: types.ModuleType, capsys: pytest.CaptureFixture[str], side: str, tokens: list[str]
) -> None:
    backups_with(1)
    requested: list[str | None] = []

    class CyclicListing(FakeApi):
        def answer(self, method: str, path: str, query: dict[str, str], body: bytes) -> tuple[int, bytes]:
            on_replica = self.endpoint.startswith("http://replica")
            if path == "/backups" and on_replica == (side == "replica"):
                requested.append(query.get("continuation-token"))
                # Reuse a real object's page, replacing only its continuation fields.
                status, data = super().answer(method, path, {**query, "continuation-token": "0"}, body)
                token = tokens[len(requested) - 1]
                tail = f"<IsTruncated>true</IsTruncated><NextContinuationToken>{token}</NextContinuationToken>"
                return status, data.replace(b"<IsTruncated>false</IsTruncated>", tail.encode())
            return super().answer(method, path, query, body)

    monitor.library().Api = CyclicListing
    assert heartbeat(monitor, SimClock(monitor).run()) == 2
    assert requested == [None, *tokens[:-1]]
    assert capsys.readouterr().err == (
        f"heartbeat job failed for bucket=backups: {side} list backups page {len(tokens)}: "
        "object listing repeated a continuation token\n"
    )
    assert [path for path, _ in FakeApi.puts] == ["/backups/_replication-health/jobs/obsidian.json"]
    assert written("_replication-health/jobs/obsidian.json")["parity_ok"] is True


def test_a_lost_listing_page_is_retried_and_counted_once(
    monitor: types.ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    monitor.__dict__["PAGE"] = 2  # two objects per listing page; the module is fresh per test
    backups_with(5)
    lost: list[int] = []

    def fault(endpoint: str, method: str, path: str, query: dict[str, str]) -> str | None:
        if endpoint.startswith("http://replica") and path == "/backups" and page(query) == 2 and not lost:
            lost.append(1)
            return "lost"
        return None

    FakeApi.fault = fault
    clock = SimClock(monitor)
    assert heartbeat(monitor, clock.run()) == 0
    assert capsys.readouterr().err == ""
    assert clock.sleeps == [3]
    payload = written()
    assert payload["source_objects"] == payload["destination_objects"] == 5
    assert payload["source_size_bytes"] == payload["destination_size_bytes"] == 500
    assert written("_replication-health/jobs/obsidian.json")["parity_ok"] is True
    assert payload["parity_ok"] is True


def test_a_lost_put_answer_is_confirmed_by_its_run_id_and_never_repeated(
    monitor: types.ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    backups_with(1)
    FakeApi.fault = lambda endpoint, method, path, query: "answer lost" if method == "PUT" else None
    clock = SimClock(monitor)
    run = clock.run()
    assert heartbeat(monitor, run) == 0
    puts = [call for call in FakeApi.calls if call[1] == "PUT"]
    assert [path for _endpoint, _method, path, _query in puts] == [
        "/backups/_replication-health/heartbeat.json",
        "/backups/_replication-health/jobs/obsidian.json",
    ]
    assert written()["run_id"] == run.run_id
    assert clock.sleeps == []
    err = capsys.readouterr().err
    assert err.count("PUT answer lost, write confirmed by read-back") == 2


def test_a_put_lost_before_the_server_is_unconfirmed_not_repeated(
    monitor: types.ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    backups_with(1)
    FakeApi.objects[("backups", "_replication-health/heartbeat.json")] = (
        json.dumps({"run_id": "an-earlier-run"}).encode(),
        stamp(timedelta(minutes=5)),
    )

    def fault(endpoint: str, method: str, path: str, query: dict[str, str]) -> str | None:
        return "stall" if method == "PUT" and path.endswith("/heartbeat.json") else None

    FakeApi.fault = fault
    assert heartbeat(monitor, SimClock(monitor).run()) == 2
    assert [call[2] for call in FakeApi.calls if call[1] == "PUT"] == [
        "/backups/_replication-health/heartbeat.json",
        "/backups/_replication-health/jobs/obsidian.json",
    ]
    assert written()["run_id"] == "an-earlier-run"
    err = capsys.readouterr().err
    assert (
        "heartbeat job failed for bucket=backups: local PUT backups: no complete answer within 30 s (attempt 1); "
        "heartbeat unconfirmed, read-back: the object is another run's\n"
    ) in err
    assert "bucket=obsidian" not in err


def test_a_stall_shortly_before_the_deadline_ends_the_run_inside_its_budget(
    monitor: types.ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    backups_with(3)
    FakeApi.fault = lambda endpoint, method, path, query: "stall" if endpoint.startswith("http://replica") else None
    clock = SimClock(monitor)
    run = clock.run()
    clock.now = run.deadline - 20
    assert heartbeat(monitor, run) == 2
    # The stalled attempt (after two local requests) got only what was left and no pause followed it.
    assert clock.limits[-1] == pytest.approx(20 - 2 * 0.25)
    assert clock.sleeps == []
    assert clock.now == pytest.approx(run.deadline)
    err = capsys.readouterr().err.splitlines()
    assert err == [
        "heartbeat job failed for bucket=backups: replica list backups page 1: no complete answer within 19.5 s "
        "(attempt 1); run budget too short for a retry",
        "heartbeat job failed for bucket=obsidian: local replication metrics obsidian: run budget of 600 s spent "
        "before attempt 1",
    ]
    assert FakeApi.puts == []


def test_the_budget_is_checked_before_each_retry_pause(
    monitor: types.ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    backups_with(1)
    FakeApi.fault = lambda endpoint, method, path, query: "lost" if endpoint.startswith("http://replica") else None
    clock = SimClock(monitor)
    run = clock.run()
    clock.now = run.deadline - 13
    assert heartbeat(monitor, run) == 2
    # Each job: 3 s fit (13 s and 8.5 s left), 10 s would not; no pause the budget cannot follow.
    assert clock.sleeps == [3, 3]
    assert clock.now < run.deadline
    assert (
        "replica list backups page 1: server request failed or timed out (attempt 2); run budget too short for a retry"
    ) in capsys.readouterr().err


def test_a_put_after_the_budget_is_refused_without_a_read_back(
    monitor: types.ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    backups_with(1)
    clock = SimClock(monitor)
    run = clock.run()
    # Metrics, the local and the replica listing take 0.25 s each: the last answer arrives at the deadline.
    clock.now = run.deadline - 0.75
    assert heartbeat(monitor, run) == 2
    assert [call for call in FakeApi.calls if call[1] == "PUT" or call[2].endswith(".json")] == []
    assert (
        "heartbeat job failed for bucket=backups: local PUT backups: run budget of 600 s spent before attempt 1\n"
    ) in capsys.readouterr().err


def test_complete_http_answers_are_not_retried(monitor: types.ModuleType, capsys: pytest.CaptureFixture[str]) -> None:
    class Busy(FakeApi):
        def request(self, *args: Any, **kwargs: Any) -> tuple[int, bytes]:
            FakeApi.calls.append(("busy", "GET", "", {}))
            return 503, b"<Error><Code>SlowDown</Code></Error>"

    monitor.library().Api = Busy
    clock = SimClock(monitor)
    assert heartbeat(monitor, clock.run()) == 2
    assert len(FakeApi.calls) == 2
    assert clock.sleeps == []
    assert "local replication metrics backups: answered 503" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ("size", "replica list backups page 2: object listing has an entry without key or size"),
        ("negative", "replica list backups page 2: object listing has an entry without key or size"),
        ("no size", "replica list backups page 2: object listing has an entry without key or size"),
        ("modified", "replica list backups page 2: object listing has an entry without a valid LastModified"),
        ("flag", "replica list backups page 2: object listing has no valid IsTruncated"),
        ("xml", "replica list backups page 2: object listing is malformed"),
        ("token", "replica list backups page 2: truncated object listing without a continuation token"),
        ("metrics", "local replication metrics backups: replication metrics are malformed"),
        ("count", "local replication metrics backups: queued count: not a non-negative whole number"),
        ("half", "local replication metrics backups: queued count: not a non-negative whole number"),
        ("curr", "local replication metrics backups: replication metrics have a malformed queued.curr"),
        ("false", "local replication metrics backups: replication metrics have a malformed queued.curr"),
        ("list", "local replication metrics backups: replication metrics have a malformed queued.curr"),
        ("huge", "local replication metrics backups: queued count: not a non-negative whole number"),
    ],
)
def test_every_parse_refusal_names_side_operation_and_page(
    monitor: types.ModuleType, capsys: pytest.CaptureFixture[str], fault: str, message: str
) -> None:
    monitor.__dict__["PAGE"] = 2  # two objects per listing page; the module is fresh per test
    backups_with(5)

    class Broken(FakeApi):
        def request(self, method: str, path: str, *args: Any, **kwargs: Any) -> tuple[int, bytes]:
            status, data = super().request(method, path, *args, **kwargs)
            query = dict(kwargs.get("query", ()))
            metrics = {
                "metrics": b"[]",
                "count": b'{"queued": {"curr": {"count": "many"}}}',
                "half": b'{"queued": {"curr": {"count": 0.5, "bytes": 0}}}',
                "curr": b'{"queued": {"curr": 5}}',
                "false": b'{"queued": false}',
                "list": b'{"queued": {"curr": []}}',
                "huge": b'{"queued": {"curr": {"count": -1' + b"0" * 400 + b"}}}",
            }
            if path.endswith("replicationmetrics") and fault in metrics:
                return 200, metrics[fault]
            if self.endpoint.startswith("http://replica") and path == "/backups" and page(query) == 2:
                edits = {
                    "size": (b"<Size>100</Size>", b"<Size>secret-ish</Size>"),
                    "negative": (b"<Size>100</Size>", b"<Size>-1</Size>"),
                    "no size": (b"<Size>100</Size>", b""),
                    "modified": (b"<LastModified>", b"<LastModified>secret-ish"),
                    "flag": (b"<IsTruncated>true</IsTruncated>", b"<IsTruncated>yes</IsTruncated>"),
                }
                if fault in edits:
                    return 200, data.replace(*edits[fault], 1)
                if fault == "xml":
                    return 200, data[:40]
                if fault == "token":
                    return 200, data.replace(b"<NextContinuationToken>4</NextContinuationToken>", b"")
            return status, data

    monitor.library().Api = Broken
    assert heartbeat(monitor, SimClock(monitor).run()) == 2
    err = capsys.readouterr().err
    assert f"heartbeat job failed for bucket=backups: {message}\n" in err
    assert "secret-ish" not in err


def test_a_real_parity_gap_stays_visible_through_retries(monitor: types.ModuleType, tmp_path: Path) -> None:
    monitor.__dict__["PAGE"] = 2  # two objects per listing page; the module is fresh per test
    backups_with(6)
    FakeApi.absent_on_replica = {("backups", "obj-4"), ("backups", "obj-5")}
    seen: set[tuple[str, int]] = set()

    def fault(endpoint: str, method: str, path: str, query: dict[str, str]) -> str | None:
        """Each listing page of either side is lost once."""
        if path != "/backups" or method != "GET":
            return None
        key = (endpoint, page(query))
        if key in seen:
            return None
        seen.add(key)
        return "lost"

    FakeApi.fault = fault
    assert heartbeat(monitor, SimClock(monitor).run()) == 0
    payload = written()
    assert (payload["source_objects"], payload["destination_objects"], payload["object_delta"]) == (6, 4, 2)
    assert payload["size_diff_bytes"] == 200
    assert payload["parity_ok"] is False
    # The replica's probe reads the gap and, past the parity grace, pages.
    FakeApi.fault, FakeApi.absent_on_replica = None, set()
    assert monitor.probe(monitor.library(), "http://100.64.0.10:9020", str(tmp_path), rows()) == 0
    status = json.loads((tmp_path / "backups/status.json").read_text())
    assert status["parity_ok"] is False
    assert status["warning_reasons"] == ["size_delta_exceeds_tolerance"]
    assert monitor.evaluate(rows()[0], payload, 0, 3600)[:3] == ("critical", ["size_delta_exceeds_tolerance"], [])


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (b"{not json", "replica GET backups: heartbeat object is malformed"),
        (
            b'{"bucket": "backups", "queued_count": "lots"}',
            "replica GET backups: heartbeat field queued_count: not a non-negative whole number",
        ),
        (
            b'{"bucket": "backups", "object_delta": 0.5}',
            "replica GET backups: heartbeat field object_delta: not a non-negative whole number",
        ),
        (
            b'{"bucket": "backups", "size_diff_percent": "NaN"}',
            "replica GET backups: heartbeat field size_diff_percent: not a finite number",
        ),
        (
            b'{"bucket": "backups", "size_diff_percent": 1' + b"0" * 400 + b"}",
            "replica GET backups: heartbeat field size_diff_percent: not a finite number",
        ),
    ],
)
def test_a_broken_heartbeat_on_the_replica_names_its_request(
    monitor: types.ModuleType, tmp_path: Path, body: bytes, message: str
) -> None:
    FakeApi.objects = {("backups", "_replication-health/heartbeat.json"): (body, stamp(timedelta()))}
    assert (
        monitor.probe(monitor.library(), "http://100.64.0.10:9020", str(tmp_path), rows(), SimClock(monitor).run()) == 2
    )
    assert json.loads((tmp_path / "backups/status.json").read_text())["error"] == message


def test_bounded_gives_up_on_a_call_that_does_not_return(monitor: types.ModuleType) -> None:
    import threading
    import time

    release = threading.Event()
    started = time.monotonic()
    with pytest.raises(monitor.Unanswered, match=r"no complete answer within 0\.1 s"):
        monitor.bounded(lambda: release.wait(30), time.monotonic() + 0.1)
    assert time.monotonic() - started < 5
    release.set()
    assert monitor.bounded(lambda: 7, time.monotonic() + 5) == 7
    with pytest.raises(ZeroDivisionError):
        monitor.bounded(lambda: 1 / 0, time.monotonic() + 5)


def test_bounded_starts_no_call_after_its_deadline_and_drops_a_late_answer(monitor: types.ModuleType) -> None:
    import time

    started: list[int] = []
    with pytest.raises(monitor.Unanswered):
        monitor.bounded(lambda: started.append(1), time.monotonic() - 1)
    assert started == []

    def late() -> int:
        time.sleep(0.2)
        return 7

    with pytest.raises(monitor.Unanswered):
        monitor.bounded(late, time.monotonic() + 0.1)


def test_bounded_keeps_an_answer_recorded_in_time(monitor: types.ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker may still be alive after recording its outcome; the recorded time decides."""
    import threading

    class Lingering(threading.Thread):
        def is_alive(self) -> bool:
            return True

    monkeypatch.setattr(monitor.threading, "Thread", Lingering)
    import time

    assert monitor.bounded(lambda: 7, time.monotonic() + 5) == 7


def short_body_server(answer: bytes) -> int:
    """One-shot HTTP server on 127.0.0.1 that sends ``answer`` and closes."""
    import socket
    import threading

    listener = socket.create_server(("127.0.0.1", 0))

    def serve() -> None:
        connection, _ = listener.accept()
        with connection:
            connection.recv(65536)
            connection.sendall(answer)
        listener.close()

    threading.Thread(target=serve, daemon=True).start()
    return int(listener.getsockname()[1])


def test_the_helper_reports_a_body_cut_short_as_lost() -> None:
    iam = helper()
    port = short_body_server(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n<ListBucketResult>")
    with pytest.raises(iam.Refused, match="server request failed or timed out"):
        iam.Api(f"http://127.0.0.1:{port}", "us-east-1").request("GET", "/backups", "a", "b")
    port = short_body_server(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\nfull")
    assert iam.Api(f"http://127.0.0.1:{port}", "us-east-1").request("GET", "/backups", "a", "b") == (200, b"full")


def test_a_failed_read_back_leaves_the_heartbeat_unconfirmed(
    monitor: types.ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    backups_with(1)
    FakeApi.fault = lambda endpoint, method, path, query: "stall" if method == "PUT" else None
    assert heartbeat(monitor, SimClock(monitor).run()) == 2
    err = capsys.readouterr().err
    assert (
        "heartbeat job failed for bucket=backups: local PUT backups: no complete answer within 30 s (attempt 1); "
        "heartbeat unconfirmed, read-back: answered 404\n"
    ) in err


def heartbeat_object(bucket: str, **values: Any) -> bytes:
    payload = {"bucket": bucket, "parity_ok": True, "queued_count": 0, "object_delta": 0, "object_delta_tolerance": 200,
               "size_diff_percent": 0.0, "parity_tolerance_percent": 0.1, "size_diff_bytes": 0,
               "source_objects": 0, "destination_objects": 0, "source_size_bytes": 0, "destination_size_bytes": 0,
               "queued_bytes": 0, "parity_size_delta_tolerance_bytes": 0, **values}  # fmt: skip
    return json.dumps(payload).encode()


def test_probe_keeps_minio_status_contract_and_markers(monitor: types.ModuleType, tmp_path: Path) -> None:
    # obsidian has missed parity for two hours: its queue is no longer a burst.
    aged = tmp_path / "obsidian/parity.marker"
    aged.parent.mkdir(parents=True)
    aged.touch()
    two_hours_ago = datetime.now(UTC).timestamp() - 2 * 3600
    os.utime(aged, (two_hours_ago, two_hours_ago))
    FakeApi.objects = {
        ("backups", "_replication-health/heartbeat.json"): (heartbeat_object("backups"), stamp(timedelta(minutes=3))),
        ("backups", "_replication-health/jobs/obsidian.json"): (
            heartbeat_object("obsidian", parity_ok=False, queued_count=4),
            stamp(timedelta(hours=3)),
        ),
    }
    assert monitor.probe(monitor.library(), "http://100.64.0.10:9020", str(tmp_path), rows()) == 2
    backups = json.loads((tmp_path / "backups/status.json").read_text())
    assert backups["level"] == "ok"
    assert backups["lag_basis"] == "heartbeat_in_bucket"
    assert 170 <= backups["lag_seconds"] <= 200
    obsidian = json.loads((tmp_path / "obsidian/status.json").read_text())
    assert obsidian["level"] == "critical"
    assert obsidian["critical_reasons"] == ["replication_queue_nonzero"]
    assert obsidian["warning_reasons"] == []
    assert 2 * 3600 - 60 <= obsidian["parity_breach_seconds"] <= 2 * 3600 + 60
    assert backups["parity_breach_seconds"] == 0
    assert obsidian["lag_basis"] == "status_object_in_heartbeat_bucket"
    lag = (tmp_path / "obsidian/lag.marker").stat().st_mtime
    assert abs(datetime.now(UTC).timestamp() - lag - 3 * 3600) < 60
    # The parity marker follows parity_ok: obsidian's stays old, backups' is fresh.
    assert abs(aged.stat().st_mtime - two_hours_ago) < 2
    assert set(backups) == set(obsidian)


@pytest.mark.parametrize("failure", ["directory", "marker", "replace"])
def test_probe_continues_after_local_publication_failure(
    monitor: types.ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    jobs = rows()
    jobs[0]["required"] = False
    monkeypatch.setenv("RUSTFS_MONITOR_CRITICAL_EXIT", "0")
    args = (monitor.library(), "http://replica:9020", str(tmp_path), jobs)
    first, second = (tmp_path / job["name"] for job in jobs)
    status = first / "status.json"
    previous = b'{"checked_at":"previous run"}\n'
    key = ("backups", jobs[0]["heartbeat_key"])
    FakeApi.objects = {key: (heartbeat_object("backups"), stamp(timedelta()))}
    # The second job publishes a critical measurement (missing heartbeat).
    with monkeypatch.context() as fault:
        if failure == "directory":
            first.touch()
        else:
            first.mkdir()
            status.write_bytes(previous)
            if failure == "marker":
                # A non-directory in the marker path makes the real touch fail.
                (first / "lag.marker").symlink_to(first / "status.json" / "marker")
            else:
                replace = Path.replace

                def fail_replace(source: Path, target: Path) -> Path:
                    if target == status:
                        raise OSError("private filesystem detail")
                    return replace(source, target)

                fault.setattr(Path, "replace", fail_replace)
        assert monitor.probe(*args) == 2
        lines = capsys.readouterr().err.splitlines()
        assert len(lines) == 2
        assert lines[0].startswith("job=backups status publication failed:")
        assert "private filesystem detail" not in lines[0]
        assert json.loads((second / "status.json").read_bytes())["level"] == "critical"
        if failure != "directory":
            assert status.read_bytes() == previous
    if failure == "directory":
        first.unlink()
    elif failure == "marker":
        (first / "lag.marker").unlink()
    FakeApi.objects[("backups", jobs[1]["heartbeat_key"])] = (heartbeat_object("obsidian"), stamp(timedelta()))
    assert monitor.probe(*args) == 0
    assert [json.loads((state / "status.json").read_bytes())["level"] for state in (first, second)] == ["ok", "ok"]


@pytest.mark.parametrize(
    ("attested", "local", "measurements"),
    [
        ({"object_delta_tolerance": 2}, {"parity_object_delta_tolerance": 0},
         {"source_objects": 7, "destination_objects": 6, "object_delta": 1}),
        ({"parity_tolerance_percent": 2}, {"parity_tolerance_percent": 0.1},
         {"source_size_bytes": 100, "destination_size_bytes": 99, "size_diff_bytes": 1, "size_diff_percent": 1}),
        ({"parity_size_delta_tolerance_bytes": 1}, {"parity_size_delta_tolerance_bytes": 0},
         {"source_size_bytes": 100, "destination_size_bytes": 99, "size_diff_bytes": 1, "size_diff_percent": 1}),
    ],
)  # fmt: skip
def test_replica_waits_for_matching_heartbeat_policy(
    monitor: types.ModuleType,
    tmp_path: Path,
    attested: dict[str, Any],
    local: dict[str, Any],
    measurements: dict[str, int],
) -> None:
    job = {**rows()[0], **local}
    key = (job["heartbeat_bucket"], job["heartbeat_key"])
    FakeApi.objects = {key: (heartbeat_object("backups", **attested, **measurements), stamp(timedelta()))}
    marker = tmp_path / "backups/parity.marker"
    marker.parent.mkdir()
    marker.touch()
    args = (monitor.library(), "http://100.64.0.10:9020", str(tmp_path), [job])
    status_file = marker.with_name("status.json")
    for minutes, level in [(5, "ok"), (35, "warning"), (65, "critical")]:
        prior = int(datetime.now(UTC).timestamp()) - minutes * 60
        os.utime(marker, (prior, prior))
        assert monitor.probe(*args) == (2 if level == "critical" else 0)
        status = json.loads(status_file.read_text())
        assert status["level"] == level
        assert status["parity_ok"] is False
        reasons = "critical_reasons" if level == "critical" else "warning_reasons"
        assert status[reasons] == ["parity_policy_mismatch"]
        assert marker.stat().st_mtime == prior

    recovered = heartbeat_object(
        "backups",
        object_delta_tolerance=job["parity_object_delta_tolerance"],
        parity_tolerance_percent=job["parity_tolerance_percent"],
        parity_size_delta_tolerance_bytes=job["parity_size_delta_tolerance_bytes"],
    )
    FakeApi.objects[key] = (recovered, stamp(timedelta()))
    assert monitor.probe(*args) == 0
    status = json.loads(status_file.read_text())
    assert status["parity_ok"] is True
    assert status["level"] == "ok"
    assert marker.stat().st_mtime > prior


@pytest.mark.parametrize(
    ("missing", "changes", "reason"),
    [
        ("object_delta", {}, "parity_evidence_incomplete"),
        ("destination_size_bytes", {}, "parity_evidence_incomplete"),
        (None, {"queued_count": 1}, "replication_queue_nonzero"),
        (None, {"queued_bytes": 1}, "replication_queue_nonzero"),
        (None, {"object_delta": 201, "source_objects": 201}, "object_delta_exceeds_tolerance"),
        (
            None,
            {"destination_size_bytes": 10, "size_diff_bytes": 10, "size_diff_percent": 100},
            "size_delta_exceeds_tolerance",
        ),
        (None, {"destination_objects": 20}, "parity_evidence_conflicts"),
        (None, {"destination_size_bytes": 10}, "parity_evidence_conflicts"),
    ],
)
def test_probe_requires_evidence_to_refresh_parity(
    monitor: types.ModuleType, tmp_path: Path, missing: str | None, changes: dict[str, int], reason: str
) -> None:
    marker = tmp_path / "backups/parity.marker"
    marker.parent.mkdir()
    marker.touch()
    os.utime(marker, (100, 100))
    body = json.loads(heartbeat_object("backups", **changes))
    if missing:
        del body[missing]
    key = ("backups", "_replication-health/heartbeat.json")
    FakeApi.objects = {key: (json.dumps(body).encode(), stamp(timedelta()))}
    args = (monitor.library(), "http://100.64.0.10:9020", str(tmp_path), rows()[:1])
    assert monitor.probe(*args) == 2
    status_file = marker.with_name("status.json")
    status = json.loads(status_file.read_text())
    assert status["level"] == "critical"
    assert status["parity_ok"] is False
    assert reason in status["critical_reasons"]
    assert marker.stat().st_mtime == 100
    FakeApi.objects[key] = (heartbeat_object("backups"), stamp(timedelta()))
    assert monitor.probe(*args) == 0
    status = json.loads(status_file.read_text())
    assert status["level"] == "ok"
    assert status["parity_ok"] is True
    assert status["parity_breach_seconds"] == 0
    assert marker.stat().st_mtime > 100


def test_probe_and_status_recover_from_clock_skew(
    monitor: types.ModuleType, status: types.ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(datetime.now(UTC).timestamp())
    monkeypatch.setattr(monitor.time, "time", lambda: now)
    job = rows()[0]
    state = tmp_path / job["name"]
    markers = [state / "lag.marker", state / "parity.marker"]
    key = (job["heartbeat_bucket"], job["heartbeat_key"])

    def probe(offset: float, **fields: Any) -> int:
        modified = datetime.fromtimestamp(now + offset, UTC).isoformat()
        FakeApi.objects = {key: (heartbeat_object(job["bucket"], **fields), modified)}
        return int(monitor.probe(monitor.library(), "http://replica:9020", str(tmp_path), [job]))

    def summary() -> dict[str, Any]:
        return dict(status.job_summary(job, tmp_path, 960, now))

    assert probe(86400) == 2
    assert not any(path.exists() for path in markers)
    assert probe(-300) == 0
    confirmed = [path.stat().st_mtime for path in markers]
    for offset in (60.5, 86400):
        assert probe(offset) == 2
        report = json.loads((state / "status.json").read_text())
        assert report["critical_reasons"] == ["heartbeat_in_future"]
        assert report["parity_ok"] is False
        assert report["lag_seconds"] is None
        assert summary()["critical"]
        assert [path.stat().st_mtime for path in markers] == confirmed

    for offset in (60, 60.5, 86400):
        for path in markers:
            os.utime(path, (now + offset, now + offset))
        row = summary()
        for name in ("lag_marker", "parity_marker"):
            assert (name + "_in_future" in row["reasons"]) == (offset > 60)
            assert row[name + "_age_seconds"] == (None if offset > 60 else 0)

    assert probe(0, parity_ok=False, queued_count=1) == 2
    assert summary()["reasons"] == ["probe_critical", "parity_marker_in_future"]
    assert probe(60) == 0
    assert summary()["reasons"] == []
    assert summary()["lag_seconds"] == 0
    assert summary()["parity_ok"] is True
    assert [path.stat().st_mtime for path in markers] == [now, now]


def test_probe_binds_the_heartbeat_body_to_the_listed_version(
    monitor: types.ModuleType, status: types.ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(datetime.now(UTC).timestamp())
    monkeypatch.setattr(monitor.time, "time", lambda: now)
    job = rows()[0]
    state = tmp_path / job["name"]
    markers = [state / "lag.marker", state / "parity.marker"]
    key = (job["heartbeat_bucket"], job["heartbeat_key"])
    path = "/{}/{}".format(*key)

    def at(offset: float) -> tuple[bytes, str]:
        return heartbeat_object(job["bucket"]), datetime.fromtimestamp(now + offset, UTC).isoformat()

    def probe() -> dict[str, Any]:
        assert monitor.probe(monitor.library(), "http://replica:9020", str(tmp_path), [job]) == 2
        return dict(json.loads((state / "status.json").read_text()))

    # A far-future listing is judged before the body: a failing GET cannot
    # hide it behind a probe error that starts the parity grace.
    FakeApi.objects = {key: at(86400)}
    FakeApi.fault = lambda endpoint, method, p, query: "lost" if method == "GET" and p == path else None
    assert probe()["critical_reasons"] == ["heartbeat_in_future"]
    assert not any(marker.exists() for marker in markers)

    # A version replacing the listed one before the GET is not judged by its
    # predecessor's timestamp: a far-future one is reported as such, any
    # other one fails the run; neither touches a marker.
    for replacement, reason in ((86400, "heartbeat_in_future"), (-100, "probe_error")):
        FakeApi.objects = {key: at(-300)}

        def replace(endpoint: str, method: str, p: str, query: Any, offset: float = replacement) -> None:
            if method == "GET" and p == path:
                FakeApi.objects[key] = at(offset)

        FakeApi.fault = replace
        report = probe()
        assert report["critical_reasons"] == [reason]
        assert reason == "heartbeat_in_future" or "changed while it was read" in report["error"]
        assert not (state / "lag.marker").exists()
        assert (state / "parity.marker").exists() == (reason == "probe_error")


def test_probe_judges_the_heartbeat_at_the_time_it_was_listed(
    monitor: types.ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [float(int(datetime.now(UTC).timestamp()))]
    start = clock[0]
    monkeypatch.setattr(monitor.time, "time", lambda: clock[0])
    job = rows()[0]
    key = (job["heartbeat_bucket"], job["heartbeat_key"])
    FakeApi.objects = {key: (heartbeat_object(job["bucket"]), datetime.fromtimestamp(start + 75, UTC).isoformat())}

    def slow_list(endpoint: str, method: str, path: str, query: Any) -> None:
        if "list-type" in query:
            clock[0] += 30

    # Each listing takes 30 s: the heartbeat is 45 s and then 15 s ahead when
    # it is seen, within the tolerance, though 75 s ahead of the run's start.
    FakeApi.fault = slow_list
    assert monitor.probe(monitor.library(), "http://replica:9020", str(tmp_path), [job]) == 0
    report = json.loads((tmp_path / job["name"] / "status.json").read_text())
    assert report["critical_reasons"] == []
    assert report["lag_seconds"] == 0


def test_probe_tolerates_a_short_replication_queue(
    monitor: types.ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A backup burst (queue only, counts in tolerance) neither pages nor fails the unit."""
    FakeApi.objects = {
        ("backups", "_replication-health/heartbeat.json"): (
            heartbeat_object("backups", parity_ok=False, queued_count=195),
            stamp(timedelta(seconds=771)),
        ),
        ("backups", "_replication-health/jobs/obsidian.json"): (heartbeat_object("obsidian"), stamp(timedelta())),
    }
    # First run: no parity marker yet, so the grace starts now.
    assert monitor.probe(monitor.library(), "http://100.64.0.10:9020", str(tmp_path), rows()) == 0
    backups = json.loads((tmp_path / "backups/status.json").read_text())
    assert backups["level"] == "ok"
    assert backups["critical_reasons"] == []
    assert backups["warning_reasons"] == ["replication_queue_nonzero"]
    assert backups["parity_breach_seconds"] == 0
    assert "job=backups level=ok" in capsys.readouterr().err
    assert (tmp_path / "backups/parity.marker").exists()


@pytest.mark.parametrize(
    ("breach_minutes", "lag_hours", "level", "reasons", "warnings"),
    [
        (0, 0, "ok", [], ["replication_queue_nonzero"]),
        (29, 0, "ok", [], ["replication_queue_nonzero"]),
        (30, 0, "warning", [], ["replication_queue_nonzero"]),
        (59, 0, "warning", [], ["replication_queue_nonzero"]),
        (60, 0, "critical", ["replication_queue_nonzero"], []),
        (10, 7, "critical", ["lag_exceeds_critical_threshold"], ["replication_queue_nonzero"]),
    ],
)  # fmt: skip
def test_queue_only_breach_escalates_with_its_duration(
    monitor: types.ModuleType,
    breach_minutes: int,
    lag_hours: float,
    level: str,
    reasons: list[str],
    warnings: list[str],
) -> None:
    payload = {**json.loads(heartbeat_object("backups")), "parity_ok": False, "queued_count": 195}
    result = monitor.evaluate(rows()[0], payload, int(lag_hours * 3600), breach_minutes * 60)
    assert result == (level, reasons, warnings, False)


def test_a_queue_gets_no_grace_without_its_parity_fields(monitor: types.ModuleType, tmp_path: Path) -> None:
    body = {"bucket": "backups", "parity_ok": False, "queued_count": 5}
    FakeApi.objects = {
        ("backups", "_replication-health/heartbeat.json"): (json.dumps(body).encode(), stamp(timedelta())),
        ("backups", "_replication-health/jobs/obsidian.json"): (heartbeat_object("obsidian"), stamp(timedelta())),
    }
    assert monitor.probe(monitor.library(), "http://100.64.0.10:9020", str(tmp_path), rows()) == 2
    backups = json.loads((tmp_path / "backups/status.json").read_text())
    assert backups["level"] == "critical"
    assert backups["critical_reasons"] == ["parity_evidence_incomplete"]


@pytest.mark.parametrize("parity_ok", [None, "false", 0])
def test_a_delta_gets_no_grace_without_a_boolean_parity_ok(
    monitor: types.ModuleType, tmp_path: Path, parity_ok: Any
) -> None:
    body = {**json.loads(heartbeat_object("backups")), "size_diff_bytes": 1204861190, "size_diff_percent": 0.49}
    if parity_ok is None:
        body.pop("parity_ok")
    else:
        body["parity_ok"] = parity_ok
    FakeApi.objects = {
        ("backups", "_replication-health/heartbeat.json"): (json.dumps(body).encode(), stamp(timedelta())),
        ("backups", "_replication-health/jobs/obsidian.json"): (heartbeat_object("obsidian"), stamp(timedelta())),
    }
    assert monitor.probe(monitor.library(), "http://100.64.0.10:9020", str(tmp_path), rows()) == 2
    backups = json.loads((tmp_path / "backups/status.json").read_text())
    assert backups["level"] == "critical"
    assert backups["critical_reasons"] == ["parity_evidence_incomplete"]


def test_queue_grace_ends_exactly_at_a_fractional_parity_threshold(monitor: types.ModuleType) -> None:
    job = {**rows()[0], "parity_critical_hours": 1.0001}
    payload = {**json.loads(heartbeat_object("backups")), "parity_ok": False, "queued_count": 1}
    assert monitor.evaluate(job, payload, 0, 3600)[0] == "warning"
    assert monitor.evaluate(job, payload, 0, 3601)[0] == "critical"


def test_a_queue_with_missing_objects_lists_every_cause(monitor: types.ModuleType) -> None:
    payload = {**json.loads(heartbeat_object("backups")), "parity_ok": False, "queued_count": 3, "object_delta": 300}
    causes = ["replication_queue_nonzero", "object_delta_exceeds_tolerance"]
    assert monitor.evaluate(rows()[0], payload, 0, 0)[:3] == ("ok", [], causes)
    assert monitor.evaluate(rows()[0], payload, 0, 3600)[:3] == ("critical", causes, [])


@pytest.mark.parametrize(
    ("breach_minutes", "level", "reasons", "warnings"),
    [
        (15, "ok", [], ["size_delta_exceeds_tolerance"]),
        (30, "warning", [], ["size_delta_exceeds_tolerance"]),
        (60, "critical", ["size_delta_exceeds_tolerance"], []),
    ],
)  # fmt: skip
def test_a_delta_during_a_backup_burst_escalates_with_its_duration(
    monitor: types.ModuleType, breach_minutes: int, level: str, reasons: list[str], warnings: list[str]
) -> None:
    """2026-11-25/26: one heartbeat listed the source mid-upload (1.2 GB over a 1 GiB tolerance, empty queue)."""
    payload = {**json.loads(heartbeat_object("backups")), "parity_ok": False, "object_delta": 9,
               "size_diff_bytes": 1204861190, "size_diff_percent": 0.4926,
               "parity_size_delta_tolerance_bytes": 1073741824}  # fmt: skip
    job = {**rows()[0], "parity_size_delta_tolerance_bytes": 1073741824}
    assert monitor.evaluate(job, payload, 852, breach_minutes * 60)[:3] == (level, reasons, warnings)


def test_probe_records_a_missing_or_foreign_heartbeat(monitor: types.ModuleType, tmp_path: Path) -> None:
    FakeApi.objects = {
        ("backups", "_replication-health/heartbeat.json"): (heartbeat_object("other"), stamp(timedelta())),
    }
    assert monitor.probe(monitor.library(), "http://100.64.0.10:9020", str(tmp_path), rows()) == 2
    backups = json.loads((tmp_path / "backups/status.json").read_text())
    obsidian = json.loads((tmp_path / "obsidian/status.json").read_text())
    assert backups["error"] == "replica GET backups: heartbeat object describes another bucket"
    assert obsidian["error"] == "replica list backups: heartbeat object is absent on the replica"
    assert backups["critical_reasons"] == ["probe_error"]
    assert not (tmp_path / "backups/lag.marker").exists()


@pytest.mark.parametrize(
    ("values", "lag_hours", "level", "reasons"),
    [
        ({}, 1, "ok", []),
        ({}, 3, "warning", []),
        ({}, 7, "critical", ["lag_exceeds_critical_threshold"]),
        ({"parity_ok": False, "object_delta": 300}, 0, "critical", ["object_delta_exceeds_tolerance"]),
        ({"parity_ok": False, "size_diff_percent": 5.0}, 0, "critical", ["size_delta_exceeds_tolerance"]),
        ({"parity_ok": False, "size_diff_percent": 5.0, "size_diff_bytes": 10, "parity_size_delta_tolerance_bytes": 20},
         0, "critical", ["parity_not_ok"]),
    ],
)  # fmt: skip
def test_evaluation_matches_the_minio_probe(
    monitor: types.ModuleType, values: dict[str, Any], lag_hours: float, level: str, reasons: list[str]
) -> None:
    payload = {**json.loads(heartbeat_object("backups")), **values}
    # Past the parity grace (parity_critical_hours) the levels are the MinIO probe's.
    assert monitor.evaluate(rows()[0], payload, int(lag_hours * 3600), 3600)[:3] == (level, reasons, [])


# -- the replica's status endpoint and the retired role's units ---------------------------------------------------

RETIRE_PROBE = 'do [ ! -e "$p" ] || echo "$p"; done'
STATUS = REPLICA.model_copy(update={"monitor": RustfsReplicationMonitor(role="replica", jobs=JOBS, status_port=9021)})


def status_facts(cfg: RustfsConfig) -> dict[str, Any]:
    monitor = cfg.monitor
    assert monitor is not None
    return {
        **monitor_facts(cfg, REPLICA_CREDS),
        **fakehost.file(monitor.status_script_path, (FILES / "replication_status.py").read_text(), mode="-rwxr-xr-x"),
        **fakehost.file(
            "/etc/systemd/system/rustfs-replication-status.service",
            render("rustfs-replication-status.service.j2", cfg),
        ),
        **fakehost.service("rustfs-replication-status.service"),
    }


def test_converged_status_endpoint_has_zero_managed_operations() -> None:
    run = execute(STATUS, {RETIRE_PROBE: [], **status_facts(STATUS)}, REPLICA_CREDS)
    assert run.succeeded, run.error
    assert run.mutating_changed_ops == []
    # Its port is checked before any change, right after the RustFS API port.
    commands = run.executed_commands
    status_check = next(i for i, command in enumerate(commands) if "sport = :9021" in command)
    api_check = next(i for i, command in enumerate(commands) if "sport = :9020" in command)
    assert status_check == api_check + 1
    assert "0::/system.slice/rustfs-replication-status.service" in commands[status_check]


def test_fresh_status_endpoint_is_installed_enabled_and_started() -> None:
    run = execute(STATUS, {RETIRE_PROBE: [], **monitor_facts(STATUS, REPLICA_CREDS)}, REPLICA_CREDS)
    assert run.succeeded, run.error
    names = [name.removeprefix(PREFIX) for name in run.mutating_changed_ops]
    for expected in (
        "Install /usr/local/bin/rustfs-replication-status",
        "Install systemd unit rustfs-replication-status.service",
        "Enable rustfs-replication-status.service",
        "Start rustfs-replication-status.service",
    ):
        assert expected in names
    assert not any("Remove retired" in name for name in names)


@pytest.mark.parametrize(
    ("cfg", "facts_", "retired"),
    [
        (
            STATUS,
            lambda: status_facts(STATUS),
            ["rustfs-replication-heartbeat.timer", "rustfs-replication-heartbeat.service"],
        ),
        (
            REPLICA,
            lambda: monitor_facts(REPLICA, REPLICA_CREDS),
            [
                "rustfs-replication-heartbeat.timer",
                "rustfs-replication-heartbeat.service",
                "rustfs-replication-status.service",
            ],
        ),
        (
            SOURCE,
            lambda: monitor_facts(SOURCE, SOURCE_CREDS),
            [
                "rustfs-replication-lag-check.timer",
                "rustfs-replication-lag-check.service",
                "rustfs-replication-status.service",
            ],
        ),
    ],
)
def test_the_other_roles_units_are_removed_when_present(cfg: RustfsConfig, facts_: Any, retired: list[str]) -> None:
    creds = SOURCE_CREDS if cfg is SOURCE else REPLICA_CREDS
    paths = [f"/etc/systemd/system/{unit}" for unit in retired]
    run = execute(cfg, {RETIRE_PROBE: paths[:1], **facts_()}, creds)
    assert run.succeeded, run.error
    assert [name.removeprefix(PREFIX) for name in run.mutating_changed_ops] == ["Remove retired RustFS monitor units"]
    probe_command = next(command for command in run.fact_commands if RETIRE_PROBE in command)
    assert all(path in probe_command for path in paths)
    removal = " ".join(run.executed_commands)
    # Every unit is stopped and disabled on its own (also when only one file exists).
    for unit in retired:
        assert f"systemctl stop {unit} " in removal
        assert f"systemctl disable {unit} " in removal
    assert "disable --now" not in removal
    assert f"rm -f {' '.join(paths)}" in removal
    assert "systemctl daemon-reload" in removal
    # Only unit files: the state root, the scripts and the environment stay.
    assert "/var/lib/rustfs-replication-monitor" not in removal
    assert cfg.monitor is not None
    assert cfg.monitor.unit not in removal


def test_probe_with_status_endpoint_reports_critical_without_failing_the_unit() -> None:
    """The endpoint carries the level, so the probe exits 0 with a critical job."""
    unit = render("rustfs-replication-monitor.service.j2", STATUS)
    assert "\nEnvironment=RUSTFS_MONITOR_CRITICAL_EXIT=0\n" in unit
    # Readiness and interpreter failures keep failing the unit.
    assert "SuccessExitStatus" not in unit


def test_critical_exit_follows_the_unit_setting(
    monitor: types.ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    FakeApi.objects = {
        ("backups", "_replication-health/heartbeat.json"): (
            heartbeat_object("backups"),
            stamp(timedelta(hours=7)),
        ),
        ("backups", "_replication-health/jobs/obsidian.json"): (heartbeat_object("obsidian"), stamp(timedelta())),
    }
    monkeypatch.setenv("RUSTFS_MONITOR_CRITICAL_EXIT", "0")
    assert monitor.probe(monitor.library(), "http://100.64.0.10:9020", str(tmp_path), rows()) == 0
    assert json.loads((tmp_path / "backups/status.json").read_text())["level"] == "critical"
    monkeypatch.setenv("RUSTFS_MONITOR_CRITICAL_EXIT", "1")
    with pytest.raises(SystemExit, match="must be 0 or 2"):
        monitor.probe(monitor.library(), "http://100.64.0.10:9020", str(tmp_path), rows())


def test_status_unit_is_loopback_only_and_read_only() -> None:
    unit = render("rustfs-replication-status.service.j2", STATUS)
    assert (
        "ExecStart=/usr/bin/python3 -I -B /usr/local/bin/rustfs-replication-status 127.0.0.1 9021 "
        "/var/lib/rustfs-replication-monitor /etc/rustfs-replication-monitor.json 960\n"
    ) in unit
    for line in (
        "DynamicUser=yes",
        "ProtectSystem=strict",
        "ReadOnlyPaths=/var/lib/rustfs-replication-monitor",
        "IPAddressDeny=any",
        "IPAddressAllow=localhost",
        "CapabilityBoundingSet=",
    ):
        assert line + "\n" in unit
    assert "EnvironmentFile" not in unit


@pytest.mark.parametrize(
    "change",
    [
        {"role": "source", "replica_endpoint": "http://replica.example:9020", "status_port": 9021},
    ],
)
def test_status_endpoint_belongs_to_the_replica(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="replica role"):
        RustfsReplicationMonitor(jobs=JOBS, **change)


@pytest.mark.parametrize("port", [9020, 9001, 9002])
def test_status_port_must_not_collide(port: int) -> None:
    with pytest.raises(ValidationError, match="status port"):
        REPLICA.model_validate(
            {
                **REPLICA.model_dump(),
                "monitor": RustfsReplicationMonitor(role="replica", jobs=JOBS, status_port=port).model_dump(),
            }
        )


def test_traefik_route_can_point_at_a_remote_primary() -> None:
    remote = RustfsConfig(
        expose_via_traefik=True, traefik_api_host="objects.example.test", traefik_upstream="100.64.0.20:9020"
    )
    route = render("traefik-rustfs.yml.j2", remote)
    assert '- url: "http://100.64.0.20:9020"' in route
    assert "127.0.0.1" not in route
    local = render("traefik-rustfs.yml.j2", remote.model_copy(update={"traefik_upstream": None}))
    assert '- url: "http://127.0.0.1:9020"' in local
    with pytest.raises(ValidationError, match="expose_via_traefik"):
        RustfsConfig(traefik_upstream="100.64.0.20:9020")


PEER_ROUTE: dict[str, Any] = {
    "expose_via_traefik": True,
    "traefik_api_host": "objects.example.test",
    "traefik_upstream": "100.64.0.20:9020",
    "bind_host": "100.64.0.10",
}


def test_peer_route_reaches_this_server_for_its_clients_only() -> None:
    plain = RustfsConfig(**PEER_ROUTE)
    cfg = RustfsConfig(
        **PEER_ROUTE, traefik_peer_host="replica.example.test", traefik_peer_clients=("192.0.2.7", "192.0.2.8")
    )
    before, after = (yaml.safe_load(render("traefik-rustfs.yml.j2", item))["http"] for item in (plain, cfg))
    router = after["routers"].pop("rustfs-peer")
    assert router == {
        "rule": "Host(`replica.example.test`) && (ClientIP(`192.0.2.7`) || ClientIP(`192.0.2.8`))",
        "entryPoints": ["web-secure"],
        "middlewares": ["rustfs-api-headers"],
        "service": "rustfs-peer",
        "tls": {},
    }
    backend = after["services"].pop("rustfs-peer")
    assert backend == {"loadBalancer": {"servers": [{"url": "http://100.64.0.10:9020"}]}}
    assert after == before  # the clients' route is unchanged


@pytest.mark.parametrize(
    "change",
    [
        {"traefik_peer_host": "replica.example.test"},
        {"traefik_peer_clients": ("192.0.2.7",)},
        {"traefik_peer_host": "replica.example.test", "traefik_peer_clients": ("192.0.2.0/24",)},
        {"traefik_peer_host": "replica.example.test", "traefik_peer_clients": ("0.0.0.0",)},
        {"traefik_peer_host": "replica.example.test", "traefik_peer_clients": ("255.255.255.255",)},
        {"traefik_peer_host": "replica.example.test", "traefik_peer_clients": ("fe80::1%eth0",)},
        {"traefik_peer_host": "replica.example.test", "traefik_peer_clients": ("192.0.2.7", "192.0.2.7")},
        {"traefik_peer_host": "Objects.example.test", "traefik_peer_clients": ("192.0.2.7",)},
        {
            "traefik_peer_host": "replica.example.test",
            "traefik_peer_clients": ("192.0.2.7",),
            "expose_via_traefik": False,
            "traefik_upstream": None,
        },
    ],
)
def test_incoherent_peer_route_refused(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        RustfsConfig(**{**PEER_ROUTE, **change})


@pytest.fixture
def status() -> types.ModuleType:
    module = types.ModuleType("replication_status")
    exec(compile((FILES / "replication_status.py").read_text(), "replication_status", "exec"), module.__dict__)
    return module


def write_state(
    root: Path, name: str, *, level: str = "ok", age: float = 60, lag: float = 300, parity: float = 60
) -> None:
    import os
    import time

    state = root / name
    state.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for file, value, seconds in (
        ("status.json", json.dumps({"level": level, "lag_seconds": int(lag), "parity_ok": True}), age),
        ("lag.marker", "", lag),
        ("parity.marker", "", parity),
    ):
        (state / file).write_text(value)
        os.utime(state / file, (now - seconds, now - seconds))


def status_jobs(tmp_path: Path) -> Path:
    path = tmp_path / "jobs.json"
    path.write_text(monitor_jobs(STATUS))
    return path


@pytest.mark.parametrize("kind", ["file", "directory"])
def test_status_read_closes_its_descriptor_exactly_once(status: types.ModuleType, tmp_path: Path, kind: str) -> None:
    import os
    import time

    path = tmp_path / "status.json"
    if kind == "file":
        path.write_text(json.dumps({"level": "ok"}))
    else:
        path.mkdir()
    closed: list[int] = []

    class CloseReportsAnError:
        """``os`` whose close releases the descriptor and then fails, as Linux close(2) may."""

        def __getattr__(self, name: str) -> Any:
            return getattr(os, name)

        def close(self, fd: int) -> None:
            closed.append(fd)
            os.close(fd)
            raise OSError("close failed after releasing the descriptor")

    status.__dict__["os"] = CloseReportsAnError()
    value, _age, problem = status.read_status(path, time.time())
    # A retried close could hit a descriptor another request opened meanwhile.
    assert len(closed) == 1
    assert (value, problem) == (None, "status_unreadable")


def test_status_summary_is_ok_while_every_job_is_fresh(status: types.ModuleType, tmp_path: Path) -> None:
    for job in JOBS:
        write_state(tmp_path / "state", job.name)
    result = status.summary(str(tmp_path / "state"), str(status_jobs(tmp_path)), 960)
    assert result["ok"] is True
    assert result["warning"] is False
    assert result["critical_jobs"] == []
    assert result["job_count"] == 2
    backups = result["jobs"]["backups"]
    assert backups["level"] == "ok"
    assert backups["reasons"] == []
    assert 50 <= backups["status_age_seconds"] <= 70
    assert 290 <= backups["lag_marker_age_seconds"] <= 310


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        ({"level": "critical"}, "probe_critical"),
        ({"age": 2000}, "status_stale"),
        ({"lag": 7 * 3600}, "lag_marker_stale"),
        ({"parity": 2 * 3600}, "parity_marker_stale"),
        ({"level": "bogus"}, "status_unreadable"),
    ],
)
def test_status_summary_pages_on_the_replicas_verdict(
    status: types.ModuleType, tmp_path: Path, state: dict[str, Any], reason: str
) -> None:
    write_state(tmp_path / "state", "backups", **state)
    write_state(tmp_path / "state", "obsidian")
    result = status.summary(str(tmp_path / "state"), str(status_jobs(tmp_path)), 960)
    assert result["ok"] is False
    assert result["warning"] is True
    assert result["critical_jobs"] == ["backups"]
    assert reason in result["jobs"]["backups"]["reasons"]
    assert result["jobs"]["obsidian"]["critical"] is False


def test_status_summary_counts_a_missing_job_and_a_lag_warning(status: types.ModuleType, tmp_path: Path) -> None:
    write_state(tmp_path / "state", "backups", lag=3 * 3600)
    result = status.summary(str(tmp_path / "state"), str(status_jobs(tmp_path)), 960)
    assert result["critical_jobs"] == ["obsidian"]
    assert result["jobs"]["obsidian"]["reasons"][:1] == ["status_missing"]
    assert result["jobs"]["backups"]["critical"] is False
    assert result["jobs"]["backups"]["warning"] is True


def test_status_endpoint_serves_only_its_path(status: types.ModuleType, tmp_path: Path) -> None:
    import threading
    import urllib.error
    import urllib.request

    for job in JOBS:
        write_state(tmp_path / "state", job.name)
    server = status.BoundedThreadingTCPServer(("127.0.0.1", 0), status.Handler)
    server.settings = (str(tmp_path / "state"), str(status_jobs(tmp_path)), 960)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/.well-known/rustfs-replication", timeout=5) as response:
            assert response.status == 200
            assert json.loads(response.read())["ok"] is True
        with pytest.raises(urllib.error.HTTPError) as missing:
            urllib.request.urlopen(base + "/", timeout=5)
        assert missing.value.code == 404
        server.settings = (str(tmp_path / "state"), str(tmp_path / "absent.json"), 960)
        with pytest.raises(urllib.error.HTTPError) as broken:
            urllib.request.urlopen(base + "/.well-known/rustfs-replication", timeout=5)
        assert broken.value.code == 500
    finally:
        server.shutdown()
        server.server_close()
