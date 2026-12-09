import datetime as dt
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import dashboard_api
import host_snapshots
import local_archives
import unibase


class RequestsApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.path = Path(self.temp_dir.name) / "unibase.sqlite3"
        self.db = unibase.Unibase(self.path)
        for provider in unibase.PROVIDERS:
            self.db.register_source(unibase.DiscoveredSource(
                f"{provider}-live", provider, "live", Path("/private/source"), "live", f"Live {provider}",
                True, 1000, None, None, "ready",
            ))
        self.pricing = {
            "source": "test", "url": "", "loaded_at": "now",
            "models": dashboard_api.FALLBACK_PRICING,
            "fallback": dashboard_api.FALLBACK_PRICING,
            "error": None,
        }

    def add_event(self, index, timestamp, provider="codex", model="gpt-5.5", *, failed=False, recorded=False):
        parsed = unibase.parse_iso_timestamp(timestamp)
        recorded = recorded or provider == "opencode"
        self.db.add_event(f"{provider}-live", None, {
            "provider": provider,
            "event_key": f"private-event-{index}",
            "stream_key": f"private-session-{index % 3}",
            "timestamp_utc": timestamp,
            "occurred_at": int(parsed.timestamp()),
            "model": model,
            "native_provider_id": "openai",
            "semantics": {
                "codex": "exact", "claude": "claude_metadata", "opencode": "opencode_recorded",
                "antigravity": "antigravity_transcript", "zcode": "zcode_recorded",
                "cliproxy": "cliproxy_keeper",
            }[provider],
            "classification": "usage_update",
            "input_tokens": index + 1,
            "cache_read_tokens": 2,
            "cache_write_tokens": 3,
            "output_tokens": 4,
            "reasoning_tokens": 1,
            "cost_usd": 0.01 if recorded else None,
            "cost_kind": "recorded" if recorded else "unavailable",
            "failed": failed,
        }, 1)

    def load(self, **kwargs):
        with patch.object(dashboard_api, "load_pricing", return_value=self.pricing):
            return dashboard_api.load_requests(self.path, **kwargs)

    def test_numbered_pages_and_snapshot_stay_stable_after_append(self):
        for index in range(30):
            self.add_event(index, f"2026-07-16T12:{index:02d}:00Z")
        self.db.rebuild_active_events()
        first = self.load(page=1, page_size=10)
        second = self.load(page=2, page_size=10, snapshot=first["snapshot"])
        first_timestamp = first["items"][0]["timestamp"]

        self.add_event(99, "2026-07-16T13:00:00Z")
        self.db.rebuild_active_events()
        stable = self.load(page=1, page_size=10, snapshot=first["snapshot"])

        self.assertEqual(first["total_pages"], 3)
        self.assertTrue(first["has_next"])
        self.assertTrue(second["has_previous"])
        self.assertEqual(stable["items"][0]["timestamp"], first_timestamp)

    def test_grouped_page_size_counts_branches_without_loading_children(self):
        for minute in range(12):
            self.add_event(minute * 2, f"2026-07-16T12:{minute:02d}:10Z")
            self.add_event(minute * 2 + 1, f"2026-07-16T12:{minute:02d}:40Z", provider="claude")
        self.db.rebuild_active_events()

        original_bucket_start = dashboard_api._bucket_start
        grouped_events = []

        def group_event(timestamp, group, timezone):
            if timestamp.endswith("Z"):
                grouped_events.append(timestamp)
            return original_bucket_start(timestamp, group, timezone)

        with patch.object(dashboard_api, "_bucket_start", side_effect=group_event):
            payload = self.load(group="1m", page=1, page_size=10)

        self.assertEqual(len(grouped_events), 24)
        self.assertEqual(payload["total_top_level_rows"], 12)
        self.assertEqual(len(payload["items"]), 10)
        self.assertTrue(all(branch["count"] == 2 for branch in payload["items"]))
        self.assertTrue(all(branch["children"] == [] and branch["child_page"] == 0 for branch in payload["items"]))

    def test_grouped_children_use_page_size_and_snapshot(self):
        for index in range(25):
            self.add_event(index, f"2026-07-16T12:{index:02d}:00Z")
        self.add_event(25, "2026-07-16T11:59:59Z")
        self.add_event(26, "2026-07-16T13:00:00Z")
        self.db.rebuild_active_events()
        initial = self.load(group="1h", page_size=10)
        selected = initial["items"][1]
        bucket = selected["bucket_start"]
        original = dashboard_api._request_item

        with patch.object(dashboard_api, "load_pricing", return_value=self.pricing), patch.object(
            dashboard_api, "_request_item", wraps=original
        ) as request_item:
            second = dashboard_api.load_requests(
                self.path,
                group="1h",
                page_size=10,
                snapshot=initial["snapshot"],
                bucket_start=bucket,
                child_page=2,
            )
        third = self.load(
            group="1h",
            page_size=10,
            snapshot=initial["snapshot"],
            bucket_start=bucket,
            child_page=3,
        )

        self.assertEqual(initial["total_top_level_rows"], 3)
        self.assertEqual(second["total_top_level_rows"], 3)
        self.assertEqual(selected["count"], 25)
        self.assertEqual(selected["input"], 325)
        self.assertEqual(second["items"][0]["input"], 325)
        self.assertEqual(selected["child_total_pages"], 3)
        self.assertEqual(len(second["items"][0]["children"]), 10)
        self.assertEqual(second["items"][0]["child_page"], 2)
        self.assertTrue(second["items"][0]["child_has_previous"])
        self.assertTrue(second["items"][0]["child_has_next"])
        self.assertEqual(second["items"][0]["children"][0]["input"], 15)
        self.assertEqual(second["items"][0]["children"][-1]["input"], 6)
        self.assertEqual(len(third["items"][0]["children"]), 5)
        self.assertFalse(third["items"][0]["child_has_next"])
        self.assertEqual(request_item.call_count, 10)

    def test_grouped_windows_and_totals_use_requested_timezone(self):
        self.add_event(1, "2026-07-16T21:01:00Z")
        self.add_event(2, "2026-07-16T21:14:00Z")
        self.add_event(3, "2026-07-16T21:15:00Z")
        self.db.rebuild_active_events()

        payload = self.load(group="15m", page_size=10, timezone_name="Europe/Moscow")

        self.assertEqual(payload["timezone"], "Europe/Moscow")
        self.assertEqual(
            [(item["bucket_start"], item["bucket_end"], item["count"], item["input"]) for item in payload["items"]],
            [
                ("2026-07-17T00:15:00+03:00", "2026-07-17T00:30:00+03:00", 1, 4),
                ("2026-07-17T00:00:00+03:00", "2026-07-17T00:15:00+03:00", 2, 5),
            ],
        )

    def test_dst_fall_back_hours_are_distinct(self):
        self.add_event(1, "2026-11-01T05:30:00Z")
        self.add_event(2, "2026-11-01T06:30:00Z")
        self.db.rebuild_active_events()

        payload = self.load(group="1h", page_size=10, timezone_name="America/New_York")

        self.assertEqual(len(payload["items"]), 2)
        self.assertNotEqual(payload["items"][0]["bucket_start"], payload["items"][1]["bucket_start"])
        self.assertEqual(
            {item["bucket_end"] for item in payload["items"]},
            {"2026-11-01T01:00:00-05:00", "2026-11-01T02:00:00-05:00"},
        )
        for item, expected in zip(payload["items"], (3, 2), strict=True):
            expanded = self.load(
                group="1h", page_size=10, timezone_name="America/New_York",
                snapshot=payload["snapshot"], bucket_start=item["bucket_start"],
            )
            self.assertEqual([child["input"] for child in expanded["items"][0]["children"]], [expected])

    def test_24h_window_starts_at_first_real_time_after_havana_midnight_gap(self):
        day = "2026-03-08"
        for index, timestamp in enumerate((
            "2026-03-08T04:59:59Z", "2026-03-08T05:00:00Z",
            "2026-03-09T03:59:59Z", "2026-03-09T04:00:00Z",
        )):
            self.add_event(index, timestamp)
        self.db.rebuild_active_events()
        filters = dict(group="24h", timezone_name="America/Havana", range_name="custom", start_day=day, end_day=day)
        payload = self.load(**filters)
        self.assertEqual(len(payload["items"]), 1)
        bucket = payload["items"][0]
        self.assertEqual(bucket["bucket_start"], "2026-03-08T01:00:00-04:00")
        self.assertEqual(bucket["bucket_end"], "2026-03-09T00:00:00-04:00")
        self.assertEqual(bucket["count"], 2)

    def test_24h_window_includes_both_midnights_during_st_johns_fold(self):
        for index, timestamp in enumerate((
            "2010-11-07T02:30:00Z", "2010-11-07T02:31:00Z",
            "2010-11-07T03:30:00Z", "2010-11-08T03:29:59Z", "2010-11-08T03:30:00Z",
        )):
            self.add_event(index, timestamp)
        self.db.rebuild_active_events()

        for day, start, end, count in (
            ("2010-11-06", "2010-11-06T00:00:00-02:30", "2010-11-07T00:00:00-03:30", 1),
            ("2010-11-07", "2010-11-07T00:00:00-02:30", "2010-11-08T00:00:00-03:30", 3),
        ):
            with self.subTest(day=day):
                filters = dict(group="24h", timezone_name="America/St_Johns", range_name="custom",
                               start_day=day, end_day=day)
                payload = self.load(**filters)
                self.assertEqual(len(payload["items"]), 1)
                bucket = payload["items"][0]
                self.assertEqual((bucket["bucket_start"], bucket["bucket_end"], bucket["count"]), (start, end, count))
                branch = self.load(snapshot=payload["snapshot"], bucket_start=start, **filters)["items"][0]
                self.assertEqual(len(branch["children"]), count)
                for child in branch["children"]:
                    self.assertEqual(child["local_timestamp"][:10], day)
                    self.assertLessEqual(unibase.parse_iso_timestamp(start), unibase.parse_iso_timestamp(child["timestamp"]))
                    self.assertLess(unibase.parse_iso_timestamp(child["timestamp"]), unibase.parse_iso_timestamp(end))

    def test_request_status_and_provider_recorded_cost_titles(self):
        self.add_event(1, "2026-07-16T12:00:00Z", provider="opencode")
        self.add_event(2, "2026-07-16T12:01:00Z", provider="zcode", recorded=True)
        self.add_event(3, "2026-07-16T12:02:00.123456789Z", provider="cliproxy", failed=True)
        self.db.rebuild_active_events()
        payload = self.load()
        self.assertIsNone(payload["host_coverage"])
        proxy, zcode, opencode = payload["items"]
        self.assertIs(proxy["failed"], True)
        self.assertEqual(proxy["timestamp"], "2026-07-16T12:02:00.123456789Z")
        self.assertEqual(proxy["local_timestamp"], "2026-07-16T12:02:00.123456+00:00")
        for item, label in ((zcode, "ZCode"), (opencode, "OpenCode")):
            self.assertIs(item["failed"], False)
            self.assertEqual(item["cost_label"], f"Recorded by {label}")
            self.assertEqual(item["cost_title"], item["cost_label"])

    def test_nanosecond_timestamp_paths_with_python_310_parser(self):
        timestamp = "2026-07-16T12:02:00.123456789Z"
        self.add_event(1, timestamp, provider="cliproxy")
        self.db.rebuild_active_events()
        datetime = dt.datetime

        class Python310Datetime(datetime):
            @classmethod
            def fromisoformat(cls, value):
                fraction = re.search(r"\.(\d+)", value)
                if value.endswith("Z") or fraction and len(fraction[1]) not in (3, 6):
                    raise ValueError("Unsupported ISO timestamp on Python 3.10")
                return datetime.fromisoformat(value)

        expected = datetime(2026, 7, 16, 12, 2, 0, 123456, tzinfo=dt.timezone.utc)
        with patch.object(unibase.dt, "datetime", Python310Datetime):
            self.assertEqual(unibase.parse_iso_timestamp(timestamp), expected)
            self.assertEqual(unibase.parse_iso_timestamp("2026-07-16T12:02:00.1Z").microsecond, 100000)
            self.assertEqual(unibase.parse_iso_timestamp("2026-07-16T12:02:00.123456789123Z"), expected)
            self.assertEqual(local_archives._timestamp(timestamp), expected)
            self.assertLess(local_archives._time_key(timestamp), local_archives._time_key(timestamp.replace("789Z", "790Z")))
            self.assertEqual(host_snapshots._parse_iso_timestamp(timestamp), (timestamp, expected))
            for bad in (
                "2026-07-16T12:02:00+02:99",
                "2026-07-16T12:02:00+24:00",
                "2026-07-16T12:02:00+02:99:00.000001",
            ):
                with self.assertRaises(ValueError):
                    unibase.parse_iso_timestamp(bad)
                with self.assertRaises(host_snapshots.SnapshotValidationError):
                    host_snapshots._parse_iso_timestamp(bad)
            payload = self.load(group="1m")
            bucket, = payload["items"]
            expanded = self.load(group="1m", snapshot=payload["snapshot"], bucket_start=bucket["bucket_start"])
            event, = expanded["items"][0]["children"]
            self.assertEqual(event["timestamp"], timestamp)
            self.assertEqual(event["local_timestamp"], expected.isoformat())

    def test_all_provider_fields_and_privacy(self):
        self.add_event(1, "2026-07-16T12:00:00Z", provider="codex")
        self.add_event(2, "2026-07-16T12:01:00Z", provider="claude")
        self.add_event(3, "2026-07-16T12:02:00Z", provider="opencode")
        self.add_event(4, "2026-07-16T12:03:00Z", provider="antigravity", model="gemini-4-neon-high")
        self.add_event(5, "2026-07-16T12:04:00Z", provider="zcode", model="GLM-5.4")
        self.add_event(6, "2026-07-16T12:05:00.123456789Z", provider="cliproxy", model="openrouter/free")
        self.db.rebuild_active_events()

        payload = self.load(provider="all")
        encoded = json.dumps(payload)

        self.assertEqual({item["provider"] for item in payload["items"]}, set(unibase.PROVIDERS))
        zcode = self.load(provider="zcode")
        item, = zcode["items"]
        self.assertEqual(item["event_label"], "Recorded by ZCode")
        self.assertEqual(item["cost_kind"], "unavailable")
        item, = self.load(provider="cliproxy")["items"]
        self.assertEqual(item["event_label"], "Recorded by CLIProxy")
        self.assertEqual(item["timestamp"], "2026-07-16T12:05:00.123456789Z")
        self.assertEqual((item["cost"], item["cost_kind"]), (0.0, "estimated"))
        antigravity = self.load(provider="antigravity")
        self.assertEqual(antigravity["provider"], "antigravity")
        self.assertEqual(len(antigravity["items"]), 1)
        self.assertEqual(antigravity["items"][0]["event_label"], "Antigravity transcript")
        self.assertEqual(antigravity["items"][0]["cost_kind"], "estimated")
        self.assertTrue(all("cache_read" in item and "cache_write" in item and "cached" in item for item in payload["items"]))
        for forbidden in ("private-event", "private-session", "/private/source", "response_id", "event_key", "stream_key"):
            self.assertNotIn(forbidden, encoded)

    def test_committed_auto_review_preference_is_ignored(self):
        self.add_event(1, "2026-07-16T12:00:00Z")
        self.add_event(2, "2026-07-16T12:01:00Z", model=dashboard_api.AUTO_REVIEW_MODEL)
        self.db.update_settings(1, True)
        self.db.rebuild_active_events()

        payload = self.load()

        self.assertEqual(
            [item["model"] for item in payload["items"]],
            ["Codex · codex-auto-review", "Codex · gpt-5.5"],
        )

    def test_invalid_parameters_and_empty_page(self):
        self.db.rebuild_active_events()
        empty = self.load(page=1, page_size=25)
        self.assertEqual(empty["items"], [])
        self.assertEqual(empty["total_pages"], 1)
        with self.assertRaises(ValueError):
            self.load(group="2h")
        with self.assertRaises(ValueError):
            self.load(page_size=12)
        with self.assertRaises(ValueError):
            self.load(page=0)
        with self.assertRaises(ValueError):
            self.load(child_page=0)
        with self.assertRaises(ValueError):
            self.load(bucket_start="2026-07-16T12:00:00+00:00")

    def test_snapshot_rejects_updates_to_existing_rows(self):
        self.add_event(1, "2026-07-16T12:00:00Z")
        self.db.rebuild_active_events()
        first = self.load(page=1, page_size=10)
        with self.db.connect() as conn:
            conn.execute("update active_events set input_tokens = input_tokens + 1")
            conn.execute("update app_settings set generation = generation + 1 where id = 1")

        with self.assertRaises(dashboard_api.SnapshotConflict):
            self.load(page=1, page_size=10, snapshot=first["snapshot"])

    def test_ungrouped_page_prices_only_requested_rows(self):
        for index in range(100):
            self.add_event(index, f"2026-07-16T{index // 60:02d}:{index % 60:02d}:00Z")
        self.db.rebuild_active_events()
        original = dashboard_api._request_item

        with patch.object(dashboard_api, "load_pricing", return_value=self.pricing), patch.object(
            dashboard_api, "_request_item", wraps=original
        ) as request_item:
            payload = dashboard_api.load_requests(self.path, page=3, page_size=10)

        self.assertEqual(len(payload["items"]), 10)
        self.assertEqual(request_item.call_count, 10)

    def test_page_and_snapshot_use_one_read_transaction(self):
        self.add_event(1, "2026-07-16T12:00:00Z")
        self.db.rebuild_active_events()
        original_digest = dashboard_api._requests_snapshot_digest
        updated = False

        def update_after_digest(rows):
            nonlocal updated
            buffered = list(rows)
            digest = original_digest(buffered)
            if not updated:
                updated = True
                with self.db.connect() as conn:
                    conn.execute("update active_events set input_tokens = input_tokens + 100")
            return digest

        with patch.object(dashboard_api, "load_pricing", return_value=self.pricing), patch.object(
            dashboard_api, "_requests_snapshot_digest", side_effect=update_after_digest
        ):
            payload = dashboard_api.load_requests(self.path, page=1, page_size=10)

        self.assertEqual(payload["items"][0]["input"], 2)
        with self.assertRaises(dashboard_api.SnapshotConflict):
            self.load(page=1, page_size=10, snapshot=payload["snapshot"])


if __name__ == "__main__":
    unittest.main()
