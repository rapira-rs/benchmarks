#!/usr/bin/env bash
# probe.sh URL EXPECT_FILE PROTO [BODY_FILE]
# Fetches URL once and compares the body with EXPECT_FILE byte for byte. PROTO is http1 or grpc.
# A relative file is under the staged rig.
# Exits 0 on a match. For gRPC, the final status trailer must be 0.
# Exits 1 on a request error or a mismatch. A mismatch prints the first differing byte on stderr.
set -euo pipefail
# shellcheck source=box/lib.sh
. "$(dirname "$0")/lib.sh"

url=${1:?url}
expect=$(rig_path "${2:?expect file}")
proto=${3:?http1|grpc}
body=${4:-}

opts=(-s -f -m 5)
case "$proto" in
http1) opts+=(--http1.1) ;;
grpc) opts+=(--http2-prior-knowledge -X POST -H 'content-type: application/grpc' -H 'te: trailers' -H 'grpc-accept-encoding: identity') ;;
*) die "unknown proto $proto" ;;
esac
if [ -n "$body" ]; then
  opts+=(--data-binary "@$(rig_path "$body")")
fi

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
curl "${opts[@]}" --dump-header "$tmp/headers" -o "$tmp/body" "$url" || die "curl failed for $url"
cmp "$expect" "$tmp/body" >&2 || exit 1
if [ "$proto" = grpc ]; then
  # gRPC requires status in trailers: https://raw.githubusercontent.com/grpc/grpc/master/doc/PROTOCOL-HTTP2.md
  awk '
    /^HTTP\// { trailers = 0; status = ""; next }
    /^\r?$/ { trailers = 1; next }
    trailers && /^grpc-status:/ { status = $0 }
    END { exit (status !~ /^grpc-status: 0\r?$/) }
  ' "$tmp/headers" || die "missing or nonzero final grpc-status for $url"
fi
