"""route.cert_domains pins the certificate's names; setting it changes the router (a new ACME order)."""

from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from pydantic import ValidationError

from ops_deploy.services.django_site import Route
from ops_deploy.services.django_site.render import render
from tests.test_django_site_postgres import config

RULE = "Host(`pod.example.com`) || Host(`www.pod.example.com`)"


def _routers(tmp_path: Path, **options: Any) -> dict[str, Any]:
    route = Route(fqdn="pod.example.com", host_rule=RULE, public_reason="Public site", **options)
    parsed = cast(dict[str, Any], yaml.safe_load(render("route.traefik.yml.j2", config(tmp_path, route=route))))
    return cast(dict[str, Any], parsed["http"]["routers"])


@pytest.mark.parametrize("wagtail", [True, False])
def test_cert_domains_render_on_every_tls_router(tmp_path: Path, wagtail: bool) -> None:
    routers = _routers(tmp_path, wagtail=wagtail, cert_domains=("pod.example.com", "www.pod.example.com"))
    tls = [r["tls"] for r in routers.values() if "tls" in r]
    assert tls
    for entry in tls:
        assert entry["domains"] == [{"main": "pod.example.com", "sans": ["www.pod.example.com"]}]


@pytest.mark.parametrize("wagtail", [True, False])
def test_without_cert_domains_nothing_changes(tmp_path: Path, wagtail: bool) -> None:
    for router in _routers(tmp_path, wagtail=wagtail).values():
        assert "domains" not in router.get("tls", {})


def test_a_single_name_has_no_sans(tmp_path: Path) -> None:
    routers = _routers(tmp_path, wagtail=True, cert_domains=("pod.example.com",))
    assert all(r["tls"]["domains"] == [{"main": "pod.example.com"}] for r in routers.values() if "tls" in r)


@pytest.mark.parametrize(
    ("route", "message"),
    [
        ({"cert_domains": ("other.example.com",)}, "not in the HTTPS rule"),
        ({"cert_domains": ("pod.example.com", "pod.example.com")}, "repeat"),
        ({"cert_domains": ("pod.example.com", "POD.example.com")}, "repeat"),
        ({"cert_domains": ("pod.example.com",), "cert_resolver": ""}, "cert_resolver"),
    ],
)
def test_cert_domains_are_checked(route: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        Route(fqdn="pod.example.com", host_rule=RULE, public_reason="Public site", wagtail=True, **route)
