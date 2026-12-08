"""ZCode usage adapter for the read-only OpenCode-compatible SQLite reader."""

from __future__ import annotations

import os
import re
from pathlib import Path

from opencode_usage import import_usage_sqlite_source
from unibase import Unibase, default_zcode_db_path


KEY_SCHEMA_VERSION = 1
PARSER_VERSION = 2
VENDOR_IDS = {"zai-api", "zai", "zhipu", "openai", "anthropic", "google", "deepseek", "openrouter", "ollama"}


def resolve_zcode_db(
    cli_value: Path | str | None = None,
    environ: dict[str, str] | None = None,
    data_dir: Path | None = None,
) -> Path:
    env = os.environ if environ is None else environ
    value = cli_value or env.get("ZCODE_USAGE_DB")
    if value:
        return Path(value).expanduser()
    return data_dir.expanduser() / "db.sqlite" if data_dir else default_zcode_db_path(env)


def normalize_zcode_provider_id(value: object) -> str:
    vendor = str(value or "").strip().casefold()
    if vendor in VENDOR_IDS:
        return vendor
    if "@" in vendor or re.match(r"^(account|user|org|team|tenant|profile|workspace)(?:[:/_\-]|\s|$)", vendor):
        return "zcode-account"
    if re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", vendor):
        return "zcode-account"
    # Unknown identifiers may contain account details; never store them verbatim.
    return "zcode"


def import_zcode_source(
    unibase: Unibase,
    source: dict,
    db_override: Path | None = None,
    *,
    force_full_scan: bool = False,
    non_destructive: bool = False,
) -> dict[str, int | float | str | None]:
    return import_usage_sqlite_source(
        unibase, source, db_override,
        provider="zcode", default_db_name="db.sqlite", file_kind="zcode_sqlite",
        semantics="zcode_recorded", parser_version=PARSER_VERSION, include_unlinked_model_usage=True,
        normalize_provider_id=normalize_zcode_provider_id,
        force_full_scan=force_full_scan, non_destructive=non_destructive,
    )
