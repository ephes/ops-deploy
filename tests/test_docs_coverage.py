"""Every service package is documented on a page in the navigation, and every service page is in it.

A package under ``src/ops_deploy/services/`` (private ones, ``_name``, excepted) is documented on
``docs/services/<package>.md``, or, for a package that shares a page with others, on the page
:data:`SHARED_PAGES` names, which must name the package. That page must be in ``mkdocs.yml``'s ``nav``.
Every ``docs/services/*.md`` must be in the ``nav`` too: ``mkdocs build --strict`` builds a page left
out of it without a warning, so nobody would find it.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SERVICES = ROOT / "src" / "ops_deploy" / "services"
DOCS = ROOT / "docs"
MKDOCS = ROOT / "mkdocs.yml"

# Packages without a page of their own: package -> the page (relative to docs/) that documents it.
SHARED_PAGES: dict[str, str] = {
    "dns_metrics_endpoint": "services/metrics_endpoints.md",
    "metrics_endpoint": "services/metrics_endpoints.md",
    "torrent_vpn_metrics_endpoint": "services/metrics_endpoints.md",
    "mastodon_upgrade": "index.md",  # "Mastodon incident upgrade"
    "navidrome": "services/media-backup-restore.md",  # and services/media-removal.md
    "samba_share": "services/fractal_storage_services.md",
    "samba_timemachine": "services/fractal_storage_services.md",
    "sanoid": "services/fractal_storage_services.md",
}


def service_packages(services: Path) -> list[str]:
    """The public service packages: directories with an ``__init__.py`` and no leading underscore."""

    return sorted(path.parent.name for path in services.glob("*/__init__.py") if not path.parent.name.startswith("_"))


def nav_pages(nav: Any) -> set[str]:
    """Every page path (relative to docs/) in an mkdocs ``nav`` value."""

    if isinstance(nav, str):
        return {nav}
    if isinstance(nav, list):
        return set().union(*(nav_pages(item) for item in nav))
    if isinstance(nav, dict):
        return set().union(*(nav_pages(value) for value in nav.values()))
    return set()


def load_nav(mkdocs: Path) -> set[str]:
    config = yaml.safe_load(mkdocs.read_text(encoding="utf-8"))
    return nav_pages(config["nav"])


def undocumented(services: Path, docs: Path, nav: set[str], shared: dict[str, str]) -> list[str]:
    """One line per service package without its page in the navigation (a shared page must name it)."""

    problems: list[str] = []
    for package in service_packages(services):
        page = shared.get(package, f"services/{package}.md")
        if not (docs / page).is_file():
            problems.append(f"{package}: no page docs/{page}")
        elif page not in nav:
            problems.append(f"{package}: docs/{page} is not in the mkdocs.yml nav")
        elif package in shared and not re.search(
            rf"(?<![\w-]){re.escape(package)}(?![\w-])", (docs / page).read_text(encoding="utf-8")
        ):
            problems.append(f"{package}: docs/{page} does not name it")
    return problems


def pages_outside_nav(docs: Path, nav: set[str]) -> list[str]:
    """``docs/services/*.md`` pages the navigation does not list."""

    return sorted(
        f"docs/{page}"
        for page in (f"services/{path.name}" for path in (docs / "services").glob("*.md"))
        if page not in nav
    )


def test_every_service_package_has_a_page_in_the_nav() -> None:
    assert undocumented(SERVICES, DOCS, load_nav(MKDOCS), SHARED_PAGES) == []


def test_every_service_page_is_in_the_nav() -> None:
    assert pages_outside_nav(DOCS, load_nav(MKDOCS)) == []


@pytest.mark.parametrize("package", sorted(SHARED_PAGES))
def test_shared_page_entries_are_current(package: str) -> None:
    # A stale entry would hide a package that later gets its own page, or outlive a removed one.
    assert (SERVICES / package / "__init__.py").is_file(), f"{package} is no service package any more"
    assert not (DOCS / "services" / f"{package}.md").is_file(), f"{package} has its own page now"


def _tree(tmp_path: Path, packages: list[str], pages: list[str]) -> tuple[Path, Path]:
    services = tmp_path / "services"
    docs = tmp_path / "docs"
    (docs / "services").mkdir(parents=True)
    for package in packages:
        (services / package).mkdir(parents=True)
        (services / package / "__init__.py").write_text("", encoding="utf-8")
    for page in pages:
        (docs / page).write_text(f"# {Path(page).stem}\n", encoding="utf-8")
    return services, docs


def test_a_service_without_a_page_is_reported(tmp_path: Path) -> None:
    services, docs = _tree(tmp_path, ["documented", "dummy", "_private"], ["services/documented.md"])
    assert undocumented(services, docs, {"services/documented.md"}, {}) == ["dummy: no page docs/services/dummy.md"]


def test_a_page_missing_from_the_nav_is_reported(tmp_path: Path) -> None:
    services, docs = _tree(tmp_path, ["dummy"], ["services/dummy.md"])
    assert undocumented(services, docs, set(), {}) == ["dummy: docs/services/dummy.md is not in the mkdocs.yml nav"]
    assert pages_outside_nav(docs, set()) == ["docs/services/dummy.md"]


def test_a_shared_page_must_name_the_package(tmp_path: Path) -> None:
    services, docs = _tree(tmp_path, ["dummy_a", "dummy_b"], ["services/shared.md"])
    (docs / "services" / "shared.md").write_text("# Shared\n\n`dummy_a` and `dummy_ab`.\n", encoding="utf-8")
    shared = {"dummy_a": "services/shared.md", "dummy_b": "services/shared.md"}
    assert undocumented(services, docs, {"services/shared.md"}, shared) == [
        "dummy_b: docs/services/shared.md does not name it"
    ]


def test_nav_pages_walks_nested_sections() -> None:
    nav = ["index.md", {"Home": "home.md"}, {"Services": [{"a": "services/a.md"}, {"B": [{"b": "services/b.md"}]}]}]
    assert nav_pages(nav) == {"index.md", "home.md", "services/a.md", "services/b.md"}
