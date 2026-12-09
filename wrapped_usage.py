"""Read-only annual usage aggregates for the MeterMesh Wrapped story."""

from __future__ import annotations

import datetime as dt
import threading
from bisect import bisect_left
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dashboard_api import (
    ACTIVITY_IDLE_TIMEOUT_SECONDS,
    PROVIDER_LABELS,
    _event_tariff_lookup,
    _historical_pricing_setting,
    _stored_event_cost_sql,
    _usage_pricing_day_sql,
    _usage_where,
    load_monthly_pricing,
    load_pricing,
    load_pricing_history_seed,
    model_token_rates_with_1h_cache,
    normalize_provider,
    resolve_timezone,
)
from host_snapshots import open_federated_connection
from unibase import PROVIDERS, Unibase, load_non_working_weekdays
from usage_history import token_cost_from_rates


MONTHS = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
CHRONOTYPES = (
    *("Night Owl",) * 5, *("Early Bird",) * 4, *("Morning Builder",) * 4,
    *("Afternoon Grinder",) * 5, *("Evening Shipper",) * 4, *("Night Owl",) * 2,
)
RESPONSE_CACHE_LIMIT = 16
RESPONSE_CACHE: OrderedDict[tuple, dict] = OrderedDict()
RESPONSE_CACHE_LOCK = threading.Lock()

# Representative cities, not an estimate of the viewer's physical location.
CITIES = (
    ("Pacific/Pago_Pago", "Pago Pago", "American Samoa", -14.28, -170.70),
    ("Pacific/Honolulu", "Honolulu", "United States", 21.31, -157.86),
    ("Pacific/Gambier", "Rikitea", "French Polynesia", -23.12, -134.97),
    ("America/Anchorage", "Anchorage", "United States", 61.22, -149.90),
    ("America/Los_Angeles", "Los Angeles", "United States", 34.05, -118.24),
    ("America/Vancouver", "Vancouver", "Canada", 49.28, -123.12),
    ("America/Denver", "Denver", "United States", 39.74, -104.99),
    ("America/Phoenix", "Phoenix", "United States", 33.45, -112.07),
    ("America/Chicago", "Chicago", "United States", 41.88, -87.63),
    ("America/Mexico_City", "Mexico City", "Mexico", 19.43, -99.13),
    ("America/New_York", "New York", "United States", 40.71, -74.01),
    ("America/Toronto", "Toronto", "Canada", 43.65, -79.38),
    ("America/Bogota", "Bogotá", "Colombia", 4.71, -74.07),
    ("America/Lima", "Lima", "Peru", -12.05, -77.04),
    ("America/Halifax", "Halifax", "Canada", 44.65, -63.58),
    ("America/Santiago", "Santiago", "Chile", -33.45, -70.67),
    ("America/St_Johns", "St. John's", "Canada", 47.56, -52.71),
    ("America/Sao_Paulo", "São Paulo", "Brazil", -23.55, -46.63),
    ("America/Argentina/Buenos_Aires", "Buenos Aires", "Argentina", -34.60, -58.38),
    ("America/Noronha", "Fernando de Noronha", "Brazil", -3.85, -32.42),
    ("Atlantic/Cape_Verde", "Praia", "Cabo Verde", 14.93, -23.51),
    ("Europe/London", "London", "United Kingdom", 51.51, -0.13),
    ("Atlantic/Reykjavik", "Reykjavík", "Iceland", 64.15, -21.94),
    ("Africa/Accra", "Accra", "Ghana", 5.60, -0.19),
    ("Europe/Paris", "Paris", "France", 48.86, 2.35),
    ("Europe/Berlin", "Berlin", "Germany", 52.52, 13.41),
    ("Europe/Madrid", "Madrid", "Spain", 40.42, -3.70),
    ("Europe/Rome", "Rome", "Italy", 41.90, 12.50),
    ("Europe/Kyiv", "Kyiv", "Ukraine", 50.45, 30.52),
    ("Africa/Cairo", "Cairo", "Egypt", 30.04, 31.24),
    ("Africa/Johannesburg", "Johannesburg", "South Africa", -26.20, 28.05),
    ("Europe/Moscow", "Moscow", "Russia", 55.75, 37.62),
    ("Europe/Istanbul", "Istanbul", "Türkiye", 41.01, 28.98),
    ("Africa/Nairobi", "Nairobi", "Kenya", -1.29, 36.82),
    ("Asia/Tehran", "Tehran", "Iran", 35.69, 51.39),
    ("Asia/Dubai", "Dubai", "United Arab Emirates", 25.20, 55.27),
    ("Asia/Yerevan", "Yerevan", "Armenia", 40.18, 44.51),
    ("Asia/Kabul", "Kabul", "Afghanistan", 34.56, 69.21),
    ("Asia/Almaty", "Almaty", "Kazakhstan", 43.24, 76.89),
    ("Asia/Karachi", "Karachi", "Pakistan", 24.86, 67.01),
    ("Asia/Kolkata", "Kolkata", "India", 22.57, 88.36),
    ("Asia/Kathmandu", "Kathmandu", "Nepal", 27.72, 85.32),
    ("Asia/Dhaka", "Dhaka", "Bangladesh", 23.81, 90.41),
    ("Asia/Yangon", "Yangon", "Myanmar", 16.84, 96.17),
    ("Asia/Bangkok", "Bangkok", "Thailand", 13.76, 100.50),
    ("Asia/Jakarta", "Jakarta", "Indonesia", -6.21, 106.85),
    ("Asia/Singapore", "Singapore", "Singapore", 1.35, 103.82),
    ("Asia/Shanghai", "Shanghai", "China", 31.23, 121.47),
    ("Asia/Tokyo", "Tokyo", "Japan", 35.68, 139.69),
    ("Asia/Seoul", "Seoul", "South Korea", 37.57, 126.98),
    ("Australia/Perth", "Perth", "Australia", -31.95, 115.86),
    ("Australia/Adelaide", "Adelaide", "Australia", -34.93, 138.60),
    ("Australia/Sydney", "Sydney", "Australia", -33.87, 151.21),
    ("Pacific/Noumea", "Nouméa", "New Caledonia", -22.28, 166.46),
    ("Pacific/Auckland", "Auckland", "New Zealand", -36.85, 174.76),
    ("Pacific/Fiji", "Suva", "Fiji", -18.14, 178.44),
    ("Pacific/Kiritimati", "Kiritimati", "Kiribati", 1.87, -157.43),
)

# Regional home cities join the Twin candidates only for their own 14:00 peak.
EXTRA_HOME_CITIES = {
    # Caucasus, Russia, Central Asia, and Eastern Europe
    "Asia/Tbilisi": ("Tbilisi", "Georgia", 41.72, 44.79),
    "Asia/Baku": ("Baku", "Azerbaijan", 40.41, 49.87),
    "Europe/Samara": ("Samara", "Russia", 53.20, 50.15),
    "Europe/Kaliningrad": ("Kaliningrad", "Russia", 54.71, 20.51),
    "Asia/Yekaterinburg": ("Yekaterinburg", "Russia", 56.84, 60.61),
    "Asia/Omsk": ("Omsk", "Russia", 54.99, 73.37),
    "Asia/Novosibirsk": ("Novosibirsk", "Russia", 55.03, 82.92),
    "Asia/Krasnoyarsk": ("Krasnoyarsk", "Russia", 56.01, 92.87),
    "Asia/Irkutsk": ("Irkutsk", "Russia", 52.29, 104.28),
    "Asia/Vladivostok": ("Vladivostok", "Russia", 43.12, 131.89),
    "Europe/Minsk": ("Minsk", "Belarus", 53.90, 27.57),
    "Europe/Kiev": ("Kyiv", "Ukraine", 50.45, 30.52),
    "Asia/Tashkent": ("Tashkent", "Uzbekistan", 41.31, 69.24),
    "Asia/Bishkek": ("Bishkek", "Kyrgyzstan", 42.87, 74.59),
    "Asia/Dushanbe": ("Dushanbe", "Tajikistan", 38.56, 68.79),
    "Asia/Ashgabat": ("Ashgabat", "Turkmenistan", 37.96, 58.33),
    "Asia/Aqtau": ("Aqtau", "Kazakhstan", 43.65, 51.16),
    "Asia/Qyzylorda": ("Qyzylorda", "Kazakhstan", 44.85, 65.51),
    # Europe and the Middle East
    "Europe/Lisbon": ("Lisbon", "Portugal", 38.72, -9.14),
    "Europe/Dublin": ("Dublin", "Ireland", 53.35, -6.26),
    "Europe/Amsterdam": ("Amsterdam", "Netherlands", 52.37, 4.90),
    "Europe/Brussels": ("Brussels", "Belgium", 50.85, 4.35),
    "Europe/Zurich": ("Zurich", "Switzerland", 47.38, 8.54),
    "Europe/Vienna": ("Vienna", "Austria", 48.21, 16.37),
    "Europe/Prague": ("Prague", "Czechia", 50.08, 14.44),
    "Europe/Warsaw": ("Warsaw", "Poland", 52.23, 21.01),
    "Europe/Budapest": ("Budapest", "Hungary", 47.50, 19.04),
    "Europe/Belgrade": ("Belgrade", "Serbia", 44.82, 20.46),
    "Europe/Stockholm": ("Stockholm", "Sweden", 59.33, 18.07),
    "Europe/Oslo": ("Oslo", "Norway", 59.91, 10.75),
    "Europe/Copenhagen": ("Copenhagen", "Denmark", 55.68, 12.57),
    "Europe/Helsinki": ("Helsinki", "Finland", 60.17, 24.94),
    "Europe/Tallinn": ("Tallinn", "Estonia", 59.44, 24.75),
    "Europe/Riga": ("Riga", "Latvia", 56.95, 24.11),
    "Europe/Vilnius": ("Vilnius", "Lithuania", 54.69, 25.28),
    "Europe/Bucharest": ("Bucharest", "Romania", 44.43, 26.10),
    "Europe/Sofia": ("Sofia", "Bulgaria", 42.70, 23.32),
    "Europe/Athens": ("Athens", "Greece", 37.98, 23.73),
    "Europe/Chisinau": ("Chișinău", "Moldova", 47.01, 28.86),
    "Asia/Nicosia": ("Nicosia", "Cyprus", 35.19, 33.38),
    "Asia/Jerusalem": ("Jerusalem", "Israel", 31.77, 35.21),
    "Asia/Riyadh": ("Riyadh", "Saudi Arabia", 24.71, 46.68),
    "Asia/Qatar": ("Doha", "Qatar", 25.29, 51.53),
    # Asia and Oceania
    "Asia/Hong_Kong": ("Hong Kong", "China", 22.32, 114.17),
    "Asia/Taipei": ("Taipei", "Taiwan", 25.03, 121.57),
    "Asia/Manila": ("Manila", "Philippines", 14.60, 120.98),
    "Asia/Ho_Chi_Minh": ("Ho Chi Minh City", "Vietnam", 10.82, 106.63),
    "Asia/Kuala_Lumpur": ("Kuala Lumpur", "Malaysia", 3.14, 101.69),
    "Australia/Melbourne": ("Melbourne", "Australia", -37.81, 144.96),
    "Australia/Brisbane": ("Brisbane", "Australia", -27.47, 153.03),
    # Americas and Africa
    "America/Montreal": ("Montreal", "Canada", 45.50, -73.57),
    "America/Edmonton": ("Edmonton", "Canada", 53.55, -113.49),
    "America/Winnipeg": ("Winnipeg", "Canada", 49.90, -97.14),
    "America/Monterrey": ("Monterrey", "Mexico", 25.69, -100.32),
    "America/Caracas": ("Caracas", "Venezuela", 10.48, -66.90),
    "America/Montevideo": ("Montevideo", "Uruguay", -34.90, -56.16),
    "Africa/Lagos": ("Lagos", "Nigeria", 6.52, 3.38),
    "Africa/Casablanca": ("Casablanca", "Morocco", 33.57, -7.59),
}


@dataclass(eq=False, slots=True)
class Session:
    end: int = 0
    active_seconds: int = 0
    requests: int = 0
    tokens: int = 0
    first: int = 0
    model: str = ""


@dataclass(slots=True)
class DailyModel:
    requests: int = 0
    priced_requests: int = 0
    input: int = 0
    cache_read: int = 0
    cache_write: int = 0
    cache_write_1h: int = 0
    output: int = 0
    reasoning: int = 0
    cost: float = 0
    sessions: set[Session] = field(default_factory=set)


@dataclass(slots=True)
class Totals:
    requests: int = 0
    input: int = 0
    cache_read: int = 0
    cache_write: int = 0
    output: int = 0
    reasoning: int = 0
    cost: float = 0
    sessions: set[Session] = field(default_factory=set)
    days: set[dt.date] = field(default_factory=set)

    @property
    def tokens(self) -> int:
        return self.input + self.output + self.cache_read + self.cache_write

    def add(self, group: DailyModel, day: dt.date) -> None:
        self.requests += group.requests
        self.input += group.input
        self.cache_read += group.cache_read
        self.cache_write += group.cache_write
        self.output += group.output
        self.reasoning += group.reasoning
        self.cost += group.cost
        self.sessions.update(group.sessions)
        self.days.add(day)

    def token_fields(self) -> dict:
        return {
            "input_tokens": self.input,
            "cached_input_tokens": self.cache_read + self.cache_write,
            "output_tokens": self.output,
            "reasoning_tokens": self.reasoning,
            "total_tokens": self.input + self.output,
            "total_with_cached_tokens": self.tokens,
        }

    def ranked_fields(self, year_tokens: int) -> dict:
        return {
            "requests": self.requests, "sessions": len(self.sessions), "active_days": len(self.days),
            "cost_usd": self.cost, "share_pct": percentage(self.tokens, year_tokens),
        }


def percentage(numerator: int, denominator: int) -> float:
    return round(numerator / denominator * 100, 1) if denominator else 0.0


def local_midnight(day: dt.date, timezone: ZoneInfo) -> int:
    return int(dt.datetime.combine(day, dt.time.min, timezone).timestamp())


def _streaks(days: list[dt.date], anchor_day: dt.date) -> tuple[dict, dict, int]:
    empty = {"days": 0, "start_day": None, "end_day": None}
    if not days:
        return empty, dict(empty), 0

    first = start = end = days[0]
    longest = current = 1
    longest_break = 0
    for previous, day in zip(days, days[1:]):
        missing = (day - previous).days - 1
        longest_break = max(longest_break, missing)
        if missing:
            start = day
            current = 1
        else:
            current += 1
        if current > longest:
            longest, first, end = current, start, day
    eligible_days = [day for day in days if day <= anchor_day]
    current_streak = empty
    if eligible_days and (anchor_day - eligible_days[-1]).days in (0, 1):
        streak_start = streak_end = eligible_days[-1]
        for day in reversed(eligible_days[:-1]):
            if (streak_start - day).days != 1:
                break
            streak_start = day
        current_streak = {
            "days": (streak_end - streak_start).days + 1,
            "start_day": streak_start.isoformat(),
            "end_day": streak_end.isoformat(),
        }
    return {"days": longest, "start_day": first.isoformat(), "end_day": end.isoformat()}, current_streak, longest_break


def _offset(local: dt.datetime) -> float:
    return local.utcoffset().total_seconds() / 3600


def _twin(timezone: ZoneInfo, timestamp: int) -> tuple[dict | None, float]:
    observed = dt.datetime.fromtimestamp(timestamp, timezone)
    reference = observed.replace(minute=0, second=0)
    # Keep the observed time if the hour started in a gap or in another offset.
    if (reference.utcoffset() != observed.utcoffset()
            or dt.datetime.fromtimestamp(reference.timestamp(), timezone) != reference):
        reference = observed
    offset = _offset(reference)

    locations = []
    for zone, city, country, lat, lon in CITIES:
        try:
            local = reference.astimezone(ZoneInfo(zone))
        except ZoneInfoNotFoundError:
            continue
        locations.append((
            {"city": city, "country": country, "lat": lat, "lon": lon, "timezone": zone,
             "utc_offset_hours": _offset(local)},
            local,
        ))

    home_location = next((item for item in locations if item[0]["timezone"] == timezone.key), None)
    if home_location is None and timezone.key in EXTRA_HOME_CITIES:
        city, country, lat, lon = EXTRA_HOME_CITIES[timezone.key]
        home_location = (
            {"city": city, "country": country, "lat": lat, "lon": lon, "timezone": timezone.key,
             "utc_offset_hours": offset},
            reference,
        )
        if reference.hour == 14:
            locations.append(home_location)

    if not locations:
        return None, offset

    home_is_approximate = home_location is None
    if home_location is None:
        home_location = min(locations, key=lambda item: abs(item[0]["utc_offset_hours"] - offset))
    home, home_local = home_location

    def twin_rank(item: tuple[dict, dt.datetime]) -> tuple[int, float, bool, str]:
        location, local = item
        local_minutes = local.hour * 60 + local.minute
        distance = abs(local_minutes - 14 * 60)
        circular_distance = min(distance, 24 * 60 - distance)
        # Preserve the representative home city on a tie for a 14:00 local peak.
        prefer_home = reference.hour == 14 and item is home_location
        return circular_distance, abs(location["utc_offset_hours"] - offset), not prefer_home, location["city"]

    twin, local = min(locations, key=twin_rank)
    difference = twin["utc_offset_hours"] - offset
    return {
        "home": {**home, "approximate": home_is_approximate, "time_at_peak": home_local.strftime("%H:%M")},
        "twin": {
            **twin, "offset_diff_hours": difference, "is_same_zone": difference == 0 and reference.hour == 14,
            "local_peak_time": reference.strftime("%H:%M"), "twin_time_at_peak": local.strftime("%H:%M"),
            "local_peak_date": reference.date().isoformat(), "twin_date_at_peak": local.date().isoformat(),
            "approximate": local.time() != dt.time(14),
        },
    }, offset


def _scan(rows, timezone: ZoneInfo, start: int, end: int, resolve_tariff) -> tuple:
    sessions: dict[tuple[str, str, str], Session] = {}
    groups: dict[tuple[dt.date, str, str], DailyModel] = {}
    hour_counts = [0] * 24
    hour_tokens = [0] * 24
    hour_last = [0] * 24
    intervals = []
    interval_start = interval_end = start
    heaviest = None
    heaviest_tokens = -1

    # The cursor is ordered by (timestamp, host, id); all activity is the union of
    # 600-second trailing windows, including a request immediately before Jan 1.
    for host, timestamp, provider, stream, model, fresh, read, write, write_1h, output, reasoning, cost, pricing_day in rows:
        stop = min(timestamp + ACTIVITY_IDLE_TIMEOUT_SECONDS, end)
        if stop <= start:
            continue
        if timestamp > interval_end:
            if interval_end > interval_start:
                intervals.append((interval_start, interval_end))
            interval_start = timestamp
        interval_end = stop

        session_key = (host, provider, stream)
        session = sessions.get(session_key)
        if session is None:
            session = sessions[session_key] = Session(end=start)
        session.active_seconds += stop - max(timestamp, session.end)
        session.end = stop
        if timestamp < start:
            continue

        local = dt.datetime.fromtimestamp(timestamp, timezone)
        day, hour = local.date(), local.hour
        clamped_write_1h = min(max(int(write_1h or 0), 0), write)
        tokens = fresh + read + write + output
        hour_counts[hour] += 1
        hour_tokens[hour] += tokens
        hour_last[hour] = timestamp

        if not session.requests:
            session.first, session.model = timestamp, model
        session.requests += 1
        session.tokens += tokens

        group_key = (day, provider, model)
        group = groups.get(group_key)
        if group is None:
            group = groups[group_key] = DailyModel()
        group.requests += 1
        group.sessions.add(session)
        group.input += fresh
        group.cache_read += read
        group.cache_write += write
        group.cache_write_1h += clamped_write_1h
        group.output += output
        group.reasoning += reasoning
        if cost is not None:
            group.cost += cost
            group.priced_requests += 1
        else:
            tariff = resolve_tariff(model, pricing_day)
            if tariff is not None:
                group.cost += token_cost_from_rates(tariff[0], fresh, read, write, output, clamped_write_1h)
                group.priced_requests += 1

        if tokens > heaviest_tokens:
            heaviest_tokens = tokens
            heaviest = {
                "day": day.isoformat(), "timestamp_local": local.isoformat(),
                "provider": provider, "model": model, "total_with_cached_tokens": tokens,
                "total_tokens": fresh + output, "output_tokens": output,
            }

    if interval_end > interval_start:
        intervals.append((interval_start, interval_end))
    return groups, sessions, hour_counts, hour_tokens, hour_last, intervals, heaviest


def _calendar(
    year: int, anchor_day: dt.date, days: dict[dt.date, Totals], weekdays: list[dict], excluded: list[int],
    active_seconds: dict,
) -> dict:
    ordered = sorted(days)
    quantiles = sorted(totals.tokens for totals in days.values())
    longest, current, gap = _streaks(ordered, anchor_day)
    months = []
    cursor = dt.date(year, 1, 1)
    for month, name in enumerate(MONTHS, 1):
        first_weekday = cursor.weekday()
        dates = []
        while cursor.month == month:
            totals = days.get(cursor)
            tokens = totals.tokens if totals else 0
            level = 1 + 4 * bisect_left(quantiles, tokens) // len(quantiles) if totals else 0
            dates.append({
                "day": cursor.day, "date": cursor.isoformat(), "tokens": tokens,
                "requests": totals.requests if totals else 0,
                "active_minutes": round(active_seconds.get(cursor, 0) / 60, 2), "level": level,
            })
            cursor += dt.timedelta(days=1)
        months.append({
            "month": month, "name": name, "days_in_month": len(dates),
            "first_weekday": first_weekday, "days": dates,
        })
    workday_requests = sum(row["requests"] for row in weekdays if row["weekday"] not in excluded)
    weekend_requests = sum(row["requests"] for row in weekdays if row["weekday"] in excluded)
    return {
        "months": months, "active_days": len(days),
        "longest_streak": longest, "current_streak": current, "longest_break_days": gap,
        "workday_requests": workday_requests, "weekend_requests": weekend_requests,
        "weekend_share_pct": percentage(weekend_requests, workday_requests + weekend_requests),
        "non_working_weekdays": excluded,
    }


def _aggregate(
    scan: tuple, year: int, anchor_day: dt.date, provider: str, timezone: ZoneInfo, settings: dict, pricing: dict,
) -> dict:
    groups, sessions, hour_counts, hour_tokens, hour_last, intervals, heaviest = scan
    merge_models = provider == "all" and bool(settings["merge_models_across_providers"])
    year_totals = Totals()
    providers: dict[str, Totals] = {}
    models: dict[tuple[str, str], Totals] = {}
    days: dict[dt.date, Totals] = {}
    day_models: dict[dt.date, dict[tuple[str, str], int]] = {}
    month_tokens = [dict.fromkeys(PROVIDERS, 0) for _ in MONTHS]
    priced_models = {model: model_token_rates_with_1h_cache(model, pricing) for model in {key[2] for key in groups}}
    net_cache_savings = 0.0

    for (day, source, model), group in groups.items():
        rates = priced_models[model]
        if rates is not None:
            fresh, read, write_5m, _, write_1h = rates
            cache_write_5m = group.cache_write - group.cache_write_1h
            net_cache_savings += (
                group.cache_read * (fresh - read)
                + cache_write_5m * (fresh - write_5m)
                + group.cache_write_1h * (fresh - write_1h)
            )

        model_key = ("all" if merge_models else source, model)
        if source not in providers:
            providers[source] = Totals()
        if model_key not in models:
            models[model_key] = Totals()
        if day not in days:
            days[day] = Totals()
        for totals in (year_totals, providers[source], models[model_key], days[day]):
            totals.add(group, day)

        tokens = group.input + group.cache_read + group.cache_write + group.output
        month_tokens[day.month - 1][source] += tokens
        daily_models = day_models.setdefault(day, {})
        daily_models[model_key] = daily_models.get(model_key, 0) + tokens

    daily_seconds: dict[dt.date, int] = {}
    for start, end in intervals:
        cursor = start
        while cursor < end:
            day = dt.datetime.fromtimestamp(cursor, timezone).date()
            midnight = local_midnight(day + dt.timedelta(days=1), timezone)
            segment_end = min(end, midnight)
            daily_seconds[day] = daily_seconds.get(day, 0) + segment_end - cursor
            cursor = segment_end

    week = [{"weekday": i, "label": label, "requests": 0, "tokens": 0, "active_days": 0}
            for i, label in enumerate(WEEKDAYS)]
    for day, totals in days.items():
        weekday = week[day.weekday()]
        weekday["requests"] += totals.requests
        weekday["tokens"] += totals.tokens
        weekday["active_days"] += 1

    tokens = year_totals.tokens
    requests = year_totals.requests
    session_count = len(year_totals.sessions)
    seconds = sum(daily_seconds.values())
    active_hours = round(seconds / 3600, 2)
    peak_hour = max(range(24), key=hour_counts.__getitem__) if requests else None
    night = sum(hour_counts[:6])
    if peak_hour is None:
        twin, offset = None, _offset(dt.datetime(year, 7, 1, tzinfo=timezone))
    else:
        twin, offset = _twin(timezone, hour_last[peak_hour])
    calendars = _calendar(
        year, anchor_day, days, week, load_non_working_weekdays(settings["non_working_weekdays"]), daily_seconds,
    )

    ranked = sorted(models.items(), key=lambda item: (
        -item[1].tokens, -(item[1].input + item[1].output), -item[1].cost, item[0][1], item[0][0],
    ))
    most_expensive = max(ranked, key=lambda item: item[1].cost, default=None)
    expensive = {"model": most_expensive[0][1], "cost_usd": most_expensive[1].cost} if most_expensive else None
    top_reasoning = max(ranked, key=lambda item: item[1].reasoning, default=None)
    reasoning = (
        {"model": top_reasoning[0][1], "reasoning_tokens": top_reasoning[1].reasoning}
        if top_reasoning and top_reasoning[1].reasoning else None
    )
    top = [{"model": model, "provider": source, **totals.token_fields(), **totals.ranked_fields(tokens)}
           for (source, model), totals in ranked[:5]]
    peak_day = max(days, key=lambda day: (days[day].tokens, -day.toordinal()), default=None)
    peak = None
    if peak_day is not None:
        totals = days[peak_day]
        favorites = day_models[peak_day]
        peak = {
            "day": peak_day.isoformat(), "total_with_cached_tokens": totals.tokens,
            "total_tokens": totals.input + totals.output, "requests": totals.requests,
            "active_minutes": round(daily_seconds.get(peak_day, 0) / 60, 2),
            "top_model": min(favorites, key=lambda key: (-favorites[key], key[1], key[0]))[1],
            "cost_usd": totals.cost,
        }

    marathon = max(
        ((source, session) for (_, source, _), session in sessions.items() if session.requests),
        key=lambda entry: (entry[1].active_seconds, -entry[1].first), default=None,
    )
    longest_session = None
    if marathon:
        source, session = marathon
        longest_session = {
            "provider": source, "model": session.model,
            "day": dt.datetime.fromtimestamp(session.first, timezone).date().isoformat(),
            "duration_minutes": round(session.active_seconds / 60, 2), "requests": session.requests,
            "total_with_cached_tokens": session.tokens,
        }
    words = round(year_totals.output * 0.75)
    cost = float(year_totals.cost)
    priced_requests = sum(group.priced_requests for group in groups.values())
    cost_coverage = {
        "cost_available": priced_requests > 0,
        "priced_requests": priced_requests,
        "unpriced_requests": requests - priced_requests,
    }
    pricing_source = pricing["source"]
    provider_label = PROVIDER_LABELS[provider]

    return {
        "meta": {
            "year": year, "provider": provider, "provider_label": provider_label, "timezone": timezone.key,
            "utc_offset_hours": offset, "first_day": min(days).isoformat() if days else None,
            "last_day": max(days).isoformat() if days else None, "has_data": bool(requests),
            "pricing_source": pricing_source,
        },
        "opener": {
            "total_requests": requests, "total_sessions": session_count, "active_days": len(days),
            "active_minutes": round(seconds / 60, 2), "active_hours": active_hours,
        },
        "calendars": calendars,
        "clock": {
            "hours": [{"hour": hour, "requests": count, "tokens": hour_tokens[hour]}
                      for hour, count in enumerate(hour_counts)],
            "peak_hour": peak_hour, "peak_hour_label": f"{peak_hour:02d}:00" if peak_hour is not None else None,
            "chronotype": CHRONOTYPES[peak_hour] if peak_hour is not None else None,
            "night_requests": night, "night_share_pct": percentage(night, requests), "weekdays": week,
            "busiest_weekday": max(week, key=lambda row: row["requests"])["weekday"] if requests else None,
        },
        "twin": twin,
        "providers": {
            "items": [
                {"provider": source, "label": PROVIDER_LABELS[source], **totals.ranked_fields(tokens),
                 "total_with_cached_tokens": totals.tokens, "total_tokens": totals.input + totals.output,
                 "output_tokens": totals.output}
                for source, totals in sorted(providers.items(), key=lambda entry: (-entry[1].tokens, entry[0]))
            ],
            "monthly": [
                {"month": index, "label": name[:3], "totals_by_provider": totals,
                 "dominant_provider": min(totals, key=lambda key: (-totals[key], key)) if any(totals.values()) else None}
                for index, (name, totals) in enumerate(zip(MONTHS, month_tokens), 1)
            ],
        },
        "models": {
            "distinct_count": len(models), "top": top, "favorite_model": top[0]["model"] if top else None,
            "most_expensive_model": expensive,
        },
        "tokens": {
            **year_totals.token_fields(), "cache_read_tokens": year_totals.cache_read,
            "cache_write_tokens": year_totals.cache_write, "estimated_output_words": words,
            "novels_equivalent": round(words / 80_000, 1), "war_and_peace_equivalent": round(words / 587_287, 1),
        },
        "cache_and_thinking": {
            "cache_hit_ratio_pct": percentage(
                year_totals.cache_read,
                year_totals.input + year_totals.cache_read + year_totals.cache_write,
            ),
            "cache_savings_usd": max(net_cache_savings, 0.0),
            "reasoning_tokens": year_totals.reasoning,
            "reasoning_share_of_output_pct": percentage(year_totals.reasoning, year_totals.output),
            "top_reasoning_model": reasoning,
        },
        "value": {
            **cost_coverage,
            "total_cost_usd": cost, "avg_cost_per_active_day": cost / len(days) if days else 0.0,
            "avg_cost_per_session": cost / session_count if session_count else 0.0,
            "most_expensive_model": expensive["model"] if expensive else None,
            "most_expensive_model_cost_usd": expensive["cost_usd"] if expensive else 0, "pricing_source": pricing_source,
        },
        "records": {"peak_day": peak, "longest_session": longest_session, "heaviest_request": heaviest},
        "summary": {
            **cost_coverage,
            "year": year, "provider_label": provider_label, "total_requests": requests, "total_sessions": session_count,
            "active_days": len(days), "active_hours": active_hours, "total_with_cached_tokens": tokens,
            "top_models": [
                {key: model[key] for key in ("model", "provider", "total_with_cached_tokens")} for model in top[:3]
            ],
            "peak_day": peak["day"] if peak else None, "longest_streak_days": calendars["longest_streak"]["days"],
            "total_cost_usd": cost,
        },
    }


def load_wrapped_usage(
    unibase_path: Path, year: int = 2026, provider: str = "all", timezone_name: str = "UTC", *,
    pricing: dict | None = None,
    host: str = "all",
    sync_dirs: tuple[Path, ...] | list[Path] | None = None,
    local_host_id: str | None = None,
    local_display_name: str | None = None,
) -> dict:
    if not 2020 <= year <= 2100:
        raise ValueError("Wrapped year must be between 2020 and 2100")
    database = Unibase(unibase_path, migrate=False)
    if pricing is None:
        pricing = load_pricing(database.path.with_name("pricing-cache.json"), offline=True)
    provider = normalize_provider(provider)
    timezone = resolve_timezone(timezone_name)
    anchor_day = min(dt.datetime.now(timezone).date(), dt.date(year, 12, 31))
    start = local_midnight(dt.date(year, 1, 1), timezone)
    end = local_midnight(dt.date(year + 1, 1, 1), timezone)

    with open_federated_connection(
        database.path,
        host=host,
        sync_dirs=sync_dirs,
        local_host_id=local_host_id,
        local_display_name=local_display_name,
    ) as ctx:
        conn = ctx.conn
        conn.execute("begin")
        settings = dict(conn.execute("select * from main.app_settings where id = 1").fetchone())
        historical_enabled, _ = _historical_pricing_setting(settings)
        exclude_cliproxy = bool(settings.get("exclude_cliproxy_from_all", 0))
        seed = load_pricing_history_seed() if historical_enabled else None
        monthly_cache = load_monthly_pricing(database.path, seed)
        key = (
            database.path, settings["generation"], settings["revision"], year, provider, ctx.host,
            ctx.version_fingerprint, ctx.all_remotes_fingerprint, ctx.local_display_name,
            timezone.key,
            anchor_day.isoformat(), pricing["loaded_at"], pricing["source"], pricing["error"],
            pricing.get("catalog_version"),
            historical_enabled, exclude_cliproxy,
            tuple(sorted((month, catalog["catalog_version"]) for month, catalog in monthly_cache.items())),
        )
        cacheable = pricing.get("catalog_version") is not None
        if cacheable:
            with RESPONSE_CACHE_LOCK:
                if key in RESPONSE_CACHE:
                    RESPONSE_CACHE.move_to_end(key)
                    return RESPONSE_CACHE[key]

        where, params = _usage_where(
            provider, start - ACTIVITY_IDLE_TIMEOUT_SECONDS, end, bool(settings["ignore_codex_auto_review"]),
            exclude_cliproxy_from_all=exclude_cliproxy,
        )
        if settings["ignore_failed_requests"]:
            where += " and failed = 0"
        conn.row_factory = None
        stored_cost = _stored_event_cost_sql(historical_enabled)
        pricing_day = _usage_pricing_day_sql(historical_enabled, True)
        rows = conn.execute(
            ctx.cte_sql
            + "select host, occurred_at, provider, stream_key, model, input_tokens, cache_read_tokens, "
            "cache_write_tokens, cache_write_1h_tokens, output_tokens, reasoning_tokens, "
            f"effective_cost, {pricing_day} from "
            f"(select *, {stored_cost} effective_cost from unified_active_events)"
            + where + " order by occurred_at, host, canonical_event_id",
            [*ctx.cte_params, *params],
        )
        scan = _scan(rows, timezone, start, end, _event_tariff_lookup(pricing, seed, monthly_cache))
        resolved_host = ctx.host
        public_hosts = ctx.public_hosts()
        host_coverage = ctx.remote_coverage

    payload = _aggregate(scan, year, anchor_day, provider, timezone, settings, pricing)
    payload["meta"]["host"] = resolved_host
    payload["meta"]["hosts"] = public_hosts
    payload["meta"]["host_coverage"] = host_coverage
    if cacheable:
        with RESPONSE_CACHE_LOCK:
            RESPONSE_CACHE[key] = payload
            RESPONSE_CACHE.move_to_end(key)
            if len(RESPONSE_CACHE) > RESPONSE_CACHE_LIMIT:
                RESPONSE_CACHE.popitem(last=False)
    return payload
