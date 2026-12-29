"""The shared stub cache (``tests/stubs.py``) notices a stub that was written in place."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests import stubs

STUB = "#!/bin/sh\nexit 0\n"


@pytest.fixture(autouse=True)
def _own_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "cache").mkdir()
    monkeypatch.setattr(stubs, "_cache", tmp_path / "cache")


def test_equal_stubs_share_a_file_and_may_be_replaced(tmp_path: Path) -> None:
    first, second = stubs.install(tmp_path / "a", STUB), stubs.install(tmp_path / "b", STUB)
    assert first.samefile(second)
    stubs.install(first, "#!/bin/sh\nexit 1\n")
    first.unlink()
    first.write_text("anything")
    assert stubs.install(tmp_path / "c", STUB).read_text() == second.read_text() == STUB


@pytest.mark.parametrize("content", [STUB, "#!/bin/sh\nexit 1\n"], ids=["same", "other"])
def test_a_write_in_place_fails_the_next_install(tmp_path: Path, content: str) -> None:
    stubs.install(tmp_path / "a", STUB).write_text(content)
    with pytest.raises(RuntimeError, match="written in place"):
        stubs.install(tmp_path / "b", STUB)
