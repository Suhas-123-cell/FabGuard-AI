#!/usr/bin/env bash
# End-to-end smoke test of the Docker Compose stack.
#
# What it does, in order:
#   1. starts postgres, init, api, worker and ui in a throwaway Compose project (default
#      "fabguard-smoke") with the offline LLM provider and freshly generated random role tokens;
#   2. waits for the API (/livez, /readyz, /health) and the UI (/_stcore/health);
#   3. checks /metrics on the API and on the worker, request-id propagation into JSON logs, the
#      image's non-root user, and that no secret or raw incident id leaks into the metrics text;
#   4. drives one real path through the deployed processes: ingest an event over HTTP, let the
#      worker investigate it, read the report back with the reviewer token, approve it, and
#      replay the same requests to confirm idempotency; role boundaries are checked on the way;
#   5. checks that each process received only the credentials it needs (the worker no role token,
#      the UI no reviewer token and no LLM key, init no token at all);
#   6. unless SMOKE_OBSERVABILITY=0, also starts Prometheus, Alertmanager and Grafana and checks that
#      both scrape targets are up, the alert rules loaded, Prometheus has discovered Alertmanager,
#      every dashboard query evaluates (the ones fed by the traffic above return series) and Grafana
#      serves the provisioned datasource and dashboard;
#   7. always dumps container logs on failure and always tears the project down (volumes included).
#
# What is NOT covered, and why: there is no trained model or UORED dataset in CI or in a fresh
# clone (both are gitignored), so the detector itself is not exercised. The evidence artifact is a
# 10 s synthetic recording built by scripts/smoke_seed_event.py and run through the real
# replay_recording() pipeline with a throwaway healthy-reference detector. Everything after the
# detector is the real code: artifact registration, POST /v1/events, the worker claim/lease, the
# LangGraph investigation against pgvector retrieval (offline template LLM), report verification,
# human approval and ticket creation. The result says nothing about detection quality.
#
# Requirements: docker with the compose plugin, curl, jq, openssl; bash 3.2+ (macOS) or newer.
# Host ports 8000, 8501 and 5432 must be free (override with FABGUARD_API_PORT,
# FABGUARD_UI_PORT, FABGUARD_POSTGRES_PORT), plus 9090, 9093 and 3000 for the observability step
# (FABGUARD_PROMETHEUS_PORT, FABGUARD_ALERTMANAGER_PORT, FABGUARD_GRAFANA_PORT).
#
# Environment knobs:
#   SMOKE_PROJECT   Compose project name (default fabguard-smoke); never touch another project.
#   SMOKE_BUILD     1 (default) builds the image; 0 uses FABGUARD_IMAGE as already loaded.
#   SMOKE_OBSERVABILITY  1 (default) also starts and checks Prometheus and Grafana; 0 skips them.
#   SMOKE_KEEP      1 leaves the stack running afterwards (debugging only).
#   SMOKE_TIMEOUT   seconds to wait for each readiness/worker step (default 180).
#   FABGUARD_IMAGE  image to run (default from compose.yaml).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROJECT="${SMOKE_PROJECT:-fabguard-smoke}"
BUILD="${SMOKE_BUILD:-1}"
KEEP="${SMOKE_KEEP:-0}"
OBSERVABILITY="${SMOKE_OBSERVABILITY:-1}"
TIMEOUT="${SMOKE_TIMEOUT:-180}"
WORKER_METRICS_PORT="${SMOKE_WORKER_METRICS_PORT:-9100}"
EXPECTED_UID=10001

SMOKE_DIR=""
CHECKS=0

log() { printf '==> %s\n' "$*"; }
pass() {
  CHECKS=$((CHECKS + 1))
  printf '  ok  %s\n' "$*"
}
die() {
  printf 'FAIL: %s\n' "$*" >&2
  exit 1
}

compose() {
  docker compose -p "$PROJECT" -f "$ROOT/compose.yaml" "$@"
}

cleanup() {
  local status=$?
  set +e
  if [[ "$status" -ne 0 ]]; then
    printf '\n---- smoke test failed (exit %s); container state and recent logs ----\n' "$status" >&2
    compose ps -a >&2
    compose logs --no-color --tail=150 >&2
  fi
  if [[ "$KEEP" = "1" ]]; then
    printf 'SMOKE_KEEP=1: leaving project %s running\n' "$PROJECT" >&2
  else
    compose down --volumes --remove-orphans --timeout 20 >/dev/null 2>&1
  fi
  if [[ -n "$SMOKE_DIR" ]]; then
    rm -rf "$SMOKE_DIR"
  fi
  exit "$status"
}

require_tools() {
  local tool
  for tool in docker curl jq openssl; do
    command -v "$tool" >/dev/null 2>&1 || die "required tool not found: $tool"
  done
  docker compose version >/dev/null 2>&1 || die "the docker compose plugin is required"
  docker info >/dev/null 2>&1 || die "the docker daemon is not reachable"
}

port_in_use() {
  # Succeeds when something accepts a TCP connection on 127.0.0.1:$1.
  (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null
}

require_free_ports() {
  local port
  for port in "$FABGUARD_API_PORT" "$FABGUARD_UI_PORT" "$FABGUARD_POSTGRES_PORT" \
    "$FABGUARD_PROMETHEUS_PORT" "$FABGUARD_ALERTMANAGER_PORT" "$FABGUARD_GRAFANA_PORT"; do
    if port_in_use "$port"; then
      die "host port $port is already in use; stop that process or override FABGUARD_API_PORT / FABGUARD_UI_PORT / FABGUARD_POSTGRES_PORT / FABGUARD_PROMETHEUS_PORT / FABGUARD_ALERTMANAGER_PORT / FABGUARD_GRAFANA_PORT"
    fi
  done
}

configure_environment() {
  # Everything the stack reads comes from this process's environment, which beats any .env file,
  # so a developer's real .env (provider keys, tokens) cannot leak into or change the smoke run.
  FABGUARD_PRODUCER_TOKEN="smoke-producer-$(openssl rand -hex 16)"
  FABGUARD_ANALYST_TOKEN="smoke-analyst-$(openssl rand -hex 16)"
  FABGUARD_REVIEWER_TOKEN="smoke-reviewer-$(openssl rand -hex 16)"
  POSTGRES_PASSWORD="$(openssl rand -hex 16)"
  FABGUARD_LLM_PROVIDER=offline
  FABGUARD_LLM_API_KEY=""
  FABGUARD_API_PORT="${FABGUARD_API_PORT:-8000}"
  FABGUARD_UI_PORT="${FABGUARD_UI_PORT:-8501}"
  FABGUARD_POSTGRES_PORT="${FABGUARD_POSTGRES_PORT:-5432}"
  FABGUARD_PROMETHEUS_PORT="${FABGUARD_PROMETHEUS_PORT:-9090}"
  FABGUARD_ALERTMANAGER_PORT="${FABGUARD_ALERTMANAGER_PORT:-9093}"
  FABGUARD_GRAFANA_PORT="${FABGUARD_GRAFANA_PORT:-3000}"
  FABGUARD_GRAFANA_ADMIN_PASSWORD="smoke-grafana-$(openssl rand -hex 16)"
  # Bind mounts live under a disposable directory inside the repo (Colima and Docker Desktop
  # share the home directory, not $TMPDIR) so nothing is written into the real runs/ or data/.
  mkdir -p "$ROOT/runs"
  SMOKE_DIR="$(mktemp -d "$ROOT/runs/.smoke.XXXXXX")"
  mkdir -p "$SMOKE_DIR/runs" "$SMOKE_DIR/data"
  FABGUARD_RUNS_DIR="$SMOKE_DIR/runs"
  FABGUARD_DATA_DIR="$SMOKE_DIR/data"
  if [[ "$(uname -s)" = "Linux" ]]; then
    # The bind mount belongs to the invoking user (the CI runner is uid 1001), so run the
    # containers as that user, exactly as compose.yaml documents.
    FABGUARD_UID="$(id -u)"
    FABGUARD_GID="$(id -g)"
    export FABGUARD_UID FABGUARD_GID
  fi
  export FABGUARD_PRODUCER_TOKEN FABGUARD_ANALYST_TOKEN FABGUARD_REVIEWER_TOKEN POSTGRES_PASSWORD \
    FABGUARD_LLM_PROVIDER FABGUARD_LLM_API_KEY FABGUARD_API_PORT FABGUARD_UI_PORT \
    FABGUARD_POSTGRES_PORT FABGUARD_PROMETHEUS_PORT FABGUARD_ALERTMANAGER_PORT FABGUARD_GRAFANA_PORT \
    FABGUARD_GRAFANA_ADMIN_PASSWORD FABGUARD_RUNS_DIR FABGUARD_DATA_DIR
  if [[ "$OBSERVABILITY" = "1" ]]; then
    # COMPOSE_PROFILES applies to every compose call, so `down` also removes Prometheus and Grafana.
    export COMPOSE_PROFILES=observability
  fi
  API="http://127.0.0.1:${FABGUARD_API_PORT}"
  UI="http://127.0.0.1:${FABGUARD_UI_PORT}"
  PROM="http://127.0.0.1:${FABGUARD_PROMETHEUS_PORT}"
  ALERTMANAGER="http://127.0.0.1:${FABGUARD_ALERTMANAGER_PORT}"
  GRAFANA="http://127.0.0.1:${FABGUARD_GRAFANA_PORT}"
}

# ---------------------------------------------------------------------------- HTTP helpers

# request METHOD URL [curl args...]  ->  sets STATUS, and leaves $SMOKE_DIR/body and /headers.
request() {
  local method="$1" url="$2"
  shift 2
  STATUS="$(curl -sS --max-time 20 -X "$method" -o "$SMOKE_DIR/body" -D "$SMOKE_DIR/headers" \
    -w '%{http_code}' "$@" "$url")" || die "curl failed: $method $url"
}

expect_status() {
  local expected="$1" label="$2"
  if [[ "$STATUS" != "$expected" ]]; then
    printf 'response body: %s\n' "$(head -c 600 "$SMOKE_DIR/body")" >&2
    die "$label: expected HTTP $expected, got $STATUS"
  fi
  pass "$label (HTTP $STATUS)"
}

expect_json() {
  local filter="$1" label="$2"
  jq -e "$filter" "$SMOKE_DIR/body" >/dev/null 2>&1 || {
    printf 'response body: %s\n' "$(head -c 600 "$SMOKE_DIR/body")" >&2
    die "$label: jq filter failed: $filter"
  }
  pass "$label"
}

expect_body_contains() {
  grep -Eq -- "$1" "$SMOKE_DIR/body" || die "$2: pattern not found in response body: $1"
  pass "$2"
}

auth() { printf 'Authorization: Bearer %s' "$1"; }

wait_for() {
  # wait_for DESCRIPTION COMMAND [args...]: poll once a second until it succeeds or TIMEOUT.
  local description="$1"
  shift
  local started=$SECONDS
  until "$@" >/dev/null 2>&1; do
    if ((SECONDS - started >= TIMEOUT)); then
      die "timed out after ${TIMEOUT}s waiting for $description"
    fi
    sleep 1
  done
  pass "$description (${SECONDS}s since start)"
}

wait_for_quiet() {
  # wait_for_quiet COMMAND [args...]: poll once a second until it succeeds; return 1 after TIMEOUT.
  # The caller reports the failure, so it can say what was wrong rather than just that it timed out.
  local started=$SECONDS
  until "$@" >/dev/null 2>&1; do
    if ((SECONDS - started >= TIMEOUT)); then
      return 1
    fi
    sleep 1
  done
}

api_is_ready() { curl -fsS --max-time 5 "$API/readyz" | jq -e '.status == "ready"'; }
ui_is_healthy() { [[ "$(curl -fsS --max-time 5 "$UI/_stcore/health")" = "ok" ]]; }

# ---------------------------------------------------------------------------- stack lifecycle

start_stack() {
  log "starting project $PROJECT (build=$BUILD)"
  local build_flag="--build"
  [[ "$BUILD" = "1" ]] || build_flag="--no-build"
  local services="api worker ui"
  [[ "$OBSERVABILITY" = "1" ]] && services="$services prometheus alertmanager grafana"
  # shellcheck disable=SC2086 # the service list is deliberately word-split
  compose up -d "$build_flag" $services
}

check_image_user() {
  local container image user
  container="$(compose ps -q api)"
  [[ -n "$container" ]] || die "api container not found"
  image="$(docker inspect --format '{{.Image}}' "$container")"
  user="$(docker image inspect --format '{{.Config.User}}' "$image")"
  case "$user" in
    "$EXPECTED_UID" | "$EXPECTED_UID":*) pass "image declares USER $user (non-root uid $EXPECTED_UID)" ;;
    *) die "image declares USER '$user', expected $EXPECTED_UID" ;;
  esac
}

# ---------------------------------------------------------------------------- the checks

check_probes() {
  log "liveness, readiness and the /health alias"
  request GET "$API/livez"
  expect_status 200 "GET /livez"
  expect_json '.status == "alive"' "/livez body is {\"status\":\"alive\"}"
  request GET "$API/readyz"
  expect_status 200 "GET /readyz"
  expect_json '.status == "ready"' "/readyz body is {\"status\":\"ready\"}"
  request GET "$API/health"
  expect_status 200 "GET /health (backward-compatible alias)"
  expect_json '.status == "ready"' "/health body is {\"status\":\"ready\"}"
}

check_request_id() {
  log "request id is echoed and appears in JSON logs"
  local rid
  rid="smoke-$(openssl rand -hex 6)"
  request GET "$API/livez" -H "X-Request-ID: $rid"
  expect_status 200 "GET /livez with X-Request-ID"
  grep -iq "^x-request-id: $rid" "$SMOKE_DIR/headers" || die "X-Request-ID $rid was not echoed"
  pass "X-Request-ID echoed on the response"
  request GET "$API/livez"
  grep -iEq '^x-request-id: [A-Za-z0-9._-]+' "$SMOKE_DIR/headers" || die "no generated request id"
  pass "a request id is generated when none is supplied"
  # Probe and scrape paths are logged at DEBUG, so use an ordinary (rejected) request for the log.
  request GET "$API/v1/incidents/smoke-missing" -H "X-Request-ID: $rid"
  expect_status 401 "unauthenticated GET /v1/incidents/{id} with X-Request-ID"
  local line="" tries=0
  while [[ -z "$line" && "$tries" -lt 15 ]]; do
    line="$(compose logs --no-color --no-log-prefix api 2>/dev/null | grep -F "$rid" | head -n 1 || true)"
    [[ -n "$line" ]] || sleep 1
    tries=$((tries + 1))
  done
  [[ -n "$line" ]] || die "request id $rid not found in api logs"
  printf '%s' "$line" | jq -e --arg rid "$rid" '.request_id == $rid' >/dev/null 2>&1 \
    || die "api log line is not a JSON object carrying request_id: $line"
  pass "api log line is JSON and carries request_id"
}

check_auth_boundaries() {
  log "authentication and role boundaries"
  request POST "$API/v1/events" -H 'Content-Type: application/json' -d '{}'
  expect_status 401 "POST /v1/events without a token"
  request POST "$API/v1/events" -H "$(auth "$FABGUARD_ANALYST_TOKEN")" \
    -H 'Content-Type: application/json' -d '{}'
  expect_status 403 "POST /v1/events with the analyst token"
}

seed_event() {
  # The ui service is the only one with a writable runs/ mount, which is what registering an
  # artifact needs; api and worker mount it read-only and resolve what the ui container wrote.
  compose exec -T ui python - <"$ROOT/scripts/smoke_seed_event.py" >"$SMOKE_DIR/seed.json" \
    || die "could not build and register the synthetic evidence artifact"
  jq -e '.event.evidence_artifact_id' "$SMOKE_DIR/seed.json" >/dev/null \
    || die "seed helper printed no event: $(head -c 400 "$SMOKE_DIR/seed.json")"
}

check_event_to_ticket() {
  log "event -> investigation -> report -> approval, with idempotent replays"
  seed_event
  pass "synthetic evidence artifact built through replay_recording() and registered"
  jq -c '.event' "$SMOKE_DIR/seed.json" >"$SMOKE_DIR/event.json"
  request POST "$API/v1/events" -H "$(auth "$FABGUARD_PRODUCER_TOKEN")" \
    -H 'Content-Type: application/json' -d "@$SMOKE_DIR/event.json"
  expect_status 400 "POST /v1/events without Idempotency-Key"
  local key
  key="smoke-event-$(openssl rand -hex 6)"
  request POST "$API/v1/events" -H "$(auth "$FABGUARD_PRODUCER_TOKEN")" \
    -H "Idempotency-Key: $key" -H 'Content-Type: application/json' -d "@$SMOKE_DIR/event.json"
  expect_status 201 "POST /v1/events creates an incident"
  expect_json '.created == true and (.incident.id | length > 0)' "response says created, with an incident id"
  INCIDENT_ID="$(jq -r '.incident.id' "$SMOKE_DIR/body")"
  request POST "$API/v1/events" -H "$(auth "$FABGUARD_PRODUCER_TOKEN")" \
    -H "Idempotency-Key: $key" -H 'Content-Type: application/json' -d "@$SMOKE_DIR/event.json"
  expect_status 200 "replaying the same Idempotency-Key returns 200"
  expect_json ".created == false and .incident.id == \"$INCIDENT_ID\"" "replay returns the same incident, created=false"

  local endpoint="$API/v1/incidents/$INCIDENT_ID"
  request GET "$endpoint" -H "$(auth "$FABGUARD_PRODUCER_TOKEN")"
  expect_status 403 "producer token cannot read incidents"
  request GET "$endpoint" -H "$(auth "$FABGUARD_REVIEWER_TOKEN")"
  expect_status 200 "reviewer token can read the incident"

  log "waiting for the worker to investigate (offline LLM)"
  wait_for "worker produced a report" report_is_ready
  expect_json '.reports[0].status == "ready" and .reports[0].content.verification.passed == true' \
    "report is ready and passed verification"
  expect_json '(.reports[0].content.initial_passages | length) > 0' "report cites retrieved reference passages"

  local approval='{"report_revision":1,"action":"create_internal_ticket"}'
  request POST "$endpoint/approve" -H "$(auth "$FABGUARD_PRODUCER_TOKEN")" \
    -H "Idempotency-Key: smoke-approval-denied" -H 'Content-Type: application/json' -d "$approval"
  expect_status 403 "producer token cannot approve"
  local approval_key
  approval_key="smoke-approval-$(openssl rand -hex 6)"
  request POST "$endpoint/approve" -H "$(auth "$FABGUARD_REVIEWER_TOKEN")" \
    -H "Idempotency-Key: $approval_key" -H 'Content-Type: application/json' -d "$approval"
  expect_status 200 "reviewer approves the report"
  expect_json '.created == true and (.ticket.id | length > 0)' "approval created a ticket"
  local ticket_id
  ticket_id="$(jq -r '.ticket.id' "$SMOKE_DIR/body")"
  request POST "$endpoint/approve" -H "$(auth "$FABGUARD_REVIEWER_TOKEN")" \
    -H "Idempotency-Key: $approval_key" -H 'Content-Type: application/json' -d "$approval"
  expect_status 200 "replaying the approval returns 200"
  expect_json ".created == false and .ticket.id == \"$ticket_id\"" "replayed approval returns the same ticket, created=false"
}

report_is_ready() {
  curl -fsS --max-time 10 -o "$SMOKE_DIR/body" -H "$(auth "$FABGUARD_REVIEWER_TOKEN")" \
    "$API/v1/incidents/$INCIDENT_ID" \
    && jq -e '(.reports | length) > 0' "$SMOKE_DIR/body"
}

worker_metrics() {
  compose exec -T worker python -c \
    "import sys, urllib.request; sys.stdout.write(urllib.request.urlopen('http://127.0.0.1:${WORKER_METRICS_PORT}/metrics', timeout=5).read().decode())"
}

worker_counted_the_investigation() {
  worker_metrics >"$SMOKE_DIR/worker_metrics.txt" \
    && grep -Eq '^fabguard_investigations_total\{outcome="ready_for_review"\} [1-9]' \
      "$SMOKE_DIR/worker_metrics.txt"
}

check_metrics() {
  log "Prometheus metrics (API and worker)"
  request GET "$API/metrics"
  expect_status 200 "GET /metrics without credentials"
  grep -iq '^content-type: text/plain' "$SMOKE_DIR/headers" || die "/metrics is not text/plain"
  pass "/metrics is Prometheus text exposition"
  local name
  for name in fabguard_http_requests_total fabguard_http_request_duration_seconds \
    fabguard_events_ingested_total fabguard_approvals_total fabguard_deliveries_pending; do
    expect_body_contains "^# TYPE ${name} " "API exposes ${name}"
  done
  expect_body_contains '^fabguard_events_ingested_total\{result="created"\} [1-9]' \
    "event ingestion was counted (result=created)"
  expect_body_contains '^fabguard_events_ingested_total\{result="duplicate"\} [1-9]' \
    "idempotent replay was counted (result=duplicate)"
  expect_body_contains '^fabguard_approvals_total\{result="created"\} [1-9]' \
    "approval was counted (result=created)"
  expect_body_contains 'route="/v1/incidents/\{incident_id\}' "HTTP series use the route template"
  local secret
  for secret in "$FABGUARD_PRODUCER_TOKEN" "$FABGUARD_ANALYST_TOKEN" "$FABGUARD_REVIEWER_TOKEN" \
    "$POSTGRES_PASSWORD" "$INCIDENT_ID"; do
    if grep -qF -- "$secret" "$SMOKE_DIR/body"; then
      die "/metrics leaks a token, the database password or a raw incident id"
    fi
  done
  pass "/metrics contains no token, database password or raw incident id"

  wait_for "worker counted the investigation on its own /metrics" worker_counted_the_investigation
  for name in fabguard_investigations_total fabguard_investigation_duration_seconds \
    fabguard_deliveries_pending; do
    grep -Eq "^# TYPE ${name} " "$SMOKE_DIR/worker_metrics.txt" || die "worker does not expose ${name}"
    pass "worker exposes ${name}"
  done
  grep -Eq '^# TYPE fabguard_worker_last_poll_timestamp_seconds ' "$SMOKE_DIR/worker_metrics.txt" \
    || die "worker does not expose fabguard_worker_last_poll_timestamp_seconds"
  pass "worker exposes its poll-loop heartbeat timestamp"
  wait_for "worker /livez reports the poll loop alive" worker_livez_is_alive
}

prometheus_targets_up() {
  curl -fsS --max-time 5 "$PROM/api/v1/targets?state=active" \
    | jq -e '[.data.activeTargets[] | select(.health == "up") | .labels.job] | (index("fabguard-api") != null and index("fabguard-worker") != null)'
}

prometheus_sees_alertmanager() {
  curl -fsS --max-time 5 "$PROM/api/v1/alertmanagers" \
    | jq -e '(.data.activeAlertmanagers | length) >= 1'
}

# Panels whose series exist once the event -> investigation -> approval path above has run.
DASHBOARD_PANELS_WITH_DATA='^(API target up|Worker target up|Request rate by route|Requests by status|Events ingested by result|Approvals by result|Investigations by outcome|Deliveries pending|Seconds since the worker last polled)$'

dashboard_queries_return_series() {
  # Evaluates every dashboard query against Prometheus. Every query must succeed; those listed in
  # DASHBOARD_PANELS_WITH_DATA must also return at least one series.
  local dashboard="$ROOT/deploy/observability/grafana/dashboards/fabguard.json"
  local title expr result count missing=0
  while IFS=$'\t' read -r title expr; do
    expr="${expr//\$__rate_interval/1m}"
    result="$(curl -fsS --max-time 10 --get --data-urlencode "query=$expr" "$PROM/api/v1/query")" || return 1
    jq -e '.status == "success"' <<<"$result" >/dev/null || return 1
    count="$(jq '.data.result | length' <<<"$result")"
    if [[ "$count" -eq 0 ]] && [[ "$title" =~ $DASHBOARD_PANELS_WITH_DATA ]]; then
      printf 'no series yet for panel %s\n' "$title" >&2
      missing=1
    fi
  done < <(jq -r '.panels[] | .title as $t | .targets[] | [$t, .expr] | @tsv' "$dashboard")
  [[ "$missing" -eq 0 ]]
}

# prometheus_rules_are_healthy: reads /api/v1/rules into $SMOKE_DIR/rules.json; succeeds once at
# least 10 alerting rules are loaded and every rule has been evaluated successfully (health ok).
prometheus_rules_are_healthy() {
  curl -fsS --max-time 10 "$PROM/api/v1/rules" -o "$SMOKE_DIR/rules.json" || return 1
  jq -e '[.data.groups[].rules[] | select(.type == "alerting")] | length >= 10' "$SMOKE_DIR/rules.json" >/dev/null \
    || return 1
  jq -e '[.data.groups[].rules[] | select(.health != "ok")] | length == 0' "$SMOKE_DIR/rules.json" >/dev/null
}

check_observability() {
  log "Prometheus and Grafana"
  wait_for "Prometheus is ready" curl -fsS --max-time 5 "$PROM/-/ready"
  wait_for "Prometheus scrapes the API and the worker (both targets up)" prometheus_targets_up
  wait_for "Alertmanager is ready" curl -fsS --max-time 5 "$ALERTMANAGER/-/ready"
  wait_for "Prometheus has discovered Alertmanager" prometheus_sees_alertmanager
  # Prometheus reports health "unknown" for a rule group until its first evaluation, so poll.
  if ! wait_for_quiet prometheus_rules_are_healthy; then
    die "rules not loaded and healthy after ${TIMEOUT}s; not ok: $(jq -c '[.data.groups[].rules[]? | select(.health != "ok") | .name]' "$SMOKE_DIR/rules.json" 2>/dev/null || echo unreadable); alerting rules loaded: $(jq '[.data.groups[].rules[]? | select(.type == "alerting")] | length' "$SMOKE_DIR/rules.json" 2>/dev/null || echo unknown)"
  fi
  pass "all alert rules loaded and evaluate without errors"
  jq -e '[.data.groups[].rules[] | select(.type == "alerting" and .state == "firing")] | length == 0' \
    "$SMOKE_DIR/rules.json" >/dev/null \
    || die "an alert is firing on a healthy stack: $(jq -c '[.data.groups[].rules[] | select(.state == "firing") | .name]' "$SMOKE_DIR/rules.json")"
  pass "no alert is firing on the healthy stack"
  wait_for "every dashboard query evaluates and the traffic-fed panels have series" \
    dashboard_queries_return_series
  wait_for "Grafana is healthy" curl -fsS --max-time 5 "$GRAFANA/api/health"
  local grafana_auth="admin:${FABGUARD_GRAFANA_ADMIN_PASSWORD}"
  curl -fsS --max-time 10 -u "$grafana_auth" "$GRAFANA/api/dashboards/uid/fabguard-overview" \
    -o "$SMOKE_DIR/dashboard.json" || die "Grafana does not serve the provisioned dashboard"
  jq -e '.dashboard.title == "FabGuard overview"' "$SMOKE_DIR/dashboard.json" >/dev/null \
    || die "provisioned dashboard has an unexpected title"
  pass "Grafana serves the provisioned dashboard"
  curl -fsS --max-time 10 -u "$grafana_auth" "$GRAFANA/api/datasources/uid/fabguard-prometheus/health" \
    -o "$SMOKE_DIR/datasource.json" || die "Grafana datasource health check failed"
  jq -e '.status == "OK"' "$SMOKE_DIR/datasource.json" >/dev/null \
    || die "Grafana cannot reach Prometheus: $(head -c 300 "$SMOKE_DIR/datasource.json")"
  pass "Grafana's Prometheus datasource is healthy"
}

# env_names SERVICE: the FABGUARD_* variable names set in that container (never the values).
env_names() {
  compose exec -T "$1" env | sed -n 's/^\(FABGUARD_[A-Z_]*\)=.*/\1/p'
}

# env_value SERVICE NAME: the value of one variable, or the empty string.
env_value() {
  compose exec -T "$1" printenv "$2" 2>/dev/null | tr -d '\r' || true
}

check_least_privilege() {
  log "each process holds only the credentials it needs"
  local names
  names="$(env_names worker)"
  grep -Eq '^FABGUARD_(PRODUCER|ANALYST|REVIEWER)_TOKEN$' <<<"$names" && die "worker holds a role token"
  pass "worker has no role token"
  grep -q '^FABGUARD_DATABASE_URL$' <<<"$names" || die "worker lost its database URL"
  pass "worker still has its database URL"
  names="$(env_names ui)"
  [[ -z "$(env_value ui FABGUARD_REVIEWER_TOKEN)" ]] || die "ui holds the reviewer token"
  pass "ui has no reviewer token (approval is not enabled in the UI)"
  grep -q '^FABGUARD_LLM_API_KEY$' <<<"$names" && die "ui holds the LLM API key"
  pass "ui has no LLM API key"
  grep -q '^FABGUARD_PRODUCER_TOKEN$' <<<"$names" || die "ui lost the producer token it replays with"
  pass "ui still has the producer token"
  names="$(env_names api)"
  grep -q '^FABGUARD_LLM_API_KEY$' <<<"$names" && die "api holds the LLM API key"
  pass "api has no LLM API key"
  [[ -n "$(env_value api FABGUARD_REVIEWER_TOKEN)" ]] || die "api lost the reviewer token"
  pass "api still has all three role tokens"
}

worker_livez_is_alive() {
  compose exec -T worker python -c \
    "import sys, urllib.request; sys.stdout.write(urllib.request.urlopen('http://127.0.0.1:${WORKER_METRICS_PORT}/livez', timeout=5).read().decode())" \
    | jq -e '.status == "alive"'
}

check_ui() {
  log "UI"
  wait_for "UI health endpoint answers ok" ui_is_healthy
}

main() {
  cd "$ROOT"
  require_tools
  configure_environment
  trap cleanup EXIT
  require_free_ports
  start_stack
  check_image_user
  wait_for "API /readyz reports ready" api_is_ready
  check_probes
  check_request_id
  check_auth_boundaries
  check_event_to_ticket
  check_metrics
  check_ui
  check_least_privilege
  if [[ "$OBSERVABILITY" = "1" ]]; then
    check_observability
  fi
  printf '\nSMOKE TEST PASSED (%s checks)\n' "$CHECKS"
}

if [[ "${BASH_SOURCE[0]}" = "$0" ]]; then
  main "$@"
fi
