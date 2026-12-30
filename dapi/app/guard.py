"""Lớp bảo vệ của Data API khi chạy như sản phẩm (AUTH_MODE=jwt, profile dapi).

Người gọi API là NGƯỜI DÙNG (21/12/2026): mỗi người tự tạo client Keycloak trong SSA, lấy token bằng OAuth2
client_credentials (POST https://netserve:9443/oauth/token) rồi gọi API với "Authorization: Bearer <token>".
Mỗi request tới một API đã đăng đi qua các bước, theo thứ tự, trước khi chạm StarRocks:
  1. JWT: chữ ký (JWKS của realm), issuer, hạn, audience "dapi-api". client_id = claim azp.
  2. Chính sách của client, do control plane ghi vào Redis (dapi:client:<client_id>): client chưa thu hồi / hết hạn,
     token cấp sau lần đặt secret gần nhất (tạo lại secret là token cũ mất hiệu lực ngay), người dùng đã được duyệt
     dùng API này, IP nguồn nằm trong danh sách IP được duyệt cho đúng API này. Đọc Redis mỗi request -> thu
     hồi / đổi quyền có hiệu lực ngay, không chờ token hết hạn.
  3. Tốc độ gọi của người dùng trên API này (rpm + burst, GCRA trong một Lua script nguyên tử). Request bị từ chối
     không trừ hạn mức.
     Cùng lúc đó: số request đang xử lý của người dùng (mọi API, mọi pod cộng lại) không quá CALLER_MAX_CONCURRENCY.
  4. Data API chạy SQL bằng tài khoản dapi_runner + EXECUTE AS <người dùng> (StarRocks/Ranger kiểm quyền SELECT của
     chính người đó). Sau khi trả lời: nhả slot, ghi một dòng usage vào Redis Stream (không ghi header, không ghi token).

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

from app import metrics

log = logging.getLogger("data_api.guard")

AUTH_MODE = os.getenv("AUTH_MODE", "none")
ENABLED = AUTH_MODE == "jwt"
POLICY_REDIS_URL = os.getenv("POLICY_REDIS_URL", "")
OIDC_ISSUER = os.getenv("OIDC_ISSUER", "")              # iss trong token: URL công khai của realm
OIDC_JWKS_URL = os.getenv("OIDC_JWKS_URL", "")          # lấy khoá ký qua kênh nội bộ
OIDC_AUDIENCE = os.getenv("OIDC_AUDIENCE", "dapi-api")
TRUSTED_PROXIES = [ipaddress.ip_network(x.strip()) for x in os.getenv("TRUSTED_PROXIES", "").split(",") if x.strip()]
# Proxy theo tên (IP container đổi mỗi lần tạo lại): phân giải lại mỗi 30s, không chặn event loop
TRUSTED_PROXY_HOSTS = [x.strip() for x in os.getenv("TRUSTED_PROXY_HOSTS", "").split(",") if x.strip()]
_proxy_ips: set = set()
_proxy_resolved_at = 0.0
POLICY_STALE_SEC = float(os.getenv("POLICY_STALE_SEC", "30"))   # Redis lỗi: dùng chính sách đã đọc trong 30s
QUOTA_UTC_OFFSET = dt.timedelta(hours=float(os.getenv("QUOTA_UTC_OFFSET_HOURS", "7")))  # quota ngày theo giờ VN
# Số request đang xử lý cùng lúc của một người gọi, cộng mọi pod (0 = không giới hạn). Để một người không chiếm hết kết
# nối StarRocks (pool chung của mỗi process, main.StarRocks) và luồng xử lý của người khác.
CALLER_MAX_CONCURRENCY = int(os.getenv("CALLER_MAX_CONCURRENCY", "8"))
USAGE_STREAM = "dapi:usage"
USAGE_MAXLEN = int(os.getenv("USAGE_STREAM_MAXLEN", "500000"))
CLOCK_LEEWAY_SEC = 30


class Deny(Exception):
    def __init__(self, status: int, code: str, message: str, hint: str | None = None,
                 headers: dict[str, str] | None = None) -> None:
        self.status, self.code, self.message, self.hint = status, code, message, hint
        self.headers = headers or {}


# --------------------------------------------------------------------------- JWT
# Guard nhận token client_credentials; portal dùng chung cho đăng nhập SSO và token người dùng do SSA chuyển sang.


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
        raise Deny(401, "INVALID_TOKEN", "Invalid token") from None
    if header.get("alg") != "RS256":
        raise Deny(401, "INVALID_TOKEN", "Invalid token")
    try:
        key = await jwks.get(header.get("kid"))
    except (httpx.HTTPError, ValueError) as e:
        log.error("Không tải được JWKS: %s", e)
        raise Deny(503, "AUTH_UNAVAILABLE", "Token verification unavailable, retry later") from None
    if key is None:
        raise Deny(401, "INVALID_TOKEN", "Token not signed by the authorization server")
    try:
        claims = jwt.decode(token, key.key, algorithms=["RS256"], audience=audience, issuer=issuer,
                            leeway=CLOCK_LEEWAY_SEC, options={"require": ["exp", "iat", "iss", "aud"]})
    except jwt.ExpiredSignatureError:
        raise Deny(401, "TOKEN_EXPIRED", "Token expired", "Request a new token from the token endpoint") from None
    except jwt.PyJWTError:
        raise Deny(401, "INVALID_TOKEN", "Invalid token") from None
    if typ and claims.get("typ") != typ:
        raise Deny(401, "INVALID_TOKEN", "Wrong token type")
    return claims


# --------------------------------------------------------------------------- hạn mức (Lua, nguyên tử)

# Hai tầng hạn mức: của HỆ THỐNG (mọi API cộng lại) và của hệ thống trên API này (grant, tuỳ chọn). Cả hai phải qua.
# KEYS: 1 = GCRA TAT hệ thống, 2 = quota ngày hệ thống, 3 = zset request đang chạy của hệ thống,
#       4 = zset request đang chạy của API (mọi hệ thống), 5 = GCRA TAT grant, 6 = quota ngày grant, 7 = zset grant
# ARGV: 1 rpm, 2 burst, 3 concurrency, 4 quota/ngày (0 = không), 5 request id, 6 giữ slot tối đa (ms), 7 TTL quota (s),
#       8 số request đồng thời tối đa của API (0 = không giới hạn), 9 rpm grant, 10 burst grant, 11 concurrency grant,
#       12 quota/ngày grant (0 = không đặt)
# Trả: {mã, còn lại, x}; mã 0 = cho qua (x = 1: "còn lại" theo hệ thống, 2: theo grant), 1 = vượt tốc độ, 2 = hết quota
# ngày, 3 = quá số request đồng thời của hệ thống, 4 = API đang chạy đủ số request đồng thời, 5/6/7 = như 1/2/3 nhưng
# của grant; khi từ chối x = chờ bao lâu (ms, -1 = tới nửa đêm).
# Cho qua thì trả thêm số liệu cho header X-DAPI-Usage: {0, còn lại, x, còn lại theo rpm hệ thống, theo rpm grant
# (-1 = không đặt), số request hôm nay của hệ thống, của grant, số request đang chạy của hệ thống, của grant}.
# Số request trong ngày luôn được đếm (kể cả khi không đặt quota) để báo cho bên gọi.
# Kiểm hết rồi mới ghi: request bị từ chối không làm hao hạn mức nào.
ADMIT_LUA = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local function full(key, limit)
  if limit <= 0 then return false end
  redis.call('ZREMRANGEBYSCORE', key, '-inf', now)
  return redis.call('ZCARD', key) >= limit
end
local function spent(key, quota)
  return quota > 0 and tonumber(redis.call('GET', key) or '0') >= quota
end
local function gcra(key, rpm, burst)
  if rpm <= 0 then return true, nil, 0, -1 end
  local T = 60000 / rpm
  local tau = T * burst
  local tat = tonumber(redis.call('GET', key) or '0')
  if tat < now then tat = now end
  local new_tat = tat + T
  local diff = new_tat - now
  if diff > tau then return false, nil, math.ceil(diff - tau), 0 end
  return true, new_tat, diff, math.floor((tau - diff) / T)
end
local conc, gconc = tonumber(ARGV[3]), tonumber(ARGV[11])
local quota, gquota = tonumber(ARGV[4]), tonumber(ARGV[12])
if full(KEYS[3], conc) then return {3, 0, 1000} end
if full(KEYS[7], gconc) then return {7, 0, 1000} end
if spent(KEYS[2], quota) then return {2, 0, -1} end
if spent(KEYS[6], gquota) then return {6, 0, -1} end
local ok1, tat1, d1, r1 = gcra(KEYS[1], tonumber(ARGV[1]), tonumber(ARGV[2]))
if not ok1 then return {1, 0, d1} end
local ok2, tat2, d2, r2 = gcra(KEYS[5], tonumber(ARGV[9]), tonumber(ARGV[10]))
if not ok2 then return {5, 0, d2} end
if tat1 then redis.call('SET', KEYS[1], string.format('%.3f', tat1), 'PX', math.ceil(d1) + 1000) end
if tat2 then redis.call('SET', KEYS[5], string.format('%.3f', tat2), 'PX', math.ceil(d2) + 1000) end
local ttl, hold, rid = tonumber(ARGV[7]), tonumber(ARGV[6]), ARGV[5]
local q1 = redis.call('INCR', KEYS[2]); redis.call('EXPIRE', KEYS[2], ttl)
local q2 = redis.call('INCR', KEYS[6]); redis.call('EXPIRE', KEYS[6], ttl)
local inflight = {0, 0}
for i, lim in ipairs({conc, gconc}) do
  local key = KEYS[({3, 7})[i]]
  if lim > 0 then
    redis.call('ZADD', key, now + hold, rid); redis.call('PEXPIRE', key, hold + 1000)
    inflight[i] = redis.call('ZCARD', key)
  end
end
local rem, tier = r1, 1
if r2 >= 0 and (r1 < 0 or r2 < r1) then rem, tier = r2, 2 end
return {0, rem, tier, r1, r2, q1, q2, inflight[1], inflight[2]}
"""


def _quota_day() -> tuple[str, int]:
    """Khoá ngày (giờ địa phương) và số giây tới nửa đêm."""
    local = dt.datetime.now(dt.timezone.utc) + QUOTA_UTC_OFFSET
    midnight = (local + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return local.strftime("%Y%m%d"), int((midnight - local).total_seconds()) + 1


def _quota_reset_at() -> str:
    """Nửa đêm kế tiếp theo giờ của quota, ISO 8601 có múi giờ (vd 2026-12-19T00:00:00+07:00)."""
    tz = dt.timezone(QUOTA_UTC_OFFSET)
    local = dt.datetime.now(tz)
    return (local + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()


def usage_header(g: dict, res: list) -> str:
    """X-DAPI-Usage: hạn mức đã dùng của người gọi trên API này và số request hôm nay (mọi API), để bên gọi tự giảm
    tốc trước khi bị 429 (như X-Business-Use-Case-Usage của Graph API)."""
    _, _, _, _, r2, q1, q2, _, _ = res
    api = {"calls_today": int(q2)}
    if g.get("rpm") and int(r2) >= 0:
        api.update(rpm=g["rpm"], rpm_remaining=int(r2))
    return json.dumps({"api": api, "user": {"calls_today": int(q1)}, "resets_at": _quota_reset_at()},
                      separators=(",", ":"))


# --------------------------------------------------------------------------- guard


class Ticket:
    __slots__ = ("user", "client_id", "api", "rid", "conc_key", "slot", "headers", "ip", "started")

    def __init__(self, **kw: Any) -> None:
        for k in self.__slots__:
            setattr(self, k, kw.get(k))


class Guard:
    def __init__(self) -> None:
        self.redis = aioredis.Redis.from_url(POLICY_REDIS_URL, socket_timeout=0.5, socket_connect_timeout=0.5,
                                             decode_responses=True)
        self.admit_script = self.redis.register_script(ADMIT_LUA)
        self.local: dict[str, tuple[Optional[dict], float]] = {}
        self.jwks = Jwks(OIDC_JWKS_URL)

    async def policy(self, client_id: str) -> Optional[dict]:
        """Bản đã đọc giữ trong bộ nhớ để dùng khi Redis lỗi (tối đa POLICY_STALE_SEC). Token đã qua kiểm chữ ký nên
        client_id không phải chuỗi tùy ý của bên ngoài."""
        try:
            raw = await self.redis.get(f"dapi:client:{client_id}")
        except aioredis.RedisError as e:
            hit = self.local.get(client_id)
            if hit and time.monotonic() - hit[1] < POLICY_STALE_SEC:
                log.warning("Redis lỗi (%s), dùng chính sách đã đọc của %s", e, client_id)
                return hit[0]
            raise Deny(503, "AUTHZ_UNAVAILABLE", "Authorization check unavailable, retry later") from None
        p = json.loads(raw) if raw else None
        if p:
            self.local[client_id] = (p, time.monotonic())
        else:
            self.local.pop(client_id, None)
        return p

    async def admit(self, scope: dict, api: str, timeout_sec: int) -> Ticket:
        ticket, p = await self.authenticate(scope, api)
        ip = ticket.ip
        g = (p.get("g") or {}).get(api)
        if g is None:
            raise _attach(Deny(403, "API_NOT_GRANTED", f"You have not been granted access to {api}",
                               "Request access in SSA (API catalog > Request access)"), ticket)
        if not ip_allowed(ip, g.get("ips") or []):
            raise _attach(Deny(403, "IP_NOT_ALLOWED", f"IP {ip} is not allowed for {api}",
                               "Call from an IP approved for this API, or file a request to add it"), ticket)
        return await self._rate(ticket, p, g, api, timeout_sec)

    async def authenticate(self, scope: dict, api: str = "") -> tuple[Ticket, dict]:
        """Bước 1-2: token hợp lệ, client còn hiệu lực. Trả (ticket, chính sách của client). Dùng riêng cho
        /jobs/... (kết quả xuất file): quyền trên đúng API của job do handler kiểm theo chính sách này."""
        await refresh_proxy_hosts()
        ip = client_ip(scope)
        rid = header(scope, b"x-request-id") or str(uuid.uuid4())
        ticket = Ticket(api=api, rid=rid, ip=ip, headers=[], started=time.perf_counter())
        token = bearer(scope)
        if not token:
            raise _attach(Deny(401, "UNAUTHENTICATED", "Missing access token",
                               "Get a token with your client_id and client_secret (OAuth2 client_credentials) "
                               "and send it as Authorization: Bearer <token>",
                               {"WWW-Authenticate": 'Bearer realm="dapi"'}), ticket)
        bad = {"WWW-Authenticate": 'Bearer realm="dapi", error="invalid_token"'}
        try:
            claims = await verify_jwt(self.jwks, token, OIDC_AUDIENCE, OIDC_ISSUER)
        except Deny as d:
            d.headers = {**bad, **d.headers} if d.status == 401 else d.headers
            raise _attach(d, ticket) from None
        ticket.client_id = claims.get("azp") or claims.get("client_id")
        p = await self.policy(ticket.client_id) if ticket.client_id else None
        if not p:
            raise _attach(Deny(401, "UNKNOWN_CLIENT", "This client cannot call the Data API",
                               "Use the client shown in SSA under My API Access", bad), ticket)
        ticket.user = p["u"]
        if p["st"] == "revoked":
            raise _attach(Deny(401, "CLIENT_REVOKED", "Client revoked",
                               "Ask an administrator for a new client (SSA > Admin > API Access)", bad), ticket)
        if p["st"] == "expired" or (p.get("exp") is not None and time.time() >= p["exp"]):
            raise _attach(Deny(401, "CLIENT_EXPIRED", "Client expired",
                               "Ask an administrator for a new client (SSA > Admin > API Access)", bad), ticket)
        if claims.get("iat", 0) < p.get("nbf", 0):
            raise _attach(Deny(401, "TOKEN_REVOKED", "Token was issued before the client secret changed",
                               "Request a new token with the current secret", bad), ticket)
        return ticket, p

    async def _rate(self, ticket: Ticket, p: dict, g: dict, api: str, timeout_sec: int) -> Ticket:
        day, ttl = _quota_day()
        u = p["u"]
        hold_ms = (timeout_sec + 5) * 1000      # pod chết giữa chừng: chỗ tự trống sau chừng này
        slot = uuid.uuid4().hex                 # không dùng X-Request-Id: bên gọi gửi trùng id thì đếm thiếu
        try:
            # Script hai tầng dùng lại từ bản theo hệ thống: tầng chung (người dùng) giữ số request đang xử lý và đếm số
            # request hôm nay, tầng riêng (người dùng trên API này) giữ tốc độ đã duyệt.
            res = await self.admit_script(
                keys=[f"dapi:rl:u:{u}", f"dapi:q:u:{u}:{day}", f"dapi:conc:u:{u}", f"dapi:aconc:{api}",
                      f"dapi:rl:u:{u}:{api}", f"dapi:q:u:{u}:{api}:{day}", f"dapi:conc:u:{u}:{api}"],
                args=[0, 1, CALLER_MAX_CONCURRENCY, 0, slot, hold_ms, ttl, 0, g.get("rpm", 0), g.get("burst", 1), 0, 0])
        except aioredis.RedisError as e:
            # Không kiểm được tốc độ: vẫn phục vụ (quyền đã qua). Trần tài nguyên vẫn do StarRocks giữ.
            log.warning("Redis lỗi khi kiểm hạn mức của %s: %s", u, e)
            return ticket
        code, remaining, x = res[:3]
        if code == 3:
            raise _attach(Deny(429, "TOO_MANY_CONCURRENT",
                               f"You already have {CALLER_MAX_CONCURRENCY} requests in progress",
                               "Wait for one of them to finish, then retry", {"Retry-After": "1"}), ticket)
        if code != 0:
            raise _attach(Deny(429, "RATE_LIMITED", f"Rate limit of {g['rpm']} requests per minute on {api} exceeded",
                               "Slow down and retry after Retry-After seconds",
                               {"Retry-After": str(max(1, -(-int(x) // 1000))),
                                "RateLimit-Limit": str(g["rpm"]), "RateLimit-Remaining": "0"}), ticket)
        if CALLER_MAX_CONCURRENCY > 0:
            ticket.conc_key, ticket.slot = f"dapi:conc:u:{u}", slot
        if g.get("rpm"):
            ticket.headers += [(b"ratelimit-limit", str(g["rpm"]).encode()),
                               (b"ratelimit-remaining", str(max(0, int(remaining))).encode())]
        if len(res) >= 9:
            ticket.headers.append((b"x-dapi-usage", usage_header(g, res).encode()))
        return ticket

    async def release(self, ticket: Ticket) -> None:
        """Trả chỗ trong số request đang xử lý của người gọi. Redis lỗi: chỗ tự trống khi hết hạn giữ."""
        if ticket.conc_key:
            key, ticket.conc_key = ticket.conc_key, None
            try:
                await self.redis.zrem(key, ticket.slot)
            except aioredis.RedisError as e:
                log.warning("Không trả được chỗ của %s: %s", ticket.user, e)

    async def finish(self, ticket: Ticket, status: int, code: str = "", cache: str = "", rows: str = "",
                     size: int = 0, steps: Optional[dict[str, float]] = None,
                     export: bool = False) -> None:
        """steps: ms từng bước (metrics.STEPS). Ghi vào usage từng lần gọi, cộng dồn vào số đo Prometheus."""
        ms = (time.perf_counter() - ticket.started) * 1000
        steps = steps or {}
        metrics.observe_request(ticket.api or "", status, code, ms, steps, int(rows or 0), size, export)
        event = {"ts": f"{time.time():.3f}", "rid": ticket.rid or "", "user": ticket.user or "",
                 "cid": ticket.client_id or "", "api": ticket.api or "", "st": str(status), "code": code,
                 "ms": f"{ms:.1f}", "ip": ticket.ip or "", "cache": cache, "rows": rows, "bytes": str(size),
                 **{f"{k}_ms": f"{v:.1f}" for k, v in steps.items()}}
        try:
            pipe = self.redis.pipeline(transaction=False)
            if ticket.conc_key:
                pipe.zrem(ticket.conc_key, ticket.slot)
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


def bearer(scope: dict) -> Optional[str]:
    auth = (header(scope, b"authorization") or "").strip()
    return (auth[7:].strip() or None) if auth[:7].lower() == "bearer " else None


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


# Kết quả xuất file (app/export.py): chỉ xác thực ở đây; handler kiểm job thuộc người gọi và người đó còn được gọi
# đúng API của job từ IP này. Không tính vào hạn mức gọi API, không ghi usage.
JOBS_PREFIX = "/jobs/"


class GuardMiddleware:
    """Chỉ bọc các path của API đã đăng (resolve(path) -> (tên API, timeout, số request song song tối đa của API)
    hoặc None). /health, /openapi.json… đi thẳng."""

    def __init__(self, app: Callable, resolve: Callable[[str], Optional[tuple[str, int, int]]]) -> None:
        self.app = app
        self.resolve = resolve
        self.guard = Guard()

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if scope["path"].startswith(JOBS_PREFIX):
            return await self._jobs(scope, receive, send)
        hit = self.resolve(scope["path"])
        if hit is None:
            return await self.app(scope, receive, send)
        api, timeout_sec = hit
        try:
            ticket = await self.guard.admit(scope, api, timeout_sec)
        except Deny as d:
            await _deny(send, d)
            t = getattr(d, "ticket", None)
            if t is not None:
                await self.guard.finish(t, d.status, d.code)
            return

        # Data API chạy SQL bằng EXECUTE AS đúng người dùng này (STARROCKS_IMPERSONATE)
        scope.setdefault("state", {})["dapi_user"] = ticket.user
        state = {"status": 500, "cache": "", "code": "", "rows": "", "size": 0, "steps": {}, "sent_from": 0.0,
                 "export": False}

        async def send_wrapper(message: dict) -> None:
            if message["type"] == "http.response.start":
                state["status"] = message["status"]
                hdrs = list(message.get("headers", []))
                for k, v in hdrs:
                    k = k.lower()
                    if k == b"x-cache":
                        state["cache"] = v.decode()
                    elif k == b"x-error-code":
                        state["code"] = v.decode()
                    elif k == b"x-row-count":
                        state["rows"] = v.decode()
                    elif k == b"x-job-id":
                        state["export"] = True
                    elif k == b"server-timing":
                        state["steps"] = metrics.steps_of(v.decode())
                state["sent_from"] = time.perf_counter()
                total = (time.perf_counter() - ticket.started) * 1000
                message = {**message, "headers": hdrs + ticket.headers + [
                    (b"x-request-id", ticket.rid.encode()), (b"server-timing", f"total;dur={total:.1f}".encode())]}
            if message["type"] == "http.response.body" and not message.get("more_body"):
                # Trước mảnh cuối: client nhận đủ rồi gửi ngay request kế tiếp thì chỗ đã trống
                await self.guard.release(ticket)
            await send(message)
            if message["type"] == "http.response.body":   # đếm sau khi gửi: client ngắt giữa chừng thì không tính phần đó
                state["size"] += len(message.get("body", b""))

        metrics.IN_PROGRESS.inc()
        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            metrics.IN_PROGRESS.dec()
            if state["sent_from"]:
                state["steps"]["send"] = (time.perf_counter() - state["sent_from"]) * 1000
            await self.guard.finish(ticket, state["status"], state["code"], state["cache"], state["rows"],
                                    state["size"], state["steps"], state["export"])

    async def _jobs(self, scope: dict, receive: Callable, send: Callable) -> None:
        try:
            ticket, p = await self.guard.authenticate(scope)
        except Deny as d:
            return await _deny(send, d)
        st = scope.setdefault("state", {})
        st.update(dapi_user=ticket.user, dapi_grants=p.get("g") or {}, dapi_ip=ticket.ip)

        async def send_wrapper(message: dict) -> None:
            if message["type"] == "http.response.start":
                message = {**message, "headers": list(message.get("headers", [])) +
                           [(b"x-request-id", ticket.rid.encode())]}
            await send(message)

        await self.app(scope, receive, send_wrapper)


async def _deny(send: Callable, d: Deny) -> None:
    body = {"error": {k: v for k, v in (("code", d.code), ("message", d.message), ("hint", d.hint)) if v}}
    headers = [(b"content-type", b"application/json")]
    headers += [(k.lower().encode(), v.encode()) for k, v in d.headers.items()]
    await send({"type": "http.response.start", "status": d.status, "headers": headers})
    await send({"type": "http.response.body", "body": json.dumps(body, ensure_ascii=False).encode()})
