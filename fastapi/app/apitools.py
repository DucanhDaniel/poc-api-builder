"""Công cụ dùng chung cho trang quản trị (app.admin) và control plane (app.control): chuẩn hoá spec từ form,
render YAML, kiểm như Data API sẽ kiểm khi nạp, phân tích SQL (tham số + kiểu cột), chạy thử.

Mọi bước kiểm dùng lại đúng code của Data API (ApiSpec, load_apis, probe_sql, execute), nên API tạo từ giao diện
và API viết tay qua PR là một: cùng file YAML, cùng luật, cùng hành vi.
"""

import datetime as dt
import json
import os
import re
from pathlib import Path
from typing import Any, Optional

os.environ.setdefault("API_STARTUP_LOAD", "false")  # chỉ dùng lại bộ kiểm, không tự phục vụ API

import yaml  # noqa: E402
from fastapi import Request  # noqa: E402
from mysql.connector.constants import FieldType  # noqa: E402
from pydantic import ValidationError  # noqa: E402

from app import main as core  # noqa: E402

API_DIR = core.API_DIR

FIELD_ORDER = ["name", "path", "group", "owner", "tags", "summary", "description", "timeout_sec", "default_limit",
               "max_limit", "date_range", "max_date_range_days", "cache_ttl_sec", "pagination", "stability", "sunset", "params",
               "response", "sql"]
_CAST = {"int": int, "float": float, "decimal": float, "bool": lambda v: str(v).lower() in ("1", "true", "yes")}


class _Dumper(yaml.SafeDumper):
    pass


def _str_representer(dumper: yaml.SafeDumper, s: str):
    return dumper.represent_scalar("tag:yaml.org,2002:str", s, style="|" if "\n" in s else None)


_Dumper.add_representer(str, _str_representer)


def _empty(v: Any) -> bool:
    return v is None or v == "" or v == [] or v == {}


def clean_spec(raw: dict) -> dict:
    """Chuẩn hoá dữ liệu form: bỏ trường rỗng, ép kiểu số, SQL không có khoảng trắng cuối dòng."""
    spec = {k: v for k, v in raw.items() if not _empty(v)}
    params = {}
    for name, p in (raw.get("params") or {}).items():
        p = {k: v for k, v in p.items() if not _empty(v) and not (k == "required" and v is False)}
        cast = _CAST.get(p.get("type"))
        if "default" in p and cast:
            p["default"] = cast(p["default"])
        for k in ("ge", "le"):
            if k in p:
                p[k] = float(p[k]) if "." in str(p[k]) else int(p[k])
        if "max_length" in p:
            p["max_length"] = int(p["max_length"])
        params[name] = p
    if params:
        spec["params"] = params
    if pag := raw.get("pagination"):
        if pag.get("key"):
            initial = pag.get("initial")
            initial = 0 if _empty(initial) else initial
            if isinstance(initial, str) and initial.lstrip("-").isdigit():
                initial = int(initial)
            spec["pagination"] = {"key": pag["key"], "initial": initial}
        else:
            spec.pop("pagination", None)
    for k in ("timeout_sec", "default_limit", "max_limit", "max_date_range_days", "cache_ttl_sec"):
        if k in spec:
            spec[k] = int(spec[k])
    if "sql" in spec:
        spec["sql"] = "\n".join(line.rstrip() for line in str(spec["sql"]).strip().splitlines()) + "\n"
    return {k: spec[k] for k in FIELD_ORDER if k in spec}


def render_yaml(spec: dict, author: str, note: str = "") -> str:
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    header = f"# Tạo/sửa qua trang quản trị: {author}, {now}\n"
    if note:
        header += "".join(f"# Ghi chú: {line}\n" for line in note.strip().splitlines())
    return header + yaml.dump(spec, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=120)


def yaml_files(directory: Path) -> dict[str, str]:
    return core.read_api_dir(directory) if directory.exists() else {}


def file_of(directory: Path, name: str) -> Optional[str]:
    """Tên file đang chứa API `name` (file viết tay có thể không trùng tên API)."""
    for fname, text in yaml_files(directory).items():
        try:
            if (yaml.safe_load(text) or {}).get("name") == name:
                return fname
        except yaml.YAMLError:
            continue
    return None


def err(stage: str, message: str) -> dict:
    return {"ok": False, "stage": stage, "error": message}


def check_spec(raw: dict, author: str = "admin", probe: bool = True, note: str = "") -> dict:
    """Kiểm như Data API sẽ kiểm khi nạp: cấu trúc, trùng name/path với các API khác, chạy thử SQL."""
    spec = clean_spec(raw)
    try:
        model = core.ApiSpec.model_validate(spec)
    except ValidationError as e:
        return err("spec", "; ".join(f"{'.'.join(map(str, x['loc'])) or 'spec'}: {x['msg']}" for x in e.errors()))
    fname = file_of(API_DIR, model.name) or f"{model.name}.yaml"
    text = render_yaml(spec, author, note)
    files = {**yaml_files(API_DIR), fname: text}
    try:
        core.load_apis(dict(sorted(files.items())))
    except core.ApiDefinitionError as e:
        return err("conflict", str(e))
    if probe:
        try:
            core.probe_sql(core.build_api(model))
        except core.ApiDefinitionError as e:
            return err("sql", str(e))
        except core.ApiError as e:
            return err("starrocks", f"{e.body.code}: {e.body.message}")
    return {"ok": True, "file": fname, "yaml": text, "spec": spec}


def sql_type(code: int) -> str:
    name = FieldType.get_info(code) or ""
    if name in ("TINY", "SHORT", "LONG", "LONGLONG", "INT24", "YEAR", "BIT"):
        return "int"
    if name in ("DECIMAL", "NEWDECIMAL"):
        return "decimal"
    if name in ("FLOAT", "DOUBLE"):
        return "float"
    if name in ("DATE", "NEWDATE"):
        return "date"
    if name in ("DATETIME", "TIMESTAMP"):
        return "datetime"
    return "str"


def guess_param_type(name: str) -> str:
    n = name.lower()
    if "date" in n or n in ("from", "to", "day"):
        return "date"
    if "time" in n:
        return "datetime"
    if n.startswith(("min_", "max_", "num_", "top_")) or n.endswith(("_id", "_count", "_days", "_limit")):
        return "int"
    return "str"


def analyze_sql(sql: str, param_types: dict[str, str] | None = None) -> dict:
    """Đọc SQL: tìm tham số :ten (đoán kiểu), chạy thử LIMIT 0 để lấy tên + kiểu cột trả về. Gọi trong threadpool."""
    param_types = param_types or {}
    sql = sql.strip()
    if not core._SELECT_RE.match(sql) or ";" in sql:
        return err("sql", "Chỉ nhận một câu SELECT (hoặc WITH ... SELECT), không có ';'")
    inner = sql.replace(core.SNAPSHOT_PLACEHOLDER, "")
    names = list(dict.fromkeys(core.compile_sql(inner, True)[1]))
    params = [{"name": n, "type": param_types.get(n) or guess_param_type(n)}
              for n in names if n != core.KEYSET_PARAM]
    bind = {p["name"]: core._PROBE_SAMPLE.get(p["type"], "") for p in params}
    bind[core.KEYSET_PARAM] = 0
    probe_sql, order = core.compile_sql(f"SELECT * FROM (\n{inner}\n) _probe LIMIT 0", core.USE_PREPARED)
    try:
        cols = core.db.describe(probe_sql, tuple(bind[n] for n in order), 30)
    except core.ApiError as e:
        return err("sql", f"{e.__cause__ or e.body.message}")
    return {"ok": True, "params": params, "columns": [{"name": c, "type": sql_type(t)} for c, t in cols],
            "uses_keyset": core.KEYSET_PARAM in names, "uses_snapshot": core.SNAPSHOT_PLACEHOLDER in sql}


async def preview(raw_spec: dict, params: dict[str, Any]) -> dict:
    """Chạy đúng đường xử lý của Data API (kiểm tham số, khoảng ngày, LIMIT, keyset), không cache."""
    spec = clean_spec(raw_spec)
    try:
        model = core.ApiSpec.model_validate({**spec, "cache_ttl_sec": 0})
    except ValidationError as e:
        return {"status": 400, "body": {"error": {"code": "INVALID_SPEC", "message": str(e)}}}
    api = core.build_api(model)
    try:
        q = api.query_model.model_validate({k: v for k, v in params.items() if v not in ("", None)})
    except ValidationError as e:
        return {"status": 400, "body": {"error": {"code": "INVALID_PARAMS", "message": "Tham số không hợp lệ",
                                                  "details": json.loads(e.json(include_url=False))}}}
    request = Request({"type": "http", "method": "GET", "path": model.path, "headers": [], "query_string": b""})
    try:
        resp = await core.execute(api, q, request)
    except core.ApiError as e:
        detail = e.body.model_dump(exclude_none=True)
        if e.__cause__ is not None:
            detail["cause"] = str(e.__cause__)  # chỉ hiện ở giao diện quản trị, Data API không trả chi tiết này
        return {"status": e.status, "body": {"error": detail}}
    return {"status": 200, "body": json.loads(resp.body)}


# --------------------------------------------------------------------------- thay đổi gây vỡ (breaking change)


def breaking_changes(old: dict, new: dict) -> list[str]:
    """So hai spec, liệt kê thay đổi làm hỏng bên đang gọi (Fusio xử lý bằng cách ghim phiên bản âm thầm; ở đây
    nói rõ để người duyệt quyết định)."""
    out: list[str] = []
    if old.get("path") != new.get("path"):
        out.append(f"Đổi path {old.get('path')} -> {new.get('path')}: bên gọi path cũ nhận 404")
    old_resp, new_resp = old.get("response", {}), new.get("response", {})
    for col, t in old_resp.items():
        if col not in new_resp:
            out.append(f"Bỏ cột response '{col}'")
        elif new_resp[col] != t:
            out.append(f"Đổi kiểu cột response '{col}': {t} -> {new_resp[col]}")
    old_p, new_p = old.get("params", {}), new.get("params", {})
    for n, p in old_p.items():
        if n not in new_p:
            out.append(f"Bỏ tham số '{n}': bên gọi còn gửi sẽ nhận 400 (tham số lạ)")
        else:
            if new_p[n].get("type") != p.get("type"):
                out.append(f"Đổi kiểu tham số '{n}': {p.get('type')} -> {new_p[n].get('type')}")
            if new_p[n].get("required") and not p.get("required"):
                out.append(f"Tham số '{n}' chuyển thành bắt buộc")
    for n, p in new_p.items():
        if n not in old_p and p.get("required"):
            out.append(f"Thêm tham số bắt buộc '{n}'")
    if int(new.get("max_limit", 1000)) < int(old.get("max_limit", 1000)):
        out.append(f"Giảm max_limit {old.get('max_limit', 1000)} -> {new.get('max_limit', 1000)}")
    o_days, n_days = old.get("max_date_range_days"), new.get("max_date_range_days")
    if n_days and (not o_days or int(n_days) < int(o_days)):
        out.append(f"Siết khoảng ngày tối đa {o_days or 'không giới hạn'} -> {n_days} ngày")
    if (old.get("pagination") or {}).get("key") != (new.get("pagination") or {}).get("key") and old.get("pagination"):
        out.append("Đổi/bỏ phân trang keyset: next_cursor cũ không còn dùng được")
    return out


# --------------------------------------------------------------------------- test mẫu (học từ Fusio Test Runner)


async def run_sample(raw_spec: dict, params: dict[str, Any]) -> dict:
    """Gọi thật với tham số mẫu đã lưu: phải 200 và mọi dòng khớp schema response (execute đã kiểm từng dòng,
    lệch thì trả 500 SCHEMA_DRIFT)."""
    res = await preview(raw_spec, params)
    body = res.get("body") or {}
    if res["status"] != 200:
        err_ = body.get("error", {})
        return {"ok": False, "status": res["status"], "error": f"{err_.get('code')}: {err_.get('cause') or err_.get('message')}"}
    return {"ok": True, "status": 200, "rows": len(body.get("items", [])), "has_more": body.get("has_more")}


# --------------------------------------------------------------------------- danh mục bảng (học từ Fusio Connection/Database)

_IDENT = re.compile(r"^[A-Za-z_]\w*(\.[A-Za-z_]\w*){1,2}$")
CATALOG_SCHEMAS = [x.strip() for x in os.getenv("DAP_CATALOG_SCHEMAS", "api_views,iceberg_catalog.telecom").split(",")
                   if x.strip()]


def _plain_query(sql: str) -> list[tuple]:
    conn = core.db._get_pool().get_connection()
    try:
        cur = conn.cursor()
        try:
            cur.execute(sql)
            return cur.fetchall()
        finally:
            cur.close()
    finally:
        conn.close()


def catalog_tables() -> list[dict]:
    """Bảng/view mà api_reader đọc được, theo các schema cấu hình. Chạy trong threadpool."""
    out = []
    for schema in CATALOG_SCHEMAS:
        if not _IDENT.match(schema) and not re.match(r"^[A-Za-z_]\w*$", schema):
            continue
        try:
            rows = _plain_query(f"SHOW TABLES FROM {schema}")
            out.append({"schema": schema, "tables": sorted(_s(r[0]) for r in rows)})
        except Exception as e:  # noqa: BLE001 - quyền/catalog lỗi thì vẫn trả các schema khác
            out.append({"schema": schema, "tables": [], "error": str(e)[:200]})
    return out


def catalog_columns(table: str) -> list[dict]:
    if not _IDENT.match(table):
        raise ValueError("Tên bảng không hợp lệ")
    rows = _plain_query(f"DESC {table}")
    return [{"name": _s(r[0]), "type": _s(r[1])} for r in rows]


def _s(v: Any) -> str:
    return v.decode() if isinstance(v, (bytes, bytearray)) else str(v)
