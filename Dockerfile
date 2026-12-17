# syntax=docker/dockerfile:1.7
#
# Two targets from one file (digests pin the multi-arch index, so amd64 CI and arm64 laptops resolve
# the same reviewed bytes; bump tag and digest together):
#
#   runtime (the default, the last stage): everything, for the Streamlit UI, `fabguard-replay` and
#           `fabguard-monitor`, which need streamlit, pyarrow, pandas, matplotlib, scipy and
#           scikit-learn, plus the packages only they pull in.
#   slim    (`--target slim`): the same image without those six packages and their exclusive
#           dependencies (29 packages, the SLIM_EXCLUDED build argument below), and without app.py and
#           reports/, for the processes that never import them: the API (`fabguard.api`), the worker
#           (`fabguard.worker`) and init (`fabguard.initialize`). scripts/check_images.sh imports
#           exactly those three modules in a `docker run` and asserts the excluded packages are
#           absent from slim and importable in runtime; the CI image job runs it on every build.
#
# Measured once, on a local build (linux/arm64, Colima): /opt/venv is 741 MB in runtime and 214 MB in
# slim; `docker image inspect` reports 274 MB and 113 MB (that is the image store's size, not the
# uncompressed layer total). Pull time, scan surface and cold start scale with size.
#
# compose.yaml runs api, worker, init and alert-sink from `slim` and the UI and monitor from `runtime`.
# The release publishes both to GHCR (`<version>` and `<version>-slim`) after scanning and
# smoke-testing them in those roles, and the Kubernetes manifests run them the same way (`slim` for
# the API, the worker and the migration Job; `runtime` for the UI). The ECS task definitions make
# the same split: the deploy workflow builds both targets and pushes them to one ECR repository as
# `sha-<commit>` (ui, replay) and `sha-<commit>-slim` (api, worker, migrate).
#
# slim is runtime minus the UI and detector stack, not the smallest set the three processes could
# run on: it still carries the other direct dependencies (joblib, openpyxl, soundfile and psutil
# among them, which only training, replay and the data tools use).

# ghcr.io/astral-sh/uv:0.11.16
FROM ghcr.io/astral-sh/uv:0.13.17@sha256:8378047194bd6f361220fb1a9af9cebb3f348ae967f2c7d5997d47fc3dd64fe9 AS uv

# python:3.12-slim-bookworm
FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS builder-base
COPY --from=uv /uv /usr/local/bin/uv
# Use the image's own interpreter (never download one) and install into /opt/venv, the same path
# the runtime stage copies it to, so shebangs and pyvenv.cfg stay valid.
ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /build
COPY pyproject.toml uv.lock ./

# The full environment. Dependencies first so source edits do not invalidate this layer. The optional
# `bge` extra (fastembed, ONNX) is deliberately not requested; only the locked default dependencies
# install.
FROM builder-base AS builder
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project --no-editable
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable
# Third-party test suites are never imported at runtime and weigh over 100 MB uncompressed.
# uv also leaves an empty, world-writable lock file at the root of the environment.
RUN find /opt/venv -type d -name tests -prune -exec rm -rf {} + \
    && rm -f /opt/venv/.lock

# The same environment without the UI and detector stack. SLIM_EXCLUDED is the closure of what only
# streamlit, pyarrow, pandas, matplotlib, scipy and scikit-learn need: the lock's dependency graph
# minus everything still reachable from the other direct dependencies (29 packages). A package that is
# missing from this list just installs (a bigger image), so the list cannot break the build; one that
# is listed but needed fails the import check below and in CI, not at runtime.
FROM builder-base AS builder-slim
ARG SLIM_EXCLUDED="altair attrs contourpy cycler fonttools itsdangerous jinja2 jsonschema jsonschema-specifications kiwisolver markupsafe matplotlib narwhals pandas pillow protobuf pyarrow pydeck pyparsing python-dateutil python-multipart referencing rpds-py scikit-learn scipy six streamlit threadpoolctl watchdog"
RUN --mount=type=cache,target=/root/.cache/uv \
    set -eu; set --; \
    for package in $SLIM_EXCLUDED; do set -- "$@" --no-install-package "$package"; done; \
    uv sync --frozen --no-dev --no-install-project --no-editable "$@"
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    set -eu; set --; \
    for package in $SLIM_EXCLUDED; do set -- "$@" --no-install-package "$package"; done; \
    uv sync --frozen --no-dev --no-editable "$@"
RUN find /opt/venv -type d -name tests -prune -exec rm -rf {} + \
    && rm -f /opt/venv/.lock

# python:3.12-slim-bookworm
FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS runtime-base

ARG VERSION=dev
ARG REVISION=unknown
ARG CREATED=unknown
# The description is set per target below: the two images contain different things.
LABEL org.opencontainers.image.title="FabGuard AI" \
      org.opencontainers.image.source="https://github.com/Suhas-123-cell/FabGuard-AI" \
      org.opencontainers.image.url="https://github.com/Suhas-123-cell/FabGuard-AI" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.vendor="FabGuard AI" \
      org.opencontainers.image.base.name="docker.io/library/python:3.12-slim-bookworm" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.created="${CREATED}"

# The only writable locations are /tmp (mount a tmpfs there) and /app/runs (mount a volume).
# HOME and the library cache variables point into /tmp so a read-only root filesystem works:
#   - matplotlib writes a font cache under MPLCONFIGDIR
#   - Streamlit writes ~/.streamlit state and would prompt for usage statistics
#   - PYTHONDONTWRITEBYTECODE: bytecode is precompiled in the builder, nothing is written at runtime
#   - USER/LOGNAME: compose may run the container as an arbitrary host uid that has no passwd entry
#     (see compose.yaml); getpass.getuser() would raise KeyError without them
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/tmp \
    USER=fabguard \
    LOGNAME=fabguard \
    XDG_CACHE_HOME=/tmp/.cache \
    MPLCONFIGDIR=/tmp/matplotlib \
    STREAMLIT_BROWSER_GATHER_USAGE_STATS=false \
    STREAMLIT_SERVER_HEADLESS=true \
    STREAMLIT_SERVER_FILE_WATCHER_TYPE=none

# Apply the Debian security updates published after the pinned base digest was built. The pin is not
# behind: on 2026-12-17 it was the digest the python:3.12-slim-bookworm tag pointed at, and Trivy
# still reported 18 fixable HIGH findings in that bare base (libc6, libpam, libzstd1, util-linux,
# passwd), all fixed by this layer. Bumping the digest cannot replace it until upstream rebuilds.
# The layer depends on the archive at build time; the digest-pinned base is the reproducible part.
# Because of it two builds of one commit are not byte-identical, which is why the release workflow
# scans and runs the exact digests it publishes (release.yml). Delete the layer when a scan of the
# bare base is clean (Dependabot proposes the digest bumps):
#   trivy image --severity CRITICAL,HIGH --ignore-unfixed python:3.12-slim-bookworm@sha256:<digest>
#
# The base image ships setuid/setgid binaries (su, mount, passwd, chsh, newgrp and others) that
# nothing here uses. no-new-privileges and cap_drop neutralise them in compose, Kubernetes and ECS,
# but a plain `docker run` would not, so the bits are cleared in the image itself.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/* \
    && find / -xdev -type f -perm /6000 -exec chmod a-s {} +

# Fixed uid/gid 10001 with no home and no login shell. The base image's pip is removed, and no
# compiler is installed. apt and dpkg are still present (they are what the layer above uses), but
# the container user cannot run them: it is not root, and the setuid bits are cleared. /app/runs is
# the one directory owned by the service user, for replay artifacts and the model; everything else
# under /app is root-owned.
# /app/data is an empty, root-owned mount point: the recordings are never in the image, and
# Kubernetes and ECS mount them there (read-only) on a read-only root filesystem.
RUN groupadd --gid 10001 fabguard \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent \
        --shell /usr/sbin/nologin fabguard \
    && rm -rf /usr/local/lib/python3.12/site-packages/pip* /usr/local/bin/pip* \
    && install -d -o 10001 -g 10001 -m 0755 /app/runs \
    && install -d -m 0755 /app/data

WORKDIR /app

# The API, the worker and init: no UI, no detector stack, no app.py, no evaluation reports. The
# probes and the command are defined by the consumers, as for `runtime` below.
FROM runtime-base AS slim
LABEL org.opencontainers.image.description="Investigation worker, API and database initialisation (no UI, no detector)"
COPY --from=builder-slim /opt/venv /opt/venv
COPY migrations ./migrations
COPY references ./references
COPY manifests ./manifests

USER 10001:10001
EXPOSE 8000
CMD ["uvicorn", "fabguard.api:create_runtime_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]

# The last stage, so a plain `docker build .` produces this one: every process, the UI included.
FROM runtime-base AS runtime
LABEL org.opencontainers.image.description="Bearing-fault detector, bounded investigation worker, API and UI"
COPY --from=builder /opt/venv /opt/venv
COPY app.py ./
COPY migrations ./migrations
COPY references ./references
COPY manifests ./manifests
COPY reports ./reports

USER 10001:10001
EXPOSE 8000
# No image-level HEALTHCHECK on purpose: this one image runs five different commands (API, worker,
# Streamlit UI, init, monitor), and a probe fixed to one of them would report "unhealthy" for the
# rest under a plain `docker run`. Each consumer defines the probe that fits its command: compose.yaml,
# deploy/k8s and the ECS task definitions (API /livez on 8000, worker /livez on 9100, UI /_stcore/health
# on 8501). The API's /livez does not touch the database, so an outage does not restart a healthy API.
CMD ["uvicorn", "fabguard.api:create_runtime_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
