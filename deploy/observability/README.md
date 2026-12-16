# Observability

Prometheus and Grafana for the Docker Compose stack. The metrics come from the application
(`src/fabguard/observability.py`); nothing here invents a series.

```bash
make up-observability          # the stack plus Prometheus and Grafana (profile "observability")
open http://127.0.0.1:9090     # Prometheus: Status > Targets, Alerts
open http://127.0.0.1:3000     # Grafana: user admin, dashboard "FabGuard overview"
make down
```

Both UIs listen on `127.0.0.1` only. Override the host ports with `FABGUARD_PROMETHEUS_PORT` and
`FABGUARD_GRAFANA_PORT`. The Grafana admin password comes from `FABGUARD_GRAFANA_ADMIN_PASSWORD`;
the Compose default (`insecure-local-grafana-password`) is for a laptop and must not be used
anywhere reachable from a network. Anonymous access, sign-up, analytics and update checks are off.
Image tags and digests are pinned in `compose.yaml` and the `Makefile`.

## What is scraped

| Job | Target | Series |
| --- | --- | --- |
| `fabguard-api` | `api:8000/metrics` | `fabguard_http_requests_total{method,route,status}`, `fabguard_http_request_duration_seconds{method,route}`, `fabguard_events_ingested_total{result}`, `fabguard_approvals_total{result}`, `fabguard_deliveries_pending`, `process_*` |
| `fabguard-worker` | `worker:9100/metrics` | `fabguard_investigations_total{outcome}`, `fabguard_investigation_duration_seconds`, `fabguard_worker_last_poll_timestamp_seconds`, `fabguard_deliveries_pending`, `process_*` |

Things that are easy to get wrong when querying:

- `fabguard_deliveries_pending` is the same database-wide number on the API and the worker. Always
  aggregate with `max()`, never `sum()`.
- HTTP series use the route template (`/v1/incidents/{incident_id}`), never the raw path. Unknown
  paths are grouped as `unmatched`. `/metrics` is not counted; `/livez`, `/readyz` and `/health` are.
- The pending gauge is computed from the database at scrape time and is left out when the database
  does not answer within 2 seconds. That absence is what `FabGuardDatabaseUnreachableFromApi` uses.

## Alert rules

`prometheus/rules/fabguard.rules.yml`. Each alert carries a `runbook` annotation with the first
things to check.

| Alert | Fires when | Severity |
| --- | --- | --- |
| `FabGuardApiDown` | the API target is down for 2m | critical |
| `FabGuardWorkerDown` | the worker target is down for 2m | critical |
| `FabGuardReadinessFailing` | `/readyz` (or `/health`) returned 503 for 5m | critical |
| `FabGuardDatabaseUnreachableFromApi` | the API is up but stopped reporting the pending gauge for 3m | critical |
| `FabGuardHighServerErrorRate` | more than 5% of requests are 5xx for 10m, with at least 0.05 requests/s | warning |
| `FabGuardHighLatencyP95` | API p95 above 1s for 10m, with at least 0.05 requests/s | warning |
| `FabGuardInvestigationsFailing` | `failed` or `dead` investigations above about 3 per 10m for 5m | warning |
| `FabGuardWorkerStalled` | the worker has not completed a poll or graph-node step for 5m (its own `/livez` is 503 from 3m) | critical |
| `FabGuardDeliveriesBacklogGrowing` | pending above zero and above its value 15m earlier, for 15m | warning |
| `FabGuardDeliveriesNotDraining` | the backlog never reached zero in 30m | warning |

The thresholds are starting points for a demo-sized deployment, not tuned against production
traffic. The worker's `/metrics` keeps answering even when its poll loop is stuck, so `up` alone
cannot see a stalled worker; `FabGuardWorkerStalled` (heartbeat timestamp) and
`FabGuardDeliveriesNotDraining` (queue never empties) cover that, and the worker's `/livez` lets the
orchestrator restart it.

## Dashboard

`grafana/dashboards/fabguard.json` (provisioned read-only, uid `fabguard-overview`): target status,
pending deliveries, 5xx ratio, p95 latency, failing investigations, request rate by route and
status, latency percentiles, p95 by route, events ingested, approvals, investigations by outcome,
investigation duration, the backlog over time and the seconds since the worker last polled.

## Checks

```bash
make obs-validate
```

- `promtool check rules` and `promtool check config` from the pinned Prometheus image.
- `promtool test rules` runs `prometheus/tests/fabguard.rules.test.yml`: for each alert, a series
  that must fire it and one that must not (a single 5xx on an idle API, a backlog that drains, a
  healthy investigation stream).
- `scripts/check_observability.py` imports the real metric classes and fails if any dashboard panel
  or alert rule queries a metric or label the code does not export, or an alert has no runbook.

`scripts/smoke_test.sh` (`make smoke`) goes further against a live stack: both targets must be up,
all rules must load and evaluate without error, none may be firing on a healthy stack, every
dashboard query must evaluate (the traffic-fed ones must return series), and Grafana must serve the
provisioned dashboard and a healthy Prometheus datasource.

## Not covered

- There is no Alertmanager. Alerts are evaluated and visible in Prometheus and Grafana, but nothing
  sends them anywhere. Adding it means choosing a receiver (email, Slack, PagerDuty).
- No log aggregation. Containers write one JSON object per line to stdout (`FABGUARD_LOG_FORMAT=json`),
  with `request_id` on request logs, ready for whatever collector the platform provides.
- This Prometheus config uses Compose service names. The Kubernetes manifests expose the same ports
  and a NetworkPolicy admits a Prometheus in a `monitoring` namespace, but no scrape config or
  ServiceMonitor for it is shipped. On AWS the Terraform `observability` module creates CloudWatch
  alarms instead; see `deploy/terraform/README.md`.
- The rules have been unit-tested with `promtool` and loaded by a live Prometheus. They have not
  been exercised by a real outage.
