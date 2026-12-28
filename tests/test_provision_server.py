"""Run the server install, fetch, and helper functions with local release and Git fixtures."""

import hashlib
import io
import json
import os
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

from box import helper

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "box/provision-server.sh"
SHA = "abc1234567890123456789012345678901234567890"
MOVED_SHA = "def5678901234567890123456789012345678901234"
VERSION = "0.1.0-nightly.abc1234"
ASSET = f"rapira-v{VERSION}-php8.6-linux-x86_64.tar.gz"
ASSET_PHP85 = f"rapira-v{VERSION}-php8.5-linux-x86_64.tar.gz"
SUMS = f"rapira-v{VERSION}-SHA256SUMS.txt"
PHP_ZTS_VERSION = "8.6.1"

INSTALL_CASES = [
    {"name": "captured release survives a moved nightly tag", "captured": True, "remote_sha": MOVED_SHA, "corrupt": False, "binary": b"captured binary", "success": True, "requests": 0},
    {"name": "captured bytes survive a rebuild of the same commit", "captured": True, "remote_sha": SHA, "corrupt": False, "binary": b"captured binary", "success": True, "requests": 0},
    {"name": "captured archive must match its checksum", "captured": True, "remote_sha": SHA, "corrupt": True, "binary": None, "success": False, "requests": 0},
    {"name": "manual nightly still downloads the current release", "captured": False, "remote_sha": SHA, "corrupt": False, "binary": b"rebuilt binary", "success": True, "requests": 4},
]

BASE_CASES = [
    {"name": "captured base installs with zero network requests", "captured": True, "capture_sha": SHA, "success": True, "requests": 0, "binary": b"captured base"},
    {"name": "captured base with mismatched sha fails", "captured": True, "capture_sha": MOVED_SHA, "success": False, "requests": 0, "binary": None},
    {"name": "uncaptured base downloads from binaries release", "captured": False, "capture_sha": SHA, "success": True, "requests": 4, "binary": b"remote base"},
]

FIND_ASSET_CASES = [
    {
        "name": "php8.6 filter picks php8.6 and ignores php8.4 and php8.5",
        "php_minor": "8.6",
        "assets": [ASSET, ASSET_PHP85, SUMS, "rapira-v0.1.0-nightly.abc1234-php8.4-linux-x86_64.tar.gz"],
        "expected": (VERSION, ASSET, SUMS),
        "error": None,
    },
    {
        "name": "unfiltered binaries lookup matches php8.5 baseline",
        "php_minor": "",
        "assets": [ASSET_PHP85, SUMS],
        "expected": (VERSION, ASSET_PHP85, SUMS),
        "error": None,
    },
    {
        "name": "unfiltered binaries lookup matches php8.6 build",
        "php_minor": "",
        "assets": [ASSET, SUMS],
        "expected": (VERSION, ASSET, SUMS),
        "error": None,
    },
    {
        "name": "missing tarball fails",
        "php_minor": "8.6",
        "assets": [SUMS],
        "expected": None,
        "error": "found 0",
    },
    {
        "name": "duplicate tarballs fail",
        "php_minor": "8.6",
        "assets": [ASSET, "rapira-v0.2.0-nightly.abc1234-php8.6-linux-x86_64.tar.gz", SUMS],
        "expected": None,
        "error": "found 2",
    },
    {
        "name": "missing checksum file fails",
        "php_minor": "8.6",
        "assets": [ASSET],
        "expected": None,
        "error": f"{SUMS} is missing",
    },
]

ENSURE_PHP_ZTS_CASES = [
    {
        "name": "valid tarball verifies sha256, runs configure and make install, and writes marker",
        "pre_marker": None,
        "corrupt_tarball": False,
        "verify_ok": True,
        "success": True,
        "expect_downloads": 1,
        "expect_configure": True,
        "expect_libphp": b"built-zts",
        "expect_error": None,
    },
    {
        "name": "matching build marker skips download and build",
        "pre_marker": f"{PHP_ZTS_VERSION}|pdo_pgsql|pgsql\n",
        "corrupt_tarball": False,
        "verify_ok": True,
        "success": True,
        "expect_downloads": 0,
        "expect_configure": False,
        "expect_libphp": b"cached-zts",
        "expect_error": None,
    },
    {
        "name": "stale build marker invalidates cache and rebuilds released php",
        "pre_marker": "c3ea3176a22e17410ce10fd8aa3e99b88ebd4a23|pdo_pgsql|pgsql\n",
        "corrupt_tarball": False,
        "verify_ok": True,
        "success": True,
        "expect_downloads": 1,
        "expect_configure": True,
        "expect_libphp": b"built-zts",
        "expect_error": None,
    },
    {
        "name": "corrupt tarball fails sha256 check before extracting or configuring",
        "pre_marker": None,
        "corrupt_tarball": True,
        "verify_ok": True,
        "success": False,
        "expect_downloads": 1,
        "expect_configure": False,
        "expect_libphp": None,
        "expect_error": "FAILED",
    },
    {
        "name": "failed php verification aborts without writing build marker",
        "pre_marker": None,
        "corrupt_tarball": False,
        "verify_ok": False,
        "success": False,
        "expect_downloads": 1,
        "expect_configure": True,
        "expect_libphp": b"built-zts",
        "expect_error": "failed verification",
    },
]

ASSET_PHP_VERSION_ERROR_CASES = [
    {
        "name": "install_nightly fails when share/php/PHP_VERSION.txt is missing",
        "fn": "install_nightly",
        "env_key": "NIGHTLY",
        "dir_key": "NIGHTLY_DIR",
        "capture": "nightly.json",
        "php_version": None,
        "expect_errors": ["PHP_VERSION.txt"],
    },
    {
        "name": "install_base fails when share/php/PHP_VERSION.txt is missing",
        "fn": "install_base",
        "env_key": "BASE",
        "dir_key": "BASE_DIR",
        "capture": "base.json",
        "php_version": None,
        "expect_errors": ["PHP_VERSION.txt"],
    },
    {
        "name": "install_nightly fails when share/php/PHP_VERSION.txt is empty",
        "fn": "install_nightly",
        "env_key": "NIGHTLY",
        "dir_key": "NIGHTLY_DIR",
        "capture": "nightly.json",
        "php_version": b"\n",
        "expect_errors": [ASSET, "empty"],
    },
    {
        "name": "install_base fails when share/php/PHP_VERSION.txt is empty",
        "fn": "install_base",
        "env_key": "BASE",
        "dir_key": "BASE_DIR",
        "capture": "base.json",
        "php_version": b"\n",
        "expect_errors": [ASSET, "empty"],
    },
    {
        "name": "install_nightly rejects archived PHP 8.6.0 asset",
        "fn": "install_nightly",
        "env_key": "NIGHTLY",
        "dir_key": "NIGHTLY_DIR",
        "capture": "nightly.json",
        "php_version": b"8.6.0\n",
        "expect_errors": [ASSET, "8.6.0", "8.6.1"],
    },
    {
        "name": "install_base rejects archived PHP 8.6.0 asset",
        "fn": "install_base",
        "env_key": "BASE",
        "dir_key": "BASE_DIR",
        "capture": "base.json",
        "php_version": b"8.6.0\n",
        "expect_errors": [ASSET, "8.6.0", "8.6.1"],
    },
]

GRPC_RUNTIME_CASES = [
    {
        "name": "composer runs with system PHP config while shell keeps bench php.ini",
        "caller_env": {},
        "composer_exit": 0,
        "success": True,
    },
    {
        "name": "composer ignores caller PHPRC and PHP_INI_SCAN_DIR overrides",
        "caller_env": {"PHPRC": "/custom/php.ini", "PHP_INI_SCAN_DIR": "/custom/php.d"},
        "composer_exit": 0,
        "success": True,
    },
    {
        "name": "failed composer install stops provisioning without recording protobuf version",
        "caller_env": {},
        "composer_exit": 1,
        "success": False,
    },
]

SAMPLE_TARBALL_PGO = {
    "profile_sha": SHA,
    "profile_asset": "pgo-abc1234-12345678-linux-x86_64.tar.gz",
    "profile_asset_sha256": "a" * 64,
    "profdata_sha256": "b" * 64,
    "target": "x86_64-unknown-linux-gnu",
    "rustc_release": "1.100.1",
    "llvm_version": "23.1.5",
}

TARBALL_PGO_CASES = [
    {"name": "nightly with share/rapira/pgo.json records pgo provenance", "fn": "install_nightly", "role": "new", "env_key": "NIGHTLY", "dir_key": "NIGHTLY_DIR", "capture": "nightly.json", "pgo": SAMPLE_TARBALL_PGO},
    {"name": "base with share/rapira/pgo.json records pgo provenance", "fn": "install_base", "role": "base", "env_key": "BASE", "dir_key": "BASE_DIR", "capture": "base.json", "pgo": SAMPLE_TARBALL_PGO},
    {"name": "base without share/rapira/pgo.json records null pgo", "fn": "install_base", "role": "base", "env_key": "BASE", "dir_key": "BASE_DIR", "capture": "base.json", "pgo": None},
]

BUILD_SERVER_PGO_CASES = [
    {
        "name": "default PGO=1 fetches profile, passes --target and -Cprofile-use, writes provenance, and hits marker on rerun",
        "pgo": "1",
        "local_profile": False,
        "rustc_release": "1.100.1",
        "llvm_version": "23.1.5",
        "success": True,
        "expect_pgo_source": "published",
        "expect_zts_called": True,
        "rerun_mutate_profile": False,
        "expect_cargo_calls": 1,
    },
    {
        "name": "PGO=0 disables PGO, removes stale share/rapira/pgo.json, and records null pgo",
        "pgo": "0",
        "local_profile": False,
        "rustc_release": "1.100.1",
        "llvm_version": "23.1.5",
        "success": True,
        "expect_pgo_source": None,
        "expect_zts_called": True,
        "rerun_mutate_profile": False,
        "expect_cargo_calls": 1,
    },
    {
        "name": "PGO_PROFILE uses local profile and invalidates build.marker when profile bytes change",
        "pgo": "1",
        "local_profile": True,
        "rustc_release": "1.100.1",
        "llvm_version": "23.1.5",
        "success": True,
        "expect_pgo_source": "local",
        "expect_zts_called": True,
        "rerun_mutate_profile": True,
        "expect_cargo_calls": 2,
    },
    {
        "name": "toolchain mismatch fails closed before ensure_php_zts or cargo",
        "pgo": "1",
        "local_profile": False,
        "rustc_release": "1.101.0",
        "llvm_version": "24.0.0",
        "success": False,
        "expect_pgo_source": None,
        "expect_zts_called": False,
        "rerun_mutate_profile": False,
        "expect_cargo_calls": 0,
    },
    {
        "name": "PGO_PROFILE with mismatched sibling rustc_release fails closed before ensure_php_zts or cargo",
        "pgo": "1",
        "local_profile": True,
        "rustc_release": "1.101.0",
        "llvm_version": "24.0.0",
        "success": False,
        "expect_pgo_source": None,
        "expect_zts_called": False,
        "rerun_mutate_profile": False,
        "expect_cargo_calls": 0,
    },
    {
        "name": "PGO=0 with PGO_PROFILE fails closed before ensure_php_zts or cargo",
        "pgo": "0",
        "local_profile": True,
        "rustc_release": "1.100.1",
        "llvm_version": "23.1.5",
        "success": False,
        "expect_pgo_source": None,
        "expect_zts_called": False,
        "rerun_mutate_profile": False,
        "expect_cargo_calls": 0,
    },
]

BUILD_LOCAL_PGO_CASES = [
    {"name": "sync with PGO_PROFILE applies profile and writes local provenance", "pgo": "1", "use_profile": True, "sibling_rustc": None, "success": True, "expect_pgo": True},
    {"name": "sync with mismatched sibling pgo.json fails closed before cargo", "pgo": "1", "use_profile": True, "sibling_rustc": "1.99.0", "success": False, "expect_pgo": False},
    {"name": "sync with PGO=0 skips PGO and clears stale pgo.json", "pgo": "0", "use_profile": False, "sibling_rustc": None, "success": True, "expect_pgo": False},
]

RELEASE_COMMANDS = r'''
curl() {
  local output="" url=""
  while [ "$#" -gt 0 ]; do
    case "$1" in
    -o) output=$2; shift ;;
    https:*) url=$1 ;;
    esac
    shift
  done
  printf 'curl %s\n' "$url" >> "$HOME/requests"
  if [ -n "$output" ]; then
    cp "$HOME/remote/${url##*/}" "$output"
  else
    # The tag ref response of install_nightly and the commit response of install_base.
    printf '{"sha":"%s","object":{"sha":"%s"}}\n' "$REMOTE_SHA" "$REMOTE_SHA"
  fi
}
find_asset() {
  printf 'find_asset\n' >> "$HOME/requests"
  printf '%s %s %s\n' "$VERSION" "$ASSET" "$SUMS"
}
ldd() {
  if [ "${FAKE_LDD_MISSING:-0}" = 1 ]; then
    echo "	libmissing.so.1 => not found"
  fi
  return 0
}
'''


def release(directory, binary, *, asset=ASSET, sums=SUMS, php_version=b"8.6.1", pgo_meta=None):
    directory.mkdir()
    with tarfile.open(directory / asset, "w:gz") as archive:
        files = {"rapira/bin/rapira": binary}
        if php_version is not None:
            files["rapira/share/php/PHP_VERSION.txt"] = php_version
        if pgo_meta is not None:
            files["rapira/share/rapira/pgo.json"] = json.dumps(pgo_meta).encode("utf-8")
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    digest = hashlib.sha256((directory / asset).read_bytes()).hexdigest()
    (directory / sums).write_text(f"{digest}  {asset}\n")


def run_provision_fn(body, env):
    script = f'. "{SCRIPT}"\n' + RELEASE_COMMANDS + body
    return subprocess.run(["bash", "-c", script], env=env, text=True, capture_output=True, check=False)


class ProvisionServerTest(unittest.TestCase):
    def test_nightly_install_writes_real_meta_and_versions(self):
        for case in INSTALL_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                bench = home / "installed"
                bench.mkdir()
                captured = home / "captured"
                release(captured, b"captured binary")
                release(home / "remote", b"rebuilt binary")
                (captured / "nightly.json").write_text(json.dumps({"sha": SHA, "version": VERSION, "asset": ASSET, "sums": SUMS}))
                if case["corrupt"]:
                    (captured / ASSET).write_bytes(b"wrong archive")
                env = dict(
                    os.environ,
                    HOME=tmp,
                    BENCH=str(bench),
                    NIGHTLY="abc1234",
                    NIGHTLY_DIR=str(captured) if case["captured"] else "",
                    REMOTE_SHA=case["remote_sha"],
                    VERSION=VERSION,
                    ASSET=ASSET,
                    SUMS=SUMS,
                )
                proc = run_provision_fn("install_nightly\n", env)
                self.assertEqual(proc.returncode == 0, case["success"], proc.stdout + proc.stderr)
                requests = (home / "requests").read_text().splitlines() if (home / "requests").exists() else []
                self.assertEqual(len(requests), case["requests"])
                installed = bench / "rapira/abc1234/bin/rapira"
                if case["success"]:
                    self.assertEqual(installed.read_bytes(), case["binary"])
                    meta = json.loads((bench / "meta.json").read_text())
                    self.assertEqual(meta["new"]["sha"], SHA)
                    self.assertEqual(meta["new"]["version"], VERSION)
                    self.assertEqual(meta["new"]["asset"], ASSET)
                    self.assertEqual(meta["new"]["binary_sha256"], hashlib.sha256(case["binary"]).hexdigest())
                    self.assertIsNone(meta["new"]["rustflags"])
                    self.assertIsNone(meta["new"]["pgo"])
                    self.assertEqual(meta["new"]["ref"], "nightly")
                    self.assertEqual(meta["new"]["build"], "nightly")
                    versions = json.loads((bench / "versions.json").read_text())
                    self.assertEqual(versions, {"php": f"PHP 8.6.1 ({ASSET})"})
                else:
                    self.assertFalse(installed.exists())

    def test_release_tag_capture_writes_ref_and_build_to_meta(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            bench = home / "installed"
            bench.mkdir()
            captured = home / "captured"
            rel_ver = "0.13.0"
            rel_asset = f"rapira-v{rel_ver}-php8.6-linux-x86_64.tar.gz"
            rel_sums = f"rapira-v{rel_ver}-SHA256SUMS.txt"
            release(captured, b"release binary", asset=rel_asset, sums=rel_sums)
            (captured / "nightly.json").write_text(json.dumps({
                "sha": SHA,
                "version": rel_ver,
                "asset": rel_asset,
                "sums": rel_sums,
                "ref": "v0.13.0",
                "build": "release",
            }))
            env = dict(
                os.environ,
                HOME=tmp,
                BENCH=str(bench),
                NIGHTLY="abc1234",
                NIGHTLY_DIR=str(captured),
                REMOTE_SHA=SHA,
                VERSION=rel_ver,
                ASSET=rel_asset,
                SUMS=rel_sums,
            )
            proc = run_provision_fn("install_nightly\n", env)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            meta = json.loads((bench / "meta.json").read_text())
            self.assertEqual(meta["new"]["ref"], "v0.13.0")
            self.assertEqual(meta["new"]["build"], "release")
            self.assertEqual(meta["new"]["version"], rel_ver)
            self.assertEqual(meta["new"]["asset"], rel_asset)

    def test_release_tag_capture_sha_mismatch_reports_captured_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            bench = home / "installed"
            bench.mkdir()
            captured = home / "captured"
            rel_ver = "0.13.0"
            rel_asset = f"rapira-v{rel_ver}-php8.6-linux-x86_64.tar.gz"
            rel_sums = f"rapira-v{rel_ver}-SHA256SUMS.txt"
            release(captured, b"release binary", asset=rel_asset, sums=rel_sums)
            (captured / "nightly.json").write_text(json.dumps({
                "sha": MOVED_SHA,
                "version": rel_ver,
                "asset": rel_asset,
                "sums": rel_sums,
                "ref": "v0.13.0",
                "build": "release",
            }))
            env = dict(
                os.environ,
                HOME=tmp,
                BENCH=str(bench),
                NIGHTLY="abc1234",
                NIGHTLY_DIR=str(captured),
                REMOTE_SHA=MOVED_SHA,
                VERSION=rel_ver,
                ASSET=rel_asset,
                SUMS=rel_sums,
            )
            proc = run_provision_fn("install_nightly\n", env)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("the captured v0.13.0 build is at def5678, not abc1234", proc.stderr)
            self.assertNotIn("rerun with NIGHTLY=", proc.stderr)

    def test_ensure_php_zts_verifies_tarball_and_caches(self):
        expected_url = f"https://www.php.net/distributions/php-{PHP_ZTS_VERSION}.tar.gz"
        for case in ENSURE_PHP_ZTS_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                bench = home / "installed"
                bench.mkdir()
                remote = home / "remote"
                remote.mkdir()
                tarball_path = remote / f"php-{PHP_ZTS_VERSION}.tar.gz"
                with tarfile.open(tarball_path, "w:gz") as archive:
                    configure = b'#!/usr/bin/env bash\nprintf "%s\\n" "$*" > "$HOME/configure-args"\n'
                    info = tarfile.TarInfo(f"php-{PHP_ZTS_VERSION}/configure")
                    info.size = len(configure)
                    info.mode = 0o755
                    archive.addfile(info, io.BytesIO(configure))
                tarball_sha = hashlib.sha256(tarball_path.read_bytes()).hexdigest()

                php_zts = bench / "php-8.6-zts"
                if case["pre_marker"] is not None:
                    (php_zts / "bin").mkdir(parents=True)
                    (php_zts / "lib").mkdir(parents=True)
                    cfg = php_zts / "bin/php-config"
                    cfg.write_text("#!/usr/bin/env bash\necho ok\n")
                    cfg.chmod(0o755)
                    (php_zts / "lib/libphp.so").write_bytes(b"cached-zts")
                    (php_zts / "build.marker").write_text(case["pre_marker"])

                sha_override = "" if case["corrupt_tarball"] else f'PHP_ZTS_SHA256="{tarball_sha}"\n'
                php_exit = 0 if case["verify_ok"] else 1
                commands = f'''
{sha_override}sudo() {{ return 0; }}
make() {{
  if [ "${{1:-}}" = install ]; then
    install -d "$PHP_ZTS_PREFIX/bin" "$PHP_ZTS_PREFIX/lib"
    printf '#!/usr/bin/env bash\\necho ok\\n' > "$PHP_ZTS_PREFIX/bin/php-config"
    printf '#!/usr/bin/env bash\\nexit {php_exit}\\n' > "$PHP_ZTS_PREFIX/bin/php"
    chmod 0755 "$PHP_ZTS_PREFIX/bin/php-config" "$PHP_ZTS_PREFIX/bin/php"
    printf 'built-zts' > "$PHP_ZTS_PREFIX/lib/libphp.so"
  fi
}}
ensure_php_zts
'''
                proc = run_provision_fn(commands, dict(os.environ, HOME=tmp, BENCH=str(bench)))
                output = proc.stdout + proc.stderr
                self.assertEqual(proc.returncode == 0, case["success"], output)
                requests = (home / "requests").read_text().splitlines() if (home / "requests").exists() else []
                expected_requests = [f"curl {expected_url}"] * case["expect_downloads"]
                self.assertEqual(requests, expected_requests)
                if case["corrupt_tarball"]:
                    self.assertFalse((home / "php-src-build/configure").exists())
                configure_args = home / "configure-args"
                self.assertEqual(configure_args.exists(), case["expect_configure"])
                if case["expect_configure"]:
                    args_text = configure_args.read_text()
                    self.assertIn(f"--prefix={php_zts}", args_text)
                    self.assertIn("--enable-zts", args_text)
                    self.assertIn("--with-pdo-pgsql", args_text)
                libphp = php_zts / "lib/libphp.so"
                if case["expect_libphp"] is not None:
                    self.assertEqual(libphp.read_bytes(), case["expect_libphp"])
                else:
                    self.assertFalse(libphp.exists())
                if case["expect_error"] is not None:
                    self.assertIn(case["expect_error"], output)
                marker = php_zts / "build.marker"
                if case["success"]:
                    self.assertEqual(marker.read_text().strip(), f"{PHP_ZTS_VERSION}|pdo_pgsql|pgsql")
                else:
                    self.assertFalse(marker.exists())

    def test_asset_installers_reject_invalid_php_version(self):
        for case in ASSET_PHP_VERSION_ERROR_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                bench = home / "installed"
                bench.mkdir()
                captured = home / "captured"
                release(captured, b"rapira binary", php_version=case["php_version"])
                (captured / case["capture"]).write_text(json.dumps({"sha": SHA, "version": VERSION, "asset": ASSET, "sums": SUMS}))
                env = dict(os.environ, HOME=tmp, BENCH=str(bench), **{case["env_key"]: "abc1234", case["dir_key"]: str(captured)})
                proc = run_provision_fn(f'{case["fn"]}\n', env)
                output = proc.stdout + proc.stderr
                self.assertNotEqual(proc.returncode, 0, output)
                for fragment in case["expect_errors"]:
                    self.assertIn(fragment, output)
                self.assertFalse((bench / "versions.json").exists())

    def test_base_install_captured_and_remote(self):
        for case in BASE_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                bench = home / "installed"
                bench.mkdir()
                captured = home / "captured"
                release(captured, b"captured base")
                release(home / "remote", b"remote base")
                (captured / "base.json").write_text(json.dumps({"sha": case["capture_sha"], "version": VERSION, "asset": ASSET, "sums": SUMS}))
                env = dict(
                    os.environ,
                    HOME=tmp,
                    BENCH=str(bench),
                    BASE="abc1234",
                    BASE_DIR=str(captured) if case["captured"] else "",
                    REMOTE_SHA=SHA,
                    VERSION=VERSION,
                    ASSET=ASSET,
                    SUMS=SUMS,
                )
                proc = run_provision_fn("install_base\n", env)
                self.assertEqual(proc.returncode == 0, case["success"], proc.stdout + proc.stderr)
                requests = (home / "requests").read_text().splitlines() if (home / "requests").exists() else []
                self.assertEqual(len(requests), case["requests"])
                installed = bench / "rapira/base-abc1234/bin/rapira"
                if case["success"]:
                    self.assertEqual(installed.read_bytes(), case["binary"])
                    versions = json.loads((bench / "versions.json").read_text())
                    self.assertEqual(versions, {"php_base": f"PHP 8.6.1 ({ASSET})"})
                    meta = json.loads((bench / "meta.json").read_text())
                    self.assertEqual(meta["base"]["dir"], str(bench / "rapira/base-abc1234"))
                    self.assertEqual(meta["base"]["binary_sha256"], hashlib.sha256(case["binary"]).hexdigest())
                    self.assertIsNone(meta["base"]["pgo"])
                else:
                    self.assertFalse(installed.exists())

    def test_install_asset_fails_on_missing_shared_library(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            bench = home / "installed"
            bench.mkdir()
            captured = home / "captured"
            release(captured, b"binary")
            (captured / "base.json").write_text(json.dumps({"sha": SHA, "version": VERSION, "asset": ASSET, "sums": SUMS}))
            env = dict(os.environ, HOME=tmp, BENCH=str(bench), BASE="abc1234", BASE_DIR=str(captured), FAKE_LDD_MISSING="1")
            proc = run_provision_fn("install_base\n", env)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("missing libraries", proc.stdout + proc.stderr)

    def test_find_asset(self):
        for case in FIND_ASSET_CASES:
            with self.subTest(name=case["name"]):
                payload = {"assets": [{"name": name} for name in case["assets"]]}

                def fetch(_url, *, _payload=payload):
                    return _payload

                if case["error"]:
                    with self.assertRaisesRegex(ValueError, case["error"]):
                        helper.find_asset("rapira-rs/rapira", "nightly", "abc1234", case["php_minor"], fetch_json=fetch)
                else:
                    self.assertEqual(
                        helper.find_asset("rapira-rs/rapira", "nightly", "abc1234", case["php_minor"], fetch_json=fetch),
                        case["expected"],
                    )

    def test_write_meta_preserves_existing_role_and_server_rustflags(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            meta_path = root / "meta.json"
            base_dir = root / "base"
            new_dir = root / "new"
            (base_dir / "bin").mkdir(parents=True)
            (new_dir / "bin").mkdir(parents=True)
            (base_dir / "bin/rapira").write_bytes(b"base-bin")
            (new_dir / "bin/rapira").write_bytes(b"new-bin")
            helper.write_meta(meta_path, "base", str(base_dir), "cache", SHA, VERSION, "cache", ASSET, "--ignored")
            helper.write_meta(meta_path, "new", str(new_dir), "pr/1", MOVED_SHA, "0.2.0", "server", "", "--cfg tokio_unstable")
            meta = json.loads(meta_path.read_text())
            self.assertIsNone(meta["base"]["rustflags"])
            self.assertEqual(meta["base"]["asset"], ASSET)
            self.assertEqual(meta["new"]["rustflags"], "--cfg tokio_unstable")
            self.assertIsNone(meta["new"]["asset"])
            self.assertIsNone(meta["base"]["pgo"])
            self.assertIsNone(meta["new"]["pgo"])
            self.assertEqual(meta["new"]["binary_sha256"], hashlib.sha256(b"new-bin").hexdigest())

    def test_tarball_pgo_provenance_recorded_in_meta(self):
        for case in TARBALL_PGO_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                bench = home / "installed"
                bench.mkdir()
                captured = home / "captured"
                release(captured, b"rapira binary", pgo_meta=case["pgo"])
                (captured / case["capture"]).write_text(json.dumps({"sha": SHA, "version": VERSION, "asset": ASSET, "sums": SUMS}))
                env = dict(os.environ, HOME=tmp, BENCH=str(bench), **{case["env_key"]: "abc1234", case["dir_key"]: str(captured)})
                proc = run_provision_fn(f"{case['fn']}\n", env)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                meta = json.loads((bench / "meta.json").read_text())
                self.assertEqual(meta[case["role"]]["pgo"], case["pgo"])

    def test_build_server_updates_a_moved_nightly_tag(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            bench = home / "installed"
            bench.mkdir()
            origin = home / "origin"
            core = home / "core"

            def git(*args):
                return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()

            git("init", "-q", "-b", "main", str(origin))
            git("-C", str(origin), "-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", "first")
            git("-C", str(origin), "tag", "nightly")
            git("clone", "-q", str(origin), str(core))
            git("-C", str(origin), "-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", "second")
            expected = git("-C", str(origin), "rev-parse", "HEAD")
            git("-C", str(origin), "tag", "-f", "nightly")
            cargo = home / ".cargo/bin/cargo"
            cargo.parent.mkdir(parents=True)
            cargo.touch(mode=0o755)
            (home / ".cargo/env").write_text("")
            commands = r'''
df() { printf 'Filesystem 1024-blocks\nroot 41943040\n'; }
ensure_php_zts() {
  install -d "$PHP_ZTS_PREFIX/bin"
  cat > "$PHP_ZTS_PREFIX/bin/php" <<'EOF'
#!/usr/bin/env bash
echo "PHP 8.6.1 (cli) (ZTS)"
EOF
  chmod 0755 "$PHP_ZTS_PREFIX/bin/php"
}
build_one() { printf '%s\n' "$2" > "$HOME/built-sha"; }
record_version() { printf '%s=%s\n' "$1" "$2" > "$HOME/recorded-version"; }
write_meta() { return 0; }
build_server
'''
            proc = run_provision_fn(commands, dict(os.environ, HOME=tmp, BENCH=str(bench), REF="nightly", NIGHTLY="", PGO="0"))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual((home / "built-sha").read_text().strip(), expected)
            self.assertEqual((home / "recorded-version").read_text().strip(), "php=PHP 8.6.1 (cli) (ZTS)")
            self.assertEqual(git("-C", str(core), "rev-parse", "nightly"), expected)

    def _setup_fake_rust_toolchain(self, home: Path, rustc_release: str = "1.100.1", llvm_version: str = "23.1.5") -> Path:
        bin_dir = home / ".cargo/bin"
        bin_dir.mkdir(parents=True)
        (home / ".cargo/env").write_text(f'export PATH="{bin_dir}:$PATH"\n')
        rustc = bin_dir / "rustc"
        rustc.write_text(
            "#!/usr/bin/env bash\n"
            f'printf "rustc {rustc_release} (20ddd0171 2026-11-25)\\nhost: x86_64-unknown-linux-gnu\\nrelease: {rustc_release}\\nLLVM version: {llvm_version}\\n"\n'
        )
        rustc.chmod(0o755)
        cargo = bin_dir / "cargo"
        cargo.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, pathlib, sys\n"
            "log = pathlib.Path(os.environ['HOME'], 'cargo-calls.jsonl')\n"
            "with log.open('a') as f:\n"
            "    f.write(json.dumps({'args': sys.argv[1:], 'rustflags': os.environ.get('RUSTFLAGS', '')}) + '\\n')\n"
            "target = sys.argv[sys.argv.index('--target') + 1]\n"
            "out = pathlib.Path(os.environ['CARGO_TARGET_DIR'], target, 'release', 'rapira')\n"
            "out.parent.mkdir(parents=True, exist_ok=True)\n"
            "out.write_bytes(b'built-rapira-' + os.environ.get('RUSTFLAGS', '').encode())\n"
            "out.chmod(0o755)\n"
        )
        cargo.chmod(0o755)
        return bin_dir

    def _setup_local_pgo_release(self, release_dir: Path, sha: str) -> tuple[str, str]:
        release_dir.mkdir(parents=True)
        profdata_bytes = b"published-profdata-bytes"
        profdata_sha = hashlib.sha256(profdata_bytes).hexdigest()
        meta = {
            "sha": sha,
            "target": "x86_64-unknown-linux-gnu",
            "created_at": "2026-12-15T14:00:00Z",
            "profdata_sha256": profdata_sha,
            "rustc": "rustc 1.100.1 (20ddd0171 2026-11-25)",
            "rustc_release": "1.100.1",
            "llvm_version": "23.1.5",
        }
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name, content in (("merged.profdata", profdata_bytes), ("pgo.json", json.dumps(meta).encode())):
                info = tarfile.TarInfo(name)
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
        archive_bytes = buf.getvalue()
        asset_sha = hashlib.sha256(archive_bytes).hexdigest()
        asset_name = f"pgo-{sha[:7]}-{asset_sha[:8]}-linux-x86_64.tar.gz"
        (release_dir / asset_name).write_bytes(archive_bytes)
        index = {
            "schema": "rapira-pgo-index/1",
            "profiles": [
                {
                    **meta,
                    "sha7": sha[:7],
                    "asset": asset_name,
                    "asset_sha256": asset_sha,
                },
            ],
        }
        (release_dir / "pgo-index.json").write_text(json.dumps(index))
        return profdata_sha, asset_name

    def test_build_server_pgo_modes_and_marker_invalidation(self):
        for case in BUILD_SERVER_PGO_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                bench = home / "installed"
                bench.mkdir()
                origin = home / "origin"
                subprocess.run(["git", "init", "-q", "-b", "main", str(origin)], check=True)
                subprocess.run(
                    ["git", "-C", str(origin), "-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", "init"],
                    check=True,
                )
                commit = subprocess.run(["git", "-C", str(origin), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
                sha7 = commit[:7]
                self._setup_fake_rust_toolchain(home, case["rustc_release"], case["llvm_version"])
                release_dir = home / "pgo-release"
                pub_sha, pub_asset = self._setup_local_pgo_release(release_dir, commit)

                pgo_profile_rel = ""
                local_prof_file = home / "pgo-profile/merged.profdata"
                if case["local_profile"]:
                    local_prof_file.parent.mkdir(parents=True)
                    local_prof_file.write_bytes(b"local-profdata-v1")
                    (local_prof_file.parent / "pgo.json").write_text(json.dumps({
                        "sha": commit,
                        "target": "x86_64-unknown-linux-gnu",
                        "created_at": "2026-12-15T12:00:00Z",
                        "rustc_release": "1.100.1",
                        "llvm_version": "23.1.5",
                        "profdata_sha256": hashlib.sha256(b"local-profdata-v1").hexdigest(),
                    }))
                    pgo_profile_rel = "pgo-profile/merged.profdata"

                if case["pgo"] == "0" and not case["local_profile"]:
                    stale = bench / "rapira" / sha7 / "share/rapira"
                    stale.mkdir(parents=True)
                    (stale / "pgo.json").write_text('{"stale": true}\n')

                commands = r'''
cd "$HOME"
df() { printf 'Filesystem 1024-blocks\nroot 41943040\n'; }
ensure_php_zts() {
  printf 'called\n' >> "$HOME/zts-called"
  install -d "$PHP_ZTS_PREFIX/bin" "$PHP_ZTS_PREFIX/lib"
  cat > "$PHP_ZTS_PREFIX/bin/php" <<'EOF'
#!/usr/bin/env bash
echo "PHP 8.6.1 (cli) (ZTS)"
EOF
  chmod 0755 "$PHP_ZTS_PREFIX/bin/php"
}
build_server
'''
                env = dict(
                    os.environ,
                    HOME=tmp,
                    BENCH=str(bench),
                    CORE_REPO=str(origin),
                    REF="main",
                    NIGHTLY="",
                    PGO=case["pgo"],
                    PGO_PROFILE=pgo_profile_rel,
                    PGO_INDEX_URL=(release_dir / "pgo-index.json").as_uri(),
                    PGO_RELEASE_BASE_URL=release_dir.as_uri(),
                )
                proc = run_provision_fn(commands, env)
                self.assertEqual(proc.returncode == 0, case["success"], proc.stdout + proc.stderr)
                self.assertEqual((home / "zts-called").exists(), case["expect_zts_called"])
                if not case["success"]:
                    self.assertFalse((home / "cargo-calls.jsonl").exists())
                    continue

                if case["rerun_mutate_profile"]:
                    local_prof_file.write_bytes(b"local-profdata-v2")
                    (local_prof_file.parent / "pgo.json").unlink()
                proc2 = run_provision_fn(commands, env)
                self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)

                calls = [json.loads(line) for line in (home / "cargo-calls.jsonl").read_text().splitlines()]
                self.assertEqual(len(calls), case["expect_cargo_calls"])
                for entry in calls:
                    self.assertIn("--target", entry["args"])
                    self.assertEqual(entry["args"][entry["args"].index("--target") + 1], "x86_64-unknown-linux-gnu")
                    if case["expect_pgo_source"] is None:
                        self.assertNotIn("-Cprofile-use=", entry["rustflags"])
                    else:
                        self.assertIn("-Cprofile-use=", entry["rustflags"])
                        self.assertIn("-Cllvm-args=-disable-vp", entry["rustflags"])

                meta = json.loads((bench / "meta.json").read_text())
                pgo_file = bench / "rapira" / sha7 / "share/rapira/pgo.json"
                if case["expect_pgo_source"] is None:
                    self.assertFalse(pgo_file.exists())
                    self.assertIsNone(meta["new"]["pgo"])
                elif case["expect_pgo_source"] == "published":
                    self.assertTrue(pgo_file.is_file())
                    self.assertEqual(meta["new"]["pgo"]["profile_sha"], commit)
                    self.assertEqual(meta["new"]["pgo"]["profile_asset"], pub_asset)
                    self.assertEqual(meta["new"]["pgo"]["profdata_sha256"], pub_sha)
                else:
                    self.assertTrue(pgo_file.is_file())
                    self.assertEqual(meta["new"]["pgo"]["source"], "local")
                    self.assertEqual(meta["new"]["pgo"]["profdata_sha256"], hashlib.sha256(b"local-profdata-v2").hexdigest())

    def test_build_local_script_applies_pgo_and_clears_stale_provenance(self):
        for case in BUILD_LOCAL_PGO_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                bench = home / "installed"
                (bench / "rapira/local/share/rapira").mkdir(parents=True)
                (bench / "rapira/local/share/rapira/pgo.json").write_text('{"stale": true}\n')
                (home / "core-sync").mkdir()
                self._setup_fake_rust_toolchain(home)
                php_zts = bench / "php-8.6-zts"
                (php_zts / "bin").mkdir(parents=True)
                (php_zts / "lib").mkdir(parents=True)
                php_cfg = php_zts / "bin/php-config"
                php_cfg.write_text("#!/usr/bin/env bash\necho ok\n")
                php_cfg.chmod(0o755)
                (php_zts / "lib/libphp.so").write_bytes(b"zts")
                # Match box/lib.sh ensure_php_zts cache marker so build-local.sh does not rebuild PHP.
                (php_zts / "build.marker").write_text(f"{PHP_ZTS_VERSION}|pdo_pgsql|pgsql\n")

                profile_rel = ""
                if case["use_profile"]:
                    prof = home / "pgo-profile/merged.profdata"
                    prof.parent.mkdir(parents=True)
                    prof.write_bytes(b"sync-profdata")
                    if case["sibling_rustc"] is not None:
                        (prof.parent / "pgo.json").write_text(json.dumps({
                            "target": "x86_64-unknown-linux-gnu",
                            "rustc_release": case["sibling_rustc"],
                            "llvm_version": "23.1.5",
                            "profdata_sha256": hashlib.sha256(b"sync-profdata").hexdigest(),
                        }))
                    profile_rel = "pgo-profile/merged.profdata"

                env = dict(
                    os.environ,
                    HOME=tmp,
                    BENCH=str(bench),
                    PGO=case["pgo"],
                    PGO_PROFILE=profile_rel,
                )
                proc = subprocess.run(
                    ["bash", str(ROOT / "box/build-local.sh")],
                    cwd=home,
                    env=env,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(proc.returncode == 0, case["success"], proc.stdout + proc.stderr)
                if not case["success"]:
                    self.assertFalse((home / "cargo-calls.jsonl").exists())
                    continue
                call = json.loads((home / "cargo-calls.jsonl").read_text().splitlines()[0])
                self.assertIn("--target", call["args"])
                meta = json.loads((bench / "meta.json").read_text())
                if case["expect_pgo"]:
                    self.assertIn("-Cprofile-use=", call["rustflags"])
                    self.assertEqual(meta["new"]["pgo"]["source"], "local")
                    self.assertEqual(meta["new"]["pgo"]["profdata_sha256"], hashlib.sha256(b"sync-profdata").hexdigest())
                else:
                    self.assertNotIn("-Cprofile-use=", call["rustflags"])
                    self.assertFalse((bench / "rapira/local/share/rapira/pgo.json").exists())
                    self.assertIsNone(meta["new"]["pgo"])

    def test_install_grpc_runtime_clears_php_ini_overrides(self):
        fake_composer = (
            "#!/usr/bin/env python3\n"
            "import json, os, pathlib, sys\n"
            "pathlib.Path(os.environ['HOME'], 'composer-seen.json').write_text(json.dumps({\n"
            "    'args': sys.argv[1:],\n"
            "    'phprc_set': 'PHPRC' in os.environ,\n"
            "    'scan_dir_set': 'PHP_INI_SCAN_DIR' in os.environ,\n"
            "    'no_interaction': os.environ.get('COMPOSER_NO_INTERACTION'),\n"
            "}))\n"
            "raise SystemExit(int(os.environ['FAKE_COMPOSER_EXIT']))\n"
        )
        record_shell_env = (
            "install_grpc_runtime\n"
            "python3 -c \"import json, os, pathlib; pathlib.Path(os.environ['HOME'], 'shell-after.json').write_text("
            "json.dumps({'phprc': os.environ.get('PHPRC'), 'scan_dir': os.environ.get('PHP_INI_SCAN_DIR')}))\"\n"
        )
        for case in GRPC_RUNTIME_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                bench = home / "installed"
                bench.mkdir()
                rig = home / "rig"
                (rig / "apps/grpc").mkdir(parents=True)
                (rig / "apps/grpc/composer.json").write_text('{"require":{"google/protobuf":"~5.36.0"}}\n')
                (rig / "apps/grpc/composer.lock").write_text(
                    json.dumps({"packages": [{"name": "google/protobuf", "version": "v5.36.2"}]}) + "\n",
                )
                bin_dir = home / "bin"
                bin_dir.mkdir()
                composer = bin_dir / "composer"
                composer.write_text(fake_composer)
                composer.chmod(0o755)
                env = dict(
                    os.environ,
                    HOME=tmp,
                    BENCH=str(bench),
                    RIG=str(rig),
                    PATH=f"{bin_dir}:{os.environ['PATH']}",
                    FAKE_COMPOSER_EXIT=str(case["composer_exit"]),
                    **case["caller_env"],
                )
                proc = run_provision_fn(record_shell_env, env)
                self.assertEqual(proc.returncode == 0, case["success"], proc.stdout + proc.stderr)
                seen = json.loads((home / "composer-seen.json").read_text())
                self.assertEqual(seen["args"], [f"--working-dir={bench / 'apps/grpc'}", "install", "--no-dev", "--no-progress"])
                self.assertFalse(seen["phprc_set"])
                self.assertFalse(seen["scan_dir_set"])
                self.assertEqual(seen["no_interaction"], "1")
                if case["success"]:
                    versions = json.loads((bench / "versions.json").read_text())
                    self.assertEqual(versions, {"protobuf": "v5.36.2"})
                    after = json.loads((home / "shell-after.json").read_text())
                    self.assertEqual(after, {"phprc": str(bench / "php.ini"), "scan_dir": ""})
                else:
                    self.assertFalse((bench / "versions.json").exists())
