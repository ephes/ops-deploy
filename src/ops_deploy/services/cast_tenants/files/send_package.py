"""Sends the package with a whole site to its owner, who has a link that the management site signed.

Runs with the Python of the site tool, for its cryptography, but away from the rest of this package. systemd holds the
port, so that no customer's process can take it, and starts this with the first visitor. Traefik leads
``/pdcst-export/`` of every site here, open or suspended.
"""

import base64
import contextlib
import json
import os
import re
import stat
import socket
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

# --- bounded-httpd begin: keep identical to ops_deploy/services/_metrics_httpd/files/bounded_httpd.py ---
# One idle or slow client must not stall the endpoint (ops-control
# SECURITY_AUDIT_OPSLIB_ENDPOINTS_2026_11_12, E1). Every connection gets its own
# daemon thread, at most BOUNDED_HTTPD_MAX_CONNECTIONS at once (one more is closed
# when it is accepted); each read waits at most the handler's timeout, and the
# request line and headers must arrive within BOUNDED_HTTPD_HEADER_DEADLINE seconds
# in total, so a client that drips one byte just inside the read timeout is cut off
# too. The deadline is armed again for every request of a keep-alive connection.
# The listen backlog is BOUNDED_HTTPD_LISTEN_BACKLOG, as in the Rust release:
# socketserver's default of 5 overflowed behind Traefik on a burst of requests.
import io as _bounded_io
import socket as _bounded_socket
import socketserver as _bounded_socketserver
import threading as _bounded_threading
import time as _bounded_time

BOUNDED_HTTPD_READ_TIMEOUT = 10
BOUNDED_HTTPD_HEADER_DEADLINE = 15
BOUNDED_HTTPD_MAX_CONNECTIONS = 32
BOUNDED_HTTPD_LISTEN_BACKLOG = 128


class BoundedThreadingTCPServer(_bounded_socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    block_on_close = False
    request_queue_size = BOUNDED_HTTPD_LISTEN_BACKLOG

    def __init__(self, *args, **kwargs):
        self.connection_slots = _bounded_threading.BoundedSemaphore(BOUNDED_HTTPD_MAX_CONNECTIONS)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        if not self.connection_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.connection_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connection_slots.release()


class _BoundedDeadlineReader(_bounded_io.RawIOBase):
    def __init__(self, handler):
        super().__init__()
        self._handler = handler

    def readable(self):
        return True

    def readinto(self, buffer):
        handler = self._handler
        timeout = handler.timeout
        deadline = handler.bounded_httpd_deadline
        if deadline is not None:
            remaining = deadline - _bounded_time.monotonic()
            if remaining <= 0:
                raise _bounded_socket.timeout("request header deadline passed")
            timeout = remaining if timeout is None else min(timeout, remaining)
        handler.connection.settimeout(timeout)
        return handler.connection.recv_into(buffer)


class BoundedRequestMixin:
    timeout = BOUNDED_HTTPD_READ_TIMEOUT
    bounded_httpd_deadline = None

    def setup(self):
        super().setup()
        self.rfile.close()
        self.rfile = _bounded_io.BufferedReader(_BoundedDeadlineReader(self))

    def handle_one_request(self):
        self.bounded_httpd_deadline = _bounded_time.monotonic() + BOUNDED_HTTPD_HEADER_DEADLINE
        try:
            super().handle_one_request()
        finally:
            self.bounded_httpd_deadline = None

    def parse_request(self):
        try:
            return super().parse_request()
        finally:
            # The headers are in: the response and any body get the plain read timeout
            # again, not what was left of the deadline.
            self.bounded_httpd_deadline = None
            self.connection.settimeout(self.timeout)


# --- bounded-httpd end ---


CONFIG = Path("/etc/cast-tenants/config.json")
PACKAGES = Path("/srv/cast-tenants/packages")
ADDRESS = "/pdcst-export/"
LIFETIME = 3600
CLOCK_DIFFERENCE = 30  # between the two servers
SLUG = re.compile(r"[a-z][a-z0-9-]{1,30}[a-z0-9]")
# At most the 20 digits of a 64 bit number: Python refuses to read very long ones. Whoever sends more gets all of it.
BYTE_RANGE = re.compile(r"bytes=(\d{0,20})-(\d{0,20})", re.ASCII)
# A paused download reads nothing for a while. Later than this the browser asks for the rest in a new request.
SEND_TIMEOUT = 300

NO_LINK = (
    "Dieser Link gilt nicht oder nicht mehr. Auf deiner Seite bei pdcst.app bekommst du einen neuen.",
    "This link is not valid, or not any more. Get a new one on your page at pdcst.app.",
)
NO_FILE = (
    "Diese Datei gibt es nicht mehr. Auf deiner Seite bei pdcst.app bekommst du eine neue.",
    "This file is gone. Get a new one on your page at pdcst.app.",
)
PAGE = """<!doctype html>
<html lang="de">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width">
<title>Export</title>
<p>{}
<p lang="en">{}
"""


def decode(text: str) -> bytes:
    return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)


def export_of(token: str, address: str, key: str, now: float) -> int | None:
    """The number of the export that the token opens at this address, or nothing."""

    payload, _, signature = token.partition(".")
    try:
        Ed25519PublicKey.from_public_bytes(base64.b64decode(key)).verify(decode(signature), payload.encode("ascii"))
        claims = json.loads(decode(payload))
        audience, number, issued, expires = (claims[name] for name in ("aud", "export", "iat", "exp"))
    except (InvalidSignature, ValueError, KeyError, TypeError):
        return None
    if any(type(value) is not int for value in (number, issued, expires)) or number < 1 or audience != address:
        return None
    return number if issued - CLOCK_DIFFERENCE <= now < expires <= issued + LIFETIME else None


def part_of(size: int, wanted: str) -> range | None:
    """The bytes that a ``Range`` header asks for, none of them if they are behind the end. ``None``: it asks for no
    part, or for something that nobody has to understand, and gets the whole file."""

    found = BYTE_RANGE.fullmatch(wanted)
    if found is None or not any(found.groups()):
        return None
    first, last = found.groups()
    if not first:
        return range(max(size - int(last), 0), size)
    if last and int(last) < int(first):
        return None
    return range(int(first), min(int(last) + 1, size) if last else size)


class Sender(BoundedRequestMixin, BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        url = urlsplit(self.path)
        if url.path != ADDRESS:
            return self.explain(404, NO_FILE)
        settings = json.loads(CONFIG.read_text())
        host = self.headers.get("Host", "").partition(":")[0].lower()
        slug, _, domain = host.partition(".")
        token = parse_qs(url.query).get("token", [""])[0]
        number = export_of(token, f"https://{host}{ADDRESS}", settings["login_public_key"], time.time())
        if number is None or domain != settings["domain"] or not SLUG.fullmatch(slug):
            return self.explain(403, NO_LINK)
        try:
            # Of the request only a checked name and an integer become part of the path.
            opened = os.open(PACKAGES / slug / f"{number}.zip", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return self.explain(404, NO_FILE)
        # During an export the site's account may put something else there.
        if not stat.S_ISREG(os.fstat(opened).st_mode):
            os.close(opened)
            return self.explain(404, NO_FILE)
        with open(opened, "rb") as file:
            self.send_file(file, slug)

    do_HEAD = do_GET

    def explain(self, status: int, texts: tuple[str, str]) -> None:
        page = PAGE.format(*texts).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.send_header("Cache-Control", "private, no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(page)

    def send_file(self, file, slug: str) -> None:
        found = os.fstat(file.fileno())
        size, version = found.st_size, f'"{found.st_mtime_ns:x}-{found.st_size:x}"'
        wanted = self.headers.get("Range", "") if self.command == "GET" else ""
        if self.headers.get("If-Range", version) != version:
            wanted = ""  # the browser has the beginning of another file
        part = part_of(size, wanted)
        if part is not None and not part:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200 if part is None else 206)
        if part is None:
            part = range(size)
        else:
            self.send_header("Content-Range", f"bytes {part.start}-{part.stop - 1}/{size}")
        day = time.strftime("%Y-%m-%d", time.localtime(found.st_mtime))
        for name, value in {
            "Content-Type": "application/zip",
            "Content-Length": str(len(part)),
            "Accept-Ranges": "bytes",
            "Content-Disposition": f'attachment; filename="{slug}-{day}.zip"',
            "Cache-Control": "private, no-store",
            "ETag": version,
        }.items():
            self.send_header(name, value)
        self.end_headers()
        if self.command == "GET":
            self.connection.settimeout(SEND_TIMEOUT)
            with contextlib.suppress(OSError):  # the visitor is gone
                self.connection.sendfile(file, part.start, len(part))

    def log_message(self, *_: object) -> None:
        """No line anywhere: the address has the token in it."""


def serve(listener: socket.socket) -> BoundedThreadingTCPServer:
    server = BoundedThreadingTCPServer(listener.getsockname(), Sender, bind_and_activate=False)
    server.socket.close()
    server.socket = listener
    return server


if __name__ == "__main__":
    serve(socket.socket(fileno=3)).serve_forever()  # 3: the first one from systemd
