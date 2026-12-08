"""Private, append-only evidence for request estimates and measured quota windows."""
from __future__ import annotations

import datetime as dt
import math
import sqlite3
from catalog_history import dated_rates

SCHEMA = """
create table if not exists price_history (
    model text not null, source text not null, basis text not null, first_seen_at text not null,
    last_confirmed_at text, obsolete_at text, input real, cache_read real,
    cache_write real, output real, cache_write_1h real,
    primary key(model,source,basis,first_seen_at)
) without rowid;
create table if not exists price_catalog_polls(observed_at text primary key) without rowid;
create table if not exists quota_polls (
    scope text not null, observed_ms integer not null, status text not null, reset_credits integer,
    primary key(scope,observed_ms)
) without rowid;
create table if not exists quota_poll_windows (
    scope text not null, observed_ms integer not null, pool text not null, slot text not null,
    window_minutes integer, resets_at integer, used_percent real not null,
    primary key(scope,observed_ms,pool,slot),
    foreign key(scope,observed_ms) references quota_polls(scope,observed_ms)
) without rowid;
create index if not exists quota_window_series on quota_poll_windows(scope,pool,slot,observed_ms);
create table if not exists quota_usage_drops (
    scope text not null, pool text not null, slot text not null, previous_ms integer not null,
    observed_ms integer not null, previous_percent real not null, used_percent real not null,
    previous_resets_at integer, resets_at integer,
    primary key(scope,pool,slot,observed_ms)
) without rowid;
create table if not exists estimate_tariffs (
    id integer primary key, model text not null, source text not null, observed_at text not null,
    input real not null, cache_read real not null, cache_write real not null,
    output real not null, cache_write_1h real not null,
    unique(model, source, input, cache_read, cache_write, output, cache_write_1h)
);
create table if not exists frozen_estimates (
    provider text not null, event_key text not null, payload_hash text not null,
    tariff_id integer not null references estimate_tariffs(id), cost_usd real not null,
    primary key(provider, event_key, payload_hash)
) without rowid;
create trigger if not exists restore_frozen_estimate after insert on active_events
when new.cost_usd is null begin
    update active_events set cost_usd=f.cost_usd, cost_kind='estimated'
    from event_variants v join frozen_estimates f using(provider,event_key,payload_hash)
    where v.event_variant_id=new.event_variant_id and active_events.canonical_event_id=new.canonical_event_id;
end;
create index if not exists active_events_unpriced on active_events(canonical_event_id) where cost_usd is null;
create table if not exists quota_observations (
    scope text not null, pool text not null, observed_at integer not null, window_minutes integer not null,
    resets_at integer not null, used_percent real not null,
    primary key(scope, pool, observed_at, window_minutes, resets_at, used_percent)
) without rowid;
"""

# Standard USD per million tokens before these published price changes.
# https://developers.openai.com/api/docs/changelog (July 30 and August 21, 2026).
# Codex reports cache reads, with no cache-write tokens.
HISTORICAL = {
    "gpt-5.6-terra": ("2026-07-30", (2.5, .25, 3.125, 15, 5)),
    "gpt-5.6-luna": ("2026-07-30", (1, .1, 1.25, 6, 2)),
    "gpt-5.6-sol": ("2026-08-21", (5, .5, 6.25, 30, 10)),
}


def freeze_estimates(conn, resolve_rates, catalog_source, *, use_price_history=False, resolve_key=None):
    """Run in the existing source transaction. Only fill previously unpriced rows."""
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    tariffs = {}
    last_id = -1
    while True:
        rows = conn.execute(
            """select a.*, v.payload_hash from active_events a
               join event_variants v using(event_variant_id)
               where a.cost_usd is null and a.canonical_event_id > ?
               order by a.canonical_event_id limit 1000""", (last_id,)
        ).fetchall()
        if not rows:
            return
        ledger, amounts = [], []
        for row in rows:
            last_id = row["canonical_event_id"]
            model = row["model"]
            historical = HISTORICAL.get(model) if row["provider"] == "codex" else None
            before_change = historical and row["timestamp_utc"][:10] < historical[0]
            one_hour = min(max(row["cache_write_1h_tokens"], 0), row["cache_write_tokens"])
            tokens = (row["input_tokens"], row["cache_read_tokens"], row["cache_write_tokens"] - one_hour,
                      row["output_tokens"], one_hour)
            dated = None
            if use_price_history:
                stamp = dt.datetime.fromtimestamp(row["occurred_at"], dt.timezone.utc).isoformat(timespec="microseconds")
                dated = dated_rates(conn, model, stamp, tokens)
                if dated is None and resolve_key:
                    alternate = resolve_key(model)
                    if alternate and alternate != model:
                        dated = dated_rates(conn, alternate, stamp, tokens)
            key = model, bool(before_change), dated
            if key not in tariffs:
                if dated is not None:
                    source, rates = dated
                elif before_change:
                    rates = tuple(n / 1e6 for n in historical[1])
                    source = f"OpenAI changelog {historical[0]}"
                elif use_price_history:
                    tariffs[key] = None
                    continue
                else:
                    rates, source = resolve_rates(model), catalog_source(model)
                if rates is None or any(not math.isfinite(v) or v < 0 for v in rates):
                    tariffs[key] = None
                else:
                    conn.execute(
                        """insert into estimate_tariffs(model,source,observed_at,input,cache_read,cache_write,output,cache_write_1h)
                           values (?,?,?,?,?,?,?,?) on conflict do nothing""", (model, source, now, *rates))
                    tariff_id, = conn.execute(
                        """select id from estimate_tariffs where model=? and source=? and
                           (input,cache_read,cache_write,output,cache_write_1h)=(?,?,?,?,?)""",
                        (model, source, *rates)).fetchone()
                    tariffs[key] = tariff_id, rates
            if tariffs[key] is None:
                continue
            tariff_id, rates = tariffs[key]
            cost = math.fsum(t * rate for t, rate in zip(tokens, rates))
            ledger.append((row["provider"], row["event_key"], row["payload_hash"], tariff_id, cost))
            amounts.append((cost, last_id))
        conn.executemany("insert into frozen_estimates values (?,?,?,?,?)", ledger)
        conn.executemany("update active_events set cost_usd=?,cost_kind='estimated' where canonical_event_id=?", amounts)


def observed_windows(limits, timestamp, scope, pool):
    if not isinstance(limits, dict):
        return
    for name in ("primary", "secondary"):
        window = limits.get(name)
        if not isinstance(window, dict):
            continue
        minutes, reset, used = (window.get(k) for k in ("window_minutes", "resets_at", "used_percent"))
        if (type(minutes) is int and 0 < minutes <= 525600 and type(reset) is int
                and 0 < reset < 4102444800 and type(used) in (float, int) and 0 <= used <= 100):
            yield scope, pool, timestamp, minutes, reset, used


def save_windows(conn: sqlite3.Connection, rows):
    conn.executemany("insert or ignore into quota_observations values (?,?,?,?,?,?)", rows)
