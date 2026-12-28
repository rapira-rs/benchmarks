#!/usr/bin/env bash
# pgo.sh build
# pgo.sh start TAG PROCS MODE ENTRY [CONFIG_TPL]
# pgo.sh merge PROTOS TARGET...
# The PGO pass of the new build in /opt/bench/meta.json:
#   build  builds the instrumented rapira into /opt/bench/rapira/pgo.
#   start  starts a target with the instrumented build through target.sh. Its processes write the counters to /opt/bench/pgo/data.
#   merge  merges the counters into /opt/bench/pgo/merged.profdata and writes /opt/bench/pgo/pgo.json.
# https://doc.rust-lang.org/rustc/profile-guided-optimization.html
set -euo pipefail
# shellcheck source=box/lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

CORE_REPO=${CORE_REPO:-https://github.com/rapira-rs/rapira}
CORE=$HOME/core
PGO=$BENCH/pgo
DEST=$BENCH/rapira/pgo
# rapira uses the io-uring feature of Tokio, which needs this cfg: https://docs.rs/tokio/latest/tokio/#unstable-features
TOKIO_FLAGS="--cfg tokio_unstable"
# Workers leave through _exit, which skips the profile write at exit. Continuous mode (%c) keeps the counters in a
# mapped file that the forked workers share. On Linux it needs counter relocation, and it does not support value profiling:
# https://clang.llvm.org/docs/UsersManual.html#cmdoption-fprofile-continuous
GENERATE_FLAGS="$TOKIO_FLAGS -Cprofile-generate=$PGO/data -Cllvm-args=-runtime-counter-relocation -Cllvm-args=-disable-vp"
PROFILE_FILE_PATTERN="$PGO/data/rapira-<tag>-%p%c.profraw"
# A build that reads a profile without value sites must also disable value profiling.
USE_FLAGS="$TOKIO_FLAGS -Cprofile-use=<absolute path>/merged.profdata -Cllvm-args=-disable-vp"

new_sha() {
  if [ -n "${PGO_SHA:-}" ]; then
    printf '%s\n' "$PGO_SHA"
  else
    python3 "$HELPER" json-get "$BENCH/meta.json" new sha
  fi
}

build() {
  local sha triple
  sha=$(new_sha)
  # The build packages of a REF build in provision-server.sh.
  if command -v dnf >/dev/null 2>&1; then
    sudo dnf -y install clang clang-devel gcc make cmake git
  fi
  ensure_php_zts
  if [ ! -x "$HOME/.cargo/bin/rustup" ] && ! command -v rustup >/dev/null 2>&1; then
    curl --proto '=https' --tlsv1.2 -fsSL https://sh.rustup.rs | sh -s -- -y --profile minimal
  fi
  load_cargo_env
  if [ ! -d "$CORE/.git" ]; then
    git clone "$CORE_REPO" "$CORE"
  fi
  git -C "$CORE" fetch origin --tags --prune --force
  git -C "$CORE" checkout -q "$sha"
  # The rust-toolchain.toml of the checkout selects the toolchain of the build, so llvm-tools must match it.
  (cd "$CORE" && rustup component add llvm-tools)
  triple=$(host_triple "$CORE")
  rm -rf "$PGO"
  install -d "$PGO/data"
  printf '%s\n' "$sha" >"$PGO/sha"
  # --target keeps the flags out of the build scripts.
  (cd "$CORE" && env \
    RUSTFLAGS="$GENERATE_FLAGS -C link-arg=-Wl,-rpath,$PHP_ZTS_PREFIX/lib" \
    PHP_CONFIG="$PHP_ZTS_PREFIX/bin/php-config" \
    CARGO_TARGET_DIR="$HOME/pgo-target" \
    cargo build --release --locked --bin rapira --target "$triple")
  install -d "$DEST/bin"
  install -m 0755 "$HOME/pgo-target/$triple/release/rapira" "$DEST/bin/rapira"
}

check_symbol() {
  local profdata=$1 symbol=$2 label=$3 counts
  counts=$("$profdata" show --counts --function="$symbol" "$PGO/merged.profdata")
  awk '/Block counts:/ { in_counts = 1 } in_counts && /[1-9]/ { found = 1; exit } in_counts && /\]/ { in_counts = 0 } END { exit !found }' <<<"$counts" ||
    die "the profile has no counts in $symbol: the $label workers wrote no counters"
}

merge() {
  local protos=${1:?protos} profdata sha triple rustc_vv php_ver php_zts profdata_ver llvm_ver
  shift
  load_cargo_env
  sha=$(cat "$PGO/sha")
  triple=$(host_triple "$CORE")
  profdata=$(cd "$CORE" && rustc --print sysroot)/lib/rustlib/$triple/bin/llvm-profdata
  compgen -G "$PGO/data/*.profraw" >/dev/null || die "no .profraw files in $PGO/data"
  "$profdata" merge -o "$PGO/merged.profdata" "$PGO"/data/*.profraw
  # Every HTTP request runs rapira_http::intake::check_request; every gRPC response runs rapira_grpc::serve::status_in_trailers.
  case ",$protos," in
  *,http1,*) check_symbol "$profdata" check_request HTTP ;;
  esac
  case ",$protos," in
  *,grpc,*) check_symbol "$profdata" status_in_trailers gRPC ;;
  esac
  rustc_vv=$(cd "$CORE" && rustc -vV)
  php_ver=$("$PHP_ZTS_PREFIX/bin/php" -v | sed -n 1p)
  php_zts=$("$PHP_ZTS_PREFIX/bin/php" -r 'echo (int) PHP_ZTS;')
  profdata_ver=$("$profdata" --version)
  llvm_ver=$(grep -m1 -o 'LLVM version .*' <<<"$profdata_ver")
  python3 "$HELPER" write-pgo "$PGO/pgo.json" "$PGO/merged.profdata" "$sha" "$triple" \
    "$rustc_vv" "$llvm_ver" \
    "$php_ver" "$php_zts" "$GENERATE_FLAGS" "$PROFILE_FILE_PATTERN" "$USE_FLAGS" "$@"
}

cmd=${1:?build|start|merge}
shift
case "$cmd" in
build) build ;;
start)
  tag=${1:?tag}
  LLVM_PROFILE_FILE="$PGO/data/rapira-${tag}-%p%c.profraw" exec bash "$(dirname "${BASH_SOURCE[0]}")/target.sh" start "$tag" "${2:?processes}" "$DEST" "${@:3}"
  ;;
merge) merge "$@" ;;
*) die "unknown command $cmd" ;;
esac
