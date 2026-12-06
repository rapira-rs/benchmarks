import shlex
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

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
