"""Chạy trong cluster (Job của test.sh, ảnh dapi:k8s có sẵn httpx). Không in token/secret.

  MODE=load    CONC request song song trong DURATION giây vào ingress; mỗi 10 s in số request, req/s, mã trả, p50/p95
  MODE=export  gửi một job export (CSV), in job id, chờ tới khi xong, in trạng thái cuối

Client lấy token client_credentials ở Keycloak (CLIENT_ID/CLIENT_SECRET từ Secret dapi-loadtest), gọi qua ingress.
"""
import asyncio
import collections
import os
import statistics
import sys
import time

import httpx

BASE = os.getenv("BASE_URL", "http://ingress-nginx-controller.ingress-nginx.svc.cluster.local")
TOKEN_URL = os.getenv("TOKEN_URL", "http://keycloak:8080/realms/poc/protocol/openid-connect/token")
PATH = os.getenv("API_PATH", "/v1/kpi/daily-by-province?from_date=2025-03-01&to_date=2025-03-31&limit=100")
MODE = os.getenv("MODE", "load")
CONC = int(os.getenv("CONC", "16"))
DURATION = int(os.getenv("DURATION", "180"))


class Token:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self.http, self.value, self.until = http, "", 0.0

    async def get(self) -> str:
        if time.time() > self.until:
            r = await self.http.post(TOKEN_URL, data={"grant_type": "client_credentials",
                                                      "client_id": os.environ["CLIENT_ID"],
                                                      "client_secret": os.environ["CLIENT_SECRET"]})
            r.raise_for_status()
            d = r.json()
            self.value, self.until = d["access_token"], time.time() + d.get("expires_in", 300) * 0.8
        return self.value


async def load() -> None:
    lat: list[float] = []
    codes: collections.Counter = collections.Counter()
    total: collections.Counter = collections.Counter()
    end = time.monotonic() + DURATION
    async with httpx.AsyncClient(timeout=30, limits=httpx.Limits(max_connections=CONC)) as http:
        tok = Token(http)
        await tok.get()

        async def user() -> None:
            while time.monotonic() < end:
                t0 = time.perf_counter()
                try:
                    r = await http.get(BASE + PATH, headers={"Authorization": f"Bearer {await tok.get()}"})
                    code = str(r.status_code)
                    if r.status_code != 200:
                        code += " " + r.json().get("error", {}).get("code", "")
                except httpx.HTTPError as e:
                    code = type(e).__name__
                lat.append((time.perf_counter() - t0) * 1000)
                codes[code] += 1

        async def report() -> None:
            t = 0
            while time.monotonic() < end:
                await asyncio.sleep(10)
                t += 10
                n = sum(codes.values())
                p = sorted(lat) or [0]
                print(f"t={t:4d}s  {n:5d} req  {n / 10:6.1f} req/s  p50 {statistics.median(p):6.1f} ms  "
                      f"p95 {p[int(len(p) * 0.95) - 1 if len(p) > 1 else 0]:7.1f} ms  {dict(codes)}", flush=True)
                total.update(codes)
                codes.clear()
                lat.clear()

        await asyncio.gather(report(), *[user() for _ in range(CONC)])
    total.update(codes)
    print(f"TỔNG: {sum(total.values())} request, {dict(total)}", flush=True)


async def export() -> None:
    async with httpx.AsyncClient(timeout=30) as http:
        tok = Token(http)
        h = {"Authorization": f"Bearer {await tok.get()}"}
        r = await http.get(BASE + PATH + "&disposition=export&format=csv&wait_timeout=0", headers=h)
        job = r.json()
        jid = job.get("job_id")
        print(f"gửi job: HTTP {r.status_code}, job_id={jid}, status={job.get('status')}", flush=True)
        last = None
        while job.get("status") not in ("SUCCEEDED", "FAILED", "CANCELLED"):
            await asyncio.sleep(0.2)
            job = (await http.get(f"{BASE}/jobs/{jid}", headers=h)).json()
            if job.get("status") != last:
                last = job.get("status")
                print(f"  {time.strftime('%H:%M:%S')} {last}", flush=True)
        print(f"KẾT QUẢ: {job.get('status')}, rows={job.get('rows')}, files={len(job.get('files') or [])}, "
              f"error={job.get('error')}", flush=True)


if __name__ == "__main__":
    asyncio.run({"load": load, "export": export}[MODE]())
    sys.exit(0)
