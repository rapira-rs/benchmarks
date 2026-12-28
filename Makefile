# GCP bench rig for rapira. See docs/operations.md for the targets and the knobs.

SHELL := /bin/bash
.NOTPARALLEL:

PROJECT ?= rustatian
REGION ?= europe-west4
ZONE ?= europe-west4-a
RIG_NAME ?= rapira-bench
SERVER_TYPE ?= c3d-highcpu-16
LOADER_TYPE ?= c3d-highcpu-8
LOADER_COUNT ?= 2
DB_TYPE ?= c3d-highcpu-8
TTL ?= 120
REF ?=
NIGHTLY ?=
NIGHTLY_DIR ?=
# sha7 of the base build on the binaries release of this repository.
BASE ?=
BASE_DIR ?=
SUITE ?= ci
ROUNDS ?=
IMAGE ?=
TF_BACKEND ?= local
# 1 builds rapira with frame pointers for a perf session. Server builds only.
FRAME_POINTERS ?= 0
# 1 applies a published PGO profile to REF and make sync server builds. 0 disables PGO.
PGO ?= 1
# 1 provisions only the new build for PGO profile collection without BASE.
PGO_ONLY ?= 0
# Optional local merged.profdata file for REF and make sync server builds.
PGO_PROFILE ?=
RUN ?=
PAGES ?= runs/pages
BUF_VERSION ?= v1.73.0
BUF ?= go run github.com/bufbuild/buf/cmd/buf@$(BUF_VERSION)

TF := terraform -chdir=terraform
GCLOUD := gcloud --project=$(PROJECT)

.PHONY: preflight tf-init up provision status bench pgo report sync lock down nuke test grpc_fixtures board

preflight:
	@err=$$(mktemp); trap 'rm -f "$$err"' EXIT; \
	$(GCLOUD) compute regions describe $(REGION) --format='value(name)' >/dev/null 2>"$$err" || \
	  { cat "$$err" >&2; echo "ERROR: GCP auth or project $(PROJECT) access failed; run: gcloud auth login && gcloud auth application-default login"; exit 1; }; \
	gcloud auth application-default print-access-token >/dev/null 2>"$$err" || \
	  { cat "$$err" >&2; echo "ERROR: Application Default Credentials failed; run: gcloud auth application-default login"; exit 1; }

tf-init:
	@if [ "$(TF_BACKEND)" = gcs ]; then cp terraform/backend.tf.gcs terraform/backend.tf; else rm -f terraform/backend.tf; fi
	$(TF) init -input=false -reconfigure

# The chosen knobs persist in rig.auto.tfvars.json so every later terraform
# operation (provision, status, down) sees the applied values.
up: preflight
	@python3 -m rig provision --check --suite $(SUITE) --nightly "$(NIGHTLY)" --nightly-dir "$(NIGHTLY_DIR)" --ref "$(REF)" --base "$(BASE)" --base-dir "$(BASE_DIR)" --frame-pointers "$(FRAME_POINTERS)" --pgo "$(PGO)" --pgo-profile "$(PGO_PROFILE)" $(if $(filter 1,$(PGO_ONLY)),--pgo-only)
	@python3 -m rig preflight-up --suite $(SUITE) --project "$(PROJECT)" --region "$(REGION)" --zone "$(ZONE)" --rig-name "$(RIG_NAME)" --server-type "$(SERVER_TYPE)" --loader-type "$(LOADER_TYPE)" --loader-count "$(LOADER_COUNT)" --db-type "$(DB_TYPE)" --ttl "$(TTL)" --image "$(IMAGE)"
	@$(MAKE) --no-print-directory tf-init
	$(TF) apply -auto-approve -input=false || \
	  { echo "ERROR: apply failed; a partial rig may be billing, run 'make down'. On a zone capacity error retry with ZONE=europe-west4-b or c."; exit 1; }
	@$(MAKE) --no-print-directory provision

provision:
	@python3 -m rig provision --suite $(SUITE) --nightly "$(NIGHTLY)" --nightly-dir "$(NIGHTLY_DIR)" --ref "$(REF)" --base "$(BASE)" --base-dir "$(BASE_DIR)" --frame-pointers "$(FRAME_POINTERS)" --pgo "$(PGO)" --pgo-profile "$(PGO_PROFILE)" $(if $(filter 1,$(PGO_ONLY)),--pgo-only)

status: preflight
	@err=$$(mktemp); trap 'rm -f "$$err"' EXIT; \
	if out=$$($(TF) output 2>"$$err"); then \
	  if [ -n "$$out" ]; then echo "$$out"; else echo "(no terraform outputs; rig not applied)"; fi; \
	elif grep -qi 'No outputs found' "$$err"; then \
	  echo "(no terraform outputs; rig not applied)"; \
	else \
	  cat "$$err" >&2; exit 1; \
	fi
	@$(GCLOUD) compute instances list --filter="labels.project=$(RIG_NAME)" \
	  --format='table(name,zone.basename(),status,machineType.basename(),labels.role,networkInterfaces[0].accessConfigs[0].natIP:label=EXTERNAL_IP,scheduling.maxRunDuration.seconds:label=MAX_RUN_S)'

bench:
	@python3 -m rig bench --suite $(SUITE) $(if $(ROUNDS),--rounds $(ROUNDS))

# Make a PGO profile of the new build in pgo/: an instrumented build serves the rate stage of each suite target.
pgo:
	@python3 -m rig pgo --suite $(SUITE)

# RUN selects a run directory or run.json; the default is the newest one under runs/.
report:
	@python3 -m rig report $(if $(RUN),"$(RUN)")

# Build the local, possibly uncommitted ../core working tree on the server.
sync:
	@python3 -m rig sync --src ../core --frame-pointers "$(FRAME_POINTERS)" --pgo "$(PGO)" --pgo-profile "$(PGO_PROFILE)"

# Creates the gRPC lock file. Needs PHP 8.6 and Composer.
lock:
	box/lock-apps.sh

down: preflight
	@$(MAKE) --no-print-directory tf-init
	@err=$$(mktemp); trap 'rm -f "$$err"' EXIT; \
	if ! $(TF) destroy -auto-approve -input=false 2>"$$err"; then \
	  cat "$$err" >&2; \
	  if grep -qiE 'in use|being used|resourcePolicies' "$$err"; then \
	    echo "retrying: placement policy deletion can lag instance deletion"; \
	    sleep 30; \
	    $(TF) destroy -auto-approve -input=false || exit 1; \
	  else \
	    exit 1; \
	  fi; \
	fi
	@rm -f .ssh-known-hosts .ssh-cm-*

# Label-scoped gcloud teardown for lost tfstate or after max_run_duration fired.
# Recovery order after state loss: make nuke, then make up.
nuke: preflight
	@PROJECT=$(PROJECT) REGION=$(REGION) RIG_NAME=$(RIG_NAME) terraform/nuke.sh
	@rm -f .ssh-known-hosts .ssh-cm-*

test:
	python3 -m unittest discover -s tests -t .
	node --test tests/test_board_data.cjs

# Local only: needs Go and network access to the buf remote plugins.
grpc_fixtures:
	$(BUF) build apps/grpc --as-file-descriptor-set -o apps/grpc/bench.binpb
	$(BUF) generate apps/grpc --template apps/grpc/buf.gen.yaml
	python3 apps/grpc/fixtures.py

# Serve the board and a local pages dir for a manual check. Fill the dir first:
# python3 -m rig publish --pages-dir runs/pages runs/<id>/run.json
board:
	@test -f $(PAGES)/data/board.json || { echo "ERROR: no $(PAGES)/data/board.json; run: python3 -m rig publish --pages-dir $(PAGES) runs/<id>/run.json"; exit 1; }
	python3 -m rig publish --pages-dir $(PAGES) --stage-board
	python3 -m http.server --bind 127.0.0.1 --directory $(PAGES) 8000
