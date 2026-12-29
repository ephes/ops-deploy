"""Which member names an Echoport runner extracts from a backup archive.

Two dots inside a file name (``media/a..b.jpg``, a Paperless title with an
ellipsis) are ordinary; only a ``..`` path component is path traversal. A
check for the characters anywhere in the name refuses the whole archive at
restore time, the database included, while every backup reports success.
"""

from __future__ import annotations

import io
import re
import tarfile
from importlib.resources import files
from pathlib import Path

import pytest

from ops_deploy.services._echoport_runner.render import PACKAGE, runner_templates
from tests.echoport_runner_data import INPUTS
from tests.test_echoport_runner_fresh_install import load_runner


def _source(template: str) -> str:
    """The template with its includes."""
    folder = files(PACKAGE).joinpath("templates")
    text = folder.joinpath(template).read_text()
    return re.sub(r"\{% include '([^']+)' %\}", lambda match: folder.joinpath(match[1]).read_text(), text)


# One runner per template that extracts with the shared shape of safe_extract_tarball.
RUNNERS = {
    spec["template"]: name
    for name, spec in sorted(INPUTS.items(), reverse=True)
    if "\ndef safe_extract_tarball(" in _source(spec["template"])
}
FILES = {"db_backup.sqlite3": b"database", "media/a..b.jpg": b"image", "media/..hidden/c...pdf": b"document"}


def _archive(path: Path, members: dict[str, bytes], links: dict[str, str] | None = None) -> Path:
    with tarfile.open(path, "w:gz") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        for name, target in (links or {}).items():
            info = tarfile.TarInfo(name)
            info.type, info.linkname = tarfile.SYMTYPE, target
            tar.addfile(info)
    return path


def test_no_template_searches_a_member_name_for_two_dots() -> None:
    assert len(RUNNERS) >= 18
    for template in runner_templates():
        assert '".." in member.name:' not in _source(template), template


@pytest.mark.parametrize("template", sorted(RUNNERS))
def test_two_dots_in_a_file_name_are_extracted(template: str, tmp_path: Path) -> None:
    runner = load_runner(RUNNERS[template])
    dest = tmp_path / "extracted"
    dest.mkdir()

    runner.safe_extract_tarball(_archive(tmp_path / "x.tar.gz", FILES), dest)

    assert {str(p.relative_to(dest)): p.read_bytes() for p in dest.rglob("*") if p.is_file()} == FILES


@pytest.mark.parametrize("name", ["../evil", "media/../../evil", "media/../evil", "/evil"])
@pytest.mark.parametrize("template", sorted(RUNNERS))
def test_a_traversal_is_refused_before_anything_is_extracted(template: str, name: str, tmp_path: Path) -> None:
    runner = load_runner(RUNNERS[template])
    dest = tmp_path / "extracted"
    dest.mkdir()

    with pytest.raises(ValueError, match=r"path traversal|absolute path|escapes extraction root"):
        runner.safe_extract_tarball(_archive(tmp_path / "x.tar.gz", {**FILES, name: b"evil"}), dest)

    assert list(dest.iterdir()) == []
    assert not (tmp_path / "evil").exists()


@pytest.mark.parametrize("template", sorted(RUNNERS))
def test_the_second_check_refuses_a_name_that_resolves_outside(template: str, tmp_path: Path) -> None:
    """A link already in the target leads out without any `..` in the member name."""
    runner = load_runner(RUNNERS[template])
    dest, outside = tmp_path / "extracted", tmp_path / "outside"
    dest.mkdir()
    outside.mkdir()
    (dest / "media").symlink_to(outside)

    with pytest.raises(ValueError, match="escapes"):
        runner.safe_extract_tarball(_archive(tmp_path / "x.tar.gz", {"media/a..b.jpg": b"evil"}), dest)

    assert list(outside.iterdir()) == []
