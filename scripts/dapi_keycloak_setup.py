"""Chuẩn bị Keycloak cho Data API (profile dapi): realm người dùng "poc" + realm client "dapi". Chạy lại bao nhiêu lần cũng được.

  docker compose run --rm dapi-keycloak-init

Hai realm tách nhau vì manage-clients có hiệu lực với MỌI client trong realm:
  KEYCLOAK_REALM (poc)          người dùng, client SSA, dapi-portal. DAPI không có quyền Admin API ở đây.
  KEYCLOAK_CLIENT_REALM (dapi)  dapi-control, scope dapi-api-audience, các client dapi-<user>. Chưa có thì tạo.

Tạo/cập nhật hai client:
  dapi-portal  Đăng nhập portal (Authorization Code + PKCE S256), có claim "groups" để map vai trò.
               Chỉ nhận redirect về ${DAPI_PORTAL_URL}/portal/... ; secret lấy từ .env.
  dapi-control  Service account của control plane: tạo/khoá/xoá client "dapi-*" người dùng SSA tự tạo để gọi API.
               Chỉ có manage-clients / view-clients / query-clients của realm-management
               (không có manage-users, manage-realm).

Đăng nhập bằng admin realm master (admin-cli, mật khẩu trong .env) - chỉ job này cầm mật khẩu đó,
portal chạy bằng dapi-control. Chỉ dùng thư viện chuẩn của Python.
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
CLIENT_REALM = os.environ.get("KEYCLOAK_CLIENT_REALM", "dapi")
ADMIN_PW = os.environ["KEYCLOAK_ADMIN_PASSWORD"]
PORTAL_URL = os.environ.get("DAPI_PORTAL_URL", "http://localhost:8095").rstrip("/")
PORTAL_ID = os.environ.get("DAPI_PORTAL_CLIENT_ID", "dapi-portal")
PORTAL_SECRET = os.environ["DAPI_PORTAL_CLIENT_SECRET"]
CONTROL_ID = os.environ.get("DAPI_CONTROL_CLIENT_ID", "dapi-control")
CONTROL_SECRET = os.environ["DAPI_CONTROL_CLIENT_SECRET"]
CONTROL_ROLES = ["manage-clients", "view-clients", "query-clients"]
# Keycloak 26.x chỉ nhận token gọi Admin API khi token có client scope "kc-admin-api" (scope này thêm luôn
# audience "<URL công khai>/admin/realms/<realm>"). admin-cli có sẵn; service account phải được gán.
ADMIN_SCOPE = "kc-admin-api"
# Client scope gắn vào mỗi client "dapi-*": thêm audience "dapi-api" (Data API chỉ nhận token có aud này).
# Mapper chỉ job này tạo được: dapi-control (manage-clients) không có quyền tạo protocol mapper.
AUD_SCOPE = os.environ.get("DAPI_AUDIENCE_SCOPE", "dapi-api-audience")
API_AUDIENCE = os.environ.get("OIDC_AUDIENCE", "dapi-api")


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
            print(f"[dapi-kc] chờ Keycloak (HTTP {st})", flush=True)
        except OSError as e:
            print(f"[dapi-kc] chờ Keycloak ({e.__class__.__name__})", flush=True)
        time.sleep(5)
    sys.exit("[dapi-kc] Keycloak không sẵn sàng")


def ensure_client_realm(tok):
    """Tạo realm client nếu chưa có. Trả token dùng tiếp: token lấy trước lúc tạo chưa có quyền trên realm mới."""
    st, d, _ = req("GET", f"/admin/realms/{CLIENT_REALM}", tok)
    if st == 200:
        return tok
    if st != 404:
        sys.exit(f"[dapi-kc] đọc realm {CLIENT_REALM} lỗi HTTP {st}: {d}")
    st, d, _ = req("POST", "/admin/realms", tok, {
        "realm": CLIENT_REALM, "displayName": "Data API - API clients", "enabled": True,
        "sslRequired": "external", "registrationAllowed": False, "resetPasswordAllowed": False,
        "bruteForceProtected": True, "accessTokenLifespan": 300, "eventsEnabled": True, "eventsExpiration": 604800,
        "enabledEventTypes": ["CLIENT_LOGIN", "CLIENT_LOGIN_ERROR"]})
    if st != 201:
        sys.exit(f"[dapi-kc] tạo realm {CLIENT_REALM} lỗi HTTP {st}: {d}")
    print(f"[dapi-kc] đã tạo realm {CLIENT_REALM}")
    return admin_token()


def find_client(tok, realm, client_id):
    st, d, _ = req("GET", f"/admin/realms/{realm}/clients?clientId={urllib.parse.quote(client_id)}", tok)
    if st != 200:
        sys.exit(f"[dapi-kc] tra client {client_id} lỗi HTTP {st}: {d}")
    return d[0] if d else None


def upsert_client(tok, realm, rep):
    cur = find_client(tok, realm, rep["clientId"])
    if cur is None:
        st, d, _ = req("POST", f"/admin/realms/{realm}/clients", tok, rep)
        if st != 201:
            sys.exit(f"[dapi-kc] tạo {rep['clientId']} lỗi HTTP {st}: {d}")
        print(f"[dapi-kc] đã tạo client {rep['clientId']}")
        return find_client(tok, realm, rep["clientId"])
    merged = {**cur, **rep, "attributes": {**cur.get("attributes", {}), **rep.get("attributes", {})}}
    mappers = merged.pop("protocolMappers", None)
    st, d, _ = req("PUT", f"/admin/realms/{realm}/clients/{cur['id']}", tok, merged)
    if st not in (200, 204):
        sys.exit(f"[dapi-kc] cập nhật {rep['clientId']} lỗi HTTP {st}: {d}")
    # mapper: thêm cái còn thiếu (không động vào mapper khác)
    have = {m["name"] for m in cur.get("protocolMappers", [])}
    for m in mappers or []:
        if m["name"] not in have:
            req("POST", f"/admin/realms/{realm}/clients/{cur['id']}/protocol-mappers/models", tok, m)
    print(f"[dapi-kc] đã cập nhật client {rep['clientId']}")
    return find_client(tok, realm, rep["clientId"])


GROUPS_MAPPER = {
    "name": "groups", "protocol": "openid-connect", "protocolMapper": "oidc-group-membership-mapper",
    "config": {"claim.name": "groups", "full.path": "false", "id.token.claim": "true",
               "access.token.claim": "true", "userinfo.token.claim": "true", "introspection.token.claim": "true"},
}


def ensure_audience_scope(tok, realm):
    mapper = {"name": "audience-" + API_AUDIENCE, "protocol": "openid-connect", "protocolMapper": "oidc-audience-mapper",
              "config": {"included.custom.audience": API_AUDIENCE, "access.token.claim": "true",
                         "id.token.claim": "false", "introspection.token.claim": "true"}}
    st, scopes, _ = req("GET", f"/admin/realms/{realm}/client-scopes", tok)
    cur = next((x for x in scopes if x["name"] == AUD_SCOPE), None)
    if cur is None:
        st, d, _ = req("POST", f"/admin/realms/{realm}/client-scopes", tok, {
            "name": AUD_SCOPE, "protocol": "openid-connect", "description": "Audience cho credential Data API",
            "attributes": {"include.in.token.scope": "false", "display.on.consent.screen": "false"},
            "protocolMappers": [mapper]})
        if st != 201:
            sys.exit(f"[dapi-kc] tạo client scope {AUD_SCOPE} lỗi HTTP {st}: {d}")
        print(f"[dapi-kc] đã tạo client scope {AUD_SCOPE} (aud={API_AUDIENCE})")
    elif not any(m.get("protocolMapper") == "oidc-audience-mapper" for m in cur.get("protocolMappers", [])):
        req("POST", f"/admin/realms/{realm}/client-scopes/{cur['id']}/protocol-mappers/models", tok, mapper)
        print(f"[dapi-kc] bổ sung mapper audience cho {AUD_SCOPE}")


USER_AUD_SCOPE = "dapi-user-audience"
USER_AUDIENCES = ["starrocks", "dapi-portal"]
SSA_ID = "ssa-sim"
SSA_SECRET = os.environ.get("SSA_SIM_CLIENT_SECRET", "")


def ensure_user_audience_scope(tok, realm):
    """Token NGƯỜI DÙNG (portal, SSA) mang aud "starrocks" (StarRocks nhận để đăng nhập user JWT) và "dapi-portal"
    (control plane nhận khi SSA chuyển token sang). Trả id của scope."""
    st, scopes, _ = req("GET", f"/admin/realms/{realm}/client-scopes", tok)
    cur = next((x for x in scopes if x["name"] == USER_AUD_SCOPE), None)
    if cur is None:
        st, d, _ = req("POST", f"/admin/realms/{realm}/client-scopes", tok, {
            "name": USER_AUD_SCOPE, "protocol": "openid-connect",
            "description": "Audience cho token người dùng: StarRocks (user JWT) + control plane DAPI",
            "attributes": {"include.in.token.scope": "false", "display.on.consent.screen": "false"}})
        if st != 201:
            sys.exit(f"[dapi-kc] tạo client scope {USER_AUD_SCOPE} lỗi HTTP {st}: {d}")
        st, scopes, _ = req("GET", f"/admin/realms/{realm}/client-scopes", tok)
        cur = next(x for x in scopes if x["name"] == USER_AUD_SCOPE)
    have = {m["name"] for m in cur.get("protocolMappers", [])}
    for aud in USER_AUDIENCES:
        if f"audience-{aud}" not in have:
            req("POST", f"/admin/realms/{realm}/client-scopes/{cur['id']}/protocol-mappers/models", tok, {
                "name": f"audience-{aud}", "protocol": "openid-connect", "protocolMapper": "oidc-audience-mapper",
                "config": {"included.custom.audience": aud, "access.token.claim": "true", "id.token.claim": "false",
                           "introspection.token.claim": "true"}})
    print(f"[dapi-kc] client scope {USER_AUD_SCOPE}: aud={USER_AUDIENCES}")
    return cur["id"]


def attach_default_scope(tok, realm, client, scope_id):
    st, d, _ = req("PUT", f"/admin/realms/{realm}/clients/{client['id']}/default-client-scopes/{scope_id}", tok)
    if st not in (200, 204):
        sys.exit(f"[dapi-kc] gán scope cho {client['clientId']} lỗi HTTP {st}: {d}")


def main():
    tok = ensure_client_realm(admin_token())
    setup_user_realm(tok, REALM)
    setup_client_realm(tok, CLIENT_REALM)
    if CLIENT_REALM != REALM and find_client(tok, REALM, CONTROL_ID):
        print(f"[dapi-kc] CẢNH BÁO: realm {REALM} vẫn còn {CONTROL_ID} (bản cũ, có manage-clients). Hãy xóa client đó")
    print("[dapi-kc] xong")


def setup_user_realm(tok, realm):
    user_scope = ensure_user_audience_scope(tok, realm)
    portal = upsert_client(tok, realm, {
        "clientId": PORTAL_ID, "name": "Data API - portal", "enabled": True,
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
    attach_default_scope(tok, realm, portal, user_scope)
    if SSA_SECRET:
        # Đóng vai SSA trong PoC: SSA thật đăng nhập người dùng bằng Authorization Code; ở đây bật password grant
        # để script demo lấy được token người dùng không cần trình duyệt. KHÔNG làm vậy ở production.
        ssa = upsert_client(tok, realm, {
            "clientId": SSA_ID, "name": "SSA (mô phỏng, chỉ PoC)", "enabled": True,
            "protocol": "openid-connect", "publicClient": False, "clientAuthenticatorType": "client-secret",
            "secret": SSA_SECRET, "standardFlowEnabled": False, "implicitFlowEnabled": False,
            "directAccessGrantsEnabled": True, "serviceAccountsEnabled": False, "redirectUris": [], "webOrigins": [],
            "attributes": {"access.token.lifespan": "300"},
            "protocolMappers": [GROUPS_MAPPER],
        })
        attach_default_scope(tok, realm, ssa, user_scope)


def setup_client_realm(tok, realm):
    control = upsert_client(tok, realm, {
        "clientId": CONTROL_ID, "name": "Data API - control plane", "enabled": True,
        "protocol": "openid-connect", "publicClient": False, "clientAuthenticatorType": "client-secret",
        "secret": CONTROL_SECRET,
        "standardFlowEnabled": False, "implicitFlowEnabled": False, "directAccessGrantsEnabled": False,
        "serviceAccountsEnabled": True, "frontchannelLogout": False, "redirectUris": [], "webOrigins": [],
        "attributes": {"access.token.lifespan": "300"},
    })
    st, scopes, _ = req("GET", f"/admin/realms/{realm}/client-scopes", tok)
    scope = next((x for x in scopes if x["name"] == ADMIN_SCOPE), None)
    if scope is None:
        sys.exit(f"[dapi-kc] realm {realm} không có client scope {ADMIN_SCOPE} (cần Keycloak 26.x)")
    st, d, _ = req("PUT", f"/admin/realms/{realm}/clients/{control['id']}/default-client-scopes/{scope['id']}", tok)
    if st not in (200, 204):
        sys.exit(f"[dapi-kc] gán scope {ADMIN_SCOPE} lỗi HTTP {st}: {d}")
    ensure_audience_scope(tok, realm)
    # quyền realm-management cho service account của dapi-control
    st, sa, _ = req("GET", f"/admin/realms/{realm}/clients/{control['id']}/service-account-user", tok)
    if st != 200:
        sys.exit(f"[dapi-kc] không đọc được service account: HTTP {st}")
    rm = find_client(tok, realm, "realm-management")
    st, roles, _ = req("GET", f"/admin/realms/{realm}/clients/{rm['id']}/roles", tok)
    want = [r for r in roles if r["name"] in CONTROL_ROLES]
    path = f"/admin/realms/{realm}/users/{sa['id']}/role-mappings/clients/{rm['id']}"
    st, have, _ = req("GET", path, tok)
    extra = [r for r in have if r["name"] not in CONTROL_ROLES]
    if extra:   # quyền thừa (ai đó cấp tay) -> gỡ
        req("DELETE", path, tok, extra)
        print(f"[dapi-kc] gỡ quyền thừa của {CONTROL_ID}: {[r['name'] for r in extra]}")
    missing = [r for r in want if r["name"] not in {x["name"] for x in have}]
    if missing:
        st, d, _ = req("POST", path, tok, missing)
        if st not in (200, 204):
            sys.exit(f"[dapi-kc] gán quyền lỗi HTTP {st}: {d}")
    print(f"[dapi-kc] {CONTROL_ID} (realm {realm}): realm-management {CONTROL_ROLES}")


if __name__ == "__main__":
    main()
