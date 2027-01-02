"""Discover Antigravity transcripts and import usage metadata into Unibase."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
from collections.abc import Iterable
from itertools import chain
from pathlib import Path
from typing import BinaryIO

from unibase import (
    ANTIGRAVITY_TRANSCRIPT_GLOB,
    OPERATION_LOCKS,
    FileProgress,
    Unibase,
    default_antigravity_data_dir,
    sanitize_error,
    track_source_files,
    stable_id,
)


KEY_SCHEMA_VERSION = 1
PARSER_VERSION = 2
EFFORT_SUFFIX = re.compile(r"-(low|medium|high|xhigh|minimal|max)$", re.IGNORECASE)


def resolve_antigravity_dir(
    cli_value: Path | str | None = None, environ: dict[str, str] | None = None,
) -> Path:
    return Path(cli_value).expanduser() if cli_value else default_antigravity_data_dir(environ)


def default_antigravity_extra_roots(
    primary_root: Path, environ: dict[str, str] | None = None,
) -> list[Path]:
    primary = primary_root.expanduser().resolve()
    if primary != default_antigravity_data_dir(environ).resolve():
        return []
    home = Path.home()
    cli_root = home / ".gemini" / "antigravity-cli"
    acp_roots = (home / ".t3" / "userdata" / "providers" / "antigravity").glob("*/antigravity-acp")
    return [root for root in chain((cli_root,), sorted(acp_roots)) if root.is_dir() and root.resolve() != primary]


def antigravity_usage_files(
    root: Path,
    *,
    include_default_extras: bool = False,
    extra_roots: Iterable[Path] | None = None,
) -> list[tuple[Path, str, str]]:
    if extra_roots is None and include_default_extras:
        extra_roots = default_antigravity_extra_roots(root)
    entries = []
    seen_roots = set()
    for index, data_root in enumerate(chain((root,), extra_roots or ())):
        data_root = data_root.expanduser()
        resolved = data_root.resolve()
        if resolved in seen_roots:
            continue
        seen_roots.add(resolved)
        prefix = f'external:{stable_id("antigravity", "root", str(resolved))}:' if index else "file:"
        for path in data_root.glob(ANTIGRAVITY_TRANSCRIPT_GLOB):
            if path.is_file():
                relative = path.relative_to(data_root)
                file_key = prefix + stable_id("antigravity", "source-file", relative.as_posix())
                entries.append((path, file_key, relative.parts[1]))
    return sorted(entries)


def normalize_antigravity_model(model: str) -> str:
    return EFFORT_SUFFIX.sub("", model)


def _parse_timestamp(value: object) -> dt.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    except (OverflowError, ValueError):
        return None


def _token_count(value: object) -> int:
    if not isinstance(value, (int, float, str)):
        return 0
    try:
        count = int(value)
    except (OverflowError, ValueError):
        return 0
    return count if 0 <= count < 2**63 else 0


def _normalized_item_model(item: object) -> str:
    if not isinstance(item, dict):
        return ""
    model_value = item.get("model")
    return normalize_antigravity_model(model_value.strip()) if isinstance(model_value, str) else ""


def _last_model_in_prefix(path: Path, limit_offset: int) -> str | None:
    if limit_offset <= 0:
        return None
    last_model: str | None = None
    with path.open("rb") as handle:
        pos = 0
        while pos < limit_offset:
            line = handle.readline(limit_offset - pos)
            if not line or not line.endswith(b"\n"):
                break
            pos += len(line)
            try:
                item = json.loads(line)
            except (ValueError, RecursionError):
                continue
            model = _normalized_item_model(item)
            if model:
                last_model = model
    return last_model


def parse_unibase_event(
    item: object, conversation_id: str, *, fallback_model: str | None = None,
) -> dict | None:
    """Extract accounting fields while discarding transcript text and raw IDs."""
    if not isinstance(item, dict):
        return None
    timestamp = _parse_timestamp(item.get("created_at")) or _parse_timestamp(item.get("timestamp"))
    if timestamp is None:
        return None
    input_tokens = _token_count(item.get("input_tokens"))
    cache_read_tokens = _token_count(item.get("cache_read_tokens"))
    cache_write_tokens = _token_count(item.get("cache_write_tokens", item.get("cache_creation_input_tokens")))
    output_tokens = _token_count(item.get("output_tokens"))
    reasoning_tokens = _token_count(item.get("reasoning_tokens", item.get("thinking_tokens")))
    if not any((input_tokens, cache_read_tokens, cache_write_tokens, output_tokens)):
        return None

    model = _normalized_item_model(item)
    if not model and isinstance(fallback_model, str):
        model = normalize_antigravity_model(fallback_model.strip())
    model = model or "(unknown)"
    native_provider_id = "antigravity"
    for prefix, provider in (("gemini", "google"), ("claude", "anthropic"), ("gpt", "openai")):
        if model.lower().startswith(prefix):
            native_provider_id = provider
            break

    timestamp_utc = timestamp.isoformat().replace("+00:00", "Z")
    stream_key = stable_id("antigravity", "session", conversation_id)
    step_index = item.get("step_index")
    if step_index is not None:
        try:
            step_index = int(step_index)
        except (TypeError, OverflowError, ValueError):
            step_index = None
    if step_index is not None:
        event_key = stable_id("antigravity", "event", conversation_id, step_index)
    else:
        event_key = stable_id(
            "antigravity", "fallback", stream_key, timestamp_utc, model,
            input_tokens, cache_read_tokens, cache_write_tokens, output_tokens, reasoning_tokens,
        )
    return {
        "provider": "antigravity",
        "event_key": event_key,
        "stream_key": stream_key,
        "timestamp_utc": timestamp_utc,
        "occurred_at": int(timestamp.timestamp()),
        "model": model,
        "native_provider_id": native_provider_id,
        "semantics": "antigravity_transcript",
        "classification": "usage_update",
        "input_tokens": input_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_write_tokens": cache_write_tokens,
        "output_tokens": output_tokens,
        "reasoning_tokens": reasoning_tokens,
        "cost_usd": None,
        "cost_kind": "unavailable",
    }


def _read_prefix(handle: BinaryIO, size: int):
    digest = hashlib.sha256()
    while size > 0:
        chunk = handle.read(min(1024 * 1024, size))
        if not chunk:
            break
        digest.update(chunk)
        size -= len(chunk)
    return digest


def import_antigravity_source(
    unibase: Unibase,
    source: dict,
    *,
    force_full_scan: bool = False,
    non_destructive: bool = False,
    on_progress: FileProgress | None = None,
    extra_roots: Iterable[Path] | None = None,
) -> dict[str, int]:
    source_id = str(source["source_id"])
    with OPERATION_LOCKS.acquire("maintenance"):
        try:
            root = Path(source["root_path"]).expanduser().resolve()
            if source.get("kind") == "live" and extra_roots is None:
                extra_roots = default_antigravity_extra_roots(root)
            extras = [extra.expanduser().resolve() for extra in (extra_roots or ())]
            if not any(candidate.is_dir() for candidate in chain((root,), extras)):
                raise FileNotFoundError("Antigravity source is unavailable")
            files = antigravity_usage_files(root, extra_roots=extras)

            with unibase.source_transaction():
                scan_generation = unibase.begin_source_scan(source_id)
                checkpoints = unibase.file_checkpoints(source_id)
                seen_paths = set()
                dirty_event_keys: set[tuple[str, str]] = set()
                scanned_files = 0
                processed_records = 0
                for path, file_key, conversation_id in track_source_files(files, on_progress):
                    seen_paths.add(file_key)
                    previous = checkpoints.get(file_key)
                    stat = path.stat()
                    compatible = (
                        previous is not None and not force_full_scan
                        and int(previous["parser_version"]) == PARSER_VERSION
                    )
                    if (
                        compatible and stat.st_size == previous["size"] == previous["complete_offset"]
                        and stat.st_mtime_ns == previous["mtime_ns"]
                    ):
                        continue
                    scanned_files += 1
                    events = []
                    with path.open("rb") as handle:
                        stat = os.fstat(handle.fileno())
                        replaced = previous is not None and (
                            not compatible or stat.st_size < previous["size"]
                            or (stat.st_size == previous["size"] and stat.st_mtime_ns != previous["mtime_ns"])
                        )
                        offset = previous["complete_offset"] if previous is not None and not replaced else 0
                        digest = _read_prefix(handle, offset)
                        if offset and digest.hexdigest() != previous["content_hash"]:
                            replaced = True
                            offset = 0
                            handle.seek(0)
                            digest = hashlib.sha256()

                        # Only checkpoint newline-terminated records in this size
                        # snapshot; concurrent appends can be picked up next scan.
                        initial_offset = offset
                        last_model: str | None = None
                        prefix_model_checked = False
                        while offset < stat.st_size:
                            line = handle.readline(stat.st_size - offset)
                            if not line.endswith(b"\n"):
                                break
                            offset += len(line)
                            digest.update(line)
                            try:
                                item = json.loads(line)
                            except (ValueError, RecursionError):
                                continue
                            item_model = _normalized_item_model(item)
                            if item_model:
                                last_model = item_model
                            event = parse_unibase_event(item, conversation_id, fallback_model=last_model)
                            if (
                                event is not None
                                and event["model"] == "(unknown)"
                                and last_model is None
                                and initial_offset > 0
                                and not prefix_model_checked
                            ):
                                prefix_model_checked = True
                                last_model = _last_model_in_prefix(path, initial_offset)
                                if last_model:
                                    event = parse_unibase_event(item, conversation_id, fallback_model=last_model)
                            if event is not None:
                                events.append(event)

                    source_file_id = unibase.upsert_source_file(
                        source_id, file_key, "antigravity_transcript",
                        size=stat.st_size, mtime_ns=stat.st_mtime_ns, complete_offset=offset,
                        content_hash=digest.hexdigest(), scan_generation=scan_generation,
                        # A later complete scan must revisit retained occurrences.
                        parser_version=0 if replaced and non_destructive else PARSER_VERSION,
                    )
                    write_events = unibase.replace_source_file_events if replaced and not non_destructive else unibase.add_events
                    dirty_event_keys.update(write_events(source_id, source_file_id, events, scan_generation))
                    processed_records += len(events)

                if non_destructive:
                    seen_paths.update(checkpoints)
                unibase.reconcile_source_files(
                    source_id, scan_generation, seen_paths, rebuild_active=False,
                    dirty_event_keys=dirty_event_keys, complete=not non_destructive,
                )
                return {
                    "files": len(files),
                    "scanned_files": scanned_files,
                    "processed_records": processed_records,
                    "new_events": processed_records,
                    "events": unibase.active_event_count("antigravity"),
                }
        except Exception as exc:
            unibase.mark_source_error(source_id, sanitize_error(exc) or "Antigravity import failed")
            raise
