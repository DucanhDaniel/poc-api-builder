"""Hệ thống kết nối mẫu gọi Data API Platform (mạng partner-net) qua https://netserve:9443.

Chạy:  docker compose run --rm -e DAPI_CLIENT_ID=dapi-... -e DAPI_CLIENT_SECRET=... dapi-client
(client_id / client_secret: người dùng tự tạo trong SSA › My API access › Clients)
Biến môi trường: DAPI_URL, CA_FILE, CLIENT_ID, CLIENT_SECRET, API_PATH, API_QUERY.

DapiClient là mẫu cho hệ thống thật (chỉ thư viện chuẩn):
  - OAuth2 client_credentials, cache token, xin lại trước khi hết hạn 30s;
  - 401 -> xin token mới một lần (credential vừa được thay, token bị thu hồi);
  - 429 -> chờ đúng Retry-After rồi thử lại (tối đa 3 lần), không gọi dồn;
  - 403 / 4xx khác -> trả về ngay, không thử lại.
"""
import base64
import json
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request


class DapiClient:
    def __init__(self, base_url, client_id, client_secret, ca_file, renew_before=30):
        self.base = base_url.rstrip("/")
        self.basic = base64.b64encode(f"{urllib.parse.quote(client_id)}:{urllib.parse.quote(client_secret)}".encode()).decode()
        self.ctx = ssl.create_default_context(cafile=ca_file)
        self.renew_before = renew_before
        self.token, self.expires_at = None, 0.0
        self.token_requests = 0

    def _token(self):
        if self.token is None or time.time() > self.expires_at - self.renew_before:
            req = urllib.request.Request(f"{self.base}/oauth/token", data=b"grant_type=client_credentials", method="POST",
                                         headers={"Authorization": "Basic " + self.basic,
                                                  "Content-Type": "application/x-www-form-urlencoded"})
            with urllib.request.urlopen(req, context=self.ctx, timeout=10) as r:
                body = json.loads(r.read())
            self.token = body["access_token"]
            self.expires_at = time.time() + int(body["expires_in"])
            self.token_requests += 1
        return self.token

    def get(self, path, query=None, max_wait=60):
        url = f"{self.base}{path}" + (f"?{urllib.parse.urlencode(query)}" if query else "")
        renewed, waited, last = False, 0.0, (0, {}, None)
        for _ in range(5):
            req = urllib.request.Request(url, headers={"Authorization": "Bearer " + self._token(), "Accept-Encoding": "identity"})
            try:
                with urllib.request.urlopen(req, context=self.ctx, timeout=65) as r:
                    return r.status, dict(r.headers), json.loads(r.read())
            except urllib.error.HTTPError as e:
                body = _json_or_text(e.read())
                last = (e.code, dict(e.headers), body)
                if e.code == 401 and not renewed:
                    self.token, renewed = None, True
                    continue
                if e.code == 429:
                    wait = float(e.headers.get("Retry-After", "1"))
                    if waited + wait <= max_wait:
                        time.sleep(wait)
                        waited += wait
                        continue
                return last
        return last


def _json_or_text(raw):
    try:
        return json.loads(raw)
    except ValueError:
        return raw.decode(errors="replace")[:200]


def main():
    base, ca = os.environ.get("DAPI_URL", "https://netserve:9443"), os.environ.get("CA_FILE", "/ca/ca.crt")
    cid, secret = os.environ.get("CLIENT_ID", ""), os.environ.get("CLIENT_SECRET", "")
    path = os.environ.get("API_PATH", "/v1/kpi/daily")
    query = dict(urllib.parse.parse_qsl(os.environ.get("API_QUERY", "")))
    if not cid or not secret:
        raise SystemExit("Thiếu CLIENT_ID / CLIENT_SECRET (lấy trong file bàn giao của portal)")
    c = DapiClient(base, cid, secret, ca)
    st, hdr, body = c.get(path, query)
    keep = ("ratelimit-limit", "ratelimit-remaining", "ratelimit-reset", "x-cache", "x-request-id", "x-stability",
            "deprecation", "sunset", "retry-after")
    print(f"HTTP {st}  {path}")
    for k, v in hdr.items():
        if k.lower() in keep:
            print(f"  {k}: {v}")
    print(json.dumps(body, ensure_ascii=False, indent=2)[:1500])


if __name__ == "__main__":
    main()
