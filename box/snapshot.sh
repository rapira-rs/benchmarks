#!/usr/bin/env bash
# Prints the counters of one stage snapshot, or a begin/end window pair:
#
#   cpu <busy> <total>
#   nic <counter_name> <value>
#   conns <established> <time_wait>
#
# cpu comes from the first line of /proc/stat: busy is user+nice+system+irq+softirq+steal,
# total is busy+idle+iowait, in clock ticks.
# nic is one line per aggregate ethtool -S counter of the default-route device whose name matches dropped or alloc_fail.
# conns counts the TCP sockets on the local port PORT, and only when PORT is given.
#
#   snapshot.sh [PORT]
#   snapshot.sh window BEGIN_EPOCH END_EPOCH [PORT]
set -euo pipefail

take_snapshot() {
  local port=${1:-} dev established time_wait
  awk '$1 == "cpu" { busy = $2 + $3 + $4 + $7 + $8 + $9; printf "cpu %d %d\n", busy, busy + $5 + $6; exit }' /proc/stat

  dev=$(ip -o route show default | awk '{ for (i = 1; i < NF; i++) if ($i == "dev" && dev == "") dev = $(i + 1) } END { print dev }')
  if [ -n "$dev" ]; then
    ethtool -S "$dev" | awk -F: '$1 ~ /(dropped|alloc_fail)/ && $1 !~ /\[/ { gsub(/[ \t]/, "", $1); gsub(/[ \t]/, "", $2); print "nic", $1, $2 }'
  fi

  if [ -n "$port" ]; then
    established=$(ss -Htn state established "( sport = :$port )" | wc -l)
    time_wait=$(ss -Htn state time-wait "( sport = :$port )" | wc -l)
    echo "conns $established $time_wait"
  fi
}

if [ "${1:-}" = window ]; then
  begin_epoch=${2:?begin epoch}
  end_epoch=${3:?end epoch}
  port=${4:-}
  helper=$(cd "$(dirname "$0")" && pwd)/helper.py
  python3 "$helper" wait-epoch "$begin_epoch" >/dev/null
  echo "# begin"
  take_snapshot "$port"
  python3 "$helper" wait-epoch "$end_epoch" >/dev/null
  echo "# end"
  take_snapshot "$port"
else
  take_snapshot "${1:-}"
fi
