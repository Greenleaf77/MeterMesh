import asyncio
import datetime as dt
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from account_limits import read_account_limits, save_account_poll
from catalog_history import dated_rates, import_prices, observe_catalog
from database_snapshots import save_database_snapshot
from unibase import Unibase


class MeterHistoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = Unibase(self.root / "meter.sqlite3")

    def test_return_to_old_price_and_idempotent_dated_import(self):
        path = Path(__file__).resolve().parents[1] / "docs" / "observed-model-rates.csv"
        with self.db.connect() as conn:
            import_prices(conn, path)
            import_prices(conn, path)
            count = conn.execute("select count(*) from price_history").fetchone()[0]
            self.assertEqual(count, 16)
            for day, cost in enumerate((1, 1, 2, 1), 1):
                obs = f"2026-07-0{day}T08:00:00+00:00"
                p = {"source": "LiteLLM live", "observed_at": obs, "models": {
                    "test-model": {"input_cost_per_token": cost / 1e6, "output_cost_per_token": 2e-6}},
                    "fallback": {}}
                observe_catalog(conn, p)
                observe_catalog(conn, p)
                observe_catalog(conn, {**p, "source": "LiteLLM cached"})
            self.assertEqual(conn.execute("select count(*) from price_history where model='test-model'").fetchone()[0], 3)
            for day, expected in ((2, 1e-6), (3, 2e-6), (4, 1e-6)):
                result = dated_rates(conn, "test-model", f"2026-07-0{day}T09:00:00.000000+00:00", (1,0,0,1,0))
                self.assertEqual(result[1][0], expected)
            self.assertIsNone(dated_rates(conn, "test-model", "2026-01-01", (1,0,0,0,0)))
            observe_catalog(conn, {**p, "observed_at": "2026-07-05T08:00:00Z", "models": {}})
            self.assertIsNone(dated_rates(conn, "test-model", "2026-07-05T09:00:00", (1,0,0,0,0)))
            observe_catalog(conn, {**p, "observed_at": "2026-07-06T08:00:00Z"})
            self.assertEqual(dated_rates(conn, "test-model", "2026-07-06T09:00:00", (1,0,0,0,0))[1][0], 1e-6)

    def test_normal_cli_handshake_and_protected_account_data(self):
        fake = self.root / "codex.py"
        fake.write_text("""import json,sys
def get(): return json.loads(sys.stdin.readline())
assert get()['method']=='initialize'
print(json.dumps({'id':1,'result':{}}),flush=True)
assert get()['method']=='initialized'
assert get()['method']=='account/rateLimits/read'
print(json.dumps({'id':2,'result':{'rateLimits':{'limitId':'codex','primary':{'usedPercent':80,'windowDurationMins':300,'resetsAt':1900000000}},'rateLimitResetCredits':{'availableCount':2,'credits':[{'id':'private-credit'}]}}}),flush=True)
""")
        create = asyncio.create_subprocess_exec
        async def launch(*args, **kwargs):
            self.assertEqual(args, ("codex", "app-server", "--listen", "stdio://"))
            return await create(sys.executable, str(fake), **kwargs)
        with patch("account_limits.asyncio.create_subprocess_exec", launch):
            sample = asyncio.run(read_account_limits())
        with self.db.connect() as conn:
            save_account_poll(conn, "test", 1000, sample)
            sample["rateLimits"]["primary"]["usedPercent"] = 4
            save_account_poll(conn, "test", 2000, sample)
            save_account_poll(conn, "test", 3000, None, "timeout")
            self.assertEqual([tuple(r) for r in conn.execute(
                "select status,reset_credits from quota_polls order by observed_ms")],
                [("ok",2),("ok",2),("timeout",None)])
            self.assertEqual(tuple(conn.execute("select previous_percent,used_percent from quota_usage_drops").fetchone()),(80,4))
            self.assertNotIn("private-credit", "\n".join(conn.iterdump()))

    def test_daily_db_snapshot_restores_quota_and_price_evidence(self):
        with self.db.connect() as conn:
            save_account_poll(conn, "test", 1000, None, "timeout")
            import_prices(conn, Path(__file__).resolve().parents[1] / "docs" / "observed-model-rates.csv")
        first = save_database_snapshot(self.db, dt.date(2026, 8, 1))
        self.assertEqual(first, save_database_snapshot(self.db, dt.date(2026, 8, 1)))
        with sqlite3.connect(first) as copy:
            self.assertEqual(copy.execute("select count(*) from price_history").fetchone()[0], 16)
            self.assertEqual(copy.execute("select status from quota_polls").fetchone()[0], "timeout")
        second = save_database_snapshot(self.db, dt.date(2026, 8, 2))
        third = save_database_snapshot(self.db, dt.date(2026, 8, 3))
        self.assertEqual(sorted(third.parent.iterdir()), [second, third])
        self.assertEqual(third.stat().st_mode & 0o777, 0o600)
