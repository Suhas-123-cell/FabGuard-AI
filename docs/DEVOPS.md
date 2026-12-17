# FabGuard operations and delivery

This page describes how FabGuard is packaged, tested, shipped, observed and deployed, what each
layer was checked against, and what has not been done. Every command below exists in the
repository, and every layer carries one of three status words. [Last verified](#last-verified)
lists the commands that were re-run on a stated tree and date; anything not in that table was
checked earlier and is labelled as such.

| Status | Meaning |
|---|---|
| **run** | Executed end to end, on a laptop (Apple Silicon, Colima, Docker) or on a GitHub-hosted runner, and the result observed. The evidence line says which. |
| **validated** | Checked statically only (linter, schema validation, unit tests of rules, a mock-provider apply). Nothing was started. |
| **unrun** | Written but not exercised. The reason is given. |

Read the [Not here](#not-here) list before relying on any of it.

For the application itself (detector, investigation graph, evaluation) see the [README](../README.md)
and [DESIGN_SPEC.md](DESIGN_SPEC.md). Per-layer detail lives next to the code:
[deploy/k8s/README.md](../deploy/k8s/README.md),
[deploy/observability/README.md](../deploy/observability/README.md) and
[deploy/terraform/README.md](../deploy/terraform/README.md).

## Runtime architecture

One Dockerfile with two targets builds the images that run every process (`slim` for the API, worker and init, `runtime` for the UI and monitor; see [Container image](#container-image)); the command is chosen per service.

```mermaid
flowchart LR
  subgraph clients["Producers and people"]
    mon["fabguard-monitor<br/>or any producer"]
    ui["Streamlit UI :8501<br/>replay, review"]
    rev["Reviewer<br/>(API, reviewer token)"]
  end
  subgraph app["FabGuard images, uid 10001, read-only root"]
    api["API :8000<br/>/livez /readyz /metrics"]
    worker["Worker<br/>claims deliveries, LangGraph<br/>:9100 /metrics /livez"]
    init["fabguard-init<br/>migrations, index corpus"]
  end
  pg[("PostgreSQL 16 + pgvector<br/>incidents, deliveries,<br/>checkpoints, passages")]
  vol[("Evidence artifacts<br/>shared volume")]
  llm["LLM provider<br/>(offline template by default)"]
  prom["Prometheus :9090"] --> graf["Grafana :3000"]
  prom --> am["Alertmanager :9093<br/>groups alerts, posts them to the<br/>local alert-sink webhook;<br/>no e-mail, chat or paging"]

  mon -->|"POST /v1/events"| api
  ui -->|"reads via API"| api
  ui -->|"replay writes artifact"| vol
  rev -->|"POST .../approve"| api
  api --> pg
  worker -->|"claim, lease, checkpoint"| pg
  init --> pg
  api -.->|"read-only"| vol
  worker -.->|"read-only"| vol
  worker -->|"bounded: 2 calls"| llm
  prom -.->|"scrape"| api
  prom -.->|"scrape"| worker
```

Ports and probes:

| Process | Port | Liveness | Readiness | Metrics |
|---|---|---|---|---|
| API | 8000 | `GET /livez` (no database) | `GET /readyz` (database; `/health` is an alias) | `GET /metrics` |
| Worker | 9100 (`FABGUARD_WORKER_METRICS_PORT`, 0 or unset disables) | `GET /livez` (poll-loop progress; 503 when stalled) | `GET /livez` (the Kubernetes readiness probe; the same endpoint as liveness) | `GET /metrics` |
| UI | 8501 | `GET /_stcore/health` | same | none |

Behaviour the operations depend on (all implemented and covered by tests; see `src/fabguard/observability.py`,
`worker.py`, `resilience.py`):

- **Logs.** `FABGUARD_LOG_FORMAT=json` writes one JSON object per line to stdout, with `request_id`
  on request logs. `X-Request-ID` is honoured if it matches `^[A-Za-z0-9._-]{1,128}$`, otherwise
  generated, and echoed on the response. Every request produces one `fabguard.access` line
  (`method`, `route`, `status`, `duration_ms`, `client`). Authenticated requests also carry the
  caller's `subject` and `role`, never the token, so a reviewer's approval or a burst of 401s can be
  attributed. `client` is the peer address; behind a proxy uvicorn substitutes `X-Forwarded-For`
  only for peers listed in `FORWARDED_ALLOW_IPS` (default 127.0.0.1), so set that variable to the
  load balancer's address range or every line shows the load balancer. The ECS API task definition
  sets it to the public subnet CIDRs (`load_balancer_cidrs`); the Compose file and the Kubernetes
  manifests do not set it. Bearer tokens, URL
  passwords and the configured token and key values are redacted from every formatted line.
  uvicorn's own start-up lines come out before the app factory runs and stay in uvicorn's text
  format. The API serves no `/docs`, `/redoc` or `/openapi.json`.
- **Metrics.** `fabguard_http_requests_total{method,route,status}` (route template, never the raw
  path; a request that matches no route, such as a 404 on an unknown path, is labelled
  `unmatched`), `fabguard_http_request_duration_seconds`, `fabguard_events_ingested_total{result}`,
  `fabguard_approvals_total{result}`, `fabguard_investigations_total{outcome}`,
  `fabguard_investigation_duration_seconds`, `fabguard_deliveries_pending` and
  `fabguard_worker_last_poll_timestamp_seconds`. `fabguard_deliveries_pending` is the same
  database-wide number on the API and the worker, so always aggregate it with `max()`.
- **Shutdown.** On SIGTERM the worker stops claiming work and lets the in-flight investigation run
  for `FABGUARD_WORKER_SHUTDOWN_GRACE_SECONDS` (20). After that it hands the delivery back, without
  spending an attempt, at the next graph-node boundary, and exits 0. The stop is checked before a
  node starts; after a node only ownership of the lease is checked, so a finished LLM call is
  saved to the checkpoint and not made again on the retry. A SIGKILL loses nothing: the
  lease expires and the delivery is reclaimed, though that spends an attempt. A graph node makes at
  most one LLM call, and a call that fails after SIGTERM is not retried, so the worst case stop time
  is the grace period plus one `FABGUARD_LLM_TIMEOUT_SECONDS` (20 + 25 = 45 s with the shipped
  settings). The worker's stop timeout is 60 s in Compose, Kubernetes and ECS; keep it above that
  sum if either setting is raised. The API and UI hold no work that outlives a request and use
  shorter budgets than the worker.
- **Retries.** A provider outage or a lost database connection releases the delivery with a 15 s
  delay and no attempt spent, and the retry resumes from the LangGraph checkpoint. Because no attempt
  is spent, a counter ends it: after 50 such releases of one delivery (about 12 minutes of outage at
  the 15 s delay) the delivery is dead-lettered. Its revision and incident are marked failed in the
  same transaction, its `last_error` reads "gave up after 50 infrastructure errors ...", and the
  worker counts it as `dead`, which `FabGuardInvestigationsFailing` watches. A provider that
  rejects the credentials or model (HTTP 401, 403, 404) is the same failure for every incident, so
  it is released the same way but held back for 5 minutes (so 50 releases take about 4 hours), and
  it never becomes a saved report. A database that refuses the worker's role or lacks a table or
  column (a missing grant or migration) is treated the same way. Other failures retry with a 5 s backoff that doubles per attempt
  (5 s, 10 s, 20 s) up to 60 s, and are dead-lettered after 3 attempts; dead-lettering fails the
  revision and the incident in the same transaction, so the incident accepts a new investigation
  request (no report is produced). A delivery whose incident is locked by another worker waits 5 s. A worker that finishes after its revision was dead-lettered cannot save a report for it: the save is refused and the revision stays failed.
  The reverse also holds: if the report was already saved when a later step failed (the worker died
  between saving the report and completing the delivery, or the database dropped at that moment),
  closing the delivery finds the saved report and marks the delivery completed, not dead, and the
  incident keeps its report.
  The four delays (5 s doubling to a 60 s cap, 5 s contended, 15 s infrastructure, 300 s
  configuration) are constants in `worker.py`. The lease is renewed at every graph-node boundary, so
  it only has to outlast one node. A database error while recording an outcome counts as an
  infrastructure error (the lease expires and the delivery is reclaimed). A lease that expires three
  times (a worker killed by the OOM killer, for example) is dead-lettered when it is next claimed.
  After five consecutive infrastructure errors the worker exits 1 so a supervisor restarts it.
  Domain failures (invalid model output, empty retrieval, the investigation deadline) still become
  an insufficient-evidence report; a provider outage does not.
  On Kubernetes that exit is a container crash, so the kubelet restarts it with its own back-off
  (10 s, doubling to 5 minutes): after a database outage of a minute or two the worker can stay in
  `CrashLoopBackOff` for minutes after the database is back. It was seen that way once on kind, and
  recovered at once after `kubectl -n fabguard delete pod -l app.kubernetes.io/component=worker`.
  The pod also reads Ready until the worker exits, because `/livez` only tracks the poll loop.
- **Requests.** The API refuses a body over 64 KiB with a 413 before anything reads it (by declared
  length, and by counting a streamed body); a proxy in front should set its own limit too. The body
  is parsed after the caller is authenticated and holds the role, so an anonymous caller gets 401
  whatever it sends. A validation failure is a 422 that names the field and the reason and never
  echoes the value sent (a NaN or Infinity in a prediction is a 422 like any other bad number). A
  malformed incident id is a 404 on every incident route, approving a report revision that does not
  exist is a 404, and approving an older one is a 409 with code `stale_revision`.
  `GET /v1/incidents?state=&limit=&offset=` (analyst and reviewer) lists incidents newest first, at
  most 100 a page, so a reviewer can find the ones waiting without knowing an ID; each row carries a
  `ticket_count`. Incident `state` is `pending`, `investigating`, `review` or `failed` and stays
  `review` after an approval: the tickets, not the state, record that a report was approved, so
  "awaiting approval" means state `review` with a `ticket_count` of 0. Idempotency keys share unique
  columns with keys the server derives from them (`event:<sha256>` for a first revision's request
  key, `investigation:<sha256>` for an investigation's delivery key), so a caller may not use the
  prefix `event:` in an investigation request or `investigation:` in an event; either is a 422. A
  repeated `POST /v1/events` returns the same incident shape as the first call (reports,
  investigations and tickets included), with `created: false`.
- **Schema.** `fabguard-init` applies `migrations/*.sql` and indexes the reference corpus under a
  session advisory lock, so concurrent runs are safe. Run it once, before the API and worker of a
  new image start: the image needs migration 006. Each script runs once. Its filename and the sha256
  of the file go into `schema_migrations` (with first and last applied time), and a script recorded
  with the same hash is skipped on later runs, because even a no-op `ADD COLUMN IF NOT EXISTS`
  takes an exclusive table lock. If a recorded file has changed since it was applied, `fabguard-init`
  stops with `MigrationDrift` before running anything; put a schema change in a new numbered file.
  A script that has to run waits at most 5 s for a table lock (`lock_timeout`) and is retried up to
  6 times, so a long reader transaction makes init fail with a lock error instead of an `ALTER`
  queueing behind it and blocking every other query on the table. A database created before the
  ledger existed has no rows, so its scripts all run once more (they are idempotent SQL) and are
  recorded; that path is by construction and was not tried on an old database. The worker does not
  run any DDL at start (the checkpoint tables come from `fabguard-init`), so a worker started
  against a database that `fabguard-init` never initialised fails instead of creating tables.
- **Artifacts.** The API and worker read the evidence file the UI replay wrote, so every service
  that reads artifacts must mount the same volume as the producer. A missing file gives the API a
  503, not an integrity error.
- **Database faults in the API.** A lost connection, a timeout or a server shutting down answers
  503 "runtime database unavailable". Any other database error (a missing grant, table or column,
  a constraint the code did not expect) answers 500 "runtime database error", because retrying
  will not help and it should count as a defect. Both are logged with the driver's error class,
  the first line of its message and the route template; neither response body carries them.
- **The monitor's submissions.** `fabguard-monitor --submit` posts alarms from one background
  thread with a queue of 8, so an API outage does not pause the stream it is reading. The alarm
  line says the submission is queued and the outcome follows as a separate `submission` line. With
  the queue full, further alarms are reported as not submitted and their evidence stays on disk.

## Delivery architecture

```mermaid
flowchart LR
  dev["Developer<br/>pre-commit: ruff, gitleaks"] -->|"pull request"| ci
  subgraph ci["ci.yml (also on push to main)"]
    direction TB
    lint["lint: ruff, shellcheck,<br/>actionlint, hadolint, compose"]
    sec["secrets: gitleaks"]
    test["test: pytest + PostgreSQL,<br/>branch coverage floor"]
    obs["observability: promtool,<br/>dashboard queries"]
    aud["audit: pip-audit"]
    img["image: build linux/amd64"] --> scan["scan: Trivy,<br/>fixable CRITICAL/HIGH"]
    img --> smoke["smoke: Compose stack"]
  end
  dev --> side["codeql.yml, k8s.yml,<br/>terraform.yml"]
  ci -->|"merge to main"| tag["git tag vX.Y.Z"]
  tag --> rel["release.yml<br/>verify tag, push runtime and slim by digest,<br/>Trivy and run on amd64+arm64, smoke amd64,<br/>then tag, SBOM, provenance"]
  rel --> ghcr[("ghcr.io/suhas-123-cell/<br/>fabguard-ai")]
  rel --> gh["GitHub release"]
  gh -.->|"manual dispatch, main only"| dep["deploy-aws.yml<br/>OIDC, build, scan, run, push to ECR,<br/>SBOM, provenance, migrate, roll out, smoke"]
  dep --> aws[("AWS: ECS Fargate<br/>never applied")]
  ghcr -.->|"image reference"| k8s["Kubernetes overlays<br/>(local run on kind;<br/>production is a sketch)"]
```

`release.yml` pushes both image targets by digest only, Trivy-scans each platform's manifest of both,
runs them on amd64 and arm64, smoke-tests the pair on amd64 in the roles Compose gives them, and only
then applies the release tags and the attestations.
`deploy-aws.yml` builds its own `linux/amd64` image, scans it with Trivy and runs it, and only then
pushes it to ECR, writes an SBOM of it and a GitHub provenance attestation for the pushed digest; it
does not pull the GHCR image, so the release's attestation does not describe what runs on ECS. Neither workflow has run (see [Not here](#not-here)).

## Verification at a glance

Statuses and one line of evidence per layer. Every number, commit and run id lives in
[Last verified](#last-verified), tagged with what it was observed on; this table does not repeat them.

| Layer | Status | Evidence in one line |
|---|---|---|
| Container image | **run** | Two Dockerfile targets, `slim` (API, worker, init) and `runtime` (everything, for the UI and the monitor). Both built, hadolint clean, ran in Compose; `runtime` also ran on kind. Built for arm64 on the laptop and for amd64 on GitHub. Trivy found no *fixable* CRITICAL/HIGH in either; it does report CRITICAL and HIGH findings that have no fix yet, the same on both (see [Container image](#container-image)). |
| Docker Compose | **run** | `make smoke` passed against the live stack, including Prometheus, Alertmanager (delivery of a synthetic alert to the local webhook receiver) and Grafana, on the laptop and in CI. With `SMOKE_CHAOS=1` it passed locally, including a real database outage. |
| CI (`ci.yml`) | **run** on GitHub | All 8 jobs green on a pushed `main` commit: both image targets built for amd64, the tests with PostgreSQL, the Trivy gate on both images and the Compose smoke test. Each job's command was also run locally. |
| Release (`release.yml`) | **unrun** | No tag pushed, so the workflow never ran. Tag-verification logic checked in bash; the CI-success query and the per-platform manifest lookup were run by hand (see [Release](#release)). Nothing built, pushed or attested. |
| Observability | **run** | Live Prometheus, Alertmanager and Grafana; the alert rules are unit-tested; on real faults, `FabGuardDatabaseUnreachableFromApi` fired and resolved in a `SMOKE_CHAOS=1` run, and `FabGuardWorkerDown` fired on an earlier revision (a worker stopped on purpose). `chaos.yml` has never run on GitHub. |
| Kubernetes, local overlay | **run** | Deployed on kind on the laptop (replay to approved ticket, NetworkPolicy, HPA, on an earlier revision) and by `k8s.yml` on a GitHub runner (the deploy and probe job passed, and an API restart dropped no requests). |
| Kubernetes, production overlay | **validated** | Renders, passes kubeconform. Never applied. |
| AWS Terraform | **validated** | fmt, validate, a mock-provider apply (`terraform test`), tflint, Checkov and Trivy config. Never applied. |
| `terraform.yml`, `k8s.yml`, `codeql.yml` | **run** on GitHub | Green on a pushed `main` commit. `terraform.yml` never plans or applies. |
| `deploy-aws.yml` | **unrun** | actionlint only. Needs an AWS account and `AWS_DEPLOY_ROLE_ARN`. |
| Security and supply chain | **run** | Scanners ran on a laptop and in CI; CodeQL and Dependabot version updates ran on GitHub. SBOM and attestations (`release.yml`) have not run. |

### Last verified

Every row in the two tables below was observed on one commit, **`8644876`** (2026-12-17), the last
commit that changed code, workflows or infrastructure. The laptop is Apple Silicon (aarch64) with
Colima, Python 3.12 and uv, and its checks ran on a clean checkout of that commit; the amd64 results
are GitHub's.

A commit cannot contain evidence about itself, so the commit that adds this page is not `8644876`
and is not covered by these rows. Commits after `8644876` changed documentation only. If
`git log 8644876..HEAD --stat` shows anything else, this section is out of date for those files.

**GitHub Actions, on `8644876`.**

| Workflow | Run | Result |
|---|---|---|
| CI | [49990462496](https://github.com/Suhas-123-cell/FabGuard-AI/actions/runs/49990462496) | success, all 8 jobs |
| CI, tests | same run | 382 passed, 3 skipped, 78.86% branch coverage (floor 73%) |
| CI, smoke (linux/amd64) | same run, job 154094396711 | SMOKE TEST PASSED (77 checks) |
| CI, Trivy gate | same run, job 154094396772 | no fixable CRITICAL or HIGH in `runtime` or `slim` |
| Terraform | [49990462574](https://github.com/Suhas-123-cell/FabGuard-AI/actions/runs/49990462574) | success, all 5 jobs |
| Terraform, mock apply | same run | `terraform test`: 4 passed, 0 failed |
| Terraform, Checkov | same run | 445 passed, 0 failed, 29 skipped |
| Kubernetes | [49990462676](https://github.com/Suhas-123-cell/FabGuard-AI/actions/runs/49990462676) | success: render and validate, then deploy to kind |
| Kubernetes, rollout | same run, job 154092721987 | 2650 requests during an API restart, none failed |
| CodeQL | [49990462646](https://github.com/Suhas-123-cell/FabGuard-AI/actions/runs/49990462646) | success: python and actions |
| Dependabot Updates | [49990655940](https://github.com/Suhas-123-cell/FabGuard-AI/actions/runs/49990655940) | success |
| Release, AWS deploy, chaos | none | never run |

**Laptop, on `8644876`.**

| Check | Command | Result |
|---|---|---|
| Tests with PostgreSQL | `make test-pg` | 384 passed, 1 skipped, 78.91% branch coverage |
| Tests without PostgreSQL | `uv run pytest -q` | 344 passed, 41 skipped |
| Lint | `make lint` | no findings; 16 pinned images agree |
| Compose files | `docker compose config -q`, alone and with `compose.ui-approve.yaml` | both valid |
| Observability | `make obs-validate` | 15 rules, rule tests pass, `amtool` accepts the config, 36 queries ok |
| Compose smoke test | `make smoke` | SMOKE TEST PASSED (77 checks) |
| Smoke test with a database outage | `SMOKE_CHAOS=1 make smoke` | SMOKE TEST PASSED (92 checks) |
| Image targets | `scripts/check_images.sh` on `slim` and `runtime` | passed |
| Image vulnerability gate | `make scan`, both images | no fixable CRITICAL or HIGH |
| Image findings without a fix | Trivy without `--ignore-unfixed`, both images | 2 CRITICAL, 71 HIGH in each |
| Image SBOM | `make scan SCAN_FORMAT=cyclonedx SCAN_OUTPUT=runs/sbom.cdx.json SCAN_EXIT=0` | CycloneDX 1.7, 202 components |
| Dependency audit | `make audit` | no known vulnerabilities, 4 advisories ignored |
| Secret scan | `make secrets` | no leaks in the history |
| Terraform | `make tf-validate` | fmt clean, both roots valid, `terraform test` 4 passed |
| Terraform lint | `tflint --recursive` (0.66.0) | no issues |
| Terraform scanners | Checkov 3.4.15; Trivy 0.77.0 config | 445 passed, 0 failed, 29 skipped; 0 HIGH or CRITICAL |
| Kubernetes manifests | `make k8s-validate` | 27 resources valid in each of base, local, production; 7 in the monitoring example |

**How to read the rows.**

- One run each. Nothing here is a repeat series, and timings are not recorded.
- The local images are arm64. The amd64 images were built, scanned and run only by GitHub.
- The test skips: `tests/test_real_data.py` needs the downloaded dataset and the trained model,
  which CI does not have (3 skipped there); the laptop has them and skips only the `bge` embedder
  test. Without PostgreSQL the PostgreSQL-gated tests skip too. Every test uses the offline LLM
  provider.
- The Trivy gate passes `--ignore-unfixed`: "no fixable" is not an empty report. The 73 findings
  without a fix are Debian 12.15 packages (64 `affected`, 8 `fix_deferred`, 1 `will_not_fix`); see
  [Container image](#container-image).
- The chaos run stops PostgreSQL: `/readyz` answers 503 while `/livez` stays 200,
  `FabGuardDatabaseUnreachableFromApi` goes pending, then firing, reaches the webhook, and the
  receiver is told it resolved after PostgreSQL returns. The Alertmanager inhibit rules were in
  place for this run; no inhibited alert was observed, because none of the symptom alerts fires
  within the phase.
- `terraform test` applies `envs/dev` against mock providers. It is not a plan and not AWS; see
  [AWS (Terraform)](#aws-terraform).
- `make secrets` reads the git history, not the working tree.
- The four ignored advisories are for orjson, each with its reason in the `audit` target.

**Observed before `8644876` and not repeated on it.** These are history, not current evidence:

- A real worker-down outage (`FabGuardWorkerDown` fired about 135 s after a worker was stopped).
- The full manual kind exercise: replay to ticket, NetworkPolicy, Pod Security, HPA, SIGTERM.
- A laptop kind deploy with `rollout-test.sh` (1073 requests, none failed), before the three
  database roles.
- An offline `terraform plan` of `envs/dev` (137 resources for the defaults), before the mirror
  repository was added.
- The README's "See alarm to ticket without the dataset" recipe by hand (`make smoke` runs the same
  sequence on every run).
- Checks of tool behaviour rather than of this tree: `docker buildx imagetools create` keeps an
  index digest when it copies (against a local registry), the per-platform manifest lookup used by
  `release.yml` (against a public multi-arch image), and the AWS CLI image running as uid 10001 on
  a read-only root filesystem.

**Not run at all:** `release.yml`, `deploy-aws.yml` and `chaos.yml` on GitHub; anything against an
AWS account; any run against a real LLM provider; a gitleaks scan of the working tree.

## Container image

**What exists.** `Dockerfile`: multi-stage with two targets, both base images pinned by digest
(python 3.12 slim-bookworm, uv 0.11.16). `runtime` (the last stage, so the default) holds everything
and serves the Streamlit UI, `fabguard-replay` and `fabguard-monitor`. `slim` (`--target slim`)
leaves out the six packages that only those three import (streamlit, pyarrow, pandas, matplotlib,
scipy, scikit-learn) and their exclusive dependencies, 29 packages in all, plus `app.py` and
`reports/`, and serves the API, the worker and `fabguard-init`. `scripts/check_images.sh` imports
exactly those three modules in a `docker run` and asserts the excluded packages are absent from
`slim` and importable in `runtime`; the CI image job runs it on every build. Compose runs `slim`
for `init`, `api`, `worker` and `alert-sink` and `runtime` for `ui` and `monitor`, and the release
publishes both (`<version>` and `<version>-slim`) after testing them in those roles. Kubernetes and
ECS still run `runtime` for every workload (moving them to `slim` means a second image in ECR, the
overlays and the deploy workflow). The builder runs
`uv sync --frozen --no-dev --no-editable`: every runtime dependency comes from `uv.lock` with its
sha256 checked. `uv.lock` does not record build requirements, and the project itself is built from
source in an isolated environment, so `pyproject.toml` pins the build backend and its dependencies
(`hatchling` and five more) to exact versions in `[build-system]`. Those are version pins, not
hashes: a hash-checked build needs a hashed build constraint passed to uv in the Dockerfile, which is
not done. They are bumped by hand, together; the pins were checked by building the wheel
with `uv build --wheel` (uv requested exactly those versions); the image build with them was not run. The runtime
stages copy only the virtualenv (no uv, pip or build tools), prune third-party `tests/`
directories and run `apt-get upgrade` so fixable Debian CVEs in the pinned base are patched at
build time. User and group `10001:10001`, no home, no shell, app code root-owned, only `/app/runs`
writable. It works with a read-only root filesystem. OCI labels take `VERSION`, `REVISION` and
`CREATED` build arguments. The images have no `HEALTHCHECK` of their own, because each runs several
different commands; Compose, Kubernetes and ECS each define the check per service.
`.dockerignore` is an allow-list. The `bge` extra is not installed, so the image uses the `hash`
embedder.

**Size, measured 2026-12-17** on a local build (arm64, Colima), before the latest dependency-free
changes to the Dockerfile's comments. `runtime`:
`docker images` reports 1.26 GB on disk, `docker image inspect` Size is 274084417 bytes (274 MB) and
`/opt/venv` is 741 MB. `slim`: 550 MB on disk, Size 113452018 bytes (113 MB) and `/opt/venv` 214 MB.
(The inspect size is the image store's size, not the uncompressed layer total that `docker images`
shows.) The `runtime` virtualenv is mostly pyarrow, scipy, pandas, scikit-learn, numpy, matplotlib
and streamlit; the data-pipeline dependencies are in `runtime` because `fabguard-train` and
`fabguard-audit` run from it. These are single measurements; re-measure after any dependency change.

**Commands.**

```bash
make build                      # docker build -t fabguard-ai:local (the runtime target) with VERSION/REVISION build args
docker build --target slim -t fabguard-ai:local-slim .      # the slim target (make up builds both)
scripts/check_images.sh fabguard-ai:local-slim fabguard-ai:local   # import and absence checks
make lint-docker                # hadolint, pinned image
make scan                       # Trivy on fabguard-ai:local: fail on fixable CRITICAL/HIGH (--ignore-unfixed)
docker save fabguard-ai:local-slim -o runs/image-slim.tar && make scan SCAN_TAR=runs/image-slim.tar   # the same gate on slim
make audit                      # pip-audit of the locked runtime dependencies
```

**Status: run.** Both targets built, hadolint reports nothing, `make audit` finds no known
vulnerabilities, and `make scan` was clean on `fabguard-ai:local` and on `fabguard-ai:local-slim`
(Last verified). CI built both linux/amd64 images, ran `scripts/check_images.sh` on them and its Trivy
job gated both (Last verified).

**What the gate does not say.** `make scan` and the CI scan job pass `--ignore-unfixed`, so they
fail only on CRITICAL or HIGH findings that already have a fixed version; "clean" means exactly
that. Without the filter, Trivy 0.77.0 reports CRITICAL and HIGH findings on the local arm64
`runtime` image, and the same on `slim` (the Debian layer is shared), none with a fix in Debian 12;
the counts are in [Last verified](#last-verified). CRITICAL: `libsqlite3-0`
CVE-2025-7458 and `zlib1g` CVE-2023-45853, and HIGH findings in the Kerberos libraries (14 each in
four packages), `libsqlite3-0`, `dpkg`, `gzip`, `libacl1`, `libncursesw6`, `libtinfo6`,
`libsystemd0`, `libudev1`, `ncurses-base`, `ncurses-bin` and `perl-base`. The number depends on the
database date. The package breakdown is from an earlier run on the same image content. They come from the Debian base layer, not from the Python dependencies (pip-audit
reports none). Nothing is suppressed in a `.trivyignore`, so the gate rechecks them whenever
Debian ships a fix. In the image the Kerberos libraries are depended on by `libtirpc3`; whether any affected code
path is reachable from FabGuard was not analysed, and no package was removed to shrink the list. The
`audit` target
ignores four orjson advisories, PYSEC-2026-4403 to 4406, that have no fixed release. orjson is
required by langsmith and is imported at runtime (langchain-core loads langsmith), but no FabGuard
code calls it, LangSmith tracing is off (no `LANGSMITH_*` or `LANGCHAIN_*` variable is set anywhere
in the repository), and langgraph and langgraph-sdk use `meteorjson`. This is a reachability
argument from reading the sources, not a proof. `/app/x` and
`/opt/venv/x` writes fail with permission denied inside the image; `/app/runs/x` succeeds.

Not done: the amd64 images were built and run only by GitHub Actions, never on this machine
(aarch64); no CVE scan beyond Trivy's vulnerability scanner; the `apt-get upgrade` layer makes the image depend on the Debian archive on the build date,
so it is not bit-for-bit reproducible. Delete the layer when the base digest is bumped.

## Docker Compose

**What exists.** `compose.yaml` runs PostgreSQL 16 + pgvector (digest-pinned), `init` (one of two
services with a build section: it builds the `slim` image for itself, `api`, `worker` and
`alert-sink`; it migrates as the database owner), `db-roles` (a one-shot job that runs after `init`
and creates three data-only database roles, using `deploy/k8s/base/config/runtime_role.sql`), `api`,
`worker`, `ui` (the other build section: it builds the full `runtime` image for itself and the
`monitor`), and two optional profiles: `tools` (the `monitor`) and `observability` (Prometheus,
Alertmanager, a local webhook receiver `alert-sink` and Grafana). Each process type connects as its
own role, with per-table grants and no `CREATE` on schema `public`: `fabguard_app` for the API (the
only role that can insert approvals and tickets; `FABGUARD_RUNTIME_DB_USER`/`_PASSWORD`),
`fabguard_worker` for the worker (`FABGUARD_WORKER_DB_USER`/`_PASSWORD`) and `fabguard_ui` for the
UI and the monitor (`FABGUARD_UI_DB_USER`/`_PASSWORD`; replay uses the same role), all with LOCAL-ONLY
default passwords. Each role is still shared by every replica of its process type. Only `init` and
`db-roles` use the owner. There are two networks: `db` holds PostgreSQL and the services that open a
database connection (`init`, `db-roles`, `api`, `worker`, `ui`, `monitor`), and the default network
carries HTTP between the API, worker, UI and the observability containers. Prometheus, Alertmanager,
Grafana and the alert sink are on the default network only and cannot reach PostgreSQL. The
per-process role separation holds only while `POSTGRES_PASSWORD` is not the published default: the
API, worker, UI and monitor containers can reach PostgreSQL, and the owner (a superuser) accepts the
default password. Every app service has
`read_only`, a 64 MB `/tmp` tmpfs, `cap_drop: ALL`, `no-new-privileges`, `init`, CPU, memory and pid
limits and a healthcheck (api `/readyz`, ui `/_stcore/health`, worker `/livez` on 9100). Order is
`init` completed, then `api` healthy, then `ui` and `monitor`. Worker `stop_grace_period` is 60 s.
Host ports bind to 127.0.0.1. The API and worker mount `runs/` read-only; only the UI mounts `data/`.

It starts with no configuration. The defaults for the database password and the three role tokens
are marked LOCAL-ONLY in the file and must not be used anywhere a network can reach; the API
refuses to start with the placeholder tokens unless `FABGUARD_ALLOW_INSECURE_DEFAULTS=true` is set,
so the Compose file sets `FABGUARD_ALLOW_INSECURE_DEFAULTS` to `true` by default for its
placeholder tokens (set it to `false` to have the API insist on real ones). The LLM
provider defaults to `offline`, so no key is needed. The model is only needed by the UI Replay view
and `fabguard-replay`; without it the stack starts and the Replay page shows a warning.

```bash
make up                        # mkdir -p runs data; docker compose up -d --build
make up-observability          # the same plus Prometheus 127.0.0.1:9090, Alertmanager :9093 and Grafana :3000
make smoke                     # throwaway project fabguard-smoke; needs ports 8000, 8501, 5432, 9090, 9093, 3000
make down                      # stops everything, keeps the volumes
docker compose --env-file /dev/null config -q     # file is valid
```

UI 127.0.0.1:8501, API 127.0.0.1:8000. Override ports with `FABGUARD_API_PORT`, `FABGUARD_UI_PORT`,
`FABGUARD_POSTGRES_PORT`, `FABGUARD_PROMETHEUS_PORT`, `FABGUARD_ALERTMANAGER_PORT`,
`FABGUARD_GRAFANA_PORT`. The Grafana admin
password is `FABGUARD_GRAFANA_ADMIN_PASSWORD` (LOCAL-ONLY default). `runs/` is a bind mount written
by the container user: macOS (Docker Desktop, Colima) maps ownership and needs nothing. On Linux run
`FABGUARD_UID=$(id -u) FABGUARD_GID=$(id -g) docker compose up -d --build` after `mkdir -p runs data`;
`make` does both for you. Colima shares only `$HOME` with its VM, so keep `runs/` and `data/` there.

**`make smoke`** (`scripts/smoke_test.sh`) uses its own Compose project, random role tokens and the
offline provider, then checks: the probes, request ids in the JSON logs, the non-root image user,
role boundaries (401, 403, 400), one event through the worker to a report and an approved ticket
with idempotent replays, `/metrics` on both processes with no secret or raw incident id in them,
the worker's `/livez` and heartbeat gauge, which credentials each container holds (the worker no
role token, the UI no reviewer token or LLM key by default, the API no LLM key), all four Prometheus
targets (API, worker, Prometheus, Alertmanager), Prometheus's link to Alertmanager, delivery of a
synthetic alert to the webhook receiver, the Watchdog heartbeat, the database role boundaries (the
API, worker and UI each connect as their own role, none is a superuser, none can drop, alter or
create a table, truncate or delete, only the API role can insert approvals and tickets and nobody
can update them; the owner recorded every migration in `schema_migrations`), every alert rule
loaded and evaluating (it waits for each
rule group's first evaluation instead of reading the rules once), every dashboard query and the
Grafana datasource. It tears the project down, volumes included, and dumps logs on
failure. **It does not exercise the detector.** No model or dataset exists on a fresh clone, so the
evidence artifact is a 10-second synthetic recording run through the real `replay_recording()` with
a throwaway healthy-reference detector. Everything after the detector is the real code; the result
says nothing about detection quality.

**Status: run.** The smoke test passed locally, with and without `SMOKE_CHAOS=1`, and in the CI
smoke job on a GitHub-hosted Linux runner (amd64); the check counts and the commit are in
[Last verified](#last-verified). These are single runs, not a repeat series. An earlier version of
the test read the rule list once and failed 2 of 4
runs because Prometheus had not yet evaluated every rule group; it now polls until all rules report
health `ok`. Alertmanager's delivery is checked for a synthetic alert posted to it, and the
`SMOKE_CHAOS=1` phase checks that Prometheus's own rule firing reaches the webhook (see
[Observability](#observability)); the default smoke test, including the CI job, does not run that
phase. On an earlier revision a worker stopped on purpose exited 0 and `FabGuardWorkerDown` fired
about 135 s later. Not covered: a Linux developer host with a bind-mounted `runs/` (the
Linux uid case was simulated on a VM-local directory owned by uid 1001), `docker compose up
--no-build` against a registry image, and a browser session against the UI (it was driven through
Streamlit's `AppTest` and the replay command inside the container).

Known gaps in this layer:

- The `ui` service receives the producer and analyst tokens (it submits replays and requests
  investigations) but no LLM key and no reviewer token. `compose.yaml` on its own cannot pass the
  reviewer token to the UI, whatever is in the environment or `.env`: the Approve button is a
  separate file, `compose.ui-approve.yaml` (`make up-ui-approve`), which sets the flag and the
  token together. Use it for a local demo only; with it, anyone who can reach `127.0.0.1:8501`
  approves as the reviewer. By default approve through the API (see the README). The UI has no
  login and must not be exposed beyond localhost.
- The worker healthcheck proves the poll loop is progressing (it uses `/livez`), not that
  investigations succeed.

## Continuous integration

**What exists.** `.github/workflows/ci.yml` (`CI`), on push to `main`, pull requests and manual
dispatch. Workflow permissions are `{}` with per-job grants, every action is pinned to a full commit
SHA with the version in a comment, jobs have timeouts, and a newer push cancels a superseded
pull-request run. Jobs:

| Job | What it runs | Local equivalent |
|---|---|---|
| `lint` | ruff check and format on the whole repository (the Kaggle notebook is excluded in `pyproject.toml`), shellcheck, actionlint, hadolint, `docker compose config --quiet`, the repeated-pins check | `make lint`, `make lint-pins`, plus `docker compose --env-file /dev/null config -q` for the compose step |
| `secrets` | gitleaks over the full history with `.github/gitleaks.toml` | `make secrets` |
| `test` | pytest with branch coverage against a pgvector service container, fail under 73% | `make test-pg` |
| `observability` | promtool config, rules and rule unit tests; `amtool check-config` on the Alertmanager config; dashboard and alert queries checked against the real metric classes | `make obs-validate` |
| `audit` | pip-audit of the locked runtime dependencies | `make audit` |
| `image` | Buildx build of both Dockerfile targets (`runtime` and `slim`), linux/amd64, GitHub Actions layer cache, `scripts/check_images.sh` on the pair, both saved as artifacts | `make build`, `docker build --target slim`, `scripts/check_images.sh` |
| `scan` | Trivy 0.77.0 on the `runtime` image: SARIF to code scanning (not for fork PRs), then fail on fixable CRITICAL/HIGH; the same gate on the `slim` image | `make scan`, `make scan SCAN_TAR=...` |
| `smoke` | loads both images and runs `scripts/smoke_test.sh` | `make smoke` |

Also: `.pre-commit-config.yaml` (ruff, hygiene hooks, gitleaks; `pre-commit install` to use it),
`.github/dependabot.yml` (uv, github-actions, docker, docker-compose and Terraform, weekly and
grouped), `CODEOWNERS` and a pull-request template. Tool images in the `Makefile` are pinned by
digest and run through Docker, so besides Docker and uv nothing needs installing. Dependabot cannot
see those pins; bump them by hand.

`make setup` installs the locked dev environment. `make format` applies ruff. The Docker-based tool
targets (`lint-shell`, `lint-workflows`, `lint-docker`, `obs-validate`, `tf-validate`) bind-mount
the checkout; outside CI they first check that Docker can see it and stop with a message that
says so if it cannot (Colima and Lima share only `$HOME` by default).

`.github/workflows/chaos.yml` runs the `SMOKE_CHAOS=1` smoke test weekly (Mondays 03:17 UTC) and on
manual dispatch. It has never run on GitHub.

**Status: run on GitHub.** `ci.yml` ran on a pushed `main` commit and all eight jobs
passed (the run, the commit and the numbers are in [Last verified](#last-verified)): the amd64 build
of both image targets and its artifact hand-off to `scan` and `smoke`, the Trivy gate on both, the
Compose smoke job and the PostgreSQL test job. actionlint (with shellcheck) is also clean on every
workflow, and the commands above were run locally. A newer push cancels a superseded pull-request
run, which was not exercised. The coverage floor is 73 (`pyproject.toml`). The
lowest-covered modules are the data-preparation and training commands (`train`, `retrieval_eval`, `audit`,
`download`), which need the dataset.

## Release

**What exists.** `.github/workflows/release.yml`, triggered by a `v*` tag. `verify` requires a
semantic-version tag, a commit that is an ancestor of `origin/main`, a tag equal to the
`pyproject.toml` version (0.1.0), and a successful `ci.yml` run on the tagged commit
(`gh run list --workflow ci.yml --commit "$GITHUB_SHA" --status success`), so a red commit cannot
be published. `image` builds both targets (`runtime` and `slim`) for `linux/amd64` and `linux/arm64`
under QEMU and pushes each to `ghcr.io/suhas-123-cell/fabguard-ai` by digest only, with a BuildKit
SBOM and max-mode provenance. A pushed digest names a multi-arch index, so the workflow looks up
each platform's own manifest digest in it and pulls, checks, Trivy-scans (fixable CRITICAL/HIGH) and
runs that single-platform image, for both targets on both architectures. The amd64 pair then passes
the Compose smoke test (without the observability profile), `slim` as init, API and worker and
`runtime` as the UI. Only then are the tags `<version>`, `<major>.<minor>` and `sha-<short>` applied
to the `runtime` digest, the same tags with a `-slim` suffix to the `slim` digest, and a GitHub
build-provenance attestation created for each, so what is published is what was scanned and run.
`github-release` runs `gh release create --generate-notes` (a pre-release if the tag has a hyphen)
with the pull command and immutable digest.

```bash
git tag v0.1.0 && git push origin v0.1.0         # after bumping pyproject.toml if needed
docker pull ghcr.io/suhas-123-cell/fabguard-ai:0.1.0
```

**Status: unrun.** No tag was pushed and nothing was published to GHCR, because that is an action
on the owner's account. Only the tag-verification regex and the `pyproject.toml` version read were
checked locally. The CI-success query was run by hand against real runs: it returns 1 for a commit
with a green CI run and 0 for a commit with no run, but it has not run inside the workflow. The
per-platform manifest lookup (`imagetools inspect` and `jq`) was run by hand against a public
multi-arch image and returned the arm64 manifest's digest. Untested: the arm64 build under QEMU (every dependency may not have an aarch64
wheel), SBOM and provenance generation, the attestation push and `gh release create`. Consumers can
verify the attestation with `gh attestation verify`; the repository does not enforce that anywhere.

## Observability

**What exists.** `deploy/observability/`: a Prometheus config with four scrape targets (`api:8000`,
`worker:9100`, Prometheus itself and Alertmanager), 15 alert rules with runbook annotations
(`prometheus/rules/fabguard.rules.yml`: eleven for the API, worker and database, plus `Watchdog`,
`FabGuardMonitoringTargetDown`, `FabGuardTargetMissing` and `FabGuardRestartLoop` that watch the
monitoring path itself), promtool unit tests for them, an Alertmanager config with two inhibit
rules (below), Grafana provisioning (datasource uid `fabguard-prometheus`) and one read-only dashboard
`FabGuard overview` (18 panels, uid `fabguard-overview`). Both run as the Compose `observability`
profile, digest-pinned, read-only, bound to 127.0.0.1. Prometheus sends firing alerts to
Alertmanager, which groups them, shows them on `127.0.0.1:9093` and posts them to the `alert-sink`
service (`scripts/alert_sink.py`), a local webhook receiver that keeps what it was sent.

```bash
make up-observability           # then Prometheus > Status > Targets and Alerts; Grafana user admin
make obs-validate               # promtool check rules/config, promtool test rules,
                                # amtool check-config, scripts/check_observability.py
```

`scripts/check_observability.py` imports the real metric classes and fails if a dashboard panel or
alert queries a metric or label the code does not export, or an alert lacks a runbook; 36 queries
passed. It was shown to reject a bad metric and a bad label.

**Status: run**, with limits. On a live stack all four targets were up, all 15 rules loaded and
only the `Watchdog` (which always fires) was active on a healthy stack, every dashboard query
evaluated, and Grafana served the provisioned dashboard. All 15 alerts have promtool unit tests (a
series that must fire and one that must not). Two also fired for real. `FabGuardDatabaseUnreachableFromApi`
went pending, then firing, reached Alertmanager and the webhook, and resolved after PostgreSQL came
back, in the `SMOKE_CHAOS=1` phase of `make smoke` (one local run; Last verified).
`FabGuardWorkerDown` fired about 135 s after a worker was stopped on purpose, on an earlier revision. `Watchdog` fires on every stack and the smoke test requires it. No other rule has
been exercised by a real fault. The chaos phase is not part of the CI smoke job; `chaos.yml` runs it
weekly and on demand, but has never run on GitHub. `FabGuardReadinessFailing` now evaluates the last
minute of 503s, so it clears about a minute after the last one (it is covered by promtool cases only). The Streamlit UI exports no metrics, so no
alert watches it. The thresholds are starting points for a demo-sized deployment, not tuned against
traffic. One database outage raises several alerts, so Alertmanager inhibits the symptoms while a
cause is firing: `FabGuardDatabaseUnreachableFromApi` or `FabGuardReadinessFailing` suppresses
`FabGuardInfrastructureErrors`, `FabGuardRestartLoop`, `FabGuardWorkerStalled`,
`FabGuardHighServerErrorRate` and `FabGuardDeliveriesNotDraining`, and the first also suppresses the
second. Inhibited alerts stay visible in Prometheus and in the Alertmanager UI. `amtool` accepts the
configuration and the chaos phase still delivered the cause alert with the rules in place; that a
symptom is actually withheld was not observed, because the chaos phase ends before any of them
fires. Alertmanager runs, and the smoke test checks that Prometheus has discovered it and that a
synthetic alert handed to Alertmanager reaches the `alert-sink` webhook. The receiver is that local
sink, so nothing leaves the machine and **no person is notified**: an e-mail, Slack or PagerDuty
target needs credentials this repository cannot ship. Alerts are visible in Prometheus, Alertmanager
and Grafana. Logs are JSON on stdout with no aggregation. Grafana was checked through its HTTP API,
not a browser.

## Kubernetes

**What exists.** `deploy/k8s/`, plain kustomize. `base/` has a `restricted` Pod Security namespace,
a no-permission ServiceAccount with no token mounted, an example-only Secret, PostgreSQL 16 +
pgvector as a single-replica StatefulSet, the `fabguard-init` Job, Deployments for api, worker and
ui, PVCs, an API PodDisruptionBudget and HPA, and default-deny NetworkPolicies with only the real
flows. Every container runs non-root with a read-only root, no capabilities and a RuntimeDefault
seccomp profile. `overlays/local` runs on kind; `overlays/production` is a sketch (release image,
managed database, external Secret, ReadWriteMany storage, an ingress for `/v1` only, egress policies).
`.github/workflows/k8s.yml` validates the manifests and deploys to a kind cluster on a runner.

```bash
make k8s-validate                                  # kustomize build + kubeconform, all three; needs kubectl

docker build -t fabguard-ai:kind .
kind create cluster --name fabguard-k8s
kind load docker-image fabguard-ai:kind --name fabguard-k8s
kubectl apply -k deploy/k8s/overlays/local
kubectl -n fabguard wait --for=condition=complete job/fabguard-init --timeout=300s
kubectl -n fabguard port-forward svc/fabguard-api 28000:8000     # any free port
deploy/k8s/hack/load-assets.sh runs/uored-v5-seed17/model.joblib data/raw/csv/I_1_1.csv
kind delete cluster --name fabguard-k8s
```

The full sequence, including the replay and approval, is in [deploy/k8s/README.md](../deploy/k8s/README.md).
To install or upgrade with the migration Job ordered before the Deployments (a plain `kubectl apply -k`
fails on the immutable Job yet still rolls the Deployments), use
`deploy/k8s/hack/deploy.sh [overlay]`; set `IMAGE` to override the image.

**Status.** `make k8s-validate` is **run** (Last verified): base, local and production render and pass
kubeconform against Kubernetes 1.34 schemas (27 resources each; the monitoring example renders 7). The local overlay was **run** on
kind (v0.33.0) three ways. On an earlier revision, by hand (node v1.34.11): all rollouts completed in about 16 s on a warm VM, `/livez`, `/readyz` and `/metrics` behaved as specified, a replayed recording reached review
through the worker and an approval created a ticket, NetworkPolicy allowed exactly the intended
flows, Pod Security rejected a non-compliant pod, the HPA scaled the API from 1 to 2 under load once
metrics-server was installed, and the worker exited within a second of SIGTERM. That full manual exercise has not been repeated.
Since then the worker's liveness and startup probes moved to `/livez` and its
`terminationGracePeriodSeconds` became 60, and two shorter runs covered the changed manifests:
`deploy.sh` plus `rollout-test.sh` on a laptop kind cluster on an earlier revision (migration Job
completed, api, worker and ui rolled out, 1073 requests during an API restart, none failed; not
repeated on the laptop since the three-role change), and
the same two scripts on a GitHub runner on every push that touches the manifests (the latest run
and its request count are in [Last verified](#last-verified); it is on the tree with the three
database roles and the `wait_for_db.py` schema gate). Those runs do not repeat the replay-to-ticket, NetworkPolicy, Pod Security,
HPA or SIGTERM checks. The production overlay is **unrun**: it has never been applied, EFS, ingress-nginx, cert-manager and
the External Secrets flow are untested, and every `REPLACE` marker is a placeholder.

A database outage looks different here than under Compose: the worker exits 1 after five
consecutive infrastructure errors, and the kubelet's crash back-off (up to 5 minutes) then delays
its return after the database is back (see Retries above).

Limits: kind has one node, so more than one worker or API replica across nodes, ReadWriteOnce
sharing and topology spread were not exercised. The artifacts PVC is ReadWriteOnce locally and
needs ReadWriteMany or another shared filesystem on a real cluster; the code stores artifacts as
files. The model and recordings are not in the image and are uploaded by hand with `load-assets.sh`.
Postgres in the cluster is a single-replica demo database. Jobs are immutable (delete
`job/fabguard-init` before re-applying a changed image) and Secret edits do not roll pods (use
`kubectl -n fabguard rollout restart deployment`).

## AWS (Terraform)

AWS infrastructure as code (Terraform, ECS on Fargate, RDS PostgreSQL 16 + pgvector, EFS, ALB,
Secrets Manager, KMS, CloudWatch alarms, GitHub OIDC deploy pipeline) is written and statically
validated. It has never been applied to an AWS account.

**What exists.** `deploy/terraform/`: ten local modules (`kms`, `network`, `ecr`, `database`,
`secrets`, `storage`, `iam`, `alb`, `ecs`, `observability`), a `bootstrap/` root for the S3 state
bucket, and `envs/dev/` (S3 backend with native locking). Providers are pinned (aws `~> 6.75`,
random `~> 3.8`) with committed lock files, and `required_version` is `>= 1.11`. Three ECS services
(API, worker, UI) run the one `runtime` image, and every container, the one-off seed task
included, runs as uid 10001; the ALB publishes only the API (`/v1/*`, `/livez`, `/readyz`,
`/health`) and answers 404 for everything else, including `/metrics`. **The UI is not published by
default**: its service runs no tasks unless `expose_ui` is set together with HTTPS and an OIDC login,
because it has no login of its own. EFS holds `runs/` and `data/` because the UI writes artifacts as
files that the API and worker read back. The database master password is generated by Terraform
(ephemeral, write-only, never in state); only the migrate task holds it, as `PGPASSWORD`. The
migrate task definition has two containers, `migrate` (`fabguard-init`) and then `roles`, which runs
`deploy/k8s/base/config/runtime_role.sql` and creates three data-only roles: `fabguard_app` for the API,
`fabguard_worker` for the worker and `fabguard_ui` for the UI and the replay task, each with per-table
grants. The services get their own role's password as `PGPASSWORD` with a password-less URL. Neither
the master password nor the role passwords rotate by themselves (see Known limits). Role tokens are
generated the same way. The
GitHub deploy role is trusted only for a job that has both the OIDC subject of one GitHub
Environment of this repository and a `job_workflow_ref` of `deploy-aws.yml` on `main`, so another
workflow file, a branch, a tag or a pull request cannot assume it; no AWS keys are stored in
GitHub. The role's policy is scoped by resource, but it can register task definitions and pass the
execution role, so it is worth as much as the database master credentials and every injected
secret ([deploy/terraform/README.md](../deploy/terraform/README.md), "What the deploy role can reach").
The `roles` container's psql image is served from a second ECR repository, `fabguard-mirror`, by
the upstream digest; the deploy workflow copies it there once per pin, so a deploy does not pull
from Docker Hub. Container health checks use `/livez` and not `/readyz`, so a
database failover does not put every task in a restart loop. `deploy-aws.yml` runs only on manual
dispatch from `main` (never on a push or a published release) and does nothing unless the repository variable
`AWS_DEPLOY_ROLE_ARN` is set; it builds the image, scans it with Trivy and runs it, and only then
pushes it to ECR, writes a CycloneDX SBOM and a GitHub provenance attestation for the pushed digest, runs the migration task, rolls out, smoke-tests `/livez` and `/readyz` through the ALB and rolls back to the
previous task-definition revisions if that fails. `terraform.yml` runs fmt, validate, a
mock-provider `terraform test` of `envs/dev`, tflint and Checkov with no credentials and never plans
or applies against an account.

```bash
make tf-validate                                   # fmt -check, init -backend=false, validate, both roots, then terraform test in envs/dev (in Docker)
cd deploy/terraform && tflint --init && tflint --recursive           # needs tflint installed
docker run --rm -v "$PWD:/tf:ro" bridgecrew/checkov:3.4.15 -d /tf --framework terraform --compact --quiet --skip-path .terraform
docker run --rm -v "$PWD:/tf:ro" aquasec/trivy:0.77.0 config --severity HIGH,CRITICAL --skip-dirs .terraform /tf
```

Apply and destroy steps, the first-run order and the scanner-exception table are in
[deploy/terraform/README.md](../deploy/terraform/README.md).

**Status: validated, never applied.** `make tf-validate` (which now includes the mock apply), tflint,
Checkov (each skip justified beside the resource) and Trivy config pass locally, and `terraform.yml`
passes on GitHub; the commit and the numbers are in [Last verified](#last-verified).

`terraform validate` and a plan never evaluate a value the provider computes (the database address,
ARNs, the rendered `container_definitions`), which is how an output that indexed an empty list
passed every earlier check and would have failed the first apply. `envs/dev/tests/wiring.tftest.hcl`
applies the root against mock providers so those expressions run; it fails on that bug. Its values
are invented, so it tests the wiring between modules, not AWS, and it does not test IAM policy
content (policy documents are data sources, which the mock replaces).

An offline `terraform plan` of `envs/dev` with mock credentials and a local stand-in for the single
STS call was rendered for an earlier revision (137 resources for the default variables) and not for
this one; details are in [deploy/terraform/README.md](../deploy/terraform/README.md). A first plan
attempt with mock credentials did make one real STS `GetCallerIdentity` call, which was rejected
with a 403; no real credentials were involved. **Unrun**, and unobserved, because there is no AWS account behind this:
Fargate creating `/app/data` under a read-only root, EFS access points with IAM authorisation, the
secret injection syntax, Cloud Map registration, autoscaling and circuit-breaker behaviour, every
alarm, the IAM sufficiency of the deploy role, `deploy-aws.yml` and the pgvector version RDS ships
for PostgreSQL 16 (the HNSW index needs 0.5.0 or newer; the migration task is the first real test).

**Cost, estimated and not checked.** About **$107 per month** for the dev configuration always on
in us-east-1, with the UI not published. The list prices were not fetched from the AWS Pricing API or checked against the
AWS Pricing Calculator; task sizes were not load-tested; the Cloud Map, EFS, CloudWatch and ECR
lines are estimates. Check the total against the AWS Pricing Calculator before relying on it.

| Group | USD / month |
|---|---:|
| Fargate: api 0.25 vCPU, worker 0.5 (the UI service runs no tasks) | 27.03 |
| ALB hours and LCUs | 17.01 |
| NAT gateway hours and data | 33.07 |
| Public IPv4 addresses (3) | 10.95 |
| RDS db.t4g.micro single-AZ, 20 GB gp3, monitoring | 14.08 |
| EFS, Secrets Manager, KMS, CloudWatch logs and 12 alarms, ECR, S3, Cloud Map | 4.97 |
| **Total** | **107.11** |

Publishing the UI adds 18.02. `enable_services = false` brings it to about 80;
`egress_mode = "vpc_endpoints"` costs about 22 more at this size, not less. Per-line figures are in
the Terraform README.

**A shared filesystem is a design constraint.** Evidence artifacts are files: the UI replay writes
them and the API and worker read them back through `pathlib` and re-hash them. That is why the
design carries EFS on AWS (and a ReadWriteMany volume on Kubernetes) and why API, worker and UI
cannot be spread over hosts without one. An S3-backed artifact store would remove the constraint
and was considered and not built.

Known limits: the database password is generated once and does not rotate by itself. An RDS-managed
secret would rotate about weekly, but tasks read `PGPASSWORD` once at start and the health checks
never touch the database, so every task would keep running and keep failing its connections until
someone redeployed. To rotate on purpose, bump `database_password_version`, apply and redeploy
straight away. On AWS only the migrate task uses the master user; the services connect as the three
data-only roles (as do Compose and Kubernetes, see `deploy/k8s/base/config/runtime_role.sql`), though
each role is shared by every replica of its process type and the UI, replay and monitor processes
share one. Plain HTTP on the ALB in dev unless a
certificate ARN is set. No WAF, no ALB
access logs, single-AZ database by default, no staging or production environment.

## Security and supply chain

| Control | Where | Status |
|---|---|---|
| Base and tool images pinned by digest | `Dockerfile`, `compose.yaml`, `Makefile` | validated |
| Actions pinned to full commit SHAs, `permissions: {}` per workflow | `.github/workflows/` | validated (SHAs resolved with `gh api`). A convention of this repository, not enforced by a repository setting: see [GitHub settings not configured](#github-settings-not-configured) |
| Non-root uid 10001, read-only root, caps dropped, no-new-privileges, limits | image, Compose, Kubernetes, ECS | run in Compose and kind; ECS validated |
| Secret scanning of full history | gitleaks, `make secrets`, pre-commit | run locally, no leaks in the full history (Last verified); seven historical `generic-api-key` false positives (six dummy test tokens, one docstring) and the README's published `insecure-local-*` curl tokens allowlisted in `.github/gitleaks.toml` |
| Dependency audit | `make audit` (pip-audit) | run: no known vulnerabilities, four orjson advisories ignored with a stated reason |
| Image vulnerability gate | `make scan` (Trivy, `--ignore-unfixed`, CRITICAL/HIGH), and the CI `scan` job | run locally and on GitHub: no *fixable* CRITICAL/HIGH. The gate ignores findings without a fix; 2 CRITICAL and 71 HIGH unfixed Debian findings remain in the local image (Last verified, [Container image](#container-image)) |
| Dockerfile and workflow lint | hadolint, actionlint, shellcheck | run |
| Terraform and Kubernetes policy scan | Checkov, Trivy config, kubeconform, Pod Security `restricted` | Checkov and Trivy config run locally and Checkov again by `terraform.yml` (0 failed checks; Trivy config 0 HIGH/CRITICAL; Last verified); kubeconform run; Pod Security enforcement run on kind (an earlier revision) |
| Static analysis | `.github/workflows/codeql.yml` (python and actions, weekly and on push and PR) | run on GitHub (Last verified); findings not reviewed beyond the green result |
| Dependency updates | `.github/dependabot.yml` | run on GitHub: Dependabot Updates runs succeeded and Dependabot pull requests are open (the review of those is outside this page). Dependabot *alerts* and *security* updates are disabled in the repository settings (read with `gh api` on 2026-12-17), so GitHub does not surface known-vulnerable dependencies on the repository; version updates are on, and `make audit` is the check that looks at the locked dependencies |
| SBOM, provenance attestation | `release.yml` (both images, BuildKit SBOM and provenance, GitHub attestation); `deploy-aws.yml` (CycloneDX SBOM artifact and GitHub attestation for the ECR digest, a separate build from the release) | unrun |
| No stored cloud credentials | GitHub OIDC role trusted only for a job with the `environment:<name>` subject of this repository and a `job_workflow_ref` of `deploy-aws.yml` on `main` | validated, never assumed. Another workflow file or ref cannot assume it; a push to `main` can change that workflow, and `main` is unprotected: see [GitHub settings not configured](#github-settings-not-configured) |
| Request bodies | API: 413 over 64 KiB, parsed after authentication, 422 bodies never echo input | run in tests |
| LLM base URL | `FABGUARD_LLM_BASE_URL` must be `https://` (plain `http://` only for localhost) and carry no credentials, and a redirect from the provider is reported, not followed, so the bearer key is never sent in clear text or replayed to another host | run in tests |
| Model file integrity | `FABGUARD_MODEL_SHA256` pins the digest of `model.joblib`; without it only a sidecar guards against corruption | run in tests; `compose.yaml` (ui, monitor), the Kubernetes `ui.yaml` and the ECS ui and replay tasks pass the pin through when you set it (optional, unset by default), see [below](#model-file-trust-boundary) |
| Role-separated bearer tokens (producer, analyst, reviewer) | application | run in tests and the smoke test |
| Three data-only database roles with per-table grants | `deploy/k8s/base/config/runtime_role.sql` | Compose: run. Kubernetes: run on kind by `k8s.yml`. AWS: validated only. Details [below](#database-roles) |
| Refusal of the published placeholder tokens | `create_runtime_app`: tokens starting `insecure-local-` or `example-` stop the API unless `FABGUARD_ALLOW_INSECURE_DEFAULTS=true` | run in unit tests. Compose and the local kind overlay use placeholder tokens and must set the flag; any other deployment must not |
| LLM-output safety checks | application (`graph.py` verifier) | run in tests; **best-effort** |

The phrase checks that reject unsafe actions in model output cover observations, hypotheses,
guidance, the ticket draft and abstention reasons, with whitespace normalisation and synonyms. A
denylist can be bypassed by a phrasing it does not list. The real control is that only a caller
holding the reviewer token can approve a ticket, and that control has a limit, below.

### Database roles

`fabguard_app` (API), `fabguard_worker` (worker) and `fabguard_ui` (UI, monitor, replay) are created
by one script, used by the Compose `db-roles` service, the Kubernetes `fabguard-roles` Job and the
`roles` container of the AWS migrate task.

- **Compose: run** in the smoke test. Each service connects as its own role, none is a superuser,
  `create table`, `drop`, `alter`, `truncate` and `delete` are refused, only the API role inserts
  approvals and tickets, and the worker produced a report as its role.
- **Kubernetes: run** on kind by `k8s.yml` on a GitHub runner (the role-check step).
- **AWS: validated only.** The `roles` container is in the task definition; the mock apply reads
  its rendered image, nothing has run it. Only the migrate task uses the master user.
- Each role is shared by all replicas of its process type.
- On Compose the separation holds only while `POSTGRES_PASSWORD` is not the published default: the
  API, worker, UI and monitor can reach PostgreSQL, and the owner accepts the default password.
  Prometheus, Alertmanager, Grafana and the alert sink are on a separate network and cannot reach it.

### Approval is attributed to a token, not to a person

The API builds three principals, one per token, and every request made with the reviewer token is
authenticated as the single subject in `FABGUARD_REVIEWER_SUBJECT` (default `local-reviewer`). That
subject is what `approvals.reviewer_id` and the access log record, and it is what the optional
`reviewer_id` in an approval request must match. So two people who share the token are the same
reviewer to the system: the audit trail shows that the reviewer role approved, not who. The "must
match the authenticated identity" check stops a caller from naming someone else, but cannot tell
reviewers apart. Per-person attribution needs a credential layer in front of the API (an OIDC
proxy, or one key per reviewer mapped to its own subject); that is not built.

### Model file trust boundary

`model.joblib` is a pickle, and `joblib.load` runs code. `fabguard-replay` and the UI's Replay view
check it against a `model.joblib.sha256` file in the same directory. That protects against a
corrupted or half-copied file. It is not a trust anchor: anyone who can write the directory can
replace the model and the digest together. Who can:

| Deployment | Who can write the model's directory |
|---|---|
| Compose | The UI container: `./runs` is mounted read-write there (it writes replay artifacts), and the UI has no login. The API and worker mount it read-only and never load the model |
| Kubernetes | Nobody at run time: the model volume is mounted read-only in the UI. Whoever uploads it with `load-assets.sh` is trusted |
| AWS (ECS, never applied) | The UI and replay task roles: `ClientWrite` on the EFS access point that holds the model and its sidecar (`efs_ui` in `modules/iam`) |

To make the check mean something, pin the digest where the writer cannot reach it:
`FABGUARD_MODEL_SHA256` (an environment variable, or a task-definition value) is compared with the
model's digest instead of the sidecar, and the same bytes that were hashed are the bytes loaded.
`compose.yaml`, the Kubernetes manifests and the ECS task definitions pass it through when it is
set (`FABGUARD_MODEL_SHA256` in the environment or `.env` for Compose; `fabguard.env` or an overlay
literal on Kubernetes; `model_sha256` in `terraform.tfvars` on AWS). Unset, a deployment relies on
the sidecar. The Compose and AWS rows of the table above are unchanged: those writers still hold
write access. Only load a model you trained.

### GitHub settings not configured

The release and deploy gates, `CODEOWNERS` and the OIDC trust all assume protected branches and a
protected GitHub Environment. On the public repository, as read with `gh api` on 2026-12-17, none
of that is set:

- `main` has no branch protection and there are no rulesets, so a push to `main` needs no review
  and no passing check. `.github/CODEOWNERS` (`* @Suhas-123-cell`) is therefore not enforced.
  The comment in `deploy-aws.yml` says branch protection on `main` is not configured yet; the
  `main`-ancestry and CI-success checks in `deploy-aws.yml` and `release.yml` are what stand in for it.
- The only GitHub Environment is `copilot`. `dev`, the one the AWS deploy role's OIDC subject names,
  does not exist, so no required reviewers or branch policy stand between a workflow run and that
  role. The role's trust also requires the job to be `deploy-aws.yml` on `main`, which does not
  depend on the Environment; with `main` unprotected, a push to `main` can still change that file.
- The repository's Actions settings allow every action and do not require SHA pinning
  (`gh api repos/<owner>/<repo>/actions/permissions` returns `"allowed_actions":"all"` and
  `"sha_pinning_required":false`). The workflows pin every action to a commit SHA, but nothing
  stops a later change from using a tag. Default workflow permissions are `read`.
- Dependabot alerts are disabled (`gh api repos/<owner>/<repo>/dependabot/alerts` answers 403
  "Dependabot alerts are disabled for this repository"), which is the setting that shows known-vulnerable
  dependencies on the repository, and Dependabot security updates are disabled too. Private
  vulnerability reporting is off (so
  [SECURITY.md](SECURITY.md) names a fallback). Secret scanning and push protection are on.

These are settings only the repository owner can change. Before `AWS_DEPLOY_ROLE_ARN` is set, create
the Environment `dev` with required reviewers and a deployment branch policy limited to `main`, add
a ruleset for `main` (pull request required, required status check `CI`, no force push, code owner
review), require SHA pinning and restrict the allowed actions to the ones the workflows use, and
turn on Dependabot alerts, Dependabot security updates and private vulnerability reporting. Until then
treat the OIDC row above as "validated by reading the policy", not as protection.

What is not done: image signatures are not verified at deploy time, approvals cannot be attributed to a person, the UI has no authentication
and must stay off any shared network, the deploy role is worth the database master credentials and
every injected secret (so the protection of `main` and of the `dev` Environment is the control), the Compose and local Kubernetes defaults are public
placeholders (the API refuses them unless `FABGUARD_ALLOW_INSECURE_DEFAULTS=true`, but that flag is
the only protection, so never set it where others can connect), and the UI keeps the producer and analyst tokens it needs for replays (see above).
On AWS the UI is not published at all unless `expose_ui` is set together with HTTPS and an OIDC login.

## Runbook

Each alert's `runbook` annotation in `deploy/observability/prometheus/rules/fabguard.rules.yml`
carries the same first checks. Commands assume Compose; on Kubernetes use
`kubectl -n fabguard logs deploy/fabguard-<name>` and `get pods`. Logs are JSON, so
`docker compose logs api | jq -c 'select(.level=="ERROR")'` works, and a `request_id` from a failing
response finds its lines.

| Alert (severity) | What it means | First three things to do |
|---|---|---|
| `FabGuardApiDown` (critical) | The API target has not answered scrapes for 2 minutes. `/livez` does not touch the database, so this is the process, not the database. | 1. `docker compose ps api` and the exit code. 2. `docker compose logs api` for a traceback or an OOM kill. 3. Restart it; if it crash-loops, check that `init` completed and the database is up. |
| `FabGuardWorkerDown` (critical) | The worker target is gone for 2 minutes. No investigations run and deliveries pile up. | 1. `docker compose ps worker`. 2. Logs: the last "worker result" line, and whether it exited 1 after repeated infrastructure errors. 3. Restart it. A killed worker loses nothing; its lease expires and the delivery is reclaimed. |
| `FabGuardReadinessFailing` (critical) | `/readyz` or `/health` has been returning 503 (rate over the last minute above zero) continuously for 5 minutes: `event_deliveries` could not be queried within 3 seconds. It clears about a minute after the last 503, so an outage that is already over does not page. | 1. `docker compose ps postgres` and `pg_isready`. 2. Connection limits, disk and, on AWS, failover state. 3. Confirm `fabguard-init` ran (`docker compose logs init`). |
| `FabGuardDatabaseUnreachableFromApi` (critical) | The API is up but has stopped reporting `fabguard_deliveries_pending`, which is omitted when the database does not answer in 2 seconds. Fires even if nothing calls `/readyz`. | Same three as `FabGuardReadinessFailing`; the API's own `/readyz` will show 503. |
| `FabGuardHighServerErrorRate` (warning) | More than 5% of requests failed with 5xx for 10 minutes (and at least 0.05 requests/s, so one error on an idle API stays quiet). | 1. `sum by (route, status) (rate(fabguard_http_requests_total{status=~"5.."}[5m]))` to find the route. 2. Search the logs for that route at ERROR and use a `request_id` from a failed response. 3. A 503 mix points at the database being unreachable; a 500 mix at a code defect or at a database that answers but refuses the query (a missing grant or migration; the log line carries the driver's error class); check the latest deploy. |
| `FabGuardHighLatencyP95` (warning) | API p95 above 1 s for 10 minutes. | 1. `histogram_quantile` per route over `sum by (le, route)` to find which route. 2. Database load and slow queries (ingest and approve are synchronous writes). 3. API CPU throttling and memory. |
| `FabGuardInvestigationsFailing` (warning) | `failed` or `dead` investigations above about 3 per 10 minutes. `failed` retries; `dead` used all 3 attempts, or was released 50 times by infrastructure errors, and failed closed with no report. | 1. Worker logs for "investigation attempt failed" (error class only). 2. The LLM provider: quota or malformed responses (timeouts and a rejected key show as `infrastructure_error`, see `FabGuardInfrastructureErrors`). 3. Database errors. |
| `FabGuardInfrastructureErrors` (warning) | The worker keeps hitting provider or database errors (any `infrastructure_error` outcome for 10 minutes). The delivery is released without spending an attempt, so `failed` stays at zero and nothing finishes until the cause clears; a delivery released 50 times is dead-lettered and then shows as `dead` (`FabGuardInvestigationsFailing`). | 1. Worker logs for "worker result outcome=infrastructure_error" and the error class just before it. 2. A rejected `FABGUARD_LLM_API_KEY` or model name (HTTP 401/403/404, held back 5 minutes per delivery) or an unreachable provider (egress, DNS, outage). 3. The database: `FabGuardReadinessFailing` tells that case apart. After 5 in a row the worker exits 1 and the orchestrator restarts it (on Kubernetes, with crash back-off of up to 5 minutes). |
| `FabGuardWorkerStalled` (critical) | The worker answers scrapes but has not completed a poll or graph step for 5 minutes, for example after a database restart or a hung provider call. Its own `/livez` returns 503 from about 3 minutes, so the orchestrator should already be restarting it. | 1. Worker logs around the last "worker result" line. 2. Ask the worker for `seconds_since_last_poll`: `docker compose exec worker python -c "import urllib.request as u; print(u.urlopen('http://127.0.0.1:9100/livez').read())"` (the port is not published to the host; a 503 raises HTTPError, which is the answer). 3. Restart the worker; the queue is durable. |
| `FabGuardDeliveriesBacklogGrowing` (warning) | Pending deliveries are above zero and above their value 15 minutes ago, for 15 minutes: work arrives faster than it finishes. | 1. A worker is up and logging "worker result". 2. `fabguard_investigation_duration_seconds` for slow runs. 3. Add worker replicas (claims use `SKIP LOCKED`); not load-tested. |
| `FabGuardDeliveriesNotDraining` (warning) | The backlog did not reach zero in 30 minutes. | 1. Check `FabGuardWorkerStalled` and worker logs. 2. The provider (failed or dead investigations). 3. The number of workers. |
| `Watchdog` (none) | Always firing by design: the heartbeat. Alertmanager sends it to its own receiver about every minute. Its absence, not its presence, is the signal. | 1. Compose: `GET /watchdog` on the `alert-sink` shows the count and the age of the last one. 2. If it stopped, Prometheus, Alertmanager or the route between them is down: check `FabGuardMonitoringTargetDown` and `docker compose ps prometheus alertmanager`. 3. Nothing pages on its absence in this repository; a real deployment needs a dead-man's-switch service. Never silence it. |
| `FabGuardMonitoringTargetDown` (critical) | The `prometheus` or `alertmanager` scrape target has been down for 2 minutes. A dead Alertmanager cannot deliver this alert. | 1. `docker compose ps prometheus alertmanager`, or the pods in the monitoring namespace. 2. Their logs. 3. Restart; the Watchdog stopping is what catches a dead Alertmanager. |
| `FabGuardTargetMissing` (critical) | Prometheus has no `up` series at all for the API or the worker for 5 minutes (the `== 0` alerts cannot see a target that service discovery dropped). | 1. Prometheus > Status > Targets. 2. A renamed service, a scaled-to-zero Deployment or a broken relabel rule. 3. The scrape configuration. |
| `FabGuardRestartLoop` (warning) | The API or the worker process start time changed 3 or more times in 15 minutes: a crash loop, OOM kills or failing liveness probes. A worker that exits after five infrastructure errors looks like this. | 1. `docker compose ps` (`Restarting`) and `logs --previous`, or `kubectl -n fabguard describe pod` (Last State, Exit Code). 2. The database and the LLM provider. 3. A loop that dies before it can be scraped shows only as `FabGuardApiDown` or `FabGuardWorkerDown`. |

The Streamlit UI exports no metrics, so no alert watches it. These runbooks were written from the
code and the rules. Two paths were followed through a real outage: the worker-down path (a worker
stopped on purpose, on an earlier revision) and the database-unreachable path (the `SMOKE_CHAOS=1`
phase; Last verified).

## Not here

- Nothing has been applied to an AWS account. No ECS task, RDS instance or ALB from this repository
  has ever existed. The cost figure is an unverified estimate.
- Three workflows have never run: `release.yml` (no tag was pushed), `deploy-aws.yml` (no AWS
  account; it does nothing without `AWS_DEPLOY_ROLE_ARN`) and `chaos.yml` (weekly and on demand; the
  same script was run locally). `ci.yml`, `codeql.yml`, `k8s.yml`,
  `terraform.yml` and the Dependabot configuration ran on GitHub on `main` ([Last verified](#last-verified)).
- No branch protection, ruleset or `dev` GitHub Environment exists, so `CODEOWNERS` and the deploy
  gates are not enforced ([GitHub settings not configured](#github-settings-not-configured)).
- Approvals are attributed to a shared token's configured identity, not to a person.
- No release has been cut and no image has been pushed to GHCR. SBOMs and attestations do not
  exist yet.
- Nothing is ever deleted. Completed and dead rows in `event_deliveries`, the LangGraph checkpoint
  tables (written at every graph node) and the content-addressed artifact files grow without
  bound: there is no retention period, prune job or archive. That is deliberate for a prototype
  whose incidents are its audit trail, and it is a limit: a long-lived deployment needs a
  retention policy. The claim query runs on every poll and has an index on
  `(status, lease_expires_at)`; how it behaves with a large table of finished deliveries was not
  measured.
- No production traffic, no load test, and no SLOs measured. Alert thresholds and task sizes are
  untuned starting points.
- Alertmanager's only receiver is the local `alert-sink` webhook, and there is no log aggregation or
  tracing backend. Nothing pages anyone. The rule-firing path to the webhook (`SMOKE_CHAOS=1`) was
  run locally (Last verified); it is not in the per-push CI. The inhibit rules were validated with
  `amtool`; an alert actually being withheld was not observed.
- The Kubernetes production overlay is a sketch that has never been applied. kind ran one node;
  multi-node behaviour and multiple worker replicas were not tested.
- No amd64 build or run was made on this machine (aarch64 only). The amd64 image was built, scanned
  and smoke-tested only by GitHub Actions, and the multi-arch build in `release.yml` (amd64 and arm64
  under QEMU) has not run.
- The 2 CRITICAL and 71 HIGH Debian findings without a fix are accepted, not suppressed or analysed
  for reachability (see [Container image](#container-image)).
- No failover test: the checkpointer reconnect was verified by terminating database backends, not by
  restarting PostgreSQL or an RDS Multi-AZ failover. Worker behaviour with a fully unreachable
  database is unit-tested with stand-ins only.
- The trained model and the UORED data are not part of any pipeline here. The image and every
  deployment ship without them, so the UI Replay page needs the model loaded by hand (volume mount
  on Compose, `deploy/k8s/hack/load-assets.sh` on Kubernetes). The tests and the smoke test fit
  throwaway detectors on synthetic data, so no automated check covers the trained detector's
  inference inside a deployment. Publishing a small model and recording as a release asset for a
  one-command demo was considered and not built; the README's no-dataset recipe is the substitute.
- Database password rotation, a DB password read from a secret at connect time, and an S3-backed
  artifact store were considered and not built.
- Kubernetes and ECS run the full `runtime` image for the API and the worker, not the `slim` one
  that Compose runs and the release publishes for those roles.
- The retry delays (5 s doubling to a 60 s cap, 5 s contended, 15 s infrastructure, 300 s
  configuration) and the cap of 50 infrastructure releases are constants that have not been tuned
  against real outages.
- The product itself is a laboratory-data prototype; see the Limits section of the README.
