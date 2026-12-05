#!/usr/bin/env python3
"""Flatten the MeterMesh API payloads into shell assignments for smoke.sh.

Reads the /api/usage and /api/settings responses and prints KEY=VALUE lines for
`eval`. Missing values print as '-' so a dropped mount surfaces as a readable
assertion diff rather than a Python traceback.

Usage: probe.py <usage.json> <settings.json>
"""
from __future__ import annotations

import json
import sys

# Recorded in the state_5.sqlite fixture and used by the ordinary rollout,
# which has no historical model of its own.
STATE_MODEL = "smoke-codex-state-model"
# Recorded in the archived rollout's session_meta; takes precedence over state.
META_MODEL = "smoke-codex-meta-model"

ARCHIVE_DAY = "2026-01-02"  # rollout reachable ONLY via the absolute state path
SESSIONS_DAY = "2026-01-01"  # rollout found by the relative sessions/ glob


def day_field(models: dict, model_key: str, day: str, field: str) -> object:
    model = models.get(model_key)
    if not model:
        return "-"
    for row in model.get("daily", []):
        if row["day"] == day:
            return row.get(field, "-")
    return "-"


def main() -> None:
    if len(sys.argv) != 3:
        raise SystemExit(f"usage: {sys.argv[0]} <usage.json> <settings.json>")
    with open(sys.argv[1], encoding="utf-8") as usage_file, open(sys.argv[2], encoding="utf-8") as settings_file:
        usage = json.load(usage_file)
        settings = json.load(settings_file)
    models = {m["model_key"]: m for m in usage.get("models", [])}
    merged = bool(usage.get("merge_models_across_providers"))

    def model_key(provider: str, model: str) -> str:
        return model if merged else f"{provider}:{model}"

    state_model_key = model_key("codex", STATE_MODEL)
    meta_model_key = model_key("codex", META_MODEL)
    zcode = models.get(model_key("zcode", "smoke-zcode-model"), {})
    cliproxy_wal = models.get(model_key("cliproxy", "smoke-cliproxy-wal-model"), {})
    available = usage.get("available_providers")

    out: list[tuple[str, object]] = [
        ("AVAILABLE_PROVIDERS", ",".join(available) if isinstance(available, list) else "-"),
        ("CODEX_STATE_MODEL", int(state_model_key in models)),
        ("CODEX_META_MODEL", int(meta_model_key in models)),
        ("ARCHIVE_INPUT", day_field(models, meta_model_key, ARCHIVE_DAY, "input_tokens")),
        ("ARCHIVE_OUTPUT", day_field(models, meta_model_key, ARCHIVE_DAY, "output_tokens")),
        ("ARCHIVE_REASONING", day_field(models, meta_model_key, ARCHIVE_DAY, "reasoning_output_tokens")),
        ("SESSIONS_INPUT", day_field(models, state_model_key, SESSIONS_DAY, "input_tokens")),
        ("CLAUDE_INPUT", models.get(model_key("claude", "smoke-claude-model"), {}).get("input_tokens", "-")),
        ("CLAUDE_OUTPUT", models.get(model_key("claude", "smoke-claude-model"), {}).get("output_tokens", "-")),
        ("OPENCODE_INPUT", models.get(model_key("opencode", "smoke-opencode-model"), {}).get("input_tokens", "-")),
        ("OPENCODE_OUTPUT", models.get(model_key("opencode", "smoke-opencode-model"), {}).get("output_tokens", "-")),
        ("ZCODE_INPUT", zcode.get("input_tokens", "-")),
        ("ZCODE_OUTPUT", zcode.get("output_tokens", "-")),
        ("CLIPROXY_WAL_INPUT", cliproxy_wal.get("input_tokens", "-")),
        ("CLIPROXY_WAL_OUTPUT", cliproxy_wal.get("output_tokens", "-")),
    ]

    codex_sources = settings.get("sources", {}).get("codex", [])
    codex = codex_sources[0] if codex_sources else {}
    if codex.get("error"):
        print(f"Codex source error: {codex['error']}", file=sys.stderr)
    out += [
        ("CODEX_STATUS", codex.get("status", "-")),
        ("CODEX_FILES", codex.get("file_count", "-")),
        ("CODEX_SOURCE_ERROR", int(bool(codex.get("error")))),
    ]

    for name, value in out:
        print(f"{name}={value}")


if __name__ == "__main__":
    main()
