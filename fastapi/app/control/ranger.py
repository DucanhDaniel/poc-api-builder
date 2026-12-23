"""Client REST của Apache Ranger Admin (profile ranger): mọi quyền đọc trên StarRocks là policy Ranger.

Dùng chung cho:
  - ranger_bootstrap: nạp servicedef + dịch vụ "starrocks", đồng bộ user/nhóm LDAP, policy nền;
  - control plane (access.py, DAPI_ACCESS_BACKEND=ranger): policy cho user StarRocks của từng hệ thống gọi API.

API dùng: public v2 (/service/public/v2/api/...) cho servicedef/dịch vụ/policy; /service/xusers/... cho user/nhóm.
"""

import logging
import os
import secrets
from typing import Any, Optional
from urllib.parse import quote

import httpx

log = logging.getLogger("dapi.ranger")

URL = os.getenv("RANGER_URL", "http://ranger-admin:6080").rstrip("/")
SERVICE = os.getenv("RANGER_SERVICE", "starrocks")
# Tài khoản Ranger riêng của DAPI (ranger_bootstrap tạo, vai trò ROLE_SYS_ADMIN), không dùng admin
USER = os.getenv("RANGER_USER", "dapi-control-plane")
PASSWORD = os.getenv("DAPI_RANGER_PASSWORD", "")

V2 = "/service/public/v2/api"
# Nhãn trên mọi policy DAPI tạo: SSA / Ranger UI lọc theo nhãn để biết policy nào do DAPI quản lý
LABEL = "dapi-managed"

# Loại đối tượng (api_access.kind) -> resource của servicedef starrocks
RESOURCE_OF_KIND = {"TABLE": "table", "VIEW": "view", "MATERIALIZED VIEW": "materialized_view"}


class RangerError(Exception):
    pass


def enabled() -> bool:
    return bool(PASSWORD)


def client(user: Optional[str] = None, password: Optional[str] = None, timeout: float = 15) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=URL, auth=(user or USER, password if password is not None else PASSWORD),
                             headers={"Accept": "application/json"}, timeout=timeout)


def _check(r: httpx.Response, *ok: int) -> Any:
    if r.status_code not in (ok or (200,)):
        raise RangerError(f"Ranger {r.request.method} {r.request.url.path} -> {r.status_code}: {r.text[:300]}")
    return r.json() if r.content and "json" in r.headers.get("content-type", "") else None


# --------------------------------------------------------------------------- policy


async def get_policy(c: httpx.AsyncClient, name: str, service: str = SERVICE) -> Optional[dict]:
    r = await c.get(f"{V2}/service/{quote(service, safe='')}/policy/{quote(name, safe='')}")
    if r.status_code in (400, 404) or (r.status_code == 200 and not r.content):
        return None
    return _check(r)


async def list_policies(c: httpx.AsyncClient, service: str = SERVICE, **filters) -> list[dict]:
    """filters theo SearchFilter của Ranger: policyLabelsPartial, user, group, policyNamePartial, ..."""
    r = await c.get(f"{V2}/service/{quote(service, safe='')}/policy", params={k: v for k, v in filters.items() if v})
    return _check(r) or []


async def upsert_policy(c: httpx.AsyncClient, policy: dict) -> dict:
    """Tạo hoặc thay policy theo tên (tên là khóa: DAPI đặt tên có quy tắc, xem access._policy_name)."""
    have = await get_policy(c, policy["name"], policy.get("service", SERVICE))
    body = {"service": SERVICE, "isEnabled": True, "isAuditEnabled": True, **policy}
    if have is None:
        return _check(await c.post(f"{V2}/policy", json=body))
    body["id"] = have["id"]
    return _check(await c.put(f"{V2}/policy/{have['id']}", json=body))


async def delete_policy(c: httpx.AsyncClient, policy_id: int) -> None:
    _check(await c.delete(f"{V2}/policy/{policy_id}"), 200, 204, 404)


def same_policy(a: dict, b: dict) -> bool:
    """So phần có nghĩa của hai policy (bỏ id, guid, version, thời điểm...)."""
    keys = ("resources", "policyItems", "description", "policyLabels", "isEnabled")

    def norm(p):
        out = {k: p.get(k) for k in keys}
        out["policyLabels"] = sorted(out["policyLabels"] or [])
        out["resources"] = {k: {"values": sorted(v.get("values") or []), "isExcludes": bool(v.get("isExcludes")),
                                "isRecursive": bool(v.get("isRecursive"))} for k, v in (p.get("resources") or {}).items()}
        out["policyItems"] = [{"users": sorted(i.get("users") or []), "groups": sorted(i.get("groups") or []),
                               "roles": sorted(i.get("roles") or []), "delegateAdmin": bool(i.get("delegateAdmin")),
                               "accesses": sorted((x["type"], bool(x.get("isAllowed", True))) for x in i.get("accesses") or [])}
                              for i in p.get("policyItems") or []]
        return out

    return norm(a) == norm(b)


# --------------------------------------------------------------------------- user / nhóm


async def get_user(c: httpx.AsyncClient, name: str) -> Optional[dict]:
    r = await c.get(f"/service/xusers/users/userName/{quote(name, safe='')}")
    if r.status_code in (400, 404) or not r.content:
        return None
    return _check(r)


async def get_group(c: httpx.AsyncClient, name: str) -> Optional[dict]:
    r = await c.get(f"/service/xusers/groups/groupName/{quote(name, safe='')}")
    if r.status_code in (400, 404) or not r.content:
        return None
    return _check(r)


async def ensure_group(c: httpx.AsyncClient, name: str, description: str = "") -> dict:
    g = await get_group(c, name)
    if g:
        return g
    # groupSource 1 = nhóm "external" (đồng bộ từ LDAP), như ranger-usersync tạo
    return _check(await c.post("/service/xusers/groups", json={"name": name, "description": description,
                                                                "groupSource": 1, "isVisible": 1}))


async def ensure_user(c: httpx.AsyncClient, name: str, description: str = "",
                      groups: Optional[list[str]] = None) -> dict:
    """User chỉ để làm chủ thể trong policy. API bắt buộc có mật khẩu: đặt chuỗi ngẫu nhiên không lưu ở đâu, nên
    không ai đăng nhập Ranger UI bằng user này. firstName = tên đăng nhập (validator của Ranger không nhận dấu tiếng
    Việt); tên hiển thị để trong description. groups: None = không đụng tới thành viên nhóm."""
    u = await get_user(c, name)
    if u is None:
        _check(await c.post("/service/xusers/secure/users", json={
            "name": name, "firstName": name, "description": description[:250], "status": 1, "isVisible": 1,
            "userRoleList": ["ROLE_USER"], "password": "Rx" + secrets.token_hex(16) + "7q"}))
        u = await get_user(c, name)
    if groups is not None:
        have = set(u.get("groupNameList") or [])
        for g in sorted(set(groups) - have):
            gr = await get_group(c, g)
            _check(await c.post("/service/xusers/groupusers", json={"name": g, "parentGroupId": gr["id"],
                                                                     "userId": u["id"]}))
        for g in sorted(have - set(groups)):
            _check(await c.delete(f"/service/xusers/group/{quote(g, safe='')}/user/{quote(name, safe='')}"),
                   200, 204)
        if set(groups) != have:
            u = await get_user(c, name)
    return u
