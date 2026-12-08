import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import dashboard_api
import host_snapshots
import unibase
from test_codex_usage import session_meta, token, usage, write_rows, write_state


class LocalCodexArchiveTests(unittest.TestCase):
    def test_snapshot_survives_removal_and_live_data_wins_on_restore(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "HOME": tmp, "METERMESH_LOCAL_CODEX_ARCHIVE": "1", "METERMESH_FREEZE_ESTIMATES": "1",
        }):
            root = Path(tmp)
            db_path = root / "index" / "unibase.sqlite3"
            db_path.parent.mkdir()
            rates = {"input_cost_per_token": 2e-6, "cache_read_input_token_cost": 2e-7, "output_cost_per_token": 1e-5}
            (db_path.parent / "pricing-cache.json").write_text(json.dumps({
                "url": dashboard_api.PRICING_URL, "loaded_at": "2026-07-16T00:00:00Z",
                "models": {model: rates for model in ("gpt-5.5", "gpt-6.2-sol")},
            }))
            codex_root = root / ".codex"
            state = codex_root / "state_5.sqlite"
            write_state(state, [])
            rollout = codex_root / "sessions" / "rollout-local.jsonl"
            def write_rollout(model):
                write_rows(rollout, [session_meta("session", model),
                                     token("2026-07-16T12:00:00Z", usage(101, cached=10, output=7))])
            def refresh():
                dashboard_api.refresh_enabled_sources(
                    db_path, root / "oc" / "db.sqlite", codex_root=codex_root, codex_state_db=state,
                    claude_projects_path=root / "claude" / "projects", antigravity_root=root / "agy",
                    zcode_live_db=root / "zc" / "db.sqlite", cliproxy_live_db=root / "cp" / "db.sqlite",
                    host_id="archive-test", host_name="Local test",
                )
            def read_snapshot():
                path = db_path.parent / "snapshots" / "archive-test.mm.sqlite"
                self.assertEqual(host_snapshots.validate_snapshot_file(path)["event_count"], 1)
                with sqlite3.connect(path) as conn:
                    return conn.execute("select event_key,model,input_tokens,cache_read_tokens,cost_usd from active_events").fetchone()

            write_rollout("gpt-5.5")
            refresh()
            first = read_snapshot()
            self.assertEqual(first[1:4], ("gpt-5.5", 91, 10))
            self.assertGreater(first[4], 0)
            rollout.unlink()
            refresh()
            self.assertEqual(read_snapshot(), first)
            db = unibase.Unibase(db_path)
            source_id = db.sources("codex")[0]["source_id"]
            self.assertFalse(db.source_file_keys(source_id))
            self.assertEqual(db.active_event_count("codex"), 1)
            write_rollout("gpt-6.2-sol")
            refresh()
            restored = read_snapshot()
            self.assertEqual(restored[0], first[0])
            self.assertEqual(restored[1], "gpt-6.2-sol")
            rollout.unlink()
            refresh()
            self.assertEqual(read_snapshot(), restored)
            operation = db.create_operation("reset")
            dashboard_api.reset_worker(db_path, operation, root / "oc" / "db.sqlite", state,
                                       zcode_live_db=root / "zc" / "db.sqlite",
                                       cliproxy_live_db=root / "cp" / "db.sqlite")
            self.assertEqual(db.operation_status(operation)["operation"]["state"], "succeeded")
            self.assertEqual(db.active_event_count("codex"), 1)
            with db.connect(readonly=True) as conn:
                self.assertEqual(conn.execute("select cost_usd from active_events").fetchone()[0], restored[4])
