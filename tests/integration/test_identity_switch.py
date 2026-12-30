"""Pool StarRocks dùng chung: một kết nối phục vụ lần lượt nhiều người gọi, không ai được dùng quyền của người trước.
Cần StarRocks thật (chế độ ranger, cổng 9030 có TLS) với hai người: ALLOWED đọc được bảng TABLE, DENIED thì không. Chỉ đọc.
  docker run --rm --network poc-data-api-net -v "$PWD/dapi/app:/app/app:ro" -v "$PWD/tests:/tests:ro" \\
    -v poc-data-api_pki:/pki:ro -e STARROCKS_SSL_CA=/pki/ca.crt -e STARROCKS_USER=root poc-data-api/dapi:local \\
    python /tests/integration/test_identity_switch.py -v
(root: tài khoản local được impersonate mọi người; trên stack thật là dapi_runner, chỉ những người đã được duyệt)"""
import asyncio
import collections
import faulthandler
import os
import random
import sys
import time
import unittest
from unittest import mock

import mysql.connector

sys.path.insert(0, "/app")
os.environ["STARROCKS_IMPERSONATE"] = "true"
os.environ.setdefault("API_STARTUP_LOAD", "false")

from app import main as core  # noqa: E402

ALLOWED, DENIED = os.getenv("T_ALLOWED", "an.nguyen"), os.getenv("T_DENIED", "cuong.le")
TABLE = os.getenv("T_TABLE", "iceberg_catalog.telecom.cdr_detail")
BOTH = os.getenv("T_TABLE_BOTH", "iceberg_catalog.telecom.cdr_daily")   # cả hai cùng đọc được


def reads(user, table=TABLE, pool=None):
    """Đọc như một request thật: 'ok' hoặc mã lỗi Data API trả."""
    try:
        (pool or core.db).execute_raw(f"SELECT * FROM {table} LIMIT 1", (), 20, as_user=user)
        return "ok"
    except core.ApiError as e:
        return e.body.code


class IdentitySwitch(unittest.TestCase):
    def setUp(self):
        faulthandler.dump_traceback_later(60, exit=True)   # kết nối treo thì driver chờ mãi: in chỗ kẹt rồi dừng
        self.addCleanup(faulthandler.cancel_dump_traceback_later)
        self.logins = 0
        real = mysql.connector.connect

        def connect(**kw):
            self.logins += 1
            return real(**kw)
        p = mock.patch.object(core.mysql.connector, "connect", connect)
        p.start()
        self.addCleanup(p.stop)

    def pool(self, size):
        p = core.StarRocks(pool_name="test", size=size)
        self.addCleanup(lambda: p.close_if_idle(0, time.monotonic() + 1))
        return p

    def test_baseline_differs(self):
        self.assertEqual((reads(ALLOWED), reads(DENIED)), ("ok", "ACCESS_DENIED"))
        self.assertEqual((reads(ALLOWED, BOTH), reads(DENIED, BOTH)), ("ok", "ok"))

    def test_one_connection_alternating(self):
        p = self.pool(1)
        for i in range(60):
            u = random.choice([ALLOWED, DENIED])
            self.assertEqual(reads(u, pool=p), "ok" if u == ALLOWED else "ACCESS_DENIED", f"lần {i}, {u}")
        self.assertEqual(self.logins, 1, "phải là cùng một kết nối")

    def test_concurrent_mix(self):
        """16 người gọi liên tục trên 4 kết nối: đúng quyền từng câu, và ai cũng tới lượt (không 503 BUSY)."""
        p, bad, n, slowest = self.pool(4), [], collections.Counter(), 0.0
        end = time.monotonic() + 12

        async def work(seed):
            nonlocal slowest
            rnd = random.Random(seed)
            while time.monotonic() < end:
                u, t = rnd.choice([ALLOWED, DENIED]), rnd.choice([TABLE, BOTH])
                want, t0 = "ACCESS_DENIED" if (u, t) == (DENIED, TABLE) else "ok", time.monotonic()
                got = await core.run_blocking(p, reads, u, t, p)
                slowest = max(slowest, time.monotonic() - t0)
                n[got] += 1
                if got != want:
                    bad.append((u, t, got))

        async def main():
            core._gate = asyncio.Semaphore(4)
            await asyncio.gather(*(work(i) for i in range(16)))
        asyncio.run(main())
        print(f"\n  chờ lâu nhất {slowest * 1000:.0f} ms", end="")
        print(f"\n  {sum(n.values())} request, {dict(n)}, {self.logins} lần đăng nhập mới")
        self.assertEqual(bad, [])
        self.assertLessEqual(self.logins, 4 + sum(n.values()) // core.MAX_STATEMENTS)

    def test_back_to_back_prepared(self):
        """COM_STMT_CLOSE + TLS làm mất gói kế tiếp (StarRocks 3.5.15): trước đây treo sau vài chục đến vài trăm câu."""
        p, n = self.pool(1), 250
        for _ in range(n):
            p.execute_raw(f"SELECT * FROM {BOTH} WHERE total_calls > ? LIMIT 5", (1,), 20, True, as_user=ALLOWED)
        print(f"\n  {n} câu liền nhau, {self.logins} lần đăng nhập")
        self.assertEqual(self.logins, 1 + (n - 1) // core.MAX_STATEMENTS)

    def test_session_state_does_not_leak(self):
        p = self.pool(1)
        with p.connection(ALLOWED) as c:
            for s in ("SET query_timeout = 7", "SET sql_select_limit = 1", "SET time_zone = 'UTC'"):
                cur = c.cursor()
                cur.execute(s)
                cur.close()
        # Biến người dùng (SET @x) thì StarRocks KHÔNG xóa: SQL của API chỉ là SELECT nên không đặt được
        _, rows = p.execute_raw("SELECT @@sql_select_limit > 1, @@time_zone <> 'UTC'", (), 20, False, as_user=DENIED)
        self.assertEqual([tuple(int(v) for v in r) for r in rows], [(1, 1)])
        self.assertEqual(self.logins, 1)

    def test_prepared_params_after_switch(self):
        p = self.pool(1)
        for u in (ALLOWED, DENIED, ALLOWED):
            _, rows = p.execute_raw(f"SELECT count(*) FROM {BOTH} WHERE total_calls > ?", (-1,), 20, True, as_user=u)
            self.assertGreater(int(rows[0][0]), 0)

    def test_failed_reset_never_reuses(self):
        p = self.pool(2)
        self.assertEqual(reads(ALLOWED, pool=p), "ok")
        with mock.patch.object(core.StarRocks, "_reset", side_effect=mysql.connector.OperationalError("boom")):
            self.assertEqual(reads(DENIED, pool=p), "ACCESS_DENIED")
        self.assertEqual(self.logins, 2)
        self.assertEqual(reads(ALLOWED, pool=p), "ok")

    def test_failed_switch_drops_connection(self):
        p = self.pool(1)
        self.assertEqual(reads(ALLOWED, pool=p), "ok")
        self.assertNotEqual(reads("nobody.here", pool=p), "ok")
        self.assertEqual(reads(DENIED, pool=p), "ACCESS_DENIED")
        self.assertEqual(reads(None, "information_schema.tables", p), "ok")   # về lại tài khoản của pool

    def test_connection_killed_while_idle(self):
        p = self.pool(1)
        with p.connection(ALLOWED) as c:
            cid = c.connection_id
        core.db.execute_raw(f"KILL {int(cid)}", (), 20, False)
        self.assertEqual(reads(DENIED, pool=p), "ACCESS_DENIED")
        self.assertEqual(reads(ALLOWED, pool=p), "ok")

    def test_pool_is_the_ceiling(self):
        p = self.pool(2)
        with mock.patch.object(core, "POOL_ACQUIRE_TIMEOUT_SEC", 0.3):
            with p.connection(ALLOWED), p.connection(DENIED):
                with self.assertRaises(core.ApiError) as e:
                    with p.connection(ALLOWED):
                        pass
        self.assertEqual((e.exception.status, e.exception.body.code, e.exception.headers["Retry-After"]),
                         (503, "BUSY", "1"))

    def test_gate(self):
        """Hết chỗ: 503 BUSY. Request bỏ chờ giữa chừng: lượt chỉ trả khi luồng xong, và không mất lượt nào."""
        async def main():
            core._gate = asyncio.Semaphore(2)
            slow = [asyncio.create_task(asyncio.wait_for(core.run_blocking(core.db, time.sleep, 1), 0.2)) for _ in range(2)]
            await asyncio.sleep(0.05)
            with mock.patch.object(core, "POOL_ACQUIRE_TIMEOUT_SEC", 0.3):
                with self.assertRaises(core.ApiError) as e:
                    await core.run_blocking(core.db, time.sleep, 0)
            self.assertEqual(e.exception.body.code, "BUSY")
            await asyncio.gather(*slow, return_exceptions=True)
            await asyncio.sleep(1)
            self.assertEqual(core._gate._value, 2)
        asyncio.run(main())

    def test_switch_cost(self):
        p, same, switch = self.pool(1), [], []
        reads(ALLOWED, pool=p)
        for i in range(40):
            for u, out in ((ALLOWED, same), (DENIED, switch), (ALLOWED, switch)):
                t = time.perf_counter()
                with p.connection(u):
                    out.append((time.perf_counter() - t) * 1000)
        same.sort(), switch.sort()
        print(f"\n  mượn lại cùng người p50 {same[20]:.1f} ms; đổi người p50 {switch[40]:.1f} ms, p95 {switch[75]:.1f} ms")
        self.assertEqual(self.logins, 1)


if __name__ == "__main__":
    unittest.main()
