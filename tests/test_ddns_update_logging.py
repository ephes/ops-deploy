"""ddns_update.py log volume: a run that changes nothing logs one line."""

from __future__ import annotations

import importlib.util
import ipaddress
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "src/ops_deploy/services/dns/files/ddns_update.py"
_spec = importlib.util.spec_from_file_location("ddns_update_logging_under_test", SCRIPT)
assert _spec is not None
assert _spec.loader is not None
ddns: Any = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ddns)

ZONE = "xn--wersdrfer-47a.de"
BASE = f"https://api.gandi.net/v5/livedns/domains/{ZONE}/records"
NEW4, NEW6 = "2.243.94.187", "2a02:3100:41eb:df00:6afe:f7ff:fe0c:fc3"
OLD4, OLD6 = "80.171.217.153", "2a02:3100:3f53:1500:6afe:f7ff:fe0c:fc3"


class FakeGandi:
    def __init__(self, records: dict[tuple[str, str], list[str]]) -> None:
        self.records = dict(records)
        self.writes: list[tuple[str, str]] = []

    def __call__(self, method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
        if url == "https://ipv4.icanhazip.com":
            return 200, f"{NEW4}\n".encode()
        if url == "https://ipv6.icanhazip.com":
            return 200, f"{NEW6}\n".encode()
        name, rtype = url[len(BASE) + 1 :].rsplit("/", 1)
        if method == "GET":
            if (name, rtype) not in self.records:
                return 404, b"{}"
            values = self.records[(name, rtype)]
            if rtype == "AAAA":
                values = [ipaddress.ip_address(v).exploded.upper() for v in values]
            return 200, json.dumps({"rrset_values": values}).encode()
        self.writes.append((name, rtype))
        assert body is not None
        self.records[(name, rtype)] = json.loads(body)["rrset_values"]
        return 201, b"{}"


def public(v4: str, v6: str) -> dict[tuple[str, str], list[str]]:
    return {(f"{n}.{ZONE}", t): [v] for n in ("home", "*.home") for t, v in (("A", v4), ("AAAA", v6))}


def run(records: dict[tuple[str, str], list[str]], seen: dict[tuple[str, str], list[str]]) -> tuple[int, list[str]]:
    def resolve(name: str, rtype: str, server: str | None) -> list[str] | None:
        return ["ns-a.example.", "ns-b.example."] if rtype == "NS" else seen.get((name, rtype))

    config = {"provider": "gandi", "zone": "wersdörfer.de", "names": ["home", "*.home"], "ttl": 60,
              "gandi": {"auth_scheme": "apikey"}}  # fmt: skip
    lines: list[str] = []
    code, _status = ddns.run(config, {"GANDI_API_TOKEN": "t"}, http=FakeGandi(records), resolve=resolve,
                             log=lines.append, now=lambda: 1_000_000)  # fmt: skip
    return code, lines


def current() -> dict[tuple[str, str], list[str]]:
    return {(n, t): [v] for n in ("home", "*.home") for t, v in (("A", NEW4), ("AAAA", NEW6))}


def test_a_run_without_changes_logs_only_its_result() -> None:
    code, lines = run(current(), public(NEW4, NEW6))

    assert code == 0
    assert lines == [f"DDNS result: run_ok=True updated=0 public_ok=4/4 errors=0 wan={NEW4},{NEW6}"]


def test_an_update_logs_every_detail_line_in_order() -> None:
    records = current()
    records[("home", "A")] = [OLD4]
    code, lines = run(records, public(NEW4, NEW6))

    assert code == 0
    assert lines[0].startswith("DDNS run: provider=gandi")
    assert lines[1:3] == [f"WAN IPv4: {NEW4}", f"WAN IPv6: {NEW6}"]
    # Detail lines after the first line that matters are logged as they come.
    assert lines[3:7] == [
        f"updated A home.{ZONE}: ['{OLD4}'] -> {NEW4}",
        f"unchanged AAAA home.{ZONE} = {NEW6}",
        f"unchanged A *.home.{ZONE} = {NEW4}",
        f"unchanged AAAA *.home.{ZONE} = {NEW6}",
    ]
    assert lines[7].startswith("DDNS result: run_ok=True updated=1 public_ok=4/4")
    assert len(lines) == 8


def test_a_public_mismatch_logs_the_details_before_it() -> None:
    code, lines = run(current(), public(OLD4, NEW6))

    assert code == 0
    assert lines[0].startswith("DDNS run: ")
    assert f"unchanged A home.{ZONE} = {NEW4}" in lines
    assert any(line.startswith(f"public A home.{ZONE} = [['{OLD4}']") for line in lines)
    assert lines[-1].startswith("DDNS result: run_ok=True updated=0 public_ok=2/4")


def test_main_writes_the_held_lines_before_its_own_error(tmp_path: Path, monkeypatch: Any, capsys: Any) -> None:
    def resolve(name: str, rtype: str, server: str | None) -> list[str] | None:
        return ["ns-a.example."] if rtype == "NS" else public(NEW4, NEW6).get((name, rtype))

    real_run = ddns.run

    def fake_run(config: Any, env: Any, http: Any, resolve: Any, log: Any) -> Any:
        return real_run(config, env, FakeGandi(current()), fake_resolve, log)

    fake_resolve = resolve
    monkeypatch.setattr(ddns, "run", fake_run)
    monkeypatch.setenv("GANDI_API_TOKEN", "t")
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"provider": "gandi", "zone": "wersdörfer.de", "names": ["home", "*.home"],
                                  "gandi": {"auth_scheme": "apikey"},
                                  "status_path": str(tmp_path / "missing" / "status.json")}))  # fmt: skip

    assert ddns.main(["--config", str(config)]) == 1
    lines = [line.split("] ", 1)[1] for line in capsys.readouterr().out.splitlines()]
    assert lines[0].startswith("DDNS result: run_ok=True updated=0 public_ok=4/4")
    assert lines[1].startswith("DDNS run: provider=gandi")
    assert f"unchanged AAAA *.home.{ZONE} = {NEW6}" in lines
    assert lines[-1].startswith("ERROR: cannot write status file:")


def test_main_exits_0_after_a_failed_run_that_wrote_its_status(tmp_path: Path, monkeypatch: Any) -> None:
    # The status endpoint reports the failure to Nyxmon; a failed unit would page a second time.
    def fake_run(config: Any, env: Any, http: Any, resolve: Any, log: Any) -> Any:
        return 1, {"summary": {"run_ok": False, "consecutive_failures": 1}}

    monkeypatch.setattr(ddns, "run", fake_run)
    status = tmp_path / "status.json"
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"provider": "gandi", "zone": "wersdörfer.de", "names": ["home"],
                                  "status_path": str(status)}))  # fmt: skip

    assert ddns.main(["--config", str(config)]) == 0
    assert json.loads(status.read_text())["summary"]["consecutive_failures"] == 1


@pytest.mark.parametrize(
    ("initial", "second_ns", "action"),
    [
        (NEW6, NEW6, "unchanged"),
        (OLD6, NEW6, "updated"),
        (NEW6, OLD6, "unchanged"),
    ],
)
def test_ipv6_provider_and_delegated_nameservers(initial: str, second_ns: str, action: str) -> None:
    provider = FakeGandi({("home", "AAAA"): [initial]})
    config = {"zone": ZONE, "names": ["home"], "ipv4": False}

    def resolve(name: str, rtype: str, server: str | None) -> list[str]:
        assert name == f"home.{ZONE}"
        if rtype == "NS":
            assert server is None
            return ["ns-a", "ns-b"]
        return [ipaddress.IPv6Address(NEW6 if server == "ns-a" else second_ns).exploded.upper()]

    code, status = ddns.run(config, {"GANDI_API_TOKEN": "t"}, http=provider, resolve=resolve)
    record = status["records"]["home_AAAA"]
    assert code == 0
    assert record["action"] == action
    assert record["provider_values"] == [ipaddress.IPv6Address(NEW6).exploded.upper()]
    assert provider.writes == ([("home", "AAAA")] if initial != NEW6 else [])
    assert record["public_ok"] == (second_ns == NEW6)


@pytest.mark.parametrize(
    ("child_ns", "configured", "expected_ns", "discovery"),
    [
        ([], [], ["parent-ns"], [f"home.{ZONE}", ZONE]),
        (["child-ns"], [], ["child-ns"], [f"home.{ZONE}"]),
        (None, [], [], [f"home.{ZONE}"]),
        (None, ["explicit-ns"], ["explicit-ns"], []),
    ],
    ids=["before-delegation", "after-delegation", "child-timeout", "explicit"],
)
def test_public_nameserver_selection(
    child_ns: list[str] | None, configured: list[str], expected_ns: list[str], discovery: list[str]
) -> None:
    owner = f"home.{ZONE}"
    lookups: list[str] = []
    queries: list[str] = []

    def resolve(name: str, rtype: str, server: str | None) -> list[str] | None:
        if rtype == "NS":
            assert server is None
            lookups.append(name)
            return child_ns if name == owner else ["parent-ns"]
        assert name == owner
        assert rtype == "A"
        assert server is not None
        queries.append(server)
        return [NEW4]

    config = {"zone": ZONE, "names": ["home"], "ipv6": False, "verify_nameservers": configured}
    provider = FakeGandi({("home", "A"): [OLD4]})
    code, status = ddns.run(config, {"GANDI_API_TOKEN": "t"}, http=provider, resolve=resolve)
    record = status["records"]["home_A"]
    assert provider.writes == [("home", "A")]
    assert record["providers"]["gandi"] == {"values": [NEW4], "action": "updated"}
    assert code == 0
    assert status["summary"]["run_ok"]
    assert status["summary"]["consecutive_failures"] == 0
    assert record["public_ok"] == status["summary"]["public_ok"] == bool(expected_ns)
    assert record["public_values"] == ([NEW4] if expected_ns else None)
    assert lookups == discovery
    assert queries == status["nameservers"] == expected_ns


@pytest.mark.parametrize("answer", [[], None, [NEW4]])
def test_empty_static_aaaa_requires_an_empty_authoritative_answer(answer: list[str] | None) -> None:
    config = {"zone": ZONE, "static_records": [{"name": "home", "a": [NEW4], "aaaa": []}],
              "verify_nameservers": ["ns-a"], "ipv4": False, "ipv6": False}  # fmt: skip
    provider = FakeGandi({("home", "A"): [NEW4]})
    code, status = ddns.run(
        config,
        {"GANDI_API_TOKEN": "t"},
        http=provider,
        resolve=lambda name, rtype, server: [NEW4] if rtype == "A" else answer,
    )
    record = status["records"]["home_AAAA"]
    assert code == 0
    assert record["public_ok"] == (answer == [])
    assert record["public_values"] == answer
    assert provider.writes == []


def test_wrong_family_from_provider_fails_before_write() -> None:
    config = {"zone": ZONE, "names": ["home"], "ipv4": False, "verify_nameservers": ["ns-a"]}
    provider = FakeGandi({("home", "AAAA"): [NEW4]})
    code, status = ddns.run(config, {"GANDI_API_TOKEN": "t"}, http=provider, resolve=lambda name, rtype, server: [NEW6])
    assert code == 1
    assert status["records"]["home_AAAA"]["action"] == "failed"
    assert provider.writes == []


def test_dig_distinguishes_empty_wrong_family_and_ns_answers() -> None:
    header = ";; ->>HEADER<<- opcode: QUERY, status: NOERROR\n;; flags: qr aa;"
    assert ddns.parse_dig(header, "AAAA", True) == []
    with pytest.raises(ddns.DdnsError, match="received A in AAAA answer"):
        ddns.parse_dig(f"{header}\nhome.example. 60 IN A {NEW4}", "AAAA", True)
    assert ddns.parse_dig(f"{header}\nhome.example. 60 IN NS ns.example.", "NS", True) == ["ns.example"]
    nxdomain = header.replace("NOERROR", "NXDOMAIN")
    assert ddns.parse_dig(nxdomain, "AAAA", True) == []
    with pytest.raises(ddns.DdnsError, match="received A in AAAA answer"):
        ddns.parse_dig(f"{nxdomain}\nhome.example. 60 IN A {NEW4}", "AAAA", True)


@pytest.mark.parametrize(
    ("since", "count", "success", "expected_since", "expected_count", "expected_success"),
    [
        (20_000, 3, 900, 1000, 4, 900),
        ("broken", 3, 900, 1000, 4, 900),
        (500, "broken", 900, 500, 1, 900),
        (500, sys.maxsize + 1, 900, 500, 1, 900),
        (500, sys.maxsize - 1, 900, 500, sys.maxsize, 900),
        (500, sys.maxsize, 900, 500, sys.maxsize, 900),
        (500, 3, 20_000, 500, 4, None),
        (0, 3, 0, 0, 4, 0),
        (True, False, True, 1000, 1, None),
        (-1, -3, -1, 1000, 1, None),
        (0.5, 1.5, "900", 1000, 1, None),
    ],
)
def test_status_history_across_mismatch_and_recovery(
    tmp_path: Path,
    since: object,
    count: object,
    success: object,
    expected_since: int,
    expected_count: int,
    expected_success: int | None,
) -> None:
    path = tmp_path / "status.json"
    previous = {"public_mismatch_since_epoch": since, "consecutive_failures": count, "last_success_epoch": success}
    path.write_text(json.dumps({"summary": previous}))
    config = {"zone": ZONE, "names": ["home"], "ipv4": False, "verify_nameservers": ["ns-a"], "status_path": str(path)}

    def cycle(now: int, provider_ip: str, public_ip: str) -> dict[str, Any]:
        _, status = ddns.run(
            config,
            {"GANDI_API_TOKEN": "t"},
            http=FakeGandi({("home", "AAAA"): [provider_ip]}),
            resolve=lambda *_: [public_ip],
            now=lambda: now,
        )
        ddns.write_status(str(path), status)
        summary: dict[str, Any] = json.loads(path.read_text())["summary"]
        return summary

    # A wrong-family provider record fails the run while the public record is stale.
    first = cycle(1000, NEW4, OLD6)
    assert first["finished_at_epoch"] == 1000
    assert first["public_mismatch_since_epoch"] == expected_since
    assert first["public_mismatch_seconds"] == 1000 - expected_since
    assert first["consecutive_failures"] == expected_count
    assert first["last_success_epoch"] == expected_success

    for elapsed in (3599, 3600):
        ongoing = cycle(expected_since + elapsed, NEW6, OLD6)
        assert ongoing["public_ok"] is False
        assert ongoing["public_mismatch_since_epoch"] == expected_since
        assert ongoing["public_mismatch_seconds"] == elapsed
        assert ongoing["consecutive_failures"] == 0

    recovered = cycle(5000, NEW6, NEW6)
    assert recovered["public_ok"] is True
    assert recovered["public_mismatch_since_epoch"] is None
    assert recovered["public_mismatch_seconds"] == 0
    assert recovered["last_success_epoch"] == 5000


def test_local_name_mismatch_is_timed_and_never_fails_the_run(tmp_path: Path) -> None:
    path = tmp_path / "status.json"
    config = {"zone": ZONE, "names": ["home"], "ipv6": False, "verify_nameservers": ["ns-a"], "status_path": str(path),
              "local_name": {"name": "box.local", "ipv4": "192.0.2.1"}}  # fmt: skip

    def cycle(now: int, answer: list[str]) -> tuple[dict[str, Any], list[str]]:
        lines: list[str] = []
        code, status = ddns.run(
            config,
            {"GANDI_API_TOKEN": "t"},
            http=FakeGandi({("home", "A"): [NEW4]}),
            resolve=lambda *_: [NEW4],
            log=lines.append,
            now=lambda: now,
            lookup=lambda name: answer if name == "box.local" else [],
        )
        ddns.write_status(str(path), status)
        assert code == 0
        summary = json.loads(path.read_text())["summary"]
        assert (summary["run_ok"], summary["public_ok"], summary["consecutive_failures"]) == (True, True, 0)
        return summary, lines

    good, lines = cycle(1000, ["192.0.2.1"])
    assert (good["local_name_ok"], good["local_name_mismatch_seconds"]) == (True, 0)
    assert len(lines) == 1
    # No answer (avahi renamed itself), a bridge address and an extra address are all wrong.
    for now, answer in ((1060, []), (1120, ["172.25.0.1"]), (1960, ["172.25.0.1", "192.0.2.1"])):
        bad, lines = cycle(now, answer)
        assert bad["local_name_ok"] is False
        assert bad["local_name_mismatch_seconds"] == now - 1060
        assert any(line.startswith("local name box.local = ") for line in lines)
    recovered, _ = cycle(2020, ["192.0.2.1"])
    assert recovered["local_name_mismatch_since_epoch"] is None
    assert recovered["local_name_mismatch_seconds"] == 0


def test_without_a_local_name_nothing_is_looked_up() -> None:
    def lookup(name: str) -> list[str]:
        raise AssertionError(name)

    _, status = ddns.run({"zone": ZONE, "names": []}, {"GANDI_API_TOKEN": "t"}, http=FakeGandi({}),
                         resolve=lambda *_: [], log=lambda _: None, lookup=lookup)  # fmt: skip
    assert "local_name" not in status
    assert not [key for key in status["summary"] if key.startswith("local_name")]


def test_system_lookup_reads_getent(monkeypatch: pytest.MonkeyPatch) -> None:
    def answer(code: int, stdout: str) -> Any:
        return lambda *_, **__: subprocess.CompletedProcess([], code, stdout, "")

    output = "192.0.2.1      STREAM box.local\n192.0.2.1      DGRAM  \n192.0.2.1      RAW    \n"
    monkeypatch.setattr(ddns.subprocess, "run", answer(0, output))
    assert ddns.system_lookup("box.local") == ["192.0.2.1"]
    monkeypatch.setattr(ddns.subprocess, "run", answer(2, ""))
    assert ddns.system_lookup("box.local") == []

    def hangs(*_: Any, **__: Any) -> None:
        raise subprocess.TimeoutExpired("getent", 10)

    monkeypatch.setattr(ddns.subprocess, "run", hangs)
    assert ddns.system_lookup("box.local") == []


def test_damaged_status_file_keeps_the_readable_history(tmp_path: Path) -> None:
    path = tmp_path / "status.json"
    path.write_text(
        '{"summary": {"public_mismatch_since_epoch": 500, "last_success_epoch": 900, "consecutive_failures": '
        + "9" * 5000
        + "}}"
    )
    assert ddns.load_previous_status(str(path))["summary"] == {
        "public_mismatch_since_epoch": 500,
        "last_success_epoch": 900,
        "consecutive_failures": None,
    }


def test_status_file_nested_too_deeply_counts_as_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "status.json"
    path.write_text("{}")

    def too_deep(*_: object, **__: object) -> None:
        raise RecursionError

    monkeypatch.setattr(ddns.json, "load", too_deep)
    assert ddns.load_previous_status(str(path)) == {}
