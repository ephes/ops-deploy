"""Call a standalone host script with the controller's JSON stdin protocol."""

import io
import json
from collections.abc import Mapping
from types import ModuleType, SimpleNamespace

import pytest


def invoke(
    script: ModuleType,
    action: str,
    payload: Mapping[str, object],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> str:
    monkeypatch.setattr(script, "sys", SimpleNamespace(argv=["host", action], stdin=io.StringIO(json.dumps(payload))))
    script.main()
    return capsys.readouterr().out.strip()
