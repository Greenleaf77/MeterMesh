"""Local evidence for historical request cost estimates."""

from __future__ import annotations

import datetime as dt
import math
import os
import sqlite3
from collections.abc import Callable
from typing import TYPE_CHECKING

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
                    if day_key not in tariffs:
                        resolved = resolve_tariff(model, timestamp)
                        if resolved is None:
                            tariffs[day_key] = None
                        else:
                            tariff_key = (model, resolved)
                            if tariff_key not in stored_tariffs:
                                stored_tariffs[tariff_key] = _store_tariff(conn, model, resolved, now)
                            tariffs[day_key] = stored_tariffs[tariff_key]
                    tariff = tariffs[day_key]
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
