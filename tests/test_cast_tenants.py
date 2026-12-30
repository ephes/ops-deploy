"""cast_tenants: orders, records, the steps a customer sees, the agent and the host deploy."""

from __future__ import annotations

import base64
import datetime
import json
import os
import runpy
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from pyinfra.api import deploy
from pyinfra.operations import server

import ops_deploy
from ops_deploy.core.config import ConfigValidationError
from ops_deploy.core.secrets import SecretContent, SecretRef, SecretValues
from ops_deploy.services.cast_tenants import agent, backup, cli, site
from ops_deploy.services.cast_tenants.config import (
    CastTenantsConfig,
    HostSettings,
    Order,
    SourceDir,
    Tenant,
    check_agent_url,
)
from ops_deploy.services.cast_tenants.deploy import COMMAND, deploy_cast_tenants
from ops_deploy.testing import run_deploy_fake
from tests import fakehost

BUSY = Path(ops_deploy.__file__).parent / "services/cast_tenants/files/busy.py"
KEY = base64.b64encode(bytes(range(32))).decode()
ORDER: dict[str, Any] = {
    "id": 7,
    "kind": "create",
    "slug": "my-podcast",
    "title": "Mein 'Podcast' & mehr",
    "language": "de",
    "theme": "bootstrap5",
    "email": "customer@example.org",
    "feed_url": None,
    "limit": None,
    "test": True,
}


def settings(**changes: Any) -> HostSettings:
    values = {
        "domain": "staging.example.org",
        "release": "a" * 40,
        "tool": "b" * 40,
        "cert_resolver": "letsencrypt",
        "login_public_key": KEY,
        "agent_url": "https://example.org",
    }
    return HostSettings(**{**values, **changes})


def order(**changes: Any) -> Order:
    return Order.model_validate_json(json.dumps({**ORDER, **changes}))


def tenant(**changes: Any) -> Tenant:
    values = {key: ORDER[key] for key in ("slug", "title", "language", "theme", "email", "test")}
    return Tenant(**{**values, "port": 20000, **changes})


# The same lists are in the tests of the management site and of cast_hosting: what one takes, all take.
ADDRESSES = [
    "info@bäckerei.de",
    "info@xn--bckerei-5wa.de",
    "info@straße.example",
    "a&b@example.org",
    "o'neil+pod_cast%x@mail.example.co.uk",
    "!#$%&'*+/=?^_`{|}~-@example.org",
    "-x@example.org",
    "info@例え.テスト",
    "info@example.xn--p1ai",
]
NO_ADDRESSES = [
    "info",
    "info@",
    "@example.org",
    "info@example",
    "jürgen@example.org",
    "a..b@example.org",
    ".a@example.org",
    "a b@example.org",
    "a@b@example.org",
    "info@-example.org",
    "info@example-.org",
    "info@example..org",
    "info@example.org\n",
    "info@example.org ",
    '"a b"@example.org',
    "info@[127.0.0.1]",
    "info@localhost",
    "a;b@example.org",
    "a\x1b@example.org",
]


@pytest.fixture
def store(tmp_path: Path) -> cli.Store:
    (tmp_path / "tenants").mkdir()
    (tmp_path / "config.json").write_text(settings().model_dump_json())
    return cli.Store(tmp_path)


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    """Runs orders without touching the machine; returns the names of the pyinfra deploys that ran."""

    ran: list[str] = []

    def converge(change: Any, report: cli.Reporter, failures: dict[str, str], **arguments: Any) -> None:
        ran.append(change.__name__)
        if "env" in arguments:
            env = tmp_path / "tenants" / f"{arguments['tenant'].slug}.env"
            env.write_bytes(arguments["env"].reveal())

    monkeypatch.setattr(cli, "converge", converge)
    monkeypatch.setattr(cli, "locked", _no_lock)
    monkeypatch.setattr(cli, "port_free", lambda port: True)
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    return ran


@contextmanager
def _no_lock(wait: Callable[[], None] = lambda: None, path: Path = cli.LOCK) -> Iterator[None]:
    yield


# --- orders ---


@pytest.mark.parametrize(
    "changes",
    [
        {"kind": "delete"},
        {"slug": "ab"},
        {"slug": "a" * 33},
        {"slug": "-abc"},
        {"slug": "abc-"},
        {"slug": "Abc"},
        {"slug": "../../etc"},
        {"slug": "my-podcast\n"},
        {"slug": "admin"},
        {"slug": "xn--abc"},
        {"title": ""},
        {"title": "  "},
        {"title": "a\nb"},
        {"title": "x" * 201},
        {"language": "fr"},
        {"theme": "/etc"},
        {"email": "nobody"},
        {"email": "-x y@example.org"},
        *({"email": address} for address in NO_ADDRESSES),
        {"kind": "import"},
        {"kind": "import", "feed_url": "file:///etc/passwd"},
        {"kind": "import", "feed_url": "--dry-run"},
        {"kind": "import", "feed_url": "https://example.org/a b"},
        {"kind": "import", "feed_url": "https://example.org/", "limit": 0},
        {"kind": "import", "feed_url": "https://example.org/", "limit": "3"},
        *({"kind": "export", "id": number} for number in (None, 0, -1, "7", 7.5, True, "../7")),
        {"test": "yes"},
        {"test": 1},
    ],
    ids=str,
)
def test_orders_are_checked_again(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        order(**changes)


@pytest.mark.parametrize("address", ADDRESSES)
def test_every_real_mail_address_reaches_the_site(store: cli.Store, host: list[str], address: str) -> None:
    cli.carry_out(order(email=address), store, lambda step: None)
    record = store.load("my-podcast")
    assert record is not None
    assert record.email == address
    # What the shell makes of the command is the address again.
    echo = f"printf %s {shlex.quote(site.manage_command(record, settings(), f'--email={address}'))}"
    script = subprocess.run(["sh", "-c", echo], capture_output=True, text=True, check=True).stdout
    inner = shlex.split(script)[-1]
    assert shlex.split(inner)[-1] == f"--email={address}"


def test_a_record_with_an_address_of_another_rule_stays_readable(store: cli.Store) -> None:
    store.save(tenant(email="a..b@example.org"))
    assert [t.email for t in store.all()] == ["a..b@example.org"]


def test_a_new_site_gets_a_record_a_port_and_a_key_of_its_own(store: cli.Store, host: list[str]) -> None:
    first = cli.carry_out(order(), store, lambda step: None)
    cli.carry_out(order(slug="other", email="other@example.org"), store, lambda step: None)

    assert first == "https://my-podcast.staging.example.org/"
    assert [t.port for t in store.all()] == [20000, 20001]
    assert all(t.applied == settings().digest for t in store.all())
    assert oct(store.path("my-podcast").stat().st_mode & 0o777) == "0o600"
    assert store.secret_key(tenant()) != store.secret_key(tenant(slug="other"))
    assert len(store.secret_key(tenant())) >= 50


# The management site offers these; what one takes, all take (cast_hosting's CAST_CUSTOM_THEMES has them too).
@pytest.mark.parametrize("theme", ["bootstrap5", "react", "vue", "svelte", "webcomponents", "plain"])
def test_every_theme_of_the_management_site_reaches_the_site(store: cli.Store, host: list[str], theme: str) -> None:
    cli.carry_out(order(theme=theme), store, lambda step: None)
    record = store.load("my-podcast")
    assert record is not None
    assert record.theme == theme


def test_the_same_order_again_changes_nothing(store: cli.Store, host: list[str]) -> None:
    cli.carry_out(order(), store, lambda step: None)
    before, key = store.load("my-podcast"), store.secret_key(tenant())

    cli.carry_out(order(title="Anders", theme="vue", test=False), store, lambda step: None)

    assert store.load("my-podcast") == before
    assert store.secret_key(tenant()) == key


def test_a_taken_address_stays_with_its_customer(store: cli.Store, host: list[str]) -> None:
    cli.carry_out(order(), store, lambda step: None)

    with pytest.raises(cli.OrderError, match="already taken"):
        cli.carry_out(order(email="somebody@example.org"), store, lambda step: None)


def test_only_test_sites_are_removed(store: cli.Store, host: list[str]) -> None:
    cli.carry_out(order(test=False), store, lambda step: None)
    # The record on the host decides, whatever the order says.
    with pytest.raises(cli.OrderError, match="Only test sites"):
        cli.carry_out(order(kind="remove", test=True), store, lambda step: None)
    assert store.load("my-podcast") is not None
    assert "take_down" not in host

    cli.carry_out(order(slug="test-site"), store, lambda step: None)
    cli.carry_out(order(kind="remove", slug="test-site"), store, lambda step: None)
    assert store.load("test-site") is None
    cli.carry_out(order(kind="remove", slug="test-site"), store, lambda step: None)
    assert host.count("take_down") == 1


def test_a_site_is_removed_for_its_own_customer_only(store: cli.Store, host: list[str]) -> None:
    cli.carry_out(order(), store, lambda step: None)
    with pytest.raises(cli.OrderError, match="somebody else"):
        cli.carry_out(order(kind="remove", email="other@example.org"), store, lambda step: None)
    assert store.load("my-podcast") is not None


def test_new_names_are_counted_against_the_weekly_certificate_limit(store: cli.Store) -> None:
    day = datetime.date(2026, 12, 23)
    store.add_name("one.example.org", day, 2)
    store.add_name("two.example.org", day, 2)
    store.add_name("one.example.org", day, 2)  # Traefik still has this certificate
    with pytest.raises(cli.OrderError, match="this week"):
        store.add_name("three.example.org", day + datetime.timedelta(days=6), 2)
    store.add_name("three.example.org", day + datetime.timedelta(days=7), 2)
    assert len(store.names()) == 3


def test_updates_reach_finished_sites_only(store: cli.Store, host: list[str]) -> None:
    store.save(tenant(slug="old", applied="0" * 16))
    store.save(tenant(slug="current", port=20001, applied=settings().digest))
    store.save(tenant(slug="unfinished", port=20002))

    assert [t.slug for t in cli.stale(store)] == ["old"]
    assert cli.update_sites(store) == 0
    assert host == ["set_up"]
    assert cli.stale(store) == []


def test_a_site_may_go_while_the_records_are_read(store: cli.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    for number, slug in enumerate(("gone", "stays")):
        store.save(tenant(slug=slug, port=20000 + number))
    glob = Path.glob

    def slow_glob(path: Path, pattern: str) -> list[Path]:
        found = list(glob(path, pattern))
        store.path("gone").unlink()
        return found

    monkeypatch.setattr(Path, "glob", slow_glob)
    assert [t.slug for t in store.all()] == ["stays"]


def test_a_failed_update_is_owed_to_the_old_release_too(
    store: cli.Store, host: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    old = settings()
    store.save(tenant(applied=old.digest))
    (store.root / "config.json").write_text(settings(release="c" * 40).model_dump_json())

    def fail(*args: Any, **kwargs: Any) -> None:
        raise cli.OrderError("It broke.")

    with monkeypatch.context() as patch:
        patch.setattr(cli, "converge", fail)
        assert cli.update_sites(store) == 1
    # Back to the release before: its files on the host may be the new ones.
    (store.root / "config.json").write_text(old.model_dump_json())
    assert [t.slug for t in cli.stale(store)] == ["my-podcast"]
    assert cli.update_sites(store) == 0
    assert cli.stale(store) == []


def test_an_import_leaves_the_host_to_others_but_not_its_site(
    store: cli.Store, host: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    held: list[Path] = []

    @contextmanager
    def lock(wait: Callable[[], None] = lambda: None, path: Path = cli.LOCK) -> Iterator[None]:
        held.append(path)
        yield
        held.remove(path)

    seen: list[list[Path]] = []

    def import_feed(*_: Any) -> None:
        seen.append(list(held))
        cli.carry_out(order(slug="other"), store, lambda step: None)

    monkeypatch.setattr(cli, "locked", lock)
    monkeypatch.setattr(cli, "set_up", lambda *_: seen.append(list(held)))
    monkeypatch.setattr(cli, "import_feed", import_feed)
    cli.carry_out(order(kind="import", feed_url="https://example.org/"), store, lambda step: None)
    mine, other = cli.site_lock("my-podcast"), cli.site_lock("other")
    assert seen == [[mine, cli.LOCK], [mine, cli.IMPORT_LOCK], [mine, cli.IMPORT_LOCK, other, cli.LOCK]]


def test_an_update_waits_for_the_import_of_its_site(
    store: cli.Store, host: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    held: list[Path] = []

    @contextmanager
    def lock(wait: Callable[[], None] = lambda: None, path: Path = cli.LOCK) -> Iterator[None]:
        held.append(path)
        yield

    store.save(tenant(applied="0" * 16))
    monkeypatch.setattr(cli, "locked", lock)
    assert cli.update_sites(store) == 0
    assert held == [cli.site_lock("my-podcast"), cli.LOCK]


def test_an_update_does_not_wait_for_an_import_that_brought_its_site_up_to_date(
    store: cli.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    updated: list[str] = []

    @contextmanager
    def lock(wait: Callable[[], None] = lambda: None, path: Path = cli.LOCK) -> Iterator[None]:
        if path == cli.site_lock("my-podcast"):
            wait()
        yield

    def order_goes_on(_seconds: float) -> None:
        store.save(tenant(applied=settings().digest))

    store.save(tenant(applied="0" * 16))
    store.save(tenant(slug="other", port=20001, applied="0" * 16))
    monkeypatch.setattr(cli, "locked", lock)
    monkeypatch.setattr(cli, "set_up", lambda tenant, *_: updated.append(tenant.slug))
    monkeypatch.setattr("time.sleep", order_goes_on)
    assert cli.update_sites(store) == 0
    assert updated == ["other"]


def test_every_lock_has_a_file_of_its_own() -> None:
    paths = [cli.LOCK, cli.IMPORT_LOCK, *(cli.site_lock(slug) for slug in ("import", "demo", "demo-import"))]
    assert len(set(paths)) == len(paths)


def test_waiting_for_the_host_is_announced(tmp_path: Path) -> None:
    waits: list[str] = []
    lock = tmp_path / "lock"
    with cli.locked(lambda: waits.append("first"), lock):
        pass
    held = threading.Event()

    def other() -> None:
        with cli.locked(path=lock):
            held.set()
            released.wait(5)

    released = threading.Event()
    thread = threading.Thread(target=other)
    thread.start()
    held.wait(5)

    def announce() -> None:
        waits.append("second")
        released.set()

    with cli.locked(announce, lock):
        thread.join(5)
    assert waits == ["second"]


# --- steps ---


@deploy("one")
def _one() -> None:
    server.shell(name="First", commands=["true"])
    server.shell(name="Second", commands=["true"])


@deploy("two")
def _two(broken: bool) -> None:
    server.shell(name="Third", commands=["echo /etc/hidden >&2; exit 3" if broken else "true"])


@deploy("Example")
def _example(broken: bool) -> None:
    _one()
    _two(broken=broken)


def test_steps_follow_the_nested_deploys() -> None:
    steps: list[dict[str, Any]] = []
    cli.converge(_example, steps.append, {}, broken=False)
    assert [(s["name"], s["state"]) for s in steps] == [
        ("one", "running"),
        ("one", "ok"),
        ("two", "running"),
        ("two", "ok"),
    ]


def test_a_failed_step_tells_the_customer_nothing_internal() -> None:
    steps: list[dict[str, Any]] = []
    with pytest.raises(cli.OrderError, match=r"^It broke\.$"):
        cli.converge(_example, steps.append, {"two": "It broke."}, broken=True)
    assert steps[-1] == {"name": "two", "state": "failed", "message": "It broke."}


def test_run_reports_refused_orders(store: cli.Store, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.run_order(store, json.dumps({**ORDER, "slug": "../etc"})) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"finish": {"success": False, "url": "", "message": "This order is not valid."}}
    assert "slug" in captured.err
    assert "../etc" not in captured.err


def _import(script: str, steps: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    stopped: list[Any] = []
    monkeypatch.setattr("subprocess.run", lambda command, **_: stopped.append(command))
    cli.import_feed([sys.executable, "-c", script], "https://example.org/", "cast-import-x", steps.append)
    return stopped


def test_import_progress_becomes_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    steps: list[dict[str, Any]] = []
    line = {"name": "episodes", "state": "running", "message": "", "current": 0, "total": 3, "extra": "x"}
    stopped = _import(f"print('noise'); print('''{json.dumps(line)}''')", steps, monkeypatch)
    assert steps == [{"name": "episodes", "state": "running", "message": "", "current": 0, "total": 3}]
    assert stopped == [["systemctl", "stop", "cast-import-x.service"]] * 2


def test_a_failed_import_names_its_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    line = {"name": "feed", "state": "failed", "message": "The feed is not a podcast."}
    with pytest.raises(cli.OrderError, match=r"The feed is not a podcast\."):
        _import(f"print('''{json.dumps(line)}'''); raise SystemExit(1)", [], monkeypatch)
    with pytest.raises(cli.OrderError, match="The import stopped"):
        _import("raise SystemExit(1)", [], monkeypatch)


def test_the_import_runs_as_the_customer_and_reads_the_address_from_stdin() -> None:
    command = cli.import_command(tenant(), settings(), 3)
    assert command[0] == "systemd-run"
    assert "--property=User=cast-20000" in command
    assert "--property=ProtectSystem=strict" in command
    assert "--expand-environment=no" in command
    assert command[-3:] == ["import_feed", "--progress-json", "--limit=3"]


def test_the_address_reaches_the_import_unchanged_and_on_no_command_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("subprocess.run", lambda *_, **__: None)
    (tmp_path / "django/core/management").mkdir(parents=True)
    for package in ("django", "django/core"):
        (tmp_path / package / "__init__.py").touch()
    (tmp_path / "django/core/management/__init__.py").write_text(
        "import json, sys\n"
        "def execute_from_command_line(argv):\n"
        "    print(json.dumps({'name': 'feed', 'state': 'ok', 'message': json.dumps([argv, sys.argv])}))\n"
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    steps: list[dict[str, Any]] = []
    url = "https://example.org/${DJANGO_SECRET_KEY}/$HOME/%25?a='1'&b=`id`"
    command = cli.import_command(tenant(), settings(), 3)
    command = [sys.executable, *command[command.index("-c") :]]
    cli.import_feed(command, url, "cast-import-x", steps.append)
    django, process = json.loads(steps[0]["message"])
    assert django == ["manage.py", "import_feed", "--progress-json", "--limit=3", "--", url]
    assert url not in process


# --- files on the host ---


def test_unit_and_environment() -> None:
    unit = site.render_unit(tenant(), settings())
    assert "User=cast-20000\n" in unit
    assert "--bind 127.0.0.1:20000 --workers 1 --threads 4 " in unit
    assert "MemoryMax=768M\n" in unit
    assert "Environment=MALLOC_MMAP_THRESHOLD_=131072\n" in unit
    assert f"ReadWritePaths={site.SRV}/sites/my-podcast\n" in unit
    env = dict(
        line.split("=", 1) for line in site.render_env(tenant(), settings(), "secret").reveal().decode().splitlines()
    )
    assert env["SITE_URL"] == "https://my-podcast.staging.example.org"
    assert env["DATA_DIR"] == "/srv/cast-tenants/sites/my-podcast"
    assert env["PDCST_LOGIN_PUBLIC_KEY"] == KEY
    assert env["ACCOUNT_URL"] == "https://example.org/dashboard/"
    assert all(set(value).isdisjoint(" '\"$`\\") for value in env.values())
    local = settings(agent_url="http://127.0.0.1:8000")
    assert "ACCOUNT_URL=\n" in site.render_env(tenant(), local, "secret").reveal().decode()


def test_a_copy_to_look_at_can_neither_send_mail_nor_order_transcripts() -> None:
    """Whoever gives the sites one of these has to leave out the copies: the subscribers are those of the original."""

    env = site.render_env(tenant(check_copy=True), settings(), "s" * 50).reveal().decode()
    names = {line.partition("=")[0] for line in env.splitlines()}
    assert "SITE_URL" in names
    assert not {name for name in names if "EMAIL" in name or "VOXHELM" in name}


def test_route_is_noindex_and_keeps_login_links_out_of_the_log() -> None:
    http = yaml.safe_load(site.render_route(tenant(), settings()))["http"]
    name = "cast-tenant-my-podcast"
    assert set(http["routers"]) == {name, f"unlogged-{name}", f"package-{name}"}
    for router in http["routers"].values():
        assert router["rule"].startswith("Host(`my-podcast.staging.example.org`)")
        assert router["tls"] == {"certResolver": "letsencrypt"}
        assert f"{name}-headers" in router["middlewares"]
    for kind in ("unlogged", "package"):
        assert http["routers"][f"{kind}-{name}"]["observability"] == {"accessLogs": False}
    headers = http["middlewares"][f"{name}-headers"]["headers"]
    assert headers["customResponseHeaders"]["X-Robots-Tag"].startswith("noindex")
    # Packed audio would lose its length and its parts.
    packed = http["middlewares"][f"{name}-gzip"]["compress"]["includedContentTypes"]
    assert "text/html" in packed
    assert not any(kind.startswith(("audio/", "video/")) for kind in packed)
    assert http["services"][name]["loadBalancer"]["servers"] == [{"url": "http://127.0.0.1:20000"}]


def test_routes_share_the_page_for_sites_that_do_not_answer(cfg: CastTenantsConfig) -> None:
    ready = {f"test -e /srv/cast-tenants/{kind}": ["ready"] for kind in ("releases", "tools")}
    run = run_deploy_fake(deploy_cast_tenants, cfg, SECRETS, responses={**fakehost.LINUX, **ready})
    shared = yaml.safe_load(run.written("/etc/traefik/dynamic/cast-tenants-busy.yml"))["http"]
    http = yaml.safe_load(site.render_route(tenant(), settings()))["http"]
    for router in http["routers"].values():
        assert router["middlewares"][-1] in shared["middlewares"]
    assert http["services"]["cast-tenant-my-podcast"]["loadBalancer"]["serversTransport"] in shared["serversTransports"]
    errors = shared["middlewares"]["cast-tenants-busy"]["errors"]
    assert errors["errorRequestHeaders"] == []
    url = shared["services"][errors["service"]]["loadBalancer"]["servers"][0]["url"]
    socket_unit = run.upload("/etc/systemd/system/cast-tenants-busy.socket").decode()
    assert f"ListenStream={url.removeprefix('http://')}\n" in socket_unit
    script = f"/srv/cast-tenants/tools/{'b' * 40}/src/ops_deploy/services/cast_tenants/files/busy.py"
    assert script in run.upload("/etc/systemd/system/cast-tenants-busy.service").decode()
    assert BUSY.as_posix().endswith(script.split("b" * 40)[1])


def test_who_meets_a_site_that_does_not_answer_is_told_to_come_back() -> None:
    listener = socket.create_server(("127.0.0.1", 0))
    server = runpy.run_path(str(BUSY))["serve"](listener)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with pytest.raises(urllib.error.HTTPError) as error:
        urllib.request.urlopen(f"http://127.0.0.1:{listener.getsockname()[1]}/any/")
    assert error.value.code == 503
    assert error.value.headers["Retry-After"] == "5"
    assert "neu laden" in error.value.read().decode()
    server.shutdown()
    server.server_close()


def test_after_a_boot_the_sites_start_a_few_at_a_time(store: cli.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    for number in range(12):
        changes = {"applied": "x"} if number < 10 else {"applied": "x", "shared": True} if number == 10 else {}
        store.save(tenant(slug=f"site-{number}", port=20000 + number, **changes))
    started, running, most = [], 0, 0
    lock = threading.Lock()

    def start(tenant: Tenant, settings: HostSettings) -> None:
        nonlocal running, most
        with lock:
            running += 1
            most = max(most, running)
        time.sleep(0.02)
        with lock:
            running -= 1
            started.append(tenant.slug)

    monkeypatch.setattr(cli, "start_site", start)
    monkeypatch.setattr("os.cpu_count", lambda: 3)
    cli.start_sites(store)
    assert sorted(started) == [f"site-{number}" for number in range(10)]
    assert most == 3


def test_a_site_opens_no_port_but_its_own() -> None:
    unit = site.render_unit(tenant(), settings()).splitlines()
    assert [line for line in unit if line.startswith("SocketBind")] == [
        "SocketBindDeny=any",
        "SocketBindAllow=ipv4:tcp:20000",
    ]


def test_a_start_ends_with_the_first_answer_or_without_patience(monkeypatch: pytest.MonkeyPatch) -> None:
    commands: list[list[str]] = []
    monkeypatch.setattr(subprocess, "run", lambda command, check: commands.append(command))
    hosts = []

    class Site(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            hosts.append(self.headers["Host"])
            self.send_response(302)
            self.send_header("Location", "/elsewhere/")
            self.end_headers()

    server = HTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    there = tenant(port=server.server_port)
    cli.start_site(there, settings())
    assert hosts == ["my-podcast.staging.example.org"]
    server.shutdown()
    server.server_close()
    assert len(commands) == 1
    cli.start_site(there, settings(), patience=0.1)
    assert commands == [["systemctl", "start", "cast-tenant-my-podcast.service"]] * 2


def test_a_boot_starts_the_sites_through_the_command(cfg: CastTenantsConfig) -> None:
    ready = {f"test -e /srv/cast-tenants/{kind}": ["ready"] for kind in ("releases", "tools")}
    run = run_deploy_fake(deploy_cast_tenants, cfg, SECRETS, responses={**fakehost.LINUX, **ready})
    commands = "\n".join(run.executed_commands)
    start = run.upload("/etc/systemd/system/cast-tenants-start.service").decode()
    assert "ExecStart=/usr/local/sbin/cast-tenants start\n" in start
    assert "systemctl start --no-block cast-tenants.target\n" in start
    # Now the sites run, so the command only has to be there for the next boot.
    assert "systemctl enable cast-tenants-start.service" in commands
    assert "systemctl start cast-tenants-start.service" not in commands
    assert "WantedBy=cast-tenants.target\n" in site.render_unit(tenant(), settings()) + "\n"
    # A site from before leaves its old place in the boot.
    moved = run_deploy_fake(site.set_up, tenant(), settings(), SecretContent("A=b\n"), responses=_host(user=True))
    old = "/etc/systemd/system/multi-user.target.wants/cast-tenant-my-podcast.service"
    move = f"if test -L {old}; then systemctl reenable --quiet cast-tenant-my-podcast; fi"
    assert any(move in command for command in moved.executed_commands)


def _host(*, user: bool) -> dict[str, Any]:
    account = fakehost.system_account("cast-20000", "/srv/cast-tenants/sites/my-podcast", shell="/usr/sbin/nologin")
    return {**fakehost.LINUX, **(account if user else {})}


def test_names_of_two_sites_never_meet() -> None:
    slugs = ("demo", "import-demo", "demo-unlogged", "demo-headers", "demo-gzip", "unlogged-demo")
    sites = [tenant(slug=slug) for slug in slugs]
    units = [name for t in sites for name in (t.unit, t.import_unit)]
    assert len(set(units)) == len(units)
    for kind in ("routers", "middlewares", "services"):
        names = [n for t in sites for n in yaml.safe_load(site.render_route(t, settings()))["http"][kind]]
        assert len(set(names)) == len(names)


def test_set_up_runs_the_steps_in_order() -> None:
    run = run_deploy_fake(site.set_up, tenant(), settings(), SecretContent("A=b\n"), responses=_host(user=False))
    assert run.succeeded, run.error
    groups = list(dict.fromkeys(op.name.split(" | ")[1] for op in run.ops))
    assert groups == ["account", "database", "service", "address"]
    assert (str(site.env_path(tenant())), b"A=b\n") in run.secret_files
    setup = next(command for command in run.executed_commands if "setup_instance" in command)
    assert "runuser -u cast-20000" in setup
    assert "/etc/traefik/dynamic/cast-tenant-my-podcast.yml" in run.written_paths


def test_a_site_for_a_package_gets_neither_a_process_nor_an_address() -> None:
    env = SecretContent("A=b\n")
    run = run_deploy_fake(site.set_up_unopened, tenant(), settings(), env, responses=_host(user=False))
    assert run.succeeded, run.error
    assert list(dict.fromkeys(op.name.split(" | ")[1] for op in run.ops)) == ["account", "database"]
    stop = "systemctl stop cast-conversions-my-podcast.service 2>/dev/null || true"
    done = " ".join(run.uploaded_paths + run.executed_commands).replace(stop, "")
    assert "setup_instance" in done
    assert not [word for word in ("traefik", "systemctl", "/etc/systemd", "cast-parent") if word in done]


def test_take_down_removes_everything_and_refuses_customers() -> None:
    run = run_deploy_fake(site.take_down, tenant(), responses=_host(user=True))
    assert run.succeeded, run.error
    commands = "\n".join(run.executed_commands)
    for part in (
        "systemctl disable --now cast-tenant-my-podcast.service",
        "userdel cast-20000",
        "rm -rf --one-file-system -- /srv/cast-tenants/sites/my-podcast /srv/cast-tenants/packages/my-podcast",
        "rm -f -- /etc/cast-tenants/tenants/my-podcast.env",
    ):
        assert part in commands
    with pytest.raises(ValueError, match="only test sites"):
        run_deploy_fake(site.take_down, tenant(test=False), responses=_host(user=True))


# --- agent ---


class Queue(HTTPServer):
    """The management site's side of the interface."""

    def __init__(self, jobs: list[dict[str, Any]]) -> None:
        super().__init__(("127.0.0.1", 0), QueueHandler)
        self.jobs = jobs
        self.seen: list[tuple[str, str, Any]] = []
        self.answers: dict[str, int] = {}

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"


class QueueHandler(BaseHTTPRequestHandler):
    server: Queue

    def _answer(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.headers["Authorization"] != "Bearer token":
            self.send_response(401)
            self.end_headers()
            return
        if self.command == "GET":
            job = self.server.jobs.pop(0) if self.server.jobs else None
            self.send_response(200 if job else 204)
            self.end_headers()
            if job:
                self.wfile.write(json.dumps(job).encode())
            return
        self.server.seen.append((self.command, self.path, json.loads(body)))
        self.send_response(self.server.answers.get(self.command, 204))
        self.end_headers()

    do_GET = do_POST = do_PUT = _answer

    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.fixture
def queue() -> Iterator[Callable[..., Queue]]:
    servers: list[Queue] = []

    def start(*jobs: dict[str, Any]) -> Queue:
        httpd = Queue(list(jobs))
        servers.append(httpd)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        return httpd

    yield start
    for httpd in servers:
        httpd.shutdown()
        httpd.server_close()


def _command(*lines: dict[str, Any], tail: str = "") -> tuple[str, ...]:
    show = f"for line in {list(lines)!r}: print(json.dumps(line), flush=True)"
    script = f"import json, sys; job = json.load(sys.stdin)\n{show}\n{tail}"
    return (sys.executable, "-c", script)


@pytest.fixture
def desk(tmp_path: Path) -> agent.Desk:
    return agent.Desk(tmp_path / "desk", "https://example.org")


def test_the_agent_passes_steps_and_result_on(queue: Callable[..., Queue], desk: agent.Desk) -> None:
    httpd = queue(ORDER)
    step = {"name": "account", "state": "running"}
    done = {"success": True, "url": "https://my-podcast.staging.example.org/", "message": ""}
    command = _command(step, {"finish": done})

    agent.serve_orders(
        agent.Api(httpd.origin, "token"), desk, once=True, work=lambda api, job: agent.work(api, job, command=command)
    )

    assert httpd.seen == [("POST", "/agent/jobs/7/steps", step), ("PUT", "/agent/jobs/7/finish", done)]
    assert desk.orders() == []


def test_an_interrupted_order_goes_on_first(queue: Callable[..., Queue], desk: agent.Desk) -> None:
    httpd = queue({**ORDER, "id": 9})
    api = agent.Api(httpd.origin, "token")
    done: list[int] = []

    def stopped(_api: agent.Api, job: dict[str, Any]) -> None:
        assert desk.orders() == [9]
        raise SystemExit(143)

    with pytest.raises(SystemExit):
        agent.serve_orders(api, desk, work=stopped)
    assert (desk.directory / "9.json").stat().st_mode & 0o777 == 0o600

    httpd.jobs.append({**ORDER, "id": 10})
    agent.serve_orders(api, desk, once=True, work=lambda _api, job: done.append(job["id"]))
    assert done == [9, 10]
    # The first sign of life gives the order 15 new minutes on the site.
    assert httpd.seen == [("POST", "/agent/jobs/9/steps", {"name": "account", "state": "running"})]
    assert desk.orders() == []


@pytest.mark.parametrize("silence", [502, 200])
@pytest.mark.parametrize(("answer", "goes_on"), [(409, False), (404, False), (204, True)])
def test_an_interrupted_order_waits_for_the_word_of_the_site(
    queue: Callable[..., Queue], desk: agent.Desk, answer: int, goes_on: bool, silence: int
) -> None:
    httpd = queue()
    httpd.answers["POST"] = silence
    with pytest.raises(SystemExit), desk.hold(7, ORDER):
        raise SystemExit
    done: list[dict[str, Any]] = []
    api = agent.Api(httpd.origin, "token")
    with pytest.raises(SystemExit):
        agent.serve_orders(api, desk, once=True, work=lambda _, job: done.append(job))
    assert (done, desk.orders()) == ([], [7])

    def sleep(_seconds: float) -> None:
        httpd.answers["POST"] = answer
        if len(httpd.seen) > 2:  # no order any more
            raise SystemExit

    with pytest.raises(SystemExit):
        agent.serve_orders(api, desk, sleep=sleep, work=lambda _, job: done.append(job))
    assert done == ([ORDER] if goes_on else [])
    assert desk.orders() == []


def test_a_worker_waits_only_when_there_is_no_order(queue: Callable[..., Queue], desk: agent.Desk) -> None:
    httpd = queue(ORDER, {**ORDER, "id": 8})
    events: list[object] = []

    def sleep(seconds: float) -> None:
        events.append(seconds)
        raise SystemExit

    with pytest.raises(SystemExit):
        agent.serve_orders(
            agent.Api(httpd.origin, "token"), desk, sleep=sleep, work=lambda _, job: events.append(f"order {job['id']}")
        )
    assert events == ["order 7", "order 8", agent.POLL_SECONDS]


def test_two_workers_never_have_the_same_order(queue: Callable[..., Queue], desk: agent.Desk) -> None:
    """Also not when the site hands an order out again that the other one has just gone on with."""

    httpd = queue(ORDER)
    with desk.hold(7, ORDER):
        agent.serve_orders(agent.Api(httpd.origin, "token"), desk, once=True, work=lambda *_: pytest.fail("twice"))
        assert desk.orders() == [7]
    assert httpd.seen == []


def test_an_order_that_breaks_the_worker_is_left_to_the_site(desk: agent.Desk) -> None:
    with pytest.raises(BrokenPipeError), desk.hold(7, ORDER):
        raise BrokenPipeError
    assert desk.orders() == []
    desk.directory.joinpath("8.json").write_text('{"id": 8, "ki')
    with desk.hold(8) as job:
        assert job is None
    assert desk.orders() == []


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_two_workers_run_until_the_agent_is_stopped(tmp_path: Path) -> None:
    script = "import os, pathlib, sys, time; pathlib.Path(sys.argv[1], str(os.getpid())).touch(); time.sleep(60)"
    killed: list[int] = []
    deadline = time.monotonic() + 20

    def started() -> set[int]:
        return {int(path.name) for path in tmp_path.iterdir()}

    def sleep(_seconds: float) -> None:
        assert time.monotonic() < deadline
        time.sleep(0.01)
        if len(started()) == 2 and not killed:
            killed.append(min(started()))
            os.kill(killed[0], signal.SIGKILL)
        if len(started()) == 3:  # the killed one is replaced, and the other one went on
            assert [pid for pid in started() if not _alive(pid)] == killed
            raise SystemExit(143)

    with pytest.raises(SystemExit):
        agent.serve_side_by_side((sys.executable, "-c", script, str(tmp_path)), 2, sleep=sleep)
    assert len(started()) == 3
    assert not any(_alive(pid) for pid in started())


def test_a_stop_of_all_processes_leaves_the_orders_without_a_result(
    queue: Callable[..., Queue], tmp_path: Path
) -> None:
    """systemd signals the agent, its workers and their orders at the same time."""

    httpd = queue(ORDER, {**ORDER, "id": 8})
    (tmp_path / "token").write_text("token")
    program = tmp_path / "program.py"
    program.write_text(
        f"""
import os, pathlib, sys, time
from ops_deploy.services.cast_tenants import agent, cli

def run_order(store, text):
    cli.emit({{"name": "account", "state": "running"}})
    try:
        time.sleep(60)
    finally:
        time.sleep(0.5)
        pathlib.Path({str(tmp_path)!r}, f"cleaned-{{os.getpid()}}").touch()

cli.COMMAND = (sys.executable, __file__)
cli.run_order = run_order
agent.work.__kwdefaults__["command"] = (sys.executable, __file__, "run")
cli.DESK = pathlib.Path({str(tmp_path / "desk")!r})
raise SystemExit(cli.main())
"""
    )
    options = ("agent", "--url", httpd.origin, "--token-file", str(tmp_path / "token"))
    with subprocess.Popen([sys.executable, program, *options], start_new_session=True) as process:
        try:
            deadline = time.monotonic() + 30
            while len(httpd.seen) < 2 and time.monotonic() < deadline:
                time.sleep(0.05)
        finally:
            os.killpg(process.pid, signal.SIGTERM)
        assert process.wait(30) == 143
    assert sorted(path for _, path, _ in httpd.seen) == ["/agent/jobs/7/steps", "/agent/jobs/8/steps"]
    assert len(list(tmp_path.glob("cleaned-*"))) == 2
    assert agent.Desk(tmp_path / "desk", httpd.origin).orders() == [7, 8]
    assert agent.Desk(tmp_path / "desk", "https://example.org").orders() == []


def test_the_agent_starts_its_workers_with_its_own_options(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[tuple[Any, int]] = []

    def side_by_side(command: Any, workers: int) -> None:
        started.append((command, workers))
        raise SystemExit

    monkeypatch.setattr(cli, "serve_side_by_side", side_by_side)
    monkeypatch.setattr(signal, "signal", lambda *_: None)
    with pytest.raises(SystemExit):
        cli.main(["agent", "--url", "http://127.0.0.1:1"])
    assert started == [((*agent.COMMAND, "agent", "--url", "http://127.0.0.1:1", "--workers=1"), 2)]


def test_a_crashed_run_is_reported(queue: Callable[..., Queue]) -> None:
    httpd = queue()
    agent.work(agent.Api(httpd.origin, "token"), ORDER, command=_command(tail="raise SystemExit(1)"))
    assert httpd.seen == [("PUT", "/agent/jobs/7/finish", agent.CRASHED)]


def test_a_silent_step_keeps_the_job(queue: Callable[..., Queue]) -> None:
    httpd = queue()
    step = {"name": "episodes", "state": "running", "current": 1, "total": 2}
    command = _command(step, tail="import time; time.sleep(0.6)")
    agent.work(agent.Api(httpd.origin, "token"), ORDER, command=command, renew=0.1)
    steps = [body for method, _, body in httpd.seen if method == "POST"]
    assert len(steps) >= 2
    assert all(body == step for body in steps)


def test_the_agent_stops_when_the_job_is_gone(queue: Callable[..., Queue]) -> None:
    httpd = queue()
    httpd.answers["POST"] = 409
    command = _command({"name": "account", "state": "running"}, tail="import time; time.sleep(60)")
    agent.work(agent.Api(httpd.origin, "token"), ORDER, command=command)
    assert [method for method, _, _ in httpd.seen] == ["POST"]


def test_the_result_is_sent_again_when_the_site_is_away(queue: Callable[..., Queue]) -> None:
    httpd = queue()
    httpd.answers["PUT"] = 502
    waits: list[float] = []
    agent.work(agent.Api(httpd.origin, "token"), ORDER, command=_command(), sleep=waits.append)
    assert waits == list(agent.FINISH_WAITS)
    assert len(httpd.seen) == len(waits) + 1


def test_a_wrong_token_is_an_error_that_does_not_show_it(queue: Callable[..., Queue]) -> None:
    api = agent.Api(queue(ORDER).origin, "wrong-secret")
    with pytest.raises(agent.ApiError) as caught:
        api.next_job()
    assert caught.value.status == 401
    assert "wrong-secret" not in f"{caught.value} {api!r}"


@pytest.mark.parametrize(
    "url", ["http://example.org", "https://example.org/", "https://u:p@example.org", "ftp://example.org", "example.org"]
)
def test_the_token_travels_only_over_https(url: str) -> None:
    with pytest.raises(ValueError, match="agent's address"):
        check_agent_url(url)
    assert check_agent_url("http://127.0.0.1:8000")


# --- the host deploy ---


@pytest.fixture
def cfg(tmp_path: Path) -> CastTenantsConfig:
    return CastTenantsConfig(
        source=SourceDir(path=tmp_path, commit="a" * 40),
        tool=SourceDir(path=tmp_path, commit="b" * 40),
        domain="staging.example.org",
        agent_url="https://example.org",
        secrets=SecretRef("secrets/fixture.yml"),
    )


SECRETS = SecretValues(SecretRef("secrets/fixture.yml"), {"agent_token": "fixture-token", "login_public_key": KEY})


def test_host_deploy(cfg: CastTenantsConfig) -> None:
    ready = {f"test -e /srv/cast-tenants/{kind}": ["ready"] for kind in ("releases", "tools")}
    run = run_deploy_fake(deploy_cast_tenants, cfg, SECRETS, responses={**fakehost.LINUX, **ready})
    assert run.succeeded, run.error
    assert ("/etc/cast-tenants/agent-token", b"fixture-token\n") in run.secret_files
    written = HostSettings.model_validate_json(run.upload("/etc/cast-tenants/config.json"))
    assert (written.release, written.tool) == ("a" * 40, "b" * 40)
    wrapper = run.upload("/usr/local/sbin/cast-tenants").decode()
    assert f"/srv/cast-tenants/tools/{'b' * 40}/.venv/bin/python -m ops_deploy.services.cast_tenants" in wrapper
    assert "fixture-token" not in "\n".join(run.executed_commands)
    commands = "\n".join(run.executed_commands)
    assert "/usr/local/sbin/cast-tenants update" in commands
    # A site that cannot be updated ends the deploy, so the agent comes first.
    assert commands.index("cast-tenants-agent.service") < commands.index("cast-tenants update")
    # A complete release is never built again.
    assert "uv sync" not in commands


MARK, RESTART = "/etc/cast-tenants/agent-restart", "systemctl restart cast-tenants-agent.service"


def test_the_agent_restarts_although_an_earlier_deploy_has_written_its_files(cfg: CastTenantsConfig) -> None:
    """It stopped between them and the restart. Now nothing the agent reads differs any more."""

    ready = {f"test -e /srv/cast-tenants/{kind}": ["ready"] for kind in ("releases", "tools")}
    known = {**fakehost.LINUX, **ready, **fakehost.service("cast-tenants-agent.service")}
    first = run_deploy_fake(deploy_cast_tenants, cfg, SECRETS, responses={**known, "sysctl -w": {"success": False}})
    assert not first.succeeded
    commands = first.executed_commands
    assert RESTART not in commands
    # Said before the first of the files changes.
    assert commands.index(f"touch {MARK}") < next(i for i, line in enumerate(commands) if "agent-token" in line)
    assert not [line for line in commands if f"rm -f {MARK}" in line]

    config, unit = "/etc/cast-tenants/config.json", "/etc/systemd/system/cast-tenants-agent.service"
    whole = run_deploy_fake(deploy_cast_tenants, cfg, SECRETS, responses=known)
    same = {
        **known,
        **fakehost.directory("/etc/cast-tenants"),
        **fakehost.directory("/etc/systemd/system"),
        **fakehost.directory("/usr/local/sbin"),
        **fakehost.file(config, whole.upload(config).decode()),
        **fakehost.file(unit, whole.upload(unit).decode()),
        **fakehost.file("/etc/cast-tenants/agent-token", "fixture-token\n", mode="-rw-------"),
        **fakehost.file(str(COMMAND), whole.upload(str(COMMAND)).decode(), mode="-rwxr-xr-x"),
    }
    for left, restarts in (("", 0), ("owed", 1)):
        run = run_deploy_fake(deploy_cast_tenants, cfg, SECRETS, responses={f"test -e {MARK}": [left], **same})
        assert run.succeeded, run.error
        assert not {config, unit, str(COMMAND), "/etc/cast-tenants/agent-token"} & set(run.written_paths)
        assert run.executed_commands.count(RESTART) == restarts
        # Gone only when the process is that of this tool.
        gone = [line for line in run.executed_commands if f"rm -f {MARK}" in line]
        assert len(gone) == restarts
        assert all(f"/srv/cast-tenants/tools/{'b' * 40}/" in line for line in gone)


def test_host_deploy_serves_the_status_with_a_password(cfg: CastTenantsConfig) -> None:
    endpoint = {"port": 9115, "bind": "100.64.0.9", "httpd_rust_version": "0.1.3", "httpd_rust_sha256": "c" * 64}
    with_status = CastTenantsConfig.model_validate({**cfg.model_dump(), "status": endpoint})
    ready = {f"test -e /srv/cast-tenants/{kind}": ["ready"] for kind in ("releases", "tools")}
    secrets = SecretValues(SecretRef("secrets/fixture.yml"), {**SECRETS, "endpoint_password": "fixture-password"})
    run = run_deploy_fake(deploy_cast_tenants, with_status, secrets, responses={**fakehost.LINUX, **ready})
    assert run.succeeded, run.error
    unit = run.upload("/etc/systemd/system/cast-tenants-status-endpoint.service").decode()
    assert "json-file --bind 100.64.0.9 --port 9115 --path /.well-known/cast-tenants" in unit
    limits = [line for line in unit.splitlines() if line.startswith("IPAddress")]
    assert limits == ["IPAddressDeny=any", "IPAddressAllow=localhost", "IPAddressAllow=100.64.0.0/10"]
    assert "fixture-password" not in "\n".join([unit, *run.executed_commands])

    without = run_deploy_fake(deploy_cast_tenants, with_status, SECRETS, responses={**fakehost.LINUX, **ready})
    assert not without.succeeded


def test_host_deploy_prepares_backup_and_status(cfg: CastTenantsConfig) -> None:
    ready = {f"test -e /srv/cast-tenants/{kind}": ["ready"] for kind in ("releases", "tools")}
    run = run_deploy_fake(deploy_cast_tenants, cfg, SECRETS, responses={**fakehost.LINUX, **ready})
    units = {
        name: run.upload(f"/etc/systemd/system/cast-tenants-{name}").decode()
        for name in ("snapshot.service", "status.service", "status.timer")
    }
    assert "ExecStart=/usr/local/sbin/cast-tenants snapshot\n" in units["snapshot.service"]
    assert "SuccessExitStatus=3\n" in units["snapshot.service"]
    assert "ExecStart=/usr/local/sbin/cast-tenants status\n" in units["status.service"]
    assert "OnUnitActiveSec=300s\n" in units["status.timer"]


def test_what_a_restore_leaves_behind_goes_after_a_day(cfg: CastTenantsConfig) -> None:
    """An upload whose restore never began, because the connection broke, and what a killed restore has left."""

    ready = {f"test -e /srv/cast-tenants/{kind}": ["ready"] for kind in ("releases", "tools")}
    run = run_deploy_fake(deploy_cast_tenants, cfg, SECRETS, responses={**fakehost.LINUX, **ready})
    rules = run.upload("/etc/tmpfiles.d/cast-tenants.conf").decode().splitlines()
    assert f"e {backup.INCOMING} - - - 1d" in rules
    # As ``take_in`` names it.
    assert f"e {backup.INCOMING.parent}/.restoring-* - - - 1d" in rules


def test_host_deploy_publishes_every_minute(cfg: CastTenantsConfig) -> None:
    ready = {f"test -e /srv/cast-tenants/{kind}": ["ready"] for kind in ("releases", "tools")}
    run = run_deploy_fake(deploy_cast_tenants, cfg, SECRETS, responses={**fakehost.LINUX, **ready})
    unit = "/etc/systemd/system/cast-tenants-publish"
    assert "ExecStart=/usr/local/sbin/cast-tenants publish\n" in run.upload(f"{unit}.service").decode()
    assert "OnCalendar=minutely\n" in run.upload(f"{unit}.timer").decode()
    commands = "\n".join(run.executed_commands)
    # The new timer runs before a site that cannot be updated ends the deploy.
    assert commands.index("cast-tenants-publish.timer") < commands.index("cast-tenants update")


def test_host_deploy_reports_its_sites_every_five_minutes(cfg: CastTenantsConfig) -> None:
    ready = {f"test -e /srv/cast-tenants/{kind}": ["ready"] for kind in ("releases", "tools")}
    run = run_deploy_fake(deploy_cast_tenants, cfg, SECRETS, responses={**fakehost.LINUX, **ready})
    unit = "/etc/systemd/system/cast-tenants-report"
    assert f"ExecStart={COMMAND} report\n" in run.upload(f"{unit}.service").decode()
    assert "OnCalendar=*:2/5\n" in run.upload(f"{unit}.timer").decode()


def test_the_only_key_on_a_command_line_is_no_key() -> None:
    # What the exception in test_become_environment_secrets.py stands for.
    source = (Path(cli.__file__).parent / "deploy.py").read_text()
    assert source.count("SECRET_KEY") == source.count("DJANGO_SECRET_KEY=unused ") == 2


def test_host_deploy_refuses_another_directory(cfg: CastTenantsConfig) -> None:
    with pytest.raises(ConfigValidationError):
        CastTenantsConfig.model_validate({**cfg.model_dump(), "site_path": "/srv/other"})
