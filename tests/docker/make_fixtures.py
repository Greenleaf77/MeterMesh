#!/usr/bin/env python3
"""Generate the binary Docker smoke-test fixtures that cannot be committed.

state_5.sqlite stores host-ABSOLUTE rollout paths, so it only becomes valid once
we know where this repo is checked out. Committing a pre-baked copy would bake in
somebody else's absolute path. The OpenCode, ZCode, and CLIProxy databases are
generated here to keep binary fixtures out of git.

Usage: make_fixtures.py <fixtures-home>
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

# Kept in sync with tests/docker/smoke.sh, which asserts on these exact strings.
SESSIONS_ROLLOUT = (
    ".codex/sessions/2026/01/01/"
    "rollout-2026-01-01T00-00-00-11111111-1111-4111-8111-111111111111.jsonl"
)
# Deliberately outside <home>/.codex/sessions/. codex_usage.codex_usage_files()
# only globs root/sessions/**, so this rollout is reachable ONLY by resolving the
# absolute rollout_path held in state_5.sqlite -- which is exactly what the
# same-path bind mount exists to make work.
ARCHIVE_ROLLOUT = (
    ".codex/archive/sessions/"
    "rollout-2026-01-02T00-00-00-22222222-2222-4222-8222-222222222222.jsonl"
)

# The ordinary rollout has no historical model, so it uses the state-db model.
# The archived rollout has a historical model that takes precedence.
STATE_MODEL = "smoke-codex-state-model"


def write_codex_state(home: Path) -> Path:
    state_path = home / ".codex" / "state_5.sqlite"
    state_path.unlink(missing_ok=True)
    rows = [
        ("thread-sessions", str(home / SESSIONS_ROLLOUT), STATE_MODEL),
        ("thread-archive", str(home / ARCHIVE_ROLLOUT), STATE_MODEL),
    ]
    for _, rollout_path, _ in rows:
        if not Path(rollout_path).is_file():
            raise SystemExit(f"fixture rollout missing: {rollout_path}")
    with closing(sqlite3.connect(state_path)) as conn, conn:
        conn.execute("create table threads (id text primary key, rollout_path text, model text)")
        conn.executemany("insert into threads values (?, ?, ?)", rows)
    return state_path


def write_usage_db(db_path: Path, provider: str, input_tokens: int, output_tokens: int) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.unlink(missing_ok=True)
    # Both providers support the OpenCode-compatible message schema.
    timestamp = 1767398400000
    session_id = f"smoke-{provider}-session"
    data = {
        "role": "assistant",
        "providerID": "smoke-provider",
        "modelID": f"smoke-{provider}-model",
        "time": {"created": timestamp, "completed": timestamp + 5000},
        "tokens": {
            "input": input_tokens, "output": output_tokens, "reasoning": 0,
            "cache": {"read": 0, "write": 0},
        },
        "cost": 0.5,
    }
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("create table session (id text primary key, time_created integer)")
        conn.execute(
            "create table message ("
            "id text primary key, session_id text, time_created integer,"
            " time_updated integer, data text)"
        )
        conn.execute("insert into session values (?, ?)", (session_id, timestamp))
        conn.execute(
            "insert into message values (?, ?, ?, ?, ?)",
            (f"smoke-{provider}-message", session_id, timestamp, timestamp, json.dumps(data)),
        )
    return db_path


def write_cliproxy_db(db_path: Path) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=db_path.parent) as workdir:
        writer_db = Path(workdir) / db_path.name
        with closing(sqlite3.connect(writer_db)) as conn:
            conn.execute("pragma journal_mode = wal")
            conn.execute("pragma wal_autocheckpoint = 0")
            conn.execute(
                "create table usage_events (id integer primary key, timestamp text, model text,"
                " provider text, input_tokens integer, output_tokens integer)"
            )
            conn.execute("pragma wal_checkpoint(truncate)").fetchone()
            with conn:
                conn.execute(
                    "insert into usage_events values (?, ?, ?, ?, ?, ?)",
                    (1, "2026-01-03T00:00:00Z", "smoke-cliproxy-wal-model", "openrouter", 8001, 8002),
                )
            # Copy the idle writer's files before close checkpoints and removes the sidecars.
            for suffix in ("", "-wal", "-shm"):
                source = writer_db.with_name(writer_db.name + suffix)
                target = db_path.with_name(db_path.name + suffix)
                shutil.copyfile(source, target)
    return db_path


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit(f"usage: {sys.argv[0]} <fixtures-home>")
    # Preserve the exact host path used as the container mount target. Resolving
    # macOS /var to /private/var would write state paths that do not exist in the
    # container even though both names refer to the same host directory.
    home = Path(sys.argv[1]).absolute()
    if not home.is_dir():
        raise SystemExit(f"fixtures home does not exist: {home}")
    print(f"generated {write_codex_state(home)}")
    print(f"generated {write_usage_db(home / '.local/share/opencode/opencode.db', 'opencode', 5001, 5002)}")
    print(f"generated {write_usage_db(home / '.zcode/cli/db/db.sqlite', 'zcode', 6001, 6002)}")
    print(f"generated {write_cliproxy_db(home / '.cliproxy/app.db')}")


if __name__ == "__main__":
    main()
