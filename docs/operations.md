# Operations

This document covers operator prerequisites, `make` targets, knobs, PGO profile collection, baseline rotation, CI jobs, and AWS setup. See [README.md](../README.md) for the overview and [METHOD.md](../METHOD.md) for the measurement method.

## Operator prerequisites

- Bash, GNU Make, Git, `curl`, `tar`, and an OpenSSH client
- Python 3.11 or later (standard library only; no third-party Python packages)
- Node.js 20 or later (for board unit tests)
- Terraform 1.10 or later
- AWS CLI v2 with an active session (`aws sso login`)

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

Note that `REF` and `make sync` builds link Fedora `php-embedded`, while `BASE` loads `libphp` from its nightly tarball. Deltas from `REF` or `make sync` therefore include the PHP build difference. Use `NIGHTLY` for clean Rapira A/B comparisons.

`make up` validates the suite and `LOADER_COUNT` (`python3 -m rig check`), checks vCPU quota `L-1216C47A`, writes `terraform/rig.auto.tfvars`, applies Terraform, and runs `make provision`. `make bench` runs the suite, writes `runs/<id>/run.json`, and prints the summary table. `make down` destroys the rig.

Set a custom `RIG_NAME` (for example `RIG_NAME=dev-bench`) for local runs. CI uses the default `RIG_NAME=rapira-bench`. Separate `RIG_NAME` values isolate the EC2 `Project` tag, key pair, security group, placement group, and `make nuke` scope so local rigs do not collide with CI.

## PGO profile collection

Run `make pgo` after `make bench` on a `NIGHTLY` or `REF` rig to collect a [PGO](https://doc.rust-lang.org/rustc/profile-guided-optimization.html) profile of the `new` build into `pgo/`:

- `box/pgo.sh build` builds the instrumented `rapira` binary at `meta.new.sha` with continuous profile mapping (`%c`).
- For each target in the suite, `rig/pgo.py` starts the instrumented binary, probes it from every loader, runs the `rate` stage with server clock offset alignment, and validates that every loader returned a `RESULT` line with zero errors and positive `successful_rps`.
- `box/pgo.sh merge` merges `.profraw` files into `merged.profdata`, verifies non-zero block counts in `check_request` (when HTTP targets ran) and `status_in_trailers` (when gRPC targets ran), and writes `pgo.json` including `sha`, `rustc`, `llvm_profdata`, `php`, `php_zts`, flags, and target names.
- `rig/pgo.py` copies `merged.profdata` and `pgo.json` to `pgo/`.

A profile matches only the commit recorded in `pgo.json`. A `make sync` rig has no commit SHA and cannot run `make pgo`.

## Settings

- `RIG_NAME`: resource name prefix and `Project` tag. Defaults to `rapira-bench`.
- `SUITE`: selects `suites/<name>.toml`. Defaults to `ci`. Use the same `SUITE` on `make up` and `make bench`.
- `NIGHTLY`: 7-character commit SHA of a `nightly` release asset in `rapira-rs/rapira`. Takes precedence over `REF`.
- `NIGHTLY_DIR`: optional local directory holding a captured nightly tarball, `SHA256SUMS.txt`, and `nightly.json`. Requires `NIGHTLY`.
- `REF`: Git ref (`branch`, `tag`, `sha`, or `pr/N`) to build from source on the server.
- `BASE`: required 7-character commit SHA of a tarball in the `binaries` release of this repository. Set `BASE` equal to `NIGHTLY` for an A/A noise run.
- `BASE_DIR`: optional local directory holding a captured base tarball, `SHA256SUMS.txt`, and `base.json`. CI captures both `NIGHTLY_DIR` and `BASE_DIR` with `GH_TOKEN` so the EC2 server makes no unauthenticated GitHub API calls.
- `ROUNDS`: overrides the round count of the suite (must be at least 1).
- `SERVER_TYPE` (`c7a.2xlarge`), `LOADER_TYPE` (`c7a.xlarge`), `LOADER_COUNT` (`2`): default rig needs 16 vCPUs.
- `REGION` (`eu-central-1`), `AZ` (`eu-central-1a`), `AMI` (optional pinned Fedora 44 AMI; when set, Terraform skips the `aws_ami` lookup).
- `TTL`: box lifetime in minutes. Defaults to `60`. `AUTO_EXTEND=0` disables automatic TTL extension before long runs.
- `TF_BACKEND`: `local` (default) or `s3`.
- `FRAME_POINTERS=1`: adds `-C force-frame-pointers=yes` to server builds for `perf` profiling.
- `RUN`: run directory for `make report` (defaults to the newest run in `runs/`).
- `PAGES`: local pages directory for `make board` (defaults to `runs/pages`).

## Make targets and CLI commands

- `make provision`: re-runs provisioning (`python3 -m rig provision --suite $(SUITE) ...`) on an existing rig. Passes `WITH_GRPC=1` only when the suite includes a gRPC target.
- `make status`: prints Terraform outputs, EC2 instances filtered by `Project=$(RIG_NAME)`, and remaining TTL per box.
- `make extend TTL=<minutes>`: resets the shutdown deadline on every box.
- `make sync`: stages `../core` to the server, builds it with `box/build-local.sh` (`cargo build --release --locked --bin rapira`), and updates `meta.json` `new` while keeping `base`. Needs a `REF` rig.
- `make report`: prints the summary table (`capacity`, `p99`, `rss`, `pss`) and exits 1 if the run is not `complete`.
- `make board`: copies `board/` into `PAGES` and serves `127.0.0.1:8000`.
- `make lock`: regenerates `apps/grpc/composer.lock` locally (needs PHP 8.5 and Composer).
- `make grpc_fixtures`: regenerates `apps/grpc/bench.binpb`, generated PHP classes, and `echo.grpc`/`expect.grpc` frames (needs Go and `buf`).
- `make test`: runs Python unit tests (`python3 -m unittest discover -s tests -t .`) and board data tests (`node --test tests/test_board_data.cjs`).
- `make nuke`: runs `terraform/nuke.sh` to delete AWS resources tagged `Project=$(RIG_NAME)` when Terraform state is lost.
- `python3 -m rig check --suite <name> --loaders <n>`: validates a suite file against `suites/targets.toml` and the loader count.
- `python3 -m rig base --suite <name>`: prints the `base` SHA of a suite.
- `python3 -m rig publish --pages-dir <dir> [run.json] [--rebuild-board]`: writes `data/<id>.json`, updates `data/index.json`, and updates or backfills compact `data/board.json`. Passing `--rebuild-board` without a run file regenerates `data/board.json` from existing visible runs.

## Software on the EC2 boxes

| Box | Condition | Software |
| --- | --- | --- |
| Server | All runs | `php-cli`, `php-opcache`, runtime libraries (`libpq`, `openssl-libs`, `libcurl`, `libxml2`, `sqlite-libs`, `oniguruma`, `zlib`), `/opt/bench/php.ini`, `box/helper.py`, and the `new` and `base` Rapira binaries |
| Server | `WITH_GRPC=1` | Composer and pure PHP `google/protobuf` runtime under `/opt/bench/apps/grpc/vendor` |
| Loader | All runs | `wrk2` at commit `44a94c1`, `h2load` from Fedora `nghttp2`, and chrony clock sync verification |

`rig/ssh.py` stages only the runtime directories (`box/`, `loader/`, `servers/`, `apps/`) onto all boxes in parallel. `box/lib.sh` sets `PHPRC=/opt/bench/php.ini` and `PHP_INI_SCAN_DIR=""` without writing to `/etc/php.d/`.

## Suites and validation

`suites/targets.toml` defines each target (`app`, `mode`, `proto`, `start`, `url`, `expect`, and optional `body`). A suite file defines `name`, `rounds`, `smoke`, `targets`, optional `base`, `[connections]`, `[grpc]`, `[stages.rate]`, and `[stages.cap]`.

The driver rejects a suite before creating instances or a run directory if:

- `rounds < 1`, or `stages` is not exactly `rate` and `cap`.
- `duration_s < 15` or `warmup_s < 0`.
- `stages.rate` sets `processes`, or `stages.cap.processes` is missing or under 1.
- A target is unknown, duplicated, missing a connection count, or missing a stage rate (or a rate names a non-suite target).
- Any rate or connection count is not a multiple of `LOADER_COUNT`.
- Any gRPC rate is not a positive multiple of `connections.grpc`.

`make bench` also checks after connecting that `connections.http1` is a multiple of `loaders x loader_threads`.

## Results and release cache

Each run writes `runs/<UTC timestamp>-<suite>-<sha7>/` containing `run.json` (`rapira-bench-run/4`) and `raw/<cell>/` (per-loader output, rendered TOML config, server `WARN`/`ERROR` log, snapshots, `start.txt` on start failure, and `raw/<cell>-attempt1/` on a `loader_skew` retry).

The `binaries` release of this repository caches `php8.5-linux-x86_64` tarballs and `SHA256SUMS.txt` files. List cached builds with:

```bash
gh release view binaries -R rapira-rs/benchmarks --json assets --jq '.assets[].name'
```

The CI `publish` job uploads each new build before publishing to `gh-pages` and prunes all older tarballs except the newest 10 and the current baseline build.

## Rotating the baseline build

Rotate `base` in `suites/ci.toml` only when a deliberate change makes the old baseline invalid (for example a breaking Rapira config change or a major PHP bump):

1. Verify that the new baseline commit tarball (`rapira-v*-nightly.<sha7>-php8.5-linux-x86_64.tar.gz`) and its `SHA256SUMS.txt` exist in the `binaries` release of `rapira-rs/benchmarks`. If not, upload them first.
2. Update `base = "<sha7>"` in `suites/ci.toml`.
3. Run `make test` and merge the pull request to `main`.
4. After 2 consecutive CI runs complete against the new `base`, the board starts a new paired baseline epoch automatically: it draws a dashed `base <sha7>` boundary marker, breaks the line segment across the rotation, updates the baseline header, and keeps all earlier history visible without chaining deltas.

If you need to rebuild the original `0cafb5b` baseline tarball with PHP 8.5.11, run `build-binaries.yml` on a temporary branch at `0cafb5bc963ff2405c9c68eb756c750bcd586816`, compute `SHA256SUMS.txt` with `sha256sum`, upload both assets to `binaries`, and delete the branch.

List the 3 newest Fedora 44 AMIs when updating the pinned `AMI` in `.github/workflows/bench.yml`:

```bash
aws ec2 describe-images --region eu-central-1 --owners 125523088429 --filters 'Name=name,Values=Fedora-Cloud-Base-AmazonEC2.x86_64-44-*' --query 'sort_by(Images,&CreationDate)[-3:].[ImageId,Name]' --output text
```

## Remote state, cost, and teardown

Use `TF_BACKEND=s3` with `TF_CLI_ARGS_init='-backend-config=s3.tfbackend -backend-config=bucket=<bucket>'` for shared state (keep both set for `make down`).

In `eu-central-1`, the default rig costs 0.937 USD/hour (0.46852 USD/h server + 2 x 0.23426 USD/h loaders). A full CI run (60 cells + 2 min rig lifecycle + ~5 min PGO pass) takes about 36 minutes and costs about 0.58 USD (plus ~0.02 USD for EBS and IPv4). Every box boots with a 75-minute outer shutdown timer that terminates the instance if teardown fails.

## CI workflows and bootstrap

Two workflows run in GitHub Actions:

- `.github/workflows/ci.yml`: runs on every pull request and push to `main`. Four jobs run in parallel: `tests` (`ruff`, `bash -n`, `shellcheck -x`, `php -l`, `node --check`, `make test`), `board-browser` (Playwright Chromium tests), `box-container` (`tests/box.Dockerfile` run with `--init`), and `terraform` (`fmt` and `validate` on `terraform/` and `terraform/ci/`).
- `.github/workflows/bench.yml`: triggered by `workflow_dispatch` after a Rapira Nightly build. Concurrency group `bench` allows one run at a time without cancelling an active run. The `bench` job has a 120-minute timeout (matching the 7200-second IAM role session) with step timeouts of 30 min (rig up/provision), 55 min (ci suite), and 25 min (PGO pass). It fails fast on non-404 index fetch errors, captures both `nightly` and `base` tarballs on the runner with `GH_TOKEN`, retries `InsufficientInstanceCapacity` once in `eu-central-1b`, always runs `make down` (falling back to `make nuke` only if `make down` fails), and lets `publish` deploy `gh-pages` (with auto-backfilled `data/board.json`) even if the PGO step fails.

Bootstrap AWS once with `terraform/ci/`:

```bash
aws sso login
terraform -chdir=terraform/ci init
terraform -chdir=terraform/ci apply
terraform -chdir=terraform/ci output
```

Store `role_arn` as repository secret `AWS_ROLE_ARN` and `bucket` as `TF_STATE_BUCKET`. Store a fine-grained token with `Actions: Read and write` on `rapira-rs/benchmarks` as `BENCH_DISPATCH_TOKEN` in `rapira-rs/rapira`, and keep the `gh-pages` branch and `binaries` release initialized. If an AWS account already has the GitHub OIDC provider, import it with `terraform -chdir=terraform/ci import aws_iam_openid_connect_provider.github arn:aws:iam::<account id>:oidc-provider/token.actions.githubusercontent.com`.
