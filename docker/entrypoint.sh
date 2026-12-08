#!/usr/bin/env bash
# Single-process MeterMesh runtime.
# The Python subclass serves the built SPA from ./dist for / and /assets/*
# and falls through to the upstream handlers for everything else (including
# /api/* and /data.json).
#
# Compose's `user:` directive pins the running UID/GID, so we don't drop
# privileges here. The container needs to read $HOME-absolute source paths
# (Codex state_5.sqlite stores host-absolute rollout paths), so HOME is set
# in the compose `environment` block to match the host.

set -euo pipefail

provider_args=()
if [[ -n "${METERMESH_UNIBASE_DB:-}" ]]; then
  provider_args+=(--unibase-db "${METERMESH_UNIBASE_DB}")
fi
if [[ -n "${CODEX_USAGE_DB:-}" ]]; then
  provider_args+=(--db "${CODEX_USAGE_DB}")
fi
if [[ -n "${CLAUDE_PROJECTS_DIR:-}" ]]; then
  provider_args+=(--claude-projects "${CLAUDE_PROJECTS_DIR}")
fi
if [[ -n "${OPENCODE_USAGE_DB:-}" ]]; then
  provider_args+=(--opencode-db "${OPENCODE_USAGE_DB}")
fi
if [[ -n "${ANTIGRAVITY_DATA_DIR:-}" ]]; then
  provider_args+=(--antigravity-dir "${ANTIGRAVITY_DATA_DIR}")
fi
if [[ -n "${ZCODE_USAGE_DB:-}" ]]; then
  provider_args+=(--zcode-db "${ZCODE_USAGE_DB}")
fi
if [[ -n "${CLIPROXY_USAGE_DB:-}" ]]; then
  provider_args+=(--cliproxy-db "${CLIPROXY_USAGE_DB}")
fi

if [[ "${1:-}" == "export" ]]; then
  shift
  exec python3 /app/dashboard_api.py export "${provider_args[@]}" "$@"
fi

if [[ "${1:-}" == "serve-export" ]]; then
  shift
  exec python3 /app/export_server.py "${provider_args[@]}" "$@"
fi

if [[ "${1:-}" == "unforget" ]]; then
  shift
  exec python3 /app/dashboard_api.py unforget --unibase-db "${METERMESH_UNIBASE_DB:-/data/unibase/unibase.sqlite3}" "$@"
fi

if [[ "${1:-}" == "archive" ]]; then
  shift
  archive_args=(--unibase-db "${METERMESH_UNIBASE_DB:-/data/unibase/unibase.sqlite3}")
  if [[ -n "${CODEX_USAGE_DB:-}" ]]; then
    archive_args+=(--codex-db "${CODEX_USAGE_DB}")
  fi
  if [[ -n "${METERMESH_HOST_ID:-}" ]]; then
    archive_args+=(--host-id "${METERMESH_HOST_ID}")
  fi
  exec python3 /app/dashboard_api.py archive "${archive_args[@]}" "$@"
fi

args=(
  --host 0.0.0.0
  --port 8765
  "${provider_args[@]}"
)
if [[ -n "${METERMESH_SYNC_DIR:-}" ]]; then
  args+=(--sync-dir "${METERMESH_SYNC_DIR}")
fi
if [[ -n "${METERMESH_EXPORT_DIR:-}" ]]; then
  args+=(--export-dir "${METERMESH_EXPORT_DIR}")
fi
if [[ -n "${METERMESH_PEERS_FILE:-}" ]]; then
  args+=(--peers-file "${METERMESH_PEERS_FILE}")
fi
if [[ -n "${METERMESH_HOST_ID:-}" ]]; then
  args+=(--host-id "${METERMESH_HOST_ID}")
fi
if [[ -n "${METERMESH_HOST_NAME:-}" ]]; then
  args+=(--host-name "${METERMESH_HOST_NAME}")
fi

exec python3 /app/docker/server.py "${args[@]}" "$@"
