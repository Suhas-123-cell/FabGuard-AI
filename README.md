# FabGuard AI

[![CI](https://github.com/Suhas-123-cell/FabGuard-AI/actions/workflows/ci.yml/badge.svg)](https://github.com/Suhas-123-cell/FabGuard-AI/actions/workflows/ci.yml)
[![CodeQL](https://github.com/Suhas-123-cell/FabGuard-AI/actions/workflows/codeql.yml/badge.svg)](https://github.com/Suhas-123-cell/FabGuard-AI/actions/workflows/codeql.yml)
[![Kubernetes](https://github.com/Suhas-123-cell/FabGuard-AI/actions/workflows/k8s.yml/badge.svg)](https://github.com/Suhas-123-cell/FabGuard-AI/actions/workflows/k8s.yml)
[![Terraform](https://github.com/Suhas-123-cell/FabGuard-AI/actions/workflows/terraform.yml/badge.svg)](https://github.com/Suhas-123-cell/FabGuard-AI/actions/workflows/terraform.yml)

**What:** bearing-fault monitoring from vibration and audio. A small local detector flags abnormal one-second windows, and a bounded LangGraph agent (at most two retrievals and two LLM calls) drafts a cited inspection report that only a reviewer-token holder can approve (one shared reviewer identity; see [Limits](#limits)).<br>
**For:** people prototyping predictive maintenance on recorded or live sensor data who need the LLM step to fail closed; everything runs locally, and container, Kubernetes and AWS deployment code is included ([Operations](#operations)).<br>
**Headline:** 0.955 ± 0.079 balanced accuracy for the fusion Isolation Forest across 15 held-out bearings (leave-one-bearing-out on UORED-VAFCLS v5); the same method transferred poorly to three other public data sets: it missed most damage on Paderborn, and on the NASA/IMS and Ferrara run-to-failure data every failing bearing ended in alarm but false alarms were frequent ([Other rigs](docs/OTHER_RIGS.md)).

![FabGuard alarm to approved ticket](docs/demo.gif)

The recording is of the Streamlit UI on a laptop with the UORED dataset, the trained model and
`FABGUARD_UI_ALLOW_APPROVE=true`, made with [docs/record_demo.py](docs/record_demo.py). A fresh clone
has none of those, so the Quickstart below cannot reproduce it; "Run the system" can show the same
alarm-to-ticket path without the dataset.

FabGuard replays recorded bearing vibration and audio, scores one-second windows with a small
local detector, and produces a cited inspection report behind human ticket approval. It can also
monitor a live stream from any sensor or microphone a capture tool can read, against that
machine's own baseline. It controls no equipment. Container, Kubernetes and AWS (Terraform)
deployment code exists; the AWS code has been validated statically and has never been applied to an
AWS account ([Operations](#operations)).

## Quickstart

Needs Python 3.12 and [uv](https://docs.astral.sh/uv/). No dataset download, database or API key.

```bash
git clone https://github.com/Suhas-123-cell/FabGuard-AI.git && cd FabGuard-AI
uv sync --extra dev --python 3.12
uv run pytest -q
uv run fabguard-evaluate --provider offline --output-dir runs/investigation-eval
```

`make help` lists the daily commands; `make lint`, `make test-pg`, `make audit` and `make scan` run
what CI runs (`make lint` includes mypy on the runtime modules). On a source archive without `.git`
only its pin check (`make lint-pins`) works; the rest of `make lint` needs a git checkout. The test suite skips the tests that need PostgreSQL or the downloaded data (`make test-pg`
starts a throwaway pgvector container and runs them). The last command runs the
10 frozen workflow cases through the LangGraph investigation with a scripted model and writes
`runs/investigation-eval/metrics.csv`. Add `FABGUARD_TRACE_NODES=true` in front of it to log each
node's latency (and emit OpenTelemetry spans if `opentelemetry-api` is installed).

### Run the system

Needs Docker, `curl` and `jq`. Starts PostgreSQL, the API, the worker and the UI with the offline
provider, with no key and no dataset:

```bash
make up          # UI http://127.0.0.1:8501, API http://127.0.0.1:8000; `make down` stops it
```

Then follow [See alarm to ticket without the dataset](#see-alarm-to-ticket-without-the-dataset): a
synthetic alarm goes through the worker to a report, and a reviewer token approves it.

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
  evaluation ([Reference retrieval](docs/RETRIEVAL.md)). With the default offline `hash` embedder
  the fused ranking scores below full-text alone on that evaluation, so `FABGUARD_RETRIEVAL_MODE=auto`
  (the default) uses full-text with `hash` and the fused ranking with `bge`.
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
or a contact microphone), not a room microphone. Submission runs in the background so an API
outage does not pause the stream: the alarm line says `"submission": "queued"` and the outcome
follows as its own `submission` line.

## Reproduce

Python 3.12 is the tested runtime: the test suite, CI and the container image use it. The recorded
training run behind the headline number used Python 3.13 on Colab
([TRAINING_RUN.md](reports/model-evaluation/TRAINING_RUN.md)); `pyproject.toml` allows both, and
the run was not repeated on 3.12. Raw data, run directories, WAV listening copies, and trained
models are intentionally ignored by Git.

Set up as in the Quickstart (`uv sync --extra dev --python 3.12`), then:

```bash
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

# Other rigs: about 5.5 GB and 1.1 GB of downloads, processed into data/.
uv run fabguard-paderborn
# IMS: the archive is checked against a pinned SHA-256 before it is unpacked. On 2026-12-17 its
# URL answered 403; a copy put at data/ims/bearings.zip is checked the same way.
uv run fabguard-ims
# Ferrara: put E1.7z-E3.7z from Mendeley Data htk59pp5wx in data/ferrara/archives (needs bsdtar or 7z)
uv run fabguard-ferrara
```

The investigation worker defaults to Groq when run directly: set `FABGUARD_LLM_API_KEY` in `.env`
and keep `FABGUARD_LLM_MODEL=openai/gpt-oss-20b`. The Compose stack defaults to the offline provider
instead, so it starts without a key. Run `fabguard-evaluate --provider groq` only when intentionally
spending provider quota. The `offline` provider is for deterministic tests and local recovery
checks and is never presented as a trained language model. A provider outage is retried by the
worker, not turned into a report.

`make up` needs no configuration: the database password and the three role tokens default to public
placeholder values for a laptop only, and the API refuses to start with them unless
`FABGUARD_ALLOW_INSECURE_DEFAULTS=true`, which Compose sets and a real deployment must never set.
The UI has no login; by default it shows no Approve button and does not hold the reviewer token,
and a reviewer approves through the API as below (`make up-ui-approve` adds the button for a local
demo). How Compose is built (the services, the three database roles, ports, the Linux uid
setting, the model needed only by the Replay page, the opt-in `compose.ui-approve.yaml`) is in
[docs/DEVOPS.md](docs/DEVOPS.md#docker-compose). To feed the stack from a live stream:

```bash
ffmpeg ... -f s16le - | docker compose run --rm -T monitor - --rate 48000 --modality vibration --submit
```

Or run each process directly:

```bash
cp .env.example .env                    # set three distinct role tokens: openssl rand -hex 24
export FABGUARD_LLM_PROVIDER=offline    # run directly, the provider defaults to Groq and needs a key
docker compose -f compose.yaml -f compose.db-port.yaml up -d postgres   # publishes 127.0.0.1:5432
uv run fabguard-init                    # migrations/*.sql plus the reference index; reads .env

uv run fabguard-api                     # terminal 1; listens on 127.0.0.1:8000 (the port is fixed)
uv run fabguard-worker                  # terminal 2; add --adaptive only after an ablation passes
uv run streamlit run app.py             # terminal 3
```

Without `FABGUARD_LLM_PROVIDER=offline` and without a key, `fabguard-worker` stops at start with one
line (`configuration error: FABGUARD_LLM_API_KEY is required ...`) and exit code 2. `FABGUARD_LLM_BASE_URL` must be
`https://`, or `http://` only for localhost, because the bearer key goes to that URL.

`fabguard-replay <opaque-recording-id>` creates an on-disk evidence artifact. Add `--submit` after
setting `FABGUARD_API_URL` and the producer token in the environment to ingest it idempotently.
Database credentials and bearer tokens are never accepted on the command line. The UI reads
incidents through the API and approves only when `FABGUARD_UI_ALLOW_APPROVE=true` and it has been
given the reviewer token (under Compose, only with `compose.ui-approve.yaml`); rerenders do not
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

# 1. Producer: ingest the alarm. Every write needs an Idempotency-Key of 8 to 200 characters (193 for an approval); an event key may not start with `investigation:` nor an investigation key with `event:`, which the server uses for keys it derives.
curl -sS -X POST $API/v1/events \
  -H "Authorization: Bearer insecure-local-producer-token" \
  -H "Idempotency-Key: demo-event-0001" -H "Content-Type: application/json" \
  -d @/tmp/event.json | tee /tmp/created.json
ID=$(jq -r .incident.id /tmp/created.json)

# 2. Reviewer (or analyst): wait for the worker, then read the report. Poll until reports is not empty.
curl -sS $API/v1/incidents/$ID -H "Authorization: Bearer insecure-local-reviewer-token" \
  | jq '.reports[] | {revision, status}'
# Without an ID, list what is waiting (newest first; state review with ticket_count 0 is not yet approved):
curl -sS "$API/v1/incidents?state=review&limit=20" -H "Authorization: Bearer insecure-local-reviewer-token" \
  | jq '.incidents[] | {id, state, ticket_count}'

# 3. Reviewer: approve that report revision. Repeating the call with the same key returns the same ticket.
curl -sS -X POST $API/v1/incidents/$ID/approve \
  -H "Authorization: Bearer insecure-local-reviewer-token" \
  -H "Idempotency-Key: demo-approve-0001" -H "Content-Type: application/json" \
  -d '{"report_revision": 1, "action": "create_internal_ticket"}'
```

In the UI's Incident view, press "List incidents" and pick one (or paste `$ID`) to read the same report. A stale `report_revision` is a 409, a producer
or analyst token on `/approve` is a 403, and an `Idempotency-Key` that is missing or malformed is a
400 or 422. `make smoke` runs the same sequence (and more) against a throwaway project; it deletes
that project afterwards.

If the worker gives up on an investigation, the incident's state becomes `failed` and
`investigations[].failure_reason` in `GET /v1/incidents/$ID` says why in one line; the UI's Incident
view shows the same line.

## Operations

[docs/DEVOPS.md](docs/DEVOPS.md) is the operations reference: architecture, the CI and release
workflows, Compose, Kubernetes, AWS, observability, the security controls and a runbook per alert.
[docs/RUNTIME.md](docs/RUNTIME.md) is the behaviour reference: retries and dead-lettering, shutdown,
what each request error means, migrations, logs and metrics.
Every layer there is marked **run**, **validated** (static checks only) or **unrun**, and its
[Last verified](docs/DEVOPS.md#last-verified) table names the commands, the commit and the GitHub
runs behind each claim. In short:

- One Dockerfile with two digest-pinned targets (uid 10001, read-only root): `slim` for the API, the
  worker and `fabguard-init`, and `runtime` (everything) for the UI and the monitor. Compose, the
  Kubernetes manifests and the ECS task definitions all use that split. `make up`,
  `make up-observability` (Prometheus, Alertmanager to a local webhook, Grafana) and `make smoke`
  (a throwaway Compose project; synthetic evidence, so it does not test the detector) were run.
- CI (`ci.yml`: lint and type check, secret scan, tests with PostgreSQL, observability rules, audit,
  both amd64 images, Trivy, and a smoke test that also stops the database and follows the alert),
  `codeql.yml`, `k8s.yml` and `terraform.yml` ran green on GitHub; the commit and run ids are in
  [Last verified](docs/DEVOPS.md#last-verified).
- `release.yml` was rehearsed and then run for the pre-release
  [`v0.1.0-rc.1`](https://github.com/Suhas-123-cell/FabGuard-AI/releases/tag/v0.1.0-rc.1): both
  images for amd64 and arm64 on GHCR, each scanned, run and smoke-tested before it was tagged,
  with an SBOM and a build-provenance attestation that `gh attestation verify` accepts. No final
  version has been cut. `deploy-aws.yml` has never run.
- Kubernetes: the local overlay runs on kind in CI on every push that touches the manifests, the
  source, the image or the alert rules, including a database outage the worker must ride out and a stuck rollout that must not raise a false alert; the production
  overlay only renders and validates.
  AWS: Terraform for ECS on Fargate, RDS, EFS and an ALB is written, statically validated and
  planned offline (mock credentials and a local stand-in for STS, so no request reached AWS);
  **it has never been applied to an AWS account**
  ([deploy/terraform/README.md](deploy/terraform/README.md)).
- The image still carries Debian findings that have no fix yet, nothing pages a person, and there
  are no production traffic or SLO measurements. See DEVOPS.md, "Not here".

## Limits

These are short, selected laboratory recordings with accelerated degradation, only 20 independent
bearings, and load/manufacturer/fault-family confounding. Cross-validation does not create machine
diversity. On three other public data sets the method transferred poorly: missed damage on Paderborn, false alarms on NASA/IMS and Ferrara (see [Other rigs](docs/OTHER_RIGS.md)). It is not
validated on industrial equipment. Snapshot replay does not establish remaining
useful life, continuous deterioration, root cause, or field false alarms per hour. Live monitoring
fits each machine on its own unchecked baseline and has no validation on real equipment. No
commissioning rule tested here gives few false alarms in general: the 72-hour rule chosen on IMS
worked on one of three independent Ferrara trials. (XJTU-SY could not test it: its runs last 42
minutes to 42 hours.)
The application can draft an inspection ticket; only a caller holding the reviewer token can approve
it. That token maps to one configured identity (`FABGUARD_REVIEWER_SUBJECT`, default `local-reviewer`),
so the audit trail records that the reviewer role approved, not which person: everyone who shares the
token is the same reviewer. Telling people apart needs a per-user credential layer (OIDC or one key
per reviewer) in front of the API, which is not built. An incident's `state` stays `review`
after an approval: the tickets, not the state, record the outcome, so "awaiting approval" means
state `review` with no ticket (`ticket_count` 0 in `GET /v1/incidents`). The
checks that reject unsafe actions in model output are phrase lists and can be bypassed by a phrasing
they do not list; human approval is the control that holds. The Streamlit UI has no login and must
not be exposed on a shared network. The API has no per-caller rate limit and no lockout after
failed authentication, so a bearer token can be guessed at whatever rate the network allows; the
only defence is a long random token (the API refuses a token under 16 characters or with fewer than
8 distinct ones), and a proxy or load balancer in front has to add any throttling.

The detector is a pickle: `model.joblib` is loaded with `joblib.load`, which runs code, so only load a
model you trained. The `.sha256` file beside it catches a corrupted or half-copied file, but it sits
in the same directory as the model, so anyone who can write that directory can replace both. It is
not a trust anchor ([docs/DEVOPS.md](docs/DEVOPS.md#model-file-trust-boundary) says where that matters in
each deployment). To report a vulnerability see [docs/SECURITY.md](docs/SECURITY.md).

Code is MIT licensed. UORED-VAFCLS v5 is CC BY 4.0 and is downloaded from its publisher rather
than redistributed here.
