# rapira.toml of the mixed HTTP OpenTelemetry web targets. box/target.sh renders the placeholders.
# The compress middleware wraps static so both static and PHP responses compress.
# The warn level is necessary: the rig voids a rapira cell on a WARN or ERROR line.
# opentelemetry_sdk stays at error so synthetic saturation queue drops do not void cells.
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

[otel]
endpoint = "@@OTEL_ENDPOINT@@"
protocol = "http/protobuf"
service_name = "rapira-bench"

[log]
level = "warn"

[log.targets]
opentelemetry_sdk = "error"
