import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import opencode_usage
import unibase


def message_data(*, provider="openai", model="gpt-test", completed=1784203200000, input_tokens=0, output=0, reasoning=0, cache_read=0, cache_write=0, cost=None):
    data = {
        "role": "assistant",
        "providerID": provider,
        "modelID": model,
        "time": {"completed": completed, "created": completed - 1000},
        "tokens": {
            "input": input_tokens,
            "output": output,
            "reasoning": reasoning,
            "cache": {"read": cache_read, "write": cache_write},
        },
        "cost": cost,
        "content": "private response text",
        "path": "/private/project",
    }
    return data


def create_database(path):
    conn = sqlite3.connect(path)
    conn.execute("pragma journal_mode = wal")
    conn.executescript(
        """
        create table message(
            id text primary key,
            session_id text not null,
            time_created integer not null,
            time_updated integer not null,
            data text not null
        );
        create table session(
            id text primary key,
            title text,
            path text,
            tokens_input integer,
            tokens_output integer,
            tokens_reasoning integer,
            tokens_cache_read integer,
            tokens_cache_write integer,
            cost real
        );
        create table account(id text, email text);
        create table credential(id text, token text);
        create table part(id text, data text);
        """
    )
    return conn


class OpenCodeUsageTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.data_dir = self.root / "opencode"
        self.data_dir.mkdir()
        self.db_path = self.data_dir / "opencode.db"
        self.source_conn = create_database(self.db_path)
        self.addCleanup(self.close_source)
        self.unibase = unibase.Unibase(self.root / "metermesh" / "unibase.sqlite3")
        self.source = unibase.DiscoveredSource(
            "opencode-live", "opencode", "live", self.data_dir, "live", "Live OpenCode",
            True, 1000, None, None, "not_indexed",
        )
        self.unibase.register_source(self.source)

    def close_source(self):
        try:
            self.source_conn.close()
        except sqlite3.Error:
            pass

    def import_source(self, **options):
        return opencode_usage.import_opencode_source(self.unibase, self.unibase.sources("opencode")[0], **options)

    def add_message(self, message_id, data, *, session_id="private-session", updated=1784203200000):
        self.source_conn.execute(
            "insert or replace into message(id, session_id, time_created, time_updated, data) values (?, ?, ?, ?, ?)",
            (message_id, session_id, updated - 1000, updated, json.dumps(data)),
        )
        self.source_conn.commit()

    def create_v2_schema(self):
        self.source_conn.executescript(
            """
            create table session_message(
                id text primary key,
                session_id text not null,
                type text not null,
                seq integer not null,
                time_created integer not null,
                time_updated integer not null,
                data text not null
            );
            create table session_v2(
                id text primary key,
                title text,
                tokens_input integer,
                tokens_output integer,
                tokens_reasoning integer,
                tokens_cache_read integer,
                tokens_cache_write integer,
                cost real
            );
            """
        )

    def add_v2_message(self, message_id, data, *, message_type="assistant", updated=1784203200000, nested_model=True):
        data = dict(data)
        data.pop("role")
        if nested_model:
            data["model"] = {"providerID": data.pop("providerID"), "id": data.pop("modelID")}
        self.source_conn.execute(
            """
            insert into session_message(id, session_id, type, seq, time_created, time_updated, data)
            values (?, 'v2-private-session', ?, 1, ?, ?, ?)
            """,
            (message_id, message_type, updated - 1000, updated, json.dumps(data)),
        )
        self.source_conn.commit()

    def test_extracts_usage_and_recorded_cost_without_private_content(self):
        self.add_message("message-1", message_data(input_tokens=10, output=4, reasoning=2, cache_read=3, cache_write=5, cost=0.42))
        self.source_conn.execute("insert into account values ('account-1', 'private@example.test')")
        self.source_conn.execute("insert into credential values ('credential-1', 'secret-token')")
        self.source_conn.execute("insert into part values ('part-1', 'private tool output')")
        self.source_conn.execute("insert into session values ('private-session', 'Private title', '/private/path', 10, 4, 2, 3, 5, 0.42)")
        self.source_conn.commit()

        result = self.import_source()
        event = self.unibase.active_event_rows("opencode")[0]

        self.assertEqual(result["events"], 1)
        self.assertFalse(result["session_aggregate_mismatch"])
        self.assertEqual(event["native_provider_id"], "openai")
        self.assertEqual(event["model"], "gpt-test")
        self.assertEqual(event["input_tokens"], 10)
        self.assertEqual(event["output_tokens"], 4)
        self.assertEqual(event["reasoning_tokens"], 2)
        self.assertEqual(event["cache_read_tokens"], 3)
        self.assertEqual(event["cache_write_tokens"], 5)
        self.assertEqual(event["cost_usd"], 0.42)
        self.assertEqual(event["cost_kind"], "recorded")
        with self.unibase.connect(readonly=True) as conn:
            dump = " ".join(str(value) for row in conn.execute("select * from event_variants") for value in row)
        for secret in ("private response text", "/private/project", "private@example.test", "secret-token", "private tool output", "Private title", "private-session", "message-1"):
            self.assertNotIn(secret, dump)

    def test_v2_only_imports_assistant_and_compaction_without_private_data(self):
        self.create_v2_schema()
        self.source_conn.executescript("drop table message; drop table session;")
        self.add_v2_message("v2-private-assistant", message_data(model="v2-assistant", input_tokens=10, output=4, reasoning=2, cost=0.42))
        self.add_v2_message(
            "v2-private-compaction",
            message_data(provider="different-provider", model="v2-compaction", cache_read=3, cache_write=5),
            message_type="compaction",
            nested_model=False,
        )
        self.add_v2_message("v2-private-user", message_data(input_tokens=99), message_type="user")
        self.source_conn.execute(
            "insert into session_v2 values ('v2-private-session', 'v2 private title', 10, 4, 2, 3, 5, 0.42)"
        )
        self.source_conn.execute("insert into credential values ('v2-private-credential', 'v2-secret-token')")
        self.source_conn.commit()

        result = self.import_source()
        events = {row["model"]: row for row in self.unibase.active_event_rows("opencode")}

        self.assertEqual(result["events"], 2)
        self.assertFalse(result["session_aggregate_mismatch"])
        self.assertEqual(events["v2-assistant"]["native_provider_id"], "openai")
        self.assertEqual(events["v2-assistant"]["input_tokens"], 10)
        self.assertEqual(events["v2-assistant"]["cost_usd"], 0.42)
        self.assertEqual(events["v2-compaction"]["native_provider_id"], "different-provider")
        self.assertEqual(events["v2-compaction"]["cache_write_tokens"], 5)
        with self.unibase.connect(readonly=True) as conn:
            dump = "\n".join(conn.iterdump())
        for secret in (
            "v2-private-session", "v2-private-assistant", "v2-private-compaction", "v2-private-user",
            "private response text", "/private/project", "v2 private title", "v2-secret-token",
        ):
            self.assertNotIn(secret, dump)

    def test_hybrid_import_preserves_v1_only_ids_and_prefers_v2(self):
        old = 1784202800000
        latest = 1784203200000
        self.add_message(
            "shared-id", message_data(model="shared-v1", input_tokens=5),
            session_id="v2-private-session", updated=old,
        )
        self.add_message("legacy-only-id", message_data(model="legacy-only", input_tokens=6), updated=old)
        self.import_source()
        original = next(row for row in self.unibase.active_event_rows("opencode") if row["model"] == "shared-v1")
        self.create_v2_schema()
        self.add_v2_message(
            "shared-id", message_data(model="shared-v2", input_tokens=7),
            updated=old,
        )
        self.add_v2_message("new-id", message_data(model="new-v2", input_tokens=8), updated=latest)
        self.source_conn.execute("insert into session_v2 values ('v2-private-session', null, 21, 0, 0, 0, 0, 0)")
        self.source_conn.commit()

        result = self.import_source()
        events = {row["model"]: row for row in self.unibase.active_event_rows("opencode")}

        self.assertEqual(result["events"], 3)
        self.assertFalse(result["session_aggregate_mismatch"])
        self.assertEqual({model: row["input_tokens"] for model, row in events.items()}, {
            "shared-v2": 7, "legacy-only": 6, "new-v2": 8,
        })
        self.assertEqual(events["shared-v2"]["event_key"], original["event_key"])
        self.assertEqual(events["shared-v2"]["stream_key"], original["stream_key"])

        self.source_conn.execute("delete from session_message where id = 'shared-id'")
        self.source_conn.commit()
        self.import_source()

        events = {row["model"]: row["input_tokens"] for row in self.unibase.active_event_rows("opencode")}
        self.assertEqual(events, {"shared-v1": 5, "legacy-only": 6, "new-v2": 8})

    def test_nonpositive_cost_is_unavailable(self):
        for cost in (None, 0, -1, 0.42):
            with self.subTest(cost=cost):
                self.add_message("message", message_data(input_tokens=10, cost=cost))
                self.import_source()

                event = self.unibase.active_event_rows("opencode")[0]
                recorded = cost is not None and cost > 0
                self.assertEqual(event["cost_usd"], cost if recorded else None)
                self.assertEqual(event["cost_kind"], "recorded" if recorded else "unavailable")

    def test_camel_case_ids_preserve_v1_and_v2_message_identity(self):
        self.create_v2_schema()
        primary = message_data(model="old", input_tokens=2)
        self.add_message("v1", primary)
        self.add_v2_message("v2", primary)
        self.import_source()
        original = {row["event_key"]: row["stream_key"] for row in self.unibase.active_event_rows("opencode")}
        checkpoint = self.unibase.file_checkpoints(self.source.source_id)

        lower = {**primary, "modelID": "", "providerID": "", "modelId": "Camel-V1", "providerId": "zai-api"}
        self.add_message("v1", lower)
        self.source_conn.execute("delete from session_message")
        self.add_v2_message("v2", {**lower, "modelId": "Camel-V2", "model": {
            "id": "", "providerID": "", "providerId": "nested-vendor",
        }}, nested_model=False)
        self.import_source()

        rows = self.unibase.active_event_rows("opencode")
        self.assertEqual({row["model"]: row["native_provider_id"] for row in rows}, {
            "Camel-V1": "zai-api", "Camel-V2": "nested-vendor",
        })
        self.assertEqual({row["event_key"]: row["stream_key"] for row in rows}, original)
        self.assertEqual(self.unibase.file_checkpoints(self.source.source_id).keys(), checkpoint.keys())
        v3_schema = {
            table: sorted(row[1] for row in self.source_conn.execute(f"pragma table_info({table})"))
            for table in ("message", "session", "session_message", "session_v2")
        }
        fingerprint = hashlib.sha256(json.dumps({**v3_schema, "json": True, "parser": 3}, sort_keys=True).encode()).hexdigest()
        with self.unibase.connect(readonly=True) as conn:
            row = conn.execute("select parser_version, schema_fingerprint from source_files").fetchone()
        self.assertEqual(tuple(row), (4, fingerprint))

    def test_blank_id_camel_case_message_preserves_v3_fallback_identity_on_resync(self):
        when = 1_784_203_200_000
        self.add_message(
            "",
            {
                "role": "assistant",
                "modelId": "GLM-5",
                "providerId": "zai",
                "time": {"completed": when},
                "tokens": {"input": 10, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                "cost": 0,
            },
            session_id="blank-sess",
            updated=when,
        )
        stream_key = unibase.stable_id("opencode", "session", "blank-sess")
        expected_v3_key = unibase.stable_id(
            "opencode",
            "message",
            json.dumps(
                {
                    "stream": stream_key,
                    "time": when,
                    "provider": "opencode",
                    "model": "(unknown)",
                    "tokens": [10, 0, 0, 0, 0],
                },
                sort_keys=True,
                separators=(",", ":"),
            ),
        )
        # Seed a v3 event with the exact pre-upgrade fallback identity.
        source_file_id = self.unibase.upsert_source_file(
            self.source.source_id,
            f'file:{unibase.stable_id("opencode", "source-file", "opencode.db")}',
            "opencode_sqlite",
            size=1, mtime_ns=1, scan_generation=1, parser_version=3,
        )
        self.unibase.add_events(self.source.source_id, source_file_id, [{
            "provider": "opencode", "event_key": expected_v3_key, "stream_key": stream_key,
            "timestamp_utc": "2026-07-16T12:00:00Z", "occurred_at": when // 1000,
            "model": "(unknown)", "native_provider_id": "opencode", "semantics": "opencode_recorded",
            "classification": "usage_update", "input_tokens": 10, "cache_read_tokens": 0,
            "cache_write_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0,
            "cost_usd": None, "cost_kind": "unavailable",
        }], 1)
        self.unibase.reconcile_source_files(self.source.source_id, 1, {
            f'file:{unibase.stable_id("opencode", "source-file", "opencode.db")}'
        })

        # Additive Resync (non_destructive=True) must not double-count.
        self.import_source(non_destructive=True)
        rows = self.unibase.active_event_rows("opencode")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["event_key"], expected_v3_key)
        self.assertEqual(rows[0]["model"], "GLM-5")
        self.assertEqual(rows[0]["native_provider_id"], "zai")

        # Also verify blank-ID v2 message with whitespace model.id="  " and modelID="glm"
        # preserves v3's "(unknown)" identity hash while displaying "glm" on Resync.
        self.create_v2_schema()
        self.source_conn.execute("delete from message")
        self.source_conn.execute(
            """
            insert into session_message(id, session_id, type, seq, time_created, time_updated, data)
            values ('', 'blank-sess', 'assistant', 1, ?, ?, ?)
            """,
            (when - 1000, when, json.dumps({
                "model": {"id": "  ", "providerID": "  "},
                "modelID": "glm",
                "providerID": "zai-api",
                "time": {"completed": when},
                "tokens": {"input": 10, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                "cost": 0,
            })),
        )
        self.source_conn.commit()
        self.import_source(non_destructive=True)
        rows = self.unibase.active_event_rows("opencode")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["event_key"], expected_v3_key)
        self.assertEqual(rows[0]["input_tokens"], 10)
        self.assertEqual(rows[0]["model"], "glm")
        self.assertEqual(rows[0]["native_provider_id"], "zai-api")

    def test_session_aggregate_with_enabled_backup_is_not_compared_globally(self):
        self.add_message("live", message_data(input_tokens=5))
        self.source_conn.execute("insert into session values ('live', null, null, 5, 0, 0, 0, 0, 0)")
        self.source_conn.commit()
        backup_path = self.root / "backup.db"
        backup_conn = create_database(backup_path)
        backup_conn.execute("insert into message values ('backup', 'other', 1, 1, ?)", (
            json.dumps(message_data(input_tokens=8)),
        ))
        backup_conn.commit()
        backup_conn.close()
        self.unibase.register_source(unibase.DiscoveredSource(
            "backup", "opencode", "normalized_backup", self.root, "backup", "Backup",
            True, 10, None, None, "ready",
        ))
        opencode_usage.import_opencode_source(
            self.unibase, next(row for row in self.unibase.sources() if row["source_id"] == "backup"), backup_path,
        )
        result = self.import_source()
        self.assertEqual(result["events"], 2)
        self.assertIsNone(result["session_aggregate_mismatch"])

    def test_committed_wal_row_is_visible_read_only(self):
        self.source_conn.execute("pragma wal_autocheckpoint = 0")
        self.add_message("wal-message", message_data(input_tokens=7))

        self.import_source()

        self.assertEqual(self.unibase.active_event_rows("opencode")[0]["input_tokens"], 7)
        with unibase.open_source_sqlite_readonly(self.db_path) as conn:
            self.assertEqual(conn.execute("pragma query_only").fetchone()[0], 1)

    def test_incremental_wal_commit_updates_active_events_and_generation(self):
        self.source_conn.execute("pragma wal_autocheckpoint = 0")
        self.add_message("first", message_data(input_tokens=7))
        self.import_source()
        before = self.db_path.stat()
        generation = self.unibase.settings()["generation"]

        self.add_message("second", message_data(input_tokens=8), updated=1784203210000)
        after = self.db_path.stat()
        self.assertEqual((after.st_size, after.st_mtime_ns), (before.st_size, before.st_mtime_ns))
        self.import_source()

        self.assertEqual(sorted(event["input_tokens"] for event in self.unibase.active_event_rows("opencode")), [7, 8])
        self.assertGreater(self.unibase.settings()["generation"], generation)

    def test_same_size_wal_reuse_with_preserved_mtime_imports_update(self):
        self.source_conn.execute("pragma wal_autocheckpoint = 0")
        self.add_message("message-1", message_data(input_tokens=5))
        self.source_conn.execute("pragma wal_checkpoint(restart)").fetchone()
        self.import_source()
        wal_path = self.db_path.with_name("opencode.db-wal")
        before = wal_path.stat()

        self.add_message("message-1", message_data(input_tokens=9))
        os.utime(wal_path, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = wal_path.stat()
        self.assertEqual((after.st_size, after.st_mtime_ns), (before.st_size, before.st_mtime_ns))
        self.import_source()

        self.assertEqual(self.unibase.active_event_rows("opencode")[0]["input_tokens"], 9)

    def test_unchanged_source_skips_import_and_forced_scan_reprocesses(self):
        self.add_message("message-1", message_data(input_tokens=5))
        self.import_source()
        generation = self.unibase.settings()["generation"]

        unchanged = self.import_source()

        self.assertEqual(unchanged["processed_records"], 0)
        self.assertEqual(unchanged["events"], 1)
        self.assertEqual(self.unibase.settings()["generation"], generation)
        self.assertEqual(self.import_source(force_full_scan=True)["processed_records"], 1)

    def test_old_parser_checkpoint_reimports_history_outside_overlap(self):
        self.add_message("older", message_data(input_tokens=5), updated=1784202800000)
        self.add_message("newer", message_data(input_tokens=6))
        self.import_source()
        with self.unibase.connect() as conn:
            conn.execute(
                "update source_files set parser_version = 2, change_cursor = ?",
                (json.dumps([1784203200000, "cursor:legacy-hashed-id"]),),
            )

        result = self.import_source()

        self.assertEqual(result["processed_records"], 2)
        with self.unibase.connect(readonly=True) as conn:
            self.assertEqual(conn.execute("select parser_version from source_files").fetchone()[0], 4)

    def test_late_update_and_deletion_reconciliation(self):
        self.add_message("message-1", message_data(input_tokens=5), updated=1784203200000)
        self.add_message("message-2", message_data(input_tokens=6), updated=1784203210000)
        self.import_source()
        self.assertEqual(len(self.unibase.active_event_rows("opencode")), 2)

        self.add_message("message-1", message_data(input_tokens=9), updated=1784203220000)
        self.source_conn.execute("delete from message where id = 'message-2'")
        self.source_conn.commit()
        self.import_source()

        events = self.unibase.active_event_rows("opencode")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["input_tokens"], 9)

    def test_message_that_loses_usage_eligibility_is_removed(self):
        self.add_message("message-1", message_data(input_tokens=5), updated=1784203200000)
        self.import_source()
        self.assertEqual(len(self.unibase.active_event_rows("opencode")), 1)

        ineligible = message_data(input_tokens=0)
        ineligible["role"] = "user"
        self.add_message("message-1", ineligible, updated=1784203220000)
        self.import_source()

        self.assertEqual(self.unibase.active_event_rows("opencode"), [])

    def test_failed_reconciliation_can_retry_source_deletion(self):
        self.add_message("message-1", message_data(input_tokens=5))
        self.import_source()
        self.source_conn.execute("delete from message")
        self.source_conn.commit()

        with patch.object(self.unibase, "reconcile_source_files", side_effect=RuntimeError("projection failed")):
            with self.assertRaisesRegex(RuntimeError, "projection failed"):
                self.import_source()
        self.assertEqual(len(self.unibase.active_event_rows("opencode")), 1)
        self.assertTrue(self.unibase.sources("opencode")[0]["stale"])

        self.import_source()

        self.assertEqual(self.unibase.active_event_rows("opencode"), [])

    def test_replaced_database_resets_incremental_cursor(self):
        self.add_message("old-message", message_data(input_tokens=5), updated=1784203200000)
        self.import_source()
        self.source_conn.close()
        for path in (self.db_path, Path(str(self.db_path) + "-wal"), Path(str(self.db_path) + "-shm")):
            path.unlink(missing_ok=True)
        self.source_conn = create_database(self.db_path)
        self.add_message("replacement-message", message_data(input_tokens=9), updated=1784203100000)

        self.import_source()

        events = self.unibase.active_event_rows("opencode")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["input_tokens"], 9)

    def test_in_place_replacement_imports_missing_older_messages(self):
        self.add_message("old-message", message_data(input_tokens=5), updated=1784203200000)
        self.import_source()
        self.source_conn.execute("delete from message")
        self.source_conn.commit()
        self.add_message("older-replacement", message_data(input_tokens=7), updated=1784203100000)
        self.add_message("newer-replacement", message_data(input_tokens=9), updated=1784203300000)

        self.import_source()

        self.assertEqual(
            sorted(row["input_tokens"] for row in self.unibase.active_event_rows("opencode")),
            [7, 9],
        )

    def test_incremental_cursor_does_not_store_raw_message_id(self):
        self.add_message("raw-private-message-id", message_data(input_tokens=5))

        self.import_source()

        with self.unibase.connect(readonly=True) as conn:
            cursor = conn.execute("select change_cursor from source_files").fetchone()[0]
        self.assertNotIn("raw-private-message-id", cursor)

    def test_unknown_schema_marks_source_stale_and_retains_committed_data(self):
        self.add_message("message-1", message_data(input_tokens=5))
        self.import_source()
        self.source_conn.close()
        self.source_conn = sqlite3.connect(self.db_path)
        self.source_conn.execute("alter table message rename to message_old")
        self.source_conn.commit()

        with self.assertRaises(RuntimeError):
            self.import_source()

        self.assertEqual(len(self.unibase.active_event_rows("opencode")), 1)
        source_row = self.unibase.sources("opencode")[0]
        self.assertTrue(source_row["stale"])
        self.assertNotIn(str(self.root), source_row["error"])

    def test_resolve_db_precedence(self):
        self.assertEqual(
            opencode_usage.resolve_opencode_db("/tmp/cli.db", {"OPENCODE_USAGE_DB": "/tmp/env.db"}),
            Path("/tmp/cli.db"),
        )
        self.assertEqual(
            opencode_usage.resolve_opencode_db(None, {"OPENCODE_USAGE_DB": "/tmp/env.db"}),
            Path("/tmp/env.db"),
        )


if __name__ == "__main__":
    unittest.main()
