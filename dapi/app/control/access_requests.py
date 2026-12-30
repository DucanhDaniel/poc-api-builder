"""Phiếu yêu cầu (PYC) và quyền gọi API của người dùng (21/12/2026).

  Người dùng   xem danh mục -> gửi phiếu cho admin: các API cần, mỗi API kèm IP được gọi + tốc độ đề xuất + lý do;
               hoặc xin API mới (mô tả dữ liệu cần). Hủy được phiếu còn chờ duyệt.
  Admin        duyệt từng dòng (sửa được IP / tốc độ trước khi duyệt) hoặc từ chối. Xin API mới: admin tạo API từ SQL
               Editor (Share as API) rồi gắn API đó vào dòng của phiếu và duyệt.
  Khi duyệt    người dùng phải có sẵn tài khoản StarRocks (DAPI không tạo; thiếu thì 409, không duyệt gì)
               ghi user_grant -> cấp SELECT cho người dùng trên các bảng của API qua Ranger REST (policy "dapi: <bảng>")
               + cho dapi_runner impersonate người đó -> đẩy chính sách xuống Redis (guard thấy ngay).
               Ranger lỗi thì trả lại như trước khi duyệt, phiếu vẫn chờ.
"""

import ipaddress
import logging
import math
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from app import main as core

from . import access, audit, clients, db, policy
from .auth import User, require
from .catalog import table_info

log = logging.getLogger("dapi.requests")
router = APIRouter(prefix="/portal/api", tags=["requests"])
MAX_RPM = 6000


def cidrs(items: list[str]) -> list[str]:
    out: list[str] = []
    for raw in items:
        raw = (raw or "").strip()
        if not raw:
            continue
        try:
            net = str(ipaddress.ip_network(raw, strict=False))
        except ValueError:
            raise HTTPException(400, f"Invalid IP or CIDR: {raw}") from None
        if net in ("0.0.0.0/0", "::/0"):
            raise HTTPException(400, "Allowing every IP (0.0.0.0/0) is not permitted; list the IPs that will call")
        if net not in out:
            out.append(net)
    if not out:
        raise HTTPException(400, "List at least one IP or CIDR that will call the API")
    return out


def burst_of(rpm: int) -> int:
    """Burst mặc định: 1/10 tốc độ (tối thiểu 1): gọi dồn được vài request, không dồn được cả phút."""
    return max(1, min(rpm, math.ceil(rpm / 10)))


class ItemIn(BaseModel):
    api_name: str
    ip_allow: list[str]
    rate_per_min: int = Field(ge=1, le=MAX_RPM)


class NewApiIn(BaseModel):
    title: str = Field(min_length=3, max_length=120)
    description: str = Field(min_length=10, max_length=4000)   # dữ liệu cần, lọc theo gì, trả cột nào
    tables: list[str] = []
    ip_allow: list[str]
    rate_per_min: int = Field(ge=1, le=MAX_RPM)


class RequestIn(BaseModel):
    reason: str = Field(min_length=10, max_length=2000)
    items: list[ItemIn] = []
    new_api: Optional[NewApiIn] = None

    @field_validator("reason")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()


async def _published_visible(names: list[str]) -> dict[str, dict]:
    return {r["name"]: r for r in await db.fetch(
        "SELECT name, path, summary, visible FROM api WHERE name = ANY(%s) AND status = 'published'", names)}


@router.post("/requests")
async def create_request(body: RequestIn, request: Request, user: User = Depends(require("request.create"))) -> dict:
    if bool(body.items) == bool(body.new_api):
        raise HTTPException(400, "A request either lists existing APIs or asks for one new API")
    if body.items:
        names = [i.api_name for i in body.items]
        if len(set(names)) != len(names):
            raise HTTPException(400, "Each API can appear only once in a request")
        apis = await _published_visible(names)
        if bad := sorted(n for n in names if n not in apis or not apis[n]["visible"]):
            raise HTTPException(400, f"Not in the catalog: {', '.join(bad)}")
        busy = await db.fetch(
            "SELECT i.api_name, r.id FROM access_request_item i JOIN access_request r ON r.id = i.request_id "
            "WHERE r.requester = %s AND r.status = 'pending' AND i.status = 'pending' AND i.api_name = ANY(%s)",
            user.username, names)
        if busy:
            raise HTTPException(409, "Already waiting for approval: " + ", ".join(
                f"{b['api_name']} (request #{b['id']})" for b in busy))
        items = [(i.api_name, cidrs(i.ip_allow), i.rate_per_min) for i in body.items]
        kind, new_api = "access", None
    else:
        na = body.new_api
        tables = sorted({t.strip().lower() for t in na.tables if t.strip()})
        items = [(None, cidrs(na.ip_allow), na.rate_per_min)]
        kind = "new_api"
        new_api = {"title": na.title.strip(), "description": na.description.strip(), "tables": tables}
    async with db.transaction() as c:
        r = await db.fetchrow("INSERT INTO access_request (requester, requester_name, kind, reason, new_api) "
                              "VALUES (%s, %s, %s, %s, %s) RETURNING id", user.username, user.name or None, kind,
                              body.reason, db.jsonb(new_api) if new_api else None, conn=c)
        for api_name, ips, rpm in items:
            await db.execute("INSERT INTO access_request_item (request_id, api_name, ip_allow, rate_per_min) "
                             "VALUES (%s, %s, %s, %s)", r["id"], api_name, ips, rpm, conn=c)
        await audit.write(user, "request.created", "request", str(r["id"]),
                          {"kind": kind, "apis": [i[0] for i in items if i[0]], "new_api": new_api}, request, conn=c)
    return {"ok": True, "id": r["id"]}


async def _request(rid: int, conn=None, lock: bool = False) -> dict:
    r = await db.fetchrow("SELECT * FROM access_request WHERE id = %s" + (" FOR UPDATE" if lock else ""), rid,
                          conn=conn)
    if not r:
        raise HTTPException(404, "Request not found")
    return r


async def _items(rids: list[int]) -> dict[int, list[dict]]:
    out: dict[int, list[dict]] = {i: [] for i in rids}
    for it in await db.fetch(
            "SELECT i.*, a.path, a.summary, a.status AS api_status FROM access_request_item i "
            "LEFT JOIN api a ON a.name = i.api_name WHERE i.request_id = ANY(%s) ORDER BY i.id", rids):
        out[it["request_id"]].append(it)
    return out


@router.get("/requests")
async def list_requests(scope: str = "mine", status: str = "", limit: int = 100,
                        user: User = Depends(require("request.create"))) -> dict:
    """scope=mine: phiếu của mình; scope=all: mọi phiếu (admin)."""
    if scope == "all" and not user.can("request.review"):
        raise HTTPException(403, "Only administrators see every request")
    limit = max(1, min(limit, 500))
    rows = await db.fetch(
        "SELECT * FROM access_request WHERE (%s OR requester = %s) AND (%s = '' OR status = %s) "
        "ORDER BY (status = 'pending') DESC, created_at DESC LIMIT %s",
        scope == "all", user.username, status, status, limit)
    items = await _items([r["id"] for r in rows])
    counts = await db.fetchrow("SELECT count(*) FILTER (WHERE status = 'pending') AS pending FROM access_request "
                               "WHERE %s OR requester = %s", scope == "all", user.username)
    return {"items": [{**r, "items": items[r["id"]]} for r in rows], "pending": counts["pending"]}


@router.get("/requests/{rid}")
async def get_request(rid: int, user: User = Depends(require("request.create"))) -> dict:
    r = await _request(rid)
    if r["requester"] != user.username and not user.can("request.review"):
        raise HTTPException(404, "Request not found")
    items = (await _items([rid]))[rid]
    out = {**r, "items": items}
    if user.can("request.review"):
        # Ngữ cảnh cho người duyệt: bảng mỗi API đọc (sẽ cấp SELECT), quyền người này đang có
        names = [i["api_name"] for i in items if i["api_name"]]
        objs = await db.fetch("SELECT api_name, obj, kind FROM api_access WHERE api_name = ANY(%s) ORDER BY obj", names)
        out["tables"] = {n: [table_info(o["obj"], o["kind"]) for o in objs if o["api_name"] == n] for n in names}
        out["current_grants"] = await db.fetch(
            "SELECT api_name, rate_per_min, ip_allow, granted_at FROM user_grant WHERE username = %s ORDER BY api_name",
            r["requester"])
        if r["new_api"] and r["new_api"].get("tables"):
            out["new_api_tables"] = [table_info(t) for t in r["new_api"]["tables"]]
    return out


class CancelIn(BaseModel):
    note: str = ""


@router.post("/requests/{rid}/cancel")
async def cancel_request(rid: int, body: CancelIn, request: Request,
                         user: User = Depends(require("request.create"))) -> dict:
    async with db.transaction() as c:
        r = await _request(rid, c, lock=True)
        if r["requester"] != user.username:
            raise HTTPException(404, "Request not found")
        if r["status"] != "pending":
            raise HTTPException(409, "Only pending requests can be cancelled")
        await db.execute("UPDATE access_request SET status = 'cancelled', updated_at = now() WHERE id = %s", rid,
                         conn=c)
        await audit.write(user, "request.cancelled", "request", str(rid), {"note": body.note}, request, conn=c)
    return {"ok": True}


class Decision(BaseModel):
    item_id: int
    approve: bool
    api_name: Optional[str] = None          # xin API mới: API admin đã tạo cho phiếu này
    ip_allow: Optional[list[str]] = None    # bỏ trống = theo đề xuất
    rate_per_min: Optional[int] = Field(None, ge=1, le=MAX_RPM)
    note: str = ""


class ReviewIn(BaseModel):
    decisions: list[Decision]
    note: str = ""


async def _snapshot(username: str, names: list[str]) -> dict[str, Optional[dict]]:
    have = {r["api_name"]: r for r in await db.fetch(
        "SELECT * FROM user_grant WHERE username = %s AND api_name = ANY(%s)", username, names)}
    return {n: have.get(n) for n in names}


async def _restore(username: str, before: dict[str, Optional[dict]]) -> None:
    async with db.transaction() as c:
        for n, row in before.items():
            await db.execute("DELETE FROM user_grant WHERE username = %s AND api_name = %s", username, n, conn=c)
            if row:
                await db.execute(
                    "INSERT INTO user_grant (username, api_name, ip_allow, rate_per_min, burst, request_id, granted_by, "
                    "granted_at, updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    username, n, row["ip_allow"], row["rate_per_min"], row["burst"], row["request_id"],
                    row["granted_by"], row["granted_at"], row["updated_at"], conn=c)


@router.post("/requests/{rid}/review")
async def review_request(rid: int, body: ReviewIn, request: Request,
                         user: User = Depends(require("request.review"))) -> dict:
    r = await _request(rid)
    if r["status"] != "pending":
        raise HTTPException(409, f"Request is {r['status']}")
    items = {i["id"]: i for i in (await _items([rid]))[rid]}
    decided = {d.item_id: d for d in body.decisions}
    if set(decided) != set(items):
        raise HTTPException(400, "Decide every line of the request")
    username = r["requester"]
    plan: list[tuple[dict, Decision, str, list[str], int]] = []
    for iid, d in decided.items():
        it = items[iid]
        if not d.approve:
            continue
        name = it["api_name"] or (d.api_name or "").strip()
        if not name:
            raise HTTPException(400, "Pick the API you created for this request before approving it")
        api = (await _published_visible([name])).get(name)
        if not api:
            raise HTTPException(400, f"API {name} is not published")
        plan.append((it, d, name, cidrs(d.ip_allow if d.ip_allow is not None else it["ip_allow"]),
                     d.rate_per_min or it["rate_per_min"]))
    names = [p[2] for p in plan]
    if len(set(names)) != len(names):
        raise HTTPException(400, "The same API is approved twice")
    before = await _snapshot(username, names)
    if plan:
        async with db.transaction() as c:
            for it, d, name, ips, rpm in plan:
                await db.execute(
                    "INSERT INTO user_grant (username, api_name, ip_allow, rate_per_min, burst, request_id, granted_by) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (username, api_name) DO UPDATE SET "
                    "ip_allow = EXCLUDED.ip_allow, rate_per_min = EXCLUDED.rate_per_min, burst = EXCLUDED.burst, "
                    "request_id = EXCLUDED.request_id, granted_by = EXCLUDED.granted_by, updated_at = now()",
                    username, name, ips, rpm, burst_of(rpm), rid, user.username, conn=c)
        try:
            # SELECT trên bảng của API (Ranger REST) + dapi_runner impersonate người này
            synced = await access.sync_user(username, user.username)
        except core.ApiError as e:
            await _restore(username, before)
            try:
                await access.sync_user(username, user.username)
            except core.ApiError:
                log.exception("Không đưa được quyền StarRocks của %s về như trước", username)
            if e.body.code == "NO_DB_ACCOUNT":           # người dùng chưa có tài khoản StarRocks: DAPI không tạo
                raise HTTPException(409, f"Nothing was approved: {e.body.message}") from None
            raise HTTPException(502, f"Granting data access failed, nothing was approved: "
                                     f"{e.body.code}: {e.body.message}") from None
    else:
        synced = {"granted": [], "revoked": []}
    async with db.transaction() as c:
        for iid, d in decided.items():
            it = items[iid]
            p = next((x for x in plan if x[0]["id"] == iid), None)
            if p:
                await db.execute("UPDATE access_request_item SET status = 'approved', api_name = %s, ip_allow = %s, "
                                 "rate_per_min = %s, note = %s WHERE id = %s", p[2], p[3], p[4], d.note or None, iid,
                                 conn=c)
            else:
                await db.execute("UPDATE access_request_item SET status = 'rejected', note = %s WHERE id = %s",
                                 d.note or None, iid, conn=c)
        n_ok = len(plan)
        status = "approved" if n_ok == len(items) else ("rejected" if n_ok == 0 else "partial")
        await db.execute("UPDATE access_request SET status = %s, reviewed_by = %s, reviewed_at = now(), "
                         "review_note = %s, updated_at = now() WHERE id = %s", status, user.username,
                         body.note or None, rid, conn=c)
        await audit.write(user, f"request.{status}", "request", str(rid),
                          {"requester": username, "approved": [{"api": p[2], "ips": p[3], "rpm": p[4]} for p in plan],
                           "rejected": [items[i]["api_name"] for i, d in decided.items() if not d.approve],
                           "select_granted": synced["granted"], "note": body.note}, request, conn=c)
    await policy.publish_user(username)
    # API đầu tiên của người này: DAPI tạo client Keycloak (mỗi người một client). Lỗi Keycloak không làm hỏng duyệt:
    # job clients.ensure_all tạo bù.
    client, client_error = None, None
    if plan:
        try:
            client = await clients.ensure_client(username, user, request)
        except clients.KeycloakError as e:
            client_error = f"Keycloak: {e}"
            log.warning("Chưa tạo được client cho %s: %s", username, e)
    return {"ok": True, "status": status, "approved": names, "select_granted": synced["granted"],
            "client_created": client["client_id"] if client else None, "client_error": client_error}


# --------------------------------------------------------------------------- quyền gọi API của người dùng


async def _grants(username: Optional[str] = None, api: Optional[str] = None) -> list[dict]:
    return await db.fetch(
        "SELECT g.*, a.path, a.summary, a.status AS api_status, "
        "(SELECT COALESCE(v.spec->'delivery'->>'mode', 'both') FROM api_version v WHERE v.api_name = a.name "
        "   AND v.version = a.published_version) AS delivery, "
        "(SELECT max(ts) FROM usage_event u WHERE u.username = g.username AND u.api_name = g.api_name) AS last_call, "
        "(SELECT count(*) FROM usage_event u WHERE u.username = g.username AND u.api_name = g.api_name "
        "   AND u.ts > now() - interval '24 hours') AS calls_24h "
        "FROM user_grant g JOIN api a ON a.name = g.api_name "
        "WHERE (%s::text IS NULL OR g.username = %s) AND (%s::text IS NULL OR g.api_name = %s) "
        "ORDER BY g.username, g.api_name", username, username, api, api)


@router.get("/me/grants")
async def my_grants(user: User = Depends(require("client.self"))) -> dict:
    rows = await _grants(user.username)
    objs = await db.fetch("SELECT obj, kind FROM user_access WHERE username = %s ORDER BY obj", user.username)
    return {"items": rows, "tables": objs}


@router.get("/grants")
async def list_grants(username: str = "", api: str = "", user: User = Depends(require("grant.manage"))) -> dict:
    rows = await _grants(username or None, api or None)
    users = await db.fetch(
        "SELECT g.username, count(*) AS apis, "
        "(SELECT count(*) FROM user_client c WHERE c.username = g.username AND c.status = 'active') AS clients, "
        "(SELECT max(ts) FROM usage_event u WHERE u.username = g.username) AS last_call "
        "FROM user_grant g GROUP BY g.username ORDER BY g.username")
    return {"items": rows, "users": users}


class GrantPatch(BaseModel):
    ip_allow: Optional[list[str]] = None
    rate_per_min: Optional[int] = Field(None, ge=1, le=MAX_RPM)
    note: str = ""


@router.patch("/grants/{username}/{api_name}")
async def update_grant(username: str, api_name: str, body: GrantPatch, request: Request,
                       user: User = Depends(require("grant.manage"))) -> dict:
    row = await db.fetchrow("SELECT * FROM user_grant WHERE username = %s AND api_name = %s", username, api_name)
    if not row:
        raise HTTPException(404, "Grant not found")
    ips = cidrs(body.ip_allow) if body.ip_allow is not None else row["ip_allow"]
    rpm = body.rate_per_min or row["rate_per_min"]
    await db.execute("UPDATE user_grant SET ip_allow = %s, rate_per_min = %s, burst = %s, updated_at = now() "
                     "WHERE username = %s AND api_name = %s", ips, rpm, burst_of(rpm), username, api_name)
    await audit.write(user, "grant.updated", "user", username,
                      {"api": api_name, "before": {"ips": row["ip_allow"], "rpm": row["rate_per_min"]},
                       "after": {"ips": ips, "rpm": rpm}, "note": body.note}, request)
    await policy.publish_user(username)
    return {"ok": True}


class RevokeIn(BaseModel):
    reason: str = Field(min_length=3, max_length=500)


@router.post("/grants/{username}/{api_name}/revoke")
async def revoke_grant(username: str, api_name: str, body: RevokeIn, request: Request,
                       user: User = Depends(require("grant.manage"))) -> dict:
    row = await db.fetchrow("SELECT * FROM user_grant WHERE username = %s AND api_name = %s", username, api_name)
    if not row:
        raise HTTPException(404, "Grant not found")
    await db.execute("DELETE FROM user_grant WHERE username = %s AND api_name = %s", username, api_name)
    await policy.publish_user(username)            # guard chặn ngay, trước khi Ranger kịp thu SELECT
    try:
        synced = await access.sync_user(username, user.username)
    except core.ApiError as e:
        log.error("Thu quyền API %s của %s: chưa thu được SELECT trên StarRocks: %s", api_name, username, e.body.message)
        synced = {"revoked": [], "error": f"{e.body.code}: {e.body.message}"}
    await audit.write(user, "grant.revoked", "user", username,
                      {"api": api_name, "reason": body.reason, "select_revoked": synced.get("revoked")}, request)
    return {"ok": True, **{k: v for k, v in synced.items() if k in ("revoked", "error")}}
