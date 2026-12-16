#!/usr/bin/env bash
# Render every kustomization and validate the result against the Kubernetes OpenAPI schemas with
# kubeconform (run from a digest-pinned image, so no local install). Needs kubectl and docker.
#   deploy/k8s/hack/validate.sh
#
# kubeconform checks each object on its own, so it cannot see that an object is in the wrong place.
# This script therefore also fails when a namespaced object renders with no namespace (it would be
# applied to `default`, away from the workloads it belongs to).
set -euo pipefail

KUBECONFORM_IMAGE=ghcr.io/yannh/kubeconform:v0.8.0@sha256:faffaf43f95aa6425306e1ab8d6fcad72acb9049158f38e574c085ea1ec0f64e
# Match the cluster version the manifests were exercised on (kind node v1.34).
KUBERNETES_VERSION=1.34.0
# Kinds that have no namespace. Anything else in the rendered output must carry one.
CLUSTER_SCOPED='Namespace|ClusterRole|ClusterRoleBinding|PersistentVolume|StorageClass|IngressClass|CustomResourceDefinition'

# Print "<kind> <name>" for every rendered document that needs a namespace and has none. Relies on
# the normalised layout `kubectl kustomize` emits: top-level keys at column 0, metadata keys at 2.
missing_namespaces() {
  awk -v cluster="^($CLUSTER_SCOPED)\$" '
    function flush() {
      if (kind != "" && kind !~ cluster && !has_ns) print kind " " name
      kind = ""; name = ""; has_ns = 0; in_meta = 0
    }
    /^---$/ { flush(); next }
    /^kind: / { kind = $2; next }
    /^metadata:/ { in_meta = 1; next }
    /^[^ ]/ { in_meta = 0 }
    in_meta && /^  name: / { name = $2 }
    in_meta && /^  namespace: / { has_ns = 1 }
    END { flush() }'
}

cd "$(dirname "$0")/.."
status=0
for target in base overlays/local overlays/production examples/monitoring; do
  echo "== $target"
  rendered="$(kubectl kustomize "$target")"
  if ! printf '%s\n' "$rendered" | docker run --rm -i "$KUBECONFORM_IMAGE" \
      -strict -summary -kubernetes-version "$KUBERNETES_VERSION" -; then
    status=1
  fi
  orphans="$(printf '%s\n' "$rendered" | missing_namespaces)"
  if [ -n "$orphans" ]; then
    echo "namespaced objects rendered without a namespace:" >&2
    printf '  %s\n' "$orphans" >&2
    status=1
  else
    echo "every namespaced object has a namespace"
  fi
done
exit $status
