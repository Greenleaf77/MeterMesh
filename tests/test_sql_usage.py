import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import dashboard_api
import unibase


def round_floats(value):
    if isinstance(value, float):
        return round(value, 12)
    if isinstance(value, list):
        return [round_floats(item) for item in value]
    if isinstance(value, dict):
        return {key: round_floats(item) for key, item in value.items()}
    return value


class SqlUsageTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.path = Path(self.temp_dir.name) / "unibase.sqlite3"
        self.db = unibase.Unibase(self.path)
        with self.db.connect() as conn:
            conn.execute("update app_settings set merge_models_across_providers = 0")
        for provider in unibase.PROVIDERS:
            self.db.register_source(unibase.DiscoveredSource(
                f"{provider}-live", provider, "live", Path("/unused"), "live", f"Live {provider}",
                True, 1000, None, None, "ready",
            ))
        self.pricing = {
            "source": "test",
            "url": "",
            "loaded_at": "now",
            "models": {},
            "fallback": dashboard_api.FALLBACK_PRICING,
            "error": None,
        }

    def add_event(
        self,
        provider,
        event_key,
        stream_key,
        timestamp,
        model,
        *,
        native_provider_id=None,
        input_tokens=0,
        cache_read=0,
        cache_write=0,
        cache_write_1h=0,
        output_tokens=0,
        reasoning_tokens=0,
        cost_usd=None,
        cost_kind="unavailable",
        semantics="exact",
        classification="usage_update",
    ):
        occurred_at = int(dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp())
        self.db.add_event(f"{provider}-live", None, {
            "provider": provider,
            "event_key": event_key,
            "stream_key": stream_key,
            "timestamp_utc": timestamp,
            "occurred_at": occurred_at,
            "model": model,
            "native_provider_id": native_provider_id,
            "semantics": semantics,
            "classification": classification,
            "input_tokens": input_tokens,
            "cache_read_tokens": cache_read,
            "cache_write_tokens": cache_write,
            "cache_write_1h_tokens": cache_write_1h,
            "output_tokens": output_tokens,
            "reasoning_tokens": reasoning_tokens,
            "cost_usd": cost_usd,
            "cost_kind": cost_kind,
        }, 1)

    def test_dated_catalog_prices_use_only_observations_available_at_request_time(self):
        from catalog_history import observe_catalog
        from usage_history import freeze_estimates
        for day in (10, 12, 14):
            self.add_event("codex", str(day), "s", f"2026-07-{day}T08:00:00Z", "example", input_tokens=100)
        self.add_event("codex", "unquoted", "s", "2026-07-14T09:00:00Z", "example", cache_read=5)
        self.db.rebuild_active_events()
        with self.db.source_transaction(), self.db.connect() as conn:
            for day, rate in ((11, .01), (13, .02)):
                observe_catalog(conn, {"source": "LiteLLM live", "observed_at": f"2026-07-{day}T09:00:00Z",
                                       "models": {"example": {"input_cost_per_token": rate}}})
            freeze_estimates(conn, lambda model: (.99,) * 5, lambda model: "current", use_price_history=True)
            amounts = dict(conn.execute("select event_key,cost_usd from active_events"))
            self.assertEqual(amounts, {"10": None, "12": 1.0, "14": 2.0, "unquoted": None})

    def test_frozen_estimates_survive_catalog_changes_and_rebuild(self):
        from usage_history import freeze_estimates
        self.add_event("codex", "a", "s", "2026-07-14T12:15:00Z", "example", input_tokens=100)
        self.add_event("codex", "b", "s", "2026-07-14T12:16:00Z", "example", input_tokens=10,
                       cost_usd=7, cost_kind="recorded")
        self.db.rebuild_active_events()
        def freeze(rate):
            with self.db.source_transaction(), self.db.connect() as conn:
                freeze_estimates(conn, lambda model: (rate,) * 5, lambda model: "synthetic")
        freeze(.05)
        self.db.rebuild_active_events()
        freeze(.7)
        with self.db.connect(readonly=True) as conn:
            self.assertEqual(list(map(tuple, conn.execute(
                "select event_key,cost_usd,cost_kind from active_events order by 1"))),
                [("a", 5.0, "estimated"), ("b", 7.0, "recorded")])
            self.assertEqual(conn.execute("select input from estimate_tariffs").fetchone()[0], .05)
            self.assertEqual(conn.execute("select count(*) from frozen_estimates").fetchone()[0], 1)

    def python_reference(self):
        timezone = dashboard_api.resolve_timezone("America/New_York")
        filters = dashboard_api.resolve_range("custom", "2026-07-14", "2026-07-16", True)
        chart_filters = dashboard_api.resolve_chart_range("custom", "2026-07-14", "2026-07-16", True)
        events = []
        missing_models = set()
        for row in self.db.active_event_rows("all"):
            event, missing = dashboard_api.event_from_active_row(row, timezone, True, self.pricing)
            if row["provider"] == "codex" and row["model"] == dashboard_api.AUTO_REVIEW_MODEL:
                continue
            if missing:
                missing_models.add(missing)
            events.append(event)
        selected = dashboard_api.filter_telemetry_events(events, filters)
        chart_events = dashboard_api.filter_telemetry_events(events, chart_filters)
        daily, models = dashboard_api._aggregate_rows(selected)
        days = {row["day"] for row in daily}
        peak = max(daily, key=lambda row: row["total_tokens"], default=None)
        totals = {key: sum(row[key] for row in daily) for key in dashboard_api.AGGREGATE_KEYS}
        totals["sessions"] = len({event["thread_id"] for event in selected})
        totals["active_days"] = len(days)
        provider_breakdown = {}
        for provider in unibase.PROVIDERS:
            provider_events = [event for event in selected if event["provider"] == provider]
            provider_breakdown[provider] = {
                "events": len(provider_events),
                "sessions": len({event["thread_id"] for event in provider_events}),
                "total_tokens": sum(event["total_tokens"] for event in provider_events),
                "total_with_cached_tokens": sum(event["total_with_cached_tokens"] for event in provider_events),
                "cost": {
                    "recorded": sum(event["cost_usd"] for event in provider_events if event["cost_kind"] == "recorded"),
                    "estimated": sum(event["cost_usd"] for event in provider_events if event["cost_kind"] == "estimated"),
                    "unavailable": sum(event["cost_kind"] == "unavailable" for event in provider_events),
                },
            }
        return {
            "totals": totals,
            "cost": {
                "recorded": sum(event["cost_usd"] for event in selected if event["cost_kind"] == "recorded"),
                "estimated": sum(event["cost_usd"] for event in selected if event["cost_kind"] == "estimated"),
                "unavailable": sum(event["cost_kind"] == "unavailable" for event in selected),
            },
            "provider_breakdown": provider_breakdown,
            "daily": daily,
            "models": models,
            "chart": dashboard_api.chart_days_from_events(chart_events, chart_filters),
            "pricing_missing": sorted(missing_models),
            "favorite_model": models[0]["model"].split(" · ", 1)[-1] if models else "-",
            "current_streak": dashboard_api.current_streak(days, today=dt.datetime.now(timezone).date()),
            "longest_streak": dashboard_api.longest_streak(days),
            "peak_day": peak["day"] if peak else "-",
            "peak_day_tokens": peak["total_tokens"] if peak else 0,
        }

    def test_sql_usage_matches_python_aggregation(self):
        self.add_event(
            "codex", "c1", "shared", "2026-07-15T03:30:00Z", "gpt-5.5",
            native_provider_id="openai", input_tokens=10, cache_read=3, output_tokens=2,
        )
        self.add_event(
            "codex", "c2", "shared", "2026-07-15T15:30:00Z", "gpt-5.5",
            native_provider_id="azure", input_tokens=20, cache_write=4, output_tokens=5,
        )
        self.add_event(
            "claude", "a1", "shared", "2026-07-16T02:00:00Z", "claude-sonnet-4-6",
            input_tokens=30, cache_read=6, cache_write=7, output_tokens=8,
            semantics="claude_metadata", classification="counter_reset",
        )
        self.add_event(
            "opencode", "o1", "open", "2026-07-16T18:00:00Z", "gpt-5.5",
            input_tokens=40, output_tokens=9, cost_usd=0.25, cost_kind="recorded",
            semantics="opencode_recorded",
        )
        self.add_event(
            "opencode", "o2", "unknown", "2026-07-16T19:00:00Z", "unknown-model",
            input_tokens=50, output_tokens=10,
        )
        self.add_event(
            "antigravity", "g1", "shared", "2026-07-16T19:15:00Z", "gemini-4-neon-high",
            native_provider_id="google", input_tokens=15, cache_read=10, output_tokens=2,
            semantics="antigravity_transcript",
        )
        self.pricing["models"]["zai/glm-5.4"] = {"input_cost_per_token": 1e-6}
        self.add_event(
            "zcode", "z1", "shared", "2026-07-16T19:30:00Z", "GLM-5.4",
            native_provider_id="zai-api", input_tokens=11, semantics="zcode_recorded",
        )
        self.add_event(
            "cliproxy", "p1", "p1", "2026-07-16T19:40:00Z", "vendor/model:free",
            native_provider_id="openrouter", input_tokens=13, output_tokens=4, semantics="cliproxy_keeper",
        )
        self.add_event(
            "cliproxy", "p2", "p2", "2026-07-16T19:50:00Z", "gpt-5.5",
            native_provider_id="codex", input_tokens=19, cache_read=5, semantics="cliproxy_keeper",
        )
        self.add_event(
            "codex", "auto", "auto", "2026-07-16T20:00:00Z", dashboard_api.AUTO_REVIEW_MODEL,
            input_tokens=999, output_tokens=999,
        )
        self.db.rebuild_active_events()

        expected = self.python_reference()
        with patch.object(dashboard_api, "load_pricing", return_value=self.pricing), patch.object(
            unibase.Unibase, "active_event_rows", side_effect=AssertionError("materialized active events")
        ):
            actual = dashboard_api.load_unibase_usage(
                self.path,
                "custom",
                "2026-07-14",
                "2026-07-16",
                True,
                "custom",
                "2026-07-14",
                "2026-07-16",
                include_diagnostics=True,
                provider="all",
                timezone_name="America/New_York",
            )

        actual_subset = {
            "totals": actual["totals"],
            "cost": actual["cost"],
            "provider_breakdown": actual["provider_breakdown"],
            "daily": actual["daily"],
            "models": actual["models"],
            "chart": actual["chart"],
            "pricing_missing": actual["pricing"]["missing_models"],
            "favorite_model": actual["favorite_model"],
            "current_streak": actual["current_streak"],
            "longest_streak": actual["longest_streak"],
            "peak_day": actual["peak_day"],
            "peak_day_tokens": actual["peak_day_tokens"],
        }
        self.assertEqual(round_floats(actual_subset), round_floats(expected))
        self.assertEqual(actual["diagnostics"]["summary"]["deduplicated_usage_updates"], 9)
        self.assertEqual(actual["provider_breakdown"]["cliproxy"]["sessions"], 1)
        self.assertEqual(actual["diagnostics"]["summary"]["counter_resets"], 1)
        self.assertEqual(
            actual["diagnostics"]["summary"]["deduplicated_tokens"],
            actual["totals"]["total_with_cached_tokens"],
        )

    def test_total_including_cache_ranks_first_and_sets_favorite(self):
        self.add_event(
            "codex", "uncached", "s1", "2026-07-15T10:00:00Z", "gpt-5.4",
            input_tokens=70, output_tokens=10,
        )
        self.add_event(
            "codex", "cached", "s2", "2026-07-15T11:00:00Z", "gpt-5.5",
            input_tokens=10, cache_read=100, output_tokens=10,
        )
        self.db.rebuild_active_events()

        with patch.object(dashboard_api, "load_pricing", return_value=self.pricing):
            data = dashboard_api.load_unibase_usage(self.path, "all", provider="codex")

        self.assertEqual(
            [(row["model"], row["total_with_cached_tokens"], row["total_tokens"]) for row in data["models"]],
            [("gpt-5.5", 120, 20), ("gpt-5.4", 80, 80)],
        )
        self.assertEqual(data["favorite_model"], "gpt-5.5")

    def test_sql_and_per_event_pricing_apply_ttl_before_grouping(self):
        for key, total, hour, cost in [
            ("all-hour", 3, 5, None), ("mixed", 8, 3, None), ("negative-hour", 5, -4, None),
            ("recorded", 50, 50, 0.5),
        ]:
            self.add_event(
                "claude", key, "stream", "2026-07-15T12:00:00Z", "claude-sonnet-5",
                cache_write=total, cache_write_1h=hour,
                cost_usd=cost, cost_kind="recorded" if cost is not None else "unavailable",
            )
        self.db.rebuild_active_events()
        data = dashboard_api.load_unibase_usage(self.path, provider="claude", pricing=self.pricing)
        rows = self.db.active_event_rows("claude")
        costs = {
            row["event_key"]: dashboard_api.event_from_active_row(row, dt.timezone.utc, False, self.pricing)[0]["cost_usd"]
            for row in rows
        }
        self.assertAlmostEqual(costs["all-hour"], 12e-6)
        self.assertAlmostEqual(costs["mixed"], 24.5e-6)
        self.assertAlmostEqual(costs["negative-hour"], 12.5e-6)
        self.assertEqual(costs["recorded"], 0.5)
        self.assertAlmostEqual(data["cost"]["estimated"], 49e-6)
        self.assertAlmostEqual(data["totals"]["cost_usd"], sum(costs.values()))
        self.assertEqual(data["totals"]["cache_creation_input_tokens"], 66)

    def test_current_streak_follows_the_requested_timezone_at_midnight(self):
        self.add_event("claude", "today", "s", "2026-07-15T06:15:00Z", "claude-sonnet-5", input_tokens=1)
        self.add_event("claude", "yesterday", "s", "2026-07-14T06:15:00Z", "claude-sonnet-5", input_tokens=1)
        self.db.rebuild_active_events()
        instant = dt.datetime(2026, 7, 16, 1, 0, tzinfo=dt.timezone.utc)

        class FrozenDateTime(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return instant.astimezone(tz)

        with patch.object(dashboard_api.dt, "datetime", FrozenDateTime):
            def streak(timezone_name):
                return dashboard_api.load_unibase_usage(
                    self.path, provider="claude", timezone_name=timezone_name, pricing=self.pricing,
                )["current_streak"]

            self.assertEqual(streak("America/New_York"), 2)
            self.assertEqual(streak("UTC"), 0)

    def test_dst_range_uses_exact_local_day_boundaries(self):
        self.add_event(
            "codex", "before", "s1", "2026-03-08T04:30:00Z", "gpt-5.5",
            input_tokens=100,
        )
        self.add_event(
            "codex", "inside", "s2", "2026-03-08T05:30:00Z", "gpt-5.5",
            input_tokens=20,
        )
        self.add_event(
            "codex", "after-jump", "s3", "2026-03-08T07:30:00Z", "gpt-5.5",
            input_tokens=30,
        )
        self.db.rebuild_active_events()

        with patch.object(dashboard_api, "load_pricing", return_value=self.pricing):
            data = dashboard_api.load_unibase_usage(
                self.path,
                "custom",
                "2026-03-08",
                "2026-03-08",
                False,
                "custom",
                "2026-03-08",
                "2026-03-08",
                provider="codex",
                timezone_name="America/New_York",
            )

        self.assertEqual(data["totals"]["input_tokens"], 50)
        self.assertEqual([row["day"] for row in data["daily"]], ["2026-03-08"])

    def test_all_provider_range_uses_time_index(self):
        with self.db.connect(readonly=True) as conn:
            plan = " ".join(
                str(row["detail"])
                for row in conn.execute(
                    "explain query plan select * from active_events where occurred_at >= ? and occurred_at < ?",
                    (1, 2),
                )
            )
        self.assertIn("active_events_time", plan)


if __name__ == "__main__":
    unittest.main()
