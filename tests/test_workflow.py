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

from box import helper
from rig import pgo as rig_pgo
from tests.test_base import write_suites
from tests.test_pgo import make_index_entry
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
    {"name": "HTTP 404 treats missing index as empty and proceeds", "index_mode": "404", "pgo_only": "false", "returncode": 0, "skip": "false"},
    {"name": "HTTP 504 fails resolve instead of running a duplicate bench", "index_mode": "504", "pgo_only": "false", "returncode": 1, "skip": None},
    {"name": "commit already on the board skips on full bench", "index_mode": "present", "pgo_only": "false", "returncode": 0, "skip": "true"},
    {"name": "pgo_only proceeds even when commit is already on the board", "index_mode": "present", "pgo_only": "true", "returncode": 0, "skip": "false"},
]

PGO_READY_CASES = [
    {"name": "x86_64 PGO upload and cleanup publish PGO release", "outcomes": {}, "arm64_ready": False, "status": "success", "pgo_ready": True, "publish_pgo": True},
    {"name": "both x86_64 and arm64 ready publish PGO release", "outcomes": {}, "arm64_ready": True, "status": "success", "pgo_ready": True, "publish_pgo": True},
    {"name": "failed x86_64 PGO still publishes when arm64 PGO is ready", "outcomes": {"pgo": "failure", "pgo_upload": "skipped"}, "arm64_ready": True, "status": "failure", "pgo_ready": False, "publish_pgo": True},
    {"name": "failed x86_64 PGO and unready arm64 block PGO publish", "outcomes": {"pgo": "failure", "pgo_upload": "skipped"}, "arm64_ready": False, "status": "failure", "pgo_ready": False, "publish_pgo": False},
    {"name": "failed PGO artifact upload blocks PGO publish when arm64 is unready", "outcomes": {"pgo_upload": "failure"}, "arm64_ready": False, "status": "failure", "pgo_ready": False, "publish_pgo": False},
    {"name": "failed destroy recovered by nuke still publishes PGO release", "outcomes": {"down": "failure", "nuke": "success"}, "arm64_ready": False, "status": "failure", "pgo_ready": True, "publish_pgo": True},
    {"name": "failed destroy and failed nuke block PGO publish when arm64 is unready", "outcomes": {"down": "failure", "nuke": "failure"}, "arm64_ready": False, "status": "failure", "pgo_ready": False, "publish_pgo": False},
    {"name": "cancelled workflow blocks PGO publish", "outcomes": {}, "arm64_ready": True, "status": "cancelled", "pgo_ready": True, "publish_pgo": False},
]

PGO_PUBLISH_CASES = [
    {
        "name": "HTTP 404 creates pgo release and uploads immutable archive without clobber before index",
        "mode": "404",
        "targets": ["x86_64-unknown-linux-gnu"],
        "existing_index": None,
        "assets": [],
        "rc": 0,
        "created": True,
        "uploads": [{"file": "<ARCHIVE:x86_64-unknown-linux-gnu>", "clobber": False}, {"file": "pgo-dist/pgo-index.json", "clobber": True}],
        "deleted": [],
    },
    {
        "name": "dual x86_64 and arm64 profiles upload both immutable archives before one atomic index update",
        "mode": "existing",
        "targets": ["x86_64-unknown-linux-gnu", "aarch64-unknown-linux-gnu"],
        "existing_index": {
            "schema": "rapira-pgo-index/1",
            "profiles": [
                make_index_entry("0000001" + "0" * 33, "2025-12-02T00:00:00Z", target="x86_64-unknown-linux-gnu"),
            ],
        },
        "assets": [
            "pgo-index.json",
            "pgo-0000001-aaaaaaaa-linux-x86_64.tar.gz",
        ],
        "rc": 0,
        "created": False,
        "uploads": [
            {"file": "<ARCHIVE:aarch64-unknown-linux-gnu>", "clobber": False},
            {"file": "<ARCHIVE:x86_64-unknown-linux-gnu>", "clobber": False},
            {"file": "pgo-dist/pgo-index.json", "clobber": True},
        ],
        "deleted": [],
    },
    {
        "name": "existing release updates index, uploads immutable archive before index, and prunes old assets",
        "mode": "existing",
        "targets": ["x86_64-unknown-linux-gnu"],
        "existing_index": {
            "schema": "rapira-pgo-index/1",
            "profiles": [
                make_index_entry(f"{i:07x}" + "0" * 33, f"2025-12-{i + 1:02d}T00:00:00Z")
                for i in range(1, 12)
            ],
        },
        "assets": [
            "pgo-index.json",
            *[f"pgo-{i:07x}-aaaaaaaa-linux-x86_64.tar.gz" for i in range(1, 12)],
        ],
        "rc": 0,
        "created": False,
        "uploads": [{"file": "<ARCHIVE:x86_64-unknown-linux-gnu>", "clobber": False}, {"file": "pgo-dist/pgo-index.json", "clobber": True}],
        "deleted": [
            "pgo-0000001-aaaaaaaa-linux-x86_64.tar.gz",
            "pgo-0000002-aaaaaaaa-linux-x86_64.tar.gz",
        ],
    },
    {
        "name": "retry skips already uploaded immutable archive and still updates index",
        "mode": "existing",
        "targets": ["x86_64-unknown-linux-gnu"],
        "existing_index": {
            "schema": "rapira-pgo-index/1",
            "profiles": [
                make_index_entry("0000001" + "0" * 33, "2025-12-02T00:00:00Z"),
            ],
        },
        "assets": [
            "pgo-index.json",
            "pgo-0000001-aaaaaaaa-linux-x86_64.tar.gz",
            "<ARCHIVE_NAME:x86_64-unknown-linux-gnu>",
        ],
        "rc": 0,
        "created": False,
        "uploads": [{"file": "pgo-dist/pgo-index.json", "clobber": True}],
        "deleted": [],
    },
    {
        "name": "missing pgo-index.json with existing archives fails without uploading or deleting",
        "mode": "existing",
        "targets": ["x86_64-unknown-linux-gnu"],
        "existing_index": None,
        "assets": [
            "pgo-0000001-aaaaaaaa-linux-x86_64.tar.gz",
        ],
        "rc": 1,
        "created": False,
        "uploads": [],
        "deleted": [],
    },
    {
        "name": "HTTP 504 fails without creating release or uploading",
        "mode": "504",
        "targets": ["x86_64-unknown-linux-gnu"],
        "existing_index": None,
        "assets": [],
        "rc": 1,
        "created": False,
        "uploads": [],
        "deleted": [],
    },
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
calls_path = Path("gh_calls.json")
calls = json.loads(calls_path.read_text()) if calls_path.exists() else []
calls.append(args)
calls_path.write_text(json.dumps(calls))
if args[0] == "api":
    if any(arg.startswith("repos/rapira-rs/rapira/commits/v") for arg in args) or "repos/rapira-rs/rapira/commits/nightly" in args:
        if os.environ.get("COMMIT_FAIL"):
            print(os.environ["COMMIT_FAIL"], file=sys.stderr)
            sys.exit(1)
        print(os.environ["SHA"])
    elif any("repos/rapira-rs/rapira/commits/" in arg for arg in args):
        print(os.environ["BASE_SHA"])
    elif any("/releases/tags/" in arg for arg in args):
        if any(arg.endswith("/binaries") for arg in args):
            print(os.environ["BASE_ASSET"])
        else:
            if os.environ.get("RELEASE_API_FAIL"):
                print(os.environ["RELEASE_API_FAIL"], file=sys.stderr)
                sys.exit(1)
            print(os.environ["ASSET"])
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

GH_PGO_PUBLISH = '''
import json, os, sys
from pathlib import Path

log_path = Path("gh_log.json")
log = json.loads(log_path.read_text()) if log_path.exists() else {"created": False, "uploads": [], "deleted": []}
args = sys.argv[1:]
if args[0] == "api" and args[1].endswith("/releases/tags/pgo"):
    mode = os.environ["PGO_RELEASE_MODE"]
    if mode == "404":
        print("gh: Not Found (HTTP 404)", file=sys.stderr)
        sys.exit(1)
    if mode == "504":
        print("gh: Gateway Timeout (HTTP 504)", file=sys.stderr)
        sys.exit(1)
    print(os.environ["PGO_ASSETS_JSON"])
elif args[:3] == ["release", "create", "pgo"]:
    log["created"] = True
    log_path.write_text(json.dumps(log))
elif args[:3] == ["release", "download", "pgo"]:
    dest = Path(args[args.index("-D") + 1])
    (dest / "pgo-index.json").write_text(os.environ["EXISTING_INDEX_JSON"])
elif args[:3] == ["release", "upload", "pgo"]:
    clobber = "--clobber" in args[3:]
    log["uploads"].extend({"file": arg, "clobber": clobber} for arg in args[3:] if arg.startswith("pgo-dist/"))
    log_path.write_text(json.dumps(log))
elif args[:3] == ["release", "delete-asset", "pgo"]:
    log["deleted"].append(args[3])
    log_path.write_text(json.dumps(log))
else:
    sys.exit("unexpected gh: " + repr(args))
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
    value = re.sub(r"\b(?:steps|needs|inputs)\.[\w.]+", lambda match: repr(context.get(match.group(0), "")), value)
    value = value.replace("always()", "True").replace("cancelled()", repr(status == "cancelled")).replace("success()", repr(status == "success"))
    value = value.replace("&&", " and ").replace("||", " or ")
    value = re.sub(r"!(?!=)", "not ", value)
    return eval(value.strip(), {"__builtins__": {}}, {"true": True, "false": False})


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
        arm64_timeout = int(field(job("pgo_arm64"), "timeout-minutes", 4))
        php_timeout = int(field(step("Build PHP 8.6 ZTS embed"), "timeout-minutes", 8))
        arm64_pgo_timeout = int(field(step("Make the ARM64 PGO profile"), "timeout-minutes", 8))
        self.assertGreaterEqual(arm64_timeout, php_timeout + arm64_pgo_timeout + 10)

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

    def _gh_calls(self, root):
        calls_path = root / "gh_calls.json"
        return json.loads(calls_path.read_text()) if calls_path.exists() else []

    def _run_resolve(self, root, index_mode="empty", pgo_only="false", input_tag="", commit_fail=""):
        (root / "bin").mkdir(exist_ok=True)
        executable(root / "bin/gh", GH)
        env = dict(
            os.environ,
            PATH=f"{root / 'bin'}:{os.environ['PATH']}",
            SHA=SHA,
            INDEX_MODE=index_mode,
            COMMIT_FAIL=commit_fail,
            GITHUB_REPOSITORY="example/benchmarks",
            INPUT_TAG=input_tag,
            PGO_ONLY=pgo_only,
            GITHUB_OUTPUT=str(root / "outputs"),
        )
        return subprocess.run(["bash", "-e", "-c", script("Resolve the target commit")], cwd=root, env=env, text=True, capture_output=True, check=False), env

    def _run_capture(self, root, pgo_only="false", release_tag="nightly", asset=ASSET, sums=SUMS, release_api_fail=""):
        release(root / "release", b"captured binary", asset=asset, sums=sums)
        base_rel = root / "base-release"
        release(base_rel, b"base binary", asset=BASE_ASSET, sums=BASE_SUMS)
        (root / "bin").mkdir(exist_ok=True)
        executable(root / "bin/gh", GH)
        write_suites(root / "suites", 'base = "def5678"\n')
        env = dict(
            os.environ,
            PATH=f"{root / 'bin'}:{os.environ['PATH']}",
            PYTHONPATH=str(ROOT),
            RELEASE_TAG=release_tag,
            SHA=SHA,
            SHA7=SHA[:7],
            BASE_SHA=BASE_SHA,
            ASSET=asset,
            BASE_ASSET=BASE_ASSET,
            RELEASE=str(root / "release"),
            BASE_RELEASE=str(base_rel),
            RELEASE_API_FAIL=release_api_fail,
            GITHUB_REPOSITORY="example/benchmarks",
            INPUT_SHA="",
            INPUT_VERSION="",
            PGO_ONLY=pgo_only,
            GITHUB_OUTPUT=str(root / "outputs"),
            RUNNER_TEMP=str(root / "runner"),
        )
        return subprocess.run(["bash", "-e", "-c", script("Capture the release and the base assets")], cwd=root, env=env, text=True, capture_output=True, check=False), env

    def test_resolve_captures_nightly_and_base_and_cache_uploads_only_release_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc, env = self._run_capture(root)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            outputs = (root / "outputs").read_text().splitlines()
            self.assertIn("base7=def5678", outputs)
            self.assertIn("ready=true", outputs)
            binary = root / "runner/binary"
            base = root / "runner/base"
            self.assertEqual(json.loads((binary / "nightly.json").read_text()), {"sha": SHA, "version": VERSION, "asset": ASSET, "sums": SUMS, "ref": "nightly", "build": "nightly"})
            self.assertEqual((binary / ASSET).read_bytes(), (root / "release" / ASSET).read_bytes())
            self.assertEqual((binary / SUMS).read_bytes(), (root / "release" / SUMS).read_bytes())
            self.assertEqual(json.loads((base / "base.json").read_text()), {"sha": BASE_SHA, "version": BASE_VERSION, "asset": BASE_ASSET, "sums": BASE_SUMS})
            self.assertEqual((base / BASE_ASSET).read_bytes(), (root / "base-release" / BASE_ASSET).read_bytes())
            calls = self._gh_calls(root)
            self.assertIn(["api", "repos/rapira-rs/rapira/releases/tags/nightly", "--jq", ".assets[].name"], calls)
            self.assertIn(["release", "download", "nightly", "-R", "rapira-rs/rapira", "-D", str(binary), "-p", ASSET, "-p", SUMS], calls)
            shutil.copytree(binary, root / "binary")
            proc = subprocess.run(["bash", "-e", "-c", script("Cache the new binary")], cwd=root, env=env, text=True, capture_output=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(sorted(json.loads((root / "uploaded.json").read_text())), sorted([f"binary/{ASSET}", f"binary/{SUMS}"]))

    def test_resolve_release_tag_and_rejects_invalid_tags(self):
        rel_ver = "0.13.0"
        rel_asset = f"rapira-v{rel_ver}-php8.6-linux-x86_64.tar.gz"
        rel_sums = f"rapira-v{rel_ver}-SHA256SUMS.txt"
        rc_ver = "0.13.0-rc-1"
        rc_asset = f"rapira-v{rc_ver}-php8.6-linux-x86_64.tar.gz"
        rc_sums = f"rapira-v{rc_ver}-SHA256SUMS.txt"
        valid_cases = [
            {"name": "release tag resolves exact tag and outputs", "input_tag": "v0.13.0", "want_tag": "v0.13.0", "asset": rel_asset, "version": rel_ver, "sums": rel_sums, "build": "release"},
            {"name": "prerelease hyphen tag resolves exact tag", "input_tag": "v0.13.0-rc-1", "want_tag": "v0.13.0-rc-1", "asset": rc_asset, "version": rc_ver, "sums": rc_sums, "build": "release"},
            {"name": "prerelease dot tag resolves exact tag", "input_tag": "v0.13.0-rc.1", "want_tag": "v0.13.0-rc.1", "asset": "rapira-v0.13.0-rc.1-php8.6-linux-x86_64.tar.gz", "version": "0.13.0-rc.1", "sums": "rapira-v0.13.0-rc.1-SHA256SUMS.txt", "build": "release"},
            {"name": "empty tag falls back to nightly", "input_tag": "", "want_tag": "nightly", "asset": ASSET, "version": VERSION, "sums": SUMS, "build": "nightly"},
        ]
        for case in valid_cases:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                proc, _ = self._run_resolve(root, input_tag=case["input_tag"])
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                outputs = (root / "outputs").read_text().splitlines()
                self.assertIn(f"tag={case['want_tag']}", outputs)
                self.assertIn(f"sha={SHA}", outputs)
                self.assertIn(f"sha7={SHA[:7]}", outputs)
                self.assertIn("skip=false", outputs)
                calls = self._gh_calls(root)
                self.assertEqual(calls[0], ["api", f"repos/rapira-rs/rapira/commits/{case['want_tag']}", "--jq", ".sha"])
                cap_root = root / "capture"
                cap_root.mkdir()
                cap_proc, _ = self._run_capture(cap_root, release_tag=case["want_tag"], asset=case["asset"], sums=case["sums"])
                self.assertEqual(cap_proc.returncode, 0, cap_proc.stdout + cap_proc.stderr)
                cap_outputs = (cap_root / "outputs").read_text().splitlines()
                self.assertIn("base7=def5678", cap_outputs)
                self.assertIn("ready=true", cap_outputs)
                binary = cap_root / "runner/binary"
                meta = json.loads((binary / "nightly.json").read_text())
                self.assertEqual(meta, {"sha": SHA, "version": case["version"], "asset": case["asset"], "sums": case["sums"], "ref": case["want_tag"], "build": case["build"]})
                self.assertEqual((binary / case["asset"]).read_bytes(), (cap_root / "release" / case["asset"]).read_bytes())
                self.assertEqual((binary / case["sums"]).read_bytes(), (cap_root / "release" / case["sums"]).read_bytes())
                cap_calls = self._gh_calls(cap_root)
                self.assertIn(["api", f"repos/rapira-rs/rapira/releases/tags/{case['want_tag']}", "--jq", ".assets[].name"], cap_calls)
                self.assertIn(["release", "download", case["want_tag"], "-R", "rapira-rs/rapira", "-D", str(binary), "-p", case["asset"], "-p", case["sums"]], cap_calls)

        invalid_tags = [
            ("traversal tag", "../evil"),
            ("query string tag", "v0.13.0?x=1"),
            ("branch name tag", "main"),
            ("double dot prerelease", "v0.13.0-rc..1"),
            ("double dot range", "v0.13.0..main"),
            ("trailing dot prerelease", "v0.13.0-rc.1."),
            ("multiline injection", "v0.13.0\n::error::injected"),
        ]
        for label, bad_tag in invalid_tags:
            with self.subTest(name=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                proc, _ = self._run_resolve(root, input_tag=bad_tag)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                combined = proc.stdout + proc.stderr
                self.assertIn("invalid rapira tag", combined)
                self.assertNotIn("::error::injected", combined)
                self.assertEqual(self._gh_calls(root), [])

        with self.subTest(name="commit lookup API error fails resolve"), tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc, _ = self._run_resolve(root, input_tag="v0.13.0", commit_fail="gh: Not Found (HTTP 404)")
            self.assertEqual(proc.returncode, 1)
            self.assertIn("HTTP 404", proc.stderr)

        with self.subTest(name="missing php8.6 asset fails capture"), tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wrong_asset = "rapira-v0.13.0-php8.5-linux-x86_64.tar.gz"
            proc, _ = self._run_capture(root, release_tag="v0.13.0", asset=wrong_asset, sums=rel_sums)
            self.assertEqual(proc.returncode, 1)
            self.assertIn("has no php8.6 linux x86_64 asset", proc.stdout + proc.stderr)

        with self.subTest(name="release API error stops capture without missing-asset error"), tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc, _ = self._run_capture(root, release_tag="v0.13.0", asset=rel_asset, sums=rel_sums, release_api_fail="gh: Bad Gateway (HTTP 502)")
            self.assertEqual(proc.returncode, 1)
            combined = proc.stdout + proc.stderr
            self.assertIn("HTTP 502", combined)
            self.assertNotIn("has no php8.6 linux x86_64 asset", combined)

    def test_resolve_index_error_handling(self):
        for case in INDEX_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                proc, _ = self._run_resolve(root, index_mode=case["index_mode"], pgo_only=case["pgo_only"])
                self.assertEqual(proc.returncode, case["returncode"], proc.stdout + proc.stderr)
                if case["skip"] is not None:
                    outputs = (root / "outputs").read_text().splitlines()
                    self.assertIn(f"skip={case['skip']}", outputs)
                    if case["skip"] == "false":
                        self.assertIn("tag=nightly", outputs)
                        self.assertIn(f"sha={SHA}", outputs)
                        self.assertIn(f"sha7={SHA[:7]}", outputs)

    def test_pgo_publish_readiness_and_pgo_only_step_guards(self):
        for name in ("Upload the new binary", "Run the ci suite", "Upload the run file", "Upload the raw evidence"):
            cond = field(step(name), "if", 8)
            self.assertFalse(expression(cond, {"steps.capture.outputs.ready": "true", "inputs.pgo_only": True}, "success"), name)
            self.assertTrue(expression(cond, {"steps.capture.outputs.ready": "true", "inputs.pgo_only": False}, "success"), name)
        pgo_cond = field(step("Make the PGO profile"), "if", 8)
        self.assertTrue(expression(pgo_cond, {"steps.capture.outputs.ready": "true", "inputs.pgo_only": True}, "success"))
        for case in PGO_READY_CASES:
            with self.subTest(name=case["name"]):
                outcomes = {"pgo": "success", "pgo_upload": "success", "down": "success", "nuke": "skipped", **case["outcomes"]}
                steps = {
                    "pgo": "Make the PGO profile", "pgo_upload": "Upload the PGO profile",
                    "down": "Destroy the rig", "nuke": "Remove labeled leftovers",
                }
                context = {f"steps.{field(step(steps[name]), 'id', 8)}.outcome": outcomes[name] for name in steps}
                pgo_ready = expression(field(job("bench"), "pgo_ready", 6), context, case["status"])
                self.assertEqual(pgo_ready, case["pgo_ready"])
                arm64_ctx = {
                    "steps.pgo.outcome": "success" if case["arm64_ready"] else "failure",
                    "steps.pgo_upload.outcome": "success" if case["arm64_ready"] else "skipped",
                }
                arm64_ready = expression(field(job("pgo_arm64"), "pgo_ready", 6), arm64_ctx, case["status"])
                self.assertEqual(arm64_ready, case["arm64_ready"])
                context["needs.bench.outputs.pgo_ready"] = str(pgo_ready).lower()
                context["needs.pgo_arm64.outputs.pgo_ready"] = str(arm64_ready).lower()
                condition = field(job("publish_pgo"), "if", 4)
                has_status = re.search(r"\b(?:always|cancelled|success|failure)\(\)", condition)
                publish_pgo = (bool(has_status) or case["status"] == "success") and expression(condition, context, case["status"])
                self.assertEqual(publish_pgo, case["publish_pgo"])

    def test_pgo_arm64_resolve_and_hardening(self):
        resolve_job = job("resolve")
        self.assertEqual(field(resolve_job, "contents", 6), "read")
        bench_job = job("bench")
        self.assertEqual(field(bench_job, "needs", 4), "resolve")
        self.assertEqual(field(bench_job, "if", 4), "needs.resolve.outputs.skip == 'false'")
        self.assertEqual(field(bench_job, "sha7", 6), "${{ needs.resolve.outputs.sha7 }}")
        arm64_job = job("pgo_arm64")
        self.assertEqual(field(arm64_job, "needs", 4), "resolve")
        self.assertEqual(field(arm64_job, "if", 4), "needs.resolve.outputs.skip == 'false'")
        self.assertEqual(field(arm64_job, "sha7", 6), "${{ needs.resolve.outputs.sha7 }}")
        self.assertEqual(field(arm64_job, "runs-on", 4), "ubuntu-26.04-arm")
        self.assertEqual(field(arm64_job, "contents", 6), "read")
        self.assertEqual(field(arm64_job, "persist-credentials", 10), "false")
        pgo_step = step("Make the ARM64 PGO profile")
        self.assertEqual(field(pgo_step, "SHA", 10), "${{ needs.resolve.outputs.sha }}")
        self.assertNotIn("${{", field(pgo_step, "run", 8))
        self.assertEqual(field(step("Upload the ARM64 PGO profile"), "name", 10), "pgo-${{ needs.resolve.outputs.sha7 }}-arm64")

    def test_publish_pgo_release_step(self):
        publish_pgo_job = job("publish_pgo")
        self.assertEqual(field(publish_pgo_job, "contents", 6), "write")
        self.assertEqual(field(publish_pgo_job, "actions", 6), "")
        publish_script = script("Publish the PGO profile")
        for case in PGO_PUBLISH_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "bin").mkdir()
                executable(root / "bin/gh", GH_PGO_PUBLISH)
                probe_assets = {}
                for target in case["targets"]:
                    subdir = "aarch64" if target == "aarch64-unknown-linux-gnu" else "x86_64"
                    pgo_dir = root / "pgo-inputs" / subdir
                    pgo_dir.mkdir(parents=True)
                    profdata = pgo_dir / "merged.profdata"
                    profdata.write_bytes(f"pgo-profile-bytes-{subdir}".encode())
                    helper.write_pgo(
                        pgo_dir / "pgo.json",
                        profdata,
                        SHA[:40],
                        target,
                        "rustc 1.100.1 (20ddd0171 2026-11-25)\nrelease: 1.100.1\nLLVM version: 23.1.5\n",
                        "LLVM version 23.1.5-rust-1.100.1-stable",
                        "PHP 8.6.1 (cli) (ZTS)",
                        "1",
                        "--cfg tokio_unstable -Cprofile-generate=/opt/bench/pgo/data",
                        "/opt/bench/pgo/data/rapira-<tag>-%p%c.profraw",
                        "--cfg tokio_unstable -Cprofile-use=<absolute path>/merged.profdata -Cllvm-args=-disable-vp",
                        ["hello-rapira-worker"],
                    )
                    probe_dir = root / f"probe-dist-{subdir}"
                    probe_assets[target] = rig_pgo.prepare_pgo_release([pgo_dir], probe_dir, release_assets=[])["assets"][0]

                def expand_token(value: str, *, _probe=probe_assets) -> str:
                    if value.startswith("<ARCHIVE:") and value.endswith(">"):
                        return f"pgo-dist/{_probe[value[len('<ARCHIVE:'):-1]]}"
                    if value.startswith("<ARCHIVE_NAME:") and value.endswith(">"):
                        return _probe[value[len("<ARCHIVE_NAME:"):-1]]
                    return value

                assets = [expand_token(name) for name in case["assets"]]
                env = dict(
                    os.environ,
                    PATH=f"{root / 'bin'}:{os.environ['PATH']}",
                    PYTHONPATH=str(ROOT),
                    GITHUB_REPOSITORY="example/benchmarks",
                    PGO_RELEASE_MODE=case["mode"],
                    PGO_ASSETS_JSON=json.dumps(assets),
                    EXISTING_INDEX_JSON=json.dumps(case["existing_index"]) if case["existing_index"] else "",
                )
                proc = subprocess.run(["bash", "-e", "-c", publish_script], cwd=root, env=env, text=True, capture_output=True, check=False)
                self.assertEqual(proc.returncode, case["rc"], proc.stdout + proc.stderr)
                log_path = root / "gh_log.json"
                log = json.loads(log_path.read_text()) if log_path.exists() else {"created": False, "uploads": [], "deleted": []}
                self.assertEqual(log["created"], case["created"])
                expected_uploads = [
                    {"file": expand_token(item["file"]), "clobber": item["clobber"]}
                    for item in case["uploads"]
                ]
                self.assertEqual(log["uploads"], expected_uploads)
                self.assertEqual(log["deleted"], case["deleted"])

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
            proc, env = self._run_capture(root)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            env["BASE_ASSET"] = f"{BASE_ASSET}\nrapira-v{BASE_VERSION}-php8.6-linux-x86_64.tar.gz"
            proc = subprocess.run(["bash", "-e", "-c", script("Capture the release and the base assets")], cwd=root, env=env, text=True, capture_output=True, check=False)
            self.assertEqual(proc.returncode, 1)
            self.assertIn("found 2", proc.stdout + proc.stderr)

    @unittest.skipUnless(shutil.which("jq"), "jq is not installed")
    def test_prune_handles_mixed_release_and_nightly_tarballs(self):
        versions = [
            ("0.8.1-nightly.def5678", "8.5", "2026-10-01T00:00:00Z"),
            ("0.12.0", "8.6", "2026-10-02T00:00:00Z"),
            *[(f"0.13.{i}", "8.6", f"2026-11-{i + 1:02d}T00:00:00Z") for i in range(10)],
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
                "rapira-v0.12.0-php8.6-linux-x86_64.tar.gz",
                "rapira-v0.12.0-SHA256SUMS.txt",
            ])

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
