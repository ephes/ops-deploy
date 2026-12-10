"""``scripts/affected_tests.py`` (``just test-changed``) on this tree: its rules, and failing open.

It keeps its parse cache in ``~/.cache/ops-deploy`` (keyed by file size and mtime), here as in use.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "affected_tests.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("affected_tests", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


AT = _load()
SWEEPS = set(AT.ALWAYS)


def select(*paths: str) -> set[str] | None:
    selected: set[str] | None = AT.select(paths)
    return selected


def test_a_test_file_selects_itself_and_the_sweeps() -> None:
    assert select("tests/test_toy.py") == {"tests/test_toy.py", *SWEEPS}


def test_a_module_selects_the_test_files_that_import_it_directly_or_not() -> None:
    selected = select("src/ops_deploy/services/thermal_monitoring/fan_control.py")
    assert selected is not None
    # test_drive_fan_control imports it only through tests/drive_fan_control_fixtures.py.
    assert {"tests/test_fan_control.py", "tests/test_drive_fan_control.py"} <= selected
    assert {*SWEEPS, *AT.SOURCE_SWEEPS} <= selected
    assert "tests/test_toy.py" not in selected


def test_a_host_script_selects_the_tests_of_its_package_and_those_naming_it() -> None:
    selected = select("src/ops_deploy/services/thermal_monitoring/files/drive_fan_control.py")
    assert selected is not None
    assert {"tests/test_drive_fan_control.py", "tests/test_fan_control.py"} <= selected


def test_a_data_file_under_tests_selects_the_tests_that_name_it() -> None:
    selected = select("tests/golden/toy.conf")
    assert selected is not None
    assert "tests/test_toy.py" in selected


@pytest.mark.parametrize(
    "path",
    [
        "src/ops_deploy/core/config.py",
        "src/ops_deploy/ops/__init__.py",
        "src/ops_deploy/helpers/systemd.py",
        "src/ops_deploy/base/hostname.py",
        "src/ops_deploy/testing/__init__.py",
        "tests/conftest.py",
        "tests/fakehost.py",
        "pyproject.toml",
        "uv.lock",
        "justfile",
        # Built at run time: spelled out here, this file would name it and so select itself.
        "/".join(["somewhere", "-".join(["new", "and", "unknown"]) + ".cfg"]),
    ],
)
def test_core_widely_used_project_and_unmappable_files_select_the_whole_suite(path: str) -> None:
    assert select(path) is None


def test_documentation_no_module_names_runs_only_the_sweeps() -> None:
    assert select("/".join(["docs", "-".join(["never", "named"]) + ".md"])) == SWEEPS


def test_the_sweeps_exist() -> None:
    for test in (*AT.ALWAYS, *AT.SOURCE_SWEEPS):
        assert (ROOT / test).is_file(), test


def test_the_command_line_prints_the_selection_and_explains_it() -> None:
    done = subprocess.run(
        [sys.executable, str(SCRIPT), "--explain", "tests/test_toy.py"], capture_output=True, text=True, check=True
    )
    assert done.stdout.split() == sorted({"tests/test_toy.py", *SWEEPS})
    assert "tests/test_toy.py: test file: itself" in done.stderr


def test_cli_selects_the_slice_and_local_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))

    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

    script = repo / "scripts" / SCRIPT.name
    script.parent.mkdir()
    script.write_bytes(SCRIPT.read_bytes())
    tests = repo / "tests"
    tests.mkdir()

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(script), *args], capture_output=True, text=True, cwd=repo)

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    for name in ("committed", "staged", "unstaged"):
        (tests / f"test_{name}.py").touch()
    git("add", ".")
    git("commit", "-qm", "Base")
    base = git("rev-parse", "HEAD")
    (tests / "test_committed.py").write_text("# changed\n")
    git("commit", "-qam", "Slice")
    assert run("--base", base).stdout.splitlines() == ["tests/test_committed.py"]
    clean = run("--base", "HEAD")
    assert (clean.returncode, clean.stdout.strip()) == (0, "NONE")

    (tests / "test_staged.py").write_text("# staged\n")
    git("add", "tests/test_staged.py")
    (tests / "test_unstaged.py").write_text("# unstaged\n")
    (tests / "test_untracked.py").touch()
    local = ["tests/test_staged.py", "tests/test_unstaged.py", "tests/test_untracked.py"]
    assert run().stdout.splitlines() == local
    assert run("--base", base).stdout.splitlines() == ["tests/test_committed.py", *local]

    # Stored decomposed, reported precomposed by Git on macOS: still the same file.
    decomposed = tests / "test_cafe\u0301.py"
    decomposed.touch()
    unicode_change = run().stdout.splitlines()
    assert "ALL" not in unicode_change
    assert len(unicode_change) == len(local) + 1
    decomposed.unlink()

    invalid = run("--base", "missing-revision")
    assert invalid.returncode != 0
    assert invalid.stderr
    assert not invalid.stdout
    git("mv", "tests/test_committed.py", "tests/test_renamed.py")
    git("commit", "-qm", "Rename")
    renamed = run("--base", base, "--explain")
    assert (renamed.returncode, renamed.stdout.strip()) == (0, "ALL")
    assert "tests/test_committed.py: missing" in renamed.stderr
    renamed_base = git("rev-parse", "HEAD")
    # A case-only rename: a case-insensitive file system still finds the old spelling.
    git("mv", "tests/test_renamed.py", "tests/test_Renamed.py")
    git("commit", "-qm", "Rename case")
    case_only = run("--base", renamed_base, "--explain")
    assert (case_only.returncode, case_only.stdout.strip()) == (0, "ALL")
    assert "tests/test_renamed.py: missing" in case_only.stderr
    (tests / "test_Renamed.py").unlink()
    assert run().stdout.strip() == "ALL"
    assert run("tests/test_Renamed.py").stdout.strip() == "ALL"


@pytest.mark.parametrize(
    "damage",
    ["nested", "files-list", "wrong-key", "mapping", "short", "extra", "name", "mtime", "size", "string", "mixed"],
)
def test_selection_recovers_from_cache_damage(tmp_path: Path, damage: str, capsys: pytest.CaptureFixture[str]) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    helper = tests / "support.py"
    helper.touch()
    consumer = tests / "test_consumer.py"
    consumer.write_text("from . import support")
    cache_path = tmp_path / "cache.json"
    changed = "tests/support.py"

    def run() -> tuple[tuple[str, str], list[Path]]:
        selector = _load()
        with (
            patch.multiple(selector, ROOT=tmp_path, SRC=tmp_path / "src", TESTS=tests, CACHE=cache_path),
            patch.object(selector, "_targets", wraps=selector._targets) as parse,
        ):
            assert selector.main(["--explain", changed]) == 0
        out, err = capsys.readouterr()
        return (out, err), [call.args[1] for call in parse.call_args_list]

    cold, parsed = run()
    assert cold == ("tests/test_consumer.py\n", f"{changed}: imported by 1 test files\n")
    assert set(parsed) == {helper, consumer}
    pristine = cache_path.read_text()
    cache = json.loads(pristine)
    files = cache["files"]
    entry = files[str(consumer)]
    if damage in {"files-list", "nested"}:
        cache["files"] = []
    elif damage == "wrong-key":
        files[consumer.name] = files.pop(str(consumer))
    else:
        name, mtime, size, targets = entry
        files[str(consumer)] = {
            "mapping": {},
            "short": entry[:3],
            "extra": [*entry, None],
            "name": ["another.module", mtime, size, targets],
            "mtime": [name, str(mtime), size, targets],
            "size": [name, mtime, float(size), targets],
            "string": [name, mtime, size, targets[-1]],
            "mixed": [name, mtime, size, [*targets, None]],
        }[damage]
    cache_path.write_text(json.dumps(cache))
    # The decoder's nesting limit varies between Python versions.
    with patch.object(json, "loads", side_effect=RecursionError) if damage == "nested" else nullcontext():
        recovered, parsed = run()
    assert recovered == cold
    assert set(parsed) == ({helper, consumer} if damage in {"files-list", "nested"} else {consumer})
    assert cache_path.read_text() == pristine
    assert run() == (cold, [])


def test_a_module_that_does_not_parse_selects_the_whole_suite(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "support.py").touch()
    consumer = tests / "test_consumer.py"
    consumer.write_text("from . import support\ndef broken(:\n")
    cache_path = tmp_path / "cache.json"
    stat = consumer.stat()
    # A version 2 cache could hold the record of a file that did not parse, its imports missing.
    legacy = ["tests.test_consumer", stat.st_mtime_ns, stat.st_size, []]
    cache_path.write_text(json.dumps({"version": 2, "files": {str(consumer): legacy}}))

    def run(*paths: str) -> tuple[str, str]:
        selector = _load()
        with patch.multiple(selector, ROOT=tmp_path, SRC=tmp_path / "src", TESTS=tests, CACHE=cache_path):
            assert selector.main(["--explain", "tests/support.py", *paths]) == 0
        return capsys.readouterr()

    # Recovery from the legacy cache, the repeat run, and a path that selects the whole suite on its own.
    for paths in ((), (), ("unmapped.txt",)):
        (tmp_path / "unmapped.txt").touch()
        out, err = run(*paths)
        assert out == "ALL\n"
        assert "\ntests/test_consumer.py:2: " in err  # The message wording varies between Python versions.
        assert err.endswith(": does not parse, imports unknown: whole suite\n")
        assert str(consumer) not in json.loads(cache_path.read_text())["files"]


def test_a_whole_suite_path_does_not_parse_the_modules(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    selector = _load()
    with patch.object(selector, "imports", side_effect=AssertionError("parsed")):
        assert selector.main(["pyproject.toml"]) == 0
    assert capsys.readouterr().out == "ALL\n"
