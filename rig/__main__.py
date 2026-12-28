"""Command line of the rig: python3 -m rig <command>."""

import argparse
import json
import shlex
import sys
import time
from dataclasses import replace
from pathlib import Path

from rig.bench import BENCH_DIR, app_hashes, run_suite, server_versions
from rig.pgo import (
    DEFAULT_KEEP,
    DEFAULT_KEEP_TOOLCHAINS,
    prepare_pgo_release,
    run_local_pgo,
    run_pgo,
)
from rig.publish import publish, rebuild_board, stage_board
from rig.registry import Suite, load_suite, load_targets, suite_has_db, suite_has_grpc
from rig.report import render
from rig.rig import (
    Rig,
    check_quota_and_write_tfvars,
    from_terraform,
    provision,
    stage_pgo_profile,
)
from rig.ssh import RIG_DIR, SshClient

TF_DIR = Path("terraform")
SUITES_DIR = Path("suites")
TARGETS_FILE = SUITES_DIR / "targets.toml"


def load_json(path: str) -> dict:
    return json.loads(Path(path).read_text())


def suite_file(name: str) -> Path:
    return SUITES_DIR / f"{name}.toml"


def staged_rig(suite_name: str) -> tuple[Rig, SshClient, Suite, int, int]:
    """The rig, its ssh client, the suite, the server vCPUs, and the threads of one loader."""
    rig = from_terraform(TF_DIR)
    client = rig.ssh()
    suite = load_suite(suite_file(suite_name), load_targets(TARGETS_FILE), len(rig.loaders))
    for host in rig.hosts:
        client.wait_ssh(host)
    client.stage_tree(rig.hosts)
    return rig, client, suite, int(client.run(rig.server, "nproc")), int(client.run(rig.loaders[0], "nproc"))


def cmd_bench(args: argparse.Namespace) -> int:
    if args.rounds is not None and args.rounds < 1:
        raise ValueError("rounds must be at least 1")
    rig, client, suite, server_vcpus, loader_threads = staged_rig(args.suite)
    if args.rounds is not None:
        suite = replace(suite, rounds=args.rounds)
    if args.smoke:
        suite = replace(suite, smoke=True)
    meta = json.loads(client.run(rig.server, f"cat {BENCH_DIR}/meta.json"))
    if "base" not in meta:
        raise ValueError("the server has no base build; provision it with BASE=<sha7>")
    # The merged pull request of the commit labels the run on the board. A manual run has none.
    pr = None
    if args.pr_number is not None:
        pr = {"number": args.pr_number, "url": args.pr_url, "title": args.pr_title}
    builds = {"new": {**meta["new"], "pr": pr}, "base": meta["base"]}
    run_id = f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{suite.name}-{builds['new']['sha'][:7]}"
    path = Path(args.out) / run_id / "run.json"
    try:
        run_suite(
            rig, suite, client, Path(args.out), suite_path=suite_file(args.suite), run_id=run_id, builds=builds,
            servers=server_versions(client, rig.server, db=rig.db), apps=app_hashes(Path(".")), server_vcpus=server_vcpus,
            loader_threads=loader_threads,
        )
    except KeyboardInterrupt:
        print(f"ERROR: interrupted; the run file is {path}", file=sys.stderr)
        return 130
    text, status = render(json.loads(path.read_text()))
    print(text, end="")
    print(f"==> {path}")
    return status


def cmd_report(args: argparse.Namespace) -> int:
    run_arg = args.run
    if not run_arg:
        candidates = sorted(Path("runs").glob("*/run.json"))
        if not candidates:
            raise ValueError("no run in runs/")
        run_path = candidates[-1]
    else:
        path = Path(run_arg)
        run_path = path / "run.json" if path.is_dir() else path
    text, status = render(load_json(str(run_path)))
    print(text, end="")
    return status


def cmd_preflight_up(args: argparse.Namespace) -> int:
    suite = load_suite(suite_file(args.suite), load_targets(TARGETS_FILE), args.loader_count)
    check_quota_and_write_tfvars(
        tf_dir=TF_DIR,
        project=args.project,
        region=args.region,
        zone=args.zone,
        rig_name=args.rig_name,
        server_type=args.server_type,
        loader_type=args.loader_type,
        loader_count=args.loader_count,
        enable_db=suite_has_db(suite),
        db_type=args.db_type,
        ttl_minutes=args.ttl,
        image=args.image,
    )
    return 0


def cmd_publish(args: argparse.Namespace) -> int:
    pages_dir = Path(args.pages_dir)
    if not args.run and not args.rebuild_board and not args.stage_board:
        raise ValueError("pass a run file, --rebuild-board, or --stage-board")
    if args.run:
        print(publish(load_json(args.run), pages_dir))
    if args.rebuild_board:
        print(rebuild_board(pages_dir))
    if args.stage_board:
        stage_board(Path(args.board_dir), pages_dir)
    return 0


def cmd_base(args: argparse.Namespace) -> int:
    # The loader count does not change the base build. The value 1 passes every loader check.
    suite = load_suite(suite_file(args.suite), load_targets(TARGETS_FILE), 1)
    if not suite.base:
        raise ValueError(f"suite {suite.name} has no base build")
    print(suite.base)
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    load_suite(suite_file(args.suite), load_targets(TARGETS_FILE), args.loaders)
    return 0


def cmd_has_db(args: argparse.Namespace) -> int:
    suite = load_suite(suite_file(args.suite), load_targets(TARGETS_FILE), 1)
    print("true" if suite_has_db(suite) else "false")
    return 0


def cmd_provision(args: argparse.Namespace) -> int:
    if args.nightly_dir and not args.nightly:
        raise ValueError("NIGHTLY_DIR requires NIGHTLY=<sha7>")
    if not args.nightly and not args.ref:
        raise ValueError("set NIGHTLY=<sha7> or REF=<ref>, for example: make up REF=pr/97 BASE=<sha7>")
    if not args.pgo_only and not args.base:
        raise ValueError("set BASE=<sha7> of a build on the binaries release, for example: make up NIGHTLY=<sha7> BASE=<sha7>")
    if args.pgo_profile and args.pgo == "0":
        raise ValueError("PGO_PROFILE cannot be set when PGO=0")
    if args.pgo_profile and args.nightly:
        raise ValueError("PGO_PROFILE applies only to REF server builds, not NIGHTLY")
    pgo_profile = Path(args.pgo_profile) if args.pgo_profile else None
    if pgo_profile is not None and not pgo_profile.is_file():
        raise ValueError(f"PGO_PROFILE {pgo_profile} does not exist")
    suite = load_suite(suite_file(args.suite), load_targets(TARGETS_FILE), 1)
    if args.check:
        return 0
    env = {
        "NIGHTLY": args.nightly,
        "REF": args.ref,
        "BASE": args.base,
        "WITH_GRPC": "1" if suite_has_grpc(suite) else "0",
        "FRAME_POINTERS": args.frame_pointers,
        "PGO": args.pgo,
        "PGO_ONLY": "1" if args.pgo_only else "0",
    }
    provision(
        from_terraform(TF_DIR),
        server_env=env,
        nightly_dir=Path(args.nightly_dir) if args.nightly_dir else None,
        base_dir=Path(args.base_dir) if args.base_dir else None,
        pgo_profile=pgo_profile,
    )
    print("==> rig ready; run: make bench")
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    if args.pgo_profile and args.pgo == "0":
        raise ValueError("PGO_PROFILE cannot be set when PGO=0")
    pgo_profile = Path(args.pgo_profile) if args.pgo_profile else None
    if pgo_profile is not None and not pgo_profile.is_file():
        raise ValueError(f"PGO_PROFILE {pgo_profile} does not exist")
    rig = from_terraform(TF_DIR)
    client = rig.ssh()
    client.stage_tree([rig.server])
    client.stage_dir(Path(args.src), rig.server, "core-sync")
    env = {"FRAME_POINTERS": args.frame_pointers, "PGO": args.pgo}
    if pgo_profile is not None:
        env["PGO_PROFILE"] = stage_pgo_profile(rig.server, pgo_profile, client)
    prefix = " ".join(f"{name}={shlex.quote(value)}" for name, value in env.items())
    print(client.run(rig.server, f"{prefix} bash {RIG_DIR}/box/build-local.sh"), end="")
    return 0


def cmd_pgo(args: argparse.Namespace) -> int:
    rig, client, suite, server_vcpus, loader_threads = staged_rig(args.suite)
    run_pgo(rig, suite, client, Path(args.out), server_vcpus=server_vcpus, loader_threads=loader_threads)
    print(f"==> {args.out}")
    return 0


def cmd_pgo_local(args: argparse.Namespace) -> int:
    suite = load_suite(suite_file(args.suite), load_targets(TARGETS_FILE), 1)
    run_local_pgo(suite, Path(args.out), sha=args.sha, rig_dir=Path("."))
    print(f"==> {args.out}")
    return 0


def cmd_pgo_release(args: argparse.Namespace) -> int:
    existing_index = load_json(args.index) if args.index else None
    release_assets = load_json(args.assets) if args.assets else None
    if release_assets is not None and not isinstance(release_assets, list):
        raise ValueError("release assets file must contain a JSON list")
    result = prepare_pgo_release(
        [Path(path) for path in args.pgo_dir],
        Path(args.out_dir),
        existing_index=existing_index,
        release_assets=release_assets,
        keep=args.keep,
        keep_toolchains=args.keep_toolchains,
    )
    if args.prune_out:
        Path(args.prune_out).write_text("".join(f"{name}\n" for name in result["prune"]))
    for asset in result["assets"]:
        print(asset)
    return 0


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="python3 -m rig")
    sub = top.add_subparsers(dest="command", required=True)

    p = sub.add_parser("bench", help="run a suite on the rig")
    p.add_argument("--suite", required=True)
    p.add_argument("--rounds", type=int)
    p.add_argument("--smoke", action="store_true")
    p.add_argument("--out", default="runs")
    p.add_argument("--pr-number", type=int)
    p.add_argument("--pr-url", default="")
    p.add_argument("--pr-title", default="")
    p.set_defaults(func=cmd_bench)

    p = sub.add_parser("report", help="print the summary table of one run file")
    p.add_argument("run", nargs="?")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("preflight-up", help="validate suite quota and write terraform/rig.auto.tfvars.json")
    p.add_argument("--suite", required=True)
    p.add_argument("--project", required=True)
    p.add_argument("--region", required=True)
    p.add_argument("--zone", required=True)
    p.add_argument("--rig-name", required=True)
    p.add_argument("--server-type", required=True)
    p.add_argument("--loader-type", required=True)
    p.add_argument("--loader-count", type=int, required=True)
    p.add_argument("--db-type", required=True)
    p.add_argument("--ttl", type=int, required=True)
    p.add_argument("--image", default="")
    p.set_defaults(func=cmd_preflight_up)

    p = sub.add_parser("publish", help="add one run file to a gh-pages checkout, rebuild data/board.json, or stage board assets")
    p.add_argument("--pages-dir", required=True)
    p.add_argument("--rebuild-board", action="store_true", help="rebuild data/board.json from data/index.json and existing run files")
    p.add_argument("--stage-board", action="store_true", help="copy static board assets and .nojekyll into --pages-dir")
    p.add_argument("--board-dir", default="board", help="source directory for --stage-board")
    p.add_argument("run", nargs="?")
    p.set_defaults(func=cmd_publish)

    p = sub.add_parser("base", help="print the sha7 of the base build of a suite")
    p.add_argument("--suite", required=True)
    p.set_defaults(func=cmd_base)

    p = sub.add_parser("check", help="validate a suite file and loader count")
    p.add_argument("--suite", required=True)
    p.add_argument("--loaders", type=int, default=1)
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("has-db", help="print true when a suite includes a database target")
    p.add_argument("--suite", required=True)
    p.set_defaults(func=cmd_has_db)

    p = sub.add_parser("provision", help="provision the server, the loaders, and the optional database host")
    p.add_argument("--suite", required=True)
    p.add_argument("--nightly", default="")
    p.add_argument("--nightly-dir", default="", help="directory with the captured nightly or release tag archive, checksum, and nightly.json (required for release tag assets)")
    p.add_argument("--ref", default="")
    p.add_argument("--base", default="")
    p.add_argument("--base-dir", default="", help="directory with the captured base archive, checksum, and base.json")
    p.add_argument("--frame-pointers", default="0", choices=("0", "1"))
    p.add_argument("--pgo", default="1", choices=("0", "1"))
    p.add_argument("--pgo-only", action="store_true", help="provision only the new build for PGO collection")
    p.add_argument("--pgo-profile", default="", help="local merged.profdata file for REF server builds")
    p.add_argument("--check", action="store_true", help="validate provisioning arguments without connecting to the rig")
    p.set_defaults(func=cmd_provision)

    p = sub.add_parser("sync", help="build a local rapira tree on the server")
    p.add_argument("--src", default="../core")
    p.add_argument("--frame-pointers", default="0", choices=("0", "1"))
    p.add_argument("--pgo", default="1", choices=("0", "1"))
    p.add_argument("--pgo-profile", default="", help="local merged.profdata file for the synced server build")
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser("pgo", help="make a PGO profile of the new build with the targets of a suite")
    p.add_argument("--suite", required=True)
    p.add_argument("--out", default="pgo")
    p.set_defaults(func=cmd_pgo)

    p = sub.add_parser("pgo-local", help="collect a native PGO profile locally for the targets of a suite")
    p.add_argument("--suite", required=True)
    p.add_argument("--sha", required=True)
    p.add_argument("--out", default="pgo")
    p.set_defaults(func=cmd_pgo_local)

    p = sub.add_parser("pgo-release", help="package PGO profile(s), update pgo-index.json, and list old assets to prune")
    p.add_argument("--pgo-dir", action="append", required=True)
    p.add_argument("--out-dir", required=True)
    p.add_argument("--index", default="")
    p.add_argument("--assets", default="")
    p.add_argument("--prune-out", default="")
    p.add_argument("--keep", type=int, default=DEFAULT_KEEP)
    p.add_argument("--keep-toolchains", type=int, default=DEFAULT_KEEP_TOOLCHAINS)
    p.set_defaults(func=cmd_pgo_release)
    return top


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return args.func(args)
    except (RuntimeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
