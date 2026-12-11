"""Lớp bảo vệ của Data API khi chạy như sản phẩm (AUTH_MODE=jwt, profile dap).

Mỗi request tới một API đã đăng đi qua các bước, theo thứ tự, trước khi chạm StarRocks:
  1. Bearer token: JWT do Keycloak ký (RS256), đúng issuer, audience "dap-api", còn hạn.
  2. Chính sách của credential (client_id = claim azp), do control plane ghi vào Redis:
     credential còn hiệu lực, hệ thống không bị tạm khóa, IP nguồn nằm trong allow-list, API đã được cấp.
     Đọc Redis mỗi request -> khóa/thu hồi/đổi quyền có hiệu lực ngay, kể cả với token còn hạn.
  3. Hạn mức của HỆ THỐNG (mọi credential của hệ thống dùng chung), kiểm trong MỘT Lua script nguyên tử:
     số request đồng thời, quota ngày, tốc độ (GCRA: rpm + burst). Request bị từ chối không trừ hạn mức nào.
  4. Sau khi trả lời: nhả slot đồng thời, ghi một dòng usage vào Redis Stream (không ghi header, không ghi token).

Lỗi trả đúng mã (401/403/429/503) với cùng định dạng {"error": {code, message, hint}} như lỗi của Data API,
429 có Retry-After đúng theo thời điểm được gọi lại. 429 không bị tính là "dò mật khẩu" và không khóa IP.
"""

import asyncio
import datetime as dt
import ipaddress
import json
import logging
import os
import time
import uuid
from typing import Any, Callable, Optional

import httpx
import jwt
import redis.asyncio as aioredis

log = logging.getLogger("data_api.guard")

AUTH_MODE = os.getenv("AUTH_MODE", "none")
OIDC_ISSUER = os.getenv("OIDC_ISSUER", "")              # iss trong token: URL công khai của realm
OIDC_JWKS_URL = os.getenv("OIDC_JWKS_URL", "")          # lấy khoá ký qua kênh nội bộ
OIDC_AUDIENCE = os.getenv("OIDC_AUDIENCE", "dap-api")
POLICY_REDIS_URL = os.getenv("POLICY_REDIS_URL", "")
TOKEN_URL = os.getenv("TOKEN_URL", "")                  # chỉ để ghi vào OpenAPI
TRUSTED_PROXIES = [ipaddress.ip_network(x.strip()) for x in os.getenv("TRUSTED_PROXIES", "").split(",") if x.strip()]
# Proxy theo tên (IP container đổi mỗi lần tạo lại): phân giải lại mỗi 30s, không chặn event loop
TRUSTED_PROXY_HOSTS = [x.strip() for x in os.getenv("TRUSTED_PROXY_HOSTS", "").split(",") if x.strip()]
_proxy_ips: set = set()
_proxy_resolved_at = 0.0
POLICY_STALE_SEC = float(os.getenv("POLICY_STALE_SEC", "30"))   # Redis lỗi: dùng chính sách đã đọc trong 30s
QUOTA_UTC_OFFSET = dt.timedelta(hours=float(os.getenv("QUOTA_UTC_OFFSET_HOURS", "7")))  # quota ngày theo giờ VN
USAGE_STREAM = "dap:usage"
USAGE_MAXLEN = int(os.getenv("USAGE_STREAM_MAXLEN", "500000"))
CLOCK_LEEWAY_SEC = 30


class Deny(Exception):
    def __init__(self, status: int, code: str, message: str, hint: str | None = None,
                 headers: dict[str, str] | None = None) -> None:
        self.status, self.code, self.message, self.hint = status, code, message, hint
        self.headers = headers or {}


# --------------------------------------------------------------------------- JWT


class Jwks:
    """Khoá ký của Keycloak, lấy theo kid. Gặp kid lạ (Keycloak đổi khoá) thì tải lại, tối đa 1 lần / 10 s."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.keys: dict[str, jwt.PyJWK] = {}
        self.fetched = 0.0
        self.lock = asyncio.Lock()

    async def get(self, kid: str | None) -> Optional[jwt.PyJWK]:
        if kid in self.keys:
            return self.keys[kid]
        async with self.lock:
            if kid not in self.keys and time.monotonic() - self.fetched > 10:
                await self._refresh()
        return self.keys.get(kid) if kid else None

    async def _refresh(self) -> None:
        self.fetched = time.monotonic()
        async with httpx.AsyncClient(timeout=3) as c:
            r = await c.get(self.url)
            r.raise_for_status()
        keys = {}
        for k in r.json().get("keys", []):
            if k.get("use", "sig") == "sig" and k.get("kid") and k.get("alg") == "RS256":
                keys[k["kid"]] = jwt.PyJWK(k)
        self.keys = keys
        log.info("JWKS: %d khoá ký", len(keys))


async def verify_jwt(jwks: Jwks, token: str, audience: str, issuer: str, typ: str | None = "Bearer") -> dict:
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError:
        raise Deny(401, "INVALID_TOKEN", "Token không hợp lệ") from None
    if header.get("alg") != "RS256":
        raise Deny(401, "INVALID_TOKEN", "Token không hợp lệ")
    try:
        key = await jwks.get(header.get("kid"))
    except (httpx.HTTPError, ValueError) as e:
        log.error("Không tải được JWKS: %s", e)
        raise Deny(503, "AUTH_UNAVAILABLE", "Chưa kiểm được token, thử lại sau") from None
    if key is None:
        raise Deny(401, "INVALID_TOKEN", "Token không được ký bởi máy chủ xác thực")
    try:
        claims = jwt.decode(token, key.key, algorithms=["RS256"], audience=audience, issuer=issuer,
                            leeway=CLOCK_LEEWAY_SEC, options={"require": ["exp", "iat", "iss", "aud"]})
    except jwt.ExpiredSignatureError:
        raise Deny(401, "TOKEN_EXPIRED", "Token đã hết hạn", "Xin token mới tại token endpoint") from None
    except jwt.PyJWTError:
        raise Deny(401, "INVALID_TOKEN", "Token không hợp lệ") from None
    if typ and claims.get("typ") != typ:
        raise Deny(401, "INVALID_TOKEN", "Sai loại token")
    return claims


# --------------------------------------------------------------------------- hạn mức (Lua, nguyên tử)

# KEYS: 1 = GCRA TAT, 2 = quota ngày, 3 = zset request đang chạy
# ARGV: 1 rpm, 2 burst, 3 concurrency, 4 quota/ngày (0 = không), 5 request id, 6 giữ slot tối đa (ms), 7 TTL quota (s)
# Trả: {mã, còn lại, chờ ms}; mã 0 = cho qua, 1 = vượt tốc độ, 2 = hết quota ngày, 3 = quá số request đồng thời.
# Kiểm hết rồi mới ghi: request bị từ chối không làm hao hạn mức nào.
ADMIT_LUA = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local conc = tonumber(ARGV[3])
if conc > 0 then
  redis.call('ZREMRANGEBYSCORE', KEYS[3], '-inf', now)
  if redis.call('ZCARD', KEYS[3]) >= conc then return {3, 0, 1000} end
end
local quota = tonumber(ARGV[4])
if quota > 0 then
  local used = tonumber(redis.call('GET', KEYS[2]) or '0')
  if used >= quota then return {2, 0, -1} end
end
local rpm = tonumber(ARGV[1])
local burst = tonumber(ARGV[2])
local remaining = -1
local new_tat = 0
local diff = 0
if rpm > 0 then
  local T = 60000 / rpm
  local tau = T * burst
  local tat = tonumber(redis.call('GET', KEYS[1]) or '0')
  if tat < now then tat = now end
  new_tat = tat + T
  diff = new_tat - now
  if diff > tau then return {1, 0, math.ceil(diff - tau)} end
  remaining = math.floor((tau - diff) / T)
  redis.call('SET', KEYS[1], string.format('%.3f', new_tat), 'PX', math.ceil(diff) + 1000)
end
if quota > 0 then
  redis.call('INCR', KEYS[2])
  redis.call('EXPIRE', KEYS[2], tonumber(ARGV[7]))
end
if conc > 0 then
  redis.call('ZADD', KEYS[3], now + tonumber(ARGV[6]), ARGV[5])
  redis.call('PEXPIRE', KEYS[3], tonumber(ARGV[6]) + 1000)
end
return {0, remaining, 0}
"""


def _quota_day() -> tuple[str, int]:
    """Khoá ngày (giờ địa phương) và số giây tới nửa đêm."""
    local = dt.datetime.now(dt.timezone.utc) + QUOTA_UTC_OFFSET
    midnight = (local + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return local.strftime("%Y%m%d"), int((midnight - local).total_seconds()) + 1


# --------------------------------------------------------------------------- guard


class Ticket:
    __slots__ = ("system", "client_id", "api", "rid", "conc_key", "headers", "ip", "started")

    def __init__(self, **kw: Any) -> None:
        for k in self.__slots__:
            setattr(self, k, kw.get(k))


class Guard:
    def __init__(self) -> None:
        self.redis = aioredis.Redis.from_url(POLICY_REDIS_URL, socket_timeout=0.5, socket_connect_timeout=0.5,
                                             decode_responses=True)
        self.jwks = Jwks(OIDC_JWKS_URL)
        self.admit_script = self.redis.register_script(ADMIT_LUA)
        self.local: dict[str, tuple[Optional[dict], float]] = {}

    async def policy(self, client_id: str) -> Optional[dict]:
        try:
            raw = await self.redis.get(f"dap:client:{client_id}")
        except aioredis.RedisError as e:
            hit = self.local.get(client_id)
            if hit and time.monotonic() - hit[1] < POLICY_STALE_SEC:
                log.warning("Redis lỗi (%s), dùng chính sách đã đọc của %s", e, client_id)
                return hit[0]
            raise Deny(503, "AUTHZ_UNAVAILABLE", "Chưa kiểm được quyền, thử lại sau") from None
        p = json.loads(raw) if raw else None
        self.local[client_id] = (p, time.monotonic())
        return p

    async def admit(self, scope: dict, api: str, timeout_sec: int) -> Ticket:
        await refresh_proxy_hosts()
        ip = client_ip(scope)
        rid = header(scope, b"x-request-id") or str(uuid.uuid4())
        ticket = Ticket(api=api, rid=rid, ip=ip, headers=[], started=time.perf_counter())
        auth = header(scope, b"authorization") or ""
        if not auth.lower().startswith("bearer "):
            raise _attach(Deny(401, "UNAUTHENTICATED", "Thiếu Bearer token",
                               "Xin token tại token endpoint (OAuth2 client_credentials)",
                               {"WWW-Authenticate": 'Bearer realm="dap"'}), ticket)
        try:
            claims = await verify_jwt(self.jwks, auth[7:].strip(), OIDC_AUDIENCE, OIDC_ISSUER)
        except Deny as d:
            if d.status == 401:
                d.headers["WWW-Authenticate"] = 'Bearer realm="dap", error="invalid_token"'
            raise _attach(d, ticket)
        ticket.client_id = claims.get("azp") or claims.get("client_id")
        p = await self.policy(ticket.client_id) if ticket.client_id else None
        if not p:
            raise _attach(Deny(401, "UNKNOWN_CLIENT", "Credential không được cấp cho Data API"), ticket)
        ticket.system = p["sys"]
        if p["st"] == "suspended":
            raise _attach(Deny(403, "SYSTEM_SUSPENDED", "Hệ thống đang bị tạm khóa", "Liên hệ quản trị Data API"),
                          ticket)
        if p["st"] != "active" or (p.get("exp") and time.time() > p["exp"]):
            raise _attach(Deny(401, "CREDENTIAL_REVOKED", "Credential đã bị thu hồi hoặc hết hạn",
                               "Dùng credential mới đã được bàn giao"), ticket)
        if p.get("nbf") and claims.get("iat", 0) < p["nbf"]:
            raise _attach(Deny(401, "TOKEN_REVOKED", "Token được cấp trước thời điểm thu hồi", "Xin token mới"),
                          ticket)
        if p.get("ips") and not ip_allowed(ip, p["ips"]):
            raise _attach(Deny(403, "IP_NOT_ALLOWED", f"IP {ip} không nằm trong danh sách được phép"), ticket)
        if api not in p.get("apis", []):
            raise _attach(Deny(403, "API_NOT_GRANTED", "Hệ thống chưa được cấp API này",
                               "Đề nghị quản trị cấp thêm API"), ticket)

        day, ttl = _quota_day()
        sysk = p["sys"]
        ticket.conc_key = f"dap:conc:{sysk}"
        hold_ms = (timeout_sec + 5) * 1000
        try:
            code, remaining, wait_ms = await self.admit_script(
                keys=[f"dap:rl:{sysk}", f"dap:q:{sysk}:{day}", ticket.conc_key],
                args=[p.get("rpm", 0), p.get("burst", 1), p.get("conc", 0), p.get("quota") or 0, rid, hold_ms, ttl])
        except aioredis.RedisError as e:
            # Không kiểm được hạn mức: vẫn phục vụ (chính sách quyền đã qua), không giữ slot đồng thời.
            log.warning("Redis lỗi khi kiểm hạn mức của %s: %s", sysk, e)
            ticket.conc_key = None
            return ticket
        rpm = p.get("rpm", 0)
        if code == 1:
            raise _attach(Deny(429, "RATE_LIMITED", f"Vượt tốc độ {rpm} request/phút của hệ thống",
                               "Giảm tốc độ gọi, thử lại sau Retry-After giây",
                               {"Retry-After": str(max(1, -(-int(wait_ms) // 1000))),
                                "RateLimit-Limit": str(rpm), "RateLimit-Remaining": "0"}), ticket)
        if code == 2:
            raise _attach(Deny(429, "QUOTA_EXCEEDED", f"Hết quota {p['quota']} request/ngày của hệ thống",
                               "Quota tính lại lúc 0h", {"Retry-After": str(ttl)}), ticket)
        if code == 3:
            raise _attach(Deny(429, "CONCURRENCY_LIMITED", f"Hệ thống đang có {p['conc']} request chạy cùng lúc",
                               "Chờ request trước xong rồi gọi tiếp", {"Retry-After": "1"}), ticket)
        if rpm:
            ticket.headers = [(b"ratelimit-limit", str(rpm).encode()),
                              (b"ratelimit-remaining", str(max(0, int(remaining))).encode())]
        return ticket

    async def finish(self, ticket: Ticket, status: int, code: str = "", cache: str = "") -> None:
        ms = (time.perf_counter() - ticket.started) * 1000
        event = {"ts": f"{time.time():.3f}", "rid": ticket.rid or "", "sys": ticket.system or "",
                 "cid": ticket.client_id or "", "api": ticket.api or "", "st": str(status), "code": code,
                 "ms": f"{ms:.1f}", "ip": ticket.ip or "", "cache": cache}
        try:
            pipe = self.redis.pipeline(transaction=False)
            if ticket.conc_key:
                pipe.zrem(ticket.conc_key, ticket.rid)
            pipe.xadd(USAGE_STREAM, event, maxlen=USAGE_MAXLEN, approximate=True)
            await pipe.execute()
        except aioredis.RedisError as e:
            log.warning("Không ghi được usage/nhả slot: %s", e)


def _attach(d: Deny, ticket: Ticket) -> Deny:
    d.ticket = ticket  # type: ignore[attr-defined]
    return d


def header(scope: dict, name: bytes) -> Optional[str]:
    for k, v in scope.get("headers", []):
        if k == name:
            return v.decode("latin-1")
    return None


async def refresh_proxy_hosts() -> None:
    global _proxy_ips, _proxy_resolved_at
    if not TRUSTED_PROXY_HOSTS or time.monotonic() - _proxy_resolved_at < 30:
        return
    _proxy_resolved_at = time.monotonic()
    loop = asyncio.get_running_loop()
    ips = set()
    for host in TRUSTED_PROXY_HOSTS:
        try:
            for info in await loop.getaddrinfo(host, None):
                ips.add(ipaddress.ip_address(info[4][0]))
        except OSError as e:
            log.warning("không phân giải được proxy %s: %s", host, e)
    if ips:
        _proxy_ips = ips


def client_ip(scope: dict) -> str:
    """IP thật của bên gọi: chỉ tin X-Real-IP khi request tới từ proxy tin cậy (netserve ghi đè header này)."""
    peer = (scope.get("client") or ("", 0))[0]
    try:
        addr = ipaddress.ip_address(peer)
    except ValueError:
        return peer
    if addr in _proxy_ips or any(addr in n for n in TRUSTED_PROXIES):
        real = header(scope, b"x-real-ip")
        if real:
            return real.strip()
    return peer


def ip_allowed(ip: str, cidrs: list[str]) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in ipaddress.ip_network(c, strict=False) for c in cidrs)


# --------------------------------------------------------------------------- ASGI middleware


class GuardMiddleware:
    """Chỉ bọc các path của API đã đăng (resolve(path) -> (tên API, timeout) hoặc None). /health, /openapi.json…
    đi thẳng."""

    def __init__(self, app: Callable, resolve: Callable[[str], Optional[tuple[str, int]]]) -> None:
        self.app = app
        self.resolve = resolve
        self.guard = Guard()

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        hit = self.resolve(scope["path"])
        if hit is None:
            return await self.app(scope, receive, send)
        api, timeout_sec = hit
        try:
            ticket = await self.guard.admit(scope, api, timeout_sec)
        except Deny as d:
            body = {"error": {k: v for k, v in (("code", d.code), ("message", d.message), ("hint", d.hint)) if v}}
            headers = [(b"content-type", b"application/json")]
            headers += [(k.lower().encode(), v.encode()) for k, v in d.headers.items()]
            await send({"type": "http.response.start", "status": d.status, "headers": headers})
            await send({"type": "http.response.body", "body": json.dumps(body, ensure_ascii=False).encode()})
            t = getattr(d, "ticket", None)
            if t is not None:
                t.conc_key = None
                await self.guard.finish(t, d.status, d.code)
            return

        state = {"status": 500, "cache": "", "code": ""}

        async def send_wrapper(message: dict) -> None:
            if message["type"] == "http.response.start":
                state["status"] = message["status"]
                hdrs = list(message.get("headers", []))
                for k, v in hdrs:
                    if k.lower() == b"x-cache":
                        state["cache"] = v.decode()
                    elif k.lower() == b"x-error-code":
                        state["code"] = v.decode()
                message = {**message, "headers": hdrs + ticket.headers + [(b"x-request-id", ticket.rid.encode())]}
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            await self.guard.finish(ticket, state["status"], state["code"], state["cache"])
