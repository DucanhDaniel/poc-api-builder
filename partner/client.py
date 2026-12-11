"""Hệ thống "Báo cáo X" (mạng partner-net) gọi Data API trên Fusio qua https://netserve.

Chạy:  docker compose run --rm bao-cao-x
Biến môi trường: NETSERVE_URL, CA_FILE, APP_KEY, APP_SECRET, API_PATH, API_QUERY.
Chỉ dùng thư viện chuẩn: FusioClient là mẫu client cho hệ thống thật (cache token, xin lại trước khi hết hạn,
gặp 401 thì xin lại một lần). Phần main() là các bước kiểm của PoC.
"""
import base64
import json
import os
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request


class FusioClient:
    """Client máy-gọi-máy: OAuth2 client_credentials bằng App key/secret của Fusio."""

    def __init__(self, base_url, app_key, app_secret, ca_file, renew_before=300):
        self.base = base_url.rstrip("/")
        self.basic = base64.b64encode(f"{app_key}:{app_secret}".encode()).decode()
        self.ctx = ssl.create_default_context(cafile=ca_file)   # chỉ tin CA nội bộ, luôn kiểm hostname
        self.renew_before = renew_before
        self.token, self.expires_at = None, 0.0
        self.token_requests = 0

    def _token(self):
        if self.token is None or time.time() > self.expires_at - self.renew_before:
            req = urllib.request.Request(
                f"{self.base}/authorization/token",
                data=b"grant_type=client_credentials",
                headers={"Authorization": "Basic " + self.basic,
                         "Content-Type": "application/x-www-form-urlencoded"},
                method="POST")
            with urllib.request.urlopen(req, context=self.ctx, timeout=10) as r:
                body = json.loads(r.read())
            self.token = body["access_token"]
            self.expires_at = time.time() + int(body["expires_in"])
            self.token_requests += 1
        return self.token

    def get(self, path, query=None):
        url = f"{self.base}{path}" + (f"?{urllib.parse.urlencode(query)}" if query else "")
        for attempt in (1, 2):
            req = urllib.request.Request(url, headers={"Authorization": "Bearer " + self._token()})
            try:
                with urllib.request.urlopen(req, context=self.ctx, timeout=65) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt == 1:
                    self.token = None          # token bị thu hồi/hết hạn sớm: xin lại một lần
                    continue
                return e.code, _json_or_text(e.read())


def _json_or_text(raw):
    try:
        return json.loads(raw)
    except ValueError:
        return raw.decode(errors="replace")[:200]


def _raw_get(url, ctx, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=10) as r:
            return r.status, _json_or_text(r.read())
    except urllib.error.HTTPError as e:
        return e.code, _json_or_text(e.read())


def step(n, title, ok, detail=""):
    print(f"{'ĐẠT ' if ok else 'LỖI '} {n}. {title}" + (f"\n        {detail}" if detail else ""))
    return ok


def main():
    base = os.environ.get("NETSERVE_URL", "https://netserve").rstrip("/")
    ca_file = os.environ.get("CA_FILE", "/ca/ca.crt")
    key, secret = os.environ.get("APP_KEY", ""), os.environ.get("APP_SECRET", "")
    path = os.environ.get("API_PATH", "/v1/kpi/daily")
    query = dict(urllib.parse.parse_qsl(os.environ.get("API_QUERY", "")))
    host = urllib.parse.urlparse(base).hostname
    results = []

    # 1. Cô lập mạng: từ partner-net chỉ thấy proxy netserve, không thấy Fusio/MySQL/Keycloak
    try:
        socket.getaddrinfo("fusio", 80)
        results.append(step(1, "Không phân giải được 'fusio' từ mạng hệ thống khác", False, "vẫn thấy fusio"))
    except socket.gaierror:
        results.append(step(1, "Không phân giải được 'fusio' từ mạng hệ thống khác", True))

    # 2. Không có HTTP thường
    try:
        socket.create_connection((host, 80), timeout=3).close()
        results.append(step(2, f"{host}:80 (HTTP) đóng", False, "cổng 80 đang mở"))
    except OSError as e:
        results.append(step(2, f"{host}:80 (HTTP) đóng", True, type(e).__name__))

    # 3. Không có CA nội bộ thì không tin được máy chủ (đây là lý do phải phát ca.crt)
    try:
        _raw_get(f"{base}/", ssl.create_default_context())
        results.append(step(3, "Chỉ dùng CA mặc định của hệ điều hành -> từ chối chứng chỉ", False))
    except urllib.error.URLError as e:
        results.append(step(3, "Chỉ dùng CA mặc định của hệ điều hành -> từ chối chứng chỉ", True,
                            str(getattr(e, "reason", e))[:120]))

    ctx = ssl.create_default_context(cafile=ca_file)
    with socket.create_connection((host, 443), timeout=5) as s, ctx.wrap_socket(s, server_hostname=host) as t:
        cert = t.getpeercert()
        issuer = dict(x[0] for x in cert["issuer"])["commonName"]
        results.append(step(4, "Có CA nội bộ -> TLS hợp lệ", True,
                            f"{t.version()}, CN={dict(x[0] for x in cert['subject'])['commonName']}, "
                            f"cấp bởi '{issuer}', hết hạn {cert['notAfter']}"))

    # 5. Gọi API không token
    status, body = _raw_get(f"{base}{path}", ctx)
    results.append(step(5, f"GET {path} không token -> 401", status == 401, f"HTTP {status}"))

    # 6. Secret sai
    bad = FusioClient(base, key or "x", "sai-secret", ca_file)
    try:
        bad.get(path, query)
        results.append(step(6, "Secret sai -> không lấy được token", False))
    except urllib.error.HTTPError as e:
        results.append(step(6, "Secret sai -> không lấy được token", e.code in (400, 401),
                            f"HTTP {e.code} {_json_or_text(e.read())}"))

    if not key or not secret:
        print("\nChưa có APP_KEY/APP_SECRET (.env: BAO_CAO_X_APP_KEY / BAO_CAO_X_APP_SECRET) -> dừng ở đây.")
        raise SystemExit(1)

    # 7-8. Đúng key/secret: lấy token, gọi API, gọi lần 2 dùng lại token
    client = FusioClient(base, key, secret, ca_file)
    try:
        status, body = client.get(path, query)
    except urllib.error.HTTPError as e:
        step(7, "Key/secret đúng -> lấy được token", False, f"HTTP {e.code} {_json_or_text(e.read())}")
        raise SystemExit(1)
    rows = body.get("entry") if isinstance(body, dict) else None
    results.append(step(7, f"Key/secret đúng -> GET {path} trả dữ liệu", status == 200,
                        f"HTTP {status}, {len(rows) if rows is not None else '?'} dòng"
                        + (f", dòng đầu {json.dumps(rows[0], ensure_ascii=False)}" if rows else
                           f", body {body}" if status != 200 else "")))
    client.get(path, query)
    results.append(step(8, "Gọi lần 2 dùng lại token đã cache", client.token_requests == 1,
                        f"số lần xin token: {client.token_requests}, token còn "
                        f"{int(client.expires_at - time.time())} s"))

    print(f"\n{sum(results)}/{len(results)} bước đạt")
    raise SystemExit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
