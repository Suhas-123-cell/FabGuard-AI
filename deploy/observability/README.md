# Observability

Prometheus, Alertmanager and Grafana for the Docker Compose stack. The metrics come from the application
(`src/fabguard/observability.py`); nothing here invents a series.

```bash
make up-observability          # the stack plus Prometheus and Grafana (profile "observability")
open http://127.0.0.1:9090     # Prometheus: Status > Targets, Alerts
open http://127.0.0.1:9093     # Alertmanager: the alerts Prometheus has sent it (delivered to the alert-sink webhook)
open http://127.0.0.1:3000     # Grafana: user admin, dashboard "FabGuard overview"
make down
```

All three UIs listen on `127.0.0.1` only. Override the host ports with `FABGUARD_PROMETHEUS_PORT`,
`FABGUARD_ALERTMANAGER_PORT` and `FABGUARD_GRAFANA_PORT`. The Grafana admin password comes from `FABGUARD_GRAFANA_ADMIN_PASSWORD`;
the Compose default (`insecure-local-grafana-password`) is for a laptop and must not be used
anywhere reachable from a network. Anonymous access, sign-up, analytics and update checks are off.
Image tags and digests are pinned in `compose.yaml` and the `Makefile`.

## What is scraped

| Job | Target | Series |
| --- | --- | --- |
| `fabguard-api` | `api:8000/metrics` | `fabguard_http_requests_total{method,route,status}`, `fabguard_http_request_duration_seconds{method,route}`, `fabguard_events_ingested_total{result}`, `fabguard_approvals_total{result}`, `fabguard_deliveries_pending`, `process_*` |
| `prometheus` | `localhost:9090/metrics` | `up` (for `FabGuardMonitoringTargetDown`) |
| `alertmanager` | `alertmanager:9093/metrics` | `up` (for `FabGuardMonitoringTargetDown`) |
| `fabguard-worker` | `worker:9100/metrics` | `fabguard_investigations_total{outcome}`, `fabguard_investigation_duration_seconds`, `fabguard_worker_last_poll_timestamp_seconds`, `fabguard_deliveries_pending`, `process_*` |

Things that are easy to get wrong when querying:

- `fabguard_deliveries_pending` is the same database-wide number on the API and the worker. Always
  aggregate with `max()`, never `sum()`.
- HTTP series use the route template (`/v1/incidents/{incident_id}`), never the raw path. Unknown
  paths are grouped as `unmatched`. `/metrics` is not counted; `/livez`, `/readyz` and `/health` are,
  and since the kubelet, Compose and Prometheus call them every few seconds they dominate a quiet
  API. The error-ratio and latency alerts and panels exclude them with
  `route!~"/livez|/readyz|/health"`; a failing probe is `FabGuardReadinessFailing`'s job.
- The pending gauge is computed from the database at scrape time and is left out when the database
  does not answer within 2 seconds. That absence is what `FabGuardDatabaseUnreachableFromApi` uses.

## Alert rules

`prometheus/rules/fabguard.rules.yml`. Each alert carries a `runbook` annotation with the first
things to check.

| Alert | Fires when | Severity |
| --- | --- | --- |
| `FabGuardApiDown` | the API target is down for 2m | critical |
| `FabGuardWorkerDown` | the worker target is down for 2m | critical |
| `FabGuardReadinessFailing` | `/readyz` (or `/health`) answered 503 in each of the last 5m of evaluations (the rate is over the last minute, so it clears about a minute after the last 503 and a short outage that is already over does not page) | critical |
| `FabGuardDatabaseUnreachableFromApi` | the API is up but stopped reporting the pending gauge for 1m (shorter than `FabGuardWorkerDown`'s 2m on purpose: the cause has to fire before the symptom for Alertmanager to hold the symptom back) | critical |
| `FabGuardHighServerErrorRate` | more than 5% of non-probe requests are 5xx for 10m, with at least 0.05 non-probe requests/s | warning |
| `FabGuardHighLatencyP95` | API p95 above 1s for 10m (non-probe routes), with at least 0.05 requests/s | warning |
| `FabGuardAuthFailures` | the API answered 401 or 403 more than 0.2 times a second (12 a minute) for 5m. The API has no rate limit or lockout, so this is the only sign of token guessing | warning |
| `FabGuardInvestigationsFailing` | `failed` or `dead` investigations above about 3 per 10m for 5m | warning |
| `FabGuardInfrastructureErrors` | the worker released work as `infrastructure_error` (LLM provider or database unreachable, or a rejected key or model; no attempt spent) in the last 6 minutes, for 10m: errors that stop within 4 minutes never fire, one per 300 s retry keeps it firing, and it clears about 6 minutes after the last one | warning |
| `FabGuardWorkerStalled` | a worker (one alert per scraped instance) has not completed a poll or graph-node step for 5m (its own `/livez` is 503 from 3m) | critical |
| `FabGuardDeliveriesBacklogGrowing` | pending above zero and above its value 15m earlier, for 15m | warning |
| `FabGuardDeliveriesNotDraining` | the backlog never reached zero in 30m | warning |
| `Watchdog` | always (`vector(1)`): the heartbeat. Routed to its own receiver (`/watchdog` on the sink, about every minute); its absence is the sign that Prometheus, Alertmanager or the route is broken | none |
| `FabGuardMonitoringTargetDown` | the `prometheus` or `alertmanager` scrape target is down for 2m | critical |
| `FabGuardTargetMissing` | there is no `up` series for the API or the worker at all for 5m (the `== 0` alerts cannot see a target that service discovery dropped) | critical |
| `FabGuardRestartLoop` | in 15m the API or worker process start time changed 3 or more times, or its target went down and came back 3 times (6 changes of `up`, for a process that dies before it is scraped): crash loop, OOM kill, failed liveness probe. Both counts are a floor. Works the same on Compose and Kubernetes because it uses `process_start_time_seconds` and `up`, not kube-state-metrics | warning |

`FabGuardWorkerDown` also covers a worker that crash-loops (most scrapes fail while it restarts); its
runbook says so, and starts with the database, because the worker exits after five minutes of
database errors.

Alertmanager (`alertmanager/alertmanager.yml`) has two inhibit rules, so one database outage is one
notification. While `FabGuardDatabaseUnreachableFromApi` or `FabGuardReadinessFailing` fires it does
not send `FabGuardWorkerDown`, `FabGuardInfrastructureErrors`, `FabGuardRestartLoop`,
`FabGuardWorkerStalled`, `FabGuardHighServerErrorRate` or `FabGuardDeliveriesNotDraining`, and the
first of the two also holds back the second. Inhibited alerts still show in Prometheus and in the
Alertmanager UI. The Watchdog only helps if something outside this stack pages when the heartbeat
stops: here the receiver is the local sink, which records the count and the age of the last one
(`GET /watchdog`) and pages nobody. The Streamlit UI exports no metrics, so nothing in Prometheus
watches it (the Compose, Kubernetes and ECS health checks restart it; there is no alert for a UI that
keeps failing them).

The thresholds are starting points for a demo-sized deployment, not tuned against production
traffic. The worker's `/metrics` keeps answering even when its poll loop is stuck, so `up` alone
cannot see a stalled worker; `FabGuardWorkerStalled` (heartbeat timestamp) and
`FabGuardDeliveriesNotDraining` (queue never empties) cover that, and the worker's `/livez` lets the
orchestrator restart it.

## Dashboard

`grafana/dashboards/fabguard.json` (provisioned read-only, uid `fabguard-overview`): target status,
**database reachable from the API** (0 and red when the pending gauge is gone, which is what a
database outage looks like while the API target stays up and `/livez` stays 200), pending deliveries
(shows `NO DATA` in red rather than an empty panel when the gauge is missing), the `/readyz` 503
rate, 5xx ratio, p95 latency (both without the probe routes, and reading "no traffic" on an idle API),
failing or erroring investigations (`failed`, `dead` and `infrastructure_error`), request rate by route and status,
latency percentiles, p95 by route, events ingested, approvals, investigations by outcome,
investigation duration, the backlog over time and the seconds since each worker last polled.

## Checks

```bash
make obs-validate
```

- `promtool check rules` and `promtool check config` from the pinned Prometheus image.
- `promtool test rules` runs `prometheus/tests/fabguard.rules.test.yml`: for each alert, a series
  that must fire it and one that must not (a single 5xx on an idle API, a backlog that drains, a
  healthy investigation stream, probe-only traffic during a database outage, real 5xx hidden among
  probes, an LLM outage that only shows as `infrastructure_error`).
- The Watchdog, monitoring-target, missing-target and restart-loop alerts each have a case that
  fires and one that does not, and `FabGuardReadinessFailing` has cases for an outage that resolves
  (it must be inactive a minute and a half after the last 503) and a short one that must not page.
- `scripts/check_observability.py` imports the real metric classes and fails if any dashboard panel
  or alert rule queries a metric or label the code does not export, or an alert has no runbook.

`scripts/smoke_test.sh` (`make smoke`) goes further against a live stack: all four targets (API,
worker, Prometheus, Alertmanager) must be up, all rules must load and evaluate without error,
Prometheus must have discovered Alertmanager, no alert condition may be true (every alert `inactive`
except the Watchdog, which must be `firing` and reach its receiver at least twice) on a healthy
stack, the dashboard must say the
database is reachable, an alert handed to Alertmanager must arrive at the webhook receiver, every
dashboard query must evaluate (the traffic-fed ones must return series), and Grafana must serve the
provisioned dashboard and a healthy Prometheus datasource.

`SMOKE_CHAOS=1 make smoke` also injects a fault: it stops PostgreSQL, requires `/readyz` to answer
503 while `/livez` stays 200, the two database panels to read their failure values, and
`FabGuardDatabaseUnreachableFromApi` to go pending, then firing, appear in Alertmanager and reach the
webhook receiver; then it starts PostgreSQL again and requires readiness, the panels and the alert to
recover and the receiver to be told it resolved. While the alert is firing it checks two more things:
no `FabGuardWorkerDown` notification reached the receiver before the database alert did, and a
worker-down alert handed to Alertmanager is reported as suppressed (with the alert that inhibits it)
and is not delivered. The alert waits 1 minute (`for: 1m`), so the phase adds about 3 minutes.
`ci.yml`'s smoke job sets `SMOKE_CHAOS=1`, so this runs on every push and pull request; the run and
its check count are in `docs/DEVOPS.md`, Last verified.

## Not covered

- Alertmanager runs (`alertmanager/alertmanager.yml`, profile `observability`) and Prometheus is
  configured to send it every firing alert. Its only receiver is a webhook to `alert-sink`
  (`scripts/alert_sink.py`), a container in the same Compose project that logs each notification and
  keeps it for the smoke test, so the delivery path runs on a laptop and is checked
  (`make smoke` hands Alertmanager a synthetic alert and reads it back at the sink; `SMOKE_CHAOS=1`
  follows a real rule from Prometheus through Alertmanager to the sink). Nothing leaves the machine:
  paging someone means replacing the webhook with an e-mail, Slack or PagerDuty integration, which
  needs credentials this repository cannot ship.
- No log aggregation. Containers write one JSON object per line to stdout (`FABGUARD_LOG_FORMAT=json`),
  with `request_id` on request logs, ready for whatever collector the platform provides.
- This Prometheus config uses Compose service names. For Kubernetes,
  `deploy/k8s/examples/monitoring` is an example Prometheus that discovers the api and worker pods,
  relabels them to `job="fabguard-api"` and `job="fabguard-worker"` and loads the same rules file
  (`deploy/k8s/hack/monitoring.sh`). It scrapes only pods that are `Running`, so a rollout stuck
  on a bad image does not read as an outage; `deploy/k8s/hack/monitoring-test.sh` checks that on
  kind in CI. It has no Alertmanager, so there alerts are visible in the Prometheus UI only. No ServiceMonitor is shipped.
  On AWS the Terraform `observability` module creates CloudWatch alarms instead; see
  `deploy/terraform/README.md`.
- The rules have been unit-tested with `promtool` and loaded by a live Prometheus. Two of them were
  exercised by real outages: `FabGuardDatabaseUnreachableFromApi` (the `SMOKE_CHAOS` phase, in every
  CI run) and `FabGuardWorkerDown` (a worker stopped by hand on the smoke stack: firing after
  141 s, delivered to the webhook, resolved after the worker was started; one run, recorded
  under "Last verified" in `docs/DEVOPS.md`). Of the six
  alerts the inhibit rules hold back, only `FabGuardWorkerDown` was observed being withheld, and
  that alert was posted by the test, not raised by Prometheus. The
  `Watchdog` fires on every stack. The others have not been exercised by a real fault.
