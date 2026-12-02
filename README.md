# Rapira benchmarks

This repository runs paired benchmarks and PGO profile collection for [rapira](https://github.com/rapira-rs/rapira) on Google Compute Engine. Each run measures a `new` build and a `base` build back to back on the same instances: one `c3d-highcpu-16` server (8 physical cores, SMT disabled) and two `c3d-highcpu-8` loaders (4 physical cores each, SMT disabled). Every CI run uses the fixed baseline build named in `suites/ci.toml`.

## What is tested

Seven targets in `suites/targets.toml`: Rapira in `classic`, `worker`, and `dispatcher` modes on a hello app, the `dispatcher` behind static middleware, a gRPC echo service, and mixed multi-route HTTP web workloads (`web-rapira-dispatcher` and `web-rapira-worker`) behind `[http.compress]` and `[http.static]` middleware. Each target runs two stages for each build:

- Rate stage (`rate`): one worker process per server vCPU at a constant request rate near 50% server CPU. It reports p99 latency, RSS, and PSS.
- Capacity stage (`cap`): 2 worker processes above saturation. It reports successful req/s (`successful_rps`).

[METHOD.md](METHOD.md) defines the cell order, error voiding, `loader_skew` retry, flags, summary math, and board rules.

## Results and documentation

- Board: https://rapira.rs/benchmarks/ (loads compact `data/board.json` in one request and plots capacity, p99, and RSS change against the active baseline build).
- Run archives: full `run.json` files and raw evidence stay in CI workflow artifacts and on the `gh-pages` branch under `data/`.
- Operations, knobs, PGO collection, and baseline rotation: [docs/operations.md](docs/operations.md).
- Dated measurements and design decisions: [NOTES.md](NOTES.md).
