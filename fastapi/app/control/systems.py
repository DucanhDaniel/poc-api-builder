"""Hệ thống kết nối (bên gọi Data API): thông tin đầu mối, API được cấp, hạn mức, IP được phép, credential.

Khác Fusio:
- Hạn mức gắn với HỆ THỐNG, mọi credential của hệ thống dùng chung, nên đổi credential không làm mất hạn mức.
- Đổi credential có thời gian chồng lấn (credential cũ còn chạy N ngày rồi tự hết hạn), không phải tạo app mới.
- Thu hồi/khóa có hiệu lực ngay với cả token còn hạn (Data API đọc chính sách mỗi request).
- Secret chỉ hiện một lần lúc tạo; portal không lưu và không có API đọc lại secret.
- IP allow-list được KIỂM ở Data API, không chỉ ghi nhận.
"""

import datetime as dt
import ipaddress
import logging
import re
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app import main as core

from . import access, audit, db, policy
from . import settings as S
from .auth import User, require
from .kc import KeycloakError, kc
from .rt import http

log = logging.getLogger("dap.systems")

router = APIRouter(prefix="/portal/api/systems", tags=["systems"])
CODE_RE = re.compile(r"^[a-z][a-z0-9-]{2,30}$")


class Plan(BaseModel):
    rate_per_min: int = Field(ge=1, le=100000)
    burst: int = Field(ge=1, le=10000)
    concurrency: int = Field(ge=1, le=200)
    daily_quota: Optional[int] = Field(None, ge=1)


class SystemIn(BaseModel):
    code: str
    name: str
    contact: str = ""
    email: str = ""
    note: str = ""
    ip_allow: list[str] = []
    apis: list[str] = []
    plan: Plan


class SystemPatch(BaseModel):
    name: Optional[str] = None
    contact: Optional[str] = None
    email: Optional[str] = None
    note: Optional[str] = None
    ip_allow: Optional[list[str]] = None
    plan: Optional[Plan] = None


def _cidrs(items: list[str]) -> list[str]:
    out = []
    for raw in items:
        raw = raw.strip()
        if not raw:
            continue
        try:
            out.append(str(ipaddress.ip_network(raw, strict=False)))
        except ValueError:
            raise HTTPException(400, f"Invalid IP or CIDR: {raw}") from None
    return out


async def _system_or_404(code: str, conn=None, lock: bool = False) -> dict:
    row = await db.fetchrow("SELECT * FROM system WHERE code = %s" + (" FOR UPDATE" if lock else ""), code, conn=conn)
    if not row:
        raise HTTPException(404, f"System {code} not found")
    return row


async def _check_apis(apis: list[str]) -> list[str]:
    apis = sorted(set(apis))
    if not apis:
        return []
    rows = await db.fetch("SELECT name FROM api WHERE name = ANY(%s) AND status = 'published'", apis)
    if missing := sorted(set(apis) - {r["name"] for r in rows}):
        raise HTTPException(400, f"Unknown or unpublished APIs: {missing}")
    return apis


def handover_text(system: dict, client_id: str, secret: str, apis: list[dict]) -> str:
    lines = [
        f"DATA API CREDENTIALS — {system['name']} · {system['code']}",
        f"Issued: {dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M UTC}",
        "",
        "1. Credentials, OAuth2 client_credentials. Keep the secret confidential; it is shown only once.",
        f"   client_id     : {client_id}",
        f"   client_secret : {secret}",
        f"   Token endpoint: {S.TOKEN_URL}",
        f"   CA certificate: {S.CA_URL}  Add it to your trust store; do not disable certificate verification.",
        "",
        "2. Get a token. Tokens last 5 minutes: cache and reuse them, and request a new one before expiry, not per request.",
        f"   curl --cacert ca.crt -u '{client_id}:<secret>' -d grant_type=client_credentials {S.TOKEN_URL}",
        "",
        "3. Call the APIs with header Authorization: Bearer <access_token>",
    ]
    for a in apis:
        lines.append(f"   GET {S.PUBLIC_API_URL}{a['path']}   {a['name']}" + (f" · {a['summary']}" if a.get("summary") else ""))
    own = [a for a in apis if a.get("rate_per_min") or a.get("concurrency") or a.get("daily_quota")]
    lines += [
        "",
        f"4. Limits, shared by all your APIs: {limits_text(system)}.",
        *([f"   Additional limits per API:"] + [f"     {a['name']}: {limits_text(a)}" for a in own] if own else []),
        "   Over the limit you get 429 with Retry-After in seconds. Wait that long before retrying.",
        "   Allowed IPs: " + (", ".join(system.get("ip_allow") or []) or "any"),
        "",
        "5. Errors:",
        "   401  invalid or expired token, or revoked credential",
        "   403  API not granted, IP not allowed, or system suspended",
        "   429  rate limit exceeded",
        "   400  invalid parameters; the response body explains the problem",
        "   503  API_BUSY or DB_BUSY; retry after Retry-After",
        "   422  QUERY_RESOURCE_LIMIT; narrow the date range or filters, an identical retry will fail again",
        f"   The OpenAPI spec for your APIs is available from the administrator as {system['code']}-openapi.json",
    ]
    return "\n".join(lines) + "\n"


def limits_text(x: dict) -> str:
    parts = []
    if x.get("rate_per_min"):
        parts.append(f"{x['rate_per_min']} requests/min, burst {x['burst']}")
    if x.get("concurrency"):
        parts.append(f"{x['concurrency']} concurrent")
    if x.get("daily_quota"):
        parts.append(f"{x['daily_quota']} requests/day")
    return ", ".join(parts)


async def _new_credential(system: dict, actor: User, conn) -> tuple[str, str]:
    n = (await db.fetchrow("SELECT count(*) AS n FROM credential WHERE system_code = %s", system["code"],
                           conn=conn))["n"] + 1
    client_id = f"{S.CRED_PREFIX}{system['code']}-{n}"
    kc_id, secret = await kc.create_client(client_id, f"Data API: {system['name']}")
    try:
        await db.execute("INSERT INTO credential (client_id, system_code, kc_id, status, created_by) "
                         "VALUES (%s, %s, %s, 'active', %s)", client_id, system["code"], kc_id, actor.username,
                         conn=conn)
    except Exception:
        await kc.delete_client(kc_id, client_id)  # không để lại client mồ côi trong Keycloak
        raise
    return client_id, secret


async def _granted_apis(code: str) -> list[dict]:
    return await db.fetch("SELECT a.name, a.path, a.summary, a.status, g.rate_per_min, g.burst, g.concurrency, "
                          "g.daily_quota FROM system_grant g JOIN api a ON a.name = g.api_name "
                          "WHERE g.system_code = %s ORDER BY a.path", code)


@router.get("")
async def list_systems(user: User = Depends(require("system.read"))) -> dict:
    rows = await db.fetch("""
        SELECT s.*, (SELECT count(*) FROM system_grant g WHERE g.system_code = s.code) AS api_count,
               (SELECT count(*) FROM credential c WHERE c.system_code = s.code AND c.status <> 'revoked') AS cred_active,
               (SELECT max(last_used_at) FROM credential c WHERE c.system_code = s.code) AS last_call,
               (SELECT count(*) FROM usage_event u WHERE u.system_code = s.code
                  AND u.ts > now() - interval '24 hours') AS calls_24h,
               (SELECT count(*) FROM usage_event u WHERE u.system_code = s.code AND u.status = 429
                  AND u.ts > now() - interval '24 hours') AS throttled_24h
        FROM system s ORDER BY s.status, s.code""")
    return {"items": rows}


@router.get("/{code}")
async def get_system(code: str, user: User = Depends(require("system.read"))) -> dict:
    system = await _system_or_404(code)
    creds = await db.fetch("SELECT client_id, status, created_by, created_at, expires_at, revoked_at, revoked_by, "
                           "last_used_at FROM credential WHERE system_code = %s ORDER BY created_at DESC", code)
    db_access = await db.fetch("SELECT obj, kind, granted_at FROM system_access WHERE system_code = %s ORDER BY obj",
                               code)
    ranger = access.ranger_mode()
    if ranger:  # mỗi đối tượng là một policy Ranger "dap: <đối tượng>" (một item cho mỗi hệ thống)
        db_access = [{**r, "policy": access.policy_name(r["obj"])} for r in db_access]
    return {"system": system, "apis": await _granted_apis(code), "credentials": creds,
            "db_user": core.system_user(code), "db_access": db_access,
            "access_backend": "ranger" if ranger else "native"}


@router.post("")
async def create_system(body: SystemIn, request: Request, user: User = Depends(require("system.manage"))) -> dict:
    if not CODE_RE.match(body.code):
        raise HTTPException(400, "System code must be 3–31 lowercase letters, digits or hyphens and start with a letter")
    if not body.name.strip():
        raise HTTPException(400, "System name is required")
    if body.plan.burst > max(body.plan.rate_per_min, 1):
        raise HTTPException(400, "Burst cannot exceed requests per minute")
    if body.apis and not user.can("api.grant"):   # tạo hệ thống kèm API = mở dữ liệu, cần quyền gán API
        raise HTTPException(403, f"Role {', '.join(user.roles)} lacks permission api.grant")
    ips = _cidrs(body.ip_allow)
    apis = await _check_apis(body.apis)
    async with db.transaction() as c:
        if await db.fetchrow("SELECT 1 FROM system WHERE code = %s", body.code, conn=c):
            raise HTTPException(409, f"System {body.code} already exists")
        await db.execute(
            "INSERT INTO system (code, name, contact, email, note, ip_allow, rate_per_min, burst, concurrency, "
            "daily_quota, created_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            body.code, body.name.strip(), body.contact, body.email, body.note, ips, body.plan.rate_per_min,
            body.plan.burst, body.plan.concurrency, body.plan.daily_quota, user.username, conn=c)
        for a in apis:
            await db.execute("INSERT INTO system_grant (system_code, api_name, granted_by) VALUES (%s, %s, %s)",
                             body.code, a, user.username, conn=c)
        system = await _system_or_404(body.code, c)
        try:
            client_id, secret = await _new_credential(system, user, c)
        except KeycloakError as e:
            raise HTTPException(502, f"Keycloak: {e}") from None
        await audit.write(user, "system.created", "system", body.code,
                          {"apis": apis, "plan": body.plan.model_dump(), "ip_allow": ips, "credential": client_id},
                          request, conn=c)
    db_error = await _sync_db(body.code, user)   # user StarRocks của hệ thống + quyền trên bảng của các API được cấp
    await policy.publish_system(body.code)
    granted = await _granted_apis(body.code)
    return {"ok": True, "client_id": client_id, "client_secret": secret, "db_error": db_error,
            "handover": handover_text(system, client_id, secret, granted)}


@router.patch("/{code}")
async def update_system(code: str, body: SystemPatch, request: Request,
                        user: User = Depends(require("system.manage"))) -> dict:
    async with db.transaction() as c:
        before = await _system_or_404(code, c, lock=True)
        sets, args, changes = [], [], {}
        for f in ("name", "contact", "email", "note"):
            v = getattr(body, f)
            if v is not None and v != before[f]:
                sets.append(f"{f} = %s"), args.append(v)
                changes[f] = {"before": before[f], "after": v}
        if body.ip_allow is not None:
            ips = _cidrs(body.ip_allow)
            if ips != list(before["ip_allow"] or []):
                sets.append("ip_allow = %s"), args.append(ips)
                changes["ip_allow"] = {"before": before["ip_allow"], "after": ips}
        if body.plan is not None:
            if body.plan.burst > body.plan.rate_per_min:
                raise HTTPException(400, "Burst cannot exceed requests per minute")
            for f, v in body.plan.model_dump().items():
                if v != before[f]:
                    sets.append(f"{f} = %s"), args.append(v)
                    changes[f] = {"before": before[f], "after": v}
        if not sets:
            return {"ok": True, "changed": {}}
        await db.execute(f"UPDATE system SET {', '.join(sets)}, updated_at = now() WHERE code = %s", *args, code,
                         conn=c)
        await audit.write(user, "system.updated", "system", code, changes, request, conn=c)
    await policy.publish_system(code)
    return {"ok": True, "changed": changes}


class ApisIn(BaseModel):
    apis: list[str]


@router.put("/{code}/apis")
async def set_apis(code: str, body: ApisIn, request: Request, user: User = Depends(require("api.grant"))) -> dict:
    apis = await _check_apis(body.apis)
    before = await access.system_desired(code)
    async with db.transaction() as c:
        await _system_or_404(code, c, lock=True)
        current = {r["api_name"] for r in await db.fetch("SELECT api_name FROM system_grant WHERE system_code = %s",
                                                         code, conn=c)}
        added, removed = sorted(set(apis) - current), sorted(current - set(apis))
        for a in removed:
            await db.execute("DELETE FROM system_grant WHERE system_code = %s AND api_name = %s", code, a, conn=c)
        for a in added:
            await db.execute("INSERT INTO system_grant (system_code, api_name, granted_by) VALUES (%s, %s, %s)",
                             code, a, user.username, conn=c)
        if added or removed:
            await audit.write(user, "system.apis_changed", "system", code, {"added": added, "removed": removed},
                              request, conn=c)
    # Cấp quyền StarRocks cho API mới TRƯỚC khi guard cho gọi; thu quyền của API bị rút SAU khi guard đã chặn
    db_error = await _sync_db(code, user, extra=before)
    await policy.publish_system(code)
    db_error = await _sync_db(code, user) or db_error
    return {"ok": True, "added": added, "removed": removed, "db_error": db_error}


class GrantLimits(BaseModel):
    """Hạn mức riêng của hệ thống trên một API; None = không đặt (chỉ áp hạn mức chung của hệ thống)."""
    rate_per_min: Optional[int] = Field(None, ge=1, le=100000)
    burst: Optional[int] = Field(None, ge=1, le=10000)
    concurrency: Optional[int] = Field(None, ge=1, le=200)
    daily_quota: Optional[int] = Field(None, ge=1)


@router.put("/{code}/apis/{api_name}/limits")
async def set_api_limits(code: str, api_name: str, body: GrantLimits, request: Request,
                         user: User = Depends(require("api.grant"))) -> dict:
    """Hạn mức của hệ thống trên riêng API này, kiểm THÊM vào hạn mức chung của hệ thống (cả hai phải qua). Không
    được rộng hơn hạn mức chung: rộng hơn thì không có tác dụng và dễ làm người đọc hiểu sai."""
    b = body.model_dump()
    if b["burst"] and not b["rate_per_min"]:
        raise HTTPException(400, "Set requests per minute together with burst")
    async with db.transaction() as c:
        sy = await _system_or_404(code, c, lock=True)
        g = await db.fetchrow("SELECT rate_per_min, burst, concurrency, daily_quota FROM system_grant "
                              "WHERE system_code = %s AND api_name = %s FOR UPDATE", code, api_name, conn=c)
        if not g:
            raise HTTPException(404, f"{api_name} is not granted to {code}")
        if b["rate_per_min"]:
            b["burst"] = b["burst"] or min(sy["burst"], b["rate_per_min"])
            if b["burst"] > b["rate_per_min"]:
                raise HTTPException(400, "Burst cannot exceed requests per minute")
        for f, label in (("rate_per_min", "Requests per minute"), ("burst", "Burst"),
                         ("concurrency", "Concurrent requests"), ("daily_quota", "Daily quota")):
            if b[f] and sy[f] and b[f] > sy[f]:
                raise HTTPException(400, f"{label} for {api_name} ({b[f]}) cannot exceed the system limit ({sy[f]})")
        changes = {f: {"before": g[f], "after": b[f]} for f in b if b[f] != g[f]}
        if not changes:
            return {"ok": True, "changed": {}}
        await db.execute("UPDATE system_grant SET rate_per_min = %s, burst = %s, concurrency = %s, daily_quota = %s "
                         "WHERE system_code = %s AND api_name = %s", b["rate_per_min"], b["burst"], b["concurrency"],
                         b["daily_quota"], code, api_name, conn=c)
        await audit.write(user, "system.api_limits_changed", "system", code, {"api": api_name, **changes}, request,
                          conn=c)
    await policy.publish_system(code)
    return {"ok": True, "changed": changes}


async def _sync_db(code: str, user: User, extra: Optional[dict] = None) -> Optional[str]:
    try:
        await access.sync_system(code, user.username, extra)
        return None
    except core.ApiError as e:
        log.exception("Chưa đồng bộ được quyền StarRocks của hệ thống %s", code)
        return f"StarRocks access sync failed ({e.body.code}); it will be retried automatically"


class StatusIn(BaseModel):
    reason: str = ""


@router.post("/{code}/suspend")
async def suspend(code: str, body: StatusIn, request: Request, user: User = Depends(require("system.manage"))) -> dict:
    if not body.reason.strip():
        raise HTTPException(400, "A reason is required")
    async with db.transaction() as c:
        s = await _system_or_404(code, c, lock=True)
        if s["status"] == "suspended":
            return {"ok": True}
        await db.execute("UPDATE system SET status = 'suspended', updated_at = now() WHERE code = %s", code, conn=c)
        await audit.write(user, "system.suspended", "system", code, {"reason": body.reason}, request, conn=c)
    await policy.publish_system(code)
    return {"ok": True}


@router.post("/{code}/resume")
async def resume(code: str, body: StatusIn, request: Request, user: User = Depends(require("system.manage"))) -> dict:
    async with db.transaction() as c:
        await _system_or_404(code, c, lock=True)
        await db.execute("UPDATE system SET status = 'active', updated_at = now() WHERE code = %s", code, conn=c)
        await audit.write(user, "system.resumed", "system", code, {"reason": body.reason}, request, conn=c)
    await policy.publish_system(code)
    return {"ok": True}


@router.post("/{code}/revoke-tokens")
async def revoke_tokens(code: str, body: StatusIn, request: Request,
                        user: User = Depends(require("system.manage"))) -> dict:
    """Vô hiệu mọi token đã cấp trước thời điểm này (nghi lộ token), credential vẫn dùng được để xin token mới."""
    async with db.transaction() as c:
        await _system_or_404(code, c, lock=True)
        await db.execute("UPDATE system SET tokens_not_before = now(), updated_at = now() WHERE code = %s", code,
                         conn=c)
        await audit.write(user, "system.tokens_revoked", "system", code, {"reason": body.reason}, request, conn=c)
    await policy.publish_system(code)
    return {"ok": True}


class RotateIn(BaseModel):
    grace_days: int = Field(7, ge=0, le=90)


@router.post("/{code}/credentials")
async def rotate(code: str, body: RotateIn, request: Request, user: User = Depends(require("system.manage"))) -> dict:
    """Cấp credential mới. Credential đang dùng chuyển sang 'expiring', hết hạn sau grace_days (0 = thu hồi ngay)."""
    async with db.transaction() as c:
        system = await _system_or_404(code, c, lock=True)
        old = await db.fetch("SELECT client_id, kc_id FROM credential WHERE system_code = %s AND status = 'active'",
                             code, conn=c)
        try:
            client_id, secret = await _new_credential(system, user, c)
        except KeycloakError as e:
            raise HTTPException(502, f"Keycloak: {e}") from None
        expires = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=body.grace_days)
        for o in old:
            if body.grace_days == 0:
                await db.execute("UPDATE credential SET status = 'revoked', revoked_at = now(), revoked_by = %s "
                                 "WHERE client_id = %s", user.username, o["client_id"], conn=c)
            else:
                await db.execute("UPDATE credential SET status = 'expiring', expires_at = %s WHERE client_id = %s",
                                 expires, o["client_id"], conn=c)
        await audit.write(user, "system.credential_rotated", "system", code,
                          {"new": client_id, "old": [o["client_id"] for o in old], "grace_days": body.grace_days},
                          request, conn=c)
    if body.grace_days == 0:
        for o in old:
            try:
                await kc.set_enabled(o["kc_id"], o["client_id"], False)
            except KeycloakError:
                pass  # Data API đã chặn qua chính sách; job đối soát sẽ thử tắt lại
    await policy.publish_system(code)
    return {"ok": True, "client_id": client_id, "client_secret": secret,
            "handover": handover_text(system, client_id, secret, await _granted_apis(code)),
            "old_expire_at": None if body.grace_days == 0 else expires}


@router.post("/{code}/credentials/{client_id}/revoke")
async def revoke(code: str, client_id: str, body: StatusIn, request: Request,
                 user: User = Depends(require("system.manage"))) -> dict:
    async with db.transaction() as c:
        cred = await db.fetchrow("SELECT * FROM credential WHERE client_id = %s AND system_code = %s FOR UPDATE",
                                 client_id, code, conn=c)
        if not cred:
            raise HTTPException(404, "Credential not found")
        if cred["status"] == "revoked":
            return {"ok": True}
        await db.execute("UPDATE credential SET status = 'revoked', revoked_at = now(), revoked_by = %s "
                         "WHERE client_id = %s", user.username, client_id, conn=c)
        await audit.write(user, "system.credential_revoked", "system", code,
                          {"client_id": client_id, "reason": body.reason}, request, conn=c)
    await policy.publish_system(code)          # Data API chặn ngay, kể cả token còn hạn
    try:
        await kc.set_enabled(cred["kc_id"], client_id, False)  # không xin được token mới
    except KeycloakError:
        pass
    return {"ok": True}


@router.get("/{code}/openapi")
async def system_openapi(code: str, user: User = Depends(require("system.read"))) -> dict:
    """OpenAPI chỉ gồm các API hệ thống được cấp, server = URL công khai: kèm file bàn giao."""
    await _system_or_404(code)
    paths = {a["path"] for a in await _granted_apis(code)}
    spec = (await http.get(f"{S.DATA_API_URL}/openapi.json")).json()
    spec["paths"] = {p: v for p, v in spec.get("paths", {}).items() if p in paths}
    spec["servers"] = [{"url": S.PUBLIC_API_URL}]
    spec.setdefault("info", {})["title"] = f"Data API — {code}"
    return spec
