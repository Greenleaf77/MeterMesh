"""Immutable, same-host snapshots of the normalized Unibase usage projection."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import sys
import tempfile
import threading
import unicodedata
import uuid
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass
from itertools import zip_longest
from pathlib import Path

import antigravity_usage
import claude_usage
import cliproxy_usage
import codex_usage
import opencode_usage
import zcode_usage
from host_snapshots import (
    SnapshotValidationError,
    _host_id_file,
    _read_host_id_file,
    resolve_local_host_id,
    validate_host_id,
)
from unibase import (
    CLIPROXY_SESSION_IDLE_GAP_SECONDS, EVENT_TOKEN_COLUMNS, OPERATION_LOCKS, PROVIDERS, SOURCE_PRIORITIES, DiscoveredSource, OperationConflict,
    Unibase, advisory_unibase_write_lock, event_payload_hash, resolve_unibase_path, stable_id, utc_now,
)
from usage_history import MAX_EVENT_COST_USD

KEY_SCHEMA_VERSIONS = {
    adapter.__name__.removesuffix("_usage"): adapter.KEY_SCHEMA_VERSION
    for adapter in (codex_usage, claude_usage, opencode_usage, antigravity_usage, zcode_usage, cliproxy_usage)
}
FORMAT_VERSION = "1"
SUFFIX = ".mmarchive.sqlite"
CATALOG = "catalog.json"
DIRECTORY_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
)
READ_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
_POSIX_ARCHIVES_SUPPORTED = (
    hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
    and hasattr(os, "getuid")
    and hasattr(os, "fchmod")
)
_SUMMARY_SHA_CACHE_LOCK = threading.Lock()
_SUMMARY_SHA_CACHE: dict[tuple, str] = {}
_SUMMARY_SHA_CACHE_MAX = 128
HEX_DIGEST = re.compile(r"[0-9a-f]{64}")
UTC_TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?(?:Z|\+00:00)")
TARIFF_KEY = ("model", "source", "input", "cache_read", "cache_write", "output", "cache_write_1h")
TARIFF_COLUMNS = ("id", "model", "source", "observed_at", *TARIFF_KEY[2:])
VARIANT_COLUMNS = (
    "provider", "event_key", "stream_id", "timestamp_utc", "occurred_at", "model", "native_provider_id",
    "semantics", "classification", "failed", *EVENT_TOKEN_COLUMNS, "claude_message_complete", "cost_usd",
    "cost_kind", "payload_hash", "key_schema_version", "origin_priority", "frozen_tariff_id", "frozen_cost_usd",
)
COVERED_COLUMNS = (
    "provider", "fingerprint_type", "file_digest_sha256", "rollout_id_hash", "byte_size", "event_count", "max_occurred_at",
)
META_KEYS = frozenset("""
    format_version archive_id origin_host_id created_at source_generation range_from_utc range_to_utc
    cutoff_before_utc covered_providers key_schema_versions archived_conflict_count variant_count stream_count
    tariff_count frozen_estimate_count covered_file_count logical_content_sha256
""".split())
SCHEMA = f"""
create table archive_meta (key text primary key, value text not null) without rowid;
create table archived_streams (id integer primary key, stream_key text not null unique);
create table archived_tariffs (
    id integer primary key, model text not null, source text not null, observed_at text not null,
    input real not null, cache_read real not null, cache_write real not null, output real not null,
    cache_write_1h real not null, unique({', '.join(TARIFF_KEY)})
);
create table archived_variants (
    provider text not null, event_key text not null, stream_id integer not null,
    timestamp_utc text not null, occurred_at integer not null, model text not null, native_provider_id text,
    semantics text not null, classification text not null, failed integer not null,
    {''.join(f'{column} integer not null, ' for column in EVENT_TOKEN_COLUMNS)}
    claude_message_complete integer not null, cost_usd real, cost_kind text not null,
    payload_hash blob not null, key_schema_version integer not null, origin_priority integer not null,
    frozen_tariff_id integer, frozen_cost_usd real, primary key(provider, event_key)
) without rowid;
create table archived_covered_files (
    provider text not null, fingerprint_type text not null, file_digest_sha256 text not null,
    rollout_id_hash text not null, byte_size integer not null, event_count integer not null,
    max_occurred_at integer not null, primary key({', '.join(COVERED_COLUMNS[:4])})
) without rowid;
"""

RESOLVED_VARIANTS = """
    select v.*, s.stream_key from archived_variants v
    join archived_streams s on s.id = v.stream_id
"""
VARIANT_ORDER = " order by v.provider, v.event_key"
VERIFICATION_SCOPE = "Verified for MeterMesh usage statistics. Keep an off-disk copy and retain any provider transcripts or app state you need."


class ArchiveError(ValueError):
    """A catalog, archive or restore did not meet the format or safety contract."""


class ArchiveHostMismatch(ArchiveError):
    """The archive or projection belongs to a different local host."""


_CATALOG_LOCK_GUARD = threading.Lock()
_CATALOG_LOCKS: dict[str, threading.RLock] = {}
_CATALOG_LOCK_FDS: dict[str, list] = {}


@contextmanager
def _archive_catalog_lock(unibase_path: Path, *, blocking: bool = True):
    """Serialize all accesses to `<dir>/archives/catalog.json` across threads and processes,
    even when multiple Unibase files share the same directory."""
    parent = Path(unibase_path).expanduser().resolve().parent
    lock_path = parent / ".metermesh-archives.lock"
    key = str(lock_path)
    with _CATALOG_LOCK_GUARD:
        tlock = _CATALOG_LOCKS.setdefault(key, threading.RLock())
    if not tlock.acquire(blocking=blocking):
        raise OperationConflict("The archive catalog is currently in use")
    try:
        state = _CATALOG_LOCK_FDS.get(key)
        if state is not None:
            state[1] += 1
            try:
                yield
            finally:
                state[1] -= 1
            return
        try:
            import fcntl
        except ImportError:
            yield
            return
        parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(lock_path, flags, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ArchiveError("Archive catalog lock path must be a regular file")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            except BlockingIOError as exc:
                raise OperationConflict("The archive catalog is currently in use") from exc
            _CATALOG_LOCK_FDS[key] = [fd, 1]
            try:
                yield
            finally:
                _CATALOG_LOCK_FDS.pop(key, None)
                with suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            with suppress(OSError):
                os.close(fd)
    finally:
        tlock.release()


def _database_has_indexed_events(database: Unibase) -> bool:
    with database.connect(readonly=True) as conn:
        return bool(
            conn.execute("select 1 from active_events limit 1").fetchone()
            or conn.execute("select 1 from event_variants limit 1").fetchone()
        )


def _local_host(database: Unibase, host_id: str | None, *, allow_initial_create_bind: bool = False) -> str:
    try:
        explicit = host_id or os.environ.get("METERMESH_HOST_ID")
        persisted = _read_host_id_file(_host_id_file(database.path))
        if not persisted and explicit and not allow_initial_create_bind and _database_has_indexed_events(database):
            raise ArchiveHostMismatch("Only an empty Unibase can adopt an archive host ID")
        return resolve_local_host_id(database.path, cli_value=host_id, require_persist=True, bind_explicit=True)
    except SnapshotValidationError as exc:
        raise ArchiveHostMismatch(str(exc)) from exc


def _json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _uuid(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f-]{36}", value):
        raise ArchiveError("Invalid archive ID")
    try:
        canonical = str(uuid.UUID(value))
    except ValueError:
        raise ArchiveError("Invalid archive ID") from None
    if canonical != value:
        raise ArchiveError("Invalid archive ID")
    return value


def _sha256(value) -> bool:
    return isinstance(value, str) and HEX_DIGEST.fullmatch(value) is not None


def _timestamp(value: str) -> dt.datetime:
    if not isinstance(value, str) or UTC_TIMESTAMP.fullmatch(value) is None:
        raise ArchiveError("Invalid archive UTC timestamp")
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ArchiveError("Invalid archive UTC timestamp") from None


def _utc_text(value: dt.datetime) -> str:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _time_key(value: str) -> tuple[int, int]:
    instant = _timestamp(value)
    return int(instant.replace(microsecond=0).timestamp()), Unibase._timestamp_instant_ns(0, value.replace("+00:00", "Z"))


def _cutoff(value: str | None) -> tuple[str, int | None]:
    if value is None:
        return "", None
    try:
        day = dt.date.fromisoformat(value)
        if day.isoformat() != value:
            raise ValueError
    except (TypeError, ValueError):
        raise ArchiveError("Archive cutoff must be a valid YYYY-MM-DD date") from None
    instant = dt.datetime.combine(day, dt.time.min, dt.timezone.utc)
    return _utc_text(instant), int(instant.timestamp())


def _identifier(value, *, namespaced: bool = False) -> bool:
    if not isinstance(value, str) or not 1 <= len(value) <= 500:
        return False
    if "\\" in value or any(unicodedata.category(char).startswith("C") for char in value):
        return False
    if value.strip() != value or re.match(r"^(?:[A-Za-z]:[/\\]|(?:file|https?|ssh|data):|~[/\\])", value, re.I):
        return False
    if "/" in value:
        if re.search(r"\.(?:jsonl?(?:\.zst)?|sqlite3?|db|txt|log)$", value, re.I):
            return False
        return namespaced and all(
            re.fullmatch(r"[\w][\w.+@:-]*", segment)
            for segment in value.split("/")
        )
    return value not in (".", "..")


def _cost(value) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and 0 <= value <= MAX_EVENT_COST_USD


@contextmanager
def _archive_directory(db_path: Path, *, create: bool = False):
    root = db_path.parent / "archives"
    if not _POSIX_ARCHIVES_SUPPORTED:
        if create or root.exists():
            raise ArchiveError("Local archive snapshots require a POSIX filesystem (macOS, Linux, WSL, or Docker)")
        yield None
        return
    if create:
        try:
            root.mkdir(mode=0o700)
            parent_fd = os.open(root.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NONBLOCK)
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
        except FileExistsError:
            pass
    try:
        fd = os.open(root, DIRECTORY_FLAGS)
    except FileNotFoundError:
        if create:
            raise
        yield None
        return
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ArchiveError("MeterMesh archives directory must be owner-only (0700)")
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _regular_file(dir_fd: int, name: str):
    fd = os.open(name, READ_FLAGS, dir_fd=dir_fd)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ArchiveError("Archive input must be a regular file")
        yield handle


def _stat_signature(info) -> tuple:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _copy_consistent(dir_fd: int, name: str, output: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    with _regular_file(dir_fd, name) as source, output.open("xb") as target:
        initial = _stat_signature(os.fstat(source.fileno()))
        size = 0
        while chunk := source.read(1024 * 1024):
            target.write(chunk)
            digest.update(chunk)
            size += len(chunk)
        if (size != initial[2] or initial != _stat_signature(os.fstat(source.fileno()))
                or initial != _stat_signature(os.stat(name, dir_fd=dir_fd, follow_symlinks=False))):
            raise ArchiveError("File changed while being read")
    return digest.hexdigest(), size


def _schema_signature(conn) -> dict:
    if conn.execute("select 1 from sqlite_schema where type != 'table' and sql is not null limit 1").fetchone():
        raise ArchiveError("Unexpected archive schema object")
    tables = dict(conn.execute("select name, sql from sqlite_schema where type = 'table'"))
    expected_names = {"archive_meta", "archived_streams", "archived_tariffs", "archived_variants", "archived_covered_files"}
    table_sql = {table: " ".join(sql.lower().split()) for table, sql in tables.items()}
    if set(tables) != expected_names or any(
        not sql.startswith("create table ") or not sql.endswith((")", ") without rowid"))
        or re.search(r"\bcollate\b", sql) is not None
        for sql in table_sql.values()
    ):
        raise ArchiveError("Invalid archive table allowlist")
    return {
        table: (
            table_sql[table].endswith(" without rowid"),
            tuple(tuple(row)[1:] for row in conn.execute(f"pragma main.table_xinfo({table})")),
            sorted(
                tuple(
                    (index_col[2], index_col[3], index_col[4], index_col[5])
                    for index_col in conn.execute("select * from pragma_index_xinfo(?)", (index[1],))
                )
                for index in conn.execute(f"pragma main.index_list({table})") if index[2]
            ),
        )
        for table in sorted(tables)
    }


with closing(sqlite3.connect(":memory:")) as _schema_conn:
    _schema_conn.executescript(SCHEMA)
    SCHEMA_SIGNATURE = _schema_signature(_schema_conn)


def _logical_digest(conn, meta: dict, tariffs: dict) -> str:
    digest = hashlib.sha256()
    digest.update((_json({key: value for key, value in meta.items() if key != "logical_content_sha256"}) + "\n").encode())
    for row in conn.execute("select * from archived_tariffs order by " + ", ".join(TARIFF_KEY)):
        digest.update((_json([row[key] for key in TARIFF_COLUMNS[1:]]) + "\n").encode())
    for row in conn.execute(RESOLVED_VARIANTS + VARIANT_ORDER):
        digest.update((_json([
            row[column] for column in VARIANT_COLUMNS
            if column not in ("stream_id", "payload_hash", "frozen_tariff_id")
        ] + [
            row["stream_key"], row["payload_hash"].hex(), tariffs.get(row["frozen_tariff_id"]),
        ]) + "\n").encode())
    for row in conn.execute("select * from archived_covered_files order by " + ", ".join(COVERED_COLUMNS[:4])):
        digest.update((_json(tuple(row)) + "\n").encode())
    return digest.hexdigest()


def _validate_archive(conn) -> dict:
    if _schema_signature(conn) != SCHEMA_SIGNATURE:
        raise ArchiveError("Invalid archive table columns or layout")
    if [row[0] for row in conn.execute("pragma quick_check")] != ["ok"]:
        raise ArchiveError("Archive SQLite integrity check failed")
    meta = dict(conn.execute("select key, value from archive_meta"))
    if meta.keys() != META_KEYS or any(type(value) is not str for value in meta.values()):
        raise ArchiveError("Invalid archive metadata")
    if meta["format_version"] != FORMAT_VERSION:
        raise ArchiveError("Unsupported archive format")
    _uuid(meta["archive_id"])
    if validate_host_id(meta["origin_host_id"]) != meta["origin_host_id"]:
        raise ArchiveError("Invalid archive origin host ID")
    _timestamp(meta["created_at"])
    cutoff = int(_timestamp(meta["cutoff_before_utc"]).timestamp()) if meta["cutoff_before_utc"] else None
    providers = json.loads(meta["covered_providers"])
    if not isinstance(providers, list) or providers != sorted(set(providers)) or not set(providers) <= set(PROVIDERS):
        raise ArchiveError("Invalid archive providers")
    versions = json.loads(meta["key_schema_versions"])
    if (versions != {provider: KEY_SCHEMA_VERSIONS[provider] for provider in providers}
            or any(type(version) is not int for version in versions.values())):
        raise ArchiveError("Incompatible archive key schema")
    tariffs = {}
    for row in conn.execute("select * from archived_tariffs"):
        if (row["id"] < 1 or not _identifier(row["model"], namespaced=True) or not _identifier(row["source"])
                or any(not isinstance(row[key], (int, float)) or not math.isfinite(row[key]) or row[key] < 0
                       for key in TARIFF_KEY[2:])):
            raise ArchiveError("Invalid archive tariff")
        _timestamp(row["observed_at"])
        tariffs[row["id"]] = tuple(row[key] for key in TARIFF_KEY)
    streams = {row["id"]: row["stream_key"] for row in conn.execute("select * from archived_streams")}
    if any(stream_id < 1 or not _identifier(stream) for stream_id, stream in streams.items()):
        raise ArchiveError("Invalid archive stream")
    used_streams, used_tariffs, seen_providers = set(), set(), set()
    variant_count = frozen_count = 0
    first = last = None
    for row in conn.execute("select * from archived_variants"):
        provider = row["provider"]
        if provider not in providers or type(row["key_schema_version"]) is not int or row["key_schema_version"] != versions[provider]:
            raise ArchiveError("Unexpected archive provider or key schema")
        if row["origin_priority"] not in SOURCE_PRIORITIES.values() or type(row["origin_priority"]) is not int:
            raise ArchiveError("Invalid archive origin priority")
        stream_id = row["stream_id"]
        if type(stream_id) is not int or stream_id not in streams:
            raise ArchiveError("Unresolved archive stream")
        used_streams.add(stream_id)
        seen_providers.add(provider)
        if (not _identifier(row["model"], namespaced=True)
                or any(not _identifier(row[key]) for key in ("event_key", "semantics", "classification"))
                or (row["native_provider_id"] is not None and not _identifier(row["native_provider_id"], namespaced=True))):
            raise ArchiveError("Invalid archive event identifier")
        instant = _time_key(row["timestamp_utc"])
        occurred_at = row["occurred_at"]
        if (type(occurred_at) is not int or occurred_at not in (instant[0], instant[0] + int(instant[0] < 0 and bool(instant[1])))
                or (cutoff is not None and occurred_at >= cutoff)):
            raise ArchiveError("Invalid archive event time")
        if any(type(row[key]) is not int or row[key] < 0 for key in EVENT_TOKEN_COLUMNS):
            raise ArchiveError("Invalid archive token counts")
        if any(type(row[key]) is not int or row[key] not in (0, 1) for key in ("failed", "claude_message_complete")):
            raise ArchiveError("Invalid archive event flags")
        if not ((row["cost_kind"] == "recorded" and _cost(row["cost_usd"]))
                or (row["cost_kind"] == "unavailable" and row["cost_usd"] is None)):
            raise ArchiveError("Invalid archive recorded cost")
        tariff_id, cost = row["frozen_tariff_id"], row["frozen_cost_usd"]
        if (tariff_id is None) != (cost is None):
            raise ArchiveError("Incomplete archive frozen estimate")
        if tariff_id is not None:
            if type(tariff_id) is not int or tariff_id not in tariffs or not _cost(cost):
                raise ArchiveError("Invalid archive frozen estimate")
            used_tariffs.add(tariff_id)
            frozen_count += 1
        payload_hash = row["payload_hash"]
        if (not isinstance(payload_hash, bytes) or len(payload_hash) != 32
                or event_payload_hash(dict(row, stream_key=streams[stream_id])) != payload_hash.hex()):
            raise ArchiveError("Archive event payload hash mismatch")
        first = instant if first is None else min(first, instant)
        last = instant if last is None else max(last, instant)
        variant_count += 1
    if used_streams != streams.keys() or used_tariffs != tariffs.keys() or seen_providers != set(providers):
        raise ArchiveError("Unreferenced archive stream, tariff or provider")
    covered_count = 0
    for row in conn.execute("select * from archived_covered_files"):
        if (row["provider"] not in seen_providers or row["fingerprint_type"] != "sha256"
                or not _sha256(row["file_digest_sha256"])
                or (not _sha256(row["rollout_id_hash"]) if row["provider"] == "codex" else row["rollout_id_hash"] != "")
                or type(row["byte_size"]) is not int or row["byte_size"] <= 0
                or type(row["event_count"]) is not int or row["event_count"] <= 0
                or type(row["max_occurred_at"]) is not int
                or (cutoff is not None and row["max_occurred_at"] >= cutoff)):
            raise ArchiveError("Invalid archive file fingerprint")
        covered_count += 1
    counts = {
        "variant_count": variant_count, "stream_count": len(streams), "tariff_count": len(tariffs),
        "frozen_estimate_count": frozen_count, "covered_file_count": covered_count,
    }
    if (any(meta[key] != str(value) for key, value in counts.items())
            or not all(re.fullmatch(r"0|[1-9][0-9]{0,18}", meta[key]) for key in ("source_generation", "archived_conflict_count"))
            or int(meta["archived_conflict_count"]) > variant_count):
        raise ArchiveError("Archive metadata counts disagree with contents")
    for key, actual in (("range_from_utc", first), ("range_to_utc", last)):
        if (actual is None and meta[key]) or (actual is not None and _time_key(meta[key]) != actual):
            raise ArchiveError("Archive metadata range disagrees with contents")
    if meta["logical_content_sha256"] != _logical_digest(conn, meta, tariffs):
        raise ArchiveError("Archive logical content digest mismatch")
    return meta


@dataclass
class Archive:
    conn: sqlite3.Connection
    meta: dict
    sha256: str
    byte_size: int
    copy: Path

    @property
    def archive_id(self) -> str:
        return self.meta["archive_id"]

    def events(self, provider: str | None = None):
        where, params = (" where v.provider = ?", (provider,)) if provider is not None else ("", ())
        for row in self.conn.execute(RESOLVED_VARIANTS + where + VARIANT_ORDER, params):
            yield dict(row, payload_hash=row["payload_hash"].hex())

    def covered_files(self):
        return self.conn.execute("select * from archived_covered_files")


@contextmanager
def _read_archive(dir_fd: int, name: str, *, expected_sha: str | None = None):
    with tempfile.TemporaryDirectory(prefix="metermesh-archive-read-") as directory:
        copy = Path(directory) / "archive.sqlite"
        try:
            digest, size = _copy_consistent(dir_fd, name, copy)
            if expected_sha is not None and expected_sha != digest:
                raise ArchiveError("Archive file SHA-256 differs from catalog")
            with copy.open("rb") as handle:
                header = handle.read(100)
            if not header.startswith(b"SQLite format 3\x00") or header[18:20] != b"\x01\x01":
                raise ArchiveError("Archive must be a standalone SQLite database in rollback journal mode")
            conn = sqlite3.connect(copy.as_uri() + "?mode=ro&immutable=1", uri=True)
        except (OSError, sqlite3.Error) as exc:
            raise ArchiveError("Could not open regular archive file") from exc
        with closing(conn):
            conn.execute("pragma trusted_schema = off")
            conn.execute("pragma query_only = on")
            conn.row_factory = sqlite3.Row
            try:
                meta = _validate_archive(conn)
            except ArchiveError:
                raise
            except (ValueError, TypeError, OverflowError, sqlite3.Error) as exc:
                raise ArchiveError("Invalid or corrupt archive contents") from exc
            yield Archive(conn, meta, digest, size, copy)


def _load_catalog(dir_fd: int | None) -> dict:
    empty = {"catalog_revision": 0, "archives": {}, "retired": []}
    if dir_fd is None:
        return empty
    try:
        with _regular_file(dir_fd, CATALOG) as handle:
            catalog = json.load(handle)
    except FileNotFoundError:
        return empty
    except (OSError, ValueError, RecursionError) as exc:
        raise ArchiveError("Invalid archive catalog") from exc
    if (
        not isinstance(catalog, dict) or catalog.keys() != empty.keys()
        or type(catalog["catalog_revision"]) is not int or catalog["catalog_revision"] < 0
        or not isinstance(catalog["archives"], dict) or not isinstance(catalog["retired"], list)
    ):
        raise ArchiveError("Invalid archive catalog")
    for archive_id, entry in catalog["archives"].items():
        _uuid(archive_id)
        required_keys = {"sha256", "enabled", "verification", "verified_at"}
        allowed_keys = required_keys | {"integrity_verified_at"}
        if (
            not isinstance(entry, dict)
            or not (required_keys <= set(entry) <= allowed_keys)
            or not _sha256(entry["sha256"]) or type(entry["enabled"]) is not bool
            or entry["verification"] not in ("events_verified", "integrity_verified")
        ):
            raise ArchiveError("Invalid catalog archive entry")
        _timestamp(entry["verified_at"])
        if "integrity_verified_at" in entry:
            _timestamp(entry["integrity_verified_at"])
    for fingerprint in catalog["retired"]:
        if (
            not isinstance(fingerprint, list) or len(fingerprint) != 4 or fingerprint[:2] != ["codex", "sha256"]
            or not all(_sha256(item) for item in fingerprint[2:])
        ):
            raise ArchiveError("Invalid retired Codex fingerprint")
    return catalog


def _write_catalog(dir_fd: int, catalog: dict) -> None:
    filename = f".catalog-{uuid.uuid4()}.tmp"
    fd = os.open(filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
    try:
        catalog["catalog_revision"] += 1
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(_json(catalog) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(filename, CATALOG, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        os.fsync(dir_fd)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(filename, dir_fd=dir_fd)


def _publish(dir_fd: int, source: Path, archive_id: str) -> None:
    # Staging lives on the archive filesystem. Neither the destination nor a
    # dangling symlink can be overwritten by hard-link publication.
    source_dir_fd = os.open(source.parent, DIRECTORY_FLAGS)
    try:
        with _regular_file(source_dir_fd, source.name) as handle:
            os.fchmod(handle.fileno(), 0o400)
            os.fsync(handle.fileno())
        os.link(source.name, archive_id + SUFFIX, src_dir_fd=source_dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)
        os.fsync(dir_fd)
    finally:
        os.close(source_dir_fd)


def _check_identity(archive: Archive, host_id: str, archive_id: str | None = None) -> None:
    if archive.meta["origin_host_id"] != host_id:
        raise ArchiveHostMismatch("Archive origin_host_id differs from the local host ID")
    if archive_id is not None and archive.archive_id != archive_id:
        raise ArchiveError("Archive ID differs from catalog")


@contextmanager
def _enabled_archives(dir_fd, catalog: dict, local_host_id: str | None):
    with ExitStack() as stack:
        enabled = {}
        for archive_id, entry in sorted(catalog["archives"].items()):
            if entry["enabled"]:
                try:
                    archive = stack.enter_context(_read_archive(dir_fd, archive_id + SUFFIX, expected_sha=entry["sha256"]))
                    _check_identity(archive, local_host_id, archive_id)
                except ArchiveHostMismatch:
                    raise
                except (ArchiveError, OSError, sqlite3.Error) as exc:
                    raise ArchiveError(f"Enabled archive {archive_id}: {exc}") from exc
                enabled[archive_id] = archive
        yield enabled


def _fingerprint(row) -> tuple:
    return tuple(row[key] for key in COVERED_COLUMNS[:4])


def _retired_coverage(catalog: dict, archives: dict[str, Archive]) -> set[tuple]:
    retired = {tuple(item) for item in catalog["retired"]}
    return retired & {_fingerprint(row) for archive in archives.values() for row in archive.covered_files()}


def _retired_rollout_map(catalog: dict, archives: dict[str, Archive]) -> dict[str, list[str]]:
    mapping: dict[str, set[str]] = {}
    for row in _retired_coverage(catalog, archives):
        mapping.setdefault(row[3], set()).add(row[2])
    return {rhash: sorted(digests) for rhash, digests in sorted(mapping.items())}


def _all_retired_rollout_map(catalog: dict) -> dict[str, list[str]]:
    mapping: dict[str, set[str]] = {}
    for row in catalog["retired"]:
        mapping.setdefault(row[3], set()).add(row[2])
    return {rhash: sorted(digests) for rhash, digests in sorted(mapping.items())}


def revoke_codex_rollout_retirement(database: Unibase, observed_hashes: dict[str, str]) -> int:
    """Revoke retired Codex rollout entries whose live file content_hash has changed."""
    if not observed_hashes:
        return 0
    removed = 0
    with _archive_catalog_lock(database.path):
        with _archive_directory(database.path, create=False) as dir_fd:
            catalog = _load_catalog(dir_fd) if dir_fd is not None else None
            previous_revision = catalog["catalog_revision"] if catalog is not None else 0
            if catalog is not None and catalog["retired"]:
                kept = []
                for fp in catalog["retired"]:
                    rhash = fp[3]
                    if rhash in observed_hashes and fp[2] != observed_hashes[rhash]:
                        removed += 1
                    else:
                        kept.append(fp)
                if removed:
                    catalog["retired"] = kept
                    _write_catalog(dir_fd, catalog)
            with database.connect() as conn:
                updates = []
                for meta_key in ("retired_codex_rollouts", "retired_codex_catalog"):
                    row = conn.execute("select value from meta where key = ?", (meta_key,)).fetchone()
                    current_map: dict[str, list[str]] = {}
                    if row:
                        parsed = json.loads(row[0])
                        if isinstance(parsed, dict):
                            for rhash, digests in parsed.items():
                                if rhash in observed_hashes:
                                    kept_digests = [d for d in digests if d == observed_hashes[rhash]]
                                    if kept_digests:
                                        current_map[rhash] = kept_digests
                                else:
                                    current_map[rhash] = list(digests)
                    updates.append((meta_key, _json(current_map)))
                if removed and catalog is not None and _catalog_revision(database) == previous_revision:
                    updates.append(("archive_catalog_revision", str(catalog["catalog_revision"])))
                conn.executemany(
                    "insert into meta(key, value) values (?, ?) on conflict(key) do update set value = excluded.value",
                    updates,
                )
    return removed


def _catalog_revision(database: Unibase) -> int:
    with database.connect(readonly=True) as conn:
        try:
            row = conn.execute("select value from meta where key = 'archive_catalog_revision'").fetchone()
        except sqlite3.OperationalError:
            return 0
        return int(row[0]) if row else 0


def _install_sources(database: Unibase, archive: Archive, root: Path) -> None:
    for provider in json.loads(archive.meta["covered_providers"]):
        source_id = stable_id(provider, "local_archive", archive.archive_id)
        database.register_source(DiscoveredSource(
            source_id, provider, "local_archive", root / (archive.archive_id + SUFFIX),
            archive.archive_id, f"Archive {archive.archive_id}", True, 0, archive.archive_id,
            _utc_text(_timestamp(archive.meta["created_at"])), "ready",
        ))
        with database.connect() as conn:
            conn.execute("update sources set enabled = 1 where source_id = ?", (source_id,))
        file_key = f"archive:{archive.archive_id}"
        checkpoint = database.file_checkpoint(source_id, file_key)
        if checkpoint and checkpoint["content_hash"] == archive.sha256:
            continue
        scan_generation = database.begin_source_scan(source_id)
        source_file_id = database.upsert_source_file(
            source_id, file_key, "local_archive", size=archive.byte_size, mtime_ns=0,
            content_hash=archive.sha256, scan_generation=scan_generation,
        )
        database.clear_source_file_occurrences(source_file_id)
        with database.connect() as conn:
            for event in archive.events(provider):
                database._add_event_conn(
                    conn, source_id, source_file_id, event, scan_generation, origin_priority=event["origin_priority"],
                )
            conn.execute("""
                update sources set discovery_status = 'ready', stale = 0, error = null,
                    last_successful_generation = ?, last_successful_scan = ?, file_count = 1
                where source_id = ?
            """, (scan_generation, utc_now(), source_id))


def _restore_estimates(database: Unibase, archives: dict[str, Archive]) -> None:
    with database.connect() as conn:
        conn.execute("delete from archive_frozen_candidates")
        for archive in archives.values():
            tariff_ids = {}
            for tariff in archive.conn.execute("select * from archived_tariffs"):
                conn.execute("""
                    insert into estimate_tariffs(model, source, observed_at, input, cache_read, cache_write, output, cache_write_1h)
                    values (?, ?, ?, ?, ?, ?, ?, ?) on conflict do nothing
                """, tuple(tariff[column] for column in TARIFF_COLUMNS[1:]))
                tariff_ids[tariff["id"]] = conn.execute(f"""
                    select id from estimate_tariffs where ({', '.join(TARIFF_KEY)}) = (?, ?, ?, ?, ?, ?, ?)
                """, tuple(tariff[column] for column in TARIFF_KEY)).fetchone()[0]
            created = _time_key(archive.meta["created_at"])
            rows = archive.conn.execute("""
                select provider, event_key, payload_hash, frozen_tariff_id, frozen_cost_usd
                from archived_variants where frozen_tariff_id is not null
            """)
            conn.executemany(
                "insert into archive_frozen_candidates values (?, ?, ?, ?, ?, ?, ?, ?)",
                ((archive.archive_id, provider, key, payload_hash.hex(), tariff_ids[tariff_id], cost, *created)
                 for provider, key, payload_hash, tariff_id, cost in rows),
            )
        database.project_archive_estimates(conn)


def _sync_projection(database: Unibase, catalog: dict, archives: dict[str, Archive], root: Path) -> None:
    with database.source_transaction():
        with database.connect() as conn:
            conn.execute("update sources set enabled = 0 where kind = 'local_archive'")
            for (source_id, archive_id) in conn.execute(
                "select source_id, snapshot_id from sources where kind = 'local_archive'"
            ).fetchall():
                if archive_id not in catalog["archives"]:
                    conn.execute("delete from sources where source_id = ?", (source_id,))
        for archive in archives.values():
            _install_sources(database, archive, root)
        _restore_estimates(database, archives)
        with database.connect() as conn:
            conn.executemany(
                "insert into meta(key, value) values (?, ?) on conflict(key) do update set value = excluded.value",
                (
                    ("archive_catalog_revision", str(catalog["catalog_revision"])),
                    ("archive_origin_host_id", next(iter(archives.values())).meta["origin_host_id"] if archives else ""),
                    ("retired_codex_rollouts", _json(_retired_rollout_map(catalog, archives))),
                    ("retired_codex_catalog", _json(_all_retired_rollout_map(catalog))),
                ),
            )
        database.rebuild_active_events()


def _projection_catalog(database: Unibase, dir_fd: int | None) -> dict:
    catalog = _load_catalog(dir_fd)
    if catalog["catalog_revision"] < _catalog_revision(database):
        raise ArchiveError("Archive catalog is missing or older than the current Unibase projection")
    return catalog


def has_enabled_archives(database: Unibase) -> bool:
    with _archive_catalog_lock(database.path), _archive_directory(database.path) as dir_fd:
        catalog = _projection_catalog(database, dir_fd)
        return any(entry["enabled"] for entry in catalog["archives"].values())


def sync_archives(
    database: Unibase,
    *,
    host_id: str | None = None,
    force: bool = False,
    host_check_db: Unibase | None = None,
) -> bool:
    """Apply the durable catalog while the caller holds the Unibase write lock."""
    with _archive_catalog_lock(database.path), _archive_directory(database.path) as dir_fd:
        catalog = _projection_catalog(database, dir_fd)
        if not force and catalog["catalog_revision"] == _catalog_revision(database):
            return any(entry["enabled"] for entry in catalog["archives"].values())
        if not catalog["archives"] and _catalog_revision(database) == 0:
            return False
        local_host_id = _local_host(host_check_db or database, host_id) if catalog["archives"] else None
        with _enabled_archives(dir_fd, catalog, local_host_id) as archives:
            _sync_projection(database, catalog, archives, database.path.parent / "archives")
            return bool(archives)


def _clone(database: Unibase, path: Path) -> Unibase:
    with database.connect(readonly=True) as source, closing(sqlite3.connect(path)) as target:
        source.backup(target)
    return Unibase(path, migrate=False)


def _projection(connection, providers: list[str] | None = None, cutoff: int | None = None):
    filters = []
    params = []
    if providers is not None:
        filters.append(f"a.provider in ({', '.join('?' for _ in providers)})")
        params.extend(providers)
    if cutoff is not None:
        filters.append("a.occurred_at < ?")
        params.append(cutoff)
    where = " where " + " and ".join(filters) if filters else ""
    return connection.execute(f"""
        select a.provider, a.event_key, v.payload_hash, a.stream_key, a.failed,
               {", ".join(f"a.{column}" for column in EVENT_TOKEN_COLUMNS)},
               a.cost_kind, a.cost_usd, {", ".join(f"t.{column}" for column in TARIFF_KEY)}
        from active_events a join event_variants v using (event_variant_id)
        left join frozen_estimates f
          on a.cost_kind = 'estimated' and (f.provider, f.event_key, f.payload_hash) = (v.provider, v.event_key, v.payload_hash)
        left join estimate_tariffs t on t.id = f.tariff_id
        {where}
        order by a.provider, a.event_key
    """, params)


def _assert_parity(original: Unibase, staged: Unibase, *, providers=None, cutoff=None, scope: str) -> int:
    count = 0
    with original.connect(readonly=True) as expected, staged.connect(readonly=True) as actual:
        for left, right in zip_longest(_projection(expected, providers, cutoff), _projection(actual)):
            if left != right:
                row = left if left is not None else right
                raise ArchiveError(f"{scope} restore parity failed at {row['provider']}:{row['event_key']}")
            count += 1
    return count


def _remove_files(database: Unibase, file_ids: set[int]) -> None:
    with database.connect() as conn:
        conn.executemany("delete from source_files where source_file_id = ?", ((file_id,) for file_id in file_ids))


def _raw_files(source: dict, codex_state_db: Path | None):
    provider = source["provider"]
    root = Path(source["root_path"])
    if provider == "codex":
        state, _ = codex_usage._state_rollouts(codex_state_db or root / "state_5.sqlite")
        discovered = set()
        for path in codex_usage.codex_usage_files(root):
            logical = codex_usage.logical_rollout_path(path.resolve())
            discovered.add(logical)
            relative = codex_usage.logical_rollout_path(path).relative_to(root).as_posix()
            yield f'file:{stable_id("codex", "source-file", relative)}', path, state.get(logical)
        for logical, model in state.items():
            if logical in discovered:
                continue
            validated = codex_usage._validated_state_rollout(str(logical))
            if validated:
                path, sessions_root, relative = validated
                physical = codex_usage.available_rollout_path(path)
                if physical.is_file():
                    root_key = stable_id("codex", "rollout-root", str(sessions_root))
                    file_key = stable_id("codex", "source-file", relative)
                    yield f"external:{root_key}:{file_key}", physical, model
    elif provider == "claude":
        projects = claude_usage.claude_source_projects(source)
        for path in claude_usage.claude_usage_files(projects, projects_directory=True):
            relative = path.relative_to(projects).as_posix()
            yield f'file:{stable_id("claude", "source-file", relative)}', path, None
    elif provider == "antigravity":
        extras = antigravity_usage.default_antigravity_extra_roots(root)
        for path, file_key, conversation_id in antigravity_usage.antigravity_usage_files(root, extra_roots=extras):
            yield file_key, path, conversation_id


def _read_raw_events(provider: str, path: Path, copy: Path, context: str | None, digest: str):
    if provider == "codex":
        events, diagnostics = codex_usage.read_rollout_events(copy, digest, context, identity_path=path)
        if diagnostics["malformed_lines"]:
            raise ArchiveError("Codex rollout has unreadable records")
        return events
    events = []
    last_model = None
    with copy.open("rb") as handle:
        for line in handle:
            if not line.endswith(b"\n") and provider == "antigravity":
                raise ArchiveError("Partial transcript record")
            try:
                record = json.loads(line)
            except ValueError:
                if not line.endswith(b"\n"):
                    raise ArchiveError("Partial transcript record") from None
                continue
            if provider == "claude":
                event = claude_usage.parse_unibase_event(record)
            else:
                last_model = antigravity_usage._normalized_item_model(record) or last_model
                event = antigravity_usage.parse_unibase_event(record, context, fallback_model=last_model)
            if event is not None:
                events.append(event)
    return events


def _verified_raw_files(
    database: Unibase, keys: dict[str, set[str]], cutoff: int | None, codex_state_db: Path | None, *,
    fingerprints: set[tuple] | None = None, already_verified: set[int] = frozenset(),
):
    """Certify complete log files by hashing and replaying the same stable byte snapshot."""
    verified = {}
    excluded = 0
    for source in database.sources():
        provider = source["provider"]
        if source["kind"] != "live" or not source["enabled"] or provider not in keys:
            continue
        checkpoints = database.file_checkpoints(source["source_id"])
        certified = set()
        for file_key, path, context in _raw_files(source, codex_state_db):
            indexed = checkpoints.get(file_key)
            if (not indexed or source["stale"] or indexed["size"] != indexed["complete_offset"]
                    or not _sha256(indexed["content_hash"])):
                continue
            rollout = codex_usage.rollout_id_hash(path) if provider == "codex" else ""
            fingerprint = (provider, "sha256", indexed["content_hash"], rollout)
            if ((fingerprints is not None and fingerprint not in fingerprints)
                    or indexed["source_file_id"] in already_verified):
                continue
            try:
                with tempfile.TemporaryDirectory(prefix="metermesh-archive-file-") as directory:
                    copy = Path(directory) / ("rollout.jsonl.zst" if path.suffix == ".zst" else "transcript.jsonl")
                    fd = os.open(path.parent, DIRECTORY_FLAGS)
                    try:
                        digest, size = _copy_consistent(fd, path.name, copy)
                    finally:
                        os.close(fd)
                    if size != indexed["size"] or digest != indexed["content_hash"]:
                        continue
                    events = _read_raw_events(provider, path, copy, context, digest)
            except (OSError, ValueError, RuntimeError, RecursionError):
                continue
            if not events or any(row["event_key"] not in keys[provider] for row in events):
                continue
            latest = max(row["occurred_at"] for row in events)
            if cutoff is not None and latest >= cutoff:
                continue
            verified[indexed["source_file_id"]] = (*fingerprint, size, len(events), latest)
            certified.add(file_key)
        excluded += len(checkpoints.keys() - certified)
    return verified, excluded


def _inherited_coverage(original: Unibase, catalog: dict, enabled: dict[str, Archive], keys: dict, cutoff: int | None):
    inherited = {}
    with original.connect(readonly=True) as conn:
        for archive_id, archive in enabled.items():
            if catalog["archives"][archive_id]["verification"] != "events_verified":
                continue
            previous_keys = {}
            for row in archive.events():
                provider = row["provider"]
                previous_keys.setdefault(provider, set()).add(original.resolve_event_key(conn, provider, row["event_key"]))
            covered_providers = {
                provider for provider, archive_keys in previous_keys.items()
                if provider in keys and archive_keys <= keys[provider]
            }
            for row in archive.covered_files():
                if row["provider"] in covered_providers and (cutoff is None or row["max_occurred_at"] < cutoff):
                    inherited[_fingerprint(row)] = tuple(row)
    return inherited


def _export_rows(conn, cutoff):
    return conn.execute("""
        select v.*, c.conflict_state,
            (select max(o.origin_priority) from event_occurrences o join sources s using (source_id)
             where o.event_variant_id = a.event_variant_id and s.enabled) origin_priority,
            f.cost_usd frozen_cost_usd, t.id tariff_id, t.model tariff_model, t.source tariff_source,
            t.observed_at, t.input, t.cache_read, t.cache_write, t.output, t.cache_write_1h
        from active_events a join event_variants v using (event_variant_id)
        join canonical_events c using (canonical_event_id)
        left join frozen_estimates f
          on a.cost_kind = 'estimated' and (f.provider, f.event_key, f.payload_hash) = (v.provider, v.event_key, v.payload_hash)
        left join estimate_tariffs t on t.id = f.tariff_id
        where (? is null or a.occurred_at < ?)
        order by v.provider, v.event_key
    """, (cutoff, cutoff))


def _export_tariff_key(row) -> tuple:
    return (row["tariff_model"], row["tariff_source"], *(row[key] for key in TARIFF_KEY[2:]))


def _build_archive(
    path: Path, original: Unibase, *, archive_id: str, host_id: str, cutoff_text: str, cutoff: int | None,
    catalog: dict, enabled: dict[str, Archive], codex_state_db: Path | None,
) -> tuple[dict, int]:
    with original.connect(readonly=True) as source, closing(sqlite3.connect(path)) as output:
        output.row_factory = sqlite3.Row
        output.execute("pragma journal_mode = delete")
        output.execute("pragma synchronous = full")
        output.executescript(SCHEMA)
        keys, streams, tariffs = {}, set(), {}
        first = last = None
        conflicts = variants = frozen = 0
        for row in _export_rows(source, cutoff):
            keys.setdefault(row["provider"], set()).add(row["event_key"])
            streams.add(row["stream_key"])
            if row["tariff_id"] is not None:
                tariffs[_export_tariff_key(row)] = row["observed_at"]
                frozen += 1
            conflicts += row["conflict_state"] == "conflict"
            variants += 1
            timestamp = row["timestamp_utc"]
            if first is None or _time_key(timestamp) < _time_key(first):
                first = timestamp
            if last is None or _time_key(timestamp) > _time_key(last):
                last = timestamp
        streams = {key: i for i, key in enumerate(sorted(streams), 1)}
        tariff_ids = {key: i for i, key in enumerate(sorted(tariffs), 1)}
        output.executemany("insert into archived_streams values (?, ?)", ((i, key) for key, i in streams.items()))
        output.executemany(
            "insert into archived_tariffs values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ((i, key[0], key[1], tariffs[key], *key[2:]) for key, i in tariff_ids.items()),
        )

        def variants_for_export():
            for row in _export_rows(source, cutoff):
                new = dict(
                    row, stream_id=streams[row["stream_key"]], payload_hash=bytes.fromhex(row["payload_hash"]),
                    key_schema_version=KEY_SCHEMA_VERSIONS[row["provider"]],
                    frozen_tariff_id=tariff_ids[_export_tariff_key(row)] if row["tariff_id"] is not None else None,
                )
                yield tuple(new[column] for column in VARIANT_COLUMNS)

        output.executemany(
            f"insert into archived_variants values ({', '.join('?' for _ in VARIANT_COLUMNS)})", variants_for_export(),
        )
        raw, excluded = _verified_raw_files(original, keys, cutoff, codex_state_db)
        covered = _inherited_coverage(original, catalog, enabled, keys, cutoff)
        covered.update({row[:4]: row for row in raw.values()})
        output.executemany("insert into archived_covered_files values (?, ?, ?, ?, ?, ?, ?)", sorted(covered.values()))
        meta = {
            "format_version": FORMAT_VERSION, "archive_id": archive_id, "origin_host_id": host_id,
            "created_at": _utc_text(dt.datetime.now(dt.timezone.utc)), "source_generation": str(original.settings()["generation"]),
            "range_from_utc": first or "", "range_to_utc": last or "", "cutoff_before_utc": cutoff_text,
            "covered_providers": _json(sorted(keys)),
            "key_schema_versions": _json({provider: KEY_SCHEMA_VERSIONS[provider] for provider in keys}),
            "archived_conflict_count": str(conflicts), "variant_count": str(variants), "stream_count": str(len(streams)),
            "tariff_count": str(len(tariffs)), "frozen_estimate_count": str(frozen), "covered_file_count": str(len(covered)),
        }
        meta["logical_content_sha256"] = _logical_digest(output, meta, {i: key for key, i in tariff_ids.items()})
        output.executemany("insert into archive_meta values (?, ?)", sorted(meta.items()))
        output.commit()
        output.execute("vacuum")
        _validate_archive(output)
    return raw, excluded


def _archive_entry(
    archive: Archive,
    *,
    enabled: bool,
    verification: str,
    verified_at: str | None = None,
    integrity_verified_at: str | None = None,
) -> dict:
    now = _utc_text(dt.datetime.now(dt.timezone.utc))
    return {
        "enabled": enabled,
        "sha256": archive.sha256,
        "verification": verification,
        "verified_at": verified_at or now,
        "integrity_verified_at": integrity_verified_at or now,
    }


def _archive_projection(archive: Archive):
    tariffs = {row["id"]: tuple(row[column] for column in TARIFF_KEY)
               for row in archive.conn.execute("select * from archived_tariffs")}
    sessions = {}
    previous_ns = None
    for row in sorted(archive.events("cliproxy"), key=lambda event: _time_key(event["timestamp_utc"])):
        second, nanos = _time_key(row["timestamp_utc"])
        current_ns = second * 1_000_000_000 + nanos
        if previous_ns is None or current_ns - previous_ns > CLIPROXY_SESSION_IDLE_GAP_SECONDS * 1_000_000_000:
            session = stable_id("cliproxy", "session", current_ns)
        sessions[row["event_key"]] = session
        previous_ns = current_ns
    for row in archive.events():
        stream = sessions[row["event_key"]] if row["provider"] == "cliproxy" else row["stream_key"]
        cost, kind = row["cost_usd"], row["cost_kind"]
        if cost is None and row["frozen_tariff_id"] is not None:
            cost, kind = row["frozen_cost_usd"], "estimated"
        tariff = tariffs[row["frozen_tariff_id"]] if kind == "estimated" else (None,) * len(TARIFF_KEY)
        yield (row["provider"], row["event_key"], row["payload_hash"], stream, row["failed"],
               *(row[column] for column in EVENT_TOKEN_COLUMNS), kind, cost, *tariff)


def _verify_standalone(archive: Archive, directory: Path, root: Path) -> None:
    staged = _pure_restore(archive, directory / "pure.sqlite", root)
    with staged.connect(readonly=True) as conn:
        for expected, actual in zip_longest(_archive_projection(archive), _projection(conn)):
            if actual is None or expected != tuple(actual):
                raise ArchiveError("Pure archive restore differs from the sealed event projection")


def _pure_restore(archive: Archive, path: Path, root: Path) -> Unibase:
    staged = Unibase(path)
    catalog = {"archives": {archive.archive_id: {}}, "catalog_revision": 0, "retired": []}
    _sync_projection(staged, catalog, {archive.archive_id: archive}, root)
    if not staged.integrity_check() or staged.active_event_count() != int(archive.meta["variant_count"]):
        raise ArchiveError("Pure archive restore count or integrity check failed")
    return staged


def _compare_without(
    original: Unibase, stage_path: Path, catalog: dict, archives: dict[str, Archive], root: Path, *,
    removed_files: set[int] | None = None, scope: str,
) -> int:
    staged = _clone(original, stage_path)
    if removed_files:
        _remove_files(staged, removed_files)
    _sync_projection(staged, catalog, archives, root)
    return _assert_parity(original, staged, scope=scope)


def _superseded(
    original: Unibase, catalog: dict, enabled: dict[str, Archive], archive_id: str, root: Path, *,
    removed_files: set[int] | None = None,
) -> bool:
    remaining = {key: archive for key, archive in enabled.items() if key != archive_id}
    if not _retired_coverage(catalog, enabled) <= _retired_coverage(catalog, remaining):
        return False
    with tempfile.TemporaryDirectory(prefix="metermesh-archive-superseded-") as directory:
        try:
            _compare_without(
                original, Path(directory) / "without.sqlite", catalog, remaining, root,
                removed_files=removed_files, scope="Archive supersession",
            )
        except ArchiveError:
            return False
    return True


def _unique_count(database: Unibase, archive_id: str) -> int:
    with database.connect(readonly=True) as conn:
        return conn.execute("""
            select count(*) from active_events a where exists (
                select 1 from event_variants v join event_occurrences o using (event_variant_id)
                join sources s using (source_id)
                where (v.provider, v.event_key) = (a.provider, a.event_key)
                    and s.enabled and s.kind = 'local_archive' and s.snapshot_id = ?
            ) and not exists (
                select 1 from event_variants v join event_occurrences o using (event_variant_id)
                join sources s using (source_id)
                where (v.provider, v.event_key) = (a.provider, a.event_key)
                    and s.enabled and (s.kind != 'local_archive' or s.snapshot_id != ?)
            )
        """, (archive_id, archive_id)).fetchone()[0]


def _archive_ids(dir_fd: int) -> set[str]:
    result = set()
    for filename in os.listdir(dir_fd):
        if filename.endswith(SUFFIX):
            with suppress(ArchiveError):
                result.add(_uuid(filename.removesuffix(SUFFIX)))
    return result


def _archive_only_count(database: Unibase) -> int:
    with database.connect(readonly=True) as conn:
        if not conn.execute("select 1 from sources where enabled and kind = 'local_archive' limit 1").fetchone():
            return 0
        return conn.execute("""
            select count(*) from active_events a where exists (
                select 1 from event_variants v join event_occurrences o using (event_variant_id)
                join sources s using (source_id)
                where (v.provider, v.event_key) = (a.provider, a.event_key)
                    and s.enabled and s.kind = 'local_archive'
            ) and not exists (
                select 1 from event_variants v join event_occurrences o using (event_variant_id)
                join sources s using (source_id)
                where (v.provider, v.event_key) = (a.provider, a.event_key)
                    and s.enabled and s.kind != 'local_archive'
            )
        """).fetchone()[0]


class LocalArchives:
    def __init__(
        self, database: Unibase, *, host_id: str | None = None,
        codex_state_db: Path | None = None, blocking: bool = True,
    ):
        self.database = database
        self.host_id = host_id
        self.codex_state_db = codex_state_db
        self.blocking = blocking
        self.root = database.path.parent / "archives"

    @contextmanager
    def _locked(self, *, create: bool = True, operation_id: str | None = None):
        with (
            advisory_unibase_write_lock(self.database.path, blocking=self.blocking),
            OPERATION_LOCKS.acquire("maintenance", blocking=self.blocking),
            _archive_catalog_lock(self.database.path, blocking=self.blocking),
        ):
            active = self.database.active_operation()
            if active and (active["operation_id"] != operation_id or active["kind"] != "archive_create"):
                raise OperationConflict("A Unibase operation is already running")
            with _archive_directory(self.database.path, create=create) as dir_fd:
                yield dir_fd, _projection_catalog(self.database, dir_fd)

    def _host(self, *, allow_initial_create_bind: bool = False) -> str:
        return _local_host(self.database, self.host_id, allow_initial_create_bind=allow_initial_create_bind)

    def _commit(self, dir_fd, catalog, enabled):
        _write_catalog(dir_fd, catalog)
        _sync_projection(self.database, catalog, enabled, self.root)

    def _summary_from_catalog(self, dir_fd: int | None, catalog: dict, listed: list[dict] | None = None) -> dict:
        summary = {
            "enabled_count": 0, "total_count": 0, "total_bytes": 0, "retired_codex_count": 0,
            "archive_only_events": _archive_only_count(self.database), "last_verified_at": None, "error_count": 0,
        }
        if dir_fd is None:
            return summary
        entries = catalog["archives"]
        archive_ids = set(entries) | _archive_ids(dir_fd)
        verified_times = []
        for entry in entries.values():
            if entry.get("verified_at"):
                verified_times.append(entry["verified_at"])
            if entry.get("integrity_verified_at"):
                verified_times.append(entry["integrity_verified_at"])
        summary.update(
            enabled_count=sum(entry["enabled"] for entry in entries.values()),
            total_count=len(archive_ids),
            retired_codex_count=len(catalog["retired"]),
            last_verified_at=max(verified_times, key=_timestamp, default=None),
        )
        if listed is not None:
            for item in listed:
                if item.get("byte_size"):
                    summary["total_bytes"] += int(item["byte_size"])
                if item.get("error"):
                    summary["error_count"] += 1
        else:
            # Verify SQLite rollback-journal header and (for cataloged archives) full SHA-256
            # with stat-signature memoization so truncated/corrupt files surface immediately.
            for archive_id in archive_ids:
                expected_sha = entries[archive_id]["sha256"] if archive_id in entries else None
                try:
                    with _regular_file(dir_fd, archive_id + SUFFIX) as handle:
                        info = os.fstat(handle.fileno())
                        sig = _stat_signature(info)
                        if expected_sha is not None:
                            with _SUMMARY_SHA_CACHE_LOCK:
                                cached_sha = _SUMMARY_SHA_CACHE.get(sig)
                            if cached_sha is None:
                                header = handle.read(100)
                                if len(header) < 100 or not header.startswith(b"SQLite format 3\x00") or header[18:20] != b"\x01\x01":
                                    raise ArchiveError("Invalid archive file header")
                                digest = hashlib.sha256(header)
                                while chunk := handle.read(1024 * 1024):
                                    digest.update(chunk)
                                cached_sha = digest.hexdigest()
                                if sig == _stat_signature(os.fstat(handle.fileno())):
                                    with _SUMMARY_SHA_CACHE_LOCK:
                                        if len(_SUMMARY_SHA_CACHE) >= _SUMMARY_SHA_CACHE_MAX:
                                            _SUMMARY_SHA_CACHE.clear()
                                        _SUMMARY_SHA_CACHE[sig] = cached_sha
                            if cached_sha != expected_sha:
                                raise ArchiveError("Archive file SHA-256 differs from catalog")
                        else:
                            header = handle.read(100)
                            if len(header) < 100 or not header.startswith(b"SQLite format 3\x00") or header[18:20] != b"\x01\x01" or info.st_size < 4096:
                                raise ArchiveError("Invalid archive file header")
                        summary["total_bytes"] += info.st_size
                except (ArchiveError, OSError):
                    summary["error_count"] += 1
        return summary

    def summary(self) -> dict:
        """Read the atomic catalog and committed projection without waiting for maintenance."""
        try:
            with _archive_directory(self.database.path) as dir_fd:
                catalog = _projection_catalog(self.database, dir_fd)
                return self._summary_from_catalog(dir_fd, catalog)
        except (ArchiveError, OSError, sqlite3.Error):
            return {
                "enabled_count": 0, "total_count": 0, "total_bytes": 0, "retired_codex_count": 0,
                "archive_only_events": _archive_only_count(self.database), "last_verified_at": None,
                "error": "Could not read the local archive catalog.", "error_count": 1,
            }

    def inventory(self, *, reconcile: bool = True) -> dict:
        """Read both per-archive rows and aggregate summary from one locked catalog snapshot."""
        with self._locked(create=False) as (dir_fd, catalog):
            if dir_fd is None:
                return {**self._summary_from_catalog(None, catalog), "archives": []}
            rows = self._list_unlocked(dir_fd, catalog, reconcile=reconcile)
            summary = self._summary_from_catalog(dir_fd, catalog, listed=rows)
            return {**summary, "archives": rows}

    def _listed_entry(self, archive_id, catalog, enabled, archive, *, error=None, healthy=True):
        entry = catalog["archives"].get(archive_id)
        active = archive_id in enabled and healthy
        return {
            "archive_id": archive_id,
            **(entry or {"enabled": False, "verification": "recoverable_orphan"}),
            "error": error,
            "variant_count": int(archive.meta["variant_count"]) if archive else None,
            "created_at": archive.meta["created_at"] if archive else None,
            "byte_size": archive.byte_size if archive else None,
            "covered_file_count": int(archive.meta["covered_file_count"]) if archive else None,
            "codex_covered_file_count": archive.conn.execute(
                "select count(*) from archived_covered_files where provider = 'codex'"
            ).fetchone()[0] if archive else None,
            "unique_event_count": _unique_count(self.database, archive_id) if active else None,
            "superseded": active and _superseded(self.database, catalog, enabled, archive_id, self.root),
        }

    def create(self, before: str | None = None, *, operation_id: str | None = None) -> dict:
        cutoff_text, cutoff = _cutoff(before)
        with self._locked(operation_id=operation_id) as (dir_fd, catalog):
            host_id = self._host(allow_initial_create_bind=not catalog["archives"])
            with _enabled_archives(dir_fd, catalog, host_id) as enabled:
                if self.database.settings()["state"] == "reset_empty":
                    raise ArchiveError("Reset Unibase before creating an archive")
                if _catalog_revision(self.database) != catalog["catalog_revision"]:
                    _sync_projection(self.database, catalog, enabled, self.root)
                self.database.repair_payload_hashes()
                archive_id = str(uuid.uuid4())
                with tempfile.TemporaryDirectory(prefix="metermesh-archive-create-") as staging:
                    staging = Path(staging)
                    original = _clone(self.database, staging / "original.sqlite")
                    with tempfile.TemporaryDirectory(prefix=".publish-", dir=self.root) as publication:
                        file = Path(publication) / ("new" + SUFFIX)
                        raw, excluded = _build_archive(
                            file, original, archive_id=archive_id, host_id=host_id, cutoff_text=cutoff_text, cutoff=cutoff,
                            catalog=catalog, enabled=enabled, codex_state_db=self.codex_state_db,
                        )
                        _publish(dir_fd, file, archive_id)
                    with _read_archive(dir_fd, archive_id + SUFFIX) as archive:
                        _check_identity(archive, host_id, archive_id)
                        pure = _pure_restore(archive, staging / "pure.sqlite", self.root)
                        restored = _assert_parity(
                            original, pure, providers=json.loads(archive.meta["covered_providers"]), cutoff=cutoff,
                            scope="Pure archive",
                        )
                        catalog["archives"][archive_id] = _archive_entry(archive, enabled=True, verification="events_verified")
                        with_new = dict(enabled, **{archive_id: archive})
                        full = _compare_without(
                            original, staging / "after-deletion.sqlite", catalog, with_new, self.root,
                            removed_files=set(raw), scope="Full projection after simulated deletion",
                        )
                        historical_fingerprints = {
                            _fingerprint(row) for prior in enabled.values() for row in prior.covered_files()
                        }
                        historical_raw = {}
                        if historical_fingerprints:
                            live_keys = {
                                provider: {row["event_key"] for row in original.active_event_rows(provider)}
                                for provider in {row[0] for row in historical_fingerprints}
                            }
                            historical_raw, _ = _verified_raw_files(
                                original, live_keys, None, self.codex_state_db, fingerprints=historical_fingerprints,
                                already_verified=set(raw),
                            )
                        replaces = [
                            old_id for old_id in enabled
                            if _superseded(
                                original, catalog, with_new, old_id, self.root, removed_files=raw.keys() | historical_raw.keys(),
                            )
                        ]
                        self._commit(dir_fd, catalog, with_new)
                        return {
                            "archive_id": archive_id, "path": str(self.root / (archive_id + SUFFIX)),
                            "verification": "Events verified", "restored_events": restored, "full_projection_events": full,
                            "byte_size": archive.byte_size, "file_verified_for_retirement": len(raw),
                            "excluded_live_files": excluded, "supersedes_after_simulated_deletion": replaces,
                            "usage_scope": VERIFICATION_SCOPE,
                        }

    @contextmanager
    def _input(self, dir_fd, catalog, target):
        target = str(target)
        if re.fullmatch(r"[0-9a-f-]{36}", target):
            archive_id = _uuid(target)
            if dir_fd is None:
                raise ArchiveError("Unknown archive")
            expected = catalog["archives"].get(archive_id, {}).get("sha256")
            with _read_archive(dir_fd, archive_id + SUFFIX, expected_sha=expected) as archive:
                _check_identity(archive, self._host(), archive_id)
                yield archive
        else:
            path = Path(target).expanduser().absolute()
            # Resolve ancestor aliases (e.g. /tmp on macOS), but never the file.
            directory_fd = os.open(path.parent.resolve(), DIRECTORY_FLAGS)
            try:
                with _read_archive(directory_fd, path.name) as archive:
                    _check_identity(archive, self._host())
                    yield archive
            finally:
                os.close(directory_fd)

    def verify(self, target: str | Path, *, include_entry: bool = False) -> dict:
        with self._locked(create=False) as (dir_fd, catalog), self._input(dir_fd, catalog, target) as archive:
            with tempfile.TemporaryDirectory(prefix="metermesh-archive-verify-") as directory:
                _verify_standalone(archive, Path(directory), self.root)
            now = _utc_text(dt.datetime.now(dt.timezone.utc))
            entry = catalog["archives"].get(archive.archive_id)
            if entry is not None and entry["sha256"] == archive.sha256:
                updated = _archive_entry(
                    archive,
                    enabled=entry["enabled"],
                    verification=entry["verification"],
                    verified_at=entry["verified_at"],
                    integrity_verified_at=now,
                )
                catalog["archives"][archive.archive_id] = updated
                with _enabled_archives(dir_fd, catalog, self._host()) as enabled:
                    self._commit(dir_fd, catalog, enabled)
                    if include_entry:
                        return self._listed_entry(archive.archive_id, catalog, enabled, archive)
                return {
                    "archive_id": archive.archive_id,
                    "variant_count": int(archive.meta["variant_count"]),
                    **updated,
                    "catalog_verification": entry["verification"],
                    "verification": "integrity_verified",
                }
            if include_entry:
                return {
                    **self._listed_entry(archive.archive_id, catalog, {}, archive),
                    "integrity_verified_at": now,
                }
            return {
                "archive_id": archive.archive_id, "sha256": archive.sha256,
                "variant_count": int(archive.meta["variant_count"]), "verification": "integrity_verified",
                "integrity_verified_at": now,
            }

    def import_file(self, path: str | Path) -> dict:
        with self._locked() as (dir_fd, catalog), ExitStack() as stack:
            archive = stack.enter_context(self._input(dir_fd, catalog, path))
            archive_id = archive.archive_id
            existing = catalog["archives"].get(archive_id)
            if existing and existing["sha256"] != archive.sha256:
                raise ArchiveError("An archive with this ID already has different contents")
            needs_publish = existing is None
            if existing is not None:
                try:
                    with _read_archive(dir_fd, archive_id + SUFFIX, expected_sha=archive.sha256):
                        pass
                except ArchiveError:
                    try:
                        os.stat(archive_id + SUFFIX, dir_fd=dir_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        needs_publish = True
                    else:
                        raise
            if needs_publish:
                with tempfile.TemporaryDirectory(prefix=".publish-", dir=self.root) as publication:
                    # The validated private copy is on an arbitrary filesystem.
                    # Stage a same-filesystem regular file for atomic publication.
                    staged = Path(publication) / ("import" + SUFFIX)
                    with archive.copy.open("rb") as source, staged.open("xb") as destination:
                        while chunk := source.read(1024 * 1024):
                            destination.write(chunk)
                    try:
                        _publish(dir_fd, staged, archive_id)
                    except FileExistsError:
                        with _read_archive(dir_fd, archive_id + SUFFIX, expected_sha=archive.sha256):
                            pass
                if existing is None:
                    catalog["archives"][archive_id] = _archive_entry(archive, enabled=False, verification="integrity_verified")
                    _write_catalog(dir_fd, catalog)
                elif existing["enabled"]:
                    with _enabled_archives(dir_fd, catalog, self._host()) as enabled:
                        _sync_projection(self.database, catalog, enabled, self.root)
            return {"archive_id": archive_id, **catalog["archives"][archive_id]}

    def _list_unlocked(self, dir_fd: int, catalog: dict, *, reconcile: bool = True) -> list[dict]:
        with ExitStack() as stack:
            archives, errors = {}, {}
            for archive_id, entry in sorted(catalog["archives"].items()):
                try:
                    archive = stack.enter_context(_read_archive(dir_fd, archive_id + SUFFIX, expected_sha=entry["sha256"]))
                    _check_identity(archive, self._host(), archive_id)
                    archives[archive_id] = archive
                except (ArchiveError, OSError, sqlite3.Error) as exc:
                    errors[archive_id] = str(exc)
            enabled = {archive_id: archive for archive_id, archive in archives.items()
                       if catalog["archives"][archive_id]["enabled"]}
            healthy = all(not catalog["archives"][archive_id]["enabled"] for archive_id in errors)
            if healthy and _catalog_revision(self.database) != catalog["catalog_revision"]:
                if reconcile:
                    _sync_projection(self.database, catalog, enabled, self.root)
                else:
                    healthy = False
            rows = [
                self._listed_entry(archive_id, catalog, enabled, archives.get(archive_id),
                                   error=errors.get(archive_id), healthy=healthy)
                for archive_id in sorted(catalog["archives"])
            ]
            for archive_id in sorted(_archive_ids(dir_fd) - catalog["archives"].keys()):
                name = archive_id + SUFFIX
                try:
                    with _read_archive(dir_fd, name) as orphan:
                        _check_identity(orphan, self._host(), archive_id)
                        row = self._listed_entry(archive_id, catalog, {}, orphan)
                except (ArchiveError, OSError, sqlite3.Error) as exc:
                    row = self._listed_entry(archive_id, catalog, {}, None, error=str(exc))
                rows.append({**row, "path": str(self.root / name)})
            return rows

    def list(self, *, reconcile: bool = True) -> list[dict]:
        with self._locked(create=False) as (dir_fd, catalog):
            if dir_fd is None:
                return []
            return self._list_unlocked(dir_fd, catalog, reconcile=reconcile)

    def set_enabled(self, archive_id: str, enabled: bool, *, include_entry: bool = False) -> dict:
        archive_id = _uuid(archive_id)
        with self._locked(create=False) as (dir_fd, catalog):
            if archive_id not in catalog["archives"]:
                raise ArchiveError("Unknown archive")
            entry = catalog["archives"][archive_id]
            changed = entry["enabled"] != enabled
            entry["enabled"] = enabled
            with _enabled_archives(dir_fd, catalog, self._host()) as archives:
                if changed:
                    self._commit(dir_fd, catalog, archives)
                elif _catalog_revision(self.database) != catalog["catalog_revision"]:
                    _sync_projection(self.database, catalog, archives, self.root)
                result = {
                    "archive_id": archive_id, "enabled": enabled,
                    "retired_files_without_coverage": len(catalog["retired"]) - len(_retired_coverage(catalog, archives)),
                }
                if include_entry:
                    if enabled:
                        result.update(self._listed_entry(archive_id, catalog, archives, archives[archive_id]))
                    else:
                        try:
                            with self._input(dir_fd, catalog, archive_id) as archive:
                                result.update(self._listed_entry(archive_id, catalog, archives, archive))
                        except (ArchiveError, OSError, sqlite3.Error) as exc:
                            result.update(self._listed_entry(archive_id, catalog, archives, None, error=str(exc)))
                return result

    def retire_codex(self, archive_id: str) -> dict:
        archive_id = _uuid(archive_id)
        with self._locked(create=False) as (dir_fd, catalog), _enabled_archives(dir_fd, catalog, self._host()) as enabled:
            if archive_id not in enabled:
                raise ArchiveError("Codex retirement requires an enabled archive")
            if _catalog_revision(self.database) != catalog["catalog_revision"]:
                _sync_projection(self.database, catalog, enabled, self.root)
            archive = enabled[archive_id]
            fingerprints = {_fingerprint(row) for row in archive.covered_files() if row["provider"] == "codex"}
            keys = {"codex": {row["event_key"] for row in archive.events("codex")}}
            cutoff_text = archive.meta["cutoff_before_utc"]
            cutoff = int(_timestamp(cutoff_text).timestamp()) if cutoff_text else None
            raw, _ = _verified_raw_files(
                self.database, keys, cutoff, self.codex_state_db, fingerprints=fingerprints,
            )
            matching = {file_id: row[:4] for file_id, row in raw.items() if row[:4] in fingerprints}
            if matching:
                with tempfile.TemporaryDirectory(prefix="metermesh-archive-retire-") as directory:
                    _compare_without(
                        self.database, Path(directory) / "retired.sqlite", catalog, enabled, self.root,
                        removed_files=set(matching), scope="Codex retirement",
                    )
            previous = {tuple(row) for row in catalog["retired"]}
            all_retired = previous | set(matching.values())
            if all_retired != previous:
                catalog["retired"] = [list(row) for row in sorted(all_retired)]
                entry = catalog["archives"][archive_id]
                entry["verified_at"] = _utc_text(dt.datetime.now(dt.timezone.utc))
                self._commit(dir_fd, catalog, enabled)
            return {
                "archive_id": archive_id, "retired_codex_files": len(all_retired - previous),
                "fingerprints": [list(row) for row in sorted(fingerprints & all_retired)],
                "usage_scope": VERIFICATION_SCOPE,
            }

    def delete(self, archive_id: str) -> dict:
        archive_id = _uuid(archive_id)
        with self._locked(create=False) as (dir_fd, catalog):
            entry = catalog["archives"].get(archive_id)
            if entry is None:
                raise ArchiveError("Unknown archive")
            if entry["enabled"]:
                raise ArchiveError("Disable the archive before deleting it")
            del catalog["archives"][archive_id]
            with _enabled_archives(dir_fd, catalog, self._host()) as enabled:
                self._commit(dir_fd, catalog, enabled)
            with suppress(FileNotFoundError):
                os.unlink(archive_id + SUFFIX, dir_fd=dir_fd)
            os.fsync(dir_fd)
            return {"archive_id": archive_id, "deleted": True}


def run_archive_cli(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(prog="dashboard_api.py archive", description="Manage local MeterMesh usage archives.")
    parser.add_argument("--unibase-db", type=Path, default=resolve_unibase_path())
    parser.add_argument("--host-id")
    parser.add_argument("--codex-db", type=Path, default=os.environ.get("CODEX_USAGE_DB"))
    commands = parser.add_subparsers(dest="action", required=True)
    create = commands.add_parser("create")
    create.add_argument("--before", metavar="YYYY-MM-DD")
    commands.add_parser("list")
    commands.add_parser("verify").add_argument("target", metavar="ID|PATH")
    commands.add_parser("import").add_argument("path", type=Path)
    for name in ("enable", "disable", "retire-codex", "delete"):
        commands.add_parser(name).add_argument("archive_id")
    # Support the same path options on either side of the action.
    for command in commands.choices.values():
        command.add_argument("--unibase-db", type=Path, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        command.add_argument("--host-id", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        command.add_argument("--codex-db", type=Path, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        archives = LocalArchives(Unibase(args.unibase_db), host_id=args.host_id, codex_state_db=args.codex_db)
        if args.action == "create":
            result = archives.create(args.before)
        elif args.action == "list":
            result = archives.list()
        elif args.action == "verify":
            result = archives.verify(args.target)
        elif args.action == "import":
            result = archives.import_file(args.path)
        elif args.action in ("enable", "disable"):
            result = archives.set_enabled(args.archive_id, args.action == "enable")
        elif args.action == "retire-codex":
            result = archives.retire_codex(args.archive_id)
        else:
            result = archives.delete(args.archive_id)
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        print(f"Archive operation failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(json.dumps(result, indent=2, sort_keys=True))
