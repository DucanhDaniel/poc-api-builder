"""ranger-init (profile ranger): dựng phần Ranger mà StarRocks + DAPI cần. Chạy lại được, chỉ thêm cái còn thiếu.

  1. servicedef "starrocks" (deploy/ranger/ranger-servicedef-starrocks.json, bản nhánh main của StarRocks: có quyền
     select trên view/materialized_view mà bản 3.5 thiếu) và dịch vụ "starrocks" mà FE tải policy về.
  2. User Ranger "dapi-control-plane" (ROLE_SYS_ADMIN) cho control plane DAPI ghi policy; DAPI không dùng admin.
  3. Đồng bộ user + nhóm từ OpenLDAP sang Ranger, thay ranger-usersync (chưa có image chính thức). Production dùng
     ranger-usersync. Ranger chỉ cần biết tên để chọn trong policy; lúc kiểm quyền, nhóm của user do StarRocks gửi
     sang (group provider LDAP của FE), không lấy từ đây.
  4. Policy nền (deploy/ranger/baseline-policies.json): chỉ tạo policy chưa có, không ghi đè bản người quản trị đã sửa.

Chạy: docker compose run --rm ranger-init     (hoặc python -m app.control.ranger_bootstrap)
"""

import asyncio
import json
import logging
import os
import sys

import httpx

from . import ranger as R

log = logging.getLogger("dapi.ranger_bootstrap")

ADMIN_PASSWORD = os.getenv("RANGER_ADMIN_PASSWORD", "")
SERVICEDEF_FILE = os.getenv("RANGER_SERVICEDEF_FILE", "/ranger/ranger-servicedef-starrocks.json")
BASELINE_FILE = os.getenv("RANGER_BASELINE_FILE", "/ranger/baseline-policies.json")
# jdbc.url chỉ dùng cho autocomplete/Test connection (cần plugin ranger-starrocks trên Ranger Admin, PoC không cài)
SR_JDBC_URL = os.getenv("RANGER_SR_JDBC_URL", "jdbc:mysql://starrocks:9030")

LDAP_URL = os.getenv("LDAP_URL", "ldap://openldap:389")
LDAP_BASE = os.getenv("LDAP_BASE_DN", "dc=poc,dc=local")
LDAP_BIND_DN = os.getenv("LDAP_BIND_DN", "")
LDAP_BIND_PASSWORD = os.getenv("LDAP_BIND_PASSWORD", "")


async def wait_ready(c: httpx.AsyncClient, tries: int = 60) -> None:
    for i in range(tries):
        try:
            r = await c.get("/service/public/v2/api/servicedef/name/hdfs")
            if r.status_code == 200:
                return
            if r.status_code == 401:
                raise SystemExit("[ranger-init] admin bị từ chối (sai RANGER_ADMIN_PASSWORD hoặc tài khoản bị khóa)")
        except httpx.HTTPError:
            pass
        await asyncio.sleep(5)
    raise SystemExit("[ranger-init] Ranger Admin không lên")


async def ensure_servicedef(c: httpx.AsyncClient) -> None:
    want = json.load(open(SERVICEDEF_FILE, encoding="utf-8"))
    want["implClass"] = ""          # không cài plugin ranger-starrocks trên Ranger Admin (chỉ phục vụ autocomplete)
    r = await c.get(f"{R.V2}/servicedef/name/{want['name']}")
    if r.status_code == 200 and r.content:
        have = r.json()
        restr = lambda d: {x["name"]: sorted(x.get("accessTypeRestrictions") or []) for x in d["resources"]}
        if restr(have) == restr(want) and {a["name"] for a in have["accessTypes"]} == {a["name"] for a in want["accessTypes"]}:
            print("[ranger-init] servicedef starrocks: đã có")
            return
        want["id"] = have["id"]
        R._check(await c.put(f"{R.V2}/servicedef/name/{want['name']}", json=want))
        print("[ranger-init] servicedef starrocks: đã cập nhật")
        return
    R._check(await c.post("/service/plugins/definitions", json=want))
    print("[ranger-init] servicedef starrocks: đã nạp")


async def ensure_service(c: httpx.AsyncClient) -> None:
    r = await c.get(f"{R.V2}/service/name/{R.SERVICE}")
    if r.status_code == 200 and r.content:
        print(f"[ranger-init] dịch vụ {R.SERVICE}: đã có")
        return
    R._check(await c.post(f"{R.V2}/service", json={
        "name": R.SERVICE, "type": "starrocks", "displayName": R.SERVICE,
        "description": "StarRocks của DATALAKE: FE (access_control=ranger) tải policy của dịch vụ này",
        "configs": {"username": "root", "password": "", "jdbc.driverClassName": "com.mysql.cj.jdbc.Driver",
                    "jdbc.url": SR_JDBC_URL}}))
    print(f"[ranger-init] dịch vụ {R.SERVICE}: đã tạo")


async def ensure_dapi_user(c: httpx.AsyncClient) -> None:
    """User nội bộ của Ranger cho control plane DAPI (đăng nhập bằng mật khẩu, quyền ROLE_SYS_ADMIN)."""
    async with R.client() as me:
        ok = (await me.get(f"{R.V2}/service/name/{R.SERVICE}")).status_code == 200
    if ok:
        print(f"[ranger-init] user Ranger {R.USER}: đăng nhập được")
        return
    u = await R.get_user(c, R.USER)
    body = {"name": R.USER, "firstName": "DAPI", "lastName": "control plane", "password": R.PASSWORD,
            "description": "DAPI control plane: ghi policy SELECT / impersonate cho người dùng được duyệt gọi API",
            "userRoleList": ["ROLE_SYS_ADMIN"], "status": 1, "isVisible": 1, "userSource": 0}
    if u is None:
        R._check(await c.post("/service/xusers/secure/users", json=body))
        print(f"[ranger-init] user Ranger {R.USER}: đã tạo")
    else:
        R._check(await c.put(f"/service/xusers/secure/users/{u['id']}", json={**u, **body, "id": u["id"]}))
        print(f"[ranger-init] user Ranger {R.USER}: đã đặt lại mật khẩu/vai trò")


def read_ldap() -> tuple[dict[str, str], dict[str, dict]]:
    """(nhóm -> mô tả, uid -> {name, groups}) từ ou=groups / ou=people."""
    from ldap3 import ALL_ATTRIBUTES, Connection, Server

    conn = Connection(Server(LDAP_URL, connect_timeout=5), LDAP_BIND_DN, LDAP_BIND_PASSWORD, auto_bind=True)
    try:
        conn.search(f"ou=people,{LDAP_BASE}", "(objectClass=inetOrgPerson)", attributes=["uid", "displayName"])
        users = {str(e.uid): {"name": str(e.displayName) if e.displayName else str(e.uid), "groups": [],
                              "dn": e.entry_dn.lower()} for e in conn.entries}
        conn.search(f"ou=groups,{LDAP_BASE}", "(objectClass=groupOfNames)", attributes=["cn", "description", "member"])
        groups = {}
        by_dn = {u["dn"]: uid for uid, u in users.items()}
        for e in conn.entries:
            cn = str(e.cn)
            groups[cn] = str(e.description) if e.description else ""
            for m in e.member.values if e.member else []:
                uid = by_dn.get(str(m).lower())
                if uid:
                    users[uid]["groups"].append(cn)
        return groups, users
    finally:
        conn.unbind()


async def sync_ldap(c: httpx.AsyncClient) -> None:
    groups, users = await asyncio.to_thread(read_ldap)
    for g, desc in groups.items():
        await R.ensure_group(c, g, desc or f"Nhóm LDAP {g}")
    for uid, u in users.items():
        await R.ensure_user(c, uid, f"{u['name']} (LDAP, đồng bộ bởi ranger-init)", u["groups"])
    print(f"[ranger-init] LDAP -> Ranger: {len(groups)} nhóm, {len(users)} user "
          f"({', '.join(f'{g}={sum(g in u['groups'] for u in users.values())}' for g in groups)})")


async def ensure_baseline(c: httpx.AsyncClient) -> None:
    spec = json.load(open(BASELINE_FILE, encoding="utf-8"))
    for name, desc in (spec.get("principals", {}).get("users") or {}).items():
        await R.ensure_user(c, name, f"User dịch vụ StarRocks: {desc}")
    made = kept = 0
    for p in spec["policies"]:
        if p.get("merge_into"):
            have = await R.get_policy(c, p["merge_into"])
            if have is None:
                raise SystemExit(f"[ranger-init] không có policy {p['merge_into']!r} để thêm quyền")
            items = [dict(x) for x in have.get("policyItems") or []]
            changed = False
            for i in p["policyItems"]:
                same = next((x for x in items if sorted(x.get("users") or []) == sorted(i.get("users") or []) and
                             sorted(x.get("groups") or []) == sorted(i.get("groups") or [])), None)
                if same is None:
                    items.append(i)
                    changed = True
                    continue
                # cùng người nhận: thêm các quyền còn thiếu (baseline thêm quyền mới cho item đã có)
                types = {a["type"] for a in same.get("accesses") or []}
                missing = [a for a in i["accesses"] if a["type"] not in types]
                if missing:
                    same["accesses"] = (same.get("accesses") or []) + missing
                    changed = True
            if changed:
                R._check(await c.put(f"{R.V2}/policy/{have['id']}", json={**have, "policyItems": items}))
                made += 1
            else:
                kept += 1
            continue
        if await R.get_policy(c, p["name"]) is not None:
            kept += 1
            continue
        R._check(await c.post(f"{R.V2}/policy", json={"service": R.SERVICE, "isEnabled": True,
                                                         "isAuditEnabled": True, **p}))
        made += 1
    print(f"[ranger-init] policy nền: tạo {made}, đã có {kept}")


async def main() -> None:
    if not ADMIN_PASSWORD or not R.PASSWORD:
        raise SystemExit("[ranger-init] thiếu RANGER_ADMIN_PASSWORD / DAPI_RANGER_PASSWORD")
    async with R.client("admin", ADMIN_PASSWORD, timeout=60) as c:
        await wait_ready(c)
        await ensure_servicedef(c)
        await ensure_service(c)
        await ensure_dapi_user(c)
        await sync_ldap(c)
        await ensure_baseline(c)
    print("[ranger-init] xong")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, stream=sys.stdout)
    asyncio.run(main())
