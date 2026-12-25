"""Kiểm thử đầu-cuối luồng người dùng (21/12, 23/12/2026): danh mục -> phiếu yêu cầu -> admin duyệt (Ranger SELECT +
impersonate + DAPI tự tạo client của người đó) -> người dùng lấy client_id/secret -> token -> gọi API (EXECUTE AS) ->
IP / rate limit / đổi secret / admin thu hồi / admin cấp lại client.

Chạy trong mạng poc-data-api-net trên VPS (cần CA của netserve):
  docker run --rm --network poc-data-api-net -e SSA_SIM_CLIENT_SECRET -e LDAP_USER_PASSWORD \
    -v poc-data-api_pki:/pki:ro -v ./tests/e2e/e2e_user_flow.py:/e2e.py:ro python:3.12-slim \
    python -I -X utf8 /e2e.py <user> <admin> <api> [subnet]
Không in token, secret hay mật khẩu."""
import base64
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

KC = "http://keycloak:8080/realms/poc/protocol/openid-connect/token"
PORTAL = "http://dapi-portal:8095/portal/api"
PUBLIC = "https://netserve:9443"
CTX = ssl.create_default_context(cafile="/pki/ca.crt")
user, admin, api_name = sys.argv[1:4]
subnet = sys.argv[4] if len(sys.argv) > 4 else "192.168.96.0/20"
ok_all = True


def call(method, url, body=None, token=None, form=False, headers=None):
    data, hd = None, dict(headers or {})
    if body is not None:
        data = urllib.parse.urlencode(body).encode() if form else json.dumps(body).encode()
        hd["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
    if token:
        hd["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data, hd, method=method)
    try:
        with urllib.request.urlopen(req, timeout=120, context=CTX if url.startswith("https") else None) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else {}), r.headers
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw or b"{}"), e.headers
        except ValueError:
            return e.code, {"raw": raw[:200].decode(errors="replace")}, e.headers


def check(label, cond, extra=""):
    global ok_all
    ok_all &= bool(cond)
    print(f"{'PASS' if cond else 'FAIL'}  {label}{('  ' + extra) if extra else ''}", flush=True)


def user_token(u):
    st, d, _ = call("POST", KC, {"grant_type": "password", "client_id": "ssa-sim", "username": u,
                                 "password": os.environ["LDAP_USER_PASSWORD"],
                                 "client_secret": os.environ["SSA_SIM_CLIENT_SECRET"], "scope": "openid"}, form=True)
    assert st == 200, (st, d.get("error"))
    return d["access_token"]


def err(d):
    x = d.get("detail") if isinstance(d.get("detail"), (dict, str)) else d.get("error") or d
    return json.dumps(x, ensure_ascii=False)[:220]


U, A = user_token(user), user_token(admin)
P = lambda m, p, b=None, t=U: call(m, PORTAL + p, b, t)

# ---- 1. danh mục
st, cat, _ = P("GET", "/catalog")
check("catalog list", st == 200 and any(a["name"] == api_name for a in cat.get("items", [])),
      f"{len(cat.get('items', []))} API visible")
st, det, _ = P("GET", f"/catalog/{api_name}")
check("catalog detail: params, response, tables with description",
      st == 200 and det["params"] and det["response"]["columns"] and det["tables"] and all(t["documented"] for t in det["tables"]),
      f"{len(det.get('params', []))} params, {len(det.get('response', {}).get('columns', []))} cols, tables={[t['obj'] for t in det.get('tables', [])]}")
check("catalog detail: OpenAPI operation", bool(det.get("openapi")))
st, oa, _ = P("GET", f"/catalog/openapi.json?apis={api_name}")
check("catalog openapi.json", st == 200 and det["path"] in oa.get("paths", {}), f"servers={oa.get('servers')}")
st, _, _ = P("GET", "/requests?scope=all")
check("user cannot list all requests", st == 403)

# ---- 2. trạng thái ban đầu: thu quyền cũ (nếu có) để chạy lại được
st, gr, _ = P("GET", f"/grants?username={user}", t=A)
if any(g["api_name"] == api_name for g in gr.get("items", [])):
    P("POST", f"/grants/{user}/{api_name}/revoke", {"reason": "e2e reset"}, t=A)
st, cl, _ = P("GET", f"/clients?username={user}", t=A)
for c in cl.get("items", []):
    if c["status"] == "active":                       # để bước duyệt tạo client mới
        P("POST", f"/clients/{c['client_id']}/revoke", {"reason": "e2e reset"}, t=A)
st, mine, _ = P("GET", "/requests?scope=mine")
for r in mine.get("items", []):
    if r["status"] == "pending":
        P("POST", f"/requests/{r['id']}/cancel", {"note": "e2e reset"})

# ---- 3. phiếu yêu cầu
st, d, _ = P("POST", "/requests", {"reason": "e2e test of the user flow", "items": [
    {"api_name": api_name, "ip_allow": ["0.0.0.0/0"], "rate_per_min": 6}]})
check("request rejects 0.0.0.0/0", st == 400, err(d))
st, d, _ = P("POST", "/requests", {"reason": "e2e test of the user flow", "items": [
    {"api_name": api_name, "ip_allow": [subnet], "rate_per_min": 6}]})
check("request created", st == 200, f"id={d.get('id')}")
rid = d.get("id")
st, d, _ = P("POST", "/requests", {"reason": "e2e duplicate request", "items": [
    {"api_name": api_name, "ip_allow": [subnet], "rate_per_min": 6}]})
check("duplicate pending request -> 409", st == 409)
st, d, _ = P("POST", f"/requests/{rid}/review", {"decisions": [], "note": ""})
check("user cannot review", st == 403)

# ---- 4. admin duyệt
st, r, _ = P("GET", f"/requests/{rid}", t=A)
check("admin sees request with tables to grant", st == 200 and r.get("tables", {}).get(api_name),
      f"tables={[t['obj'] for t in r.get('tables', {}).get(api_name, [])]}")
item = r["items"][0]
t0 = time.time()
st, d, _ = P("POST", f"/requests/{rid}/review", {"decisions": [{"item_id": item["id"], "approve": True}],
                                                 "note": "ok"}, t=A)
check("admin approves", st == 200 and d.get("status") == "approved",
      f"{time.time() - t0:.1f}s select_granted={d.get('select_granted')} {'' if st == 200 else err(d)}")
check("approval creates the user's client", bool(d.get("client_created")), f"client_created={d.get('client_created')}")

# ---- 5. client của người dùng: DAPI đã tạo, người dùng lấy về
st, cl, _ = P("GET", "/me/client")
check("user sees exactly one client", st == 200 and cl.get("client") and cl["client"]["status"] == "active",
      f"client_id={(cl.get('client') or {}).get('client_id')}")
st, d, _ = P("POST", "/me/client/secret/reveal")
check("user reveals secret (read from Keycloak)", st == 200 and d.get("client_secret"))
cid, secret = d["client_id"], d["client_secret"]
st, d2, _ = P("POST", "/me/client/secret/reveal")
check("revealing again returns the same secret", st == 200 and d2.get("client_secret") == secret)
st, _, _ = P("POST", f"/clients/{cid}/revoke", {"reason": "user tries"})
check("user cannot revoke a client", st == 403)
st, _, _ = P("POST", f"/users/{user}/client")
check("user cannot issue a client", st == 403)


def client_token(sec):
    st, d, _ = call("POST", PUBLIC + "/oauth/token", {"grant_type": "client_credentials", "client_id": cid,
                                                     "client_secret": sec}, form=True)
    return st, d.get("access_token")


st, tok = client_token(secret)
check("token via netserve /oauth/token", st == 200 and tok)
claims = json.loads(base64.urlsafe_b64decode(tok.split(".")[1] + "==="))
check("token aud includes dapi-api", "dapi-api" in ([claims.get("aud")] if isinstance(claims.get("aud"), str) else claims.get("aud", [])),
      f"azp={claims.get('azp')} exp_in={claims['exp'] - int(time.time())}s")

# ---- 6. gọi API
url = det["example"]["request"]                      # ví dụ trong danh mục: tham số bắt buộc + giá trị đã chạy thử
url += ("&" if "?" in url else "?") + "limit=3"
time.sleep(1)
st, d, hd = call("GET", url, token=tok)
check("call API (EXECUTE AS user) + X-DAPI-Usage", st == 200 and bool(hd.get('X-DAPI-Usage')), f"rows={len(d.get('items', []))} usage={hd.get('X-DAPI-Usage')} {'' if st == 200 else err(d)}")
st, d, _ = call("GET", url)
check("no token -> 401", st == 401, err(d))

# ---- 7. IP không nằm trong danh sách
P("PATCH", f"/grants/{user}/{api_name}", {"ip_allow": ["10.255.255.1/32"], "note": "e2e"}, t=A)
time.sleep(1)
st, d, _ = call("GET", url, token=tok)
check("IP not allowed -> 403", st == 403, err(d))
P("PATCH", f"/grants/{user}/{api_name}", {"ip_allow": [subnet], "note": "e2e"}, t=A)
time.sleep(1)

# ---- 8. rate limit (6/phút, burst 1)
codes = [call("GET", url, token=tok)[0] for _ in range(4)]
check("rate limit -> 429", 429 in codes, f"codes={codes}")

# ---- 9. đổi secret: token cũ bị từ chối ngay
st, c2, _ = P("POST", "/me/client/secret")
check("regenerate secret", st == 200 and c2.get("client_secret") and c2["client_secret"] != secret)
time.sleep(1.5)
st, d, _ = call("GET", url, token=tok)
check("old token after secret change -> 401", st == 401, err(d))
st, tok2 = client_token(secret)
check("old secret cannot get token", st in (400, 401))
st, tok2 = client_token(c2["client_secret"])
check("new secret gets token", st == 200 and tok2)

# ---- 10. admin thu hồi client
st, _, _ = P("POST", f"/clients/{cid}/revoke", {"reason": "e2e"}, t=A)
time.sleep(1)
st, d, _ = call("GET", url, token=tok2)
check("revoked client -> 401", st == 401, err(d))
st, _ = client_token(c2["client_secret"])
check("revoked client cannot get token", st in (400, 401))
st, cl, _ = P("GET", "/me/client")
check("user sees no active client after revoke", st == 200 and cl.get("client") is None and (cl.get("last") or {}).get("status") == "revoked")

# ---- 10b. admin cấp lại client
st, d, _ = P("POST", f"/users/{user}/client", t=A)
check("admin issues a new client", st == 200 and (d.get("client") or {}).get("client_id") not in (None, cid),
      f"client_id={(d.get('client') or {}).get('client_id')}")
cid = d["client"]["client_id"]
st, d, _ = P("POST", "/me/client/secret/reveal")
st, tok3 = client_token(d.get("client_secret", ""))
time.sleep(1)
st3 = call("GET", url, token=tok3)[0] if tok3 else None
check("new client gets a token and is admitted", bool(tok3) and st3 in (200, 429), f"call={st3}")

# ---- 11. thông tin cho người dùng
st, g, _ = P("GET", "/me/grants")
check("my grants lists the API", any(x["api_name"] == api_name for x in g.get("items", [])),
      f"tables={[t['obj'] for t in g.get('tables', [])]}")
print("ALL PASS" if ok_all else "SOME FAILED")
