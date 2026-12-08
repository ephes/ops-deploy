#!/usr/bin/env python3
"""Minimal authenticated HTTP server for storage metrics.

Reads pre-generated JSON from a file (written by a systemd timer) and adds
staleness metadata at request time. This design achieves privilege separation:
- Root timer runs the exporter and writes JSON to a file
- Unprivileged HTTP server reads that file and serves it

Meta fields added:
- meta.generated_at: ISO timestamp from file mtime
- meta.generated_at_epoch: Unix timestamp from file mtime
- meta.served_at_epoch: Unix timestamp when served
- meta.age_seconds: Difference (staleness indicator)
"""
from __future__ import annotations

import argparse
import base64
import http.server
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from typing import Optional, Tuple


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


class StorageMetricsHandler(BoundedRequestMixin, http.server.BaseHTTPRequestHandler):
    server_version = "storage-metrics-httpd/0.1"
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:  # noqa: N802
        cfg = self.server.cfg  # type: ignore[attr-defined]
        if self.path != cfg["path"]:
            self._send_json_error(404, "not_found", "Endpoint not found")
            return

        auth_header = self.headers.get("Authorization")
        ok, message = self._check_auth(auth_header, cfg)
        if not ok:
            self.send_response(401, "Unauthorized")
            self.send_header("WWW-Authenticate", 'Basic realm="storage-metrics"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        json_path = cfg["json_path"]

        # Check if the metrics file exists
        if not os.path.isfile(json_path):
            self._send_json_error(
                503,
                "metrics_file_missing",
                "Metrics file not found - timer may not have run yet",
            )
            return

        try:
            # Get file modification time for staleness calculation
            # Note: generated_at_epoch is derived from file mtime, not from data in the JSON
            stat = os.stat(json_path)
            generated_at_epoch = int(stat.st_mtime)
            served_at_epoch = int(datetime.now(tz=timezone.utc).timestamp())
            age_seconds = served_at_epoch - generated_at_epoch

            # Read the JSON file
            with open(json_path, "r", encoding="utf-8") as f:
                data = json.load(f)

        except json.JSONDecodeError as e:
            self._send_json_error(
                502,
                "invalid_json",
                f"Invalid JSON in metrics file: {e}",
            )
            return
        except OSError as e:
            self._send_json_error(
                503,
                "read_error",
                f"Cannot read metrics file: {e}",
            )
            return

        # Add meta fields
        # generated_at_epoch is based on file mtime (when collector last wrote the file)
        generated_at = datetime.fromtimestamp(generated_at_epoch, tz=timezone.utc).isoformat()
        data["meta"] = {
            "generated_at": generated_at,
            "generated_at_epoch": generated_at_epoch,
            "served_at_epoch": served_at_epoch,
            "age_seconds": age_seconds,
        }

        payload = json.dumps(data, sort_keys=True).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _send_json_error(self, status: int, error_type: str, message: str) -> None:
        """Send an error response as JSON instead of HTML."""
        payload = json.dumps({
            "error": True,
            "error_type": error_type,
            "message": message,
        }).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt: str, *args: object) -> None:
        sys.stderr.write(
            "%s - - [%s] %s\n"
            % (self.client_address[0], self.log_date_time_string(), fmt % args)
        )

    def _check_auth(self, header: Optional[str], cfg: dict) -> Tuple[bool, str]:
        if not header or not header.startswith("Basic "):
            return False, "missing"
        try:
            decoded = base64.b64decode(header.split()[1]).decode("utf-8")
            user, password = decoded.split(":", 1)
        except Exception:
            return False, "malformed"

        # Use htpasswd -vi (stdin-based) to avoid exposing password in process argv
        result = subprocess.run(
            ["htpasswd", "-vi", cfg["htpasswd_file"], user],
            input=password,
            capture_output=True,
            text=True,
        )
        return result.returncode == 0, result.stderr


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Authenticated HTTP server for storage metrics"
    )
    parser.add_argument("--bind", default="127.0.0.1", help="Bind address")
    parser.add_argument("--port", type=int, default=9101, help="Listen port")
    parser.add_argument(
        "--path", default="/.well-known/storage", help="Health endpoint path"
    )
    parser.add_argument(
        "--json-path",
        default="/var/lib/storage-metrics/storage.json",
        help="Path to metrics JSON file",
    )
    parser.add_argument(
        "--htpasswd-file",
        default="/etc/storage-metrics-endpoint/htpasswd",
        help="htpasswd file for authentication",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    handler = StorageMetricsHandler

    httpd = BoundedThreadingTCPServer((args.bind, args.port), handler)
    httpd.cfg = {  # type: ignore[attr-defined]
        "path": args.path,
        "json_path": args.json_path,
        "htpasswd_file": args.htpasswd_file,
    }
    with httpd:
        httpd.serve_forever()


if __name__ == "__main__":
    main()
