"""Xuất kết quả bất đồng bộ (disposition=export), dùng chung cho Data API, worker xuất file và portal.

Luồng (bench/RESULTS.md mục 9):
  1. Data API (hoặc portal, khi người dùng bấm Export trong SSA) kiểm quyền gọi API như thường, dựng SQL của API với
     tham số, ghi job vào Postgres (PENDING) rồi đẩy id vào hàng đợi Redis.
  2. Worker (app/export_worker.py, deployment riêng) lấy job:
       kết nối dapi_runner + EXECUTE AS <người gọi>:  CREATE TABLE dapi_tmp.`<user>@<api>@<job>` AS <SQL>
           -> Ranger kiểm SELECT, lọc dòng, che cột theo người gọi
       kết nối KHÁC của dapi_exporter:  INSERT INTO FILES(s3://<bucket>/<job>/) SELECT * FROM bảng đó; DROP bảng
     rồi ghi danh sách file vào job (SUCCEEDED / FAILED).
  3. Người gọi hỏi GET /jobs/<id>, tải GET /jobs/<id>/files/<n> qua Data API (không mở object storage ra ngoài).
     File tự xóa sau 1 ngày (luật lifecycle của bucket); job hết hạn cùng lúc.
  4. Hủy (POST /jobs/<id>/cancel, hoặc trong SSA): job đang chờ bị rút khỏi hàng đợi ngay; job đang chạy thì worker
     KILL QUERY câu đang chạy (mỗi tài khoản tự kill được câu của chính nó), xóa bảng tạm và file ghi dở -> CANCELLED.

Chia lượt (24/12): mỗi người một hàng đợi. Khe rảnh của worker lấy job của người ĐANG CÓ ÍT JOB CHẠY NHẤT, bằng nhau thì
xoay vòng (người vừa được phục vụ xuống cuối). Một người tạo nhiều job nặng không chặn job của người khác phía sau:
người mới đến (0 job đang chạy) được khe trống kế tiếp. Không chiếm lại khe đang chạy (job đã chạy thì chạy tới xong).

Postgres (bảng export_job) là nguồn chuẩn của job: trạng thái, tham số, danh sách file, nhịp sống của worker, yêu cầu
hủy. Mọi lần đổi trạng thái là một UPDATE có điều kiện trên trạng thái cũ, nên một id nằm hai lần trong hàng đợi (xếp
lại sau sự cố) vẫn chỉ chạy một lần. Data API và worker vào bằng role dapi_jobs, chỉ có quyền trên bảng này.

Redis (dapi-redis) chỉ giữ hàng đợi, mất sạch cũng không mất job: worker xếp lại job PENDING không còn trong hàng đợi
(requeue_lost). Lúc nhận job mà Redis lỗi thì job vẫn được nhận, chờ xếp lại.
  dapi:export:q:<user>          list id đang chờ của một người (trong một người: ai trước chạy trước)
  dapi:export:ring              list người đang có job chờ, theo thứ tự xoay vòng; dapi:export:ring:set: cùng tập đó
  dapi:export:wake              token đánh thức khe rảnh của worker (mỗi job mới một token, giữ tối đa 64)
  dapi:export:run               hash id -> user của job đang chạy: đếm số job đang chạy của từng người khi chia lượt
"""

import asyncio
import datetime as dt
import decimal
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import time
import urllib.parse
from typing import Any, Optional

import httpx
import psycopg
import redis.asyncio as aioredis
from psycopg_pool import AsyncConnectionPool

log = logging.getLogger("data_api.export")


def _bool(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).lower() in ("1", "true", "yes")


ENABLED = _bool("EXPORT_ENABLED")
REDIS_URL = os.getenv("EXPORT_REDIS_URL") or os.getenv("POLICY_REDIS_URL") or os.getenv("DAPI_REDIS_URL", "")
DB_URL = os.getenv("EXPORT_DB_URL") or os.getenv("DAPI_DB_URL", "")
DB_POOL_SIZE = int(os.getenv("EXPORT_DB_POOL_SIZE", "4"))              # mỗi process; mở khi cần, rảnh thì đóng
REQUEUE_AFTER_SEC = 15   # job PENDING già hơn chừng này mà không có trong hàng đợi: xếp lại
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
LIST_PAGE = 1000   # số file mỗi lần liệt kê (mức tối đa của S3)
SEP = "@"   # không có trong tên user (USERNAME_RE) -> policy Ranger "{USER}@*" không khớp nhầm bảng người khác
FORMATS = {"parquet": ("application/vnd.apache.parquet", "parquet"), "csv": ("text/csv; charset=utf-8", "csv")}

PENDING, RUNNING, SUCCEEDED, FAILED, CANCELLED = "PENDING", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED"
TERMINAL = (SUCCEEDED, FAILED, CANCELLED)
_ID_RE = re.compile(r"^[0-9a-f]{16}$")

K_UQ = "dapi:export:q:{}"
K_RING = "dapi:export:ring"
K_RING_SET = "dapi:export:ring:set"
K_WAKE = "dapi:export:wake"
K_RUN = "dapi:export:run"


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


# --------------------------------------------------------------------------- Postgres: bảng job

# doc: JSON của job (text, không phải jsonb: tham số có thể chứa ký tự NUL hay NaN mà jsonb từ chối). Các cột còn lại là
# phần cần lọc / đổi có điều kiện. expires_at: quá hạn thì coi như không có, worker xóa dòng (purge_expired).
JOB_SCHEMA = """
CREATE TABLE IF NOT EXISTS export_job (
  id text PRIMARY KEY, username text NOT NULL, api_name text NOT NULL,
  status text NOT NULL CHECK (status IN ('PENDING', 'RUNNING', 'SUCCEEDED', 'FAILED', 'CANCELLED')),
  created_at timestamptz NOT NULL DEFAULT now(), expires_at timestamptz NOT NULL,
  worker text, heartbeat_at timestamptz, cancel_by text, doc text NOT NULL);
CREATE INDEX IF NOT EXISTS export_job_user ON export_job (username, created_at DESC);
CREATE INDEX IF NOT EXISTS export_job_live ON export_job (created_at) WHERE status IN ('PENDING', 'RUNNING');
CREATE INDEX IF NOT EXISTS export_job_expires ON export_job (expires_at);
"""

_pool: Optional[AsyncConnectionPool] = None
_pool_lock = asyncio.Lock()


async def _pg() -> AsyncConnectionPool:
    """Pool mở ở lần dùng đầu: Data API khởi động và phục vụ API đồng bộ không cần Postgres."""
    global _pool
    if _pool is None:
        if not DB_URL:
            raise ExportError(503, "EXPORT_UNAVAILABLE", "Export is not configured on this server")
        async with _pool_lock:
            if _pool is None:
                p = AsyncConnectionPool(DB_URL, min_size=0, max_size=DB_POOL_SIZE, open=False, timeout=5,
                                        max_idle=300, reconnect_timeout=5, name="export-jobs",
                                        check=AsyncConnectionPool.check_connection,
                                        kwargs={"autocommit": True, "connect_timeout": 3})
                await p.open()
                _pool = p
    return _pool


async def close() -> None:
    global _pool
    if _pool is not None:
        p, _pool = _pool, None
        await p.close()


def _db_down(e: psycopg.Error) -> ExportError:
    log.error("Postgres (export_job) lỗi: %s", e)
    return ExportError(503, "EXPORT_UNAVAILABLE", "Export job store unavailable", "Retry later")


async def _db(sql: str, *args: Any) -> list[tuple]:
    try:
        async with (await _pg()).connection() as c:
            cur = await c.execute(sql, args)
            return await cur.fetchall() if cur.description else []
    except psycopg.Error as e:
        raise _db_down(e) from None


# --------------------------------------------------------------------------- Redis: hàng đợi

_redis: Optional[aioredis.Redis] = None


def redis() -> aioredis.Redis:
    global _redis
    if _redis is None:
        if not REDIS_URL:
            raise ExportError(503, "EXPORT_UNAVAILABLE", "Export is not configured on this server")
        _redis = aioredis.Redis.from_url(REDIS_URL, decode_responses=True, socket_timeout=10,
                                         socket_connect_timeout=3)
    return _redis


# Xếp job vào hàng đợi; đã có trong hàng đợi thì thôi. KEYS: 1 hàng đợi của user, 2 ring, 3 ring set, 4 wake.
# ARGV: 1 id, 2 user. Trả 1 = vừa xếp, 0 = đã có sẵn.
_ENQUEUE_LUA = """
if redis.call('LPOS', KEYS[1], ARGV[1]) then return 0 end
redis.call('RPUSH', KEYS[1], ARGV[1])
if redis.call('SADD', KEYS[3], ARGV[2]) == 1 then redis.call('RPUSH', KEYS[2], ARGV[2]) end
redis.call('LPUSH', KEYS[4], '1')
redis.call('LTRIM', KEYS[4], 0, 63)
return 1
"""

# Lấy job kế tiếp cho một khe rảnh. KEYS: 1 ring, 2 ring set, 3 run. Người được chọn: ít job đang chạy nhất (đếm theo
# dapi:export:run), bằng nhau thì người đứng trước trong ring. Lấy xong: người đó xuống cuối ring nếu còn job chờ, hết
# thì ra khỏi ring. Job lấy ra vào ngay run (cùng lúc, để lần chọn kế tiếp đã đếm nó). Trả id hoặc false.
_NEXT_LUA = """
local running = {}
for _, u in ipairs(redis.call('HVALS', KEYS[3])) do running[u] = (running[u] or 0) + 1 end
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
    redis.call('HSET', KEYS[3], id, best)
    return id
  end
end
"""

# Rút job đã hủy khỏi hàng đợi. KEYS: 1 hàng đợi của user, 2 ring, 3 ring set. ARGV: 1 id, 2 user.
_REMOVE_LUA = """
local removed = redis.call('LREM', KEYS[1], 0, ARGV[1])
if removed > 0 and redis.call('LLEN', KEYS[1]) == 0 then
  redis.call('LREM', KEYS[2], 0, ARGV[2])
  redis.call('SREM', KEYS[3], ARGV[2])
end
return removed
"""


# --------------------------------------------------------------------------- job

def new_job(*, user: str, api: str, sql: str, args: list[Any], fmt: str, params: dict, source: str,
            timeout_sec: int = QUERY_TIMEOUT_SEC) -> dict:
    return {"id": new_id(), "user": user, "api": api, "format": fmt, "source": source,
            "params": json.loads(json.dumps(params, default=str)), "sql": sql, "args": encode_args(args),
            "timeout_sec": timeout_sec, "status": PENDING, "error": None, "created_at": now_iso(),
            "created_ts": dt.datetime.now(dt.timezone.utc).timestamp(),   # queue_ms chính xác (created_at tròn giây)
            "started_at": None, "finished_at": None, "rows": None, "bytes": None, "files": [],
            "timing": {}, "expires_at": None}


async def enqueue(job_id: str, user: str) -> bool:
    return bool(await redis().eval(_ENQUEUE_LUA, 4, K_UQ.format(user), K_RING, K_RING_SET, K_WAKE, job_id, user))


async def submit(job: dict) -> dict:
    """Ghi job vào Postgres rồi xếp hàng. Đã ghi được là đã nhận: Redis lỗi thì worker xếp lại sau (requeue_lost)."""
    if job["format"] not in FORMATS:
        raise ExportError(400, "INVALID_PARAMS", f"Unsupported format {job['format']!r}", "Use parquet or csv")
    try:
        async with (await _pg()).connection() as c, c.transaction():
            # Một người gửi nhiều job cùng lúc: đếm rồi mới ghi, lần lượt từng job
            await c.execute("SELECT pg_advisory_xact_lock(hashtext('dapi:export'), hashtext(%s))", (job["user"],))
            cur = await c.execute("SELECT count(*) FILTER (WHERE username = %s), count(*) FILTER (WHERE status = "
                                  "'PENDING') FROM export_job WHERE status IN ('PENDING', 'RUNNING') "
                                  "AND expires_at > now()", (job["user"],))
            active, waiting = await cur.fetchone()
            if active >= MAX_ACTIVE_PER_USER:
                raise ExportError(429, "TOO_MANY_EXPORTS", f"You already have {MAX_ACTIVE_PER_USER} exports running",
                                  "Wait for one to finish (GET /jobs/<id>)", {"Retry-After": "10"})
            if waiting >= MAX_QUEUE:
                raise ExportError(503, "EXPORT_QUEUE_FULL", "Too many exports waiting", "Retry later",
                                  {"Retry-After": "30"})
            await c.execute("INSERT INTO export_job (id, username, api_name, status, expires_at, doc) "
                            "VALUES (%s, %s, %s, %s, now() + make_interval(secs => %s), %s)",
                            (job["id"], job["user"], job["api"], PENDING, RESULT_TTL_SEC, json.dumps(job)))
    except psycopg.Error as e:
        raise _db_down(e) from None
    try:
        await enqueue(job["id"], job["user"])
    except aioredis.RedisError as e:
        log.warning("Job %s đã ghi nhưng chưa xếp hàng được (%s): worker xếp lại sau", job["id"], e)
    return job


async def next_job() -> Optional[str]:
    """Id job kế tiếp theo chia lượt (đã đưa vào run), None nếu không có job chờ."""
    return await redis().eval(_NEXT_LUA, 3, K_RING, K_RING_SET, K_RUN) or None


async def release(job_id: str) -> None:
    """Bỏ job khỏi run (chỉ dùng để chia lượt): Redis lỗi thì requeue_lost dọn sau."""
    try:
        await redis().hdel(K_RUN, job_id)
    except aioredis.RedisError as e:
        log.warning("Chưa bỏ được job %s khỏi %s: %s", job_id, K_RUN, e)


async def claim(job_id: str, worker: str) -> Optional[dict]:
    """Worker nhận job lấy từ hàng đợi: PENDING -> RUNNING. None: job đã hủy, hết hạn, hoặc worker khác đã nhận."""
    job = await get(job_id)
    if not job or job["status"] != PENDING:
        return None
    job.update(status=RUNNING, started_at=now_iso(), worker=worker)
    job["timing"]["queue_ms"] = round((time.time() - job["created_ts"]) * 1000)
    rows = await _db("UPDATE export_job SET status = 'RUNNING', worker = %s, heartbeat_at = now(), doc = %s, "
                     "expires_at = now() + make_interval(secs => %s) WHERE id = %s AND status = 'PENDING' "
                     "RETURNING id", worker, json.dumps(job), RESULT_TTL_SEC, job_id)
    return job if rows else None


async def heartbeat(job: dict) -> None:
    await _db("UPDATE export_job SET heartbeat_at = now() WHERE id = %s AND status = 'RUNNING' AND worker = %s",
              job["id"], job["worker"])
    await redis().hset(K_RUN, job["id"], job["user"])   # Redis vừa mất dữ liệu: chia lượt đếm lại đúng


async def cancel_flags(ids: list[str]) -> dict[str, str]:
    """Job đang chạy đã có người yêu cầu hủy: id -> người hủy."""
    return dict(await _db("SELECT id, cancel_by FROM export_job WHERE id = ANY(%s) AND cancel_by IS NOT NULL", ids))


async def stale_jobs(stale_sec: int) -> list[dict]:
    """Job RUNNING mà worker không còn báo sống."""
    return [json.loads(d) for d, in await _db(
        "SELECT doc FROM export_job WHERE status = 'RUNNING' AND heartbeat_at < now() - make_interval(secs => %s)",
        stale_sec)]


async def requeue_lost() -> int:
    """Xếp lại job PENDING không có trong hàng đợi (Redis mất dữ liệu, Redis lỗi lúc nhận job, worker chết ngay sau khi
    lấy id), bỏ job không còn chạy khỏi run. Vô hại khi nhiều worker cùng làm. Trả số job vừa xếp lại."""
    rows = await _db("SELECT id, username FROM export_job WHERE status = 'PENDING' AND expires_at > now() "
                     "AND created_at < now() - make_interval(secs => %s) ORDER BY created_at", REQUEUE_AFTER_SEC)
    n = 0
    for job_id, user in rows:
        n += await enqueue(job_id, user)
    ids = await redis().hkeys(K_RUN)
    if ids:
        live = {i for i, in await _db("SELECT id FROM export_job WHERE id = ANY(%s) "
                                      "AND status IN ('PENDING', 'RUNNING')", ids)}
        gone = [i for i in ids if i not in live]
        if gone:
            await redis().hdel(K_RUN, *gone)
    return n


async def purge_expired() -> int:
    return len(await _db("DELETE FROM export_job WHERE expires_at < now() RETURNING id"))


async def queue_state() -> dict:
    """Trạng thái hàng đợi của cả cụm: số job chờ, job chờ lâu nhất (giây), số job đang chạy."""
    (waiting, running, oldest), = await _db(
        "SELECT count(*) FILTER (WHERE status = 'PENDING'), count(*) FILTER (WHERE status = 'RUNNING'), "
        "extract(epoch FROM now() - min(created_at) FILTER (WHERE status = 'PENDING'))::float8 "
        "FROM export_job WHERE status IN ('PENDING', 'RUNNING') AND expires_at > now()")
    return {"waiting": waiting, "running": running, "oldest_sec": max(0.0, oldest or 0.0)}


def mark_cancelled(job: dict, by: str) -> None:
    job.update(status=CANCELLED, rows=None, bytes=None, files=[],
               error={"code": "CANCELLED", "message": f"Cancelled by {by}" if by else "Cancelled"})


async def finish(job: dict, was: str = RUNNING, stale_sec: Optional[int] = None) -> bool:
    """Job đã tới trạng thái cuối: ghi lại (hạn RESULT_TTL_SEC tính từ lúc xong). False: job không còn ở trạng thái
    `was` (đã có bên khác kết thúc), không ghi gì. stale_sec: chỉ ghi nếu worker vẫn chưa báo sống lại."""
    job["finished_at"] = now_iso()
    job["expires_at"] = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=RESULT_TTL_SEC)).isoformat(
        timespec="seconds")
    sql = ("UPDATE export_job SET status = %s, doc = %s, expires_at = now() + make_interval(secs => %s) "
           "WHERE id = %s AND status = %s AND worker IS NOT DISTINCT FROM %s")
    args: list[Any] = [job["status"], json.dumps(job), RESULT_TTL_SEC, job["id"], was, job.get("worker")]
    if stale_sec is not None:
        sql += " AND heartbeat_at < now() - make_interval(secs => %s)"
        args.append(stale_sec)
    done = bool(await _db(sql + " RETURNING id", *args))
    if done:
        await release(job["id"])
    return done


async def cancel(job: dict, by: str) -> tuple[dict, bool]:
    """Hủy job. Trả (job, xong_ngay): job còn chờ -> CANCELLED ngay; đang chạy -> worker KILL QUERY rồi ghi CANCELLED
    (thường trong 1-2 giây; bên gọi hỏi lại status_url). Job đã xong: 409."""
    if job["status"] == PENDING:
        waiting = {**job}
        mark_cancelled(waiting, by)
        if await finish(waiting, was=PENDING):
            try:   # còn sót trong hàng đợi cũng không chạy: claim chỉ nhận job PENDING
                await redis().eval(_REMOVE_LUA, 3, K_UQ.format(job["user"]), K_RING, K_RING_SET, job["id"],
                                   job["user"])
            except aioredis.RedisError as e:
                log.warning("Chưa rút được job %s khỏi hàng đợi: %s", job["id"], e)
            return waiting, True
    if await _db("UPDATE export_job SET cancel_by = %s WHERE id = %s AND status = 'RUNNING' RETURNING id",
                 by, job["id"]):
        return await get(job["id"]) or job, False
    job = await get(job["id"]) or job
    raise ExportError(409, "JOB_FINISHED", f"Job is already {job['status']}", "Nothing to cancel")


async def get(job_id: str) -> Optional[dict]:
    if not valid_id(job_id):
        return None
    rows = await _db("SELECT doc FROM export_job WHERE id = %s AND expires_at > now()", job_id)
    return json.loads(rows[0][0]) if rows else None


async def list_user(user: str, limit: int = 50) -> list[dict]:
    return [json.loads(d) for d, in await _db("SELECT doc FROM export_job WHERE username = %s AND expires_at > now() "
                                              "ORDER BY created_at DESC LIMIT %s", user, limit)]


async def list_all(limit: int = 200) -> list[dict]:
    """Cho trang quản trị: mọi job còn hạn."""
    return [json.loads(d) for d, in await _db("SELECT doc FROM export_job WHERE expires_at > now() "
                                              "ORDER BY created_at DESC LIMIT %s", limit)]


async def wait_done(job_id: str, seconds: float) -> Optional[dict]:
    """Chờ job xong tối đa `seconds` (hỏi Postgres mỗi 0,1-0,5 s: job nhỏ chỉ mất ~0,5 s, hỏi thưa thì người gọi chờ
    thừa; mỗi lần hỏi là một lần đọc theo khóa chính). Trả job mới nhất. Postgres lỗi giữa chừng: thôi chờ, trả bản đọc
    được gần nhất (hoặc None): job đã nhận rồi, người gọi vẫn phải biết job_id để hỏi lại."""
    deadline = time.monotonic() + max(0.0, seconds)
    delay = 0.1
    job = None
    try:
        job = await get(job_id)
        while job and job["status"] not in TERMINAL and time.monotonic() < deadline:
            await asyncio.sleep(min(delay, max(0.0, deadline - time.monotonic())))
            delay = min(0.5, delay * 1.5)
            job = await get(job_id) or job
    except ExportError:
        pass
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
    """[{key, size}] của mọi file dưới tiền tố. S3 trả tối đa 1000 file mỗi lần: đọc tiếp tới hết. Danh sách bị cắt mà
    không đọc tiếp được thì báo lỗi, không trả thiếu (job sẽ FAILED thay vì SUCCEEDED với kết quả thiếu file)."""
    out: list[dict] = []
    token: Optional[str] = None
    while True:
        params = {"list-type": "2", "prefix": pfx, "max-keys": LIST_PAGE}
        if token:
            params["continuation-token"] = token
        url, headers = signed("GET", f"/{S3_BUCKET}", params)
        r = await http().get(url, headers=headers)
        if r.status_code != 200:
            raise RuntimeError(f"S3 list {pfx}: {r.status_code} {r.text[:200]}")
        xml = r.text
        keys = re.findall(r"<Key>([^<]+)</Key>", xml)
        sizes = re.findall(r"<Size>(\d+)</Size>", xml)
        out += [{"key": html.unescape(k), "size": int(s)} for k, s in zip(keys, sizes, strict=True)]
        if "<IsTruncated>true</IsTruncated>" not in xml:
            return out
        m = re.search(r"<NextContinuationToken>([^<]+)</NextContinuationToken>", xml)
        after = html.unescape(m[1]) if m else None
        if not after or after == token:
            raise RuntimeError(f"S3 list {pfx}: truncated after {len(out)} files without a new continuation token")
        token = after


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
