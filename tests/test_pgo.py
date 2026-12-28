import hashlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tarfile
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from box import helper
from rig import pgo as rig_pgo
from rig.pgo import run_local_pgo, run_pgo
from rig.registry import Stage, Suite, Target
from rig.ssh import Host, SshError
from tests.helpers import RIG, FakeBoxes, FakeResponse
from tests.test_bench import (
    BOX,
    GRPC,
    LOAD,
    PROBE,
    SERVER_VCPUS,
    STOP,
    THREADS,
    WORKER,
    load_reply,
    replies,
    result_line,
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
                    "PHP 8.6.1 (cli) (ZTS)",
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
                    self.assertEqual(doc["php"], "PHP 8.6.1 (cli) (ZTS)")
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
                    "PHP 8.6.1 (cli) (ZTS)",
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


def make_index_entry(
    sha,
    created_at,
    *,
    target="x86_64-unknown-linux-gnu",
    rustc_release="1.100.1",
    llvm_version="23.1.5",
    digest="aaaaaaaa",
):
    arch = "linux-x86_64" if target == "x86_64-unknown-linux-gnu" else "linux-aarch64"
    sha7 = sha[:7]
    return {
        "sha": sha,
        "sha7": sha7,
        "target": target,
        "created_at": created_at,
        "rustc": f"rustc {rustc_release} (20ddd0171 2026-11-25)",
        "rustc_release": rustc_release,
        "llvm_version": llvm_version,
        "llvm_profdata": f"LLVM version {llvm_version}-rust-{rustc_release}-stable",
        "php": "PHP 8.6.1 (cli) (ZTS)",
        "asset": f"pgo-{sha7}-{digest}-{arch}.tar.gz",
        "asset_sha256": digest * 8,
        "profdata_sha256": "b" * 64,
        "targets": ["hello-rapira-worker"],
    }


PGO_RELEASE_CASES = [
    {
        "name": "fresh release packages immutable linux x86_64 archive and creates index",
        "sha": "1111111111111111111111111111111111111111",
        "target": "x86_64-unknown-linux-gnu",
        "created_at": "2026-12-15T10:00:00Z",
        "existing": None,
        "release_assets": ["README.txt"],
        "keep": 2,
        "keep_toolchains": 2,
        "expect_kept_assets": ["<NEW>"],
        "expect_prune": [],
        "error": None,
    },
    {
        "name": "keeps newest N per target plus newest profile for previous rustc toolchain",
        "sha": "4444444444444444444444444444444444444444",
        "target": "x86_64-unknown-linux-gnu",
        "created_at": "2026-12-15T14:00:00Z",
        "rustc_release": "1.101.0",
        "llvm_version": "24.0.0",
        "existing": {
            "schema": "rapira-pgo-index/1",
            "profiles": [
                make_index_entry("3333333333333333333333333333333333333333", "2026-12-15T13:00:00Z", rustc_release="1.101.0", llvm_version="24.0.0"),
                make_index_entry("2222222222222222222222222222222222222222", "2026-12-15T12:00:00Z", rustc_release="1.101.0", llvm_version="24.0.0"),
                make_index_entry("1111111111111111111111111111111111111111", "2026-12-14T11:00:00Z", rustc_release="1.100.1", llvm_version="23.1.5"),
                make_index_entry("1111110111111111111111111111111111111111", "2026-12-14T10:30:00Z", rustc_release="1.100.1", llvm_version="23.1.5"),
                make_index_entry("0000000000000000000000000000000000000000", "2026-12-13T10:00:00Z", rustc_release="1.99.0", llvm_version="22.1.0"),
            ],
        },
        "release_assets": [
            "pgo-index.json",
            "pgo-3333333-aaaaaaaa-linux-x86_64.tar.gz",
            "pgo-2222222-aaaaaaaa-linux-x86_64.tar.gz",
            "pgo-1111111-aaaaaaaa-linux-x86_64.tar.gz",
            "pgo-1111110-aaaaaaaa-linux-x86_64.tar.gz",
            "pgo-0000000-aaaaaaaa-linux-x86_64.tar.gz",
            "README.txt",
        ],
        "keep": 2,
        "keep_toolchains": 2,
        "expect_kept_assets": [
            "<NEW>",
            "pgo-3333333-aaaaaaaa-linux-x86_64.tar.gz",
            "pgo-1111111-aaaaaaaa-linux-x86_64.tar.gz",
        ],
        "expect_prune": [
            "pgo-0000000-aaaaaaaa-linux-x86_64.tar.gz",
            "pgo-1111110-aaaaaaaa-linux-x86_64.tar.gz",
            "pgo-2222222-aaaaaaaa-linux-x86_64.tar.gz",
        ],
        "error": None,
    },
    {
        "name": "same commit rebuilt with new rustc toolchain preserves both toolchains",
        "sha": "1111111111111111111111111111111111111111",
        "target": "x86_64-unknown-linux-gnu",
        "created_at": "2026-12-15T15:00:00Z",
        "rustc_release": "1.101.0",
        "llvm_version": "24.0.0",
        "existing": {
            "schema": "rapira-pgo-index/1",
            "profiles": [
                make_index_entry("1111111111111111111111111111111111111111", "2026-12-15T10:00:00Z", rustc_release="1.100.1", llvm_version="23.1.5", digest="11110000"),
            ],
        },
        "release_assets": [
            "pgo-index.json",
            "pgo-1111111-11110000-linux-x86_64.tar.gz",
        ],
        "keep": 1,
        "keep_toolchains": 2,
        "expect_kept_assets": [
            "<NEW>",
            "pgo-1111111-11110000-linux-x86_64.tar.gz",
        ],
        "expect_prune": [],
        "error": None,
    },
    {
        "name": "drops dangling index rows whose archive was removed from the release",
        "sha": "2222222222222222222222222222222222222222",
        "target": "x86_64-unknown-linux-gnu",
        "created_at": "2026-12-15T12:00:00Z",
        "existing": {
            "schema": "rapira-pgo-index/1",
            "profiles": [
                make_index_entry("1111111111111111111111111111111111111111", "2026-12-14T11:00:00Z"),
                make_index_entry("0000000000000000000000000000000000000000", "2026-12-13T10:00:00Z"),
            ],
        },
        "release_assets": [
            "pgo-index.json",
            "pgo-0000000-aaaaaaaa-linux-x86_64.tar.gz",
        ],
        "keep": 5,
        "keep_toolchains": 2,
        "expect_kept_assets": [
            "<NEW>",
            "pgo-0000000-aaaaaaaa-linux-x86_64.tar.gz",
        ],
        "expect_prune": [],
        "error": None,
    },
    {
        "name": "same commit and same toolchain rerun creates distinct immutable archive and prunes previous",
        "sha": "1111111111111111111111111111111111111111",
        "target": "aarch64-unknown-linux-gnu",
        "created_at": "2026-12-15T15:00:00Z",
        "existing": {
            "schema": "rapira-pgo-index/1",
            "profiles": [
                make_index_entry("1111111111111111111111111111111111111111", "2026-12-15T10:00:00Z", target="aarch64-unknown-linux-gnu", digest="1111aaaa"),
                make_index_entry("1111111111111111111111111111111111111111", "2026-12-15T09:00:00Z", target="x86_64-unknown-linux-gnu", digest="2222bbbb"),
            ],
        },
        "release_assets": [
            "pgo-index.json",
            "pgo-1111111-1111aaaa-linux-aarch64.tar.gz",
            "pgo-1111111-2222bbbb-linux-x86_64.tar.gz",
        ],
        "keep": 1,
        "keep_toolchains": 1,
        "expect_kept_assets": [
            "<NEW>",
            "pgo-1111111-2222bbbb-linux-x86_64.tar.gz",
        ],
        "expect_prune": [
            "pgo-1111111-1111aaaa-linux-aarch64.tar.gz",
        ],
        "error": None,
    },
    {
        "name": "refuses to overwrite index or prune when existing archives lack pgo-index.json",
        "sha": "2222222222222222222222222222222222222222",
        "target": "x86_64-unknown-linux-gnu",
        "created_at": "2026-12-15T15:00:00Z",
        "existing": None,
        "release_assets": [
            "pgo-1111111-1111aaaa-linux-aarch64.tar.gz",
            "pgo-1111111-2222bbbb-linux-x86_64.tar.gz",
        ],
        "keep": 2,
        "keep_toolchains": 2,
        "expect_kept_assets": None,
        "expect_prune": None,
        "error": "existing PGO archives found without pgo-index.json",
    },
    {
        "name": "rejects non-Linux target such as macos aarch64",
        "sha": "1111111111111111111111111111111111111111",
        "target": "aarch64-apple-darwin",
        "created_at": "2026-12-15T10:00:00Z",
        "existing": None,
        "release_assets": [],
        "keep": 2,
        "keep_toolchains": 2,
        "expect_kept_assets": None,
        "expect_prune": None,
        "error": "unsupported PGO target",
    },
    {
        "name": "rejects profdata checksum mismatch",
        "sha": "1111111111111111111111111111111111111111",
        "target": "x86_64-unknown-linux-gnu",
        "created_at": "2026-12-15T10:00:00Z",
        "tamper_profdata": True,
        "existing": None,
        "release_assets": [],
        "keep": 2,
        "keep_toolchains": 2,
        "expect_kept_assets": None,
        "expect_prune": None,
        "error": "profdata_sha256 mismatch",
    },
    {
        "name": "rejects unknown existing index schema",
        "sha": "1111111111111111111111111111111111111111",
        "target": "x86_64-unknown-linux-gnu",
        "created_at": "2026-12-15T10:00:00Z",
        "existing": {"schema": "rapira-pgo-index/99", "profiles": []},
        "release_assets": [],
        "keep": 2,
        "keep_toolchains": 2,
        "expect_kept_assets": None,
        "expect_prune": None,
        "error": "unsupported PGO index schema",
    },
]


class PreparePgoReleaseTest(unittest.TestCase):
    def _write_profile_dir(self, pgo_dir, sha, target, created_at, *, rustc_release="1.100.1", llvm_version="23.1.5", tamper=False):
        pgo_dir.mkdir(parents=True, exist_ok=True)
        profdata = pgo_dir / "merged.profdata"
        profdata.write_bytes(b"indexed-profdata-" + sha.encode())
        rustc_vv = (
            f"rustc {rustc_release} (20ddd0171 2026-11-25)\n"
            f"release: {rustc_release}\n"
            f"LLVM version: {llvm_version}\n"
        )
        meta_path = pgo_dir / "pgo.json"
        helper.write_pgo(
            meta_path,
            profdata,
            sha,
            target,
            rustc_vv,
            f"LLVM version {llvm_version}-rust-{rustc_release}-stable",
            "PHP 8.6.1 (cli) (ZTS)",
            "1",
            "--cfg tokio_unstable -Cprofile-generate=/opt/bench/pgo/data",
            "/opt/bench/pgo/data/rapira-<tag>-%p%c.profraw",
            "--cfg tokio_unstable -Cprofile-use=<absolute path>/merged.profdata -Cllvm-args=-disable-vp",
            ["hello-rapira-worker"],
        )
        doc = json.loads(meta_path.read_text())
        doc["created_at"] = created_at
        meta_path.write_text(json.dumps(doc, indent=1) + "\n")
        if tamper:
            profdata.write_bytes(b"corrupted")

    def test_prepare_pgo_release(self):
        for case in PGO_RELEASE_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                pgo_dir = root / "pgo"
                out_dir = root / "dist"
                self._write_profile_dir(
                    pgo_dir,
                    case["sha"],
                    case["target"],
                    case["created_at"],
                    rustc_release=case.get("rustc_release", "1.100.1"),
                    llvm_version=case.get("llvm_version", "23.1.5"),
                    tamper=case.get("tamper_profdata", False),
                )
                kwargs = {
                    "existing_index": case["existing"],
                    "release_assets": case["release_assets"],
                    "keep": case["keep"],
                    "keep_toolchains": case["keep_toolchains"],
                }
                if case["error"]:
                    with self.assertRaisesRegex(ValueError, case["error"]):
                        rig_pgo.prepare_pgo_release([pgo_dir], out_dir, **kwargs)
                    self.assertFalse((out_dir / "pgo-index.json").exists())
                    continue
                result = rig_pgo.prepare_pgo_release([pgo_dir], out_dir, **kwargs)
                arch = rig_pgo.LINUX_TARGETS[case["target"]]
                self.assertEqual(len(result["assets"]), 1)
                asset = result["assets"][0]
                self.assertRegex(asset, rig_pgo.ASSET_RE)
                self.assertEqual(result["prune"], case["expect_prune"])
                archive = out_dir / asset
                archive_sha256 = hashlib.sha256(archive.read_bytes()).hexdigest()
                expected_asset = f"pgo-{case['sha'][:7]}-{archive_sha256[:8]}-{arch}.tar.gz"
                self.assertEqual(asset, expected_asset)
                with tarfile.open(archive, "r:gz") as tar:
                    self.assertEqual(tar.getnames(), ["merged.profdata", "pgo.json"])
                index = json.loads((out_dir / "pgo-index.json").read_text())
                self.assertEqual(index["schema"], "rapira-pgo-index/1")
                expected_kept = [expected_asset if name == "<NEW>" else name for name in case["expect_kept_assets"]]
                self.assertEqual([row["asset"] for row in index["profiles"]], expected_kept)
                self.assertEqual(index["profiles"][0]["asset_sha256"], archive_sha256)

    def test_pgo_release_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pgo_dir = root / "pgo"
            out_dir = root / "dist"
            prune_out = root / "prune.txt"
            assets_file = root / "assets.json"
            index_file = root / "existing-index.json"
            self._write_profile_dir(pgo_dir, "2222222222222222222222222222222222222222", "x86_64-unknown-linux-gnu", "2026-12-15T12:00:00Z")
            index_file.write_text(json.dumps({
                "schema": "rapira-pgo-index/1",
                "profiles": [
                    make_index_entry("1111111111111111111111111111111111111111", "2026-12-14T10:00:00Z"),
                ],
            }))
            assets_file.write_text(json.dumps(["pgo-index.json", "pgo-1111111-aaaaaaaa-linux-x86_64.tar.gz"]))
            proc = subprocess.run(
                [
                    sys.executable, "-m", "rig", "pgo-release",
                    "--pgo-dir", str(pgo_dir),
                    "--out-dir", str(out_dir),
                    "--index", str(index_file),
                    "--assets", str(assets_file),
                    "--prune-out", str(prune_out),
                    "--keep", "1",
                    "--keep-toolchains", "1",
                ],
                cwd=Path(__file__).resolve().parents[1],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            asset = proc.stdout.strip()
            self.assertRegex(asset, rig_pgo.ASSET_RE)
            self.assertTrue(asset.startswith("pgo-2222222-"))
            self.assertEqual(prune_out.read_text().splitlines(), ["pgo-1111111-aaaaaaaa-linux-x86_64.tar.gz"])
            self.assertTrue((out_dir / asset).is_file())
            self.assertTrue((out_dir / "pgo-index.json").is_file())

    def test_prepare_pgo_release_multi_target_batch_and_duplicate_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            x86_dir = root / "pgo-x86"
            arm_dir = root / "pgo-arm"
            dup_dir = root / "pgo-x86-dup"
            sha = "2222222222222222222222222222222222222222"
            self._write_profile_dir(x86_dir, sha, "x86_64-unknown-linux-gnu", "2026-12-15T12:00:00Z")
            self._write_profile_dir(arm_dir, sha, "aarch64-unknown-linux-gnu", "2026-12-15T12:05:00Z")
            self._write_profile_dir(dup_dir, sha, "x86_64-unknown-linux-gnu", "2026-12-15T12:06:00Z")

            existing = {
                "schema": "rapira-pgo-index/1",
                "profiles": [
                    make_index_entry("1" * 40, "2026-12-14T10:00:00Z", target="x86_64-unknown-linux-gnu"),
                    make_index_entry("1" * 40, "2026-12-14T10:05:00Z", target="aarch64-unknown-linux-gnu"),
                ],
            }
            release_assets = [
                "pgo-index.json",
                "pgo-1111111-aaaaaaaa-linux-x86_64.tar.gz",
                "pgo-1111111-aaaaaaaa-linux-aarch64.tar.gz",
            ]
            out_dir = root / "dist"
            result = rig_pgo.prepare_pgo_release(
                [x86_dir, arm_dir],
                out_dir,
                existing_index=existing,
                release_assets=release_assets,
                keep=1,
                keep_toolchains=1,
            )
            self.assertEqual(len(result["assets"]), 2)
            self.assertTrue(result["assets"][0].endswith("-linux-x86_64.tar.gz"))
            self.assertTrue(result["assets"][1].endswith("-linux-aarch64.tar.gz"))
            self.assertEqual(
                result["prune"],
                [
                    "pgo-1111111-aaaaaaaa-linux-aarch64.tar.gz",
                    "pgo-1111111-aaaaaaaa-linux-x86_64.tar.gz",
                ],
            )
            index = json.loads((out_dir / "pgo-index.json").read_text())
            self.assertEqual({row["target"] for row in index["profiles"]}, {"x86_64-unknown-linux-gnu", "aarch64-unknown-linux-gnu"})

            dup_out = root / "dist-dup"
            with self.assertRaisesRegex(ValueError, "duplicate PGO profile in batch"):
                rig_pgo.prepare_pgo_release([x86_dir, dup_dir], dup_out, release_assets=[])
            self.assertFalse(dup_out.exists())

    def test_pgo_release_cli_accepts_multiple_pgo_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            x86_dir = root / "pgo-x86"
            arm_dir = root / "pgo-arm"
            out_dir = root / "dist"
            sha = "2222222222222222222222222222222222222222"
            self._write_profile_dir(x86_dir, sha, "x86_64-unknown-linux-gnu", "2026-12-15T12:00:00Z")
            self._write_profile_dir(arm_dir, sha, "aarch64-unknown-linux-gnu", "2026-12-15T12:05:00Z")
            proc = subprocess.run(
                [
                    sys.executable, "-m", "rig", "pgo-release",
                    "--pgo-dir", str(x86_dir),
                    "--pgo-dir", str(arm_dir),
                    "--out-dir", str(out_dir),
                ],
                cwd=Path(__file__).resolve().parents[1],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            assets = proc.stdout.strip().splitlines()
            self.assertEqual(len(assets), 2)
            self.assertTrue(assets[0].endswith("-linux-x86_64.tar.gz"))
            self.assertTrue(assets[1].endswith("-linux-aarch64.tar.gz"))
            for name in assets:
                self.assertTrue((out_dir / name).is_file())


LOCAL_PGO_CASES = [
    {
        "name": "builds, probes, loads http1 and grpc targets locally, merges, and copies profile",
        "load_rc": 0,
        "load_out": result_line("wrk", 5000),
        "probe_rc": 0,
        "error": None,
        "expect_copied": True,
    },
    {
        "name": "probe failure stops target before load and copies no profile",
        "load_rc": 0,
        "load_out": result_line("wrk", 5000),
        "probe_rc": 1,
        "error": "local command failed",
        "expect_copied": False,
    },
    {
        "name": "load process non-zero exit stops target and copies no profile",
        "load_rc": 1,
        "load_out": "",
        "probe_rc": 0,
        "error": "local command failed",
        "expect_copied": False,
    },
    {
        "name": "load transport errors stop target and copy no profile",
        "load_rc": 0,
        "load_out": result_line("wrk", 5000, timeout=1),
        "probe_rc": 0,
        "error": "load errors",
        "expect_copied": False,
    },
    {
        "name": "excessive status error rate stops target and copies no profile",
        "load_rc": 0,
        "load_out": result_line("wrk", 500, status=2),
        "probe_rc": 0,
        "error": "status error rate 2/500",
        "expect_copied": False,
    },
]

LOCAL_PGO_VALIDATION_CASES = [
    {"name": "invalid sha fails before running commands", "kwargs": {"sha": "not-a-sha"}, "error": "invalid PGO commit sha"},
]


class RunLocalPgoTest(unittest.TestCase):
    def test_run_local_pgo(self):
        db_target = Target(
            name="db-rapira-dispatcher",
            app="db",
            mode="dispatcher",
            proto="http1",
            start=("dispatcher", "@RIG@/apps/db/dispatcher.php", "@RIG@/servers/rapira/db.toml.tpl"),
            url="/db?id=1",
            expect="apps/db/expect/db.json",
            script="apps/db/load.lua",
            probes="apps/db/probes.toml",
            env={"OTEL_TRACES_SAMPLER": "always_on"},
        )
        local_suite = Suite(
            name="test",
            rounds=1,
            smoke=False,
            connections={"http1": 1000, "grpc": 100},
            grpc_streams=100,
            targets=(db_target, GRPC),
            stages={
                "rate": Stage(warmup_s=10, duration_s=60, processes=None, rates={db_target.name: 10000, GRPC.name: 100000}),
                "cap": Stage(warmup_s=5, duration_s=15, processes=2, rates={db_target.name: 40000, GRPC.name: 200000}),
            },
        )
        for case in LOCAL_PGO_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                bench = root / "bench"
                out = root / "out"
                box_dir = root / "box"
                box_dir.mkdir()
                log_file = root / "calls.jsonl"
                dispatcher = root / "dispatcher.py"
                dispatcher.write_text(
                    "import json, os, pathlib, sys\n"
                    "name = sys.argv[1]\n"
                    "args = sys.argv[2:]\n"
                    "log = pathlib.Path(os.environ['FAKE_LOG'])\n"
                    "with log.open('a') as f:\n"
                    "    f.write(json.dumps({\n"
                    "        'script': name,\n"
                    "        'args': args,\n"
                    "        'db_host': os.environ.get('DB_HOST'),\n"
                    "        'sampler': os.environ.get('OTEL_TRACES_SAMPLER'),\n"
                    "        'pgo_sha': os.environ.get('PGO_SHA'),\n"
                    "    }) + '\\n')\n"
                    "if name == 'probe.sh':\n"
                    "    rc = int(os.environ['FAKE_PROBE_RC'])\n"
                    "    if rc != 0:\n"
                    "        print('probe mismatch', file=sys.stderr)\n"
                    "    raise SystemExit(rc)\n"
                    "if name == 'load.sh':\n"
                    "    sys.stdout.write(os.environ['FAKE_LOAD_OUT'])\n"
                    "    raise SystemExit(int(os.environ['FAKE_LOAD_RC']))\n"
                    "if name == 'pgo.sh' and args[:1] == ['merge']:\n"
                    "    pgo_dir = pathlib.Path(os.environ['BENCH']) / 'pgo'\n"
                    "    pgo_dir.mkdir(parents=True, exist_ok=True)\n"
                    "    (pgo_dir / 'merged.profdata').write_bytes(b'arm64-profdata')\n"
                    "    (pgo_dir / 'pgo.json').write_text('{\"target\": \"aarch64-unknown-linux-gnu\"}\\n')\n"
                    "print('ok')\n"
                )
                wrapper = '#!/usr/bin/env bash\nexec "$FAKE_PYTHON" "$FAKE_DISPATCHER" "$(basename "$0")" "$@"\n'
                for script_name in ("pgo.sh", "probe.sh", "load.sh", "target.sh"):
                    path = box_dir / script_name
                    path.write_text(wrapper)
                    path.chmod(0o755)

                env_patch = {
                    "BENCH": str(bench),
                    "FAKE_LOG": str(log_file),
                    "FAKE_PYTHON": sys.executable,
                    "FAKE_DISPATCHER": str(dispatcher),
                    "FAKE_PROBE_RC": str(case["probe_rc"]),
                    "FAKE_LOAD_RC": str(case["load_rc"]),
                    "FAKE_LOAD_OUT": case["load_out"],
                }
                with mock.patch.dict(os.environ, env_patch):
                    if case["error"]:
                        with self.assertRaisesRegex(RuntimeError, case["error"]):
                            run_local_pgo(local_suite, out, sha="a" * 40, rig_dir=root)
                    else:
                        run_local_pgo(local_suite, out, sha="a" * 40, rig_dir=root)
                seen = [json.loads(line) for line in log_file.read_text().splitlines()]
                self.assertEqual((out / "merged.profdata").exists(), case["expect_copied"])
                self.assertEqual((out / "pgo.json").exists(), case["expect_copied"])
                # Target stop always ran in finally even when probe or load failed.
                self.assertTrue(any(entry["script"] == "target.sh" and entry["args"][:2] == ["stop", "pgo-db-rapira-dispatcher"] for entry in seen))
                if not case["error"]:
                    starts = [entry for entry in seen if entry["script"] == "pgo.sh" and entry["args"][0] == "start"]
                    self.assertEqual(starts[0]["db_host"], "127.0.0.1")
                    self.assertEqual(starts[0]["sampler"], "always_on")
                    self.assertEqual(starts[0]["pgo_sha"], "a" * 40)
                    loads = [entry["args"] for entry in seen if entry["script"] == "load.sh"]
                    self.assertEqual(loads[0][0], "wrk")
                    self.assertEqual(loads[0][-1], "apps/db/load.lua")
                    self.assertEqual(loads[1][0], "h2load")
                    self.assertEqual(loads[1][2], "8000")
                    merges = [entry["args"] for entry in seen if entry["script"] == "pgo.sh" and entry["args"][0] == "merge"]
                    self.assertEqual(merges, [["merge", "grpc,http1", "db-rapira-dispatcher", "grpc-rapira"]])

    def test_run_local_pgo_validation(self):
        for case in LOCAL_PGO_VALIDATION_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                called = []

                def fail_runner(*args, _called=called, **kwargs):
                    _called.append(args)
                    raise AssertionError("runner should not be called")

                kwargs = {"sha": "a" * 40, "rig_dir": Path(tmp), **case["kwargs"]}
                with mock.patch("rig.pgo.subprocess.run", side_effect=fail_runner), \
                        self.assertRaisesRegex(ValueError, case["error"]):
                    run_local_pgo(suite([WORKER, GRPC]), Path(tmp) / "out", **kwargs)
                self.assertEqual(called, [])

    def test_run_local_timeout_converts_and_does_not_mask_original_error(self):
        with mock.patch("rig.pgo.subprocess.run", side_effect=subprocess.TimeoutExpired(["bash", "x"], 5)), \
                self.assertRaisesRegex(RuntimeError, "local command timed out after 5 s: bash x"):
            rig_pgo._run_local(["bash", "x"], env={}, timeout=5)

        seen_stop_timeouts = []

        def fake_subprocess(argv, *, env, capture_output, text, timeout, check):
            name = Path(argv[1]).name
            if name == "probe.sh":
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="original probe failure")
            if name == "target.sh" and argv[2] == "stop":
                seen_stop_timeouts.append(timeout)
                raise subprocess.TimeoutExpired(argv, timeout)
            return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

        stderr = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("rig.pgo.subprocess.run", side_effect=fake_subprocess), \
                mock.patch("sys.stderr", stderr), \
                self.assertRaisesRegex(RuntimeError, "original probe failure"):
            run_local_pgo(suite([WORKER]), Path(tmp) / "out", sha="a" * 40, rig_dir=Path(tmp))
        self.assertEqual(seen_stop_timeouts, [120])
        self.assertIn("stop failed after error: local command timed out after 120 s", stderr.getvalue())


def make_pgo_archive(
    profdata_bytes: bytes,
    meta: dict,
    *,
    extra_member: tuple[str, bytes] | None = None,
    symlink_member: bool = False,
) -> tuple[bytes, str, str]:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        if symlink_member:
            info = tarfile.TarInfo("merged.profdata")
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            tar.addfile(info)
        else:
            info = tarfile.TarInfo("merged.profdata")
            info.size = len(profdata_bytes)
            tar.addfile(info, io.BytesIO(profdata_bytes))
        meta_bytes = json.dumps(meta).encode("utf-8")
        meta_info = tarfile.TarInfo("pgo.json")
        meta_info.size = len(meta_bytes)
        tar.addfile(meta_info, io.BytesIO(meta_bytes))
        if extra_member is not None:
            name, data = extra_member
            extra_info = tarfile.TarInfo(name)
            extra_info.size = len(data)
            tar.addfile(extra_info, io.BytesIO(data))
    archive_bytes = buf.getvalue()
    return archive_bytes, hashlib.sha256(archive_bytes).hexdigest(), hashlib.sha256(profdata_bytes).hexdigest()


FETCH_PGO_CASES = [
    {
        "name": "selects newest matching profile and writes provenance",
        "rustc_vv": RUSTC_VV_SAMPLE,
        "target": "x86_64-unknown-linux-gnu",
        "index_schema": "rapira-pgo-index/1",
        "tamper_archive": False,
        "tamper_profdata_sha": False,
        "meta_override": {},
        "extra_member": None,
        "symlink_member": False,
        "error": None,
    },
    {
        "name": "fails closed on toolchain mismatch with PGO=0 and pgo_only hint",
        "rustc_vv": "rustc 1.101.0 (aaaaaaaaa 2026-12-01)\nrelease: 1.101.0\nLLVM version: 24.0.0\n",
        "target": "x86_64-unknown-linux-gnu",
        "index_schema": "rapira-pgo-index/1",
        "tamper_archive": False,
        "tamper_profdata_sha": False,
        "meta_override": {},
        "extra_member": None,
        "symlink_member": False,
        "error": r"PGO=0.*pgo_only=true",
    },
    {
        "name": "fails closed on unsupported index schema",
        "rustc_vv": RUSTC_VV_SAMPLE,
        "target": "x86_64-unknown-linux-gnu",
        "index_schema": "rapira-pgo-index/99",
        "tamper_archive": False,
        "tamper_profdata_sha": False,
        "meta_override": {},
        "extra_member": None,
        "symlink_member": False,
        "error": "unsupported PGO index schema",
    },
    {
        "name": "fails closed on archive SHA-256 mismatch",
        "rustc_vv": RUSTC_VV_SAMPLE,
        "target": "x86_64-unknown-linux-gnu",
        "index_schema": "rapira-pgo-index/1",
        "tamper_archive": True,
        "tamper_profdata_sha": False,
        "meta_override": {},
        "extra_member": None,
        "symlink_member": False,
        "error": "SHA-256 mismatch for pgo-",
    },
    {
        "name": "fails closed on merged.profdata SHA-256 mismatch",
        "rustc_vv": RUSTC_VV_SAMPLE,
        "target": "x86_64-unknown-linux-gnu",
        "index_schema": "rapira-pgo-index/1",
        "tamper_archive": False,
        "tamper_profdata_sha": True,
        "meta_override": {},
        "extra_member": None,
        "symlink_member": False,
        "error": "merged.profdata SHA-256 mismatch",
    },
    {
        "name": "fails closed on unexpected archive member",
        "rustc_vv": RUSTC_VV_SAMPLE,
        "target": "x86_64-unknown-linux-gnu",
        "index_schema": "rapira-pgo-index/1",
        "tamper_archive": False,
        "tamper_profdata_sha": False,
        "meta_override": {},
        "extra_member": ("../escape.txt", b"bad"),
        "symlink_member": False,
        "error": "unexpected archive members",
    },
    {
        "name": "fails closed on non-regular symlink archive member",
        "rustc_vv": RUSTC_VV_SAMPLE,
        "target": "x86_64-unknown-linux-gnu",
        "index_schema": "rapira-pgo-index/1",
        "tamper_archive": False,
        "tamper_profdata_sha": False,
        "meta_override": {},
        "extra_member": None,
        "symlink_member": True,
        "error": "non-regular archive member",
    },
    {
        "name": "fails closed on pgo.json metadata mismatch",
        "rustc_vv": RUSTC_VV_SAMPLE,
        "target": "x86_64-unknown-linux-gnu",
        "index_schema": "rapira-pgo-index/1",
        "tamper_archive": False,
        "tamper_profdata_sha": False,
        "meta_override": {"sha": "9" * 40},
        "extra_member": None,
        "symlink_member": False,
        "error": "pgo.json sha mismatch",
    },
]

PGO_PROVENANCE_CASES = [
    {
        "name": "local profdata without sibling pgo.json records local provenance",
        "exists": True,
        "sibling": None,
        "expect_sha": None,
        "expect_created_at": None,
        "error": None,
    },
    {
        "name": "local profdata with matching sibling pgo.json copies sha and created_at",
        "exists": True,
        "sibling": {
            "sha": "2" * 40,
            "target": "x86_64-unknown-linux-gnu",
            "created_at": "2026-12-15T12:00:00Z",
            "rustc_release": "1.100.1",
            "llvm_version": "23.1.5",
        },
        "expect_sha": "2" * 40,
        "expect_created_at": "2026-12-15T12:00:00Z",
        "error": None,
    },
    {
        "name": "mismatched sibling rustc_release fails closed",
        "exists": True,
        "sibling": {
            "sha": "2" * 40,
            "target": "x86_64-unknown-linux-gnu",
            "rustc_release": "1.99.0",
            "llvm_version": "23.1.5",
        },
        "expect_sha": None,
        "expect_created_at": None,
        "error": "rustc_release mismatch",
    },
    {
        "name": "mismatched sibling profdata_sha256 fails closed",
        "exists": True,
        "sibling": {
            "target": "x86_64-unknown-linux-gnu",
            "rustc_release": "1.100.1",
            "llvm_version": "23.1.5",
            "profdata_sha256": "0" * 64,
        },
        "expect_sha": None,
        "expect_created_at": None,
        "error": "profdata_sha256 mismatch",
    },
    {
        "name": "partial sibling pgo.json missing rustc_release fails closed",
        "exists": True,
        "sibling": {
            "target": "x86_64-unknown-linux-gnu",
            "llvm_version": "23.1.5",
        },
        "expect_sha": None,
        "expect_created_at": None,
        "error": "rustc_release mismatch",
    },
    {
        "name": "missing profdata file fails closed",
        "exists": False,
        "sibling": None,
        "expect_sha": None,
        "expect_created_at": None,
        "error": "does not exist",
    },
]


class FetchPgoTest(unittest.TestCase):
    def test_prepare_pgo_release_round_trips_into_fetch_pgo(self):
        sha = "35af0e31c5bffbe8a085aa3ed543f673b0575741"
        raw_profdata = b"round-trip-profdata-bytes"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pgo_dir = root / "pgo"
            pgo_dir.mkdir()
            profdata = pgo_dir / "merged.profdata"
            profdata.write_bytes(raw_profdata)
            helper.write_pgo(
                pgo_dir / "pgo.json",
                profdata,
                sha,
                "x86_64-unknown-linux-gnu",
                RUSTC_VV_SAMPLE,
                "LLVM version 23.1.5-rust-1.100.1-stable",
                "PHP 8.6.1 (cli) (ZTS)",
                "1",
                "--cfg tokio_unstable -Cprofile-generate=/opt/bench/pgo/data",
                "/opt/bench/pgo/data/rapira-<tag>-%p%c.profraw",
                "--cfg tokio_unstable -Cprofile-use=<absolute path>/merged.profdata -Cllvm-args=-disable-vp",
                ["hello-rapira-worker"],
            )
            dist = root / "dist"
            published = rig_pgo.prepare_pgo_release([pgo_dir], dist, existing_index=None, release_assets=[])
            asset = published["assets"][0]
            got_profdata, got_prov = helper.fetch_pgo(
                root / "cache",
                "x86_64-unknown-linux-gnu",
                RUSTC_VV_SAMPLE,
                (dist / "pgo-index.json").as_uri(),
                dist.as_uri(),
            )
            self.assertEqual(got_profdata.read_bytes(), raw_profdata)
            prov = json.loads(got_prov.read_text())
            self.assertEqual(prov["profile_sha"], sha)
            self.assertEqual(prov["profile_asset"], asset)
            self.assertEqual(prov["profile_asset_sha256"], hashlib.sha256((dist / asset).read_bytes()).hexdigest())
            self.assertEqual(prov["profdata_sha256"], hashlib.sha256(raw_profdata).hexdigest())

    def _build_fixture(self, *, index_schema="rapira-pgo-index/1", tamper_archive=False, tamper_profdata_sha=False, meta_override=None, extra_member=None, symlink_member=False):
        sha = "2222222222222222222222222222222222222222"
        profdata_bytes = b"indexed-profdata-new"
        profdata_sha = hashlib.sha256(profdata_bytes).hexdigest()
        meta = {
            "sha": sha,
            "target": "x86_64-unknown-linux-gnu",
            "created_at": "2026-12-15T14:00:00Z",
            "profdata_sha256": profdata_sha,
            "rustc": "rustc 1.100.1 (20ddd0171 2026-11-25)",
            "rustc_release": "1.100.1",
            "llvm_version": "23.1.5",
            **(meta_override or {}),
        }
        archive_bytes, asset_sha, _ = make_pgo_archive(
            profdata_bytes,
            meta,
            extra_member=extra_member,
            symlink_member=symlink_member,
        )
        asset_name = f"pgo-{sha[:7]}-{asset_sha[:8]}-linux-x86_64.tar.gz"
        older_entry = make_index_entry("1" * 40, "2026-12-14T10:00:00Z")
        wrong_arch = make_index_entry("3" * 40, "2026-12-15T15:00:00Z", target="aarch64-unknown-linux-gnu")
        newest_entry = {
            **make_index_entry(sha, "2026-12-15T14:00:00Z", digest=asset_sha[:8]),
            "asset": asset_name,
            "asset_sha256": asset_sha,
            "profdata_sha256": ("f" * 64) if tamper_profdata_sha else profdata_sha,
        }
        index_bytes = json.dumps({"schema": index_schema, "profiles": [older_entry, wrong_arch, newest_entry]}).encode()
        served_archive = (archive_bytes + b"x") if tamper_archive else archive_bytes
        urls = {
            "https://example.test/pgo/pgo-index.json": index_bytes,
            f"https://example.test/pgo/{asset_name}": served_archive,
        }
        return urls, newest_entry, profdata_bytes

    def test_fetch_pgo(self):
        for case in FETCH_PGO_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                urls, entry, profdata_bytes = self._build_fixture(
                    index_schema=case["index_schema"],
                    tamper_archive=case["tamper_archive"],
                    tamper_profdata_sha=case["tamper_profdata_sha"],
                    meta_override=case["meta_override"],
                    extra_member=case["extra_member"],
                    symlink_member=case["symlink_member"],
                )
                calls = []

                def fetcher(url, *, _urls=urls, _calls=calls):
                    _calls.append(url)
                    return _urls[url]

                out_root = Path(tmp) / "pgo-cache"
                with mock.patch("box.helper._fetch_bytes", side_effect=fetcher):
                    if case["error"]:
                        with self.assertRaisesRegex(ValueError, case["error"]):
                            helper.fetch_pgo(
                                out_root,
                                case["target"],
                                case["rustc_vv"],
                                "https://example.test/pgo/pgo-index.json",
                                "https://example.test/pgo",
                            )
                        self.assertFalse((out_root / entry["profdata_sha256"][:16]).exists())
                    else:
                        profdata_path, prov_path = helper.fetch_pgo(
                            out_root,
                            case["target"],
                            case["rustc_vv"],
                            "https://example.test/pgo/pgo-index.json",
                            "https://example.test/pgo",
                        )
                        self.assertEqual(len(calls), 2)
                        self.assertEqual(profdata_path.read_bytes(), profdata_bytes)
                        prov = json.loads(prov_path.read_text())
                        self.assertEqual(prov["profile_sha"], entry["sha"])
                        self.assertEqual(prov["profile_asset"], entry["asset"])
                        self.assertEqual(prov["profile_asset_sha256"], entry["asset_sha256"])
                        self.assertEqual(prov["profdata_sha256"], entry["profdata_sha256"])
                        self.assertEqual(prov["target"], "x86_64-unknown-linux-gnu")
                        self.assertEqual(prov["rustc_release"], "1.100.1")
                        self.assertEqual(prov["llvm_version"], "23.1.5")

    def test_fetch_pgo_cache_hit_and_corruption_recovery(self):
        urls, _entry, profdata_bytes = self._build_fixture()
        calls = []

        def fetcher(url):
            calls.append(url)
            return urls[url]

        with tempfile.TemporaryDirectory() as tmp, mock.patch("box.helper._fetch_bytes", side_effect=fetcher):
            out_root = Path(tmp) / "pgo-cache"
            args = (out_root, "x86_64-unknown-linux-gnu", RUSTC_VV_SAMPLE, "https://example.test/pgo/pgo-index.json", "https://example.test/pgo")
            first = helper.fetch_pgo(*args)
            self.assertEqual(len(calls), 2)
            second = helper.fetch_pgo(*args)
            self.assertEqual(second, first)
            self.assertEqual(len(calls), 3)
            first[0].write_bytes(b"corrupted-cache")
            third = helper.fetch_pgo(*args)
            self.assertEqual(third, first)
            self.assertEqual(len(calls), 5)
            self.assertEqual(third[0].read_bytes(), profdata_bytes)

    def test_pgo_provenance(self):
        raw_profdata = b"local-profdata-bytes"
        profdata_sha = hashlib.sha256(raw_profdata).hexdigest()
        for case in PGO_PROVENANCE_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                profdata = root / "merged.profdata"
                if case["exists"]:
                    profdata.write_bytes(raw_profdata)
                if case["sibling"] is not None:
                    sibling = dict(case["sibling"])
                    sibling.setdefault("profdata_sha256", profdata_sha)
                    (root / "pgo.json").write_text(json.dumps(sibling))
                out = root / "out/local-provenance.json"
                if case["error"]:
                    with self.assertRaisesRegex(ValueError, case["error"]):
                        helper.pgo_provenance(profdata, "x86_64-unknown-linux-gnu", RUSTC_VV_SAMPLE, out)
                else:
                    got_profdata, got_prov = helper.pgo_provenance(profdata, "x86_64-unknown-linux-gnu", RUSTC_VV_SAMPLE, out)
                    self.assertEqual(got_profdata, profdata.resolve())
                    self.assertEqual(got_prov, out.resolve())
                    prov = json.loads(got_prov.read_text())
                    self.assertEqual(prov["source"], "local")
                    self.assertEqual(prov["profdata_sha256"], profdata_sha)
                    self.assertEqual(prov["target"], "x86_64-unknown-linux-gnu")
                    self.assertEqual(prov["rustc_release"], "1.100.1")
                    self.assertEqual(prov["llvm_version"], "23.1.5")
                    self.assertEqual(prov.get("profile_sha"), case["expect_sha"])
                    self.assertEqual(prov.get("created_at"), case["expect_created_at"])

    def test_pgo_provenance_cli_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profdata = root / "merged.profdata"
            profdata.write_bytes(b"cli-local-profdata")
            out = root / "prov.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(Path(helper.__file__).resolve()),
                    "pgo-provenance",
                    str(profdata),
                    "x86_64-unknown-linux-gnu",
                    RUSTC_VV_SAMPLE,
                    str(out),
                ],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            got_profdata, got_prov = proc.stdout.strip().split("\t")
            self.assertEqual(Path(got_profdata), profdata.resolve())
            self.assertEqual(Path(got_prov), out.resolve())
            self.assertEqual(json.loads(out.read_text())["source"], "local")


class FetchBytesAndWriteLoaderTest(unittest.TestCase):
    def test_fetch_bytes_retry_policy(self):
        import urllib.error

        def http_err(code: int) -> urllib.error.HTTPError:
            return urllib.error.HTTPError("https://example.test/x", code, f"HTTP {code}", {}, io.BytesIO())

        cases = [
            {"name": "200 returns immediately", "seq": [FakeResponse(b"ok")], "result": b"ok", "calls": 1, "sleeps": []},
            {"name": "404 fails immediately without retry", "seq": [http_err(404)], "error_code": 404, "calls": 1, "sleeps": []},
            {"name": "429 retries and succeeds", "seq": [http_err(429), FakeResponse(b"later")], "result": b"later", "calls": 2, "sleeps": [1]},
            {"name": "503 retries until exhausted", "seq": [http_err(503), http_err(503), http_err(503)], "error_code": 503, "calls": 3, "sleeps": [1, 2]},
        ]
        for case in cases:
            with self.subTest(name=case["name"]):
                sleeps = []
                with mock.patch("box.helper.urllib.request.urlopen", side_effect=case["seq"]) as urlopen, \
                        mock.patch("box.helper.time.sleep", side_effect=sleeps.append):
                    if "error_code" in case:
                        with self.assertRaises(urllib.error.HTTPError) as caught:
                            helper._fetch_bytes("https://example.test/x", retries=3)
                        self.assertEqual(caught.exception.code, case["error_code"])
                    else:
                        self.assertEqual(helper._fetch_bytes("https://example.test/x", retries=3), case["result"])
                self.assertEqual(urlopen.call_count, case["calls"])
                self.assertEqual(sleeps, case["sleeps"])

    def test_write_loader_writes_expected_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "nested/loader.json"
            helper.write_loader(out, "12345", "44a94c1", "wrk 4.0.0", "h2load nghttp2/1.68.0")
            self.assertEqual(json.loads(out.read_text()), {
                "instance_id": "12345",
                "wrk2_commit": "44a94c1",
                "wrk2_version": "wrk 4.0.0",
                "h2load_version": "h2load nghttp2/1.68.0",
            })
