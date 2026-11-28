"""The PGO pass: an instrumented build of the new build serves the rate stage of each suite target once.

https://doc.rust-lang.org/rustc/profile-guided-optimization.html
"""

import time
from pathlib import Path

from rig.bench import (
    BENCH_DIR,
    CELL_OVERHEAD_S,
    LEAD_S,
    LOAD_SLACK_S,
    PORT,
    SNAPSHOT_TIMEOUT_S,
    TTL_MARGIN_S,
    Boxes,
    box_cmd,
    counted_s,
    load_jobs,
    plan_run,
    probe_cmd,
)
from rig.merge import merge, parse_result
from rig.registry import Suite
from rig.rig import Rig, ensure_ttl
from rig.ssh import SshError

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
    ensure_ttl(rig.hosts, BUILD_S + len(suite.targets) * (stage.warmup_s + stage.duration_s + CELL_OVERHEAD_S) + TTL_MARGIN_S)
    clock_offset = _clock_offset(boxes, rig)
    print("==> pgo build")
    boxes.run(rig.server, box_cmd("pgo.sh", "build"), timeout=BUILD_S)
    for target in suite.targets:
        print(f"==> pgo {target.name}")
        tag = f"pgo-{target.name}"
        url = f"http://{rig.server.private_ip}:{PORT}{target.url}"
        boxes.run(rig.server, box_cmd("pgo.sh", "start", tag, target.server, server_vcpus, *target.start))
        try:
            probes = boxes.run_many([(loader, probe_cmd(target, url)) for loader in rig.loaders], timeout=SNAPSHOT_TIMEOUT_S)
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
            failed_errors = {key: count for key, count in merged.errors.items() if count > 0}
            if failed_errors:
                raise RuntimeError(f"pgo {target.name}: load errors {failed_errors}")
            if merged.successful_rps <= 0:
                raise RuntimeError(f"pgo {target.name}: no successful requests recorded")
        finally:
            boxes.run(rig.server, box_cmd("target.sh", "stop", tag, target.server))
    protos = ",".join(sorted({target.proto for target in suite.targets}))
    boxes.run(rig.server, box_cmd("pgo.sh", "merge", protos, *(target.name for target in suite.targets)))
    for name in FILES:
        boxes.copy_from(rig.server, f"{PGO_DIR}/{name}", out_dir / name)
