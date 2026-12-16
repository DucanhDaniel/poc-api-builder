"""Vòng đời API: soạn (SQL -> suy tham số + schema -> chạy thử) -> lưu nháp -> đăng -> theo dõi. Không có bước duyệt:
người có quyền soạn (DE, quản trị) tự đăng; bản làm vỡ bên đang gọi phải xác nhận riêng lúc đăng.

Đăng = kiểm lại toàn bộ (cấu trúc, trùng path, chạy thử SQL trên StarRocks) -> ghi YAML vào apis/ -> CHỜ tới khi
mọi worker của Data API đã nạp đúng bản mới (hỏi /_apis) -> mới ghi nhận "đã đăng". Data API từ chối bộ YAML mới
thì file được trả về bản cũ và phiên bản bị đánh dấu "failed": không có trạng thái "DB nói đã đăng mà API chưa chạy".

DB giữ mọi phiên bản (ai soạn, ai đăng, lúc nào, kết quả kiểm). Thư mục apis/ vẫn là file YAML thường, nên đưa
vào Git được: lúc khởi động, file sửa ngoài portal được nhập thành phiên bản mới (nguồn "file"), file bị xóa nhầm
được khôi phục từ DB.
"""

import asyncio
import datetime as dt
import difflib
import logging
import os
import re
from typing import Any, Optional

import httpx
import yaml
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app import apitools as tools
from app import main as core

from . import access, audit, db, policy
from . import settings as S
from .store import StoreError, store
from .auth import User, require
from .rt import http

log = logging.getLogger("dap.apis")
router = APIRouter(prefix="/portal/api", tags=["apis"])
_publish_lock = asyncio.Lock()

OPEN_STATES = ("draft", "in_review", "rejected")   # in_review/rejected: chỉ còn trong dữ liệu cũ


# --------------------------------------------------------------------------- file + runtime


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def render_published(spec: dict, version: int, author: str, publisher: str, note: str = "") -> str:
    head = (f"# Data API Platform: {spec['name']} v{version}\n"
            f"# Author: {author}; published by {publisher} at {_now():%Y-%m-%d %H:%M UTC}\n")
    if note:
        head += "".join(f"# {line}\n" for line in note.strip().splitlines())
    return head + yaml.dump(spec, Dumper=tools._Dumper, sort_keys=False, allow_unicode=True, width=120)


async def runtime_status(samples: int = 4) -> dict:
    workers: dict[int, dict] = {}
    try:
        for _ in range(samples):
            # Connection: close -> mỗi lần một kết nối mới, rơi vào worker khác nhau (keep-alive dính 1 worker)
            r = await http.get(f"{S.DATA_API_URL}/_apis", timeout=3, headers={"Connection": "close"})
            d = r.json()
            workers[d["worker_pid"]] = d
    except (httpx.HTTPError, ValueError, KeyError) as e:
        return {"reachable": False, "error": str(e), "workers": {}}
    return {"reachable": True, "workers": workers}


async def wait_live(name: str, path: Optional[str]) -> tuple[bool, str]:
    """Chờ tới khi 6 lần hỏi liên tiếp (rơi vào các worker khác nhau) đều thấy API `name` ở `path`
    (path=None: thấy API đã biến mất). Data API báo last_error -> bộ YAML mới bị từ chối."""
    deadline = asyncio.get_running_loop().time() + S.PUBLISH_WAIT_SEC
    streak = 0
    last = ""
    while asyncio.get_running_loop().time() < deadline:
        try:
            d = (await http.get(f"{S.DATA_API_URL}/_apis", timeout=3, headers={"Connection": "close"})).json()
        except (httpx.HTTPError, ValueError) as e:
            last, streak = f"Data API unreachable: {e}", 0
            await asyncio.sleep(0.5)
            continue
        if d.get("last_error"):
            return False, d["last_error"]
        ok = (d["apis"].get(name) == path) if path else (name not in d["apis"])
        streak = streak + 1 if ok else 0
        if streak >= 6:
            return True, ""
        await asyncio.sleep(0.25 if ok else 0.5)
    return False, last or f"Data API did not load the change within {S.PUBLISH_WAIT_SEC:.0f}s"


def _file_of(files: dict[str, str], name: str) -> Optional[str]:
    """Tên file đang chứa API `name` (file viết tay có thể không trùng tên API)."""
    for fname, text in files.items():
        try:
            if (yaml.safe_load(text) or {}).get("name") == name:
                return fname
        except yaml.YAMLError:
            continue
    return None


def _author(actor) -> tuple[str, str]:
    if isinstance(actor, User):
        return actor.name or actor.username, actor.email or f"{actor.username}@{S.GIT_COMMITTER_EMAIL.split('@')[-1]}"
    return "DAP control plane", S.GIT_COMMITTER_EMAIL


async def apply_file(name: str, text: Optional[str], expect_path: Optional[str], action: str,
                     actor=None, message: str = "") -> tuple[bool, str, Optional[str]]:
    """Ghi (text) hoặc xoá (text=None) YAML của API vào kho (thư mục hoặc commit Git) rồi chờ Data API nạp.
    Thất bại -> trả kho về như cũ (với Git: một commit hoàn tác). Trả (ok, lỗi, mã commit)."""
    try:
        files = await store.list()
        fname = _file_of(files, name) or f"{name}.yaml"
        before = files.get(fname)
        who = _author(actor)
        commit = await store.write(fname, text, message or f"{action} {name}", who, action)
    except (StoreError, OSError) as e:
        return False, str(e), None
    ok, error = await wait_live(name, expect_path)
    if not ok:
        try:
            await store.write(fname, before, f"Revert {name}: Data API did not load the change\n\n{error[:500]}",
                              who, "revert")
        except (StoreError, OSError):
            log.exception("Không hoàn tác được %s %s trong kho", action, name)
        log.error("Hoàn tác %s %s: %s", action, name, error)
        return False, error, None
    return True, "", commit


# --------------------------------------------------------------------------- truy vấn


async def _api_or_404(name: str, conn=None, lock: bool = False) -> dict:
    row = await db.fetchrow("SELECT * FROM api WHERE name = %s" + (" FOR UPDATE" if lock else ""), name, conn=conn)
    if not row:
        raise HTTPException(404, f"API {name} not found")
    return row


async def _open_version(name: str, conn=None) -> Optional[dict]:
    return await db.fetchrow("SELECT * FROM api_version WHERE api_name = %s AND state = ANY(%s)",
                             name, list(OPEN_STATES), conn=conn)


async def _next_version(name: str, conn) -> int:
    row = await db.fetchrow("SELECT COALESCE(MAX(version), 0) + 1 AS v FROM api_version WHERE api_name = %s",
                            name, conn=conn)
    return row["v"]


def _summary(v: dict) -> dict:
    return {k: v.get(k) for k in ("version", "state", "source", "author", "created_at", "updated_at", "note",
                                  "submitted_at", "reviewer", "reviewed_at", "review_note", "published_at",
                                  "check_result", "git_commit")} | {"commit_url": store.commit_url(v.get("git_commit") or "")}


_API_SORT = {"updated": "a.updated_at DESC, a.name", "created": "a.created_at DESC, a.name",
             "oldest": "a.created_at, a.name", "name": "a.name"}


@router.get("/apis")
async def list_apis(q: str = "", mine: bool = False, sort: str = "updated", limit: Optional[int] = None,
                    offset: int = 0, user: User = Depends(require("api.read"))) -> dict:
    """Không có limit: trả hết (các màn chọn API dùng). Có limit: một trang, kèm total, lọc theo tên/đường dẫn
    và nhóm sở hữu của người xem, sắp xếp theo thời gian (mặc định: thay đổi gần nhất trước)."""
    where, args = ["TRUE"], []
    if q.strip():
        where.append("(a.name ILIKE %s OR a.path ILIKE %s)")
        args += [f"%{q.strip()}%"] * 2
    if mine:
        where.append("a.owner_group = ANY(%s)")
        args.append(list(user.groups))
    w = " AND ".join(where)
    order = _API_SORT.get(sort, _API_SORT["updated"])
    page = ""
    if limit is not None:
        page = " LIMIT %s OFFSET %s"
        args_page = [max(1, min(limit, 200)), max(0, offset)]
    else:
        args_page = []
    rows = await db.fetch(f"""
        SELECT a.*, o.version AS open_version, o.state AS open_state, o.author AS open_author,
               (SELECT count(*) FROM system_grant g WHERE g.api_name = a.name) AS systems,
               (SELECT count(*) FROM usage_event u WHERE u.api_name = a.name AND u.ts > now() - interval '24 hours'
                  AND u.status < 400) AS calls_24h
        FROM api a LEFT JOIN api_version o ON o.api_name = a.name AND o.state IN ('draft','in_review','rejected')
        WHERE {w} ORDER BY {order}{page}""", *args, *args_page)
    if limit is None:
        return {"items": rows}
    total = (await db.fetchrow(f"SELECT count(*) AS n FROM api a WHERE {w}", *args))["n"]
    return {"items": rows, "total": total, "limit": args_page[0], "offset": args_page[1]}


@router.get("/apis/{name}")
async def get_api(name: str, user: User = Depends(require("api.read"))) -> dict:
    api = await _api_or_404(name)
    versions = await db.fetch("SELECT * FROM api_version WHERE api_name = %s ORDER BY version DESC", name)
    systems = await db.fetch("""
        SELECT s.code, s.name, s.status, g.granted_at, g.granted_by,
               (SELECT max(ts) FROM usage_event u WHERE u.system_code = s.code AND u.api_name = %s) AS last_call
        FROM system_grant g JOIN system s ON s.code = g.system_code WHERE g.api_name = %s ORDER BY s.code""",
                             name, name)
    open_v = next((v for v in versions if v["state"] in OPEN_STATES), None)
    pub_v = next((v for v in versions if v["state"] == "published"), None)
    breaking = tools.breaking_changes(pub_v["spec"], open_v["spec"]) if (open_v and pub_v) else []
    acc = await db.fetch("SELECT obj, kind, granted_by, granted_at FROM api_access WHERE api_name = %s ORDER BY obj",
                         name)
    return {"api": api, "versions": [_summary(v) for v in versions], "systems": systems,
            "store": {"kind": store.kind, "history_url": store.file_url(f"{name}.yaml")},
            "open": open_v, "published": pub_v, "breaking": breaking,
            "access": {"objects": acc, "db_users": {x["code"]: core.system_user(x["code"]) for x in systems}}}


@router.get("/apis/{name}/versions/{version}")
async def get_version(name: str, version: int, user: User = Depends(require("api.read"))) -> dict:
    v = await db.fetchrow("SELECT * FROM api_version WHERE api_name = %s AND version = %s", name, version)
    if not v:
        raise HTTPException(404, "Version not found")
    return v


def _yaml_body(spec: dict) -> list[str]:
    return yaml.dump(spec, Dumper=tools._Dumper, sort_keys=False, allow_unicode=True, width=120).splitlines()


@router.get("/apis/{name}/diff")
async def diff(name: str, a: int, b: int, user: User = Depends(require("api.read"))) -> dict:
    rows = {r["version"]: r for r in await db.fetch(
        "SELECT version, spec FROM api_version WHERE api_name = %s AND version = ANY(%s)", name, [a, b])}
    if a not in rows or b not in rows:
        raise HTTPException(404, "Version not found")
    lines = list(difflib.unified_diff(_yaml_body(rows[a]["spec"]), _yaml_body(rows[b]["spec"]),
                                      f"v{a}", f"v{b}", lineterm="", n=3))
    return {"diff": "\n".join(lines), "changed": bool(lines)}


# --------------------------------------------------------------------------- soạn


class SqlIn(BaseModel):
    sql: str
    param_types: dict[str, str] = {}


class SourceIn(BaseModel):
    system: str = Field(pattern=r"^[a-z][a-z0-9_-]{1,31}$")   # vd "ssa"
    ref: str = Field(min_length=1, max_length=200)             # vd "query:1234"
    url: str = Field("", max_length=1000)                     # link mở lại query trong hệ thống nguồn
    sql: str = Field("", max_length=200_000)                  # SQL gốc (còn giá trị cứng) lúc chia sẻ


class SpecIn(BaseModel):
    spec: dict
    note: str = ""
    test_params: dict[str, Any] = {}
    source: Optional[SourceIn] = None


class PreviewIn(BaseModel):
    spec: dict
    params: dict[str, Any] = {}


async def _db_conflicts(spec: dict) -> Optional[str]:
    if spec.get("path"):
        other = await db.fetchrow("SELECT name FROM api WHERE path = %s AND name <> %s AND status <> 'retired'",
                                  spec["path"], spec.get("name", ""))
        if other:
            return f"Path {spec['path']} is already used by {other['name']}"
    return None


def as_user(user: User):
    """Danh tính chạy SQL lúc soạn/chạy thử/đăng: chính người dùng (token Keycloak -> user JWT StarRocks), để
    StarRocks tự cưỡng chế quyền của người đó. None = chạy bằng dap_runner (DAP_USER_IDENTITY=false)."""
    if not S.USER_IDENTITY:
        return None
    try:
        return access.user_runner(user.username, user.token)
    except access.IdentityError as e:
        raise HTTPException(403, str(e)) from None


async def full_check(spec: dict, author: str, test_params: dict[str, Any], sr=None) -> dict:
    """Kiểm đầy đủ trước khi đăng: cấu trúc, trùng path (file + DB), LIMIT 0, rồi chạy thật với
    tham số mẫu (bắt buộc với API có tham số bắt buộc). sr: danh tính chạy thử (người đăng)."""
    if msg := await _db_conflicts(spec):
        return tools.err("conflict", msg)
    result = await run_in_threadpool(lambda: tools.check_spec(spec, author, sr=sr))
    if not result["ok"]:
        return result
    required = [n for n, p in (spec.get("params") or {}).items() if p.get("required")]
    if missing := [n for n in required if test_params.get(n) in (None, "")]:
        return tools.err("test", f"Missing test values for {missing}. Run a test and save the draft.")
    sample = await tools.run_sample(spec, test_params, sr)
    if not sample["ok"]:
        return tools.err("test", f"Test run failed: HTTP {sample['status']} {sample['error']}")
    result["sample"] = sample
    try:
        result["objects"] = tools.referenced_objects(result["spec"]["sql"])
    except ValueError as e:
        return tools.err("access", str(e))
    return result


@router.post("/analyze")
async def analyze(body: SqlIn, user: User = Depends(require("api.edit"))) -> dict:
    sr = as_user(user)
    res = await run_in_threadpool(tools.analyze_sql, body.sql, body.param_types, sr)
    res["suggestions"] = tools.suggest_params(body.sql)   # giá trị viết cứng nên thành tham số
    if res.get("ok"):
        try:
            res["objects"] = tools.referenced_objects(body.sql)
        except ValueError as e:
            res["objects_error"] = str(e)
    return res


class ParameterizeIn(BaseModel):
    sql: str
    picks: list[dict[str, str]]   # [{"id": "<start>:<end>" từ /analyze.suggestions, "name": "from_date"}]


@router.post("/parameterize")
async def parameterize(body: ParameterizeIn, user: User = Depends(require("api.edit"))) -> dict:
    """Đổi các giá trị viết cứng đã chọn thành :tham_số (giữ nguyên định dạng SQL của người viết)."""
    try:
        return {"ok": True, **tools.parameterize(body.sql, body.picks)}
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


def _norm_sql(sql: str) -> str:
    return " ".join((sql or "").split()).rstrip(";").strip().lower()


class SourceLookupIn(BaseModel):
    system: str
    ref: str
    sql: str = ""   # SQL hiện tại trong hệ thống nguồn: so với SQL gốc lúc đăng


@router.post("/sources/lookup")
async def source_lookup(body: SourceLookupIn, user: User = Depends(require("api.read"))) -> dict:
    """Các API sinh từ một query của hệ thống nguồn (SSA hiện "1 API dùng query này"), và query đã sửa khác bản
    đã chia sẻ chưa (gợi ý "Cập nhật API")."""
    rows = await db.fetch("SELECT name, path, status, published_version, owner_group, owner_access, health, "
                          "source_sql, source_url, updated_at FROM api WHERE source_system = %s AND source_ref = %s "
                          "AND status <> 'retired' ORDER BY name", body.system, body.ref)
    items = []
    for r in rows:
        src = r.pop("source_sql")
        items.append({**r, "sql_changed": bool(body.sql) and _norm_sql(src) != _norm_sql(body.sql),
                      "public_url": S.PUBLIC_API_URL + r["path"],
                      "portal_url": f"{S.PORTAL_URL}/portal/#/apis/{r['name']}"})
    return {"items": items}


@router.post("/check")
async def check(body: SpecIn, user: User = Depends(require("api.edit"))) -> dict:
    return await full_check(tools.clean_spec(body.spec), user.username, body.test_params, as_user(user))


@router.get("/catalog")
async def catalog(user: User = Depends(require("api.edit"))) -> dict:
    """Chỉ liệt kê bảng/view mà người dùng này đọc được."""
    return {"schemas": await run_in_threadpool(tools.catalog_tables, as_user(user)), "as": user.username}


@router.get("/catalog/columns")
async def catalog_columns(table: str, user: User = Depends(require("api.edit"))) -> dict:
    sr = as_user(user)
    try:
        return {"table": table, "columns": await run_in_threadpool(tools.catalog_columns, table, sr)}
    except access.IdentityError:
        raise
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"Could not read columns: {str(e)[:200]}") from None


@router.post("/preview")
async def preview(body: PreviewIn, user: User = Depends(require("api.edit"))) -> dict:
    t0 = asyncio.get_running_loop().time()
    res = await tools.preview(body.spec, body.params, as_user(user))
    res["ms"] = round((asyncio.get_running_loop().time() - t0) * 1000, 1)
    return res


# Vòng đời (ngừng hỗ trợ, ngày gỡ) chỉ đổi trên trang API: bản mới luôn giữ giá trị của bản đang chạy.
LIFECYCLE_FIELDS = ("stability", "sunset")
_RUNTIME_LABEL = {"max_concurrency": "Concurrent requests", "timeout_sec": "Timeout", "mem_mb": "Memory per query",
                  "dop": "Threads per query"}


async def _keep_runtime(name: str, spec: dict, user: User) -> dict:
    """Trần tài nguyên đặt ngay lúc share: bắt buộc có số request đồng thời. Người không có api.publish chỉ đặt
    trong S.SHARE_CAPS, hoặc giữ nguyên giá trị quản trị đã đặt cho bản đang chạy (kể cả khi cao hơn trần)."""
    row = await db.fetchrow("SELECT spec FROM api_version WHERE api_name = %s AND state = 'published'", name)
    live = (row or {}).get("spec") or {}
    admin = user.can("api.publish")
    for f in LIFECYCLE_FIELDS:
        if admin and f in spec:
            continue
        if f in live:
            spec[f] = live[f]
        else:
            spec.pop(f, None)
    res = spec.get("resources") or {}
    if not res.get("max_concurrency"):
        raise HTTPException(400, "Set the concurrent request limit of the API (Runtime limits)")
    if not admin:
        lres = live.get("resources") or {}
        now = {**res, "timeout_sec": spec.get("timeout_sec") or 60}
        old = {**lres, "timeout_sec": live.get("timeout_sec") or 60}
        for k, cap in S.SHARE_CAPS.items():
            v = now.get(k)
            if v is not None and v > cap and v != old.get(k):
                raise HTTPException(403, f"{_RUNTIME_LABEL[k]} above {cap} needs an SSA administrator")
    return spec


@router.put("/apis/{name}/draft")
async def save_draft(name: str, body: SpecIn, request: Request, user: User = Depends(require("api.edit"))) -> dict:
    if not re.match(r"^[a-z][a-z0-9_]*$", name):
        raise HTTPException(400, "API name must start with a letter and contain only lowercase letters, digits and underscores")
    cur = await db.fetchrow("SELECT owner_group FROM api WHERE name = %s", name)
    if cur and cur["owner_group"] and cur["owner_group"] not in user.groups and not user.can("api.publish"):
        raise HTTPException(403, f"Only members of {cur['owner_group']} or an SSA administrator can change {name}")
    spec = tools.clean_spec({**body.spec, "name": name})
    spec = await _keep_runtime(name, spec, user)
    if msg := await _db_conflicts(spec):
        raise HTTPException(409, msg)
    text = tools.render_yaml(spec, user.username, body.note)
    async with db.transaction() as c:
        api = await db.fetchrow("SELECT * FROM api WHERE name = %s FOR UPDATE", name, conn=c)
        if api is None:
            await db.execute("INSERT INTO api (name, path, grp, owner, summary, created_by) "
                             "VALUES (%s, %s, %s, %s, %s, %s)",
                             name, spec.get("path", ""), spec.get("group"), spec.get("owner"), spec.get("summary"),
                             user.username, conn=c)
            created = True
        else:
            created = False
            if api["status"] == "retired":
                await db.execute("UPDATE api SET status = 'draft', published_version = NULL, updated_at = now() "
                                 "WHERE name = %s", name, conn=c)
        open_v = await _open_version(name, conn=c)
        if open_v:
            version = open_v["version"]
            await db.execute("UPDATE api_version SET spec = %s, yaml = %s, state = 'draft', author = %s, note = %s, "
                             "test_params = %s, updated_at = now(), check_result = NULL "
                             "WHERE api_name = %s AND version = %s",
                             spec, text, user.username, body.note, db.jsonb(body.test_params), name, version, conn=c)
        else:
            version = await _next_version(name, c)
            await db.execute("INSERT INTO api_version (api_name, version, spec, yaml, state, author, note, test_params) "
                             "VALUES (%s, %s, %s, %s, 'draft', %s, %s, %s)",
                             name, version, spec, text, user.username, body.note, db.jsonb(body.test_params), conn=c)
        if not api or api["status"] != "published":
            await db.execute("UPDATE api SET path = %s, grp = %s, owner = %s, summary = %s, updated_at = now() "
                             "WHERE name = %s", spec.get("path", ""), spec.get("group"), spec.get("owner"),
                             spec.get("summary"), name, conn=c)
        if body.source:
            src = body.source
            if api and api["source_ref"] and (api["source_system"], api["source_ref"]) != (src.system, src.ref):
                raise HTTPException(409, f"API {name} is linked to {api['source_system']}:{api['source_ref']} "
                                         "and cannot be linked to another query")
            await db.execute("UPDATE api SET source_system = %s, source_ref = %s, source_url = %s, "
                             "source_sql = %s WHERE name = %s", src.system, src.ref, src.url, src.sql, name, conn=c)
        await audit.write(user, "api.draft_saved", "api", name, {"version": version, "created": created},
                          request, conn=c)
    return {"ok": True, "version": version}


@router.delete("/apis/{name}/draft")
async def discard_draft(name: str, request: Request, user: User = Depends(require("api.edit"))) -> dict:
    async with db.transaction() as c:
        api = await _api_or_404(name, c, lock=True)
        open_v = await _open_version(name, conn=c)
        if not open_v:
            raise HTTPException(404, "No draft")
        await db.execute("DELETE FROM api_version WHERE api_name = %s AND version = %s", name, open_v["version"],
                         conn=c)
        removed_api = False
        if api["published_version"] is None and api["status"] != "retired":
            others = await db.fetchrow("SELECT count(*) AS n FROM api_version WHERE api_name = %s", name, conn=c)
            if others["n"] == 0:
                await db.execute("DELETE FROM system_grant WHERE api_name = %s", name, conn=c)
                await db.execute("DELETE FROM api WHERE name = %s", name, conn=c)
                removed_api = True
            else:
                # API đã gỡ, có người mở nháp dùng lại tên rồi bỏ: trả về trạng thái đã gỡ (không thành "nháp ma")
                await db.execute("UPDATE api SET status = 'retired', updated_at = now() WHERE name = %s", name, conn=c)
        await audit.write(user, "api.draft_discarded", "api", name,
                          {"version": open_v["version"], "api_removed": removed_api}, request, conn=c)
    return {"ok": True, "api_removed": removed_api}


# --------------------------------------------------------------------------- đăng


class PublishIn(BaseModel):
    note: str = ""
    ack_breaking: bool = False  # người đăng xác nhận đã biết bản mới làm vỡ bên đang gọi
    owner_group: Optional[str] = None  # nhóm LDAP sở hữu; bỏ trống = giữ nhóm hiện tại / tự chọn nhóm của người đăng
    model_config = {"extra": "ignore"}


def _owner_choices(user: User) -> list[str]:
    first = [g for g in S.OWNER_GROUP_CANDIDATES if g in user.groups]
    return first + [g for g in user.groups if g not in first and access.valid_group(g)]


async def resolve_owner(name: str, requested: Optional[str], user: User, spec: dict) -> tuple[Optional[str], str]:
    """Nhóm sở hữu của API sau lần đăng này -> (nhóm, "") hoặc (None, lý do). Nhóm phải đọc được mọi bảng trong
    SQL (chủ sở hữu chịu trách nhiệm về dữ liệu API trả ra); người đăng chỉ chọn được nhóm mình thuộc (trừ quản trị)."""
    row = await db.fetchrow("SELECT owner_group FROM api WHERE name = %s", name)
    current = row["owner_group"] if row else None
    group = (requested or "").strip() or current
    if group:
        if group != current and group not in user.groups and not user.can("api.publish"):
            return None, f"You are not a member of {group}"
        reason = await run_in_threadpool(access.probe_as_group, spec, group)
        if reason:
            return None, f"Owner group {group} cannot read the API's data: {reason}"
        return group, ""
    for g in _owner_choices(user):
        if not await run_in_threadpool(access.probe_as_group, spec, g):
            return g, ""
    return None, "None of your groups can read all of the API's data. Select an owner group."


async def _publish(name: str, version: int, spec: dict, author: str, actor: User, note: str,
                   request: Request, source_action: str, test_params: dict | None = None, *,
                   sr=None, owner_group: Optional[str] = None, regrant: bool = True) -> dict:
    """Kiểm lại bằng danh tính người đăng (sr) -> chốt nhóm sở hữu và các bảng SQL đọc -> cấp THÊM quyền cho user
    StarRocks của các hệ thống đã được cấp API này -> chạy thử bằng user đó -> ghi file -> chờ Data API nạp -> thu
    quyền thừa -> ghi nhận. regrant=False (chỉ đổi metadata, SQL không đổi): bỏ bước quyền."""
    async with _publish_lock:
        async def fail(stage: str, message: str) -> dict:
            res = tools.err(stage, message)
            await db.execute("UPDATE api_version SET check_result = %s WHERE api_name = %s AND version = %s",
                             {**res, "at": _now().isoformat()}, name, version)
            return res

        result = await full_check(spec, author, test_params or {}, sr)
        if not result["ok"]:
            await db.execute("UPDATE api_version SET check_result = %s WHERE api_name = %s AND version = %s",
                             {**result, "at": _now().isoformat()}, name, version)
            return result
        objects: list[str] = result["objects"]
        systems = await access.systems_of(name)
        group: Optional[str] = None
        new_objs: dict[str, str] = {}
        if regrant:
            group, why = await resolve_owner(name, owner_group, actor, result["spec"])
            if not group:
                return await fail("owner", why)
            try:
                new_objs = await access.kinds_of(objects, sr)
            except core.ApiError as e:
                return await fail("access", f"Could not resolve object types for {', '.join(objects)}: "
                                  f"{e.body.code}: {e.__cause__ or e.body.message}")
            except core.ApiDefinitionError as e:
                return await fail("access", str(e))
            try:
                views = sorted(o for o, k in new_objs.items() if k == "VIEW")
                if views and not await run_in_threadpool(access.views_enforced):
                    return await fail("access", "This StarRocks version does not enforce Ranger SELECT checks on views, "
                                      f"so access to {', '.join(views)} cannot be verified. "
                                      "Query the base tables instead. Requires 4.0.16+ or 4.1.6+.")
                # Hệ thống đang dùng API: cấp thêm bảng của bản mới (giữ quyền bản cũ tới khi Data API nạp xong),
                # rồi chạy thử đúng như Data API sẽ chạy cho hệ thống đó
                await access.sync_systems(systems, actor.username, extra=new_objs)
                if why := await probe_systems(result["spec"], systems):
                    raise core.ApiDefinitionError(why)
            except (core.ApiDefinitionError, core.ApiError) as e:
                msg = str(e) if isinstance(e, core.ApiDefinitionError) else f"{e.body.code}: {e.__cause__ or e.body.message}"
                try:
                    await access.sync_systems(systems, actor.username)
                except core.ApiError:
                    log.exception("Không thu lại được quyền vừa cấp cho các hệ thống của %s", name)
                return await fail("access", f"Granting access to client systems failed: {msg}")
        text = render_published(result["spec"], version, author, actor.username, note)
        # không ghi được kho: không thay đổi gì trên Data API, vẫn phải thu quyền vừa cấp (bên dưới)
        ok, error, commit = await apply_file(name, text, result["spec"]["path"], "before-publish", actor,
                                             f"{source_action.split('.')[-1].replace('_', ' ').capitalize()} {name} v{version}"
                                             + (f"\n\n{note}" if note else ""))
        if regrant:
            try:  # thành công: bảng của API = bản mới, thu quyền bản cũ không còn cần; thất bại: về như bản đang chạy
                if ok:
                    await access.set_api_objects(name, new_objs, actor.username)
                await access.sync_systems(systems, actor.username)
            except core.ApiError:
                log.exception("Không đồng bộ được quyền của các hệ thống gọi %s (lần kiểm sau sẽ thấy)", name)
        if not ok:
            await db.execute("UPDATE api_version SET check_result = %s WHERE api_name = %s AND version = %s",
                             {"ok": False, "stage": "runtime", "error": error, "at": _now().isoformat()},
                             name, version)
            await audit.write(actor, "api.publish_failed", "api", name, {"version": version, "error": error[:500]},
                              request)
            return tools.err("runtime", f"Data API failed to load the new version. Changes were rolled back: {error}")
        if group:
            prev = await db.fetchrow("SELECT owner_group FROM api WHERE name = %s", name)
            await db.execute("UPDATE api SET owner_group = %s, owner_access = 'ok', owner_access_detail = NULL, "
                             "owner_access_at = now() WHERE name = %s", group, name)
            if prev and prev["owner_group"] != group:
                await audit.write(actor, "api.owner_set", "api", name,
                                  {"from": prev["owner_group"], "to": group}, request)
        async with db.transaction() as c:
            await db.execute("UPDATE api_version SET state = 'superseded' WHERE api_name = %s AND state = 'published'",
                             name, conn=c)
            await db.execute("UPDATE api_version SET state = 'published', yaml = %s, published_at = now(), "
                             "reviewer = %s, reviewed_at = COALESCE(reviewed_at, now()), "
                             "review_note = COALESCE(NULLIF(%s, ''), review_note), check_result = %s, git_commit = %s "
                             "WHERE api_name = %s AND version = %s",
                             text, actor.username, note, {"ok": True, "at": _now().isoformat()}, commit, name, version,
                             conn=c)
            sp = result["spec"]
            await db.execute("UPDATE api SET status = 'published', published_version = %s, path = %s, grp = %s, "
                             "owner = %s, summary = %s, updated_at = now(), health = 'ok', health_detail = NULL, "
                             "health_at = now() WHERE name = %s",
                             version, sp["path"], sp.get("group"), sp.get("owner"), sp.get("summary"), name, conn=c)
            await audit.write(actor, source_action, "api", name, {"version": version, "author": author,
                                                                  "path": sp["path"], "objects": objects,
                                                                  "checked_as": getattr(sr, "label", None)},
                              request, conn=c)
        await policy.publish_systems_using(name)
        return {"ok": True, "version": version, "path": result["spec"]["path"], "objects": objects,
                "owner_group": group}


@router.post("/apis/{name}/publish")
async def publish(name: str, body: PublishIn, request: Request, user: User = Depends(require("api.edit"))) -> dict:
    """Đăng bản nháp đã lưu: kiểm đầy đủ (kể cả chạy thử với tham số mẫu) -> ghi YAML -> chờ Data API nạp."""
    await _api_or_404(name)
    open_v = await _open_version(name)
    if not open_v:
        raise HTTPException(409, "No draft to publish. Save a draft first.")
    pub = await db.fetchrow("SELECT spec FROM api_version WHERE api_name = %s AND state = 'published'", name)
    breaking = tools.breaking_changes(pub["spec"], open_v["spec"]) if pub else []
    if breaking and not body.ack_breaking:
        raise HTTPException(409, {"code": "BREAKING_CHANGE", "changes": breaking,
                                  "message": "Breaking changes require confirmation: " + "; ".join(breaking)})
    note = body.note.strip() or (open_v["note"] or "")
    res = await _publish(name, open_v["version"], open_v["spec"], open_v["author"], user, note, request,
                         "api.published", open_v["test_params"], sr=as_user(user), owner_group=body.owner_group)
    if res.get("ok") and breaking:
        await audit.write(user, "api.breaking_acknowledged", "api", name,
                          {"version": open_v["version"], "changes": breaking}, request)
    return res


class ConfigIn(BaseModel):
    yaml: str
    note: str = ""
    ack_breaking: bool = False


@router.get("/apis/{name}/config")
async def get_config(name: str, user: User = Depends(require("api.read"))) -> dict:
    """YAML của bản đang chạy, để sửa trực tiếp (không có dòng chú thích đầu file mà DAP tự ghi khi đăng)."""
    pub = await db.fetchrow("SELECT version, spec FROM api_version WHERE api_name = %s AND state = 'published'", name)
    if not pub:
        raise HTTPException(409, "API is not published")
    return {"version": pub["version"], "yaml": "\n".join(_yaml_body(pub["spec"])) + "\n",
            "editable": user.can("api.edit")}


@router.post("/apis/{name}/config")
async def publish_config(name: str, body: ConfigIn, request: Request,
                         user: User = Depends(require("api.edit"))) -> dict:
    """Sửa cấu hình bằng YAML: lưu thành bản nháp rồi đăng, qua đúng các bước như Share as API (quyền nhóm sở hữu,
    trần tài nguyên, kiểm tra breaking change, chạy thử với tham số mẫu của bản đang chạy, commit Git)."""
    pub = await db.fetchrow("SELECT test_params FROM api_version WHERE api_name = %s AND state = 'published'", name)
    if not pub:
        raise HTTPException(409, "API is not published")
    try:
        spec = yaml.safe_load(body.yaml)
    except yaml.YAMLError as e:
        raise HTTPException(400, f"Invalid YAML: {e}") from None
    if not isinstance(spec, dict):
        raise HTTPException(400, "The configuration must be a YAML mapping")
    if spec.get("name", name) != name:
        raise HTTPException(400, "The API name cannot be changed here")
    # clean_spec chỉ giữ các trường đã biết: gõ sai tên trường thì phải báo, không lặng lẽ bỏ
    if unknown := sorted(set(spec) - set(core.ApiSpec.model_fields)):
        raise HTTPException(400, f"Unknown field{'s' if len(unknown) > 1 else ''}: {', '.join(unknown)}")
    try:
        core.ApiSpec.model_validate(tools.clean_spec({**spec, "name": name}))
    except Exception as e:  # noqa: BLE001 - lỗi cấu trúc: trả nguyên văn để người sửa thấy dòng nào sai
        raise HTTPException(400, f"Invalid configuration: {e}") from None
    note = body.note.strip() or "Edited as YAML"
    await save_draft(name, SpecIn(spec=spec, note=note, test_params=pub["test_params"] or {}), request, user)
    return await publish(name, PublishIn(note=note, ack_breaking=body.ack_breaking), request, user)


class RollbackIn(BaseModel):
    version: int
    note: str = ""


@router.post("/apis/{name}/rollback")
async def rollback(name: str, body: RollbackIn, request: Request,
                   user: User = Depends(require("api.publish"))) -> dict:
    """Đưa nội dung một phiên bản đã từng đăng lên lại (thành phiên bản mới, nguồn 'rollback'). Nội dung đó đã
    từng chạy trên production; vẫn kiểm lại SQL và ghi audit."""
    old = await db.fetchrow("SELECT * FROM api_version WHERE api_name = %s AND version = %s", name, body.version)
    if not old or old["state"] not in ("published", "superseded"):
        raise HTTPException(409, "Only previously published versions can be restored")
    async with db.transaction() as c:
        await _api_or_404(name, c, lock=True)
        version = await _next_version(name, c)
        await db.execute("INSERT INTO api_version (api_name, version, spec, yaml, state, source, author, note, "
                         "test_params) VALUES (%s, %s, %s, %s, 'failed', 'rollback', %s, %s, %s)",
                         name, version, old["spec"], old["yaml"], old["author"],
                         f"Rollback to v{body.version}. {body.note}".strip(), db.jsonb(old["test_params"] or {}), conn=c)
    return await _publish(name, version, old["spec"], old["author"], user, f"Rollback to v{body.version}", request,
                          "api.rolled_back", old["test_params"], sr=as_user(user))


class DeprecateIn(BaseModel):
    sunset: Optional[dt.date] = None
    note: str = ""
    undo: bool = False


@router.post("/apis/{name}/deprecate")
async def deprecate(name: str, body: DeprecateIn, request: Request,
                    user: User = Depends(require("api.publish"))) -> dict:
    """Đánh dấu ngừng hỗ trợ (hoặc bỏ đánh dấu): đăng phiên bản mới chỉ đổi stability/sunset. Data API gửi
    Deprecation + Sunset trong mọi phản hồi; trang API hiện hệ thống nào còn gọi để báo trước khi gỡ."""
    pub = await db.fetchrow("SELECT * FROM api_version WHERE api_name = %s AND state = 'published'", name)
    if not pub:
        raise HTTPException(409, "API is not published")
    if body.sunset and body.sunset <= dt.date.today():
        raise HTTPException(400, "Sunset date must be in the future")
    spec = dict(pub["spec"])
    spec.pop("sunset", None)
    if body.undo:
        spec["stability"] = "stable"
    else:
        spec["stability"] = "deprecated"
        if body.sunset:
            spec["sunset"] = body.sunset.isoformat()
    spec = tools.clean_spec(spec)
    async with db.transaction() as c:
        await _api_or_404(name, c, lock=True)
        version = await _next_version(name, c)
        await db.execute("INSERT INTO api_version (api_name, version, spec, yaml, state, source, author, note, "
                         "test_params) VALUES (%s, %s, %s, '', 'failed', 'lifecycle', %s, %s, %s)",
                         name, version, spec, user.username, body.note or ("Deprecation removed" if body.undo
                                                                           else "Deprecated"),
                         db.jsonb(pub["test_params"] or {}), conn=c)
    return await _publish(name, version, spec, pub["author"], user, body.note, request,
                          "api.undeprecated" if body.undo else "api.deprecated", pub["test_params"],
                          sr=as_user(user), regrant=False)  # SQL không đổi: giữ nguyên quyền và nhóm sở hữu


class RuntimeIn(BaseModel):
    """None = bỏ giới hạn đó (timeout về mặc định 60 s)."""
    max_concurrency: Optional[int] = Field(None, ge=1, le=1000)
    timeout_sec: Optional[int] = Field(None, ge=2, le=300)
    mem_mb: Optional[int] = Field(None, ge=16, le=262144)
    dop: Optional[int] = Field(None, ge=1, le=64)
    note: str = ""


@router.post("/apis/{name}/runtime")
async def set_runtime(name: str, body: RuntimeIn, request: Request,
                      user: User = Depends(require("api.publish"))) -> dict:
    """Trần tài nguyên của API (mọi hệ thống cộng lại) và timeout: đăng phiên bản mới chỉ đổi các trường này,
    SQL không đổi. max_concurrency do guard đếm (vượt: 503 API_BUSY); mem_mb, dop là session variable của StarRocks."""
    pub = await db.fetchrow("SELECT * FROM api_version WHERE api_name = %s AND state = 'published'", name)
    if not pub:
        raise HTTPException(409, "API is not published")
    spec = dict(pub["spec"])
    res = {k: getattr(body, k) for k in ("max_concurrency", "dop", "mem_mb") if getattr(body, k) is not None}
    spec.pop("resources", None)
    spec.pop("timeout_sec", None)
    if res:
        spec["resources"] = res
    if body.timeout_sec:
        spec["timeout_sec"] = body.timeout_sec
    before = {"resources": pub["spec"].get("resources") or None, "timeout_sec": pub["spec"].get("timeout_sec") or 60}
    after = {"resources": spec.get("resources"), "timeout_sec": spec.get("timeout_sec") or 60}
    if before == after:
        return {"ok": True, "changed": False}
    spec = tools.clean_spec(spec)
    async with db.transaction() as c:
        await _api_or_404(name, c, lock=True)
        version = await _next_version(name, c)
        await db.execute("INSERT INTO api_version (api_name, version, spec, yaml, state, source, author, note, "
                         "test_params) VALUES (%s, %s, %s, '', 'failed', 'lifecycle', %s, %s, %s)",
                         name, version, spec, user.username, body.note or "Runtime limits changed",
                         db.jsonb(pub["test_params"] or {}), conn=c)
    r = await _publish(name, version, spec, pub["author"], user, body.note or "Runtime limits changed", request,
                       "api.runtime_changed", pub["test_params"], sr=as_user(user), regrant=False)
    return {**r, "changed": True, "before": before, "after": after} if r.get("ok") else r


class RetireIn(BaseModel):
    confirm: str
    note: str = ""


@router.post("/apis/{name}/retire")
async def retire(name: str, body: RetireIn, request: Request, user: User = Depends(require("api.publish"))) -> dict:
    if body.confirm != name:
        raise HTTPException(400, "Type the API name to confirm")
    api = await _api_or_404(name)
    if api["status"] != "published":
        raise HTTPException(409, "API is not published")
    systems = [r["system_code"] for r in await db.fetch("SELECT system_code FROM system_grant WHERE api_name = %s",
                                                        name)]
    async with _publish_lock:
        ok, error, _ = await apply_file(name, None, None, "before-retire", user,
                                        f"Retire {name}" + (f"\n\n{body.note}" if body.note else ""))
        if not ok:
            return tools.err("runtime", f"Data API failed to retire the API. Changes were rolled back: {error}")
        async with db.transaction() as c:
            await db.execute("UPDATE api_version SET state = 'superseded' WHERE api_name = %s AND state = 'published'",
                             name, conn=c)
            await db.execute("DELETE FROM system_grant WHERE api_name = %s", name, conn=c)
            await db.execute("UPDATE api SET status = 'retired', published_version = NULL, updated_at = now(), "
                             "health = NULL WHERE name = %s", name, conn=c)
            await audit.write(user, "api.retired", "api", name, {"revoked_from": systems, "note": body.note},
                              request, conn=c)
    for code in systems:
        await policy.publish_system(code)
    try:  # hệ thống mất API này -> user StarRocks của nó mất các bảng chỉ API này cần
        await access.drop_api_objects(name)
        await access.sync_systems(systems, user.username)
    except core.ApiError:
        log.exception("Chưa thu được quyền StarRocks của các hệ thống từng gọi %s", name)
    return {"ok": True, "revoked_from": systems}


# --------------------------------------------------------------------------- sức khỏe + đối chiếu file


async def health_check(name: Optional[str] = None) -> list[dict]:
    """Chạy thử SQL (LIMIT 0) của các API đã đăng: phát hiện schema drift (view/bảng đổi cột) trước khi bên gọi
    gặp lỗi 500."""
    rows = await db.fetch("SELECT a.name, a.owner_group, a.owner_access, v.spec, v.test_params FROM api a "
                          "JOIN api_version v ON v.api_name = a.name AND v.version = a.published_version "
                          "WHERE a.status = 'published' AND (%s::text IS NULL OR a.name = %s)", name, name)
    out = []
    for r in rows:
        owner = await owner_check(r)
        systems = await access.systems_of(r["name"])
        try:
            # Chạy thử đúng như Data API chạy: bằng user StarRocks của từng hệ thống được cấp. Chưa hệ thống nào thì
            # chạy bằng quyền nhóm sở hữu (vẫn bắt được bảng/view đổi cột).
            if systems:
                if why := await probe_systems(r["spec"], systems):
                    raise core.ApiDefinitionError(why)
                runner = access.system_runner(systems[0])
            elif owner["owner_access"] == "ok":
                runner = access.group_runner(owner["owner_group"])
            else:
                raise core.ApiError(503, "NOT_CHECKED", "No granted system and the owner group has no access, "
                                                         "so there is no identity to run the check")
            status, detail = "ok", None
            if r["test_params"]:
                sample = await tools.run_sample(r["spec"], r["test_params"], runner)
                if not sample["ok"]:
                    status, detail = ("unknown", sample["error"]) if sample["status"] in (503, 504) else \
                        ("error", f"Test case: HTTP {sample['status']} {sample['error']}")
        except core.ApiDefinitionError as e:
            status, detail = "error", str(e)
        except core.ApiError as e:
            status, detail = "unknown", f"{e.body.code}: {e.body.message}"
        await db.execute("UPDATE api SET health = %s, health_detail = %s, health_at = now() WHERE name = %s",
                         status, detail, r["name"])
        out.append({"name": r["name"], "health": status, "detail": detail, **owner})
    return out


async def probe_systems(spec: dict, systems: list[str]) -> Optional[str]:
    """Chạy thử (LIMIT 0) bằng user StarRocks của từng hệ thống. None = mọi hệ thống chạy được; chuỗi = lý do.
    Ranger: policy mới có hiệu lực sau một chu kỳ tải của plugin -> thử lại trong GRANT_PROPAGATION_SEC."""
    api = core.build_api(core.ApiSpec.model_validate(spec))
    for code in systems:
        deadline = asyncio.get_running_loop().time() + S.GRANT_PROPAGATION_SEC
        while True:
            try:
                await run_in_threadpool(core.probe_sql, api, access.system_runner(code))
                break
            except core.ApiDefinitionError as e:
                if asyncio.get_running_loop().time() >= deadline:
                    return f"System {code}, user {core.system_user(code)}: {e}"
                await asyncio.sleep(2)
    return None


async def owner_check(r: dict) -> dict:
    """Nhóm sở hữu còn đọc được dữ liệu của API không. Mất quyền -> 'lost' + cảnh báo, yêu cầu chuyển chủ sở hữu;
    KHÔNG cắt API (user của các hệ thống gọi vẫn giữ quyền đã chốt lúc đăng, bên gọi không bị ảnh hưởng)."""
    group = r.get("owner_group")
    if not group:
        state, detail = "unassigned", "No owner group assigned"
    else:
        try:
            reason = await run_in_threadpool(access.probe_as_group, r["spec"], group)
        except core.ApiError as e:  # StarRocks không sẵn sàng: giữ trạng thái cũ, lần sau kiểm lại
            return {"owner_group": group, "owner_access": r.get("owner_access"),
                    "owner_detail": f"Check unavailable: {e.body.code}"}
        state, detail = ("lost", reason) if reason else ("ok", None)
    if state != r.get("owner_access"):
        if state == "lost":
            log.warning("API %s: nhóm sở hữu %s mất quyền đọc dữ liệu: %s", r["name"], group, detail)
        if state in ("lost", "ok") and r.get("owner_access") is not None:
            await audit.write("system", "api.owner_access_lost" if state == "lost" else "api.owner_access_restored",
                              "api", r["name"], {"owner_group": group, "detail": (detail or "")[:500]})
    await db.execute("UPDATE api SET owner_access = %s, owner_access_detail = %s, owner_access_at = now() "
                     "WHERE name = %s", state, detail, r["name"])
    return {"owner_group": group, "owner_access": state, "owner_detail": detail}


@router.post("/apis/{name}/health")
async def check_health(name: str, user: User = Depends(require("api.read"))) -> dict:
    res = await health_check(name)
    if not res:
        raise HTTPException(409, "API is not published")
    return res[0]


class OwnerIn(BaseModel):
    group: str
    note: str = ""


@router.post("/apis/{name}/owner")
async def transfer_owner(name: str, body: OwnerIn, request: Request,
                         user: User = Depends(require("api.edit"))) -> dict:
    """Chuyển chủ sở hữu sang nhóm khác. Nhóm mới phải đọc được toàn bộ dữ liệu của API; người chuyển phải thuộc
    nhóm mới (quản trị thì không cần). Quyền của các hệ thống gọi không đổi (SQL không đổi)."""
    group = body.group.strip()
    if not access.valid_group(group):
        raise HTTPException(400, "Invalid group name")
    api = await _api_or_404(name)
    pub = await db.fetchrow("SELECT spec FROM api_version WHERE api_name = %s AND state = 'published'", name)
    if api["status"] != "published" or not pub:
        raise HTTPException(409, "API is not published")
    if group not in user.groups and not user.can("api.publish"):
        raise HTTPException(403, f"You are not a member of {group}")
    if reason := await run_in_threadpool(access.probe_as_group, pub["spec"], group):
        raise HTTPException(409, f"Group {group} cannot read the API's data: {reason}")
    await db.execute("UPDATE api SET owner_group = %s, owner_access = 'ok', owner_access_detail = NULL, "
                     "owner_access_at = now(), updated_at = now() WHERE name = %s", group, name)
    await audit.write(user, "api.owner_transferred", "api", name,
                      {"from": api["owner_group"], "to": group, "previous_state": api["owner_access"],
                       "note": body.note}, request)
    return {"ok": True, "owner_group": group}


@router.get("/me/groups")
async def my_groups(user: User = Depends(require("api.edit"))) -> dict:
    """Nhóm người dùng chọn được làm chủ sở hữu (nhóm mặc định trước)."""
    return {"groups": _owner_choices(user), "admin": user.can("api.publish")}


async def provision_access() -> list[str]:
    """Lúc khởi động: ghi lại bảng/view của mọi API đang đăng (API có từ trước, hoặc sửa qua Git), gỡ role dap_api_*
    của cách làm cũ, chọn nhóm sở hữu cho API chưa có, rồi đưa quyền user StarRocks của mọi hệ thống về đúng các API
    được cấp. Ghi audit 'system'."""
    events: list[str] = []
    rows = await db.fetch("SELECT a.name, a.owner_group, v.spec FROM api a JOIN api_version v "
                          "ON v.api_name = a.name AND v.version = a.published_version WHERE a.status = 'published'")
    for r in rows:
        name = r["name"]
        try:
            refs = tools.referenced_objects(r["spec"]["sql"])
            have = await access.current_objects(name)
            if set(have) != set(refs):
                # Loại đối tượng đã ghi lúc đăng (đọc bằng danh tính người đăng) thì giữ; chỉ dò khi tập đối tượng
                # đổi. Ranger: dap_grantor không thấy đối tượng nào -> dò bằng user dò quyền của nhóm sở hữu
                objects = await access.kinds_of(refs, access.group_runner(r["owner_group"])
                                                if access.ranger_mode() and r["owner_group"] else None)
                await access.set_api_objects(name, objects, "system")
                events.append(f"{name}: reads {sorted(objects)}")
            await access.drop_legacy_role(name)
            if not r["owner_group"]:
                for g in S.OWNER_GROUP_CANDIDATES:
                    if not await run_in_threadpool(access.probe_as_group, r["spec"], g):
                        await db.execute("UPDATE api SET owner_group = %s, owner_access = 'ok', "
                                         "owner_access_at = now() WHERE name = %s", g, name)
                        await audit.write("system", "api.owner_set", "api", name,
                                          {"from": None, "to": g, "reason": "adopted existing API"})
                        events.append(f"{name}: owner group {g}")
                        break
                else:
                    events.append(f"{name}: no default group can read the data; owner group required")
        except (ValueError, core.ApiDefinitionError) as e:
            events.append(f"{name}: {e}")
        except core.ApiError as e:
            events.append(f"{name}: StarRocks unavailable ({e.body.code}), retry on next start")
    for r in await db.fetch("SELECT code FROM system ORDER BY code"):
        try:
            res = await access.sync_system(r["code"], "system")
            if res["granted"] or res["revoked"]:
                events.append(f"system {r['code']}: user {res['db_user']} granted {res['granted']}, revoked {res['revoked']}")
        except core.ApiError as e:
            events.append(f"system {r['code']}: StarRocks access sync failed ({e.body.code})")
    return events


async def sync_from_files() -> list[str]:
    """Đối chiếu apis/ với DB lúc khởi động. File mới hoặc khác bản đang đăng (sửa qua Git) -> nhập thành phiên
    bản mới; API đang đăng mà mất file -> ghi lại file từ DB."""
    events: list[str] = []
    try:
        files = await store.list()
    except (StoreError, OSError) as e:   # kho chưa sẵn sàng (Gitea đang khởi động): bỏ qua lần đối chiếu này
        return [f"store unavailable, skipped: {e}"]
    seen: set[str] = set()
    for fname, text in files.items():
        try:
            spec = tools.clean_spec(yaml.safe_load(text))
            core.ApiSpec.model_validate(spec)
        except Exception as e:  # file hỏng: Data API cũng sẽ từ chối, chỉ báo
            events.append(f"{fname}: unreadable: {str(e)[:200]}")
            continue
        name = spec["name"]
        seen.add(name)
        api = await db.fetchrow("SELECT * FROM api WHERE name = %s", name)
        pub = await db.fetchrow("SELECT * FROM api_version WHERE api_name = %s AND state = 'published'", name)
        if pub and pub["yaml"] == text:
            continue
        async with db.transaction() as c:
            if api is None:
                await db.execute("INSERT INTO api (name, path, grp, owner, summary, status, created_by) "
                                 "VALUES (%s, %s, %s, %s, %s, 'published', 'file')",
                                 name, spec["path"], spec.get("group"), spec.get("owner"), spec.get("summary"),
                                 conn=c)
            version = await _next_version(name, c)
            await db.execute("UPDATE api_version SET state = 'superseded' WHERE api_name = %s AND state = 'published'",
                             name, conn=c)
            await db.execute("INSERT INTO api_version (api_name, version, spec, yaml, state, source, author, note, "
                             "reviewer, reviewed_at, published_at) VALUES (%s, %s, %s, %s, 'published', 'file', "
                             "'file', %s, 'file', now(), now())",
                             name, version, spec, text, f"Imported from {fname}", conn=c)
            await db.execute("UPDATE api SET status = 'published', published_version = %s, path = %s, grp = %s, "
                             "owner = %s, summary = %s, updated_at = now() WHERE name = %s",
                             version, spec["path"], spec.get("group"), spec.get("owner"), spec.get("summary"), name,
                             conn=c)
            await audit.write("system", "api.imported_from_file", "api", name, {"file": fname, "version": version},
                              conn=c)
        events.append(f"{name}: imported v{version} from {fname}")
    for r in await db.fetch("SELECT a.name, v.yaml FROM api a JOIN api_version v ON v.api_name = a.name "
                            "AND v.state = 'published' WHERE a.status = 'published'"):
        if r["name"] not in seen:
            try:
                await store.write(f"{r['name']}.yaml", r["yaml"], f"Restore {r['name']} from the DAP database",
                                  _author(None), "restore")
            except (StoreError, OSError) as e:
                events.append(f"{r['name']}: restore failed: {e}")
                continue
            await audit.write("system", "api.file_restored", "api", r["name"], {})
            events.append(f"{r['name']}: file rewritten from DB")
    return events


@router.get("/runtime")
async def runtime(user: User = Depends(require("api.read"))) -> dict:
    st = await runtime_status(6)
    return {"reachable": st["reachable"], "error": st.get("error"),
            "workers": [{"pid": pid, "fingerprint": w["fingerprint"], "apis": len(w["apis"]),
                         "loaded_at": w["loaded_at"], "last_error": w["last_error"]}
                        for pid, w in st["workers"].items()]}
