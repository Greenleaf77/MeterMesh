import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import dashboard_api
import unibase


class AllProviderTests(unittest.TestCase):
    def setUp(self):
        dashboard_api.USAGE_RESPONSE_CACHE.clear()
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
        self.add_event("codex", 10, 2, 0, 4, None, "unavailable")
        self.add_event("claude", 20, 3, 5, 6, None, "unavailable")
        self.add_event("opencode", 30, 7, 11, 8, 0.5, "recorded")
        self.db.rebuild_active_events()
        self.pricing = {
            "source": "test", "url": "", "loaded_at": "now",
            "models": dashboard_api.FALLBACK_PRICING,
            "fallback": dashboard_api.FALLBACK_PRICING,
            "error": None,
        }

    def add_event(
        self,
        provider,
        input_tokens,
        cache_read,
        cache_write,
        output,
        cost,
        cost_kind,
        *,
        event_key="same-native-id",
        model="gpt-5.5",
        semantics="exact",
    ):
        self.db.add_event(f"{provider}-live", None, {
            "provider": provider,
            "event_key": event_key,
            "stream_key": "same-session-id",
            "timestamp_utc": "2026-07-16T12:00:00Z",
            "occurred_at": 1784203200,
            "model": model,
            "native_provider_id": "same-provider-id",
            "semantics": {"opencode": "opencode_recorded", "claude": "claude_metadata"}.get(provider, semantics),
            "classification": "usage_update",
            "input_tokens": input_tokens,
            "cache_read_tokens": cache_read,
            "cache_write_tokens": cache_write,
            "output_tokens": output,
            "reasoning_tokens": 0,
            "cost_usd": cost,
            "cost_kind": cost_kind,
        }, 1)

    def load(self, provider="all"):
        with patch.object(dashboard_api, "load_pricing", return_value=self.pricing):
            return dashboard_api.load_unibase_usage(self.path, "all", chart_range="all", provider=provider)

    def test_fallback_heatmap_keeps_week_alignment_without_inventing_dates(self):
        data = self.load()
        data.update(range="custom", range_start="2026-12-04", range_end="2026-12-07", daily=[])
        html = dashboard_api.render_dashboard(data)
        self.assertIn('<div aria-hidden="true"></div>' * 4, html)
        self.assertNotIn('title="2026-12-03:', html)
        self.assertIn('title="2026-12-04: 0 tokens', html)
        self.assertEqual(html.count('class="heat-cell level-0"'), 4)

    def test_all_equals_provider_sum_without_cross_provider_collisions(self):
        all_data = self.load("all")
        scopes = [self.load(provider) for provider in ("codex", "claude", "opencode")]

        self.assertEqual(all_data["totals"]["total_tokens"], sum(scope["totals"]["total_tokens"] for scope in scopes))
        self.assertEqual(all_data["totals"]["total_with_cached_tokens"], sum(scope["totals"]["total_with_cached_tokens"] for scope in scopes))
        self.assertEqual(all_data["totals"]["sessions"], 3)
        self.assertEqual(len(all_data["models"]), 3)
        self.assertEqual({row["model"] for row in all_data["models"]}, {"Codex · gpt-5.5", "Claude · gpt-5.5", "OpenCode · gpt-5.5"})
        self.assertEqual(all_data["activity"]["total_seconds"], 10 * 60)
        self.assertEqual(sum(scope["activity"]["total_seconds"] for scope in scopes), 30 * 60)
        self.assertEqual(all_data["cost"]["recorded"], 0.5)
        self.assertGreater(all_data["cost"]["estimated"], 0)

    def test_all_can_merge_matching_models_across_providers(self):
        with self.db.connect() as conn:
            conn.execute("update app_settings set merge_models_across_providers = 1")

        data = self.load("all")

        self.assertTrue(data["merge_models_across_providers"])
        self.assertEqual(len(data["models"]), 1)
        model = data["models"][0]
        self.assertEqual(model["model"], "gpt-5.5")
        self.assertEqual(model["model_key"], "gpt-5.5")
        self.assertEqual(model["provider"], "all")
        self.assertEqual(model["sessions"], 3)
        self.assertEqual(model["total_tokens"], data["totals"]["total_tokens"])
        self.assertEqual([row["model"] for row in data["chart"]["models"]], ["gpt-5.5"])
        self.assertEqual([row["model"] for row in data["chart"]["days"][0]["models"]], ["gpt-5.5"])

    def test_antigravity_usage_includes_provider_sessions_cost_and_diagnostics(self):
        self.add_event(
            "antigravity", 100, 20, 0, 10, None, "unavailable",
            model="gemini-4-neon", semantics="antigravity_transcript",
        )
        self.db.rebuild_active_events()

        with patch.object(dashboard_api, "load_pricing", return_value=self.pricing):
            all_data = dashboard_api.load_unibase_usage(self.path, chart_range="all", include_diagnostics=True)
            scoped = dashboard_api.load_unibase_usage(
                self.path, provider="antigravity", chart_range="all", include_diagnostics=True,
            )

        self.assertEqual(scoped["provider_label"], "Antigravity")
        self.assertEqual(scoped["totals"]["total_tokens"], 110)
        self.assertEqual(scoped["totals"]["sessions"], 1)
        self.assertEqual(all_data["totals"]["sessions"], 4)
        self.assertIn("Antigravity · gemini-4-neon", {row["model"] for row in all_data["models"]})
        summary = all_data["provider_breakdown"]["antigravity"]
        self.assertEqual(summary["events"], 1)
        self.assertEqual(summary["total_with_cached_tokens"], 130)
        self.assertAlmostEqual(summary["cost"]["estimated"], 0.000453)
        diagnostic = {"events": 1, "sources": 1, "stale_sources": 0, "error_sources": 0}
        self.assertEqual(all_data["diagnostics"]["provider_breakdown"]["antigravity"], diagnostic)
        self.assertEqual(scoped["diagnostics"]["provider_breakdown"], {"antigravity": diagnostic})

    def test_zcode_usage_uses_catalog_rate_in_provider_and_all_scopes(self):
        self.add_event("zcode", 100, 0, 0, 5, None, "unavailable", model="GLM-5.4", semantics="zcode_recorded")
        self.db.rebuild_active_events()
        self.pricing["models"] = {"zai/glm-5.4": {"input_cost_per_token": 1e-6, "output_cost_per_token": 2e-6}}
        scoped = self.load("zcode")
        self.assertEqual(scoped["provider_label"], "ZCode")
        self.assertEqual(scoped["totals"]["total_tokens"], 105)
        self.assertAlmostEqual(scoped["cost"]["estimated"], 0.00011)
        all_data = self.load()
        self.assertIn("ZCode · GLM-5.4", {row["model"] for row in all_data["models"]})
        self.assertEqual(all_data["provider_breakdown"]["zcode"]["events"], 1)

    def test_cliproxy_scope_and_all_count_inferred_sessions(self):
        for key, model in (("chat", "vendor/chat:free"), ("image", "gpt-image-2")):
            self.add_event("cliproxy", 10, 2, 0, 3, None, "unavailable",
                           event_key=key, model=model, semantics="cliproxy_keeper")
        self.db.rebuild_active_events()

        scoped = self.load("cliproxy")
        self.assertEqual(scoped["provider_label"], "CLIProxy")
        self.assertEqual(scoped["totals"]["sessions"], 1)
        self.assertEqual(scoped["totals"]["total_with_cached_tokens"], 30)
        all_data = self.load()
        self.assertEqual(all_data["totals"]["sessions"], 4)
        self.assertEqual(all_data["provider_breakdown"]["cliproxy"]["events"], 2)
        self.assertIn("CLIProxy · gpt-image-2", {row["model"] for row in all_data["models"]})

    def test_chart_models_do_not_expose_persisted_color_slots(self):
        data = self.load("all")

        for row in data["chart"]["models"]:
            self.assertNotIn("color_slot", row)
            self.assertNotIn("raw_model", row)
        for row in data["chart"]["days"][0]["models"]:
            self.assertNotIn("color_slot", row)
            self.assertNotIn("raw_model", row)

    def test_opencode_endpoints_share_one_model_row(self):
        self.db.add_event("opencode-live", None, {
            "provider": "opencode",
            "event_key": "second-endpoint-event",
            "stream_key": "second-endpoint-session",
            "timestamp_utc": "2026-07-16T13:00:00Z",
            "occurred_at": 1784206800,
            "model": "gpt-5.5",
            "native_provider_id": "second-endpoint",
            "semantics": "opencode_recorded",
            "classification": "usage_update",
            "input_tokens": 10,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "output_tokens": 3,
            "reasoning_tokens": 0,
            "cost_usd": 0.25,
            "cost_kind": "recorded",
        }, 1)
        self.db.rebuild_active_events()

        opencode = self.load("opencode")
        self.assertEqual(len(opencode["models"]), 1)
        model = opencode["models"][0]
        self.assertEqual(model["model"], "gpt-5.5")
        self.assertEqual(model["model_key"], "opencode:gpt-5.5")
        self.assertEqual(model["sessions"], 2)
        self.assertEqual(model["input_tokens"], 40)
        self.assertEqual(model["output_tokens"], 11)
        self.assertEqual(model["cost_usd"], 0.75)

        all_data = self.load("all")
        self.assertEqual(len(all_data["models"]), 3)
        self.assertEqual(sum(row["model"] == "OpenCode · gpt-5.5" for row in all_data["models"]), 1)

    def test_missing_and_invalid_provider_default_to_all(self):
        self.assertEqual(dashboard_api.normalize_provider(None), "all")
        self.assertEqual(dashboard_api.normalize_provider("invalid"), "all")
        handler = object.__new__(dashboard_api.DashboardHandler)
        handler.unibase_path = self.path
        self.assertEqual(handler.filters_from_query("")["provider"], "all")
        self.assertEqual(handler.filters_from_query("provider=invalid")["provider"], "all")

    def test_chart_range_is_independent_from_global_range(self):
        handler = object.__new__(dashboard_api.DashboardHandler)
        handler.unibase_path = self.path
        filters = handler.filters_from_query("range=7d&chart_range=all")
        self.assertEqual(filters["chart_range"], "all")
        self.assertIsNone(filters["chart_start_day"])
        self.assertIsNone(filters["chart_end_day"])

        custom = handler.filters_from_query(
            "range=custom&start=2026-07-10&end=2026-07-12&chart_range=custom&chart_start=2020-01-01&chart_end=2020-01-02"
        )
        self.assertEqual(custom["chart_range"], "custom")
        self.assertEqual(custom["chart_start_day"], "2020-01-01")
        self.assertEqual(custom["chart_end_day"], "2020-01-02")

    def test_workdays_filter_is_parsed_and_uses_a_distinct_cache_entry(self):
        handler = object.__new__(dashboard_api.DashboardHandler)
        handler.unibase_path = self.path
        source_root = Path(self.temp_dir.name) / "sources"
        handler.db_path = source_root / ".codex" / "state_5.sqlite"
        handler.claude_projects_path = source_root / ".claude" / "projects"
        handler.opencode_db_path = source_root / "opencode" / "opencode.db"
        regular = handler.filters_from_query("provider=all&range=all&chart_range=all")
        workdays = handler.filters_from_query("provider=all&range=all&chart_range=all&workdays=1")
        invalid = handler.filters_from_query("workdays=invalid")

        self.assertFalse(regular["workdays_only"])
        self.assertTrue(workdays["workdays_only"])
        self.assertFalse(invalid["workdays_only"])
        with patch.object(dashboard_api, "load_pricing", return_value=self.pricing), patch.object(
            dashboard_api, "load_unibase_usage", wraps=dashboard_api.load_unibase_usage
        ) as load_usage:
            handler.usage_payload(regular)
            handler.usage_payload(workdays)
        self.assertEqual(load_usage.call_count, 2)

    def test_usage_cache_key_includes_settings_revision(self):
        handler = object.__new__(dashboard_api.DashboardHandler)
        handler.unibase_path = self.path
        source_root = Path(self.temp_dir.name) / "sources"
        handler.db_path = source_root / ".codex" / "state_5.sqlite"
        handler.claude_projects_path = source_root / ".claude" / "projects"
        handler.opencode_db_path = source_root / "opencode" / "opencode.db"
        filters = handler.filters_from_query("provider=all&range=all&chart_range=all&workdays=1")

        with patch.object(dashboard_api, "load_pricing", return_value=self.pricing), patch.object(
            dashboard_api, "load_unibase_usage", wraps=dashboard_api.load_unibase_usage
        ) as load_usage:
            handler.usage_payload(filters)
            with self.db.connect() as conn:
                conn.execute("update app_settings set revision = revision + 1 where id = 1")
            handler.usage_payload(filters)

        self.assertEqual(load_usage.call_count, 2)

    def test_chart_granularity_uses_requested_boundaries(self):
        self.assertEqual(dashboard_api.chart_granularity(
            dashboard_api.dt.date(2026, 1, 1), dashboard_api.dt.date(2026, 3, 31)
        ), "day")
        self.assertEqual(dashboard_api.chart_granularity(
            dashboard_api.dt.date(2026, 1, 1), dashboard_api.dt.date(2026, 4, 1)
        ), "week")
        self.assertEqual(dashboard_api.chart_granularity(
            dashboard_api.dt.date(2026, 1, 1), dashboard_api.dt.date(2026, 7, 9)
        ), "week")
        self.assertEqual(dashboard_api.chart_granularity(
            dashboard_api.dt.date(2026, 1, 1), dashboard_api.dt.date(2026, 7, 10)
        ), "month")
        timezone_day = dashboard_api.resolve_chart_range(
            "1d", today=dashboard_api.dt.date(2026, 7, 17)
        )
        self.assertEqual(timezone_day["start_day"], "2026-07-17")
        self.assertEqual(timezone_day["end_day"], "2026-07-17")
        for range_name, expected_start in (("3d", "2026-07-15"), ("14d", "2026-07-04"), ("21d", "2026-06-27")):
            resolved = dashboard_api.resolve_chart_range(range_name, today=dashboard_api.dt.date(2026, 7, 17))
            self.assertEqual(resolved["start_day"], expected_start)
            self.assertEqual(resolved["end_day"], "2026-07-17")

    def test_production_usage_payload_does_not_call_provider_scanners(self):
        handler = object.__new__(dashboard_api.DashboardHandler)
        handler.unibase_path = self.path
        source_root = Path(self.temp_dir.name) / "sources"
        handler.db_path = source_root / ".codex" / "state_5.sqlite"
        handler.claude_projects_path = source_root / ".claude" / "projects"
        handler.opencode_db_path = source_root / "opencode" / "opencode.db"
        filters = handler.filters_from_query("provider=all&range=all&chart_range=all")
        with patch.object(dashboard_api, "scan_token_telemetry", side_effect=AssertionError("scanner called")), patch.object(
            dashboard_api, "index_claude_usage", side_effect=AssertionError("scanner called")
        ), patch.object(dashboard_api, "schedule_enabled_sources_refresh"), patch.object(
            dashboard_api, "load_pricing", return_value=self.pricing
        ):
            payload = handler.usage_payload(filters)
        self.assertEqual(payload["provider"], "all")

    def test_production_usage_payload_reads_committed_generation_without_waiting(self):
        handler = object.__new__(dashboard_api.DashboardHandler)
        handler.unibase_path = self.path
        source_root = Path(self.temp_dir.name) / "sources"
        handler.db_path = source_root / ".codex" / "state_5.sqlite"
        handler.claude_projects_path = source_root / ".claude" / "projects"
        handler.opencode_db_path = source_root / "opencode" / "opencode.db"
        filters = handler.filters_from_query("provider=all&range=all&chart_range=all")
        with patch.object(dashboard_api, "schedule_enabled_sources_refresh") as refresh, patch.object(
            dashboard_api, "load_pricing", return_value=self.pricing
        ):
            payload = handler.usage_payload(filters)
        refresh.assert_not_called()
        self.assertEqual(payload["sync"]["state"], "idle")

    def test_production_usage_payload_reuses_generation_cache(self):
        handler = object.__new__(dashboard_api.DashboardHandler)
        handler.unibase_path = self.path
        source_root = Path(self.temp_dir.name) / "sources"
        handler.db_path = source_root / ".codex" / "state_5.sqlite"
        handler.claude_projects_path = source_root / ".claude" / "projects"
        handler.opencode_db_path = source_root / "opencode" / "opencode.db"
        filters = handler.filters_from_query("provider=all&range=all&chart_range=all")

        with patch.object(dashboard_api, "load_pricing", return_value=self.pricing), patch.object(
            dashboard_api, "load_unibase_usage", wraps=dashboard_api.load_unibase_usage
        ) as load_usage:
            first = handler.usage_payload(filters)
            second = handler.usage_payload(filters)

        self.assertEqual(first["generation"], second["generation"])
        self.assertEqual(load_usage.call_count, 1)

    def test_usage_cache_ttl_starts_after_aggregation_completes(self):
        handler = object.__new__(dashboard_api.DashboardHandler)
        handler.unibase_path = self.path
        source_root = Path(self.temp_dir.name) / "sources"
        handler.db_path = source_root / ".codex" / "state_5.sqlite"
        handler.claude_projects_path = source_root / ".claude" / "projects"
        handler.opencode_db_path = source_root / "opencode" / "opencode.db"
        filters = handler.filters_from_query("provider=all&range=all&chart_range=all")

        clock = [100.0]
        original_load = dashboard_api.load_unibase_usage

        def slow_load(*args, **kwargs):
            # Simulate a 20-second aggregation before completion.
            clock[0] += 20.0
            return original_load(*args, **kwargs)

        with patch.object(dashboard_api, "load_pricing", return_value=self.pricing), patch.object(
            dashboard_api.time, "monotonic", side_effect=lambda: clock[0]
        ), patch.object(
            dashboard_api, "load_unibase_usage", side_effect=slow_load
        ) as load_usage:
            handler.usage_payload(filters)
            # 25 seconds after completion (45s after request start) must still hit the 30s cache.
            clock[0] += 25.0
            handler.usage_payload(filters)
            self.assertEqual(load_usage.call_count, 1)
            # 31 seconds after completion must expire and recompute.
            clock[0] += 6.0
            handler.usage_payload(filters)
            self.assertEqual(load_usage.call_count, 2)

    def test_usage_settings_and_events_share_a_snapshot_after_pricing_refresh(self):
        def refresh_during_pricing(*args, **kwargs):
            with self.db.connect() as conn:
                conn.execute("update active_events set input_tokens = input_tokens + 100 where provider = 'codex'")
                conn.execute(
                    "update app_settings set generation = generation + 1, merge_models_across_providers = 1"
                )
            return self.pricing

        with patch.object(dashboard_api, "load_pricing", side_effect=refresh_during_pricing):
            payload = dashboard_api.load_unibase_usage(self.path, chart_range="all")

        self.assertEqual(payload["generation"], self.db.settings()["generation"])
        self.assertEqual(payload["totals"]["input_tokens"], 160)
        self.assertTrue(payload["merge_models_across_providers"])
        self.assertEqual(len(payload["models"]), 1)

    def test_usage_payload_reloads_if_refresh_finishes_while_loading_usage(self):
        handler = object.__new__(dashboard_api.DashboardHandler)
        handler.unibase_path = self.path
        filters = handler.filters_from_query("range=all&chart_range=all")
        original_load = dashboard_api.load_unibase_usage
        original_status = dashboard_api.source_refresh_status
        snapshot_loaded = False

        def load_snapshot(*args, **kwargs):
            nonlocal snapshot_loaded
            payload = original_load(*args, **kwargs)
            snapshot_loaded = True
            return payload

        def status_as_refresh_completes():
            if snapshot_loaded and dashboard_api.source_refresh_running():
                with self.db.connect() as conn:
                    conn.execute("update active_events set input_tokens = input_tokens + 100 where provider = 'codex'")
                    conn.execute("update app_settings set generation = generation + 1")
                dashboard_api.SOURCE_REFRESH_RUNNING = False
            return original_status()

        with patch.object(dashboard_api, "SOURCE_REFRESH_RUNNING", True), patch.object(
            dashboard_api, "load_pricing", return_value=self.pricing,
        ), patch.object(
            dashboard_api, "load_unibase_usage", side_effect=load_snapshot,
        ) as load, patch.object(dashboard_api, "source_refresh_status", side_effect=status_as_refresh_completes):
            payload = handler.usage_payload(filters)

        self.assertEqual(load.call_count, 2)
        self.assertEqual(payload["sync"]["state"], "idle")
        self.assertEqual(payload["generation"], self.db.settings()["generation"])
        self.assertEqual(payload["totals"]["input_tokens"], 160)

    def test_usage_cache_expires_when_the_pricing_catalog_changes(self):
        handler = object.__new__(dashboard_api.DashboardHandler)
        handler.unibase_path = self.path
        filters = handler.filters_from_query("range=all&chart_range=all")
        updated_pricing = {
            **self.pricing,
            "loaded_at": "later",
            "models": {"gpt-5.5": {"input_cost_per_token": 0.1, "output_cost_per_token": 0}},
        }
        with patch.object(dashboard_api, "load_pricing", return_value=self.pricing) as price:
            before = handler.usage_payload(filters)
            price.return_value = updated_pricing
            after = handler.usage_payload(filters)

        self.assertEqual(before["generation"], after["generation"])
        self.assertEqual(after["pricing"]["loaded_at"], "later")
        self.assertGreater(after["cost"]["estimated"], before["cost"]["estimated"])

    def test_usage_cache_expires_when_only_the_pricing_source_changes(self):
        handler = object.__new__(dashboard_api.DashboardHandler)
        handler.unibase_path = self.path
        filters = handler.filters_from_query("range=all&chart_range=all")
        initial_pricing = {**self.pricing, "source": "LiteLLM cached"}
        live_pricing = {
            **initial_pricing,
            "source": "LiteLLM live",
            "models": {"gpt-5.5": {"input_cost_per_token": 0.1, "output_cost_per_token": 0}},
        }
        with patch.object(dashboard_api, "load_pricing", side_effect=[initial_pricing, live_pricing]):
            before = handler.usage_payload(filters)
            after = handler.usage_payload(filters)

        self.assertEqual(before["pricing"]["loaded_at"], after["pricing"]["loaded_at"])
        self.assertEqual(after["pricing"]["source"], "LiteLLM live")
        self.assertGreater(after["cost"]["estimated"], before["cost"]["estimated"])

    def test_usage_cache_expires_at_local_midnight(self):
        handler = object.__new__(dashboard_api.DashboardHandler)
        handler.unibase_path = self.path
        filters = handler.filters_from_query("range=all&chart_range=all&timezone=Asia/Tokyo")

        class FrozenDateTime(dt.datetime):
            instant = dt.datetime(2026, 7, 16, 14, 59, tzinfo=dt.timezone.utc)

            @classmethod
            def now(cls, tz=None):
                return cls.instant.astimezone(tz)

        with patch.object(dashboard_api.dt, "datetime", FrozenDateTime), patch.object(
            dashboard_api, "load_pricing", return_value=self.pricing,
        ), patch.object(dashboard_api, "load_unibase_usage", wraps=dashboard_api.load_unibase_usage) as load:
            handler.usage_payload(filters)
            FrozenDateTime.instant += dt.timedelta(minutes=1)
            handler.usage_payload(filters)

        self.assertEqual(load.call_count, 2)

    def test_gemini_pricing_resolves_litellm_keys_effort_aliases_and_fallback(self):
        rates = {
            "gemini-4-neon": (3e-06, 1.5e-07, 1.5e-05),
            "gemini-4-hydrogen": (1.5e-06, 7.5e-08, 7.5e-06),
            "gemini-4-carbon": (2e-06, 1e-07, 1e-05),
            "gemini-4-argon": (2e-06, 1e-07, 1e-05),
            "gemini-3.8-flash": (7.5e-07, 7.5e-08, 3.75e-06),
        }
        models = {
            f"gemini/{model}": {
                "input_cost_per_token": input_rate,
                "cache_read_input_token_cost": read_rate,
                "output_cost_per_token": output_rate,
            }
            for model, (input_rate, read_rate, output_rate) in rates.items()
        }
        aliases = {
            **{model: model for model in rates},
            "gemini-4-neon-high": "gemini-4-neon",
            "gemini-4-hydrogen-medium": "gemini-4-hydrogen",
            "google/gemini-4-neon-XHIGH": "gemini-4-neon",
            "vertex_ai/gemini-3.8-flash-minimal": "gemini-3.8-flash",
        }
        for name, model in aliases.items():
            with self.subTest(name=name):
                self.assertEqual(dashboard_api.model_price_key(name, models), f"gemini/{model}")
                self.assertEqual(dashboard_api.model_price_key(name, dashboard_api.FALLBACK_PRICING), model)
                event = {"model": name, "input_tokens": 100, "cached_input_tokens": 20, "output_tokens": 10}
                input_rate, read_rate, output_rate = rates[model]
                for catalog in (models, {}):
                    cost, missing = dashboard_api.token_cost_usd(event, {**self.pricing, "models": catalog})
                    self.assertIsNone(missing)
                    self.assertAlmostEqual(cost, 100 * input_rate + 20 * read_rate + 10 * output_rate, places=12)

    def test_pricing_prefers_exact_model_before_effort_fallback(self):
        models = {"gemini/gemini-4-neon": {}, "google/gemini-4-neon-high": {}}
        self.assertEqual(
            dashboard_api.model_price_key("gemini-4-neon-high", models),
            "google/gemini-4-neon-high",
        )

    def test_new_gpt_models_have_offline_pricing(self):
        rates = {
            "gpt-6.2-sol": (2e-06, 2.5e-06, 1e-07, 1e-05),
            "gpt-6.1-sol": (2e-06, 2.5e-06, 1e-07, 1e-05),
            "gpt-6-sol": (2e-06, 2.5e-06, 1e-07, 1e-05),
            "gpt-6-astra": (1e-05, 1.25e-05, 1e-06, 5e-05),
            "gpt-6.2-astra": (8e-06, 1e-05, 4e-07, 4e-05),
            "gpt-5.6-luna": (2e-07, 2.5e-07, 2e-08, 1.2e-06),
        }
        fields = (
            "input_cost_per_token", "cache_creation_input_token_cost",
            "cache_read_input_token_cost", "output_cost_per_token",
        )
        for model, expected in rates.items():
            with self.subTest(model=model):
                entry = dashboard_api.FALLBACK_PRICING.get(model, {})
                self.assertEqual(tuple(entry.get(field) for field in fields), expected)

    def test_new_fallback_models_price_input_output_and_both_cache_buckets(self):
        pricing = {**self.pricing, "models": {}}
        event = {
            "input_tokens": 100, "output_tokens": 10, "cached_input_tokens": 50,
            "cache_creation_input_tokens": 20, "cache_read_input_tokens": 30,
        }
        expected_costs = {
            "gpt-6-luna": 0.0000178,
            "gpt-6.1-terra": 0.0001765,
            "claude-opus-4-6": 0.00089,
            "claude-haiku-4-5-20251001": 0.000178,
        }
        for model, expected_cost in expected_costs.items():
            with self.subTest(model=model):
                cost, missing = dashboard_api.token_cost_usd({**event, "model": model}, pricing)
                self.assertIsNone(missing)
                self.assertAlmostEqual(cost, expected_cost, places=12)

    def test_cache_alias_does_not_double_count(self):
        data = self.load("all")
        totals = data["totals"]
        self.assertEqual(totals["cached_input_tokens"], totals["cache_read_input_tokens"] + totals["cache_creation_input_tokens"])
        self.assertEqual(totals["total_with_cached_tokens"], totals["total_tokens"] + totals["cached_input_tokens"])

if __name__ == "__main__":
    unittest.main()
