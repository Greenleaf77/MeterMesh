# syntax=docker/dockerfile:1.7

# ---- Stage 1: build the Vite frontend ----
FROM node:24-bookworm-slim AS frontend-builder

WORKDIR /app

COPY package.json package-lock.json* ./
RUN npm ci

COPY . .
RUN npm run build

# ---- Stage 2: runtime ----
FROM python:3.12-slim AS runtime

# Provider source paths depend on their host-absolute bind mount targets.
# docker-compose.yml sets the paths explicitly at runtime.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    METERMESH_UNIBASE_DB=/data/unibase/unibase.sqlite3 \
    METERMESH_ALLOW_REMOTE=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends tzdata bash zstd \
 && rm -rf /var/lib/apt/lists/*

RUN groupadd --system --gid 10001 metermesh \
 && useradd  --system --uid 10001 --gid metermesh \
             --home-dir /home/metermesh --shell /usr/sbin/nologin metermesh

WORKDIR /app

COPY --from=frontend-builder /app/dist ./dist
COPY dashboard_api.py unibase.py usage_history.py quota_card.py account_limits.py catalog_history.py database_snapshots.py host_snapshots.py export_server.py http_peer_sync.py codex_usage.py claude_usage.py opencode_usage.py antigravity_usage.py zcode_usage.py cliproxy_usage.py wrapped_usage.py pricing_history_seed.json ./
COPY docs/observed-model-rates.csv ./docs/
COPY docker/ ./docker/

# A fresh named volume inherits its owner and mode from the image directory it
# shadows, so /data/unibase must stay group-writable: compose lets the operator
# run as an arbitrary uid (METERMESH_UID) to reach 0700 host sources, and that
# uid reaches the volume through the metermesh group rather than by owning it.
RUN chmod +x docker/entrypoint.sh \
 && mkdir -p /data/unibase \
 && chown -R metermesh:metermesh /app /data \
 && chmod 0775 /data/unibase

USER metermesh

EXPOSE 8765

ENTRYPOINT ["/app/docker/entrypoint.sh"]
