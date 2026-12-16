#!/usr/bin/env bash
# Install or upgrade FabGuard from a kustomize overlay, migrations first.
#
#   deploy/k8s/hack/deploy.sh [overlay]            # default: overlays/local
#   IMAGE=fabguard-ai:kind-next deploy/k8s/hack/deploy.sh overlays/local
#   IMAGE=ghcr.io/suhas-123-cell/fabguard-ai:v0.2.0 deploy/k8s/hack/deploy.sh overlays/production
#
# Why not a plain `kubectl apply -k`? The migration Job is immutable: applying a new image over a
# finished Job fails with "field is immutable", yet the same apply still rolls the Deployments to the
# new image, so new code would run against a schema that was never migrated. This script orders it:
#
#   1. everything except the Job and the Deployments (config, Secret, storage, PostgreSQL, Services,
#      PDB, HPA, NetworkPolicies);
#   2. delete the previous migration Job, create it again with the new image, wait for it to complete
#      (it is idempotent; if it fails the Deployments are left on the old image and the script stops);
#   3. the Deployments, then wait for every rollout.
#
# IMAGE (optional) replaces the image of every FabGuard container and init container in the render.
# Environment: KUBECTL (default "kubectl"), JOB_TIMEOUT (default 300s), ROLLOUT_TIMEOUT (default 300s).
# Needs kubectl and jq.
set -euo pipefail

KUBECTL=${KUBECTL:-kubectl}
JOB_TIMEOUT=${JOB_TIMEOUT:-300s}
ROLLOUT_TIMEOUT=${ROLLOUT_TIMEOUT:-300s}
IMAGE=${IMAGE:-}
JOB_NAME=fabguard-init

cd "$(dirname "$0")/.."
overlay=${1:-overlays/local}
[[ -f $overlay/kustomization.yaml ]] || { echo "not a kustomization: $overlay" >&2; exit 2; }
command -v jq >/dev/null || { echo "jq is required" >&2; exit 2; }

# `create --dry-run=client` turns the rendered YAML into a stream of JSON objects without contacting
# the cluster; jq collects them so subsets can be selected and replayed into `kubectl apply -f -`.
rendered="$("$KUBECTL" kustomize "$overlay" | "$KUBECTL" create --dry-run=client -f - -o json | jq -s '{items: .}')"

if [[ -n $IMAGE ]]; then
  rendered="$(jq --arg image "$IMAGE" '
    walk(if type == "object" and (.image? | type == "string")
              and (.image | test("(^|/)fabguard-ai([:@]|$)"))
         then .image = $image else . end)' <<<"$rendered")"
fi

select_items() { jq -c "[.items[] | select($1)] | .[]" <<<"$rendered"; }

echo "== 1/3 configuration, storage, database and policies"
select_items '.kind != "Job" and .kind != "Deployment"' | "$KUBECTL" apply -f -

namespace="$(jq -r '[.items[] | select(.kind == "Job" and .metadata.name == "'"$JOB_NAME"'")][0].metadata.namespace // empty' <<<"$rendered")"
if [[ -n $namespace ]]; then
  echo "== 2/3 migration Job $namespace/$JOB_NAME"
  "$KUBECTL" -n "$namespace" delete job "$JOB_NAME" --ignore-not-found --wait=true
  select_items '.kind == "Job"' | "$KUBECTL" apply -f -
  if ! "$KUBECTL" -n "$namespace" wait --for=condition=complete "job/$JOB_NAME" --timeout="$JOB_TIMEOUT"; then
    echo "migration Job did not complete; the Deployments were not touched. Logs:" >&2
    "$KUBECTL" -n "$namespace" logs "job/$JOB_NAME" --all-containers --tail=100 >&2 || true
    exit 1
  fi
else
  echo "== 2/3 no migration Job in $overlay; skipping"
fi

echo "== 3/3 deployments"
select_items '.kind == "Deployment"' | "$KUBECTL" apply -f -
jq -r '.items[] | select(.kind == "Deployment") | "\(.metadata.namespace) \(.metadata.name)"' <<<"$rendered" \
  | while read -r ns name; do
      "$KUBECTL" -n "$ns" rollout status "deployment/$name" --timeout="$ROLLOUT_TIMEOUT"
    done
echo "deployed $overlay${IMAGE:+ with image $IMAGE}"
