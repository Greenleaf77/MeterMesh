"""Local evidence for historical request cost estimates."""

from __future__ import annotations

import datetime as dt
import math
import os
import sqlite3
from collections.abc import Callable
from typing import TYPE_CHECKING

from catalog_history import dated_rates, utc_stamp

if TYPE_CHECKING:
    from unibase import Unibase


TokenRates = tuple[float, float, float, float, float]
# Must stay <= host_snapshots.MAX_EVENT_COST_USD so frozen estimates never break host v1 export.
MAX_EVENT_COST_USD = 1_000_000.0


def parse_historical_pricing_override() -> bool | None:
    """Return explicit METERMESH_FREEZE_ESTIMATES env override, or None when unset/blank."""
    raw = os.environ.get("METERMESH_FREEZE_ESTIMATES")
    if raw is None:
        return None
    normalized = raw.strip().lower()
    if not normalized:
        return None
    return normalized in {"1", "true", "yes", "on"}
SCHEMA = """
create table if not exists estimate_tariffs (
    id integer primary key,
    model text not null,
    source text not null,
    observed_at text not null,
    input real not null,
    cache_read real not null,
    cache_write real not null,
    output real not null,
    cache_write_1h real not null,
    unique(model, source, input, cache_read, cache_write, output, cache_write_1h)
);
create table if not exists frozen_estimates (
    provider text not null,
    event_key text not null,
    payload_hash text not null,
    tariff_id integer not null references estimate_tariffs(id),
    cost_usd real not null,
    primary key(provider, event_key, payload_hash)
) without rowid;
create trigger if not exists restore_frozen_estimate
after insert on active_events when new.cost_usd is null
begin
    update active_events
    set cost_usd = frozen.cost_usd, cost_kind = 'estimated'
    from event_variants variant
    join frozen_estimates frozen using (provider, event_key, payload_hash)
    where variant.event_variant_id = new.event_variant_id
      and active_events.canonical_event_id = new.canonical_event_id
      and typeof(frozen.cost_usd) in ('integer', 'real')
      and frozen.cost_usd >= 0
      and frozen.cost_usd <= 1000000.0;
end;
create index if not exists active_events_unpriced
on active_events(canonical_event_id) where cost_usd is null;
"""

OBSERVATION_SCHEMA = """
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
create table if not exists quota_observations (
    scope text not null, pool text not null, observed_at integer not null, window_minutes integer not null,
    resets_at integer not null, used_percent real not null,
    primary key(scope, pool, observed_at, window_minutes, resets_at, used_percent)
) without rowid;
"""

_UNPRICED_EVENTS_SQL = """
select active.canonical_event_id, variant.provider, variant.event_key, variant.payload_hash,
       active.model, active.timestamp_utc, active.input_tokens, active.cache_read_tokens, active.cache_write_tokens,
       active.output_tokens, active.cache_write_1h_tokens, frozen.cost_usd as frozen_cost
from active_events active indexed by active_events_unpriced
join event_variants variant using (event_variant_id)
left join frozen_estimates frozen
  on frozen.provider = variant.provider and frozen.event_key = variant.event_key
 and frozen.payload_hash = variant.payload_hash
where active.cost_usd is null and active.canonical_event_id > ?
order by active.canonical_event_id
limit 1000
"""


def token_cost_from_rates(
    rates: TokenRates,
    input_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    output_tokens: int,
    cache_write_1h_tokens: int,
) -> float:
    input_rate, cache_read_rate, cache_write_rate, output_rate, cache_write_1h_rate = rates
    cache_write_tokens = max(cache_write_tokens, 0)
    cache_write_1h_tokens = min(max(cache_write_1h_tokens, 0), cache_write_tokens)
    return (
        input_tokens * input_rate
        + (cache_write_tokens - cache_write_1h_tokens) * cache_write_rate
        + cache_write_1h_tokens * cache_write_1h_rate
        + cache_read_tokens * cache_read_rate
        + output_tokens * output_rate
    )


def _valid_frozen_cost(cost: object) -> bool:
    return (
        isinstance(cost, (int, float))
        and not isinstance(cost, bool)
        and math.isfinite(cost)
        and 0 <= cost <= MAX_EVENT_COST_USD
    )


def freeze_estimates(
    database: Unibase,
    resolve_tariff: Callable[[str, str], tuple[TokenRates, str] | None],
    *, prefer_observations: bool = False,
) -> int:
    """Fill unpriced active events and return the number updated."""
    with database.source_transaction(), database.connect() as conn:
        updated = 0
        last_id = 0
        tariffs: dict[tuple[str, str], tuple[int, TokenRates] | None] = {}
        stored_tariffs: dict[tuple[str, tuple[TokenRates, str]], tuple[int, TokenRates] | None] = {}
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        while rows := conn.execute(_UNPRICED_EVENTS_SQL, (last_id,)).fetchall():
            last_id = rows[-1]["canonical_event_id"]
            ledger = {}
            amounts = []
            for row in rows:
                key = (row["provider"], row["event_key"], row["payload_hash"])
                cost = row["frozen_cost"]
                if cost is not None and not _valid_frozen_cost(cost):
                    continue
                if cost is None and key in ledger:
                    _, cost = ledger[key]
                if cost is None:
                    model = row["model"]
                    timestamp = row["timestamp_utc"]
                    day_key = (model, timestamp[:10])
                    observation = None
                    if prefer_observations:
                        one_hour = min(row["cache_write_1h_tokens"], row["cache_write_tokens"])
                        tokens = (row["input_tokens"], row["cache_read_tokens"], row["cache_write_tokens"] - one_hour,
                                  row["output_tokens"], one_hour)
                        observation = dated_rates(conn, model, utc_stamp(timestamp), tokens)
                    if observation is None and day_key in tariffs:
                        tariff = tariffs[day_key]
                    else:
                        resolved = (observation[1], observation[0]) if observation else resolve_tariff(model, timestamp)
                        tariff = None
                        if resolved is not None:
                            tariff_key = (model, resolved)
                            if tariff_key not in stored_tariffs:
                                stored_tariffs[tariff_key] = _store_tariff(conn, model, resolved, now)
                            tariff = stored_tariffs[tariff_key]
                        if observation is None:
                            tariffs[day_key] = tariff
                    if tariff is None:
                        continue
                    tariff_id, rates = tariff
                    cost = token_cost_from_rates(
                        rates, row["input_tokens"], row["cache_read_tokens"], row["cache_write_tokens"],
                        row["output_tokens"], row["cache_write_1h_tokens"],
                    )
                    if not _valid_frozen_cost(cost):
                        continue
                    ledger[key] = tariff_id, cost
                amounts.append((cost, row["canonical_event_id"]))

            conn.executemany(
                """
                insert into frozen_estimates(provider, event_key, payload_hash, tariff_id, cost_usd)
                values (?, ?, ?, ?, ?) on conflict do nothing
                """,
                ((*key, *value) for key, value in ledger.items()),
            )
            updated += conn.executemany(
                "update active_events set cost_usd = ?, cost_kind = 'estimated' "
                "where canonical_event_id = ? and cost_usd is null",
                amounts,
            ).rowcount

        if updated:
            conn.execute(
                "update app_settings set generation = generation + 1, updated_at = ? where id = 1",
                (now,),
            )
        return updated


def _store_tariff(
    conn: sqlite3.Connection, model: str, tariff: tuple[TokenRates, str] | None, observed_at: str,
) -> tuple[int, TokenRates] | None:
    if tariff is None:
        return None
    rates, source = tariff
    if any(not math.isfinite(rate) or rate < 0 for rate in rates):
        return None
    conn.execute(
        """
        insert into estimate_tariffs(model, source, observed_at, input, cache_read, cache_write, output, cache_write_1h)
        values (?, ?, ?, ?, ?, ?, ?, ?) on conflict do nothing
        """,
        (model, source, observed_at, *rates),
    )
    tariff_id, = conn.execute(
        """
        select id from estimate_tariffs where model = ? and source = ?
          and (input, cache_read, cache_write, output, cache_write_1h) = (?, ?, ?, ?, ?)
        """,
        (model, source, *rates),
    ).fetchone()
    return tariff_id, rates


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
