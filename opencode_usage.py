"""Read-only reader for OpenCode-compatible SQLite usage sources."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import sqlite3
from collections.abc import Callable
from functools import partial
from pathlib import Path

from unibase import Unibase, default_opencode_data_dir, open_source_sqlite_readonly, sanitize_error, stable_id


PARSER_VERSION = 4
# This fingerprint component predates the separate parser checkpoint version.
# Keep existing OpenCode schema identities when only parsing behavior changes.
OPENCODE_FINGERPRINT_VERSION = 3
OVERLAP_MILLISECONDS = 5 * 60 * 1000
REQUIRED_MESSAGE_COLUMNS = {"id", "session_id", "time_created", "time_updated", "data"}
REQUIRED_V2_MESSAGE_COLUMNS = REQUIRED_MESSAGE_COLUMNS | {"type"}
ALLOWED_READ_TABLES = {"message", "session", "session_message", "session_v2"}
MODEL_USAGE_COLUMNS = {
    "id", "session_id", "assistant_message_id", "provider_id", "model_id", "started_at", "completed_at",
    "input_tokens", "output_tokens", "reasoning_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
}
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


def schema_capabilities(
    conn: sqlite3.Connection, *, include_unlinked_model_usage: bool = False,
    fingerprint_version: int = OPENCODE_FINGERPRINT_VERSION,
) -> dict:
    tables = ALLOWED_READ_TABLES | {"model_usage"} if include_unlinked_model_usage else ALLOWED_READ_TABLES
    columns = {
        table: sorted(row[1] for row in conn.execute(f"pragma table_info({table})"))
        for table in tables
    }
    try:
        json_supported = bool(conn.execute("select json_valid('{}')").fetchone()[0])
    except sqlite3.DatabaseError:
        json_supported = False
    v1_compatible = json_supported and REQUIRED_MESSAGE_COLUMNS.issubset(columns["message"])
    v2_compatible = json_supported and REQUIRED_V2_MESSAGE_COLUMNS.issubset(columns["session_message"])
    model_usage_compatible = include_unlinked_model_usage and MODEL_USAGE_COLUMNS.issubset(columns["model_usage"])
    fingerprint_payload = {
        **columns,
        "json": json_supported,
        "parser": fingerprint_version,
    }
    return {
        **fingerprint_payload,
        "v1_compatible": v1_compatible,
        "v2_compatible": v2_compatible,
        "model_usage_compatible": model_usage_compatible,
        "compatible": v1_compatible or v2_compatible or model_usage_compatible,
        "fingerprint": hashlib.sha256(json.dumps(fingerprint_payload, sort_keys=True).encode()).hexdigest(),
    }


def _authorizer(
    action: int, table: str | None, column: str | None, _database: str | None, _trigger: str | None,
    *, include_unlinked_model_usage: bool = False,
) -> int:
    if action == sqlite3.SQLITE_READ and table:
        if table == "model_usage" and include_unlinked_model_usage and column in MODEL_USAGE_COLUMNS:
            return sqlite3.SQLITE_OK
        if table not in ALLOWED_READ_TABLES and not table.startswith("sqlite_"):
            return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _nonnegative_int(value: object) -> int:
    try:
        return max(int(value or 0), 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def _epoch_milliseconds(value: object) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if number < 10_000_000_000:
        return number * 1000
    return number


def _usage_tokens(row: sqlite3.Row) -> tuple[int, ...]:
    return tuple(_nonnegative_int(row[key]) for key in (
        "input_tokens", "output_tokens", "reasoning_tokens", "cache_read_tokens", "cache_write_tokens",
    ))


def _usage_timestamp_ms(row: sqlite3.Row) -> int | None:
    for key in ("completed_at", "created_at", "time_updated"):
        timestamp_ms = _epoch_milliseconds(row[key])
        if timestamp_ms is not None and (timestamp_ms or key == "time_updated") and (
            -62135596800 <= timestamp_ms // 1000 <= 253402300799
        ):
            return timestamp_ms
    return None


def _event_from_row(
    row: sqlite3.Row, *, provider: str, semantics: str, normalize_provider_id: Callable | None,
    ledger: bool = False,
) -> dict | None:
    tokens = _usage_tokens(row)
    if not any(tokens):
        return None
    input_tokens, output_tokens, reasoning_tokens, cache_read_tokens, cache_write_tokens = tokens
    timestamp_ms = _usage_timestamp_ms(row)
    if timestamp_ms is None:
        return None
    occurred_at = timestamp_ms // 1000
    try:
        timestamp_utc = dt.datetime.fromtimestamp(occurred_at, dt.timezone.utc).isoformat().replace("+00:00", "Z")
    except (ValueError, OverflowError, OSError):
        return None
    provider_id = (
        normalize_provider_id(row["provider_id"]) if normalize_provider_id
        else str(row["provider_id"] or provider).strip() or provider
    )
    raw_model = row["model_id"]
    model_id = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else "(unknown)"
    session_id = (row["session_id"] or row["id"]) if ledger else row["session_id"]
    stream_key = stable_id(provider, "session", session_id)
    message_id = str(row["assistant_message_id"] or "").strip() if ledger else str(row["id"] or "").strip()
    if not message_id and not ledger and provider == "opencode":
        identity_provider_id = str(row["legacy_provider_id"] or provider).strip() or provider
        identity_model_id = str(row["legacy_model_id"] or "(unknown)").strip() or "(unknown)"
    else:
        identity_provider_id = provider_id
        identity_model_id = model_id
    identity = message_id or json.dumps(
        {
            "stream": stream_key,
            "time": timestamp_ms,
            "provider": identity_provider_id,
            "model": identity_model_id,
            "tokens": tokens,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    event_key = (
        stable_id(provider, "model_usage", row["id"]) if ledger and not message_id
        else stable_id(provider, "message", identity)
    )
    cost_value = row["cost"]
    try:
        cost = float(cost_value) if cost_value is not None else None
    except (TypeError, ValueError):
        cost = None
    has_recorded_cost = cost is not None and cost > 0
    return {
        "provider": provider,
        "event_key": event_key,
        "stream_key": stream_key,
        "timestamp_utc": timestamp_utc,
        "occurred_at": occurred_at,
        "model": model_id,
        "native_provider_id": provider_id,
        "semantics": semantics,
        "classification": "usage_update",
        "input_tokens": input_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_write_tokens": cache_write_tokens,
        "output_tokens": output_tokens,
        "reasoning_tokens": reasoning_tokens,
        "cost_usd": cost if has_recorded_cost else None,
        "cost_kind": "recorded" if has_recorded_cost else "unavailable",
    }


MESSAGE_TOKEN_COLUMNS_SQL = """
    json_extract(data, '$.time.completed') completed_at,
    json_extract(data, '$.time.created') created_at,
    json_extract(data, '$.tokens.input') input_tokens,
    json_extract(data, '$.tokens.output') output_tokens,
    json_extract(data, '$.tokens.reasoning') reasoning_tokens,
    json_extract(data, '$.tokens.cache.read') cache_read_tokens,
    json_extract(data, '$.tokens.cache.write') cache_write_tokens
"""

MESSAGE_USAGE_SQL = f"""
select id, session_id, time_updated, {{provider_id}} provider_id, {{model_id}} model_id,
    {{legacy_provider_id}} legacy_provider_id, {{legacy_model_id}} legacy_model_id,
    {MESSAGE_TOKEN_COLUMNS_SQL},
    json_extract(data, '$.cost') cost
from {{table}}
where {{message_filter}}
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

ACTIVE_MESSAGE_USAGE_SQL = f"""
select id, time_updated, {MESSAGE_TOKEN_COLUMNS_SQL}
from {{table}} where {{message_filter}}
"""

MODEL_USAGE_SQL = """
select id, session_id, assistant_message_id, provider_id, model_id, completed_at,
    started_at created_at, null time_updated, input_tokens, output_tokens, reasoning_tokens,
    cache_creation_input_tokens cache_write_tokens, cache_read_input_tokens cache_read_tokens, null cost
from model_usage
"""

def _json_text_expr(path: str) -> str:
    return f"case when json_type(data, '{path}') = 'text' then nullif(trim(json_extract(data, '{path}')), '') end"


V1_LEGACY_PROVIDER_ID_SQL = "json_extract(data, '$.providerID')"
V1_LEGACY_MODEL_ID_SQL = "json_extract(data, '$.modelID')"
V2_LEGACY_PROVIDER_ID_SQL = f"coalesce(nullif(json_extract(data, '$.model.providerID'), ''), {V1_LEGACY_PROVIDER_ID_SQL})"
V2_LEGACY_MODEL_ID_SQL = f"coalesce(nullif(json_extract(data, '$.model.id'), ''), {V1_LEGACY_MODEL_ID_SQL})"

V1_PROVIDER_ID_SQL = f"coalesce({_json_text_expr('$.providerID')}, {_json_text_expr('$.providerId')})"
V1_MODEL_ID_SQL = f"coalesce({_json_text_expr('$.modelID')}, {_json_text_expr('$.modelId')})"
V2_PROVIDER_ID_SQL = (
    f"coalesce({_json_text_expr('$.model.providerID')}, "
    f"{_json_text_expr('$.model.providerId')}, {V1_PROVIDER_ID_SQL})"
)
V2_MODEL_ID_SQL = f"coalesce({_json_text_expr('$.model.id')}, {V1_MODEL_ID_SQL})"


def _read_ledger_events(
    conn: sqlite3.Connection, active_message_ids: set[str], build_event: Callable,
) -> tuple[list[dict], set[str]]:
    events = []
    orphans = {}
    for row in conn.execute(MODEL_USAGE_SQL):
        message_id = str(row["assistant_message_id"] or "").strip()
        if message_id in active_message_ids:
            continue
        event = build_event(row, ledger=True)
        if event is None:
            continue
        if not message_id:
            events.append(event)
            continue
        rank = (_usage_timestamp_ms(row), str(row["id"]))
        previous = orphans.get(message_id)
        if previous is None or rank > previous[0]:
            orphans[message_id] = (rank, event)
    orphan_events = [event for _, event in orphans.values()]
    return events + orphan_events, {event["event_key"] for event in orphan_events}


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
    *,
    provider: str,
    build_event: Callable,
    active_message_ids: set[str] | None,
) -> tuple[list[dict], set[str], int, str | None]:
    max_updates = {
        table: _nonnegative_int(conn.execute(f"select max(time_updated) from {table}").fetchone()[0])
        for table in message_filters
    }
    latest_update = max(max_updates.values(), default=0)
    previous_update = _nonnegative_int(checkpoint.get("time_updated"))
    cursor_time = 0
    if not full_scan and latest_update >= previous_update:
        cursor_time = max(previous_update - OVERLAP_MILLISECONDS, 0)

    hybrid = len(message_filters) == 2
    legacy_inventory = None
    all_event_keys = set()
    if cursor_time:
        existing_keys = unibase.source_event_keys(source_id, provider)
        # A ledger fallback may already own a message key, even though the
        # corresponding message has never been projected from this source.
        existing_keys.difference_update(checkpoint.get("orphan_event_keys", ()))
        for table, message_filter in message_filters.items():
            inventory_sql = ACTIVE_MESSAGE_KEYS_SQL if active_message_ids is None else ACTIVE_MESSAGE_USAGE_SQL
            query = inventory_sql.format(table=table, message_filter=message_filter)
            key_times = []
            for row in conn.execute(query):
                if active_message_ids is not None and (not any(_usage_tokens(row)) or _usage_timestamp_ms(row) is None):
                    continue
                message_id = str(row["id"] or "").strip()
                if not message_id:
                    # The fallback identity needs the complete usage projection.
                    cursor_time = 0
                    break
                key_times.append((stable_id(provider, "message", message_id), _nonnegative_int(row["time_updated"])))
                if active_message_ids is not None:
                    active_message_ids.add(message_id)
            if any(key not in existing_keys and updated_at < cursor_time for key, updated_at in key_times):
                cursor_time = 0
            if hybrid and table == "message":
                legacy_inventory = _message_inventory_digest(key_times)
                # A v2 copy can appear or disappear outside the overlap window.
                if legacy_inventory != checkpoint.get("legacy_inventory"):
                    cursor_time = 0
            if not cursor_time:
                all_event_keys.clear()
                if active_message_ids is not None:
                    active_message_ids.clear()
                break
            all_event_keys.update(key for key, _ in key_times)

    events = []
    legacy_key_times = []
    for table, message_filter in message_filters.items():
        if cursor_time and table == "message" and max_updates[table] < cursor_time:
            # The ID inventory still reconciles v1-only deletions in a hybrid DB.
            continue
        is_v2 = table == "session_message"
        provider_id = V2_PROVIDER_ID_SQL if is_v2 else V1_PROVIDER_ID_SQL
        model_id = V2_MODEL_ID_SQL if is_v2 else V1_MODEL_ID_SQL
        legacy_provider_id = V2_LEGACY_PROVIDER_ID_SQL if is_v2 else V1_LEGACY_PROVIDER_ID_SQL
        legacy_model_id = V2_LEGACY_MODEL_ID_SQL if is_v2 else V1_LEGACY_MODEL_ID_SQL
        params = ()
        if cursor_time:
            # Reject older rows before accessing the large JSON payloads.
            message_filter = f"time_updated >= ? and {message_filter}"
            params = (cursor_time,)
        query = MESSAGE_USAGE_SQL.format(
            table=table, message_filter=message_filter, provider_id=provider_id, model_id=model_id,
            legacy_provider_id=legacy_provider_id, legacy_model_id=legacy_model_id,
        )
        for row in conn.execute(query, params):
            event = build_event(row)
            if event is None:
                continue
            events.append(event)
            all_event_keys.add(event["event_key"])
            if active_message_ids is not None:
                message_id = str(row["id"] or "").strip()
                if message_id:
                    active_message_ids.add(message_id)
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


def _read_checkpoint(previous: dict | None, parser_version: int) -> dict:
    if not previous or previous["parser_version"] != parser_version:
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
    return import_usage_sqlite_source(
        unibase, source, db_override,
        provider="opencode", default_db_name="opencode.db", file_kind="opencode_sqlite",
        semantics="opencode_recorded", parser_version=PARSER_VERSION,
        force_full_scan=force_full_scan, non_destructive=non_destructive,
    )


def import_usage_sqlite_source(
    unibase: Unibase,
    source: dict,
    db_override: Path | None = None,
    *,
    provider: str,
    default_db_name: str,
    file_kind: str,
    semantics: str,
    parser_version: int,
    include_unlinked_model_usage: bool = False,
    normalize_provider_id: Callable[[object], str] | None = None,
    force_full_scan: bool = False,
    non_destructive: bool = False,
) -> dict[str, int | float | str | None]:
    source_id = str(source["source_id"])
    source_root = Path(source["root_path"])
    db_path = db_override or (source_root if source_root.name == default_db_name else source_root / default_db_name)
    relative_path = f'file:{stable_id(provider, "source-file", default_db_name)}'
    build_event = partial(
        _event_from_row, provider=provider, semantics=semantics, normalize_provider_id=normalize_provider_id,
    )
    try:
        with unibase.source_transaction():
            previous = unibase.file_checkpoint(source_id, relative_path)
            checkpoint = _read_checkpoint(previous, parser_version)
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
                provider_name = "OpenCode" if provider == "opencode" else "ZCode"
                try:
                    with open_source_sqlite_readonly(db_path) as conn:
                        conn.set_authorizer(partial(_authorizer, include_unlinked_model_usage=include_unlinked_model_usage))
                        conn.execute("begin")
                        capabilities = schema_capabilities(
                            conn, include_unlinked_model_usage=include_unlinked_model_usage,
                            fingerprint_version=OPENCODE_FINGERPRINT_VERSION if provider == "opencode" else parser_version,
                        )
                        if not capabilities["compatible"]:
                            raise RuntimeError(f"Unsupported {provider_name} message schema")
                        fingerprint = capabilities["fingerprint"]
                        full_scan = (
                            force_full_scan
                            or not checkpoint
                            or source.get("stale")
                            or previous["content_hash"] != file_identity
                            or previous["schema_fingerprint"] != fingerprint
                            or (include_unlinked_model_usage and checkpoint.get("signature") is None)
                        )
                        active_message_ids = set() if capabilities["model_usage_compatible"] else None
                        events, all_event_keys, latest_update, legacy_inventory = _read_message_updates(
                            conn, _message_filters(capabilities), unibase, source_id, checkpoint, full_scan,
                            provider=provider, build_event=build_event, active_message_ids=active_message_ids,
                        )
                        orphan_event_keys = set()
                        if active_message_ids is not None:
                            ledger_events, orphan_event_keys = _read_ledger_events(conn, active_message_ids, build_event)
                            events.extend(ledger_events)
                            all_event_keys.update(event["event_key"] for event in ledger_events)
                        # ZCode session counters need not cover its independent usage ledger.
                        session_tokens = None if include_unlinked_model_usage else _session_token_totals(conn, capabilities)
                except UnicodeDecodeError:
                    raise RuntimeError(f"Unreadable text encoding in {provider_name} usage database") from None
                except sqlite3.Error as exc:
                    if "decode" in str(exc).lower():
                        raise RuntimeError(f"Unreadable text encoding in {provider_name} usage database") from None
                    raise RuntimeError(f"Could not read {provider_name} usage database") from None

                # A concurrent source commit may postdate the read snapshot.
                # Cache only signatures that held across the read.
                stable_signature = (
                    signature if not non_destructive and signature == _source_signature(db_path, db_path.stat()) else None
                )
                cursor = {
                    "time_updated": latest_update,
                    "signature": stable_signature,
                    "legacy_inventory": legacy_inventory,
                    "session_tokens": session_tokens,
                }
                if orphan_event_keys:
                    cursor["orphan_event_keys"] = sorted(orphan_event_keys)
                source_file_id = unibase.upsert_source_file(
                    source_id,
                    relative_path,
                    file_kind,
                    size=stat.st_size,
                    mtime_ns=stat.st_mtime_ns,
                    scan_generation=scan_generation,
                    parser_version=parser_version,
                    schema_fingerprint=fingerprint,
                    content_hash=file_identity,
                    change_cursor=json.dumps(cursor),
                )
                imported = len(events)
                if non_destructive:
                    dirty_event_keys = unibase.add_events(source_id, source_file_id, events, scan_generation)
                else:
                    dirty_event_keys = unibase.replace_source_event_updates(
                        source_id, source_file_id, provider, events, all_event_keys, scan_generation,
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
            aggregate_mismatch = None
            with unibase.connect(readonly=True) as conn:
                if session_tokens is not None and not conn.execute(
                    "select 1 from sources where provider = ? and enabled and source_id != ? limit 1",
                    (provider, source_id),
                ).fetchone() and source["enabled"]:
                    event_count, *message_tokens = conn.execute(
                        """
                        select count(*), coalesce(sum(input_tokens), 0), coalesce(sum(output_tokens), 0),
                               coalesce(sum(reasoning_tokens), 0), coalesce(sum(cache_read_tokens), 0),
                               coalesce(sum(cache_write_tokens), 0)
                        from active_events where provider = ?
                        """,
                        (provider,),
                    ).fetchone()
                    aggregate_mismatch = session_tokens != message_tokens
                else:
                    event_count = conn.execute("select count(*) from active_events where provider = ?", (provider,)).fetchone()[0]
            return {
                "files": 1,
                "scanned_files": int(not unchanged),
                "processed_records": imported,
                "new_events": imported,
                "events": event_count,
                "schema_fingerprint": fingerprint,
                "session_aggregate_mismatch": aggregate_mismatch,
            }
    except Exception as exc:
        unibase.mark_source_error(source_id, sanitize_error(exc) or f"{provider} import failed")
        raise
