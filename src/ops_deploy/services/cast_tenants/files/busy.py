"""What Traefik shows for a site that does not answer, and for a suspended one: 503, and when to come back.

Runs with the Python of the system, away from the rest of this package. systemd holds the port, so that no
customer's process can take it, and starts this with the first visitor who needs it.
"""

import socket
from http.server import BaseHTTPRequestHandler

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


# The path that the route of a suspended site asks for (site.NOTICE_PATH).
NOTICE_PATH = "/suspended"
# 503 and not 404 or 410: podcast apps keep the subscription and ask again. Seconds until then; an hour at most
# passes before they see a site that is back.
NOTICE_RETRY = 3600
NOTICE = """<!doctype html>
<html lang="de">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width">
<title>Zurzeit nicht verfügbar</title>
<p>Dieser Podcast ist zurzeit nicht verfügbar.
<p lang="en">This podcast is currently unavailable.
""".encode()

RETRY = 5  # seconds
# No reload by itself: whoever sent a form would lose what they wrote.
PAGE = b"""<!doctype html>
<meta name="viewport" content="width=device-width">
<title>503</title>
<p>Diese Seite startet gerade. Bitte in einigen Sekunden neu laden.
<p lang="en">This site is starting. Please reload in a few seconds.
"""


class Busy(BoundedRequestMixin, BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        # The rest of the request is nobody's business here: a suspended site gets it with cookies and passwords.
        suspended = self.path.partition("?")[0] == NOTICE_PATH
        retry, page = (NOTICE_RETRY, NOTICE) if suspended else (RETRY, PAGE)
        self.send_response(503)
        for name, value in {
            "Retry-After": str(retry),
            "Cache-Control": "no-store",
            "Content-Type": "text/html; charset=utf-8",
            "Content-Length": str(len(page)),
        }.items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(page)

    do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_GET

    def log_message(self, *_: object) -> None:
        """Traefik has the line in its access log."""


def serve(listener: socket.socket) -> BoundedThreadingTCPServer:
    server = BoundedThreadingTCPServer(listener.getsockname(), Busy, bind_and_activate=False)
    server.socket.close()
    server.socket = listener
    return server


if __name__ == "__main__":
    serve(socket.socket(fileno=3)).serve_forever()  # 3: the first one from systemd
