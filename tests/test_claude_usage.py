import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import claude_usage
import dashboard_api
import unibase


def assistant_event(event_id, session_id, timestamp, model, *, input_tokens=0, cache_creation=0, cache_read=0, output_tokens=0):
    event = {
        "type": "assistant",
        "uuid": event_id,
        "sessionId": session_id,
        "timestamp": timestamp,
        "message": {
            "role": "assistant",
            "model": model,
            "content": [{"type": "text", "text": "private text is not indexed"}],
            "usage": {
                "input_tokens": input_tokens,
                "cache_creation_input_tokens": cache_creation,
                "cache_read_input_tokens": cache_read,
                "output_tokens": output_tokens,
            },
        },
    }
    return event


def write_rows(path, rows, mode="w"):
    with path.open(mode, encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row) + "\n")


def streaming_event(index, *, message_id="msg-1", session_id="session-1",
                    model="claude-sonnet-5", output_tokens=10, stop_reason=None, **usage):
    row = assistant_event(
        f"block-{index}", session_id, f"2026-07-16T12:00:{index:02d}Z", model,
        output_tokens=output_tokens, **usage,
    )
    row.update(apiBlockIndex=index, requestId="request-1")
    row["message"].update(id=message_id, stop_reason=stop_reason)
    return row


class ClaudeUsageIndexTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        root = Path(self.temp_dir.name)
        self.projects_path = root / "projects"
        self.projects_path.mkdir()
        self.db_path = root / "claude-usage.sqlite"

    def test_index_is_incremental_and_deduplicates_event_uuids(self):
        project = self.projects_path / "project-a"
        project.mkdir()
        transcript = project / "session.jsonl"
        first = assistant_event(
            "event-1", "session-1", "2026-07-14T12:00:00Z", "claude-sonnet-5",
            input_tokens=10, cache_creation=20, cache_read=30, output_tokens=5,
        )
        second = assistant_event(
            "event-2", "session-1", "2026-07-14T12:01:00Z", "claude-sonnet-5",
            input_tokens=7, cache_read=11, output_tokens=3,
        )
        write_rows(transcript, [first, first, second])

        initial = claude_usage.index_claude_usage(self.projects_path, self.db_path)
        unchanged = claude_usage.index_claude_usage(self.projects_path, self.db_path)

        self.assertEqual(initial["events"], 2)
        self.assertEqual(initial["new_events"], 2)
        self.assertEqual(unchanged["scanned_files"], 0)
        self.assertEqual(unchanged["new_events"], 0)

        third = assistant_event(
            "event-3", "session-2", "2026-07-15T12:00:00Z", "claude-fable-5",
            input_tokens=13, cache_creation=17, cache_read=19, output_tokens=23,
        )
        write_rows(transcript, [third], mode="a")
        appended = claude_usage.index_claude_usage(self.projects_path, self.db_path)
        events = claude_usage.load_claude_events(self.db_path)

        self.assertEqual(appended["scanned_files"], 1)
        self.assertEqual(appended["new_events"], 1)
        self.assertEqual(len(events), 3)
        self.assertEqual(sum(row["input_tokens"] for row in events), 30)
        self.assertEqual(sum(row["cache_creation_input_tokens"] for row in events), 37)
        self.assertEqual(sum(row["cache_read_input_tokens"] for row in events), 60)
        self.assertEqual(sum(row["cached_input_tokens"] for row in events), 97)
        self.assertEqual(sum(row["output_tokens"] for row in events), 31)
        self.assertEqual({row["thread_id"] for row in events}, {"session-1", "session-2"})

    def test_partial_last_line_is_imported_after_it_is_completed(self):
        transcript = self.projects_path / "session.jsonl"
        first = assistant_event("event-1", "session-1", "2026-07-14T12:00:00Z", "claude-sonnet-5", input_tokens=5)
        second = assistant_event("event-2", "session-1", "2026-07-14T12:01:00Z", "claude-sonnet-5", output_tokens=7)
        first_line = (json.dumps(first) + "\n").encode()
        second_line = (json.dumps(second) + "\n").encode()
        split = len(second_line) // 2
        transcript.write_bytes(first_line + second_line[:split])

        initial = claude_usage.index_claude_usage(self.projects_path, self.db_path)
        self.assertEqual(initial["events"], 1)

        with transcript.open("ab") as handle:
            handle.write(second_line[split:])
        completed = claude_usage.index_claude_usage(self.projects_path, self.db_path)

        self.assertEqual(completed["events"], 2)
        self.assertEqual(completed["new_events"], 1)

    def test_dashboard_loads_claude_provider_from_incremental_index(self):
        transcript = self.projects_path / "session.jsonl"
        write_rows(
            transcript,
            [
                assistant_event(
                    "event-1", "session-1", "2026-07-14T12:00:00Z", "claude-sonnet-5",
                    input_tokens=10, cache_creation=20, cache_read=30, output_tokens=5,
                )
            ],
        )
        pricing = {
            "source": "test",
            "url": "",
            "loaded_at": "now",
            "models": dashboard_api.FALLBACK_PRICING,
            "fallback": dashboard_api.FALLBACK_PRICING,
            "error": None,
        }

        with patch.object(dashboard_api, "load_pricing", return_value=pricing):
            data = dashboard_api.load_usage(
                Path("unused.sqlite"),
                "all",
                chart_range="all",
                provider="claude",
                claude_projects_path=self.projects_path,
                claude_db_path=self.db_path,
            )

        self.assertEqual(data["provider"], "claude")
        self.assertEqual(data["provider_label"], "Claude")
        self.assertFalse(data["supports_diagnostics"])
        self.assertEqual(data["totals"]["sessions"], 1)
        self.assertEqual(data["totals"]["input_tokens"], 10)
        self.assertEqual(data["totals"]["cache_creation_input_tokens"], 20)
        self.assertEqual(data["totals"]["cache_read_input_tokens"], 30)
        self.assertEqual(data["totals"]["cached_input_tokens"], 50)
        self.assertEqual(data["totals"]["total_tokens"], 15)
        self.assertEqual(data["totals"]["total_with_cached_tokens"], 65)
        self.assertEqual(data["indexing"]["events"], 1)

        handler = object.__new__(dashboard_api.DashboardHandler)
        filters = handler.filters_from_query("provider=claude&ignore_auto_review=1&include_diagnostics=1")
        self.assertEqual(filters["provider"], "claude")
        self.assertFalse(filters["ignore_auto_review"])
        self.assertFalse(filters["include_diagnostics"])

    def test_removed_transcript_removes_its_indexed_events(self):
        transcript = self.projects_path / "session.jsonl"
        write_rows(
            transcript,
            [assistant_event("event-1", "session-1", "2026-07-14T12:00:00Z", "claude-sonnet-5", input_tokens=5)],
        )
        claude_usage.index_claude_usage(self.projects_path, self.db_path)

        transcript.unlink()
        result = claude_usage.index_claude_usage(self.projects_path, self.db_path)

        self.assertEqual(result["events"], 0)
        self.assertEqual(claude_usage.load_claude_events(self.db_path), [])

    def test_removed_or_replaced_winner_restores_the_surviving_response(self):
        for change in ("remove", "replace", "same_stat_replace"):
            with self.subTest(change=change):
                projects = self.projects_path / change
                projects.mkdir()
                winning_file = projects / "a.jsonl"
                surviving_file = projects / "b.jsonl"
                write_rows(winning_file, [streaming_event(0, output_tokens=20)])
                write_rows(surviving_file, [streaming_event(1, output_tokens=15)])
                incremental_db = projects.with_suffix(".sqlite")
                claude_usage.index_claude_usage(projects, incremental_db)
                first, = claude_usage.load_claude_events(incremental_db)
                self.assertEqual(first["output_tokens"], 20)

                if change == "remove":
                    winning_file.unlink()
                elif change == "replace":
                    replaced_size = winning_file.stat().st_size
                    write_rows(winning_file, [streaming_event(2, message_id="replacement"), streaming_event(3)])
                    self.assertGreater(winning_file.stat().st_size, replaced_size)
                else:
                    original_stat = winning_file.stat()
                    replacement = projects / "a.tmp"
                    write_rows(replacement, [streaming_event(0, output_tokens=10)])
                    os.utime(replacement, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
                    os.replace(replacement, winning_file)
                    updated_stat = winning_file.stat()
                    self.assertEqual(updated_stat.st_size, original_stat.st_size)
                    self.assertEqual(updated_stat.st_mtime_ns, original_stat.st_mtime_ns)

                fresh_db = projects.with_suffix(".fresh.sqlite")
                claude_usage.index_claude_usage(projects, incremental_db)
                claude_usage.index_claude_usage(projects, fresh_db)
                incremental = claude_usage.load_claude_events(incremental_db)
                self.assertEqual(incremental, claude_usage.load_claude_events(fresh_db))
                survivor = next(event for event in incremental if event["response_id"] == "msg-1")
                self.assertEqual(survivor["timestamp"], "2026-07-16T12:00:01Z")
                self.assertEqual(survivor["output_tokens"], 15)

    def test_legacy_database_loads_and_rescans_pre_message_ids(self):
        transcript = self.projects_path / "session.jsonl"
        first = streaming_event(0, input_tokens=12, output_tokens=15)
        second = streaming_event(1, input_tokens=12, output_tokens=15, stop_reason="end_turn")
        second["message"]["usage"]["output_tokens_details"] = {"thinking_tokens": 8}
        write_rows(transcript, [first, second])
        stat = transcript.stat()
        with sqlite3.connect(self.db_path, factory=unibase.ClosingConnection) as conn:
            conn.executescript("""
                create table import_files (
                    path text primary key, size integer, mtime_ns integer, offset integer, updated_at text
                );
                create table usage_events (
                    event_id text primary key, source_path text, session_id text, timestamp text,
                    occurred_at integer, hour text, day text, model text, input_tokens integer,
                    cache_creation_input_tokens integer, cache_read_input_tokens integer, output_tokens integer
                );
                insert into usage_events values
                    ('block-0', 'session.jsonl', 'session-1', '2026-07-16T12:00:00Z',
                     1784203200, '2026-07-16 12:00', '2026-07-16', 'claude-sonnet-5', 12, 0, 0, 15);
            """)
            conn.execute(
                "insert into import_files values (?, ?, ?, ?, 'now')",
                ("session.jsonl", stat.st_size, stat.st_mtime_ns, stat.st_size),
            )
        self.assertEqual(claude_usage.load_claude_events(self.db_path)[0]["reasoning_output_tokens"], 0)

        indexed = claude_usage.index_claude_usage(self.projects_path, self.db_path)
        events = claude_usage.load_claude_events(self.db_path)
        self.assertEqual(indexed["scanned_files"], 1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["response_id"], "msg-1")
        self.assertEqual(events[0]["reasoning_output_tokens"], 8)
        self.assertEqual(events[0]["total_tokens"], 27)

    def test_legacy_index_filters_a_custom_projects_directory(self):
        projects = self.projects_path.rename(self.projects_path.with_name("custom-projects"))
        row = streaming_event(0)
        write_rows(projects / "session.jsonl", [row])
        write_rows(projects / "metadata.jsonl", [streaming_event(1, message_id="ignored")])

        result = claude_usage.index_claude_usage(projects, self.db_path)
        self.assertEqual(result["files"], 1)
        self.assertEqual(result["events"], 1)


class ClaudeUnibaseAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        root = Path(self.temp_dir.name)
        self.source_root = root / ".claude"
        self.projects_path = self.source_root / "projects"
        self.projects_path.mkdir(parents=True)
        self.unibase_path = root / "metermesh" / "unibase.sqlite3"
        self.unibase = unibase.Unibase(self.unibase_path)
        self.source = unibase.DiscoveredSource(
            "claude-live", "claude", "live", self.source_root, "live", "Live Claude",
            True, 1000, None, None, "not_indexed",
        )
        self.unibase.register_source(self.source)
        self.fallback_pricing = {
            "source": "bundled fallback",
            "url": "",
            "loaded_at": None,
            "models": {},
            "fallback": dashboard_api.FALLBACK_PRICING,
            "error": None,
        }

    def import_source(self):
        return claude_usage.import_claude_source(self.unibase, self.unibase.sources("claude")[0])

    def conflict_states(self):
        with self.unibase.connect(readonly=True) as conn:
            return [row[0] for row in conn.execute(
                "select conflict_state from canonical_events where selected_variant_id is not null"
            )]

    def test_multiblock_rows_count_as_one_response_at_the_earliest_timestamp(self):
        rows = [
            streaming_event(i, input_tokens=7, cache_creation=12, cache_read=30)
            for i in reversed(range(3))
        ]
        for row, kind in zip(rows, ("tool_use", "text", "thinking")):
            row["message"]["content"] = [{"type": kind}]
        write_rows(self.projects_path / "session.jsonl", rows)

        self.import_source()
        events = self.unibase.active_event_rows("claude")
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["semantics"], "claude_message_dedup")
        self.assertEqual(event["timestamp_utc"], "2026-07-16T12:00:00Z")
        self.assertEqual(
            tuple(event[k] for k in ("input_tokens", "cache_write_tokens", "cache_read_tokens", "output_tokens")),
            (7, 12, 30, 10),
        )
        self.assertEqual(self.conflict_states(), ["clean"])
        with self.unibase.connect(readonly=True) as conn:
            self.assertEqual(conn.execute("select count(*) from event_variants").fetchone()[0], 1)

    def test_same_file_batch_prefers_final_then_output_then_combined_input_then_time(self):
        transcript = self.projects_path / "session.jsonl"
        rows = [
            streaming_event(0, input_tokens=1000, output_tokens=800),
            streaming_event(1, input_tokens=900, output_tokens=100, stop_reason="end_turn"),
            streaming_event(2, input_tokens=7, cache_read=80, output_tokens=200, stop_reason="end_turn"),
            streaming_event(3, input_tokens=80, output_tokens=200, stop_reason="end_turn"),
            streaming_event(4, input_tokens=7, cache_creation=80, output_tokens=200, stop_reason="end_turn"),
        ]
        write_rows(transcript, list(reversed(rows)))

        self.import_source()

        events = self.unibase.active_event_rows("claude")
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["timestamp_utc"], "2026-07-16T12:00:02Z")
        self.assertNotIn("stop_reason", event)

    def test_incremental_streaming_prefers_output_then_combined_input_then_time(self):
        transcript = self.projects_path / "session.jsonl"
        write_rows(transcript, [streaming_event(0)])
        self.import_source()
        self.assertEqual(self.unibase.active_event_rows("claude")[0]["output_tokens"], 10)

        write_rows(transcript, [streaming_event(2, output_tokens=500, stop_reason="tool_use")], mode="a")
        self.import_source()
        events = self.unibase.active_event_rows("claude")
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["output_tokens"], 500)
        self.assertEqual(self.conflict_states(), ["clean"])

        for i, cache_read, output in [(4, 99, 1), (5, 29, 500), (6, 29, 500), (7, 0, 500)]:
            write_rows(transcript, [
                streaming_event(i, cache_read=cache_read, output_tokens=output, stop_reason="tool_use"),
            ], mode="a")
            self.import_source()
        event, = self.unibase.active_event_rows("claude")
        self.assertEqual(event["cache_read_tokens"], 29)
        self.assertEqual(event["timestamp_utc"], "2026-07-16T12:00:05Z")
        self.assertEqual(self.conflict_states(), ["clean"])

    def test_winner_and_cost_are_stable_across_scan_partitions_and_order(self):
        partial = streaming_event(0, output_tokens=500)
        less_reasoning = streaming_event(1, output_tokens=100, cache_creation=12, stop_reason="tool_use")
        less_reasoning["message"]["usage"].update(
            output_tokens_details={"thinking_tokens": 80}, cache_creation={"ephemeral_1h_input_tokens": 12},
        )
        no_1h_writes = streaming_event(2, output_tokens=100, cache_creation=12, stop_reason="end_turn")
        no_1h_writes["message"]["usage"]["output_tokens_details"] = {"thinking_tokens": 90}
        winner = streaming_event(3, output_tokens=100, cache_creation=12, stop_reason="end_turn")
        winner["message"]["usage"].update(
            output_tokens_details={"thinking_tokens": 90}, cache_creation={"ephemeral_1h_input_tokens": 8},
        )
        rows = [partial, less_reasoning, no_1h_writes, winner]
        for reverse in (False, True):
            for incremental in (False, True):
                with self.subTest(reverse=reverse, incremental=incremental):
                    event, legacy = self.index_message_variants(rows, f"rank-{reverse}-{incremental}", reverse, incremental)
                    self.assertEqual(
                        (event["timestamp_utc"], event["output_tokens"], event["reasoning_tokens"],
                         event["cache_write_tokens"], event["cache_write_1h_tokens"]),
                        ("2026-07-16T12:00:03Z", 100, 90, 12, 8),
                    )
                    self.assertEqual(
                        (legacy["timestamp"], legacy["output_tokens"], legacy["reasoning_output_tokens"],
                         legacy["cache_creation_input_tokens"], legacy["cache_write_1h_tokens"]),
                        ("2026-07-16T12:00:03Z", 100, 90, 12, 8),
                    )
                    projected, _ = dashboard_api.event_from_active_row(
                        event, dashboard_api.resolve_timezone("UTC"), False, self.fallback_pricing,
                    )
                    # 100 output, 4 five-minute writes, 8 one-hour writes at fallback Sonnet 5 rates.
                    self.assertAlmostEqual(projected["cost_usd"], 0.001042)
                    self.assertAlmostEqual(dashboard_api.token_cost_usd(legacy, self.fallback_pricing)[0], 0.001042)

    def test_timestamp_ties_prefer_the_exact_earliest_instant(self):
        for name, early, late, expected in (
            ("fractional", "12:00:00.100Z", "12:00:00.900Z", "12:00:00.100000Z"),
            ("whole", "12:00:00.000Z", "12:00:00.100Z", "12:00:00Z"),
            ("offset", "08:00:00.100-04:00", "12:00:00.900Z", "12:00:00.100000Z"),
        ):
            rows = [
                {**streaming_event(i), "timestamp": f"2026-07-16T{timestamp}"}
                for i, timestamp in enumerate((early, late))
            ]
            for reverse in (False, True):
                for incremental in (False, True):
                    with self.subTest(case=name, reverse=reverse, incremental=incremental):
                        event, legacy = self.index_message_variants(rows, f"{name}-{reverse}-{incremental}", reverse, incremental)
                        expected_timestamp = f"2026-07-16T{expected}"
                        self.assertEqual((event["timestamp_utc"], legacy["timestamp"]), (expected_timestamp, expected_timestamp))

    def index_message_variants(self, rows, name, reverse, incremental):
        projects = self.projects_path / name / "projects"
        projects.mkdir(parents=True)
        database = unibase.Unibase(projects.parent / "unibase.sqlite")
        legacy_db = projects.parent / "legacy.sqlite"
        database.register_source(unibase.DiscoveredSource(
            "claude", "claude", "live", projects, "live", "Claude",
            True, 1000, None, None, "ready",
        ))
        ordered = list(reversed(rows)) if reverse else rows
        batches = [[row] for row in ordered] if incremental else [ordered]
        for batch in batches:
            write_rows(projects / "session.jsonl", batch, mode="a")
            claude_usage.import_claude_source(database, database.sources("claude")[0])
            claude_usage.index_claude_usage(projects, legacy_db)
        event, = database.active_event_rows("claude")
        legacy, = claude_usage.load_claude_events(legacy_db)
        return event, legacy

    def test_model_or_stream_disagreement_between_variants_is_a_conflict(self):
        for i, change in enumerate(({"model": "claude-fable-5"}, {"session_id": "other-session"})):
            with self.subTest(change=change):
                write_rows(self.projects_path / f"{i}-a.jsonl", [streaming_event(0, message_id=f"conflict-{i}")])
                write_rows(self.projects_path / f"{i}-b.jsonl", [streaming_event(1, message_id=f"conflict-{i}", **change)])
                self.import_source()
                self.assertEqual(self.conflict_states(), ["conflict"] * (i + 1))

    def test_message_request_uuid_and_content_fallback_priority(self):
        row = streaming_event(0)
        for raw_id, remove in [
            ("msg-1", lambda: row["message"].pop("id")),
            ("request-1", lambda: row.pop("requestId")),
            ("block-0", lambda: row.pop("uuid")),
        ]:
            with self.subTest(raw_id=raw_id):
                self.assertEqual(
                    claude_usage.parse_unibase_event(row)["event_key"],
                    unibase.stable_id("claude", "event", raw_id),
                )
                self.assertEqual(claude_usage.parse_usage_event(row, "a", 0, b"")["event_id"], raw_id)
            remove()
        key = claude_usage.parse_unibase_event(row)["event_key"]
        self.assertEqual(claude_usage.parse_usage_event(row, "a", 0, b"")["event_id"], key)
        self.assertEqual(claude_usage.parse_usage_event(row, "b", 20, b"")["event_id"], key)
        row["timestamp"] = "2026-07-16T12:01:00Z"
        self.assertNotEqual(claude_usage.parse_unibase_event(row)["event_key"], key)

    def test_thinking_and_cache_ttl_are_subsets_in_usage(self):
        transcript = self.projects_path / "session.jsonl"
        row = streaming_event(0, input_tokens=10, output_tokens=15, cache_creation=20, cache_read=30)
        usage = row["message"]["usage"]
        usage["output_tokens_details"] = {"thinking_tokens": 8}
        usage["cache_creation"] = {"ephemeral_5m_input_tokens": 6, "ephemeral_1h_input_tokens": 14}
        write_rows(transcript, [row])
        self.import_source()

        event, = self.unibase.active_event_rows("claude")
        self.assertEqual(event["reasoning_tokens"], 8)
        self.assertEqual(event["cache_write_tokens"], 20)
        self.assertEqual(event["cache_write_1h_tokens"], 14)
        data = dashboard_api.load_unibase_usage(self.unibase_path, provider="claude", pricing=self.fallback_pricing)
        self.assertEqual(data["totals"]["total_tokens"], 25)
        self.assertEqual(data["totals"]["reasoning_output_tokens"], 8)
        self.assertAlmostEqual(data["totals"]["cost_usd"], 0.000247)
        with patch.object(dashboard_api, "load_pricing", return_value=self.fallback_pricing):
            request, = dashboard_api.load_requests(self.unibase_path, provider="claude")["items"]
        self.assertEqual((request["reasoning"], request["cached"], request["cache_write"]), (8, 30, 20))
        self.assertEqual(request["event_label"], "Claude metadata")
        self.assertAlmostEqual(request["cost"], 0.000247)

        for details, cache, expected in [
            ([], None, (0, 0)),
            ({"thinking_tokens": -1}, {"ephemeral_1h_input_tokens": -1}, (0, 0)),
            ({"thinking_tokens": 999}, {"ephemeral_1h_input_tokens": 999}, (15, 20)),
        ]:
            usage.update(output_tokens_details=details, cache_creation=cache)
            parsed = claude_usage.parse_unibase_event(row)
            self.assertEqual((parsed["reasoning_tokens"], parsed["cache_write_1h_tokens"]), expected)

    def test_non_api_usage_summaries_and_nonbillable_errors_are_ignored(self):
        transcript = self.projects_path / "session.jsonl"
        valid = streaming_event(0, output_tokens=4)
        usage = valid["message"]["usage"]
        synthetic = streaming_event(1, message_id="synthetic", model="<synthetic>")
        empty = streaming_event(2, message_id="empty", output_tokens=0)
        synthetic["isApiErrorMessage"] = empty["isApiErrorMessage"] = True
        valid["isApiErrorMessage"] = True  # A real model with billed tokens is still usage.
        write_rows(transcript, [
            valid, synthetic, empty,
            {"type": "user", "toolUseResult": {"usage": usage}, "message": valid["message"]},
            {"type": "attachment", "attachment": {"usage": usage}, "message": valid["message"]},
            {"type": "cost-state", "usage": usage, "message": valid["message"]},
        ])
        self.import_source()
        event, = self.unibase.active_event_rows("claude")
        self.assertEqual(event["output_tokens"], 4)

    def test_subagent_messages_share_the_parent_session_without_merging_requests(self):
        subagents = self.projects_path / "project" / "subagents"
        subagents.mkdir(parents=True)
        write_rows(subagents.parent / "session.jsonl", [streaming_event(0, message_id="parent")])
        for i in (1, 2):
            row = streaming_event(i, message_id=f"child-{i}")
            row.update(isSidechain=True, agentId=f"agent-{i}")
            write_rows(subagents / f"agent-{i}.jsonl", [row])
        self.import_source()

        data = dashboard_api.load_unibase_usage(self.unibase_path, provider="claude", pricing=self.fallback_pricing)
        self.assertEqual(data["provider_breakdown"]["claude"]["events"], 3)
        self.assertEqual(data["totals"]["sessions"], 1)
        self.assertEqual(data["totals"]["output_tokens"], 30)

    def seed_uuid_keyed_checkpoint(self, transcript):
        row = streaming_event(0)
        write_rows(transcript, [row])
        self.import_source()
        first, = self.unibase.active_event_rows("claude")
        with self.unibase.connect() as conn:
            conn.execute("update source_files set parser_version = 3")
        old_key = unibase.stable_id("claude", "event", row["uuid"])
        self.unibase.replace_source_file_events(
            self.source.source_id, next(iter(self.unibase.file_checkpoints(self.source.source_id).values()))["source_file_id"],
            [{**first, "event_key": old_key, "semantics": "claude_metadata"}], scan_generation=1,
        )
        self.unibase.rebuild_active_events()
        return old_key

    def test_old_parser_checkpoint_replaces_unchanged_uuid_keyed_events(self):
        self.seed_uuid_keyed_checkpoint(self.projects_path / "session.jsonl")
        self.assertEqual(self.import_source()["scanned_files"], 1)
        event, = self.unibase.active_event_rows("claude")
        self.assertEqual(event["event_key"], unibase.stable_id("claude", "event", "msg-1"))

    def test_resync_defers_old_parser_upgrade_after_transcript_rename(self):
        transcript = self.projects_path / "session.jsonl"
        old_key = self.seed_uuid_keyed_checkpoint(transcript)
        source_id = self.source.source_id
        checkpoints = self.unibase.file_checkpoints(source_id)
        transcript.rename(transcript.with_name("renamed.jsonl"))

        operation = self.unibase.create_operation("resync")
        dashboard_api.resync_worker(self.unibase_path, operation)

        self.assertEqual(self.unibase.operation_status(operation)["operation"]["state"], "succeeded")
        self.assertEqual(self.unibase.file_checkpoints(source_id), checkpoints)
        self.assertEqual(self.unibase.source_event_keys(source_id, "claude"), {old_key})
        self.assertEqual(
            [(event["semantics"], event["output_tokens"]) for event in self.unibase.active_event_rows("claude")],
            [("claude_metadata", 10)],
        )
        self.assertTrue(self.unibase.sources("claude")[0]["stale"])
        with patch.object(dashboard_api, "register_default_sources"):
            dashboard_api.refresh_enabled_sources(self.unibase_path)
        event, = self.unibase.active_event_rows("claude")
        self.assertEqual(event["event_key"], unibase.stable_id("claude", "event", "msg-1"))
        self.assertEqual((event["semantics"], event["output_tokens"]), ("claude_message_dedup", 10))
        self.assertFalse(self.unibase.sources("claude")[0]["stale"])
        self.assertEqual(
            self.unibase.source_file_keys(source_id),
            {f'file:{unibase.stable_id("claude", "source-file", "renamed.jsonl")}'},
        )

    def test_live_bootstrap_imports_configured_custom_projects_directory(self):
        root = self.source_root.parent
        custom = root / "custom-claude-logs"
        custom.mkdir()
        write_rows(custom / "session.jsonl", [streaming_event(0, input_tokens=13)])
        backup = custom / "add_stat" / "snapshot" / "projects"
        backup.mkdir(parents=True)
        write_rows(backup / "session.jsonl", [streaming_event(0, message_id="backup")])
        args = [
            "dashboard_api.py", "--claude-projects", str(custom), "--unibase-db", str(self.unibase_path),
            "--db", str(root / "codex" / "state_5.sqlite"), "--opencode-db", str(root / "opencode" / "opencode.db"),
            "--antigravity-dir", str(root / "antigravity"), "--port", "0",
        ]

        class StartupHandler(dashboard_api.DashboardHandler):
            pass

        def refresh_now(path, opencode_db, *, reason, **kwargs):
            dashboard_api.refresh_enabled_sources(path, opencode_db, **kwargs)

        with (
            patch.object(sys, "argv", args),
            patch.object(dashboard_api, "DashboardHandler", StartupHandler),
            patch.object(dashboard_api, "PRICING_DISK_CACHE_PATH"),
            patch.object(dashboard_api, "ThreadingHTTPServer"),
            patch.object(dashboard_api.threading, "Thread"),
            patch.object(dashboard_api, "schedule_enabled_sources_refresh", side_effect=refresh_now),
        ):
            dashboard_api.main()

        self.assertEqual([event["input_tokens"] for event in self.unibase.active_event_rows("claude")], [13])
        operation = self.unibase.create_operation("resync")
        dashboard_api.resync_worker(self.unibase_path, operation)

        self.assertEqual(self.unibase.operation_status(operation)["operation"]["state"], "succeeded")
        self.assertEqual([event["input_tokens"] for event in self.unibase.active_event_rows("claude")], [13])
        self.assertEqual(
            self.unibase.source_file_keys(self.source.source_id),
            {f'file:{unibase.stable_id("claude", "source-file", "session.jsonl")}'},
        )
        settings = dashboard_api.settings_payload(self.unibase_path)
        self.assertNotIn("claude_projects_path", settings["sources"]["claude"][0])

    def test_uninstalled_live_claude_projects_does_not_scan_root_history(self):
        root = self.source_root.parent
        self.projects_path.rmdir()
        write_rows(self.source_root / "history.jsonl", [streaming_event(0, input_tokens=13)])

        dashboard_api.refresh_enabled_sources(
            self.unibase_path, root / "opencode" / "opencode.db",
            codex_root=root / "codex", claude_root=self.source_root, antigravity_root=root / "antigravity",
        )

        self.assertEqual(self.unibase.active_event_rows("claude"), [])
        self.assertEqual(self.unibase.sources("claude")[0]["discovery_status"], "not_installed")

    def test_upgrade_reconciles_live_and_unchanged_enabled_backup(self):
        backup_root = self.source_root / "add_stat" / "backup"
        backup_projects = backup_root / "projects"
        backup_projects.mkdir(parents=True)
        row = streaming_event(0, input_tokens=100)
        for projects in (self.projects_path, backup_projects):
            write_rows(projects / "session.jsonl", [row])
        backup, = unibase.discover_backup_sources("claude", backup_root.parent)
        self.unibase.register_source(unibase.DiscoveredSource(**{**vars(backup), "enabled": True}))
        old = {
            **claude_usage.parse_unibase_event(row),
            "event_key": unibase.stable_id("claude", "event", row["uuid"]),
            "semantics": "claude_metadata",
        }

        def seed_old_sources():
            for source in self.unibase.sources("claude"):
                file_key = f'file:{unibase.stable_id("claude", "source-file", "session.jsonl")}'
                stat = (Path(source["root_path"]) / "projects" / "session.jsonl").stat()
                generation = self.unibase.begin_source_scan(source["source_id"])
                file_id = self.unibase.upsert_source_file(
                    source["source_id"], file_key, "claude_transcript", size=stat.st_size,
                    mtime_ns=stat.st_mtime_ns, complete_offset=stat.st_size, parser_version=3,
                    scan_generation=generation,
                )
                dirty = self.unibase.replace_source_file_events(source["source_id"], file_id, [old], generation)
                self.unibase.reconcile_source_files(source["source_id"], generation, [file_key], dirty_event_keys=dirty)

        def assert_upgraded():
            data = dashboard_api.load_unibase_usage(self.unibase_path, provider="claude", pricing=self.fallback_pricing)
            self.assertEqual(data["provider_breakdown"]["claude"]["events"], 1)
            self.assertAlmostEqual(data["totals"]["cost_usd"], 0.0003)
            for source in self.unibase.sources("claude"):
                checkpoint, = self.unibase.file_checkpoints(source["source_id"]).values()
                self.assertEqual(checkpoint["parser_version"], 4)
                self.assertEqual(
                    self.unibase.source_event_keys(source["source_id"], "claude"),
                    {unibase.stable_id("claude", "event", "msg-1")},
                )

        seed_old_sources()
        operation = self.unibase.create_operation("resync")
        dashboard_api.resync_worker(self.unibase_path, operation)
        assert_upgraded()

        seed_old_sources()
        with patch.object(dashboard_api, "register_default_sources"):
            dashboard_api.refresh_enabled_sources(self.unibase_path)
        assert_upgraded()

    def test_backup_inventory_uses_live_transcript_exclusions(self):
        backups = self.source_root / "add_stat"
        root = backups / "backup"
        projects = root / "projects"
        projects.mkdir(parents=True)
        for name in ("tool-results", "file-history", "history", "sessions"):
            (projects / name).mkdir()
            write_rows(projects / name / "ignored.jsonl", [streaming_event(0)])
        for name in ("meta-session.jsonl", ".claude.json.backup.jsonl"):
            write_rows(projects / name, [streaming_event(0)])

        incomplete, = unibase.discover_backup_sources("claude", backups)
        self.assertEqual(incomplete.status, "incomplete")
        self.assertEqual(claude_usage.claude_usage_files(root), [])
        agents = projects / "project" / "subagents"
        agents.mkdir(parents=True)
        included = agents / "agent-1.jsonl"
        write_rows(included, [streaming_event(0)])
        ready, = unibase.discover_backup_sources("claude", backups)
        self.assertEqual(ready.status, "ready")
        self.assertEqual(claude_usage.claude_usage_files(root), [included])
        write_rows(projects / "meta-session.jsonl", [streaming_event(1)], mode="a")
        unchanged, = unibase.discover_backup_sources("claude", backups)
        self.assertEqual(unchanged.inventory_signature, ready.inventory_signature)

    def test_deduplicates_uuid_across_files_and_does_not_store_content(self):
        project = self.projects_path / "opaque"
        project.mkdir()
        row = assistant_event(
            "same-event", "private-session", "2026-07-16T12:00:00Z", "claude-sonnet-5",
            input_tokens=10, cache_creation=2, cache_read=3, output_tokens=4,
        )
        write_rows(project / "primary.jsonl", [row])
        subagents = project / "subagents"
        subagents.mkdir()
        write_rows(subagents / "child.jsonl", [row])

        result = self.import_source()
        events = self.unibase.active_event_rows("claude")

        self.assertEqual(result["events"], 1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["cache_write_tokens"], 2)
        self.assertEqual(events[0]["cache_read_tokens"], 3)
        with self.unibase.connect(readonly=True) as conn:
            dump = " ".join(str(value) for row in conn.execute("select * from event_variants") for value in row)
        self.assertNotIn("private text is not indexed", dump)
        self.assertNotIn("private-session", dump)
        self.assertNotIn("same-event", dump)

    def test_idless_fallback_is_source_independent(self):
        row = assistant_event("", "session-1", "2026-07-16T12:00:00Z", "claude-sonnet-5", input_tokens=8)
        project_a = self.projects_path / "a"
        project_b = self.projects_path / "b"
        project_a.mkdir()
        project_b.mkdir()
        write_rows(project_a / "one.jsonl", [row])
        write_rows(project_b / "two.jsonl", [row])

        self.import_source()

        self.assertEqual(len(self.unibase.active_event_rows("claude")), 1)

    def test_source_file_registry_does_not_store_project_or_transcript_names(self):
        project = self.projects_path / "private-project-name"
        project.mkdir()
        row = assistant_event(
            "private-message", "private-session", "2026-07-16T12:00:00Z", "claude-sonnet-5",
            input_tokens=5,
        )
        write_rows(project / "private-session-uuid.jsonl", [row])

        self.import_source()

        with self.unibase.connect(readonly=True) as conn:
            stored = " ".join(row[0] for row in conn.execute("select relative_path from source_files"))
        self.assertNotIn("private-project-name", stored)
        self.assertNotIn("private-session", stored)

    def test_append_partial_replace_and_delete_reconcile(self):
        transcript = self.projects_path / "session.jsonl"
        first = assistant_event("event-1", "session-1", "2026-07-16T12:00:00Z", "claude-sonnet-5", input_tokens=5)
        second = assistant_event("event-2", "session-1", "2026-07-16T12:01:00Z", "claude-sonnet-5", output_tokens=7)
        first_line = (json.dumps(first) + "\n").encode()
        second_line = (json.dumps(second) + "\n").encode()
        split = len(second_line) // 2
        transcript.write_bytes(first_line + second_line[:split])

        initial = self.import_source()
        self.assertEqual(initial["events"], 1)
        with transcript.open("ab") as handle:
            handle.write(second_line[split:])
        appended = self.import_source()
        self.assertEqual(appended["events"], 2)

        replacement = assistant_event("event-3", "session-2", "2026-07-16T13:00:00Z", "claude-fable-5", input_tokens=11)
        transcript.write_text(json.dumps(replacement) + "\n", encoding="utf-8")
        replaced = self.import_source()
        self.assertEqual(replaced["events"], 1)
        self.assertEqual(self.unibase.active_event_rows("claude")[0]["input_tokens"], 11)

        transcript.unlink()
        removed = self.import_source()
        self.assertEqual(removed["events"], 0)

    def test_normal_refresh_reconciles_deletions_retained_by_resync(self):
        transcript = self.projects_path / "session.jsonl"
        first = assistant_event("event-1", "session-1", "2026-07-16T12:00:00Z", "claude-sonnet-5", input_tokens=5)
        second = assistant_event("event-2", "session-1", "2026-07-16T12:01:00Z", "claude-sonnet-5", input_tokens=7)
        write_rows(transcript, [first, second])
        self.import_source()
        transcript.write_text(json.dumps(first) + "\n", encoding="utf-8")

        claude_usage.import_claude_source(
            self.unibase,
            self.unibase.sources("claude")[0],
            force_full_scan=True,
            non_destructive=True,
        )

        self.assertEqual(len(self.unibase.active_event_rows("claude")), 2)
        self.assertTrue(self.unibase.sources("claude")[0]["stale"])
        with patch.object(dashboard_api, "register_default_sources"):
            dashboard_api.refresh_enabled_sources(self.unibase_path)
        self.assertEqual(len(self.unibase.active_event_rows("claude")), 1)
        self.assertFalse(self.unibase.sources("claude")[0]["stale"])


if __name__ == "__main__":
    unittest.main()
