"""Run workflow scripts locally and evaluate their job conditions."""

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path, PurePosixPath

from box import helper
from rig import pgo as rig_pgo
from tests.helpers import ASSET, SHA, SUMS, VERSION, release
from tests.test_base import write_suites
from tests.test_pgo import make_index_entry

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/bench.yml"
CI_WORKFLOW = ROOT / ".github/workflows/ci.yml"
PAGES_WORKFLOW = ROOT / ".github/workflows/pages.yml"
WAIT_ACTION = ROOT / ".github/actions/wait-pages-artifact/action.yml"
CORE_DISPATCH = ROOT / "docs/core-dispatch.yml"

BASE_SHA = "def5678901234567890123456789012345678901"
BASE_VERSION = VERSION.replace("abc1234", "def5678")
BASE_ASSET = f"rapira-v{BASE_VERSION}-php8.5-linux-x86_64.tar.gz"
BASE_SUMS = SUMS.replace("abc1234", "def5678")

READY_CASES = [
    {"name": "suite and artifacts succeed with normal cleanup", "outcomes": {}, "status": "success", "ready": True, "publish": True},
    {"name": "failed destroy remains visible after successful fallback", "outcomes": {"down": "failure", "nuke": "success"}, "status": "failure", "ready": True, "publish": True},
    {"name": "failed suite blocks publish after fallback", "outcomes": {"suite": "failure", "down": "failure", "nuke": "success"}, "status": "failure", "ready": False, "publish": False},
    {"name": "skipped suite blocks publish", "outcomes": {"suite": "skipped"}, "status": "failure", "ready": False, "publish": False},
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
    {"name": "first zone has capacity", "retry": "0", "pgo_only": "false", "rc": 0, "zones": ["ZONE=europe-west4-a"]},
    {"name": "capacity retry keeps both captured directories", "retry": "1", "pgo_only": "false", "rc": 0, "zones": ["ZONE=europe-west4-a", "ZONE=europe-west4-b"]},
    {"name": "non-capacity failure stops without retrying zone b", "retry": "other", "pgo_only": "false", "rc": 1, "zones": ["ZONE=europe-west4-a"]},
    {"name": "pgo_only passes PGO_ONLY=1 without BASE", "retry": "0", "pgo_only": "true", "rc": 0, "zones": ["ZONE=europe-west4-a"]},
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
    elif any("repos/rapira-rs/rapira/commits/" in arg and not arg.endswith("/pulls") for arg in args):
        print(os.environ["BASE_SHA"])
    elif any("/releases/tags/" in arg for arg in args):
        if any(arg.endswith("/binaries") for arg in args):
            if os.environ.get("BASE_API_FAIL"):
                print(os.environ["BASE_API_FAIL"], file=sys.stderr)
                sys.exit(1)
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
        print(os.environ.get("PR_JSON", "null"))
    else:
        sys.exit("unexpected gh api: " + repr(args))
elif args[:2] == ["release", "download"]:
    dest = Path(args[args.index("-D") + 1])
    dest.mkdir(parents=True, exist_ok=True)
    src = Path(os.environ["BASE_RELEASE"]) if args[2] == "binaries" else Path(os.environ["RELEASE"])
    for index, arg in enumerate(args):
        if arg == "-p":
            shutil.copyfile(src / args[index + 1], dest / args[index + 1])
else:
    sys.exit("unexpected gh: " + repr(args))
'''

GH_CACHE = '''
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
if args[0] == "api" and args[1].endswith("/releases/tags/binaries"):
    print(os.environ.get("EXISTING_BINARIES_JSON", "[]"))
elif args[:2] == ["release", "upload"]:
    uploaded = [arg for arg in args if arg.startswith("binary/")]
    Path("uploaded.json").write_text(json.dumps({"clobber": "--clobber" in args, "files": uploaded}))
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

_YAML_CACHE: dict[Path, dict] = {}
_TOKEN_RE = re.compile(
    r"\s*(?:"
    r"(?P<op>&&|\|\||==|!=|!|\(|\))|"
    r"(?P<str>'[^']*')|"
    r"(?P<call>(?:always|cancelled|success)\(\))|"
    r"(?P<ident>[A-Za-z_][\w.]*)"
    r")"
)


def load_yaml(path: Path) -> dict:
    if path in _YAML_CACHE:
        return _YAML_CACHE[path]
    if importlib.util.find_spec("yaml") is not None:
        import yaml
        doc = yaml.safe_load(path.read_text())
    else:
        proc = subprocess.run(
            ["ruby", "-ryaml", "-rjson", "-e", "puts JSON.generate(YAML.safe_load(File.read(ARGV[0])))", str(path)],
            capture_output=True,
            text=True,
            check=True,
        )
        doc = json.loads(proc.stdout)
    _YAML_CACHE[path] = doc
    return doc


def job(name: str, workflow: Path = WORKFLOW) -> dict:
    return load_yaml(workflow)["jobs"][name]


def step(job_name: str, step_name: str, workflow: Path = WORKFLOW) -> dict:
    for item in job(job_name, workflow)["steps"]:
        if item.get("name") == step_name:
            return item
    raise KeyError(f"step {step_name!r} not found in job {job_name!r} of {workflow}")


def script(job_name: str, step_name: str, workflow: Path = WORKFLOW) -> str:
    return step(job_name, step_name, workflow)["run"]


def _tokenize_expr(raw: str) -> list[tuple[str, str]]:
    tokens = []
    pos = 0
    while pos < len(raw):
        if raw[pos].isspace():
            pos += 1
            continue
        match = _TOKEN_RE.match(raw, pos)
        if not match:
            raise ValueError(f"unexpected token in expression at {pos}: {raw[pos:]!r}")
        kind = match.lastgroup
        assert kind is not None
        tokens.append((kind, match.group(kind)))
        pos = match.end()
    return tokens


def expression(value: object, context: dict[str, object], status: str) -> object:
    if isinstance(value, bool):
        return value
    raw = str(value).strip()
    if raw.startswith("${{") and raw.endswith("}}"):
        raw = raw[3:-2].strip()
    if not raw:
        return False
    tokens = _tokenize_expr(raw)
    index = 0

    def peek() -> tuple[str, str] | None:
        return tokens[index] if index < len(tokens) else None

    def consume() -> tuple[str, str]:
        nonlocal index
        tok = tokens[index]
        index += 1
        return tok

    def parse_or() -> object:
        left = parse_and()
        while peek() == ("op", "||"):
            consume()
            right = parse_and()
            left = bool(left) or bool(right)
        return left

    def parse_and() -> object:
        left = parse_eq()
        while peek() == ("op", "&&"):
            consume()
            right = parse_eq()
            left = bool(left) and bool(right)
        return left

    def parse_eq() -> object:
        left = parse_unary()
        while peek() in (("op", "=="), ("op", "!=")):
            _, op = consume()
            right = parse_unary()
            left = (left == right) if op == "==" else (left != right)
        return left

    def parse_unary() -> object:
        if peek() == ("op", "!"):
            consume()
            return not bool(parse_unary())
        return parse_primary()

    def parse_primary() -> object:
        tok = consume()
        kind, text = tok
        if kind == "op" and text == "(":
            result = parse_or()
            if consume() != ("op", ")"):
                raise ValueError(f"missing closing parenthesis in {raw!r}")
            return result
        if kind == "str":
            return text[1:-1]
        if kind == "call":
            if text == "always()":
                return True
            if text == "cancelled()":
                return status == "cancelled"
            if text == "success()":
                return status == "success"
        if kind == "ident":
            if text == "true":
                return True
            if text == "false":
                return False
            if text not in context:
                raise KeyError(f"missing context key {text!r} for expression {raw!r}")
            return context[text]
        raise ValueError(f"unexpected token {tok!r} in {raw!r}")

    result = parse_or()
    if index != len(tokens):
        raise ValueError(f"trailing tokens in expression {raw!r}: {tokens[index:]!r}")
    return result


def parse_github_output(text: str) -> dict[str, str]:
    outputs: dict[str, str] = {}
    lines = text.splitlines(keepends=True)
    i = 0
    while i < len(lines):
        line = lines[i].rstrip("\r\n")
        if "<<" in line:
            key, delim = line.split("<<", 1)
            i += 1
            parts = []
            while i < len(lines) and lines[i].rstrip("\r\n") != delim:
                parts.append(lines[i])
                i += 1
            if i >= len(lines):
                raise AssertionError(f"unterminated heredoc for key {key!r}")
            outputs[key] = "".join(parts).rstrip("\r\n")
            i += 1
        elif "=" in line:
            key, val = line.split("=", 1)
            outputs[key] = val
            i += 1
        else:
            i += 1
    return outputs


def executable(path: Path, body: str) -> None:
    path.write_text(f"#!{sys.executable}\n" + body)
    path.chmod(0o755)


def make_release_assets(versions: list[tuple[str, str, str]]) -> str:
    assets = []
    for idx, (ver, php_minor, created) in enumerate(versions):
        assets.append({"name": f"rapira-v{ver}-php{php_minor}-linux-x86_64.tar.gz", "created_at": created, "id": idx * 2 + 1})
        assets.append({"name": f"rapira-v{ver}-SHA256SUMS.txt", "created_at": created, "id": idx * 2 + 2})
    return json.dumps({"assets": assets})


class WorkflowTest(unittest.TestCase):
    def test_timeout_budget_fits_job_timeout(self):
        self.assertGreaterEqual(
            job("bench")["timeout-minutes"],
            step("bench", "Create and provision the rig")["timeout-minutes"]
            + step("bench", "Run the ci suite")["timeout-minutes"]
            + step("bench", "Make the PGO profile")["timeout-minutes"]
            + 10,
        )
        self.assertGreaterEqual(
            job("pgo_arm64")["timeout-minutes"],
            step("pgo_arm64", "Build PHP 8.6 ZTS embed")["timeout-minutes"]
            + step("pgo_arm64", "Make the ARM64 PGO profile")["timeout-minutes"]
            + 10,
        )

    def test_all_workflows_harden_checkouts_and_avoid_run_interpolation(self):
        for workflow in (WORKFLOW, CI_WORKFLOW, PAGES_WORKFLOW, CORE_DISPATCH):
            doc = load_yaml(workflow)
            for job_name, job_doc in doc["jobs"].items():
                for step_doc in job_doc.get("steps", []):
                    uses = step_doc.get("uses", "")
                    if uses.startswith("actions/checkout@"):
                        self.assertIs(
                            step_doc.get("with", {}).get("persist-credentials"),
                            False,
                            f"{workflow.name}:{job_name} checkout must set persist-credentials: false",
                        )
                    if "run" in step_doc:
                        self.assertNotIn(
                            "${{",
                            step_doc["run"],
                            f"{workflow.name}:{job_name}:{step_doc.get('name')} must pass expressions via env",
                        )
        wait_doc = load_yaml(WAIT_ACTION)
        for step_doc in wait_doc["runs"]["steps"]:
            self.assertNotIn("${{", step_doc["run"])
        release_cond = job("dispatch-release", CORE_DISPATCH)["if"]
        nightly_cond = job("dispatch-nightly-pgo", CORE_DISPATCH)["if"]
        base_ctx = {
            "github.event.workflow_run.name": "Release",
            "github.event.workflow_run.conclusion": "success",
            "github.event.workflow_run.event": "push",
            "github.event.workflow_run.head_repository.full_name": "rapira-rs/rapira",
            "github.repository": "rapira-rs/rapira",
            "github.event.workflow_run.head_sha": SHA,
            "github.sha": SHA,
        }
        dispatch_cases = [
            ("release push succeeds", release_cond, base_ctx, True),
            ("release workflow_dispatch succeeds", release_cond, {**base_ctx, "github.event.workflow_run.event": "workflow_dispatch"}, True),
            ("release pull_request blocked", release_cond, {**base_ctx, "github.event.workflow_run.event": "pull_request"}, False),
            ("release fork blocked", release_cond, {**base_ctx, "github.event.workflow_run.head_repository.full_name": "attacker/rapira"}, False),
            ("release failure blocked", release_cond, {**base_ctx, "github.event.workflow_run.conclusion": "failure"}, False),
            ("nightly workflow_run succeeds", nightly_cond, {**base_ctx, "github.event.workflow_run.name": "Nightly", "github.event.workflow_run.event": "workflow_run"}, True),
            ("nightly workflow_dispatch succeeds", nightly_cond, {**base_ctx, "github.event.workflow_run.name": "Nightly", "github.event.workflow_run.event": "workflow_dispatch"}, True),
            ("nightly push blocked", nightly_cond, {**base_ctx, "github.event.workflow_run.name": "Nightly", "github.event.workflow_run.event": "push"}, False),
            ("nightly sha mismatch blocked", nightly_cond, {**base_ctx, "github.event.workflow_run.name": "Nightly", "github.event.workflow_run.event": "workflow_run", "github.event.workflow_run.head_sha": BASE_SHA}, False),
        ]
        for name, cond, ctx, expected in dispatch_cases:
            with self.subTest(name=name):
                self.assertEqual(expression(cond, ctx, "success"), expected)

    def test_publish_readiness(self):
        for case in READY_CASES:
            with self.subTest(name=case["name"]):
                outcomes = {"suite": "success", "run": "success", "raw": "success", "pgo": "success", "down": "success", "nuke": "skipped", **case["outcomes"]}
                for upload, name in {"run": "Upload the run file", "raw": "Upload the raw evidence"}.items():
                    if outcomes[upload] == "missing":
                        outcomes[upload] = "failure" if step("bench", name)["with"]["if-no-files-found"] == "error" else "success"
                steps = {"suite": "Run the ci suite", "run": "Upload the run file", "raw": "Upload the raw evidence", "pgo": "Make the PGO profile", "down": "Destroy the rig", "nuke": "Remove labeled leftovers"}
                context = {f"steps.{step('bench', steps[name])['id']}.outcome": outcome for name, outcome in outcomes.items()}
                ready = expression(job("bench")["outputs"]["ready"], context, case["status"])
                self.assertEqual(ready, case["ready"])
                context["needs.bench.outputs.ready"] = str(ready).lower()
                condition = job("publish")["if"]
                has_status = re.search(r"\b(?:always|cancelled|success|failure)\(\)", condition)
                publish = (bool(has_status) or case["status"] == "success") and expression(condition, context, case["status"])
                self.assertEqual(publish, case["publish"])

    def _gh_calls(self, root: Path) -> list[list[str]]:
        calls_path = root / "gh_calls.json"
        return json.loads(calls_path.read_text()) if calls_path.exists() else []

    def _run_resolve(
        self,
        root: Path,
        index_mode: str = "empty",
        pgo_only: str = "false",
        pr_json: str = "null",
        input_tag: str = "",
        asset: str = ASSET,
        sums: str = SUMS,
        commit_fail: str = "",
        release_api_fail: str = "",
        base_api_fail: str = "",
    ):
        release(root / "release", b"captured binary", asset=asset, sums=sums)
        base_rel = root / "base-release"
        release(base_rel, b"base binary", asset=BASE_ASSET, sums=BASE_SUMS)
        (root / "bin").mkdir(exist_ok=True)
        executable(root / "bin/gh", GH)
        write_suites(root / "suites", 'base = "def5678"\n')
        runner_tmp = root / "runner"
        runner_tmp.mkdir(exist_ok=True)
        env = dict(
            os.environ,
            PATH=f"{root / 'bin'}:{os.environ['PATH']}",
            PYTHONPATH=str(ROOT),
            SHA=SHA,
            BASE_SHA=BASE_SHA,
            ASSET=asset,
            BASE_ASSET=BASE_ASSET,
            RELEASE=str(root / "release"),
            BASE_RELEASE=str(base_rel),
            INDEX_MODE=index_mode,
            PR_JSON=pr_json,
            COMMIT_FAIL=commit_fail,
            RELEASE_API_FAIL=release_api_fail,
            BASE_API_FAIL=base_api_fail,
            GITHUB_REPOSITORY="example/benchmarks",
            INPUT_TAG=input_tag,
            INPUT_SHA="",
            INPUT_VERSION="",
            PGO_ONLY=pgo_only,
            GITHUB_OUTPUT=str(root / "outputs"),
            RUNNER_TEMP=str(runner_tmp),
        )
        return subprocess.run(
            ["bash", "-e", "-c", script("resolve", "Resolve the release and the base commits")],
            cwd=root,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        ), env

    @unittest.skipUnless(shutil.which("jq"), "jq is not installed")
    def test_resolve_captures_nightly_and_base_and_cache_skips_existing_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pr_json = json.dumps({"number": 42, "html_url": "https://github.com/rapira-rs/rapira/pull/42", "title": "fix: line one\nskip=true"})
            proc, env = self._run_resolve(root, pr_json=pr_json)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            outputs = parse_github_output((root / "outputs").read_text())
            self.assertEqual(outputs["base7"], "def5678")
            self.assertEqual(outputs["sha"], SHA)
            self.assertEqual(outputs["sha7"], SHA[:7])
            self.assertEqual(outputs["skip"], "false")
            self.assertEqual(outputs["pr_number"], "42")
            self.assertEqual(outputs["pr_title"], "fix: line one\nskip=true")
            binary = root / "runner/binary"
            base = root / "runner/base"
            self.assertEqual(
                json.loads((binary / "nightly.json").read_text()),
                {"sha": SHA, "version": VERSION, "asset": ASSET, "sums": SUMS, "ref": "nightly", "build": "nightly"},
            )
            self.assertEqual((binary / ASSET).read_bytes(), (root / "release" / ASSET).read_bytes())
            self.assertEqual(json.loads((base / "base.json").read_text()), {"sha": BASE_SHA, "version": BASE_VERSION, "asset": BASE_ASSET, "sums": BASE_SUMS})
            self.assertEqual((base / BASE_ASSET).read_bytes(), (root / "base-release" / BASE_ASSET).read_bytes())

            shutil.copytree(binary, root / "binary")
            executable(root / "bin/gh", GH_CACHE)
            cache_script = script("publish", "Cache the new binary")
            proc = subprocess.run(["bash", "-e", "-c", cache_script], cwd=root, env=env, text=True, capture_output=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            uploaded = json.loads((root / "uploaded.json").read_text())
            self.assertFalse(uploaded["clobber"])
            self.assertEqual(sorted(uploaded["files"]), sorted([f"binary/{ASSET}", f"binary/{SUMS}"]))

            env["EXISTING_BINARIES_JSON"] = json.dumps([ASSET])
            proc = subprocess.run(["bash", "-e", "-c", cache_script], cwd=root, env=env, text=True, capture_output=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            uploaded = json.loads((root / "uploaded.json").read_text())
            self.assertFalse(uploaded["clobber"])
            self.assertEqual(uploaded["files"], [f"binary/{SUMS}"])

    @unittest.skipUnless(shutil.which("jq"), "jq is not installed")
    def test_resolve_index_error_handling_and_pgo_only_skips_base(self):
        for case in INDEX_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                proc, _ = self._run_resolve(root, index_mode=case["index_mode"], pgo_only=case["pgo_only"])
                self.assertEqual(proc.returncode, case["returncode"], proc.stdout + proc.stderr)
                if case["skip"] is not None:
                    outputs = parse_github_output((root / "outputs").read_text())
                    self.assertEqual(outputs["skip"], case["skip"])
                    if case["pgo_only"] == "true":
                        self.assertNotIn("base7", outputs)
                        self.assertFalse((root / "runner/base").exists())

    @unittest.skipUnless(shutil.which("jq"), "jq is not installed")
    def test_resolve_fails_when_multiple_nightly_or_base_assets_match(self):
        for key, value in (
            ("ASSET", f"{ASSET}\nrapira-v{VERSION.replace('-nightly.', '.1-nightly.')}-php8.6-linux-x86_64.tar.gz"),
            ("BASE_ASSET", f"{BASE_ASSET}\nrapira-v{BASE_VERSION}-php8.6-linux-x86_64.tar.gz"),
        ):
            with self.subTest(key=key), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                proc, env = self._run_resolve(root)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                env[key] = value
                proc = subprocess.run(
                    ["bash", "-e", "-c", script("resolve", "Resolve the release and the base commits")],
                    cwd=root,
                    env=env,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 1)
                self.assertIn("found 2", proc.stdout + proc.stderr)

    @unittest.skipUnless(shutil.which("jq"), "jq is not installed")
    def test_resolve_release_tag_and_error_paths(self):
        for tag, ver in (("v0.13.0", "0.13.0"), ("v0.13.0-rc.1", "0.13.0-rc.1")):
            with self.subTest(tag=tag), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                rel_asset = f"rapira-v{ver}-php8.6-linux-x86_64.tar.gz"
                rel_sums = f"rapira-v{ver}-SHA256SUMS.txt"
                proc, _ = self._run_resolve(root, input_tag=tag, asset=rel_asset, sums=rel_sums)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                binary = root / "runner/binary"
                self.assertEqual(
                    json.loads((binary / "nightly.json").read_text()),
                    {"sha": SHA, "version": ver, "asset": rel_asset, "sums": rel_sums, "ref": tag, "build": "release"},
                )
                calls = self._gh_calls(root)
                self.assertIn(["api", f"repos/rapira-rs/rapira/commits/{tag}", "--jq", ".sha"], calls)
                self.assertIn(["api", f"repos/rapira-rs/rapira/releases/tags/{tag}", "--jq", ".assets[].name"], calls)
                self.assertIn(["release", "download", tag, "-R", "rapira-rs/rapira", "-D", str(binary), "-p", rel_asset, "-p", rel_sums], calls)

        for bad_tag in ("../bad", "v1..2", "v0.13.0\necho injected", "0.13.0", "v0.13", "v0.13.0-"):
            with self.subTest(bad_tag=bad_tag), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                proc, _ = self._run_resolve(root, input_tag=bad_tag)
                self.assertEqual(proc.returncode, 1)
                self.assertIn("invalid tag input", proc.stdout + proc.stderr)
                self.assertNotIn("echo injected", proc.stdout + proc.stderr)
                self.assertEqual(self._gh_calls(root), [])

        api_cases = [
            ("commit api error", {"commit_fail": "gh: Bad Gateway (HTTP 502)"}, "HTTP 502", None),
            ("release api error", {"release_api_fail": "gh: Gateway Timeout (HTTP 504)"}, "HTTP 504", "found 0"),
            ("binaries api error", {"base_api_fail": "gh: Service Unavailable (HTTP 503)"}, "HTTP 503", "found 0"),
        ]
        for name, kwargs, want, forbid in api_cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                proc, _ = self._run_resolve(root, input_tag="v0.13.0", asset="rapira-v0.13.0-php8.6-linux-x86_64.tar.gz", sums="rapira-v0.13.0-SHA256SUMS.txt", **kwargs)
                self.assertEqual(proc.returncode, 1)
                combined = proc.stdout + proc.stderr
                self.assertIn(want, combined)
                if forbid is not None:
                    self.assertNotIn(forbid, combined)

    def test_shared_resolve_wires_bench_and_pgo_arm64(self):
        resolve_outputs = job("resolve")["outputs"]
        for key in ("skip", "sha", "sha7", "base7", "pr_number", "pr_url", "pr_title"):
            self.assertEqual(resolve_outputs[key], f"${{{{ steps.resolve.outputs.{key} }}}}")
        self.assertEqual(step("resolve", "Resolve the release and the base commits")["env"]["INPUT_TAG"], "${{ inputs.tag }}")
        self.assertEqual(job("bench")["needs"], "resolve")
        self.assertEqual(job("pgo_arm64")["needs"], "resolve")
        self.assertEqual(job("bench")["if"], "needs.resolve.outputs.skip == 'false'")
        self.assertEqual(job("pgo_arm64")["if"], "needs.resolve.outputs.skip == 'false'")
        self.assertEqual(job("pgo_arm64")["runs-on"], "ubuntu-26.04-arm")
        self.assertEqual(job("pgo_arm64")["permissions"]["contents"], "read")
        self.assertEqual(step("pgo_arm64", "Make the ARM64 PGO profile")["env"]["SHA"], "${{ needs.resolve.outputs.sha }}")
        self.assertFalse(expression(job("bench")["if"], {"needs.resolve.outputs.skip": "true"}, "success"))
        self.assertFalse(expression(job("pgo_arm64")["if"], {"needs.resolve.outputs.skip": "true"}, "success"))
        self.assertFalse(expression(job("publish")["if"], {"needs.bench.outputs.ready": ""}, "success"))
        self.assertFalse(expression(job("publish_pgo")["if"], {"needs.bench.outputs.pgo_ready": "", "needs.pgo_arm64.outputs.pgo_ready": ""}, "success"))

    def test_pgo_publish_readiness_and_pgo_only_step_guards(self):
        for name in ("Download the base binary", "Run the ci suite", "Upload the run file", "Upload the raw evidence"):
            cond = step("bench", name)["if"]
            self.assertFalse(expression(cond, {"inputs.pgo_only": True}, "success"), name)
            self.assertTrue(expression(cond, {"inputs.pgo_only": False}, "success"), name)
        for case in PGO_READY_CASES:
            with self.subTest(name=case["name"]):
                outcomes = {"pgo": "success", "pgo_upload": "success", "down": "success", "nuke": "skipped", **case["outcomes"]}
                steps = {
                    "pgo": "Make the PGO profile",
                    "pgo_upload": "Upload the PGO profile",
                    "down": "Destroy the rig",
                    "nuke": "Remove labeled leftovers",
                }
                context = {f"steps.{step('bench', steps[name])['id']}.outcome": outcome for name, outcome in outcomes.items()}
                pgo_ready = expression(job("bench")["outputs"]["pgo_ready"], context, case["status"])
                self.assertEqual(pgo_ready, case["pgo_ready"])
                arm64_ctx = {
                    "steps.pgo.outcome": "success" if case["arm64_ready"] else "failure",
                    "steps.pgo_upload.outcome": "success" if case["arm64_ready"] else "skipped",
                }
                arm64_ready = expression(job("pgo_arm64")["outputs"]["pgo_ready"], arm64_ctx, case["status"])
                self.assertEqual(arm64_ready, case["arm64_ready"])
                context["needs.bench.outputs.pgo_ready"] = str(pgo_ready).lower()
                context["needs.pgo_arm64.outputs.pgo_ready"] = str(arm64_ready).lower()
                condition = job("publish_pgo")["if"]
                has_status = re.search(r"\b(?:always|cancelled|success|failure)\(\)", condition)
                publish_pgo = (bool(has_status) or case["status"] == "success") and expression(condition, context, case["status"])
                self.assertEqual(publish_pgo, case["publish_pgo"])

    @unittest.skipUnless(shutil.which("jq"), "jq is not installed")
    def test_publish_pgo_release_step(self):
        publish_pgo_job = job("publish_pgo")
        self.assertEqual(publish_pgo_job["permissions"], {"contents": "write"})
        publish_script = script("publish_pgo", "Publish the PGO profile")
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
                runner_tmp = root / "runner"
                runner_tmp.mkdir()
                env = dict(
                    os.environ,
                    PATH=f"{root / 'bin'}:{os.environ['PATH']}",
                    PYTHONPATH=str(ROOT),
                    GITHUB_REPOSITORY="example/benchmarks",
                    RUNNER_TEMP=str(runner_tmp),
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
                (root / "runner").mkdir()
                executable(root / "make", MAKE)
                env = dict(
                    os.environ,
                    PATH=f"{root}:{os.environ['PATH']}",
                    RETRY=case["retry"],
                    SHA7="abc1234",
                    BASE7="def5678",
                    PGO_ONLY=case["pgo_only"],
                    IMAGE="fedora-cloud/fedora-cloud-44-test",
                    TTL="120",
                    RUNNER_TEMP=str(root / "runner"),
                )
                proc = subprocess.run(
                    ["bash", "-e", "-c", script("bench", "Create and provision the rig")],
                    cwd=root,
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, case["rc"], proc.stdout + proc.stderr)
                calls = json.loads((root / "make.json").read_text())
                ups = [args for args in calls if args[0] == "up"]
                self.assertEqual(len(ups), len(case["zones"]))
                for args, zone in zip(ups, case["zones"]):
                    self.assertIn(f"NIGHTLY_DIR={root / 'runner/binary'}", args)
                    if case["pgo_only"] == "true":
                        self.assertIn("PGO_ONLY=1", args)
                        self.assertFalse(any(arg.startswith("BASE=") for arg in args))
                    else:
                        self.assertIn(f"BASE_DIR={root / 'runner/base'}", args)
                        self.assertIn("BASE=def5678", args)
                    self.assertIn(zone, args)
                    self.assertIn("IMAGE=fedora-cloud/fedora-cloud-44-test", args)
                    self.assertIn("TTL=120", args)

    @unittest.skipUnless(shutil.which("jq"), "jq is not installed")
    def test_publish_copies_all_board_assets_and_uses_scoped_git_auth(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bin").mkdir()
            executable(root / "bin/git", "import json, sys; Path = __import__('pathlib').Path; Path('../git-calls.jsonl').open('a').write(json.dumps(sys.argv[1:]) + '\\n')\n")
            (root / "board").symlink_to(ROOT / "board")
            (root / "run/test").mkdir(parents=True)
            base_fixture = json.loads((ROOT / "tests/fixtures/board_runs.json").read_text())[0]
            fixture = {
                **base_fixture,
                "suite": {**base_fixture["suite"], "name": "ci"},
                "rapira": {**base_fixture["rapira"], "version": "0.8.1-nightly.ccccccc"},
                "base": {**base_fixture["base"], "version": "0.8.1-nightly.eeeeeee"},
                "status": "complete",
            }
            (root / "run/test/run.json").write_text(json.dumps(fixture))
            (root / "pages/data").mkdir(parents=True)
            (root / "pages/data/keep.json").write_text("{}")
            (root / "pages/fonts").mkdir(parents=True)
            (root / "pages/fonts/old.woff2").write_bytes(b"stale")
            env = dict(os.environ, PATH=f"{root / 'bin'}:{os.environ['PATH']}", PYTHONPATH=str(ROOT), GH_TOKEN="tok-test")
            proc = subprocess.run(
                ["bash", "-e", "-c", script("publish", "Publish the run to gh-pages")],
                cwd=root,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            for rel in ("index.html", "theme.js", "themes.css", "rapira-fav.svg", "fonts/ibm-plex-sans-latin.woff2", "data/keep.json", "data/index.json", "data/board.json", ".nojekyll"):
                self.assertTrue((root / "pages" / rel).is_file(), rel)
            self.assertFalse((root / "pages/fonts/old.woff2").exists())
            self.assertFalse((root / "pages/VENDOR.md").exists())
            git_calls = [json.loads(line) for line in (root / "git-calls.jsonl").read_text().splitlines()]
            self.assertTrue(any(call[0] == "-c" and "extraheader=" in call[1] and call[-1] == "push" for call in git_calls))

    @unittest.skipUnless(shutil.which("jq"), "jq is not installed")
    def test_prune_keeps_newest_ten_and_baseline_using_real_jq(self):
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
            proc = subprocess.run(
                ["bash", "-e", "-c", script("publish", "Prune the binaries release")],
                cwd=root,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            deleted = json.loads((root / "deleted.json").read_text())
            self.assertEqual(deleted, [
                "rapira-v0.9.2-nightly.0000000-php8.5-linux-x86_64.tar.gz",
                "rapira-v0.9.0-nightly.0123abc-php8.5-linux-x86_64.tar.gz",
                "rapira-v0.9.0-nightly.0123abc-SHA256SUMS.txt",
            ])

    @unittest.skipUnless(shutil.which("jq"), "jq is not installed")
    def test_wait_pages_artifact_action_and_workflow_wiring(self):
        action_prefixes = {".", ".github", ".github/actions", ".github/actions/wait-pages-artifact"}

        def is_root_path(step_with: dict) -> bool:
            raw = str(step_with.get("path") or "").strip()
            return not raw or PurePosixPath(raw) == PurePosixPath(".")

        def covers_wait_action(step_with: dict) -> bool:
            sparse = step_with.get("sparse-checkout")
            if not sparse:
                return True
            entries = {line.strip().strip("/") or "." for line in str(sparse).splitlines() if line.strip()}
            return bool(entries & action_prefixes)

        for workflow, job_name in ((WORKFLOW, "publish"), (PAGES_WORKFLOW, "deploy")):
            with self.subTest(workflow=workflow.name):
                j = job(job_name, workflow)
                self.assertEqual(j["permissions"]["actions"], "read")
                names = [s.get("name") for s in j["steps"]]
                upload_pos = names.index("Upload the Pages site")
                wait_pos = names.index("Wait for the Pages artifact")
                deploy_pos = names.index("Deploy the Pages site")
                self.assertLess(upload_pos, wait_pos)
                self.assertLess(wait_pos, deploy_pos)
                root_checkouts = [
                    s.get("with") or {}
                    for s in j["steps"][:wait_pos]
                    if s.get("uses", "").startswith("actions/checkout@")
                    and is_root_path(s.get("with") or {})
                ]
                self.assertTrue(root_checkouts, f"{workflow.name}:{job_name} must check out repo root before wait-pages-artifact")
                last_root = root_checkouts[-1]
                self.assertFalse(last_root.get("ref"), f"{workflow.name}:{job_name} last root checkout must not override ref")
                self.assertFalse(last_root.get("repository"), f"{workflow.name}:{job_name} last root checkout must not override repository")
                self.assertTrue(covers_wait_action(last_root), f"{workflow.name}:{job_name} last root checkout must cover wait-pages-artifact")
                self.assertEqual(j["steps"][upload_pos]["with"]["name"], "github-pages-${{ github.run_attempt }}")
                self.assertEqual(j["steps"][wait_pos]["uses"], "./.github/actions/wait-pages-artifact")
                self.assertEqual(j["steps"][wait_pos]["with"]["artifact-name"], "github-pages-${{ github.run_attempt }}")
                self.assertEqual(j["steps"][deploy_pos]["with"]["artifact_name"], "github-pages-${{ github.run_attempt }}")

        wait_script = load_yaml(WAIT_ACTION)["runs"]["steps"][0]["run"]
        for case in ARTIFACT_WAIT_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "bin").mkdir()
                (root / "runner").mkdir()
                executable(root / "bin/gh", GH_ARTIFACTS)
                executable(root / "bin/sleep", "import sys; sys.exit(0)\n")
                env = dict(
                    os.environ,
                    PATH=f"{root / 'bin'}:{os.environ['PATH']}",
                    RUNNER_TEMP=str(root / "runner"),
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
    def test_core_dispatch_workflow(self):
        doc = load_yaml(CORE_DISPATCH)
        self.assertEqual(doc["permissions"], {})
        self.assertEqual(job("dispatch-release", CORE_DISPATCH)["permissions"], {"contents": "read"})
        self.assertEqual(job("dispatch-nightly-pgo", CORE_DISPATCH)["permissions"], {"actions": "read", "contents": "read"})
        bench_doc = load_yaml(WORKFLOW)
        bench_on = bench_doc.get("on") or bench_doc[True]
        declared_inputs = set(bench_on["workflow_dispatch"]["inputs"].keys())

        if shutil.which("shellcheck"):
            for job_name, job_doc in doc["jobs"].items():
                for idx, step_doc in enumerate(job_doc["steps"]):
                    if "run" not in step_doc:
                        continue
                    with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as tf:
                        tf.write("#!/usr/bin/env bash\n")
                        tf.write(step_doc["run"])
                        tf_path = Path(tf.name)
                    try:
                        proc = subprocess.run(["shellcheck", "-s", "bash", str(tf_path)], text=True, capture_output=True, check=False)
                        self.assertEqual(proc.returncode, 0, f"{job_name}[{idx}]:\n{proc.stdout}{proc.stderr}")
                    finally:
                        tf_path.unlink(missing_ok=True)

        for job_doc in doc["jobs"].values():
            for step_doc in job_doc["steps"]:
                run_text = step_doc.get("run", "")
                for line in run_text.splitlines():
                    if "gh workflow run bench.yml" in line:
                        keys = re.findall(r"-f\s+([A-Za-z_]\w*)=", line)
                        self.assertTrue(keys, line)
                        self.assertLessEqual(set(keys), declared_inputs, line)

        fake_gh = """
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
if "--slurp" in args and ("--jq" in args or "-q" in args):
    sys.stderr.write("the --slurp option is not supported with --jq or --template\\n")
    sys.exit(1)
if args[0] == "api" and ".release-please-manifest.json" in " ".join(args):
    print('{"." : "0.13.0"}')
elif args[0] == "api" and "/commits/v0.13.0" in " ".join(args):
    if os.environ.get("FAKE_TAG_ERR"):
        sys.stderr.write(os.environ["FAKE_TAG_ERR"] + "\\n")
        sys.exit(1)
    print(os.environ.get("TAG_SHA", os.environ["SHA"]))
elif args[0] == "api" and "/actions/runs/42/jobs" in " ".join(args):
    assert args[:3] == ["api", "--paginate", "--slurp"], repr(args)
    if os.environ.get("JOBS_FAIL") == "1":
        sys.stderr.write("gh: Bad Gateway (HTTP 502)\\n")
        sys.exit(1)
    sys.stdout.write(os.environ["JOBS_JSON"])
elif args[0] == "api" and "/commits/nightly" in " ".join(args):
    if os.environ.get("FAKE_NIGHTLY_ERR"):
        sys.stderr.write(os.environ["FAKE_NIGHTLY_ERR"] + "\\n")
        sys.exit(1)
    print(os.environ.get("NIGHTLY_SHA", os.environ["SHA"]))
elif args[:2] == ["workflow", "run"]:
    Path("dispatched.json").write_text(json.dumps(args))
else:
    sys.exit("unexpected gh: " + repr(args))
"""
        fake_curl = """
import os, sys
from pathlib import Path
Path("curl_called").write_text("1")
out = Path(sys.argv[sys.argv.index("-o") + 1])
out.write_text(os.environ.get("RELEASE_BODY", "{}"))
print(os.environ.get("RELEASE_HTTP", "200"))
"""
        rel_script = job("dispatch-release", CORE_DISPATCH)["steps"][0]["run"]
        published_release = '{"draft": false, "assets": [{"name": "rapira-v0.13.0-php8.6-linux-x86_64.tar.gz"}]}'
        rel_cases = [
            ("tag 404 skip", "gh: Not Found (HTTP 404)", "aaa1111", "200", published_release, 0, False, False, "does not exist yet"),
            ("tag 422 skip", "gh: No commit found for SHA: v0.13.0 (HTTP 422)", "aaa1111", "200", published_release, 0, False, False, "does not exist yet"),
            ("tag 503 fail", "gh: Service Unavailable (HTTP 503)", "aaa1111", "200", published_release, 1, False, False, "HTTP 503"),
            ("tag sha mismatch skip", "", "bbb2222", "200", published_release, 0, False, False, "points to 'bbb2222'"),
            ("release 404 skip", "", "aaa1111", "404", published_release, 0, False, True, "no published release exists"),
            ("release 504 fail", "", "aaa1111", "504", published_release, 1, False, True, "HTTP 504"),
            ("draft true skip", "", "aaa1111", "200", '{"draft": true, "assets": [{"name": "rapira-v0.13.0-php8.6-linux-x86_64.tar.gz"}]}', 0, False, True, "still a draft"),
            ("missing asset fail", "", "aaa1111", "200", '{"draft": false, "assets": [{"name": "other"}]}', 1, False, True, "is missing rapira-v0.13.0-php8.6-linux-x86_64.tar.gz"),
            ("published release dispatch", "", "aaa1111", "200", published_release, 0, True, True, None),
        ]
        for name, tag_err, tag_sha, http_code, body, want_rc, want_dispatch, want_curl, want_msg in rel_cases:
            with self.subTest(release_case=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "bin").mkdir()
                executable(root / "bin/gh", fake_gh)
                executable(root / "bin/curl", fake_curl)
                env = dict(
                    os.environ,
                    PATH=f"{root / 'bin'}:{os.environ['PATH']}",
                    GH_TOKEN="tok",
                    REPO_TOKEN="tok",
                    GITHUB_REPOSITORY="rapira-rs/rapira",
                    SHA="aaa1111",
                    FAKE_TAG_ERR=tag_err,
                    TAG_SHA=tag_sha,
                    RUNNER_TEMP=str(root),
                    RELEASE_HTTP=http_code,
                    RELEASE_BODY=body,
                )
                proc = subprocess.run(["bash", "-c", rel_script], cwd=root, env=env, text=True, capture_output=True, check=False)
                self.assertEqual(proc.returncode, want_rc, proc.stdout + proc.stderr)
                self.assertEqual((root / "curl_called").exists(), want_curl)
                self.assertEqual((root / "dispatched.json").exists(), want_dispatch)
                if want_msg is not None:
                    self.assertIn(want_msg, proc.stdout + proc.stderr)
                if want_dispatch:
                    self.assertEqual(
                        json.loads((root / "dispatched.json").read_text()),
                        ["workflow", "run", "bench.yml", "-R", "rapira-rs/benchmarks", "-f", "tag=v0.13.0", "-f", "sha=aaa1111", "-f", "version=0.13.0"],
                    )

        preflight_script = job("dispatch-nightly-pgo", CORE_DISPATCH)["steps"][0]["run"]
        preflight_cases = [
            ("guard skipped", '[{"jobs":[{"name":"guard","conclusion":"skipped"}]}]', "0", "", "aaa1111", 0, "run=false", None),
            ("guard missing", '[{"jobs":[{"name":"other","conclusion":"success"}]}]', "0", "", "aaa1111", 0, "run=false", None),
            ("jobs api fail", "[]", "1", "", "aaa1111", 1, None, "HTTP 502"),
            ("nightly 404 skip", '[{"jobs":[{"name":"guard","conclusion":"success"}]}]', "0", "gh: Not Found (HTTP 404)", "aaa1111", 0, "run=false", None),
            ("nightly 422 skip", '[{"jobs":[{"name":"guard","conclusion":"success"}]}]', "0", "gh: No commit found for SHA: nightly (HTTP 422)", "aaa1111", 0, "run=false", None),
            ("nightly 503 fail", '[{"jobs":[{"name":"guard","conclusion":"success"}]}]', "0", "gh: Service Unavailable (HTTP 503)", "aaa1111", 1, None, "HTTP 503"),
            ("nightly sha mismatch", '[{"jobs":[{"name":"guard","conclusion":"success"}]}]', "0", "", "bbb2222", 0, "run=false", None),
            ("guard on page 2 match", '[{"jobs":[]},{"jobs":[{"name":"guard","conclusion":"success"}]}]', "0", "", "aaa1111", 0, "run=true", None),
        ]
        for name, jobs_json, jobs_fail, nightly_err, nightly_sha, want_rc, want_out, want_stderr in preflight_cases:
            with self.subTest(preflight_case=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "bin").mkdir()
                executable(root / "bin/gh", fake_gh)
                out_file = root / "outputs"
                env = dict(
                    os.environ,
                    PATH=f"{root / 'bin'}:{os.environ['PATH']}",
                    REPO_TOKEN="tok",
                    RUN_ID="42",
                    SHA="aaa1111",
                    GITHUB_REPOSITORY="rapira-rs/rapira",
                    GITHUB_OUTPUT=str(out_file),
                    RUNNER_TEMP=str(root),
                    JOBS_JSON=jobs_json,
                    JOBS_FAIL=jobs_fail,
                    FAKE_NIGHTLY_ERR=nightly_err,
                    NIGHTLY_SHA=nightly_sha,
                )
                proc = subprocess.run(["bash", "-c", preflight_script], cwd=root, env=env, text=True, capture_output=True, check=False)
                self.assertEqual(proc.returncode, want_rc, proc.stdout + proc.stderr)
                if want_out is not None:
                    self.assertEqual(out_file.read_text().strip(), want_out)
                if want_stderr is not None:
                    self.assertIn(want_stderr, proc.stdout + proc.stderr)

        dispatch_script = job("dispatch-nightly-pgo", CORE_DISPATCH)["steps"][3]["run"]
        for name, fake_rc, want_rc, want_dispatch in (
            ("profiles exist", 0, 0, False),
            ("profiles missing", 10, 0, True),
            ("index error", 1, 1, False),
        ):
            with self.subTest(nightly_dispatch=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "bin").mkdir()
                (root / ".github").mkdir()
                (root / ".github/fetch-pgo.py").write_text(f"import sys; sys.exit({fake_rc})\n")
                executable(root / "bin/gh", fake_gh)
                env = dict(
                    os.environ,
                    PATH=f"{root / 'bin'}:{os.environ['PATH']}",
                    GH_TOKEN="tok",
                    REPO_TOKEN="tok",
                    GITHUB_REPOSITORY="rapira-rs/rapira",
                    SHA="aaa1111",
                )
                proc = subprocess.run(["bash", "-c", dispatch_script], cwd=root, env=env, text=True, capture_output=True, check=False)
                self.assertEqual(proc.returncode, want_rc, proc.stdout + proc.stderr)
                self.assertEqual((root / "dispatched.json").exists(), want_dispatch)
                if want_dispatch:
                    self.assertEqual(
                        json.loads((root / "dispatched.json").read_text()),
                        ["workflow", "run", "bench.yml", "-R", "rapira-rs/benchmarks", "-f", "sha=aaa1111", "-f", "version=0.13.0-nightly.aaa1111", "-f", "pgo_only=true"],
                    )


if __name__ == "__main__":
    unittest.main()
