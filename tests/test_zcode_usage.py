import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import dashboard_api
import unibase


NOW = 1784203200000
OLD = NOW - 600000
LEDGER_SCHEMA = """
create table model_usage(
    id text primary key, session_id text, assistant_message_id text,
    provider_id text, model_id text, started_at integer, completed_at integer,
    input_tokens integer, output_tokens integer, reasoning_tokens integer,
    cache_creation_input_tokens integer, cache_read_input_tokens integer,
    query_source text, raw_usage_json text, provider_metadata_json text,
    error_message text, trace_id text, span_id text
)
"""


class ZCodeUsageTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "zcode" / "db.sqlite"
        self.conn = self.create_source_db(self.path)
        self.db = unibase.Unibase(self.root / "index.sqlite3")

    def create_source_db(self, path, *, messages=True, v2=False):
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path)
        self.addCleanup(conn.close)
        conn.execute("pragma journal_mode = wal")
        conn.execute("pragma wal_autocheckpoint = 0")
        conn.execute(LEDGER_SCHEMA)
        conn.execute("create table session(id text, title text, parent_id text)")
        if messages:
            conn.execute("create table message(id text primary key, session_id text, time_created integer, time_updated integer, data text)")
        if v2:
            conn.execute("create table session_message(id text primary key, session_id text, time_created integer, time_updated integer, data text, type text)")
        conn.commit()
        return conn

    def register(self, source_id="live", path=None):
        path = path or self.path
        self.db.register_source(unibase.DiscoveredSource(
            source_id, "zcode", "live" if source_id == "live" else "normalized_backup",
            path.parent, source_id, source_id, True, 1000 if source_id == "live" else 100, None, None, "not_indexed",
        ))

    def import_source(self, source_id="live", **kwargs):
        source = next(row for row in self.db.sources("zcode") if row["source_id"] == source_id)
        dashboard_api.import_registered_source(self.db, source, **kwargs)

    def add_message(self, message_id, tokens, *, when=NOW, model="GLM-5.4", vendor="zai-api", session="private-session-id", v2=False):
        data = {
            "role": "assistant", "modelId": model, "providerId": vendor,
            "time": {"completed": when}, "tokens": {"input": tokens},
            "cost": 0, "content": "private-message-sentinel",
        }
        if v2:
            self.conn.execute("insert or replace into session_message values (?, ?, ?, ?, ?, 'assistant')",
                              (message_id, session, when, when, json.dumps(data)))
        else:
            self.conn.execute("insert or replace into message values (?, ?, ?, ?, ?)",
                              (message_id, session, when, when, json.dumps(data)))
        self.conn.commit()

    def add_ledger(self, row_id, tokens, *, linked=None, when=OLD, vendor="zai-api", kind="compact", conn=None):
        conn = conn or self.conn
        conn.execute("""
            insert into model_usage values (?, 'private-ledger-session-id', ?, ?, 'GLM-5.3-Flash',
                ?, null, ?, 0, 0, 0, 0, ?, 'private-raw-usage', 'private-provider-metadata',
                'private-error-message', 'private-trace-id', 'private-span-id')
        """, (row_id, linked, vendor, when, tokens, kind))
        conn.commit()

    def indexed_tokens(self):
        return {row["event_key"]: row["input_tokens"] for row in self.db.active_event_rows("zcode")}

    def test_message_and_privacy_safe_ledger_events(self):
        self.conn.execute("insert into session values ('child-session', 'private-session-title', 'parent-session')")
        self.add_message("private-message-id", 7, vendor="AcCoUnT:secret-plan-123")
        self.add_message("child-message", 3, model="GLM-5.3-Flash", session="child-session")
        self.add_message("zero", 0)
        self.add_ledger("private-compact-id", 10, vendor="sensitive@example.test")
        self.add_ledger("title", 4, linked="  ", kind="session_title")
        self.add_ledger("linked", 7, linked=" private-message-id  ")
        self.add_ledger("zero-fallback", 9, linked="zero")
        self.add_ledger("invalid-time", 800, when="invalid")
        self.add_ledger("no-tokens", 0)
        self.register()

        self.import_source()

        rows = self.db.active_event_rows("zcode")
        self.assertEqual(sorted(row["input_tokens"] for row in rows), [3, 4, 7, 9, 10])
        self.assertEqual({row["model"] for row in rows}, {"GLM-5.4", "GLM-5.3-Flash"})
        self.assertEqual({row["native_provider_id"] for row in rows}, {"zcode-account", "zai-api"})
        self.assertEqual(sum(row["native_provider_id"] == "zcode-account" for row in rows), 2)
        self.assertEqual({(row["cost_usd"], row["cost_kind"], row["semantics"]) for row in rows},
                         {(None, "unavailable", "zcode_recorded")})
        self.assertIn(unibase.stable_id("zcode", "session", "child-session"), {row["stream_key"] for row in rows})
        data = b"".join(path.read_bytes() for path in self.root.glob("index.sqlite3*"))
        for sentinel in (
            b"secret-plan-123", b"sensitive@example.test", b"private-raw-usage", b"private-provider-metadata",
            b"private-error-message", b"private-trace-id", b"private-span-id", b"private-session-title",
            b"private-message-sentinel", b"private-compact-id", b"private-message-id", b"private-ledger-session-id",
        ):
            self.assertNotIn(sentinel, data)

    def test_v2_and_hybrid_messages_cover_linked_ledger_rows(self):
        self.conn.execute("create table session_message(id text primary key, session_id text, time_created integer, time_updated integer, data text, type text)")
        self.add_message("shared", 1)
        self.add_message("shared", 2, v2=True)
        self.add_message("v2-only", 3, v2=True)
        self.add_ledger("migrated-match", 100, linked="shared")
        self.add_ledger("v2-match", 100, linked="v2-only")
        self.register()
        self.import_source()
        self.assertEqual(sorted(self.indexed_tokens().values()), [2, 3])
        self.conn.execute("drop table message")
        self.conn.commit()
        self.import_source()
        self.assertEqual(sorted(self.indexed_tokens().values()), [2, 3])

    def test_ledger_only_schema_imports_latest_orphan_attempt(self):
        self.conn.execute("drop table message")
        self.add_ledger("old", 1, linked="orphan")
        self.add_ledger("new-a", 2, linked=" orphan ", when=NOW)
        self.add_ledger("new-b", 3, linked="orphan", when=NOW)
        self.add_ledger("compact", 4)
        self.register()
        self.import_source()
        self.assertEqual(self.indexed_tokens(), {
            unibase.stable_id("zcode", "message", "orphan"): 3,
            unibase.stable_id("zcode", "model_usage", "compact"): 4,
        })

    def test_incremental_scan_reconciles_old_rows_and_links(self):
        self.add_message("new", 1)
        self.add_message("covered", 12, when=OLD)
        self.add_ledger("edit", 2)
        self.add_ledger("delete", 3)
        self.add_ledger("zero", 4)
        self.add_ledger("link", 5)
        self.add_ledger("unlink", 6, linked="covered")
        self.add_ledger("arrives", 7, linked="late-message")
        self.register()
        self.import_source()
        self.assertEqual(sorted(self.indexed_tokens().values()), [1, 2, 3, 4, 5, 7, 12])
        with patch("opencode_usage.open_source_sqlite_readonly", side_effect=AssertionError("unchanged database opened")):
            self.import_source()

        self.conn.execute("update model_usage set input_tokens = 8 where id = 'edit'")
        self.conn.execute("delete from model_usage where id = 'delete'")
        self.conn.execute("update model_usage set input_tokens = 0 where id = 'zero'")
        self.conn.execute("update model_usage set assistant_message_id = 'covered' where id = 'link'")
        self.conn.execute("update model_usage set assistant_message_id = null where id = 'unlink'")
        self.conn.commit()
        self.import_source()
        self.assertEqual(sorted(self.indexed_tokens().values()), [1, 6, 7, 8, 12])

        self.add_message("late-message", 9, when=OLD)
        self.import_source()
        late_key = unibase.stable_id("zcode", "message", "late-message")
        self.assertEqual(self.indexed_tokens()[late_key], 9)
        self.conn.execute("delete from message where id = 'late-message'")
        self.conn.commit()
        self.import_source()
        self.assertEqual(self.indexed_tokens()[late_key], 7)

    def test_live_and_orphan_backup_deduplicate_during_refresh_and_resync(self):
        backup = self.root / "backup" / "db.sqlite"
        self.add_ledger("orphan", 6, linked="M", conn=self.create_source_db(backup, messages=False))
        self.add_ledger("orphan", 6, linked="M")
        self.register("backup", backup)
        self.register()
        self.import_source("backup")
        self.import_source()
        self.add_message("M", 9)
        self.import_source(non_destructive=True, force_full_scan=True)
        self.import_source("backup", non_destructive=True, force_full_scan=True)
        self.assertEqual(self.indexed_tokens(), {unibase.stable_id("zcode", "message", "M"): 9})
        self.import_source()
        self.import_source("backup")
        self.assertEqual(self.indexed_tokens(), {unibase.stable_id("zcode", "message", "M"): 9})

    def test_enabled_legacy_backup_reimports_after_a_wal_only_change_stabilizes(self):
        backup = self.path.parent / "add_stat" / "snapshot" / ".zcode" / "cli" / "db" / "db.sqlite"
        conn = self.create_source_db(backup, messages=False)
        self.add_ledger("compact", 2, conn=conn)

        def refresh():
            dashboard_api.refresh_enabled_sources(
                self.db.path, self.root / "opencode" / "opencode.db", codex_root=self.root / "codex",
                claude_root=self.root / "claude", antigravity_root=self.root / "antigravity", zcode_live_db=self.path,
            )

        refresh()
        source = next(row for row in self.db.sources("zcode") if row["kind"] == "legacy_backup")
        self.db.set_source_enabled(source["source_id"], True)
        refresh()
        self.assertEqual(list(self.indexed_tokens().values()), [2])

        before = backup.stat()
        conn.execute("update model_usage set input_tokens = 9")
        conn.commit()
        after = backup.stat()
        self.assertEqual((before.st_size, before.st_mtime_ns), (after.st_size, after.st_mtime_ns))
        refresh()
        self.assertEqual(list(self.indexed_tokens().values()), [2])
        refresh()
        self.assertEqual(list(self.indexed_tokens().values()), [9])

    def test_default_discovery_does_not_create_zcode_or_add_stat(self):
        with patch.object(Path, "home", return_value=self.root), patch.dict(os.environ, {}, clear=True):
            unibase.register_default_sources(self.db)
            self.assertFalse((self.root / ".zcode").exists())
            self.assertEqual(self.db.sources("zcode")[0]["label"], "Live ZCode")
        installed = self.root / "installed"
        installed.mkdir()
        unibase.register_default_sources(self.db, zcode_root=installed, codex_root=self.root / ".codex",
                                         claude_root=self.root / ".claude", opencode_root=self.root / "oc")
        self.assertFalse((installed / "add_stat").exists())

    def test_resolve_precedence(self):
        from zcode_usage import resolve_zcode_db

        env = {"ZCODE_USAGE_DB": "~/env.sqlite", "ZCODE_STORAGE_DIR": "~/custom"}
        with patch.dict(os.environ, {"HOME": str(self.root)}):
            self.assertEqual(resolve_zcode_db("~/cli.sqlite", env), self.root / "cli.sqlite")
            self.assertEqual(resolve_zcode_db(environ=env, data_dir=self.root / "data"), self.root / "env.sqlite")
            env["ZCODE_USAGE_DB"] = ""
            self.assertEqual(resolve_zcode_db(environ=env, data_dir=self.root / "data"), self.root / "data/db.sqlite")
            self.assertEqual(resolve_zcode_db(environ=env), self.root / "custom/cli/db/db.sqlite")
            self.assertEqual(resolve_zcode_db(environ={}), self.root / ".zcode/cli/db/db.sqlite")

    def test_invalid_utf8_provider_id_does_not_leak_to_unibase_or_logs(self):
        self.conn.execute("""
            insert into model_usage values ('bad-utf8', 'sess', null, cast(? as text), 'GLM-5.4',
                ?, null, 12, 0, 0, 0, 0, 'compact', null, null, null, null, null)
        """, (b"account:private-plan\xff", NOW))
        self.conn.commit()

        output = io.StringIO()
        with redirect_stdout(output):
            with self.assertRaisesRegex(RuntimeError, "Unreadable text encoding in ZCode usage database"):
                dashboard_api.refresh_enabled_sources(
                    self.db.path,
                    codex_root=self.root / "absent-codex",
                    claude_root=self.root / "absent-claude",
                    opencode_live_db=self.root / "absent-opencode" / "opencode.db",
                    antigravity_root=self.root / "absent-antigravity",
                    zcode_live_db=self.path,
                )

        source_row = next(row for row in self.db.sources("zcode") if row["kind"] == "live")
        self.assertEqual(source_row["error"], "Unreadable text encoding in ZCode usage database")
        self.assertNotIn("private-plan", output.getvalue())
        data = b"".join(path.read_bytes() for path in self.root.glob("index.sqlite3*"))
        self.assertNotIn(b"private-plan", data)

    def test_structured_model_id_is_rejected_without_leaking_payload(self):
        self.add_message("obj-model", 11, model={"id": "GLM-5", "trace_id": "private-trace-sentinel"})
        self.add_message("arr-model", 13, model=["GLM-5", "private-array-sentinel"])
        self.conn.execute(
            "insert into message values ('fallback-str', 'sess', ?, ?, ?)",
            (NOW, NOW, json.dumps({
                "role": "assistant",
                "modelID": {"nested": "private-nested-sentinel"},
                "modelId": "GLM-5.4",
                "providerID": ["private-provider-sentinel"],
                "providerId": "zai-api",
                "time": {"completed": NOW},
                "tokens": {"input": 17},
                "cost": 0,
            })),
        )
        self.conn.commit()
        self.register()

        self.import_source()

        rows = sorted(self.db.active_event_rows("zcode"), key=lambda row: row["input_tokens"])
        self.assertEqual([(row["input_tokens"], row["model"]) for row in rows], [
            (11, "(unknown)"), (13, "(unknown)"), (17, "GLM-5.4"),
        ])
        data = b"".join(path.read_bytes() for path in self.root.glob("index.sqlite3*"))
        for sentinel in (
            b"private-trace-sentinel", b"private-array-sentinel",
            b"private-nested-sentinel", b"private-provider-sentinel",
        ):
            self.assertNotIn(sentinel, data)
