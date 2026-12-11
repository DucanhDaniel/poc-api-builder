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
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from app import apitools as tools
from app import main as core

from . import audit, db, policy
from . import settings as S
from .auth import User, require
from .rt import http

log = logging.getLogger("dap.apis")
router = APIRouter(prefix="/portal/api", tags=["apis"])
_publish_lock = asyncio.Lock()

OPEN_STATES = ("draft", "in_review", "rejected")   # in_review/rejected: chỉ còn trong dữ liệu cũ


# --------------------------------------------------------------------------- file + runtime


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _write_atomic(path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")  # không khớp *.y*ml nên Data API không đọc phải file ghi dở
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _backup(fname: str, action: str) -> Optional[str]:
    src = S.API_DIR / fname
    if not src.exists():
        return None
    stamp = _now().strftime("%Y%m%dT%H%M%SZ")
    dst = S.HISTORY_DIR / f"{src.stem}.{stamp}.{action}{src.suffix}"
    try:
        _write_atomic(dst, src.read_text(encoding="utf-8"))
    except OSError as e:  # lịch sử nằm cả trong DB, mất bản sao file không chặn việc đăng
        log.warning("Không ghi được bản sao %s: %s", dst, e)
        return None
    return dst.name


def render_published(spec: dict, version: int, author: str, publisher: str, note: str = "") -> str:
    head = (f"# Data API Platform: {spec['name']} v{version}\n"
            f"# Soạn: {author}; đăng: {publisher} lúc {_now():%Y-%m-%d %H:%M UTC}\n")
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
            last, streak = f"Không hỏi được Data API: {e}", 0
            await asyncio.sleep(0.5)
            continue
        if d.get("last_error"):
            return False, d["last_error"]
        ok = (d["apis"].get(name) == path) if path else (name not in d["apis"])
        streak = streak + 1 if ok else 0
        if streak >= 6:
            return True, ""
        await asyncio.sleep(0.25 if ok else 0.5)
    return False, last or f"Data API chưa nạp xong sau {S.PUBLISH_WAIT_SEC:.0f}s"


async def apply_file(name: str, text: Optional[str], expect_path: Optional[str], action: str) -> tuple[bool, str]:
    """Ghi (text) hoặc xóa (text=None) file của API rồi chờ Data API nạp. Thất bại -> trả file về như cũ."""
    fname = tools.file_of(S.API_DIR, name) or f"{name}.yaml"
    target = S.API_DIR / fname
    before = target.read_text(encoding="utf-8") if target.exists() else None
    _backup(fname, action)
    if text is None:
        if target.exists():
            target.unlink()
    else:
        _write_atomic(target, text)
    ok, error = await wait_live(name, expect_path)
    if not ok:
        if before is None:
            target.unlink(missing_ok=True)
        else:
            _write_atomic(target, before)
        log.error("Hoàn tác %s %s: %s", action, name, error)
    return ok, error


# --------------------------------------------------------------------------- truy vấn


async def _api_or_404(name: str, conn=None, lock: bool = False) -> dict:
    row = await db.fetchrow("SELECT * FROM api WHERE name = %s" + (" FOR UPDATE" if lock else ""), name, conn=conn)
    if not row:
        raise HTTPException(404, f"Không có API {name}")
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
                                  "check_result")}


@router.get("/apis")
async def list_apis(user: User = Depends(require("api.read"))) -> dict:
    rows = await db.fetch("""
        SELECT a.*, o.version AS open_version, o.state AS open_state, o.author AS open_author,
               (SELECT count(*) FROM system_grant g WHERE g.api_name = a.name) AS systems,
               (SELECT count(*) FROM usage_event u WHERE u.api_name = a.name AND u.ts > now() - interval '24 hours'
                  AND u.status < 400) AS calls_24h
        FROM api a LEFT JOIN api_version o ON o.api_name = a.name AND o.state IN ('draft','in_review','rejected')
        ORDER BY a.status = 'retired', a.name""")
    return {"items": rows}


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
    return {"api": api, "versions": [_summary(v) for v in versions], "systems": systems,
            "open": open_v, "published": pub_v, "breaking": breaking}


@router.get("/apis/{name}/versions/{version}")
async def get_version(name: str, version: int, user: User = Depends(require("api.read"))) -> dict:
    v = await db.fetchrow("SELECT * FROM api_version WHERE api_name = %s AND version = %s", name, version)
    if not v:
        raise HTTPException(404, "Không có phiên bản này")
    return v


def _yaml_body(spec: dict) -> list[str]:
    return yaml.dump(spec, Dumper=tools._Dumper, sort_keys=False, allow_unicode=True, width=120).splitlines()


@router.get("/apis/{name}/diff")
async def diff(name: str, a: int, b: int, user: User = Depends(require("api.read"))) -> dict:
    rows = {r["version"]: r for r in await db.fetch(
        "SELECT version, spec FROM api_version WHERE api_name = %s AND version = ANY(%s)", name, [a, b])}
    if a not in rows or b not in rows:
        raise HTTPException(404, "Không có phiên bản này")
    lines = list(difflib.unified_diff(_yaml_body(rows[a]["spec"]), _yaml_body(rows[b]["spec"]),
                                      f"v{a}", f"v{b}", lineterm="", n=3))
    return {"diff": "\n".join(lines), "changed": bool(lines)}


# --------------------------------------------------------------------------- soạn


class SqlIn(BaseModel):
    sql: str
    param_types: dict[str, str] = {}


class SpecIn(BaseModel):
    spec: dict
    note: str = ""
    test_params: dict[str, Any] = {}


class PreviewIn(BaseModel):
    spec: dict
    params: dict[str, Any] = {}


async def _db_conflicts(spec: dict) -> Optional[str]:
    if spec.get("path"):
        other = await db.fetchrow("SELECT name FROM api WHERE path = %s AND name <> %s AND status <> 'retired'",
                                  spec["path"], spec.get("name", ""))
        if other:
            return f"path {spec['path']} đang thuộc API {other['name']}"
    return None


async def full_check(spec: dict, author: str, test_params: dict[str, Any]) -> dict:
    """Kiểm đầy đủ trước khi đăng: cấu trúc, trùng path (file + DB), LIMIT 0, rồi chạy thật với
    tham số mẫu (bắt buộc với API có tham số bắt buộc)."""
    if msg := await _db_conflicts(spec):
        return tools.err("conflict", msg)
    result = await run_in_threadpool(tools.check_spec, spec, author)
    if not result["ok"]:
        return result
    required = [n for n, p in (spec.get("params") or {}).items() if p.get("required")]
    if missing := [n for n in required if test_params.get(n) in (None, "")]:
        return tools.err("test", f"Thiếu tham số mẫu cho {missing}: chạy thử ở bước 3 rồi lưu lại")
    sample = await tools.run_sample(spec, test_params)
    if not sample["ok"]:
        return tools.err("test", f"Chạy thử với tham số mẫu lỗi: HTTP {sample['status']} {sample['error']}")
    result["sample"] = sample
    return result


@router.post("/analyze")
async def analyze(body: SqlIn, user: User = Depends(require("api.edit"))) -> dict:
    return await run_in_threadpool(tools.analyze_sql, body.sql, body.param_types)


@router.post("/check")
async def check(body: SpecIn, user: User = Depends(require("api.edit"))) -> dict:
    return await full_check(tools.clean_spec(body.spec), user.username, body.test_params)


@router.get("/catalog")
async def catalog(user: User = Depends(require("api.edit"))) -> dict:
    return {"schemas": await run_in_threadpool(tools.catalog_tables)}


@router.get("/catalog/columns")
async def catalog_columns(table: str, user: User = Depends(require("api.edit"))) -> dict:
    try:
        return {"table": table, "columns": await run_in_threadpool(tools.catalog_columns, table)}
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"Không đọc được cột: {str(e)[:200]}") from None


@router.post("/preview")
async def preview(body: PreviewIn, user: User = Depends(require("api.edit"))) -> dict:
    t0 = asyncio.get_running_loop().time()
    res = await tools.preview(body.spec, body.params)
    res["ms"] = round((asyncio.get_running_loop().time() - t0) * 1000, 1)
    return res


@router.put("/apis/{name}/draft")
async def save_draft(name: str, body: SpecIn, request: Request, user: User = Depends(require("api.edit"))) -> dict:
    if not re.match(r"^[a-z][a-z0-9_]*$", name):
        raise HTTPException(400, "Tên API chỉ gồm chữ thường, số, '_' và bắt đầu bằng chữ")
    spec = tools.clean_spec({**body.spec, "name": name})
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
        await audit.write(user, "api.draft_saved", "api", name, {"version": version, "created": created},
                          request, conn=c)
    return {"ok": True, "version": version}


@router.delete("/apis/{name}/draft")
async def discard_draft(name: str, request: Request, user: User = Depends(require("api.edit"))) -> dict:
    async with db.transaction() as c:
        api = await _api_or_404(name, c, lock=True)
        open_v = await _open_version(name, conn=c)
        if not open_v:
            raise HTTPException(404, "Không có bản nháp")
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
    model_config = {"extra": "ignore"}


async def _publish(name: str, version: int, spec: dict, author: str, actor: User, note: str,
                   request: Request, source_action: str, test_params: dict | None = None) -> dict:
    """Kiểm lại -> ghi file -> chờ Data API nạp -> ghi nhận. Trả {"ok": bool, ...}."""
    async with _publish_lock:
        result = await full_check(spec, author, test_params or {})
        if not result["ok"]:
            await db.execute("UPDATE api_version SET check_result = %s WHERE api_name = %s AND version = %s",
                             {**result, "at": _now().isoformat()}, name, version)
            return result
        text = render_published(result["spec"], version, author, actor.username, note)
        ok, error = await apply_file(name, text, result["spec"]["path"], "before-publish")
        if not ok:
            await db.execute("UPDATE api_version SET check_result = %s WHERE api_name = %s AND version = %s",
                             {"ok": False, "stage": "runtime", "error": error, "at": _now().isoformat()},
                             name, version)
            await audit.write(actor, "api.publish_failed", "api", name, {"version": version, "error": error[:500]},
                              request)
            return tools.err("runtime", f"Data API không nạp được bản mới, đã hoàn tác: {error}")
        async with db.transaction() as c:
            await db.execute("UPDATE api_version SET state = 'superseded' WHERE api_name = %s AND state = 'published'",
                             name, conn=c)
            await db.execute("UPDATE api_version SET state = 'published', yaml = %s, published_at = now(), "
                             "reviewer = %s, reviewed_at = COALESCE(reviewed_at, now()), "
                             "review_note = COALESCE(NULLIF(%s, ''), review_note), check_result = %s "
                             "WHERE api_name = %s AND version = %s",
                             text, actor.username, note, {"ok": True, "at": _now().isoformat()}, name, version,
                             conn=c)
            sp = result["spec"]
            await db.execute("UPDATE api SET status = 'published', published_version = %s, path = %s, grp = %s, "
                             "owner = %s, summary = %s, updated_at = now(), health = 'ok', health_detail = NULL, "
                             "health_at = now() WHERE name = %s",
                             version, sp["path"], sp.get("group"), sp.get("owner"), sp.get("summary"), name, conn=c)
            await audit.write(actor, source_action, "api", name, {"version": version, "author": author,
                                                                  "path": sp["path"]}, request, conn=c)
        await policy.publish_systems_using(name)
        return {"ok": True, "version": version, "path": result["spec"]["path"]}


@router.post("/apis/{name}/publish")
async def publish(name: str, body: PublishIn, request: Request, user: User = Depends(require("api.edit"))) -> dict:
    """Đăng bản nháp đã lưu: kiểm đầy đủ (kể cả chạy thử với tham số mẫu) -> ghi YAML -> chờ Data API nạp."""
    await _api_or_404(name)
    open_v = await _open_version(name)
    if not open_v:
        raise HTTPException(409, "Không có bản nháp để đăng: lưu nháp trước")
    pub = await db.fetchrow("SELECT spec FROM api_version WHERE api_name = %s AND state = 'published'", name)
    breaking = tools.breaking_changes(pub["spec"], open_v["spec"]) if pub else []
    if breaking and not body.ack_breaking:
        raise HTTPException(409, {"code": "BREAKING_CHANGE", "changes": breaking,
                                  "message": "Bản mới làm vỡ bên đang gọi, cần xác nhận: " + "; ".join(breaking)})
    note = body.note.strip() or (open_v["note"] or "")
    res = await _publish(name, open_v["version"], open_v["spec"], open_v["author"], user, note, request,
                         "api.published", open_v["test_params"])
    if res.get("ok") and breaking:
        await audit.write(user, "api.breaking_acknowledged", "api", name,
                          {"version": open_v["version"], "changes": breaking}, request)
    return res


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
        raise HTTPException(409, "Chỉ quay về được phiên bản đã từng đăng")
    async with db.transaction() as c:
        await _api_or_404(name, c, lock=True)
        version = await _next_version(name, c)
        await db.execute("INSERT INTO api_version (api_name, version, spec, yaml, state, source, author, note, "
                         "test_params) VALUES (%s, %s, %s, %s, 'failed', 'rollback', %s, %s, %s)",
                         name, version, old["spec"], old["yaml"], old["author"],
                         f"Quay về v{body.version}. {body.note}".strip(), db.jsonb(old["test_params"] or {}), conn=c)
    return await _publish(name, version, old["spec"], old["author"], user, f"Quay về v{body.version}", request,
                          "api.rolled_back", old["test_params"])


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
        raise HTTPException(409, "API chưa đăng")
    if body.sunset and body.sunset <= dt.date.today():
        raise HTTPException(400, "Ngày sunset phải ở tương lai")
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
                         name, version, spec, user.username, body.note or ("Bỏ đánh dấu ngừng hỗ trợ" if body.undo
                                                                           else "Ngừng hỗ trợ"),
                         db.jsonb(pub["test_params"] or {}), conn=c)
    return await _publish(name, version, spec, pub["author"], user, body.note, request,
                          "api.undeprecated" if body.undo else "api.deprecated", pub["test_params"])


class RetireIn(BaseModel):
    confirm: str
    note: str = ""


@router.post("/apis/{name}/retire")
async def retire(name: str, body: RetireIn, request: Request, user: User = Depends(require("api.publish"))) -> dict:
    if body.confirm != name:
        raise HTTPException(400, "Gõ đúng tên API để xác nhận gỡ")
    api = await _api_or_404(name)
    if api["status"] != "published":
        raise HTTPException(409, "API không ở trạng thái đã đăng")
    systems = [r["system_code"] for r in await db.fetch("SELECT system_code FROM system_grant WHERE api_name = %s",
                                                        name)]
    async with _publish_lock:
        ok, error = await apply_file(name, None, None, "before-retire")
        if not ok:
            return tools.err("runtime", f"Data API chưa gỡ được API, đã hoàn tác: {error}")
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
    return {"ok": True, "revoked_from": systems}


# --------------------------------------------------------------------------- sức khỏe + đối chiếu file


async def health_check(name: Optional[str] = None) -> list[dict]:
    """Chạy thử SQL (LIMIT 0) của các API đã đăng: phát hiện schema drift (view/bảng đổi cột) trước khi bên gọi
    gặp lỗi 500."""
    rows = await db.fetch("SELECT a.name, v.spec, v.test_params FROM api a JOIN api_version v ON v.api_name = a.name "
                          "AND v.version = a.published_version WHERE a.status = 'published' "
                          "AND (%s::text IS NULL OR a.name = %s)", name, name)
    out = []
    for r in rows:
        try:
            await run_in_threadpool(core.probe_sql, core.build_api(core.ApiSpec.model_validate(r["spec"])))
            status, detail = "ok", None
            if r["test_params"]:
                sample = await tools.run_sample(r["spec"], r["test_params"])
                if not sample["ok"]:
                    status, detail = ("unknown", sample["error"]) if sample["status"] in (503, 504) else \
                        ("error", f"Test mẫu: HTTP {sample['status']} {sample['error']}")
        except core.ApiDefinitionError as e:
            status, detail = "error", str(e)
        except core.ApiError as e:
            status, detail = "unknown", f"{e.body.code}: {e.body.message}"
        await db.execute("UPDATE api SET health = %s, health_detail = %s, health_at = now() WHERE name = %s",
                         status, detail, r["name"])
        out.append({"name": r["name"], "health": status, "detail": detail})
    return out


@router.post("/apis/{name}/health")
async def check_health(name: str, user: User = Depends(require("api.read"))) -> dict:
    res = await health_check(name)
    if not res:
        raise HTTPException(409, "API chưa đăng")
    return res[0]


async def sync_from_files() -> list[str]:
    """Đối chiếu apis/ với DB lúc khởi động. File mới hoặc khác bản đang đăng (sửa qua Git) -> nhập thành phiên
    bản mới; API đang đăng mà mất file -> ghi lại file từ DB."""
    events: list[str] = []
    files = tools.yaml_files(S.API_DIR)
    seen: set[str] = set()
    for fname, text in files.items():
        try:
            spec = tools.clean_spec(yaml.safe_load(text))
            core.ApiSpec.model_validate(spec)
        except Exception as e:  # file hỏng: Data API cũng sẽ từ chối, chỉ báo
            events.append(f"{fname}: không đọc được ({str(e)[:200]})")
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
                             name, version, spec, text, f"Nhập từ {fname}", conn=c)
            await db.execute("UPDATE api SET status = 'published', published_version = %s, path = %s, grp = %s, "
                             "owner = %s, summary = %s, updated_at = now() WHERE name = %s",
                             version, spec["path"], spec.get("group"), spec.get("owner"), spec.get("summary"), name,
                             conn=c)
            await audit.write("system", "api.imported_from_file", "api", name, {"file": fname, "version": version},
                              conn=c)
        events.append(f"{name}: nhập v{version} từ {fname}")
    for r in await db.fetch("SELECT a.name, v.yaml FROM api a JOIN api_version v ON v.api_name = a.name "
                            "AND v.state = 'published' WHERE a.status = 'published'"):
        if r["name"] not in seen:
            _write_atomic(S.API_DIR / f"{r['name']}.yaml", r["yaml"])
            await audit.write("system", "api.file_restored", "api", r["name"], {})
            events.append(f"{r['name']}: ghi lại file từ DB")
    return events


@router.get("/runtime")
async def runtime(user: User = Depends(require("api.read"))) -> dict:
    st = await runtime_status(6)
    return {"reachable": st["reachable"], "error": st.get("error"),
            "workers": [{"pid": pid, "fingerprint": w["fingerprint"], "apis": len(w["apis"]),
                         "loaded_at": w["loaded_at"], "last_error": w["last_error"]}
                        for pid, w in st["workers"].items()]}
