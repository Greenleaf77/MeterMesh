import errno
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import antigravity_usage
import unibase


def usage(step_index=4, **values):
    return {
        "step_index": step_index,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "created_at": "2026-11-29T08:27:12Z",
        "model": "gemini-4-neon-high",
        "input_tokens": 3563,
        "cache_read_tokens": 16430,
        "output_tokens": 211,
        **values,
    }


def json_line(item):
    return json.dumps(item).encode("utf-8") + b"\n"


def write_transcript(root, conversation_id, *items):
    path = root / "brain" / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(map(json_line, items)))
    return path


def register_source(database, root, kind="live"):
    database.register_source(unibase.DiscoveredSource(
        "agy-source", "antigravity", kind, root, kind, "Antigravity",
        True, 1000, None, None, "not_indexed",
    ))
    return database.sources("antigravity")[0]


class AntigravityUsageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.root = self.home / "antigravity"
        self.db = unibase.Unibase(self.home / "unibase.sqlite3")
        self.source = register_source(self.db, self.root)

    def import_source(self, **kwargs):
        return antigravity_usage.import_antigravity_source(self.db, self.source, **kwargs)

    def active_input_tokens(self):
        return {row["input_tokens"] for row in self.db.active_event_rows("antigravity")}

    def test_parses_billable_tokens_and_normalizes_gemini_model(self):
        event = antigravity_usage.parse_unibase_event(
            usage(created_at="2026-11-29T11:27:12+03:00"), "private-conversation",
        )

        self.assertEqual(event, {
            "provider": "antigravity",
            "stream_key": unibase.stable_id("antigravity", "session", "private-conversation"),
            "event_key": unibase.stable_id("antigravity", "event", "private-conversation", 4),
            "timestamp_utc": "2026-11-29T08:27:12Z",
            "occurred_at": 1795940832,
            "model": "gemini-4-neon",
            "native_provider_id": "google",
            "semantics": "antigravity_transcript",
            "classification": "usage_update",
            "input_tokens": 3563,
            "cache_read_tokens": 16430,
            "cache_write_tokens": 0,
            "output_tokens": 211,
            "reasoning_tokens": 0,
            "cost_usd": None,
            "cost_kind": "unavailable",
        })

    def test_supports_effort_suffixes_native_providers_and_optional_fields(self):
        for model, normalized, provider in (
            ("gemini-4-hydrogen-medium", "gemini-4-hydrogen", "google"),
            ("gemini-3.8-flash-XHIGH", "gemini-3.8-flash", "google"),
            ("claude-opus-low", "claude-opus", "anthropic"),
            ("claude-opus-max", "claude-opus", "anthropic"),
            ("gpt-6-astra-fast", "gpt-6-astra-fast", "openai"),
            ("custom-minimal", "custom", "antigravity"),
            ("", "(unknown)", "antigravity"),
        ):
            with self.subTest(model=model):
                event = antigravity_usage.parse_unibase_event(usage(
                    model=model, reasoning_tokens=12, cache_creation_input_tokens=5,
                ), "conversation")
                self.assertEqual(event["model"], normalized)
                self.assertEqual(event["native_provider_id"], provider)
                self.assertEqual(event["cache_write_tokens"], 5)
                self.assertEqual(event["reasoning_tokens"], 12)
                self.assertEqual(event["output_tokens"], 211)

    def test_fallback_identity_is_stable_and_includes_timestamp_and_tokens(self):
        record = usage(
            None, created_at=None, timestamp="2026-11-29T08:27:12.524Z",
            cache_write_tokens=9, thinking_tokens=12,
        )
        parse = antigravity_usage.parse_unibase_event
        event = parse(record, "conversation")
        self.assertEqual(event["timestamp_utc"], "2026-11-29T08:27:12.524000Z")
        self.assertEqual(event["cache_write_tokens"], 9)
        self.assertEqual(event["reasoning_tokens"], 12)
        self.assertEqual(parse({**record, "content": "irrelevant"}, "conversation"), event)
        self.assertNotEqual(
            parse({**record, "timestamp": "2026-11-29T08:27:12.525Z"}, "conversation")["event_key"],
            event["event_key"],
        )
        self.assertNotEqual(
            parse({**record, "output_tokens": 219}, "conversation")["event_key"],
            event["event_key"],
        )
        self.assertNotEqual(parse(record, "another")["event_key"], event["event_key"])

    def test_rejects_records_without_billable_tokens_or_a_valid_timestamp(self):
        for item in (
            [],
            usage(created_at="invalid"),
            usage(input_tokens=0, cache_read_tokens=0, output_tokens=0, reasoning_tokens=5),
        ):
            with self.subTest(item=item):
                self.assertIsNone(antigravity_usage.parse_unibase_event(item, "conversation"))

    def test_import_stores_no_conversation_path_or_transcript_payload(self):
        conversation = "private-conversation-id"
        path = write_transcript(
            self.root, conversation,
            {"source": "USER", "content": "private prompt"},
            usage(content="private response", thinking="private thinking", tool_calls=[{"args": "private tool"}]),
        )

        self.assertEqual(self.import_source()["events"], 1)

        with self.db.connect(readonly=True) as conn:
            stored = "\n".join(conn.iterdump())
        for secret in (
            conversation, str(path), ".system_generated", "private prompt", "private response",
            "private thinking", "private tool",
        ):
            self.assertNotIn(secret, stored)
        relative = path.relative_to(self.root).as_posix()
        self.assertEqual(
            self.db.source_file_keys(self.source["source_id"]),
            {f'file:{unibase.stable_id("antigravity", "source-file", relative)}'},
        )

    def test_appends_only_new_complete_lines(self):
        path = write_transcript(self.root, "conversation", usage(1, input_tokens=1))
        self.assertEqual(self.import_source()["processed_records"], 1)
        self.assertEqual(self.import_source()["scanned_files"], 0)
        offset = path.stat().st_size
        split_line = json_line(usage(2, input_tokens=2))
        with path.open("ab") as handle:
            handle.write(split_line[:30])

        self.assertEqual(self.import_source()["processed_records"], 0)
        checkpoint, = self.db.file_checkpoints(self.source["source_id"]).values()
        self.assertEqual(checkpoint["complete_offset"], offset)

        with path.open("ab") as handle:
            handle.write(split_line[30:-1])
        self.assertEqual(self.import_source()["processed_records"], 0)
        self.assertEqual(self.active_input_tokens(), {1})
        with path.open("ab") as handle:
            handle.write(b"\ninvalid JSON\n")
            handle.write(json_line(usage(3, input_tokens=3)))

        self.assertEqual(self.import_source()["processed_records"], 2)
        self.assertEqual(self.active_input_tokens(), {1, 2, 3})

    def test_truncation_and_growing_prefix_rewrites_remove_old_occurrences(self):
        path = write_transcript(self.root, "conversation", usage(1, input_tokens=1), usage(2, input_tokens=2))
        self.import_source()

        path.write_bytes(json_line(usage(3, input_tokens=3)))
        self.assertEqual(self.import_source()["processed_records"], 1)
        self.assertEqual(self.active_input_tokens(), {3})

        path.write_bytes(json_line(usage(4, input_tokens=4)) + json_line(usage(5, input_tokens=5)))
        self.assertEqual(self.import_source()["processed_records"], 2)
        self.assertEqual(self.active_input_tokens(), {4, 5})

    def test_forced_scan_can_replace_unchanged_file_metadata(self):
        path = write_transcript(self.root, "conversation", usage(1, input_tokens=1))
        self.import_source()
        stat = path.stat()
        path.write_bytes(json_line(usage(2, input_tokens=2)))
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.assertEqual(path.stat().st_size, stat.st_size)

        self.assertEqual(self.import_source()["processed_records"], 0)
        self.assertEqual(self.import_source(force_full_scan=True)["processed_records"], 1)
        self.assertEqual(self.active_input_tokens(), {2})

    def test_non_destructive_import_preserves_rewritten_and_deleted_history_until_complete_scan(self):
        rewritten = write_transcript(self.root, "rewritten", usage(1, input_tokens=1), usage(2, input_tokens=2))
        deleted = write_transcript(self.root, "deleted", usage(3, input_tokens=3))
        self.import_source()
        rewritten.write_bytes(json_line(usage(4, input_tokens=4)))
        deleted.unlink()

        self.import_source(non_destructive=True)

        self.assertEqual(self.active_input_tokens(), {1, 2, 3, 4})
        self.assertTrue(self.db.sources("antigravity")[0]["stale"])

        self.import_source()

        self.assertEqual(self.active_input_tokens(), {4})
        self.assertEqual(len(self.db.source_file_keys(self.source["source_id"])), 1)
        self.assertFalse(self.db.sources("antigravity")[0]["stale"])

    def test_failed_scan_rolls_back_and_reports_no_transcript_path(self):
        first = write_transcript(self.root, "a", usage(1, input_tokens=1))
        second = write_transcript(self.root, "z-private-conversation", usage(2, input_tokens=2))
        self.import_source()
        for path in (first, second):
            with path.open("ab") as handle:
                handle.write(json_line(usage(3, input_tokens=3)))
        original_open = Path.open
        resolved_second = second.resolve()

        def fail_second(path, *args, **kwargs):
            if path == resolved_second:
                raise PermissionError(errno.EACCES, "Permission denied", str(path))
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", autospec=True, side_effect=fail_second):
            with self.assertRaises(PermissionError):
                self.import_source()

        self.assertEqual(self.active_input_tokens(), {1, 2})
        error = self.db.sources("antigravity")[0]["error"]
        self.assertNotIn("z-private-conversation", error)
        self.assertNotIn(str(second), error)
        self.assertEqual(self.import_source()["processed_records"], 2)
        self.assertEqual(self.active_input_tokens(), {1, 2, 3})

    def test_explicit_extra_roots_have_separate_checkpoints_and_deduplicate_by_step(self):
        cli = self.home / "antigravity-cli"
        acp = self.home / "antigravity-acp"
        primary_path = write_transcript(self.root, "shared", usage(1, input_tokens=1))
        cli_path = write_transcript(cli, "shared", usage(1, input_tokens=1), usage(2, input_tokens=2))
        acp_path = write_transcript(acp, "different", usage(1, input_tokens=3))
        relative = primary_path.relative_to(self.root).as_posix()
        cli_key = (
            f'external:{unibase.stable_id("antigravity", "root", str(cli.resolve()))}:'
            f'{unibase.stable_id("antigravity", "source-file", relative)}'
        )

        entries = antigravity_usage.antigravity_usage_files(self.root, extra_roots=[cli, acp, cli, self.root])
        self.assertEqual([entry[0] for entry in entries], sorted([primary_path, cli_path, acp_path]))
        self.assertEqual({path: key for path, key, _ in entries}[cli_path], cli_key)
        result = self.import_source(extra_roots=[cli, acp])
        self.assertEqual(result["files"], 3)
        self.assertEqual(result["processed_records"], 4)
        self.assertEqual(result["events"], 3)
        self.assertEqual(self.active_input_tokens(), {1, 2, 3})
        primary_path.unlink()
        self.assertEqual(self.import_source(extra_roots=[cli, acp])["events"], 3)

    def test_default_extras_work_without_primary_and_are_live_only(self):
        primary = self.home / ".gemini" / "antigravity"
        cli = self.home / ".gemini" / "antigravity-cli"
        acp_base = self.home / ".t3" / "userdata" / "providers" / "antigravity"
        first_acp, second_acp = (acp_base / name / "antigravity-acp" for name in ("a", "b"))
        for index, root in enumerate((cli, second_acp, first_acp)):
            write_transcript(root, f"conversation-{index}", usage(input_tokens=index + 1))
        self.root.mkdir()
        self.source = register_source(self.db, primary)
        with patch.object(Path, "home", return_value=self.home), patch.dict(os.environ, clear=True):
            self.assertEqual(
                antigravity_usage.default_antigravity_extra_roots(primary),
                [cli, first_acp, second_acp],
            )
            self.assertEqual(antigravity_usage.default_antigravity_extra_roots(self.root), [])
            self.assertEqual(self.import_source()["events"], 3)
            with self.assertRaises(FileNotFoundError):
                self.import_source(extra_roots=[])
            no_extras = {**self.source, "kind": "legacy_backup"}
            with self.assertRaises(FileNotFoundError):
                antigravity_usage.import_antigravity_source(self.db, no_extras)
        self.assertEqual(self.active_input_tokens(), {1, 2, 3})

    def test_checkpoint_without_model_inherits_session_model_on_full_and_incremental_scans(self):
        checkpoint = {
            "step_index": 5,
            "source": "SYSTEM",
            "type": "CHECKPOINT",
            "status": "DONE",
            "created_at": "2026-11-29T08:30:00Z",
            "input_tokens": 8819,
            "cache_read_tokens": 509765,
            "output_tokens": 3034,
        }
        path = write_transcript(
            self.root, "checkpoint-session",
            usage(4, model="gemini-4-neon-high", input_tokens=100),
            checkpoint,
        )
        self.assertEqual(self.import_source()["events"], 2)
        rows = sorted(self.db.active_event_rows("antigravity"), key=lambda row: row["input_tokens"])
        self.assertEqual([row["model"] for row in rows], ["gemini-4-neon", "gemini-4-neon"])
        self.assertEqual([row["native_provider_id"] for row in rows], ["google", "google"])

        # Incremental append of another model-less checkpoint reuses the prefix session model.
        appended_checkpoint = {**checkpoint, "step_index": 6, "input_tokens": 200}
        with path.open("ab") as handle:
            handle.write(json_line(appended_checkpoint))
        self.assertEqual(self.import_source()["processed_records"], 1)
        rows = sorted(self.db.active_event_rows("antigravity"), key=lambda row: row["input_tokens"])
        self.assertEqual([row["model"] for row in rows], ["gemini-4-neon", "gemini-4-neon", "gemini-4-neon"])
        self.assertEqual([row["native_provider_id"] for row in rows], ["google", "google", "google"])

    def test_data_directory_override_is_expanduser_aware(self):
        with patch.object(Path, "home", return_value=self.home):
            self.assertEqual(antigravity_usage.resolve_antigravity_dir(environ={}), self.home / ".gemini" / "antigravity")
        env = {"ANTIGRAVITY_DATA_DIR": "~/agy"}
        with patch.dict(os.environ, {"HOME": str(self.home)}):
            self.assertEqual(antigravity_usage.resolve_antigravity_dir(environ=env), self.home / "agy")
            self.assertEqual(antigravity_usage.resolve_antigravity_dir("~/cli", env), self.home / "cli")

    @unittest.skipUnless(os.environ.get("METERMESH_ANTIGRAVITY_SMOKE") == "1", "opt-in local transcript smoke test")
    def test_local_installations_ingest_into_temporary_database(self):
        primary = unibase.default_antigravity_data_dir()
        source = register_source(self.db, primary)

        result = antigravity_usage.import_antigravity_source(self.db, source)

        rows = self.db.active_event_rows("antigravity")
        conversations = len({row["stream_key"] for row in rows})
        self.assertGreater(result["events"], 0)
        self.assertTrue(self.db.integrity_check())
        self.assertEqual(antigravity_usage.import_antigravity_source(self.db, source)["processed_records"], 0)
        print(f"Antigravity live smoke: {result['events']} events across {conversations} conversations ({result['files']} files)")


if __name__ == "__main__":
    unittest.main()
