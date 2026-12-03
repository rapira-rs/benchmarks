"""Run workflow scripts locally and evaluate their job conditions."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from tests.test_base import write_suites
from tests.test_provision_server import ASSET, SHA, SUMS, VERSION, release

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/bench.yml"
PAGES_WORKFLOW = ROOT / ".github/workflows/pages.yml"

BASE_SHA = "def5678901234567890123456789012345678901"
BASE_VERSION = VERSION.replace("abc1234", "def5678")
# Baseline builds in binaries can remain on PHP 8.5 while nightly builds move to PHP 8.6.
BASE_ASSET = f"rapira-v{BASE_VERSION}-php8.5-linux-x86_64.tar.gz"
BASE_SUMS = SUMS.replace("abc1234", "def5678")

READY_CASES = [
    {"name": "suite and artifacts succeed with normal cleanup", "outcomes": {}, "status": "success", "ready": True, "publish": True},
    {"name": "failed destroy remains visible after successful fallback", "outcomes": {"down": "failure", "nuke": "success"}, "status": "failure", "ready": True, "publish": True},
    {"name": "failed suite blocks publish after fallback", "outcomes": {"suite": "failure", "down": "failure", "nuke": "success"}, "status": "failure", "ready": False, "publish": False},
    {"name": "skipped suite blocks publish", "outcomes": {"suite": "skipped"}, "status": "failure", "ready": False, "publish": False},
    {"name": "failed binary upload blocks publish", "outcomes": {"binary": "failure"}, "status": "failure", "ready": False, "publish": False},
    {"name": "failed run upload blocks publish", "outcomes": {"run": "failure"}, "status": "failure", "ready": False, "publish": False},
    {"name": "missing run file blocks publish", "outcomes": {"run": "missing"}, "status": "failure", "ready": False, "publish": False},
    {"name": "failed raw upload blocks publish", "outcomes": {"raw": "failure"}, "status": "failure", "ready": False, "publish": False},
    {"name": "missing raw evidence blocks publish", "outcomes": {"raw": "missing"}, "status": "failure", "ready": False, "publish": False},
    {"name": "failed fallback blocks publish", "outcomes": {"down": "failure", "nuke": "failure"}, "status": "failure", "ready": False, "publish": False},
    {"name": "failed PGO step stays visible and does not block publish", "outcomes": {"pgo": "failure"}, "status": "failure", "ready": True, "publish": True},
    {"name": "skipped fallback cannot recover failed cleanup", "outcomes": {"down": "failure"}, "status": "failure", "ready": False, "publish": False},
    {"name": "cancelled workflow blocks publish", "outcomes": {}, "status": "cancelled", "ready": True, "publish": False},
]

INDEX_CASES = [
    {"name": "HTTP 404 treats missing index as empty and proceeds", "index_mode": "404", "returncode": 0, "skip": "false"},
    {"name": "HTTP 504 fails resolve instead of running a duplicate bench", "index_mode": "504", "returncode": 1, "skip": None},
    {"name": "commit already on the board skips", "index_mode": "present", "returncode": 0, "skip": "true"},
]

UP_CASES = [
    {"name": "first zone has capacity", "retry": "0", "rc": 0, "zones": ["ZONE=europe-west4-a"]},
    {"name": "capacity retry keeps both captured directories", "retry": "1", "rc": 0, "zones": ["ZONE=europe-west4-a", "ZONE=europe-west4-b"]},
    {"name": "non-capacity failure stops without retrying zone b", "retry": "other", "rc": 1, "zones": ["ZONE=europe-west4-a"]},
]

ARTIFACT_WAIT_CASES = [
    {
        "name": "artifact visible on first poll succeeds immediately",
        "responses": [
            {"rc": 0, "artifacts": [{"name": "binary", "expired": False}, {"name": "github-pages-1", "expired": False}]},
        ],
        "rc": 0,
        "calls": 1,
        "stderr": None,
    },
    {
        "name": "artifact appearing after lag and expired match succeeds",
        "responses": [
            {"rc": 0, "artifacts": [{"name": "binary", "expired": False}, {"name": "run", "expired": False}, {"name": "raw", "expired": False}]},
            {"rc": 0, "artifacts": [{"name": "github-pages-1", "expired": True}]},
            {"rc": 0, "artifacts": [{"name": "github-pages-1", "expired": False}]},
        ],
        "rc": 0,
        "calls": 3,
        "stderr": None,
    },
    {
        "name": "transient API failure recovers once artifact appears",
        "responses": [
            {"rc": 1, "stderr": "gh: Bad Gateway (HTTP 502)\n"},
            {"rc": 0, "artifacts": [{"name": "github-pages-1", "expired": False}]},
        ],
        "rc": 0,
        "calls": 2,
        "stderr": None,
    },
    {
        "name": "missing artifact after all polls fails with error",
        "responses": [
            {"rc": 0, "artifacts": [{"name": "binary", "expired": False}, {"name": "run", "expired": False}, {"name": "raw", "expired": False}]},
        ],
        "rc": 1,
        "calls": 30,
        "stderr": None,
    },
    {
        "name": "repeated API errors fail and print the last error",
        "responses": [
            {"rc": 1, "stderr": "gh: Forbidden (HTTP 403)\n"},
        ],
        "rc": 1,
        "calls": 30,
        "stderr": "HTTP 403",
    },
]

GH = '''
import json, os, shutil, sys
from pathlib import Path

args = sys.argv[1:]
if args[0] == "api":
    if "repos/rapira-rs/rapira/commits/nightly" in args:
        print(os.environ["SHA"])
    elif any("repos/rapira-rs/rapira/commits/" in arg for arg in args):
        print(os.environ["BASE_SHA"])
    elif any("/releases/tags/" in arg for arg in args):
        print(os.environ["BASE_ASSET"] if any(arg.endswith("/binaries") for arg in args) else os.environ["ASSET"])
    elif any("/contents/" in arg for arg in args):
        mode = os.environ.get("INDEX_MODE", "empty")
        if mode == "404":
            print("gh: Not Found (HTTP 404)", file=sys.stderr)
            sys.exit(1)
        if mode == "504":
            print("gh: Gateway Timeout (HTTP 504)", file=sys.stderr)
            sys.exit(1)
        if mode == "present":
            print(json.dumps({"runs": [{"rapira_sha": os.environ["SHA"], "smoke": False}]}))
        else:
            print('{"runs": []}')
    elif any(arg.endswith("/pulls") for arg in args):
        print("null")
    else:
        sys.exit("unexpected gh api: " + repr(args))
elif args[:2] == ["release", "download"]:
    dest = Path(args[args.index("-D") + 1])
    dest.mkdir(parents=True, exist_ok=True)
    src = Path(os.environ["BASE_RELEASE"]) if args[2] == "binaries" else Path(os.environ["RELEASE"])
    for index, arg in enumerate(args):
        if arg == "-p":
            shutil.copyfile(src / args[index + 1], dest / args[index + 1])
elif args[:2] == ["release", "upload"]:
    Path("uploaded.json").write_text(json.dumps([arg for arg in args if arg.startswith("binary/")]))
else:
    sys.exit("unexpected gh: " + repr(args))
'''

# Runs the real jq expression passed to gh api --jq against a JSON release payload in RELEASE_JSON.
GH_PRUNE = '''
import json, os, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
if args[0] == "api":
    jq_expr = args[args.index("--jq") + 1]
    proc = subprocess.run(["jq", "-r", jq_expr], input=os.environ["RELEASE_JSON"], text=True, capture_output=True, check=True)
    sys.stdout.write(proc.stdout)
elif args[:2] == ["release", "delete-asset"]:
    path = Path("deleted.json")
    names = json.loads(path.read_text()) if path.exists() else []
    path.write_text(json.dumps(names + [args[3]]))
else:
    sys.exit("unexpected gh: " + repr(args))
'''

GH_ARTIFACTS = '''
import json, os, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
if args[0] != "api" or "/actions/runs/999/artifacts" not in args[1]:
    sys.exit("unexpected gh: " + repr(args))
count_path = Path("calls.txt")
count = int(count_path.read_text()) if count_path.exists() else 0
count += 1
count_path.write_text(str(count))
responses = json.loads(os.environ["RESPONSES"])
item = responses[min(count - 1, len(responses) - 1)]
if item["rc"] != 0:
    sys.stderr.write(item.get("stderr", ""))
    sys.exit(item["rc"])
jq_expr = args[args.index("--jq") + 1]
payload = json.dumps({"artifacts": item["artifacts"]})
proc = subprocess.run(["jq", "-r", jq_expr], input=payload, text=True, capture_output=True, check=True)
sys.stdout.write(proc.stdout)
'''

MAKE = '''
import json, os, sys
from pathlib import Path

path = Path("make.json")
calls = json.loads(path.read_text()) if path.exists() else []
calls.append(sys.argv[1:])
path.write_text(json.dumps(calls))
if os.environ["RETRY"] == "1" and len(calls) == 1:
    print("Error: Error waiting for instance to create: The zone 'projects/rustatian/zones/europe-west4-a' does not have enough resources available to fulfill the request.  '(resource type:compute)'.")
    sys.exit(1)
if os.environ["RETRY"] == "other":
    print("ERROR: apply failed; a partial rig may be billing, run 'make down'.")
    sys.exit(1)
'''


def job(name, workflow=WORKFLOW):
    return re.search(rf"(?ms)^  {name}:\n(.*?)(?=^  \w+:|\Z)", workflow.read_text()).group(1)


def step(name, workflow=WORKFLOW):
    return re.search(rf"(?ms)^      - name: {re.escape(name)}\n(.*?)(?=^      - |^  \w+:|\Z)", workflow.read_text()).group(1)


def field(source, name, indent):
    match = re.search(rf"(?m)^{' ' * indent}{re.escape(name)}: (.+)$", source)
    return match.group(1) if match else ""


def script(name, workflow=WORKFLOW):
    block = step(name, workflow).split("        run: |\n", 1)[1]
    return textwrap.dedent(re.match(r"(?:          [^\n]*\n|\n)*", block).group(0))


def expression(value, context, status):
    # Evaluate the Boolean subset used by the job outputs and conditions.
    value = value.removeprefix("${{").removesuffix("}}").strip()
    if not value:
        return False
    value = re.sub(r"\b(?:steps|needs)\.[\w.]+", lambda match: repr(context.get(match.group(0), "")), value)
    value = value.replace("always()", "True").replace("cancelled()", repr(status == "cancelled")).replace("success()", repr(status == "success"))
    value = value.replace("&&", " and ").replace("||", " or ")
    value = re.sub(r"!(?!=)", "not ", value)
    return eval(value.strip(), {"__builtins__": {}}, {})


def executable(path, body):
    path.write_text(f"#!{sys.executable}\n" + body)
    path.chmod(0o755)


def make_release_assets(versions):
    assets = []
    for idx, (ver, php_minor, created) in enumerate(versions):
        assets.append({"name": f"rapira-v{ver}-php{php_minor}-linux-x86_64.tar.gz", "created_at": created, "id": idx * 2 + 1})
        assets.append({"name": f"rapira-v{ver}-SHA256SUMS.txt", "created_at": created, "id": idx * 2 + 2})
    return json.dumps({"assets": assets})


class WorkflowTest(unittest.TestCase):
    def test_timeout_budget_fits_job_timeout(self):
        job_timeout = int(field(job("bench"), "timeout-minutes", 4))
        rig_timeout = int(field(step("Create and provision the rig"), "timeout-minutes", 8))
        suite_timeout = int(field(step("Run the ci suite"), "timeout-minutes", 8))
        pgo_timeout = int(field(step("Make the PGO profile"), "timeout-minutes", 8))
        self.assertGreaterEqual(job_timeout, rig_timeout + suite_timeout + pgo_timeout + 10)

    def test_publish_readiness(self):
        for case in READY_CASES:
            with self.subTest(name=case["name"]):
                outcomes = {"suite": "success", "binary": "success", "run": "success", "raw": "success", "pgo": "success", "down": "success", "nuke": "skipped", **case["outcomes"]}
                for upload, name in {"run": "Upload the run file", "raw": "Upload the raw evidence"}.items():
                    if outcomes[upload] == "missing":
                        outcomes[upload] = "failure" if field(step(name), "if-no-files-found", 10) == "error" else "success"
                steps = {"suite": "Run the ci suite", "binary": "Upload the new binary", "run": "Upload the run file", "raw": "Upload the raw evidence", "pgo": "Make the PGO profile", "down": "Destroy the rig", "nuke": "Remove labeled leftovers"}
                context = {f"steps.{field(step(steps[name]), 'id', 8)}.outcome": outcome for name, outcome in outcomes.items()}
                ready = expression(field(job("bench"), "ready", 6), context, case["status"])
                self.assertEqual(ready, case["ready"])
                context.update({"needs.bench.outputs.ready": str(ready).lower(), "needs.bench.outputs.skip": "false"})
                condition = field(job("publish"), "if", 4)
                has_status = re.search(r"\b(?:always|cancelled|success|failure)\(\)", condition)
                publish = (bool(has_status) or case["status"] == "success") and expression(condition, context, case["status"])
                self.assertEqual(publish, case["publish"])

    def _run_resolve(self, root, index_mode="empty"):
        release(root / "release", b"captured binary")
        base_rel = root / "base-release"
        release(base_rel, b"base binary", asset=BASE_ASSET, sums=BASE_SUMS)
        (root / "bin").mkdir()
        executable(root / "bin/gh", GH)
        write_suites(root / "suites", 'base = "def5678"\n')
        env = dict(
            os.environ,
            PATH=f"{root / 'bin'}:{os.environ['PATH']}",
            PYTHONPATH=str(ROOT),
            SHA=SHA,
            BASE_SHA=BASE_SHA,
            ASSET=ASSET,
            BASE_ASSET=BASE_ASSET,
            RELEASE=str(root / "release"),
            BASE_RELEASE=str(base_rel),
            INDEX_MODE=index_mode,
            GITHUB_REPOSITORY="example/benchmarks",
            INPUT_SHA="",
            INPUT_VERSION="",
            GITHUB_OUTPUT=str(root / "outputs"),
            RUNNER_TEMP=str(root / "runner"),
        )
        return subprocess.run(["bash", "-e", "-c", script("Resolve the nightly and the base commits")], cwd=root, env=env, text=True, capture_output=True, check=False), env

    def test_resolve_captures_nightly_and_base_and_cache_uploads_only_release_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc, env = self._run_resolve(root)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            outputs = (root / "outputs").read_text().splitlines()
            self.assertIn("base7=def5678", outputs)
            binary = root / "runner/binary"
            base = root / "runner/base"
            self.assertEqual(json.loads((binary / "nightly.json").read_text()), {"sha": SHA, "version": VERSION, "asset": ASSET, "sums": SUMS})
            self.assertEqual((binary / ASSET).read_bytes(), (root / "release" / ASSET).read_bytes())
            self.assertEqual(json.loads((base / "base.json").read_text()), {"sha": BASE_SHA, "version": BASE_VERSION, "asset": BASE_ASSET, "sums": BASE_SUMS})
            self.assertEqual((base / BASE_ASSET).read_bytes(), (root / "base-release" / BASE_ASSET).read_bytes())
            shutil.copytree(binary, root / "binary")
            proc = subprocess.run(["bash", "-e", "-c", script("Cache the new binary")], cwd=root, env=env, text=True, capture_output=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(sorted(json.loads((root / "uploaded.json").read_text())), sorted([f"binary/{ASSET}", f"binary/{SUMS}"]))

    def test_resolve_index_error_handling(self):
        for case in INDEX_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                proc, _ = self._run_resolve(root, index_mode=case["index_mode"])
                self.assertEqual(proc.returncode, case["returncode"], proc.stdout + proc.stderr)
                if case["skip"] is not None:
                    self.assertIn(f"skip={case['skip']}", (root / "outputs").read_text().splitlines())

    def test_capacity_retry_uses_captured_directories(self):
        for case in UP_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                executable(root / "make", MAKE)
                env = dict(
                    os.environ,
                    PATH=f"{root}:{os.environ['PATH']}",
                    RETRY=case["retry"],
                    SHA7="abc1234",
                    BASE7="def5678",
                    IMAGE="fedora-cloud/fedora-cloud-44-test",
                    TTL="120",
                    RUNNER_TEMP=str(root / "runner"),
                )
                proc = subprocess.run(["bash", "-e", "-c", script("Create and provision the rig")], cwd=root, env=env, capture_output=True, text=True, check=False)
                self.assertEqual(proc.returncode, case["rc"], proc.stdout + proc.stderr)
                calls = json.loads((root / "make.json").read_text())
                ups = [args for args in calls if args[0] == "up"]
                self.assertEqual(len(ups), len(case["zones"]))
                for args, zone in zip(ups, case["zones"]):
                    self.assertIn(f"NIGHTLY_DIR={root / 'runner/binary'}", args)
                    self.assertIn(f"BASE_DIR={root / 'runner/base'}", args)
                    self.assertIn(zone, args)
                    self.assertIn("IMAGE=fedora-cloud/fedora-cloud-44-test", args)
                    self.assertIn("TTL=120", args)

    def test_makefile_up_does_not_echo_capacity_token(self):
        # bench.yml greps up.log for GCE capacity errors; Makefile must not print those strings unconditionally.
        makefile = (ROOT / "Makefile").read_text()
        self.assertNotIn("ZONE_RESOURCE_POOL_EXHAUSTED", makefile)
        self.assertNotIn("does not have enough resources available", makefile)

    def test_publish_copies_all_board_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bin").mkdir()
            executable(root / "bin/git", "import sys; sys.exit(0)\n")
            (root / "board").symlink_to(ROOT / "board")
            (root / "run/test").mkdir(parents=True)
            fixture = {**json.loads((ROOT / "tests/fixtures/board_runs.json").read_text())[0], "status": "complete"}
            (root / "run/test/run.json").write_text(json.dumps(fixture))
            (root / "pages/data").mkdir(parents=True)
            (root / "pages/data/keep.json").write_text("{}")
            (root / "pages/fonts").mkdir(parents=True)
            (root / "pages/fonts/old.woff2").write_bytes(b"stale")
            env = dict(os.environ, PATH=f"{root / 'bin'}:{os.environ['PATH']}", PYTHONPATH=str(ROOT))
            proc = subprocess.run(["bash", "-e", "-c", script("Publish the run to gh-pages")], cwd=root, env=env, text=True, capture_output=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            for rel in ("index.html", "theme.js", "themes.css", "rapira-fav.svg", "fonts/ibm-plex-sans-latin.woff2", "data/keep.json", "data/index.json", "data/board.json", ".nojekyll"):
                self.assertTrue((root / "pages" / rel).is_file(), rel)
            self.assertFalse((root / "pages/fonts/old.woff2").exists())
            self.assertFalse((root / "pages/VENDOR.md").exists())
        makefile = (ROOT / "Makefile").read_text()
        self.assertIn("rm -rf $(PAGES)/fonts", makefile)
        self.assertIn("cp -r board/. $(PAGES)/", makefile)
        self.assertIn("rm -f $(PAGES)/VENDOR.md", makefile)

    def test_resolve_fails_when_multiple_base_assets_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc, env = self._run_resolve(root)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            env["BASE_ASSET"] = f"{BASE_ASSET}\nrapira-v{BASE_VERSION}-php8.6-linux-x86_64.tar.gz"
            proc = subprocess.run(["bash", "-e", "-c", script("Resolve the nightly and the base commits")], cwd=root, env=env, text=True, capture_output=True, check=False)
            self.assertEqual(proc.returncode, 1)
            self.assertIn("found 2", proc.stdout + proc.stderr)

    @unittest.skipUnless(shutil.which("jq"), "jq is not installed")
    def test_prune_keeps_newest_ten_and_baseline_using_real_jq(self):
        # 13 builds: oldest is baseline def5678, second oldest is 0123abc (no retained sibling -> deletes tarball + sums),
        # third oldest is 0000000 php8.5 (retained php8.6 sibling in newest 10 -> deletes tarball only, keeps sums).
        versions = [
            ("0.8.1-nightly.def5678", "8.5", "2026-10-01T00:00:00Z"),
            ("0.9.0-nightly.0123abc", "8.5", "2026-10-02T00:00:00Z"),
            ("0.9.2-nightly.0000000", "8.5", "2026-10-03T00:00:00Z"),
            *[(f"0.9.2-nightly.{i:07x}", "8.6", f"2026-11-{i + 1:02d}T00:00:00Z") for i in range(10)],
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bin").mkdir()
            executable(root / "bin/gh", GH_PRUNE)
            write_suites(root / "suites", 'base = "def5678"\n')
            env = dict(os.environ, PATH=f"{root / 'bin'}:{os.environ['PATH']}", PYTHONPATH=str(ROOT), RELEASE_JSON=make_release_assets(versions), GITHUB_REPOSITORY="example/benchmarks")
            proc = subprocess.run(["bash", "-e", "-c", script("Prune the binaries release")], cwd=root, env=env, text=True, capture_output=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            deleted = json.loads((root / "deleted.json").read_text())
            self.assertEqual(deleted, [
                "rapira-v0.9.2-nightly.0000000-php8.5-linux-x86_64.tar.gz",
                "rapira-v0.9.0-nightly.0123abc-php8.5-linux-x86_64.tar.gz",
                "rapira-v0.9.0-nightly.0123abc-SHA256SUMS.txt",
            ])

    @unittest.skipUnless(shutil.which("jq"), "jq is not installed")
    def test_wait_for_pages_artifact_handles_eventual_consistency(self):
        publish_job = job("publish")
        self.assertEqual(field(publish_job, "actions", 6), "read")
        upload_pos = publish_job.index("- name: Upload the Pages site")
        wait_pos = publish_job.index("- name: Wait for the Pages artifact")
        deploy_pos = publish_job.index("- name: Deploy the Pages site")
        self.assertLess(upload_pos, wait_pos)
        self.assertLess(wait_pos, deploy_pos)
        self.assertEqual(field(step("Upload the Pages site"), "name", 10), "github-pages-${{ github.run_attempt }}")
        self.assertEqual(field(step("Wait for the Pages artifact"), "ARTIFACT_NAME", 10), "github-pages-${{ github.run_attempt }}")
        self.assertEqual(field(step("Deploy the Pages site"), "artifact_name", 10), "github-pages-${{ github.run_attempt }}")
        wait_script = script("Wait for the Pages artifact")
        for case in ARTIFACT_WAIT_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "bin").mkdir()
                executable(root / "bin/gh", GH_ARTIFACTS)
                executable(root / "bin/sleep", "import sys; sys.exit(0)\n")
                env = dict(
                    os.environ,
                    PATH=f"{root / 'bin'}:{os.environ['PATH']}",
                    GITHUB_REPOSITORY="example/benchmarks",
                    GITHUB_RUN_ID="999",
                    ARTIFACT_NAME="github-pages-1",
                    RESPONSES=json.dumps(case["responses"]),
                )
                proc = subprocess.run(["bash", "-e", "-c", wait_script], cwd=root, env=env, text=True, capture_output=True, check=False)
                self.assertEqual(proc.returncode, case["rc"], proc.stdout + proc.stderr)
                self.assertEqual(int((root / "calls.txt").read_text()), case["calls"])
                if case["rc"] != 0:
                    self.assertIn("github-pages-1", proc.stdout + proc.stderr)
                if case["stderr"] is not None:
                    self.assertIn(case["stderr"], proc.stderr)

    @unittest.skipUnless(shutil.which("jq"), "jq is not installed")
    def test_pages_workflow_deploys_gh_pages_safely(self):
        text = PAGES_WORKFLOW.read_text()
        self.assertIn("workflow_dispatch:", text)
        deploy_job = job("deploy", PAGES_WORKFLOW)
        self.assertEqual(field(deploy_job, "actions", 6), "read")
        self.assertEqual(field(deploy_job, "contents", 6), "read")
        self.assertEqual(field(deploy_job, "pages", 6), "write")
        self.assertEqual(field(deploy_job, "id-token", 6), "write")
        self.assertEqual(field(deploy_job, "ref", 10), "gh-pages")
        self.assertEqual(field(deploy_job, "path", 10), "pages")
        self.assertEqual(field(deploy_job, "persist-credentials", 10), "false")
        upload_pos = deploy_job.index("- name: Upload the Pages site")
        wait_pos = deploy_job.index("- name: Wait for the Pages artifact")
        deploy_pos = deploy_job.index("- name: Deploy the Pages site")
        self.assertLess(upload_pos, wait_pos)
        self.assertLess(wait_pos, deploy_pos)
        self.assertEqual(field(step("Upload the Pages site", PAGES_WORKFLOW), "name", 10), "github-pages-${{ github.run_attempt }}")
        self.assertEqual(field(step("Wait for the Pages artifact", PAGES_WORKFLOW), "ARTIFACT_NAME", 10), "github-pages-${{ github.run_attempt }}")
        self.assertEqual(field(step("Deploy the Pages site", PAGES_WORKFLOW), "artifact_name", 10), "github-pages-${{ github.run_attempt }}")
        wait_script = script("Wait for the Pages artifact", PAGES_WORKFLOW)
        for case in ARTIFACT_WAIT_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "bin").mkdir()
                executable(root / "bin/gh", GH_ARTIFACTS)
                executable(root / "bin/sleep", "import sys; sys.exit(0)\n")
                env = dict(
                    os.environ,
                    PATH=f"{root / 'bin'}:{os.environ['PATH']}",
                    GITHUB_REPOSITORY="example/benchmarks",
                    GITHUB_RUN_ID="999",
                    ARTIFACT_NAME="github-pages-1",
                    RESPONSES=json.dumps(case["responses"]),
                )
                proc = subprocess.run(["bash", "-e", "-c", wait_script], cwd=root, env=env, text=True, capture_output=True, check=False)
                self.assertEqual(proc.returncode, case["rc"], proc.stdout + proc.stderr)
                self.assertEqual(int((root / "calls.txt").read_text()), case["calls"])
                if case["rc"] != 0:
                    self.assertIn("github-pages-1", proc.stdout + proc.stderr)
                if case["stderr"] is not None:
                    self.assertIn(case["stderr"], proc.stderr)
