import shlex
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from rig.pgo import run_pgo
from rig.ssh import SshError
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
    ("start", ["pgo-hello-rapira-worker", "rapira", str(SERVER_VCPUS), "worker", "@RIG@/apps/hello/worker.php"]),
    ("probe", ["http://10.0.0.1:8080/?name=you"]),
    ("probe", ["http://10.0.0.1:8080/?name=you"]),
    ("load", ["125000", "10", "60"]),
    ("load", ["125000", "10", "60"]),
    ("stop", ["pgo-hello-rapira-worker"]),
    ("start", ["pgo-grpc-rapira", "rapira", str(SERVER_VCPUS), "grpc", "@RIG@/apps/grpc/php/dispatcher.php"]),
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
        "name": "load status errors fail the PGO pass and copy no profile",
        "overrides": {("loader-1", LOAD): load_reply(status=3)},
        "error": "errors",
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
                with mock.patch("rig.pgo.ensure_ttl"):
                    if case["error"]:
                        with self.assertRaisesRegex((RuntimeError, ValueError), case["error"]):
                            run_pgo(RIG, suite([WORKER, GRPC]), boxes, out, server_vcpus=SERVER_VCPUS, loader_threads=THREADS)
                    else:
                        run_pgo(RIG, suite([WORKER, GRPC]), boxes, out, server_vcpus=SERVER_VCPUS, loader_threads=THREADS)
                self.assertEqual([call(cmd) for _, cmd in boxes.calls], case["calls"])
                self.assertEqual([remote for _, remote in boxes.copies], case["copies"])

    def test_ttl_covers_the_build_and_every_target(self):
        # The build budget of 900 s, then 10 s warm-up + 60 s window + 20 s overhead per target, then the 300 s margin.
        boxes = FakeBoxes(replies(PGO_REPLIES))
        with tempfile.TemporaryDirectory() as tmp, mock.patch("rig.pgo.ensure_ttl") as ttl:
            run_pgo(RIG, suite([WORKER, GRPC]), boxes, Path(tmp), server_vcpus=SERVER_VCPUS, loader_threads=THREADS)
        ttl.assert_called_once_with(RIG.hosts, 900 + 2 * (10 + 60 + 20) + 300)
