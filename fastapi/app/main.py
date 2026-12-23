"""Lakehouse Data API — FastAPI + YAML.

Mỗi file YAML trong API_DIR là một endpoint GET cố định (thêm/sửa/xóa file là có hiệu lực sau vài giây, không restart):
  - sinh Pydantic model cho query param và response -> OpenAPI chặt kiểu
  - SQL template dùng tham số đặt tên (:from_date) -> chuyển sang prepared statement
  - framework tự thêm LIMIT (limit + 1) để trả has_more, keyset qua cursor (SQL tự lọc :_after, hoặc framework bọc
    SQL theo pagination.key: một hoặc vài cột)
  - mỗi response có X-Row-Count và Server-Timing (thời gian SQL); guard thêm X-DAPI-Usage (hạn mức đã dùng)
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
import struct
import threading
import time
from contextlib import asynccontextmanager, contextmanager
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
from mysql.connector.constants import FieldType
from mysql.connector.protocol import MySQLProtocol
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, create_model, model_validator
from sqlalchemy import exc as sa_exc
from sqlalchemy.dialects.mysql.mysqlconnector import MySQLDialect_mysqlconnector
from sqlalchemy.pool import QueuePool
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
def _signed_binary_integer(value: int) -> tuple[bytes, int, int]:
    """Bản pure-Python của Connector/Python gửi số nguyên không âm trong prepared statement kèm cờ UNSIGNED (vd type
    code 32769 = TINY|unsigned), StarRocks báo 'unknown mysql type code'. Kết nối pure (user JWT, user quản trị) luôn
    gửi BIGINT có dấu; bản C extension (pool của Data API) không đi qua hàm này."""
    return struct.pack("<q", value), FieldType.LONGLONG, 0


MySQLProtocol.prepare_binary_integer = staticmethod(_signed_binary_integer)

# TLS tới cổng 9030 (bắt buộc cho đăng nhập bằng token người dùng; bật luôn cho user dịch vụ cho đồng nhất).
STARROCKS_TLS: dict[str, Any] = (
    dict(ssl_ca=os.environ["STARROCKS_SSL_CA"], ssl_verify_cert=True, ssl_verify_identity=True)
    if os.getenv("STARROCKS_SSL_CA") else {}
)
STARROCKS.update(STARROCKS_TLS)
POOL_SIZE = int(os.getenv("STARROCKS_POOL_SIZE", "8"))
# Vòng đời kết nối trong pool (StarRocks bên dưới). RECYCLE phải nhỏ hơn wait_timeout của StarRocks và idle timeout
# của mạng giữa hai bên (Istio/Envoy, firewall), để kết nối được thay trước khi bị cắt ngầm.
POOL_RECYCLE_SEC = int(os.getenv("STARROCKS_POOL_RECYCLE_SEC", "1800"))
POOL_IDLE_SEC = int(os.getenv("STARROCKS_POOL_IDLE_SEC", "600"))            # không ai mượn quá chừng này: đóng cả pool
POOL_SWEEP_INTERVAL_SEC = float(os.getenv("STARROCKS_POOL_SWEEP_SEC", "60"))
POOL_ACQUIRE_TIMEOUT_SEC = float(os.getenv("STARROCKS_POOL_ACQUIRE_TIMEOUT_SEC", "5"))  # hết chỗ quá lâu: 503 BUSY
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
KEYSET_WRAP_PARAM = "_k"   # khóa bọc SQL: :_k0, :_k1… (tên bắt đầu "_" không trùng tham số của API)
MAX_KEYSET_COLUMNS = 4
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
    # Cột ngày lưu dạng số yyyymmdd (vd part_date = 20260723): bên gọi truyền ngày YYYY-MM-DD như mọi tham số
    # date (kiểm được date_range), Data API đổi sang số 20260723 khi bind vào SQL.
    format: Optional[Literal["yyyymmdd"]] = None


class PaginationSpec(BaseModel):
    """Phân trang keyset, hai kiểu:
      - SQL tự lọc ':_after' (viết tay, vd cdr_detail): một cột khóa, `initial` là :_after của trang đầu.
      - SQL không có ':_after' (API chia sẻ từ SSA): framework bọc SQL thành
        SELECT * FROM (<sql>) WHERE (khóa) > (cursor) ORDER BY khóa LIMIT n+1. Khóa là một cột hoặc vài cột mà TỔ HỢP
        là duy nhất và không NULL (vd các cột GROUP BY); người viết SQL không phải sửa gì."""
    model_config = ConfigDict(extra="forbid")
    key: str | list[str]  # cột (hoặc các cột) khóa, có trong response, tăng dần theo đúng thứ tự này
    initial: Any = 0  # chỉ kiểu ':_after': giá trị :_after cho trang đầu

    @property
    def keys(self) -> list[str]:
        return [self.key] if isinstance(self.key, str) else list(self.key)


class ResourceSpec(BaseModel):
    """Session variable của StarRocks đặt trên kết nối chạy câu (pipeline_dop, query_mem_limit); None = mặc định.
    API không đặt trần tài nguyên riêng; cô lập tài nguyên chưa làm trong PoC (21/12). Tốc độ gọi do guard theo
    từng quyền (người dùng × API)."""
    model_config = ConfigDict(extra="forbid")
    max_concurrency: Optional[int] = Field(None, ge=1, le=1000)
    dop: Optional[int] = Field(None, ge=1, le=64)
    mem_mb: Optional[int] = Field(None, ge=16, le=262144)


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
    resources: Optional[dict] = None   # chỉ để nạp spec cũ (trước 17/12); không dùng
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
                raise ValueError(f"param '{n}' uses a reserved name")
            if p.type not in TYPES:
                raise ValueError(f"param '{n}': unsupported type '{p.type}'; supported: {', '.join(TYPES)}")
            if p.format and p.type != "date":
                raise ValueError(f"param '{n}': format {p.format} requires type date")
        for c, t in self.response.items():
            if t not in TYPES:
                raise ValueError(f"response '{c}': unsupported type '{t}'")
        if self.sunset and self.stability != "deprecated":
            raise ValueError("sunset requires stability: deprecated")
        if self.default_limit > self.max_limit:
            raise ValueError("default_limit > max_limit")
        if self.date_range:
            for n in self.date_range:
                if n not in self.params or self.params[n].type not in ("date", "datetime"):
                    raise ValueError(f"date_range: '{n}' must be a date or datetime param")
        if self.pagination:
            keys = self.pagination.keys
            if not keys or len(set(keys)) != len(keys) or len(keys) > MAX_KEYSET_COLUMNS:
                raise ValueError(f"pagination.key: 1 to {MAX_KEYSET_COLUMNS} distinct columns")
            for k in keys:
                if k not in self.response:
                    raise ValueError(f"pagination.key '{k}' must be a response column")

        if not _SELECT_RE.match(self.sql):
            raise ValueError("sql must be a single SELECT or WITH ... SELECT statement")
        if ";" in self.sql:
            raise ValueError("sql must not contain ';'")
        if re.search(r"\blimit\s+(\d+|:\w+|\?)\s*$", self.sql.strip(), re.I):
            raise ValueError("remove the trailing LIMIT; it is added from limit and max_limit")
        used = set(compile_sql(self.sql, prepared=True)[1])
        allowed = set(self.params) | ({KEYSET_PARAM} if self.pagination else set())
        if unknown := used - allowed:
            raise ValueError(f"sql uses undeclared params: {sorted(unknown)}")
        if self.pagination and KEYSET_PARAM in used and len(self.pagination.keys) != 1:
            raise ValueError(f"sql that filters on :{KEYSET_PARAM} pages on exactly one key column; "
                             f"remove :{KEYSET_PARAM} to page on several columns")
        if SNAPSHOT_PLACEHOLDER in self.sql and self.params.get("snapshot_id", ParamSpec(type="str")).type != "int":
            raise ValueError("sql with {snapshot_clause} requires an int param snapshot_id")
        return self


def _camel(name: str) -> str:
    return "".join(w.capitalize() for w in name.split("_"))


@dataclass
class LoadedApi:
    spec: ApiSpec
    query_model: type[BaseModel]
    row_model: type[BaseModel]
    page_model: type[BaseModel]
    key_adapters: list[TypeAdapter]   # theo pagination.keys; rỗng = không phân trang
    wrap_keyset: bool                 # True: framework bọc SQL để phân trang (SQL không có :_after)


def build_api(spec: ApiSpec) -> LoadedApi:
    base = _camel(spec.name)

    qfields: dict[str, Any] = {}
    for n, p in spec.params.items():
        t = TYPES[p.type]
        kw = {k: v for k, v in (("description", p.description), ("ge", p.ge), ("le", p.le),
                                ("max_length", p.max_length)) if v is not None}
        qfields[n] = (t, Field(..., **kw)) if p.required else (Optional[t], Field(p.default, **kw))
    qfields["limit"] = (int, Field(spec.default_limit, ge=1, le=spec.max_limit,
                                   description=f"Maximum rows per page, up to {spec.max_limit}"))
    if spec.pagination:
        qfields["cursor"] = (Optional[str], Field(None, description="next_cursor from the previous page; omit for "
                                                                    "the first page"))
    query_model = create_model(f"{base}Query", __config__=ConfigDict(extra="forbid"), **qfields)

    row_model = create_model(f"{base}Row", **{c: (TYPES[t], ...) for c, t in spec.response.items()})
    page_model = create_model(
        f"{base}Page",
        items=(list[row_model], ...),
        has_more=(bool, ...),
        next_cursor=(Optional[str], None),
    )
    keys = spec.pagination.keys if spec.pagination else []
    adapters = [TypeAdapter(TYPES[spec.response[k]]) for k in keys]
    wrap = bool(keys) and KEYSET_PARAM not in compile_sql(spec.sql, prepared=True)[1]
    return LoadedApi(spec, query_model, row_model, page_model, adapters, wrap)


def _quote_ident(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def keyset_sql(inner: str, keys: list[str], after: bool) -> str:
    """Bọc SQL của API để phân trang theo tổ hợp cột khóa (k1, k2, …) tăng dần. Trang sau: (k1, k2) > (:_k0, :_k1)
    viết dạng mở rộng k1 > a OR (k1 = a AND k2 > b) (không dựa vào so sánh bộ giá trị của StarRocks). LIMIT do
    execute nối sau. Cột khóa phải không NULL: NULL không lớn hơn giá trị nào nên sẽ không sang được trang sau."""
    cols = [_quote_ident(k) for k in keys]
    where = ""
    if after:
        terms = []
        for i, c in enumerate(cols):
            eq = [f"{cols[j]} = :{KEYSET_WRAP_PARAM}{j}" for j in range(i)]
            terms.append("(" + " AND ".join(eq + [f"{c} > :{KEYSET_WRAP_PARAM}{i}"]) + ")")
        where = "\nWHERE " + " OR ".join(terms)
    return f"SELECT * FROM (\n{inner}\n) _page{where}\nORDER BY {', '.join(cols)}"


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
            raise ApiDefinitionError(f"Invalid API definition: {fname}\n{e}") from None
        if spec.name in names or spec.path in paths:
            raise ApiDefinitionError(f"{fname}: name or path duplicates another file")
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
    400: {"model": ErrorResponse, "description": "Invalid parameters: wrong type, limit exceeded, or date range too wide"},
    422: {"model": ErrorResponse, "description": "Query stopped by a StarRocks resource limit (CPU time, rows "
                                                 "scanned or memory); narrow the filters"},
    500: {"model": ErrorResponse, "description": "Query failure or schema drift"},
    503: {"model": ErrorResponse, "description": "No StarRocks connections available, StarRocks at its query limit, "
                                                 "or StarRocks unavailable; retry later"},
    504: {"model": ErrorResponse, "description": "Query timed out; narrow the filters"},
}

# --------------------------------------------------------------------------- StarRocks

_TIMEOUT_RE = re.compile(r"time ?out|time limit|timed out", re.I)
# Hàng đợi của resource group đầy (concurrency_limit): không phải lỗi của request -> 503 thử lại
_RG_BUSY_RE = re.compile(r"concurrency limit", re.I)
# Bị StarRocks giết vì vượt trần: query_mem_limit của API, hoặc big_query_* / mem_limit của resource group
# "Mem usage has exceed the limit of the resource group" (mem_limit cả nhóm), khác "big query limit" (một câu)
_GROUP_MEM_RE = re.compile(r"exceed the limit of the resource group", re.I)
_RESOURCE_RE = re.compile(r"exceed(?:ed)? .*limit|memory of .*exceed|big query", re.I)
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


# Danh tính chạy truy vấn không đủ quyền đọc bảng/view (người gọi chưa / không còn được cấp SELECT...)
_DENIED_RE = re.compile(r"Access denied|privilege", re.I)
# EXECUTE AS bị từ chối: thiếu IMPERSONATE trên người đó, hoặc người đó chưa có user native trên StarRocks
_IMPERSONATE_RE = re.compile(r"IMPERSONATE|cannot find user", re.I)

# Bật ở profile dapi: user dịch vụ (dapi_runner) không có quyền đọc trực tiếp; mỗi truy vấn của API chạy bằng role
# riêng của API đó (dap_api_<tên>), quyền của role do control plane chốt lúc đăng: đúng các bảng/view có trong SQL.
API_ROLES = os.getenv("STARROCKS_API_ROLES", "false").lower() in ("1", "true", "yes")


def api_role(name: str) -> str:
    """Tên role StarRocks của API. `name` đã qua regex ^[a-z][a-z0-9_]*$ nên ghép thẳng vào SQL được."""
    return f"dap_api_{name}"


def map_db_error(e: mysql.connector.Error) -> ApiError:
    if _TIMEOUT_RE.search(str(e)):
        return ApiError(504, "QUERY_TIMEOUT", "Query timed out", "Narrow the date range or add filters")
    if _RG_BUSY_RE.search(str(e)):
        return ApiError(503, "DB_BUSY", "StarRocks is at its query limit", "Retry later")
    if _GROUP_MEM_RE.search(str(e)):   # trần RAM chung của hệ thống: câu khác xong thì thử lại được
        log.warning("Truy vấn bị StarRocks giết vì resource group chạm trần RAM chung: %s", e)
        return ApiError(422, "QUERY_RESOURCE_LIMIT", "Queries together reached the memory limit of their resource group",
                        "Retry later, or narrow the filters")
    if _RESOURCE_RE.search(str(e)):
        log.warning("Truy vấn bị StarRocks giết vì vượt trần tài nguyên: %s", e)
        return ApiError(422, "QUERY_RESOURCE_LIMIT",
                        "Query exceeded the per-query CPU, rows scanned or memory limit",
                        "Narrow the date range or add filters; an identical retry will fail again")
    if _is_unavailable(e):
        return ApiError(503, "DB_UNAVAILABLE", "StarRocks unavailable")
    if _IMPERSONATE_RE.search(str(e)):
        # dapi_runner chưa được impersonate người này / chưa có user native: quyền chưa được cấp xong trên StarRocks
        log.error("Không EXECUTE AS được người gọi: %s", e)
        return ApiError(403, "ACCESS_NOT_PROVISIONED", "Your data access is not set up on the database yet",
                        "Ask the Data API administrator to re-sync your access")
    if _DENIED_RE.search(str(e)):
        log.error("Không đủ quyền đọc: %s", e)
        return ApiError(403, "ACCESS_DENIED", "You lack read access to the data behind this API",
                        "Your SELECT permission on the API's tables was revoked or not granted yet")
    log.error("Lỗi truy vấn: %s", e)
    return ApiError(500, "QUERY_FAILED", "Query failed")


def run_on(conn, sql: str, args: tuple, query_timeout_sec: int, resources: Optional[ResourceSpec],
           role_stmt: Optional[str], prepared: bool) -> tuple[list[tuple], list[tuple]]:
    """Chạy một câu trên kết nối có sẵn. Kết nối có thể dùng lại giữa các API: luôn đặt đủ ba biến (0 = mặc định
    của StarRocks: tự động / không giới hạn) và role, không để thiết lập của API trước dính sang API sau."""
    r = resources or ResourceSpec()
    setup = conn.cursor()
    try:
        if role_stmt:
            setup.execute(role_stmt)
        setup.execute(f"SET query_timeout = {int(query_timeout_sec)}, pipeline_dop = {int(r.dop or 0)}, "
                      f"query_mem_limit = {int(r.mem_mb or 0) * 1024 * 1024}")
    finally:
        setup.close()
    cur = conn.cursor(prepared=prepared)
    try:
        cur.execute(sql, args)
        description = list(cur.description) if cur.description else []
        rows = cur.fetchall() if cur.description else []
    finally:
        cur.close()
    return description, rows


class _Runner:
    """Giao diện chung: query/run/describe dựa trên execute_raw của lớp con."""

    def execute_raw(self, sql: str, args: tuple, query_timeout_sec: int, resources: Optional[ResourceSpec] = None,
                    role: Optional[str] = None, prepared: Optional[bool] = None) -> tuple[list[tuple], list[tuple]]:
        raise NotImplementedError

    def query(self, sql: str, args: tuple, query_timeout_sec: int, resources: Optional[ResourceSpec] = None,
              role: Optional[str] = None) -> list[dict[str, Any]]:
        cols, rows = self.run(sql, args, query_timeout_sec, resources, role)
        return [{c: (v.decode() if isinstance(v, (bytes, bytearray)) else v) for c, v in zip(cols, r)} for r in rows]

    def run(self, sql: str, args: tuple, query_timeout_sec: int, resources: Optional[ResourceSpec] = None,
            role: Optional[str] = None, prepared: Optional[bool] = None) -> tuple[list[str], list[tuple]]:
        description, rows = self.execute_raw(sql, args, query_timeout_sec, resources, role, prepared)
        return [d[0] for d in description], rows

    def describe(self, sql: str, args: tuple, query_timeout_sec: int,
                 role: Optional[str] = None) -> list[tuple[str, int]]:
        """[(tên cột, mã kiểu MySQL)] — trang quản trị dùng để đoán kiểu cột response."""
        description, _ = self.execute_raw(sql, args, query_timeout_sec, None, role)
        return [(d[0], d[1]) for d in description]


# pre_ping của QueuePool cần dialect để biết cách ping và lỗi nào là mất kết nối; không dùng Engine/ORM của SQLAlchemy
_MYSQL_DIALECT = MySQLDialect_mysqlconnector(dbapi=mysql.connector)
_pools: list["StarRocks"] = []
_pools_lock = threading.Lock()


class StarRocks(_Runner):
    """Pool kết nối của MỘT danh tính StarRocks: user chung của Data API, hoặc (impersonate) dapi_runner đã
    EXECUTE AS một người dùng. EXECUTE AS chỉ có dạng WITH NO REVERT: kết nối không quay lại dapi_runner được, nên
    mỗi người gọi một pool riêng, kết nối mở ra là đổi danh tính ngay một lần rồi dùng lại cho mọi request của người đó.

    Chỉ dùng QueuePool của SQLAlchemy (driver vẫn là mysql-connector, không Engine, không ORM):
      - tối đa `size` kết nối, mở khi cần (không mở sẵn); đủ người mượn thì chờ tối đa POOL_ACQUIRE_TIMEOUT_SEC rồi
        503 BUSY
      - LIFO: luôn cho mượn kết nối vừa trả, kết nối thừa nằm yên
      - pre_ping trước mỗi lần mượn: kết nối đã bị StarRocks hay mạng cắt thì thay bằng kết nối mới, request không
        thấy lỗi; lỗi mất kết nối giữa câu thì kết nối đó bị bỏ, không trả lại pool
      - recycle: kết nối quá POOL_RECYCLE_SEC tuổi được thay ở lần mượn kế tiếp
      - SQLAlchemy không có idle timeout (pool không chạy luồng nền): sweep_idle_pools() đóng cả pool không ai mượn
        trong POOL_IDLE_SEC; lần mượn sau mở lại từ đầu.
    Với API_ROLES: SET ROLE <role của API> trước mỗi truy vấn, truy vấn không thuộc API nào (role=None) chạy với
    SET ROLE NONE (không đọc được bảng nào)."""

    def __init__(self, user: Optional[str] = None, password: Optional[str] = None, pool_name: str = "starrocks",
                 size: int = POOL_SIZE, impersonate: Optional[str] = None) -> None:
        self.name, self._size, self._as = pool_name, size, impersonate
        self._login = {"user": user, "password": password} if user else {}
        self._pool: Optional[QueuePool] = None
        self._lock = threading.Lock()
        self._busy = 0                          # đang mượn hoặc đang chờ mượn: pool này không được đóng
        self._last_used = time.monotonic()
        with _pools_lock:
            _pools.append(self)

    def _connect(self):
        conn = mysql.connector.connect(autocommit=True, connection_timeout=5, **{**STARROCKS, **self._login})
        if self._as:
            try:
                execute_as(conn, self._as)
            except Exception:
                conn.close()
                raise
        return conn

    def _new_pool(self) -> QueuePool:
        return QueuePool(self._connect, pool_size=self._size, max_overflow=0, timeout=POOL_ACQUIRE_TIMEOUT_SEC,
                         recycle=POOL_RECYCLE_SEC, pre_ping=True, use_lifo=True,
                         reset_on_return=None,  # autocommit: không có giao dịch, không cần ROLLBACK mỗi lần trả
                         dialect=_MYSQL_DIALECT)

    @contextmanager
    def connection(self):
        """Mượn một kết nối mysql-connector (autocommit) rồi trả lại pool. Hết chỗ: ApiError 503 BUSY. Lỗi của
        driver đi thẳng ra ngoài (nơi gọi tự map); lỗi mất kết nối thì kết nối đó bị bỏ khỏi pool."""
        with self._lock:
            if self._pool is None:
                self._pool = self._new_pool()
            pool = self._pool
            self._busy += 1
            self._last_used = time.monotonic()
        try:
            try:
                fairy = pool.connect()
            except sa_exc.TimeoutError:
                raise ApiError(503, "BUSY", "No StarRocks connections available", "Retry later") from None
            try:
                yield fairy.driver_connection
            except mysql.connector.Error as e:
                if _is_unavailable(e):
                    fairy.invalidate()
                raise
            finally:
                fairy.close()
        finally:
            with self._lock:
                self._busy -= 1
                self._last_used = time.monotonic()

    def execute_raw(self, sql: str, args: tuple, query_timeout_sec: int, resources: Optional[ResourceSpec] = None,
                    role: Optional[str] = None, prepared: Optional[bool] = None) -> tuple[list[tuple], list[tuple]]:
        role_stmt = (f"SET ROLE {role}" if role else "SET ROLE NONE") if API_ROLES else None
        try:
            with self.connection() as conn:
                return run_on(conn, sql, args, query_timeout_sec, resources, role_stmt,
                              USE_PREPARED if prepared is None else prepared)
        except ApiError:
            raise
        except mysql.connector.Error as e:
            raise map_db_error(e) from e

    def close_if_idle(self, idle_sec: float, now: float) -> Optional[int]:
        """Đóng pool nếu không ai mượn trong idle_sec. Trả số kết nối đã đóng, None nếu giữ nguyên."""
        with self._lock:
            if self._pool is None or self._busy or now - self._last_used < idle_sec:
                return None
            pool, self._pool = self._pool, None
        n = pool.checkedin()
        pool.dispose()
        return n

    def status(self, now: float) -> dict:
        with self._lock:
            pool, busy, last = self._pool, self._busy, self._last_used
        return {"name": self.name, "max": self._size, "open": pool.checkedin() + pool.checkedout() if pool else 0,
                "in_use": busy, "idle_sec": round(now - last)}


def sweep_idle_pools(idle_sec: float = POOL_IDLE_SEC) -> None:
    """Đóng mọi pool không ai mượn trong idle_sec (hệ thống thôi gọi, bị tạm khóa, bị xóa…). Chạy trong threadpool:
    đóng kết nối là I/O chặn."""
    now = time.monotonic()
    with _pools_lock:
        pools = list(_pools)
    for p in pools:
        n = p.close_if_idle(idle_sec, now)
        if n is not None:
            log.info("Đóng pool %s: không được dùng %d giây, đóng %d kết nối", p.name, idle_sec, n)


def pool_status() -> list[dict]:
    now = time.monotonic()
    with _pools_lock:
        pools = list(_pools)
    return [p.status(now) for p in pools]


class DirectStarRocks(_Runner):
    """Mỗi lần gọi mở MỘT kết nối riêng rồi đóng (không pool): dùng cho danh tính người dùng (user JWT) và các
    user quản trị của control plane. `connect` trả kết nối mysql.connector đã đăng nhập; `role` (nếu có) được
    SET ROLE trước mỗi câu, bỏ qua role mà nơi gọi truyền vào."""

    def __init__(self, connect, role: Optional[str] = None, label: str = "") -> None:
        self._connect, self._role, self.label = connect, role, label

    def execute_raw(self, sql: str, args: tuple, query_timeout_sec: int, resources: Optional[ResourceSpec] = None,
                    role: Optional[str] = None, prepared: Optional[bool] = None) -> tuple[list[tuple], list[tuple]]:
        try:
            conn = self._connect()
            try:
                return run_on(conn, sql, args, query_timeout_sec, resources,
                              f"SET ROLE {self._role}" if self._role else None,
                              USE_PREPARED if prepared is None else prepared)
            finally:
                conn.close()
        except ApiError:
            raise
        except mysql.connector.Error as e:
            raise map_db_error(e) from e


db = StarRocks()

# --------------------------------------------------------------------------- chạy bằng danh tính người gọi
# Bật (STARROCKS_IMPERSONATE): request của người dùng X chạy bằng dapi_runner (tài khoản duy nhất của Data API, chỉ có
# quyền IMPERSONATE trên những người đã được duyệt) + EXECUTE AS 'X'. StarRocks/Ranger kiểm quyền SELECT của chính X
# (policy do admin cấp lúc duyệt phiếu), audit của StarRocks/Ranger ghi đúng X. Không có mật khẩu nào của X.
IMPERSONATE = os.getenv("STARROCKS_IMPERSONATE", "false").lower() in ("1", "true", "yes")
USER_POOL_SIZE = int(os.getenv("STARROCKS_USER_POOL_SIZE", "4"))
# Tên user ghép thẳng vào câu EXECUTE AS: chỉ nhận đúng dạng uid LDAP
USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_user_dbs: dict[str, StarRocks] = {}
_user_lock = threading.Lock()


def execute_as(conn, username: str) -> None:
    """Đổi danh tính kết nối sang `username` (không quay lại được)."""
    if not USERNAME_RE.match(username or ""):
        raise ApiError(403, "INVALID_CALLER", "Caller identity is not a valid StarRocks user name")
    cur = conn.cursor()
    try:
        cur.execute(f"EXECUTE AS '{username}'@'%' WITH NO REVERT")
    finally:
        cur.close()


def db_as(username: str) -> StarRocks:
    if username not in _user_dbs:
        with _user_lock:
            if username not in _user_dbs:
                _user_dbs[username] = StarRocks(pool_name=f"as:{username}"[:60], size=USER_POOL_SIZE,
                                                impersonate=username)
    return _user_dbs[username]


def runner_for(request: Request) -> _Runner:
    """Kết nối chạy request: dapi_runner EXECUTE AS người gọi (guard đã xác định) hoặc user chung của Data API."""
    if not IMPERSONATE:
        return db
    username = (request.scope.get("state") or {}).get("dapi_user")
    if not username:
        raise ApiError(403, "NO_CALLER", "Caller could not be identified", "Call through the authenticated gateway")
    return db_as(username)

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


def _cursor_value(v: Any) -> Any:
    return v.isoformat() if isinstance(v, (dt.date, dt.datetime, dt.time)) else str(v)


def _encode_cursor(api: LoadedApi, row: dict[str, Any]) -> str:
    """Cursor = giá trị khóa của dòng cuối trang. Kiểu ':_after' giữ dạng cũ {"k": giá trị} để cursor bên gọi đang
    giữ vẫn dùng được; kiểu bọc SQL: {"k": [giá trị theo từng cột khóa]}."""
    keys = api.spec.pagination.keys
    values = [row[k] for k in keys]
    if any(v is None for v in values):
        raise ApiError(500, "PAGINATION_KEY_NULL",
                       f"Pagination key {', '.join(keys)} is NULL on the last row of the page",
                       "The API owner must page on columns that are never NULL")
    payload = {"k": values if api.wrap_keyset else values[0]}
    return base64.urlsafe_b64encode(json.dumps(payload, default=_cursor_value).encode()).decode().rstrip("=")


def _decode_cursor(api: LoadedApi, cursor: str) -> list[Any]:
    try:
        raw = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))["k"]
        raw = raw if api.wrap_keyset else [raw]
        if not isinstance(raw, list) or len(raw) != len(api.key_adapters):
            raise ValueError("wrong number of key values")
        return [a.validate_python(v) for a, v in zip(api.key_adapters, raw)]
    except Exception:
        raise ApiError(400, "INVALID_CURSOR", "Invalid cursor", "Pass next_cursor from the previous page") from None


def _check_date_range(spec: ApiSpec, values: dict[str, Any]) -> None:
    if not spec.date_range:
        return
    lo, hi = (values.get(n) for n in spec.date_range)
    if lo is None or hi is None:
        return
    if hi < lo:
        raise ApiError(400, "INVALID_DATE_RANGE", f"{spec.date_range[1]} must be on or after {spec.date_range[0]}")
    days = (hi - lo).days + 1
    if spec.max_date_range_days and days > spec.max_date_range_days:
        raise ApiError(400, "DATE_RANGE_TOO_WIDE",
                       f"Date range of {days} days exceeds the {spec.max_date_range_days}-day maximum",
                       "Split the range into several calls")


def _wants_csv(request: Request) -> bool:
    accept = request.headers.get("accept", "")
    return "text/csv" in accept and "application/json" not in accept


async def execute(api: LoadedApi, q: BaseModel, request: Request, sr: Optional[_Runner] = None) -> Response:
    """sr: danh tính chạy SQL. Mặc định là pool của Data API (role riêng của API); control plane truyền danh tính
    người dùng khi chạy thử."""
    spec = api.spec
    runner = sr or runner_for(request)
    values = q.model_dump()
    limit: int = values.pop("limit")
    cursor: str | None = values.pop("cursor", None)
    _check_date_range(spec, values)

    cache_key = None
    payload_json: str | None = None
    row_count = 0
    if spec.cache_ttl_sec:
        # SQL nằm trong khóa: đăng bản mới / quay về bản cũ thì không trả kết quả của bản trước đó trong cache
        # Người gọi nằm trong khóa: StarRocks/Ranger kiểm quyền (có thể lọc dòng, che cột) theo từng người
        who = (request.scope.get("state") or {}).get("dapi_user") or ""
        digest = hashlib.sha256(json.dumps({**values, "limit": limit, "cursor": cursor, "sql": spec.sql, "who": who,
                                            "pagination": spec.pagination.keys if spec.pagination else None},
                                           sort_keys=True, default=str).encode()).hexdigest()
        cache_key = f"dapi:v3:{spec.name}:{digest}"   # giá trị: "<số dòng>\n<JSON của trang>"
        if (hit := await cache.get(cache_key)) is not None:
            count, _, payload_json = hit.decode().partition("\n")
            row_count = int(count)

    cache_status = "HIT" if payload_json else ("MISS" if cache_key else "BYPASS")
    db_ms: float | None = None
    if payload_json is None:
        bind = bind_values(spec, values)
        after = _decode_cursor(api, cursor) if (spec.pagination and cursor) else None

        snapshot_clause = ""
        if values.get("snapshot_id") is not None:  # đã ép int bởi Pydantic
            snapshot_clause = f"FOR VERSION AS OF {int(values['snapshot_id'])}"
        inner = spec.sql.replace(SNAPSHOT_PLACEHOLDER, snapshot_clause).rstrip()
        if api.wrap_keyset:
            inner = keyset_sql(inner, spec.pagination.keys, after is not None)
            bind.update({f"{KEYSET_WRAP_PARAM}{i}": v for i, v in enumerate(after or [])})
        elif spec.pagination:
            bind[KEYSET_PARAM] = after[0] if after else spec.pagination.initial
        sql, order = compile_sql(inner + f"\nLIMIT {int(limit) + 1}", USE_PREPARED)
        args = tuple(bind[n] for n in order)

        sr_timeout = max(1, spec.timeout_sec - TIMEOUT_MARGIN_SEC)
        t0 = time.perf_counter()
        try:
            rows = await asyncio.wait_for(run_in_threadpool(runner.query, sql, args, sr_timeout, None,
                                                            api_role(spec.name)),
                                          timeout=spec.timeout_sec)
        except asyncio.TimeoutError:
            raise ApiError(504, "QUERY_TIMEOUT", f"Query exceeded {spec.timeout_sec}s",
                           "Narrow the date range or add filters") from None
        db_ms = (time.perf_counter() - t0) * 1000

        has_more = len(rows) > limit
        rows = rows[:limit]
        row_count = len(rows)
        next_cursor = _encode_cursor(api, rows[-1]) if (spec.pagination and has_more) else None
        try:
            page = api.page_model(items=[api.row_model.model_validate(r) for r in rows],
                                  has_more=has_more, next_cursor=next_cursor)
        except ValidationError as e:
            log.error("Schema drift ở %s: %s", spec.name, e)
            raise ApiError(500, "SCHEMA_DRIFT", "Query result does not match the declared response schema") from None
        payload_json = page.model_dump_json()
        if cache_key:
            await cache.set(cache_key, f"{row_count}\n{payload_json}", spec.cache_ttl_sec)

    # Số liệu của riêng lần gọi này (học từ header usage của Graph API): số dòng trả về, thời gian chạy SQL trên
    # StarRocks (gồm cả chờ kết nối). Hạn mức đã dùng của người gọi do guard thêm (X-DAPI-Usage).
    headers = {"X-Cache": cache_status, "X-Row-Count": str(row_count),
               "Server-Timing": f"db;dur={db_ms:.1f}" if db_ms is not None else 'cache;desc="hit"'}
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

def to_yyyymmdd(v: Any) -> Any:
    return int(v.strftime("%Y%m%d")) if isinstance(v, (dt.date, dt.datetime)) else v


def bind_values(spec: "ApiSpec", values: dict[str, Any]) -> dict[str, Any]:
    """Giá trị tham số (đã kiểm bởi Pydantic) -> giá trị bind vào SQL (đổi định dạng nếu param khai báo format)."""
    out = dict(values)
    for n, p in spec.params.items():
        if p.format == "yyyymmdd" and out.get(n) is not None:
            out[n] = to_yyyymmdd(out[n])
    return out


_PROBE_SAMPLE: dict[str, Any] = {
    "str": "", "int": 0, "float": 0.0, "decimal": decimal.Decimal(0), "bool": False,
    "date": dt.date(2000, 1, 1), "datetime": dt.datetime(2000, 1, 1),
}


def probe_sql(api: LoadedApi, sr: Optional[_Runner] = None) -> None:
    """Chạy thử SQL trên StarRocks với LIMIT 0: bắt sai tên bảng/cột, cột response thiếu, và (API_ROLES) role của
    API thiếu quyền trước khi API lên sóng. sr: danh tính chạy thử (mặc định: pool Data API + role của API).
    Lỗi định nghĩa -> ApiDefinitionError; StarRocks không sẵn sàng -> ApiError (để lần quét sau thử lại)."""
    spec = api.spec
    bind = bind_values(spec, {n: _PROBE_SAMPLE[p.type] for n, p in spec.params.items()})
    inner = spec.sql.replace(SNAPSHOT_PLACEHOLDER, "")
    if api.wrap_keyset:   # chạy thử đúng câu trang sau (bọc + lọc theo khóa + ORDER BY): bắt cột khóa không so sánh được
        outer = keyset_sql(inner, spec.pagination.keys, after=True)
        bind.update({f"{KEYSET_WRAP_PARAM}{i}": _PROBE_SAMPLE[spec.response[k]]
                     for i, k in enumerate(spec.pagination.keys)})
    else:
        outer = f"SELECT * FROM (\n{inner}\n) _probe"
        if spec.pagination:
            bind[KEYSET_PARAM] = spec.pagination.initial
    sql, order = compile_sql(f"{outer}\nLIMIT 0", USE_PREPARED)
    # Kiểm quyền bằng EXPLAIN (không thực thi). LIMIT 0 không đủ: với Ranger, StarRocks 3.5 chỉ kiểm quyền trên các
    # cột còn được quét sau tối ưu, mà LIMIT 0 / WHERE 1=0 làm plan không quét cột nào -> không kiểm gì, trả rỗng.
    esql, eorder = compile_sql(f"EXPLAIN {outer}", False)
    try:
        (sr or db).run(esql, tuple(bind[n] for n in eorder), 30, None, api_role(spec.name), prepared=False)
        cols, _ = (sr or db).run(sql, tuple(bind[n] for n in order), 30, None, api_role(spec.name))
    except ApiError as e:
        if e.body.code in ("QUERY_FAILED", "ACCESS_DENIED"):
            raise ApiDefinitionError(f"{spec.name}: test query failed: {e.__cause__}") from None
        raise
    if missing := [c for c in spec.response if c not in cols]:
        raise ApiDefinitionError(f"{spec.name}: SQL does not return declared response columns {missing}; got {cols}")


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
        self.rejected_at = 0.0
        # path -> (tên API, timeout): lớp guard (AUTH_MODE=jwt) dùng
        self.by_path: dict[str, tuple[str, int]] = {}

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
        # Bộ bị từ chối: thử lại sau một lúc (vd role của API được cấp sau khi Data API khởi động)
        if fp == self.rejected_fingerprint and time.monotonic() - self.rejected_at < API_REJECT_RETRY_SEC:
            return
        try:
            apis = load_apis(files)
            changed = {a.spec.name for a, f in zip(apis, files) if self.files.get(f) != files[f]}
            if API_RELOAD_PROBE:
                for api in apis:
                    if api.spec.name in changed:
                        await run_in_threadpool(probe_sql, api)
        except ApiDefinitionError as e:
            self.last_error, self.rejected_fingerprint, self.rejected_at = str(e), fp, time.monotonic()
            log.error("Không nạp bộ API %s, giữ bộ %s: %s", fp, self.fingerprint, e)
            return
        except ApiError as e:
            log.warning("Chưa chạy thử được SQL (%s), thử lại ở lần quét sau", e.body.code)
            return
        self.install(app, files, apis)


API_RELOAD_INTERVAL_SEC = float(os.getenv("API_RELOAD_INTERVAL_SEC", "5"))
API_RELOAD_PROBE = os.getenv("API_RELOAD_PROBE", "true").lower() in ("1", "true", "yes")
API_REJECT_RETRY_SEC = float(os.getenv("API_REJECT_RETRY_SEC", "30"))
registry = ApiRegistry()


async def _sweep_pools_forever() -> None:
    while True:
        await asyncio.sleep(POOL_SWEEP_INTERVAL_SEC)
        try:
            await run_in_threadpool(sweep_idle_pools)
        except Exception:  # không để vòng dọn chết vì lỗi bất ngờ
            log.exception("Lỗi khi dọn pool StarRocks")


async def _watch_api_dir(app: FastAPI) -> None:
    while True:
        await asyncio.sleep(API_RELOAD_INTERVAL_SEC)
        try:
            await registry.reload(app)
        except Exception:  # không để vòng quét chết vì lỗi bất ngờ
            log.exception("Lỗi khi quét %s", API_DIR)


@asynccontextmanager
async def lifespan(app: FastAPI):
    tasks = [asyncio.create_task(_sweep_pools_forever())]
    if API_RELOAD_INTERVAL_SEC > 0:
        tasks.append(asyncio.create_task(_watch_api_dir(app)))
    yield
    for task in tasks:
        task.cancel()


# --------------------------------------------------------------------------- app

app = FastAPI(
    title="Lakehouse Data API",
    version=os.getenv("APP_VERSION", "0.1.0"),
    description="Each endpoint is generated from a YAML definition.",
    lifespan=lifespan,
)


if guard.ENABLED:
    # Sản phẩm (profile dapi): mọi API đã đăng cần token client_credentials + quyền đã duyệt của người gọi (guard.py)
    app.add_middleware(guard.GuardMiddleware, resolve=lambda path: registry.by_path.get(path))


@app.exception_handler(ApiError)
async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
    # X-Error-Code: lớp guard ghi mã lỗi vào usage mà không phải đọc body
    return JSONResponse(status_code=exc.status, content={"error": exc.body.model_dump(exclude_none=True)},
                        headers={"X-Error-Code": exc.body.code})


@app.exception_handler(RequestValidationError)
async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    body = ErrorBody(code="INVALID_PARAMS", message="Invalid parameters",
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
        "starrocks_pools": pool_status(),     # pool của worker này: số kết nối đang mở / đang mượn, rảnh bao lâu
    }


@app.get("/health", include_in_schema=False)
async def health() -> dict:
    return {"status": "ok"}


@app.get("/ready", include_in_schema=False)
async def ready() -> dict:
    await run_in_threadpool(db.query, "SELECT 1", (), 5)
    return {"status": "ready"}


RESPONSE_HEADERS = {
    "X-Row-Count": "Rows in this response",
    "Server-Timing": 'db;dur=<ms>: time the query took on the database; cache;desc="hit" when served from cache. '
                     "total;dur=<ms>: time spent by the Data API",
    "X-Cache": "HIT, MISS, or BYPASS when the API is not cached",
    "X-DAPI-Usage": 'JSON with what you have used: {"api": {"rpm", "rpm_remaining", "calls_today"}, '
                    '"user": {"calls_today"}, "resets_at"}. "api" is your approved rate on this API, "user" counts '
                    "your calls to all APIs today. Slow down before rpm_remaining reaches 0.",
    "RateLimit-Limit": "Requests per minute approved for you on this API",
    "RateLimit-Remaining": "Requests left in the current window",
    "X-Request-ID": "Identifier of this request; quote it when reporting a problem",
}
GUARD_HEADERS = {"X-DAPI-Usage", "RateLimit-Limit", "RateLimit-Remaining", "X-Request-ID"}
PUBLIC_API_URL = os.getenv("DAPI_PUBLIC_API_URL", "https://netserve:9443").rstrip("/")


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
    resp_headers = {k: {"description": d, "schema": {"type": "string"}} for k, d in RESPONSE_HEADERS.items()
                    if guard.ENABLED or k not in GUARD_HEADERS}
    for path_item in schema.get("paths", {}).values():
        for op in path_item.values():
            if "200" in op.get("responses", {}):
                op["responses"]["200"]["headers"] = resp_headers
    if guard.ENABLED:
        schema.setdefault("components", {})["securitySchemes"] = {"clientCredentials": {
            "type": "oauth2",
            "description": "Create a client in SSA (My API access > Clients) to get a client_id and client_secret, "
                           "exchange them for an access token, and send it as Authorization: Bearer <token>. "
                           "Tokens live 5 minutes; request a new one when it expires.",
            "flows": {"clientCredentials": {"tokenUrl": f"{PUBLIC_API_URL}/oauth/token", "scopes": {}}}}}
        schema["security"] = [{"clientCredentials": []}]
        comps["ErrorResponse"] = comps.get("ErrorResponse") or ErrorResponse.model_json_schema()
        extra = {"401": "Missing, invalid or expired token, or the client was revoked or expired",
                 "403": "API not granted to you, IP not approved for this API, or your data access was revoked",
                 "429": "Approved rate on this API exceeded; see Retry-After"}
        for path_item in schema.get("paths", {}).values():
            for op in path_item.values():
                for code, desc in extra.items():
                    op.setdefault("responses", {})[code] = {
                        "description": desc,
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ErrorResponse"}}}}
    app.openapi_schema = schema
    return schema


app.openapi = _openapi
