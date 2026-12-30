"""Xuất kết quả trong SSA (My Exports): người dùng chạy một API đã được duyệt với disposition=export ngay trên SSA,
xem trạng thái và tải file bằng phiên đăng nhập của mình (không cần client_credentials).

Dùng chung hàng đợi và worker với Data API (app/export.py): job tạo ở đây chạy y như job tạo qua
GET <api>?disposition=export — EXECUTE AS chính người dùng, Ranger lọc dòng / che cột theo người đó. Chỉ khác chỗ gọi:
không áp danh sách IP của quyền (IP là của hệ thống gọi API; ở đây người dùng thao tác trực tiếp trong SSA).
"""

import logging
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ValidationError
from starlette.background import BackgroundTask

from app import export as xp
from app import main as core

from . import audit, db
from . import settings as S
from .auth import User, require

log = logging.getLogger("dapi.exports")
router = APIRouter(prefix="/portal/api", tags=["exports"])
_CONTROL = ("disposition", "format", "wait_timeout")


def _http(e: xp.ExportError) -> HTTPException:
    return HTTPException(e.status, e.message + (f". {e.hint}" if e.hint else ""), headers=e.headers or None)


def _view(job: dict) -> dict:
    v = xp.view(job, S.PUBLIC_API_URL)            # status_url / url của file: đường gọi bằng client_credentials
    base = f"/portal/api/me/exports/{job['id']}"
    v.update(user=job["user"], source=job.get("source"), timing=job.get("timing") or {},
             portal_url=base, files=[{**f, "api_url": f["url"], "url": f"{base}/files/{f['index']}"}
                                     for f in v["files"]])
    return v


def _limits() -> dict:
    return {"max_active": xp.MAX_ACTIVE_PER_USER, "ttl_hours": xp.RESULT_TTL_SEC // 3600,
            "formats": list(xp.FORMATS), "max_rows": xp.MAX_ROWS or None}


async def _own(job_id: str, user: User) -> dict:
    try:
        job = await xp.get(job_id)
    except xp.ExportError as e:
        raise _http(e) from None
    if not job or (job["user"] != user.username and not user.can("grant.manage")):
        raise HTTPException(404, "Export not found or expired")
    return job


class ExportIn(BaseModel):
    api: str
    params: dict[str, Any] = {}
    format: Literal["parquet", "csv"] = "parquet"


@router.get("/me/exports")
async def my_exports(user: User = Depends(require("client.self"))) -> dict:
    if not xp.ENABLED:
        return {"enabled": False, "items": [], "limits": _limits()}
    try:
        jobs = await xp.list_user(user.username)
    except xp.ExportError as e:
        raise _http(e) from None
    return {"enabled": True, "items": [_view(j) for j in jobs], "limits": _limits()}


@router.post("/me/exports")
async def create_export(body: ExportIn, request: Request, user: User = Depends(require("client.self"))) -> dict:
    if not xp.ENABLED:
        raise HTTPException(404, "Export is not enabled")
    if not await db.fetchrow("SELECT 1 FROM user_grant WHERE username = %s AND api_name = %s",
                             user.username, body.api):
        raise HTTPException(403, f"You have not been granted access to {body.api}")
    row = await db.fetchrow("SELECT v.spec FROM api a JOIN api_version v ON v.api_name = a.name "
                            "AND v.version = a.published_version WHERE a.name = %s AND a.status = 'published'",
                            body.api)
    if not row:
        raise HTTPException(404, f"{body.api} is not published")
    api = core.build_api(core.ApiSpec.model_validate(row["spec"]))
    if api.spec.delivery_mode == "sync":
        raise HTTPException(400, f"{body.api} does not offer file export. Call the API to get its rows")
    params = {k: v for k, v in body.params.items() if k not in _CONTROL and v not in ("", None)}
    try:
        values = api.query_model.model_validate(params).model_dump()
    except ValidationError as e:
        raise HTTPException(400, "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors())) \
            from None
    for k in _CONTROL:
        values.pop(k, None)
    try:
        core._check_date_range(api.spec, values)
    except core.ApiError as e:
        raise HTTPException(e.status, e.body.message) from None
    sql, args = core.export_sql(api, values)
    job = xp.new_job(user=user.username, api=body.api, sql=sql, args=args, fmt=body.format, params=values,
                     source="ssa")
    try:
        await xp.submit(job)
    except xp.ExportError as e:
        raise _http(e) from None
    await audit.write(user, "export.created", "api", body.api, {"job": job["id"], "format": body.format}, request)
    return _view(job)


@router.get("/me/exports/{job_id}")
async def get_export(job_id: str, user: User = Depends(require("client.self"))) -> dict:
    return _view(await _own(job_id, user))


@router.post("/me/exports/{job_id}/cancel")
async def cancel_export(job_id: str, request: Request, user: User = Depends(require("client.self"))) -> dict:
    """Chủ job, hoặc admin (grant.manage) hủy job của bất kỳ ai."""
    job = await _own(job_id, user)
    try:
        job, done = await xp.cancel(job, user.username)
    except xp.ExportError as e:
        raise _http(e) from None
    await audit.write(user, "export.cancelled", "api", job["api"],
                      {"job": job_id, "owner": job["user"], "was": "PENDING" if done else "RUNNING"}, request)
    return {**_view(job), "cancel_pending": not done}


@router.get("/me/exports/{job_id}/files/{index}")
async def download_export(job_id: str, index: int, user: User = Depends(require("client.self"))):
    job = await _own(job_id, user)
    files = job.get("files") or []
    if job["status"] != xp.SUCCEEDED or not 0 <= index < len(files):
        raise HTTPException(404, "File not available")
    try:
        resp = await xp.open_object(files[index]["key"])
    except xp.ExportError as e:
        raise _http(e) from None
    media, ext = xp.FORMATS[job["format"]]
    headers = {"Content-Disposition": f'attachment; filename="{job["api"]}-{job_id}-{index}.{ext}"'}
    if resp.headers.get("content-length"):
        headers["Content-Length"] = resp.headers["content-length"]
    return StreamingResponse(resp.aiter_bytes(1 << 18), media_type=media, headers=headers,
                             background=BackgroundTask(resp.aclose))


@router.get("/exports")
async def list_exports(username: str = "", user: User = Depends(require("grant.manage"))) -> dict:
    """Admin: mọi job còn hạn (mọi người, hoặc một người)."""
    if not xp.ENABLED:
        return {"enabled": False, "items": []}
    try:
        jobs = await (xp.list_user(username) if username else xp.list_all())
    except xp.ExportError as e:
        raise _http(e) from None
    return {"enabled": True, "items": [_view(j) for j in jobs], "limits": _limits()}
