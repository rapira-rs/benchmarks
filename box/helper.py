"""Shared stdlib helper for remote box scripts: templates, JSON records, waiting, and release lookups."""

import hashlib
import json
import os
import platform
import re
import sys
import time
import urllib.request
from pathlib import Path


def render(template: Path, output: Path, pairs: list[str]) -> None:
    text = template.read_text()
    for pair in pairs:
        name, value = pair.split("=", 1)
        text = text.replace(f"@@{name}@@", value)
    if "@@" in text:
        raise ValueError(f"{template} has a placeholder without a value")
    output.write_text(text)


def wait_epoch(epoch: float) -> int:
    delay = epoch - time.time()
    if delay > 0:
        time.sleep(delay)
        return 0
    return round(-delay * 1000)


def rewrite_result(tool: str, late_ms: int, path: Path) -> None:
    with path.open(errors="replace") as f:
        for line in f:
            if line.startswith("RESULT "):
                doc = json.loads(line[len("RESULT "):])
                line = "RESULT " + json.dumps({"tool": tool, "late_ms": late_ms, **doc}) + "\n"
            sys.stdout.write(line)


def _write_json(path: Path, doc: dict, *, sort_keys: bool = False) -> None:
    path.write_text(json.dumps(doc, indent=1, sort_keys=sort_keys) + "\n")


def record_version(path: Path, name: str, text: str) -> None:
    doc = json.loads(path.read_text()) if path.exists() else {}
    doc[name] = text
    _write_json(path, doc, sort_keys=True)


def write_meta(
    path: Path, role: str, directory: str, ref: str, sha: str, version: str, build: str, asset: str, rustflags: str,
) -> None:
    meta = json.loads(path.read_text()) if path.exists() else {}
    digest = hashlib.sha256((Path(directory) / "bin/rapira").read_bytes()).hexdigest()
    meta[role] = {
        "ref": ref,
        "sha": sha,
        "version": version,
        "build": build,
        "asset": asset or None,
        "binary_sha256": digest,
        "rustflags": rustflags if build == "server" else None,
        "dir": directory,
    }
    meta["kernel"] = platform.release()
    _write_json(path, meta)


def _fetch_github_json(url: str) -> dict:
    request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def find_asset(
    slug: str,
    tag: str,
    sha7: str,
    php_minor: str = "",
    *,
    fetch_json=_fetch_github_json,
) -> tuple[str, str, str]:
    doc = fetch_json(f"https://api.github.com/repos/{slug}/releases/tags/{tag}")
    names = [asset["name"] for asset in doc["assets"]]
    minor_pat = re.escape(php_minor) if php_minor else r"[0-9]+\.[0-9]+"
    tarball = re.compile(
        r"rapira-v(.+-nightly\." + re.escape(sha7) + r")-php(?:" + minor_pat + r")-linux-x86_64\.tar\.gz"
    )
    found = [match for match in map(tarball.fullmatch, names) if match]
    if len(found) != 1:
        wanted = f"php{php_minor}" if php_minor else "php"
        raise ValueError(f"expected one {wanted} linux x86_64 tarball for {sha7} on the {tag} release, found {len(found)}")
    version = found[0].group(1)
    sums = f"rapira-v{version}-SHA256SUMS.txt"
    if sums not in names:
        raise ValueError(f"{sums} is missing on the {tag} release")
    return version, found[0].group(0), sums


def read_capture(path: Path) -> tuple[str, str, str, str]:
    meta = json.loads(path.read_text())
    return meta["sha"], meta["version"], meta["asset"], meta["sums"]


def json_get(source: str, keys: list[str]) -> str:
    doc = json.load(sys.stdin) if source == "-" else json.loads(Path(source).read_text())
    for key in keys:
        doc = doc[key]
    return str(doc)


def protobuf_version(composer_lock: Path) -> str:
    doc = json.loads(composer_lock.read_text())
    return next(pkg["version"] for pkg in doc["packages"] if pkg["name"] == "google/protobuf")


def write_loader(path: Path, instance_id: str, commit: str, wrk2: str, h2load: str) -> None:
    _write_json(path, {"instance_id": instance_id, "wrk2_commit": commit, "wrk2_version": wrk2, "h2load_version": h2load})


def write_pgo(
    path: Path, sha: str, rustc: str, llvm: str, php_ver: str, php_zts: str, generate: str, profile_file: str, use: str, targets: list[str],
) -> None:
    _write_json(path, {
        "sha": sha,
        "rustc": rustc,
        "llvm_profdata": llvm,
        "php": php_ver,
        "php_zts": php_zts == "1",
        "generate": {"rustflags": generate, "llvm_profile_file": profile_file},
        "use": {"rustflags": use},
        "targets": targets,
    })


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("ERROR: missing helper command", file=sys.stderr)
        return 2
    cmd, args = argv[1], argv[2:]
    try:
        if cmd == "render":
            render(Path(args[0]), Path(args[1]), args[2:])
        elif cmd == "wait-epoch":
            print(wait_epoch(float(args[0])))
        elif cmd == "rewrite-result":
            rewrite_result(args[0], int(args[1]), Path(args[2]))
        elif cmd == "record-version":
            record_version(Path(args[0]), args[1], args[2])
        elif cmd == "write-meta":
            write_meta(Path(args[0]), *args[1:9])
        elif cmd == "find-asset":
            print(*find_asset(args[0], args[1], args[2], args[3] if len(args) > 3 else ""))
        elif cmd == "read-capture":
            print(*read_capture(Path(args[0])))
        elif cmd == "json-get":
            print(json_get(args[0], args[1:]))
        elif cmd == "protobuf-version":
            print(protobuf_version(Path(args[0])))
        elif cmd == "write-loader":
            write_loader(Path(args[0]), *args[1:5])
        elif cmd == "write-pgo":
            write_pgo(Path(args[0]), *args[1:9], args[9:])
        elif cmd == "print-meta":
            meta = json.loads(Path(args[0]).read_text())
            print(json.dumps(meta["new"]))
            print(json.dumps(meta["base"]))
        else:
            raise ValueError(f"unknown helper command {cmd}")
    except (ValueError, KeyError, IndexError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    os.umask(0o022)
    sys.exit(main(sys.argv))
