"""Công cụ của portal (app.control): chuẩn hoá spec từ form,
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


def pagination_keys(pag: Optional[dict]) -> list[str]:
    """Cột khóa phân trang dạng danh sách: `key` trong spec là một tên cột hoặc danh sách tên cột."""
    key = (pag or {}).get("key")
    keys = [key] if isinstance(key, str) else list(key or [])
    return [k.strip() for k in keys if isinstance(k, str) and k.strip()]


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
        keys = pagination_keys(pag)
        if keys:
            out: dict[str, Any] = {"key": keys[0] if len(keys) == 1 else keys}
            # initial chỉ có nghĩa khi SQL tự lọc :_after; SQL không có :_after thì Data API tự bọc SQL để phân trang
            if core.KEYSET_PARAM in core.compile_sql(str(raw.get("sql") or ""))[1]:
                initial = pag.get("initial")
                initial = 0 if _empty(initial) else initial
                if isinstance(initial, str) and initial.lstrip("-").isdigit():
                    initial = int(initial)
                out["initial"] = initial
            spec["pagination"] = out
        else:
            spec.pop("pagination", None)
    for k in ("timeout_sec", "default_limit", "max_limit", "max_date_range_days", "cache_ttl_sec"):
        if k in spec:
            spec[k] = int(spec[k])
    spec.pop("resources", None)  # khóa đã bỏ (17/12), còn trong dữ liệu cũ: bỏ đi để spec qua được bước kiểm
    if "sql" in spec:
        spec["sql"] = "\n".join(line.rstrip() for line in str(spec["sql"]).strip().splitlines()) + "\n"
    return {k: spec[k] for k in FIELD_ORDER if k in spec}


def render_yaml(spec: dict, author: str, note: str = "") -> str:
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    header = f"# Edited in the admin portal by {author}, {now}\n"
    if note:
        header += "".join(f"# Note: {line}\n" for line in note.strip().splitlines())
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


def check_spec(raw: dict, author: str = "admin", probe: bool = True, note: str = "", sr=None) -> dict:
    """Kiểm như Data API sẽ kiểm khi nạp: cấu trúc, trùng name/path với các API khác, chạy thử SQL.
    sr: danh tính chạy thử (control plane: chính người đăng); mặc định pool của Data API."""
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
            core.probe_sql(core.build_api(model), sr)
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


# Chuỗi trong nháy và comment: thay bằng khoảng trắng (cùng độ dài) để tìm ký tự lạ nằm NGOÀI chúng
_SQL_QUOTED = re.compile(r"(--[^\n]*|/\*.*?\*/)|'(?:[^'\\]|\\.|'')*'|\"(?:[^\"\\]|\\.)*\"|`[^`]*`", re.S)


def explain_sql_error(sql: str, message: str, line_offset: int = 0) -> str:
    """Lỗi StarRocks dễ đọc hơn: trừ số dòng mà DAPI bọc thêm quanh SQL (subquery LIMIT 0...), và khi là lỗi cú pháp
    thì chỉ ra ký tự không phải ASCII nằm ngoài chuỗi/comment (thường do bộ gõ tiếng Việt: ] thành Ư, [ thành Ơ)."""
    if line_offset:
        message = re.sub(r"\bline (\d+)", lambda m: f"line {max(1, int(m.group(1)) - line_offset)}", message)
    if "syntax" not in message.lower():
        return message
    masked = _SQL_QUOTED.sub(lambda m: " " * len(m.group()), sql)
    for i, ch in enumerate(masked):
        if ord(ch) > 127 and not ch.isspace():
            line, col = sql.count("\n", 0, i) + 1, i - sql.rfind("\n", 0, i)
            return (f"{message}\nUnexpected character '{ch}' at line {line}, column {col}, outside any string or "
                    f"comment. It was probably typed by accident.")
    return message


def analyze_sql(sql: str, param_types: dict[str, str] | None = None, sr=None) -> dict:
    """Đọc SQL: tìm tham số :ten (đoán kiểu), chạy thử LIMIT 0 để lấy tên + kiểu cột trả về. Gọi trong threadpool."""
    param_types = param_types or {}
    sql = sql.strip()
    if not core._SELECT_RE.match(sql) or ";" in sql:
        return err("sql", "Only a single SELECT or WITH ... SELECT statement is allowed, without ';'")
    inner = sql
    names = list(dict.fromkeys(core.compile_sql(inner)[1]))
    params = [{"name": n, "type": param_types.get(n) or guess_param_type(n)}
              for n in names if n != core.KEYSET_PARAM]
    # "date:yyyymmdd": cột ngày lưu dạng số -> chạy thử với số 20000101
    bind = {p["name"]: (20000101 if p["type"] == "date:yyyymmdd" else core._PROBE_SAMPLE.get(p["type"], ""))
            for p in params}
    bind[core.KEYSET_PARAM] = 0
    probe_sql, order = core.compile_sql(f"SELECT * FROM (\n{inner}\n) _probe LIMIT 0")
    try:
        cols = (sr or core.db).describe(probe_sql, tuple(bind[n] for n in order), 30)
    except core.ApiError as e:
        return err("sql", explain_sql_error(sql, f"{e.__cause__ or e.body.message}", line_offset=1))
    names_out = [c for c, _ in cols]
    return {"ok": True, "params": params, "columns": [{"name": c, "type": sql_type(t)} for c, t in cols],
            "uses_keyset": core.KEYSET_PARAM in names,
            "suggested_key": suggest_key(inner, names_out)}


def suggest_key(sql: str, columns: list[str]) -> list[str]:
    """Đề xuất khóa phân trang (mọi API đều phân trang) trong các cột trả về:
      1. cột tên id hoặc *_id;
      2. câu ngoài cùng có GROUP BY: các cột GROUP BY (tổ hợp duy nhất theo định nghĩa). Mỗi biểu thức GROUP BY phải
         ứng với một cột trả về: cùng tên, bí danh của đúng biểu thức đó, hoặc số thứ tự (GROUP BY 1, 2);
      3. câu không đọc bảng nào (một dòng): cột đầu.
    Không đoán được: [] (người đăng tự chọn). Đề xuất có thể sai (vd id trùng, cột NULL): bước chạy thử cảnh báo."""
    ids = [c for c in columns if re.search(r"(^id$|_id$)", c, re.I)]
    if ids:
        return ids[:1]
    import sqlglot
    from sqlglot import exp

    try:
        tree = sqlglot.parse_one(_mask_for_parse(sql), read="starrocks")
    except sqlglot.errors.ParseError:
        return []
    if not isinstance(tree, exp.Select):   # UNION, ...: không đoán
        return []
    by_lower = {c.lower(): c for c in columns}
    if not (tree.args.get("from") or tree.args.get("from_")):
        return columns[:1]
    group = tree.args.get("group")
    if not group or not group.expressions:
        return []
    aliases = {p.this: p.alias for p in tree.expressions if isinstance(p, exp.Alias)}
    keys: list[str] = []
    for e in group.expressions:
        name = None
        if isinstance(e, exp.Literal) and e.is_int and 1 <= int(e.this) <= len(columns):
            name = columns[int(e.this) - 1]
        elif e in aliases and aliases[e].lower() in by_lower:
            name = by_lower[aliases[e].lower()]
        elif isinstance(e, exp.Column) and e.name.lower() in by_lower:
            name = by_lower[e.name.lower()]
        if name is None:
            return []
        if name not in keys:
            keys.append(name)
    return keys if len(keys) <= core.MAX_KEYSET_COLUMNS else []


async def preview(raw_spec: dict, params: dict[str, Any], sr=None) -> dict:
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
        return {"status": 400, "body": {"error": {"code": "INVALID_PARAMS", "message": "Invalid parameters",
                                                  "details": json.loads(e.json(include_url=False))}}}
    request = Request({"type": "http", "method": "GET", "path": model.path, "headers": [], "query_string": b""})
    try:
        resp = await core.execute(api, q, request, sr)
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
        out.append(f"Path changed {old.get('path')} -> {new.get('path')}: calls to the old path return 404")
    old_resp, new_resp = old.get("response", {}), new.get("response", {})
    for col, t in old_resp.items():
        if col not in new_resp:
            out.append(f"Response column '{col}' removed")
        elif new_resp[col] != t:
            out.append(f"Response column '{col}' type changed: {t} -> {new_resp[col]}")
    old_p, new_p = old.get("params", {}), new.get("params", {})
    for n, p in old_p.items():
        if n not in new_p:
            out.append(f"Parameter '{n}' removed: callers still sending it get 400")
        else:
            if new_p[n].get("type") != p.get("type"):
                out.append(f"Parameter '{n}' type changed: {p.get('type')} -> {new_p[n].get('type')}")
            if new_p[n].get("required") and not p.get("required"):
                out.append(f"Parameter '{n}' is now required")
    for n, p in new_p.items():
        if n not in old_p and p.get("required"):
            out.append(f"New required parameter '{n}'")
    if int(new.get("max_limit", 1000)) < int(old.get("max_limit", 1000)):
        out.append(f"max_limit reduced {old.get('max_limit', 1000)} -> {new.get('max_limit', 1000)}")
    o_days, n_days = old.get("max_date_range_days"), new.get("max_date_range_days")
    if n_days and (not o_days or int(n_days) < int(o_days)):
        out.append(f"Max date range reduced {o_days or 'unlimited'} -> {n_days} days")
    if old.get("pagination") and pagination_keys(old.get("pagination")) != pagination_keys(new.get("pagination")):
        out.append("Keyset pagination changed or removed: existing next_cursor values become invalid")
    return out


# --------------------------------------------------------------------------- test mẫu (học từ Fusio Test Runner)


async def run_sample(raw_spec: dict, params: dict[str, Any], sr=None) -> dict:
    """Gọi thật với tham số mẫu đã lưu: phải 200 và mọi dòng khớp schema response (execute đã kiểm từng dòng,
    lệch thì trả 500 SCHEMA_DRIFT)."""
    res = await preview(raw_spec, params, sr)
    body = res.get("body") or {}
    if res["status"] != 200:
        err_ = body.get("error", {})
        return {"ok": False, "status": res["status"], "error": f"{err_.get('code')}: {err_.get('cause') or err_.get('message')}"}
    return {"ok": True, "status": 200, "rows": len(body.get("items", [])), "has_more": body.get("has_more")}


# --------------------------------------------------------------------------- danh mục bảng (học từ Fusio Connection/Database)

_IDENT = re.compile(r"^[A-Za-z_]\w*(\.[A-Za-z_]\w*){1,2}$")
CATALOG_SCHEMAS = [x.strip() for x in os.getenv("DAPI_CATALOG_SCHEMAS", "api_views,iceberg_catalog.telecom").split(",")
                   if x.strip()]


def _plain_query(sql: str, sr=None) -> list[tuple]:
    if sr is not None:
        return sr.run(sql, (), 30, prepared=False)[1]
    with core.db.connection() as conn:
        cur = conn.cursor()
        try:
            cur.execute(sql)
            return cur.fetchall()
        finally:
            cur.close()


def catalog_tables(sr=None, schemas: Optional[list[str]] = None) -> list[dict]:
    """Bảng/view mà danh tính `sr` (mặc định user của Data API) đọc được, theo các schema cấu hình (hoặc
    `schemas`). Chạy trong threadpool."""
    out = []
    for schema in schemas or CATALOG_SCHEMAS:
        if not _IDENT.match(schema) and not re.match(r"^[A-Za-z_]\w*$", schema):
            continue
        try:
            rows = _plain_query(f"SHOW TABLES FROM {schema}", sr)
            out.append({"schema": schema, "tables": sorted(_s(r[0]) for r in rows)})
        except Exception as e:  # noqa: BLE001 - quyền/catalog lỗi thì vẫn trả các schema khác
            out.append({"schema": schema, "tables": [], "error": str(e)[:200]})
    return out


def catalog_columns(table: str, sr=None) -> list[dict]:
    if not _IDENT.match(table):
        raise ValueError("Invalid table name")
    try:
        rows = _plain_query(f"DESC {table}", sr)
    except core.ApiError as e:
        # StarRocks 3.5 + Ranger: DESC trên view đòi quyền trên TABLE cùng tên (bug, policy view không khớp) nên
        # luôn bị từ chối. Chỉ khi view nằm trong SHOW TABLES của chính user này (Ranger đã lọc) mới lấy cột từ
        # metadata của SELECT ... LIMIT 0, chạy cũng bằng user đó.
        if sr is None or e.body.code != "ACCESS_DENIED" or not _visible_to(table, sr):
            raise
        description, _ = sr.execute_raw(f"SELECT * FROM {table} LIMIT 0", (), 30, prepared=False)
        return [{"name": _s(d[0]), "type": _FIELD_TYPE_SQL.get(FieldType.get_info(d[1]) or "", "unknown")}
                for d in description]
    return [{"name": _s(r[0]), "type": _s(r[1])} for r in rows]


_FIELD_TYPE_SQL = {"TINY": "tinyint", "SHORT": "smallint", "LONG": "int", "INT24": "int", "LONGLONG": "bigint",
                   "FLOAT": "float", "DOUBLE": "double", "DECIMAL": "decimal", "NEWDECIMAL": "decimal",
                   "DATE": "date", "NEWDATE": "date", "DATETIME": "datetime", "TIMESTAMP": "datetime",
                   "VARCHAR": "varchar", "VAR_STRING": "varchar", "STRING": "varchar", "JSON": "json",
                   "BIT": "boolean", "BLOB": "varbinary"}


def _visible_to(table: str, sr) -> bool:
    schema, name = table.rsplit(".", 1)
    try:
        rows = _plain_query(f"SHOW TABLES FROM {schema}", sr)
    except Exception:  # noqa: BLE001
        return False
    return name.lower() in {_s(r[0]).lower() for r in rows}


def _s(v: Any) -> str:
    return v.decode() if isinstance(v, (bytes, bytearray)) else str(v)


# --------------------------------------------------------------------------- đối tượng mà SQL đọc (cấp quyền cho role API)

DEFAULT_CATALOG = "default_catalog"


def referenced_objects(sql: str) -> list[str]:
    """Bảng/view mà SQL đọc, dạng đủ ba phần catalog.db.tên (chữ thường), bỏ tên CTE. Role của API được cấp SELECT
    đúng các đối tượng này. Tên chỉ có một phần (phụ thuộc database mặc định của kết nối) bị từ chối: quyền phải
    chốt được trên một đối tượng cụ thể. ValueError nếu không phân tích được."""
    import sqlglot
    from sqlglot import exp

    inner = sql
    compiled, _ = core.compile_sql(inner)  # :ten -> ? để sqlglot đọc được
    try:
        tree = sqlglot.parse_one(compiled, read="starrocks")
    except sqlglot.errors.ParseError as e:
        raise ValueError(f"Could not parse the SQL to resolve referenced tables: {str(e)[:300]}") from None
    ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    out: list[str] = []
    for t in tree.find_all(exp.Table):
        name = t.name
        if not name:
            continue  # bảng sinh từ hàm (vd UNNEST)
        parts = [p.lower() for p in (t.catalog, t.db, name) if p]
        if len(parts) == 1:
            if parts[0] in ctes:
                continue
            raise ValueError(f"Table '{name}' must be qualified with its database, e.g. api_views.{name}")
        if len(parts) == 2:
            parts = [DEFAULT_CATALOG, *parts]
        out.append(".".join(parts))
    return sorted(set(out))


# --------------------------------------------------------------------------- tham số hóa (SSA: "chia sẻ dạng API")

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2})?$")


def _mask_for_parse(sql: str) -> str:
    """Thay :ten bằng chuỗi CÙNG ĐỘ DÀI mà sqlglot đọc được, để vị trí ký tự của literal
    khớp đúng với SQL người dùng gửi lên."""
    out = []
    for i, part in enumerate(core._SQL_LITERAL.split(sql)):
        if i % 2 == 0:
            part = core._NAMED_PARAM.sub(lambda m: "p" + "_" * (len(m.group(0)) - 1), part)
        out.append(part)
    return "".join(out)


def _literal_kind(lit) -> tuple[str, Optional[str], Any]:
    """(type, format, giá trị mẫu dạng bên gọi sẽ truyền) của một literal."""
    v = lit.this
    if lit.is_string:
        if _DATE_RE.match(v):
            return "date", None, v
        if _DATETIME_RE.match(v):
            return "datetime", None, v.replace(" ", "T")
        return "str", None, v
    if re.fullmatch(r"\d{8}", v):
        try:
            d = dt.datetime.strptime(v, "%Y%m%d").date()
            if 1990 <= d.year <= 2100:
                return "date", "yyyymmdd", d.isoformat()
        except ValueError:
            pass
    if re.fullmatch(r"-?\d+", v):
        return "int", None, int(v)
    return "float", None, float(v)


def suggest_params(sql: str) -> list[dict]:
    """Giá trị viết cứng trong WHERE/HAVING dạng `cột <op> giá trị` (hoặc BETWEEN) -> đề xuất thành tham số.
    Trả vị trí ký tự [start, end) trong `sql` để thay chính xác, không đụng định dạng của người viết.
    Literal trong SELECT/CASE (vd CASE WHEN call_state = 'drop') không đề xuất: đó là logic, không phải bộ lọc."""
    import sqlglot
    from sqlglot import exp

    try:
        tree = sqlglot.parse_one(_mask_for_parse(sql), read="starrocks")
    except sqlglot.errors.ParseError:
        return []
    ops = {exp.GTE: "from", exp.GT: "from", exp.LTE: "to", exp.LT: "to", exp.EQ: "", exp.NEQ: ""}
    out: list[dict] = []
    used: set[str] = set(core.compile_sql(sql)[1])
    for lit in tree.find_all(exp.Literal):
        meta = lit.meta or {}
        if "start" not in meta or not lit.find_ancestor(exp.Where, exp.Having):
            continue
        parent = lit.parent
        if isinstance(parent, exp.Neg):  # -5
            continue
        col = None
        if isinstance(parent, exp.Between):
            col = parent.this if isinstance(parent.this, exp.Column) else None
            prefix = "from" if parent.args.get("low") is lit else "to"
        elif type(parent) in ops:
            other = parent.left if parent.right is lit else parent.right
            col = other if isinstance(other, exp.Column) else None
            prefix = ops[type(parent)]
            if prefix and parent.left is lit:  # 20260723 <= part_date: đảo chiều
                prefix = {"from": "to", "to": "from"}[prefix]
        if col is None:
            continue
        typ, fmt, sample = _literal_kind(lit)
        base = f"{prefix}_{col.name}" if prefix else col.name
        name, k = base.lower(), 2
        while name in used:
            name, k = f"{base.lower()}_{k}", k + 1
        used.add(name)
        start, end = meta["start"], meta["end"] + 1
        out.append({"id": f"{start}:{end}", "start": start, "end": end, "text": sql[start:end], "column": col.name,
                    "op": parent.key, "name": name, "type": typ, "format": fmt, "sample": sample})
    out.sort(key=lambda x: x["start"])
    # cặp from_/to_ kiểu date trên cùng một cột -> gợi ý date_range
    for s_ in out:
        if s_["type"] == "date" and s_["name"].startswith("from_"):
            pair = next((t for t in out if t["column"] == s_["column"] and t["name"].startswith("to_")
                         and t["type"] == "date"), None)
            if pair:
                s_["date_range"] = [s_["name"], pair["name"]]
    return out


def parameterize(sql: str, picks: list[dict]) -> dict:
    """Thay các literal được chọn (id lấy từ suggest_params, kèm tên tham số người dùng sửa) bằng :ten.
    Trả SQL mới + khai báo params + test_params (giá trị cũ) + date_range nếu có."""
    by_id = {s_["id"]: s_ for s_ in suggest_params(sql)}
    chosen = []
    for p in picks:
        s_ = by_id.get(p.get("id", ""))
        if not s_:
            raise ValueError(f"Value {p.get('id')} no longer exists in the SQL. Analyze again.")
        name = (p.get("name") or s_["name"]).strip()
        if not re.fullmatch(r"[a-z][a-z0-9_]*", name) or name in core.RESERVED_PARAMS:
            raise ValueError(f"Invalid parameter name: {name!r}")
        chosen.append({**s_, "name": name})
    if len({c["name"] for c in chosen}) != len(chosen):
        raise ValueError("Two values cannot share a parameter name")
    new = sql
    for c in sorted(chosen, key=lambda x: -x["start"]):
        new = new[:c["start"]] + ":" + c["name"] + new[c["end"]:]
    params = {c["name"]: {"type": c["type"], "required": True, **({"format": c["format"]} if c["format"] else {})}
              for c in chosen}
    names = {c["name"] for c in chosen}
    dr = next((c["date_range"] for c in chosen if c.get("date_range") and set(c["date_range"]) <= names), None)
    # Tên trong date_range lấy theo tên đề xuất: người dùng đổi tên thì ánh xạ lại
    if not dr:
        froms = [c for c in chosen if c["type"] == "date" and c["op"] in ("gte", "gt", "between")]
        tos = [c for c in chosen if c["type"] == "date" and c["op"] in ("lte", "lt", "between")]
        for f_ in froms:
            t_ = next((t for t in tos if t["column"] == f_["column"] and t is not f_ and t["start"] > f_["start"]), None)
            if t_:
                dr = [f_["name"], t_["name"]]
                break
    return {"sql": new, "params": params, "test_params": {c["name"]: c["sample"] for c in chosen},
            "date_range": dr}
