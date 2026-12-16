"""Việc nền của control plane (chạy trong 1 process portal)."""

import asyncio
import logging

from . import access, apis, audit, db, policy, usage
from . import settings as S
from .kc import KeycloakError, kc

log = logging.getLogger("dap.jobs")


async def expire_credentials() -> None:
    """Credential 'expiring' quá hạn -> 'revoked' + tắt client Keycloak. Data API đã tự chặn theo 'exp' trong
    chính sách đúng thời điểm; job này chỉ dọn trạng thái."""
    rows = await db.fetch("UPDATE credential SET status = 'revoked', revoked_at = now(), revoked_by = 'system' "
                          "WHERE status = 'expiring' AND expires_at <= now() RETURNING client_id, kc_id, system_code")
    for r in rows:
        await audit.write("system", "system.credential_expired", "system", r["system_code"],
                          {"client_id": r["client_id"]})
        await policy.publish_system(r["system_code"])
    # Bảo đảm mọi credential đã thu hồi đều bị tắt trong Keycloak (lần tắt trước có thể lỗi)
    for r in await db.fetch("SELECT client_id, kc_id FROM credential WHERE status = 'revoked' "
                            "AND revoked_at > now() - interval '1 day'"):
        try:
            await kc.set_enabled(r["kc_id"], r["client_id"], False)
        except KeycloakError as e:
            log.warning("Chưa tắt được %s: %s", r["client_id"], e)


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
    # Đưa quyền user StarRocks của mọi hệ thống về đúng API được cấp (sửa lệch nếu lần cấp/thu trước lỗi)
    for r in await db.fetch("SELECT code FROM system ORDER BY code"):
        try:
            await access.sync_system(r["code"], "system")
        except Exception:  # noqa: BLE001
            log.exception("Chưa đồng bộ được quyền StarRocks của hệ thống %s", r["code"])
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
        asyncio.create_task(_loop("expire", 30, expire_credentials)),
        asyncio.create_task(_loop("health", S.HEALTH_INTERVAL_SEC, _health)),
        asyncio.create_task(_loop("retention", 3600, _retention)),
    ]
