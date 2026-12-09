import datetime as dt
import io
import json
import os
import queue
import sqlite3
import tempfile
import threading
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import dashboard_api as api
import host_snapshots
from unibase import Unibase


TODAY = dt.datetime(2026, 12, 8, 12, tzinfo=dt.timezone.utc)
PRICING = {
    "source": "test",
    "url": "",
    "loaded_at": "fixed",
    "models": {"known": {"input_cost_per_token": 0.017, "output_cost_per_token": 0.013}},
    "fallback": {},
    "error": None,
}
TRANSITIONS = {
    "America/New_York": ("2026-03-08T07:00:00", "2026-11-01T06:00:00"),
    "Europe/Berlin": ("2026-03-29T01:00:00", "2026-10-25T01:00:00"),
    "Australia/Lord_Howe": ("2026-04-04T15:00:00", "2026-10-03T15:30:00"),
    "Asia/Kathmandu": ("1985-12-31T18:30:00",),
    "America/Sao_Paulo": ("2018-11-04T03:00:00",),
    "America/St_Johns": ("2010-11-07T02:31:00",),
}
ZONES = ("UTC", "Europe/Moscow", "Asia/Kolkata", *tuple(TRANSITIONS)[:3])


def utc_seconds(iso_time):
    return int(dt.datetime.fromisoformat(iso_time).replace(tzinfo=dt.timezone.utc).timestamp())


class FixedClock(dt.datetime):
    @classmethod
    def now(cls, tz=None):
        return TODAY.astimezone(tz) if tz else TODAY.replace(tzinfo=None)


def insert_active_events(path, rows):
    # These fixtures exercise the actual active_events schema and its indexes.
    with sqlite3.connect(path, factory=api.ClosingConnection) as conn:
        conn.executemany(
            "insert into active_events values (" + ", ".join(["?"] * 21) + ")",
            rows,
        )


def active_event(event_id, timestamp, provider="codex", model="known", *,
                 native=None, tokens=5, cost=None, kind="unavailable", stream="shared"):
    return (
        event_id, event_id, 0, provider, f"event-{event_id}", stream,
        dt.datetime.fromtimestamp(timestamp, dt.timezone.utc).isoformat(), timestamp,
        model, native, "exact" if event_id % 2 else "cumulative_fallback",
        ("usage_update", "counter_reset", "unverifiable_event")[event_id % 3],
        tokens, 0, 3, 1, 1, 2, cost, kind, 0,
    )


def reference_usage_groups(conn, provider, start, end, ignore, _day_sql, *,
                           cte_sql, cte_params, historical_enabled, merge_hosts=True,
                           exclude_cliproxy_from_all=False, **_options):
    where, params = api._usage_where(
        provider, start, end, ignore, exclude_cliproxy_from_all=exclude_cliproxy_from_all,
    )
    accept_estimates = "1" if historical_enabled else "host != 'local'"
    pricing_day = (
        "case when host = 'local' and effective_cost is null then substr(timestamp_utc, 1, 10) end"
        if historical_enabled else "null"
    )
    sql = f"""
        {cte_sql}
        select mm_local_day(occurred_at) day, {pricing_day} pricing_day,
               provider, model, coalesce(nullif(native_provider_id, ''), provider) native_provider_id,
               count(*) event_count,
               sum(input_tokens) input_tokens, sum(cache_read_tokens) cache_read_tokens,
               sum(cache_write_tokens) cache_write_tokens, sum(output_tokens) output_tokens,
               sum(reasoning_tokens) reasoning_tokens,
               sum(case when cost_kind = 'recorded' then effective_cost else 0.0 end) recorded_cost,
               sum(case when cost_kind = 'estimated' then effective_cost end) stored_estimated_cost,
               sum(case when effective_cost is null then input_tokens else 0 end) repriced_input_tokens,
               sum(case when effective_cost is null then cache_read_tokens else 0 end) repriced_cache_read_tokens,
               sum(case when effective_cost is null then max(cache_write_tokens, 0)
                        else 0 end) repriced_cache_write_tokens,
               sum(case when effective_cost is null then min(max(cache_write_1h_tokens, 0), max(cache_write_tokens, 0))
                        else 0 end) repriced_cache_write_1h_tokens,
               sum(case when effective_cost is null then output_tokens else 0 end) repriced_output_tokens,
               sum(effective_cost is null) repriced_events,
               sum(classification = 'counter_reset') counter_resets,
               sum(classification = 'unverifiable_event') unverifiable_events,
               sum(semantics = 'exact') exact_usage_events,
               sum(semantics = 'cumulative_fallback') fallback_usage_events,
               min(occurred_at) first_occurred_at, min(canonical_event_id) first_event_id,
               host
        from (select *,
                     case when cost_kind = 'recorded' or (cost_kind = 'estimated' and {accept_estimates})
                          then cost_usd end effective_cost
              from unified_active_events)
        {where}
        group by host, day, pricing_day, provider, model, native_provider_id
        order by first_occurred_at, first_event_id
    """
    rows = [dict(row) for row in conn.execute(sql, (*cte_params, *params))]
    return api._merge_usage_group_rows(rows) if merge_hosts else rows


@contextmanager
def reference_usage_queries():
    # Keep the response assembly the same while using the pre-optimization CTE
    # path, per-event local date conversion and a separate chart scan.
    with ExitStack() as stack:
        for name in ("_usage_time_bounds", "_usage_session_rows", "_chart_group_rows",
                     "_activity_timestamps", "_repriced_models"):
            fn = getattr(api, name)

            def query(*args, _fn=fn, sources=None, disabled_models=None, **kwargs):
                return _fn(*args, **kwargs)

            stack.enter_context(patch.object(api, name, query))
        stack.enter_context(patch.object(api, "_usage_group_rows", reference_usage_groups))
        stack.enter_context(patch.object(api, "_utc_offset_segments", return_value=()))
        yield


class UsageQueryParityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.local_db = Unibase(self.root / "local" / "unibase.sqlite3")
        self.remote_db = Unibase(self.root / "remote" / "unibase.sqlite3")
        self.path = self.local_db.path
        self.inbox = self.root / "inbox"

    def publish_remote(self, *, historical_pricing=True):
        with self.remote_db.connect() as conn:
            conn.execute("update app_settings set historical_pricing = ?", (int(historical_pricing),))
        host_snapshots.export_host_snapshot(self.remote_db.path, self.inbox / "usage.mm.sqlite", host_id="a-peer")
        self.assertEqual(host_snapshots.sync_inbox_snapshots(
            self.path, sync_dirs=(self.inbox,), local_host_id="local-usage",
        ), [])

    def load(self, **kwargs):
        return api.load_unibase_usage(
            self.path, pricing=PRICING, sync_dirs=(self.inbox,),
            local_host_id="local-usage", local_display_name="Local Test",
            peers_file=self.root / "unused-peers.json", explicit_peers_file=True, **kwargs,
        )

    def test_exact_response_parity_across_hosts_zones_and_filters(self):
        instants = set()
        for zone_name in ZONES:
            zone = ZoneInfo(zone_name)
            for transition in TRANSITIONS.get(zone_name, ()):
                timestamp = utc_seconds(transition)
                local_date = dt.datetime.fromtimestamp(timestamp, zone).date()
                midnight = int(dt.datetime.combine(local_date, dt.time.min, zone).timestamp())
                instants.update(boundary + offset for boundary in (timestamp, midnight) for offset in (-1, 0, 1))
        for day in ("2026-11-12", "2026-12-05", "2026-12-06", "2026-12-08"):
            midnight = utc_seconds(day + "T00:00:00")
            instants.update(midnight + offset for offset in (-601, -1, 0, 1, 43190))

        for host_index, db in enumerate((self.local_db, self.remote_db)):
            rows = []
            for event_id, timestamp in enumerate(sorted(instants, reverse=not host_index), 1):
                slot = event_id % 10
                model = ("disabled", api.AUTO_REVIEW_MODEL, "missing-fixture")[slot] if slot < 3 else "known"
                provider = "codex" if slot == 1 or slot % 2 == 0 else "claude"
                kind = ("recorded", "estimated", "unavailable")[event_id % 3] if model == "known" else "unavailable"
                cost = (0.013, 1e-9, 0.077)[event_id % 3] if kind != "unavailable" else None
                rows.append(active_event(
                    event_id, timestamp, provider, model, native=(None, "", provider, "gateway")[event_id % 4],
                    tokens=event_id % 13, kind=kind, cost=cost, stream=f"shared-{event_id % 4}",
                ))
            insert_active_events(db.path, rows)

        scenarios = (
            {"range_name": "all", "chart_range": "30d"},
            {"range_name": "all", "chart_range": "all"},
            {"range_name": "7d", "chart_range": "30d"},
            {"range_name": "custom", "start_day": "2026-03-08", "end_day": "2026-11-07",
             "chart_range": "custom", "chart_start_day": "2026-10-03", "chart_end_day": "2026-11-02"},
            {"range_name": "custom", "start_day": "2026-02-01", "end_day": "2026-02-04",
             "chart_range": "custom", "chart_start_day": "2026-02-01", "chart_end_day": "2026-02-03"},
        )
        with patch.object(dt, "datetime", FixedClock), patch.dict(os.environ, {"METERMESH_FREEZE_ESTIMATES": ""}):
            for enabled in (True, False):
                self.publish_remote(historical_pricing=enabled)
                with self.local_db.connect() as conn:
                    conn.execute(
                        "update app_settings set historical_pricing = ?, merge_models_across_providers = ?",
                        (int(enabled), int(not enabled)),
                    )
                    conn.execute("delete from disabled_models")
                    if not enabled:
                        conn.execute("insert into disabled_models values ('disabled', 'test')")
                for host in ("local", "all", "a-peer"):
                    for zone in ZONES:
                        for index, scenario in enumerate(scenarios):
                            provider = ("all", "codex", "claude", "all", "opencode")[index]
                            options = dict(
                                scenario, host=host, timezone_name=zone, provider=provider,
                                ignore_auto_review=index % 2 == 1, workdays_only=index % 2 == 0,
                                include_diagnostics=index != 4,
                            )
                            with self.subTest(enabled=enabled, **options), redirect_stdout(io.StringIO()):
                                actual = self.load(**options)
                                with reference_usage_queries():
                                    expected = self.load(**options)
                                self.assertEqual(
                                    json.dumps(actual, ensure_ascii=False), json.dumps(expected, ensure_ascii=False),
                                )

    def test_chart_reuse_preserves_per_host_ties_and_missing_models(self):
        beginning = utc_seconds("2026-11-12T00:00:00")
        recent = utc_seconds("2026-12-06T12:00:00")
        insert_active_events(self.path, [
            active_event(1, beginning, model="z-first", native="codex", tokens=3),
            active_event(2, beginning + 1, model="z-first", native="gateway", tokens=6),
            active_event(3, beginning + 2, model="chart-only", tokens=2),
            active_event(4, recent, model="known"),
        ])
        insert_active_events(self.remote_db.path, [
            active_event(1, beginning, model="a-first", tokens=10),
        ])
        # The tied per-host rows both have the same minimum timestamp and ID.
        self.publish_remote()
        with patch.object(dt, "datetime", FixedClock), redirect_stdout(io.StringIO()):
            with patch.object(api, "_chart_group_rows", side_effect=AssertionError("redundant chart query")), patch.object(
                api, "_repriced_models", side_effect=AssertionError("redundant pricing query"),
            ):
                reused = self.load(range_name="all", chart_range="30d")
            with reference_usage_queries():
                original = self.load(range_name="all", chart_range="30d")
            wider = self.load(range_name="7d", chart_range="30d")
        self.assertEqual(json.dumps(reused), json.dumps(original))
        self.assertEqual(
            [row["model"] for row in reused["chart"]["models"]][:2],
            ["a-first", "z-first"],
        )
        self.assertEqual(wider["pricing"]["missing_models"], ["a-first", "chart-only", "z-first"])
        self.assertEqual([row["model"] for row in wider["models"]], ["known"])

    def test_day_filter_falls_back_for_a_fold_across_midnight(self):
        timezone = ZoneInfo("America/St_Johns")
        transition = utc_seconds(TRANSITIONS["America/St_Johns"][0])
        insert_active_events(self.path, [
            active_event(index, transition + delta)
            for index, delta in enumerate((-61, -1, 0, 1, 3600), 1)
        ])
        options = dict(timezone_name=timezone.key, chart_range="custom",
                       chart_start_day="2010-11-07", chart_end_day="2010-11-07")
        with redirect_stdout(io.StringIO()), patch.object(dt, "datetime", FixedClock), patch.object(
            api, "_chart_group_rows", wraps=api._chart_group_rows,
        ) as chart_query:
            actual = self.load(**options)
            chart_query.assert_called_once()
        # Two local dates occur after the first midnight: 00:00 before the
        # fold, then 23:01 on the previous date, then a second 00:00.
        by_day = {row["day"]: row["total_tokens"] for row in actual["chart"]["daily"]}
        self.assertEqual(by_day, {"2010-11-06": 12, "2010-11-07": 12})
        self.assertEqual(actual["activity"]["request_count"], 4)
        self.assertEqual(actual["activity"]["days"][0]["request_count"], 2)

        # Active seconds crossing the midnight fold must split 1s on Sunday
        # (2010-11-07) and 599s on Saturday (2010-11-06), matching per-second classification.
        fold_filters = api.resolve_chart_range(
            "custom", "2010-11-06", "2010-11-07", False, today=dt.date(2010, 11, 7)
        )
        fold_activity = api.activity_from_timestamps(
            [transition - 1],
            fold_filters,
            timezone,
            idle_timeout_seconds=600,
            non_working_weekdays=(6,),
            workdays_only=True,
        )
        by_activity_day = {row["day"]: row for row in fold_activity["days"]}
        self.assertEqual(by_activity_day["2010-11-06"]["active_seconds"], 599)
        self.assertEqual(by_activity_day["2010-11-06"]["excluded_active_seconds"], 0)
        self.assertEqual(by_activity_day["2010-11-07"]["active_seconds"], 0)
        self.assertEqual(by_activity_day["2010-11-07"]["excluded_active_seconds"], 1)
        self.assertEqual(fold_activity["total_seconds"], 599)
        self.assertEqual(fold_activity["focus_blocks"], 1)

    def test_int64_sums_merge_in_python_for_chart_and_usage(self):
        amount = (1 << 63) - 2
        timestamp = utc_seconds("2026-12-06T12:00:00")
        insert_active_events(self.path, [active_event(1, timestamp, tokens=amount)])
        insert_active_events(self.remote_db.path, [active_event(1, timestamp, tokens=4)])
        self.publish_remote()
        with patch.object(dt, "datetime", FixedClock), redirect_stdout(io.StringIO()):
            for ranges in (("all", "30d"), ("all", "all"), ("7d", "30d")):
                with self.subTest(ranges=ranges):
                    actual = self.load(range_name=ranges[0], chart_range=ranges[1])
                    with reference_usage_queries():
                        expected = self.load(range_name=ranges[0], chart_range=ranges[1])
                    self.assertEqual(json.dumps(actual), json.dumps(expected))
                    self.assertEqual(actual["totals"]["input_tokens"], amount + 4)
                    self.assertEqual(actual["chart"]["models"][0]["total_tokens"], amount + 6)

    def test_direct_time_and_activity_queries_use_covering_indexes(self):
        timestamp = utc_seconds("2026-12-06T12:00:00")
        for path in (self.path, self.remote_db.path):
            insert_active_events(path, [active_event(1, timestamp), active_event(2, timestamp + 1)])
        self.publish_remote()
        with host_snapshots.open_federated_connection(
            self.path, sync_dirs=(self.inbox,), local_host_id="local-usage",
        ) as ctx:
            self.assertEqual(ctx.attached_sources, (("local", "main"), ("a-peer", "r0")))
            self.assertEqual(ctx.cte_params, ("local", "a-peer"))
            for provider, exclude_proxy, index in (
                ("all", False, "active_events_time"),
                ("codex", False, "active_events_provider_time"),
                ("all", True, "active_events_provider_time"),
            ):
                for bounds in ((None, None), (timestamp, timestamp + 2)):
                    statements = []
                    ctx.conn.set_trace_callback(statements.append)
                    options = dict(sources=ctx.attached_sources, disabled_models=(),
                                   exclude_cliproxy_from_all=exclude_proxy)
                    self.assertEqual(
                        api._usage_time_bounds(ctx.conn, provider, *bounds, False, **options), (timestamp, timestamp + 2),
                    )
                    self.assertEqual(
                        api._activity_timestamps(ctx.conn, provider, *bounds, False, **options),
                        [timestamp, timestamp, timestamp + 1, timestamp + 1],
                    )
                    ctx.conn.set_trace_callback(None)
                    self.assertEqual(len(statements), 4)
                    for statement in statements[:2]:
                        details = [row[3] for row in ctx.conn.execute("explain query plan " + statement)]
                        self.assertEqual(sum(f"COVERING INDEX {index}" in item for item in details), 2)
                        self.assertFalse(any("SCAN" in line and "CONSTANT ROW" not in line for line in details), details)
                    for statement in statements[2:]:
                        details = [row[3] for row in ctx.conn.execute("explain query plan " + statement)]
                        self.assertTrue(any(f"COVERING INDEX {index}" in item for item in details), details)
                        self.assertFalse(any("TEMP B-TREE" in item for item in details), details)


class LocalDayAndActivityTests(unittest.TestCase):
    def test_integer_sql_at_every_second_around_transitions_and_midnights(self):
        cases = dict(TRANSITIONS, UTC=("2026-07-01T00:00:00",))
        cases["Europe/Moscow"] = ("2026-06-30T21:00:00",)
        cases["Asia/Kolkata"] = ("2026-06-30T18:30:00",)
        with sqlite3.connect(":memory:", factory=api.ClosingConnection) as conn:
            for zone_name, boundaries in cases.items():
                timezone = ZoneInfo(zone_name)
                for boundary in boundaries:
                    with self.subTest(zone=zone_name, boundary=boundary):
                        timestamp = utc_seconds(boundary)
                        start, end = timestamp - 8700, timestamp + 8701
                        segments = api._utc_offset_segments(timezone, start, end)
                        expression = api._local_day_sql(segments)
                        if zone_name in TRANSITIONS:
                            self.assertIn(timestamp, dict(segments))
                            self.assertTrue(expression.startswith("case when"))
                        else:
                            self.assertEqual(len(segments), 1)
                        rows = conn.execute(
                            f"""with recursive times(occurred_at) as (
                                select ? union all select occurred_at + 1 from times where occurred_at + 1 < ?
                            ) select occurred_at, {expression} from times""",
                            (start, end),
                        )
                        for instant, actual in rows:
                            expected = dt.datetime.fromtimestamp(instant, timezone).date().isoformat()
                            self.assertEqual(api._iso_usage_day(actual), expected)

    def test_string_day_fallbacks(self):
        timezone = ZoneInfo("America/New_York")
        for start, end in (
            (None, 12), (5, None), (5, 5), (-10000, 500),
            (utc_seconds("1990-01-01T00:00:00"), utc_seconds("2026-01-01T00:00:00")),
        ):
            self.assertEqual(api._local_day_sql(api._utc_offset_segments(timezone, start, end)),
                             "mm_local_day(occurred_at)")

    def test_activity_against_per_second_reference_and_unsorted_input(self):
        for zone_name in ("UTC", "America/New_York", "Europe/Berlin", "Australia/Lord_Howe"):
            timezone = ZoneInfo(zone_name)
            for boundary in TRANSITIONS.get(zone_name, ("2026-11-01T00:00:00",)):
                timestamp = utc_seconds(boundary)
                day = dt.datetime.fromtimestamp(timestamp, timezone).date()
                start = int(dt.datetime.combine(day, dt.time.min, timezone).timestamp())
                end = int(dt.datetime.combine(day + dt.timedelta(days=2), dt.time.min, timezone).timestamp())
                timestamps = [
                    start - 8, start - 2, start, start + 2, timestamp - 1, timestamp, timestamp + 1,
                    timestamp + 1, end - 86401, end - 86400, end - 1, end,
                ]
                filters = {"range": "custom", "start_day": day.isoformat(),
                           "end_day": (day + dt.timedelta(days=1)).isoformat()}
                idle = 10
                seconds = {instant for ts in timestamps for instant in range(max(ts, start), min(end, ts + idle))}
                active_counts = Counter(dt.datetime.fromtimestamp(ts, timezone).date().isoformat() for ts in seconds)
                request_counts = Counter(
                    dt.datetime.fromtimestamp(ts, timezone).date().isoformat() for ts in timestamps if start <= ts < end
                )
                for workdays_only in (False, True):
                    with self.subTest(zone=zone_name, boundary=boundary, workdays_only=workdays_only):
                        args = (filters, timezone, idle, (5, 6), workdays_only)
                        actual = api.activity_from_timestamps(sorted(timestamps), *args, already_sorted=True)
                        self.assertEqual(actual, api.activity_from_timestamps(timestamps[::-1], *args))
                        for row in actual["days"]:
                            excluded = workdays_only and dt.date.fromisoformat(row["day"]).weekday() in (5, 6)
                            day_seconds = active_counts[row["day"]]
                            requests = request_counts[row["day"]]
                            self.assertEqual(row["active_seconds"], 0 if excluded else day_seconds)
                            self.assertEqual(row["excluded_active_seconds"], day_seconds if excluded else 0)
                            self.assertEqual(row["request_count"], 0 if excluded else requests)
                            self.assertEqual(row["excluded_request_count"], requests if excluded else 0)


class UsageSingleflightTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        path = root / "unibase.sqlite3"
        self.database = Unibase(path)
        self.handler = object.__new__(api.DashboardHandler)
        self.handler.unibase_path = path
        self.handler.db_path = self.handler.opencode_db_path = self.handler.zcode_db_path = root / "unused"
        self.handler.cliproxy_db_path = root / "unused"
        self.handler.host_id = "local-usage"
        self.handler.host_name = "Local Test"
        self.handler.peers_file = root / "no-peers.json"
        self.handler.explicit_peers_file = True
        self.handler.sync_dirs = (root / "no-inbox",)
        self.filters = {
            "range": "all", "start_day": None, "end_day": None, "chart_range": "30d", "chart_start_day": None,
            "chart_end_day": None, "ignore_auto_review": False, "include_diagnostics": False, "workdays_only": False,
            "host": "all", "provider": "all", "timezone": "UTC",
        }
        api._clear_usage_response_cache()
        self.addCleanup(api._clear_usage_response_cache)
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(api, "load_pricing", return_value=PRICING))
        stack.enter_context(patch.object(api, "source_refresh_status", return_value={"state": "idle"}))
        stack.enter_context(patch.object(api, "available_providers", side_effect=lambda *_a, **_kw: [{"fresh": []}]))
        self.waiters = queue.Queue()
        inflight_class = api._InflightUsageCall

        def track_call(epoch):
            call = inflight_class(epoch)
            wait = call.event.wait

            def observed_wait():
                self.waiters.put(True)
                if not wait(5):
                    raise TimeoutError("in-flight usage request failed to signal")

            call.event.wait = observed_wait
            return call

        stack.enter_context(patch.object(api, "_InflightUsageCall", side_effect=track_call))

    def request(self, **kwargs):
        return self.handler.usage_payload(dict(self.filters, **kwargs))

    def payload(self, marker):
        return {"generation": self.database.settings()["generation"], "daily": [{"marker": [marker]}]}

    def test_same_key_aggregates_once_and_returns_independent_payloads(self):
        started, release = threading.Event(), threading.Event()

        def compute(*_args, **_kwargs):
            started.set()
            self.assertTrue(release.wait(5))
            return self.payload("first")

        with patch.object(api, "load_unibase_usage", side_effect=compute) as load, ThreadPoolExecutor(4) as pool:
            leader = pool.submit(self.request)
            try:
                self.assertTrue(started.wait(5))
                followers = [pool.submit(self.request) for _ in range(3)]
                for _ in followers:
                    self.waiters.get(timeout=5)
            finally:
                release.set()
            payloads = [future.result(timeout=5) for future in (leader, *followers)]
            self.assertEqual(payloads, [payloads[0]] * 4)
            payloads[0]["daily"][0]["marker"].append("mutated")
            payloads[1]["available_providers"][0]["fresh"].append("mutated")
            for payload in (*payloads[1:], self.request()):
                self.assertEqual(payload["daily"], [{"marker": ["first"]}])
            self.assertEqual(payloads[2]["available_providers"], [{"fresh": []}])
            load.assert_called_once()
        self.assertFalse(api.USAGE_INFLIGHT)

    def test_different_keys_can_aggregate_concurrently(self):
        entered = threading.Barrier(2, timeout=5)

        def compute(*_args, provider, **_kwargs):
            entered.wait()
            return self.payload(provider)

        with patch.object(api, "load_unibase_usage", side_effect=compute) as load, ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(self.request, provider=provider) for provider in ("codex", "claude")]
            self.assertEqual(
                [future.result(timeout=5)["daily"] for future in futures],
                [[{"marker": ["codex"]}], [{"marker": ["claude"]}]],
            )
            self.assertEqual(load.call_count, 2)
        self.assertFalse(api.USAGE_INFLIGHT)

    def test_failed_leader_releases_waiter_to_retry(self):
        started, release = threading.Event(), threading.Event()

        def fail(*_args, **_kwargs):
            started.set()
            self.assertTrue(release.wait(5))
            raise ValueError("synthetic failure")

        with patch.object(api, "load_unibase_usage", side_effect=fail) as load, ThreadPoolExecutor(2) as pool:
            leader = pool.submit(self.request)
            try:
                self.assertTrue(started.wait(5))
                follower = pool.submit(self.request)
                self.waiters.get(timeout=5)
                load.side_effect = lambda *_a, **_kw: self.payload("recovered")
            finally:
                release.set()
            with self.assertRaisesRegex(ValueError, "synthetic failure"):
                leader.result(timeout=5)
            self.assertEqual(follower.result(timeout=5)["daily"], [{"marker": ["recovered"]}])
            self.assertEqual(load.call_count, 2)
        self.assertFalse(api.USAGE_INFLIGHT)

    def test_invalidation_during_load_never_publishes_an_old_payload(self):
        started, release = threading.Event(), threading.Event()

        def blocked(*_args, **_kwargs):
            started.set()
            self.assertTrue(release.wait(5))
            return self.payload("old")

        with patch.object(api, "load_unibase_usage", side_effect=blocked) as load, ThreadPoolExecutor(3) as pool:
            leader = pool.submit(self.request)
            try:
                self.assertTrue(started.wait(5))
                follower = pool.submit(self.request)
                self.waiters.get(timeout=5)
                api._clear_usage_response_cache()
                load.side_effect = lambda *_a, **_kw: self.payload("new")
                # A new request for the same key can become a leader in the new epoch.
                current = pool.submit(self.request)
                self.assertEqual(current.result(timeout=5)["daily"], [{"marker": ["new"]}])
            finally:
                release.set()
            self.assertEqual(leader.result(timeout=5)["daily"], [{"marker": ["old"]}])
            self.assertEqual(follower.result(timeout=5)["daily"], [{"marker": ["new"]}])
            self.assertEqual(self.request()["daily"], [{"marker": ["new"]}])
            self.assertEqual(load.call_count, 3)
        self.assertFalse(api.USAGE_INFLIGHT)

    def test_generation_change_rejects_the_inflight_payload_for_the_old_key(self):
        started, release = threading.Event(), threading.Event()

        def blocked(*_args, **_kwargs):
            payload = self.payload("old")
            started.set()
            self.assertTrue(release.wait(5))
            return payload

        with patch.object(api, "load_unibase_usage", side_effect=blocked) as load, ThreadPoolExecutor(2) as pool:
            leader = pool.submit(self.request)
            try:
                self.assertTrue(started.wait(5))
                follower = pool.submit(self.request)
                self.waiters.get(timeout=5)
                with self.database.connect() as conn:
                    conn.execute("update app_settings set generation = generation + 1")
                load.side_effect = lambda *_a, **_kw: self.payload("new")
            finally:
                release.set()
            self.assertEqual(leader.result(timeout=5)["daily"], [{"marker": ["new"]}])
            self.assertEqual(follower.result(timeout=5)["daily"], [{"marker": ["new"]}])
            self.assertEqual(load.call_count, 3)
        self.assertFalse(api.USAGE_RESPONSE_CACHE)
        self.assertFalse(api.USAGE_INFLIGHT)

    def test_running_sync_does_not_share_uncacheable_inflight_payload(self):
        started, release = threading.Event(), threading.Event()
        calls = iter(("stale-during-sync", "fresh-during-sync"))

        def compute(*_args, **_kwargs):
            marker = next(calls)
            if marker == "stale-during-sync":
                started.set()
                self.assertTrue(release.wait(5))
            return self.payload(marker)

        with patch.object(api, "source_refresh_status", return_value={"state": "running"}), patch.object(
            api, "load_unibase_usage", side_effect=compute
        ) as load, ThreadPoolExecutor(2) as pool:
            leader = pool.submit(self.request)
            try:
                self.assertTrue(started.wait(5))
                follower = pool.submit(self.request)
                self.waiters.get(timeout=5)
            finally:
                release.set()
            self.assertEqual(leader.result(timeout=5)["daily"], [{"marker": ["stale-during-sync"]}])
            self.assertEqual(follower.result(timeout=5)["daily"], [{"marker": ["fresh-during-sync"]}])
            self.assertEqual(load.call_count, 2)
        self.assertFalse(api.USAGE_RESPONSE_CACHE)
        self.assertFalse(api.USAGE_INFLIGHT)

    def test_direct_cache_clear_invalidates_inflight_epoch(self):
        for hold_lock in (True, False):
            with self.subTest(hold_lock=hold_lock):
                api.USAGE_RESPONSE_CACHE.clear()
                started, release = threading.Event(), threading.Event()

                def blocked(*_args, **_kwargs):
                    started.set()
                    self.assertTrue(release.wait(5))
                    return self.payload("old-before-direct-clear")

                with patch.object(api, "load_unibase_usage", side_effect=blocked) as load, ThreadPoolExecutor(3) as pool:
                    leader = pool.submit(self.request)
                    try:
                        self.assertTrue(started.wait(5))
                        follower = pool.submit(self.request)
                        self.waiters.get(timeout=5)
                        if hold_lock:
                            with api.USAGE_RESPONSE_CACHE_LOCK:
                                api.USAGE_RESPONSE_CACHE.clear()
                        else:
                            api.USAGE_RESPONSE_CACHE.clear()
                        load.side_effect = lambda *_a, **_kw: self.payload("new-after-direct-clear")
                        post_clear = pool.submit(self.request)
                        self.assertEqual(
                            post_clear.result(timeout=5)["daily"], [{"marker": ["new-after-direct-clear"]}]
                        )
                    finally:
                        release.set()
                    self.assertEqual(
                        leader.result(timeout=5)["daily"], [{"marker": ["old-before-direct-clear"]}]
                    )
                    self.assertEqual(
                        follower.result(timeout=5)["daily"], [{"marker": ["new-after-direct-clear"]}]
                    )
                    self.assertEqual(self.request()["daily"], [{"marker": ["new-after-direct-clear"]}])
                    self.assertEqual(load.call_count, 3)
                self.assertFalse(api.USAGE_INFLIGHT)
