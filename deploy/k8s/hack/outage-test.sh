#!/usr/bin/env bash
# Prove that the worker rides out a database outage without a restart. PostgreSQL is scaled to 0
# for OUTAGE_SECONDS and back. The worker must log that it is retrying in its process, then that
# it reached the database again within 60 s of PostgreSQL being ready, and it must still be the
# same pod and container with the same restart count. It needs a running install
# (deploy/k8s/hack/deploy.sh).
#
#   deploy/k8s/hack/outage-test.sh
#
# Environment: KUBECTL (default "kubectl"), NAMESPACE (default fabguard), OUTAGE_SECONDS (default
# 60; the worker exits by design after 300 s of nothing but infrastructure errors).
set -euo pipefail

KUBECTL=${KUBECTL:-kubectl}
NAMESPACE=${NAMESPACE:-fabguard}
OUTAGE_SECONDS=${OUTAGE_SECONDS:-60}
SELECTOR=app.kubernetes.io/component=worker

worker() {  # the worker pod's name, container restart count and container id
  "$KUBECTL" -n "$NAMESPACE" get pods -l "$SELECTOR" --field-selector=status.phase=Running \
    -o jsonpath='{range .items[*]}{.metadata.name} {.status.containerStatuses[0].restartCount} {.status.containerStatuses[0].containerID}{"\n"}{end}'
}

# worker_logged TEXT: the worker pod logged TEXT since the outage began.
worker_logged() {
  local logs
  logs="$("$KUBECTL" -n "$NAMESPACE" logs "$pod" -c worker --since-time="$started")"
  grep -q "$1" <<<"$logs"
}

restored=1
restore() {
  ((restored)) || "$KUBECTL" -n "$NAMESPACE" scale statefulset/fabguard-postgres --replicas=1 >/dev/null
}
trap restore EXIT

before="$(worker)"
[[ "$(wc -l <<<"$before" | tr -d ' ')" = 1 && -n "$before" ]] \
  || { echo "expected exactly one running worker pod, got: $before" >&2; exit 1; }
pod="${before%% *}"
echo "worker before the outage: $before"

restored=0
started="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
"$KUBECTL" -n "$NAMESPACE" scale statefulset/fabguard-postgres --replicas=0
"$KUBECTL" -n "$NAMESPACE" wait --for=delete pod/fabguard-postgres-0 --timeout=120s
echo "PostgreSQL is gone; holding the outage for ${OUTAGE_SECONDS}s"
sleep "$OUTAGE_SECONDS"
worker_logged 'infrastructure unreachable; retrying in this process' \
  || { echo "the worker did not log that it was retrying: was the database really unreachable?" >&2; exit 1; }
echo "ok: the worker logged that it is retrying in its process"

"$KUBECTL" -n "$NAMESPACE" scale statefulset/fabguard-postgres --replicas=1
"$KUBECTL" -n "$NAMESPACE" rollout status statefulset/fabguard-postgres --timeout=180s
restored=1
back_at=$SECONDS

deadline=$((SECONDS + 60))
until worker_logged 'infrastructure reachable again'; do
  ((SECONDS < deadline)) || { echo "the worker did not reach the database within 60 s of its return" >&2; exit 1; }
  sleep 2
done
echo "ok: the worker reached the database again $((SECONDS - back_at))s after PostgreSQL was ready"

after="$(worker)"
echo "worker after the outage:  $after"
[[ "$after" = "$before" ]] \
  || { echo "the worker pod or container changed: it was restarted by a ${OUTAGE_SECONDS}s outage" >&2; exit 1; }
echo "ok: same pod, same container, restart count unchanged"
