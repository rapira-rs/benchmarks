"""Tests of the rapira config templates, php.ini, target registry paths, and expected body files."""

import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path

from apps.db import fixtures as db_fixtures
from apps.grpc import fixtures as grpc_fixtures
from apps.web import fixtures as web_fixtures
from box.helper import load_probes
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
    {
        "name": "rapira web dispatcher ZTS with compress and static middleware",
        "path": "servers/rapira/web.toml.tpl",
        "values": {"LISTEN": ":8080", "RIG": RIG, "ENTRY": RIG + "/apps/web/dispatcher.php", "MODE": "dispatcher", "POOL_KEY": "workers", "PROCS": "8"},
        "expected": {
            "http": {
                "listen": ":8080",
                "middleware": ["compress", "static"],
                "compress": {"min_size": 1024, "gzip_level": 4, "zstd_level": 3},
                "static": {"root": RIG + "/apps/web/public"},
                "pool": {"entrypoint": RIG + "/apps/web/dispatcher.php", "mode": "dispatcher", "workers": 8},
            },
            "log": {"level": "warn"},
        },
    },
    {
        "name": "rapira db dispatcher ZTS with pool env DB_HOST",
        "path": "servers/rapira/db.toml.tpl",
        "values": {"LISTEN": ":8080", "ENTRY": RIG + "/apps/db/dispatcher.php", "MODE": "dispatcher", "POOL_KEY": "workers", "PROCS": "32", "DB_HOST": "10.0.0.4"},
        "expected": {
            "http": {
                "listen": ":8080",
                "pool": {
                    "entrypoint": RIG + "/apps/db/dispatcher.php",
                    "mode": "dispatcher",
                    "workers": 32,
                    "env": {"BENCH_DB_HOST": "10.0.0.4"},
                },
            },
            "log": {"level": "warn"},
        },
    },
    {
        "name": "rapira http dispatcher ZTS with otel",
        "path": "servers/rapira/http-otel.toml.tpl",
        "values": {"LISTEN": ":8080", "ENTRY": RIG + "/apps/hello/dispatcher.php", "MODE": "dispatcher", "POOL_KEY": "workers", "PROCS": "8", "OTEL_ENDPOINT": "http://127.0.0.1:4318"},
        "expected": {
            "http": {
                "listen": ":8080",
                "pool": {"entrypoint": RIG + "/apps/hello/dispatcher.php", "mode": "dispatcher", "workers": 8},
            },
            "otel": {"endpoint": "http://127.0.0.1:4318", "protocol": "http/protobuf", "service_name": "rapira-bench"},
            "log": {"level": "warn", "targets": {"opentelemetry_sdk": "error"}},
        },
    },
    {
        "name": "rapira web dispatcher ZTS with compress, static, and otel",
        "path": "servers/rapira/web-otel.toml.tpl",
        "values": {"LISTEN": ":8080", "RIG": RIG, "ENTRY": RIG + "/apps/web/dispatcher.php", "MODE": "dispatcher", "POOL_KEY": "workers", "PROCS": "8", "OTEL_ENDPOINT": "http://127.0.0.1:4318"},
        "expected": {
            "http": {
                "listen": ":8080",
                "middleware": ["compress", "static"],
                "compress": {"min_size": 1024, "gzip_level": 4, "zstd_level": 3},
                "static": {"root": RIG + "/apps/web/public"},
                "pool": {"entrypoint": RIG + "/apps/web/dispatcher.php", "mode": "dispatcher", "workers": 8},
            },
            "otel": {"endpoint": "http://127.0.0.1:4318", "protocol": "http/protobuf", "service_name": "rapira-bench"},
            "log": {"level": "warn", "targets": {"opentelemetry_sdk": "error"}},
        },
    },
    {
        "name": "rapira grpc ZTS with otel",
        "path": "servers/rapira/grpc-otel.toml.tpl",
        "values": {"LISTEN": ":8080", "RIG": RIG, "ENTRY": RIG + "/apps/grpc/php/dispatcher.php", "POOL_KEY": "workers", "PROCS": "8", "OTEL_ENDPOINT": "http://127.0.0.1:4318"},
        "expected": {
            "grpc": {
                "listen": ":8080",
                "descriptor_set": RIG + "/apps/grpc/bench.binpb",
                "services": ["bench.v1.EchoService"],
                "pool": {"entrypoint": RIG + "/apps/grpc/php/dispatcher.php", "mode": "dispatcher", "workers": 8},
            },
            "otel": {"endpoint": "http://127.0.0.1:4318", "protocol": "http/protobuf", "service_name": "rapira-bench"},
            "log": {"level": "warn", "targets": {"opentelemetry_sdk": "error"}},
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
        for rel, expected in web_fixtures.all_files().items():
            with self.subTest(name=f"apps/web/{rel}"):
                self.assertEqual(expected, (REPO / "apps/web" / rel).read_bytes())
        for rel, expected in db_fixtures.all_files().items():
            with self.subTest(name=f"apps/db/{rel}"):
                self.assertEqual(expected, (REPO / "apps/db" / rel).read_bytes())

    def test_web_php_handlers_match_expected_bodies(self):
        php_code = (
            'require "apps/web/common.php";'
            'if (web_item(1) !== file_get_contents("apps/web/expect/item.json")) exit(11);'
            'if (web_echo(file_get_contents("apps/web/echo.json")) !== file_get_contents("apps/web/expect/echo.json")) exit(12);'
            'if (web_fortunes() !== file_get_contents("apps/web/expect/fortunes.html")) exit(13);'
            'if (web_feed() !== file_get_contents("apps/web/expect/feed.json")) exit(14);'
            '$tmp = tempnam(sys_get_temp_dir(), "webtest");'
            'file_put_contents($tmp, str_repeat("0123456789abcdef", 2048));'
            '$got = web_upload_summary(3, 1, filesize($tmp), hash_file("crc32b", $tmp));'
            'unlink($tmp);'
            'if ($got !== file_get_contents("apps/web/expect/upload.json")) exit(15);'
        )
        proc = subprocess.run(["php", "-r", php_code], cwd=REPO, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_db_php_handlers_match_expected_bodies(self):
        php_code = (
            'require "apps/db/common.php";'
            'if (db_clamp_id(0) !== 1 || db_clamp_id(1) !== 1 || db_clamp_id(10001) !== 10000) exit(20);'
            '$ids = db_query_ids(5, 1);'
            'if ($ids !== [198, 1195, 2192, 3189, 4186]) exit(21);'
            'if (count(db_query_ids(0, 0)) !== 1 || count(db_query_ids(600, 1)) !== 500) exit(22);'
            '$stmt = new class {'
            '  private int $id = 1;'
            '  public function execute(array $params = []): bool { $this->id = (int) $params[0]; return true; }'
            '  public function fetch(): array { return ["id" => $this->id, "randomnumber" => (($this->id * 1103515245 + 12345) % 10000) + 1]; }'
            '};'
            'if (db_handle_world(["world" => $stmt], 1) !== file_get_contents("apps/db/expect/db.json")) exit(23);'
            'if (db_handle_queries(["world" => $stmt], 5, 1) !== file_get_contents("apps/db/expect/queries.json")) exit(24);'
            '$sql = file_get_contents("apps/db/schema.sql");'
            'preg_match_all("/\\((\\d+), \'((?:[^\']|\'\')*)\'\\)/", $sql, $m, PREG_SET_ORDER);'
            '$rows = [];'
            'foreach ($m as $hit) { $rows[(int) $hit[1]] = str_replace("\'\'", "\'", $hit[2]); }'
            'if (count($rows) !== 12) exit(25);'
            'if (db_fortunes_html($rows) !== file_get_contents("apps/db/expect/fortunes.html")) exit(26);'
        )
        proc = subprocess.run(["php", "-r", php_code], cwd=REPO, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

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
                if target.script:
                    self.assertTrue((REPO / target.script).is_file(), target.script)
                if target.probes:
                    probes_path = REPO / target.probes
                    self.assertTrue(probes_path.is_file(), target.probes)
                    for probe in load_probes(probes_path):
                        self.assertTrue((REPO / probe["expect"]).is_file(), probe["expect"])
                        if probe["body"]:
                            self.assertTrue((REPO / probe["body"]).is_file(), probe["body"])
                for arg in target.start[1:]:
                    rel = arg.removeprefix("@RIG@/")
                    self.assertTrue((REPO / rel).is_file(), rel)


if __name__ == "__main__":
    unittest.main()
