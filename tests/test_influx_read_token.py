"""Run the deployed -c program against a temporary token file and synthetic Influx responses."""

import grp
import io
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from http.client import HTTPMessage
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

SCRIPT = Path(__file__).parents[1] / "src/ops_deploy/services/obs_daily/files/influx_read_token.py"
OLD = "fixture-existing-credential"
NEW = "fixture-replacement-credential"


def auth(ident: str, token: str, description: str = "daily") -> dict[str, Any]:
    return dict(
        id=ident,
        token=token,
        description=description,
        status="active",
        userID="user-id",
        userName="operator",
        permissions=["read:orgs/org-id/buckets/bucket-id"],
    )


class Influx:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.auths = [auth("old", OLD)]
        self.denied: set[str] = set()
        self.broad: set[str] = set()
        self.chown = Mock()
        self.deleted: list[tuple[str, str]] = []

    def install(self) -> None:
        self.path.write_text(OLD + "\nold\n")
        self.path.chmod(0o640)

    def cli(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert args[:4] == ["docker", "exec", "influx-test", "influx"]
        assert args[-1] == "--json"
        command = args[4:-1]
        value: Any
        if command == ["bucket", "list", "--org", "ops", "--name", "metrics"]:
            value = [dict(id="bucket-id", name="metrics", orgID="org-id")]
        elif command == ["auth", "list"]:
            value = self.auths
        elif command == ["auth", "create", "--org", "ops", "--read-bucket", "bucket-id", "--description", "daily"]:
            value = auth("new", NEW)
            self.auths.append(value)
        else:
            assert command[:3] == ["auth", "delete", "--id"]
            assert len(command) == 4
            ident = command[3]
            self.deleted.append((ident, self.path.read_text()))
            value = next(a for a in self.auths if a["id"] == ident)
            self.auths.remove(value)
        return subprocess.CompletedProcess(args, 0, json.dumps(value), "")

    def http(self, req: urllib.request.Request, timeout: int) -> io.BytesIO:
        token = req.get_header("Authorization")
        assert token in ("Token " + OLD, "Token " + NEW)
        assert token is not None
        token = token.removeprefix("Token ")
        if req.get_method() == "POST":
            assert req.full_url == "http://influx.invalid/api/v2/query?org=ops"
            assert isinstance(req.data, bytes)
            assert b'from(bucket: "metrics")' in req.data
            if token in self.denied:
                raise urllib.error.HTTPError(req.full_url, 401, "unauthorized", HTTPMessage(), None)
            return io.BytesIO(b"query result")
        assert req.full_url == "http://influx.invalid/api/v2/authorizations"
        return io.BytesIO(json.dumps({"authorizations": self.auths if token in self.broad else []}).encode())

    def run(self, mode: str, patch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> str:
        # Keep real modes, fsync, rename and locking. Model root ownership in the private temp hierarchy.
        lstat = os.lstat

        def metadata(path: str) -> os.stat_result:
            st = lstat(path)
            fields = list(st)
            fields[4:6] = [0, 123]
            if path != str(self.path):
                fields[0] = st.st_mode & ~0o022
            return os.stat_result(fields)

        scope: dict[str, Any] = {}
        with patch.context() as m:
            m.setattr(
                sys,
                "argv",
                [
                    "-c",
                    mode,
                    "http://influx.invalid",
                    "ops",
                    "metrics",
                    "influx-test",
                    str(self.path),
                    "daily-readers",
                    "daily",
                ],
            )
            m.setattr(os, "lstat", metadata)
            m.setattr(os, "chown", self.chown)
            m.setattr(grp, "getgrnam", {"daily-readers": SimpleNamespace(gr_gid=123)}.__getitem__)
            m.setattr(urllib.request, "urlopen", self.http)
            m.setattr(subprocess, "run", self.cli)
            try:
                exec(compile(SCRIPT.read_bytes(), str(SCRIPT), "exec"), scope)
            except SystemExit as exc:
                if exc.code != 0:
                    print(exc.code, file=sys.stderr)
            finally:
                if "lock_fd" in scope:
                    os.close(scope["lock_fd"])
        out, err = capsys.readouterr()
        assert all(token not in out + err for token in (OLD, NEW))
        if err:
            assert not out
            raise RuntimeError(err.strip())
        return out


@pytest.fixture
def influx(tmp_path: Path) -> Influx:
    return Influx(tmp_path / "credential")


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("missing", "missing"),
        ("denied", "missing"),
        ("healthy", "present"),
        ("mode", "stale"),
        ("operator", "stale"),
        ("stray", "stale"),
        ("wrong-id", "stale"),
        ("write", "stale"),
        ("other-bucket", "stale"),
    ],
)
def test_check(
    influx: Influx, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], scenario: str, expected: str
) -> None:
    if scenario != "missing":
        influx.install()
    if scenario == "denied":
        influx.denied.add(OLD)
    elif scenario == "mode":
        influx.path.chmod(0o600)
    elif scenario == "operator":
        influx.broad.add(OLD)
    elif scenario == "stray":
        influx.auths.append(auth("extra", "fixture-extra"))
    elif scenario == "wrong-id":
        influx.auths[0]["id"] = "other"
    elif scenario == "write":
        influx.auths[0]["permissions"].append("write:orgs/org-id/buckets/bucket-id")
    elif scenario == "other-bucket":
        influx.auths[0]["permissions"].append("read:orgs/org-id/buckets/other-bucket-id")
    assert influx.run("check", monkeypatch, capsys) == expected + "\n"


def test_keep_and_clean(influx: Influx, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    influx.install()
    influx.path.chmod(0o600)
    influx.auths.extend([auth("stray", "fixture-extra"), auth("other", "fixture-other", "foreign")])
    assert influx.run("ensure", monkeypatch, capsys) == "present\n"
    influx.chown.assert_called_once_with(str(influx.path), 0, 123)
    assert influx.path.stat().st_mode & 0o777 == 0o640
    assert influx.deleted == [("stray", OLD + "\nold\n")]
    assert [a["id"] for a in influx.auths] == ["old", "other"]


def test_rotate_unbound_token(
    influx: Influx, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    influx.install()
    influx.auths[0]["token"] = "fixture-mismatch"
    influx.auths.append(auth("other", "fixture-other", "foreign"))
    assert influx.run("ensure", monkeypatch, capsys) == "created\n"
    # The replacement is handed to root and the reader group before it is installed.
    (tmp, uid, gid), _ = influx.chown.call_args
    assert tmp.startswith(str(influx.path) + ".")
    assert tmp.endswith(".tmp")
    assert (uid, gid) == (0, 123)
    assert influx.deleted == [("old", NEW + "\nnew\n")]
    assert influx.path.read_text() == NEW + "\nnew\n"
    assert influx.path.stat().st_mode & 0o777 == 0o640
    assert [a["id"] for a in influx.auths] == ["other", "new"]


@pytest.mark.parametrize("too_broad", [False, True])
def test_failed_replacement(
    influx: Influx, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], too_broad: bool
) -> None:
    influx.install()
    influx.denied.add(OLD)
    (influx.broad if too_broad else influx.denied).add(NEW)
    with pytest.raises(RuntimeError, match="the new read-only InfluxDB token cannot query metrics"):
        influx.run("ensure", monkeypatch, capsys)
    assert influx.deleted == [("new", OLD + "\nold\n")]
    assert [a["id"] for a in influx.auths] == ["old"]
    assert influx.path.read_text() == OLD + "\nold\n"
    assert list(influx.path.parent.glob("*.tmp")) == []


def test_hashed_tokens(influx: Influx, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    influx.install()
    influx.auths[0]["token"] = ""
    assert influx.run("check", monkeypatch, capsys) == "stale\n"
    with pytest.raises(RuntimeError, match="InfluxDB lists authorizations without their tokens"):
        influx.run("ensure", monkeypatch, capsys)
    assert [a["id"] for a in influx.auths] == ["old"]
    assert influx.path.read_text() == OLD + "\nold\n"
