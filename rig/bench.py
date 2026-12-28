"""The cell sequence of one suite run: a rate pair and a cap pair of cells per target and round."""

import hashlib
import json
import shlex
import time
from dataclasses import asdict
from pathlib import Path
from typing import Protocol

from rig.flags import (
    cell_flags,
    cpu_pct,
    keepalive_flag,
    nic_delta,
    parse_snapshot,
    skew_flag,
    split_window_snapshot,
    stage_flags,
    stage_void,
)
from rig.merge import merge, parse_calibration, parse_result
from rig.registry import (
    PlannedCell,
    Stage,
    Suite,
    SuiteError,
    Target,
    plan_cells,
    suite_has_db,
)
from rig.rig import Rig
from rig.runfile import RunFile
from rig.ssh import RIG_DIR, Host, SshError, tree_files
from rig.summary import TRANSPORT_ERROR_KEYS, cap_status_error_exceeded

PORT = 8080
LEAD_S = 3
# A cell holds its rate when it achieves this share of it without an error.
HELD_TOLERANCE = 0.95
BOX = f"bash {RIG_DIR}/box"
BENCH_DIR = "/opt/bench"
# ssh slack over the lead time and the load time of one load call.
LOAD_SLACK_S = 60
SNAPSHOT_TIMEOUT_S = 30
FACTS_CMD = (
    "echo kernel=$(uname -r); "
    "m=http://metadata.google.internal/computeMetadata/v1/instance; "
    "echo instance_id=$(curl -fsS -H 'Metadata-Flavor: Google' $m/id); "
    "z=$(curl -fsS -H 'Metadata-Flavor: Google' $m/zone); "
    "echo zone=${z##*/}; "
    "echo now=$(python3 -c 'import time; print(f\"{time.time():.3f}\")')"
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
    if suite_has_db(suite) and rig.db is None:
        raise SuiteError(f"suite {suite.name} includes a db target and requires a database host")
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


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def box_cmd(script: str, *args: object) -> str:
    return " ".join([f"{BOX}/{script}", *(shlex.quote(str(arg)) for arg in args)])


def probe_args(target: Target, base_url: str) -> list[str]:
    """Return the box/probe.sh arguments for one target."""
    if target.probes:
        return ["manifest", base_url, target.probes]
    url = f"{base_url}{target.url}"
    if target.body:
        return [url, target.expect, target.proto, target.body]
    return [url, target.expect, target.proto]


def probe_cmd(target: Target, base_url: str) -> str:
    return box_cmd("probe.sh", *probe_args(target, base_url))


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
    args = ["load.sh", "wrk2", f"{epoch:.3f}", rate, plan["loader_threads"], conns, stage.warmup_s, stage.duration_s, url]
    if target.script:
        args.append(target.script)
    return box_cmd(*args)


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
    """Kernel, instance id, zone, clock, and on loaders the tool versions."""
    fact_hosts = [rig.server, *rig.loaders, *([rig.db] if rig.db is not None else [])]
    fact_jobs = [(host, FACTS_CMD) for host in fact_hosts]
    loader_jobs = [(loader, f"cat {BENCH_DIR}/loader.json") for loader in rig.loaders]
    results = boxes.run_many(fact_jobs + loader_jobs, timeout=SNAPSHOT_TIMEOUT_S)
    facts = {}
    for host, out in zip(fact_hosts, results[:len(fact_jobs)]):
        if isinstance(out, SshError):
            raise out
        facts[host.name] = parse_facts(out)
    for loader, out in zip(rig.loaders, results[len(fact_jobs):]):
        if isinstance(out, SshError):
            raise out
        doc = json.loads(out)
        facts[loader.name]["wrk2"] = doc["wrk2_commit"]
        facts[loader.name]["h2load"] = doc["h2load_version"]
    return facts


def server_versions(boxes: Boxes, server: Host, *, db: Host | None = None) -> dict:
    """The version lines that provisioning recorded and the shared php.ini text."""
    versions = json.loads(boxes.run(server, f"cat {BENCH_DIR}/versions.json"))
    versions["php_ini"] = boxes.run(server, f"cat {BENCH_DIR}/php.ini")
    if db is not None:
        versions.update(json.loads(boxes.run(db, f"cat {BENCH_DIR}/db.json")))
    return versions


def app_hashes(root: Path) -> dict[str, str]:
    """SHA-256 of every staged file under apps/, the lock files and the expected bodies included."""
    return {
        name: hashlib.sha256((root / name).read_bytes()).hexdigest()
        for name in tree_files(root)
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
    record = {**asdict(target), "start": list(target.start)}
    if not record["env"]:
        del record["env"]
    return record


def sample_jobs(rig: Rig, epoch: float, duration_s: int) -> list[tuple[Host, str]]:
    """Window snapshot job of every box: takes begin at epoch and end 0.5 s after the window in one SSH call."""
    begin = f"{epoch:.3f}"
    end = f"{epoch + duration_s + 0.5:.3f}"
    jobs = [
        (rig.server, box_cmd("snapshot.sh", "window", begin, end, PORT)),
        *((loader, box_cmd("snapshot.sh", "window", begin, end)) for loader in rig.loaders),
    ]
    if rig.db is not None:
        jobs.append((rig.db, box_cmd("snapshot.sh", "window", begin, end)))
    return jobs


def run_stage(
    boxes: Boxes, rig: Rig, suite: Suite, plan: dict, planned: PlannedCell, cell: dict, cell_dir: Path, *, clock_offset: float,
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
    results = boxes.run_many(loads + samples, timeout=timeout)

    for loader, out in zip(rig.loaders, results):
        (cell_dir / f"load-{loader.name}.txt").write_text(str(out))
    taken = {}
    with (cell_dir / "snapshots.txt").open("w") as log:
        for (host, _), out in zip(samples, results[len(loads):]):
            log.write(f"# {host.name}\n{out}\n")
            taken[host.name] = out
    for out in taken.values():
        if isinstance(out, SshError):
            raise out
    try:
        before = {}
        after = {}
        for host in rig.hosts:
            begin_text, end_text = split_window_snapshot(taken[host.name])
            before[host.name] = parse_snapshot(begin_text)
            after[host.name] = parse_snapshot(end_text)
    except (ValueError, IndexError) as exc:
        raise CellVoid(f"snapshot: {exc}") from exc

    records = {}
    calibration_ms = {}
    for loader, out in zip(rig.loaders, results):
        if isinstance(out, SshError):
            raise CellVoid(f"{loader.name}: {str(out).splitlines()[0]}")
        calibration_ms[loader.name] = parse_calibration(out)
        try:
            records[loader.name] = parse_result(out, loader.name)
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
        if cap_status_error_exceeded(status_err, total_requests):
            raise CellVoid(f"status error rate: {status_err}/{total_requests}")
    loader_nic = {loader.name: nic_delta(before[loader.name], after[loader.name]) for loader in rig.loaders}
    dropped = stage_void(loader_nic)
    if dropped:
        raise CellVoid(dropped)

    try:
        mem_parts = boxes.run(server, box_cmd("target.sh", "mem", cell["key"]), timeout=SNAPSHOT_TIMEOUT_S).split()
        rss_kb = int(mem_parts[0])
        pss_kb = int(mem_parts[1]) if len(mem_parts) > 1 else None
    except (ValueError, IndexError) as exc:
        raise CellVoid(f"mem: {exc}") from exc
    held = merged.successful_rps >= HELD_TOLERANCE * rate and not any(merged.errors.values())
    try:
        server_busy = cpu_pct(before[server.name], after[server.name])
        loader_busy = {loader.name: cpu_pct(before[loader.name], after[loader.name]) for loader in rig.loaders}
        db_busy = cpu_pct(before[rig.db.name], after[rig.db.name]) if rig.db is not None else None
        keepalive = keepalive_flag(before[server.name], after[server.name], suite.connections[target.proto])
    except ValueError as exc:
        raise CellVoid(f"snapshot: {exc}") from exc
    flags = stage_flags(planned.stage, server_busy, loader_busy, held)
    if planned.stage == "cap" and status_err > 0:
        flags["status_errors"] = status_err
    # A slow wrk2 thread moves only the latency, and only the rate cells report the latency.
    if target.proto == "http1" and planned.stage == "rate":
        flags.update(skew_flag(calibration_ms))
    server_nic = nic_delta(before[server.name], after[server.name])
    if server_nic:
        flags["nic_drops"] = server_nic
    flags.update(keepalive)
    cpu = {"server_busy": server_busy, "loader_busy": max(loader_busy.values())}
    if db_busy is not None:
        cpu["db_busy"] = db_busy
    cell.update({
        "rate": rate,
        "achieved_rps": merged.achieved_rps,
        "successful_rps": merged.successful_rps,
        "errors": dict(merged.errors),
        "latency_us": dict(merged.latency_us),
        "rss_kb": rss_kb,
        "pss_kb": pss_kb,
        "held": held,
        "cpu": cpu,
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
                "nic": loader_nic[name],
            }
            for name, record in records.items()
        ],
    })
    cell["flags"].update(flags)


def worker_probe(boxes: Boxes, rig: Rig, cell: dict) -> tuple[list[int], int]:
    """The sorted worker pids and the log bytes of the target."""
    lines = boxes.run(rig.server, box_cmd("target.sh", "probe", cell["key"])).splitlines()
    try:
        return [int(pid) for pid in lines[0].split()], int(lines[1])
    except (ValueError, IndexError) as exc:
        raise CellVoid(f"worker probe: {exc}") from exc


def start_env_prefix(rig: Rig, target: Target) -> str:
    """Return shell-escaped KEY=VAL environment prefixes for target.env and DB_HOST."""
    env = dict(target.env)
    if rig.db is not None:
        env["DB_HOST"] = rig.db.private_ip
    if not env:
        return ""
    return " ".join(f"{key}={shlex.quote(value)}" for key, value in sorted(env.items())) + " "


def start_target(boxes: Boxes, rig: Rig, target: Target, cell: dict, cell_dir: Path, processes: int, binary_dir: str) -> None:
    """Start the target from the rapira binary in binary_dir and copy its rendered configs."""
    cmd = start_env_prefix(rig, target) + box_cmd("target.sh", "start", cell["key"], processes, binary_dir, *target.start)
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
    boxes: Boxes, rig: Rig, suite: Suite, plan: dict, planned: PlannedCell, cell: dict, cell_dir: Path, binary_dir: str, *, clock_offset: float,
) -> None:
    """Run the cell sequence of METHOD.md from the start of the target to the probe after the stage."""
    target = planned.target
    start_target(boxes, rig, target, cell, cell_dir, cell["processes"], binary_dir)
    pids_before, log_before = worker_probe(boxes, rig, cell)
    base_url = f"http://{rig.server.private_ip}:{PORT}"
    results = boxes.run_many([(loader, probe_cmd(target, base_url)) for loader in rig.loaders], timeout=SNAPSHOT_TIMEOUT_S)
    for loader, out in zip(rig.loaders, results):
        if isinstance(out, SshError):
            raise CellVoid(f"probe mismatch on {loader.name}: {str(out).splitlines()[-1]}")
    run_stage(boxes, rig, suite, plan, planned, cell, cell_dir, clock_offset=clock_offset)
    try:
        boxes.run(rig.loaders[0], probe_cmd(target, base_url), timeout=SNAPSHOT_TIMEOUT_S)
    except SshError as exc:
        raise CellVoid("post-stage probe failed") from exc
    pids_after, log_after = worker_probe(boxes, rig, cell)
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


def stop_target(boxes: Boxes, rig: Rig, cell: dict, cell_dir: Path) -> None:
    """Stop the target, keep its WARN and ERROR lines, and void the cell when there are any."""
    try:
        boxes.run(rig.server, box_cmd("target.sh", "stop", cell["key"]))
        lines = boxes.run(rig.server, box_cmd("target.sh", "log", cell["key"]))
    except SshError as exc:
        void(cell, f"stop failed: {str(exc).splitlines()[-1]}")
        return
    (cell_dir / "server.log").write_text(lines)
    count = len(lines.splitlines())
    if count:
        void(cell, f"server log: {count} warn or error lines")


def run_cell(
    boxes: Boxes, rig: Rig, suite: Suite, plan: dict, planned: PlannedCell, cell: dict, cell_dir: Path, binary_dir: str, *, clock_offset: float,
) -> None:
    cell_dir.mkdir(parents=True)
    try:
        measure(boxes, rig, suite, plan, planned, cell, cell_dir, binary_dir, clock_offset=clock_offset)
    except CellVoid as exc:
        void(cell, str(exc))
    except SshError as exc:
        void(cell, f"ssh: {str(exc).splitlines()[0]}")
    finally:
        stop_target(boxes, rig, cell, cell_dir)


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
    run_dir = out_dir / run_id
    (run_dir / "raw").mkdir(parents=True)
    t0 = time.time()
    facts = host_facts(boxes, rig)
    t1 = time.time()
    server_facts = facts[rig.server.name]
    clock_offset = float(server_facts["now"]) - (t0 + t1) / 2 if "now" in server_facts else 0.0
    rig_info = {
        "server_type": rig.server_type,
        "loader_type": rig.loader_type,
        "loader_count": len(rig.loaders),
        "zone": server_facts.get("zone") or rig.zone,
        "image": rig.image,
        "kernel": server_facts.get("kernel"),
        "placement_policy": rig.placement_policy,
        "server_instance_id": server_facts.get("instance_id"),
    }
    if rig.db is not None:
        rig_info["db_type"] = rig.db_type
        rig_info["db_instance_id"] = facts[rig.db.name].get("instance_id")
    run_file = RunFile(
        run_id=run_id,
        suite=suite_record(suite, suite_path),
        rig=rig_info,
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
            processes = suite.stages[planned.stage].workers_for(planned.target.name, plan["processes"][planned.stage])
            cell = new_cell(planned, processes)
            try:
                run_cell(boxes, rig, suite, plan, planned, cell, cell_dir, binary_dir, clock_offset=clock_offset)
                # Retry a skewed rate cell once so wrk2 calibration jitter rarely drops a p99 pair.
                if planned.stage == "rate" and cell["status"] == "ok" and "loader_skew" in cell["flags"]:
                    print(f"==> {planned.key} (retry after loader_skew)")
                    cell_dir.rename(run_dir / "raw" / f"{planned.key}-attempt1")
                    cell = new_cell(planned, processes)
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
