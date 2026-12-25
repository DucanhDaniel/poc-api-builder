"""Lakehouse Data API — FastAPI + YAML.

Mỗi file YAML trong API_DIR là một endpoint GET cố định (thêm/sửa/xóa file là có hiệu lực sau vài giây, không restart):
  - sinh Pydantic model cho query param và response -> OpenAPI chặt kiểu
  - SQL template dùng tham số đặt tên (:from_date) -> chuyển sang prepared statement
  - mọi API đều phân trang (pagination.key bắt buộc): framework thêm LIMIT (limit + 1) để biết has_more, trang sau
    lấy bằng cursor (keyset: SQL tự lọc :_after, hoặc framework bọc SQL theo pagination.key: một hoặc vài cột)
  - mỗi response có X-Row-Count và Server-Timing (thời gian SQL); guard thêm X-DAPI-Usage (hạn mức đã dùng)
  - chặn khoảng ngày, timeout (API > StarRocks query_timeout), cache Redis
"""

import asyncio
import base64
import contextvars
import csv
import datetime as dt
import decimal
import hashlib
import io
import json
import logging
import math
import operator
import os
import re
import struct
import threading
import time
import contextlib
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, Optional

import mysql.connector
import mysql.connector.cursor
import pydantic_core
import redis.asyncio as aioredis
import yaml
from fastapi import APIRouter, FastAPI, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse, Response, StreamingResponse
from mysql.connector.constants import FieldType
from mysql.connector.protocol import MySQLProtocol
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, create_model, model_validator
from sqlalchemy import exc as sa_exc
from sqlalchemy.dialects.mysql.mysqlconnector import MySQLDialect_mysqlconnector
from sqlalchemy.pool import QueuePool
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from app import export as xp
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

# Cursor prepared của driver đổi '%s' thành '?' trước khi PREPARE, đoán '%s' có nằm trong chuỗi không bằng cách đếm
# dấu nháy phía sau: "SELECT '%s', 'it''s'" bị đổi thành "SELECT '?', …". compile_sql luôn sinh sẵn '?', nên tắt hẳn
# bước này (regex không bao giờ khớp): SQL tới StarRocks đúng như đã viết.
_NEVER = re.compile(rb"(?!)")
mysql.connector.cursor.RE_SQL_FIND_PARAM = _NEVER
try:
    import mysql.connector.cursor_cext
    mysql.connector.cursor_cext.RE_SQL_FIND_PARAM = _NEVER
except ImportError:   # không có C extension: chỉ có cursor pure
    pass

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
# Chỉ môi trường benchmark (bench/): thêm header RSS của process vào mỗi response
BENCH_METRICS = os.getenv("BENCH_METRICS", "false").lower() in ("1", "true", "yes")

# Một khóa mỗi process cho việc nặng theo từng dòng: giải mã kết quả (fetchmany) và dựng JSON/CSV, làm theo lô.
# Driver C nhả rồi lấy lại GIL theo từng dòng; nhiều luồng cùng giải mã thì tranh GIL tới mức 4 request 10k dòng
# rộng mất ~25 s thay vì ~1 s (bench/RESULTS.md, E4). Có khóa: mỗi lúc một luồng giải mã, luồng khác ngủ chờ khóa.
ROW_LOCK = threading.Lock()
FETCH_BATCH = int(os.getenv("STARROCKS_FETCH_BATCH", "1000"))
RENDER_CHUNK = 2000   # số dòng dựng JSON/CSV mỗi lần giữ khóa

# Ngân sách response của process (bench/RESULTS.md): RAM khi dựng một trang ≈ 5 × dung lượng JSON, pod 1 GB còn
# ~650 MB cho request -> ~130 MB JSON đang dựng cùng lúc. Request giữ chỗ trước theo trần có thể (limit × byte/dòng
# × hệ số an toàn), đọc xong thì trả phần thừa. Không đủ chỗ cho cả trang: thu nhỏ trang (LIMIT nhỏ hơn, has_more +
# next_cursor; mọi API đều phân trang nên luôn thu nhỏ được); không đủ cả trang tối thiểu: 503 + Retry-After, để
# Envoy/client thử pod khác. 0 = tắt.
RESPONSE_BUDGET_BYTES = int(float(os.getenv("RESPONSE_BUDGET_MB", "130")) * 1048576)
RESPONSE_PAGE_CAP_BYTES = int(float(os.getenv("RESPONSE_PAGE_CAP_MB", "25")) * 1048576)   # trần một trang; 0 = tắt
RESPONSE_MIN_PAGE_ROWS = int(os.getenv("RESPONSE_MIN_PAGE_ROWS", "1000"))
ROW_BYTES_MARGIN = float(os.getenv("RESPONSE_ROW_BYTES_MARGIN", "1.5"))

# Thời gian từng chặng của request đang chạy, cho Server-Timing. run_on chạy trong threadpool: contextvar được chép
# sang thread, nên lưu một dict (cùng object) để thread ghi vào và handler đọc lại.
_timing: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar("dapi_timing", default=None)

TYPES: dict[str, type] = {
    "str": str,
    "int": int,
    "float": float,
    "decimal": decimal.Decimal,
    "bool": bool,
    "date": dt.date,
    "datetime": dt.datetime,
}
RESERVED_PARAMS = {"limit", "cursor", "disposition", "format", "wait_timeout"}
KEYSET_PARAM = "_after"
KEYSET_WRAP_PARAM = "_k"   # khóa bọc SQL: :_k0, :_k1… (tên bắt đầu "_" không trùng tham số của API)
MAX_KEYSET_COLUMNS = 8   # đủ cho GROUP BY nhiều chiều

# --------------------------------------------------------------------------- SQL template

# Chuỗi trong nháy, tên trong backtick và comment được giữ nguyên: không tìm :param (hay '?') bên trong.
_SQL_LITERAL = re.compile(r"('(?:[^'\\]|\\.|'')*'|\"(?:[^\"\\]|\\.|\"\")*\"|`(?:[^`]|``)*`|--[^\n]*|/\*.*?\*/)",
                          re.S)
_NAMED_PARAM = re.compile(r"(?<![:\w]):([A-Za-z_]\w*)")
# Bỏ qua comment đầu câu; chỉ nhận truy vấn đọc. Lớp chặn thật vẫn là quyền của user api_reader (chỉ SELECT).
_SELECT_RE = re.compile(r"^\s*(?:--[^\n]*\n\s*|/\*.*?\*/\s*)*(?:select|with)\b", re.I | re.S)


def compile_sql(sql: str) -> tuple[str, list[str]]:
    """':name' -> '?'. Trả về SQL và thứ tự tên tham số. Prepared: StarRocks nhận thẳng '?'. Text: run_on tự thay
    '?' bằng giá trị (inline_params), không để driver thay."""
    order: list[str] = []
    out: list[str] = []
    for i, part in enumerate(_SQL_LITERAL.split(sql)):
        if i % 2 == 1:  # literal / comment
            out.append(part)
            continue

        def _sub(m: re.Match) -> str:
            order.append(m.group(1))
            return "?"

        out.append(_NAMED_PARAM.sub(_sub, part))
    return "".join(out), order


def inline_params(sql: str, values: list[bytes], charset: str) -> bytes:
    """Giao thức text: thay lần lượt từng '?' ngoài chuỗi/comment bằng giá trị đã escape + quote. Không giao cho
    driver: cursor text của mysql-connector 9.x thay mọi '%s' bằng regex, kể cả '%s' nằm trong chuỗi, và không đổi
    '%%' về '%', nên với nó không có cách viết đúng cả '50%' lẫn 'id % 2'."""
    out: list[bytes] = []
    n = 0
    for i, part in enumerate(_SQL_LITERAL.split(sql)):
        if i % 2 == 1:
            out.append(part.encode(charset))
            continue
        pieces = part.split("?")
        out.append(pieces[0].encode(charset))
        for piece in pieces[1:]:
            if n < len(values):
                out.append(values[n])
            n += 1
            out.append(piece.encode(charset))
    if n != len(values):
        raise mysql.connector.ProgrammingError(f"SQL has {n} placeholders but {len(values)} parameters were given")
    return b"".join(out)


def _sql_values(conn, cur, args: tuple) -> list[bytes]:
    """Giá trị tham số -> literal SQL, escape + quote đúng như cursor text của driver (C extension / pure)."""
    vals = conn.prepare_for_mysql(args) if hasattr(conn, "prepare_for_mysql") else cur._process_params(args)
    return [bytes(v) if isinstance(v, (bytes, bytearray)) else str(v).encode() for v in vals]   # pure: bytearray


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
    pagination: Optional[PaginationSpec] = None   # bắt buộc (kiểm trong _check, để báo lỗi dễ hiểu)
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
        # Không có API trả "trang đầu rồi thôi": bên gọi luôn đọc được hết kết quả bằng next_cursor
        if not self.pagination:
            raise ValueError("pagination.key is required: every API returns its rows page by page. Pick the column(s) "
                             "that identify a row, unique and never NULL: an ID, or the GROUP BY columns")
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
        used = set(compile_sql(self.sql)[1])
        allowed = set(self.params) | {KEYSET_PARAM}
        if unknown := used - allowed:
            raise ValueError(f"sql uses undeclared params: {sorted(unknown)}")
        if KEYSET_PARAM in used and len(keys) != 1:
            raise ValueError(f"sql that filters on :{KEYSET_PARAM} pages on exactly one key column; "
                             f"remove :{KEYSET_PARAM} to page on several columns")
        return self


def _camel(name: str) -> str:
    return "".join(w.capitalize() for w in name.split("_"))


@dataclass
class LoadedApi:
    spec: ApiSpec
    query_model: type[BaseModel]
    row_model: type[BaseModel]
    page_model: type[BaseModel]
    key_adapters: list[TypeAdapter]   # theo pagination.keys
    wrap_keyset: bool                 # True: framework bọc SQL để phân trang (SQL không có :_after)
    nullable: frozenset[str]          # cột response được NULL (mọi cột trừ cột khóa phân trang)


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
    qfields["cursor"] = (Optional[str], Field(None, description="next_cursor from the previous page; omit for the "
                                                                "first page"))
    if xp.ENABLED:
        # Như Statement Execution API của Databricks: inline = trả JSON ngay (như trước), export = job chạy nền,
        # kết quả là file tải qua /jobs/<id>/files/<n>
        qfields["disposition"] = (Literal["inline", "export"], Field(
            "inline", description="inline: rows in this response (pages of at most 25 MB). export: the whole result "
                                  "is written to files; the response is a job (GET /jobs/<job_id>), limit and cursor "
                                  "are ignored"))
        qfields["format"] = (Literal["parquet", "csv"], Field("parquet", description="File format for "
                                                                                      "disposition=export"))
        qfields["wait_timeout"] = (int, Field(xp.WAIT_DEFAULT_SEC, ge=0, le=xp.WAIT_MAX_SEC, description=(
            "disposition=export: seconds to wait for the job before answering. Finished in time: 200 with the "
            "files; otherwise 202 and you poll status_url")))
    query_model = create_model(f"{base}Query", __config__=ConfigDict(extra="forbid"), **qfields)

    keys = spec.pagination.keys
    # Cột response được NULL (luôn có mặt trong dòng, giá trị null), trừ cột khóa phân trang: keyset cần khóa không
    # NULL (NULL không lớn hơn giá trị nào, không sang được trang sau) nên NULL ở đó vẫn là SCHEMA_DRIFT.
    # Không có cờ trong YAML: spec của API chia sẻ từ SSA sinh tự động từ SQL, và cột StarRocks gần như luôn nullable.
    nullable = frozenset(spec.response) - set(keys)
    row_model = create_model(f"{base}Row", **{c: (Optional[TYPES[t]] if c in nullable else TYPES[t], ...)
                                              for c, t in spec.response.items()})
    page_model = create_model(
        f"{base}Page",
        items=(list[row_model], ...),
        has_more=(bool, ...),
        next_cursor=(Optional[str], None),
    )
    adapters = [TypeAdapter(TYPES[spec.response[k]]) for k in keys]
    wrap = KEYSET_PARAM not in compile_sql(spec.sql)[1]
    return LoadedApi(spec, query_model, row_model, page_model, adapters, wrap, nullable)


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


class ExportFile(BaseModel):
    index: int
    bytes: int
    url: str


class ExportJob(BaseModel):
    job_id: str
    api: str
    status: Literal["PENDING", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED"]
    format: str
    params: dict[str, Any]
    created_at: str
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    rows: Optional[int] = None
    bytes: Optional[int] = None
    expires_at: Optional[str] = None
    error: Optional[ErrorBody] = None
    status_url: str
    files: list[ExportFile]


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, hint: str | None = None, details: list | None = None,
                 headers: dict[str, str] | None = None):
        self.status, self.body = status, ErrorBody(code=code, message=message, hint=hint, details=details)
        self.headers = headers or {}


ERROR_RESPONSES = {
    400: {"model": ErrorResponse, "description": "Invalid parameters: wrong type, limit exceeded, or date range too wide"},
    422: {"model": ErrorResponse, "description": "Query stopped by a StarRocks resource limit (CPU time, rows "
                                                 "scanned or memory); narrow the filters"},
    500: {"model": ErrorResponse, "description": "Query failure or schema drift"},
    503: {"model": ErrorResponse, "description": "No StarRocks connections available, StarRocks at its query limit, "
                                                 "StarRocks unavailable, or the server busy with large responses "
                                                 "(OVERLOADED, see Retry-After); retry later"},
    504: {"model": ErrorResponse, "description": "Query timed out; narrow the filters"},
}

EXPORT_RESPONSES = {
    202: {"model": ExportJob, "description": "disposition=export and the job is still running: poll status_url "
                                             "(Location header). When it finishes within wait_timeout the answer is "
                                             "200 with the same job object"},
    429: {"model": ErrorResponse, "description": "TOO_MANY_EXPORTS: wait for one of your exports to finish"},
} if xp.ENABLED else {}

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


def run_on(conn, sql: str, args: tuple, query_timeout_sec: int, prepared: bool) -> tuple[list[tuple], list[tuple]]:
    """Chạy một câu trên kết nối có sẵn. Kết nối dùng lại giữa các API: luôn đặt query_timeout của câu này."""
    setup = conn.cursor()
    try:
        setup.execute(f"SET query_timeout = {int(query_timeout_sec)}")
    finally:
        setup.close()
    cur = conn.cursor(prepared=prepared)
    try:
        if args and not prepared:   # text: tự bind (inline_params), driver nhận câu không tham số, không đụng tới '%'
            sql, args = inline_params(sql, _sql_values(conn, cur, tuple(args)), conn.python_charset), ()
        t0 = time.perf_counter()
        cur.execute(sql, args)
        t1 = time.perf_counter()
        description = list(cur.description) if cur.description else []
        rows: list = []
        if description:
            # Lô đầu ngoài khóa: có thể phải chờ StarRocks tính xong (aggregate, sort), không giữ khóa lúc chờ
            rows = batch = cur.fetchmany(FETCH_BATCH)
            while len(batch) == FETCH_BATCH:   # lô thiếu = đã hết kết quả
                with ROW_LOCK:
                    batch = cur.fetchmany(FETCH_BATCH)
                rows.extend(batch)
        if (tm := _timing.get()) is not None:   # exec: tới khi có kết quả đầu; fetch: kéo + giải mã hết các dòng
            tm["exec"], tm["fetch"] = (t1 - t0) * 1000, (time.perf_counter() - t1) * 1000
    finally:
        cur.close()
    return description, rows


class _Runner:
    """Giao diện chung: query/run/describe dựa trên execute_raw của lớp con."""

    def execute_raw(self, sql: str, args: tuple, query_timeout_sec: int,
                    prepared: Optional[bool] = None) -> tuple[list[tuple], list[tuple]]:
        raise NotImplementedError

    def query(self, sql: str, args: tuple, query_timeout_sec: int) -> list[dict[str, Any]]:
        cols, rows = self.run(sql, args, query_timeout_sec)
        return [{c: (v.decode() if isinstance(v, (bytes, bytearray)) else v) for c, v in zip(cols, r)} for r in rows]

    def run(self, sql: str, args: tuple, query_timeout_sec: int,
            prepared: Optional[bool] = None) -> tuple[list[str], list[tuple]]:
        description, rows = self.execute_raw(sql, args, query_timeout_sec, prepared)
        return [d[0] for d in description], rows

    def describe(self, sql: str, args: tuple, query_timeout_sec: int) -> list[tuple[str, int]]:
        """[(tên cột, mã kiểu MySQL)]: portal dùng để đoán kiểu cột response."""
        description, _ = self.execute_raw(sql, args, query_timeout_sec)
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
        trong POOL_IDLE_SEC; lần mượn sau mở lại từ đầu."""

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

    def execute_raw(self, sql: str, args: tuple, query_timeout_sec: int,
                    prepared: Optional[bool] = None) -> tuple[list[tuple], list[tuple]]:
        try:
            with self.connection() as conn:
                return run_on(conn, sql, args, query_timeout_sec, USE_PREPARED if prepared is None else prepared)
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
    SET ROLE trước mỗi câu (chế độ native: user dò quyền chỉ mang role của một nhóm)."""

    def __init__(self, connect, role: Optional[str] = None, label: str = "") -> None:
        self._connect, self._role, self.label = connect, role, label

    def execute_raw(self, sql: str, args: tuple, query_timeout_sec: int,
                    prepared: Optional[bool] = None) -> tuple[list[tuple], list[tuple]]:
        try:
            conn = self._connect()
            try:
                if self._role:
                    cur = conn.cursor()
                    try:
                        cur.execute(f"SET ROLE {self._role}")
                    finally:
                        cur.close()
                return run_on(conn, sql, args, query_timeout_sec, USE_PREPARED if prepared is None else prepared)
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


# --------------------------------------------------------------------------- dựng response
#
# Đường nhanh: tuple của driver -> kiểm kiểu MỘT lần cho mỗi cột -> JSON (pydantic_core.to_json, cùng bộ serialize
# với model_dump_json nên output giống từng byte) hoặc CSV, theo lô RENDER_CHUNK dòng, giải phóng dòng đã dựng.
# Không tạo dict trung gian cho cả trang, không tạo model Pydantic cho từng dòng.
# NULL (None) ở cột nullable giữ nguyên: null trong JSON, ô trống trong CSV.
# Cột có kiểu Python khác khai báo mà không nằm trong bảng đổi kiểu dưới đây (NULL ở cột khóa, bool cho int, datetime
# cho date…) -> đi đường cũ (model Pydantic từng dòng): cùng quy tắc ép kiểu, cùng lỗi SCHEMA_DRIFT như trước.

class _Drift(Exception):
    pass


def _dec_to_int(v: decimal.Decimal) -> int:
    if v != v.to_integral_value():
        raise _Drift
    return int(v)


def _float_to_int(v: float) -> int:
    if not v.is_integer():
        raise _Drift
    return int(v)


def _int_to_bool(v: int) -> bool:
    if v not in (0, 1):
        raise _Drift
    return bool(v)


# kiểu khai báo -> kiểu Python giữ nguyên
_SAME: dict[str, type] = {"int": int, "float": float, "decimal": decimal.Decimal, "bool": bool, "str": str,
                          "date": dt.date, "datetime": dt.datetime}
# kiểu khai báo -> {kiểu Python nhận được: hàm đổi}, đúng như Pydantic (lax) ép khi validate model
_CONVERT: dict[str, dict[type, Any]] = {
    "int": {decimal.Decimal: _dec_to_int, float: _float_to_int},
    "float": {int: float, decimal.Decimal: float},
    "decimal": {int: decimal.Decimal},
    "bool": {int: _int_to_bool},
    "str": {bytes: bytes.decode, bytearray: bytearray.decode},
}


def _decode_bytes(r: tuple) -> tuple:
    return tuple(v.decode() if isinstance(v, (bytes, bytearray)) else v for v in r)


def _render_fast(api: LoadedApi, cols: list[str], rows: list, has_more: bool, next_cursor: Optional[str],
                 as_csv: bool) -> Optional[bytes | str]:
    """None = có cột cần đường cũ (chưa đụng tới `rows`). Dựng xong thì `rows` chỉ còn None."""
    spec = api.spec
    names = list(spec.response)
    pos = {c: i for i, c in enumerate(cols)}   # tên trùng: cột sau thắng, như dict(zip(cols, r)) trước đây
    if any(n not in pos for n in names):
        return None
    idx = [pos[n] for n in names]
    # Trang nhỏ (một lô) không xếp hàng sau các request lớn: khóa không công bằng, chờ nó thì trang 10 dòng có thể
    # mất cả trăm ms. Việc của nó ngắn, không đáng kể khi tranh GIL.
    lock = ROW_LOCK if len(rows) > RENDER_CHUNK else contextlib.nullcontext()

    # Lượt 1: tập kiểu Python của từng cột
    seen: list[set] = [set() for _ in names]
    for s in range(0, len(rows), RENDER_CHUNK):
        with lock:
            chunk = rows[s:s + RENDER_CHUNK]
            for j, i in enumerate(idx):
                seen[j].update(map(type, map(operator.itemgetter(i), chunk)))
    convs: list[tuple[int, Any]] = []
    has_null = [type(None) in seen[j] for j in range(len(names))]
    for j, n in enumerate(names):
        if has_null[j] and n not in api.nullable:
            return None   # NULL ở cột khóa: đường cũ báo SCHEMA_DRIFT
        t = spec.response[n]
        extra = seen[j] - {_SAME[t], type(None)}
        if not extra:
            continue
        table = _CONVERT.get(t, {})
        if not extra <= table.keys():
            return None
        convs.append((j, _converter(table)))   # None không có trong bảng: giữ nguyên
    if as_csv:   # CSV trước đây dựng từ JSON: datetime dạng ISO (có chữ T), số thực không hữu hạn thành ô trống
        for j, n in enumerate(names):          # NULL: csv.writer ghi ô trống
            if spec.response[n] == "datetime":
                convs.append((j, _skip_none(dt.datetime.isoformat) if has_null[j] else dt.datetime.isoformat))
            elif spec.response[n] == "float":
                convs.append((j, lambda v: v if v is not None and math.isfinite(v) else None))

    straight = idx == list(range(len(cols))) and not convs

    def shape(r: tuple) -> Any:
        out = [r[i] for i in idx]
        for j, f in convs:
            out[j] = f(out[j])
        return out

    head: list[bytes] = []
    buf = io.StringIO()
    writer = csv.writer(buf)
    if as_csv:
        writer.writerow(names)
    for s in range(0, len(rows), RENDER_CHUNK):
        with lock:
            chunk = rows[s:s + RENDER_CHUNK]
            try:
                shaped = chunk if straight else [shape(r) for r in chunk]
            except _Drift:
                log.error("Schema drift ở %s: giá trị không ép được về kiểu khai báo", spec.name)
                raise ApiError(500, "SCHEMA_DRIFT", "Query result does not match the declared response schema") from None
            if as_csv:
                writer.writerows(shaped)
            else:
                part = pydantic_core.to_json([dict(zip(names, r)) for r in shaped], inf_nan_mode="null")
                head.append(part[1:-1])   # bỏ [ ]
            rows[s:s + len(chunk)] = [None] * len(chunk)
            del chunk, shaped
    if as_csv:
        return buf.getvalue()
    head = [p for p in head if p]
    return b"".join((b'{"items":[', b",".join(head), b'],"has_more":', b"true" if has_more else b"false",
                     b',"next_cursor":', pydantic_core.to_json(next_cursor), b"}"))


def _ident(v: Any) -> Any:
    return v


def _skip_none(f):
    return lambda v: None if v is None else f(v)


def _converter(table: dict[type, Any]):
    get = table.get
    return lambda v: get(type(v), _ident)(v)


def _render_pydantic(api: LoadedApi, cols: list[str], rows: list, has_more: bool,
                     next_cursor: Optional[str]) -> str:
    """Đường cũ: dict + model Pydantic từng dòng. Giữ cho các cột mà đường nhanh không tự ép kiểu được."""
    try:
        items = [api.row_model.model_validate(dict(zip(cols, _decode_bytes(r)))) for r in rows]
        page = api.page_model(items=items, has_more=has_more, next_cursor=next_cursor)
    except ValidationError as e:
        log.error("Schema drift ở %s: %s", api.spec.name, e)
        raise ApiError(500, "SCHEMA_DRIFT", "Query result does not match the declared response schema") from None
    return page.model_dump_json()


def _csv_from_json(spec: ApiSpec, payload_json: str) -> tuple[str, dict]:
    """CSV từ JSON của trang (khi trang lấy từ cache, hoặc đường cũ)."""
    payload = json.loads(payload_json)
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=list(spec.response))
    w.writeheader()
    w.writerows(payload["items"])
    return buf.getvalue(), payload


def render_page(api: LoadedApi, cols: list[str], rows: list, has_more: bool, next_cursor: Optional[str],
                as_csv: bool) -> tuple[bytes | str, bool]:
    """(body, is_csv). Chạy trong threadpool: không chặn event loop."""
    out = _render_fast(api, cols, rows, has_more, next_cursor, as_csv)
    if out is not None:
        return out, as_csv
    log.info("%s: đường dựng response chậm (kiểu cột cần Pydantic ép)", api.spec.name)
    return _render_pydantic(api, cols, rows, has_more, next_cursor), False


def _wants_csv(request: Request) -> bool:
    accept = request.headers.get("accept", "")
    return "text/csv" in accept and "application/json" not in accept


# --------------------------------------------------------------------------- ngân sách response

class _Budget:
    """Số byte JSON đang giữ chỗ của process. Chỉ đụng tới từ event loop (không có await giữa kiểm và giữ), nên
    không cần khóa."""

    def __init__(self, total: int) -> None:
        self.total, self.used = total, 0

    def available(self) -> int:
        return self.total - self.used


budget = _Budget(RESPONSE_BUDGET_BYTES)

# Byte JSON mỗi giá trị (gồm tên cột, ngoặc kép, dấu hai chấm, dấu phẩy) khi chưa có số đo của API: ước lượng thô theo
# kiểu, chuỗi lấy rộng tay. Số đo thật của các trang đã trả thay thế ngay từ trang đầu.
_VALUE_BYTES = {"int": 12, "float": 22, "decimal": 24, "bool": 5, "date": 12, "datetime": 28, "str": 48}
_row_bytes: dict[tuple, float] = {}   # (tên API, SQL, cột) -> byte JSON mỗi dòng đo được


def _row_key(spec: ApiSpec) -> tuple:
    return spec.name, spec.sql, tuple(spec.response.items())


def row_bytes(spec: ApiSpec) -> float:
    """Byte JSON mỗi dòng: số đo của các trang trước, hoặc ước lượng theo kiểu cột."""
    if (v := _row_bytes.get(_row_key(spec))) is not None:
        return v
    return 2 + sum(len(n) + 4 + _VALUE_BYTES.get(t, 48) for n, t in spec.response.items())


def learn_row_bytes(spec: ApiSpec, body_bytes: int, rows: int) -> None:
    """Cập nhật từ một trang JSON đã dựng. Tăng ngay khi dòng dài hơn, giảm dần khi ngắn hơn (an toàn hơn trung bình)."""
    if rows < 50:   # trang quá nhỏ: phần vỏ {"items":...} làm lệch số đo
        return
    seen = body_bytes / rows
    key = _row_key(spec)
    old = _row_bytes.get(key)
    _row_bytes[key] = seen if old is None else max(seen, 0.9 * old + 0.1 * seen)


def plan_page(spec: ApiSpec, limit: int) -> tuple[int, int, str]:
    """(số dòng sẽ lấy, số byte giữ chỗ, lý do thu nhỏ: '' | 'cap' | 'load'). Gọi từ event loop, giữ chỗ luôn trong
    hàm (không có await giữa kiểm và giữ); bên gọi phải trả lại `budget.used -= held`.
    Trang bị thu nhỏ vẫn có next_cursor: bên gọi đọc tiếp phần còn lại như mọi trang."""
    per_row = row_bytes(spec)
    rows, reason = limit, ""
    if RESPONSE_PAGE_CAP_BYTES and rows * per_row > RESPONSE_PAGE_CAP_BYTES:
        rows, reason = max(1, int(RESPONSE_PAGE_CAP_BYTES // per_row)), "cap"
    # Trang nhẹ (≤ một trang tối thiểu) không giữ chỗ, không bao giờ bị từ chối vì ngân sách: RAM nhỏ (≤ vài MB), số
    # request chạy cùng lúc đã bị pool kết nối chặn. Không miễn thì trang nặng bị thu nhỏ lấy hết phần còn lại và
    # request 10 dòng nhận 503 (bench E5).
    if not RESPONSE_BUDGET_BYTES or rows <= RESPONSE_MIN_PAGE_ROWS:
        return rows, 0, reason
    reserve_row = per_row * ROW_BYTES_MARGIN
    avail = budget.available()
    if rows * reserve_row > avail:
        if RESPONSE_MIN_PAGE_ROWS * reserve_row > avail:
            raise ApiError(503, "OVERLOADED", "Server is busy with large responses",
                           "Retry shortly, or request a smaller limit", headers={"Retry-After": "1"})
        rows, reason = int(avail // reserve_row), "load"
    held = int(rows * reserve_row)
    budget.used += held
    return rows, held, reason


async def execute(api: LoadedApi, q: BaseModel, request: Request, sr: Optional[_Runner] = None) -> Response:
    """sr: danh tính chạy SQL. Mặc định là danh tính của người gọi (runner_for); portal truyền danh tính
    người dùng khi chạy thử."""
    spec = api.spec
    runner = sr or runner_for(request)
    values = q.model_dump()
    limit: int = values.pop("limit")
    cursor: str | None = values.pop("cursor", None)
    disposition = values.pop("disposition", "inline")
    fmt = values.pop("format", "parquet")
    wait = values.pop("wait_timeout", 0)
    _check_date_range(spec, values)
    if disposition == "export":
        if sr is not None:   # chạy thử của portal: không tạo job
            raise ApiError(400, "INVALID_PARAMS", "disposition=export is not available here")
        return await submit_export(api, values, request, fmt, wait)

    cache_key = None
    payload_json: str | bytes | None = None
    csv_body: str | None = None
    has_more, next_cursor = False, None
    wants_csv = _wants_csv(request)
    row_count = 0
    if spec.cache_ttl_sec:
        # SQL nằm trong khóa: đăng bản mới / quay về bản cũ thì không trả kết quả của bản trước đó trong cache
        # Người gọi nằm trong khóa: StarRocks/Ranger kiểm quyền (có thể lọc dòng, che cột) theo từng người
        who = (request.scope.get("state") or {}).get("dapi_user") or ""
        digest = hashlib.sha256(json.dumps({**values, "limit": limit, "cursor": cursor, "sql": spec.sql, "who": who,
                                            "pagination": spec.pagination.keys},
                                           sort_keys=True, default=str).encode()).hexdigest()
        cache_key = f"dapi:v3:{spec.name}:{digest}"   # giá trị: "<số dòng>\n<JSON của trang>"
        if (hit := await cache.get(cache_key)) is not None:
            count, _, payload_json = hit.decode().partition("\n")
            row_count = int(count)

    cache_status = "HIT" if payload_json else ("MISS" if cache_key else "BYPASS")
    trimmed, page_rows = "", limit
    db_ms: float | None = None
    timing: dict[str, float] = {}
    if payload_json is None:
        bind = bind_values(spec, values)
        after = _decode_cursor(api, cursor) if cursor else None
        inner = spec.sql.rstrip()
        if api.wrap_keyset:
            inner = keyset_sql(inner, spec.pagination.keys, after is not None)
            bind.update({f"{KEYSET_WRAP_PARAM}{i}": v for i, v in enumerate(after or [])})
        else:   # SQL tự lọc :_after
            bind[KEYSET_PARAM] = after[0] if after else spec.pagination.initial
        # Giữ chỗ trong ngân sách response trước khi chạy; có thể thu nhỏ trang (page_rows < limit)
        page_rows, held, trimmed = plan_page(spec, limit)
        try:
            sql, order = compile_sql(inner + f"\nLIMIT {int(page_rows) + 1}")
            args = tuple(bind[n] for n in order)

            sr_timeout = max(1, spec.timeout_sec - TIMEOUT_MARGIN_SEC)
            _timing.set(timing)
            t0 = time.perf_counter()
            try:
                cols, rows = await asyncio.wait_for(run_in_threadpool(runner.run, sql, args, sr_timeout),
                                                    timeout=spec.timeout_sec)
            except asyncio.TimeoutError:
                raise ApiError(504, "QUERY_TIMEOUT", f"Query exceeded {spec.timeout_sec}s",
                               "Narrow the date range or add filters") from None
            db_ms = (time.perf_counter() - t0) * 1000

            has_more = len(rows) > page_rows
            del rows[page_rows:]
            row_count = len(rows)
            if held:   # đã biết số dòng thật: trả phần giữ thừa ngay, trước khi dựng
                keep = int(row_count * row_bytes(spec) * ROW_BYTES_MARGIN)
                if keep < held:
                    budget.used -= held - keep
                    held = keep
            next_cursor = _encode_cursor(api, dict(zip(cols, _decode_bytes(rows[-1])))) if has_more else None
            # Trang được cache luôn lưu dạng JSON; không cache thì dựng thẳng CSV khi bên gọi xin CSV
            as_csv = wants_csv and not cache_key
            t1 = time.perf_counter()
            body, body_is_csv = await run_in_threadpool(render_page, api, cols, rows, has_more, next_cursor, as_csv)
            del rows
            timing["ser"] = (time.perf_counter() - t1) * 1000
            if body_is_csv:
                csv_body = body
            else:
                payload_json = body
                learn_row_bytes(spec, len(body), row_count)
                # Trang bị thu nhỏ vì tải lúc này thì không cache: lần sau rảnh, cùng request phải được trang đầy đủ
                if cache_key and trimmed != "load":
                    raw = body if isinstance(body, bytes) else body.encode()
                    await cache.set(cache_key, f"{row_count}\n".encode() + raw, spec.cache_ttl_sec)
        finally:
            budget.used -= held

    # Số liệu của riêng lần gọi này (học từ header usage của Graph API): số dòng trả về, thời gian từng chặng
    # (db = cả chặng StarRocks gồm chờ kết nối; exec = tới khi có kết quả; fetch = kéo + giải mã dòng; ser = kiểm kiểu +
    # dựng JSON/CSV). Hạn mức đã dùng của người gọi do guard thêm (X-DAPI-Usage).
    if db_ms is not None:
        timing["db"] = db_ms
    headers = {"X-Cache": cache_status, "X-Row-Count": str(row_count)}
    if trimmed:   # trang nhỏ hơn limit đã xin: cap = trần một trang, load = server đang bận; vẫn có next_cursor
        headers["X-Page-Trimmed"] = f"{trimmed}; limit={page_rows}"
    if wants_csv:
        if csv_body is None:   # trang từ cache, hoặc đường dựng cũ: CSV từ JSON
            t2 = time.perf_counter()
            text = payload_json if isinstance(payload_json, str) else payload_json.decode()
            csv_body, payload = await run_in_threadpool(_csv_from_json, spec, text)
            has_more, next_cursor = payload["has_more"], payload.get("next_cursor")
            timing["csv"] = (time.perf_counter() - t2) * 1000
        headers["X-Has-More"] = str(has_more).lower()
        if next_cursor:
            headers["X-Next-Cursor"] = next_cursor
        headers.update(_metric_headers(timing))
        return Response(csv_body, media_type="text/csv; charset=utf-8", headers=headers)
    headers.update(_metric_headers(timing))
    return Response(payload_json, media_type="application/json", headers=headers)


def export_sql(api: LoadedApi, values: dict[str, Any]) -> tuple[str, list[Any]]:
    """SQL của API cho disposition=export: toàn bộ kết quả, không LIMIT (trừ EXPORT_MAX_ROWS), không bọc phân trang.
    SQL tự lọc :_after thì chạy từ giá trị đầu (pagination.initial). Trả (SQL có '?', giá trị theo thứ tự)."""
    spec = api.spec
    bind = bind_values(spec, values)
    inner = spec.sql.rstrip()
    if not api.wrap_keyset:
        bind[KEYSET_PARAM] = spec.pagination.initial
    if xp.MAX_ROWS:
        inner = f"SELECT * FROM (\n{inner}\n) _export\nLIMIT {int(xp.MAX_ROWS)}"
    sql, order = compile_sql(inner)
    return sql, [bind[n] for n in order]


def public_base(request: Request) -> str:
    return PUBLIC_API_URL if guard.ENABLED else str(request.base_url).rstrip("/")


def _export_error(e: xp.ExportError) -> ApiError:
    return ApiError(e.status, e.code, e.message, e.hint, headers=e.headers)


async def submit_export(api: LoadedApi, values: dict[str, Any], request: Request, fmt: str, wait: int) -> Response:
    """disposition=export: ghi job, chờ tối đa `wait` giây. Xong kịp: 200 + danh sách file; chưa: 202 + status_url."""
    user = (request.scope.get("state") or {}).get("dapi_user") or ""
    if IMPERSONATE and not user:
        raise ApiError(403, "NO_CALLER", "Caller could not be identified", "Call through the authenticated gateway")
    sql, args = export_sql(api, values)
    job = xp.new_job(user=user, api=api.spec.name, sql=sql, args=args, fmt=fmt, params=values, source="api")
    try:
        await xp.submit(job)
        job = await xp.wait_done(job["id"], wait) or job
    except xp.ExportError as e:
        raise _export_error(e) from None
    body = xp.view(job, public_base(request))
    code = xp.http_status(job)
    headers = {"X-Job-Id": job["id"]}
    if code == 202:
        headers.update({"Location": body["status_url"], "Retry-After": "2"})
    return JSONResponse(body, status_code=code, headers=headers)


def _metric_headers(timing: dict) -> dict[str, str]:
    st = ", ".join(f"{k};dur={timing[k]:.1f}" for k in ("db", "exec", "fetch", "ser", "csv") if k in timing)
    out = {"Server-Timing": st or 'cache;desc="hit"'}
    if BENCH_METRICS:
        import resource   # chỉ có trên Linux (container)
        with open("/proc/self/statm") as f:
            rss_kb = int(f.read().split()[1]) * (os.sysconf("SC_PAGE_SIZE") // 1024)
        out["X-Bench-Rss-Kb"] = str(rss_kb)
        out["X-Bench-Maxrss-Kb"] = str(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        out["X-Bench-Budget-Used-Kb"] = str(budget.used // 1024)
    return out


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
    """Chạy thử SQL trên StarRocks với LIMIT 0: bắt sai tên bảng/cột, cột response thiếu, và thiếu quyền,
    trước khi API lên sóng. sr: danh tính chạy thử (mặc định: pool Data API).
    Lỗi định nghĩa -> ApiDefinitionError; StarRocks không sẵn sàng -> ApiError (để lần quét sau thử lại)."""
    spec = api.spec
    bind = bind_values(spec, {n: _PROBE_SAMPLE[p.type] for n, p in spec.params.items()})
    inner = spec.sql
    if api.wrap_keyset:   # chạy thử đúng câu trang sau (bọc + lọc theo khóa + ORDER BY): bắt cột khóa không so sánh được
        outer = keyset_sql(inner, spec.pagination.keys, after=True)
        bind.update({f"{KEYSET_WRAP_PARAM}{i}": _PROBE_SAMPLE[spec.response[k]]
                     for i, k in enumerate(spec.pagination.keys)})
    else:
        outer = f"SELECT * FROM (\n{inner}\n) _probe"
        bind[KEYSET_PARAM] = spec.pagination.initial
    sql, order = compile_sql(f"{outer}\nLIMIT 0")
    # Kiểm quyền bằng EXPLAIN (không thực thi). LIMIT 0 không đủ: với Ranger, StarRocks 3.5 chỉ kiểm quyền trên các
    # cột còn được quét sau tối ưu, mà LIMIT 0 / WHERE 1=0 làm plan không quét cột nào -> không kiểm gì, trả rỗng.
    esql, eorder = compile_sql(f"EXPLAIN {outer}")
    try:
        (sr or db).run(esql, tuple(bind[n] for n in eorder), 30, prepared=False)
        cols, _ = (sr or db).run(sql, tuple(bind[n] for n in order), 30)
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
                responses={**ERROR_RESPONSES, **EXPORT_RESPONSES},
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
        # Bộ bị từ chối: thử lại sau một lúc (vd quyền trên bảng được cấp sau khi Data API khởi động)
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
                        headers={"X-Error-Code": exc.body.code, **exc.headers})


@app.exception_handler(RequestValidationError)
async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    body = ErrorBody(code="INVALID_PARAMS", message="Invalid parameters",
                     details=jsonable_encoder(exc.errors(), exclude={"ctx", "url"}))
    return JSONResponse(status_code=400, content={"error": body.model_dump(exclude_none=True)},
                        headers={"X-Error-Code": body.code})


# Lúc khởi động: YAML sai thì dừng hẳn (fail-fast, CI/k8s thấy ngay). Không chạy thử SQL ở bước này để
# service vẫn lên được khi StarRocks chưa sẵn sàng.
# Portal (app.control) import module này để dùng lại bộ kiểm, nên tắt bước nạp bằng API_STARTUP_LOAD=false.
if os.getenv("API_STARTUP_LOAD", "true").lower() in ("1", "true", "yes"):
    try:
        _files = read_api_dir(API_DIR)
        registry.install(app, _files, load_apis(_files))
    except ApiDefinitionError as _e:
        raise SystemExit(str(_e)) from None
    if not registry.apis:
        log.warning("Không có file YAML nào trong %s", API_DIR)


async def _my_job(request: Request, job_id: str) -> dict:
    """Job của chính người gọi, người đó còn được gọi API của job từ IP này (guard đã xác thực token). Job của người
    khác hay đã hết hạn: 404 như nhau."""
    if not xp.ENABLED:
        raise ApiError(404, "NOT_FOUND", "Export is not enabled on this server")
    try:
        job = await xp.get(job_id)
    except xp.ExportError as e:
        raise _export_error(e) from None
    st = request.scope.get("state") or {}
    if guard.ENABLED and job is not None:
        if job["user"] != st.get("dapi_user"):
            job = None
        else:
            g = (st.get("dapi_grants") or {}).get(job["api"])
            if g is None:
                raise ApiError(403, "API_NOT_GRANTED", f"You are no longer granted access to {job['api']}")
            if not guard.ip_allowed(st.get("dapi_ip") or "", g.get("ips") or []):
                raise ApiError(403, "IP_NOT_ALLOWED", f"This IP is not allowed for {job['api']}")
    if job is None:
        raise ApiError(404, "JOB_NOT_FOUND", "No such export job", "Jobs and their files expire after "
                                                                   f"{xp.RESULT_TTL_SEC // 3600} hours")
    return job


@app.get("/jobs/{job_id}", response_model=ExportJob, tags=["exports"], operation_id="get_export_job",
         summary="Status and files of an export job (disposition=export)", responses=ERROR_RESPONSES)
async def get_job(job_id: str, request: Request, wait_timeout: Annotated[int, Query(ge=0, le=xp.WAIT_MAX_SEC)] = 0):
    job = await _my_job(request, job_id)
    if wait_timeout and job["status"] not in xp.TERMINAL:
        job = await xp.wait_done(job_id, wait_timeout) or job
    code = xp.http_status(job)
    return JSONResponse(xp.view(job, public_base(request)), status_code=code,
                        headers={"Retry-After": "2"} if code == 202 else {})


@app.post("/jobs/{job_id}/cancel", response_model=ExportJob, tags=["exports"], operation_id="cancel_export_job",
          summary="Cancel an export job that is queued or running",
          responses={**ERROR_RESPONSES, 202: {"model": ExportJob, "description": "The job was running: it is being "
                                                                                 "stopped; poll status_url until "
                                                                                 "CANCELLED"},
                     409: {"model": ErrorResponse, "description": "JOB_FINISHED: nothing to cancel"}})
async def cancel_job(job_id: str, request: Request):
    """Job còn chờ: CANCELLED ngay (200). Đang chạy: worker dừng câu SQL, xóa bảng tạm và file ghi dở (202, thường
    xong trong 1-2 giây). Đã xong: 409."""
    job = await _my_job(request, job_id)
    try:
        job, done = await xp.cancel(job, (request.scope.get("state") or {}).get("dapi_user") or "")
    except xp.ExportError as e:
        raise _export_error(e) from None
    return JSONResponse(xp.view(job, public_base(request)), status_code=200 if done else 202,
                        headers={} if done else {"Retry-After": "1"})


@app.get("/jobs/{job_id}/files/{index}", tags=["exports"], operation_id="get_export_file",
         summary="Download one result file of a finished export job", responses=ERROR_RESPONSES,
         response_class=Response)
async def get_job_file(job_id: str, index: int, request: Request):
    """File đi qua Data API theo từng khúc 1 MB (RAM không phụ thuộc cỡ file); object storage không mở ra ngoài."""
    job = await _my_job(request, job_id)
    if job["status"] != xp.SUCCEEDED:
        raise ApiError(409, "JOB_NOT_FINISHED", f"Job is {job['status']}", "Poll status_url until SUCCEEDED")
    files = job.get("files") or []
    if not 0 <= index < len(files):
        raise ApiError(404, "FILE_NOT_FOUND", f"Job has {len(files)} file(s)")
    try:
        resp = await xp.open_object(files[index]["key"])
    except xp.ExportError as e:
        raise _export_error(e) from None
    media, ext = xp.FORMATS[job["format"]]
    headers = {"Content-Disposition": f'attachment; filename="{job["api"]}-{job_id}-{index}.{ext}"'}
    if resp.headers.get("content-length"):
        headers["Content-Length"] = resp.headers["content-length"]
    return StreamingResponse(resp.aiter_bytes(1 << 18), media_type=media, headers=headers,
                             background=BackgroundTask(resp.aclose))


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
    "X-Page-Trimmed": "Present when the page holds fewer rows than the requested limit even though more rows may "
                      "exist: 'cap; limit=<n>' (page size cap) or 'load; limit=<n>' (server busy). Keep paging with "
                      "next_cursor; only has_more=false means the end",
    "Server-Timing": 'db;dur=<ms>: time the query took on the database; cache;desc="hit" when served from cache. '
                     "exec/fetch;dur=<ms>: parts of db (until the first result / reading all rows). "
                     "ser;dur=<ms>: building the JSON. total;dur=<ms>: time spent by the Data API",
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
