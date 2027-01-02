#!/usr/bin/env python3
"""MeterMesh local multi-provider usage dashboard backed by Unibase."""

from __future__ import annotations

import argparse
import base64
import calendar
import datetime as dt
import gzip
import hashlib
import html
import ipaddress
import json
import math
import os
import re
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import warnings
from collections import OrderedDict
from contextlib import contextmanager, nullcontext, suppress
from copy import deepcopy
from dataclasses import dataclass, field
from functools import cache, lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterable, Iterator
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from antigravity_usage import PARSER_VERSION as ANTIGRAVITY_PARSER_VERSION
from antigravity_usage import (
    default_antigravity_extra_roots,
    import_antigravity_source,
    normalize_antigravity_model,
    resolve_antigravity_dir,
)
from claude_usage import DEFAULT_CLAUDE_DB, DEFAULT_CLAUDE_PROJECTS, PARSER_VERSION as CLAUDE_PARSER_VERSION
from claude_usage import index_claude_usage, load_claude_events
from claude_usage import claude_source_projects, import_claude_source
from cliproxy_usage import PARSER_VERSION as CLIPROXY_PARSER_VERSION
from cliproxy_usage import import_cliproxy_source, resolve_cliproxy_db
from codex_usage import PARSER_VERSION as CODEX_PARSER_VERSION
from codex_usage import import_codex_source
from codex_usage import scan_rollout_deduplicated_usage as scan_codex_rollout
from host_snapshots import (
    FederatedReadContext,
    SnapshotValidationError,
    _check_not_source_db_target,
    auto_export_local_snapshot,
    export_host_snapshot,
    forget_remote_host,
    get_last_inbox_host_ids,
    is_inbox_scan_pending,
    list_ignored_hosts,
    list_remote_hosts,
    normalize_host_scope,
    open_federated_connection,
    resolve_export_dir,
    resolve_local_display_name,
    resolve_local_host_id,
    resolve_sync_dirs,
    schedule_inbox_sync,
    start_inbox_sync_scheduler,
    unforget_remote_host,
)
from http_peer_sync import (
    PeerSyncManager,
    get_peer_sync_manager,
    resolve_peers_file,
)
from local_archives import (
    ArchiveError, ArchiveHostMismatch, LocalArchives, VERIFICATION_SCOPE,
    _cutoff as parse_archive_cutoff,
    _database_has_indexed_events,
    _uuid as validate_archive_id,
    has_enabled_archives, run_archive_cli, sync_archives,
)
from opencode_usage import PARSER_VERSION as OPENCODE_PARSER_VERSION
from opencode_usage import import_opencode_source, resolve_opencode_db
from unibase import (
    advisory_unibase_write_lock as _advisory_unibase_write_lock,
    OPERATION_LOCKS,
    PROVIDERS as SOURCE_PROVIDERS,
    ClosingConnection,
    OperationConflict,
    RevisionConflict,
    Unibase,
    load_non_working_weekdays,
    normalize_non_working_weekdays,
    parse_iso_timestamp,
    register_default_sources,
    resolve_unibase_path,
    sanitize_error,
)
from usage_history import (
    TokenRates,
    freeze_estimates,
    parse_historical_pricing_override,
    token_cost_from_rates,
)
from zcode_usage import PARSER_VERSION as ZCODE_PARSER_VERSION
from zcode_usage import import_zcode_source, resolve_zcode_db


DEFAULT_DB = Path.home() / ".codex" / "state_5.sqlite"
PROVIDERS = {"all", *SOURCE_PROVIDERS}
PROVIDERS_WITHOUT_CLIPROXY = tuple(provider for provider in SOURCE_PROVIDERS if provider != "cliproxy")
RANGES = {"all", "30d", "7d", "1d", "custom"}
CHART_RANGES = {"all", "1y", "6m", "90d", "30d", "21d", "14d", "7d", "3d", "1d", "custom"}
REQUEST_GROUPS = {"none", "1m", "15m", "30m", "1h", "6h", "12h", "24h"}
REQUEST_PAGE_SIZES = {10, 25, 50, 100}
ACTIVITY_IDLE_TIMEOUT_SECONDS = 10 * 60
SECONDS_PER_DAY = 24 * 60 * 60
EPOCH_DATE = dt.date(1970, 1, 1)
AUTO_REVIEW_MODEL = "codex-auto-review"
WRAPPED_ENABLED = True
PRICING_URL = "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
PRICING_PROVIDER_PREFIXES = ("openai/", "anthropic/", "gemini/", "google/", "vertex_ai/", "zai/", "zhipu/")
PRICING_CACHE_SECONDS = 600
PRICING_FALLBACK_RETRY_SECONDS = 30
PRICING_TIMEOUT_SECONDS = 8.0
PRICING_CACHE_LOCK = threading.Lock()
PRICING_CACHE: dict[str, object] = {"expires_at": 0.0, "pricing": None}
PRICING_DISK_CACHE_PATH: Path | None = None
OFFLINE_PRICING_DISK_SNAPSHOT: tuple[tuple, dict] | None = None
HISTORICAL_PRICING_SEED_PATH = Path(__file__).with_name("pricing_history_seed.json")
LITELLM_PRICING_FILE = "model_prices_and_context_window.json"
HISTORY_SYNC_LOCK = threading.Lock()
HISTORY_WORKER_LOCK = threading.Lock()
HISTORY_WORKERS: set[Path] = set()
HISTORY_SYNC_ERRORS: dict[Path, str] = {}
HISTORY_SYNC_RETRY_AT: dict[Path, float] = {}
USAGE_RESPONSE_CACHE_SECONDS = 30.0
USAGE_RESPONSE_CACHE_MAX_ENTRIES = 32
USAGE_RESPONSE_CACHE_LOCK = threading.RLock()
USAGE_CACHE_EPOCH = 0


class _EpochOrderedDict(OrderedDict):
    def clear(self) -> None:
        global USAGE_CACHE_EPOCH
        with USAGE_RESPONSE_CACHE_LOCK:
            USAGE_CACHE_EPOCH += 1
            super().clear()


USAGE_RESPONSE_CACHE: OrderedDict[tuple[object, ...], tuple[float, dict]] = _EpochOrderedDict()


@dataclass
class _InflightUsageCall:
    epoch: int
    event: threading.Event = field(default_factory=threading.Event)
    payload: dict | None = None
    error: BaseException | None = None


USAGE_INFLIGHT: dict[tuple[object, ...], _InflightUsageCall] = {}
SOURCE_REFRESH_STATE_LOCK = threading.Lock()
SOURCE_REFRESH_RUNNING = False
SOURCE_REFRESH_COMPLETED_MONOTONIC = 0.0
SOURCE_REFRESH_STARTED_AT: str | None = None
SOURCE_REFRESH_COMPLETED_AT: str | None = None
SOURCE_REFRESH_REASON: str | None = None
SOURCE_REFRESH_ERROR: str | None = None
SOURCE_REFRESH_PROGRESS: SourceRefreshProgress | None = None
SOURCE_REFRESH_SCHEDULER_POLL_SECONDS = 30.0
SOURCE_REFRESH_SCHEDULER_COOLDOWN_SECONDS = 60.0
FALLBACK_PRICING = {
    "gpt-6.2-astra": {
        "input_cost_per_token": 8e-06,
        "cache_creation_input_token_cost": 1e-05,
        "cache_read_input_token_cost": 4e-07,
        "output_cost_per_token": 4e-05,
    },
    "gpt-6-astra": {
        "input_cost_per_token": 1e-05,
        "cache_creation_input_token_cost": 1.25e-05,
        "cache_read_input_token_cost": 1e-06,
        "output_cost_per_token": 5e-05,
    },
    **{
        model: {
            "input_cost_per_token": 2e-06,
            "cache_creation_input_token_cost": 2.5e-06,
            "cache_read_input_token_cost": 1e-07,
            "output_cost_per_token": 1e-05,
        }
        for model in ("gpt-6.2-sol", "gpt-6.1-sol", "gpt-6-sol")
    },
    "gpt-6.1-terra": {
        "input_cost_per_token": 1e-06,
        "cache_creation_input_token_cost": 1.25e-06,
        "cache_read_input_token_cost": 5e-08,
        "output_cost_per_token": 5e-06,
    },
    "gpt-6-luna": {
        "input_cost_per_token": 1e-07,
        "cache_creation_input_token_cost": 1.25e-07,
        "cache_read_input_token_cost": 1e-08,
        "output_cost_per_token": 5e-07,
    },
    "gpt-5.6-luna": {
        "input_cost_per_token": 2e-07,
        "cache_creation_input_token_cost": 2.5e-07,
        "cache_read_input_token_cost": 2e-08,
        "output_cost_per_token": 1.2e-06,
    },
    "gpt-5.5": {
        "input_cost_per_token": 0.000005,
        "cache_read_input_token_cost": 0.0000005,
        "output_cost_per_token": 0.00003,
    },
    "gpt-5.4": {
        "input_cost_per_token": 0.0000025,
        "cache_read_input_token_cost": 0.00000025,
        "output_cost_per_token": 0.000015,
    },
    "gpt-5.3-codex": {
        "input_cost_per_token": 0.00000175,
        "cache_read_input_token_cost": 0.000000175,
        "output_cost_per_token": 0.000014,
    },
    "gpt-5.2-codex": {
        "input_cost_per_token": 0.00000175,
        "cache_read_input_token_cost": 0.000000175,
        "output_cost_per_token": 0.000014,
    },
    "gpt-5.6-sol": {
        "input_cost_per_token": 0.000005,
        "cache_creation_input_token_cost": 0.00000625,
        "cache_read_input_token_cost": 0.0000005,
        "output_cost_per_token": 0.00003,
    },
    "claude-opus-5-5": {
        "input_cost_per_token": 4e-06,
        "cache_creation_input_token_cost": 5e-06,
        "cache_creation_input_token_cost_above_1hr": 8e-06,
        "cache_read_input_token_cost": 2e-07,
        "output_cost_per_token": 2e-05,
    },
    "claude-sonnet-5-5": {
        "input_cost_per_token": 2e-06,
        "cache_creation_input_token_cost": 2.5e-06,
        "cache_creation_input_token_cost_above_1hr": 4e-06,
        "cache_read_input_token_cost": 1e-07,
        "output_cost_per_token": 1e-05,
    },
    "claude-haiku-5-5": {
        "input_cost_per_token": 1e-07,
        "cache_creation_input_token_cost": 1.25e-07,
        "cache_creation_input_token_cost_above_1hr": 2e-07,
        "cache_read_input_token_cost": 1e-08,
        "output_cost_per_token": 5e-07,
    },
    "claude-fable-5-1": {
        "input_cost_per_token": 1e-05,
        "cache_creation_input_token_cost": 1.25e-05,
        "cache_creation_input_token_cost_above_1hr": 2e-05,
        "cache_read_input_token_cost": 2.5e-07,
        "output_cost_per_token": 5e-05,
    },
    "claude-fable-5-2": {
        "input_cost_per_token": 8e-06,
        "cache_creation_input_token_cost": 1e-05,
        "cache_creation_input_token_cost_above_1hr": 1.6e-05,
        "cache_read_input_token_cost": 2e-07,
        "output_cost_per_token": 4e-05,
    },
    "claude-opus-5": {
        "input_cost_per_token": 5e-06,
        "cache_creation_input_token_cost": 6.25e-06,
        "cache_creation_input_token_cost_above_1hr": 1e-05,
        "cache_read_input_token_cost": 5e-07,
        "output_cost_per_token": 2.5e-05,
    },
    "claude-sonnet-5": {
        "input_cost_per_token": 0.000002,
        "cache_creation_input_token_cost": 0.0000025,
        "cache_creation_input_token_cost_above_1hr": 0.000004,
        "cache_read_input_token_cost": 0.0000002,
        "output_cost_per_token": 0.00001,
    },
    "claude-fable-5": {
        "input_cost_per_token": 0.00001,
        "cache_creation_input_token_cost": 0.0000125,
        "cache_creation_input_token_cost_above_1hr": 0.00002,
        "cache_read_input_token_cost": 0.000001,
        "output_cost_per_token": 0.00005,
    },
    "claude-opus-4-8": {
        "input_cost_per_token": 0.000005,
        "cache_creation_input_token_cost": 0.00000625,
        "cache_creation_input_token_cost_above_1hr": 0.00001,
        "cache_read_input_token_cost": 0.0000005,
        "output_cost_per_token": 0.000025,
    },
    "claude-opus-4-6": {
        "input_cost_per_token": 5e-06,
        "cache_creation_input_token_cost": 6.25e-06,
        "cache_creation_input_token_cost_above_1hr": 1e-05,
        "cache_read_input_token_cost": 5e-07,
        "output_cost_per_token": 2.5e-05,
    },
    "claude-sonnet-4-6": {
        "input_cost_per_token": 0.000003,
        "cache_creation_input_token_cost": 0.00000375,
        "cache_creation_input_token_cost_above_1hr": 0.000006,
        "cache_read_input_token_cost": 0.0000003,
        "output_cost_per_token": 0.000015,
    },
    "claude-haiku-4-5-20251001": {
        "input_cost_per_token": 1e-06,
        "cache_creation_input_token_cost": 1.25e-06,
        "cache_creation_input_token_cost_above_1hr": 2e-06,
        "cache_read_input_token_cost": 1e-07,
        "output_cost_per_token": 5e-06,
    },
    "gemini-4-neon": {
        "input_cost_per_token": 3e-06,
        "cache_read_input_token_cost": 1.5e-07,
        "output_cost_per_token": 1.5e-05,
    },
    "gemini-4-hydrogen": {
        "input_cost_per_token": 1.5e-06,
        "cache_read_input_token_cost": 7.5e-08,
        "output_cost_per_token": 7.5e-06,
    },
    "gemini-4-carbon": {
        "input_cost_per_token": 2e-06,
        "cache_read_input_token_cost": 1e-07,
        "output_cost_per_token": 1e-05,
    },
    "gemini-4-argon": {
        "input_cost_per_token": 2e-06,
        "cache_read_input_token_cost": 1e-07,
        "output_cost_per_token": 1e-05,
    },
    "gemini-3.8-flash": {
        "input_cost_per_token": 7.5e-07,
        "cache_read_input_token_cost": 7.5e-08,
        "output_cost_per_token": 3.75e-06,
    },
}


def connect(db_path: Path) -> sqlite3.Connection:
    if not db_path.exists():
        raise FileNotFoundError(f"Codex state database not found: {db_path}")
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, factory=ClosingConnection)
    conn.row_factory = sqlite3.Row
    return conn


def fmt_int(value: int | float | None) -> str:
    return f"{int(value or 0):,}"


def fmt_short(value: int | float | None) -> str:
    value = int(value or 0)
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}k"
    return str(value)


def fmt_usd(value: int | float | None) -> str:
    return f"${float(value or 0):,.2f}"


def iso_from_unix(value: int | None) -> str:
    if value is None:
        return "-"
    return dt.datetime.fromtimestamp(value).date().isoformat()


def day_from_iso_timestamp(value: str) -> str:
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone().date().isoformat()


def normalize_provider(provider: str | None) -> str:
    return provider if provider in PROVIDERS else "all"


def normalize_range(range_name: str | None) -> str:
    return range_name if range_name in RANGES else "all"


def normalize_chart_range(range_name: str | None) -> str:
    return range_name if range_name in CHART_RANGES else "30d"


def parse_iso_day(value: str | None) -> dt.date | None:
    if not value:
        return None
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        return None


def day_start_timestamp(value: dt.date) -> int:
    return int(dt.datetime.combine(value, dt.time.min).timestamp())


def days_in_month(year: int, month: int) -> int:
    if month == 12:
        next_month = dt.date(year + 1, 1, 1)
    else:
        next_month = dt.date(year, month + 1, 1)
    return (next_month - dt.timedelta(days=1)).day


def add_months(value: dt.date, months: int) -> dt.date:
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, days_in_month(year, month))
    return dt.date(year, month, day)


def parse_bool_flag(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def is_wrapped_enabled() -> bool:
    return parse_bool_flag(os.environ.get("METERMESH_WRAPPED_ENABLED"), WRAPPED_ENABLED)


TOKEN_RATE_FIELDS = (
    "input_cost_per_token",
    "cache_creation_input_token_cost",
    "cache_creation_input_token_cost_above_1hr",
    "cache_read_input_token_cost",
    "output_cost_per_token",
)


def _valid_model_price(model: object) -> bool:
    if not isinstance(model, dict):
        return False
    for field in TOKEN_RATE_FIELDS:
        rate = model.get(field)
        if rate is None:
            continue
        try:
            rate = float(rate)
        except (TypeError, ValueError, OverflowError):
            return False
        if not math.isfinite(rate) or rate < 0:
            return False
    return True


def _valid_pricing_models(models: object) -> bool:
    return isinstance(models, dict) and bool(models) and all(
        _valid_model_price(model) for model in models.values()
    )


def _folded_price_keys(models: dict) -> dict[str, str]:
    keys = {}
    for key in models:
        if isinstance(key, str):
            keys.setdefault(key.casefold(), key)
    return keys


FALLBACK_PRICE_KEYS = _folded_price_keys(FALLBACK_PRICING)


def _read_pricing_disk_cache(path: Path) -> dict | None:
    if not stat.S_ISREG(path.lstat().st_mode):
        return None
    with path.open("rb") as cache_file:
        if cache_file.read(16) == b"SQLite format 3\0":
            return None
        cache_file.seek(0)
        catalog = json.loads(cache_file.read().decode("utf-8"))
    return catalog if isinstance(catalog, dict) else None


def _pricing_disk_version(path: Path) -> tuple:
    info = path.lstat()
    return path, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _write_pricing_disk_cache(path: Path, pricing: dict) -> None:
    temp_path = None
    try:
        contents = json.dumps({
            "loaded_at": pricing["loaded_at"],
            "url": PRICING_URL,
            "models": pricing["models"],
        }, separators=(",", ":"))
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False,
        ) as temp_file:
            temp_path = Path(temp_file.name)
            temp_file.write(contents)

        try:
            existing = _read_pricing_disk_cache(path)
        except FileNotFoundError:
            # Publish the complete file without overwriting a racing creator.
            os.link(temp_path, path)
        else:
            # Replace only a cache that already owns this filename.
            if existing is not None and existing.get("url") == PRICING_URL and "models" in existing:
                os.replace(temp_path, path)
    except (OSError, ValueError, RecursionError):
        pass
    finally:
        if temp_path is not None:
            with suppress(OSError):
                temp_path.unlink(missing_ok=True)


def _offline_pricing(path: Path | None) -> dict:
    global OFFLINE_PRICING_DISK_SNAPSHOT
    # Published pricing dictionaries are immutable. A network refresh may hold
    # the main pricing lock, so read its last published reference directly.
    published = PRICING_CACHE.get("pricing")
    if isinstance(published, dict) and published["source"] in {"LiteLLM live", "LiteLLM cached"}:
        return published

    if path is not None:
        with suppress(OSError, ValueError, RecursionError):
            version = _pricing_disk_version(path)
            snapshot = OFFLINE_PRICING_DISK_SNAPSHOT
            if snapshot and snapshot[0] == version:
                return snapshot[1]
            catalog = _read_pricing_disk_cache(path)
            if (
                catalog is not None
                and catalog.get("url", PRICING_URL) == PRICING_URL
                and _valid_pricing_models(catalog.get("models"))
            ):
                pricing = {
                    "source": "LiteLLM cached",
                    "url": PRICING_URL,
                    "loaded_at": catalog.get("loaded_at") if isinstance(catalog.get("loaded_at"), str) else None,
                    "models": catalog["models"],
                    "model_price_keys": _folded_price_keys(catalog["models"]),
                    "fallback": FALLBACK_PRICING,
                    "fallback_price_keys": FALLBACK_PRICE_KEYS,
                    "error": None,
                    "catalog_version": version,
                }
                if _pricing_disk_version(path) == version:
                    OFFLINE_PRICING_DISK_SNAPSHOT = (version, pricing)
                else:
                    # The live loader may have atomically replaced the file.
                    # Do not identify the catalog as an earlier disk snapshot.
                    pricing["catalog_version"] = time.monotonic_ns()
                return pricing

    if isinstance(published, dict) and published["source"] == "bundled fallback":
        return published
    return {
        "source": "bundled fallback", "url": PRICING_URL, "loaded_at": None, "models": FALLBACK_PRICING,
        "model_price_keys": FALLBACK_PRICE_KEYS, "fallback": FALLBACK_PRICING,
        "fallback_price_keys": FALLBACK_PRICE_KEYS, "error": None, "catalog_version": "bundled",
    }


def load_pricing(
    cache_path: Path | None = None, *, offline: bool = False, force: bool = False, unibase_path: Path | None = None,
) -> dict:
    effective_cache_path = cache_path if cache_path is not None else PRICING_DISK_CACHE_PATH
    if offline:
        return _offline_pricing(effective_cache_path)
    published = PRICING_CACHE.get("pricing")
    with PRICING_CACHE_LOCK:
        cached = PRICING_CACHE.get("pricing")
        expires_at = float(PRICING_CACHE.get("expires_at") or 0)
        if isinstance(cached, dict):
            # An overlapping fetch already refreshed the catalog if its immutable
            # snapshot changed while this caller was waiting for the lock.
            if force and cached is not published:
                return cached
            if not force and time.monotonic() < expires_at:
                return cached

        started_at = time.perf_counter()
        try:
            request = Request(PRICING_URL, headers={
                "Accept-Encoding": "gzip",
                "User-Agent": "MeterMesh/2.4",
            })
            with urlopen(request, timeout=PRICING_TIMEOUT_SECONDS) as response:
                encoding = response.headers.get("Content-Encoding", "")
                body = response.read()
            if "gzip" in encoding.lower():
                body = gzip.decompress(body)
            models = json.loads(body.decode("utf-8"))
            if not _valid_pricing_models(models):
                raise ValueError("Invalid LiteLLM pricing catalog")
            catalog = {"models": models}
            source, error = "LiteLLM live", None
        except Exception as exc:  # noqa: BLE001
            catalog = None
            if (
                isinstance(cached, dict)
                and cached["source"] in {"LiteLLM live", "LiteLLM cached"}
                and cached["models"] is not FALLBACK_PRICING
            ):
                catalog = cached
            elif effective_cache_path is not None:
                with suppress(OSError, ValueError, RecursionError):
                    disk_catalog = _read_pricing_disk_cache(effective_cache_path)
                    if (
                        disk_catalog is not None
                        and disk_catalog.get("url", PRICING_URL) == PRICING_URL
                        and _valid_pricing_models(disk_catalog.get("models"))
                    ):
                        catalog = disk_catalog
            source = "LiteLLM cached" if catalog is not None else "bundled fallback"
            error = type(exc).__name__

        catalog = catalog or {"models": FALLBACK_PRICING}
        loaded_at = catalog.get("loaded_at")
        if isinstance(loaded_at, str):
            try:
                loaded_at.encode("utf-8")
            except UnicodeEncodeError:
                loaded_at = None
        if not isinstance(loaded_at, str) or not loaded_at:
            loaded_at = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        models = catalog["models"]
        folded_keys = catalog.get("model_price_keys")
        if folded_keys is None:
            folded_keys = FALLBACK_PRICE_KEYS if models is FALLBACK_PRICING else _folded_price_keys(models)
        pricing = {
            "source": source,
            "url": PRICING_URL,
            "loaded_at": loaded_at,
            "models": models,
            "model_price_keys": folded_keys,
            "fallback": FALLBACK_PRICING,
            "fallback_price_keys": FALLBACK_PRICE_KEYS,
            "error": error,
            "catalog_version": time.monotonic_ns(),
        }

        if source == "LiteLLM live" and error is None:
            if effective_cache_path is not None:
                _write_pricing_disk_cache(effective_cache_path, pricing)
            ttl = PRICING_CACHE_SECONDS
        else:
            ttl = PRICING_FALLBACK_RETRY_SECONDS
        PRICING_CACHE.update(expires_at=time.monotonic() + ttl, pricing=pricing)
        print(
            f"[MeterMesh timing] pricing refresh: {(time.perf_counter() - started_at) * 1000:.0f} ms; "
            f"source={source}",
            flush=True,
        )
    if (
        unibase_path is not None and source == "LiteLLM live"
        and (not isinstance(cached, dict) or cached["source"] == "bundled fallback")
    ):
        schedule_historical_pricing_sync(unibase_path)
    return pricing


def _model_price_names(model: str) -> tuple[str, str, str]:
    no_context = re.sub(r"\[\d+[mk]\]$", "", model, flags=re.I)
    no_date = re.sub(r"-\d{8}$", "", no_context)
    return model, no_context, no_date


def _normalized_model_names(base_model: str) -> tuple[str, ...]:
    _, no_context, no_date = _model_price_names(base_model)
    return tuple(dict.fromkeys((
        base_model, normalize_antigravity_model(base_model),
        no_context, normalize_antigravity_model(no_context), no_date, normalize_antigravity_model(no_date),
    )))


def _model_price_candidates(base_model: str):
    for name in _normalized_model_names(base_model):
        for prefix in ("", *PRICING_PROVIDER_PREFIXES):
            yield f"{prefix}{name}"


def model_price_key(model: str, pricing_models: dict, *, folded_keys: dict[str, str] | None = None) -> str | None:
    if model in pricing_models:
        return model
    vendor, separator, bare_model = model.partition("/")
    if vendor and separator and bare_model:
        for name in _normalized_model_names(bare_model):
            candidate = f"{vendor}/{name}"
            if candidate in pricing_models:
                return candidate
        if folded_keys is None:
            folded_keys = _folded_price_keys(pricing_models)
        for name in _normalized_model_names(bare_model):
            key = folded_keys.get(f"{vendor}/{name}".casefold())
            if key is not None:
                return key
    base_model = bare_model if vendor and separator and bare_model and f"{vendor}/" in PRICING_PROVIDER_PREFIXES else model
    for candidate in _model_price_candidates(base_model):
        if candidate in pricing_models:
            return candidate

    if folded_keys is None:
        folded_keys = _folded_price_keys(pricing_models)
    if vendor and separator and bare_model:
        base_model = bare_model
    for candidate in _model_price_candidates(base_model):
        key = folded_keys.get(candidate.casefold())
        if key is not None:
            return key
    return None


def model_token_rates(model: str, pricing: dict) -> tuple[float, float, float, float] | None:
    """Return input, cache-read, cache-write, and output rates in dollars per token."""
    rates = model_token_rates_with_1h_cache(model, pricing)
    return rates[:4] if rates is not None else None


def is_free_model(model: str) -> bool:
    folded = str(model or "").strip().casefold()
    return folded == "openrouter/free" or folded.endswith(":free")


def _model_price_entry(model: str, pricing: dict) -> tuple[dict, bool] | None:
    models = pricing["models"]
    fallback = pricing["fallback"]
    price_key = model_price_key(model, models, folded_keys=pricing.get("model_price_keys"))
    if price_key is not None:
        return models[price_key], False
    price_key = model_price_key(model, fallback, folded_keys=pricing.get("fallback_price_keys"))
    return (fallback[price_key], True) if price_key is not None else None


def _token_rates_from_price(model_price: dict) -> TokenRates:
    input_price = float(model_price.get("input_cost_per_token") or 0)
    cache_creation_price = model_price.get("cache_creation_input_token_cost")
    if cache_creation_price is None:
        cache_creation_price = input_price
    cache_read_price = model_price.get("cache_read_input_token_cost")
    if cache_read_price is None:
        cache_read_price = input_price
    output_price = float(model_price.get("output_cost_per_token") or 0)
    cache_creation_1h_price = model_price.get("cache_creation_input_token_cost_above_1hr")
    if cache_creation_1h_price is None:
        cache_creation_1h_price = input_price * 2.0
    return input_price, float(cache_read_price), float(cache_creation_price), output_price, float(cache_creation_1h_price)


def model_token_rates_with_1h_cache(model: str, pricing: dict) -> TokenRates | None:
    """Return the standard four rates followed by the 1-hour cache write rate."""
    entry = _model_price_entry(model, pricing)
    if entry is not None:
        return _token_rates_from_price(entry[0])
    if is_free_model(model):
        return (0.0, 0.0, 0.0, 0.0, 0.0)
    return None


def _valid_freeze_model_price(model_price: object) -> bool:
    if not _valid_model_price(model_price):
        return False
    rates = [model_price.get(field) for field in TOKEN_RATE_FIELDS]
    if any(isinstance(rate, bool) for rate in rates):
        return False
    return model_price.get("input_cost_per_token") is not None and model_price.get("output_cost_per_token") is not None


def _load_freeze_pricing(cache_path: Path | None) -> dict:
    """Load offline pricing for estimate freezing, isolating corrupt per-model entries."""
    pricing = load_pricing(cache_path, offline=True)
    if cache_path is None:
        return pricing
    with suppress(OSError, ValueError, RecursionError):
        catalog = _read_pricing_disk_cache(cache_path)
        if (
            catalog is not None
            and catalog.get("url", PRICING_URL) == PRICING_URL
            and isinstance(catalog.get("models"), dict)
            and catalog["models"]
        ):
            disk_models = catalog["models"]
            mem_expired = time.monotonic() >= float(PRICING_CACHE.get("expires_at") or 0)
            if pricing["source"] not in {"LiteLLM live", "LiteLLM cached"} or mem_expired:
                return {
                    "source": "LiteLLM cached",
                    "loaded_at": catalog.get("loaded_at") if isinstance(catalog.get("loaded_at"), str) else None,
                    "models": disk_models,
                    "model_price_keys": _folded_price_keys(disk_models),
                    "fallback": FALLBACK_PRICING,
                    "fallback_price_keys": FALLBACK_PRICE_KEYS,
                    "error": None,
                    "catalog_version": "disk-partial",
                }
            mem_models = pricing["models"]
            mem_folded = pricing.get("model_price_keys") or _folded_price_keys(mem_models)
            blocked_disk = {
                key: value
                for key, value in disk_models.items()
                if isinstance(key, str)
                and key.casefold() not in mem_folded
                and not _valid_freeze_model_price(value)
            }
            if blocked_disk:
                merged = {**mem_models, **blocked_disk}
                return {
                    **pricing,
                    "models": merged,
                    "model_price_keys": _folded_price_keys(merged),
                }
    return pricing


def _estimate_tariff(model: str, pricing: dict) -> tuple[TokenRates, str] | None:
    if is_free_model(model):
        return (0.0, 0.0, 0.0, 0.0, 0.0), "free model rule"
    entry = _model_price_entry(model, pricing)
    if entry is None:
        return None
    model_price, bundled = entry
    if not _valid_freeze_model_price(model_price):
        return None
    return _token_rates_from_price(model_price), "bundled fallback" if bundled else pricing["source"]


def _historical_pricing_setting(settings: dict) -> tuple[bool, bool | None]:
    override = parse_historical_pricing_override()
    if override is not None:
        return override, override
    return bool(settings.get("historical_pricing", 1)), None


def historical_pricing_enabled(database: Unibase) -> tuple[bool, bool | None]:
    return _historical_pricing_setting(database.settings())


@cache
def load_pricing_history_seed() -> dict | None:
    try:
        seed = json.loads(HISTORICAL_PRICING_SEED_PATH.read_text(encoding="utf-8"))
        if seed["format_version"] != 1 or not isinstance(seed["models"], dict):
            return None
        if dt.date.fromisoformat(seed["covered_through"]).isoformat() != seed["covered_through"]:
            return None
        return {**seed, "model_price_keys": _folded_price_keys(seed["models"])}
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return None


EQUIVALENT_SEED_VENDORS = frozenset({
    "openai", "anthropic", "google", "gemini", "xai", "deepseek", "zhipu", "zai", "z-ai",
})


def _seed_price_key(model: str, seed: dict, pricing: dict) -> str | None:
    """Resolve a model in the historical seed without letting bare keys shadow router-prefixed catalog entries."""
    base_model = str(model or "").strip()
    if not base_model:
        return None
    seed_models = seed["models"]
    seed_folded = seed.get("model_price_keys") or _folded_price_keys(seed_models)
    # 1. Exact or dated-suffix match preserving any vendor prefix.
    for candidate in _model_price_candidates(base_model):
        key = seed_folded.get(candidate.casefold())
        if key is not None:
            return key
    # 2. Only strip vendor prefix for direct equivalent provider prefixes, and never if current
    #    catalog has an exact vendor-prefixed entry for this model.
    vendor, separator, bare = base_model.partition("/")
    if not separator:
        vendor, separator, bare = base_model.partition(":")
    if not separator or not bare:
        return None
    if vendor.casefold() not in EQUIVALENT_SEED_VENDORS:
        return None
    pricing_folded = pricing.get("model_price_keys") or _folded_price_keys(pricing.get("models") or {})
    if base_model.casefold() in pricing_folded:
        return None
    for candidate in _model_price_candidates(bare):
        key = seed_folded.get(candidate.casefold())
        if key is not None:
            return key
    return None


def historical_tariff_for_event(
    model: str, timestamp_utc: str, pricing: dict, *, seed: dict | None,
    monthly_cache: dict[str, dict] | None, allow_bundled_fallback: bool = True,
) -> tuple[TokenRates, str] | None:
    if is_free_model(model):
        return (0.0, 0.0, 0.0, 0.0, 0.0), "free model rule"

    event_day, event_month = timestamp_utc[:10], timestamp_utc[:7]
    if seed and event_day <= seed["covered_through"]:
        models = seed["models"]
        key = _seed_price_key(model, seed, pricing)
        if key is not None:
            for interval in models[key]:
                until = interval["until"]
                if until is None or event_day < until:
                    commit = interval["commit"][:7]
                    source = f"LiteLLM historical ({commit} < {until})" if until else f"LiteLLM historical ({commit})"
                    return tuple(interval["rates"]), source
    elif monthly_cache and event_month in monthly_cache:
        catalog = monthly_cache[event_month]
        models = catalog["models"] if "models" in catalog else catalog
        key = model_price_key(model, models, folded_keys=catalog.get("model_price_keys"))
        if key is None or not _valid_freeze_model_price(models[key]):
            return None
        return _token_rates_from_price(models[key]), f"LiteLLM historical ({event_month})"

    if not allow_bundled_fallback and pricing["source"] == "bundled fallback":
        return None
    return _estimate_tariff(model, pricing)


def _utc_today() -> dt.date:
    return dt.datetime.now(dt.timezone.utc).date()


def _open_pricing_history_dir_fd(unibase_path: Path, *, create: bool = False) -> int | None:
    """Open pricing-history as a real non-symlink directory fd (TOCTOU-safe)."""
    directory = unibase_path.with_name("pricing-history")
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(directory, flags)
    except FileNotFoundError:
        if not create:
            return None
        try:
            os.mkdir(directory, 0o700)
        except FileExistsError:
            pass
        fd = os.open(directory, flags)
    except OSError:
        if create:
            raise
        return None
    if not stat.S_ISDIR(os.fstat(fd).st_mode):
        os.close(fd)
        if create:
            raise OSError("pricing-history path must be a real directory")
        return None
    return fd


def _parse_monthly_pricing_bytes(raw: bytes, version: tuple) -> dict | None:
    if raw[:16] == b"SQLite format 3\0":
        return None
    try:
        catalog = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    models = catalog.get("models") if isinstance(catalog, dict) else None
    if not isinstance(models, dict) or not models:
        return None
    if not any(_valid_freeze_model_price(price) for price in models.values()):
        return None
    return {"models": models, "model_price_keys": _folded_price_keys(models), "catalog_version": version}


_MONTHLY_PRICING_CACHE: dict[tuple, dict | None] = {}
_MONTHLY_PRICING_CACHE_LOCK = threading.Lock()


def _read_monthly_file_from_dir_fd(dir_fd: int, filename: str) -> tuple[bytes, tuple]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    file_fd = os.open(filename, flags, dir_fd=dir_fd)
    try:
        info = os.fstat(file_fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("Monthly snapshot entry is not a regular file")
        with os.fdopen(file_fd, "rb", closefd=False) as handle:
            raw = handle.read()
        version = (filename, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        return raw, version
    finally:
        os.close(file_fd)


def _load_monthly_file_from_dir_fd(dir_fd: int, filename: str) -> dict | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    file_fd = os.open(filename, flags, dir_fd=dir_fd)
    try:
        info = os.fstat(file_fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        version = (filename, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        with _MONTHLY_PRICING_CACHE_LOCK:
            if version in _MONTHLY_PRICING_CACHE:
                return _MONTHLY_PRICING_CACHE[version]
        with os.fdopen(file_fd, "rb", closefd=False) as handle:
            raw = handle.read()
        parsed = _parse_monthly_pricing_bytes(raw, version)
        with _MONTHLY_PRICING_CACHE_LOCK:
            if len(_MONTHLY_PRICING_CACHE) >= 48:
                _MONTHLY_PRICING_CACHE.pop(next(iter(_MONTHLY_PRICING_CACHE)))
            _MONTHLY_PRICING_CACHE[version] = parsed
        return parsed
    finally:
        os.close(file_fd)


def load_monthly_pricing(unibase_path: Path, seed: dict | None, today: dt.date | None = None) -> dict[str, dict]:
    if seed is None:
        return {}
    dir_fd = _open_pricing_history_dir_fd(unibase_path, create=False)
    if dir_fd is None:
        return {}
    current_month = (today or _utc_today()).isoformat()[:7]
    seed_month = seed["covered_through"][:7]
    snapshots = {}
    try:
        for filename in sorted(os.listdir(dir_fd)):
            if not filename.endswith(".json"):
                continue
            match = re.fullmatch(r"(\d{4}-(?:0[1-9]|1[0-2]))(?:\.[a-f0-9]{7,12})?", filename[:-5])
            if not match:
                continue
            month = match.group(1)
            if not (seed_month < month < current_month):
                continue
            if month in snapshots:
                continue
            with suppress(OSError):
                parsed = _load_monthly_file_from_dir_fd(dir_fd, filename)
                if parsed is not None:
                    snapshots[month] = parsed
    finally:
        os.close(dir_fd)
    return snapshots


def _pending_history_months(
    conn: sqlite3.Connection, seed: dict | None, monthly_cache: dict[str, dict], today: dt.date,
) -> list[str]:
    if seed is None:
        return []
    seed_month = seed["covered_through"][:7]
    current_month = today.isoformat()[:7]
    seed_day = dt.date.fromisoformat(seed["covered_through"])
    next_month = (seed_day.replace(day=28) + dt.timedelta(days=4)).isoformat()[:7]
    if next_month >= current_month:
        return []
    return [
        month for (month,) in conn.execute(
            """
            select distinct substr(timestamp_utc, 1, 7) as month
            from main.active_events
            where substr(timestamp_utc, 1, 7) > ? and substr(timestamp_utc, 1, 7) < ?
            order by month
            """,
            (seed_month, current_month),
        )
        if month not in monthly_cache and re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month)
    ]


def _history_status(
    conn: sqlite3.Connection, path: Path, mode: tuple[bool, bool | None], seed: dict | None,
    monthly_cache: dict[str, dict], today: dt.date,
) -> dict:
    return {
        "enabled": mode[0],
        "env_override": mode[1],
        "seed_covered_through": seed["covered_through"] if seed else None,
        "cached_months": sorted(monthly_cache),
        "pending_months": _pending_history_months(conn, seed, monthly_cache, today),
        "frozen_events": conn.execute(
            "select count(*) from main.active_events where cost_kind = 'estimated'"
        ).fetchone()[0],
        "last_sync_error": HISTORY_SYNC_ERRORS.get(path.resolve()),
    }


def historical_pricing_status(database: Unibase, *, today: dt.date | None = None) -> dict:
    today = today or _utc_today()
    seed = load_pricing_history_seed()
    monthly_cache = load_monthly_pricing(database.path, seed, today)
    with database.connect(readonly=True) as conn:
        conn.execute("begin")
        settings = dict(conn.execute("select * from app_settings where id = 1").fetchone())
        return _history_status(conn, database.path, _historical_pricing_setting(settings), seed, monthly_cache, today)


def fetch_litellm_pricing_snapshot(day: dt.date) -> tuple[str, dict]:
    commits_url = (
        f"https://api.github.com/repos/BerriAI/litellm/commits?path={LITELLM_PRICING_FILE}"
        f"&until={day.isoformat()}T23:59:59Z&per_page=1"
    )
    headers = {"User-Agent": "MeterMesh"}
    with urlopen(Request(commits_url, headers=headers), timeout=PRICING_TIMEOUT_SECONDS) as response:
        commits = json.load(response)
    if not isinstance(commits, list) or not commits or not isinstance(commits[0], dict):
        raise ValueError("Invalid LiteLLM commit history")
    sha = commits[0].get("sha")
    if not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{7,40}", sha):
        raise ValueError("Invalid LiteLLM commit")
    url = f"https://raw.githubusercontent.com/BerriAI/litellm/{sha}/{LITELLM_PRICING_FILE}"
    with urlopen(Request(url, headers=headers), timeout=PRICING_TIMEOUT_SECONDS) as response:
        raw = json.load(response)
    if not isinstance(raw, dict):
        raise ValueError("Invalid LiteLLM historical catalog")
    models = {
        model: {field: float(price[field]) for field in TOKEN_RATE_FIELDS if price.get(field) is not None}
        for model, price in raw.items() if _valid_freeze_model_price(price)
    }
    if not models:
        raise ValueError("Empty LiteLLM historical catalog")
    return sha, models


def _save_monthly_pricing(unibase_path: Path, month: str, sha: str, models: dict) -> None:
    filename = f"{month}.json"
    payload = json.dumps({"commit": sha, "models": models}, separators=(",", ":"), allow_nan=False).encode("utf-8")
    with _advisory_unibase_write_lock(unibase_path):
        dir_fd = _open_pricing_history_dir_fd(unibase_path, create=True)
        assert dir_fd is not None
        temp_name: str | None = None
        try:
            # Check existing canonical file under the open dir_fd: never overwrite symlinks, FIFOs,
            # SQLite files, unreadable files (raises PermissionError/OSError), or already-valid snapshots.
            target_name = filename
            try:
                raw, version = _read_monthly_file_from_dir_fd(dir_fd, filename)
            except FileNotFoundError:
                pass
            else:
                if raw[:16] == b"SQLite format 3\0":
                    raise OSError("Refusing to overwrite SQLite database in pricing-history")
                if _parse_monthly_pricing_bytes(raw, version) is not None:
                    return
                # Canonical file is corrupt JSON; publish an immutable sha-suffixed snapshot via os.link
                # without ever overwriting the existing filename (eliminates replace race completely).
                target_name = f"{month}.{sha[:7]}.json"

            create_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            for _ in range(16):
                candidate = f".{month}.{os.urandom(6).hex()}.tmp"
                try:
                    tmp_fd = os.open(candidate, create_flags, 0o600, dir_fd=dir_fd)
                    temp_name = candidate
                    break
                except FileExistsError:
                    continue
            else:
                raise OSError("Could not allocate temporary file in pricing-history")

            with os.fdopen(tmp_fd, "wb") as handle:
                handle.write(payload)

            # Always use kernel-atomic os.link so no racing external file can ever be overwritten.
            try:
                os.link(temp_name, target_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            except FileExistsError:
                return
        finally:
            if temp_name is not None:
                with suppress(OSError):
                    os.unlink(temp_name, dir_fd=dir_fd)
            os.close(dir_fd)


def _freeze_unpriced_history(database: Unibase, *, today: dt.date | None = None) -> int:
    if not historical_pricing_enabled(database)[0]:
        return 0
    with database.connect(readonly=True) as conn:
        if conn.execute("select 1 from active_events where cost_usd is null limit 1").fetchone() is None:
            return 0
    today = today or _utc_today()
    seed = load_pricing_history_seed()
    monthly_cache = load_monthly_pricing(database.path, seed, today)
    current_month = today.isoformat()[:7]
    seed_month = seed["covered_through"][:7] if seed else None
    pricing = None

    def resolve_tariff(model: str, timestamp: str) -> tuple[TokenRates, str] | None:
        nonlocal pricing
        month = timestamp[:7]
        # Keep estimates dynamic while a completed month's catalog is still pending.
        if seed_month and seed_month < month < current_month and month not in monthly_cache and not is_free_model(model):
            return None
        if pricing is None:
            pricing = _load_freeze_pricing(database.path.with_name("pricing-cache.json"))
        return historical_tariff_for_event(
            model, timestamp, pricing, seed=seed, monthly_cache=monthly_cache, allow_bundled_fallback=False,
        )

    return freeze_estimates(database, resolve_tariff)


def sync_historical_pricing_snapshots(
    unibase_path: Path, *, force: bool = False, refresh_live: bool = False, today: dt.date | None = None,
) -> dict:
    """Refresh only completed post-seed months needed by local requests."""
    path = Path(unibase_path).resolve()
    database = Unibase(path, migrate=False)
    today = today or _utc_today()
    with HISTORY_SYNC_LOCK:
        if refresh_live:
            load_pricing(path.with_name("pricing-cache.json"), force=force)
        enabled, _ = historical_pricing_enabled(database)
        if (enabled or force) and (force or time.monotonic() >= HISTORY_SYNC_RETRY_AT.get(path, 0)):
            seed = load_pricing_history_seed()
            monthly_cache = load_monthly_pricing(path, seed, today)
            with database.connect(readonly=True) as conn:
                pending = _pending_history_months(conn, seed, monthly_cache, today)
            error = None
            try:
                for month in pending:
                    year, number = map(int, month.split("-"))
                    day = dt.date(year, number, calendar.monthrange(year, number)[1])
                    sha, models = fetch_litellm_pricing_snapshot(day)
                    _save_monthly_pricing(path, month, sha, models)
            except HTTPError as exc:
                error = "GitHub rate limit" if exc.code in {403, 429} else f"GitHub HTTP {exc.code}"
            except (ValueError, RecursionError):
                error = "Invalid LiteLLM historical catalog"
            except OSError:
                error = "Could not load or save historical rates"
            if error:
                HISTORY_SYNC_ERRORS[path] = error
                HISTORY_SYNC_RETRY_AT[path] = time.monotonic() + 300
            else:
                HISTORY_SYNC_ERRORS.pop(path, None)
                HISTORY_SYNC_RETRY_AT.pop(path, None)
        if enabled:
            with _advisory_unibase_write_lock(path), OPERATION_LOCKS.acquire("maintenance"):
                _freeze_unpriced_history(database, today=today)
        return historical_pricing_status(database, today=today)


def schedule_historical_pricing_sync(unibase_path: Path) -> None:
    path = Path(unibase_path).resolve()
    with HISTORY_WORKER_LOCK:
        if path in HISTORY_WORKERS:
            return
        HISTORY_WORKERS.add(path)

    def worker() -> None:
        try:
            sync_historical_pricing_snapshots(path, refresh_live=True)
        except (OSError, sqlite3.Error, OperationConflict):
            print("[MeterMesh] Historical pricing sync could not access Unibase", flush=True)
        finally:
            with HISTORY_WORKER_LOCK:
                HISTORY_WORKERS.discard(path)

    try:
        threading.Thread(target=worker, name="metermesh-historical-pricing", daemon=True).start()
    except RuntimeError:
        with HISTORY_WORKER_LOCK:
            HISTORY_WORKERS.discard(path)
        raise


def _event_tariff_lookup(pricing: dict, seed: dict | None, monthly_cache: dict[str, dict]):
    @cache
    def resolve(model: str, utc_day: str | None) -> tuple[TokenRates, str] | None:
        if utc_day is not None:
            return historical_tariff_for_event(model, utc_day, pricing, seed=seed, monthly_cache=monthly_cache)
        entry = _model_price_entry(model, pricing)
        if entry is not None:
            model_price, bundled = entry
            return _token_rates_from_price(model_price), "bundled fallback" if bundled else pricing["source"]
        if is_free_model(model):
            return (0.0, 0.0, 0.0, 0.0, 0.0), "free model rule"
        return None

    return resolve


def _stored_event_cost_sql(historical_enabled: bool, *, federated: bool = True) -> str:
    estimated = "cost_kind = 'estimated'"
    if not historical_enabled:
        estimated = f"host != 'local' and {estimated}" if federated else "0"
    return f"case when cost_kind = 'recorded' or ({estimated}) then cost_usd end"


def token_cost_usd(event: dict, pricing: dict) -> tuple[float, str | None]:
    rates = model_token_rates_with_1h_cache(event["model"], pricing)
    if rates is None:
        return 0.0, event["model"]
    cache_creation_tokens = max(int(event.get("cache_creation_input_tokens") or 0), 0)
    cache_read_tokens = event.get("cache_read_input_tokens")
    if cache_read_tokens is None:
        cache_read_tokens = max(int(event["cached_input_tokens"]) - cache_creation_tokens, 0)
    cost = token_cost_from_rates(
        rates, event["input_tokens"], int(cache_read_tokens), cache_creation_tokens,
        event["output_tokens"], int(event.get("cache_write_1h_tokens") or 0),
    )
    return cost, None


def resolve_range(
    range_name: str | None,
    start_day: str | None = None,
    end_day: str | None = None,
    ignore_auto_review: bool = False,
    today: dt.date | None = None,
) -> dict[str, str | int | bool | None]:
    range_name = normalize_range(range_name)
    today = today or dt.date.today()
    start_date: dt.date | None = None
    end_date: dt.date | None = None

    if range_name == "1d":
        start_date = today
        end_date = today
    elif range_name == "7d":
        start_date = today - dt.timedelta(days=6)
        end_date = today
    elif range_name == "30d":
        start_date = today - dt.timedelta(days=29)
        end_date = today
    elif range_name == "custom":
        start_date = parse_iso_day(start_day) or today
        end_date = parse_iso_day(end_day) or start_date
        if start_date > end_date:
            start_date, end_date = end_date, start_date

    return {
        "range": range_name,
        "start_day": start_date.isoformat() if start_date else None,
        "end_day": end_date.isoformat() if end_date else None,
        "start_ts": day_start_timestamp(start_date) if start_date else None,
        "ignore_auto_review": ignore_auto_review,
    }


def resolve_chart_range(
    range_name: str | None,
    start_day: str | None = None,
    end_day: str | None = None,
    ignore_auto_review: bool = False,
    today: dt.date | None = None,
) -> dict[str, str | int | bool | None]:
    range_name = normalize_chart_range(range_name)
    today = today or dt.date.today()
    start_date: dt.date | None = None
    end_date: dt.date | None = None

    if range_name == "1d":
        start_date = today
        end_date = today
    elif range_name == "3d":
        start_date = today - dt.timedelta(days=2)
        end_date = today
    elif range_name == "7d":
        start_date = today - dt.timedelta(days=6)
        end_date = today
    elif range_name == "14d":
        start_date = today - dt.timedelta(days=13)
        end_date = today
    elif range_name == "21d":
        start_date = today - dt.timedelta(days=20)
        end_date = today
    elif range_name == "30d":
        start_date = today - dt.timedelta(days=29)
        end_date = today
    elif range_name == "90d":
        start_date = today - dt.timedelta(days=89)
        end_date = today
    elif range_name == "6m":
        start_date = add_months(today, -6) + dt.timedelta(days=1)
        end_date = today
    elif range_name == "1y":
        start_date = today - dt.timedelta(days=364)
        end_date = today
    elif range_name == "custom":
        start_date = parse_iso_day(start_day) or (today - dt.timedelta(days=29))
        end_date = parse_iso_day(end_day) or today
        if start_date > end_date:
            start_date, end_date = end_date, start_date

    return {
        "range": range_name,
        "start_day": start_date.isoformat() if start_date else None,
        "end_day": end_date.isoformat() if end_date else None,
        "start_ts": day_start_timestamp(start_date) if start_date else None,
        "today_day": today.isoformat(),
        "ignore_auto_review": ignore_auto_review,
    }


def longest_streak(days: set[str]) -> int:
    if not days:
        return 0
    parsed = sorted(dt.date.fromisoformat(day) for day in days)
    best = current = 1
    for prev, day in zip(parsed, parsed[1:]):
        if day == prev + dt.timedelta(days=1):
            current += 1
        else:
            current = 1
        best = max(best, current)
    return best


def current_streak(days: set[str], today: dt.date | None = None) -> int:
    current = 0
    cursor = today if today is not None else dt.date.today()
    while cursor.isoformat() in days:
        current += 1
        cursor -= dt.timedelta(days=1)
    return current


def local_hour_from_iso_timestamp(value: str) -> str:
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone()
    return parsed.strftime("%Y-%m-%d %H:00")


def usage_event(
    thread_id: str,
    model: str,
    timestamp: str,
    usage: dict[str, int],
    source: str,
    classification: str,
    response_id: str | None = None,
) -> dict:
    raw_input_tokens = usage["input_tokens"]
    cached_input_tokens = usage["cached_input_tokens"]
    output_tokens = usage["output_tokens"]
    billable_input_tokens = max(raw_input_tokens - cached_input_tokens, 0)
    return {
        "thread_id": thread_id,
        "timestamp": timestamp,
        "hour": local_hour_from_iso_timestamp(timestamp),
        "day": day_from_iso_timestamp(timestamp),
        "model": model,
        "source": source,
        "classification": classification,
        "response_id": response_id,
        "input_tokens": billable_input_tokens,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": cached_input_tokens,
        "cached_input_tokens": cached_input_tokens,
        "raw_input_tokens": raw_input_tokens,
        "output_tokens": output_tokens,
        "reasoning_output_tokens": usage["reasoning_output_tokens"],
        "total_tokens": billable_input_tokens + output_tokens,
        "total_with_cached_tokens": raw_input_tokens + output_tokens,
    }


def scan_rollout_telemetry(rollout_path: Path, thread_id: str, model: str) -> dict[str, list[dict]]:
    scanned = scan_codex_rollout(rollout_path, thread_id, model)
    usage_events = []
    for item in scanned["usage_events"]:
        event = usage_event(
            thread_id,
            model,
            item["timestamp_utc"],
            {
                "input_tokens": item["input_tokens"] + item["cache_read_tokens"],
                "cached_input_tokens": item["cache_read_tokens"],
                "output_tokens": item["output_tokens"],
                "reasoning_output_tokens": item["reasoning_tokens"],
            },
            "deduplicated",
            "usage_update",
        )
        event["dedup_key"] = item["dedup_key"]
        usage_events.append(event)
    return {"usage_events": usage_events, "token_events": list(usage_events)}


def filter_telemetry_events(events: list[dict], filters: dict[str, str | int | bool | None]) -> list[dict]:
    start_day = filters.get("start_day")
    end_day = filters.get("end_day")
    return [
        event
        for event in events
        if (not start_day or event["day"] >= start_day) and (not end_day or event["day"] <= end_day)
    ]


def scan_token_telemetry(db_path: Path, start_ts: int | None, ignore_auto_review: bool) -> dict[str, list[dict]]:
    with connect(db_path) as conn:
        where_sql = "where rollout_path != ''"
        params: list[int] = []
        if start_ts is not None:
            where_sql += " and updated_at >= ?"
            params.append(start_ts)
        threads = conn.execute(
            f"""
            select id, rollout_path, coalesce(model, '(unknown)') model
            from threads
            {where_sql}
            """,
            params,
        ).fetchall()

    usage_events_by_key: dict[str, dict] = {}
    token_records: list[dict] = []
    for thread in threads:
        if ignore_auto_review and thread["model"] == AUTO_REVIEW_MODEL:
            continue
        rollout_path = Path(thread["rollout_path"])
        if not rollout_path.exists():
            continue
        result = scan_rollout_telemetry(rollout_path, thread["id"], thread["model"])
        token_records.extend(result["token_events"])
        for event in result["usage_events"]:
            previous = usage_events_by_key.get(event["dedup_key"])
            if previous is None or event["timestamp"] < previous["timestamp"]:
                usage_events_by_key[event["dedup_key"]] = event
    usage_events = sorted(usage_events_by_key.values(), key=lambda event: event["timestamp"])
    return {"usage_events": usage_events, "token_events": token_records}


def token_events(db_path: Path, filters: dict[str, str | int | bool | None]) -> list[dict]:
    telemetry = scan_token_telemetry(db_path, filters.get("start_ts"), bool(filters.get("ignore_auto_review")))
    return filter_telemetry_events(telemetry["usage_events"], filters)


def chart_granularity(start_day: dt.date, end_day: dt.date) -> str:
    span_days = (end_day - start_day).days + 1
    if span_days <= 90:
        return "day"
    if span_days <= 190:
        return "week"
    return "month"


def chart_bucket_for_day(day: dt.date, granularity: str) -> tuple[dt.date, dt.date, str]:
    if granularity == "week":
        start = day - dt.timedelta(days=day.weekday())
        end = start + dt.timedelta(days=6)
        label = f"{start.strftime('%b')} {start.day}"
        return start, end, label
    if granularity == "month":
        start = day.replace(day=1)
        end = dt.date(day.year, day.month, days_in_month(day.year, day.month))
        label = start.strftime("%b %Y")
        return start, end, label
    return day, day, f"{day.strftime('%b')} {day.day}"


def activity_from_timestamps(
    timestamps: list[int],
    filters: dict[str, str | int | bool | None],
    timezone: ZoneInfo,
    idle_timeout_seconds: int = ACTIVITY_IDLE_TIMEOUT_SECONDS,
    non_working_weekdays: tuple[int, ...] | list[int] = (5, 6),
    workdays_only: bool = False,
    *,
    already_sorted: bool = False,
) -> dict:
    ordered = timestamps if already_sorted else sorted(int(value) for value in timestamps)
    start_day = parse_iso_day(str(filters["start_day"])) if filters.get("start_day") else None
    end_day = parse_iso_day(str(filters["end_day"])) if filters.get("end_day") else None
    today = parse_iso_day(str(filters.get("today_day") or "")) or dt.datetime.now(timezone).date()
    if start_day is None and ordered:
        start_day = dt.datetime.fromtimestamp(ordered[0], timezone).date()
    if end_day is None:
        last_day = dt.datetime.fromtimestamp(ordered[-1], timezone).date() if ordered else today
        end_day = max(today, last_day)
    if start_day is None:
        start_day = end_day

    range_start = int(dt.datetime.combine(start_day, dt.time.min, timezone).timestamp())
    range_end = int(
        dt.datetime.combine(end_day + dt.timedelta(days=1), dt.time.min, timezone).timestamp()
    )
    intervals: list[tuple[int, int]] = []
    excluded_weekdays = set(non_working_weekdays)
    included_request_days: dict[str, int] = {}
    excluded_request_days: dict[str, int] = {}
    offset_segments = (
        _utc_offset_segments(
            timezone,
            max(range_start, ordered[0]),
            min(range_end, ordered[-1] + max(idle_timeout_seconds, 1)),
            max_segments=None,
        )
        if ordered else ()
    )
    segment_index = 0
    request_day_end = range_start
    last_start, last_end = range_start, range_start
    append_interval = intervals.append
    for timestamp in ordered if range_start < range_end else ():
        if timestamp >= range_end:
            break
        if timestamp >= range_start:
            if timestamp >= request_day_end:
                request_day = dt.datetime.fromtimestamp(timestamp, timezone).date()
                day_key = request_day.isoformat()
                target = (
                    excluded_request_days
                    if workdays_only and request_day.weekday() in excluded_weekdays
                    else included_request_days
                )
                if offset_segments:
                    while (
                        segment_index + 1 < len(offset_segments)
                        and timestamp >= offset_segments[segment_index + 1][0]
                    ):
                        segment_index += 1
                    offset = offset_segments[segment_index][1]
                    request_day_end = timestamp + SECONDS_PER_DAY - (timestamp + offset) % SECONDS_PER_DAY
                    # An offset change can repeat part of the previous date at midnight.
                    if segment_index + 1 < len(offset_segments):
                        request_day_end = min(request_day_end, offset_segments[segment_index + 1][0])
            target[day_key] = target.get(day_key, 0) + 1
        if idle_timeout_seconds > 0:
            interval_end = timestamp + idle_timeout_seconds
            if interval_end <= range_start:
                continue
            if interval_end > range_end:
                interval_end = range_end
            if timestamp > last_end:
                if last_end > last_start:
                    append_interval((last_start, last_end))
                last_start = timestamp
            last_end = interval_end
    if last_end > last_start:
        append_interval((last_start, last_end))

    included_daily_seconds: dict[str, int] = {}
    excluded_daily_seconds: dict[str, int] = {}
    included_focus_blocks = 0
    interval_segment_index = 0
    for interval_start, interval_end in intervals:
        cursor = interval_start
        interval_has_included_segment = False
        while cursor < interval_end:
            local_time = dt.datetime.fromtimestamp(cursor, timezone)
            local_day = local_time.date()
            utcoffset = local_time.utcoffset()
            offset = int(utcoffset.total_seconds()) if utcoffset else 0
            next_day_start = cursor + SECONDS_PER_DAY - (cursor + offset) % SECONDS_PER_DAY
            while (
                interval_segment_index + 1 < len(offset_segments)
                and cursor >= offset_segments[interval_segment_index + 1][0]
            ):
                interval_segment_index += 1
            if interval_segment_index + 1 < len(offset_segments):
                next_day_start = min(next_day_start, offset_segments[interval_segment_index + 1][0])
            segment_end = min(interval_end, next_day_start)
            day_key = local_day.isoformat()
            if workdays_only and local_day.weekday() in excluded_weekdays:
                excluded_daily_seconds[day_key] = (
                    excluded_daily_seconds.get(day_key, 0) + segment_end - cursor
                )
            else:
                included_daily_seconds[day_key] = (
                    included_daily_seconds.get(day_key, 0) + segment_end - cursor
                )
                interval_has_included_segment = True
            cursor = segment_end
        if interval_has_included_segment:
            included_focus_blocks += 1

    granularity = chart_granularity(start_day, end_day)
    days = []
    cursor, _, _ = chart_bucket_for_day(start_day, granularity)
    while cursor <= end_day:
        bucket_start, bucket_end, label = chart_bucket_for_day(cursor, granularity)
        visible_start = max(bucket_start, start_day)
        visible_end = min(bucket_end, end_day)
        bucket_seconds = 0
        bucket_excluded_seconds = 0
        bucket_requests = 0
        bucket_excluded_requests = 0
        bucket_all_excluded = workdays_only
        day_cursor = visible_start
        while day_cursor <= visible_end:
            day_key = day_cursor.isoformat()
            bucket_seconds += included_daily_seconds.get(day_key, 0)
            bucket_excluded_seconds += excluded_daily_seconds.get(day_key, 0)
            bucket_requests += included_request_days.get(day_key, 0)
            bucket_excluded_requests += excluded_request_days.get(day_key, 0)
            bucket_all_excluded = bucket_all_excluded and day_cursor.weekday() in excluded_weekdays
            day_cursor += dt.timedelta(days=1)
        days.append(
            {
                "day": bucket_start.isoformat(),
                "bucket_start": visible_start.isoformat(),
                "bucket_end": visible_end.isoformat(),
                "label": label,
                "active_seconds": bucket_seconds,
                "excluded_active_seconds": bucket_excluded_seconds,
                "raw_active_seconds": bucket_seconds + bucket_excluded_seconds,
                "request_count": bucket_requests,
                "excluded_request_count": bucket_excluded_requests,
                "raw_request_count": bucket_requests + bucket_excluded_requests,
                "fully_excluded": bucket_all_excluded,
            }
        )
        if granularity == "month":
            cursor = add_months(bucket_start, 1)
        elif granularity == "week":
            cursor = bucket_start + dt.timedelta(days=7)
        else:
            cursor = bucket_start + dt.timedelta(days=1)

    total_seconds = sum(included_daily_seconds.values())
    active_days = len(included_daily_seconds)
    calendar_period_days = (end_day - start_day).days + 1
    eligible_period_days = sum(
        not workdays_only or day.weekday() not in excluded_weekdays
        for day in (start_day + dt.timedelta(days=offset) for offset in range(calendar_period_days))
    )
    peak_day, peak_day_seconds = max(
        included_daily_seconds.items(), key=lambda item: item[1], default=("-", 0)
    )
    return {
        "range": filters["range"],
        "granularity": granularity,
        "range_start": start_day.isoformat(),
        "range_end": end_day.isoformat(),
        "idle_timeout_minutes": idle_timeout_seconds // 60,
        "workdays_only": workdays_only,
        "non_working_weekdays": sorted(excluded_weekdays),
        "total_seconds": total_seconds,
        "average_seconds_per_day": total_seconds / max(eligible_period_days, 1),
        "average_seconds_per_active_day": total_seconds / max(active_days, 1),
        "period_days": eligible_period_days,
        "calendar_period_days": calendar_period_days,
        "eligible_period_days": eligible_period_days,
        "active_days": active_days,
        "focus_blocks": included_focus_blocks,
        "request_count": sum(included_request_days.values()),
        "peak_day": peak_day,
        "peak_day_seconds": peak_day_seconds,
        "days": days,
    }


def chart_days_from_events(events: list[dict], filters: dict[str, str | int | bool | None]) -> dict:
    metric_keys = ("total_tokens", "total_with_cached_tokens")
    bucket_model_map: dict[str, dict[str, dict[str, int]]] = {}
    model_totals: dict[str, dict[str, int]] = {}
    daily_map: dict[str, dict] = {}
    start_day = parse_iso_day(str(filters["start_day"])) if filters.get("start_day") else None
    end_day = parse_iso_day(str(filters["end_day"])) if filters.get("end_day") else None

    event_days = [dt.date.fromisoformat(event["day"]) for event in events]
    if start_day is None and event_days:
        start_day = min(event_days)
    today = parse_iso_day(str(filters.get("today_day") or "")) or dt.date.today()
    if end_day is None:
        if event_days:
            end_day = max(today, max(event_days))
        else:
            end_day = today
    if start_day is None:
        start_day = end_day

    granularity = chart_granularity(start_day, end_day)
    for event in events:
        event_day = dt.date.fromisoformat(event["day"])
        daily = daily_map.setdefault(event["day"], {"day": event["day"], **{key: 0 for key in metric_keys}})
        for key in metric_keys:
            daily[key] += int(event[key])
        bucket_start, _, _ = chart_bucket_for_day(event_day, granularity)
        bucket_key = bucket_start.isoformat()
        model = event["model"]
        bucket_models = bucket_model_map.setdefault(bucket_key, {})
        bucket_totals = bucket_models.setdefault(model, {key: 0 for key in metric_keys})
        overall_totals = model_totals.setdefault(model, {key: 0 for key in metric_keys})
        for key in metric_keys:
            tokens = int(event[key])
            bucket_totals[key] += tokens
            overall_totals[key] += tokens

    days = []
    cursor, _, _ = chart_bucket_for_day(start_day, granularity)
    while cursor <= end_day:
        bucket_start, bucket_end, label = chart_bucket_for_day(cursor, granularity)
        day_key = bucket_start.isoformat()
        models = [
            {"model": model, **totals}
            for model, totals in sorted(
                bucket_model_map.get(day_key, {}).items(), key=lambda item: item[1]["total_tokens"], reverse=True
            )
            if totals["total_tokens"] or totals["total_with_cached_tokens"]
        ]
        days.append(
            {
                "day": day_key,
                "bucket_start": bucket_start.isoformat(),
                "bucket_end": bucket_end.isoformat(),
                "label": label,
                "total_tokens": sum(item["total_tokens"] for item in models),
                "total_with_cached_tokens": sum(item["total_with_cached_tokens"] for item in models),
                "models": models,
            }
        )
        if granularity == "month":
            cursor = add_months(bucket_start, 1)
        elif granularity == "week":
            cursor = bucket_start + dt.timedelta(days=7)
        else:
            cursor = bucket_start + dt.timedelta(days=1)

    models = [
        {"model": model, **totals}
        for model, totals in sorted(model_totals.items(), key=lambda item: item[1]["total_tokens"], reverse=True)
        if totals["total_tokens"] or totals["total_with_cached_tokens"]
    ]
    return {
        "range": filters["range"],
        "granularity": granularity,
        "range_start": start_day.isoformat() if start_day else None,
        "range_end": end_day.isoformat() if end_day else None,
        "days": days,
        "daily": sorted(daily_map.values(), key=lambda item: item["day"]),
        "models": models,
    }


def diagnostics_from_events(usage_events: list[dict], token_records: list[dict]) -> dict:
    rows: dict[tuple[str, str], dict] = {}

    def row_for(event: dict) -> dict:
        key = (event["hour"], event["model"])
        return rows.setdefault(
            key,
            {
                "hour": event["hour"],
                "model": event["model"],
                "raw_token_events": 0,
                "deduplicated_usage_updates": 0,
                "replayed_events": 0,
                "baseline_events": 0,
                "counter_resets": 0,
                "unverifiable_events": 0,
                "exact_usage_events": 0,
                "fallback_usage_events": 0,
                "deduplicated_usage_events": 0,
                "reported_tokens": 0,
                "deduplicated_tokens": 0,
            },
        )

    classification_keys = {
        "replayed_event": "replayed_events",
        "baseline_event": "baseline_events",
        "counter_reset": "counter_resets",
        "unverifiable_event": "unverifiable_events",
    }
    for event in token_records:
        row = row_for(event)
        row["raw_token_events"] += 1
        classification_key = classification_keys.get(event["classification"])
        if classification_key:
            row[classification_key] += 1
        row["reported_tokens"] += event["total_with_cached_tokens"]

    for event in usage_events:
        row = row_for(event)
        row["deduplicated_usage_updates"] += 1
        row[f'{event["source"]}_usage_events'] += 1
        row["deduplicated_tokens"] += event["total_with_cached_tokens"]

    result_rows = sorted(rows.values(), key=lambda row: (row["hour"], row["model"]), reverse=True)
    for row in result_rows:
        row["replay_rate"] = row["replayed_events"] / max(row["raw_token_events"], 1)
        row["estimated_local_overcount_tokens"] = max(row["reported_tokens"] - row["deduplicated_tokens"], 0)

    summary_keys = (
        "raw_token_events",
        "deduplicated_usage_updates",
        "replayed_events",
        "baseline_events",
        "counter_resets",
        "unverifiable_events",
        "exact_usage_events",
        "fallback_usage_events",
        "deduplicated_usage_events",
        "reported_tokens",
        "deduplicated_tokens",
    )
    summary = {key: sum(row[key] for row in result_rows) for key in summary_keys}
    summary["replay_rate"] = summary["replayed_events"] / max(summary["raw_token_events"], 1)
    summary["estimated_local_overcount_tokens"] = max(
        summary["reported_tokens"] - summary["deduplicated_tokens"], 0
    )
    return {"summary": summary, "rows": result_rows}


def load_usage(
    db_path: Path,
    range_name: str,
    start_day: str | None = None,
    end_day: str | None = None,
    ignore_auto_review: bool = False,
    chart_range: str | None = "30d",
    chart_start_day: str | None = None,
    chart_end_day: str | None = None,
    include_diagnostics: bool = False,
    provider: str = "codex",
    claude_projects_path: Path = DEFAULT_CLAUDE_PROJECTS,
    claude_db_path: Path = DEFAULT_CLAUDE_DB,
    today: dt.date | None = None,
) -> dict:
    provider = normalize_provider(provider)
    if provider == "claude":
        ignore_auto_review = False
        include_diagnostics = False
    filters = resolve_range(range_name, start_day, end_day, ignore_auto_review, today=today)
    chart_filters = resolve_chart_range(
        chart_range, chart_start_day, chart_end_day, ignore_auto_review, today=today
    )
    start_timestamps = [filters["start_ts"], chart_filters["start_ts"]]
    scan_start_ts = None if any(value is None for value in start_timestamps) else min(int(value) for value in start_timestamps)
    indexing = None
    if provider == "claude":
        indexing = index_claude_usage(claude_projects_path, claude_db_path)
        telemetry = {"usage_events": load_claude_events(claude_db_path, scan_start_ts), "token_events": []}
    else:
        telemetry = scan_token_telemetry(db_path, scan_start_ts, ignore_auto_review)
    events = filter_telemetry_events(telemetry["usage_events"], filters)
    chart_events = filter_telemetry_events(telemetry["usage_events"], chart_filters)
    diagnostic_token_records = filter_telemetry_events(telemetry["token_events"], filters)
    pricing = load_pricing()
    missing_price_models = set()

    daily_map: dict[str, dict] = {}
    model_map: dict[str, dict] = {}
    thread_ids = set()
    for event in events:
        event_cost, missing_model = token_cost_usd(event, pricing)
        if missing_model:
            missing_price_models.add(missing_model)
        event["cost_usd"] = event_cost
        thread_ids.add(event["thread_id"])
        day = event["day"]
        model = event["model"]
        daily = daily_map.setdefault(
            day,
            {
                "day": day,
                "sessions": set(),
                "input_tokens": 0,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
                "cached_input_tokens": 0,
                "raw_input_tokens": 0,
                "output_tokens": 0,
                "reasoning_output_tokens": 0,
                "total_tokens": 0,
                "total_with_cached_tokens": 0,
                "cost_usd": 0.0,
            },
        )
        daily["sessions"].add(event["thread_id"])
        model_row = model_map.setdefault(
            model,
            {
                "model": model,
                "sessions": set(),
                "input_tokens": 0,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
                "cached_input_tokens": 0,
                "raw_input_tokens": 0,
                "output_tokens": 0,
                "reasoning_output_tokens": 0,
                "total_tokens": 0,
                "total_with_cached_tokens": 0,
                "cost_usd": 0.0,
                "daily_map": {},
            },
        )
        model_row["sessions"].add(event["thread_id"])
        model_daily = model_row["daily_map"].setdefault(
            day,
            {
                "day": day,
                "sessions": set(),
                "input_tokens": 0,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
                "cached_input_tokens": 0,
                "raw_input_tokens": 0,
                "output_tokens": 0,
                "reasoning_output_tokens": 0,
                "total_tokens": 0,
                "total_with_cached_tokens": 0,
                "cost_usd": 0.0,
            },
        )
        model_daily["sessions"].add(event["thread_id"])
        for key in (
            "input_tokens",
            "cache_creation_input_tokens",
            "cache_read_input_tokens",
            "cached_input_tokens",
            "raw_input_tokens",
            "output_tokens",
            "reasoning_output_tokens",
            "total_tokens",
            "total_with_cached_tokens",
            "cost_usd",
        ):
            daily[key] += event[key]
            model_row[key] += event[key]
            model_daily[key] += event[key]

    day_rows = sorted(daily_map.values(), key=lambda row: row["day"])
    for row in day_rows:
        row["sessions"] = len(row["sessions"])

    model_rows = sorted(
        model_map.values(),
        key=lambda row: (row["total_with_cached_tokens"], row["total_tokens"], len(row["sessions"])),
        reverse=True,
    )
    for row in model_rows:
        row["sessions"] = len(row["sessions"])
        daily_rows = sorted(row.pop("daily_map").values(), key=lambda item: item["day"], reverse=True)
        for item in daily_rows:
            item["sessions"] = len(item["sessions"])
        row["active_days"] = len(daily_rows)
        row["daily"] = daily_rows

    days = {row["day"] for row in day_rows}
    favorite = model_rows[0]["model"] if model_rows else "-"
    peak = max(day_rows, key=lambda row: row["total_tokens"], default=None)
    total_input = sum(row["input_tokens"] for row in day_rows)
    total_cache_creation = sum(row["cache_creation_input_tokens"] for row in day_rows)
    total_cache_read = sum(row["cache_read_input_tokens"] for row in day_rows)
    total_cached = sum(row["cached_input_tokens"] for row in day_rows)
    total_output = sum(row["output_tokens"] for row in day_rows)
    total_reasoning = sum(row["reasoning_output_tokens"] for row in day_rows)
    total_tokens = sum(row["total_tokens"] for row in day_rows)
    total_with_cached = sum(row["total_with_cached_tokens"] for row in day_rows)
    total_cost = sum(row["cost_usd"] for row in day_rows)

    provider_label = "Claude" if provider == "claude" else "Codex"
    result = {
        "provider": provider,
        "provider_label": provider_label,
        "data_source": "Claude JSONL → SQLite" if provider == "claude" else "SQLite + JSONL",
        "supports_diagnostics": provider == "codex",
        "range": filters["range"],
        "range_start": filters["start_day"],
        "range_end": filters["end_day"],
        "ignore_auto_review": bool(filters["ignore_auto_review"]),
        "generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "totals": {
            "sessions": len(thread_ids),
            "active_days": len(days),
            "input_tokens": total_input,
            "cache_creation_input_tokens": total_cache_creation,
            "cache_read_input_tokens": total_cache_read,
            "cached_input_tokens": total_cached,
            "output_tokens": total_output,
            "reasoning_output_tokens": total_reasoning,
            "total_tokens": total_tokens,
            "total_with_cached_tokens": total_with_cached,
            "cost_usd": total_cost,
        },
        "daily": day_rows,
        "models": model_rows,
        "chart": chart_days_from_events(chart_events, chart_filters),
        "pricing": {
            "source": pricing["source"],
            "url": pricing["url"],
            "loaded_at": pricing["loaded_at"],
            "error": pricing["error"],
            "missing_models": sorted(missing_price_models),
        },
        "favorite_model": favorite,
        "current_streak": current_streak(days),
        "longest_streak": longest_streak(days),
        "peak_day": peak["day"] if peak else "-",
        "peak_day_tokens": peak["total_tokens"] if peak else 0,
    }
    if indexing is not None:
        result["indexing"] = indexing
    if include_diagnostics:
        result["diagnostics"] = diagnostics_from_events(events, diagnostic_token_records)
    return result


PROVIDER_LABELS = {
    "all": "All", "codex": "Codex", "claude": "Claude", "opencode": "OpenCode", "antigravity": "Antigravity",
    "zcode": "ZCode", "cliproxy": "CLIProxy",
}
AGGREGATE_KEYS = (
    "input_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "cached_input_tokens",
    "raw_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
    "total_with_cached_tokens",
    "cost_usd",
)


def resolve_timezone(value: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(value or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def event_from_active_row(
    row: dict, timezone: ZoneInfo, all_scope: bool, pricing: dict, *,
    historical_enabled: bool = True, resolve_tariff=None,
) -> tuple[dict, str | None]:
    timestamp = parse_iso_timestamp(str(row["timestamp_utc"]))
    local = timestamp.astimezone(timezone)
    provider = str(row["provider"])
    model = str(row["model"])
    model_label = f"{PROVIDER_LABELS[provider]} · {model}" if all_scope else model
    cache_read = int(row["cache_read_tokens"] or 0)
    cache_write = int(row["cache_write_tokens"] or 0)
    input_tokens = int(row["input_tokens"] or 0)
    output_tokens = int(row["output_tokens"] or 0)
    event = {
        "provider": provider,
        "thread_id": f'{provider}:{row["stream_key"]}',
        "timestamp": row["timestamp_utc"],
        "hour": local.strftime("%Y-%m-%d %H:00"),
        "day": local.date().isoformat(),
        "model": model_label,
        "model_key": f"{provider}:{model}",
        "source": row["semantics"],
        "classification": row["classification"],
        "input_tokens": input_tokens,
        "cache_creation_input_tokens": cache_write,
        "cache_write_1h_tokens": row.get("cache_write_1h_tokens", 0),
        "cache_read_input_tokens": cache_read,
        "cached_input_tokens": cache_read + cache_write,
        "raw_input_tokens": input_tokens + cache_read + cache_write,
        "output_tokens": output_tokens,
        "reasoning_output_tokens": int(row["reasoning_tokens"] or 0),
        "total_tokens": input_tokens + output_tokens,
        "total_with_cached_tokens": input_tokens + output_tokens + cache_read + cache_write,
        "cost_kind": row["cost_kind"],
        "event_label": {
            "exact": "Exact response usage",
            "cumulative_fallback": "Cumulative fallback",
            "claude_metadata": "Claude metadata",
            "claude_message_dedup": "Claude metadata",
            "opencode_recorded": f"Recorded by {PROVIDER_LABELS['opencode']}",
            "zcode_recorded": f"Recorded by {PROVIDER_LABELS['zcode']}",
            "cliproxy_keeper": "Recorded by CLIProxy",
            "antigravity_transcript": "Antigravity transcript",
        }.get(row["semantics"], str(row["semantics"])),
    }
    missing_model = None
    local = row.get("host", "local") == "local"
    stored = row["cost_kind"] == "recorded" or (
        row["cost_kind"] == "estimated" and (historical_enabled or not local)
    )
    if stored and row["cost_usd"] is not None:
        event["cost_usd"] = float(row["cost_usd"])
        event["cost_title"] = (
            f"Recorded by {PROVIDER_LABELS.get(provider, provider)}"
            if row["cost_kind"] == "recorded" else "Historical estimate"
        )
    else:
        if resolve_tariff is None:
            resolve_tariff = _event_tariff_lookup(pricing, load_pricing_history_seed(), {})
        tariff = resolve_tariff(model, row["timestamp_utc"][:10] if historical_enabled and local else None)
        if tariff is None:
            event.update(cost_usd=0.0, cost_kind="unavailable", cost_title="Unavailable")
            missing_model = model
        else:
            rates, source = tariff
            event.update(
                cost_usd=token_cost_from_rates(rates, input_tokens, cache_read, cache_write, output_tokens,
                                               int(event["cache_write_1h_tokens"] or 0)),
                cost_kind="estimated",
                cost_title="Historical estimate" if source.startswith("LiteLLM historical") else "Live catalog estimate",
            )
    return event, missing_model


def _aggregate_rows(events: list[dict]) -> tuple[list[dict], list[dict]]:
    daily_map: dict[str, dict] = {}
    model_map: dict[str, dict] = {}
    for event in events:
        day = event["day"]
        model = event["model"]
        daily = daily_map.setdefault(day, {"day": day, "sessions": set(), **{key: 0 for key in AGGREGATE_KEYS}})
        model_row = model_map.setdefault(
            event["model_key"],
            {
                "model": model,
                "model_key": event["model_key"],
                "provider": event["provider"],
                "sessions": set(),
                "daily_map": {},
                **{key: 0 for key in AGGREGATE_KEYS},
            },
        )
        model_daily = model_row["daily_map"].setdefault(
            day, {"day": day, "sessions": set(), **{key: 0 for key in AGGREGATE_KEYS}}
        )
        for target in (daily, model_row, model_daily):
            target["sessions"].add(event["thread_id"])
            for key in AGGREGATE_KEYS:
                target[key] += event[key]
    daily_rows = sorted(daily_map.values(), key=lambda row: row["day"])
    for row in daily_rows:
        row["sessions"] = len(row["sessions"])
    model_rows = sorted(
        model_map.values(),
        key=lambda row: (row["total_with_cached_tokens"], row["total_tokens"], len(row["sessions"])),
        reverse=True,
    )
    for row in model_rows:
        row["sessions"] = len(row["sessions"])
        model_days = sorted(row.pop("daily_map").values(), key=lambda item: item["day"], reverse=True)
        for item in model_days:
            item["sessions"] = len(item["sessions"])
        row["active_days"] = len(model_days)
        row["daily"] = model_days
    return daily_rows, model_rows


_UsageSources = tuple[tuple[str, str], ...]


def _usage_tables(
    sources: _UsageSources | None, cte_sql: str, cte_params: tuple[object, ...],
) -> Iterator[tuple[str | None, str, str, tuple[object, ...]]]:
    if sources is None:
        if cte_sql:
            yield None, "unified_active_events", cte_sql, cte_params
        else:
            yield "local", "active_events", "", ()
    else:
        for host, schema in sources:
            yield host, f"{schema}.active_events", "", ()


def _usage_where(
    provider: str,
    start_ts: int | None,
    end_ts: int | None,
    ignore_auto_review: bool,
    disabled_models: tuple[str, ...] | None = None,
    *,
    exclude_cliproxy_from_all: bool = False,
) -> tuple[str, list[object]]:
    clauses = []
    params: list[object] = []
    # Retain the indexed subquery for nonempty lists without adding bind variables.
    if disabled_models is None or disabled_models:
        clauses.append("model not in (select model from main.disabled_models)")
    if provider != "all":
        clauses.append("provider = ?")
        params.append(provider)
    elif exclude_cliproxy_from_all:
        # Equality terms let SQLite use the provider/time covering index.
        placeholders = ", ".join("?" for _ in PROVIDERS_WITHOUT_CLIPROXY)
        clauses.append(f"provider in ({placeholders})")
        params.extend(PROVIDERS_WITHOUT_CLIPROXY)
    if start_ts is not None:
        clauses.append("occurred_at >= ?")
        params.append(start_ts)
    if end_ts is not None:
        clauses.append("occurred_at < ?")
        params.append(end_ts)
    if ignore_auto_review:
        clauses.append("not (provider = 'codex' and model = ?)")
        params.append(AUTO_REVIEW_MODEL)
    return (" where " + " and ".join(clauses) if clauses else ""), params


def _register_local_day(conn: sqlite3.Connection, timezone: ZoneInfo) -> None:
    def local_day(occurred_at: int | float | None) -> str | None:
        if occurred_at is None:
            return None
        return dt.datetime.fromtimestamp(int(occurred_at), timezone).date().isoformat()

    conn.create_function("mm_local_day", 1, local_day, deterministic=True)


def _utc_offset_segments(
    timezone: ZoneInfo, start_ts: int | None, end_ts: int | None, *, max_segments: int | None = 32,
) -> tuple[tuple[int, int], ...]:
    """Return (inclusive UTC start, offset in seconds) for offset intervals covering [start_ts, end_ts)."""
    if start_ts is None or end_ts is None or end_ts <= start_ts:
        return ()

    def offset_at(timestamp: int) -> int:
        offset = dt.datetime.fromtimestamp(timestamp, timezone).utcoffset()
        return int(offset.total_seconds()) if offset else 0

    offset = offset_at(start_ts)
    segments = [(start_ts, offset)]
    previous = start_ts
    last_ts = end_ts - 1
    while previous < last_ts:
        current = min(previous + SECONDS_PER_DAY, last_ts)
        next_offset = offset_at(current)
        if next_offset != offset:
            before, after = previous, current
            while after - before > 1:
                middle = (before + after) // 2
                if offset_at(middle) == offset:
                    before = middle
                else:
                    after = middle
            segments.append((after, next_offset))
            if max_segments is not None and len(segments) > max_segments:
                return ()
            offset = next_offset
        previous = current
    return tuple(segments)


def _local_day_sql(segments: tuple[tuple[int, int], ...]) -> str:
    if not segments or any(start + offset < 0 for start, offset in segments):
        return "mm_local_day(occurred_at)"
    expressions = [f"(occurred_at + {offset}) / {SECONDS_PER_DAY}" for _, offset in segments]
    if len(expressions) == 1:
        return expressions[0]
    cases = " ".join(
        f"when occurred_at < {next_start} then {expression}"
        for (next_start, _), expression in zip(segments[1:], expressions)
    )
    return f"case {cases} else {expressions[-1]} end"


@lru_cache(maxsize=1024)
def _iso_usage_day(day: int | str) -> str:
    return (EPOCH_DATE + dt.timedelta(days=day)).isoformat() if isinstance(day, int) else day


def _usage_time_bounds(
    conn: sqlite3.Connection,
    provider: str,
    start_ts: int | None,
    end_ts: int | None,
    ignore_auto_review: bool,
    *,
    cte_sql: str = "",
    cte_params: tuple[object, ...] = (),
    sources: _UsageSources | None = None,
    disabled_models: tuple[str, ...] | None = None,
    exclude_cliproxy_from_all: bool = False,
) -> tuple[int | None, int | None]:
    where, params = _usage_where(
        provider, start_ts, end_ts, ignore_auto_review, disabled_models,
        exclude_cliproxy_from_all=exclude_cliproxy_from_all,
    )
    starts, ends = [], []
    for _, table, prefix, prefix_params in _usage_tables(sources, cte_sql, cte_params):
        if prefix:
            sql = f"{prefix}select min(occurred_at), max(occurred_at) from {table}{where}"
            values = (*prefix_params, *params)
        else:
            sql = (
                f"select (select min(occurred_at) from {table}{where}), "
                f"(select max(occurred_at) from {table}{where})"
            )
            values = params * 2
        first, last = conn.execute(sql, values).fetchone()
        if first is not None:
            starts.append(int(first))
            ends.append(int(last))
    return (min(starts), max(ends) + 1) if starts else (start_ts, end_ts)


def _usage_pricing_day_sql(
    historical_enabled: bool, federated: bool, stored_cost: str = "effective_cost",
) -> str:
    if not historical_enabled:
        return "null"
    local = "host = 'local' and " if federated else ""
    return f"case when {local}({stored_cost}) is null then substr(timestamp_utc, 1, 10) end"


def _usage_row_order(row: dict) -> tuple[int, int]:
    return row["first_occurred_at"], row["first_event_id"]


def _usage_group_rows(
    conn: sqlite3.Connection,
    provider: str,
    start_ts: int | None,
    end_ts: int | None,
    ignore_auto_review: bool,
    local_day_sql: str,
    *,
    cte_sql: str = "",
    cte_params: tuple[object, ...] = (),
    historical_enabled: bool = True,
    sources: _UsageSources | None = None,
    disabled_models: tuple[str, ...] | None = None,
    exclude_cliproxy_from_all: bool = False,
    merge_hosts: bool = True,
) -> list[dict]:
    where, params = _usage_where(
        provider, start_ts, end_ts, ignore_auto_review, disabled_models,
        exclude_cliproxy_from_all=exclude_cliproxy_from_all,
    )
    rows = []
    for host, table, prefix, prefix_params in _usage_tables(sources, cte_sql, cte_params):
        stored_cost = _stored_event_cost_sql(historical_enabled or host not in (None, "local"), federated=bool(prefix))
        repriced = f"({stored_cost}) is null"
        pricing_day = _usage_pricing_day_sql(historical_enabled and host in (None, "local"), bool(prefix), stored_cost)
        host_column = ", host" if prefix else ""
        sql = f"""
            {prefix}select {local_day_sql} day, {pricing_day} pricing_day,
                   provider, model, native_provider_id,
                   count(*) event_count,
                   sum(input_tokens) input_tokens,
                   sum(cache_read_tokens) cache_read_tokens,
                   sum(cache_write_tokens) cache_write_tokens,
                   sum(output_tokens) output_tokens,
                   sum(reasoning_tokens) reasoning_tokens,
                   sum(case when cost_kind = 'recorded' then cost_usd else 0.0 end) recorded_cost,
                   sum(case when cost_kind = 'estimated' then {stored_cost} end) stored_estimated_cost,
                   sum(case when {repriced} then input_tokens else 0 end) repriced_input_tokens,
                   sum(case when {repriced} then cache_read_tokens else 0 end) repriced_cache_read_tokens,
                   sum(case when {repriced} then max(cache_write_tokens, 0) else 0 end) repriced_cache_write_tokens,
                   sum(case when {repriced} then min(max(cache_write_1h_tokens, 0), max(cache_write_tokens, 0))
                            else 0 end) repriced_cache_write_1h_tokens,
                   sum(case when {repriced} then output_tokens else 0 end) repriced_output_tokens,
                   sum({repriced}) repriced_events,
                   sum(classification = 'counter_reset') counter_resets,
                   sum(classification = 'unverifiable_event') unverifiable_events,
                   sum(semantics = 'exact') exact_usage_events,
                   sum(semantics = 'cumulative_fallback') fallback_usage_events,
                   min(occurred_at) first_occurred_at,
                   min(canonical_event_id) first_event_id{host_column}
            from {table}{where}
            group by {"host, " if prefix else ""}day, pricing_day, provider, model, native_provider_id
            order by first_occurred_at, first_event_id{host_column}, day, pricing_day, provider, model, native_provider_id
        """
        for raw in conn.execute(sql, (*prefix_params, *params)):
            row = dict(raw)
            row["day"] = _iso_usage_day(row["day"])
            row["host"] = host if host is not None else row["host"]
            row["native_provider_id"] = row["native_provider_id"] or row["provider"]
            rows.append(row)
    if sources is not None and len(sources) > 1:
        rows.sort(key=lambda row: (*_usage_row_order(row), row["host"]))
    if not merge_hosts:
        return rows
    return _merge_usage_group_rows(rows)


def _merge_usage_group_rows(rows: list[dict]) -> list[dict]:
    # Merge per-host aggregates in arbitrary-precision Python ints so combining
    # across hosts can never overflow SQLite's signed 64-bit SUM().
    merged: dict[tuple, dict] = {}
    int_fields = (
        "event_count",
        "input_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "output_tokens",
        "reasoning_tokens",
        "repriced_input_tokens",
        "repriced_cache_read_tokens",
        "repriced_cache_write_tokens",
        "repriced_cache_write_1h_tokens",
        "repriced_output_tokens",
        "repriced_events",
        "counter_resets",
        "unverifiable_events",
        "exact_usage_events",
        "fallback_usage_events",
    )
    for row in rows:
        row.pop("host")
        key = (row["day"], row["pricing_day"], row["provider"], row["model"], row["native_provider_id"])
        bucket = merged.get(key)
        if bucket is None:
            merged[key] = row
        else:
            for field in int_fields:
                bucket[field] = int(bucket[field] or 0) + int(row[field] or 0)
            bucket["stored_estimated_cost"] = float(bucket["stored_estimated_cost"] or 0.0) + float(
                row["stored_estimated_cost"] or 0.0
            )
            bucket["recorded_cost"] = float(bucket["recorded_cost"] or 0.0) + float(row["recorded_cost"] or 0.0)
            bucket["first_occurred_at"] = min(bucket["first_occurred_at"], row["first_occurred_at"])
            bucket["first_event_id"] = min(bucket["first_event_id"], row["first_event_id"])
    return sorted(merged.values(), key=_usage_row_order)


def _usage_session_rows(
    conn: sqlite3.Connection,
    provider: str,
    start_ts: int | None,
    end_ts: int | None,
    ignore_auto_review: bool,
    local_day_sql: str,
    *,
    cte_sql: str = "",
    cte_params: tuple[object, ...] = (),
    sources: _UsageSources | None = None,
    disabled_models: tuple[str, ...] | None = None,
    exclude_cliproxy_from_all: bool = False,
) -> list[dict]:
    where, params = _usage_where(
        provider, start_ts, end_ts, ignore_auto_review, disabled_models,
        exclude_cliproxy_from_all=exclude_cliproxy_from_all,
    )
    cursor = conn.cursor()
    cursor.row_factory = None
    rows = []
    for host, table, prefix, prefix_params in _usage_tables(sources, cte_sql, cte_params):
        columns = f"{local_day_sql}, provider, stream_key, model"
        if prefix:
            sql = f"{prefix}select distinct {columns}, host from {table}{where}"
            tuples = cursor.execute(sql, (*prefix_params, *params))
            rows.extend(
                {"day": _iso_usage_day(day), "host": host_id, "provider": name, "stream_key": stream, "model": model}
                for day, name, stream, model, host_id in tuples
            )
        else:
            tuples = cursor.execute(f"select distinct {columns} from {table}{where}", params)
            rows.extend(
                {"day": _iso_usage_day(day), "host": host, "provider": name, "stream_key": stream, "model": model}
                for day, name, stream, model in tuples
            )
    return rows


def _chart_token_row(raw: sqlite3.Row | dict) -> dict:
    total = int(raw["input_tokens"] or 0) + int(raw["output_tokens"] or 0)
    return {
        "day": _iso_usage_day(raw["day"]),
        "provider": raw["provider"],
        "model": raw["model"],
        "total_tokens": total,
        "total_with_cached_tokens": total + int(raw["cache_read_tokens"] or 0) + int(raw["cache_write_tokens"] or 0),
        "first_occurred_at": int(raw["first_occurred_at"]),
        "first_event_id": int(raw["first_event_id"]),
        "host": raw["host"],
    }


def _merge_chart_group_rows(rows: Iterable[dict], *, by_host: bool = False) -> list[dict]:
    merged: dict[tuple, dict] = {}
    for row in rows:
        key = (row["day"], row["provider"], row["model"])
        if by_host:
            key = (row["host"], *key)
        bucket = merged.get(key)
        if bucket is None:
            merged[key] = row
        else:
            bucket["total_tokens"] += row["total_tokens"]
            bucket["total_with_cached_tokens"] += row["total_with_cached_tokens"]
            bucket["first_occurred_at"] = min(bucket["first_occurred_at"], row["first_occurred_at"])
            bucket["first_event_id"] = min(bucket["first_event_id"], row["first_event_id"])
    if by_host:
        # The original chart query ordered per-host groups before merging. The
        # minimum timestamp and event ID can come from different usage buckets.
        return sorted(merged.values(), key=lambda row: (
            *_usage_row_order(row), row["host"], row["day"], row["provider"], row["model"],
        ))
    for row in merged.values():
        row.pop("host")
    return sorted(merged.values(), key=_usage_row_order)


def _chart_group_rows(
    conn: sqlite3.Connection,
    provider: str,
    start_ts: int | None,
    end_ts: int | None,
    ignore_auto_review: bool,
    local_day_sql: str,
    *,
    cte_sql: str = "",
    cte_params: tuple[object, ...] = (),
    sources: _UsageSources | None = None,
    disabled_models: tuple[str, ...] | None = None,
    exclude_cliproxy_from_all: bool = False,
) -> list[dict]:
    where, params = _usage_where(
        provider, start_ts, end_ts, ignore_auto_review, disabled_models,
        exclude_cliproxy_from_all=exclude_cliproxy_from_all,
    )
    rows = []
    for host, table, prefix, prefix_params in _usage_tables(sources, cte_sql, cte_params):
        host_column = "host" if prefix else "? as host"
        values = (*prefix_params, *(() if prefix else (host,)), *params)
        sql = f"""
            {prefix}select {local_day_sql} day, provider, model,
                   sum(input_tokens) input_tokens,
                   sum(output_tokens) output_tokens,
                   sum(cache_read_tokens) cache_read_tokens,
                   sum(cache_write_tokens) cache_write_tokens,
                   min(occurred_at) first_occurred_at,
                   min(canonical_event_id) first_event_id,
                   {host_column}
            from {table}{where}
            group by {"host, " if prefix else ""}day, provider, model
            order by first_occurred_at, first_event_id, host, day, provider, model
        """
        rows.extend(_chart_token_row(row) for row in conn.execute(sql, values))
    if sources is not None and len(sources) > 1:
        rows.sort(key=lambda row: (*_usage_row_order(row), row["host"]))
    return _merge_chart_group_rows(rows)


def _chart_day_filter_matches_timestamps(
    segments: tuple[tuple[int, int], ...],
    actual_end_ts: int | None,
    chart_filters: dict[str, str | int | bool | None],
    chart_start_ts: int | None,
    chart_end_ts: int | None,
) -> bool:
    if not segments or actual_end_ts is None:
        return False
    # A fold across midnight can make membership in a local day differ from
    # membership in the UTC interval bounded by the first local midnights.
    lower, upper = (
        (dt.date.fromisoformat(str(chart_filters[key])) - EPOCH_DATE).days * SECONDS_PER_DAY
        if chart_filters[key] else None
        for key in ("start_day", "end_day")
    )
    ends = [start for start, _ in segments[1:]] + [actual_end_ts]
    for (start, offset), end in zip(segments, ends):
        day_start = start if lower is None else max(start, lower - offset)
        day_end = end if upper is None else min(end, upper + SECONDS_PER_DAY - offset)
        time_start = start if chart_start_ts is None else max(start, chart_start_ts)
        time_end = end if chart_end_ts is None else min(end, chart_end_ts)
        if (day_start, day_end) != (time_start, time_end) and (day_start < day_end or time_start < time_end):
            return False
    return True


def _activity_timestamps(
    conn: sqlite3.Connection,
    provider: str,
    start_ts: int | None,
    end_ts: int | None,
    ignore_auto_review: bool,
    *,
    cte_sql: str = "",
    cte_params: tuple[object, ...] = (),
    sources: _UsageSources | None = None,
    disabled_models: tuple[str, ...] | None = None,
    exclude_cliproxy_from_all: bool = False,
) -> list[int]:
    query_start = start_ts - ACTIVITY_IDLE_TIMEOUT_SECONDS if start_ts is not None else None
    where, params = _usage_where(
        provider, query_start, end_ts, ignore_auto_review, disabled_models,
        exclude_cliproxy_from_all=exclude_cliproxy_from_all,
    )
    cursor = conn.cursor()
    cursor.row_factory = None
    timestamps = []
    # When excluding CLIProxy from All, SQLite scans active_events_provider_time
    # per provider; omit ORDER BY so SQLite avoids a temp B-tree and let Timsort
    # merge the <= 5 already-ordered provider runs in C.
    skip_sql_order = provider == "all" and exclude_cliproxy_from_all
    order_clause = "" if skip_sql_order else " order by occurred_at"
    for _, table, prefix, prefix_params in _usage_tables(sources, cte_sql, cte_params):
        sql = f"{prefix}select occurred_at from {table}{where}{order_clause}"
        timestamps.extend(timestamp for timestamp, in cursor.execute(sql, (*prefix_params, *params)))
    if skip_sql_order or (sources is not None and len(sources) > 1):
        timestamps.sort()
    return timestamps


def _repriced_models(
    conn: sqlite3.Connection,
    provider: str,
    start_ts: int | None,
    end_ts: int | None,
    ignore_auto_review: bool,
    *,
    cte_sql: str = "",
    cte_params: tuple[object, ...] = (),
    historical_enabled: bool = True,
    sources: _UsageSources | None = None,
    disabled_models: tuple[str, ...] | None = None,
    exclude_cliproxy_from_all: bool = False,
) -> list[tuple[str, str | None]]:
    where, params = _usage_where(
        provider, start_ts, end_ts, ignore_auto_review, disabled_models,
        exclude_cliproxy_from_all=exclude_cliproxy_from_all,
    )
    models: dict[tuple[str, str | None], None] = {}
    for host, table, prefix, prefix_params in _usage_tables(sources, cte_sql, cte_params):
        stored_cost = _stored_event_cost_sql(historical_enabled or host not in (None, "local"), federated=bool(prefix))
        pricing_day = _usage_pricing_day_sql(historical_enabled and host in (None, "local"), bool(prefix), stored_cost)
        cost_filter = (" and " if where else " where ") + f"({stored_cost}) is null"
        sql = f"{prefix}select distinct model, {pricing_day} from {table}{where}{cost_filter}"
        models.update(((str(row[0]), row[1]), None) for row in conn.execute(sql, (*prefix_params, *params)))
    return list(models)


def _price_usage_group(row: dict, resolve_tariff, all_scope: bool) -> dict:
    provider = str(row["provider"])
    model = str(row["model"])
    model_label = f"{PROVIDER_LABELS[provider]} · {model}" if all_scope else model
    input_tokens = int(row["input_tokens"] or 0)
    cache_read = int(row["cache_read_tokens"] or 0)
    cache_write = int(row["cache_write_tokens"] or 0)
    output_tokens = int(row["output_tokens"] or 0)
    recorded_cost = float(row["recorded_cost"] or 0)
    repriced_events = int(row["repriced_events"] or 0)
    stored_estimated_cost = float(row["stored_estimated_cost"] or 0.0)
    repriced_cost = 0.0
    missing_model = None
    repricing_source = None
    if repriced_events:
        tariff = resolve_tariff(model, row["pricing_day"])
        if tariff is None:
            missing_model = model
        else:
            rates, repricing_source = tariff
            repriced_cost = token_cost_from_rates(
                rates, int(row["repriced_input_tokens"] or 0), int(row["repriced_cache_read_tokens"] or 0),
                int(row["repriced_cache_write_tokens"] or 0), int(row["repriced_output_tokens"] or 0),
                int(row["repriced_cache_write_1h_tokens"] or 0),
            )
    estimated_cost = stored_estimated_cost + repriced_cost
    return {
        **row,
        "model": model_label,
        "raw_model": model,
        "model_key": f"{provider}:{model}",
        "input_tokens": input_tokens,
        "cache_creation_input_tokens": cache_write,
        "cache_read_input_tokens": cache_read,
        "cached_input_tokens": cache_read + cache_write,
        "raw_input_tokens": input_tokens + cache_read + cache_write,
        "output_tokens": output_tokens,
        "reasoning_output_tokens": int(row["reasoning_tokens"] or 0),
        "total_tokens": input_tokens + output_tokens,
        "total_with_cached_tokens": input_tokens + output_tokens + cache_read + cache_write,
        "cost_usd": recorded_cost + estimated_cost,
        "recorded_cost": recorded_cost,
        "estimated_cost": estimated_cost,
        "unavailable_cost_events": repriced_events if missing_model else 0,
        "missing_model": missing_model,
        "repricing_source": repricing_source,
    }


def _chart_days_from_aggregate_rows(rows: list[dict], filters: dict[str, str | int | bool | None]) -> dict:
    metric_keys = ("total_tokens", "total_with_cached_tokens")
    bucket_model_map: dict[str, dict[str, dict[str, object]]] = {}
    model_totals: dict[str, dict[str, object]] = {}
    daily_map: dict[str, dict] = {}
    start_day = parse_iso_day(str(filters["start_day"])) if filters.get("start_day") else None
    end_day = parse_iso_day(str(filters["end_day"])) if filters.get("end_day") else None
    event_days = [dt.date.fromisoformat(str(row["day"])) for row in rows]
    if start_day is None and event_days:
        start_day = min(event_days)
    today = parse_iso_day(str(filters.get("today_day") or "")) or dt.date.today()
    if end_day is None:
        end_day = max(today, max(event_days)) if event_days else today
    if start_day is None:
        start_day = end_day

    granularity = chart_granularity(start_day, end_day)
    for row in rows:
        event_day = dt.date.fromisoformat(str(row["day"]))
        day_key = str(row["day"])
        daily = daily_map.setdefault(day_key, {"day": day_key, **{key: 0 for key in metric_keys}})
        for key in metric_keys:
            daily[key] += int(row[key])
        bucket_start, _, _ = chart_bucket_for_day(event_day, granularity)
        bucket_key = bucket_start.isoformat()
        model = str(row["model"])
        bucket_models = bucket_model_map.setdefault(bucket_key, {})
        metadata = {key: 0 for key in metric_keys}
        bucket_totals = bucket_models.setdefault(model, dict(metadata))
        overall_totals = model_totals.setdefault(model, dict(metadata))
        for key in metric_keys:
            tokens = int(row[key])
            bucket_totals[key] = int(bucket_totals[key]) + tokens
            overall_totals[key] = int(overall_totals[key]) + tokens

    days = []
    cursor, _, _ = chart_bucket_for_day(start_day, granularity)
    while cursor <= end_day:
        bucket_start, bucket_end, label = chart_bucket_for_day(cursor, granularity)
        day_key = bucket_start.isoformat()
        models = [
            {"model": model, **totals}
            for model, totals in sorted(
                bucket_model_map.get(day_key, {}).items(), key=lambda item: int(item[1]["total_tokens"]), reverse=True
            )
            if totals["total_tokens"] or totals["total_with_cached_tokens"]
        ]
        days.append({
            "day": day_key,
            "bucket_start": bucket_start.isoformat(),
            "bucket_end": bucket_end.isoformat(),
            "label": label,
            "total_tokens": sum(item["total_tokens"] for item in models),
            "total_with_cached_tokens": sum(item["total_with_cached_tokens"] for item in models),
            "models": models,
        })
        if granularity == "month":
            cursor = add_months(bucket_start, 1)
        elif granularity == "week":
            cursor = bucket_start + dt.timedelta(days=7)
        else:
            cursor = bucket_start + dt.timedelta(days=1)

    models = [
        {"model": model, **totals}
        for model, totals in sorted(model_totals.items(), key=lambda item: int(item[1]["total_tokens"]), reverse=True)
        if totals["total_tokens"] or totals["total_with_cached_tokens"]
    ]
    return {
        "range": filters["range"],
        "granularity": granularity,
        "range_start": start_day.isoformat(),
        "range_end": end_day.isoformat(),
        "days": days,
        "daily": sorted(daily_map.values(), key=lambda item: item["day"]),
        "models": models,
    }


def _scoped_remote_issues(ctx: FederatedReadContext | None) -> list[dict[str, object]]:
    if ctx is None or ctx.host == "local":
        return []
    if ctx.host == "all":
        return list(ctx.remote_issues)
    # Keep unattributed inbox-level issues at host=all scope so an unrelated
    # rejected file never shows up as an error on a healthy remote host.
    return [
        issue for issue in ctx.remote_issues
        if issue.get("host_id") == ctx.host
    ]


def _clear_usage_response_cache() -> None:
    with USAGE_RESPONSE_CACHE_LOCK:
        USAGE_RESPONSE_CACHE.clear()


def _invalidate_federated_response_caches(_host_id: str | None = None) -> None:
    _clear_usage_response_cache()
    with suppress(Exception):
        import wrapped_usage
        with wrapped_usage.RESPONSE_CACHE_LOCK:
            wrapped_usage.RESPONSE_CACHE.clear()


def _peer_manager_for_handler(
    unibase_path: Path,
    *,
    peers_file: Path | None = None,
    explicit_peers_file: bool = False,
    local_host_id: str | None = None,
) -> PeerSyncManager:
    if peers_file is not None:
        resolved_path, _ = resolve_peers_file(unibase_path, cli_value=peers_file)
        resolved_explicit = explicit_peers_file
    else:
        resolved_path, resolved_explicit = resolve_peers_file(unibase_path)
    return get_peer_sync_manager(
        unibase_path,
        peers_file=resolved_path,
        explicit_peers_file=resolved_explicit,
        local_host_id=local_host_id,
        on_snapshot_updated=_invalidate_federated_response_caches,
    )


def _merge_remote_peer_health(
    unibase_path: Path,
    *,
    host_scope: str,
    remote_hosts: list[dict[str, object]],
    remote_issues: list[dict[str, object]],
    sync_dirs: tuple[Path, ...] | list[Path] | None = None,
    peers_file: Path | None = None,
    explicit_peers_file: bool = False,
    local_host_id: str | None = None,
) -> tuple[list[dict[str, object]], list[dict[str, object]], dict[str, object], list[dict[str, object]]]:
    """Attach sanitized HTTP peer transport health onto remote_hosts and remote_issues without I/O."""
    peer_mgr = _peer_manager_for_handler(
        unibase_path,
        peers_file=peers_file,
        explicit_peers_file=explicit_peers_file,
        local_host_id=local_host_id,
    )
    peer_status = peer_mgr.status_snapshot()
    peers_by_id = {
        str(entry["host_id"]): entry
        for entry in peer_status.get("peers", [])
        if isinstance(entry, dict) and entry.get("host_id")
    }

    enriched_hosts: list[dict[str, object]] = []
    for item in remote_hosts:
        copy = dict(item)
        h_id = str(copy.get("host_id") or "")
        published_transport = str(copy.get("transport") or "inbox")
        copy["transport"] = published_transport
        peer_entry = peers_by_id.get(h_id)
        peer_active = bool(peer_entry and peer_entry.get("enabled") and not peer_entry.get("forgotten"))
        if peer_entry is not None and (peer_active or published_transport == "http"):
            copy["syncing"] = bool(peer_entry.get("syncing"))
            copy["last_attempt_at"] = peer_entry.get("last_attempt_at")
            copy["last_success_at"] = peer_entry.get("last_success_at")
            copy["last_error_code"] = peer_entry.get("last_error_code")
            copy["last_error_message"] = peer_entry.get("last_error_message")
            if peer_entry.get("syncing"):
                copy["status"] = "syncing"
            elif peer_entry.get("last_error_code"):
                copy["status"] = "error"
        else:
            copy.setdefault("syncing", False)
            copy.setdefault("last_attempt_at", None)
            copy.setdefault("last_success_at", copy.get("received_at"))
            copy.setdefault("last_error_code", None)
        enriched_hosts.append(copy)

    merged_issues: list[dict[str, object]] = [dict(issue) for issue in remote_issues]
    existing_conflicts = {
        str(issue.get("host_id") or "")
        for issue in merged_issues
        if issue.get("kind") == "transport_conflict"
    }

    if host_scope != "local":
        for issue in peer_status.get("issues", []):
            if not isinstance(issue, dict):
                continue
            if host_scope != "all" and issue.get("host_id") != host_scope:
                continue
            merged_issues.append(dict(issue))

        inbox_host_ids = get_last_inbox_host_ids(unibase_path, sync_dirs=sync_dirs)
        for h_id in sorted(inbox_host_ids):
            peer_entry = peers_by_id.get(h_id)
            if not peer_entry or not peer_entry.get("enabled") or peer_entry.get("forgotten"):
                continue
            if h_id in existing_conflicts:
                continue
            if host_scope != "all" and host_scope != h_id:
                continue
            merged_issues.append({
                "kind": "transport_conflict",
                "host_id": h_id,
                "label": str(peer_entry.get("display_name") or h_id),
                "severity": "warn",
                "message": "Host is configured in both peers.json and inbox/sync-dir; HTTP peer transport is authoritative",
            })

    forgotten_hosts = list_ignored_hosts(unibase_path) if host_scope == "all" else []
    for item in forgotten_hosts:
        h_id = str(item.get("host_id") or "")
        peer_entry = peers_by_id.get(h_id)
        item["configured_peer"] = bool(peer_entry and peer_entry.get("enabled"))
    return enriched_hosts, merged_issues, peer_status, forgotten_hosts


def _diagnostics_from_unibase(
    unibase: Unibase,
    provider: str,
    groups: list[dict],
    *,
    ctx: FederatedReadContext | None = None,
    sync_dirs: tuple[Path, ...] | list[Path] | None = None,
    peers_file: Path | None = None,
    explicit_peers_file: bool = False,
) -> dict:
    providers = SOURCE_PROVIDERS if provider == "all" else (provider,)
    include_local = True if ctx is None else ctx.includes_local
    source_rows = [
        row for row in unibase.sources() if row["provider"] in providers and row["kind"] != "local_archive"
    ] if include_local else []
    local_archives = LocalArchives(unibase).summary() if include_local else None
    provider_breakdown = {}
    for name in providers:
        provider_groups = [row for row in groups if row["provider"] == name]
        provider_sources = [row for row in source_rows if row["provider"] == name]
        provider_breakdown[name] = {
            "events": sum(int(row["event_count"]) for row in provider_groups),
            "sources": len(provider_sources),
            "stale_sources": sum(int(row["stale"]) for row in provider_sources),
            "error_sources": sum(row["discovery_status"] == "error" for row in provider_sources),
        }
    conflicts: int | None
    archive_estimate_conflicts = []
    if include_local:
        with unibase.connect(readonly=True) as conn:
            conflicts = int(
                conn.execute(
                    """
                    select count(*)
                    from main.canonical_events canonical
                    join main.active_events active
                      on active.provider = canonical.provider and active.event_key = canonical.event_key
                    where canonical.conflict_state = 'conflict'
                      and active.model not in (select model from main.disabled_models)
                      and (? = 'all' or canonical.provider = ?)
                    """,
                    (provider, provider),
                ).fetchone()[0]
            )
            archive_estimate_conflicts = [
                {"provider": row["provider"], "count": row["count"]}
                for row in conn.execute("""
                    select provider, count from diagnostic_events
                    where kind = 'archive_frozen_estimate_conflict' and (? = 'all' or provider = ?)
                    order by provider
                """, (provider, provider))
            ]
    else:
        conflicts = None
    summary = {
        "raw_token_events": 0,
        "deduplicated_usage_updates": sum(int(row["event_count"]) for row in groups),
        "replayed_events": 0,
        "baseline_events": 0,
        "counter_resets": sum(int(row["counter_resets"] or 0) for row in groups),
        "unverifiable_events": sum(int(row["unverifiable_events"] or 0) for row in groups),
        "exact_usage_events": sum(int(row["exact_usage_events"] or 0) for row in groups),
        "fallback_usage_events": sum(int(row["fallback_usage_events"] or 0) for row in groups),
        "reported_tokens": sum(int(row["total_with_cached_tokens"]) for row in groups),
        "deduplicated_tokens": sum(int(row["total_with_cached_tokens"]) for row in groups),
        "replay_rate": 0,
        "estimated_local_overcount_tokens": 0,
        "conflicts": conflicts,
    }
    safe_sources = [
        {
            "source_id": row["source_id"],
            "provider": row["provider"],
            "kind": row["kind"],
            "label": row["label"],
            "relative_name": row["relative_name"],
            "enabled": bool(row["enabled"]),
            "status": row["discovery_status"],
            "stale": bool(row["stale"]),
            "file_count": row["file_count"],
            "event_count": row["event_count"],
            "last_successful_scan": row["last_successful_scan"],
            "error": row["error"],
        }
        for row in source_rows
    ]
    if ctx is None or ctx.host == "local":
        remote_hosts: list[dict[str, object]] = []
    elif ctx.host == "all":
        remote_hosts = [record.to_public_dict() for record in ctx.all_remotes]
    else:
        remote_hosts = [record.to_public_dict() for record in ctx.attached_remotes]
    remote_issues = _scoped_remote_issues(ctx)
    host_scope = ctx.host if ctx else "local"
    remote_hosts, remote_issues, peer_status, forgotten_hosts = _merge_remote_peer_health(
        unibase.path,
        host_scope=host_scope,
        remote_hosts=remote_hosts,
        remote_issues=remote_issues,
        sync_dirs=sync_dirs,
        peers_file=peers_file,
        explicit_peers_file=explicit_peers_file,
        local_host_id=ctx.local_host_id if ctx else None,
    )
    visible_peers = (
        list(peer_status.get("peers", []))
        if host_scope == "all"
        else [
            entry for entry in peer_status.get("peers", [])
            if isinstance(entry, dict) and entry.get("host_id") == host_scope
        ]
        if host_scope != "local"
        else []
    )
    return {
        "host": host_scope,
        "summary": summary,
        "rows": [],
        "local_archives": local_archives,
        "archive_frozen_estimate_conflicts": archive_estimate_conflicts,
        "provider_breakdown": provider_breakdown,
        "sources": safe_sources,
        "remote_hosts": remote_hosts,
        "remote_peers": visible_peers,
        "remote_issues": remote_issues,
        "forgotten_hosts": forgotten_hosts,
        "peer_sync": {
            "configured": bool(peer_status.get("configured")),
            "state": peer_status.get("state", "idle"),
            "active_hosts": list(peer_status.get("active_hosts", [])),
            "configured_count": int(peer_status.get("configured_count", 0)),
            "enabled_count": int(peer_status.get("enabled_count", 0)),
        },
        "remote_diagnostics_available": False,
    }


def load_unibase_usage(
    unibase_path: Path,
    range_name: str = "all",
    start_day: str | None = None,
    end_day: str | None = None,
    ignore_auto_review: bool = False,
    chart_range: str | None = "30d",
    chart_start_day: str | None = None,
    chart_end_day: str | None = None,
    include_diagnostics: bool = False,
    provider: str = "all",
    timezone_name: str = "UTC",
    workdays_only: bool = False,
    *,
    pricing: dict | None = None,
    host: str = "all",
    sync_dirs: tuple[Path, ...] | list[Path] | None = None,
    local_host_id: str | None = None,
    local_display_name: str | None = None,
    federated_ctx: FederatedReadContext | None = None,
    peers_file: Path | None = None,
    explicit_peers_file: bool = False,
) -> dict:
    started_at = time.perf_counter()
    if pricing is None:
        pricing = load_pricing(unibase_path.with_name("pricing-cache.json"), offline=True)
    provider = normalize_provider(provider)
    unibase = Unibase(unibase_path, migrate=False)
    utc_today = _utc_today()
    seed = load_pricing_history_seed()
    monthly_cache = load_monthly_pricing(unibase_path, seed, utc_today)
    resolve_tariff = _event_tariff_lookup(pricing, seed, monthly_cache)
    timezone = resolve_timezone(timezone_name)
    today = dt.datetime.now(timezone).date()
    filters = resolve_range(range_name, start_day, end_day, bool(ignore_auto_review), today=today)
    chart_filters = resolve_chart_range(
        chart_range, chart_start_day, chart_end_day, bool(ignore_auto_review), today=today
    )
    usage_start_ts, usage_end_ts = _local_range_timestamps(filters, timezone)
    chart_start_ts, chart_end_ts = _local_range_timestamps(chart_filters, timezone)
    sql_started_at = time.perf_counter()
    envelope_start_ts = (
        None if usage_start_ts is None or chart_start_ts is None else min(usage_start_ts, chart_start_ts)
    )
    envelope_end_ts = None if usage_end_ts is None or chart_end_ts is None else max(usage_end_ts, chart_end_ts)
    inbox_scan_pending = is_inbox_scan_pending(unibase_path, sync_dirs=sync_dirs)
    ctx_cm = (
        nullcontext(federated_ctx)
        if federated_ctx is not None
        else open_federated_connection(
            unibase_path,
            host=host,
            sync_dirs=sync_dirs,
            local_host_id=local_host_id,
            local_display_name=local_display_name,
        )
    )
    with ctx_cm as ctx:
        conn = ctx.conn
        conn.execute("begin")
        settings = dict(conn.execute("select * from main.app_settings where id = 1").fetchone())
        disabled_models = tuple(row[0] for row in conn.execute("select model from main.disabled_models"))
        mode = _historical_pricing_setting(settings)
        history_status = _history_status(conn, unibase_path, mode, seed, monthly_cache, utc_today)
        query_options = {
            "cte_sql": ctx.cte_sql,
            "cte_params": ctx.cte_params,
            "sources": ctx.attached_sources or None,
            "disabled_models": disabled_models,
            "exclude_cliproxy_from_all": bool(settings.get("exclude_cliproxy_from_all", 0)),
        }
        actual_start_ts, actual_end_ts = _usage_time_bounds(
            conn, provider, envelope_start_ts, envelope_end_ts, bool(ignore_auto_review),
            **query_options,
        )
        segments = _utc_offset_segments(timezone, actual_start_ts, actual_end_ts)
        local_day_sql = _local_day_sql(segments)
        if local_day_sql == "mm_local_day(occurred_at)":
            _register_local_day(conn, timezone)
        same_chart_range = (usage_start_ts, usage_end_ts) == (chart_start_ts, chart_end_ts)
        covered_chart_range = (
            (envelope_start_ts, envelope_end_ts) == (usage_start_ts, usage_end_ts)
        )
        reuse_chart_groups = not same_chart_range and covered_chart_range and _chart_day_filter_matches_timestamps(
            segments, actual_end_ts, chart_filters, chart_start_ts, chart_end_ts,
        )
        raw_groups = _usage_group_rows(
            conn, provider, usage_start_ts, usage_end_ts, bool(ignore_auto_review), local_day_sql,
            historical_enabled=mode[0], merge_hosts=False, **query_options,
        )
        saved_estimate_hosts = {
            row["host"] for row in raw_groups if row["stored_estimated_cost"] is not None
        }
        diagnostic_proxy_groups = []
        if include_diagnostics and provider == "all" and query_options["exclude_cliproxy_from_all"]:
            _register_local_day(conn, timezone)
            diagnostic_proxy_groups = _usage_group_rows(
                conn, "cliproxy", usage_start_ts, usage_end_ts, bool(ignore_auto_review),
                "mm_local_day(occurred_at)", historical_enabled=mode[0], **query_options,
            )
        session_rows = _usage_session_rows(
            conn, provider, usage_start_ts, usage_end_ts, bool(ignore_auto_review), local_day_sql,
            **query_options,
        )
        raw_chart_rows = []
        if reuse_chart_groups:
            first_day, last_day = chart_filters["start_day"], chart_filters["end_day"]
            per_host_chart_rows = _merge_chart_group_rows(
                (
                    _chart_token_row(row) for row in raw_groups
                    if (first_day is None or row["day"] >= first_day)
                    and (last_day is None or row["day"] <= last_day)
                ),
                by_host=True,
            )
            raw_chart_rows = _merge_chart_group_rows(per_host_chart_rows)
        elif not same_chart_range:
            raw_chart_rows = _chart_group_rows(
                conn, provider, chart_start_ts, chart_end_ts, bool(ignore_auto_review), local_day_sql,
                **query_options,
            )
        activity_timestamps = _activity_timestamps(
            conn, provider, chart_start_ts, chart_end_ts, bool(ignore_auto_review),
            **query_options,
        )
        repriced_models = [] if covered_chart_range else _repriced_models(
            conn, provider, envelope_start_ts, envelope_end_ts, bool(ignore_auto_review),
            historical_enabled=mode[0], **query_options,
        )
        conn.commit()
        resolved_host = ctx.host
        includes_remote = bool(ctx.attached_remotes)
        public_hosts = ctx.public_hosts()
        remote_versions = [list(item) for item in ctx.version_fingerprint]
        host_coverage = ctx.remote_coverage
        scoped_remote_issues = _scoped_remote_issues(ctx)
        diagnostics_ctx = ctx
    merge_models = provider == "all" and bool(settings["merge_models_across_providers"])
    raw_groups = _merge_usage_group_rows(raw_groups)
    groups = [_price_usage_group(row, resolve_tariff, provider == "all" and not merge_models) for row in raw_groups]
    repricing_sources = {row["repricing_source"] for row in groups} - {None}
    local_saved = "local" in saved_estimate_hosts
    remote_saved = bool(saved_estimate_hosts - {"local"})
    historical_repricing = any(source.startswith("LiteLLM historical") for source in repricing_sources)
    bundled_repricing = "bundled fallback" in repricing_sources
    live_sources = sorted(
        source for source in repricing_sources
        if source not in {"free model rule", "bundled fallback"} and not source.startswith("LiteLLM historical")
    )
    pricing_note = pricing["source"]
    if not includes_remote:
        if mode[0]:
            pricing_note = f"Historical rates · {pricing_note}"
    else:
        pricing_labels = []
        if local_saved or historical_repricing:
            pricing_labels.append("Historical rates")
        if remote_saved:
            pricing_labels.append("Remote saved estimates")
        if live_sources:
            pricing_labels.extend(("Live catalog", ", ".join(live_sources)))
        if bundled_repricing:
            pricing_labels.append("Bundled fallback")
        elif not pricing_labels and "free model rule" in repricing_sources:
            pricing_labels.append("Free model rates")
        pricing_note = " · ".join(pricing_labels) or "No catalog estimates"
    print(
        f"[MeterMesh timing] usage SQL aggregates: {(time.perf_counter() - sql_started_at) * 1000:.0f} ms; "
        f"groups={len(groups)}; sessions={len(session_rows)}; provider={provider}; host={resolved_host}",
        flush=True,
    )

    total_sessions: set[tuple[str, str, str]] = set()
    daily_sessions: dict[str, set[tuple[str, str, str]]] = {}
    model_sessions: dict[str, set[tuple[str, str, str]]] = {}
    model_day_sessions: dict[tuple[str, str], set[tuple[str, str, str]]] = {}
    provider_sessions: dict[str, set[tuple[str, str]]] = {name: set() for name in SOURCE_PROVIDERS}
    for row in session_rows:
        row_host = str(row["host"])
        name = str(row["provider"])
        session = (row_host, name, str(row["stream_key"]))
        model_key = str(row["model"]) if merge_models else f'{name}:{row["model"]}'
        day = str(row["day"])
        total_sessions.add(session)
        daily_sessions.setdefault(day, set()).add(session)
        model_sessions.setdefault(model_key, set()).add(session)
        model_day_sessions.setdefault((model_key, day), set()).add(session)
        provider_sessions[name].add((row_host, str(row["stream_key"])))

    daily_map: dict[str, dict] = {}
    model_map: dict[str, dict] = {}
    provider_breakdown = {
        name: {
            "events": 0,
            "sessions": 0,
            "total_tokens": 0,
            "total_with_cached_tokens": 0,
            "cost": {"recorded": 0.0, "estimated": 0.0, "unavailable": 0},
        }
        for name in SOURCE_PROVIDERS
    }
    missing_models = set()
    for model, utc_day in repriced_models:
        if resolve_tariff(model, utc_day) is None:
            missing_models.add(model)
    cost_breakdown = {"recorded": 0.0, "estimated": 0.0, "unavailable": 0}
    for row in groups:
        day = str(row["day"])
        model_key = str(row["raw_model"]) if merge_models else str(row["model_key"])
        daily = daily_map.setdefault(day, {"day": day, **{key: 0 for key in AGGREGATE_KEYS}})
        model_row = model_map.setdefault(
            model_key,
            {
                "model": row["raw_model"] if merge_models else row["model"],
                "model_key": model_key,
                "provider": "all" if merge_models else row["provider"],
                "daily_map": {},
                "first_occurred_at": row["first_occurred_at"],
                "first_event_id": row["first_event_id"],
                **{key: 0 for key in AGGREGATE_KEYS},
            },
        )
        model_daily = model_row["daily_map"].setdefault(
            day, {"day": day, **{key: 0 for key in AGGREGATE_KEYS}}
        )
        for target in (daily, model_row, model_daily):
            for key in AGGREGATE_KEYS:
                target[key] += row[key]
        name = str(row["provider"])
        provider_row = provider_breakdown[name]
        provider_row["events"] += int(row["event_count"])
        provider_row["total_tokens"] += int(row["total_tokens"])
        provider_row["total_with_cached_tokens"] += int(row["total_with_cached_tokens"])
        provider_row["cost"]["recorded"] += float(row["recorded_cost"])
        provider_row["cost"]["estimated"] += float(row["estimated_cost"])
        provider_row["cost"]["unavailable"] += int(row["unavailable_cost_events"])
        cost_breakdown["recorded"] += float(row["recorded_cost"])
        cost_breakdown["estimated"] += float(row["estimated_cost"])
        cost_breakdown["unavailable"] += int(row["unavailable_cost_events"])
        if row["missing_model"]:
            missing_models.add(str(row["missing_model"]))

    daily_rows = sorted(daily_map.values(), key=lambda row: row["day"])
    for row in daily_rows:
        row["sessions"] = len(daily_sessions.get(str(row["day"]), set()))
    model_rows = list(model_map.values())
    for row in model_rows:
        model_key = str(row["model_key"])
        row["sessions"] = len(model_sessions.get(model_key, set()))
        model_days = sorted(row.pop("daily_map").values(), key=lambda item: item["day"], reverse=True)
        for item in model_days:
            item["sessions"] = len(model_day_sessions.get((model_key, str(item["day"])), set()))
        row["active_days"] = len(model_days)
        row["daily"] = model_days
    model_rows.sort(
        key=lambda row: (
            -int(row["total_with_cached_tokens"]),
            -int(row["total_tokens"]),
            -int(row["sessions"]),
            int(row["first_occurred_at"]),
            int(row["first_event_id"]),
        )
    )
    for row in model_rows:
        row.pop("first_occurred_at")
        row.pop("first_event_id")
    for name, row in provider_breakdown.items():
        row["sessions"] = len(provider_sessions[name])

    days = {row["day"] for row in daily_rows}
    peak = max(daily_rows, key=lambda row: row["total_tokens"], default=None)
    totals = {key: sum(row[key] for row in daily_rows) for key in AGGREGATE_KEYS}
    totals["sessions"] = len(total_sessions)
    totals["active_days"] = len(days)
    if same_chart_range:
        chart_rows = [
            {
                "day": row["day"],
                "model": row["model"],
                "total_tokens": row["total_tokens"],
                "total_with_cached_tokens": row["total_with_cached_tokens"],
            }
            for row in groups
        ]
    else:
        chart_rows = [
            {
                **row,
                "model": str(row["model"])
                if merge_models or provider != "all"
                else f'{PROVIDER_LABELS[str(row["provider"])]} · {row["model"]}',
            }
            for row in raw_chart_rows
        ]
    chart = _chart_days_from_aggregate_rows(chart_rows, chart_filters)
    favorite_model = model_rows[0]["model"] if model_rows else "-"
    if provider == "all" and favorite_model != "-":
        favorite_model = favorite_model.split(" · ", 1)[-1]
    result = {
        "provider": provider,
        "provider_label": PROVIDER_LABELS[provider],
        "host": resolved_host,
        "hosts": public_hosts,
        "host_coverage": host_coverage,
        "remote_versions": remote_versions,
        "remote_issues": scoped_remote_issues,
        "inbox_scan_pending": inbox_scan_pending,
        "data_source": "Unibase",
        "supports_diagnostics": True,
        "generation": settings["generation"],
        "range": filters["range"],
        "range_start": filters["start_day"],
        "range_end": filters["end_day"],
        "timezone": getattr(timezone, "key", "UTC"),
        "merge_models_across_providers": bool(settings["merge_models_across_providers"]),
        "ignore_auto_review": bool(ignore_auto_review),
        "generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "totals": totals,
        "cost": cost_breakdown,
        "provider_breakdown": provider_breakdown,
        "daily": daily_rows,
        "models": model_rows,
        "chart": chart,
        "activity": activity_from_timestamps(
            activity_timestamps,
            chart_filters,
            timezone,
            non_working_weekdays=load_non_working_weekdays(settings["non_working_weekdays"]),
            workdays_only=workdays_only,
            already_sorted=True,
        ),
        "pricing": {
            "source": pricing["source"], "url": pricing["url"], "loaded_at": pricing["loaded_at"],
            "error": pricing["error"], "missing_models": sorted(missing_models),
            "historical_pricing": history_status,
            "note": pricing_note,
            "local_saved_estimates": local_saved,
            "remote_saved_estimates": remote_saved,
            "historical_repricing": historical_repricing,
            "live_repricing": bool(live_sources),
            "bundled_repricing": bundled_repricing,
        },
        "favorite_model": favorite_model,
        "current_streak": current_streak(days, today=today),
        "longest_streak": longest_streak(days),
        "peak_day": peak["day"] if peak else "-",
        "peak_day_tokens": peak["total_tokens"] if peak else 0,
    }
    if include_diagnostics:
        result["diagnostics"] = _diagnostics_from_unibase(
            unibase,
            provider,
            groups + [_price_usage_group(row, resolve_tariff, False) for row in diagnostic_proxy_groups],
            ctx=diagnostics_ctx,
            sync_dirs=sync_dirs,
            peers_file=peers_file,
            explicit_peers_file=explicit_peers_file,
        )
    print(
        f"[MeterMesh timing] usage aggregation total: {(time.perf_counter() - started_at) * 1000:.0f} ms; "
        f"groups={len(groups)}; chart_groups={len(chart_rows)}",
        flush=True,
    )
    return result


def _local_range_timestamps(filters: dict, timezone: ZoneInfo) -> tuple[int | None, int | None]:
    start_day = parse_iso_day(str(filters["start_day"])) if filters.get("start_day") else None
    end_day = parse_iso_day(str(filters["end_day"])) if filters.get("end_day") else None
    start_ts = None
    end_ts = None
    if start_day:
        start_ts = int(dt.datetime.combine(start_day, dt.time.min, timezone).timestamp())
    if end_day:
        end_ts = int(dt.datetime.combine(end_day + dt.timedelta(days=1), dt.time.min, timezone).timestamp())
    return start_ts, end_ts


def _request_item(
    row: dict,
    timezone: ZoneInfo,
    all_scope: bool,
    pricing: dict,
    *,
    host_labels: dict[str, str] | None = None,
    historical_enabled: bool = True,
    resolve_tariff=None,
) -> dict:
    event, _ = event_from_active_row(
        row, timezone, all_scope, pricing, historical_enabled=historical_enabled, resolve_tariff=resolve_tariff,
    )
    row_host = str(row.get("host") or "local")
    host_label = (host_labels or {}).get(row_host, "Local" if row_host == "local" else row_host)
    return {
        "provider": event["provider"],
        "host": row_host,
        "host_label": host_label,
        "timestamp": event["timestamp"],
        "local_timestamp": parse_iso_timestamp(str(event["timestamp"])).astimezone(timezone).isoformat(),
        "model": event["model"],
        "input": event["input_tokens"],
        "output": event["output_tokens"],
        "reasoning": event["reasoning_output_tokens"],
        "cache_read": event["cache_read_input_tokens"],
        "cache_write": event["cache_creation_input_tokens"],
        "cached": event["cache_read_input_tokens"],
        "total": event["total_tokens"],
        "total_with_cache": event["total_with_cached_tokens"],
        "event_label": event["event_label"],
        "classification": event["classification"],
        "failed": bool(row["failed"]),
        "cost": event["cost_usd"] if event["cost_kind"] != "unavailable" else None,
        "cost_kind": event["cost_kind"],
        "cost_title": event["cost_title"],
        "cost_label": {
            "recorded": event["cost_title"],
            "estimated": "Estimated",
            "unavailable": "Unavailable",
        }[event["cost_kind"]],
        "_internal_id": int(row["canonical_event_id"]),
        "_occurred_at": int(row["occurred_at"]),
    }


@lru_cache(maxsize=1024)
def _request_day_boundary(day: dt.date, timezone: ZoneInfo, *, end: bool = False) -> int:
    midnight = dt.datetime.combine(day, dt.time.min, timezone)
    first = int(midnight.timestamp())
    second = int(midnight.replace(fold=1).timestamp())
    if first > second:
        # A gap skips midnight. The first real instant may be partway into the gap.
        return _utc_offset_segments(timezone, second, first + 1)[1][0]
    if end and first < second and dt.datetime.fromtimestamp(second - 1, timezone).date() < day:
        # Some fallbacks reenter the previous date after reaching midnight once.
        return second
    return first


def _bucket_start(timestamp: str, group: str, timezone: ZoneInfo) -> dt.datetime:
    local = parse_iso_timestamp(timestamp).astimezone(timezone)
    if group == "24h":
        return dt.datetime.fromtimestamp(_request_day_boundary(local.date(), timezone), timezone)
    minutes = {"1m": 1, "15m": 15, "30m": 30, "1h": 60, "6h": 360, "12h": 720}[group]
    minute_of_day = local.hour * 60 + local.minute
    floored = minute_of_day - minute_of_day % minutes
    return local.replace(hour=floored // 60, minute=floored % 60, second=0, microsecond=0)


def _bucket_end(bucket_start: str, group: str, timezone: ZoneInfo) -> dt.datetime:
    start = parse_iso_timestamp(bucket_start).astimezone(timezone)
    if group == "24h":
        next_day = start.date() + dt.timedelta(days=1)
        return dt.datetime.fromtimestamp(_request_day_boundary(next_day, timezone, end=True), timezone)
    start_key = start.isoformat()
    start_utc = start.astimezone(dt.timezone.utc)
    for minute in range(1, 26 * 60 + 1):
        candidate_utc = start_utc + dt.timedelta(minutes=minute)
        if _bucket_start(candidate_utc.isoformat(), group, timezone).isoformat() != start_key:
            return candidate_utc.astimezone(timezone)
    raise RuntimeError("Could not resolve request bucket end")


def _public_request_item(item: dict) -> dict:
    return {key: value for key, value in item.items() if not key.startswith("_")}


def _requests_snapshot_digest(rows) -> str:
    digest = hashlib.sha256()
    for row in rows:
        digest.update(json.dumps(dict(row), sort_keys=True, separators=(",", ":")).encode())
    return digest.hexdigest()[:20]


_REQUESTS_DIGEST_RE = re.compile(r"^[0-9a-f]{20}$")


class SnapshotConflict(RuntimeError):
    pass


def load_requests(
    unibase_path: Path,
    *,
    provider: str = "all",
    range_name: str = "all",
    start_day: str | None = None,
    end_day: str | None = None,
    timezone_name: str = "UTC",
    ignore_auto_review: bool = False,
    group: str = "none",
    page: int = 1,
    page_size: int = 25,
    snapshot: str | None = None,
    bucket_start: str | None = None,
    child_page: int = 1,
    host: str = "all",
    sync_dirs: tuple[Path, ...] | list[Path] | None = None,
    local_host_id: str | None = None,
    local_display_name: str | None = None,
) -> dict:
    started_at = time.perf_counter()
    provider = normalize_provider(provider)
    if group not in REQUEST_GROUPS:
        raise ValueError("Invalid request grouping")
    if page < 1:
        raise ValueError("Page must be at least 1")
    if page_size not in REQUEST_PAGE_SIZES:
        raise ValueError("Invalid page size")
    if child_page < 1:
        raise ValueError("Child page must be at least 1")
    if bucket_start and group == "none":
        raise ValueError("Bucket pagination requires grouping")
    timezone = resolve_timezone(timezone_name)
    with open_federated_connection(
        unibase_path,
        host=host,
        sync_dirs=sync_dirs,
        local_host_id=local_host_id,
        local_display_name=local_display_name,
    ) as ctx:
        conn = ctx.conn
        conn.execute("begin")
        settings = dict(conn.execute("select * from main.app_settings where id = 1").fetchone())
        historical_enabled, _ = _historical_pricing_setting(settings)
        exclude_cliproxy = provider == "all" and bool(settings.get("exclude_cliproxy_from_all", 0))
        filters = resolve_range(
            range_name,
            start_day,
            end_day,
            bool(ignore_auto_review),
            today=dt.datetime.now(timezone).date(),
        )
        first_day = parse_iso_day(filters["start_day"]) if filters["start_day"] else None
        last_day = parse_iso_day(filters["end_day"]) if filters["end_day"] else None
        next_day = last_day + dt.timedelta(days=1) if last_day else None
        start_ts = _request_day_boundary(first_day, timezone) if first_day else None
        end_ts = _request_day_boundary(next_day, timezone, end=True) if next_day else None
        snapshot_generation = int(settings["generation"])
        base_where, params = _usage_where(
            provider, start_ts, end_ts, bool(ignore_auto_review), exclude_cliproxy_from_all=exclude_cliproxy,
        )
        # At a fold that crosses midnight, adjacent dates have overlapping UTC envelopes.
        if first_day and start_ts != _request_day_boundary(first_day, timezone, end=True):
            _register_local_day(conn, timezone)
            base_where += " and mm_local_day(occurred_at) >= ?"
            params.append(first_day.isoformat())
        if next_day and end_ts != _request_day_boundary(next_day, timezone):
            _register_local_day(conn, timezone)
            base_where += " and mm_local_day(occurred_at) < ?"
            params.append(next_day.isoformat())

        included_hosts = (["local"] if ctx.includes_local else []) + [r.host_id for r in ctx.attached_remotes]
        host_labels = {
            "local": ctx.local_display_name,
            **{record.host_id: record.display_name for record in ctx.all_remotes},
        }
        resolved_host = ctx.host
        version_fingerprint = ctx.version_fingerprint
        normalized_filter_sig = [
            resolved_host,
            provider,
            start_ts,
            end_ts,
            bool(ignore_auto_review),
            getattr(timezone, "key", "UTC"),
            group,
        ]
        if exclude_cliproxy:
            normalized_filter_sig.append("exclude_cliproxy")

        if snapshot:
            min_sqlite_int64 = -(1 << 63)
            max_sqlite_int64 = (1 << 63) - 1

            def _parse_nonneg_int64(val: object, *, from_json: bool) -> int:
                if isinstance(val, bool):
                    raise ValueError("Invalid snapshot integer")
                if from_json:
                    if not isinstance(val, int):
                        raise ValueError("Invalid snapshot integer")
                    parsed = val
                else:
                    if not isinstance(val, str) or not val.isdigit():
                        raise ValueError("Invalid snapshot integer")
                    parsed = int(val)
                if parsed < 0 or parsed > max_sqlite_int64:
                    raise ValueError("Snapshot integer out of bounds")
                return parsed

            def _parse_signed_int64(val: object) -> int:
                if isinstance(val, bool) or not isinstance(val, int):
                    raise ValueError("Invalid snapshot integer")
                if val < min_sqlite_int64 or val > max_sqlite_int64:
                    raise ValueError("Snapshot integer out of bounds")
                return val

            if snapshot.startswith("v2:"):
                try:
                    parts = snapshot.split(":", 2)
                    if len(parts) != 3:
                        raise ValueError("Invalid snapshot format")
                    _, encoded_meta, expected_digest = parts
                    if not encoded_meta or not _REQUESTS_DIGEST_RE.fullmatch(expected_digest):
                        raise ValueError("Invalid snapshot digest")
                    padded = encoded_meta + "=" * (-len(encoded_meta) % 4)
                    meta = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
                    if not isinstance(meta, dict):
                        raise ValueError("Invalid snapshot metadata")
                    raw_host = meta["h"]
                    if not isinstance(raw_host, str) or not raw_host:
                        raise ValueError("Invalid snapshot host")
                    snap_host = raw_host
                    snapshot_generation = _parse_nonneg_int64(meta["g"], from_json=True)
                    raw_bounds = meta["b"]
                    raw_versions = meta["v"]
                    raw_filters = meta.get("f")
                    if (
                        not isinstance(raw_bounds, dict)
                        or not isinstance(raw_versions, list)
                        or not isinstance(raw_filters, list)
                        or len(raw_filters) not in (7, 8)
                    ):
                        raise ValueError("Invalid snapshot bounds")
                    if (
                        not isinstance(raw_filters[0], str) or not raw_filters[0]
                        or not isinstance(raw_filters[1], str) or not raw_filters[1]
                        or not isinstance(raw_filters[4], bool)
                        or not isinstance(raw_filters[5], str) or not raw_filters[5]
                        or not isinstance(raw_filters[6], str) or not raw_filters[6]
                    ):
                        raise ValueError("Invalid snapshot filter types")
                    if raw_filters[2] is not None:
                        _parse_signed_int64(raw_filters[2])
                    if raw_filters[3] is not None:
                        _parse_signed_int64(raw_filters[3])
                    host_bounds = {}
                    for k, v in raw_bounds.items():
                        if not isinstance(k, str) or not k:
                            raise ValueError("Invalid snapshot bound key")
                        host_bounds[k] = _parse_nonneg_int64(v, from_json=True)
                    parsed_versions: list[tuple[str, str]] = []
                    for pair in raw_versions:
                        if (
                            not isinstance(pair, list)
                            or len(pair) != 2
                            or not isinstance(pair[0], str)
                            or not isinstance(pair[1], str)
                        ):
                            raise ValueError("Invalid snapshot version entry")
                        parsed_versions.append((pair[0], pair[1]))
                    snap_versions = tuple(parsed_versions)
                except (ValueError, KeyError, TypeError, IndexError, json.JSONDecodeError) as exc:
                    raise ValueError("Invalid snapshot") from exc
                if (
                    snap_host != resolved_host
                    or snap_versions != version_fingerprint
                    or raw_filters != normalized_filter_sig
                    or set(host_bounds) != set(included_hosts)
                ):
                    raise SnapshotConflict("Requests snapshot changed; reload the first page")
            else:
                try:
                    parts = snapshot.split(":", 2)
                    if len(parts) != 3:
                        raise ValueError("Invalid snapshot format")
                    snapshot_generation_text, max_event_text, expected_digest = parts
                    if not _REQUESTS_DIGEST_RE.fullmatch(expected_digest):
                        raise ValueError("Invalid snapshot digest")
                    snapshot_generation = _parse_nonneg_int64(snapshot_generation_text, from_json=False)
                    local_max_event_id = _parse_nonneg_int64(max_event_text, from_json=False)
                except (ValueError, AttributeError, TypeError) as exc:
                    raise ValueError("Invalid snapshot") from exc
                if ctx.attached_remotes or not ctx.includes_local:
                    raise SnapshotConflict("Requests snapshot changed; reload the first page")
                host_bounds = {"local": local_max_event_id}
        else:
            host_bounds = {host_key: 0 for host_key in included_hosts}
            for row in conn.execute(
                ctx.cte_sql + "select host, coalesce(max(canonical_event_id), 0) max_id from unified_active_events"
                + base_where + " group by host",
                [*ctx.cte_params, *params],
            ).fetchall():
                host_bounds[str(row["host"])] = int(row["max_id"])

        bound_terms = []
        bound_params: list[object] = []
        for host_key in sorted(host_bounds):
            bound_terms.append("(host = ? and canonical_event_id <= ?)")
            bound_params.extend([host_key, host_bounds[host_key]])
        snapshot_params = [*params, *bound_params]
        snapshot_where = base_where + (" and (" + " or ".join(bound_terms) + ")" if bound_terms else " and 1 = 0")

        # Hash every bounded row in stable (host, canonical_event_id) order across
        # all displayed and pricing fields so row swaps, model renames, timestamp
        # edits, or 1h cache-write updates always invalidate the pagination token,
        # while local appends beyond local's upper bound stay completely stable.
        digest_sql = ctx.cte_sql + """
            select host,
                   canonical_event_id,
                   event_variant_id,
                   provider,
                   occurred_at,
                   timestamp_utc,
                   model,
                   native_provider_id,
                   semantics,
                   classification,
                   input_tokens,
                   cache_read_tokens,
                   cache_write_tokens,
                   cache_write_1h_tokens,
                   output_tokens,
                   reasoning_tokens,
                   cost_usd,
                   cost_kind,
                   failed
            from unified_active_events
        """ + snapshot_where + " order by host, canonical_event_id"
        digest_started_at = time.perf_counter()
        snapshot_digest = _requests_snapshot_digest(
            conn.execute(digest_sql, [*ctx.cte_params, *snapshot_params])
        )
        print(
            f"[MeterMesh timing] requests snapshot digest: "
            f"{(time.perf_counter() - digest_started_at) * 1000:.0f} ms",
            flush=True,
        )
        if snapshot and snapshot_digest != expected_digest:
            raise SnapshotConflict("Requests snapshot changed; reload the first page")
        if group == "none":
            total_rows = int(conn.execute(
                ctx.cte_sql + "select count(*) from unified_active_events" + snapshot_where,
                [*ctx.cte_params, *snapshot_params],
            ).fetchone()[0])
            total_pages = max((total_rows + page_size - 1) // page_size, 1)
            page_rows = [dict(row) for row in conn.execute(
                ctx.cte_sql + "select * from unified_active_events" + snapshot_where
                + " order by occurred_at desc, host asc, canonical_event_id desc limit ? offset ?",
                [*ctx.cte_params, *snapshot_params, page_size, (page - 1) * page_size],
            )]
        else:
            seen_keys: set[str] = set()
            branch_data: dict[str, dict[str, int]] = {}
            top_offset = (page - 1) * page_size
            child_offset = (child_page - 1) * page_size
            child_keys: list[tuple[str, int]] = []
            event_rows = conn.execute(
                ctx.cte_sql + """
                select host, timestamp_utc, canonical_event_id, input_tokens, output_tokens,
                       reasoning_tokens, cache_read_tokens, cache_write_tokens
                from unified_active_events
                """ + snapshot_where + " order by occurred_at desc, host asc, canonical_event_id desc",
                [*ctx.cte_params, *snapshot_params],
            )
            for row in event_rows:
                key = _bucket_start(row["timestamp_utc"], group, timezone).isoformat()
                if key not in seen_keys:
                    position = len(seen_keys)
                    seen_keys.add(key)
                    selected = key == bucket_start if bucket_start else top_offset <= position < top_offset + page_size
                    if selected:
                        branch_data[key] = {
                            "count": 0, "input": 0, "output": 0, "reasoning": 0,
                            "cache_read": 0, "cache_write": 0,
                        }
                branch = branch_data.get(key)
                if branch is not None:
                    child_index = branch["count"]
                    branch["count"] += 1
                    branch["input"] += row["input_tokens"]
                    branch["output"] += row["output_tokens"]
                    branch["reasoning"] += row["reasoning_tokens"]
                    branch["cache_read"] += row["cache_read_tokens"]
                    branch["cache_write"] += row["cache_write_tokens"]
                    if bucket_start and child_offset <= child_index < child_offset + page_size:
                        child_keys.append((str(row["host"]), int(row["canonical_event_id"])))
            total_rows = len(seen_keys)
            total_pages = max((total_rows + page_size - 1) // page_size, 1)
            children_rows = []
            if child_keys:
                # Fetch only the selected (host, canonical_event_id) pairs so
                # matching numeric IDs across attached hosts never collide.
                pair_terms = " or ".join("(host = ? and canonical_event_id = ?)" for _ in child_keys)
                pair_params: list[object] = []
                for child_host, child_id in child_keys:
                    pair_params.extend([child_host, child_id])
                children_rows = [dict(row) for row in conn.execute(
                    f"{ctx.cte_sql}select * from unified_active_events where {pair_terms}"
                    " order by occurred_at desc, host asc, canonical_event_id desc",
                    [*ctx.cte_params, *pair_params],
                )]
        conn.commit()

    meta_json = json.dumps(
        {
            "h": resolved_host,
            "g": snapshot_generation,
            "b": {k: host_bounds[k] for k in sorted(host_bounds)},
            "v": [list(item) for item in version_fingerprint],
            "f": normalized_filter_sig,
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    encoded_meta = base64.urlsafe_b64encode(meta_json).decode("ascii").rstrip("=")
    snapshot_value = f"v2:{encoded_meta}:{snapshot_digest}"

    if group == "none" or bucket_start:
        pricing = load_pricing(unibase_path.with_name("pricing-cache.json"), offline=True)
        seed = load_pricing_history_seed() if historical_enabled else None
        monthly_cache = load_monthly_pricing(unibase_path, seed)
        resolve_tariff = _event_tariff_lookup(pricing, seed, monthly_cache)

    def public_item(row: dict) -> dict:
        return _public_request_item(_request_item(
            row, timezone, provider == "all", pricing, host_labels=host_labels,
            historical_enabled=historical_enabled, resolve_tariff=resolve_tariff,
        ))

    if group == "none":
        page_items = [public_item(row) for row in page_rows]
    else:
        page_items = []
        for key, branch in branch_data.items():
            children = [public_item(row) for row in children_rows]
            child_total_pages = max((branch["count"] + page_size - 1) // page_size, 1)
            page_items.append({
                "bucket_start": key,
                "bucket_end": _bucket_end(key, group, timezone).isoformat(),
                "count": branch["count"],
                "input": branch["input"],
                "output": branch["output"],
                "reasoning": branch["reasoning"],
                "cache_read": branch["cache_read"],
                "cache_write": branch["cache_write"],
                "total": branch["input"] + branch["output"],
                "total_with_cache": (
                    branch["input"] + branch["output"]
                    + branch["cache_read"] + branch["cache_write"]
                ),
                "children": children,
                "child_page": child_page if bucket_start else 0,
                "child_page_size": page_size,
                "child_total_pages": child_total_pages,
                "child_has_previous": bool(bucket_start and child_page > 1),
                "child_has_next": bool(bucket_start and child_page < child_total_pages),
            })
    result = {
        "provider": provider,
        "host": resolved_host,
        "host_coverage": ctx.remote_coverage,
        "group": group,
        "timezone": getattr(timezone, "key", "UTC"),
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "total_top_level_rows": total_rows,
        "has_previous": page > 1 and page <= total_pages,
        "has_next": page < total_pages,
        "snapshot": snapshot_value,
        "items": page_items,
    }
    print(
        f"[MeterMesh timing] requests load total: {(time.perf_counter() - started_at) * 1000:.0f} ms; "
        f"group={group}; host={resolved_host}; page_items={len(page_items)}",
        flush=True,
    )
    return result


def display_path(path: Path) -> str:
    try:
        return "~/" + path.expanduser().relative_to(Path.home()).as_posix()
    except ValueError:
        return path.name


def unibase_freshness(database: Unibase, provider: str = "all") -> str | None:
    with database.connect(readonly=True) as conn:
        clauses = ["enabled = 1", "kind != 'local_archive'", "discovery_status != 'not_installed'"]
        params: list[object] = []
        if provider != "all":
            clauses.append("provider = ?")
            params.append(provider)
        row = conn.execute(
            """
            select count(*) enabled_count,
                   sum(last_successful_scan is not null and stale = 0 and discovery_status = 'ready') ready_count,
                   coalesce(
                       min(case when kind = 'live' then last_successful_scan end),
                       min(last_successful_scan)
                   ) fresh_at
            from sources where """ + " and ".join(clauses),
            params,
        ).fetchone()
        if not row["enabled_count"] or row["ready_count"] != row["enabled_count"]:
            return None
        return row["fresh_at"]


def source_parser_outdated(database: Unibase, source: dict) -> bool:
    expected = {
        "codex": CODEX_PARSER_VERSION,
        "claude": CLAUDE_PARSER_VERSION,
        "opencode": OPENCODE_PARSER_VERSION,
        "antigravity": ANTIGRAVITY_PARSER_VERSION,
        "zcode": ZCODE_PARSER_VERSION,
        "cliproxy": CLIPROXY_PARSER_VERSION,
    }[source["provider"]]
    with database.connect(readonly=True) as conn:
        return conn.execute(
            "select 1 from source_files where source_id = ? and parser_version != ? limit 1",
            (source["source_id"], expected),
        ).fetchone() is not None


def settings_payload(
    unibase_path: Path,
    *,
    sync_dirs: tuple[Path, ...] | list[Path] | None = None,
    local_host_id: str | None = None,
    peers_file: Path | None = None,
    explicit_peers_file: bool = False,
) -> dict:
    database = Unibase(unibase_path, migrate=False)
    today = _utc_today()
    seed = load_pricing_history_seed()
    monthly_cache = load_monthly_pricing(database.path, seed, today)
    groups = {provider: [] for provider in SOURCE_PROVIDERS}
    model_groups = {group: [] for group in ("gpt", "claude", "gemini", "others")}
    with open_federated_connection(
        unibase_path,
        host="all",
        sync_dirs=sync_dirs,
        local_host_id=local_host_id,
    ) as ctx:
        conn = ctx.conn
        conn.execute("begin")
        settings = dict(conn.execute("select * from main.app_settings where id = 1").fetchone())
        history_status = _history_status(
            conn, database.path, _historical_pricing_setting(settings), seed, monthly_cache, today,
        )
        rows = conn.execute(
            """
            select s.*, coalesce(sum(sf.size), 0) size_bytes
            from main.sources s
            left join main.source_files sf on sf.source_id = s.source_id
            where s.kind != 'local_archive'
            group by s.source_id
            order by s.provider, s.priority desc, coalesce(s.snapshot_date, '') desc, s.source_id
            """
        ).fetchall()
        # Union known local models, active remote snapshot models, and retained
        # disabled_models so saving unrelated settings while a remote host is
        # absent never silently re-enables a previously disabled remote model.
        model_rows = conn.execute(
            ctx.cte_sql
            + """
            select all_models.model, disabled.model is null enabled
            from (
                select model from main.known_models
                union
                select model from main.disabled_models
                union
                select distinct model from unified_active_events
                where host != 'local'
            ) all_models
            left join main.disabled_models disabled on disabled.model = all_models.model
            where trim(all_models.model) != ''
              and lower(trim(all_models.model)) != '(unknown)'
            order by lower(all_models.model), all_models.model
            """,
            ctx.cte_params,
        ).fetchall()
        counts = {
            "active_events": int(conn.execute("select count(*) from main.active_events").fetchone()[0]),
            "retained_variants": int(conn.execute("select count(*) from main.event_variants").fetchone()[0]),
            "sources": len(rows),
        }
        remote_hosts = [record.to_public_dict() for record in ctx.all_remotes]
        conn.commit()
    remote_hosts, _, peer_status, forgotten_hosts = _merge_remote_peer_health(
        unibase_path,
        host_scope="all",
        remote_hosts=remote_hosts,
        remote_issues=[],
        sync_dirs=sync_dirs,
        peers_file=peers_file,
        explicit_peers_file=explicit_peers_file,
        local_host_id=local_host_id,
    )
    for row in rows:
        groups[row["provider"]].append({
            "source_id": row["source_id"],
            "label": row["label"],
            "relative_name": row["relative_name"],
            "path": display_path(Path(row["root_path"])) if row["kind"] == "live" else row["relative_name"],
            "kind": row["kind"],
            "original": row["kind"] == "live",
            "enabled": bool(row["enabled"]),
            "layout": "Original source" if row["kind"] == "live" else "Snapshot" if row["kind"] == "normalized_backup" else "Imported source",
            "snapshot_date": row["snapshot_date"],
            "status": row["discovery_status"],
            "stale": bool(row["stale"]),
            "file_count": row["file_count"],
            "event_count": row["event_count"],
            "size_bytes": int(row["size_bytes"]),
            "last_successful_scan": row["last_successful_scan"],
            "error": row["error"],
        })
    for row in model_rows:
        model = str(row["model"])
        normalized = model.upper()
        group = next((family for family in ("gpt", "claude", "gemini") if family.upper() in normalized), "others")
        model_groups[group].append({"model": model, "enabled": bool(row["enabled"])})
    return {
        "revision": settings["revision"],
        "merge_models_across_providers": bool(settings["merge_models_across_providers"]),
        "exclude_cliproxy_from_all": bool(settings.get("exclude_cliproxy_from_all", 0)),
        "historical_pricing": history_status,
        "non_working_weekdays": load_non_working_weekdays(settings["non_working_weekdays"]),
        "sources": groups,
        "local_archives": LocalArchives(database).summary(),
        "models": model_groups,
        "remote_hosts": remote_hosts,
        "forgotten_hosts": forgotten_hosts,
        "peer_sync": peer_status,
        "unibase": {
            "path": display_path(unibase_path),
            "generation": settings["generation"],
            "state": settings["state"],
            "counts": counts,
            "fresh_at": unibase_freshness(database),
            "current_operation": database.active_operation(),
        },
    }


@dataclass
class SourceRefreshProgress:
    """In-memory status for one scheduled refresh, independent of the import transaction."""

    started: float = field(default_factory=time.monotonic)
    phase: str = "preparing"
    provider: str | None = None
    checked: int | None = None
    total: int | None = None

    def set_phase(self, phase: str, provider: str | None = None) -> None:
        with SOURCE_REFRESH_STATE_LOCK:
            self.phase = phase
            self.provider = provider if provider in SOURCE_PROVIDERS else None
            self.checked = self.total = None

    def check_files(self, checked: int, total: int) -> None:
        with SOURCE_REFRESH_STATE_LOCK:
            self.phase = "checking" if checked < total else "finalizing"
            self.checked, self.total = checked, total

    def snapshot(self) -> dict:
        # Called under SOURCE_REFRESH_STATE_LOCK. Never include paths or source labels.
        return {
            "phase": self.phase,
            "provider": self.provider,
            "files_checked": self.checked,
            "files_total": self.total,
            "elapsed_seconds": int(time.monotonic() - self.started),
        }


def import_registered_source(
    database: Unibase,
    source: dict,
    opencode_live_db: Path | None = None,
    codex_state_db: Path | None = None,
    require_codex_state_inventory: bool = False,
    force_full_scan: bool = False,
    non_destructive: bool = False,
    *,
    progress: SourceRefreshProgress | None = None,
    host_id: str | None = None,
    zcode_live_db: Path | None = None,
    cliproxy_live_db: Path | None = None,
) -> None:
    with OPERATION_LOCKS.acquire("maintenance"):
        if database.settings()["state"] == "reset_empty":
            return
        try:
            with database.source_transaction():
                if source["kind"] == "local_archive":
                    sync_archives(database, host_id=host_id, force=True)
                    return
                if progress:
                    phase = "scanning" if source["provider"] in {"codex", "claude", "antigravity"} else "reading_database"
                    progress.set_phase(phase, source["provider"])
                if source["provider"] == "codex":
                    state_path = codex_state_db if source["kind"] == "live" else None
                    import_codex_source(
                        database,
                        source,
                        state_path=state_path,
                        require_state_inventory=require_codex_state_inventory and source["kind"] == "live",
                        on_progress=progress.check_files if progress else None,
                        force_full_scan=force_full_scan,
                        non_destructive=non_destructive,
                    )
                elif source["provider"] == "claude":
                    import_claude_source(
                        database,
                        source,
                        on_progress=progress.check_files if progress else None,
                        force_full_scan=force_full_scan,
                        non_destructive=non_destructive,
                    )
                elif source["provider"] == "antigravity":
                    import_antigravity_source(
                        database,
                        source,
                        on_progress=progress.check_files if progress else None,
                        force_full_scan=force_full_scan,
                        non_destructive=non_destructive,
                    )
                elif source["provider"] == "zcode":
                    import_zcode_source(
                        database,
                        source,
                        db_override=zcode_live_db if source["kind"] == "live" else None,
                        force_full_scan=force_full_scan,
                        non_destructive=non_destructive,
                    )
                elif source["provider"] == "cliproxy":
                    import_cliproxy_source(
                        database,
                        source,
                        db_override=cliproxy_live_db if source["kind"] == "live" else None,
                        force_full_scan=force_full_scan,
                        non_destructive=non_destructive,
                    )
                else:
                    override = opencode_live_db if source["kind"] == "live" else None
                    import_opencode_source(
                        database,
                        source,
                        db_override=override,
                        force_full_scan=force_full_scan,
                        non_destructive=non_destructive,
                    )
                if progress:
                    progress.set_phase("finalizing", source["provider"])
                _freeze_unpriced_history(database)
        except Exception as exc:
            database.mark_source_error(str(source["source_id"]), exc)
            raise


def source_markers_exist(
    source: dict,
    *,
    opencode_live_db: Path | None = None,
    codex_state_db: Path | None = None,
    zcode_live_db: Path | None = None,
    cliproxy_live_db: Path | None = None,
) -> bool:
    root = Path(source["root_path"])
    provider = source["provider"]
    if provider == "codex":
        return (codex_state_db or root / "state_5.sqlite").is_file() or any(
            (root / directory).is_dir() for directory in ("sessions", "archived_sessions")
        )
    if provider == "claude":
        return claude_source_projects(source).is_dir()
    if provider == "antigravity":
        return any(path.is_dir() for path in (root / "brain", root / "conversations", *default_antigravity_extra_roots(root)))
    if provider == "zcode":
        return (zcode_live_db or root / "db.sqlite").is_file()
    if provider == "cliproxy":
        return (cliproxy_live_db or root / "app.db").is_file()
    return (opencode_live_db or root / "opencode.db").is_file()


def available_providers(
    database: Unibase,
    *,
    opencode_live_db: Path | None = None,
    codex_state_db: Path | None = None,
    zcode_live_db: Path | None = None,
    cliproxy_live_db: Path | None = None,
    host: str = "all",
    attached_remotes: tuple | list = (),
    include_local: bool | None = None,
) -> list[str]:
    available = set()
    if include_local is None:
        include_local = host in {"all", "local"}
    for record in attached_remotes:
        for provider in getattr(record, "providers", ()):
            if provider in SOURCE_PROVIDERS:
                available.add(provider)
    if not include_local:
        return [provider for provider in SOURCE_PROVIDERS if provider in available]
    with database.connect(readonly=True) as conn:
        conn.execute("begin")
        sources = conn.execute("""
            select sources.*, exists(
                select 1 from source_files where source_files.source_id = sources.source_id
            ) as has_source_files
            from sources where enabled
        """).fetchall()
        for source in sources:
            status = source["discovery_status"]
            if source["kind"] == "live":
                connected = (
                    source["file_count"] or source["event_count"] or source["has_source_files"]
                    or status == "error" or source["stale"]
                    or source_markers_exist(
                        dict(source), opencode_live_db=opencode_live_db, codex_state_db=codex_state_db,
                        zcode_live_db=zcode_live_db,
                        cliproxy_live_db=cliproxy_live_db,
                    )
                )
            else:
                connected = status not in {"not_installed", "incomplete", "ambiguous"}
            if connected:
                available.add(source["provider"])
        return [
            provider for provider in SOURCE_PROVIDERS
            if provider in available or conn.execute(
                "select 1 from active_events where provider = ? limit 1", (provider,),
            ).fetchone()
        ]


def enabled_sources_for_import(
    database: Unibase,
    opencode_live_db: Path | None = None,
    codex_state_db: Path | None = None,
    *,
    zcode_live_db: Path | None = None,
    cliproxy_live_db: Path | None = None,
) -> list[dict]:
    sources = []
    for source in database.sources():
        if not source["enabled"]:
            continue
        if source["kind"] == "live":
            # An absent installation is optional; a disappearing indexed source
            # is an error. Check before a staging reset erases file checkpoints.
            if (
                not source_markers_exist(
                    source, opencode_live_db=opencode_live_db, codex_state_db=codex_state_db,
                    zcode_live_db=zcode_live_db,
                    cliproxy_live_db=cliproxy_live_db,
                )
                and not source["file_count"]
                and not source["event_count"]
                and not (source["provider"] == "codex" and source["last_successful_scan"])
                and not database.source_file_keys(source["source_id"])
            ):
                with database.connect() as conn:
                    conn.execute(
                        "update sources set discovery_status = 'not_installed', stale = 0, error = null where source_id = ?",
                        (source["source_id"],),
                    )
                continue
        sources.append(source)
    return sources


def refresh_enabled_sources(
    unibase_path: Path,
    opencode_live_db: Path | None = None,
    *,
    codex_root: Path | None = None,
    codex_state_db: Path | None = None,
    claude_root: Path | None = None,
    claude_projects_path: Path | None = None,
    antigravity_root: Path | None = None,
    zcode_live_db: Path | None = None,
    cliproxy_live_db: Path | None = None,
    force_full_scan: bool = False,
    export_dir: Path | None = None,
    sync_dirs: tuple[Path, ...] | list[Path] | None = None,
    host_id: str | None = None,
    host_name: str | None = None,
    nonblocking_lock: bool = False,
    excluded_inbox_host_ids_fn=None,
    progress: SourceRefreshProgress | None = None,
) -> None:
    if sync_dirs is not None:
        with suppress(Exception):
            schedule_inbox_sync(
                unibase_path,
                sync_dirs=sync_dirs,
                local_host_id=host_id,
                excluded_host_ids_fn=excluded_inbox_host_ids_fn,
            )
    started_at = time.perf_counter()
    zcode_live_db = zcode_live_db or resolve_zcode_db()
    cliproxy_live_db = cliproxy_live_db or resolve_cliproxy_db()
    database = Unibase(unibase_path)
    errors = []
    try:
        with _advisory_unibase_write_lock(unibase_path, blocking=not nonblocking_lock):
            with OPERATION_LOCKS.acquire("maintenance"):
                if database.settings()["state"] == "reset_empty":
                    raise OperationConflict("Unibase is empty; use Reset to rebuild it")
                if database.active_operation():
                    raise OperationConflict("A Unibase operation is already running")
                sync_archives(database, host_id=host_id, force=force_full_scan)
                if progress:
                    progress.set_phase("discovering")
                discovery_started_at = time.perf_counter()
                register_default_sources(
                    database,
                    codex_root=codex_root,
                    claude_root=claude_root,
                    claude_projects_path=claude_projects_path,
                    opencode_root=opencode_live_db.parent if opencode_live_db else None,
                    antigravity_root=antigravity_root,
                    zcode_root=zcode_live_db.parent,
                    cliproxy_root=cliproxy_live_db.parent,
                )
                sources = enabled_sources_for_import(
                    database, opencode_live_db, codex_state_db,
                    zcode_live_db=zcode_live_db, cliproxy_live_db=cliproxy_live_db,
                )
                print(
                    f"[MeterMesh timing] source discovery: {(time.perf_counter() - discovery_started_at) * 1000:.0f} ms; "
                    f"registered={len(sources)}",
                    flush=True,
                )
                for source in sources:
                    if (not source["enabled"] or source["kind"] == "local_archive"
                            or source["discovery_status"] in {"incomplete", "ambiguous", "unavailable"}):
                        continue
                    if (
                        not force_full_scan
                        and not source["stale"]
                        and source["kind"] != "live"
                        and source["discovery_status"] == "ready"
                        and source["last_successful_scan"]
                        and not source_parser_outdated(database, source)
                    ):
                        continue
                    # Live Codex can stay stale because old rollout paths are missing.
                    # Its per-file size/mtime/parser checkpoints remain valid in that
                    # state; only an explicit full scan should bypass them.
                    incremental_codex = source["provider"] == "codex" and source["kind"] == "live"
                    source_force_full_scan = force_full_scan or (bool(source["stale"]) and not incremental_codex)
                    source_started_at = time.perf_counter()
                    source_name = f'{source["provider"]}/{source["relative_name"]}'
                    try:
                        import_registered_source(
                            database,
                            source,
                            opencode_live_db,
                            codex_state_db,
                            force_full_scan=source_force_full_scan,
                            progress=progress,
                            zcode_live_db=zcode_live_db,
                            cliproxy_live_db=cliproxy_live_db,
                        )
                    except Exception as exc:  # noqa: BLE001
                        print(
                            f"[MeterMesh timing] source import {source_name}: "
                            f"{(time.perf_counter() - source_started_at) * 1000:.0f} ms; "
                            f"error={exc.__class__.__name__}: {sanitize_error(exc)}",
                            flush=True,
                        )
                        errors.append(f'{source["provider"]}: {sanitize_error(exc)}')
                        continue
                    print(
                        f"[MeterMesh timing] source import {source_name}: "
                        f"{(time.perf_counter() - source_started_at) * 1000:.0f} ms; status=ok",
                        flush=True,
                    )
    finally:
        if progress:
            progress.set_phase("finalizing")
        _clear_usage_response_cache()
    print(
        f"[MeterMesh timing] source refresh total: {(time.perf_counter() - started_at) * 1000:.0f} ms",
        flush=True,
    )
    if errors:
        raise RuntimeError("; ".join(errors))
    if export_dir is not None:
        try:
            if Unibase(unibase_path, migrate=False).settings()["state"] != "reset_empty":
                auto_export_local_snapshot(
                    unibase_path,
                    export_dir,
                    host_id=host_id,
                    display_name=host_name,
                )
        except Exception as exc:  # noqa: BLE001
            print(
                f"[MeterMesh timing] auto-export failed: {exc.__class__.__name__}: {sanitize_error(exc)}",
                flush=True,
            )


def source_refresh_running() -> bool:
    with SOURCE_REFRESH_STATE_LOCK:
        return SOURCE_REFRESH_RUNNING


def source_refresh_status() -> dict[str, object]:
    with SOURCE_REFRESH_STATE_LOCK:
        return {
            "state": "running" if SOURCE_REFRESH_RUNNING else "idle",
            "reason": SOURCE_REFRESH_REASON,
            "progress": SOURCE_REFRESH_PROGRESS.snapshot() if SOURCE_REFRESH_PROGRESS else None,
            "started_at": SOURCE_REFRESH_STARTED_AT,
            "completed_at": SOURCE_REFRESH_COMPLETED_AT,
            "error": SOURCE_REFRESH_ERROR,
        }


def wait_for_source_refresh() -> None:
    while source_refresh_running():
        time.sleep(0.1)


def source_refresh_cooldown_remaining(now: float | None = None) -> float:
    with SOURCE_REFRESH_STATE_LOCK:
        completed_at = SOURCE_REFRESH_COMPLETED_MONOTONIC
    if not completed_at:
        return 0.0
    current = time.monotonic() if now is None else now
    return max(SOURCE_REFRESH_SCHEDULER_COOLDOWN_SECONDS - (current - completed_at), 0.0)


def wait_for_source_refresh_window() -> None:
    while True:
        if source_refresh_running():
            wait_for_source_refresh()
            continue
        cooldown = source_refresh_cooldown_remaining()
        if cooldown:
            time.sleep(cooldown)
            continue
        return


def schedule_enabled_sources_refresh(
    unibase_path: Path,
    opencode_live_db: Path | None = None,
    *,
    codex_root: Path | None = None,
    codex_state_db: Path | None = None,
    claude_root: Path | None = None,
    claude_projects_path: Path | None = None,
    antigravity_root: Path | None = None,
    zcode_live_db: Path | None = None,
    cliproxy_live_db: Path | None = None,
    reason: str,
    force_full_scan: bool = False,
    respect_cooldown: bool = False,
    export_dir: Path | None = None,
    sync_dirs: tuple[Path, ...] | list[Path] | None = None,
    host_id: str | None = None,
    host_name: str | None = None,
    excluded_inbox_host_ids_fn=None,
) -> bool:
    global SOURCE_REFRESH_ERROR, SOURCE_REFRESH_REASON
    global SOURCE_REFRESH_RUNNING, SOURCE_REFRESH_STARTED_AT, SOURCE_REFRESH_PROGRESS

    if sync_dirs is not None or reason == "startup":
        with suppress(Exception):
            schedule_inbox_sync(
                unibase_path,
                sync_dirs=sync_dirs,
                local_host_id=host_id,
                excluded_host_ids_fn=excluded_inbox_host_ids_fn,
            )

    if Unibase(unibase_path, migrate=False).settings()["state"] == "reset_empty":
        print(f"[MeterMesh timing] source refresh not scheduled: Unibase is empty; reason={reason}", flush=True)
        return False
    with SOURCE_REFRESH_STATE_LOCK:
        if SOURCE_REFRESH_RUNNING:
            print(f"[MeterMesh timing] source refresh not scheduled: already running; reason={reason}", flush=True)
            return False
        if respect_cooldown and SOURCE_REFRESH_COMPLETED_MONOTONIC:
            elapsed = time.monotonic() - SOURCE_REFRESH_COMPLETED_MONOTONIC
            if elapsed < SOURCE_REFRESH_SCHEDULER_COOLDOWN_SECONDS:
                print(f"[MeterMesh timing] source refresh not scheduled: cooldown; reason={reason}", flush=True)
                return False
        SOURCE_REFRESH_RUNNING = True
        SOURCE_REFRESH_PROGRESS = progress = SourceRefreshProgress()
        SOURCE_REFRESH_STARTED_AT = dt.datetime.now(dt.timezone.utc).isoformat()
        SOURCE_REFRESH_REASON = reason
        SOURCE_REFRESH_ERROR = None

    def worker() -> None:
        global SOURCE_REFRESH_COMPLETED_AT, SOURCE_REFRESH_COMPLETED_MONOTONIC, SOURCE_REFRESH_ERROR
        global SOURCE_REFRESH_RUNNING, SOURCE_REFRESH_PROGRESS
        try:
            print(f"[MeterMesh timing] source refresh started; reason={reason}", flush=True)
            refresh_enabled_sources(
                unibase_path,
                opencode_live_db,
                progress=progress,
                codex_root=codex_root,
                codex_state_db=codex_state_db,
                claude_root=claude_root,
                claude_projects_path=claude_projects_path,
                antigravity_root=antigravity_root,
                zcode_live_db=zcode_live_db,
                cliproxy_live_db=cliproxy_live_db,
                force_full_scan=force_full_scan,
                export_dir=export_dir,
                host_id=host_id,
                host_name=host_name,
            )
        except Exception as exc:  # noqa: BLE001
            with SOURCE_REFRESH_STATE_LOCK:
                SOURCE_REFRESH_ERROR = sanitize_error(exc)
            print(f"[MeterMesh timing] source refresh failed: {exc.__class__.__name__}: {exc}", flush=True)
        finally:
            with SOURCE_REFRESH_STATE_LOCK:
                SOURCE_REFRESH_RUNNING = False
                SOURCE_REFRESH_PROGRESS = None
                SOURCE_REFRESH_COMPLETED_MONOTONIC = time.monotonic()
                SOURCE_REFRESH_COMPLETED_AT = dt.datetime.now(dt.timezone.utc).isoformat()
            if PRICING_DISK_CACHE_PATH == unibase_path.with_name("pricing-cache.json"):
                schedule_historical_pricing_sync(unibase_path)

    try:
        threading.Thread(target=worker, name="metermesh-source-refresh", daemon=True).start()
    except Exception as exc:
        with SOURCE_REFRESH_STATE_LOCK:
            SOURCE_REFRESH_RUNNING = False
            SOURCE_REFRESH_PROGRESS = None
            SOURCE_REFRESH_ERROR = sanitize_error(exc)
        raise
    return True


def start_source_refresh_scheduler(
    unibase_path: Path,
    opencode_live_db: Path | None = None,
    *,
    codex_root: Path | None = None,
    codex_state_db: Path | None = None,
    claude_root: Path | None = None,
    claude_projects_path: Path | None = None,
    antigravity_root: Path | None = None,
    zcode_live_db: Path | None = None,
    cliproxy_live_db: Path | None = None,
    export_dir: Path | None = None,
    sync_dirs: tuple[Path, ...] | list[Path] | None = None,
    host_id: str | None = None,
    host_name: str | None = None,
    excluded_inbox_host_ids_fn=None,
    peer_manager: PeerSyncManager | None = None,
) -> None:
    if peer_manager is not None:
        peer_manager.start_scheduler()
    start_inbox_sync_scheduler(
        unibase_path,
        sync_dirs=sync_dirs,
        local_host_id=host_id,
        excluded_host_ids_fn=excluded_inbox_host_ids_fn,
    )

    def worker() -> None:
        time.sleep(SOURCE_REFRESH_SCHEDULER_POLL_SECONDS)
        while True:
            wait_for_source_refresh_window()
            try:
                scheduled = schedule_enabled_sources_refresh(
                    unibase_path,
                    opencode_live_db,
                    codex_root=codex_root,
                    codex_state_db=codex_state_db,
                    claude_root=claude_root,
                    claude_projects_path=claude_projects_path,
                    antigravity_root=antigravity_root,
                    zcode_live_db=zcode_live_db,
                    cliproxy_live_db=cliproxy_live_db,
                    reason="periodic",
                    respect_cooldown=True,
                    export_dir=export_dir,
                    host_id=host_id,
                    host_name=host_name,
                )
            except Exception as exc:  # noqa: BLE001
                print(f"[MeterMesh timing] periodic source refresh could not start: {exc}", flush=True)
                scheduled = False
            if scheduled:
                wait_for_source_refresh()
            else:
                time.sleep(SOURCE_REFRESH_SCHEDULER_POLL_SECONDS)

    threading.Thread(target=worker, name="metermesh-source-scheduler", daemon=True).start()


def _checkpoint_database(path: Path) -> None:
    with Unibase(path).connect() as conn:
        conn.execute("pragma wal_checkpoint(truncate)")


def resync_worker(
    main_path: Path,
    operation_id: str,
    opencode_live_db: Path | None = None,
    codex_state_db: Path | None = None,
    *,
    host_id: str | None = None,
    zcode_live_db: Path | None = None,
    cliproxy_live_db: Path | None = None,
) -> None:
    database = Unibase(main_path)
    errors = []
    try:
        with _advisory_unibase_write_lock(main_path, blocking=True):
            if database.settings()["state"] == "reset_empty":
                raise RuntimeError("Cannot resync an empty Unibase; use Reset to rebuild it")
            with OPERATION_LOCKS.acquire("maintenance"):
                sync_archives(database, host_id=host_id, force=True)
            enabled_sources = enabled_sources_for_import(
                database, opencode_live_db, codex_state_db, zcode_live_db=zcode_live_db, cliproxy_live_db=cliproxy_live_db,
            )
            enabled_sources = [source for source in enabled_sources if source["kind"] != "local_archive"]
            total = len(enabled_sources)
            database.update_operation(operation_id, state="running", current=0, total=total)
            for index, source in enumerate(enabled_sources, 1):
                try:
                    import_registered_source(
                        database,
                        source,
                        opencode_live_db,
                        codex_state_db,
                        force_full_scan=True,
                        non_destructive=True,
                        zcode_live_db=zcode_live_db,
                        cliproxy_live_db=cliproxy_live_db,
                    )
                except Exception as exc:  # noqa: BLE001
                    errors.append(f'{source["provider"]}: {sanitize_error(exc)}')
                database.update_operation(operation_id, state="running", current=index, total=total)
            if errors:
                raise RuntimeError("; ".join(errors))
            database.update_operation(
                operation_id,
                state="succeeded",
                current=total,
                total=total,
                generation=database.settings()["generation"],
            )
    except Exception as exc:  # noqa: BLE001
        database.update_operation(operation_id, state="failed", error=exc)
    finally:
        _clear_usage_response_cache()


def reset_worker(
    main_path: Path,
    operation_id: str,
    opencode_live_db: Path | None = None,
    codex_state_db: Path | None = None,
    *,
    host_id: str | None = None,
    zcode_live_db: Path | None = None,
    cliproxy_live_db: Path | None = None,
) -> None:
    main = Unibase(main_path)
    staging_path = main_path.with_name(f".{main_path.name}.{operation_id}.staging")
    try:
        with _advisory_unibase_write_lock(main_path, blocking=True):
            main.update_operation(operation_id, state="running", current=0, total=0)
            preserve_frozen = has_enabled_archives(main)
            codex_live_requires_state = codex_state_db is not None or preserve_frozen
            enabled_sources = enabled_sources_for_import(
                main, opencode_live_db, codex_state_db, zcode_live_db=zcode_live_db, cliproxy_live_db=cliproxy_live_db,
            )
            enabled_sources = [source for source in enabled_sources if source["kind"] != "local_archive"]
            if staging_path.exists():
                staging_path.unlink()
            with (
                main.connect(readonly=True) as source_conn,
                sqlite3.connect(staging_path, factory=ClosingConnection) as destination,
            ):
                source_conn.backup(destination)
            staging = Unibase(staging_path)
            staging.reset(allow_active_operation=True, preserve_frozen_estimates=preserve_frozen)
            with staging.connect() as conn:
                conn.execute("update app_settings set state = 'ready' where id = 1")
            sync_archives(staging, host_id=host_id, force=True, host_check_db=main)
            total = len(enabled_sources)
            main.update_operation(operation_id, state="running", current=0, total=total)
            for index, source in enumerate(enabled_sources, 1):
                import_registered_source(
                    staging,
                    source,
                    opencode_live_db,
                    codex_state_db,
                    require_codex_state_inventory=codex_live_requires_state,
                    force_full_scan=True,
                    zcode_live_db=zcode_live_db,
                    cliproxy_live_db=cliproxy_live_db,
                )
                main.update_operation(operation_id, state="running", current=index, total=total)
            if not staging.integrity_check():
                raise RuntimeError("Staging Unibase integrity check failed")
            generation = staging.settings()["generation"]
            staging.update_operation(
                operation_id, state="succeeded", current=total, total=total, generation=generation
            )
            _checkpoint_database(staging_path)
            with OPERATION_LOCKS.acquire("maintenance"):
                with (
                    sqlite3.connect(staging_path, factory=ClosingConnection) as source_conn,
                    sqlite3.connect(main_path, factory=ClosingConnection) as destination,
                ):
                    source_conn.backup(destination)
            staging_path.unlink(missing_ok=True)
            for suffix in ("-wal", "-shm"):
                Path(str(staging_path) + suffix).unlink(missing_ok=True)
    except Exception as exc:  # noqa: BLE001
        try:
            main.update_operation(operation_id, state="failed", error=exc)
        finally:
            if staging_path.exists():
                staging_path.unlink()
    finally:
        _clear_usage_response_cache()


def heatmap_days(
    daily: list[dict],
    range_name: str,
    start_day: str | None = None,
    end_day: str | None = None,
) -> list[dict]:
    by_day = {row["day"]: row for row in daily}
    selected_start = parse_iso_day(start_day)
    selected_end = parse_iso_day(end_day)
    if range_name == "all":
        if daily:
            first = dt.date.fromisoformat(daily[0]["day"])
            last = max(dt.date.today(), dt.date.fromisoformat(daily[-1]["day"]))
        else:
            first = dt.date.today()
            last = dt.date.today()
    else:
        first = selected_start or (dt.date.fromisoformat(daily[0]["day"]) if daily else dt.date.today())
        last = selected_end or first

    max_tokens = max((row["total_tokens"] for row in daily), default=0)
    cells = []
    cursor = first
    while cursor <= last:
        key = cursor.isoformat()
        row = by_day.get(key, {"sessions": 0, "total_tokens": 0})
        tokens = row["total_tokens"]
        if tokens == 0 or max_tokens == 0:
            level = 0
        elif tokens < max_tokens * 0.2:
            level = 1
        elif tokens < max_tokens * 0.45:
            level = 2
        elif tokens < max_tokens * 0.7:
            level = 3
        else:
            level = 4
        cells.append({"day": key, "sessions": row["sessions"], "tokens": tokens, "level": level})
        cursor += dt.timedelta(days=1)
    return cells


def render_dashboard(data: dict) -> str:
    provider = data.get("provider", "codex")
    provider_label = data.get("provider_label", "Codex")
    totals = data["totals"]
    daily_desc = list(reversed(data["daily"]))
    heat_cells = heatmap_days(data["daily"], data["range"], data.get("range_start"), data.get("range_end"))
    leading_slots = dt.date.fromisoformat(heat_cells[0]["day"]).weekday() if heat_cells else 0
    heat_columns = max(1, (leading_slots + len(heat_cells) + 6) // 7)
    favorite_model = str(data["favorite_model"])
    favorite_model = f"{favorite_model[:20]}..." if len(favorite_model) > 20 else favorite_model

    if data["range"] == "custom" and data.get("range_start") and data.get("range_end"):
        range_summary = f'{data["range_start"]} to {data["range_end"]}'
    elif data["range"] == "1d" and data.get("range_start"):
        range_summary = data["range_start"]
    elif data["range"] == "7d":
        range_summary = "Last 7 days"
    elif data["range"] == "30d":
        range_summary = "Last 30 days"
    else:
        range_summary = "All time"

    def range_link(label: str, value: str) -> str:
        active = " active" if data["range"] == value else ""
        return f'<a class="seg{active}" href="/?provider={provider}&range={value}">{label}</a>'

    day_rows = "\n".join(
        f"""
        <tr>
          <td>{html.escape(row["day"])}</td>
          <td>All</td>
          <td>{html.escape(str(provider_label))}</td>
          <td class="num">{fmt_int(row["input_tokens"])}</td>
          <td class="num">{fmt_int(row["output_tokens"])}</td>
          <td class="num">{fmt_int(row["total_tokens"])}</td>
          <td class="num">{fmt_int(row["cached_input_tokens"])}</td>
          <td class="num">{fmt_int(row["total_with_cached_tokens"])}</td>
          <td class="num">{fmt_usd(row["cost_usd"])}</td>
          <td class="num">{fmt_int(row["sessions"])}</td>
        </tr>
        """
        for row in daily_desc
    ) or '<tr><td colspan="10" class="empty">No usage in this range.</td></tr>'

    model_rows = "\n".join(
        f"""
        <tr>
          <td>{html.escape(row["model"])}</td>
          <td class="num">{fmt_int(row["sessions"])}</td>
          <td class="num">{fmt_int(row["input_tokens"])}</td>
          <td class="num">{fmt_int(row["output_tokens"])}</td>
          <td class="num">{fmt_int(row["total_tokens"])}</td>
          <td class="num">{fmt_int(row["cached_input_tokens"])}</td>
          <td class="num">{fmt_int(row["total_with_cached_tokens"])}</td>
          <td class="num">{fmt_usd(row["cost_usd"])}</td>
          <td class="num">{(row["total_with_cached_tokens"] / max(totals["total_with_cached_tokens"], 1) * 100):.1f}%</td>
        </tr>
        """
        for row in data["models"]
    ) or '<tr><td colspan="9" class="empty">No models in this range.</td></tr>'

    heatmap = '<div aria-hidden="true"></div>' * leading_slots + "\n".join(
        f"""
        <div class="heat-cell level-{cell["level"]}" title="{html.escape(cell["day"])}: {fmt_int(cell["tokens"])} tokens, {fmt_int(cell["sessions"])} sessions"></div>
        """
        for cell in heat_cells
    )

    peak_value = data["peak_day"]
    if data["peak_day_tokens"]:
        peak_value = f'{peak_value}<span class="metric-note">{fmt_short(data["peak_day_tokens"])}</span>'

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>MeterMesh · {html.escape(str(provider_label))}</title>
  <style>
    :root {{
      color-scheme: dark;
      --bg: #151515;
      --panel: #232323;
      --panel-2: #303030;
      --line: #444;
      --text: #f2f2f2;
      --muted: #a8a8a8;
      --accent: #84aef2;
      --accent-2: #d7df3f;
      --green-0: #303030;
      --green-1: #294761;
      --green-2: #2f67a2;
      --green-3: #3e87d6;
      --green-4: #7fb0f2;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      background: var(--bg);
      color: var(--text);
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
      font-size: 16px;
      line-height: 1.45;
    }}
    main {{
      width: min(1534px, calc(100vw - 32px));
      margin: 28px auto 56px;
    }}
    header {{
      display: flex;
      justify-content: space-between;
      gap: 20px;
      align-items: flex-start;
      margin-bottom: 18px;
    }}
    h1 {{
      margin: 0 0 4px;
      font-size: 30px;
      font-weight: 760;
      letter-spacing: 0;
    }}
    .subtle {{ color: var(--muted); }}
    .segments {{
      display: flex;
      gap: 8px;
      background: var(--panel);
      border: 1px solid var(--line);
      padding: 6px;
      border-radius: 8px;
      white-space: nowrap;
    }}
    .seg {{
      color: var(--muted);
      text-decoration: none;
      padding: 7px 13px;
      border-radius: 6px;
      min-height: 38px;
      display: inline-flex;
      align-items: center;
    }}
    .seg.active {{
      background: var(--panel-2);
      color: var(--text);
    }}
    .cards {{
      display: grid;
      grid-template-columns: repeat(5, minmax(0, 1fr));
      gap: 10px;
      margin: 18px 0;
    }}
    .card {{
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 14px 16px;
      min-height: 92px;
    }}
    .label {{
      color: var(--muted);
      font-size: 15px;
      margin-bottom: 6px;
    }}
    .value {{
      font-size: 27px;
      font-weight: 760;
      overflow-wrap: anywhere;
    }}
    .metric-note {{
      display: block;
      color: var(--muted);
      font-size: 14px;
      font-weight: 500;
      margin-top: 4px;
    }}
    section {{
      margin-top: 18px;
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 16px;
    }}
    h2 {{
      margin: 0 0 12px;
      font-size: 18px;
      letter-spacing: 0;
    }}
    .heat-wrap {{
      overflow-x: auto;
      padding-bottom: 4px;
    }}
    .heatmap {{
      display: grid;
      grid-auto-flow: column;
      grid-template-rows: repeat(7, 16px);
      grid-template-columns: repeat({heat_columns}, 16px);
      gap: 5px;
      width: max-content;
    }}
    .heat-cell {{
      width: 16px;
      height: 16px;
      border-radius: 4px;
      background: var(--green-0);
      border: 1px solid rgba(255,255,255,.04);
    }}
    .level-1 {{ background: var(--green-1); }}
    .level-2 {{ background: var(--green-2); }}
    .level-3 {{ background: var(--green-3); }}
    .level-4 {{ background: var(--green-4); }}
    .tables {{
      display: grid;
      grid-template-columns: minmax(0, 1.35fr) minmax(360px, .9fr);
      gap: 18px;
      align-items: start;
    }}
    .table-scroll {{ overflow-x: auto; }}
    table {{
      width: 100%;
      border-collapse: collapse;
      min-width: 936px;
    }}
    th, td {{
      border-bottom: 1px solid var(--line);
      padding: 10px 12px;
      text-align: left;
      vertical-align: top;
    }}
    th {{
      color: var(--muted);
      font-size: 14px;
      font-weight: 650;
    }}
    td.num, th.num {{
      text-align: right;
      font-variant-numeric: tabular-nums;
    }}
    td.empty {{
      color: var(--muted);
      text-align: center;
      padding: 26px 12px;
    }}
    tfoot td {{
      color: var(--accent-2);
      font-weight: 760;
      border-bottom: 0;
    }}
    details {{
      margin-top: 18px;
      color: var(--muted);
    }}
    pre {{
      white-space: pre-wrap;
      word-break: break-word;
      background: #101010;
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 14px;
      max-height: 420px;
      overflow: auto;
    }}
    @media (max-width: 880px) {{
      header {{ flex-direction: column; }}
      .cards {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
      .tables {{ grid-template-columns: 1fr; }}
    }}
    @media (max-width: 520px) {{
      main {{ width: min(100vw - 20px, 1534px); margin-top: 18px; }}
      .cards {{ grid-template-columns: 1fr; }}
      h1 {{ font-size: 25px; }}
      .value {{ font-size: 23px; }}
    }}
  </style>
</head>
<body>
  <main>
    <header>
      <div>
        <h1>MeterMesh · {html.escape(str(provider_label))}</h1>
        <div class="subtle">Generated {html.escape(data["generated_at"])} from {html.escape(str(data.get("data_source", "local logs")))} · <a href="/data.json?provider={provider}&range={html.escape(data["range"])}">aggregate JSON</a></div>
        <div class="subtle">Showing {html.escape(range_summary)}</div>
      </div>
      <nav class="segments" aria-label="Range">
        {range_link("All", "all")}
        {range_link("30d", "30d")}
        {range_link("7d", "7d")}
        {range_link("1d", "1d")}
        {range_link("Custom", "custom")}
      </nav>
    </header>

    <div class="cards">
      <div class="card"><div class="label">Sessions</div><div class="value">{fmt_int(totals["sessions"])}</div></div>
      <div class="card"><div class="label">Input tokens</div><div class="value">{fmt_short(totals["input_tokens"])}</div></div>
      <div class="card"><div class="label">Output tokens</div><div class="value">{fmt_short(totals["output_tokens"])}</div></div>
      <div class="card"><div class="label">Total w/o cached</div><div class="value">{fmt_short(totals["total_tokens"])}</div></div>
      <div class="card"><div class="label">Cached input</div><div class="value">{fmt_short(totals["cached_input_tokens"])}</div></div>
      <div class="card"><div class="label">Total tokens</div><div class="value">{fmt_short(totals["total_with_cached_tokens"])}</div></div>
      <div class="card"><div class="label">Active days</div><div class="value">{fmt_int(totals["active_days"])}</div></div>
      <div class="card"><div class="label">API estimate</div><div class="value">{fmt_usd(totals["cost_usd"])}<span class="metric-note">{html.escape(data["pricing"]["source"])}</span></div></div>
      <div class="card"><div class="label">Favorite model</div><div class="value">{html.escape(favorite_model)}</div></div>
      <div class="card"><div class="label">Current streak</div><div class="value">{fmt_int(data["current_streak"])}d</div></div>
      <div class="card"><div class="label">Longest streak</div><div class="value">{fmt_int(data["longest_streak"])}d</div></div>
      <div class="card"><div class="label">Peak day</div><div class="value">{peak_value}</div></div>
      <div class="card"><div class="label">Data source</div><div class="value">SQLite</div></div>
    </div>

    <section>
      <h2>Daily Heatmap</h2>
      <div class="heat-wrap"><div class="heatmap">{heatmap}</div></div>
    </section>

    <div class="tables">
      <section>
        <h2>Daily Usage</h2>
        <div class="table-scroll">
          <table>
            <thead><tr><th>Date</th><th>Scope</th><th>App</th><th class="num">Input</th><th class="num">Output</th><th class="num">Total w/o cached</th><th class="num">Cached</th><th class="num">Total</th><th class="num">Cost</th><th class="num">Sessions</th></tr></thead>
            <tbody>{day_rows}</tbody>
            <tfoot><tr><td>Total</td><td></td><td></td><td class="num">{fmt_int(totals["input_tokens"])}</td><td class="num">{fmt_int(totals["output_tokens"])}</td><td class="num">{fmt_int(totals["total_tokens"])}</td><td class="num">{fmt_int(totals["cached_input_tokens"])}</td><td class="num">{fmt_int(totals["total_with_cached_tokens"])}</td><td class="num">{fmt_usd(totals["cost_usd"])}</td><td class="num">{fmt_int(totals["sessions"])}</td></tr></tfoot>
          </table>
        </div>
      </section>

      <section>
        <h2>Models</h2>
        <div class="table-scroll">
          <table>
            <thead><tr><th>Model</th><th class="num">Sessions</th><th class="num">Input</th><th class="num">Output</th><th class="num">Total w/o cached</th><th class="num">Cached</th><th class="num">Total</th><th class="num">Cost</th><th class="num">Share</th></tr></thead>
            <tbody>{model_rows}</tbody>
          </table>
        </div>
      </section>
    </div>

  </main>
</body>
</html>"""


def render_error_page(message: str, db_path: Path) -> str:
    safe_message = html.escape("Unibase or provider source is temporarily unavailable.")
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>MeterMesh</title>
  <style>
    :root {{ color-scheme: dark; }}
    body {{
      margin: 0;
      background: #151515;
      color: #f2f2f2;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
      line-height: 1.45;
    }}
    main {{
      width: min(760px, calc(100vw - 32px));
      margin: 48px auto;
      background: #232323;
      border: 1px solid #444;
      border-radius: 8px;
      padding: 20px;
    }}
    h1 {{ margin: 0 0 12px; font-size: 24px; }}
    code {{
      display: block;
      white-space: pre-wrap;
      overflow-wrap: anywhere;
      background: #101010;
      border: 1px solid #444;
      border-radius: 8px;
      padding: 12px;
      margin-top: 12px;
    }}
    .muted {{ color: #a8a8a8; }}
  </style>
</head>
<body>
  <main>
    <h1>MeterMesh</h1>
    <p>Could not read committed Unibase data.</p>
    <code>{safe_message}</code>
    <p class="muted">Provider source files were not modified.</p>
  </main>
</body>
</html>"""


ARCHIVE_ACTIONS = {"create", "verify", "toggle", "retire-codex", "delete"}
ARCHIVE_ENTRY_FIELDS = (
    "archive_id", "enabled", "verification", "verified_at", "integrity_verified_at", "created_at",
    "byte_size", "variant_count", "covered_file_count", "codex_covered_file_count", "unique_event_count",
    "superseded",
)
ARCHIVE_CREATE_RESULT_FIELDS = (
    "archive_id", "restored_events", "full_projection_events", "byte_size",
    "file_verified_for_retirement", "excluded_live_files",
)
ARCHIVE_CREATE_RESULT_KEY = "last_archive_create_result"


def _public_archive_error(error) -> str | None:
    if error is None:
        return None
    # Parity failures include an internal event identifier for local CLI diagnosis.
    text, separator, _ = str(error).partition(" restore parity failed at ")
    if separator:
        text += " restore parity failed"
    return sanitize_error(text)


def _public_archive_entry(entry: dict) -> dict:
    return {**{key: entry.get(key) for key in ARCHIVE_ENTRY_FIELDS}, "error": _public_archive_error(entry.get("error"))}


def archive_create_worker(
    database: Unibase, operation_id: str, *, before: str | None, host_id: str | None, codex_state_db: Path,
) -> None:
    try:
        database.update_operation(operation_id, state="running")
        result = LocalArchives(database, host_id=host_id, codex_state_db=codex_state_db).create(
            before, operation_id=operation_id,
        )
        # Store only the latest compact receipt. Older operations can use the archive listing.
        receipt = {key: result[key] for key in ARCHIVE_CREATE_RESULT_FIELDS}
        with database.source_transaction(), database.connect() as conn:
            conn.execute("insert or replace into meta(key, value) values (?, ?)", (
                ARCHIVE_CREATE_RESULT_KEY, json.dumps({"operation_id": operation_id, "result": receipt}),
            ))
            database.update_operation(
                operation_id, state="succeeded", current=1, total=1, generation=database.settings()["generation"],
            )
    except (ArchiveError, OperationConflict) as exc:
        database.update_operation(operation_id, state="failed", error=_public_archive_error(exc))
    except Exception:
        database.update_operation(operation_id, state="failed", error="Could not create the local archive.")
    finally:
        _invalidate_federated_response_caches()


class DashboardHandler(BaseHTTPRequestHandler):
    db_path: Path = DEFAULT_DB
    claude_projects_path: Path = DEFAULT_CLAUDE_PROJECTS
    claude_db_path: Path = DEFAULT_CLAUDE_DB
    opencode_db_path: Path = resolve_opencode_db()
    zcode_db_path: Path = resolve_zcode_db()
    cliproxy_db_path: Path = resolve_cliproxy_db()
    antigravity_dir_path: Path = resolve_antigravity_dir()
    unibase_path: Path | None = None
    sync_dirs: tuple[Path, ...] = ()
    export_dir: Path | None = None
    peers_file: Path | None = None
    explicit_peers_file: bool = False
    host_id: str | None = None
    host_name: str | None = None

    def do_GET(self) -> None:
        started_at = time.perf_counter()
        parsed = urlparse(self.path)
        print(f"[MeterMesh timing] request started: GET {parsed.path}", flush=True)
        try:
            if parsed.path in {"/", "/index.html"}:
                self.serve_dashboard(parsed.query)
                return
            if parsed.path in {"/data.json", "/api/usage"}:
                self.serve_json(parsed.query)
                return
            if parsed.path == "/api/wrapped":
                self.serve_wrapped(parsed.query)
                return
            if parsed.path == "/api/requests":
                self.serve_requests(parsed.query)
                return
            if parsed.path == "/api/settings":
                self.serve_settings()
                return
            if parsed.path == "/api/archives":
                if self.allow_same_origin():
                    self.serve_archives()
                return
            if parsed.path == "/api/unibase/status":
                self.serve_unibase_status(parsed.query)
                return
            if parsed.path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return
            self.send_error(404)
        finally:
            print(
                f"[MeterMesh timing] request finished: GET {parsed.path}; "
                f"{(time.perf_counter() - started_at) * 1000:.0f} ms",
                flush=True,
            )

    def do_POST(self) -> None:
        started_at = time.perf_counter()
        parsed = urlparse(self.path)
        print(f"[MeterMesh timing] request started: POST {parsed.path}", flush=True)
        try:
            if not self.allow_same_origin():
                return
            if parsed.path == "/api/settings":
                self.apply_settings_request()
                return
            if parsed.path == "/api/sources/refresh":
                self.refresh_sources_request()
                return
            if parsed.path == "/api/pricing/refresh":
                self.refresh_pricing_request()
                return
            if parsed.path == "/api/pricing/historical/sync":
                self.sync_historical_pricing_request()
                return
            if parsed.path == "/api/unibase/reset":
                self.reset_unibase_request()
                return
            if parsed.path == "/api/unibase/resync":
                self.resync_unibase_request()
                return
            if parsed.path == "/api/hosts/forget":
                self.forget_host_request()
                return
            if parsed.path == "/api/hosts/unforget":
                self.unforget_host_request()
                return
            prefix = "/api/archives/"
            if parsed.path.startswith(prefix) and parsed.path[len(prefix):] in ARCHIVE_ACTIONS:
                self.archive_request(parsed.path[len(prefix):])
                return
            self.send_error(404)
        finally:
            print(
                f"[MeterMesh timing] request finished: POST {parsed.path}; "
                f"{(time.perf_counter() - started_at) * 1000:.0f} ms",
                flush=True,
            )

    def filters_from_query(self, query_string: str) -> dict[str, str | int | bool | None]:
        query = parse_qs(query_string)
        default_provider = "all" if self.unibase_path else "codex"
        provider = normalize_provider(query.get("provider", [default_provider])[0])
        timezone_name = query.get("timezone", ["UTC"])[0]
        today = dt.datetime.now(resolve_timezone(timezone_name)).date()
        ignore_auto_review = False if self.unibase_path else parse_bool_flag(
            query.get("ignore_auto_review", [None])[0], default=False
        )
        filters = resolve_range(
            query.get("range", ["all"])[0],
            query.get("start", [None])[0],
            query.get("end", [None])[0],
            ignore_auto_review if provider in {"all", "codex"} else False,
            today=today,
        )
        filters["provider"] = provider
        filters["host"] = normalize_host_scope(query.get("host", ["all"])[0])
        filters["timezone"] = timezone_name
        chart_filters = resolve_chart_range(
            query.get("chart_range", ["30d"])[0],
            query.get("chart_start", [None])[0],
            query.get("chart_end", [None])[0],
            bool(filters["ignore_auto_review"]),
            today=today,
        )
        filters["chart_range"] = chart_filters["range"]
        filters["chart_start_day"] = chart_filters["start_day"]
        filters["chart_end_day"] = chart_filters["end_day"]
        requested_diagnostics = parse_bool_flag(query.get("include_diagnostics", [None])[0], default=False)
        filters["include_diagnostics"] = requested_diagnostics if self.unibase_path else provider == "codex" and requested_diagnostics
        filters["workdays_only"] = parse_bool_flag(query.get("workdays", [None])[0], default=False)
        return filters

    def usage_payload(self, filters: dict) -> dict:
        if self.unibase_path:
            sync_before = source_refresh_status()
            pricing = load_pricing(self.unibase_path.with_name("pricing-cache.json"), offline=True)
            database = Unibase(self.unibase_path, migrate=False)
            settings = database.settings()
            generation = int(settings["generation"])
            settings_revision = int(settings["revision"])
            timezone_name = str(filters["timezone"])
            today = dt.datetime.now(resolve_timezone(timezone_name)).date()
            requested_host = normalize_host_scope(str(filters.get("host") or "all"))
            resolved_local_id = resolve_local_host_id(self.unibase_path, cli_value=self.host_id)
            provider = str(filters["provider"])
            include_diagnostics = bool(filters["include_diagnostics"])
            utc_today = _utc_today()
            months = load_monthly_pricing(self.unibase_path, load_pricing_history_seed(), utc_today)
            history_key = (
                _historical_pricing_setting(settings), utc_today.isoformat()[:7],
                tuple(sorted((month, catalog["catalog_version"]) for month, catalog in months.items())),
                HISTORY_SYNC_ERRORS.get(self.unibase_path.resolve()),
            )
            # Sample initial-scan and initial peer-pull state BEFORE resolving the host context
            # so a scan/pull finishing mid-read can never return host="all" with pending=False.
            inbox_scan_pending = is_inbox_scan_pending(self.unibase_path, sync_dirs=self.sync_dirs)
            peer_mgr = _peer_manager_for_handler(
                self.unibase_path,
                peers_file=self.peers_file,
                explicit_peers_file=self.explicit_peers_file,
                local_host_id=resolved_local_id,
            )
            peer_sync_pending = peer_mgr.is_peer_sync_pending(requested_host)

            # Use ONE federated attachment context for cache key, query execution,
            # available_providers, and diagnostics so versions/issues never diverge.
            with open_federated_connection(
                self.unibase_path,
                host=requested_host,
                sync_dirs=self.sync_dirs,
                local_host_id=resolved_local_id,
                local_display_name=self.host_name,
            ) as ctx:
                _, merged_issues, peer_status, _ = _merge_remote_peer_health(
                    self.unibase_path,
                    host_scope=ctx.host,
                    remote_hosts=[],
                    remote_issues=_scoped_remote_issues(ctx),
                    sync_dirs=self.sync_dirs,
                    peers_file=self.peers_file,
                    explicit_peers_file=self.explicit_peers_file,
                    local_host_id=resolved_local_id,
                )
                issues_sig = tuple(
                    (
                        str(item.get("kind") or ""),
                        str(item.get("host_id") or ""),
                        str(item.get("label") or ""),
                        str(item.get("severity") or ""),
                        str(item.get("message") or ""),
                    )
                    for item in merged_issues
                )
                peer_diag_sig = (
                    (
                        peer_status.get("state"),
                        tuple(
                            (
                                str(p.get("host_id") or ""),
                                str(p.get("status") or ""),
                                str(p.get("last_attempt_at") or ""),
                                str(p.get("last_success_at") or ""),
                                str(p.get("last_error_code") or ""),
                                bool(p.get("syncing")),
                            )
                            for p in peer_status.get("peers", [])
                            if isinstance(p, dict)
                        ),
                        tuple(
                            (
                                str(item.get("kind") or ""),
                                str(item.get("host_id") or ""),
                                str(item.get("message") or ""),
                            )
                            for item in peer_status.get("issues", [])
                            if isinstance(item, dict)
                        ),
                        tuple(str(item["host_id"]) for item in list_ignored_hosts(self.unibase_path)),
                    )
                    if include_diagnostics
                    else ()
                )
                cache_key = (
                    str(self.unibase_path), generation, settings_revision, today.isoformat(),
                    history_key,
                    ctx.host, ctx.version_fingerprint,
                    tuple((r.host_id, r.version) for r in ctx.all_remotes),
                    issues_sig, peer_diag_sig,
                    pricing["loaded_at"], pricing["source"], pricing["error"], pricing.get("catalog_version"),
                    filters["range"], filters["start_day"], filters["end_day"],
                    bool(filters["ignore_auto_review"]), filters["chart_range"], filters["chart_start_day"],
                    filters["chart_end_day"], include_diagnostics, provider, timezone_name,
                    bool(filters["workdays_only"]),
                )
                now = time.monotonic()
                inflight = None
                leader = False
                with USAGE_RESPONSE_CACHE_LOCK:
                    cache_epoch = USAGE_CACHE_EPOCH
                    cached = USAGE_RESPONSE_CACHE.get(cache_key)
                    if cached and now - cached[0] <= USAGE_RESPONSE_CACHE_SECONDS:
                        USAGE_RESPONSE_CACHE.move_to_end(cache_key)
                        payload = cached[1]
                    else:
                        if cached:
                            del USAGE_RESPONSE_CACHE[cache_key]
                        payload = None
                        inflight = USAGE_INFLIGHT.get(cache_key)
                        if inflight is None or inflight.epoch != cache_epoch:
                            inflight = USAGE_INFLIGHT[cache_key] = _InflightUsageCall(cache_epoch)
                            leader = True
                if inflight is not None and not leader:
                    inflight.event.wait()
                    with USAGE_RESPONSE_CACHE_LOCK:
                        if inflight.epoch == USAGE_CACHE_EPOCH and inflight.error is None:
                            payload = inflight.payload
                cache_miss = payload is None
                try:
                    if payload is not None:
                        payload = deepcopy(payload)
                    for attempt in range(2):
                        if attempt or payload is None:
                            payload = load_unibase_usage(
                                self.unibase_path,
                                str(filters["range"]),
                                filters["start_day"],
                                filters["end_day"],
                                bool(filters["ignore_auto_review"]),
                                str(filters["chart_range"]),
                                filters["chart_start_day"],
                                filters["chart_end_day"],
                                include_diagnostics,
                                provider=provider,
                                timezone_name=timezone_name,
                                workdays_only=bool(filters["workdays_only"]),
                                pricing=pricing,
                                host=ctx.host,
                                sync_dirs=self.sync_dirs,
                                local_host_id=resolved_local_id,
                                local_display_name=self.host_name,
                                federated_ctx=ctx,
                                peers_file=self.peers_file,
                                explicit_peers_file=self.explicit_peers_file,
                            )
                        sync = source_refresh_status()
                        active_operation = database.active_operation()
                        if ctx.includes_local:
                            fresh_at = unibase_freshness(database, provider)
                        elif ctx.attached_remotes:
                            remote = ctx.attached_remotes[0]
                            fresh_at = remote.source_last_indexed_at or remote.exported_at or remote.received_at
                        else:
                            fresh_at = None
                        current_settings = database.settings()
                        if int(current_settings["generation"]) == int(payload["generation"]):
                            break
                    else:
                        if sync["state"] == "idle":
                            raise RuntimeError("Usage changed while refreshing the dashboard")
                    if (
                        cache_miss
                        and generation == int(payload["generation"]) == int(current_settings["generation"])
                        and settings_revision == int(current_settings["revision"])
                        and sync_before == sync
                        and sync["state"] == "idle"
                    ):
                        snapshot = deepcopy(payload)
                        with USAGE_RESPONSE_CACHE_LOCK:
                            if cache_epoch == USAGE_CACHE_EPOCH:
                                USAGE_RESPONSE_CACHE[cache_key] = (time.monotonic(), snapshot)
                                USAGE_RESPONSE_CACHE.move_to_end(cache_key)
                                while len(USAGE_RESPONSE_CACHE) > USAGE_RESPONSE_CACHE_MAX_ENTRIES:
                                    USAGE_RESPONSE_CACHE.popitem(last=False)
                                if leader:
                                    inflight.payload = snapshot
                except BaseException as exc:
                    if leader:
                        inflight.error = exc
                    raise
                finally:
                    if leader:
                        with USAGE_RESPONSE_CACHE_LOCK:
                            if USAGE_INFLIGHT.get(cache_key) is inflight:
                                del USAGE_INFLIGHT[cache_key]
                            inflight.event.set()
                payload["sync"] = sync
                payload["peer_sync"] = {
                    "configured": bool(peer_status.get("configured")),
                    "state": peer_status.get("state", "idle"),
                    "active_hosts": list(peer_status.get("active_hosts", [])),
                    "configured_count": int(peer_status.get("configured_count", 0)),
                    "enabled_count": int(peer_status.get("enabled_count", 0)),
                }
                payload["fresh_at"] = fresh_at
                payload["remote_issues"] = merged_issues
                payload["inbox_scan_pending"] = inbox_scan_pending
                payload["peer_sync_pending"] = peer_sync_pending
                payload["available_providers"] = available_providers(
                    database, opencode_live_db=self.opencode_db_path, codex_state_db=self.db_path,
                    zcode_live_db=self.zcode_db_path,
                    cliproxy_live_db=self.cliproxy_db_path,
                    host=ctx.host,
                    attached_remotes=ctx.attached_remotes,
                    include_local=ctx.includes_local,
                )
                payload["operation"] = active_operation
                return payload
        return load_usage(
            self.db_path,
            str(filters["range"]),
            filters["start_day"],
            filters["end_day"],
            bool(filters["ignore_auto_review"]),
            str(filters["chart_range"]),
            filters["chart_start_day"],
            filters["chart_end_day"],
            bool(filters["include_diagnostics"]),
            provider=str(filters["provider"]),
            claude_projects_path=self.claude_projects_path,
            claude_db_path=self.claude_db_path,
            today=dt.datetime.now(resolve_timezone(str(filters["timezone"]))).date(),
        )

    def send_body(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status: int, payload: dict) -> None:
        self.send_body(status, "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def allow_same_origin(self) -> bool:
        origin = self.headers.get("Origin")
        fetch_site = self.headers.get("Sec-Fetch-Site")
        try:
            parsed = urlparse(origin) if origin is not None else None
            matches_host = parsed is None or (
                parsed.scheme in {"http", "https"}
                and parsed.netloc.lower() == self.headers.get("Host", "").lower()
                and parsed.hostname is not None
                and not (parsed.path or parsed.params or parsed.query or parsed.fragment)
            )
        except ValueError:
            matches_host = False
        if matches_host and fetch_site not in {"cross-site", "same-site"}:
            return True
        self.send_json(403, {"error": "Cross-origin request rejected."})
        return False

    def read_json_body(self, *, allow_empty: bool = False) -> dict:
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if (
            allow_empty and self.headers.get("Content-Length") in {None, "0"}
            and not self.headers.get("Transfer-Encoding") and content_type in {"", "application/json"}
        ):
            return {}
        if content_type != "application/json":
            raise ValueError("JSON content type required")
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise ValueError("Invalid content length") from exc
        if content_length <= 0 or content_length > 64 * 1024:
            raise ValueError("Invalid body size")
        body = self.rfile.read(content_length)
        try:
            payload = json.loads(body)
        except RecursionError as exc:
            raise ValueError("Invalid JSON body.") from exc
        if not isinstance(payload, dict):
            raise ValueError("JSON object required")
        return payload

    def serve_dashboard(self, query_string: str) -> None:
        filters = self.filters_from_query(query_string)
        try:
            data = self.usage_payload(filters)
            body = render_dashboard(data).encode("utf-8")
            self.send_body(200, "text/html; charset=utf-8", body)
        except Exception as exc:  # noqa: BLE001
            source_path = self.claude_projects_path if filters["provider"] == "claude" else self.db_path
            body = render_error_page(str(exc), source_path).encode("utf-8")
            self.send_body(503, "text/html; charset=utf-8", body)

    def serve_json(self, query_string: str) -> None:
        filters = self.filters_from_query(query_string)
        try:
            payload = self.usage_payload(filters)
            status = 200
        except Exception as exc:  # noqa: BLE001
            provider_label = PROVIDER_LABELS[str(filters["provider"])]
            payload = {
                "error": f"Could not read {provider_label} usage data.",
                "provider": filters["provider"],
                "provider_label": provider_label,
                "range": filters["range"],
                "range_start": filters["start_day"],
                "range_end": filters["end_day"],
                "ignore_auto_review": bool(filters["ignore_auto_review"]),
                "chart_range": filters["chart_range"],
                "chart_start": filters["chart_start_day"],
                "chart_end": filters["chart_end_day"],
                "generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            status = 503
        payload["wrapped_enabled"] = is_wrapped_enabled()
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_body(status, "application/json; charset=utf-8", body)

    def serve_wrapped(self, query_string: str) -> None:
        if not is_wrapped_enabled():
            self.send_json(404, {"error": "Wrapped is disabled."})
            return
        if not self.unibase_path:
            self.send_json(503, {"error": "Unibase is not configured."})
            return
        query = parse_qs(query_string, keep_blank_values=True)
        try:
            year = int(query.get("year", ["2026"])[0])
            if not 2020 <= year <= 2100:
                raise ValueError
        except ValueError:
            self.send_json(400, {"error": "Year must be an integer from 2020 to 2100."})
            return

        from wrapped_usage import load_wrapped_usage

        try:
            pricing_path = PRICING_DISK_CACHE_PATH or self.unibase_path.with_name("pricing-cache.json")
            payload = load_wrapped_usage(
                self.unibase_path, year=year, provider=query.get("provider", ["all"])[0],
                timezone_name=query.get("timezone", ["UTC"])[0],
                pricing=load_pricing(pricing_path, offline=True),
                host=query.get("host", ["all"])[0],
                sync_dirs=self.sync_dirs,
                local_host_id=self.host_id,
                local_display_name=self.host_name,
            )
        except (OSError, sqlite3.Error):
            self.send_json(503, {"error": "Could not load Wrapped from Unibase."})
            return
        self.send_json(200, payload)

    def serve_requests(self, query_string: str) -> None:
        if not self.unibase_path:
            self.send_body(503, "application/json; charset=utf-8", b'{"error":"Unibase is not configured"}')
            return
        query = parse_qs(query_string)
        try:
            database = Unibase(self.unibase_path, migrate=False)
            requested_host = normalize_host_scope(query.get("host", ["all"])[0])
            inbox_scan_pending = is_inbox_scan_pending(self.unibase_path, sync_dirs=self.sync_dirs)
            peer_mgr = _peer_manager_for_handler(
                self.unibase_path,
                peers_file=self.peers_file,
                explicit_peers_file=self.explicit_peers_file,
                local_host_id=self.host_id,
            )
            peer_sync_pending = peer_mgr.is_peer_sync_pending(requested_host)
            payload = load_requests(
                self.unibase_path,
                provider=query.get("provider", ["all"])[0],
                range_name=query.get("range", ["all"])[0],
                start_day=query.get("start", [None])[0],
                end_day=query.get("end", [None])[0],
                timezone_name=query.get("timezone", ["UTC"])[0],
                group=query.get("group", ["none"])[0],
                page=int(query.get("page", ["1"])[0]),
                page_size=int(query.get("page_size", ["25"])[0]),
                snapshot=query.get("snapshot", [None])[0],
                bucket_start=query.get("bucket_start", [None])[0],
                child_page=int(query.get("child_page", ["1"])[0]),
                host=requested_host,
                sync_dirs=self.sync_dirs,
                local_host_id=self.host_id,
                local_display_name=self.host_name,
            )
            payload["sync"] = source_refresh_status()
            payload["inbox_scan_pending"] = inbox_scan_pending
            payload["peer_sync_pending"] = peer_sync_pending
            status = 200
        except SnapshotConflict as exc:
            payload = {"error": str(exc)}
            status = 409
        except (ValueError, TypeError):
            payload = {"error": "Invalid Requests parameters."}
            status = 400
        except Exception:  # noqa: BLE001
            payload = {"error": "Could not load Requests from Unibase."}
            status = 503
        self.send_body(status, "application/json; charset=utf-8", json.dumps(payload).encode("utf-8"))

    def serve_archives(self) -> None:
        if not self.unibase_path:
            self.send_json(503, {"error": "Unibase is not configured."})
            return
        database = Unibase(self.unibase_path, migrate=False)
        archives = LocalArchives(database, host_id=self.host_id, blocking=False)
        try:
            try:
                if database.active_operation():
                    raise OperationConflict("A Unibase operation is already running")
                snapshot = archives.inventory(reconcile=False)
                entries = [_public_archive_entry(entry) for entry in snapshot["archives"]]
                payload = {
                    **snapshot,
                    "archives": entries,
                    "busy": False,
                    "active_operation": None,
                    "usage_scope": VERIFICATION_SCOPE,
                }
            except OperationConflict:
                summary = archives.summary()
                payload = {
                    **summary,
                    "archives": [],
                    "busy": True,
                    "active_operation": database.active_operation(),
                    "usage_scope": VERIFICATION_SCOPE,
                }
            self.send_json(200, payload)
        except ArchiveError as exc:
            self.send_json(400, {"error": _public_archive_error(exc)})
        except Exception:
            self.send_json(503, {"error": "Could not read the local archives."})

    def archive_request(self, action: str) -> None:
        if not self.unibase_path:
            self.send_json(503, {"error": "Unibase is not configured."})
            return
        try:
            payload = self.read_json_body(allow_empty=action == "create")
            database = Unibase(self.unibase_path, migrate=False)
            if action == "create":
                if set(payload) - {"before"}:
                    raise ValueError("Unexpected archive create fields")
                before = payload.get("before")
                if "before" in payload:
                    if not isinstance(before, str):
                        raise ArchiveError("Archive cutoff must be a valid YYYY-MM-DD date")
                    parse_archive_cutoff(before)
                with _advisory_unibase_write_lock(self.unibase_path, blocking=False):
                    operation_id = database.create_operation("archive_create", blocking=False)
                    operation = database.operation_status(operation_id)["operation"]
                try:
                    threading.Thread(
                        target=archive_create_worker,
                        args=(database, operation_id),
                        kwargs={"before": before, "host_id": self.host_id, "codex_state_db": self.db_path},
                        name=f"metermesh-archive-{operation_id}",
                        daemon=True,
                    ).start()
                except RuntimeError:
                    database.update_operation(operation_id, state="failed", error="Could not start the archive worker.")
                    raise
                self.send_json(202, {"operation": operation})
                return

            required = {"archive_id", "enabled"} if action == "toggle" else {"archive_id"}
            if set(payload) != required:
                raise ValueError("Unexpected archive request fields")
            archive_id = validate_archive_id(payload["archive_id"])
            if action == "toggle" and not isinstance(payload["enabled"], bool):
                raise ValueError("Archive enabled value must be boolean")
            archives = LocalArchives(database, host_id=self.host_id, codex_state_db=self.db_path, blocking=False)
            if action == "verify":
                result = _public_archive_entry(archives.verify(archive_id, include_entry=True))
            elif action == "toggle":
                entry = archives.set_enabled(archive_id, payload["enabled"], include_entry=True)
                result = {**_public_archive_entry(entry), "retired_files_without_coverage": entry["retired_files_without_coverage"]}
            elif action == "retire-codex":
                retired = archives.retire_codex(archive_id)
                result = {key: retired[key] for key in ("archive_id", "retired_codex_files", "usage_scope")}
            else:
                result = archives.delete(archive_id)
            _invalidate_federated_response_caches()
            self.send_json(200, result)
        except OperationConflict as exc:
            self.send_json(409, {"error": _public_archive_error(exc)})
        except ArchiveError as exc:
            self.send_json(400, {"error": _public_archive_error(exc)})
        except ValueError:
            self.send_json(400, {"error": "Invalid archive payload."})
        except Exception:
            self.send_json(503, {"error": "Could not complete the local archive operation."})

    def serve_settings(self) -> None:
        if not self.unibase_path:
            self.send_json(503, {"error": "Unibase is not configured."})
            return
        try:
            refresh_running = source_refresh_running()
            database = Unibase(self.unibase_path, migrate=not refresh_running)
            if not refresh_running and not database.active_operation():
                discovery_started_at = time.perf_counter()
                register_default_sources(
                    database,
                    codex_root=self.db_path.parent,
                    claude_projects_path=self.claude_projects_path,
                    opencode_root=self.opencode_db_path.parent,
                    antigravity_root=self.antigravity_dir_path,
                    zcode_root=self.zcode_db_path.parent,
                    cliproxy_root=self.cliproxy_db_path.parent,
                )
                print(
                    f"[MeterMesh timing] settings source discovery: "
                    f"{(time.perf_counter() - discovery_started_at) * 1000:.0f} ms",
                    flush=True,
                )
            else:
                print("[MeterMesh timing] settings source discovery skipped: Unibase is busy", flush=True)
            self.send_json(200, settings_payload(
                self.unibase_path,
                sync_dirs=self.sync_dirs,
                local_host_id=self.host_id,
                peers_file=self.peers_file,
                explicit_peers_file=self.explicit_peers_file,
            ))
        except Exception as exc:  # noqa: BLE001
            print(f"[MeterMesh timing] settings failed: {exc.__class__.__name__}: {exc}", flush=True)
            self.send_json(503, {"error": "Could not load MeterMesh settings."})

    def apply_settings_request(self) -> None:
        if not self.unibase_path:
            self.send_json(503, {"error": "Unibase is not configured."})
            return
        try:
            payload = self.read_json_body()
            required = {
                "revision",
                "merge_models_across_providers",
                "non_working_weekdays",
                "sources",
                "models",
            }
            if set(payload) - {"historical_pricing", "exclude_cliproxy_from_all"} != required:
                raise ValueError("Unexpected settings fields")
            if (
                not isinstance(payload["revision"], int)
                or not isinstance(payload["merge_models_across_providers"], bool)
                or ("historical_pricing" in payload and not isinstance(payload["historical_pricing"], bool))
                or ("exclude_cliproxy_from_all" in payload and not isinstance(payload["exclude_cliproxy_from_all"], bool))
                or not isinstance(payload["non_working_weekdays"], list)
                or not isinstance(payload["sources"], list)
                or not isinstance(payload["models"], list)
                or not all(
                    isinstance(item, dict) and set(item) == {"source_id", "enabled"}
                    for item in payload["sources"]
                )
                or not all(
                    isinstance(item, dict) and set(item) == {"model", "enabled"}
                    for item in payload["models"]
                )
            ):
                raise ValueError("Invalid settings fields")
            database = Unibase(self.unibase_path)
            applied = database.apply_settings(
                payload["revision"],
                payload["merge_models_across_providers"],
                payload["sources"],
                payload["models"],
                payload["non_working_weekdays"],
                historical_pricing=payload.get("historical_pricing"),
                exclude_cliproxy_from_all=payload.get("exclude_cliproxy_from_all"),
            )
            maintenance_required = bool(applied.pop("_maintenance_required"))
            if applied["_historical_pricing_changed"] and _historical_pricing_setting(applied)[0]:
                schedule_historical_pricing_sync(self.unibase_path)
            _invalidate_federated_response_caches()
            if maintenance_required:
                schedule_enabled_sources_refresh(
                    self.unibase_path,
                    self.opencode_db_path,
                    codex_root=self.db_path.parent,
                    codex_state_db=self.db_path,
                    claude_projects_path=self.claude_projects_path,
                    antigravity_root=self.antigravity_dir_path,
                    zcode_live_db=self.zcode_db_path,
                    cliproxy_live_db=self.cliproxy_db_path,
                    reason="settings update",
                    export_dir=self.export_dir,
                    host_id=self.host_id,
                    host_name=self.host_name,
                )
            self.send_json(200, settings_payload(
                self.unibase_path,
                sync_dirs=self.sync_dirs,
                local_host_id=self.host_id,
                peers_file=self.peers_file,
                explicit_peers_file=self.explicit_peers_file,
            ))
        except (RevisionConflict, OperationConflict) as exc:
            self.send_json(409, {"error": str(exc)})
        except (ValueError, json.JSONDecodeError):
            self.send_json(400, {"error": "Invalid settings payload."})
        except Exception:
            self.send_json(503, {"error": "Could not apply MeterMesh settings."})

    def refresh_pricing_request(self) -> None:
        try:
            if self.read_json_body():
                raise ValueError("Refresh body must be empty")
        except ValueError:
            self.send_json(400, {"error": "Invalid pricing refresh payload."})
            return

        cache_path = self.unibase_path.with_name("pricing-cache.json") if self.unibase_path else None
        pricing = load_pricing(cache_path, force=True, unibase_path=self.unibase_path)
        self.send_json(200, {
            "source": pricing["source"],
            "loaded_at": pricing["loaded_at"],
            "error": pricing["error"],
            "catalog_version": pricing["catalog_version"],
            "live": pricing["source"] == "LiteLLM live" and pricing["error"] is None,
        })

    def sync_historical_pricing_request(self) -> None:
        if not self.unibase_path:
            self.send_json(503, {"error": "Unibase is not configured."})
            return
        try:
            if self.headers.get("Content-Length", "0") != "0" and self.read_json_body():
                raise ValueError("Sync body must be empty")
        except ValueError:
            self.send_json(400, {"error": "Invalid historical pricing sync payload."})
            return
        try:
            status = sync_historical_pricing_snapshots(self.unibase_path, force=True, refresh_live=True)
        except (OSError, sqlite3.Error, OperationConflict):
            self.send_json(503, {"error": "Could not sync historical pricing."})
            return
        self.send_json(200, status)

    def refresh_sources_request(self) -> None:
        if not self.unibase_path:
            self.send_json(503, {"error": "Unibase is not configured."})
            return
        try:
            payload = self.read_json_body()
            if payload:
                raise ValueError("Refresh body must be empty")
            # Always trigger coalesced background inbox scan and async HTTP peer pulls
            # on explicit Refresh without blocking local refresh or read endpoints.
            peer_mgr = _peer_manager_for_handler(
                self.unibase_path,
                peers_file=self.peers_file,
                explicit_peers_file=self.explicit_peers_file,
                local_host_id=self.host_id,
            )
            with suppress(Exception):
                peer_mgr.trigger_refresh(reload=True, start_scheduler_if_active=True)
            with suppress(Exception):
                schedule_inbox_sync(
                    self.unibase_path,
                    sync_dirs=self.sync_dirs,
                    local_host_id=self.host_id,
                    excluded_host_ids_fn=peer_mgr.configured_enabled_host_ids,
                )
            peer_status = peer_mgr.status_snapshot()
            database = Unibase(self.unibase_path)
            active_operation = database.active_operation()
            if active_operation:
                self.send_json(409, {
                    "error": "A Unibase operation is already running",
                    "operation": active_operation,
                    "source_sync": source_refresh_status(),
                    "peer_sync": peer_status,
                })
                return
            if database.settings()["state"] == "reset_empty":
                raise OperationConflict("Unibase is empty; use Reset to rebuild it")
            scheduled = schedule_enabled_sources_refresh(
                self.unibase_path,
                self.opencode_db_path,
                codex_root=self.db_path.parent,
                codex_state_db=self.db_path,
                claude_projects_path=self.claude_projects_path,
                antigravity_root=self.antigravity_dir_path,
                zcode_live_db=self.zcode_db_path,
                cliproxy_live_db=self.cliproxy_db_path,
                reason="manual incremental refresh",
                export_dir=self.export_dir,
                host_id=self.host_id,
                host_name=self.host_name,
            )
            if not scheduled:
                self.send_json(409, {
                    "error": "A source refresh is already running",
                    "source_sync": source_refresh_status(),
                    "peer_sync": peer_status,
                })
                return
            self.send_json(202, {**source_refresh_status(), "peer_sync": peer_status})
        except OperationConflict as exc:
            self.send_json(409, {"error": str(exc)})
        except (ValueError, json.JSONDecodeError):
            self.send_json(400, {"error": "Invalid refresh payload."})
        except Exception:
            self.send_json(503, {"error": "Could not refresh sources."})

    def reset_unibase_request(self) -> None:
        if not self.unibase_path:
            self.send_json(503, {"error": "Unibase is not configured."})
            return
        try:
            payload = self.read_json_body()
            if payload != {"confirmation": "RESET UNIBASE"}:
                raise ValueError("Invalid reset confirmation")
            operation_id = Unibase(self.unibase_path).create_operation("reset")
            threading.Thread(
                target=reset_worker,
                args=(self.unibase_path, operation_id, self.opencode_db_path, self.db_path),
                kwargs={"zcode_live_db": self.zcode_db_path, "cliproxy_live_db": self.cliproxy_db_path, "host_id": self.host_id},
                name=f"metermesh-reset-{operation_id}",
                daemon=True,
            ).start()
            self.send_json(202, {"operation_id": operation_id})
        except OperationConflict as exc:
            self.send_json(409, {"error": str(exc)})
        except (ValueError, json.JSONDecodeError):
            self.send_json(400, {"error": "Type RESET UNIBASE to confirm."})
        except Exception:
            self.send_json(503, {"error": "Could not reset Unibase."})

    def resync_unibase_request(self) -> None:
        if not self.unibase_path:
            self.send_json(503, {"error": "Unibase is not configured."})
            return
        try:
            payload = self.read_json_body()
            if payload:
                raise ValueError("Resync body must be empty")
            database = Unibase(self.unibase_path)
            if database.settings()["state"] == "reset_empty":
                raise OperationConflict("Unibase is empty; use Reset to rebuild it")
            operation_id = database.create_operation("resync")
            threading.Thread(
                target=resync_worker,
                args=(self.unibase_path, operation_id, self.opencode_db_path, self.db_path),
                kwargs={"zcode_live_db": self.zcode_db_path, "cliproxy_live_db": self.cliproxy_db_path, "host_id": self.host_id},
                name=f"metermesh-resync-{operation_id}",
                daemon=True,
            ).start()
            self.send_json(202, {"operation_id": operation_id})
        except OperationConflict as exc:
            self.send_json(409, {"error": str(exc)})
        except (ValueError, json.JSONDecodeError):
            self.send_json(400, {"error": "Invalid resync payload."})
        except Exception:
            self.send_json(503, {"error": "Could not start Resync."})

    def forget_host_request(self) -> None:
        if not self.unibase_path:
            self.send_json(503, {"error": "Unibase is not configured."})
            return
        try:
            payload = self.read_json_body()
            if set(payload) != {"host_id", "confirmation"}:
                raise ValueError("Invalid forget host payload")
            result = forget_remote_host(
                self.unibase_path,
                str(payload["host_id"]),
                str(payload["confirmation"]),
            )
            peer_mgr = _peer_manager_for_handler(
                self.unibase_path,
                peers_file=self.peers_file,
                explicit_peers_file=self.explicit_peers_file,
                local_host_id=self.host_id,
            )
            configured_peer = peer_mgr.is_peer_configured(str(result["host_id"]), enabled_only=True)
            result["configured_peer"] = configured_peer
            if configured_peer:
                result["warning"] = (
                    "Host is still enabled in peers.json; HTTP pulls are paused while forgotten. "
                    "Remove it from peers.json or unforget it to resume."
                )
            _invalidate_federated_response_caches()
            self.send_json(200, result)
        except (ValueError, SnapshotValidationError, json.JSONDecodeError) as exc:
            self.send_json(400, {"error": sanitize_error(exc) or "Invalid forget host request."})
        except Exception:
            self.send_json(503, {"error": "Could not forget cached remote host."})

    def unforget_host_request(self) -> None:
        if not self.unibase_path:
            self.send_json(503, {"error": "Unibase is not configured."})
            return
        try:
            payload = self.read_json_body()
            if set(payload) != {"host_id"}:
                raise ValueError("Invalid unforget host payload")
            result = unforget_remote_host(
                self.unibase_path,
                payload["host_id"],
            )
            _invalidate_federated_response_caches()
            peer_mgr = _peer_manager_for_handler(
                self.unibase_path,
                peers_file=self.peers_file,
                explicit_peers_file=self.explicit_peers_file,
                local_host_id=self.host_id,
            )
            triggered: list[str] = []
            with suppress(Exception):
                triggered = peer_mgr.trigger_refresh(
                    host_ids={str(result["host_id"])},
                    reload=True,
                    start_scheduler_if_active=True,
                )
            with suppress(Exception):
                schedule_inbox_sync(
                    self.unibase_path,
                    sync_dirs=self.sync_dirs,
                    local_host_id=self.host_id,
                    excluded_host_ids_fn=peer_mgr.configured_enabled_host_ids,
                )
            result["peer_sync_triggered"] = bool(triggered)
            self.send_json(200, result)
        except (ValueError, SnapshotValidationError, json.JSONDecodeError) as exc:
            self.send_json(400, {"error": sanitize_error(exc) or "Invalid unforget host request."})
        except Exception:
            self.send_json(503, {"error": "Could not restore forgotten remote host."})

    def serve_unibase_status(self, query_string: str) -> None:
        if not self.unibase_path:
            self.send_json(503, {"error": "Unibase is not configured."})
            return
        query = parse_qs(query_string)
        try:
            database = Unibase(self.unibase_path, migrate=False)
            provider = normalize_provider(query.get("provider", ["all"])[0])
            requested_host = normalize_host_scope(query.get("host", ["all"])[0])
            resolved_local_id = resolve_local_host_id(self.unibase_path, cli_value=self.host_id)
            status = database.operation_status(query.get("operation_id", [None])[0])
            operation = status["operation"]
            if operation and operation["kind"] == "archive_create" and operation["state"] == "succeeded":
                with database.connect(readonly=True) as conn:
                    row = conn.execute("select value from meta where key = ?", (ARCHIVE_CREATE_RESULT_KEY,)).fetchone()
                if row:
                    receipt = json.loads(row["value"])
                    if receipt["operation_id"] == operation["operation_id"]:
                        operation["result"] = {key: receipt["result"][key] for key in ARCHIVE_CREATE_RESULT_FIELDS}
            status["source_sync"] = source_refresh_status()
            inbox_scan_pending = is_inbox_scan_pending(self.unibase_path, sync_dirs=self.sync_dirs)
            peer_mgr = _peer_manager_for_handler(
                self.unibase_path,
                peers_file=self.peers_file,
                explicit_peers_file=self.explicit_peers_file,
                local_host_id=resolved_local_id,
            )
            peer_sync_pending = peer_mgr.is_peer_sync_pending(requested_host)
            with open_federated_connection(
                self.unibase_path,
                host=requested_host,
                sync_dirs=self.sync_dirs,
                local_host_id=resolved_local_id,
                local_display_name=self.host_name,
            ) as ctx:
                enriched_hosts, merged_issues, peer_status, forgotten_hosts = _merge_remote_peer_health(
                    self.unibase_path,
                    host_scope=ctx.host,
                    remote_hosts=[record.to_public_dict() for record in ctx.all_remotes],
                    remote_issues=_scoped_remote_issues(ctx),
                    sync_dirs=self.sync_dirs,
                    peers_file=self.peers_file,
                    explicit_peers_file=self.explicit_peers_file,
                    local_host_id=resolved_local_id,
                )
                status["host"] = ctx.host
                status["hosts"] = ctx.public_hosts()
                status["host_coverage"] = ctx.remote_coverage
                status["remote_versions"] = [list(item) for item in ctx.version_fingerprint]
                status["all_remote_versions"] = [[r.host_id, r.version] for r in ctx.all_remotes]
                status["remote_hosts"] = enriched_hosts
                status["remote_issues"] = merged_issues
                status["inbox_scan_pending"] = inbox_scan_pending
                status["peer_sync_pending"] = peer_sync_pending
                status["forgotten_hosts"] = forgotten_hosts
                status["peer_sync"] = peer_status
                if ctx.includes_local:
                    status["fresh_at"] = unibase_freshness(database, provider)
                elif ctx.attached_remotes:
                    remote = ctx.attached_remotes[0]
                    status["fresh_at"] = remote.source_last_indexed_at or remote.exported_at or remote.received_at
                else:
                    status["fresh_at"] = None
            self.send_json(200, status)
        except Exception:
            self.send_json(503, {"error": "Could not read Unibase operation status."})

    def log_message(self, format: str, *args: object) -> None:
        print(f"{self.address_string()} - {format % args}")


def run_check(db_path: Path) -> None:
    sample_cost, missing_model = token_cost_usd(
        {
            "model": "gpt-5.5",
            "input_tokens": 2_429_884,
            "cached_input_tokens": 40_193_280,
            "output_tokens": 195_249,
        },
        {"models": FALLBACK_PRICING, "fallback": FALLBACK_PRICING},
    )
    if missing_model or round(sample_cost, 5) != 38.10353:
        raise RuntimeError("Cost calculation check failed")

    checks = [
        ("all", None, None, False, "30d", None, None, "day"),
        ("30d", None, None, False, "90d", None, None, "day"),
        ("30d", None, None, False, "6m", None, None, "week"),
        ("30d", None, None, False, "1y", None, None, "month"),
        ("7d", None, None, False, "all", None, None, None),
        ("1d", None, None, False, "custom", "2026-01-01", "2026-01-03", "day"),
        ("1d", None, None, False, "custom", "2026-01-01", "2026-03-01", "day"),
        ("1d", None, None, False, "custom", "2026-01-01", "2026-03-31", "day"),
        ("1d", None, None, False, "custom", "2026-01-01", "2026-04-01", "week"),
        ("1d", None, None, False, "custom", "2026-01-01", "2026-05-01", "week"),
        ("1d", None, None, False, "custom", "2026-01-01", "2026-12-31", "month"),
        ("custom", "2026-01-01", "2026-01-03", False, "30d", None, None, "day"),
        ("bad-range", None, None, False, "bad-range", None, None, "day"),
        ("all", None, None, True, "30d", None, None, "day"),
    ]
    for range_name, start_day, end_day, ignore_auto_review, chart_range, chart_start, chart_end, expected_granularity in checks:
        data = load_usage(db_path, range_name, start_day, end_day, ignore_auto_review, chart_range, chart_start, chart_end)
        html_body = render_dashboard(data)
        json.dumps(data, ensure_ascii=False)
        chart = data["chart"]
        if chart["range"] not in {"all", "1y", "6m", "90d", "30d", "custom"}:
            raise RuntimeError(f"Chart range failed for range={range_name}")
        if chart["granularity"] not in {"day", "week", "month"}:
            raise RuntimeError(f"Chart granularity failed for range={range_name}")
        if expected_granularity and chart["granularity"] != expected_granularity:
            raise RuntimeError(
                f"Expected {expected_granularity} chart granularity for chart_range={chart_range}, got {chart['granularity']}"
            )
        for day_row in chart["days"]:
            model_total = sum(item["total_tokens"] for item in day_row["models"])
            if day_row["total_tokens"] != model_total:
                raise RuntimeError(f"Chart day model sum failed for range={range_name}")
        chart_model_totals = {}
        for day_row in chart["days"]:
            for item in day_row["models"]:
                chart_model_totals[item["model"]] = chart_model_totals.get(item["model"], 0) + item["total_tokens"]
        for model_row in chart["models"]:
            if model_row["total_tokens"] != chart_model_totals.get(model_row["model"], 0):
                raise RuntimeError(f"Chart model sum failed for range={range_name}")
        totals = data["totals"]
        if totals["total_tokens"] != totals["input_tokens"] + totals["output_tokens"]:
            raise RuntimeError(f"Total without cached invariant failed for range={range_name}")
        if totals["total_with_cached_tokens"] != totals["total_tokens"] + totals["cached_input_tokens"]:
            raise RuntimeError(f"Total with cached invariant failed for range={range_name}")
        for row in data["daily"]:
            if row["total_tokens"] != row["input_tokens"] + row["output_tokens"]:
                raise RuntimeError(f"Daily total without cached invariant failed for range={range_name}")
            if row["total_with_cached_tokens"] != row["total_tokens"] + row["cached_input_tokens"]:
                raise RuntimeError(f"Daily total with cached invariant failed for range={range_name}")
        for row in data["models"]:
            if row["total_tokens"] != row["input_tokens"] + row["output_tokens"]:
                raise RuntimeError(f"Model total without cached invariant failed for range={range_name}")
            if row["total_with_cached_tokens"] != row["total_tokens"] + row["cached_input_tokens"]:
                raise RuntimeError(f"Model total with cached invariant failed for range={range_name}")
        if "<!doctype html>" not in html_body:
            raise RuntimeError(f"Dashboard render failed for range={range_name}")
    print(f"Smoke check passed for {db_path}")


def bootstrap_unibase(
    unibase_path: Path,
    codex_db_path: Path,
    claude_projects_path: Path,
    opencode_db_path: Path,
    antigravity_root: Path | None = None,
    *,
    host_id: str | None = None,
    zcode_live_db: Path | None = None,
    cliproxy_live_db: Path | None = None,
) -> Unibase:
    started_at = time.perf_counter()
    database = Unibase(unibase_path)
    with _advisory_unibase_write_lock(unibase_path), OPERATION_LOCKS.acquire("maintenance"):
        database.recover_interrupted_operations()
        if (host_id or os.environ.get("METERMESH_HOST_ID")) and not _database_has_indexed_events(database):
            try:
                resolve_local_host_id(unibase_path, cli_value=host_id, require_persist=False, bind_explicit=True)
            except SnapshotValidationError as exc:
                raise ArchiveHostMismatch(str(exc)) from exc
        register_default_sources(
            database,
            codex_root=codex_db_path.parent,
            claude_projects_path=claude_projects_path,
            opencode_root=opencode_db_path.parent,
            antigravity_root=antigravity_root,
            zcode_root=(zcode_live_db or resolve_zcode_db()).parent,
            cliproxy_root=(cliproxy_live_db or resolve_cliproxy_db()).parent,
        )
        if database.settings()["state"] != "reset_empty":
            try:
                sync_archives(database, host_id=host_id, force=True)
            except ArchiveHostMismatch:
                raise
            except (ArchiveError, OSError) as exc:
                print(f"Local archive warning: {sanitize_error(exc)}", flush=True)
    if database.settings()["state"] == "reset_empty":
        print(
            f"[MeterMesh timing] Unibase bootstrap: {(time.perf_counter() - started_at) * 1000:.0f} ms; "
            "state=reset_empty",
            flush=True,
        )
        return database
    print(
        f"[MeterMesh timing] Unibase bootstrap: {(time.perf_counter() - started_at) * 1000:.0f} ms; "
        "imports=deferred",
        flush=True,
    )
    return database


def run_export_cli(argv: list[str] | None = None) -> None:
    import contextlib

    parser = argparse.ArgumentParser(
        prog="dashboard_api.py export",
        description="Export this host's committed MeterMesh active_events snapshot (.mm.sqlite).",
    )
    parser.add_argument(
        "output",
        help="Destination .mm.sqlite file path, or '-' to stream binary SQLite to stdout.",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Refresh local enabled sources into Unibase before exporting.",
    )
    parser.add_argument("--unibase-db", type=Path, default=resolve_unibase_path())
    parser.add_argument("--db", type=Path, default=Path(os.environ.get("CODEX_USAGE_DB", DEFAULT_DB)))
    parser.add_argument(
        "--claude-projects",
        type=Path,
        default=Path(os.environ.get("CLAUDE_PROJECTS_DIR", DEFAULT_CLAUDE_PROJECTS)),
    )
    parser.add_argument("--opencode-db", type=Path, default=resolve_opencode_db())
    parser.add_argument("--zcode-db", type=Path, default=resolve_zcode_db())
    parser.add_argument("--cliproxy-db", type=Path, default=resolve_cliproxy_db())
    parser.add_argument("--antigravity-dir", type=Path, default=resolve_antigravity_dir())
    parser.add_argument("--host-id", default=None)
    parser.add_argument("--host-name", default=None)
    parser.add_argument(
        "--meta-out",
        type=Path,
        default=None,
        help="Optional path to write JSON export metadata (including transactional source_generation).",
    )
    args = parser.parse_args(argv)

    unibase_path = args.unibase_db.expanduser()
    to_stdout = args.output == "-"
    log_stream = sys.stderr if to_stdout else sys.stdout

    def _guard_protected_db_target(target_path: Path, *, target_label: str) -> None:
        if target_path.is_symlink():
            raise ValueError(f"{target_label} must not be a symlink")
        protected_dbs = (
            ("Unibase database", unibase_path),
            ("Codex database", args.db.expanduser()),
            ("OpenCode database", args.opencode_db.expanduser()),
            ("ZCode database", args.zcode_db.expanduser()),
            ("CLIProxy database", args.cliproxy_db.expanduser()),
        )
        dst_resolved = target_path.expanduser().resolve(strict=False)
        dst_norm = os.path.normcase(str(dst_resolved)).casefold()
        for db_label, db_path in protected_dbs:
            src_resolved = db_path.expanduser().resolve(strict=False)
            forbidden = {
                os.path.normcase(str(src_resolved)).casefold(),
                os.path.normcase(str(src_resolved) + "-wal").casefold(),
                os.path.normcase(str(src_resolved) + "-shm").casefold(),
                os.path.normcase(str(src_resolved) + "-journal").casefold(),
            }
            if dst_norm in forbidden:
                raise ValueError(
                    f"{target_label} must not overwrite the configured {db_label} or its SQLite sidecars"
                )
            for candidate in (
                db_path,
                Path(str(db_path) + "-wal"),
                Path(str(db_path) + "-shm"),
                Path(str(db_path) + "-journal"),
            ):
                try:
                    if target_path.exists() and candidate.exists() and os.path.samefile(candidate, target_path):
                        raise ValueError(
                            f"{target_label} must not overwrite the configured {db_label} or its SQLite sidecars"
                        )
                except OSError:
                    pass

    def _guard_meta_vs_output(meta_target: Path, snap_target: Path) -> None:
        output_resolved = snap_target.expanduser().resolve(strict=False)
        meta_resolved = meta_target.expanduser().resolve(strict=False)
        if os.path.normcase(str(meta_resolved)).casefold() in {
            os.path.normcase(str(output_resolved)).casefold(),
            os.path.normcase(str(output_resolved) + "-wal").casefold(),
            os.path.normcase(str(output_resolved) + "-shm").casefold(),
            os.path.normcase(str(output_resolved) + "-journal").casefold(),
        }:
            raise ValueError("--meta-out path must not overwrite the snapshot output path")
        for candidate in (
            snap_target,
            Path(str(snap_target) + "-wal"),
            Path(str(snap_target) + "-shm"),
            Path(str(snap_target) + "-journal"),
        ):
            try:
                if meta_target.exists() and candidate.exists() and os.path.samefile(meta_target, candidate):
                    raise ValueError("--meta-out path must not overwrite the snapshot output path")
            except OSError:
                pass

    output_path: Path | None = None
    if not to_stdout:
        try:
            output_path = Path(args.output).expanduser()
        except (RuntimeError, ValueError, OSError):
            print("Export aborted: invalid output path", file=sys.stderr, flush=True)
            sys.exit(1)
        try:
            _check_not_source_db_target(unibase_path, output_path)
            _guard_protected_db_target(output_path, target_label="Export output path")
        except ValueError as exc:
            print(f"Export aborted: {sanitize_error(exc)}", file=sys.stderr, flush=True)
            sys.exit(1)

    meta_out_path: Path | None = None
    if args.meta_out is not None:
        try:
            meta_out_path = Path(args.meta_out).expanduser()
        except (RuntimeError, ValueError, OSError):
            print("Export aborted: invalid --meta-out path", file=sys.stderr, flush=True)
            sys.exit(1)
        try:
            _check_not_source_db_target(unibase_path, meta_out_path)
            _guard_protected_db_target(meta_out_path, target_label="--meta-out path")
            if output_path is not None:
                _guard_meta_vs_output(meta_out_path, output_path)
        except ValueError as exc:
            print(f"Export aborted: {sanitize_error(exc)}", file=sys.stderr, flush=True)
            sys.exit(1)

    with contextlib.redirect_stdout(log_stream):
        if args.refresh:
            # Never call bootstrap_unibase()/recover_interrupted_operations() here:
            # a live dashboard process may own a running Reset or Resync.
            database = Unibase(unibase_path)
            if database.active_operation():
                print(
                    "Export refresh aborted: a Unibase operation is currently running",
                    file=sys.stderr,
                    flush=True,
                )
                sys.exit(1)
            try:
                refresh_enabled_sources(
                    unibase_path,
                    args.opencode_db.expanduser(),
                    codex_root=args.db.expanduser().parent,
                    codex_state_db=args.db.expanduser(),
                    claude_projects_path=args.claude_projects.expanduser(),
                    antigravity_root=args.antigravity_dir.expanduser(),
                    zcode_live_db=args.zcode_db.expanduser(),
                    cliproxy_live_db=args.cliproxy_db.expanduser(),
                    host_id=args.host_id,
                    nonblocking_lock=True,
                )
            except OperationConflict as exc:
                print(f"Export refresh aborted: {sanitize_error(exc)}", file=sys.stderr, flush=True)
                sys.exit(1)
        elif not unibase_path.is_file():
            print(
                f"Export aborted: Unibase database not found at {unibase_path}. "
                "Pass --refresh to initialize and index local sources first.",
                file=sys.stderr,
                flush=True,
            )
            sys.exit(1)

    # Re-run target guards after --refresh so newly created DB files on case-insensitive
    # filesystems (e.g. macOS APFS) are caught via os.path.samefile before any write.
    if output_path is not None:
        try:
            _check_not_source_db_target(unibase_path, output_path)
            _guard_protected_db_target(output_path, target_label="Export output path")
        except ValueError as exc:
            print(f"Export aborted: {sanitize_error(exc)}", file=sys.stderr, flush=True)
            sys.exit(1)

    meta = export_host_snapshot(
        unibase_path,
        None if to_stdout else output_path,
        host_id=args.host_id,
        display_name=args.host_name,
        to_stdout=to_stdout,
    )
    if meta_out_path is not None:
        try:
            _check_not_source_db_target(unibase_path, meta_out_path)
            _guard_protected_db_target(meta_out_path, target_label="--meta-out path")
            if output_path is not None:
                _guard_meta_vs_output(meta_out_path, output_path)
        except ValueError as exc:
            print(f"Export aborted: {sanitize_error(exc)}", file=sys.stderr, flush=True)
            sys.exit(1)
        meta_out_path.parent.mkdir(parents=True, exist_ok=True)
        meta_payload = {
            "host_id": meta["host_id"],
            "event_count": meta["event_count"],
            "source_generation": list(meta["source_generation"]) if meta.get("source_generation") is not None else None,
        }
        tmp_meta = meta_out_path.with_name(f".{meta_out_path.name}.{os.getpid()}.tmp")
        fd = os.open(tmp_meta, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(meta_payload, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_meta, meta_out_path)
        finally:
            if tmp_meta.exists():
                with suppress(OSError):
                    tmp_meta.unlink()
    print(
        f"Exported host snapshot {meta['host_id']} ({meta['display_name']}): "
        f"{meta['event_count']} active events",
        file=log_stream,
        flush=True,
    )


def run_unforget_cli(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="dashboard_api.py unforget",
        description="Restore a previously forgotten remote host so inbox scans or HTTP peer pulls can sync it again.",
    )
    parser.add_argument("host_id", help="Remote host_id to restore from ignored_hosts.json.")
    parser.add_argument("--unibase-db", type=Path, default=resolve_unibase_path())
    args = parser.parse_args(argv)
    try:
        result = unforget_remote_host(args.unibase_db.expanduser(), args.host_id)
    except SnapshotValidationError as exc:
        print(f"Unforget failed: {sanitize_error(exc)}", file=sys.stderr, flush=True)
        sys.exit(1)
    if result["was_forgotten"]:
        print(f"Restored forgotten remote host: {result['host_id']}", flush=True)
    else:
        print(f"Remote host {result['host_id']} was not forgotten.", flush=True)


def main() -> None:
    global PRICING_DISK_CACHE_PATH

    if sys.argv[1:2] == ["archive"]:
        run_archive_cli(sys.argv[2:])
        return
    if sys.argv[1:2] == ["export"]:
        run_export_cli(sys.argv[2:])
        return
    if sys.argv[1:2] == ["unforget"]:
        run_unforget_cli(sys.argv[2:])
        return

    parser = argparse.ArgumentParser(description="Serve the local MeterMesh usage dashboard.")
    parser.add_argument("--db", type=Path, default=Path(os.environ.get("CODEX_USAGE_DB", DEFAULT_DB)))
    parser.add_argument(
        "--claude-projects",
        type=Path,
        default=Path(os.environ.get("CLAUDE_PROJECTS_DIR", DEFAULT_CLAUDE_PROJECTS)),
    )
    parser.add_argument(
        "--claude-db",
        type=Path,
        default=Path(os.environ.get("CLAUDE_USAGE_DB", DEFAULT_CLAUDE_DB)),
    )
    parser.add_argument("--opencode-db", type=Path, default=resolve_opencode_db())
    parser.add_argument("--zcode-db", type=Path, default=resolve_zcode_db())
    parser.add_argument("--cliproxy-db", type=Path, default=resolve_cliproxy_db())
    parser.add_argument("--antigravity-dir", type=Path, default=resolve_antigravity_dir())
    parser.add_argument("--unibase-db", type=Path, default=resolve_unibase_path())
    parser.add_argument(
        "--sync-dir",
        action="append",
        type=Path,
        default=[],
        help="Read-only inbox/sync directory scanned for remote *.mm.sqlite snapshots (repeatable).",
    )
    parser.add_argument(
        "--export-dir",
        type=Path,
        default=None,
        help="Opt-in directory where this host atomically exports its own snapshot after local refresh.",
    )
    parser.add_argument(
        "--peers-file",
        type=Path,
        default=None,
        help="Opt-in owner-only (0600) peers.json file for live pull-based HTTP(S) remote host sync.",
    )
    parser.add_argument("--host-id", default=None, help="Explicit opaque host ID for local snapshot exports.")
    parser.add_argument("--host-name", default=None, help="Display name for this host.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--check", action="store_true", help="Render all ranges once and exit.")
    args = parser.parse_args()
    try:
        loopback_host = args.host == "localhost" or ipaddress.ip_address(args.host).is_loopback
    except ValueError:
        loopback_host = False
    if not loopback_host and not parse_bool_flag(os.environ.get("METERMESH_ALLOW_REMOTE")):
        parser.error("MeterMesh only binds to loopback by default; set METERMESH_ALLOW_REMOTE=1 to allow remote access")

    DashboardHandler.db_path = args.db.expanduser()
    DashboardHandler.claude_projects_path = args.claude_projects.expanduser()
    DashboardHandler.claude_db_path = args.claude_db.expanduser()
    DashboardHandler.opencode_db_path = args.opencode_db.expanduser()
    DashboardHandler.zcode_db_path = args.zcode_db.expanduser()
    DashboardHandler.cliproxy_db_path = args.cliproxy_db.expanduser()
    DashboardHandler.antigravity_dir_path = args.antigravity_dir.expanduser()
    DashboardHandler.unibase_path = args.unibase_db.expanduser()
    DashboardHandler.sync_dirs = resolve_sync_dirs(args.sync_dir)
    DashboardHandler.export_dir = resolve_export_dir(args.export_dir)
    DashboardHandler.peers_file, DashboardHandler.explicit_peers_file = resolve_peers_file(
        DashboardHandler.unibase_path, cli_value=args.peers_file
    )
    DashboardHandler.host_id = args.host_id
    DashboardHandler.host_name = args.host_name
    if "--claude-db" in os.sys.argv or os.environ.get("CLAUDE_USAGE_DB"):
        warnings.warn("--claude-db is retained for compatibility but MeterMesh stores Claude usage in Unibase", stacklevel=1)
    if args.check:
        run_check(DashboardHandler.db_path)
        return

    bootstrap_unibase(
        DashboardHandler.unibase_path,
        DashboardHandler.db_path,
        DashboardHandler.claude_projects_path,
        DashboardHandler.opencode_db_path,
        antigravity_root=DashboardHandler.antigravity_dir_path,
        host_id=DashboardHandler.host_id,
        zcode_live_db=DashboardHandler.zcode_db_path,
        cliproxy_live_db=DashboardHandler.cliproxy_db_path,
    )
    PRICING_DISK_CACHE_PATH = DashboardHandler.unibase_path.parent / "pricing-cache.json"
    server = ThreadingHTTPServer((args.host, args.port), DashboardHandler)
    schedule_historical_pricing_sync(DashboardHandler.unibase_path)
    print(f"MeterMesh: http://{args.host}:{args.port}")
    print(f"Unibase: {DashboardHandler.unibase_path}")
    print(f"Codex source: {DashboardHandler.db_path}")
    print(f"Claude source: {DashboardHandler.claude_projects_path}")
    print(f"OpenCode source: {DashboardHandler.opencode_db_path}")
    print(f"Antigravity source: {DashboardHandler.antigravity_dir_path}")
    print(f"ZCode source: {DashboardHandler.zcode_db_path}")
    print(f"CLIProxy source: {DashboardHandler.cliproxy_db_path}")
    if DashboardHandler.sync_dirs:
        print(f"Sync dirs: {', '.join(str(p) for p in DashboardHandler.sync_dirs)}")
    if DashboardHandler.export_dir:
        print(f"Auto-export dir: {DashboardHandler.export_dir}")
    peer_mgr = _peer_manager_for_handler(
        DashboardHandler.unibase_path,
        peers_file=DashboardHandler.peers_file,
        explicit_peers_file=DashboardHandler.explicit_peers_file,
        local_host_id=DashboardHandler.host_id,
    )
    try:
        if peer_mgr.reload_config(force=True):
            print("HTTP peers config: enabled")
    except Exception as exc:  # noqa: BLE001
        print(f"HTTP peers config warning: {sanitize_error(exc) or 'could not load peers config'}")
    schedule_enabled_sources_refresh(
        DashboardHandler.unibase_path,
        DashboardHandler.opencode_db_path,
        codex_root=DashboardHandler.db_path.parent,
        codex_state_db=DashboardHandler.db_path,
        claude_projects_path=DashboardHandler.claude_projects_path,
        antigravity_root=DashboardHandler.antigravity_dir_path,
        zcode_live_db=DashboardHandler.zcode_db_path,
        cliproxy_live_db=DashboardHandler.cliproxy_db_path,
        reason="startup",
        export_dir=DashboardHandler.export_dir,
        sync_dirs=DashboardHandler.sync_dirs,
        host_id=DashboardHandler.host_id,
        host_name=DashboardHandler.host_name,
        excluded_inbox_host_ids_fn=peer_mgr.configured_enabled_host_ids,
    )
    start_source_refresh_scheduler(
        DashboardHandler.unibase_path,
        DashboardHandler.opencode_db_path,
        codex_root=DashboardHandler.db_path.parent,
        codex_state_db=DashboardHandler.db_path,
        claude_projects_path=DashboardHandler.claude_projects_path,
        antigravity_root=DashboardHandler.antigravity_dir_path,
        zcode_live_db=DashboardHandler.zcode_db_path,
        cliproxy_live_db=DashboardHandler.cliproxy_db_path,
        export_dir=DashboardHandler.export_dir,
        sync_dirs=DashboardHandler.sync_dirs,
        host_id=DashboardHandler.host_id,
        host_name=DashboardHandler.host_name,
        excluded_inbox_host_ids_fn=peer_mgr.configured_enabled_host_ids,
        peer_manager=peer_mgr,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nMeterMesh stopped")


if __name__ == "__main__":
    main()
