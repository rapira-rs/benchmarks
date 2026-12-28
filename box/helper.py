"""Shared stdlib helper for remote box scripts: templates, JSON records, waiting, and release lookups."""

import gzip
import hashlib
import http.client
import importlib
import io
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
import zlib
from pathlib import Path

PROBE_KEYS = frozenset({"url", "expect", "method", "body", "content_type", "encoding"})
PROBE_METHODS = ("GET", "POST")
PROBE_ENCODINGS = ("", "gzip", "zstd")
PGO_INDEX_SCHEMA = "rapira-pgo-index/1"
PGO_RELEASE_BASE = "https://github.com/rapira-rs/benchmarks/releases/download/pgo"
PGO_INDEX_URL = f"{PGO_RELEASE_BASE}/pgo-index.json"
PGO_ASSET_RE = re.compile(r"^pgo-[0-9a-f]{7}-[0-9a-f]{8}-linux-(?:x86_64|aarch64)\.tar\.gz$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
COMMIT_RE = re.compile(r"^[0-9a-f]{7,40}$")
PGO_ARCHIVE_MEMBERS = frozenset({"merged.profdata", "pgo.json"})
FETCH_ERRORS = (http.client.HTTPException, OSError)
PLACEHOLDER_RE = re.compile(r"@@([A-Z0-9_]+)@@")


def render(template: Path, output: Path, pairs: list[str]) -> None:
    values: dict[str, str] = {}
    for pair in pairs:
        name, value = pair.split("=", 1)
        values[name] = value

    def replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in values:
            raise ValueError(f"{template} has a placeholder without a value: {key}")
        return values[key]

    output.write_text(PLACEHOLDER_RE.sub(replace, template.read_text()))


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
                line = "RESULT " + json.dumps({**doc, "tool": tool, "late_ms": late_ms}) + "\n"
            sys.stdout.write(line)


def _write_json(path: Path, doc: dict, *, sort_keys: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        tmp.write_text(json.dumps(doc, indent=1, sort_keys=sort_keys, allow_nan=False) + "\n")
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def record_version(path: Path, name: str, text: str) -> None:
    doc = json.loads(path.read_text()) if path.exists() else {}
    doc[name] = text
    _write_json(path, doc, sort_keys=True)


def _sha256_file(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _load_pgo_provenance(directory: str) -> dict | None:
    pgo_path = Path(directory) / "share/rapira/pgo.json"
    if not pgo_path.is_file():
        return None
    doc = json.loads(pgo_path.read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        raise TypeError(f"{pgo_path} must contain a JSON object")
    return doc


def write_meta(
    path: Path, role: str, directory: str, ref: str, sha: str, version: str, build: str, asset: str, rustflags: str,
) -> None:
    meta = json.loads(path.read_text()) if path.exists() else {}
    digest = _sha256_file(Path(directory) / "bin/rapira")
    meta[role] = {
        "ref": ref,
        "sha": sha,
        "version": version,
        "build": build,
        "asset": asset or None,
        "binary_sha256": digest,
        "rustflags": rustflags if build == "server" else None,
        "pgo": _load_pgo_provenance(directory),
        "dir": directory,
    }
    meta["kernel"] = platform.release()
    _write_json(path, meta)


def _fetch_bytes(url: str, *, retries: int = 3, timeout: float = 30.0, headers: dict[str, str] | None = None) -> bytes:
    last_exc: Exception | None = None
    req_headers = {"User-Agent": "rapira-benchmarks", **(headers or {})}
    for attempt in range(retries):
        request = urllib.request.Request(url, headers=req_headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            if 400 <= exc.code < 500 and exc.code != 429:
                raise
            last_exc = exc
        except FETCH_ERRORS as exc:
            last_exc = exc
        if attempt + 1 < retries:
            time.sleep(2**attempt)
    assert last_exc is not None
    raise last_exc


def _fetch_github_json(url: str) -> dict:
    raw = _fetch_bytes(url, headers={"Accept": "application/vnd.github+json"})
    return json.loads(raw.decode("utf-8"))


def find_asset(slug: str, tag: str, sha7: str, php_minor: str = "") -> tuple[str, str, str]:
    doc = _fetch_github_json(f"https://api.github.com/repos/{slug}/releases/tags/{tag}")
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


def read_capture(path: Path) -> tuple[str, str, str, str, str, str]:
    meta = json.loads(path.read_text())
    return (
        meta["sha"],
        meta["version"],
        meta["asset"],
        meta["sums"],
        meta.get("ref", "nightly"),
        meta.get("build", "nightly"),
    )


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


def parse_rustc_vv(text: str) -> tuple[str, str, str]:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines or not lines[0].startswith("rustc "):
        raise ValueError("rustc -vV output is missing the rustc banner")
    fields = {}
    for line in lines[1:]:
        if ":" in line:
            key, value = line.split(":", 1)
            fields[key.strip()] = value.strip()
    release = fields.get("release", "")
    llvm_version = fields.get("LLVM version", "")
    if not release:
        raise ValueError("rustc -vV output is missing release")
    if not llvm_version:
        raise ValueError("rustc -vV output is missing LLVM version")
    return lines[0], release, llvm_version


def write_pgo(
    path: Path,
    profdata: Path,
    sha: str,
    target: str,
    rustc_vv: str,
    llvm_profdata: str,
    php_ver: str,
    php_zts: str,
    generate: str,
    profile_file: str,
    use: str,
    targets: list[str],
) -> None:
    if not target:
        raise ValueError("PGO target must not be empty")
    rustc, rustc_release, llvm_version = parse_rustc_vv(rustc_vv)
    profdata_sha256 = _sha256_file(profdata)
    _write_json(path, {
        "sha": sha,
        "target": target,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "profdata_sha256": profdata_sha256,
        "rustc": rustc,
        "rustc_release": rustc_release,
        "llvm_version": llvm_version,
        "llvm_profdata": llvm_profdata,
        "php": php_ver,
        "php_zts": php_zts == "1",
        "generate": {"rustflags": generate, "llvm_profile_file": profile_file},
        "use": {"rustflags": use},
        "targets": targets,
    })


def _select_pgo_entry(index: dict, *, target: str, rustc_release: str, llvm_version: str) -> dict:
    if not isinstance(index, dict) or index.get("schema") != PGO_INDEX_SCHEMA:
        schema = index.get("schema") if isinstance(index, dict) else type(index).__name__
        raise ValueError(f"unsupported PGO index schema {schema!r}")
    profiles = index.get("profiles")
    if not isinstance(profiles, list):
        raise TypeError("PGO index profiles must be a list")

    matches = [
        row for row in profiles
        if isinstance(row, dict)
        and row.get("target") == target
        and row.get("rustc_release") == rustc_release
        and row.get("llvm_version") == llvm_version
        and isinstance(row.get("asset"), str)
        and PGO_ASSET_RE.fullmatch(row["asset"])
        and isinstance(row.get("sha"), str)
        and COMMIT_RE.fullmatch(row["sha"])
        and isinstance(row.get("asset_sha256"), str)
        and SHA256_RE.fullmatch(row["asset_sha256"])
        and isinstance(row.get("profdata_sha256"), str)
        and SHA256_RE.fullmatch(row["profdata_sha256"])
        and isinstance(row.get("created_at"), str)
        and row["created_at"]
    ]
    if not matches:
        available = list(
            dict.fromkeys(
                f"{row.get('target', '?')} rustc {row.get('rustc_release', '?')} / LLVM {row.get('llvm_version', '?')}"
                for row in profiles
                if isinstance(row, dict)
            )
        )
        avail_str = ", ".join(available) if available else "none"
        raise ValueError(
            f"no PGO profile matches {target} rustc {rustc_release} / LLVM {llvm_version} "
            f"(available: {avail_str}); set PGO=0 to build without PGO or run bench.yml with pgo_only=true"
        )
    matches.sort(key=lambda row: (row["created_at"], row["sha"], row["asset"]), reverse=True)
    return matches[0]


def fetch_pgo(
    out_root: Path,
    target: str,
    rustc_vv: str,
    index_url: str = "",
    release_base_url: str = "",
) -> tuple[Path, Path]:
    rustc_banner, rustc_release, llvm_version = parse_rustc_vv(rustc_vv)
    resolved_index_url = index_url or PGO_INDEX_URL
    resolved_release_base = (release_base_url or PGO_RELEASE_BASE).rstrip("/")
    try:
        index = json.loads(_fetch_bytes(resolved_index_url).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid JSON in PGO index {resolved_index_url}: {exc}") from None
    entry = _select_pgo_entry(index, target=target, rustc_release=rustc_release, llvm_version=llvm_version)

    dest_dir = out_root / entry["profdata_sha256"][:16]
    cached_profdata = dest_dir / "merged.profdata"
    cached_prov = dest_dir / "provenance.json"
    if cached_profdata.is_file() and cached_prov.is_file():
        try:
            prov = json.loads(cached_prov.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            prov = None
        if (
            isinstance(prov, dict)
            and prov.get("profile_sha") == entry["sha"]
            and prov.get("profile_asset") == entry["asset"]
            and prov.get("profile_asset_sha256") == entry["asset_sha256"]
            and prov.get("profdata_sha256") == entry["profdata_sha256"]
            and prov.get("target") == entry["target"]
            and prov.get("rustc_release") == rustc_release
            and prov.get("llvm_version") == llvm_version
            and _sha256_file(cached_profdata) == entry["profdata_sha256"]
        ):
            return cached_profdata.resolve(), cached_prov.resolve()

    raw_archive = _fetch_bytes(f"{resolved_release_base}/{entry['asset']}")
    actual_archive_sha = hashlib.sha256(raw_archive).hexdigest()
    if actual_archive_sha != entry["asset_sha256"]:
        raise ValueError(
            f"SHA-256 mismatch for {entry['asset']}: expected {entry['asset_sha256']}, got {actual_archive_sha}"
        )

    out_root.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix="pgo-extract-", dir=str(out_root)))
    backup = out_root / f".{dest_dir.name}.old"
    try:
        try:
            with tarfile.open(fileobj=io.BytesIO(raw_archive), mode="r:gz") as tar:
                members = tar.getmembers()
                names = {m.name for m in members}
                if len(members) != len(PGO_ARCHIVE_MEMBERS) or names != PGO_ARCHIVE_MEMBERS:
                    raise ValueError(f"unexpected archive members in {entry['asset']}: {[m.name for m in members]}")
                for member in members:
                    if not member.isfile():
                        raise ValueError(f"non-regular archive member {member.name!r} in {entry['asset']}")
                    extracted = tar.extractfile(member)
                    if extracted is None:
                        raise ValueError(f"failed to read {member.name!r} from {entry['asset']}")
                    with extracted, (staging / member.name).open("wb") as out:
                        shutil.copyfileobj(extracted, out)
        except (tarfile.TarError, zlib.error, EOFError, OSError) as exc:
            raise ValueError(f"failed to extract {entry['asset']}: {exc}") from None

        profdata_path = staging / "merged.profdata"
        actual_profdata_sha = _sha256_file(profdata_path)
        if actual_profdata_sha != entry["profdata_sha256"]:
            raise ValueError(
                f"merged.profdata SHA-256 mismatch in {entry['asset']}: expected {entry['profdata_sha256']}, got {actual_profdata_sha}"
            )

        try:
            meta = json.loads((staging / "pgo.json").read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"invalid pgo.json in {entry['asset']}: {exc}") from None
        if not isinstance(meta, dict):
            raise TypeError(f"pgo.json in {entry['asset']} must be a JSON object")
        expected_meta = {
            "sha": entry["sha"],
            "target": entry["target"],
            "rustc_release": rustc_release,
            "llvm_version": llvm_version,
            "profdata_sha256": entry["profdata_sha256"],
        }
        for key, expected in expected_meta.items():
            if meta.get(key) != expected:
                raise ValueError(f"pgo.json {key} mismatch in {entry['asset']}: expected {expected!r}, got {meta.get(key)!r}")

        provenance = {
            "profile_sha": entry["sha"],
            "profile_asset": entry["asset"],
            "profile_asset_sha256": entry["asset_sha256"],
            "profdata_sha256": entry["profdata_sha256"],
            "target": entry["target"],
            "created_at": entry["created_at"],
            "rustc": rustc_banner,
            "rustc_release": rustc_release,
            "llvm_version": llvm_version,
        }
        _write_json(staging / "provenance.json", provenance)

        if backup.exists():
            shutil.rmtree(backup)
        moved_old = False
        if dest_dir.exists():
            dest_dir.rename(backup)
            moved_old = True
        try:
            staging.rename(dest_dir)
        except BaseException:
            if moved_old and backup.exists():
                backup.rename(dest_dir)
            raise
        if moved_old:
            shutil.rmtree(backup, ignore_errors=True)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    return (dest_dir / "merged.profdata").resolve(), (dest_dir / "provenance.json").resolve()


def pgo_provenance(profdata: Path, target: str, rustc_vv: str, out_path: Path) -> tuple[Path, Path]:
    resolved_profdata = profdata.resolve()
    if not resolved_profdata.is_file():
        raise ValueError(f"PGO profile {resolved_profdata} does not exist")
    rustc_banner, rustc_release, llvm_version = parse_rustc_vv(rustc_vv)
    profdata_sha256 = _sha256_file(resolved_profdata)
    provenance: dict[str, object] = {
        "source": "local",
        "profdata_sha256": profdata_sha256,
        "target": target,
        "rustc": rustc_banner,
        "rustc_release": rustc_release,
        "llvm_version": llvm_version,
    }
    sibling = resolved_profdata.with_name("pgo.json")
    if sibling.is_file():
        try:
            meta = json.loads(sibling.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"invalid sibling {sibling}: {exc}") from None
        if not isinstance(meta, dict):
            raise TypeError(f"sibling {sibling} must be a JSON object")
        expected = {
            "target": target,
            "rustc_release": rustc_release,
            "llvm_version": llvm_version,
            "profdata_sha256": profdata_sha256,
        }
        for key, want in expected.items():
            if meta.get(key) != want:
                raise ValueError(f"sibling {sibling} {key} mismatch: expected {want!r}, got {meta.get(key)!r}")
        if isinstance(meta.get("sha"), str) and meta["sha"]:
            provenance["profile_sha"] = meta["sha"]
        if isinstance(meta.get("created_at"), str) and meta["created_at"]:
            provenance["created_at"] = meta["created_at"]
    _write_json(out_path, provenance)
    return resolved_profdata, out_path.resolve()


def load_probes(path: Path) -> list[dict[str, str]]:
    with path.open("rb") as f:
        doc = tomllib.load(f)
    entries = doc.get("probe")
    if not isinstance(entries, list) or not entries:
        raise ValueError(f"{path}: probe list is missing or empty")
    probes = []
    for index, raw in enumerate(entries, start=1):
        if not isinstance(raw, dict):
            raise TypeError(f"{path}: probe #{index} must be a table")
        unknown = sorted(set(raw) - PROBE_KEYS)
        if unknown:
            raise ValueError(f"{path}: probe #{index} has unknown fields: {', '.join(unknown)}")
        url = raw.get("url")
        expect = raw.get("expect")
        if not isinstance(url, str) or not url:
            raise ValueError(f"{path}: probe #{index} requires url")
        if not isinstance(expect, str) or not expect:
            raise ValueError(f"{path}: probe #{index} requires expect")
        method = raw.get("method", "GET")
        if method not in PROBE_METHODS:
            raise ValueError(f"{path}: probe #{index} has unknown method {method}")
        encoding = raw.get("encoding", "")
        if encoding not in PROBE_ENCODINGS:
            raise ValueError(f"{path}: probe #{index} has unknown encoding {encoding}")
        body = raw.get("body", "")
        content_type = raw.get("content_type", "")
        for field_name, value in (("body", body), ("content_type", content_type)):
            if not isinstance(value, str):
                raise TypeError(f"{path}: probe #{index} field {field_name} must be a string")
        probes.append({
            "method": method,
            "url": url,
            "expect": expect,
            "body": body,
            "content_type": content_type,
            "encoding": encoding,
        })
    return probes


def decompress(encoding: str, src: Path, dst: Path) -> None:
    raw = src.read_bytes()
    if encoding == "gzip":
        try:
            dst.write_bytes(gzip.decompress(raw))
        except (EOFError, OSError, zlib.error) as exc:
            raise ValueError(f"gzip decompression failed: {exc}") from None
        return
    if encoding == "zstd":
        try:
            zstd = importlib.import_module("compression.zstd")
        except ModuleNotFoundError:
            try:
                proc = subprocess.run(["zstd", "-dc", str(src)], capture_output=True, check=False)
            except FileNotFoundError:
                raise ValueError("zstd decompression requires Python 3.14+ or the zstd binary") from None
            if proc.returncode != 0:
                raise ValueError(f"zstd decompression failed: {proc.stderr.decode(errors='replace').strip()}") from None
            dst.write_bytes(proc.stdout)
            return
        try:
            dst.write_bytes(zstd.decompress(raw))
        except zstd.ZstdError as exc:
            raise ValueError(f"zstd decompression failed: {exc}") from None
        return
    raise ValueError(f"unknown encoding {encoding}")


def _require_args(cmd: str, args: list[str], exact: int | None = None, *, min_args: int = 0, max_args: int | None = None) -> None:
    if exact is not None and len(args) != exact:
        raise ValueError(f"{cmd} expects {exact} argument(s), got {len(args)}")
    if len(args) < min_args or (max_args is not None and len(args) > max_args):
        raise ValueError(f"{cmd} got unexpected argument count: {len(args)}")


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("ERROR: missing helper command", file=sys.stderr)
        return 2
    cmd, args = argv[1], argv[2:]
    try:
        if cmd == "render":
            _require_args(cmd, args, min_args=2)
            render(Path(args[0]), Path(args[1]), args[2:])
        elif cmd == "wait-epoch":
            _require_args(cmd, args, 1)
            print(wait_epoch(float(args[0])))
        elif cmd == "rewrite-result":
            _require_args(cmd, args, 3)
            rewrite_result(args[0], int(args[1]), Path(args[2]))
        elif cmd == "record-version":
            _require_args(cmd, args, 3)
            record_version(Path(args[0]), args[1], args[2])
        elif cmd == "write-meta":
            _require_args(cmd, args, 9)
            write_meta(Path(args[0]), *args[1:])
        elif cmd == "find-asset":
            _require_args(cmd, args, min_args=3, max_args=4)
            print(*find_asset(args[0], args[1], args[2], args[3] if len(args) == 4 else ""))
        elif cmd == "read-capture":
            _require_args(cmd, args, 1)
            print(*read_capture(Path(args[0])))
        elif cmd == "json-get":
            _require_args(cmd, args, min_args=2)
            print(json_get(args[0], args[1:]))
        elif cmd == "protobuf-version":
            _require_args(cmd, args, 1)
            print(protobuf_version(Path(args[0])))
        elif cmd == "write-loader":
            _require_args(cmd, args, 5)
            write_loader(Path(args[0]), *args[1:])
        elif cmd == "write-pgo":
            _require_args(cmd, args, min_args=12)
            write_pgo(Path(args[0]), Path(args[1]), *args[2:11], args[11:])
        elif cmd == "fetch-pgo":
            _require_args(cmd, args, min_args=3, max_args=5)
            profdata, prov = fetch_pgo(
                Path(args[0]),
                args[1],
                args[2],
                args[3] if len(args) >= 4 else "",
                args[4] if len(args) == 5 else "",
            )
            print(f"{profdata}\t{prov}")
        elif cmd == "pgo-provenance":
            _require_args(cmd, args, 4)
            profdata, prov = pgo_provenance(Path(args[0]), args[1], args[2], Path(args[3]))
            print(f"{profdata}\t{prov}")
        elif cmd == "print-meta":
            _require_args(cmd, args, 1)
            meta = json.loads(Path(args[0]).read_text())
            print(json.dumps(meta["new"]))
            if "base" in meta:
                print(json.dumps(meta["base"]))
        elif cmd == "has-otel":
            _require_args(cmd, args, 1)
            doc = tomllib.loads(Path(args[0]).read_text())
            return 0 if "otel" in doc else 1
        elif cmd == "probe-list":
            _require_args(cmd, args, 1)
            for probe in load_probes(Path(args[0])):
                sys.stdout.write(
                    "\0".join([
                        probe["method"], probe["url"], probe["expect"],
                        probe["body"], probe["content_type"], probe["encoding"],
                    ]) + "\0"
                )
        elif cmd == "decompress":
            _require_args(cmd, args, 3)
            decompress(args[0], Path(args[1]), Path(args[2]))
        else:
            raise ValueError(f"unknown helper command {cmd}")
    except (ValueError, TypeError, KeyError, IndexError, *FETCH_ERRORS) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    os.umask(0o022)
    sys.exit(main(sys.argv))
