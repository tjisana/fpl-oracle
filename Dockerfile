# Cloud autopilot image (ECS Fargate, linux/arm64).
# Build:  docker build -t fpl-oracle-autopilot .
# The entrypoint runs ONE tick; EventBridge starts a fresh task every hour.
FROM python:3.12-slim

# uv from the official image (pinned by tag family; bump deliberately).
COPY --from=ghcr.io/astral-sh/uv:0.8 /uv /uvx /usr/local/bin/

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

# Dependency layer: only changes when pyproject.toml / uv.lock change.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

# Project layer. The package is installed editable (src/ stays at /app/src),
# so fpl/entry.py can still find config/free_transfer_anchors.json by relative
# path (parents[3] == /app).
COPY README.md ./
COPY src ./src
COPY config ./config
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev

# Non-root. data/ is the (empty) local working copy that cloud_sync fills from
# S3 at the start of each tick; nothing is baked in.
RUN useradd --no-create-home --uid 10001 --home-dir /app app \
    && mkdir -p /app/data \
    && chown -R app:app /app/data
USER app

ENTRYPOINT ["python", "-m", "fpl_oracle.ingest.cloud_tick"]
