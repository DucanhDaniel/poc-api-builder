"""E6: tải của luồng xuất file (?disposition=export). Chạy trên máy host, chỉ dùng thư viện chuẩn.

Cần: docker build -t poc-data-api/dapi:bench ./dapi
      BENCH_EXPORT=true docker compose -f bench/docker-compose.bench.yml --profile export up -d

  python bench/e6_export.py a            # một job mỗi lần: thời gian từng bước theo cỡ kết quả (K=4)
  python bench/e6_export.py b --k 1,4,8,16 --jobs 48
                                         # nhiều job nhỏ cùng lúc: throughput theo số slot worker K,
                                         # + độ trễ request inline nhỏ chạy song song
  python bench/e6_export.py c --k 4,8    # 8 job lớn cùng lúc: makespan + độ trễ inline
  python bench/e6_export.py d --dl 1,4,8 # tải file 100 MB qua pod (1 CPU, 1 GB): MB/s, RAM đỉnh của pod

Worker export chạy bằng root (bench không có policy Ranger), StarRocks local. Thời gian từng bước (queue/ctas/export)
đọc từ job trong Redis của bench. Kết quả: bench/results/e6<x>.jsonl + bảng in ra màn hình.
"""

import argparse
import http.client
import json
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

HOST, PORT = "127.0.0.1", 18080
ROOT = Path(__file__).resolve().parent
RESULTS = ROOT / "results"
COMPOSE = ["docker", "compose", "-f", str(ROOT / "docker-compose.bench.yml"), "--profile", "export"]


def get(path: str, timeout: float = 120) -> tuple[int, dict, float]:
    t0 = time.perf_counter()
    c = http.client.HTTPConnection(HOST, PORT, timeout=timeout)
    try:
        c.request("GET", path)
        r = c.getresponse()
        body = r.read()
        try:
            data = json.loads(body) if body else {}
        except ValueError:
            data = {"_bytes": len(body)}
        return r.status, data, (time.perf_counter() - t0) * 1000
    finally:
        c.close()


def download(path: str) -> tuple[int, int, float]:
    t0 = time.perf_counter()
    c = http.client.HTTPConnection(HOST, PORT, timeout=300)
    try:
        c.request("GET", path)
        r = c.getresponse()
        n = 0
        while chunk := r.read(1 << 20):
            n += len(chunk)
        return r.status, n, time.perf_counter() - t0
    finally:
        c.close()


def pct(xs: list[float], p: float) -> float:
    if not xs:
        return float("nan")
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


def set_k(k: int) -> None:
    """Tạo lại worker với k slot, chờ dòng khởi động."""
    import os
    env = {**os.environ, "BENCH_EXPORT_CONCURRENCY": str(k), "BENCH_EXPORT": "true"}
    subprocess.run(COMPOSE + ["up", "-d", "--force-recreate", "--no-deps", "export-worker"], env=env, check=True,
                   capture_output=True)
    for _ in range(60):
        out = subprocess.run(["docker", "logs", "poc-bench-export-worker"], capture_output=True, text=True)
        if f": {k} slot" in out.stdout + out.stderr:
            return
        time.sleep(0.5)
    raise SystemExit(f"worker không khởi động với {k} slot")


def clear_bucket() -> None:
    """Xóa file kết quả của bench (MinIO bench nằm trong tmpfs 3 GB: đầy thì StarRocks treo ở bước ghi file)."""
    subprocess.run(["docker", "run", "--rm", "--network", "poc-data-api-net", "--entrypoint", "/bin/sh",
                    "phamducanh2k5/minio-mc", "-c", "mc alias set b http://poc-bench-minio:9000 benchadmin "
                    "benchadmin-secret >/dev/null && mc rm --recursive --force b/dapi-results >/dev/null; true"],
                   check=True, capture_output=True, env={**__import__("os").environ, "MSYS_NO_PATHCONV": "1"})


def timings(ids: list[str]) -> dict[str, dict]:
    if not ids:
        return {}
    lst = ",".join(f"'{i}'" for i in ids)
    out = subprocess.run(["docker", "exec", "poc-bench-pg", "psql", "-U", "postgres", "-Atc",
                          f"SELECT doc FROM export_job WHERE id IN ({lst})"], capture_output=True, text=True, check=True)
    jobs = [json.loads(line) for line in out.stdout.splitlines() if line.startswith("{")]
    return {j["id"]: j for j in jobs}


def submit(path: str, fmt: str) -> tuple[str, float]:
    sep = "&" if "?" in path else "?"
    st, d, ms = get(f"{path}{sep}disposition=export&format={fmt}&wait_timeout=0")
    if st not in (200, 202):
        raise RuntimeError(f"submit {path}: HTTP {st} {d}")
    return d["job_id"], time.perf_counter()


def wait(job_id: str) -> tuple[dict, float]:
    while True:
        st, d, _ = get(f"/jobs/{job_id}?wait_timeout=50", timeout=70)
        if d.get("status") in ("SUCCEEDED", "FAILED"):
            return d, time.perf_counter()


def run_jobs(specs: list[tuple[str, str]]) -> list[dict]:
    """Gửi tất cả cùng lúc (mỗi job một thread), chờ xong. Trả mỗi job: e2e_ms (gửi -> client thấy xong) + timing."""
    res: list[dict] = [None] * len(specs)  # type: ignore[list-item]

    def one(i: int, path: str, fmt: str) -> None:
        t0 = time.perf_counter()
        jid, _ = submit(path, fmt)
        d, t1 = wait(jid)
        res[i] = {"id": jid, "path": path, "format": fmt, "status": d["status"], "rows": d.get("rows"),
                  "bytes": d.get("bytes"), "e2e_ms": round((t1 - t0) * 1000), "error": d.get("error")}

    ths = [threading.Thread(target=one, args=(i, p, f)) for i, (p, f) in enumerate(specs)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    tm = timings([r["id"] for r in res])
    for r in res:
        r.update({k: v for k, v in (tm.get(r["id"], {}).get("timing") or {}).items()})
    return res


class InlineProbe:
    """Request inline nhỏ (1000 dòng narrow) liên tục, đo độ trễ trong lúc có tải export."""

    def __init__(self, gap: float = 0.2):
        self.ms: list[float] = []
        self.err = 0
        self.gap = gap
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                st, _, ms = get("/v1/bench/narrow?limit=1000", timeout=60)
                (self.ms.append(ms) if st == 200 else None)
                self.err += st != 200
            except OSError:
                self.err += 1
            time.sleep(self.gap)

    def __enter__(self):
        self._t.start()
        return self

    def __exit__(self, *a):
        self._stop.set()
        self._t.join()

    def summary(self) -> dict:
        return {"inline_n": len(self.ms), "inline_p50": round(pct(self.ms, 50)), "inline_p95": round(pct(self.ms, 95)),
                "inline_err": self.err}


def baseline_inline(sec: float = 10) -> dict:
    with InlineProbe() as p:
        time.sleep(sec)
    return p.summary()


def save(name: str, rows: list[dict]) -> None:
    RESULTS.mkdir(exist_ok=True)
    with open(RESULTS / f"{name}.jsonl", "a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def med(rs: list[dict], k: str) -> float:
    xs = [r[k] for r in rs if r.get(k) is not None]
    return round(statistics.median(xs)) if xs else float("nan")


# ------------------------------------------------------------------ thí nghiệm


def e6a(args) -> None:
    set_k(4)
    sizes = [("narrow", 1_000), ("narrow", 100_000), ("narrow", 2_000_000),
             ("wide", 1_000), ("wide", 50_000), ("wide", 500_000)]
    print(f"{'bảng':7} {'dòng':>9} {'định dạng':9} {'MB':>7} {'e2e ms':>7} {'queue':>6} {'ctas':>6} {'export':>7}")
    for api, n in sizes:
        for fmt in ("parquet", "csv"):
            rs = []
            for _ in range(args.reps):
                rs.append(run_jobs([(f"/v1/bench/{api}-n?n={n}", fmt)])[0])
                clear_bucket()
            bad = [r for r in rs if r["status"] != "SUCCEEDED"]
            row = {"exp": "e6a", "api": api, "n": n, "format": fmt, "mb": round((rs[0]["bytes"] or 0) / 1e6, 1),
                   "e2e_ms": med(rs, "e2e_ms"), "queue_ms": med(rs, "queue_ms"), "ctas_ms": med(rs, "ctas_ms"),
                   "export_ms": med(rs, "export_ms"), "failed": len(bad)}
            save("e6a", [row])
            print(f"{api:7} {n:>9} {fmt:9} {row['mb']:>7} {row['e2e_ms']:>7} {row['queue_ms']:>6} {row['ctas_ms']:>6} "
                  f"{row['export_ms']:>7}" + (f"  LỖI {bad[0]['error']}" if bad else ""))


def e6b(args) -> None:
    base = baseline_inline()
    print(f"inline lúc rảnh: p50 {base['inline_p50']} ms, p95 {base['inline_p95']} ms")
    print(f"{'K':>3} {'job':>4} {'xong s':>7} {'job/s':>6} {'e2e p50':>8} {'e2e p95':>8} {'queue p95':>9} "
          f"{'ctas p50':>8} {'export p50':>10} {'inline p50':>10} {'inline p95':>10} {'lỗi':>4}")
    for k in [int(x) for x in args.k.split(",")]:
        set_k(k)
        specs = [(f"/v1/bench/narrow-n?n={args.rows}", "parquet")] * args.jobs
        with InlineProbe() as p:
            t0 = time.perf_counter()
            rs = run_jobs(specs)
            span = time.perf_counter() - t0
        e2e = [r["e2e_ms"] for r in rs]
        row = {"exp": "e6b", "k": k, "jobs": args.jobs, "rows": args.rows, "span_s": round(span, 1),
               "jobs_per_s": round(args.jobs / span, 2), "e2e_p50": round(pct(e2e, 50)), "e2e_p95": round(pct(e2e, 95)),
               "queue_p95": round(pct([r.get("queue_ms", 0) for r in rs], 95)), "ctas_p50": med(rs, "ctas_ms"),
               "export_p50": med(rs, "export_ms"), "failed": sum(r["status"] != "SUCCEEDED" for r in rs),
               **p.summary(), "inline_idle_p50": base["inline_p50"], "inline_idle_p95": base["inline_p95"]}
        save("e6b", [row])
        clear_bucket()
        print(f"{k:>3} {args.jobs:>4} {row['span_s']:>7} {row['jobs_per_s']:>6} {row['e2e_p50']:>8} {row['e2e_p95']:>8} "
              f"{row['queue_p95']:>9} {row['ctas_p50']:>8} {row['export_p50']:>10} {row['inline_p50']:>10} "
              f"{row['inline_p95']:>10} {row['failed']:>4}")


def e6c(args) -> None:
    base = baseline_inline()
    print(f"inline lúc rảnh: p50 {base['inline_p50']} ms, p95 {base['inline_p95']} ms")
    heavy = [("/v1/bench/narrow-n?n=2000000", "csv"), ("/v1/bench/wide-n?n=500000", "parquet")] * (args.jobs // 2)
    print(f"{'K':>3} {'job':>4} {'xong s':>7} {'GB':>5} {'e2e p50':>8} {'e2e max':>8} {'ctas p50':>8} "
          f"{'export p50':>10} {'inline p50':>10} {'inline p95':>10} {'lỗi':>4}")
    for k in [int(x) for x in args.k.split(",")]:
        set_k(k)
        with InlineProbe() as p:
            t0 = time.perf_counter()
            rs = run_jobs(heavy)
            span = time.perf_counter() - t0
        e2e = [r["e2e_ms"] for r in rs]
        row = {"exp": "e6c", "k": k, "jobs": len(heavy), "span_s": round(span, 1),
               "gb": round(sum(r["bytes"] or 0 for r in rs) / 1e9, 2), "e2e_p50": round(pct(e2e, 50)),
               "e2e_max": max(e2e), "ctas_p50": med(rs, "ctas_ms"), "export_p50": med(rs, "export_ms"),
               "failed": sum(r["status"] != "SUCCEEDED" for r in rs), **p.summary(),
               "inline_idle_p50": base["inline_p50"], "inline_idle_p95": base["inline_p95"],
               "errors": [r["error"] for r in rs if r["error"]][:2]}
        save("e6c", [row])
        clear_bucket()
        print(f"{k:>3} {len(heavy):>4} {row['span_s']:>7} {row['gb']:>5} {row['e2e_p50']:>8} {row['e2e_max']:>8} "
              f"{row['ctas_p50']:>8} {row['export_p50']:>10} {row['inline_p50']:>10} {row['inline_p95']:>10} "
              f"{row['failed']:>4}" + (f"  {row['errors']}" if row["errors"] else ""))


def mem_peak_sampler(stop: threading.Event, out: list) -> None:
    while not stop.is_set():
        r = subprocess.run(["docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", "poc-dapi-bench"],
                           capture_output=True, text=True)
        v = r.stdout.split("/")[0].strip()
        try:
            num = float(v[:-3]) * (1024 if v.endswith("GiB") else 1) if v[-3:] in ("MiB", "GiB") else 0
            out.append(num)
        except ValueError:
            pass


def e6d(args) -> None:
    clear_bucket()
    set_k(4)
    job = run_jobs([("/v1/bench/narrow-n?n=2000000", "csv")])[0]
    url = f"/jobs/{job['id']}/files/0"
    mb = job["bytes"] / 1e6
    subprocess.run(["docker", "restart", "poc-dapi-bench"], check=True, capture_output=True)
    for _ in range(60):
        try:
            if get("/health", timeout=2)[0] == 200:
                break
        except OSError:
            pass
        time.sleep(0.5)
    print(f"file {mb:.0f} MB csv")
    print(f"{'song song':>9} {'tổng MB/s':>9} {'s mỗi tải p50':>14} {'s max':>6} {'RAM pod đỉnh MiB':>17} {'lỗi':>4}")
    for dl in [int(x) for x in args.dl.split(",")]:
        res: list = []
        stop, mem = threading.Event(), []
        sampler = threading.Thread(target=mem_peak_sampler, args=(stop, mem), daemon=True)
        sampler.start()
        t0 = time.perf_counter()
        ths = [threading.Thread(target=lambda: res.append(download(url))) for _ in range(dl)]
        for t in ths:
            t.start()
        for t in ths:
            t.join()
        span = time.perf_counter() - t0
        stop.set()
        sampler.join()
        ok = [r for r in res if r[0] == 200 and r[1] == job["bytes"]]
        row = {"exp": "e6d", "parallel": dl, "file_mb": round(mb), "agg_mb_s": round(mb * len(ok) / span),
               "each_s_p50": round(pct([r[2] for r in ok], 50), 2), "each_s_max": round(max(r[2] for r in res), 2),
               "pod_mem_peak_mib": round(max(mem)) if mem else None, "failed": dl - len(ok)}
        save("e6d", [row])
        print(f"{dl:>9} {row['agg_mb_s']:>9} {row['each_s_p50']:>14} {row['each_s_max']:>6} "
              f"{row['pod_mem_peak_mib']!s:>17} {row['failed']:>4}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("exp", choices=["a", "b", "c", "d"])
    ap.add_argument("--k", default="1,4,8,16")
    ap.add_argument("--jobs", type=int, default=48)
    ap.add_argument("--rows", type=int, default=1000)
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--dl", default="1,4,8")
    args = ap.parse_args()
    if args.exp == "c" and args.jobs == 48:
        args.jobs = 8
    {"a": e6a, "b": e6b, "c": e6c, "d": e6d}[args.exp](args)


if __name__ == "__main__":
    sys.exit(main())
