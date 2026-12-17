#!/usr/bin/env bash
# Prove that a rollout stuck on an image that cannot be pulled raises no "down" alert. The example
# Prometheus is installed, the api and worker Deployments are pointed at an image that does not
# exist, and for longer than the Down alerts wait the script checks that the old pods are the only
# scrape targets, that they are up, and that FabGuardApiDown and FabGuardWorkerDown stay inactive.
# It needs a running install (deploy/k8s/hack/deploy.sh). The Deployments are rolled back on exit.
#
#   deploy/k8s/hack/monitoring-test.sh
#
# Environment: KUBECTL (default "kubectl"), NAMESPACE (default fabguard), WATCH_SECONDS (how long
# the stuck rollout is watched; default 180, the alerts wait 120).
set -euo pipefail

KUBECTL=${KUBECTL:-kubectl}
NAMESPACE=${NAMESPACE:-fabguard}
WATCH_SECONDS=${WATCH_SECONDS:-180}
BAD_IMAGE=registry.invalid/fabguard/no-such-image:0
PROMETHEUS=/api/v1/namespaces/monitoring/services/prometheus:web/proxy/api/v1
cd "$(dirname "$0")"

prometheus() { "$KUBECTL" get --raw "$PROMETHEUS/$1"; }

# job health pod, one line per active api or worker target.
targets() {
  prometheus 'targets?state=active' | jq -r '.data.activeTargets[]
    | select(.labels.job == "fabguard-api" or .labels.job == "fabguard-worker")
    | "\(.labels.job) \(.health) \(.labels.pod)"'
}

# Succeeds when each job has at least one target and every target is up.
targets_all_up() {
  local list
  list="$(targets)"
  grep -q '^fabguard-api up ' <<<"$list" && grep -q '^fabguard-worker up ' <<<"$list" \
    && ! grep -qv ' up ' <<<"$list"
}

down_alerts() {
  prometheus alerts | jq -r '.data.alerts[]
    | select(.labels.alertname == "FabGuardApiDown" or .labels.alertname == "FabGuardWorkerDown")
    | "\(.labels.alertname) is \(.state) for \(.labels.pod // .labels.instance)"'
}

pending_pods() {
  "$KUBECTL" -n "$NAMESPACE" get pods -l "app.kubernetes.io/component=$1" \
    --field-selector=status.phase=Pending -o name
}

has_pending_pod() { [[ -n "$(pending_pods "$1")" ]]; }

wait_until() {
  local description="$1" deadline=$((SECONDS + 180))
  shift
  until "$@" >/dev/null 2>&1; do
    ((SECONDS < deadline)) || { echo "timed out waiting for: $description" >&2; return 1; }
    sleep 3
  done
  echo "ok: $description"
}

rolled=0
restore() {
  if ((rolled)); then
    "$KUBECTL" -n "$NAMESPACE" rollout undo deployment/fabguard-api deployment/fabguard-worker >/dev/null
    "$KUBECTL" -n "$NAMESPACE" rollout status deployment/fabguard-api --timeout=180s
    "$KUBECTL" -n "$NAMESPACE" rollout status deployment/fabguard-worker --timeout=180s
  fi
}
trap restore EXIT

./monitoring.sh
wait_until "Prometheus scrapes the api and the worker, and every target is up" targets_all_up
before="$(targets | sort)"
echo "$before"

"$KUBECTL" -n "$NAMESPACE" set image deployment/fabguard-api "api=$BAD_IMAGE"
"$KUBECTL" -n "$NAMESPACE" set image deployment/fabguard-worker "worker=$BAD_IMAGE"
rolled=1
wait_until "the new api pod is stuck Pending" has_pending_pod api
wait_until "the new worker pod is stuck Pending" has_pending_pod worker
"$KUBECTL" -n "$NAMESPACE" get pods -l 'app.kubernetes.io/component in (api, worker)'

echo "watching the stuck rollout for ${WATCH_SECONDS}s"
deadline=$((SECONDS + WATCH_SECONDS))
while ((SECONDS < deadline)); do
  now="$(targets | sort)"
  if [[ "$now" != "$before" ]]; then
    echo "the scrape targets changed during the stuck rollout:" >&2
    diff <(echo "$before") <(echo "$now") >&2 || true
    exit 1
  fi
  alerts="$(down_alerts)"
  if [[ -n "$alerts" ]]; then
    echo "a Down alert is active while the old pods are serving:" >&2
    echo "$alerts" >&2
    exit 1
  fi
  sleep 10
done
if ! has_pending_pod api || ! has_pending_pod worker; then
  echo "the rollout did not stay stuck, so the watch proved nothing" >&2
  exit 1
fi
echo "ok: for ${WATCH_SECONDS}s the old pods stayed the only targets, all up, and no Down alert was pending or firing"
