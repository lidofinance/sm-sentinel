# syntax=docker/dockerfile:1

ARG PYTHON_BUILDER_IMAGE=docker.io/lidofinance/dhi-python:3.12.16-debian13-dev@sha256:fcf859cfc756541f139b1d14951d838c4d119fece09734f12968ddf94801f8ad
ARG PYTHON_RUNTIME_IMAGE=docker.io/lidofinance/dhi-python:3.12.16-debian13@sha256:d730c81938acce56e361f94829e4979a542ada9195e54b32347478743147b5ac

FROM ghcr.io/astral-sh/uv:0.9.21 AS uv

FROM ${PYTHON_BUILDER_IMAGE} AS builder

COPY --from=uv /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_DEV=1 \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

COPY sentinel ./sentinel
COPY abi ./abi
COPY scripts ./scripts

ARG BUILD_VERSION=dev
ARG BUILD_BRANCH=unknown
ARG BUILD_COMMIT=unknown
RUN python -c 'import json, pathlib, sys; pathlib.Path("build-info.json").write_text(json.dumps({"version": sys.argv[1], "branch": sys.argv[2], "commit": sys.argv[3]}) + "\n")' "$BUILD_VERSION" "$BUILD_BRANCH" "$BUILD_COMMIT"

FROM ${PYTHON_RUNTIME_IMAGE} AS runtime

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

USER 65534:65534
# Create the volume mount point with the UID used by existing deployments.
WORKDIR /app/.storage
WORKDIR /app

COPY --from=builder --chown=65534:65534 /app/.venv /app/.venv
COPY --from=builder --chown=65534:65534 /app/sentinel /app/sentinel
COPY --from=builder --chown=65534:65534 /app/abi /app/abi
COPY --from=builder --chown=65534:65534 /app/scripts/healthcheck.py /app/scripts/healthcheck.py
COPY --from=builder --chown=65534:65534 /app/build-info.json /app/build-info.json
COPY --chown=65534:65534 alembic.ini /app/alembic.ini

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "/app/scripts/healthcheck.py"]

CMD ["python", "-m", "sentinel.main"]
