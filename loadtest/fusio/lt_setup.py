"""Tạo fixture đo tải: action SQL `SELECT 1` (StarRocks), operation GET /lt/static{S}, scope, user, app, rate riêng.
Tên có hậu tố LT_SUFFIX (mặc định theo giờ) vì Fusio xóa mềm: tên/email cũ vẫn bị coi là trùng.
Ghi key/secret + id vào /t/lt.env (không in secret)."""
import os, time
from lt_common import req, admin_token, find, must

adm = admin_token()
S = os.environ.get("LT_SUFFIX") or time.strftime("%m%d%H%M")

if not find(adm, "/backend/action", f"lt-static{S}"):
    must("tạo action lt-static", req("POST", "/backend/action", adm, {
        "name": f"lt-static{S}", "class": "Fusio.Adapter.Sql.Action.Query.SqlQueryRow",
        "config": {"connection": "2", "sql": "SELECT 1 AS ok"}}))

op = next((o for o in must("liệt kê operation", req("GET", f"/backend/operation?count=200&search=lt.static{S}", adm)).get("entry", [])
           if o["name"] == f"lt.static{S}"), None)
if not op:
    must("tạo operation GET /lt/static", req("POST", "/backend/operation", adm, {
        "name": f"lt.static{S}", "active": True, "public": False, "stability": 1, "description": "đo tải",
        "httpMethod": "GET", "httpPath": f"/lt/static{S}", "httpCode": 200,
        "outgoing": "schema://Passthru", "action": f"action://lt-static{S}"}))
    op = next(o for o in must("tìm lại", req("GET", f"/backend/operation?count=200&search=lt.static{S}", adm)).get("entry", [])
              if o["name"] == f"lt.static{S}")

if not find(adm, "/backend/scope", f"loadtest{S}"):
    must("tạo scope lt", req("POST", "/backend/scope", adm, {
        "name": f"loadtest{S}", "description": "đo tải", "operations": [{"operationId": op["id"], "allow": True}]}))

roles = must("role", req("GET", "/backend/role", adm)).get("entry", [])
consumer = next(r for r in roles if r["name"] == "Consumer")
user = find(adm, "/backend/user", f"svc-lt{S}")
if not user:
    import secrets
    must("tạo user svc-lt", req("POST", "/backend/user", adm, {
        "roleId": consumer["id"], "status": 1, "name": f"svc-lt{S}", "email": f"lt{S}@poc.local",
        "password": secrets.token_urlsafe(24), "scopes": [f"loadtest{S}"]}))
    user = find(adm, "/backend/user", f"svc-lt{S}")
must("user svc-lt chỉ scope lt", req("PUT", f"/backend/user/{user['id']}", adm, {"scopes": [f"loadtest{S}"]}))

app = find(adm, "/backend/app", f"lt-app{S}")
if not app:
    must("tạo app lt-app", req("POST", "/backend/app", adm, {
        "userId": user["id"], "status": 1, "name": f"lt-app{S}", "url": "https://lt.poc.local", "scopes": [f"loadtest{S}"]}))
    app = find(adm, "/backend/app", f"lt-app{S}")
app = must("đọc app", req("GET", f"/backend/app/{app['id']}", adm))

rate = find(adm, "/backend/rate", f"lt-rate{S}")
if not rate:
    must("tạo rate lt-rate", req("POST", "/backend/rate", adm, {
        "name": f"lt-rate{S}", "priority": 100, "rateLimit": 10_000_000, "timespan": "P1D",
        "allocation": [{"appId": app["id"]}]}))
    rate = find(adm, "/backend/rate", f"lt-rate{S}")

with open("/t/lt.env", "w") as f:
    f.write(f"APP_KEY={app['appKey']}\nAPP_SECRET={app['appSecret']}\nAPP_ID={app['id']}\n"
            f"USER_ID={user['id']}\nRATE_ID={rate['id']}\nOP_ID={op['id']}\nSUFFIX={S}\n")
print(f"OK: app_id={app['id']} user_id={user['id']} rate_id={rate['id']} op_id={op['id']}")
