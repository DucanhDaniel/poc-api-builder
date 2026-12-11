"""Nối Fusio vào Keycloak và quản lý quyền của user SSO.

  docker compose run --rm fusio-sso-init
      Tạo/cập nhật role Pending + DataEngineer và Identity OpenIDConnect (client "fusio" của Keycloak).
      User SSO đăng nhập lần đầu nhận role Pending: không xem được gì, chờ admin cấp quyền.
      Chạy lại bao nhiêu lần cũng được.

  docker compose run --rm fusio-sso-init python -I /fusio_sso_setup.py grant <user> <role>
      Admin cấp/hạ quyền: đặt role + đúng bộ scope của role cho user, rồi thu hồi mọi token đang còn hạn
      của user đó (token giữ scope tại lúc cấp; giao diện Fusio không có nút thu hồi token SSO).

Chỉ dùng thư viện chuẩn của Python.
"""
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

FUSIO = os.environ.get("FUSIO_INTERNAL_URL", "http://fusio").rstrip("/")
FUSIO_PUBLIC = os.environ.get("FUSIO_PUBLIC_URL", "http://localhost:8070").rstrip("/")
FUSIO_USER = os.environ.get("FUSIO_BACKEND_USER", "admin")
FUSIO_PW = os.environ["FUSIO_BACKEND_PASSWORD"]
KC_PUBLIC = os.environ.get("KEYCLOAK_PUBLIC_URL", "http://localhost:8180").rstrip("/")
KC_INTERNAL = os.environ.get("KEYCLOAK_INTERNAL_URL", "http://keycloak:8080").rstrip("/")
REALM = os.environ.get("KEYCLOAK_REALM", "poc")
CLIENT_ID = os.environ.get("KEYCLOAK_FUSIO_CLIENT_ID", "fusio")
CLIENT_SECRET = os.environ["KEYCLOAK_FUSIO_CLIENT_SECRET"]
# Tên cũng là chữ trên nút đăng nhập; Fusio chỉ nhận [a-zA-Z0-9-_]{3,255} (không khoảng trắng, không dấu)
IDENTITY_NAME = os.environ.get("FUSIO_SSO_IDENTITY_NAME", "Keycloak-LDAP")
APP_NAME = os.environ.get("FUSIO_SSO_APP", "fusio")       # app của giao diện backend (apps/fusio)
ROLE_NAME = os.environ.get("FUSIO_SSO_ROLE", "Pending")   # role cho user tạo mới qua Identity

# Scope của từng role do job này quản lý (ghi đè đúng bộ này mỗi lần chạy).
# KHÔNG dùng scope gộp "backend"/"consumer": scope không có dấu chấm được Fusio mở ra thành mọi scope con.
ROLES = {
    # Giao diện gọi GET /consumer/account ngay sau khi nhận token SSO; thiếu scope này thì trang đứng trắng.
    # consumer.account chỉ thao tác trên tài khoản của chính user. Mọi menu backend bị ẩn.
    "Pending": ["consumer.account"],
    # Dựng và mở API. Không có: backend.user / role / identity (ai có backend.user tự cấp được mọi scope cho
    # mình), backend.app / token (xem secret, token của mọi hệ thống), config, firewall, backup, tenant,
    # marketplace... và backend.connection: ai có nó tạo được connection loại System (database của Fusio).
    # Form tạo action vẫn có danh sách connection (server điền qua backend.action).
    # backend.action chỉ an toàn khi Fusio chỉ bật adapter SQL (conf/fusio/provider.php) và không còn
    # connection System (job fusio-harden xoá hẳn trong database, chạy trước job này).
    "DataEngineer": [
        "consumer.account", "backend.account", "backend.dashboard",
        "backend.operation", "backend.action", "backend.schema", "backend.scope",
        "backend.generator", "backend.test", "backend.log", "backend.statistic",
    ],
}


def request(method, url, token=None, body=None, form=None, basic=None):
    headers = {"Accept": "application/json"}
    data = None
    if token:
        headers["Authorization"] = "Bearer " + token
    if basic:
        headers["Authorization"] = "Basic " + base64.b64encode(f"{basic[0]}:{basic[1]}".encode()).decode()
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, raw.decode(errors="replace")


def wait_for(name, url, attempts=60):
    for _ in range(attempts):
        try:
            status, _ = request("GET", url)
            if status == 200:
                return
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(5)
    sys.exit(f"{name} chưa sẵn sàng: {url}")


def find_by_name(token, path, name):
    status, data = request("GET", f"{FUSIO}{path}?count=1024", token)
    if status != 200:
        sys.exit(f"GET {path} lỗi {status}: {data}")
    for entry in data.get("entry", []):
        if entry.get("name") == name:
            return entry
    return None


def backend_token():
    status, tok = request("POST", f"{FUSIO}/authorization/token", basic=(FUSIO_USER, FUSIO_PW),
                          form={"grant_type": "client_credentials", "scope": "backend"})
    if status != 200:
        sys.exit(f"Không lấy được token backend Fusio ({status}): {tok}")
    return tok["access_token"]


def ensure_role(token, name, scopes):
    role = find_by_name(token, "/backend/role", name)
    if role is None:
        category = find_by_name(token, "/backend/category", "default") or sys.exit("Không thấy category 'default'")
        status, res = request("POST", f"{FUSIO}/backend/role", token,
                              {"categoryId": category["id"], "name": name, "scopes": scopes})
        if status not in (200, 201):
            sys.exit(f"Tạo role '{name}' lỗi {status}: {res}")
        print(f"Tạo role '{name}': {', '.join(scopes)}")
        return find_by_name(token, "/backend/role", name)
    _, detail = request("GET", f"{FUSIO}/backend/role/{role['id']}", token)
    if sorted(detail.get("scopes") or []) != sorted(scopes):
        status, res = request("PUT", f"{FUSIO}/backend/role/{role['id']}", token, {"scopes": scopes})
        if status != 200:
            sys.exit(f"Cập nhật role '{name}' lỗi {status}: {res}")
        # Fusio chép scope MỚI của role sang user đang mang role, nhưng không gỡ scope đã bỏ khỏi role.
        print(f"Cập nhật role '{name}': {', '.join(scopes)} (user đã có role giữ scope cũ: dùng lệnh grant)")
    else:
        print(f"Role '{name}': đúng bộ scope")
    return role


def grant(user_name, role_name):
    wait_for("Fusio", f"{FUSIO}/")
    token = backend_token()
    user = find_by_name(token, "/backend/user", user_name) or sys.exit(f"Không thấy user '{user_name}'")
    role = find_by_name(token, "/backend/role", role_name) or sys.exit(f"Không thấy role '{role_name}'")
    _, role = request("GET", f"{FUSIO}/backend/role/{role['id']}", token)
    _, before = request("GET", f"{FUSIO}/backend/user/{user['id']}", token)

    # Đổi role trong Fusio KHÔNG đổi scope của user (scope lưu riêng từng user) -> đặt cả hai.
    status, res = request("PUT", f"{FUSIO}/backend/user/{user['id']}", token,
                          {"roleId": role["id"], "scopes": role.get("scopes") or []})
    if status != 200:
        sys.exit(f"Cập nhật user '{user_name}' lỗi {status}: {res}")
    _, after = request("GET", f"{FUSIO}/backend/user/{user['id']}", token)
    print(f"User '{user_name}': role {before.get('roleId')} -> {role['name']} (id {role['id']})")
    print(f"  scope: {', '.join(sorted(after.get('scopes') or []))}")

    # Token mang scope tại lúc cấp và Fusio không kiểm lại user khi nhận token -> thu hồi hết token còn hạn.
    # Backend không có API thu hồi token theo user; DELETE /backend/app/{app}/token/{id} xoá theo id
    # (không kiểm token có thuộc app đó không), nên dùng app bất kỳ.
    app = find_by_name(token, "/backend/app", APP_NAME) or sys.exit(f"Không thấy app '{APP_NAME}'")
    status, data = request("GET", f"{FUSIO}/backend/token?userId={user['id']}&status=1&count=1024", token)
    if status != 200:
        sys.exit(f"Liệt kê token lỗi {status}: {data}")
    revoked = 0
    for t in data.get("entry", []):
        status, res = request("DELETE", f"{FUSIO}/backend/app/{app['id']}/token/{t['id']}", token)
        if status != 200:
            sys.exit(f"Thu hồi token {t['id']} lỗi {status}: {res}")
        revoked += 1
    print(f"  thu hồi {revoked} token còn hiệu lực -> user đăng nhập lại để nhận quyền mới")


def main():
    oidc = f"{KC_INTERNAL}/realms/{REALM}/protocol/openid-connect"
    wait_for("Keycloak", f"{KC_INTERNAL}/realms/{REALM}/.well-known/openid-configuration")
    wait_for("Fusio", f"{FUSIO}/")

    token = backend_token()

    for name, scopes in ROLES.items():
        ensure_role(token, name, scopes)
    app = find_by_name(token, "/backend/app", APP_NAME) or sys.exit(f"Không thấy app '{APP_NAME}' trong Fusio")
    role = find_by_name(token, "/backend/role", ROLE_NAME) or sys.exit(f"Không thấy role '{ROLE_NAME}' trong Fusio")

    # Fusio chỉ cho redirect về cùng host với URL của app. URL app được ghi lúc cài lần đầu và không tự đổi
    # khi FUSIO_URL đổi (vd localhost:8070 -> https://netserve) -> đăng nhập SSO báo lỗi host. Đồng bộ lại.
    app_url = f"{FUSIO_PUBLIC}/apps/{APP_NAME}"
    _, app = request("GET", f"{FUSIO}/backend/app/{app['id']}", token)   # danh sách không trả url
    if app.get("url") != app_url:
        status, res = request("PUT", f"{FUSIO}/backend/app/{app['id']}", token, {"url": app_url})
        if status != 200:
            sys.exit(f"Cập nhật URL app '{APP_NAME}' lỗi {status}: {res}")
        print(f"App '{APP_NAME}': URL {app.get('url')} -> {app_url}")

    body = {
        "name": IDENTITY_NAME,
        "icon": "bi-shield-lock",
        "class": "Fusio.Impl.Provider.Identity.OpenIDConnect",
        "appId": app["id"],
        "roleId": role["id"],
        "allowCreate": True,
        "config": {
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            # Trình duyệt mở trang đăng nhập -> URL công khai
            "authorization_uri": f"{KC_PUBLIC}/realms/{REALM}/protocol/openid-connect/auth",
            # Fusio tự gọi từ trong container -> URL nội bộ
            "token_uri": f"{oidc}/token",
            "user_info_uri": f"{oidc}/userinfo",
            "id_property": "sub",
            # Mặc định Fusio lấy "name" (họ tên có dấu, có khoảng trắng) -> bị từ chối vì tên user Fusio
            # chỉ nhận [a-zA-Z0-9-_.]. preferred_username = uid trong LDAP.
            "name_property": "preferred_username",
            "email_property": "email",
        },
    }

    existing = find_by_name(token, "/backend/identity", IDENTITY_NAME)
    if existing:
        status, res = request("PUT", f"{FUSIO}/backend/identity/{existing['id']}", token, body)
        action, identity_id = "Cập nhật", existing["id"]
    else:
        status, res = request("POST", f"{FUSIO}/backend/identity", token, body)
        action, identity_id = "Tạo", (res or {}).get("id")
    if status not in (200, 201):
        sys.exit(f"{action} Identity lỗi {status}: {res}")
    if identity_id is None:
        identity_id = find_by_name(token, "/backend/identity", IDENTITY_NAME)["id"]

    print(f"{action} Identity '{IDENTITY_NAME}' (id {identity_id}): app '{APP_NAME}' (id {app['id']}), "
          f"role '{ROLE_NAME}' (id {role['id']})")

    print(f"Redirect URI Keycloak phải cho phép: {FUSIO_PUBLIC}/consumer/identity/{identity_id}/exchange")
    print(f"Đăng nhập: {FUSIO_PUBLIC}/apps/fusio/ -> nút '{IDENTITY_NAME}'")


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "grant":
        grant(sys.argv[2], sys.argv[3])
    elif len(sys.argv) == 1:
        main()
    else:
        sys.exit("Dùng: fusio_sso_setup.py  |  fusio_sso_setup.py grant <user> <role>")
