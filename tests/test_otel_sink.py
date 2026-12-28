"""Tests for the local OTLP HTTP/1.1 sink (box/otel-sink.py)."""

import http.client
import importlib.util
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
from collections.abc import Sequence
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SINK_SCRIPT = REPO / "box/otel-sink.py"

SPEC = importlib.util.spec_from_file_location("otel_sink", SINK_SCRIPT)
assert SPEC and SPEC.loader
otel_sink = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(otel_sink)


def encode_chunked_request(
    host: str,
    port: int,
    chunks: Sequence[bytes],
    *,
    trailers: Sequence[bytes] = (),
    connection: str | None = "close",
) -> bytes:
    """Encode one HTTP/1.1 POST request using chunked transfer encoding."""
    body = bytearray()
    for part in chunks:
        body.extend(f"{len(part):x}\r\n".encode("ascii"))
        body.extend(part)
        body.extend(b"\r\n")
    body.extend(b"0\r\n")
    for trailer in trailers:
        body.extend(trailer)
        body.extend(b"\r\n")
    body.extend(b"\r\n")

    lines = [
        "POST /v1/traces HTTP/1.1",
        f"Host: {host}:{port}",
        "Content-Type: application/x-protobuf",
        "Transfer-Encoding: chunked",
    ]
    if connection is not None:
        lines.append(f"Connection: {connection}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("ascii") + bytes(body)


def parse_response_head(raw: bytes) -> tuple[int, dict[str, str], bytes, bytes]:
    """Parse one HTTP response from raw bytes, returning (status, headers, body, trailing)."""
    head, _, rest = raw.partition(b"\r\n\r\n")
    lines = head.decode("ascii").split("\r\n")
    status = int(lines[0].split()[1])
    headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    length = int(headers.get("content-length", "0"))
    return status, headers, rest[:length], rest[length:]


def read_response(sock: socket.socket, buf: bytearray) -> tuple[int, dict[str, str], bytes]:
    """Read one Content-Length-delimited HTTP response from sock."""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(65536)
        if not chunk:
            raise AssertionError(f"unexpected EOF before response headers: {bytes(buf)!r}")
        buf.extend(chunk)
    head_end = buf.index(b"\r\n\r\n") + 4
    status, headers, _, _ = parse_response_head(bytes(buf[:head_end]))
    length = int(headers.get("content-length", "0"))
    while len(buf) < head_end + length:
        chunk = sock.recv(65536)
        if not chunk:
            raise AssertionError("unexpected EOF before response body")
        buf.extend(chunk)
    body = bytes(buf[head_end : head_end + length])
    del buf[: head_end + length]
    return status, headers, body


def chunked_post(host: str, port: int, chunks: Sequence[bytes], *, trailers: Sequence[bytes] = ()) -> tuple[int, dict[str, str], bytes]:
    """Send one HTTP/1.1 POST request using chunked transfer encoding over a raw socket."""
    req = encode_chunked_request(host, port, chunks, trailers=trailers, connection="close")

    with socket.create_connection((host, port), timeout=5) as sock:
        sock.sendall(req)
        raw = bytearray()
        while chunk := sock.recv(65536):
            raw.extend(chunk)

    status, headers, resp_body, _ = parse_response_head(bytes(raw))
    return status, headers, resp_body


REQUEST_CASES = [
    {
        "name": "empty OTLP POST updates post count with zero bytes",
        "payloads": [b""],
        "expected_posts": 1,
        "expected_bytes": 0,
    },
    {
        "name": "multiple keep-alive POSTs including large payload reuse one socket",
        "payloads": [b"batch-1", b"x" * (140 * 1024), b"batch-3"],
        "expected_posts": 3,
        "expected_bytes": 7 + 140 * 1024 + 7,
    },
]

BAD_POST_CASES = [
    {
        "name": "negative Content-Length without Connection close replies 400 and closes socket",
        "raw": b"POST /v1/traces HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: -5\r\n\r\n",
        "shutdown_write": False,
    },
    {
        "name": "truncated Content-Length body replies 400 without recording post",
        "raw": b"POST /v1/traces HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 20\r\n\r\nhello",
        "shutdown_write": True,
    },
    {
        "name": "truncated chunked stream without zero chunk replies 400",
        "raw": b"POST /v1/traces HTTP/1.1\r\nHost: 127.0.0.1\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n",
        "shutdown_write": True,
    },
    {
        "name": "truncated chunk data replies 400",
        "raw": b"POST /v1/traces HTTP/1.1\r\nHost: 127.0.0.1\r\nTransfer-Encoding: chunked\r\n\r\na\r\n12345",
        "shutdown_write": True,
    },
    {
        "name": "invalid chunk data terminator replies 400",
        "raw": b"POST /v1/traces HTTP/1.1\r\nHost: 127.0.0.1\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhelloXX\r\n0\r\n\r\n",
        "shutdown_write": True,
    },
    {
        "name": "truncated chunk trailer replies 400",
        "raw": b"POST /v1/traces HTTP/1.1\r\nHost: 127.0.0.1\r\nTransfer-Encoding: chunked\r\n\r\n0\r\nx-a: 1\r\n",
        "shutdown_write": True,
    },
]


class OtelSinkTests(unittest.TestCase):
    def start_sink(self):
        server = otel_sink.create_server("127.0.0.1", 0)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(self._stop_sink, server, thread)
        return server, server.server_address[1]

    def _stop_sink(self, server, thread):
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()

    def test_get_healthz_does_not_count_as_post(self):
        server, port = self.start_sink()
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", "/healthz")
        resp = conn.getresponse()
        body = resp.read()
        self.assertEqual(resp.status, 200)
        self.assertEqual(body, b"ok")
        self.assertEqual((server.posts, server.bytes_received), (0, 0))

    def test_persistent_http1_posts(self):
        for case in REQUEST_CASES:
            with self.subTest(name=case["name"]):
                server, port = self.start_sink()
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    for payload in case["payloads"]:
                        conn.request(
                            "POST",
                            "/v1/traces",
                            body=payload,
                            headers={"Content-Type": "application/x-protobuf"},
                        )
                        resp = conn.getresponse()
                        resp_body = resp.read()
                        self.assertEqual(resp.status, 200)
                        self.assertEqual(resp.getheader("Content-Type"), "application/x-protobuf")
                        self.assertEqual(resp.getheader("Content-Length"), "0")
                        self.assertEqual(resp_body, b"")
                finally:
                    conn.close()
                self.assertEqual(server.posts, case["expected_posts"])
                self.assertEqual(server.bytes_received, case["expected_bytes"])

    def test_chunked_post_drains_payload_and_trailers(self):
        server, port = self.start_sink()
        status, headers, resp_body = chunked_post(
            "127.0.0.1",
            port,
            [b"alpha", b"beta-gamma"],
            trailers=[b"x-checksum: ignored"],
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("content-type"), "application/x-protobuf")
        self.assertEqual(headers.get("content-length"), "0")
        self.assertEqual(resp_body, b"")
        self.assertEqual(server.posts, 1)
        self.assertEqual(server.bytes_received, 15)

    def test_consecutive_keepalive_chunked_posts(self):
        server, port = self.start_sink()
        req1 = encode_chunked_request("127.0.0.1", port, [b"part-1", b"part-2"], trailers=[b"x-t: 1"], connection=None)
        req2 = encode_chunked_request("127.0.0.1", port, [b"second-post"], connection="close")
        buf = bytearray()
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(req1)
            status1, headers1, body1 = read_response(sock, buf)
            sock.sendall(req2)
            status2, headers2, body2 = read_response(sock, buf)
        self.assertEqual(status1, 200)
        self.assertEqual(headers1.get("content-type"), "application/x-protobuf")
        self.assertEqual(headers1.get("content-length"), "0")
        self.assertEqual(body1, b"")
        self.assertEqual(status2, 200)
        self.assertEqual(headers2.get("content-type"), "application/x-protobuf")
        self.assertEqual(headers2.get("content-length"), "0")
        self.assertEqual(body2, b"")
        self.assertEqual(server.posts, 2)
        self.assertEqual(server.bytes_received, len(b"part-1part-2second-post"))

    def test_bad_posts_return_400_without_recording(self):
        for case in BAD_POST_CASES:
            with self.subTest(name=case["name"]):
                server, port = self.start_sink()
                with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                    sock.sendall(case["raw"])
                    if case["shutdown_write"]:
                        sock.shutdown(socket.SHUT_WR)
                    raw = bytearray()
                    while chunk := sock.recv(65536):
                        raw.extend(chunk)
                status, headers, _, _ = parse_response_head(bytes(raw))
                self.assertEqual(status, 400, bytes(raw))
                self.assertEqual(headers.get("connection"), "close")
                self.assertEqual((server.posts, server.bytes_received), (0, 0))

    def test_sigterm_shuts_down_with_open_keepalive_connection(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]

        proc = subprocess.Popen(
            [sys.executable, str(SINK_SCRIPT), "127.0.0.1", str(port)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        conn = None
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                probe_conn = None
                try:
                    probe_conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                    probe_conn.request("GET", "/healthz")
                    if probe_conn.getresponse().status == 200:
                        break
                    time.sleep(0.05)
                except OSError:
                    time.sleep(0.05)
                finally:
                    if probe_conn is not None:
                        probe_conn.close()
            else:
                self.fail(f"otel-sink did not listen on {port}")

            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("POST", "/v1/traces", body=b"span-bytes", headers={"Content-Type": "application/x-protobuf"})
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 200)

            proc.terminate()
            stdout, stderr = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0, stderr)
            self.assertEqual(stderr, "")
            self.assertEqual(stdout.strip(), "posts=1 bytes=10")
        finally:
            if conn is not None:
                conn.close()
            if proc.poll() is None:
                os.kill(proc.pid, 9)
                proc.wait(timeout=5)

    def test_unknown_paths_return_404_and_invalid_transfer_encoding_is_ignored(self):
        server, port = self.start_sink()
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", "/other")
        resp = conn.getresponse()
        resp.read()
        self.assertEqual(resp.status, 404)
        conn.request("POST", "/other", body=b"ignored")
        resp = conn.getresponse()
        resp.read()
        self.assertEqual(resp.status, 404)
        conn.close()
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(
                b"POST /v1/traces HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Transfer-Encoding: notchunked\r\n"
                b"Content-Length: 4\r\n"
                b"Connection: close\r\n\r\n"
                b"abcd"
            )
            raw = bytearray()
            while chunk := sock.recv(65536):
                raw.extend(chunk)
        status, _, _, _ = parse_response_head(bytes(raw))
        self.assertEqual(status, 200)
        self.assertEqual((server.posts, server.bytes_received), (1, 4))


if __name__ == "__main__":
    unittest.main()
