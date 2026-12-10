"""The size-cap script counts only code lines and enforces the cap."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "size_cap.py"


@pytest.fixture(scope="module")
def size_cap() -> ModuleType:
    spec = importlib.util.spec_from_file_location("size_cap", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_counts_code_but_not_docstrings_comments_or_blanks(size_cap: ModuleType) -> None:
    source = '''"""Module docstring
spanning two lines."""

# a comment
import os  # trailing comment


class A:
    """Class docstring."""

    def f(self) -> str:
        """Function docstring."""
        text = """not a docstring
        but code"""
        return text
'''
    # import, class, def, the two-line string assignment, return
    assert size_cap.code_lines(source) == 6


def test_code_after_a_docstring_on_the_same_line_counts(size_cap: ModuleType) -> None:
    assert size_cap.code_lines('def f():\n    """docs"""; return 1\n') == 2
    assert size_cap.code_lines('def f(): """docs"""; return 1\n') == 1


def test_parenthesized_and_concatenated_docstrings_are_free(size_cap: ModuleType) -> None:
    assert size_cap.code_lines('"""a""" """b"""\n') == 0
    assert size_cap.code_lines('(\n    "a"\n    "b"\n)\nx = 1\n') == 1


def test_non_ascii_docstring_keeps_code_after_it(size_cap: ModuleType) -> None:
    assert size_cap.code_lines('"éééééééééé"; x = 1\n') == 1


def test_current_tree_is_under_the_cap(size_cap: ModuleType, capsys: pytest.CaptureFixture[str]) -> None:
    assert size_cap.main([]) == 0
    assert "total" in capsys.readouterr().out


def test_exceeding_the_cap_fails(size_cap: ModuleType, capsys: pytest.CaptureFixture[str]) -> None:
    assert size_cap.main(["--cap", "10"]) == 1
    assert "size cap exceeded" in capsys.readouterr().err


def test_file_contributions_at_and_above_cap(
    size_cap: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(size_cap, "PACKAGE", tmp_path)
    files = {
        "helpers/b.py": 50,
        "core/a.py": 50,
        "ops/nested/big.py": 1570,
        "core/c.py": 20,
        "ops/d.py": 10,
        "ops/empty.py": 0,
    }
    for name, count in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('"""Documentation."""\n# comment\n' + "x = 1\n" * count)

    assert size_cap.main(["--files"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    summary, ranking = captured.out.split("File contributions to the total (code lines):\n")
    assert "1700 code lines (cap 1700)" in summary
    rows = [line.split() for line in ranking.splitlines()]
    assert [(int(count), name) for count, name in rows] == [
        (1570, "ops/nested/big.py"),
        (50, "core/a.py"),
        (50, "helpers/b.py"),
        (20, "core/c.py"),
        (10, "ops/d.py"),
        (0, "ops/empty.py"),
    ]

    (tmp_path / "ops/d.py").write_text("x = 1\n" * 11)
    assert size_cap.main([]) == 1
    captured = capsys.readouterr()
    assert "1701 code lines (cap 1700)" in captured.out
    assert "size cap exceeded by 1 code lines" in captured.err
    assert [line.split()[1] for line in captured.err.splitlines()[2:]] == [name for _, name in rows[:5]]
