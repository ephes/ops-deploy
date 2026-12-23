"""``app.preload``: gunicorn's configuration file, run here with stand-ins for gunicorn, Django and Sentry."""

from __future__ import annotations

import gc
import logging
import os
import signal
import socket
import sys
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from ops_deploy.core import ConfigValidationError, SecretValues
from ops_deploy.services.django_site import AppSpec, DjangoSiteConfig, deploy_django_site
from ops_deploy.services.django_site.render import render
from ops_deploy.testing import RecordingRsyncRunner, run_deploy_fake
from tests.django_site_fixtures import FQDN, converged, site_config, values
from tests.marina_fixtures import make_source

CONFIG = "/etc/ops-deploy/marina-gunicorn.py"


def preloading(tmp_path: Path, *paths: str) -> DjangoSiteConfig:
    app = AppSpec(settings_module="config.settings.production", port=10019, python="3.13", preload=paths)
    return site_config(make_source(tmp_path), app=app)


class Site:
    """Stands in for the arbiter, the Django site and the Sentry SDK of one parent process."""

    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.calls: list[dict[str, Any]] = []
        self.logged: list[str] = []
        self.closed = 0
        self.client: object = "the site's client"
        self.muted: list[bool] = []
        self.answer: Any = "200 OK"
        self.log = types.SimpleNamespace(info=self.note, warning=self.note)
        self.app = types.SimpleNamespace(wsgi=lambda: self.wsgi)
        self.LISTENERS: list[socket.socket] = []
        self.systemd = False

    def note(self, text: str, *args: object) -> None:
        self.logged.append(text % args)

    def set_client(self, client: object) -> None:
        self.client = client

    def wsgi(self, environ: dict[str, Any], start_response: Any) -> list[bytes]:
        self.calls.append(environ)
        self.muted.append(self.client is None and not logging.getLogger("django.request").isEnabledFor(logging.ERROR))
        if isinstance(self.answer, Exception):
            raise self.answer
        start_response(self.answer, [])
        return [b"page"]

    def close_all(self) -> None:
        self.closed += 1


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    config: dict[str, Any] = {}
    exec(render("gunicorn.py.j2", preloading(tmp_path, "/", "/caf%C3%A9/")), config)
    site = Site(config)
    monkeypatch.setitem(sys.modules, "sentry_sdk", types.SimpleNamespace(get_global_scope=lambda: site))
    monkeypatch.setitem(sys.modules, "django", types.ModuleType("django"))
    monkeypatch.setitem(sys.modules, "django.db", types.SimpleNamespace(connections=site))
    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
    yield site
    gc.enable()
    gc.unfreeze()
    logging.disable(logging.NOTSET)


def test_the_parent_warms_up_without_sentry_and_error_mail(site: Site) -> None:
    assert not gc.isenabled()

    site.config["when_ready"](site)

    assert [call["PATH_INFO"] for call in site.calls] == ["/", "/caf\xc3\xa9/"] * 2
    # As Traefik would ask, so the site neither refuses the host nor redirects to HTTPS.
    asked = {(call["HTTP_HOST"], call["HTTP_X_FORWARDED_PROTO"], call["wsgi.url_scheme"]) for call in site.calls}
    assert asked == {(FQDN, "https", "https")}
    assert all(site.muted)
    assert site.client == "the site's client"
    assert logging.getLogger("django.request").isEnabledFor(logging.ERROR)
    assert site.closed == 1
    # The workers inherit the state of the garbage collector.
    assert gc.isenabled()
    assert gc.get_freeze_count() > 0
    assert site.logged[-1].endswith("/ 200, /caf%C3%A9/ 200")


@pytest.mark.parametrize(
    ("answer", "logged"),
    [("500 Internal Server Error", "/ 500, /caf%C3%A9/ 500"), (OSError(), "/ OSError, /caf%C3%A9/ OSError")],
)
def test_a_failing_page_does_not_stop_the_site(site: Site, answer: Any, logged: str) -> None:
    site.answer = answer

    site.config["when_ready"](site)

    assert site.logged[-1].endswith(logged)
    assert site.closed == 1
    assert site.client == "the site's client"


def test_a_failure_of_the_first_round_is_reported(site: Site) -> None:
    answers = iter(["503 Service Unavailable", "200 OK", "200 OK", "200 OK"])
    plain = site.wsgi

    def recovering(environ: dict[str, Any], start_response: Any) -> list[bytes]:
        site.answer = next(answers)
        return plain(environ, start_response)

    site.app = types.SimpleNamespace(wsgi=lambda: recovering)

    site.config["when_ready"](site)

    assert site.logged[-1].endswith("/ 503 then 200, /caf%C3%A9/ 200")


def test_a_site_that_does_not_load_stops_the_start(site: Site) -> None:
    def broken() -> None:
        raise ImportError("no such module")

    site.app = types.SimpleNamespace(wsgi=broken)

    with pytest.raises(ImportError):
        site.config["when_ready"](site)


def test_systemd_gets_the_open_port(site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)  # the path of a Unix socket must be short
    with (
        socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as systemd,
        socket.create_server(("127.0.0.1", 0)) as port,
    ):
        systemd.bind("notify")
        systemd.settimeout(5)
        monkeypatch.setenv("NOTIFY_SOCKET", "notify")
        site.LISTENERS = [port]

        site.config["when_ready"](site)

        message, fds, _, _ = socket.recv_fds(systemd, 100, 2)
        assert message == b"FDSTORE=1"
        with socket.socket(fileno=fds[0]) as kept:
            assert kept.getsockname() == port.getsockname()


def test_no_connection_of_a_page_reaches_the_workers(site: Site) -> None:
    with socket.create_server(("127.0.0.1", 0)) as s3:
        opened: list[socket.socket] = []
        plain = site.wsgi

        def page(environ: dict[str, Any], start_response: Any) -> list[bytes]:
            opened.append(socket.create_connection(s3.getsockname()))
            return plain(environ, start_response)

        site.app = types.SimpleNamespace(wsgi=lambda: page)

        site.config["when_ready"](site)

        assert len(opened) == 4
        for connection in opened:
            peer, _ = s3.accept()
            with peer, connection:
                peer.settimeout(5)
                assert peer.recv(1) == b""  # closed
        assert s3.getsockname()  # opened before: untouched


def test_a_port_that_came_from_systemd_is_not_stored_again(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as systemd:
        systemd.bind("notify")
        systemd.setblocking(False)
        monkeypatch.setenv("NOTIFY_SOCKET", "notify")
        site.systemd = True

        site.config["when_ready"](site)

        with pytest.raises(BlockingIOError):
            systemd.recv(100)


def test_a_connection_from_loading_the_site_is_closed_too(site: Site) -> None:
    with socket.create_server(("127.0.0.1", 0)) as s3:
        opened: list[socket.socket] = []

        def load() -> Any:
            opened.append(socket.create_connection(s3.getsockname()))
            return site.wsgi

        site.app = types.SimpleNamespace(wsgi=load)

        site.config["when_ready"](site)

        peer, _ = s3.accept()
        with peer, opened[0]:
            peer.settimeout(5)
            assert peer.recv(1) == b""


def test_a_reload_becomes_a_restart(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: killed.append((pid, sig)))

    site.config["on_reload"](site)

    assert killed == [(os.getpid(), signal.SIGTERM)]


def test_the_launcher_and_the_unit_follow_the_switch(tmp_path: Path) -> None:
    on, off = preloading(tmp_path, "/"), preloading(tmp_path)

    assert f"/gunicorn \\\n  -c {CONFIG} \\\n  -w 4 \\\n" in render("gunicorn.sh.j2", on)
    assert "\nNotifyAccess=main\nFileDescriptorStoreMax=1\n" in render("unit.service.j2", on)
    assert " -c " not in render("gunicorn.sh.j2", off)
    assert "FileDescriptorStoreMax" not in render("unit.service.j2", off)
    assert "FileDescriptorStoreMax" not in render("unit.service.j2", on, frontend_unit=True)


def test_switching_it_on_writes_the_configuration_before_the_one_restart(tmp_path: Path) -> None:
    on, off = preloading(tmp_path, "/"), preloading(tmp_path)
    secrets: SecretValues = values(off)

    run = run_deploy_fake(
        deploy_django_site, on, secrets, rsync=RecordingRsyncRunner(), responses=converged(off, secrets)
    )

    assert run.succeeded, run.error
    names = [
        next(i for i, name in enumerate(run.changed_ops) if name.endswith(end))
        for end in (f"Write {CONFIG}", "Write gunicorn.sh", "Restart marina.service")
    ]
    assert names == sorted(names)


@pytest.mark.parametrize("path", ["blog/", '/"', "/a b", "/x\n"])
def test_paths_are_plain(tmp_path: Path, path: str) -> None:
    with pytest.raises((ValueError, ConfigValidationError)):
        preloading(tmp_path, path)
