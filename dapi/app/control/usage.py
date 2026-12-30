"""Usage: Data API ghi mỗi request một dòng vào Redis Stream (không chặn request, không ghi header/token);
control plane đọc theo consumer group, ghi theo lô vào Postgres. Mất control plane một lúc thì Stream giữ lại,
đọc tiếp từ chỗ dừng (XACK sau khi ghi DB)."""

import asyncio
import datetime as dt
import logging
import os

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends

from . import db
from .auth import User, require
from .rt import redis, redis_stream

log = logging.getLogger("dapi.usage")
router = APIRouter(prefix="/portal/api/usage", tags=["usage"])
STREAM, GROUP = "dapi:usage", "portal"
CONSUMER = f"portal-{os.getpid()}"


async def consume_forever() -> None:
    try:
        await redis.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
    except aioredis.ResponseError as e:
        if "BUSYGROUP" not in str(e):
            raise
    pending_first = True
    while True:
        try:
            # Lần đầu đọc lại các dòng đã nhận mà chưa ACK (control plane chết giữa chừng), sau đó đọc dòng mới
            resp = await redis_stream.xreadgroup(GROUP, CONSUMER, {STREAM: "0" if pending_first else ">"}, count=500,
                                          block=None if pending_first else 5000)
            entries = resp[0][1] if resp else []
            if pending_first and not entries:
                pending_first = False
                continue
            if not entries:
                continue
            rows, last_used = [], {}
            for _id, f in entries:
                ts = dt.datetime.fromtimestamp(float(f.get("ts", 0)), dt.timezone.utc)
                rows.append((ts, f.get("rid"), f.get("user") or None, f.get("cid") or None, f.get("api") or None,
                             int(f.get("st", 0)), f.get("code") or None, float(f.get("ms", 0)), f.get("ip"),
                             f.get("cache") or None, _num(f.get("rows"), int), _num(f.get("bytes"), int),
                             *(_num(f.get(f"{s}_ms")) for s in ("wait", "sql", "fetch", "render", "send"))))
                if f.get("cid") and int(f.get("st", 0)) < 400:
                    last_used[f["cid"]] = max(ts, last_used.get(f["cid"], ts))
            async with db.pool.connection() as c:
                async with c.transaction():
                    async with c.cursor() as cur:
                        await cur.executemany(
                            "INSERT INTO usage_event (ts, request_id, username, client_id, api_name, status, code, "
                            "ms, ip, cache, rows, bytes, wait_ms, sql_ms, fetch_ms, render_ms, send_ms) "
                            "VALUES (" + ", ".join(["%s"] * 17) + ")", rows)
                        for cid, ts in last_used.items():
                            await cur.execute("UPDATE user_client SET last_used_at = GREATEST(last_used_at, %s) "
                                              "WHERE client_id = %s", (ts, cid))
            await redis.xack(STREAM, GROUP, *[e[0] for e in entries])
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - không để vòng đọc chết
            log.exception("Lỗi khi ghi usage, thử lại sau 3s")
            await asyncio.sleep(3)


def _num(v: str | None, cast=float):
    return cast(v) if v else None


def _where(hours: int, username: str, api: str) -> tuple[str, list]:
    return ("ts > now() - make_interval(hours => %s) AND (%s = '' OR username = %s) AND (%s = '' OR api_name = %s)",
            [hours, username, username, api, api])


@router.get("/summary")
async def summary(hours: int = 24, username: str = "", api: str = "",
                  user: User = Depends(require("usage.read"))) -> dict:
    hours = max(1, min(hours, 24 * 14))
    w, a = _where(hours, username, api)
    totals = await db.fetchrow(f"""
        SELECT count(*) AS calls,
               count(*) FILTER (WHERE status < 400) AS ok,
               count(*) FILTER (WHERE status IN (401, 403)) AS denied,
               count(*) FILTER (WHERE status = 429) AS throttled,
               count(*) FILTER (WHERE status >= 400 AND status < 500 AND status NOT IN (401, 403, 429)) AS client_errors,
               count(*) FILTER (WHERE status >= 500) AS server_errors,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY ms) FILTER (WHERE status < 400) AS p50,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY ms) FILTER (WHERE status < 400) AS p95,
               count(*) FILTER (WHERE cache = 'HIT') AS cache_hits
        FROM usage_event WHERE {w}""", *a)
    mins = 60 if hours > 6 else 5
    series = await db.fetch(f"""
        SELECT date_bin(make_interval(mins => %s), ts, '2000-01-01'::timestamptz) AS t,
               count(*) FILTER (WHERE status < 400) AS ok,
               count(*) FILTER (WHERE status = 429) AS throttled,
               count(*) FILTER (WHERE status >= 400 AND status <> 429) AS errors
        FROM usage_event WHERE {w} GROUP BY 1 ORDER BY 1""", mins, *a)
    by_user = await db.fetch(f"""
        SELECT username, count(*) AS calls, count(*) FILTER (WHERE status = 429) AS throttled,
               count(*) FILTER (WHERE status >= 400 AND status <> 429) AS errors,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY ms) FILTER (WHERE status < 400) AS p95, max(ts) AS last
        FROM usage_event WHERE {w} GROUP BY 1 ORDER BY 2 DESC LIMIT 50""", *a)
    by_api = await db.fetch(f"""
        SELECT api_name, count(*) AS calls, count(*) FILTER (WHERE status >= 500) AS server_errors,
               count(*) FILTER (WHERE status >= 400 AND status < 500) AS client_errors,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY ms) FILTER (WHERE status < 400) AS p50,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY ms) FILTER (WHERE status < 400) AS p95
        FROM usage_event WHERE {w} GROUP BY 1 ORDER BY 2 DESC LIMIT 50""", *a)
    by_code = await db.fetch(f"""
        SELECT status, COALESCE(code, '') AS code, count(*) AS n FROM usage_event
        WHERE {w} AND status >= 400 GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 20""", *a)
    by_ip = await db.fetch(f"""
        SELECT ip, count(*) AS calls, count(*) FILTER (WHERE status IN (401, 403)) AS denied,
               array_agg(DISTINCT username) FILTER (WHERE username IS NOT NULL) AS users
        FROM usage_event WHERE {w} GROUP BY 1 ORDER BY 3 DESC, 2 DESC LIMIT 20""", *a)
    return {"hours": hours, "bucket_min": mins, "totals": totals,
            "series": series, "by_user": by_user, "by_api": by_api, "by_code": by_code, "by_ip": by_ip}


@router.get("/events")
async def events(limit: int = 100, username: str = "", api: str = "", errors_only: bool = False,
                 user: User = Depends(require("usage.read"))) -> dict:
    limit = max(1, min(limit, 500))
    rows = await db.fetch("""
        SELECT ts, request_id, username, client_id, api_name, status, code, ms, ip, cache, rows, bytes,
               wait_ms, sql_ms, fetch_ms, render_ms, send_ms FROM usage_event
        WHERE (%s = '' OR username = %s) AND (%s = '' OR api_name = %s) AND (NOT %s OR status >= 400)
        ORDER BY ts DESC LIMIT %s""", username, username, api, api, errors_only, limit)
    return {"items": rows}
