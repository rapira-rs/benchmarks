"""The cell sequence of one suite run: a rate pair and a cap pair of cells per target and round."""

import hashlib
import json
import shlex
import time
from dataclasses import asdict
from pathlib import Path
from typing import Protocol

from rig import ssh
from rig.flags import (
    cell_flags,
    cpu_pct,
    ena_delta,
    keepalive_flag,
    parse_snapshot,
    skew_flag,
    stage_flags,
    stage_void,
)
from rig.merge import merge, parse_calibration, parse_result
from rig.registry import PlannedCell, Stage, Suite, SuiteError, Target, plan_cells
from rig.rig import Rig, ensure_ttl
from rig.runfile import RunFile
from rig.ssh import Host, SshError
from rig.summary import CAP_STATUS_ERROR_RATIO, TRANSPORT_ERROR_KEYS

PORT = 8080
LEAD_S = 3
# A cell holds its rate when it achieves this share of it without an error.
HELD_TOLERANCE = 0.95
BOX = f"bash {ssh.RIG_DIR}/box"
BENCH_DIR = "/opt/bench"
# ssh slack over the lead time and the load time of one load call.
LOAD_SLACK_S = 60
SNAPSHOT_TIMEOUT_S = 30
# The start, the probes, the stop, and the drain of one cell, for the TTL estimate.
CELL_OVERHEAD_S = 20
TTL_MARGIN_S = 300
# Sleep until the wall clock time in argv[1].
WAIT_PY = "import sys, time; time.sleep(max(0.0, float(sys.argv[1]) - time.time()))"
FACTS_CMD = (
    "echo kernel=$(uname -r); "
    "echo instance_id=$(cat /sys/devices/virtual/dmi/id/board_asset_tag); "
    "t=$(curl -s -X PUT -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' http://169.254.169.254/latest/api/token); "
    "m=http://169.254.169.254/latest/meta-data/placement; "
    "echo az=$(curl -s -H \"X-aws-ec2-metadata-token: $t\" $m/availability-zone); "
    "echo placement_group=$(curl -s -H \"X-aws-ec2-metadata-token: $t\" $m/group-name); "
    "echo now=$(python3 -c 'import time; print(f\"{time.time():.3f}\")')"
)
# Provisioning writes the wrk2 commit and the h2load version to loader.json.
TOOLS_CMD = (
    "python3 -c 'import json, sys; d = json.load(open(sys.argv[1])); "
    "print(\"wrk2=\" + d[\"wrk2_commit\"]); print(\"h2load=\" + d[\"h2load_version\"])' "
    f"{BENCH_DIR}/loader.json"
)
# The measured fields of a cell. A cell that is not ok has null values here.
NUMBER_KEYS = ("rate", "achieved_rps", "successful_rps", "errors", "latency_us", "rss_kb", "pss_kb", "held", "cpu")


class Boxes(Protocol):
    def run(self, host: Host, cmd: str, *, timeout: float | None = None) -> str: ...
    def run_many(self, jobs: list[tuple[Host, str]], *, timeout: float | None = None) -> list[str | SshError]: ...
    def copy_from(self, host: Host, remote: str, local: Path) -> None: ...


class CellVoid(Exception):
    """The cell is excluded from every number. The message is the reason."""


def plan_run(rig: Rig, suite: Suite, *, server_vcpus: int, loader_threads: int) -> dict:
    """Check the suite against the rig and return the cells, the keys, the load shape, and the processes per stage kind."""
    loaders = len(rig.loaders)
    if any(target.proto == "http1" for target in suite.targets):
        http1 = suite.connections["http1"]
        # wrk2 divides the connections of a process over its threads and drops the remainder.
        if http1 % (loaders * loader_threads) != 0:
            raise SuiteError(f"connections {http1} is not a multiple of {loaders} loaders x {loader_threads} threads")
    cells = plan_cells(suite)
    return {
        "cells": cells,
        "keys": [cell.key for cell in cells],
        "conns_per_loader": {proto: count // loaders for proto, count in suite.connections.items()},
        "loader_threads": loader_threads,
        "processes": {"rate": server_vcpus, "cap": suite.stages["cap"].processes},
    }


def ttl_needed_s(suite: Suite, cells: list[PlannedCell]) -> int:
    """The seconds that the boxes must stay up for the cells."""
    per_cell = (suite.stages[cell.stage] for cell in cells)
    return sum(stage.warmup_s + stage.duration_s + CELL_OVERHEAD_S for stage in per_cell) + TTL_MARGIN_S


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def request_args(target: Target) -> list[str]:
    """METHOD, BODY_FILE, and HEADER arguments of probe.sh and load.sh. A relative file is under the staged rig."""
    body = target.body or "-"
    return [target.method, body, *(f"{name}: {value}" for name, value in target.headers)]


def box_cmd(script: str, *args: object) -> str:
    return " ".join([f"{BOX}/{script}", *(shlex.quote(str(arg)) for arg in args)])


def probe_cmd(target: Target, url: str) -> str:
    return box_cmd("probe.sh", url, target.expect, target.proto, *request_args(target))


def load_cmd(target: Target, url: str, epoch: float, rate: int, plan: dict, suite: Suite, stage: Stage) -> str:
    """One load.sh call of one loader: h2load for the grpc proto, wrk2 for http1."""
    conns = plan["conns_per_loader"][target.proto]
    if target.proto == "grpc":
        # h2load refuses fewer clients than threads:
        # https://github.com/nghttp2/nghttp2/blob/v1.70.0/src/h2load.cc#L3454
        return box_cmd(
            "load.sh", "h2load", f"{epoch:.3f}", rate, min(plan["loader_threads"], conns), conns, suite.grpc_streams,
            stage.warmup_s, stage.duration_s, url, target.body,
        )
    return box_cmd(
        "load.sh", "wrk2", f"{epoch:.3f}", rate, plan["loader_threads"], conns, stage.warmup_s, stage.duration_s, url,
        *request_args(target),
    )


def load_jobs(rig: Rig, target: Target, plan: dict, suite: Suite, stage: Stage, epoch: float) -> list[tuple[Host, str]]:
    """The load command of each loader for one stage of the target. Each loader sends its share of the stage rate."""
    url = f"http://{rig.server.private_ip}:{PORT}{target.url}"
    rate = stage.rates[target.name] // len(rig.loaders)
    return [(loader, load_cmd(target, url, epoch, rate, plan, suite, stage)) for loader in rig.loaders]


def counted_s(target: Target, stage: Stage) -> int:
    """The seconds that the requests count of the tool covers: wrk2 counts the whole run, h2load the measured window."""
    if target.proto == "grpc":
        return stage.duration_s
    return stage.warmup_s + stage.duration_s


def parse_facts(text: str) -> dict:
    facts = {}
    for line in text.splitlines():
        name, sep, value = line.partition("=")
        if sep:
            facts[name] = value
    return facts


def host_facts(boxes: Boxes, rig: Rig) -> dict[str, dict]:
    """Kernel, instance id, AZ, placement group, and on loaders the tool versions."""
    jobs = [(rig.server, FACTS_CMD)] + [(loader, f"{FACTS_CMD}; {TOOLS_CMD}") for loader in rig.loaders]
    facts = {}
    for (host, _), out in zip(jobs, boxes.run_many(jobs, timeout=SNAPSHOT_TIMEOUT_S)):
        if isinstance(out, SshError):
            raise out
        facts[host.name] = parse_facts(out)
    return facts


def server_versions(boxes: Boxes, server: Host) -> dict:
    """The version lines that provisioning recorded and the shared php.ini text."""
    versions = json.loads(boxes.run(server, f"cat {BENCH_DIR}/versions.json"))
    versions["php_ini"] = boxes.run(server, f"cat {BENCH_DIR}/php.ini")
    return versions


def app_hashes(root: Path) -> dict[str, str]:
    """SHA-256 of every staged file under apps/, the lock files and the expected bodies included."""
    return {
        name: hashlib.sha256((root / name).read_bytes()).hexdigest()
        for name in ssh.tree_files(root)
        if name.startswith("apps/")
    }


def suite_record(suite: Suite, path: Path) -> dict:
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return {
        "name": suite.name,
        "file_sha256": digest,
        "rounds": suite.rounds,
        "connections": dict(suite.connections),
        "stages": {kind: asdict(stage) for kind, stage in suite.stages.items()},
    }


def target_record(target: Target) -> dict:
    return {**asdict(target), "start": list(target.start), "headers": dict(target.headers)}


def at_time(at: float, cmd: str) -> str:
    """cmd after a wait until the wall clock time at."""
    return f"python3 -c {shlex.quote(WAIT_PY)} {at:.3f} && {cmd}"


def sample_jobs(rig: Rig, epoch: float, duration_s: int) -> list[tuple[str, Host, str]]:
    """Snapshot jobs of every box at the start of the measured window and 0.5 s after its end.

    The server snapshots count the connections on PORT.
    """
    jobs = []
    for mark, at in (("begin", epoch), ("end", epoch + duration_s + 0.5)):
        jobs.append((mark, rig.server, at_time(at, box_cmd("snapshot.sh", PORT))))
        jobs += [(mark, loader, at_time(at, box_cmd("snapshot.sh"))) for loader in rig.loaders]
    return jobs


def run_stage(
    boxes: Boxes, rig: Rig, suite: Suite, plan: dict, planned: PlannedCell, cell: dict, cell_dir: Path, *, clock_offset: float = 0.0,
) -> None:
    """Run the load of the cell stage from every loader, read RSS and PSS, and fill the numbers of the cell."""
    server = rig.server
    target = planned.target
    stage = suite.stages[planned.stage]
    rate = stage.rates[target.name]
    epoch = time.time() + clock_offset + LEAD_S
    loads = load_jobs(rig, target, plan, suite, stage, epoch)
    samples = sample_jobs(rig, epoch + stage.warmup_s, stage.duration_s)
    timeout = LEAD_S + stage.warmup_s + stage.duration_s + LOAD_SLACK_S
    results = boxes.run_many(loads + [(host, cmd) for _, host, cmd in samples], timeout=timeout)

    for loader, out in zip(rig.loaders, results):
        (cell_dir / f"load-{loader.name}.txt").write_text(str(out))
    taken = {}
    with (cell_dir / "snapshots.txt").open("w") as log:
        for (mark, host, _), out in zip(samples, results[len(loads):]):
            log.write(f"# {mark} {host.name}\n{out}\n")
            taken[mark, host.name] = out
    for out in taken.values():
        if isinstance(out, SshError):
            raise out
    try:
        before = {host.name: parse_snapshot(taken["begin", host.name]) for host in rig.hosts}
        after = {host.name: parse_snapshot(taken["end", host.name]) for host in rig.hosts}
    except (ValueError, IndexError) as exc:
        raise CellVoid(f"snapshot: {exc}") from exc

    records = {}
    calibration_ms = {}
    for loader, out in zip(rig.loaders, results):
        text = str(out) if isinstance(out, SshError) else out
        calibration_ms[loader.name] = parse_calibration(text)
        try:
            records[loader.name] = None if isinstance(out, SshError) else parse_result(out, loader.name)
        except ValueError as exc:
            raise CellVoid(f"{loader.name}: {exc}") from exc
    try:
        merged = merge(records, counted_s(target, stage))
    except ValueError as exc:
        raise CellVoid(str(exc)) from exc
    for key in TRANSPORT_ERROR_KEYS:
        if merged.errors[key] > 0:
            raise CellVoid(f"load errors: {key}={merged.errors[key]}")
    status_err = merged.errors["status"]
    total_requests = sum(record.requests for record in records.values())
    if status_err > 0:
        if planned.stage == "rate":
            raise CellVoid(f"status errors: {status_err}")
        if total_requests == 0 or status_err / total_requests > CAP_STATUS_ERROR_RATIO:
            raise CellVoid(f"status error rate: {status_err}/{total_requests}")
    loader_ena = {loader.name: ena_delta(before[loader.name], after[loader.name]) for loader in rig.loaders}
    throttled = stage_void(loader_ena)
    if throttled:
        raise CellVoid(throttled)

    try:
        mem_parts = boxes.run(server, box_cmd("target.sh", "mem", cell["key"], target.server), timeout=SNAPSHOT_TIMEOUT_S).split()
        rss_kb = int(mem_parts[0])
        pss_kb = int(mem_parts[1]) if len(mem_parts) > 1 else None
    except (ValueError, IndexError) as exc:
        raise CellVoid(f"mem: {exc}") from exc
    held = merged.successful_rps >= HELD_TOLERANCE * rate and not any(merged.errors.values())
    try:
        server_busy = cpu_pct(before[server.name], after[server.name])
        loader_busy = {loader.name: cpu_pct(before[loader.name], after[loader.name]) for loader in rig.loaders}
        keepalive = keepalive_flag(before[server.name], after[server.name], suite.connections[target.proto])
    except ValueError as exc:
        raise CellVoid(f"snapshot: {exc}") from exc
    flags = stage_flags(planned.stage, server_busy, loader_busy, held)
    if planned.stage == "cap" and status_err > 0:
        flags["status_errors"] = status_err
    # A slow wrk2 thread moves only the latency, and only the rate cells report the latency.
    if target.proto == "http1" and planned.stage == "rate":
        flags.update(skew_flag(calibration_ms))
    server_ena = ena_delta(before[server.name], after[server.name])
    if server_ena:
        flags["ena_throttled"] = server_ena
    flags.update(keepalive)
    cell.update({
        "rate": rate,
        "achieved_rps": merged.achieved_rps,
        "successful_rps": merged.successful_rps,
        "errors": dict(merged.errors),
        "latency_us": dict(merged.latency_us),
        "rss_kb": rss_kb,
        "pss_kb": pss_kb,
        "held": held,
        "cpu": {"server_busy": server_busy, "loader_busy": max(loader_busy.values())},
        "loaders": [
            {
                "loader": record.loader,
                "tool": record.tool,
                "late_ms": record.late_ms,
                "requests": record.requests,
                "bytes": record.bytes,
                "errors": dict(record.errors),
                "latency_us": dict(record.latency_us),
                "requests_per_sec": record.requests_per_sec,
                "calibration_ms": calibration_ms[name],
                "busy_cpu": loader_busy[name],
                "ena": loader_ena[name],
            }
            for name, record in records.items()
        ],
    })
    cell["flags"].update(flags)


def worker_probe(boxes: Boxes, rig: Rig, cell: dict, target: Target) -> tuple[list[int], int]:
    """The sorted worker pids and the log bytes of the target."""
    lines = boxes.run(rig.server, box_cmd("target.sh", "probe", cell["key"], target.server)).splitlines()
    try:
        return [int(pid) for pid in lines[0].split()], int(lines[1])
    except (ValueError, IndexError) as exc:
        raise CellVoid(f"worker probe: {exc}") from exc


def start_target(boxes: Boxes, rig: Rig, target: Target, cell: dict, cell_dir: Path, processes: int, binary_dir: str) -> None:
    """Start the target from the rapira binary in binary_dir and copy its rendered configs."""
    cmd = box_cmd("target.sh", "start", cell["key"], target.server, processes, binary_dir, *target.start)
    try:
        out = boxes.run(rig.server, cmd)
    except SshError as exc:
        (cell_dir / "start.txt").write_text(str(exc) + "\n")
        raise CellVoid(f"start failed: {str(exc).splitlines()[-1]}") from exc
    for line in out.splitlines():
        if line.startswith("config="):
            remote = line.removeprefix("config=")
            name = Path(remote).name
            suffix = name.removeprefix(cell["key"] + ".")
            boxes.copy_from(rig.server, remote, cell_dir / f"config.{suffix}")


def measure(
    boxes: Boxes, rig: Rig, suite: Suite, plan: dict, planned: PlannedCell, cell: dict, cell_dir: Path, binary_dir: str, *, clock_offset: float = 0.0,
) -> None:
    """Run the cell sequence of METHOD.md from the start of the target to the probe after the stage."""
    target = planned.target
    start_target(boxes, rig, target, cell, cell_dir, cell["processes"], binary_dir)
    pids_before, log_before = worker_probe(boxes, rig, cell, target)
    url = f"http://{rig.server.private_ip}:{PORT}{target.url}"
    results = boxes.run_many([(loader, probe_cmd(target, url)) for loader in rig.loaders], timeout=SNAPSHOT_TIMEOUT_S)
    for loader, out in zip(rig.loaders, results):
        if isinstance(out, SshError):
            raise CellVoid(f"probe mismatch on {loader.name}: {str(out).splitlines()[-1]}")
    run_stage(boxes, rig, suite, plan, planned, cell, cell_dir, clock_offset=clock_offset)
    try:
        boxes.run(rig.loaders[0], probe_cmd(target, url), timeout=SNAPSHOT_TIMEOUT_S)
    except SshError as exc:
        raise CellVoid("post-stage probe failed") from exc
    pids_after, log_after = worker_probe(boxes, rig, cell, target)
    cell["flags"].update(cell_flags(pids_before, pids_after, log_before, log_after))


def clear_numbers(cell: dict) -> None:
    cell.update(dict.fromkeys(NUMBER_KEYS))


def void(cell: dict, reason: str) -> None:
    """Exclude the cell from every number. The first reason wins."""
    if cell["status"] == "ok":
        cell["status"] = "void"
        cell["reason"] = reason
        clear_numbers(cell)
        cell["loaders"] = []
        cell["flags"] = {}


def stop_target(boxes: Boxes, rig: Rig, target: Target, cell: dict, cell_dir: Path) -> None:
    """Stop the target, keep its WARN and ERROR lines, and void the cell when there are any."""
    try:
        boxes.run(rig.server, box_cmd("target.sh", "stop", cell["key"], target.server))
        lines = boxes.run(rig.server, box_cmd("target.sh", "log", cell["key"], target.server))
    except SshError as exc:
        void(cell, f"stop failed: {str(exc).splitlines()[-1]}")
        return
    (cell_dir / "server.log").write_text(lines)
    count = len(lines.splitlines())
    if count:
        void(cell, f"server log: {count} warn or error lines")


def run_cell(
    boxes: Boxes, rig: Rig, suite: Suite, plan: dict, planned: PlannedCell, cell: dict, cell_dir: Path, binary_dir: str, *, clock_offset: float = 0.0,
) -> None:
    cell_dir.mkdir(parents=True)
    try:
        measure(boxes, rig, suite, plan, planned, cell, cell_dir, binary_dir, clock_offset=clock_offset)
    except CellVoid as exc:
        void(cell, str(exc))
    except SshError as exc:
        void(cell, f"ssh: {str(exc).splitlines()[0]}")
    finally:
        stop_target(boxes, rig, planned.target, cell, cell_dir)


def new_cell(planned: PlannedCell, processes: int) -> dict:
    cell = {
        "key": planned.key,
        "target": target_record(planned.target),
        "round": planned.round_no,
        "build": planned.build,
        "stage": planned.stage,
        "processes": processes,
        "status": "ok",
        "flags": {},
    }
    clear_numbers(cell)
    cell["loaders"] = []
    return cell


def run_suite(rig: Rig, suite: Suite, boxes: Boxes, out_dir: Path, *, suite_path: Path, run_id: str,
              builds: dict[str, dict], servers: dict, apps: dict, server_vcpus: int, loader_threads: int) -> Path:
    """Run every planned cell and write run.json. Returns the run.json path.

    builds["new"] is the record of the new build with the pull request, builds["base"] the record of the base build.
    A cell starts the rapira binary in the "dir" of the record of its build.
    """
    plan = plan_run(rig, suite, server_vcpus=server_vcpus, loader_threads=loader_threads)
    ensure_ttl(rig.hosts, ttl_needed_s(suite, plan["cells"]))
    run_dir = out_dir / run_id
    (run_dir / "raw").mkdir(parents=True)
    t0 = time.time()
    facts = host_facts(boxes, rig)
    t1 = time.time()
    server_facts = facts[rig.server.name]
    clock_offset = float(server_facts["now"]) - (t0 + t1) / 2 if "now" in server_facts else 0.0
    run_file = RunFile(
        run_id=run_id,
        suite=suite_record(suite, suite_path),
        rig={
            "server_type": rig.server_type,
            "loader_type": rig.loader_type,
            "loader_count": len(rig.loaders),
            "az": server_facts.get("az"),
            "ami": rig.ami_id,
            "kernel": server_facts.get("kernel"),
            "placement_group": server_facts.get("placement_group"),
            "server_instance_id": server_facts.get("instance_id"),
        },
        rapira=builds["new"],
        base=builds["base"],
        servers=servers,
        apps=apps,
        loaders=[
            {
                "name": loader.name,
                "instance_id": facts[loader.name].get("instance_id"),
                "private_ip": loader.private_ip,
                "kernel": facts[loader.name].get("kernel"),
                "wrk2": facts[loader.name].get("wrk2"),
                "h2load": facts[loader.name].get("h2load"),
            }
            for loader in rig.loaders
        ],
        plan=plan["keys"],
        smoke=suite.smoke,
        started=utc_now(),
    )
    path = run_dir / "run.json"
    run_file.finish(None)
    run_file.write(path)
    try:
        for planned in plan["cells"]:
            print(f"==> {planned.key}")
            cell_dir = run_dir / "raw" / planned.key
            binary_dir = builds[planned.build]["dir"]
            cell = new_cell(planned, plan["processes"][planned.stage])
            try:
                run_cell(boxes, rig, suite, plan, planned, cell, cell_dir, binary_dir, clock_offset=clock_offset)
                # Retry a skewed rate cell once so wrk2 calibration jitter rarely drops a p99 pair.
                if planned.stage == "rate" and cell["status"] == "ok" and "loader_skew" in cell["flags"]:
                    print(f"==> {planned.key} (retry after loader_skew)")
                    cell_dir.rename(run_dir / "raw" / f"{planned.key}-attempt1")
                    cell = new_cell(planned, plan["processes"][planned.stage])
                    cell["retried"] = True
                    run_cell(boxes, rig, suite, plan, planned, cell, cell_dir, binary_dir, clock_offset=clock_offset)
            except BaseException:
                if cell["status"] == "ok":
                    cell["status"] = "incomplete"
                    cell["reason"] = "interrupted"
                    clear_numbers(cell)
                raise
            finally:
                run_file.add_cell(cell)
                run_file.finish(None)
                run_file.write(path)
    finally:
        run_file.finish(utc_now())
        run_file.write(path)
    return path
