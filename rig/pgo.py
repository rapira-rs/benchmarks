"""The PGO pass: an instrumented build of the new build serves the rate stage of each suite target once.

https://doc.rust-lang.org/rustc/profile-guided-optimization.html
"""

import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import time
from collections.abc import Sequence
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
    start_env_prefix,
)
from rig.merge import merge, parse_result
from rig.registry import Suite, Target
from rig.rig import Rig
from rig.ssh import SshError
from rig.summary import CAP_STATUS_ERROR_RATIO, TRANSPORT_ERROR_KEYS

PGO_DIR = f"{BENCH_DIR}/pgo"
# The ssh timeout of the instrumented build, the package and toolchain installs included.
BUILD_S = 900
LOCAL_BUILD_S = 1500
LOCAL_LEAD_S = 1
FILES = ("merged.profdata", "pgo.json")
CLOCK_CMD = "python3 -c 'import time; print(f\"{time.time():.3f}\")'"
INDEX_SCHEMA = "rapira-pgo-index/1"
INDEX_NAME = "pgo-index.json"
LINUX_TARGETS = {
    "x86_64-unknown-linux-gnu": "linux-x86_64",
    "aarch64-unknown-linux-gnu": "linux-aarch64",
}
DEFAULT_KEEP = 10
DEFAULT_KEEP_TOOLCHAINS = 2
COMMIT_RE = re.compile(r"^[0-9a-f]{7,40}$")
ASSET_RE = re.compile(r"^pgo-[0-9a-f]{7}-[0-9a-f]{8}-linux-(?:x86_64|aarch64)\.tar\.gz$")
REQUIRED_META_STRINGS = ("created_at", "rustc", "rustc_release", "llvm_version", "llvm_profdata", "php", "profdata_sha256")


def _clock_offset(boxes: Boxes, rig: Rig) -> float:
    t0 = time.time()
    server_now = float(boxes.run(rig.server, CLOCK_CMD, timeout=SNAPSHOT_TIMEOUT_S).strip())
    t1 = time.time()
    return server_now - (t0 + t1) / 2


def _check_pgo_result(target_name: str, records: dict, window_s: int) -> None:
    merged = merge(records, window_s)
    transport_errors = {key: merged.errors[key] for key in TRANSPORT_ERROR_KEYS if merged.errors[key] > 0}
    if transport_errors:
        raise RuntimeError(f"pgo {target_name}: load errors {transport_errors}")
    status_err = merged.errors["status"]
    total_requests = sum(record.requests for record in records.values())
    # Allow the cap status-error ratio so cancelled h2load streams at window end do not abort PGO.
    if status_err > 0:
        if total_requests == 0 or status_err / total_requests > CAP_STATUS_ERROR_RATIO:
            raise RuntimeError(f"pgo {target_name}: status error rate {status_err}/{total_requests}")
        print(f"==> pgo {target_name}: {status_err}/{total_requests} status errors")
    if merged.successful_rps <= 0:
        raise RuntimeError(f"pgo {target_name}: no successful requests recorded")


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
        start_cmd = start_env_prefix(rig, target) + box_cmd("pgo.sh", "start", tag, procs, *target.start)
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
            _check_pgo_result(target.name, records, counted_s(target, stage))
        finally:
            boxes.run(rig.server, box_cmd("target.sh", "stop", tag))
    protos = ",".join(sorted({target.proto for target in suite.targets}))
    boxes.run(rig.server, box_cmd("pgo.sh", "merge", protos, *(target.name for target in suite.targets)))
    for name in FILES:
        boxes.copy_from(rig.server, f"{PGO_DIR}/{name}", out_dir / name)


def _run_local(argv: list[str], *, env: dict[str, str], timeout: int) -> str:
    proc = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=timeout, check=False)
    if proc.returncode != 0:
        detail = "\n".join(part.strip() for part in (proc.stdout, proc.stderr) if part and part.strip())
        raise RuntimeError(f"local command failed (exit {proc.returncode}): {' '.join(argv)}\n{detail}")
    return proc.stdout


def _local_probe_argv(rig_dir: Path, target: Target, base_url: str) -> list[str]:
    probe_sh = str(rig_dir / "box/probe.sh")
    if target.probes:
        return ["bash", probe_sh, "manifest", base_url, target.probes]
    argv = ["bash", probe_sh, base_url + target.url, target.expect, target.proto]
    if target.body:
        argv.append(target.body)
    return argv


def _local_load_argv(
    rig_dir: Path,
    target: Target,
    base_url: str,
    *,
    epoch: str,
    warmup_s: int,
    duration_s: int,
    workers: int,
    http_conns: int,
    grpc_conns: int,
    grpc_streams: int,
    grpc_rate: int,
) -> list[str]:
    load_sh = str(rig_dir / "box/load.sh")
    url = base_url + target.url
    if target.proto == "http1":
        threads = min(workers, http_conns)
        argv = ["bash", load_sh, "wrk", epoch, str(threads), str(http_conns), str(warmup_s), str(duration_s), url]
        if target.script:
            argv.append(target.script)
        return argv
    threads = min(workers, grpc_conns)
    return [
        "bash", load_sh, "h2load", epoch, str(grpc_rate), str(threads), str(grpc_conns),
        str(grpc_streams), str(warmup_s), str(duration_s), url, target.body,
    ]


def run_local_pgo(
    suite: Suite,
    out_dir: Path,
    *,
    sha: str,
    rig_dir: Path,
    bench_dir: Path = Path(BENCH_DIR),
    duration_s: int = 10,
    warmup_s: int = 2,
    workers: int = 4,
    http_conns: int = 64,
    grpc_conns: int = 16,
    grpc_streams: int = 16,
    grpc_rate: int = 8000,
) -> None:
    """Collect a native PGO profile on the local host for every target in suite and copy FILES to out_dir."""
    if not COMMIT_RE.fullmatch(sha):
        raise ValueError(f"invalid PGO commit sha {sha!r}")
    if duration_s < 1:
        raise ValueError("duration_s must be at least 1")
    if warmup_s < 0:
        raise ValueError("warmup_s must not be negative")
    if workers < 1 or http_conns < 1 or grpc_conns < 1 or grpc_streams < 1:
        raise ValueError("workers, connections, and streams must be at least 1")
    if grpc_rate < grpc_conns or grpc_rate % grpc_conns != 0:
        raise ValueError(f"grpc_rate {grpc_rate} must be a positive multiple of grpc_conns {grpc_conns}")

    resolved_rig = rig_dir.resolve()
    resolved_bench = bench_dir.resolve()
    base_env = {**os.environ, "BENCH": str(resolved_bench), "RIG": str(resolved_rig), "PGO_SHA": sha}
    pgo_sh = str(resolved_rig / "box/pgo.sh")
    target_sh = str(resolved_rig / "box/target.sh")
    base_url = f"http://127.0.0.1:{PORT}"

    print("==> pgo build")
    _run_local(["bash", pgo_sh, "build"], env=base_env, timeout=LOCAL_BUILD_S)
    for target in suite.targets:
        print(f"==> pgo {target.name}")
        tag = f"pgo-{target.name}"
        start_env = {**base_env, **target.env}
        if target.app == "db":
            start_env["DB_HOST"] = "127.0.0.1"
        _run_local(["bash", pgo_sh, "start", tag, str(workers), *target.start], env=start_env, timeout=120)
        try:
            _run_local(_local_probe_argv(resolved_rig, target, base_url), env=base_env, timeout=SNAPSHOT_TIMEOUT_S)
            epoch = f"{time.time() + LOCAL_LEAD_S:.3f}"
            load_argv = _local_load_argv(
                resolved_rig,
                target,
                base_url,
                epoch=epoch,
                warmup_s=warmup_s,
                duration_s=duration_s,
                workers=workers,
                http_conns=http_conns,
                grpc_conns=grpc_conns,
                grpc_streams=grpc_streams,
                grpc_rate=grpc_rate,
            )
            out = _run_local(load_argv, env=base_env, timeout=LOCAL_LEAD_S + warmup_s + duration_s + LOAD_SLACK_S)
            window_s = warmup_s + duration_s if target.proto == "http1" else duration_s
            _check_pgo_result(target.name, {"local": parse_result(out, "local")}, window_s)
        finally:
            _run_local(["bash", target_sh, "stop", tag], env=base_env, timeout=90)
    protos = ",".join(sorted({target.proto for target in suite.targets}))
    _run_local(["bash", pgo_sh, "merge", protos, *(target.name for target in suite.targets)], env=base_env, timeout=300)
    out_dir.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        shutil.copy2(resolved_bench / "pgo" / name, out_dir / name)


def _sha256_file(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _pack_archive(pgo_dir: Path, archive_path: Path) -> str:
    with (
        archive_path.open("wb") as raw,
        gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tar,
    ):
        for name in FILES:
            src = pgo_dir / name
            info = tarfile.TarInfo(name=name)
            info.size = src.stat().st_size
            info.mtime = 0
            info.mode = 0o644
            with src.open("rb") as f:
                tar.addfile(info, f)
    return _sha256_file(archive_path)


def _profile_sort_key(row: dict) -> tuple[str, str, str, str, str, str]:
    return (row["created_at"], row["sha"], row["target"], row["rustc_release"], row["llvm_version"], row["asset"])


def _retain_profiles(profiles: list[dict], *, keep: int, keep_toolchains: int) -> list[dict]:
    by_target: dict[str, list[dict]] = {}
    for row in profiles:
        by_target.setdefault(row["target"], []).append(row)
    retained = []
    for rows in by_target.values():
        kept_assets = {row["asset"] for row in rows[:keep]}
        seen_toolchains: set[tuple[str, str]] = set()
        for row in rows:
            toolchain = (row["rustc_release"], row["llvm_version"])
            if toolchain in seen_toolchains:
                continue
            seen_toolchains.add(toolchain)
            kept_assets.add(row["asset"])
            if len(seen_toolchains) >= keep_toolchains:
                break
        retained.extend(row for row in rows if row["asset"] in kept_assets)
    retained.sort(key=_profile_sort_key, reverse=True)
    return retained


def _validate_one(pgo_dir: Path) -> tuple[dict, str, tuple[str, str, str, str]]:
    meta_path = pgo_dir / "pgo.json"
    profdata_path = pgo_dir / "merged.profdata"
    if not meta_path.is_file() or not profdata_path.is_file():
        raise ValueError(f"{pgo_dir} must contain merged.profdata and pgo.json")
    meta = json.loads(meta_path.read_text())
    target = meta.get("target")
    if target not in LINUX_TARGETS:
        raise ValueError(f"unsupported PGO target {target!r}")
    sha = meta.get("sha")
    if not isinstance(sha, str) or not COMMIT_RE.fullmatch(sha):
        raise ValueError(f"invalid PGO commit sha {sha!r}")
    for key in REQUIRED_META_STRINGS:
        val = meta.get(key)
        if not isinstance(val, str) or not val:
            raise ValueError(f"pgo.json is missing {key}")
    targets = meta.get("targets")
    if not isinstance(targets, list) or not targets or not all(isinstance(item, str) and item for item in targets):
        raise ValueError("pgo.json targets must be a non-empty list of strings")
    actual_sha256 = _sha256_file(profdata_path)
    if actual_sha256 != meta["profdata_sha256"]:
        raise ValueError("profdata_sha256 mismatch between merged.profdata and pgo.json")
    return meta, actual_sha256, (sha, target, meta["rustc_release"], meta["llvm_version"])


def _pack_one(pgo_dir: Path, meta: dict, profdata_sha256: str, out_dir: Path) -> dict:
    sha = meta["sha"]
    sha7 = sha[:7]
    target = meta["target"]
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp_archive = out_dir / f".pgo-{sha7}-{LINUX_TARGETS[target]}.tar.gz.tmp"
    try:
        asset_sha256 = _pack_archive(pgo_dir, tmp_archive)
        asset = f"pgo-{sha7}-{asset_sha256[:8]}-{LINUX_TARGETS[target]}.tar.gz"
        tmp_archive.replace(out_dir / asset)
    except BaseException:
        tmp_archive.unlink(missing_ok=True)
        raise

    return {
        "sha": sha,
        "sha7": sha7,
        "target": target,
        "created_at": meta["created_at"],
        "rustc": meta["rustc"],
        "rustc_release": meta["rustc_release"],
        "llvm_version": meta["llvm_version"],
        "llvm_profdata": meta["llvm_profdata"],
        "php": meta["php"],
        "asset": asset,
        "asset_sha256": asset_sha256,
        "profdata_sha256": profdata_sha256,
        "targets": meta["targets"],
    }


def prepare_pgo_release(
    pgo_dirs: Sequence[Path],
    out_dir: Path,
    *,
    existing_index: dict | None = None,
    release_assets: list[str] | None = None,
    keep: int = DEFAULT_KEEP,
    keep_toolchains: int = DEFAULT_KEEP_TOOLCHAINS,
) -> dict:
    """Package validated Linux PGO profile(s), update pgo-index.json, and return old assets to prune."""
    if keep < 1:
        raise ValueError("keep must be at least 1")
    if keep_toolchains < 1:
        raise ValueError("keep_toolchains must be at least 1")
    dirs = list(pgo_dirs)
    if not dirs:
        raise ValueError("at least one PGO directory is required")

    existing_archives = sorted(name for name in (release_assets or []) if ASSET_RE.fullmatch(name))
    if existing_index is None:
        if existing_archives:
            raise ValueError(f"existing PGO archives found without {INDEX_NAME}: {', '.join(existing_archives[:5])}")
        existing_profiles: list[dict] = []
    else:
        schema = existing_index.get("schema")
        if schema != INDEX_SCHEMA:
            raise ValueError(f"unsupported PGO index schema {schema!r}")
        existing_profiles = existing_index.get("profiles")
        if not isinstance(existing_profiles, list):
            raise TypeError("existing PGO index profiles must be a list")

    validated: list[tuple[Path, dict, str]] = []
    new_identities: set[tuple[str, str, str, str]] = set()
    for pgo_dir in dirs:
        meta, profdata_sha256, identity = _validate_one(pgo_dir)
        if identity in new_identities:
            raise ValueError(f"duplicate PGO profile in batch for {identity[1]} at {identity[0][:7]}")
        new_identities.add(identity)
        validated.append((pgo_dir, meta, profdata_sha256))

    new_entries = [_pack_one(pgo_dir, meta, profdata_sha256, out_dir) for pgo_dir, meta, profdata_sha256 in validated]
    new_assets = [entry["asset"] for entry in new_entries]

    available = set(release_assets) if release_assets is not None else None
    new_assets_set = set(new_assets)
    profiles = [
        row for row in existing_profiles
        if row.get("asset") not in new_assets_set
        and (row.get("sha"), row.get("target"), row.get("rustc_release"), row.get("llvm_version")) not in new_identities
        and (available is None or row.get("asset") in available)
    ]
    profiles.extend(new_entries)
    profiles.sort(key=_profile_sort_key, reverse=True)
    retained = _retain_profiles(profiles, keep=keep, keep_toolchains=keep_toolchains)

    index_doc = {"schema": INDEX_SCHEMA, "profiles": retained}
    tmp_index = out_dir / f".{INDEX_NAME}.tmp"
    try:
        tmp_index.write_text(json.dumps(index_doc, indent=1) + "\n")
        tmp_index.replace(out_dir / INDEX_NAME)
    except BaseException:
        tmp_index.unlink(missing_ok=True)
        raise

    kept_assets = {row["asset"] for row in retained}
    prune = sorted(
        name for name in (release_assets or [])
        if ASSET_RE.fullmatch(name) and name not in kept_assets
    )
    return {
        "assets": new_assets,
        "index": INDEX_NAME,
        "kept": len(retained),
        "prune": prune,
    }
