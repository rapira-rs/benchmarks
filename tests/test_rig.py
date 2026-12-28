import contextlib
import io
import json
import os
import subprocess
import tarfile
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from rig import rig as rigmod
from rig import ssh
from rig.__main__ import main
from rig.rig import Rig
from rig.ssh import Host, SshError

ROOT = Path(__file__).resolve().parents[1]

SERVER = Host("server", "3.0.0.1", "10.0.0.1")
LOADER_1 = Host("loader-1", "3.0.0.2", "10.0.0.2")
LOADER_2 = Host("loader-2", "3.0.0.3", "10.0.0.3")
DB = Host("db", "3.0.0.4", "10.0.0.4")


def tf_outputs(loader_public, loader_private, *, db_public="", db_private="", db_type=""):
    values = {
        "server_public_ip": "3.0.0.1",
        "server_private_ip": "10.0.0.1",
        "loader_public_ips": loader_public,
        "loader_private_ips": loader_private,
        "db_public_ip": db_public,
        "db_private_ip": db_private,
        "db_machine_type": db_type,
        "image": "fedora-cloud/fedora-cloud-44-20261115-0-x86-64",
        "server_machine_type": "c3d-highcpu-16",
        "loader_machine_type": "c3d-highcpu-8",
        "loader_count": len(loader_public),
        "key_file": "./rig-key.pem",
        "placement_policy": "rapira-bench",
        "zone": "europe-west4-a",
        "rig_name": "rapira-bench",
        "ttl_minutes": 90,
    }
    return json.dumps({name: {"sensitive": False, "type": "string", "value": value} for name, value in values.items()})


FROM_TERRAFORM_CASES = [
    {
        "name": "two loaders keep the output order",
        "stdout": tf_outputs(["3.0.0.2", "3.0.0.3"], ["10.0.0.2", "10.0.0.3"]),
        "returncode": 0,
        "key": True,
        "loaders": (LOADER_1, LOADER_2),
        "error": None,
    },
    {
        "name": "two loaders with optional db host",
        "stdout": tf_outputs(["3.0.0.2", "3.0.0.3"], ["10.0.0.2", "10.0.0.3"], db_public="3.0.0.4", db_private="10.0.0.4", db_type="c3d-highcpu-8"),
        "returncode": 0,
        "key": True,
        "loaders": (LOADER_1, LOADER_2),
        "db": DB,
        "db_type": "c3d-highcpu-8",
        "error": None,
    },
    {
        "name": "one loader",
        "stdout": tf_outputs(["3.0.0.2"], ["10.0.0.2"]),
        "returncode": 0,
        "key": True,
        "loaders": (LOADER_1,),
        "error": None,
    },
    {
        "name": "no outputs before make up",
        "stdout": "{}",
        "returncode": 0,
        "key": True,
        "loaders": None,
        "error": "run 'make up' first",
    },
    {
        "name": "terraform fails without state",
        "stdout": "",
        "returncode": 1,
        "key": True,
        "loaders": None,
        "error": "run 'make up' first",
    },
    {
        "name": "key file missing",
        "stdout": tf_outputs(["3.0.0.2"], ["10.0.0.2"]),
        "returncode": 0,
        "key": False,
        "loaders": None,
        "error": "rig-key.pem is missing",
    },
]

RUN_CASES = [
    {"name": "stdout on exit 0", "returncode": 0, "stdout": b"8\n", "stderr": b"", "timeout": False, "result": "8\n", "error": None},
    {"name": "exit 255 names the host and keeps stderr", "returncode": 255, "stdout": b"", "stderr": b"Connection refused\n", "timeout": False, "result": None, "error": "loader-1: exit 255: nproc\nConnection refused"},
    {"name": "stdout replaces an empty stderr", "returncode": 1, "stdout": b"ERROR: port 8080 busy\n", "stderr": b"", "timeout": False, "result": None, "error": "loader-1: exit 1: nproc\nERROR: port 8080 busy"},
    {"name": "stdout comes before stderr", "returncode": 1, "stdout": b"ERROR: server: dnf failed\n", "stderr": b"warning: x\n", "timeout": False, "result": None, "error": "loader-1: exit 1: nproc\nERROR: server: dnf failed\nwarning: x"},
    {"name": "the box ERROR line on stderr is the last line", "returncode": 1, "stdout": b"", "stderr": b"ERROR: t: no listener\n", "timeout": False, "result": None, "error": "loader-1: exit 1: nproc\nERROR: t: no listener"},
    {"name": "timeout", "returncode": 0, "stdout": b"", "stderr": b"", "timeout": True, "result": None, "error": "loader-1: timeout after 5 s: nproc"},
]

PROVISION_CASES = [
    {
        "name": "nightly with grpc enabled",
        "env": {"NIGHTLY": "abc1234", "REF": "", "BASE": "abc1234", "WITH_GRPC": "1"},
        "db": None,
        "results": ["ok", "ok", "ok"],
        "server_cmd": "NIGHTLY=abc1234 REF='' BASE=abc1234 WITH_GRPC=1 bash bench-rig/box/provision-server.sh",
        "error": None,
    },
    {
        "name": "optional db host runs provision-db.sh in parallel",
        "env": {"NIGHTLY": "abc1234", "BASE": "abc1234"},
        "db": DB,
        "results": ["ok", "ok", "ok", "ok"],
        "server_cmd": "NIGHTLY=abc1234 BASE=abc1234 bash bench-rig/box/provision-server.sh",
        "error": None,
    },
    {
        "name": "a failed loader fails the provisioning",
        "env": {"NIGHTLY": "", "REF": "pr/97", "BASE": "def5678", "WITH_GRPC": "0"},
        "db": None,
        "results": ["ok", "ok", SshError("loader-2: exit 1: bash bench-rig/box/provision-loader.sh")],
        "server_cmd": "NIGHTLY='' REF=pr/97 BASE=def5678 WITH_GRPC=0 bash bench-rig/box/provision-server.sh",
        "error": "loader-2: exit 1",
    },
]

PROVISION_CLI_CASES = [
    {
        "name": "a captured nightly directory goes to provisioning with grpc enabled",
        "argv": ["provision", "--suite", "ci", "--nightly", "abc1234", "--base", "def5678", "--nightly-dir", "captured"],
        "status": 0,
        "server_env": {"NIGHTLY": "abc1234", "REF": "", "BASE": "def5678", "WITH_GRPC": "1", "FRAME_POINTERS": "0", "PGO": "1", "PGO_ONLY": "0"},
        "nightly_dir": Path("captured"),
        "stderr": "",
    },
    {
        "name": "a captured nightly needs its commit prefix",
        "argv": ["provision", "--suite", "ci", "--ref", "main", "--base", "def5678", "--nightly-dir", "captured"],
        "status": 1,
        "server_env": None,
        "stderr": "NIGHTLY_DIR requires NIGHTLY",
    },
    {
        # An HTTP-only suite sets WITH_GRPC=0.
        "name": "http-only suite disables grpc provisioning",
        "argv": ["provision", "--suite", "http-only", "--nightly", "abc1234", "--base", "abc1234"],
        "status": 0,
        "server_env": {"NIGHTLY": "abc1234", "REF": "", "BASE": "abc1234", "WITH_GRPC": "0", "FRAME_POINTERS": "0", "PGO": "1", "PGO_ONLY": "0"},
        "stderr": "",
    },
    {
        # A REF build on the box and a base tarball from the binaries release: BASE is valid next to REF.
        "name": "a ref build gets a base from the binaries release",
        "argv": ["provision", "--suite", "ci", "--ref", "pr/97", "--base", "def5678", "--frame-pointers", "1"],
        "status": 0,
        "server_env": {"NIGHTLY": "", "REF": "pr/97", "BASE": "def5678", "WITH_GRPC": "1", "FRAME_POINTERS": "1", "PGO": "1", "PGO_ONLY": "0"},
        "stderr": "",
    },
    {
        "name": "a ref build can disable PGO explicitly",
        "argv": ["provision", "--suite", "ci", "--ref", "pr/97", "--base", "def5678", "--pgo", "0"],
        "status": 0,
        "server_env": {"NIGHTLY": "", "REF": "pr/97", "BASE": "def5678", "WITH_GRPC": "1", "FRAME_POINTERS": "0", "PGO": "0", "PGO_ONLY": "0"},
        "stderr": "",
    },
    {
        "name": "a ref build can pass a local PGO profile",
        "argv": ["provision", "--suite", "ci", "--ref", "pr/97", "--base", "def5678", "--pgo-profile", "<PROFILE>"],
        "status": 0,
        "server_env": {"NIGHTLY": "", "REF": "pr/97", "BASE": "def5678", "WITH_GRPC": "1", "FRAME_POINTERS": "0", "PGO": "1", "PGO_ONLY": "0"},
        "pgo_profile": "<PROFILE>",
        "stderr": "",
    },
    {
        "name": "missing PGO_PROFILE fails before terraform",
        "argv": ["provision", "--suite", "ci", "--ref", "pr/97", "--base", "def5678", "--pgo-profile", "/nonexistent/merged.profdata"],
        "status": 1,
        "server_env": None,
        "stderr": "does not exist",
    },
    {
        "name": "check mode validates arguments without connecting to terraform",
        "argv": ["provision", "--check", "--suite", "ci", "--ref", "pr/97", "--base", "def5678", "--pgo-profile", "<PROFILE>"],
        "status": 0,
        "server_env": None,
        "stderr": "",
    },
    {
        "name": "PGO_PROFILE with PGO=0 is refused",
        "argv": ["provision", "--suite", "ci", "--ref", "pr/97", "--base", "def5678", "--pgo", "0", "--pgo-profile", "pgo/merged.profdata"],
        "status": 1,
        "server_env": None,
        "stderr": "PGO_PROFILE cannot be set when PGO=0",
    },
    {
        "name": "PGO_PROFILE with NIGHTLY is refused",
        "argv": ["provision", "--suite", "ci", "--nightly", "abc1234", "--base", "def5678", "--pgo-profile", "pgo/merged.profdata"],
        "status": 1,
        "server_env": None,
        "stderr": "PGO_PROFILE applies only to REF server builds",
    },
    {
        # make provision passes --base "" when BASE is not set.
        "name": "an empty base is refused",
        "argv": ["provision", "--suite", "ci", "--nightly", "abc1234", "--base", ""],
        "status": 1,
        "server_env": None,
        "stderr": "ERROR: set BASE=<sha7>",
    },
    {
        "name": "pgo-only allows an empty base",
        "argv": ["provision", "--suite", "ci", "--nightly", "abc1234", "--base", "", "--pgo-only"],
        "status": 0,
        "server_env": {"NIGHTLY": "abc1234", "REF": "", "BASE": "", "WITH_GRPC": "1", "FRAME_POINTERS": "0", "PGO": "1", "PGO_ONLY": "1"},
        "stderr": "",
    },
]

CHECK_CLI_CASES = [
    {"name": "ci suite with two loaders passes", "argv": ["check", "--suite", "ci", "--loaders", "2"], "status": 0, "stderr": ""},
    {"name": "ci suite with three loaders fails", "argv": ["check", "--suite", "ci", "--loaders", "3"], "status": 1, "stderr": "not a multiple of 3 loaders"},
]

HAS_DB_CLI_CASES = [
    {"name": "http-only suite prints false", "suite": "http-only", "stdout": "false\n"},
    {"name": "db suite prints true", "suite": "db-only", "stdout": "true\n"},
]

DB_ONLY_SUITE = """name = "db-only"
rounds = 1
smoke = false
targets = ["db-a"]

[connections]
http1 = 1000

[grpc]
streams = 100

[stages.rate]
warmup_s = 11
duration_s = 15

[stages.rate.rates]
db-a = 10000

[stages.cap]
warmup_s = 5
duration_s = 15
processes = 2

[stages.cap.rates]
db-a = 40000
"""

HTTP_ONLY_SUITE = """name = "http-only"
rounds = 1
smoke = false
targets = ["hello-rapira-worker"]

[connections]
http1 = 1000

[grpc]
streams = 100

[stages.rate]
warmup_s = 11
duration_s = 15

[stages.rate.rates]
hello-rapira-worker = 200000

[stages.cap]
warmup_s = 5
duration_s = 15
processes = 2

[stages.cap.rates]
hello-rapira-worker = 750000
"""


class FromTerraformTest(unittest.TestCase):
    def test_from_terraform(self):
        for case in FROM_TERRAFORM_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                tf_dir = Path(tmp)
                if case["key"]:
                    (tf_dir / "rig-key.pem").write_text("key")
                done = subprocess.CompletedProcess([], case["returncode"], stdout=case["stdout"], stderr="")
                with mock.patch("rig.rig.subprocess.run", return_value=done):
                    if case["error"]:
                        with self.assertRaisesRegex(RuntimeError, case["error"]):
                            rigmod.from_terraform(tf_dir)
                        continue
                    rig = rigmod.from_terraform(tf_dir)
                self.assertEqual(rig.server, SERVER)
                self.assertEqual(rig.loaders, case["loaders"])
                self.assertEqual(rig.db, case.get("db"))
                self.assertEqual(rig.db_type, case.get("db_type", ""))
                self.assertEqual(
                    (rig.server_type, rig.loader_type, rig.image, rig.placement_policy, rig.zone),
                    ("c3d-highcpu-16", "c3d-highcpu-8", "fedora-cloud/fedora-cloud-44-20261115-0-x86-64", "rapira-bench", "europe-west4-a"),
                )
                self.assertEqual(rig.key_file, tf_dir / "rig-key.pem")
                self.assertEqual(rig.ssh().key_file, tf_dir / "rig-key.pem")


class SshTest(unittest.TestCase):
    def setUp(self):
        self.client = ssh.SshClient(Path("terraform/rig-key.pem"))

    def test_run(self):
        for case in RUN_CASES:
            with self.subTest(name=case["name"]):
                if case["timeout"]:
                    patch = mock.patch("rig.ssh.subprocess.run", side_effect=subprocess.TimeoutExpired("ssh", 5))
                else:
                    done = subprocess.CompletedProcess([], case["returncode"], stdout=case["stdout"], stderr=case["stderr"])
                    patch = mock.patch("rig.ssh.subprocess.run", return_value=done)
                with patch:
                    if case["error"]:
                        with self.assertRaises(SshError) as caught:
                            self.client.run(LOADER_1, "nproc", timeout=5)
                        self.assertEqual(str(caught.exception), case["error"])
                    else:
                        self.assertEqual(self.client.run(LOADER_1, "nproc", timeout=5), case["result"])

    def test_run_many_keeps_job_order_and_errors(self):
        failure = SshError("loader-1: exit 1: nproc")

        def fake_run(host, cmd, *, timeout=None):
            if host is LOADER_1:
                raise failure
            return host.name

        with mock.patch.object(self.client, "run", side_effect=fake_run):
            results = self.client.run_many([(SERVER, "nproc"), (LOADER_1, "nproc"), (LOADER_2, "nproc")])
        self.assertEqual(results, ["server", failure, "loader-2"])
        self.assertEqual(self.client.run_many([]), [])

    def test_tree_files_skip_ignored_and_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            (root / ".gitignore").write_text("*.log\n")
            (root / "kept.txt").write_text("a")
            (root / "gone.txt").write_text("b")
            subprocess.run(["git", "-C", str(root), "add", ".gitignore", "kept.txt", "gone.txt"], check=True)
            (root / "gone.txt").unlink()
            (root / "new.txt").write_text("c")
            (root / "run.log").write_text("d")
            self.assertEqual(ssh.tree_files(root), [".gitignore", "kept.txt", "new.txt"])

    def test_tree_tar_with_rig_paths_excludes_non_runtime_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            for rel in ("box/lib.sh", "loader/wrk2-report.lua", "servers/php.ini", "apps/hello/worker.php",
                        "tests/test_rig.py", "board/app.js", "docs/operations.md", "stray.txt"):
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(rel)
            subprocess.run(["git", "-C", str(root), "add", "."], check=True)
            data = ssh.tree_tar(root, ssh.RIG_PATHS)
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
                names = sorted(tar.getnames())
            self.assertEqual(names, ["apps/hello/worker.php", "box/lib.sh", "loader/wrk2-report.lua", "servers/php.ini"])

    def test_stage_tree_uploads_hosts_in_parallel(self):
        barrier = threading.Barrier(2, timeout=2)

        def fake_unpack(host, data, dest):
            barrier.wait()

        with mock.patch("rig.ssh.tree_tar", return_value=b"tar") as tree_tar, \
                mock.patch.object(self.client, "_unpack", side_effect=fake_unpack):
            self.client.stage_tree([SERVER, LOADER_1])
        tree_tar.assert_called_once_with(Path("."), ssh.RIG_PATHS)


class CheckCommandTest(unittest.TestCase):
    def test_check_command(self):
        for case in CHECK_CLI_CASES:
            with self.subTest(name=case["name"]):
                err = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                    status = main(case["argv"])
                self.assertEqual(status, case["status"])
                self.assertIn(case["stderr"], err.getvalue())

    def test_has_db_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            suites_dir = Path(tmp)
            targets_text = (ROOT / "suites/targets.toml").read_text() + (
                '\n[db-a]\napp = "db"\nmode = "dispatcher"\nproto = "http1"\n'
                'start = ["dispatcher", "@RIG@/apps/db/dispatcher.php", "@RIG@/servers/rapira/db.toml.tpl"]\n'
                'url = "/db?id=1"\nexpect = "apps/db/expect/db.json"\n'
            )
            (suites_dir / "targets.toml").write_text(targets_text)
            (suites_dir / "http-only.toml").write_text(HTTP_ONLY_SUITE)
            (suites_dir / "db-only.toml").write_text(DB_ONLY_SUITE)
            for case in HAS_DB_CLI_CASES:
                with self.subTest(name=case["name"]):
                    out = io.StringIO()
                    with mock.patch("rig.__main__.SUITES_DIR", suites_dir), \
                            mock.patch("rig.__main__.TARGETS_FILE", suites_dir / "targets.toml"), \
                            contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                        status = main(["has-db", "--suite", case["suite"]])
                    self.assertEqual(status, 0)
                    self.assertEqual(out.getvalue(), case["stdout"])


class NukeScriptTest(unittest.TestCase):
    def test_nuke_scopes_queries_to_rig_name(self):
        cases = [
            {
                "name": "empty project lists only rig resources",
                "fake_script": (
                    "#!/usr/bin/env bash\n"
                    "printf '%s\\n' \"$*\" >> \"$LOG\"\n"
                ),
                "min_calls": 4,
                "must_contain": [],
            },
            {
                "name": "existing rig resources are deleted by name and zone",
                "fake_script": (
                    "#!/usr/bin/env bash\n"
                    "printf '%s\\n' \"$*\" >> \"$LOG\"\n"
                    "case \"$*\" in\n"
                    "  *'instances list'*) printf 'local-dev-server\\teurope-west4-a\\nlocal-dev-loader-1\\teurope-west4-a\\n' ;;\n"
                    "  *'firewall-rules list'*) printf 'local-dev-ssh\\nlocal-dev-internal\\nlocal-dev-deny-ingress\\n' ;;\n"
                    "  *'resource-policies list'*) printf 'local-dev\\n' ;;\n"
                    "esac\n"
                ),
                "rc": 0,
                "min_calls": 10,
                "must_contain": [
                    "compute instances delete local-dev-server --zone=europe-west4-a --quiet",
                    "compute instances delete local-dev-loader-1 --zone=europe-west4-a --quiet",
                    "compute firewall-rules delete local-dev-ssh --quiet",
                    "compute firewall-rules delete local-dev-internal --quiet",
                    "compute firewall-rules delete local-dev-deny-ingress --quiet",
                    "compute resource-policies delete local-dev --region=europe-west4 --quiet",
                ],
                "must_not_contain": [],
            },
            {
                "name": "failed instance deletion retains deny firewall rules",
                "fake_script": (
                    "#!/usr/bin/env bash\n"
                    "printf '%s\\n' \"$*\" >> \"$LOG\"\n"
                    "case \"$*\" in\n"
                    "  *'instances list'*) printf 'local-dev-server\\teurope-west4-a\\n' ;;\n"
                    "  *'firewall-rules list'*) printf 'local-dev-ssh\\nlocal-dev-deny-ingress\\n' ;;\n"
                    "  *'instances delete'*) echo 'permission denied' >&2; exit 1 ;;\n"
                    "esac\n"
                ),
                "rc": 1,
                "min_calls": 5,
                "must_contain": ["compute instances delete local-dev-server --zone=europe-west4-a --quiet"],
                "must_not_contain": ["compute firewall-rules delete"],
            },
        ]
        for case in cases:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                bin_dir = root / "bin"
                bin_dir.mkdir()
                log = root / "gcloud.log"
                fake_gcloud = bin_dir / "gcloud"
                fake_gcloud.write_text(case["fake_script"])
                fake_gcloud.chmod(0o755)
                env = dict(
                    os.environ,
                    PATH=f"{bin_dir}:{os.environ['PATH']}",
                    LOG=str(log),
                    PROJECT="test-proj",
                    REGION="europe-west4",
                    RIG_NAME="local-dev",
                )
                proc = subprocess.run(["bash", str(ROOT / "terraform/nuke.sh")], env=env, capture_output=True, text=True, check=False)
                self.assertEqual(proc.returncode, case.get("rc", 0), proc.stderr)
                calls = log.read_text().splitlines()
                self.assertGreaterEqual(len(calls), case["min_calls"])
                for line in calls:
                    self.assertIn("--project=test-proj", line)
                    self.assertIn("local-dev", line)
                    self.assertNotIn("rapira-bench", line)
                for expected in case["must_contain"]:
                    self.assertTrue(any(expected in line for line in calls), f"missing {expected!r} in {calls}")
                for forbidden in case.get("must_not_contain", []):
                    self.assertFalse(any(forbidden in line for line in calls), f"unexpected {forbidden!r} in {calls}")


class ProvisionTest(unittest.TestCase):
    def test_captured_nightly_reaches_only_the_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            captured = root / "captured"
            captured.mkdir()
            (captured / "archive.tar.gz").write_bytes(b"captured archive")
            (captured / "nightly.json").write_text('{"sha": "abc1234"}')
            homes = {host.name: root / host.name for host in (SERVER, LOADER_1, LOADER_2)}
            for home in homes.values():
                home.mkdir()
            (homes["server"] / "nightly").mkdir()
            (homes["server"] / "nightly/stale").touch()
            rig = Rig(SERVER, (LOADER_1, LOADER_2), "c3d-highcpu-16", "c3d-highcpu-8", "fedora-cloud/fedora-cloud-44-20261115-0-x86-64", Path("k"), "rapira-bench", "europe-west4-a")
            real_run = subprocess.run

            def local_transfer(argv, **kwargs):
                if argv[0] == "ssh":
                    return real_run(["bash", "-c", argv[-1]], cwd=homes["server"], **kwargs)
                self.assertEqual(argv[0], "scp")
                address, remote = argv[-1].split(":", 1)
                self.assertEqual(address, SERVER.public_ip)
                return real_run(["cp", "-r", argv[-2], str(homes["server"] / remote)], **kwargs)

            commands = []
            client = rig.ssh()
            with mock.patch.object(client, "wait_ssh"), mock.patch.object(client, "stage_tree"), \
                    mock.patch.object(client, "run_many", side_effect=lambda jobs: commands.extend(jobs) or [""] * len(jobs)), \
                    mock.patch("rig.ssh.subprocess.run", side_effect=local_transfer):
                rigmod.provision(rig, server_env={"NIGHTLY": "abc1234"}, nightly_dir=captured, client=client)
            self.assertEqual((homes["server"] / "nightly/archive.tar.gz").read_bytes(), b"captured archive")
            self.assertFalse((homes["server"] / "nightly/stale").exists())
            self.assertEqual(list(homes["loader-1"].iterdir()), [])
            self.assertEqual(list(homes["loader-2"].iterdir()), [])
            self.assertIn((SERVER, "NIGHTLY=abc1234 NIGHTLY_DIR=nightly bash bench-rig/box/provision-server.sh"), commands)

    def test_pgo_profile_reaches_only_the_server_with_optional_sibling(self):
        cases = [
            {"name": "copies profdata and sibling pgo.json", "with_sibling": True},
            {"name": "copies profdata alone when sibling pgo.json is absent", "with_sibling": False},
        ]
        for case in cases:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                local_pgo = root / "local-pgo"
                local_pgo.mkdir()
                profdata = local_pgo / "custom.profdata"
                profdata.write_bytes(b"local-profdata")
                if case["with_sibling"]:
                    (local_pgo / "pgo.json").write_text('{"sha": "abc1234"}')
                homes = {host.name: root / host.name for host in (SERVER, LOADER_1, LOADER_2)}
                for home in homes.values():
                    home.mkdir()
                (homes["server"] / "pgo-profile").mkdir()
                (homes["server"] / "pgo-profile/stale").touch()
                rig = Rig(SERVER, (LOADER_1, LOADER_2), "c3d-highcpu-16", "c3d-highcpu-8", "fedora-cloud/fedora-cloud-44-20261115-0-x86-64", Path("k"), "rapira-bench", "europe-west4-a")
                real_run = subprocess.run

                def local_transfer(argv, *, _real_run=real_run, _homes=homes, **kwargs):
                    if argv[0] == "ssh":
                        return _real_run(["bash", "-c", argv[-1]], cwd=_homes["server"], **kwargs)
                    self.assertEqual(argv[0], "scp")
                    address, remote = argv[-1].split(":", 1)
                    self.assertEqual(address, SERVER.public_ip)
                    return _real_run(["cp", "-r", argv[-2], str(_homes["server"] / remote)], **kwargs)

                commands = []
                client = rig.ssh()
                with mock.patch.object(client, "wait_ssh"), mock.patch.object(client, "stage_tree"), \
                        mock.patch.object(client, "run_many", side_effect=lambda jobs, _commands=commands: _commands.extend(jobs) or [""] * len(jobs)), \
                        mock.patch("rig.ssh.subprocess.run", side_effect=local_transfer):
                    rigmod.provision(rig, server_env={"REF": "main", "PGO": "1"}, pgo_profile=profdata, client=client)
                self.assertEqual((homes["server"] / "pgo-profile/merged.profdata").read_bytes(), b"local-profdata")
                self.assertFalse((homes["server"] / "pgo-profile/stale").exists())
                self.assertEqual((homes["server"] / "pgo-profile/pgo.json").exists(), case["with_sibling"])
                self.assertEqual(list(homes["loader-1"].iterdir()), [])
                self.assertEqual(list(homes["loader-2"].iterdir()), [])
                self.assertIn((SERVER, "REF=main PGO=1 PGO_PROFILE=pgo-profile/merged.profdata bash bench-rig/box/provision-server.sh"), commands)

    def test_missing_pgo_profile_fails_before_ssh(self):
        rig = Rig(SERVER, (LOADER_1,), "c3d-highcpu-16", "c3d-highcpu-8", "fedora-cloud/fedora-cloud-44-20261115-0-x86-64", Path("k"), "rapira-bench", "europe-west4-a")
        client = mock.Mock()
        with self.assertRaisesRegex(ValueError, "does not exist"):
            rigmod.provision(rig, server_env={"REF": "main", "PGO": "1"}, pgo_profile=Path("/nonexistent/merged.profdata"), client=client)
        client.wait_ssh.assert_not_called()

    def test_provision(self):
        for case in PROVISION_CASES:
            with self.subTest(name=case["name"]):
                rig = Rig(
                    SERVER, (LOADER_1, LOADER_2), "c3d-highcpu-16", "c3d-highcpu-8",
                    "fedora-cloud/fedora-cloud-44-20261115-0-x86-64", Path("k"), "rapira-bench", "europe-west4-a",
                    db=case["db"], db_type="c3d-highcpu-8" if case["db"] else "",
                )
                jobs = []

                def fake_run_many(batch, *, timeout=None, _jobs=jobs, _results=case["results"]):
                    _jobs.append([(host.name, cmd) for host, cmd in batch])
                    if batch[0][1].endswith("provision-server.sh"):
                        return _results
                    return ["" for _ in batch]

                client = mock.Mock()
                client.run_many.side_effect = fake_run_many
                if case["error"]:
                    with self.assertRaisesRegex(SshError, case["error"]):
                        rigmod.provision(rig, server_env=case["env"], client=client)
                else:
                    rigmod.provision(rig, server_env=case["env"], client=client)
                expected_jobs = [
                    ("server", case["server_cmd"]),
                    ("loader-1", "bash bench-rig/box/provision-loader.sh"),
                    ("loader-2", "bash bench-rig/box/provision-loader.sh"),
                ]
                if case["db"] is not None:
                    expected_jobs.append(("db", "bash bench-rig/box/provision-db.sh"))
                self.assertEqual(jobs[-1], expected_jobs)


class ProvisionCommandTest(unittest.TestCase):
    def test_provision_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            suites_dir = Path(tmp)
            (suites_dir / "targets.toml").write_text((ROOT / "suites/targets.toml").read_text())
            (suites_dir / "ci.toml").write_text((ROOT / "suites/ci.toml").read_text())
            (suites_dir / "http-only.toml").write_text(HTTP_ONLY_SUITE)
            profile = suites_dir / "merged.profdata"
            profile.write_bytes(b"local-profdata")
            for case in PROVISION_CLI_CASES:
                with self.subTest(name=case["name"]):
                    argv = [str(profile) if arg == "<PROFILE>" else arg for arg in case["argv"]]
                    expected_profile = profile if case.get("pgo_profile") == "<PROFILE>" else case.get("pgo_profile")
                    err = io.StringIO()
                    with mock.patch("rig.__main__.SUITES_DIR", suites_dir), \
                            mock.patch("rig.__main__.TARGETS_FILE", suites_dir / "targets.toml"), \
                            mock.patch("rig.__main__.from_terraform", return_value=mock.sentinel.rig) as from_tf, \
                            mock.patch("rig.__main__.provision") as provision, \
                            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                        try:
                            status = main(argv)
                        except SystemExit as exc:
                            status = exc.code
                    self.assertEqual(case["status"], status)
                    self.assertIn(case["stderr"], err.getvalue())
                    if case["server_env"] is None:
                        from_tf.assert_not_called()
                        provision.assert_not_called()
                    else:
                        provision.assert_called_once_with(
                            mock.sentinel.rig,
                            server_env=case["server_env"],
                            nightly_dir=case.get("nightly_dir"),
                            base_dir=case.get("base_dir"),
                            pgo_profile=expected_profile,
                        )


class PreflightUpTest(unittest.TestCase):
    def _gcloud(self, *, cpus_available: int, family_metric: str = "C3D_CPUS"):
        def fake_gcloud(_project, args):
            if args[:3] == ["compute", "machine-types", "describe"]:
                return {"guestCpus": 16 if args[3] == "c3d-highcpu-16" else 8}
            return {"quotas": [{"metric": family_metric, "limit": cpus_available, "usage": 0}]}

        return fake_gcloud

    def test_check_quota_and_write_tfvars(self):
        cases = [
            {"name": "quota ok writes tfvars json and deletes stale hcl file", "available": 40, "enable_db": True, "ip": "198.51.100.7", "image": "fedora-cloud/img-1", "error": None},
            {"name": "insufficient quota fails without writing tfvars", "available": 39, "enable_db": True, "ip": "198.51.100.7", "image": "", "error": "needs 40 vCPUs in C3D_CPUS, 39 available"},
            {"name": "invalid operator IPv4 fails without writing tfvars", "available": 40, "enable_db": False, "ip": "not-an-ip", "image": "", "error": "Expected 4 octets"},
        ]

        class FakeResponse:
            def __init__(self, body: bytes):
                self.body = body

            def read(self) -> bytes:
                return self.body

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        for case in cases:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                tf_dir = Path(tmp)
                stale = tf_dir / "rig.auto.tfvars"
                stale.write_text('project_id = "old"\n')
                with mock.patch("rig.rig._gcloud_json", side_effect=self._gcloud(cpus_available=case["available"])), \
                        mock.patch("rig.rig.urllib.request.urlopen", return_value=FakeResponse(case["ip"].encode("ascii"))):
                    kwargs = {
                        "tf_dir": tf_dir,
                        "project": "proj-1",
                        "region": "europe-west4",
                        "zone": "europe-west4-a",
                        "rig_name": "dev-bench",
                        "server_type": "c3d-highcpu-16",
                        "loader_type": "c3d-highcpu-8",
                        "loader_count": 2,
                        "enable_db": case["enable_db"],
                        "db_type": "c3d-highcpu-8",
                        "ttl_minutes": 90,
                        "image": case["image"],
                    }
                    if case["error"]:
                        with self.assertRaisesRegex((RuntimeError, ValueError), case["error"]):
                            rigmod.check_quota_and_write_tfvars(**kwargs)
                        self.assertFalse((tf_dir / "rig.auto.tfvars.json").exists())
                        self.assertTrue(stale.exists())
                        continue
                    out = rigmod.check_quota_and_write_tfvars(**kwargs)
                self.assertEqual(out, tf_dir / "rig.auto.tfvars.json")
                self.assertFalse(stale.exists())
                self.assertEqual(json.loads(out.read_text()), {
                    "project_id": "proj-1",
                    "region": "europe-west4",
                    "zone": "europe-west4-a",
                    "rig_name": "dev-bench",
                    "server_machine_type": "c3d-highcpu-16",
                    "loader_machine_type": "c3d-highcpu-8",
                    "loader_count": 2,
                    "enable_db": True,
                    "db_machine_type": "c3d-highcpu-8",
                    "ttl_minutes": 90,
                    "ssh_cidr": "198.51.100.7/32",
                    "image": "fedora-cloud/img-1",
                })


class ReportCommandTest(unittest.TestCase):
    def test_report_defaults_to_newest_run_and_errors_when_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_cwd = Path.cwd()
            try:
                os.chdir(tmp)
                stderr = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
                    rc = main(["report"])
                self.assertEqual(rc, 1)
                self.assertIn("no run in runs/", stderr.getvalue())

                for name, sha in (("20261201T000000Z-ci-1111111", "1111111"), ("20261202T000000Z-ci-2222222", "2222222")):
                    run_file = Path("runs") / name / "run.json"
                    run_file.parent.mkdir(parents=True)
                    run_file.write_text(json.dumps({
                        "schema": "rapira-bench-run/4",
                        "id": name,
                        "status": "complete",
                        "reasons": [],
                        "summary": {},
                        "rapira": {"sha": sha},
                    }))
                seen = []
                with mock.patch("rig.__main__.render", side_effect=lambda doc: (seen.append(doc["id"]), ("ok\n", 0))[1]), \
                        contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    rc = main(["report"])
                self.assertEqual(rc, 0)
                self.assertEqual(seen, ["20261202T000000Z-ci-2222222"])
            finally:
                os.chdir(old_cwd)


class ProvisionLoaderRecordTest(unittest.TestCase):
    def test_write_record_validates_wrk2_version_output(self):
        cases = [
            {"name": "valid wrk2 output writes loader.json", "wrk2_out": "wrk 4.0.0 [epoll]", "rc": 0, "expect_file": True},
            {"name": "empty wrk2 output fails", "wrk2_out": "", "rc": 1, "expect_file": False},
            {"name": "non-wrk output fails", "wrk2_out": "segmentation fault", "rc": 1, "expect_file": False},
        ]
        for case in cases:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                bench = root / "bench"
                bench.mkdir()
                bin_dir = root / "bin"
                bin_dir.mkdir()
                for name, body in (
                    ("curl", "#!/usr/bin/env bash\necho 987654\n"),
                    ("wrk2", f"#!/usr/bin/env bash\nprintf '%s\\n' {case['wrk2_out']!r} >&2\nexit 1\n"),
                    ("h2load", "#!/usr/bin/env bash\necho 'h2load nghttp2/1.68.0'\n"),
                ):
                    cmd = bin_dir / name
                    cmd.write_text(body)
                    cmd.chmod(0o755)
                script = f'. "{ROOT / "box/provision-loader.sh"}"\nwrite_record\n'
                env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", BENCH=str(bench))
                proc = subprocess.run(["bash", "-c", script], env=env, text=True, capture_output=True, check=False)
                self.assertEqual(proc.returncode, case["rc"], proc.stdout + proc.stderr)
                record_path = bench / "loader.json"
                self.assertEqual(record_path.exists(), case["expect_file"])
                if case["expect_file"]:
                    self.assertEqual(json.loads(record_path.read_text())["wrk2_version"], "wrk 4.0.0 [epoll]")
