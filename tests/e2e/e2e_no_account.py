"""Duyệt phiếu cho người CHƯA có tài khoản StarRocks (23/12/2026): DAPI không tạo user, phải trả 409 và không duyệt gì.
  docker run --rm --network poc-data-api-net -e SSA_SIM_CLIENT_SECRET -e LDAP_USER_PASSWORD \
    -v ./tests/e2e/e2e_no_account.py:/t.py:ro python:3.12-slim python -I -X utf8 /t.py <user> <admin> <api>
Không in token hay mật khẩu."""
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

user, admin, api_name = sys.argv[1:4]
PORTAL = "http://dapi-portal:8095/portal/api"


def call(method, url, body=None, token=None, form=False):
    data, hd = None, {}
    if body is not None:
        data = urllib.parse.urlencode(body).encode() if form else json.dumps(body).encode()
        hd["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
    if token:
        hd["Authorization"] = f"Bearer {token}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data, hd, method=method), timeout=60) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def token(u):
    st, d = call("POST", "http://keycloak:8080/realms/poc/protocol/openid-connect/token", {
        "grant_type": "password", "client_id": "ssa-sim", "username": u, "password": os.environ["LDAP_USER_PASSWORD"],
        "client_secret": os.environ["SSA_SIM_CLIENT_SECRET"], "scope": "openid"}, form=True)
    assert st == 200, st
    return d["access_token"]


U, A = token(user), token(admin)
st, d = call("POST", f"{PORTAL}/requests", {"reason": "e2e: user without StarRocks account", "items": [
    {"api_name": api_name, "ip_allow": ["10.1.2.3"], "rate_per_min": 10}]}, U)
assert st == 200, (st, d)
rid = d["id"]
st, r = call("GET", f"{PORTAL}/requests/{rid}", token=A)
st, d = call("POST", f"{PORTAL}/requests/{rid}/review", {"decisions": [{"item_id": r["items"][0]["id"], "approve": True}]}, A)
print("approve ->", st, d.get("detail"))
st, r = call("GET", f"{PORTAL}/requests/{rid}", token=A)
print("request status after ->", r["status"], "| grants of user:", [g["api_name"] for g in r.get("current_grants", [])])
call("POST", f"{PORTAL}/requests/{rid}/cancel", {"note": "e2e done"}, U)
