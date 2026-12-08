import json
from pathlib import Path
import tempfile
import unittest

from codex_usage import scan_rollout_deduplicated_usage
from unibase import Unibase
from usage_history import save_windows


class QuotaHistoryTests(unittest.TestCase):
    def test_only_measured_numeric_windows_are_retained(self):
        limits = {
            "limit_id": "untrusted label", "plan_type": "private",
            "primary": {"used_percent": 32.5, "window_minutes": 300, "resets_at": 1800000000},
            "secondary": {"used_percent": True, "window_minutes": 10080, "resets_at": 1800000000},
        }
        line = json.dumps({"type": "event_msg", "timestamp": "2026-12-01T10:00:00Z",
                           "payload": {"type": "token_count", "rate_limits": limits}})
        def scan(scope):
            return scan_rollout_deduplicated_usage(Path("unused"), "a", "test",
                                                   lines=[line, line], quota_scope=scope)["quota_observations"]
        self.assertFalse(scan(None))
        rows = scan("source")
        self.assertEqual(len(rows), 1)
        self.assertNotIn("untrusted", str(rows))
        with tempfile.TemporaryDirectory() as tmp:
            db = Unibase(Path(tmp) / "usage.sqlite")
            with db.connect() as conn:
                save_windows(conn, rows)
                save_windows(conn, rows)
                result = conn.execute("select window_minutes, used_percent from quota_observations").fetchall()
                self.assertEqual(list(map(tuple, result)), [(300, 32.5)])
