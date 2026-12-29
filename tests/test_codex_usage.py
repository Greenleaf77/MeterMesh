import hashlib
import os
import json
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path, PureWindowsPath

import codex_usage
import dashboard_api
import local_archives
import unibase


def usage(input_tokens, cached=0, output=0, reasoning=0):
    return {
        "input_tokens": input_tokens,
        "cached_input_tokens": cached,
        "output_tokens": output,
        "reasoning_output_tokens": reasoning,
    }


def session_meta(session_id, model="gpt-test"):
    return {"timestamp": "2026-07-16T11:59:00Z", "type": "session_meta", "payload": {"type": "session_meta", "id": session_id, "model": model}}


def exact(timestamp, response_id, token_usage):
    return {"timestamp": timestamp, "type": "event_msg", "payload": {"type": "raw_response_completed", "response_id": response_id, "token_usage": token_usage}}


def turn_context(timestamp, model):
    return {"timestamp": timestamp, "type": "turn_context", "payload": {"model": model}}


def token(timestamp, last, total=None, rate_limits=None):
    return {
        "timestamp": timestamp,
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {"last_token_usage": last, "total_token_usage": total or last},
            "rate_limits": rate_limits,
        },
    }


def write_rows(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def write_state(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path, factory=unibase.ClosingConnection) as conn:
        conn.execute("create table threads (id text primary key, rollout_path text, model text)")
        conn.executemany("insert into threads values (?, ?, ?)", rows)


class CodexUsageAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.codex_root = self.root / ".codex"
        self.unibase = unibase.Unibase(self.root / "metermesh" / "unibase.sqlite3")
        self.source = unibase.DiscoveredSource(
            "codex-live", "codex", "live", self.codex_root, "live", "Live Codex",
            True, 1000, None, None, "not_indexed",
        )
        self.unibase.register_source(self.source)

    def import_source(self):
        return codex_usage.import_codex_source(
            self.unibase,
            self.unibase.sources("codex")[0],
        )

    def compress(self, path):
        compressed = Path(str(path) + ".zst")
        with compressed.open("wb") as handle:
            subprocess.run(["zstd", "-q", "-c", str(path)], stdout=handle, check=True)
        return compressed

    @unittest.skipUnless(shutil.which("zstd"), "zstd CLI required")
    def test_compressed_rollout_replays_metadata_header_in_one_pass(self):
        path = self.codex_root / "sessions" / "rollout-test.jsonl"
        rows = [
            token("2026-07-16T12:00:00Z", usage(7)),
            *([{}] * 78),
            session_meta("selected-session", "gpt-header"),
            session_meta("later-session", "gpt-later"),
            token("2026-07-16T12:01:00Z", usage(11)),
        ]
        write_rows(path, rows)
        compressed = self.compress(path)
        path.unlink()
        write_state(self.codex_root / "state_5.sqlite", [("test", str(path), "gpt-state")])

        with patch.object(codex_usage, "open_rollout_text", wraps=codex_usage.open_rollout_text) as opened:
            result = self.import_source()

        self.assertEqual(result["processed_lines"], 82)
        self.assertEqual(result["events"], 2)
        events = self.unibase.active_event_rows("codex")
        self.assertEqual([event["model"] for event in events], ["gpt-state", "gpt-later"])
        self.assertEqual(
            {event["stream_key"] for event in events},
            {unibase.stable_id("codex", "stream", "selected-session")},
        )
        opened.assert_called_once_with(compressed)

    @unittest.skipUnless(shutil.which("zstd"), "zstd CLI required")
    def test_compression_migration_preserves_checkpoint_and_events(self):
        path = self.codex_root / "sessions" / "rollout-test.jsonl"
        write_rows(path, [session_meta("test"), token("2026-07-16T12:00:00Z", usage(7))])
        write_state(self.codex_root / "state_5.sqlite", [("test", str(path), "gpt-test")])
        self.import_source()
        original = self.unibase.active_event_rows("codex")
        keys = self.unibase.source_file_keys("codex-live")
        self.compress(path)
        self.import_source()  # Both formats exist: prefer the original, once.
        self.assertEqual(self.unibase.source_file_keys("codex-live"), keys)
        path.unlink()
        self.import_source()
        self.assertEqual(self.unibase.source_file_keys("codex-live"), keys)
        event = self.unibase.active_event_rows("codex")
        self.assertEqual(
            [{key: value for key, value in row.items() if key != "generation"} for row in event],
            [{key: value for key, value in row.items() if key != "generation"} for row in original],
        )
        self.assertFalse(self.unibase.sources("codex")[0]["stale"])
        with patch.object(codex_usage, "_file_hash", wraps=codex_usage._file_hash) as hashed:
            self.import_source()
            hashed.assert_not_called()

    @unittest.skipUnless(shutil.which("zstd"), "zstd CLI required")
    def test_compressed_archive_external_and_duplicate_history(self):
        paths = [self.codex_root / "sessions" / "rollout-live.jsonl",
                 self.codex_root / "archived_sessions" / "rollout-archive.jsonl",
                 self.root / ".codex-work" / "sessions" / "rollout-external.jsonl"]
        for path in paths:
            write_rows(path, [session_meta("shared"), token("2026-07-16T12:00:00Z", usage(7))])
            self.compress(path)
            path.unlink()
        write_state(self.codex_root / "state_5.sqlite", [
            ("archive", str(paths[1]), "gpt-test"),
            ("external", str(paths[2]) + ".zst", "gpt-test"),
        ])
        self.import_source()
        self.assertEqual(len(self.unibase.source_file_keys("codex-live")), 3)
        self.assertEqual(len(self.unibase.active_event_rows("codex")), 1)
        self.assertFalse(self.unibase.sources("codex")[0]["stale"])

    @unittest.skipUnless(shutil.which("zstd"), "zstd CLI required")
    def test_corrupt_compressed_rollout_rolls_back_import(self):
        path = self.codex_root / "sessions" / "rollout-test.jsonl"
        write_rows(path, [session_meta("test"), token("2026-07-16T12:00:00Z", usage(7))])
        self.import_source()
        original = self.unibase.active_event_rows("codex")
        compressed = self.compress(path)
        path.unlink()
        compressed.write_bytes(compressed.read_bytes()[:-5])
        with self.assertRaisesRegex(RuntimeError, "decompress"):
            dashboard_api.import_registered_source(self.unibase, self.unibase.sources("codex")[0])
        self.assertEqual(self.unibase.active_event_rows("codex"), original)

    def test_missing_compressed_file_is_not_a_missing_zstd_command(self):
        with patch.object(codex_usage.subprocess, "Popen") as launch:
            with self.assertRaises(FileNotFoundError):
                with codex_usage.open_rollout_text(self.root / "rollout-gone.jsonl.zst"):
                    self.fail("missing file opened")
            launch.assert_not_called()

    def test_zstd_reads_binary_stdin_without_filename(self):
        path = self.root / "rollout-test.jsonl.zst"
        path.write_bytes(b"compressed")
        with patch.object(codex_usage.subprocess, "Popen") as launch:
            launch.return_value.wait.return_value = 0
            with codex_usage.open_rollout_text(path):
                args, kwargs = launch.call_args
                self.assertEqual(args[0], ["zstd", "-d", "-c", "-q"])
                self.assertEqual(kwargs["stdin"].name, str(path))
                self.assertEqual(kwargs["stdin"].mode, "rb")
            self.assertTrue(kwargs["stdin"].closed)

    def test_windows_alias_keys_and_ordinary_hashes(self):
        for ordinary, extended in [
            (r"C:\home", r"\\?\C:\home"),
            (r"\\server\share\home", r"\\?\UNC\server\share\home"),
        ]:
            with self.subTest(root=ordinary):
                root = PureWindowsPath(ordinary) / "sessions"
                alias = PureWindowsPath(extended) / "sessions"
                path = root / "rollout-a.jsonl"
                other = alias / path.name
                self.assertEqual(codex_usage._path_key(other), path)
                expected = hashlib.sha256(f"codex:rollout:{path}".encode()).hexdigest()
                with patch.object(Path, "resolve", return_value=other.with_suffix(".jsonl.zst")):
                    self.assertEqual(codex_usage.rollout_id_hash(self.root), expected)
                key = codex_usage._StateRollout(other, alias, "model").external_key()
                self.assertEqual(key, codex_usage._StateRollout(path, root, "model").external_key())
                for distinct in (root.parent / "archived_sessions", root.parent / "work" / "sessions"):
                    self.assertNotEqual(key, codex_usage._StateRollout(distinct / path.name, distinct, "model").external_key())
        device = PureWindowsPath(r"\\?\Volume{abcd}\sessions\rollout-a.jsonl")
        self.assertEqual(codex_usage._path_key(device), device)

    def test_v4_upgrade_repairs_fallback_and_reconciles_stale_alias(self):
        path = self.codex_root / "sessions" / "rollout-a.jsonl"
        write_rows(path, [session_meta("a", None), token("2026-07-16T12:00:00Z", usage(7))])
        with patch.object(codex_usage, "PARSER_VERSION", 4):
            self.import_source()
        self.unibase.upsert_source_file("codex-live", "external:old:alias", "codex_rollout",
                                        size=1, mtime_ns=1, parser_version=4)
        state_path = "\\\\?\\" + str(path) if os.name == "nt" else str(path)
        write_state(self.codex_root / "state_5.sqlite", [("a", state_path, "gpt-state")])
        self.assertEqual(codex_usage.PARSER_VERSION, 5 if os.name == "nt" else 4)
        with patch.object(codex_usage, "PARSER_VERSION", 5):
            result = self.import_source()
            self.assertEqual((result["files"], result["scanned_files"]), (1, 1))
            self.assertEqual(self.unibase.active_event_rows("codex")[0]["model"], "gpt-state")
            self.assertEqual(len(self.unibase.source_file_keys("codex-live")), 1)
            self.assertEqual(self.import_source()["scanned_files"], 0)

    def test_aliases_keep_known_state_model_in_either_order(self):
        path = PureWindowsPath(r"C:\home\sessions\rollout-a.jsonl")
        alias = PureWindowsPath(r"\\?\C:\home\sessions\rollout-a.jsonl")
        for index, missing in enumerate((None, "", "(unknown)")):
            for reverse in (False, True):
                state = self.root / f"state-{index}-{reverse}.sqlite"
                rows = [("a", str(alias), "gpt-known"), ("b", str(path), missing)]
                write_state(state, rows[::-1] if reverse else rows)
                with patch.object(codex_usage, "_validated_state_rollout",
                                  side_effect=lambda value: (PureWindowsPath(value), PureWindowsPath(value).parent)):
                    entries, complete = codex_usage._state_rollouts(state)
                self.assertTrue(complete)
                self.assertEqual(list(entries), [path])
                self.assertEqual(entries[path].model, "gpt-known")
                self.assertEqual(entries[path].path, alias)

    def test_v5_retries_missing_state_for_unchanged_changed_and_new_files(self):
        state = self.codex_root / "state_5.sqlite"
        paths = [self.codex_root / "sessions" / f"rollout-{n}.jsonl" for n in range(3)]
        for n, path in enumerate(paths[:2]):
            write_rows(path, [token("2026-07-16T12:00:00Z", usage(n + 1))])
        write_state(state, [("a", str(paths[0]), "gpt-original")])
        with patch.object(codex_usage, "PARSER_VERSION", 4):
            self.import_source()
        state.rename(state.with_suffix(".offline"))
        write_rows(paths[1], [token("2026-07-16T12:00:00Z", usage(22))])
        write_rows(paths[2], [token("2026-07-16T12:00:00Z", usage(3))])

        def models():
            return {r["input_tokens"]: r["model"] for r in self.unibase.active_event_rows("codex")}

        with patch.object(codex_usage, "PARSER_VERSION", 5):
            self.assertEqual(self.import_source()["scanned_files"], 2)
            self.assertEqual(models(), {1: "gpt-original", 22: "(unknown)", 3: "(unknown)"})
            with patch.object(codex_usage, "_file_hash", side_effect=AssertionError):
                self.assertEqual(self.import_source()["scanned_files"], 0)
            # A missing unrelated rollout must not block recovery for valid entries.
            missing = self.root / "work" / "sessions" / "rollout-missing.jsonl"
            write_state(state, [(str(n), str(path), f"gpt-{n}") for n, path in enumerate([*paths, missing])])
            self.assertEqual(self.import_source()["scanned_files"], 3)
            self.assertEqual(models(), {1: "gpt-0", 22: "gpt-1", 3: "gpt-2"})
            with patch.object(codex_usage, "_file_hash", side_effect=AssertionError):
                self.assertEqual(self.import_source()["scanned_files"], 0)
            self.assertEqual(codex_usage.import_codex_source(
                self.unibase, self.unibase.sources("codex")[0], force_full_scan=True,
            )["scanned_files"], 3)

    @unittest.skipUnless(os.name == "nt" and shutil.which("zstd"), "Windows and zstd CLI required")
    def test_windows_extended_compressed_inventory_and_long_external_path(self):
        path = self.codex_root / "sessions" / "rollout-a.jsonl"
        alias = Path("\\\\?\\" + str(path))
        long_path = Path("\\\\?\\" + str(self.root)) / "archived_sessions" / ("a" * 150) / ("b" * 120) / path.name
        for index, target in enumerate((path, long_path)):
            compressed = target.with_suffix(".jsonl.zst")
            compressed.parent.mkdir(parents=True, exist_ok=True)
            row = token("2026-07-16T12:00:00Z", usage(7 + index))
            with compressed.open("wb") as output:
                subprocess.run(["zstd", "-q", "-c"], input=json.dumps(row).encode(), stdout=output, check=True)
        write_state(self.codex_root / "state_5.sqlite", [
            ("a", str(alias), "gpt-a"), ("b", str(long_path), "gpt-b"),
            ("c", str(long_path)[4:], "gpt-b"),
        ])
        self.assertEqual(self.import_source()["files"], 2)
        self.assertEqual({r["model"] for r in self.unibase.active_event_rows("codex")}, {"gpt-a", "gpt-b"})
        raw = list(local_archives._raw_files(self.unibase.sources("codex")[0], None))
        self.assertEqual({k for k, _, _ in raw}, self.unibase.source_file_keys("codex-live"))
        self.assertEqual([model for _, _, model in raw], ["gpt-a", "gpt-b"])
        self.assertEqual(raw[1][1], long_path.with_suffix(".jsonl.zst"))
        self.assertEqual(self.import_source()["scanned_files"], 0)

    def test_compressed_sibling_cannot_escape_state_root(self):
        path = self.root / "work" / "sessions" / "rollout-a.jsonl"
        path.parent.mkdir(parents=True)
        outside = self.root / "other" / "sessions" / "rollout-a.jsonl.zst"
        outside.parent.mkdir(parents=True)
        outside.write_bytes(b"outside")
        try:
            path.with_suffix(".jsonl.zst").symlink_to(outside)
        except OSError as exc:
            self.skipTest(str(exc))
        write_state(self.codex_root / "state_5.sqlite", [("a", str(path), "gpt-state")])
        source = self.unibase.sources("codex")[0]
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            codex_usage.import_codex_source(self.unibase, source, require_state_inventory=True)
        self.assertEqual(list(local_archives._raw_files(source, None)), [])

    def test_missing_zstd_reports_actionable_error(self):
        path = self.codex_root / "sessions" / "rollout-test.jsonl.zst"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"compressed data")
        with patch.object(codex_usage.subprocess, "Popen", side_effect=FileNotFoundError):
            with self.assertRaisesRegex(RuntimeError, "requires the zstd command"):
                self.import_source()

    def test_identical_and_prefix_copies_are_consolidated(self):
        first = [session_meta("session-1"), token("2026-07-16T12:00:00Z", usage(10, 2, 3), rate_limits={"used": 1})]
        write_rows(self.codex_root / "sessions" / "a" / "rollout-a.jsonl", first)
        write_rows(self.codex_root / "sessions" / "b" / "rollout-b.jsonl", first + [token("2026-07-16T12:01:00Z", usage(20, 4, 5), rate_limits={"used": 2})])

        result = self.import_source()
        events = self.unibase.active_event_rows("codex")

        self.assertEqual(result["events"], 2)
        self.assertEqual(len(events), 2)
        self.assertEqual(sum(row["input_tokens"] for row in events), 24)
        with self.unibase.connect(readonly=True) as conn:
            self.assertEqual(conn.execute("select count(*) from event_occurrences").fetchone()[0], 3)

    def test_only_token_count_events_are_imported(self):
        rows = [
            session_meta("session-1"),
            exact("2026-07-16T12:00:00Z", "response-1", usage(10, 2, 3)),
            token("2026-07-16T12:00:01Z", usage(5, 1, 2), rate_limits={"used": 1}),
        ]
        path = self.codex_root / "sessions" / "a" / "rollout-a.jsonl"
        write_rows(path, rows)

        result = self.import_source()
        events = self.unibase.active_event_rows("codex")

        self.assertEqual(result["token_count_events"], 1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["input_tokens"], 4)

    def test_subagent_session_identity_is_not_parent_identity(self):
        write_rows(self.codex_root / "sessions" / "parent" / "rollout-parent.jsonl", [session_meta("parent"), token("2026-07-16T12:00:00Z", usage(5), rate_limits={"used": 1})])
        write_rows(self.codex_root / "sessions" / "child" / "rollout-child.jsonl", [session_meta("child"), token("2026-07-16T12:01:00Z", usage(7), rate_limits={"used": 2})])

        self.import_source()

        self.assertEqual(len({row["stream_key"] for row in self.unibase.active_event_rows("codex")}), 2)

    def test_source_file_registry_does_not_store_rollout_names(self):
        path = self.codex_root / "sessions" / "private-project" / "rollout-private-session-uuid.jsonl"
        write_rows(path, [session_meta("private-session"), token("2026-07-16T12:00:00Z", usage(5))])

        self.import_source()

        with self.unibase.connect(readonly=True) as conn:
            stored = " ".join(row[0] for row in conn.execute("select relative_path from source_files"))
        self.assertNotIn("private-project", stored)
        self.assertNotIn("private-session", stored)
        self.assertNotIn("rollout-", stored)

    def test_changed_rollout_reconciles_old_occurrences(self):
        path = self.codex_root / "sessions" / "a" / "rollout-a.jsonl"
        write_rows(path, [session_meta("session-1"), token("2026-07-16T12:00:00Z", usage(5), rate_limits={"used": 1})])
        self.import_source()
        write_rows(path, [session_meta("session-1"), token("2026-07-16T12:00:00Z", usage(9), rate_limits={"used": 2})])

        self.import_source()

        events = self.unibase.active_event_rows("codex")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["input_tokens"], 9)

    def test_historical_models_override_current_thread_model(self):
        path = self.codex_root / "sessions" / "a" / "rollout-a.jsonl"
        write_rows(path, [
            session_meta("session-1", "gpt-6-astra"),
            token("2026-09-23T12:00:00Z", usage(10, 2, 3)),
            turn_context("2026-09-28T12:00:00Z", "gpt-6-sol"),
            token("2026-09-28T12:00:01Z", usage(20, 4, 5)),
            turn_context("2026-09-30T12:00:00Z", "gpt-6.1-sol"),
            token("2026-09-30T12:00:01Z", usage(30, 6, 7)),
        ])
        write_state(self.codex_root / "state_5.sqlite", [("session-1", str(path), "gpt-6.1-sol")])

        self.import_source()

        events = self.unibase.active_event_rows("codex")
        self.assertEqual(
            [(row["timestamp_utc"][:10], row["model"], row["input_tokens"]) for row in events],
            [("2026-09-23", "gpt-6-astra", 8), ("2026-09-28", "gpt-6-sol", 16), ("2026-09-30", "gpt-6.1-sol", 24)],
        )
        self.assertEqual(sum(row["cache_read_tokens"] for row in events), 12)
        self.assertEqual(sum(row["output_tokens"] for row in events), 15)

    def test_missing_or_invalid_turn_model_keeps_last_known_model(self):
        path = self.codex_root / "sessions" / "a" / "rollout-a.jsonl"
        rows = [session_meta("session-1"), turn_context("2026-09-28T12:00:00Z", "gpt-6-sol")]
        for index, model in enumerate((None, "", "  ", 42), 1):
            rows.extend([
                turn_context(f"2026-09-28T12:00:0{index}Z", model),
                token(f"2026-09-28T12:00:1{index}Z", usage(index)),
            ])
        rows.extend([
            {"type": "turn_context", "payload": {}},
            {"type": "turn_context", "payload": []},
            token("2026-09-28T12:00:20Z", usage(5)),
        ])
        write_rows(path, rows)

        self.import_source()

        events = self.unibase.active_event_rows("codex")
        self.assertEqual(len(events), 5)
        self.assertEqual({row["model"] for row in events}, {"gpt-6-sol"})

    def test_old_parser_checkpoint_reimports_historical_models_during_resync(self):
        path = self.codex_root / "sessions" / "a" / "rollout-a.jsonl"
        write_rows(path, [
            session_meta("session-1", None),
            turn_context("2026-09-28T12:00:00Z", "gpt-6-sol"),
            token("2026-09-28T12:00:01Z", usage(20, 4, 5)),
        ])
        write_state(self.codex_root / "state_5.sqlite", [("session-1", str(path), "gpt-6.1-sol")])
        self.import_source()
        file_key = next(iter(self.unibase.source_file_keys("codex-live")))
        checkpoint = self.unibase.file_checkpoint("codex-live", file_key)
        old_event = {**self.unibase.active_event_rows("codex")[0], "model": "gpt-6.1-sol"}
        self.unibase.replace_source_file_events("codex-live", checkpoint["source_file_id"], [old_event], 1)
        self.unibase.rebuild_active_events()
        with self.unibase.connect() as conn:
            conn.execute("update source_files set parser_version = 3")

        result = codex_usage.import_codex_source(
            self.unibase, self.unibase.sources("codex")[0], non_destructive=True,
        )

        events = self.unibase.active_event_rows("codex")
        self.assertEqual(result["scanned_files"], 1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["model"], "gpt-6-sol")
        self.assertEqual(events[0]["input_tokens"], 16)
        self.assertEqual(self.import_source()["scanned_files"], 0)

    def test_imports_additional_rollout_paths_from_state(self):
        default_path = self.codex_root / "sessions" / "a" / "rollout-shared.jsonl"
        external_path = self.root / ".codex-work" / "sessions" / "b" / "rollout-shared.jsonl"
        write_rows(default_path, [session_meta("default", None), token("2026-07-16T12:00:00Z", usage(5), rate_limits={"used": 1})])
        write_rows(external_path, [session_meta("external", None), token("2026-07-16T12:01:00Z", usage(7), rate_limits={"used": 2})])
        write_state(
            self.codex_root / "state_5.sqlite",
            [("default", str(default_path), "gpt-default"), ("external", str(external_path), "gpt-external")],
        )

        result = self.import_source()
        events = self.unibase.active_event_rows("codex")

        self.assertEqual(result["files"], 2)
        self.assertEqual({row["model"] for row in events}, {"gpt-default", "gpt-external"})
        self.assertEqual(sum(row["input_tokens"] for row in events), 12)
        with self.unibase.connect(readonly=True) as conn:
            stored = [row[0] for row in conn.execute("select relative_path from source_files order by relative_path")]
        self.assertEqual(len(stored), 2)
        self.assertTrue(any(value.startswith("external:") for value in stored))
        self.assertNotIn(".codex-work", " ".join(stored))
        self.assertNotIn("rollout-shared", " ".join(stored))

    def test_imports_archived_rollout_paths_from_state(self):
        archived_path = self.codex_root / "archived_sessions" / "rollout-archived.jsonl"
        write_rows(archived_path, [
            session_meta("archived"),
            token("2026-07-16T12:00:00Z", usage(7), rate_limits={"used": 1}),
        ])
        write_state(
            self.codex_root / "state_5.sqlite",
            [("archived", str(archived_path), "gpt-archived")],
        )

        result = self.import_source()

        self.assertEqual(result["files"], 1)
        self.assertEqual(len(self.unibase.active_event_rows("codex")), 1)
        source = self.unibase.sources("codex")[0]
        self.assertEqual(source["discovery_status"], "ready")
        self.assertFalse(source["stale"])

    def test_state_rollout_validation_rejects_unsafe_paths(self):
        unsafe_paths = [
            "sessions/rollout-relative.jsonl",
            str(self.codex_root / "sessions" / ".." / "rollout-parent.jsonl"),
            str(self.codex_root / "sessions" / "transcript.jsonl"),
            str(self.codex_root / "other" / "rollout-unregistered.jsonl"),
        ]

        for path in unsafe_paths:
            with self.subTest(path=path):
                self.assertIsNone(codex_usage._validated_state_rollout(path))

    def test_missing_state_preserves_committed_external_events(self):
        external_path = self.root / ".codex-work" / "sessions" / "b" / "rollout-external.jsonl"
        write_rows(external_path, [session_meta("external", None), token("2026-07-16T12:01:00Z", usage(7))])
        state_path = self.codex_root / "state_5.sqlite"
        write_state(state_path, [("external", str(external_path), "gpt-external")])
        self.import_source()
        state_path.unlink()

        self.import_source()

        events = self.unibase.active_event_rows("codex")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["model"], "gpt-external")
        source = self.unibase.sources("codex")[0]
        self.assertTrue(source["stale"])
        self.assertEqual(source["discovery_status"], "error")

    def test_missing_external_file_preserves_committed_event_until_state_removes_it(self):
        external_path = self.root / ".codex-work" / "sessions" / "b" / "rollout-external.jsonl"
        write_rows(external_path, [session_meta("external"), token("2026-07-16T12:01:00Z", usage(7))])
        state_path = self.codex_root / "state_5.sqlite"
        write_state(state_path, [("external", str(external_path), "gpt-external")])
        self.import_source()
        external_path.unlink()

        self.import_source()
        self.assertEqual(len(self.unibase.active_event_rows("codex")), 1)

        with sqlite3.connect(state_path, factory=unibase.ClosingConnection) as conn:
            conn.execute("delete from threads")
        self.import_source()
        self.assertEqual(self.unibase.active_event_rows("codex"), [])

    def test_required_state_inventory_rejects_incomplete_reindex_input(self):
        (self.codex_root / "sessions").mkdir(parents=True)
        with self.assertRaisesRegex(RuntimeError, "inventory"):
            codex_usage.import_codex_source(
                self.unibase,
                self.unibase.sources("codex")[0],
                state_path=self.codex_root / "missing-state.sqlite",
                require_state_inventory=True,
            )

    def test_incomplete_state_preserves_missing_default_rollout_and_imports_new_usage(self):
        old_path = self.codex_root / "sessions" / "rollout-old.jsonl"
        write_rows(old_path, [session_meta("old"), token("2026-07-16T12:00:00Z", usage(7))])
        state_path = self.codex_root / "state_5.sqlite"
        write_state(state_path, [("old", str(old_path), "gpt-test")])
        self.import_source()
        old_path.unlink()
        write_rows(self.codex_root / "sessions" / "rollout-new.jsonl", [
            session_meta("new"), token("2026-07-17T12:00:00Z", usage(11)),
        ])

        self.import_source()

        self.assertEqual(sum(row["input_tokens"] for row in self.unibase.active_event_rows("codex")), 18)
        self.assertTrue(self.unibase.sources("codex")[0]["stale"])
        # Once the authoritative inventory is complete, normal removal still works.
        with sqlite3.connect(state_path, factory=unibase.ClosingConnection) as conn:
            conn.execute("delete from threads")
        self.import_source()
        self.assertEqual(sum(row["input_tokens"] for row in self.unibase.active_event_rows("codex")), 11)

    def test_non_object_records_do_not_abort_source_import(self):
        path = self.codex_root / "sessions" / "rollout-malformed.jsonl"
        write_rows(path, [
            None, [], "session_meta", 42,
            {"type": "session_meta", "payload": ["invalid"]},
            session_meta("valid"),
            token("2026-07-16T12:00:00Z", usage(7)),
            None,
            token("2026-07-16T12:01:00Z", usage(11)),
        ])

        result = self.import_source()

        self.assertEqual(sum(row["input_tokens"] for row in self.unibase.active_event_rows("codex")), 18)
        self.assertEqual(result["malformed_lines"], 6)

    def test_windows_filename_uuid_fallback(self):
        path = self.root / "folder\\rollout-2026-07-16T00-00-00-123e4567-e89b-12d3-a456-426614174000.jsonl"
        write_rows(path, [exact("2026-07-16T12:00:00Z", "response-1", usage(5))])
        stream_key, _ = codex_usage.rollout_metadata(path, "hash")
        expected = unibase.stable_id("codex", "stream", "123e4567-e89b-12d3-a456-426614174000")
        self.assertEqual(stream_key, expected)

    def test_deduplication_consolidates_copies_across_rollouts(self):
        record = token(
            "2026-07-16T12:00:00Z",
            {**usage(100, 80, 20, 12), "total_tokens": 120},
            rate_limits={"primary": {"used_percent": 17}},
        )
        for index in range(20):
            write_rows(
                self.codex_root / "sessions" / str(index) / f"rollout-{index}.jsonl",
                [session_meta(f"session-{index}"), record],
            )

        result = self.import_source()
        events = self.unibase.active_event_rows("codex")

        self.assertEqual(result["token_count_events"], 20)
        self.assertEqual(result["unique_usage_records"], 1)
        self.assertEqual(result["duplicate_usage_events"], 19)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["input_tokens"], 20)
        self.assertEqual(events[0]["cache_read_tokens"], 80)
        self.assertEqual(events[0]["output_tokens"], 20)
        self.assertEqual(events[0]["reasoning_tokens"], 12)

    def test_deduplication_canonicalizes_rate_limit_key_order(self):
        last = {**usage(10, 2, 3), "total_tokens": 13}
        write_rows(self.codex_root / "sessions" / "a" / "rollout-a.jsonl", [
            session_meta("a"),
            token("2026-07-16T12:00:00Z", last, rate_limits={"b": 2, "a": {"y": 2, "x": 1}}),
        ])
        write_rows(self.codex_root / "sessions" / "b" / "rollout-b.jsonl", [
            session_meta("b"),
            token("2026-07-16T12:01:00Z", last, rate_limits={"a": {"x": 1, "y": 2}, "b": 2}),
        ])

        self.import_source()

        self.assertEqual(len(self.unibase.active_event_rows("codex")), 1)

    def test_deduplication_keeps_distinct_rate_limits(self):
        last = {**usage(10, 2, 3), "total_tokens": 13}
        write_rows(self.codex_root / "sessions" / "a" / "rollout-a.jsonl", [
            session_meta("a"), token("2026-07-16T12:00:00Z", last, rate_limits={"used": 1}),
        ])
        write_rows(self.codex_root / "sessions" / "b" / "rollout-b.jsonl", [
            session_meta("b"), token("2026-07-16T12:01:00Z", last, rate_limits={"used": 2}),
        ])

        self.import_source()

        self.assertEqual(len(self.unibase.active_event_rows("codex")), 2)

    def test_deduplication_uses_earliest_timestamp(self):
        last = {**usage(10, 2, 3), "total_tokens": 13}
        limits = {"used": 1}
        write_rows(self.codex_root / "sessions" / "a-later" / "rollout-later.jsonl", [
            session_meta("later"), token("2026-07-16T12:05:00Z", last, rate_limits=limits),
        ])
        write_rows(self.codex_root / "sessions" / "z-earlier" / "rollout-earlier.jsonl", [
            session_meta("earlier"), token("2026-07-16T12:00:00Z", last, rate_limits=limits),
        ])

        self.import_source()

        self.assertEqual(self.unibase.active_event_rows("codex")[0]["timestamp_utc"], "2026-07-16T12:00:00Z")

    def test_parser_skips_malformed_json_and_normalizes_null_fields(self):
        path = self.codex_root / "sessions" / "a" / "rollout-a.jsonl"
        path.parent.mkdir(parents=True)
        normalized = token(
            "2026-07-16T12:00:00Z",
            {
                "input_tokens": 10,
                "cached_input_tokens": None,
                "output_tokens": 4,
                "reasoning_output_tokens": 3,
                "total_tokens": 14,
            },
            rate_limits=None,
        )
        path.write_text(
            json.dumps(session_meta("a")) + "\n{broken json\n" + json.dumps(normalized) + "\n",
            encoding="utf-8",
        )

        result = self.import_source()
        event = self.unibase.active_event_rows("codex")[0]

        self.assertEqual(result["malformed_lines"], 1)
        self.assertEqual(event["cache_read_tokens"], 0)
        self.assertEqual(event["input_tokens"] + event["output_tokens"], 14)
        self.assertEqual(event["reasoning_tokens"], 3)

    def test_deduplication_parser_version_is_required(self):
        path = self.codex_root / "sessions" / "a" / "rollout-a.jsonl"
        write_rows(path, [
            session_meta("a"),
            token("2026-07-16T12:00:00Z", {**usage(10, 2, 3), "total_tokens": 13}),
        ])
        sources = [{"source_id": "codex-live", "enabled": True}]
        self.unibase.apply_settings(1, False, sources, [])

        dashboard_api.import_registered_source(self.unibase, self.unibase.sources("codex")[0])

        checkpoint = next(iter(self.unibase.source_file_keys("codex-live")))
        self.assertEqual(
            self.unibase.file_checkpoint("codex-live", checkpoint)["parser_version"],
            codex_usage.PARSER_VERSION,
        )
        self.assertFalse(dashboard_api.source_parser_outdated(self.unibase, self.unibase.sources("codex")[0]))

        with self.unibase.connect() as conn:
            conn.execute("update source_files set parser_version = ?", (codex_usage.PARSER_VERSION - 1,))
        self.assertTrue(dashboard_api.source_parser_outdated(self.unibase, self.unibase.sources("codex")[0]))


if __name__ == "__main__":
    unittest.main()
