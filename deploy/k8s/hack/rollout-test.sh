#!/usr/bin/env bash
# Prove that restarting the API drops no requests. A pod inside the cluster calls the API Service
# about 50 times a second while the Deployment is restarted; the script fails if a single call
# fails. It needs a running install (deploy/k8s/hack/deploy.sh) and the image already on the nodes.
#
#   deploy/k8s/hack/rollout-test.sh
#
# Environment: KUBECTL (default "kubectl"), NAMESPACE (default fabguard), IMAGE (the image the
# poller runs; default: the image of the api Deployment), DURATION (seconds, default 60).
set -euo pipefail

KUBECTL=${KUBECTL:-kubectl}
NAMESPACE=${NAMESPACE:-fabguard}
DURATION=${DURATION:-60}
POD=fabguard-rollout-probe
IMAGE=${IMAGE:-$("$KUBECTL" -n "$NAMESPACE" get deployment fabguard-api \
  -o jsonpath='{.spec.template.spec.containers[0].image}')}

cleanup() { "$KUBECTL" -n "$NAMESPACE" delete pod "$POD" --ignore-not-found --wait=false >/dev/null; }
trap cleanup EXIT
cleanup

# Labelled as the UI so the default-deny NetworkPolicies let it reach the API; it meets the
# restricted Pod Security profile the namespace enforces.
"$KUBECTL" -n "$NAMESPACE" apply -f - <<MANIFEST
apiVersion: v1
kind: Pod
metadata:
  name: $POD
  labels:
    app.kubernetes.io/name: fabguard
    app.kubernetes.io/component: ui
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  enableServiceLinks: false
  securityContext: {runAsNonRoot: true, runAsUser: 10001, seccompProfile: {type: RuntimeDefault}}
  containers:
    - name: probe
      image: $IMAGE
      command: ["python", "-c"]
      args:
        - |
          import collections, time, urllib.request
          counts, end = collections.Counter(), time.time() + $DURATION
          while time.time() < end:
              try:
                  counts[str(urllib.request.urlopen("http://fabguard-api:8000/readyz", timeout=2).status)] += 1
              except Exception as error:
                  counts[type(error).__name__] += 1
              time.sleep(0.02)
          print("RESULT", dict(counts), flush=True)
      securityContext: {allowPrivilegeEscalation: false, capabilities: {drop: [ALL]}, readOnlyRootFilesystem: true}
MANIFEST

"$KUBECTL" -n "$NAMESPACE" wait --for=condition=Ready "pod/$POD" --timeout=120s
sleep 5
"$KUBECTL" -n "$NAMESPACE" rollout restart deployment/fabguard-api
"$KUBECTL" -n "$NAMESPACE" rollout status deployment/fabguard-api --timeout=180s
"$KUBECTL" -n "$NAMESPACE" wait --for=jsonpath='{.status.phase}'=Succeeded "pod/$POD" \
  --timeout="$((DURATION + 60))s"
result="$("$KUBECTL" -n "$NAMESPACE" logs "$POD" | grep '^RESULT')"
echo "$result"
# Every key in the printed dict must be '200'.
if [[ $result =~ ^RESULT\ \{\'200\':\ [0-9]+\}$ ]]; then
  echo "rollout dropped no requests"
else
  echo "requests failed during the rollout" >&2
  exit 1
fi
