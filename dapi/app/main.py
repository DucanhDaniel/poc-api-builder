"""Lakehouse Data API — FastAPI + YAML.

Mỗi file YAML trong API_DIR là một endpoint GET cố định (thêm/sửa/xóa file là có hiệu lực sau vài giây, không restart):
  - sinh Pydantic model cho query param và response -> OpenAPI chặt kiểu
  - SQL template dùng tham số đặt tên (:from_date) -> chuyển sang prepared statement
  - Data API không phân trang: chạy đúng SQL đã đăng, trả cả kết quả. Muốn chia nhỏ thì người viết SQL đặt tham số
    (khoảng ngày, id > :after_id, LIMIT :n OFFSET :m...). Kết quả quá RESPONSE_MAX_MB: 422 RESULT_TOO_LARGE, không bao
    giờ cắt bớt; cần cả khối lớn thì xuất file (disposition=export)
  - mỗi response có X-Row-Count và Server-Timing (thời gian SQL); guard thêm X-DAPI-Usage (hạn mức đã dùng)
  - chặn khoảng ngày, timeout (API > StarRocks query_timeout), cache Redis
"""

import asyncio
import contextvars
import csv
import datetime as dt
import decimal
import functools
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
from pydantic import BaseModel, ConfigDict, Field, ValidationError, create_model, model_validator
from sqlalchemy import exc as sa_exc
from sqlalchemy.dialects.mysql.mysqlconnector import MySQLDialect_mysqlconnector
from sqlalchemy.pool import QueuePool
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from app import export as xp
from app import guard
from app import metrics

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
# Prepared statement không đóng riêng từng câu (_release_prepared) mà chết theo kết nối: đủ chừng này câu thì thay kết nối
MAX_STATEMENTS = int(os.getenv("STARROCKS_MAX_STATEMENTS_PER_CONNECTION", "100"))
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
FETCH_BATCH = int(os.getenv("STARROCKS_FETCH_BATCH", "1000"))   # số dòng nhận + dựng mỗi lần giữ khóa
DISCARD_BATCHES = 3   # dừng giữa chừng: còn ít hơn chừng này lô thì đọc bỏ (rẻ hơn mở kết nối mới)

# Trần một response đồng bộ. Quá thì dừng đọc StarRocks và trả 422 RESULT_TOO_LARGE. 0 = tắt.
RESPONSE_MAX_BYTES = int(float(os.getenv("RESPONSE_MAX_MB", "25")) * 1048576)
# Ngân sách response của process (bench/RESULTS.md, mục 12): số byte JSON/CSV nằm trong RAM cùng lúc, tính từ lúc dựng tới
# khi gửi xong cho client. RAM thật ≈ 1–1,6 × số này. Không biết trước kết quả lớn cỡ nào nên giữ chỗ dần theo từng lô đã
# dựng, gửi được mảnh nào trả lại mảnh đó; hết chỗ giữa chừng: 503 + Retry-After để Envoy/client thử pod khác. 0 = tắt.
RESPONSE_BUDGET_BYTES = int(float(os.getenv("RESPONSE_BUDGET_MB", "130")) * 1048576)
RESPONSE_FREE_BYTES = 1048576   # response nhỏ không tính vào ngân sách, không bao giờ bị từ chối vì các response lớn
# Client không nhận nổi một mảnh (~1 MB) trong chừng này giây: ngắt, để client treo không giữ ngân sách mãi
RESPONSE_SEND_TIMEOUT_SEC = float(os.getenv("RESPONSE_SEND_TIMEOUT_SEC", "60"))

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
RESERVED_PARAMS = {"disposition", "format", "wait_timeout"}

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


def _outside_literals(sql: str) -> str:
    return " ".join(part for i, part in enumerate(_SQL_LITERAL.split(sql)) if i % 2 == 0)


_LIMIT_NAMED = (re.compile(r"\b(?:limit|offset)\s+:(\w+)", re.I), re.compile(r"\blimit\s+:?\w+\s*,\s*:(\w+)", re.I))
_LIMIT_MARK = re.compile(r"\b(?:limit|offset)\s+\?|\blimit\s+\S+?\s*,\s*\?", re.I)


def limit_params(sql: str) -> set[str]:
    """Tham số mà SQL đặt ở LIMIT / OFFSET."""
    text = _outside_literals(sql)
    return {n for rx in _LIMIT_NAMED for n in rx.findall(text)}


def offset_params(sql: str) -> set[str]:
    """Trong đó, tham số chỉ để bỏ qua dòng: OFFSET :n, hoặc :n trong LIMIT :n, :m."""
    text = _outside_literals(sql)
    return set(re.findall(r"\boffset\s+:(\w+)", text, re.I)) | set(re.findall(r"\blimit\s+:(\w+)\s*,", text, re.I))


@functools.lru_cache(maxsize=1024)
def needs_text(sql: str) -> bool:
    """StarRocks (3.5.15) không nhận '?' ở LIMIT / OFFSET trong prepared statement ("using parameter(?) as limit or
    offset not supported"): câu như vậy phải chạy bằng giao thức text."""
    return bool(_LIMIT_MARK.search(_outside_literals(sql)))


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


class DeliverySpec(BaseModel):
    """Công tắc cách trả dữ liệu, admin chọn lúc đăng. Portal chỉ cho chọn kiểu đúng quy tắc (control/delivery.py),
    Data API chỉ việc ép:
      sync   chỉ trả JSON · async  chỉ xuất file (?disposition=export) · both  bên gọi tự chọn
    exceptions: ngoại lệ mà admin đã xác nhận để được chọn kiểu đó (lưu lại để xem sau, Data API không dùng)."""
    model_config = ConfigDict(extra="forbid")
    mode: Literal["sync", "both", "async"]
    exceptions: list[Literal["narrow", "off_peak"]] = []


class ApiSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    path: str = Field(pattern=r"^/v\d+/[a-z0-9/_-]+$")
    group: str
    owner: Optional[str] = None   # ghi chú tự do trong YAML (ai phụ trách), DAPI không dùng
    tags: list[str] = []
    summary: str
    description: Optional[str] = None
    timeout_sec: int = Field(60, ge=2, le=300)
    date_range: Optional[tuple[str, str]] = None
    max_date_range_days: Optional[int] = Field(None, ge=1)
    delivery: Optional[DeliverySpec] = None   # None: API đăng trước khi có công tắc, gọi được cả hai cách
    cache_ttl_sec: int = Field(0, ge=0)
    # Vòng đời (học từ Fusio): deprecated -> mọi phản hồi có Deprecation + Sunset (RFC 8594) để bên gọi kịp chuyển
    stability: Literal["experimental", "stable", "deprecated"] = "stable"
    sunset: Optional[dt.date] = None
    params: dict[str, ParamSpec] = {}
    response: dict[str, str]
    sql: str

    @property
    def delivery_mode(self) -> str:
        return self.delivery.mode if self.delivery else "both"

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
        if self.date_range:
            for n in self.date_range:
                if n not in self.params or self.params[n].type not in ("date", "datetime"):
                    raise ValueError(f"date_range: '{n}' must be a date or datetime param")
        if not _SELECT_RE.match(self.sql):
            raise ValueError("sql must be a single SELECT or WITH ... SELECT statement")
        if ";" in self.sql:
            raise ValueError("sql must not contain ';'")
        if unknown := set(compile_sql(self.sql)[1]) - set(self.params):
            raise ValueError(f"sql uses undeclared params: {sorted(unknown)}")
        for n in sorted(limit_params(self.sql)):   # LIMIT NULL / LIMIT 'x' là lỗi cú pháp
            p = self.params[n]
            if p.type != "int" or not (p.required or p.default is not None):
                raise ValueError(f"param '{n}' is used in LIMIT or OFFSET: it must be an int, and required or have a "
                                 "default")
        return self


def _camel(name: str) -> str:
    return "".join(w.capitalize() for w in name.split("_"))


@dataclass
class LoadedApi:
    spec: ApiSpec
    query_model: type[BaseModel]
    row_model: type[BaseModel]
    result_model: type[BaseModel]


_DELIVERY_DOC = {"both": "", "sync": ". This API only offers inline",
                 "async": ". This API only offers export: disposition=export is required"}


_MAX_DOC = f", at most {RESPONSE_MAX_BYTES / 1048576:g} MB" if RESPONSE_MAX_BYTES else ""


def _disposition_schema(mode: str):
    def edit(schema: dict[str, Any]) -> None:
        if mode == "sync":
            schema["enum"] = ["inline"]
        elif mode == "async":
            schema["enum"] = ["export"]
            schema.pop("default", None)
    return edit


def build_api(spec: ApiSpec) -> LoadedApi:
    base = _camel(spec.name)

    qfields: dict[str, Any] = {}
    in_limit = limit_params(spec.sql)
    for n, p in spec.params.items():
        t = TYPES[p.type]
        ge = max(p.ge or 0, 0) if n in in_limit else p.ge   # LIMIT / OFFSET âm: lỗi 400 thay vì lỗi SQL
        kw = {k: v for k, v in (("description", p.description), ("ge", ge), ("le", p.le),
                                ("max_length", p.max_length)) if v is not None}
        qfields[n] = (t, Field(..., **kw)) if p.required else (Optional[t], Field(p.default, **kw))
    if xp.ENABLED:
        # Như Statement Execution API của Databricks: inline = trả JSON ngay (như trước), export = job chạy nền,
        # kết quả là file tải qua /jobs/<id>/files/<n>
        # Kiểu bị công tắc `delivery` tắt vẫn qua bước kiểm tham số, để _check_delivery trả lỗi nói rõ phải gọi thế nào;
        # OpenAPI chỉ khai kiểu gọi được
        qfields["disposition"] = (Literal["inline", "export"], Field(
            None if spec.delivery_mode == "async" else "inline",
            description=f"inline: rows in this response{_MAX_DOC}. export: the result is written to files; the "
                        "response is a job (GET /jobs/<job_id>)" + _DELIVERY_DOC[spec.delivery_mode],
            json_schema_extra=_disposition_schema(spec.delivery_mode)))
        qfields["format"] = (Literal["parquet", "csv"], Field("parquet", description="File format for "
                                                                                      "disposition=export"))
        qfields["wait_timeout"] = (int, Field(xp.WAIT_DEFAULT_SEC, ge=0, le=xp.WAIT_MAX_SEC, description=(
            "disposition=export: seconds to wait for the job before answering. Finished in time: 200 with the "
            "files; otherwise 202 and you poll status_url")))
    query_model = create_model(f"{base}Query", __config__=ConfigDict(extra="forbid"), **qfields)

    # Cột response nào cũng có thể NULL (luôn có mặt trong dòng, giá trị null). Không có cờ trong YAML: spec của API chia
    # sẻ từ SSA sinh tự động từ SQL, và cột StarRocks gần như luôn nullable.
    row_model = create_model(f"{base}Row", **{c: (Optional[TYPES[t]], ...) for c, t in spec.response.items()})
    result_model = create_model(f"{base}Result", items=(list[row_model], ...))
    return LoadedApi(spec, query_model, row_model, result_model)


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
    400: {"model": ErrorResponse, "description": "Invalid parameters: wrong type, unknown name, out of range, or date range too wide"},
    422: {"model": ErrorResponse, "description": f"RESULT_TOO_LARGE: the result is over the response limit{_MAX_DOC}. "
                                                 "Nothing is cut off silently: narrow the parameters"
                                                 + (", or use disposition=export if the API offers it" if xp.ENABLED else "")
                                                 + ". QUERY_RESOURCE_LIMIT: query "
                                                 "stopped by a StarRocks limit (CPU time, rows scanned or memory)"},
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
# "connection limit": hết max_user_connections của dapi_runner, trần tổng do quản trị StarRocks đặt
_RG_BUSY_RE = re.compile(r"concurrency limit|user-level.* connection limit", re.I)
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
        return ApiError(503, "DB_BUSY", "StarRocks is at its query limit", "Retry later",
                        headers={"Retry-After": "1"})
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


def _discard_result(conn, cur) -> bool:
    """Bỏ phần kết quả chưa đọc để kết nối dùng lại được. Còn quá nhiều (kết quả có thể là hàng GB) thì cắt kết nối và trả
    False: StarRocks thấy mất client và hủy câu SQL, pool bỏ kết nối này (cờ dapi_cut). Không được đụng tới nó nữa, kể cả
    đóng cursor."""
    try:
        for _ in range(DISCARD_BATCHES):
            with ROW_LOCK:
                if len(cur.fetchmany(FETCH_BATCH)) < FETCH_BATCH:
                    return True
    except Exception:  # noqa: BLE001
        pass
    conn.__dict__["dapi_cut"] = True
    with contextlib.suppress(Exception):
        # C extension: conn.close() đọc cho hết kết quả của giao thức text rồi mới đóng, nên đóng thẳng bên dưới
        (getattr(conn, "_cmysql", None) or conn).close()
    return False


def _release_prepared(conn, cur) -> None:
    """Xong một prepared statement mà không gửi COM_STMT_CLOSE. Lệnh đó không có trả lời, và qua TLS StarRocks (3.5.15)
    làm mất gói đi liền sau nó: câu kế tiếp trên kết nối chờ mãi, giữ luôn kết nối và luồng xử lý. COM_CHANGE_USER không
    dọn statement phía StarRocks, nên giữ lại theo kết nối; pool thay kết nối khi đủ MAX_STATEMENTS."""
    if getattr(cur, "_stmt", None) is not None:   # C extension: hủy object _stmt cũng gửi lệnh đóng, nên phải giữ nó
        conn.__dict__.setdefault("dapi_statements", []).append(cur._stmt)   # trước reset: reset lỗi vẫn giữ được nó
        cur.reset()
        cur._stmt = None
    elif getattr(cur, "_prepared", None):         # bản pure Python
        conn.__dict__.setdefault("dapi_statements", []).append(None)
        cur._prepared = None


def run_on(conn, sql: str, args: tuple, query_timeout_sec: int, prepared: bool,
           sink: Optional["ResultWriter"] = None) -> tuple[list[tuple], list[tuple]]:
    """Chạy một câu trên kết nối có sẵn. Kết nối dùng lại giữa các API: luôn đặt query_timeout của câu này.
    Có sink: đưa từng lô dòng cho sink dựng ngay rồi bỏ, không gom cả kết quả (trả về rows rỗng)."""
    prepared = prepared and not needs_text(sql)
    setup = conn.cursor()
    try:
        setup.execute(f"SET query_timeout = {int(query_timeout_sec)}")
    finally:
        setup.close()
    cur, alive = conn.cursor(prepared=prepared), True
    try:
        if args and not prepared:   # text: tự bind (inline_params), driver nhận câu không tham số, không đụng tới '%'
            sql, args = inline_params(sql, _sql_values(conn, cur, tuple(args)), conn.python_charset), ()
        t0 = time.perf_counter()
        cur.execute(sql, args)
        t1, cpu1 = time.perf_counter(), time.thread_time()
        description = list(cur.description) if cur.description else []
        rows: list = []
        if description:
            # Lô đầu nhận ngoài khóa: có thể phải chờ StarRocks tính xong (aggregate, sort), không giữ khóa lúc chờ
            batch = cur.fetchmany(FETCH_BATCH)
            if sink is None:
                rows = batch
                while len(batch) == FETCH_BATCH:   # lô thiếu = đã hết kết quả
                    with ROW_LOCK:
                        batch = cur.fetchmany(FETCH_BATCH)
                    rows.extend(batch)
            else:
                done = False
                try:
                    sink.start([d[0] for d in description])
                    full = len(batch) == FETCH_BATCH
                    # Kết quả nhỏ (một lô) không xếp hàng sau các request lớn: khóa không công bằng, chờ nó thì kết quả
                    # 10 dòng có thể mất cả trăm ms. Việc của nó ngắn, không đáng kể khi tranh GIL.
                    with ROW_LOCK if full else contextlib.nullcontext():
                        more = sink.add(batch)
                    while full and more:
                        with ROW_LOCK:
                            batch = None   # bỏ lô đã dựng trước khi nhận lô mới
                            batch = cur.fetchmany(FETCH_BATCH)
                            full = len(batch) == FETCH_BATCH
                            more = sink.add(batch)
                    done = more
                finally:
                    if not done:   # sink dừng sớm (quá dung lượng) hoặc lỗi giữa chừng
                        batch = None
                        alive = _discard_result(conn, cur)
        if (tm := _timing.get()) is not None:
            # exec: tới khi có kết quả đầu; ser: dựng JSON/CSV từng lô; fetch: nhận + giải mã dòng (không gồm ser)
            ser = sink.ser_ms if sink else 0.0
            wall = (time.perf_counter() - t1) * 1000
            tm["exec"], tm["fetch"] = (t1 - t0) * 1000, wall - ser
            # wait: phần chờ StarRocks trả dòng, trừ CPU giải mã + dựng của luồng này. Chỉ để đo SQL (portal chạy bằng
            # driver pure Python, giải mã chậm gấp 2–4 lần C extension của Data API); không có trong Server-Timing.
            tm["wait"] = max(0.0, wall - (time.thread_time() - cpu1) * 1000)
            if sink:
                tm["ser"] = ser
    finally:
        if alive:
            if prepared:
                _release_prepared(conn, cur)
            cur.close()
    return description, rows


class _Runner:
    """Giao diện chung: query/run/describe dựa trên execute_raw của lớp con."""

    def execute_raw(self, sql: str, args: tuple, query_timeout_sec: int, prepared: Optional[bool] = None,
                    sink: Optional["ResultWriter"] = None) -> tuple[list[tuple], list[tuple]]:
        raise NotImplementedError

    def query(self, sql: str, args: tuple, query_timeout_sec: int) -> list[dict[str, Any]]:
        cols, rows = self.run(sql, args, query_timeout_sec)
        return [{c: (v.decode() if isinstance(v, (bytes, bytearray)) else v) for c, v in zip(cols, r)} for r in rows]

    def run(self, sql: str, args: tuple, query_timeout_sec: int,
            prepared: Optional[bool] = None) -> tuple[list[str], list[tuple]]:
        description, rows = self.execute_raw(sql, args, query_timeout_sec, prepared)
        return [d[0] for d in description], rows

    def write_result(self, sql: str, args: tuple, query_timeout_sec: int, writer: "ResultWriter") -> None:
        """Nhận kết quả theo lô, dựng thẳng vào `writer`: RAM chỉ giữ một lô dòng + JSON/CSV đã dựng."""
        self.execute_raw(sql, args, query_timeout_sec, sink=writer)

    def describe(self, sql: str, args: tuple, query_timeout_sec: int) -> list[tuple[str, int]]:
        """[(tên cột, mã kiểu MySQL)]: portal dùng để đoán kiểu cột response."""
        description, _ = self.execute_raw(sql, args, query_timeout_sec)
        return [(d[0], d[1]) for d in description]


# pre_ping của QueuePool cần dialect để biết cách ping và lỗi nào là mất kết nối; không dùng Engine/ORM của SQLAlchemy
_MYSQL_DIALECT = MySQLDialect_mysqlconnector(dbapi=mysql.connector)
_pools: list["StarRocks"] = []
_pools_lock = threading.Lock()


def _busy() -> ApiError:
    return ApiError(503, "BUSY", "No StarRocks connections available", "Retry later", headers={"Retry-After": "1"})


class StarRocks(_Runner):
    """Pool kết nối của process, đăng nhập bằng một tài khoản (Data API: dapi_runner), dùng chung cho mọi người gọi.

    Đổi danh tính (as_user): EXECUTE AS chỉ có dạng WITH NO REVERT, nên trước khi giao kết nối cho người khác phải làm
    sạch bằng COM_CHANGE_USER: đăng nhập lại dapi_runner trên chính kết nối đó (vài ms gồm cả EXECUTE AS, mở kết nối mới
    ~38 ms). Lệnh này xóa danh tính, quyền, nhóm và biến phiên, nhưng StarRocks giữ biến người dùng (@x): SQL chạy trên
    pool này chỉ là SELECT của API đã đăng, không câu nào được SET @x. Người đang giữ danh tính ghi ở info["as"] của kết nối; đúng người đó mượn lại thì không phải đổi. Làm sạch
    hay đổi danh tính lỗi thì đóng hẳn kết nối, không bao giờ dùng tiếp.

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
                 size: int = POOL_SIZE) -> None:
        self.name, self._size = pool_name, size
        self._login = {"user": user, "password": password} if user else {}
        self._pool: Optional[QueuePool] = None
        self._lock = threading.Lock()
        self._busy = 0                          # đang mượn hoặc đang chờ mượn: pool này không được đóng
        self._last_used = time.monotonic()
        with _pools_lock:
            _pools.append(self)

    def _connect(self):
        return mysql.connector.connect(autocommit=True, connection_timeout=5, **{**STARROCKS, **self._login})

    def _reset(self, conn) -> None:
        """Xóa danh tính người trước: đăng nhập lại tài khoản của pool trên kết nối đang mở."""
        login = {**STARROCKS, **self._login}
        conn.cmd_change_user(username=login["user"], password=login["password"], database=login["database"] or "")

    def _checkout(self, pool: QueuePool, as_user: Optional[str]):
        """Mượn một kết nối đang mang đúng danh tính as_user (None = chính tài khoản của pool)."""
        for _ in range(self._size + 1):   # mỗi vòng bỏ một kết nối cũ không dùng tiếp được, cuối cùng còn kết nối mới
            try:
                fairy = pool.connect()
            except sa_exc.TimeoutError:
                raise _busy() from None
            if len(fairy.driver_connection.__dict__.get("dapi_statements", ())) >= MAX_STATEMENTS:
                fairy.invalidate()
                fairy.close()
                continue
            held_by = fairy.info.get("as")
            if held_by == as_user:
                return fairy
            try:
                if held_by is not None:
                    try:
                        self._reset(fairy.driver_connection)
                    except mysql.connector.Error as e:
                        log.warning("Không làm sạch được kết nối StarRocks, thay kết nối khác: %s", e)
                        fairy.invalidate()
                        fairy.close()
                        continue
                    del fairy.info["as"]
                if as_user is not None:
                    execute_as(fairy.driver_connection, as_user)
                    fairy.info["as"] = as_user
                return fairy
            except BaseException:
                fairy.invalidate()
                fairy.close()
                raise
        raise ApiError(503, "DB_UNAVAILABLE", "Database unavailable", "Retry later")

    def _new_pool(self) -> QueuePool:
        return QueuePool(self._connect, pool_size=self._size, max_overflow=0, timeout=POOL_ACQUIRE_TIMEOUT_SEC,
                         recycle=POOL_RECYCLE_SEC, pre_ping=True, use_lifo=True,
                         reset_on_return=None,  # autocommit: không có giao dịch, không cần ROLLBACK mỗi lần trả
                         dialect=_MYSQL_DIALECT)

    @contextmanager
    def connection(self, as_user: Optional[str] = None):
        """Mượn một kết nối mysql-connector (autocommit) rồi trả lại pool. Hết chỗ: ApiError 503 BUSY. Lỗi của
        driver đi thẳng ra ngoài (nơi gọi tự map); lỗi mất kết nối thì kết nối đó bị bỏ khỏi pool."""
        with self._lock:
            if self._pool is None:
                self._pool = self._new_pool()
            pool = self._pool
            self._busy += 1
            self._last_used = time.monotonic()
        try:
            fairy = self._checkout(pool, as_user)
            conn = fairy.driver_connection
            try:
                yield conn
            except mysql.connector.Error as e:
                if _is_unavailable(e):
                    fairy.invalidate()
                raise
            finally:
                if "dapi_cut" in conn.__dict__:
                    fairy.invalidate()
                fairy.close()
        finally:
            with self._lock:
                self._busy -= 1
                self._last_used = time.monotonic()

    def execute_raw(self, sql: str, args: tuple, query_timeout_sec: int, prepared: Optional[bool] = None,
                    sink: Optional["ResultWriter"] = None,
                    as_user: Optional[str] = None) -> tuple[list[tuple], list[tuple]]:
        try:
            with self.connection(as_user) as conn:
                return run_on(conn, sql, args, query_timeout_sec, USE_PREPARED if prepared is None else prepared, sink)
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
    user quản trị của control plane. `connect` trả kết nối mysql.connector đã đăng nhập."""

    def __init__(self, connect, label: str = "") -> None:
        self._connect, self.label = connect, label

    def execute_raw(self, sql: str, args: tuple, query_timeout_sec: int, prepared: Optional[bool] = None,
                    sink: Optional["ResultWriter"] = None) -> tuple[list[tuple], list[tuple]]:
        try:
            conn = self._connect()
            try:
                return run_on(conn, sql, args, query_timeout_sec, USE_PREPARED if prepared is None else prepared, sink)
            finally:
                with contextlib.suppress(mysql.connector.Error):   # run_on có thể đã cắt kết nối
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
# Tên user ghép thẳng vào câu EXECUTE AS: chỉ nhận đúng dạng uid LDAP
USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def execute_as(conn, username: str) -> None:
    """Đổi danh tính kết nối sang `username` (không quay lại được bằng SQL; pool làm sạch bằng COM_CHANGE_USER)."""
    if not USERNAME_RE.match(username or ""):
        raise ApiError(403, "INVALID_CALLER", "Caller identity is not a valid StarRocks user name")
    cur = conn.cursor()
    try:
        cur.execute(f"EXECUTE AS '{username}'@'%' WITH NO REVERT")
    finally:
        cur.close()


class _AsUser(_Runner):
    """Chạy trên pool chung `db` dưới danh tính một người gọi."""

    def __init__(self, username: str) -> None:
        if not USERNAME_RE.match(username or ""):   # kiểm trước khi mượn kết nối
            raise ApiError(403, "INVALID_CALLER", "Caller identity is not a valid StarRocks user name")
        self.username = username

    def execute_raw(self, sql: str, args: tuple, query_timeout_sec: int, prepared: Optional[bool] = None,
                    sink: Optional["ResultWriter"] = None) -> tuple[list[tuple], list[tuple]]:
        return db.execute_raw(sql, args, query_timeout_sec, prepared, sink, as_user=self.username)


def db_as(username: str) -> _Runner:
    return _AsUser(username)


# Chờ kết nối của pool chung ở event loop, ai đến trước chạy trước. QueuePool không công bằng (luồng vừa trả kết nối
# mượn lại ngay được, luồng đang chờ có thể đói tới 503 BUSY) và chờ ở đó thì chiếm một luồng của threadpool.
_gate = asyncio.Semaphore(POOL_SIZE)


async def run_blocking(runner: _Runner, fn, *args) -> Any:
    """Chạy fn (dùng `runner`) trong threadpool. Pool chung: chờ tới lượt trước, quá POOL_ACQUIRE_TIMEOUT_SEC thì 503
    BUSY. Lượt được trả khi luồng thật sự xong, kể cả khi request đã bỏ chờ (504) mà StarRocks còn đang chạy."""
    if not isinstance(runner, (StarRocks, _AsUser)):   # danh tính riêng của portal: mỗi lần một kết nối, không qua pool
        return await run_in_threadpool(fn, *args)
    try:
        await asyncio.wait_for(_gate.acquire(), POOL_ACQUIRE_TIMEOUT_SEC)
    except asyncio.TimeoutError:
        raise _busy() from None
    loop, once, started = asyncio.get_running_loop(), threading.Lock(), threading.Event()

    def release() -> None:
        if once.acquire(blocking=False):
            with contextlib.suppress(RuntimeError):   # loop đã đóng: process đang tắt
                loop.call_soon_threadsafe(_gate.release)

    def work() -> Any:
        started.set()
        try:
            return fn(*args)
        finally:
            release()

    try:
        return await run_in_threadpool(work)
    finally:
        if not started.is_set():   # bị hủy khi còn chờ luồng trống
            release()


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

    async def set(self, key: str, value: str | bytes, ttl: int) -> None:
        if not self._r:
            return
        try:
            await self._r.set(key, value, ex=ttl)
        except aioredis.RedisError as e:
            log.warning("Redis set lỗi: %s", e)


cache = Cache(REDIS_URL)

# --------------------------------------------------------------------------- thực thi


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


def _check_delivery(spec: ApiSpec, disposition: str) -> None:
    """Ép công tắc `delivery`: gọi sai kiểu thì báo lỗi, không tự đổi (hai kiểu trả hai dạng dữ liệu khác nhau)."""
    if spec.delivery_mode == "async" and not xp.ENABLED:   # đăng lúc export còn bật
        raise ApiError(503, "EXPORT_UNAVAILABLE", "This API only returns files, and file export is turned off on this server")
    if spec.delivery_mode == "async" and disposition != "export":
        raise ApiError(400, "EXPORT_ONLY", "This API only returns its result as files",
                       "Add disposition=export to the call. The answer is a job: poll status_url, then download the files")
    if spec.delivery_mode == "sync" and disposition == "export":
        raise ApiError(400, "EXPORT_NOT_OFFERED", "This API does not offer file export",
                       "Remove disposition=export to get the rows in the response")


# --------------------------------------------------------------------------- dựng response
#
# Theo từng lô FETCH_BATCH dòng, ngay khi nhận từ StarRocks (run_on -> ResultWriter.add), dựng xong thì bỏ lô đó: RAM chỉ
# giữ một lô object Python + các mảnh JSON/CSV đã dựng. Mảnh không nối lại, gửi lần lượt (PartsResponse).
# Chỉ gửi khi cả kết quả đã xong: lỗi giữa chừng vẫn trả đúng mã lỗi.
# Đường nhanh: tuple của driver -> kiểm kiểu MỘT lần cho mỗi cột của lô -> JSON (pydantic_core.to_json, cùng bộ
# serialize với model_dump_json nên output giống từng byte) hoặc CSV. Không tạo model Pydantic cho từng dòng.
# NULL (None) giữ nguyên: null trong JSON, ô trống trong CSV.
# Lô có cột mang kiểu Python khác khai báo mà không nằm trong bảng đổi kiểu dưới đây (bool cho int,
# datetime cho date…) -> đi đường chậm (model Pydantic từng dòng): cùng quy tắc ép kiểu, cùng lỗi SCHEMA_DRIFT.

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


def _csv_bytes(rows: Any) -> bytes:
    buf = io.StringIO()
    csv.writer(buf).writerows(rows)
    return buf.getvalue().encode()


def _render_fast(api: LoadedApi, cols: list[str], rows: list, as_csv: bool) -> Optional[bytes]:
    """Một lô dòng -> các object JSON cách nhau dấu phẩy (không có [ ]), hoặc các dòng CSV (không có dòng tên cột).
    None = có cột cần đường chậm."""
    spec = api.spec
    names = list(spec.response)
    pos = {c: i for i, c in enumerate(cols)}   # tên trùng: cột sau thắng, như dict(zip(cols, r))
    if any(n not in pos for n in names):
        return None
    idx = [pos[n] for n in names]

    convs: list[tuple[int, Any]] = []
    for j, n in enumerate(names):
        seen = set(map(type, map(operator.itemgetter(idx[j]), rows)))   # tập kiểu Python của cột
        has_null = type(None) in seen
        t = spec.response[n]
        if extra := seen - {_SAME[t], type(None)}:
            table = _CONVERT.get(t, {})
            if not extra <= table.keys():
                return None
            convs.append((j, _converter(table)))   # None không có trong bảng: giữ nguyên
        if as_csv and t == "datetime":   # CSV như dựng từ JSON: datetime dạng ISO (có chữ T); NULL thành ô trống
            convs.append((j, _skip_none(dt.datetime.isoformat) if has_null else dt.datetime.isoformat))
        elif as_csv and t == "float":    # số thực không hữu hạn thành ô trống
            convs.append((j, lambda v: v if v is not None and math.isfinite(v) else None))

    def shape(r: tuple) -> Any:
        out = [r[i] for i in idx]
        for j, f in convs:
            out[j] = f(out[j])
        return out

    try:
        shaped = rows if idx == list(range(len(cols))) and not convs else [shape(r) for r in rows]
    except _Drift:
        log.error("Schema drift ở %s: giá trị không ép được về kiểu khai báo", spec.name)
        raise ApiError(500, "SCHEMA_DRIFT", "Query result does not match the declared response schema") from None
    if as_csv:
        return _csv_bytes(shaped)
    return pydantic_core.to_json([dict(zip(names, r)) for r in shaped], inf_nan_mode="null")[1:-1]   # bỏ [ ]


def _ident(v: Any) -> Any:
    return v


def _skip_none(f):
    return lambda v: None if v is None else f(v)


def _converter(table: dict[type, Any]):
    get = table.get
    return lambda v: get(type(v), _ident)(v)


def _render_pydantic(api: LoadedApi, cols: list[str], rows: list, as_csv: bool) -> bytes:
    """Đường chậm, cùng output với _render_fast: model Pydantic từng dòng, cho lô có cột mà đường nhanh không tự ép
    kiểu được."""
    try:
        items = [api.row_model.model_validate(dict(zip(cols, _decode_bytes(r)))).model_dump_json() for r in rows]
    except ValidationError as e:
        log.error("Schema drift ở %s: %s", api.spec.name, e)
        raise ApiError(500, "SCHEMA_DRIFT", "Query result does not match the declared response schema") from None
    if as_csv:
        names = list(api.spec.response)
        return _csv_bytes([item[n] for n in names] for item in map(json.loads, items))
    return ",".join(items).encode()


def _csv_from_json(spec: ApiSpec, payload_json: str) -> str:
    """CSV từ JSON (khi API có cache: cache luôn lưu JSON)."""
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=list(spec.response))
    w.writeheader()
    w.writerows(json.loads(payload_json)["items"])
    return buf.getvalue()


class ResultWriter:
    """Dựng cả kết quả từ các lô dòng, chạy trong thread đang đọc StarRocks. Quá `cap` byte (0 = không giới hạn) thì dừng
    và đặt `more`: gọi thật sẽ báo RESULT_TOO_LARGE, còn portal chạy thử / đo thì dùng phần đã đọc. `max_rows` (portal):
    chỉ lấy chừng đó dòng. `hold`: giữ chỗ trong ngân sách theo từng lô đã dựng."""

    def __init__(self, api: LoadedApi, as_csv: bool, cap: int = 0, max_rows: int = 0,
                 hold: Optional["_Hold"] = None) -> None:
        self.api, self.as_csv, self.cap, self.max_rows, self.hold = api, as_csv, cap, max_rows, hold
        self.cols: list[str] = []
        self.parts: list[bytes] = [_csv_bytes([list(api.spec.response)])] if as_csv else [b'{"items":[']
        self.rows, self.size = 0, len(self.parts[0])
        self.more = self._slow = False   # more: StarRocks còn dòng mà không lấy
        self.ser_ms = 0.0

    def start(self, cols: list[str]) -> None:
        self.cols = cols

    def add(self, batch: list) -> bool:
        """False = dừng, không cần dòng nào nữa dù StarRocks còn trả."""
        if self.max_rows and self.rows + len(batch) > self.max_rows:
            self.more = True
            del batch[self.max_rows - self.rows:]
        if not batch:
            return not self.more
        t0 = time.perf_counter()
        part = _render_fast(self.api, self.cols, batch, self.as_csv)
        if part is None:
            if not self._slow:
                self._slow = True
                log.info("%s: đường dựng response chậm (kiểu cột cần Pydantic ép)", self.api.spec.name)
            part = _render_pydantic(self.api, self.cols, batch, self.as_csv)
        if self.rows and not self.as_csv:
            part = b"," + part
        self.parts.append(part)
        self.rows += len(batch)
        self.size += len(part)
        self.ser_ms += (time.perf_counter() - t0) * 1000
        if self.cap and self.size > self.cap:
            self.more = True
        elif self.hold and not self.hold.grow(len(part)):
            return False   # request đã kết thúc (quá thời gian): không ai nhận kết quả này nữa
        return not self.more

    def finish(self) -> None:
        if not self.as_csv:
            self.parts.append(b"]}")


class PartsResponse(Response):
    """Body là các mảnh bytes đã dựng: gửi lần lượt, gửi xong mảnh nào bỏ mảnh đó và trả chỗ trong ngân sách, không
    nối thành một bản nữa. Bên không gửi response này đi (portal chạy thử) phải gọi read()."""

    def __init__(self, parts: list[bytes], media_type: str, headers: dict[str, str], hold: "_Hold") -> None:
        self.parts, self.status_code, self.media_type, self.background = parts, 200, media_type, None
        self.hold = hold
        self.init_headers({**headers, "Content-Length": str(sum(map(len, parts)))})

    def read(self) -> bytes:
        self.hold.release()
        return b"".join(self.parts)

    async def __call__(self, scope, receive, send) -> None:
        parts, self.parts = self.parts[::-1], []
        try:
            await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
            while parts:
                part = parts.pop()
                await asyncio.wait_for(send({"type": "http.response.body", "body": part, "more_body": bool(parts)}),
                                       RESPONSE_SEND_TIMEOUT_SEC)
                self.hold.release(len(part))
        except asyncio.TimeoutError:   # body gửi dở: uvicorn đóng kết nối, client thấy thiếu so với Content-Length
            log.warning("%s: client không nhận dữ liệu trong %g giây, ngắt", scope.get("path"),
                        RESPONSE_SEND_TIMEOUT_SEC)
        finally:
            self.hold.release()


def _wants_csv(request: Request) -> bool:
    accept = request.headers.get("accept", "")
    return "text/csv" in accept and "application/json" not in accept


# --------------------------------------------------------------------------- ngân sách response

class _Budget:
    """Số byte JSON/CSV đang giữ chỗ của process. Thread đọc StarRocks giữ thêm, event loop trả lại: cần khóa."""

    def __init__(self, total: int) -> None:
        self.total, self.used, self.lock = total, 0, threading.Lock()


budget = _Budget(RESPONSE_BUDGET_BYTES)


class _Hold:
    """Phần ngân sách một request đang giữ. Tới RESPONSE_FREE_BYTES đầu tiên thì chưa tính; quá mức đó thì tính cả."""

    def __init__(self) -> None:
        self.size = self.built = 0
        self.closed = False

    def grow(self, n: int) -> bool:
        """Vừa dựng thêm n byte. False = request đã trả chỗ (kết thúc trước), thôi dựng tiếp. Hết ngân sách: 503."""
        with budget.lock:
            if self.closed:
                return False
            self.built += n
            if not budget.total or self.built <= RESPONSE_FREE_BYTES:
                return True
            need = self.built - self.size
            if budget.used + need <= budget.total:
                budget.used += need
                self.size = self.built
                return True
        raise ApiError(503, "OVERLOADED", "Server is busy with large responses",
                       "Retry shortly, or narrow the parameters", headers={"Retry-After": "1"})

    def release(self, size: Optional[int] = None) -> None:
        """Trả lại `size` byte (một mảnh đã gửi xong), hoặc tất cả."""
        with budget.lock:
            n = self.size if size is None else min(size, self.size)
            budget.used -= n
            self.size -= n
            self.closed = self.closed or size is None


async def execute(api: LoadedApi, q: BaseModel, request: Request, sr: Optional[_Runner] = None,
                  sample: Optional[int] = None) -> Response:
    """sr: danh tính chạy SQL. Mặc định là danh tính của người gọi (runner_for); portal truyền danh tính người dùng khi
    chạy thử. sample (portal): kết quả quá trần thì trả phần đầu với resp.more = True thay vì lỗi, và chỉ lấy `sample`
    dòng đầu nếu khác 0."""
    hold = _Hold()
    try:
        return await _execute(api, q, request, sr, sample, hold)
    except BaseException:   # thành công thì PartsResponse trả ngân sách khi gửi
        hold.release()
        raise


def _too_large(spec: ApiSpec) -> ApiError:
    export = xp.ENABLED and spec.delivery_mode != "sync"
    return ApiError(422, "RESULT_TOO_LARGE", f"The result is over {RESPONSE_MAX_BYTES / 1048576:g} MB, the most one "
                                             "response can hold. No rows were returned",
                    "Narrow the parameters and read the data in several calls"
                    + (", or add disposition=export to get the whole result as files" if export else ""))


async def _execute(api: LoadedApi, q: BaseModel, request: Request, sr: Optional[_Runner], sample: Optional[int],
                   hold: _Hold) -> Response:
    spec = api.spec
    runner = sr or runner_for(request)
    values = q.model_dump()
    disposition = values.pop("disposition", "inline")
    fmt = values.pop("format", "parquet")
    wait = values.pop("wait_timeout", 0)
    _check_delivery(spec, disposition)
    _check_date_range(spec, values)
    if disposition == "export":
        if sr is not None:   # chạy thử của portal: không tạo job
            raise ApiError(400, "INVALID_PARAMS", "disposition=export is not available here")
        return await submit_export(api, values, request, fmt, wait)

    cache_key = None
    payload_json: str | None = None        # kết quả lấy từ cache
    parts: list[bytes] | None = None       # kết quả vừa dựng
    parts_csv = more = False
    wants_csv = _wants_csv(request)
    row_count = 0
    if spec.cache_ttl_sec:
        # SQL nằm trong khóa: đăng bản mới / quay về bản cũ thì không trả kết quả của bản trước đó trong cache
        # Người gọi nằm trong khóa: StarRocks/Ranger kiểm quyền (có thể lọc dòng, che cột) theo từng người
        who = (request.scope.get("state") or {}).get("dapi_user") or ""
        digest = hashlib.sha256(json.dumps({"params": values, "sql": spec.sql, "who": who},
                                           sort_keys=True, default=str).encode()).hexdigest()
        cache_key = f"dapi:v4:{spec.name}:{digest}"   # giá trị: "<số dòng>\n<JSON>"
        if (hit := await cache.get(cache_key)) is not None:
            count, _, payload_json = hit.decode().partition("\n")
            row_count = int(count)

    cache_status = "HIT" if payload_json else ("MISS" if cache_key else "BYPASS")
    db_ms: float | None = None
    timing: dict[str, float] = {}
    if payload_json is None:
        bind = bind_values(spec, values)
        sql, order = compile_sql(spec.sql.rstrip())
        args = tuple(bind[n] for n in order)

        sr_timeout = max(1, spec.timeout_sec - TIMEOUT_MARGIN_SEC)
        _timing.set(timing)
        # Kết quả được cache luôn lưu dạng JSON; không cache thì dựng thẳng CSV khi bên gọi xin CSV
        writer = ResultWriter(api, wants_csv and not cache_key, RESPONSE_MAX_BYTES, sample or 0, hold)
        t0 = time.perf_counter()
        try:
            await asyncio.wait_for(run_blocking(runner, runner.write_result, sql, args, sr_timeout, writer),
                                   timeout=spec.timeout_sec)
        except asyncio.TimeoutError:
            raise ApiError(504, "QUERY_TIMEOUT", f"Query exceeded {spec.timeout_sec}s",
                           "Narrow the date range or add filters") from None
        db_ms = (time.perf_counter() - t0) * 1000 - writer.ser_ms

        more = writer.more
        if more and sample is None:
            raise _too_large(spec)
        writer.finish()
        row_count, parts, parts_csv = writer.rows, writer.parts, writer.as_csv
        if cache_key and not more:
            await cache.set(cache_key, b"".join((f"{row_count}\n".encode(), *parts)), spec.cache_ttl_sec)

    # Số liệu của riêng lần gọi này (học từ header usage của Graph API): số dòng trả về, thời gian từng chặng
    # (db = cả chặng StarRocks gồm chờ kết nối, không gồm ser; exec = tới khi có kết quả; fetch = kéo + giải mã dòng;
    # ser = kiểm kiểu + dựng JSON/CSV). Hạn mức đã dùng của người gọi do guard thêm (X-DAPI-Usage).
    if db_ms is not None:
        timing["db"] = db_ms
    headers = {"X-Cache": cache_status, "X-Row-Count": str(row_count)}
    if wants_csv and not parts_csv:   # API có cache (kết quả vừa dựng hoặc lấy từ cache): CSV từ JSON
        t2 = time.perf_counter()
        text = payload_json if parts is None else b"".join(parts).decode()
        parts = [(await run_in_threadpool(_csv_from_json, spec, text)).encode()]
        timing["csv"] = (time.perf_counter() - t2) * 1000
    headers.update(_metric_headers(timing))
    resp = PartsResponse([payload_json.encode()] if parts is None else parts,
                         "text/csv; charset=utf-8" if wants_csv else "application/json", headers, hold)
    resp.more, resp.timing = more, timing
    return resp


def export_sql(api: LoadedApi, values: dict[str, Any]) -> tuple[str, list[Any]]:
    """SQL của API cho disposition=export: đúng SQL đã đăng, chỉ thêm LIMIT nếu có EXPORT_MAX_ROWS. Trả (SQL có '?', giá
    trị theo thứ tự)."""
    spec = api.spec
    bind = bind_values(spec, values)
    inner = spec.sql.rstrip()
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
    outer = f"SELECT * FROM (\n{spec.sql.rstrip()}\n) _probe"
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
                response_model=api.result_model,
                tags=[s.group],
                operation_id=s.name,
                summary=s.summary,
                description=s.description,
                responses={**ERROR_RESPONSES, **(EXPORT_RESPONSES if s.delivery_mode != "sync" else {})},
                openapi_extra={
                    "x-owner": s.owner,
                    "x-classification": s.tags,
                    "x-timeout-sec": s.timeout_sec,
                    "x-max-date-range-days": s.max_date_range_days,
                    "x-stability": s.stability,
                    "x-delivery": s.delivery_mode,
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
    tasks = [asyncio.create_task(_sweep_pools_forever()),
             asyncio.create_task(metrics.sample_forever(budget, pool_status))]
    if API_RELOAD_INTERVAL_SEC > 0:
        tasks.append(asyncio.create_task(_watch_api_dir(app)))
    yield
    for task in tasks:
        task.cancel()
    await xp.close()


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


@app.get("/jobs/{job_id}", response_model=ExportJob, tags=["exports"], include_in_schema=xp.ENABLED, operation_id="get_export_job",
         summary="Status and files of an export job (disposition=export)", responses=ERROR_RESPONSES)
async def get_job(job_id: str, request: Request, wait_timeout: Annotated[int, Query(ge=0, le=xp.WAIT_MAX_SEC)] = 0):
    job = await _my_job(request, job_id)
    if wait_timeout and job["status"] not in xp.TERMINAL:
        job = await xp.wait_done(job_id, wait_timeout) or job
    code = xp.http_status(job)
    return JSONResponse(xp.view(job, public_base(request)), status_code=code,
                        headers={"Retry-After": "2"} if code == 202 else {})


@app.post("/jobs/{job_id}/cancel", response_model=ExportJob, tags=["exports"], include_in_schema=xp.ENABLED, operation_id="cancel_export_job",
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


@app.get("/jobs/{job_id}/files/{index}", tags=["exports"], include_in_schema=xp.ENABLED, operation_id="get_export_file",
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


@app.get("/metrics", include_in_schema=False)
async def prometheus_metrics(request: Request) -> Response:
    """Prometheus gọi thẳng vào pod. Đi qua netserve / ingress (luôn ghi X-Real-IP) thì coi như không có: tên API, tải
    và lỗi không phải thứ cho bên ngoài xem."""
    if "x-real-ip" in request.headers or "x-forwarded-for" in request.headers:
        return JSONResponse(status_code=404, content={"detail": "Not Found"})
    queue = None
    if xp.ENABLED:
        try:
            queue = await xp.queue_state()
        except xp.ExportError as e:   # vẫn trả các số đo khác
            log.warning("Không đọc được hàng đợi export: %s", e)
    return Response(await run_in_threadpool(metrics.render, queue), headers={"Content-Type": metrics.CONTENT_TYPE})


@app.get("/ready", include_in_schema=False)
async def ready() -> dict:
    await run_in_threadpool(db.query, "SELECT 1", (), 5)
    return {"status": "ready"}


RESPONSE_HEADERS = {
    "X-Row-Count": "Rows in this response",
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
                 "429": "Approved rate on this API exceeded (RATE_LIMITED), or too many of your requests are in "
                        "progress at once (TOO_MANY_CONCURRENT); see Retry-After"}
        for path_item in schema.get("paths", {}).values():
            for op in path_item.values():
                for code, desc in extra.items():
                    op.setdefault("responses", {})[code] = {
                        "description": desc,
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ErrorResponse"}}}}
    app.openapi_schema = schema
    return schema


app.openapi = _openapi
