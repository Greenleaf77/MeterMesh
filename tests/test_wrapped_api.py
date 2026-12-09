import datetime as dt
import io
import json
import tempfile
import unittest
from http.client import HTTPConnection, HTTPMessage
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from unittest.mock import patch
from zoneinfo import ZoneInfo

import dashboard_api
from unibase import PROVIDERS, DiscoveredSource, Unibase


class WrappedTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "unibase.sqlite3"
        self.db = Unibase(self.path)
        self.pricing = {
            "models": {}, "fallback": {}, "loaded_at": "fixture", "source": "fixture", "error": None,
        }
        self.event_count = 0
        self.failed_event_keys = []
        for provider in PROVIDERS:
            self.db.register_source(DiscoveredSource(
                provider, provider, "live", Path("/unused"), "live", provider,
                True, 1000, None, None, "ready",
            ))

    def event(
        self, timestamp, model="a", provider="codex", stream="shared", *,
        input_tokens=0, read=0, write=0, write_1h=0, output=0, reasoning=0, cost=None, failed=False,
    ):
        self.event_count += 1
        if failed:
            self.failed_event_keys.append(str(self.event_count))
        self.db.add_event(provider, None, {
            "provider": provider, "event_key": str(self.event_count), "stream_key": stream,
            "timestamp_utc": timestamp, "occurred_at": int(dt.datetime.fromisoformat(timestamp).timestamp()),
            "model": model, "semantics": "exact", "classification": "usage_update",
            "input_tokens": input_tokens, "cache_read_tokens": read, "cache_write_tokens": write,
            "cache_write_1h_tokens": write_1h, "output_tokens": output, "reasoning_tokens": reasoning,
            "cost_usd": cost, "cost_kind": "recorded" if cost is not None else "unavailable",
        }, 1)

    def wrapped(self, *, year=2026, provider="all", timezone_name="UTC"):
        from wrapped_usage import load_wrapped_usage

        self.db.rebuild_active_events()
        # The current source writer leaves the legacy flag at its default.
        if self.failed_event_keys:
            with self.db.connect() as conn:
                conn.executemany("update active_events set failed = 1 where event_key = ?",
                                 ((key,) for key in self.failed_event_keys))
        return load_wrapped_usage(
            self.path, year=year, provider=provider, timezone_name=timezone_name, pricing=self.pricing,
        )

    def test_local_year_and_clock_include_dst_and_fractional_offsets(self):
        self.event("2025-12-31T18:14:00+00:00")
        self.event("2025-12-31T18:15:00+00:00", output=9)
        self.event("2026-12-31T18:14:00+00:00", output=12)
        self.event("2026-12-31T18:15:00+00:00")
        kathmandu = self.wrapped(timezone_name="Asia/Kathmandu")
        self.assertEqual(kathmandu["meta"]["first_day"], "2026-01-01")
        self.assertEqual(kathmandu["meta"]["last_day"], "2026-12-31")
        self.assertEqual(kathmandu["meta"]["utc_offset_hours"], 5.75)
        self.assertEqual(kathmandu["clock"]["hours"][0], {"hour": 0, "requests": 1, "tokens": 9})
        self.assertEqual(kathmandu["clock"]["hours"][23]["tokens"], 12)
        self.assertEqual(kathmandu["clock"]["night_share_pct"], 50)
        self.assertEqual(kathmandu["clock"]["weekdays"][3]["requests"], 2)

        self.event("2026-03-08T06:30:00+00:00", provider="claude")
        self.event("2026-03-08T07:30:00+00:00", provider="claude")
        new_york = self.wrapped(provider="claude", timezone_name="America/New_York")
        self.assertEqual([hour["requests"] for hour in new_york["clock"]["hours"][:4]], [0, 1, 0, 1])
        self.assertEqual(new_york["clock"]["weekdays"][6]["active_days"], 1)

    def test_calendar_grid_workdays_streaks_and_break(self):
        for day in ("02", "03", "04", "09"):
            self.event(f"2026-01-{day}T12:00:00+00:00", output=int(day))
        payload = self.wrapped()
        calendar = payload["calendars"]
        self.assertEqual(len(calendar["months"]), 12)
        self.assertEqual(calendar["months"][0]["first_weekday"], 3)
        self.assertEqual(calendar["months"][1]["days_in_month"], 28)
        self.assertEqual(self.wrapped(year=2028)["calendars"]["months"][1]["days_in_month"], 29)
        self.assertEqual(calendar["months"][0]["days"][0]["level"], 0)
        self.assertEqual([calendar["months"][0]["days"][i]["level"] for i in (1, 2, 3, 8)], [1, 2, 3, 4])
        self.assertEqual(calendar["active_days"], 4)
        self.assertEqual(calendar["longest_streak"], {"days": 3, "start_day": "2026-01-02", "end_day": "2026-01-04"})
        self.assertEqual(calendar["longest_break_days"], 4)
        self.assertEqual((calendar["workday_requests"], calendar["weekend_requests"]), (2, 2))

    def test_current_streak_ends_today_or_yesterday_and_expires_after_a_gap(self):
        self.event("2026-01-08T12:00:00+00:00")
        self.event("2026-01-09T12:00:00+00:00")

        class FrozenDateTime(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.instant.astimezone(tz)

        active = {"days": 2, "start_day": "2026-01-08", "end_day": "2026-01-09"}
        empty = {"days": 0, "start_day": None, "end_day": None}
        with patch("wrapped_usage.dt.datetime", FrozenDateTime):
            for month, day, expected in ((1, 9, active), (1, 10, active), (1, 11, empty), (12, 5, empty)):
                with self.subTest(month=month, day=day):
                    FrozenDateTime.instant = dt.datetime(2026, month, day, 13, tzinfo=dt.timezone.utc)
                    calendar = self.wrapped()["calendars"]
                    self.assertEqual(calendar["current_streak"], expected)
                    self.assertEqual(calendar["longest_streak"], active)

    def test_future_activity_does_not_erase_current_streak(self):
        for day in (4, 5, 6):
            self.event(f"2026-12-{day:02d}T12:00:00+00:00")

        class FrozenDateTime(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 5, 13, tzinfo=dt.timezone.utc).astimezone(tz)

        with patch("wrapped_usage.dt.datetime", FrozenDateTime):
            calendar = self.wrapped()["calendars"]

        self.assertEqual(calendar["current_streak"], {"days": 2, "start_day": "2026-12-04", "end_day": "2026-12-05"})
        self.assertEqual(calendar["longest_streak"], {"days": 3, "start_day": "2026-12-04", "end_day": "2026-12-06"})

    def test_current_streak_uses_year_end_for_a_completed_year(self):
        self.event("2026-12-30T12:00:00+00:00")
        self.event("2026-12-31T12:00:00+00:00")

        class FrozenDateTime(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2027, 6, 1, tzinfo=dt.timezone.utc).astimezone(tz)

        with patch("wrapped_usage.dt.datetime", FrozenDateTime):
            self.assertEqual(
                self.wrapped()["calendars"]["current_streak"],
                {"days": 2, "start_day": "2026-12-30", "end_day": "2026-12-31"},
            )

    def test_cached_current_streak_expires_at_reporting_timezone_midnight(self):
        from wrapped_usage import load_wrapped_usage

        self.event("2026-07-15T08:00:00+00:00")
        self.db.rebuild_active_events()
        pricing = {**self.pricing, "catalog_version": 1}

        class FrozenDateTime(dt.datetime):
            instant = dt.datetime(2026, 7, 16, 14, 59, tzinfo=dt.timezone.utc)

            @classmethod
            def now(cls, tz=None):
                return cls.instant.astimezone(tz)

        def load():
            return load_wrapped_usage(self.path, timezone_name="Asia/Tokyo", pricing=pricing)

        with patch("wrapped_usage.dt.datetime", FrozenDateTime):
            before = load()
            self.assertEqual(before["calendars"]["current_streak"]["days"], 1)
            self.assertIs(load(), before)
            FrozenDateTime.instant += dt.timedelta(minutes=1)
            after = load()
            self.assertEqual(after["calendars"]["current_streak"], {"days": 0, "start_day": None, "end_day": None})
            self.assertIs(load(), after)

    def test_twin_uses_one_instant_with_dst_and_matches_own_zone_at_two(self):
        self.event("2026-07-06T00:00:00+00:00", provider="claude")
        twin = self.wrapped(provider="claude", timezone_name="Europe/London")["twin"]
        self.assertEqual(twin["home"]["city"], "London")
        self.assertFalse(twin["twin"]["is_same_zone"])
        self.assertEqual(twin["twin"]["local_peak_time"], "01:00")
        self.assertEqual(twin["twin"]["twin_time_at_peak"], "14:00")
        self.assertEqual(twin["twin"]["twin_date_at_peak"], "2026-07-05")

        self.event("2026-07-06T13:00:00+00:00", provider="opencode")
        sync = self.wrapped(provider="opencode", timezone_name="Europe/London")["twin"]
        self.assertTrue(sync["twin"]["is_same_zone"])
        self.assertEqual(sync["twin"]["city"], "London")
        self.assertEqual(sync["twin"]["offset_diff_hours"], 0)

    def test_twin_ranks_local_clocks_across_the_date_line(self):
        # At Kathmandu's 07:00, Pago Pago is 15 minutes from 14:00 and Auckland is 45.
        self.event("2026-07-01T01:15:00+00:00")
        payload = self.wrapped(timezone_name="Asia/Kathmandu")
        match = payload["twin"]["twin"]
        self.assertEqual(payload["clock"]["peak_hour"], 7)
        self.assertEqual(match["city"], "Pago Pago")
        self.assertEqual(match["twin_time_at_peak"], "14:15")
        self.assertEqual(match["twin_date_at_peak"], "2026-06-30")

    def test_twin_uses_the_exact_regional_home_city_at_15_00(self):
        self.event("2026-07-06T11:00:00+00:00")
        twin = self.wrapped(timezone_name="Asia/Tbilisi")["twin"]

        self.assertEqual(twin["home"]["city"], "Tbilisi")
        self.assertEqual(twin["home"]["timezone"], "Asia/Tbilisi")
        self.assertIs(twin["home"]["approximate"], False)
        self.assertEqual(twin["home"]["time_at_peak"], "15:00")
        self.assertEqual(twin["home"]["utc_offset_hours"], 4)
        self.assertEqual(twin["twin"]["utc_offset_hours"], 3)
        self.assertEqual(twin["twin"]["twin_time_at_peak"], "14:00")

    def test_twin_matches_the_regional_home_city_at_14_00(self):
        self.event("2026-07-06T10:00:00+00:00")
        twin = self.wrapped(timezone_name="Asia/Tbilisi")["twin"]

        self.assertEqual(twin["home"]["city"], "Tbilisi")
        self.assertIs(twin["home"]["approximate"], False)
        self.assertEqual(twin["twin"]["city"], "Tbilisi")
        self.assertIs(twin["twin"]["is_same_zone"], True)

    def test_twin_keeps_dubai_for_moscow_at_13_00(self):
        self.event("2026-07-06T10:00:00+00:00")
        match = self.wrapped(timezone_name="Europe/Moscow")["twin"]["twin"]

        self.assertEqual(match["local_peak_time"], "13:00")
        self.assertEqual(match["city"], "Dubai")
        self.assertEqual(match["twin_time_at_peak"], "14:00")

    def test_twin_uses_exact_city_clock_for_an_alias_and_an_unlisted_fractional_zone(self):
        for zone, city, same_zone in (("Asia/Calcutta", "Kolkata", True), ("Australia/Eucla", "Tokyo", False)):
            with self.subTest(zone=zone):
                reference = dt.datetime(2026, 7, 6, 14, tzinfo=ZoneInfo(zone))
                self.event(reference.astimezone(dt.timezone.utc).isoformat())
                payload = self.wrapped(timezone_name=zone)
                match = payload["twin"]["twin"]
                self.assertEqual(match["city"], city)
                home_offset = reference.utcoffset().total_seconds() / 3600
                self.assertEqual(payload["meta"]["utc_offset_hours"], home_offset)
                actual = reference.astimezone(ZoneInfo(match["timezone"]))
                offset = actual.utcoffset().total_seconds() / 3600
                self.assertEqual(match["utc_offset_hours"], offset)
                self.assertEqual(match["offset_diff_hours"], offset - home_offset)
                self.assertEqual(match["local_peak_time"], "14:00")
                self.assertEqual(match["local_peak_date"], "2026-07-06")
                self.assertEqual(match["twin_time_at_peak"], actual.strftime("%H:%M"))
                self.assertEqual(match["twin_date_at_peak"], actual.date().isoformat())
                self.assertIs(match["is_same_zone"], same_zone)
                home = payload["twin"]["home"]
                self.assertIs(home["approximate"], True)
                home_city_clock = reference.astimezone(ZoneInfo(home["timezone"]))
                self.assertEqual(home["utc_offset_hours"], home_city_clock.utcoffset().total_seconds() / 3600)
                self.assertEqual(home["time_at_peak"], home_city_clock.strftime("%H:%M"))

    def test_city_catalogs_have_unique_iana_zones_and_valid_coordinates(self):
        from wrapped_usage import CITIES, EXTRA_HOME_CITIES

        cities = list(CITIES)
        cities.extend((zone, *city) for zone, city in EXTRA_HOME_CITIES.items())
        seen = set()
        for zone, _, _, lat, lon in cities:
            with self.subTest(zone=zone):
                self.assertNotIn(zone, seen)
                seen.add(zone)
                self.assertEqual(ZoneInfo(zone).key, zone)
                self.assertTrue(-90 <= lat <= 90, f"Invalid latitude: {lat}")
                self.assertTrue(-180 <= lon <= 180, f"Invalid longitude: {lon}")

    def test_provider_sessions_monthly_totals_and_model_merge(self):
        self.event("2026-01-01T12:00:00+00:00", output=5)
        self.event("2026-01-02T12:00:00+00:00", provider="claude", read=15)
        self.event("2026-02-01T12:00:00+00:00", provider="opencode", model="b", output=9)
        payload = self.wrapped()
        self.assertEqual(payload["opener"]["total_sessions"], 3)
        self.assertEqual([p["provider"] for p in payload["providers"]["items"]], ["claude", "opencode", "codex"])
        months = payload["providers"]["monthly"]
        self.assertEqual(len(months), 12)
        self.assertEqual(months[0]["totals_by_provider"]["claude"], 15)
        self.assertEqual([month["dominant_provider"] for month in months[:3]], ["claude", "opencode", None])
        self.assertEqual(self.wrapped(provider="codex")["opener"]["total_requests"], 1)
        self.assertEqual(payload["models"]["distinct_count"], 2)
        self.assertEqual(payload["models"]["top"][0]["sessions"], 2)
        with self.db.connect() as conn:
            conn.execute("update app_settings set merge_models_across_providers = 0, revision = revision + 1")
        self.assertEqual(self.wrapped()["models"]["distinct_count"], 3)

    def test_wrapped_includes_zcode_in_all_and_provider_scopes(self):
        self.event("2026-02-01T12:00:00+00:00", model="GLM-5.4", provider="zcode", input_tokens=12, read=5, output=3)
        self.event("2026-02-02T12:00:00+00:00", provider="codex", output=2)
        scoped = self.wrapped(provider="zcode")
        self.assertEqual(scoped["meta"]["provider_label"], "ZCode")
        self.assertEqual(scoped["opener"]["total_requests"], 1)
        providers = self.wrapped()["providers"]
        self.assertEqual([(item["provider"], item["label"]) for item in providers["items"]],
                         [("zcode", "ZCode"), ("codex", "Codex")])
        self.assertEqual(providers["monthly"][1]["totals_by_provider"]["zcode"], 20)

    def test_cliproxy_sessions_are_inferred_across_models_and_match_usage(self):
        for time, model in (("00:00", "vendor/model:free"), ("10:00", "openrouter/free"), ("20:01", "other")):
            self.event(f"2026-02-01T12:{time}+00:00", model=model, provider="cliproxy", stream=time, output=5)
        wrapped = self.wrapped(provider="cliproxy")
        usage = dashboard_api.load_unibase_usage(
            self.path, provider="cliproxy", chart_range="all", pricing={**self.pricing, "url": ""},
        )
        self.assertEqual(wrapped["meta"]["provider_label"], "CLIProxy")
        self.assertEqual(wrapped["opener"]["total_requests"], 3)
        self.assertEqual(wrapped["opener"]["total_sessions"], 2)
        self.assertEqual(wrapped["opener"]["total_sessions"], usage["totals"]["sessions"])
        self.assertEqual(self.wrapped()["providers"]["items"][0]["provider"], "cliproxy")

    def test_top_five_cost_rank_and_recorded_cost(self):
        for rank, model in enumerate(("a", "b", "c", "d", "e", "f")):
            self.event("2026-01-07T12:00:00+00:00", model=model, read=1000 - rank,
                       output=5, cost=20 if model == "f" else None)
        payload = self.wrapped()
        self.assertEqual(payload["models"]["distinct_count"], 6)
        self.assertEqual([model["model"] for model in payload["models"]["top"]], list("abcde"))
        self.assertEqual(payload["models"]["favorite_model"], "a")
        self.assertEqual(payload["models"]["most_expensive_model"], {"model": "f", "cost_usd": 20})
        self.assertEqual(payload["value"]["avg_cost_per_session"], 20)

    def test_value_distinguishes_unpriced_requests_from_genuinely_free_requests(self):
        self.event("2026-01-02T00:00:00+00:00", model="missing-wrapped-test-model", input_tokens=10)
        unavailable = self.wrapped()
        for section in ("value", "summary"):
            self.assertIs(unavailable[section]["cost_available"], False)
            self.assertEqual(unavailable[section]["priced_requests"], 0)
            self.assertEqual(unavailable[section]["unpriced_requests"], 1)
            self.assertEqual(unavailable[section]["total_cost_usd"], 0.0)
        self.assertEqual(unavailable["value"]["avg_cost_per_active_day"], 0.0)
        self.assertEqual(unavailable["value"]["avg_cost_per_session"], 0.0)

        self.event("2026-01-03T00:00:00+00:00", model="openrouter/free", input_tokens=10)
        self.event("2026-01-04T00:00:00+00:00", model="recorded", provider="zcode", input_tokens=10, cost=0.0)
        mixed = self.wrapped()
        for section in ("value", "summary"):
            self.assertIs(mixed[section]["cost_available"], True)
            self.assertEqual(mixed[section]["priced_requests"], 2)
            self.assertEqual(mixed[section]["unpriced_requests"], 1)
            self.assertEqual(mixed[section]["total_cost_usd"], 0.0)

    def test_book_cache_write_premiums_reasoning_and_cost(self):
        self.pricing["models"]["a"] = {
            "input_cost_per_token": 0.01, "cache_read_input_token_cost": 0.002,
            "cache_creation_input_token_cost": 0.02, "output_cost_per_token": 0.001,
        }
        self.event("2026-01-07T12:00:00+00:00", input_tokens=100, read=300, write=100,
                   output=800_000, reasoning=400_000)
        payload = self.wrapped()
        self.assertEqual(payload["tokens"]["estimated_output_words"], 600_000)
        self.assertEqual(payload["tokens"]["novels_equivalent"], 7.5)
        self.assertEqual(payload["tokens"]["war_and_peace_equivalent"], 1.0)
        self.assertEqual(payload["tokens"]["total_with_cached_tokens"], 800_500)
        cache = payload["cache_and_thinking"]
        self.assertEqual(cache["cache_hit_ratio_pct"], 60)
        self.assertAlmostEqual(cache["cache_savings_usd"], 1.4)
        self.assertEqual(cache["reasoning_share_of_output_pct"], 50)
        self.assertEqual(cache["top_reasoning_model"], {"model": "a", "reasoning_tokens": 400_000})
        self.assertAlmostEqual(payload["value"]["total_cost_usd"], 803.6)

    def test_annual_cache_savings_net_write_premiums_across_models(self):
        self.pricing["models"] = {
            "a": {"input_cost_per_token": 0.04, "cache_read_input_token_cost": 0.01},
            "b": {"input_cost_per_token": 0.01, "cache_creation_input_token_cost": 0.03},
        }
        self.event("2026-01-07T12:00:00+00:00", model="a", read=100)
        self.event("2026-01-07T12:00:00+00:00", model="b", write=100)
        self.assertAlmostEqual(self.wrapped()["cache_and_thinking"]["cache_savings_usd"], 1.0)

    def test_cache_writes_are_not_hits(self):
        self.pricing["models"]["a"] = {"input_cost_per_token": 0.01, "cache_creation_input_token_cost": 0.03}
        self.event("2026-01-07T12:00:00+00:00", write=100)
        cache = self.wrapped()["cache_and_thinking"]
        self.assertEqual(cache["cache_hit_ratio_pct"], 0.0)
        self.assertEqual(cache["cache_savings_usd"], 0.0)

    def test_one_hour_cache_writes_match_usage_cost_and_clamp_per_row(self):
        self.pricing["models"]["claude-opus-5-5"] = {
            "input_cost_per_token": 4e-06,
            "cache_read_input_token_cost": 2e-07,
            "cache_creation_input_token_cost": 5e-06,
            "cache_creation_input_token_cost_above_1hr": 8e-06,
            "output_cost_per_token": 2e-05,
        }
        # Row 1: 1,000 5m + 2,000 1h writes, plus 10,000 cache reads
        self.event(
            "2026-01-07T12:00:00+00:00", model="claude-opus-5-5", provider="claude",
            input_tokens=100, read=10_000, write=3_000, write_1h=2_000, output=500,
        )
        # Row 2: pure 5m write (1,000); Row 3: invalid write_1h > write (clamped to 100, must not borrow Row 2's 5m)
        self.event(
            "2026-01-07T12:01:00+00:00", model="claude-opus-5-5", provider="claude",
            write=1_000, write_1h=0,
        )
        self.event(
            "2026-01-07T12:02:00+00:00", model="claude-opus-5-5", provider="claude",
            write=100, write_1h=999,
        )
        payload = self.wrapped(provider="claude")
        usage = dashboard_api.load_unibase_usage(
            self.path, range_name="all", chart_range="all", provider="claude",
            pricing={**self.pricing, "url": ""},
        )
        # Expected: fresh=100*4e-6 + read=10000*2e-7 + 5m=2000*5e-6 + 1h=2100*8e-6 + out=500*2e-5
        # = 0.0004 + 0.002 + 0.010 + 0.0168 + 0.010 = 0.0392
        expected_cost = 0.0392
        # Net savings: 10000*(4e-6 - 2e-7) + 2000*(4e-6 - 5e-6) + 2100*(4e-6 - 8e-6)
        # = 0.038 - 0.002 - 0.0084 = 0.0276
        expected_savings = 0.0276
        self.assertAlmostEqual(payload["value"]["total_cost_usd"], expected_cost, places=9)
        self.assertAlmostEqual(payload["value"]["total_cost_usd"], usage["totals"]["cost_usd"], places=9)
        self.assertAlmostEqual(payload["cache_and_thinking"]["cache_savings_usd"], expected_savings, places=9)

    def test_activity_clips_year_and_midnight_and_caps_marathon_idle_gaps(self):
        self.event("2025-12-31T23:56:00+00:00", input_tokens=999)
        self.event("2026-01-01T00:02:00+00:00", input_tokens=5)
        self.event("2026-01-03T23:58:00+00:00", input_tokens=10, read=80)
        self.event("2026-01-04T00:03:00+00:00", model="b", output=30)
        self.event("2026-12-31T23:58:00+00:00", provider="claude", output=70)
        payload = self.wrapped()
        self.assertEqual(payload["opener"]["active_minutes"], 29)
        january = payload["calendars"]["months"][0]["days"]
        self.assertEqual([day["active_minutes"] for day in january[:4]], [12, 0, 2, 13])
        records = payload["records"]
        self.assertEqual(records["longest_session"]["duration_minutes"], 27)
        self.assertEqual(records["longest_session"]["requests"], 3)
        self.assertEqual(records["peak_day"]["day"], "2026-01-03")
        self.assertEqual(records["heaviest_request"]["total_with_cached_tokens"], 90)
        self.assertEqual(records["heaviest_request"]["timestamp_local"], "2026-01-03T23:58:00+00:00")
        self.assertEqual(payload["tokens"]["total_with_cached_tokens"], 195)

    def test_filters_legacy_flags_and_disabled_models_but_keeps_non_workdays(self):
        self.event("2026-01-05T03:00:00+00:00", "codex-auto-review", output=100)
        self.event("2026-01-05T03:01:00+00:00", "disabled", output=100)
        self.event("2026-01-05T03:02:00+00:00", failed=True, output=100)
        self.event("2026-01-05T03:03:00+00:00", output=10)
        self.event("2026-01-06T03:03:00+00:00", output=20)
        with self.db.connect() as conn:
            conn.execute("insert into disabled_models (model, created_at) values ('disabled', '2026-01-05')")
            conn.execute(
                "update app_settings set ignore_codex_auto_review = 1, ignore_failed_requests = 1,"
                " non_working_weekdays = '[0]', revision = revision + 1"
            )
        payload = self.wrapped()
        self.assertEqual(payload["opener"]["total_requests"], 2)
        self.assertEqual(payload["tokens"]["total_tokens"], 30)
        self.assertEqual(payload["calendars"]["non_working_weekdays"], [0])
        self.assertEqual(payload["calendars"]["weekend_requests"], 1)

    def test_empty_year_keeps_calendar_and_has_no_records(self):
        payload = self.wrapped(year=2031, timezone_name="../UTC")
        self.assertFalse(payload["meta"]["has_data"])
        self.assertEqual(payload["meta"]["timezone"], "UTC")
        self.assertEqual(payload["opener"]["total_requests"], 0)
        self.assertEqual(len(payload["clock"]["hours"]), 24)
        self.assertEqual(payload["records"], dict.fromkeys(("peak_day", "longest_session", "heaviest_request")))
        self.assertIsNone(payload["twin"])

    def test_disabled_route_and_enabled_usage_metadata(self):
        handler = object.__new__(dashboard_api.DashboardHandler)
        handler.path = "/api/wrapped"
        handler.unibase_path = self.path
        replies = []
        handler.send_json = lambda status, payload: replies.append((status, payload))
        with patch.object(dashboard_api, "WRAPPED_ENABLED", False), patch.dict(dashboard_api.os.environ, {}, clear=True):
            handler.do_GET()
        self.assertEqual(replies.pop(), (404, {"error": "Wrapped is disabled."}))
        with patch.dict(dashboard_api.os.environ, {"METERMESH_WRAPPED_ENABLED": "0"}):
            self.assertFalse(dashboard_api.is_wrapped_enabled())
            handler.usage_payload = lambda filters: {}
            handler.send_body = lambda status, content_type, body: replies.append((status, json.loads(body)))
            handler.path = "/api/usage"
            handler.do_GET()
            self.assertEqual(replies.pop(), (200, {"wrapped_enabled": False}))
        handler.path = "/api/wrapped?year=2101"
        handler.do_GET()
        self.assertEqual(replies.pop()[0], 400)

    def test_pricing_refresh_requires_an_empty_json_object(self):
        handler = object.__new__(dashboard_api.DashboardHandler)
        handler.path = "/api/pricing/refresh"
        for content_type, body in (
            ("text/plain", b"{}"),
            ("application/json", b"{"),
            ("application/json", b"[]"),
            ("application/json", b'{"unexpected":true}'),
        ):
            with self.subTest(content_type=content_type, body=body):
                handler.headers = {"Content-Type": content_type, "Content-Length": str(len(body))}
                handler.rfile = io.BytesIO(body)
                replies = []
                handler.send_json = lambda status, payload: replies.append((status, payload))
                handler.send_error = lambda status: replies.append((status, None))
                with patch.object(dashboard_api, "urlopen") as network:
                    handler.do_POST()
                    network.assert_not_called()
                self.assertEqual(replies[0][0], 400)

    def test_pricing_refresh_rejects_deeply_nested_json_without_fetching(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), dashboard_api.DashboardHandler)
        self.addCleanup(server.server_close)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)

        body = b"[" * 10_000 + b"]" * 10_000
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        self.addCleanup(connection.close)
        with patch.object(dashboard_api, "urlopen") as network:
            connection.request("POST", "/api/pricing/refresh", body, {"Content-Type": "application/json"})
            with connection.getresponse() as response:
                self.assertEqual(response.status, 400)
                self.assertEqual(json.loads(response.read()), {"error": "Invalid pricing refresh payload."})
            network.assert_not_called()

    def test_pricing_refresh_updates_wrapped_and_usage_without_a_fetch_on_wrapped_get(self):
        self.event("2026-01-01T12:00:00+00:00", output=100)
        self.db.rebuild_active_events()
        handler = object.__new__(dashboard_api.DashboardHandler)
        handler.unibase_path = self.path
        replies = []
        handler.send_json = lambda status, payload: replies.append((status, payload))
        handler.send_body = lambda status, content_type, body: replies.append((status, json.loads(body)))
        handler.send_error = lambda status: replies.append((status, None))

        def request(path, *, post=False):
            handler.path = path
            if post:
                handler.headers = {"Content-Type": "application/json", "Content-Length": "2"}
                handler.rfile = io.BytesIO(b"{}")
                handler.do_POST()
            else:
                handler.do_GET()
            status, payload = replies.pop()
            self.assertEqual(status, 200)
            return payload

        def catalog(rate):
            stream = io.BytesIO(json.dumps({"a": {"output_cost_per_token": rate}}).encode())
            stream.headers = HTTPMessage()
            return stream

        class FrozenDateTime(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                value = cls(2026, 12, 5, 13, tzinfo=dt.timezone.utc)
                return value.astimezone(tz) if tz else value.replace(tzinfo=None)

        wrapped = "/api/wrapped?year=2026&provider=codex&timezone=UTC"
        usage = "/api/usage?provider=codex&range=all&chart_range=all&timezone=UTC"
        disk = self.path.with_name("pricing-cache.json")
        with (
            patch.object(dashboard_api.dt, "datetime", FrozenDateTime),
            patch.object(dashboard_api, "PRICING_CACHE", {}),
            patch.object(dashboard_api, "PRICING_DISK_CACHE_PATH", disk),
            patch.object(dashboard_api, "FALLBACK_PRICING", {"a": {"output_cost_per_token": 0.01}}),
            patch.object(dashboard_api, "WRAPPED_ENABLED", True),
            patch.dict(dashboard_api.os.environ, {
                "METERMESH_WRAPPED_ENABLED": "1", "METERMESH_FREEZE_ESTIMATES": "0",
            }),
            patch.object(dashboard_api, "urlopen", side_effect=[
                TimeoutError("upstream connection details"), catalog(0.03), catalog(0.04),
            ]) as network,
        ):
            failure = request("/api/pricing/refresh", post=True)
            self.assertEqual(failure, {
                "source": "bundled fallback", "loaded_at": "2026-12-05 13:00:00",
                "error": "TimeoutError", "catalog_version": failure["catalog_version"], "live": False,
            })
            fallback = request(wrapped)
            self.assertEqual(fallback["meta"]["pricing_source"], "bundled fallback")
            self.assertEqual(fallback["value"]["pricing_source"], "bundled fallback")
            self.assertEqual(fallback["value"]["total_cost_usd"], 1)
            self.assertIs(request(wrapped), fallback)
            self.assertEqual(request(usage)["totals"]["cost_usd"], 1)
            network.assert_called_once()

            live = request("/api/pricing/refresh", post=True)
            self.assertEqual(live, {
                "source": "LiteLLM live", "loaded_at": failure["loaded_at"],
                "error": None, "catalog_version": live["catalog_version"], "live": True,
            })
            self.assertNotEqual(live["catalog_version"], failure["catalog_version"])
            updated = request(wrapped)
            self.assertEqual(updated["meta"]["pricing_source"], "LiteLLM live")
            self.assertEqual(updated["value"]["pricing_source"], "LiteLLM live")
            self.assertEqual(updated["value"]["total_cost_usd"], 3)
            self.assertEqual(request(usage)["totals"]["cost_usd"], 3)
            self.assertEqual(network.call_count, 2)

            # Two live catalogs in the same second must also get distinct cache entries.
            second = request("/api/pricing/refresh", post=True)
            self.assertEqual(second["loaded_at"], live["loaded_at"])
            self.assertNotEqual(second["catalog_version"], live["catalog_version"])
            self.assertEqual(request(wrapped)["value"]["total_cost_usd"], 4)
            self.assertEqual(request(usage)["totals"]["cost_usd"], 4)
            self.assertEqual(network.call_count, 3)

    def test_offline_pricing_and_lru_do_not_wait_for_live_fetch(self):
        from wrapped_usage import load_wrapped_usage

        self.event("2026-01-01T00:00:00+00:00", output=100)
        self.db.rebuild_active_events()
        ready = Event()
        result = []
        fallback = {"a": {"output_cost_per_token": 0.01}}
        disk = self.path.with_name("pricing-cache.json")
        with (
            patch.object(dashboard_api, "PRICING_CACHE", {"expires_at": 0.0, "pricing": None}),
            patch.object(dashboard_api, "PRICING_DISK_CACHE_PATH", disk),
            patch.object(dashboard_api, "FALLBACK_PRICING", fallback),
            patch.dict(dashboard_api.os.environ, {"METERMESH_FREEZE_ESTIMATES": "0"}),
            patch.object(dashboard_api, "urlopen", side_effect=AssertionError("external pricing fetch")) as network,
        ):
            def read():
                try:
                    result.append(load_wrapped_usage(self.path))
                finally:
                    ready.set()

            with dashboard_api.PRICING_CACHE_LOCK:
                worker = Thread(target=read)
                worker.start()
                completed_without_lock = ready.wait(2)
            worker.join()
            self.assertTrue(completed_without_lock)
            self.assertEqual(result[0]["value"]["total_cost_usd"], 1)
            self.assertIsNone(dashboard_api.PRICING_CACHE["pricing"])
            self.assertFalse(disk.exists())
            dashboard_api.PRICING_CACHE["pricing"] = {
                "models": {"a": {"output_cost_per_token": 0.03}}, "fallback": fallback,
                "source": "LiteLLM live", "loaded_at": "same", "error": None, "catalog_version": 8,
            }
            self.assertEqual(load_wrapped_usage(self.path)["value"]["total_cost_usd"], 3)
            dashboard_api.PRICING_CACHE["pricing"] = {
                **dashboard_api.PRICING_CACHE["pricing"],
                "models": {"a": {"output_cost_per_token": 0.04}}, "catalog_version": 9,
            }
            self.assertEqual(load_wrapped_usage(self.path)["value"]["total_cost_usd"], 4)
            network.assert_not_called()

    def test_first_disk_pricing_read_is_a_stable_cache_version(self):
        disk = self.path.with_name("pricing-cache.json")
        disk.write_text(json.dumps({"models": {"a": {"output_cost_per_token": 0.01}}}))
        with patch.object(dashboard_api, "PRICING_CACHE", {"pricing": None}):
            first = dashboard_api.load_pricing(disk, offline=True)
            second = dashboard_api.load_pricing(disk, offline=True)
        self.assertEqual(first["source"], "LiteLLM cached")
        self.assertEqual(first["catalog_version"], second["catalog_version"])

    def test_readers_keep_one_snapshot_and_invalidate_after_settings_commit(self):
        import wrapped_usage

        self.event("2026-01-01T00:00:00+00:00", model="disable-me", output=100)
        self.event("2026-01-01T00:02:00+00:00", output=5)
        self.db.rebuild_active_events()
        usage_where = wrapped_usage._usage_where
        pricing = {**self.pricing, "catalog_version": 1}

        def commit_between_reads(*args, **kwargs):
            # Settings have been read, but the reader has not executed its event SELECT.
            with self.db.connect() as conn:
                conn.execute("insert into disabled_models values ('disable-me', '2026-01-01')")
                conn.execute("update app_settings set revision = revision + 1")
            return usage_where(*args, **kwargs)

        with patch.object(wrapped_usage, "_usage_where", side_effect=commit_between_reads):
            in_flight = wrapped_usage.load_wrapped_usage(self.path, pricing=pricing)
        fresh = wrapped_usage.load_wrapped_usage(self.path, pricing=pricing)
        self.assertEqual(in_flight["tokens"]["total_tokens"], 105)
        self.assertEqual(fresh["tokens"]["total_tokens"], 5)
        with patch.object(wrapped_usage, "_scan", side_effect=AssertionError("unexpected rescan")):
            self.assertEqual(wrapped_usage.load_wrapped_usage(self.path, pricing=pricing), fresh)
