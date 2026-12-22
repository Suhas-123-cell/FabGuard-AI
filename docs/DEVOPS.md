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

Behaviour the operations depend on, in one line each. The rules, the constants and the edge cases
are in [RUNTIME.md](RUNTIME.md), one section per row.

| Topic | In short | Detail |
|---|---|---|
| Retries | An outage or a misconfiguration releases the delivery without spending an attempt (15 s, or 5 minutes when the provider refuses the key, the model, the request or the account, or the database refuses the worker's role or lacks a table), up to 50 times. Anything else gets 3 attempts with backoff. Then the delivery is dead and the incident failed, with the reason returned by the API. | [Retries and dead-lettering](RUNTIME.md#retries-and-dead-lettering) |
| Shutdown | On SIGTERM the worker finishes or hands back the investigation in flight within 45 s and exits 0. A SIGKILL loses nothing. | [Shutdown](RUNTIME.md#shutdown) |
| Requests | Bodies over 64 KiB are refused, bodies are parsed after authentication, invalid input is a 422 that never echoes the value, writes need an idempotency key. An unreachable database is a 503; a database that answers with an error is a 500. | [Requests](RUNTIME.md#requests) |
| Schema | `fabguard-init` applies each migration once, under a lock, before the API and worker start. An edited migration stops it. The worker runs no DDL. | [Schema and migrations](RUNTIME.md#schema-and-migrations) |
| Logs | JSON lines on stdout with a request id, the caller's subject and role, and secrets redacted. | [Logs](RUNTIME.md#logs) |
| Metrics | Request, ingestion, approval and investigation counters and histograms, the pending-delivery gauge and the worker's last-poll timestamp. | [Metrics](RUNTIME.md#metrics) |
| Artifacts | Every service that reads evidence must mount the producer's volume. | [Artifacts](RUNTIME.md#artifacts) |
| Monitor | `fabguard-monitor --submit` posts alarms in the background, so an API outage does not pause the stream. | [The monitor's submissions](RUNTIME.md#the-monitors-submissions) |

## Delivery architecture

```mermaid
flowchart LR
  dev["Developer<br/>pre-commit: ruff, mypy, gitleaks"] -->|"pull request"| ci
  subgraph ci["ci.yml (also on push to main)"]
    direction TB
    lint["lint: ruff, shellcheck,<br/>actionlint, hadolint, compose"]
    sec["secrets: gitleaks"]
    test["test: pytest + PostgreSQL,<br/>branch coverage floor"]
    obs["observability: promtool,<br/>dashboard queries"]
    aud["audit: pip-audit"]
    img["image: build linux/amd64"] --> scan["scan: Trivy,<br/>fixable CRITICAL/HIGH"]
    tp["scan-third-party: Trivy on the<br/>pinned upstream images, advisory"]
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
does not pull the GHCR image, so the release's attestation does not describe what runs on ECS.
`release.yml` has run for a pre-release; `deploy-aws.yml` has never run (see [Not here](#not-here)).

## Verification at a glance

Statuses and one line of evidence per layer. Every number, commit and run id lives in
[Last verified](#last-verified), tagged with what it was observed on; this table does not repeat them.

| Layer | Status | Evidence in one line |
|---|---|---|
| Container image | **run** | Two Dockerfile targets, `slim` (API, worker, init) and `runtime` (everything, for the UI and the monitor). Both built, hadolint clean, and ran in their roles in Compose and on kind. Built for arm64 on the laptop and for amd64 on GitHub. Trivy found no *fixable* CRITICAL/HIGH in either; it does report CRITICAL and HIGH findings that have no fix yet, the same on both. The four upstream images the stack also runs (pgvector, Prometheus, Alertmanager, Grafana) are scanned but not gated, and all four carry fixable findings (see [Container image](#container-image)). |
| Docker Compose | **run** | `make smoke` passed against the live stack, including Prometheus, Alertmanager (delivery of a synthetic alert to the local webhook receiver) and Grafana, on the laptop and in CI. Both ran it with `SMOKE_CHAOS=1`, which stops PostgreSQL and follows the outage through readiness, the alert, its notification and recovery. |
| CI (`ci.yml`) | **run** on GitHub | Every job green on a pushed `main` commit: both image targets built for amd64, the tests with PostgreSQL, the Trivy gate on both images and the Compose smoke test with its database outage. Each job's command was also run locally. |
| Release (`release.yml`) | **run** on GitHub | Rehearsed on `main` and then run for the tag `v0.1.0-rc.1`: both images built for amd64 and arm64, pushed by digest, scanned, executed on both architectures (an import check), smoke-tested on amd64, tagged and attested, and a GitHub pre-release created. The images were then pulled anonymously on the laptop and both attestations verified. No final (non-pre-release) version has been cut. |
| Observability | stack **run**; two alerts fired on a real fault | Live Prometheus, Alertmanager and Grafana. Every alert rule has unit tests. Two have fired on a real fault: `FabGuardDatabaseUnreachableFromApi` in every smoke run (laptop and CI), and `FabGuardWorkerDown` when the worker was stopped by hand on the laptop. The smoke run also checks that the database alert is the first notification and that a worker-down alert is inhibited while it fires. `Watchdog` always fires; every other rule is covered by unit tests only. |
| Kubernetes, local overlay | **run** | Deployed to kind by `k8s.yml` on a GitHub runner: install with migrations first, probes, the per-workload database roles, the two-image upgrade, an API restart that dropped no request, a one-minute PostgreSQL outage the worker rode out without a restart, and a stuck rollout that raised no Down alert in the example Prometheus. The API, the worker and the migration Job run the `slim` image and the UI runs `runtime`. |
| Kubernetes, production overlay | **validated** | Renders, passes kubeconform and a Trivy policy scan. Never applied. |
| AWS Terraform | **validated** | fmt, validate, a mock-provider apply (`terraform test`), tflint, Checkov, Trivy config and an offline plan against a local stand-in for STS. Never applied. |
| `terraform.yml`, `k8s.yml`, `codeql.yml` | **run** on GitHub | Green on a pushed `main` commit. The `tf-nodiff` job added to `terraform.yml` since has not run on GitHub. `terraform.yml` never plans or applies against an account. |
| `deploy-aws.yml` | **unrun** | actionlint only. Needs an AWS account and `AWS_DEPLOY_ROLE_ARN`. |
| Security and supply chain | **run** | Scanners ran on a laptop and in CI; CodeQL and Dependabot version updates ran on GitHub. The release run produced a BuildKit SBOM and provenance for each image and a GitHub build-provenance attestation for each, and both attestations were verified from the laptop. A ruleset protects `main` and the `dev` Environment exists; Dependabot alerts and private vulnerability reporting are still off. |

### Last verified

Every row in the first two tables below was observed on one commit, **`263ad52`** (2026-12-21),
except the Kubernetes rows: `k8s.yml` is path-filtered and did not run for `263ad52`, whose only
change from **`8beaa8d`** is a `tflint-ignore` comment in `deploy/terraform`, so those rows are
from the run on `8beaa8d`. The laptop is Apple Silicon (aarch64) with Colima, Python 3.12 and uv;
the amd64 results are GitHub's. `git status` was clean when the laptop run started and when it
ended. The release rows that follow them were observed earlier, on **`f1c8038`** (2026-12-17), the
commit the tag `v0.1.0-rc.1` points at, and were not repeated: no release has been cut since.

A commit cannot contain evidence about itself, so the commit that adds this page is not covered.
If `git log 263ad52..HEAD --stat` shows anything but documentation, this section is out of date
for those files.

**GitHub Actions, on `263ad52` (Kubernetes on `8beaa8d`).**

| Workflow | Run | Result |
|---|---|---|
| CI | [50815843806](https://github.com/Suhas-123-cell/FabGuard-AI/actions/runs/50815843806) | success, all 13 jobs |
| CI, tests | same run, job 156828792564 | 518 passed, 3 skipped, 80.53% branch coverage (floor 73%) |
| CI, tests on Python 3.13 | same run, job 156828792587 | 518 passed, 3 skipped (no coverage floor) |
| CI, smoke with a database outage (linux/amd64) | same run, job 156830424667 | SMOKE TEST PASSED (99 checks) |
| CI, Trivy gate | same run, job 156830424812 | no fixable CRITICAL or HIGH in `runtime` or `slim` |
| CI, third-party images (advisory) | same run, four jobs | fixable CRITICAL/HIGH: pgvector 38 (1 CRITICAL), Prometheus 12, Alertmanager 14, Grafana 106 |
| Terraform | [50815843583](https://github.com/Suhas-123-cell/FabGuard-AI/actions/runs/50815843583) | success, all 6 jobs, tflint and Trivy config among them |
| Terraform, mock apply | same run | `terraform test` on `envs/dev`: 16 passed, 0 failed |
| Terraform, Checkov | same run | 445 passed, 0 failed, 29 skipped |
| Terraform, Trivy config | same run | 0 HIGH or CRITICAL findings |
| Kubernetes | [50815383326](https://github.com/Suhas-123-cell/FabGuard-AI/actions/runs/50815383326) | success: render, validate and policy scan, then deploy to kind (job 156824107572) |
| Kubernetes, two images | same job | on upgrade the migration Job, the API and the worker moved to the new `slim` tag and the UI to the new `runtime` tag |
| Kubernetes, rollout | same job | 2641 requests during an API restart, all 200 |
| Kubernetes, database outage | same job | the worker logged that it was retrying, reached the database 2 s after PostgreSQL was ready, same pod, same container, restart count unchanged |
| Kubernetes, stuck rollout | same job | both new pods stuck; for 180 s the old pods stayed the only scrape targets, all up, and neither Down alert was pending or firing |
| CodeQL | [50815843785](https://github.com/Suhas-123-cell/FabGuard-AI/actions/runs/50815843785) | success: python and actions |
| AWS deploy | none | never run |

The Terraform run on `8beaa8d` ([50815383403](https://github.com/Suhas-123-cell/FabGuard-AI/actions/runs/50815383403))
failed in tflint: `allow_plain_http`, read only by its own validation, was reported as unused.
`263ad52` added the `tflint-ignore` with its reason, and the run above is the one after it.

**Laptop, on `263ad52`.**

| Check | Command | Result |
|---|---|---|
| Tests with PostgreSQL | `make test-pg` | 520 passed, 1 skipped, 80.57% branch coverage |
| Tests without PostgreSQL | `uv run pytest -q` | 461 passed, 60 skipped |
| Lint | `make lint` | no findings (ruff, mypy, shellcheck, actionlint, hadolint); 17 pinned images and 2 repeated tool versions agree |
| Compose files | `docker compose config -q`, alone, with `compose.ui-approve.yaml` and with `compose.db-port.yaml` | all three valid |
| Observability | `make obs-validate` | 16 rules, rule tests pass, `amtool` accepts the config (2 inhibit rules), 37 queries ok |
| Compose smoke test | `make smoke` | SMOKE TEST PASSED (78 checks) |
| Smoke test with a database outage | `SMOKE_CHAOS=1 make smoke` | SMOKE TEST PASSED (99 checks) |
| Image targets | `scripts/check_images.sh` on `slim` and `runtime` | passed; 110.9 MB and 271.5 MB (arm64) |
| Image vulnerability gate | `make scan`, both images | no fixable CRITICAL or HIGH |
| Image findings without a fix | Trivy without `--ignore-unfixed`, both images | 2 CRITICAL, 77 HIGH in each |
| Image SBOM | `make scan SCAN_FORMAT=cyclonedx SCAN_OUTPUT=runs/sbom.cdx.json SCAN_EXIT=0` | CycloneDX 1.7, 199 components |
| Dependency audit | `make audit` | no known vulnerabilities, 4 advisories ignored |
| Secret scan | `make secrets` | no leaks in the history (169 commits) |
| Terraform | `make tf-validate` | fmt clean, both roots valid, `terraform test` 16 passed |
| Terraform scans | `make tf-scan` | tflint no issues; Checkov 445 passed, 0 failed, 29 skipped; Trivy config 0 HIGH or CRITICAL |
| Kubernetes manifests | `make k8s-validate` | 27 resources valid in each of base, local, production; 7 in the monitoring example; no HIGH or CRITICAL policy finding |

**Release and Dependabot, GitHub Actions, on `f1c8038`.**

| Workflow | Run | Result |
|---|---|---|
| Release, rehearsal (Run workflow on `main`) | [50140324367](https://github.com/Suhas-123-cell/FabGuard-AI/actions/runs/50140324367) | success in about 10 minutes: both targets built for amd64 and arm64 and pushed by digest, scanned, checked, run on both architectures and smoke-tested; the tag, attestation and release steps skipped, as designed |
| Release, tag `v0.1.0-rc.1` | [50142527082](https://github.com/Suhas-123-cell/FabGuard-AI/actions/runs/50142527082) | success, all 3 jobs: the same steps, then the tags `0.1.0-rc.1` and `sha-f1c8038` (and both with `-slim`), two attestations and a GitHub [pre-release](https://github.com/Suhas-123-cell/FabGuard-AI/releases/tag/v0.1.0-rc.1) |
| Dependabot Updates | [50138553019](https://github.com/Suhas-123-cell/FabGuard-AI/actions/runs/50138553019) and three more | success |

**The published release, checked from the laptop.** Without credentials the registry serves
`0.1.0-rc.1`, `0.1.0-rc.1-slim`, `sha-f1c8038` and `sha-f1c8038-slim`, each an index with
linux/amd64 and linux/arm64, and answers 404 for `0.1` and `latest` (a pre-release gets neither).
The full image is `sha256:4422143dc9f7c00d73fffae11c2e05d6626b9287eaf0ebd47b8998e33053336d` and
the slim one `sha256:e47628aeee0a447cf337df4b617ae4ad62090797f8c98c9b19cf42bee0708418`.
Both were pulled (arm64), `scripts/check_images.sh` passed on the pair, and both carry the
version `0.1.0-rc.1` and the revision `f1c8038`. The Compose smoke test, run on those two
digests without a build (`SMOKE_BUILD=0`), passed natively on arm64 (77 checks).
`gh attestation verify` succeeded for each
digest: SLSA provenance v1, signed for `release.yml` at `refs/tags/v0.1.0-rc.1`, commit
`f1c8038`, on a GitHub-hosted runner.

**How to read the rows.**

- One run each. Nothing here is a repeat series, and apart from the alert timings below no
  timing is recorded.
- The local images are arm64. The amd64 images were built, scanned and run only by GitHub. The
  release's arm64 images were built under QEMU on GitHub and run both there and on the laptop.
- The test skips: `tests/test_real_data.py` needs the downloaded dataset and the trained model,
  which CI does not have (3 skipped there); the laptop has them and skips only the `bge` embedder
  test. Without PostgreSQL the PostgreSQL-gated tests skip too. Every test uses the offline LLM
  provider.
- The Trivy gate passes `--ignore-unfixed`: "no fixable" is not an empty report. The 79 findings
  without a fix are Debian 12.15 packages (70 `affected`, 8 `fix_deferred`, 1 `will_not_fix`); see
  [Container image](#container-image). The count moves with the vulnerability database.
- The outage phase stops PostgreSQL: `/readyz` answers 503 while `/livez` stays 200,
  `FabGuardDatabaseUnreachableFromApi` goes pending, then firing, and reaches the webhook; no
  `FabGuardWorkerDown` notification arrives before it; a worker-down alert posted to Alertmanager
  is reported as inhibited and is not delivered; the receiver is told the database alert
  resolved after PostgreSQL returns; and the worker is still the same container, never
  restarted, and investigates a new revision. 21 of the 99 checks belong to this phase.
- `terraform test` applies `envs/dev` against mock providers, and the offline plan (below) talks
  to a stand-in. Neither is AWS; see [AWS (Terraform)](#aws-terraform).
- `make secrets` reads the git history of every ref, not the working tree.
- The one ignored advisory, for pillow, has its reason in the `audit` target.

**Observed on `f1c8038` and not repeated on `263ad52`.** Since then the Terraform gained module
outputs, mock-apply tests, a digest check on one variable, the `allow_plain_http` opt-in and a
refactor of one IAM policy that leaves its resources as they were; the alert rules gained
`FabGuardAuthFailures` and an earlier `FabGuardWorkerStalled`; and Compose stopped publishing
PostgreSQL. None of that should change these rows, but they were not run again (a repeat of the
offline plan without a certificate now needs `-var allow_plain_http=true`):

- A real worker-down outage: the smoke stack kept up (`SMOKE_KEEP=1`), then `docker stop` on the
  worker. `FabGuardWorkerDown` was pending after 20 s, firing after 141 s and at the webhook after
  153 s; it was inactive 20 s after the worker was started again, and the webhook was told it
  resolved after 59 s.
- The Terraform offline plan: `terraform plan` on `envs/dev` with mock keys against a local
  stand-in for STS planned 139 resources to add by default, 145 with `egress_mode=vpc_endpoints`
  and 148 with `private_aws_endpoints = true`; the stand-in logged `GetCallerIdentity` and nothing
  else.

**Observed before `f1c8038` and not repeated since.** These are history, not current evidence:

- The two Kubernetes fault tests on a laptop kind cluster, on the working tree before it was
  committed: `outage-test.sh` and `monitoring-test.sh` passed, and `monitoring-test.sh` failed, as
  it should, on a copy of the scrape configuration without the pod-phase filter (the stuck pods
  became targets and read down). GitHub's run above is on `8beaa8d`.
- The full manual kind exercise, several revisions earlier: a replayed recording reached review
  and an approval created a ticket, NetworkPolicy allowed exactly the intended flows, Pod
  Security rejected a non-compliant pod, the HPA scaled the API from 1 to 2 under load, and the
  worker exited within a second of SIGTERM.
- The two-image install on a laptop kind cluster with the `IMAGE`-only fallback.
- Three checks that a check can fail, each on a modified copy: the manifest policy scan (a copy of
  the API Deployment without its security context failed with KSV-0014), `check_pins.py` outside a
  git checkout (a `git archive` export passed), and the two graph tests for a lease lost during a
  node (both fail when the post-node ownership check is removed).
- The README's "See alarm to ticket without the dataset" recipe by hand (`make smoke` runs the same
  sequence on every run).
- Checks of tool behaviour rather than of this tree: `docker buildx imagetools create` keeps an
  index digest when it copies (against a local registry), and the AWS CLI image running as uid
  10001 on a read-only root filesystem.

**Not run at all:** `deploy-aws.yml` on GitHub; anything against an AWS account; a real LLM
provider in any deployed stack (every run above uses the offline provider); a gitleaks scan of
the working tree; a final release (only the `v0.1.0-rc.1` pre-release exists).

## Container image

**What exists.** One `Dockerfile`, multi-stage, with two targets. Both base images are pinned by
digest (python 3.12 slim-bookworm, uv 0.11.16).

| Target | Contains | Runs |
|---|---|---|
| `runtime` (the last stage, so the default) | everything | the Streamlit UI, `fabguard-replay`, `fabguard-monitor` |
| `slim` (`--target slim`) | everything except the six packages only those three import (streamlit, pyarrow, pandas, matplotlib, scipy, scikit-learn) with their exclusive dependencies, 29 packages in all, and `app.py` and `reports/` | the API, the worker, `fabguard-init` |

- **The same split everywhere.** Compose runs `slim` for `init`, `api`, `worker` and `alert-sink`
  and `runtime` for `ui` and `monitor`. Kubernetes runs `slim` for the API, the worker and the
  migration Job and `runtime` for the UI. ECS runs `slim` for the api, worker and migrate tasks and
  `runtime` for the ui and replay tasks. The release publishes `<version>` and `<version>-slim`
  after testing them in those roles; the AWS deploy workflow pushes `sha-<commit>` and
  `sha-<commit>-slim` to one ECR repository.
- **The split is checked.** `scripts/check_images.sh` imports those three modules in a `docker run`
  and asserts that the excluded packages are absent from `slim` and importable in `runtime`. The
  CI image job runs it on every build.
- **Locked dependencies.** The builder runs `uv sync --frozen --no-dev --no-editable`: every
  runtime dependency comes from `uv.lock` with its sha256 checked.
- **Pinned build backend.** `uv.lock` does not record build requirements, and the project itself
  is built from source in an isolated environment, so `pyproject.toml` pins the build backend and
  its dependencies (`hatchling` and five more) to exact versions in `[build-system]`. Those are
  version pins, not hashes: a hash-checked build needs a hashed build constraint passed to uv in
  the Dockerfile, which is not done. They are bumped by hand, together. Every image build (CI,
  the release, local) builds the project with them.
- **What the final stages hold.** Only the virtualenv (no uv, pip or build tools), with
  third-party `tests/` directories pruned. `apt-get upgrade` runs so that fixable Debian CVEs in
  the pinned base are patched at build time.
- **User and filesystem.** User and group `10001:10001`, no home, no shell, app code owned by
  root, only `/app/runs` writable. It works with a read-only root filesystem.
- **Labels and health checks.** OCI labels take `VERSION`, `REVISION` and `CREATED` build
  arguments. The images have no `HEALTHCHECK` of their own, because each runs several different
  commands; Compose, Kubernetes and ECS define the check per service.
- **Build context and extras.** `.dockerignore` is an allow-list. The `bge` extra is not
  installed, so the image uses the `hash` embedder.

**Size, measured 2026-12-17** on a local build of `f1c8038` (arm64, Colima). `runtime`:
`docker images` reports 1.24 GB on disk, `docker image inspect` Size is 271475753 bytes (271 MB) and
`/opt/venv` is 720 MB. `slim`: 525 MB on disk, Size 110841823 bytes (111 MB) and `/opt/venv` 192 MB.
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
CVE-2025-7458 and `zlib1g` CVE-2023-45853, and HIGH findings in the Kerberos libraries (15 each in
four packages), `libsqlite3-0` (5), `dpkg`, `gzip`, `libacl1`, `libncursesw6`, `libtinfo6`,
`libsystemd0`, `libudev1`, `ncurses-base`, `ncurses-bin` and `perl-base`. The number depends on the
database date; this breakdown is from the run in Last verified. They come from the Debian base layer, not from the Python dependencies (pip-audit
reports none). Nothing is suppressed in a `.trivyignore`, so the gate rechecks them whenever
Debian ships a fix. No package was removed to shrink the list.

**The upstream images are scanned, not gated.** The stack also runs four images this repository
does not build: pgvector (in Compose, in Kubernetes, as the CI test database and as the `roles`
container on ECS), Prometheus, Alertmanager and Grafana. `make scan-third-party` runs the same
Trivy query on the digests pinned in `compose.yaml`, and the CI job of that name does so on every
run, weekly included, and sends the findings to code scanning. It reports and does not fail,
because a finding there is fixed by an upstream release and a pin bump, not by a change here. All
four carry fixable CRITICAL or HIGH findings today; the counts are in
[Last verified](#last-verified). Almost all are in Go binaries, built with an older Go standard
library or `golang.org/x/net`: Prometheus, Alertmanager and Grafana themselves, and `gosu` in the
pgvector image, which the entrypoint uses to drop root (the one CRITICAL is there). The rest are
a few Debian packages in the pgvector image and Alpine packages in Grafana. Each pin is the newest
release of its line, and the newer Grafana minor and the alternative tags that were scanned
(distroless Prometheus and Alertmanager, bookworm pgvector) had as many findings or more, so there
is no pin to move to yet. None of these findings was read for reachability. The three
observability images listen on 127.0.0.1 only under Compose.

The two CRITICAL findings were read against what the image contains and what FabGuard does:

| Finding | What it needs | In this image |
|---|---|---|
| `zlib1g` CVE-2023-45853 | A caller of MiniZip's `zipOpenNewFileInZip4_64` given a long filename, comment or extra field. MiniZip is a contrib directory of zlib, not part of the library. | Debian does not build MiniZip into `zlib1g` (its tracker marks the bookworm package "ignored: contrib/minizip not built"), and the image has no `libminizip` package. Python's `zipfile`, which `fabguard.ims` uses to read a dataset archive, is its own implementation on top of zlib's inflate. The vulnerable function is not in the image. |
| `libsqlite3-0` CVE-2025-7458 | An attacker who can run SQL of their choosing: a crafted `SELECT` with a very large number of `ORDER BY` expressions (SQLite 3.39.2 to 3.41.1; the image has 3.40.1). | The library is present, because Python's `sqlite3` module links it. Every deployment here runs PostgreSQL; SQLite is used by the unit tests only. No route, UI control or command takes SQL from a caller: storage runs SQLAlchemy statements with bound parameters. The settings refuse a `FABGUARD_DATABASE_URL` that is not a PostgreSQL URL, so the services cannot be pointed at SQLite through it. |

That is a reading of the advisories and the code, not a proof, and it covers these two only. The
HIGH findings were not analysed: in the image the Kerberos libraries are depended on by `libtirpc3`,
and whether any affected path in them, or in the other packages, is reachable from FabGuard is not
known. The
`audit` target
ignores one advisory, CVE-2026-137940 in pillow 13.0.0, published on 2026-12-22 with no fixed
release: a crash in `ImageMath` integer divide and modulo. pillow is there only for Streamlit,
matplotlib and fastembed, and nothing installed outside Pillow calls `ImageMath`. This is a
reachability argument from reading the sources, not a proof. The four orjson advisories ignored
before it are gone: langsmith 0.18.0 uses `meteorjson`, and orjson is no longer in the lock.
`/app/x` and
`/opt/venv/x` writes fail with permission denied inside the image; `/app/runs/x` succeeds.

Not done: the amd64 images were built and run only by GitHub Actions, never on this machine
(aarch64); no CVE scan beyond Trivy's vulnerability scanner; the `apt-get upgrade` layer makes the image depend on the Debian archive on the build date,
so it is not bit-for-bit reproducible. Delete the layer when the base digest is bumped.

## Docker Compose

**What exists.** `compose.yaml`, with these services:

| Service | Image | Role |
|---|---|---|
| `postgres` | PostgreSQL 16 + pgvector, pinned by digest | the database |
| `init` | `slim` (this service has the build section for it) | applies the migrations and indexes the reference corpus, as the database owner |
| `db-roles` | the pgvector image, for `psql` | one-shot, after `init`: creates the three data-only database roles from `deploy/k8s/base/config/runtime_role.sql` |
| `api`, `worker` | `slim` | the API and the worker |
| `ui` | `runtime` (this service has the build section for it) | the Streamlit UI |
| `monitor` (profile `tools`) | `runtime` | `fabguard-monitor` |
| `prometheus`, `alertmanager`, `grafana`, `alert-sink` (profile `observability`) | upstream images pinned by digest; `alert-sink` runs `slim` | metrics, alerts, the dashboard and a local webhook receiver |

- **One database role per process type**, with per-table grants and no `CREATE` on schema
  `public`: `fabguard_app` for the API (the only role that can insert approvals and tickets),
  `fabguard_worker` for the worker, and `fabguard_ui` for the UI, the monitor and replay. Each
  has a `FABGUARD_*_DB_USER` and `_PASSWORD` pair with a LOCAL-ONLY default password, and each is
  shared by every replica of its process type. Only `init` and `db-roles` use the owner. The
  limits of this separation are under [Database roles](#database-roles).
- **Two networks.** `db` holds PostgreSQL and the services that open a database connection
  (`init`, `db-roles`, `api`, `worker`, `ui`, `monitor`). The default network carries HTTP between
  the API, the worker, the UI and the observability containers, which are on that network only
  and cannot reach PostgreSQL.
- **Hardening.** Every app service has `read_only`, a `/tmp` tmpfs (64 MB; 128 MB for the UI),
  `cap_drop: ALL`, `no-new-privileges`, `init`, CPU, memory and pid limits, and a health check
  (api `/readyz`, ui `/_stcore/health`, worker `/livez` on 9100).
- **Order and shutdown.** `init` completes, then `api` is healthy, then `ui` and `monitor` start.
  The worker's `stop_grace_period` is 60 s.
- **Ports and mounts.** Host ports bind to 127.0.0.1. PostgreSQL has none: its superuser password
  is a published default, so it is reachable from the host only with the opt-in
  `compose.db-port.yaml`, for running the code from a checkout. The API and the worker mount
  `runs/` read-only; only the UI mounts `data/`.
- **It starts with no configuration.** The defaults for the database password and the three role
  tokens are marked LOCAL-ONLY in the file and must not be used anywhere a network can reach. The
  API refuses the placeholder tokens unless `FABGUARD_ALLOW_INSECURE_DEFAULTS=true`, so the
  Compose file sets that flag to `true` by default (set it to `false` to have the API insist on
  real tokens). The LLM provider defaults to `offline`, so no key is needed.
- **The model is optional.** Only the UI Replay view and `fabguard-replay` need it; without it
  the stack starts and the Replay page shows a warning.

```bash
make up                        # mkdir -p runs data; docker compose up -d --build
make up-observability          # the same plus Prometheus 127.0.0.1:9090, Alertmanager :9093 and Grafana :3000
make smoke                     # throwaway project fabguard-smoke; needs ports 8000, 8501, 9090, 9093, 3000
make down                      # stops everything, keeps the volumes
docker compose --env-file /dev/null config -q     # file is valid
```

UI 127.0.0.1:8501, API 127.0.0.1:8000; PostgreSQL 127.0.0.1:5432 only with `compose.db-port.yaml`.
Override ports with `FABGUARD_API_PORT`, `FABGUARD_UI_PORT`, `FABGUARD_POSTGRES_PORT`,
`FABGUARD_PROMETHEUS_PORT`, `FABGUARD_ALERTMANAGER_PORT`,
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
[Last verified](#last-verified). These are single runs, not a repeat series. The test polls the
rule list until every rule reports health `ok`, because Prometheus has not evaluated every rule
group when it first answers. Alertmanager's delivery is checked for a synthetic alert posted to it, and the
`SMOKE_CHAOS=1` phase checks that Prometheus's own rule firing reaches the webhook (see
[Observability](#observability)). Plain `make smoke` leaves that phase out; the CI job sets
`SMOKE_CHAOS=1`. A worker stopped by hand on the same stack exited 0, and `FabGuardWorkerDown`
fired and reached the webhook (Last verified). Not covered: a Linux developer host with a bind-mounted `runs/` (the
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

**What exists.** `.github/workflows/ci.yml` (`CI`), on push to `main`, pull requests, manual
dispatch and a weekly schedule (Mondays 03:17 UTC). The weekly run is for what changes while the
code does not: a new advisory against a locked dependency, a new fixable finding in the image. Workflow permissions are `{}` with per-job grants, every action is pinned to a full commit
SHA with the version in a comment, jobs have timeouts, and a newer push cancels a superseded
pull-request run. Jobs:

| Job | What it runs | Local equivalent |
|---|---|---|
| `lint` | ruff check and format on the whole repository (the Kaggle notebook is excluded in `pyproject.toml`), mypy on the 15 runtime modules listed in `pyproject.toml`, shellcheck, actionlint, hadolint, `docker compose config --quiet` on the default stack and each opt-in override, the repeated-pins check, the Makefile strict-mode check | `make lint` |
| `secrets` | gitleaks over the full history with `.github/gitleaks.toml` | `make secrets` |
| `test` | pytest with branch coverage against a pgvector service container, fail under 73% (`pyproject.toml`). One module applies `runtime_role.sql` with `psql` and runs the API, the worker and the UI's writes as the three least-privilege roles; it fails, and does not skip, when the runner has no `psql` 15 or later | `make test-pg` |
| `test-python-313` | the same tests on Python 3.13, the other version `pyproject.toml` allows (the image ships 3.12), against the same pgvector service; no coverage floor, and not a required check | `UV_PROJECT_ENVIRONMENT=<dir> uv run --python 3.13 pytest -q` |
| `observability` | promtool config, rules and rule unit tests; `amtool check-config` on the Alertmanager config; dashboard and alert queries checked against the real metric classes | `make obs-validate` |
| `audit` | pip-audit of the locked runtime dependencies. pip-audit and its own dependencies are a dependency group in `uv.lock`, run from it in a throwaway environment; the group is not installed in the images or the dev environment | `make audit` |
| `image` | Buildx build of both Dockerfile targets (`runtime` and `slim`), linux/amd64, GitHub Actions layer cache, `scripts/check_images.sh` on the pair, both saved as artifacts | `make build`, `docker build --target slim`, `scripts/check_images.sh` |
| `scan` | Trivy 0.77.0 on the `runtime` image: SARIF to code scanning (not for fork PRs), then fail on fixable CRITICAL/HIGH; the same gate on the `slim` image | `make scan`, `make scan SCAN_TAR=...` |
| `scan-third-party` | Trivy on each of the four upstream images pinned in `compose.yaml` (one matrix leg per image): the counts go to the job summary and the findings to code scanning. Advisory: it does not fail on findings and is not a required check | `make scan-third-party` |
| `smoke` | loads both images and runs `scripts/smoke_test.sh` with `SMOKE_CHAOS=1`: the end-to-end path, then a PostgreSQL outage and recovery | `SMOKE_CHAOS=1 make smoke` |

**The coverage total is uneven.** By lines, the API, worker, storage, graph, retrieval,
observability and configuration modules are each above 90%. The least covered, measured with
`make test-pg` on `e60944d`, are `download` (36%), `audit` (42%), `train` (46%), `paderborn` (54%),
`ferrara` (56%) and `retrieval_eval` (57%), with `ims` next at 75%. These are the dataset, training,
rig-loader and retrieval-evaluation commands; `retrieval_eval` needs PostgreSQL, not the dataset.
The numbers they produced, including the headline result, are backed mainly by the recorded runs in
[`reports/`](../reports), not by tests that would catch a change to that code. `uv run coverage
report` after `make test-pg` prints the table per module (its `Cover` column counts branches too,
so it reads a little differently).

Also: `.pre-commit-config.yaml` (ruff, mypy on the runtime modules, hygiene hooks, gitleaks;
`pre-commit install` to use it; it does not run shellcheck, actionlint or hadolint, which `make lint` does),
`.github/dependabot.yml` (uv, github-actions, docker, docker-compose and Terraform, weekly and
grouped), `CODEOWNERS` and a pull-request template. Tool images in the `Makefile` are pinned by
digest and run through Docker, so besides Docker and uv nothing needs installing. Dependabot cannot
see those pins; bump them by hand.

`make setup` installs the locked dev environment. `make format` applies ruff. The Docker-based tool
targets (`lint-shell`, `lint-workflows`, `lint-docker`, `secrets`, `scan`, `scan-third-party`,
`obs-validate`, `tf-validate`, `tf-nodiff`, `tf-scan`) bind-mount
the checkout; outside CI they first check that Docker can see it and stop with a message that
says so if it cannot (Colima and Lima share only `$HOME` by default).

Every recipe runs under bash with `set -euo pipefail`. The flags are part of `SHELL` in the
`Makefile`, because GNU Make 3.81 (the `/usr/bin/make` on macOS) ignores `.SHELLFLAGS`.
`make check-strict` runs real recipes against stub `docker` and `uv` commands and fails if one carries
on past a failed command, or if the Docker mount check needs `CI` to be set; `make lint` and the CI
`lint` job run it.

The database-outage phase takes about 3 minutes (its alert waits 1) and runs in the `smoke` job
on every push and pull request.

mypy checks the runtime modules, not the whole tree: `follow_imports = "silent"` and
`ignore_missing_imports` keep it to FabGuard's own code, and the tests, `app.py` and the training
and evaluation modules are not in its file list.

**Status: run on GitHub.** `ci.yml` ran on a pushed `main` commit and every job
passed (the run, the commit and the numbers are in [Last verified](#last-verified)): the amd64 build
of both image targets and its artifact hand-off to `scan` and `smoke`, the Trivy gate on both, the
Compose smoke job and the PostgreSQL test job. actionlint (with shellcheck) is also clean on every
workflow, and the commands above were run locally. A newer push cancels a superseded pull-request
run, which was not exercised.

## Release

**What exists.** `.github/workflows/release.yml`, triggered by a `v*` tag, or by hand as a
rehearsal (below). Three jobs, in order:

1. **`verify`** refuses the tag unless all of these hold, so a red commit cannot be published:
   - the tag is a semantic version and equals the `pyproject.toml` version (0.1.0; a pre-release
     suffix such as `-rc.1` is allowed);
   - the commit is an ancestor of `origin/main`;
   - `ci.yml` succeeded on that commit
     (`gh run list --workflow ci.yml --commit "$GITHUB_SHA" --status success`).
2. **`image`** publishes only what it has scanned and run:
   - it builds both targets (`runtime` and `slim`) for `linux/amd64` and `linux/arm64` under QEMU
     and pushes each to `ghcr.io/suhas-123-cell/fabguard-ai` by digest only, with a BuildKit SBOM
     and max-mode provenance;
   - a pushed digest names a multi-arch index, so it looks up each platform's own manifest digest
     and pulls, Trivy-scans (fixable CRITICAL/HIGH) and runs that single-platform image, for both
     targets on both architectures; that run is an import of the shared entry points, and arm64
     gets no smoke test;
   - on the amd64 pair `scripts/check_images.sh` checks the contents, both must carry the version
     and the commit in their labels, and the pair passes the Compose smoke test (without the
     observability profile), `slim` as init, API and worker and `runtime` as the UI;
   - only then does it apply the tags `<version>`, `<major>.<minor>` and `sha-<short>` to the
     `runtime` digest and the same tags with a `-slim` suffix to the `slim` digest, and create a
     GitHub build-provenance attestation for each.
3. **`github-release`** runs `gh release create --generate-notes` (a pre-release if the tag has a
   hyphen) with the pull command and the immutable digest.

A pre-release tag such as `v0.1.0-rc.1` gets `<version>` and `sha-<short>` only: `<major>.<minor>`
and `latest` are not moved by it.

"Run workflow" on `main` is a rehearsal: the same jobs on the same commit rules, with the steps
that make a release (tags, attestations, the GitHub release) skipped. It leaves untagged digests
in the GHCR package and nothing else. Run it before a tag and after a change to the workflow.

```bash
gh workflow run release.yml --ref main           # rehearsal: nothing is tagged, attested or released
git tag v0.1.0 && git push origin v0.1.0         # the real thing, once CI is green on that commit
docker pull ghcr.io/suhas-123-cell/fabguard-ai:0.1.0-rc.1        # the published pre-release
gh attestation verify --repo Suhas-123-cell/FabGuard-AI \
  oci://ghcr.io/suhas-123-cell/fabguard-ai@sha256:4422143dc9f7c00d73fffae11c2e05d6626b9287eaf0ebd47b8998e33053336d
```

**Status: run**, as a pre-release. The rehearsal and then the tag `v0.1.0-rc.1` both ran green
on GitHub ([Last verified](#last-verified)): the arm64 build under QEMU, the SBOM and provenance,
the per-platform manifest lookup, the scans, the runs on both architectures, the amd64 smoke
test of the pushed digests, the tags, both attestations and `gh release create`. From the laptop the
images pull without credentials, pass `scripts/check_images.sh`, carry the version and commit
labels, and `gh attestation verify` accepts both digests. Not done: a final version (`v0.1.0`
has not been tagged, so `0.1` and `latest` do not exist), a second release (so nothing shows how
an upgrade between two published versions behaves), and any enforcement: consumers can verify an
attestation, and nothing in this repository requires it before a deploy.

## Observability

**What exists.** `deploy/observability/`, run as the Compose `observability` profile (images
pinned by digest, read-only, bound to 127.0.0.1):

- **Prometheus** with four scrape targets: `api:8000`, `worker:9100`, Prometheus itself and
  Alertmanager.
- **16 alert rules**, each with a runbook annotation (`prometheus/rules/fabguard.rules.yml`), and
  promtool unit tests for every one. Twelve watch the API, the worker and the database. Four
  watch the monitoring path itself: `Watchdog`, `FabGuardMonitoringTargetDown`,
  `FabGuardTargetMissing` and `FabGuardRestartLoop`. The [Runbook](#runbook) lists them all.
- **Alertmanager** with two inhibit rules (below). It groups the firing alerts, shows them on
  `127.0.0.1:9093` and posts them to `alert-sink` (`scripts/alert_sink.py`), a local webhook
  receiver that keeps what it was sent.
- **Grafana** with a provisioned datasource (uid `fabguard-prometheus`) and one read-only
  dashboard, `FabGuard overview` (18 panels, uid `fabguard-overview`).

```bash
make up-observability           # then Prometheus > Status > Targets and Alerts; Grafana user admin
make obs-validate               # promtool check rules/config, promtool test rules,
                                # amtool check-config, scripts/check_observability.py
```

`scripts/check_observability.py` imports the real metric classes and fails if a dashboard panel or
alert queries a metric or label the code does not export, or an alert lacks a runbook. It was
shown to reject a bad metric and a bad label.

**Status: run**, with limits. On a live stack all four targets were up, every rule loaded and
only the `Watchdog` (which always fires) was active on a healthy stack, every dashboard query
evaluated, and Grafana served the provisioned dashboard. Every alert has promtool unit tests (a
series that must fire and one that must not). Two also fired for real. `FabGuardDatabaseUnreachableFromApi`
goes pending, then firing, reaches Alertmanager and the webhook, and resolves after PostgreSQL comes
back, in the `SMOKE_CHAOS=1` phase of the smoke test, which the CI smoke job runs on every push
(Last verified). `FabGuardWorkerDown` fired 141 s after the worker was stopped by hand on the
smoke stack, reached the webhook, and resolved after the worker was started again (Last
verified; one run, by hand, not part of the smoke test). `Watchdog` fires on every stack and the smoke test requires it. The other 13 rules
have not been exercised by a real fault. `FabGuardReadinessFailing` evaluates the last minute of
503s, so it clears about a minute after the last one (it is covered by promtool cases only).
`FabGuardInfrastructureErrors` looks back 6 minutes, longer than the 300 s retry of a rejected key or
model, and waits 10: errors that stop within 4 minutes never fire it, one error per retry keeps it
firing, and it clears about 6 minutes after the last error. The
Streamlit UI exports no metrics, so no alert watches it. The thresholds are starting points for a
demo-sized deployment, not tuned against traffic.

**One outage, one page.** A database outage raises several alerts, so Alertmanager inhibits the
symptoms while a cause is firing:

| While this fires | These are not sent |
|---|---|
| `FabGuardDatabaseUnreachableFromApi` or `FabGuardReadinessFailing` | `FabGuardWorkerDown`, `FabGuardInfrastructureErrors`, `FabGuardRestartLoop`, `FabGuardWorkerStalled`, `FabGuardHighServerErrorRate`, `FabGuardDeliveriesNotDraining` |
| `FabGuardDatabaseUnreachableFromApi` | `FabGuardReadinessFailing` |

An inhibit rule can only hold back an alert that fires after its source.
`FabGuardDatabaseUnreachableFromApi` waits 1 minute. The worker retries for five minutes before it
exits and `FabGuardWorkerDown` waits 2 more, so in a database outage the cause is firing well
before the symptom can. Inhibited alerts stay visible in Prometheus and in the Alertmanager
UI, and they are sent as usual when the cause is something else (a worker that dies by itself still
raises `FabGuardWorkerDown`).

The smoke test's outage phase checks both halves on a real outage. When the database alert has been
delivered, no `FabGuardWorkerDown` notification may have reached the receiver. Then a worker-down
alert is handed to Alertmanager while the database alert is firing: Alertmanager must report it as
suppressed, naming the alert that inhibits it, and it must not be delivered in the next 20 seconds.
That second alert is posted by the test, because the real one cannot fire in an outage this short
(the worker stays up); the inhibition it exercises is the shipped rule. The other five symptom alerts are in the
same rule and were not observed being withheld.

`FabGuardRestartLoop` counts changes of the process start time, which needs the process to be
scraped after each restart. A process that dies within seconds of starting never is, so the rule
also fires when the target goes down and comes back three times. Both counts are a floor, not the
number of restarts.

Alertmanager runs, and the smoke test checks that Prometheus has discovered it and that a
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
seccomp profile, and has `ephemeral-storage` limits; every `emptyDir` has a size limit. `overlays/local` runs on kind; `overlays/production` is a sketch (release image,
managed database, external Secret, ReadWriteMany storage, an ingress for `/v1` only, egress policies).
`.github/workflows/k8s.yml` validates the manifests and deploys to a kind cluster on a runner.

```bash
make k8s-validate                 # kustomize build, kubeconform and a Trivy policy scan; needs kubectl

docker build -t fabguard-ai:kind .                          # the UI
docker build --target slim -t fabguard-ai:kind-slim .       # the API, the worker, the migration Job
kind create cluster --name fabguard-k8s
kind load docker-image fabguard-ai:kind fabguard-ai:kind-slim --name fabguard-k8s
kubectl apply -k deploy/k8s/overlays/local
kubectl -n fabguard wait --for=condition=complete job/fabguard-init --timeout=300s
kubectl -n fabguard port-forward svc/fabguard-api 28000:8000     # any free port
deploy/k8s/hack/load-assets.sh runs/uored-v5-seed17/model.joblib data/raw/csv/I_1_1.csv
kind delete cluster --name fabguard-k8s
```

The full sequence, including the replay and approval, is in [deploy/k8s/README.md](../deploy/k8s/README.md).
To install or upgrade with the migration Job ordered before the Deployments (a plain `kubectl apply -k`
fails on the immutable Job yet still rolls the Deployments), use
`deploy/k8s/hack/deploy.sh [overlay]`; set `IMAGE` (the UI) and `SLIM_IMAGE` (everything else) to
override the images. With only `IMAGE` set, every container gets it.

The base names two images, `ghcr.io/suhas-123-cell/fabguard-ai` for the UI and a second name,
`...fabguard-ai-slim`, that exists only for overlays to replace. The local overlay maps them to
`fabguard-ai:kind` and `fabguard-ai:kind-slim`. The production overlay maps both to the release
repository **by digest**, which is what the release scans, tests and attests; a tag can be moved.
`make k8s-validate` also runs Trivy's Kubernetes policies over the manifests and fails on a HIGH or
CRITICAL finding (removing `readOnlyRootFilesystem` from a copy of the API Deployment made it fail).

`k8s.yml` validates the manifests and then, on a kind cluster on the runner, installs the local
overlay with `deploy.sh`, checks probes, roles and the two-image upgrade, and runs three tests
that break something on purpose: `rollout-test.sh` (an API restart under load must drop no
request), `outage-test.sh` (PostgreSQL away for a minute: the worker must retry in its own
process, reach the database again and not restart) and `monitoring-test.sh` (with the example
Prometheus installed, a rollout stuck on an image that does not exist must leave the old pods as
the only scrape targets and raise neither Down alert).

**Status.** `make k8s-validate` is **run** (Last verified): base, local and production render and pass
kubeconform against Kubernetes 1.34 schemas (27 resources each; the monitoring example renders 7).
The local overlay is **run** on kind (v0.33.0) by `k8s.yml` on a GitHub runner, on every push that
touches the manifests, the source, the image or the alert rules: `deploy.sh` (the migration Job,
the roles Job, then the Deployments), the probes of the API and the worker, the check that each
workload logs in with its own data-only role, the upgrade that moves the migration Job, the API
and the worker to a new `slim` tag and the UI to a new `runtime` tag, and the three fault tests
above. The latest run and its numbers are in [Last verified](#last-verified). That job does not
replay a recording to an approved ticket and does not test the NetworkPolicy flows, the Pod
Security rejection, the HPA or SIGTERM; those were checked by hand on a laptop kind cluster on an
earlier revision and are listed in Last verified as history, not as current evidence. The
production overlay is **unrun**: it has never been applied, EFS, ingress-nginx, cert-manager and
the External Secrets flow are untested, and every `REPLACE` marker is a placeholder.

A long database outage looks different here than under Compose: after five minutes of
infrastructure errors the worker exits 1, and the kubelet's crash back-off (up to 5 minutes) then
delays its return after the database is back (see [Retries](RUNTIME.md#retries-and-dead-lettering)).
A shorter outage does not restart it.

Nothing alerts on a stuck rollout. The example Prometheus scrapes only running pods and there is
no kube-state-metrics, so a new pod that cannot pull its image or be scheduled raises no alert
while the old pods serve; `kubectl rollout status` in `deploy.sh` is the only detector
([deploy/k8s/README.md](../deploy/k8s/README.md), "Monitoring example").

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

**What exists.** `deploy/terraform/`:

- **Layout.** Ten local modules (`kms`, `network`, `ecr`, `database`, `secrets`, `storage`, `iam`,
  `alb`, `ecs`, `observability`), a `bootstrap/` root for the S3 state bucket, and `envs/dev/` (S3
  backend with native locking). Providers are pinned (aws `~> 6.75`, random `~> 3.8`) with
  committed lock files, and `required_version` is `>= 1.11`.
- **Services and images.** Three ECS services (API, worker, UI) and three one-off tasks (migrate,
  seed, replay). The api and worker services and the migrate task run the `slim` image
  (`<tag>-slim`); the ui and replay tasks run `runtime`. Every container, the seed task included,
  runs as uid 10001.
- **What is published.** The ALB publishes only the API (`/v1/*`, `/livez`, `/readyz`, `/health`)
  and answers 404 for everything else, `/metrics` included. **The UI is not published by
  default**: its service runs no tasks unless `expose_ui` is set together with HTTPS and an OIDC
  login, because it has no login of its own.
- **Storage.** EFS holds `runs/` and `data/`, because the UI writes artifacts as files that the
  API and the worker read back.
- **Database credentials.** Terraform generates the master password (ephemeral, write-only, never
  in state); only the migrate task holds it, as `PGPASSWORD`. That task definition has two
  containers: `migrate` (`fabguard-init`) and then `roles`, which runs
  `deploy/k8s/base/config/runtime_role.sql` and creates the three data-only roles (`fabguard_app`
  for the API, `fabguard_worker` for the worker, `fabguard_ui` for the UI and the replay task).
  Each service gets its own role's password as `PGPASSWORD` with a password-less URL. No password
  rotates by itself (see Known limits). The role tokens are generated the same way.
- **The psql image.** The `roles` container's image is served from a second ECR repository,
  `fabguard-mirror`, by the upstream digest; the deploy workflow copies it there once per pin, so
  a deploy does not pull from Docker Hub.
- **Health checks** use `/livez` and not `/readyz`, so a database failover does not put every
  task in a restart loop.
- **The GitHub deploy role** is trusted only for a job that has both the OIDC subject of one
  GitHub Environment of this repository and a `job_workflow_ref` of `deploy-aws.yml` on `main`,
  so another workflow file, a branch, a tag or a pull request cannot assume it, and no AWS keys
  are stored in GitHub. Its policy is scoped by resource, but it can register task definitions
  and pass the execution role, so it is worth as much as the database master credentials and
  every injected secret
  ([deploy/terraform/README.md](../deploy/terraform/README.md), "What the deploy role can reach").
- **`deploy-aws.yml`** runs only on manual dispatch from `main` (never on a push or a published
  release) and does nothing unless the repository variable `AWS_DEPLOY_ROLE_ARN` is set. It builds
  both image targets, scans them with Trivy and runs them, and only then pushes them to ECR,
  writes a CycloneDX SBOM and a GitHub provenance attestation for the pushed digest, runs the
  migration task, rolls out, smoke-tests `/livez` and `/readyz` through the ALB, and rolls back to
  the previous task-definition revisions if that fails.
- **`terraform.yml`** runs fmt, validate, a mock-provider `terraform test` of `envs/dev`,
  `make tf-nodiff`, tflint, Checkov and Trivy config with no credentials. It never plans or applies
  against an account.

```bash
make tf-validate                                   # fmt -check, init -backend=false, validate, both roots, then terraform test in envs/dev (in Docker)
make tf-nodiff                                     # the real aws provider against a hand-written applied state of the Cloud Map resources: no changes (in Docker)
make tf-scan                                       # tflint, Checkov, then Trivy config (HIGH and CRITICAL), from the images terraform.yml pins (in Docker)
```

Apply and destroy steps, the first-run order and the scanner-exception table are in
[deploy/terraform/README.md](../deploy/terraform/README.md).

**Status: validated, never applied.** `make tf-validate` (which now includes the mock apply), tflint,
Checkov (each skip justified beside the resource) and Trivy config pass locally, and `terraform.yml`
passed on GitHub; the commit and the numbers are in [Last verified](#last-verified). Its `tf-nodiff`
job is newer than that run and has run only locally.

`terraform validate` and a plan never evaluate a value the provider computes (the database address,
ARNs, the rendered `container_definitions`), which is how an output that indexed an empty list
passed every earlier check and would have failed the first apply. `envs/dev/tests/wiring.tftest.hcl`
applies the root against mock providers so those expressions run; it fails on that bug. Its runs
also cover the variants a default apply never reaches: `egress_mode = "vpc_endpoints"` (with and
without images of your own), `private_aws_endpoints`, the HTTPS listener, a spot worker with a
pinned model, and an LLM provider with its key secret
([deploy/terraform/README.md](../deploy/terraform/README.md) lists what each asserts). Its values
are invented, so it tests the wiring between modules, not AWS, and it does not test IAM policy
content (policy documents are data sources, which the mock replaces).

An offline `terraform plan` of `envs/dev` was also rendered by hand, with mock credentials and a
local stand-in for the single STS call; no request went to AWS. The resource counts are in
[Last verified](#last-verified) and the details in [deploy/terraform/README.md](../deploy/terraform/README.md). **Unrun**, and unobserved, because there is no AWS account behind this:
the EFS mounts under a read-only root filesystem, the `/tmp` tmpfs of each container, EFS access points with IAM authorisation, the
secret injection syntax, Cloud Map registration, autoscaling and circuit-breaker behaviour, every
alarm, the IAM sufficiency of the deploy role, `deploy-aws.yml` and the pgvector version RDS ships
for PostgreSQL 16 (the HNSW index needs 0.5.0 or newer; the migration task is the first real test).

**Cost, estimated and not checked.** About **$108 per month** for the dev configuration always on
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
| EFS, Secrets Manager, KMS, CloudWatch logs and 12 alarms, ECR, S3, Cloud Map | 5.37 |
| **Total** | **107.51** |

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
| Actions pinned to full commit SHAs, `permissions: {}` per workflow | `.github/workflows/` | validated (SHAs resolved with `gh api`). A convention of this repository, not enforced by a repository setting: see [GitHub settings](#github-settings) |
| Non-root uid 10001, read-only root, caps dropped, no-new-privileges, limits | image, Compose, Kubernetes, ECS | run in Compose and kind; ECS validated |
| Secret scanning of full history | gitleaks, `make secrets`, pre-commit | run locally, no leaks in the full history (Last verified); seven historical `generic-api-key` false positives (six dummy test tokens, one docstring) and the README's published `insecure-local-*` curl tokens allowlisted in `.github/gitleaks.toml` |
| Dependency audit | `make audit` (pip-audit) | run: no known vulnerabilities, one pillow advisory ignored with a stated reason |
| Image vulnerability gate | `make scan` (Trivy, `--ignore-unfixed`, CRITICAL/HIGH), and the CI `scan` job | run locally and on GitHub: no *fixable* CRITICAL/HIGH. The gate ignores findings without a fix; 2 CRITICAL and 77 HIGH unfixed Debian findings remain in the local image (Last verified, [Container image](#container-image)) |
| Upstream image scan | `make scan-third-party` and the CI job of that name: Trivy on the pgvector, Prometheus, Alertmanager and Grafana digests pinned in `compose.yaml` | run locally and on GitHub; **advisory, not a gate**. All four carry fixable CRITICAL/HIGH findings with no newer pin to move to (Last verified, [Container image](#container-image)) |
| Dockerfile and workflow lint | hadolint, actionlint, shellcheck | run |
| Terraform and Kubernetes policy scan | Checkov, Trivy config, kubeconform, Pod Security `restricted` | Checkov and Trivy config run locally and Checkov again by `terraform.yml` (0 failed checks; Trivy config 0 HIGH/CRITICAL; Last verified); kubeconform run; Pod Security enforcement run on kind (an earlier revision) |
| Static analysis | `.github/workflows/codeql.yml` (python and actions, weekly and on push and PR) | run on GitHub (Last verified); findings not reviewed beyond the green result |
| Dependency updates | `.github/dependabot.yml` | run on GitHub: Dependabot Updates runs succeeded and Dependabot pull requests are open (the review of those is outside this page). Dependabot *alerts* and *security* updates are disabled in the repository settings (read with `gh api` on 2026-12-17), so GitHub does not surface known-vulnerable dependencies on the repository; version updates are on, and `make audit` is the check that looks at the locked dependencies |
| SBOM, provenance attestation | `release.yml` (both images, BuildKit SBOM and provenance, GitHub attestation); `deploy-aws.yml` (CycloneDX SBOM artifact and GitHub attestation for the ECR digest, a separate build from the release) | `release.yml`: run for `v0.1.0-rc.1`, and both attestations verified with `gh attestation verify` (Last verified). `deploy-aws.yml`: unrun |
| No stored cloud credentials | GitHub OIDC role trusted only for a job with the `environment:<name>` subject of this repository and a `job_workflow_ref` of `deploy-aws.yml` on `main` | validated, never assumed. Another workflow file or ref cannot assume it; a push to `main` can change that workflow, and the ruleset on `main` asks for no review and lets the owner bypass its checks: see [GitHub settings](#github-settings) |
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
  No process on the host can, unless `compose.db-port.yaml` publishes the database port.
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

### GitHub settings

What is set on the public repository, as read with `gh api` on 2026-12-17:

- **A ruleset on `main`** (active): the branch cannot be deleted or force-pushed, and a change
  needs the eight `CI` jobs to pass. The repository admin role is on its bypass list, so the
  owner's direct pushes still land, each reported by GitHub as a bypass; anyone else, Dependabot
  included, needs green checks. It does not require a pull request or a review, so
  `.github/CODEOWNERS` (`* @Suhas-123-cell`) is still not enforced, and the `main`-ancestry and
  CI-success checks in `deploy-aws.yml` and `release.yml` are what stand in for review.
- **The Environment `dev`**, the one the AWS deploy role's OIDC subject names, exists and admits
  only the `main` branch. It has no required reviewers, so nothing human stands between a run of
  `deploy-aws.yml` on `main` and that role. (`copilot` is the other Environment; this repository
  does not use it.)
- Secret scanning and push protection are on. Default workflow permissions are `read`.

What is not set:

- The Actions settings allow every action and do not require SHA pinning
  (`gh api repos/<owner>/<repo>/actions/permissions` returns `"allowed_actions":"all"` and
  `"sha_pinning_required":false`). The workflows pin every action to a commit SHA, but nothing
  stops a later change from using a tag.
- Dependabot alerts are disabled (`gh api repos/<owner>/<repo>/vulnerability-alerts` answers
  404), which is the setting that shows known-vulnerable dependencies on the repository, and
  Dependabot security updates are disabled too. Private vulnerability reporting is off (so
  [SECURITY.md](SECURITY.md) names a fallback).

These are the owner's settings. Before `AWS_DEPLOY_ROLE_ARN` is set, add required reviewers to
`dev`, make the ruleset require a pull request with a code-owner review and take the admin role
off its bypass list, require SHA pinning and restrict the allowed actions to the ones the
workflows use, and turn on Dependabot alerts, Dependabot security updates and private
vulnerability reporting. Until then treat the OIDC row above as "validated by reading the
policy", not as protection.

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
| `FabGuardWorkerDown` (critical) | The worker target is gone for 2 minutes. No investigations run and deliveries pile up. Not sent while a database alert is firing: the worker exits after five minutes of database errors, so in a long database outage it is a symptom. | 1. Rule out the database first (`/readyz`, `docker compose ps postgres`). 2. `docker compose ps worker`. 3. Logs: the last "worker result" line, and whether it exited 1 after five minutes of infrastructure errors; then restart it. A killed worker loses nothing; its lease expires and the delivery is reclaimed. |
| `FabGuardReadinessFailing` (critical) | `/readyz` or `/health` has been returning 503 (rate over the last minute above zero) continuously for 5 minutes: `event_deliveries` could not be queried within 3 seconds. It clears about a minute after the last 503, so an outage that is already over does not page. | 1. `docker compose ps postgres` and `pg_isready`. 2. Connection limits, disk and, on AWS, failover state. 3. Confirm `fabguard-init` ran (`docker compose logs init`). |
| `FabGuardDatabaseUnreachableFromApi` (critical) | The API is up but has stopped reporting `fabguard_deliveries_pending`, which is omitted when the database does not answer in 2 seconds, for 1 minute. Fires even if nothing calls `/readyz`. It is meant to be the first page of a database outage and holds back the worker and symptom alerts. | Same three as `FabGuardReadinessFailing`; the API's own `/readyz` will show 503. |
| `FabGuardHighServerErrorRate` (warning) | More than 5% of requests failed with 5xx for 10 minutes (and at least 0.05 requests/s, so one error on an idle API stays quiet). | 1. `sum by (route, status) (rate(fabguard_http_requests_total{status=~"5.."}[5m]))` to find the route. 2. Search the logs for that route at ERROR and use a `request_id` from a failed response. 3. A 503 mix points at the database being unreachable; a 500 mix at a code defect or at a database that answers but refuses the query (a missing grant or migration; the log line carries the driver's error class); check the latest deploy. |
| `FabGuardAuthFailures` (warning) | The API answered 401 or 403 more than 0.2 times a second (12 a minute) for 5 minutes. The API has no rate limit or lockout of its own, so this is the only sign of someone guessing tokens. | 1. `sum by (route, status) (rate(fabguard_http_requests_total{status=~"401\|403"}[5m]))` to find the route and the code. 2. A steady 401 after a token rotation is a caller with the old token; 403 is a valid token on a route its role may not use. 3. Otherwise find the source in the API request logs (`"status":401`; `client` is the peer address), block it at the ingress or load balancer, and rotate the three role tokens if one may have been found. |
| `FabGuardHighLatencyP95` (warning) | API p95 above 1 s for 10 minutes. | 1. `histogram_quantile` per route over `sum by (le, route)` to find which route. 2. Database load and slow queries (ingest and approve are synchronous writes). 3. API CPU throttling and memory. |
| `FabGuardInvestigationsFailing` (warning) | `failed` or `dead` investigations above about 3 per 10 minutes. `failed` retries; `dead` used all 3 attempts, or was released 50 times by infrastructure errors, and failed closed with no report. | 1. Worker logs for "investigation attempt failed" (error class only). 2. The LLM provider: quota or malformed responses (timeouts, a rejected key and a rejected request show as `infrastructure_error`, see `FabGuardInfrastructureErrors`). 3. Database errors. |
| `FabGuardInfrastructureErrors` (warning) | The worker keeps hitting provider or database errors (an `infrastructure_error` outcome in the last 6 minutes, for 10 minutes; it clears about 6 minutes after the last one). The delivery is released without spending an attempt, so `failed` stays at zero and nothing finishes until the cause clears; a delivery released 50 times is dead-lettered and then shows as `dead` (`FabGuardInvestigationsFailing`). | 1. Worker logs for "worker result outcome=infrastructure_error" and the error class just before it. 2. A rejected `FABGUARD_LLM_API_KEY` or model name, or a model that does not accept the request (any HTTP 3xx or 4xx except 408, 409, 413 and 429, held back 5 minutes per delivery; a redirect means a wrong `FABGUARD_LLM_BASE_URL`; a 400 or 422 usually means the model lacks JSON-schema structured output), or an unreachable provider (egress, DNS, outage). 3. The database: `FabGuardReadinessFailing` tells that case apart. The worker keeps retrying in its own process; after five minutes of nothing but these errors it exits 1 and the orchestrator restarts it (on Kubernetes, with crash back-off of up to 5 minutes). |
| `FabGuardWorkerStalled` (critical) | A worker (the alert names its `instance`) answers scrapes but has not completed a poll or graph step for 5 minutes, for example after a database restart or a hung provider call. Its own `/livez` returns 503 from about 3 minutes. Kubernetes (liveness probe) and ECS (container health check) replace the worker on that. Compose only marks the container unhealthy and never restarts it. | 1. Worker logs around the last "worker result" line. 2. Ask the worker for `seconds_since_last_poll`: `docker compose exec worker python -c "import urllib.request as u; print(u.urlopen('http://127.0.0.1:9100/livez').read())"` (the port is not published to the host; a 503 raises HTTPError, which is the answer). 3. On Compose, `docker compose restart worker`; elsewhere check that the orchestrator did replace it. The queue is durable. |
| `FabGuardDeliveriesBacklogGrowing` (warning) | Pending deliveries are above zero and above their value 15 minutes ago, for 15 minutes: work arrives faster than it finishes. | 1. A worker is up and logging "worker result". 2. `fabguard_investigation_duration_seconds` for slow runs. 3. Add worker replicas (claims use `SKIP LOCKED`); not load-tested. |
| `FabGuardDeliveriesNotDraining` (warning) | The backlog did not reach zero in 30 minutes. | 1. Check `FabGuardWorkerStalled` and worker logs. 2. The provider (failed or dead investigations). 3. The number of workers. |
| `Watchdog` (none) | Always firing by design: the heartbeat. Alertmanager sends it to its own receiver about every minute. Its absence, not its presence, is the signal. | 1. Compose: `GET /watchdog` on the `alert-sink` shows the count and the age of the last one. 2. If it stopped, Prometheus, Alertmanager or the route between them is down: check `FabGuardMonitoringTargetDown` and `docker compose ps prometheus alertmanager`. 3. Nothing pages on its absence in this repository; a real deployment needs a dead-man's-switch service. Never silence it. |
| `FabGuardMonitoringTargetDown` (critical) | The `prometheus` or `alertmanager` scrape target has been down for 2 minutes. A dead Alertmanager cannot deliver this alert. | 1. `docker compose ps prometheus alertmanager`, or the pods in the monitoring namespace. 2. Their logs. 3. Restart; the Watchdog stopping is what catches a dead Alertmanager. |
| `FabGuardTargetMissing` (critical) | Prometheus has no `up` series at all for the API or the worker for 5 minutes (the `== 0` alerts cannot see a target that service discovery dropped). | 1. Prometheus > Status > Targets. 2. A renamed service, a scaled-to-zero Deployment or a broken relabel rule. 3. The scrape configuration. |
| `FabGuardRestartLoop` (warning) | In 15 minutes the API or the worker process start time changed 3 or more times, or its target went down and came back 3 times (which is what a loop looks like when the process dies before it is scraped): a crash loop, OOM kills or failing liveness probes. Both counts are a floor. A worker that exits after five minutes of infrastructure errors is restarted, so an outage longer than about 15 minutes looks like this. | 1. `docker compose ps` (`Restarting`) and `logs --previous`, or `kubectl -n fabguard describe pod` (Last State, Exit Code). 2. The database and the LLM provider. 3. If only the second count is rising, the process dies within seconds of starting: read its first log lines. |

The Streamlit UI exports no metrics, so no alert watches it. These runbooks were written from the
code and the rules. Two paths were followed through a real outage: the worker-down path (a worker
stopped by hand; Last verified) and the database-unreachable path (the outage phase of the smoke
test, on every CI run; Last verified).

## Not here

- Nothing has been applied to an AWS account. No ECS task, RDS instance or ALB from this repository
  has ever existed. The cost figure is an unverified estimate.
- One workflow has never run: `deploy-aws.yml` (no AWS account; it does nothing without
  `AWS_DEPLOY_ROLE_ARN`). `ci.yml`, `codeql.yml`, `k8s.yml`, `terraform.yml`, `release.yml` and
  the Dependabot configuration ran on GitHub ([Last verified](#last-verified)).
- `main` has a ruleset, but it requires no review and the owner can bypass it, and the `dev`
  Environment has no required reviewers, so `CODEOWNERS` is not enforced and no person has to
  approve a deploy. Dependabot alerts and private vulnerability reporting are off
  ([GitHub settings](#github-settings)).
- Approvals are attributed to a shared token's configured identity, not to a person.
- The only release is the pre-release `v0.1.0-rc.1`. No final version has been tagged, and
  nothing verifies an attestation before an image is deployed.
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
  tracing backend. Nothing pages anyone. Of the six symptom alerts the inhibit rules hold back,
  only `FabGuardWorkerDown` was observed being withheld, and that one was posted by the test.
  Only two alert rules have fired on a real fault ([Observability](#observability)).
- The Kubernetes production overlay is a sketch that has never been applied. kind ran one node;
  multi-node behaviour and multiple worker replicas were not tested.
- No amd64 build or run was made on this machine (aarch64 only). The amd64 images were built,
  scanned and smoke-tested only by GitHub Actions. The release's arm64 images were built under
  QEMU, where they got an import check only. The workflow does not smoke-test them: that was run
  by hand on this laptop, once, on the published `0.1.0-rc.1`, after it was tagged.
- The CRITICAL and HIGH Debian findings without a fix in the two FabGuard images are accepted,
  not suppressed. The two CRITICAL ones were read for reachability and the HIGH ones were not.
  The four upstream images (pgvector, Prometheus, Alertmanager, Grafana) carry fixable CRITICAL
  and HIGH findings that are reported and not gated, and none was read for reachability (see
  [Container image](#container-image)).
- The API has no rate limit and no lockout on failed authentication. One alert on the 401 and
  403 rate is the only detection, and on Kubernetes and AWS nothing delivers that alert to a
  person.
- Nothing alerts on a stuck Kubernetes rollout (no kube-state-metrics).
- No failover test: the checkpointer reconnect was verified by terminating database backends, not by
  restarting PostgreSQL under a running investigation or by an RDS Multi-AZ failover. The worker
  rode out a stopped PostgreSQL for about a minute, idle, in the Compose smoke test and on kind;
  an outage longer than its five-minute limit, and one that starts in the middle of an
  investigation, are covered by unit tests with stand-ins only.
- The trained model and the UORED data are not part of any pipeline here. The image and every
  deployment ship without them, so the UI Replay page needs the model loaded by hand (volume mount
  on Compose, `deploy/k8s/hack/load-assets.sh` on Kubernetes). The tests and the smoke test fit
  throwaway detectors on synthetic data, so no automated check covers the trained detector's
  inference inside a deployment. Publishing a small model and recording as a release asset for a
  one-command demo was considered and not built; the README's no-dataset recipe is the substitute.
- Database password rotation, a DB password read from a secret at connect time, and an S3-backed
  artifact store were considered and not built.
- The API does not read an evidence artifact when it accepts an event. An event whose artifact
  contradicts its envelope is accepted and fails in the worker; the producer learns why from
  `failure_reason` on the incident, not from the response to its POST.
- The retry delays (5 s doubling to a 60 s cap, 5 s contended, 15 s infrastructure, 300 s
  configuration) and the cap of 50 infrastructure releases are constants that have not been tuned
  against real outages.
- The product itself is a laboratory-data prototype; see the Limits section of the README.
