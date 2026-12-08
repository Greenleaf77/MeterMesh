#!/usr/bin/env python3
"""Build MeterMesh's compact historical seed from dated LiteLLM catalogs."""

from __future__ import annotations

import argparse
import calendar
import datetime as dt
import json
import os
import sys
import tempfile
from pathlib import Path
from urllib.error import URLError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dashboard_api import _token_rates_from_price, fetch_litellm_pricing_snapshot


def snapshot_days(start: dt.date, until: dt.date, checkpoints: list[dt.date]) -> list[dt.date]:
    days = {start, until, *checkpoints}
    month = start.replace(day=1)
    while month <= until:
        end = month.replace(day=calendar.monthrange(month.year, month.month)[1])
        days.add(end)
        month = end + dt.timedelta(days=1)
    return sorted(day for day in days if start <= day <= until)


def _fetch_with_retry(day: dt.date) -> tuple[str, dict]:
    try:
        return fetch_litellm_pricing_snapshot(day)
    except URLError as error:
        if not isinstance(error.reason, TimeoutError):
            raise
    except TimeoutError:
        pass
    return fetch_litellm_pricing_snapshot(day)


def build_seed(days: list[dt.date]) -> dict:
    last_known = {}
    history = {}
    for day in days:
        sha, catalog = _fetch_with_retry(day)
        print(f"{day.isoformat()} {sha[:12]} ({len(catalog)} models)", file=sys.stderr)
        for model, price in catalog.items():
            rates = _token_rates_from_price(price)
            previous = last_known.get(model)
            if previous is not None:
                previous_rates, previous_commit = previous
                if previous_rates == rates:
                    continue
                history.setdefault(model, []).append({
                    "until": day.isoformat(), "commit": previous_commit, "rates": previous_rates,
                })
            last_known[model] = (rates, sha[:12])

    for model in last_known.keys() - catalog.keys():
        rates, commit = last_known[model]
        history.setdefault(model, []).append({"until": None, "commit": commit, "rates": rates})

    return {
        "format_version": 1,
        "source": "BerriAI/litellm",
        "covered_through": days[-1].isoformat(),
        "latest_commit": sha[:12],
        "snapshot_dates": [day.isoformat() for day in days],
        "models": dict(sorted(history.items())),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--since", type=dt.date.fromisoformat, default=dt.date(2025, 12, 31))
    parser.add_argument("--until", type=dt.date.fromisoformat, default=dt.datetime.now(dt.timezone.utc).date())
    parser.add_argument("--checkpoint", type=dt.date.fromisoformat, action="append", default=[])
    parser.add_argument("--output", type=Path, default=ROOT / "pricing_history_seed.json")
    args = parser.parse_args()
    if args.since > args.until:
        parser.error("--since must be on or before --until")

    temp_path = None
    try:
        # Preserve prior intra-month checkpoints when extending an existing seed.
        checkpoints = args.checkpoint
        if args.output.is_file():
            existing = json.loads(args.output.read_text(encoding="utf-8"))
            checkpoints += [dt.date.fromisoformat(day) for day in existing["snapshot_dates"]]
        seed = build_seed(snapshot_days(args.since, args.until, checkpoints))
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=args.output.parent, prefix=".pricing-seed.", delete=False,
        ) as output:
            temp_path = Path(output.name)
            json.dump(seed, output, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            output.write("\n")
        temp_path.chmod(0o644)
        os.replace(temp_path, args.output)
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"Could not build LiteLLM seed: {error}\n")
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
