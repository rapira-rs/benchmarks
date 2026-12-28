#!/usr/bin/env bash
# target.sh start TAG PROCS BINARY_DIR MODE ENTRY [CONFIG_TPL]
# target.sh stop|probe|mem|log TAG
# Starts, stops, and inspects one Rapira target.
# MODE is worker, classic, dispatcher, or grpc. CONFIG_TPL defaults to the HTTP template.
set -euo pipefail
# shellcheck source=box/lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

cmd=${1:?start|stop|probe|mem|log}
tag=${2:?tag}

start() {
  local procs=${1:?processes} bindir=${2:?binary dir} mode=${3:?mode} entry_arg=${4:?entry} tpl=${5:-servers/rapira/http.toml.tpl}
  local bin=$bindir/bin/rapira toml=$BENCH/run/$tag.toml entry
  entry=$(expand_path "$entry_arg")
  case "$mode" in
  worker | classic | dispatcher) ;;
  grpc) tpl=${5:-servers/rapira/grpc.toml.tpl} ;;
  *) die "unknown rapira mode $mode" ;;
  esac
  tpl=$(rig_path "$tpl")
  [ -x "$bin" ] || die "$bin is missing; provision the server"
  [ -f "$entry" ] || die "$entry is missing"
  [ -f "$tpl" ] || die "$tpl is missing"
  ensure_port_free
  render "$tpl" "$toml" "LISTEN=:$PORT" "ENTRY=$entry" "MODE=$mode" "PROCS=$procs" "ROOT=$RIG/apps/hello" "RIG=$RIG" "DB_HOST=${DB_HOST:-127.0.0.1}" "OTEL_ENDPOINT=http://127.0.0.1:$OTEL_SINK_PORT"
  if python3 "$HELPER" has-otel "$toml"; then
    start_otel_sink "$tag"
    if [ "${OTEL_TRACES_SAMPLER:-}" = "always_on" ]; then
      : >"$BENCH/run/otel-expect-spans-$tag"
    fi
  fi
  launch rapira "$tag" "$bin" serve "$toml"
  wait_listener "$tag" "$pid" "$bin"
  if [ "$mode" = grpc ]; then
    wait_grpc_answer "$tag" "$pid"
  else
    wait_answer "$tag" "$pid"
  fi
  verify_workers "$tag" "$pid" "$procs" rapira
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
  expect_marker=$BENCH/run/otel-expect-spans-$tag
  if [ -f "$expect_marker" ]; then
    rm -f "$expect_marker"
    sink_log=$BENCH/log/otel-sink-$tag.log
    posts=0
    if [ -f "$sink_log" ]; then
      posts=$(awk -F'[ =]+' '$1 == "posts" { val = $2 } END { print val + 0 }' "$sink_log")
    fi
    if [ "$stop_ok" = 1 ] && [ "$posts" -le 0 ]; then
      die "$tag: always_on OTel sink recorded 0 export POSTs"
    fi
  fi
  [ "$stop_ok" = 1 ] || exit 1
  [ "$port_ok" = 1 ] || die "$tag: :$PORT is busy after the stop"
  ;;
probe)
  for file in "$BENCH/run/$tag".*.pid; do
    target_pid=$(read_pid_file "$file") || continue
    worker_tids "$target_pid" || true
  done | sort -n | tr '\n' ' ' | sed 's/ $//'
  echo
  log_bytes "$tag"
  ;;
mem)
  printf '%s %s\n' "$(rss_kb "$tag")" "$(pss_kb "$tag")"
  ;;
log)
  { cat "$BENCH/log/$tag".*.log 2>/dev/null || true; } |
    { grep -E '(^|[[:space:]])(WARN|ERROR)([[:space:]:]|$)|PHP (Warning|Notice|Fatal error|Parse error|Recoverable fatal error|Deprecated):' || true; }
  ;;
*)
  die "unknown command $cmd"
  ;;
esac
