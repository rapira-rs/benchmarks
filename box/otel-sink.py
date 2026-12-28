#!/usr/bin/env python3
"""Lightweight local OTLP HTTP/1.1 sink for OpenTelemetry benchmark runs.

Usage:
    python3 box/otel-sink.py [HOST [PORT]]

Accepts OTLP trace POST requests on 127.0.0.1:4318 by default, drains request
bodies without retaining them in memory, replies HTTP 200 with an empty
application/x-protobuf payload over persistent HTTP/1.1 connections, and prints
total received POST and byte counts on shutdown.
"""

import os
import select
import signal
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 4318
DRAIN_CHUNK_BYTES = 65536


class OtelSinkServer(ThreadingHTTPServer):
    """Multi-threaded HTTP/1.1 sink server tracking accepted OTLP export POSTs."""

    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, server_address: tuple[str, int], RequestHandlerClass: type[BaseHTTPRequestHandler]) -> None:
        self._lock = threading.Lock()
        self._posts = 0
        self._bytes_received = 0
        super().__init__(server_address, RequestHandlerClass)

    def record_post(self, byte_count: int) -> None:
        """Add one received OTLP POST request and its drained byte count."""
        with self._lock:
            self._posts += 1
            self._bytes_received += byte_count

    @property
    def posts(self) -> int:
        with self._lock:
            return self._posts

    @property
    def bytes_received(self) -> int:
        with self._lock:
            return self._bytes_received

    def handle_error(self, request: object, client_address: object) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class OtelSinkHandler(BaseHTTPRequestHandler):
    """HTTP/1.1 handler that answers GET health probes and drains OTLP POST bodies."""

    protocol_version = "HTTP/1.1"
    timeout = 30

    def log_message(self, _format: str, *_args: object) -> None:
        pass

    def _drain_exact(self, length: int) -> int:
        drained = 0
        remaining = length
        while remaining > 0:
            chunk = self.rfile.read(min(DRAIN_CHUNK_BYTES, remaining))
            if not chunk:
                raise ValueError("truncated request body")
            drained += len(chunk)
            remaining -= len(chunk)
        return drained

    def _drain_chunked(self) -> int:
        drained = 0
        while True:
            line = self.rfile.readline(65536)
            if not line or not line.endswith(b"\n"):
                raise ValueError("truncated chunk size line")
            size_token = line.split(b";", 1)[0].strip()
            if not size_token:
                raise ValueError("empty chunk size line")
            chunk_size = int(size_token, 16)
            if chunk_size < 0:
                raise ValueError("negative chunk size")
            if chunk_size == 0:
                while True:
                    trailer = self.rfile.readline(65536)
                    if not trailer or not trailer.endswith(b"\n"):
                        raise ValueError("truncated chunk trailer")
                    if trailer in (b"\r\n", b"\n"):
                        break
                break
            drained += self._drain_exact(chunk_size)
            crlf = self.rfile.readline(65536)
            if crlf not in (b"\r\n", b"\n"):
                raise ValueError("invalid chunk terminator")
        return drained

    def _drain_body(self) -> int:
        transfer_encoding = self.headers.get("Transfer-Encoding", "")
        encodings = [tok.strip().lower() for tok in transfer_encoding.split(",") if tok.strip()]
        if "chunked" in encodings:
            return self._drain_chunked()
        raw_length = self.headers.get("Content-Length", "0")
        length = int(raw_length.strip())
        if length < 0:
            raise ValueError("negative content length")
        return self._drain_exact(length)

    def _send_empty(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        try:
            path = self.path.split("?", 1)[0]
            if path != "/healthz":
                self._send_empty(404)
                return
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def do_POST(self) -> None:
        try:
            path = self.path.split("?", 1)[0]
            if path != "/v1/traces":
                self.close_connection = True
                self.send_response(404)
                self.send_header("Connection", "close")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            try:
                byte_count = self._drain_body()
            except ValueError:
                self.close_connection = True
                self.send_response(400)
                self.send_header("Connection", "close")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.server.record_post(byte_count)
            self.send_response(200)
            self.send_header("Content-Type", "application/x-protobuf")
            self.send_header("Content-Length", "0")
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True


def create_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> OtelSinkServer:
    """Create a bound OtelSinkServer ready to serve requests."""
    return OtelSinkServer((host, port), OtelSinkHandler)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) > 2:
        print("usage: otel-sink.py [HOST [PORT]]", file=sys.stderr)
        return 2
    host = args[0] if len(args) >= 1 else DEFAULT_HOST
    port = int(args[1]) if len(args) == 2 else DEFAULT_PORT

    server = create_server(host, port)
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)

    def request_stop(_signum: int, _frame: object) -> None:
        try:
            os.write(wake_w, b"\x00")
        except BlockingIOError:
            pass

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)

    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    thread.start()
    try:
        while True:
            try:
                readable, _, _ = select.select([wake_r], [], [])
            except InterruptedError:
                continue
            if readable:
                break
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
        os.close(wake_r)
        os.close(wake_w)
    print(f"posts={server.posts} bytes={server.bytes_received}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
