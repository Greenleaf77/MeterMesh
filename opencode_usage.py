"""Read-only OpenCode SQLite usage adapter for MeterMesh Unibase."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import sqlite3
from pathlib import Path

from unibase import Unibase, default_opencode_data_dir, open_source_sqlite_readonly, sanitize_error, stable_id


PARSER_VERSION = 3
OVERLAP_MILLISECONDS = 5 * 60 * 1000
REQUIRED_MESSAGE_COLUMNS = {"id", "session_id", "time_created", "time_updated", "data"}
REQUIRED_V2_MESSAGE_COLUMNS = REQUIRED_MESSAGE_COLUMNS | {"type"}
ALLOWED_READ_TABLES = {"message", "session", "session_message", "session_v2"}
SESSION_AGGREGATE_COLUMNS = {
    "tokens_input", "tokens_output", "tokens_reasoning", "tokens_cache_read", "tokens_cache_write", "cost",
}


def resolve_opencode_db(
    cli_value: Path | str | None = None,
    environ: dict[str, str] | None = None,
    data_dir: Path | None = None,
) -> Path:
    env = os.environ if environ is None else environ
    value = cli_value or env.get("OPENCODE_USAGE_DB")
    return Path(value).expanduser() if value else (data_dir or default_opencode_data_dir(env)) / "opencode.db"


def schema_capabilities(conn: sqlite3.Connection) -> dict:
    columns = {
        table: sorted(row[1] for row in conn.execute(f"pragma table_info({table})"))
        for table in ALLOWED_READ_TABLES
    }
    try:
        json_supported = bool(conn.execute("select json_valid('{}')").fetchone()[0])
    except sqlite3.DatabaseError:
        json_supported = False
    v1_compatible = REQUIRED_MESSAGE_COLUMNS.issubset(columns["message"])
    v2_compatible = REQUIRED_V2_MESSAGE_COLUMNS.issubset(columns["session_message"])
    fingerprint_payload = {
        **columns,
        "json": json_supported,
        "parser": PARSER_VERSION,
    }
    return {
        **fingerprint_payload,
        "v1_compatible": v1_compatible,
        "v2_compatible": v2_compatible,
        "compatible": json_supported and (v1_compatible or v2_compatible),
        "fingerprint": hashlib.sha256(json.dumps(fingerprint_payload, sort_keys=True).encode()).hexdigest(),
    }


def _authorizer(action: int, table: str | None, _column: str | None, _database: str | None, _trigger: str | None) -> int:
    if action == sqlite3.SQLITE_READ and table and table not in ALLOWED_READ_TABLES and not table.startswith("sqlite_"):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _nonnegative_int(value: object) -> int:
    try:
        return max(int(value or 0), 0)
    except (TypeError, ValueError):
        return 0


def _epoch_milliseconds(value: object) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    if number < 10_000_000_000:
        return number * 1000
    return number


def _event_from_row(row: sqlite3.Row) -> dict | None:
    input_tokens = _nonnegative_int(row["input_tokens"])
    output_tokens = _nonnegative_int(row["output_tokens"])
    reasoning_tokens = _nonnegative_int(row["reasoning_tokens"])
    cache_read_tokens = _nonnegative_int(row["cache_read_tokens"])
    cache_write_tokens = _nonnegative_int(row["cache_write_tokens"])
    if not any((input_tokens, output_tokens, reasoning_tokens, cache_read_tokens, cache_write_tokens)):
        return None
    timestamp_ms = (
        _epoch_milliseconds(row["completed_at"])
        or _epoch_milliseconds(row["created_at"])
        or _epoch_milliseconds(row["time_updated"])
    )
    if timestamp_ms is None:
        return None
    provider_id = str(row["provider_id"] or "opencode").strip() or "opencode"
    model_id = str(row["model_id"] or "(unknown)").strip() or "(unknown)"
    stream_key = stable_id("opencode", "session", row["session_id"])
    message_id = str(row["id"] or "").strip()
    identity = message_id or json.dumps(
        {
            "stream": stream_key,
            "time": timestamp_ms,
            "provider": provider_id,
            "model": model_id,
            "tokens": [input_tokens, output_tokens, reasoning_tokens, cache_read_tokens, cache_write_tokens],
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    cost_value = row["cost"]
    try:
        cost = float(cost_value) if cost_value is not None else None
    except (TypeError, ValueError):
        cost = None
    has_recorded_cost = cost is not None and cost > 0
    occurred_at = timestamp_ms // 1000
    return {
        "provider": "opencode",
        "event_key": stable_id("opencode", "message", identity),
        "stream_key": stream_key,
        "timestamp_utc": dt.datetime.fromtimestamp(occurred_at, dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "occurred_at": occurred_at,
        "model": model_id,
        "native_provider_id": provider_id,
        "semantics": "opencode_recorded",
        "classification": "usage_update",
        "input_tokens": input_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_write_tokens": cache_write_tokens,
        "output_tokens": output_tokens,
        "reasoning_tokens": reasoning_tokens,
        "cost_usd": cost if has_recorded_cost else None,
        "cost_kind": "recorded" if has_recorded_cost else "unavailable",
    }


MESSAGE_USAGE_SQL = """
select
    id,
    session_id,
    time_updated,
    {provider_id} provider_id,
    {model_id} model_id,
    json_extract(data, '$.time.completed') completed_at,
    json_extract(data, '$.time.created') created_at,
    json_extract(data, '$.tokens.input') input_tokens,
    json_extract(data, '$.tokens.output') output_tokens,
    json_extract(data, '$.tokens.reasoning') reasoning_tokens,
    json_extract(data, '$.tokens.cache.read') cache_read_tokens,
    json_extract(data, '$.tokens.cache.write') cache_write_tokens,
    json_extract(data, '$.cost') cost
from {table}
where {message_filter}
"""

ACTIVE_MESSAGE_KEYS_SQL = """
select id, time_updated
from {table}
where {message_filter}
  and case when json_valid(data) then (
      max(cast(coalesce(json_extract(data, '$.tokens.input'), 0) as integer), 0) > 0
      or max(cast(coalesce(json_extract(data, '$.tokens.output'), 0) as integer), 0) > 0
      or max(cast(coalesce(json_extract(data, '$.tokens.reasoning'), 0) as integer), 0) > 0
      or max(cast(coalesce(json_extract(data, '$.tokens.cache.read'), 0) as integer), 0) > 0
      or max(cast(coalesce(json_extract(data, '$.tokens.cache.write'), 0) as integer), 0) > 0
  ) and coalesce(
       json_extract(data, '$.time.completed'),
       json_extract(data, '$.time.created'),
       time_updated
  ) is not null end
"""


def _message_filters(capabilities: dict) -> dict[str, str]:
    filters = {}
    if capabilities["v2_compatible"]:
        filters["session_message"] = "type in ('assistant', 'compaction') and json_valid(data)"
    if capabilities["v1_compatible"]:
        filters["message"] = "case when json_valid(data) then json_extract(data, '$.role') = 'assistant' end"
        if capabilities["v2_compatible"]:
            filters["message"] = (
                "not exists (select 1 from session_message where session_message.id = message.id) and "
                + filters["message"]
            )
    return filters


def _message_inventory_digest(key_times: list[tuple[str, int]]) -> str:
    return hashlib.sha256(json.dumps(sorted(key_times), separators=(",", ":")).encode()).hexdigest()


def _read_message_updates(
    conn: sqlite3.Connection,
    message_filters: dict[str, str],
    unibase: Unibase,
    source_id: str,
    checkpoint: dict,
    full_scan: bool,
) -> tuple[list[dict], set[str], int, str | None]:
    max_updates = {
        table: _nonnegative_int(conn.execute(f"select max(time_updated) from {table}").fetchone()[0])
        for table in message_filters
    }
    latest_update = max(max_updates.values())
    previous_update = _nonnegative_int(checkpoint.get("time_updated"))
    cursor_time = 0
    if not full_scan and latest_update >= previous_update:
        cursor_time = max(previous_update - OVERLAP_MILLISECONDS, 0)

    hybrid = len(message_filters) == 2
    legacy_inventory = None
    all_event_keys = set()
    if cursor_time:
        existing_keys = unibase.source_event_keys(source_id, "opencode")
        for table, message_filter in message_filters.items():
            query = ACTIVE_MESSAGE_KEYS_SQL.format(table=table, message_filter=message_filter)
            key_times = []
            for row in conn.execute(query):
                message_id = str(row["id"] or "").strip()
                if not message_id:
                    # The fallback identity needs the complete usage projection.
                    cursor_time = 0
                    break
                key_times.append((stable_id("opencode", "message", message_id), _nonnegative_int(row["time_updated"])))
            if any(key not in existing_keys and updated_at < cursor_time for key, updated_at in key_times):
                cursor_time = 0
            if hybrid and table == "message":
                legacy_inventory = _message_inventory_digest(key_times)
                # A v2 copy can appear or disappear outside the overlap window.
                if legacy_inventory != checkpoint.get("legacy_inventory"):
                    cursor_time = 0
            if not cursor_time:
                all_event_keys.clear()
                break
            all_event_keys.update(key for key, _ in key_times)

    events = []
    legacy_key_times = []
    for table, message_filter in message_filters.items():
        if cursor_time and table == "message" and max_updates[table] < cursor_time:
            # The ID inventory still reconciles v1-only deletions in a hybrid DB.
            continue
        provider_id = "json_extract(data, '$.providerID')"
        model_id = "json_extract(data, '$.modelID')"
        if table == "session_message":
            provider_id = f"coalesce(nullif(json_extract(data, '$.model.providerID'), ''), {provider_id})"
            model_id = f"coalesce(nullif(json_extract(data, '$.model.id'), ''), {model_id})"
        params = ()
        if cursor_time:
            # Reject older rows before accessing the large JSON payloads.
            message_filter = f"time_updated >= ? and {message_filter}"
            params = (cursor_time,)
        query = MESSAGE_USAGE_SQL.format(
            table=table, message_filter=message_filter, provider_id=provider_id, model_id=model_id,
        )
        for row in conn.execute(query, params):
            event = _event_from_row(row)
            if event is None:
                continue
            events.append(event)
            all_event_keys.add(event["event_key"])
            if not cursor_time and hybrid and table == "message":
                legacy_key_times.append((event["event_key"], _nonnegative_int(row["time_updated"])))
    if not cursor_time and hybrid:
        legacy_inventory = _message_inventory_digest(legacy_key_times)
    return events, all_event_keys, latest_update, legacy_inventory


def _file_signature(stat: os.stat_result) -> list[int]:
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


def _source_signature(path: Path, db_stat: os.stat_result) -> list[list[int] | None]:
    try:
        wal_signature = _file_signature(path.with_name(path.name + "-wal").stat())
    except FileNotFoundError:
        wal_signature = None
    return [_file_signature(db_stat), wal_signature]


def _read_checkpoint(previous: dict | None) -> dict:
    if not previous or previous["parser_version"] != PARSER_VERSION:
        return {}
    try:
        checkpoint = json.loads(previous["change_cursor"] or "null")
    except (TypeError, ValueError):
        return {}
    return checkpoint if isinstance(checkpoint, dict) else {}


def _session_token_totals(conn: sqlite3.Connection, capabilities: dict) -> list | None:
    for table in ("session_v2", "session"):
        if SESSION_AGGREGATE_COLUMNS.issubset(capabilities[table]):
            return list(conn.execute(
                f"""
                select coalesce(sum(tokens_input), 0), coalesce(sum(tokens_output), 0),
                       coalesce(sum(tokens_reasoning), 0), coalesce(sum(tokens_cache_read), 0),
                       coalesce(sum(tokens_cache_write), 0)
                from {table}
                """
            ).fetchone())
    return None


def import_opencode_source(
    unibase: Unibase,
    source: dict,
    db_override: Path | None = None,
    *,
    force_full_scan: bool = False,
    non_destructive: bool = False,
) -> dict[str, int | float | str | None]:
    source_id = str(source["source_id"])
    source_root = Path(source["root_path"])
    db_path = db_override or (source_root if source_root.name == "opencode.db" else source_root / "opencode.db")
    relative_path = f'file:{stable_id("opencode", "source-file", "opencode.db")}'
    try:
        with unibase.source_transaction():
            previous = unibase.file_checkpoint(source_id, relative_path)
            checkpoint = _read_checkpoint(previous)
            stat = db_path.stat()
            signature = _source_signature(db_path, stat)
            file_identity = f"{stat.st_dev}:{stat.st_ino}"
            scan_generation = unibase.begin_source_scan(source_id)
            unchanged = (
                not force_full_scan
                and not non_destructive
                and source.get("discovery_status") == "ready"
                and not source.get("stale")
                and checkpoint.get("signature") == signature
            )
            dirty_event_keys = set()
            imported = 0
            if unchanged:
                fingerprint = previous["schema_fingerprint"]
                session_tokens = checkpoint.get("session_tokens")
            else:
                with open_source_sqlite_readonly(db_path) as conn:
                    conn.set_authorizer(_authorizer)
                    conn.execute("begin")
                    capabilities = schema_capabilities(conn)
                    if not capabilities["compatible"]:
                        raise RuntimeError("Unsupported OpenCode message schema")
                    fingerprint = capabilities["fingerprint"]
                    full_scan = (
                        force_full_scan
                        or not checkpoint
                        or source.get("stale")
                        or previous["content_hash"] != file_identity
                        or previous["schema_fingerprint"] != fingerprint
                    )
                    events, all_event_keys, latest_update, legacy_inventory = _read_message_updates(
                        conn, _message_filters(capabilities), unibase, source_id, checkpoint, full_scan,
                    )
                    session_tokens = _session_token_totals(conn, capabilities)

                # A concurrent source commit may postdate the read snapshot.
                # Cache only signatures that held across the read.
                stable_signature = (
                    signature if not non_destructive and signature == _source_signature(db_path, db_path.stat()) else None
                )
                source_file_id = unibase.upsert_source_file(
                    source_id,
                    relative_path,
                    "opencode_sqlite",
                    size=stat.st_size,
                    mtime_ns=stat.st_mtime_ns,
                    scan_generation=scan_generation,
                    parser_version=PARSER_VERSION,
                    schema_fingerprint=fingerprint,
                    content_hash=file_identity,
                    change_cursor=json.dumps({
                        "time_updated": latest_update,
                        "signature": stable_signature,
                        "legacy_inventory": legacy_inventory,
                        "session_tokens": session_tokens,
                    }),
                )
                imported = len(events)
                if non_destructive:
                    dirty_event_keys = unibase.add_events(source_id, source_file_id, events, scan_generation)
                else:
                    dirty_event_keys = unibase.replace_source_event_updates(
                        source_id, source_file_id, "opencode", events, all_event_keys, scan_generation,
                    )

            retained_paths = {relative_path}
            if non_destructive:
                retained_paths.update(unibase.source_file_keys(source_id))
            unibase.reconcile_source_files(
                source_id,
                scan_generation,
                retained_paths,
                rebuild_active=False,
                dirty_event_keys=dirty_event_keys,
                complete=not non_destructive,
            )
            with unibase.connect(readonly=True) as conn:
                event_count, *message_tokens = conn.execute(
                    """
                    select count(*), coalesce(sum(input_tokens), 0), coalesce(sum(output_tokens), 0),
                           coalesce(sum(reasoning_tokens), 0), coalesce(sum(cache_read_tokens), 0),
                           coalesce(sum(cache_write_tokens), 0)
                    from active_events where provider = 'opencode'
                    """
                ).fetchone()
            return {
                "files": 1,
                "scanned_files": int(not unchanged),
                "processed_records": imported,
                "new_events": imported,
                "events": event_count,
                "schema_fingerprint": fingerprint,
                "session_aggregate_mismatch": None if session_tokens is None else session_tokens != message_tokens,
            }
    except Exception as exc:
        unibase.mark_source_error(source_id, sanitize_error(exc) or "OpenCode import failed")
        raise
