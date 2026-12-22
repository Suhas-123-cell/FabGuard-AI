# Daily commands. Every target here runs the same command CI runs; `make help` lists them.
# Tool images are pinned by digest (Dependabot does not see them; bump deliberately). The pgvector
# and Prometheus pins are NOT written here: they are read from compose.yaml, the file Dependabot
# updates, so a bump there reaches `make test-pg` and `make obs-validate` with no second edit. They
# are still repeated in ci.yml, the Kubernetes manifests and the Terraform ECS module, which
# Dependabot does not see: `make lint-pins` fails when those copies disagree and `make sync-pins`
# rewrites them from compose.yaml (one command after merging or checking out a Dependabot branch).

# Bash strict mode for every recipe. The flags are part of SHELL because GNU Make 3.81, the
# /usr/bin/make on macOS, ignores .SHELLFLAGS (added in 3.82) and ran recipes without them.
# `make check-strict` checks this under whichever make runs it.
SHELL := /usr/bin/env bash -euo pipefail
.DEFAULT_GOAL := help

PY_PATHS      := .
IMAGE_NAME    ?= ghcr.io/suhas-123-cell/fabguard-ai
# The tag compose.yaml uses by default, so `make build up` runs what you just built.
LOCAL_IMAGE   ?= fabguard-ai:local
GIT_SHA       := $(shell git rev-parse --short=12 HEAD 2>/dev/null || echo unknown)

PGVECTOR_IMAGE   := $(shell sed -n 's|.*\(pgvector/pgvector:[A-Za-z0-9._-]*@sha256:[0-9a-f]\{64\}\).*|\1|p' compose.yaml | head -n 1)
SHELLCHECK_IMAGE := koalaman/shellcheck:v0.12.0@sha256:58f379f5dc85dd049c9795f66706745f7cf9c8638f5149f4a5b87c0d42de4149
ACTIONLINT_IMAGE := rhysd/actionlint:1.7.12@sha256:b1934ee5f1c509618f2508e6eb47ee0d3520686341fec936f3b79331f9315667
HADOLINT_IMAGE   := hadolint/hadolint:v2.16.1@sha256:e34c5043282e5d76212d5aff8e0cf002fb9348d6ccf19bd487b4a4675a16ff6d
TRIVY_IMAGE      := aquasec/trivy:0.77.0@sha256:6c905f47039ccead7e05e9c452b9a880e02d5a410d7eb6b70fa71fd9f7f54a36
GITLEAKS_IMAGE   := ghcr.io/gitleaks/gitleaks:v8.30.1@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f
TERRAFORM_IMAGE  := hashicorp/terraform:1.17.3@sha256:6d6999dfef9c3b8c2e2b34bd13cd8c5f856b17565933d505c62add4893891a0f
TFLINT_IMAGE     := ghcr.io/terraform-linters/tflint:v0.66.0@sha256:65b9944a9274c4989492c1d79998c2801664bf8a55fddb4bd3a9e6d73a006ddc
CHECKOV_IMAGE    := bridgecrew/checkov:3.4.15@sha256:acd111fb24e3d81856817aa2fbd113f39f0d40fcc895fb7670e5421731a053bc
PROMETHEUS_IMAGE := $(shell sed -n 's|.*\(prom/prometheus:[A-Za-z0-9._-]*@sha256:[0-9a-f]\{64\}\).*|\1|p' compose.yaml | head -n 1)
ALERTMANAGER_IMAGE := $(shell sed -n 's|.*\(prom/alertmanager:[A-Za-z0-9._-]*@sha256:[0-9a-f]\{64\}\).*|\1|p' compose.yaml | head -n 1)
# Every image compose.yaml pins by digest: the database and the three observability images.
THIRD_PARTY_IMAGES := $(shell grep -o '[a-z0-9./-]*:[A-Za-z0-9._-]*@sha256:[0-9a-f]\{64\}' compose.yaml | sort -u)

# Bind mounts are owned by the host user on Linux, so run the containers as that user there
# (macOS Docker maps ownership; leave the variables unset). Exported so every compose call sees them.
ifeq ($(shell uname -s),Linux)
export FABGUARD_UID ?= $(shell id -u)
export FABGUARD_GID ?= $(shell id -g)
endif

# Branch coverage floor, set just below what the suite measures with PostgreSQL enabled.
COV_MIN       ?= 73
PG_PORT       ?= 55432
TF_DIR        ?= deploy/terraform
OVERLAY       ?= overlays/local
SCAN_TAR      ?=
SCAN_FORMAT   ?= table
SCAN_OUTPUT   ?=
SCAN_EXIT     ?= 1
THIRD_PARTY   ?=
THIRD_PARTY_EXIT ?= 0

# tests/test_runtime_roles.py applies deploy/k8s/base/config/runtime_role.sql with the psql inside the
# throwaway container (the host may have none). `docker exec -e NAME` with no value forwards NAME from
# the environment the test sets; PGHOST and PGPORT are left out so psql uses the container's socket.
TEST_PSQL_ENV := $(foreach v,PGUSER PGPASSWORD PGDATABASE FABGUARD_RUNTIME_DB_USER FABGUARD_RUNTIME_DB_PASSWORD \
	FABGUARD_WORKER_DB_USER FABGUARD_WORKER_DB_PASSWORD FABGUARD_UI_DB_USER FABGUARD_UI_DB_PASSWORD,-e $(v))

PYTEST_COV := FABGUARD_LLM_PROVIDER=offline uv run pytest -q --cov=fabguard --cov-branch \
	--cov-report=term-missing:skip-covered --cov-report=xml --cov-fail-under=$(COV_MIN)

# The tool targets bind-mount the checkout. A Docker VM that shares only part of the host (Colima
# and Lima share $HOME by default) mounts an empty directory for a checkout anywhere else, and the
# tool then reports that a file does not exist. docker-mount-check turns that into one clear error.
DOCKER_RUN := docker run --rm -v "$(CURDIR):/mnt" -w /mnt

.PHONY: help setup lint lint-py lint-shell lint-workflows lint-docker lint-compose lint-pins check-strict sync-pins secrets format test test-cov docker-mount-check \
	test-pg audit build up up-ui-approve up-observability down smoke scan scan-third-party k8s-validate k8s-up tf-validate tf-nodiff tf-scan obs-validate

help: ## List the targets
	@awk 'BEGIN {FS = ":.*## "} /^[a-zA-Z0-9_-]+:.*## / {printf "  %-15s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

setup: ## Install the locked dev environment (Python 3.12) with uv
	uv sync --frozen --extra dev --python 3.12

lint: lint-py lint-shell lint-workflows lint-docker lint-compose lint-pins check-strict ## Everything the CI lint job runs

lint-py: ## ruff check, ruff format --check, and mypy on the runtime modules
	uv run ruff check $(PY_PATHS)
	uv run ruff format --check $(PY_PATHS)
	uv run mypy

docker-mount-check: # not listed by `make help`: a prerequisite of the targets that bind-mount the checkout
	@[ -n "$${CI:-}" ] || docker run --rm -v "$(CURDIR):/mnt:ro" --entrypoint test $(PGVECTOR_IMAGE) -f /mnt/Makefile || { \
		echo "error: Docker cannot see $(CURDIR). The Docker VM does not share this path with the host"; \
		echo "       (Colima and Lima share only \$$HOME by default). Move the checkout under a shared"; \
		echo "       path or add the path to the VM's mounts, then run make again."; exit 1; }

lint-shell: docker-mount-check ## shellcheck on every *.sh under scripts/ and deploy/
	$(DOCKER_RUN) $(SHELLCHECK_IMAGE) -s bash -x $$(find scripts deploy -name '*.sh' | sort)

lint-workflows: docker-mount-check ## actionlint on .github/workflows
	$(DOCKER_RUN) $(ACTIONLINT_IMAGE) -color

lint-docker: docker-mount-check ## hadolint on the Dockerfile
	$(DOCKER_RUN) $(HADOLINT_IMAGE) hadolint Dockerfile

# --env-file /dev/null: validate the files as CI sees them, not with the values in a local .env.
COMPOSE_CONFIG := docker compose --env-file /dev/null -f compose.yaml

lint-compose: ## docker compose config on the default stack and on each opt-in override
	$(COMPOSE_CONFIG) config --quiet
	$(COMPOSE_CONFIG) -f compose.ui-approve.yaml config --quiet
	$(COMPOSE_CONFIG) -f compose.db-port.yaml config --quiet

lint-pins: ## the pgvector, Prometheus, Python and Terraform pins repeated across files must agree
	python3 scripts/check_pins.py

check-strict: ## recipes stop on a failure and run with CI unset, under this make (scripts/check_make_strict.sh)
	MAKE="$(MAKE)" scripts/check_make_strict.sh

sync-pins: ## rewrite every copy of an image pin to the one in compose.yaml or the Dockerfile (after a Dependabot bump)
	python3 scripts/check_pins.py --fix

secrets: docker-mount-check ## gitleaks over the git history (needs the full clone)
	$(DOCKER_RUN) $(GITLEAKS_IMAGE) git --config /mnt/.github/gitleaks.toml --redact --verbose /mnt

format: ## Apply ruff formatting and safe lint fixes
	uv run ruff check --fix $(PY_PATHS)
	uv run ruff format $(PY_PATHS)

test: ## pytest; PostgreSQL tests are skipped unless FABGUARD_TEST_POSTGRES_URL is set
	FABGUARD_LLM_PROVIDER=offline uv run pytest -q

test-cov: ## pytest with branch coverage and the fail-under floor (what CI runs; wants PostgreSQL)
	@test -n "$${FABGUARD_TEST_POSTGRES_URL:-}" \
		|| { echo "set FABGUARD_TEST_POSTGRES_URL, or run 'make test-pg'" >&2; exit 2; }
	$(PYTEST_COV)

test-pg: ## test-cov against a throwaway pgvector container on 127.0.0.1:$(PG_PORT), with psql from that container
	@name="fabguard-test-pg-$$$$"; \
	trap 'docker rm -fv "$$name" >/dev/null 2>&1 || true' EXIT; \
	docker run -d --name "$$name" -e POSTGRES_USER=fabguard -e POSTGRES_PASSWORD=fabguard \
		-e POSTGRES_DB=fabguard_test -p "127.0.0.1:$(PG_PORT):5432" $(PGVECTOR_IMAGE) >/dev/null; \
	ready=0; \
	for _ in $$(seq 60); do \
		if docker exec "$$name" pg_isready -h 127.0.0.1 -U fabguard -d fabguard_test >/dev/null 2>&1; then \
			ready=1; break; \
		fi; \
		sleep 1; \
	done; \
	[ "$$ready" = 1 ] || { echo "PostgreSQL did not become ready" >&2; docker logs "$$name" >&2; exit 1; }; \
	FABGUARD_TEST_POSTGRES_URL="postgresql://fabguard:fabguard@127.0.0.1:$(PG_PORT)/fabguard_test" \
	FABGUARD_TEST_PSQL="docker exec -i $(TEST_PSQL_ENV) $$name psql" \
		$(PYTEST_COV)

# Known, unfixed advisories only (no fixed release exists on PyPI as of the audit).
# CVE-2026-137940 (GHSA-rr9w-vmjp-9cg9, published 2026-12-22) is in pillow 13.0.0, the newest
# release on PyPI, with no fixed version. It is a crash in ImageMath's integer divide and modulo
# (INT32_MIN / -1). pillow is in the lock only because streamlit, matplotlib and fastembed require
# it, and nothing calls ImageMath: not FabGuard's code, and not any installed package outside Pillow
# itself (grep of site-packages). Remove the ID once a fixed pillow is published and locked.
AUDIT_IGNORES := --ignore-vuln CVE-2026-137940

# pip-audit itself comes from the `audit` dependency group in uv.lock (pyproject.toml), installed
# into a throwaway environment: its version and those of its own dependencies are locked with
# hashes, and Dependabot proposes the bumps.
audit: ## pip-audit the runtime dependencies exactly as locked in uv.lock
	@tmp="$$(mktemp)"; trap 'rm -f "$$tmp"' EXIT; \
	uv export --frozen --no-dev --no-emit-project --no-hashes --format requirements-txt -o "$$tmp" >/dev/null; \
	uv run --frozen --isolated --only-group audit pip-audit -r "$$tmp" --no-deps --disable-pip \
		--progress-spinner off $(AUDIT_IGNORES)

build: ## Build the image as $(LOCAL_IMAGE)
	docker build -t $(LOCAL_IMAGE) --build-arg VERSION=dev --build-arg REVISION=$(GIT_SHA) .

up: ## Start the full stack with Docker Compose
	@mkdir -p runs data
	docker compose up -d --build

up-ui-approve: ## Same as `up`, plus the reviewer token and the Approve button in the login-less UI (local demo only)
	@mkdir -p runs data
	docker compose -f compose.yaml -f compose.ui-approve.yaml up -d --build

up-observability: ## Same as `up`, plus Prometheus (127.0.0.1:9090), Alertmanager (:9093) and Grafana (:3000)
	@mkdir -p runs data
	docker compose --profile observability up -d --build

down: ## Stop the stack, including the observability profile (keeps the volumes)
	docker compose --profile observability down

smoke: ## Throwaway-project end-to-end test of the Compose stack (needs ports 8000/8501/9090/9093/3000 free); SMOKE_CHAOS=1 adds the PostgreSQL outage phase that CI runs
	scripts/smoke_test.sh

# `make scan` saves $(LOCAL_IMAGE) and scans the tarball; CI passes SCAN_TAR for the image it built.
# SCAN_FORMAT=sarif SCAN_OUTPUT=trivy.sarif SCAN_EXIT=0 writes a report without failing. The default
# prints one line per fixable finding and a final verdict instead of Trivy's table, which lists every
# clean Python package as well.
# --ignore-unfixed hides findings that have no fixed version, so `scan: clean` means no fixable
# CRITICAL/HIGH, not no CRITICAL/HIGH: an unfiltered scan of the image still lists the Debian findings
# without a fix (counts and date in docs/DEVOPS.md).
scan: docker-mount-check ## Trivy: fail on fixable CRITICAL/HIGH vulnerabilities in the image
	@mkdir -p runs; \
	work="$$(mktemp -d "$(CURDIR)/runs/.scan.XXXXXX")"; trap 'rm -rf "$$work"' EXIT; \
	tar="$(SCAN_TAR)"; \
	if [ -z "$$tar" ]; then docker save "$(LOCAL_IMAGE)" -o "$$work/image.tar"; tar="runs/$$(basename "$$work")/image.tar"; fi; \
	trivy() { $(DOCKER_RUN) -v fabguard-trivy-cache:/root/.cache $(TRIVY_IMAGE) image --input "$$tar" \
		--scanners vuln --severity CRITICAL,HIGH --ignore-unfixed --quiet "$$@"; }; \
	if [ "$(SCAN_FORMAT)" != table ]; then \
		out=""; if [ -n "$(SCAN_OUTPUT)" ]; then out="--output $(SCAN_OUTPUT)"; fi; \
		trivy --exit-code $(SCAN_EXIT) --format $(SCAN_FORMAT) $$out; \
	else \
		report="runs/$$(basename "$$work")/report.json"; \
		trivy --exit-code 0 --format json --output "$$report"; \
		jq -r '.Results[]? | .Target as $$t | .Vulnerabilities[]? | [.Severity, .VulnerabilityID, .PkgName, .InstalledVersion, (.FixedVersion // "-"), $$t] | @tsv' "$$work/report.json" \
			| column -t -s "$$(printf '\t')"; \
		count="$$(jq '[.Results[]?.Vulnerabilities[]?] | length' "$$work/report.json")"; \
		if [ "$$count" -eq 0 ]; then echo "scan: clean (no fixable CRITICAL or HIGH vulnerabilities)"; \
		else echo "scan: $$count fixable CRITICAL/HIGH vulnerabilities"; [ "$(SCAN_EXIT)" -eq 0 ] || exit 1; fi; \
	fi

# The upstream images are not built here, so a finding in one is fixed by a release of that project
# and a pin bump, not by a change in this repository. The target therefore reports and exits 0;
# THIRD_PARTY_EXIT=1 makes any fixable finding fail it. THIRD_PARTY=grafana scans one image.
scan-third-party: docker-mount-check ## Trivy: report fixable CRITICAL/HIGH in the pinned third-party images (advisory)
	@mkdir -p runs/third-party-scan; found=0; seen=0; \
	for ref in $(THIRD_PARTY_IMAGES); do \
		name="$${ref%%:*}"; name="$${name##*/}"; \
		if [ -n "$(THIRD_PARTY)" ] && [ "$$name" != "$(THIRD_PARTY)" ]; then continue; fi; \
		seen=$$((seen + 1)); report="runs/third-party-scan/$$name.json"; \
		$(DOCKER_RUN) -v fabguard-trivy-cache:/root/.cache $(TRIVY_IMAGE) image --scanners vuln \
			--severity CRITICAL,HIGH --ignore-unfixed --quiet --format json --output "$$report" "$$ref"; \
		$(DOCKER_RUN) $(TRIVY_IMAGE) convert --quiet --format sarif \
			--output "runs/third-party-scan/$$name.sarif" "$$report"; \
		count="$$(jq '[.Results[]?.Vulnerabilities[]?] | length' "$$report")"; \
		critical="$$(jq '[.Results[]?.Vulnerabilities[]? | select(.Severity == "CRITICAL")] | length' "$$report")"; \
		echo "$$name: $$count fixable CRITICAL/HIGH findings ($$critical CRITICAL) in $$ref"; \
		jq -r '[.Results[]? | .Type as $$t | .Vulnerabilities[]? | "\($$t) \(.PkgName)"] | group_by(.) | map("\(length) in \(.[0])") | .[]' "$$report" \
			| sort -k1,1nr | head -n 4 | sed 's/^/    /'; \
		found=$$((found + count)); \
	done; \
	if [ "$$seen" -eq 0 ]; then echo "error: compose.yaml pins no image named '$(THIRD_PARTY)'" >&2; exit 2; fi; \
	if [ "$$found" -gt 0 ] && [ "$(THIRD_PARTY_EXIT)" -ne 0 ]; then exit 1; fi

k8s-validate: ## Render every kustomization and run kubeconform (needs kubectl; the k8s workflow runs the same script)
	deploy/k8s/hack/validate.sh

k8s-up: ## Install or upgrade an overlay with the migration first (OVERLAY=overlays/local, IMAGE=repo:tag)
	deploy/k8s/hack/deploy.sh $(OVERLAY)

tf-validate: docker-mount-check ## terraform fmt -check, init -backend=false, validate and the mock-provider tests for every root module
	@$(DOCKER_RUN) -e TF_DATA_DIR=/tmp/tfdata -e TF_IN_AUTOMATION=1 --entrypoint sh $(TERRAFORM_IMAGE) -ec ' \
		terraform fmt -check -recursive -diff $(TF_DIR); \
		for root in $(TF_DIR)/bootstrap $(TF_DIR)/envs/*; do \
			[ -d "$$root" ] || continue; \
			echo "== validate $$root"; \
			terraform -chdir="$$root" init -backend=false -input=false -no-color >/dev/null; \
			terraform -chdir="$$root" validate -no-color; \
			if [ -d "$$root/tests" ]; then terraform -chdir="$$root" test -no-color; fi; \
		done'

# The init step downloads the locked aws provider; the plan step runs with no network at all. The
# work directory is under runs/ (git-ignored, and visible to the Docker VM) and is removed afterwards.
tf-nodiff: docker-mount-check ## plan the real aws provider against an applied state: Cloud Map must show no changes
	@mkdir -p runs; \
	trap '$(DOCKER_RUN) --entrypoint rm $(TERRAFORM_IMAGE) -rf runs/tf-nodiff' EXIT; \
	$(DOCKER_RUN) --entrypoint sh $(TERRAFORM_IMAGE) $(TF_DIR)/nodiff/check.sh init runs/tf-nodiff && \
	$(DOCKER_RUN) --network none --entrypoint sh $(TERRAFORM_IMAGE) $(TF_DIR)/nodiff/check.sh plan runs/tf-nodiff

# Trivy uses the checks built into its release, not a download, so the result is fixed by the pin.
tf-scan: docker-mount-check ## tflint, Checkov and Trivy config on deploy/terraform, as terraform.yml runs them
	$(DOCKER_RUN) --entrypoint sh $(TFLINT_IMAGE) -ec \
		'cd $(TF_DIR) && tflint --init >/dev/null && tflint --recursive --format compact'
	$(DOCKER_RUN) --network none $(CHECKOV_IMAGE) \
		-d $(TF_DIR) --framework terraform --compact --quiet --skip-path '.terraform'
	$(DOCKER_RUN) --network none $(TRIVY_IMAGE) config --skip-check-update --quiet \
		--severity HIGH,CRITICAL --exit-code 1 --skip-dirs '**/.terraform' $(TF_DIR)

obs-validate: docker-mount-check ## promtool and amtool: check the configs and rules, run the rule unit tests; check dashboard queries
	$(DOCKER_RUN) --entrypoint sh $(PROMETHEUS_IMAGE) -ec ' \
		promtool check rules deploy/observability/prometheus/rules/fabguard.rules.yml; \
		promtool test rules deploy/observability/prometheus/tests/fabguard.rules.test.yml'
	$(DOCKER_RUN) -v "$(CURDIR)/deploy/observability/prometheus/prometheus.yml:/etc/prometheus/prometheus.yml:ro" \
		-v "$(CURDIR)/deploy/observability/prometheus/rules:/etc/prometheus/rules:ro" \
		--entrypoint promtool $(PROMETHEUS_IMAGE) check config /etc/prometheus/prometheus.yml
	$(DOCKER_RUN) --entrypoint amtool $(ALERTMANAGER_IMAGE) check-config deploy/observability/alertmanager/alertmanager.yml
	uv run python scripts/check_observability.py
