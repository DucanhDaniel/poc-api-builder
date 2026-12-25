"""Xuất kết quả bất đồng bộ (disposition=export), dùng chung cho Data API, worker xuất file và portal.

Luồng (bench/RESULTS.md mục 9):
  1. Data API (hoặc portal, khi người dùng bấm Export trong SSA) kiểm quyền gọi API như thường, dựng SQL của API với
     tham số, ghi job vào Redis (PENDING) và đẩy vào hàng đợi.
  2. Worker (app/export_worker.py, deployment riêng) lấy job:
       kết nối dapi_runner + EXECUTE AS <người gọi>:  CREATE TABLE dapi_tmp.`<user>@<api>@<job>` AS <SQL>
           -> Ranger kiểm SELECT, lọc dòng, che cột theo người gọi
       kết nối KHÁC của dapi_exporter:  INSERT INTO FILES(s3://<bucket>/<job>/) SELECT * FROM bảng đó; DROP bảng
     rồi ghi danh sách file vào job (SUCCEEDED / FAILED).
  3. Người gọi hỏi GET /jobs/<id>, tải GET /jobs/<id>/files/<n> qua Data API (không mở object storage ra ngoài).
     File tự xóa sau 1 ngày (luật lifecycle của bucket); job hết hạn trong Redis cùng lúc.
  4. Hủy (POST /jobs/<id>/cancel, hoặc trong SSA): job đang chờ bị rút khỏi hàng đợi ngay; job đang chạy thì worker
     KILL QUERY câu đang chạy (mỗi tài khoản tự kill được câu của chính nó), xóa bảng tạm và file ghi dở -> CANCELLED.

Chia lượt (24/12): mỗi người một hàng đợi. Khe rảnh của worker lấy job của người ĐANG CÓ ÍT JOB CHẠY NHẤT, bằng nhau thì
xoay vòng (người vừa được phục vụ xuống cuối). Một người tạo nhiều job nặng không chặn job của người khác phía sau:
người mới đến (0 job đang chạy) được khe trống kế tiếp. Không chiếm lại khe đang chạy (job đã chạy thì chạy tới xong).

Redis (dapi-redis, noeviction + AOF):
  dapi:export:job:<id>          JSON của job, TTL = EXPORT_RESULT_TTL_SEC
  dapi:export:q:<user>          list id đang chờ của một người (trong một người: ai trước chạy trước)
  dapi:export:ring              list người đang có job chờ, theo thứ tự xoay vòng; dapi:export:ring:set: cùng tập đó
  dapi:export:wake              token đánh thức khe rảnh của worker (mỗi job mới một token, giữ tối đa 64)
  dapi:export:user:<user>       zset id -> thời điểm tạo (danh sách job của người đó)
  dapi:export:active:<user>     set id đang PENDING/RUNNING (giới hạn số job cùng lúc của một người)
  dapi:export:running           zset id -> nhịp sống gần nhất của worker: job mồ côi khi worker chết, và đếm số job
                                đang chạy của từng người khi chia lượt
  dapi:export:cancel:<id>       có khóa = đã yêu cầu hủy (giá trị: người hủy)
"""

import asyncio
import datetime as dt
import decimal
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
import urllib.parse
from typing import Any, Optional

import httpx
import redis.asyncio as aioredis

log = logging.getLogger("data_api.export")


def _bool(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).lower() in ("1", "true", "yes")


ENABLED = _bool("EXPORT_ENABLED")
REDIS_URL = os.getenv("EXPORT_REDIS_URL") or os.getenv("POLICY_REDIS_URL") or os.getenv("DAPI_REDIS_URL", "")
# Kho file (S3 / MinIO). DAPI đọc/ghi bằng S3_ENDPOINT; StarRocks ghi file bằng địa chỉ nó thấy (có thể khác, vd qua
# tunnel ở môi trường dev tách đôi).
S3_ENDPOINT = os.getenv("EXPORT_S3_ENDPOINT", "http://minio:9000").rstrip("/")
S3_ENDPOINT_FOR_STARROCKS = os.getenv("EXPORT_S3_ENDPOINT_FOR_STARROCKS", S3_ENDPOINT).rstrip("/")
S3_REGION = os.getenv("EXPORT_S3_REGION", "us-east-1")
S3_BUCKET = os.getenv("EXPORT_S3_BUCKET", "dapi-results")
S3_ACCESS_KEY = os.getenv("EXPORT_S3_ACCESS_KEY", "")
S3_SECRET_KEY = os.getenv("EXPORT_S3_SECRET_KEY", "")

RESULT_TTL_SEC = int(os.getenv("EXPORT_RESULT_TTL_SEC", "86400"))      # bằng luật xóa file của bucket (1 ngày)
MAX_ACTIVE_PER_USER = int(os.getenv("EXPORT_MAX_ACTIVE_PER_USER", "3"))
MAX_QUEUE = int(os.getenv("EXPORT_MAX_QUEUE", "200"))
WAIT_DEFAULT_SEC = int(os.getenv("EXPORT_WAIT_DEFAULT_SEC", "10"))
WAIT_MAX_SEC = 50
QUERY_TIMEOUT_SEC = int(os.getenv("EXPORT_QUERY_TIMEOUT_SEC", "1800"))  # query_timeout của CTAS và của bước ghi file
MAX_ROWS = int(os.getenv("EXPORT_MAX_ROWS", "0"))                       # 0 = không giới hạn
TMP_DB = os.getenv("EXPORT_TMP_DB", "dapi_tmp")
TMP_REPLICATION = os.getenv("EXPORT_TMP_REPLICATION", "1")              # bảng tạm sống vài giây: 1 bản là đủ
SEP = "@"   # không có trong tên user (USERNAME_RE) -> policy Ranger "{USER}@*" không khớp nhầm bảng người khác
FORMATS = {"parquet": ("application/vnd.apache.parquet", "parquet"), "csv": ("text/csv; charset=utf-8", "csv")}

PENDING, RUNNING, SUCCEEDED, FAILED, CANCELLED = "PENDING", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED"
TERMINAL = (SUCCEEDED, FAILED, CANCELLED)
_ID_RE = re.compile(r"^[0-9a-f]{16}$")

K_JOB = "dapi:export:job:{}"
K_UQ = "dapi:export:q:{}"
K_RING = "dapi:export:ring"
K_RING_SET = "dapi:export:ring:set"
K_WAKE = "dapi:export:wake"
K_USER = "dapi:export:user:{}"
K_ACTIVE = "dapi:export:active:{}"
K_RUNNING = "dapi:export:running"
K_CANCEL = "dapi:export:cancel:{}"


class ExportError(Exception):
    def __init__(self, status: int, code: str, message: str, hint: str | None = None,
                 headers: dict[str, str] | None = None) -> None:
        self.status, self.code, self.message, self.hint, self.headers = status, code, message, hint, headers or {}


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def new_id() -> str:
    return secrets.token_hex(8)


def valid_id(job_id: str) -> bool:
    return bool(_ID_RE.match(job_id or ""))


def tmp_table(job: dict) -> str:
    """Tên bảng tạm (chưa quote). user đã qua USERNAME_RE, api qua ^[a-z][a-z0-9_]*$, id là hex."""
    return f"{job['user'] or 'dapi'}{SEP}{job['api']}{SEP}{job['id']}"


def prefix(job: dict) -> str:
    return f"{job['id']}/"


# --------------------------------------------------------------------------- tham số SQL (JSON có kiểu)

def encode_args(args: list[Any]) -> list[list]:
    out = []
    for v in args:
        if v is None:
            out.append(["null", None])
        elif isinstance(v, bool):
            out.append(["bool", v])
        elif isinstance(v, int):
            out.append(["int", v])
        elif isinstance(v, float):
            out.append(["float", repr(v)])
        elif isinstance(v, decimal.Decimal):
            out.append(["decimal", str(v)])
        elif isinstance(v, dt.datetime):
            out.append(["datetime", v.isoformat()])
        elif isinstance(v, dt.date):
            out.append(["date", v.isoformat()])
        else:
            out.append(["str", str(v)])
    return out


def decode_args(raw: list[list]) -> tuple:
    conv = {"null": lambda v: None, "bool": bool, "int": int, "float": float, "decimal": decimal.Decimal,
            "datetime": dt.datetime.fromisoformat, "date": dt.date.fromisoformat, "str": str}
    return tuple(conv[t](v) for t, v in raw)


# --------------------------------------------------------------------------- Redis

_redis: Optional[aioredis.Redis] = None


def redis() -> aioredis.Redis:
    global _redis
    if _redis is None:
        if not REDIS_URL:
            raise ExportError(503, "EXPORT_UNAVAILABLE", "Export is not configured on this server")
        _redis = aioredis.Redis.from_url(REDIS_URL, decode_responses=True, socket_timeout=10,
                                         socket_connect_timeout=3)
    return _redis


# KEYS: 1 job, 2 hàng đợi của user, 3 user index, 4 active set của user, 5 ring, 6 ring set, 7 wake.
# ARGV: 1 JSON job, 2 id, 3 TTL, 4 tối đa job chưa xong của một người, 5 tối đa job chờ (mọi người), 6 thời điểm tạo
# (epoch), 7 user. Trả 0 = đã nhận, 1 = người này đủ job, 2 = hàng đợi đầy.
_SUBMIT_LUA = """
local active = redis.call('SMEMBERS', KEYS[4])
local n = 0
for _, id in ipairs(active) do
  if redis.call('EXISTS', 'dapi:export:job:' .. id) == 1 then n = n + 1 else redis.call('SREM', KEYS[4], id) end
end
if n >= tonumber(ARGV[4]) then return 1 end
local waiting = 0
for _, u in ipairs(redis.call('SMEMBERS', KEYS[6])) do waiting = waiting + redis.call('LLEN', 'dapi:export:q:' .. u) end
if waiting >= tonumber(ARGV[5]) then return 2 end
local ttl = tonumber(ARGV[3])
redis.call('SET', KEYS[1], ARGV[1], 'EX', ttl)
redis.call('ZADD', KEYS[3], tonumber(ARGV[6]), ARGV[2])
redis.call('EXPIRE', KEYS[3], ttl)
redis.call('SADD', KEYS[4], ARGV[2])
redis.call('EXPIRE', KEYS[4], ttl)
redis.call('RPUSH', KEYS[2], ARGV[2])
redis.call('EXPIRE', KEYS[2], ttl)
if redis.call('SADD', KEYS[6], ARGV[7]) == 1 then redis.call('RPUSH', KEYS[5], ARGV[7]) end
redis.call('LPUSH', KEYS[7], '1')
redis.call('LTRIM', KEYS[7], 0, 63)
return 0
"""

# Lấy job kế tiếp cho một khe rảnh. KEYS: 1 ring, 2 ring set, 3 running. Người được chọn: ít job đang chạy nhất (đếm
# theo dapi:export:running), bằng nhau thì người đứng trước trong ring. Lấy xong: người đó xuống cuối ring nếu còn job
# chờ, hết thì ra khỏi ring. Job lấy ra vào ngay running (cùng lúc, để lần chọn kế tiếp đã đếm nó). Trả id hoặc false.
_NEXT_LUA = """
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
local running = {}
for _, id in ipairs(redis.call('ZRANGE', KEYS[3], 0, -1)) do
  local raw = redis.call('GET', 'dapi:export:job:' .. id)
  if raw then
    local u = cjson.decode(raw)['user']
    if u then running[u] = (running[u] or 0) + 1 end
  end
end
while true do
  local best, bestn = nil, nil
  for _, u in ipairs(redis.call('LRANGE', KEYS[1], 0, -1)) do
    local c = running[u] or 0
    if bestn == nil or c < bestn then best, bestn = u, c end
  end
  if best == nil then return false end
  redis.call('LREM', KEYS[1], 1, best)
  local q = 'dapi:export:q:' .. best
  local id = redis.call('LPOP', q)
  if redis.call('LLEN', q) > 0 then redis.call('RPUSH', KEYS[1], best) else redis.call('SREM', KEYS[2], best) end
  if id then
    redis.call('ZADD', KEYS[3], now, id)
    return id
  end
end
"""

# Hủy: đặt cờ (worker đang chạy job thấy cờ thì KILL QUERY), rút job khỏi hàng đợi nếu còn chờ.
# KEYS: 1 hàng đợi của user, 2 ring, 3 ring set, 4 cờ hủy. ARGV: 1 id, 2 user, 3 người hủy, 4 TTL cờ.
# Trả số job rút ra được (1 = job còn chờ, đã rút; 0 = worker đã lấy job).
_CANCEL_LUA = """
redis.call('SET', KEYS[4], ARGV[3], 'EX', tonumber(ARGV[4]))
local removed = redis.call('LREM', KEYS[1], 0, ARGV[1])
if removed > 0 and redis.call('LLEN', KEYS[1]) == 0 then
  redis.call('LREM', KEYS[2], 0, ARGV[2])
  redis.call('SREM', KEYS[3], ARGV[2])
end
return removed
"""


def new_job(*, user: str, api: str, sql: str, args: list[Any], fmt: str, params: dict, source: str,
            timeout_sec: int = QUERY_TIMEOUT_SEC) -> dict:
    return {"id": new_id(), "user": user, "api": api, "format": fmt, "source": source,
            "params": json.loads(json.dumps(params, default=str)), "sql": sql, "args": encode_args(args),
            "timeout_sec": timeout_sec, "status": PENDING, "error": None, "created_at": now_iso(),
            "created_ts": dt.datetime.now(dt.timezone.utc).timestamp(),   # queue_ms chính xác (created_at tròn giây)
            "started_at": None, "finished_at": None, "rows": None, "bytes": None, "files": [],
            "timing": {}, "expires_at": None}


async def submit(job: dict) -> dict:
    if job["format"] not in FORMATS:
        raise ExportError(400, "INVALID_PARAMS", f"Unsupported format {job['format']!r}", "Use parquet or csv")
    r = redis()
    try:
        code = await r.eval(_SUBMIT_LUA, 7, K_JOB.format(job["id"]), K_UQ.format(job["user"]),
                            K_USER.format(job["user"]), K_ACTIVE.format(job["user"]), K_RING, K_RING_SET, K_WAKE,
                            json.dumps(job), job["id"], RESULT_TTL_SEC, MAX_ACTIVE_PER_USER, MAX_QUEUE, time.time(),
                            job["user"])
    except aioredis.RedisError as e:
        log.error("Không ghi được job xuất file: %s", e)
        raise ExportError(503, "EXPORT_UNAVAILABLE", "Export queue unavailable", "Retry later") from None
    if code == 1:
        raise ExportError(429, "TOO_MANY_EXPORTS", f"You already have {MAX_ACTIVE_PER_USER} exports running",
                          "Wait for one to finish (GET /jobs/<id>)", {"Retry-After": "10"})
    if code == 2:
        raise ExportError(503, "EXPORT_QUEUE_FULL", "Too many exports waiting", "Retry later",
                          {"Retry-After": "30"})
    return job


async def next_job() -> Optional[str]:
    """Id job kế tiếp theo chia lượt (đã đưa vào running), None nếu không có job chờ."""
    return await redis().eval(_NEXT_LUA, 3, K_RING, K_RING_SET, K_RUNNING) or None


def mark_cancelled(job: dict, by: str) -> None:
    job.update(status=CANCELLED, rows=None, bytes=None, files=[],
               error={"code": "CANCELLED", "message": f"Cancelled by {by}" if by else "Cancelled"})


async def finish(job: dict) -> None:
    """Job đã tới trạng thái cuối: ghi lại (hạn RESULT_TTL_SEC tính từ lúc xong), nhả chỗ của người đó."""
    job["finished_at"] = now_iso()
    job["expires_at"] = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=RESULT_TTL_SEC)).isoformat(
        timespec="seconds")
    r = redis()
    await save(job, ttl=RESULT_TTL_SEC)
    pipe = r.pipeline(transaction=False)
    pipe.zrem(K_RUNNING, job["id"])
    pipe.srem(K_ACTIVE.format(job["user"]), job["id"])
    await pipe.execute()


async def cancel(job: dict, by: str) -> tuple[dict, bool]:
    """Hủy job. Trả (job, xong_ngay): job còn chờ -> CANCELLED ngay; đang chạy -> worker KILL QUERY rồi ghi CANCELLED
    (thường trong 1-2 giây; bên gọi hỏi lại status_url). Job đã xong: 409."""
    if job["status"] in TERMINAL:
        raise ExportError(409, "JOB_FINISHED", f"Job is already {job['status']}", "Nothing to cancel")
    try:
        removed = await redis().eval(_CANCEL_LUA, 4, K_UQ.format(job["user"]), K_RING, K_RING_SET,
                                     K_CANCEL.format(job["id"]), job["id"], job["user"], by, RESULT_TTL_SEC)
        if not removed:
            return job, False
        job = await get(job["id"]) or job
        mark_cancelled(job, by)
        await finish(job)
    except aioredis.RedisError as e:
        log.error("Không hủy được job %s: %s", job["id"], e)
        raise ExportError(503, "EXPORT_UNAVAILABLE", "Export queue unavailable", "Retry later") from None
    return job, True


async def get(job_id: str) -> Optional[dict]:
    if not valid_id(job_id):
        return None
    raw = await redis().get(K_JOB.format(job_id))
    return json.loads(raw) if raw else None


async def save(job: dict, ttl: Optional[int] = None) -> None:
    r = redis()
    if ttl:
        await r.set(K_JOB.format(job["id"]), json.dumps(job), ex=ttl)
    else:
        await r.set(K_JOB.format(job["id"]), json.dumps(job), keepttl=True)


async def list_user(user: str, limit: int = 50) -> list[dict]:
    r = redis()
    ids = await r.zrevrange(K_USER.format(user), 0, limit - 1)
    if not ids:
        return []
    raws = await r.mget([K_JOB.format(i) for i in ids])
    gone = [i for i, raw in zip(ids, raws) if raw is None]
    if gone:
        await r.zrem(K_USER.format(user), *gone)
    return [json.loads(raw) for raw in raws if raw]


async def list_all(limit: int = 200) -> list[dict]:
    """Cho trang quản trị: mọi job còn hạn (quét khóa, đủ cho PoC)."""
    r = redis()
    keys = [k async for k in r.scan_iter(match="dapi:export:job:*", count=500)]
    raws = await r.mget(keys) if keys else []
    jobs = [json.loads(x) for x in raws if x]
    jobs.sort(key=lambda j: j["created_at"], reverse=True)
    return jobs[:limit]


async def wait_done(job_id: str, seconds: float) -> Optional[dict]:
    """Chờ job xong tối đa `seconds` (hỏi Redis mỗi 0,1-0,5 s: job nhỏ chỉ mất ~0,5 s, hỏi thưa thì người gọi chờ
    thừa; mỗi lần hỏi là một GET Redis). Trả job mới nhất."""
    deadline = time.monotonic() + max(0.0, seconds)
    delay = 0.1
    job = await get(job_id)
    while job and job["status"] not in TERMINAL and time.monotonic() < deadline:
        await asyncio.sleep(min(delay, max(0.0, deadline - time.monotonic())))
        delay = min(0.5, delay * 1.5)
        job = await get(job_id)
    return job


def view(job: dict, base_url: str = "") -> dict:
    """Phần người gọi được thấy (không có SQL)."""
    out = {k: job.get(k) for k in ("id", "api", "status", "format", "params", "created_at", "started_at",
                                    "finished_at", "rows", "bytes", "expires_at", "error")}
    out["job_id"] = out.pop("id")
    out["status_url"] = f"{base_url}/jobs/{job['id']}"
    out["files"] = [{"index": i, "bytes": f["size"], "url": f"{base_url}/jobs/{job['id']}/files/{i}"}
                    for i, f in enumerate(job.get("files") or [])]
    return out


def http_status(job: dict) -> int:
    return 200 if job["status"] in TERMINAL else 202


# --------------------------------------------------------------------------- S3 (SigV4, không cần SDK)

_EMPTY_SHA = hashlib.sha256(b"").hexdigest()


def _sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def _q(params: dict) -> str:
    return "&".join(f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(str(v), safe='-_.~')}"
                    for k, v in sorted(params.items()))


def signed(method: str, path: str, params: Optional[dict] = None) -> tuple[str, dict[str, str]]:
    """(URL, header) đã ký cho một request tới S3_ENDPOINT, path dạng /<bucket>/<key> (chưa encode)."""
    if not S3_ACCESS_KEY:
        raise ExportError(503, "EXPORT_UNAVAILABLE", "Object storage is not configured")
    u = urllib.parse.urlsplit(S3_ENDPOINT)
    host = u.netloc
    path = (u.path.rstrip("/") + urllib.parse.quote(path, safe="/-_.~"))
    now = dt.datetime.now(dt.timezone.utc)
    amz, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    query = _q(params or {})
    canon = "\n".join([method, path, query, f"host:{host}\nx-amz-content-sha256:{_EMPTY_SHA}\nx-amz-date:{amz}\n",
                       "host;x-amz-content-sha256;x-amz-date", _EMPTY_SHA])
    scope = f"{day}/{S3_REGION}/s3/aws4_request"
    sts = "\n".join(["AWS4-HMAC-SHA256", amz, scope, hashlib.sha256(canon.encode()).hexdigest()])
    k = _sign(_sign(_sign(_sign(("AWS4" + S3_SECRET_KEY).encode(), day), S3_REGION), "s3"), "aws4_request")
    sig = hmac.new(k, sts.encode(), hashlib.sha256).hexdigest()
    headers = {"x-amz-date": amz, "x-amz-content-sha256": _EMPTY_SHA,
               "Authorization": f"AWS4-HMAC-SHA256 Credential={S3_ACCESS_KEY}/{scope}, "
                                f"SignedHeaders=host;x-amz-content-sha256;x-amz-date, Signature={sig}"}
    return f"{u.scheme}://{host}{path}" + (f"?{query}" if query else ""), headers


_http: Optional[httpx.AsyncClient] = None


def http() -> httpx.AsyncClient:
    global _http
    if _http is None:
        _http = httpx.AsyncClient(timeout=httpx.Timeout(30, read=300))
    return _http


async def list_objects(pfx: str) -> list[dict]:
    """[{key, size}] dưới tiền tố (một lần gọi: tối đa 1000 file, đủ cho một job)."""
    url, headers = signed("GET", f"/{S3_BUCKET}", {"list-type": "2", "prefix": pfx})
    r = await http().get(url, headers=headers)
    if r.status_code != 200:
        raise RuntimeError(f"S3 list {pfx}: {r.status_code} {r.text[:200]}")
    xml = r.text
    keys = re.findall(r"<Key>([^<]+)</Key>", xml)
    sizes = re.findall(r"<Size>(\d+)</Size>", xml)
    return [{"key": k, "size": int(s)} for k, s in zip(keys, sizes)]


async def delete_objects(pfx: str) -> int:
    n = 0
    for o in await list_objects(pfx):
        url, headers = signed("DELETE", f"/{S3_BUCKET}/{o['key']}")
        await http().delete(url, headers=headers)
        n += 1
    return n


async def open_object(key: str) -> httpx.Response:
    """Response đang stream (bên gọi phải aclose)."""
    url, headers = signed("GET", f"/{S3_BUCKET}/{key}")
    resp = await http().send(http().build_request("GET", url, headers=headers), stream=True)
    if resp.status_code != 200:
        await resp.aclose()
        raise ExportError(410, "FILE_GONE", "The file is no longer available", "Run the export again")
    return resp


def files_props(job: dict) -> str:
    """Thuộc tính FILES(...) cho INSERT INTO FILES. Khóa S3 nằm trong câu SQL; audit log của StarRocks che thành ***
    (đã kiểm, bench/RESULTS.md mục 9)."""
    props = {"path": f"s3://{S3_BUCKET}/{prefix(job)}", "format": job["format"],
             "aws.s3.endpoint": S3_ENDPOINT_FOR_STARROCKS, "aws.s3.enable_path_style_access": "true",
             "aws.s3.enable_ssl": str(S3_ENDPOINT_FOR_STARROCKS.startswith("https")).lower(),
             "aws.s3.region": S3_REGION, "aws.s3.access_key": S3_ACCESS_KEY, "aws.s3.secret_key": S3_SECRET_KEY}
    if job["format"] == "parquet":
        props["compression"] = "zstd"
    else:
        # Cột đã được bọc sẵn theo RFC 4180 (export_worker._select_list): chỉ cần dấu phẩy
        props.update({"compression": "uncompressed", "csv.include_header": "true", "csv.column_separator": ","})
    return ", ".join(f'"{k}" = "{v}"' for k, v in props.items())
