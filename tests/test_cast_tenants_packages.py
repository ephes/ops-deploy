"""cast_tenants: a whole site as one file, for its owner, for an operator and into a new site."""

from __future__ import annotations

import base64
import hashlib
import http.client
import importlib.util
import io
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import zipfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import ops_deploy
from ops_deploy.services.cast_tenants import backup, cli, packages, publish, site
from ops_deploy.services.cast_tenants.agent import CRASHED
from ops_deploy.services.cast_tenants.config import CastTenantsConfig, Tenant
from ops_deploy.services.cast_tenants.deploy import deploy_cast_tenants
from ops_deploy.testing import run_deploy_fake
from tests import fakehost
from tests.test_cast_tenants import SECRETS, _no_lock, cfg, host, order, settings, store, tenant
from tests.test_cast_tenants_backup import World, world

__all__ = ["cfg", "host", "store", "world"]  # fixtures

SLUG = "my-podcast"
SCRIPT = Path(ops_deploy.__file__).parent / "services/cast_tenants/files/send_package.py"
PRIVATE = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
PUBLIC = base64.b64encode(PRIVATE.public_key().public_bytes_raw()).decode()
HOST = f"{SLUG}.staging.example.org"
ADDRESS = f"https://{HOST}/pdcst-export/"
CONTENT = bytes(range(256)) * 5000


# --- the service that sends the file ---


def token(key: Ed25519PrivateKey = PRIVATE, **changes: Any) -> str:
    """As the management site makes it (its pdcst/podcasts/login.py)."""

    now = int(time.time())
    claims = {"aud": ADDRESS, "export": 7, "iat": now, "exp": now + 3600, **changes}
    claims = {name: value for name, value in claims.items() if value is not None}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=")
    return b".".join([payload, base64.urlsafe_b64encode(key.sign(payload)).rstrip(b"=")]).decode()


class Sender:
    def __init__(self, root: Path, script: ModuleType) -> None:
        self.folder = root / "packages" / SLUG
        self.folder.mkdir(parents=True)
        self.file = self.folder / "7.zip"
        self.file.write_bytes(CONTENT)
        self.script = script
        listener = socket.create_server(("127.0.0.1", 0))
        self.port = listener.getsockname()[1]
        self.server = script.serve(listener)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def ask(
        self,
        text: str | None,
        *,
        method: str = "GET",
        host: str = HOST,
        path: str = "/pdcst-export/",
        **headers: str,
    ) -> tuple[http.client.HTTPResponse, bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        query = "" if text is None else f"?token={text}"
        names = {name.replace("_", "-"): value for name, value in headers.items()}
        connection.request(method, path + query, headers={"Host": host, **names})
        answer = connection.getresponse()
        body = answer.read()
        connection.close()
        return answer, body


@pytest.fixture
def sender(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Sender]:
    spec = importlib.util.spec_from_file_location("send_package", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    (tmp_path / "config.json").write_text(settings(login_public_key=PUBLIC).model_dump_json())
    monkeypatch.setattr(script, "CONFIG", tmp_path / "config.json")
    monkeypatch.setattr(script, "PACKAGES", tmp_path / "packages")
    sender = Sender(tmp_path, script)
    yield sender
    sender.server.shutdown()
    sender.server.server_close()


def test_the_owner_gets_the_file_as_often_as_the_link_is_valid(sender: Sender) -> None:
    os.utime(sender.file, (0, 1_798_545_600))  # 2026-12-29, 12:00 UTC
    link = token()
    for _ in range(2):
        answer, body = sender.ask(link)
        assert (answer.status, body) == (200, CONTENT)
    head, nothing = sender.ask(link, method="HEAD")
    assert (head.status, nothing) == (200, b"")
    for found in (answer, head):
        assert found.headers["Content-Type"] == "application/zip"
        assert found.headers["Content-Length"] == str(len(CONTENT))
        assert found.headers["Accept-Ranges"] == "bytes"
        assert found.headers["Content-Disposition"] == 'attachment; filename="my-podcast-2026-12-29.zip"'
        assert found.headers["Cache-Control"] == "private, no-store"


def test_the_file_goes_out_from_the_disk(sender: Sender, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[int, int | None]] = []
    real = socket.socket.sendfile

    def sendfile(self: socket.socket, file: Any, offset: int = 0, count: int | None = None) -> int:
        sent.append((offset, count))
        return real(self, file, offset, count)

    monkeypatch.setattr(socket.socket, "sendfile", sendfile)
    sender.ask(token(), Range="bytes=10-19")
    assert sent == [(10, 10)]


NOW = int(time.time())


@pytest.mark.parametrize(
    "text",
    [
        None,
        "",
        ".",
        "a.b",
        "ä.ö",
        token().partition(".")[0],
        token()[:-4] + "AAAA",
        "x" + token(),
        # signed by somebody else
        token(Ed25519PrivateKey.from_private_bytes(bytes(32))),
        # too old, for too long, from the future
        token(iat=NOW - 3700, exp=NOW - 100),
        token(iat=NOW - 7200, exp=NOW + 100),
        token(exp=NOW + 7200),
        token(iat=NOW + 600, exp=NOW + 4200),
        # for another site, or for the login of this one
        token(aud="https://other.staging.example.org/pdcst-export/"),
        token(aud=f"https://{HOST}"),
        token(aud=f"https://{HOST}/pdcst-export"),
        token(aud=f"https://{HOST}", export=None, jti="x", email="customer@example.org", exp=NOW + 60),
        # nothing that names an order
        token(export=None),
        token(export="7"),
        token(export="../other/7"),
        token(export=True),
        token(export=0),
        token(export=-7),
        token(iat=None),
        token(exp=None),
        token(exp="9999999999"),
    ],
    ids=lambda text: "token",  # each process of pytest makes others
)
def test_nobody_gets_it_with_another_token(sender: Sender, text: str | None) -> None:
    for method in ("GET", "HEAD"):
        path = "/pdcst-export/" if text is None or text.isascii() else "/pdcst-export/?token=%C3%A4.%C3%B6#"
        answer, body = sender.ask(text if text is None or text.isascii() else None, method=method, path=path)
        assert answer.status == 403
        assert CONTENT[:256] not in body
        assert answer.headers["Cache-Control"] == "private, no-store"
    page = sender.ask(None)[1].decode()
    assert "pdcst.app bekommst du einen neuen" in page
    assert "Get a new one on your page at pdcst.app" in page


def test_a_token_opens_only_its_own_site_and_order(sender: Sender) -> None:
    other = sender.folder.parent / "other"
    shutil.copytree(sender.folder, other)
    (sender.folder / "by-hand.zip").touch()
    # The address counts, not only the word in the token.
    assert sender.ask(token(), host="other.staging.example.org")[0].status == 403
    for wrong in ("my-podcast.example.com", "staging.example.org", "", "..", "my-podcast"):
        mine = token(aud=f"https://{wrong}/pdcst-export/")
        assert sender.ask(mine, host=wrong)[0].status == 403
    assert sender.ask(token(), host=f"{HOST.upper()}:443")[0].status == 200
    assert sender.ask(token(aud=f"https://{HOST}/other/"), path="/other/")[0].status == 404
    # An earlier or later order of the same site.
    answer, body = sender.ask(token(export=6))
    assert answer.status == 404
    assert "gibt es nicht mehr" in body.decode()
    assert "This file is gone." in body.decode()


def test_clocks_may_differ_a_little(sender: Sender) -> None:
    now = int(time.time())
    assert sender.ask(token(iat=now + 20, exp=now + 3620))[0].status == 200


def test_what_is_not_handed_over_yet_is_not_there(sender: Sender) -> None:
    sender.file.rename(sender.folder / "7.zip.part")
    assert sender.ask(token())[0].status == 404
    sender.folder.joinpath("7.zip.part").unlink()
    sender.folder.rmdir()
    assert sender.ask(token())[0].status == 404


def test_a_site_cannot_put_another_file_in_its_place(sender: Sender) -> None:
    """During an export the directory belongs to the account of the site."""

    other = sender.folder.parent / "other.zip"
    sender.file.rename(other)
    sender.file.symlink_to("../other.zip")
    assert sender.ask(token())[0].status == 404
    sender.file.unlink()
    os.mkfifo(sender.file)
    assert sender.ask(token())[0].status == 404
    sender.file.unlink()
    sender.file.mkdir()
    assert sender.ask(token())[0].status == 404


SIZE = len(CONTENT)


@pytest.mark.parametrize(
    ("wanted", "start", "stop"),
    [
        ("bytes=0-", 0, SIZE),
        ("bytes=0-0", 0, 1),
        ("bytes=100-199", 100, 200),
        ("bytes=1000000-", 1_000_000, SIZE),
        ("bytes=-100", SIZE - 100, SIZE),
        ("bytes=5-99999999999", 5, SIZE),
        ("bytes=-99999999999", 0, SIZE),
    ],
)
def test_a_download_goes_on_after_an_interruption(sender: Sender, wanted: str, start: int, stop: int) -> None:
    whole, _ = sender.ask(token())
    for headers in ({}, {"If_Range": whole.headers["ETag"]}):
        answer, body = sender.ask(token(), Range=wanted, **headers)
        assert (answer.status, body) == (206, CONTENT[start:stop])
        assert answer.headers["Content-Range"] == f"bytes {start}-{stop - 1}/{SIZE}"
        assert answer.headers["Content-Length"] == str(stop - start)
        assert answer.headers["Content-Disposition"] == whole.headers["Content-Disposition"]


@pytest.mark.parametrize("wanted", ["bytes=9-5", "bytes=-", "bytes=0-1,5-9", "lines=1-2", f"bytes={'9' * 5000}-", "x"])
def test_what_is_no_part_gets_the_whole_file(sender: Sender, wanted: str) -> None:
    answer, body = sender.ask(token(), Range=wanted)
    assert (answer.status, body) == (200, CONTENT)


def test_a_part_of_another_file_or_behind_the_end(sender: Sender) -> None:
    before = sender.ask(token())[0].headers["ETag"]
    for wanted in (f"bytes={SIZE}-", "bytes=-0"):
        answer, body = sender.ask(token(), Range=wanted)
        assert (answer.status, body, answer.headers["Content-Range"]) == (416, b"", f"bytes */{SIZE}")
    os.utime(sender.file, (0, 0))
    answer, body = sender.ask(token(), Range="bytes=5-", If_Range=before)
    assert (answer.status, len(body)) == (200, SIZE)


def test_a_part_needs_the_token_too(sender: Sender) -> None:
    assert sender.ask(None, Range="bytes=0-9")[0].status == 403


# --- the order ---


class Commands:
    """``manage.py`` in the unit of the site: what it was called with, and what it says and leaves."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
        self.root = root / "packages"
        self.root.mkdir()
        self.ran: list[list[str]] = []
        self.owners: list[tuple[str, str, str]] = []
        self.held: list[Path] = []
        self.locks: list[list[Path]] = []
        self.results: dict[str, dict[str, Any]] = {}
        self.status = 0
        self.during: Callable[[], None] = lambda: None
        monkeypatch.setattr(packages, "PACKAGES", self.root)
        monkeypatch.setattr(packages, "run_unit_command", self.run)
        monkeypatch.setattr(cli, "locked", self.lock)
        monkeypatch.setattr(shutil, "chown", self.chown)

    def chown(self, path: Path, user: str, group: str) -> None:
        self.owners.append((path.name, user, group))

    @contextmanager
    def lock(self, wait: Callable[[], None] = lambda: None, path: Path = cli.LOCK) -> Iterator[None]:
        self.held.append(path)
        yield
        self.held.remove(path)

    def say(self, handle: Callable[[str], None], **line: Any) -> None:
        handle(json.dumps({"state": "running", "message": "", "current": None, "total": None, **line}) + "\n")

    def run(self, command: Sequence[str], unit: str, handle: Callable[[str], None], text: str = "") -> int:
        assert unit == "cast-import-my-podcast"
        assert "--property=User=cast-20000" in command
        words = list(command[command.index("manage.py") + 1 :])
        self.ran.append(words)
        self.locks.append(list(self.held))
        self.command = list(command)
        self.during()
        handle("a warning of Python\n")
        name = " ".join(words[:2]) if "--check" in words else words[0]
        self.say(handle, name="content" if words[0] == "export_site" else "check", state="ok", current=91, total=91)
        self.say(handle, name="files", current=1, total=2_500_000_001)
        result = self.results.get(name, {"state": "ok", "notes": []})
        if words[0] == "export_site" and result.get("state") == "ok":
            Path(words[1]).write_bytes(CONTENT)
        if result:
            self.say(handle, **{"name": "result", "code": "x", "texts": {}, "notes": [], **result})
        return self.status


@pytest.fixture
def commands(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, host: list[str]) -> Commands:
    return Commands(monkeypatch, tmp_path)


def files(commands: Commands) -> list[str]:
    return sorted(path.name for path in (commands.root / SLUG).iterdir())


def lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def export(store: cli.Store, **changes: Any) -> int:
    return cli.run_order(store, order(kind="export", **{"id": 7, **changes}).model_dump_json())


@pytest.mark.parametrize("suspended", [False, True])
def test_an_open_and_a_suspended_site_are_exported_and_stay_as_they_are(
    store: cli.Store, commands: Commands, host: list[str], capsys: pytest.CaptureFixture[str], suspended: bool
) -> None:
    # Not only test sites.
    before = tenant(applied=settings().digest, suspended=suspended, test=False)
    store.save(before)
    notes = [{"en": "Missing files: 1.", "de": "Fehlende Dateien: 1."}, {"en": "Two.", "de": "Zwei."}]
    commands.results["export_site"] = {"state": "ok", "notes": notes}

    assert export(store) == 0
    assert lines(capsys) == [
        {"name": "content", "state": "ok", "message": "", "current": 91, "total": 91},
        # Megabytes, rounded up.
        {"name": "files", "state": "running", "message": "", "current": 1, "total": 2501},
        {"finish": {"success": True, "url": "", "message": "Missing files: 1. Two."}},
    ]
    assert (store.load(SLUG), host) == (before, [])
    assert files(commands) == ["7.notes", "7.zip"]
    # While it writes, the lock of the site and that of the imports, but not that of the host.
    assert commands.locks == [[cli.site_lock(SLUG), cli.IMPORT_LOCK]]


def test_the_command_runs_as_the_site_and_only_it_may_write_there(store: cli.Store, commands: Commands) -> None:
    store.save(tenant(applied=settings().digest))
    export(store)
    path = commands.root / SLUG / "7.zip"
    assert commands.ran == [["export_site", str(path), "--progress-json"]]  # not with --full-speed
    writable = [word for word in commands.command if word.startswith("--property=ReadWritePaths=")]
    assert writable == [f"--property=ReadWritePaths={place}" for place in (site.home(tenant()), path.parent)]
    assert str(path.parent) not in site.render_unit(tenant(), settings())
    # Afterwards root's, and readable for the service that sends it.
    assert commands.owners[0] == (SLUG, "cast-20000", packages.SENDER)
    assert commands.owners[-2:] == [(SLUG, "root", packages.SENDER), ("7.zip", "root", packages.SENDER)]
    assert (path.stat().st_mode & 0o777, path.parent.stat().st_mode & 0o777) == (0o640, 0o710)


def test_only_the_newest_export_is_kept(store: cli.Store, commands: Commands) -> None:
    store.save(tenant(applied=settings().digest))
    folder = commands.root / SLUG
    folder.mkdir()
    for name in ("5.zip", "5.notes", "6.zip.part", "by-hand.zip"):
        (folder / name).touch()
    commands.during = lambda: seen.append(files(commands))
    seen: list[list[str]] = []
    export(store)
    # Gone before the new one needs the space.
    assert (seen, files(commands)) == ([[]], ["7.notes", "7.zip"])


@pytest.mark.parametrize("notes", [[], [{"en": "Missing files: 1.", "de": "Fehlende Dateien: 1."}]])
def test_a_result_that_did_not_arrive_is_reported_again(
    store: cli.Store, commands: Commands, capsys: pytest.CaptureFixture[str], notes: list[dict[str, str]]
) -> None:
    store.save(tenant(applied=settings().digest))
    commands.results["export_site"] = {"state": "ok", "notes": notes}
    assert export(store) == 0
    first = lines(capsys)[-1]
    assert first["finish"]["message"] == " ".join(note["en"] for note in notes)
    folder = commands.root / SLUG
    for path in folder.iterdir():
        os.utime(path, (0, 0))

    # The management site hands the order out again.
    assert export(store) == 0
    assert lines(capsys) == [first]
    assert len(commands.ran) == 1
    assert (folder / "7.zip").read_bytes() == CONTENT
    # The customer reads seven days from now, and both files go together.
    assert min(path.stat().st_mtime for path in folder.iterdir()) > time.time() - 60


def test_a_file_without_its_notes_is_made_again(
    store: cli.Store, commands: Commands, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The export was killed between the two, when the directory may still belong to the account of the site."""

    store.save(tenant(applied=settings().digest))
    commands.results["export_site"] = {"state": "ok", "notes": [{"en": "Missing files: 1.", "de": "x"}]}
    folder = commands.root / SLUG
    folder.mkdir()
    (folder / "7.zip").write_bytes(b"without notes")
    assert export(store) == 0
    assert (folder / "7.zip").read_bytes() == CONTENT
    assert (folder / "7.notes").stat().st_mode & 0o777 == 0o600

    (tmp_path / "secret").write_text("root's")
    (folder / "7.notes").unlink()
    (folder / "7.notes").symlink_to(tmp_path / "secret")
    assert export(store) == 0
    assert len(commands.ran) == 2
    assert "root's" not in capsys.readouterr().out
    assert (tmp_path / "secret").read_text() == "root's"


KILLED = CRASHED["message"]


@pytest.mark.parametrize(
    ("result", "status", "message"),
    [
        ({"state": "failed", "code": "no_space", "texts": {"en": "No space.", "de": "Kein Platz."}}, 1, "No space."),
        ({"state": "failed", "code": "target", "texts": {"en": "Not to this place.", "de": "x"}}, 1, KILLED),
        ({}, 137, KILLED),
        ({}, 0, KILLED),
        ({"state": "ok"}, 1, KILLED),
    ],
)
def test_an_export_that_fails_says_why(
    store: cli.Store,
    commands: Commands,
    capsys: pytest.CaptureFixture[str],
    result: dict[str, Any],
    status: int,
    message: str,
) -> None:
    store.save(tenant(applied=settings().digest))
    commands.results["export_site"], commands.status = result, status
    assert export(store) == 1
    assert lines(capsys)[-1] == {"finish": {"success": False, "url": "", "message": message}}
    # The directory is root's again.
    assert commands.owners[-1][1:] == ("root", packages.SENDER)


def test_a_link_instead_of_a_file_is_not_handed_over(
    store: cli.Store, commands: Commands, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store.save(tenant(applied=settings().digest))
    (tmp_path / "secret").write_text("root's")
    commands.during = lambda: (commands.root / SLUG / "7.zip").symlink_to(tmp_path / "secret")
    assert export(store) == 1
    assert ("7.zip", "root", packages.SENDER) not in commands.owners
    assert lines(capsys)[-1]["finish"]["message"] == KILLED


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"slug": "unknown"}, "There is no such podcast."),
        ({"email": "other@example.org"}, "This address belongs to somebody else."),
    ],
)
def test_only_a_known_site_of_the_same_customer_is_exported(
    store: cli.Store, commands: Commands, capsys: pytest.CaptureFixture[str], changes: dict[str, str], message: str
) -> None:
    store.save(tenant(applied=settings().digest))
    assert export(store, **changes) == 1
    assert lines(capsys) == [{"finish": {"success": False, "url": "", "message": message}}]
    assert commands.ran == []


@pytest.mark.parametrize(("suspended", "change"), [(False, "set_up"), (True, "keep_closed")])
def test_a_site_that_waits_for_its_update_gets_it_first(
    store: cli.Store, commands: Commands, host: list[str], suspended: bool, change: str
) -> None:
    """A deploy restarts the agent, which goes on with the order before the sites are updated."""

    store.save(tenant(applied="0" * 16, suspended=suspended))
    commands.during = lambda: seen.append(list(host))
    seen: list[list[str]] = []
    assert export(store) == 0
    assert seen == [[change]]
    after = store.load(SLUG)
    assert after is not None
    assert (after.applied, after.suspended) == (settings().digest, suspended)


@pytest.mark.parametrize("by_hand", [False, True])
def test_a_deploy_during_the_wait_does_not_change_the_release_of_the_command(
    store: cli.Store, commands: Commands, monkeypatch: pytest.MonkeyPatch, by_hand: bool
) -> None:
    """The update of the site waits for the export, so its database still fits the release before."""

    store.save(tenant(applied=settings().digest))

    def lock(wait: Callable[[], None] = lambda: None, path: Path = cli.LOCK) -> Any:
        if path == cli.IMPORT_LOCK:
            store.write(store.root / "config.json", settings(release="c" * 40).model_dump_json())
        return commands.lock(wait, path)

    monkeypatch.setattr(cli, "locked", lock)
    if by_hand:
        cli.export_by_hand(store, SLUG, lambda step: None)[0].close()
    else:
        assert export(store) == 0
    assert store.settings().release == "c" * 40
    assert f"{site.release_dir(settings())}/.venv/bin/python" in commands.command


def test_a_failed_update_does_not_keep_the_file_from_its_owner(
    store: cli.Store, commands: Commands, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_: Any, **__: Any) -> None:
        raise cli.OrderError("It broke.")

    monkeypatch.setattr(cli, "converge", fail)
    store.save(tenant(applied="0" * 16))
    assert export(store) == 0


# --- by hand ---


def test_an_operator_gets_the_package_and_leaves_nothing(store: cli.Store, commands: Commands) -> None:
    store.save(tenant(applied=settings().digest, suspended=True))
    folder = commands.root / SLUG
    folder.mkdir()
    for name in ("7.zip", "by-hand.zip.part"):
        (folder / name).touch()
    steps: list[dict[str, Any]] = []
    file, notes = cli.export_by_hand(store, SLUG, steps.append)
    with file:
        assert file.read() == CONTENT
    assert (notes, [step["name"] for step in steps]) == ("", ["content", "files"])
    # The owner was promised theirs for seven days.
    assert files(commands) == ["7.zip"]
    with pytest.raises(cli.OrderError, match="no site unknown"):
        cli.export_by_hand(store, "unknown", steps.append)


def test_only_the_package_is_on_standard_output(tmp_path: Path) -> None:
    program = tmp_path / "program.py"
    program.write_text(
        """
import io, subprocess, sys
from ops_deploy.services.cast_tenants import cli

def export_by_hand(store, slug, report):
    print("pyinfra")
    subprocess.run(["echo", "systemctl"])
    report({"name": "content"})
    return io.BytesIO(b"PK" + slug.encode()), "Missing files: 1."

cli.export_by_hand = export_by_hand
raise SystemExit(cli.main(["export", "my-podcast"]))
"""
    )
    done = subprocess.run([sys.executable, program], capture_output=True, check=True)
    assert done.stdout == b"PKmy-podcast"
    for word in (b"pyinfra", b"systemctl", b'"content"', b"Missing files: 1."):
        assert word in done.stderr


def package(**changes: Any) -> bytes:
    described = {"title": "Gespräche", "language": "en", "time_zone": "America/New_York", "theme": "vue", "url": "x"}
    file = io.BytesIO()
    with zipfile.ZipFile(file, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("content/cast.episode.jsonl", "{}")
        archive.writestr("manifest.json", json.dumps({"site": {**described, **changes}}))
    return file.getvalue()


class Upload(io.BytesIO):
    pass


def upload(content: bytes, *, size: int | None = None, **changes: Any) -> Upload:
    first = {"slug": SLUG, "email": "me@example.org", "test": False, "size": size or len(content), **changes}
    return Upload(json.dumps(first).encode() + b"\n" + content)


def test_a_new_site_is_set_up_as_the_package_says_and_filled(
    store: cli.Store, commands: Commands, host: list[str]
) -> None:
    during: list[Tenant | None] = []
    ran: list[list[str]] = []

    def look() -> None:
        during.append(store.load(SLUG))
        ran.append(list(host))

    commands.during = look
    steps: list[dict[str, Any]] = []
    commands.results["import_site"] = {"state": "ok", "notes": [{"en": "The newsletter is off.", "de": "x"}]}

    url, notes = cli.import_package(store, upload(package()), steps.append)

    assert (url, notes) == ("https://my-podcast.staging.example.org/", "The newsletter is off.")
    path = str(commands.root / SLUG / "import.zip")
    assert commands.ran == [
        ["import_site", "--check", path, "--progress-json"],
        ["import_site", path, "--progress-json"],
    ]
    assert commands.locks == [[cli.site_lock(SLUG), cli.IMPORT_LOCK]] * 2
    record = store.load(SLUG)
    assert record is not None
    assert (record.title, record.language, record.time_zone, record.theme) == (
        "Gespräche",
        "en",
        "America/New_York",
        "vue",
    )
    assert "DJANGO_TIME_ZONE=America/New_York\n" in (store.tenants / f"{SLUG}.env").read_text()
    assert record.applied == settings().digest
    # Could be removed until it was finished, and had neither a service nor an address.
    assert [(t.test, t.importing, t.applied) for t in during if t] == [(True, True, "")] * 2
    assert ran == [["set_up_unopened"]] * 2
    assert host == ["set_up_unopened", "set_up"]
    assert (record.test, record.importing) == (False, False)
    # The site may read its package, and nothing of it stays.
    assert commands.owners[-2:] == [(SLUG, "cast-20000", "cast-20000"), ("import.zip", "cast-20000", "cast-20000")]
    assert not (commands.root / SLUG).exists()


def test_an_existing_site_is_never_touched(store: cli.Store, commands: Commands, host: list[str]) -> None:
    before = tenant(applied=settings().digest, email="me@example.org")
    store.save(before)
    (commands.root / SLUG).mkdir()
    (commands.root / SLUG / "7.zip").touch()
    source = upload(package())
    with pytest.raises(cli.OrderError, match=r"^my-podcast exists; nothing was changed\.$"):
        cli.import_package(store, source, lambda step: None)
    # Refused before the package arrives.
    assert source.read() == package()
    assert (store.load(SLUG), host, commands.ran, files(commands)) == (before, [], [], ["7.zip"])


def stopped_import(store: cli.Store, commands: Commands, **changes: Any) -> None:
    """An import that was killed while its command ran: nobody could clean up."""

    def killed() -> None:
        raise KeyboardInterrupt

    commands.during = killed
    with pytest.raises(KeyboardInterrupt):
        cli.import_package(store, upload(package(), **changes), lambda step: None)
    commands.during = lambda: None


@pytest.mark.parametrize("failing", ["import_site --check", "import_site"])
def test_a_failed_import_never_opens_the_site(
    store: cli.Store, commands: Commands, host: list[str], capsys: pytest.CaptureFixture[str], failing: str
) -> None:
    commands.results[failing] = {"state": "failed", "code": "older", "texts": {"en": "It is too old.", "de": "x"}}
    with pytest.raises(packages.PackageError, match="It is too old"):
        cli.import_package(store, upload(package()), lambda step: None)
    assert len(commands.ran) == (1 if "--check" in failing else 2)
    assert host == ["set_up_unopened"]
    said = capsys.readouterr().err
    assert "the import into my-podcast did not come to its end, and the site stays closed" in said
    assert 'The order "remove" with me@example.org takes it away' in said
    assert not (commands.root / SLUG).exists()

    cli.carry_out(order(kind="remove", email="me@example.org"), store, lambda step: None)
    assert store.load(SLUG) is None
    commands.results.clear()
    cli.import_package(store, upload(package()), lambda step: None)


def test_nothing_opens_a_site_whose_import_was_stopped(
    store: cli.Store, commands: Commands, host: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stopped_import(store, commands)
    before = store.load(SLUG)
    assert before is not None
    assert before.importing
    host.clear()

    # A restart of the host, a deploy with another release, the timer, the backup and the monitoring.
    started: list[str] = []
    monkeypatch.setattr(cli, "start_site", lambda tenant, settings: started.append(tenant.slug))
    cli.start_sites(store)
    store.write(store.root / "config.json", settings(release="c" * 40).model_dump_json())
    assert cli.stale(store) == []
    assert cli.update_sites(store) == 0
    report = tmp_path / "publish.json"
    assert publish.publish(store, _no_lock, report=report) == 0
    assert json.loads(report.read_text())["podcasts"] == {}
    (tmp_path / "export").mkdir()
    assert backup.snapshot(store, export=tmp_path / "export") == 0
    assert list((tmp_path / "export").iterdir()) == []
    # Orders, by hand or from the management site.
    for kind in ("create", "import", "suspend", "resume"):
        feed = {"feed_url": "https://example.org/feed.xml"} if kind == "import" else {}
        with pytest.raises(cli.OrderError, match=r"^The import of this podcast has not come to its end\.$"):
            cli.carry_out(order(kind=kind, email="me@example.org", **feed), store, lambda step: None)
    assert export(store, email="me@example.org") == 1
    with pytest.raises(cli.OrderError, match="has not come to its end"):
        cli.export_by_hand(store, SLUG, lambda step: None)
    with pytest.raises(cli.OrderError):
        cli.set_mode(store, SLUG, "shared")
    assert (started, host, store.load(SLUG)) == ([], [], before)


def test_a_stopped_import_is_repeated_from_the_beginning(store: cli.Store, commands: Commands, host: list[str]) -> None:
    stopped_import(store, commands)
    commands.root.joinpath(SLUG).mkdir(exist_ok=True)
    (commands.root / SLUG / "import.zip").touch()  # after a power cut
    host.clear()
    commands.ran.clear()

    # A slip in the address does not lead to somebody else's site.
    with pytest.raises(cli.OrderError, match="exists; nothing was changed"):
        cli.import_package(store, upload(package(), email="other@example.org"), lambda step: None)
    assert host == []

    # Perhaps with another package. What the first one left is removed, as rows and files of it may be there.
    cli.import_package(store, upload(package(title="Second")), lambda step: None)
    assert host == ["take_down", "set_up_unopened", "set_up"]
    record = store.load(SLUG)
    assert record is not None
    assert (record.title, record.importing, record.applied) == ("Second", False, settings().digest)
    with pytest.raises(cli.OrderError, match="exists; nothing was changed"):
        cli.import_package(store, upload(package()), lambda step: None)


def test_a_filled_site_that_does_not_open_is_opened_by_the_next_deploy(
    store: cli.Store,
    commands: Commands,
    host: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    works = cli.converge

    def fail(change: Any, *arguments: Any, **options: Any) -> None:
        if change is site.set_up:
            raise cli.OrderError("no answer over HTTPS")
        works(change, *arguments, **options)

    monkeypatch.setattr(cli, "converge", fail)
    commands.results["import_site"] = {"state": "ok", "notes": [{"en": "Missing files: 1.", "de": "x"}]}
    with pytest.raises(cli.OrderError, match="no answer over HTTPS"):
        cli.import_package(store, upload(package()), lambda step: None)
    said = capsys.readouterr().err
    assert "the content of my-podcast is there, but the site did not open" in said
    assert "Missing files: 1." in said  # nobody says it again
    record = store.load(SLUG)
    assert record is not None
    # The content of a customer: not to be removed, nor to be imported again.
    assert (record.test, record.importing) == (False, False)

    monkeypatch.setattr(cli, "converge", works)
    assert cli.update_sites(store) == 0
    assert host == ["set_up_unopened", "set_up"]


def test_a_deploy_during_the_import_opens_the_site_with_its_release(store: cli.Store, commands: Commands) -> None:
    newer = settings(release="c" * 40)
    commands.during = lambda: store.write(store.root / "config.json", newer.model_dump_json())
    cli.import_package(store, upload(package()), lambda step: None)
    record = store.load(SLUG)
    assert record is not None
    assert record.applied == newer.digest


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (upload(package(), size=10**6), "bytes of the package arrived"),
        (upload(b"no zip file"), "no package of a podcast site"),
        (upload(package()[:-30]), "no package of a podcast site"),
        (upload(package(time_zone=None)), "time zone"),
        (upload(package(time_zone="Europe/Atlantis")), "time zone"),
        (upload(package(time_zone="../../etc/passwd")), "time zone"),
        (upload(package(), size=10**15), "not enough free space"),
    ],
)
def test_what_cannot_work_leaves_nothing(
    store: cli.Store, commands: Commands, capsys: pytest.CaptureFixture[str], source: Upload, message: str
) -> None:
    with pytest.raises((cli.OrderError, packages.PackageError), match=message):
        cli.import_package(store, source, lambda step: None)
    assert (store.all(), commands.ran, list(commands.root.iterdir())) == ([], [], [])
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "changes", [{"slug": "admin"}, {"slug": "../etc"}, {"email": "nobody"}, {"size": -1}, {"other": 1}]
)
def test_a_wrong_first_line_is_refused(
    store: cli.Store, commands: Commands, monkeypatch: pytest.MonkeyPatch, changes: dict[str, Any]
) -> None:
    class Stdin:
        buffer = upload(package(), **changes)

    monkeypatch.setattr("sys.stdin", Stdin)
    assert cli.run_import_package(store) == 1
    assert (store.all(), list(commands.root.iterdir())) == ([], [])


def test_what_a_new_site_cannot_have_is_left_to_the_import(tmp_path: Path) -> None:
    """The package brings its own title and theme; the command refuses a theme it does not have."""

    path = tmp_path / "x.zip"
    path.write_bytes(package(title="a\nb" + "x" * 300, language="de-AT", theme="bootstrap4", time_zone="UTC"))
    found = packages.describe(path)
    assert (found.title, found.language, found.theme) == ("a b" + "x" * 197, "de", "bootstrap5")
    path.write_bytes(package(title=" ", language="fr"))
    found = packages.describe(path)
    assert (found.title, found.language) == ("Podcast", "en")


# --- around it ---


def test_an_older_tool_reads_every_record_with_the_usual_time_zone() -> None:
    assert not {"time_zone", "importing"} & json.loads(tenant().model_dump_json()).keys()
    other = tenant(time_zone="UTC").model_dump_json()
    assert json.loads(other)["time_zone"] == "UTC"
    assert Tenant.model_validate_json(other).time_zone == "UTC"


def test_a_restored_site_keeps_its_time_zone(world: World) -> None:
    world.add("one", 20000, time_zone="Asia/Tokyo")
    world.back_up()
    world.restore("one", "one-copy")
    copy = world.store.load("one-copy")
    assert copy is not None
    assert copy.time_zone == "Asia/Tokyo"


def test_the_host_sends_and_removes_the_files(cfg: CastTenantsConfig) -> None:
    ready = {f"test -e /srv/cast-tenants/{kind}": ["ready"] for kind in ("releases", "tools")}
    run = run_deploy_fake(deploy_cast_tenants, cfg, SECRETS, responses={**fakehost.LINUX, **ready})
    assert run.succeeded, run.error
    unit = run.upload("/etc/systemd/system/cast-tenants-packages.service").decode()
    tool = f"/srv/cast-tenants/tools/{'b' * 40}"
    script = f"{tool}/src/ops_deploy/services/cast_tenants/files/send_package.py"
    assert f"ExecStart={tool}/.venv/bin/python -I {script}\n" in unit
    assert SCRIPT.as_posix().endswith(script.removeprefix(tool))
    assert f"SupplementaryGroups={packages.SENDER}\n" in unit
    # Seven days for the owner and an hour more.
    rules = run.upload("/etc/tmpfiles.d/cast-tenants.conf").decode().splitlines()
    assert [line for line in rules if not line.startswith("#")] == ["e /srv/cast-tenants/packages/* - - - m:7d1h"]

    common = yaml.safe_load(run.upload("/etc/traefik/dynamic/cast-tenants-busy.yml"))["http"]
    routers = yaml.safe_load(site.render_route(tenant(), settings()))["http"]["routers"]
    route = routers.pop("package-cast-tenant-my-podcast")
    assert route["rule"] == f"Host(`{HOST}`) && Path(`/pdcst-export/`)"
    # Without a priority the longest rule wins.
    assert all(route["priority"] > len(other["rule"]) for other in routers.values())
    url = common["services"][route["service"]]["loadBalancer"]["servers"][0]["url"]
    socket_unit = run.upload("/etc/systemd/system/cast-tenants-packages.socket").decode()
    assert f"ListenStream={url.removeprefix('http://')}\n" in socket_unit
    ports = {settings().port_base, settings().busy_port, settings().packages_port}
    assert len(ports) == 3
    assert not any("gzip" in name for name in route["middlewares"])


def test_the_digest_of_the_content_is_that_of_the_file(sender: Sender) -> None:
    parts = [sender.ask(token(), Range=f"bytes={start}-{start + 299_999}")[1] for start in range(0, SIZE, 300_000)]
    assert hashlib.sha256(b"".join(parts)).digest() == hashlib.sha256(CONTENT).digest()


@pytest.mark.parametrize("ending", [signal.SIGTERM, signal.SIGHUP])
def test_a_command_cleans_up_when_it_is_ended_or_its_terminal_is_gone(
    monkeypatch: pytest.MonkeyPatch, ending: signal.Signals
) -> None:
    handlers = {number: signal.getsignal(number) for number in cli.ENDINGS}
    cleaned = []

    def wait_for_the_end(_store: cli.Store) -> list[Any]:
        try:
            os.kill(os.getpid(), ending)
            time.sleep(10)
        finally:
            cleaned.append(ending)
        return []

    monkeypatch.setattr(cli, "stale", wait_for_the_end)
    try:
        with pytest.raises(SystemExit) as end:
            cli.main(["stale"])
    finally:
        for number, handler in handlers.items():
            signal.signal(number, handler)
    assert (end.value.code, cleaned) == (143, [ending])
