"""Xuất kết quả qua Data API thật (24/12/2026): token của client <user> -> ?disposition=export -> /jobs/<id> -> tải file,
so với kết quả gọi thẳng (inline) cùng tham số. Chạy trên VPS, trong mạng của stack:
  docker run --rm --network poc-data-api-net --env-file .env -v poc-data-api_pki:/pki:ro \
    -v ./tests/e2e/e2e_export.py:/c.py:ro python:3.12-slim python -I -X utf8 /c.py <user> '<path?query>'
Client có rpm thấp (vd 6/phút, burst 1): giữa hai lần gọi API chờ 11 giây. /jobs/* không tính hạn mức.
Không in token hay secret."""
import csv, io, json, os, ssl, sys, time, urllib.error, urllib.parse, urllib.request

CTX = ssl.create_default_context(cafile="/pki/ca.crt")
user, path = sys.argv[1:3]
API = "https://netserve:9443"
GAP = float(os.getenv("E2E_GAP_SEC", "11"))


def call(method, url, body=None, token=None, form=False, raw=False):
    data, hd = None, {}
    if body is not None:
        data = urllib.parse.urlencode(body).encode() if form else json.dumps(body).encode()
        hd["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
    if token:
        hd["Authorization"] = f"Bearer {token}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data, hd, method=method), timeout=120,
                                    context=CTX if url.startswith("https") else None) as r:
            b = r.read()
            return r.status, (b if raw else json.loads(b or b"{}")), r.headers
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}"), e.headers


def check(name, ok, extra=""):
    print(("OK  " if ok else "FAIL") + f" {name} {extra}")
    if not ok:
        check.failed += 1


check.failed = 0

st, d, _ = call("POST", "http://keycloak:8080/realms/poc/protocol/openid-connect/token", {
    "grant_type": "password", "client_id": "ssa-sim", "username": user, "password": os.environ["LDAP_USER_PASSWORD"],
    "client_secret": os.environ["SSA_SIM_CLIENT_SECRET"], "scope": "openid"}, form=True)
st, c, _ = call("POST", "http://dapi-portal:8095/portal/api/me/client/secret/reveal", {}, d["access_token"])
assert st == 200, c
st, t, _ = call("POST", API + "/oauth/token", {"grant_type": "client_credentials", "client_id": c["client_id"],
                                              "client_secret": c["client_secret"]}, form=True)
T = t["access_token"]
sep = "&" if "?" in path else "?"

# 1. inline: tham chiếu
st, inline, _ = call("GET", API + path + sep + "limit=10000", token=T)
check("inline", st == 200, f"HTTP {st}, {len(inline.get('items', []))} dòng")
rows_inline = inline.get("items", [])
time.sleep(GAP)

# 2. export csv, chờ tới 30 s
t0 = time.time()
st, j, hd = call("GET", API + path + sep + "disposition=export&format=csv&wait_timeout=30", token=T)
check("export csv", st == 200 and j.get("status") == "SUCCEEDED",
      f"HTTP {st} {j.get('status')} {j.get('rows')} dòng {j.get('bytes')} B {time.time() - t0:.2f}s X-Job-Id={hd.get('X-Job-Id')}"
      + (f" lỗi {j.get('error')}" if j.get("error") else ""))
if st == 200 and j.get("files"):
    check("không có SQL trong job", "sql" not in j)
    st2, j2, _ = call("GET", API + f"/jobs/{j['job_id']}", token=T)
    check("GET /jobs/<id>", st2 == 200 and j2["status"] == "SUCCEEDED", f"HTTP {st2}")
    st3, body, h3 = call("GET", j["files"][0]["url"].replace("https://netserve:9443", API), token=T, raw=True)
    check("tải file", st3 == 200, f"HTTP {st3} {len(body)} B {h3.get('Content-Type')} {h3.get('Content-Disposition')}")
    if st3 == 200:
        rows = list(csv.DictReader(io.StringIO(body.decode("utf-8"))))
        check("số dòng file = rows của job", len(rows) == j["rows"], f"{len(rows)} vs {j['rows']}")
        check("số dòng file = inline", len(rows) == len(rows_inline), f"{len(rows)} vs {len(rows_inline)}")
        key = lambda r: json.dumps({k: str(v) for k, v in r.items()}, sort_keys=True)  # noqa: E731
        a = sorted(key(r) for r in rows)
        b = sorted(key({k: ("" if v is None else v) for k, v in r.items()}) for r in rows_inline)
        diff = [x for x, y in zip(a, b) if x != y]
        check("nội dung file = inline (so dạng chữ)", not diff, (diff[:1] and f"vd {diff[0][:160]}") or "")
    st4, e4, _ = call("GET", API + f"/jobs/{j['job_id']}/files/9", token=T)
    check("file không có -> 404", st4 == 404, e4.get("error", {}).get("code", ""))
time.sleep(GAP)

# 3. export parquet, không chờ: 202 + Location, rồi hỏi lại
st, j, hd = call("GET", API + path + sep + "disposition=export&format=parquet&wait_timeout=0", token=T)
check("export wait_timeout=0 -> 202", st == 202 and hd.get("Location"), f"HTTP {st} Location={hd.get('Location')}")
if st == 202:
    st2, j2, _ = call("GET", API + f"/jobs/{j['job_id']}?wait_timeout=30", token=T)
    check("poll -> SUCCEEDED", st2 == 200 and j2["status"] == "SUCCEEDED",
          f"HTTP {st2} {j2.get('status')} {j2.get('rows')} dòng {j2.get('bytes')} B")
    st3, body, _ = call("GET", API + f"/jobs/{j['job_id']}/files/0", token=T, raw=True)
    check("parquet tải về", st3 == 200 and body[:4] == b"PAR1", f"{len(body)} B")

# 4. job không tồn tại / không có token
st, e, _ = call("GET", API + "/jobs/0123456789abcdef", token=T)
check("job lạ -> 404", st == 404, e.get("error", {}).get("code", ""))
st, e, _ = call("GET", API + "/jobs/0123456789abcdef")
check("không token -> 401", st == 401, str(st))
print("FAILED" if check.failed else "ALL OK", check.failed)
sys.exit(1 if check.failed else 0)
