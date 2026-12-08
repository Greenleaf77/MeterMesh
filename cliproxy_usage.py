"""Read-only usage adapter for the CPA Usage Keeper database."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
from decimal import Decimal, DecimalException, ROUND_FLOOR, localcontext
from pathlib import Path

from unibase import (
    Unibase, default_cliproxy_db_path, open_source_sqlite_readonly,
    sqlite_source_checkpoint, sqlite_source_signature, stable_id,
)


KEY_SCHEMA_VERSION = 1
PARSER_VERSION = 2
REQUIRED_COLUMNS = {"id", "timestamp", "model", "input_tokens", "output_tokens"}
OPTIONAL_COLUMNS = {
    "provider", "reasoning_tokens", "cached_tokens", "cache_read_tokens",
    "cache_creation_tokens", "total_tokens", "failed",
}
ALLOWED_USAGE_COLUMNS = REQUIRED_COLUMNS | OPTIONAL_COLUMNS
VENDOR_IDS = {
    "anthropic", "claude", "codex", "cohere", "deepseek", "gemini", "google", "groq", "minimax",
    "mistral", "moonshot", "ollama", "openai", "openrouter", "qwen", "vertex", "xai", "zai", "zhipu",
}
MODEL_SEGMENT = r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}"
MODEL_ID = re.compile(rf"^{MODEL_SEGMENT}(?:/{MODEL_SEGMENT}){{0,2}}(?::[A-Za-z0-9][A-Za-z0-9._-]{{0,31}})?$")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
HEX_ID_RE = re.compile(r"^[0-9a-f]{32,}$", re.I)
RESERVED_MODEL_COMPONENTS = {
    "account", "user", "org", "team", "tenant", "profile", "workspace", "project",
    "file", "urn", "mailto", "http", "https", "ssh", "data",
}
ACCOUNT_PREFIX_RE = re.compile(
    r"^(?:account|user|org|team|tenant|profile|workspace|project|file|urn|mailto|http|https|ssh|data)[:/_-]",
    re.I,
)
ISO_TIMESTAMP = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ][0-9]{2}:[0-9]{2}:[0-9]{2})"
    r"(?:[.,]([0-9]{1,9}))?(Z|z|[+-](?:[01][0-9]|2[0-3])(?::?[0-5][0-9])?)?"
)
EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
NANOSECONDS = 1_000_000_000
READ_ERROR = "Could not read CLIProxy usage database"


def resolve_cliproxy_db(
    cli_value: Path | str | None = None,
    environ: dict[str, str] | None = None,
    data_dir: Path | None = None,
) -> Path:
    env = os.environ if environ is None else environ
    value = cli_value or env.get("CLIPROXY_USAGE_DB")
    if value:
        return Path(value).expanduser()
    return data_dir.expanduser() / "app.db" if data_dir else default_cliproxy_db_path(env)


def normalize_cliproxy_provider_id(value: object) -> str:
    vendor = value.strip().casefold().removeprefix("openai-compatible-") if isinstance(value, str) else ""
    return vendor if vendor in VENDOR_IDS else "cliproxy"


def _is_identifying_component(part: str) -> bool:
    return bool(
        part.casefold() in RESERVED_MODEL_COMPONENTS
        or ACCOUNT_PREFIX_RE.match(part)
        or UUID_RE.fullmatch(part)
        or HEX_ID_RE.fullmatch(part)
        or re.fullmatch(r"[0-9]{6,}", part)
    )


def normalize_cliproxy_model(value: object) -> str:
    model = value.strip() if isinstance(value, str) else ""
    if (
        not model
        or len(model) > 128
        or not MODEL_ID.fullmatch(model)
        or not re.search(r"[A-Za-z]", model)
        or ACCOUNT_PREFIX_RE.match(model)
    ):
        return "(unknown)"
    base, colon, tag = model.partition(":")
    parts = base.split("/")
    if colon:
        parts.append(tag)
    if any(_is_identifying_component(part) for part in parts):
        return "(unknown)"
    return model


def _authorizer(
    action: int, table: str | None, column: str | None, database: str | None, _trigger: str | None,
) -> int:
    if action == sqlite3.SQLITE_READ:
        allowed = database in (None, "", "main") and (
            (table == "usage_events" and column in ALLOWED_USAGE_COLUMNS)
            or (table in {"sqlite_master", "sqlite_schema"} and column in {"type", "name"})
        )
    elif action == sqlite3.SQLITE_PRAGMA:
        allowed = table in {"query_only", "busy_timeout"} or (table == "table_info" and column == "usage_events")
    else:
        allowed = action in {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_TRANSACTION}
    return sqlite3.SQLITE_OK if allowed else sqlite3.SQLITE_DENY


def _nonnegative_int(value: object) -> int:
    try:
        number = int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0
    # Unibase stores token counters as signed SQLite integers.
    return number if 0 <= number < 2**63 else 0


def _parse_timestamp(value: object) -> tuple[int, str] | None:
    text = str(value).strip()
    match = ISO_TIMESTAMP.fullmatch(text)
    try:
        if match:
            clock, fraction, offset = match.groups()
            if not offset or offset.casefold() == "z":
                offset = "+00:00"
            utc = dt.datetime.fromisoformat(clock + offset).astimezone(dt.timezone.utc)
            delta = utc - EPOCH
            seconds = delta.days * 86400 + delta.seconds
            nanos = int((fraction or "").ljust(9, "0"))
        else:
            if len(text) > 64:
                return None
            number = Decimal(text)
            if not number.is_finite() or number.copy_abs() >= 253402300800000:
                return None
            with localcontext() as ctx:
                ctx.prec = 80
                # Contemporary epoch seconds have 10 digits; epoch milliseconds have 13.
                units = 1_000_000 if number.copy_abs() >= 10_000_000_000 else NANOSECONDS
                total_nanos = int((number * units).to_integral_value(rounding=ROUND_FLOOR))
            seconds, nanos = divmod(total_nanos, NANOSECONDS)
            utc = EPOCH + dt.timedelta(seconds=seconds)
    except (ValueError, OverflowError, DecimalException):
        return None
    normalized = f"{utc.replace(tzinfo=None).isoformat(timespec='seconds')}.{nanos:09d}Z"
    return seconds, normalized


def _event_from_row(row: sqlite3.Row) -> dict | None:
    raw_input = _nonnegative_int(row["input_tokens"])
    output = _nonnegative_int(row["output_tokens"])
    raw_reasoning = _nonnegative_int(row["reasoning_tokens"])
    cache_read = _nonnegative_int(row["cache_read_tokens"])
    cache_write = _nonnegative_int(row["cache_creation_tokens"])
    cached = _nonnegative_int(row["cached_tokens"])
    total = _nonnegative_int(row["total_tokens"])
    if not cache_read and not cache_write:
        cache_read = cached

    if total > 0:
        if raw_input + output == total:
            # Direct inclusive match: input includes cache, output includes reasoning.
            reasoning = min(raw_reasoning, output)
            cache_read = min(cache_read, raw_input)
            cache_write = min(cache_write, raw_input - cache_read)
            fresh_input = raw_input - cache_read - cache_write
        elif raw_input + output + cache_read + cache_write == total:
            # Direct exclusive match: input excludes cache, output includes reasoning.
            reasoning = min(raw_reasoning, output)
            fresh_input = raw_input
        elif raw_reasoning > 0 and raw_input + output + raw_reasoning == total:
            # Reasoning reported separately from output, input inclusive of cache.
            output += raw_reasoning
            reasoning = raw_reasoning
            cache_read = min(cache_read, raw_input)
            cache_write = min(cache_write, raw_input - cache_read)
            fresh_input = raw_input - cache_read - cache_write
        elif raw_reasoning > 0 and raw_input + output + raw_reasoning + cache_read + cache_write == total:
            # Reasoning reported separately from output, input exclusive of cache.
            output += raw_reasoning
            reasoning = raw_reasoning
            fresh_input = raw_input
        else:
            # Reconcile contradictory counters against the reported positive total.
            output = min(output, total)
            reasoning = min(raw_reasoning, output)
            input_budget = total - output
            cache_read = min(cache_read, input_budget)
            cache_write = min(cache_write, input_budget - cache_read)
            fresh_input = input_budget - cache_read - cache_write
    else:
        reasoning = min(raw_reasoning, output)
        cache = cache_read + cache_write
        fresh_input = raw_input - cache if raw_input >= cache else raw_input
    if not any((fresh_input, cache_read, cache_write, output)):
        return None

    timestamp = _parse_timestamp(row["timestamp"])
    if timestamp is None:
        return None
    occurred_at, timestamp_utc = timestamp
    event_key = stable_id("cliproxy", "usage_event", row["id"], timestamp_utc)
    return {
        "provider": "cliproxy", "event_key": event_key, "stream_key": event_key,
        "timestamp_utc": timestamp_utc, "occurred_at": occurred_at,
        "model": normalize_cliproxy_model(row["model"]),
        "native_provider_id": normalize_cliproxy_provider_id(row["provider"]),
        "semantics": "cliproxy_keeper", "classification": "usage_update",
        "input_tokens": fresh_input, "output_tokens": output, "reasoning_tokens": reasoning,
        "cache_read_tokens": cache_read, "cache_write_tokens": cache_write,
        "cost_usd": None, "cost_kind": "unavailable", "failed": _nonnegative_int(row["failed"]) == 1,
    }


def _read_events(path: Path) -> tuple[str, list[dict]]:
    with open_source_sqlite_readonly(path) as conn:
        conn.set_authorizer(_authorizer)
        conn.execute("begin")
        table = conn.execute("select type from main.sqlite_master where name = 'usage_events'").fetchone()
        if table is None or table[0] != "table":
            raise RuntimeError(READ_ERROR)
        columns = {row[1] for row in conn.execute("pragma main.table_info(usage_events)")}
        if not REQUIRED_COLUMNS.issubset(columns):
            raise RuntimeError(READ_ERROR)
        selected = sorted(ALLOWED_USAGE_COLUMNS & columns)
        projection = selected + [f"null as {column}" for column in sorted(OPTIONAL_COLUMNS - columns)]
        query = f"select {', '.join(projection)} from main.usage_events"
        # sqlite_master calls virtual tables 'table' as well. Identify a virtual
        # scan without executing it or granting broader access to SQLite metadata.
        if any(row[1] == "VOpen" for row in conn.execute(f"explain {query}")):
            raise RuntimeError(READ_ERROR)
        events = []
        for row in conn.execute(query):
            event = _event_from_row(row)
            if event is not None:
                events.append(event)
        return stable_id("cliproxy", "schema", *selected), events


def import_cliproxy_source(
    unibase: Unibase,
    source: dict,
    db_override: Path | None = None,
    *,
    force_full_scan: bool = False,
    non_destructive: bool = False,
) -> dict[str, int | str]:
    source_id = str(source["source_id"])
    db_path = db_override or Path(source["root_path"]) / "app.db"
    relative_path = f'file:{stable_id("cliproxy", "source-file", "app.db")}'
    try:
        with unibase.source_transaction():
            previous = unibase.file_checkpoint(source_id, relative_path)
            checkpoint = sqlite_source_checkpoint(previous, PARSER_VERSION)
            fingerprint = checkpoint.get("schema_fingerprint")
            try:
                path = db_path.resolve()
                stat = path.stat()
                signature = sqlite_source_signature(path, stat)
                file_identity = f"{stat.st_dev}:{stat.st_ino}"
                unchanged = (
                    not force_full_scan and not non_destructive
                    and source.get("discovery_status") == "ready" and not source.get("stale")
                    and fingerprint and previous is not None
                    and previous["schema_fingerprint"] == fingerprint
                    and previous["content_hash"] == file_identity
                    and checkpoint.get("signature") == signature
                )
                if not unchanged:
                    fingerprint, events = _read_events(path)
                    # A source commit can arrive after the read snapshot began.
                    stable_signature = (
                        signature if not non_destructive and signature == sqlite_source_signature(path, path.stat())
                        else None
                    )
            except Exception:
                # SQLite can include raw cell text in a decoding error.
                raise RuntimeError(READ_ERROR) from None

            scan_generation = unibase.begin_source_scan(source_id)
            dirty = set()
            imported = 0
            if not unchanged:
                source_file_id = unibase.upsert_source_file(
                    source_id, relative_path, "cliproxy_sqlite", size=stat.st_size, mtime_ns=stat.st_mtime_ns,
                    scan_generation=scan_generation, parser_version=PARSER_VERSION,
                    schema_fingerprint=fingerprint, content_hash=file_identity,
                    change_cursor=json.dumps({"signature": stable_signature, "schema_fingerprint": fingerprint}),
                )
                imported = len(events)
                if non_destructive:
                    dirty = unibase.add_events(source_id, source_file_id, events, scan_generation)
                else:
                    dirty = unibase.replace_source_file_events(source_id, source_file_id, events, scan_generation)

            retained_paths = {relative_path}
            if non_destructive:
                retained_paths.update(unibase.source_file_keys(source_id))
            unibase.reconcile_source_files(
                source_id, scan_generation, retained_paths, rebuild_active=False,
                dirty_event_keys=dirty, complete=not non_destructive,
            )
            return {
                "files": 1, "scanned_files": int(not unchanged), "processed_records": imported,
                "new_events": imported, "events": unibase.active_event_count("cliproxy"),
                "schema_fingerprint": fingerprint,
            }
    except Exception as exc:
        unibase.mark_source_error(source_id, exc)
        raise
