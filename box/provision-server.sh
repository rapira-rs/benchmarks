#!/usr/bin/env bash
# Provisions the server box for the targets of one suite.
#
# Environment:
#   NIGHTLY         sha7 of a build on the nightly release of the core repository. REF is then ignored.
#   NIGHTLY_DIR     optional directory with the captured archive, checksum, and nightly.json.
#   REF             a ref to build on the box when NIGHTLY is empty: a branch, a tag, a sha, or pr/N.
#   BASE            sha7 of the base build on the binaries release of this repository. Required.
#   BASE_DIR        optional directory with the captured base archive, checksum, and base.json.
#   WITH_GRPC       1 installs Composer and the PHP protobuf runtime for the gRPC target.
#   FRAME_POINTERS  1 builds rapira with frame pointers for a perf session.
#   PGO             1 (default) applies a published PGO profile to REF builds; 0 disables PGO.
#   PGO_PROFILE     optional path to a local merged.profdata file on the box instead of fetching.
#
# Results:
#   /opt/bench/rapira/<sha7>/bin/rapira        the new build
#   /opt/bench/rapira/base-<sha7>/bin/rapira   the base build, with the sha7 of BASE
#   /opt/bench/meta.json                       the new and the base record for the run file
#   /opt/bench/versions.json                   one version line per runtime: php of the new build, php_base of the base build
#   /opt/bench/php.ini                         the shared php.ini
#   /opt/bench/apps/grpc/vendor                the PHP protobuf runtime of the gRPC app
set -euo pipefail
# shellcheck source=box/lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

NIGHTLY=${NIGHTLY:-}
NIGHTLY_DIR=${NIGHTLY_DIR:-}
REF=${REF:-}
BASE=${BASE:-}
BASE_DIR=${BASE_DIR:-}
WITH_GRPC=${WITH_GRPC:-0}
FRAME_POINTERS=${FRAME_POINTERS:-0}
PGO=${PGO:-1}
PGO_PROFILE=${PGO_PROFILE:-}
CORE_SLUG=${CORE_SLUG:-rapira-rs/rapira}
CORE_REPO=${CORE_REPO:-https://github.com/$CORE_SLUG}
CACHE_SLUG=rapira-rs/benchmarks

CORE=$HOME/core
export COMPOSER_NO_INTERACTION=1

install_packages() {
  local pkgs="php-cli php-opcache ethtool curl tar diffutils python3 chrony"
  # The runtime libraries of the nightly tarballs: the rpm depends list in nfpm.yaml of the core repository.
  # The base build is a nightly tarball in every run.
  pkgs="$pkgs libpq openssl-libs libcurl libxml2 sqlite-libs oniguruma zlib"
  if [ -z "$NIGHTLY" ]; then
    pkgs="$pkgs clang clang-devel gcc make cmake git perf"
  fi
  if [ "$WITH_GRPC" = 1 ]; then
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

# record_version NAME TEXT stores one version line in $BENCH/versions.json.
record_version() {
  python3 "$HELPER" record-version "$BENCH/versions.json" "$1" "$2"
}

# write_meta ROLE DIR REF SHA VERSION BUILD ASSET RUSTFLAGS writes the ROLE record, new or base, to $BENCH/meta.json.
write_meta() {
  python3 "$HELPER" write-meta "$BENCH/meta.json" "$@"
}

# find_asset SLUG TAG SHA7 [PHP_MINOR] prints the version, the tarball name, and the checksum file name
# of the linux x86_64 tarball of SHA7 on the release TAG of SLUG.
find_asset() {
  python3 "$HELPER" find-asset "$@"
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
    echo "ERROR: $dir/bin/rapira has missing libraries" >&2
    exit 1
  fi
}

# record_asset_php DIR ASSET KEY overrides bundled PHP 8.6.0 with the server-built ZTS PHP 8.6 library
# and writes the effective PHP version to $BENCH/versions.json under KEY.
record_asset_php() {
  local dir=$1 asset=$2 key=$3 php_ver
  php_ver=$(cat "$dir/share/php/PHP_VERSION.txt")
  if [ "$php_ver" = "8.6.0" ]; then
    # PHP 8.6.0 lacks php/php-src@36c6d1f500f7ec477f6eae0b0f5c46b041d82347, so multi-worker OPcache
    # startup fails in check_opcache. Replace the bundled lib/rapira directory with the server-built
    # PHP-8.6 ZTS libphp.so until PHP 8.6.1 ships in nightly tarballs (rapira-rs/rapira#341).
    ensure_php_zts
    rm -rf "$dir/lib/rapira"
    install -d "$dir/lib/rapira"
    ln -s "$PHP_ZTS_PREFIX/lib/libphp.so" "$dir/lib/rapira/libphp.so"
    if ldd "$dir/bin/rapira" 2>/dev/null | grep -F 'not found'; then
      echo "ERROR: $dir/bin/rapira has missing libraries after PHP 8.6 ZTS override" >&2
      exit 1
    fi
    php_ver=$("$PHP_ZTS_PREFIX/bin/php" -r 'echo PHP_VERSION;')
    record_version "$key" "PHP $php_ver (php-src@${PHP_SRC_COMMIT:0:7}, $asset)"
  else
    # The binary loads the libphp of the asset.
    record_version "$key" "PHP $php_ver ($asset)"
  fi
}

install_nightly() {
  local resolved sha version asset sums
  local dir=$BENCH/rapira/$NIGHTLY
  if [ -n "$NIGHTLY_DIR" ]; then
    resolved=$(python3 "$HELPER" read-capture "$NIGHTLY_DIR/nightly.json")
    read -r sha version asset sums <<<"$resolved"
  else
    # The core Nightly workflow moves the tag and removes the older assets.
    sha=$(curl -fsSL --retry 3 -H "Accept: application/vnd.github+json" "https://api.github.com/repos/$CORE_SLUG/git/ref/tags/nightly" |
      python3 "$HELPER" json-get - object sha)
  fi
  case "$sha" in
  "$NIGHTLY"*) ;;
  *)
    echo "ERROR: the nightly build is at ${sha:0:7}, not $NIGHTLY; rerun with NIGHTLY=${sha:0:7}" >&2
    exit 1
    ;;
  esac
  if [ -z "$NIGHTLY_DIR" ]; then
    resolved=$(find_asset "$CORE_SLUG" nightly "$NIGHTLY" 8.6)
    read -r version asset sums <<<"$resolved"
  fi
  install_asset "$dir" "https://github.com/$CORE_SLUG/releases/download/nightly" "$asset" "$sums" "$NIGHTLY_DIR"
  record_asset_php "$dir" "$asset" php
  write_meta new "$dir" nightly "$sha" "$version" nightly "$asset" ""
}

# install_base installs the BASE tarball under base-<sha7>, so the two builds have separate binaries also when BASE equals NIGHTLY.
install_base() {
  local resolved sha version asset sums
  local dir=$BENCH/rapira/base-$BASE
  if [ -n "$BASE_DIR" ]; then
    resolved=$(python3 "$HELPER" read-capture "$BASE_DIR/base.json")
    read -r sha version asset sums <<<"$resolved"
    case "$sha" in
    "$BASE"*) ;;
    *)
      echo "ERROR: the captured base build is at ${sha:0:7}, not $BASE" >&2
      exit 1
      ;;
    esac
  else
    # The binaries release keeps the nightly tarballs and the checksum files under their core names.
    resolved=$(find_asset "$CACHE_SLUG" binaries "$BASE")
    read -r version asset sums <<<"$resolved"
    sha=$(curl -fsSL --retry 3 -H "Accept: application/vnd.github+json" "https://api.github.com/repos/$CORE_SLUG/commits/$BASE" |
      python3 "$HELPER" json-get - sha)
  fi
  install_asset "$dir" "https://github.com/$CACHE_SLUG/releases/download/binaries" "$asset" "$sums" "$BASE_DIR"
  record_asset_php "$dir" "$asset" php_base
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

# build_one DIR SHA RUSTFLAGS [PGO_JSON] [PGO_SHA256] builds rapira at SHA into DIR/bin/rapira and skips a matching build.
build_one() {
  local dir=$1 sha=$2 rustflags=$3 pgo_json=${4:-} pgo_sha256=${5:-}
  local marker=$dir/build.marker
  if [ -f "$marker" ] && [ "$(cat "$marker")" = "$sha|$PHP_SRC_COMMIT|$rustflags|$pgo_sha256" ] && [ -x "$dir/bin/rapira" ]; then
    if [ -n "$pgo_json" ]; then
      install -d "$dir/share/rapira"
      install -m 0644 "$pgo_json" "$dir/share/rapira/pgo.json"
    else
      rm -f "$dir/share/rapira/pgo.json"
    fi
    echo "==> $dir already built at $sha"
    return 0
  fi
  echo "==> build $dir at $sha"
  build_rapira "$CORE" "$dir" "$rustflags" "$pgo_json"
  echo "$sha|$PHP_SRC_COMMIT|$rustflags|$pgo_sha256" >"$marker"
}

build_server() {
  local root_kb sha sha7 version rustflags pgo_resolved pgo_profdata pgo_json pgo_sha256
  rustflags=$(rapira_rustflags)
  root_kb=$(df -Pk / | awk 'NR==2 {print $2}')
  if [ "$root_kb" -lt $((30 * 1024 * 1024)) ]; then
    echo "ERROR: root filesystem is $((root_kb / 1024 / 1024)) GiB; expected >= 30 GiB" >&2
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
  sha=$(resolve_ref "$REF")
  sha7=$(git -C "$CORE" rev-parse --short=7 "$sha")
  git -C "$CORE" checkout -q "$sha"
  pgo_resolved=$(resolve_pgo "$CORE" "$HOME/pgo-cache")
  ensure_php_zts
  pgo_profdata=""
  pgo_json=""
  pgo_sha256=""
  if [ -n "$pgo_resolved" ]; then
    IFS=$'\t' read -r pgo_profdata pgo_json <<<"$pgo_resolved"
    rustflags="$rustflags -Cprofile-use=$pgo_profdata -Cllvm-args=-disable-vp"
    pgo_sha256=$(python3 "$HELPER" json-get "$pgo_json" profdata_sha256)
  fi
  build_one "$BENCH/rapira/$sha7" "$sha" "$rustflags" "$pgo_json" "$pgo_sha256"
  version=$(git -C "$CORE" describe --tags --always "$sha")
  record_version php "$("$PHP_ZTS_PREFIX/bin/php" -v | sed -n 1p)"
  write_meta new "$BENCH/rapira/$sha7" "$REF" "$sha" "$version" server "" "$rustflags"
}

install_grpc_runtime() {
  local dir=$BENCH/apps/grpc
  rm -rf "$dir"
  install -d "$dir"
  install -m 0644 "$RIG/apps/grpc/composer.json" "$RIG/apps/grpc/composer.lock" "$dir/"
  # Composer runs on system PHP and requires extensions from /etc/php.d.
  env -u PHPRC -u PHP_INI_SCAN_DIR composer --working-dir="$dir" install --no-dev --no-progress
  record_version protobuf "$(python3 "$HELPER" protobuf-version "$dir/composer.lock")"
}

main() {
  if [ -z "$NIGHTLY" ] && [ -z "$REF" ]; then
    die "set NIGHTLY=<sha7> or REF=<branch, tag, sha, or pr/N>"
  fi
  if [ -z "$BASE" ]; then
    die "set BASE=<sha7> of a build on the binaries release"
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
  # box/lib.sh exports PHPRC=$BENCH/php.ini and PHP_INI_SCAN_DIR="", so PHP loads only $BENCH/php.ini.
  local ini
  ini=$(php -r 'echo ini_get("opcache.enable_cli"), " ", ini_get("opcache.validate_timestamps"), " ", ini_get("opcache.memory_consumption"), " ", ini_get("display_errors");')
  if [ "$ini" != "1 0 256 0" ]; then
    die "effective php.ini values are $ini, expected 1 0 256 0"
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

  if [ "$WITH_GRPC" = 1 ]; then
    echo "==> grpc runtime"
    install_grpc_runtime
  fi
  echo "==> server provisioned: with_grpc=$WITH_GRPC"
  python3 "$HELPER" print-meta "$BENCH/meta.json"
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  main "$@"
fi
