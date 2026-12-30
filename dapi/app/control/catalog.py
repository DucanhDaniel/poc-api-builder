"""Danh mục API cho mọi người dùng SSA (21/12/2026).

Ai đăng nhập cũng thấy mọi API đang đăng có visible = true, kể cả khi không có quyền trên bảng phía sau: request
(tham số, kiểu, ràng buộc), response (cột, kiểu, mô tả), ví dụ, OpenAPI của đúng API đó, và các bảng API đọc kèm mô tả
+ cấu trúc. Chỉ lộ mô tả và cấu trúc, KHÔNG bao giờ lộ dữ liệu: ví dụ response sinh từ `example` trong metadata (hoặc
theo kiểu), không chạy SQL. Mô tả bảng/cột: production lấy từ OpenMetadata, PoC đọc catalog_metadata.yaml.
"""

import datetime as dt
import json
import logging
import re
import time
from types import SimpleNamespace
from typing import Any, Optional

import yaml
from fastapi import APIRouter, Depends, HTTPException

from app import apitools as tools
from app import export as xp
from app import main as core

from . import db
from . import settings as S
from .auth import User, require
from .rt import http

log = logging.getLogger("dapi.catalog")
router = APIRouter(prefix="/portal/api/catalog", tags=["catalog"])

# --------------------------------------------------------------------------- metadata (thay OpenMetadata)

_meta: dict[str, Any] = {"mtime": None, "tables": {}}


def metadata() -> dict[str, dict]:
    """{obj: {...}} đọc lại khi file đổi."""
    try:
        mtime = S.CATALOG_METADATA.stat().st_mtime
    except OSError:
        return {}
    if mtime != _meta["mtime"]:
        try:
            raw = yaml.safe_load(S.CATALOG_METADATA.read_text(encoding="utf-8")) or {}
            _meta["tables"] = {k.lower(): v for k, v in (raw.get("tables") or {}).items()}
            _meta["mtime"] = mtime
        except (OSError, yaml.YAMLError) as e:
            log.error("Không đọc được %s: %s", S.CATALOG_METADATA, e)
    return _meta["tables"]


def table_info(obj: str, kind: str = "TABLE") -> dict:
    m = metadata().get(obj.lower())
    if not m:
        return {"obj": obj, "kind": kind, "documented": False, "description": None, "owner": None, "tier": None,
                "tags": [], "columns": []}
    return {"obj": obj, "kind": kind, "documented": True, "description": (m.get("description") or "").strip() or None,
            "owner": m.get("owner"), "tier": m.get("tier"), "tags": m.get("tags") or [],
            "columns": [{"name": c["name"], "type": c.get("dataType"), "description": c.get("description"),
                         "example": c.get("example")} for c in m.get("columns") or []]}


def _column_doc(tables: list[dict]) -> dict[str, dict]:
    """Tên cột -> mô tả + ví dụ, lấy từ các bảng API đọc (cột response trùng tên cột bảng). Bảng đầu tiên thắng."""
    out: dict[str, dict] = {}
    for t in tables:
        for c in t["columns"]:
            out.setdefault(c["name"].lower(), c)
    return out


# --------------------------------------------------------------------------- kiểu, ví dụ

_OA_TYPE = {"str": ("string", None), "int": ("integer", "int64"), "float": ("number", "double"),
            "decimal": ("string", "decimal"), "bool": ("boolean", None), "date": ("string", "date"),
            "datetime": ("string", "date-time")}
_SAMPLE = {"str": "string", "int": 0, "float": 0.0, "decimal": "0.00", "bool": True,
           "date": "2026-07-23", "datetime": "2026-07-23T08:00:00"}


def _oa(t: str) -> dict:
    typ, fmt = _OA_TYPE.get(t, ("string", None))
    return {"type": typ, **({"format": fmt} if fmt else {})}


def _example_value(t: str, doc: Optional[dict]) -> Any:
    v = (doc or {}).get("example")
    if v is None:
        return _SAMPLE.get(t, "string")
    if t == "int":
        try:
            return int(v)
        except (TypeError, ValueError):
            return 0
    if t in ("float",):
        try:
            return float(v)
        except (TypeError, ValueError):
            return 0.0
    if isinstance(v, (dt.date, dt.datetime)):
        return v.isoformat()
    return v


def _param_example(name: str, p: dict, test: dict) -> Any:
    if name in test and test[name] not in (None, ""):
        return test[name]
    if p.get("default") is not None:
        return p["default"]
    v = _SAMPLE.get(p.get("type", "str"))
    if isinstance(v, (int, float)) and not isinstance(v, bool):   # ví dụ phải hợp lệ với ràng buộc ge / le
        if p.get("ge") is not None and v < p["ge"]:
            v = p["ge"]
        if p.get("le") is not None and v > p["le"]:
            v = p["le"]
    return v


# --------------------------------------------------------------------------- mô tả bắt buộc khi hiện trong danh mục

MIN_DESCRIPTION = 30


def _norm(s: str) -> str:
    return re.sub(r"[\s_\-]+", "", (s or "").lower())


def catalog_problem(name: str, spec: dict) -> Optional[str]:
    """API hiện trong danh mục phải có tiêu đề (khác tên kỹ thuật) và mô tả đủ để người dùng hiểu mà không cần SQL.
    None = đạt."""
    summary, desc = (spec.get("summary") or "").strip(), (spec.get("description") or "").strip()
    probs = []
    if len(summary) < 5 or _norm(summary) == _norm(name):
        probs.append("a summary (title) that is not just the API name")
    if len(desc) < MIN_DESCRIPTION or _norm(desc) in (_norm(name), _norm(summary)):
        probs.append(f"a description of at least {MIN_DESCRIPTION} characters: what the data is, how it is filtered, "
                     "what one row means")
    return ("To show this API in the catalog, add " + " and ".join(probs) + ".") if probs else None


# --------------------------------------------------------------------------- "API này làm gì", sinh từ SQL

_OPS = {"EQ": "=", "NEQ": "≠", "GT": ">", "GTE": "≥", "LT": "<", "LTE": "≤", "Like": "matches", "ILike": "matches"}
_PREFIX = "__p_"


def explain(spec: dict) -> Optional[dict]:
    """Tóm tắt logic của SQL cho người dùng danh mục: lọc theo tham số nào, mỗi dòng là gì, cột tính thế nào, sắp xếp.
    KHÔNG lộ SQL hay giá trị viết cứng: literal thay bằng "?", điều kiện cố định chỉ đếm số lượng. None nếu không
    phân tích được."""
    import sqlglot
    from sqlglot import exp

    sql = spec.get("sql") or ""
    params = list((spec.get("params") or {}))
    parts = core._SQL_LITERAL.split(sql)
    masked = "".join(p if i % 2 else core._NAMED_PARAM.sub(lambda m: _PREFIX + m.group(1), p)
                     for i, p in enumerate(parts))
    try:
        tree = sqlglot.parse_one(masked, read="starrocks")
    except Exception:  # noqa: BLE001 - chỉ là phần giải thích
        return None

    def pname(e) -> Optional[str]:
        return e.name[len(_PREFIX):] if isinstance(e, exp.Column) and e.name.startswith(_PREFIX) else None

    def params_in(e) -> list[str]:
        return [n for c in e.find_all(exp.Column) if (n := pname(c))]

    def render(e) -> str:
        e = e.copy().transform(lambda n: exp.Placeholder() if isinstance(n, exp.Literal) else n)
        e = e.transform(lambda n: exp.column(n.name) if isinstance(n, exp.Column) and n.table else n)
        s = e.sql(dialect="starrocks")
        return s if len(s) <= 120 else s[:117] + "…"

    def side(e) -> str:
        n = pname(e)
        return f"`{n}`" if n else render(e)

    def conjuncts(e):
        e = e.unnest() if isinstance(e, exp.Paren) else e
        if isinstance(e, exp.And):
            yield from conjuncts(e.left)
            yield from conjuncts(e.right)
        else:
            yield e

    def describe_cond(c) -> Optional[str]:
        c = c.unnest() if isinstance(c, exp.Paren) else c
        if isinstance(c, exp.Or):                      # (:p IS NULL OR cond) -> cond, khi có truyền p
            l, r = (x.unnest() if isinstance(x, exp.Paren) else x for x in (c.left, c.right))
            for a, b in ((l, r), (r, l)):
                if isinstance(a, exp.Is) and pname(a.this) and isinstance(a.expression, exp.Null):
                    inner = describe_cond(b)
                    return f"{inner} (only when `{pname(a.this)}` is given)" if inner else None
            return None
        if isinstance(c, exp.Between):
            return f"{side(c.this)} between {side(c.args['low'])} and {side(c.args['high'])}"
        if isinstance(c, exp.In):
            vals = c.expressions
            return f"{side(c.this)} in " + (", ".join(side(v) for v in vals) if vals else "a list")
        op = _OPS.get(type(c).__name__)
        if op:
            return f"{side(c.left)} {op} {side(c.right)}"
        return None

    filters, fixed, used = [], 0, set()
    for w in [x for x in tree.find_all(exp.Where, exp.Having)]:
        for c in conjuncts(w.this):
            ps = params_in(c)
            if not ps:
                fixed += 1
                continue
            used |= set(ps)
            filters.append(describe_cond(c) or f"a condition on {', '.join(f'`{p}`' for p in ps)}")

    top = tree.find(exp.Select)
    grain, computed, order, distinct = [], [], [], False
    if top is not None:
        distinct = bool(top.args.get("distinct"))
        grain = [render(g) for g in (top.args.get("group") or exp.Group()).expressions]
        for e in top.expressions:
            if e.find(exp.AggFunc) is not None:
                inner = e.this if isinstance(e, exp.Alias) else e
                computed.append({"column": e.alias_or_name, "formula": render(inner)})
        o = top.args.get("order")
        if o is not None:
            order = [render(x.this) + (" (descending)" if x.args.get("desc") else "") for x in o.expressions]
    joins = sum(1 for _ in tree.find_all(exp.Join))
    other = [p for p in params if p not in used]
    notes = []
    if spec.get("date_range") and spec.get("max_date_range_days"):
        a, b = spec["date_range"]
        notes.append(f"`{a}` to `{b}` may span at most {spec['max_date_range_days']} days")
    if joins:
        notes.append(f"Joins {joins + 1} tables")
    return {"filters": filters, "fixed_conditions": fixed, "grain": grain, "distinct": distinct,
            "computed": computed, "order": order, "other_params": other, "notes": notes}


def describe(spec: dict, tables: list[dict], test_params: dict) -> dict:
    """Request / response / ví dụ của một API, theo spec đã đăng."""
    docs = _column_doc(tables)
    params = []
    for n, p in (spec.get("params") or {}).items():
        t = p.get("type", "str")
        params.append({
            "name": n, "in": "query", "required": bool(p.get("required")), **_oa(t), "dapi_type": t,
            "description": p.get("description") or (docs.get(n.lower()) or {}).get("description"),
            "default": p.get("default"), "minimum": p.get("ge"), "maximum": p.get("le"),
            "max_length": p.get("max_length"),
            "note": "Send YYYY-MM-DD; stored as a yyyymmdd number" if p.get("format") == "yyyymmdd" else None,
            "example": _param_example(n, p, test_params)})
    columns = [{"name": c, **_oa(t), "dapi_type": t,
                "description": (docs.get(c.lower()) or {}).get("description"),
                "example": _example_value(t, docs.get(c.lower()))} for c, t in (spec.get("response") or {}).items()]
    row = {c["name"]: c["example"] for c in columns}
    sent = {p["name"]: p["example"] for p in sorted(params, key=lambda p: (not p["required"], p["name"]))
            if p["example"] is not None and (p["required"] or p["name"] in test_params)}
    query = "&".join(f"{k}={v}" for k, v in sent.items())
    url = f"{S.PUBLIC_API_URL}{spec['path']}" + (f"?{query}" if query else "")
    mode = tools.delivery_mode(spec)
    rules = {"sync": ["Returns JSON only; file export is not offered"] if xp.ENABLED else [],
             "async": ["Returns files only: disposition=export is required"]}.get(mode, [])
    if spec.get("date_range") and spec.get("max_date_range_days"):
        a, b = spec["date_range"]
        rules.append(f"{a} to {b} spans at most {spec['max_date_range_days']} days")
    if mode != "async" and core.RESPONSE_MAX_BYTES:
        rules.append(f"The whole result comes in one response of at most {core.RESPONSE_MAX_BYTES / 1048576:g} MB. A larger "
                     "result gets 422 RESULT_TOO_LARGE and no rows: narrow the parameters"
                     + (" or use disposition=export" if xp.ENABLED and mode == "both" else ""))
    if spec.get("cache_ttl_sec"):
        rules.append(f"Results are cached for {spec['cache_ttl_sec']} s")
    if mode != "async":
        rules.append(f"Times out after {spec.get('timeout_sec', 60)} s")
    return {
        "delivery": mode,
        "limits": {"timeout_sec": spec.get("timeout_sec", 60), "max_response_mb": core.RESPONSE_MAX_BYTES / 1048576 or None,
                   "max_date_range_days": spec.get("max_date_range_days"), "cache_ttl_sec": spec.get("cache_ttl_sec", 0)},
        "params": params,
        "response": {"columns": columns, "envelope": ["items"]},
        "example": {
            "request": url,
            "curl": ("curl --cacert ca.crt -H \"Authorization: Bearer $TOKEN\" \\\n  \"" + url + "\""),
            "token": (f"curl --cacert ca.crt -s {S.PUBLIC_API_URL}/oauth/token \\\n"
                      "  -d grant_type=client_credentials -d client_id=$CLIENT_ID -d client_secret=$CLIENT_SECRET"),
            "python": _python_example(f"{S.PUBLIC_API_URL}{spec['path']}", sent, spec.get("timeout_sec", 60)),
            "response": {"items": [row]},
        },
        "errors": _errors(spec, params, sent, mode) if mode != "async" else [],
        "rules": rules,
        "export": _export_doc(url) if xp.ENABLED and mode != "sync" else None,
    }


def _python_example(url: str, sent: dict, timeout_sec: int) -> str:
    args = "".join(f"        {json.dumps(k)}: {json.dumps(str(v), ensure_ascii=False)},\n" for k, v in sent.items())
    return ("import requests\n\nr = requests.get(\n" f"    {json.dumps(url)},\n"
            + (f"    params={{\n{args}    }},\n" if args else "")
            + '    headers={"Authorization": f"Bearer {token}"},\n'
            + f'    verify="ca.crt",\n    timeout={timeout_sec + 5},\n)\n' + 'r.raise_for_status()\nrows = r.json()["items"]')


def _errors(spec: dict, params: list[dict], sent: dict, mode: str) -> list[dict]:
    """Lỗi bên gọi hay gặp, kèm body đúng như guard.py / main.py trả về (đổi thông báo ở đó thì sửa cả ở đây)."""
    name, need = spec["name"], next((p["name"] for p in sorted(params, key=lambda p: p["name"]) if p["required"]), None)
    detail = ({"type": "missing", "loc": ["query", need], "msg": "Field required",
               "input": {k: str(v) for k, v in sent.items() if k != need}} if need else
              {"type": "extra_forbidden", "loc": ["query", "abc"], "msg": "Extra inputs are not permitted", "input": "1"})
    rows = [
        (400, "INVALID_PARAMS", "A parameter is missing, unknown or out of range. See details.",
         {"message": "Invalid parameters", "details": [detail]}),
        (401, "TOKEN_EXPIRED", "The token is missing, wrong or expired. Get a new one.",
         {"message": "Token expired", "hint": "Request a new token from the token endpoint"}),
        (403, "API_NOT_GRANTED", "You have no access to this API, or you call from a server that is not allowed.",
         {"message": f"You have not been granted access to {name}",
          "hint": "Request access in SSA (API catalog > Request access)"}),
        (429, "RATE_LIMITED", "Too many calls. Wait the number of seconds in the Retry-After header.",
         {"message": f"Rate limit of 60 requests per minute on {name} exceeded",
          "hint": "Slow down and retry after Retry-After seconds"}),
        (504, "QUERY_TIMEOUT", "The query took too long. Ask for less data.",
         {"message": f"Query exceeded {spec.get('timeout_sec', 60)}s", "hint": "Narrow the date range or add filters"}),
    ]
    if core.RESPONSE_MAX_BYTES:
        big = core._too_large(SimpleNamespace(delivery_mode=mode)).body
        rows.insert(3, (422, big.code, "The result is too large and no rows are returned. Ask for less data per call.",
                        {"message": big.message, "hint": big.hint}))
    return [{"status": s, "code": c, "meaning": m, "body": {"error": {"code": c, **b}}} for s, c, m, b in rows]


def _export_doc(url: str) -> dict:
    """Cách lấy kết quả lớn: disposition=export (job chạy nền, kết quả là file), như Databricks EXTERNAL_LINKS."""
    sep = "&" if "?" in url else "?"
    return {
        "params": [
            {"name": "disposition", "type": "string", "dapi_type": "str", "default": "inline", "required": False,
             "description": "inline: rows in the response. export: the result is written to files", "example": "export"},
            {"name": "format", "type": "string", "dapi_type": "str", "default": "parquet", "required": False,
             "description": "File format for export: parquet or csv", "example": "parquet"},
            {"name": "wait_timeout", "type": "integer", "dapi_type": "int", "default": xp.WAIT_DEFAULT_SEC,
             "required": False, "minimum": 0, "maximum": xp.WAIT_MAX_SEC,
             "description": "Seconds to wait for the export before answering: 200 with the files if it finished, "
                            "otherwise 202 with status_url", "example": None},
        ],
        "curl": ("curl --cacert ca.crt -H \"Authorization: Bearer $TOKEN\" \\\n  \"" + url + sep
                 + "disposition=export&format=parquet\""),
        "poll": ("curl --cacert ca.crt -H \"Authorization: Bearer $TOKEN\" \\\n  \""
                 + S.PUBLIC_API_URL + "/jobs/$JOB_ID?wait_timeout=30\""),
        "download": ("curl --cacert ca.crt -H \"Authorization: Bearer $TOKEN\" -OJ \\\n  \""
                     + S.PUBLIC_API_URL + "/jobs/$JOB_ID/files/0\""),
        "cancel": ("curl --cacert ca.crt -X POST -H \"Authorization: Bearer $TOKEN\" \\\n  \""
                   + S.PUBLIC_API_URL + "/jobs/$JOB_ID/cancel\""),
        "ttl_hours": xp.RESULT_TTL_SEC // 3600, "max_active": xp.MAX_ACTIVE_PER_USER,
    }


# --------------------------------------------------------------------------- OpenAPI của Data API

_oa_cache: dict[str, Any] = {"at": 0.0, "spec": None}


async def data_api_openapi() -> Optional[dict]:
    if _oa_cache["spec"] is not None and time.monotonic() - _oa_cache["at"] < 30:
        return _oa_cache["spec"]
    try:
        r = await http.get(f"{S.DATA_API_URL}/openapi.json", timeout=5)
        r.raise_for_status()
        _oa_cache.update(at=time.monotonic(), spec=r.json())
    except Exception as e:  # noqa: BLE001 - danh mục vẫn hiện được, chỉ thiếu đoạn OpenAPI
        log.warning("Không lấy được OpenAPI của Data API: %s", e)
    return _oa_cache["spec"]


def openapi_for(spec_all: dict, paths: set[str], title: str) -> dict:
    out = {k: v for k, v in spec_all.items() if k != "paths"}
    out["paths"] = {p: v for p, v in spec_all.get("paths", {}).items() if p in paths}
    out["servers"] = [{"url": S.PUBLIC_API_URL}]
    out["info"] = {**spec_all.get("info", {}), "title": title}
    return out


# --------------------------------------------------------------------------- truy vấn


async def visible_apis(name: Optional[str] = None) -> list[dict]:
    return await db.fetch(
        "SELECT a.name, a.path, a.grp, a.summary, a.updated_at, v.version, v.spec, v.published_at, "
        "v.test_params FROM api a JOIN api_version v ON v.api_name = a.name AND v.version = a.published_version "
        "WHERE a.status = 'published' AND a.visible AND (%s::text IS NULL OR a.name = %s) ORDER BY a.grp, a.name",
        name, name)


async def objects_of(names: list[str]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {n: [] for n in names}
    for r in await db.fetch("SELECT api_name, obj, kind FROM api_access WHERE api_name = ANY(%s) ORDER BY obj", names):
        out[r["api_name"]].append({"obj": r["obj"], "kind": r["kind"]})
    return out


async def my_state(username: str) -> tuple[dict[str, dict], dict[str, int]]:
    grants = {r["api_name"]: r for r in await db.fetch(
        "SELECT api_name, rate_per_min, ip_allow, granted_at FROM user_grant WHERE username = %s", username)}
    pending = {r["api_name"]: r["request_id"] for r in await db.fetch(
        "SELECT i.api_name, i.request_id FROM access_request_item i JOIN access_request r ON r.id = i.request_id "
        "WHERE r.requester = %s AND r.status = 'pending' AND i.status = 'pending' AND i.api_name IS NOT NULL",
        username)}
    return grants, pending


@router.get("")
async def list_catalog(user: User = Depends(require("catalog.read"))) -> dict:
    rows = await visible_apis()
    objs = await objects_of([r["name"] for r in rows])
    grants, pending = await my_state(user.username)
    items = []
    for r in rows:
        sp = r["spec"]
        tables = [table_info(o["obj"], o["kind"]) for o in objs[r["name"]]]
        items.append({
            "name": r["name"], "path": sp["path"], "group": sp.get("group"), "summary": sp.get("summary"),
            "description": sp.get("description"), "tags": sp.get("tags") or [], "stability": sp.get("stability", "stable"),
            "version": r["version"], "published_at": r["published_at"],
            "params": [n for n in (sp.get("params") or {})], "columns": list((sp.get("response") or {})),
            "tables": [{"obj": t["obj"], "description": t["description"], "tags": t["tags"]} for t in tables],
            "access": "granted" if r["name"] in grants else ("pending" if r["name"] in pending else None),
            "pending_request": pending.get(r["name"]),
        })
    return {"items": items, "base_url": S.PUBLIC_API_URL, "token_url": f"{S.PUBLIC_API_URL}/oauth/token",
            "ca_url": S.CA_URL}


@router.get("/tables")
async def list_tables(user: User = Depends(require("catalog.read"))) -> dict:
    """Bảng có mô tả (để chọn khi xin API mới) và bảng các API đang đọc."""
    seen = {r["obj"]: r["kind"] for r in await db.fetch(
        "SELECT DISTINCT x.obj, x.kind FROM api_access x JOIN api a ON a.name = x.api_name "
        "WHERE a.status = 'published' AND a.visible")}
    names = sorted(set(metadata()) | set(seen))
    return {"items": [table_info(o, seen.get(o, "TABLE")) for o in names]}


@router.get("/openapi.json")
async def catalog_openapi(apis: str = "", mine: bool = False, user: User = Depends(require("catalog.read"))) -> dict:
    """OpenAPI của các API trong danh mục (apis=a,b) hoặc của các API đã được duyệt cho mình (mine=true)."""
    rows = await visible_apis()
    if mine:
        grants, _ = await my_state(user.username)
        rows = [r for r in rows if r["name"] in grants]
    if apis.strip():
        want = {a.strip() for a in apis.split(",") if a.strip()}
        rows = [r for r in rows if r["name"] in want]
    spec_all = await data_api_openapi()
    if spec_all is None:
        raise HTTPException(503, "Data API is unreachable; OpenAPI is not available right now")
    return openapi_for(spec_all, {r["spec"]["path"] for r in rows},
                       f"Data API — {user.username}" if mine else "Data API catalog")


@router.get("/{name}")
async def get_catalog_api(name: str, user: User = Depends(require("catalog.read"))) -> dict:
    rows = await visible_apis(name)
    if not rows:
        raise HTTPException(404, "API not found in the catalog")
    r = rows[0]
    sp = r["spec"]
    objs = (await objects_of([name]))[name]
    tables = [table_info(o["obj"], o["kind"]) for o in objs]
    grants, pending = await my_state(user.username)
    spec_all = await data_api_openapi()
    operation = (spec_all or {}).get("paths", {}).get(sp["path"])
    return {
        "name": name, "path": sp["path"], "method": "GET", "group": sp.get("group"), "summary": sp.get("summary"),
        "description": sp.get("description"), "tags": sp.get("tags") or [], "stability": sp.get("stability", "stable"),
        "sunset": sp.get("sunset"), "owner": sp.get("owner"),
        "version": r["version"], "published_at": r["published_at"],
        **describe(sp, tables, r["test_params"] or {}),
        "how_it_works": explain(sp),
        "tables": tables,
        "openapi": {"path": sp["path"], "operation": operation} if operation else None,
        "base_url": S.PUBLIC_API_URL, "token_url": f"{S.PUBLIC_API_URL}/oauth/token", "ca_url": S.CA_URL,
        "my_grant": grants.get(name), "pending_request": pending.get(name),
    }
