#!/usr/bin/env bash
# Provisions the server box for the targets of one suite.
#
# Environment:
#   NIGHTLY         sha7 of a build on the nightly release of the core repository. REF is then ignored.
#   NIGHTLY_DIR     optional directory with the captured archive, checksum, and nightly.json.
#   REF             a ref to build on the box when NIGHTLY is empty: a branch, a tag, a sha, or pr/N.
#   BASE            sha7 of the base build on the binaries release of this repository. Required.
#   NEEDS           the server kinds and apps of the suite, space separated, from python3 -m rig needs.
#   FRAME_POINTERS  1 builds rapira with frame pointers for a perf session.
#
# Results:
#   /opt/bench/rapira/<sha7>/bin/rapira        the new build
#   /opt/bench/rapira/base-<sha7>/bin/rapira   the base build, with the sha7 of BASE
#   /opt/bench/meta.json                       the new and the base record for the run file
#   /opt/bench/versions.json                   one version line per runtime: php of the new build, php_base of the base build
#   /opt/bench/php.ini                         the shared php.ini
#   /opt/bench/apps/grpc/vendor                the PHP protobuf runtime of the gRPC app
set -euo pipefail

NIGHTLY=${NIGHTLY:-}
NIGHTLY_DIR=${NIGHTLY_DIR:-}
REF=${REF:-}
BASE=${BASE:-}
BASE_DIR=${BASE_DIR:-}
NEEDS=${NEEDS:-}
FRAME_POINTERS=${FRAME_POINTERS:-0}
CORE_SLUG=${CORE_SLUG:-rapira-rs/rapira}
CORE_REPO=${CORE_REPO:-https://github.com/$CORE_SLUG}
CACHE_SLUG=rapira-rs/benchmarks

BENCH=/opt/bench
RIG=$HOME/bench-rig
CORE=$HOME/core
export COMPOSER_NO_INTERACTION=1

# needs WORD succeeds when WORD is in NEEDS.
needs() {
  case " $NEEDS " in
  *" $1 "*) return 0 ;;
  *) return 1 ;;
  esac
}

install_packages() {
  local pkgs="php-cli php-opcache ethtool curl tar diffutils python3 chrony"
  # The runtime libraries of the nightly tarballs: the rpm depends list in nfpm.yaml of the core repository.
  # The base build is a nightly tarball in every run.
  pkgs="$pkgs libpq openssl-libs libcurl libxml2 sqlite-libs oniguruma zlib"
  if [ -z "$NIGHTLY" ]; then
    pkgs="$pkgs php-devel php-embedded clang clang-devel gcc make cmake git perf"
  fi
  if needs grpc; then
    pkgs="$pkgs composer unzip git"
  fi
  # shellcheck disable=SC2086
  sudo dnf -y install $pkgs
}

system_knobs() {
  sudo tee /etc/sysctl.d/90-rapira-bench.conf >/dev/null <<'CONF'
kernel.perf_event_paranoid = -1
kernel.kptr_restrict = 0
net.core.somaxconn = 65535
CONF
  sudo sysctl -q -p /etc/sysctl.d/90-rapira-bench.conf
  sudo tee /etc/security/limits.d/90-rapira-bench.conf >/dev/null <<'CONF'
fedora soft nofile 1048576
fedora hard nofile 1048576
CONF
}

# The loaders start each stage at a shared wall-clock time, so every box needs a synchronized clock.
check_clock() {
  sudo systemctl enable --now chronyd
  if ! chronyc waitsync 60 0.01 0 1 >/dev/null; then
    echo "ERROR: chrony is not synchronized after 60 s"
    chronyc tracking
    exit 1
  fi
  if ! chronyc tracking | grep -q '^Leap status *: Normal$'; then
    echo "ERROR: the chrony leap status is not Normal"
    chronyc tracking
    exit 1
  fi
}

# record_version NAME TEXT stores one version line in /opt/bench/versions.json.
record_version() {
  python3 - "$BENCH/versions.json" "$1" "$2" <<'PY'
import json, os, sys

path, name, text = sys.argv[1:4]
doc = {}
if os.path.exists(path):
    with open(path) as f:
        doc = json.load(f)
doc[name] = text
with open(path, "w") as f:
    json.dump(doc, f, indent=1, sort_keys=True)
    f.write("\n")
PY
}

# write_meta ROLE DIR REF SHA VERSION BUILD ASSET RUSTFLAGS writes the ROLE record, new or base, to /opt/bench/meta.json.
write_meta() {
  python3 - "$@" <<'PY'
import hashlib, json, os, platform, sys

role, directory, ref, sha, version, build, asset, rustflags = sys.argv[1:9]
meta = {}
if os.path.exists("/opt/bench/meta.json"):
    with open("/opt/bench/meta.json") as f:
        meta = json.load(f)
with open(directory + "/bin/rapira", "rb") as f:
    digest = hashlib.sha256(f.read()).hexdigest()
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
with open("/opt/bench/meta.json", "w") as f:
    json.dump(meta, f, indent=1)
    f.write("\n")
PY
}

# find_asset SLUG TAG SHA7 prints the version, the tarball name, and the checksum file name
# of the php8.5 linux x86_64 tarball of SHA7 on the release TAG of SLUG.
find_asset() {
  python3 - "$@" <<'PY'
import json, re, sys, urllib.request

slug, tag, sha7 = sys.argv[1:4]
request = urllib.request.Request(f"https://api.github.com/repos/{slug}/releases/tags/{tag}", headers={"Accept": "application/vnd.github+json"})
with urllib.request.urlopen(request, timeout=30) as response:
    names = [asset["name"] for asset in json.load(response)["assets"]]
tarball = re.compile(r"rapira-v(.+-nightly\." + re.escape(sha7) + r")-php8\.5-linux-x86_64\.tar\.gz")
found = [m for m in map(tarball.fullmatch, names) if m]
if len(found) != 1:
    sys.exit(f"ERROR: expected one php8.5 linux x86_64 tarball for {sha7} on the {tag} release, found {len(found)}")
version = found[0].group(1)
sums = f"rapira-v{version}-SHA256SUMS.txt"
if sums not in names:
    sys.exit(f"ERROR: {sums} is missing on the {tag} release")
print(version, found[0].group(0), sums)
PY
}

# install_asset DIR URL ASSET SUMS [CAPTURED_DIR] verifies and unpacks a release asset.
# CAPTURED_DIR supplies the local files. Otherwise, URL supplies the download.
install_asset() {
  local dir=$1 url=$2 asset=$3 sums=$4
  local dl=${5:-$HOME/download}
  rm -rf "$dir"
  install -d "$dir"
  if [ -z "${5:-}" ]; then
    rm -rf "$dl"
    install -d "$dl"
    curl -fsSL --retry 3 -o "$dl/$asset" "$url/$asset"
    curl -fsSL --retry 3 -o "$dl/$sums" "$url/$sums"
  fi
  (cd "$dl" && awk -v name="$asset" '$2 == name' "$sums" | sha256sum -c -)
  tar -xzf "$dl/$asset" -C "$dir" --strip-components=1
  if ldd "$dir/bin/rapira" 2>/dev/null | grep -F 'not found'; then
    echo "ERROR: $dir/bin/rapira has missing libraries"
    exit 1
  fi
}

install_nightly() {
  local resolved sha version asset sums
  local dir=$BENCH/rapira/$NIGHTLY
  if [ -n "$NIGHTLY_DIR" ]; then
    resolved=$(python3 - "$NIGHTLY_DIR/nightly.json" <<'PY'
import json, sys

with open(sys.argv[1]) as f:
    meta = json.load(f)
print(meta["sha"], meta["version"], meta["asset"], meta["sums"])
PY
)
    read -r sha version asset sums <<<"$resolved"
  else
    # The core Nightly workflow moves the tag and removes the older assets.
    sha=$(curl -fsSL --retry 3 -H "Accept: application/vnd.github+json" "https://api.github.com/repos/$CORE_SLUG/git/ref/tags/nightly" |
      python3 -c 'import json, sys; print(json.load(sys.stdin)["object"]["sha"])')
  fi
  case "$sha" in
  "$NIGHTLY"*) ;;
  *)
    echo "ERROR: the nightly build is at ${sha:0:7}, not $NIGHTLY; rerun with NIGHTLY=${sha:0:7}"
    exit 1
    ;;
  esac
  if [ -z "$NIGHTLY_DIR" ]; then
    resolved=$(find_asset "$CORE_SLUG" nightly "$NIGHTLY")
    read -r version asset sums <<<"$resolved"
  fi
  install_asset "$dir" "https://github.com/$CORE_SLUG/releases/download/nightly" "$asset" "$sums" "$NIGHTLY_DIR"
  # The binary loads the libphp of the asset.
  record_version php "PHP $(cat "$dir/share/php/PHP_VERSION.txt") ($asset)"
  write_meta new "$dir" nightly "$sha" "$version" nightly "$asset" ""
}

# install_base installs the BASE tarball under base-<sha7>, so the two builds have separate binaries also when BASE equals NIGHTLY.
install_base() {
  local resolved sha version asset sums
  local dir=$BENCH/rapira/base-$BASE
  if [ -n "$BASE_DIR" ]; then
    resolved=$(python3 - "$BASE_DIR/base.json" <<'PY'
import json, sys

with open(sys.argv[1]) as f:
    meta = json.load(f)
print(meta["sha"], meta["version"], meta["asset"], meta["sums"])
PY
)
    read -r sha version asset sums <<<"$resolved"
    case "$sha" in
    "$BASE"*) ;;
    *)
      echo "ERROR: the captured base build is at ${sha:0:7}, not $BASE"
      exit 1
      ;;
    esac
  else
    # The binaries release keeps the nightly tarballs and the checksum files under their core names.
    resolved=$(find_asset "$CACHE_SLUG" binaries "$BASE")
    read -r version asset sums <<<"$resolved"
    sha=$(curl -fsSL --retry 3 -H "Accept: application/vnd.github+json" "https://api.github.com/repos/$CORE_SLUG/commits/$BASE" |
      python3 -c 'import json, sys; print(json.load(sys.stdin)["sha"])')
  fi
  install_asset "$dir" "https://github.com/$CACHE_SLUG/releases/download/binaries" "$asset" "$sums" "$BASE_DIR"
  # The base build loads the libphp of its tarball.
  record_version php_base "PHP $(cat "$dir/share/php/PHP_VERSION.txt") ($asset)"
  write_meta base "$dir" cache "$sha" "$version" cache "$asset" ""
}

resolve_ref() {
  local r=$1
  case "$r" in
  pr/*)
    git -C "$CORE" fetch -q origin "refs/pull/${r#pr/}/head"
    git -C "$CORE" rev-parse FETCH_HEAD
    ;;
  *)
    git -C "$CORE" rev-parse --verify -q "origin/$r^{commit}" 2>/dev/null ||
      git -C "$CORE" rev-parse --verify "$r^{commit}"
    ;;
  esac
}

# build_one DIR SHA RUSTFLAGS builds rapira at SHA into DIR/bin/rapira and skips a build that is already there.
build_one() {
  local dir=$1 sha=$2 rustflags=$3
  local marker=$dir/build.marker
  if [ -f "$marker" ] && [ "$(cat "$marker")" = "$sha|$rustflags" ] && [ -x "$dir/bin/rapira" ]; then
    echo "==> $dir already built at $sha"
    return 0
  fi
  echo "==> build $dir at $sha"
  git -C "$CORE" checkout -q "$sha"
  (cd "$CORE" && env \
    RUSTFLAGS="$rustflags" \
    CARGO_PROFILE_RELEASE_DEBUG=line-tables-only \
    PHP_CONFIG=/usr/bin/php-config \
    CARGO_TARGET_DIR="$HOME/core-target" \
    cargo build --release)
  install -d "$dir/bin"
  install -m 0755 "$HOME/core-target/release/rapira" "$dir/bin/rapira"
  echo "$sha|$rustflags" >"$marker"
}

build_server() {
  local root_kb sha sha7 version
  # rapira uses the io-uring feature of Tokio, which needs this cfg: https://docs.rs/tokio/latest/tokio/#unstable-features
  local rustflags="--cfg tokio_unstable"
  root_kb=$(df -Pk / | awk 'NR==2 {print $2}')
  if [ "$root_kb" -lt $((30 * 1024 * 1024)) ]; then
    echo "ERROR: root filesystem is $((root_kb / 1024 / 1024)) GiB; expected >= 30 GiB"
    exit 1
  fi
  if [ ! -x "$HOME/.cargo/bin/cargo" ]; then
    curl -fsSL https://sh.rustup.rs | sh -s -- -y --profile minimal
  fi
  # shellcheck disable=SC1091
  . "$HOME/.cargo/env"
  if [ ! -d "$CORE/.git" ]; then
    git clone "$CORE_REPO" "$CORE"
  fi
  git -C "$CORE" fetch origin --tags --prune --force
  if [ "$FRAME_POINTERS" = 1 ]; then
    rustflags="$rustflags -C force-frame-pointers=yes"
  fi
  sha=$(resolve_ref "$REF")
  sha7=$(git -C "$CORE" rev-parse --short=7 "$sha")
  build_one "$BENCH/rapira/$sha7" "$sha" "$rustflags"
  version=$(git -C "$CORE" describe --tags --always "$sha")
  # The build links the libphp of php-embedded, which comes from the same PHP build as php-cli.
  record_version php "$(php -v | sed -n 1p)"
  write_meta new "$BENCH/rapira/$sha7" "$REF" "$sha" "$version" server "" "$rustflags"
}

install_grpc_runtime() {
  local dir=$BENCH/apps/grpc
  rm -rf "$dir"
  install -d "$dir"
  install -m 0644 "$RIG/apps/grpc/composer.json" "$RIG/apps/grpc/composer.lock" "$dir/"
  composer --working-dir="$dir" install --no-dev --no-progress
  record_version protobuf "$(python3 -c 'import json, sys; print(next(p["version"] for p in json.load(open(sys.argv[1]))["packages"] if p["name"] == "google/protobuf"))' "$dir/composer.lock")"
}

if [ -z "$NIGHTLY" ] && [ -z "$REF" ]; then
  echo "ERROR: set NIGHTLY=<sha7> or REF=<branch, tag, sha, or pr/N>"
  exit 1
fi
if [ -z "$BASE" ]; then
  echo "ERROR: set BASE=<sha7> of a build on the binaries release"
  exit 1
fi

echo "==> packages"
install_packages
echo "==> system knobs"
system_knobs
echo "==> clock"
check_clock

sudo install -d -o fedora -g fedora "$BENCH" "$BENCH/run" "$BENCH/log" "$BENCH/apps" "$BENCH/rapira"
rm -f "$BENCH/versions.json" "$BENCH/meta.json"
install -m 0644 "$RIG/servers/php.ini" "$BENCH/php.ini"
# Fedora PHP reads /etc/php.d after PHPRC, and its 10-opcache.ini there sets other opcache values.
sudo install -m 0644 "$RIG/servers/php.ini" /etc/php.d/99-bench.ini
ini=$(php -c "$BENCH/php.ini" -r 'echo ini_get("opcache.enable_cli"), " ", ini_get("opcache.validate_timestamps"), " ", ini_get("opcache.memory_consumption"), " ", ini_get("display_errors");')
if [ "$ini" != "1 0 256 0" ]; then
  echo "ERROR: effective php.ini values are $ini, expected 1 0 256 0"
  exit 1
fi

# The base comes first, so a base that is not in the cache fails before a long server build.
echo "==> rapira base $BASE"
install_base
if [ -n "$NIGHTLY" ]; then
  echo "==> rapira nightly $NIGHTLY"
  install_nightly
else
  echo "==> rapira server build of $REF"
  build_server
fi

if needs grpc; then
  echo "==> grpc runtime"
  install_grpc_runtime
fi
echo "==> server provisioned: needs=$NEEDS"
python3 -c 'import json; meta = json.load(open("/opt/bench/meta.json")); print(json.dumps(meta["new"])); print(json.dumps(meta["base"]))'
