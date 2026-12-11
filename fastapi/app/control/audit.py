"""Nhật ký thao tác: mọi thay đổi trong control plane ghi một dòng (ai, vai trò, làm gì, trên đối tượng nào, chi
tiết trước/sau). Bảng chỉ cho ghi thêm (trigger chặn UPDATE/DELETE). Không bao giờ ghi secret hay token."""

from typing import Any, Optional

from fastapi import APIRouter, Depends, Request

from . import db
from .auth import User, require

router = APIRouter(prefix="/portal/api/audit", tags=["audit"])


async def write(actor: User | str, action: str, target_type: str, target_id: str,
                detail: Optional[dict[str, Any]] = None, request: Optional[Request] = None, conn=None) -> None:
    name = actor.username if isinstance(actor, User) else actor
    roles = actor.roles if isinstance(actor, User) else []
    ip = request.client.host if request and request.client else None
    await db.execute("INSERT INTO audit_log (actor, roles, action, target_type, target_id, detail, ip) "
                     "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                     name, roles, action, target_type, target_id, db.jsonb(detail or {}), ip, conn=conn)


@router.get("")
async def list_audit(limit: int = 200, action: str = "", actor: str = "", target: str = "",
                     user: User = Depends(require("audit.read"))) -> dict:
    limit = max(1, min(limit, 1000))
    rows = await db.fetch(
        "SELECT id, ts, actor, roles, action, target_type, target_id, detail, ip FROM audit_log "
        "WHERE (%s = '' OR action LIKE %s) AND (%s = '' OR actor = %s) AND (%s = '' OR target_id = %s) "
        "ORDER BY id DESC LIMIT %s",
        action, action + "%", actor, actor, target, target, limit)
    return {"items": rows}
