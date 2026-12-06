import tempfile
import unittest
from pathlib import Path

from rig.registry import (
    Stage,
    Suite,
    SuiteError,
    Target,
    load_suite,
    load_targets,
    plan_cells,
    suite_has_db,
)

ROOT = Path(__file__).resolve().parent.parent

VALID_TARGET = """
[grpc-rapira]
app = "grpc"
mode = "dispatcher"
proto = "grpc"
start = ["grpc", "@RIG@/apps/grpc/php/dispatcher.php"]
url = "/bench.v1.EchoService/Echo"
expect = "apps/grpc/expect.grpc"
body = "apps/grpc/echo.grpc"
"""

VALID_WEB_TARGET = """
[web-rapira-dispatcher]
app = "web"
mode = "dispatcher"
proto = "http1"
start = ["dispatcher", "@RIG@/apps/web/dispatcher.php", "@RIG@/servers/rapira/web.toml.tpl"]
url = "/api/item?id=1"
expect = "apps/web/expect/item.json"
script = "apps/web/load.lua"
probes = "apps/web/probes.toml"
"""

BASE = 'app = "hello"\nmode = "worker"\nproto = "http1"\nstart = []\nurl = "/"\nexpect = "e"\n'

# Each error case is a valid target with one field changed, added, or removed.
TARGET_ERROR_CASES = [
    {"name": "unknown app", "toml": "[t]\n" + BASE.replace('app = "hello"', 'app = "symfony"'), "message": "unknown app symfony"},
    {"name": "unknown mode", "toml": "[t]\n" + BASE.replace('mode = "worker"', 'mode = "cgi"'), "message": "unknown mode cgi"},
    {"name": "unknown proto", "toml": "[t]\n" + BASE.replace('proto = "http1"', 'proto = "http2"'), "message": "unknown proto http2"},
    {"name": "unexpected field", "toml": "[t]\n" + BASE + 'server = "rapira"\n', "message": "server"},
    {"name": "missing url", "toml": "[t]\n" + BASE.replace('url = "/"\n', ""), "message": "url"},
    {"name": "script on grpc target", "toml": VALID_TARGET + 'script = "apps/web/load.lua"\n', "message": "script requires proto http1"},
    {"name": "probes on grpc target", "toml": VALID_TARGET + 'probes = "apps/web/probes.toml"\n', "message": "probes requires proto http1"},
    {"name": "non-table env", "toml": "[t]\n" + BASE + 'env = "always_on"\n', "message": "env must be a table"},
    {"name": "non-string env value", "toml": "[t]\n" + BASE + "[t.env]\nOTEL_TRACES_SAMPLER = 1\n", "message": "value must be a string"},
    {"name": "invalid env key", "toml": "[t]\n" + BASE + '[t.env]\n"bad-key" = "1"\n', "message": "invalid env key"},
    {"name": "lowercase env key", "toml": "[t]\n" + BASE + '[t.env]\notel_sampler = "1"\n', "message": "invalid env key"},
    {"name": "empty env key", "toml": "[t]\n" + BASE + '[t.env]\n"" = "1"\n', "message": "invalid env key"},
    {"name": "env overrides DB_HOST", "toml": "[t]\n" + BASE + '[t.env]\nDB_HOST = "10.0.0.1"\n', "message": "env cannot override DB_HOST"},
    {"name": "env overrides OTEL_SINK_PORT", "toml": "[t]\n" + BASE + '[t.env]\nOTEL_SINK_PORT = "4319"\n', "message": "env cannot override OTEL_SINK_PORT"},
    {"name": "env overrides BENCH", "toml": "[t]\n" + BASE + '[t.env]\nBENCH = "/tmp/bench"\n', "message": "env cannot override BENCH"},
]


def target(name: str, app: str = "hello", proto: str = "http1") -> Target:
    return Target(
        name=name,
        app=app,
        mode="worker",
        proto=proto,
        start=("worker", "@RIG@/apps/hello/worker.php"),
        url="/?name=you",
        expect="apps/hello/expect.txt",
    )


REGISTRY = {
    "hello-a": target("hello-a"),
    "hello-b": target("hello-b"),
    "hello-c": target("hello-c"),
    "grpc-a": target("grpc-a", app="grpc", proto="grpc"),
    "db-a": target("db-a", app="db", proto="http1"),
}

RATE_STAGE = """[stages.rate]
warmup_s = 11
duration_s = 15

[stages.rate.rates]
hello-a = 60000
hello-c = 16000
"""

CAP_STAGE = """[stages.cap]
warmup_s = 5
duration_s = 15
processes = 2

[stages.cap.rates]
hello-a = 300000
hello-c = 60000
"""

SUITE_DEFAULTS = {
    "rounds": 1,
    "targets": '["hello-a", "hello-c"]',
    "connections": "http1 = 1000\ngrpc = 100",
    "streams": 100,
    "stages": RATE_STAGE + "\n" + CAP_STAGE,
}

SUITE_TEMPLATE = """name = "test"
rounds = {rounds}
smoke = false
targets = {targets}

[connections]
{connections}

[grpc]
streams = {streams}

{stages}
"""

SUITE_ERROR_CASES = [
    {"name": "unknown target", "fields": {"targets": '["hello-a", "hello-z"]'}, "loaders": 1, "message": "unknown target hello-z"},
    {"name": "target listed twice", "fields": {"targets": '["hello-a", "hello-a"]'}, "loaders": 1, "message": "target hello-a is listed twice"},
    {"name": "zero rounds", "fields": {"rounds": 0}, "loaders": 1, "message": "rounds 0 is under 1"},
    {
        "name": "no connections for the proto of a target",
        "fields": {"targets": '["hello-a", "grpc-a"]', "connections": "http1 = 1000"},
        "loaders": 1,
        "message": "no connections for proto grpc",
    },
    # 1000 % 3 = 1. The connection check comes before the stage checks.
    {"name": "connections not a multiple of three loaders", "fields": {}, "loaders": 3, "message": "connections 1000 of proto http1 is not a multiple of 3 loaders"},
    {"name": "no cap stage", "fields": {"stages": RATE_STAGE}, "loaders": 1, "message": "suite.toml: the stages are ['rate']; a suite has exactly the stages rate and cap"},
    {
        "name": "a third stage kind",
        "fields": {"stages": RATE_STAGE + "\n" + CAP_STAGE + "\n[stages.warm]\nwarmup_s = 0\nduration_s = 15\n"},
        "loaders": 1,
        "message": "suite.toml: the stages are ['cap', 'rate', 'warm']; a suite has exactly the stages rate and cap",
    },
    # MIN_DURATION_S is 15.
    {
        "name": "rate duration one second under the minimum",
        "fields": {"stages": RATE_STAGE.replace("duration_s = 15", "duration_s = 14") + "\n" + CAP_STAGE},
        "loaders": 1,
        "message": "suite.toml: stages.rate: duration_s 14 is under 15",
    },
    {
        "name": "negative cap warm-up",
        "fields": {"stages": RATE_STAGE + "\n" + CAP_STAGE.replace("warmup_s = 5", "warmup_s = -1")},
        "loaders": 1,
        "message": "suite.toml: stages.cap: warmup_s -1 is negative",
    },
    {
        "name": "processes set in the rate stage",
        "fields": {"stages": RATE_STAGE.replace("duration_s = 15\n", "duration_s = 15\nprocesses = 8\n") + "\n" + CAP_STAGE},
        "loaders": 1,
        "message": "suite.toml: stages.rate: processes is set",
    },
    {
        "name": "cap stage without processes",
        "fields": {"stages": RATE_STAGE + "\n" + CAP_STAGE.replace("processes = 2\n", "")},
        "loaders": 1,
        "message": "suite.toml: stages.cap: processes is missing",
    },
    {
        "name": "cap stage with zero processes",
        "fields": {"stages": RATE_STAGE + "\n" + CAP_STAGE.replace("processes = 2", "processes = 0")},
        "loaders": 1,
        "message": "suite.toml: stages.cap: processes 0 is under 1",
    },
    {
        "name": "no rate for a target in the cap stage",
        "fields": {"stages": RATE_STAGE + "\n" + CAP_STAGE.replace("hello-c = 60000\n", "")},
        "loaders": 1,
        "message": "suite.toml: stages.cap: no rate for target hello-c",
    },
    # hello-b is in the registry but not in the suite targets.
    {
        "name": "rate for a name that is not a suite target",
        "fields": {"stages": RATE_STAGE + "hello-b = 60000\n\n" + CAP_STAGE},
        "loaders": 1,
        "message": "suite.toml: stages.rate: a rate for hello-b, which is not a suite target",
    },
    # 60001 % 2 = 1.
    {
        "name": "rate not a multiple of two loaders",
        "fields": {"stages": RATE_STAGE.replace("hello-a = 60000", "hello-a = 60001") + "\n" + CAP_STAGE},
        "loaders": 2,
        "message": "suite.toml: stages.rate: rate 60001 of target hello-a is not a multiple of 2 loaders",
    },
    # 150 / 2 = 75 req/s per loader over 100 / 2 = 50 gRPC connections does not divide evenly.
    {
        "name": "grpc rate not a multiple of grpc connections",
        "fields": {
            "targets": '["grpc-a"]',
            "stages": "[stages.rate]\nwarmup_s = 11\nduration_s = 15\n[stages.rate.rates]\ngrpc-a = 150\n\n"
                      "[stages.cap]\nwarmup_s = 5\nduration_s = 15\nprocesses = 2\n[stages.cap.rates]\ngrpc-a = 200\n",
        },
        "loaders": 2,
        "message": "rate 150 of gRPC target grpc-a is not a positive multiple of 100 gRPC connections",
    },
    # 50 < 100 connections would pass --rps 0 to h2load.
    {
        "name": "grpc rate below grpc connections",
        "fields": {
            "targets": '["grpc-a"]',
            "stages": "[stages.rate]\nwarmup_s = 11\nduration_s = 15\n[stages.rate.rates]\ngrpc-a = 50\n\n"
                      "[stages.cap]\nwarmup_s = 5\nduration_s = 15\nprocesses = 2\n[stages.cap.rates]\ngrpc-a = 200\n",
        },
        "loaders": 2,
        "message": "rate 50 of gRPC target grpc-a is not a positive multiple of 100 gRPC connections",
    },
    {
        "name": "worker override for a target not in suite fails",
        "fields": {"stages": RATE_STAGE + "\n[stages.rate.workers]\nhello-b = 16\n\n" + CAP_STAGE},
        "loaders": 1,
        "message": "suite.toml: stages.rate: workers for hello-b, which is not a suite target",
    },
    {
        "name": "worker override under 1 fails",
        "fields": {"stages": RATE_STAGE + "\n[stages.rate.workers]\nhello-a = 0\n\n" + CAP_STAGE},
        "loaders": 1,
        "message": "suite.toml: stages.rate: workers 0 of target hello-a is under 1",
    },
]

SUITE_OK_CASES = [
    {
        # 15 s is MIN_DURATION_S, a warm-up of 0 s is valid, and every rate and connection count divides by 2 loaders.
        "name": "minimum duration, zero warm-up, and two loaders",
        "fields": {"targets": '["hello-c", "hello-a"]', "stages": RATE_STAGE.replace("warmup_s = 11", "warmup_s = 0") + "\n" + CAP_STAGE},
        "loaders": 2,
        "has_db": False,
        "expected": Suite(
            name="test",
            rounds=1,
            smoke=False,
            connections={"http1": 1000, "grpc": 100},
            grpc_streams=100,
            targets=(REGISTRY["hello-c"], REGISTRY["hello-a"]),
            stages={
                "rate": Stage(warmup_s=0, duration_s=15, processes=None, rates={"hello-a": 60000, "hello-c": 16000}),
                "cap": Stage(warmup_s=5, duration_s=15, processes=2, rates={"hello-a": 300000, "hello-c": 60000}),
            },
        ),
    },
    {
        "name": "per-target worker overrides load cleanly on rate and cap stages",
        "fields": {
            "targets": '["hello-a", "db-a"]',
            "stages": (
                "[stages.rate]\nwarmup_s = 11\nduration_s = 15\n"
                "[stages.rate.rates]\nhello-a = 60000\ndb-a = 10000\n"
                "[stages.rate.workers]\ndb-a = 32\n\n"
                "[stages.cap]\nwarmup_s = 5\nduration_s = 15\nprocesses = 2\n"
                "[stages.cap.rates]\nhello-a = 300000\ndb-a = 40000\n"
                "[stages.cap.workers]\ndb-a = 32\n"
            ),
        },
        "loaders": 2,
        "has_db": True,
        "expected": Suite(
            name="test",
            rounds=1,
            smoke=False,
            connections={"http1": 1000, "grpc": 100},
            grpc_streams=100,
            targets=(REGISTRY["hello-a"], REGISTRY["db-a"]),
            stages={
                "rate": Stage(warmup_s=11, duration_s=15, processes=None, rates={"hello-a": 60000, "db-a": 10000}, workers={"db-a": 32}),
                "cap": Stage(warmup_s=5, duration_s=15, processes=2, rates={"hello-a": 300000, "db-a": 40000}, workers={"db-a": 32}),
            },
        ),
    },
]

PLAN_CASES = [
    {
        # Round 1 runs base then new. The rate pair of a target runs before its cap pair.
        "name": "one round of two targets",
        "rounds": 1,
        "targets": ("a", "b"),
        "expected": [
            "r1-base-rate-a", "r1-new-rate-a", "r1-base-cap-a", "r1-new-cap-a",
            "r1-base-rate-b", "r1-new-rate-b", "r1-base-cap-b", "r1-new-cap-b",
        ],
    },
    {
        # Round r starts at target index (r - 1) % 3: a, then b, then c.
        # Odd rounds run base then new, even rounds new then base.
        "name": "three rounds of three targets rotate the targets and alternate the builds",
        "rounds": 3,
        "targets": ("a", "b", "c"),
        "expected": [
            "r1-base-rate-a", "r1-new-rate-a", "r1-base-cap-a", "r1-new-cap-a",
            "r1-base-rate-b", "r1-new-rate-b", "r1-base-cap-b", "r1-new-cap-b",
            "r1-base-rate-c", "r1-new-rate-c", "r1-base-cap-c", "r1-new-cap-c",
            "r2-new-rate-b", "r2-base-rate-b", "r2-new-cap-b", "r2-base-cap-b",
            "r2-new-rate-c", "r2-base-rate-c", "r2-new-cap-c", "r2-base-cap-c",
            "r2-new-rate-a", "r2-base-rate-a", "r2-new-cap-a", "r2-base-cap-a",
            "r3-base-rate-c", "r3-new-rate-c", "r3-base-cap-c", "r3-new-cap-c",
            "r3-base-rate-a", "r3-new-rate-a", "r3-base-cap-a", "r3-new-cap-a",
            "r3-base-rate-b", "r3-new-rate-b", "r3-base-cap-b", "r3-new-cap-b",
        ],
    },
]

class LoadTargetsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def write(self, text: str) -> Path:
        path = Path(self.tmp.name) / "targets.toml"
        path.write_text(text)
        return path

    def test_start_becomes_tuple(self):
        got = load_targets(self.write(VALID_TARGET))
        self.assertEqual(
            got,
            {
                "grpc-rapira": Target(
                    name="grpc-rapira",
                    app="grpc",
                    mode="dispatcher",
                    proto="grpc",
                    start=("grpc", "@RIG@/apps/grpc/php/dispatcher.php"),
                    url="/bench.v1.EchoService/Echo",
                    expect="apps/grpc/expect.grpc",
                    body="apps/grpc/echo.grpc",
                )
            },
        )

    def test_web_target_loads_script_and_probes(self):
        got = load_targets(self.write(VALID_WEB_TARGET))
        self.assertEqual(
            got,
            {
                "web-rapira-dispatcher": Target(
                    name="web-rapira-dispatcher",
                    app="web",
                    mode="dispatcher",
                    proto="http1",
                    start=("dispatcher", "@RIG@/apps/web/dispatcher.php", "@RIG@/servers/rapira/web.toml.tpl"),
                    url="/api/item?id=1",
                    expect="apps/web/expect/item.json",
                    script="apps/web/load.lua",
                    probes="apps/web/probes.toml",
                )
            },
        )

    def test_target_loads_env(self):
        got = load_targets(self.write("[t]\n" + BASE + '[t.env]\nOTEL_TRACES_SAMPLER = "always_on"\n'))
        self.assertEqual(got["t"].env, {"OTEL_TRACES_SAMPLER": "always_on"})

    def test_invalid_target(self):
        for case in TARGET_ERROR_CASES:
            with self.subTest(name=case["name"]):
                with self.assertRaises(SuiteError) as ctx:
                    load_targets(self.write(case["toml"]))
                self.assertIn(case["message"], str(ctx.exception))


class LoadSuiteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def write(self, fields: dict) -> Path:
        path = Path(self.tmp.name) / "suite.toml"
        path.write_text(SUITE_TEMPLATE.format(**(SUITE_DEFAULTS | fields)))
        return path

    def test_invalid_suite(self):
        for case in SUITE_ERROR_CASES:
            with self.subTest(name=case["name"]):
                with self.assertRaises(SuiteError) as ctx:
                    load_suite(self.write(case["fields"]), REGISTRY, case["loaders"])
                self.assertIn(case["message"], str(ctx.exception))

    def test_valid_suite(self):
        for case in SUITE_OK_CASES:
            with self.subTest(name=case["name"]):
                loaded = load_suite(self.write(case["fields"]), REGISTRY, case["loaders"])
                self.assertEqual(loaded, case["expected"])
                self.assertEqual(suite_has_db(loaded), case["has_db"])


class PlanCellsTest(unittest.TestCase):
    def test_order(self):
        for case in PLAN_CASES:
            with self.subTest(name=case["name"]):
                targets = tuple(target(name) for name in case["targets"])
                rates = {name: 1000 for name in case["targets"]}
                suite = Suite(
                    name="test",
                    rounds=case["rounds"],
                    smoke=False,
                    connections={"http1": 1000},
                    grpc_streams=100,
                    targets=targets,
                    stages={
                        "rate": Stage(warmup_s=11, duration_s=15, processes=None, rates=rates),
                        "cap": Stage(warmup_s=5, duration_s=15, processes=2, rates=rates),
                    },
                )
                self.assertEqual([cell.key for cell in plan_cells(suite)], case["expected"])


class ShippedSuitesTest(unittest.TestCase):
    def setUp(self):
        self.registry = load_targets(ROOT / "suites/targets.toml")

    def test_ci_suite_invariants(self):
        suite = load_suite(ROOT / "suites/ci.toml", self.registry, 2)
        self.assertTrue(suite.base)
        self.assertFalse(suite.smoke)
        self.assertGreaterEqual(suite.rounds, 1)
        self.assertEqual(
            set(self.registry) - {t.name for t in suite.targets},
            {
                "db-rapira-dispatcher-fiber",
                "hello-rapira-dispatcher-otel-off",
                "hello-rapira-dispatcher-otel-on",
                "web-rapira-dispatcher-otel-off",
                "web-rapira-dispatcher-otel-on",
                "grpc-rapira-otel-off",
                "grpc-rapira-otel-on",
            },
        )

    def test_shipped_suites_cover_registry(self):
        covered = set()
        suite_paths = sorted(p for p in (ROOT / "suites").glob("*.toml") if p.name != "targets.toml")
        self.assertTrue(suite_paths)
        for path in suite_paths:
            with self.subTest(suite=path.name):
                suite = load_suite(path, self.registry, 2)
                self.assertEqual(suite.name, path.stem)
                self.assertGreaterEqual(suite.rounds, 1)
                for target in suite.targets:
                    covered.add(target.name)
                    self.assertTrue((ROOT / target.expect).is_file(), target.expect)
                    if target.body:
                        self.assertTrue((ROOT / target.body).is_file(), target.body)
                    if target.script:
                        self.assertTrue((ROOT / target.script).is_file(), target.script)
                    if target.probes:
                        self.assertTrue((ROOT / target.probes).is_file(), target.probes)
        self.assertEqual(covered, set(self.registry))


if __name__ == "__main__":
    unittest.main()
