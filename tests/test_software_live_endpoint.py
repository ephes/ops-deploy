"""Original uri status, anonymous realm and rolling observation comparison rules."""

from __future__ import annotations

import importlib.util
from collections.abc import Iterator
from typing import Any

import pytest

from ops_deploy.services.software_live.common import RESOURCE


@pytest.fixture
def endpoint() -> Any:
    spec = importlib.util.spec_from_file_location(
        "fixture_software_endpoint", str(RESOURCE.joinpath("files/endpoint_check.py"))
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def responses(status: int = 200) -> list[tuple[int, dict[str, str], dict[str, Any]]]:
    body = {"host": "fixture", "summary": {"fresh": True}, "meta": {"age_seconds": 4, "max_age_seconds": 1800}}
    return [
        (401, {"WWW-Authenticate": 'Basic realm="software-live"'}, {"error": "unauthorized"}),
        (200, {}, body),
        (status, {}, {**body, "meta": {"age_seconds": 5, "max_age_seconds": 1800}}),
        (200, {}, {**body, "host": "new-observation"}),
    ]


def test_shadow_accepts_matching_before_body_with_only_age_difference(
    endpoint: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    iterator = iter(responses())
    monkeypatch.setattr(endpoint, "fetch", lambda *_args: next(iterator))
    endpoint.shadow("production", "shadow", "fixture:password")


@pytest.mark.parametrize("status", [401, 500, 503])
def test_shadow_rejects_error_status_even_with_matching_json(
    endpoint: Any, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    iterator = iter(responses(status))
    monkeypatch.setattr(endpoint, "fetch", lambda *_args: next(iterator))
    with pytest.raises(SystemExit, match="does not answer"):
        endpoint.shadow("production", "shadow", "fixture:password")


def test_shadow_rejects_extra_meta_field(endpoint: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    values = responses()
    values[2][2]["meta"]["unexpected"] = True
    iterator = iter(values)
    monkeypatch.setattr(endpoint, "fetch", lambda *_args: next(iterator))
    with pytest.raises(SystemExit, match="does not answer"):
        endpoint.shadow("production", "shadow", "fixture:password")


def observation() -> dict[str, Any]:
    return {
        "schema_version": 2,
        "host": "fixture",
        "summary": {"fresh": True},
        "os": {"observed": True},
        "postgresql": {"observed": True},
    }


def test_verify_accepts_observed_host(endpoint: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    replies: Iterator[tuple[int, dict[str, str], object]] = iter([(401, {}, None), (200, {}, observation())])
    monkeypatch.setattr(endpoint, "fetch", lambda *_args: next(replies))
    endpoint.verify("production", "fixture", "fixture:password")


@pytest.mark.parametrize(
    ("key", "invalid"),
    [
        ("schema_version", 2.0),
        ("schema_version", "2"),
        ("host", "other"),
        ("host", ["fixture"]),
        ("summary", {"fresh": "false"}),
        ("os", {"observed": "false"}),
        ("postgresql", {"observed": "false"}),
        ("summary", {"fresh": 1}),
        ("os", {"observed": False}),
        ("postgresql", {}),
        ("summary", "fresh"),
        ("os", ["observed"]),
        ("postgresql", True),
    ],
)
def test_verify_rejects_invalid_evidence(
    endpoint: Any, monkeypatch: pytest.MonkeyPatch, key: str, invalid: object
) -> None:
    replies: Iterator[tuple[int, dict[str, str], object]] = iter(
        [(401, {}, None), (200, {}, {**observation(), key: invalid})]
    )
    monkeypatch.setattr(endpoint, "fetch", lambda *_args: next(replies))
    with pytest.raises(SystemExit, match=key):
        endpoint.verify("production", "fixture", "fixture:password")


@pytest.mark.parametrize("index", [1, 2, 3], ids=["before", "shadow", "after"])
@pytest.mark.parametrize(
    "meta",
    [
        None,
        [],
        {"max_age_seconds": 1800},
        {"age_seconds": 1},
        {"age_seconds": "4", "max_age_seconds": 1800},
        {"age_seconds": False, "max_age_seconds": 1800},
        {"age_seconds": float("inf"), "max_age_seconds": 1800},
        {"age_seconds": 4, "max_age_seconds": 1800.0},
        {"age_seconds": 4, "max_age_seconds": True},
        {"age_seconds": 4, "max_age_seconds": 0},
    ],
)
def test_shadow_requires_valid_meta_in_each_response(
    endpoint: Any, monkeypatch: pytest.MonkeyPatch, index: int, meta: object
) -> None:
    values = responses()
    values[index][2]["meta"] = meta
    iterator = iter(values)
    monkeypatch.setattr(endpoint, "fetch", lambda *_args: next(iterator))
    with pytest.raises(SystemExit, match="does not answer"):
        endpoint.shadow("production", "shadow", "fixture:password")


def test_shadow_accepts_observation_collected_between_requests(endpoint: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    values = responses()
    for entry, generated_at in zip(values[1:], (1000, 1100, 1100), strict=True):
        entry[2]["host"] = "fixture"
        entry[2]["generated_at_epoch"] = generated_at
    values[2][2]["meta"]["age_seconds"] = 0.125
    iterator = iter(values)
    monkeypatch.setattr(endpoint, "fetch", lambda *_args: next(iterator))
    endpoint.shadow("production", "shadow", "fixture:password")


def test_shadow_distinguishes_boolean_observation_from_number(endpoint: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    values = responses()
    for entry in values[1:]:
        entry[2]["postgresql"] = {"observed": True}
    values[2][2]["postgresql"]["observed"] = 1
    iterator = iter(values)
    monkeypatch.setattr(endpoint, "fetch", lambda *_args: next(iterator))
    with pytest.raises(SystemExit, match="does not answer"):
        endpoint.shadow("production", "shadow", "fixture:password")
