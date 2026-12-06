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
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SINK_SCRIPT = REPO / "box/otel-sink.py"

SPEC = importlib.util.spec_from_file_location("otel_sink", SINK_SCRIPT)
assert SPEC and SPEC.loader
otel_sink = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(otel_sink)


def chunked_post(host: str, port: int, chunks: list[bytes], *, trailers: list[bytes] = ()) -> tuple[int, dict[str, str], bytes]:
    """Send one HTTP/1.1 POST request using chunked transfer encoding over a raw socket."""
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

    req = (
        f"POST /v1/traces HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        f"Content-Type: application/x-protobuf\r\n"
        f"Transfer-Encoding: chunked\r\n"
        f"Connection: close\r\n\r\n"
    ).encode("ascii") + bytes(body)

    with socket.create_connection((host, port), timeout=5) as sock:
        sock.sendall(req)
        raw = bytearray()
        while chunk := sock.recv(65536):
            raw.extend(chunk)

    head, _, resp_body = bytes(raw).partition(b"\r\n\r\n")
    lines = head.decode("ascii").split("\r\n")
    status = int(lines[0].split()[1])
    headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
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

    def test_invalid_content_length_returns_400(self):
        server, port = self.start_sink()
        req = (
            f"POST /v1/traces HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Content-Length: -5\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii")
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(req)
            raw = sock.recv(4096)
        self.assertTrue(raw.startswith(b"HTTP/1.1 400 "), raw)
        self.assertEqual((server.posts, server.bytes_received), (0, 0))

    def test_sigterm_shuts_down_and_prints_summary(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]

        proc = subprocess.Popen(
            [sys.executable, str(SINK_SCRIPT), "127.0.0.1", str(port)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                    conn.request("GET", "/healthz")
                    if conn.getresponse().status == 200:
                        conn.close()
                        break
                except OSError:
                    time.sleep(0.05)
            else:
                self.fail(f"otel-sink did not listen on {port}")

            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request("POST", "/v1/traces", body=b"span-bytes", headers={"Content-Type": "application/x-protobuf"})
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 200)
            finally:
                conn.close()

            proc.terminate()
            stdout, stderr = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0, stderr)
            self.assertEqual(stderr, "")
            self.assertEqual(stdout.strip(), "posts=1 bytes=10")
        finally:
            if proc.poll() is None:
                os.kill(proc.pid, 9)
                proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
