# syntax=docker/dockerfile:1.7
#
# One image for every FabGuard process (API, worker, init, Streamlit UI, monitor); the command is
# chosen per service in compose.yaml / Kubernetes. Digests pin the multi-arch index, so amd64 CI and
# arm64 laptops resolve the same reviewed bytes. Bump tag and digest together.

# ghcr.io/astral-sh/uv:0.11.16
FROM ghcr.io/astral-sh/uv:0.11.16@sha256:440fd6477af86a2f1b38080c539f1672cd22acb1b1a47e321dba5158ab08864d AS uv

# python:3.12-slim-bookworm
FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS builder
COPY --from=uv /uv /usr/local/bin/uv
# Use the image's own interpreter (never download one) and install into /opt/venv, the same path
# the runtime stage copies it to, so shebangs and pyvenv.cfg stay valid.
ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /build
# Dependencies first so source edits do not invalidate this layer. The optional `bge` extra
# (fastembed, ONNX) is deliberately not requested; only the locked default dependencies install.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project --no-editable
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable
# Third-party test suites are never imported at runtime and weigh over 100 MB uncompressed.
# uv also leaves an empty, world-writable lock file at the root of the environment.
RUN find /opt/venv -type d -name tests -prune -exec rm -rf {} + \
    && rm -f /opt/venv/.lock

# python:3.12-slim-bookworm
FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS runtime

ARG VERSION=dev
ARG REVISION=unknown
ARG CREATED=unknown
LABEL org.opencontainers.image.title="FabGuard AI" \
      org.opencontainers.image.description="Bearing-fault detector, bounded investigation worker, API and UI" \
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

# Apply the Debian security updates published after the pinned base digest was built (zlib1g
# 1:1.2.13.dfsg-1+deb12u1 was the first one Trivy flagged as a fixable HIGH, and more have followed).
# This makes the layer depend on the archive at build time; the digest-pinned base is the
# reproducible part. Delete the layer once the base digest above is bumped to a rebuild that
# already contains the fixes.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

# Fixed uid/gid 10001 with no home and no login shell. The base image's pip is removed: the
# runtime has no package installer and no build tools. /app/runs is the one directory owned by the
# service user, for replay artifacts and the model; everything else under /app is root-owned.
# /app/data is an empty, root-owned mount point: the recordings are never in the image, and
# Kubernetes and ECS mount them there (read-only) on a read-only root filesystem.
RUN groupadd --gid 10001 fabguard \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent \
        --shell /usr/sbin/nologin fabguard \
    && rm -rf /usr/local/lib/python3.12/site-packages/pip* /usr/local/bin/pip* \
    && install -d -o 10001 -g 10001 -m 0755 /app/runs \
    && install -d -m 0755 /app/data

WORKDIR /app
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
