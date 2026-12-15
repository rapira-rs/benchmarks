import hashlib
import json
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from box import helper
from rig.pgo import run_pgo
from rig.registry import Stage, Suite, Target
from rig.ssh import Host, SshError
from tests.test_bench import (
    BOX,
    GRPC,
    LOAD,
    PROBE,
    RIG,
    SERVER_VCPUS,
    STOP,
    THREADS,
    WORKER,
    FakeBoxes,
    load_reply,
    replies,
    suite,
)

BUILD = BOX + "pgo.sh build"
TRAIN = BOX + "pgo.sh start"
MERGE = BOX + "pgo.sh merge"
CLOCK = "python3 -c 'import time; print(f\"{time.time():.3f}\")'"
PGO_REPLIES = {
    ("server", BUILD): "",
    ("server", TRAIN): "pid=100\n",
    ("server", MERGE): "",
    ("server", CLOCK): "1000.000\n",
}

# The rate stage of the test suite: worker 250000 req/s and gRPC 100000 req/s over 2 loaders, 10 s warm-up, 60 s window.
# Each target runs one process per server vCPU, gets probed by both loaders, and is stopped before the next target.
TRAINED = [
    ("start", ["pgo-hello-rapira-worker", str(SERVER_VCPUS), "worker", "@RIG@/apps/hello/worker.php"]),
    ("probe", ["http://10.0.0.1:8080/?name=you"]),
    ("probe", ["http://10.0.0.1:8080/?name=you"]),
    ("load", ["125000", "10", "60"]),
    ("load", ["125000", "10", "60"]),
    ("stop", ["pgo-hello-rapira-worker"]),
    ("start", ["pgo-grpc-rapira", str(SERVER_VCPUS), "grpc", "@RIG@/apps/grpc/php/dispatcher.php"]),
    ("probe", ["http://10.0.0.1:8080/bench.v1.EchoService/Echo"]),
    ("probe", ["http://10.0.0.1:8080/bench.v1.EchoService/Echo"]),
    ("load", ["50000", "10", "60"]),
    ("load", ["50000", "10", "60"]),
    ("stop", ["pgo-grpc-rapira"]),
]

PGO_CASES = [
    {
        "name": "every suite target probes and trains the instrumented build",
        "overrides": {},
        "error": None,
        "calls": [("clock", []), ("build", [])] + TRAINED + [("merge", ["grpc,http1", "hello-rapira-worker", "grpc-rapira"])],
        "copies": ["/opt/bench/pgo/merged.profdata", "/opt/bench/pgo/pgo.json"],
    },
    {
        # box/load.sh exits 0 and omits RESULT when wrk2 or h2load fails.
        "name": "missing RESULT line from exit-0 load.sh fails and stops the target",
        "overrides": {("loader-2", LOAD): "wrk2: connection refused\n"},
        "error": "loader loader-2 returned no RESULT line",
        "calls": [("clock", []), ("build", [])] + TRAINED[:6],
        "copies": [],
    },
    {
        "name": "status errors within ratio limit still complete PGO",
        "overrides": {
            ("loader-1", LOAD): load_reply(requests=500, status=1),
            ("loader-2", LOAD): load_reply(requests=500),
        },
        "error": None,
        "calls": [("clock", []), ("build", [])] + TRAINED + [("merge", ["grpc,http1", "hello-rapira-worker", "grpc-rapira"])],
        "copies": ["/opt/bench/pgo/merged.profdata", "/opt/bench/pgo/pgo.json"],
    },
    {
        "name": "status errors above ratio limit fail PGO and copy no profile",
        "overrides": {
            ("loader-1", LOAD): load_reply(requests=500, status=2),
            ("loader-2", LOAD): load_reply(requests=500),
        },
        "error": "status error rate 2/1000",
        "calls": [("clock", []), ("build", [])] + TRAINED[:6],
        "copies": [],
    },
    {
        "name": "status errors with zero total requests fail PGO",
        "overrides": {
            ("loader-1", LOAD): load_reply(requests=0, status=1),
            ("loader-2", LOAD): load_reply(requests=0),
        },
        "error": "status error rate 1/0",
        "calls": [("clock", []), ("build", [])] + TRAINED[:6],
        "copies": [],
    },
    {
        "name": "transport load errors fail PGO and copy no profile",
        "overrides": {("loader-1", LOAD): load_reply(timeout=1)},
        "error": "load errors",
        "calls": [("clock", []), ("build", [])] + TRAINED[:6],
        "copies": [],
    },
    {
        "name": "zero requests fail the PGO pass",
        "overrides": {("*", LOAD): load_reply(requests=0)},
        "error": "no successful requests",
        "calls": [("clock", []), ("build", [])] + TRAINED[:6],
        "copies": [],
    },
    {
        "name": "pre-load probe mismatch stops target before loading",
        "overrides": {("loader-2", PROBE): SshError("loader-2: exit 1: probe\nbody differs")},
        "error": "probe mismatch on loader-2",
        "calls": [("clock", []), ("build", []), TRAINED[0], TRAINED[1], TRAINED[2], TRAINED[5]],
        "copies": [],
    },
    {
        "name": "a profile without worker counts copies no profile",
        "overrides": {("server", MERGE): SshError("server: exit 1: bash bench-rig/box/pgo.sh merge\nERROR: the profile has no counts in check_request")},
        "error": "no counts in check_request",
        "calls": [("clock", []), ("build", [])] + TRAINED + [("merge", ["grpc,http1", "hello-rapira-worker", "grpc-rapira"])],
        "copies": [],
    },
]


def call(cmd):
    """The kind and the checked arguments of one pgo call."""
    args = shlex.split(cmd)
    if cmd == CLOCK:
        return "clock", []
    if cmd.startswith(PROBE):
        return "probe", [args[2]]
    if cmd.startswith(LOAD):
        # load.sh TOOL EPOCH RATE ...: wrk2 has warm-up and window at 7 and 8, h2load at 8 and 9.
        window = args[7:9] if args[2] == "wrk2" else args[8:10]
        return "load", [args[4], *window]
    for prefix, kind in ((BUILD, "build"), (TRAIN, "start"), (MERGE, "merge"), (STOP, "stop")):
        if cmd.startswith(prefix):
            skip = len(shlex.split(prefix))
            return kind, args[skip:skip + 1] if kind == "stop" else args[skip:]
    raise AssertionError(f"unexpected call: {cmd}")


class RunPgoTest(unittest.TestCase):
    def test_run_pgo(self):
        for case in PGO_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                boxes = FakeBoxes(replies({**PGO_REPLIES, **case["overrides"]}))
                out = Path(tmp)
                if case["error"]:
                    with self.assertRaisesRegex((RuntimeError, ValueError), case["error"]):
                        run_pgo(RIG, suite([WORKER, GRPC]), boxes, out, server_vcpus=SERVER_VCPUS, loader_threads=THREADS)
                else:
                    run_pgo(RIG, suite([WORKER, GRPC]), boxes, out, server_vcpus=SERVER_VCPUS, loader_threads=THREADS)
                self.assertEqual([call(cmd) for _, cmd in boxes.calls], case["calls"])
                self.assertEqual([remote for _, remote in boxes.copies], case["copies"])

    def test_run_pgo_db_target_uses_worker_override_and_db_host(self):
        db_host = Host("db", "3.0.0.4", "10.0.0.4")
        db_rig = replace(RIG, db=db_host, db_type="c3d-highcpu-8")
        db_target = Target(
            name="db-rapira-dispatcher", app="db", mode="dispatcher", proto="http1",
            start=("dispatcher", "@RIG@/apps/db/dispatcher.php", "@RIG@/servers/rapira/db.toml.tpl"),
            url="/db?id=1", expect="apps/db/expect/db.json",
        )
        db_suite = Suite(
            name="test", rounds=1, smoke=False, connections={"http1": 1000, "grpc": 100}, grpc_streams=100,
            targets=(db_target,),
            stages={
                "rate": Stage(warmup_s=10, duration_s=60, processes=None, rates={"db-rapira-dispatcher": 10000}, workers={"db-rapira-dispatcher": 32}),
                "cap": Stage(warmup_s=5, duration_s=15, processes=2, rates={"db-rapira-dispatcher": 40000}, workers={"db-rapira-dispatcher": 24}),
            },
        )
        boxes = FakeBoxes(replies({
            **PGO_REPLIES,
            ("server", f"DB_HOST={db_host.private_ip} {TRAIN}"): "pid=100\n",
        }))
        with tempfile.TemporaryDirectory() as tmp:
            run_pgo(db_rig, db_suite, boxes, Path(tmp), server_vcpus=SERVER_VCPUS, loader_threads=THREADS)
        starts = [cmd for host, cmd in boxes.calls if host == "server" and "pgo.sh start" in cmd]
        self.assertEqual(starts, [
            "DB_HOST=10.0.0.4 bash bench-rig/box/pgo.sh start pgo-db-rapira-dispatcher 32 dispatcher @RIG@/apps/db/dispatcher.php @RIG@/servers/rapira/db.toml.tpl",
        ])

    def test_run_pgo_passes_target_env(self):
        otel_target = Target(
            name="hello-rapira-dispatcher-otel-on", app="hello", mode="dispatcher", proto="http1",
            start=("dispatcher", "@RIG@/apps/hello/dispatcher.php", "@RIG@/servers/rapira/http-otel.toml.tpl"),
            url="/?name=you", expect="apps/hello/expect.txt",
            env={"OTEL_TRACES_SAMPLER": "always_on"},
        )
        otel_suite = Suite(
            name="test", rounds=1, smoke=False, connections={"http1": 1000, "grpc": 100}, grpc_streams=100,
            targets=(otel_target,),
            stages={
                "rate": Stage(warmup_s=10, duration_s=60, processes=None, rates={otel_target.name: 250000}),
                "cap": Stage(warmup_s=5, duration_s=15, processes=2, rates={otel_target.name: 300000}),
            },
        )
        boxes = FakeBoxes(replies({
            **PGO_REPLIES,
            ("server", f"OTEL_TRACES_SAMPLER=always_on {TRAIN}"): "pid=100\n",
        }))
        with tempfile.TemporaryDirectory() as tmp:
            run_pgo(RIG, otel_suite, boxes, Path(tmp), server_vcpus=SERVER_VCPUS, loader_threads=THREADS)
        starts = [cmd for host, cmd in boxes.calls if host == "server" and "pgo.sh start" in cmd]
        self.assertEqual(starts, [
            "OTEL_TRACES_SAMPLER=always_on bash bench-rig/box/pgo.sh start pgo-hello-rapira-dispatcher-otel-on 8 dispatcher @RIG@/apps/hello/dispatcher.php @RIG@/servers/rapira/http-otel.toml.tpl",
        ])


RUSTC_VV_SAMPLE = """\
rustc 1.100.1 (20ddd0171 2026-11-25)
binary: rustc
commit-hash: 20ddd01716a87c0fcf06ae4752d85a4abc15bcdf
commit-date: 2026-11-25
host: x86_64-unknown-linux-gnu
release: 1.100.1
LLVM version: 23.1.5
"""

RUSTC_VV_CASES = [
    {
        "name": "valid stable rustc -vV extracts banner, release, and LLVM version",
        "text": RUSTC_VV_SAMPLE,
        "expect": ("rustc 1.100.1 (20ddd0171 2026-11-25)", "1.100.1", "23.1.5"),
        "error": None,
    },
    {
        "name": "missing rustc banner fails",
        "text": "release: 1.100.1\nLLVM version: 23.1.5\n",
        "expect": None,
        "error": "rustc banner",
    },
    {
        "name": "missing release line fails",
        "text": "rustc 1.100.1 (20ddd0171 2026-11-25)\nLLVM version: 23.1.5\n",
        "expect": None,
        "error": "release",
    },
    {
        "name": "missing LLVM version line fails",
        "text": "rustc 1.100.1 (20ddd0171 2026-11-25)\nrelease: 1.100.1\n",
        "expect": None,
        "error": "LLVM version",
    },
]

WRITE_PGO_CASES = [
    {
        "name": "writes full metadata including toolchain versions, target, timestamp, and profdata sha256",
        "target": "x86_64-unknown-linux-gnu",
        "php_zts": "1",
        "rustc_vv": RUSTC_VV_SAMPLE,
        "expect_zts": True,
        "error": None,
    },
    {
        "name": "records php_zts false when value is 0",
        "target": "aarch64-unknown-linux-gnu",
        "php_zts": "0",
        "rustc_vv": RUSTC_VV_SAMPLE,
        "expect_zts": False,
        "error": None,
    },
    {
        "name": "blank target fails validation",
        "target": "",
        "php_zts": "1",
        "rustc_vv": RUSTC_VV_SAMPLE,
        "expect_zts": None,
        "error": "target",
    },
    {
        "name": "incomplete rustc -vV fails validation",
        "target": "x86_64-unknown-linux-gnu",
        "php_zts": "1",
        "rustc_vv": "rustc 1.100.1 (20ddd0171 2026-11-25)\n",
        "expect_zts": None,
        "error": "release",
    },
]


class WritePgoTest(unittest.TestCase):
    def test_parse_rustc_vv(self):
        for case in RUSTC_VV_CASES:
            with self.subTest(name=case["name"]):
                if case["error"]:
                    with self.assertRaisesRegex(ValueError, case["error"]):
                        helper.parse_rustc_vv(case["text"])
                else:
                    self.assertEqual(helper.parse_rustc_vv(case["text"]), case["expect"])

    def test_write_pgo(self):
        raw_profdata = b"indexed-profdata-bytes"
        expected_sha256 = hashlib.sha256(raw_profdata).hexdigest()
        sha = "35af0e31c5bffbe8a085aa3ed543f673b0575741"
        for case in WRITE_PGO_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                profdata = root / "merged.profdata"
                profdata.write_bytes(raw_profdata)
                out = root / "pgo.json"
                args = (
                    out,
                    profdata,
                    sha,
                    case["target"],
                    case["rustc_vv"],
                    "LLVM version 23.1.5-rust-1.100.1-stable",
                    "PHP 8.6.1-dev (cli) (ZTS)",
                    case["php_zts"],
                    "--cfg tokio_unstable -Cprofile-generate=/opt/bench/pgo/data -Cllvm-args=-runtime-counter-relocation -Cllvm-args=-disable-vp",
                    "/opt/bench/pgo/data/rapira-<tag>-%p%c.profraw",
                    "--cfg tokio_unstable -Cprofile-use=<absolute path>/merged.profdata -Cllvm-args=-disable-vp",
                    ["hello-rapira-worker", "grpc-rapira"],
                )
                if case["error"]:
                    with self.assertRaisesRegex(ValueError, case["error"]):
                        helper.write_pgo(*args)
                else:
                    helper.write_pgo(*args)
                    doc = json.loads(out.read_text())
                    self.assertEqual(doc["sha"], sha)
                    self.assertEqual(doc["target"], case["target"])
                    self.assertRegex(doc["created_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
                    self.assertEqual(doc["profdata_sha256"], expected_sha256)
                    self.assertEqual(doc["rustc"], "rustc 1.100.1 (20ddd0171 2026-11-25)")
                    self.assertEqual(doc["rustc_release"], "1.100.1")
                    self.assertEqual(doc["llvm_version"], "23.1.5")
                    self.assertEqual(doc["llvm_profdata"], "LLVM version 23.1.5-rust-1.100.1-stable")
                    self.assertEqual(doc["php"], "PHP 8.6.1-dev (cli) (ZTS)")
                    self.assertIs(doc["php_zts"], case["expect_zts"])
                    self.assertEqual(doc["targets"], ["hello-rapira-worker", "grpc-rapira"])

    def test_write_pgo_cli_round_trip(self):
        raw_profdata = b"cli-profdata-bytes"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profdata = root / "merged.profdata"
            profdata.write_bytes(raw_profdata)
            out = root / "pgo.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(Path(helper.__file__).resolve()),
                    "write-pgo",
                    str(out),
                    str(profdata),
                    "35af0e31c5bffbe8a085aa3ed543f673b0575741",
                    "x86_64-unknown-linux-gnu",
                    RUSTC_VV_SAMPLE,
                    "LLVM version 23.1.5-rust-1.100.1-stable",
                    "PHP 8.6.1-dev (cli) (ZTS)",
                    "1",
                    "--cfg tokio_unstable -Cprofile-generate=/opt/bench/pgo/data",
                    "/opt/bench/pgo/data/rapira-<tag>-%p%c.profraw",
                    "--cfg tokio_unstable -Cprofile-use=<absolute path>/merged.profdata -Cllvm-args=-disable-vp",
                    "hello-rapira-worker",
                    "grpc-rapira",
                ],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            doc = json.loads(out.read_text())
            self.assertEqual(doc["profdata_sha256"], hashlib.sha256(raw_profdata).hexdigest())
            self.assertEqual(doc["rustc_release"], "1.100.1")
            self.assertEqual(doc["llvm_version"], "23.1.5")
            self.assertEqual(doc["targets"], ["hello-rapira-worker", "grpc-rapira"])
            self.assertIsNotNone(re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", doc["created_at"]))
