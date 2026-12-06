"""Viewer-side HTTP(S) peer pull client and background sync scheduler.

Strictly opt-in: does nothing unless a peers config file is explicitly provided
(--peers-file / METERMESH_PEERS_FILE) or <unibase_dir>/peers.json exists.

Security boundaries:
  - peers.json is strictly owner-only (0600, non-symlink O_NOFOLLOW) and
    read-only to the web UI so browser-side code cannot inject SSRF targets
    or read bearer tokens.
  - Non-loopback http:// is strictly forbidden: only https:// (with strict TLS
    verification) or literal loopback http://127.0.0.1 / http://[::1] (ssh -L).
  - Uses http.client directly (never follows 3xx redirects) with fixed
    /api/export endpoint paths, bounded connect/read/total deadlines, and
    streaming gzip decompression with a hard uncompressed byte ceiling.
  - Every downloaded snapshot passes host_snapshots.validate_snapshot_file(),
    strict host_id pinning (host_meta.host_id == peer.host_id), and
    host_snapshots.publish_staged_snapshot(), preserving the last known good
    cached version on any failure.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import dataclasses
import hashlib
import http.client
import ipaddress
import json
import os
import re
import secrets
import socket
import ssl
import stat
import threading
import time
import zlib
from pathlib import Path
from urllib.parse import urlsplit

from host_snapshots import (
    APP_VERSION,
    MAX_SNAPSHOT_BYTES,
    SNAPSHOT_SUFFIX,
    STREAM_CHUNK_BYTES,
    SnapshotValidationError,
    _INBOX_LOCK,
    _mkdir_private,
    is_host_ignored,
    list_ignored_hosts,
    publish_staged_snapshot,
    read_cached_remote_host,
    remotes_cache_dir,
    resolve_local_host_id,
    validate_host_id,
    validate_snapshot_file,
)
from unibase import safe_display_label, sanitize_error, utc_now

PEERS_CONFIG_VERSION = 1
MAX_PEERS_CONFIG_BYTES = 256 * 1024
MAX_CA_CERT_BYTES = 1024 * 1024
MAX_CONFIGURED_PEERS = 32
MIN_POLL_INTERVAL_SECONDS = 30.0
DEFAULT_POLL_INTERVAL_SECONDS = 300.0
MAX_POLL_INTERVAL_SECONDS = 86400.0
DEFAULT_MAX_PULL_WORKERS = 4
DEFAULT_CONNECT_READ_TIMEOUT = 15.0
DEFAULT_TOTAL_PULL_DEADLINE = 60.0
BACKOFF_BASE_SECONDS = 30.0
BACKOFF_MAX_SECONDS = 3600.0
MIN_BEARER_TOKEN_LEN = 32
ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
SCHEDULER_TICK_SECONDS = 5.0


class PeerConfigError(ValueError):
    """Raised when peers.json cannot be safely loaded or validated."""


@dataclasses.dataclass(frozen=True)
class PeerEndpointConfig:
    host_id: str
    display_name: str
    scheme: str  # "https" or "http" (loopback IP only with allow_insecure_loopback=True)
    connect_host: str
    port: int
    token_file: Path | None
    token_env: str | None
    ca_cert: Path | None
    poll_interval_seconds: float
    enabled: bool = True
    allow_insecure_loopback: bool = False

    def endpoint_identity(self) -> tuple[object, ...]:
        """Identity tuple for detecting endpoint/credential changes across hot reloads."""
        return (
            self.scheme,
            self.connect_host,
            self.port,
            self.token_file,
            self.token_env,
            self.ca_cert,
            self.allow_insecure_loopback,
        )


@dataclasses.dataclass
class PeerRuntimeState:
    host_id: str
    display_name: str
    enabled: bool = True
    syncing: bool = False
    last_attempt_at: str | None = None
    last_success_at: str | None = None
    last_error_code: str | None = None
    last_error_message: str | None = None
    consecutive_failures: int = 0
    next_due_monotonic: float = 0.0


def _safe_expand_path(raw: Path | str) -> tuple[Path, bool]:
    """Expand '~' safely without raising RuntimeError on unknown home-directory users."""
    p = Path(raw)
    try:
        return p.expanduser(), True
    except (RuntimeError, ValueError, OSError):
        return p, False


def default_peers_file(unibase_path: Path) -> Path:
    expanded, _ = _safe_expand_path(unibase_path)
    return expanded.parent / "peers.json"


def resolve_peers_file(
    unibase_path: Path,
    *,
    cli_value: Path | str | None = None,
    environ: dict[str, str] | None = None,
) -> tuple[Path, bool]:
    """Return (peers_file_path, explicitly_configured)."""
    env = os.environ if environ is None else environ
    raw = cli_value or env.get("METERMESH_PEERS_FILE")
    if raw:
        expanded, _ = _safe_expand_path(raw)
        return expanded, True
    return default_peers_file(unibase_path), False


ALLOWED_PLAINTEXT_LOOPBACKS = frozenset({
    ipaddress.IPv4Address("127.0.0.1"),
    ipaddress.IPv6Address("::1"),
})


def _validate_peer_url(
    raw_url: object,
    *,
    allow_insecure_loopback: bool = False,
) -> tuple[str, str, int]:
    """Validate a peer base URL against MeterMesh's strict TLS/loopback policy.

    Returns (scheme, hostname, port).
    """
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise PeerConfigError("Peer url must be a non-empty string")
    text = raw_url.strip()
    if len(text) > 512 or any(ch.isspace() for ch in text):
        raise PeerConfigError("Peer url format is invalid")
    try:
        parsed = urlsplit(text)
    except ValueError as exc:
        raise PeerConfigError("Peer url format is invalid") from exc
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"https", "http"}:
        raise PeerConfigError("Peer url must use https:// (or loopback http://127.0.0.1 / http://[::1])")
    if parsed.username is not None or parsed.password is not None:
        raise PeerConfigError("Peer url must not contain embedded credentials")
    if parsed.query or parsed.fragment:
        raise PeerConfigError("Peer url must not contain query parameters or fragments")
    if parsed.path not in {"", "/"}:
        raise PeerConfigError("Peer url must be a base origin without a path")
    hostname = parsed.hostname
    if not hostname:
        raise PeerConfigError("Peer url is missing a hostname")
    try:
        port = parsed.port
    except ValueError as exc:
        raise PeerConfigError("Peer url has an invalid port") from exc
    resolved_port = port if port is not None else (443 if scheme == "https" else 80)
    if resolved_port < 1 or resolved_port > 65535:
        raise PeerConfigError("Peer url port is out of range")

    if scheme == "http":
        # Strictly allow only canonical loopback IPs (127.0.0.1 / ::1) AND require explicit
        # opt-in via allow_insecure_loopback: true to avoid accidental plaintext traffic.
        try:
            addr = ipaddress.ip_address(hostname)
        except ValueError as exc:
            raise PeerConfigError(
                "Plaintext http:// peers are only permitted on 127.0.0.1 or [::1]"
            ) from exc
        if addr not in ALLOWED_PLAINTEXT_LOOPBACKS:
            raise PeerConfigError(
                "Plaintext http:// peers are forbidden except on 127.0.0.1 or [::1]; use https:// or ssh -L"
            )
        if not allow_insecure_loopback:
            raise PeerConfigError(
                "Plaintext http:// loopback peers require explicit allow_insecure_loopback: true"
            )
        hostname = str(addr)
    return scheme, hostname, resolved_port


def _read_owner_only_file(path: Path, *, max_bytes: int, label: str) -> bytes:
    """Atomically open and read a regular non-symlink owner-only (0600 or 0400) file."""
    expanded, ok = _safe_expand_path(path)
    if not ok:
        raise PeerConfigError(f"{label} path could not be expanded")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(expanded, flags)
    except OSError as exc:
        reason = exc.strerror or exc.__class__.__name__
        raise PeerConfigError(f"{label} could not be opened ({reason})") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PeerConfigError(f"{label} must be a regular non-symlink file")
        if os.name == "posix":
            if stat.S_IMODE(st.st_mode) not in {0o400, 0o600}:
                raise PeerConfigError(f"{label} must have exact owner-only permissions (0600 or 0400)")
            if st.st_uid != os.geteuid():
                raise PeerConfigError(f"{label} must be owned by the current user")
        if st.st_size > max_bytes:
            raise PeerConfigError(f"{label} exceeds maximum allowed size")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = handle.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise PeerConfigError(f"{label} exceeds maximum allowed size")
        return data
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)


def _resolve_peer_token(
    peer: PeerEndpointConfig,
    *,
    environ: dict[str, str] | None = None,
) -> str:
    env = os.environ if environ is None else environ
    if peer.token_file is not None:
        raw = _read_owner_only_file(peer.token_file, max_bytes=16 * 1024, label="Peer token file")
        try:
            token = raw.decode("utf-8").strip()
        except UnicodeDecodeError as exc:
            raise PeerConfigError("Peer token file must be UTF-8 text") from exc
    elif peer.token_env is not None:
        token = str(env.get(peer.token_env) or "").strip()
    else:
        raise PeerConfigError("Peer has no configured token source")

    if not token:
        raise PeerConfigError("Peer bearer token is empty or unset")
    if len(token) < MIN_BEARER_TOKEN_LEN:
        raise PeerConfigError(f"Peer bearer token must be at least {MIN_BEARER_TOKEN_LEN} characters")
    if any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in token):
        raise PeerConfigError("Peer bearer token must consist of printable ASCII characters without whitespace")
    return token


def load_peers_config(
    peers_file: Path,
    *,
    local_host_id: str | None = None,
) -> tuple[list[PeerEndpointConfig], list[dict[str, object]]]:
    """Load and strictly validate peers.json without exposing URLs or secrets in issues."""
    issues: list[dict[str, object]] = []
    try:
        raw_bytes = _read_owner_only_file(
            peers_file,
            max_bytes=MAX_PEERS_CONFIG_BYTES,
            label="Peer config file",
        )
    except PeerConfigError as exc:
        return [], [{
            "kind": "peers_config_error",
            "label": "HTTP peers config",
            "severity": "bad",
            "message": str(exc),
        }]

    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return [], [{
            "kind": "peers_config_error",
            "label": "HTTP peers config",
            "severity": "bad",
            "message": "Peer config file is not valid UTF-8 JSON",
        }]

    if not isinstance(parsed, dict) or parsed.get("version") != PEERS_CONFIG_VERSION:
        return [], [{
            "kind": "peers_config_error",
            "label": "HTTP peers config",
            "severity": "bad",
            "message": f"Peer config file must be a JSON object with version {PEERS_CONFIG_VERSION}",
        }]

    raw_peers = parsed.get("peers")
    if not isinstance(raw_peers, list):
        return [], [{
            "kind": "peers_config_error",
            "label": "HTTP peers config",
            "severity": "bad",
            "message": "Peer config 'peers' field must be a list",
        }]
    if len(raw_peers) > MAX_CONFIGURED_PEERS:
        issues.append({
            "kind": "peers_config_error",
            "label": "HTTP peers config",
            "severity": "warn",
            "message": f"Peer config exceeds maximum of {MAX_CONFIGURED_PEERS} peers; extra entries ignored",
        })
        raw_peers = raw_peers[:MAX_CONFIGURED_PEERS]

    peers: list[PeerEndpointConfig] = []
    seen_ids: set[str] = set()

    for idx, entry in enumerate(raw_peers):
        if not isinstance(entry, dict):
            issues.append({
                "kind": "peers_config_error",
                "label": f"Peer #{idx + 1}",
                "severity": "bad",
                "message": "Peer entry must be a JSON object",
            })
            continue

        try:
            host_id = validate_host_id(entry.get("host_id"))
        except SnapshotValidationError:
            issues.append({
                "kind": "peers_config_error",
                "label": f"Peer #{idx + 1}",
                "severity": "bad",
                "message": "Peer entry has an invalid host_id",
            })
            continue

        display_name = safe_display_label(entry.get("display_name"), host_id)

        if local_host_id and host_id == local_host_id:
            issues.append({
                "kind": "self_skipped",
                "host_id": host_id,
                "label": display_name,
                "severity": "info",
                "message": "Skipped HTTP peer matching local host_id to avoid double-counting",
            })
            continue

        if host_id in seen_ids:
            issues.append({
                "kind": "peers_config_error",
                "host_id": host_id,
                "label": display_name,
                "severity": "warn",
                "message": "Duplicate host_id in peers.json; extra entry ignored",
            })
            continue

        if "token" in entry:
            issues.append({
                "kind": "peers_config_error",
                "host_id": host_id,
                "label": display_name,
                "severity": "bad",
                "message": "Inline 'token' is disallowed in peers.json; use token_file (0600) or token_env",
            })
            continue

        raw_token_file = entry.get("token_file")
        raw_token_env = entry.get("token_env")
        if bool(raw_token_file) == bool(raw_token_env):
            issues.append({
                "kind": "peers_config_error",
                "host_id": host_id,
                "label": display_name,
                "severity": "bad",
                "message": "Peer must specify exactly one of token_file or token_env",
            })
            continue

        token_file: Path | None = None
        token_env: str | None = None
        if raw_token_file is not None:
            if not isinstance(raw_token_file, str) or not raw_token_file.strip():
                issues.append({
                    "kind": "peers_config_error",
                    "host_id": host_id,
                    "label": display_name,
                    "severity": "bad",
                    "message": "Peer token_file must be a non-empty path string",
                })
                continue
            try:
                token_file = Path(raw_token_file.strip()).expanduser()
            except (RuntimeError, ValueError, OSError):
                issues.append({
                    "kind": "peers_config_error",
                    "host_id": host_id,
                    "label": display_name,
                    "severity": "bad",
                    "message": "Peer token_file path could not be expanded",
                })
                continue
        else:
            if not isinstance(raw_token_env, str) or not ENV_VAR_NAME_RE.match(raw_token_env.strip()):
                issues.append({
                    "kind": "peers_config_error",
                    "host_id": host_id,
                    "label": display_name,
                    "severity": "bad",
                    "message": "Peer token_env must be a valid environment variable name",
                })
                continue
            token_env = raw_token_env.strip()

        raw_allow_loopback = entry.get("allow_insecure_loopback", False)
        if not isinstance(raw_allow_loopback, bool):
            issues.append({
                "kind": "peers_config_error",
                "host_id": host_id,
                "label": display_name,
                "severity": "bad",
                "message": "Peer allow_insecure_loopback must be a boolean",
            })
            continue

        raw_enabled = entry.get("enabled", True)
        if not isinstance(raw_enabled, bool):
            issues.append({
                "kind": "peers_config_error",
                "host_id": host_id,
                "label": display_name,
                "severity": "bad",
                "message": "Peer enabled must be a boolean",
            })
            continue

        try:
            scheme, connect_host, port = _validate_peer_url(
                entry.get("url"),
                allow_insecure_loopback=raw_allow_loopback,
            )
        except PeerConfigError as exc:
            issues.append({
                "kind": "peers_config_error",
                "host_id": host_id,
                "label": display_name,
                "severity": "bad",
                "message": str(exc),
            })
            continue

        ca_cert: Path | None = None
        raw_ca = entry.get("ca_cert")
        if raw_ca is not None and raw_ca != "":
            if scheme != "https":
                issues.append({
                    "kind": "peers_config_error",
                    "host_id": host_id,
                    "label": display_name,
                    "severity": "bad",
                    "message": "ca_cert is only valid for https:// peers",
                })
                continue
            if not isinstance(raw_ca, str) or not raw_ca.strip():
                issues.append({
                    "kind": "peers_config_error",
                    "host_id": host_id,
                    "label": display_name,
                    "severity": "bad",
                    "message": "Peer ca_cert must be a non-empty path string",
                })
                continue
            try:
                ca_cert = Path(raw_ca.strip()).expanduser()
            except (RuntimeError, ValueError, OSError):
                issues.append({
                    "kind": "peers_config_error",
                    "host_id": host_id,
                    "label": display_name,
                    "severity": "bad",
                    "message": "Peer ca_cert path could not be expanded",
                })
                continue

        raw_interval = entry.get("poll_interval_seconds", DEFAULT_POLL_INTERVAL_SECONDS)
        if isinstance(raw_interval, bool) or not isinstance(raw_interval, (int, float)):
            poll_interval = DEFAULT_POLL_INTERVAL_SECONDS
        else:
            poll_interval = min(MAX_POLL_INTERVAL_SECONDS, max(MIN_POLL_INTERVAL_SECONDS, float(raw_interval)))

        seen_ids.add(host_id)
        peers.append(
            PeerEndpointConfig(
                host_id=host_id,
                display_name=display_name,
                scheme=scheme,
                connect_host=connect_host,
                port=port,
                token_file=token_file,
                token_env=token_env,
                ca_cert=ca_cert,
                poll_interval_seconds=poll_interval,
                enabled=raw_enabled,
                allow_insecure_loopback=raw_allow_loopback,
            )
        )

    return peers, issues


def _build_client_ssl_context(ca_cert: Path | None) -> ssl.SSLContext:
    cadata: str | None = None
    if ca_cert is not None:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = -1
        try:
            fd = os.open(ca_cert, flags)
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise PeerConfigError("Peer ca_cert must be a regular non-symlink file")
            if st.st_size > MAX_CA_CERT_BYTES:
                raise PeerConfigError("Peer ca_cert exceeds maximum allowed size")
            with os.fdopen(fd, "rb") as handle:
                fd = -1
                raw = handle.read(MAX_CA_CERT_BYTES + 1)
            if len(raw) > MAX_CA_CERT_BYTES:
                raise PeerConfigError("Peer ca_cert exceeds maximum allowed size")
            try:
                cadata = raw.decode("ascii")
            except UnicodeDecodeError as exc:
                raise PeerConfigError("Peer ca_cert must be ASCII PEM text") from exc
            if not cadata.strip():
                raise PeerConfigError("Peer ca_cert must not be empty")
        except OSError as exc:
            raise PeerConfigError(f"Peer ca_cert could not be opened: {sanitize_error(exc)}") from exc
        finally:
            if fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(fd)

    context = ssl.create_default_context(cadata=cadata)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    return context


_DNS_EXECUTOR_LOCK = threading.Lock()
_DNS_EXECUTOR: concurrent.futures.ThreadPoolExecutor | None = None
_DNS_SEMAPHORE = threading.BoundedSemaphore(DEFAULT_MAX_PULL_WORKERS * 2)


def _resolve_host_bounded(host: str, port: int, timeout: float) -> list[tuple]:
    """Resolve host:port within timeout using a bounded resolver pool (zero threads for IP literals)."""
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        addr = None
    if addr is not None:
        if isinstance(addr, ipaddress.IPv6Address):
            return [(socket.AF_INET6, socket.SOCK_STREAM, 0, "", (str(addr), port, 0, 0))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (str(addr), port))]

    if not _DNS_SEMAPHORE.acquire(blocking=True, timeout=min(0.25, max(0.05, timeout))):
        raise TimeoutError("DNS resolver pool saturated")

    global _DNS_EXECUTOR
    with _DNS_EXECUTOR_LOCK:
        if _DNS_EXECUTOR is None:
            _DNS_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
                max_workers=DEFAULT_MAX_PULL_WORKERS,
                thread_name_prefix="metermesh-peer-dns",
            )
        executor = _DNS_EXECUTOR

    def _lookup() -> list[tuple]:
        try:
            return socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
        finally:
            _DNS_SEMAPHORE.release()

    try:
        fut = executor.submit(_lookup)
    except RuntimeError:
        _DNS_SEMAPHORE.release()
        raise TimeoutError("DNS resolver pool unavailable")

    try:
        addrs = fut.result(timeout=timeout)
    except concurrent.futures.TimeoutError as exc:
        raise TimeoutError("DNS resolution exceeded total pull deadline") from exc
    if not addrs:
        raise OSError("Could not resolve remote peer address")
    return addrs


@dataclasses.dataclass(frozen=True)
class PeerPullOutcome:
    status: str  # "updated", "not_modified", "skipped_ignored", "error"
    error_code: str | None = None
    error_message: str | None = None
    version: str | None = None


def pull_peer_snapshot(
    unibase_path: Path,
    peer: PeerEndpointConfig,
    *,
    local_host_id: str | None = None,
    max_bytes: int = MAX_SNAPSHOT_BYTES,
    connect_read_timeout: float = DEFAULT_CONNECT_READ_TIMEOUT,
    total_deadline: float = DEFAULT_TOTAL_PULL_DEADLINE,
    environ: dict[str, str] | None = None,
    pre_publish_check=None,
) -> PeerPullOutcome:
    """Download, validate, pin, and atomically publish a single remote peer snapshot.

    Never follows HTTP redirects, enforces strict uncompressed byte ceilings, and
    preserves the last valid cached snapshot on any failure.
    """
    resolved_local_id = local_host_id or resolve_local_host_id(unibase_path)
    if peer.host_id == resolved_local_id:
        return PeerPullOutcome(status="error", error_code="self_host", error_message="Peer matches local host_id")
    if is_host_ignored(unibase_path, peer.host_id):
        return PeerPullOutcome(status="skipped_ignored")

    try:
        token = _resolve_peer_token(peer, environ=environ)
    except PeerConfigError as exc:
        return PeerPullOutcome(status="error", error_code="token_invalid", error_message=str(exc))

    ssl_context: ssl.SSLContext | None = None
    if peer.scheme == "https":
        try:
            ssl_context = _build_client_ssl_context(peer.ca_cert)
        except (PeerConfigError, ssl.SSLError, OSError):
            return PeerPullOutcome(
                status="error",
                error_code="tls_config_error",
                error_message="Could not initialize TLS context for remote peer",
            )

    existing = read_cached_remote_host(unibase_path, peer.host_id)
    headers: dict[str, str] = {
        "Authorization": f"Bearer {token}",
        "Accept-Encoding": "gzip",
        "User-Agent": f"MeterMesh/{APP_VERSION}",
    }
    sent_etag: str | None = None
    if existing is not None and existing.sha256 and existing.transport == "http":
        sent_etag = existing.sha256
        headers["If-None-Match"] = f'W/"{sent_etag}"'

    effective_deadline = max(0.25, float(total_deadline))
    deadline_mono = time.monotonic() + effective_deadline
    conn: http.client.HTTPConnection | None = None
    active_sock: socket.socket | None = None
    staged_path: Path | None = None
    timed_out_event = threading.Event()
    abort_lock = threading.Lock()

    def _remaining_timeout() -> float:
        remaining = deadline_mono - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Total pull deadline exceeded")
        return min(max(0.05, float(connect_read_timeout)), remaining)

    def _apply_socket_timeout() -> None:
        rem = _remaining_timeout()
        with abort_lock:
            sock = active_sock or (conn.sock if conn is not None else None)
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.settimeout(rem)

    def _abort_on_deadline() -> None:
        timed_out_event.set()
        with abort_lock:
            sock = active_sock or (conn.sock if conn is not None else None)
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                sock.close()

    deadline_timer = threading.Timer(effective_deadline, _abort_on_deadline)
    deadline_timer.daemon = True
    deadline_timer.start()

    def _resolve_addresses(host: str, port: int) -> list[tuple]:
        return _resolve_host_bounded(host, port, _remaining_timeout())

    def _connect_deadline_socket(host: str, port: int) -> socket.socket:
        nonlocal active_sock
        last_err: BaseException | None = None
        for af, socktype, proto, _, sa in _resolve_addresses(host, port):
            if timed_out_event.is_set():
                raise TimeoutError("Total pull deadline exceeded")
            sock: socket.socket | None = None
            try:
                sock = socket.socket(af, socktype, proto)
                sock.settimeout(_remaining_timeout())
                with abort_lock:
                    if timed_out_event.is_set():
                        raise TimeoutError("Total pull deadline exceeded")
                    active_sock = sock
                sock.connect(sa)
                return sock
            except BaseException as exc:  # noqa: BLE001
                last_err = exc
                with abort_lock:
                    if active_sock is sock:
                        active_sock = None
                if sock is not None:
                    with contextlib.suppress(OSError):
                        sock.close()
                if timed_out_event.is_set() or time.monotonic() >= deadline_mono:
                    raise TimeoutError("Total pull deadline exceeded") from exc
        if last_err is not None:
            raise last_err
        raise OSError("Could not connect to remote peer")

    class _DeadlineHTTPConnection(http.client.HTTPConnection):
        def connect(self) -> None:
            self.sock = _connect_deadline_socket(self.host, self.port)

    class _DeadlineHTTPSConnection(http.client.HTTPSConnection):
        def connect(self) -> None:
            nonlocal active_sock
            raw_sock = _connect_deadline_socket(self.host, self.port)
            try:
                raw_sock.settimeout(_remaining_timeout())
                tls_sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)
                with abort_lock:
                    active_sock = tls_sock
                self.sock = tls_sock
            except BaseException:
                with abort_lock:
                    if active_sock is raw_sock:
                        active_sock = None
                with contextlib.suppress(OSError):
                    raw_sock.close()
                raise

    try:
        initial_timeout = _remaining_timeout()
        if peer.scheme == "https":
            next_conn: http.client.HTTPConnection = _DeadlineHTTPSConnection(
                peer.connect_host,
                peer.port,
                timeout=initial_timeout,
                context=ssl_context,
            )
        else:
            next_conn = _DeadlineHTTPConnection(
                peer.connect_host,
                peer.port,
                timeout=initial_timeout,
            )
        with abort_lock:
            conn = next_conn

        conn.connect()
        _apply_socket_timeout()
        conn.request("GET", "/api/export", headers=headers)
        _apply_socket_timeout()
        resp = conn.getresponse()
        status = int(resp.status)

        if status == 304:
            _apply_socket_timeout()
            resp.read(1024)
            if not sent_etag:
                return PeerPullOutcome(
                    status="error",
                    error_code="unexpected_not_modified",
                    error_message="Remote peer returned 304 Not Modified without a matching cached snapshot",
                )
            resp_etag_raw = (resp.getheader("ETag") or "").strip()
            resp_etag_val: str | None = None
            if resp_etag_raw:
                tag = resp_etag_raw
                if tag.startswith("W/"):
                    tag = tag[2:]
                if len(tag) >= 2 and tag[0] == '"' and tag[-1] == '"':
                    resp_etag_val = tag[1:-1]
            if resp_etag_val != sent_etag:
                return PeerPullOutcome(
                    status="error",
                    error_code="etag_mismatch",
                    error_message="Remote peer returned 304 Not Modified with a mismatched or missing ETag",
                )
            resp_sha = (resp.getheader("X-MeterMesh-SHA256") or "").strip()
            if not resp_sha or resp_sha != sent_etag:
                return PeerPullOutcome(
                    status="error",
                    error_code="etag_mismatch",
                    error_message="Remote peer returned 304 Not Modified with a missing or mismatched snapshot digest",
                )
            current_cached = read_cached_remote_host(unibase_path, peer.host_id)
            if (
                current_cached is None
                or current_cached.transport != "http"
                or current_cached.sha256 != sent_etag
            ):
                return PeerPullOutcome(
                    status="error",
                    error_code="unexpected_not_modified",
                    error_message="Cached HTTP snapshot is missing or changed during conditional check",
                )
            return PeerPullOutcome(status="not_modified", version=current_cached.version)

        if 300 <= status < 400:
            return PeerPullOutcome(
                status="error",
                error_code="redirect_rejected",
                error_message="Remote peer returned a redirect, which is not permitted",
            )

        if status in {401, 403}:
            return PeerPullOutcome(
                status="error",
                error_code="auth_failed",
                error_message="Authentication failed with remote peer",
            )

        if status == 429:
            return PeerPullOutcome(
                status="error",
                error_code="rate_limited",
                error_message="Remote peer rate-limited authentication attempts",
            )

        if status == 503:
            return PeerPullOutcome(
                status="error",
                error_code="exporter_unavailable",
                error_message="Remote peer snapshot is not ready yet",
            )

        if status != 200:
            return PeerPullOutcome(
                status="error",
                error_code="http_error",
                error_message=f"Remote peer returned HTTP {status}",
            )

        encoding = (resp.getheader("Content-Encoding") or "").strip().lower()
        if encoding not in {"", "identity", "gzip"}:
            return PeerPullOutcome(
                status="error",
                error_code="unsupported_encoding",
                error_message="Remote peer used an unsupported Content-Encoding",
            )
        is_gzip = encoding == "gzip"

        declared_len: int | None = None
        raw_cl = resp.getheader("Content-Length")
        if raw_cl is not None:
            try:
                declared_len = int(raw_cl)
            except ValueError:
                return PeerPullOutcome(
                    status="error",
                    error_code="invalid_response",
                    error_message="Remote peer returned an invalid Content-Length header",
                )
            if declared_len <= 0 or declared_len > max_bytes:
                return PeerPullOutcome(
                    status="error",
                    error_code="size_limit_exceeded",
                    error_message="Remote snapshot size exceeds allowed limit",
                )

        declared_sha = (resp.getheader("X-MeterMesh-SHA256") or "").strip().lower()
        if declared_sha and not SHA256_HEX_RE.match(declared_sha):
            return PeerPullOutcome(
                status="error",
                error_code="invalid_response",
                error_message="Remote peer returned an invalid checksum header",
            )

        cache_dir = remotes_cache_dir(unibase_path)
        staging_dir = cache_dir / ".staging"
        _mkdir_private(cache_dir)
        _mkdir_private(staging_dir)
        staged_path = staging_dir / f".http.{os.getpid()}.{secrets.token_hex(6)}{SNAPSHOT_SUFFIX}"

        hasher = hashlib.sha256()
        wire_bytes = 0
        uncompressed_bytes = 0
        decomp = zlib.decompressobj(16 + zlib.MAX_WBITS) if is_gzip else None

        dst_fd = os.open(staged_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(dst_fd, "wb") as writer:
            while True:
                _apply_socket_timeout()
                chunk = resp.read1(STREAM_CHUNK_BYTES)
                if not chunk:
                    if timed_out_event.is_set() or time.monotonic() >= deadline_mono:
                        return PeerPullOutcome(
                            status="error",
                            error_code="timeout",
                            error_message="Timed out while downloading snapshot from remote peer",
                        )
                    break
                wire_bytes += len(chunk)
                if wire_bytes > max_bytes:
                    return PeerPullOutcome(
                        status="error",
                        error_code="size_limit_exceeded",
                        error_message="Remote snapshot download exceeds allowed size limit",
                    )
                if decomp is not None:
                    remaining = max_bytes - uncompressed_bytes
                    try:
                        out = decomp.decompress(chunk, remaining + 1)
                    except zlib.error:
                        return PeerPullOutcome(
                            status="error",
                            error_code="corrupt_stream",
                            error_message="Remote peer gzip stream is corrupted",
                        )
                    uncompressed_bytes += len(out)
                    if uncompressed_bytes > max_bytes or decomp.unconsumed_tail:
                        return PeerPullOutcome(
                            status="error",
                            error_code="size_limit_exceeded",
                            error_message="Decompressed remote snapshot exceeds allowed size limit",
                        )
                    if out:
                        hasher.update(out)
                        writer.write(out)
                else:
                    uncompressed_bytes += len(chunk)
                    if uncompressed_bytes > max_bytes:
                        return PeerPullOutcome(
                            status="error",
                            error_code="size_limit_exceeded",
                            error_message="Remote snapshot exceeds allowed size limit",
                        )
                    hasher.update(chunk)
                    writer.write(chunk)

            if declared_len is not None and wire_bytes != declared_len:
                return PeerPullOutcome(
                    status="error",
                    error_code="incomplete_transfer",
                    error_message="Remote snapshot download ended before declared Content-Length",
                )

            if decomp is not None:
                try:
                    tail = decomp.flush()
                except zlib.error:
                    return PeerPullOutcome(
                        status="error",
                        error_code="corrupt_stream",
                        error_message="Remote peer gzip stream ended unexpectedly",
                    )
                if not decomp.eof or decomp.unused_data:
                    return PeerPullOutcome(
                        status="error",
                        error_code="corrupt_stream",
                        error_message="Remote peer gzip stream was truncated or contained trailing data",
                    )
                if tail:
                    uncompressed_bytes += len(tail)
                    if uncompressed_bytes > max_bytes:
                        return PeerPullOutcome(
                            status="error",
                            error_code="size_limit_exceeded",
                            error_message="Decompressed remote snapshot exceeds allowed size limit",
                        )
                    hasher.update(tail)
                    writer.write(tail)

            writer.flush()
            os.fsync(writer.fileno())

        if uncompressed_bytes == 0:
            return PeerPullOutcome(
                status="error",
                error_code="empty_snapshot",
                error_message="Remote peer returned an empty snapshot",
            )

        computed_sha = hasher.hexdigest()
        if declared_sha and computed_sha != declared_sha:
            return PeerPullOutcome(
                status="error",
                error_code="checksum_mismatch",
                error_message="Downloaded snapshot checksum did not match remote header",
            )

        try:
            validated = validate_snapshot_file(staged_path, max_bytes=max_bytes)
        except SnapshotValidationError as exc:
            return PeerPullOutcome(
                status="error",
                error_code="validation_failed",
                error_message=sanitize_error(exc) or "Remote snapshot failed validation",
            )

        # Strict host pinning: downloaded snapshot's host_meta.host_id MUST match peers.json host_id.
        if str(validated["host_id"]) != peer.host_id:
            return PeerPullOutcome(
                status="error",
                error_code="host_id_mismatch",
                error_message="Remote snapshot host_id does not match peer configuration",
            )

        try:
            published = publish_staged_snapshot(
                unibase_path,
                staged_path,
                validated,
                computed_sha,
                transport="http",
                local_host_id=resolved_local_id,
                pre_publish_check=pre_publish_check,
            )
            staged_path = None  # consumed or unlinked by publish_staged_snapshot
        except SnapshotValidationError as exc:
            return PeerPullOutcome(
                status="error",
                error_code="validation_failed",
                error_message=sanitize_error(exc) or "Could not publish remote snapshot",
            )
        if published is None:
            return PeerPullOutcome(status="skipped_ignored")
        return PeerPullOutcome(status="updated", version=published.version)

    except ssl.SSLCertVerificationError:
        return PeerPullOutcome(
            status="error",
            error_code="tls_verification_failed",
            error_message="TLS certificate verification failed for remote peer",
        )
    except ssl.SSLError:
        if timed_out_event.is_set() or time.monotonic() >= deadline_mono:
            return PeerPullOutcome(
                status="error",
                error_code="timeout",
                error_message="Connection to remote peer timed out",
            )
        return PeerPullOutcome(
            status="error",
            error_code="tls_error",
            error_message="TLS handshake failed with remote peer",
        )
    except (TimeoutError, socket.timeout):
        return PeerPullOutcome(
            status="error",
            error_code="timeout",
            error_message="Connection to remote peer timed out",
        )
    except (OSError, http.client.HTTPException):
        if timed_out_event.is_set() or time.monotonic() >= deadline_mono:
            return PeerPullOutcome(
                status="error",
                error_code="timeout",
                error_message="Connection to remote peer timed out",
            )
        return PeerPullOutcome(
            status="error",
            error_code="connection_failed",
            error_message="Could not reach remote peer",
        )
    except Exception:  # noqa: BLE001
        return PeerPullOutcome(
            status="error",
            error_code="pull_failed",
            error_message="Remote peer sync failed",
        )
    finally:
        deadline_timer.cancel()
        with abort_lock:
            active_conn = conn
            sock = active_sock
            conn = None
            active_sock = None
        if active_conn is not None:
            with contextlib.suppress(Exception):
                active_conn.close()
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.close()
        if staged_path is not None and staged_path.exists():
            with contextlib.suppress(OSError):
                staged_path.unlink()


class PeerSyncManager:
    """Coalesced background HTTP peer pull coordinator with bounded concurrency and backoff."""

    def __init__(
        self,
        unibase_path: Path,
        *,
        peers_file: Path | None = None,
        explicit_peers_file: bool = False,
        local_host_id: str | None = None,
        max_workers: int = DEFAULT_MAX_PULL_WORKERS,
        connect_read_timeout: float = DEFAULT_CONNECT_READ_TIMEOUT,
        total_deadline: float = DEFAULT_TOTAL_PULL_DEADLINE,
        on_snapshot_updated=None,
    ) -> None:
        self.unibase_path, _ = _safe_expand_path(unibase_path)
        if peers_file is not None:
            self.peers_file, self._peers_path_valid = _safe_expand_path(peers_file)
        else:
            self.peers_file = default_peers_file(self.unibase_path)
            self._peers_path_valid = True
        self.explicit_peers_file = bool(explicit_peers_file)
        self.local_host_id = local_host_id
        self.connect_read_timeout = connect_read_timeout
        self.total_deadline = total_deadline
        self.on_snapshot_updated = on_snapshot_updated

        self._reload_lock = threading.Lock()
        self._lock = threading.Lock()
        self._peers: dict[str, PeerEndpointConfig] = {}
        self._peer_revisions: dict[str, int] = {}
        self._next_peer_revision = 0
        self._states: dict[str, PeerRuntimeState] = {}
        self._config_issues: list[dict[str, object]] = []
        self._config_sig: tuple[bool, int, int, int, int, int, int, int] | None = None
        self._in_flight: dict[str, object] = {}
        self._pending_rerun: set[str] = set()
        self._initial_pull_done: set[str] = set()
        self._configured = False
        self._max_workers = max(1, int(max_workers))
        self._executor: concurrent.futures.ThreadPoolExecutor | None = None
        self._stop_event = threading.Event()
        self._scheduler_started = False
        self._scheduler_tick_seconds = SCHEDULER_TICK_SECONDS

    def reload_config(self, *, force: bool = False) -> bool:
        """Reload peers.json if modified/chmodded/chowned (or force=True). Returns True if active."""
        with self._reload_lock:
            if not self._peers_path_valid:
                with _INBOX_LOCK, self._lock:
                    self._peers.clear()
                    self._peer_revisions.clear()
                    self._states.clear()
                    self._initial_pull_done.clear()
                    self._configured = True
                    self._config_issues = [{
                        "kind": "peers_config_error",
                        "label": "HTTP peers config",
                        "severity": "bad",
                        "message": "Configured peers.json path could not be expanded",
                    }]
                    return True
            try:
                st = os.lstat(self.peers_file)
                exists = True
                sig = (
                    True,
                    st.st_mtime_ns,
                    st.st_ctime_ns,
                    st.st_size,
                    st.st_ino,
                    st.st_mode,
                    st.st_uid,
                    st.st_gid,
                )
            except OSError:
                exists = False
                sig = (False, 0, 0, 0, 0, 0, 0, 0)

            with self._lock:
                if not force and self._config_sig == sig:
                    return self._configured

            if not exists:
                with _INBOX_LOCK, self._lock:
                    self._config_sig = sig
                    self._peers.clear()
                    self._peer_revisions.clear()
                    self._states.clear()
                    self._initial_pull_done.clear()
                    if self.explicit_peers_file:
                        self._configured = True
                        self._config_issues = [{
                            "kind": "peers_config_error",
                            "label": "HTTP peers config",
                            "severity": "bad",
                            "message": "Configured peers.json file was not found",
                        }]
                    else:
                        self._configured = False
                        self._config_issues = []
                    return self._configured

            resolved_local_id = self.local_host_id or resolve_local_host_id(self.unibase_path)
            try:
                loaded_peers, issues = load_peers_config(self.peers_file, local_host_id=resolved_local_id)
            except Exception as exc:  # noqa: BLE001
                loaded_peers = []
                issues = [{
                    "kind": "peers_config_error",
                    "label": "HTTP peers config",
                    "severity": "bad",
                    "message": sanitize_error(exc) or "Could not parse peers.json",
                }]

            # Acquire _INBOX_LOCK -> self._lock so peer ownership updates are strictly serialized
            # with snapshot publication (which also acquires _INBOX_LOCK -> self._lock).
            with _INBOX_LOCK, self._lock:
                self._config_sig = sig
                self._configured = True
                self._config_issues = issues
                old_peers = self._peers
                new_peers = {peer.host_id: peer for peer in loaded_peers}
                self._peers = new_peers
                now_mono = time.monotonic()
                # Drop removed peers.
                for host_id in list(self._states):
                    if host_id not in new_peers:
                        self._states.pop(host_id, None)
                        self._peer_revisions.pop(host_id, None)
                        self._initial_pull_done.discard(host_id)
                        self._pending_rerun.discard(host_id)
                for host_id, peer in new_peers.items():
                    old_peer = old_peers.get(host_id)
                    existing_state = self._states.get(host_id)
                    endpoint_changed = (
                        old_peer is None
                        or old_peer.endpoint_identity() != peer.endpoint_identity()
                        or (not old_peer.enabled and peer.enabled)
                    )
                    if existing_state is None or endpoint_changed:
                        self._next_peer_revision += 1
                        self._peer_revisions[host_id] = self._next_peer_revision
                        self._initial_pull_done.discard(host_id)
                        in_flight_now = host_id in self._in_flight
                        self._states[host_id] = PeerRuntimeState(
                            host_id=host_id,
                            display_name=peer.display_name,
                            enabled=peer.enabled,
                            syncing=in_flight_now and peer.enabled,
                            next_due_monotonic=0.0,
                        )
                        if in_flight_now and peer.enabled:
                            self._pending_rerun.add(host_id)
                    else:
                        if old_peer != peer:
                            self._next_peer_revision += 1
                            self._peer_revisions[host_id] = self._next_peer_revision
                        existing_state.display_name = peer.display_name
                        existing_state.enabled = peer.enabled
                        if peer.poll_interval_seconds < old_peer.poll_interval_seconds:
                            existing_state.next_due_monotonic = min(
                                existing_state.next_due_monotonic,
                                now_mono + peer.poll_interval_seconds,
                            )
                return self._configured

    def is_peer_sync_pending(self, host_scope: str) -> bool:
        """Return True while the initial HTTP pull for host_scope has not finished yet.

        Sample BEFORE open_federated_connection() so a first pull completing mid-read
        can never return host='all' with peer_sync_pending=False for a bookmarked peer.
        Forgotten peers are excluded so they never keep polling stuck at 1s.
        """
        if host_scope in {"", "local"}:
            return False
        with self._lock:
            if not self._configured:
                return False
            if host_scope == "all":
                candidates = [
                    h_id
                    for h_id, peer in self._peers.items()
                    if peer.enabled and (h_id in self._in_flight or h_id not in self._initial_pull_done)
                ]
            else:
                peer = self._peers.get(host_scope)
                if peer is None or not peer.enabled:
                    return False
                if host_scope not in self._in_flight and host_scope in self._initial_pull_done:
                    return False
                candidates = [host_scope]
        if not candidates:
            return False
        ignored_ids = {str(item["host_id"]) for item in list_ignored_hosts(self.unibase_path)}
        return any(h_id not in ignored_ids for h_id in candidates)

    def configured_enabled_host_ids(self) -> frozenset[str]:
        """Return enabled, non-forgotten HTTP peer host_ids (for inbox coexistence checks)."""
        with self._lock:
            candidates = [p.host_id for p in self._peers.values() if p.enabled]
        return frozenset(h_id for h_id in candidates if not is_host_ignored(self.unibase_path, h_id))

    def is_peer_configured(self, host_id: str, *, enabled_only: bool = True) -> bool:
        with self._lock:
            peer = self._peers.get(host_id)
            if peer is None:
                return False
            return bool(peer.enabled) if enabled_only else True

    def _ensure_scheduler_thread(self, *, tick_seconds: float | None = None) -> bool:
        with self._lock:
            if self._scheduler_started or self._stop_event.is_set():
                return False
            self._scheduler_started = True
            if tick_seconds is not None:
                self._scheduler_tick_seconds = max(1.0, float(tick_seconds))
            tick = self._scheduler_tick_seconds

        def loop() -> None:
            while not self._stop_event.wait(tick):
                with contextlib.suppress(Exception):
                    self.poll_due_peers()

        threading.Thread(target=loop, name="metermesh-peer-scheduler", daemon=True).start()
        return True

    def trigger_refresh(
        self,
        *,
        host_ids: set[str] | frozenset[str] | None = None,
        reload: bool = True,
        start_scheduler_if_active: bool = False,
    ) -> list[str]:
        """Schedule immediate async pulls for enabled, non-forgotten peers.

        Returns the list of host_ids scheduled or coalesced for rerun.
        """
        if reload:
            self.reload_config(force=True)
        with self._lock:
            if not self._configured:
                return []
            target_peers = [
                peer for peer in self._peers.values()
                if peer.enabled and (host_ids is None or peer.host_id in host_ids)
            ]

        if start_scheduler_if_active:
            self._ensure_scheduler_thread()

        triggered: list[str] = []
        for peer in target_peers:
            if is_host_ignored(self.unibase_path, peer.host_id):
                continue
            self._enqueue_peer(peer.host_id)
            triggered.append(peer.host_id)
        return triggered

    def _enqueue_peer(self, host_id: str) -> None:
        worker_token = object()
        with self._lock:
            if host_id in self._in_flight:
                self._pending_rerun.add(host_id)
                return
            peer = self._peers.get(host_id)
            if peer is None or not peer.enabled:
                return
            self._in_flight[host_id] = worker_token
            state = self._states.get(host_id)
            if state is not None:
                state.syncing = True
            if self._executor is None:
                self._executor = concurrent.futures.ThreadPoolExecutor(
                    max_workers=self._max_workers,
                    thread_name_prefix="metermesh-peer-pull",
                )
            executor = self._executor
        try:
            executor.submit(self._run_peer_pull, host_id, worker_token)
        except RuntimeError:
            with self._lock:
                if self._in_flight.get(host_id) is worker_token:
                    self._in_flight.pop(host_id, None)
                    self._pending_rerun.discard(host_id)
                    state = self._states.get(host_id)
                    if state is not None:
                        state.syncing = False

    def _run_peer_pull(self, host_id: str, worker_token: object) -> None:
        try:
            while True:
                with self._lock:
                    peer = self._peers.get(host_id)
                    expected_rev = self._peer_revisions.get(host_id)
                    state = self._states.get(host_id)
                if peer is None or not peer.enabled or is_host_ignored(self.unibase_path, host_id):
                    with self._lock:
                        current_peer = self._peers.get(host_id)
                        current_rev = self._peer_revisions.get(host_id)
                        if current_rev == expected_rev:
                            self._initial_pull_done.add(host_id)
                        should_rerun = host_id in self._pending_rerun or (
                            current_rev != expected_rev
                            and current_peer is not None
                            and current_peer.enabled
                        )
                        if should_rerun:
                            self._pending_rerun.discard(host_id)
                            continue
                        if self._in_flight.get(host_id) is worker_token:
                            self._in_flight.pop(host_id, None)
                            if state is not None:
                                state.syncing = False
                    return

                attempt_ts = utc_now()
                with self._lock:
                    if state is not None and self._peer_revisions.get(host_id) == expected_rev:
                        state.syncing = True
                        state.last_attempt_at = attempt_ts

                expected_peer = peer

                def _still_authoritative() -> bool:
                    with self._lock:
                        current_peer = self._peers.get(host_id)
                        return (
                            current_peer is not None
                            and current_peer.enabled
                            and current_peer == expected_peer
                            and self._peer_revisions.get(host_id) == expected_rev
                        )

                try:
                    outcome = pull_peer_snapshot(
                        self.unibase_path,
                        peer,
                        local_host_id=self.local_host_id,
                        connect_read_timeout=self.connect_read_timeout,
                        total_deadline=self.total_deadline,
                        pre_publish_check=_still_authoritative,
                    )
                except Exception:  # noqa: BLE001
                    outcome = PeerPullOutcome(
                        status="error",
                        error_code="pull_failed",
                        error_message="Remote peer sync failed",
                    )

                now_mono = time.monotonic()
                updated = False
                with self._lock:
                    current_peer = self._peers.get(host_id)
                    current_rev = self._peer_revisions.get(host_id)
                    same_config = (
                        current_peer is not None
                        and current_peer.enabled
                        and current_peer == expected_peer
                        and current_rev == expected_rev
                    )
                    state = self._states.get(host_id)
                    if same_config:
                        self._initial_pull_done.add(host_id)
                        if state is not None:
                            if outcome.status in {"updated", "not_modified"}:
                                state.last_success_at = utc_now()
                                state.last_error_code = None
                                state.last_error_message = None
                                state.consecutive_failures = 0
                                state.next_due_monotonic = now_mono + peer.poll_interval_seconds
                                updated = outcome.status == "updated"
                            elif outcome.status == "skipped_ignored":
                                state.last_error_code = None
                                state.last_error_message = None
                                state.consecutive_failures = 0
                                state.next_due_monotonic = now_mono + peer.poll_interval_seconds
                            else:
                                state.consecutive_failures += 1
                                state.last_error_code = outcome.error_code or "pull_failed"
                                state.last_error_message = outcome.error_message or "Remote peer sync failed"
                                backoff = min(
                                    BACKOFF_MAX_SECONDS,
                                    BACKOFF_BASE_SECONDS * (2 ** (state.consecutive_failures - 1)),
                                )
                                state.next_due_monotonic = now_mono + max(backoff, min(peer.poll_interval_seconds, BACKOFF_MAX_SECONDS))
                    elif current_peer is not None and current_peer.enabled:
                        # Config changed while this pull was in flight; discard stale outcome and pull new endpoint.
                        self._pending_rerun.add(host_id)

                    should_rerun = host_id in self._pending_rerun
                    if should_rerun:
                        self._pending_rerun.discard(host_id)
                    elif self._in_flight.get(host_id) is worker_token:
                        self._in_flight.pop(host_id, None)
                        if state is not None:
                            state.syncing = False

                if updated and callable(self.on_snapshot_updated):
                    with contextlib.suppress(Exception):
                        self.on_snapshot_updated(host_id)

                if not should_rerun:
                    return
        finally:
            with self._lock:
                # Only clear ownership if this exact worker still holds the slot, so an exiting
                # worker after on_snapshot_updated can never wipe a newly enqueued replacement pull.
                if self._in_flight.get(host_id) is worker_token:
                    self._in_flight.pop(host_id, None)
                    self._pending_rerun.discard(host_id)
                    state = self._states.get(host_id)
                    if state is not None:
                        state.syncing = False

    def start_scheduler(self, *, tick_seconds: float = SCHEDULER_TICK_SECONDS) -> bool:
        try:
            active = self.reload_config(force=True)
        except Exception:  # noqa: BLE001
            return False
        if not active:
            return False
        if not self._ensure_scheduler_thread(tick_seconds=tick_seconds):
            return False
        # Kick off initial pulls for any configured enabled peers right away.
        self.trigger_refresh(reload=False)
        return True

    def poll_due_peers(self) -> list[str]:
        self.reload_config(force=False)
        now_mono = time.monotonic()
        due: list[str] = []
        with self._lock:
            if not self._configured:
                return []
            for host_id, peer in self._peers.items():
                if not peer.enabled:
                    continue
                if host_id in self._in_flight:
                    continue
                state = self._states.get(host_id)
                if state is not None and now_mono >= state.next_due_monotonic:
                    due.append(host_id)

        scheduled: list[str] = []
        for host_id in due:
            if is_host_ignored(self.unibase_path, host_id):
                continue
            self._enqueue_peer(host_id)
            scheduled.append(host_id)
        return scheduled

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            executor = self._executor
            self._executor = None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    def status_snapshot(self) -> dict[str, object]:
        """Return strictly sanitized in-memory peer sync status (zero I/O, no URLs or tokens)."""
        with self._lock:
            configured = self._configured
            peers_copy = dict(self._peers)
            states_copy = {k: dataclasses.replace(v) for k, v in self._states.items()}
            active_hosts = sorted(self._in_flight)
            config_issues = [dict(item) for item in self._config_issues]

        if not configured:
            return {
                "configured": False,
                "state": "idle",
                "active_hosts": [],
                "configured_count": 0,
                "enabled_count": 0,
                "peers": [],
                "issues": [],
            }

        ignored_ids = {str(item["host_id"]) for item in list_ignored_hosts(self.unibase_path)}
        peer_entries: list[dict[str, object]] = []
        issues: list[dict[str, object]] = list(config_issues)
        enabled_count = 0

        for host_id in sorted(peers_copy):
            peer = peers_copy[host_id]
            state = states_copy.get(host_id) or PeerRuntimeState(host_id=host_id, display_name=peer.display_name, enabled=peer.enabled)
            forgotten = host_id in ignored_ids
            if peer.enabled:
                enabled_count += 1
            if forgotten:
                peer_status = "forgotten"
            elif not peer.enabled:
                peer_status = "disabled"
            elif state.syncing:
                peer_status = "syncing"
            elif state.last_error_code:
                peer_status = "error"
            elif state.last_success_at:
                peer_status = "ready"
            else:
                peer_status = "pending"

            peer_entries.append({
                "host_id": host_id,
                "display_name": peer.display_name,
                "transport": "http",
                "enabled": peer.enabled,
                "forgotten": forgotten,
                "syncing": state.syncing,
                "status": peer_status,
                "last_attempt_at": state.last_attempt_at,
                "last_success_at": state.last_success_at,
                "last_error_code": state.last_error_code if not forgotten else None,
                "last_error_message": state.last_error_message if not forgotten else None,
                "consecutive_failures": state.consecutive_failures if not forgotten else 0,
            })

            if not forgotten and peer.enabled and state.last_error_code:
                issues.append({
                    "kind": "peer_pull_failed",
                    "host_id": host_id,
                    "label": peer.display_name,
                    "severity": "bad",
                    "error_code": state.last_error_code,
                    "message": state.last_error_message or "Remote peer sync failed",
                })

        return {
            "configured": True,
            "state": "running" if active_hosts else "idle",
            "active_hosts": active_hosts,
            "configured_count": len(peers_copy),
            "enabled_count": enabled_count,
            "peers": peer_entries,
            "issues": issues,
        }


_PEER_MANAGERS_LOCK = threading.Lock()
_PEER_MANAGERS: dict[tuple[str, str, bool], PeerSyncManager] = {}


def get_peer_sync_manager(
    unibase_path: Path,
    *,
    peers_file: Path | None = None,
    explicit_peers_file: bool = False,
    local_host_id: str | None = None,
    on_snapshot_updated=None,
) -> PeerSyncManager:
    resolved_unibase, _ = _safe_expand_path(unibase_path)
    resolved_peers = (
        _safe_expand_path(peers_file)[0]
        if peers_file is not None
        else default_peers_file(resolved_unibase)
    )
    key = (str(resolved_unibase), str(resolved_peers), bool(explicit_peers_file))
    with _PEER_MANAGERS_LOCK:
        mgr = _PEER_MANAGERS.get(key)
        if mgr is None:
            mgr = PeerSyncManager(
                resolved_unibase,
                peers_file=resolved_peers,
                explicit_peers_file=explicit_peers_file,
                local_host_id=local_host_id,
                on_snapshot_updated=on_snapshot_updated,
            )
            _PEER_MANAGERS[key] = mgr
        else:
            if local_host_id and not mgr.local_host_id:
                mgr.local_host_id = local_host_id
            if on_snapshot_updated is not None and mgr.on_snapshot_updated is None:
                mgr.on_snapshot_updated = on_snapshot_updated
        return mgr


def reset_peer_sync_managers() -> None:
    with _PEER_MANAGERS_LOCK:
        managers = list(_PEER_MANAGERS.values())
        _PEER_MANAGERS.clear()
    for mgr in managers:
        mgr.stop()
