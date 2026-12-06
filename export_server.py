#!/usr/bin/env python3
"""Standalone, read-only MeterMesh HTTP/HTTPS snapshot export server.

Strictly opt-in and completely isolated from dashboard_api.py write/admin routes
(Settings, Reset, Resync, Forget). Serves only authenticated GET/HEAD requests
for the host's cached validated *.mm.sqlite (v1) snapshot:

  - GET /api/export/meta  -> JSON metadata + ETag
  - GET /api/export       -> binary *.mm.sqlite (optional gzip, If-None-Match -> 304)

Transport policy:
  - Direct TLS via --tls-cert / --tls-key (Python stdlib ssl, TLS 1.2+) allows
    binding to any interface (e.g. Tailscale/WireGuard IP).
  - Plaintext HTTP (with or without --behind-tls-proxy) is strictly restricted
    to loopback interfaces (127.0.0.1 / ::1 / localhost).
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import dataclasses
import datetime as dt
import email.parser
import gzip
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import ssl
import stat
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from host_snapshots import (
    APP_VERSION,
    MAX_SNAPSHOT_BYTES,
    SNAPSHOT_FORMAT_VERSION,
    SNAPSHOT_SUFFIX,
    STREAM_CHUNK_BYTES,
    export_host_snapshot,
    resolve_local_display_name,
    resolve_local_host_id,
    validate_snapshot_file,
)
from unibase import ClosingConnection, resolve_unibase_path, sanitize_error

DEFAULT_EXPORT_HOST = "127.0.0.1"
DEFAULT_EXPORT_PORT = 8766
DEFAULT_MAX_CONCURRENT_DOWNLOADS = 4
DEFAULT_EXPORT_CHECK_INTERVAL = 30.0
DEFAULT_EXPORT_COOLDOWN = 15.0
DEFAULT_REFRESH_TIMEOUT = 180.0
MIN_BEARER_TOKEN_LEN = 32
MAX_REQUEST_LINE_BYTES = 512
MAX_REQUEST_HEADERS = 64
MAX_REQUEST_HEADERS_BYTES = 8192
CLIENT_SOCKET_TIMEOUT = 30.0
REQUEST_HEADER_DEADLINE_SECONDS = 10.0
TLS_HANDSHAKE_TIMEOUT = 10.0
RESPONSE_WRITE_DEADLINE_SECONDS = 120.0
AUTH_FAILURE_WINDOW_SECONDS = 60.0
AUTH_FAILURE_LIMIT = 20
AUTH_FAILURE_MAX_TRACKED_IPS = 1024
ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
HEADER_NAME_RE = re.compile(rb"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
RETAINED_EXPORT_FILES = 2


class ExportConfigError(ValueError):
    """Raised when export_server CLI arguments or security boundaries are invalid."""


@dataclasses.dataclass(frozen=True)
class CachedExportSnapshot:
    host_id: str
    display_name: str
    version: str
    exported_at: str
    source_last_indexed_at: str | None
    app_version: str
    event_count: int
    size_bytes: int
    sha256: str
    snapshot_path: Path
    gzip_path: Path | None
    gzip_size_bytes: int | None
    unibase_generation: tuple[int, str] | None

    def meta_dict(self) -> dict[str, object]:
        return {
            "snapshot_format": SNAPSHOT_FORMAT_VERSION,
            "host_id": self.host_id,
            "display_name": self.display_name,
            "version": self.version,
            "exported_at": self.exported_at,
            "source_last_indexed_at": self.source_last_indexed_at,
            "app_version": self.app_version,
            "event_count": self.event_count,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
        }


ALLOWED_PLAINTEXT_LOOPBACKS = frozenset({
    ipaddress.IPv4Address("127.0.0.1"),
    ipaddress.IPv6Address("::1"),
})


def canonical_plaintext_loopback(host: str) -> str | None:
    """Return canonical '127.0.0.1' or '::1' if host is one of the two approved loopback literals."""
    cleaned = str(host or "").strip()
    if not cleaned:
        return None
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return None
    if addr in ALLOWED_PLAINTEXT_LOOPBACKS:
        return str(addr)
    return None


def is_loopback_bind_host(host: str) -> bool:
    return canonical_plaintext_loopback(host) is not None


def canonical_bind_host(host: str) -> str:
    cleaned = str(host or "").strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    with contextlib.suppress(ValueError):
        return str(ipaddress.ip_address(cleaned))
    return cleaned


def validate_bind_and_tls(
    *,
    host: str,
    tls_cert: Path | None,
    tls_key: Path | None,
    behind_tls_proxy: bool,
) -> tuple[bool, bool]:
    """Validate TLS / proxy / bind-host security policy.

    Returns (use_tls, is_ipv6).
    """
    has_cert = tls_cert is not None
    has_key = tls_key is not None
    if has_cert != has_key:
        raise ExportConfigError("--tls-cert and --tls-key must be specified together")
    use_tls = has_cert and has_key
    if use_tls and behind_tls_proxy:
        raise ExportConfigError("--behind-tls-proxy cannot be combined with --tls-cert/--tls-key")

    loopback = is_loopback_bind_host(host)
    if behind_tls_proxy and not loopback:
        raise ExportConfigError(
            "--behind-tls-proxy strictly requires binding to 127.0.0.1 or ::1"
        )
    if not use_tls and not loopback:
        raise ExportConfigError(
            "Plaintext HTTP export only binds to 127.0.0.1 or ::1; "
            "use --tls-cert/--tls-key for non-loopback interfaces or --behind-tls-proxy on 127.0.0.1 / ::1"
        )

    is_ipv6 = False
    bare_host = canonical_bind_host(host)
    with contextlib.suppress(ValueError):
        is_ipv6 = isinstance(ipaddress.ip_address(bare_host), ipaddress.IPv6Address)
    return use_tls, is_ipv6


def read_private_secret_file(path: Path, *, label: str = "Token file") -> str:
    """Read a secret from an owner-only (0600 or 0400) non-symlink regular file."""
    expanded = Path(path).expanduser()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(expanded, flags)
    except OSError as exc:
        reason = exc.strerror or exc.__class__.__name__
        raise ExportConfigError(f"{label} could not be opened ({reason})") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ExportConfigError(f"{label} must be a regular non-symlink file")
        if os.name == "posix":
            if stat.S_IMODE(st.st_mode) not in {0o400, 0o600}:
                raise ExportConfigError(f"{label} must have exact owner-only permissions (0600 or 0400)")
            if st.st_uid != os.geteuid():
                raise ExportConfigError(f"{label} must be owned by the current user")
        if st.st_size > 16 * 1024:
            raise ExportConfigError(f"{label} is unexpectedly large")
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            fd = -1
            raw = handle.read()
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
    return raw.strip()


def load_export_token(
    *,
    token_file: Path | None = None,
    token_env: str | None = None,
    environ: dict[str, str] | None = None,
) -> str:
    """Load and validate the high-entropy bearer token from a private file or env var."""
    env = os.environ if environ is None else environ
    if token_file is not None and token_env is not None:
        raise ExportConfigError("Specify either --token-file or --token-env, not both")

    if token_file is not None:
        token = read_private_secret_file(token_file, label="Export token file")
    elif token_env is not None:
        var_name = token_env.strip()
        if not ENV_VAR_NAME_RE.match(var_name):
            raise ExportConfigError("Invalid environment variable name for --token-env")
        token = str(env.get(var_name) or "").strip()
    else:
        token = str(env.get("METERMESH_EXPORT_TOKEN") or "").strip()

    if not token:
        raise ExportConfigError(
            "Export server requires a bearer token via --token-file, --token-env, or METERMESH_EXPORT_TOKEN"
        )
    if len(token) < MIN_BEARER_TOKEN_LEN:
        raise ExportConfigError(
            f"Export bearer token must be at least {MIN_BEARER_TOKEN_LEN} characters long"
        )
    if any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in token):
        raise ExportConfigError("Export bearer token must consist of printable ASCII characters without whitespace")
    return token


def build_tls_context(tls_cert: Path, tls_key: Path) -> ssl.SSLContext:
    cert_path = Path(tls_cert).expanduser()
    key_path = Path(tls_key).expanduser()
    if not cert_path.is_file():
        raise ExportConfigError("TLS certificate file not found")
    if not key_path.is_file():
        raise ExportConfigError("TLS key file not found")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        context.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    except (ssl.SSLError, OSError) as exc:
        raise ExportConfigError("Could not load TLS certificate/key") from exc
    return context


@contextlib.contextmanager
def _export_flock(lock_path: Path, *, blocking: bool = False):
    try:
        import fcntl
    except ImportError:
        yield True
        return
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    try:
        mode = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            fcntl.flock(fd, mode)
            acquired = True
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        if acquired:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


def _read_unibase_generation(unibase_path: Path) -> tuple[int, str] | None:
    """Read main Unibase (generation, state) read-only from app_settings without blocking writers."""
    if not unibase_path.is_file():
        return None
    uri = unibase_path.resolve().as_uri() + "?mode=ro"
    try:
        with sqlite3.connect(uri, uri=True, timeout=5, factory=ClosingConnection) as conn:
            conn.execute("pragma query_only = on")
            conn.execute("pragma busy_timeout = 5000")
            row = conn.execute("select generation, state from app_settings where id = 1").fetchone()
            if row is None:
                return None
            return (int(row[0]), str(row[1] or ""))
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return None


def _hash_file_sha256(path: Path) -> tuple[str, int]:
    hasher = hashlib.sha256()
    size = 0
    with path.open("rb") as reader:
        while True:
            chunk = reader.read(STREAM_CHUNK_BYTES)
            if not chunk:
                break
            size += len(chunk)
            hasher.update(chunk)
    return hasher.hexdigest(), size


def _write_gzip_companion(src: Path, dst: Path) -> int:
    tmp_path = dst.with_name(f".{dst.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as raw_out:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw_out, compresslevel=5, mtime=0) as gz:
                with src.open("rb") as reader:
                    while True:
                        chunk = reader.read(STREAM_CHUNK_BYTES)
                        if not chunk:
                            break
                        gz.write(chunk)
            raw_out.flush()
            os.fsync(raw_out.fileno())
        os.replace(tmp_path, dst)
        with contextlib.suppress(OSError):
            os.chmod(dst, 0o600)
        return dst.stat().st_size
    finally:
        if tmp_path.exists():
            with contextlib.suppress(OSError):
                tmp_path.unlink()


class ExportCacheManager:
    """Maintains a validated, pre-compressed immutable snapshot file for fast HTTP streaming."""

    def __init__(
        self,
        unibase_path: Path,
        *,
        host_id: str | None = None,
        display_name: str | None = None,
        cache_dir: Path | None = None,
        cooldown_seconds: float = DEFAULT_EXPORT_COOLDOWN,
        refresh_provider_args: list[str] | None = None,
        dashboard_script_path: Path | None = None,
        refresh_timeout: float = DEFAULT_REFRESH_TIMEOUT,
    ) -> None:
        self.unibase_path = Path(unibase_path).expanduser()
        self.host_id = host_id
        self.display_name = display_name
        self.cache_dir = (
            Path(cache_dir).expanduser()
            if cache_dir is not None
            else self.unibase_path.parent / "export-cache"
        )
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self.refresh_provider_args = list(refresh_provider_args or [])
        self.dashboard_script_path = (
            Path(dashboard_script_path)
            if dashboard_script_path is not None
            else Path(__file__).resolve().with_name("dashboard_api.py")
        )
        self.refresh_timeout = max(5.0, float(refresh_timeout))

        self._state_lock = threading.Lock()
        self._build_lock = threading.Lock()
        self._current: CachedExportSnapshot | None = None
        self._last_build_monotonic: float = 0.0
        self._last_error: str | None = None

    def current(self) -> CachedExportSnapshot | None:
        with self._state_lock:
            return self._current

    def last_error(self) -> str | None:
        with self._state_lock:
            return self._last_error

    def _ensure_cache_dir(self) -> None:
        if self.cache_dir.is_symlink():
            raise ExportConfigError("Export cache directory must not be a symlink")
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(self.cache_dir, 0o700)

    def _gc_old_files(self, keep_names: set[str]) -> None:
        candidates: list[tuple[int, str, Path]] = []
        try:
            for entry in self.cache_dir.iterdir():
                if entry.is_symlink() or not entry.is_file():
                    continue
                if entry.name.startswith("."):
                    continue
                if not (entry.name.endswith(SNAPSHOT_SUFFIX) or entry.name.endswith(SNAPSHOT_SUFFIX + ".gz")):
                    continue
                if entry.name in keep_names:
                    continue
                with contextlib.suppress(OSError):
                    candidates.append((entry.stat().st_mtime_ns, entry.name, entry))
        except OSError:
            return
        candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
        extra_keep = max(RETAINED_EXPORT_FILES * 2 - len(keep_names), 0)
        for _, _, victim in candidates[extra_keep:]:
            with contextlib.suppress(OSError):
                victim.unlink()

    def _promote_staged_export(
        self,
        staged_path: Path,
        *,
        generation: tuple[int, str] | None,
    ) -> CachedExportSnapshot:
        validated = validate_snapshot_file(staged_path, max_bytes=MAX_SNAPSHOT_BYTES)
        validated_host_id = str(validated["host_id"])
        validated_display_name = str(validated["display_name"])
        validated_event_count = int(validated["event_count"])
        validated_app_version = str(validated.get("app_version") or APP_VERSION)

        with self._state_lock:
            prev = self._current
        # Preserve the cached snapshot and ETag whenever the transactional Unibase
        # generation/state and host identity are unchanged. Intentionally exclude
        # source_last_indexed_at here because headless --refresh stamps claude/live's
        # last_successful_scan on every no-op tick even with 0 new events, which would
        # otherwise rotate the SHA-256 and defeat If-None-Match / 304 Not Modified.
        if (
            prev is not None
            and prev.snapshot_path.is_file()
            and generation is not None
            and prev.unibase_generation == generation
            and prev.host_id == validated_host_id
            and prev.display_name == validated_display_name
            and prev.event_count == validated_event_count
            and prev.app_version == validated_app_version
        ):
            with contextlib.suppress(OSError):
                staged_path.unlink()
            with self._state_lock:
                self._last_error = None
            return prev

        sha256_hex, size_bytes = _hash_file_sha256(staged_path)

        if prev is not None and prev.sha256 == sha256_hex and prev.snapshot_path.is_file():
            with contextlib.suppress(OSError):
                staged_path.unlink()
            updated = dataclasses.replace(prev, unibase_generation=generation)
            with self._state_lock:
                self._current = updated
                self._last_error = None
            return updated

        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        version = f"{stamp}-{sha256_hex[:12]}"
        final_path = self.cache_dir / f"{version}{SNAPSHOT_SUFFIX}"
        os.replace(staged_path, final_path)
        with contextlib.suppress(OSError):
            os.chmod(final_path, 0o600)

        gzip_path = self.cache_dir / f"{version}{SNAPSHOT_SUFFIX}.gz"
        gzip_size: int | None = None
        try:
            gzip_size = _write_gzip_companion(final_path, gzip_path)
        except OSError:
            gzip_path = None
            gzip_size = None

        snapshot = CachedExportSnapshot(
            host_id=str(validated["host_id"]),
            display_name=str(validated["display_name"]),
            version=version,
            exported_at=str(validated["exported_at"]),
            source_last_indexed_at=(
                str(validated["source_last_indexed_at"]) if validated["source_last_indexed_at"] else None
            ),
            app_version=str(validated.get("app_version") or APP_VERSION),
            event_count=int(validated["event_count"]),
            size_bytes=size_bytes,
            sha256=sha256_hex,
            snapshot_path=final_path,
            gzip_path=gzip_path,
            gzip_size_bytes=gzip_size,
            unibase_generation=generation,
        )
        with self._state_lock:
            self._current = snapshot
            self._last_error = None

        keep = {final_path.name}
        if gzip_path is not None:
            keep.add(gzip_path.name)
        self._gc_old_files(keep)
        return snapshot

    def rebuild_from_unibase(self, *, force: bool = False) -> bool:
        """Rebuild the cached export if Unibase generation advanced (or force=True)."""
        if not self.unibase_path.is_file():
            return False
        with self._build_lock:
            now = time.monotonic()
            if not force and self._last_build_monotonic and (now - self._last_build_monotonic) < self.cooldown_seconds:
                return False
            generation = _read_unibase_generation(self.unibase_path)
            with self._state_lock:
                current = self._current
            if (
                not force
                and current is not None
                and generation is not None
                and current.unibase_generation == generation
                and current.snapshot_path.is_file()
            ):
                return False

            self._ensure_cache_dir()
            lock_path = self.cache_dir / ".export.lock"
            with _export_flock(lock_path, blocking=False) as acquired:
                if not acquired:
                    return False
                staged_path = self.cache_dir / f".stage.{os.getpid()}.{secrets.token_hex(6)}{SNAPSHOT_SUFFIX}"
                try:
                    resolved_host_id = resolve_local_host_id(
                        self.unibase_path, cli_value=self.host_id, require_persist=True
                    )
                    resolved_display_name = resolve_local_display_name(cli_value=self.display_name)
                    export_meta = export_host_snapshot(
                        self.unibase_path,
                        staged_path,
                        host_id=resolved_host_id,
                        display_name=resolved_display_name,
                    )
                    snapshot_generation = export_meta.get("source_generation")
                    resolved_gen = (
                        (int(snapshot_generation[0]), str(snapshot_generation[1]))
                        if isinstance(snapshot_generation, (tuple, list)) and len(snapshot_generation) == 2
                        else generation
                    )
                    self._promote_staged_export(staged_path, generation=resolved_gen)
                    self._last_build_monotonic = time.monotonic()
                    return True
                except Exception as exc:  # noqa: BLE001
                    with self._state_lock:
                        self._last_error = sanitize_error(exc) or "Snapshot export failed"
                    return False
                finally:
                    if staged_path.exists():
                        with contextlib.suppress(OSError):
                            staged_path.unlink()

    def refresh_and_rebuild(self, *, force: bool = False) -> bool:
        """Run isolated `dashboard_api.py export --refresh` subprocess under flock + cooldown."""
        with self._build_lock:
            now = time.monotonic()
            if not force and self._last_build_monotonic and (now - self._last_build_monotonic) < self.cooldown_seconds:
                return False

            self._ensure_cache_dir()
            lock_path = self.cache_dir / ".export.lock"
            with _export_flock(lock_path, blocking=False) as acquired:
                if not acquired:
                    return False

                staged_path = self.cache_dir / f".refresh.{os.getpid()}.{secrets.token_hex(6)}{SNAPSHOT_SUFFIX}"
                meta_out_path = self.cache_dir / f".refresh-meta.{os.getpid()}.{secrets.token_hex(6)}.json"
                cmd = [
                    sys.executable,
                    str(self.dashboard_script_path),
                    "export",
                    str(staged_path),
                    "--refresh",
                    "--unibase-db",
                    str(self.unibase_path),
                    "--meta-out",
                    str(meta_out_path),
                    *self.refresh_provider_args,
                ]
                if self.host_id:
                    cmd.extend(["--host-id", self.host_id])
                if self.display_name:
                    cmd.extend(["--host-name", self.display_name])
                try:
                    proc = subprocess.run(
                        cmd,
                        capture_output=True,
                        text=True,
                        timeout=self.refresh_timeout,
                        check=False,
                    )
                    if proc.returncode != 0:
                        err_text = (proc.stderr or proc.stdout or "").strip()
                        with self._state_lock:
                            self._last_error = sanitize_error(err_text) or f"Refresh exited with status {proc.returncode}"
                        return False
                    if not staged_path.is_file():
                        with self._state_lock:
                            self._last_error = "Refresh did not produce a snapshot file"
                        return False
                    generation: tuple[int, str] | None = None
                    if meta_out_path.is_file() and not meta_out_path.is_symlink():
                        with contextlib.suppress(OSError, ValueError, TypeError, json.JSONDecodeError):
                            parsed_meta = json.loads(meta_out_path.read_text(encoding="utf-8"))
                            sg = parsed_meta.get("source_generation")
                            if isinstance(sg, list) and len(sg) == 2:
                                generation = (int(sg[0]), str(sg[1]))
                    self._promote_staged_export(staged_path, generation=generation)
                    self._last_build_monotonic = time.monotonic()
                    return True
                except (subprocess.TimeoutExpired, OSError, Exception) as exc:  # noqa: BLE001
                    with self._state_lock:
                        self._last_error = sanitize_error(exc) or "Refresh failed"
                    return False
                finally:
                    for tmp_file in (staged_path, meta_out_path):
                        if tmp_file.exists():
                            with contextlib.suppress(OSError):
                                tmp_file.unlink()


class _AuthFailureTracker:
    """Bounded per-IP sliding-window tracker to throttle bearer-token brute force."""

    def __init__(
        self,
        *,
        limit: int = AUTH_FAILURE_LIMIT,
        window_seconds: float = AUTH_FAILURE_WINDOW_SECONDS,
        max_ips: int = AUTH_FAILURE_MAX_TRACKED_IPS,
    ) -> None:
        self._limit = limit
        self._window = window_seconds
        self._max_ips = max_ips
        self._lock = threading.Lock()
        self._failures: dict[str, collections.deque[float]] = {}

    def is_limited(self, client_ip: str) -> bool:
        now = time.monotonic()
        cutoff = now - self._window
        with self._lock:
            bucket = self._failures.get(client_ip)
            if not bucket:
                return False
            while bucket and bucket[0] < cutoff:
                bucket.popleft()
            if not bucket:
                self._failures.pop(client_ip, None)
                return False
            return len(bucket) >= self._limit

    def record_failure(self, client_ip: str) -> None:
        now = time.monotonic()
        cutoff = now - self._window
        with self._lock:
            bucket = self._failures.get(client_ip)
            if bucket is None:
                if len(self._failures) >= self._max_ips:
                    self._failures.pop(next(iter(self._failures)))
                bucket = collections.deque()
                self._failures[client_ip] = bucket
            while bucket and bucket[0] < cutoff:
                bucket.popleft()
            bucket.append(now)

    def clear(self, client_ip: str) -> None:
        with self._lock:
            self._failures.pop(client_ip, None)


def _etag_matches(if_none_match: str | None, sha256_hex: str) -> bool:
    if not if_none_match:
        return False
    target = sha256_hex.strip().lower()
    for raw_tag in if_none_match.split(","):
        tag = raw_tag.strip()
        if tag == "*":
            return True
        if tag.startswith("W/") or tag.startswith("w/"):
            tag = tag[2:].strip()
        if len(tag) >= 2 and tag[0] == '"' and tag[-1] == '"':
            tag = tag[1:-1].strip()
        if tag.lower() == target:
            return True
    return False


def _accepts_gzip(accept_encoding: str | None) -> bool:
    if not accept_encoding:
        return False
    for raw_part in accept_encoding.split(","):
        part = raw_part.strip().lower()
        if not part:
            continue
        pieces = [p.strip() for p in part.split(";")]
        if pieces[0] != "gzip":
            continue
        q_val = 1.0
        for param in pieces[1:]:
            if param.startswith("q="):
                try:
                    q_val = float(param[2:])
                except ValueError:
                    q_val = 0.0
        if q_val > 0.0:
            return True
    return False


class _HeaderLimitExceeded(Exception):
    """Raised during streaming header parsing when header count or bytes exceed limits."""


class _MalformedHeaders(Exception):
    """Raised when request line or headers are incomplete or syntactically invalid."""


class ExportHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_class: type[BaseHTTPRequestHandler],
        *,
        cache_manager: ExportCacheManager,
        bearer_token: str,
        max_concurrent_downloads: int = DEFAULT_MAX_CONCURRENT_DOWNLOADS,
        max_connections: int | None = None,
        is_ipv6: bool = False,
        tls_context: ssl.SSLContext | None = None,
        header_timeout: float = REQUEST_HEADER_DEADLINE_SECONDS,
        tls_handshake_timeout: float = TLS_HANDSHAKE_TIMEOUT,
        write_timeout: float = RESPONSE_WRITE_DEADLINE_SECONDS,
    ) -> None:
        self.address_family = socket.AF_INET6 if is_ipv6 else socket.AF_INET
        self.cache_manager = cache_manager
        self.bearer_token = bearer_token
        dl_cap = max(1, int(max_concurrent_downloads))
        self.download_semaphore = threading.BoundedSemaphore(dl_cap)
        conn_cap = max(dl_cap * 4, 16) if max_connections is None else max(1, int(max_connections))
        self.connection_semaphore = threading.BoundedSemaphore(conn_cap)
        self.auth_tracker = _AuthFailureTracker()
        # Keep TLS handshake off the accept thread; perform wrap_socket per worker with a timeout.
        self.tls_context = tls_context
        self.header_timeout = max(0.05, float(header_timeout))
        self.tls_handshake_timeout = max(0.05, float(tls_handshake_timeout))
        self.write_timeout = max(0.1, float(write_timeout))
        super().__init__(server_address, handler_class)

    def process_request(self, request, client_address) -> None:
        if not self.connection_semaphore.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.connection_semaphore.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        wrapped = request
        try:
            wrapped.settimeout(self.tls_handshake_timeout if self.tls_context is not None else CLIENT_SOCKET_TIMEOUT)
            if self.tls_context is not None:
                try:
                    wrapped = self.tls_context.wrap_socket(wrapped, server_side=True)
                except (ssl.SSLError, TimeoutError, OSError):
                    return
            wrapped.settimeout(CLIENT_SOCKET_TIMEOUT)
            self.finish_request(wrapped, client_address)
        except Exception:
            self.handle_error(wrapped, client_address)
        finally:
            self.shutdown_request(wrapped)
            self.connection_semaphore.release()


class ExportRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    default_request_version = "HTTP/1.1"
    server_version = "MeterMeshExport"
    sys_version = ""

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(CLIENT_SOCKET_TIMEOUT)
        self._read_buf = bytearray()

    def _read_line_with_deadline(self, max_bytes: int, deadline: float) -> bytes:
        """Read up to a newline or max_bytes while enforcing an absolute wall-clock deadline."""
        while True:
            nl = self._read_buf.find(b"\n")
            if nl != -1:
                end = nl + 1
                if end > max_bytes:
                    line = bytes(self._read_buf[:max_bytes])
                    del self._read_buf[:max_bytes]
                    return line
                line = bytes(self._read_buf[:end])
                del self._read_buf[:end]
                return line
            if len(self._read_buf) >= max_bytes:
                line = bytes(self._read_buf[:max_bytes])
                del self._read_buf[:max_bytes]
                return line
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Request header deadline exceeded")
            self.connection.settimeout(min(CLIENT_SOCKET_TIMEOUT, max(0.001, remaining)))
            read_size = min(4096, max(1, max_bytes - len(self._read_buf) + 64))
            chunk = self.connection.recv(read_size)
            if not chunk:
                line = bytes(self._read_buf)
                self._read_buf.clear()
                return line
            self._read_buf.extend(chunk)

    def _read_bounded_headers(self, deadline: float) -> email.message.Message:
        raw_lines: list[bytes] = []
        total_bytes = 0
        header_count = 0
        found_terminator = False
        while True:
            remaining = (MAX_REQUEST_HEADERS_BYTES - total_bytes) + 2
            if remaining <= 0:
                raise _HeaderLimitExceeded("Request headers too large")
            line = self._read_line_with_deadline(remaining, deadline)
            if not line:
                break
            total_bytes += len(line)
            if total_bytes > MAX_REQUEST_HEADERS_BYTES:
                raise _HeaderLimitExceeded("Request headers too large")
            if not line.endswith(b"\n"):
                raise _MalformedHeaders("Incomplete request headers")
            if line in (b"\r\n", b"\n"):
                found_terminator = True
                break
            stripped = line[:-2] if line.endswith(b"\r\n") else line[:-1]
            if b"\r" in stripped or b"\x00" in stripped:
                raise _MalformedHeaders("Malformed request header")
            if not stripped or stripped[0:1] in (b" ", b"\t"):
                raise _MalformedHeaders("Malformed request header")
            colon_idx = stripped.find(b":")
            if colon_idx <= 0:
                raise _MalformedHeaders("Malformed request header")
            header_name = stripped[:colon_idx]
            header_val = stripped[colon_idx + 1:]
            if not HEADER_NAME_RE.match(header_name):
                raise _MalformedHeaders("Invalid request header name")
            if any((b < 0x20 and b != 0x09) or b == 0x7F for b in header_val):
                raise _MalformedHeaders("Invalid request header value")
            header_count += 1
            if header_count > MAX_REQUEST_HEADERS:
                raise _HeaderLimitExceeded("Too many request headers")
            raw_lines.append(line)
        if not found_terminator:
            raise _MalformedHeaders("Incomplete request headers")
        header_blob = b"".join(raw_lines).decode("iso-8859-1")
        parsed = email.parser.Parser(_class=self.MessageClass).parsestr(header_blob)
        if getattr(parsed, "defects", None):
            raise _MalformedHeaders("Malformed request headers")
        return parsed

    def parse_request(self, header_deadline: float | None = None) -> bool:
        self.requestline = ""
        self.path = ""
        self.command = "HEAD" if self.raw_requestline.startswith((b"HEAD ", b"HEAD\t")) else ""
        self.request_version = version = self.default_request_version
        self.close_connection = True
        if not self.raw_requestline.endswith(b"\n"):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Incomplete request line"})
            return False
        raw_stripped = (
            self.raw_requestline[:-2]
            if self.raw_requestline.endswith(b"\r\n")
            else self.raw_requestline[:-1]
        )
        if b"\r" in raw_stripped or b"\x00" in raw_stripped:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Malformed request line"})
            return False
        requestline = str(raw_stripped, "iso-8859-1")
        self.requestline = requestline
        words = requestline.split()
        if len(words) == 0:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Empty request line"})
            return False
        if len(words) >= 3:
            version = words[-1]
            try:
                if not version.startswith("HTTP/"):
                    raise ValueError
                base_version_number = version.split("/", 1)[1]
                version_number = base_version_number.split(".")
                if len(version_number) != 2:
                    raise ValueError
                if any(not part.isdigit() for part in version_number):
                    raise ValueError
                version_tuple = (int(version_number[0]), int(version_number[1]))
            except (ValueError, IndexError):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Bad request version"})
                return False
            if version_tuple >= (2, 0):
                self._send_json(HTTPStatus.HTTP_VERSION_NOT_SUPPORTED, {"error": "Unsupported HTTP version"})
                return False
            self.request_version = version

        if not 2 <= len(words) <= 3:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Bad request syntax"})
            return False

        self.command, self.path = words[0], words[1]
        if len(self.path.encode("utf-8", errors="replace")) > MAX_REQUEST_LINE_BYTES:
            self._send_json(HTTPStatus.REQUEST_URI_TOO_LONG, {"error": "Request URI too long"})
            return False

        server: ExportHTTPServer = self.server  # type: ignore[assignment]
        deadline = (
            header_deadline
            if header_deadline is not None
            else (time.monotonic() + server.header_timeout)
        )
        try:
            self.headers = self._read_bounded_headers(deadline)
        except _HeaderLimitExceeded as exc:
            self._send_json(HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE, {"error": str(exc)})
            return False
        except _MalformedHeaders as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return False

        # Close every connection after a single export response so keep-alive clients
        # cannot pin bounded connection worker slots indefinitely.
        self.close_connection = True
        return True

    def handle_one_request(self) -> None:
        server: ExportHTTPServer = self.server  # type: ignore[assignment]
        header_deadline = time.monotonic() + server.header_timeout
        self.requestline = ""
        self.request_version = self.default_request_version
        self.command = ""
        self.path = ""
        try:
            self.raw_requestline = self._read_line_with_deadline(MAX_REQUEST_LINE_BYTES + 2, header_deadline)
            if len(self.raw_requestline) > MAX_REQUEST_LINE_BYTES:
                self.requestline = ""
                self.request_version = self.default_request_version
                self.command = "HEAD" if self.raw_requestline.startswith((b"HEAD ", b"HEAD\t")) else ""
                self.close_connection = True
                self._send_json(HTTPStatus.REQUEST_URI_TOO_LONG, {"error": "Request line too long"})
                return
            if not self.raw_requestline:
                self.close_connection = True
                return
            if not self.parse_request(header_deadline=header_deadline):
                self.close_connection = True
                return
            self.connection.settimeout(CLIENT_SOCKET_TIMEOUT)
            if self.command == "GET":
                self.do_GET()
            elif self.command == "HEAD":
                self.do_HEAD()
            else:
                self.close_connection = True
                self._method_not_allowed()
            self.wfile.flush()
        except TimeoutError:
            self.close_connection = True
        except (BrokenPipeError, ConnectionResetError, ssl.SSLError, OSError):
            self.close_connection = True

    def _send_json(
        self,
        status: int,
        payload: dict[str, object],
        *,
        extra_headers: dict[str, str] | None = None,
        head_only: bool | None = None,
    ) -> None:
        suppress_body = bool(head_only) or (getattr(self, "command", None) == "HEAD")
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        if not suppress_body:
            with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
                self.wfile.write(body)
        with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
            self.wfile.flush()

    def _reject_request_body(self, *, head_only: bool = False) -> bool:
        if self.headers.get_all("Transfer-Encoding"):
            self.close_connection = True
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "Request body is not permitted"},
                head_only=head_only,
            )
            return False
        cl_values = self.headers.get_all("Content-Length") or []
        if len(cl_values) > 1:
            self.close_connection = True
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "Ambiguous Content-Length headers"},
                head_only=head_only,
            )
            return False
        if len(cl_values) == 1:
            try:
                cl = int(cl_values[0].strip())
            except ValueError:
                self.close_connection = True
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "Invalid Content-Length header"},
                    head_only=head_only,
                )
                return False
            if cl != 0:
                self.close_connection = True
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "Request body is not permitted"},
                    head_only=head_only,
                )
                return False
        return True

    def _authenticate(self, *, head_only: bool = False) -> bool:
        server: ExportHTTPServer = self.server  # type: ignore[assignment]
        client_ip = self.client_address[0] if self.client_address else "unknown"
        if server.auth_tracker.is_limited(client_ip):
            self._send_json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"error": "Too many authentication failures"},
                extra_headers={"Retry-After": "60"},
                head_only=head_only,
            )
            return False

        auth_header = self.headers.get("Authorization") or ""
        prefix = "Bearer "
        presented = auth_header[len(prefix):] if auth_header.startswith(prefix) else ""
        if not presented or not hmac.compare_digest(presented.encode("utf-8"), server.bearer_token.encode("utf-8")):
            server.auth_tracker.record_failure(client_ip)
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"error": "Unauthorized"},
                extra_headers={"WWW-Authenticate": 'Bearer realm="metermesh-export"'},
                head_only=head_only,
            )
            return False

        server.auth_tracker.clear(client_ip)
        return True

    def _handle_read(self, *, head_only: bool) -> None:
        if not self._reject_request_body(head_only=head_only):
            return
        if not self._authenticate(head_only=head_only):
            return

        parsed = urlparse(self.path)
        path = parsed.path
        if path not in {"/api/export/meta", "/api/export"}:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"}, head_only=head_only)
            return

        server: ExportHTTPServer = self.server  # type: ignore[assignment]
        snapshot = server.cache_manager.current()
        if snapshot is None or not snapshot.snapshot_path.is_file():
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"error": "Snapshot not ready yet"},
                extra_headers={"Retry-After": "5"},
                head_only=head_only,
            )
            return

        etag = f'W/"{snapshot.sha256}"'
        if path == "/api/export/meta":
            self._send_json(
                HTTPStatus.OK,
                snapshot.meta_dict(),
                extra_headers={
                    "ETag": etag,
                    "X-MeterMesh-SHA256": snapshot.sha256,
                    "X-MeterMesh-Host-Id": snapshot.host_id,
                    "X-MeterMesh-Format": str(SNAPSHOT_FORMAT_VERSION),
                },
                head_only=head_only,
            )
            return

        if _etag_matches(self.headers.get("If-None-Match"), snapshot.sha256):
            self.close_connection = True
            self.send_response(HTTPStatus.NOT_MODIFIED)
            self.send_header("ETag", etag)
            self.send_header("X-MeterMesh-SHA256", snapshot.sha256)
            self.send_header("X-MeterMesh-Host-Id", snapshot.host_id)
            self.send_header("X-MeterMesh-Format", str(SNAPSHOT_FORMAT_VERSION))
            self.send_header("Connection", "close")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Vary", "Accept-Encoding")
            self.end_headers()
            return

        acquired = server.download_semaphore.acquire(blocking=True, timeout=0.5)
        if not acquired:
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"error": "Too many concurrent snapshot downloads"},
                extra_headers={"Retry-After": "2"},
                head_only=head_only,
            )
            return

        try:
            use_gzip = (
                _accepts_gzip(self.headers.get("Accept-Encoding"))
                and snapshot.gzip_path is not None
                and snapshot.gzip_path.is_file()
            )
            serve_path = snapshot.gzip_path if (use_gzip and snapshot.gzip_path is not None) else snapshot.snapshot_path
            try:
                fd = os.open(serve_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            except OSError:
                self._send_json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"error": "Snapshot temporarily unavailable"},
                    extra_headers={"Retry-After": "2"},
                    head_only=head_only,
                )
                return

            with os.fdopen(fd, "rb") as reader:
                file_size = os.fstat(reader.fileno()).st_size
                self.close_connection = True
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/vnd.metermesh.snapshot+sqlite3")
                self.send_header("Content-Length", str(file_size))
                self.send_header("Connection", "close")
                self.send_header("ETag", etag)
                self.send_header("X-MeterMesh-SHA256", snapshot.sha256)
                self.send_header("X-MeterMesh-Host-Id", snapshot.host_id)
                self.send_header("X-MeterMesh-Format", str(SNAPSHOT_FORMAT_VERSION))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Vary", "Accept-Encoding")
                if use_gzip:
                    self.send_header("Content-Encoding", "gzip")
                self.end_headers()
                if not head_only:
                    write_deadline = time.monotonic() + server.write_timeout
                    while True:
                        remaining = write_deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        self.connection.settimeout(min(CLIENT_SOCKET_TIMEOUT, max(0.001, remaining)))
                        chunk = reader.read(STREAM_CHUNK_BYTES)
                        if not chunk:
                            break
                        try:
                            self.wfile.write(chunk)
                        except (BrokenPipeError, ConnectionResetError, TimeoutError, ssl.SSLError, OSError):
                            break
        finally:
            server.download_semaphore.release()

    def _method_not_allowed(self) -> None:
        self._send_json(
            HTTPStatus.METHOD_NOT_ALLOWED,
            {"error": "Method not allowed"},
            extra_headers={"Allow": "GET, HEAD"},
        )

    def do_GET(self) -> None:
        self._handle_read(head_only=False)

    def do_HEAD(self) -> None:
        self._handle_read(head_only=True)

    def do_POST(self) -> None:
        self._method_not_allowed()

    def do_PUT(self) -> None:
        self._method_not_allowed()

    def do_PATCH(self) -> None:
        self._method_not_allowed()

    def do_DELETE(self) -> None:
        self._method_not_allowed()

    def do_OPTIONS(self) -> None:
        self._method_not_allowed()

    def log_message(self, format: str, *args: object) -> None:
        # Never log Authorization headers, tokens, query strings, or arbitrary unknown paths.
        parsed_path = urlparse(getattr(self, "path", "") or "").path
        route_label = parsed_path if parsed_path in {"/api/export", "/api/export/meta"} else "<unknown>"
        method = getattr(self, "command", "-")
        if method not in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}:
            method = "OTHER"
        status = args[1] if len(args) > 1 else "-"
        print(
            f"[MeterMesh export] {method} {route_label} {status}",
            flush=True,
        )


def start_export_background_loops(
    cache_manager: ExportCacheManager,
    *,
    stop_event: threading.Event,
    check_interval: float = DEFAULT_EXPORT_CHECK_INTERVAL,
    refresh_interval: float | None = None,
) -> list[threading.Thread]:
    """Start background export freshness loops (generation watcher and optional refresh loop)."""
    threads: list[threading.Thread] = []

    if refresh_interval is not None and refresh_interval > 0:
        interval = max(15.0, float(refresh_interval))

        def refresh_worker() -> None:
            # Perform an immediate initial refresh if no cached snapshot exists yet.
            if cache_manager.current() is None:
                cache_manager.refresh_and_rebuild(force=True)
            while not stop_event.wait(interval):
                cache_manager.refresh_and_rebuild(force=False)

        t_refresh = threading.Thread(target=refresh_worker, name="metermesh-export-refresh", daemon=True)
        t_refresh.start()
        threads.append(t_refresh)

    poll = max(5.0, float(check_interval))

    def watch_worker() -> None:
        while not stop_event.wait(poll):
            cache_manager.rebuild_from_unibase(force=False)

    t_watch = threading.Thread(target=watch_worker, name="metermesh-export-watch", daemon=True)
    t_watch.start()
    threads.append(t_watch)
    return threads


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Serve read-only authenticated MeterMesh *.mm.sqlite snapshots over HTTP(S)."
    )
    parser.add_argument("--host", default=os.environ.get("METERMESH_EXPORT_HOST", DEFAULT_EXPORT_HOST))
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("METERMESH_EXPORT_PORT", str(DEFAULT_EXPORT_PORT))),
    )
    parser.add_argument("--unibase-db", type=Path, default=resolve_unibase_path())
    parser.add_argument("--host-id", default=os.environ.get("METERMESH_HOST_ID") or None)
    parser.add_argument("--host-name", default=os.environ.get("METERMESH_HOST_NAME") or None)
    parser.add_argument(
        "--token-file",
        type=Path,
        default=Path(os.environ["METERMESH_EXPORT_TOKEN_FILE"])
        if os.environ.get("METERMESH_EXPORT_TOKEN_FILE")
        else None,
        help="Path to an owner-only (0600) file containing the bearer token (>= 32 chars).",
    )
    parser.add_argument(
        "--token-env",
        default=os.environ.get("METERMESH_EXPORT_TOKEN_ENV") or None,
        help="Environment variable name holding the bearer token (>= 32 chars). Defaults to METERMESH_EXPORT_TOKEN.",
    )
    parser.add_argument(
        "--tls-cert",
        type=Path,
        default=Path(os.environ["METERMESH_EXPORT_TLS_CERT"])
        if os.environ.get("METERMESH_EXPORT_TLS_CERT")
        else None,
        help="PEM TLS certificate file for direct HTTPS.",
    )
    parser.add_argument(
        "--tls-key",
        type=Path,
        default=Path(os.environ["METERMESH_EXPORT_TLS_KEY"])
        if os.environ.get("METERMESH_EXPORT_TLS_KEY")
        else None,
        help="PEM TLS private key file for direct HTTPS.",
    )
    parser.add_argument(
        "--behind-tls-proxy",
        action="store_true",
        default=os.environ.get("METERMESH_EXPORT_BEHIND_TLS_PROXY", "").strip().lower() in {"1", "true", "yes"},
        help="Serve plaintext HTTP behind a local TLS reverse proxy (strictly requires loopback --host).",
    )
    parser.add_argument(
        "--refresh-interval",
        type=float,
        default=(
            float(os.environ["METERMESH_EXPORT_REFRESH_INTERVAL"])
            if os.environ.get("METERMESH_EXPORT_REFRESH_INTERVAL")
            else None
        ),
        help="Optional headless refresh interval in seconds (runs local source refresh + export under flock).",
    )
    parser.add_argument(
        "--export-check-interval",
        type=float,
        default=DEFAULT_EXPORT_CHECK_INTERVAL,
        help="Interval in seconds to check Unibase generation for snapshot rebuilds.",
    )
    parser.add_argument(
        "--export-cooldown",
        type=float,
        default=DEFAULT_EXPORT_COOLDOWN,
        help="Minimum seconds between consecutive cached snapshot rebuilds.",
    )
    parser.add_argument(
        "--max-concurrent-downloads",
        type=int,
        default=DEFAULT_MAX_CONCURRENT_DOWNLOADS,
        help="Maximum simultaneous snapshot download streams.",
    )
    # Optional provider path flags forwarded ONLY to isolated `dashboard_api.py export --refresh`
    # when --refresh-interval is enabled on headless hosts.
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--claude-projects", type=Path, default=None)
    parser.add_argument("--opencode-db", type=Path, default=None)
    parser.add_argument("--antigravity-dir", type=Path, default=None)
    parser.add_argument("--zcode-db", type=Path, default=None)
    parser.add_argument("--cliproxy-db", type=Path, default=None)
    return parser


def _collect_provider_args(args: argparse.Namespace) -> list[str]:
    forwarded: list[str] = []
    mapping = (
        ("db", "--db"),
        ("claude_projects", "--claude-projects"),
        ("opencode_db", "--opencode-db"),
        ("antigravity_dir", "--antigravity-dir"),
        ("zcode_db", "--zcode-db"),
        ("cliproxy_db", "--cliproxy-db"),
    )
    for attr, flag in mapping:
        value = getattr(args, attr, None)
        if value is not None:
            forwarded.extend([flag, str(Path(value).expanduser())])
    return forwarded


def main(argv: list[str] | None = None) -> None:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        use_tls, is_ipv6 = validate_bind_and_tls(
            host=args.host,
            tls_cert=args.tls_cert,
            tls_key=args.tls_key,
            behind_tls_proxy=args.behind_tls_proxy,
        )
        token = load_export_token(token_file=args.token_file, token_env=args.token_env)
        tls_context = build_tls_context(args.tls_cert, args.tls_key) if use_tls else None
    except ExportConfigError as exc:
        print(f"MeterMesh export server configuration error: {exc}", file=sys.stderr, flush=True)
        sys.exit(2)

    if args.refresh_interval is not None and args.refresh_interval < 15:
        print(
            "MeterMesh export server configuration error: --refresh-interval must be at least 15 seconds",
            file=sys.stderr,
            flush=True,
        )
        sys.exit(2)

    unibase_path = args.unibase_db.expanduser()
    cache_manager = ExportCacheManager(
        unibase_path,
        host_id=args.host_id,
        display_name=args.host_name,
        cooldown_seconds=args.export_cooldown,
        refresh_provider_args=_collect_provider_args(args),
    )

    if unibase_path.is_file():
        cache_manager.rebuild_from_unibase(force=True)
    elif args.refresh_interval is None:
        print(
            "[MeterMesh export] Waiting for local Unibase database "
            "(or pass --refresh-interval for headless self-refresh)",
            flush=True,
        )

    bind_host = canonical_bind_host(args.host)
    server = ExportHTTPServer(
        (bind_host, args.port),
        ExportRequestHandler,
        cache_manager=cache_manager,
        bearer_token=token,
        max_concurrent_downloads=args.max_concurrent_downloads,
        is_ipv6=is_ipv6,
        tls_context=tls_context,
    )

    stop_event = threading.Event()
    start_export_background_loops(
        cache_manager,
        stop_event=stop_event,
        check_interval=args.export_check_interval,
        refresh_interval=args.refresh_interval,
    )

    mode_note = "direct TLS" if use_tls else ("behind TLS proxy (loopback)" if args.behind_tls_proxy else "loopback")
    print(f"MeterMesh Export Server listening on port {args.port} ({mode_note})", flush=True)
    if args.refresh_interval is not None:
        print(f"Headless refresh interval: {args.refresh_interval:g}s", flush=True)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nMeterMesh export server stopped", flush=True)
    finally:
        stop_event.set()
        server.server_close()


if __name__ == "__main__":
    main()
