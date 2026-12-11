"""Hàm dùng chung cho đo tải Fusio. Chạy trong poc-data-api-net, gọi thẳng http://fusio."""
import base64, json, os, urllib.error, urllib.parse, urllib.request

F = "http://fusio"


def req(method, path, token=None, body=None, basic=None, form=None, timeout=60):
    h = {}
    data = None
    if token:
        h["Authorization"] = "Bearer " + token
    if basic:
        h["Authorization"] = "Basic " + base64.b64encode(basic.encode()).decode()
    if body is not None:
        data = json.dumps(body).encode(); h["Content-Type"] = "application/json"
    if form is not None:
        data = urllib.parse.urlencode(form).encode(); h["Content-Type"] = "application/x-www-form-urlencoded"
    r = urllib.request.Request(F + path, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def token(basic):
    s, _, b = req("POST", "/authorization/token", basic=basic, form={"grant_type": "client_credentials"})
    assert s == 200, (s, b[:300])
    return json.loads(b)["access_token"]


def admin_token():
    return token("admin:" + os.environ["ADMIN_PW"])


def find(adm, path, name):
    s, _, b = req("GET", f"{path}?count=200&search={urllib.parse.quote(name)}", adm)
    return next((e for e in json.loads(b).get("entry", []) if e.get("name") == name), None)


def must(label, res, ok=(200, 201)):
    s, _, b = res
    if s not in ok:
        raise SystemExit(f"LỖI {label}: HTTP {s} {b[:400]}")
    print(f"ĐẠT {label}: HTTP {s}")
    return json.loads(b or b"null")


def load_env(path="/t/lt.env"):
    return dict(l.strip().split("=", 1) for l in open(path) if "=" in l)


def set_rate(adm, env, limit, timespan):
    must(f"rate lt-rate = {limit}/{timespan}", req("PUT", f"/backend/rate/{env['RATE_ID']}", adm, {
        "name": f"lt-rate{env['SUFFIX']}", "priority": 100, "rateLimit": limit, "timespan": timespan,
        "allocation": [{"appId": int(env["APP_ID"])}]}))
