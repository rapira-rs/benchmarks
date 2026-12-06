#!/usr/bin/env bash
# target.sh start TAG PROCS BINARY_DIR MODE ENTRY [CONFIG_TPL]
# target.sh stop|probe|mem|log TAG
# Starts, stops, and inspects one Rapira target.
# MODE is worker, classic, dispatcher, or grpc. CONFIG_TPL defaults to the HTTP template.
set -euo pipefail
# shellcheck source=box/lib.sh
. "$(dirname "$0")/lib.sh"

cmd=${1:?start|stop|probe|mem|log}
tag=${2:?tag}

start() {
  local procs=${1:?processes} bindir=${2:?binary dir} mode=$3 entry tpl=${5:-servers/rapira/http.toml.tpl}
  local bin=$bindir/bin/rapira toml=$BENCH/run/$tag.toml pool_key=processes
  entry=$(expand_path "$4")
  case "$mode" in
  worker | classic | dispatcher) ;;
  grpc) tpl=${5:-servers/rapira/grpc.toml.tpl} ;;
  *) die "unknown rapira mode $mode" ;;
  esac
  tpl=$(rig_path "$tpl")
  [ -x "$bin" ] || die "$bin is missing; provision the server"
  [ -f "$entry" ] || die "$entry is missing"
  [ -f "$tpl" ] || die "$tpl is missing"
  if rapira_is_zts "$bin"; then
    pool_key=workers
  fi
  ensure_port_free
  render "$tpl" "$toml" "LISTEN=:$PORT" "ENTRY=$entry" "MODE=$mode" "POOL_KEY=$pool_key" "PROCS=$procs" "ROOT=$RIG/apps/hello" "RIG=$RIG" "DB_HOST=${DB_HOST:-127.0.0.1}" "OTEL_ENDPOINT=http://127.0.0.1:$OTEL_SINK_PORT"
  if grep -q '@@OTEL_ENDPOINT@@' "$tpl"; then
    start_otel_sink "$tag"
  fi
  launch rapira "$tag" "$bin" serve "$toml"
  wait_listener "$tag" "$bin"
  if [ "$mode" = grpc ]; then
    wait_grpc_answer "$tag"
  else
    wait_answer "$tag"
  fi
  verify_workers "$tag" "$pid" "$procs" rapira "$pool_key"
  echo "pid=$pid"
  echo "config=$toml"
}

case "$cmd" in
start)
  shift 2
  start "$@"
  ;;
stop)
  # rapira drains on INT and flushes pending OTel spans before the sink stops.
  stop_ok=1
  port_ok=1
  if stop_pid rapira "$tag" INT 45; then
    wait_port_free 20 || port_ok=0
  else
    stop_ok=0
  fi
  stop_otel_sink "$tag" || exit 1
  [ "$stop_ok" = 1 ] || exit 1
  [ "$port_ok" = 1 ] || die "$tag: :$PORT is busy after the stop"
  ;;
probe)
  # The worker ids: child pids for NTS builds, or rapira-{http,grpc}-* thread ids for ZTS builds.
  use_threads=0
  if [ -f "$BENCH/run/$tag.toml" ] && grep -q '^workers = ' "$BENCH/run/$tag.toml"; then
    use_threads=1
  fi
  for file in "$BENCH/run/$tag".*.pid; do
    [ -f "$file" ] || continue
    if [ "$use_threads" = 1 ]; then
      worker_tids "$(cat "$file")" || true
    else
      pgrep -P "$(cat "$file")" || true
    fi
  done | sort -n | tr '\n' ' ' | sed 's/ $//'
  echo
  log_bytes "$tag"
  ;;
mem)
  printf '%s %s\n' "$(rss_kb "$tag")" "$(pss_kb "$tag")"
  ;;
log)
  { cat "$BENCH/log/$tag".*.log 2>/dev/null || true; } | { grep -E 'WARN|ERROR' || true; }
  ;;
*)
  die "unknown command $cmd"
  ;;
esac
