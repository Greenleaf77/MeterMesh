import datetime as dt
import io
import json
import os
import sqlite3
import tempfile
import unittest
from http.client import HTTPMessage
from pathlib import Path
from urllib.error import HTTPError, URLError
from unittest.mock import Mock, patch

import dashboard_api
import export_server
import host_snapshots
import unibase
import usage_history
import wrapped_usage


FLAG = "METERMESH_FREEZE_ESTIMATES"
MODEL = "claude-history-test"
TOKEN_PRICES = {
    "input_cost_per_token": 0.01,
    "cache_read_input_token_cost": 0.002,
    "cache_creation_input_token_cost": 0.03,
    "cache_creation_input_token_cost_above_1hr": 0.04,
    "output_cost_per_token": 0.05,
}
ESTIMATED_COST = 0.38  # 10 fresh, 5 cache read, 1 cache write, 1 cache write for 1h, 4 output.


class UsageHistoryTests(unittest.TestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.root = Path(temp_dir.name)
        claude_root = self.root / "claude"
        self.transcript = claude_root / "projects" / "session.jsonl"
        self.transcript.parent.mkdir(parents=True)
        self.db = unibase.Unibase(self.root / "unibase.sqlite3")
        self.db.register_source(unibase.DiscoveredSource(
            "claude-live", "claude", "live", claude_root, "live", "Claude",
            True, 1000, None, None, "ready",
        ))
        self.source = self.db.sources()[0]
        self.pricing = {
            "source": "LiteLLM cached",
            "url": "",
            "loaded_at": "2026-07-16T00:00:00Z",
            "error": None,
            "catalog_version": "first",
            "models": {MODEL: TOKEN_PRICES},
            "fallback": dashboard_api.FALLBACK_PRICING,
        }

    def write_transcript(self, *models, days=None):
        rows = [
            {
                "type": "assistant",
                "uuid": f"event-{i}",
                "sessionId": "session",
                "timestamp": f"{days[i] if days else '2026-07-16'}T12:00:00Z",
                "message": {
                    "role": "assistant",
                    "model": model,
                    "usage": {
                        "input_tokens": 10,
                        "cache_read_input_tokens": 5,
                        "cache_creation_input_tokens": 2,
                        "cache_creation": {"ephemeral_1h_input_tokens": 1},
                        "output_tokens": 4,
                    },
                },
            }
            for i, model in enumerate(models)
        ]
        self.transcript.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    def import_source(self, flag, pricing=None):
        with patch.dict(os.environ), patch.object(
            dashboard_api, "load_pricing", return_value=self.pricing if pricing is None else pricing,
        ) as load_pricing:
            if flag is None:
                os.environ.pop(FLAG, None)
            else:
                os.environ[FLAG] = flag
            dashboard_api.import_registered_source(self.db, self.source)
            return load_pricing

    def query(self, sql, params=()):
        with self.db.connect(readonly=True) as conn:
            return [tuple(row) for row in conn.execute(sql, params)]

    def test_default_freezes_and_false_prevents_freezing(self):
        self.write_transcript(MODEL)
        for flag in ("0", "false"):
            with self.subTest(flag=flag):
                self.import_source(flag).assert_not_called()
                self.assertEqual(self.query("select cost_usd, cost_kind from active_events"), [(None, "unavailable")])
                self.assertEqual(self.query("select * from frozen_estimates"), [])
                self.assertEqual(self.query("select * from estimate_tariffs"), [])
        usage = dashboard_api.load_unibase_usage(self.db.path, pricing=self.pricing)
        self.assertAlmostEqual(usage["totals"]["cost_usd"], ESTIMATED_COST)
        self.assertTrue(usage["pricing"]["historical_pricing"]["enabled"])
        self.import_source(None).assert_called_once()
        self.assertEqual(self.query("select cost_usd, cost_kind from active_events"), [(ESTIMATED_COST, "estimated")])

    def test_bundled_seed_boundaries_and_current_catalog_fallback(self):
        seed = dashboard_api.load_pricing_history_seed()
        self.assertIs(dashboard_api.load_pricing_history_seed(), seed)
        self.assertEqual(seed["covered_through"], "2026-12-08")
        self.assertEqual(seed["latest_commit"], "af4d2c511ecc")
        pricing = {
            **self.pricing,
            "models": {
                model: {"input_cost_per_token": inp, "output_cost_per_token": out}
                for model, inp, out in (
                    ("gpt-5.6-luna", 2e-7, 1.2e-6), ("gpt-5.6-terra", 2e-6, 1.2e-5),
                    ("gpt-5.6-sol", 5e-6, 3e-5),
                )
            },
        }
        for model, day, expected, historical in (
            ("OPENAI/GPT-5.6-LUNA-20260701", "2026-07-30", (1e-6, 6e-6), True),
            ("gpt-5.6-luna", "2026-07-31", (2e-7, 1.2e-6), False),
            ("gpt-5.6-terra", "2026-07-30", (2.5e-6, 1.5e-5), True),
            ("gpt-5.6-terra", "2026-07-31", (2e-6, 1.2e-5), False),
            ("gpt-5.6-sol", "2026-08-30", (5e-6, 3e-5), True),
            ("gpt-5.6-sol", "2026-08-31", (4e-6, 2e-5), True),
            ("gpt-5.6-sol", "2026-09-01", (4e-6, 2e-5), True),
            ("gpt-5.6-sol", "2026-11-30", (4e-6, 2e-5), True),
            ("gpt-5.6-sol", "2026-12-01", (5e-6, 3e-5), False),
            ("gpt-5.6-sol", "2026-12-08", (5e-6, 3e-5), False),
        ):
            with self.subTest(model=model, day=day):
                rates, source = dashboard_api.historical_tariff_for_event(
                    model, f"{day}T12:00:00Z", pricing, seed=seed, monthly_cache={},
                )
                self.assertEqual((rates[0], rates[3]), expected)
                self.assertEqual(source.startswith("LiteLLM historical"), historical)

    def test_monthly_sync_filters_dates_and_atomically_saves_complete_catalog(self):
        self.write_transcript(MODEL, MODEL, MODEL, MODEL, days=("2026-07-16", "2026-12-31", "2027-01-13", "2027-02-01"))
        today = dt.date(2027, 2, 10)
        with patch.object(dashboard_api, "_utc_today", return_value=today):
            self.import_source("1")
        self.assertEqual(self.query("select cost_kind from active_events order by timestamp_utc"),
                         [("estimated",), ("estimated",), ("unavailable",), ("estimated",)])
        path = self.root / "pricing-history" / "2027-01.json"
        sha = "f00d1234567890abcdef1234567890abcdef1234"
        monthly_model = {**TOKEN_PRICES, "input_cost_per_token": 0.02}
        catalog = {MODEL: {**monthly_model, "irrelevant": 123}, "corrupt": {"input_cost_per_token": -1}}
        original_link = os.link

        def check_atomic_publish(temp_name, target_name, *, src_dir_fd=None, dst_dir_fd=None):
            self.assertIsNotNone(src_dir_fd)
            self.assertEqual(src_dir_fd, dst_dir_fd)
            self.assertEqual(target_name, path.name)
            self.assertFalse(path.exists())
            temp_path = path.parent / temp_name
            self.assertEqual(temp_path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(temp_path.read_text()), {"commit": sha, "models": {MODEL: monthly_model}})
            original_link(temp_name, target_name, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

        with (
            patch.dict(os.environ, {FLAG: "1"}),
            patch.object(dashboard_api, "load_pricing", return_value=self.pricing),
            patch.object(dashboard_api, "urlopen", side_effect=[
                io.BytesIO(json.dumps([{"sha": sha}]).encode()), io.BytesIO(json.dumps(catalog).encode()),
            ]) as network,
            patch.object(dashboard_api.os, "link", side_effect=check_atomic_publish) as publish,
        ):
            result = dashboard_api.sync_historical_pricing_snapshots(self.db.path, today=today)
            self.assertEqual(result["cached_months"], ["2027-01"])
            self.assertEqual(result["pending_months"], [])
            self.assertEqual(result["frozen_events"], 4)
            self.assertIsNone(result["last_sync_error"])
            self.assertEqual(network.call_count, 2)
            self.assertEqual(
                [(call.args[0].full_url, call.args[0].get_header("User-agent")) for call in network.call_args_list],
                [
                    ("https://api.github.com/repos/BerriAI/litellm/commits?"
                     "path=model_prices_and_context_window.json&until=2027-01-31T23:59:59Z&per_page=1", "MeterMesh"),
                    (f"https://raw.githubusercontent.com/BerriAI/litellm/{sha}/model_prices_and_context_window.json",
                     "MeterMesh"),
                ],
            )
            network.reset_mock()
            dashboard_api.sync_historical_pricing_snapshots(self.db.path, force=True, today=today)
            network.assert_not_called()
            publish.assert_called_once()
        self.assertEqual(list(path.parent.iterdir()), [path])
        self.assertEqual(self.query("select count(*) from estimate_tariffs where source = 'LiteLLM historical (2027-01)'"), [(1,)])

        cache = {"2027-01": {"models": {MODEL: {"input_cost_per_token": -1}}}}
        self.assertIsNone(dashboard_api.historical_tariff_for_event(
            MODEL, "2027-01-13T12:00:00Z", self.pricing, seed=dashboard_api.load_pricing_history_seed(), monthly_cache=cache,
        ))

    def test_unfrozen_history_uses_utc_rate_day_inside_one_local_day(self):
        model = "gpt-5.6-luna"
        self.write_transcript(model, model, days=("2026-07-30", "2026-07-31"))
        self.import_source("0")
        with self.db.connect() as conn:
            timestamp = "2026-07-31T00:00:00Z"
            conn.execute(
                "update active_events set timestamp_utc = ?, occurred_at = ? where timestamp_utc >= ?",
                (timestamp, int(dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp()), timestamp),
            )
        pricing = {**self.pricing, "models": {model: {
            "input_cost_per_token": 2e-7, "output_cost_per_token": 1.2e-6,
        }}}
        historical = usage_history.token_cost_from_rates((1e-6, 1e-7, 1.25e-6, 6e-6, 2e-6), 10, 5, 2, 4, 1)
        current = usage_history.token_cost_from_rates((2e-7, 2e-7, 2e-7, 1.2e-6, 4e-7), 10, 5, 2, 4, 1)
        with patch.dict(os.environ, {FLAG: "1"}), patch.object(dashboard_api, "load_pricing", return_value=pricing):
            usage = dashboard_api.load_unibase_usage(self.db.path, timezone_name="Pacific/Auckland")
            self.assertEqual(len(usage["daily"]), 1)
            self.assertAlmostEqual(usage["totals"]["cost_usd"], historical + current)
            requests = dashboard_api.load_requests(self.db.path, group="none")
            self.assertEqual([item["cost_title"] for item in requests["items"]],
                             ["Live catalog estimate", "Historical estimate"])
            wrapped = wrapped_usage.load_wrapped_usage(self.db.path, timezone_name="Pacific/Auckland", pricing=pricing)
            self.assertAlmostEqual(wrapped["value"]["total_cost_usd"], historical + current)

    def test_monthly_sync_rate_limit_and_offline_errors_preserve_pending_month(self):
        self.write_transcript(MODEL, days=("2027-01-15",))
        self.import_source("0")
        today = dt.date(2027, 2, 1)
        with (
            patch.dict(os.environ, {FLAG: "1"}),
            patch.object(dashboard_api, "urlopen", side_effect=[
                HTTPError("https://api.github.com", 403, "private upstream detail", None, None),
                URLError("private offline detail"),
            ]) as network,
        ):
            limited = dashboard_api.sync_historical_pricing_snapshots(self.db.path, today=today)
            self.assertEqual(limited["last_sync_error"], "GitHub rate limit")
            self.assertEqual(limited["pending_months"], ["2027-01"])
            self.assertEqual(limited["frozen_events"], 0)
            self.assertEqual(dashboard_api.sync_historical_pricing_snapshots(self.db.path, today=today), limited)
            network.assert_called_once()
            offline = dashboard_api.sync_historical_pricing_snapshots(self.db.path, force=True, today=today)
            self.assertEqual(offline["last_sync_error"], "Could not load or save historical rates")
            self.assertEqual(offline["pending_months"], ["2027-01"])
            self.assertFalse((self.root / "pricing-history").exists())

    def test_offline_fallback_stays_dynamic_until_first_live_load(self):
        fallback_model = "gpt-6.2-astra"
        self.write_transcript(fallback_model, "gpt-5.6-luna", "example:free")
        with patch.dict(os.environ, {FLAG: "1"}), patch.dict(dashboard_api.PRICING_CACHE, {}, clear=True):
            self.import_source("1", dashboard_api.load_pricing(offline=True))
            data = dict(self.query("select model, cost_kind from active_events"))
            self.assertEqual(data, {fallback_model: "unavailable", "gpt-5.6-luna": "estimated", "example:free": "estimated"})
            offline = dashboard_api.load_unibase_usage(self.db.path)
            self.assertGreater(offline["totals"]["cost_usd"], self.query("select sum(cost_usd) from active_events")[0][0])

            response = io.BytesIO(json.dumps({fallback_model: TOKEN_PRICES}).encode())
            response.headers = HTTPMessage()
            with (
                patch.object(dashboard_api, "urlopen", return_value=response) as network,
                patch.object(dashboard_api.threading, "Thread") as thread,
            ):
                thread.return_value.start.side_effect = lambda: thread.call_args.kwargs["target"]()
                pricing = dashboard_api.load_pricing(self.db.path.with_name("pricing-cache.json"), unibase_path=self.db.path)
                network.assert_called_once()
            self.assertEqual(pricing["source"], "LiteLLM live")
            self.assertEqual(self.query("select cost_usd, cost_kind from active_events where model = ?", (fallback_model,)),
                             [(ESTIMATED_COST, "estimated")])

    def test_import_freezes_rate_and_rebuild_reuses_it(self):
        self.write_transcript(MODEL, MODEL)
        self.import_source("1").assert_called_once_with(
            self.db.path.with_name("pricing-cache.json"), offline=True,
        )
        ((model, source, observed_at, *rates),) = self.query("""
            select model, source, observed_at, input, cache_read, cache_write, output, cache_write_1h
            from estimate_tariffs
        """)
        self.assertEqual((model, source), (MODEL, "LiteLLM cached"))
        self.assertEqual(dt.datetime.fromisoformat(observed_at).utcoffset(), dt.timedelta(0))
        self.assertEqual(rates, [0.01, 0.002, 0.03, 0.05, 0.04])
        self.assertEqual(self.query("select cost_usd, cost_kind from event_variants"), [(None, "unavailable")] * 2)
        self.assertEqual(len(self.query("select * from frozen_estimates")), 2)

        changed = {**self.pricing, "models": {MODEL: {"input_cost_per_token": 1}}, "catalog_version": "second"}
        self.db.rebuild_active_events()
        self.import_source("1", changed).assert_not_called()
        usage = dashboard_api.load_unibase_usage(self.db.path, pricing=changed)
        self.assertAlmostEqual(usage["cost"]["estimated"], ESTIMATED_COST * 2)
        for row in self.db.active_event_rows("claude"):
            event, missing = dashboard_api.event_from_active_row(row, dt.timezone.utc, False, changed)
            self.assertIsNone(missing)
            self.assertEqual(event["cost_kind"], "estimated")
            self.assertAlmostEqual(event["cost_usd"], ESTIMATED_COST)

        self.transcript.unlink()
        self.import_source("1", changed).assert_not_called()
        self.assertEqual(self.db.active_event_count(), 0)
        self.assertEqual(len(self.query("select * from frozen_estimates")), 2)

    def test_tariff_evidence_requires_pricing_and_distinguishes_zero_sources(self):
        empty = "gpt-6.2-sol"  # An empty primary entry also shadows valid bundled pricing.
        missing = "missing-model"
        null = "null-rates"
        invalid = "invalid-rates"
        input_only = "input-only-model"
        output_only = "output-only-model"
        free = "example/example:free"
        zero = "catalog-zero"
        fallback = "gpt-6.2-astra"
        self.write_transcript(empty, missing, null, invalid, input_only, output_only, free, zero, fallback)
        pricing = {
            **self.pricing,
            "source": "LiteLLM live",
            "models": {
                empty: {},
                null: {"input_cost_per_token": None},
                invalid: {"output_cost_per_token": "invalid"},
                input_only: {"input_cost_per_token": 0.01},
                output_only: {"output_cost_per_token": 0.05},
                zero: {"input_cost_per_token": 0, "output_cost_per_token": 0},
            },
        }
        self.import_source("1", pricing)
        active = {model: (amount, kind) for model, amount, kind in self.query(
            "select model, cost_usd, cost_kind from active_events"
        )}
        for model in (empty, missing, null, invalid, input_only, output_only):
            self.assertEqual(active[model], (None, "unavailable"))
        self.assertEqual(active[free], (0.0, "estimated"))
        self.assertEqual(active[zero], (0.0, "estimated"))
        self.assertGreater(active[fallback][0], 0)
        self.assertEqual(dict(self.query("select model, source from estimate_tariffs")), {
            free: "free model rule", zero: "LiteLLM live", fallback: "bundled fallback",
        })

        # Once the previously partial tariff gains output_cost_per_token, it freezes the complete amount.
        completed_pricing = {
            **pricing,
            "models": {
                **pricing["models"],
                input_only: {"input_cost_per_token": 0.01, "output_cost_per_token": 0.50},
            },
        }
        self.import_source("1", completed_pricing)
        ((cost, kind),) = self.query(
            "select cost_usd, cost_kind from active_events where model = ?", (input_only,)
        )
        # 10 fresh * 0.01 + 5 cache read * 0.01 + 1 cache write * 0.01 + 1 cache_1h * 0.02 + 4 output * 0.50 = 2.18
        self.assertAlmostEqual(cost, 2.18)
        self.assertEqual(kind, "estimated")

    def test_corrupt_entry_in_disk_cache_does_not_freeze_bundled_fallback(self):
        self.write_transcript("gpt-6.2-sol", MODEL)
        cache_path = self.db.path.with_name("pricing-cache.json")
        cache_path.write_text(json.dumps({
            "loaded_at": "2026-07-16T00:00:00Z",
            "url": dashboard_api.PRICING_URL,
            "models": {
                "gpt-6.2-sol": {"input_cost_per_token": -1, "output_cost_per_token": 0.01},
                MODEL: TOKEN_PRICES,
            },
        }), encoding="utf-8")
        with patch.dict(os.environ, {FLAG: "1"}), patch.dict(dashboard_api.PRICING_CACHE, {}, clear=True):
            old_snapshot = dashboard_api.OFFLINE_PRICING_DISK_SNAPSHOT
            dashboard_api.OFFLINE_PRICING_DISK_SNAPSHOT = None
            try:
                dashboard_api.import_registered_source(self.db, self.source)
            finally:
                dashboard_api.OFFLINE_PRICING_DISK_SNAPSHOT = old_snapshot
        active = {model: (amount, kind) for model, amount, kind in self.query(
            "select model, cost_usd, cost_kind from active_events"
        )}
        self.assertEqual(active["gpt-6.2-sol"], (None, "unavailable"))
        self.assertAlmostEqual(active[MODEL][0], ESTIMATED_COST)
        self.assertEqual(active[MODEL][1], "estimated")
        self.assertEqual(dict(self.query("select model, source from estimate_tariffs")), {MODEL: "LiteLLM cached"})

    def test_stale_memory_cache_does_not_freeze_fallback_when_disk_entry_is_corrupt(self):
        self.write_transcript("gpt-6.2-sol")
        cache_path = self.db.path.with_name("pricing-cache.json")
        for label, expires_at, bad_entry in (
            ("expired-negative", 0.0, {"input_cost_per_token": -1, "output_cost_per_token": 0.01}),
            ("active-bool", 1e12, {"input_cost_per_token": True, "output_cost_per_token": 0.01}),
        ):
            with self.subTest(case=label):
                cache_path.write_text(json.dumps({
                    "loaded_at": "2026-07-16T00:00:00Z",
                    "url": dashboard_api.PRICING_URL,
                    "models": {
                        "gpt-6.2-sol": bad_entry,
                        MODEL: TOKEN_PRICES,
                    },
                }), encoding="utf-8")
                memory = {
                    "pricing": {
                        **self.pricing,
                        "source": "LiteLLM live",
                        "models": {MODEL: TOKEN_PRICES},
                        "model_price_keys": dashboard_api._folded_price_keys({MODEL: TOKEN_PRICES}),
                    },
                    "expires_at": expires_at,
                }
                with patch.dict(os.environ, {FLAG: "1"}), patch.dict(dashboard_api.PRICING_CACHE, memory, clear=True):
                    dashboard_api.import_registered_source(self.db, self.source)
                self.assertEqual(
                    self.query("select model, cost_usd, cost_kind from active_events"),
                    [("gpt-6.2-sol", None, "unavailable")],
                )
                self.assertEqual(self.query("select * from frozen_estimates"), [])

    def test_cost_above_snapshot_limit_is_not_frozen_and_export_succeeds(self):
        self.assertEqual(usage_history.MAX_EVENT_COST_USD, host_snapshots.MAX_EVENT_COST_USD)
        at_limit = "at-limit-model"
        over_limit = "over-limit-model"
        self.write_transcript(at_limit, over_limit)
        # output_tokens = 4, other tokens = 18; input=0, cache=0 -> cost = 4 * output_rate
        pricing = {
            **self.pricing,
            "models": {
                at_limit: {
                    "input_cost_per_token": 0.0,
                    "cache_read_input_token_cost": 0.0,
                    "cache_creation_input_token_cost": 0.0,
                    "cache_creation_input_token_cost_above_1hr": 0.0,
                    "output_cost_per_token": 250_000.0,  # 4 * 250_000 = 1_000_000.0 (at v1 limit)
                },
                over_limit: {
                    "input_cost_per_token": 0.0,
                    "cache_read_input_token_cost": 0.0,
                    "cache_creation_input_token_cost": 0.0,
                    "cache_creation_input_token_cost_above_1hr": 0.0,
                    "output_cost_per_token": 262_500.045,  # > 1_000_000.0
                },
            },
        }
        self.import_source("1", pricing)
        active = {model: (amount, kind) for model, amount, kind in self.query(
            "select model, cost_usd, cost_kind from active_events"
        )}
        self.assertAlmostEqual(active[at_limit][0], 1_000_000.0)
        self.assertEqual(active[at_limit][1], "estimated")
        self.assertEqual(active[over_limit], (None, "unavailable"))
        snapshot_path = self.root / "boundary.mm.sqlite"
        summary = host_snapshots.export_host_snapshot(self.db.path, snapshot_path, host_id="boundary-host")
        self.assertEqual(summary["event_count"], 2)

        # Even if a pre-existing frozen_estimates row exceeds the v1 cap, rebuild trigger must not restore it.
        with self.db.connect() as conn:
            tariff_id = conn.execute("select id from estimate_tariffs limit 1").fetchone()[0]
            provider, event_key, payload_hash = conn.execute(
                """
                select v.provider, v.event_key, v.payload_hash
                from active_events a
                join event_variants v using (event_variant_id)
                where a.model = ?
                """,
                (over_limit,),
            ).fetchone()
            conn.execute(
                "insert into frozen_estimates(provider, event_key, payload_hash, tariff_id, cost_usd) values (?, ?, ?, ?, ?)",
                (provider, event_key, payload_hash, tariff_id, 1_000_001.0),
            )
        self.db.rebuild_active_events()
        ((over_cost, over_kind),) = self.query(
            "select cost_usd, cost_kind from active_events where model = ?", (over_limit,)
        )
        self.assertEqual((over_cost, over_kind), (None, "unavailable"))
        # Non-numeric text (e.g. 'NaN') in frozen_estimates must not crash subsequent freeze runs either.
        with self.db.connect() as conn:
            conn.execute(
                "update frozen_estimates set cost_usd = 'NaN' where provider = ? and event_key = ? and payload_hash = ?",
                (provider, event_key, payload_hash),
            )
        self.db.rebuild_active_events()
        self.import_source("1", pricing)
        ((over_cost, over_kind),) = self.query(
            "select cost_usd, cost_kind from active_events where model = ?", (over_limit,)
        )
        self.assertEqual((over_cost, over_kind), (None, "unavailable"))
        summary_after = host_snapshots.export_host_snapshot(
            self.db.path, self.root / "boundary-after.mm.sqlite", host_id="boundary-host"
        )
        self.assertEqual(summary_after["event_count"], 2)

    def test_unchanged_import_invalidates_wrapped_and_export_etag(self):
        self.write_transcript(MODEL)
        self.import_source("0")
        generation = self.db.settings()["generation"]
        mtime = self.transcript.stat().st_mtime_ns
        viewer_prices = {**self.pricing, "models": {}, "catalog_version": "viewer"}
        wrapped_options = {"year": 2026, "host": "local", "pricing": viewer_prices, "local_host_id": "cache-host"}
        before = wrapped_usage.load_wrapped_usage(self.db.path, **wrapped_options)
        self.assertEqual(before["value"]["total_cost_usd"], 0)
        self.assertIs(wrapped_usage.load_wrapped_usage(self.db.path, **wrapped_options), before)

        export = export_server.ExportCacheManager(self.db.path, host_id="cache-host", cooldown_seconds=0)
        self.assertTrue(export.rebuild_from_unibase())
        original = export.current()
        old_etag = f'W/"{original.sha256}"'
        with sqlite3.connect(original.snapshot_path, factory=unibase.ClosingConnection) as conn:
            self.assertIsNone(conn.execute("select cost_usd from active_events").fetchone()[0])
        self.assertFalse(export.rebuild_from_unibase())

        self.import_source("1")
        self.assertEqual(self.transcript.stat().st_mtime_ns, mtime)
        self.assertEqual(self.db.settings()["generation"], generation + 1)
        after = wrapped_usage.load_wrapped_usage(self.db.path, **wrapped_options)
        self.assertIsNot(after, before)
        self.assertAlmostEqual(after["value"]["total_cost_usd"], ESTIMATED_COST)

        self.assertTrue(export.rebuild_from_unibase())
        refreshed = export.current()
        self.assertEqual(refreshed.unibase_generation, (generation + 1, "ready"))
        self.assertFalse(export_server._etag_matches(old_etag, refreshed.sha256))
        with sqlite3.connect(refreshed.snapshot_path, factory=unibase.ClosingConnection) as conn:
            cost, kind = conn.execute("select cost_usd, cost_kind from active_events").fetchone()
        self.assertAlmostEqual(cost, ESTIMATED_COST)
        self.assertEqual(kind, "estimated")

    def test_duplicates_reuse_evidence_in_the_same_batch_and_later_calls(self):
        self.write_transcript(MODEL)
        self.import_source("0")
        with self.db.connect() as conn:
            # Give two active rows the same variant to exercise duplicate evidence keys.
            duplicate = dict(conn.execute("select * from active_events").fetchone())
            duplicate["canonical_event_id"] = conn.execute(
                "insert into canonical_events(provider, event_key) values ('claude', 'duplicate')"
            ).lastrowid
            duplicate["input_tokens"] = 100
            columns = ", ".join(duplicate)
            value_params = ", ".join("?" for _ in duplicate)
            conn.execute(f"insert into active_events({columns}) values ({value_params})", tuple(duplicate.values()))
        resolve = Mock(return_value=dashboard_api._estimate_tariff(MODEL, self.pricing))
        self.assertEqual(usage_history.freeze_estimates(self.db, resolve), 2)
        resolve.assert_called_once_with(MODEL, "2026-07-16T12:00:00Z")
        self.assertEqual(len(self.query("select * from frozen_estimates")), 1)
        generation = self.db.settings()["generation"]
        resolve.reset_mock()
        self.assertEqual(usage_history.freeze_estimates(self.db, resolve), 0)
        self.assertEqual(self.db.settings()["generation"], generation)
        with self.db.connect() as conn:
            conn.execute("update active_events set cost_usd = null, cost_kind = 'unavailable'")
        self.assertEqual(usage_history.freeze_estimates(self.db, resolve), 2)
        self.assertEqual(self.db.settings()["generation"], generation + 1)
        resolve.assert_not_called()
        for cost, in self.query("select cost_usd from active_events"):
            self.assertAlmostEqual(cost, ESTIMATED_COST)
        self.assertEqual(len(self.query("select * from frozen_estimates")), 1)

    def test_reset_clears_evidence_and_unpriced_query_uses_partial_index(self):
        plan = self.query("explain query plan " + usage_history._UNPRICED_EVENTS_SQL, (0,))
        self.assertTrue(any("active_events_unpriced" in row[-1] for row in plan), plan)
        self.write_transcript(MODEL)
        self.import_source("1")
        self.assertEqual(len(self.query("select * from frozen_estimates")), 1)
        self.assertEqual(len(self.query("select * from estimate_tariffs")), 1)
        self.assertEqual(self.query("pragma foreign_key_check"), [])
        self.db.reset()
        self.assertEqual(self.query("select * from frozen_estimates"), [])
        self.assertEqual(self.query("select * from estimate_tariffs"), [])
        self.assertEqual(self.query("pragma foreign_key_check"), [])
        self.assertTrue(self.transcript.exists())

    def test_seed_does_not_shadow_router_prefixed_catalog_entry(self):
        seed = dashboard_api.load_pricing_history_seed()
        self.assertIsNotNone(seed)
        router_price = {
            "input_cost_per_token": 0.000003,
            "cache_read_input_token_cost": 0.0000003,
            "cache_creation_input_token_cost": 0.000003,
            "cache_creation_input_token_cost_above_1hr": 0.000006,
            "output_cost_per_token": 0.000009,
        }
        pricing = {
            **self.pricing,
            "source": "LiteLLM live",
            "models": {"openrouter/gpt-5.6-luna": router_price},
            "model_price_keys": dashboard_api._folded_price_keys({"openrouter/gpt-5.6-luna": router_price}),
        }
        # Router-prefixed exact entry must win over bare gpt-5.6-luna in seed.
        router_tariff = dashboard_api.historical_tariff_for_event(
            "openrouter/gpt-5.6-luna", "2026-07-15T12:00:00Z", pricing, seed=seed, monthly_cache={},
        )
        self.assertIsNotNone(router_tariff)
        self.assertEqual(router_tariff[1], "LiteLLM live")
        self.assertAlmostEqual(router_tariff[0][0], 0.000003)
        self.assertAlmostEqual(router_tariff[0][3], 0.000009)

        # Direct canonical vendor prefix without exact override still resolves to seed historical rate.
        direct_tariff = dashboard_api.historical_tariff_for_event(
            "openai/gpt-5.6-luna", "2026-07-15T12:00:00Z", pricing, seed=seed, monthly_cache={},
        )
        self.assertIsNotNone(direct_tariff)
        self.assertTrue(direct_tariff[1].startswith("LiteLLM historical"))
        self.assertAlmostEqual(direct_tariff[0][0], 1e-6)
        self.assertAlmostEqual(direct_tariff[0][3], 6e-6)

    def test_corrupt_monthly_snapshot_stays_pending_and_recovers_on_sync(self):
        self.write_transcript(MODEL, days=["2027-01-15"])
        history_dir = self.db.path.with_name("pricing-history")
        history_dir.mkdir(mode=0o700)
        corrupt_file = history_dir / "2027-01.json"
        corrupt_file.write_text("{not valid json", encoding="utf-8")
        today = dt.date(2027, 2, 10)

        with patch.dict(os.environ):
            os.environ.pop(FLAG, None)
            with patch.object(dashboard_api, "_utc_today", return_value=today):
                self.import_source(None)
                status_before = dashboard_api.historical_pricing_status(self.db, today=today)
                self.assertEqual(status_before["cached_months"], [])
                self.assertEqual(status_before["pending_months"], ["2027-01"])
                self.assertEqual(self.query("select cost_usd, cost_kind from active_events"), [(None, "unavailable")])

                with patch.object(
                    dashboard_api, "fetch_litellm_pricing_snapshot",
                    return_value=("abcdef123456", {MODEL: TOKEN_PRICES}),
                ):
                    status_after = dashboard_api.sync_historical_pricing_snapshots(
                        self.db.path, force=True, today=today,
                    )
                self.assertEqual(status_after["cached_months"], ["2027-01"])
                self.assertEqual(status_after["pending_months"], [])
                self.assertIsNone(status_after["last_sync_error"])
                ((cost, kind),) = self.query("select cost_usd, cost_kind from active_events")
                self.assertAlmostEqual(cost, ESTIMATED_COST)
                self.assertEqual(kind, "estimated")

    def test_symlinked_pricing_history_dir_is_refused_for_read_and_write(self):
        outside = self.root / "outside-dir"
        outside.mkdir()
        (outside / "2027-01.json").write_text(
            json.dumps({"commit": "abcdef1", "models": {MODEL: TOKEN_PRICES}}), encoding="utf-8",
        )
        history_link = self.db.path.with_name("pricing-history")
        history_link.symlink_to(outside, target_is_directory=True)
        seed = dashboard_api.load_pricing_history_seed()
        today = dt.date(2027, 2, 10)
        self.assertEqual(dashboard_api.load_monthly_pricing(self.db.path, seed, today), {})
        with self.assertRaises(OSError):
            dashboard_api._save_monthly_pricing(self.db.path, "2027-02", "abcdef1", {MODEL: TOKEN_PRICES})
        self.assertFalse((outside / "2027-02.json").exists())

    def test_unreadable_or_sqlite_file_in_pricing_history_is_not_overwritten(self):
        history_dir = self.db.path.with_name("pricing-history")
        history_dir.mkdir(mode=0o700)
        sqlite_target = history_dir / "2027-01.json"
        sqlite_bytes = b"SQLite format 3\x00protected-payload"
        sqlite_target.write_bytes(sqlite_bytes)
        with self.assertRaises(OSError):
            dashboard_api._save_monthly_pricing(self.db.path, "2027-01", "abcdef1", {MODEL: TOKEN_PRICES})
        self.assertEqual(sqlite_target.read_bytes(), sqlite_bytes)

        unreadable_target = history_dir / "2027-02.json"
        unreadable_target.write_bytes(sqlite_bytes)
        with patch.object(
            dashboard_api, "_read_monthly_file_from_dir_fd", side_effect=PermissionError("denied"),
        ):
            with self.assertRaises(PermissionError):
                dashboard_api._save_monthly_pricing(self.db.path, "2027-02", "abcdef1", {MODEL: TOKEN_PRICES})
        self.assertEqual(unreadable_target.read_bytes(), sqlite_bytes)

        # FIFO in pricing-history must not block load or save.
        fifo_path = history_dir / "2027-03.json"
        os.mkfifo(fifo_path)
        seed = dashboard_api.load_pricing_history_seed()
        self.assertEqual(dashboard_api.load_monthly_pricing(self.db.path, seed, dt.date(2027, 4, 10)), {})
        with self.assertRaises(OSError):
            dashboard_api._save_monthly_pricing(self.db.path, "2027-03", "abcdef1", {MODEL: TOKEN_PRICES})

        # Racing creation of a SQLite file after initial check must not be overwritten (os.link raises FileExistsError).
        race_target = history_dir / "2027-04.json"
        original_link = os.link

        def inject_racing_sqlite(src, dst, **kwargs):
            race_target.write_bytes(sqlite_bytes)
            return original_link(src, dst, **kwargs)

        with patch.object(dashboard_api.os, "link", side_effect=inject_racing_sqlite):
            dashboard_api._save_monthly_pricing(self.db.path, "2027-04", "abcdef1", {MODEL: TOKEN_PRICES})
        self.assertEqual(race_target.read_bytes(), sqlite_bytes)

    def test_whitespace_env_override_matches_unset_for_app_and_export(self):
        self.write_transcript(MODEL)
        self.import_source("1")
        with patch.dict(os.environ, {FLAG: "   "}):
            self.assertEqual(dashboard_api.historical_pricing_enabled(self.db), (True, None))
            snap = self.root / "ws-env.mm.sqlite"
            host_snapshots.export_host_snapshot(self.db.path, snap, host_id="ws-host")
        with sqlite3.connect(snap) as conn:
            ((cost, kind),) = conn.execute("select cost_usd, cost_kind from active_events").fetchall()
        self.assertAlmostEqual(cost, ESTIMATED_COST)
        self.assertEqual(kind, "estimated")
