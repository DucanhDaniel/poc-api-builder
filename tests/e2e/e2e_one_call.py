"""Một lần gọi thật (23/12/2026): lấy client của <user> (DAPI đã tạo khi duyệt), lấy token, gọi <path?query>, in số dòng + header usage.
  docker run --rm --network poc-data-api-net -e SSA_SIM_CLIENT_SECRET -e LDAP_USER_PASSWORD -v poc-data-api_pki:/pki:ro \
    -v ./tests/e2e/e2e_one_call.py:/c.py:ro python:3.12-slim python -I -X utf8 /c.py <user> '<path?query>'
Không in token hay secret."""
import json, os, ssl, sys, urllib.parse, urllib.request, urllib.error
CTX = ssl.create_default_context(cafile="/pki/ca.crt")
user, path = sys.argv[1:3]

def call(method, url, body=None, token=None, form=False):
    data, hd = None, {}
    if body is not None:
        data = urllib.parse.urlencode(body).encode() if form else json.dumps(body).encode()
        hd["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
    if token:
        hd["Authorization"] = f"Bearer {token}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data, hd, method=method), timeout=120,
                                    context=CTX if url.startswith("https") else None) as r:
            return r.status, json.loads(r.read() or b"{}"), r.headers
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}"), e.headers

st, d, _ = call("POST", "http://keycloak:8080/realms/poc/protocol/openid-connect/token", {
    "grant_type": "password", "client_id": "ssa-sim", "username": user, "password": os.environ["LDAP_USER_PASSWORD"],
    "client_secret": os.environ["SSA_SIM_CLIENT_SECRET"], "scope": "openid"}, form=True)
U = d["access_token"]
P = "http://dapi-portal:8095/portal/api"
st, c, _ = call("POST", P + "/me/client/secret/reveal", {}, U)
assert st == 200, c
st, t, _ = call("POST", "https://netserve:9443/oauth/token", {"grant_type": "client_credentials",
                "client_id": c["client_id"], "client_secret": c["client_secret"]}, form=True)
st, d, hd = call("GET", "https://netserve:9443" + path, token=t["access_token"])
print("HTTP", st, "rows", len(d.get("items", [])), "has_more", d.get("has_more"))
print("first row", json.dumps((d.get("items") or [None])[0], ensure_ascii=False))
for k in ("X-DAPI-Usage", "RateLimit-Remaining", "X-Row-Count", "Server-Timing"):
    print(k + ":", hd.get(k))
