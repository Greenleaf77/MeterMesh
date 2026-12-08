"""Dated USD-per-token observations of model tariffs."""
import csv
import datetime as dt
import math
from pathlib import Path


RATE_FIELDS = ("input", "cache_read", "cache_write", "output", "cache_write_1h")
CATALOG_FIELDS = ("input_cost_per_token", "cache_read_input_token_cost", "cache_creation_input_token_cost",
                  "output_cost_per_token", "cache_creation_input_token_cost_above_1hr")
CSV_FIELDS = ("model", "source", "basis", "first_seen_at", "last_confirmed_at", "obsolete_at",
              *(f"{name}_usd_per_million" for name in RATE_FIELDS))


def utc_stamp(value):
    instant = dt.datetime.fromisoformat(value)
    if instant.tzinfo is None:
        raise ValueError("A tariff observation requires a timezone")
    return instant.astimezone(dt.timezone.utc).isoformat(timespec="microseconds")


def import_prices(conn, path):
    with Path(path).open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        if tuple(reader.fieldnames or ()) != CSV_FIELDS:
            raise ValueError("Unexpected tariff history columns")
        for row in reader:
            model, source, basis = (row[k] for k in CSV_FIELDS[:3])
            if not all(isinstance(s, str) and 0 < len(s) <= 256 for s in (model, source, basis)):
                raise ValueError("Invalid tariff label")
            first, last, end = (utc_stamp(row[k]) if row[k] else None for k in CSV_FIELDS[3:6])
            if not first or any(t < first for t in (last, end) if t):
                raise ValueError("Invalid tariff observation interval")
            rates = tuple(float(row[k]) / 1e6 if row[k] else None for k in CSV_FIELDS[6:])
            if all(r is None for r in rates) or any(r < 0 or not math.isfinite(r) for r in rates if r is not None):
                raise ValueError("Invalid unit prices")
            existing = conn.execute("""select input,cache_read,cache_write,output,cache_write_1h from price_history
                where model=? and source=? and basis=? and first_seen_at=?""", (model, source, basis, first)).fetchone()
            if existing is not None and tuple(existing) != rates:
                raise ValueError("Conflicting dated tariff observation")
            conn.execute("""insert into price_history values (?,?,?,?,?,?,?,?,?,?,?)
                on conflict(model,source,basis,first_seen_at) do update set
                last_confirmed_at=nullif(max(coalesce(price_history.last_confirmed_at,''),coalesce(excluded.last_confirmed_at,'')),''),
                obsolete_at=coalesce(price_history.obsolete_at,excluded.obsolete_at)""",
                         (model, source, basis, first, last, end, *rates))


def observe_catalog(conn, pricing):
    stamp = pricing.get("observed_at")
    if pricing.get("source") != "LiteLLM live" or pricing.get("error") or not stamp:
        return
    stamp = utc_stamp(stamp)
    if not conn.execute("""insert into price_catalog_polls select ? where not exists
                        (select 1 from price_catalog_polls where observed_at>=?)""", (stamp, stamp)).rowcount:
        return
    quoted = set()
    for model, record in pricing["models"].items():
        if not isinstance(record, dict) or not any(k in record for k in ("input_cost_per_token", "output_cost_per_token")):
            continue
        rates = tuple(record.get(field) for field in CATALOG_FIELDS)
        if all(n is None for n in rates) or any(type(n) not in (int,float) or not math.isfinite(n) or n < 0
                                               for n in rates if n is not None):
            continue
        quoted.add(model)
        previous = conn.execute("""select first_seen_at,obsolete_at,input,cache_read,cache_write,output,cache_write_1h
            from price_history where model=? and source='LiteLLM live' and basis='catalog'
            order by first_seen_at desc limit 1""", (model,)).fetchone()
        if previous is not None and previous[0] >= stamp:
            continue
        if previous is not None and previous[1] is None:
            same = tuple(previous[2:]) == tuple(rates)
            field = "last_confirmed_at" if same else "obsolete_at"
            conn.execute(f"""update price_history set {field}=? where model=? and source='LiteLLM live'
                         and basis='catalog' and first_seen_at=?""", (stamp, model, previous[0]))
            if same:
                continue
        conn.execute("""insert into price_history values (?,'LiteLLM live','catalog',?,?,null,?,?,?,?,?)""",
                     (model, stamp, stamp, *rates))
    missing = [row[0] for row in conn.execute("""select model from price_history where
               source='LiteLLM live' and basis='catalog' and obsolete_at is null and first_seen_at<?""", (stamp,))
               if row[0] not in quoted]
    conn.executemany("""update price_history set obsolete_at=? where model=? and
                     source='LiteLLM live' and basis='catalog' and obsolete_at is null and first_seen_at<?""",
                     ((stamp, model, stamp) for model in missing))


def dated_rates(conn, model, observed_at, tokens):
    row = conn.execute("""select first_seen_at,obsolete_at,input,cache_read,cache_write,output,cache_write_1h
        from price_history where model=? and source='LiteLLM live' and first_seen_at<=?
        order by first_seen_at desc,basis='catalog' desc limit 1""", (model, observed_at)).fetchone()
    if row is None or (row[1] is not None and row[1] <= observed_at):
        return None
    rates = row[2:]
    if any(rate is None and count for rate, count in zip(rates, tokens, strict=True)):
        return None
    source = "LiteLLM observed " + row[0]
    if None in rates:
        source += " (unquoted buckets unused)"
    return source, tuple(rate or 0 for rate in rates)
