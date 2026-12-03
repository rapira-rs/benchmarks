"""The PGO pass: an instrumented build of the new build serves the rate stage of each suite target once.

https://doc.rust-lang.org/rustc/profile-guided-optimization.html
"""

import shlex
import time
from pathlib import Path

from rig.bench import (
    BENCH_DIR,
    LEAD_S,
    LOAD_SLACK_S,
    PORT,
    SNAPSHOT_TIMEOUT_S,
    Boxes,
    box_cmd,
    counted_s,
    load_jobs,
    plan_run,
    probe_cmd,
)
from rig.merge import merge, parse_result
from rig.registry import Suite
from rig.rig import Rig
from rig.ssh import SshError
from rig.summary import CAP_STATUS_ERROR_RATIO, TRANSPORT_ERROR_KEYS

PGO_DIR = f"{BENCH_DIR}/pgo"
# The ssh timeout of the instrumented build, the package and toolchain installs included.
BUILD_S = 900
FILES = ("merged.profdata", "pgo.json")
CLOCK_CMD = "python3 -c 'import time; print(f\"{time.time():.3f}\")'"


def _clock_offset(boxes: Boxes, rig: Rig) -> float:
    t0 = time.time()
    server_now = float(boxes.run(rig.server, CLOCK_CMD, timeout=SNAPSHOT_TIMEOUT_S).strip())
    t1 = time.time()
    return server_now - (t0 + t1) / 2


def run_pgo(rig: Rig, suite: Suite, boxes: Boxes, out_dir: Path, *, server_vcpus: int, loader_threads: int) -> None:
    """Build the instrumented rapira, probe and load each target, merge the counters, and copy FILES to out_dir."""
    plan = plan_run(rig, suite, server_vcpus=server_vcpus, loader_threads=loader_threads)
    stage = suite.stages["rate"]
    clock_offset = _clock_offset(boxes, rig)
    print("==> pgo build")
    boxes.run(rig.server, box_cmd("pgo.sh", "build"), timeout=BUILD_S)
    for target in suite.targets:
        print(f"==> pgo {target.name}")
        tag = f"pgo-{target.name}"
        base_url = f"http://{rig.server.private_ip}:{PORT}"
        procs = stage.workers_for(target.name, server_vcpus)
        start_cmd = box_cmd("pgo.sh", "start", tag, procs, *target.start)
        if rig.db is not None:
            start_cmd = f"DB_HOST={shlex.quote(rig.db.private_ip)} {start_cmd}"
        boxes.run(rig.server, start_cmd)
        try:
            probes = boxes.run_many([(loader, probe_cmd(target, base_url)) for loader in rig.loaders], timeout=SNAPSHOT_TIMEOUT_S)
            for loader, out in zip(rig.loaders, probes):
                if isinstance(out, SshError):
                    raise SshError(f"pgo {target.name}: probe mismatch on {loader.name}: {str(out).splitlines()[-1]}") from out
            loads = load_jobs(rig, target, plan, suite, stage, time.time() + clock_offset + LEAD_S)
            results = boxes.run_many(loads, timeout=LEAD_S + stage.warmup_s + stage.duration_s + LOAD_SLACK_S)
            records = {}
            for loader, out in zip(rig.loaders, results):
                if isinstance(out, SshError):
                    raise out
                records[loader.name] = parse_result(out, loader.name)
            merged = merge(records, counted_s(target, stage))
            transport_errors = {key: merged.errors[key] for key in TRANSPORT_ERROR_KEYS if merged.errors[key] > 0}
            if transport_errors:
                raise RuntimeError(f"pgo {target.name}: load errors {transport_errors}")
            status_err = merged.errors["status"]
            total_requests = sum(record.requests for record in records.values())
            # Allow the cap status-error ratio so cancelled h2load streams at window end do not abort PGO.
            if status_err > 0:
                if total_requests == 0 or status_err / total_requests > CAP_STATUS_ERROR_RATIO:
                    raise RuntimeError(f"pgo {target.name}: status error rate {status_err}/{total_requests}")
                print(f"==> pgo {target.name}: {status_err}/{total_requests} status errors")
            if merged.successful_rps <= 0:
                raise RuntimeError(f"pgo {target.name}: no successful requests recorded")
        finally:
            boxes.run(rig.server, box_cmd("target.sh", "stop", tag))
    protos = ",".join(sorted({target.proto for target in suite.targets}))
    boxes.run(rig.server, box_cmd("pgo.sh", "merge", protos, *(target.name for target in suite.targets)))
    for name in FILES:
        boxes.copy_from(rig.server, f"{PGO_DIR}/{name}", out_dir / name)
