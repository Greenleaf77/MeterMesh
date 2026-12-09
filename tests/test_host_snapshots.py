import datetime as dt
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import dashboard_api
import host_snapshots
import unibase
import wrapped_usage


class HostSnapshotsFederationTests(unittest.TestCase):
    def setUp(self):
        host_snapshots.reset_inbox_cache()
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
        self.pricing = {
            "source": "LiteLLM cached",
            "url": "",
            "loaded_at": "2026-07-16T00:00:00Z",
            "catalog_version": "test-v1",
            "models": dashboard_api.FALLBACK_PRICING,
            "fallback": dashboard_api.FALLBACK_PRICING,
            "error": None,
        }

    def _register_live(self, db: unibase.Unibase, provider: str) -> str:
        source_id = f"{provider}-live"
        db.register_source(unibase.DiscoveredSource(
            source_id, provider, "live", Path(f"/private/{provider}"), "live", f"Live {provider}",
            True, 1000, None, None, "ready",
        ))
        return source_id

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
        cache_read_tokens: int = 10,
        cache_write_tokens: int = 20,
        cache_write_1h_tokens: int = 0,
        cost_usd: float | None = None,
        cost_kind: str = "unavailable",
        failed: bool = False,
    ) -> None:
        source_id = self._register_live(db, provider)
        parsed = unibase.parse_iso_timestamp(timestamp)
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
            "cache_read_tokens": cache_read_tokens,
            "cache_write_tokens": cache_write_tokens,
            "cache_write_1h_tokens": cache_write_1h_tokens,
            "output_tokens": output_tokens,
            "reasoning_tokens": 0,
            "cost_usd": cost_usd,
            "cost_kind": cost_kind,
            "failed": failed,
        }, 1)

    def test_v1_snapshot_estimates_are_used_with_freezing_disabled(self):
        day = "2026-07-16T12:00:00Z"
        self._add_event(self.local_db, "claude", "local", "session", day, model="mixed-pricing")
        self._add_event(
            self.remote_db, "claude", "remote", "session", day, model="mixed-pricing",
            cost_usd=4.25, cost_kind="estimated",
        )
        self._add_event(
            self.remote_db, "claude", "stored-only", "session", day, model="no-catalog-rate",
            cost_usd=0.75, cost_kind="estimated",
        )
        self.local_db.rebuild_active_events()
        self.remote_db.rebuild_active_events()
        snapshot = self.local_db_path.parent / "inbox" / "remote.mm.sqlite"
        meta = host_snapshots.export_host_snapshot(self.remote_db_path, snapshot, host_id="peer-estimates")
        self.assertEqual(meta["format_version"], 1)
        self.assertEqual(host_snapshots.sync_inbox_snapshots(
            self.local_db_path, local_host_id="local-box",
        ), [])

        pricing = {
            **self.pricing,
            "models": {"mixed-pricing": {"input_cost_per_token": 0.01}},
            "fallback": {},
        }
        with patch.dict(os.environ, {"METERMESH_FREEZE_ESTIMATES": "0"}), patch.object(
            dashboard_api, "load_pricing", return_value=pricing,
        ):
            usage = dashboard_api.load_unibase_usage(
                self.local_db_path, host="all", local_host_id="local-box", pricing=pricing,
            )
            wrapped = wrapped_usage.load_wrapped_usage(
                self.local_db_path, year=2026, host="all", local_host_id="local-box", pricing=pricing,
            )
            requests = dashboard_api.load_requests(
                self.local_db_path, host="peer-estimates", local_host_id="local-box",
            )
        # The local event is repriced from its 100 fresh, 10 read, and 20 written tokens.
        self.assertAlmostEqual(usage["totals"]["cost_usd"], 6.3)
        self.assertAlmostEqual(usage["cost"]["estimated"], 6.3)
        self.assertEqual(usage["cost"]["recorded"], 0)
        self.assertEqual(usage["pricing"]["missing_models"], [])
        self.assertEqual(usage["pricing"]["note"], "Remote saved estimates · Live catalog · LiteLLM cached")
        self.assertIs(usage["pricing"]["remote_saved_estimates"], True)
        self.assertIs(usage["pricing"]["live_repricing"], True)
        self.assertAlmostEqual(wrapped["value"]["total_cost_usd"], 6.3)
        self.assertEqual({(row["cost"], row["cost_kind"]) for row in requests["items"]}, {
            (4.25, "estimated"), (0.75, "estimated"),
        })

    def test_version_matches_package_manifest_and_container_copies_it(self):
        repo = Path(host_snapshots.__file__).parent
        package = json.loads((repo / "package.json").read_text())
        self.assertEqual(host_snapshots.APP_VERSION, package["version"])
        runtime = (repo / "Dockerfile").read_text().split("AS runtime", 1)[1]
        self.assertIn("COPY package.json ./", runtime)

    def test_remote_pricing_note_reflects_cost_sources_with_local_history_enabled(self):
        timestamp = "2026-07-16T12:00:00Z"
        self._add_event(self.local_db, "codex", "local", "session", timestamp, cost_usd=1, cost_kind="estimated")
        self._add_event(self.remote_db, "claude", "saved", "session", timestamp, cost_usd=0, cost_kind="estimated")
        self._add_event(self.remote_db, "codex", "catalog", "session", timestamp)
        self.local_db.rebuild_active_events()
        self.remote_db.rebuild_active_events()
        snapshot = self.local_db_path.parent / "inbox" / "peer.mm.sqlite"
        with patch.dict(os.environ, {"METERMESH_FREEZE_ESTIMATES": "1"}):
            host_snapshots.export_host_snapshot(self.remote_db_path, snapshot, host_id="peer-pricing")
            host_snapshots.sync_inbox_snapshots(self.local_db_path, local_host_id="local-box")
            for host, provider, expected in (
                ("local", "all", "Historical rates · LiteLLM cached"),
                ("peer-pricing", "claude", "Remote saved estimates"),
                ("peer-pricing", "codex", "Live catalog · LiteLLM cached"),
                ("peer-pricing", "all", "Remote saved estimates · Live catalog · LiteLLM cached"),
                ("all", "all", "Historical rates · Remote saved estimates · Live catalog · LiteLLM cached"),
            ):
                with self.subTest(host=host, provider=provider):
                    result = dashboard_api.load_unibase_usage(
                        self.local_db_path, host=host, provider=provider, pricing=self.pricing,
                        local_host_id="local-box",
                    )["pricing"]
                    self.assertTrue(result["historical_pricing"]["enabled"])
                    self.assertEqual(result["note"], expected)

            bundled_only_pricing = {
                **self.pricing,
                "source": "LiteLLM cached",
                "models": {},
                "fallback": dashboard_api.FALLBACK_PRICING,
            }
            bundled_result = dashboard_api.load_unibase_usage(
                self.local_db_path, host="peer-pricing", provider="codex", pricing=bundled_only_pricing,
                local_host_id="local-box",
            )["pricing"]
            self.assertEqual(bundled_result["note"], "Bundled fallback")
            self.assertIs(bundled_result["live_repricing"], False)
            self.assertIs(bundled_result["bundled_repricing"], True)

    def test_sender_disabling_historical_pricing_omits_frozen_estimates_from_export(self):
        day = "2026-07-16T12:00:00Z"
        self._add_event(
            self.remote_db, "claude", "est-1", "session", day, model="mixed-pricing",
            cost_usd=4.25, cost_kind="estimated",
        )
        self._add_event(
            self.remote_db, "opencode", "rec-1", "session", day, model="mixed-pricing",
            cost_usd=1.50, cost_kind="recorded",
        )
        self.remote_db.rebuild_active_events()

        # Sender has historical_pricing OFF in app_settings -> exported snapshot must not carry frozen 'estimated'.
        with self.remote_db.connect() as conn:
            conn.execute("update app_settings set historical_pricing = 0 where id = 1")
        snap_off = self.root / "sender-off.mm.sqlite"
        with patch.dict(os.environ):
            os.environ.pop("METERMESH_FREEZE_ESTIMATES", None)
            host_snapshots.export_host_snapshot(self.remote_db_path, snap_off, host_id="sender-toggle")
        with sqlite3.connect(snap_off) as conn:
            rows_off = dict(
                conn.execute("select event_key, cost_usd || ':' || cost_kind from active_events").fetchall()
            )
            raw_off = {
                row[0]: (row[1], row[2])
                for row in conn.execute("select event_key, cost_usd, cost_kind from active_events").fetchall()
            }
        self.assertEqual(raw_off["est-1"], (None, "unavailable"))
        self.assertEqual(raw_off["rec-1"], (1.50, "recorded"))

        # Re-enabling historical_pricing on sender restores 'estimated' in newly exported snapshot.
        with self.remote_db.connect() as conn:
            conn.execute("update app_settings set historical_pricing = 1 where id = 1")
        snap_on = self.root / "sender-on.mm.sqlite"
        with patch.dict(os.environ):
            os.environ.pop("METERMESH_FREEZE_ESTIMATES", None)
            host_snapshots.export_host_snapshot(self.remote_db_path, snap_on, host_id="sender-toggle")
        with sqlite3.connect(snap_on) as conn:
            raw_on = {
                row[0]: (row[1], row[2])
                for row in conn.execute("select event_key, cost_usd, cost_kind from active_events").fetchall()
            }
        self.assertEqual(raw_on["est-1"], (4.25, "estimated"))
        self.assertEqual(raw_on["rec-1"], (1.50, "recorded"))

    def test_export_privacy_schema_and_stdout_cli(self):
        self._add_event(
            self.remote_db, "claude", "ev-1", "sess-1", "2026-07-16T12:00:00Z",
            model="claude-sonnet-4-5", cache_write_tokens=40, cache_write_1h_tokens=15,
        )
        self.remote_db.rebuild_active_events()

        out_path = self.root / "exported.mm.sqlite"
        meta = host_snapshots.export_host_snapshot(
            self.remote_db_path, out_path, host_id="server-1", display_name="/etc/secret/My Server"
        )
        self.assertEqual(meta["host_id"], "server-1")
        self.assertEqual(meta["display_name"], "My Server")
        self.assertEqual(meta["event_count"], 1)
        self.assertFalse(Path(str(out_path) + "-wal").exists())
        self.assertFalse(Path(str(out_path) + "-shm").exists())

        with sqlite3.connect(out_path) as conn:
            tables = {
                row[0] for row in conn.execute("select name from sqlite_master where type = 'table'").fetchall()
            }
            self.assertEqual(tables, {"host_meta", "active_events"})
            row = conn.execute("select cache_write_1h_tokens from active_events").fetchone()
            self.assertEqual(row[0], 15)
            # Confirm raw source paths never appear anywhere in the exported bytes.
            self.assertNotIn(b"/private/claude", out_path.read_bytes())

        # Local Unibase SCHEMA_VERSION remains completely untouched.
        with sqlite3.connect(self.remote_db_path) as conn:
            self.assertEqual(conn.execute("pragma user_version").fetchone()[0], unibase.SCHEMA_VERSION)

        # CLI binary stdout streaming keeps logs on stderr and produces a valid SQLite file.
        proc = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().parent.parent / "dashboard_api.py"),
                "export",
                "-",
                "--unibase-db",
                str(self.remote_db_path),
                "--host-id",
                "server-cli",
                "--host-name",
                "CLI Server",
            ],
            capture_output=True,
            check=True,
        )
        self.assertIn(b"SQLite format 3\x00", proc.stdout[:16])
        self.assertIn(b"Exported host snapshot server-cli", proc.stderr)
        streamed = self.root / "streamed.mm.sqlite"
        streamed.write_bytes(proc.stdout)
        validated = host_snapshots.validate_snapshot_file(streamed)
        self.assertEqual(validated["host_id"], "server-cli")
        self.assertEqual(validated["event_count"], 1)

    def test_validation_rejects_triggers_symlinks_bad_ids_and_unknown_provider_preserving_previous(self):
        self._add_event(self.remote_db, "codex", "ev-1", "s-1", "2026-07-16T12:00:00Z")
        self.remote_db.rebuild_active_events()

        inbox = self.local_db_path.parent / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        good = inbox / "server-1.mm.sqlite"
        host_snapshots.export_host_snapshot(self.remote_db_path, good, host_id="server-1", display_name="Server 1")
        remotes, issues = host_snapshots.list_remote_hosts(self.local_db_path, local_host_id="local-box")
        self.assertEqual([r.host_id for r in remotes], ["server-1"])
        self.assertEqual(issues, [])
        prev_version = remotes[0].version

        # Symlink in inbox is rejected.
        sym = inbox / "link.mm.sqlite"
        sym.symlink_to(good)
        _, issues = host_snapshots.list_remote_hosts(self.local_db_path, local_host_id="local-box")
        self.assertTrue(any("Symlink" in str(i["message"]) for i in issues))
        sym.unlink()

        # Unknown future provider in updated snapshot is strictly rejected while keeping previous cached copy.
        future_copy = self.root / "future.mm.sqlite"
        host_snapshots.export_host_snapshot(self.remote_db_path, future_copy, host_id="server-1", display_name="Server 1")
        with sqlite3.connect(future_copy) as conn:
            conn.execute("update active_events set provider = 'future_ai'")
            conn.commit()
        os.replace(future_copy, good)
        host_snapshots.reset_inbox_cache()
        remotes, issues = host_snapshots.list_remote_hosts(self.local_db_path, local_host_id="local-box")
        self.assertEqual(len(remotes), 1)
        self.assertEqual(remotes[0].version, prev_version)
        self.assertTrue(any("upgrade MeterMesh viewer" in str(i["message"]) for i in issues))

        # Snapshot with a SQLite trigger is rejected.
        trigger_copy = self.root / "trigger.mm.sqlite"
        host_snapshots.export_host_snapshot(self.remote_db_path, trigger_copy, host_id="server-2", display_name="Bad")
        with sqlite3.connect(trigger_copy) as conn:
            conn.execute("create trigger evil after insert on active_events begin select 1; end")
            conn.commit()
        with self.assertRaises(host_snapshots.SnapshotValidationError):
            host_snapshots.validate_snapshot_file(trigger_copy)

        # Reserved or traversal host IDs are rejected.
        for bad_id in ("all", "local", "../escape", "a/b", "UPPER", ""):
            with self.assertRaises(host_snapshots.SnapshotValidationError):
                host_snapshots.validate_host_id(bad_id)

    def test_cross_host_codex_dedup_sessions_active_time_and_available_providers(self):
        # Same Codex event_key and stream_key on both machines must NOT collapse.
        # Overlapping activity windows: local 12:00 (+10m = 12:10) and remote 12:05 (+10m = 12:15) -> 15 min total!
        self._add_event(
            self.local_db, "codex", "shared-event-key", "shared-session-id",
            "2026-07-16T12:00:00Z", model="gpt-5.5", input_tokens=100, output_tokens=50,
        )
        self.local_db.rebuild_active_events()

        self._add_event(
            self.remote_db, "codex", "shared-event-key", "shared-session-id",
            "2026-07-16T12:05:00Z", model="gpt-5.5", input_tokens=100, output_tokens=50,
        )
        self._add_event(
            self.remote_db, "zcode", "zcode-only-1", "zcode-sess-1",
            "2026-07-16T12:06:00Z", model="glm-4.7", input_tokens=200, output_tokens=80,
        )
        self.remote_db.rebuild_active_events()

        # Place remote snapshot inside a read-only sync dir (simulating Docker :ro bind mount).
        sync_dir = self.root / "ro_sync"
        sync_dir.mkdir()
        host_snapshots.export_host_snapshot(
            self.remote_db_path, sync_dir / "vps.mm.sqlite", host_id="vps-1", display_name="VPS Box"
        )
        # Also export local self snapshot into the same sync_dir to prove self-echo is skipped!
        host_snapshots.export_host_snapshot(
            self.local_db_path, sync_dir / "self.mm.sqlite", host_id="laptop-1", display_name="Laptop"
        )
        sync_dir.chmod(0o555)
        self.addCleanup(lambda: sync_dir.chmod(0o755))

        host_snapshots.sync_inbox_snapshots(self.local_db_path, sync_dirs=(sync_dir,), local_host_id="laptop-1")

        with patch.object(dashboard_api, "load_pricing", return_value=self.pricing):
            all_usage = dashboard_api.load_unibase_usage(
                self.local_db_path, host="all", sync_dirs=(sync_dir,),
                local_host_id="laptop-1", local_display_name="Laptop",
                include_diagnostics=True, chart_range="all",
            )
            local_usage = dashboard_api.load_unibase_usage(
                self.local_db_path, host="local", sync_dirs=(sync_dir,),
                local_host_id="laptop-1", local_display_name="Laptop",
                include_diagnostics=True, chart_range="all",
            )
            remote_usage = dashboard_api.load_unibase_usage(
                self.local_db_path, host="vps-1", sync_dirs=(sync_dir,),
                local_host_id="laptop-1", local_display_name="Laptop",
                include_diagnostics=True, chart_range="all",
            )

        self.assertEqual(all_usage["host"], "all")
        self.assertEqual([h["host_id"] for h in all_usage["hosts"]], ["local", "vps-1"])
        # 100 (local codex) + 100 (remote codex) + 200 (remote zcode) = 400 input tokens (no self-double-count, no cross-host dedup)
        self.assertEqual(all_usage["totals"]["input_tokens"], 400)
        self.assertEqual(all_usage["totals"]["sessions"], 3)
        self.assertEqual(all_usage["provider_breakdown"]["codex"]["events"], 2)
        self.assertEqual(all_usage["provider_breakdown"]["codex"]["sessions"], 2)
        self.assertEqual(all_usage["provider_breakdown"]["zcode"]["events"], 1)
        # Merged active time: 12:00 to 12:16 = 16 min (960s), NOT 10m + 11m = 21m!
        self.assertEqual(all_usage["activity"]["total_seconds"], 16 * 60)

        self.assertEqual(local_usage["totals"]["input_tokens"], 100)
        self.assertEqual(local_usage["totals"]["sessions"], 1)
        self.assertEqual(local_usage["diagnostics"]["remote_hosts"], [])

        self.assertEqual(remote_usage["totals"]["input_tokens"], 300)
        self.assertEqual(remote_usage["totals"]["sessions"], 2)
        self.assertIsNone(remote_usage["diagnostics"]["summary"]["conflicts"])
        self.assertFalse(remote_usage["diagnostics"]["remote_diagnostics_available"])
        self.assertEqual(len(remote_usage["diagnostics"]["remote_hosts"]), 1)

        # Host-aware available_providers: zcode appears for all & vps-1, NOT for local.
        remotes, _ = host_snapshots.list_remote_hosts(self.local_db_path, sync_dirs=(sync_dir,), local_host_id="laptop-1")
        avail_all = dashboard_api.available_providers(self.local_db, host="all", attached_remotes=remotes, include_local=True)
        avail_local = dashboard_api.available_providers(self.local_db, host="local", attached_remotes=(), include_local=True)
        avail_remote = dashboard_api.available_providers(self.local_db, host="vps-1", attached_remotes=remotes, include_local=False)
        self.assertIn("zcode", avail_all)
        self.assertNotIn("zcode", avail_local)
        self.assertEqual(avail_remote, ["codex", "zcode"])

    def test_grouped_requests_no_cross_host_id_collision_and_snapshot_conflict_on_replace(self):
        # Both hosts have canonical_event_id = 1 in the same 1h bucket!
        self._add_event(self.local_db, "codex", "e1", "s1", "2026-07-16T12:10:00Z", model="gpt-5.5", input_tokens=111)
        self.local_db.rebuild_active_events()
        self._add_event(self.remote_db, "claude", "e1", "s1", "2026-07-16T12:20:00Z", model="claude-sonnet-4-5", input_tokens=222)
        self.remote_db.rebuild_active_events()

        inbox = self.local_db_path.parent / "inbox"
        host_snapshots.export_host_snapshot(self.remote_db_path, inbox / "r.mm.sqlite", host_id="srv-a", display_name="Srv A")
        host_snapshots.sync_inbox_snapshots(self.local_db_path, local_host_id="local-box")

        with patch.object(dashboard_api, "load_pricing", return_value=self.pricing):
            grouped = dashboard_api.load_requests(self.local_db_path, group="1h", page_size=10, local_host_id="local-box")
            self.assertEqual(grouped["total_top_level_rows"], 1)
            self.assertEqual(grouped["items"][0]["count"], 2)
            bucket = grouped["items"][0]["bucket_start"]

            # Fetch child page with page_size=10; both rows have canonical_event_id=1 on their own DBs,
            # and filtering by provider='claude' must return ONLY srv-a's row (never local's row 1!).
            claude_grouped = dashboard_api.load_requests(
                self.local_db_path, provider="claude", group="1h", page_size=10, local_host_id="local-box"
            )
            claude_children = dashboard_api.load_requests(
                self.local_db_path, provider="claude", group="1h", page_size=10,
                snapshot=claude_grouped["snapshot"], bucket_start=bucket, child_page=1, local_host_id="local-box",
            )
            self.assertEqual(len(claude_children["items"][0]["children"]), 1)
            self.assertEqual(claude_children["items"][0]["children"][0]["host"], "srv-a")
            self.assertEqual(claude_children["items"][0]["children"][0]["input"], 222)

            # Replacing remote snapshot mid-pagination raises SnapshotConflict (409).
            self._add_event(self.remote_db, "claude", "e2", "s2", "2026-07-16T12:25:00Z", model="claude-sonnet-4-5", input_tokens=333)
            self.remote_db.rebuild_active_events()
            host_snapshots.export_host_snapshot(self.remote_db_path, inbox / "r.mm.sqlite", host_id="srv-a", display_name="Srv A")
            host_snapshots.reset_inbox_cache()
            host_snapshots.sync_inbox_snapshots(self.local_db_path, local_host_id="local-box")
            with self.assertRaises(dashboard_api.SnapshotConflict):
                dashboard_api.load_requests(
                    self.local_db_path, group="1h", page_size=10,
                    snapshot=grouped["snapshot"], bucket_start=bucket, child_page=1, local_host_id="local-box",
                )

    def test_disconnect_gc_forget_settings_disabled_models_wrapped_and_reset_empty(self):
        self._add_event(self.local_db, "codex", "loc-1", "same-stream", "2026-07-16T12:00:00Z", model="gpt-5.5", input_tokens=100)
        self.local_db.rebuild_active_events()
        self._add_event(self.remote_db, "cliproxy", "rem-1", "same-stream", "2026-07-16T12:05:00Z", model="remote-only-model", input_tokens=250)
        self.remote_db.rebuild_active_events()

        inbox = self.local_db_path.parent / "inbox"
        snap_file = inbox / "srv.mm.sqlite"
        # Push 4 distinct versions to verify GC caps retained versions to RETAINED_VERSIONS_PER_HOST.
        for i in range(4):
            self._add_event(
                self.remote_db, "cliproxy", f"rem-extra-{i}", "same-stream",
                f"2026-07-16T12:{10 + i:02d}:00Z", model="remote-only-model", input_tokens=10 + i,
            )
            self.remote_db.rebuild_active_events()
            host_snapshots.export_host_snapshot(self.remote_db_path, snap_file, host_id="srv-gc", display_name="GC Box")
            host_snapshots.reset_inbox_cache()
            host_snapshots.list_remote_hosts(self.local_db_path, local_host_id="local-box")

        host_cache_dir = host_snapshots.remotes_cache_dir(self.local_db_path) / "srv-gc"
        cached_files = [p for p in host_cache_dir.iterdir() if p.name.endswith(host_snapshots.SNAPSHOT_SUFFIX)]
        self.assertLessEqual(len(cached_files), host_snapshots.RETAINED_VERSIONS_PER_HOST)

        # Wrapped scopes sessions by (host, provider, stream) and respects host filter.
        w_all = wrapped_usage.load_wrapped_usage(
            self.local_db_path, year=2026, host="all", pricing=self.pricing, local_host_id="local-box"
        )
        w_remote = wrapped_usage.load_wrapped_usage(
            self.local_db_path, year=2026, host="srv-gc", pricing=self.pricing, local_host_id="local-box"
        )
        self.assertEqual(w_all["opener"]["total_sessions"], 2)
        self.assertEqual(w_remote["opener"]["total_sessions"], 1)
        self.assertEqual(w_remote["meta"]["host"], "srv-gc")

        # Settings lists remote-only model; disabling it hides remote events AND survives forgetting the remote host!
        sp = dashboard_api.settings_payload(self.local_db_path, local_host_id="local-box")
        all_models = [m["model"] for group in sp["models"].values() for m in group]
        self.assertIn("remote-only-model", all_models)
        sources_draft = [
            {"source_id": s["source_id"], "enabled": s["enabled"]}
            for group in sp["sources"].values() for s in group
        ]
        models_draft = [
            {"model": m["model"], "enabled": m["model"] != "remote-only-model"}
            for group in sp["models"].values() for m in group
        ]
        self.local_db.apply_settings(sp["revision"], sp["merge_models_across_providers"], sources_draft, models_draft)

        # Disconnect: deleting inbox file retains cached snapshot in private cache.
        snap_file.unlink()
        remotes, _ = host_snapshots.list_remote_hosts(self.local_db_path, local_host_id="local-box")
        self.assertEqual([r.host_id for r in remotes], ["srv-gc"])

        # Local reset_empty coexists cleanly with cached remote snapshots.
        self.local_db.reset()
        self.assertEqual(self.local_db.settings()["state"], "reset_empty")
        with patch.object(dashboard_api, "load_pricing", return_value=self.pricing):
            after_reset = dashboard_api.load_unibase_usage(
                self.local_db_path, host="srv-gc", local_host_id="local-box",
            )
        # remote-only-model is still disabled, so 0 active tokens until re-enabled.
        self.assertEqual(after_reset["host"], "srv-gc")
        self.assertEqual(after_reset["totals"]["input_tokens"], 0)

        # Forget requires typed confirmation and prevents inbox resurrection.
        with self.assertRaises(ValueError):
            host_snapshots.forget_remote_host(self.local_db_path, "srv-gc", "wrong")
        host_snapshots.forget_remote_host(self.local_db_path, "srv-gc", "FORGET srv-gc")
        # Re-drop snapshot in inbox; forgotten host must NOT reappear.
        host_snapshots.export_host_snapshot(self.remote_db_path, snap_file, host_id="srv-gc", display_name="GC Box")
        remotes_after_forget, _ = host_snapshots.list_remote_hosts(self.local_db_path, local_host_id="local-box")
        self.assertEqual(remotes_after_forget, [])

        # Even with remote host absent, settings_payload retains disabled remote-only-model so unrelated save preserves it!
        sp2 = dashboard_api.settings_payload(self.local_db_path, local_host_id="local-box")
        retained = [m for group in sp2["models"].values() for m in group if m["model"] == "remote-only-model"]
        self.assertEqual(retained, [{"model": "remote-only-model", "enabled": False}])

    def test_attach_cap_enforced_with_warning(self):
        self._add_event(self.local_db, "codex", "l1", "s1", "2026-07-16T12:00:00Z")
        self.local_db.rebuild_active_events()
        self._add_event(self.remote_db, "cliproxy", "r1", "s1", "2026-07-16T12:00:00Z", failed=True)
        self.remote_db.rebuild_active_events()
        inbox = self.local_db_path.parent / "inbox"
        for i in range(3):
            host_snapshots.export_host_snapshot(
                self.remote_db_path, inbox / f"h{i}.mm.sqlite", host_id=f"host-{i}", display_name=f"Host {i}"
            )
        host_snapshots.sync_inbox_snapshots(self.local_db_path, local_host_id="local-box")
        with host_snapshots.open_federated_connection(
            self.local_db_path, host="all", local_host_id="local-box", max_attached=2
        ) as ctx:
            self.assertEqual(len(ctx.attached_remotes), 2)
            self.assertEqual(ctx.remote_coverage, {"attached": 2, "total": 3, "omitted": 1, "partial": True})
            self.assertTrue(any(i["kind"] == "attach_limit_reached" for i in ctx.remote_issues))
        with patch.object(
            dashboard_api, "open_federated_connection",
            side_effect=lambda *args, **kwargs: host_snapshots.open_federated_connection(*args, **kwargs, max_attached=2),
        ), patch.object(dashboard_api, "load_pricing", return_value=self.pricing):
            payload = dashboard_api.load_requests(self.local_db_path, host="all", local_host_id="local-box")
        self.assertEqual(payload["host_coverage"], {"attached": 2, "total": 3, "omitted": 1, "partial": True})
        self.assertEqual([item["failed"] for item in payload["items"] if item["provider"] == "cliproxy"], [True, True])

    def test_proxy_filter_applies_to_remote_events_and_defaults_off_on_v17(self):
        self._add_event(self.remote_db, "cliproxy", "r1", "s1", "2026-07-16T12:00:00Z")
        self.remote_db.rebuild_active_events()
        snapshot = self.local_db_path.parent / "inbox" / "peer.mm.sqlite"
        host_snapshots.export_host_snapshot(self.remote_db_path, snapshot, host_id="peer-proxy")
        host_snapshots.sync_inbox_snapshots(self.local_db_path, local_host_id="local-box")
        with self.local_db.connect() as conn:
            conn.execute("alter table app_settings drop column exclude_cliproxy_from_all")
            conn.execute("pragma user_version = 17")

        def counts(provider="all"):
            kwargs = {"host": "peer-proxy", "local_host_id": "local-box", "provider": provider}
            with patch.object(dashboard_api, "load_pricing", return_value=self.pricing):
                usage = dashboard_api.load_unibase_usage(self.local_db_path, **kwargs)
                requests = dashboard_api.load_requests(self.local_db_path, **kwargs)
            wrapped = wrapped_usage.load_wrapped_usage(self.local_db_path, year=2026, pricing=self.pricing, **kwargs)
            return (usage["provider_breakdown"]["cliproxy"]["events"], requests["total_top_level_rows"],
                    wrapped["summary"]["total_requests"])

        self.assertEqual(counts(), (1, 1, 1))
        with unibase.Unibase(self.local_db_path).connect() as conn:
            conn.execute("update app_settings set exclude_cliproxy_from_all = 1")
        self.assertEqual(counts(), (0, 0, 0))
        self.assertEqual(counts(provider="cliproxy"), (1, 1, 1))

    def test_http_endpoints_and_cache_invalidation_with_forget_route(self):
        from http.server import ThreadingHTTPServer
        import threading
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen

        self._add_event(self.local_db, "codex", "l1", "s1", "2026-07-16T12:00:00Z", model="gpt-5.5", input_tokens=100)
        self.local_db.rebuild_active_events()
        self._add_event(self.remote_db, "zcode", "r1", "s2", "2026-07-16T12:05:00Z", model="glm-4.7", input_tokens=200)
        self.remote_db.rebuild_active_events()

        inbox = self.local_db_path.parent / "inbox"
        host_snapshots.export_host_snapshot(self.remote_db_path, inbox / "vps.mm.sqlite", host_id="vps-http", display_name="VPS HTTP")
        host_snapshots.sync_inbox_snapshots(self.local_db_path, local_host_id="local-http")

        class Handler(dashboard_api.DashboardHandler):
            unibase_path = self.local_db_path
            db_path = self.root / "missing-state.sqlite"
            claude_projects_path = self.root / "missing-claude"
            opencode_db_path = self.root / "missing-opencode.db"
            zcode_db_path = self.root / "missing-zcode.sqlite"
            cliproxy_db_path = self.root / "missing-cliproxy.db"
            antigravity_dir_path = self.root / "missing-antigravity"
            sync_dirs = ()
            export_dir = None
            host_id = "local-http"
            host_name = "Local HTTP"

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        def get_json(path):
            with urlopen(f"http://127.0.0.1:{port}{path}") as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))

        def post_json(path, body):
            req = Request(
                f"http://127.0.0.1:{port}{path}",
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urlopen(req) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except HTTPError as exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

        with patch.object(dashboard_api, "load_pricing", return_value=self.pricing), patch.object(
            wrapped_usage, "load_pricing", return_value=self.pricing
        ):
            st, all_data = get_json("/api/usage?host=all")
            self.assertEqual(st, 200)
            self.assertEqual(all_data["totals"]["input_tokens"], 300)
            self.assertIn("zcode", all_data["available_providers"])

            st, local_data = get_json("/api/usage?host=local")
            self.assertEqual(st, 200)
            self.assertEqual(local_data["totals"]["input_tokens"], 100)
            self.assertNotIn("zcode", local_data["available_providers"])

            # Unknown host normalizes cleanly to "all".
            st, unknown_data = get_json("/api/usage?host=nonexistent-host")
            self.assertEqual(st, 200)
            self.assertEqual(unknown_data["host"], "all")

            # New remote snapshot invalidates USAGE_RESPONSE_CACHE immediately.
            self._add_event(self.remote_db, "zcode", "r2", "s3", "2026-07-16T12:08:00Z", model="glm-4.7", input_tokens=50)
            self.remote_db.rebuild_active_events()
            host_snapshots.export_host_snapshot(self.remote_db_path, inbox / "vps.mm.sqlite", host_id="vps-http", display_name="VPS HTTP")
            host_snapshots.reset_inbox_cache()
            host_snapshots.sync_inbox_snapshots(self.local_db_path, local_host_id="local-http")
            st, updated_data = get_json("/api/usage?host=all")
            self.assertEqual(st, 200)
            self.assertEqual(updated_data["totals"]["input_tokens"], 350)

            # Wrapped endpoint respects host filter.
            st, w_data = get_json("/api/wrapped?year=2026&host=vps-http")
            self.assertEqual(st, 200)
            self.assertEqual(w_data["meta"]["host"], "vps-http")
            self.assertEqual(w_data["opener"]["total_requests"], 2)

            # Forget endpoint enforces confirmation and removes cached host.
            st, bad_forget = post_json("/api/hosts/forget", {"host_id": "vps-http", "confirmation": "wrong"})
            self.assertEqual(st, 400)
            st, ok_forget = post_json("/api/hosts/forget", {"host_id": "vps-http", "confirmation": "FORGET vps-http"})
            self.assertEqual(st, 200)
            self.assertTrue(ok_forget["forgotten"])

            st, after_forget = get_json("/api/usage?host=all")
            self.assertEqual(st, 200)
            self.assertEqual(after_forget["totals"]["input_tokens"], 100)
            self.assertEqual([h["host_id"] for h in after_forget["hosts"]], ["local"])

    def test_export_rejects_live_unibase_target_and_missing_db_and_sanitizes_model_paths(self):
        self._add_event(self.remote_db, "codex", "p1", "s1", "2026-07-16T12:00:00Z", model="/Users/alice/models/local.gguf")
        self._add_event(self.remote_db, "codex", "p2", "s1", "2026-07-16T12:01:00Z", model=r"C:\Users\alice\models\win.gguf")
        self._add_event(self.remote_db, "codex", "p3", "s1", "2026-07-16T12:02:00Z", model="openai/gpt-5.5")
        self.remote_db.rebuild_active_events()

        # Exporting onto the source Unibase or its WAL sidecar is rejected without damaging the DB.
        for bad_target in (self.remote_db_path, Path(str(self.remote_db_path) + "-wal")):
            with self.assertRaises(ValueError):
                host_snapshots.export_host_snapshot(self.remote_db_path, bad_target, host_id="srv-safe")
        self.assertEqual(self.remote_db.settings()["state"], "ready")
        self.assertEqual(len(self.remote_db.sources()), 1)

        # Plain CLI export fails cleanly when the database does not exist (never publishes empty snapshot).
        missing_db = self.root / "does-not-exist" / "unibase.sqlite3"
        proc = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().parent.parent / "dashboard_api.py"),
                "export",
                str(self.root / "out.mm.sqlite"),
                "--unibase-db",
                str(missing_db),
            ],
            capture_output=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse((self.root / "out.mm.sqlite").exists())
        self.assertFalse(missing_db.exists())

        # Local filesystem paths inside model column are stripped, while namespaced model IDs stay intact.
        exported = self.root / "sanitized.mm.sqlite"
        host_snapshots.export_host_snapshot(self.remote_db_path, exported, host_id="srv-safe", display_name="Safe")
        raw_bytes = exported.read_bytes()
        self.assertNotIn(b"/Users/alice", raw_bytes)
        self.assertNotIn(b"C:\\Users\\alice", raw_bytes)
        with sqlite3.connect(exported) as conn:
            models = {row[0] for row in conn.execute("select model from active_events").fetchall()}
        self.assertEqual(models, {"local.gguf", "win.gguf", "openai/gpt-5.5"})

    def test_export_refresh_does_not_fail_live_operation_in_another_process(self):
        self._add_event(self.local_db, "codex", "k1", "s1", "2026-07-16T12:00:00Z")
        self.local_db.rebuild_active_events()
        op_id = self.local_db.create_operation("reset")
        self.local_db.update_operation(op_id, state="running", current=0, total=1)

        proc = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().parent.parent / "dashboard_api.py"),
                "export",
                str(self.root / "blocked.mm.sqlite"),
                "--refresh",
                "--unibase-db",
                str(self.local_db_path),
            ],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse((self.root / "blocked.mm.sqlite").exists())
        # Live Reset operation must still be running, never marked failed/interrupted!
        active = self.local_db.active_operation()
        self.assertIsNotNone(active)
        self.assertEqual(active["operation_id"], op_id)
        self.assertEqual(active["state"], "running")

    def test_same_mtime_size_replacement_duplicate_fallback_private_perms_and_symlink_forget(self):
        self._add_event(self.remote_db, "codex", "k1", "s1", "2026-07-16T12:00:00Z", model="model-aaaa")
        self.remote_db.rebuild_active_events()
        inbox = self.local_db_path.parent / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        snap = inbox / "srv.mm.sqlite"
        host_snapshots.export_host_snapshot(self.remote_db_path, snap, host_id="srv-rep", display_name="Rep")
        orig_stat = snap.stat()
        remotes1, _ = host_snapshots.list_remote_hosts(self.local_db_path, local_host_id="local-box")
        v1 = remotes1[0].version

        # Verify private permissions 0700 / 0600 on cache dirs and files.
        host_dir = host_snapshots.remotes_cache_dir(self.local_db_path) / "srv-rep"
        self.assertEqual(stat.S_IMODE(host_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(remotes1[0].snapshot_path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((host_dir / "current.json").stat().st_mode), 0o600)

        # Replace with same byte length and identical mtime_ns (NO manual reset_inbox_cache!).
        db2_path = self.root / "remote2" / "unibase.sqlite3"
        db2 = unibase.Unibase(db2_path)
        self._add_event(db2, "codex", "k1", "s1", "2026-07-16T12:00:00Z", model="model-bbbb")
        db2.rebuild_active_events()
        host_snapshots.export_host_snapshot(db2_path, snap, host_id="srv-rep", display_name="Rep")
        os.utime(snap, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
        remotes2, _ = host_snapshots.list_remote_hosts(self.local_db_path, local_host_id="local-box")
        self.assertNotEqual(remotes2[0].version, v1)

        # Duplicate conflict: removing winning file promotes the remaining file automatically.
        snap_b = inbox / "z-srv.mm.sqlite"
        host_snapshots.export_host_snapshot(self.remote_db_path, snap_b, host_id="srv-rep", display_name="Rep")
        _, dup_issues = host_snapshots.list_remote_hosts(self.local_db_path, local_host_id="local-box")
        self.assertTrue(any(i["kind"] == "duplicate_host" for i in dup_issues))
        snap.unlink()
        remotes3, _ = host_snapshots.list_remote_hosts(self.local_db_path, local_host_id="local-box")
        self.assertNotEqual(remotes3[0].version, remotes2[0].version)

        # Symlinked host cache dir must NEVER follow symlink and delete outside files on Forget.
        victim_dir = self.root / "outside-victim"
        victim_dir.mkdir()
        victim_file = victim_dir / "keep.txt"
        victim_file.write_text("do not delete", encoding="utf-8")
        symlink_host = host_snapshots.remotes_cache_dir(self.local_db_path) / "evil-link"
        symlink_host.symlink_to(victim_dir)
        res = host_snapshots.forget_remote_host(self.local_db_path, "evil-link", "FORGET evil-link")
        self.assertTrue(res["forgotten"])
        self.assertIn("cleanup_error", res)
        self.assertTrue(victim_file.exists())

    def test_nanosecond_timestamp_requests_row_swap_and_attach_cap_target_selection(self):
        # 9-digit nanosecond timestamp (CLIProxy style) must validate and work in Requests.
        self._add_event(
            self.remote_db, "cliproxy", "nano-1", "s-nano",
            "2026-07-16T12:00:00.123456789Z", model="gpt-5.5", input_tokens=100,
        )
        self.remote_db.rebuild_active_events()
        inbox = self.local_db_path.parent / "inbox"
        host_snapshots.export_host_snapshot(self.remote_db_path, inbox / "a.mm.sqlite", host_id="remote-a", display_name="Remote A")

        db_b_path = self.root / "remote_b" / "unibase.sqlite3"
        db_b = unibase.Unibase(db_b_path)
        self._add_event(db_b, "zcode", "zb-1", "s-zb", "2026-07-16T12:01:00Z", model="glm-4.7", input_tokens=200)
        db_b.rebuild_active_events()
        host_snapshots.export_host_snapshot(db_b_path, inbox / "b.mm.sqlite", host_id="remote-b", display_name="Remote B")
        host_snapshots.sync_inbox_snapshots(self.local_db_path, local_host_id="local-box")

        # Requesting remote-b with max_attached=1 must select remote-b (NOT fall back to remote-a!).
        with host_snapshots.open_federated_connection(
            self.local_db_path, host="remote-b", local_host_id="local-box", max_attached=1
        ) as ctx:
            self.assertEqual(ctx.host, "remote-b")
            self.assertEqual([r.host_id for r in ctx.attached_remotes], ["remote-b"])

        # Requests token must catch same-length model swap between rows AND provider/timezone reuse.
        self._add_event(self.local_db, "codex", "m1", "s1", "2026-07-16T12:00:00Z", model="model-aaaa", input_tokens=10)
        self._add_event(self.local_db, "codex", "m2", "s1", "2026-07-16T12:01:00Z", model="model-bbbb", input_tokens=10)
        self.local_db.rebuild_active_events()
        with patch.object(dashboard_api, "load_pricing", return_value=self.pricing):
            page1 = dashboard_api.load_requests(self.local_db_path, host="local", provider="all", timezone_name="UTC")
            # Reusing token with a different provider or timezone fails with SnapshotConflict.
            with self.assertRaises(dashboard_api.SnapshotConflict):
                dashboard_api.load_requests(
                    self.local_db_path, host="local", provider="codex", timezone_name="UTC", snapshot=page1["snapshot"]
                )
            with self.assertRaises(dashboard_api.SnapshotConflict):
                dashboard_api.load_requests(
                    self.local_db_path, host="local", provider="all", timezone_name="America/New_York", snapshot=page1["snapshot"]
                )
            # Swapping model names between the two rows invalidates the token.
            with self.local_db.connect() as conn:
                conn.execute("update active_events set model = 'model-bbbb' where canonical_event_id = 1")
                conn.execute("update active_events set model = 'model-aaaa' where canonical_event_id = 2")
            with self.assertRaises(dashboard_api.SnapshotConflict):
                dashboard_api.load_requests(
                    self.local_db_path, host="local", provider="all", timezone_name="UTC", snapshot=page1["snapshot"]
                )

        # Snapshot with mismatched occurred_at vs timestamp_utc is rejected.
        bad_ts = self.root / "bad_ts.mm.sqlite"
        host_snapshots.export_host_snapshot(self.remote_db_path, bad_ts, host_id="bad-ts", display_name="Bad TS")
        with sqlite3.connect(bad_ts) as conn:
            conn.execute("update active_events set occurred_at = 1000")
            conn.commit()
        with self.assertRaises(host_snapshots.SnapshotValidationError):
            host_snapshots.validate_snapshot_file(bad_ts)

    def test_validation_rejects_blob_nulls_token_overflow_and_schema_tampering_preserving_cache(self):
        self._add_event(self.local_db, "codex", "loc-1", "s-loc", "2026-07-16T12:00:00Z", input_tokens=100)
        self.local_db.rebuild_active_events()
        self._add_event(self.remote_db, "claude", "rem-1", "s-rem", "2026-07-16T12:05:00Z", input_tokens=200)
        self.remote_db.rebuild_active_events()

        inbox = self.local_db_path.parent / "inbox"
        snap_file = inbox / "peer.mm.sqlite"
        host_snapshots.export_host_snapshot(self.remote_db_path, snap_file, host_id="peer-1", display_name="Peer 1")
        remotes, issues = host_snapshots.list_remote_hosts(self.local_db_path, local_host_id="local-box")
        self.assertEqual(issues, [])
        self.assertEqual([r.host_id for r in remotes], ["peer-1"])
        valid_version = remotes[0].version

        # 1) BLOB in native_provider_id must be rejected (would crash json.dumps in Requests).
        with sqlite3.connect(snap_file) as conn:
            conn.execute("update active_events set native_provider_id = X'deadbeef'")
            conn.commit()
        host_snapshots.reset_inbox_cache()
        remotes_after, issues = host_snapshots.list_remote_hosts(self.local_db_path, local_host_id="local-box")
        self.assertTrue(any(i["kind"] == "rejected_snapshot" for i in issues))
        self.assertEqual(remotes_after[0].version, valid_version)

        # 2) Table DDL omitting NOT NULL and inserting NULL failed/cost_kind must be rejected.
        bad_null = self.root / "bad_null.mm.sqlite"
        with sqlite3.connect(bad_null) as conn:
            conn.executescript(host_snapshots.SNAPSHOT_SCHEMA_SQL.replace(" not null", ""))
            conn.execute(
                "insert into host_meta values (1, 'peer-1', 'Peer 1', '2026-07-16T12:10:00Z', null, '2.5.2', 1)"
            )
            conn.execute(
                "insert into active_events values "
                "(1, 1, 1, 'codex', 'k1', 's1', '2026-07-16T12:05:00Z', 1784203500, 'gpt-5.5', 'codex', "
                "'exact', 'usage_update', 10, 0, 0, 0, 5, 0, null, null, null)"
            )
            conn.commit()
        with self.assertRaises(host_snapshots.SnapshotValidationError):
            host_snapshots.validate_snapshot_file(bad_null)

        # 3) Extreme int64 token counts must be rejected before publication.
        host_snapshots.export_host_snapshot(self.remote_db_path, snap_file, host_id="peer-1", display_name="Peer 1")
        with sqlite3.connect(snap_file) as conn:
            conn.execute("update active_events set input_tokens = ?", ((1 << 62),))
            conn.commit()
        host_snapshots.reset_inbox_cache()
        remotes_after, issues = host_snapshots.list_remote_hosts(self.local_db_path, local_host_id="local-box")
        self.assertTrue(any(i["kind"] == "rejected_snapshot" for i in issues))
        self.assertEqual(remotes_after[0].version, valid_version)

        # 4) Multiple host_meta rows and extra views must be rejected before row scans.
        multi_meta = self.root / "multi_meta.mm.sqlite"
        host_snapshots.export_host_snapshot(self.remote_db_path, multi_meta, host_id="peer-1", display_name="Peer 1")
        with sqlite3.connect(multi_meta) as conn:
            conn.execute(
                "insert into host_meta values (1, 'peer-1', 'Peer 1', '2026-07-16T12:10:00Z', null, '2.5.2', 1)"
            )
            conn.commit()
        with self.assertRaises(host_snapshots.SnapshotValidationError):
            host_snapshots.validate_snapshot_file(multi_meta)

        # 4b) Invalid UTF-8 and embedded NUL bytes in TEXT columns must be rejected before publication.
        for sql_stmt in (
            "update active_events set model = cast(x'fffe' as text)",
            "update active_events set native_provider_id = cast(x'fffe' as text)",
            "update active_events set model = cast(x'6100' || zeroblob(1000) as text)",
            "update host_meta set display_name = cast(x'610062' as text)",
        ):
            host_snapshots.export_host_snapshot(self.remote_db_path, snap_file, host_id="peer-1", display_name="Peer 1")
            with sqlite3.connect(snap_file) as conn:
                conn.execute(sql_stmt)
                conn.commit()
            host_snapshots.reset_inbox_cache()
            remotes_after, issues = host_snapshots.list_remote_hosts(self.local_db_path, local_host_id="local-box")
            self.assertTrue(any(i["kind"] == "rejected_snapshot" for i in issues), f"Expected rejection for: {sql_stmt}")
            self.assertEqual(remotes_after[0].version, valid_version)

        # 5) Last valid version still serves Usage and Requests cleanly.
        with patch.object(dashboard_api, "load_pricing", return_value=self.pricing):
            usage = dashboard_api.load_unibase_usage(self.local_db_path, host="all", local_host_id="local-box")
            reqs = dashboard_api.load_requests(self.local_db_path, host="all", local_host_id="local-box")
        self.assertEqual(usage["totals"]["input_tokens"], 300)
        self.assertEqual(reqs["total_top_level_rows"], 2)

        # 6) Cross-host combined sums stay overflow-safe even if local has near-int64-max tokens.
        near_max = (1 << 63) - 100
        with self.local_db.connect() as conn:
            conn.execute("update active_events set input_tokens = ?", (near_max,))
            conn.commit()
        with patch.object(dashboard_api, "load_pricing", return_value=self.pricing):
            big_usage = dashboard_api.load_unibase_usage(
                self.local_db_path, host="all", local_host_id="local-box", chart_range="30d"
            )
        self.assertEqual(big_usage["totals"]["input_tokens"], near_max + 200)

    def test_read_path_never_hashes_inbox_and_background_scheduler_ingests_replacements(self):
        import time

        self._add_event(self.local_db, "codex", "l1", "s1", "2026-07-16T12:00:00Z", input_tokens=100)
        self.local_db.rebuild_active_events()
        self._add_event(self.remote_db, "claude", "r1", "s2", "2026-07-16T12:05:00Z", input_tokens=200)
        self.remote_db.rebuild_active_events()

        inbox = self.local_db_path.parent / "inbox"
        snap_file = inbox / "peer.mm.sqlite"
        host_snapshots.export_host_snapshot(self.remote_db_path, snap_file, host_id="peer-bg", display_name="Peer BG")
        host_snapshots.sync_inbox_snapshots(self.local_db_path, local_host_id="local-box")

        # Synchronous read paths MUST NOT re-hash inbox files.
        with patch.object(
            host_snapshots, "_hash_inbox_file_nofollow", side_effect=AssertionError("Read path hashed inbox!")
        ), patch.object(dashboard_api, "load_pricing", return_value=self.pricing), patch.object(
            wrapped_usage, "load_pricing", return_value=self.pricing
        ):
            usage_all = dashboard_api.load_unibase_usage(self.local_db_path, host="all", local_host_id="local-box")
            usage_local = dashboard_api.load_unibase_usage(self.local_db_path, host="local", local_host_id="local-box")
            reqs = dashboard_api.load_requests(self.local_db_path, host="all", local_host_id="local-box")
            wrapped = wrapped_usage.load_wrapped_usage(
                self.local_db_path, year=2026, host="all", pricing=self.pricing, local_host_id="local-box"
            )
        self.assertEqual(usage_all["totals"]["input_tokens"], 300)
        self.assertEqual(usage_local["totals"]["input_tokens"], 100)
        self.assertEqual(reqs["total_top_level_rows"], 2)
        self.assertEqual(wrapped["opener"]["total_requests"], 2)

        # Background coalesced scheduler picks up a same-mtime/same-size replacement asynchronously.
        st_before = snap_file.stat()
        with sqlite3.connect(snap_file) as conn:
            conn.execute("update active_events set input_tokens = 250")
            conn.commit()
        os.utime(snap_file, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))

        host_snapshots.schedule_inbox_sync(self.local_db_path, local_host_id="local-box")
        deadline = time.monotonic() + 5.0
        updated_tokens = 0
        while time.monotonic() < deadline:
            with patch.object(dashboard_api, "load_pricing", return_value=self.pricing):
                refreshed = dashboard_api.load_unibase_usage(self.local_db_path, host="all", local_host_id="local-box")
            updated_tokens = refreshed["totals"]["input_tokens"]
            if updated_tokens == 350:
                break
            time.sleep(0.05)
        self.assertEqual(updated_tokens, 350)

    def test_targeted_attach_failure_falls_back_to_local_wrapped_cache_and_malformed_v2_tokens(self):
        import base64
        from http.server import ThreadingHTTPServer
        import threading
        from urllib.error import HTTPError
        from urllib.request import urlopen

        self._add_event(self.local_db, "codex", "l1", "s1", "2026-07-16T12:00:00Z", input_tokens=100)
        self.local_db.rebuild_active_events()

        # Warm Wrapped cache on host=local before any remotes exist.
        w_local_before = wrapped_usage.load_wrapped_usage(
            self.local_db_path, year=2026, host="local", pricing=self.pricing, local_host_id="local-box"
        )
        self.assertEqual([h["host_id"] for h in w_local_before["meta"]["hosts"]], ["local"])

        # Publish two remotes; verify Wrapped cache for host=local refreshes meta.hosts!
        self._add_event(self.remote_db, "claude", "r1", "s2", "2026-07-16T12:05:00Z", input_tokens=200)
        self.remote_db.rebuild_active_events()
        inbox = self.local_db_path.parent / "inbox"
        host_snapshots.export_host_snapshot(self.remote_db_path, inbox / "a.mm.sqlite", host_id="host-a", display_name="Host A")
        host_snapshots.export_host_snapshot(self.remote_db_path, inbox / "b.mm.sqlite", host_id="host-b", display_name="Host B")
        host_snapshots.sync_inbox_snapshots(self.local_db_path, local_host_id="local-box")

        w_local_after = wrapped_usage.load_wrapped_usage(
            self.local_db_path, year=2026, host="local", pricing=self.pricing, local_host_id="local-box"
        )
        self.assertEqual([h["host_id"] for h in w_local_after["meta"]["hosts"]], ["local", "host-a", "host-b"])

        # Corrupt host-a's cached snapshot file on disk so _read_host_current still lists it
        # while SQLite ATTACH fails when targeting host-a.
        remotes, _ = host_snapshots.list_remote_hosts(self.local_db_path, local_host_id="local-box", run_inbox_sync=False)
        rec_a = next(r for r in remotes if r.host_id == "host-a")
        rec_a.snapshot_path.chmod(0o600)
        rec_a.snapshot_path.write_bytes(b"corrupt non-sqlite bytes")
        with host_snapshots.open_federated_connection(
            self.local_db_path, host="host-a", local_host_id="local-box"
        ) as ctx:
            # Must fall back honestly to "local" (NOT "all" omitting healthy host-b!).
            self.assertEqual(ctx.host, "local")
            self.assertTrue(ctx.includes_local)
            self.assertEqual(ctx.attached_remotes, ())
            self.assertTrue(any(i["kind"] == "attach_failed" and i.get("host_id") == "host-a" for i in ctx.remote_issues))

        # Verify malformed v2: tokens in HTTP /api/requests return 400 (never 503).
        class Handler(dashboard_api.DashboardHandler):
            unibase_path = self.local_db_path
            db_path = self.root / "missing-state.sqlite"
            claude_projects_path = self.root / "missing-claude"
            opencode_db_path = self.root / "missing-opencode.db"
            zcode_db_path = self.root / "missing-zcode.sqlite"
            cliproxy_db_path = self.root / "missing-cliproxy.db"
            antigravity_dir_path = self.root / "missing-antigravity"
            sync_dirs = ()
            export_dir = None
            host_id = "local-box"
            host_name = "Local Box"

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        def make_v2(meta_obj, digest="0" * 20):
            enc = base64.urlsafe_b64encode(json.dumps(meta_obj).encode("utf-8")).decode("ascii").rstrip("=")
            return f"v2:{enc}:{digest}"

        malformed_tokens = [
            make_v2({"h": "local", "g": 1, "b": {"local": 1}, "v": [["only-one"]], "f": ["local", "all", None, None, False, "UTC", "none"]}),
            make_v2({"h": "local", "g": 1, "b": {"local": 1}, "v": [123], "f": ["local", "all", None, None, False, "UTC", "none"]}),
            make_v2({"h": "local", "g": 1, "b": {"local": 10**40}, "v": [], "f": ["local", "all", None, None, False, "UTC", "none"]}),
            make_v2({"h": "local", "g": 1, "b": {"local": True}, "v": [], "f": ["local", "all", None, None, False, "UTC", "none"]}),
            make_v2({"h": "local", "g": 1, "b": {"local": -5}, "v": [], "f": ["local", "all", None, None, False, "UTC", "none"]}),
            make_v2({"h": "local", "g": 1, "b": {"local": 1}, "v": [], "f": ["local", "all", None, None, False, "UTC", "none"]}, digest="not-a-digest"),
            make_v2({"h": "local", "g": 1, "b": {"local": 1}, "v": [], "f": ["local", "all", None, None, False, "UTC", "none"]}, digest="0" * 64),
            make_v2({"h": "local", "g": 1, "b": {"local": 1}, "v": [], "f": ["local", "all", None, None, False, "UTC", "none"]}, digest="A" * 20),
            make_v2({"h": "local", "g": 1, "b": {"local": 1}, "v": [], "f": ["local", "all", "bad-ts", None, False, "UTC", "none"]}),
            make_v2({"h": "local", "g": 1, "b": {"local": 1}, "v": [], "f": ["local", "all", True, None, False, "UTC", "none"]}),
            make_v2({"h": "local", "g": 1, "b": {"local": 1}, "v": [], "f": ["local", "all", None, None, "false", "UTC", "none"]}),
            make_v2({"h": "local", "g": 1, "b": {"local": 1}, "v": [], "f": [123, "all", None, None, False, "UTC", "none"]}),
            f"1:{10**40}:{'0' * 20}",
            "1:1:not-a-digest",
        ]
        with patch.object(dashboard_api, "load_pricing", return_value=self.pricing):
            for tok in malformed_tokens:
                with self.assertRaises(HTTPError) as ctx_err:
                    urlopen(f"http://127.0.0.1:{port}/api/requests?host=local&snapshot={tok}")
                self.assertEqual(ctx_err.exception.code, 400, f"Expected 400 for malformed token {tok}")
                ctx_err.exception.close()

            # Well-formed token with valid 20-char hex digest and wrong host returns 409 (not 400).
            stale_tok = make_v2({
                "h": "host-b", "g": 1, "b": {"host-b": 1}, "v": [["host-b", "v1"]],
                "f": ["host-b", "all", None, None, False, "UTC", "none"],
            })
            with self.assertRaises(HTTPError) as ctx_err:
                urlopen(f"http://127.0.0.1:{port}/api/requests?host=local&snapshot={stale_tok}")
            self.assertEqual(ctx_err.exception.code, 409)
            ctx_err.exception.close()

            # A server-issued v2 token for a pre-1970 custom range (negative Unix timestamp) must be accepted.
            with urlopen(f"http://127.0.0.1:{port}/api/requests?host=local&range=custom&start=1969-12-30&end=1969-12-31") as resp:
                first_page = json.loads(resp.read().decode("utf-8"))
            pre1970_tok = first_page["snapshot"]
            with urlopen(f"http://127.0.0.1:{port}/api/requests?host=local&range=custom&start=1969-12-30&end=1969-12-31&snapshot={pre1970_tok}") as resp:
                self.assertEqual(resp.status, 200)
                second_page = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(second_page["snapshot"], pre1970_tok)

    def test_inbox_scan_pending_reflects_initial_background_scan_lifecycle(self):
        import threading

        host_snapshots.reset_inbox_cache()
        self.assertFalse(host_snapshots.is_inbox_scan_pending(self.local_db_path))

        entered = threading.Event()
        release = threading.Event()
        orig_sync = host_snapshots.sync_inbox_snapshots

        def blocked_sync(*args, **kwargs):
            entered.set()
            release.wait(timeout=5.0)
            return orig_sync(*args, **kwargs)

        with patch.object(host_snapshots, "sync_inbox_snapshots", side_effect=blocked_sync):
            self.assertTrue(host_snapshots.schedule_inbox_sync(self.local_db_path, local_host_id="local-box"))
            self.assertTrue(entered.wait(timeout=5.0))
            self.assertTrue(host_snapshots.is_inbox_scan_pending(self.local_db_path))

            # Even if the scan finishes while open_federated_connection is in flight,
            # sampling inbox_scan_pending beforehand preserves True so cold-start bookmarks stay intact.
            orig_open = dashboard_api.open_federated_connection

            def open_and_finish_scan(*args, **kwargs):
                release.set()
                deadline_inner = time.monotonic() + 5.0
                while host_snapshots.is_inbox_scan_pending(self.local_db_path) and time.monotonic() < deadline_inner:
                    time.sleep(0.01)
                return orig_open(*args, **kwargs)

            import time
            with (
                patch.object(dashboard_api, "open_federated_connection", side_effect=open_and_finish_scan),
                patch.object(dashboard_api, "load_pricing", return_value=self.pricing),
            ):
                usage = dashboard_api.load_unibase_usage(self.local_db_path, host="peer-1", pricing=self.pricing)
            self.assertTrue(usage["inbox_scan_pending"])

        # After the scan has completed, subsequent reads see inbox_scan_pending=False.
        self.assertFalse(host_snapshots.is_inbox_scan_pending(self.local_db_path))


if __name__ == "__main__":
    unittest.main()
