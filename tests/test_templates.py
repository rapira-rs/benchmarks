"""Tests of the rapira config templates, php.ini, target registry paths, and expected body files."""

import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path

from apps.grpc import fixtures as grpc_fixtures
from rig.registry import load_targets

REPO = Path(__file__).resolve().parents[1]
RIG = "/home/fedora/bench-rig"
LIB = REPO / "box/lib.sh"

TOML_CASES = [
    {
        "name": "rapira http worker NTS",
        "path": "servers/rapira/http.toml.tpl",
        "values": {"LISTEN": ":8080", "ENTRY": RIG + "/apps/hello/worker.php", "MODE": "worker", "POOL_KEY": "processes", "PROCS": "32"},
        "expected": {
            "http": {
                "listen": ":8080",
                "pool": {"entrypoint": RIG + "/apps/hello/worker.php", "mode": "worker", "processes": 32},
            },
            "log": {"level": "warn"},
        },
    },
    {
        "name": "rapira http worker ZTS",
        "path": "servers/rapira/http.toml.tpl",
        "values": {"LISTEN": ":8080", "ENTRY": RIG + "/apps/hello/worker.php", "MODE": "worker", "POOL_KEY": "workers", "PROCS": "32"},
        "expected": {
            "http": {
                "listen": ":8080",
                "pool": {"entrypoint": RIG + "/apps/hello/worker.php", "mode": "worker", "workers": 32},
            },
            "log": {"level": "warn"},
        },
    },
    {
        "name": "rapira http dispatcher NTS",
        "path": "servers/rapira/http.toml.tpl",
        "values": {"LISTEN": ":8080", "ENTRY": RIG + "/apps/hello/dispatcher.php", "MODE": "dispatcher", "POOL_KEY": "processes", "PROCS": "32"},
        "expected": {
            "http": {
                "listen": ":8080",
                "pool": {"entrypoint": RIG + "/apps/hello/dispatcher.php", "mode": "dispatcher", "processes": 32},
            },
            "log": {"level": "warn"},
        },
    },
    {
        "name": "rapira static middleware in front of the hello dispatcher NTS",
        "path": "servers/rapira/static.toml.tpl",
        "values": {"LISTEN": ":8080", "ROOT": RIG + "/apps/hello", "ENTRY": RIG + "/apps/hello/dispatcher.php", "MODE": "dispatcher", "POOL_KEY": "processes", "PROCS": "32"},
        "expected": {
            "http": {
                "listen": ":8080",
                "middleware": ["static"],
                "static": {"root": RIG + "/apps/hello"},
                "pool": {"entrypoint": RIG + "/apps/hello/dispatcher.php", "mode": "dispatcher", "processes": 32},
            },
            "log": {"level": "warn"},
        },
    },
    {
        "name": "rapira static middleware in front of the hello dispatcher ZTS",
        "path": "servers/rapira/static.toml.tpl",
        "values": {"LISTEN": ":8080", "ROOT": RIG + "/apps/hello", "ENTRY": RIG + "/apps/hello/dispatcher.php", "MODE": "dispatcher", "POOL_KEY": "workers", "PROCS": "32"},
        "expected": {
            "http": {
                "listen": ":8080",
                "middleware": ["static"],
                "static": {"root": RIG + "/apps/hello"},
                "pool": {"entrypoint": RIG + "/apps/hello/dispatcher.php", "mode": "dispatcher", "workers": 32},
            },
            "log": {"level": "warn"},
        },
    },
    {
        "name": "rapira grpc NTS",
        "path": "servers/rapira/grpc.toml.tpl",
        "values": {"LISTEN": ":8080", "RIG": RIG, "ENTRY": RIG + "/apps/grpc/php/dispatcher.php", "POOL_KEY": "processes", "PROCS": "32"},
        "expected": {
            "grpc": {
                "listen": ":8080",
                "descriptor_set": RIG + "/apps/grpc/bench.binpb",
                "services": ["bench.v1.EchoService"],
                "pool": {"entrypoint": RIG + "/apps/grpc/php/dispatcher.php", "mode": "dispatcher", "processes": 32},
            },
            "log": {"level": "warn"},
        },
    },
    {
        "name": "rapira grpc ZTS",
        "path": "servers/rapira/grpc.toml.tpl",
        "values": {"LISTEN": ":8080", "RIG": RIG, "ENTRY": RIG + "/apps/grpc/php/dispatcher.php", "POOL_KEY": "workers", "PROCS": "32"},
        "expected": {
            "grpc": {
                "listen": ":8080",
                "descriptor_set": RIG + "/apps/grpc/bench.binpb",
                "services": ["bench.v1.EchoService"],
                "pool": {"entrypoint": RIG + "/apps/grpc/php/dispatcher.php", "mode": "dispatcher", "workers": 32},
            },
            "log": {"level": "warn"},
        },
    },
]

BODY_CASES = [
    {
        "name": "hello expected body",
        "path": "apps/hello/expect.txt",
        # 24 bytes: the body of GET /?name=you on every hello target.
        "expected": b"Hello from worker, you!\n",
    },
    {
        "name": "grpc request frame",
        "path": "apps/grpc/echo.grpc",
        # The length-prefixed frame of an EchoRequest with the 64 character text of apps/grpc/fixtures.py: 71 bytes.
        "expected": grpc_fixtures.frame(0x00, grpc_fixtures.message(grpc_fixtures.TEXT)),
    },
    {
        "name": "grpc response frame",
        "path": "apps/grpc/expect.grpc",
        # The length-prefixed frame of an EchoResponse with the 84 character reply of apps/grpc/fixtures.py: 91 bytes.
        "expected": grpc_fixtures.frame(0x00, grpc_fixtures.message(grpc_fixtures.REPLY)),
    },
]


def render_with_box(template: Path, output: Path, values: dict[str, str]) -> subprocess.CompletedProcess:
    pairs = [f"{name}={value}" for name, value in values.items()]
    return subprocess.run(
        ["bash", "-c", '. "$1"; shift; render "$@"', "_", str(LIB), str(template), str(output), *pairs],
        capture_output=True,
        text=True,
        check=False,
    )


class TemplateTests(unittest.TestCase):
    def test_toml_templates(self):
        for case in TOML_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp) / "out.toml"
                proc = render_with_box(REPO / case["path"], output, case["values"])
                self.assertEqual(proc.returncode, 0, proc.stderr)
                text = output.read_text()
                self.assertNotIn("@@", text)
                self.assertEqual(case["expected"], tomllib.loads(text))

    def test_unreplaced_placeholder_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "out.toml"
            proc = render_with_box(REPO / "servers/rapira/http.toml.tpl", output, {"LISTEN": ":8080"})
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("placeholder without a value", proc.stderr)
            self.assertFalse(output.exists())

    def test_expected_bodies(self):
        for case in BODY_CASES:
            with self.subTest(name=case["name"]):
                self.assertEqual(case["expected"], (REPO / case["path"]).read_bytes())

    def test_php_ini_settings(self):
        lines = [
            line.strip()
            for line in (REPO / "servers/php.ini").read_text().splitlines()
            if line.strip() and not line.strip().startswith(";")
        ]
        settings = dict(line.split("=", 1) for line in lines)
        self.assertEqual(settings["opcache.enable"], "1")
        self.assertEqual(settings["opcache.enable_cli"], "1")
        self.assertEqual(settings["opcache.validate_timestamps"], "0")
        self.assertEqual(settings["opcache.memory_consumption"], "256")
        self.assertEqual(settings["display_errors"], "0")
        self.assertEqual(settings["log_errors"], "1")

    def test_target_paths_exist(self):
        for target in load_targets(REPO / "suites/targets.toml").values():
            with self.subTest(target=target.name):
                self.assertTrue((REPO / target.expect).is_file(), target.expect)
                if target.body:
                    self.assertTrue((REPO / target.body).is_file(), target.body)
                for arg in target.start[1:]:
                    rel = arg.removeprefix("@RIG@/")
                    self.assertTrue((REPO / rel).is_file(), rel)


if __name__ == "__main__":
    unittest.main()
