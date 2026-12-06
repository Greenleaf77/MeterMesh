import dataclasses
import datetime as dt
import gzip
import http.client
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import dashboard_api
import export_server
import host_snapshots
import http_peer_sync
import unibase
import wrapped_usage


VALID_TOKEN = "metermesh-test-bearer-token-0123456789abcdef"


class HttpPeerSyncTests(unittest.TestCase):
    def setUp(self):
        host_snapshots.reset_inbox_cache()
        http_peer_sync.reset_peer_sync_managers()
        with dashboard_api.USAGE_RESPONSE_CACHE_LOCK:
            dashboard_api.USAGE_RESPONSE_CACHE.clear()
        with wrapped_usage.RESPONSE_CACHE_LOCK:
            wrapped_usage.RESPONSE_CACHE.clear()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.local_db_path = self.root / "local" / "unibase.sqlite3"
        self.remote_db_path = self.root / "remote" / "unibase.sqlite3"
        self.local_db = unibase.Unibase(self.local_db_path)
        self.remote_db = unibase.Unibase(self.remote_db_path)

    def tearDown(self):
        http_peer_sync.reset_peer_sync_managers()
        host_snapshots.reset_inbox_cache()

    def _add_event(
        self,
        db: unibase.Unibase,
        provider: str,
        event_key: str,
        stream_key: str,
        timestamp: str,
        model: str = "gpt-5.5",
        *,
        input_tokens: int = 100,
        output_tokens: int = 50,
    ) -> None:
        source_id = f"{provider}-live"
        db.register_source(unibase.DiscoveredSource(
            source_id, provider, "live", Path(f"/private/{provider}"), "live", f"Live {provider}",
            True, 1000, None, None, "ready",
        ))
        parsed = dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        db.add_event(source_id, None, {
            "provider": provider,
            "event_key": event_key,
            "stream_key": stream_key,
            "timestamp_utc": timestamp,
            "occurred_at": int(parsed.timestamp()),
            "model": model,
            "native_provider_id": provider,
            "semantics": "exact",
            "classification": "usage_update",
            "input_tokens": input_tokens,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "cache_write_1h_tokens": 0,
            "output_tokens": output_tokens,
            "reasoning_tokens": 0,
            "cost_usd": None,
            "cost_kind": "unavailable",
        }, 1)

    def _write_private_file(self, path: Path, content: str, mode: int = 0o600) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        os.chmod(path, mode)
        return path

    def _start_exporter(
        self,
        *,
        host_id: str = "vps-cliproxy",
        display_name: str = "VPS CLIProxy",
        token: str = VALID_TOKEN,
        tls_context=None,
    ) -> tuple[export_server.ExportHTTPServer, export_server.ExportCacheManager, int]:
        cache_mgr = export_server.ExportCacheManager(
            self.remote_db_path,
            host_id=host_id,
            display_name=display_name,
            cooldown_seconds=0.0,
        )
        self.assertTrue(cache_mgr.rebuild_from_unibase(force=True))
        server = export_server.ExportHTTPServer(
            ("127.0.0.1", 0),
            export_server.ExportRequestHandler,
            cache_manager=cache_mgr,
            bearer_token=token,
            tls_context=tls_context,
        )
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, cache_mgr, port

    def test_export_server_never_imports_dashboard_api(self):
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, export_server; assert 'dashboard_api' not in sys.modules",
            ],
            cwd=str(Path(__file__).resolve().parent.parent),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_export_server_bind_tls_and_token_validation(self):
        # Non-loopback plaintext, localhost, and wider 127.0.0.2 forbidden on exporter.
        for bad_host in ("0.0.0.0", "100.64.0.10", "localhost", "127.0.0.2"):
            with self.assertRaises(export_server.ExportConfigError):
                export_server.validate_bind_and_tls(
                    host=bad_host, tls_cert=None, tls_key=None, behind_tls_proxy=False
                )
            with self.assertRaises(export_server.ExportConfigError):
                export_server.validate_bind_and_tls(
                    host=bad_host, tls_cert=None, tls_key=None, behind_tls_proxy=True
                )

        # Loopback allowed with --behind-tls-proxy (IPv4 and IPv6).
        self.assertEqual(
            export_server.validate_bind_and_tls(
                host="127.0.0.1", tls_cert=None, tls_key=None, behind_tls_proxy=True
            ),
            (False, False),
        )
        self.assertEqual(
            export_server.validate_bind_and_tls(
                host="::1", tls_cert=None, tls_key=None, behind_tls_proxy=True
            ),
            (False, True),
        )

        # Direct TLS allows non-loopback, rejects half-specified cert/key or proxy combo.
        cert = self.root / "cert.pem"
        key = self.root / "key.pem"
        self.assertEqual(
            export_server.validate_bind_and_tls(
                host="100.64.0.10", tls_cert=cert, tls_key=key, behind_tls_proxy=False
            ),
            (True, False),
        )
        with self.assertRaises(export_server.ExportConfigError):
            export_server.validate_bind_and_tls(
                host="127.0.0.1", tls_cert=cert, tls_key=None, behind_tls_proxy=False
            )
        with self.assertRaises(export_server.ExportConfigError):
            export_server.validate_bind_and_tls(
                host="127.0.0.1", tls_cert=cert, tls_key=key, behind_tls_proxy=True
            )

        # Token security checks: missing, short, permissive 0644, executable 0700, non-ASCII, symlink.
        with self.assertRaises(export_server.ExportConfigError):
            export_server.load_export_token(environ={})
        with self.assertRaises(export_server.ExportConfigError):
            export_server.load_export_token(token_env="T", environ={"T": "too-short"})
        with self.assertRaises(export_server.ExportConfigError):
            export_server.load_export_token(token_env="T", environ={"T": "é" * 40})
        bad_mode_token = self._write_private_file(self.root / "open.token", VALID_TOKEN, mode=0o644)
        with self.assertRaises(export_server.ExportConfigError):
            export_server.load_export_token(token_file=bad_mode_token)
        exec_mode_token = self._write_private_file(self.root / "exec.token", VALID_TOKEN, mode=0o700)
        with self.assertRaises(export_server.ExportConfigError):
            export_server.load_export_token(token_file=exec_mode_token)
        good_token = self._write_private_file(self.root / "good.token", VALID_TOKEN + "\n", mode=0o600)
        link_token = self.root / "link.token"
        link_token.symlink_to(good_token)
        with self.assertRaises(export_server.ExportConfigError):
            export_server.load_export_token(token_file=link_token)
        self.assertEqual(export_server.load_export_token(token_file=good_token), VALID_TOKEN)
        self.assertEqual(
            export_server.load_export_token(token_env="MY_TOK", environ={"MY_TOK": VALID_TOKEN}),
            VALID_TOKEN,
        )

    def test_export_server_auth_methods_gzip_and_304(self):
        self._add_event(self.remote_db, "cliproxy", "ev-1", "sess-1", "2026-07-16T12:00:00Z")
        self.remote_db.rebuild_active_events()
        _, _, port = self._start_exporter()

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        self.addCleanup(conn.close)

        # Missing auth -> 401.
        conn.request("GET", "/api/export/meta")
        resp = conn.getresponse()
        resp.read()
        self.assertEqual(resp.status, 401)
        self.assertIn("Bearer", resp.getheader("WWW-Authenticate") or "")

        # Wrong auth -> 401.
        conn.request("GET", "/api/export", headers={"Authorization": "Bearer wrong-token"})
        resp = conn.getresponse()
        resp.read()
        self.assertEqual(resp.status, 401)

        # ALL unsupported HTTP methods -> 405 with Allow: GET, HEAD (never 501).
        for method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "TRACE", "PROPFIND"):
            conn.request(method, "/api/export", headers={"Authorization": f"Bearer {VALID_TOKEN}"})
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 405, f"method={method}")
            self.assertEqual(resp.getheader("Allow"), "GET, HEAD")
            conn.close()

        # GET with a request body is rejected with 400.
        conn.request(
            "GET",
            "/api/export/meta",
            body=b"unexpected-body",
            headers={"Authorization": f"Bearer {VALID_TOKEN}", "Content-Length": "15"},
        )
        resp = conn.getresponse()
        resp.read()
        self.assertEqual(resp.status, 400)
        conn.close()

        # Dashboard routes never exist -> 404.
        for route in ("/", "/api/usage", "/api/settings", "/api/hosts/forget"):
            conn.request("GET", route, headers={"Authorization": f"Bearer {VALID_TOKEN}"})
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 404)

        # Authenticated /api/export/meta -> 200 JSON.
        auth = {"Authorization": f"Bearer {VALID_TOKEN}"}
        conn.request("GET", "/api/export/meta", headers=auth)
        resp = conn.getresponse()
        meta = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(resp.status, 200)
        self.assertEqual(meta["snapshot_format"], 1)
        self.assertEqual(meta["host_id"], "vps-cliproxy")
        self.assertEqual(meta["event_count"], 1)
        etag = resp.getheader("ETag")
        self.assertEqual(etag, f'W/"{meta["sha256"]}"')
        self.assertEqual((resp.getheader("Connection") or "").lower(), "close")

        # Authenticated /api/export with gzip -> 200 compressed, SHA-256 matches uncompressed SQLite.
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", "/api/export", headers={**auth, "Accept-Encoding": "gzip"})
        resp = conn.getresponse()
        gz_body = resp.read()
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.getheader("Content-Encoding"), "gzip")
        self.assertEqual(resp.getheader("ETag"), etag)
        self.assertEqual(resp.getheader("X-MeterMesh-SHA256"), meta["sha256"])
        raw_sqlite = gzip.decompress(gz_body)
        self.assertEqual(len(raw_sqlite), meta["size_bytes"])

        # Conditional If-None-Match -> 304 Not Modified.
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", "/api/export", headers={**auth, "If-None-Match": etag})
        resp = conn.getresponse()
        body_304 = resp.read()
        self.assertEqual(resp.status, 304)
        self.assertEqual(body_304, b"")
        self.assertEqual(resp.getheader("ETag"), etag)

    def test_peers_config_strict_validation_and_sanitization(self):
        token_file = self._write_private_file(self.root / "peer.token", VALID_TOKEN, mode=0o600)

        # 0644 peers.json rejected.
        bad_perm = self._write_private_file(
            self.root / "bad_perm.json",
            json.dumps({"version": 1, "peers": []}),
            mode=0o644,
        )
        peers, issues = http_peer_sync.load_peers_config(bad_perm)
        self.assertEqual(peers, [])
        self.assertEqual(issues[0]["kind"], "peers_config_error")
        self.assertIn("0600", issues[0]["message"])

        # Symlink peers.json rejected.
        good_empty = self._write_private_file(
            self.root / "empty.json",
            json.dumps({"version": 1, "peers": []}),
            mode=0o600,
        )
        sym = self.root / "sym.json"
        sym.symlink_to(good_empty)
        peers, issues = http_peer_sync.load_peers_config(sym)
        self.assertEqual(peers, [])
        self.assertEqual(issues[0]["kind"], "peers_config_error")

        # URL policy, inline token rejection, duplicate host_id, self host skip.
        cfg_file = self._write_private_file(
            self.root / "peers.json",
            json.dumps({
                "version": 1,
                "peers": [
                    {
                        "host_id": "ok-https",
                        "display_name": "HTTPS Peer",
                        "url": "https://cliproxy.tailnet.ts.net:8766",
                        "token_file": str(token_file),
                    },
                    {
                        "host_id": "ok-loopback-v4",
                        "url": "http://127.0.0.1:18766",
                        "allow_insecure_loopback": True,
                        "token_file": str(token_file),
                    },
                    {
                        "host_id": "ok-loopback-v6",
                        "url": "http://[::1]:18766",
                        "allow_insecure_loopback": True,
                        "token_env": "METERMESH_PEER_TOK",
                    },
                    {
                        "host_id": "bad-loopback-no-optin",
                        "url": "http://127.0.0.1:18766",
                        "token_file": str(token_file),
                    },
                    {
                        "host_id": "bad-loopback-false",
                        "url": "http://127.0.0.1:18766",
                        "allow_insecure_loopback": False,
                        "token_file": str(token_file),
                    },
                    {
                        "host_id": "bad-enabled-str",
                        "url": "https://bool-check.example:8766",
                        "token_file": str(token_file),
                        "enabled": "false",
                    },
                    {
                        "host_id": "bad-loopback-str",
                        "url": "http://127.0.0.1:18766",
                        "allow_insecure_loopback": "true",
                        "token_file": str(token_file),
                    },
                    {
                        "host_id": "bad-http-lan",
                        "url": "http://100.64.0.10:8766",
                        "token_file": str(token_file),
                    },
                    {
                        "host_id": "bad-http-localhost",
                        "url": "http://localhost:18766",
                        "token_file": str(token_file),
                    },
                    {
                        "host_id": "bad-inline-token",
                        "url": "https://secret-host.example:8766",
                        "token": VALID_TOKEN,
                    },
                    {
                        "host_id": "bad-path-url",
                        "url": "https://example.com:8766/custom/path",
                        "token_file": str(token_file),
                    },
                    {
                        "host_id": "ok-https",
                        "url": "https://dup.example:8766",
                        "token_file": str(token_file),
                    },
                    {
                        "host_id": "my-local-host",
                        "url": "https://self.example:8766",
                        "token_file": str(token_file),
                    },
                ],
            }),
            mode=0o600,
        )
        peers, issues = http_peer_sync.load_peers_config(cfg_file, local_host_id="my-local-host")
        self.assertEqual([p.host_id for p in peers], ["ok-https", "ok-loopback-v4", "ok-loopback-v6"])
        issue_hosts = {item.get("host_id") for item in issues}
        self.assertTrue({
            "bad-http-lan",
            "bad-http-localhost",
            "bad-loopback-no-optin",
            "bad-loopback-false",
            "bad-enabled-str",
            "bad-loopback-str",
            "bad-inline-token",
            "bad-path-url",
            "my-local-host",
        }.issubset(issue_hosts))
        # Ensure secrets/URLs never appear in diagnostic messages.
        serialized = json.dumps(issues)
        self.assertNotIn(VALID_TOKEN, serialized)
        self.assertNotIn("secret-host.example", serialized)
        self.assertNotIn("100.64.0.10", serialized)

    def test_end_to_end_pull_304_updates_last_success_and_federated_read(self):
        self._add_event(self.local_db, "codex", "loc-1", "s-loc", "2026-07-16T10:00:00Z", input_tokens=200)
        self.local_db.rebuild_active_events()
        self._add_event(self.remote_db, "cliproxy", "rem-1", "s-rem", "2026-07-16T12:00:00Z", input_tokens=500)
        self.remote_db.rebuild_active_events()

        _, cache_mgr, port = self._start_exporter(host_id="vps-cliproxy", display_name="VPS CLIProxy")
        token_file = self._write_private_file(self.root / "vps.token", VALID_TOKEN, mode=0o600)
        peers_file = self._write_private_file(
            self.root / "peers.json",
            json.dumps({
                "version": 1,
                "peers": [{
                    "host_id": "vps-cliproxy",
                    "display_name": "VPS CLIProxy",
                    "url": f"http://127.0.0.1:{port}",
                    "allow_insecure_loopback": True,
                    "token_file": str(token_file),
                    "poll_interval_seconds": 300,
                    "enabled": True,
                }],
            }),
            mode=0o600,
        )

        mgr = http_peer_sync.PeerSyncManager(
            self.local_db_path,
            peers_file=peers_file,
            explicit_peers_file=True,
            local_host_id="laptop-main",
        )
        self.addCleanup(mgr.stop)
        mgr.reload_config(force=True)
        mgr.trigger_refresh(reload=False)

        # Wait for first pull to complete.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            snap = mgr.status_snapshot()
            if snap["state"] == "idle" and snap["peers"][0]["last_success_at"]:
                break
            time.sleep(0.05)

        snap1 = mgr.status_snapshot()
        self.assertEqual(snap1["state"], "idle")
        self.assertEqual(snap1["peers"][0]["status"], "ready")
        first_success = snap1["peers"][0]["last_success_at"]
        self.assertIsNotNone(first_success)
        # Never leaks URL or token into status payload.
        serialized = json.dumps(snap1)
        self.assertNotIn(VALID_TOKEN, serialized)
        self.assertNotIn(f"127.0.0.1:{port}", serialized)
        self.assertNotIn(str(token_file), serialized)

        # Cached snapshot is published with transport="http" and readable via federated query!
        cached = host_snapshots.read_cached_remote_host(self.local_db_path, "vps-cliproxy")
        self.assertIsNotNone(cached)
        self.assertEqual(cached.transport, "http")
        self.assertEqual(cached.event_count, 1)

        with host_snapshots.open_federated_connection(
            self.local_db_path, host="all", local_host_id="laptop-main"
        ) as ctx:
            total_input = ctx.conn.execute(
                ctx.cte_sql + "select sum(input_tokens) from unified_active_events",
                ctx.cte_params,
            ).fetchone()[0]
            self.assertEqual(total_input, 700)

        # Trigger second pull while unchanged -> 304 Not Modified must advance last_success_at!
        time.sleep(0.02)
        mgr.trigger_refresh(reload=False)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            snap2 = mgr.status_snapshot()
            if snap2["state"] == "idle" and snap2["peers"][0]["last_success_at"] != first_success:
                break
            time.sleep(0.05)

        snap2 = mgr.status_snapshot()
        self.assertEqual(snap2["peers"][0]["status"], "ready")
        self.assertEqual(snap2["peers"][0]["consecutive_failures"], 0)
        self.assertGreater(snap2["peers"][0]["last_success_at"], first_success)

        # Add another remote event, rebuild exporter cache, pull again -> updated snapshot!
        self._add_event(self.remote_db, "cliproxy", "rem-2", "s-rem", "2026-07-16T13:00:00Z", input_tokens=300)
        self.remote_db.rebuild_active_events()
        self.assertTrue(cache_mgr.rebuild_from_unibase(force=True))

        mgr.trigger_refresh(reload=False)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            cached2 = host_snapshots.read_cached_remote_host(self.local_db_path, "vps-cliproxy")
            if cached2 and cached2.event_count == 2:
                break
            time.sleep(0.05)
        cached2 = host_snapshots.read_cached_remote_host(self.local_db_path, "vps-cliproxy")
        self.assertEqual(cached2.event_count, 2)

    def test_pull_rejects_redirects_host_mismatch_gzip_bomb_and_preserves_last_good(self):
        # Seed a valid cached snapshot first.
        self._add_event(self.remote_db, "cliproxy", "good-1", "s-1", "2026-07-16T12:00:00Z")
        self.remote_db.rebuild_active_events()
        _, _, good_port = self._start_exporter(host_id="peer-a", display_name="Peer A")
        token_file = self._write_private_file(self.root / "tok.token", VALID_TOKEN, mode=0o600)

        good_peer = http_peer_sync.PeerEndpointConfig(
            host_id="peer-a",
            display_name="Peer A",
            scheme="http",
            connect_host="127.0.0.1",
            port=good_port,
            token_file=token_file,
            token_env=None,
            ca_cert=None,
            poll_interval_seconds=300.0,
        )
        ok = http_peer_sync.pull_peer_snapshot(self.local_db_path, good_peer, local_host_id="local-host")
        self.assertEqual(ok.status, "updated")
        good_record = host_snapshots.read_cached_remote_host(self.local_db_path, "peer-a")
        self.assertIsNotNone(good_record)

        # 1. Host ID mismatch (exporter serves "peer-other", viewer expects "peer-a").
        _, _, mismatch_port = self._start_exporter(host_id="peer-other", display_name="Other")
        mismatch_peer = http_peer_sync.PeerEndpointConfig(
            host_id="peer-a",
            display_name="Peer A",
            scheme="http",
            connect_host="127.0.0.1",
            port=mismatch_port,
            token_file=token_file,
            token_env=None,
            ca_cert=None,
            poll_interval_seconds=300.0,
        )
        res_mismatch = http_peer_sync.pull_peer_snapshot(self.local_db_path, mismatch_peer, local_host_id="local-host")
        self.assertEqual(res_mismatch.status, "error")
        self.assertEqual(res_mismatch.error_code, "host_id_mismatch")
        # Last known good cached version must stay active!
        self.assertEqual(
            host_snapshots.read_cached_remote_host(self.local_db_path, "peer-a").version,
            good_record.version,
        )

        # 2. Malicious server returning 302 redirect & gzip bomb.
        mode = {"behavior": "redirect"}

        class EvilHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                if mode["behavior"] == "redirect":
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:1/steal")
                    self.end_headers()
                    return
                if mode["behavior"] == "gzip_bomb":
                    # 2 MiB of zeroes compresses to ~2 KiB, exceeding a 64 KiB max_bytes cap.
                    compressed = gzip.compress(b"\x00" * (2 * 1024 * 1024))
                    self.send_response(200)
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Content-Length", str(len(compressed)))
                    self.end_headers()
                    self.wfile.write(compressed)
                    return
                if mode["behavior"] == "bad_sha":
                    payload = b"not-a-valid-sqlite"
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload)))
                    self.send_header("X-MeterMesh-SHA256", "0" * 64)
                    self.end_headers()
                    self.wfile.write(payload)
                    return

            def log_message(self, format, *args):
                pass

        evil_server = ThreadingHTTPServer(("127.0.0.1", 0), EvilHandler)
        evil_port = evil_server.server_address[1]
        threading.Thread(target=evil_server.serve_forever, daemon=True).start()
        self.addCleanup(evil_server.server_close)
        self.addCleanup(evil_server.shutdown)

        evil_peer = http_peer_sync.PeerEndpointConfig(
            host_id="peer-a",
            display_name="Peer A",
            scheme="http",
            connect_host="127.0.0.1",
            port=evil_port,
            token_file=token_file,
            token_env=None,
            ca_cert=None,
            poll_interval_seconds=300.0,
        )

        mode["behavior"] = "redirect"
        res_redir = http_peer_sync.pull_peer_snapshot(self.local_db_path, evil_peer, local_host_id="local-host")
        self.assertEqual(res_redir.status, "error")
        self.assertEqual(res_redir.error_code, "redirect_rejected")

        mode["behavior"] = "gzip_bomb"
        res_bomb = http_peer_sync.pull_peer_snapshot(
            self.local_db_path, evil_peer, local_host_id="local-host", max_bytes=64 * 1024
        )
        self.assertEqual(res_bomb.status, "error")
        self.assertEqual(res_bomb.error_code, "size_limit_exceeded")

        mode["behavior"] = "bad_sha"
        res_sha = http_peer_sync.pull_peer_snapshot(self.local_db_path, evil_peer, local_host_id="local-host")
        self.assertEqual(res_sha.status, "error")
        self.assertEqual(res_sha.error_code, "checksum_mismatch")

        # Verify staging dir is clean and last valid version is untouched!
        staging_dir = host_snapshots.remotes_cache_dir(self.local_db_path) / ".staging"
        if staging_dir.exists():
            self.assertEqual(list(staging_dir.iterdir()), [])
        self.assertEqual(
            host_snapshots.read_cached_remote_host(self.local_db_path, "peer-a").version,
            good_record.version,
        )

    def test_direct_tls_export_and_strict_verification(self):
        if shutil.which("openssl") is None:
            self.skipTest("openssl binary not available")
        cert_path = self.root / "server.crt"
        key_path = self.root / "server.key"
        proc = subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", str(key_path),
                "-out", str(cert_path),
                "-days", "1",
                "-subj", "/CN=127.0.0.1",
                "-addext", "subjectAltName=IP:127.0.0.1",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            self.skipTest(f"openssl cert generation failed: {proc.stderr}")

        self._add_event(self.remote_db, "claude", "tls-1", "s-tls", "2026-07-16T12:00:00Z")
        self.remote_db.rebuild_active_events()
        tls_ctx = export_server.build_tls_context(cert_path, key_path)
        _, _, port = self._start_exporter(host_id="tls-peer", display_name="TLS Peer", tls_context=tls_ctx)
        token_file = self._write_private_file(self.root / "tls.token", VALID_TOKEN, mode=0o600)

        # Without ca_cert, self-signed cert MUST fail TLS verification.
        untrusted_peer = http_peer_sync.PeerEndpointConfig(
            host_id="tls-peer",
            display_name="TLS Peer",
            scheme="https",
            connect_host="127.0.0.1",
            port=port,
            token_file=token_file,
            token_env=None,
            ca_cert=None,
            poll_interval_seconds=300.0,
        )
        res_fail = http_peer_sync.pull_peer_snapshot(self.local_db_path, untrusted_peer, local_host_id="local-host")
        self.assertEqual(res_fail.status, "error")
        self.assertEqual(res_fail.error_code, "tls_verification_failed")

        # With ca_cert, pull succeeds over TLS!
        trusted_peer = http_peer_sync.PeerEndpointConfig(
            host_id="tls-peer",
            display_name="TLS Peer",
            scheme="https",
            connect_host="127.0.0.1",
            port=port,
            token_file=token_file,
            token_env=None,
            ca_cert=cert_path,
            poll_interval_seconds=300.0,
        )
        res_ok = http_peer_sync.pull_peer_snapshot(self.local_db_path, trusted_peer, local_host_id="local-host")
        self.assertEqual(res_ok.status, "updated")

    def test_forget_vs_peers_json_unforget_and_inbox_coexistence(self):
        self._add_event(self.remote_db, "cliproxy", "e-1", "s-1", "2026-07-16T12:00:00Z", input_tokens=400)
        self.remote_db.rebuild_active_events()
        _, _, port = self._start_exporter(host_id="vps-box", display_name="VPS Box")

        token_file = self._write_private_file(self.root / "vps.token", VALID_TOKEN, mode=0o600)
        peers_file = self._write_private_file(
            self.root / "peers.json",
            json.dumps({
                "version": 1,
                "peers": [{
                    "host_id": "vps-box",
                    "display_name": "VPS Box",
                    "url": f"http://127.0.0.1:{port}",
                    "allow_insecure_loopback": True,
                    "token_file": str(token_file),
                    "enabled": True,
                }],
            }),
            mode=0o600,
        )

        # Also drop a snapshot for the SAME host_id into an inbox dir to test coexistence conflict!
        sync_dir = self.root / "sync-inbox"
        sync_dir.mkdir(parents=True, exist_ok=True)
        host_snapshots.export_host_snapshot(
            self.remote_db_path, sync_dir / "vps-box.mm.sqlite", host_id="vps-box", display_name="VPS Box"
        )

        mgr = http_peer_sync.get_peer_sync_manager(
            self.local_db_path,
            peers_file=peers_file,
            explicit_peers_file=True,
            local_host_id="laptop",
        )
        mgr.reload_config(force=True)
        inbox_issues = host_snapshots.sync_inbox_snapshots(
            self.local_db_path,
            sync_dirs=(sync_dir,),
            local_host_id="laptop",
            excluded_host_ids=mgr.configured_enabled_host_ids(),
        )
        self.assertTrue(any(item["kind"] == "transport_conflict" for item in inbox_issues))
        # Inbox must NOT have published the HTTP-managed host.
        self.assertIsNone(host_snapshots.read_cached_remote_host(self.local_db_path, "vps-box"))

        # Pull via HTTP succeeds.
        peer_cfg = mgr._peers["vps-box"]
        self.assertEqual(
            http_peer_sync.pull_peer_snapshot(self.local_db_path, peer_cfg, local_host_id="laptop").status,
            "updated",
        )
        self.assertIsNotNone(host_snapshots.read_cached_remote_host(self.local_db_path, "vps-box"))

        # Start a real DashboardHandler test server to test /api/hosts/forget, /api/hosts/unforget, and /api/unibase/status.
        target_db = self.local_db_path
        target_sync_dirs = (sync_dir,)
        target_peers_file = peers_file

        class TestHandler(dashboard_api.DashboardHandler):
            unibase_path = target_db
            sync_dirs = target_sync_dirs
            peers_file = target_peers_file
            explicit_peers_file = True
            host_id = "laptop"
            host_name = "Laptop"

            def log_message(self, format, *args):
                pass

        dash_server = ThreadingHTTPServer(("127.0.0.1", 0), TestHandler)
        dash_port = dash_server.server_address[1]
        threading.Thread(target=dash_server.serve_forever, daemon=True).start()
        self.addCleanup(dash_server.server_close)
        self.addCleanup(dash_server.shutdown)

        conn = http.client.HTTPConnection("127.0.0.1", dash_port, timeout=5)
        self.addCleanup(conn.close)

        # Forget the enabled HTTP peer -> returns configured_peer=True and warning!
        conn.request(
            "POST",
            "/api/hosts/forget",
            body=json.dumps({"host_id": "vps-box", "confirmation": "FORGET vps-box"}),
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        forget_body = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(resp.status, 200)
        self.assertTrue(forget_body["forgotten"])
        self.assertTrue(forget_body["configured_peer"])
        self.assertIn("peers.json", forget_body["warning"])

        # Subsequent pull skips forgotten peer (no resurrection!).
        self.assertEqual(
            http_peer_sync.pull_peer_snapshot(self.local_db_path, peer_cfg, local_host_id="laptop").status,
            "skipped_ignored",
        )
        self.assertIsNone(host_snapshots.read_cached_remote_host(self.local_db_path, "vps-box"))

        # /api/unibase/status shows peer as forgotten and lists it in forgotten_hosts.
        conn.request("GET", "/api/unibase/status")
        resp = conn.getresponse()
        status_body = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(resp.status, 200)
        self.assertTrue(status_body["peer_sync"]["configured"])
        self.assertEqual(status_body["peer_sync"]["peers"][0]["status"], "forgotten")
        self.assertEqual(status_body["forgotten_hosts"][0]["host_id"], "vps-box")
        self.assertTrue(status_body["forgotten_hosts"][0]["configured_peer"])

        # Explicit unforget via POST /api/hosts/unforget restores and triggers pull!
        conn.request(
            "POST",
            "/api/hosts/unforget",
            body=json.dumps({"host_id": "vps-box"}),
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        unforget_body = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(resp.status, 200)
        self.assertFalse(unforget_body["forgotten"])
        self.assertTrue(unforget_body["was_forgotten"])
        self.assertTrue(unforget_body["peer_sync_triggered"])

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if host_snapshots.read_cached_remote_host(self.local_db_path, "vps-box") is not None:
                break
            time.sleep(0.05)
        self.assertIsNotNone(host_snapshots.read_cached_remote_host(self.local_db_path, "vps-box"))

    def test_zero_default_footprint_without_peers_file(self):
        mgr = http_peer_sync.PeerSyncManager(self.local_db_path)
        self.addCleanup(mgr.stop)
        self.assertFalse(mgr.reload_config(force=True))
        snap = mgr.status_snapshot()
        self.assertFalse(snap["configured"])
        self.assertEqual(snap["state"], "idle")
        self.assertEqual(snap["peers"], [])
        self.assertEqual(snap["issues"], [])
        self.assertEqual(mgr.trigger_refresh(), [])

    def test_exporter_refresh_and_rebuild_subprocess_preserves_cache_on_failure(self):
        self._add_event(self.remote_db, "cliproxy", "e-1", "s-1", "2026-07-16T12:00:00Z")
        self.remote_db.rebuild_active_events()
        cache_mgr = export_server.ExportCacheManager(
            self.remote_db_path,
            host_id="vps-headless",
            display_name="VPS Headless",
            cooldown_seconds=0.0,
        )
        self.assertTrue(cache_mgr.rebuild_from_unibase(force=True))
        first_version = cache_mgr.current().version

        # Simulate subprocess failure (e.g. lock contention) -> last cached version must stay active.
        with patch.object(
            export_server.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="busy"),
        ):
            self.assertFalse(cache_mgr.refresh_and_rebuild(force=True))
        self.assertEqual(cache_mgr.current().version, first_version)
        self.assertIn("busy", cache_mgr.last_error() or "")

    def test_in_flight_peer_pull_visible_in_status_and_cli_unforget(self):
        # Verify /api/unibase/status surfaces active peer_sync state while a pull is blocked in-flight.
        self._add_event(self.remote_db, "cliproxy", "slow-1", "s-slow", "2026-07-16T12:00:00Z")
        self.remote_db.rebuild_active_events()
        slow_snap = self.root / "slow.mm.sqlite"
        host_snapshots.export_host_snapshot(self.remote_db_path, slow_snap, host_id="slow-vps", display_name="Slow VPS")
        slow_bytes = slow_snap.read_bytes()

        pull_started = threading.Event()
        release_pull = threading.Event()

        class SlowExportHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                pull_started.set()
                release_pull.wait(timeout=5.0)
                self.send_response(200)
                self.send_header("Content-Length", str(len(slow_bytes)))
                self.end_headers()
                self.wfile.write(slow_bytes)

            def log_message(self, format, *args):
                pass

        slow_server = ThreadingHTTPServer(("127.0.0.1", 0), SlowExportHandler)
        slow_port = slow_server.server_address[1]
        threading.Thread(target=slow_server.serve_forever, daemon=True).start()
        self.addCleanup(slow_server.server_close)
        self.addCleanup(slow_server.shutdown)

        token_file = self._write_private_file(self.root / "slow.token", VALID_TOKEN, mode=0o600)
        peers_file = self._write_private_file(
            self.root / "slow-peers.json",
            json.dumps({
                "version": 1,
                "peers": [{
                    "host_id": "slow-vps",
                    "display_name": "Slow VPS",
                    "url": f"http://127.0.0.1:{slow_port}",
                    "allow_insecure_loopback": True,
                    "token_file": str(token_file),
                    "enabled": True,
                }],
            }),
            mode=0o600,
        )

        target_db = self.local_db_path
        target_peers_file = peers_file

        class StatusHandler(dashboard_api.DashboardHandler):
            unibase_path = target_db
            peers_file = target_peers_file
            explicit_peers_file = True
            host_id = "laptop"
            host_name = "Laptop"

            def log_message(self, format, *args):
                pass

        dash_server = ThreadingHTTPServer(("127.0.0.1", 0), StatusHandler)
        dash_port = dash_server.server_address[1]
        threading.Thread(target=dash_server.serve_forever, daemon=True).start()
        self.addCleanup(dash_server.server_close)
        self.addCleanup(dash_server.shutdown)

        mgr = http_peer_sync.get_peer_sync_manager(
            self.local_db_path,
            peers_file=peers_file,
            explicit_peers_file=True,
            local_host_id="laptop",
        )
        mgr.trigger_refresh(reload=True)
        self.assertTrue(pull_started.wait(timeout=5.0))

        try:
            conn = http.client.HTTPConnection("127.0.0.1", dash_port, timeout=5)
            self.addCleanup(conn.close)
            conn.request("GET", "/api/unibase/status")
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(resp.status, 200)
            self.assertEqual(body["peer_sync"]["state"], "running")
            self.assertEqual(body["peer_sync"]["active_hosts"], ["slow-vps"])
            self.assertEqual(body["peer_sync"]["peers"][0]["status"], "syncing")
        finally:
            release_pull.set()

        # Wait for pull to finish and return to idle.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if mgr.status_snapshot()["state"] == "idle":
                break
            time.sleep(0.05)
        self.assertEqual(mgr.status_snapshot()["state"], "idle")

        # Verify CLI `dashboard_api.py unforget <host_id>` restores a forgotten host.
        host_snapshots.forget_remote_host(self.local_db_path, "slow-vps", "FORGET slow-vps")
        self.assertTrue(host_snapshots.is_host_ignored(self.local_db_path, "slow-vps"))
        dashboard_api.run_unforget_cli(["slow-vps", "--unibase-db", str(self.local_db_path)])
        self.assertFalse(host_snapshots.is_host_ignored(self.local_db_path, "slow-vps"))

    def test_unchanged_unibase_keeps_stable_etag_and_generation(self):
        self._add_event(self.remote_db, "cliproxy", "e-1", "s-1", "2026-07-16T12:00:00Z")
        self.remote_db.rebuild_active_events()
        cache_mgr = export_server.ExportCacheManager(
            self.remote_db_path,
            host_id="stable-vps",
            display_name="Stable VPS",
            cooldown_seconds=0.0,
        )
        self.assertTrue(cache_mgr.rebuild_from_unibase(force=True))
        snap1 = cache_mgr.current()
        self.assertIsNotNone(snap1)
        self.assertIsNotNone(snap1.unibase_generation)

        # Routine non-forced check on unchanged Unibase MUST NOT rebuild or change ETag/SHA-256.
        self.assertFalse(cache_mgr.rebuild_from_unibase(force=False))
        snap2 = cache_mgr.current()
        self.assertEqual(snap2.sha256, snap1.sha256)
        self.assertEqual(snap2.version, snap1.version)

    def test_stalled_tls_handshake_does_not_block_healthy_tls_client(self):
        if shutil.which("openssl") is None:
            self.skipTest("openssl binary not available")
        cert_path = self.root / "tls-nonblock.crt"
        key_path = self.root / "tls-nonblock.key"
        proc = subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", str(key_path), "-out", str(cert_path), "-days", "1",
                "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
            ],
            capture_output=True, text=True, check=False,
        )
        if proc.returncode != 0:
            self.skipTest("openssl cert generation failed")

        self._add_event(self.remote_db, "claude", "tls-nb-1", "s-1", "2026-07-16T12:00:00Z")
        self.remote_db.rebuild_active_events()
        tls_ctx = export_server.build_tls_context(cert_path, key_path)
        _, _, port = self._start_exporter(host_id="tls-nb", display_name="TLS NB", tls_context=tls_ctx)
        token_file = self._write_private_file(self.root / "tls-nb.token", VALID_TOKEN, mode=0o600)

        # Open a stalled TCP connection that never sends a TLS ClientHello.
        import socket
        stalled = socket.create_connection(("127.0.0.1", port), timeout=2.0)
        self.addCleanup(stalled.close)

        # A healthy TLS peer pull MUST still succeed promptly while stalled socket is open!
        peer = http_peer_sync.PeerEndpointConfig(
            host_id="tls-nb",
            display_name="TLS NB",
            scheme="https",
            connect_host="127.0.0.1",
            port=port,
            token_file=token_file,
            token_env=None,
            ca_cert=cert_path,
            poll_interval_seconds=300.0,
        )
        t0 = time.monotonic()
        res = http_peer_sync.pull_peer_snapshot(
            self.local_db_path, peer, local_host_id="local-host", connect_read_timeout=3.0, total_deadline=5.0
        )
        elapsed = time.monotonic() - t0
        self.assertEqual(res.status, "updated")
        self.assertLess(elapsed, 3.0)

    def test_pull_hardening_deadline_unsolicited_304_framing_chmod_url_and_cleanup(self):
        token_file = self._write_private_file(self.root / "hard.token", VALID_TOKEN, mode=0o600)

        # 1. Malformed bracketed URL and wider 127.0.0.2 do NOT crash load_peers_config.
        bad_urls_cfg = self._write_private_file(
            self.root / "bad-urls.json",
            json.dumps({
                "version": 1,
                "peers": [
                    {"host_id": "bad-bracket", "url": "https://[bad", "token_file": str(token_file)},
                    {"host_id": "bad-127-2", "url": "http://127.0.0.2:8766", "allow_insecure_loopback": True, "token_file": str(token_file)},
                    {"host_id": "good-peer", "url": "http://127.0.0.1:8766", "allow_insecure_loopback": True, "token_file": str(token_file)},
                ],
            }),
            mode=0o600,
        )
        peers, issues = http_peer_sync.load_peers_config(bad_urls_cfg)
        self.assertEqual([p.host_id for p in peers], ["good-peer"])
        self.assertTrue({"bad-bracket", "bad-127-2"}.issubset({i.get("host_id") for i in issues}))

        # 2. chmod 0600 -> 0644 (and 0700) detected on reload_config(force=False)!
        mgr_perm = http_peer_sync.PeerSyncManager(self.local_db_path, peers_file=bad_urls_cfg, explicit_peers_file=True)
        self.addCleanup(mgr_perm.stop)
        self.assertTrue(mgr_perm.reload_config(force=True))
        self.assertEqual(mgr_perm.status_snapshot()["configured_count"], 1)
        os.chmod(bad_urls_cfg, 0o644)
        mgr_perm.reload_config(force=False)
        self.assertEqual(mgr_perm.status_snapshot()["configured_count"], 0)
        self.assertEqual(mgr_perm.status_snapshot()["issues"][0]["kind"], "peers_config_error")
        os.chmod(bad_urls_cfg, 0o700)
        mgr_perm.reload_config(force=False)
        self.assertEqual(mgr_perm.status_snapshot()["configured_count"], 0)

        # 3. Server testing unsolicited 304, incomplete transfer, trailing gzip bytes, and slow trickle deadline.
        mode = {"kind": "unsolicited_304"}
        self._add_event(self.remote_db, "cliproxy", "g-1", "s-1", "2026-07-16T12:00:00Z")
        self.remote_db.rebuild_active_events()
        snap_file = self.root / "g.mm.sqlite"
        host_snapshots.export_host_snapshot(self.remote_db_path, snap_file, host_id="hard-peer", display_name="Hard")
        valid_gz = gzip.compress(snap_file.read_bytes())

        class TrickyHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                kind = mode["kind"]
                if kind == "unsolicited_304":
                    self.send_response(304)
                    self.end_headers()
                    return
                if kind == "incomplete":
                    self.send_response(200)
                    self.send_header("Content-Length", "5000")
                    self.end_headers()
                    self.wfile.write(b"short")
                    return
                if kind == "trailing_gzip":
                    payload = valid_gz + b"TRAILING-GARBAGE"
                    self.send_response(200)
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if kind == "slow_trickle":
                    self.send_response(200)
                    self.send_header("Content-Length", "100000")
                    self.end_headers()
                    for _ in range(50):
                        try:
                            self.wfile.write(b"x" * 10)
                            self.wfile.flush()
                            time.sleep(0.1)
                        except OSError:
                            break
                    return

            def log_message(self, format, *args):
                pass

        tricky_srv = ThreadingHTTPServer(("127.0.0.1", 0), TrickyHandler)
        tricky_port = tricky_srv.server_address[1]
        threading.Thread(target=tricky_srv.serve_forever, daemon=True).start()
        self.addCleanup(tricky_srv.server_close)
        self.addCleanup(tricky_srv.shutdown)

        peer = http_peer_sync.PeerEndpointConfig(
            host_id="hard-peer",
            display_name="Hard",
            scheme="http",
            connect_host="127.0.0.1",
            port=tricky_port,
            token_file=token_file,
            token_env=None,
            ca_cert=None,
            poll_interval_seconds=300.0,
        )

        # Unsolicited 304 without cached HTTP snapshot must fail.
        mode["kind"] = "unsolicited_304"
        res_304 = http_peer_sync.pull_peer_snapshot(self.local_db_path, peer, local_host_id="loc")
        self.assertEqual(res_304.status, "error")
        self.assertEqual(res_304.error_code, "unexpected_not_modified")

        # Incomplete Content-Length transfer must fail.
        mode["kind"] = "incomplete"
        res_inc = http_peer_sync.pull_peer_snapshot(self.local_db_path, peer, local_host_id="loc")
        self.assertEqual(res_inc.status, "error")
        self.assertEqual(res_inc.error_code, "incomplete_transfer")

        # Trailing bytes after gzip EOF must fail.
        mode["kind"] = "trailing_gzip"
        res_trail = http_peer_sync.pull_peer_snapshot(self.local_db_path, peer, local_host_id="loc")
        self.assertEqual(res_trail.status, "error")
        self.assertEqual(res_trail.error_code, "corrupt_stream")

        # Slow trickle MUST abort at total_deadline even when connect_read_timeout is longer!
        mode["kind"] = "slow_trickle"
        t0 = time.monotonic()
        res_slow = http_peer_sync.pull_peer_snapshot(
            self.local_db_path, peer, local_host_id="loc", connect_read_timeout=5.0, total_deadline=0.5
        )
        elapsed = time.monotonic() - t0
        self.assertEqual(res_slow.status, "error")
        self.assertEqual(res_slow.error_code, "timeout")
        self.assertLess(elapsed, 2.0)

        # 4. Unexpected exception in pull_peer_snapshot clears _in_flight and schedules backoff.
        crash_cfg = self._write_private_file(
            self.root / "crash-peers.json",
            json.dumps({
                "version": 1,
                "peers": [{
                    "host_id": "crash-peer",
                    "url": f"http://127.0.0.1:{tricky_port}",
                    "allow_insecure_loopback": True,
                    "token_file": str(token_file),
                    "enabled": True,
                }],
            }),
            mode=0o600,
        )
        mgr_crash = http_peer_sync.PeerSyncManager(self.local_db_path, peers_file=crash_cfg, explicit_peers_file=True)
        self.addCleanup(mgr_crash.stop)
        mgr_crash.reload_config(force=True)
        with patch.object(http_peer_sync, "pull_peer_snapshot", side_effect=RuntimeError("boom")):
            mgr_crash.trigger_refresh(reload=False)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if mgr_crash.status_snapshot()["state"] == "idle":
                    break
                time.sleep(0.05)
        snap_crash = mgr_crash.status_snapshot()
        self.assertEqual(snap_crash["state"], "idle")
        self.assertEqual(snap_crash["peers"][0]["status"], "error")
        self.assertEqual(snap_crash["peers"][0]["last_error_code"], "pull_failed")

        # 5. Non-canonical stored host_meta.host_id with whitespace is rejected by validate_snapshot_file.
        padded_snap = self.root / "padded.mm.sqlite"
        shutil.copy2(snap_file, padded_snap)
        with sqlite3.connect(padded_snap) as conn:
            conn.execute("update host_meta set host_id = ' hard-peer '")
            conn.commit()
        with self.assertRaises(host_snapshots.SnapshotValidationError):
            host_snapshots.validate_snapshot_file(padded_snap)

        # 6. Pre-publish check blocks stale download if peer is disabled/removed mid-pull.
        _, _, ok_port = self._start_exporter(host_id="race-peer", display_name="Race")
        race_peer = http_peer_sync.PeerEndpointConfig(
            host_id="race-peer",
            display_name="Race",
            scheme="http",
            connect_host="127.0.0.1",
            port=ok_port,
            token_file=token_file,
            token_env=None,
            ca_cert=None,
            poll_interval_seconds=300.0,
        )
        res_aborted = http_peer_sync.pull_peer_snapshot(
            self.local_db_path, race_peer, local_host_id="loc", pre_publish_check=lambda: False
        )
        self.assertEqual(res_aborted.status, "skipped_ignored")
        self.assertIsNone(host_snapshots.read_cached_remote_host(self.local_db_path, "race-peer"))

        # 7. Adding peers.json after startup and calling trigger_refresh(start_scheduler_if_active=True) starts scheduler.
        late_peers = self.root / "late-peers.json"
        mgr_late = http_peer_sync.PeerSyncManager(self.local_db_path, peers_file=late_peers, explicit_peers_file=False)
        self.addCleanup(mgr_late.stop)
        self.assertFalse(mgr_late.start_scheduler())
        self.assertFalse(mgr_late._scheduler_started)
        self._write_private_file(
            late_peers,
            json.dumps({
                "version": 1,
                "peers": [{
                    "host_id": "race-peer",
                    "url": f"http://127.0.0.1:{ok_port}",
                    "allow_insecure_loopback": True,
                    "token_file": str(token_file),
                    "enabled": True,
                }],
            }),
            mode=0o600,
        )
        mgr_late.trigger_refresh(reload=True, start_scheduler_if_active=True)
        self.assertTrue(mgr_late._scheduler_started)

        # 8. Disabled peer entry in peers.json must NOT overwrite an inbox snapshot's transport="inbox".
        inbox_dir = self.root / "disabled-peer-inbox"
        inbox_dir.mkdir(parents=True, exist_ok=True)
        host_snapshots.export_host_snapshot(self.remote_db_path, inbox_dir / "inbox-only.mm.sqlite", host_id="inbox-only", display_name="Inbox Only")
        host_snapshots.sync_inbox_snapshots(self.local_db_path, sync_dirs=(inbox_dir,), local_host_id="loc")
        disabled_cfg = self._write_private_file(
            self.root / "disabled-peers.json",
            json.dumps({
                "version": 1,
                "peers": [{
                    "host_id": "inbox-only",
                    "url": f"http://127.0.0.1:{ok_port}",
                    "allow_insecure_loopback": True,
                    "token_file": str(token_file),
                    "enabled": False,
                }],
            }),
            mode=0o600,
        )
        mgr_dis = http_peer_sync.get_peer_sync_manager(self.local_db_path, peers_file=disabled_cfg, explicit_peers_file=True, local_host_id="loc")
        mgr_dis.reload_config(force=True)
        cached_inbox = host_snapshots.read_cached_remote_host(self.local_db_path, "inbox-only")
        self.assertIsNotNone(cached_inbox)
        enriched, _, _, _ = dashboard_api._merge_remote_peer_health(
            self.local_db_path,
            host_scope="all",
            remote_hosts=[cached_inbox.to_public_dict()],
            remote_issues=[],
            sync_dirs=(inbox_dir,),
            peers_file=disabled_cfg,
            explicit_peers_file=True,
            local_host_id="loc",
        )
        self.assertEqual(enriched[0]["transport"], "inbox")

    def test_second_review_edge_cases(self):
        # 1. reset_empty database keeps stable ETag across unchanged rebuild checks.
        empty_db_path = self.root / "reset-empty" / "unibase.sqlite3"
        empty_db = unibase.Unibase(empty_db_path)
        with empty_db.connect() as conn:
            conn.execute("update app_settings set state = 'reset_empty' where id = 1")
            conn.commit()
        cm_empty = export_server.ExportCacheManager(empty_db_path, host_id="empty-vps", display_name="Empty", cooldown_seconds=0.0)
        self.assertTrue(cm_empty.rebuild_from_unibase(force=True))
        etag1 = cm_empty.current().sha256
        self.assertFalse(cm_empty.rebuild_from_unibase(force=False))
        self.assertEqual(cm_empty.current().sha256, etag1)

        # 2. Missing relative token file does NOT disclose filename in ExportConfigError.
        with self.assertRaises(export_server.ExportConfigError) as ctx_err:
            export_server.load_export_token(token_file=Path("secret-relative-name-xyz.token"))
        self.assertNotIn("secret-relative-name-xyz.token", str(ctx_err.exception))

        # 3. Repeated conflicting Content-Length headers on GET -> 400.
        self._add_event(self.remote_db, "cliproxy", "cl-1", "s-cl", "2026-07-16T12:00:00Z")
        self.remote_db.rebuild_active_events()
        _, _, exp_port = self._start_exporter(host_id="cl-vps", display_name="CL")
        import socket
        with socket.create_connection(("127.0.0.1", exp_port), timeout=3.0) as sock:
            raw_req = (
                f"GET /api/export/meta HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{exp_port}\r\n"
                f"Authorization: Bearer {VALID_TOKEN}\r\n"
                f"Content-Length: 0\r\n"
                f"Content-Length: 5\r\n"
                f"\r\n"
            ).encode("ascii")
            sock.sendall(raw_req)
            resp_head = sock.recv(4096).decode("iso-8859-1", errors="replace")
            self.assertIn("400", resp_head.splitlines()[0])

        # 4. Unknown home-dir user (~no_such_user_xyz) in peers.json does NOT crash load or start_scheduler.
        token_file = self._write_private_file(self.root / "edge.token", VALID_TOKEN, mode=0o600)
        tilde_cfg = self._write_private_file(
            self.root / "tilde-peers.json",
            json.dumps({
                "version": 1,
                "peers": [
                    {"host_id": "bad-tilde", "url": "https://example.com:8766", "token_file": "~no_such_user_metermesh_xyz/tok"},
                    {"host_id": "cl-vps", "url": f"http://127.0.0.1:{exp_port}", "allow_insecure_loopback": True, "token_file": str(token_file)},
                ],
            }),
            mode=0o600,
        )
        peers, issues = http_peer_sync.load_peers_config(tilde_cfg)
        self.assertEqual([p.host_id for p in peers], ["cl-vps"])
        self.assertTrue(any(i.get("host_id") == "bad-tilde" for i in issues))

        # 5. Forgotten enabled peer after restart must NOT keep is_peer_sync_pending("all") True.
        host_snapshots.forget_remote_host(self.local_db_path, "cl-vps", "FORGET cl-vps")
        mgr_f = http_peer_sync.PeerSyncManager(self.local_db_path, peers_file=tilde_cfg, explicit_peers_file=True)
        self.addCleanup(mgr_f.stop)
        mgr_f.reload_config(force=True)
        self.assertFalse(mgr_f.is_peer_sync_pending("all"))
        self.assertFalse(mgr_f.is_peer_sync_pending("cl-vps"))
        host_snapshots.unforget_remote_host(self.local_db_path, "cl-vps")

        # 6. Replacement worker enqueued during on_snapshot_updated is NOT wiped by exiting worker's finally.
        release_second = threading.Event()
        second_started = threading.Event()
        pull_calls = {"count": 0}
        real_pull = http_peer_sync.pull_peer_snapshot

        def guarded_pull(*args, **kwargs):
            pull_calls["count"] += 1
            if pull_calls["count"] == 2:
                second_started.set()
                release_second.wait(timeout=3.0)
            return real_pull(*args, **kwargs)

        def on_updated(h_id):
            if pull_calls["count"] == 1:
                mgr_w._enqueue_peer(h_id)
                second_started.wait(timeout=3.0)

        mgr_w = http_peer_sync.PeerSyncManager(
            self.local_db_path,
            peers_file=tilde_cfg,
            explicit_peers_file=True,
            on_snapshot_updated=on_updated,
        )
        self.addCleanup(mgr_w.stop)
        mgr_w.reload_config(force=True)
        with patch.object(http_peer_sync, "pull_peer_snapshot", side_effect=guarded_pull):
            mgr_w.trigger_refresh(reload=False)
            self.assertTrue(second_started.wait(timeout=3.0))
            time.sleep(0.05)  # Give worker #1 time to exit its finally block.
            # Worker #2 is still running, so cl-vps MUST remain in_flight and syncing!
            self.assertEqual(mgr_w.status_snapshot()["state"], "running")
            self.assertIn("cl-vps", mgr_w.status_snapshot()["active_hosts"])
            release_second.set()
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if mgr_w.status_snapshot()["state"] == "idle":
                    break
                time.sleep(0.05)
        self.assertEqual(mgr_w.status_snapshot()["state"], "idle")

        # 7. CLI `export --meta-out` MUST refuse to overwrite source Unibase or snapshot output!
        snap_out = self.root / "safe-out.mm.sqlite"
        with self.assertRaises(SystemExit) as ex1:
            dashboard_api.run_export_cli([
                str(snap_out),
                "--unibase-db", str(self.remote_db_path),
                "--meta-out", str(self.remote_db_path),
            ])
        self.assertEqual(ex1.exception.code, 1)
        with self.assertRaises(SystemExit) as ex2:
            dashboard_api.run_export_cli([
                str(snap_out),
                "--unibase-db", str(self.remote_db_path),
                "--meta-out", str(snap_out),
            ])
        self.assertEqual(ex2.exception.code, 1)
        self.assertFalse(snap_out.exists())

        # 8. Unknown home-directory user in top-level --peers-file / METERMESH_PEERS_FILE must NOT crash!
        bad_top_path, is_exp = http_peer_sync.resolve_peers_file(
            self.local_db_path, cli_value="~no_such_user_metermesh_top/peers.json"
        )
        self.assertTrue(is_exp)
        mgr_top = http_peer_sync.PeerSyncManager(self.local_db_path, peers_file=bad_top_path, explicit_peers_file=True)
        self.addCleanup(mgr_top.stop)
        self.assertTrue(mgr_top.reload_config(force=True))
        self.assertEqual(mgr_top.status_snapshot()["issues"][0]["kind"], "peers_config_error")

        # 9. Viewer missing relative token file must NOT disclose filename in peer health error!
        rel_tok_peer = http_peer_sync.PeerEndpointConfig(
            host_id="rel-tok-peer",
            display_name="Rel Tok",
            scheme="http",
            connect_host="127.0.0.1",
            port=exp_port,
            token_file=Path("viewer-secret-rel-name-xyz.token"),
            token_env=None,
            ca_cert=None,
            poll_interval_seconds=300.0,
        )
        rel_res = http_peer_sync.pull_peer_snapshot(self.local_db_path, rel_tok_peer, local_host_id="loc")
        self.assertEqual(rel_res.status, "error")
        self.assertNotIn("viewer-secret-rel-name-xyz.token", rel_res.error_message or "")

    def test_pr25_review_p1_p2_p3_regressions(self):
        import socket

        token_file = self._write_private_file(self.root / "rev.token", VALID_TOKEN, mode=0o600)

        # P1 #1: export --output and --meta-out MUST NOT overwrite configured provider DBs or their sidecars.
        provider_db = self.root / "cliproxy_app.db"
        provider_db.write_bytes(b"PROVIDER-DB-ORIGINAL")
        provider_wal = Path(str(provider_db) + "-wal")
        provider_wal.write_bytes(b"PROVIDER-WAL-ORIGINAL")
        safe_snap = self.root / "prov-safe.mm.sqlite"

        with self.assertRaises(SystemExit) as ex_meta:
            dashboard_api.run_export_cli([
                str(safe_snap),
                "--unibase-db", str(self.remote_db_path),
                "--cliproxy-db", str(provider_db),
                "--meta-out", str(provider_db),
            ])
        self.assertEqual(ex_meta.exception.code, 1)
        self.assertEqual(provider_db.read_bytes(), b"PROVIDER-DB-ORIGINAL")

        with self.assertRaises(SystemExit) as ex_out:
            dashboard_api.run_export_cli([
                str(provider_wal),
                "--unibase-db", str(self.remote_db_path),
                "--cliproxy-db", str(provider_db),
            ])
        self.assertEqual(ex_out.exception.code, 1)
        self.assertEqual(provider_wal.read_bytes(), b"PROVIDER-WAL-ORIGINAL")

        # P1 #2: Owner-only file checks validate st_uid == os.geteuid() and open with O_NONBLOCK (FIFO fails fast).
        if os.name == "posix":
            with patch.object(os, "geteuid", return_value=os.geteuid() + 1):
                with self.assertRaises(export_server.ExportConfigError) as e_uid_exp:
                    export_server.read_private_secret_file(token_file)
                self.assertIn("owned", str(e_uid_exp.exception))
                with self.assertRaises(http_peer_sync.PeerConfigError) as e_uid_cli:
                    http_peer_sync._read_owner_only_file(token_file, max_bytes=1024, label="Token")
                self.assertIn("owned", str(e_uid_cli.exception))

            fifo_path = self.root / "hang.fifo"
            os.mkfifo(fifo_path, 0o600)
            t0 = time.monotonic()
            with self.assertRaises(export_server.ExportConfigError):
                export_server.read_private_secret_file(fifo_path)
            with self.assertRaises(http_peer_sync.PeerConfigError):
                http_peer_sync._read_owner_only_file(fifo_path, max_bytes=1024, label="FIFO")
            with self.assertRaises(http_peer_sync.PeerConfigError):
                http_peer_sync._build_client_ssl_context(fifo_path)
            self.assertLess(time.monotonic() - t0, 1.0)

        # P1 #3 + P2 #9 + P3 #12: Exporter absolute header deadline, strict malformed/EOF headers,
        # Connection: close, and HEAD 431 emitting zero response body.
        self._add_event(self.remote_db, "cliproxy", "r-1", "s-r", "2026-07-16T12:00:00Z")
        self.remote_db.rebuild_active_events()
        cm = export_server.ExportCacheManager(
            self.remote_db_path, host_id="rev-vps", display_name="Rev VPS", cooldown_seconds=0.0
        )
        self.assertTrue(cm.rebuild_from_unibase(force=True))
        strict_srv = export_server.ExportHTTPServer(
            ("127.0.0.1", 0),
            export_server.ExportRequestHandler,
            cache_manager=cm,
            bearer_token=VALID_TOKEN,
            max_connections=2,
            header_timeout=0.25,
        )
        strict_port = strict_srv.server_address[1]
        threading.Thread(target=strict_srv.serve_forever, daemon=True).start()
        self.addCleanup(strict_srv.server_close)
        self.addCleanup(strict_srv.shutdown)

        # Slow-trickle headers MUST be dropped within header_timeout (slot released!).
        t0 = time.monotonic()
        with socket.create_connection(("127.0.0.1", strict_port), timeout=2.0) as slow_sock:
            slow_sock.sendall(b"GET /api/export/meta HTTP/1.1\r\n")
            try:
                for i in range(15):
                    slow_sock.sendall(f"X-Slow-{i}: a\r\n".encode("ascii"))
                    time.sleep(0.05)
            except OSError:
                pass
            # Server closes connection once header_timeout expires.
            slow_sock.settimeout(1.0)
            while True:
                try:
                    if not slow_sock.recv(1024):
                        break
                except OSError:
                    break
        self.assertLess(time.monotonic() - t0, 1.5)

        # EOF-terminated incomplete headers (no blank line) -> 400.
        with socket.create_connection(("127.0.0.1", strict_port), timeout=2.0) as s_eof:
            s_eof.sendall(f"GET /api/export/meta HTTP/1.1\r\nAuthorization: Bearer {VALID_TOKEN}\r\n".encode("ascii"))
            s_eof.shutdown(socket.SHUT_WR)
            resp_eof = s_eof.recv(4096).decode("iso-8859-1", errors="replace")
            self.assertIn("400", resp_eof.splitlines()[0])

        # Malformed header line without colon / obs-fold -> 400.
        for bad_hdr in (b"NoColonHeader\r\n", b" ObsFold: value\r\n", b"Bad Space: value\r\n"):
            with socket.create_connection(("127.0.0.1", strict_port), timeout=2.0) as s_bad:
                s_bad.sendall(b"GET /api/export/meta HTTP/1.1\r\n" + bad_hdr + b"\r\n")
                resp_bad = s_bad.recv(4096).decode("iso-8859-1", errors="replace")
                self.assertIn("400", resp_bad.splitlines()[0])

        # P3 #12: HEAD with >64 headers -> 431 with ZERO body bytes!
        with socket.create_connection(("127.0.0.1", strict_port), timeout=2.0) as s_head:
            too_many = b"".join(f"X-H-{i}: v\r\n".encode("ascii") for i in range(70))
            s_head.sendall(b"HEAD /api/export HTTP/1.1\r\n" + too_many + b"\r\n")
            chunks = []
            while True:
                chunk = s_head.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
            raw_head_resp = b"".join(chunks)
            head_part, _, body_part = raw_head_resp.partition(b"\r\n\r\n")
            self.assertIn(b"431", head_part.splitlines()[0])
            self.assertEqual(body_part, b"")

        # P2 #8: Two headless refresh_and_rebuild() runs on identical unchanged state preserve SHA-256 / ETag!
        empty_u_path = self.root / "headless-stable" / "unibase.sqlite3"
        unibase.Unibase(empty_u_path)
        cm_headless = export_server.ExportCacheManager(
            empty_u_path,
            host_id="headless-stable",
            display_name="Headless Stable",
            cooldown_seconds=0.0,
            refresh_provider_args=[
                "--db", str(self.root / "none-codex.db"),
                "--opencode-db", str(self.root / "none-oc.db"),
                "--claude-projects", str(self.root / "none-claude"),
                "--antigravity-dir", str(self.root / "none-ag"),
                "--zcode-db", str(self.root / "none-zc.db"),
                "--cliproxy-db", str(self.root / "none-cp.db"),
            ],
        )
        self.assertTrue(cm_headless.refresh_and_rebuild(force=True))
        sha_first = cm_headless.current().sha256
        time.sleep(1.05)  # Ensure exported_at wall-clock second advances.
        self.assertTrue(cm_headless.refresh_and_rebuild(force=True))
        self.assertEqual(cm_headless.current().sha256, sha_first)

        # P2 #7: 304 Not Modified with contradictory or missing ETag is rejected (etag_mismatch)!
        cached_peer = http_peer_sync.PeerEndpointConfig(
            host_id="rev-vps",
            display_name="Rev VPS",
            scheme="http",
            connect_host="127.0.0.1",
            port=strict_port,
            token_file=token_file,
            token_env=None,
            ca_cert=None,
            poll_interval_seconds=300.0,
            allow_insecure_loopback=True,
        )
        self.assertEqual(
            http_peer_sync.pull_peer_snapshot(self.local_db_path, cached_peer, local_host_id="loc").status,
            "updated",
        )
        etag_mode = {"etag": 'W/"' + ("0" * 64) + '"'}

        class Bad304Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(304)
                if etag_mode["etag"] is not None:
                    self.send_header("ETag", etag_mode["etag"])
                self.end_headers()

            def log_message(self, format, *args):
                pass

        bad304_srv = ThreadingHTTPServer(("127.0.0.1", 0), Bad304Handler)
        bad304_port = bad304_srv.server_address[1]
        threading.Thread(target=bad304_srv.serve_forever, daemon=True).start()
        self.addCleanup(bad304_srv.server_close)
        self.addCleanup(bad304_srv.shutdown)
        bad304_peer = dataclasses.replace(cached_peer, port=bad304_port)
        res_mismatch = http_peer_sync.pull_peer_snapshot(self.local_db_path, bad304_peer, local_host_id="loc")
        self.assertEqual(res_mismatch.status, "error")
        self.assertEqual(res_mismatch.error_code, "etag_mismatch")
        etag_mode["etag"] = None
        res_missing = http_peer_sync.pull_peer_snapshot(self.local_db_path, bad304_peer, local_host_id="loc")
        self.assertEqual(res_missing.status, "error")
        self.assertEqual(res_missing.error_code, "etag_mismatch")

        # P2 #4: Hot-reload mid-pull MUST NOT credit old endpoint's pull result to replacement endpoint!
        hot_cfg = self._write_private_file(
            self.root / "hot-reload-peers.json",
            json.dumps({
                "version": 1,
                "peers": [{
                    "host_id": "swap-vps",
                    "display_name": "Swap VPS",
                    "url": "http://127.0.0.1:1000",
                    "allow_insecure_loopback": True,
                    "token_file": str(token_file),
                    "poll_interval_seconds": 86400,
                    "enabled": True,
                }],
            }),
            mode=0o600,
        )
        first_started = threading.Event()
        release_first = threading.Event()
        second_called = threading.Event()
        seen_ports: list[int] = []

        def fake_pull(u_path, p_cfg, **kwargs):
            seen_ports.append(p_cfg.port)
            if p_cfg.port == 1000:
                first_started.set()
                release_first.wait(timeout=3.0)
                return http_peer_sync.PeerPullOutcome(status="not_modified")
            second_called.set()
            return http_peer_sync.PeerPullOutcome(status="error", error_code="connection_failed", error_message="New port unreachable")

        mgr_hot = http_peer_sync.PeerSyncManager(self.local_db_path, peers_file=hot_cfg, explicit_peers_file=True)
        self.addCleanup(mgr_hot.stop)
        mgr_hot.reload_config(force=True)
        with patch.object(http_peer_sync, "pull_peer_snapshot", side_effect=fake_pull):
            mgr_hot.trigger_refresh(reload=False)
            self.assertTrue(first_started.wait(timeout=3.0))
            # Hot-reload peers.json to port 2000 while port 1000 pull is in flight!
            self._write_private_file(
                hot_cfg,
                json.dumps({
                    "version": 1,
                    "peers": [{
                        "host_id": "swap-vps",
                        "display_name": "Swap VPS",
                        "url": "http://127.0.0.1:2000",
                        "allow_insecure_loopback": True,
                        "token_file": str(token_file),
                        "poll_interval_seconds": 86400,
                        "enabled": True,
                    }],
                }),
                mode=0o600,
            )
            mgr_hot.reload_config(force=True)
            release_first.set()
            self.assertTrue(second_called.wait(timeout=3.0))
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if mgr_hot.status_snapshot()["state"] == "idle":
                    break
                time.sleep(0.05)
        self.assertEqual(seen_ports, [1000, 2000])
        snap_hot = mgr_hot.status_snapshot()
        # Port 2000 MUST NOT have been credited with port 1000's success!
        self.assertIsNone(snap_hot["peers"][0]["last_success_at"])
        self.assertEqual(snap_hot["peers"][0]["status"], "error")

        # P3 #10: Inbox takeover with byte-identical snapshot updates cached transport from "http" to "inbox".
        cached_before = host_snapshots.read_cached_remote_host(self.local_db_path, "rev-vps")
        self.assertIsNotNone(cached_before)
        self.assertEqual(cached_before.transport, "http")
        takeover_dir = self.root / "takeover-inbox"
        takeover_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(cached_before.snapshot_path, takeover_dir / "rev-vps.mm.sqlite")
        host_snapshots.sync_inbox_snapshots(self.local_db_path, sync_dirs=(takeover_dir,), local_host_id="loc")
        cached_after = host_snapshots.read_cached_remote_host(self.local_db_path, "rev-vps")
        self.assertIsNotNone(cached_after)
        self.assertEqual(cached_after.transport, "inbox")

        # P3 #11: POST /api/hosts/unforget rejects non-string host_id (e.g. integer 42) with 400!
        target_db = self.local_db_path

        class UnforgetTypeHandler(dashboard_api.DashboardHandler):
            unibase_path = target_db
            host_id = "loc"
            host_name = "Local"

            def log_message(self, format, *args):
                pass

        u_srv = ThreadingHTTPServer(("127.0.0.1", 0), UnforgetTypeHandler)
        u_port = u_srv.server_address[1]
        threading.Thread(target=u_srv.serve_forever, daemon=True).start()
        self.addCleanup(u_srv.server_close)
        self.addCleanup(u_srv.shutdown)
        u_conn = http.client.HTTPConnection("127.0.0.1", u_port, timeout=3)
        self.addCleanup(u_conn.close)
        u_conn.request(
            "POST",
            "/api/hosts/unforget",
            body=json.dumps({"host_id": 42}),
            headers={"Content-Type": "application/json"},
        )
        u_resp = u_conn.getresponse()
        u_resp.read()
        self.assertEqual(u_resp.status, 400)

    def test_pr25_re_review_edge_cases(self):
        import socket

        token_file = self._write_private_file(self.root / "rerev.token", VALID_TOKEN, mode=0o600)

        # 1. Empty / whitespace-only ca_cert MUST fail instead of falling back to system CA store.
        empty_ca = self._write_private_file(self.root / "empty-ca.pem", "", mode=0o600)
        ws_ca = self._write_private_file(self.root / "ws-ca.pem", "   \n\t\n", mode=0o600)
        with self.assertRaises(http_peer_sync.PeerConfigError):
            http_peer_sync._build_client_ssl_context(empty_ca)
        with self.assertRaises(http_peer_sync.PeerConfigError):
            http_peer_sync._build_client_ssl_context(ws_ca)

        # 2. Case-folded preflight (works natively on macOS APFS without mocking normcase) + post-refresh re-guard.
        ci_dir = self.root / "ci-test"
        ci_dir.mkdir(parents=True, exist_ok=True)
        ci_unibase = ci_dir / "unibase.db"
        ci_meta_upper = ci_dir / "Unibase.db"
        ci_snap = ci_dir / "out.mm.sqlite"
        with self.assertRaises(SystemExit) as ex_ci:
            dashboard_api.run_export_cli([
                str(ci_snap),
                "--unibase-db", str(ci_unibase),
                "--meta-out", str(ci_meta_upper),
            ])
        self.assertEqual(ex_ci.exception.code, 1)
        # Absent provider DB with differing case must also be blocked in preflight.
        with self.assertRaises(SystemExit) as ex_prov_ci:
            dashboard_api.run_export_cli([
                str(ci_snap),
                "--unibase-db", str(ci_unibase),
                "--db", str(ci_dir / "codex.db"),
                "--meta-out", str(ci_dir / "Codex.db"),
            ])
        self.assertEqual(ex_prov_ci.exception.code, 1)
        # Also verify post-refresh re-guard catches a samefile collision created during --refresh.
        real_samefile = os.path.samefile

        def sim_apfs_samefile(a, b):
            if {Path(a).name, Path(b).name} == {"unibase.db", "alias.db"}:
                return True
            return real_samefile(a, b)

        ci_unibase_2 = ci_dir / "case2" / "unibase.db"
        ci_meta_2 = ci_dir / "case2" / "alias.db"
        ci_snap_2 = ci_dir / "case2" / "out.mm.sqlite"
        with patch.object(os.path, "samefile", side_effect=sim_apfs_samefile), patch.object(
            Path, "exists", autospec=True, side_effect=lambda p: (
                ci_unibase_2.is_file() if p == ci_meta_2 else os.path.exists(p)
            )
        ):
            with self.assertRaises(SystemExit) as ex_post:
                dashboard_api.run_export_cli([
                    str(ci_snap_2),
                    "--refresh",
                    "--unibase-db", str(ci_unibase_2),
                    "--meta-out", str(ci_meta_2),
                    "--db", str(self.root / "no-codex.db"),
                    "--opencode-db", str(self.root / "no-oc.db"),
                    "--claude-projects", str(self.root / "no-claude"),
                    "--antigravity-dir", str(self.root / "no-ag"),
                    "--zcode-db", str(self.root / "no-zc.db"),
                    "--cliproxy-db", str(self.root / "no-cp.db"),
                ])
            self.assertEqual(ex_post.exception.code, 1)
        # Unibase DB created during --refresh MUST remain intact SQLite (not overwritten with JSON)!
        self.assertTrue(ci_unibase_2.read_bytes().startswith(b"SQLite format 3\x00"))

        # 3. Worker early-exit path consumes _pending_rerun / latest peer revision without dropping pull.
        early_cfg = self._write_private_file(
            self.root / "early-exit-peers.json",
            json.dumps({
                "version": 1,
                "peers": [{
                    "host_id": "early-vps",
                    "display_name": "Early VPS",
                    "url": "http://127.0.0.1:1111",
                    "allow_insecure_loopback": True,
                    "token_file": str(token_file),
                    "enabled": True,
                }],
            }),
            mode=0o600,
        )
        mgr_early = http_peer_sync.PeerSyncManager(self.local_db_path, peers_file=early_cfg, explicit_peers_file=True)
        self.addCleanup(mgr_early.stop)
        mgr_early.reload_config(force=True)
        pulled_ports: list[int] = []
        ignore_calls = {"n": 0}

        def race_is_ignored(u_path, h_id):
            ignore_calls["n"] += 1
            if ignore_calls["n"] == 1:
                # While worker is checking eligibility on rev 1, hot-reload replaces endpoint to port 2222!
                self._write_private_file(
                    early_cfg,
                    json.dumps({
                        "version": 1,
                        "peers": [{
                            "host_id": "early-vps",
                            "display_name": "Early VPS",
                            "url": "http://127.0.0.1:2222",
                            "allow_insecure_loopback": True,
                            "token_file": str(token_file),
                            "enabled": True,
                        }],
                    }),
                    mode=0o600,
                )
                mgr_early.reload_config(force=True)
                return True  # Trigger early-exit branch on rev 1!
            return False

        def record_pull(u_path, p_cfg, **kwargs):
            pulled_ports.append(p_cfg.port)
            return http_peer_sync.PeerPullOutcome(status="not_modified")

        with patch.object(http_peer_sync, "is_host_ignored", side_effect=race_is_ignored), patch.object(
            http_peer_sync, "pull_peer_snapshot", side_effect=record_pull
        ):
            token = object()
            mgr_early._in_flight["early-vps"] = token
            mgr_early._run_peer_pull("early-vps", token)
        self.assertEqual(pulled_ports, [2222])

        # 4. 304 Not Modified requires BOTH strict ETag (no inner strip/case-fold) AND X-MeterMesh-SHA256!
        self._add_event(self.remote_db, "cliproxy", "e304-1", "s-304", "2026-07-16T12:00:00Z")
        self.remote_db.rebuild_active_events()
        _, _, ok_port = self._start_exporter(host_id="strict-304", display_name="Strict 304")
        strict_peer = http_peer_sync.PeerEndpointConfig(
            host_id="strict-304",
            display_name="Strict 304",
            scheme="http",
            connect_host="127.0.0.1",
            port=ok_port,
            token_file=token_file,
            token_env=None,
            ca_cert=None,
            poll_interval_seconds=300.0,
            allow_insecure_loopback=True,
        )
        self.assertEqual(
            http_peer_sync.pull_peer_snapshot(self.local_db_path, strict_peer, local_host_id="loc").status,
            "updated",
        )
        cached_sha = host_snapshots.read_cached_remote_host(self.local_db_path, "strict-304").sha256
        hdr_case: dict[str, str | None] = {}

        class Strict304Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(304)
                if hdr_case.get("etag") is not None:
                    self.send_header("ETag", hdr_case["etag"])
                if hdr_case.get("sha") is not None:
                    self.send_header("X-MeterMesh-SHA256", hdr_case["sha"])
                self.end_headers()

            def log_message(self, format, *args):
                pass

        s304 = ThreadingHTTPServer(("127.0.0.1", 0), Strict304Handler)
        s304_port = s304.server_address[1]
        threading.Thread(target=s304.serve_forever, daemon=True).start()
        self.addCleanup(s304.server_close)
        self.addCleanup(s304.shutdown)
        p304 = dataclasses.replace(strict_peer, port=s304_port)

        # Missing X-MeterMesh-SHA256 -> rejected!
        hdr_case.update({"etag": f'W/"{cached_sha}"', "sha": None})
        self.assertEqual(http_peer_sync.pull_peer_snapshot(self.local_db_path, p304, local_host_id="loc").error_code, "etag_mismatch")
        # Blank X-MeterMesh-SHA256 -> rejected!
        hdr_case.update({"etag": f'W/"{cached_sha}"', "sha": "   "})
        self.assertEqual(http_peer_sync.pull_peer_snapshot(self.local_db_path, p304, local_host_id="loc").error_code, "etag_mismatch")
        # Inner whitespace or uppercase ETag -> rejected!
        hdr_case.update({"etag": f'W/" {cached_sha} "', "sha": cached_sha})
        self.assertEqual(http_peer_sync.pull_peer_snapshot(self.local_db_path, p304, local_host_id="loc").error_code, "etag_mismatch")
        hdr_case.update({"etag": f'W/"{cached_sha.upper()}"', "sha": cached_sha})
        self.assertEqual(http_peer_sync.pull_peer_snapshot(self.local_db_path, p304, local_host_id="loc").error_code, "etag_mismatch")
        # Exact matching weak ETag + X-MeterMesh-SHA256 -> accepted!
        hdr_case.update({"etag": f'W/"{cached_sha}"', "sha": cached_sha})
        self.assertEqual(http_peer_sync.pull_peer_snapshot(self.local_db_path, p304, local_host_id="loc").status, "not_modified")

        # 5. Early request-line errors (EOF without newline, overlong HEAD) never crash and HEAD emits no body!
        with socket.create_connection(("127.0.0.1", ok_port), timeout=2.0) as s_inc:
            s_inc.sendall(b"HEAD /api/export HTTP/1.1")
            s_inc.shutdown(socket.SHUT_WR)
            raw_inc = s_inc.recv(4096)
            head_p, _, body_p = raw_inc.partition(b"\r\n\r\n")
            self.assertIn(b"400", head_p.splitlines()[0])
            self.assertEqual(body_p, b"")

        with socket.create_connection(("127.0.0.1", ok_port), timeout=2.0) as s_long:
            s_long.sendall(b"HEAD /" + (b"a" * 600) + b" HTTP/1.1\r\n\r\n")
            chunks = []
            while True:
                try:
                    c = s_long.recv(4096)
                except ConnectionResetError:
                    # On macOS/BSD, closing the socket with unread request bytes may send TCP RST after the 414 headers.
                    break
                if not c:
                    break
                chunks.append(c)
            raw_long = b"".join(chunks)
            self.assertIn(b"\r\n\r\n", raw_long)
            head_p, _, body_p = raw_long.partition(b"\r\n\r\n")
            self.assertIn(b"414", head_p.splitlines()[0])
            self.assertEqual(body_p, b"")


if __name__ == "__main__":
    unittest.main()
