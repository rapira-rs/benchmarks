# Operations

This document covers operator prerequisites, `make` targets, knobs, PGO profile collection, baseline rotation, CI jobs, and Google Cloud setup. See [README.md](../README.md) for the overview and [METHOD.md](../METHOD.md) for the measurement method.

## Operator prerequisites

- Bash, GNU Make, Git, `curl`, `tar`, and an OpenSSH client
- Python 3.11 or later (standard library only; no third-party Python packages)
- Node.js 20 or later (for board unit tests)
- Terraform 1.10 or later
- Google Cloud CLI (`gcloud`) with active user credentials and Application Default Credentials (`gcloud auth login && gcloud auth application-default login`)

## Standard workflow

Bench a nightly tarball from `rapira-rs/rapira` against a cached base tarball:

```bash
make up RIG_NAME=dev-bench NIGHTLY=<sha7> BASE=$(python3 -m rig base --suite ci)
make bench
make down
```

Bench a Git ref built on the server (`branch`, `tag`, `sha`, or `pr/N`):

```bash
make up RIG_NAME=dev-bench REF=pr/97 BASE=$(python3 -m rig base --suite ci)
make bench
make down
```

Note that `REF` and `make sync` builds link the server-built ZTS PHP 8.6 embed library in `/opt/bench/php-8.6-zts`, while `BASE` loads `libphp` from its cached tarball. Deltas from `REF` or `make sync` therefore include the PHP build difference. Use `NIGHTLY` with matching PHP builds and worker models for clean Rapira A/B comparisons.

`make up` validates provisioning flags (`python3 -m rig provision --check`), validates the suite and `LOADER_COUNT`, checks available regional CPU quota in `REGION`, and writes `terraform/rig.auto.tfvars.json` (`python3 -m rig preflight-up`), applies Terraform, and runs `make provision`. `make bench` runs the suite, writes `runs/<id>/run.json`, and prints the summary table. `make down` destroys the rig.

Set a custom `RIG_NAME` (for example `RIG_NAME=dev-bench`) for local runs. CI uses the default `RIG_NAME=rapira-bench`. Separate `RIG_NAME` values isolate GCE resource names, the `project` label, network tags, firewall rules, placement policies, and `make nuke` scope. `RIG_NAME` does not isolate shared Terraform state: local rigs default to `TF_BACKEND=local`, and any local rig that uses `TF_BACKEND=gcs` must pass a distinct `-backend-config=prefix=<rig>` or bucket so it does not share CI's `rig` state.

## PGO profile collection

Run `make pgo` after `make bench` on a `NIGHTLY` or `REF` rig to collect a [PGO](https://doc.rust-lang.org/rustc/profile-guided-optimization.html) profile of the `new` build into `pgo/`:

- `box/pgo.sh build` builds the instrumented `rapira` binary at `meta.new.sha` with continuous profile mapping (`%c`).
- For each target in the suite, `rig/pgo.py` starts the instrumented binary, probes it from every loader, runs the `rate` stage with server clock offset alignment, and validates that every loader returned a `RESULT` line with zero transport errors, at most 0.1% status errors, and positive `successful_rps`.
- `box/pgo.sh merge` merges `.profraw` files into `merged.profdata`, verifies non-zero block counts in `check_request` (when HTTP targets ran) and `status_in_trailers` (when gRPC targets ran), and writes `pgo.json` including `sha`, `target`, `created_at`, `profdata_sha256`, `rustc`, `rustc_release`, `llvm_version`, `llvm_profdata`, `php`, `php_zts`, flags, and target names.
- `rig/pgo.py` copies `merged.profdata` and `pgo.json` to `pgo/`.
- In CI, `bench` collects the `linux-x86_64` profile on GCE and `pgo_arm64` collects the `linux-aarch64` profile natively on `ubuntu-26.04-arm` (`python3 -m rig pgo-local --suite ci --sha <sha>`). The `publish_pgo` job packages all available Linux profiles into immutable `pgo-<sha7>-<digest8>-linux-<arch>.tar.gz` archives (using the first 8 hex characters of each archive SHA-256). It then updates `pgo-index.json` (`rapira-pgo-index/1`) once on the `pgo` release of this repository, keeping the newest 10 profiles per Linux target plus the newest profile for each of the last 2 Rust toolchains.
- Dispatch `.github/workflows/bench.yml` with `pgo_only=true` to refresh and publish both Linux `x86_64` and `aarch64` PGO profiles without running the full benchmark suite.

A profile matches only the commit recorded in `pgo.json`. A `make sync` rig has no commit SHA and cannot run `make pgo`.

## Settings

- `PROJECT`: GCP project ID. Defaults to `rustatian`.
- `RIG_NAME`: resource name prefix, network tag, and `project` label. Defaults to `rapira-bench`.
- `SUITE`: selects `suites/<name>.toml`. Defaults to `ci`. Use the same `SUITE` on `make up` and `make bench`.
- `NIGHTLY`: 7-character commit SHA of a `nightly` release asset in `rapira-rs/rapira`. Alone, it downloads from the `nightly` release tag; benchmarking a release tag asset requires `NIGHTLY_DIR`. Takes precedence over `REF`.
- `NIGHTLY_DIR`: optional for `nightly` and required for release tag assets, holding the captured archive, `SHA256SUMS.txt`, and `nightly.json` (with `ref` and `build`). Requires `NIGHTLY`.
- `REF`: Git ref (`branch`, `tag`, `sha`, or `pr/N`) to build from source on the server.
- `BASE`: 7-character commit SHA of a tarball in the `binaries` release of this repository (required unless `PGO_ONLY=1`). Set `BASE` equal to `NIGHTLY` for an A/A noise run.
- `BASE_DIR`: optional local directory holding a captured base tarball, `SHA256SUMS.txt`, and `base.json`. CI captures both `NIGHTLY_DIR` and `BASE_DIR` with `GH_TOKEN` so the GCE server makes no unauthenticated GitHub API calls.
- `PGO_ONLY`: `0` (default) or `1`. Set `PGO_ONLY=1` to provision only the new build for PGO profile collection without `BASE`.
- `ROUNDS`: overrides the round count of the suite (must be at least 1).
- `SERVER_TYPE` (`c3d-highcpu-16`), `LOADER_TYPE` (`c3d-highcpu-8`), `LOADER_COUNT` (`2`), `DB_TYPE` (`c3d-highcpu-8`): the default rig uses 32 billed vCPUs without database targets, or 40 billed vCPUs when the suite includes a `db` target (`threads_per_core = 1`: 8 physical cores on the server, 4 physical cores per loader, and 4 physical cores on the PostgreSQL VM).
- `REGION` (`europe-west4`), `ZONE` (`europe-west4-a`), `IMAGE` (optional pinned Fedora 44 GCE image such as `fedora-cloud/fedora-cloud-44-20261115-0-x86-64`; when unset, Terraform resolves the newest `fedora-cloud-44-x86-64` image).
- `TTL`: native GCE `max_run_duration` lifetime in minutes. Defaults to `120` locally (`180` in CI). GCE deletes each VM and its boot disk when `max_run_duration` expires.
- `TF_BACKEND`: `local` (default) or `gcs`.
- `FRAME_POINTERS=1`: adds `-C force-frame-pointers=yes` to server builds for `perf` profiling.
- `PGO`: `1` (default) applies a matching published Linux PGO profile from the `pgo` release of this repository to `REF` and `make sync` server builds and fails if no profile matches the active `rustc` and LLVM version. Set `PGO=0` to disable PGO on server builds.
- `PGO_PROFILE`: optional local path to a `merged.profdata` file staged to the server for `REF` and `make sync` builds instead of fetching from the `pgo` release. When a sibling `pgo.json` exists next to the file, both provisioning and sync stage it and verify its target, `rustc_release`, `llvm_version`, and `profdata_sha256`. Cannot be combined with `PGO=0` or `NIGHTLY`.
- `RUN`: run directory for `make report` (defaults to the newest run in `runs/`).
- `PAGES`: local pages directory for `make board` (defaults to `runs/pages`).

## Make targets and CLI commands

- `make provision`: re-runs provisioning (`python3 -m rig provision --suite $(SUITE) ...`) on an existing rig. Passes `WITH_GRPC=1` only when the suite includes a gRPC target.
- `make status`: prints Terraform outputs and GCE instances filtered by `labels.project=$(RIG_NAME)`.
- `make sync`: stages `../core` to the server, builds it with `box/build-local.sh` (`cargo build --release --locked --bin rapira --target <host>`), uses `FRAME_POINTERS`, `PGO`, and `PGO_PROFILE`, and updates `meta.json` `new` while keeping `base`. Needs a `REF` rig.
- `make report`: prints the summary table (`capacity`, `p99`, `rss`, `pss`) and exits 1 if the run is not `complete`.
- `make board`: copies `board/` into `PAGES` and serves `127.0.0.1:8000`.
- `make lock`: regenerates `apps/grpc/composer.lock` locally (needs PHP 8.6 and Composer).
- `make grpc_fixtures`: regenerates `apps/grpc/bench.binpb`, generated PHP classes, and `echo.grpc`/`expect.grpc` frames (needs Go and `buf`).
- `make test`: runs Python unit tests (`python3 -m unittest discover -s tests -t .`) and board data tests (`node --test tests/test_board_data.cjs`).
- `make nuke`: runs `terraform/nuke.sh` to delete GCP resources scoped to `RIG_NAME` when Terraform state is lost. Pass the same `PROJECT`, `REGION`, and `RIG_NAME` used for `make up`, for example `make nuke PROJECT=other RIG_NAME=dev-bench`.
- `python3 -m rig check --suite <name> --loaders <n>`: validates a suite file against `suites/targets.toml` and the loader count.
- `python3 -m rig has-db --suite <name>`: prints `true` when the suite includes a `db` target and `false` otherwise.
- `python3 -m rig base --suite <name>`: prints the `base` SHA of a suite.
- `python3 -m rig preflight-up ...`: validates the suite against `LOADER_COUNT`, enables the dedicated PostgreSQL VM and includes `DB_TYPE` in the regional CPU quota check when the suite includes a `db` target, and atomically writes `terraform/rig.auto.tfvars.json`.
- `python3 -m rig publish --pages-dir <dir> [run.json] [--rebuild-board] [--stage-board] [--board-dir <dir>]`: writes `data/<id>.json`, updates `data/index.json`, updates or backfills compact `data/board.json`, and copies static board assets with `.nojekyll` into `--pages-dir`. Passing `--rebuild-board` without a run file regenerates `data/board.json` from existing visible runs.

## Software on the GCE VMs

| VM | Condition | Software |
| --- | --- | --- |
| Server | All runs | `php-cli`, `php-opcache`, runtime libraries (`libpq`, `openssl-libs`, `libcurl`, `libxml2`, `sqlite-libs`, `oniguruma`, `zlib`), `/opt/bench/php.ini`, `box/helper.py`, and the `new` and `base` Rapira binaries |
| Server | `WITH_GRPC=1` | Composer and pure PHP `google/protobuf` runtime under `/opt/bench/apps/grpc/vendor` |
| Loader | All runs | `wrk2` at commit `44a94c1`, `h2load` from Fedora `nghttp2`, and chrony clock sync verification |
| DB | Suite has `db` target | PostgreSQL from Fedora `postgresql-server`, seeded read-only `bench` database (`apps/db/schema.sql`, `VACUUM FREEZE ANALYZE`), `/opt/bench/db.json`, and chrony clock sync verification |

`rig/ssh.py` stages only the runtime directories (`box/`, `loader/`, `servers/`, `apps/`) onto all VMs in parallel. `box/lib.sh` sets `PHPRC=/opt/bench/php.ini` and `PHP_INI_SCAN_DIR=""` without writing to `/etc/php.d/`.

## Suites and validation

`suites/targets.toml` defines each target (`app`, `mode`, `proto`, `start`, `url`, `expect`, and optional `body`, `script`, `probes`, and `env`). A suite file defines `name`, `rounds`, `smoke`, `targets`, optional `base`, `[connections]`, `[grpc]`, `[stages.rate]`, and `[stages.cap]`.

`suites/ci.toml` includes the three `*-otel-on` targets against `base = "4141bae"`. Run `SUITE=otel` with OpenTelemetry-capable builds for both `BASE` and `REF` (or `NIGHTLY`) to run the 9-target comparison of disabled, `always_off`, and `always_on` variants. Each OTel target sets `OTEL_TRACES_SAMPLER` via `target.env`, starts the local HTTP/1.1 OTLP sink (`box/otel-sink.py` on `127.0.0.1:4318`) with isolated `otel-sink-<tag>` PID and log files, and sets `[log.targets] opentelemetry_sdk = "error"` so synthetic queue-drop warnings do not void `always_on` cells.

The driver rejects a suite before creating instances or a run directory if:

- `rounds < 1`, or `stages` is not exactly `rate` and `cap`.
- `duration_s < 15` or `warmup_s < 0`.
- `stages.rate` sets `processes`, `stages.cap.processes` is missing or under 1, or any per-target override in `stages.<kind>.workers` names a non-suite target or is under 1.
- A target is unknown, duplicated, missing a connection count, or missing a stage rate (or a rate names a non-suite target).
- Any rate or connection count is not a multiple of `LOADER_COUNT`.
- Any gRPC rate is not a positive multiple of `connections.grpc`.

`make bench` also checks after connecting that `connections.http1` is a multiple of `loaders x loader_threads`.

## Results and release cache

Each run writes `runs/<UTC timestamp>-<suite>-<sha7>/` containing `run.json` (`rapira-bench-run/4`) and `raw/<cell>/` (per-loader output, rendered TOML config, server `WARN`/`ERROR` log, snapshots, `start.txt` on start failure, and `raw/<cell>-attempt1/` on a `loader_skew` retry). Both `rapira` and `base` records in `run.json` include `pgo` provenance read from `share/rapira/pgo.json` in each installed build directory (`null` for non-PGO builds).

The `binaries` release of this repository caches `linux-x86_64` tarballs (`php8.5` for historical baselines and `php8.6` for current releases and nightlies) and `SHA256SUMS.txt` files. Provisioning rejects archived PHP 8.6.0 builds because multi-worker OPcache requires PHP 8.6.1 or later. List cached builds with:

```bash
gh release view binaries -R rapira-rs/benchmarks --json assets --jq '.assets[].name'
```

The CI `publish` job uploads each new build before publishing to `gh-pages` and prunes all older tarballs except the newest 10 and the current baseline build.

## Rotating the baseline build

Rotate `base` in `suites/ci.toml` only when a deliberate change makes the old baseline invalid (for example a breaking Rapira config change, a major PHP bump, or removing a temporary runtime override):

1. Verify that the new baseline commit tarball (`rapira-v*-nightly.<sha7>-php*-linux-x86_64.tar.gz`) and its `SHA256SUMS.txt` exist in the `binaries` release of `rapira-rs/benchmarks`. If not, upload them first.
2. Update `base = "<sha7>"` in `suites/ci.toml`.
3. Run `make test` and merge the pull request to `main`.
4. After 2 consecutive CI runs complete against the new `base`, the board starts a new paired baseline epoch automatically: it draws a dashed `base <sha7>` boundary marker, breaks the line segment across the rotation, updates the baseline header, and keeps all earlier history visible without chaining deltas.

If you need to rebuild the `4141bae` baseline tarball with PHP 8.6.1, run `build-binaries.yml` on a temporary branch at `4141bae`, compute `SHA256SUMS.txt` with `sha256sum`, upload both assets to `binaries`, and delete the branch.

List the 3 newest Fedora 44 GCE images when updating the pinned `IMAGE` in `.github/workflows/bench.yml`:

```bash
gcloud compute images list --project=fedora-cloud --filter="family=fedora-cloud-44-x86-64" --sort-by=~creationTimestamp --limit=3 --format="table(name,creationTimestamp)"
```

## Remote state, cost, and teardown

Use `TF_BACKEND=gcs` with `TF_CLI_ARGS_init='-backend-config=gcs.tfbackend -backend-config=bucket=<bucket> -backend-config=prefix=<rig>'` for shared state (keep both set for `make down`). CI uses `prefix = "rig"` from `terraform/gcs.tfbackend`; local rigs must not reuse `prefix=rig`.

In `europe-west4`, the 4-VM `ci` rig (`1x c3d-highcpu-16` + `2x c3d-highcpu-8` + `1x c3d-highcpu-8` DB) costs about 1.50 USD/hour on demand (about 0.60 USD/h server + 2 x 0.30 USD/h loaders + 0.30 USD/h DB, plus `pd-balanced` boot disks and ephemeral IPv4 addresses). A full CI run (~85 minutes including PGO) costs about 2.13 USD. Every VM boots with native GCE `max_run_duration` and `instance_termination_action = "DELETE"` so Google Cloud deletes the VM and its boot disk automatically if teardown fails.

## CI workflows and bootstrap

Three workflows run in GitHub Actions:

- `.github/workflows/ci.yml`: runs on every pull request and push to `main`. Four jobs run in parallel: `tests` (`ruff`, `bash -n`, `shellcheck -x`, `php -l`, `node --check`, `make test`), `board-browser` (Playwright Chromium tests), `box-container` (`tests/box.Dockerfile` run with `--init`), and `terraform` (`fmt` and `validate` on `terraform/` and `terraform/ci/`).
- `.github/workflows/bench.yml`: triggered by `workflow_dispatch` for a published release tag (`tag` input, defaulting to `nightly`) or after a Rapira Nightly run with `pgo_only=true` to refresh only the published Linux PGO profiles. Concurrency group `bench` allows one run at a time without cancelling an active run. A shared `resolve` job runs first (10-minute timeout), validates the `tag` input and exact single release and `base` assets, checks the board index (failing fast on non-404 errors), skips `base` download and index checks when `pgo_only=true`, and passes resolved metadata to both `bench` and `pgo_arm64`. The `bench` job has a 180-minute timeout with step timeouts of 30 min (rig up/provision), 110 min (ci suite), and 25 min (x86_64 PGO pass). It authenticates through Workload Identity Federation (external-account credentials refresh automatically over the full job), uses the captured tarballs without unauthenticated GitHub API calls on the GCE server, retries `ZONE_RESOURCE_POOL_EXHAUSTED` once in `europe-west4-b`, always runs `make down` (falling back to `make nuke` only if `make down` fails), and lets `publish` stage board assets (`rig publish --stage-board`) and deploy `gh-pages` even if the PGO step fails. In parallel, `pgo_arm64` runs on `ubuntu-26.04-arm` (50-minute timeout) to collect the native `aarch64-unknown-linux-gnu` profile with `python3 -m rig pgo-local --suite ci --sha <sha>`. The `publish_pgo` job runs after both jobs finish and uploads all available Linux profiles and an updated `pgo-index.json` to the `pgo` release.
- `.github/workflows/pages.yml`: triggered manually by `workflow_dispatch` to redeploy the `gh-pages` branch to GitHub Pages without running a GCE benchmark.

Bootstrap Google Cloud once with `terraform/ci/` (after enabling `compute.googleapis.com`, `iam.googleapis.com`, `iamcredentials.googleapis.com`, `sts.googleapis.com`, `cloudresourcemanager.googleapis.com`, and `storage.googleapis.com`):

```bash
gcloud auth login
gcloud auth application-default login
terraform -chdir=terraform/ci init
terraform -chdir=terraform/ci apply
terraform -chdir=terraform/ci output
```

Store the four outputs as repository secrets in `rapira-rs/benchmarks`: `GCP_WORKLOAD_IDENTITY_PROVIDER`, `GCP_SERVICE_ACCOUNT`, `TF_STATE_BUCKET`, and `GCP_PROJECT`. Store a fine-grained token with `Actions: Read and write` on `rapira-rs/benchmarks` as `BENCH_DISPATCH_TOKEN` in `rapira-rs/rapira`, and keep the `gh-pages` branch and `binaries` release initialized.
