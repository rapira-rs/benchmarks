#!/usr/bin/env bash
# probe.sh URL EXPECT_FILE PROTO [BODY_FILE]
# probe.sh manifest BASE_URL PROBES_TOML
# Fetches one URL (or every entry in PROBES_TOML) and compares the body with EXPECT_FILE byte for byte.
# PROTO is http1 or grpc. A relative file is under the staged rig.
# Exits 0 on a match. For gRPC, the final status trailer must be 0.
# For compressed manifest probes, verifies the Content-Encoding response header and compares decompressed bytes.
# Exits 1 on a request error or a mismatch. A mismatch prints the first differing byte on stderr.
set -euo pipefail
# shellcheck source=box/lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

check_http_200() {
  local headers=$1 url=$2
  awk '
    /^HTTP\// { code = $2 }
    END { exit (code != "200") }
  ' "$headers" || die "expected HTTP 200 for $url"
}

check_content_encoding() {
  local headers=$1 want=$2 url=$3
  awk -v want="$want" '
    /^HTTP\// { found = 0; next }
    {
      line = tolower($0)
      sub(/\r$/, "", line)
      if (line ~ /^content-encoding:[ \t]*/) {
        sub(/^content-encoding:[ \t]*/, "", line)
        sub(/[ \t]+$/, "", line)
        if (line == want) found = 1
      }
    }
    END { exit !found }
  ' "$headers" || die "missing or wrong content-encoding for $url (expected $want)"
}

probe_one() {
  local url=$1 expect_rel=$2 proto=$3 body=${4:-} method=${5:-} content_type=${6:-} encoding=${7:-}
  local expect
  expect=$(rig_path "$expect_rel")
  local opts=(-sS -f -m 5)
  case "$proto" in
  http1) opts+=(--http1.1) ;;
  grpc) opts+=(--http2-prior-knowledge -X POST -H 'content-type: application/grpc' -H 'te: trailers' -H 'grpc-accept-encoding: identity') ;;
  *) die "unknown proto $proto" ;;
  esac
  if [ -n "$method" ]; then
    opts+=(-X "$method")
  fi
  if [ -n "$content_type" ]; then
    opts+=(-H "Content-Type: $content_type")
  fi
  if [ -n "$encoding" ]; then
    opts+=(-H "Accept-Encoding: $encoding")
  fi
  if [ -n "$body" ]; then
    opts+=(--data-binary "@$(rig_path "$body")")
  fi
  rm -f "$tmp/headers" "$tmp/body" "$tmp/plain"
  curl "${opts[@]}" --dump-header "$tmp/headers" -o "$tmp/body" "$url" || die "curl failed for $url"
  check_http_200 "$tmp/headers" "$url"
  local actual=$tmp/body
  if [ -n "$encoding" ]; then
    check_content_encoding "$tmp/headers" "$encoding" "$url"
    python3 "$HELPER" decompress "$encoding" "$tmp/body" "$tmp/plain" || die "decompress $encoding failed for $url"
    actual=$tmp/plain
  fi
  cmp "$expect" "$actual" >&2 || exit 1
  if [ "$proto" = grpc ]; then
    # gRPC requires status in trailers: https://raw.githubusercontent.com/grpc/grpc/master/doc/PROTOCOL-HTTP2.md
    awk '
      /^HTTP\// { trailers = 0; st = ""; next }
      /^\r?$/ { trailers = 1; next }
      trailers && tolower($0) ~ /^grpc-status:/ { st = tolower($0) }
      END { exit (st !~ /^grpc-status:[ \t]*0[ \t]*\r?$/) }
    ' "$tmp/headers" || die "missing or nonzero final grpc-status for $url"
  fi
}

if [ "${1:-}" = manifest ]; then
  base_url=${2:?base url}
  manifest=$(rig_path "${3:?probes manifest}")
  python3 "$HELPER" probe-list "$manifest" >"$tmp/probes"
  while IFS= read -r -d '' method &&
    IFS= read -r -d '' path &&
    IFS= read -r -d '' expect &&
    IFS= read -r -d '' body &&
    IFS= read -r -d '' content_type &&
    IFS= read -r -d '' encoding; do
    probe_one "$base_url$path" "$expect" http1 "$body" "$method" "$content_type" "$encoding"
  done <"$tmp/probes"
else
  url=${1:?url}
  expect=${2:?expect file}
  proto=${3:?http1|grpc}
  body=${4:-}
  probe_one "$url" "$expect" "$proto" "$body"
fi
