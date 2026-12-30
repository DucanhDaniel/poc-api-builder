"""Trần số request đang xử lý của một người gọi (guard.py), đếm chung mọi pod. Cần một Redis TRỐNG (test xóa sạch):
  docker network create t && docker run -d --name t-redis --network t redis:7.4-alpine
  docker run --rm --network t -e T_REDIS=t-redis -v "$PWD/dapi/app:/app/app:ro" -v "$PWD/tests:/tests:ro" \\
    poc-data-api/dapi:local python /tests/integration/test_caller_concurrency.py -v"""
import asyncio
import json
import os
import socket
import sys
import unittest

# IP sẵn: mở vài chục kết nối cùng lúc mà cái nào cũng phân giải tên thì quá hạn kết nối 0,5 s của guard
os.environ.update(AUTH_MODE="jwt", POLICY_REDIS_URL=f"redis://{socket.gethostbyname(os.environ['T_REDIS'])}:6379/0")
sys.path.insert(0, "/app")

from app import guard  # noqa: E402

LIMIT = guard.CALLER_MAX_CONCURRENCY
USERS = {"cid-an": "an", "cid-binh": "binh"}


class Pod:
    """Một pod: middleware thật + app giả giữ request tới khi được thả. Chỉ thay bước kiểm chữ ký JWT."""

    def __init__(self):
        self.release, self.running, self.crash = asyncio.Event(), 0, False
        self.mw = guard.GuardMiddleware(self.app, lambda path: ("kpi", 30) if path == "/v1/kpi" else None)

        async def authenticate(scope, api=""):
            cid = guard.bearer(scope)
            t = guard.Ticket(api=api, rid=guard.header(scope, b"x-request-id") or "r", ip="10.0.0.1", headers=[], started=0.0)
            t.client_id, t.user = cid, USERS[cid]
            return t, {"u": USERS[cid], "g": {"kpi": {"rpm": 0, "burst": 1, "ips": ["10.0.0.0/8"]}}}
        self.mw.guard.authenticate = authenticate

    async def app(self, scope, receive, send):
        self.running += 1
        try:
            await self.release.wait()
            if self.crash:
                raise RuntimeError("handler lỗi")
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"{}"})
        finally:
            self.running -= 1

    async def call(self, cid="cid-an", rid=None, on_body=None):
        out = {}

        async def send(m):
            if m["type"] == "http.response.start":
                out.update(status=m["status"], headers={k.decode(): v.decode() for k, v in m["headers"]})
            else:
                out["body"] = m["body"]
                if on_body:
                    await on_body()
        hd = [(b"authorization", f"Bearer {cid}".encode())] + ([(b"x-request-id", rid.encode())] if rid else [])
        await self.mw({"type": "http", "path": "/v1/kpi", "headers": hd, "client": ("10.0.0.1", 1)}, None, send)
        return out


class CallerConcurrency(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.a, self.b = Pod(), Pod()
        self.redis = self.a.mw.guard.redis
        await self.redis.flushall()

    async def asyncTearDown(self):
        for p in (self.a, self.b):
            await p.mw.guard.redis.aclose()

    async def until(self, cond):
        async with asyncio.timeout(10):
            while not cond():
                await asyncio.sleep(0.01)

    async def fill(self, n, **kw):
        ts = [asyncio.create_task((self.a, self.b)[i % 2].call(**kw)) for i in range(n)]
        await self.until(lambda: self.a.running + self.b.running >= min(n, LIMIT))
        return ts

    async def test_limit_is_shared_by_pods(self):
        ts = await self.fill(LIMIT)
        for pod in (self.a, self.b):
            r = await pod.call()
            err = json.loads(r["body"])["error"]
            self.assertEqual((r["status"], err["code"], r["headers"]["retry-after"]), (429, "TOO_MANY_CONCURRENT", "1"))
        other = asyncio.create_task(self.b.call("cid-binh"))   # người khác không bị ảnh hưởng
        self.a.release.set(), self.b.release.set()
        self.assertEqual({r["status"] for r in await asyncio.gather(*ts, other)}, {200})
        self.assertEqual(await self.redis.zcard("dapi:conc:u:an"), 0)
        self.assertEqual((await self.a.call())["status"], 200)

    async def test_burst_never_exceeds(self):
        ts = [asyncio.create_task((self.a, self.b)[i % 2].call()) for i in range(LIMIT * 5)]
        await self.until(lambda: sum(t.done() for t in ts) >= LIMIT * 4)   # số vượt trần bị từ chối ngay
        self.assertEqual(self.a.running + self.b.running, LIMIT)
        self.a.release.set(), self.b.release.set()
        got = [r["status"] for r in await asyncio.gather(*ts)]
        self.assertEqual((got.count(200), got.count(429)), (LIMIT, LIMIT * 4))

    async def test_slot_is_free_before_last_byte(self):
        """Client nhận đủ response rồi gửi ngay request kế tiếp: chỗ phải trống từ trước đó, không thì 429 oan."""
        self.a.release.set()
        seen = []

        async def on_body():
            seen.append(await self.redis.zcard("dapi:conc:u:an"))
        self.assertEqual((await self.a.call(on_body=on_body))["status"], 200)
        self.assertEqual(seen, [0])

    async def test_same_request_id_still_counts(self):
        ts = await self.fill(LIMIT, rid="giong-nhau")
        self.assertEqual((await self.a.call(rid="giong-nhau"))["status"], 429)
        self.a.release.set(), self.b.release.set()
        await asyncio.gather(*ts)
        self.assertEqual(await self.redis.zcard("dapi:conc:u:an"), 0)

    async def test_handler_error_frees_slot(self):
        self.a.crash = True
        self.a.release.set()
        with self.assertRaises(RuntimeError):
            await self.a.call()
        self.assertEqual(await self.redis.zcard("dapi:conc:u:an"), 0)

    async def test_dead_pod_frees_slot_by_itself(self):
        await self.redis.zadd("dapi:conc:u:an", {f"dead{i}": 1 for i in range(LIMIT)})   # hạn giữ đã qua
        self.a.release.set()
        self.assertEqual((await self.a.call())["status"], 200)
        ttl = await self.redis.pttl("dapi:conc:u:an")
        self.assertLessEqual(ttl, 36_000)   # timeout 30 s + 5 s + 1 s

    async def test_zero_turns_it_off(self):
        guard.CALLER_MAX_CONCURRENCY = 0
        try:
            ts = [asyncio.create_task(self.a.call()) for _ in range(LIMIT * 2)]
            await self.until(lambda: self.a.running == LIMIT * 2)
            self.a.release.set()
            self.assertEqual({r["status"] for r in await asyncio.gather(*ts)}, {200})
        finally:
            guard.CALLER_MAX_CONCURRENCY = LIMIT


if __name__ == "__main__":
    unittest.main()
