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
TTL ?= 90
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
RUN ?=
PAGES ?= runs/pages
BUF_VERSION ?= v1.73.0
BUF ?= go run github.com/bufbuild/buf/cmd/buf@$(BUF_VERSION)

TF := terraform -chdir=terraform
GCLOUD := gcloud --project=$(PROJECT)

.PHONY: preflight up provision status bench pgo report sync lock down nuke test grpc_fixtures board

preflight:
	@$(GCLOUD) compute regions describe $(REGION) --format='value(name)' >/dev/null 2>&1 || \
	  { echo "ERROR: GCP auth or project $(PROJECT) access failed; run: gcloud auth login && gcloud auth application-default login"; exit 1; }

# The chosen knobs persist in rig.auto.tfvars so every later terraform
# operation (provision, status, down) sees the applied values.
up: preflight
	@python3 -m rig check --suite $(SUITE) --loaders $(LOADER_COUNT)
	@test -n "$(NIGHTLY)$(REF)" || { echo "ERROR: set NIGHTLY=<sha7> or REF=<ref>, for example: make up REF=pr/97 BASE=<sha7>"; exit 1; }
	@test -n "$(BASE)" || { echo "ERROR: set BASE=<sha7> of a build on the binaries release, for example: make up NIGHTLY=<sha7> BASE=<sha7>"; exit 1; }
	@enable_db=$$(python3 -m rig has-db --suite $(SUITE)); \
	sv=$$($(GCLOUD) compute machine-types describe $(SERVER_TYPE) --zone=$(ZONE) --format='value(guestCpus)' 2>/dev/null); \
	test -n "$$sv" || { echo "ERROR: unknown machine type $(SERVER_TYPE) in $(ZONE)"; exit 1; }; \
	lv=$$($(GCLOUD) compute machine-types describe $(LOADER_TYPE) --zone=$(ZONE) --format='value(guestCpus)' 2>/dev/null); \
	test -n "$$lv" || { echo "ERROR: unknown machine type $(LOADER_TYPE) in $(ZONE)"; exit 1; }; \
	dv=0; \
	if [ "$$enable_db" = true ]; then \
	  dv=$$($(GCLOUD) compute machine-types describe $(DB_TYPE) --zone=$(ZONE) --format='value(guestCpus)' 2>/dev/null); \
	  test -n "$$dv" || { echo "ERROR: unknown machine type $(DB_TYPE) in $(ZONE)"; exit 1; }; \
	fi; \
	$(GCLOUD) compute regions describe $(REGION) --format='json(quotas)' 2>/dev/null | \
	  python3 -c 'import json, sys; q = {x["metric"]: int(x["limit"] - x["usage"]) for x in json.load(sys.stdin).get("quotas", [])}; st, sv, lt, lv, lc, dt, dv = sys.argv[1], int(sys.argv[2]), sys.argv[3], int(sys.argv[4]), int(sys.argv[5]), sys.argv[6], int(sys.argv[7]); pool = lambda m: (f if (f := m.split("-", 1)[0].upper() + "_CPUS") in q else "CPUS"); need = {}; need[pool(st)] = need.get(pool(st), 0) + sv; need[pool(lt)] = need.get(pool(lt), 0) + lv * lc; (need.__setitem__(pool(dt), need.get(pool(dt), 0) + dv) if dv else None); [sys.exit(f"ERROR: could not read {m} quota in {sys.argv[8]}") for m in need if m not in q]; [sys.exit(f"ERROR: the rig needs {r} vCPUs in {m}, {q[m]} available in {sys.argv[8]}") for m, r in need.items() if r > q[m]]' "$(SERVER_TYPE)" "$$sv" "$(LOADER_TYPE)" "$$lv" "$(LOADER_COUNT)" "$(DB_TYPE)" "$$dv" "$(REGION)"
	@enable_db=$$(python3 -m rig has-db --suite $(SUITE)); \
	ip=$$(curl -fs https://api.ipify.org) || \
	  { echo "ERROR: could not determine the operator IP"; exit 1; }; \
	{ echo "project_id = \"$(PROJECT)\""; \
	  echo "region = \"$(REGION)\""; \
	  echo "zone = \"$(ZONE)\""; \
	  echo "rig_name = \"$(RIG_NAME)\""; \
	  echo "server_machine_type = \"$(SERVER_TYPE)\""; \
	  echo "loader_machine_type = \"$(LOADER_TYPE)\""; \
	  echo "loader_count = $(LOADER_COUNT)"; \
	  echo "enable_db = $$enable_db"; \
	  echo "db_machine_type = \"$(DB_TYPE)\""; \
	  echo "ttl_minutes = $(TTL)"; \
	  echo "ssh_cidr = \"$$ip/32\""; \
	  $(if $(IMAGE),echo "image = \"$(IMAGE)\"";) } > terraform/rig.auto.tfvars
	@if [ "$(TF_BACKEND)" = gcs ]; then cp terraform/backend.tf.gcs terraform/backend.tf; else rm -f terraform/backend.tf; fi
	$(TF) init -input=false
	$(TF) apply -auto-approve -input=false || \
	  { echo "ERROR: apply failed; a partial rig may be billing, run 'make down'. On a zone capacity error retry with ZONE=europe-west4-b or c."; exit 1; }
	@$(MAKE) --no-print-directory provision

provision:
	@python3 -m rig provision --suite $(SUITE) --nightly "$(NIGHTLY)" --nightly-dir "$(NIGHTLY_DIR)" --ref "$(REF)" --base "$(BASE)" --base-dir "$(BASE_DIR)" --frame-pointers "$(FRAME_POINTERS)"

status: preflight
	@out=$$($(TF) output 2>/dev/null); \
	if [ -n "$$out" ]; then echo "$$out"; else echo "(no terraform outputs; rig not applied)"; fi
	@$(GCLOUD) compute instances list --filter="labels.project=$(RIG_NAME)" \
	  --format='table(name,zone.basename(),status,machineType.basename(),labels.role,networkInterfaces[0].accessConfigs[0].natIP:label=EXTERNAL_IP,scheduling.maxRunDuration.seconds:label=MAX_RUN_S)'

bench:
	@python3 -m rig bench --suite $(SUITE) $(if $(ROUNDS),--rounds $(ROUNDS))

# Make a PGO profile of the new build in pgo/: an instrumented build serves the rate stage of each suite target.
pgo:
	@python3 -m rig pgo --suite $(SUITE)

# RUN selects a run directory; the default is the newest one under runs/.
report:
	@d="$(RUN)"; [ -n "$$d" ] || d=$$(ls runs/*/run.json 2>/dev/null | sort | tail -1); d=$${d%/run.json}; \
	test -n "$$d" || { echo "ERROR: no run in runs/"; exit 1; }; \
	python3 -m rig report "$${d%/}/run.json"

# Build the local, possibly uncommitted ../core working tree on the server.
sync:
	@python3 -m rig sync --src ../core

# Creates the gRPC lock file. Needs PHP 8.5 and Composer.
lock:
	box/lock-apps.sh

down: preflight
	@$(TF) destroy -auto-approve -input=false || \
	  { echo "retrying: placement policy deletion can lag instance deletion"; sleep 30; $(TF) destroy -auto-approve -input=false; }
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
	@test -f $(PAGES)/data/index.json || { echo "ERROR: no $(PAGES)/data/index.json; run: python3 -m rig publish --pages-dir $(PAGES) runs/<id>/run.json"; exit 1; }
	cp board/index.html board/app.js board/style.css board/chart.umd.js $(PAGES)/
	python3 -m http.server --bind 127.0.0.1 --directory $(PAGES) 8000
