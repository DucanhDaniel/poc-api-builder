"""SSA (Self Service Analytic) chạy thật trên PoC: query đã lưu, chạy SQL, lịch sử chạy, định dạng SQL.

Đây là phần việc của SSA (sqllab-be), đặt chung tiến trình với control plane DAP cho gọn PoC, nhưng tách riêng:
bảng ssa_query / ssa_run, đường dẫn /portal/api/ssa. Mọi câu SQL chạy bằng chính danh tính StarRocks của người
dùng (user JWT, Ranger xét user + nhóm), không bao giờ bằng user dịch vụ của DAP.
"""

import re
import time
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.encoders import jsonable_encoder
from mysql.connector import FieldType
from pydantic import BaseModel, Field

from app import apitools as tools
from app import main as core
from . import access, db
from . import settings as S
from .auth import User, current_user

router = APIRouter(prefix="/portal/api/ssa", tags=["ssa"])

SCHEMA = """
CREATE TABLE IF NOT EXISTS ssa_query (
  id serial PRIMARY KEY, owner text NOT NULL, name text NOT NULL, sql text NOT NULL DEFAULT '',
  favorite boolean NOT NULL DEFAULT false,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(), deleted_at timestamptz);
CREATE INDEX IF NOT EXISTS ssa_query_owner ON ssa_query (owner, updated_at DESC);
CREATE TABLE IF NOT EXISTS ssa_run (
  id bigserial PRIMARY KEY, ts timestamptz NOT NULL DEFAULT now(), username text NOT NULL, query_id int,
  sql text NOT NULL, status text NOT NULL, rows int, ms real, error text);
CREATE INDEX IF NOT EXISTS ssa_run_user_ts ON ssa_run (username, ts DESC);
-- Query đã từng chia sẻ thành API trước khi SSA lưu query trên server (mock cũ lưu trong trình duyệt): dựng lại từ
-- SQL nguồn mà DAP giữ, đúng id cũ để liên kết query:<id> còn nguyên.
INSERT INTO ssa_query (id, owner, name, sql)
  SELECT DISTINCT ON (substring(source_ref from 7)::int) substring(source_ref from 7)::int, created_by,
         replace(name, '_', ' '), source_sql
  FROM api WHERE source_system = 'ssa' AND source_ref ~ '^query:[0-9]+$' AND source_sql IS NOT NULL
ON CONFLICT (id) DO NOTHING;
SELECT setval(pg_get_serial_sequence('ssa_query', 'id'), GREATEST(2000, (SELECT COALESCE(max(id), 0) FROM ssa_query)));
"""

MAX_ROWS = 5000
RUN_TIMEOUT_SEC = 300


async def migrate() -> None:
    async with db.pool.connection() as c:
        await c.execute("SELECT pg_advisory_lock(424243)")
        try:
            await c.execute(SCHEMA)
        finally:
            await c.execute("SELECT pg_advisory_unlock(424243)")


def _runner(user: User):
    if not S.USER_IDENTITY:
        raise HTTPException(403, "Running SQL requires per-user StarRocks identity (DAP_USER_IDENTITY)")
    try:
        return access.user_runner(user.username, user.token)
    except access.IdentityError as e:
        raise HTTPException(403, str(e)) from None


# --------------------------------------------------------------------------- query đã lưu

class QueryIn(BaseModel):
    name: Optional[str] = Field(None, max_length=200)
    sql: Optional[str] = None
    favorite: Optional[bool] = None


COLS = "id, name, sql, favorite, created_at, updated_at, deleted_at"


async def _own(qid: int, user: User, deleted: bool = False) -> dict:
    row = await db.fetchrow(f"SELECT {COLS} FROM ssa_query WHERE id = %s AND owner = %s AND "
                            + ("deleted_at IS NOT NULL" if deleted else "deleted_at IS NULL"), qid, user.username)
    if not row:
        raise HTTPException(404, "Query not found")
    return row


@router.get("/queries")
async def list_queries(user: User = Depends(current_user)) -> dict:
    return {"items": await db.fetch(f"SELECT {COLS} FROM ssa_query WHERE owner = %s AND deleted_at IS NULL "
                                    "ORDER BY updated_at DESC", user.username)}


@router.get("/queries/trash")
async def list_trash(user: User = Depends(current_user)) -> dict:
    return {"items": await db.fetch(f"SELECT {COLS} FROM ssa_query WHERE owner = %s AND deleted_at IS NOT NULL "
                                    "ORDER BY deleted_at DESC LIMIT 100", user.username)}


@router.post("/queries")
async def create_query(body: QueryIn, user: User = Depends(current_user)) -> dict:
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(400, "Query name is required")
    return await db.fetchrow(f"INSERT INTO ssa_query (owner, name, sql, favorite) VALUES (%s, %s, %s, %s) RETURNING {COLS}",
                             user.username, name, body.sql or "", bool(body.favorite))


@router.put("/queries/{qid}")
async def update_query(qid: int, body: QueryIn, user: User = Depends(current_user)) -> dict:
    cur = await _own(qid, user)
    name = (body.name if body.name is not None else cur["name"]).strip()
    if not name:
        raise HTTPException(400, "Query name is required")
    return await db.fetchrow(
        f"UPDATE ssa_query SET name = %s, sql = %s, favorite = %s, updated_at = now() WHERE id = %s RETURNING {COLS}",
        name, body.sql if body.sql is not None else cur["sql"],
        body.favorite if body.favorite is not None else cur["favorite"], qid)


@router.delete("/queries/{qid}")
async def trash_query(qid: int, user: User = Depends(current_user)) -> dict:
    await _own(qid, user)
    await db.execute("UPDATE ssa_query SET deleted_at = now() WHERE id = %s", qid)
    return {"ok": True}


@router.post("/queries/{qid}/restore")
async def restore_query(qid: int, user: User = Depends(current_user)) -> dict:
    await _own(qid, user, deleted=True)
    return await db.fetchrow(f"UPDATE ssa_query SET deleted_at = NULL, updated_at = now() WHERE id = %s RETURNING {COLS}", qid)


# --------------------------------------------------------------------------- chạy SQL

class RunIn(BaseModel):
    sql: str
    limit: int = Field(1000, ge=1, le=MAX_ROWS)
    query_id: Optional[int] = None


def _type_name(code: Any) -> str:
    try:
        return FieldType.get_info(code).lower()
    except Exception:  # noqa: BLE001
        return ""


_TOKENS = re.compile(r"'(?:[^'\\]|''|\\.)*'|\"(?:[^\"\\]|\\.)*\"|`[^`]*`|(--[^\n]*|/\*.*?\*/)", re.S)
_HAS_LIMIT = re.compile(r"\blimit\s+\d+(?:\s*,\s*\d+|\s+offset\s+\d+)?\s*$", re.I)


def _mask(sql: str) -> str:
    """Cùng độ dài với sql: comment thành khoảng trắng, chuỗi/định danh trong nháy thành 'x', để tìm ; và LIMIT
    mà không vấp vào nội dung chuỗi hay comment."""
    return _TOKENS.sub(lambda m: " " * len(m.group()) if m.group(1) else "x" * len(m.group()), sql)


def _execute(sql: str, limit: int, sr) -> dict:
    """Một câu SELECT/WITH, thêm LIMIT để không kéo cả bảng về; LIMIT + 1 để biết còn dòng hay không.
    Câu chưa có LIMIT ngoài cùng thì nối LIMIT vào cuối (giữ ORDER BY: StarRocks bỏ ORDER BY của subquery không
    LIMIT); câu đã có LIMIT riêng thì bọc subquery."""
    masked = _mask(sql)
    end = re.search(r"[\s;]*$", masked).start()   # bỏ comment, khoảng trắng, ; ở cuối
    s, masked = sql[:end].strip(), masked[:end].strip()
    if not core._SELECT_RE.match(s) or ";" in masked:
        raise ValueError("Only a single SELECT or WITH ... SELECT statement can be run here")
    s = s.replace(core.SNAPSHOT_PLACEHOLDER, "")
    wrap = bool(_HAS_LIMIT.search(masked))
    s = f"SELECT * FROM (\n{s}\n) _ssa LIMIT {limit + 1}" if wrap else f"{s}\nLIMIT {limit + 1}"
    try:
        desc, rows = sr.execute_raw(s, None, RUN_TIMEOUT_SEC, prepared=False)
    except core.ApiError as e:   # số dòng trong lỗi: theo SQL người dùng gửi, không theo câu đã bọc
        e.line_offset = int(wrap) - sql[:len(sql) - len(sql.lstrip())].count("\n")
        raise
    cols = [{"name": d[0].decode() if isinstance(d[0], (bytes, bytearray)) else d[0], "type": _type_name(d[1])} for d in desc]
    rows = [[v.decode() if isinstance(v, (bytes, bytearray)) else v for v in r] for r in rows]
    return {"columns": cols, "rows": jsonable_encoder(rows[:limit]), "truncated": len(rows) > limit}


@router.post("/run")
async def run(body: RunIn, user: User = Depends(current_user)) -> dict:
    sr = _runner(user)
    t0 = time.perf_counter()
    try:
        res = await run_in_threadpool(_execute, body.sql, body.limit, sr)
        res.update(ok=True, ms=round((time.perf_counter() - t0) * 1000, 1))
    except ValueError as e:
        res = {"ok": False, "error": str(e), "ms": 0}
    except access.IdentityError as e:
        raise HTTPException(403, str(e)) from None
    except core.ApiError as e:
        cause = str(e.__cause__ or "").strip()
        if cause:
            cause = tools.explain_sql_error(body.sql, cause, getattr(e, "line_offset", 0))
        res = {"ok": False, "code": e.body.code, "error": cause or e.body.message,
               "ms": round((time.perf_counter() - t0) * 1000, 1)}
    await db.execute("INSERT INTO ssa_run (username, query_id, sql, status, rows, ms, error) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                     user.username, body.query_id, body.sql[:20000], "ok" if res["ok"] else "error",
                     len(res.get("rows") or []), res["ms"], res.get("error"))
    return res


@router.get("/history")
async def history(limit: int = 100, user: User = Depends(current_user)) -> dict:
    return {"items": await db.fetch(
        "SELECT r.id, r.ts, r.query_id, q.name AS query_name, r.sql, r.status, r.rows, r.ms, r.error FROM ssa_run r "
        "LEFT JOIN ssa_query q ON q.id = r.query_id WHERE r.username = %s ORDER BY r.ts DESC LIMIT %s",
        user.username, max(1, min(limit, 500)))}


_SYSTEM_DBS = {"information_schema", "_statistics_", "sys", "starrocks_audit_db__"}


def _catalog(sr) -> list[dict]:
    """Schema cấu hình (catalog ngoài như iceberg) + database của default_catalog mà user thấy (SHOW DATABASES
    chạy bằng chính user, Ranger lọc); schema không đọc được thì bỏ."""
    from app import apitools as tools
    schemas = list(tools.CATALOG_SCHEMAS)
    try:
        for r in tools._plain_query("SHOW DATABASES", sr):
            d = tools._s(r[0])
            if d not in _SYSTEM_DBS and d not in schemas and f"default_catalog.{d}" not in schemas:
                schemas.append(d)
    except Exception:  # noqa: BLE001 - không liệt kê được thì dùng danh sách cấu hình
        pass
    return [s for s in tools.catalog_tables(sr, schemas) if s["tables"] and not s.get("error")]


@router.get("/catalog")
async def catalog(user: User = Depends(current_user)) -> dict:
    """Bảng/view người dùng đọc được (Ranger xét theo chính user này)."""
    return {"schemas": await run_in_threadpool(_catalog, _runner(user))}


@router.get("/catalog/columns")
async def catalog_columns(table: str, user: User = Depends(current_user)) -> dict:
    from app import apitools as tools
    try:
        return {"table": table, "columns": await run_in_threadpool(tools.catalog_columns, table, _runner(user))}
    except access.IdentityError as e:
        raise HTTPException(403, str(e)) from None
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"Could not read columns: {str(e)[:200]}") from None


class FormatIn(BaseModel):
    sql: str


@router.post("/format")
async def format_sql(body: FormatIn, user: User = Depends(current_user)) -> dict:
    import sqlglot
    try:
        out = ";\n\n".join(sqlglot.transpile(body.sql, read="starrocks", write="starrocks", pretty=True))
    except Exception as e:  # noqa: BLE001 - SQL chưa hợp lệ thì để nguyên
        raise HTTPException(400, f"Could not format: {str(e).splitlines()[0][:200]}") from None
    return {"sql": out}
