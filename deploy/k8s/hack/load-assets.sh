#!/usr/bin/env bash
# Copy the trained model and raw recordings into the cluster's PVCs, which the image deliberately
# does not contain (runs/ and data/ are gitignored and data/ is 1.8 GB).
#
#   deploy/k8s/hack/load-assets.sh runs/uored-v5-seed17/model.joblib data/raw/csv/H_1_0.csv ...
#
# The first argument is the model (its .sha256 sidecar is uploaded with it). The rest are
# recordings, which must live under data/ because the manifest names them as data/raw/csv/<file>
# relative to the working directory. Upload only the recordings you intend to replay.
#
# Environment: KUBECTL (default "kubectl"), NAMESPACE (default fabguard).
set -euo pipefail

KUBECTL=${KUBECTL:-kubectl}
NAMESPACE=${NAMESPACE:-fabguard}
POD=fabguard-asset-loader

[[ $# -ge 1 ]] || { sed -n '2,13p' "$0" >&2; exit 2; }
model=$1; shift
[[ -f $model ]] || { echo "model not found: $model" >&2; exit 1; }
for file in "$@"; do
  [[ -f $file && $file == data/* ]] || { echo "recording must be an existing file under data/: $file" >&2; exit 1; }
done

# replay.py refuses a model without its digest sidecar (written next to it by training), so both
# are required; check them against each other before uploading anything.
[[ -f $model.sha256 ]] || { echo "missing digest sidecar: $model.sha256" >&2; exit 1; }
expected=$(awk '{print $1}' "$model.sha256")
actual=$(shasum -a 256 "$model" | awk '{print $1}')
[[ $expected == "$actual" ]] || { echo "model sha256 does not match $model.sha256" >&2; exit 1; }
echo "model sha256 verified against $model.sha256"

image=$($KUBECTL -n "$NAMESPACE" get deployment fabguard-ui -o jsonpath='{.spec.template.spec.containers[0].image}')
cleanup() { $KUBECTL -n "$NAMESPACE" delete pod "$POD" --ignore-not-found --wait="${1:-false}" >/dev/null; }
trap cleanup EXIT
cleanup true   # a leftover pod from an interrupted run must be gone before it is recreated

# Same restrictions as every other pod in the namespace (it is enforced `restricted`).
$KUBECTL -n "$NAMESPACE" apply -f - <<YAML >/dev/null
apiVersion: v1
kind: Pod
metadata:
  name: $POD
  labels: {app.kubernetes.io/name: fabguard, app.kubernetes.io/component: asset-loader}
spec:
  automountServiceAccountToken: false
  restartPolicy: Never
  securityContext:
    runAsNonRoot: true
    runAsUser: 10001
    runAsGroup: 10001
    fsGroup: 10001
    seccompProfile: {type: RuntimeDefault}
  containers:
    - name: loader
      image: $image
      command: ["sleep", "3600"]
      resources: {requests: {cpu: 10m, memory: 32Mi}, limits: {memory: 128Mi}}
      securityContext:
        allowPrivilegeEscalation: false
        readOnlyRootFilesystem: true
        capabilities: {drop: ["ALL"]}
      volumeMounts:
        - {name: model, mountPath: /model}
        - {name: recordings, mountPath: /app/data}
  volumes:
    - {name: model, persistentVolumeClaim: {claimName: fabguard-model}}
    - {name: recordings, persistentVolumeClaim: {claimName: fabguard-recordings}}
YAML
$KUBECTL -n "$NAMESPACE" wait --for=condition=Ready "pod/$POD" --timeout=180s >/dev/null

upload() { # local path, remote path
  $KUBECTL -n "$NAMESPACE" exec -i "$POD" -- sh -c 'mkdir -p "$(dirname "$1")" && cat > "$1"' _ "$2" < "$1"
  echo "uploaded $1 -> $2 ($(wc -c < "$1" | tr -d ' ') bytes)"
}
upload "$model" /model/model.joblib
upload "$model.sha256" /model/model.joblib.sha256
for file in "$@"; do
  upload "$file" "/app/$file"
done
$KUBECTL -n "$NAMESPACE" exec "$POD" -- sha256sum /model/model.joblib
