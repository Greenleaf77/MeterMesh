import errno
import gzip
import io
import json
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPMessage
from pathlib import Path
from unittest.mock import Mock, patch

import dashboard_api
from unibase import DiscoveredSource, Unibase


MODELS = {"gpt-5.5": {"input_cost_per_token": 0.009}}
INVALID_CATALOGS = (
    [], {}, {"model": None},
    {"model": {"input_cost_per_token": "unknown"}},
    {"model": {"output_cost_per_token": "NaN"}},
    {"model": {"cache_read_input_token_cost": -1}},
)


def response(models=MODELS, *, encoding=""):
    body = json.dumps(models).encode("utf-8")
    stream = io.BytesIO(gzip.compress(body) if "gzip" in encoding.lower() else body)
    stream.headers = HTTPMessage()
    if encoding:
        stream.headers["Content-Encoding"] = encoding
    return stream


class PricingTests(unittest.TestCase):
    def setUp(self):
        dashboard_api.PRICING_CACHE.clear()
        dashboard_api.PRICING_DISK_CACHE_PATH = None
        dashboard_api.USAGE_RESPONSE_CACHE.clear()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cache_path = Path(directory.name) / "pricing-cache.json"
        self.clock = 100.0
        clock_patch = patch.object(dashboard_api.time, "monotonic", lambda: self.clock)
        clock_patch.start()
        self.addCleanup(clock_patch.stop)
        network_patch = patch.object(dashboard_api, "urlopen")
        self.fetch = network_patch.start()
        self.addCleanup(network_patch.stop)

    def tearDown(self):
        dashboard_api.PRICING_CACHE.clear()
        dashboard_api.PRICING_DISK_CACHE_PATH = None
        dashboard_api.USAGE_RESPONSE_CACHE.clear()

    def test_claude_model_suffix_lookup_preserves_exact_and_dated_matches(self):
        catalog = dict.fromkeys((
            "anthropic/claude-opus-5-5", "claude-haiku-4-5", "claude-haiku-4-5-20251001",
            "claude-opus-5-5[1m]",
        ))
        for model, expected in [
            ("claude-opus-5-5[1m]", "claude-opus-5-5[1m]"),
            ("claude-opus-5-5[200K]", "anthropic/claude-opus-5-5"),
            ("claude-opus-5-5-20261102", "anthropic/claude-opus-5-5"),
            ("anthropic/claude-opus-5-5-20261102[1m]", "anthropic/claude-opus-5-5"),
            ("claude-haiku-4-5-20251001", "claude-haiku-4-5-20251001"),
            ("claude-haiku-4-5-20251001[1m]", "claude-haiku-4-5-20251001"),
        ]:
            with self.subTest(model=model):
                self.assertEqual(dashboard_api.model_price_key(model, catalog), expected)

    def test_claude_fallback_rates_keep_the_four_rate_api(self):
        rates = {
            "claude-opus-5-5": (4e-6, 2e-7, 5e-6, 2e-5, 8e-6),
            "claude-sonnet-5-5": (2e-6, 1e-7, 2.5e-6, 1e-5, 4e-6),
            "claude-haiku-5-5": (1e-7, 1e-8, 1.25e-7, 5e-7, 2e-7),
            "claude-fable-5-1": (1e-5, 2.5e-7, 1.25e-5, 5e-5, 2e-5),
            "claude-fable-5-2": (8e-6, 2e-7, 1e-5, 4e-5, 1.6e-5),
            "claude-opus-5": (5e-6, 5e-7, 6.25e-6, 2.5e-5, 1e-5),
        }
        fallback = dashboard_api.FALLBACK_PRICING
        pricing = {"models": {}, "fallback": fallback}
        for model, (fresh, read, write, output, hour) in rates.items():
            with self.subTest(model=model):
                self.assertEqual(
                    dashboard_api.model_token_rates(f"anthropic/{model}[1m]", pricing),
                    (fresh, read, write, output),
                )
                self.assertEqual(fallback[model]["cache_creation_input_token_cost_above_1hr"], hour)

    def test_folded_zcode_lookup_preserves_original_keys_and_vendor_precedence(self):
        catalog = dict.fromkeys((
            "zai/glm-5.4", "zai/glm-5.3-flash", "openai/glm-5", "zai/glm-5",
            "foo/Bar", "openai/bar", "GLM-5.4-exact", "openai/glm-5.4-exact",
        ))
        for model, expected in (
            ("GLM-5.4", "zai/glm-5.4"), ("GLM-5.3-Flash", "zai/glm-5.3-flash"),
            ("ZAI/GLM-5", "zai/glm-5"), ("openai/GLM-5", "openai/glm-5"),
            ("zai/glm-5-20261201", "zai/glm-5"), ("ZAI/GLM-5-20261201", "zai/glm-5"),
            ("FOO/BAR-20261201[1M]", "foo/Bar"), ("GLM-5.4-exact", "GLM-5.4-exact"),
            ("GLM-99", None),
        ):
            with self.subTest(model=model):
                self.assertEqual(dashboard_api.model_price_key(model, catalog), expected)
        rates_catalog = {
            "models": {
                "openai/glm-5": {"input_cost_per_token": 1, "output_cost_per_token": 1},
                "zai/glm-5": {"input_cost_per_token": 2, "output_cost_per_token": 2},
            },
            "fallback": {},
        }
        self.assertEqual(dashboard_api.model_token_rates("zai/glm-5-20261201", rates_catalog)[0], 2)
        self.assertEqual(dashboard_api.model_token_rates("ZAI/GLM-5-20261201", rates_catalog)[0], 2)
        self.assertEqual(dashboard_api.model_token_rates("openai/glm-5-20261201", rates_catalog)[0], 1)
        mixed_catalog = {
            "models": {
                "openai/glm-5": {"input_cost_per_token": 1, "output_cost_per_token": 1},
                "ZAI/GLM-5": {"input_cost_per_token": 3, "output_cost_per_token": 3},
            },
            "fallback": {},
        }
        self.assertEqual(dashboard_api.model_price_key("zai/glm-5-20261201", mixed_catalog["models"]), "ZAI/GLM-5")
        self.assertEqual(dashboard_api.model_token_rates("zai/glm-5-20261201", mixed_catalog)[0], 3)
        del catalog["zai/glm-5.4"]
        catalog["zhipu/glm-5.4"] = None
        self.assertEqual(dashboard_api.model_price_key("GLM-5.4", catalog), "zhipu/glm-5.4")

    def test_free_model_rates_and_usage_missing_prices(self):
        pricing = {"models": {}, "fallback": {}, "source": "fixture", "url": "", "loaded_at": "now", "error": None}
        models = ("vendor/test:FREE", "openrouter/free")
        database = Unibase(self.cache_path.with_name("unibase.sqlite3"))
        database.register_source(DiscoveredSource(
            "source", "codex", "live", self.cache_path.parent, "live", "Live Codex",
            True, 1000, None, None, "ready",
        ))
        for index, model in enumerate((*models, "other-unknown")):
            if model in models:
                self.assertEqual(dashboard_api.model_token_rates_with_1h_cache(f" {model} ", pricing), (0.0,) * 5)
            event = {
                "provider": "codex", "event_key": str(index), "stream_key": "stream",
                "timestamp_utc": "2026-12-05T10:00:00Z", "occurred_at": 1796464800, "model": model,
                "semantics": "exact", "classification": "usage_update", "input_tokens": 100,
                "output_tokens": 10, "cache_read_input_tokens": 5,
            }
            if model in models:
                self.assertEqual(dashboard_api.token_cost_usd(event, pricing), (0.0, None))
            database.add_event("source", None, event, 1)
        database.rebuild_active_events()
        payload = dashboard_api.load_unibase_usage(database.path, "all", chart_range="all", pricing=pricing)
        self.assertEqual(payload["pricing"]["missing_models"], ["other-unknown"])
        self.assertEqual(payload["cost"]["estimated"], 0.0)
        self.assertEqual(payload["cost"]["unavailable"], 1)

        for key in ("models", "fallback"):
            override = {**pricing, key: {"openrouter/free": {"input_cost_per_token": 2e-6}}}
            self.assertEqual(dashboard_api.model_token_rates("openrouter/free", override)[0], 2e-6)

    def test_refresh_replaces_folded_lookup_without_changing_previous_catalog(self):
        self.fetch.side_effect = [
            response({"zai/glm-5.4": {"input_cost_per_token": 1}}),
            response({"Zhipu/GLM-5.4": {"input_cost_per_token": 2}}),
        ]
        original = dashboard_api.load_pricing()
        refreshed = dashboard_api.load_pricing(force=True)
        self.assertEqual(dashboard_api.model_token_rates("GLM-5.4", original)[0], 1)
        self.assertEqual(dashboard_api.model_token_rates("GLM-5.4", refreshed)[0], 2)

    def test_cache_write_hour_rate_uses_catalog_or_twice_input(self):
        price = {"input_cost_per_token": 2, "cache_creation_input_token_cost": 2.5}
        pricing = {"models": {"test": price}, "fallback": {}}
        event = {
            "model": "test", "input_tokens": 0, "output_tokens": 0,
            "cache_read_input_tokens": 0, "cache_creation_input_tokens": 5,
            "cache_write_1h_tokens": 3,
        }
        self.assertEqual(dashboard_api.token_cost_usd(event, pricing), (17, None))
        price["cache_creation_input_token_cost_above_1hr"] = 7
        self.assertEqual(dashboard_api.token_cost_usd(event, pricing), (26, None))
        price["cache_creation_input_token_cost_above_1hr"] = 0
        self.assertEqual(dashboard_api.token_cost_usd(event, pricing), (5, None))

    def test_loads_gzip_and_plain_json_with_the_pricing_request_headers(self):
        for encoding in ("GZip", ""):
            with self.subTest(encoding=encoding):
                dashboard_api.PRICING_CACHE.clear()
                self.fetch.reset_mock()
                self.fetch.return_value = response(encoding=encoding)

                pricing = dashboard_api.load_pricing()

                self.assertEqual(pricing["source"], "LiteLLM live")
                self.assertEqual(pricing["models"], MODELS)
                self.assertIsNone(pricing["error"])
                self.fetch.assert_called_once()
                request, = self.fetch.call_args.args
                headers = {name.lower(): value for name, value in request.header_items()}
                self.assertEqual(headers["accept-encoding"], "gzip")
                self.assertEqual(headers["user-agent"], "MeterMesh/2.4")
                self.assertEqual(self.fetch.call_args.kwargs["timeout"], 8.0)
                self.assertEqual(self.fetch.call_args.kwargs["timeout"], dashboard_api.PRICING_TIMEOUT_SECONDS)

    def test_corrupt_gzip_is_a_failed_refresh(self):
        stream = response()
        stream.headers["Content-Encoding"] = "gzip"
        self.fetch.return_value = stream

        pricing = dashboard_api.load_pricing()

        self.assertEqual(pricing["source"], "bundled fallback")
        self.assertEqual(pricing["error"], "BadGzipFile")

    def test_fallback_retries_and_recovers_30_seconds_after_failure(self):
        def fail_then_recover(*args, **kwargs):
            if self.fetch.call_count == 1:
                self.clock += 8
                raise TimeoutError
            return response()

        self.fetch.side_effect = fail_then_recover
        fallback = dashboard_api.load_pricing()
        self.assertEqual(fallback["source"], "bundled fallback")
        self.assertIs(fallback["models"], dashboard_api.FALLBACK_PRICING)
        self.assertEqual(fallback["error"], "TimeoutError")

        self.clock = 137.999
        self.assertIs(dashboard_api.load_pricing(), fallback)
        self.fetch.assert_called_once()

        self.clock = 138
        self.assertEqual(dashboard_api.load_pricing()["source"], "LiteLLM live")
        self.assertEqual(self.fetch.call_count, 2)

    def test_force_retries_pricing_during_the_fallback_cooldown(self):
        self.fetch.side_effect = [TimeoutError(), response()]
        fallback = dashboard_api.load_pricing(self.cache_path)
        self.assertEqual(fallback["source"], "bundled fallback")

        self.clock += 1
        self.assertIs(dashboard_api.load_pricing(self.cache_path), fallback)
        self.assertEqual(
            dashboard_api.load_pricing(self.cache_path, offline=True, force=True)["source"],
            "bundled fallback",
        )
        self.fetch.assert_called_once()

        live = dashboard_api.load_pricing(self.cache_path, force=True)
        self.assertEqual(live["source"], "LiteLLM live")
        self.assertNotEqual(live["catalog_version"], fallback["catalog_version"])
        self.assertEqual(self.fetch.call_count, 2)
        self.assertEqual(json.loads(self.cache_path.read_bytes())["models"], MODELS)

    def test_live_catalog_stays_fresh_for_600_seconds_after_fetch(self):
        def slow_fetch(*args, **kwargs):
            self.clock += 8
            return response()

        self.fetch.side_effect = slow_fetch
        live = dashboard_api.load_pricing()

        self.clock = 707.999
        self.assertIs(dashboard_api.load_pricing(), live)
        self.fetch.assert_called_once()

        self.clock = 708
        self.assertEqual(dashboard_api.load_pricing()["source"], "LiteLLM live")
        self.assertEqual(self.fetch.call_count, 2)

    def test_refresh_failures_keep_live_models_and_retry_after_30_seconds(self):
        self.fetch.side_effect = [response(), TimeoutError(), OSError(), response()]
        live = dashboard_api.load_pricing()
        self.cache_path.write_text(json.dumps({"models": {"old-model": {}}}), encoding="utf-8")

        self.clock = 700
        cached = dashboard_api.load_pricing(self.cache_path)
        self.assertEqual(cached["source"], "LiteLLM cached")
        self.assertIs(cached["models"], live["models"])
        self.assertEqual(cached["loaded_at"], live["loaded_at"])
        self.assertEqual(cached["error"], "TimeoutError")

        self.clock = 729.999
        self.assertIs(dashboard_api.load_pricing(), cached)
        self.assertEqual(self.fetch.call_count, 2)

        self.clock = 730
        still_cached = dashboard_api.load_pricing()
        self.assertEqual(still_cached["source"], "LiteLLM cached")
        self.assertIs(still_cached["models"], live["models"])
        self.assertEqual(still_cached["loaded_at"], live["loaded_at"])
        self.assertEqual(still_cached["error"], "OSError")

        self.clock = 760
        recovered = dashboard_api.load_pricing()
        self.assertEqual(recovered["source"], "LiteLLM live")
        self.assertIsNone(recovered["error"])

    def test_live_catalog_persists_to_disk_and_survives_a_cold_start(self):
        dashboard_api.PRICING_DISK_CACHE_PATH = self.cache_path.with_name("default-cache.json")
        self.cache_path.write_text(json.dumps({
            "url": dashboard_api.PRICING_URL,
            "loaded_at": "previous",
            "models": {"old-model": {}},
        }), encoding="utf-8")
        self.fetch.side_effect = [response(), TimeoutError()]

        live = dashboard_api.load_pricing(self.cache_path)
        self.assertEqual(json.loads(self.cache_path.read_text(encoding="utf-8")), {
            "loaded_at": live["loaded_at"], "url": dashboard_api.PRICING_URL, "models": MODELS,
        })
        self.assertEqual(list(self.cache_path.parent.iterdir()), [self.cache_path])

        dashboard_api.PRICING_CACHE.clear()
        cached = dashboard_api.load_pricing(self.cache_path)
        self.assertEqual(cached["source"], "LiteLLM cached")
        self.assertEqual(cached["models"], MODELS)
        self.assertEqual(cached["loaded_at"], live["loaded_at"])
        self.assertEqual(cached["error"], "TimeoutError")

    def test_disk_catalog_without_a_usable_timestamp_gets_a_fallback_timestamp(self):
        self.fetch.side_effect = TimeoutError
        for loaded_at in ([], "\ud800"):
            with self.subTest(loaded_at=loaded_at):
                dashboard_api.PRICING_CACHE.clear()
                self.cache_path.write_text(json.dumps({"loaded_at": loaded_at, "models": MODELS}), encoding="utf-8")

                pricing = dashboard_api.load_pricing(self.cache_path)

                self.assertEqual(pricing["source"], "LiteLLM cached")
                self.assertRegex(pricing["loaded_at"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

    def test_disk_catalog_from_a_different_url_uses_bundled_fallback(self):
        self.cache_path.write_text(json.dumps({"url": "https://example.com/models", "models": MODELS}), encoding="utf-8")
        self.fetch.side_effect = TimeoutError

        pricing = dashboard_api.load_pricing(self.cache_path)

        self.assertEqual(pricing["source"], "bundled fallback")
        self.assertIs(pricing["models"], dashboard_api.FALLBACK_PRICING)

    def test_invalid_live_catalogs_use_fallback_and_are_not_persisted(self):
        for models in INVALID_CATALOGS:
            with self.subTest(models=models):
                dashboard_api.PRICING_CACHE.clear()
                self.fetch.return_value = response(models)

                pricing = dashboard_api.load_pricing(self.cache_path)

                self.assertEqual(pricing["source"], "bundled fallback")
                self.assertEqual(pricing["error"], "ValueError")
                self.assertFalse(self.cache_path.exists())

    def test_corrupt_disk_cache_uses_fallback(self):
        contents = [b"not JSON", b"\xff", b"[]", b"{}"]
        contents.extend(json.dumps({"models": models}).encode("utf-8") for models in INVALID_CATALOGS)
        self.fetch.side_effect = TimeoutError
        for data in contents:
            with self.subTest(data=data):
                dashboard_api.PRICING_CACHE.clear()
                self.cache_path.write_bytes(data)

                pricing = dashboard_api.load_pricing(self.cache_path)

                self.assertEqual(pricing["source"], "bundled fallback")
                self.assertIs(pricing["models"], dashboard_api.FALLBACK_PRICING)
                self.assertEqual(pricing["error"], "TimeoutError")

    def test_unwritable_disk_cache_does_not_interrupt_live_pricing(self):
        previous = json.dumps({"url": dashboard_api.PRICING_URL, "models": {"previous": {}}})
        self.cache_path.write_text(previous, encoding="utf-8")
        self.fetch.return_value = response()

        def refuse_replace(temp_path, target):
            self.assertEqual(Path(temp_path).parent, self.cache_path.parent)
            self.assertEqual(json.loads(Path(temp_path).read_text(encoding="utf-8"))["models"], MODELS)
            self.assertEqual(target, self.cache_path)
            raise OSError(errno.EROFS, "Read-only file system")

        with patch.object(dashboard_api.os, "replace", side_effect=refuse_replace) as replace:
            pricing = dashboard_api.load_pricing(self.cache_path)
        replace.assert_called_once()
        self.assertEqual(pricing["source"], "LiteLLM live")
        self.assertEqual(self.cache_path.read_text(encoding="utf-8"), previous)
        self.assertEqual(list(self.cache_path.parent.iterdir()), [self.cache_path])

    def test_live_pricing_does_not_overwrite_an_unrelated_database_at_the_cache_path(self):
        Unibase(self.cache_path)
        original = self.cache_path.read_bytes()
        self.fetch.return_value = response()

        pricing = dashboard_api.load_pricing(self.cache_path)

        self.assertEqual(pricing["source"], "LiteLLM live")
        self.assertEqual(self.cache_path.read_bytes(), original)

    def test_first_cache_write_does_not_overwrite_a_database_that_appears_during_publication(self):
        read_cache = dashboard_api._read_pricing_disk_cache
        self.fetch.return_value = response()

        def create_database_after_cache_lookup(path):
            try:
                return read_cache(path)
            except FileNotFoundError:
                Unibase(path)
                raise

        with patch.object(dashboard_api, "_read_pricing_disk_cache", side_effect=create_database_after_cache_lookup):
            pricing = dashboard_api.load_pricing(self.cache_path)

        self.assertEqual(pricing["source"], "LiteLLM live")
        self.assertTrue(Unibase(self.cache_path, migrate=False).integrity_check())
        self.assertEqual(list(self.cache_path.parent.glob(".pricing-cache.json.*")), [])

    def test_concurrent_callers_share_one_network_refresh(self):
        first_request = threading.Event()
        second_caller = threading.Event()
        release_request = threading.Event()
        lock = threading.Lock()

        class ObservedLock:
            def __enter__(self):
                if lock.locked():
                    second_caller.set()
                lock.acquire()

            def __exit__(self, *exc):
                lock.release()

        def fetch(*args, **kwargs):
            if first_request.is_set():
                second_caller.set()
            else:
                first_request.set()
                if not release_request.wait(timeout=5):
                    raise TimeoutError("The test did not release the first fetch")
            return response()

        self.fetch.side_effect = fetch
        with patch.object(dashboard_api, "PRICING_CACHE_LOCK", ObservedLock(), create=True):
            with ThreadPoolExecutor(max_workers=2) as executor:
                first = executor.submit(dashboard_api.load_pricing)
                try:
                    self.assertTrue(first_request.wait(timeout=5))
                    second = executor.submit(dashboard_api.load_pricing)
                    self.assertTrue(second_caller.wait(timeout=5))
                finally:
                    release_request.set()
                first_result = first.result(timeout=5)
                second_result = second.result(timeout=5)

        self.fetch.assert_called_once()
        self.assertIs(first_result, second_result)
        self.assertEqual(first_result["source"], "LiteLLM live")

    def test_overlapping_pricing_refresh_posts_share_one_network_attempt(self):
        fetching = threading.Event()
        waiting_for_lock = threading.Event()
        release = threading.Event()
        lock = threading.Lock()

        class ObservedLock:
            def __enter__(self):
                if lock.locked():
                    waiting_for_lock.set()
                lock.acquire()

            def __exit__(self, *exc):
                lock.release()

        def fetch(*args, **kwargs):
            fetching.set()
            if not release.wait(timeout=5):
                raise TimeoutError("The test did not release the fetch")
            return response()

        def post():
            handler = object.__new__(dashboard_api.DashboardHandler)
            handler.path = "/api/pricing/refresh"
            handler.headers = {"Content-Type": "application/json", "Content-Length": "2"}
            handler.rfile = io.BytesIO(b"{}")
            replies = []
            handler.send_json = lambda status, payload: replies.append((status, payload))
            handler.send_error = lambda status: replies.append((status, None))
            handler.do_POST()
            return replies[0]

        self.fetch.side_effect = fetch
        with patch.object(dashboard_api, "PRICING_CACHE_LOCK", ObservedLock()):
            with ThreadPoolExecutor(max_workers=2) as executor:
                first = executor.submit(post)
                try:
                    self.assertTrue(fetching.wait(timeout=2), first.result() if first.done() else None)
                    second = executor.submit(post)
                    self.assertTrue(waiting_for_lock.wait(timeout=2))
                finally:
                    release.set()
                status, result = first.result(timeout=5)
                self.assertEqual(second.result(timeout=5), (status, result))

        self.fetch.assert_called_once()
        self.assertEqual(status, 200)
        self.assertEqual(result["source"], "LiteLLM live")
        self.assertIs(result["live"], True)

    def test_usage_cache_reports_each_failed_refresh(self):
        handler = self.usage_handler()
        filters = handler.filters_from_query("range=all&chart_range=all")
        self.fetch.side_effect = [response(), TimeoutError(), OSError()]

        live = dashboard_api.load_pricing()
        self.clock = 699
        self.assertEqual(handler.usage_payload(filters)["pricing"]["source"], "LiteLLM live")

        self.clock = 700
        dashboard_api.sync_historical_pricing_snapshots(handler.unibase_path, refresh_live=True)
        stale = handler.usage_payload(filters)["pricing"]
        self.assertEqual(stale["source"], "LiteLLM cached")
        self.assertEqual(stale["loaded_at"], live["loaded_at"])
        self.assertEqual(stale["error"], "TimeoutError")

        self.clock = 729.5
        self.assertEqual(handler.usage_payload(filters)["pricing"]["error"], "TimeoutError")
        # Prime a fresh usage response with the same source and timestamp as the next failed refresh.
        dashboard_api.USAGE_RESPONSE_CACHE.clear()
        self.assertEqual(handler.usage_payload(filters)["pricing"]["error"], "TimeoutError")

        self.clock = 730
        dashboard_api.sync_historical_pricing_snapshots(handler.unibase_path, refresh_live=True)
        still_stale = handler.usage_payload(filters)["pricing"]
        self.assertEqual(still_stale["source"], "LiteLLM cached")
        self.assertEqual(still_stale["loaded_at"], live["loaded_at"])
        self.assertEqual(still_stale["error"], "OSError")

    def test_startup_warms_pricing_and_background_recovery_persists_it(self):
        handler = self.usage_handler()
        filters = handler.filters_from_query("range=all&chart_range=all")
        self.fetch.side_effect = [TimeoutError(), response(), TimeoutError()]
        startup = Mock()

        class StartupHandler(dashboard_api.DashboardHandler):
            pass

        def warmup():
            startup.server.assert_called_once()
            self.assertEqual(dashboard_api.PRICING_DISK_CACHE_PATH, self.cache_path)
            startup.thread.call_args.kwargs["target"]()
            self.assertEqual(handler.usage_payload(filters)["pricing"]["source"], "bundled fallback")

        def serve():
            startup.thread.return_value.start.assert_called_once_with()
            self.clock = 130
            dashboard_api.sync_historical_pricing_snapshots(handler.unibase_path, refresh_live=True)
            self.assertEqual(handler.usage_payload(filters)["pricing"]["source"], "LiteLLM live")

        startup.thread.return_value.start.side_effect = warmup
        startup.server.return_value.serve_forever.side_effect = serve
        zcode_path = self.cache_path.with_name("custom-zcode.sqlite")
        cliproxy_path = self.cache_path.with_name("custom-cliproxy.db")
        with (
            patch.object(sys, "argv", [
                "dashboard_api.py", "--unibase-db", str(handler.unibase_path),
                "--zcode-db", str(zcode_path), "--cliproxy-db", str(cliproxy_path), "--port", "0",
            ]),
            patch.object(dashboard_api, "DashboardHandler", StartupHandler),
            patch.object(dashboard_api, "ThreadingHTTPServer", startup.server),
            patch.object(dashboard_api.threading, "Thread", startup.thread),
            patch.object(dashboard_api, "bootstrap_unibase") as bootstrap,
            patch.object(dashboard_api, "schedule_enabled_sources_refresh") as schedule_initial,
            patch.object(dashboard_api, "start_source_refresh_scheduler") as schedule_periodic,
        ):
            dashboard_api.main()

        self.assertEqual(StartupHandler.zcode_db_path, zcode_path)
        self.assertEqual(StartupHandler.cliproxy_db_path, cliproxy_path)
        for callback in (bootstrap, schedule_initial, schedule_periodic):
            self.assertEqual(callback.call_args.kwargs["zcode_live_db"], zcode_path)
            self.assertEqual(callback.call_args.kwargs["cliproxy_live_db"], cliproxy_path)
        self.assertEqual(startup.thread.call_args.kwargs["name"], "metermesh-historical-pricing")
        self.assertTrue(startup.thread.call_args.kwargs["daemon"])
        startup.server.return_value.serve_forever.assert_called_once_with()
        dashboard_api.PRICING_CACHE.clear()
        offline = dashboard_api.load_pricing()
        self.assertEqual(offline["source"], "LiteLLM cached")
        self.assertEqual(offline["models"], MODELS)

    def usage_handler(self):
        handler = object.__new__(dashboard_api.DashboardHandler)
        handler.unibase_path = self.cache_path.with_name("unibase.sqlite3")
        Unibase(handler.unibase_path)
        return handler
