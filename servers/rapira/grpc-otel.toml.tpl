# rapira.toml of the rapira gRPC OpenTelemetry targets. box/target.sh renders the placeholders.
# The paths are absolute because rapira resolves a relative path against the directory of this file.
# The warn level is necessary: a lost call and a shed request log a WARN line, and the rig voids a
# rapira cell on a WARN or ERROR line.
# opentelemetry_sdk stays at error so synthetic saturation queue drops do not void cells.
[grpc]
listen = "@@LISTEN@@"
descriptor_set = "@@RIG@@/apps/grpc/bench.binpb"
services = ["bench.v1.EchoService"]

[grpc.pool]
entrypoint = "@@ENTRY@@"
mode = "dispatcher"
@@POOL_KEY@@ = @@PROCS@@

[otel]
endpoint = "@@OTEL_ENDPOINT@@"
protocol = "http/protobuf"
service_name = "rapira-bench"

[log]
level = "warn"

[log.targets]
opentelemetry_sdk = "error"
