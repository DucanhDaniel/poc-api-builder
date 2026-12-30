"""Job export: Postgres giữ job, Redis chỉ là hàng đợi. Cần Postgres + Redis TRỐNG (test xóa sạch Redis):
  docker network create t && docker run -d --name t-pg --network t -e POSTGRES_USER=dapi -e POSTGRES_PASSWORD=x postgres:18-alpine
  docker run -d --name t-redis --network t redis:7.4-alpine
  docker run --rm --network t -e T_PG=t-pg -e T_REDIS=t-redis -v ./dapi/app:/app/app:ro -v ./tests/integration:/t:ro \
    poc-data-api/dapi:local python -m unittest discover -s /t"""
import asyncio
import os
import sys
import unittest

PG, REDIS = os.environ["T_PG"], os.environ["T_REDIS"]
os.environ.update(DAPI_DB_URL=f"postgresql://dapi:x@{PG}/dapi", DAPI_JOBS_DB_PASSWORD="jobs",
                  EXPORT_DB_URL=f"postgresql://dapi_jobs:jobs@{PG}/dapi", EXPORT_REDIS_URL=f"redis://{REDIS}:6379/0",
                  KEYCLOAK_PUBLIC_URL="http://x", DAPI_PORTAL_CLIENT_SECRET="x", DAPI_CONTROL_CLIENT_SECRET="x",
                  EXPORT_ENABLED="true", API_STARTUP_LOAD="false")
sys.path.insert(0, "/app")

import psycopg  # noqa: E402
import redis.asyncio as aioredis  # noqa: E402

from app import export as xp  # noqa: E402
from app.control import db  # noqa: E402

xp.REQUEUE_AFTER_SEC = 0


def job(user="an", **params):
    return xp.new_job(user=user, api="kpi", sql="SELECT 1", args=[], fmt="csv", params=params, source="api")


class Jobs(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        xp._pool_lock = asyncio.Lock()
        self.owner = await psycopg.AsyncConnection.connect(os.environ["DAPI_DB_URL"], autocommit=True)
        await self.owner.execute("DROP TABLE IF EXISTS export_job")
        await db.pool.open()
        await db.migrate()
        await db.migrate()   # khởi động lại portal: chạy lại phải được
        await xp.redis().flushall()

    async def asyncTearDown(self):
        await xp.close()
        await xp._redis.aclose()
        xp._redis = None
        await db.pool.close()
        db.pool = db.AsyncConnectionPool(db.S.DB_URL, min_size=1, max_size=10, open=False,
                                         kwargs={"row_factory": db.dict_row, "autocommit": True})
        await self.owner.close()

    async def run_next(self, worker="w1"):
        job_id = await xp.next_job()
        return job_id and await xp.claim(job_id, worker)

    async def test_lifecycle(self):
        j = await xp.submit(job(x="a\u0000b", f=float("nan")))
        self.assertEqual((await xp.get(j["id"]))["params"]["x"], "a\u0000b")
        self.assertEqual((await xp.queue_state())["waiting"], 1)
        r = await self.run_next()
        self.assertEqual((r["id"], r["status"], r["worker"]), (j["id"], "RUNNING", "w1"))
        self.assertGreaterEqual(r["timing"]["queue_ms"], 0)
        r.update(status="SUCCEEDED", rows=7, files=[{"key": "k", "size": 3}])
        self.assertTrue(await xp.finish(r))
        done = await xp.wait_done(j["id"], 1)
        self.assertEqual((done["status"], done["rows"]), ("SUCCEEDED", 7))
        self.assertEqual(await xp.redis().hgetall(xp.K_RUN), {})
        self.assertFalse(await xp.finish({**r, "status": "FAILED"}))   # đã xong thì không đổi được nữa
        self.assertEqual([x["id"] for x in await xp.list_user("an")], [j["id"]])
        self.assertEqual(await xp.list_user("binh"), [])

    async def test_same_id_twice_runs_once(self):
        j = await xp.submit(job())
        self.assertFalse(await xp.enqueue(j["id"], "an"))
        first = await xp.next_job()
        self.assertEqual(await xp.requeue_lost(), 1)      # đã lấy khỏi hàng nhưng chưa kịp nhận: bị xếp lại
        second = await xp.next_job()
        self.assertEqual(first, second)
        got = await asyncio.gather(xp.claim(first, "w1"), xp.claim(second, "w2"))
        self.assertEqual(sum(g is not None for g in got), 1)

    async def test_limit_under_concurrency(self):
        res = await asyncio.gather(*(xp.submit(job()) for _ in range(8)), return_exceptions=True)
        self.assertEqual(sum(isinstance(r, dict) for r in res), xp.MAX_ACTIVE_PER_USER)
        self.assertEqual({r.code for r in res if not isinstance(r, dict)}, {"TOO_MANY_EXPORTS"})

    async def test_redis_wiped(self):
        ids = [(await xp.submit(job(u)))["id"] for u in ("an", "binh", "an")]
        run = await self.run_next()
        await xp.redis().flushall()
        self.assertIsNone(await xp.next_job())
        self.assertEqual(await xp.requeue_lost(), 2)
        self.assertEqual(await xp.requeue_lost(), 0)
        await xp.heartbeat(run)                           # đếm lại job đang chạy của từng người
        self.assertEqual(await xp.redis().hgetall(xp.K_RUN), {run["id"]: "an"})
        got = [(await self.run_next())["id"] for _ in range(2)]
        self.assertEqual(got, [ids[1], ids[2]])           # binh trước: an đang có một job chạy

    async def test_redis_down_on_submit(self):
        good, xp._redis = xp._redis, aioredis.Redis(host=REDIS, port=1, socket_connect_timeout=1)
        j = await xp.submit(job())
        xp._redis = good
        self.assertEqual(await xp.requeue_lost(), 1)
        self.assertEqual((await self.run_next())["id"], j["id"])

    async def test_postgres_down(self):
        j = await xp.submit(job())
        await xp.close()
        good, xp.DB_URL = xp.DB_URL, "postgresql://x:x@127.0.0.1:1/x"
        try:
            self.assertIsNone(await xp.wait_done(j["id"], 1))
            for call in (xp.submit(job()), xp.get(j["id"]), xp.queue_state()):
                with self.assertRaises(xp.ExportError) as e:
                    await call
                self.assertEqual(e.exception.status, 503)
        finally:
            await xp.close()
            xp.DB_URL = good
        self.assertEqual((await xp.get(j["id"]))["status"], "PENDING")

    async def test_fair_order(self):
        for u in ("an", "an", "an", "binh"):
            await xp.submit(job(u))
        self.assertEqual([(await self.run_next())["user"] for _ in range(4)], ["an", "binh", "an", "an"])

    async def test_cancel(self):
        waiting = await xp.submit(job())
        j, done = await xp.cancel(waiting, "admin")
        self.assertEqual((done, j["status"], await xp.next_job()), (True, "CANCELLED", None))
        self.assertEqual((await xp.get(j["id"]))["error"]["message"], "Cancelled by admin")
        stale_view = await xp.submit(job())               # người gọi còn thấy PENDING, worker vừa nhận
        run = await self.run_next()
        j, done = await xp.cancel(stale_view, "an")
        self.assertEqual((done, j["status"], await xp.cancel_flags([run["id"], "f" * 16])),
                         (False, "RUNNING", {run["id"]: "an"}))
        xp.mark_cancelled(run, "an")
        self.assertTrue(await xp.finish(run))
        with self.assertRaises(xp.ExportError) as e:
            await xp.cancel(run, "an")
        self.assertEqual(e.exception.status, 409)

    async def test_worker_lost(self):
        await xp.submit(job())
        run = await self.run_next()
        self.assertEqual(await xp.stale_jobs(60), [])
        await self.owner.execute("UPDATE export_job SET heartbeat_at = now() - interval '2 minutes'")
        lost, = await xp.stale_jobs(60)
        await xp.heartbeat(run)                           # worker sống lại đúng lúc: không được đánh dấu mất
        self.assertFalse(await xp.finish({**lost, "status": "FAILED"}, stale_sec=60))
        await self.owner.execute("UPDATE export_job SET heartbeat_at = now() - interval '2 minutes'")
        self.assertTrue(await xp.finish({**lost, "status": "FAILED"}, stale_sec=60))
        self.assertFalse(await xp.finish({**run, "status": "SUCCEEDED"}))

    async def test_expiry(self):
        j = await xp.submit(job())
        await self.owner.execute("UPDATE export_job SET expires_at = now() - interval '1 second'")
        self.assertIsNone(await xp.get(j["id"]))
        self.assertIsNone(await self.run_next())
        self.assertEqual((await xp.purge_expired(), await xp.purge_expired()), (1, 0))

    async def test_role_sees_only_jobs(self):
        async with await psycopg.AsyncConnection.connect(os.environ["EXPORT_DB_URL"], autocommit=True) as c:
            for q in ("SELECT * FROM user_grant", "SELECT * FROM user_client", "DELETE FROM audit_log",
                      "INSERT INTO user_access (username, obj, kind) VALUES ('a', 'b', 'c')", "DROP TABLE export_job",
                      "CREATE TABLE t (x int)"):
                with self.assertRaises(psycopg.errors.InsufficientPrivilege, msg=q):
                    await c.execute(q)


if __name__ == "__main__":
    unittest.main()
