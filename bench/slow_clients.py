"""Client chậm giữ RAM (bench/RESULTS.md, mục 12): N client lần lượt xin kết quả ~50 MB, chỉ đọc 1 KB rồi dừng. JSON chưa gửi
nằm trong RAM của pod, nên ngân sách response phải tính cả phần đó: client đến sau nhận 503 OVERLOADED, pod không hết RAM.

  BENCH_BUDGET_MB=260 BENCH_PAGE_CAP_MB=50 docker compose -f bench/docker-compose.bench.yml up -d --force-recreate
  python bench/slow_clients.py 20
Phải xong trong RESPONSE_SEND_TIMEOUT_SEC (60 s), quá hạn thì pod ngắt các client này.
"""
import http.client
import sys
import time

import run

N = int(sys.argv[1]) if len(sys.argv) > 1 else 20
run.restart()
conns, pages = [], []
for _ in range(N):
    c = http.client.HTTPConnection(run.HOST, run.PORT, timeout=120)
    try:
        c.request("GET", "/v1/bench/wide?limit=37000")
        r = c.getresponse()
        r.read(1000)
        pages.append(f"{r.status}:{int(r.headers.get('content-length', 0)) >> 20}MB")
        conns.append((c, r))
    except (OSError, http.client.HTTPException) as e:
        pages.append(type(e).__name__)
print("nhận được:", " ".join(pages))
p = run.get("/v1/bench/narrow?limit=10")
print(f"RAM đỉnh {(run.cgroup_kb('memory.peak') or 0) // 1024} MB, ngân sách đang giữ "
      f"{int(p['headers'].get('x-bench-budget-used-kb', 0)) // 1024} MB, request nhỏ: {p['status']} {p['ms']:.0f} ms, "
      f"{run.container_state()}")
for c, r in conns:
    r.close()
    c.close()
time.sleep(3)
print("client ngắt hết, ngân sách còn giữ (KB):",
      run.get("/v1/bench/narrow?limit=10")["headers"].get("x-bench-budget-used-kb"))
