"""Đẩy chính sách từ Postgres (nguồn sự thật) xuống Redis (guard của Data API đọc mỗi request).

Một khoá cho mỗi client Keycloak: dapi:client:<client_id> ->
  {u: người dùng, st: active | expired | revoked, exp: hạn của client (epoch giây; None = không hạn, từ 23/12),
   nbf: lần đặt secret gần nhất
   (token cấp trước đó bị từ chối), g: {api: {rpm, burst, ips}}}
Client đã thu hồi / hết hạn vẫn giữ REVOKED_TTL để guard trả đúng lý do (CLIENT_REVOKED, CLIENT_EXPIRED). Mọi client
của một người dùng ghi trong một MULTI: guard không bao giờ thấy quyền nửa cũ nửa mới.
Đối soát toàn bộ lúc khởi động và mỗi phút: Redis mất dữ liệu hay bị sửa tay thì tự lành; khoá lạ bị xóa.
"""

import json
import logging
import time

from . import db
from .rt import redis

log = logging.getLogger("dapi.policy")
REVOKED_TTL = 30 * 86400


def redis_key(client_id: str) -> str:
    return f"dapi:client:{client_id}"


async def grants_of(username: str) -> dict[str, dict]:
    rows = await db.fetch(
        "SELECT g.api_name, g.rate_per_min, g.burst, g.ip_allow FROM user_grant g JOIN api a ON a.name = g.api_name "
        "WHERE g.username = %s AND a.status = 'published' ORDER BY 1", username)
    return {r["api_name"]: {"rpm": r["rate_per_min"], "burst": r["burst"], "ips": list(r["ip_allow"] or [])}
            for r in rows}


async def _build(username: str) -> dict[str, tuple[dict, int | None]]:
    """{client_id: (chính sách, TTL giây hoặc None)} của mọi client của người dùng."""
    g = await grants_of(username)
    now = time.time()
    out: dict[str, tuple[dict, int | None]] = {}
    for c in await db.fetch("SELECT * FROM user_client WHERE username = %s", username):
        exp = int(c["expires_at"].timestamp()) if c["expires_at"] else None
        if c["status"] == "revoked":
            st, ttl = "revoked", int((c["revoked_at"].timestamp() if c["revoked_at"] else now) + REVOKED_TTL - now)
        elif c["status"] == "expired" or (exp is not None and exp <= now):
            st, ttl = "expired", int((exp or now) + REVOKED_TTL - now)
        else:
            st, ttl = "active", None                           # client không hạn; đối soát mỗi phút giữ đúng
        if ttl is not None and ttl <= 0:
            continue
        out[c["client_id"]] = ({"u": username, "st": st, "exp": exp, "nbf": int(c["secret_at"].timestamp()),
                                "g": g if st == "active" else {}}, ttl)
    return out


async def _write(entries: dict[str, tuple[dict, int | None]]) -> None:
    pipe = redis.pipeline(transaction=True)
    for cid, (p, ttl) in entries.items():
        pipe.set(redis_key(cid), json.dumps(p, separators=(",", ":")), ex=ttl)
    await pipe.execute()


async def publish_user(username: str) -> int:
    entries = await _build(username)
    if entries:
        await _write(entries)
    return len(entries)


async def publish_users_using(api_name: str) -> None:
    for r in await db.fetch("SELECT DISTINCT username FROM user_grant WHERE api_name = %s", api_name):
        await publish_user(r["username"])


async def forget(client_id: str) -> None:
    await redis.delete(redis_key(client_id))


async def reconcile() -> dict:
    known: set[str] = set()
    for r in await db.fetch("SELECT DISTINCT username FROM user_client"):
        entries = await _build(r["username"])
        known |= {redis_key(cid) for cid in entries}
        if entries:
            await _write(entries)
    stray = [k async for k in redis.scan_iter(match="dapi:client:*", count=500) if k not in known]
    if stray:
        await redis.delete(*stray)
        log.warning("Xóa %d chính sách không có trong DB", len(stray))
    return {"clients": len(known), "removed": len(stray)}
