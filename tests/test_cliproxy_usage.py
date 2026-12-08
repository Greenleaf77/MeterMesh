import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import dashboard_api
import unibase
from wrapped_usage import load_wrapped_usage


PRIVATE_COLUMNS = ("api_group_key", "source", "auth_index", "endpoint", "request_id")
PRIVATE_TABLES = ("cpa_api_keys", "usage_identities", "auth_sessions", "redis_usage_inboxes")
PRICING = {"models": {}, "fallback": {}, "source": "fixture", "url": "", "loaded_at": "now", "error": None}


class CLIProxyUsageTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "keeper" / "app.db"
        self.db = unibase.Unibase(self.root / "index.sqlite3")

    def keeper(self, *, event_key=True, wal=False):
        self.path.parent.mkdir()
        conn = sqlite3.connect(self.path)
        self.addCleanup(conn.close)
        if wal:
            conn.execute("pragma journal_mode = wal")
            conn.execute("pragma wal_autocheckpoint = 0")
        private_columns = ", ".join(f"{column} text" for column in PRIVATE_COLUMNS)
        optional_key = "event_key text," if event_key else ""
        conn.execute(f"""
            create table usage_events (
                id integer primary key, timestamp, model text, provider text, {optional_key}
                input_tokens integer, output_tokens integer, reasoning_tokens integer, cached_tokens integer,
                cache_read_tokens integer, cache_creation_tokens integer, total_tokens integer, failed text, {private_columns}
            )
        """)
        return conn

    def add(self, conn, row_id, timestamp="2026-12-05T10:00:00Z", model="gpt-6.1-terra", **values):
        row = {"id": row_id, "timestamp": timestamp, "model": model, "input_tokens": 10, **values}
        params = ", ".join("?" for _ in row)
        with conn:
            conn.execute(f"insert into usage_events ({', '.join(row)}) values ({params})", tuple(row.values()))

    def register(self, source_id="live", root=None):
        kind = "live" if source_id == "live" else "normalized_backup"
        self.db.register_source(unibase.DiscoveredSource(
            source_id, "cliproxy", kind, root or self.path.parent, source_id, source_id,
            True, unibase.SOURCE_PRIORITIES[kind], None, None, "ready",
        ))

    def index(self, source_id="live", **kwargs):
        from cliproxy_usage import import_cliproxy_source

        source = next(row for row in self.db.sources("cliproxy") if row["source_id"] == source_id)
        return import_cliproxy_source(self.db, source, **kwargs)

    def snapshot(self, conn, name="backup"):
        path = self.root / name / "app.db"
        path.parent.mkdir()
        with contextlib.closing(sqlite3.connect(path)) as backup:
            conn.backup(backup)
        self.register(name, path.parent)
        return path

    def usage(self, **kwargs):
        return dashboard_api.load_unibase_usage(
            self.db.path, provider="cliproxy", chart_range="all", pricing=PRICING, **kwargs,
        )

    def test_token_decomposition_and_nanosecond_utc_identity(self):
        conn = self.keeper()
        self.register()
        self.add(
            conn, 1, "2026-12-05T21:57:37.332500824+03:00", event_key="shared", provider="Codex",
            input_tokens=100, output_tokens=20, cached_tokens=40, reasoning_tokens=30, total_tokens=120,
        )
        self.add(conn, 2, "2026-12-05T18:57:37.332500824Z", "gpt-image-2", event_key="shared", output_tokens=4)
        self.add(
            conn, 3, model="claude", input_tokens=50, output_tokens=10, provider="anthropic",
            cache_read_tokens=20, cache_creation_tokens=30, reasoning_tokens=3, total_tokens=110,
        )
        self.add(
            conn, 4, model="contradictory", output_tokens=2, cache_read_tokens=15,
            cache_creation_tokens=4, total_tokens=12,
        )
        self.add(conn, 5, model="reasoning-only", input_tokens=0, reasoning_tokens=50)
        self.add(conn, 6, model="failed", input_tokens=0, failed=1)
        self.add(conn, 7, -1.25, "from-seconds", output_tokens=-5)
        self.add(conn, 8, 1784203200123, "from-milliseconds", input_tokens="garbled", output_tokens=11)
        self.add(conn, 9, "2026-13-01T00:00:00Z")
        self.add(conn, 10, 253402300800000)
        self.add(conn, 11, model="missing-total", cache_read_tokens=4, cache_creation_tokens=3, output_tokens=2)
        self.add(conn, 12, model="inconsistent-total", cache_read_tokens=11, output_tokens=2, total_tokens=999)
        self.add(
            conn, 14, model="over-reported-input", input_tokens=100, output_tokens=20,
            cache_read_tokens=40, total_tokens=110,
        )
        self.add(
            conn, 15, model="exclusive-reasoning-tie", input_tokens=100, output_tokens=20,
            cache_read_tokens=10, reasoning_tokens=10, total_tokens=130,
        )
        self.add(conn, 13, "2026-12-05T18:57:37.332500824+02:99", model="invalid-offset")

        self.index()
        rows = {row["model"]: row for row in self.db.active_event_rows("cliproxy")}
        self.assertEqual(set(rows), {
            "gpt-6.1-terra", "gpt-image-2", "claude", "contradictory", "from-seconds", "from-milliseconds",
            "missing-total", "inconsistent-total", "over-reported-input", "exclusive-reasoning-tie",
        })
        for model, tokens in (
            ("gpt-6.1-terra", (60, 40, 0, 20, 20)),
            ("claude", (50, 20, 30, 10, 3)),
            ("contradictory", (0, 10, 0, 2, 0)),
            ("missing-total", (3, 4, 3, 2, 0)),
            ("inconsistent-total", (986, 11, 0, 2, 0)),
            ("over-reported-input", (50, 40, 0, 20, 0)),
            ("exclusive-reasoning-tie", (100, 10, 0, 20, 10)),
            ("from-milliseconds", (0, 0, 0, 11, 0)),
        ):
            self.assertEqual(tuple(rows[model][key] for key in (
                "input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens", "reasoning_tokens",
            )), tokens)
        self.assertEqual(rows["from-seconds"]["occurred_at"], -2)
        self.assertEqual(rows["from-milliseconds"]["timestamp_utc"], "2026-07-16T12:00:00.123000000Z")
        for row_id, model in ((1, "gpt-6.1-terra"), (2, "gpt-image-2")):
            self.assertEqual(rows[model]["timestamp_utc"], "2026-12-05T18:57:37.332500824Z")
            self.assertEqual(rows[model]["occurred_at"], 1796497057)
            self.assertEqual(rows[model]["event_key"], unibase.stable_id(
                "cliproxy", "usage_event", row_id, "2026-12-05T18:57:37.332500824Z",
            ))
        model_totals = {row["model"]: row["total_with_cached_tokens"] for row in self.usage()["models"]}
        self.assertEqual(model_totals["contradictory"], 12)
        self.assertEqual(model_totals["over-reported-input"], 110)
        self.assertEqual(model_totals["inconsistent-total"], 999)

    def test_overlap_sessions_are_inferred_after_dedup_in_either_import_order(self):
        conn = self.keeper()
        self.register()
        self.add(conn, 2, "2026-12-05T10:05:00Z")
        self.add(conn, 3, "2026-12-05T10:12:00Z")
        self.snapshot(conn)
        self.add(conn, 1)
        for ordering in (("live", "backup"), ("backup", "live")):
            with self.subTest(ordering=ordering):
                self.db.reset()
                for source_id in ordering:
                    self.index(source_id)
                self.assert_session_counts(1, 3)
                self.assert_clean_variants(3)

                with conn:
                    conn.execute("delete from usage_events where id = 1")
                operation = self.db.create_operation("resync")
                dashboard_api.resync_worker(self.db.path, operation, cliproxy_live_db=self.path)
                self.assertEqual(self.db.operation_status(operation)["operation"]["state"], "succeeded")
                self.assert_session_counts(1, 3)
                self.assert_clean_variants(3)
                self.add(conn, 1)

    def assert_session_counts(self, sessions, requests):
        usage = self.usage()
        wrapped = load_wrapped_usage(self.db.path, year=2026, provider="cliproxy", timezone_name="UTC", pricing=PRICING)
        self.assertEqual(usage["totals"]["sessions"], sessions)
        self.assertEqual(usage["provider_breakdown"]["cliproxy"]["events"], requests)
        self.assertEqual(wrapped["opener"]["total_sessions"], sessions)
        self.assertEqual(wrapped["opener"]["total_requests"], requests)

    def assert_clean_variants(self, count):
        with self.db.connect(readonly=True) as conn:
            self.assertEqual(conn.execute("select count(*) from event_variants where stream_key = event_key").fetchone()[0], count)
            self.assertEqual(conn.execute("select count(*) from event_variants").fetchone()[0], count)
            self.assertEqual(conn.execute("select count(*) from canonical_events where conflict_state != 'clean'").fetchone()[0], 0)
        self.assertEqual(self.usage(include_diagnostics=True)["diagnostics"]["summary"]["conflicts"], 0)

    def test_late_bridge_merges_untouched_projection_rows_and_removal_splits_them(self):
        conn = self.keeper()
        self.register()
        self.add(conn, 1)
        self.add(conn, 3, "2026-12-05T10:20:00Z")
        self.snapshot(conn)
        self.index("backup")
        self.assert_session_counts(2, 2)
        self.add(conn, 2, "2026-12-05T10:10:00Z", model="bridge")
        with conn:
            conn.execute("delete from usage_events where id != 2")
        self.index()
        self.assert_session_counts(1, 3)
        rows = self.db.active_event_rows("cliproxy")
        first_ns = unibase.Unibase._timestamp_instant_ns(rows[0]["occurred_at"], rows[0]["timestamp_utc"])
        self.assertEqual({row["stream_key"] for row in rows}, {unibase.stable_id("cliproxy", "session", first_ns)})
        self.db.rebuild_active_events()
        self.assert_session_counts(1, 3)
        with self.db.connect() as index:
            index.execute("insert into disabled_models values ('bridge', 'now')")
        self.assert_session_counts(1, 2)
        with conn:
            conn.execute("delete from usage_events")
        self.index()
        self.assert_session_counts(2, 2)

    def test_session_boundary_uses_full_nanosecond_precision(self):
        conn = self.keeper()
        self.register()
        self.add(conn, 1, "2026-12-05T10:00:00.100000000Z")
        self.add(conn, 2, "2026-12-05T10:10:00.100000000Z")
        self.index()
        self.assert_session_counts(1, 2)

        with conn:
            conn.execute("update usage_events set timestamp = '2026-12-05T10:10:00.900000000Z' where id = 2")
        self.index()
        self.assert_session_counts(2, 2)

    def test_mixed_legacy_and_upgraded_event_key_schemas_dedup_in_both_orders(self):
        conn = self.keeper(event_key=False)
        self.register()
        self.add(conn, 1, "2026-12-05T10:00:00.123456789Z", model="gpt-6.1-terra")
        self.add(conn, 2, "2026-12-05T10:00:00.123456789Z", model="gpt-image-2")
        self.snapshot(conn, "legacy-backup")
        with conn:
            conn.execute("alter table usage_events add column event_key text")
            conn.execute("update usage_events set event_key = 'shared-key'")
        self.add(conn, 3, "2026-12-05T10:05:00Z", model="gpt-6.1-terra", event_key="third-key")

        for ordering in (("live", "legacy-backup"), ("legacy-backup", "live")):
            with self.subTest(ordering=ordering):
                self.db.reset()
                for source_id in ordering:
                    self.index(source_id)
                self.assert_session_counts(1, 3)
                self.assert_clean_variants(3)

    def test_legacy_schema_dedups_and_edits_do_not_change_identity(self):
        conn = self.keeper(event_key=False)
        self.register()
        self.add(conn, 1)
        self.snapshot(conn)
        self.index("backup")
        self.index()
        self.assert_clean_variants(1)
        with conn:
            conn.execute("update usage_events set input_tokens = 15")
        self.index()
        row, = self.db.active_event_rows("cliproxy")
        self.assertEqual(row["input_tokens"], 15)
        with self.db.connect(readonly=True) as index:
            self.assertEqual(index.execute("select count(*) from event_variants").fetchone()[0], 2)
            self.assertEqual(index.execute("select count(*) from canonical_events").fetchone()[0], 1)

    def test_authorizer_denies_unapproved_tables_columns_and_pragmas(self):
        from cliproxy_usage import _authorizer

        conn = self.keeper()
        for table in PRIVATE_TABLES:
            conn.execute(f"create table {table}(secret text)")
        self.add(conn, 1)
        with unibase.open_source_sqlite_readonly(self.path) as source:
            source.set_authorizer(_authorizer)
            self.assertEqual(source.execute("select id, model from usage_events").fetchone()[0], 1)
            for sql in (
                *(f"select {column} from usage_events" for column in PRIVATE_COLUMNS),
                *(f"select secret from {table}" for table in PRIVATE_TABLES),
                "select sql from sqlite_master", "pragma table_info(cpa_api_keys)", "pragma database_list",
            ):
                with self.subTest(sql=sql), self.assertRaises(sqlite3.DatabaseError):
                    source.execute(sql)

    def test_private_values_are_not_persisted_and_invalid_utf8_preserves_the_index(self):
        conn = self.keeper()
        self.register()
        sentinel = "PRIVATE_SENTINEL"
        for row_id, (model, provider) in enumerate((
            (f"{sentinel}@example.com", f"openai-compatible-{sentinel}@example.com"),
            (f"https://{sentinel}.example", f"https://{sentinel}.example"),
            (f"arbitrary {sentinel} text", f"team:{sentinel}"),
            ("\x00" + sentinel, "ea84f2fd-d4dc-4a70-a2c2-8a9adeb77324"),
            ("ea84f2fd-d4dc-4a70-a2c2-8a9adeb77324", "codex"),
            ("123456789012", "codex"),
            ("file:/Users/alice", "codex"),
            ("account:secret-plan", "codex"),
            ("llama3:123456789012", "codex"),
            ("openai/account:secret-plan", "codex"),
            ("qwen:0123456789abcdef0123456789abcdef", "codex"),
            ("vendor/model:free", " OpenAI-Compatible-OpenRouter "),
        ), 1):
            self.add(conn, row_id, model=model, provider=provider, event_key=sentinel,
                     **dict.fromkeys(PRIVATE_COLUMNS, sentinel))
        for table in PRIVATE_TABLES:
            with conn:
                conn.execute(f"create table {table}(secret text)")
                conn.execute(f"insert into {table} values (?)", (sentinel,))
        self.index()
        rows = self.db.active_event_rows("cliproxy")
        self.assertEqual({(row["model"], row["native_provider_id"]) for row in rows},
                         {("(unknown)", "cliproxy"), ("(unknown)", "codex"), ("vendor/model:free", "openrouter")})
        for leaked in (
            b"ea84f2fd-d4dc-4a70-a2c2-8a9adeb77324", b"123456789012",
            b"file:/Users/alice", b"secret-plan", b"0123456789abcdef0123456789abcdef",
        ):
            for path in self.db.path.parent.glob(self.db.path.name + "*"):
                self.assertNotIn(leaked, path.read_bytes())
        with conn:
            conn.execute("update usage_events set model = cast(? as text) where id = 1", (b"\xffPRIVATE_SENTINEL",))
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output), self.assertRaisesRegex(
            RuntimeError, "^Could not read CLIProxy usage database$",
        ):
            self.index()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output), self.assertRaisesRegex(
            RuntimeError, "^cliproxy: Could not read CLIProxy usage database$",
        ):
            dashboard_api.refresh_enabled_sources(
                self.db.path, self.root / "opencode" / "opencode.db",
                codex_root=self.root / "codex", claude_root=self.root / "claude",
                antigravity_root=self.root / "antigravity", zcode_live_db=self.root / "zcode" / "db.sqlite",
                cliproxy_live_db=self.path,
            )
        self.assertEqual(self.db.active_event_rows("cliproxy"), rows)
        source, = self.db.sources("cliproxy")
        self.assertEqual(source["error"], "Could not read CLIProxy usage database")
        self.assertIn("source import cliproxy/live:", output.getvalue())
        self.assertNotIn(sentinel, output.getvalue())
        for path in self.db.path.parent.glob(self.db.path.name + "*"):
            self.assertNotIn(sentinel.encode(), path.read_bytes())

    def test_view_and_virtual_table_cannot_replace_existing_usage(self):
        conn = self.keeper()
        self.register()
        self.add(conn, 1)
        self.index()
        for statement in (
            "create view usage_events as select 1 id, 0 timestamp, 'test' model, 1 input_tokens, 0 output_tokens",
            "create virtual table usage_events using fts5(id, timestamp, model, input_tokens, output_tokens)",
        ):
            with self.subTest(statement=statement):
                with conn:
                    kind = conn.execute("select type from sqlite_master where name = 'usage_events'").fetchone()[0]
                    conn.execute(f"drop {kind} usage_events")
                    conn.execute(statement)
                with self.assertRaisesRegex(RuntimeError, "^Could not read CLIProxy usage database$"):
                    self.index()
                self.assertEqual(self.db.active_event_count("cliproxy"), 1)

    def test_wal_only_commit_invalidates_fast_path_and_resync_does_not_cache_signatures(self):
        conn = self.keeper(wal=True)
        self.register()
        self.add(conn, 1)
        original_db = self.path.read_bytes()
        self.assertEqual(self.index()["scanned_files"], 1)
        self.assertEqual(self.index()["scanned_files"], 0)
        self.add(conn, 2)
        self.assertEqual(self.path.read_bytes(), original_db)
        self.assertEqual(self.index()["scanned_files"], 1)
        self.assertEqual(self.db.active_event_count("cliproxy"), 2)
        self.assertEqual(self.index(force_full_scan=True)["scanned_files"], 1)
        self.assertEqual(self.index(non_destructive=True)["scanned_files"], 1)
        checkpoint, = self.db.file_checkpoints("live").values()
        self.assertIsNone(json.loads(checkpoint["change_cursor"])["signature"])
        self.assertEqual(self.index()["scanned_files"], 1)
        self.assertEqual(self.index()["scanned_files"], 0)

    def test_wal_commit_during_read_keeps_the_snapshot_uncached(self):
        import cliproxy_usage

        conn = self.keeper(wal=True)
        self.register()
        self.add(conn, 1)
        read_events = cliproxy_usage._read_events

        def commit_after_snapshot(path):
            snapshot = read_events(path)
            self.add(conn, 2)
            return snapshot

        with patch.object(cliproxy_usage, "_read_events", side_effect=commit_after_snapshot):
            self.index()

        self.assertEqual(self.db.active_event_count("cliproxy"), 1)
        checkpoint, = self.db.file_checkpoints("live").values()
        self.assertIsNone(json.loads(checkpoint["change_cursor"])["signature"])
        self.assertEqual(self.index()["scanned_files"], 1)
        self.assertEqual(self.db.active_event_count("cliproxy"), 2)

    def test_default_path_and_override_precedence(self):
        from cliproxy_usage import resolve_cliproxy_db

        with patch.dict(os.environ, {"HOME": str(self.root)}):
            env = {"CLIPROXY_USAGE_DB": "~/from-env.db"}
            self.assertEqual(resolve_cliproxy_db("~/explicit.db", env, self.root), self.root / "explicit.db")
            self.assertEqual(resolve_cliproxy_db(environ=env, data_dir=self.root), self.root / "from-env.db")
            self.assertEqual(resolve_cliproxy_db(environ={}, data_dir=Path("~/keeper")), self.path)
            self.assertEqual(resolve_cliproxy_db(environ={}), self.root / ".cliproxy" / "app.db")
