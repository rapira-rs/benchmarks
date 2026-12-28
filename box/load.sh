#!/usr/bin/env bash
# Runs one load process at a shared start time for one stage.
# Prints the tool output with the RESULT line extended by the tool and late_ms fields.
#
#   load.sh wrk EPOCH THREADS CONNS WARMUP_S DURATION_S URL [SCRIPT]
#   load.sh wrk2 EPOCH RATE THREADS CONNS WARMUP_S DURATION_S URL [SCRIPT]
#   load.sh h2load EPOCH RATE THREADS CONNS STREAMS WARMUP_S DURATION_S URL BODY_FILE
#
# EPOCH is a Unix time in seconds and can have a fraction. When EPOCH has passed,
# the tool starts at once and late_ms is the delay in milliseconds.
# wrk2 runs for WARMUP_S plus DURATION_S seconds. Its RESULT line counts the whole run.
# h2load measures DURATION_S seconds after a warm-up of WARMUP_S seconds and sends
# RATE / CONNS requests per second on each connection. Its RESULT line counts the measured window.
# A relative SCRIPT or BODY_FILE is a path in the staged rig directory.
set -euo pipefail

RIG=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
HELPER=$RIG/box/helper.py

usage() {
  echo "usage: load.sh wrk EPOCH THREADS CONNS WARMUP_S DURATION_S URL [SCRIPT]" >&2
  echo "       load.sh wrk2 EPOCH RATE THREADS CONNS WARMUP_S DURATION_S URL [SCRIPT]" >&2
  echo "       load.sh h2load EPOCH RATE THREADS CONNS STREAMS WARMUP_S DURATION_S URL BODY_FILE" >&2
  exit 2
}

# rig_path FILE prints FILE with a relative path made absolute under the staged rig.
rig_path() {
  case $1 in
  /*) printf '%s\n' "$1" ;;
  *) printf '%s\n' "$RIG/$1" ;;
  esac
}

run_wrk() {
  [ $# -eq 6 ] || [ $# -eq 7 ] || usage
  local epoch=$1 threads=$2 conns=$3 warmup=$4 duration=$5 url=$6 script
  script=$(rig_path "${7:-loader/wrk2-report.lua}")
  late_ms=$(python3 "$HELPER" wait-epoch "$epoch")
  wrk -t "$threads" -c "$conns" -d "$((warmup + duration))s" --latency \
    -s "$script" "$url" >"$out" 2>&1 || true
}

run_wrk2() {
  [ $# -eq 7 ] || [ $# -eq 8 ] || usage
  local epoch=$1 rate=$2 threads=$3 conns=$4 warmup=$5 duration=$6 url=$7 script
  script=$(rig_path "${8:-loader/wrk2-report.lua}")
  late_ms=$(python3 "$HELPER" wait-epoch "$epoch")
  # The driver treats a missing RESULT line as a void, so a tool failure does not stop the script.
  wrk2 -t "$threads" -c "$conns" -d "$((warmup + duration))s" -R "$rate" --latency \
    -s "$script" "$url" >"$out" 2>&1 || true
}

run_h2load() {
  [ $# -eq 9 ] || usage
  local epoch=$1 rate=$2 threads=$3 conns=$4 streams=$5 warmup=$6 duration=$7 url=$8 body
  if [ "$conns" -lt 1 ] || [ "$rate" -lt "$conns" ] || [ $((rate % conns)) -ne 0 ]; then
    echo "ERROR: h2load rate $rate must be a positive multiple of conns $conns" >&2
    exit 2
  fi
  body=$(rig_path "$9")
  late_ms=$(python3 "$HELPER" wait-epoch "$epoch")
  # The RESULT line comes from the per-request log, so a failed h2load leaves no RESULT line.
  if h2load -t "$threads" -c "$conns" -m "$streams" --rps "$((rate / conns))" \
    --warm-up-time "$warmup" -D "$duration" -d "$body" \
    -H 'content-type: application/grpc' -H 'te: trailers' --log-file "$log" "$url" >"$out" 2>&1; then
    python3 "$RIG/loader/h2load-report.py" "$log" "$duration" >>"$out"
  fi
}

[ $# -ge 1 ] || usage
tool=$1
shift
out=$(mktemp)
log=$(mktemp)
trap 'rm -f "$out" "$log"' EXIT
late_ms=0
# The soft limit of the ssh session is the box default until the next login; 1000 connections need more.
ulimit -n 65536 2>/dev/null || true

case $tool in
wrk) run_wrk "$@" ;;
wrk2) run_wrk2 "$@" ;;
h2load) run_h2load "$@" ;;
*) usage ;;
esac
python3 "$HELPER" rewrite-result "$tool" "$late_ms" "$out"
