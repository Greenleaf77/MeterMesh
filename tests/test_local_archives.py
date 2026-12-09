"""Archive regression tests using only isolated, synthetic provider data."""

import datetime as dt
import hashlib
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
import urllib.error
import urllib.request
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import dashboard_api
import local_archives
from antigravity_usage import import_antigravity_source
from codex_usage import import_codex_source
from host_snapshots import export_host_snapshot, resolve_local_host_id, validate_snapshot_file
from local_archives import ArchiveError, LocalArchives
from test_codex_usage import session_meta, token, usage, write_rows, write_state
from test_zcode_usage import LEDGER_SCHEMA
from unibase import SCHEMA_VERSION, DiscoveredSource, Unibase, advisory_unibase_write_lock, event_payload_hash, stable_id
from usage_history import freeze_estimates
from wrapped_usage import load_wrapped_usage


def event(key="request-1", **changes):
    timestamp = changes.get("timestamp_utc", "2025-01-01T00:00:00Z")
    return {
        "provider": "opencode", "event_key": key, "stream_key": "stream-1",
        "timestamp_utc": timestamp, "occurred_at": int(dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp()),
        "model": "openai/gpt-5.5", "native_provider_id": "openai",
        "semantics": "opencode_recorded", "classification": "usage_update",
        "input_tokens": 100, "output_tokens": 5, "cache_read_tokens": 0,
        "cache_write_tokens": 0, "reasoning_tokens": 0,
        "cost_usd": None, "cost_kind": "unavailable", **changes,
    }


class ArchiveTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = Unibase(self.root / "unibase.sqlite3")
        resolve_local_host_id(self.db.path, cli_value="archive-host", require_persist=True, bind_explicit=True)
        self.archives = LocalArchives(self.db, host_id="archive-host")
        for mock in (
            patch.object(dashboard_api, "_freeze_unpriced_history", return_value=0),
            patch.object(dashboard_api, "urlopen", side_effect=AssertionError("Archive tests must be offline")),
            patch.dict(os.environ, {"METERMESH_FREEZE_ESTIMATES": ""}),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def source(self, source_id="raw", kind="live", priority=1000, provider="opencode", date=None):
        self.db.register_source(DiscoveredSource(
            source_id, provider, kind, self.root / source_id, source_id, source_id,
            True, priority, None, date, "ready",
        ))
        return self.db.upsert_source_file(
            source_id, "fixture", "fixture", size=0, mtime_ns=0, scan_generation=1,
        )


class ArchiveHttpTests(ArchiveTestCase):
    def setUp(self):
        super().setUp()
        self.raw = self.root / "codex" / "sessions" / "rollout-00000000-0000-0000-0000-000000000001.jsonl"
        write_rows(self.raw, [session_meta("session-1"), token("2025-01-01T00:00:00Z", usage(50))])
        self.state = self.raw.parent.parent / "state_5.sqlite"
        write_state(self.state, [("1", str(self.raw), "gpt-test")])
        self.db.register_source(DiscoveredSource(
            "codex-live", "codex", "live", self.state.parent, "live", "Live Codex",
            True, 1000, None, None, "ready",
        ))
        import_codex_source(self.db, self.db.sources("codex")[0], state_path=self.state, require_state_inventory=True)

        class Handler(dashboard_api.DashboardHandler):
            unibase_path = self.db.path
            db_path = self.state
            claude_projects_path = self.root / "claude" / "projects"
            opencode_db_path = self.root / "opencode" / "opencode.db"
            antigravity_dir_path = self.root / "antigravity"
            zcode_db_path = self.root / "zcode" / "db.sqlite"
            cliproxy_db_path = self.root / "cliproxy" / "app.db"
            host_id = "archive-host"

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.origin = f"http://127.0.0.1:{server.server_port}"

    def request(self, route, body=None, *, method=None, origin=None, content_type="application/json", fetch_site=None):
        data = body if isinstance(body, bytes) else None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.origin + route, data=data, method=method)
        if data is not None:
            request.add_header("Content-Type", content_type)
        if origin is not None:
            request.add_header("Origin", origin)
        if fetch_site is not None:
            request.add_header("Sec-Fetch-Site", fetch_site)
        try:
            response = urllib.request.urlopen(request, timeout=3)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            self.assertEqual(response.headers.get_content_type(), "application/json")
            text = response.read().decode()
            self.assertNotIn(str(self.root), text)
            self.assertNotIn(self.raw.name, text)
            return response.status, json.loads(text)

    def create(self, body=None):
        status, response = self.request("/api/archives/create", body, method="POST", origin=self.origin)
        self.assertEqual(status, 202, response)
        operation = response["operation"]
        self.assertEqual((operation["kind"], operation["state"]), ("archive_create", "queued"))
        return operation["operation_id"]

    def wait_for_operation(self, operation_id):
        until = time.monotonic() + 5
        while time.monotonic() < until:
            status, payload = self.request(f"/api/unibase/status?host=local&operation_id={operation_id}")
            self.assertEqual(status, 200, payload)
            operation = payload["operation"]
            if operation["state"] in {"succeeded", "failed"}:
                return operation
            time.sleep(0.02)
        self.fail("Archive operation did not finish")

    def test_http_archive_lifecycle_and_data_health_after_removing_raw_rollout(self):
        status, initial = self.request("/api/archives")
        self.assertEqual(status, 200, initial)
        self.assertEqual((initial["total_count"], initial["archives"], initial["archive_only_events"]), (0, [], 0))
        operation = self.wait_for_operation(self.create({"before": "2025-01-02"}))
        self.assertEqual(operation["state"], "succeeded", operation)
        result = operation["result"]
        self.assertEqual(result["restored_events"], 1)
        self.assertEqual(result["full_projection_events"], 1)
        self.assertEqual(result["file_verified_for_retirement"], 1)
        self.assertGreater(result["byte_size"], 0)
        self.assertNotIn("path", result)
        target = {"archive_id": result["archive_id"]}

        status, inventory = self.request("/api/archives")
        self.assertEqual(status, 200)
        self.assertEqual((inventory["total_count"], inventory["enabled_count"], inventory["archive_only_events"]), (1, 1, 0))
        original, = inventory["archives"]
        self.assertEqual(original["codex_covered_file_count"], 1)
        self.assertEqual(inventory["total_bytes"], original["byte_size"])
        self.assertIn("usage statistics", inventory["usage_scope"])
        self.assertNotIn("path", original)
        self.assertNotIn("sha256", original)

        status, checked = self.request("/api/archives/verify", target)
        self.assertEqual(status, 200, checked)
        self.assertEqual(checked["verified_at"], original["verified_at"])
        self.assertGreater(checked["integrity_verified_at"], original["integrity_verified_at"])
        self.assertEqual(checked["verification"], "events_verified")
        self.assertEqual(self.request("/api/archives/delete", target)[0], 400)
        status, retired = self.request("/api/archives/retire-codex", target)
        self.assertEqual(status, 200, retired)
        self.assertEqual(retired["retired_codex_files"], 1)
        self.assertNotIn("fingerprints", retired)
        self.assertTrue(self.raw.exists())

        self.raw.unlink()
        operation_id = self.db.create_operation("reset")
        dashboard_api.reset_worker(self.db.path, operation_id, codex_state_db=self.state, host_id="archive-host")
        self.assertEqual(self.db.operation_status(operation_id)["operation"]["state"], "succeeded")
        status, usage_payload = self.request("/api/usage?provider=codex&host=local&include_diagnostics=1")
        self.assertEqual(status, 200, usage_payload)
        diagnostics = usage_payload["diagnostics"]
        health = diagnostics["local_archives"]
        self.assertEqual((health["enabled_count"], health["archive_only_events"], health["retired_codex_count"]), (1, 1, 1))
        self.assertEqual(health["error_count"], 0)
        self.assertTrue(health["last_verified_at"])
        self.assertFalse(any(row["kind"] == "local_archive" for row in diagnostics["sources"]))
        self.assertEqual(self.request("/api/archives")[1]["archive_only_events"], 1)

        status, settings = self.request("/api/settings")
        self.assertEqual(status, 200)
        self.assertEqual(settings["local_archives"]["total_count"], 1)
        sources = [{"source_id": row["source_id"], "enabled": row["enabled"]}
                   for rows in settings["sources"].values() for row in rows]
        self.assertFalse(any(row["kind"] == "local_archive" for row in settings["sources"]["codex"]))
        settings_update = {key: settings[key] for key in ("revision", "merge_models_across_providers", "non_working_weekdays")}
        self.assertEqual(self.request("/api/settings", {**settings_update, "sources": sources, "models": []})[0], 200)

        status, disabled = self.request("/api/archives/toggle", {**target, "enabled": False})
        self.assertEqual(status, 200, disabled)
        self.assertFalse(disabled["enabled"])
        self.assertEqual(disabled["retired_files_without_coverage"], 1)
        self.assertEqual(self.request("/api/archives/toggle", {**target, "enabled": True})[0], 200)
        self.assertEqual(self.request("/api/archives/toggle", {**target, "enabled": False})[0], 200)
        self.assertEqual(self.request("/api/archives/delete", target), (200, {**target, "deleted": True}))
        self.assertEqual(self.request("/api/archives")[1]["archives"], [])

    def test_rejects_invalid_payloads_before_creating_an_operation(self):
        for bad_date in ("2025-1-2", "20250102", "2025-02-29", "2025-01-01T00:00:00Z", "", None, 20250102):
            with self.subTest(before=bad_date):
                self.assertEqual(self.request("/api/archives/create", {"before": bad_date})[0], 400)
        self.assertEqual(self.request("/api/archives/create", b'{"before":')[0], 400)
        self.assertEqual(self.request("/api/archives/create", {"extra": 1})[0], 400)
        self.assertEqual(self.request("/api/archives/verify", {"archive_id": str(self.raw)})[0], 400)
        self.assertEqual(self.request("/api/archives/toggle", {
            "archive_id": "00000000-0000-4000-8000-000000000001", "enabled": 1,
        })[0], 400)
        self.assertIsNone(self.db.operation_status()["operation"])

    def test_rejects_cross_origin_and_form_submissions(self):
        for method in ("GET", "POST"):
            url = "/api/archives" if method == "GET" else "/api/archives/create"
            body = None if method == "GET" else {}
            with self.subTest(method=method):
                self.assertEqual(self.request(url, body, method=method, origin="https://example.test")[0], 403)
                self.assertEqual(self.request(url, body, method=method, fetch_site="cross-site")[0], 403)
        self.assertEqual(self.request("/api/archives/create", {}, content_type="text/plain")[0], 400)
        self.assertIsNone(self.db.operation_status()["operation"])

    def test_busy_inventory_and_conflicting_writes_during_create(self):
        locked = threading.Event()
        release = threading.Event()
        original = local_archives._build_archive

        def delayed_build(*args, **kwargs):
            locked.set()
            if not release.wait(5):
                raise AssertionError("Test did not release archive worker")
            return original(*args, **kwargs)

        with patch.object(local_archives, "_build_archive", side_effect=delayed_build):
            operation_id = self.create()
            try:
                self.assertTrue(locked.wait(3))
                status, busy = self.request("/api/archives")
                self.assertEqual(status, 200)
                self.assertTrue(busy["busy"])
                self.assertEqual(busy["active_operation"]["operation_id"], operation_id)
                self.assertEqual(self.request("/api/archives/create", {})[0], 409)
                self.assertEqual(self.request("/api/archives/verify", {"archive_id": "00000000-0000-4000-8000-000000000001"})[0], 409)
            finally:
                release.set()
                operation = self.wait_for_operation(operation_id)
        self.assertEqual(operation["state"], "succeeded", operation)
        reset_id = self.db.create_operation("reset")
        self.assertEqual(self.request("/api/archives")[1]["active_operation"]["operation_id"], reset_id)
        self.assertEqual(self.request("/api/archives/create", {})[0], 409)
        self.db.update_operation(reset_id, state="failed", error="fixture")

    def test_catalog_failure_stays_visible_in_data_health_and_hides_raw_paths(self):
        archive = self.wait_for_operation(self.create())["result"]
        root = self.db.path.parent / "archives"
        (root / f"{archive['archive_id']}.mmarchive.sqlite").unlink()
        status, inventory = self.request("/api/archives")
        self.assertEqual(status, 200)
        self.assertTrue(inventory["archives"][0]["error"])
        status, result = self.request("/api/archives/verify", {"archive_id": archive["archive_id"]})
        self.assertEqual(status, 400, result)
        (root / "catalog.json").write_text(f"broken catalog {self.raw}")
        self.assertEqual(self.request("/api/archives")[0], 400)
        status, payload = self.request("/api/usage?host=local&include_diagnostics=1")
        self.assertEqual(status, 200)
        self.assertEqual(payload["diagnostics"]["local_archives"]["error_count"], 1)
        self.assertTrue(payload["diagnostics"]["local_archives"]["error"])

    def test_inventory_and_create_conflict_with_untracked_maintenance(self):
        with advisory_unibase_write_lock(self.db.path):
            status, payload = self.request("/api/archives")
            self.assertEqual(status, 200, payload)
            self.assertTrue(payload["busy"])
            self.assertIsNone(payload["active_operation"])
            self.assertEqual(self.request("/api/archives/create", {})[0], 409)

    def test_verify_updates_last_verified_at_and_inventory_is_atomic(self):
        archive = self.wait_for_operation(self.create())["result"]
        archive_id = archive["archive_id"]
        status, before = self.request("/api/archives")
        self.assertEqual(status, 200)
        self.assertEqual(before["enabled_count"], 1)
        self.assertTrue(before["archives"][0]["enabled"])
        old_verified = before["last_verified_at"]
        # Run Verify and confirm Data Health / summary last_verified_at reflects integrity_verified_at.
        status, verified = self.request("/api/archives/verify", {"archive_id": archive_id})
        self.assertEqual(status, 200, verified)
        status, after = self.request("/api/archives")
        self.assertEqual(status, 200)
        self.assertEqual(after["last_verified_at"], verified["integrity_verified_at"])
        self.assertGreaterEqual(after["last_verified_at"], old_verified)
        # Summary on a pre-v17 read-only DB (missing meta table) must not crash Data Health.
        pre_v17 = self.root / "pre-v17.sqlite3"
        shutil.copyfile(self.db.path, pre_v17)
        with closing(sqlite3.connect(pre_v17)) as conn, conn:
            conn.execute("drop table meta")
        summary = LocalArchives(Unibase(pre_v17, migrate=False)).summary()
        self.assertEqual(summary["error_count"], 0)


class CanonicalPayloadTests(ArchiveTestCase):
    def test_sqlite_round_trip_and_legacy_hash_for_complete_success(self):
        complete = event()
        keys = ("stream_key", "timestamp_utc", "model", "native_provider_id", "semantics", "classification",
                "input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens", "reasoning_tokens",
                "cost_usd", "cost_kind")
        legacy = json.dumps({key: complete[key] for key in keys}, sort_keys=True, separators=(",", ":"))
        self.assertEqual(event_payload_hash(complete), hashlib.sha256(legacy.encode()).hexdigest())
        incomplete = event(cost_usd=0, cost_kind="recorded")
        del incomplete["reasoning_tokens"]
        self.db.add_event("raw", self.source(), incomplete, 1)
        with self.db.connect(readonly=True) as conn:
            row = conn.execute("select * from event_variants").fetchone()
        self.assertEqual(row["payload_hash"], event_payload_hash(row))
        self.assertEqual(row["payload_hash"], event_payload_hash(event(cost_usd=0.0, cost_kind="recorded")))

    def test_failed_is_part_of_hash_and_active_projection(self):
        self.assertNotEqual(event_payload_hash(event()), event_payload_hash(event(failed=1)))
        self.db.add_event("raw", self.source(), event(failed=True), 1)
        self.db.rebuild_active_events()
        self.assertEqual(self.db.active_event_rows()[0]["failed"], 1)

    def test_v15_to_v17_repairs_and_merges_hashes_and_provenance(self):
        source_file = self.source("backup", "normalized_backup", 500)
        complete = event(cost_usd=0, cost_kind="recorded")
        canonical_id = self.db.add_event("backup", source_file, complete, 1)
        canonical_hash = event_payload_hash(complete)
        self.db.rebuild_active_events()
        with self.db.connect() as conn:
            row = dict(conn.execute("select * from event_variants").fetchone())
            row.pop("event_variant_id")
            row["payload_hash"] = old_hash = "legacy-integer-zero"
            cols = ", ".join(row)
            old_id = conn.execute(
                f"insert into event_variants({cols}) values ({', '.join(':' + key for key in row)})", row,
            ).lastrowid
            conn.execute("alter table event_occurrences drop column origin_priority")
            conn.execute("insert into event_occurrences values (?, 'backup', ?, 5)", (old_id, source_file))
            conn.execute("insert into estimate_tariffs values(1, 'openai/gpt-5.5', 'fixture', '2025-01-01T00:00:00Z', 1, 0, 0, 0, 0)")
            conn.execute("insert into frozen_estimates values('opencode', 'request-1', ?, 1, 0.1)", (old_hash,))
            conn.execute("update canonical_events set selected_variant_id = ?", (old_id,))
            conn.execute("update active_events set event_variant_id = ?", (old_id,))
            conn.execute("delete from meta where key = 'archive_catalog_revision'")
            conn.execute("create index fixture_source_priority on sources(priority)")
            conn.execute("pragma user_version = 15")
        migrated = Unibase(self.db.path)
        with migrated.connect(readonly=True) as conn:
            self.assertEqual(conn.execute("pragma user_version").fetchone()[0], SCHEMA_VERSION)
            self.assertEqual(conn.execute("select count(*) from event_variants").fetchone()[0], 1)
            self.assertEqual(tuple(conn.execute("select event_variant_id, scan_generation, origin_priority from event_occurrences").fetchone()),
                             (canonical_id, 5, 500))
            self.assertEqual(conn.execute("select event_variant_id from active_events").fetchone()[0], canonical_id)
            self.assertEqual(conn.execute("select payload_hash from frozen_estimates").fetchone()[0], canonical_hash)
            self.assertEqual(conn.execute("select value from meta where key = 'archive_catalog_revision'").fetchone()[0], "0")
            self.assertIsNotNone(conn.execute("select 1 from sqlite_schema where name = 'fixture_source_priority'").fetchone())
            self.assertEqual(conn.execute("pragma foreign_key_check").fetchall(), [])

    def test_archive_export_repairs_hashes_even_on_current_schema(self):
        self.source_file = self.source()
        self.db.add_event("raw", self.source_file, event(), 1)
        self.db.rebuild_active_events()
        with self.db.connect() as conn:
            conn.execute("update event_variants set payload_hash = 'old-hash'")
        self.archives.create()
        with self.db.connect(readonly=True) as conn:
            self.assertEqual(conn.execute("select payload_hash from event_variants").fetchone()[0], event_payload_hash(event()))


class ArchiveLifecycleTests(ArchiveTestCase):
    def test_raw_and_inherited_priority_and_exact_supersession(self):
        live = self.source("live")
        backup_v = self.source("backup-v", "normalized_backup", 500, date="2025-01-01")
        backup_w = self.source("backup-w", "normalized_backup", 500, date="2025-01-02")
        low = self.source("legacy", "legacy_backup", 400, date="2025-01-03")
        self.db.add_event("live", live, event(), 1)
        self.db.add_event("backup-v", backup_v, event(), 1)
        self.db.add_event("backup-w", backup_w, event(input_tokens=10), 1)
        self.db.add_event("legacy", low, event("legacy-only", input_tokens=40), 1)
        self.db.add_event("backup-v", backup_v, event("backup-only", input_tokens=50), 1)
        self.db.rebuild_active_events()
        archive_a = self.archives.create()["archive_id"]
        self.db.clear_source_file_occurrences(live)
        self.db.rebuild_active_events()
        self.assertEqual(next(row for row in self.db.active_event_rows() if row["event_key"] == "request-1")["input_tokens"], 100)
        row, = self.archives.list()
        self.assertEqual(row["unique_event_count"], 0)
        self.assertFalse(row["superseded"])
        archive_b = self.archives.create()
        self.assertIn(archive_a, archive_b["supersedes_after_simulated_deletion"])
        self.archives.set_enabled(archive_a, False)
        self.archives.delete(archive_a)
        archive_c = self.archives.create()
        for result in (archive_b, archive_c):
            with closing(sqlite3.connect(result["path"])) as conn:
                self.assertEqual(dict(conn.execute("select event_key, origin_priority from archived_variants")),
                                 {"request-1": 1000, "backup-only": 500, "legacy-only": 400})
        self.db.add_event("live", live, event(input_tokens=120), 8)
        self.db.add_event("backup-v", backup_v, event("backup-only", input_tokens=80), 8)
        self.db.rebuild_active_events()
        self.assertEqual({row["event_key"]: row["input_tokens"] for row in self.db.active_event_rows()},
                         {"request-1": 120, "backup-only": 80, "legacy-only": 40})
        with self.db.connect(readonly=True) as conn:
            self.assertEqual(conn.execute("""
                select count(*) from event_occurrences o join sources s using(source_id)
                where s.kind = 'local_archive' and o.source_file_id is null
            """).fetchone()[0], 0)

    def test_partial_snapshot_keeps_fingerprint_on_a_when_current_key_moved_after_cutoff(self):
        root = self.root / "anti"
        transcript = root / "brain/session/.system_generated/logs/transcript.jsonl"
        self.source("anti", provider="antigravity")
        source, = self.db.sources()
        write_rows(transcript, [{"step_index": 1, "created_at": "2025-01-01T00:00:00Z", "input_tokens": 100}])
        import_antigravity_source(self.db, source, extra_roots=())
        archive_a = self.archives.create()
        self.assertEqual(archive_a["file_verified_for_retirement"], 1)
        write_rows(transcript, [
            {"step_index": 1, "created_at": "2025-01-04T00:00:00Z", "input_tokens": 100},
            {"step_index": 2, "created_at": "2025-01-01T00:00:00Z", "input_tokens": 20},
        ])
        import_antigravity_source(self.db, source, extra_roots=(), force_full_scan=True)
        archive_b = self.archives.create("2025-01-02")
        self.assertEqual(archive_b["restored_events"], 1)
        self.assertEqual(archive_b["full_projection_events"], 2)
        self.assertEqual(archive_b["file_verified_for_retirement"], 0)
        with closing(sqlite3.connect(archive_b["path"])) as conn:
            self.assertEqual(conn.execute("select count(*) from archived_covered_files").fetchone()[0], 0)
        with closing(sqlite3.connect(archive_a["path"])) as conn:
            self.assertEqual(conn.execute("select count(*) from archived_covered_files").fetchone()[0], 1)

    def test_full_restore_scope_catches_mutation_outside_cutoff(self):
        early = self.source("early")
        late = self.source("late")
        self.db.add_event("early", early, event(), 1)
        self.db.add_event("late", late, event("after-cutoff", timestamp_utc="2025-01-03T00:00:00Z"), 1)
        self.db.rebuild_active_events()
        # Inject deletion of a file outside the verified scope after the pure
        # comparison has passed. The complete projection must still be checked.
        remove_files = local_archives._remove_files
        with (
            patch.object(local_archives, "_verified_raw_files", return_value=({early: ("opencode", "sha256", "0" * 64, "", 1, 1, 1)}, 0)),
            patch.object(local_archives, "_remove_files", side_effect=lambda db, _: remove_files(db, {early, late})),
        ):
            with self.assertRaisesRegex(ArchiveError, "Full projection after simulated deletion.*after-cutoff"):
                self.archives.create("2025-01-02")
        self.assertEqual(self.db.active_event_count(), 2)
        orphan, = self.archives.list()
        self.assertEqual(orphan["verification"], "recoverable_orphan")
        self.assertFalse(orphan["enabled"])

    def test_resync_recovers_crash_after_catalog_write_and_startup_remounts(self):
        self.source_file = self.source()
        self.db.add_event("raw", self.source_file, event(), 1)
        self.db.rebuild_active_events()
        apply_projection = local_archives._sync_projection

        def interrupt_live(target, *args):
            if target.path == self.db.path:
                raise RuntimeError("Injected post-catalog crash")
            return apply_projection(target, *args)

        with patch.object(local_archives, "_sync_projection", side_effect=interrupt_live):
            with self.assertRaisesRegex(RuntimeError, "post-catalog crash"):
                self.archives.create()
        with self.db.connect() as conn:
            conn.execute("delete from sources where source_id = 'raw'")
        operation = self.db.create_operation("resync")
        dashboard_api.resync_worker(self.db.path, operation)
        self.assertEqual(self.db.operation_status(operation)["operation"]["state"], "succeeded")
        archive_source, = self.db.sources()
        self.assertEqual(archive_source["kind"], "local_archive")
        self.assertEqual(self.db.active_event_count(), 1)
        with self.db.connect() as conn:
            conn.execute("delete from sources where source_id = ?", (archive_source["source_id"],))
        dashboard_api.bootstrap_unibase(
            self.db.path, self.root / "codex/state_5.sqlite", self.root / "claude/projects",
            self.root / "opencode/opencode.db", antigravity_root=self.root / "antigravity",
            zcode_live_db=self.root / "zcode/db.sqlite", cliproxy_live_db=self.root / "cliproxy/app.db",
        )
        with self.db.connect(readonly=True) as conn:
            self.assertEqual(conn.execute("select count(*) from event_occurrences").fetchone()[0], 1)
        self.assertEqual(self.db.active_event_count(), 1)

    def test_cli_import_verifies_same_host_and_recovers_published_orphan(self):
        self.source_file = self.source()
        self.db.add_event("raw", self.source_file, event(), 1)
        self.db.rebuild_active_events()
        created = self.archives.create()
        original_bytes = Path(created["path"]).read_bytes()
        # Use a separate local catalog and DB with the explicitly adopted identity.
        other = self.root / "other"
        other.mkdir()
        other_db = other / "unibase.sqlite3"

        def cli(*args):
            result = subprocess.run(
                [sys.executable, str(Path(dashboard_api.__file__)), "archive", *args,
                 "--unibase-db", str(other_db), "--host-id", "archive-host"],
                cwd=other, capture_output=True, text=True, check=True,
            )
            return json.loads(result.stdout)

        empty = cli("create", "--before", "2025-01-02")
        self.assertEqual(empty["restored_events"], 0)
        self.assertEqual(cli("retire-codex", empty["archive_id"])["retired_codex_files"], 0)
        cli("disable", empty["archive_id"])
        cli("delete", empty["archive_id"])
        imported = cli("import", created["path"])
        self.assertFalse(imported["enabled"])
        self.assertEqual(cli("verify", created["archive_id"])["variant_count"], 1)
        self.assertTrue(cli("enable", created["archive_id"])["enabled"])
        self.assertEqual(Unibase(other_db).active_event_count(), 1)
        self.assertEqual(cli("list")[0]["unique_event_count"], 1)
        cli("disable", created["archive_id"])
        self.assertTrue(cli("delete", created["archive_id"])["deleted"])
        self.assertEqual(cli("list"), [])
        self.assertEqual(Path(created["path"]).read_bytes(), original_bytes)


class CodexArchiveTests(ArchiveTestCase):
    def setUp(self):
        super().setUp()
        self.codex = self.root / "codex"
        self.state = self.codex / "state_5.sqlite"
        self.archives.codex_state_db = self.state
        self.db.register_source(DiscoveredSource(
            "codex-live", "codex", "live", self.codex, "live", "Codex",
            True, 1000, None, None, "ready",
        ))
        self.pricing = {"models": {}, "fallback": {}, "source": "fixture", "url": "", "loaded_at": "now", "error": None}

    def rollout(self, n, *records):
        path = self.codex / "sessions" / f"rollout-00000000-0000-0000-0000-{n:012}.jsonl"
        write_rows(path, [session_meta(f"session-{n}"), *records])
        return path

    def index(self, paths):
        write_state(self.state, [(str(n), str(path), "gpt-test") for n, path in enumerate(paths)])
        self.scan()

    def scan(self):
        source, = (row for row in self.db.sources("codex") if row["kind"] == "live")
        import_codex_source(self.db, source, state_path=self.state, require_state_inventory=True)

    def reset(self):
        operation = self.db.create_operation("reset")
        dashboard_api.reset_worker(self.db.path, operation, codex_state_db=self.state, host_id="archive-host")
        return self.db.operation_status(operation)["operation"]

    def stats(self):
        dashboard = dashboard_api.load_unibase_usage(self.db.path, chart_range="all", pricing=self.pricing, host="local")
        with patch.object(dashboard_api, "load_pricing", return_value=self.pricing):
            requests = dashboard_api.load_requests(self.db.path, host="local")
        wrapped = load_wrapped_usage(self.db.path, 2025, pricing=self.pricing, host="local")
        with self.db.connect(readonly=True) as conn:
            projection = [tuple(row) for row in local_archives._projection(conn)]
        return dashboard["totals"], dashboard["models"], requests["items"], {
            key: value for key, value in wrapped.items() if key != "meta"
        }, projection

    def test_selective_delete_reset_preserves_views_time_scope_and_late_frozen_estimates(self):
        early = self.rollout(1, token("2025-01-01T00:00:00Z", usage(100, output=5)))
        partial = self.rollout(
            2, token("2025-01-02T01:00:00Z", usage(10, output=4)),
            token("2025-01-03T02:00:00Z", usage(11, output=4)),
        )
        late = self.rollout(3, token("2025-01-04T00:00:00Z", usage(15, output=7)))
        self.index([early, partial, late])
        rates = (0.0001, 0.0, 0.0, 0.0002, 0.0)
        # One of the frozen costs is deliberately added after the archive was published.
        freeze_estimates(self.db, lambda _model, timestamp: (rates, "fixture") if "T01:" in timestamp else None)
        result = self.archives.create("2025-01-03")
        self.assertEqual((result["restored_events"], result["full_projection_events"]), (2, 4))
        self.assertEqual((result["file_verified_for_retirement"], result["excluded_live_files"]), (1, 2))
        self.assertEqual(self.archives.retire_codex(result["archive_id"])["retired_codex_files"], 1)
        self.assertTrue(early.exists())
        freeze_estimates(self.db, lambda _model, _timestamp: (rates, "late fixture"))
        before = self.stats()
        contents = early.read_bytes()
        early.unlink()
        reset = self.reset()
        self.assertEqual(reset["state"], "succeeded", reset)
        self.assertEqual(self.stats(), before)
        self.assertEqual(self.db.active_event_count(), 4)
        exported = self.root / "combined.mm.sqlite"
        export_host_snapshot(self.db.path, exported, host_id="archive-host")
        self.assertEqual(validate_snapshot_file(exported)["event_count"], 4)
        with closing(sqlite3.connect(exported)) as conn:
            self.assertEqual(tuple(conn.execute("select sum(input_tokens), count(distinct event_key) from active_events").fetchone()),
                             (136, 4))
        early.write_bytes(contents)
        self.scan()
        self.assertEqual(self.stats(), before)

    def test_strict_reset_requires_retirement_and_working_state_inventory(self):
        raw = self.rollout(1, token("2025-01-01T00:00:00Z", usage(50)))
        self.index([raw])
        archived = self.archives.create()
        contents = raw.read_bytes()
        raw.unlink()
        result = self.reset()
        self.assertEqual(result["state"], "failed")
        self.assertIn("state inventory", result["error"])
        self.assertEqual(self.db.active_event_count(), 1)
        raw.write_bytes(contents)
        self.assertEqual(self.archives.retire_codex(archived["archive_id"])["retired_codex_files"], 1)
        raw.unlink()
        self.assertEqual(self.reset()["state"], "succeeded")
        self.state.write_bytes(b"broken SQLite")
        self.assertEqual(self.reset()["state"], "failed")
        self.state.unlink()
        self.assertEqual(self.reset()["state"], "failed")
        self.codex.rename(self.root / "unavailable")
        self.assertEqual(self.reset()["state"], "failed")
        self.assertEqual(self.db.active_event_count(), 1)

    def test_retired_fingerprint_prevents_false_superseded_and_is_inherited(self):
        raw = self.rollout(1, token("2025-01-01T00:00:00Z", usage(50)))
        self.index([raw])
        archive_a = self.archives.create()["archive_id"]
        self.archives.retire_codex(archive_a)
        row, = self.archives.list()
        self.assertEqual(row["unique_event_count"], 0)
        self.assertFalse(row["superseded"])
        raw.unlink()
        self.assertEqual(self.reset()["state"], "succeeded")
        archive_b = self.archives.create()
        self.assertEqual(archive_b["file_verified_for_retirement"], 0)
        self.assertIn(archive_a, archive_b["supersedes_after_simulated_deletion"])
        with closing(sqlite3.connect(archive_b["path"])) as conn:
            self.assertEqual(conn.execute("select count(*) from archived_covered_files").fetchone()[0], 1)
        self.assertTrue(next(row for row in self.archives.list() if row["archive_id"] == archive_a)["superseded"])
        self.archives.set_enabled(archive_a, False)
        self.archives.delete(archive_a)
        self.assertEqual(self.reset()["state"], "succeeded")
        self.assertEqual(self.db.active_event_count(), 1)

    def test_retired_codex_rollout_revoked_when_modified_and_reindexed(self):
        # P0 regression: modifying a previously retired rollout and re-indexing it must revoke
        # the old retirement so deleting the modified rollout cannot silently drop the new event on Reset.
        rollout_a = self.rollout(1, token("2025-01-01T00:01:00Z", usage(100, output=20)))
        self.index([rollout_a])
        archived = self.archives.create()
        self.archives.retire_codex(archived["archive_id"])
        # Append a second event to the retired rollout and re-index live Codex.
        write_rows(rollout_a, [
            session_meta("session-1"),
            token("2025-01-01T00:01:00Z", usage(100, output=20)),
            token("2025-01-01T00:02:00Z", usage(150, output=30), usage(50, output=10)),
        ])
        codex_source, = (src for src in self.db.sources("codex") if src["kind"] == "live")
        import_codex_source(self.db, codex_source, state_path=self.state, non_destructive=True)
        self.assertEqual(self.db.active_event_count("codex"), 2)
        # Now delete the modified rollout and attempt a strict Reset.
        rollout_a.unlink()
        status = self.reset()
        self.assertEqual(status["state"], "failed")
        self.assertIn("Codex state inventory", status["error"])
        # Live DB must remain intact with both Codex events (including the 2nd unarchived event).
        self.assertEqual(self.db.active_event_count("codex"), 2)

    def test_retired_codex_rollout_revoked_while_archive_disabled_and_reenabled(self):
        # P0 regression: modifying & scanning a retired rollout while its archive is disabled
        # must still revoke the stale retirement so re-enabling the archive cannot drop the new event on Reset.
        rollout_a = self.rollout(1, token("2025-01-01T00:01:00Z", usage(100, output=20)))
        self.index([rollout_a])
        archived = self.archives.create()
        self.archives.retire_codex(archived["archive_id"])
        self.archives.set_enabled(archived["archive_id"], False)
        write_rows(rollout_a, [
            session_meta("session-1"),
            token("2025-01-01T00:01:00Z", usage(100, output=20)),
            token("2025-01-01T00:02:00Z", usage(150, output=30), usage(50, output=10)),
        ])
        codex_source, = (src for src in self.db.sources("codex") if src["kind"] == "live")
        import_codex_source(self.db, codex_source, state_path=self.state, non_destructive=True)
        self.assertEqual(self.db.active_event_count("codex"), 2)
        self.archives.set_enabled(archived["archive_id"], True)
        rollout_a.unlink()
        status = self.reset()
        self.assertEqual(status["state"], "failed")
        self.assertIn("Codex state inventory", status["error"])
        self.assertEqual(self.db.active_event_count("codex"), 2)

    def test_same_size_same_mtime_retired_rollout_edit_reindexes_immediately(self):
        # P1 regression: editing a retired rollout while keeping byte size and mtime_ns identical
        # must both revoke retirement and re-parse the updated file contents on a regular scan.
        rollout_a = self.rollout(1, token("2025-01-01T00:01:00Z", usage(100, output=20)))
        self.index([rollout_a])
        archived = self.archives.create()
        self.archives.retire_codex(archived["archive_id"])
        original_stat = rollout_a.stat()
        write_rows(rollout_a, [
            session_meta("session-1"),
            token("2025-01-01T00:00:30Z", usage(100, output=20)),
        ])
        os.utime(rollout_a, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        self.assertEqual(rollout_a.stat().st_size, original_stat.st_size)
        self.assertEqual(rollout_a.stat().st_mtime_ns, original_stat.st_mtime_ns)
        codex_source, = (src for src in self.db.sources("codex") if src["kind"] == "live")
        import_codex_source(self.db, codex_source, state_path=self.state)
        rows = self.db.active_event_rows("codex")
        self.assertEqual([(r["timestamp_utc"], r["input_tokens"]) for r in rows], [("2025-01-01T00:00:30Z", 100)])
        self.assertEqual(json.loads((self.root / "archives" / "catalog.json").read_text())["retired"], [])

    def test_reset_rejects_foreign_host_id_binding_on_populated_db_without_persisting(self):
        # P1 regression: Reset with an explicit host_id on a populated DB lacking host_id file
        # must validate against main (not empty staging) and leave host_id unpersisted on failure.
        rollout_a = self.rollout(1, token("2025-01-01T00:01:00Z", usage(100, output=20)))
        self.index([rollout_a])
        self.archives.create()
        host_id_path = self.root / "host_id"
        host_id_path.unlink()
        operation = self.db.create_operation("reset")
        dashboard_api.reset_worker(self.db.path, operation, codex_state_db=self.state, host_id="wrong-host")
        status = self.db.operation_status(operation)["operation"]
        self.assertEqual(status["state"], "failed")
        self.assertIn("Only an empty Unibase", status["error"])
        self.assertFalse(host_id_path.exists())

    def test_reimport_restores_missing_enabled_archive_and_unblocks_reset(self):
        rollout_a = self.rollout(1, token("2025-01-01T00:01:00Z", usage(100, output=20)))
        self.index([rollout_a])
        archived = self.archives.create()
        archive_path = Path(archived["path"])
        backup = self.root / "backup-copy.mmarchive.sqlite"
        shutil.copyfile(archive_path, backup)
        archive_path.chmod(0o600)
        archive_path.unlink()
        # Reset is blocked while the enabled archive file is missing.
        blocked = self.reset()
        self.assertEqual(blocked["state"], "failed")
        self.assertIn("Enabled archive", blocked["error"])
        # Re-importing the valid byte-identical backup copy restores the file and unblocks Reset.
        restored = self.archives.import_file(backup)
        self.assertTrue(restored["enabled"])
        self.assertTrue(archive_path.is_file())
        self.assertEqual(self.reset()["state"], "succeeded")
        # Corrupt file on disk must NOT be silently overwritten on re-import.
        archive_path.chmod(0o600)
        archive_path.write_bytes(b"corrupt")
        with self.assertRaisesRegex(ArchiveError, "SHA-256"):
            self.archives.import_file(backup)

    def test_same_uuid_rollouts_in_sessions_and_archived_sessions_do_not_collide(self):
        # P1 regression: two rollouts sharing a UUID filename in sessions/ vs archived_sessions/
        # must have distinct rollout_id_hash values so retiring one never lets Reset skip the other.
        name = "rollout-00000000-0000-0000-0000-000000000099.jsonl"
        in_sessions = self.codex / "sessions" / name
        in_archived = self.codex / "archived_sessions" / name
        write_rows(in_sessions, [session_meta("session-a"), token("2025-01-01T00:01:00Z", usage(100, output=10))])
        write_rows(in_archived, [session_meta("session-b"), token("2025-01-03T00:01:00Z", usage(200, output=20))])
        self.index([in_sessions, in_archived])
        self.assertEqual(self.db.active_event_count("codex"), 2)
        archived = self.archives.create("2025-01-02")
        self.assertEqual(archived["restored_events"], 1)
        retired = self.archives.retire_codex(archived["archive_id"])
        self.assertEqual(retired["retired_codex_files"], 1)
        in_sessions.unlink()
        in_archived.unlink()
        status = self.reset()
        self.assertEqual(status["state"], "failed")
        self.assertIn("Codex state inventory", status["error"])
        self.assertEqual(self.db.active_event_count("codex"), 2)


class ArchiveValidationTests(ArchiveTestCase):
    def setUp(self):
        super().setUp()
        self.source_file = self.source()
        self.db.add_event("raw", self.source_file, event(), 1)
        self.db.rebuild_active_events()
        freeze_estimates(self.db, lambda *_: ((0.001, 0, 0, 0.002, 0), "fixture"))
        self.created = self.archives.create()
        self.archive_path = Path(self.created["path"])

    def edit_copy(self, name, edit, *, recalculate=False):
        destination = self.root / name
        shutil.copyfile(self.archive_path, destination)
        with closing(sqlite3.connect(destination)) as conn, conn:
            conn.row_factory = sqlite3.Row
            edit(conn)
            if recalculate:
                meta = dict(conn.execute("select key, value from archive_meta"))
                tariffs = {row["id"]: tuple(row[key] for key in local_archives.TARIFF_KEY)
                           for row in conn.execute("select * from archived_tariffs")}
                digest = local_archives._logical_digest(conn, meta, tariffs)
                conn.execute("update archive_meta set value = ? where key = 'logical_content_sha256'", (digest,))
        return destination

    def test_untrusted_archive_rejects_symlink_fifo_and_closed_schema_tampering(self):
        symlink = self.root / "archive-link"
        symlink.symlink_to(self.archive_path)
        fifo = self.root / "archive-pipe"
        os.mkfifo(fifo)
        for path in (symlink, fifo):
            with self.subTest(path=path.name), self.assertRaisesRegex(ArchiveError, "regular"):
                self.archives.verify(path)
        edits = (
            ("forged-hash", "update archived_variants set payload_hash = zeroblob(32)", "payload hash"),
            ("hex-text-hash", "update archived_variants set payload_hash = hex(payload_hash)", "payload hash"),
            ("wrong-pair", "update archived_variants set frozen_tariff_id = null", "frozen estimate"),
            ("missing-tariff", "update archived_variants set frozen_tariff_id = 999", "frozen estimate"),
            ("negative-cost", "update archived_variants set frozen_cost_usd = -1", "frozen estimate"),
            ("infinite-cost", "update archived_variants set frozen_cost_usd = 1e999", "frozen estimate"),
            ("too-expensive", "update archived_variants set frozen_cost_usd = 1000001", "frozen estimate"),
            ("wrong-priority", "update archived_variants set origin_priority = 1001", "origin priority"),
            ("extra-stream", "insert into archived_streams values (2, 'orphan')", "Unreferenced"),
            ("dangling-stream", "update archived_variants set stream_id = 2", "Unresolved"),
            ("model-path", "update archived_variants set model = '/etc/private/file'", "identifier"),
            ("model-traversal", "update archived_variants set model = 'org/../secret'", "identifier"),
            ("model-control", "update archived_variants set model = 'openai/gpt' || char(1)", "identifier"),
            ("tamper-digest", "update archive_meta set value = '' where key = 'logical_content_sha256'", "logical content"),
            ("unexpected-column", "alter table archived_variants add column prompt text", "table columns"),
            ("unexpected-table", "create table messages (prompt text)", "table allowlist"),
            ("unexpected-view", "create view prompts as select 1", "schema object"),
        )
        for name, sql, error in edits:
            with self.subTest(name=name):
                path = self.edit_copy(name, lambda conn: conn.execute(sql))
                with self.assertRaisesRegex(ArchiveError, error):
                    self.archives.import_file(path)
        nan = self.edit_copy("nan", lambda conn: conn.execute(
            "update archived_variants set frozen_cost_usd = ?", (float("nan"),),
        ))
        with self.assertRaisesRegex(ArchiveError, "frozen estimate"):
            self.archives.verify(nan)
        foreign = self.edit_copy("foreign", lambda conn: conn.execute(
            "update archive_meta set value = 'foreign-host' where key = 'origin_host_id'"
        ), recalculate=True)
        with self.assertRaisesRegex(ArchiveError, "origin_host_id"):
            self.archives.import_file(foreign)
        self.assertEqual(len(self.archives.list()), 1)

    def test_adopted_host_is_persisted_and_foreign_rebinding_is_rejected(self):
        self.assertEqual((self.root / "host_id").read_text().strip(), "archive-host")
        with self.assertRaisesRegex(ValueError, "Export host ID differs"):
            export_host_snapshot(self.db.path, self.root / "wrong.mm.sqlite", host_id="wrong-host")
        other = self.root / "already-populated"
        db = Unibase(other / "unibase.sqlite3")
        db.register_source(DiscoveredSource("raw", "opencode", "live", other, "live", "Local", True, 1000, None, None, "ready"))
        db.add_event("raw", None, event("own-request"), 1)
        db.rebuild_active_events()
        with self.assertRaisesRegex(ArchiveError, "Only an empty Unibase"):
            LocalArchives(db, host_id="archive-host").verify(self.archive_path)
        self.assertFalse((other / "host_id").exists())
        with self.assertRaisesRegex(ArchiveError, "Only an empty Unibase"):
            LocalArchives(db, host_id="archive-host").import_file(self.archive_path)
        self.assertEqual([row["event_key"] for row in db.active_event_rows()], ["own-request"])
        # Upgraded populated DB with an explicit configured host ID and no existing archives
        # must still be able to create its own first archive (and persist its host ID).
        created_own = LocalArchives(db, host_id="upgraded-host").create()
        self.assertEqual(created_own["restored_events"], 1)
        self.assertEqual((other / "host_id").read_text().strip(), "upgraded-host")
        # Fresh server bootstrap with explicit --host-id must persist host_id before first indexing.
        fresh_dir = self.root / "fresh-bootstrap"
        dashboard_api.bootstrap_unibase(
            fresh_dir / "unibase.sqlite3",
            fresh_dir / ".codex" / "state_5.sqlite",
            fresh_dir / ".claude" / "projects",
            fresh_dir / "opencode" / "opencode.db",
            host_id="fresh-host",
        )
        self.assertEqual((fresh_dir / "host_id").read_text().strip(), "fresh-host")
        # Bootstrap must NOT bind an explicit host_id when disabled sources already indexed event_variants (0 active_events).
        disabled_dir = self.root / "disabled-variants-only"
        disabled_db = Unibase(disabled_dir / "unibase.sqlite3")
        disabled_db.register_source(DiscoveredSource(
            "disabled-backup", "opencode", "normalized_backup", disabled_dir, "old", "Old",
            False, 500, None, "2025-01-01", "ready",
        ))
        disabled_db.add_event("disabled-backup", None, event("disabled-only"), 1)
        disabled_db.rebuild_active_events()
        self.assertEqual(disabled_db.active_event_count(), 0)
        dashboard_api.bootstrap_unibase(
            disabled_db.path,
            disabled_dir / ".codex" / "state_5.sqlite",
            disabled_dir / ".claude" / "projects",
            disabled_dir / "opencode" / "opencode.db",
            host_id="other-host",
        )
        self.assertFalse((disabled_dir / "host_id").exists())

    def test_truncated_archive_with_valid_header_is_reported_by_summary_and_posix_guard(self):
        # P2 regression: truncating a cataloged archive to 512 bytes (preserving SQLite header)
        # must surface error_count=1 in summary() / Data Health.
        self.archive_path.chmod(0o600)
        self.archive_path.write_bytes(self.archive_path.read_bytes()[:512])
        summary = self.archives.summary()
        self.assertEqual(summary["error_count"], 1)
        # P1 regression: native non-POSIX platforms must not fail on empty summary and must raise cleanly on create.
        empty_dir = self.root / "win-sim"
        empty_db = Unibase(empty_dir / "unibase.sqlite3")
        with patch.object(local_archives, "_POSIX_ARCHIVES_SUPPORTED", False):
            self.assertEqual(LocalArchives(empty_db).summary()["error_count"], 0)
            with self.assertRaisesRegex(ArchiveError, "POSIX filesystem"):
                LocalArchives(empty_db).create()
        # P2 regression: Docker entrypoint routes `archive` to dashboard_api.py archive.
        entrypoint = (Path(__file__).resolve().parent.parent / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
        self.assertIn('if [[ "${1:-}" == "archive" ]]; then', entrypoint)
        self.assertIn('exec python3 /app/dashboard_api.py archive', entrypoint)

    def test_verify_preserves_events_verified_at_and_tracks_integrity_separately(self):
        before = self.archives.list()[0]
        original_verified_at = before["verified_at"]
        # Diverge live projection so live winner has 999 input tokens while archive has 100.
        self.db.add_event("raw", self.source_file, event(input_tokens=999), 2)
        self.db.rebuild_active_events()
        result = self.archives.verify(self.created["archive_id"])
        self.assertEqual(result["verification"], "integrity_verified")
        self.assertEqual(result["catalog_verification"], "events_verified")
        self.assertEqual(result["verified_at"], original_verified_at)
        self.assertGreaterEqual(result["integrity_verified_at"], original_verified_at)
        after = self.archives.list()[0]
        self.assertEqual(after["verified_at"], original_verified_at)
        self.assertEqual(after["integrity_verified_at"], result["integrity_verified_at"])

    def test_host_id_rejects_fifo_and_symlink_without_blocking(self):
        fifo_dir = self.root / "fifo-host"
        fifo_dir.mkdir()
        os.mkfifo(fifo_dir / "host_id")
        with self.assertRaisesRegex(ArchiveError, "regular file"):
            LocalArchives(Unibase(fifo_dir / "unibase.sqlite3"), host_id="archive-host").verify(self.archive_path)
        link_dir = self.root / "link-host"
        link_dir.mkdir()
        target = link_dir / "real_id"
        target.write_text("archive-host\n", encoding="utf-8")
        (link_dir / "host_id").symlink_to(target)
        with self.assertRaisesRegex(ArchiveError, "symlink"):
            LocalArchives(Unibase(link_dir / "unibase.sqlite3"), host_id="archive-host").verify(self.archive_path)

    def test_schema_signature_rejects_altered_collation(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.executescript(local_archives.SCHEMA.replace(
                "event_key text not null,", "event_key text collate nocase not null,"
            ))
            with self.assertRaisesRegex(ArchiveError, "allowlist"):
                local_archives._schema_signature(conn)

    def test_shared_catalog_lock_serializes_distinct_dbs_in_same_directory(self):
        import fcntl
        db_a = self.root / "a.sqlite3"
        db_b = self.root / "b.sqlite3"
        with local_archives._archive_catalog_lock(db_a):
            lock_file = self.root / ".metermesh-archives.lock"
            self.assertTrue(lock_file.is_file())
            # A separate process attempting a non-blocking lock on db_b's catalog lock must contend.
            probe = subprocess.run(
                [sys.executable, "-c", (
                    "import fcntl, sys; "
                    "fd = open(sys.argv[1], 'r+'); "
                    "fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)"
                ), str(lock_file)],
                capture_output=True, text=True,
            )
            self.assertNotEqual(probe.returncode, 0)
            self.assertIn("BlockingIOError", probe.stderr)

    def test_reset_blocks_on_corrupt_or_missing_enabled_archive_and_preserves_live_db(self):
        before = self.db.active_event_rows()
        self.archive_path.chmod(0o600)
        self.archive_path.write_bytes(b"corrupt")
        for corrupt in (True, False):
            with self.subTest(corrupt=corrupt):
                if not corrupt:
                    self.archive_path.unlink()
                operation = self.db.create_operation("reset")
                dashboard_api.reset_worker(self.db.path, operation, host_id="archive-host")
                status = self.db.operation_status(operation)["operation"]
                self.assertEqual(status["state"], "failed")
                self.assertIn("Enabled archive", status["error"])
                self.assertEqual(self.db.active_event_rows(), before)
        self.archives.set_enabled(self.created["archive_id"], False)
        self.assertTrue(self.archives.delete(self.created["archive_id"])["deleted"])

    def test_conflicting_archive_estimates_choose_newest_then_archive_id(self):
        ids = [f"00000000-0000-4000-8000-{n:012}" for n in (1, 2, 3)]
        inputs = []
        for archive_id, moment, cost in zip(ids, ("2025-01-03", "2025-01-03", "2025-01-02"), (0.13, 0.25, 0.33)):
            def edit(conn):
                conn.execute("update archive_meta set value = ? where key = 'archive_id'", (archive_id,))
                conn.execute("update archive_meta set value = ? where key = 'created_at'", (moment + "T00:00:00Z",))
                conn.execute("update archived_variants set frozen_cost_usd = ?", (cost,))
            inputs.append(self.edit_copy(archive_id, edit, recalculate=True))
        for order in ((0, 1, 2), (2, 1, 0)):
            with self.subTest(order=order):
                other = self.root / f"estimate-order-{order[0]}"
                db = Unibase(other / "unibase.sqlite3")
                archives = LocalArchives(db, host_id="archive-host")
                for i in order:
                    archives.import_file(inputs[i])
                    archives.set_enabled(ids[i], True)
                self.assertEqual(db.active_event_rows()[0]["cost_usd"], 0.13)
                with db.connect(readonly=True) as conn:
                    row = conn.execute("select count, details from diagnostic_events where kind = 'archive_frozen_estimate_conflict'").fetchone()
                    self.assertEqual(row["count"], 2)
                    self.assertTrue(all(detail["selected_archive_id"] == ids[0] for detail in json.loads(row["details"])))
                diagnostic = dashboard_api._diagnostics_from_unibase(db, "all", [])
                self.assertEqual(diagnostic["archive_frozen_estimate_conflicts"][0]["count"], 2)
                self.assertFalse(next(item for item in archives.list() if item["archive_id"] == ids[0])["superseded"])
                archives.set_enabled(ids[0], False)
                self.assertEqual(db.active_event_rows()[0]["cost_usd"], 0.25)
                archives.set_enabled(ids[1], False)
                self.assertEqual(db.active_event_rows()[0]["cost_usd"], 0.33)


class ArchiveAdapterTests(ArchiveTestCase):
    def test_cliproxy_failure_flag_and_nanosecond_sessions_survive_archive_and_reset(self):
        path = self.root / "keeper" / "app.db"
        path.parent.mkdir()
        self.source("keeper", provider="cliproxy")
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("create table usage_events(id, timestamp, model, input_tokens, output_tokens, failed)")
            conn.executemany("insert into usage_events values (?, ?, 'openai/gpt-5.5', 10, 2, ?)", (
                (1, "2025-01-01T23:50:00.000000001Z", 1),
                (2, "2025-01-02T00:00:00.000000001Z", 0),
                (3, "2025-01-02T00:10:00.000000002Z", 0),
            ))
        source, = self.db.sources()
        dashboard_api.import_registered_source(self.db, source, cliproxy_live_db=path)
        before = self.db.active_event_rows("cliproxy")
        self.assertEqual([row["failed"] for row in sorted(before, key=lambda row: row["occurred_at"])], [1, 0, 0])
        self.assertEqual(len({row["stream_key"] for row in before}), 2)
        archive = self.archives.create("2025-01-02")
        self.assertEqual((archive["restored_events"], archive["full_projection_events"]), (1, 3))
        with closing(sqlite3.connect(archive["path"])) as conn:
            self.assertEqual(conn.execute("select count(*) from archived_streams").fetchone()[0], 1)
            self.assertEqual(conn.execute("select sum(failed) from archived_variants").fetchone()[0], 1)
            self.assertEqual(conn.execute("select max(timestamp_utc) from archived_variants").fetchone()[0],
                             "2025-01-01T23:50:00.000000001Z")
        # The first remaining live event must share its archived predecessor's session.
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("delete from usage_events where id = 1")
        operation = self.db.create_operation("reset")
        dashboard_api.reset_worker(self.db.path, operation, cliproxy_live_db=path, host_id="archive-host")
        self.assertEqual(self.db.operation_status(operation)["operation"]["state"], "succeeded")
        after = self.db.active_event_rows("cliproxy")
        self.assertEqual([(row["event_key"], row["stream_key"], row["failed"]) for row in before],
                         [(row["event_key"], row["stream_key"], row["failed"]) for row in after])

    def test_zcode_link_merges_archived_orphan_and_persists_alias_through_reset(self):
        self.source("zcode", provider="zcode")
        source, = self.db.sources()
        path = self.root / "zcode" / "db.sqlite"
        path.parent.mkdir()
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute(LEDGER_SCHEMA)
            conn.execute("create table message(id text primary key, session_id text, time_created integer, time_updated integer, data text)")
            conn.execute("""
                insert into model_usage values (
                    'ledger-a', 'private-session', null, 'zai-api', 'GLM-5.3', 1735689600,
                    null, 40, 0, 0, 0, 0, 'compact', null, null, null, null, null
                )
            """)
        dashboard_api.import_registered_source(self.db, source, zcode_live_db=path)
        old = self.db.active_event_rows()[0]["event_key"]
        self.assertEqual(old, stable_id("zcode", "model_usage", "ledger-a"))
        # Also register a real normalized_backup ZCode DB containing the unlinked ledger row
        # so P2 regression verifies backups are remapped alongside archives across Resync and Reset.
        backup_root = self.root / "zcode-backup"
        backup_root.mkdir()
        shutil.copyfile(path, backup_root / "db.sqlite")
        self.source("zcode-backup", "normalized_backup", 500, provider="zcode", date="2025-01-01")
        backup_source = next(s for s in self.db.sources("zcode") if s["source_id"] == "zcode-backup")
        dashboard_api.import_registered_source(self.db, backup_source)
        freeze_estimates(self.db, lambda *_: ((0.001, 0, 0, 0, 0), "fixture"))
        self.archives.create()
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("update model_usage set assistant_message_id = 'message-a'")
            data = {"role": "assistant", "modelId": "GLM-5.4", "providerId": "zai-api", "time": {"completed": 1735689600},
                    "tokens": {"input": 70}}
            conn.execute("insert into message values ('message-a','private-session',1735689600,1735689600,?)",
                         (json.dumps(data),))
        # First verify non-destructive Resync (the path dashboard_api.resync_worker uses) merges to 1 active request.
        dashboard_api.import_registered_source(self.db, source, zcode_live_db=path, non_destructive=True)
        row, = self.db.active_event_rows()
        self.assertEqual((row["event_key"], row["input_tokens"]), (stable_id("zcode", "message", "message-a"), 70))
        # Verify full scan also stays at 1 active request.
        dashboard_api.import_registered_source(self.db, source, zcode_live_db=path)
        row, = self.db.active_event_rows()
        self.assertEqual((row["event_key"], row["input_tokens"]), (stable_id("zcode", "message", "message-a"), 70))
        with self.db.connect(readonly=True) as conn:
            self.assertEqual(conn.execute("""
                select count(*) from frozen_estimates where event_key = ? and cost_usd = 0.04
            """, (row["event_key"],)).fetchone()[0], 1)
        operation = self.db.create_operation("reset")
        dashboard_api.reset_worker(self.db.path, operation, zcode_live_db=path, host_id="archive-host")
        self.assertEqual(self.db.operation_status(operation)["operation"]["state"], "succeeded")
        self.assertEqual(self.db.active_event_count(), 1)
        self.assertEqual(self.db.active_event_rows()[0]["event_key"], row["event_key"])
