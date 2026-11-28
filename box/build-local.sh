#!/usr/bin/env bash
# Build the tree that `make sync` staged in ~/core-sync and install it as the
# new build of the next bench run. The base build stays.
set -euo pipefail
# shellcheck source=box/lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

SRC=$HOME/core-sync
DEST=$BENCH/rapira/local

if [ ! -d "$SRC" ]; then
  die "$SRC missing; run 'make sync'"
fi
if [ ! -f "$HOME/.cargo/env" ]; then
  die "the server has no Rust toolchain; provision the rig with REF=<ref> before 'make sync'"
fi
# shellcheck disable=SC1091
. "$HOME/.cargo/env"

rustflags=$(rapira_rustflags)
build_rapira "$SRC" "$DEST" "$rustflags"
# The driver reads the install directory of the new build from "dir" of the new record in $BENCH/meta.json.
python3 "$HELPER" write-meta "$BENCH/meta.json" new "$DEST" local local local server "" "$rustflags"

echo "==> rapira rebuilt from the synced tree into $DEST"
