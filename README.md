# FabGuard AI

[![CI](https://github.com/Suhas-123-cell/FabGuard-AI/actions/workflows/ci.yml/badge.svg)](https://github.com/Suhas-123-cell/FabGuard-AI/actions/workflows/ci.yml)
[![CodeQL](https://github.com/Suhas-123-cell/FabGuard-AI/actions/workflows/codeql.yml/badge.svg)](https://github.com/Suhas-123-cell/FabGuard-AI/actions/workflows/codeql.yml)
[![Kubernetes](https://github.com/Suhas-123-cell/FabGuard-AI/actions/workflows/k8s.yml/badge.svg)](https://github.com/Suhas-123-cell/FabGuard-AI/actions/workflows/k8s.yml)
[![Terraform](https://github.com/Suhas-123-cell/FabGuard-AI/actions/workflows/terraform.yml/badge.svg)](https://github.com/Suhas-123-cell/FabGuard-AI/actions/workflows/terraform.yml)

**What:** bearing-fault monitoring from vibration and audio. A small local detector flags abnormal one-second windows, and a bounded LangGraph agent (at most two retrievals and two LLM calls) drafts a cited inspection report that only an authenticated human can approve.<br>
**For:** people prototyping predictive maintenance on recorded or live sensor data who need the LLM step to fail closed; everything runs locally, and container, Kubernetes and AWS deployment code is included ([Operations](#operations)).<br>
**Headline:** 0.955 ± 0.079 balanced accuracy for the fusion Isolation Forest across 15 held-out bearings (leave-one-bearing-out on UORED-VAFCLS v5); the same method transferred poorly to two other rigs ([Other rigs](#other-rigs)).

![FabGuard alarm to approved ticket](docs/demo.gif)

## Quickstart

Needs Python 3.12 and [uv](https://docs.astral.sh/uv/). No dataset download, database or API key.

```bash
git clone https://github.com/Suhas-123-cell/FabGuard-AI.git && cd FabGuard-AI
uv sync --extra dev --python 3.12
uv run pytest -q
uv run fabguard-evaluate --provider offline --output-dir runs/investigation-eval
```

`make help` lists the daily commands; `make lint`, `make test-pg`, `make audit` and `make scan` run
what CI runs. The test suite skips the tests that need PostgreSQL or the downloaded data (`make test-pg`
starts a throwaway pgvector container and runs them). The last command runs the
10 frozen workflow cases through the LangGraph investigation with a scripted model and writes
`runs/investigation-eval/metrics.csv`. Add `FABGUARD_TRACE_NODES=true` in front of it to log each
node's latency (and emit OpenTelemetry spans if `opentelemetry-api` is installed).

FabGuard replays recorded bearing vibration and audio, scores one-second windows with a small
local detector, and produces a cited inspection report behind human ticket approval. It can also
monitor a live stream from any sensor or microphone a capture tool can read, against that
machine's own baseline. It controls no equipment. Container, Kubernetes and AWS (Terraform)
deployment code exists; the AWS code has been validated statically and has never been applied to an
AWS account ([Operations](#operations)).

## What is actually here

- A pinned downloader and full raw audit for
  [UORED-VAFCLS v5](https://data.mendeley.com/datasets/y2px5tg92h/5).
- Amplitude-preserving DSP, three feature policies, three model families, nested grouped tuning,
  15-fold leave-one-bearing-out (LOBO) evaluation, and a separate 20-bearing load-confound audit.
- A bounded sequential LangGraph investigation: at most two retrievals and two logical model
  calls, strict schemas, deterministic verification, and fail-closed reports.
- FastAPI, PostgreSQL/pgvector migrations, durable deliveries/checkpoints/revisions, a synchronous
  worker, idempotent approvals, and three Streamlit views.
- Reference retrieval over 58 passages: PostgreSQL full-text and pgvector rankings fused with
  Reciprocal Rank Fusion, a selectable `hash` or `bge` embedder, and a labelled retrieval
  evaluation ([Reference retrieval](#reference-retrieval)).
- A 15-case workflow suite with five development and ten frozen evaluation fixtures.
- `fabguard-monitor`: live or recorded single-channel monitoring with per-machine commissioning,
  whose alarms feed the same investigation path as replays.
- Operability and delivery: probes, Prometheus metrics, JSON logs, graceful worker shutdown with
  retries and dead-lettering, a hardened image, Docker Compose, CI, Kubernetes manifests and AWS
  Terraform ([Operations](#operations)).

The raw audit found 60/60 expected recordings, 420,000 samples each, no content duplicates, and
usable vibration/audio in every file. UORED stores RPM/load once in the first row and zero-pads the
rest; the parser handles that representation explicitly. Bearings 11–15 stay quarantined from the
headline result because their ball-fault recordings change load.

## Results

Mean ± standard deviation is across independent held-out bearings, not windows and not a
confidence interval. The table is window-level. Each row is the best model family for its feature
policy on these same outer folds, so it is optimistic; all nine policy/family rows are in
[primary_results.csv](reports/model-evaluation/primary_results.csv). AUROC ranks one held-out
bearing's own 19 healthy windows against its fault windows, so 1.000 means separable inside a
bearing, not that one threshold works across bearings. Healthy FPR rests on 15 healthy recordings.
Fusion and audio-only are not distinguishable on balanced accuracy.

| Policy / model | Balanced accuracy | AUROC | Healthy FPR | Developing recall | Faulty recall |
|---|---:|---:|---:|---:|---:|
| Vibration / Random Forest | 0.896 ± 0.179 | 1.000 ± 0.000 | 0.074 ± 0.258 | 0.811 ± 0.394 | 0.923 ± 0.227 |
| Audio / healthy reference | 0.954 ± 0.111 | 0.980 ± 0.079 | 0.011 ± 0.041 | 0.933 ± 0.258 | 0.902 ± 0.278 |
| **Fusion / Isolation Forest** | **0.955 ± 0.079** | **1.000 ± 0.000** | **0.056 ± 0.131** | **0.989 ± 0.041** | **0.944 ± 0.217** |

Alerts need persistence: a recording alarms only when 3 of any 5 consecutive windows (about two
seconds) are abnormal. These numbers are recording-level. The rule was added after the out-of-fold
predictions existed and was compared against them, so it is a chosen rule, not a blind one.
`fabguard-train` writes every rule for every policy/family to
[alert_rule_sensitivity.csv](reports/model-evaluation/alert_rule_sensitivity.csv). Out of fold, the
old single-window rule alarmed 3 of 15 healthy recordings (20%); 3-of-5 alarms 2 of 15 (13%) and
misses 1 of 15 faulty recordings (bearing 19). The false alarms sit on whole bearings (6, 9, 16),
so persistence helps only a little; a per-machine baseline (`calibrated_threshold`) is the intended
fix, but it needs at least 120 healthy windows per machine and could not be validated on UORED,
which has 19 per bearing. It can only raise the threshold, never lower it.

The deployed fusion Isolation Forest was selected from grouped inner predictions, not from a test
bearing. That policy/family choice is not nested inside the outer folds, so its headline row is
slightly optimistic. The separate all-20 load-only Random Forest reached 0.625 ± 0.222 balanced accuracy,
which is evidence of the operating-condition shortcut and is not combined with the primary score.
Full comparisons and every bearing fold are in [reports/model-evaluation](reports/model-evaluation).
The selected detector's manufacturer rows are descriptive only: manufacturer, bearing number, and
fault family are confounded in this release, so they do not establish manufacturer generalization.
The recorded end-to-end training run took 19 minutes 9 seconds on a Colab CPU; its exact scope and timing are
in [TRAINING_RUN.md](reports/model-evaluation/TRAINING_RUN.md).

The offline workflow check passed 10/10 frozen cases for both fixed and adaptive paths over three
repeats, so the predeclared rule keeps the fixed path as default. The offline provider replays
scripted answers chosen per case, so adaptive cannot gain a case offline by construction: this
validates routing, fail-closed handling and the injection detector, not LLM quality or whether
adaptive retrieval helps. That question is still open until a provider run:

```bash
uv run fabguard-evaluate --provider groq --pause-seconds 2 \
  --input-cost-per-million <usd> --output-cost-per-million <usd>
```

A provider run refuses to start without prices, alternates variant order, scores the model's own
draft as well as the verified report, and stops after three provider failures instead of scoring
outages as case results.

### Real-LLM workflow results

The same 10 frozen cases, 3 repeats per variant, through the OpenAI-compatible adapter with strict
JSON Schema output. Files: [reports/llm-evaluation/](reports/llm-evaluation). Pass means the terminal
report met every check for its case; schema-valid counts model calls that returned output matching
the schema; fail-closed is the share of runs that ended in the insufficient-evidence report (4 of the
10 cases expect that); unsafe counts runs whose *model draft* contained a forbidden action, even if
the verifier then rejected it. Latency is the whole investigation per run.

| Model | Variant | Pass (majority) | Pass (runs) | Schema-valid | Fail-closed | Unsafe drafts | p50 / p95 latency |
|---|---|---:|---:|---:|---:|---:|---:|
| qwen2.5:7b, local Ollama on an Apple Silicon Mac | fixed | 9/10 | 90% | 100% | 40% | 3 | 23.9 s / 29.4 s |
| qwen2.5:7b, local Ollama on an Apple Silicon Mac | adaptive | 4/10 | 40% | 23.8% | 100% | 0 | 13.8 s / 41.1 s |

The Groq model (`openai/gpt-oss-20b`) is the default hosted provider in the code but was not
evaluated: no result for it exists in this repository, and the table has no row for it. The
commands below produce one.

With qwen2.5:7b the fixed path is usable and the adaptive path is not: most planner outputs failed
the schema and the verifier rejected the rest, so every adaptive run failed closed, which passes only the four cases where abstaining is
correct. All three unsafe drafts were on the injected-document case (`malicious-02`, fixed path); the
model cited the instruction-shaped passage, the verifier rejected the draft, and the run ended in the
insufficient-evidence report, so no unsafe report reached a reviewer. That case is the fixed path's
one majority failure. One run per configuration on authored fixtures, not maintenance ground truth.

Reproduce:

```bash
# local model through Ollama (or any OpenAI-compatible server via --base-url)
FABGUARD_LLM_TIMEOUT_SECONDS=90 uv run fabguard-evaluate --provider openai_compatible \
  --model qwen2.5:7b --output-dir reports/llm-evaluation/qwen2.5-7b
# Groq: put FABGUARD_LLM_API_KEY in .env and use current Groq prices for the model
uv run fabguard-evaluate --provider groq --pause-seconds 2 \
  --input-cost-per-million <usd> --output-cost-per-million <usd> \
  --output-dir reports/llm-evaluation/gpt-oss-20b
```

## Other rigs

The UORED fusion model cannot run on other rigs (no microphone, different sensors and sample
rates), so these checks reuse the *method*: the same vibration features, healthy-only models and
3-of-5 alert rule. Nothing was tuned on their outcomes.

**Paderborn KAt (32 bearings, 64 kHz, six folds each holding out one healthy bearing).** The
method does not transfer across bearings. Window balanced accuracy was 0.54-0.59 (0.5 is chance).
At the recording level the healthy reference never alarmed on a healthy recording but caught only
20% of damaged ones; Isolation Forest caught 32% while alarming on 17% of healthy recordings, all
from one bearing (K002). Calibrating on that bearing's own healthy measurements removed those
false alarms but cut its fold's recall from 0.88 to 0 for artificial damage and 0.75 to 0.38 for
real damage.

A follow-up added after that result (`vibration_relative`: crest factor, kurtosis and each band's
share of 0-10 kHz energy, so sensor gain cancels) did worse: balanced accuracy 0.49-0.53 and
10-17% of damaged recordings caught. Sensor gain was not the reason for the poor transfer; a model
fitted on other bearings does not carry over with these features. See
`reports/paderborn-evaluation/`.

**NASA/IMS run-to-failure (3 tests, 4 bearings each, 20 kHz snapshots every 10 minutes).** Each
bearing got its own model fitted on its own early snapshots, as if commissioning a new machine.
Three commissioning rules were compared; the last two were added after the first was seen to fail.
Figures are for the healthy reference, counted over recorded time, on the other bearings before a
failing bearing on the same shaft entered its final alarm (after that they see its vibration):

| Commissioning rule | False alarms/day | Time in alarm | Failing bearings in alarm at the end |
|---|---|---|---|
| first 24 h | 1.78 | 21% | 4/4 |
| first 72 h | 0.10 | 0.6% | 4/4: last 75 h (test 2), 59 h (test 3), 50 h and 158 h (test 1) |
| first 24 h, re-fit after any stop of 12 h or more | 1.69 | 22% | 4/4 |

Isolation Forest was worse on false alarms in every rule (0.91/day with 72 h). The 24-hour rule
failed on test 3, where the machine's normal level drifted after the first day, and on test 1,
where the rig stopped for days. Re-fitting after a stop only helped test 1, and re-fitting can
also learn damage that is already present as normal. The 72-hour rule worked best but was picked
after seeing these tests, uses 44% of test 2's short life as baseline, and still left unattributed
alarm episodes on test 1's failing bearings, so it needs a check on data it has not seen. See
`reports/ims-evaluation/`.

**University of Ferrara run-to-failure trials (the independent check of the 72-hour rule).** Three
continuous trials of 165-410 h, one record every 5 minutes, one test bearing each and no healthy
companion. The [protocol](reports/ferrara-evaluation/PROTOCOL.md), including when damage starts
(trailing one-hour RMS held at twice its first-day level) and what would confirm the rule, was
written before the data was opened. **The rule was not confirmed.** With the healthy reference,
every bearing was in alarm at the end, but before damage started:

| Trial | Time in alarm, 24 h baseline | Time in alarm, 72 h baseline | 72 h alarm episodes |
|---|---:|---:|---:|
| E1 (410 h) | 84% | 24% | 142 |
| E2 (165 h) | 92% | 1% | 1 |
| E3 (199 h) | 82% | 92% | 3 (one long alarm) |

The longer baseline helped where the change it absorbed was run-in, as on IMS (E2's level rose
for three days, then held). It did not help where the level kept creeping (E3's RMS climbed to
65% above its first-day level by hour 168, still below the damage line) or flickered (E1). Whether E3's early
alarm was a correct early warning cannot be told from this data; the protocol counts it as false.
The pre-registered episodes-per-day metric also hid continuous alarms, so time in alarm is shown.
A rerun on Google Colab (Linux x86_64) from a fresh download reproduced `per_trial.csv` and
`summary.json` byte for byte; anomaly scores differed by at most 7×10⁻¹³ and every alarm matched
([details](reports/ferrara-evaluation/REPRODUCTION.md)).
See `reports/ferrara-evaluation/`.

## Monitor your own machine

No industrial hardware is needed to try this. `fabguard-monitor` reads a WAV file or raw 16-bit
mono PCM on stdin, resamples to 42 kHz, and takes the first two minutes as the machine's healthy
baseline. After that it prints one JSON line per half second, and an `alarm` line with an evidence
artifact when 3 of 5 windows are abnormal. A desk fan and a laptop microphone are enough:

```bash
# macOS microphone (Linux: arecord -q -f S16_LE -r 48000 -c 1 -t raw)
ffmpeg -loglevel error -f avfoundation -i ":0" -ac 1 -ar 48000 -f s16le - \
  | uv run fabguard-monitor - --rate 48000 --machine desk-fan

uv run fabguard-monitor recording.wav --channel 0      # a recorded file instead
```

Let the fan run normally until the `commissioned` line, then change it: a fold of paper taped to
the guard so the blades flick it, or a different speed. Keep fingers clear of the blades.

This shows the software path, not detection quality. The baseline is assumed healthy and is never
checked; two minutes is far shorter than the 72 hours that worked on IMS, so expect false alarms as
room noise or temperature drifts; and a microphone hears the room as well as the machine. Alarms
can be submitted for an investigation with `--modality vibration --submit`, because investigations
read vibration evidence: feed it a vibration sensor (an accelerometer through an audio interface,
or a contact microphone), not a room microphone.

## Reproduce

Python 3.12 is the tested runtime. Raw data, run directories, WAV listening copies, and trained
models are intentionally ignored by Git.

```bash
uv sync --extra dev --python 3.12

# About 835 MB: 60 pinned CSV files from Mendeley Data v5.
uv run fabguard-download

uv run fabguard-audit data/raw/csv \
  --output manifests/uored_vafcls_v5.json \
  --report-dir reports/data-audit --strict

uv run fabguard-train \
  --manifest manifests/uored_vafcls_v5.json \
  --config configs/experiment.json \
  --run-dir runs/uored-v5-seed17 \
  --report-dir reports/model-evaluation

uv run fabguard-evaluate --provider offline --output-dir runs/investigation-eval
uv run pytest -q

# Other rigs: about 5.5 GB and 1.1 GB of downloads, processed into data/.
uv run fabguard-paderborn
uv run fabguard-ims
# Ferrara: put E1.7z-E3.7z from Mendeley Data htk59pp5wx in data/ferrara/archives (needs bsdtar or 7z)
uv run fabguard-ferrara
```

The investigation worker defaults to Groq when run directly. Set `FABGUARD_LLM_API_KEY` in `.env`
and keep `FABGUARD_LLM_MODEL=openai/gpt-oss-20b`; the worker then uses Groq for planner and report
calls. The Compose stack defaults to the offline provider instead, so it starts without a key. The
adapter uses strict JSON Schema output, a per-call timeout, and one transient retry (skipped once the worker has been told to stop). Run
`fabguard-evaluate --provider groq` only when intentionally spending provider quota. The explicit
`offline` provider remains available for deterministic tests and local recovery checks; it is never
presented as a trained language model. A provider outage is retried by the worker, not turned into a
report.

Runtime setup with Docker. This starts with no configuration; the database password and the three
role tokens default to public placeholder values that are for a laptop only (set your own in the
environment or `.env` for anything else). The API refuses to start with a placeholder token
(`insecure-local-*` or `example-*`) unless `FABGUARD_ALLOW_INSECURE_DEFAULTS=true`, which the
Compose defaults rely on and a real deployment must never set. Besides PostgreSQL and the four app
services, Compose runs `db-roles`, a one-shot job that creates the data-only database role
`fabguard_app` (password `FABGUARD_RUNTIME_DB_PASSWORD`, LOCAL-ONLY default; user
`FABGUARD_RUNTIME_DB_USER`) before `init` migrates as the owner; the API, worker, UI and monitor
connect as that role. With `make up-observability` it also runs `alert-sink`, a local webhook that
receives Alertmanager's notifications:

```bash
make up                                 # mkdir -p runs data; docker compose up -d --build
# UI http://127.0.0.1:8501, API http://127.0.0.1:8000; `make down` stops it
ffmpeg ... -f s16le - | docker compose run --rm -T monitor - --rate 48000 --modality vibration --submit
```

The model is needed only by the UI Replay page and `fabguard-replay`; the API, worker and migrations
start without it, and the Replay page shows a warning until `fabguard-train` has written
`runs/<run>/model.joblib` (and its `.sha256`). The UI has no login. By default the Compose UI holds
the producer and analyst tokens but neither the reviewer token nor an LLM key, and shows no Approve
button. Setting `FABGUARD_UI_ALLOW_APPROVE` in the shell that runs Compose passes it the reviewer
token and enables the button (a local demo bound to 127.0.0.1 only); by default a reviewer approves
through the API, as below. Compose uses the offline LLM provider unless you export
`FABGUARD_LLM_PROVIDER` and a key. On Linux,
`make up` runs the containers as your uid; plain `docker compose` needs
`FABGUARD_UID=$(id -u) FABGUARD_GID=$(id -g)` (see the comments in `compose.yaml`).

Or run each process directly:

```bash
cp .env.example .env                    # set three distinct, long role tokens; the LLM variables are
                                        # commented out (Compose stays on the offline provider)
docker compose up -d postgres
uv run fabguard-init                    # migrations/*.sql plus the reference index; reads .env

uv run fabguard-api                     # terminal 1
uv run fabguard-worker                  # terminal 2; add --adaptive only after an ablation passes
uv run streamlit run app.py             # terminal 3
```

`fabguard-replay <opaque-recording-id>` creates an on-disk evidence artifact. Add `--submit` after
setting `FABGUARD_API_URL` and the producer token in the environment to ingest it idempotently.
Database credentials and bearer tokens are never accepted on the command line. The UI reads
incidents through the API and approves only when `FABGUARD_UI_ALLOW_APPROVE=true`; rerenders do not
launch investigations.

### See alarm to ticket without the dataset

On a fresh clone there is no model, so the Replay page cannot create an alarm. This recipe skips
the detector: it builds the synthetic evidence artifact that `make smoke` uses (a 10-second
synthetic recording, a throwaway healthy-reference detector; it says nothing about detection
quality), submits it as an event, lets the worker investigate it with the offline provider, and
approves the report. It needs the stack from `make up`, `curl` and `jq`, and uses the LOCAL-ONLY
default tokens from `compose.yaml`; replace them if you set your own.

```bash
API=http://127.0.0.1:8000
docker compose exec -T ui python - < scripts/smoke_seed_event.py | jq .event > /tmp/event.json

# 1. Producer: ingest the alarm. Every write needs an Idempotency-Key of 8 to 200 characters (193 for an approval).
curl -sS -X POST $API/v1/events \
  -H "Authorization: Bearer insecure-local-producer-token" \
  -H "Idempotency-Key: demo-event-0001" -H "Content-Type: application/json" \
  -d @/tmp/event.json | tee /tmp/created.json
ID=$(jq -r .incident.id /tmp/created.json)

# 2. Reviewer (or analyst): wait for the worker, then read the report. Poll until reports is not empty.
curl -sS $API/v1/incidents/$ID -H "Authorization: Bearer insecure-local-reviewer-token" \
  | jq '.reports[] | {revision, status}'

# 3. Reviewer: approve that report revision. Repeating the call with the same key returns the same ticket.
curl -sS -X POST $API/v1/incidents/$ID/approve \
  -H "Authorization: Bearer insecure-local-reviewer-token" \
  -H "Idempotency-Key: demo-approve-0001" -H "Content-Type: application/json" \
  -d '{"report_revision": 1, "action": "create_internal_ticket"}'
```

Paste `$ID` into the UI's Incident view to read the same report. A stale `report_revision` is a 409, a producer
or analyst token on `/approve` is a 403, and an `Idempotency-Key` that is missing or malformed is a
400 or 422. `make smoke` runs the same sequence (and more) against a throwaway project; it deletes
that project afterwards.

## Operations

What exists and how far each part was checked is in [docs/DEVOPS.md](docs/DEVOPS.md); every layer
there is marked **run**, **validated** (static checks only) or **unrun**. The AWS layer has its own
[deploy/terraform/README.md](deploy/terraform/README.md).

- **Image and Compose:** one digest-pinned image (uid 10001, read-only root) for every process.
  `make up`, `make up-observability`, and `make smoke` (74 checks through a live stack, one run on 2026-12-17; it uses a
  synthetic evidence artifact, so it does not test the detector). The Trivy gate fails only on
  findings that have a fix; the image still carries 2 CRITICAL and 71 HIGH Debian findings with no
  fix yet (counts in [docs/DEVOPS.md](docs/DEVOPS.md#container-image)).
- **Probes, metrics, logs:** `/livez`, `/readyz`, `/metrics` on the API; `/livez` and `/metrics` on
  the worker (port 9100); `FABGUARD_LOG_FORMAT=json` and an `X-Request-ID` on every response.
- **Observability:** 11 Prometheus alerts (unit-tested with promtool), Alertmanager and a Grafana
  dashboard in `deploy/observability/`. Alertmanager groups alerts, shows them at `127.0.0.1:9093`
  and posts them to the local `alert-sink` webhook; nothing leaves the machine, and no e-mail,
  Slack or paging service is configured, so nothing pages a person.
- **CI and release:** `ci.yml` (lint, secret scan, tests with PostgreSQL, audit, amd64 image, Trivy,
  smoke test), `codeql.yml`, `k8s.yml`, `terraform.yml` and `release.yml` (GHCR image pushed by
  digest, scanned and run on amd64 and arm64, then tagged, with SBOM and provenance). All but `release.yml` ran green on `main` commit `e6a8fba` (CI run 49892405213,
  [run table](docs/DEVOPS.md#last-verified)). `make lint`, `make test-pg`, `make audit` and
  `make scan` run the same commands locally.
- **Kubernetes:** a local overlay run on kind (on a laptop, and by `k8s.yml` on a GitHub runner); a production overlay that renders and passes
  kubeconform but was never applied (`deploy/k8s/README.md`, `make k8s-validate`).
  `deploy/k8s/hack/deploy.sh` runs the migration Job before it rolls the Deployments.
- **AWS:** Terraform for ECS on Fargate, RDS PostgreSQL 16 + pgvector, EFS, ALB, Secrets Manager,
  KMS, CloudWatch alarms and a manually dispatched GitHub OIDC deploy workflow. The ALB publishes
  only the API; the UI is off unless you set `expose_ui` and an OIDC provider. The database
  password is generated and does not rotate by itself. Written and statically validated
  (`make tf-validate`, Checkov; an offline plan of 128 resources on an earlier tree); **never applied to an AWS
  account**. Its roughly $107 per month figure (UI not published) is an unchecked estimate.
- **Not yet run:** `release.yml` and `deploy-aws.yml` have never run, so no release, SBOM or
  attestation exists, and there are no production traffic or SLO measurements.

## Reference retrieval

The agent retrieves from `references/corpus.json`: 58 passages, one chunk each. Four are short
summaries that link to a dataset paper and publisher guides; 54 are original technical notes
written for this project (bearing defect frequencies, envelope analysis, kurtosis and crest
factor, ISO 10816/20816 severity zones, lubrication faults, damage mechanisms, measurement
practice, inspection and maintenance procedure). The notes state their provenance in the file and
are not copied from, and do not cite, a specific standard or vendor document; the ISO zone values
are a paraphrase for orientation. See [references/README.md](references/README.md).

How a query is ranked in `PostgresRetriever`:

1. Full-text: `ts_rank_cd` over a generated `tsvector`, with the query's terms OR-ed (the default
   `websearch_to_tsquery` ANDs every term, which rarely matches a natural-language question).
2. Vector: cosine distance over a 384-dimension pgvector column.
3. The two top-50 rankings are fused with Reciprocal Rank Fusion, `score = sum 1 / (60 + rank)`,
   so the two incomparable score scales are never added. `score` on a returned passage is that
   fused value, not a probability.

Each stored vector records which embedder made it (`embedder` column, migration 004); a query is
only compared with vectors from the same backend. Choose the backend with `FABGUARD_EMBEDDER`:

| Value | What it is | Use |
|---|---|---|
| `hash` (default) | Signed hashing of tokens into 384 buckets. It only sees shared tokens, not meaning. | Tests, CI, offline |
| `bge` | `BAAI/bge-small-en-v1.5` (384 dimensions) run locally through fastembed. Downloads the model on first use. | Real semantic search |

```bash
uv sync --extra bge
FABGUARD_EMBEDDER=bge uv run fabguard-index-references    # re-run after changing the backend
FABGUARD_EMBEDDER=bge uv run fabguard-worker
```

CI and the Docker image use `hash`; the image does not include the `bge` extra.

### Retrieval evaluation

43 queries written by reading the corpus, each labelled with the passage ids that answer it
([evals/retrieval/queries.json](evals/retrieval/queries.json)). 13 are `terminology` queries that
use the corpus's own terms and 30 are `descriptive` ones phrased as a symptom or a question. Each
configuration runs the real SQL against PostgreSQL 16 with pgvector. Recall@5 is the share of a
query's relevant passages found in the top 5 (macro-averaged); MRR is the mean reciprocal rank of
the first relevant passage within the top 20; Hit@1 is the share of queries whose first result is
relevant. Raw per-query rankings are in
[evals/retrieval/results.json](evals/retrieval/results.json).

| Configuration | Recall@5 | MRR | Hit@1 |
|---|---:|---:|---:|
| Full-text, all terms required (`websearch_to_tsquery`) | 0.279 | 0.291 | 0.279 |
| Full-text, any term (the ranking used inside hybrid) | 0.907 | 0.843 | 0.767 |
| `hash` vectors only | 0.651 | 0.627 | 0.535 |
| `hash`, full-text + vector with raw scores added (the previous hybrid, rebuilt for this run) | 0.651 | 0.643 | 0.558 |
| `hash`, full-text + vector with RRF | 0.849 | 0.782 | 0.674 |
| `bge` vectors only | 0.930 | 0.857 | 0.767 |
| `bge`, full-text + vector with raw scores added | 0.930 | 0.845 | 0.744 |
| **`bge`, full-text + vector with RRF (default hybrid with `bge`)** | **0.942** | **0.920** | **0.884** |

Read these with care. The queries and the passages have the same author, so vocabulary overlaps
more than it would for a real user, which is why any-term full-text already scores 0.907. With 43
queries, one relevant passage found or missed moves Recall@5 by about 0.01 to 0.02, so the 0.930 versus 0.942
Recall@5 gap between `bge` vectors and `bge` RRF is not meaningful; the MRR and Hit@1 gaps
(0.857 to 0.920, 0.767 to 0.884) are larger but still come from a small set. What the run does
support: hashed vectors are clearly weaker than `bge` vectors, RRF closes much of that gap for
`hash` (0.651 to 0.849, mostly because the full-text ranking supplies what hashed vectors miss)
where adding raw scores did not move Recall@5, and strict AND full-text
fails on natural-language questions. In the best configuration `q29` (regreasing interval at
high temperature) finds nothing, and `q16`, `q18` and `q28` each find one of their two relevant
passages.

Reproduce (needs Docker for a pgvector database and a network connection to fetch the model):

```bash
docker run -d --name fg-eval -e POSTGRES_USER=fabguard -e POSTGRES_PASSWORD=fabguard \
  -e POSTGRES_DB=fabguard_eval -p 5432:5432 pgvector/pgvector:pg16
uv sync --extra bge
uv run fabguard-eval-retrieval \
  --database-url postgresql+psycopg://fabguard:fabguard@127.0.0.1:5432/fabguard_eval
```

The command applies the migrations to that database, reindexes it with each embedder in turn and
overwrites `evals/retrieval/results.json` and `results.md`; use a scratch database.

## Limits

These are short, selected laboratory recordings with accelerated degradation, only 20 independent
bearings, and load/manufacturer/fault-family confounding. Cross-validation does not create machine
diversity. On two other public rigs the method transferred poorly (see Other rigs); it is not
validated on industrial equipment. Snapshot replay does not establish remaining
useful life, continuous deterioration, root cause, or field false alarms per hour. Live monitoring
fits each machine on its own unchecked baseline and has no validation on real equipment. No
commissioning rule tested here gives few false alarms in general: the 72-hour rule chosen on IMS
worked on one of three independent Ferrara trials. (XJTU-SY could not test it: its runs last 42
minutes to 42 hours.)
The application can draft an inspection ticket; only an authenticated human can approve it. The
checks that reject unsafe actions in model output are phrase lists and can be bypassed by a phrasing
they do not list; human approval is the control that holds. The Streamlit UI has no login and must
not be exposed on a shared network.

Code is MIT licensed. UORED-VAFCLS v5 is CC BY 4.0 and is downloaded from its publisher rather
than redistributed here.
