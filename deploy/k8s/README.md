# FabGuard on Kubernetes

Plain kustomize (no Helm). One container image runs every process; the command is chosen per
workload.

```
base/                      namespace, config, example Secret, PostgreSQL, migration Job, api, worker, ui,
                           PVCs, PDB, HPA, NetworkPolicies
overlays/local/            kind / laptop: image built from the working tree, HPA 1..2
overlays/production/       sketch: release image, managed database, external Secret, RWX storage, ingress
hack/validate.sh           kustomize build + kubeconform for all three
hack/load-assets.sh        copy the trained model and raw recordings into the cluster's volumes
```

## Run it locally (kind)

Needs docker, kind and kubectl. These are the commands that were run to verify this directory.

```bash
docker build -t fabguard-ai:kind .
kind create cluster --name fabguard-k8s
kind load docker-image fabguard-ai:kind --name fabguard-k8s
kubectl apply -k deploy/k8s/overlays/local

kubectl -n fabguard wait --for=condition=complete job/fabguard-init --timeout=300s
kubectl -n fabguard rollout status statefulset/fabguard-postgres
kubectl -n fabguard rollout status deployment/fabguard-api deployment/fabguard-worker deployment/fabguard-ui

kubectl -n fabguard port-forward svc/fabguard-api 8000:8000 &     # pick any free local port
curl localhost:8000/livez; curl localhost:8000/readyz; curl localhost:8000/metrics | head
kubectl -n fabguard port-forward svc/fabguard-ui 8501:8501 &      # Streamlit
```

`deploy/k8s/hack/validate.sh` renders the three kustomizations and validates them with kubeconform
(Kubernetes 1.34 schemas) without needing a cluster.

### Exercise the whole pipeline

The image contains neither the trained model nor the recordings (`runs/` and `data/` are not
build inputs). Copy what you need into the cluster, replay a recording through the real API, and let
the worker investigate it:

```bash
deploy/k8s/hack/load-assets.sh runs/uored-v5-seed17/model.joblib data/raw/csv/I_1_1.csv
kubectl -n fabguard exec deploy/fabguard-ui -- fabguard-replay uored-ea1d6c921bbd8312 --submit
```

The example tokens are in `base/secrets.example.env`. The worker investigates the new incident on
its own; poll `GET /v1/incidents/<id>` with the analyst token until `state` is `review`, then
`POST /v1/incidents/<id>/approve` with the reviewer token (see the README for the request bodies).
The Streamlit UI does the same from a browser.

## Who touches which volume

Derived by reading `replay.py`, `storage.py`, `worker.py`, `api.py` and `app.py`:

| Volume (PVC) | Mount | ui | api | worker | Why |
|---|---|---|---|---|---|
| `fabguard-artifacts` | `/var/lib/fabguard/artifacts` | read-write | read-only | read-only | The UI replay writes evidence JSON and registers it; the API re-hashes it on ingest and the worker reads it to investigate. Content-addressed under `objects/`, sha256 verified on every read. |
| `fabguard-model` | `/var/lib/fabguard/model` | read-only | no | no | Only the replay loads `model.joblib`, and it refuses a model without its `.sha256` sidecar. |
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
| worker | `GET /livez` on 9100 (liveness, startup); `GET /metrics` (readiness) | same |
| postgres | `pg_isready` | same |

The worker has no request port. It serves `/metrics` and `/livez` on 9100 from a thread in the same
process. `/livez` answers 503 when the polling loop has not completed a poll or a graph-node
boundary for 180 seconds (with the default settings), so a wedged loop gets the pod restarted. The
earlier kind run, made when the probes only hit `/metrics`, showed a worker stalling for about 2.5
minutes after a Postgres restart before it exited and was restarted; the `/livez` probe path has
been rendered and schema-validated but was not re-run on a cluster. `fabguard_deliveries_pending`
not draining remains the alert-side backstop.

## Security posture

- Namespace enforces Pod Security `restricted` (checked: a pod without the restricted fields is
  rejected by the API server).
- Every container: `runAsNonRoot`, uid 10001 (postgres: its own uid 999), `allowPrivilegeEscalation:
  false`, `readOnlyRootFilesystem: true` (writes go to `emptyDir` on `/tmp`, or to the PVCs),
  `drop: [ALL]`, seccomp `RuntimeDefault`. Checked in a running pod: `CapEff` all zero,
  `NoNewPrivs 1`, `Seccomp 2`, writes to `/app` rejected.
- The ServiceAccount has no permissions and no token is mounted.
- The worker receives only the database URLs and the LLM key; the role tokens go to the API and the UI.
- `base/secrets.example.env` holds public placeholders so the local overlay boots. It is not a
  secret and must never be reused. The production overlay deletes that Secret.

## NetworkPolicy

Default deny in both directions, then: every pod to cluster DNS; ui to api:8000; api, worker, ui and
the migration Job to postgres:5432; the `monitoring` namespace to api:8000 and worker:9100. In kind
(kindnet enforces NetworkPolicy) a probe matrix produced exactly that: a pod in another namespace
could reach none of api, postgres or worker; a pod labelled as `ui` reached api and postgres but not
the worker or the internet; a pod labelled as `worker` reached only postgres; a pod in `monitoring`
reached api and worker but not postgres. On a CNI that does not implement NetworkPolicy the objects
are accepted and do nothing.

## Behaviour worth knowing

- **Start-up ordering.** The migration Job and the worker each run a `wait-for-db` init container
  (`base/config/wait_for_db.py`, psycopg only). The worker waits until the reference corpus is
  indexed, i.e. until `fabguard-init` finished. The API needs no ordering: `/readyz` keeps it out of
  the Service until the schema exists.
- **Jobs are immutable.** `kubectl apply` of a changed `fabguard-init` fails with "field is
  immutable". Delete it first: `kubectl -n fabguard delete job fabguard-init`, then apply again. The
  init steps are idempotent, as in compose.
- **Secret changes do not roll pods.** The Secret has a stable name so overlays can replace it. Run
  `kubectl -n fabguard rollout restart deployment` after changing a value. (ConfigMap changes do roll
  pods: that name carries a content hash.)
- **Worker shutdown.** The worker handles SIGTERM: it stops claiming work and finishes or releases
  the investigation in flight. `terminationGracePeriodSeconds: 60` exceeds
  `FABGUARD_WORKER_SHUTDOWN_GRACE_SECONDS` (20) plus `FABGUARD_LLM_TIMEOUT_SECONDS` (25).
- **One worker replica.** Claiming uses `FOR UPDATE SKIP LOCKED` plus a lease, so more replicas are
  safe in principle; that has not been load-tested, so the manifests do not ask for it.
- **HPA** needs metrics-server. kind does not ship it. With it installed (v0.9.1, `--kubelet-insecure-tls`),
  sustained load on `/readyz` raised the API from 1 to 2 replicas.
- **The UI has no authentication.** Do not publish it. The production overlay exposes only `/v1`.

## PostgreSQL

`base/postgres.yaml` is a single-replica StatefulSet on a 5 Gi PVC (`pgvector/pgvector:pg16`, pinned
by digest). It survived pod deletion with its data. It is the demo database: production should use a
managed service (RDS or Aurora PostgreSQL with the `vector` extension; `migrations/001_runtime.sql`
runs `CREATE EXTENSION IF NOT EXISTS vector`). The production overlay deletes the StatefulSet, its
Service and its NetworkPolicy and points the workloads at `fabguard-runtime`, which must provide
`FABGUARD_DATABASE_URL` and `FABGUARD_CHECKPOINT_DATABASE_URL` for that database.

## Production overlay (sketch)

Renders and passes kubeconform. It has **not** been applied to a cluster. Every `REPLACE` marker is
a value this repository cannot know: the release tag, the EFS storage class, the database subnet
CIDR for the egress policy, the ingress host. It assumes an NGINX ingress controller and cert-manager
are already installed, and a Secret named `fabguard-runtime` created out of band (for example by
External Secrets from AWS Secrets Manager) with the keys listed in `base/secrets.example.env`,
including `FABGUARD_LLM_API_KEY` because the overlay selects a hosted LLM provider.
