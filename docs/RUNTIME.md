# FabGuard AI runtime behaviour

What the API, the worker and `fabguard-init` do under load, failure and shutdown. This is the
reference an operator reads when something misbehaves. [DEVOPS.md](DEVOPS.md) says how each
operations layer was built and what it was checked against; it links here for behaviour.

Everything on this page is implemented in `src/fabguard/` (`api.py`, `worker.py`, `storage.py`,
`graph.py`, `resilience.py`, `observability.py`, `initialize.py`, `monitor.py`) and covered by the
test suite. Where something was only reasoned about and not run, the text says so.

## Retries and dead-lettering

A delivery is one investigation waiting for a worker. What happens when an attempt fails depends on
whose fault the failure is.

| Failure | Spends an attempt | Wait before the retry | Ends as |
|---|---|---|---|
| Provider outage, lost database connection, exhausted connection pool | no | 15 s | dead after 50 releases of the same delivery (about 12 minutes) |
| Provider rejects the credentials, the model, the request or the setup (any HTTP 3xx or 4xx except 408, 409, 413 and 429) | no | 5 minutes | dead after 50 releases (about 4 hours) |
| Database refuses the worker's role, or lacks a table or column | no | 5 minutes | dead after 50 releases (about 4 hours) |
| Anything else that raises (a mismatched artifact, a bug) | yes | 5 s, doubling per attempt, capped at 60 s | dead after 3 attempts |
| Lease expired (worker killed, for example by the OOM killer) | yes | none | dead when claimed a fourth time |
| Incident locked by another worker | no | 5 s | retried |
| Invalid model output, HTTP 413, no applicable passage, investigation deadline | not a failure | none | an insufficient-evidence report |

Rules that hold across the table:

- **HTTP 400 and 422 from the provider are treated as an operator fault, like 401, 403 and 404.**
  The usual cause is a model that does not support JSON-schema structured output or a request
  parameter it no longer accepts, and that fails on every call. The delivery is released with the
  same 5-minute delay and counts toward the dead-letter cap; the error names the HTTP code and says
  to check that `FABGUARD_LLM_MODEL` supports JSON-schema structured output and accepts the request
  parameters. A 400 that belongs to one request only (for example a prompt longer than the model's
  context window) is treated the same way, because the response does not tell the two apart: that
  delivery is retried 50 times and ends dead, with a reason that names the HTTP code, and it is not
  saved as an insufficient-evidence report.
- **Other provider answers follow the same rule**, because they would answer every incident
  alike: a redirect (never followed, so check `FABGUARD_LLM_BASE_URL`), 402 (billing or quota),
  405, 410, 415, 451 and the rest. 408, 409 and 429 are retried as an outage. 413 is the exception
  that belongs to one incident: its request was too large, so it gets an insufficient-evidence
  report.
- **The API key is trimmed of surrounding whitespace.** One that still cannot go in an HTTP header
  (a line break inside it, a curly quote) stops the worker or `fabguard-evaluate` at start with one
  line and exit code 2.
- **A retry resumes from the LangGraph checkpoint.** Nodes that finished are not run again.
- **Dead-lettering fails the revision and the incident in the same transaction.** The incident then
  accepts a new investigation request. The delivery's `last_error` records why, for example "gave
  up after 50 infrastructure errors ...".
- **The reason reaches the reader.** `GET /v1/incidents/{id}` returns `failure_reason` on each
  failed item of `investigations[]`: the first line of that `last_error`, cut to 300 characters.
  The UI shows it for the latest revision. Later lines are never returned, because a database
  driver puts the statement and its parameters there.
- **A saved report is never lost to a later failure.** If the report was saved and the worker then
  died, or the database dropped, before the delivery was marked done, closing the delivery finds
  the report and marks the delivery completed. The incident keeps its report.
- **A late worker cannot revive a dead revision.** A worker that finishes after its revision was
  dead-lettered is refused when it tries to save, and the revision stays failed. The failed
  revision still counts as the latest, so the report of the revision before it can no longer be
  approved (`stale_revision`); a new revision has to be requested, at the cost of another run.
- **The lease is renewed at every graph-node boundary**, so it has to outlast one node, not the run.
- **A database error while recording an outcome** counts as an infrastructure error: the lease
  expires and the delivery is reclaimed.
- **An outage does not end the worker.** While its polls fail on infrastructure (database or
  provider unreachable) the worker stays in its process and retries, with a pause that doubles up
  to 10 s, so it claims work again within about 12 s of the database coming back. Only after five
  minutes of nothing but infrastructure errors does it exit 1, so that its supervisor starts a
  fresh process.
- **The worker counts a dead delivery as `dead`**, which `FabGuardInvestigationsFailing` watches.

The delays (5 s doubling to 60 s, 5 s contended, 15 s infrastructure, 300 s configuration) and the
cap of 50 releases are constants in `worker.py`. They have not been tuned against real outages.

The API accepts an event without reading its evidence artifact: to the API an artifact is opaque
bytes with a checksum. An event whose artifact does not match its envelope (model version, evidence
version, prediction values) is therefore accepted with a 201 and fails in the worker after three
attempts. `failure_reason` is how the producer finds out.

**On Kubernetes** an exit is a container crash, and the kubelet restarts the container with its own
back-off (10 s, doubling to 5 minutes). An outage shorter than five minutes never gets that far.
After a longer one the worker can sit in `CrashLoopBackOff` for minutes after the database is back;
`kubectl -n fabguard delete pod -l app.kubernetes.io/component=worker` brings it back at once. The
pod reads Ready throughout, because `/livez` tracks the poll loop and a loop that retries is still
moving.

## Shutdown

| Signal | What the worker does |
|---|---|
| SIGTERM | Stops claiming work. Lets the investigation in flight run for `FABGUARD_WORKER_SHUTDOWN_GRACE_SECONDS` (20). After that it hands the delivery back at the next graph-node boundary, without spending an attempt, and exits 0. |
| SIGKILL | Nothing is lost: the lease expires and the delivery is reclaimed. That spends an attempt. |

- The stop request is checked before a node starts. After a node only ownership of the lease is
  checked, so a finished LLM call is saved to the checkpoint and is not made again on the retry.
- If the lease was lost while a node ran, that node's result is discarded and not checkpointed:
  another worker owns the revision by then.
- A graph node makes at most one LLM call, and a call that fails after SIGTERM is not retried. The
  worst case stop time is the grace period plus one `FABGUARD_LLM_TIMEOUT_SECONDS`: 20 + 25 = 45 s
  with the shipped settings.
- `FABGUARD_LLM_TIMEOUT_SECONDS` bounds the whole provider call, not each socket read. The call
  runs on a helper thread; at the deadline the caller gets a transient error and the call's
  sockets are shut down, which ends the helper. The tests run this against a local server that
  sends headers or a body one byte at a time. Name lookup and the TLS handshake are inside the
  same deadline for the caller, but a helper stuck in one of them ends only when that step does.
- The worker's stop timeout is 60 s in Compose, Kubernetes and ECS. Keep it above that sum if
  either setting is raised.
- The API and the UI hold no work that outlives a request and use shorter budgets.

## Requests

| Situation | Answer |
|---|---|
| Body over 64 KiB | 413, before anything reads it (by declared length, and by counting a streamed body) |
| No token, or the wrong role | 401 or 403, whatever the body holds: the body is parsed after authentication |
| A field fails validation | 422 that names the field and the reason and never echoes the value sent |
| NaN or Infinity in a prediction | 422 |
| A NUL character in a version, the evaluation scope or `reviewer_id` | 422 (PostgreSQL text cannot hold it) |
| `offset` above 1,000,000, or `limit` outside 1 to 100 | 422 |
| Malformed incident id | 404 on every incident route |
| Approving a report revision that does not exist | 404; 422 if the number is below 1 or above 2147483647 |
| Approving an older revision that has no ticket | 409 with code `stale_revision`. Older means below the newest revision requested, whatever that revision's state: while a re-investigation is pending, and after it has failed, the earlier report cannot be approved. Request a new revision and approve its report |
| Approving a revision that already has a ticket | 200 with that ticket and `created: false`, for any reviewer and any key, before and after a newer revision exists. No second ticket is made |
| A write without `Idempotency-Key` | 400 |
| A repeated `POST /v1/events` | 200 with `created: false` and the same incident shape as the first call |
| The evidence file is missing from this process's volume | 503 "artifact storage unavailable" |
| Database unreachable, connection lost, or the connection pool exhausted | 503 "runtime database unavailable" |
| Any other database error (a missing grant, table or column) | 500 "runtime database error" |

- **Listing.** `GET /v1/incidents?state=&limit=&offset=` (analyst and reviewer) lists incidents
  newest first, at most 100 a page, so a reviewer can find the ones waiting without knowing an id.
  Each row carries a `ticket_count`.
- **Incident state** is `pending`, `investigating`, `review` or `failed`, and stays `review` after
  an approval. The tickets, not the state, record that a report was approved: "awaiting approval"
  means state `review` with a `ticket_count` of 0.
- **Idempotency keys** share unique columns with keys the server derives from them
  (`event:<sha256>` for a first revision's request key, `investigation:<sha256>` for an
  investigation's delivery key). A caller may not use the prefix `event:` in an investigation
  request or `investigation:` in an event; either is a 422.
- **Database errors are logged**, both kinds, with the driver's error class, the first line of its
  message and the route template. Neither response body carries them. A 500 means retrying will
  not help and it should be treated as a defect or a misconfigured deployment.
- **A proxy in front should set its own body limit too.**
- The API serves no `/docs`, `/redoc` or `/openapi.json`.

## Settings

The settings that change how a process starts or ranks. Everything is read from the environment
(or `.env` when a process is run directly); [`.env.example`](../.env.example) lists the rest.
A value that does not parse, such as `FABGUARD_LOG_LEVEL=verbose` or a timeout that is not a
whole number, stops each command that reads these settings at start, as a missing database URL
does: one line, `configuration error: invalid value in the environment or .env:
FABGUARD_LOG_LEVEL: ...`, naming the variable and what it accepts but not the value, and exit
code 2.

A database URL (`FABGUARD_DATABASE_URL`, `FABGUARD_CHECKPOINT_DATABASE_URL`) must start with
`postgresql://` or `postgresql+psycopg://` (not `postgres://`), name a host, and have a numeric port
if it has one. Percent-encode spaces, `@`, `%` and `/` in a password. A URL that fails these rules is
reported the same way, and no part of it is printed.

| Setting | Default | Meaning |
|---|---|---|
| `FABGUARD_DATABASE_URL` | none | The runtime database, as the process's own PostgreSQL role. There is no default: a built-in URL would connect as the owner with a published password and bypass the api, worker and ui roles. The API, the worker, `fabguard-init`, `fabguard-index-references`, `fabguard-eval-retrieval` and `--submit` of `fabguard-replay` and `fabguard-monitor` need it and, without it, stop at start with `configuration error: FABGUARD_DATABASE_URL is not set` and exit code 2 (the API, started by uvicorn directly, fails with the same message in its traceback). Training, evaluation and the dataset commands do not need it |
| `FABGUARD_CHECKPOINT_DATABASE_URL` | `FABGUARD_DATABASE_URL` | LangGraph checkpoints (worker, `fabguard-init`, `fabguard-evaluate --durable`) |
| `FABGUARD_PRODUCER_TOKEN`, `FABGUARD_ANALYST_TOKEN`, `FABGUARD_REVIEWER_TOKEN` | none | One bearer token per role, all three required by the API. Each must be at least 16 characters, use at least 8 distinct characters and differ from the others; the start-up error names each role that is missing, too short or too uniform (never the token). Generate one with `openssl rand -hex 24`. The published placeholders (`insecure-local-*`, `example-*`) are refused unless `FABGUARD_ALLOW_INSECURE_DEFAULTS=true` |
| `FABGUARD_EMBEDDER` | `hash` | `hash` or `bge`; must match the embedder `fabguard-init` indexed with |
| `FABGUARD_RETRIEVAL_MODE` | `auto` | `auto` resolves to `fts` (full-text, any term) with `hash` and `hybrid` with `bge`; `hybrid`, `fts`, `fts_and` and `vector` select that mode whatever the embedder. The worker logs the resolved mode at start. Measurements: [RETRIEVAL.md](RETRIEVAL.md) |

## Upgrading the graph or prompt version

`FABGUARD_GRAPH_VERSION` and `FABGUARD_PROMPT_VERSION` are recorded on each investigation
revision, and a worker runs only revisions that carry its own. A new revision gets the versions the
API is configured with, so an incident opened before an upgrade can be investigated again. It keeps
the incident's model and evidence. The incident's own `graph_version` and `prompt_version` stay
those of its first revision.

- Give the API and the worker the same values. A revision stamped with a value the worker does not
  have fails after three attempts, and `failure_reason` says which version is missing.
- A revision still queued at the moment of the upgrade fails that way too. Request a new one.

## Schema and migrations

`fabguard-init` applies `migrations/*.sql` and indexes the reference corpus. Run it once, before the
API and worker of a new image start: the current image needs migration 006.

| Property | How |
|---|---|
| Safe to run concurrently | A session advisory lock: concurrent runs go one after another |
| Each script runs once | Its filename and sha256 go into `schema_migrations`; a script recorded with the same hash is skipped |
| An applied script cannot be edited | If a recorded file has changed, init stops with `MigrationDrift` before running anything |
| It does not queue behind a long reader | A script waits at most 5 s for a table lock and is retried up to 6 times, then init fails with a lock error |
| The worker creates nothing | It runs no DDL at start, so a worker pointed at an uninitialised database fails instead of creating tables |

- A script is skipped on later runs even if it would be a no-op, because `ADD COLUMN IF NOT EXISTS`
  still takes an exclusive table lock.
- Put a schema change in a new numbered file.
- A database created before the ledger existed has no rows in it, so its scripts all run once more
  (they are idempotent SQL) and are recorded. That path follows from the design and was not tried
  on an old database.
- Migrations are forward-only. Nothing reverses one.

## Logs

- `FABGUARD_LOG_FORMAT=json` writes one JSON object per line to stdout, with `request_id` on
  request logs.
- `X-Request-ID` is honoured if it matches `^[A-Za-z0-9._-]{1,128}$`, otherwise generated, and
  echoed on the response.
- Every request produces one `fabguard.access` line: `method`, `route`, `status`, `duration_ms`,
  `client`. Authenticated requests also carry the caller's `subject` and `role`, never the token,
  so a reviewer's approval or a burst of 401s can be attributed.
- `client` is the peer address. Behind a proxy uvicorn substitutes `X-Forwarded-For` only for peers
  listed in `FORWARDED_ALLOW_IPS` (default 127.0.0.1), so set it to the load balancer's address
  range or every line shows the load balancer. The ECS API task definition sets it to the public
  subnet CIDRs; the Compose file and the Kubernetes manifests do not set it.
- Bearer tokens, URL passwords and the configured token and key values are redacted from every
  formatted line.
- uvicorn's own start-up lines come out before the app factory runs and stay in uvicorn's text
  format.

## Metrics

| Metric | Notes |
|---|---|
| `fabguard_http_requests_total{method,route,status}` | `route` is the template, never the raw path; a request that matches no route is labelled `unmatched` |
| `fabguard_http_request_duration_seconds` | |
| `fabguard_events_ingested_total{result}` | |
| `fabguard_approvals_total{result}` | |
| `fabguard_investigations_total{outcome}` | |
| `fabguard_investigation_duration_seconds` | |
| `fabguard_deliveries_pending` | The same database-wide number on the API and the worker: aggregate it with `max()`. Left out when the database does not answer within 2 seconds |
| `fabguard_worker_last_poll_timestamp_seconds` | |

## Artifacts

The API and the worker read the evidence file the UI's replay wrote, so every service that reads
artifacts must mount the same volume as the producer. A missing file gives the API a 503, not an
integrity error.

## The monitor's submissions

`fabguard-monitor --submit` posts alarms from one background thread with a queue of 8, so an API
outage does not pause the stream it is reading. The alarm line says the submission is queued and
the outcome follows as a separate `submission` line. Every queued alarm gets one: an outage is
tried up to four times in all, and any other failure, such as an artifact outside
`FABGUARD_ARTIFACT_ROOT`, is reported at once as an error. With the queue full, further alarms are
reported as not submitted and their evidence stays on disk. If the monitor is stopped (Ctrl-C or
SIGTERM) before an alarm's outcome arrives, it logs a warning on stderr naming that alarm's artifact, to be
submitted by hand.

## Limits

- **No rate limit on authentication.** The API has no per-caller rate limit and no lockout after
  failed authentication: a wrong token costs the attacker one request and the server one constant-time
  comparison per role, and nothing slows a guesser down. The defence is a long random token (see the
  settings above); throttling has to come from a proxy or load balancer in front. A burst of 401
  and 403 answers is visible in the API's request metrics.

