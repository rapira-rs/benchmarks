#!/usr/bin/env bash
# Shared helpers of the box scripts. The scripts source this file.

BENCH=${BENCH:-/opt/bench}
RIG=${RIG:-$HOME/bench-rig}
HELPER=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/helper.py
# The one place of the target port on the boxes.
PORT=8080
OTEL_SINK_PORT=${OTEL_SINK_PORT:-4318}
# Every PHP process loads only the shared php.ini (PHP_INI_SCAN_DIR="" disables /etc/php.d overrides).
# The gRPC entry loads the protobuf runtime from GRPC_VENDOR.
export PHPRC=$BENCH/php.ini
export PHP_INI_SCAN_DIR=""
export GRPC_VENDOR=$BENCH/apps/grpc/vendor

die() {
  echo "ERROR: $*" >&2
  exit 1
}

# expand_path TEXT replaces the @RIG@ token of the target registry.
expand_path() {
  local text=$1
  text=${text//@RIG@/$RIG}
  printf '%s\n' "$text"
}

# rig_path PATH expands the tokens of PATH and makes a relative PATH absolute under the staged rig.
rig_path() {
  local path
  path=$(expand_path "$1")
  case "$path" in
  /*) printf '%s\n' "$path" ;;
  *) printf '%s\n' "$RIG/$path" ;;
  esac
}

# render TEMPLATE OUTPUT NAME=VALUE... writes TEMPLATE to OUTPUT with each @@NAME@@ replaced by
# VALUE. It fails when a placeholder stays in the output.
render() {
  python3 "$HELPER" render "$@"
}

# The loaders start each stage at a shared wall-clock time, so every box needs a synchronized clock.
check_clock() {
  sudo systemctl enable --now chronyd
  if ! chronyc waitsync 60 0.01 0 1 >/dev/null; then
    echo "ERROR: chrony is not synchronized after 60 s" >&2
    chronyc tracking >&2
    exit 1
  fi
  if ! chronyc tracking | grep -q '^Leap status *: Normal$'; then
    echo "ERROR: the chrony leap status is not Normal" >&2
    chronyc tracking >&2
    exit 1
  fi
}

# rapira_rustflags prints RUSTFLAGS for a server build. FRAME_POINTERS=1 adds frame pointers for perf.
# rapira uses the io-uring feature of Tokio: https://docs.rs/tokio/latest/tokio/#unstable-features
rapira_rustflags() {
  local flags="--cfg tokio_unstable"
  if [ "${FRAME_POINTERS:-0}" = 1 ]; then
    flags="$flags -C force-frame-pointers=yes"
  fi
  printf '%s\n' "$flags"
}

# Minimal PHP 8.6 ZTS embed build used for server REF, make sync, and PGO builds.
PHP_ZTS_PREFIX=$BENCH/php-8.6-zts
PHP_ZTS_VERSION=8.6.1
PHP_ZTS_SHA256=32684d9c10e9a412d7eec42697010f08eeef7fa225f28fef20fda95740c24018

# ensure_php_zts builds minimal ZTS PHP 8.6 embed into $PHP_ZTS_PREFIX when not already cached.
ensure_php_zts() {
  local marker=$PHP_ZTS_PREFIX/build.marker marker_val="$PHP_ZTS_VERSION|pdo_pgsql|pgsql" src=$HOME/php-src-build
  local tarball=$src/php-$PHP_ZTS_VERSION.tar.gz
  if [ -f "$marker" ] && [ "$(cat "$marker")" = "$marker_val" ] &&
    [ -x "$PHP_ZTS_PREFIX/bin/php-config" ] && [ -f "$PHP_ZTS_PREFIX/lib/libphp.so" ]; then
    return 0
  fi
  echo "==> build PHP $PHP_ZTS_VERSION ZTS"
  if command -v dnf >/dev/null 2>&1; then
    sudo dnf -y install gcc make pkgconf-pkg-config curl tar gzip libpq-devel
  fi
  rm -rf "$src" "$PHP_ZTS_PREFIX"
  install -d "$src" "$PHP_ZTS_PREFIX"
  curl -fsSL --retry 3 "https://www.php.net/distributions/php-$PHP_ZTS_VERSION.tar.gz" -o "$tarball"
  printf '%s  %s\n' "$PHP_ZTS_SHA256" "$tarball" | sha256sum -c -
  tar -xzf "$tarball" -C "$src" --strip-components=1
  rm -f "$tarball"
  (
    cd "$src" || exit 1
    CFLAGS="-O2" ./configure \
      --prefix="$PHP_ZTS_PREFIX" \
      --enable-embed=shared \
      --enable-zts \
      --disable-zend-signals \
      --disable-all \
      --disable-cgi \
      --disable-phpdbg \
      --without-pear \
      --enable-session \
      --enable-pdo \
      --with-pdo-pgsql \
      --with-pgsql \
      --with-pcre-jit
    make -j"$(nproc)"
    make install
  )
  rm -rf "$src"
  "$PHP_ZTS_PREFIX/bin/php" -d opcache.enable=1 -d opcache.enable_cli=1 -r \
    'exit((bool) PHP_ZTS && extension_loaded("Zend OPcache") && extension_loaded("pdo_pgsql") && extension_loaded("pgsql") && PHP_VERSION_ID >= 80601 ? 0 : 1);' ||
    die "built ZTS PHP in $PHP_ZTS_PREFIX failed verification"
  echo "$marker_val" >"$marker"
}

# host_triple SRC prints the rustc host target triple selected by SRC's toolchain.
host_triple() {
  local src=$1 triple
  triple=$(cd "$src" && rustc -vV | awk '/^host:/ { print $2 }')
  [ -n "$triple" ] || die "rustc -vV did not report host target"
  printf '%s\n' "$triple"
}

# resolve_pgo SRC OUT_ROOT prints "<abs_profdata>\t<abs_provenance_json>" when PGO is enabled, or empty when PGO=0.
# Runs rustc -vV inside SRC so rust-toolchain.toml selects the matching compiler version.
resolve_pgo() {
  local src=$1 out_root=$2 pgo=${PGO:-1} profile=${PGO_PROFILE:-} rustc_vv triple
  case "$pgo" in
  0)
    [ -z "$profile" ] || die "PGO_PROFILE cannot be set when PGO=0"
    return 0
    ;;
  1) ;;
  *) die "PGO must be 0 or 1, got '$pgo'" ;;
  esac
  rustc_vv=$(cd "$src" && rustc -vV)
  triple=$(printf '%s\n' "$rustc_vv" | awk '/^host:/ { print $2 }')
  [ -n "$triple" ] || die "rustc -vV did not report host target"
  if [ -n "$profile" ]; then
    case "$profile" in
    /*) ;;
    *) profile="$PWD/$profile" ;;
    esac
    [ -f "$profile" ] || die "PGO_PROFILE $profile does not exist"
    python3 "$HELPER" pgo-provenance "$profile" "$triple" "$rustc_vv" "$out_root/local-provenance.json"
  else
    python3 "$HELPER" fetch-pgo "$out_root" "$triple" "$rustc_vv" "${PGO_INDEX_URL:-}" "${PGO_RELEASE_BASE_URL:-}"
  fi
}

# build_rapira SRC DEST RUSTFLAGS [PGO_JSON] builds rapira from SRC into DEST/bin/rapira.
build_rapira() {
  local src=$1 dest=$2 rustflags=$3 pgo_json=${4:-} triple
  ensure_php_zts
  triple=$(host_triple "$src")
  rustflags="$rustflags -C link-arg=-Wl,-rpath,$PHP_ZTS_PREFIX/lib"
  # --target keeps -Cprofile-use and release RUSTFLAGS out of build.rs and proc-macros.
  (cd "$src" && env \
    RUSTFLAGS="$rustflags" \
    CARGO_PROFILE_RELEASE_DEBUG=line-tables-only \
    PHP_CONFIG="$PHP_ZTS_PREFIX/bin/php-config" \
    CARGO_TARGET_DIR="$HOME/core-target" \
    cargo build --release --locked --bin rapira --target "$triple")
  install -d "$dest/bin"
  install -m 0755 "$HOME/core-target/$triple/release/rapira" "$dest/bin/rapira"
  if [ -n "$pgo_json" ]; then
    install -d "$dest/share/rapira"
    install -m 0644 "$pgo_json" "$dest/share/rapira/pgo.json"
  else
    rm -f "$dest/share/rapira/pgo.json"
  fi
}

port_busy() {
  local port=${1:-$PORT}
  ss -HltnO "sport = :$port" | grep -q .
}

ensure_port_free() {
  local port=${1:-$PORT}
  if port_busy "$port"; then
    ss -Hltnp "sport = :$port" >&2 || true
    die ":$port is busy"
  fi
}

# wait_port_free SECONDS [PORT] waits until nothing listens on :PORT.
wait_port_free() {
  local seconds=$1 port=${2:-$PORT}
  for _ in $(seq 1 $((seconds * 2))); do
    port_busy "$port" || return 0
    sleep 0.5
  done
  return 1
}

# pids_of TAG prints each pid of the pid files of TAG and the children of that pid, sorted.
pids_of() {
  local file pid
  for file in "$BENCH/run/$1".*.pid; do
    [ -f "$file" ] || continue
    pid=$(cat "$file")
    echo "$pid"
    pgrep -P "$pid" || true
  done | sort -n
}

# log_bytes TAG prints the total size of the logs of TAG.
log_bytes() {
  { cat "$BENCH/log/$1".*.log 2>/dev/null || true; } | wc -c
}

# rss_kb TAG prints the sum of the resident set size in KiB of the processes of TAG.
# https://docs.kernel.org/filesystems/proc.html#process-specific-subdirectories
rss_kb() {
  local pid
  for pid in $(pids_of "$1"); do
    cat "/proc/$pid/status" 2>/dev/null || true
  done | awk '/^VmRSS:/ { kb += $2 } END { print kb + 0 }'
}

# pss_kb TAG prints the sum of the proportional set size in KiB of the processes of TAG.
# https://docs.kernel.org/filesystems/proc.html#process-specific-subdirectories
pss_kb() {
  local pid
  for pid in $(pids_of "$1"); do
    cat "/proc/$pid/smaps_rollup" 2>/dev/null || true
  done | awk '/^Pss:/ { kb += $2 } END { print kb + 0 }'
}

# fail TAG MESSAGE prints the last log lines of TAG and then the error, kills the processes of TAG,
# removes its pid files, and exits 1.
fail() {
  local tag=$1 file sink_log
  shift
  for file in "$BENCH/log/$tag".*.log; do
    [ -f "$file" ] && tail -5 "$file" >&2
  done
  sink_log=$BENCH/log/otel-sink-$tag.log
  [ -f "$sink_log" ] && tail -5 "$sink_log" >&2
  echo "ERROR: $tag: $*" >&2
  # shellcheck disable=SC2046
  kill -KILL $(pids_of "$tag") 2>/dev/null || true
  stop_otel_sink "$tag" || true
  # The kernel frees the port a moment after the kill.
  wait_port_free 10 || true
  rm -f "$BENCH/run/$tag".*.pid
  exit 1
}

# start_otel_sink TAG starts the local OTLP HTTP/1.1 sink for TAG on 127.0.0.1:$OTEL_SINK_PORT.
# Uses separate pid and log prefixes so pids_of, probe, mem, and log read only Rapira processes.
start_otel_sink() {
  local tag=$1 pid_file log_file sink_pid
  pid_file=$BENCH/run/otel-sink-$tag.pid
  log_file=$BENCH/log/otel-sink-$tag.log
  ensure_port_free "$OTEL_SINK_PORT"
  (
    cd "$BENCH/run" || exit 1
    exec nohup python3 "$RIG/box/otel-sink.py" 127.0.0.1 "$OTEL_SINK_PORT"
  ) </dev/null >"$log_file" 2>&1 &
  sink_pid=$!
  echo "$sink_pid" >"$pid_file"
  for _ in $(seq 1 20); do
    if curl -sf -o /dev/null -m 1 "http://127.0.0.1:$OTEL_SINK_PORT/healthz"; then
      return 0
    fi
    kill -0 "$sink_pid" 2>/dev/null || fail "$tag" "otel sink pid $sink_pid exited before it listened on :$OTEL_SINK_PORT"
    sleep 0.5
  done
  fail "$tag" "otel sink pid $sink_pid did not listen on :$OTEL_SINK_PORT"
}

# stop_otel_sink TAG stops the OTLP sink for TAG if running and waits for :$OTEL_SINK_PORT.
stop_otel_sink() {
  local tag=$1 pid_file sink_pid
  pid_file=$BENCH/run/otel-sink-$tag.pid
  [ -f "$pid_file" ] || return 0
  sink_pid=$(cat "$pid_file")
  kill -TERM "$sink_pid" 2>/dev/null || true
  for _ in $(seq 1 20); do
    kill -0 "$sink_pid" 2>/dev/null || break
    sleep 0.5
  done
  kill -KILL "$sink_pid" 2>/dev/null || true
  for _ in $(seq 1 10); do
    kill -0 "$sink_pid" 2>/dev/null || break
    sleep 0.5
  done
  if kill -0 "$sink_pid" 2>/dev/null; then
    echo "ERROR: $tag: otel sink pid $sink_pid is alive after KILL" >&2
    return 1
  fi
  rm -f "$pid_file"
  if ! wait_port_free 10 "$OTEL_SINK_PORT"; then
    echo "ERROR: $tag: :$OTEL_SINK_PORT is busy after stopping otel-sink" >&2
    return 1
  fi
  return 0
}

# launch NAME TAG BIN ARGS... starts BIN with ARGS in the background in $BENCH/run. It writes the
# pid to $BENCH/run/TAG.NAME.pid and the output to $BENCH/log/TAG.NAME.log, and sets pid.
launch() {
  local name=$1 tag=$2 bin=$3
  shift 3
  (
    ulimit -n 65536 2>/dev/null || true
    cd "$BENCH/run" || exit 1
    exec nohup "$bin" "$@"
  ) </dev/null >"$BENCH/log/$tag.$name.log" 2>&1 &
  pid=$!
  echo "$pid" >"$BENCH/run/$tag.$name.pid"
}

# wait_listener TAG BIN waits up to 30 s until the process of the last launch listens on :$PORT.
# It checks that the process runs BIN.
wait_listener() {
  local tag=$1 bin=$2 exe
  for _ in $(seq 1 60); do
    ss -HltnpO "sport = :$PORT" 2>/dev/null | grep -q "pid=$pid," && break
    kill -0 "$pid" 2>/dev/null || fail "$tag" "pid $pid exited before it listened on :$PORT"
    sleep 0.5
  done
  ss -HltnpO "sport = :$PORT" 2>/dev/null | grep -q "pid=$pid," || fail "$tag" "pid $pid does not listen on :$PORT"
  exe=$(readlink "/proc/$pid/exe")
  [ "$exe" = "$(readlink -f "$bin")" ] || fail "$tag" "pid $pid runs $exe, expected $bin"
}

# wait_answer TAG waits up to 30 s until 127.0.0.1:$PORT returns a 2xx response.
wait_answer() {
  local tag=$1
  local deadline=$((SECONDS + 30))
  while [ "$SECONDS" -lt "$deadline" ]; do
    curl -sf -o /dev/null -m 1 "http://127.0.0.1:$PORT/" && return 0
    sleep 0.5
  done
  fail "$tag" "no answer on :$PORT"
}

# wait_grpc_answer TAG waits up to 30 s for the expected Echo bytes and a final grpc-status: 0 trailer.
# https://raw.githubusercontent.com/grpc/grpc/master/doc/PROTOCOL-HTTP2.md
wait_grpc_answer() {
  local tag=$1
  local deadline=$((SECONDS + 30))
  while [ "$SECONDS" -lt "$deadline" ]; do
    "$RIG/box/probe.sh" "http://127.0.0.1:$PORT/bench.v1.EchoService/Echo" apps/grpc/expect.grpc grpc apps/grpc/echo.grpc >/dev/null 2>&1 && return 0
    sleep 0.5
  done
  fail "$tag" "no gRPC answer on :$PORT"
}

# rapira_is_zts BIN returns 0 when BIN links TSRM (ZTS worker threads) and 1 for NTS worker processes.
rapira_is_zts() {
  grep -aFq 'php_tsrm_startup' "$1"
}

# worker_tids PID prints the sorted Linux thread IDs of Rapira PHP worker threads of PID.
# Thread names are rapira-<plugin>-<index>, for example rapira-http-0 and rapira-grpc-0.
worker_tids() {
  local pid=$1 comm tid
  for comm in "/proc/$pid"/task/*/comm; do
    [ -r "$comm" ] || continue
    case "$(cat "$comm" 2>/dev/null || true)" in
    rapira-http-[0-9]* | rapira-grpc-[0-9]*)
      tid=${comm%/comm}
      printf '%s\n' "${tid##*/}"
      ;;
    esac
  done | sort -n
}

# verify_workers TAG PARENT COUNT WHAT MODE waits up to 30 s until PARENT has COUNT workers
# (worker threads when MODE is workers, child processes when MODE is processes).
verify_workers() {
  local tag=$1 parent=$2 want=$3 what=$4 mode=${5:-processes} have=0
  for _ in $(seq 1 60); do
    kill -0 "$parent" 2>/dev/null || break
    if [ "$mode" = workers ]; then
      have=$(worker_tids "$parent" | wc -l)
    else
      have=$(pgrep -c -P "$parent" || true)
    fi
    [ "$have" -ge "$want" ] && break
    sleep 0.5
  done
  [ "$have" -eq "$want" ] || fail "$tag" "$what has $have workers, expected $want"
}

# stop_pid NAME TAG SIGNAL SECONDS sends SIGNAL to the process of $BENCH/run/TAG.NAME.pid. After
# SECONDS it kills the process and its children with KILL. It removes the pid file.
stop_pid() {
  local name=$1 tag=$2 signal=$3 seconds=$4 file pid tree
  file=$BENCH/run/$tag.$name.pid
  [ -f "$file" ] || return 0
  pid=$(cat "$file")
  tree="$pid $(pgrep -P "$pid" | tr '\n' ' ' || true)"
  kill "-$signal" "$pid" 2>/dev/null || true
  for _ in $(seq 1 $((seconds * 2))); do
    # shellcheck disable=SC2086
    kill -0 $tree 2>/dev/null || break
    sleep 0.5
  done
  # shellcheck disable=SC2086
  kill -KILL $tree 2>/dev/null || true
  for _ in $(seq 1 20); do
    # shellcheck disable=SC2086
    kill -0 $tree 2>/dev/null || break
    sleep 0.5
  done
  # shellcheck disable=SC2086
  if kill -0 $tree 2>/dev/null; then
    echo "ERROR: $tag: a process of $name is alive after KILL" >&2
    return 1
  fi
  rm -f "$file"
}
