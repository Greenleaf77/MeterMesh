"""Sample the signed-in Codex CLI's account windows without a model turn."""
import asyncio
import json
import math
import time

from unibase import stable_id


async def _reply(process, request_id):
    while True:
        line = await process.stdout.readline()
        if not line:
            raise RuntimeError("unavailable")
        message = json.loads(line)
        if isinstance(message, dict) and message.get("id") == request_id:
            if not isinstance(message.get("result"), dict):
                raise RuntimeError("rpc_error")
            return message["result"]


async def read_account_limits():
    process = await asyncio.create_subprocess_exec(
        "codex", "app-server", "--listen", "stdio://", stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=1024 * 1024,
    )
    async def exchange():
        def send(message):
            process.stdin.write(json.dumps(message).encode() + b"\n")
        send({"id": 1, "method": "initialize", "params": {
            "clientInfo": {"name": "metermesh", "version": "1"}, "capabilities": {}}})
        await process.stdin.drain()
        await _reply(process, 1)
        send({"method": "initialized", "params": {}})
        send({"id": 2, "method": "account/rateLimits/read"})
        await process.stdin.drain()
        return await _reply(process, 2)
    try:
        return await asyncio.wait_for(exchange(), timeout=20)
    finally:
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), timeout=1)
        except asyncio.TimeoutError:
            if process.returncode is None:
                process.kill()
            await process.wait()


def save_account_poll(conn, scope, timestamp_ms, response, error=None):
    pools = response.get("rateLimitsByLimitId") if isinstance(response, dict) else None
    fallback = response.get("rateLimits") if isinstance(response, dict) else None
    if not isinstance(pools, dict) or not pools:
        pools = {fallback.get("limitId") or "codex": fallback} if isinstance(fallback, dict) else {}
    rows = []
    for key, pool in pools.items():
        if not isinstance(key, str) or not isinstance(pool, dict):
            continue
        pool_key = stable_id("quota-pool", key)
        for slot in ("primary", "secondary"):
            window = pool.get(slot)
            if not isinstance(window, dict):
                continue
            used, length, reset = (window.get(k) for k in ("usedPercent", "windowDurationMins", "resetsAt"))
            if type(used) not in (int, float) or not math.isfinite(used) or not 0 <= used <= 100:
                continue
            if length is not None and (type(length) is not int or not 0 < length <= 525600):
                continue
            if reset is not None and (type(reset) is not int or not 0 < reset < 4102444800):
                continue
            rows.append((scope, timestamp_ms, pool_key, slot, length, reset, used))
    credits = response.get("rateLimitResetCredits") if isinstance(response, dict) else None
    count = credits.get("availableCount") if isinstance(credits, dict) else None
    count = count if type(count) is int and 0 <= count <= 2**31 - 1 else None
    status = error or ("ok" if rows else "incomplete")
    conn.execute("insert into quota_polls values (?,?,?,?)", (scope, timestamp_ms, status, count))
    for _, _, pool, slot, length, reset, used in rows:
        previous = conn.execute("""select observed_ms,window_minutes,resets_at,used_percent from quota_poll_windows
            where scope=? and pool=? and slot=? and observed_ms<? order by observed_ms desc limit 1""",
                                (scope, pool, slot, timestamp_ms)).fetchone()
        if previous is not None and previous[1] == length and used < previous[3]:
            conn.execute("insert into quota_usage_drops values (?,?,?,?,?,?,?,?,?)",
                         (scope, pool, slot, previous[0], timestamp_ms, previous[3], used, previous[2], reset))
    conn.executemany("insert into quota_poll_windows values (?,?,?,?,?,?,?)", rows)
    conn.executemany("insert or ignore into quota_observations values (?,?,?,?,?,?)",
                     ((scope, pool, timestamp_ms // 1000, length, reset, used)
                      for _, _, pool, _, length, reset, used in rows if length is not None and reset is not None))


def sample_account(database, account):
    scope = stable_id("quota-account", account)
    with database.connect(readonly=True) as conn:
        last, = conn.execute("select max(observed_ms) from quota_polls where scope=?", (scope,)).fetchone()
    if last is not None and time.time_ns() // 1_000_000 < last + 900_000:
        return
    response, error = None, None
    try:
        response = asyncio.run(read_account_limits())
    except asyncio.TimeoutError:
        error = "timeout"
    except (OSError, ValueError, RuntimeError):
        error = "unavailable"
    with database.connect() as conn:
        save_account_poll(conn, scope, time.time_ns() // 1_000_000, response, error)
