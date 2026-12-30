"""Giả lập SSA (Self-Service Analytics) đăng một câu SQL thành Data API THAY MẶT người dùng.

SSA đã có token Keycloak của người dùng (đăng nhập SSO). Ở đây client `ssa-sim` lấy token bằng password grant
(CHỈ cho PoC), rồi gọi control API của DAPI với `Authorization: Bearer <token người dùng>`. DAPI kiểm và chạy thử SQL
bằng chính danh tính đó trên StarRocks (user JWT), nên người không đọc được bảng thì không đăng được API trên bảng đó.

Chạy trong mạng poc-data-api-net (trên VPS):
  docker run --rm --network poc-data-api-net -e SSA_SIM_CLIENT_SECRET -e LDAP_USER_PASSWORD \
    -v ./tests/e2e/ssa_sim.py:/ssa.py:ro python:3.12-slim python -I -X utf8 /ssa.py <user> <api_name> <bảng>
  vd: ... /ssa.py binh.tran ssa_cdr_detail iceberg_catalog.telecom.cdr_detail      -> bị từ chối (PII)
      ... /ssa.py an.nguyen ssa_cdr_detail iceberg_catalog.telecom.cdr_detail       -> đăng được
Không in token hay secret."""
import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

KC = os.environ.get("KEYCLOAK_URL", "http://keycloak:8080") + "/realms/poc/protocol/openid-connect/token"
PORTAL = os.environ.get("DAPI_PORTAL_URL", "http://dapi-portal:8095") + "/portal/api"

user, name, table = sys.argv[1:4]


def call(method, url, body=None, token=None, form=False):
    data, headers = None, {}
    if body is not None:
        data = urllib.parse.urlencode(body).encode() if form else json.dumps(body).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data, headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


st, tok = call("POST", KC, {"grant_type": "password", "client_id": "ssa-sim",
                            "client_secret": os.environ["SSA_SIM_CLIENT_SECRET"], "username": user,
                            "password": os.environ["LDAP_USER_PASSWORD"], "scope": "openid"}, form=True)
assert st == 200, (st, tok.get("error"), tok.get("error_description"))
at = tok["access_token"]
claims = json.loads(base64.urlsafe_b64decode(at.split(".")[1] + "=="))
print(f"[ssa] token của {user}: aud={claims.get('aud')} groups={claims.get('groups')} azp={claims.get('azp')}")

sql = (f"SELECT province, COUNT(*) AS calls\nFROM {table}\nWHERE call_date BETWEEN :from_date AND :to_date\n"
       f"GROUP BY province\nORDER BY province")
st, r = call("POST", f"{PORTAL}/analyze", {"sql": sql}, at)
print(f"[ssa] analyze -> HTTP {st}: ok={r.get('ok')} objects={r.get('objects')} {r.get('error') or r.get('detail') or ''}")

spec = {"name": name, "path": f"/v1/ssa/{name}", "group": "ssa",
        "summary": f"Đăng từ SSA bởi {user}",
        "description": "Số cuộc gọi theo tỉnh trong khoảng ngày, mỗi dòng là một tỉnh.", "max_date_range_days": 31, "date_range": ["from_date", "to_date"],
        "params": {"from_date": {"type": "date", "required": True}, "to_date": {"type": "date", "required": True}},
        "response": {"province": "str", "calls": "int"}, "sql": sql}
test = {"from_date": "2025-12-25", "to_date": "2025-12-31"}   # dữ liệu mẫu: cả năm 2025
st, r = call("PUT", f"{PORTAL}/apis/{name}/draft", {"spec": spec, "note": "SSA publish query as API",
                                                    "test_params": test}, at)
print(f"[ssa] lưu nháp -> HTTP {st}: {r}")
if st != 200:
    sys.exit(1)
# Công tắc đồng bộ / bất đồng bộ: chưa chọn thì không đăng được; kết quả nhỏ (vài chục tỉnh) chỉ được chọn sync
st, r = call("POST", f"{PORTAL}/delivery/check", {"spec": spec, "test_params": test}, at)
print(f"[ssa] đo -> HTTP {st}: allowed={r.get('allowed')} measured={r.get('measured')} {r.get('error') or ''}")
for mode in (None, "async", "sync"):
    spec["delivery"] = {"mode": mode} if mode else None
    st, r = call("PUT", f"{PORTAL}/apis/{name}/draft", {"spec": spec, "note": "SSA publish query as API",
                                                        "test_params": test}, at)
    if mode != "sync":
        st, r = call("POST", f"{PORTAL}/apis/{name}/publish", {"note": "SSA"}, at)
        print(f"[ssa] đăng với delivery={mode} (phải bị từ chối) -> HTTP {st}: ok={r.get('ok')} "
              f"{r.get('error') or r.get('detail')}")
st, r = call("POST", f"{PORTAL}/apis/{name}/publish", {"note": "SSA"}, at)
print(f"[ssa] đăng -> HTTP {st}: {json.dumps(r, ensure_ascii=False)[:600]}")
