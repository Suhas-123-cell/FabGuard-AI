#!/usr/bin/env bash
# Check the two image targets of the Dockerfile.
#
#   scripts/check_images.sh SLIM_IMAGE FULL_IMAGE
#
# slim: the three modules the API, the worker and init run (fabguard.api, fabguard.worker,
#   fabguard.initialize) import, no module of the UI and detector stack is loaded by them, and none of
#   its six top-level packages is installed.
# full: all six are importable (the UI, fabguard-replay and fabguard-monitor need them) and the
#   modules the Streamlit app imports load.
# Both run with the hardening compose.yaml uses (read-only root, no capabilities) and no network.
set -euo pipefail

slim="${1:?usage: check_images.sh SLIM_IMAGE FULL_IMAGE}"
full="${2:?usage: check_images.sh SLIM_IMAGE FULL_IMAGE}"
heavy="streamlit pyarrow pandas matplotlib scipy sklearn"

run() { # run IMAGE PYTHON_CODE
  docker run --rm --network none --read-only --tmpfs /tmp --cap-drop ALL \
    --security-opt no-new-privileges --entrypoint python "$1" -c "$2"
}

for module in fabguard.api fabguard.worker fabguard.initialize; do
  run "$slim" "
import importlib, sys
importlib.import_module('$module')
loaded = sorted(m for m in '$heavy'.split() if m in sys.modules)
assert not loaded, '$module imports ' + ', '.join(loaded)
print('slim: $module imports without the UI and detector stack')
"
done

run "$slim" "
import importlib.util
installed = [m for m in '$heavy'.split() if importlib.util.find_spec(m) is not None]
assert not installed, 'installed in the slim image: ' + ', '.join(installed)
print('slim: none of $heavy is installed')
"

run "$full" "
import importlib
for name in '$heavy'.split() + ['fabguard.api', 'fabguard.worker', 'fabguard.initialize', 'fabguard.replay']:
    importlib.import_module(name)
print('full: $heavy and the fabguard modules import')
"

for image in "$slim" "$full"; do
  printf '%s: %s bytes\n' "$image" "$(docker image inspect "$image" --format '{{.Size}}')"
done
