import sqlite3
import json
import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import codex_usage
import dashboard_api
import unibase


class SourceAvailabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "index.sqlite3"
        self.db = unibase.Unibase(self.path)
        self.codex = self.root / "codex"
        (self.codex / "sessions").mkdir(parents=True)
        self.state = self.codex / "custom-state.sqlite"
        with closing(sqlite3.connect(self.state)) as conn, conn:
            conn.execute("create table threads(id text, rollout_path text, model text)")
        self.claude = self.root / "claude"
        self.opencode = self.root / "opencode" / "custom-usage.sqlite"
        self.antigravity = self.root / ".gemini" / "antigravity"
        self.zcode = self.root / "zcode" / "custom.sqlite"
        self.cliproxy = self.root / ".cliproxy" / "custom#keeper?usage.db"

    def refresh(self, **kwargs):
        kwargs.setdefault("cliproxy_live_db", self.cliproxy)
        dashboard_api.refresh_enabled_sources(
            self.path, self.opencode, codex_root=self.codex,
            codex_state_db=self.state, claude_root=self.claude,
            antigravity_root=self.antigravity,
            **kwargs,
        )

    def test_incomplete_codex_inventory_keeps_incremental_checkpoints(self):
        def append_usage(path, amount):
            with path.open("a") as handle:
                handle.write(json.dumps({
                    "timestamp": "2026-11-01T12:00:00Z", "type": "event_msg",
                    "payload": {"type": "token_count", "info": {
                        "last_token_usage": {"input_tokens": amount},
                    }},
                }) + "\n")

        old = self.codex / "sessions" / "rollout-old.jsonl"
        growing = self.codex / "sessions" / "rollout-growing.jsonl"
        append_usage(old, 7)
        append_usage(growing, 11)
        with closing(sqlite3.connect(self.state)) as conn, conn:
            conn.execute("insert into threads values (?, ?, ?)", ("old", str(old), "gpt-test"))
        self.refresh()
        old.unlink()
        self.refresh()  # Inventory becomes incomplete; retained history makes it stale.

        with patch.object(codex_usage, "_file_hash", wraps=codex_usage._file_hash) as hashed:
            self.refresh()
            hashed.assert_not_called()

        new = self.codex / "sessions" / "rollout-new.jsonl"
        append_usage(growing, 13)
        append_usage(new, 17)
        with patch.object(codex_usage, "scan_rollout_deduplicated_usage", wraps=codex_usage.scan_rollout_deduplicated_usage) as parsed:
            self.refresh()
            self.assertEqual({call.args[0] for call in parsed.call_args_list}, {growing, new})
        self.assertEqual(sum(row["input_tokens"] for row in self.db.active_event_rows("codex")), 48)
        source = self.db.sources("codex")[0]
        self.assertTrue(source["stale"])
        self.assertIn("incomplete", source["error"])

        with patch.object(codex_usage, "scan_rollout_deduplicated_usage", wraps=codex_usage.scan_rollout_deduplicated_usage) as parsed:
            self.refresh(force_full_scan=True)
            self.assertEqual({call.args[0] for call in parsed.call_args_list}, {growing, new})
        with self.db.connect() as conn:
            conn.execute("update source_files set parser_version = 0 where source_id = ?", (source["source_id"],))
        with patch.object(codex_usage, "scan_rollout_deduplicated_usage", wraps=codex_usage.scan_rollout_deduplicated_usage) as parsed:
            self.refresh()
            self.assertEqual({call.args[0] for call in parsed.call_args_list}, {growing, new})
        self.assertEqual(sum(row["input_tokens"] for row in self.db.active_event_rows("codex")), 48)

    def install_opencode(self):
        self.opencode.parent.mkdir(exist_ok=True)
        with closing(sqlite3.connect(self.opencode)) as conn, conn:
            conn.execute("create table message(id text, session_id text, time_created integer, time_updated integer, data text)")

    def test_uninstalled_providers_do_not_fail_refresh_or_block_freshness(self):
        self.refresh()

        sources = {s["provider"]: s for s in self.db.sources()}
        self.assertEqual(sources["codex"]["discovery_status"], "ready")
        self.assertEqual(sources["claude"]["discovery_status"], "not_installed")
        self.assertEqual(sources["opencode"]["discovery_status"], "not_installed")
        self.assertEqual(sources["antigravity"]["discovery_status"], "not_installed")
        self.assertEqual(sources["zcode"]["discovery_status"], "not_installed")
        self.assertEqual(sources["cliproxy"]["discovery_status"], "not_installed")
        self.assertIsNotNone(dashboard_api.unibase_freshness(self.db))

    def test_antigravity_imports_cli_history_without_primary_installation(self):
        transcript = (
            self.root / ".gemini" / "antigravity-cli" / "brain" / "conversation"
            / ".system_generated" / "logs" / "transcript.jsonl"
        )
        transcript.parent.mkdir(parents=True)
        transcript.write_text(json.dumps({
            "created_at": "2026-11-29T08:27:12Z", "model": "gemini-4-hydrogen-medium",
            "input_tokens": 37, "output_tokens": 21, "step_index": 1,
        }) + "\n", encoding="utf-8")

        with patch.object(Path, "home", return_value=self.root), patch.dict(
            os.environ, {"ANTIGRAVITY_DATA_DIR": str(self.antigravity)},
        ):
            self.refresh()

        self.assertFalse(self.antigravity.exists())
        source = self.db.sources("antigravity")[0]
        self.assertEqual(source["discovery_status"], "ready")
        self.assertEqual(source["file_count"], 1)
        events = self.db.active_event_rows("antigravity")
        self.assertEqual([(event["model"], event["input_tokens"]) for event in events], [("gemini-4-hydrogen", 37)])
        self.assertFalse(dashboard_api.source_parser_outdated(self.db, source))
        with self.db.connect() as conn:
            conn.execute("update source_files set parser_version = 0 where source_id = ?", (source["source_id"],))
        self.assertTrue(dashboard_api.source_parser_outdated(self.db, source))

    def test_rebuild_skips_uninstalled_providers(self):
        unibase.register_default_sources(
            self.db, codex_root=self.codex, claude_root=self.claude,
            opencode_root=self.opencode.parent, antigravity_root=self.antigravity,
        )
        operation = self.db.create_operation("reset")

        dashboard_api.reset_worker(self.path, operation, self.opencode, self.state)

        self.assertEqual(self.db.operation_status(operation)["operation"]["state"], "succeeded")
        self.assertIsNotNone(dashboard_api.unibase_freshness(self.db))

    def test_provider_installed_later_is_imported_at_custom_path(self):
        self.refresh()
        self.install_opencode()

        self.refresh()

        source = self.db.sources("opencode")[0]
        self.assertEqual(source["discovery_status"], "ready")
        self.assertEqual(source["file_count"], 1)

    def test_missing_previously_indexed_database_still_fails_refresh_and_rebuild(self):
        self.install_opencode()
        self.refresh()
        source_id = self.db.sources("opencode")[0]["source_id"]
        checkpoint_keys = self.db.source_file_keys(source_id)
        self.opencode.unlink()

        with self.assertRaisesRegex(RuntimeError, "opencode"):
            self.refresh()
        operation = self.db.create_operation("reset")
        dashboard_api.reset_worker(self.path, operation, self.opencode, self.state)

        self.assertEqual(self.db.operation_status(operation)["operation"]["state"], "failed")
        self.assertEqual(self.db.source_file_keys(source_id), checkpoint_keys)

    def test_codex_absence_does_not_block_claude_only_installation(self):
        self.state.unlink()
        (self.codex / "sessions").rmdir()
        (self.claude / "projects").mkdir(parents=True)

        self.refresh()
        operation = self.db.create_operation("reset")
        dashboard_api.reset_worker(self.path, operation, self.opencode, self.state)

        self.assertEqual(self.db.operation_status(operation)["operation"]["state"], "succeeded")
        self.assertEqual(self.db.sources("codex")[0]["discovery_status"], "not_installed")

    def test_zcode_custom_basename_through_refresh_resync_and_reset(self):
        self.refresh(zcode_live_db=self.zcode)
        self.assertFalse(self.zcode.parent.exists())
        self.zcode.parent.mkdir()
        with closing(sqlite3.connect(self.zcode)) as conn, conn:
            conn.execute("create table message(id text, session_id text, time_created integer, time_updated integer, data text)")
            conn.execute("insert into message values ('request', 'session', 1784203200000, 1784203200000, ?)", (
                json.dumps({"role": "assistant", "modelId": "GLM-5.4", "tokens": {"input": 17}}),
            ))
        self.refresh(zcode_live_db=self.zcode)
        source, = self.db.sources("zcode")
        self.assertEqual(source["discovery_status"], "ready")
        self.assertFalse(dashboard_api.source_parser_outdated(self.db, source))
        self.assertEqual(self.db.active_event_count("zcode"), 1)

        for action, worker in (("resync", dashboard_api.resync_worker), ("reset", dashboard_api.reset_worker)):
            operation = self.db.create_operation(action)
            worker(self.path, operation, self.opencode, self.state, zcode_live_db=self.zcode)
            self.assertEqual(self.db.operation_status(operation)["operation"]["state"], "succeeded")
            self.assertEqual(self.db.active_event_count("zcode"), 1)

        self.zcode.unlink()
        with self.assertRaisesRegex(RuntimeError, "zcode"):
            self.refresh(zcode_live_db=self.zcode)
        operation = self.db.create_operation("reset")
        dashboard_api.reset_worker(self.path, operation, self.opencode, self.state, zcode_live_db=self.zcode)
        self.assertEqual(self.db.operation_status(operation)["operation"]["state"], "failed")
        self.assertEqual(self.db.active_event_count("zcode"), 1)

    def test_cliproxy_custom_basename_through_refresh_resync_reset_and_disappearance(self):
        with patch.object(Path, "home", return_value=self.root), patch.dict(os.environ, {"CLIPROXY_USAGE_DB": ""}):
            self.refresh(cliproxy_live_db=None)
        self.assertFalse(self.cliproxy.parent.exists())
        availability = {"cliproxy_live_db": self.cliproxy}
        self.assertNotIn("cliproxy", dashboard_api.available_providers(self.db, **availability))
        self.cliproxy.parent.mkdir()
        with closing(sqlite3.connect(self.cliproxy)) as conn, conn:
            conn.execute("create table usage_events(id integer primary key, timestamp text, model text, input_tokens, output_tokens)")
            conn.execute("insert into usage_events values (1, '2026-12-05T10:00:00Z', 'gpt-6.1-terra', 17, 3)")
        self.assertIn("cliproxy", dashboard_api.available_providers(self.db, **availability))
        self.refresh()
        source, = self.db.sources("cliproxy")
        self.assertEqual(source["label"], "Live CLIProxy")
        self.assertEqual(source["discovery_status"], "ready")
        self.assertFalse(dashboard_api.source_parser_outdated(self.db, source))
        with self.db.connect() as conn:
            conn.execute("update source_files set parser_version = 0 where source_id = ?", (source["source_id"],))
        self.assertTrue(dashboard_api.source_parser_outdated(self.db, source))
        self.assertEqual(self.db.active_event_count("cliproxy"), 1)
        self.assertFalse((self.cliproxy.parent / "add_stat").exists())

        for action, worker in (("resync", dashboard_api.resync_worker), ("reset", dashboard_api.reset_worker)):
            operation = self.db.create_operation(action)
            worker(self.path, operation, self.opencode, self.state, **availability)
            self.assertEqual(self.db.operation_status(operation)["operation"]["state"], "succeeded")
            self.assertEqual(self.db.active_event_count("cliproxy"), 1)

        self.cliproxy.unlink()
        with self.assertRaisesRegex(RuntimeError, "cliproxy"):
            self.refresh()
        self.assertIn("cliproxy", dashboard_api.available_providers(self.db, **availability))
        operation = self.db.create_operation("reset")
        dashboard_api.reset_worker(self.path, operation, self.opencode, self.state, **availability)
        self.assertEqual(self.db.operation_status(operation)["operation"]["state"], "failed")
        self.assertEqual(self.db.active_event_count("cliproxy"), 1)

    def test_available_providers_include_markers_usable_backup_and_prior_error(self):
        self.state.unlink()
        (self.codex / "sessions").rmdir()
        self.refresh(zcode_live_db=self.zcode)
        self.assertEqual(self.available(), [])
        self.zcode.parent.mkdir()
        sqlite3.connect(self.zcode).close()
        self.assertEqual(self.available(), ["zcode"])

        self.db.register_source(unibase.DiscoveredSource(
            "claude-backup", "claude", "normalized_backup", self.root, "backup", "Backup",
            False, 100, None, None, "ready",
        ))
        self.db.register_source(unibase.DiscoveredSource(
            "agy-ambiguous", "antigravity", "legacy_backup", self.root, "backup", "Ambiguous",
            True, 100, None, None, "ambiguous",
        ))
        self.assertEqual(self.available(), ["zcode"])
        self.db.set_source_enabled("claude-backup", True)
        source, = self.db.sources("opencode")
        self.db.upsert_source_file(source["source_id"], "file:usage", "opencode_sqlite", size=1, mtime_ns=0)
        self.db.mark_source_error(source["source_id"], "Source disappeared")
        self.assertEqual(self.available(), ["claude", "opencode", "zcode"])

    def available(self):
        return dashboard_api.available_providers(
            self.db, opencode_live_db=self.opencode, codex_state_db=self.state, zcode_live_db=self.zcode,
        )

    def test_usage_get_rechecks_availability_on_cache_hit_without_database_writes(self):
        self.state.unlink()
        (self.codex / "sessions").rmdir()
        self.refresh(zcode_live_db=self.zcode)
        handler = object.__new__(dashboard_api.DashboardHandler)
        handler.path = "/api/usage?provider=codex&range=all"
        handler.unibase_path = self.path
        handler.db_path = self.state
        handler.opencode_db_path = self.opencode
        handler.zcode_db_path = self.zcode
        responses = []
        handler.send_body = lambda status, content_type, body: responses.append((status, json.loads(body)))
        self.addCleanup(dashboard_api.USAGE_RESPONSE_CACHE.clear)
        database_bytes = self.path.read_bytes()
        sources = self.db.sources()
        with patch.object(dashboard_api, "load_pricing", return_value={
            "source": "fixture", "url": "", "loaded_at": None, "error": None, "models": {}, "fallback": {},
        }):
            handler.do_GET()
            self.assertEqual(responses[-1][0], 200)
            self.assertEqual(responses[-1][1]["available_providers"], [])
            self.zcode.parent.mkdir()
            sqlite3.connect(self.zcode).close()
            with patch.object(dashboard_api, "load_unibase_usage", side_effect=AssertionError("expected a usage cache hit")):
                handler.do_GET()
            self.assertEqual(responses[-1][0], 200)
            self.assertEqual(responses[-1][1]["available_providers"], ["zcode"])
        self.assertEqual(self.db.sources(), sources)
        self.assertEqual(self.path.read_bytes(), database_bytes)

    def test_usage_availability_includes_committed_events_outside_filters(self):
        self.db.register_source(unibase.DiscoveredSource(
            "zcode-backup", "zcode", "legacy_backup", self.root, "backup", "Backup",
            True, 100, None, None, "incomplete",
        ))
        self.db.add_event("zcode-backup", None, {
            "provider": "zcode", "event_key": "old-request", "stream_key": "stream",
            "timestamp_utc": "2020-01-01T00:00:00Z", "occurred_at": 1577836800,
            "model": "GLM-5.4", "input_tokens": 1, "semantics": "zcode_recorded",
            "classification": "usage_update",
        }, 1)
        self.db.rebuild_active_events()
        with self.db.connect() as conn:
            conn.execute("insert into disabled_models(model, created_at) values ('GLM-5.4', 'now')")
        handler = object.__new__(dashboard_api.DashboardHandler)
        handler.unibase_path = self.path
        with patch.object(dashboard_api, "load_pricing", return_value={
            "source": "fixture", "url": "", "loaded_at": None, "error": None, "models": {}, "fallback": {},
        }):
            payload = handler.usage_payload(handler.filters_from_query("provider=zcode&range=30d"))
        self.assertEqual(payload["totals"]["total_tokens"], 0)
        self.assertEqual(payload["available_providers"], ["zcode"])
