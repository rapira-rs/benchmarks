import hashlib
import json
import re
import shlex
import subprocess
import sys
import tarfile
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from box import helper
from rig import pgo as rig_pgo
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
        "php": "PHP 8.6.1-dev (cli) (ZTS)",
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
            "PHP 8.6.1-dev (cli) (ZTS)",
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
                        rig_pgo.prepare_pgo_release(pgo_dir, out_dir, **kwargs)
                    self.assertFalse((out_dir / "pgo-index.json").exists())
                    continue
                result = rig_pgo.prepare_pgo_release(pgo_dir, out_dir, **kwargs)
                arch = rig_pgo.LINUX_TARGETS[case["target"]]
                expected_asset = f"pgo-{case['sha'][:7]}-{result['asset_sha256'][:8]}-{arch}.tar.gz"
                self.assertEqual(result["asset"], expected_asset)
                self.assertRegex(result["asset"], rig_pgo.ASSET_RE)
                self.assertEqual(result["prune"], case["expect_prune"])
                archive = out_dir / expected_asset
                self.assertEqual(result["asset_sha256"], hashlib.sha256(archive.read_bytes()).hexdigest())
                with tarfile.open(archive, "r:gz") as tar:
                    self.assertEqual(tar.getnames(), ["merged.profdata", "pgo.json"])
                index = json.loads((out_dir / "pgo-index.json").read_text())
                self.assertEqual(index["schema"], "rapira-pgo-index/1")
                expected_kept = [expected_asset if name == "<NEW>" else name for name in case["expect_kept_assets"]]
                self.assertEqual([row["asset"] for row in index["profiles"]], expected_kept)
                self.assertEqual(index["profiles"][0]["asset_sha256"], result["asset_sha256"])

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
