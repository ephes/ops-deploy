"""Calendar edits and their permissions against an in-memory CalDAV resource."""

from types import ModuleType
from typing import Any

import pytest

from ops_deploy.services.openclaw import layout
from tests.test_openclaw_golden import role_variables


@pytest.fixture
def handler() -> ModuleType:
    files = layout.feature_files(role_variables("production"))
    script = next(f for f in files if f.path.endswith("/calendar-caldav/handler.py"))
    module = ModuleType("calendar_handler")
    exec(compile(script.content, script.path, "exec"), module.__dict__)
    return module


@pytest.fixture
def config() -> dict[str, Any]:
    return {
        "timezone": "UTC",
        "request_timeout_seconds": 5,
        "title_max_chars": 160,
        "default_duration_minutes": 30,
        "calendars": {
            "work": {
                "url": "https://example.invalid/cal/work/",
                "write": True,
                "display_name": "Work",
                "username": "tester",
                "password": "fixture",
            }
        },
    }


def test_time_edits_preserve_summary(
    handler: ModuleType, config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    summary = 'SUMMARY;ALTREP="http://example.invalid/a;b":' + r"Team\, Planning\; C:\\new\n" + "\r\n\t" + "Ä" * 24
    location = r"LOCATION:Room\, 2\; West\\Wing"
    body = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "BEGIN:VEVENT",
            "UID:event",
            "DTSTART:20261210T090000Z",
            summary,
            location,
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]
    ).encode()
    calls = []

    def request(method: str, url: str, **kwargs: Any) -> tuple[int, bytes, dict[str, str]]:
        nonlocal body
        assert url == "https://example.invalid/cal/work/event.ics"
        calls.append(method)
        if method == "GET":
            return 200, body, {"etag": '"version"'}
        assert method == "PUT"
        assert kwargs["headers"]["If-Match"] == '"version"'
        body = kwargs["body"]
        return 204, b"", {}

    monkeypatch.setattr(handler, "_caldav_request_with_headers", request)
    event_id = handler._build_event_id("work", "/cal/work/event.ics")
    expected = r"Team, Planning; C:\new " + "Ä" * 24
    for hour in ("10", "11"):
        result = handler._edit_event(
            config=config, event_id=event_id, title=None, duration=None, start=f"2026-12-10T{hour}:00"
        )
        assert f"Title: {expected}" in result
        assert (summary + "\r\n").encode() in body
        assert f"DTSTART:20261210T{hour}0000Z".encode() in body
    assert calls == ["GET", "PUT"] * 2
    (event,) = handler._extract_events_from_ical(
        ical_text=body.decode(),
        calendar_id="work",
        display_name="Work",
        resource_href="/cal/work/event.ics",
        timezone_name="UTC",
        title_max_chars=160,
        location_max_chars=160,
    )
    row = handler._format_event_row(event, "UTC")
    assert expected in row
    assert r"Room, 2; West\Wing" in row


def test_time_edit_keeps_bytes_and_folded_boundaries(
    handler: ModuleType, config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # A producer may fold anywhere, also inside BEGIN/END:VEVENT and inside a UTF-8 sequence.
    split = "Ä".encode()
    lines = [
        b"BEGIN:VCALENDAR",
        b"BEGIN:VEV\r\n ENT",
        b"UID:series",
        b"DTSTART:20261210T090000Z",
        b"SUMMARY:Caf" + split[:1] + b"\r\n " + split[1:] + b" Weekly",
        b"END:VEV\r\n ENT",
        b"BEGIN:VEVENT",
        b"UID:series",
        b"RECURRENCE-ID:20261217T090000Z",
        b"DTSTART:20261217T100000Z",
        b"SUMMARY:Exception",
        b"END:VEVENT",
        b"END:VCALENDAR",
        b"",
    ]
    original = b"\r\n".join(lines)
    body = original

    def request(method: str, url: str, **kwargs: Any) -> tuple[int, bytes, dict[str, str]]:
        nonlocal body
        if method == "GET":
            return 200, body, {}
        body = kwargs["body"]
        return 204, b"", {}

    monkeypatch.setattr(handler, "_caldav_request_with_headers", request)
    event_id = handler._build_event_id("work", "/cal/work/event.ics")
    result = handler._edit_event(config=config, event_id=event_id, title=None, duration=None, start="2026-12-10T10:00")
    assert "Title: CafÄ Weekly" in result
    first, second = body.split(b"RECURRENCE-ID", 1)
    assert b"DTSTART:20261210T100000Z" in first
    assert b"SUMMARY:Caf" + split[:1] + b"\r\n " + split[1:] + b" Weekly" in first
    assert b"DTSTART:20261217T100000Z" in second
    assert b"SUMMARY:Exception" in second


def test_text_round_trip_and_octet_folding(handler: ModuleType) -> None:
    value = "Ä" * 38 + ",;\\n\nend"
    folded = handler._fold_ical_line("SUMMARY:" + handler._escape_ical_text(value))
    physical = folded.split("\r\n")
    assert len(physical) == 2
    assert physical[1].startswith(" ")
    assert all(len(line.encode()) <= 75 for line in physical)
    (line,) = handler._unfold_ical_lines(folded)
    assert handler._unescape_ical_text(handler._parse_property_line(line)[2]) == value
    assert handler._parse_property_line('SUMMARY;ALTREP="http://x/a;b":one:two') == (
        "SUMMARY",
        {"ALTREP": "http://x/a;b"},
        "one:two",
    )


@pytest.mark.parametrize(
    ("command", "writable", "href", "confirm", "message"),
    [
        ("delete", True, "/cal/work/x", False, "--confirm"),
        ("edit", True, "/cal/elsewhere/x", True, "does not belong"),
        ("edit", False, "/cal/work/x", True, "Write access denied"),
        ("create", False, "/cal/work/x", True, "Write access denied"),
        ("delete", False, "/cal/work/x", True, "Write access denied"),
    ],
)
def test_write_guards(
    handler: ModuleType,
    config: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    writable: bool,
    href: str,
    confirm: bool,
    message: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(handler, "_caldav_request_with_headers", lambda **kw: pytest.fail("unexpected HTTP"))
    config["calendars"]["work"]["write"] = writable
    event_id = handler._build_event_id("work", href)
    if command == "create":
        argv = ["create", "--calendar", "work", "--title", "New", "--start", "2026-12-10T09:00"]
    elif command == "edit":
        argv = ["edit", event_id, "--duration", "30"]
    else:
        argv = ["delete", event_id]
        if confirm:
            argv.append("--confirm")
    monkeypatch.setattr(handler.sys, "argv", ["handler.py", *argv])
    monkeypatch.setattr(handler, "_load_config", lambda _: config)
    assert handler.main() != 0
    captured = capsys.readouterr()
    assert message in captured.out + captured.err
