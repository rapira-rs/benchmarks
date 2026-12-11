# Rapira benchmarks

This repository runs paired benchmarks and PGO profile collection for [rapira](https://github.com/rapira-rs/rapira) on Google Compute Engine. Each run measures a `new` build and a `base` build back to back on the same instances: one `c3d-highcpu-16` server (8 physical cores, SMT disabled), two `c3d-highcpu-8` loaders (4 physical cores each, SMT disabled), and an optional `c3d-highcpu-8` PostgreSQL host when the suite includes database targets. Every CI run uses the fixed baseline build named in `suites/ci.toml`.

## What is tested

`suites/targets.toml` defines sixteen Rapira targets across four workloads. Hello targets run `classic`, `worker`, `dispatcher`, and `dispatcher` behind static middleware. Web targets run mixed multi-route HTTP workloads (`web-rapira-dispatcher` and `web-rapira-worker`) behind `[http.compress]` and `[http.static]` middleware. Database targets run read-only PostgreSQL workloads (`db-rapira-dispatcher` and `db-rapira-worker` over persistent `pdo_pgsql` connections, plus `db-rapira-dispatcher-fiber` over pooled Fibers and non-blocking `pgsql` connections). The gRPC target runs an echo service (`grpc-rapira`). `suites/ci.toml` runs thirteen targets: ten non-OTel targets (including `db-rapira-dispatcher-fiber`) and three `*-otel-on` OpenTelemetry targets (`hello-rapira-dispatcher-otel-on`, `web-rapira-dispatcher-otel-on`, and `grpc-rapira-otel-on`). `suites/fiber.toml` compares `db-rapira-dispatcher` and `db-rapira-dispatcher-fiber`, and `suites/otel.toml` compares disabled, `*-otel-off`, and `*-otel-on` across `hello`, `web`, and `grpc`. Each target runs two stages for each build:

- Rate stage (`rate`): one worker per server vCPU (or the per-target override in `stages.rate.workers`) at a constant request rate near 50% server CPU. It reports p99 latency, RSS, and PSS.
- Capacity stage (`cap`): `stages.cap.processes` workers (or the per-target override in `stages.cap.workers`) above saturation. It reports successful req/s (`successful_rps`).

[METHOD.md](METHOD.md) defines the cell order, error voiding, `loader_skew` retry, flags, summary math, and board rules.

## Results and documentation

- Board: https://rapira.rs/benchmarks/ (loads compact `data/board.json` in one request, ranks latest-run capacity, p99, and RSS by workload category, and plots historical deltas against the active baseline build).
- Run archives: full `run.json` files and raw evidence stay in CI workflow artifacts and on the `gh-pages` branch under `data/`.
- Operations, knobs, PGO collection, and baseline rotation: [docs/operations.md](docs/operations.md).
- Dated measurements and design decisions: [NOTES.md](NOTES.md).
