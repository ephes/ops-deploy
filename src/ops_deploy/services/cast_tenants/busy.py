"""What Traefik shows for a site that does not answer: 503, and when to come back.

Runs with the Python of the system, away from the rest of this package. systemd holds the port, so that no
customer's process can take it, and starts this with the first visitor who needs it.
"""

import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RETRY = 5  # seconds
# No reload by itself: whoever sent a form would lose what they wrote.
PAGE = b"""<!doctype html>
<meta name="viewport" content="width=device-width">
<title>503</title>
<p>Diese Seite startet gerade. Bitte in einigen Sekunden neu laden.
<p lang="en">This site is starting. Please reload in a few seconds.
"""


class Busy(BaseHTTPRequestHandler):
    timeout = 10

    def do_GET(self) -> None:
        self.send_response(503)
        for name, value in {
            "Retry-After": str(RETRY),
            "Cache-Control": "no-store",
            "Content-Type": "text/html; charset=utf-8",
            "Content-Length": str(len(PAGE)),
        }.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(PAGE)

    def log_message(self, *_: object) -> None:
        """Traefik has the line in its access log."""


def serve(listener: socket.socket) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(listener.getsockname(), Busy, bind_and_activate=False)
    server.socket.close()
    server.socket = listener
    return server


if __name__ == "__main__":
    serve(socket.socket(fileno=3)).serve_forever()  # 3: the first one from systemd
