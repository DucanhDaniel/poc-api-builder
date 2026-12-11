"""Lakehouse Data API — FastAPI + YAML.

Mỗi file YAML trong API_DIR là một endpoint GET cố định (thêm/sửa/xóa file là có hiệu lực sau vài giây, không restart):
  - sinh Pydantic model cho query param và response -> OpenAPI chặt kiểu
  - SQL template dùng tham số đặt tên (:from_date) -> chuyển sang prepared statement
  - framework tự thêm LIMIT (limit + 1) để trả has_more, keyset qua cursor
  - chặn khoảng ngày, timeout (API > StarRocks query_timeout), cache Redis
"""

import asyncio
import base64
import csv
import datetime as dt
import decimal
import hashlib
import io
import json
import logging
import os
import re
import threading
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, Optional

import mysql.connector
import redis.asyncio as aioredis
import yaml
from fastapi import APIRouter, FastAPI, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse, Response
from mysql.connector import pooling
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, create_model, model_validator
from starlette.concurrency import run_in_threadpool

from app import guard

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("data_api")

# --------------------------------------------------------------------------- cấu hình

STARROCKS = dict(
    host=os.getenv("STARROCKS_HOST", "starrocks"),
    port=int(os.getenv("STARROCKS_PORT", "9030")),
    user=os.getenv("STARROCKS_USER", "api_reader"),
    password=os.getenv("STARROCKS_PASSWORD", ""),
    database=os.getenv("STARROCKS_DATABASE") or None,
)
POOL_SIZE = int(os.getenv("STARROCKS_POOL_SIZE", "8"))
USE_PREPARED = os.getenv("STARROCKS_PREPARED", "true").lower() in ("1", "true", "yes")
TIMEOUT_MARGIN_SEC = int(os.getenv("STARROCKS_TIMEOUT_MARGIN_SEC", "5"))
API_DIR = Path(os.getenv("API_DIR", "/app/apis"))
CACHE_ENABLED = os.getenv("CACHE_ENABLED", "true").lower() in ("1", "true", "yes")
REDIS_URL = os.getenv("REDIS_URL", "") if CACHE_ENABLED else ""

TYPES: dict[str, type] = {
    "str": str,
    "int": int,
    "float": float,
    "decimal": decimal.Decimal,
    "bool": bool,
    "date": dt.date,
    "datetime": dt.datetime,
}
RESERVED_PARAMS = {"limit", "cursor"}
KEYSET_PARAM = "_after"
SNAPSHOT_PLACEHOLDER = "{snapshot_clause}"

# --------------------------------------------------------------------------- SQL template

# Chuỗi trong nháy được giữ nguyên, không tìm :param bên trong.
_SQL_LITERAL = re.compile(r"('(?:[^'\\]|\\.|'')*'|\"(?:[^\"\\]|\\.)*\"|`[^`]*`)")
_NAMED_PARAM = re.compile(r"(?<![:\w]):([A-Za-z_]\w*)")
# Bỏ qua comment đầu câu; chỉ nhận truy vấn đọc. Lớp chặn thật vẫn là quyền của user api_reader (chỉ SELECT).
_SELECT_RE = re.compile(r"^\s*(?:--[^\n]*\n\s*|/\*.*?\*/\s*)*(?:select|with)\b", re.I | re.S)


def compile_sql(sql: str, prepared: bool) -> tuple[str, list[str]]:
    """':name' -> '?' (prepared) hoặc '%s' (bind phía client). Trả về SQL và thứ tự tên tham số."""
    placeholder = "?" if prepared else "%s"
    order: list[str] = []
    out: list[str] = []
    for i, part in enumerate(_SQL_LITERAL.split(sql)):
        if not prepared:
            part = part.replace("%", "%%")
        if i % 2 == 1:  # literal
            out.append(part)
            continue

        def _sub(m: re.Match) -> str:
            order.append(m.group(1))
            return placeholder

        out.append(_NAMED_PARAM.sub(_sub, part))
    return "".join(out), order


# --------------------------------------------------------------------------- spec YAML


class ParamSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: str
    required: bool = False
    default: Any = None
    description: Optional[str] = None
    ge: Optional[float] = None
    le: Optional[float] = None
    max_length: Optional[int] = None


class PaginationSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str  # cột duy nhất, tăng dần, có trong response
    initial: Any = 0  # giá trị :_after cho trang đầu


class ApiSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    path: str = Field(pattern=r"^/v\d+/[a-z0-9/_-]+$")
    group: str
    owner: str
    tags: list[str] = []
    summary: str
    description: Optional[str] = None
    timeout_sec: int = Field(60, ge=2, le=300)
    default_limit: int = Field(100, ge=1)
    max_limit: int = Field(1000, ge=1)
    date_range: Optional[tuple[str, str]] = None
    max_date_range_days: Optional[int] = Field(None, ge=1)
    cache_ttl_sec: int = Field(0, ge=0)
    pagination: Optional[PaginationSpec] = None
    # Vòng đời (học từ Fusio): deprecated -> mọi phản hồi có Deprecation + Sunset (RFC 8594) để bên gọi kịp chuyển
    stability: Literal["experimental", "stable", "deprecated"] = "stable"
    sunset: Optional[dt.date] = None
    params: dict[str, ParamSpec] = {}
    response: dict[str, str]
    sql: str

    @model_validator(mode="after")
    def _check(self) -> "ApiSpec":
        for n, p in self.params.items():
            if n in RESERVED_PARAMS or n.startswith("_"):
                raise ValueError(f"param '{n}' trùng tên dành riêng của framework")
            if p.type not in TYPES:
                raise ValueError(f"param '{n}': type '{p.type}' không hỗ trợ ({', '.join(TYPES)})")
        for c, t in self.response.items():
            if t not in TYPES:
                raise ValueError(f"response '{c}': type '{t}' không hỗ trợ")
        if self.sunset and self.stability != "deprecated":
            raise ValueError("sunset chỉ dùng khi stability = deprecated")
        if self.default_limit > self.max_limit:
            raise ValueError("default_limit > max_limit")
        if self.date_range:
            for n in self.date_range:
                if n not in self.params or self.params[n].type not in ("date", "datetime"):
                    raise ValueError(f"date_range: '{n}' phải là param kiểu date/datetime")
        if self.pagination and self.pagination.key not in self.response:
            raise ValueError(f"pagination.key '{self.pagination.key}' phải có trong response")

        if not _SELECT_RE.match(self.sql):
            raise ValueError("sql phải là một câu SELECT (hoặc WITH ... SELECT)")
        if ";" in self.sql:
            raise ValueError("sql không được chứa ';'")
        if re.search(r"\blimit\s+(\d+|:\w+|\?)\s*$", self.sql.strip(), re.I):
            raise ValueError("không tự viết LIMIT ở cuối sql — framework tự thêm theo limit/max_limit")
        used = set(compile_sql(self.sql, prepared=True)[1])
        allowed = set(self.params) | ({KEYSET_PARAM} if self.pagination else set())
        if unknown := used - allowed:
            raise ValueError(f"sql dùng tham số chưa khai báo: {sorted(unknown)}")
        if self.pagination and KEYSET_PARAM not in used:
            raise ValueError(f"API có pagination phải lọc bằng :{KEYSET_PARAM} (vd: AND call_id > :{KEYSET_PARAM})")
        if SNAPSHOT_PLACEHOLDER in self.sql and self.params.get("snapshot_id", ParamSpec(type="str")).type != "int":
            raise ValueError("sql có {snapshot_clause} thì phải khai báo param snapshot_id kiểu int")
        return self


def _camel(name: str) -> str:
    return "".join(w.capitalize() for w in name.split("_"))


@dataclass
class LoadedApi:
    spec: ApiSpec
    query_model: type[BaseModel]
    row_model: type[BaseModel]
    page_model: type[BaseModel]
    key_adapter: Optional[TypeAdapter]


def build_api(spec: ApiSpec) -> LoadedApi:
    base = _camel(spec.name)

    qfields: dict[str, Any] = {}
    for n, p in spec.params.items():
        t = TYPES[p.type]
        kw = {k: v for k, v in (("description", p.description), ("ge", p.ge), ("le", p.le),
                                ("max_length", p.max_length)) if v is not None}
        qfields[n] = (t, Field(..., **kw)) if p.required else (Optional[t], Field(p.default, **kw))
    qfields["limit"] = (int, Field(spec.default_limit, ge=1, le=spec.max_limit,
                                   description=f"Số dòng tối đa mỗi trang (≤ {spec.max_limit})"))
    if spec.pagination:
        qfields["cursor"] = (Optional[str], Field(None, description="Giá trị next_cursor của trang trước"))
    query_model = create_model(f"{base}Query", __config__=ConfigDict(extra="forbid"), **qfields)

    row_model = create_model(f"{base}Row", **{c: (TYPES[t], ...) for c, t in spec.response.items()})
    page_model = create_model(
        f"{base}Page",
        items=(list[row_model], ...),
        has_more=(bool, ...),
        next_cursor=(Optional[str], None),
    )
    key_adapter = TypeAdapter(TYPES[spec.response[spec.pagination.key]]) if spec.pagination else None
    return LoadedApi(spec, query_model, row_model, page_model, key_adapter)


class ApiDefinitionError(Exception):
    """Bộ YAML trong API_DIR không hợp lệ: lúc khởi động thì dừng service, lúc nạp lại thì giữ bộ API cũ."""


def read_api_dir(directory: Path) -> dict[str, str]:
    """{tên file: nội dung}. Đọc nội dung (không dựa mtime) để chạy đúng cả với ConfigMap k8s (đổi qua symlink)."""
    return {f.name: f.read_text(encoding="utf-8") for f in sorted(directory.glob("*.y*ml"))}


def fingerprint(files: dict[str, str]) -> str:
    h = hashlib.sha256()
    for name, text in files.items():
        h.update(name.encode() + b"\0" + text.encode() + b"\0")
    return h.hexdigest()[:12]


def load_apis(files: dict[str, str]) -> list[LoadedApi]:
    apis: list[LoadedApi] = []
    names: set[str] = set()
    paths: set[str] = set()
    for fname, text in files.items():
        try:
            spec = ApiSpec.model_validate(yaml.safe_load(text))
        except (ValidationError, yaml.YAMLError) as e:
            raise ApiDefinitionError(f"Định nghĩa API lỗi: {fname}\n{e}") from None
        if spec.name in names or spec.path in paths:
            raise ApiDefinitionError(f"{fname}: trùng name hoặc path với file khác")
        names.add(spec.name)
        paths.add(spec.path)
        apis.append(build_api(spec))
    return apis


# --------------------------------------------------------------------------- lỗi thống nhất


class ErrorBody(BaseModel):
    code: str
    message: str
    hint: Optional[str] = None
    details: Optional[list[Any]] = None


class ErrorResponse(BaseModel):
    error: ErrorBody


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, hint: str | None = None, details: list | None = None):
        self.status, self.body = status, ErrorBody(code=code, message=message, hint=hint, details=details)


ERROR_RESPONSES = {
    400: {"model": ErrorResponse, "description": "Tham số không hợp lệ (sai kiểu, vượt limit, khoảng ngày quá rộng)"},
    500: {"model": ErrorResponse, "description": "Lỗi truy vấn hoặc schema drift"},
    503: {"model": ErrorResponse, "description": "Hết kết nối tới StarRocks hoặc StarRocks không sẵn sàng"},
    504: {"model": ErrorResponse, "description": "Quá thời gian — thu hẹp bộ lọc"},
}

# --------------------------------------------------------------------------- StarRocks

_TIMEOUT_RE = re.compile(r"time ?out|time limit|timed out", re.I)
# Lỗi mất kết nối thật (CR_*). Không dựa vào lớp InterfaceError: với prepared statement, lỗi phân tích SQL của
# StarRocks (vd "Column ... cannot be resolved") cũng tới dưới dạng InterfaceError, errno -1.
# conn.ping(reconnect=True) lại gói lỗi kết nối vào InterfaceError errno -1 ("Can not reconnect ...: 2005 ..."),
# nên xét cả nội dung thông báo.
_CONN_ERRNO = {2002, 2003, 2005, 2006, 2013, 2055}
_CONN_MSG_RE = re.compile(r"Can not reconnect|Can't connect|Lost connection|Unknown MySQL server host|"
                          r"Connection not available|\b(?:2002|2003|2005|2006|2013|2055)\b")


def _is_unavailable(e: mysql.connector.Error) -> bool:
    return (isinstance(e, mysql.connector.errors.PoolError) or getattr(e, "errno", None) in _CONN_ERRNO
            or bool(_CONN_MSG_RE.search(str(e))))


class StarRocks:
    def __init__(self) -> None:
        self._pool: pooling.MySQLConnectionPool | None = None
        self._lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(POOL_SIZE)

    def _get_pool(self) -> pooling.MySQLConnectionPool:
        if self._pool is None:
            with self._lock:
                if self._pool is None:
                    self._pool = pooling.MySQLConnectionPool(
                        pool_name="starrocks", pool_size=POOL_SIZE, pool_reset_session=False,
                        autocommit=True, connection_timeout=5, **STARROCKS,
                    )
        return self._pool

    def query(self, sql: str, args: tuple, query_timeout_sec: int) -> list[dict[str, Any]]:
        cols, rows = self.run(sql, args, query_timeout_sec)
        return [{c: (v.decode() if isinstance(v, (bytes, bytearray)) else v) for c, v in zip(cols, r)} for r in rows]

    def run(self, sql: str, args: tuple, query_timeout_sec: int) -> tuple[list[str], list[tuple]]:
        description, rows = self.execute_raw(sql, args, query_timeout_sec)
        return [d[0] for d in description], rows

    def describe(self, sql: str, args: tuple, query_timeout_sec: int) -> list[tuple[str, int]]:
        """[(tên cột, mã kiểu MySQL)] — trang quản trị dùng để đoán kiểu cột response."""
        description, _ = self.execute_raw(sql, args, query_timeout_sec)
        return [(d[0], d[1]) for d in description]

    def execute_raw(self, sql: str, args: tuple, query_timeout_sec: int) -> tuple[list[tuple], list[tuple]]:
        if not self._slots.acquire(timeout=5):
            raise ApiError(503, "BUSY", "Hết kết nối tới StarRocks", "Thử lại sau")
        try:
            conn = self._get_pool().get_connection()
            try:
                conn.ping(reconnect=True, attempts=1, delay=0)
                setup = conn.cursor()
                setup.execute(f"SET query_timeout = {int(query_timeout_sec)}")
                setup.close()
                cur = conn.cursor(prepared=USE_PREPARED)
                try:
                    cur.execute(sql, args)
                    description = list(cur.description)
                    rows = cur.fetchall()
                finally:
                    cur.close()
            finally:
                conn.close()
        except ApiError:
            raise
        except mysql.connector.Error as e:
            if _TIMEOUT_RE.search(str(e)):
                raise ApiError(504, "QUERY_TIMEOUT", "Truy vấn vượt thời gian cho phép",
                               "Thu hẹp khoảng ngày hoặc thêm bộ lọc") from e
            if _is_unavailable(e):
                raise ApiError(503, "DB_UNAVAILABLE", "Không kết nối được StarRocks") from e
            log.exception("Lỗi truy vấn")
            raise ApiError(500, "QUERY_FAILED", "Truy vấn lỗi") from e
        finally:
            self._slots.release()
        return description, rows


db = StarRocks()

# --------------------------------------------------------------------------- cache


class Cache:
    def __init__(self, url: str) -> None:
        self._r = aioredis.Redis.from_url(url, socket_timeout=0.3, socket_connect_timeout=0.3) if url else None

    async def get(self, key: str) -> bytes | None:
        if not self._r:
            return None
        try:
            return await self._r.get(key)
        except aioredis.RedisError as e:  # cache lỗi thì bỏ qua, không làm hỏng request
            log.warning("Redis get lỗi: %s", e)
            return None

    async def set(self, key: str, value: str, ttl: int) -> None:
        if not self._r:
            return
        try:
            await self._r.set(key, value, ex=ttl)
        except aioredis.RedisError as e:
            log.warning("Redis set lỗi: %s", e)


cache = Cache(REDIS_URL)

# --------------------------------------------------------------------------- thực thi


def _encode_cursor(value: Any) -> str:
    return base64.urlsafe_b64encode(json.dumps({"k": value}, default=str).encode()).decode().rstrip("=")


def _decode_cursor(api: LoadedApi, cursor: str) -> Any:
    try:
        raw = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))["k"]
        return api.key_adapter.validate_python(raw)
    except Exception:
        raise ApiError(400, "INVALID_CURSOR", "cursor không hợp lệ", "Dùng đúng next_cursor của trang trước") from None


def _check_date_range(spec: ApiSpec, values: dict[str, Any]) -> None:
    if not spec.date_range:
        return
    lo, hi = (values.get(n) for n in spec.date_range)
    if lo is None or hi is None:
        return
    if hi < lo:
        raise ApiError(400, "INVALID_DATE_RANGE", f"{spec.date_range[1]} phải ≥ {spec.date_range[0]}")
    days = (hi - lo).days + 1
    if spec.max_date_range_days and days > spec.max_date_range_days:
        raise ApiError(400, "DATE_RANGE_TOO_WIDE",
                       f"Khoảng ngày {days} ngày vượt mức {spec.max_date_range_days} ngày",
                       "Chia nhỏ khoảng ngày và gọi nhiều lần")


def _wants_csv(request: Request) -> bool:
    accept = request.headers.get("accept", "")
    return "text/csv" in accept and "application/json" not in accept


async def execute(api: LoadedApi, q: BaseModel, request: Request) -> Response:
    spec = api.spec
    values = q.model_dump()
    limit: int = values.pop("limit")
    cursor: str | None = values.pop("cursor", None)
    _check_date_range(spec, values)

    cache_key = None
    payload_json: str | None = None
    if spec.cache_ttl_sec:
        digest = hashlib.sha256(json.dumps({**values, "limit": limit, "cursor": cursor},
                                           sort_keys=True, default=str).encode()).hexdigest()
        cache_key = f"dapi:{spec.name}:{digest}"
        if (hit := await cache.get(cache_key)) is not None:
            payload_json = hit.decode()

    cache_status = "HIT" if payload_json else ("MISS" if cache_key else "BYPASS")
    if payload_json is None:
        bind = dict(values)
        if spec.pagination:
            bind[KEYSET_PARAM] = _decode_cursor(api, cursor) if cursor else spec.pagination.initial

        snapshot_clause = ""
        if values.get("snapshot_id") is not None:  # đã ép int bởi Pydantic
            snapshot_clause = f"FOR VERSION AS OF {int(values['snapshot_id'])}"
        raw_sql = spec.sql.replace(SNAPSHOT_PLACEHOLDER, snapshot_clause).rstrip() + f"\nLIMIT {int(limit) + 1}"
        sql, order = compile_sql(raw_sql, USE_PREPARED)
        args = tuple(bind[n] for n in order)

        sr_timeout = max(1, spec.timeout_sec - TIMEOUT_MARGIN_SEC)
        try:
            rows = await asyncio.wait_for(run_in_threadpool(db.query, sql, args, sr_timeout), timeout=spec.timeout_sec)
        except asyncio.TimeoutError:
            raise ApiError(504, "QUERY_TIMEOUT", f"Truy vấn vượt {spec.timeout_sec}s",
                           "Thu hẹp khoảng ngày hoặc thêm bộ lọc") from None

        has_more = len(rows) > limit
        rows = rows[:limit]
        next_cursor = _encode_cursor(rows[-1][spec.pagination.key]) if (spec.pagination and has_more) else None
        try:
            page = api.page_model(items=[api.row_model.model_validate(r) for r in rows],
                                  has_more=has_more, next_cursor=next_cursor)
        except ValidationError as e:
            log.error("Schema drift ở %s: %s", spec.name, e)
            raise ApiError(500, "SCHEMA_DRIFT", "Kết quả truy vấn không khớp schema response đã khai báo") from None
        payload_json = page.model_dump_json()
        if cache_key:
            await cache.set(cache_key, payload_json, spec.cache_ttl_sec)

    headers = {"X-Cache": cache_status}
    if _wants_csv(request):
        payload = json.loads(payload_json)
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=list(spec.response))
        w.writeheader()
        w.writerows(payload["items"])
        headers["X-Has-More"] = str(payload["has_more"]).lower()
        if payload.get("next_cursor"):
            headers["X-Next-Cursor"] = payload["next_cursor"]
        return Response(buf.getvalue(), media_type="text/csv; charset=utf-8", headers=headers)
    return Response(payload_json, media_type="application/json", headers=headers)


def make_handler(api: LoadedApi):
    query_model = api.query_model

    spec = api.spec
    extra = {"X-Api-Name": spec.name, "X-Stability": spec.stability}
    if spec.stability == "deprecated":
        extra["Deprecation"] = "true"
        if spec.sunset:
            extra["Sunset"] = dt.datetime.combine(spec.sunset, dt.time(), dt.timezone.utc).strftime(
                "%a, %d %b %Y %H:%M:%S GMT")

    async def handler(request: Request, q: Annotated[query_model, Query()]):  # type: ignore[valid-type]
        resp = await execute(api, q, request)
        resp.headers.update(extra)
        return resp

    handler.__name__ = api.spec.name
    return handler


# --------------------------------------------------------------------------- nạp API (khởi động + nạp lại nóng)

_PROBE_SAMPLE: dict[str, Any] = {
    "str": "", "int": 0, "float": 0.0, "decimal": decimal.Decimal(0), "bool": False,
    "date": dt.date(2000, 1, 1), "datetime": dt.datetime(2000, 1, 1),
}


def probe_sql(api: LoadedApi) -> None:
    """Chạy thử SQL trên StarRocks với LIMIT 0: bắt sai tên bảng/cột và cột response thiếu trước khi API lên sóng.
    Lỗi định nghĩa -> ApiDefinitionError; StarRocks không sẵn sàng -> ApiError (để lần quét sau thử lại)."""
    spec = api.spec
    bind = {n: _PROBE_SAMPLE[p.type] for n, p in spec.params.items()}
    if spec.pagination:
        bind[KEYSET_PARAM] = spec.pagination.initial
    inner = spec.sql.replace(SNAPSHOT_PLACEHOLDER, "")
    sql, order = compile_sql(f"SELECT * FROM (\n{inner}\n) _probe LIMIT 0", USE_PREPARED)
    try:
        cols, _ = db.run(sql, tuple(bind[n] for n in order), 30)
    except ApiError as e:
        if e.body.code == "QUERY_FAILED":
            raise ApiDefinitionError(f"{spec.name}: SQL chạy thử lỗi: {e.__cause__}") from None
        raise
    if missing := [c for c in spec.response if c not in cols]:
        raise ApiDefinitionError(f"{spec.name}: SQL không trả cột {missing} khai báo trong response (có: {cols})")


class ApiRegistry:
    """Bộ API đang phục vụ của worker này. Nạp lại = dựng toàn bộ route mới rồi tráo một lần (không có trạng thái
    nửa vời); bộ YAML mới lỗi thì giữ nguyên bộ cũ và ghi last_error."""

    def __init__(self) -> None:
        self.fingerprint = ""
        self.files: dict[str, str] = {}
        self.apis: list[LoadedApi] = []
        self.routes: list[Any] = []
        self.loaded_at: Optional[dt.datetime] = None
        self.last_error: Optional[str] = None
        self.rejected_fingerprint = ""
        self.by_path: dict[str, tuple[str, int]] = {}  # path -> (tên API, timeout): lớp guard (AUTH_MODE=jwt) dùng

    def install(self, app: FastAPI, files: dict[str, str], apis: list[LoadedApi]) -> None:
        router = APIRouter()
        for api in apis:
            s = api.spec
            router.add_api_route(
                s.path,
                make_handler(api),
                methods=["GET"],
                response_model=api.page_model,
                tags=[s.group],
                operation_id=s.name,
                summary=s.summary,
                description=s.description,
                responses=ERROR_RESPONSES,
                openapi_extra={
                    "x-owner": s.owner,
                    "x-classification": s.tags,
                    "x-timeout-sec": s.timeout_sec,
                    "x-max-date-range-days": s.max_date_range_days,
                    "x-stability": s.stability,
                    **({"x-sunset": s.sunset.isoformat()} if s.sunset else {}),
                },
                deprecated=s.stability == "deprecated",
            )
        old = set(map(id, self.routes))
        app.router.routes = [r for r in app.router.routes if id(r) not in old] + router.routes
        app.openapi_schema = None  # OpenAPI sinh lại ở lần gọi /openapi.json kế tiếp
        before = {a.spec.name for a in self.apis}
        after = {a.spec.name for a in apis}
        self.routes, self.apis, self.files = router.routes, apis, files
        self.by_path = {a.spec.path: (a.spec.name, a.spec.timeout_sec) for a in apis}
        self.fingerprint, self.loaded_at, self.last_error = fingerprint(files), dt.datetime.now(dt.timezone.utc), None
        log.info("Bộ API %s: %d endpoint (thêm %s, bỏ %s)", self.fingerprint, len(apis),
                 sorted(after - before) or "-", sorted(before - after) or "-")

    async def reload(self, app: FastAPI) -> None:
        files = await run_in_threadpool(read_api_dir, API_DIR)
        fp = fingerprint(files)
        if fp == self.fingerprint:  # không đổi, hoặc đã sửa ngược về đúng bộ đang chạy
            self.last_error, self.rejected_fingerprint = None, ""
            return
        if fp == self.rejected_fingerprint:
            return
        try:
            apis = load_apis(files)
            changed = {a.spec.name for a, f in zip(apis, files) if self.files.get(f) != files[f]}
            if API_RELOAD_PROBE:
                for api in apis:
                    if api.spec.name in changed:
                        await run_in_threadpool(probe_sql, api)
        except ApiDefinitionError as e:
            self.last_error, self.rejected_fingerprint = str(e), fp
            log.error("Không nạp bộ API %s, giữ bộ %s: %s", fp, self.fingerprint, e)
            return
        except ApiError as e:
            log.warning("Chưa chạy thử được SQL (%s), thử lại ở lần quét sau", e.body.code)
            return
        self.install(app, files, apis)


API_RELOAD_INTERVAL_SEC = float(os.getenv("API_RELOAD_INTERVAL_SEC", "5"))
API_RELOAD_PROBE = os.getenv("API_RELOAD_PROBE", "true").lower() in ("1", "true", "yes")
registry = ApiRegistry()


async def _watch_api_dir(app: FastAPI) -> None:
    while True:
        await asyncio.sleep(API_RELOAD_INTERVAL_SEC)
        try:
            await registry.reload(app)
        except Exception:  # không để vòng quét chết vì lỗi bất ngờ
            log.exception("Lỗi khi quét %s", API_DIR)


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(_watch_api_dir(app)) if API_RELOAD_INTERVAL_SEC > 0 else None
    yield
    if task:
        task.cancel()


# --------------------------------------------------------------------------- app

app = FastAPI(
    title="Lakehouse Data API",
    version=os.getenv("APP_VERSION", "0.1.0"),
    description="PoC FastAPI + YAML: mỗi endpoint sinh từ một file YAML trong apis/.",
    lifespan=lifespan,
)


if guard.AUTH_MODE == "jwt":
    # Sản phẩm (profile dap): mọi API đã đăng cần token Keycloak + chính sách của hệ thống gọi, xem app/guard.py
    app.add_middleware(guard.GuardMiddleware, resolve=lambda path: registry.by_path.get(path))


@app.exception_handler(ApiError)
async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
    # X-Error-Code: lớp guard ghi mã lỗi vào usage mà không phải đọc body
    return JSONResponse(status_code=exc.status, content={"error": exc.body.model_dump(exclude_none=True)},
                        headers={"X-Error-Code": exc.body.code})


@app.exception_handler(RequestValidationError)
async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    body = ErrorBody(code="INVALID_PARAMS", message="Tham số không hợp lệ",
                     details=jsonable_encoder(exc.errors(), exclude={"ctx", "url"}))
    return JSONResponse(status_code=400, content={"error": body.model_dump(exclude_none=True)},
                        headers={"X-Error-Code": body.code})


# Lúc khởi động: YAML sai thì dừng hẳn (fail-fast, CI/k8s thấy ngay). Không chạy thử SQL ở bước này để
# service vẫn lên được khi StarRocks chưa sẵn sàng.
# Dịch vụ quản trị (app.admin) import module này để dùng lại bộ kiểm, nên tắt bước nạp bằng API_STARTUP_LOAD=false.
if os.getenv("API_STARTUP_LOAD", "true").lower() in ("1", "true", "yes"):
    try:
        _files = read_api_dir(API_DIR)
        registry.install(app, _files, load_apis(_files))
    except ApiDefinitionError as _e:
        raise SystemExit(str(_e)) from None
    if not registry.apis:
        log.warning("Không có file YAML nào trong %s", API_DIR)


@app.get("/_apis", include_in_schema=False)
async def api_status() -> dict:
    """Trạng thái nạp API của worker trả lời request này (mỗi worker tự quét, có thể lệch nhau tối đa một chu kỳ)."""
    return {
        "worker_pid": os.getpid(),
        "fingerprint": registry.fingerprint,
        "loaded_at": registry.loaded_at,
        "apis": {a.spec.name: a.spec.path for a in registry.apis},
        "last_error": registry.last_error,
        "reload_interval_sec": API_RELOAD_INTERVAL_SEC,
    }


@app.get("/health", include_in_schema=False)
async def health() -> dict:
    return {"status": "ok"}


@app.get("/ready", include_in_schema=False)
async def ready() -> dict:
    await run_in_threadpool(db.query, "SELECT 1", (), 5)
    return {"status": "ready"}


def _openapi() -> dict:
    """Lỗi validate trả 400 (không phải 422) nên bỏ 422 mặc định khỏi spec."""
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(title=app.title, version=app.version, description=app.description, routes=app.routes)
    for path_item in schema.get("paths", {}).values():
        for op in path_item.values():
            op.get("responses", {}).pop("422", None)
    comps = schema.get("components", {}).get("schemas", {})
    comps.pop("HTTPValidationError", None)
    comps.pop("ValidationError", None)
    if guard.AUTH_MODE == "jwt":
        schema.setdefault("components", {})["securitySchemes"] = {"oauth2": {
            "type": "oauth2", "description": "OAuth2 client_credentials: App key/secret do quản trị bàn giao",
            "flows": {"clientCredentials": {"tokenUrl": guard.TOKEN_URL or "/oauth/token", "scopes": {}}}}}
        schema["security"] = [{"oauth2": []}]
        comps["ErrorResponse"] = comps.get("ErrorResponse") or ErrorResponse.model_json_schema()
        extra = {"401": "Thiếu/sai/hết hạn token, credential bị thu hồi",
                 "403": "Hệ thống bị khóa, IP không được phép, hoặc chưa được cấp API này",
                 "429": "Vượt tốc độ / quota ngày / số request đồng thời (xem Retry-After)"}
        for path_item in schema.get("paths", {}).values():
            for op in path_item.values():
                for code, desc in extra.items():
                    op.setdefault("responses", {})[code] = {
                        "description": desc,
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ErrorResponse"}}}}
    app.openapi_schema = schema
    return schema


app.openapi = _openapi
