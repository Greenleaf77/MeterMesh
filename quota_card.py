"""Summarize measured account windows for the inline Codex limits card."""
from collections import defaultdict
import time

MAX_GAP_MS = 30 * 60_000
HISTORY_DAYS = (7, 30, 90)


def local_token_count(conn, start_ms, end_ms):
    # The source records integer seconds. Use the original local accounting
    # convention (start, end], including cache and excluding nested reasoning.
    row = conn.execute("""select sum(input_tokens+cache_read_tokens+cache_write_tokens+output_tokens)
        from active_events where provider='codex' and occurred_at>? and occurred_at<=?""",
        (start_ms // 1000, end_ms // 1000)).fetchone()
    return row[0]


def summarize(polls, windows, codex_pool, token_count, now_ms):
    if not polls:
        return {"windows": [], "events": [], "observed_ms": None}
    polls = sorted(polls, key=lambda p: p["observed_ms"])
    grouped = defaultdict(dict)
    for w in windows:
        grouped[w["observed_ms"]][w["pool"], w["slot"]] = w
    latest = next((p for p in reversed(polls) if p["status"] == "ok" and grouped.get(p["observed_ms"])), None)
    card = {"windows": [], "events": [], "observed_ms": latest["observed_ms"] if latest else None,
            "last_poll_ms": polls[-1]["observed_ms"], "last_status": polls[-1]["status"],
            "reset_credits": latest["reset_credits"] if latest else None}
    if not latest:
        return card
    current = grouped[latest["observed_ms"]]
    pools = sorted({key[0] for key in current if key[0] != codex_pool})
    def pool_label(pool):
        return "Codex" if pool == codex_pool else f"Pool {pools.index(pool) + 1}"
    for (pool, slot), last in sorted(current.items(), key=lambda item: (item[0][0] != codex_pool, item[0])):
        segments, previous, ratio_interval = [], None, None
        intervals = []
        for poll in polls:
            p = grouped.get(poll["observed_ms"], {}).get((pool,slot)) if poll["status"] == "ok" else None
            if p is None:
                previous = None
                continue
            t, used = p["observed_ms"], p["used_percent"]
            adjacent = previous is not None and 0 < t-previous["observed_ms"] <= MAX_GAP_MS
            same = (adjacent and p["window_minutes"] == previous["window_minutes"] and p["resets_at"] is not None
                    and previous["resets_at"] == p["resets_at"] and p["resets_at"]*1000 > t
                    and used >= previous["used_percent"])
            if not same:
                segments.append([])
                ratio_interval = None
                deadline_crossed = (previous is not None and previous["resets_at"] is not None
                    and p["resets_at"] is not None and p["resets_at"] > previous["resets_at"]
                    and previous["observed_ms"] < previous["resets_at"]*1000 <= t)
                if previous and (used < previous["used_percent"] or deadline_crossed):
                    card["events"].append({"kind":"window_change", "pool":pool_label(pool), "slot":slot,
                        "window_minutes":p["window_minutes"], "from_ms":previous["observed_ms"], "to_ms":t,
                        "before":previous["used_percent"],"after":used})
            elif used > previous["used_percent"]:
                ratio_interval = (previous["observed_ms"], t, used-previous["used_percent"])
                intervals.append(ratio_interval)
            segments[-1].append([t,used])
            previous = p
        t = last["observed_ms"]
        recent = [point for point in segments[-1] if point[0] >= t-3600_000]
        open_window = last["resets_at"] is None or now_ms < last["resets_at"]*1000
        fresh = now_ms-t <= MAX_GAP_MS and polls[-1]["status"] == "ok" and open_window
        minutes = (recent[-1][0]-recent[0][0])/60000 if len(recent) >= 2 else 0
        pace = (recent[-1][1]-recent[0][1])*60/minutes if fresh and minutes > 0 else None
        ratio = None
        comparisons = []
        for start,end,delta in reversed(intervals[-8:]):
            amount = token_count(start,end) if pool == codex_pool else None
            interval = {"start_ms":start,"end_ms":end,"points":delta,"pace":delta*3600_000/(end-start),
                        "tokens":amount,"tokens_per_point":amount/delta if amount is not None else None}
            comparisons.append(interval)
            if (start,end,delta) == ratio_interval and amount is not None and fresh:
                ratio = interval
        card["windows"].append({"pool":pool_label(pool),"slot":slot,"window_minutes":last["window_minutes"],
            "used_percent":last["used_percent"],"resets_at":last["resets_at"],"fresh":fresh,
            "pace_per_hour":pace,"pace_minutes":minutes,"last_interval":ratio,"segments":segments,
            "intervals":comparisons})
    for before, after in zip(polls,polls[1:]):
        a,b = before["reset_credits"],after["reset_credits"]
        if before["status"]==after["status"]=="ok" and a is not None and b is not None and a!=b:
            card["events"].append({"kind":"credits","from_ms":before["observed_ms"],"to_ms":after["observed_ms"],
                                   "before":a,"after":b})
    card["events"].sort(key=lambda e:e["to_ms"],reverse=True)
    return card


def account_card(conn, scope, codex_pool, now_ms=None, days=7):
    if days not in HISTORY_DAYS:
        raise ValueError("Invalid history range")
    if scope is None:
        return {"windows": [], "events": [], "observed_ms": None, "enabled": False}
    now_ms = now_ms if now_ms is not None else time.time_ns()//1_000_000
    where = (scope,now_ms-days*86400_000,now_ms)
    polls = conn.execute("""select observed_ms,status,reset_credits from quota_polls
        where scope=? and observed_ms between ? and ? order by observed_ms""",where).fetchall()
    windows = conn.execute("""select observed_ms,pool,slot,window_minutes,resets_at,used_percent from quota_poll_windows
        where scope=? and observed_ms between ? and ? order by observed_ms""",where)
    return {**summarize(polls,windows,codex_pool,lambda a,b:local_token_count(conn,a,b),now_ms),"enabled":True,"days":days}
