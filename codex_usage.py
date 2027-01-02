"""Codex rollout discovery, telemetry reconstruction, and Unibase ingestion."""

from __future__ import annotations

import datetime as dt
import contextlib
import hashlib
import json
import os
import re
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import chain, islice
from pathlib import Path, PurePath, PureWindowsPath

from unibase import (
    FileProgress,
    Unibase,
    open_source_sqlite_readonly,
    sanitize_error,
    stable_id,
    track_source_files,
)


KEY_SCHEMA_VERSION = 1
# Windows v4 could checkpoint both aliases and miss the state model.
PARSER_VERSION = 5 if os.name == "nt" else 4
PENDING_STATE_MODEL = "pending-state-model"
METADATA_LINES = 80
DEDUP_USAGE_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)
ROLLOUT_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
ROLLOUT_FILENAME = re.compile(r"^rollout-.*\.jsonl(?:\.zst)?$")


def logical_rollout_path(path: Path) -> Path:
    return path.with_suffix("") if path.name.endswith(".jsonl.zst") else path


def _path_key(path: PurePath) -> PurePath:
    """Compare resolved Windows aliases without changing paths used for I/O."""
    if isinstance(path, PureWindowsPath) and path.is_absolute():
        drive = path.drive
        if drive.startswith("\\\\?\\"):
            if re.fullmatch(r"[A-Za-z]:", drive[4:]):
                return PureWindowsPath(str(path)[4:])
            if drive[4:8].upper() == "UNC\\":
                return PureWindowsPath("\\\\" + str(path)[8:])
    return path


def available_rollout_path(path: Path) -> Path:
    logical = logical_rollout_path(path)
    return logical if logical.is_file() else Path(str(logical) + ".zst")


@contextlib.contextmanager
def open_rollout_text(path: Path, *, validate: bool = True):
    if not path.name.endswith(".jsonl.zst"):
        with path.open(encoding="utf-8", errors="replace") as handle:
            yield handle
        return
    with path.open("rb") as compressed:
        try:
            process = subprocess.Popen(
                ["zstd", "-d", "-c", "-q"], stdin=compressed,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace",
            )
        except FileNotFoundError as exc:
            raise RuntimeError("Reading compressed Codex rollouts requires the zstd command; install Zstandard") from exc
    try:
        with process.stdout as handle:
            yield handle
            if validate and process.wait() != 0:
                raise RuntimeError("Cannot decompress Codex rollout: corrupt or incomplete Zstandard data")
    finally:
        # Metadata reads only the header; stop the producer without buffering
        # the remaining transcript or leaving a blocked subprocess behind.
        if process.poll() is None:
            process.terminate()
        process.wait()


def canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def normalize_dedup_usage(value: object) -> tuple[int, int, int, int, int]:
    usage = value if isinstance(value, dict) else {}
    return tuple(int(usage.get(name) or 0) for name in DEDUP_USAGE_FIELDS)


def make_dedup_key(usage: object, rate_limits: object) -> str:
    # Deliberately global across sessions and backups: child rollouts may copy
    # parent telemetry. See README's Codex accounting policy before changing it.
    canonical = canonical_json({"usage": normalize_dedup_usage(usage), "rate_limits": rate_limits})
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def usage_event(
    stream_key: str,
    model: str,
    timestamp: str,
    usage: dict[str, int],
    source: str,
    classification: str,
    response_id: str | None = None,
) -> dict:
    raw_input = usage["input_tokens"]
    cache_read = usage["cached_input_tokens"]
    occurred_at = int(dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp())
    return {
        "stream_key": stream_key,
        "timestamp_utc": dt.datetime.fromtimestamp(occurred_at, dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "occurred_at": occurred_at,
        "model": model,
        "source": source,
        "classification": classification,
        "response_id": response_id,
        "input_tokens": max(raw_input - cache_read, 0),
        "cache_read_tokens": cache_read,
        "cache_write_tokens": 0,
        "output_tokens": usage["output_tokens"],
        "reasoning_tokens": usage["reasoning_output_tokens"],
    }


def scan_rollout_deduplicated_usage(
    rollout_path: Path, stream_key: str, model: str, *, lines: Iterable[str] | None = None,
) -> dict:
    usage_events = []
    diagnostics = {
        "processed_lines": 0,
        "malformed_lines": 0,
        "token_count_events": 0,
        "minimum_timestamp": None,
        "maximum_timestamp": None,
    }
    with (open_rollout_text(rollout_path) if lines is None else contextlib.nullcontext(lines)) as handle:
        for line_number, line in enumerate(handle, 1):
            diagnostics["processed_lines"] += 1
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                diagnostics["malformed_lines"] += 1
                continue
            if not isinstance(item, dict):
                diagnostics["malformed_lines"] += 1
                continue
            payload = item.get("payload") or {}
            if not isinstance(payload, dict):
                diagnostics["malformed_lines"] += 1
                continue
            if item.get("type") in {"session_meta", "turn_context"}:
                historical_model = payload.get("model") if isinstance(payload, dict) else None
                if isinstance(historical_model, str) and historical_model.strip():
                    model = historical_model.strip()
                continue
            if item.get("type") != "event_msg":
                continue
            if not isinstance(payload, dict) or payload.get("type") != "token_count":
                continue
            diagnostics["token_count_events"] += 1
            info = payload.get("info") or {}
            usage_value = info.get("last_token_usage") if isinstance(info, dict) else None
            try:
                normalized = normalize_dedup_usage(usage_value)
            except (TypeError, ValueError):
                continue
            timestamp = item.get("timestamp")
            if not isinstance(timestamp, str) or not timestamp:
                continue
            usage = dict(zip(DEDUP_USAGE_FIELDS, normalized))
            try:
                event = usage_event(stream_key, model, timestamp, usage, "deduplicated", "usage_update")
            except ValueError:
                continue
            event["input_tokens"] = max(normalized[0] - normalized[1], 0)
            event["dedup_key"] = make_dedup_key(usage_value, payload.get("rate_limits"))
            event["source_line"] = line_number
            usage_events.append(event)
            normalized_timestamp = event["timestamp_utc"]
            if diagnostics["minimum_timestamp"] is None or normalized_timestamp < diagnostics["minimum_timestamp"]:
                diagnostics["minimum_timestamp"] = normalized_timestamp
            if diagnostics["maximum_timestamp"] is None or normalized_timestamp > diagnostics["maximum_timestamp"]:
                diagnostics["maximum_timestamp"] = normalized_timestamp
    return {"usage_events": usage_events, "diagnostics": diagnostics}


def codex_usage_files(root: Path) -> list[Path]:
    sessions = root / "sessions"
    files = {}
    for path in sorted(sessions.glob("**/rollout-*.jsonl*")) if sessions.is_dir() else []:
        if path.is_file() and ROLLOUT_FILENAME.fullmatch(path.name):
            # Prefer plain JSONL when both representations exist.
            files.setdefault(logical_rollout_path(path), path)
    return sorted(files.values())


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def rollout_metadata(path: Path, content_hash: str) -> tuple[str, str]:
    with open_rollout_text(path, validate=False) as handle:
        return _rollout_metadata_from_lines(path, content_hash, islice(handle, METADATA_LINES))


def _rollout_metadata_from_lines(path: Path, content_hash: str, lines: Iterable[str]) -> tuple[str, str]:
    session_id = None
    model = None
    for line in lines:
        if "session_meta" not in line and '"model"' not in line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(item, dict):
            continue
        payload = item.get("payload") or {}
        if not isinstance(payload, dict):
            continue
        if payload.get("type") == "session_meta" or item.get("type") == "session_meta":
            session_id = payload.get("id") or payload.get("session_id")
        model = payload.get("model") or model
        if session_id and model:
            break
    if not session_id:
        match = ROLLOUT_UUID.search(str(path).replace("\\", "/"))
        session_id = match.group(0) if match else content_hash
    return stable_id("codex", "stream", session_id), str(model or "(unknown)")


def _validated_state_rollout(value: object) -> tuple[Path, Path] | None:
    if not isinstance(value, str) or not value:
        return None
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or not ROLLOUT_FILENAME.fullmatch(path.name):
        return None
    session_indexes = [
        index for index, part in enumerate(path.parts)
        if part in {"sessions", "archived_sessions"}
    ]
    if not session_indexes:
        return None
    try:
        sessions_root = Path(*path.parts[: session_indexes[-1] + 1]).resolve()
        resolved = path.resolve()
        if not ROLLOUT_FILENAME.fullmatch(resolved.name):
            return None
        _path_key(resolved).relative_to(_path_key(sessions_root))
    except (OSError, RuntimeError, ValueError):
        return None
    return resolved, sessions_root


@dataclass(frozen=True)
class _StateRollout:
    path: Path
    sessions_root: Path
    model: str

    def external_key(self) -> str:
        root = _path_key(self.sessions_root)
        relative = _path_key(self.path).relative_to(root).as_posix()
        root_key = stable_id("codex", "rollout-root", str(root))
        file_key = stable_id("codex", "source-file", relative)
        return f"external:{root_key}:{file_key}"

    def confined(self, physical: Path) -> bool:
        # A compressed sibling may itself be a link outside the validated root.
        try:
            return _path_key(physical.resolve()).is_relative_to(_path_key(self.sessions_root))
        except (OSError, RuntimeError, ValueError):
            return False


def _state_rollouts(state_path: Path) -> tuple[dict[PurePath, _StateRollout], bool]:
    if not state_path.is_file():
        return {}, False
    try:
        with open_source_sqlite_readonly(state_path) as conn:
            columns = {row[1] for row in conn.execute("pragma table_info(threads)")}
            if "rollout_path" not in columns:
                return {}, False
            model_sql = "model" if "model" in columns else "null"
            rows = conn.execute(
                f"select rollout_path, {model_sql} model from threads where rollout_path != ''"
            ).fetchall()
    except Exception:
        return {}, False

    rollouts: dict[PurePath, _StateRollout] = {}
    complete = True
    for row in rows:
        validated = _validated_state_rollout(row["rollout_path"])
        if validated is None:
            complete = False
            continue
        path, sessions_root = validated
        path = logical_rollout_path(path)
        key = _path_key(path)
        # Keep an extended spelling when both are present, even beyond MAX_PATH.
        previous = rollouts.get(key)
        if previous and previous.path != key:
            path, sessions_root = previous.path, previous.sessions_root
        model = str(row["model"] or "(unknown)")
        if previous and model == "(unknown)":
            model = previous.model
        rollouts[key] = _StateRollout(path, sessions_root, model)
    return rollouts, complete


def rollout_id_hash(path: Path) -> str:
    identity = str(_path_key(logical_rollout_path(path.resolve())))
    return hashlib.sha256(f"codex:rollout:{identity}".encode()).hexdigest()


def read_rollout_events(
    path: Path, content_hash: str, model: str | None = None, *, identity_path: Path | None = None,
) -> tuple[list[dict], dict]:
    with open_rollout_text(path) as handle:
        header = list(islice(handle, METADATA_LINES))
        stream_key, metadata_model = _rollout_metadata_from_lines(identity_path or path, content_hash, header)
        telemetry = scan_rollout_deduplicated_usage(path, stream_key, model or metadata_model, lines=chain(header, handle))
    events = [{
        "provider": "codex", "event_key": item["dedup_key"], "stream_key": stream_key,
        "timestamp_utc": item["timestamp_utc"], "occurred_at": item["occurred_at"],
        "model": item["model"], "native_provider_id": "openai",
        "semantics": "codex_global_dedup", "classification": item["classification"],
        "input_tokens": item["input_tokens"], "cache_read_tokens": item["cache_read_tokens"],
        "cache_write_tokens": 0, "output_tokens": item["output_tokens"],
        "reasoning_tokens": item["reasoning_tokens"], "cost_usd": None, "cost_kind": "unavailable",
    } for item in telemetry["usage_events"]]
    return events, telemetry["diagnostics"]


def import_codex_source(
    unibase: Unibase,
    source: dict,
    *,
    state_path: Path | None = None,
    require_state_inventory: bool = False,
    force_full_scan: bool = False,
    non_destructive: bool = False,
    on_progress: FileProgress | None = None,
) -> dict[str, object]:
    source_id = str(source["source_id"])
    root = Path(source["root_path"])
    if not root.is_dir():
        error = FileNotFoundError("Codex source is unavailable")
        unibase.mark_source_error(source_id, error)
        raise error
    default_files = codex_usage_files(root)
    is_live = source.get("kind") == "live"
    state_rollouts, state_inventory_complete = _state_rollouts(
        state_path or root / "state_5.sqlite"
    )
    backup_models = {key.name: entry.model for key, entry in state_rollouts.items()} if not is_live else {}

    inventory: list[tuple[Path, str]] = []
    default_paths = set()
    for path in default_files:
        resolved = logical_rollout_path(path.resolve())
        default_paths.add(_path_key(resolved))
        relative = logical_rollout_path(path).relative_to(root).as_posix()
        inventory.append((path, f'file:{stable_id("codex", "source-file", relative)}'))
    retired_rollouts: dict[str, set[str]] = {}
    retired_watch: dict[str, set[str]] = {}
    if is_live:
        with unibase.connect(readonly=True) as conn:
            for meta_key, target in (("retired_codex_rollouts", retired_rollouts), ("retired_codex_catalog", retired_watch)):
                row = conn.execute("select value from meta where key = ?", (meta_key,)).fetchone()
                if row:
                    parsed = json.loads(row[0])
                    if isinstance(parsed, dict):
                        for k, v in parsed.items():
                            if v:
                                target.setdefault(str(k), set()).update(str(d) for d in v)
                    elif isinstance(parsed, list):
                        for k in parsed:
                            target.setdefault(str(k), set())
        for k, v in retired_rollouts.items():
            retired_watch.setdefault(k, set()).update(v)
    for path in (sorted(state_rollouts) if is_live else []):
        if path in default_paths:
            continue
        entry = state_rollouts[path]
        resolved = entry.path
        physical = available_rollout_path(resolved)
        if not physical.is_file():
            if physical.exists() or physical.is_symlink() or not retired_rollouts.get(rollout_id_hash(resolved)):
                state_inventory_complete = False
            continue
        if not entry.confined(physical):
            state_inventory_complete = False
            continue
        inventory.append((physical, entry.external_key()))

    if require_state_inventory and not state_inventory_complete:
        raise RuntimeError("Codex state inventory is unavailable or incomplete")

    scan_generation = unibase.begin_source_scan(source_id)
    parser_version = PARSER_VERSION
    seen_paths = []
    parsed_files = 0
    imported = 0
    processed_lines = 0
    malformed_lines = 0
    token_count_events = 0
    minimum_timestamp = None
    maximum_timestamp = None
    dirty_event_keys: set[tuple[str, str]] = set()
    revoked_retired_rollouts: dict[str, str] = {}
    try:
        checkpoints = unibase.file_checkpoints(source_id)
        for path, file_key in track_source_files(inventory, on_progress):
            seen_paths.append(file_key)
            stat = path.stat()
            previous = checkpoints.get(file_key)
            logical = logical_rollout_path(path.resolve())
            rhash = rollout_id_hash(logical) if is_live and retired_watch else ""
            watch_digests = retired_watch.get(rhash) if rhash else None
            content_hash: str | None = None
            entry = state_rollouts.get(_path_key(logical))
            missing_model = is_live and parser_version == 5 and (not entry or entry.model == "(unknown)")
            previous_version = previous["parser_version"] if previous else None
            # Keep unchanged v4 data until state can supply its fallback. New
            # or changed files still import now and retry once a model appears.
            defer_upgrade = missing_model and not state_inventory_complete and previous_version == 4
            retry_model = previous and previous["change_cursor"] == PENDING_STATE_MODEL and not missing_model
            reusable = (
                previous and not force_full_scan and not retry_model
                and (previous_version == parser_version or defer_upgrade)
            )
            if (
                reusable
                and int(previous["size"]) == stat.st_size
                and int(previous["mtime_ns"]) == stat.st_mtime_ns
            ):
                if watch_digests is None:
                    continue
                content_hash = _file_hash(path)
                if content_hash not in watch_digests:
                    revoked_retired_rollouts[rhash] = content_hash
                if previous.get("content_hash") == content_hash:
                    continue
            if content_hash is None:
                content_hash = _file_hash(path)
            if watch_digests is not None and content_hash not in watch_digests:
                revoked_retired_rollouts[rhash] = content_hash
            unchanged = bool(
                reusable
                and previous.get("content_hash") == content_hash
                and int(previous["size"]) == stat.st_size
            )
            if unchanged:
                unibase.upsert_source_file(
                    source_id, file_key, "codex_rollout", size=stat.st_size, mtime_ns=stat.st_mtime_ns,
                    complete_offset=stat.st_size, content_hash=content_hash, scan_generation=scan_generation,
                    parser_version=previous_version, change_cursor=previous["change_cursor"],
                )
                continue
            unibase.register_content_blob(content_hash, stat.st_size, "codex", parser_version)
            source_file_id = int(previous["source_file_id"]) if previous else unibase.upsert_source_file(
                source_id, file_key, "codex_rollout", size=0, mtime_ns=0, content_hash=None,
                scan_generation=scan_generation, parser_version=parser_version,
            )
            parsed_events, diagnostics = read_rollout_events(
                path, content_hash, entry.model if entry else backup_models.get(logical.name),
            )
            processed_lines += int(diagnostics["processed_lines"])
            malformed_lines += int(diagnostics["malformed_lines"])
            token_count_events += int(diagnostics["token_count_events"])
            file_minimum = diagnostics["minimum_timestamp"]
            file_maximum = diagnostics["maximum_timestamp"]
            if file_minimum and (minimum_timestamp is None or file_minimum < minimum_timestamp):
                minimum_timestamp = file_minimum
            if file_maximum and (maximum_timestamp is None or file_maximum > maximum_timestamp):
                maximum_timestamp = file_maximum
            imported += len(parsed_events)
            if non_destructive:
                dirty_event_keys.update(
                    unibase.add_events(source_id, source_file_id, parsed_events, scan_generation)
                )
            else:
                dirty_event_keys.update(
                    unibase.replace_source_file_events(source_id, source_file_id, parsed_events, scan_generation)
                )
            unibase.upsert_source_file(
                source_id, file_key, "codex_rollout", size=stat.st_size, mtime_ns=stat.st_mtime_ns,
                complete_offset=stat.st_size, content_hash=content_hash, scan_generation=scan_generation,
                parser_version=parser_version, change_cursor=PENDING_STATE_MODEL if missing_model else None,
            )
            parsed_files += 1
        if revoked_retired_rollouts:
            from local_archives import revoke_codex_rollout_retirement
            revoke_codex_rollout_retirement(unibase, revoked_retired_rollouts)
        if is_live and not state_inventory_complete:
            # Missing state entries can refer to ordinary sessions too. Until
            # the inventory is complete, absence is not evidence of deletion.
            seen_paths.extend(
                key for key in unibase.source_file_keys(source_id, file_kind="codex_rollout")
            )
        if non_destructive:
            seen_paths.extend(key for key in unibase.source_file_keys(source_id) if key not in seen_paths)
        unibase.reconcile_source_files(
            source_id,
            scan_generation,
            seen_paths,
            rebuild_active=False,
            dirty_event_keys=dirty_event_keys,
            complete=not non_destructive and (not is_live or state_inventory_complete),
        )
        if is_live and not state_inventory_complete:
            unibase.mark_source_error(source_id, "Codex state inventory is incomplete; retained committed data")
        unique_usage_records = unibase.active_event_count("codex")
        return {
            "files": len(set(seen_paths)),
            "scanned_files": parsed_files,
            "processed_files": parsed_files,
            "processed_lines": processed_lines,
            "malformed_lines": malformed_lines,
            "token_count_events": token_count_events,
            "unique_usage_records": unique_usage_records,
            "duplicate_usage_events": max(token_count_events - unique_usage_records, 0),
            "minimum_timestamp": minimum_timestamp,
            "maximum_timestamp": maximum_timestamp,
            "processed_records": imported,
            "new_events": imported,
            "events": unique_usage_records,
        }
    except Exception as exc:
        unibase.mark_source_error(source_id, sanitize_error(exc) or "Codex import failed")
        raise
