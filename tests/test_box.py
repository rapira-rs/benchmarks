"""Tests of the box scripts: start, probe, and stop the rapira server, and the byte-exact probe.

The lifecycle tests use /opt/bench and the port 8080, so they run only in the
disposable image. From the repository root:

    docker build -t rapira-bench-box -f tests/box.Dockerfile tests
    docker run --rm --init -v "$PWD:/repo:ro" rapira-bench-box

Add -e RAPIRA_ASSET_URL=<URL of a nightly tarball> to run the rapira cases with the real binary.
The probe tests run on every host with bash, curl, and cmp.
The gRPC probe tests need curl with HTTP/2 support.
"""

import gzip
import importlib.util
import inspect
import os
import shutil
import signal
import socket
import socketserver
import struct
import subprocess
import tarfile
import tempfile
import threading
import time
import tomllib
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
BENCH = Path("/opt/bench")
RIG = Path.home() / "bench-rig"
PROCS = 2
TAG = "t1"
ASSET_URL = os.environ.get("RAPIRA_ASSET_URL", "")
ASSET_DIR = Path("/tmp/rapira-asset")
# Provisioning unpacks the new build and the base build into two dirs, also when both have the same sha.
ASSET_DIRS = {"abc1234": ASSET_DIR, "base-abc1234": Path("/tmp/rapira-asset-base")}
STARTED = BENCH / "run/stub-started"
HELLO = {"path": "/?name=you", "expect": "apps/hello/expect.txt"}

def h2_frame(kind, flags, stream, payload):
    # https://www.rfc-editor.org/rfc/rfc9113.html#name-frame-format
    return struct.pack(">I", len(payload))[1:] + struct.pack(">BBI", kind, flags, stream) + payload


def _toml_value(doc, dotted):
    value = doc
    for part in dotted.split("."):
        value = value[part]
    return value


# The stub of "rapira serve CONFIG". A copy of python3 named rapira runs this file from its
# working directory, $BENCH/run, so /proc/<pid>/exe is the copy.
STUB_TEMPLATE = r'''
import ctypes
import os
import signal
import socketserver
import struct
import sys
import threading
import tomllib
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

# H2_FRAME

PR_SET_NAME = 15
config = tomllib.loads(Path(sys.argv[-1]).read_text())
grpc = "grpc" in config
section = config["grpc"] if grpc else config["http"]
listen = section["listen"]
pool = section["pool"]
zts = "workers" in pool
workers = pool["workers"] if zts else pool["processes"]
if os.environ.get("BOX_STUB_SHORT") == "1":
    workers -= 1
host, port = listen.rsplit(":", 1)


def post_otel_span():
    if "otel" in config and os.environ.get("BOX_STUB_OTEL_POST") == "1":
        req = urllib.request.Request(
            config["otel"]["endpoint"].rstrip("/") + "/v1/traces",
            data=b"\x0a\x00",
            headers={"Content-Type": "application/x-protobuf"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            resp.read()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        name = parse_qs(urlsplit(self.path).query).get("name", ["anonymous"])[0]
        body = f"Hello from worker, {name}!\n".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format, *_args):
        pass


class GrpcHandler(socketserver.BaseRequestHandler):
    # A minimal h2c peer: it answers each request stream with the bytes of the Echo reply.
    def send(self, kind, flags, stream, payload):
        self.request.sendall(h2_frame(kind, flags, stream, payload))

    def handle(self):
        reply = (Path.home() / "bench-rig/apps/grpc/expect.grpc").read_bytes()
        stream = self.request.makefile("rb")
        stream.read(24)
        self.send(4, 0, 0, b"")
        while header := stream.read(9):
            length = int.from_bytes(header[:3])
            kind, flags, number = struct.unpack(">BBI", header[3:])
            stream.read(length)
            if kind == 4 and not flags & 1:
                self.send(4, 1, 0, b"")
            elif kind in (0, 1) and flags & 1:
                # 0x88 is ":status: 200" of the HPACK static table.
                self.send(1, 4, number, b"\x88\x00\x0ccontent-type\x10application/grpc")
                self.send(0, 0, number, reply)
                self.send(1, 5, number, b"\x00\x0bgrpc-status\x010")


server = HTTPServer((host or "0.0.0.0", int(port)), GrpcHandler if grpc else Handler)
post_otel_span()
Path("/opt/bench/run/stub-started").touch()

if zts:
    libc = ctypes.CDLL("libc.so.6")
    stop_event = threading.Event()
    prefix = "rapira-grpc" if grpc else "rapira-http"

    def run_worker(index):
        libc.prctl(PR_SET_NAME, f"{prefix}-{index}".encode(), 0, 0, 0)
        stop_event.wait()

    for index in range(workers):
        threading.Thread(target=run_worker, args=(index,), daemon=True).start()

    def stop_zts(_signum, _frame):
        post_otel_span()
        stop_event.set()
        os._exit(0)

    signal.signal(signal.SIGINT, stop_zts)
    signal.signal(signal.SIGTERM, stop_zts)
    server.serve_forever()

children = []


def stop_child(_signum, _frame):
    raise SystemExit(0)


def stop_master(_signum, _frame):
    for child in children:
        try:
            os.kill(child, signal.SIGTERM)
        except ProcessLookupError:
            pass
    for child in children:
        try:
            os.waitpid(child, 0)
        except ChildProcessError:
            pass
    raise SystemExit(0)


for _ in range(workers):
    pid = os.fork()
    if pid == 0:
        signal.signal(signal.SIGINT, stop_child)
        signal.signal(signal.SIGTERM, stop_child)
        server.serve_forever()
    children.append(pid)

signal.signal(signal.SIGINT, stop_master)
signal.signal(signal.SIGTERM, stop_master)
while True:
    signal.pause()
'''

STUB = STUB_TEMPLATE.replace("# H2_FRAME\n", inspect.getsource(h2_frame))

LIFECYCLE_CASES = [
    {
        "name": "rapira ZTS worker",
        "bindir": "abc1234",
        "zts": True,
        "args": ["worker", "@RIG@/apps/hello/worker.php"],
        "toml": {"http.listen": ":8080", "http.pool.entrypoint": f"{RIG}/apps/hello/worker.php", "http.pool.mode": "worker", "http.pool.workers": 2},
        "probe": HELLO,
        "workers": PROCS,
        "stub_only": False,
    },
    {
        "name": "rapira ZTS classic",
        "bindir": "abc1234",
        "zts": True,
        "args": ["classic", "@RIG@/apps/hello/classic.php"],
        "toml": {"http.pool.mode": "classic", "http.pool.entrypoint": f"{RIG}/apps/hello/classic.php", "http.pool.workers": 2},
        "probe": HELLO,
        "workers": PROCS,
        "stub_only": False,
    },
    {
        "name": "rapira ZTS dispatcher",
        "bindir": "abc1234",
        "zts": True,
        "args": ["dispatcher", "@RIG@/apps/hello/dispatcher.php"],
        "toml": {"http.pool.mode": "dispatcher", "http.pool.entrypoint": f"{RIG}/apps/hello/dispatcher.php", "http.pool.workers": 2},
        "probe": HELLO,
        "workers": PROCS,
        "stub_only": False,
    },
    {
        "name": "rapira ZTS dispatcher with the static middleware misses the root and reaches PHP",
        "bindir": "abc1234",
        "zts": True,
        "args": ["dispatcher", "@RIG@/apps/hello/dispatcher.php", "servers/rapira/static.toml.tpl"],
        "toml": {"http.middleware": ["static"], "http.static.root": f"{RIG}/apps/hello", "http.pool.mode": "dispatcher", "http.pool.workers": 2},
        "probe": HELLO,
        "workers": PROCS,
        "stub_only": False,
    },
    {
        "name": "rapira ZTS web dispatcher renders compress and static middleware",
        "bindir": "abc1234",
        "zts": True,
        "args": ["dispatcher", "@RIG@/apps/web/dispatcher.php", "@RIG@/servers/rapira/web.toml.tpl"],
        "toml": {"http.middleware": ["compress", "static"], "http.static.root": f"{RIG}/apps/web/public", "http.pool.mode": "dispatcher", "http.pool.workers": 2},
        "probe": None,
        "workers": PROCS,
        "stub_only": True,
    },
    {
        "name": "rapira ZTS db dispatcher renders pool env DB_HOST",
        "bindir": "abc1234",
        "zts": True,
        "args": ["dispatcher", "@RIG@/apps/db/dispatcher.php", "@RIG@/servers/rapira/db.toml.tpl"],
        "env": {"DB_HOST": "10.0.0.4"},
        "toml": {"http.pool.mode": "dispatcher", "http.pool.workers": 2, "http.pool.env.BENCH_DB_HOST": "10.0.0.4"},
        "probe": None,
        "workers": PROCS,
        "stub_only": True,
    },
    {
        "name": "rapira ZTS grpc",
        "bindir": "abc1234",
        "zts": True,
        "args": ["grpc", "@RIG@/apps/grpc/php/dispatcher.php"],
        "toml": {
            "grpc.descriptor_set": f"{RIG}/apps/grpc/bench.binpb",
            "grpc.pool.entrypoint": f"{RIG}/apps/grpc/php/dispatcher.php",
            "grpc.pool.workers": 2,
        },
        "probe": None,
        "workers": PROCS,
        # The real gRPC dispatcher needs the protobuf runtime that provisioning installs.
        "stub_only": True,
    },
    {
        # Stubs run worker threads matching ZTS Rapira.
        "name": "rapira worker from the base build dir",
        "bindir": "base-abc1234",
        "args": ["worker", "@RIG@/apps/hello/worker.php"],
        "toml": {"http.listen": ":8080", "http.pool.entrypoint": f"{RIG}/apps/hello/worker.php", "http.pool.mode": "worker", "http.pool.workers": 2},
        "probe": HELLO,
        "workers": PROCS,
        "stub_only": True,
    },
    {
        "name": "rapira ZTS http otel starts and stops local sink",
        "bindir": "abc1234",
        "zts": True,
        "args": ["dispatcher", "@RIG@/apps/hello/dispatcher.php", "@RIG@/servers/rapira/http-otel.toml.tpl"],
        "env": {"OTEL_TRACES_SAMPLER": "always_on", "BOX_STUB_OTEL_POST": "1"},
        "toml": {
            "http.pool.mode": "dispatcher",
            "http.pool.workers": 2,
            "otel.endpoint": "http://127.0.0.1:4318",
            "otel.protocol": "http/protobuf",
            "otel.service_name": "rapira-bench",
            "log.targets.opentelemetry_sdk": "error",
        },
        "probe": HELLO,
        "workers": PROCS,
        "stub_only": True,
        "otel": True,
    },
    {
        "name": "rapira ZTS grpc otel respects custom template and runs local sink",
        "bindir": "abc1234",
        "zts": True,
        "args": ["grpc", "@RIG@/apps/grpc/php/dispatcher.php", "@RIG@/servers/rapira/grpc-otel.toml.tpl"],
        "env": {"OTEL_TRACES_SAMPLER": "always_on", "BOX_STUB_OTEL_POST": "1"},
        "toml": {
            "grpc.descriptor_set": f"{RIG}/apps/grpc/bench.binpb",
            "grpc.pool.entrypoint": f"{RIG}/apps/grpc/php/dispatcher.php",
            "grpc.pool.workers": 2,
            "otel.endpoint": "http://127.0.0.1:4318",
            "otel.protocol": "http/protobuf",
            "otel.service_name": "rapira-bench",
            "log.targets.opentelemetry_sdk": "error",
        },
        "probe": None,
        "workers": PROCS,
        "stub_only": True,
        "otel": True,
    },
]

FAIL_CASES = [
    {
        "name": "rapira worker thread count differs",
        "bindir": "abc1234",
        "args": ["worker", "@RIG@/apps/hello/worker.php"],
        "env": {"BOX_STUB_SHORT": "1"},
        "hold_before": None,
        "error": "rapira has 1 workers, expected 2",
        "stub_started": True,
        "stub_only": True,
    },
    {
        "name": "rapira target port busy",
        "bindir": "abc1234",
        "args": ["worker", "@RIG@/apps/hello/worker.php"],
        "env": {},
        "hold_before": 8080,
        "error": ":8080 is busy",
        "stub_started": False,
        "stub_only": False,
    },
    {
        "name": "rapira otel sink port busy",
        "bindir": "abc1234",
        "args": ["dispatcher", "@RIG@/apps/hello/dispatcher.php", "@RIG@/servers/rapira/http-otel.toml.tpl"],
        "env": {"OTEL_TRACES_SAMPLER": "always_on"},
        "hold_before": 4318,
        "error": ":4318 is busy",
        "stub_started": False,
        "stub_only": False,
    },
    {
        "name": "rapira otel worker count failure cleans up sink",
        "bindir": "abc1234",
        "args": ["dispatcher", "@RIG@/apps/hello/dispatcher.php", "@RIG@/servers/rapira/http-otel.toml.tpl"],
        "env": {"BOX_STUB_SHORT": "1", "OTEL_TRACES_SAMPLER": "always_on"},
        "hold_before": None,
        "error": "rapira has 1 workers, expected 2",
        "stub_started": True,
        "stub_only": True,
    },
    {
        "name": "rapira unknown mode",
        "bindir": "abc1234",
        "args": ["fast", "@RIG@/apps/hello/worker.php"],
        "env": {},
        "hold_before": None,
        "error": "unknown rapira mode fast",
        "stub_started": False,
        "stub_only": False,
    },
]


def listening(port):
    with socket.socket() as probe:
        probe.settimeout(0.2)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def hold(port):
    busy = socket.socket()
    busy.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    busy.bind(("0.0.0.0", port))
    busy.listen()
    return busy


class BoxLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.environ.get("BOX_TEST") != "1":
            raise unittest.SkipTest("run this test in the image of tests/box.Dockerfile")
        if os.geteuid() == 0:
            raise RuntimeError("run this test as a user other than root, as on the rig boxes")
        if ASSET_URL and not ASSET_DIR.exists():
            ASSET_DIR.mkdir(parents=True)
            archive, _ = urllib.request.urlretrieve(ASSET_URL)
            with tarfile.open(archive) as tar:
                for member in tar.getmembers():
                    # Drop the top directory of the tarball, as provisioning does.
                    member.name = member.name.partition("/")[2]
                    if member.name:
                        tar.extract(member, ASSET_DIR, filter="tar")
            shutil.copytree(ASSET_DIR, ASSET_DIRS["base-abc1234"], symlinks=True)

    def setUp(self):
        self.spawned_pids = set()
        self.addCleanup(self.force_cleanup)

    def reset(self):
        # Each case starts from an empty /opt/bench and a fresh staged rig, as on a provisioned box.
        self.force_cleanup()
        for path in BENCH.iterdir():
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
        shutil.rmtree(RIG, ignore_errors=True)
        for directory in ("box", "servers", "apps/hello", "apps/grpc", "apps/web", "apps/db"):
            shutil.copytree(REPO / directory, RIG / directory)
        for directory in ("run", "log", "rapira"):
            (BENCH / directory).mkdir()
        shutil.copy2(REPO / "servers/php.ini", BENCH / "php.ini")
        (BENCH / "run/serve").write_text(STUB)
        for name, asset_dir in ASSET_DIRS.items():
            if ASSET_URL:
                (BENCH / "rapira" / name).symlink_to(asset_dir)
            else:
                (BENCH / "rapira" / name / "bin").mkdir(parents=True)
                binary = BENCH / "rapira" / name / "bin/rapira"
                shutil.copy2(os.path.realpath("/usr/bin/python3"), binary)
        (BENCH / "apps/grpc/vendor").mkdir(parents=True)
        (BENCH / "apps/grpc/vendor/autoload.php").write_text("<?php\n")

    def _collect_pid_files(self):
        run_dir = BENCH / "run"
        if not run_dir.exists():
            return
        for pid_file in run_dir.glob("*.pid"):
            try:
                self.spawned_pids.add(int(pid_file.read_text().strip()))
            except (OSError, ValueError):
                pass

    def force_cleanup(self):
        self._collect_pid_files()
        for pid in self.leftovers():
            try:
                os.kill(int(pid), signal.SIGKILL)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and self.leftovers():
            time.sleep(0.05)
        self.spawned_pids.clear()

    def leftovers(self):
        self._collect_pid_files()
        uid = os.getuid()
        self_pid = os.getpid()
        run_prefix = str(BENCH / "run") + "/"
        sink_script = str(RIG / "box/otel-sink.py")
        asset_exes = {os.path.realpath(path / "bin/rapira") for path in ASSET_DIRS.values()} if ASSET_URL else set()
        found = []
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid == self_pid:
                continue
            try:
                if entry.stat().st_uid != uid:
                    continue
                if pid in self.spawned_pids:
                    found.append(entry.name)
                    continue
                argv = [part.decode(errors="replace") for part in (entry / "cmdline").read_bytes().split(b"\0") if part]
                if any(arg.startswith(run_prefix) or arg == sink_script for arg in argv):
                    found.append(entry.name)
                    continue
                if asset_exes and os.readlink(entry / "exe") in asset_exes:
                    found.append(entry.name)
            except (OSError, ValueError):
                continue
        return sorted(found)

    def target(self, *arguments, env=None):
        return subprocess.run(
            [str(RIG / "box/target.sh"), *map(str, arguments)],
            env={**os.environ, **(env or {})},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def start_arguments(self, case):
        return ["start", TAG, PROCS, BENCH / "rapira" / case["bindir"], *case["args"]]

    def assert_success(self, result):
        self.assertEqual(0, result.returncode, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}")

    def assert_stopped(self, pids):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and any(Path(f"/proc/{pid}").exists() for pid in pids):
            time.sleep(0.05)
        self.assertEqual([], [pid for pid in pids if Path(f"/proc/{pid}").exists()])
        self.assertFalse(listening(8080))
        self.assertEqual([], sorted(path.name for path in (BENCH / "run").glob(f"{TAG}.*.pid")))

    def test_lifecycle(self):
        for case in LIFECYCLE_CASES:
            with self.subTest(name=case["name"]):
                if ASSET_URL and case["stub_only"]:
                    self.skipTest("the case needs the stub")
                self.reset()
                started = self.target(*self.start_arguments(case), env=case.get("env"))
                self.assert_success(started)
                lines = started.stdout.splitlines()
                pid = int(next(line for line in lines if line.startswith("pid="))[4:])
                self.spawned_pids.add(pid)
                # The master runs the binary of the build dir of the case, not the binary of the other build.
                self.assertEqual(os.path.realpath(BENCH / "rapira" / case["bindir"] / "bin/rapira"), os.readlink(f"/proc/{pid}/exe"))
                configs = sorted(line[7:] for line in lines if line.startswith("config="))
                self.assertEqual([str(BENCH / f"run/{TAG}.toml")], configs)
                parsed = tomllib.loads((BENCH / f"run/{TAG}.toml").read_text())
                for key_path, expected in case["toml"].items():
                    self.assertEqual(_toml_value(parsed, key_path), expected, key_path)
                ss = subprocess.run(["ss", "-Hltnp", "sport = :8080"], capture_output=True, text=True, check=False).stdout
                self.assertIn(f"pid={pid},", ss)
                if case["probe"]:
                    probe = subprocess.run(
                        [str(RIG / "box/probe.sh"), "http://127.0.0.1:8080" + case["probe"]["path"], case["probe"]["expect"], "http1"],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assert_success(probe)
                masters = [int(path.read_text()) for path in (BENCH / "run").glob(f"{TAG}.*.pid")]
                self.assertIn(pid, masters)
                inspected = self.target("probe", TAG)
                self.assert_success(inspected)
                workers = [int(value) for value in inspected.stdout.splitlines()[0].split()]
                self.assertEqual(case["workers"], len(workers))
                children = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True, check=False).stdout.split()
                self.assertEqual([], children)
                for tid in workers:
                    self.assertTrue(Path(f"/proc/{pid}/task/{tid}/comm").is_file())
                log_bytes = sum(path.stat().st_size for path in (BENCH / "log").glob(f"{TAG}.*.log"))
                self.assertEqual(log_bytes, int(inspected.stdout.splitlines()[1]))
                memory = self.target("mem", TAG)
                self.assert_success(memory)
                rss, pss = (int(value) for value in memory.stdout.split())
                self.assertGreater(rss, 0)
                self.assertGreater(pss, 0)
                sink_pid_file = BENCH / f"run/otel-sink-{TAG}.pid"
                sink_pid = None
                if case.get("otel"):
                    self.assertTrue(sink_pid_file.is_file())
                    sink_pid = int(sink_pid_file.read_text())
                    self.assertTrue(listening(4318))
                    self.assertNotIn(sink_pid, masters)
                    self.assertNotIn(sink_pid, workers)
                self.assert_success(self.target("stop", TAG))
                log_out = self.target("log", TAG)
                self.assert_success(log_out)
                self.assertEqual(log_out.stdout, "")
                if case.get("otel"):
                    self.assert_stopped(masters + workers + [sink_pid])
                    self.assertFalse(listening(4318))
                    self.assertFalse(sink_pid_file.exists())
                    sink_log = (BENCH / f"log/otel-sink-{TAG}.log").read_text()
                    self.assertIn("posts=2 bytes=4", sink_log)
                else:
                    self.assert_stopped(masters + workers)
                    self.assertFalse(sink_pid_file.exists())

    def test_failed_render_on_otel_template_does_not_start_sink(self):
        self.reset()
        broken = RIG / "servers/rapira/broken-otel.toml.tpl"
        broken.write_text('[otel]\nendpoint = "@@OTEL_ENDPOINT@@"\nextra = "@@UNREPLACED@@"\n')
        result = self.target(
            "start", TAG, PROCS, BENCH / "rapira/abc1234",
            "dispatcher", "@RIG@/apps/hello/dispatcher.php", "@RIG@/servers/rapira/broken-otel.toml.tpl",
        )
        self.assertNotEqual(0, result.returncode, result.stdout)
        self.assertIn("placeholder without a value", result.stderr)
        self.assertEqual([], self.leftovers())
        self.assertFalse(listening(4318))
        self.assertFalse((BENCH / f"run/otel-sink-{TAG}.pid").exists())

    def test_failed_start_leaves_nothing(self):
        for case in FAIL_CASES:
            with self.subTest(name=case["name"]):
                if ASSET_URL and case["stub_only"]:
                    self.skipTest("the case needs the stub")
                self.reset()
                if case["hold_before"]:
                    with hold(case["hold_before"]):
                        result = self.target(*self.start_arguments(case), env=case["env"])
                else:
                    result = self.target(*self.start_arguments(case), env=case["env"])
                self.assertNotEqual(0, result.returncode, result.stdout)
                self.assertIn(case["error"], result.stderr)
                self.assertEqual(case["stub_started"], STARTED.exists())
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline and self.leftovers():
                    time.sleep(0.05)
                self.assertEqual([], self.leftovers())
                self.assert_stopped([])
                self.assertFalse((BENCH / f"run/otel-sink-{TAG}.pid").exists())
                if case["hold_before"] != 4318:
                    self.assertFalse(listening(4318))

    def test_log_filters_php_errors_and_warn_error_only(self):
        self.reset()
        (BENCH / f"log/{TAG}.rapira.log").write_text(
            "2026-12-28T10:00:00Z INFO started\n"
            "2026-12-28T10:00:01Z DEBUG request\n"
            "2026-12-28T10:00:02Z WARN worker restarted\n"
            "2026-12-28T10:00:03Z ERROR failed export\n"
            "PHP Warning: undefined key\n"
            "PHP Fatal error: uncaught exception\n"
        )
        result = self.target("log", TAG)
        self.assert_success(result)
        self.assertEqual(
            result.stdout.splitlines(),
            [
                "2026-12-28T10:00:02Z WARN worker restarted",
                "2026-12-28T10:00:03Z ERROR failed export",
                "PHP Warning: undefined key",
                "PHP Fatal error: uncaught exception",
            ],
        )

    def test_always_on_otel_zero_posts_fails_stop(self):
        if ASSET_URL:
            self.skipTest("the case needs the stub")
        self.reset()
        started = self.target(
            "start", TAG, PROCS, BENCH / "rapira/abc1234",
            "dispatcher", "@RIG@/apps/hello/dispatcher.php", "@RIG@/servers/rapira/http-otel.toml.tpl",
            env={"OTEL_TRACES_SAMPLER": "always_on", "BOX_STUB_OTEL_POST": "0"},
        )
        self.assert_success(started)
        self.spawned_pids.add(int(next(line for line in started.stdout.splitlines() if line.startswith("pid="))[4:]))
        stopped = self.target("stop", TAG)
        self.assertNotEqual(0, stopped.returncode, stopped.stdout)
        self.assertIn("0 export POSTs", stopped.stderr)
        self.assertFalse(listening(8080))
        self.assertFalse(listening(4318))


class ReplyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def reply(self):
        length = int(self.headers.get("Content-Length", 0))
        self.server.seen = {"method": self.command, "body": self.rfile.read(length), "headers": {name.lower(): value for name, value in self.headers.items()}}
        self.send_response(200)
        self.send_header("Content-Length", str(len(self.server.reply)))
        self.end_headers()
        self.wfile.write(self.server.reply)

    do_GET = reply
    do_POST = reply

    def log_message(self, _format, *_args):
        pass


class GrpcReplyHandler(socketserver.BaseRequestHandler):
    def send(self, kind, flags, stream, payload):
        self.request.sendall(h2_frame(kind, flags, stream, payload))

    def send_headers(self, flags, stream, headers):
        # These short fields use HPACK literals: https://www.rfc-editor.org/rfc/rfc7541.html#section-6.2.2
        payload = b""
        for name, value in headers:
            name, value = name.encode(), value.encode()
            payload += b"\x00" + bytes([len(name)]) + name + bytes([len(value)]) + value
        self.send(1, flags, stream, payload)

    def handle(self):
        case = self.server.case
        self.request.settimeout(5)
        with self.request.makefile("rb") as stream:
            stream.read(24)
            self.send(4, 0, 0, b"")
            while header := stream.read(9):
                length = int.from_bytes(header[:3])
                kind, flags, number = struct.unpack(">BBI", header[3:])
                stream.read(length)
                if kind == 4 and not flags & 1:
                    self.send(4, 1, 0, b"")
                elif kind in (0, 1) and flags & 1:
                    self.send_headers(4, number, [(":status", "200"), ("content-type", "application/grpc"), *case["headers"]])
                    self.send(0, 1 if case["trailers"] is None else 0, number, case["reply"])
                    if case["trailers"] is not None:
                        self.send_headers(5, number, case["trailers"])


PROBE_CASES = [
    {
        "name": "exact body",
        "reply": b"Hello from worker, you!\n",
        "args": [],
        "status": 0,
        "stderr": "",
        "method": "GET",
        "body": b"",
        "headers": {},
    },
    {
        "name": "one byte differs",
        "reply": b"Hello from worker, You!\n",
        "args": [],
        "status": 1,
        # The first 19 bytes are "Hello from worker, ", so byte 20 is the first difference.
        "stderr": " 20, line 1",
        "method": "GET",
        "body": b"",
        "headers": {},
    },
    {
        "name": "short body",
        "reply": b"Hello from worker, ",
        "args": [],
        "status": 1,
        "stderr": "after byte 19",
        "method": "GET",
        "body": b"",
        "headers": {},
    },
    {
        "name": "no answer",
        "reply": None,
        "args": [],
        "status": 1,
        "stderr": "curl failed",
        "method": None,
        "body": None,
        "headers": {},
    },
]


HELLO_BYTES = b"Hello from worker, you!\n"
HELLO_GZIP = gzip.compress(HELLO_BYTES)
# Precomputed zstd frame of HELLO_BYTES so tests run on Python versions without stdlib compression.zstd.
HELLO_ZSTD = b"(\xb5/\xfd\x04X\xc1\x00\x00Hello from worker, you!\nN\xe6h\xcd"


class ManifestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def handle_req(self):
        length = int(self.headers.get("Content-Length", 0))
        req_body = self.rfile.read(length)
        self.server.seen.append({
            "method": self.command,
            "path": self.path,
            "body": req_body,
            "headers": {name.lower(): value for name, value in self.headers.items()},
        })
        reply, headers = self.server.routes[(self.command, self.path)]
        self.send_response(200)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    do_GET = handle_req
    do_POST = handle_req

    def log_message(self, _format, *_args):
        pass


MANIFEST_VALID = """
[[probe]]
url = "/plain"
expect = "apps/hello/expect.txt"

[[probe]]
method = "POST"
url = "/post"
body = "apps/hello/expect.txt"
content_type = "application/json"
expect = "apps/hello/expect.txt"

[[probe]]
url = "/gzip"
encoding = "gzip"
expect = "apps/hello/expect.txt"
"""

MANIFEST_PROBE_CASES = [
    {
        "name": "valid manifest checks GET, POST, and gzip",
        "manifest": MANIFEST_VALID,
        "routes": {
            ("GET", "/plain"): (HELLO_BYTES, []),
            ("POST", "/post"): (HELLO_BYTES, []),
            ("GET", "/gzip"): (HELLO_GZIP, [("Content-Encoding", "gzip")]),
        },
        "status": 0,
        "stderr": "",
    },
    {
        "name": "valid manifest checks zstd",
        "manifest": '[[probe]]\nurl = "/zstd"\nencoding = "zstd"\nexpect = "apps/hello/expect.txt"\n',
        "routes": {("GET", "/zstd"): (HELLO_ZSTD, [("Content-Encoding", "zstd")])},
        "status": 0,
        "stderr": "",
    },
    {
        "name": "missing content-encoding header fails gzip probe",
        "manifest": '[[probe]]\nurl = "/gzip"\nencoding = "gzip"\nexpect = "apps/hello/expect.txt"\n',
        "routes": {("GET", "/gzip"): (HELLO_BYTES, [])},
        "status": 1,
        "stderr": "content-encoding",
    },
    {
        "name": "wrong content-encoding header fails zstd probe",
        "manifest": '[[probe]]\nurl = "/zstd"\nencoding = "zstd"\nexpect = "apps/hello/expect.txt"\n',
        "routes": {("GET", "/zstd"): (HELLO_GZIP, [("Content-Encoding", "gzip")])},
        "status": 1,
        "stderr": "content-encoding",
    },
    {
        "name": "wrong body under gzip fails comparison",
        "manifest": '[[probe]]\nurl = "/gzip"\nencoding = "gzip"\nexpect = "apps/hello/expect.txt"\n',
        "routes": {("GET", "/gzip"): (gzip.compress(b"Hello from worker, You!\n"), [("Content-Encoding", "gzip")])},
        "status": 1,
        "stderr": "differ",
    },
    {
        "name": "corrupt zstd payload fails decompression",
        "manifest": '[[probe]]\nurl = "/zstd"\nencoding = "zstd"\nexpect = "apps/hello/expect.txt"\n',
        "routes": {("GET", "/zstd"): (b"not-valid-zstd", [("Content-Encoding", "zstd")])},
        "status": 1,
        "stderr": "decompress zstd failed",
    },
    {
        "name": "unknown field in manifest fails validation",
        "manifest": '[[probe]]\nurl = "/plain"\nexpect = "apps/hello/expect.txt"\nextra = "bad"\n',
        "routes": {},
        "status": 1,
        "stderr": "extra",
    },
]


GRPC_REPLY = (REPO / "apps/grpc/expect.grpc").read_bytes()
# A response body requires a final status trailer: https://raw.githubusercontent.com/grpc/grpc/master/doc/PROTOCOL-HTTP2.md
GRPC_PROBE_CASES = [
    {
        "name": "success0",
        "reply": GRPC_REPLY,
        "headers": [],
        "trailers": [("grpc-status", "0")],
        "status": 0,
        "stderr": "",
    },
    {
        "name": "error13",
        "reply": GRPC_REPLY,
        "headers": [],
        "trailers": [("grpc-status", "13")],
        "status": 1,
        "stderr": "grpc-status",
    },
    {
        "name": "missingstatus",
        "reply": GRPC_REPLY,
        "headers": [],
        "trailers": None,
        "status": 1,
        "stderr": "grpc-status",
    },
    {
        "name": "wrongbody",
        "reply": GRPC_REPLY[:-1] + b"?",
        "headers": [],
        "trailers": [("grpc-status", "0")],
        "status": 1,
        "stderr": "differ",
    },
    {
        "name": "header0_error13",
        "reply": GRPC_REPLY,
        "headers": [("grpc-status", "0")],
        "trailers": [("grpc-status", "13")],
        "status": 1,
        "stderr": "grpc-status",
    },
    {
        "name": "header0_missingstatus",
        "reply": GRPC_REPLY,
        "headers": [("grpc-status", "0")],
        "trailers": None,
        "status": 1,
        "stderr": "grpc-status",
    },
    {
        "name": "header0_statusless_trailer",
        "reply": GRPC_REPLY,
        "headers": [("grpc-status", "0")],
        "trailers": [("grpc-message", "missing status")],
        "status": 1,
        "stderr": "grpc-status",
    },
    {
        "name": "success0_with_trailer_metadata",
        "reply": GRPC_REPLY,
        "headers": [],
        "trailers": [("grpc-status", "0"), ("worker", "1")],
        "status": 0,
        "stderr": "",
    },
]


class ProbeTests(unittest.TestCase):
    def setUp(self):
        # probe.sh resolves a relative file under $HOME/bench-rig.
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        os.symlink(REPO, Path(home) / "bench-rig")
        self.env = {**os.environ, "HOME": home}

    def probe(self, url, *arguments, expect="apps/hello/expect.txt", proto="http1"):
        return subprocess.run(
            [str(REPO / "box/probe.sh"), url, expect, proto, *arguments],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )

    def test_probe(self):
        for case in PROBE_CASES:
            with self.subTest(name=case["name"]):
                server = HTTPServer(("127.0.0.1", 0), ReplyHandler)
                # handle_request returns after 5 s without a request.
                server.timeout = 5
                server.reply = case["reply"]
                server.seen = None
                port = server.server_address[1]
                if case["reply"] is None:
                    server.server_close()
                else:
                    thread = threading.Thread(target=server.handle_request, daemon=True)
                    thread.start()
                result = self.probe(f"http://127.0.0.1:{port}/?name=you", *case["args"])
                if case["reply"] is not None:
                    thread.join(timeout=5)
                    server.server_close()
                self.assertEqual(case["status"], result.returncode, result.stderr)
                self.assertIn(case["stderr"], result.stderr)
                if case["method"]:
                    self.assertEqual(case["method"], server.seen["method"])
                    self.assertEqual(case["body"], server.seen["body"])
                    for name, value in case["headers"].items():
                        self.assertEqual(value, server.seen["headers"][name])

    def test_grpc_probe(self):
        version = subprocess.run(["curl", "--version"], capture_output=True, text=True, check=True).stdout
        if "HTTP2" not in version:
            self.skipTest("curl needs HTTP/2 support")
        for case in GRPC_PROBE_CASES:
            with self.subTest(name=case["name"]):
                with socketserver.TCPServer(("127.0.0.1", 0), GrpcReplyHandler) as server:
                    server.timeout = 5
                    server.case = case
                    port = server.server_address[1]
                    thread = threading.Thread(target=server.handle_request, daemon=True)
                    thread.start()
                    try:
                        result = self.probe(
                            f"http://127.0.0.1:{port}/bench.v1.EchoService/Echo",
                            "apps/grpc/echo.grpc",
                            expect="apps/grpc/expect.grpc",
                            proto="grpc",
                        )
                    finally:
                        thread.join(timeout=5)
                self.assertEqual(case["status"], result.returncode, result.stderr)
                self.assertIn(case["stderr"], result.stderr)

    def test_manifest_probe(self):
        has_zstd = (
            (importlib.util.find_spec("compression") is not None and importlib.util.find_spec("compression.zstd") is not None)
            or shutil.which("zstd") is not None
        )
        for case in MANIFEST_PROBE_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                if 'encoding = "zstd"' in case["manifest"] and not has_zstd:
                    self.skipTest("zstd decoder needs Python 3.14+ or zstd binary")
                manifest = Path(tmp) / "probes.toml"
                manifest.write_text(case["manifest"])
                server = HTTPServer(("127.0.0.1", 0), ManifestHandler)
                server.routes = case["routes"]
                server.seen = []
                port = server.server_address[1]
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    result = subprocess.run(
                        [str(REPO / "box/probe.sh"), "manifest", f"http://127.0.0.1:{port}", str(manifest)],
                        env=self.env,
                        capture_output=True,
                        text=True,
                        timeout=20,
                        check=False,
                    )
                finally:
                    server.shutdown()
                    thread.join(timeout=5)
                    server.server_close()
                self.assertEqual(case["status"], result.returncode, result.stderr)
                self.assertIn(case["stderr"], result.stderr)
                if case["status"] == 0 and case["name"].startswith("valid manifest checks GET"):
                    self.assertEqual(len(server.seen), 3)
                    self.assertEqual(server.seen[1]["method"], "POST")
                    self.assertEqual(server.seen[1]["body"], HELLO_BYTES)
                    self.assertEqual(server.seen[1]["headers"]["content-type"], "application/json")
                    self.assertEqual(server.seen[2]["headers"]["accept-encoding"], "gzip")
                elif case["status"] == 0 and case["name"] == "valid manifest checks zstd":
                    self.assertEqual(len(server.seen), 1)
                    self.assertEqual(server.seen[0]["headers"]["accept-encoding"], "zstd")


if __name__ == "__main__":
    unittest.main()
