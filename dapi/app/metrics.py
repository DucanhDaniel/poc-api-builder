"""Số đo cho Prometheus: dapi-api ở GET /metrics (cổng 8080, chỉ mạng nội bộ), dapi-export-worker ở cổng riêng (9100).

Trả lời một câu hỏi: đang nghẽn ở đâu?
  - pod dapi-api:  CPU của process gần 1 nhân, hoặc mã lỗi OVERLOADED (hết ngân sách RAM cho trang lớn)
  - StarRocks:     bước "sql" chiếm phần lớn thời gian, hoặc mã DB_BUSY / QUERY_TIMEOUT / QUERY_RESOURCE_LIMIT
  - kết nối:       mã BUSY, bước "wait" dài (mọi kết nối trong pool chung của process đang bận)
  - slot xuất file: có job chờ trong lúc mọi slot đều bận
Luật kết luận: deploy/monitoring/rules.yml. Nhãn chỉ có tên API, mã lỗi, bước: không có người dùng, IP hay tham số.

dapi-api chạy nhiều process (uvicorn --workers): PROMETHEUS_MULTIPROC_DIR trỏ tới một thư mục tmpfs, mỗi process ghi file
riêng, process nào nhận /metrics cũng cộng đủ. Một process mỗi pod (k8s) thì không cần biến này.
"""

import asyncio
import os
import re
import time
from pathlib import Path
from typing import Callable, Optional

from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, CollectorRegistry, Counter, Gauge, Histogram, generate_latest
from prometheus_client import multiprocess

MULTIPROC_DIR = os.getenv("PROMETHEUS_MULTIPROC_DIR", "")
CONTENT_TYPE = CONTENT_TYPE_LATEST
SAMPLE_SEC = 2.0

_SEC = (.005, .01, .025, .05, .1, .25, .5, 1, 2.5, 5, 10, 30, 60)
_JOB_SEC = (.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600, 1800, 3600)

# ---- gọi đồng bộ (guard.py ghi, mỗi request một lần khi đã gửi xong)
REQUESTS = Counter("dapi_requests_total", "Requests to published APIs; mode: sync | export (job submitted)", ["api", "mode", "status", "code"])
REQUEST_SEC = Histogram("dapi_request_seconds", "Whole request including sending the body, successful sync requests",
                        ["api"], buckets=_SEC)
# wait: chờ kết nối StarRocks; sql: tới khi có kết quả đầu; fetch: nhận dòng; render: dựng JSON/CSV; send: gửi cho client
STEP_SEC = Histogram("dapi_step_seconds", "Time spent in each step of a successful request", ["api", "step"],
                     buckets=_SEC)
ROWS = Counter("dapi_response_rows_total", "Rows returned", ["api"])
BYTES = Counter("dapi_response_bytes_total", "Response body bytes sent", ["api"])
IN_PROGRESS = Gauge("dapi_requests_in_progress", "Requests being served", multiprocess_mode="livesum")

# ---- từng process dapi-api (sample_forever ghi mỗi 2 giây)
CPU = Counter("dapi_process_cpu_seconds_total", "CPU used by a dapi-api process; one process can use about 1 core",
              ["worker"])
RSS = Gauge("dapi_process_rss_bytes", "Memory of a dapi-api process", multiprocess_mode="liveall")
LOOP_LAG = Gauge("dapi_event_loop_lag_seconds", "How late the event loop woke up", multiprocess_mode="liveall")
BUDGET_USED = Gauge("dapi_response_budget_used_bytes", "Response budget in use", multiprocess_mode="liveall")
BUDGET_TOTAL = Gauge("dapi_response_budget_bytes", "Response budget of a process", multiprocess_mode="liveall")
DB_CONN = Gauge("dapi_starrocks_connections_in_use", "StarRocks connections in use or being waited for",
                multiprocess_mode="liveall")

# ---- worker xuất file (export_worker.py ghi)
SLOTS = Gauge("dapi_export_slots", "Export slots of this worker", multiprocess_mode="livesum")
SLOTS_BUSY = Gauge("dapi_export_slots_busy", "Export slots running a job", multiprocess_mode="livesum")
JOBS = Counter("dapi_export_jobs_total", "Finished export jobs", ["api", "status", "code"])
# queue: chờ slot; sql: CREATE TABLE AS; write: ghi file ra S3
JOB_STEP_SEC = Histogram("dapi_export_step_seconds", "Time spent in each step of an export job", ["api", "step"],
                         buckets=_JOB_SEC)
JOB_ROWS = Counter("dapi_export_rows_total", "Rows exported", ["api"])
JOB_BYTES = Counter("dapi_export_bytes_total", "Bytes of exported files", ["api"])

# Lỗi báo nghẽn, xếp theo chỗ nghẽn. Đếm riêng, có sẵn số 0 từ lúc khởi động: increase() của Prometheus không thấy lần
# tăng đầu tiên của một bộ đếm mới xuất hiện, tức sẽ bỏ sót lỗi đầu tiên nếu dựa vào dapi_requests_total{code=...}
PRESSURE_CODES = {"OVERLOADED": "api_pod", "BUSY": "connections", "DB_BUSY": "starrocks", "QUERY_TIMEOUT": "starrocks",
                  "QUERY_RESOURCE_LIMIT": "starrocks", "DB_UNAVAILABLE": "starrocks"}
PRESSURE = Counter("dapi_pressure_errors_total", "Requests and export jobs that failed because something is saturated",
                   ["where"])
for _where in set(PRESSURE_CODES.values()):
    PRESSURE.labels(_where)

_TIMING_RE = re.compile(r"\b(db|exec|fetch|ser|csv);dur=([\d.]+)")
STEPS = ("wait", "sql", "fetch", "render", "send")


def steps_of(server_timing: str) -> dict[str, float]:
    """Header Server-Timing của Data API -> ms từng bước. Lấy từ cache: rỗng (không đụng StarRocks)."""
    t = {k: float(v) for k, v in _TIMING_RE.findall(server_timing)}
    out: dict[str, float] = {}
    if "db" in t:
        out = {"wait": max(0.0, t["db"] - t.get("exec", 0) - t.get("fetch", 0)), "sql": t.get("exec", 0.0),
               "fetch": t.get("fetch", 0.0)}
    if "ser" in t or "csv" in t:
        out["render"] = t.get("ser", 0.0) + t.get("csv", 0.0)
    return out


def observe_request(api: str, status: int, code: str, ms: float, steps: dict[str, float], rows: int, size: int,
                    export: bool = False) -> None:
    REQUESTS.labels(api, "export" if export else "sync", str(status), code).inc()
    if code in PRESSURE_CODES:
        PRESSURE.labels(PRESSURE_CODES[code]).inc()
    if status >= 400 or export:   # tạo job export có thể chờ tới wait_timeout: không phải độ trễ của API
        return
    REQUEST_SEC.labels(api).observe(ms / 1000)
    for step, v in steps.items():
        STEP_SEC.labels(api, step).observe(v / 1000)
    ROWS.labels(api).inc(rows)
    BYTES.labels(api).inc(size)


def observe_job(job: dict) -> None:
    api, timing = job["api"], job.get("timing") or {}
    code = (job.get("error") or {}).get("code", "")
    JOBS.labels(api, job["status"], code).inc()
    if code in PRESSURE_CODES:
        PRESSURE.labels(PRESSURE_CODES[code]).inc()
    for key, step in (("queue_ms", "queue"), ("ctas_ms", "sql"), ("export_ms", "write")):
        if key in timing:
            JOB_STEP_SEC.labels(api, step).observe(timing[key] / 1000)
    JOB_ROWS.labels(api).inc(job.get("rows") or 0)
    JOB_BYTES.labels(api).inc(job.get("bytes") or 0)


async def sample_forever(budget, pool_status: Callable[[], list[dict]]) -> None:
    """Trạng thái của process này, mỗi 2 giây."""
    cpu, worker = 0.0, CPU.labels(str(os.getpid()))
    page = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 0   # Windows không có
    BUDGET_TOTAL.set(budget.total)
    while True:
        t0 = time.perf_counter()
        await asyncio.sleep(SAMPLE_SEC)
        LOOP_LAG.set(max(0.0, time.perf_counter() - t0 - SAMPLE_SEC))
        now = time.process_time()
        worker.inc(now - cpu)
        cpu = now
        BUDGET_USED.set(budget.used)
        DB_CONN.set(sum(p["in_use"] for p in pool_status()))
        if page:
            RSS.set(int(Path("/proc/self/statm").read_text().split()[1]) * page)


def _registry() -> CollectorRegistry:
    if not MULTIPROC_DIR:
        return REGISTRY
    # Process đã chết: bỏ file gauge của nó (uvicorn tự mở process thay). Counter/histogram giữ lại để tổng không tụt
    for f in Path(MULTIPROC_DIR).glob("gauge_live*.db"):
        pid = f.stem.rsplit("_", 1)[-1]
        if pid.isdigit() and not Path(f"/proc/{pid}").exists():
            multiprocess.mark_process_dead(int(pid), MULTIPROC_DIR)
    reg = CollectorRegistry()
    multiprocess.MultiProcessCollector(reg, MULTIPROC_DIR)
    return reg


def render(queue: Optional[dict] = None) -> bytes:
    """queue: trạng thái hàng đợi đọc từ Postgres (export.queue_state). Cả cụm chung một hàng đợi, pod nào cũng báo cùng
    một số: khi truy vấn dùng max(), không dùng sum(). Báo từ dapi-api để worker chết hết vẫn thấy job đang chờ."""
    out = generate_latest(_registry())
    if queue is not None:
        reg = CollectorRegistry()
        for name, doc, key in (
                ("dapi_export_queue_jobs", "Export jobs waiting for a slot (whole cluster, use max)", "waiting"),
                ("dapi_export_queue_oldest_seconds", "Age of the oldest waiting job (whole cluster, use max)", "oldest_sec"),
                ("dapi_export_running_jobs", "Export jobs running (whole cluster, use max)", "running")):
            # Lớp số đo thường ghi vào thư mục multiprocess: giá trị đọc lúc scrape thì dựng thẳng
            reg.register(_Fixed(name, doc, queue[key]))
        out += generate_latest(reg)
    return out


class _Fixed:
    def __init__(self, name: str, doc: str, value: float) -> None:
        self.args = name, doc, value

    def collect(self):
        from prometheus_client.core import GaugeMetricFamily
        name, doc, value = self.args
        yield GaugeMetricFamily(name, doc, value=value)
