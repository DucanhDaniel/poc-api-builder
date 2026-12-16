"""Chuẩn bị realm "poc" cho Data API Platform (profile dap). Chạy lại bao nhiêu lần cũng được.

  docker compose run --rm dap-keycloak-init

Tạo/cập nhật hai client:
  dap-portal   Đăng nhập portal (Authorization Code + PKCE S256), có claim "groups" để map vai trò.
               Chỉ nhận redirect về ${DAP_PORTAL_URL}/portal/... ; secret lấy từ .env.
  dap-control  Service account của control plane: tạo/khoá/xoá client "sys-*" cho hệ thống kết nối.
               Chỉ có manage-clients / view-clients / query-clients của realm-management
               (không có manage-users, manage-realm).

Đăng nhập bằng admin realm master (admin-cli, mật khẩu trong .env) - chỉ job này cầm mật khẩu đó,
portal chạy bằng dap-control. Chỉ dùng thư viện chuẩn của Python.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

KC = os.environ.get("KEYCLOAK_INTERNAL_URL", "http://keycloak:8080").rstrip("/")
REALM = os.environ.get("KEYCLOAK_REALM", "poc")
ADMIN_PW = os.environ["KEYCLOAK_ADMIN_PASSWORD"]
PORTAL_URL = os.environ.get("DAP_PORTAL_URL", "http://localhost:8095").rstrip("/")
PORTAL_ID = os.environ.get("DAP_PORTAL_CLIENT_ID", "dap-portal")
PORTAL_SECRET = os.environ["DAP_PORTAL_CLIENT_SECRET"]
CONTROL_ID = os.environ.get("DAP_CONTROL_CLIENT_ID", "dap-control")
CONTROL_SECRET = os.environ["DAP_CONTROL_CLIENT_SECRET"]
CONTROL_ROLES = ["manage-clients", "view-clients", "query-clients"]
# Keycloak 26.x chỉ nhận token gọi Admin API khi token có client scope "kc-admin-api" (scope này thêm luôn
# audience "<URL công khai>/admin/realms/<realm>"). admin-cli có sẵn; service account phải được gán.
ADMIN_SCOPE = "kc-admin-api"
# Client scope gắn vào mỗi credential "sys-*": thêm audience "dap-api" (Data API chỉ nhận token có aud này).
# Mapper chỉ job này tạo được: dap-control (manage-clients) không có quyền tạo protocol mapper.
AUD_SCOPE = os.environ.get("DAP_AUDIENCE_SCOPE", "dap-api-audience")
API_AUDIENCE = os.environ.get("OIDC_AUDIENCE", "dap-api")


def req(method, path, token=None, body=None, form=None):
    headers = {"Accept": "application/json"}
    data = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    if form is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        data = urllib.parse.urlencode(form).encode()
    r = urllib.request.Request(KC + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(r, timeout=15) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else None), resp.headers
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw), e.headers
        except ValueError:
            return e.code, raw.decode(errors="replace")[:300], e.headers


def admin_token():
    for i in range(60):
        try:
            st, d, _ = req("POST", "/realms/master/protocol/openid-connect/token",
                           form={"grant_type": "password", "client_id": "admin-cli",
                                 "username": "admin", "password": ADMIN_PW})
            if st == 200:
                return d["access_token"]
            print(f"[dap-kc] chờ Keycloak (HTTP {st})", flush=True)
        except OSError as e:
            print(f"[dap-kc] chờ Keycloak ({e.__class__.__name__})", flush=True)
        time.sleep(5)
    sys.exit("[dap-kc] Keycloak không sẵn sàng")


def find_client(tok, client_id):
    st, d, _ = req("GET", f"/admin/realms/{REALM}/clients?clientId={urllib.parse.quote(client_id)}", tok)
    if st != 200:
        sys.exit(f"[dap-kc] tra client {client_id} lỗi HTTP {st}: {d}")
    return d[0] if d else None


def upsert_client(tok, rep):
    cur = find_client(tok, rep["clientId"])
    if cur is None:
        st, d, _ = req("POST", f"/admin/realms/{REALM}/clients", tok, rep)
        if st != 201:
            sys.exit(f"[dap-kc] tạo {rep['clientId']} lỗi HTTP {st}: {d}")
        print(f"[dap-kc] đã tạo client {rep['clientId']}")
        return find_client(tok, rep["clientId"])
    merged = {**cur, **rep, "attributes": {**cur.get("attributes", {}), **rep.get("attributes", {})}}
    mappers = merged.pop("protocolMappers", None)
    st, d, _ = req("PUT", f"/admin/realms/{REALM}/clients/{cur['id']}", tok, merged)
    if st not in (200, 204):
        sys.exit(f"[dap-kc] cập nhật {rep['clientId']} lỗi HTTP {st}: {d}")
    # mapper: thêm cái còn thiếu (không động vào mapper khác)
    have = {m["name"] for m in cur.get("protocolMappers", [])}
    for m in mappers or []:
        if m["name"] not in have:
            req("POST", f"/admin/realms/{REALM}/clients/{cur['id']}/protocol-mappers/models", tok, m)
    print(f"[dap-kc] đã cập nhật client {rep['clientId']}")
    return find_client(tok, rep["clientId"])


GROUPS_MAPPER = {
    "name": "groups", "protocol": "openid-connect", "protocolMapper": "oidc-group-membership-mapper",
    "config": {"claim.name": "groups", "full.path": "false", "id.token.claim": "true",
               "access.token.claim": "true", "userinfo.token.claim": "true", "introspection.token.claim": "true"},
}


def ensure_audience_scope(tok):
    mapper = {"name": "audience-" + API_AUDIENCE, "protocol": "openid-connect", "protocolMapper": "oidc-audience-mapper",
              "config": {"included.custom.audience": API_AUDIENCE, "access.token.claim": "true",
                         "id.token.claim": "false", "introspection.token.claim": "true"}}
    st, scopes, _ = req("GET", f"/admin/realms/{REALM}/client-scopes", tok)
    cur = next((x for x in scopes if x["name"] == AUD_SCOPE), None)
    if cur is None:
        st, d, _ = req("POST", f"/admin/realms/{REALM}/client-scopes", tok, {
            "name": AUD_SCOPE, "protocol": "openid-connect", "description": "Audience cho credential Data API Platform",
            "attributes": {"include.in.token.scope": "false", "display.on.consent.screen": "false"},
            "protocolMappers": [mapper]})
        if st != 201:
            sys.exit(f"[dap-kc] tạo client scope {AUD_SCOPE} lỗi HTTP {st}: {d}")
        print(f"[dap-kc] đã tạo client scope {AUD_SCOPE} (aud={API_AUDIENCE})")
    elif not any(m.get("protocolMapper") == "oidc-audience-mapper" for m in cur.get("protocolMappers", [])):
        req("POST", f"/admin/realms/{REALM}/client-scopes/{cur['id']}/protocol-mappers/models", tok, mapper)
        print(f"[dap-kc] bổ sung mapper audience cho {AUD_SCOPE}")


USER_AUD_SCOPE = "dap-user-audience"
USER_AUDIENCES = ["starrocks", "dap-portal"]
SSA_ID = "ssa-sim"
SSA_SECRET = os.environ.get("SSA_SIM_CLIENT_SECRET", "")


def ensure_user_audience_scope(tok):
    """Token NGƯỜI DÙNG (portal, SSA) mang aud "starrocks" (StarRocks nhận để đăng nhập user JWT) và "dap-portal"
    (control plane nhận khi SSA chuyển token sang). Trả id của scope."""
    st, scopes, _ = req("GET", f"/admin/realms/{REALM}/client-scopes", tok)
    cur = next((x for x in scopes if x["name"] == USER_AUD_SCOPE), None)
    if cur is None:
        st, d, _ = req("POST", f"/admin/realms/{REALM}/client-scopes", tok, {
            "name": USER_AUD_SCOPE, "protocol": "openid-connect",
            "description": "Audience cho token người dùng: StarRocks (user JWT) + control plane DAP",
            "attributes": {"include.in.token.scope": "false", "display.on.consent.screen": "false"}})
        if st != 201:
            sys.exit(f"[dap-kc] tạo client scope {USER_AUD_SCOPE} lỗi HTTP {st}: {d}")
        st, scopes, _ = req("GET", f"/admin/realms/{REALM}/client-scopes", tok)
        cur = next(x for x in scopes if x["name"] == USER_AUD_SCOPE)
    have = {m["name"] for m in cur.get("protocolMappers", [])}
    for aud in USER_AUDIENCES:
        if f"audience-{aud}" not in have:
            req("POST", f"/admin/realms/{REALM}/client-scopes/{cur['id']}/protocol-mappers/models", tok, {
                "name": f"audience-{aud}", "protocol": "openid-connect", "protocolMapper": "oidc-audience-mapper",
                "config": {"included.custom.audience": aud, "access.token.claim": "true", "id.token.claim": "false",
                           "introspection.token.claim": "true"}})
    print(f"[dap-kc] client scope {USER_AUD_SCOPE}: aud={USER_AUDIENCES}")
    return cur["id"]


def attach_default_scope(tok, client, scope_id):
    st, d, _ = req("PUT", f"/admin/realms/{REALM}/clients/{client['id']}/default-client-scopes/{scope_id}", tok)
    if st not in (200, 204):
        sys.exit(f"[dap-kc] gán scope cho {client['clientId']} lỗi HTTP {st}: {d}")


def main():
    tok = admin_token()
    user_scope = ensure_user_audience_scope(tok)
    portal = upsert_client(tok, {
        "clientId": PORTAL_ID, "name": "Data API Platform - portal", "enabled": True,
        "protocol": "openid-connect", "publicClient": False, "clientAuthenticatorType": "client-secret",
        "secret": PORTAL_SECRET,
        "standardFlowEnabled": True, "implicitFlowEnabled": False, "directAccessGrantsEnabled": False,
        "serviceAccountsEnabled": False, "frontchannelLogout": False,
        "redirectUris": [f"{PORTAL_URL}/portal/auth/callback"],
        "webOrigins": ["-"],   # không cho CORS: portal không gọi Keycloak từ trình duyệt
        "attributes": {"pkce.code.challenge.method": "S256",
                       "post.logout.redirect.uris": f"{PORTAL_URL}/portal/*",
                       "use.refresh.tokens": "true"},
        "protocolMappers": [GROUPS_MAPPER],
    })
    attach_default_scope(tok, portal, user_scope)
    if SSA_SECRET:
        # Đóng vai SSA trong PoC: SSA thật đăng nhập người dùng bằng Authorization Code; ở đây bật password grant
        # để script demo lấy được token người dùng không cần trình duyệt. KHÔNG làm vậy ở production.
        ssa = upsert_client(tok, {
            "clientId": SSA_ID, "name": "SSA (mô phỏng, chỉ PoC)", "enabled": True,
            "protocol": "openid-connect", "publicClient": False, "clientAuthenticatorType": "client-secret",
            "secret": SSA_SECRET, "standardFlowEnabled": False, "implicitFlowEnabled": False,
            "directAccessGrantsEnabled": True, "serviceAccountsEnabled": False, "redirectUris": [], "webOrigins": [],
            "attributes": {"access.token.lifespan": "300"},
            "protocolMappers": [GROUPS_MAPPER],
        })
        attach_default_scope(tok, ssa, user_scope)
    control = upsert_client(tok, {
        "clientId": CONTROL_ID, "name": "Data API Platform - control plane", "enabled": True,
        "protocol": "openid-connect", "publicClient": False, "clientAuthenticatorType": "client-secret",
        "secret": CONTROL_SECRET,
        "standardFlowEnabled": False, "implicitFlowEnabled": False, "directAccessGrantsEnabled": False,
        "serviceAccountsEnabled": True, "frontchannelLogout": False, "redirectUris": [], "webOrigins": [],
        "attributes": {"access.token.lifespan": "300"},
    })
    # mapper audience tự làm ở bản trước: thay bằng scope chuẩn của Keycloak
    for m in control.get("protocolMappers", []):
        if m["name"] == "audience-admin-api":
            req("DELETE", f"/admin/realms/{REALM}/clients/{control['id']}/protocol-mappers/models/{m['id']}", tok)
    st, scopes, _ = req("GET", f"/admin/realms/{REALM}/client-scopes", tok)
    scope = next((x for x in scopes if x["name"] == ADMIN_SCOPE), None)
    if scope is None:
        sys.exit(f"[dap-kc] realm {REALM} không có client scope {ADMIN_SCOPE} (cần Keycloak 26.x)")
    st, d, _ = req("PUT", f"/admin/realms/{REALM}/clients/{control['id']}/default-client-scopes/{scope['id']}", tok)
    if st not in (200, 204):
        sys.exit(f"[dap-kc] gán scope {ADMIN_SCOPE} lỗi HTTP {st}: {d}")
    ensure_audience_scope(tok)
    # quyền realm-management cho service account của dap-control
    st, sa, _ = req("GET", f"/admin/realms/{REALM}/clients/{control['id']}/service-account-user", tok)
    if st != 200:
        sys.exit(f"[dap-kc] không đọc được service account: HTTP {st}")
    rm = find_client(tok, "realm-management")
    st, roles, _ = req("GET", f"/admin/realms/{REALM}/clients/{rm['id']}/roles", tok)
    want = [r for r in roles if r["name"] in CONTROL_ROLES]
    path = f"/admin/realms/{REALM}/users/{sa['id']}/role-mappings/clients/{rm['id']}"
    st, have, _ = req("GET", path, tok)
    extra = [r for r in have if r["name"] not in CONTROL_ROLES]
    if extra:   # quyền thừa (ai đó cấp tay) -> gỡ
        req("DELETE", path, tok, extra)
        print(f"[dap-kc] gỡ quyền thừa của {CONTROL_ID}: {[r['name'] for r in extra]}")
    missing = [r for r in want if r["name"] not in {x["name"] for x in have}]
    if missing:
        st, d, _ = req("POST", path, tok, missing)
        if st not in (200, 204):
            sys.exit(f"[dap-kc] gán quyền lỗi HTTP {st}: {d}")
    print(f"[dap-kc] {CONTROL_ID}: realm-management {CONTROL_ROLES}")
    print("[dap-kc] xong")


if __name__ == "__main__":
    main()
