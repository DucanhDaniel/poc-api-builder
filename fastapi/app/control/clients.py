"""Client Keycloak để người dùng gọi API (OAuth2 client_credentials) — mỗi người MỘT client (23/12/2026).

  Tạo        DAPI tự tạo client `dapi-<user>` khi admin duyệt cho người đó API đầu tiên (ensure_client trong bước duyệt
             phiếu). Người dùng không tự tạo. Keycloak lỗi lúc duyệt thì job ensure_all tạo bù.
  Lấy về     Người dùng mở SSA › My API Access lấy client_id + client_secret. Secret KHÔNG lưu trong DAPI: mỗi lần xem,
             DAPI đọc từ Keycloak (Admin API) và ghi audit client.secret_viewed.
  Đổi secret Người dùng tự làm (nghi bị lộ): token cấp bằng secret cũ bị guard từ chối ngay (nbf).
  Thu hồi    Chỉ admin: guard chặn ngay theo Redis, Keycloak tắt client. Cấp client mới cho người đó: lần duyệt kế tiếp,
             hoặc admin bấm Issue client.
  Hạn        Client không có hạn: sống khi người dùng còn được gọi API; hết API thì client không gọi được gì (guard
             trả API_NOT_GRANTED). Token của client sống CLIENT_TOKEN_LIFESPAN_SEC.
Client mang danh tính người dùng: API chỉ chạy được những gì admin đã duyệt cho người đó, bằng quyền StarRocks của
người đó (dapi_runner + EXECUTE AS).
"""

import datetime as dt
import logging
import re
from typing import Optional

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from . import audit, db, policy
from . import settings as S
from .auth import User, require
from .kc import KeycloakError, kc

log = logging.getLogger("dapi.clients")
router = APIRouter(prefix="/portal/api", tags=["clients"])


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def client_policy() -> dict:
    return {"token_lifespan_sec": S.CLIENT_TOKEN_LIFESPAN_SEC, "token_url": f"{S.PUBLIC_API_URL}/oauth/token",
            "base_url": S.PUBLIC_API_URL, "ca_url": S.CA_URL}


def _view(c: dict) -> dict:
    return {k: c[k] for k in ("client_id", "username", "status", "created_at", "secret_at", "revoked_at",
                              "revoked_by", "last_used_at")}


def _client_id(username: str, n: int) -> str:
    base = f"{S.CLIENT_PREFIX}{re.sub(r'[^a-z0-9.-]', '-', username.lower())}"
    return base if n <= 1 else f"{base}-{n}"


async def _active(username: str) -> Optional[dict]:
    return await db.fetchrow("SELECT * FROM user_client WHERE username = %s AND status = 'active'", username)


async def _has_grants(username: str) -> bool:
    return bool(await db.fetchrow("SELECT 1 FROM user_grant WHERE username = %s LIMIT 1", username))


async def ensure_client(username: str, actor, request: Optional[Request] = None) -> Optional[dict]:
    """Người dùng có ít nhất một API mà chưa có client hiệu lực -> tạo client trên Keycloak. Trả client vừa tạo (None nếu
    đã có hoặc chưa có API nào). KeycloakError để người gọi quyết định (bước duyệt: báo admin; job tạo bù sau)."""
    if await _active(username) or not await _has_grants(username):
        return None
    n = (await db.fetchrow("SELECT count(*) AS n FROM user_client WHERE username = %s", username))["n"] + 1
    client_id = _client_id(username, n)
    while client_id in S.RESERVED_CLIENT_IDS or await db.fetchrow("SELECT 1 FROM user_client WHERE client_id = %s",
                                                                    client_id):
        n += 1
        client_id = _client_id(username, n)
    kc_id, _ = await kc.create_client(client_id, username, f"DAPI client of {username}")
    try:
        c = await db.fetchrow("INSERT INTO user_client (client_id, username, kc_id) VALUES (%s, %s, %s) RETURNING *",
                              client_id, username, kc_id)
    except psycopg.errors.UniqueViolation:     # tạo song song (duyệt + job cùng lúc): bỏ client thừa trên Keycloak
        await kc.delete_client(kc_id, client_id)
        return None
    await audit.write(actor, "client.created", "user", username, {"client_id": client_id}, request)
    await policy.publish_user(username)
    return _view(c)


async def ensure_all() -> None:
    """Job: người có API mà chưa từng có client (Keycloak lỗi lúc duyệt) -> tạo bù. Client bị admin thu hồi thì không
    tự tạo lại: chờ lần duyệt kế tiếp hoặc admin cấp."""
    for r in await db.fetch("SELECT DISTINCT g.username FROM user_grant g WHERE NOT EXISTS "
                            "(SELECT 1 FROM user_client c WHERE c.username = g.username)"):
        try:
            await ensure_client(r["username"], "system")
        except KeycloakError as e:
            log.warning("Chưa tạo được client cho %s: %s", r["username"], e)


# --------------------------------------------------------------------------- người dùng


@router.get("/me/client")
async def my_client(user: User = Depends(require("client.self"))) -> dict:
    c = await _active(user.username)
    last = None if c else await db.fetchrow(
        "SELECT * FROM user_client WHERE username = %s ORDER BY created_at DESC LIMIT 1", user.username)
    return {"client": _view(c) if c else None, "last": _view(last) if last else None,
            "has_grants": await _has_grants(user.username), "policy": client_policy()}


def _secret_response(c: dict, secret: str) -> dict:
    return {"ok": True, "client": _view(c), "client_id": c["client_id"], "client_secret": secret, **client_policy()}


async def _mine(user: User) -> dict:
    c = await _active(user.username)
    if not c:
        raise HTTPException(404, "You have no active client. One is created when an admin approves your first API.")
    return c


@router.post("/me/client/secret/reveal")
async def reveal_secret(request: Request, user: User = Depends(require("client.self"))) -> dict:
    c = await _mine(user)
    try:
        secret = await kc.get_secret(c["kc_id"], c["client_id"])
    except KeycloakError as e:
        raise HTTPException(502, f"Keycloak: {e}") from None
    await audit.write(user, "client.secret_viewed", "user", user.username, {"client_id": c["client_id"]}, request)
    return _secret_response(c, secret)


@router.post("/me/client/secret")
async def regenerate_secret(request: Request, user: User = Depends(require("client.self"))) -> dict:
    c = await _mine(user)
    try:
        secret = await kc.regenerate_secret(c["kc_id"], c["client_id"])
    except KeycloakError as e:
        raise HTTPException(502, f"Keycloak: {e}") from None
    # Token cấp bằng secret cũ hết hiệu lực từ giây này (guard so iat với nbf)
    c = await db.fetchrow("UPDATE user_client SET secret_at = now() WHERE client_id = %s RETURNING *", c["client_id"])
    await audit.write(user, "client.secret_regenerated", "user", user.username, {"client_id": c["client_id"]}, request)
    await policy.publish_user(user.username)
    return _secret_response(c, secret)


# --------------------------------------------------------------------------- admin


@router.get("/clients")
async def all_clients(username: str = "", user: User = Depends(require("grant.manage"))) -> dict:
    rows = await db.fetch("SELECT * FROM user_client WHERE (%s = '' OR username = %s) "
                          "ORDER BY username, (status = 'active') DESC, created_at DESC", username, username)
    return {"items": [_view(c) for c in rows], "policy": client_policy()}


@router.post("/users/{username}/client")
async def issue_client(username: str, request: Request, user: User = Depends(require("grant.manage"))) -> dict:
    """Cấp client mới (vd sau khi thu hồi client cũ vì lộ). Người dùng phải còn ít nhất một API."""
    if await _active(username):
        raise HTTPException(409, f"{username} already has an active client")
    if not await _has_grants(username):
        raise HTTPException(409, f"{username} has no approved API; a client is created on the first approval")
    try:
        c = await ensure_client(username, user, request)
    except KeycloakError as e:
        raise HTTPException(502, f"Keycloak: {e}") from None
    return {"ok": True, "client": c}


class RevokeIn(BaseModel):
    reason: str = Field("", max_length=500)


@router.post("/clients/{client_id}/revoke")
async def revoke_client(client_id: str, body: RevokeIn, request: Request,
                        user: User = Depends(require("grant.manage"))) -> dict:
    """Admin thu hồi. Guard chặn ngay; client trên Keycloak bị tắt (không cấp token mới)."""
    c = await db.fetchrow("SELECT * FROM user_client WHERE client_id = %s", client_id)
    if not c:
        raise HTTPException(404, "Client not found")
    if c["status"] == "revoked":
        return {"ok": True}
    await db.execute("UPDATE user_client SET status = 'revoked', revoked_at = now(), revoked_by = %s "
                     "WHERE client_id = %s", user.username, client_id)
    await policy.publish_user(c["username"])
    await audit.write(user, "client.revoked", "user", c["username"],
                      {"client_id": client_id, "reason": body.reason}, request)
    try:
        await kc.set_enabled(c["kc_id"], client_id, False)
    except KeycloakError as e:   # guard đã chặn; job dọn sẽ tắt lại
        log.warning("Chưa tắt được client %s trên Keycloak: %s", client_id, e)
    return {"ok": True}


async def cleanup_keycloak() -> None:
    """Job (giờ): client không còn hiệu lực -> tắt trên Keycloak (không cấp token mới), quá 30 ngày thì xóa khỏi
    Keycloak (giữ dòng trong DB cho audit, usage)."""
    for c in await db.fetch("SELECT * FROM user_client WHERE status <> 'active' AND NOT deleted_kc"):
        try:
            since = c["revoked_at"] or c["expires_at"] or c["created_at"]
            if since < _now() - dt.timedelta(days=30):
                await kc.delete_client(c["kc_id"], c["client_id"])
                await db.execute("UPDATE user_client SET deleted_kc = true WHERE client_id = %s", c["client_id"])
            else:
                await kc.set_enabled(c["kc_id"], c["client_id"], False)
        except KeycloakError as e:
            log.warning("Chưa tắt / xóa được client %s trên Keycloak: %s", c["client_id"], e)
