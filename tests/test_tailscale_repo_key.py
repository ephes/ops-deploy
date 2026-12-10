import io
import os
import stat
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from tests import stubs
from tests.infra_host_cli import invoke

script = import_module("ops_deploy.infra.files.tailscale_repo_key")
URL = "https://keys.invalid/test"


@pytest.fixture
def key_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(script.os, "geteuid", lambda: 0)
    stubs.install(
        tmp_path / "gpg",
        """#!/bin/sh
[ "$*" = '--no-options --batch --homedir /dev/null --no-keyring --trust-model always --no-auto-check-trustdb --show-keys --with-colons' ] || exit 2
IFS= read -r body
[ "$body" = incomplete ] && { echo "pub:fixture"; exit 0; }
[ "$body" = fixture ] || exit 1
printf 'pub:fixture\nfpr:fixture\n'
""",  # noqa: E501
    )
    return tmp_path.resolve() / "repo.gpg"


def test_key_rotation_and_second_apply(
    key_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    key_path.write_bytes(b"old")
    payload = {"path": str(key_path), "url": URL}
    fetch = Mock(side_effect=lambda *a, **kw: io.BytesIO(b"fixture\n"))
    monkeypatch.setattr(script.urllib.request, "urlopen", fetch)
    chown = Mock()
    monkeypatch.setattr(script.os, "chown", chown)
    # Keep real metadata validation and file reads, model the root ownership of the installed key.
    existing = script.existing

    def root_owned(path: Path) -> tuple[SimpleNamespace, bytes]:
        info, body = existing(path)
        return SimpleNamespace(st_mode=info.st_mode, st_uid=0, st_gid=0), body

    monkeypatch.setattr(script, "existing", root_owned)
    assert invoke(script, "check", payload, monkeypatch, capsys) == "pending"
    assert key_path.read_bytes() == b"old"
    old_inode = key_path.stat().st_ino
    assert invoke(script, "apply", payload, monkeypatch, capsys) == "current"
    installed = key_path.stat()
    assert installed.st_ino != old_inode
    assert key_path.read_bytes() == b"fixture\n"
    assert stat.S_IMODE(installed.st_mode) == 0o644
    assert invoke(script, "check", payload, monkeypatch, capsys) == "current"
    assert invoke(script, "apply", payload, monkeypatch, capsys) == "current"
    assert key_path.stat().st_ino == installed.st_ino
    chown.assert_called_once()
    assert chown.call_args.args[1:] == (0, 0)
    assert fetch.call_args_list == [call(URL, timeout=30)] * 4


@pytest.mark.parametrize("failure", ["http", "parser", "incomplete", "oversize"])
def test_failed_refresh_preserves_key(
    failure: str, key_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    key_path.write_bytes(b"previous")
    before = key_path.stat()
    response = (
        Mock(side_effect=OSError())
        if failure == "http"
        else Mock(return_value=io.BytesIO(b"x" * (script.LIMIT + 1) if failure == "oversize" else failure.encode()))
    )
    monkeypatch.setattr(script.urllib.request, "urlopen", response)
    reason = {
        "http": "refresh failed",
        "parser": "upstream repository key is invalid",
        "incomplete": "upstream repository key is invalid",
        "oversize": "size is invalid",
    }
    with pytest.raises(script.Refused, match=reason[failure]):
        invoke(script, "apply", {"path": str(key_path), "url": URL}, monkeypatch, capsys)
    assert key_path.read_bytes() == b"previous"
    assert os.path.samestat(before, key_path.stat())
