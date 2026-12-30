"""E7 (24/12/2026): chia lượt giữa người dùng và hủy job xuất file. Chạy TRONG một container nối mạng bench, cùng mã
với worker đang chạy (job ghi thẳng vào Postgres + Redis bench với tên người dùng khác nhau: bench không có guard nên không gọi
qua HTTP được với nhiều người):

  docker run --rm --network poc-data-api-net -e PYTHONPATH=/app -e PYTHONDONTWRITEBYTECODE=1 \
    -e EXPORT_REDIS_URL=redis://poc-bench-redis:6379/0 -e EXPORT_S3_ENDPOINT=http://poc-bench-minio:9000 \
    -e EXPORT_DB_URL=postgresql://postgres@poc-bench-pg:5432/postgres \
    -e EXPORT_S3_ACCESS_KEY=benchadmin -e EXPORT_S3_SECRET_KEY=benchadmin-secret -e EXPORT_ENABLED=true \
    -e API_DIR=/b -e STARROCKS_HOST=starrocks -e STARROCKS_USER=root \
    -v <mã>:/app/app:ro -v ./bench/apis:/b:ro -v ./bench:/bench poc-data-api/dapi:bench \
    python -X utf8 /bench/e7_fair_cancel.py fair <nhãn>      # hoặc: cancel

fair:   3 người (a, b, c) mỗi người 3 job nặng, 2 giây sau người d xin 1 job nhỏ. Đo d chờ bao lâu.
cancel: hủy job đang chờ, job đang tạo bảng tạm, job đang ghi file: bao lâu thì dừng, StarRocks còn chạy không,
        bảng tạm và file có bị bỏ lại không.
Kết quả: bench/results/e7-<thí nghiệm>.jsonl
"""
import asyncio
import json
import os
import sys
import time

os.environ.setdefault("EXPORT_MAX_ACTIVE_PER_USER", "3")
os.environ.setdefault("API_STARTUP_LOAD", "true")
import mysql.connector  # noqa: E402

from app import export as xp  # noqa: E402
from app import main as core  # noqa: E402

APIS = {a.spec.name: a for a in core.registry.apis}
HEAVY = ("bench_wide_n", {"n": 150000}, "parquet")
SMALL = ("bench_narrow_n", {"n": 1000}, "csv")
OUT = "/bench/results"


def sr():
    return mysql.connector.connect(host="starrocks", port=9030, user="root", password="", autocommit=True)


def sr_rows(sql):
    c = sr()
    try:
        cur = c.cursor()
        cur.execute(sql)
        return cur.fetchall()
    finally:
        c.close()


def running_sql(job_id):
    """Câu của job còn chạy trên StarRocks (theo processlist)."""
    return [r for r in sr_rows("SHOW FULL PROCESSLIST") if r[8] and job_id in str(r[8]) and "PROCESSLIST" not in str(r[8])]


def tmp_tables(job_id):
    return [r[0] for r in sr_rows(f"SHOW TABLES FROM {xp.TMP_DB}") if job_id in str(r[0])]


async def submit(user, spec):
    api, params, fmt = spec
    a = APIS[api]
    values = {k: params.get(k) for k in a.spec.params}
    sql, args = core.export_sql(a, values)
    job = xp.new_job(user=user, api=api, sql=sql, args=args, fmt=fmt, params=values, source="api")
    await xp.submit(job)
    return job["id"]


async def wait_all(ids, timeout=900):
    t0 = time.time()
    while time.time() - t0 < timeout:
        jobs = [await xp.get(i) for i in ids]
        if all(j["status"] in xp.TERMINAL for j in jobs):
            return jobs
        await asyncio.sleep(0.5)
    raise SystemExit("hết giờ chờ job")


async def fair(label):
    ids, who = [], {}
    t0 = time.time()
    for u in ("a", "b", "c"):
        for _ in range(3):
            i = await submit(u, HEAVY)
            ids.append(i)
            who[i] = (u, "heavy")
    await asyncio.sleep(2)
    d = await submit("d", SMALL)
    ids.append(d)
    who[d] = ("d", "small")
    jobs = await wait_all(ids)
    makespan = time.time() - t0
    rows = []
    for j in jobs:
        u, kind = who[j["id"]]
        tm = j.get("timing") or {}
        rows.append({"user": u, "kind": kind, "status": j["status"], "queue_ms": tm.get("queue_ms"),
                     "run_ms": tm.get("run_ms"), "start_s": round((j["created_ts"] + tm.get("queue_ms", 0) / 1000) - t0, 1)})
    rows.sort(key=lambda r: r["start_s"])
    small = next(r for r in rows if r["kind"] == "small")
    heavy_q = sorted(r["queue_ms"] for r in rows if r["kind"] == "heavy")
    res = {"exp": "fair", "label": label, "makespan_s": round(makespan, 1),
           "small_wait_s": round(small["queue_ms"] / 1000, 1),
           "small_total_s": round((small["queue_ms"] + small["run_ms"]) / 1000, 1),
           "small_start_rank": [r["kind"] for r in rows].index("small") + 1,
           "heavy_wait_p50_s": round(heavy_q[len(heavy_q) // 2] / 1000, 1), "start_order": [r["user"] for r in rows],
           "jobs": rows}
    print(json.dumps({k: v for k, v in res.items() if k != "jobs"}, ensure_ascii=False))
    for i in ids:
        await xp.delete_objects(xp.prefix({"id": i}))
    with open(f"{OUT}/e7-fair.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(res, ensure_ascii=False) + "\n")


async def cancel_when(user, phase, spec=("bench_wide_n", {"n": 500000}, "parquet")):
    """Tạo job, chờ tới khi câu của pha `phase` ("CREATE TABLE" / "INSERT INTO FILES") chạy trên StarRocks, rồi hủy."""
    i = await submit(user, spec)
    t_sub = time.time()
    while True:
        if any(phase in str(r[8]) for r in running_sql(i)):
            break
        j = await xp.get(i)
        if j["status"] in xp.TERMINAL:
            return {"phase": phase, "error": f"job xong trước khi tới pha {phase}"}
        await asyncio.sleep(0.2)
    in_phase = time.time() - t_sub
    t0 = time.time()
    job, done = await xp.cancel(await xp.get(i), "bench")
    sr_gone = None
    while True:
        if sr_gone is None and not running_sql(i):
            sr_gone = time.time() - t0
        j = await xp.get(i)
        if j["status"] in xp.TERMINAL:
            break
        await asyncio.sleep(0.1)
    if sr_gone is None:
        sr_gone = time.time() - t0
    left_files = await xp.list_objects(xp.prefix(j))
    return {"phase": phase, "cancelled_after_s": round(in_phase, 1), "immediate": done, "status": j["status"],
            "error": (j.get("error") or {}).get("message"), "to_cancelled_s": round(time.time() - t0, 2),
            "starrocks_stopped_s": round(sr_gone, 2), "tmp_tables_left": len(tmp_tables(i)),
            "files_left": len(left_files), "still_running_sql": len(running_sql(i))}


async def cancel():
    results = []
    results.append(await cancel_when("e", "CREATE TABLE"))
    results.append(await cancel_when("e", "INSERT INTO FILES"))
    # Job còn chờ: 4 khe đều bận (4 người, mỗi người 1 job nặng), người f xin 1 job nhỏ rồi hủy ngay
    fill = [await submit(u, HEAVY) for u in ("p", "q", "r", "s")]
    await asyncio.sleep(3)
    f = await submit("f", SMALL)
    await asyncio.sleep(0.5)
    before = (await xp.get(f))["status"]
    t0 = time.time()
    job, done = await xp.cancel(await xp.get(f), "f")
    results.append({"phase": "PENDING", "status_before": before, "immediate": done, "status": job["status"],
                    "to_cancelled_s": round(time.time() - t0, 3), "ever_started": job.get("started_at") is not None})
    # Dọn: hủy luôn 4 job đang chạy
    t0 = time.time()
    for i in fill:
        j = await xp.get(i)
        if j["status"] not in xp.TERMINAL:
            await xp.cancel(j, "bench")
    jobs = await wait_all(fill, 120)
    results.append({"phase": "4 job chạy cùng lúc", "statuses": sorted({j["status"] for j in jobs}),
                    "all_stopped_s": round(time.time() - t0, 2),
                    "tmp_tables_left": sum(len(tmp_tables(i)) for i in fill),
                    "still_running_sql": sum(len(running_sql(i)) for i in fill)})
    for r in results:
        print(json.dumps(r, ensure_ascii=False))
    with open(f"{OUT}/e7-cancel.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"exp": "cancel", "ts": time.time(), "results": results}, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    mode = sys.argv[1]
    asyncio.run(fair(sys.argv[2] if len(sys.argv) > 2 else "") if mode == "fair" else cancel())
