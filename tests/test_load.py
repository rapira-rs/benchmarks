"""Tests for box/load.sh with a fake wrk2 and a fake h2load, and for loader/wrk2-report.lua under luajit."""

import json
import os
import shutil
import subprocess
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOAD = ROOT / "box" / "load.sh"
REPORT = ROOT / "loader" / "wrk2-report.lua"

URL = "http://10.0.1.5:8080/?name=you"
GRPC_URL = "http://10.0.1.5:8080/bench.v1.EchoService/Echo"
BODY_FILE = str(ROOT / "apps" / "grpc" / "echo.grpc")

# The RESULT line of the rig contract without tool and late_ms, as the wrk2 reporter prints it.
# 17499989 requests in 70.000867 s is 249996.746 req/s with 3 decimals.
REPORTER_RESULT = {
    "requests": 17499989,
    "bytes": 2204998614,
    "errors": {"connect": 0, "read": 0, "write": 0, "status": 0, "timeout": 0},
    "latency_us": {"mean": 689.5, "p50": 689, "p90": 1111, "p95": 1175, "p99": 1264, "p999": 1351, "max": 2822},
    "requests_per_sec": 249996.746,
}
HUMAN_LINES = ["Running 70s test @ http://10.0.1.5:8080/?name=you", "  8 threads and 5000 connections"]
TOOL_OUTPUT = "\n".join(HUMAN_LINES + ["RESULT " + json.dumps(REPORTER_RESULT)]) + "\n"
FAILED_OUTPUT = "unable to connect to 10.0.1.5:8080 Connection refused\n"

# The h2load summary has no RESULT line. The RESULT line comes from loader/h2load-report.py on the
# per-request log, which the fake h2load writes from FAKE_LOG_ROWS.
H2LOAD_LINES = ["starting benchmark...", "finished in 70.01s, 1000.00 req/s, 87.89KB/s"]
H2LOAD_OUTPUT = "\n".join(H2LOAD_LINES) + "\n"
# Two requests of 500 and 700 us in a 60 s window: 2 / 60 = 0.033 req/s, p50 is the first value.
H2LOAD_ROWS = "1700000000000000\t200\t700\n1700000000000100\t200\t500\n"
H2LOAD_RESULT = {
    "requests": 2,
    "bytes": 0,
    "errors": {"connect": 0, "read": 0, "write": 0, "status": 0, "timeout": 0},
    "latency_us": {"mean": 600.0, "p50": 500, "p90": 700, "p95": 700, "p99": 700, "p999": 700, "max": 700},
    "requests_per_sec": 0.033,
}

# The fake tool writes its arguments and the soft descriptor limit to FAKE_LOG, writes FAKE_LOG_ROWS
# to the file after --log-file when that option is present, prints FAKE_OUTPUT, and exits with FAKE_EXIT.
FAKE_TOOL = textwrap.dedent("""\
    #!/usr/bin/env python3
    import json, os, resource, sys
    with open(os.environ["FAKE_LOG"], "w") as f:
        json.dump({"argv": sys.argv[1:], "nofile": resource.getrlimit(resource.RLIMIT_NOFILE)[0]}, f)
    if "--log-file" in sys.argv:
        with open(sys.argv[sys.argv.index("--log-file") + 1], "w") as f:
            f.write(os.environ.get("FAKE_LOG_ROWS", ""))
    with open(os.environ["FAKE_OUTPUT"]) as f:
        sys.stdout.write(f.read())
    sys.exit(int(os.environ["FAKE_EXIT"]))
    """)

# 2 s of warm-up and 10 s of measurement: wrk runs 12 s.
WRK_ARGV = ["-t", "4", "-c", "64", "-d", "12s", "--latency", "-s", str(REPORT), URL]
# 10 s of warm-up and 60 s of measurement: wrk2 runs 70 s.
WRK2_ARGV = ["-t", "8", "-c", "5000", "-d", "70s", "-R", "250000", "--latency", "-s", str(REPORT), URL]
# 100000 req/s over 100 connections is 1000 req/s per client. LOG stands for the temporary log file.
H2LOAD_ARGV = [
    "-t", "8", "-c", "100", "-m", "100", "--rps", "1000", "--warm-up-time", "10", "-D", "60", "-d", BODY_FILE,
    "-H", "content-type: application/grpc", "-H", "te: trailers", "--log-file", "LOG", GRPC_URL,
]

CUSTOM_SCRIPT = str(ROOT / "apps" / "web" / "load.lua")
WRK_CUSTOM_ARGV = ["-t", "4", "-c", "64", "-d", "12s", "--latency", "-s", CUSTOM_SCRIPT, URL]
WRK2_CUSTOM_ARGV = ["-t", "8", "-c", "5000", "-d", "70s", "-R", "250000", "--latency", "-s", CUSTOM_SCRIPT, URL]

# EPOCH in args is replaced with time.time() + epoch_offset. late_ms is the
# inclusive range the script must report. A future epoch is 0.5 s ahead, which
# is more than the start-up time of bash and python3, so late_ms is 0.
LOAD_CASES = [
    {
        "name": "wrk get with a future epoch",
        "args": ["wrk", "EPOCH", "4", "64", "2", "10", URL],
        "epoch_offset": 0.5,
        "output": TOOL_OUTPUT,
        "lines": HUMAN_LINES,
        "argv": WRK_ARGV,
        "result": REPORTER_RESULT,
        "late_ms": (0, 0),
    },
    {
        "name": "wrk with relative custom lua script",
        "args": ["wrk", "EPOCH", "4", "64", "2", "10", URL, "apps/web/load.lua"],
        "epoch_offset": 0.5,
        "output": TOOL_OUTPUT,
        "lines": HUMAN_LINES,
        "argv": WRK_CUSTOM_ARGV,
        "result": REPORTER_RESULT,
        "late_ms": (0, 0),
    },
    {
        "name": "wrk2 get with a future epoch",
        "args": ["wrk2", "EPOCH", "250000", "8", "5000", "10", "60", URL],
        "epoch_offset": 0.5,
        "output": TOOL_OUTPUT,
        "lines": HUMAN_LINES,
        "argv": WRK2_ARGV,
        "result": REPORTER_RESULT,
        "late_ms": (0, 0),
    },
    {
        "name": "wrk2 with relative custom lua script",
        "args": ["wrk2", "EPOCH", "250000", "8", "5000", "10", "60", URL, "apps/web/load.lua"],
        "epoch_offset": 0.5,
        "output": TOOL_OUTPUT,
        "lines": HUMAN_LINES,
        "argv": WRK2_CUSTOM_ARGV,
        "result": REPORTER_RESULT,
        "late_ms": (0, 0),
    },
    {
        "name": "wrk2 with absolute custom lua script",
        "args": ["wrk2", "EPOCH", "250000", "8", "5000", "10", "60", URL, CUSTOM_SCRIPT],
        "epoch_offset": 0.5,
        "output": TOOL_OUTPUT,
        "lines": HUMAN_LINES,
        "argv": WRK2_CUSTOM_ARGV,
        "result": REPORTER_RESULT,
        "late_ms": (0, 0),
    },
    {
        "name": "wrk2 5 s late reports positive late_ms",
        "args": ["wrk2", "EPOCH", "250000", "8", "5000", "10", "60", URL],
        # The epoch is 5 s in the past, so late_ms is 5000 plus the start-up time of the script.
        "epoch_offset": -5,
        "output": TOOL_OUTPUT,
        "lines": HUMAN_LINES,
        "argv": WRK2_ARGV,
        "result": REPORTER_RESULT,
        "late_ms": (5000, 5999),
    },
    {
        "name": "h2load grpc stage with a relative body",
        "args": ["h2load", "EPOCH", "100000", "8", "100", "100", "10", "60", GRPC_URL, "apps/grpc/echo.grpc"],
        "epoch_offset": 0.5,
        "output": H2LOAD_OUTPUT,
        "lines": H2LOAD_LINES,
        "argv": H2LOAD_ARGV,
        "result": H2LOAD_RESULT,
        "late_ms": (0, 0),
    },
    {
        "name": "h2load keeps an absolute body path",
        "args": ["h2load", "EPOCH", "100000", "8", "100", "100", "10", "60", GRPC_URL, BODY_FILE],
        "epoch_offset": 0.5,
        "output": H2LOAD_OUTPUT,
        "lines": H2LOAD_LINES,
        "argv": H2LOAD_ARGV,
        "result": H2LOAD_RESULT,
        "late_ms": (0, 0),
    },
]

# The tool fails and prints no RESULT line. load.sh keeps the output and exits 0.
MISSING_RESULT_CASES = [
    {"name": "wrk failure", "args": ["wrk", "0", "4", "64", "2", "10", URL]},
    {"name": "wrk2 failure", "args": ["wrk2", "0", "250000", "8", "5000", "10", "60", URL]},
    {"name": "h2load failure", "args": ["h2load", "0", "100000", "8", "100", "100", "10", "60", GRPC_URL, BODY_FILE]},
]

USAGE_CASES = [
    {"name": "unknown tool", "args": ["k6", "0", "1", "1", "1", "1", "1", URL]},
    {"name": "wrk without a url", "args": ["wrk", "0", "4", "64", "2", "10"]},
    {"name": "wrk with an extra argument", "args": ["wrk", "0", "4", "64", "2", "10", URL, "loader/wrk2-report.lua", "GET"]},
    {"name": "wrk2 without a url", "args": ["wrk2", "0", "250000", "8", "5000", "10", "60"]},
    {"name": "wrk2 with an extra argument", "args": ["wrk2", "0", "250000", "8", "5000", "10", "60", URL, "loader/wrk2-report.lua", "GET"]},
    {"name": "h2load without a body file", "args": ["h2load", "0", "100000", "8", "100", "100", "10", "60", GRPC_URL]},
    {"name": "h2load with an extra argument", "args": ["h2load", "0", "100000", "8", "100", "100", "10", "60", GRPC_URL, BODY_FILE, "POST"]},
    {"name": "no arguments", "args": []},
]


class LoadScriptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        tmp = Path(self.tmp.name)
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        for name in ("wrk", "wrk2", "h2load"):
            path = bin_dir / name
            path.write_text(FAKE_TOOL)
            path.chmod(0o755)
        self.log = tmp / "fake.json"
        self.output = tmp / "output.txt"
        env = dict(os.environ)
        env.update(PATH=f"{bin_dir}:{env['PATH']}", FAKE_LOG=str(self.log), FAKE_OUTPUT=str(self.output), FAKE_LOG_ROWS=H2LOAD_ROWS)
        self.env = env

    def load(self, args, output, exit_code):
        self.output.write_text(output)
        env = dict(self.env, FAKE_EXIT=str(exit_code))
        return subprocess.run(["bash", str(LOAD)] + args, env=env, capture_output=True, text=True, timeout=30, check=False)

    def test_rewrites_result(self):
        for case in LOAD_CASES:
            with self.subTest(name=case["name"]):
                epoch = time.time() + case["epoch_offset"]
                args = [f"{epoch:.3f}" if a == "EPOCH" else a for a in case["args"]]
                proc = self.load(args, case["output"], 0)
                done = time.time()
                self.assertEqual(proc.returncode, 0, proc.stderr)
                lines = proc.stdout.splitlines()
                self.assertEqual(lines[:-1], case["lines"])
                self.assertTrue(lines[-1].startswith("RESULT "))
                result = json.loads(lines[-1][len("RESULT "):])
                low, high = case["late_ms"]
                self.assertGreaterEqual(result["late_ms"], low)
                self.assertLessEqual(result["late_ms"], high)
                self.assertEqual(result, {"tool": case["args"][0], "late_ms": result["late_ms"], **case["result"]})
                self.assertGreaterEqual(done, epoch)
                fake = json.loads(self.log.read_text())
                argv = fake["argv"]
                if "--log-file" in argv:
                    # The log file is a temporary file that the script removes.
                    index = argv.index("--log-file") + 1
                    self.assertFalse(Path(argv[index]).exists())
                    argv[index] = "LOG"
                self.assertEqual(argv, case["argv"])
                # 5000 connections need 5000 descriptors and more; the script raises the soft limit to 65536 before the tool runs.
                self.assertGreaterEqual(fake["nofile"], 5000)

    def test_missing_result_keeps_output(self):
        for case in MISSING_RESULT_CASES:
            with self.subTest(name=case["name"]):
                proc = self.load(case["args"], FAILED_OUTPUT, 1)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout, FAILED_OUTPUT)

    def test_usage(self):
        for case in USAGE_CASES:
            with self.subTest(name=case["name"]):
                proc = self.load(case["args"], TOOL_OUTPUT, 0)
                self.assertEqual(proc.returncode, 2)
                self.assertIn("usage: load.sh", proc.stderr)
                self.assertEqual(proc.stdout, "")


DONE_HARNESS = textwrap.dedent("""\
    dofile(arg[1])
    local pct = {{ [50] = {p50}, [90] = {p90}, [95] = {p95}, [99] = {p99}, [99.9] = {p999} }}
    local latency = {{ mean = {mean}, max = {max} }}
    function latency:percentile(p) return pct[p] end
    done({{ duration = {duration}, requests = {requests}, bytes = {bytes},
      errors = {{ connect = {connect}, read = {read}, write = {write}, status = {status}, timeout = {timeout} }} }},
      latency, nil)
    """)

DONE_CASES = [
    {
        # 39989 requests in 20.000867 s is 1999.3633 req/s, printed with 3 decimals.
        "name": "contract sample",
        "stats": {"duration": 20000867, "requests": 39989, "bytes": 5038614, "connect": 0, "read": 0, "write": 0,
                  "status": 0, "timeout": 0, "mean": 689.5, "p50": 689, "p90": 1111, "p95": 1175, "p99": 1264,
                  "p999": 1351, "max": 2822},
        "result": {
            "requests": 39989,
            "bytes": 5038614,
            "errors": {"connect": 0, "read": 0, "write": 0, "status": 0, "timeout": 0},
            "latency_us": {"mean": 689.5, "p50": 689, "p90": 1111, "p95": 1175, "p99": 1264, "p999": 1351,
                           "max": 2822},
            "requests_per_sec": 1999.363,
        },
    },
    {
        # An empty histogram gives a NaN mean, and a zero duration gives no rate. Both print as 0.
        "name": "empty histogram and zero duration",
        "stats": {"duration": 0, "requests": 0, "bytes": 0, "connect": 0, "read": 0, "write": 0, "status": 0,
                  "timeout": 0, "mean": "0/0", "p50": 0, "p90": 0, "p95": 0, "p99": 0, "p999": 0, "max": 0},
        "result": {
            "requests": 0, "bytes": 0,
            "errors": {"connect": 0, "read": 0, "write": 0, "status": 0, "timeout": 0},
            "latency_us": {"mean": 0, "p50": 0, "p90": 0, "p95": 0, "p99": 0, "p999": 0, "max": 0},
            "requests_per_sec": 0,
        },
    },
    {
        # 20000 requests in 10 s is 2000 req/s. The error counters pass through.
        "name": "error counters pass through",
        "stats": {"duration": 10000000, "requests": 20000, "bytes": 1000000, "connect": 1, "read": 2, "write": 3,
                  "status": 12, "timeout": 4, "mean": 1500.25, "p50": 1400, "p90": 2000, "p95": 2100, "p99": 2500,
                  "p999": 3000, "max": 4000},
        "result": {
            "requests": 20000, "bytes": 1000000,
            "errors": {"connect": 1, "read": 2, "write": 3, "status": 12, "timeout": 4},
            "latency_us": {"mean": 1500.25, "p50": 1400, "p90": 2000, "p95": 2100, "p99": 2500, "p999": 3000,
                           "max": 4000},
            "requests_per_sec": 2000,
        },
    },
]


@unittest.skipUnless(shutil.which("luajit"), "luajit is not installed")
class Wrk2ReportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def luajit(self, source):
        harness = self.dir / "harness.lua"
        harness.write_text(source)
        proc = subprocess.run(["luajit", str(harness), str(REPORT)], capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def test_done_prints_result(self):
        for case in DONE_CASES:
            with self.subTest(name=case["name"]):
                out = self.luajit(DONE_HARNESS.format(**case["stats"]))
                self.assertTrue(out.startswith("RESULT "))
                self.assertEqual(json.loads(out[len("RESULT "):]), case["result"])

    def test_web_script_cycles_twenty_requests_and_prints_result(self):
        harness = textwrap.dedent("""\
            wrk = {}
            function wrk.format(method, path, headers, body)
              local ct = headers and headers["Content-Type"] or ""
              local ae = headers and headers["Accept-Encoding"] or ""
              return table.concat({method, path, ct, ae, tostring(body and #body or 0)}, "|")
            end
            dofile(arg[1])
            init({})
            for i = 1, 21 do
              io.write("REQ " .. request() .. "\\n")
            end
            local latency = { mean = 500, max = 1000 }
            function latency:percentile(p) return 500 end
            done({ duration = 10000000, requests = 2000, bytes = 100000,
              errors = { connect = 0, read = 0, write = 0, status = 0, timeout = 0 } }, latency, nil)
            """)
        script = self.dir / "web_harness.lua"
        script.write_text(harness)
        proc = subprocess.run(["luajit", str(script), str(ROOT / "apps/web/load.lua")], capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = proc.stdout.splitlines()
        reqs = [line[4:] for line in lines if line.startswith("REQ ")]
        self.assertEqual(len(reqs), 21)
        self.assertEqual(reqs[0], reqs[20])
        echo_len = len((ROOT / "apps/web/echo.json").read_bytes())
        upload_len = len((ROOT / "apps/web/upload.multipart").read_bytes())
        cycle = reqs[:20]
        self.assertEqual(sum(1 for r in cycle if r.startswith("GET|/api/item?id=")), 6)
        self.assertEqual(sum(1 for r in cycle if r == f"POST|/api/echo|application/json||{echo_len}"), 4)
        self.assertEqual(sum(1 for r in cycle if r == f"POST|/api/upload|multipart/form-data; boundary=----RapiraBenchBoundary||{upload_len}"), 2)
        self.assertEqual(sum(1 for r in cycle if r == "GET|/fortunes||gzip|0"), 3)
        self.assertEqual(sum(1 for r in cycle if r == "GET|/api/feed||zstd|0"), 1)
        self.assertEqual(sum(1 for r in cycle if r == "GET|/assets/app.css|||0"), 2)
        self.assertEqual(sum(1 for r in cycle if r == "GET|/assets/app.css||gzip|0"), 2)
        result_lines = [line for line in lines if line.startswith("RESULT ")]
        self.assertEqual(len(result_lines), 1)
        self.assertEqual(json.loads(result_lines[0][len("RESULT "):])["requests"], 2000)

    def test_db_script_cycles_twenty_requests_and_prints_result(self):
        harness = textwrap.dedent("""\
            wrk = {}
            function wrk.format(method, path, headers, body)
              return table.concat({method, path}, "|")
            end
            dofile(arg[1])
            init({})
            for i = 1, 21 do
              io.write("REQ " .. request() .. "\\n")
            end
            local latency = { mean = 500, max = 1000 }
            function latency:percentile(p) return 500 end
            done({ duration = 10000000, requests = 2000, bytes = 100000,
              errors = { connect = 0, read = 0, write = 0, status = 0, timeout = 0 } }, latency, nil)
            """)
        script = self.dir / "db_harness.lua"
        script.write_text(harness)
        proc = subprocess.run(["luajit", str(script), str(ROOT / "apps/db/load.lua")], capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = proc.stdout.splitlines()
        reqs = [line[4:] for line in lines if line.startswith("REQ ")]
        self.assertEqual(len(reqs), 21)
        self.assertEqual(reqs[0], reqs[20])
        cycle = reqs[:20]
        self.assertEqual(sum(1 for r in cycle if r.startswith("GET|/db?id=")), 8)
        self.assertEqual(sum(1 for r in cycle if r.startswith("GET|/queries?queries=5&seed=")), 6)
        self.assertEqual(sum(1 for r in cycle if r == "GET|/fortunes"), 6)
        result_lines = [line for line in lines if line.startswith("RESULT ")]
        self.assertEqual(len(result_lines), 1)
        self.assertEqual(json.loads(result_lines[0][len("RESULT "):])["requests"], 2000)


if __name__ == "__main__":
    unittest.main()
