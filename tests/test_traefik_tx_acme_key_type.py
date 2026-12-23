"""``acme_key_type``: the resolver's key type, the shadow renewal and the store switch.

The transaction runs on the fake host (``traefik_tx_fixtures``) with the shadow renewal
replaced; the shadow itself runs with fake commands and a fake port 80, and the
certificate checks with real OpenSSL keys and certificates.
"""

from __future__ import annotations

import base64
import json
import subprocess
import tomllib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from ops_deploy.infra.traefik_tx import engine, runner
from tests.traefik_tx_fixtures import (
    NOW,
    FakeHost,
    Setup,
    acme_store,
    base_setup,
    sha256,
    static_configs,
)

CHALLENGE = '[certificatesResolvers.letsencrypt.acme.httpChallenge]\nentryPoint = "web"\n'
KEY_TYPE = '[certificatesResolvers.letsencrypt.acme]\nkeyType = "EC256"\n'
NAMES = ["app.example.invalid", "mail.example.invalid", "www.example.invalid"]
SERVED = {name: sha256(f"new {name}".encode()) for name in NAMES}
ISSUED = acme_store().replace(b"fixture-private-key", b"new-private-key")


def configs(dynamic: Path) -> tuple[bytes, bytes]:
    """marina's shape: no key type and no storage in the resolver, so RSA and ``acme.json``."""

    base = static_configs(dynamic)["alias"][1]
    return (base + CHALLENGE).encode(), (base + KEY_TYPE + CHALLENGE).encode()


class KeyTypeHost:
    """The fake host with an RSA store, the shadow replaced by ``shadow``."""

    def __init__(self, root: Path) -> None:
        self.host = FakeHost(engine, root)
        self.host.install()
        self.shadows: list[str] = []
        self.fail: dict[str, str] = {}
        self.trusted = True
        before, after = configs(self.host.dynamic)
        self.before, self.store = before, self.host.acme_source
        self.stored = acme_store()
        self.host.config.write_bytes(before)
        self.store.write_bytes(self.stored)
        self.store.chmod(0o600)
        with self.host.patched():
            self.setup: Setup = base_setup(self.host, "resume")
        request = self.setup.request
        live = request["evidence"]["baseline"]
        checks = {
            "probes": [{"host": NAMES[0], "scheme": "https"}, {"host": NAMES[0], "scheme": "http"}],
            "observations": [{"status": "200", "exit": 0, "tls_sha256": "old"}, {"status": "301", "exit": 0}],
        }
        self.checks = root / "checks.json"
        self.checks.write_text(json.dumps(checks))
        self.checks.chmod(0o600)
        acceptance = request["acceptance_probe"]
        acceptance["argv"] = [acceptance["argv"][0], "health", str(self.checks)]
        request["policy"].update(acme_paths=[str(self.store)])
        request["policy"]["backup_paths"].append(str(self.store))
        request.update(
            action="acme_key_type",
            candidate_config_base64=base64.b64encode(after).decode(),
            approved_binary_sha256=live["binary_sha256"],
        )
        request["compatibility"].update(
            candidate_binary_sha256=live["binary_sha256"], candidate_config_sha256=sha256(after)
        )
        self.host.state_root.mkdir(mode=0o700)
        self.save(self.setup.state)

    @property
    def record(self) -> dict[str, Any]:
        return dict(json.loads((self.host.state_root / "state.json").read_text()))

    def save(self, state: Any) -> None:
        path = self.host.state_root / "state.json"
        path.write_text(json.dumps(state))
        path.chmod(0o600)

    def tls(self, names: list[str], port: int = 443, trusted: bool = False) -> dict[str, str]:
        if trusted and not self.trusted:
            raise engine.Refused("untrusted chain")
        store = SERVED if self.store.read_bytes() == ISSUED else {name: f"old {name}" for name in names}
        return {name: store[name] for name in names}

    def shadow(self, policy: Any, directory: Path, candidate: bytes, stored: bytes, ca: str) -> Any:
        self.shadows.append(ca)
        assert (stored, self.store.read_bytes()) == (self.stored, self.stored)
        assert self.host.config.read_bytes() == self.before or self.setup.request.get("rehearse_only")
        if ca in self.fail:
            raise engine.Refused(self.fail[ca])
        (directory / f"shadow-{ca}").mkdir()
        return ISSUED, SERVED, {"ca": ca}

    def run(self, **request: Any) -> dict[str, Any]:
        self.setup.request.update(request)
        with (
            self.host.patched(),
            patch.object(engine, "shadow_renewal", self.shadow),
            patch.object(engine, "tls_fingerprints", self.tls),
            patch.object(engine, "acme_store", lambda policy, static: self.store),
        ):
            return engine.execute(self.setup.request)

    def transaction(self) -> Path:
        return next(path for path in self.host.state_root.iterdir() if path.is_dir())


@pytest.fixture
def box(tmp_path: Path) -> KeyTypeHost:
    return KeyTypeHost(tmp_path)


# -- the transaction ------------------------------------------------------------------------


def test_the_new_store_and_key_type_go_live_with_one_restart(box: KeyTypeHost) -> None:
    result = box.run()

    assert result["changed"] is True
    assert (result["rehearsal"], result["issuance"]) == ({"ca": "staging"}, {"ca": "production"})
    assert box.shadows == ["staging", "production"]
    assert box.record["phase"] == "clear"
    assert box.store.read_bytes() == ISSUED
    assert box.store.stat().st_mode & 0o777 == 0o600
    assert b'keyType = "EC256"' in box.host.config.read_bytes()
    assert box.host.calls.count("restart") == 1
    kept = box.transaction()
    assert (kept / "acme-original.json").read_bytes() == box.stored
    assert (kept / "original").read_bytes() == box.before
    # The acceptance probe expects the new leaf and is otherwise the captured baseline.
    accepted = json.loads((kept / "acceptance.json").read_text())
    assert accepted["observations"] == [
        {"status": "200", "exit": 0, "tls_sha256": SERVED[NAMES[0]]},
        {"status": "301", "exit": 0},
    ]
    assert json.loads(box.checks.read_text())["observations"][0]["tls_sha256"] == "old"


def test_a_rehearsal_changes_nothing(box: KeyTypeHost) -> None:
    result = box.run(rehearse_only=True)

    assert result == {"changed": False, "state": box.setup.state, "rehearsal": {"ca": "staging"}}
    assert box.shadows == ["staging"]
    assert (box.store.read_bytes(), box.host.config.read_bytes()) == (box.stored, box.before)
    assert "restart" not in box.host.calls


@pytest.mark.parametrize("ca", ["staging", "production"])
def test_a_failed_renewal_leaves_the_live_certificates_alone(box: KeyTypeHost, ca: str) -> None:
    box.fail[ca] = "ACME renewal failed: unauthorized"

    with pytest.raises(engine.Refused, match="unauthorized"):
        box.run()

    assert box.shadows == ["staging", "production"][: 1 if ca == "staging" else 2]
    assert (box.store.read_bytes(), box.host.config.read_bytes()) == (box.stored, box.before)
    assert "restart" not in box.host.calls
    assert box.record["phase"] == "clear"


@pytest.mark.parametrize("failure", ["acceptance", "trust", "restart"])
def test_a_failed_switch_puts_store_and_config_back(box: KeyTypeHost, failure: str) -> None:
    if failure == "acceptance":
        box.host.failing["acceptance"] = 1
    elif failure == "trust":
        box.trusted = False
    else:
        box.host.restart_failures = 1

    result = box.run()

    assert (result["failed"], box.record["phase"]) == (True, "recovery")
    assert (box.store.read_bytes(), box.host.config.read_bytes()) == (box.stored, box.before)
    assert (box.transaction() / "acme-issued.json").read_bytes() == ISSUED  # no second issuance needed


def test_a_second_run_never_orders_again(box: KeyTypeHost) -> None:
    """Also when the first one shows no certificate: the CA may have issued one all the same."""

    box.fail["production"] = "ACME renewal did not finish in time"
    with pytest.raises(engine.Refused, match="in time"):
        box.run()
    first = box.transaction().name
    marker = box.host.state_root / engine.ISSUANCE
    assert json.loads(marker.read_text()) == {"started_at": NOW, "transaction": first}

    box.fail.clear()
    with pytest.raises(engine.Refused, match=f"transaction {first} already ordered real certificates"):
        box.run()
    assert box.shadows == ["staging", "production"]
    assert box.run(rehearse_only=True)["changed"] is False

    marker.write_text(json.dumps({"started_at": NOW - 8 * 86400, "transaction": first}))
    assert box.run(rehearse_only=False)["changed"] is True


def test_a_failed_rehearsal_does_not_count_as_an_order(box: KeyTypeHost) -> None:
    box.fail["staging"] = "ACME renewal failed: unauthorized"
    with pytest.raises(engine.Refused, match="unauthorized"):
        box.run()
    assert not (box.host.state_root / engine.ISSUANCE).exists()


def test_a_store_renewed_during_the_rehearsal_stops_before_the_real_issuance(box: KeyTypeHost) -> None:
    rehearse = box.shadow

    def shadow(policy: Any, directory: Path, candidate: bytes, stored: bytes, ca: str) -> Any:
        result = rehearse(policy, directory, candidate, stored, ca)
        box.store.write_bytes(b"renewed by the live Traefik")
        return result

    with (
        patch.object(box, "shadow", shadow),
        pytest.raises(engine.Refused, match="ACME store changed during the rehearsal"),
    ):
        box.run()
    assert box.shadows == ["staging"]


@pytest.mark.parametrize("value", ["true", 1, None])
def test_a_rehearsal_flag_that_is_no_boolean_is_refused(box: KeyTypeHost, value: Any) -> None:
    with pytest.raises(engine.Refused, match=r"changes unrelated|rehearse_only must be"):
        box.run(rehearse_only=value)
    assert box.shadows == []


def test_a_store_that_changed_meanwhile_is_not_overwritten(box: KeyTypeHost) -> None:
    def renew() -> None:
        box.store.write_bytes(b"renewed by the live Traefik")

    box.host.after_backup = renew

    assert box.run()["failed"] is True
    assert box.store.read_bytes() == b"renewed by the live Traefik"
    assert "restart" not in box.host.calls


def test_safe_restore_puts_the_store_back_after_a_kill(box: KeyTypeHost, tmp_path: Path) -> None:
    """The engine died after the switch: store, config and the served leaves go back."""

    box.run()
    transaction = box.transaction()
    live = box.setup.request["evidence"]["baseline"]
    pending = {**box.record, "phase": "pending", "identity": live, "operation": "acme_key_type"}
    pending.update(previous_revision=box.setup.request["controller_state"]["revision"])
    box.save(pending)
    request = box.setup.request
    request.pop("archive_path")
    (transaction / "request.json").write_text(json.dumps(request))
    stopped: list[bool] = []
    with (
        box.host.patched(),
        patch.object(engine, "tls_fingerprints", box.tls),
        patch.object(engine, "stop_shadow", lambda policy: stopped.append(True)),
    ):
        outcome = runner.restore(engine, tmp_path, request, "tx")

    assert (outcome["acted"], outcome["phase"]) == (True, "recovery")
    assert (box.store.read_bytes(), box.host.config.read_bytes()) == (box.stored, box.before)
    assert stopped == [True]


# -- the candidate --------------------------------------------------------------------------


def test_only_the_key_type_may_change() -> None:
    before, after = configs(Path("/etc/traefik/dynamic"))
    engine.validate_acme_key_type(before, after)
    rsa = before.replace(CHALLENGE.encode(), KEY_TYPE.replace("EC256", "RSA4096").encode() + CHALLENGE.encode())
    engine.validate_acme_key_type(rsa, after)
    for changed in (after.replace(b":80", b":8080"), before, after.replace(b"EC256", b"EC384")):
        with pytest.raises(engine.Refused, match="changes unrelated configuration"):
            engine.validate_acme_key_type(before, changed)


def test_an_ec_resolver_can_only_be_rehearsed() -> None:
    _, after = configs(Path("/etc/traefik/dynamic"))
    engine.validate_acme_key_type(after, after, rehearse=True)
    with pytest.raises(engine.Refused, match="already uses EC256"):
        engine.validate_acme_key_type(after, after)


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        ("httpChallenge", "dnsChallenge", "only the HTTP challenge"),
        ("letsencrypt", "other", "expected one letsencrypt resolver"),
        ("[certificatesResolvers.letsencrypt.acme.http", '[certificatesResolvers.letsencrypt.acme]\ncaServer = "x"\n'
         "[certificatesResolvers.letsencrypt.acme.http", "only the default ACME directory"),
        ("[certificatesResolvers.letsencrypt.acme.http", "[certificatesResolvers.letsencrypt.acme]\n"
         "certificatesDuration = 8760\n[certificatesResolvers.letsencrypt.acme.http", "only the default certificates"),
    ],
)  # fmt: skip
def test_other_resolvers_are_refused(old: str, new: str, reason: str) -> None:
    before, _ = configs(Path("/etc/traefik/dynamic"))
    changed = before.replace(old.encode(), new.encode())
    with pytest.raises(engine.Refused, match=reason):
        engine.validate_acme_key_type(changed, changed)


# -- the shadow -----------------------------------------------------------------------------


def openssl(*args: str, input: bytes | None = None) -> bytes:
    return subprocess.run(["openssl", *args], input=input, capture_output=True, check=True).stdout


@pytest.fixture(scope="module")
def material(tmp_path_factory: pytest.TempPathFactory) -> Callable[..., dict[str, Any]]:
    root = tmp_path_factory.mktemp("material")

    def item(names: list[str], *algorithm: str) -> dict[str, Any]:
        key, cert = root / "key.pem", root / "cert.pem"
        sans = ",".join(f"DNS:{name}" for name in names)
        openssl("req", "-x509", "-newkey", *algorithm, "-nodes", "-keyout", str(key), "-out", str(cert),
                "-days", "30", "-subj", "/CN=fixture", "-addext", f"subjectAltName={sans}")  # fmt: skip
        domain = {"main": names[0], **({"sans": names[1:]} if names[1:] else {})}
        return {
            "domain": domain,
            "certificate": base64.b64encode(cert.read_bytes()).decode(),
            "key": base64.b64encode(key.read_bytes()).decode(),
            "Store": "default",
        }

    return item


EC = ("ec", "-pkeyopt", "ec_paramgen_curve:prime256v1")


def store_of(*items: dict[str, Any]) -> bytes:
    return json.dumps({"letsencrypt": {"Account": {}, "Certificates": list(items)}}).encode()


def test_leaf_facts_need_a_matching_p256_key(material: Callable[..., dict[str, Any]]) -> None:
    ec, other, rsa = material(["b.test", "a.test"], *EC), material(["a.test"], *EC), material(["a.test"], "rsa:2048")

    facts = engine.leaf_facts(ec)

    assert facts["names"] == ["a.test", "b.test"]
    assert facts["issuer"] == "CN=fixture"
    der = openssl("x509", "-outform", "DER", input=base64.b64decode(ec["certificate"]))
    assert facts["sha256"] == sha256(der)
    with pytest.raises(engine.Refused, match="not a P-256 key"):
        engine.leaf_facts(rsa)
    with pytest.raises(engine.Refused, match="does not match"):
        engine.leaf_facts({**ec, "key": other["key"]})


def test_a_store_is_renewed_when_every_certificate_was_replaced(
    tmp_path: Path, material: Callable[..., dict[str, Any]]
) -> None:
    old = [material(["a.test"], *EC), material(["b.test"], *EC)]
    new = [material(["a.test"], *EC), material(["b.test"], *EC)]
    before = engine.stored_certificates(store_of(*old))
    path = tmp_path / "acme.json"
    for data, done in (
        (store_of(*old), False),
        (store_of(new[0], old[1]), False),
        (store_of(*new)[:-20], False),
        (store_of(*new), True),
    ):
        path.write_bytes(data)
        assert engine.renewed_store(tmp_path, before) == (data if done else None)
    path.write_bytes(store_of(new[0]))
    with pytest.raises(engine.Refused, match="changed the certificates' domains"):
        engine.renewed_store(tmp_path, before)
    (tmp_path / "traefik.log").write_text(
        '{"error":"urn:ietf:params:acme:error:rateLimited :: x","message":"Error renewing ACME certificate: {a}"}\n'
    )
    with pytest.raises(engine.Refused, match=r"ACME renewal failed: rateLimited$"):
        engine.renewed_store(tmp_path, before)


def test_the_shadow_runs_the_candidate_resolver_on_loopback(tmp_path: Path) -> None:
    static = tomllib.loads(configs(Path("/etc/traefik/dynamic"))[1].decode())
    settings = engine.shadow_settings(static, tmp_path, "staging")

    assert {name: entry["address"] for name, entry in settings["entryPoints"].items()} == {
        "web": "127.0.0.1:18080",
        "web-secure": "127.0.0.1:18443",
    }
    acme = settings["certificatesResolvers"]["letsencrypt"]["acme"]
    assert acme["keyType"] == "EC256"
    assert acme["caServer"] == "https://acme-staging-v02.api.letsencrypt.org/directory"
    assert acme["storage"] == f"{tmp_path}/acme.json"
    assert acme["certificatesDuration"] == 8760
    assert settings["providers"]["file"]["directory"] == f"{tmp_path}/dynamic"
    assert static["entryPoints"]["web"]["address"] == ":80"  # the candidate itself is untouched
    static["entryPoints"]["web"]["http"]["redirections"] = {}
    with pytest.raises(engine.Refused, match="redirections"):
        engine.shadow_settings(static, tmp_path, "staging")


class Shadow:
    """systemd, port 80 and the ACME server around one :func:`engine.shadow_renewal`."""

    def __init__(self, root: Path, old: bytes, new: bytes) -> None:
        self.dynamic, self.directory = root / "dynamic", root / "transaction"
        self.dynamic.mkdir()
        self.directory.mkdir()
        (self.dynamic / "app.yml").write_text("{}")
        self.old, self.new, self.running = old, new, False
        self.events: list[str] = []
        self.untrusted = False
        self.missed_removal = False
        self.leaf = engine.leaf_facts(json.loads(new)["letsencrypt"]["Certificates"][0])["sha256"]

    @property
    def detour(self) -> Path:
        return self.dynamic / engine.DETOUR

    def run(self, argv: list[str], timeout: int = 30, input: str | None = None) -> str:
        if argv[0] == "openssl":
            return openssl(*argv[1:], input=(input or "").encode()).decode()
        if argv == ["systemctl", "restart", "traefik.service"]:
            assert self.running
            assert not self.detour.exists()
            self.events.append("live restarts")
            self.missed_removal = False
            return ""
        assert argv[0] == "systemd-run"
        assert f"--property=ExecStopPost=+/usr/bin/rm -f {self.detour}" in argv
        assert not self.detour.exists()
        self.events.append("shadow starts")
        self.running = True
        return ""

    def answers(self, port: int, path: str) -> bool:
        if port == engine.SHADOW_HTTP:
            return self.running
        active = self.running and (self.detour.exists() or self.missed_removal)
        if active and "detour" not in self.events:
            self.events.append("detour")
            (self.directory / "shadow-production" / "acme.json").write_bytes(self.new)
        return active

    def tls(self, names: list[str], port: int = 443, trusted: bool = False) -> dict[str, str]:
        assert port == engine.SHADOW_TLS
        if trusted and self.untrusted:
            raise engine.Refused("untrusted chain")
        return dict.fromkeys(names, self.leaf)

    def stop(self, argv: list[str], **_: Any) -> None:
        assert argv == ["systemctl", "stop", engine.SHADOW_UNIT]
        assert not self.detour.exists()
        self.events.append("shadow stops")
        self.running = False

    def renew(self) -> Any:
        candidate = configs(self.dynamic)[1]
        policy = {"dynamic_path": str(self.dynamic), "binary_path": "/usr/bin/traefik"}
        return engine.shadow_renewal(policy, self.directory, candidate, self.old, "production")


@pytest.fixture
def shadow(tmp_path: Path, material: Callable[..., dict[str, Any]]) -> Iterator[Shadow]:
    names = ["a.test", "www.a.test"]
    fake = Shadow(tmp_path, store_of(material(names, "rsa:2048")), store_of(material(names, *EC)))
    with (
        patch.object(engine, "run", fake.run),
        patch.object(engine, "answers", fake.answers),
        patch.object(engine, "tls_fingerprints", fake.tls),
        patch.object(engine, "trusted_file", lambda path: None),
        patch("time.sleep", lambda seconds: None),
        patch("subprocess.run", side_effect=fake.stop),
        patch("socket.socket"),
    ):
        yield fake


def test_the_shadow_renews_a_copy_behind_the_detour(shadow: Shadow) -> None:
    # openssl() above needs the real subprocess.run; the shadow only stops its unit with it.
    with patch.object(engine, "leaf_facts", lambda item: {"names": ["a.test", "www.a.test"], "sha256": shadow.leaf}):
        issued, served, report = shadow.renew()

    assert issued == shadow.new
    assert served == {"a.test": shadow.leaf, "www.a.test": shadow.leaf}
    assert report["ca"] == "production"
    assert shadow.events == ["shadow starts", "detour", "shadow stops"]
    assert [path.name for path in shadow.dynamic.iterdir()] == ["app.yml"]


def test_a_live_traefik_that_missed_the_removal_restarts_before_the_shadow_ends(shadow: Shadow) -> None:
    shadow.missed_removal = True
    with patch.object(engine, "leaf_facts", lambda item: {"names": ["a.test", "www.a.test"], "sha256": shadow.leaf}):
        shadow.renew()

    assert shadow.events == ["shadow starts", "detour", "live restarts", "shadow stops"]


def test_an_untrusted_new_certificate_is_refused_and_the_detour_ends(shadow: Shadow) -> None:
    shadow.untrusted = True
    with (
        patch.object(engine, "leaf_facts", lambda item: {"names": ["a.test", "www.a.test"], "sha256": shadow.leaf}),
        pytest.raises(engine.Refused, match="untrusted chain"),
    ):
        shadow.renew()

    assert shadow.events[-1] == "shadow stops"
    assert not shadow.detour.exists()
