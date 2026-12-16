#!/usr/bin/env bash
# Render every kustomization and validate the result against the Kubernetes OpenAPI schemas with
# kubeconform (run from a digest-pinned image, so no local install). Needs kubectl and docker.
#   deploy/k8s/hack/validate.sh
set -euo pipefail

KUBECONFORM_IMAGE=ghcr.io/yannh/kubeconform:v0.8.0@sha256:faffaf43f95aa6425306e1ab8d6fcad72acb9049158f38e574c085ea1ec0f64e
# Match the cluster version the manifests were exercised on (kind node v1.34).
KUBERNETES_VERSION=1.34.0

cd "$(dirname "$0")/.."
status=0
for target in base overlays/local overlays/production; do
  echo "== $target"
  if ! kubectl kustomize "$target" | docker run --rm -i "$KUBECONFORM_IMAGE" \
      -strict -summary -kubernetes-version "$KUBERNETES_VERSION" -; then
    status=1
  fi
done
exit $status
