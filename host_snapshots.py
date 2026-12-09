"""Host snapshot export, private immutable cache, and read-side SQLite federation.

Keeps local Unibase write-path and SCHEMA_VERSION untouched. Each MeterMesh
installation exports a standalone, non-WAL SQLite snapshot (.mm.sqlite) from one
committed read transaction over main.active_events, containing only host_meta
and active_events. Viewing instances copy incoming snapshots from read-only
inbox/sync directories into a private (0700/0600) immutable local cache,
validate each copy strictly, and query local + remote hosts read-only via
ATTACH DATABASE and a query-level WITH ... UNION ALL CTE.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import errno
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import socket
import sqlite3
import stat
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Iterator

from unibase import (
    ClosingConnection,
    PROVIDERS,
    parse_iso_timestamp,
    safe_display_label,
    sanitize_error,
    utc_now,
)
from usage_history import parse_historical_pricing_override

try:
    APP_VERSION = json.loads(Path(__file__).with_name("package.json").read_text(encoding="utf-8"))["version"]
    if not isinstance(APP_VERSION, str) or not APP_VERSION:
        raise ValueError("Invalid package version")
except (OSError, ValueError, KeyError, TypeError):
    APP_VERSION = "unknown"
SNAPSHOT_FORMAT_VERSION = 1
SNAPSHOT_SUFFIX = ".mm.sqlite"
MAX_SNAPSHOT_BYTES = 128 * 1024 * 1024
MAX_SNAPSHOT_EVENTS = 2_000_000
MAX_EVENT_TOKENS = 1_000_000_000_000  # 1 trillion tokens per event
MAX_SNAPSHOT_TOTAL_TOKENS = 100_000_000_000_000  # 100 trillion per snapshot (safe across 8+ hosts)
MAX_EVENT_COST_USD = 1_000_000.0
INBOX_SCAN_INTERVAL_SECONDS = 15.0
DEFAULT_MAX_ATTACHED_REMOTES = 8
RETAINED_VERSIONS_PER_HOST = 2
EXPORT_BATCH_SIZE = 2000
STREAM_CHUNK_BYTES = 64 * 1024
MIN_OCCURRED_AT = 0
MAX_OCCURRED_AT = 4102444800  # 2100-01-01T00:00:00Z
HOST_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")  # 2-64 chars
RESERVED_HOST_IDS = frozenset({"all", "local"})
VALID_COST_KINDS = frozenset({"recorded", "estimated", "unavailable"})
VIRTUAL_TABLE_RE = re.compile(r"^\s*create\s+virtual\s+table\b", re.IGNORECASE)
ISO_TS_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})?$"
)
LOCAL_PATH_PREFIX_RE = re.compile(r"^(?:/|~[/\\]|\.\.?[/\\]|[A-Za-z]:[/\\]|\\\\)")

HOST_META_COLUMNS = (
    "format_version",
    "host_id",
    "display_name",
    "exported_at",
    "source_last_indexed_at",
    "app_version",
    "event_count",
)

ACTIVE_EVENT_COLUMNS = (
    "canonical_event_id",
    "event_variant_id",
    "generation",
    "provider",
    "event_key",
    "stream_key",
    "timestamp_utc",
    "occurred_at",
    "model",
    "native_provider_id",
    "semantics",
    "classification",
    "input_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "cache_write_1h_tokens",
    "output_tokens",
    "reasoning_tokens",
    "cost_usd",
    "cost_kind",
    "failed",
)

SNAPSHOT_SCHEMA_SQL = """
create table host_meta (
    format_version integer not null,
    host_id text not null,
    display_name text not null,
    exported_at text not null,
    source_last_indexed_at text,
    app_version text not null,
    event_count integer not null
);

create table active_events (
    canonical_event_id integer primary key,
    event_variant_id integer not null,
    generation integer not null,
    provider text not null,
    event_key text not null,
    stream_key text not null,
    timestamp_utc text not null,
    occurred_at integer not null,
    model text not null,
    native_provider_id text,
    semantics text not null,
    classification text not null,
    input_tokens integer not null,
    cache_read_tokens integer not null,
    cache_write_tokens integer not null,
    cache_write_1h_tokens integer not null,
    output_tokens integer not null,
    reasoning_tokens integer not null,
    cost_usd real,
    cost_kind text not null,
    failed integer not null
);

create index active_events_provider_time
    on active_events(provider, occurred_at desc, canonical_event_id desc);
create index active_events_time
    on active_events(occurred_at desc, canonical_event_id desc);
"""

EXPECTED_SNAPSHOT_TABLES = frozenset({"host_meta", "active_events"})
EXPECTED_SNAPSHOT_INDEX_COLUMNS = {
    "active_events_provider_time": ("provider", "occurred_at", "canonical_event_id"),
    "active_events_time": ("occurred_at", "canonical_event_id"),
}
EXPECTED_HOST_META_SPEC = (
    ("format_version", "integer", 1, 0),
    ("host_id", "text", 1, 0),
    ("display_name", "text", 1, 0),
    ("exported_at", "text", 1, 0),
    ("source_last_indexed_at", "text", 0, 0),
    ("app_version", "text", 1, 0),
    ("event_count", "integer", 1, 0),
)
EXPECTED_ACTIVE_EVENTS_SPEC = (
    ("canonical_event_id", "integer", 0, 1),
    ("event_variant_id", "integer", 1, 0),
    ("generation", "integer", 1, 0),
    ("provider", "text", 1, 0),
    ("event_key", "text", 1, 0),
    ("stream_key", "text", 1, 0),
    ("timestamp_utc", "text", 1, 0),
    ("occurred_at", "integer", 1, 0),
    ("model", "text", 1, 0),
    ("native_provider_id", "text", 0, 0),
    ("semantics", "text", 1, 0),
    ("classification", "text", 1, 0),
    ("input_tokens", "integer", 1, 0),
    ("cache_read_tokens", "integer", 1, 0),
    ("cache_write_tokens", "integer", 1, 0),
    ("cache_write_1h_tokens", "integer", 1, 0),
    ("output_tokens", "integer", 1, 0),
    ("reasoning_tokens", "integer", 1, 0),
    ("cost_usd", "real", 0, 0),
    ("cost_kind", "text", 1, 0),
    ("failed", "integer", 1, 0),
)


class SnapshotValidationError(ValueError):
    """Raised when an incoming or staged host snapshot fails validation."""


@dataclasses.dataclass(frozen=True)
class RemoteHostRecord:
    host_id: str
    display_name: str
    version: str
    snapshot_path: Path
    sha256: str
    exported_at: str
    source_last_indexed_at: str | None
    received_at: str
    event_count: int
    providers: tuple[str, ...]
    app_version: str = ""
    transport: str = "inbox"

    def to_public_dict(self) -> dict[str, object]:
        return {
            "host_id": self.host_id,
            "display_name": self.display_name,
            "kind": "remote",
            "transport": self.transport,
            "version": self.version,
            "exported_at": self.exported_at,
            "source_last_indexed_at": self.source_last_indexed_at,
            "received_at": self.received_at,
            "event_count": self.event_count,
            "providers": list(self.providers),
            "app_version": self.app_version,
            "status": "ready",
        }


@dataclasses.dataclass
class FederatedReadContext:
    conn: sqlite3.Connection
    host: str
    requested_host: str
    local_host_id: str
    local_display_name: str
    attached_remotes: tuple[RemoteHostRecord, ...]
    all_remotes: tuple[RemoteHostRecord, ...]
    remote_issues: tuple[dict[str, object], ...]
    cte_sql: str
    cte_params: tuple[object, ...]
    version_fingerprint: tuple[tuple[str, str], ...]
    attached_sources: tuple[tuple[str, str], ...] = ()

    @property
    def includes_local(self) -> bool:
        return self.host in {"all", "local"}

    @property
    def has_remotes(self) -> bool:
        return bool(self.all_remotes)

    @property
    def all_remotes_fingerprint(self) -> tuple[tuple[str, str, str], ...]:
        return tuple((record.host_id, record.version, record.display_name) for record in self.all_remotes)

    @property
    def remote_coverage(self) -> dict[str, object] | None:
        if self.host != "all" or not self.all_remotes:
            return None
        attached = len(self.attached_remotes)
        total = len(self.all_remotes)
        if attached >= total:
            return None
        return {
            "attached": attached,
            "total": total,
            "omitted": total - attached,
            "partial": True,
        }

    def public_hosts(self) -> list[dict[str, object]]:
        hosts: list[dict[str, object]] = [
            {
                "host_id": "local",
                "display_name": self.local_display_name,
                "kind": "local",
                "status": "ready",
            }
        ]
        for record in self.all_remotes:
            hosts.append(record.to_public_dict())
        return hosts


_INBOX_LOCK = threading.RLock()
_INBOX_SCAN_LOCK = threading.Lock()
# Pure content-addressed validation cache: sha256 -> ("ok", validated_dict) | ("err", safe_message).
# Never caches transient I/O errors, duplicate-skip outcomes, or ignored-host decisions.
_CONTENT_VALIDATION_CACHE: dict[str, tuple[str, object]] = {}
_CONTENT_VALIDATION_CACHE_MAX = 128
# Last inbox scan diagnostics keyed by (resolved_unibase_path, normalized_sync_dirs).
_LAST_INBOX_ISSUES: dict[tuple[str, tuple[str, ...]], list[dict[str, object]]] = {}
# Last inbox scan discovered host_ids keyed by (resolved_unibase_path, normalized_sync_dirs).
_LAST_INBOX_HOST_IDS: dict[tuple[str, tuple[str, ...]], frozenset[str]] = {}
# Coalesced background inbox scan state keyed by (resolved_unibase_path, normalized_sync_dirs).
_INBOX_SCAN_JOBS: dict[tuple[str, tuple[str, ...]], dict[str, object]] = {}
_INBOX_SCAN_JOBS_LOCK = threading.Lock()
_INBOX_INITIAL_SCAN_DONE: set[tuple[str, tuple[str, ...]]] = set()


def _inbox_state_key(
    unibase_path: Path,
    sync_dirs: tuple[Path, ...] | list[Path] | None = None,
) -> tuple[str, tuple[str, ...]]:
    base = str(Path(unibase_path).expanduser())
    dirs = tuple(str(Path(d).expanduser()) for d in (sync_dirs or ()))
    return (base, dirs)


def reset_inbox_cache() -> None:
    with _INBOX_LOCK:
        _CONTENT_VALIDATION_CACHE.clear()
        _LAST_INBOX_ISSUES.clear()
        _LAST_INBOX_HOST_IDS.clear()
        _INBOX_INITIAL_SCAN_DONE.clear()
    with _INBOX_SCAN_JOBS_LOCK:
        _INBOX_SCAN_JOBS.clear()


def is_inbox_scan_pending(
    unibase_path: Path,
    *,
    sync_dirs: tuple[Path, ...] | list[Path] | None = None,
) -> bool:
    """Return True while a scheduled initial background inbox scan has not finished yet."""
    state_key = _inbox_state_key(unibase_path, sync_dirs)
    with _INBOX_LOCK:
        if state_key in _INBOX_INITIAL_SCAN_DONE:
            return False
    with _INBOX_SCAN_JOBS_LOCK:
        job = _INBOX_SCAN_JOBS.get(state_key)
        return bool(job and job.get("running"))


def _mkdir_private(path: Path) -> None:
    if path.is_symlink():
        raise SnapshotValidationError("Cache directory must not be a symlink")
    path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise SnapshotValidationError("Cache directory must be a real directory")
    with contextlib.suppress(OSError):
        os.chmod(path, 0o700)


def _write_private_file_atomic(target: Path, content: bytes) -> None:
    _mkdir_private(target.parent)
    tmp_path = target.parent / f".{target.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        fd = os.open(tmp_path, flags, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        with contextlib.suppress(OSError):
            os.chmod(target, 0o600)
    finally:
        if tmp_path.exists():
            with contextlib.suppress(OSError):
                tmp_path.unlink()


def _verify_contained_dir(parent: Path, child: Path) -> None:
    if parent.is_symlink() or child.is_symlink():
        raise SnapshotValidationError("Cache path must not be a symlink")
    resolved_parent = parent.resolve()
    resolved_child = child.resolve()
    if resolved_child.parent != resolved_parent:
        raise SnapshotValidationError("Cache directory escapes expected root")


def validate_host_id(value: object) -> str:
    if not isinstance(value, str):
        raise SnapshotValidationError("Host ID must be a string")
    candidate = value.strip()
    if candidate in RESERVED_HOST_IDS or not HOST_ID_RE.match(candidate):
        raise SnapshotValidationError("Invalid host ID format")
    return candidate


def normalize_host_scope(value: str | None) -> str:
    if not value:
        return "all"
    candidate = str(value).strip()
    if candidate in RESERVED_HOST_IDS:
        return candidate
    if HOST_ID_RE.match(candidate):
        return candidate
    return "all"


def parse_dir_list(value: str | None) -> tuple[Path, ...]:
    if not value:
        return ()
    paths: list[Path] = []
    seen: set[str] = set()
    for part in str(value).split(os.pathsep):
        cleaned = part.strip()
        if not cleaned:
            continue
        resolved = Path(cleaned).expanduser()
        key = str(resolved)
        if key not in seen:
            seen.add(key)
            paths.append(resolved)
    return tuple(paths)


def resolve_sync_dirs(
    cli_values: list[Path] | tuple[Path, ...] | None = None,
    environ: dict[str, str] | None = None,
) -> tuple[Path, ...]:
    env = os.environ if environ is None else environ
    dirs: list[Path] = []
    seen: set[str] = set()
    for path in (*(cli_values or ()), *parse_dir_list(env.get("METERMESH_SYNC_DIR"))):
        expanded = Path(path).expanduser()
        key = str(expanded)
        if key not in seen:
            seen.add(key)
            dirs.append(expanded)
    return tuple(dirs)


def resolve_export_dir(
    cli_value: Path | str | None = None,
    environ: dict[str, str] | None = None,
) -> Path | None:
    env = os.environ if environ is None else environ
    raw = cli_value or env.get("METERMESH_EXPORT_DIR")
    if not raw:
        return None
    return Path(raw).expanduser()


def remotes_cache_dir(unibase_path: Path) -> Path:
    return Path(unibase_path).expanduser().parent / "remotes"


def default_inbox_dir(unibase_path: Path) -> Path:
    return Path(unibase_path).expanduser().parent / "inbox"


def _ignored_hosts_path(unibase_path: Path) -> Path:
    return remotes_cache_dir(unibase_path) / "ignored_hosts.json"


def _host_id_file(unibase_path: Path) -> Path:
    return Path(unibase_path).expanduser().parent / "host_id"


def _read_host_id_file(id_file: Path) -> str | None:
    """Safely read local host_id without following symlinks or blocking on FIFOs."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(id_file, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SnapshotValidationError("Local host_id path must not be a symlink") from exc
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise SnapshotValidationError("Local host_id path must be a regular file")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(4096)
    finally:
        if fd >= 0:
            os.close(fd)
    try:
        return raw.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise SnapshotValidationError("Local host_id file is not valid UTF-8") from exc


def resolve_local_host_id(
    unibase_path: Path,
    *,
    cli_value: str | None = None,
    environ: dict[str, str] | None = None,
    require_persist: bool = False,
    bind_explicit: bool = False,
) -> str:
    """Resolve or atomically persist a stable opaque host ID outside Unibase."""
    env = os.environ if environ is None else environ
    explicit = cli_value or env.get("METERMESH_HOST_ID")
    if explicit:
        explicit = validate_host_id(explicit)
        if not bind_explicit:
            return explicit
    id_file = _host_id_file(unibase_path)

    def check_existing(value: str) -> str:
        existing = validate_host_id(value)
        if explicit and existing != explicit:
            raise SnapshotValidationError("Configured host ID differs from the persisted local host ID")
        return existing

    try:
        existing = _read_host_id_file(id_file)
        if existing:
            return check_existing(existing)
    except (OSError, SnapshotValidationError):
        if bind_explicit or require_persist:
            raise

    generated = explicit or f"host-{secrets.token_hex(8)}"
    tmp_path = id_file.with_name(f".host_id.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    create_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        id_file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(tmp_path, create_flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(generated + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            # Publish a fully written file atomically without overwriting a winner.
            os.link(tmp_path, id_file)
            return generated
        except FileExistsError:
            existing = _read_host_id_file(id_file)
            if existing:
                return check_existing(existing)
            if require_persist:
                raise OSError("Existing host_id file is empty or invalid")
            return generated
        except OSError:
            # Fallback for filesystems without hardlink support.
            try:
                fd2 = os.open(id_file, create_flags, 0o600)
                with os.fdopen(fd2, "w", encoding="utf-8") as handle2:
                    handle2.write(generated + "\n")
                    handle2.flush()
                    os.fsync(handle2.fileno())
                return generated
            except FileExistsError:
                existing = _read_host_id_file(id_file)
                if existing:
                    return check_existing(existing)
                raise
    except OSError:
        if require_persist:
            raise
        return generated
    finally:
        if tmp_path.exists():
            with contextlib.suppress(OSError):
                tmp_path.unlink()


def resolve_local_display_name(
    *,
    cli_value: str | None = None,
    environ: dict[str, str] | None = None,
) -> str:
    env = os.environ if environ is None else environ
    raw = cli_value or env.get("METERMESH_HOST_NAME")
    if raw:
        return safe_display_label(raw, "Local")
    try:
        hostname = socket.gethostname()
    except OSError:
        hostname = ""
    return safe_display_label(hostname, "Local")


def _export_safe_identifier(value: object, *, fallback: str = "(unknown)") -> str:
    """Keep normal namespaced model IDs (e.g. openai/gpt-5.5) while stripping local paths."""
    if value is None:
        return fallback
    text = str(value).replace("\r", " ").replace("\n", " ").strip()
    if not text:
        return fallback
    if LOCAL_PATH_PREFIX_RE.match(text) or "\\" in text:
        return safe_display_label(text, fallback)
    return text[:500]


def _sqlite_ro_uri(path: Path) -> str:
    return path.resolve().as_uri() + "?mode=ro"


def _connect_readonly_untrusted(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(
        _sqlite_ro_uri(path),
        uri=True,
        timeout=30,
        check_same_thread=False,
        factory=ClosingConnection,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("pragma trusted_schema = off")
    conn.execute("pragma query_only = on")
    conn.execute("pragma busy_timeout = 30000")
    return conn


def _parse_iso_timestamp(value: object, *, allow_none: bool = False) -> tuple[str | None, dt.datetime | None]:
    """Validate ISO-8601 timestamps, including Python 3.10 support for up to 9 fractional digits."""
    if value is None:
        if allow_none:
            return None, None
        raise SnapshotValidationError("Missing required timestamp")
    if not isinstance(value, str) or not value.strip() or len(value) > 64:
        raise SnapshotValidationError("Invalid timestamp format")
    text = value.strip()
    match = ISO_TS_RE.match(text)
    if not match:
        raise SnapshotValidationError("Invalid ISO-8601 timestamp")
    _, frac, _ = match.groups()
    if frac is not None and len(frac) > 9:
        raise SnapshotValidationError("Invalid fractional timestamp precision")
    try:
        parsed = parse_iso_timestamp(text)
    except ValueError as exc:
        raise SnapshotValidationError("Invalid ISO-8601 timestamp") from exc
    return text, parsed


def _check_not_source_db_target(unibase_path: Path, output_path: Path) -> None:
    src_resolved = unibase_path.expanduser().resolve(strict=False)
    dst_resolved = output_path.expanduser().resolve(strict=False)
    forbidden = {
        os.path.normcase(str(src_resolved)).casefold(),
        os.path.normcase(str(src_resolved) + "-wal").casefold(),
        os.path.normcase(str(src_resolved) + "-shm").casefold(),
        os.path.normcase(str(src_resolved) + "-journal").casefold(),
    }
    if os.path.normcase(str(dst_resolved)).casefold() in forbidden:
        raise ValueError("Export output path must not overwrite the live Unibase database or its SQLite sidecars")
    try:
        if output_path.exists() and unibase_path.exists() and os.path.samefile(unibase_path, output_path):
            raise ValueError("Export output path must not overwrite the live Unibase database")
    except OSError:
        pass


def validate_snapshot_file(
    path: Path,
    *,
    allowed_providers: tuple[str, ...] = PROVIDERS,
    max_bytes: int = MAX_SNAPSHOT_BYTES,
) -> dict[str, object]:
    """Validate a standalone .mm.sqlite file strictly before publication or use."""
    if path.is_symlink() or not path.is_file():
        raise SnapshotValidationError("Snapshot must be a regular non-symlink file")
    size = path.stat().st_size
    if size <= 0 or size > max_bytes:
        raise SnapshotValidationError("Snapshot file size is out of bounds")

    allowed_set = set(allowed_providers)
    try:
        with _connect_readonly_untrusted(path) as conn:
            conn.execute("begin")
            journal_mode = str(conn.execute("pragma journal_mode").fetchone()[0]).lower()
            if journal_mode == "wal":
                raise SnapshotValidationError("Snapshot must be a standalone non-WAL SQLite database")

            # Inspect sqlite_master and table/index definitions FIRST (bounded) before
            # running integrity checks or touching any table rows.
            master_rows = conn.execute(
                "select type, name, tbl_name, sql from sqlite_master limit 20"
            ).fetchall()
            if len(master_rows) > 10:
                raise SnapshotValidationError("Snapshot contains unexpected SQLite schema objects")
            tables: set[str] = set()
            indexes: set[str] = set()
            for row in master_rows:
                obj_type = str(row["type"] or "")
                obj_name = str(row["name"] or "")
                obj_sql = str(row["sql"] or "")
                if obj_type == "table":
                    if VIRTUAL_TABLE_RE.match(obj_sql):
                        raise SnapshotValidationError("Snapshot contains disallowed virtual table")
                    tables.add(obj_name)
                elif obj_type == "index":
                    if not obj_name.startswith("sqlite_autoindex_"):
                        indexes.add(obj_name)
                else:
                    raise SnapshotValidationError(f"Snapshot contains disallowed SQLite object type: {obj_type}")

            if tables != EXPECTED_SNAPSHOT_TABLES:
                raise SnapshotValidationError("Snapshot tables do not match expected schema")
            if indexes != set(EXPECTED_SNAPSHOT_INDEX_COLUMNS):
                raise SnapshotValidationError("Snapshot indexes do not match expected schema")

            for idx_name, expected_cols in EXPECTED_SNAPSHOT_INDEX_COLUMNS.items():
                idx_cols = tuple(
                    str(row["name"]) for row in conn.execute(f"pragma index_info({idx_name})").fetchall()
                )
                if idx_cols != expected_cols:
                    raise SnapshotValidationError(f"Snapshot index {idx_name} columns do not match format v1")

            meta_xinfo = conn.execute("pragma table_xinfo(host_meta)").fetchall()
            if any(int(row["hidden"]) != 0 for row in meta_xinfo):
                raise SnapshotValidationError("Snapshot host_meta contains hidden or generated columns")
            meta_spec = tuple(
                (str(row["name"]), str(row["type"] or "").strip().lower(), int(row["notnull"]), int(row["pk"]))
                for row in meta_xinfo
            )
            if meta_spec != EXPECTED_HOST_META_SPEC:
                raise SnapshotValidationError("Snapshot host_meta schema does not match format v1")

            event_xinfo = conn.execute("pragma table_xinfo(active_events)").fetchall()
            if any(int(row["hidden"]) != 0 for row in event_xinfo):
                raise SnapshotValidationError("Snapshot active_events contains hidden or generated columns")
            event_spec = tuple(
                (str(row["name"]), str(row["type"] or "").strip().lower(), int(row["notnull"]), int(row["pk"]))
                for row in event_xinfo
            )
            if event_spec != EXPECTED_ACTIVE_EVENTS_SPEC:
                raise SnapshotValidationError("Snapshot active_events schema does not match format v1")

            quick_rows = [str(row[0]).lower() for row in conn.execute("pragma quick_check(1)").fetchall()]
            if quick_rows != ["ok"]:
                raise SnapshotValidationError("Snapshot failed SQLite integrity check")

            meta_rows = conn.execute("select * from host_meta limit 2").fetchall()
            if len(meta_rows) != 1:
                raise SnapshotValidationError("Snapshot must contain exactly one host_meta row")
            meta = dict(meta_rows[0])
            if type(meta["format_version"]) is not int or meta["format_version"] != SNAPSHOT_FORMAT_VERSION:
                raise SnapshotValidationError("Unsupported snapshot format version; upgrade MeterMesh viewer")
            if not isinstance(meta["host_id"], str) or "\x00" in meta["host_id"] or meta["host_id"] != meta["host_id"].strip():
                raise SnapshotValidationError("Invalid host_meta host_id type")
            host_id = validate_host_id(meta["host_id"])
            if (
                not isinstance(meta["display_name"], str)
                or "\x00" in meta["display_name"]
                or len(meta["display_name"]) > 200
                or len(meta["display_name"].encode("utf-8")) > 800
            ):
                raise SnapshotValidationError("Invalid host_meta display_name")
            display_name = safe_display_label(meta["display_name"], host_id)
            if not isinstance(meta["exported_at"], str) or "\x00" in meta["exported_at"] or len(meta["exported_at"]) > 64:
                raise SnapshotValidationError("Invalid host_meta exported_at")
            exported_at, _ = _parse_iso_timestamp(meta["exported_at"], allow_none=False)
            if meta["source_last_indexed_at"] is not None and (
                not isinstance(meta["source_last_indexed_at"], str)
                or "\x00" in meta["source_last_indexed_at"]
                or len(meta["source_last_indexed_at"]) > 64
            ):
                raise SnapshotValidationError("Invalid host_meta source_last_indexed_at")
            source_last_indexed_at, _ = _parse_iso_timestamp(meta["source_last_indexed_at"], allow_none=True)
            if (
                not isinstance(meta["app_version"], str)
                or "\x00" in meta["app_version"]
                or len(meta["app_version"]) > 64
                or len(meta["app_version"].encode("utf-8")) > 256
            ):
                raise SnapshotValidationError("Invalid host_meta app_version")
            app_version = safe_display_label(meta["app_version"], "")
            declared_count = meta["event_count"]
            if type(declared_count) is not int or declared_count < 0 or declared_count > MAX_SNAPSHOT_EVENTS:
                raise SnapshotValidationError("Invalid host_meta event_count")

            actual_count = int(conn.execute("select count(*) from active_events").fetchone()[0])
            if actual_count > MAX_SNAPSHOT_EVENTS or actual_count != declared_count:
                raise SnapshotValidationError("Snapshot event_count does not match active_events rows")

            distinct_ids = int(conn.execute("select count(distinct canonical_event_id) from active_events").fetchone()[0])
            if distinct_ids != actual_count:
                raise SnapshotValidationError("Snapshot active_events contains duplicate canonical_event_id values")

            bad_row = conn.execute(
                """
                select 1 from active_events
                where canonical_event_id is null or typeof(canonical_event_id) != 'integer' or canonical_event_id < 0
                   or event_variant_id is null or typeof(event_variant_id) != 'integer' or event_variant_id < 0
                   or generation is null or typeof(generation) != 'integer' or generation < 0
                   or provider is null or typeof(provider) != 'text' or length(provider) = 0 or length(provider) > 64
                   or event_key is null or typeof(event_key) != 'text' or length(event_key) = 0 or length(event_key) > 1000
                   or stream_key is null or typeof(stream_key) != 'text' or length(stream_key) = 0 or length(stream_key) > 1000
                   or timestamp_utc is null or typeof(timestamp_utc) != 'text' or length(timestamp_utc) = 0 or length(timestamp_utc) > 64
                   or occurred_at is null or typeof(occurred_at) != 'integer' or occurred_at < ? or occurred_at > ?
                   or model is null or typeof(model) != 'text' or length(model) = 0 or length(model) > 500
                   or (native_provider_id is not null and (typeof(native_provider_id) != 'text' or length(native_provider_id) > 200))
                   or semantics is null or typeof(semantics) != 'text' or length(semantics) = 0 or length(semantics) > 100
                   or classification is null or typeof(classification) != 'text' or length(classification) = 0 or length(classification) > 100
                   or input_tokens is null or typeof(input_tokens) != 'integer' or input_tokens < 0 or input_tokens > ?
                   or cache_read_tokens is null or typeof(cache_read_tokens) != 'integer' or cache_read_tokens < 0 or cache_read_tokens > ?
                   or cache_write_tokens is null or typeof(cache_write_tokens) != 'integer' or cache_write_tokens < 0 or cache_write_tokens > ?
                   or cache_write_1h_tokens is null or typeof(cache_write_1h_tokens) != 'integer' or cache_write_1h_tokens < 0 or cache_write_1h_tokens > ?
                   or output_tokens is null or typeof(output_tokens) != 'integer' or output_tokens < 0 or output_tokens > ?
                   or reasoning_tokens is null or typeof(reasoning_tokens) != 'integer' or reasoning_tokens < 0 or reasoning_tokens > ?
                   or cost_kind is null or typeof(cost_kind) != 'text' or cost_kind not in ('recorded', 'estimated', 'unavailable')
                   or failed is null or typeof(failed) != 'integer' or failed not in (0, 1)
                   or (cost_usd is not null and (typeof(cost_usd) not in ('integer', 'real') or cost_usd < 0 or cost_usd > ?))
                limit 1
                """,
                (
                    MIN_OCCURRED_AT,
                    MAX_OCCURRED_AT,
                    MAX_EVENT_TOKENS,
                    MAX_EVENT_TOKENS,
                    MAX_EVENT_TOKENS,
                    MAX_EVENT_TOKENS,
                    MAX_EVENT_TOKENS,
                    MAX_EVENT_TOKENS,
                    MAX_EVENT_COST_USD,
                ),
            ).fetchone()
            if bad_row is not None:
                raise SnapshotValidationError("Snapshot contains invalid active_events field values")

            # Enforce safe per-snapshot token sum ceilings using TOTAL() (never overflows int64).
            sum_row = conn.execute(
                """
                select total(input_tokens),
                       total(cache_read_tokens),
                       total(cache_write_tokens),
                       total(cache_write_1h_tokens),
                       total(output_tokens),
                       total(reasoning_tokens)
                from active_events
                """
            ).fetchone()
            for total_val in sum_row:
                numeric = float(total_val or 0.0)
                if not math.isfinite(numeric) or numeric < 0 or numeric > MAX_SNAPSHOT_TOTAL_TOKENS:
                    raise SnapshotValidationError("Snapshot aggregate token total exceeds safe bounds")

            providers_seen = [
                str(row[0])
                for row in conn.execute("select distinct provider from active_events").fetchall()
            ]
            unknown_providers = sorted(set(providers_seen) - allowed_set)
            if unknown_providers:
                raise SnapshotValidationError(
                    "Snapshot contains unsupported provider; upgrade MeterMesh viewer"
                )

            # Verify strict UTF-8 decoding, absence of embedded NUL bytes, Python
            # length/byte bounds across all TEXT columns, ISO timestamps, and finite costs.
            text_limits = (
                ("provider", 64, False),
                ("event_key", 1000, False),
                ("stream_key", 1000, False),
                ("timestamp_utc", 64, False),
                ("model", 500, False),
                ("native_provider_id", 200, True),
                ("semantics", 100, False),
                ("classification", 100, False),
                ("cost_kind", 32, False),
            )
            for row in conn.execute(
                """
                select provider,
                       event_key,
                       stream_key,
                       timestamp_utc,
                       model,
                       native_provider_id,
                       semantics,
                       classification,
                       cost_kind,
                       occurred_at,
                       cost_usd
                from active_events
                """
            ):
                for col_name, max_chars, nullable in text_limits:
                    val = row[col_name]
                    if val is None:
                        if not nullable:
                            raise SnapshotValidationError(f"Snapshot contains null {col_name}")
                        continue
                    if (
                        not isinstance(val, str)
                        or "\x00" in val
                        or (not nullable and not val)
                        or len(val) > max_chars
                        or len(val.encode("utf-8")) > max_chars * 4
                    ):
                        raise SnapshotValidationError(f"Snapshot contains invalid {col_name} text value")
                _, parsed_dt = _parse_iso_timestamp(row["timestamp_utc"], allow_none=False)
                assert parsed_dt is not None
                if abs(int(parsed_dt.timestamp()) - int(row["occurred_at"])) > 2:
                    raise SnapshotValidationError("Snapshot occurred_at disagrees with timestamp_utc")
                cost = row["cost_usd"]
                if cost is not None and not math.isfinite(float(cost)):
                    raise SnapshotValidationError("Snapshot contains non-finite cost value")

            conn.commit()
    except SnapshotValidationError:
        raise
    except (sqlite3.Error, OSError) as exc:
        raise SnapshotValidationError(f"Unreadable snapshot database: {sanitize_error(exc)}") from exc

    ordered_providers = tuple(p for p in allowed_providers if p in set(providers_seen))
    return {
        "format_version": SNAPSHOT_FORMAT_VERSION,
        "host_id": host_id,
        "display_name": display_name,
        "exported_at": exported_at,
        "source_last_indexed_at": source_last_indexed_at,
        "app_version": app_version,
        "event_count": actual_count,
        "providers": ordered_providers,
    }


def export_host_snapshot(
    unibase_path: Path,
    output_path: Path | None = None,
    *,
    host_id: str | None = None,
    display_name: str | None = None,
    app_version: str = APP_VERSION,
    to_stdout: bool = False,
    environ: dict[str, str] | None = None,
) -> dict[str, object]:
    """Export committed main.active_events into a standalone validated .mm.sqlite file."""
    unibase_path = Path(unibase_path).expanduser()
    if not unibase_path.is_file():
        raise FileNotFoundError(f"Unibase database not found: {unibase_path}")

    if not to_stdout:
        if output_path is None:
            raise ValueError("output_path is required when to_stdout is False")
        output_path = Path(output_path).expanduser()
        _check_not_source_db_target(unibase_path, output_path)

    resolved_host_id = resolve_local_host_id(
        unibase_path, cli_value=host_id, environ=environ, require_persist=True
    )
    resolved_display_name = resolve_local_display_name(cli_value=display_name, environ=environ)

    if to_stdout:
        stage_dir = Path(tempfile.mkdtemp(prefix="metermesh-export-"))
        with contextlib.suppress(OSError):
            os.chmod(stage_dir, 0o700)
        staged_path = stage_dir / f".{resolved_host_id}.mm.sqlite.tmp"
        cleanup_dir = stage_dir
    else:
        assert output_path is not None
        output_path.parent.mkdir(parents=True, exist_ok=True)
        staged_path = output_path.parent / f".{output_path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
        cleanup_dir = None

    col_list = ", ".join(ACTIVE_EVENT_COLUMNS)
    placeholders = ", ".join("?" for _ in ACTIVE_EVENT_COLUMNS)
    model_idx = ACTIVE_EVENT_COLUMNS.index("model")
    native_idx = ACTIVE_EVENT_COLUMNS.index("native_provider_id")
    cost_usd_idx = ACTIVE_EVENT_COLUMNS.index("cost_usd")
    cost_kind_idx = ACTIVE_EVENT_COLUMNS.index("cost_kind")
    exported_at = utc_now()

    try:
        # Pre-create staging file with restrictive 0600 mode before SQLite opens it.
        fd = os.open(staged_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)

        dst_conn = sqlite3.connect(staged_path, timeout=30, factory=ClosingConnection)
        try:
            dst_conn.execute("pragma journal_mode = delete")
            dst_conn.execute("pragma synchronous = full")
            dst_conn.executescript(SNAPSHOT_SCHEMA_SQL)

            event_count = 0
            source_generation: tuple[int, str] | None = None
            with _connect_readonly_untrusted(unibase_path) as src_conn:
                src_conn.execute("begin")
                src_conn.row_factory = None
                try:
                    gen_row = src_conn.execute(
                        "select generation, state from main.app_settings where id = 1"
                    ).fetchone()
                    if gen_row is not None:
                        source_generation = (int(gen_row[0]), str(gen_row[1] or ""))
                except (sqlite3.Error, ValueError, TypeError):
                    source_generation = None
                if src_conn.execute("select 1 from sqlite_schema where type = 'table' and name = 'meta'").fetchone():
                    binding = src_conn.execute("select value from meta where key = 'archive_origin_host_id'").fetchone()
                    if binding and binding[0] and binding[0] != resolved_host_id:
                        raise SnapshotValidationError("Export host ID differs from the enabled archives' local host ID")
                env_override = parse_historical_pricing_override()
                if env_override is not None:
                    export_estimated = env_override
                else:
                    try:
                        hp_row = src_conn.execute(
                            "select historical_pricing from main.app_settings where id = 1"
                        ).fetchone()
                        export_estimated = True if hp_row is None else bool(hp_row[0])
                    except sqlite3.Error:
                        export_estimated = True
                last_scan_row = src_conn.execute(
                    "select max(last_successful_scan) from sources where enabled = 1 and kind != 'local_archive'"
                ).fetchone()
                source_last_indexed_at = str(last_scan_row[0]) if last_scan_row and last_scan_row[0] else None

                cursor = src_conn.execute(
                    f"select {col_list} from main.active_events order by canonical_event_id"
                )
                while True:
                    batch = cursor.fetchmany(EXPORT_BATCH_SIZE)
                    if not batch:
                        break
                    sanitized_batch = []
                    for row in batch:
                        mutable = list(row)
                        mutable[model_idx] = _export_safe_identifier(mutable[model_idx], fallback="(unknown)")
                        if mutable[native_idx] is not None:
                            mutable[native_idx] = _export_safe_identifier(mutable[native_idx], fallback="") or None
                        if not export_estimated and mutable[cost_kind_idx] == "estimated":
                            mutable[cost_usd_idx] = None
                            mutable[cost_kind_idx] = "unavailable"
                        sanitized_batch.append(tuple(mutable))
                    dst_conn.executemany(
                        f"insert into active_events ({col_list}) values ({placeholders})",
                        sanitized_batch,
                    )
                    event_count += len(sanitized_batch)
                src_conn.commit()

            dst_conn.execute(
                f"insert into host_meta ({', '.join(HOST_META_COLUMNS)}) values (?, ?, ?, ?, ?, ?, ?)",
                (
                    SNAPSHOT_FORMAT_VERSION,
                    resolved_host_id,
                    resolved_display_name,
                    exported_at,
                    source_last_indexed_at,
                    app_version,
                    event_count,
                ),
            )
            dst_conn.commit()
        finally:
            dst_conn.close()

        for suffix in ("-journal", "-wal", "-shm"):
            sidecar = Path(str(staged_path) + suffix)
            if sidecar.exists():
                sidecar.unlink()

        validated = validate_snapshot_file(staged_path)
        if to_stdout:
            stdout_buf = sys.stdout.buffer
            with staged_path.open("rb") as reader:
                while True:
                    chunk = reader.read(STREAM_CHUNK_BYTES)
                    if not chunk:
                        break
                    written = stdout_buf.write(chunk)
                    if written != len(chunk):
                        raise OSError("Incomplete snapshot write to stdout")
            stdout_buf.flush()
        else:
            assert output_path is not None
            os.replace(staged_path, output_path)
        return {
            **validated,
            "source_generation": source_generation,
            "output_path": None if to_stdout else str(output_path),
        }
    finally:
        if staged_path.exists():
            with contextlib.suppress(OSError):
                staged_path.unlink()
        if cleanup_dir is not None:
            shutil.rmtree(cleanup_dir, ignore_errors=True)


def auto_export_local_snapshot(
    unibase_path: Path,
    export_dir: Path | None,
    *,
    host_id: str | None = None,
    display_name: str | None = None,
    environ: dict[str, str] | None = None,
) -> dict[str, object] | None:
    """Opt-in self-export into export_dir/<local_host_id>.mm.sqlite after local refresh."""
    if export_dir is None:
        return None
    resolved_dir = Path(export_dir).expanduser()
    resolved_host_id = resolve_local_host_id(
        unibase_path, cli_value=host_id, environ=environ, require_persist=True
    )
    target = resolved_dir / f"{resolved_host_id}{SNAPSHOT_SUFFIX}"
    return export_host_snapshot(
        unibase_path,
        target,
        host_id=resolved_host_id,
        display_name=display_name,
        environ=environ,
    )


def _load_ignored_hosts(unibase_path: Path) -> dict[str, dict[str, object]]:
    path = _ignored_hosts_path(unibase_path)
    try:
        if not path.is_file() or path.is_symlink():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): v for k, v in data.items() if isinstance(v, dict)}
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def _save_ignored_hosts(unibase_path: Path, ignored: dict[str, dict[str, object]]) -> None:
    path = _ignored_hosts_path(unibase_path)
    _write_private_file_atomic(path, json.dumps(ignored, indent=2, sort_keys=True).encode("utf-8"))


@contextlib.contextmanager
def _ignored_hosts_flock(unibase_path: Path):
    """Cross-process advisory lock protecting ignored_hosts.json read-modify-write."""
    try:
        import fcntl
    except ImportError:
        yield
        return
    cache_dir = remotes_cache_dir(unibase_path)
    _mkdir_private(cache_dir)
    lock_path = cache_dir / ".ignored_hosts.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def _open_inbox_file_nofollow(src: Path) -> int:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(src, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SnapshotValidationError("Snapshot must be a regular non-symlink file")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _copy_inbox_to_private_staging(src: Path, dst: Path, *, max_bytes: int) -> str:
    """Copy an untrusted inbox file without following symlinks into a 0600 staging file."""
    src_fd = _open_inbox_file_nofollow(src)
    hasher = hashlib.sha256()
    total = 0
    try:
        st = os.fstat(src_fd)
        if st.st_size <= 0 or st.st_size > max_bytes:
            raise SnapshotValidationError("Snapshot file size is out of bounds")
        dst_fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(src_fd, "rb") as reader, os.fdopen(dst_fd, "wb") as writer:
            src_fd = -1
            while True:
                chunk = reader.read(STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise SnapshotValidationError("Snapshot file size exceeds allowed limit")
                hasher.update(chunk)
                writer.write(chunk)
            writer.flush()
            os.fsync(writer.fileno())
    finally:
        if src_fd >= 0:
            with contextlib.suppress(OSError):
                os.close(src_fd)
    if total == 0:
        raise SnapshotValidationError("Snapshot file is empty")
    return hasher.hexdigest()


def _hash_inbox_file_nofollow(src: Path, *, max_bytes: int) -> str:
    """Hash a regular non-symlink inbox file safely to detect same-mtime/size replacements."""
    src_fd = _open_inbox_file_nofollow(src)
    hasher = hashlib.sha256()
    total = 0
    try:
        st = os.fstat(src_fd)
        if st.st_size <= 0 or st.st_size > max_bytes:
            raise SnapshotValidationError("Snapshot file size is out of bounds")
        with os.fdopen(src_fd, "rb") as reader:
            src_fd = -1
            while True:
                chunk = reader.read(STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise SnapshotValidationError("Snapshot file size exceeds allowed limit")
                hasher.update(chunk)
    finally:
        if src_fd >= 0:
            with contextlib.suppress(OSError):
                os.close(src_fd)
    if total == 0:
        raise SnapshotValidationError("Snapshot file is empty")
    return hasher.hexdigest()


def _gc_host_versions(cache_dir: Path, host_dir: Path, keep_filenames: set[str]) -> None:
    try:
        _verify_contained_dir(cache_dir, host_dir)
    except SnapshotValidationError:
        return
    candidates: list[tuple[int, str, Path]] = []
    try:
        for entry in host_dir.iterdir():
            if entry.is_symlink() or not entry.is_file() or not entry.name.endswith(SNAPSHOT_SUFFIX):
                continue
            if entry.name in keep_filenames:
                continue
            try:
                mtime_ns = entry.stat().st_mtime_ns
            except OSError:
                continue
            candidates.append((mtime_ns, entry.name, entry))
    except OSError:
        return
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    extra_keep = max(RETAINED_VERSIONS_PER_HOST - len(keep_filenames), 0)
    for _, _, victim in candidates[extra_keep:]:
        with contextlib.suppress(OSError):
            victim.unlink()


def _read_host_current(cache_dir: Path, host_dir: Path) -> RemoteHostRecord | None:
    try:
        _verify_contained_dir(cache_dir, host_dir)
    except SnapshotValidationError:
        return None
    pointer_path = host_dir / "current.json"
    if not pointer_path.is_file() or pointer_path.is_symlink():
        return None
    try:
        meta = json.loads(pointer_path.read_text(encoding="utf-8"))
        host_id = validate_host_id(meta.get("host_id"))
        if host_id != host_dir.name:
            return None
        filename = str(meta.get("filename") or "")
        if "/" in filename or "\\" in filename or not filename.endswith(SNAPSHOT_SUFFIX):
            return None
        snapshot_path = host_dir / filename
        if snapshot_path.is_symlink() or not snapshot_path.is_file():
            return None
        if snapshot_path.resolve().parent != host_dir.resolve():
            return None
        providers = tuple(p for p in PROVIDERS if p in set(meta.get("providers") or ()))
        raw_transport = str(meta.get("transport") or "inbox").strip().lower()
        transport = raw_transport if raw_transport in {"inbox", "http"} else "inbox"
        return RemoteHostRecord(
            host_id=host_id,
            display_name=safe_display_label(meta.get("display_name"), host_id),
            version=str(meta.get("version") or ""),
            snapshot_path=snapshot_path,
            sha256=str(meta.get("sha256") or ""),
            exported_at=str(meta.get("exported_at") or ""),
            source_last_indexed_at=meta.get("source_last_indexed_at") or None,
            received_at=str(meta.get("received_at") or ""),
            event_count=int(meta.get("event_count") or 0),
            providers=providers,
            app_version=str(meta.get("app_version") or ""),
            transport=transport,
        )
    except (OSError, ValueError, TypeError, json.JSONDecodeError, SnapshotValidationError):
        return None


def read_cached_remote_host(unibase_path: Path, host_id: str) -> RemoteHostRecord | None:
    """Return the currently published cached snapshot record for a host_id, if present."""
    validated_id = validate_host_id(host_id)
    cache_dir = remotes_cache_dir(unibase_path)
    host_dir = cache_dir / validated_id
    if not host_dir.is_dir() or host_dir.is_symlink():
        return None
    return _read_host_current(cache_dir, host_dir)


def _publish_staged_snapshot(
    unibase_path: Path,
    staged_path: Path,
    validated: dict[str, object],
    sha256_hex: str,
    *,
    transport: str = "inbox",
) -> RemoteHostRecord:
    host_id = validate_host_id(validated["host_id"])
    resolved_transport = transport if transport in {"inbox", "http"} else "inbox"
    cache_dir = remotes_cache_dir(unibase_path)
    _mkdir_private(cache_dir)
    host_dir = cache_dir / host_id
    if host_dir.is_symlink():
        raise SnapshotValidationError("Host cache directory must not be a symlink")
    _mkdir_private(host_dir)
    _verify_contained_dir(cache_dir, host_dir)

    received_at = utc_now()
    existing = _read_host_current(cache_dir, host_dir)
    if (
        existing
        and existing.sha256 == sha256_hex
        and existing.transport == resolved_transport
        and existing.snapshot_path.is_file()
    ):
        with contextlib.suppress(OSError):
            staged_path.unlink()
        return existing

    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    version = f"{stamp}-{sha256_hex[:12]}"
    filename = f"{version}{SNAPSHOT_SUFFIX}"
    final_path = host_dir / filename
    os.replace(staged_path, final_path)
    with contextlib.suppress(OSError):
        os.chmod(final_path, 0o600)

    pointer = {
        "format_version": SNAPSHOT_FORMAT_VERSION,
        "host_id": host_id,
        "display_name": str(validated["display_name"]),
        "transport": resolved_transport,
        "version": version,
        "filename": filename,
        "sha256": sha256_hex,
        "exported_at": str(validated["exported_at"]),
        "source_last_indexed_at": validated["source_last_indexed_at"],
        "received_at": received_at,
        "event_count": int(validated["event_count"]),
        "providers": list(validated["providers"]),
        "app_version": str(validated.get("app_version") or ""),
    }
    _write_private_file_atomic(
        host_dir / "current.json",
        json.dumps(pointer, indent=2, sort_keys=True).encode("utf-8"),
    )
    _gc_host_versions(cache_dir, host_dir, {filename})
    published = _read_host_current(cache_dir, host_dir)
    if published is None:
        raise SnapshotValidationError("Published host snapshot could not be verified")
    return published


def publish_staged_snapshot(
    unibase_path: Path,
    staged_path: Path,
    validated: dict[str, object],
    sha256_hex: str,
    *,
    transport: str = "http",
    local_host_id: str | None = None,
    pre_publish_check=None,
) -> RemoteHostRecord | None:
    """Atomically publish a pre-validated staged snapshot into the private cache.

    Re-checks ignored_hosts.json and optional pre_publish_check under _INBOX_LOCK
    so a concurrent forget_remote_host() or transport/config change can never be
    overwritten by an in-flight background download. Returns None if skipped
    (discarding staged_path in that case).
    """
    host_id = validate_host_id(validated["host_id"])
    resolved_local_id = local_host_id or resolve_local_host_id(unibase_path)
    if host_id == resolved_local_id:
        with contextlib.suppress(OSError):
            staged_path.unlink()
        return None
    with _INBOX_LOCK:
        if host_id in _load_ignored_hosts(unibase_path):
            with contextlib.suppress(OSError):
                staged_path.unlink()
            return None
        if callable(pre_publish_check) and not pre_publish_check():
            with contextlib.suppress(OSError):
                staged_path.unlink()
            return None
        return _publish_staged_snapshot(
            unibase_path,
            staged_path,
            validated,
            sha256_hex,
            transport=transport,
        )


def _remember_content_validation(sha256_hex: str, status: str, payload: object) -> None:
    with _INBOX_LOCK:
        if len(_CONTENT_VALIDATION_CACHE) >= _CONTENT_VALIDATION_CACHE_MAX:
            _CONTENT_VALIDATION_CACHE.pop(next(iter(_CONTENT_VALIDATION_CACHE)))
        _CONTENT_VALIDATION_CACHE[sha256_hex] = (status, payload)


def get_last_inbox_issues(
    unibase_path: Path,
    *,
    sync_dirs: tuple[Path, ...] | list[Path] | None = None,
) -> list[dict[str, object]]:
    """Return the last recorded inbox scan issues without touching inbox directories."""
    state_key = _inbox_state_key(unibase_path, sync_dirs)
    with _INBOX_LOCK:
        cached = [dict(item) for item in _LAST_INBOX_ISSUES.get(state_key, ())]
        ignored = _load_ignored_hosts(unibase_path)
    if not ignored:
        return cached
    return [item for item in cached if str(item.get("host_id") or "") not in ignored]


def get_last_inbox_host_ids(
    unibase_path: Path,
    *,
    sync_dirs: tuple[Path, ...] | list[Path] | None = None,
) -> frozenset[str]:
    """Return host_ids observed during the last inbox scan (for transport conflict detection)."""
    state_key = _inbox_state_key(unibase_path, sync_dirs)
    with _INBOX_LOCK:
        return _LAST_INBOX_HOST_IDS.get(state_key, frozenset())


def schedule_inbox_sync(
    unibase_path: Path,
    *,
    sync_dirs: tuple[Path, ...] | list[Path] | None = None,
    local_host_id: str | None = None,
    max_bytes: int = MAX_SNAPSHOT_BYTES,
    excluded_host_ids_fn=None,
) -> bool:
    """Schedule a coalesced background inbox scan off the synchronous read path.

    Returns True if a new worker was launched, or False if a scan was already running
    (in which case one follow-up pass is coalesced after the current scan finishes).
    """
    state_key = _inbox_state_key(unibase_path, sync_dirs)
    with _INBOX_SCAN_JOBS_LOCK:
        job = _INBOX_SCAN_JOBS.get(state_key)
        if job is not None and job.get("running"):
            job["pending"] = True
            return False
        job = {"running": True, "pending": False}
        _INBOX_SCAN_JOBS[state_key] = job

    resolved_sync_dirs = tuple(Path(d).expanduser() for d in (sync_dirs or ()))

    def worker() -> None:
        while True:
            try:
                excluded = excluded_host_ids_fn() if callable(excluded_host_ids_fn) else None
                sync_inbox_snapshots(
                    unibase_path,
                    sync_dirs=resolved_sync_dirs,
                    local_host_id=local_host_id,
                    max_bytes=max_bytes,
                    excluded_host_ids=excluded,
                    excluded_host_ids_fn=excluded_host_ids_fn,
                )
            except Exception as exc:  # noqa: BLE001
                with _INBOX_LOCK:
                    _LAST_INBOX_ISSUES[state_key] = [{
                        "kind": "inbox_unreadable",
                        "label": "Remote snapshots",
                        "severity": "warn",
                        "message": sanitize_error(exc) or "Inbox scan failed",
                    }]
            with _INBOX_SCAN_JOBS_LOCK:
                current = _INBOX_SCAN_JOBS.get(state_key)
                if current is not job:
                    return
                if current.get("pending"):
                    current["pending"] = False
                    continue
                current["running"] = False
                return

    try:
        threading.Thread(target=worker, name="metermesh-inbox-sync", daemon=True).start()
    except Exception:
        with _INBOX_SCAN_JOBS_LOCK:
            if _INBOX_SCAN_JOBS.get(state_key) is job:
                job["running"] = False
        raise
    return True


def start_inbox_sync_scheduler(
    unibase_path: Path,
    *,
    sync_dirs: tuple[Path, ...] | list[Path] | None = None,
    local_host_id: str | None = None,
    interval_seconds: float = INBOX_SCAN_INTERVAL_SECONDS,
    excluded_host_ids_fn=None,
) -> None:
    """Start a periodic background scanner for inbox/sync directories."""
    resolved_sync_dirs = tuple(Path(d).expanduser() for d in (sync_dirs or ()))
    poll_interval = max(1.0, float(interval_seconds))

    def worker() -> None:
        while True:
            time.sleep(poll_interval)
            with contextlib.suppress(Exception):
                schedule_inbox_sync(
                    unibase_path,
                    sync_dirs=resolved_sync_dirs,
                    local_host_id=local_host_id,
                    excluded_host_ids_fn=excluded_host_ids_fn,
                )

    threading.Thread(target=worker, name="metermesh-inbox-scheduler", daemon=True).start()


def sync_inbox_snapshots(
    unibase_path: Path,
    *,
    sync_dirs: tuple[Path, ...] | list[Path] | None = None,
    local_host_id: str | None = None,
    max_bytes: int = MAX_SNAPSHOT_BYTES,
    excluded_host_ids: frozenset[str] | set[str] | None = None,
    excluded_host_ids_fn=None,
) -> list[dict[str, object]]:
    """Ingest incoming .mm.sqlite files from read-only inbox/sync dirs into private immutable cache.

    Never writes to any inbox/sync directory (safe for Docker :ro mounts).
    Runs disk I/O outside _INBOX_LOCK so slow shared mounts never stall read endpoints.
    Returns sanitized diagnostic issues encountered during inbox discovery/validation.
    """
    cache_dir = remotes_cache_dir(unibase_path)
    resolved_local_id = local_host_id or resolve_local_host_id(unibase_path)
    state_key = _inbox_state_key(unibase_path, sync_dirs)

    candidate_dirs: list[Path] = []
    seen_dir_keys: set[str] = set()
    for raw_dir in (default_inbox_dir(unibase_path), *(sync_dirs or ())):
        expanded = Path(raw_dir).expanduser()
        key = str(expanded)
        if key not in seen_dir_keys:
            seen_dir_keys.add(key)
            candidate_dirs.append(expanded)

    issues: list[dict[str, object]] = []
    with _INBOX_SCAN_LOCK:
        with _INBOX_LOCK:
            ignored = _load_ignored_hosts(unibase_path)
        current_files: list[Path] = []

        for directory in candidate_dirs:
            try:
                if not directory.exists() or not directory.is_dir():
                    continue
                entries = sorted(directory.iterdir(), key=lambda p: p.name)
            except OSError as exc:
                issues.append({
                    "kind": "inbox_unreadable",
                    "label": safe_display_label(directory.name, "inbox"),
                    "severity": "warn",
                    "message": sanitize_error(exc) or "Could not read snapshot directory",
                })
                continue
            for entry in entries:
                if entry.name.startswith(".") or not entry.name.endswith(SNAPSHOT_SUFFIX):
                    continue
                if entry.is_symlink():
                    issues.append({
                        "kind": "rejected_snapshot",
                        "label": safe_display_label(entry.name, "snapshot"),
                        "severity": "warn",
                        "message": "Symlink snapshots are not permitted",
                    })
                    continue
                if not entry.is_file():
                    continue
                current_files.append(entry)

        seen_hosts_in_scan: dict[str, tuple[str, str]] = {}  # host_id -> (sha256, label)
        observed_inbox_hosts: set[str] = set()
        excluded_set = frozenset(excluded_host_ids or ())

        for entry in current_files:
            label = safe_display_label(entry.name, "snapshot")
            staging_dir = cache_dir / ".staging"
            staged_path: Path | None = None
            try:
                # Hash safely without following symlinks so same-mtime/size replacements
                # are always detected and cached validation is strictly content-addressed.
                sha256_hex = _hash_inbox_file_nofollow(entry, max_bytes=max_bytes)
                with _INBOX_LOCK:
                    cached = _CONTENT_VALIDATION_CACHE.get(sha256_hex)
                if cached is not None:
                    c_status, c_payload = cached
                    if c_status == "err":
                        issues.append({
                            "kind": "rejected_snapshot",
                            "label": label,
                            "severity": "bad",
                            "message": str(c_payload),
                        })
                        continue
                    validated = dict(c_payload)  # type: ignore[arg-type]
                    h_id = str(validated["host_id"])
                    if h_id == resolved_local_id:
                        issues.append({
                            "kind": "self_skipped",
                            "host_id": h_id,
                            "label": label,
                            "severity": "info",
                            "message": "Skipped local host's own snapshot to avoid double-counting",
                        })
                        continue
                    observed_inbox_hosts.add(h_id)
                    if h_id in excluded_set:
                        issues.append({
                            "kind": "transport_conflict",
                            "host_id": h_id,
                            "label": safe_display_label(validated.get("display_name"), h_id),
                            "severity": "warn",
                            "message": "Host is configured in both peers.json and inbox/sync-dir; HTTP peer transport is authoritative",
                        })
                        continue
                    with _INBOX_LOCK:
                        ignored = _load_ignored_hosts(unibase_path)
                    if h_id in ignored:
                        continue
                    prev = seen_hosts_in_scan.get(h_id)
                    if prev is not None:
                        issues.append({
                            "kind": "duplicate_host",
                            "host_id": h_id,
                            "label": label,
                            "severity": "warn",
                            "message": (
                                "Duplicate snapshot for the same host delivered via multiple files"
                                if prev[0] == sha256_hex
                                else "Conflicting snapshots share the same host_id"
                            ),
                        })
                        continue
                    existing = _read_host_current(cache_dir, cache_dir / h_id)
                    if existing is not None and existing.sha256 == sha256_hex and existing.transport == "inbox":
                        seen_hosts_in_scan[h_id] = (sha256_hex, label)
                        continue
                    # Needs publishing (e.g. winning duplicate was removed or cache was reset).

                _mkdir_private(cache_dir)
                _mkdir_private(staging_dir)
                staged_path = staging_dir / f".stage.{os.getpid()}.{secrets.token_hex(6)}{SNAPSHOT_SUFFIX}"
                staged_sha = _copy_inbox_to_private_staging(entry, staged_path, max_bytes=max_bytes)
                try:
                    validated = validate_snapshot_file(staged_path, max_bytes=max_bytes)
                except SnapshotValidationError as exc:
                    safe_msg = sanitize_error(exc) or "Invalid snapshot file"
                    _remember_content_validation(staged_sha, "err", safe_msg)
                    issues.append({
                        "kind": "rejected_snapshot",
                        "label": label,
                        "severity": "bad",
                        "message": safe_msg,
                    })
                    continue

                _remember_content_validation(staged_sha, "ok", validated)
                h_id = str(validated["host_id"])

                if h_id == resolved_local_id:
                    issues.append({
                        "kind": "self_skipped",
                        "host_id": h_id,
                        "label": label,
                        "severity": "info",
                        "message": "Skipped local host's own snapshot to avoid double-counting",
                    })
                    continue

                observed_inbox_hosts.add(h_id)
                if h_id in excluded_set:
                    issues.append({
                        "kind": "transport_conflict",
                        "host_id": h_id,
                        "label": safe_display_label(validated.get("display_name"), h_id),
                        "severity": "warn",
                        "message": "Host is configured in both peers.json and inbox/sync-dir; HTTP peer transport is authoritative",
                    })
                    continue

                prev = seen_hosts_in_scan.get(h_id)
                if prev is not None:
                    issues.append({
                        "kind": "duplicate_host",
                        "host_id": h_id,
                        "label": label,
                        "severity": "warn",
                        "message": (
                            "Duplicate snapshot for the same host delivered via multiple files"
                            if prev[0] == staged_sha
                            else "Conflicting snapshots share the same host_id"
                        ),
                    })
                    continue

                with _INBOX_LOCK:
                    # Re-check ignored hosts and authoritative HTTP peer ownership under lock
                    # so a concurrent forget_remote_host() or peers.json update can never be
                    # overwritten by an in-flight background inbox scan.
                    if h_id in _load_ignored_hosts(unibase_path):
                        continue
                    current_excluded = (
                        frozenset(excluded_host_ids_fn())
                        if callable(excluded_host_ids_fn)
                        else excluded_set
                    )
                    if h_id in current_excluded:
                        issues.append({
                            "kind": "transport_conflict",
                            "host_id": h_id,
                            "label": safe_display_label(validated.get("display_name"), h_id),
                            "severity": "warn",
                            "message": "Host is configured in both peers.json and inbox/sync-dir; HTTP peer transport is authoritative",
                        })
                        continue
                    seen_hosts_in_scan[h_id] = (staged_sha, label)
                    _publish_staged_snapshot(unibase_path, staged_path, validated, staged_sha, transport="inbox")
                    staged_path = None
            except SnapshotValidationError as exc:
                safe_msg = sanitize_error(exc) or "Invalid snapshot file"
                issues.append({
                    "kind": "rejected_snapshot",
                    "label": label,
                    "severity": "bad",
                    "message": safe_msg,
                })
            except OSError as exc:
                # Transient I/O error: report without poisoning content cache.
                safe_msg = sanitize_error(exc) or "Could not read snapshot file"
                issues.append({
                    "kind": "rejected_snapshot",
                    "label": label,
                    "severity": "bad",
                    "message": safe_msg,
                })
            finally:
                if staged_path is not None and staged_path.exists():
                    with contextlib.suppress(OSError):
                        staged_path.unlink()

        with _INBOX_LOCK:
            _LAST_INBOX_ISSUES[state_key] = [dict(item) for item in issues]
            _LAST_INBOX_HOST_IDS[state_key] = frozenset(observed_inbox_hosts)
            _INBOX_INITIAL_SCAN_DONE.add(state_key)

    return issues


def list_remote_hosts(
    unibase_path: Path,
    *,
    sync_dirs: tuple[Path, ...] | list[Path] | None = None,
    local_host_id: str | None = None,
    run_inbox_sync: bool = True,
) -> tuple[list[RemoteHostRecord], list[dict[str, object]]]:
    issues: list[dict[str, object]] = []
    if run_inbox_sync:
        issues.extend(sync_inbox_snapshots(unibase_path, sync_dirs=sync_dirs, local_host_id=local_host_id))
    else:
        issues.extend(get_last_inbox_issues(unibase_path, sync_dirs=sync_dirs))

    cache_dir = remotes_cache_dir(unibase_path)
    ignored = _load_ignored_hosts(unibase_path)
    records: list[RemoteHostRecord] = []
    if cache_dir.is_dir() and not cache_dir.is_symlink():
        for child in sorted(cache_dir.iterdir(), key=lambda p: p.name):
            if child.name.startswith(".") or not child.is_dir() or child.is_symlink():
                continue
            try:
                h_id = validate_host_id(child.name)
            except SnapshotValidationError:
                continue
            if h_id in ignored:
                continue
            if local_host_id and h_id == local_host_id:
                continue
            record = _read_host_current(cache_dir, child)
            if record is not None:
                records.append(record)
    records.sort(key=lambda item: item.host_id)
    return records, issues


def forget_remote_host(
    unibase_path: Path,
    host_id: str,
    confirmation: str,
) -> dict[str, object]:
    """Delete a cached remote host from this reader safely and prevent inbox resurrection."""
    validated_id = validate_host_id(host_id)
    expected = f"FORGET {validated_id}"
    if confirmation != expected:
        raise ValueError(f"Type {expected} to confirm.")

    with _INBOX_LOCK, _ignored_hosts_flock(unibase_path):
        cache_dir = remotes_cache_dir(unibase_path)
        host_dir = cache_dir / validated_id
        existing = _read_host_current(cache_dir, host_dir) if host_dir.is_dir() and not host_dir.is_symlink() else None
        ignored = _load_ignored_hosts(unibase_path)
        ignored[validated_id] = {
            "forgotten_at": utc_now(),
            "display_name": existing.display_name if existing else validated_id,
        }
        _save_ignored_hosts(unibase_path, ignored)

        residual: list[str] = []
        cleanup_error: str | None = None
        if host_dir.exists() or host_dir.is_symlink():
            try:
                _verify_contained_dir(cache_dir, host_dir)
            except SnapshotValidationError as exc:
                # Refuse to follow or recursively delete through a symlinked/escaped path.
                cleanup_error = sanitize_error(exc)
                residual.append(validated_id)
            else:
                # Remove only direct non-symlink files inside the verified host directory.
                try:
                    for entry in sorted(host_dir.iterdir(), key=lambda p: p.name):
                        if entry.is_symlink() or not entry.is_file():
                            residual.append(safe_display_label(entry.name, "entry"))
                            continue
                        try:
                            entry.unlink()
                        except OSError:
                            residual.append(safe_display_label(entry.name, "file"))
                    if not residual:
                        host_dir.rmdir()
                except OSError as exc:
                    cleanup_error = sanitize_error(exc)
                    if not residual:
                        residual.append(validated_id)

    result: dict[str, object] = {
        "host_id": validated_id,
        "forgotten": True,
        "residual_files": residual,
    }
    if cleanup_error:
        result["cleanup_error"] = cleanup_error
    return result


def is_host_ignored(unibase_path: Path, host_id: str) -> bool:
    """Return True if host_id is currently recorded in ignored_hosts.json."""
    try:
        validated_id = validate_host_id(host_id)
    except SnapshotValidationError:
        return False
    with _INBOX_LOCK:
        return validated_id in _load_ignored_hosts(unibase_path)


def list_ignored_hosts(unibase_path: Path) -> list[dict[str, object]]:
    """Return a sanitized list of forgotten hosts."""
    with _INBOX_LOCK:
        ignored = _load_ignored_hosts(unibase_path)
    items: list[dict[str, object]] = []
    for raw_id, meta in sorted(ignored.items()):
        try:
            h_id = validate_host_id(raw_id)
        except SnapshotValidationError:
            continue
        items.append({
            "host_id": h_id,
            "display_name": safe_display_label(meta.get("display_name"), h_id),
            "forgotten_at": str(meta.get("forgotten_at") or ""),
        })
    return items


def unforget_remote_host(unibase_path: Path, host_id: str) -> dict[str, object]:
    """Remove host_id from ignored_hosts.json so future inbox scans or peer pulls can restore it."""
    validated_id = validate_host_id(host_id)
    with _INBOX_LOCK, _ignored_hosts_flock(unibase_path):
        ignored = _load_ignored_hosts(unibase_path)
        was_forgotten = validated_id in ignored
        if was_forgotten:
            ignored.pop(validated_id, None)
            _save_ignored_hosts(unibase_path, ignored)
    return {
        "host_id": validated_id,
        "forgotten": False,
        "was_forgotten": was_forgotten,
    }


def _available_attach_slots(conn: sqlite3.Connection, product_cap: int = DEFAULT_MAX_ATTACHED_REMOTES) -> int:
    limit_const = getattr(sqlite3, "SQLITE_LIMIT_ATTACHED", None)
    if limit_const is not None and hasattr(conn, "getlimit"):
        try:
            # SQLITE_LIMIT_ATTACHED counts attached databases separately from main/temp.
            sqlite_limit = int(conn.getlimit(limit_const))
            return min(product_cap, max(sqlite_limit, 0))
        except sqlite3.Error:
            pass
    return product_cap


def _build_unified_cte(
    *,
    include_local: bool,
    attached: list[tuple[str, str]],  # (host_id, schema_alias)
) -> tuple[str, tuple[object, ...]]:
    col_list = ", ".join(ACTIVE_EVENT_COLUMNS)
    branches: list[str] = []
    params: list[object] = []
    if include_local:
        branches.append(f"select ? as host, {col_list} from main.active_events")
        params.append("local")
    for host_id, alias in attached:
        branches.append(f"select ? as host, {col_list} from {alias}.active_events")
        params.append(host_id)
    if not branches:
        branches.append(f"select ? as host, {col_list} from main.active_events where 1 = 0")
        params.append("local")
    cte_sql = "with unified_active_events as (" + " union all ".join(branches) + ") "
    return cte_sql, tuple(params)


@contextlib.contextmanager
def open_federated_connection(
    unibase_path: Path,
    *,
    host: str = "all",
    sync_dirs: tuple[Path, ...] | list[Path] | None = None,
    local_host_id: str | None = None,
    local_display_name: str | None = None,
    max_attached: int = DEFAULT_MAX_ATTACHED_REMOTES,
    run_inbox_sync: bool = False,
) -> Iterator[FederatedReadContext]:
    """Open main Unibase read-only and attach validated remote snapshots within SQLite limits.

    By default reads the already-published private cache without synchronously hashing
    inbox directories; background/explicit scans update the cache asynchronously.
    """
    unibase_path = Path(unibase_path).expanduser()
    resolved_local_id = local_host_id or resolve_local_host_id(unibase_path)
    resolved_local_name = local_display_name or resolve_local_display_name()
    all_remotes, issues = list_remote_hosts(
        unibase_path,
        sync_dirs=sync_dirs,
        local_host_id=resolved_local_id,
        run_inbox_sync=run_inbox_sync,
    )

    requested_host = normalize_host_scope(host)
    remote_by_id = {record.host_id: record for record in all_remotes}

    conn = sqlite3.connect(
        _sqlite_ro_uri(unibase_path),
        uri=True,
        timeout=30,
        check_same_thread=False,
        factory=ClosingConnection,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("pragma foreign_keys = on")
    conn.execute("pragma trusted_schema = off")
    conn.execute("pragma query_only = on")
    conn.execute("pragma busy_timeout = 30000")

    try:
        effective_cap = _available_attach_slots(conn, product_cap=max_attached)

        # Select requested host FIRST before capping so targeting a specific remote
        # always uses just 1 attach slot and never falls back to an unrelated host.
        if requested_host == "local":
            effective_host = "local"
            selected_remotes: list[RemoteHostRecord] = []
        elif requested_host in remote_by_id:
            if effective_cap >= 1:
                effective_host = requested_host
                selected_remotes = [remote_by_id[requested_host]]
            else:
                # Cannot attach any remote host; fall back honestly to local only.
                effective_host = "local"
                selected_remotes = []
                issues.append({
                    "kind": "attach_limit_reached",
                    "host_id": requested_host,
                    "label": remote_by_id[requested_host].display_name,
                    "severity": "warn",
                    "message": "No SQLite attachment slots available for remote hosts",
                })
        else:
            effective_host = "all"
            selected_remotes = list(all_remotes[:effective_cap])
            if len(all_remotes) > effective_cap:
                issues.append({
                    "kind": "attach_limit_reached",
                    "label": "Remote snapshots",
                    "severity": "warn",
                    "message": (
                        f"Showing {effective_cap} of {len(all_remotes)} remote hosts "
                        f"(SQLite attachment cap)"
                    ),
                })

        attached_pairs: list[tuple[str, str]] = []
        actually_attached: list[RemoteHostRecord] = []
        for idx, record in enumerate(selected_remotes):
            alias = f"r{idx}"
            try:
                conn.execute(f"attach database ? as {alias}", (_sqlite_ro_uri(record.snapshot_path),))
                attached_pairs.append((record.host_id, alias))
                actually_attached.append(record)
            except (sqlite3.Error, OSError) as exc:
                issues.append({
                    "kind": "attach_failed",
                    "host_id": record.host_id,
                    "label": record.display_name,
                    "severity": "bad",
                    "message": sanitize_error(exc) or "Could not attach cached host snapshot",
                })

        include_local = effective_host in {"all", "local"}
        if effective_host not in {"all", "local"} and not actually_attached:
            # Targeted remote ATTACH failed; fall back honestly to "local" so we never
            # report host="all" while silently omitting other healthy remote hosts.
            effective_host = "local"
            include_local = True

        cte_sql, cte_params = _build_unified_cte(include_local=include_local, attached=attached_pairs)
        version_fingerprint = tuple((record.host_id, record.version) for record in actually_attached)

        yield FederatedReadContext(
            conn=conn,
            host=effective_host,
            requested_host=requested_host,
            local_host_id=resolved_local_id,
            local_display_name=resolved_local_name,
            attached_remotes=tuple(actually_attached),
            all_remotes=tuple(all_remotes),
            remote_issues=tuple(issues),
            cte_sql=cte_sql,
            cte_params=cte_params,
            version_fingerprint=version_fingerprint,
            attached_sources=(("local", "main"), *attached_pairs) if include_local else tuple(attached_pairs),
        )
    finally:
        conn.close()
