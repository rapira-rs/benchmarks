# rapira.toml of the mixed HTTP web targets. box/target.sh renders the placeholders.
# The compress middleware wraps static so both static and PHP responses compress.
# The warn level is necessary: the rig voids a rapira cell on a WARN or ERROR line.
[http]
listen = "@@LISTEN@@"
middleware = ["compress", "static"]

[http.compress]
min_size = 1024
gzip_level = 4
zstd_level = 3

[http.static]
root = "@@RIG@@/apps/web/public"

[http.pool]
entrypoint = "@@ENTRY@@"
mode = "@@MODE@@"
@@POOL_KEY@@ = @@PROCS@@

[log]
level = "warn"
