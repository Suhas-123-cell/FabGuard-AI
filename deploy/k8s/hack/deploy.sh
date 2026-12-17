#!/usr/bin/env bash
# Install or upgrade FabGuard from a kustomize overlay, migrations first.
#
#   deploy/k8s/hack/deploy.sh [overlay]            # default: overlays/local
#   IMAGE=fabguard-ai:kind-next SLIM_IMAGE=fabguard-ai:kind-slim-next deploy/k8s/hack/deploy.sh overlays/local
#   IMAGE=ghcr.io/suhas-123-cell/fabguard-ai@sha256:<runtime digest> \
#     SLIM_IMAGE=ghcr.io/suhas-123-cell/fabguard-ai@sha256:<slim digest> deploy/k8s/hack/deploy.sh overlays/production
#
# Why not a plain `kubectl apply -k`? The migration Job is immutable: applying a new image over a
# finished Job fails with "field is immutable", yet the same apply still rolls the Deployments to the
# new image, so new code would run against a schema that was never migrated. This script orders it:
#
#   1. everything except the Jobs and the Deployments (config, Secret, storage, PostgreSQL, Services,
#      PDB, HPA, NetworkPolicies);
#   2. delete the previous Jobs and run them again one after the other, each waited for until it
#      completes: fabguard-init (migrations, new image), then fabguard-roles (the per-process database
#      roles and their grants, which are per table and so need the tables). Both are idempotent; if
#      one fails the Deployments are left on the old image and the script stops;
#   3. the Deployments, then wait for every rollout.
#
# IMAGE and SLIM_IMAGE (optional) replace the FabGuard images in the render. The UI runs the full
# image (IMAGE); the API, the worker and the migration Job run the slim one (SLIM_IMAGE). With only
# IMAGE set, every FabGuard container gets it: the full image can do every job, so that still works.
# Environment: KUBECTL (default "kubectl"), JOB_TIMEOUT (default 300s), ROLLOUT_TIMEOUT (default 300s).
# Needs kubectl and jq.
set -euo pipefail

KUBECTL=${KUBECTL:-kubectl}
JOB_TIMEOUT=${JOB_TIMEOUT:-300s}
ROLLOUT_TIMEOUT=${ROLLOUT_TIMEOUT:-300s}
IMAGE=${IMAGE:-}
SLIM_IMAGE=${SLIM_IMAGE:-$IMAGE}
# Order matters: the roles Job grants privileges on tables that fabguard-init creates.
JOB_NAMES=(fabguard-init fabguard-roles)

cd "$(dirname "$0")/.."
overlay=${1:-overlays/local}
[[ -f $overlay/kustomization.yaml ]] || { echo "not a kustomization: $overlay" >&2; exit 2; }
command -v jq >/dev/null || { echo "jq is required" >&2; exit 2; }

# `create --dry-run=client` turns the rendered YAML into a stream of JSON objects without contacting
# the cluster; jq collects them so subsets can be selected and replayed into `kubectl apply -f -`.
rendered="$("$KUBECTL" kustomize "$overlay" | "$KUBECTL" create --dry-run=client -f - -o json | jq -s '{items: .}')"

if [[ -n $IMAGE || -n $SLIM_IMAGE ]]; then
  # After rendering, both images are the same repository with different tags or digests, so the
  # workload decides which one a container gets: the UI is the only one that needs the full image.
  rendered="$(jq --arg image "$IMAGE" --arg slim "$SLIM_IMAGE" '
    def fabguard: type == "object" and (.image? | type == "string")
                  and (.image | test("(^|/)fabguard-ai([:@]|$)"));
    .items |= map(
      (if .metadata.labels["app.kubernetes.io/component"] == "ui" then $image else $slim end) as $new
      | if $new == "" then . else walk(if fabguard then .image = $new else . end) end)
    ' <<<"$rendered")"
fi

select_items() { jq -c "[.items[] | select($1)] | .[]" <<<"$rendered"; }

echo "== 1/3 configuration, storage, database and policies"
select_items '.kind != "Job" and .kind != "Deployment"' | "$KUBECTL" apply -f -

for JOB_NAME in "${JOB_NAMES[@]}"; do
  namespace="$(jq -r '[.items[] | select(.kind == "Job" and .metadata.name == "'"$JOB_NAME"'")][0].metadata.namespace // empty' <<<"$rendered")"
  if [[ -n $namespace ]]; then
    echo "== 2/3 Job $namespace/$JOB_NAME"
    "$KUBECTL" -n "$namespace" delete job "$JOB_NAME" --ignore-not-found --wait=true
    select_items '.kind == "Job" and .metadata.name == "'"$JOB_NAME"'"' | "$KUBECTL" apply -f -
    if ! "$KUBECTL" -n "$namespace" wait --for=condition=complete "job/$JOB_NAME" --timeout="$JOB_TIMEOUT"; then
      echo "Job $JOB_NAME did not complete; the Deployments were not touched. Logs:" >&2
      "$KUBECTL" -n "$namespace" logs "job/$JOB_NAME" --all-containers --tail=100 >&2 || true
      exit 1
    fi
  else
    echo "== 2/3 no Job $JOB_NAME in $overlay; skipping"
  fi
done

echo "== 3/3 deployments"
select_items '.kind == "Deployment"' | "$KUBECTL" apply -f -
jq -r '.items[] | select(.kind == "Deployment") | "\(.metadata.namespace) \(.metadata.name)"' <<<"$rendered" \
  | while read -r ns name; do
      "$KUBECTL" -n "$ns" rollout status "deployment/$name" --timeout="$ROLLOUT_TIMEOUT"
    done
echo "deployed $overlay${IMAGE:+ with image $IMAGE}${SLIM_IMAGE:+ (slim: $SLIM_IMAGE)}"
