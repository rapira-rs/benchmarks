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

PHP_OVERRIDE_CASES = [
    {
        "name": "php 8.6.0 replaces bundled libphp with server-built ZTS PHP 8.6",
        "php_version": b"8.6.0",
        "expect_override": True,
        "expected_version_prefix": "PHP 8.6.1-dev (php-src@",
    },
    {
        "name": "php 8.6.1 keeps bundled libphp without building PHP on the server",
        "php_version": b"8.6.1",
        "expect_override": False,
        "expected_version_prefix": f"PHP 8.6.1 ({ASSET})",
    },
    {
        "name": "php 8.5.11 keeps bundled libphp without building PHP on the server",
        "php_version": b"8.5.11",
        "expect_override": False,
        "expected_version_prefix": f"PHP 8.5.11 ({ASSET})",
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

RELEASE_COMMANDS = r'''
curl() {
  printf 'curl\n' >> "$HOME/requests"
  local output="" url=""
  while [ "$#" -gt 0 ]; do
    case "$1" in
    -o) output=$2; shift ;;
    https:*) url=$1 ;;
    esac
    shift
  done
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


def release(directory, binary, *, asset=ASSET, sums=SUMS, php_version=b"8.6.1"):
    directory.mkdir()
    with tarfile.open(directory / asset, "w:gz") as archive:
        files = {
            "rapira/bin/rapira": binary,
            "rapira/share/php/PHP_VERSION.txt": php_version,
            "rapira/lib/rapira/libphp.so": b"bundled-libphp",
            "rapira/lib/rapira/libextra.so": b"bundled-extra",
        }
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
                    versions = json.loads((bench / "versions.json").read_text())
                    self.assertEqual(versions, {"php": f"PHP 8.6.1 ({ASSET})"})
                else:
                    self.assertFalse(installed.exists())

    def test_nightly_php_860_override(self):
        for case in PHP_OVERRIDE_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                bench = home / "installed"
                bench.mkdir()
                captured = home / "captured"
                release(captured, b"nightly binary", php_version=case["php_version"])
                (captured / "nightly.json").write_text(json.dumps({"sha": SHA, "version": VERSION, "asset": ASSET, "sums": SUMS}))
                commands = r'''
ensure_php_zts() {
  printf 'built\n' >> "$HOME/zts-built"
  install -d "$PHP_ZTS_PREFIX/bin" "$PHP_ZTS_PREFIX/lib"
  printf 'zts-libphp' > "$PHP_ZTS_PREFIX/lib/libphp.so"
  cat > "$PHP_ZTS_PREFIX/bin/php" <<'EOF'
#!/usr/bin/env bash
echo "8.6.1-dev"
EOF
  chmod 0755 "$PHP_ZTS_PREFIX/bin/php"
}
install_nightly
'''
                env = dict(os.environ, HOME=tmp, BENCH=str(bench), NIGHTLY="abc1234", NIGHTLY_DIR=str(captured))
                proc = run_provision_fn(commands, env)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                built = (home / "zts-built").exists()
                self.assertEqual(built, case["expect_override"])
                lib_dir = bench / "rapira/abc1234/lib/rapira"
                libphp = lib_dir / "libphp.so"
                if case["expect_override"]:
                    self.assertTrue(libphp.is_symlink())
                    self.assertEqual(libphp.resolve(), (bench / "php-8.6-zts/lib/libphp.so").resolve())
                    self.assertFalse((lib_dir / "libextra.so").exists())
                else:
                    self.assertFalse(libphp.is_symlink())
                    self.assertEqual(libphp.read_bytes(), b"bundled-libphp")
                    self.assertTrue((lib_dir / "libextra.so").exists())
                versions = json.loads((bench / "versions.json").read_text())
                self.assertTrue(versions["php"].startswith(case["expected_version_prefix"]), versions["php"])

    def test_base_php_860_override(self):
        for case in PHP_OVERRIDE_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                bench = home / "installed"
                bench.mkdir()
                captured = home / "captured"
                release(captured, b"base binary", php_version=case["php_version"])
                (captured / "base.json").write_text(json.dumps({"sha": SHA, "version": VERSION, "asset": ASSET, "sums": SUMS}))
                commands = r'''
ensure_php_zts() {
  printf 'built\n' >> "$HOME/zts-built"
  install -d "$PHP_ZTS_PREFIX/bin" "$PHP_ZTS_PREFIX/lib"
  printf 'zts-libphp' > "$PHP_ZTS_PREFIX/lib/libphp.so"
  cat > "$PHP_ZTS_PREFIX/bin/php" <<'EOF'
#!/usr/bin/env bash
echo "8.6.1-dev"
EOF
  chmod 0755 "$PHP_ZTS_PREFIX/bin/php"
}
install_base
'''
                env = dict(os.environ, HOME=tmp, BENCH=str(bench), BASE="abc1234", BASE_DIR=str(captured))
                proc = run_provision_fn(commands, env)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                built = (home / "zts-built").exists()
                self.assertEqual(built, case["expect_override"])
                lib_dir = bench / "rapira/base-abc1234/lib/rapira"
                libphp = lib_dir / "libphp.so"
                if case["expect_override"]:
                    self.assertTrue(libphp.is_symlink())
                    self.assertEqual(libphp.resolve(), (bench / "php-8.6-zts/lib/libphp.so").resolve())
                    self.assertFalse((lib_dir / "libextra.so").exists())
                else:
                    self.assertFalse(libphp.is_symlink())
                    self.assertEqual(libphp.read_bytes(), b"bundled-libphp")
                    self.assertTrue((lib_dir / "libextra.so").exists())
                versions = json.loads((bench / "versions.json").read_text())
                self.assertTrue(versions["php_base"].startswith(case["expected_version_prefix"]), versions["php_base"])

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
            self.assertEqual(meta["new"]["binary_sha256"], hashlib.sha256(b"new-bin").hexdigest())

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
echo "PHP 8.6.1-dev (cli) (ZTS)"
EOF
  chmod 0755 "$PHP_ZTS_PREFIX/bin/php"
}
build_one() { printf '%s\n' "$2" > "$HOME/built-sha"; }
record_version() { printf '%s=%s\n' "$1" "$2" > "$HOME/recorded-version"; }
write_meta() { return 0; }
build_server
'''
            proc = run_provision_fn(commands, dict(os.environ, HOME=tmp, BENCH=str(bench), REF="nightly", NIGHTLY=""))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual((home / "built-sha").read_text().strip(), expected)
            self.assertEqual((home / "recorded-version").read_text().strip(), "php=PHP 8.6.1-dev (cli) (ZTS)")
            self.assertEqual(git("-C", str(core), "rev-parse", "nightly"), expected)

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
