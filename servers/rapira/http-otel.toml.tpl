# rapira.toml of the rapira HTTP OpenTelemetry targets. box/target.sh renders the placeholders.
# The paths are absolute because rapira resolves a relative path against the directory of this file.
# The warn level is necessary: the rig voids a rapira cell on a WARN or ERROR line.
# opentelemetry_sdk stays at error so synthetic saturation queue drops do not void cells.
[http]
listen = "@@LISTEN@@"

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
