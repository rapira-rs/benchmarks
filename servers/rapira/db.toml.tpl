# rapira.toml of the read-only PostgreSQL database targets. box/target.sh renders the placeholders.
# The warn level is necessary: the rig voids a rapira cell on a WARN or ERROR line.
[http]
listen = "@@LISTEN@@"

[http.pool]
entrypoint = "@@ENTRY@@"
mode = "@@MODE@@"
@@POOL_KEY@@ = @@PROCS@@

[http.pool.env]
BENCH_DB_HOST = "@@DB_HOST@@"

[log]
level = "warn"
