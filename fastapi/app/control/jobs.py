"""Việc nền của control plane (chạy trong 1 process portal)."""

import asyncio
import logging

from starlette.concurrency import run_in_threadpool

from app import main as core

from . import access, apis, clients, db, policy, usage
from . import settings as S

log = logging.getLogger("dapi.jobs")


async def sweep_pools() -> None:
    """Pool StarRocks trong portal (core.db: danh mục bảng): đóng khi không dùng quá STARROCKS_POOL_IDLE_SEC. Data API
    chạy vòng dọn riêng trong lifespan của nó."""
    await run_in_threadpool(core.sweep_idle_pools)


async def _loop(name: str, interval: float, fn) -> None:
    while True:
        try:
            await fn()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("Job %s lỗi", name)
        await asyncio.sleep(interval)


async def _health() -> None:
    # Đưa quyền StarRocks (Ranger) của mọi người dùng về đúng các API được duyệt (sửa lệch nếu lần cấp/thu trước lỗi,
    # hoặc policy bị sửa tay trên Ranger)
    for r in await db.fetch("SELECT username FROM user_grant UNION SELECT username FROM user_access ORDER BY 1"):
        try:
            await access.sync_user(r["username"], "system")
        except Exception:  # noqa: BLE001
            log.exception("Chưa đồng bộ được quyền StarRocks của %s", r["username"])
    res = await apis.health_check()
    bad = [r for r in res if r["health"] == "error"]
    if bad:
        log.warning("API lỗi khi kiểm sức khỏe: %s", [(r["name"], r["detail"]) for r in bad])


async def _retention() -> None:
    await db.execute("DELETE FROM usage_event WHERE ts < now() - make_interval(days => %s)", S.USAGE_RETENTION_DAYS)


def start() -> list[asyncio.Task]:
    return [
        asyncio.create_task(usage.consume_forever()),
        asyncio.create_task(_loop("reconcile", 60, policy.reconcile)),
        asyncio.create_task(_loop("clients", 120, clients.ensure_all)),
        asyncio.create_task(_loop("keycloak-clients", 3600, clients.cleanup_keycloak)),
        asyncio.create_task(_loop("pools", core.POOL_SWEEP_INTERVAL_SEC, sweep_pools)),
        asyncio.create_task(_loop("health", S.HEALTH_INTERVAL_SEC, _health)),
        asyncio.create_task(_loop("retention", 3600, _retention)),
    ]
