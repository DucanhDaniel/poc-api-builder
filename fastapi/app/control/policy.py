"""Đẩy chính sách từ Postgres (nguồn sự thật) xuống Redis (Data API đọc mỗi request).

Một khoá cho mỗi credential: dap:client:<client_id> -> {sys, st, apis, rpm, burst, conc, quota, ips, exp, nbf, lim}
(lim: hạn mức riêng trên từng API, {api: {rpm, burst, conc, quota}}, chỉ có khi đặt).
Ghi trong một MULTI nên Data API không bao giờ thấy chính sách nửa cũ nửa mới của một hệ thống.
Đối soát toàn bộ lúc khởi động và mỗi phút: Redis mất dữ liệu hay bị sửa tay thì tự lành; khoá lạ bị xóa.
"""

import json
import logging

from . import db
from .rt import redis

log = logging.getLogger("dap.policy")
REVOKED_TTL = 30 * 86400


async def _build(code: str) -> dict[str, tuple[dict, int | None]]:
    sysrow = await db.fetchrow("SELECT * FROM system WHERE code = %s", code)
    if not sysrow:
        return {}
    grants = await db.fetch(
        "SELECT g.api_name, g.rate_per_min, g.burst, g.concurrency, g.daily_quota FROM system_grant g "
        "JOIN api a ON a.name = g.api_name WHERE g.system_code = %s AND a.status = 'published' ORDER BY 1", code)
    apis = [g["api_name"] for g in grants]
    # Hạn mức riêng trên từng API (chỉ API có đặt): {api: {rpm, burst, conc, quota}}
    lim = {g["api_name"]: {k: v for k, v in (("rpm", g["rate_per_min"]), ("burst", g["burst"]),
                                             ("conc", g["concurrency"]), ("quota", g["daily_quota"])) if v}
           for g in grants if g["rate_per_min"] or g["concurrency"] or g["daily_quota"]}
    out: dict[str, tuple[dict, int | None]] = {}
    for c in await db.fetch("SELECT * FROM credential WHERE system_code = %s", code):
        if c["status"] == "revoked":
            st, ttl = "revoked", REVOKED_TTL
        elif sysrow["status"] == "suspended":
            st, ttl = "suspended", None
        else:
            st, ttl = "active", None
        p = {"sys": code, "st": st, "apis": apis, "rpm": sysrow["rate_per_min"], "burst": sysrow["burst"],
             "conc": sysrow["concurrency"], "quota": sysrow["daily_quota"], "ips": list(sysrow["ip_allow"] or [])}
        if lim:
            p["lim"] = lim
        if c["expires_at"] and c["status"] != "revoked":
            p["exp"] = int(c["expires_at"].timestamp())
        if sysrow["tokens_not_before"]:
            p["nbf"] = int(sysrow["tokens_not_before"].timestamp())
        out[c["client_id"]] = (p, ttl)
    return out


async def publish_system(code: str) -> int:
    entries = await _build(code)
    if not entries:
        return 0
    pipe = redis.pipeline(transaction=True)
    for cid, (p, ttl) in entries.items():
        pipe.set(f"dap:client:{cid}", json.dumps(p, separators=(",", ":")), ex=ttl)
    await pipe.execute()
    return len(entries)


async def publish_systems_using(api_name: str) -> None:
    for r in await db.fetch("SELECT DISTINCT system_code FROM system_grant WHERE api_name = %s", api_name):
        await publish_system(r["system_code"])


async def reconcile() -> dict:
    known: set[str] = set()
    for r in await db.fetch("SELECT code FROM system"):
        entries = await _build(r["code"])
        known |= set(entries)
        if entries:
            pipe = redis.pipeline(transaction=True)
            for cid, (p, ttl) in entries.items():
                pipe.set(f"dap:client:{cid}", json.dumps(p, separators=(",", ":")), ex=ttl)
            await pipe.execute()
    stray = []
    async for key in redis.scan_iter(match="dap:client:*", count=500):
        if key.split(":", 2)[2] not in known:
            stray.append(key)
    if stray:
        await redis.delete(*stray)
        log.warning("Xóa %d chính sách không có trong DB: %s", len(stray), stray[:5])
    return {"credentials": len(known), "removed": len(stray)}
