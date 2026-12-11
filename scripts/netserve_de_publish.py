"""Mở /v1/kpi/daily cho hệ thống Báo cáo X, mỗi người dùng token SSO của chính mình:
  DE    (role DataEngineer, vd binh.tran): tạo Scope, tắt Public          -> dựng API
  admin (role Backend/Administrator, vd an.nguyen): User đại diện, App -> cấp quyền truy cập, lấy key/secret
DE không có backend.user/backend.app (ai có backend.user tự cấp được mọi scope cho mình).
Chạy được nhiều lần (đã có thì bỏ qua). Chạy từ mạng partner-net, đi qua https://netserve:
  docker run --rm --network poc-partner-net -v ./scripts/netserve_de_publish.py:/de.py:ro \
    -v ./tls/ca.crt:/ca/ca.crt:ro python:3.12-slim python -I -X utf8 /de.py <appKey app fusio> binh.tran an.nguyen ldap_user_pwd
appKey của app "fusio" (giao diện backend): Backend > App > fusio. In ra key/secret của app bao-cao-x
để chép vào BAO_CAO_X_APP_KEY / BAO_CAO_X_APP_SECRET trong .env."""
import html
import http.cookiejar
import json
import re
import secrets
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

FUSIO = "https://netserve"
CTX = ssl.create_default_context(cafile="/ca/ca.crt")
APP_KEY_BACKEND_UI, DE_USER, ADMIN_USER, PASSWORD = sys.argv[1:5]   # user LDAP mẫu cùng mật khẩu
OP_PATH = "/v1/kpi/daily"
NAME = "bao-cao-x"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def sso_login(USERNAME):
    jar = http.cookiejar.CookieJar()
    https = urllib.request.HTTPSHandler(context=CTX)
    browser = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), https)
    noredir = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), https, NoRedirect)
    idents = json.loads(browser.open(f"{FUSIO}/consumer/identity?appKey={APP_KEY_BACKEND_UI}").read())
    ident = [i for i in idents["entry"] if i["name"] == "Keycloak-LDAP"][0]
    page = browser.open(ident["redirect"] + "?" + urllib.parse.urlencode(
        {"redirect_uri": f"{FUSIO}/apps/fusio/login/{ident['id']}"})).read().decode()
    action = html.unescape(re.search(r'<form[^>]+action="([^"]+)"', page).group(1))
    for url, data in ((action, urllib.parse.urlencode({"username": USERNAME, "password": PASSWORD}).encode()), (None, None)):
        try:
            noredir.open(urllib.request.Request(url, data=data, method="POST") if data else url)
            sys.exit("SSO không redirect như mong đợi")
        except urllib.error.HTTPError as e:
            loc = e.headers["Location"]
            if "access_token=" in loc:
                return urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)["access_token"][0]
            url = loc
            # vòng 2: mở URL exchange của Fusio
            try:
                noredir.open(url)
            except urllib.error.HTTPError as e2:
                return urllib.parse.parse_qs(urllib.parse.urlparse(e2.headers["Location"]).query)["access_token"][0]


def api(method, path, token, body=None):
    req = urllib.request.Request(FUSIO + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, context=CTX, timeout=30) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")


def exists(path, token, name):
    status, body = api("GET", f"{path}?count=200", token)
    return next((e for e in (body or {}).get("entry", []) if e.get("name") == name), None)


def must(label, res, ok=(200, 201)):
    status, body = res
    print(f"{'ĐẠT' if status in ok else 'LỖI'}  {label}: HTTP {status}" + ("" if status in ok else f" {body}"))
    if status not in ok:
        sys.exit(1)
    return body


token = sso_login(DE_USER)
print(f"DE {DE_USER} đăng nhập SSO: dựng API")

ops = must("Tìm operation", api("GET", "/backend/operation?count=100", token))["entry"]
op = [o for o in ops if o["httpPath"] == OP_PATH][0]
op = must(f"Đọc operation {op['name']}", api("GET", f"/backend/operation/{op['id']}", token))

# 1. Scope riêng cho hệ thống, chỉ gồm API được phép
if exists("/backend/scope", token, NAME):
    print(f"--   1. Scope '{NAME}' đã có")
else:
  must(f"1. Tạo scope '{NAME}' gồm {OP_PATH}", api("POST", "/backend/scope", token, {
    "name": NAME, "description": "Hệ thống Báo cáo X: đọc KPI theo ngày",
    "operations": [{"operationId": op["id"], "allow": True}]}))

# 2. Tắt Public (gửi kèm stability hiện tại, nếu không Fusio sẽ ghim phiên bản action)
must(f"2. Tắt Public trên {OP_PATH}", api("PUT", f"/backend/operation/{op['id']}", token, {
    "public": False, "stability": op["stability"]}))

admin = sso_login(ADMIN_USER)
print(f"Admin {ADMIN_USER} đăng nhập SSO: cấp quyền truy cập cho hệ thống")
st, _ = api("GET", "/backend/user", token)
print(f"{'ĐẠT' if st == 401 else 'LỖI'}  (DE {DE_USER} không xem được danh sách user: HTTP {st})")
token = admin
roles = must("Tìm role Consumer", api("GET", "/backend/role", token))["entry"]
consumer_role = [r for r in roles if r["name"] == "Consumer"][0]

# 3. User đại diện cho hệ thống (không phải người), role Consumer, chỉ có scope của hệ thống
pw = secrets.token_urlsafe(24)   # không ai dùng: hệ thống xác thực bằng app key/secret
if exists("/backend/user", token, f"svc-{NAME}"):
    print(f"--   3. User 'svc-{NAME}' đã có")
else:
  must(f"3. Tạo user 'svc-{NAME}' (role Consumer, scope {NAME})", api("POST", "/backend/user", token, {
    "roleId": consumer_role["id"], "status": 1, "name": f"svc-{NAME}", "email": f"{NAME}@poc.local",
    "password": pw, "scopes": [NAME]}))
users = must("Tìm user vừa tạo", api("GET", "/backend/user?count=200", token))["entry"]
svc = [u for u in users if u["name"] == f"svc-{NAME}"][0]
# 3b. Fusio bỏ qua "scopes" khi TẠO user (luôn chép scope của role) -> phải sửa user để đặt scope.
#     Chỉ để scope của hệ thống: user máy không cần consumer.* (portal, tạo app, webhook...).
must(f"3b. Sửa user 'svc-{NAME}': scope chỉ còn [{NAME}]", api("PUT", f"/backend/user/{svc['id']}", token, {"scopes": [NAME]}))

# 4. App -> key/secret
if exists("/backend/app", token, NAME):
    print(f"--   4. App '{NAME}' đã có")
else:
  must(f"4. Tạo app '{NAME}' cho svc-{NAME}", api("POST", "/backend/app", token, {
    "userId": svc["id"], "status": 1, "name": NAME, "url": f"https://{NAME}.poc.local", "scopes": [NAME]}))
apps = must("Tìm app vừa tạo", api("GET", "/backend/app?count=200", token))["entry"]
app = must("Đọc key/secret", api("GET", f"/backend/app/{[a for a in apps if a['name'] == NAME][0]['id']}", token))
svc = must("Đọc lại user", api("GET", f"/backend/user/{svc['id']}", token))
print(f"   user svc-{NAME}: scopes={svc.get('scopes')}   app scopes={app.get('scopes')}")
print(f"BAO_CAO_X_APP_KEY={app['appKey']}")
print(f"BAO_CAO_X_APP_SECRET={app['appSecret']}")
