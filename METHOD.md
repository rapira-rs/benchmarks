# Benchmark method

This document defines how the rig measures each target, calculates summary deltas, voids invalid cells, and plots runs on the board. See [README.md](README.md) for the overview, [docs/operations.md](docs/operations.md) for commands and operations, and [NOTES.md](NOTES.md) for dated records.

## Terms

- Target: Rapira in one mode with one app, for example `hello-rapira-worker`. `suites/targets.toml` defines all targets.
- Build: one `rapira` binary. Each run compares the `new` build under test against the `base` build.
- Baseline build: the fixed `base` commit in `suites/ci.toml` that every CI run compares against. The `binaries` release of this repository keeps its tarball.
- Stage: one load window on the server (`warmup_s` seconds followed by `duration_s` measured seconds). A stage kind is `rate` or `cap`.
- Cell: one stage of one round, one build, one stage kind, and one target. Its key is `r<round>-<build>-<stage>-<target>`, which also names its directory under `raw/`.
- Pair: the `base` cell and the `new` cell of the same round, target, and stage kind.

## Rig rules

- Run benchmarks only on the GCE rig: one server, `LOADER_COUNT` loaders, and one optional PostgreSQL host (when the suite includes a `db` target) in one `COLLOCATED` compact placement policy with SMT disabled (`threads_per_core = 1`).
- Run one target at a time on the server and send all load traffic to the server internal IPv4 address.
- Measure both builds in one run on the same instances. Provisioning installs the new build under `/opt/bench/rapira/<sha7>` and the base build under `/opt/bench/rapira/base-<sha7>`, so A/A runs still use two separate binary paths.
- Compare builds only within one run. Different VM instances can shift absolute throughput by roughly 10% for the same binary (see [NOTES.md](NOTES.md)).
- Start a fresh Rapira ZTS process for each cell with the worker thread count of the stage kind (`workers` in the rendered TOML config). `box/target.sh` verifies the listening binary path, probe response, and exact worker thread count.
- Load only `servers/php.ini` in every PHP process. `box/lib.sh` exports `PHPRC=/opt/bench/php.ini` and `PHP_INI_SCAN_DIR=""` so Fedora `/etc/php.d` files do not override settings. The run file records the `php.ini` text.
- Note that `REF` and `make sync` builds link the server-built ZTS PHP 8.6 embed library and apply a published PGO profile by default (`PGO=1`, overridable with `PGO=0` or `PGO_PROFILE`), while `BASE` loads `libphp` from its cached tarball. Every `rapira-bench-run/4` file records `pgo` provenance from `share/rapira/pgo.json` on both `rapira` and `base` (`null` for non-PGO builds). Use `NIGHTLY` with matching PHP builds, PGO state, and worker models for clean A/B comparisons between two Rapira builds.
- Pin `IMAGE` for multi-day benchmark series so every run uses the same Fedora image and kernel.

## Order

Rounds run in sequence. Round `r` starts at target index `(r - 1) % n` and wraps around, so no target always runs first. For each target, the `rate` pair runs before the `cap` pair. The two cells of a pair run back to back so instance drift affects both builds equally.

Build order alternates by round: `base` then `new` in odd rounds, and `new` then `base` in even rounds. With 3 rounds, `base` runs first in rounds 1 and 3 and `new` runs first in round 2. A position bias appears as paired deltas on both sides of zero.

## Stage kinds

- Rate stage (`rate`): runs one worker per server vCPU (`nproc`), or the per-target override in `stages.rate.workers` for I/O-bound workloads, at a constant rate near 50% server CPU. It measures `p99`, `rss`, and `pss`.
- Capacity stage (`cap`): runs `stages.cap.processes` workers, or the per-target override in `stages.cap.workers`, at a request rate above saturation. It measures `capacity` (`successful_rps`). A capacity cell is not expected to hold its target rate.

Capacity stages stay below Rapira's 30-second intake shed threshold because open connections cap in-flight requests (1000 for HTTP/1.1, 100 connections x 100 streams for gRPC).

## Load tools

`wrk2` loads HTTP/1.1 targets and `h2load` loads gRPC targets over h2c. Each loader runs one load process per cell.

Key `wrk2` properties:

- `-R` sets the total request rate of one loader process.
- `wrk2` divides `-c` by `-t` with integer division and drops remainders. The driver requires `connections.http1` to be a multiple of `loaders x loader_threads`.
- The calibration window is 10 s plus 5 ms per connection per thread (10.6 s at 1000 connections across 2 loaders of 4 threads). `wrk2` resets the latency histogram after calibration while keeping total request counts. The `rate` stage warms up for 11 s, so latency reflects the measured window and request counts cover `warmup_s + duration_s`.
- Each thread prints `Thread calibration: mean lat.: <x>ms`, saved in `calibration_ms` on the loader record.
- Latency is corrected for coordinated omission.
- The `status` counter counts responses with HTTP status above 399. The `timeout` counter is a per-connection 2-second poll count, not a request count.

Key `h2load` properties:

- `--rps` sets the rate per connection (`loader_rate / loader_conns`). The driver requires every gRPC rate to be a positive multiple of `connections.grpc` so integer division never truncates or passes `--rps 0`.
- `h2load` refuses fewer clients than threads, so the driver caps threads at `min(loader_threads, conns_per_loader)`.
- `--warm-up-time` and `-D` separate warm-up and measurement. `h2load` logs each completed request in the measured window as tab-separated `start_us`, HTTP status (or `-1` on a failed stream), and `response_us`.
- `loader/h2load-report.py` computes percentiles from HTTP 200 requests only, counts non-200 and `-1` rows as `status` errors, and validates positive duration and 3-column log rows.
- `h2load` does not parse `grpc-status` trailers or correct latency for coordinated omission. Pre-stage and post-stage gRPC probes verify exact response bytes and a final `grpc-status: 0` trailer.

## Cell sequence

The driver runs these steps for each cell:

1. Measure `clock_offset` between the controller and the server clock once per run from `FACTS_CMD` so shared start epochs do not drift if the controller clock differs from GCE chrony time.
2. Start the target on the server from the build directory of the cell and verify the listening binary, probe response, and exact worker count.
3. Probe the target from every loader and compare response bytes (and final `grpc-status: 0` trailer for gRPC).
4. Schedule a start epoch 3 seconds ahead and run one parallel batch: one `box/load.sh` call on each loader and one `box/snapshot.sh window` call on each box (taking begin and end CPU, NIC drop, and socket snapshots in a single SSH session).
5. Read both `rss_kb` (`VmRSS`) and `pss_kb` (`Pss` from `/proc/<pid>/smaps_rollup`) of the Rapira process tree.
6. Run one post-stage probe from `loader-1` and read worker PIDs and log size.
7. Stop the target, verify all processes exited and port 8080 is free, and check server logs for `WARN` or `ERROR` lines.

If a `rate` cell finishes `ok` with the `loader_skew` flag, the driver retries that cell once. It archives attempt 1 under `raw/<key>-attempt1/`, marks `retried: true` on the retried cell, and records attempt 2 in `run.json`.

## Rates and connections

Each suite sets total target rates across all loaders. The `ci` suite uses 1000 HTTP/1.1 connections and 100 gRPC connections with 100 streams each. Calibration rules (recorded in [NOTES.md](NOTES.md)):

- Rate stage: `calibration_rate x 50 / server_busy_pct`, rounded down to a multiple of 1000.
- Capacity stage: `2 x achieved_capacity`, rounded up to a multiple of 10000.
- If a loader exceeds 70% busy CPU during capacity stages, lower `stages.cap.processes` to 1.

## Merge over loaders

For each cell, the driver sums `requests`, `bytes`, and each error counter (`connect`, `read`, `write`, `status`, `timeout`) across loaders:

- `achieved_rps`: `requests / counted_s`, where `counted_s` is `warmup_s + duration_s` for `wrk2` and `duration_s` for `h2load`.
- `successful_rps`: `max(0, requests - errors.status) / counted_s`.
- Latency percentiles (`p50`, `p90`, `p99`, `p999`, `max`): maximum across loaders (upper bound; per-loader records stay in `cell.loaders`).

## Cell numbers

- `achieved_rps` and `successful_rps`: total and non-error request rates.
- `held`: true when `successful_rps >= 0.95 x rate` and all error counters are 0.
- `latency_us`: `p50`, `p90`, `p99`, `p999`, and `max` in microseconds.
- `rss_kb`: sum of `VmRSS` across the master and worker processes (upper bound because shared pages count once per process).
- `pss_kb`: sum of `Pss` across the master and worker processes (divides shared pages evenly across sharing processes).

## Flags

Flags record review conditions on `ok` cells:

- `generator_bound`: a `rate` cell did not hold, a loader reached at least 85% CPU, and the server stayed below 90% CPU.
- `server_unsaturated`: a `rate` cell did not hold, the server stayed below 90% CPU, and every loader stayed below 85% CPU.
- `loader_busy`: a loader exceeded 70% busy CPU.
- `loader_skew`: a `rate` cell on HTTP/1.1 where one `wrk2` thread calibrated more than 15% above the median of the other threads on the same loader.
- `not_saturated`: a `cap` cell held its target rate.
- `status_errors`: a `cap` cell recorded non-zero status errors within the 0.1% cap tolerance.
- `nic_drops`: a server `gve` NIC drop or allocation-failure counter increased during the stage.
- `keepalive_broken`: server `TIME-WAIT` sockets grew by more than the connection count during the stage.
- `worker_churn`: worker PIDs changed during the cell.
- `log_growth`: the server log grew by more than 65536 bytes during the cell.

## Voids

A voided cell has null measured numbers, empty `loaders`, empty `flags`, and a `reason` string. Raw evidence stays under `raw/<key>/`. The driver voids a cell when any of these occur:

- Target start fails or worker count mismatches.
- A pre-stage probe fails on any loader, or the post-stage probe fails on `loader-1`.
- A loader omits a `RESULT` line, prints invalid JSON, or starts more than 1000 ms late.
- Any transport error occurs (`connect`, `read`, `write`, or `timeout` > 0).
- Any `status` error occurs on a `rate` cell, or the `status` error ratio exceeds 0.1% (`0.001`) on a `cap` cell.
- A loader `gve` NIC drop or allocation-failure counter increases during the stage.
- Snapshot, worker probe, or memory output is malformed.
- Rapira writes any `WARN` or `ERROR` line (`log.level = "warn"`), or any PHP error line (`PHP Warning:`, `PHP Notice:`, `PHP Fatal error:`, `PHP Parse error:`, `PHP Recoverable fatal error:`, or `PHP Deprecated:`), to its log.
- An `always_on` OpenTelemetry target stops with 0 recorded export POSTs on the local sink.
- Any SSH command fails during the cell, or target stop fails.

## Run status

A run is `complete` when every planned cell ran (void cells are allowed). Two states block publication and cause `rig bench` and `rig report` to exit 1:

- `incomplete`: any planned cell is missing, incomplete, or unplanned (for example after an interrupt or crash).
- `broken`: every `base` cell or every `new` cell of any target is void.

## Summary

`rig/summary.py` computes paired deltas across rounds where both `base` and `new` cells are `ok` and free of disqualifying errors (transport errors, `rate` status errors, or `cap` status errors above 0.1%). Four measures are computed for each target:

- `capacity`: `successful_rps` from `cap` cells (falls back to `achieved_rps` for older run files without `successful_rps`).
- `p99`: `latency_us.p99` from `rate` cells, excluding any pair with `loader_skew`.
- `rss`: `rss_kb` from `rate` cells (pairs with `loader_skew` count).
- `pss`: `pss_kb` from `rate` cells (pairs with `loader_skew` count).

Each counted pair requires a positive `base` value; `p99`, `rss`, and `pss` also require a positive `new` value (zero `new` capacity yields `-100%`). Each measure stores `pairs`, `delta_pct` (median of `100 x (new - base) / base`), `min_pct`, `max_pct`, `base` (median of base values), `new` (median of new values), and sorted `flags`.

## Reading the board

The board loads `data/board.json` in one HTTP request and displays `rapira-bench-run/4` non-smoke runs. It ranks the latest run across workload categories (`capacity`, `p99`, and `rss`) and plots historical delta charts for continuity across all runs.

Each point is the percent change of the `new` build against the active baseline build:

- Paired point: the run measured the active epoch baseline as its `base` build on the same instances. The point value is `delta_pct`.
- Cross-rig point: historical runs that used a one-off previous `base` build compare `100 x (new / start_new - 1)` against the first run with a positive value. Cross-rig points are always gray.
- Baseline epochs: when the board starts with fixed-baseline runs (or has one run), their shared `base` build is the origin baseline; otherwise the first run's `new` build is the origin baseline. After a baseline rotation in `suites/ci.toml`, 2 or more consecutive runs sharing the new `base` start a new paired epoch. The board marks the boundary with a dashed vertical line (`base <sha7>`), breaks the connecting line across the boundary, updates the baseline header, and never chains deltas across epochs.

A paired point is green (better) or red (worse) only when it has `pairs == rounds`, all paired deltas lie on one side of zero, and `|delta_pct|` reaches the A/A noise floor: `2.5%` for capacity (`4.0%` for `db-rapira-dispatcher`), `3.0%` for HTTP/1.1 p99, `19.5%` for gRPC p99 (`grpc-rapira` and `grpc-rapira-otel-on`), `2.0%` for RSS (`11.0%` for `web-rapira-dispatcher` and `web-rapira-dispatcher-otel-on` RSS, `3.5%` for `web-rapira-worker` RSS).

The active baseline `4141bae` in `suites/ci.toml` and current nightly builds both use PHP 8.6.1 (ZTS worker threads) and PGO. Every `rapira-bench-run/4` file records both `php` and `php_base` in `servers`.

## Server facts

- Targets listen on port 8080.
- `hello-rapira-dispatcher-static` sets `apps/hello` as static root; requests miss the root and fall through to PHP to measure middleware overhead against `hello-rapira-dispatcher`.
- `grpc-rapira` uses the pure PHP protobuf runtime installed from `apps/grpc/composer.lock`.
- `web-rapira-dispatcher` and `web-rapira-worker` run `apps/web/` behind `[http.compress]` and `[http.static]` middleware with a deterministic 20-slot `wrk2` Lua route cycle (`apps/web/load.lua`): JSON `GET`, JSON `POST`, 32 KiB multipart upload, `/fortunes` HTML with `gzip`, 59 KiB JSON feed with `zstd`, and static CSS hits (plain and `gzip`). Pre-stage and post-stage probes check every route in `apps/web/probes.toml`, including `Content-Encoding` headers and decompressed bodies.
- `db-rapira-dispatcher`, `db-rapira-worker`, and `db-rapira-dispatcher-fiber` run `apps/db/` against the dedicated PostgreSQL host with a deterministic 20-slot `wrk2` Lua route cycle (`apps/db/load.lua`): 40% single-row lookup (`/db?id=<n>`), 30% five-query batch (`/queries?queries=5&seed=<k>`), and 30% full-table sort and HTML render (`/fortunes`). `box/provision-db.sh` seeds 10,000 `world` rows and 12 `fortune` rows with read-only permissions and runs `VACUUM FREEZE ANALYZE`. `db-rapira-dispatcher` and `db-rapira-worker` use per-worker `pdo_pgsql` connections with 32 rate workers at 32,000 req/s (both hosts stay near 45% CPU) and 8 capacity workers at 80,000 req/s (PostgreSQL stays near 58-60% CPU). `db-rapira-dispatcher-fiber` (`apps/db/fiber.php`) pairs 32 pooled Fibers with 32 pre-opened non-blocking `ext-pgsql` connections per worker and uses 8 workers in both stages: 32,000 req/s for the rate stage (server near 45% CPU, PostgreSQL near 37% CPU) and 110,000 req/s for the capacity stage (PostgreSQL near 96% CPU).
- `suites/ci.toml` runs the three `OTEL_TRACES_SAMPLER=always_on` targets (`hello-rapira-dispatcher-otel-on`, `web-rapira-dispatcher-otel-on`, `grpc-rapira-otel-on`) against `base = "4141bae"`, which supports `[otel]`. `suites/otel.toml` compares OpenTelemetry disabled (`hello-rapira-dispatcher`, `web-rapira-dispatcher`, `grpc-rapira`), `OTEL_TRACES_SAMPLER=always_off` (`*-otel-off`), and `OTEL_TRACES_SAMPLER=always_on` (`*-otel-on`) across HTTP, mixed web, and gRPC workloads. OTel templates (`servers/rapira/*-otel.toml.tpl`) configure `protocol = "http/protobuf"` against `box/otel-sink.py` on `127.0.0.1:4318`, which returns HTTP 200 over persistent HTTP/1.1 connections so collector latency does not distort Rapira measurements. `box/target.sh` starts the sink with isolated `otel-sink-<tag>` PID and log files so `rss_kb`, `pss_kb`, `probe`, and `log` exclude the sink, and stops Rapira before stopping the sink so shutdown trace flush completes cleanly. OTel templates set `[log.targets] opentelemetry_sdk = "error"` so bounded `BatchSpanProcessor` queue-drop warnings under synthetic `always_on` saturation do not void cells while export errors and Rapira `WARN` or `ERROR` lines still void cells.
