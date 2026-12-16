#!/usr/bin/env bash
# Install the example Prometheus (deploy/k8s/examples/monitoring) next to a running FabGuard install.
#
#   deploy/k8s/hack/monitoring.sh                     # install or update
#   kubectl -n monitoring port-forward svc/prometheus 9090:9090   # then http://127.0.0.1:9090 (Status > Targets, Alerts)
#
# The alert rules are not copied into the example: this script turns the repository's own rules file,
# the one Compose mounts, into the ConfigMap the Prometheus pod reads, so there is one copy.
# Environment: KUBECTL (default "kubectl"), ROLLOUT_TIMEOUT (default 180s).
set -euo pipefail

KUBECTL=${KUBECTL:-kubectl}
ROLLOUT_TIMEOUT=${ROLLOUT_TIMEOUT:-180s}
cd "$(dirname "$0")/.."
rules=../observability/prometheus/rules/fabguard.rules.yml
[[ -f $rules ]] || { echo "rules file not found: $rules" >&2; exit 2; }

"$KUBECTL" apply -f examples/monitoring/namespace.yaml
"$KUBECTL" -n monitoring create configmap fabguard-prometheus-rules --from-file="$rules" \
  --dry-run=client -o yaml | "$KUBECTL" apply -f -
"$KUBECTL" apply -k examples/monitoring
# The config is a ConfigMap mounted with subPath, which does not update in place, and the rules are
# read at start: restart so an edited file takes effect.
"$KUBECTL" -n monitoring rollout restart deployment/prometheus
"$KUBECTL" -n monitoring rollout status deployment/prometheus --timeout="$ROLLOUT_TIMEOUT"
echo "Prometheus is up: kubectl -n monitoring port-forward svc/prometheus 9090:9090"
