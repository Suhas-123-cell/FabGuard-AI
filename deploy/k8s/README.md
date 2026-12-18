# FabGuard on Kubernetes

Plain kustomize (no Helm). Two images built from one Dockerfile run the processes (`slim` for the
API, the worker and the migration Job, `runtime` for the UI; see "Two images" below); the command
is chosen per workload.

```
base/                      namespace, config, example Secret, PostgreSQL, migration Job, roles Job, api,
                           worker, ui, PVCs, PDB, HPA, NetworkPolicies
overlays/local/            kind / laptop: both images built from the working tree, HPA 1..2
overlays/production/       sketch: release images by digest, managed database, external Secret, RWX
                           storage, ingress
hack/validate.sh           kustomize build + kubeconform for all three, a check that every namespaced
                           object renders with a namespace, and a Trivy policy scan of the manifests
hack/deploy.sh             install or upgrade an overlay, migrations first (see "Upgrades")
hack/rollout-test.sh       restart the API under load and fail if one request is dropped
hack/load-assets.sh        copy the trained model and raw recordings into the cluster's volumes
hack/monitoring.sh         install examples/monitoring: a Prometheus that scrapes the api and worker pods
hack/monitoring-test.sh    with that Prometheus: a rollout stuck on a missing image must raise no Down alert
hack/outage-test.sh        take PostgreSQL away for a minute and fail if the worker container restarts
examples/monitoring/       scrape config (job="fabguard-api", job="fabguard-worker"), RBAC, Prometheus Deployment
```

## Run it locally (kind)

Needs docker, kind and kubectl. These are the commands that were run to verify this directory.

```bash
docker build -t fabguard-ai:kind .                         # the full image: the UI
docker build --target slim -t fabguard-ai:kind-slim .      # the slim image: API, worker, migration Job
kind create cluster --name fabguard-k8s
kind load docker-image fabguard-ai:kind fabguard-ai:kind-slim --name fabguard-k8s
deploy/k8s/hack/deploy.sh overlays/local     # config and database, then the migration and roles Jobs, then the Deployments

kubectl -n fabguard port-forward svc/fabguard-api 8000:8000 &     # pick any free local port
curl localhost:8000/livez; curl localhost:8000/readyz; curl localhost:8000/metrics | head
kubectl -n fabguard port-forward svc/fabguard-ui 8501:8501 &      # Streamlit
```

`deploy/k8s/hack/validate.sh` renders the kustomizations and validates them with kubeconform
(Kubernetes 1.34 schemas) without needing a cluster. It also fails when a namespaced object renders
without a namespace, which kubeconform cannot see (that is how the production overlay once put its
Ingress and NetworkPolicies in `default`). Its last step runs Trivy's Kubernetes policies over the
manifests as written and fails on a HIGH or CRITICAL finding, for example a container that lost
`readOnlyRootFilesystem` (tried on a copy: it failed with KSV-0014).

**Two images.** The API, the worker and the migration Job (with their wait-for-database init
containers) run the Dockerfile's `slim` target; the UI runs the full `runtime` image, the only one
with Streamlit and the model libraries. The base names them `ghcr.io/suhas-123-cell/fabguard-ai`
and `ghcr.io/suhas-123-cell/fabguard-ai-slim`. The second name is only a handle: no such repository
exists, the release publishes the slim image in the same repository, and each overlay maps both
names (`images:` in its `kustomization.yaml`).

### Exercise the whole pipeline

The image contains neither the trained model nor the recordings (`runs/` and `data/` are not
build inputs). Copy what you need into the cluster, replay a recording through the real API, and let
the worker investigate it:

```bash
deploy/k8s/hack/load-assets.sh runs/uored-v5-seed17/model.joblib data/raw/csv/I_1_1.csv
kubectl -n fabguard exec deploy/fabguard-ui -- fabguard-replay uored-ea1d6c921bbd8312 --submit
```

The example tokens are in `base/secrets.example.env`. The worker investigates the new incident on
its own. Read it with the analyst token until `reports` is not empty, then approve it with the
reviewer token. The UI cannot do this here: it does not hold the reviewer token and
`FABGUARD_UI_ALLOW_APPROVE` is not set, so it shows no Approve button.

```bash
kubectl -n fabguard port-forward svc/fabguard-api 8000:8000 &
API=http://127.0.0.1:8000
tok() { kubectl -n fabguard get secret fabguard-runtime -o jsonpath="{.data.$1}" | base64 -d; }
ID=<the incident id printed by fabguard-replay>
curl -sS $API/v1/incidents/$ID -H "Authorization: Bearer $(tok FABGUARD_ANALYST_TOKEN)" | jq '.reports[] | {revision, status}'
curl -sS -X POST $API/v1/incidents/$ID/approve \
  -H "Authorization: Bearer $(tok FABGUARD_REVIEWER_TOKEN)" \
  -H "Idempotency-Key: k8s-approve-0001" -H "Content-Type: application/json" \
  -d '{"report_revision": 1, "action": "create_internal_ticket"}'
```

## Who touches which volume

Derived by reading `replay.py`, `storage.py`, `worker.py`, `api.py` and `app.py`:

| Volume (PVC) | Mount | ui | api | worker | Why |
|---|---|---|---|---|---|
| `fabguard-artifacts` | `/var/lib/fabguard/artifacts` | read-write | read-only | read-only | The UI replay writes evidence JSON and registers it; the API re-hashes it on ingest and the worker reads it to investigate. Content-addressed under `objects/`, sha256 verified on every read. |
| `fabguard-model` | `/var/lib/fabguard/model` | read-only | no | no | Only the replay loads `model.joblib`, and it refuses a model without its `.sha256` sidecar. To check it against a digest that is not beside the file, add `FABGUARD_MODEL_SHA256=<64 hex characters>` to `base/config/fabguard.env` (or an overlay literal); the UI then ignores the sidecar. The UI mounts this volume read-only. Leave the key out when unpinned (an empty value is treated as unset). On kind the variable was absent from the UI pod without the key and present with it; a replay against a pinned model was not run. |
| `fabguard-recordings` | `/app/data` | read-only | no | no | The manifest names recordings as `data/raw/csv/*.csv`; only the replay reads them. |

Limitations, stated plainly:

- `fabguard-artifacts` is `ReadWriteOnce` in the base. That works on kind and on any single node,
  because three pods share it. On a multi-node cluster those pods can land on different nodes, which
  needs `ReadWriteMany` (the production overlay switches to a class named `efs-sc`) or an object
  store, which the code does not support: artifacts are plain files.
- The model and recordings are uploaded by hand (`load-assets.sh`); nothing here trains or fetches
  them. Without them the UI's replay tab reports the model as missing; the API and worker are
  unaffected, and events can still arrive from any producer that registered an artifact.
- Uploading a recording copies it through the API server (`kubectl exec`). Fine for a few 14 MB CSVs,
  wrong for the full 1.8 GB set.

## Probes

| Workload | startup / liveness | readiness |
|---|---|---|
| api | `GET /livez` (no database) | `GET /readyz` (database) |
| ui | `GET /_stcore/health` | same |
| worker | `GET /livez` on 9100 (liveness, startup, readiness) | same |
| postgres | `pg_isready` | same |

The worker has no request port. It serves `/metrics` and `/livez` on 9100 from a thread in the same
process. `/livez` answers 503 when the polling loop has not completed a poll or a graph-node
boundary for 180 seconds (with the default settings), so a wedged loop gets the pod restarted, and
the readiness probe uses the same endpoint, so a stalled worker also reads NotReady. The CI kind
job (`k8s.yml`) deploys with these probes: `hack/deploy.sh` waits for the worker rollout, which
completes only once `/livez` has answered 200 to the startup and readiness probes. The restart
itself has not been seen on a cluster, because no test wedges the loop: the 503 after 180 seconds
is covered by unit tests, and the liveness probe acting on it is standard Kubernetes behaviour that
was not exercised here. The heartbeat also beats
when a poll fails with an infrastructure error, so `/livez` does not report a database outage (see
"After a database outage" below). `fabguard_deliveries_pending` not draining remains the alert-side
backstop.

## Security posture

- Namespace enforces Pod Security `restricted` (checked: a pod without the restricted fields is
  rejected by the API server).
- Every container: `runAsNonRoot`, uid 10001 (postgres: its own uid 999), `allowPrivilegeEscalation:
  false`, `readOnlyRootFilesystem: true` (writes go to `emptyDir` on `/tmp`, or to the PVCs),
  `drop: [ALL]`, seccomp `RuntimeDefault`. Checked in a running pod: `CapEff` all zero,
  `NoNewPrivs 1`, `Seccomp 2`, writes to `/app` rejected.
- Every `emptyDir` has a `sizeLimit` (64Mi for `/tmp`, 128Mi for the UI: the sizes Compose gives
  the same paths) and every container has `ephemeral-storage` requests and limits, so the kubelet
  evicts a pod that fills its scratch space or its log allowance before it fills the node's disk.
  Rendered and schema-validated, and the install runs with them; no test fills a volume.
- The ServiceAccount has no permissions and no token is mounted.
- Least privilege per workload: the API holds the three role tokens and the database URL; the worker
  holds the database URLs and the LLM key and no token; the UI holds the producer and analyst tokens
  and the database URL, and not the reviewer token (an unauthenticated UI must not be able to approve).
- **Least privilege in the database.** Four logins. The owner (`fabguard`, a superuser in the bundled
  PostgreSQL) is used by two Jobs only: `fabguard-init` creates the tables, then `fabguard-roles`
  (`base/roles-job.yaml`: `psql` from the pinned pgvector image running `base/config/runtime_role.sql`)
  creates or refreshes three data-only roles and grants each exactly the table privileges its process
  needs (the file lists them): `fabguard_app` for the API (the only role that can insert approvals and
  tickets; nobody can update or delete them), `fabguard_worker` for the worker (pipeline tables and
  LangGraph checkpoints, read-only on approvals and tickets) and `fabguard_ui` for the UI (it only
  registers evidence artifacts). Each Deployment reads only its own URL from `fabguard-runtime`:
  `FABGUARD_DATABASE_URL` (api), `FABGUARD_WORKER_DATABASE_URL` and
  `FABGUARD_WORKER_CHECKPOINT_DATABASE_URL` (worker), `FABGUARD_UI_DATABASE_URL` (ui); the owner's
  URLs and `FABGUARD_OWNER_DB_*` are read by the two Jobs only. The roles Job passes the owner login
  to `psql` as `PGHOST`, `PGUSER`, `PGPASSWORD` and `PGDATABASE` and the script reads the role names
  and passwords itself from the environment, so no password is on a command line. Each role is still
  shared by every replica of its Deployment. `hack/deploy.sh` runs the two Jobs in order and waits
  for each before rolling the Deployments; a bare `kubectl apply -k` starts both at once and the
  roles Job waits for the schema first. The passwords are re-applied by every `deploy.sh` run, so
  rotating one means editing the Secret, deploying and restarting the Deployments. Upgrading a
  cluster that ran the single shared `fabguard_app` role: the roles Job narrows `fabguard_app` to the
  API's privileges, so the previous worker and UI pods (still logging in as it) fail until
  `deploy.sh` rolls them a minute later (that upgrade path was not run). What was run on this
  revision: the SQL against PostgreSQL 16 in Docker and the Compose smoke test (see
  `docs/DEVOPS.md`); and `k8s.yml` on a GitHub runner (the latest run is under "Last verified" in
  `docs/DEVOPS.md`), which ran the `deploy.sh` ordering on kind (`fabguard-init`, then `fabguard-roles`, then the Deployments)
  and passed its step that checks each Deployment's role (not a superuser, drop, alter and delete
  refused, approvals and tickets insert-only and API-only). That role check runs on the GitHub
  runner only. The production overlay needs the same four logins in its
  external Secret.
- `enableServiceLinks: false` on every pod. Otherwise Kubernetes injects `FABGUARD_API_PORT=tcp://...`
  and similar variables for each Service into the `FABGUARD_` prefix the settings classes read.
- `base/secrets.example.env` holds public placeholders so the local overlay boots. It is not a
  secret and must never be reused. The production overlay deletes that Secret.

## NetworkPolicy

Default deny in both directions, then: every pod to cluster DNS; ui to api:8000; api, worker, ui and
the two migration-component Jobs (`fabguard-init`, `fabguard-roles`) to postgres:5432; the `monitoring` namespace to api:8000 and worker:9100. In kind
(kindnet enforces NetworkPolicy) a probe matrix produced exactly that: a pod in another namespace
could reach none of api, postgres or worker; a pod labelled as `ui` reached api and postgres but not
the worker or the internet; a pod labelled as `worker` reached only postgres; a pod in `monitoring`
reached api and worker but not postgres. The matrix was read after each probe pod had been running
for a few seconds. kindnet programs a new pod's rules shortly after the pod starts, and in that
window a pod that a policy selects can still connect out: a `ui`-labelled pod reached `1.1.1.1:443`
in its first second and timed out from the fifth second on. That window is a property of the CNI,
not of these manifests, and other CNIs differ. On a CNI that does not implement NetworkPolicy the
objects are accepted and do nothing.

## Behaviour worth knowing

- **Start-up ordering.** The migration Job and the worker each run a `wait-for-db` init container
  (`base/config/wait_for_db.py`, psycopg only). The worker waits until the reference corpus is
  indexed and migration 006's column (`event_deliveries.infrastructure_releases`) exists, i.e. until
  `fabguard-init` finished on this image; a database with an older schema is not taken for ready
  (checked against a throwaway PostgreSQL: with and without the column, and as a read-only role). The API needs no ordering: `/readyz` keeps it out of
  the Service until the schema exists.
- **Jobs are immutable.** `kubectl apply` of a changed `fabguard-init` fails with "field is
  immutable", yet the same apply still rolls the Deployments to the new image: new code against a
  schema nobody migrated. That is why installs and upgrades go through `hack/deploy.sh` (see
  "Upgrades"); a bare `kubectl apply -k` is fine only for the first install.
- **Secret changes do not roll pods.** The Secret has a stable name so overlays can replace it. Run
  `kubectl -n fabguard rollout restart deployment` after changing a value. (ConfigMap changes do roll
  pods: that name carries a content hash.)
- **Worker shutdown.** The worker handles SIGTERM: it stops claiming work and finishes or releases
  the investigation in flight. `terminationGracePeriodSeconds: 60` exceeds
  `FABGUARD_WORKER_SHUTDOWN_GRACE_SECONDS` (20) plus `FABGUARD_LLM_TIMEOUT_SECONDS` (25).
- **One worker replica, rolled with a surge.** Claiming uses `FOR UPDATE SKIP LOCKED` plus a lease
  and a per-incident advisory lock, so two workers cannot take the same delivery. The Deployment
  therefore rolls with `maxUnavailable: 0, maxSurge: 1`: the new worker must be Ready before the old
  one stops, and a bad image (checked with a nonexistent tag) leaves the old worker running. More
  replicas are safe in principle; that has not been load-tested, so the manifests do not ask for it.
  On a multi-node cluster the surge pod needs the artifacts volume to be `ReadWriteMany`.
- **HPA** needs metrics-server. kind does not ship it. With it installed (v0.9.1, `--kubelet-insecure-tls`),
  sustained load on `/readyz` raised the API from 1 to 2 replicas.
- **The UI has no authentication.** Do not publish it. The production overlay exposes only `/v1`.

## Rolling updates and upgrades

**API rollouts.** The Deployment uses `maxUnavailable: 0, maxSurge: 1`, but that alone dropped
requests: the old pod got SIGTERM while kube-proxy still routed to it. Each API pod now sleeps 8 s in
`preStop` (the `sleep` action needs Kubernetes 1.30 or newer), uvicorn drains in-flight requests for
up to 20 s (`--timeout-graceful-shutdown`), and the grace period is 45 s. `hack/rollout-test.sh`
measures it: a pod in the cluster calls `/readyz` about 50 times a second while the Deployment is
restarted. On kind (Kubernetes 1.34) the run without the `preStop` sleep returned 1853 x 200 and 11
connection errors; with it, 2608 and 2991 x 200 and no error, and a full upgrade with a new image tag
under the same load also dropped nothing. The result depends on the cluster's endpoint propagation
time, so the 8 s is a measured-on-kind default, not a guarantee for a large cluster or a slow
ingress controller.

**Upgrades.** `hack/deploy.sh <overlay>` applies everything except the two Jobs and the
Deployments, deletes the previous `fabguard-init` Job, creates it again with the new image and waits
for it to complete, does the same for `fabguard-roles` (which needs the tables), and only then applies
the Deployments and waits for each rollout. If either Job fails the Deployments are not touched
(checked with a nonexistent image and the single migration Job: the Job never completed, the script
stopped, the Deployments stayed on the previous image; the two-Job loop's success path ran on kind in CI (`k8s.yml`), its failure path was not run with two Jobs). `IMAGE=<ref>` replaces the UI's
image and `SLIM_IMAGE=<ref>` the image of every other FabGuard container in the render, which is how
CI exercises the upgrade path (it checks that each workload moved to the right one). With only
`IMAGE` set, every container gets it: the full image can do every job.
The old pods keep serving against the migrated schema until they are replaced, so a migration must
stay backward compatible with the previous release (none of the six current ones drops or renames
anything; this is a convention, nothing enforces it). Nothing rolls the schema back:
`kubectl rollout undo` reverts a Deployment, not the database.

**After a database outage.** The worker retries in its own process while the database is away, and
claims work again within about 12 s of its return. `hack/outage-test.sh` checks that on a running
install, and the CI kind job runs it: PostgreSQL is scaled to 0 for a minute and back, and the
worker must log that it is retrying, reach the database within 60 s of its return, and still be
the same container with the same restart count. Only after five minutes of nothing but
infrastructure errors does it exit 1, and then the kubelet restarts it with crash back-off (10 s
doubling to 5 minutes): after an outage that long it can stay in `CrashLoopBackOff` for minutes
after PostgreSQL is back, and `kubectl -n fabguard delete pod -l app.kubernetes.io/component=worker`
brings it back at once. The pod reads Ready throughout, because the probes only track the poll
loop, and a loop that keeps retrying is still moving.

## Monitoring example

The alert rules in `deploy/observability/prometheus/rules/fabguard.rules.yml` select
`job="fabguard-api"` and `job="fabguard-worker"`, and those job names exist only in the Compose
Prometheus. `examples/monitoring` is a Prometheus for the cluster that produces the same names:
it discovers pods in the `fabguard` namespace through a namespaced Role, keeps the ones whose
`app.kubernetes.io/component` is `api` or `worker`, reads port and path from the `prometheus.io/*`
annotations on the pod templates, and loads the repository's rules file
(`hack/monitoring.sh` turns that file into a ConfigMap, so there is one copy). The `monitoring`
namespace is the one the base NetworkPolicies already admit.

```bash
deploy/k8s/hack/monitoring.sh
kubectl -n monitoring port-forward svc/prometheus 9090:9090    # Status > Targets, Alerts
```

Only pods in phase `Running` are scrape targets. A pod that never started (an image that cannot be
pulled, a node that cannot schedule it) has no process to scrape; as a target it would read
`up == 0` and fire `FabGuardApiDown` or `FabGuardWorkerDown` during a stuck rollout while the old
pods still serve. A pod whose container starts and then crashes is `Running`, stays a target, and
does raise the alert.

`hack/monitoring-test.sh` checks that on a running install, and the CI kind job runs it: it
installs this example, points the api and worker Deployments at an image that does not exist, and
for 180 s (the Down alerts wait 120) requires that the old pods stay the only targets, that all
are up, and that neither Down alert is pending or firing; then it rolls the Deployments back.
With the phase filter removed the same script fails as soon as the stuck pods appear as targets.

**Limits:** no Alertmanager (alerts are visible in the Prometheus UI only, `Watchdog` included,
which always fires), no Grafana, no persistent volume (data lives in an `emptyDir` limited to
1Gi, with `--storage.tsdb.retention.size=512MB`), a single
replica, and the example is not part of any overlay. Only the two Down alerts were watched on a
cluster; the other 14 rules load from the same file the Compose stack tests.

**Nothing here alerts on a stuck rollout.** A new pod that cannot pull its image or cannot be
scheduled is not a scrape target, there is no kube-state-metrics, and the old pods keep serving,
so every rule stays quiet. (A new pod whose process starts but answers 503 on `/readyz` is a
target, and its 503s count towards `FabGuardReadinessFailing`.) The only detector of a stuck
rollout is `kubectl rollout status` inside `hack/deploy.sh`, which fails the deploy after its
timeout. Alerting on it needs kube-state-metrics and a rule on
`kube_deployment_status_replicas_unavailable`.

## PostgreSQL

`base/postgres.yaml` is a single-replica StatefulSet on a 5 Gi PVC (`pgvector/pgvector:pg16`, pinned
by digest). It survived pod deletion with its data. It is the demo database: production should use a
managed service (RDS or Aurora PostgreSQL with the `vector` extension; `migrations/001_runtime.sql`
runs `CREATE EXTENSION IF NOT EXISTS vector`). The production overlay deletes the StatefulSet, its
Service and its NetworkPolicy and points the workloads at `fabguard-runtime`, which must provide
`FABGUARD_DATABASE_URL`, `FABGUARD_WORKER_DATABASE_URL`, `FABGUARD_WORKER_CHECKPOINT_DATABASE_URL`
and `FABGUARD_UI_DATABASE_URL` (the three data-only roles'), the `FABGUARD_OWNER_*` URLs and
`FABGUARD_OWNER_DB_HOST`, `_USER`, `_PASSWORD` and `_NAME` (the owner's, for the two Jobs), and the
`FABGUARD_RUNTIME_DB_*`, `FABGUARD_WORKER_DB_*` and `FABGUARD_UI_DB_*` user and password pairs (for
the roles Job) for that database.

## Production overlay (sketch)

Renders, passes kubeconform, the namespace check and the policy scan in `hack/validate.sh`. It has
**not** been applied to a cluster. Every `REPLACE` marker is
a value this repository cannot know: the two image digests a release prints (the overlay pins
images by digest, not by tag, because a tag can be moved and the digest is what the release scanned
and attested), the EFS storage class, the database subnet
CIDR for the egress policy, the ingress host. It assumes an NGINX ingress controller and cert-manager
are already installed, and a Secret named `fabguard-runtime` created out of band (for example by
External Secrets from AWS Secrets Manager) with the keys listed in `base/secrets.example.env`,
including `FABGUARD_LLM_API_KEY` because the overlay selects a hosted LLM provider.
