"""Benchmark ngưỡng rows/bytes của Data API runtime (bench/README.md). Chạy trên máy host, chỉ dùng thư viện chuẩn.

  python bench/run.py e1                 # bytes mỗi dòng (JSON, CSV, gzip)
  python bench/run.py e2                 # một request, tăng dần số dòng: thời gian từng chặng, RSS đỉnh
  python bench/run.py e3                 # request lớn chặn event loop: latency của request nhỏ chạy song song
  python bench/run.py e4 --api wide --rows 25000 --conc 1,2,4,8
                                         # nhiều request lớn đồng thời: OOM, lỗi, throughput
  python bench/run.py e5 --mix wide:25000:4,wide:10000:2,narrow:100000:2 --rounds 3
                                         # tải hỗn hợp, client kéo đủ số dòng bằng cursor (ngân sách response)

Mỗi điểm đo E2/E4 khởi động lại container (RSS và memory.peak của cgroup bắt đầu lại từ đầu).
Kết quả: bench/results/<thí nghiệm>.jsonl (mỗi dòng một điểm đo) + bảng in ra màn hình.
"""

import argparse
import gzip
import http.client
import json
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

HOST, PORT = "127.0.0.1", 18080
CONTAINER = "poc-dapi-bench"
RESULTS = Path(__file__).parent / "results"
CLIENT_TIMEOUT = 330

SIZES = {
    "narrow": [1_000, 10_000, 50_000, 100_000, 250_000, 500_000, 1_000_000, 2_000_000],
    "wide": [1_000, 5_000, 10_000, 25_000, 50_000, 100_000, 200_000, 500_000],
}


# ------------------------------------------------------------------ HTTP + container


def get(path: str, accept: str = "application/json") -> dict:
    """Một request, đọc hết body. Lỗi kết nối (container chết giữa chừng) trả status 0."""
    t0 = time.perf_counter()
    c = http.client.HTTPConnection(HOST, PORT, timeout=CLIENT_TIMEOUT)
    try:
        c.request("GET", path, headers={"Accept": accept})
        r = c.getresponse()
        ttfb = time.perf_counter() - t0
        body = r.read()
        return {"status": r.status, "headers": {k.lower(): v for k, v in r.getheaders()}, "body": body,
                "ms": (time.perf_counter() - t0) * 1000, "ttfb_ms": ttfb * 1000}
    except (OSError, http.client.HTTPException) as e:
        return {"status": 0, "headers": {}, "body": b"", "ms": (time.perf_counter() - t0) * 1000, "ttfb_ms": None,
                "error": f"{type(e).__name__}: {e}"}
    finally:
        c.close()


def timing(h: dict) -> dict:
    out = {}
    for part in h.get("server-timing", "").split(","):
        name, _, rest = part.strip().partition(";dur=")
        if rest:
            out[name] = float(rest)
    return out


def docker(*args: str) -> str:
    return subprocess.run(["docker", *args], capture_output=True, text=True).stdout.strip()


def container_state() -> dict:
    s = docker("inspect", "-f", "{{.State.Status}} {{.State.OOMKilled}} {{.State.ExitCode}}", CONTAINER).split()
    return {"status": s[0], "oom_killed": s[1] == "true", "exit_code": int(s[2])} if len(s) == 3 else {}


def cgroup_kb(name: str) -> int | None:
    v = docker("exec", CONTAINER, "cat", f"/sys/fs/cgroup/{name}")
    return int(v) // 1024 if v.isdigit() else None


def restart() -> int:
    """Khởi động lại container, chờ sẵn sàng, làm ấm (nạp model, mở pool). Trả RSS (KB) sau khi làm ấm."""
    docker("restart", "-t", "2", CONTAINER)
    for _ in range(120):
        r = get("/health")
        if r["status"] == 200:
            break
        time.sleep(0.5)
    else:
        sys.exit("dapi-bench không lên được: docker logs poc-dapi-bench")
    rss = 0
    for api in ("narrow", "wide"):
        r = get(f"/v1/bench/{api}?limit=10")
        rss = int(r["headers"].get("x-bench-rss-kb", 0))
    return rss


def save(exp: str, rec: dict) -> None:
    RESULTS.mkdir(exist_ok=True)
    with open(RESULTS / f"{exp}.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))] if xs else float("nan")


def mb(b: float) -> str:
    return f"{b / 1048576:.1f}"


# ------------------------------------------------------------------ E1


def e1(_args) -> None:
    """Bytes mỗi dòng theo độ rộng và định dạng."""
    restart()
    print(f"{'api':<7} {'rows':>6} {'JSON B/row':>11} {'gzip B/row':>11} {'CSV B/row':>10} {'CSV gzip':>9}")
    for api, n in (("narrow", 100_000), ("wide", 20_000)):
        j = get(f"/v1/bench/{api}?limit={n}")
        c = get(f"/v1/bench/{api}?limit={n}", accept="text/csv")
        assert j["status"] == 200 and c["status"] == 200, (j.get("error"), c.get("error"), j["body"][:200])
        rec = {"api": api, "rows": n, "json_bytes": len(j["body"]), "json_gzip": len(gzip.compress(j["body"], 6)),
               "csv_bytes": len(c["body"]), "csv_gzip": len(gzip.compress(c["body"], 6))}
        save("e1", rec)
        print(f"{api:<7} {n:>6} {rec['json_bytes'] / n:>11.0f} {rec['json_gzip'] / n:>11.0f} "
              f"{rec['csv_bytes'] / n:>10.0f} {rec['csv_gzip'] / n:>9.0f}")


# ------------------------------------------------------------------ E2


def e2(args) -> None:
    """Mỗi (bảng, số dòng): container mới, chạy REPS lần tuần tự. Dừng bảng đó ở điểm gãy đầu tiên."""
    apis = args.api.split(",") if args.api else ["narrow", "wide"]
    print(f"{'api':<7} {'rows':>9} {'MB':>7} {'total':>7} {'exec':>6} {'fetch':>7} {'ser':>7} {'other':>6} "
          f"{'RSS0':>6} {'RSSpk':>6} {'cg pk':>6} {'x resp':>6}  ms / MB")
    for api in apis:
        for n in SIZES[api]:
            rss0 = restart()
            reps = []
            fail = None
            for _ in range(args.reps):
                r = get(f"/v1/bench/{api}?limit={n}")
                if r["status"] != 200:
                    fail = {"status": r["status"], "error": r.get("error") or r["body"][:300].decode(errors="replace"),
                            **container_state()}
                    break
                t = timing(r["headers"])
                reps.append({"ms": r["ms"], "ttfb_ms": r["ttfb_ms"], "bytes": len(r["body"]), **t,
                             "maxrss_kb": int(r["headers"]["x-bench-maxrss-kb"])})
            cg_peak = cgroup_kb("memory.peak") if not fail else None
            rec = {"api": api, "rows": n, "reps": reps, "rss0_kb": rss0, "cgroup_peak_kb": cg_peak, "fail": fail,
                   "limits": limits()}
            save("e2", rec)
            if fail:
                print(f"{api:<7} {n:>9}  FAIL {fail}")
                break
            med = {k: statistics.median(x[k] for x in reps) for k in ("ms", "db", "exec", "fetch", "ser")}
            body = reps[0]["bytes"]
            peak = max(x["maxrss_kb"] for x in reps)
            other = med["ms"] - med["db"] - med["ser"]
            print(f"{api:<7} {n:>9} {mb(body):>7} {med['ms']:>7.0f} {med['exec']:>6.0f} {med['fetch']:>7.0f} "
                  f"{med['ser']:>7.0f} {other:>6.0f} {rss0 / 1024:>6.0f} {peak / 1024:>6.0f} "
                  f"{(cg_peak or 0) / 1024:>6.0f} {(peak - rss0) * 1024 / body:>6.1f}")


def limits() -> dict:
    v = docker("inspect", "-f", "{{.HostConfig.Memory}} {{.HostConfig.NanoCpus}} {{json .Config.Cmd}}", CONTAINER)
    mem, cpu, cmd = v.split(" ", 2)
    cmd = json.loads(cmd)
    env = dict(e.split("=", 1) for e in json.loads(docker("inspect", "-f", "{{json .Config.Env}}", CONTAINER) or "[]"))
    return {"mem_mb": int(mem) // 1048576, "cpus": int(cpu) / 1e9, "workers": int(cmd[cmd.index("--workers") + 1]),
            "budget_mb": float(env.get("RESPONSE_BUDGET_MB", "0")), "page_cap_mb": float(env.get("RESPONSE_PAGE_CAP_MB", "0"))}


# ------------------------------------------------------------------ E3


class Probe(threading.Thread):
    """Gửi request nhỏ đều đặn (mỗi `every` giây), ghi (thời điểm bắt đầu, latency ms, status)."""

    def __init__(self, path: str, every: float = 0.05) -> None:
        super().__init__(daemon=True)
        self.path, self.every, self.samples, self.stop = path, every, [], threading.Event()

    def run(self) -> None:
        while not self.stop.is_set():
            t = time.perf_counter()
            r = get(self.path)
            self.samples.append((t, r["ms"], r["status"], r["headers"].get("x-error-code")))
            time.sleep(max(0.0, self.every - (time.perf_counter() - t)))

    def window(self, t0: float, t1: float) -> list[float]:
        return [s[1] for s in self.samples if t0 <= s[0] <= t1]


def e3(args) -> None:
    """Probe = narrow limit=10 (một API nhỏ bình thường, vẫn chạy SQL). Đo latency của probe khi không tải và khi
    có một request lớn đang chạy."""
    restart()
    probe = Probe("/v1/bench/narrow?limit=10")
    probe.start()
    time.sleep(1)
    t0 = time.perf_counter()
    time.sleep(5)
    base = probe.window(t0, time.perf_counter())
    print(f"{'big request':<22} {'big ms':>7} {'ser ms':>7} {'probe n':>7} {'p50':>6} {'p95':>6} {'max':>6}")
    print(f"{'(không có)':<22} {'':>7} {'':>7} {len(base):>7} {pct(base, 50):>6.0f} {pct(base, 95):>6.0f} "
          f"{max(base):>6.0f}")
    save("e3", {"big": None, "probe_ms": base, "limits": limits()})
    for api, n in [(a, int(x)) for a, x in (s.split(":") for s in args.big.split(","))]:
        t0 = time.perf_counter()
        r = get(f"/v1/bench/{api}?limit={n}")
        t1 = time.perf_counter()
        lat = probe.window(t0, t1)
        t = timing(r["headers"])
        save("e3", {"big": f"{api}:{n}", "big_status": r["status"], "big_ms": r["ms"], **t, "probe_ms": lat,
                    "limits": limits()})
        print(f"{api + ' ' + str(n):<22} {r['ms']:>7.0f} {t.get('ser', 0):>7.0f} {len(lat):>7} "
              f"{pct(lat, 50):>6.0f} {pct(lat, 95):>6.0f} {max(lat, default=0):>6.0f}")
        time.sleep(2)
    probe.stop.set()


# ------------------------------------------------------------------ E4


def e4(args) -> None:
    """Mỗi mức đồng thời C: container mới, C luồng, mỗi luồng gửi `rounds` request liên tiếp (vòng kín)."""
    print(f"limits={limits()}  api={args.api} rows={args.rows}")
    print(f"{'conc':>4} {'ok':>4} {'err':>4} {'p50 ms':>7} {'p95 ms':>7} {'rows/s':>8} {'MB/s':>6} "
          f"{'cg peak':>7} {'state':<20} errors")
    for c in [int(x) for x in args.conc.split(",")]:
        restart()
        results: list[dict] = []
        lock = threading.Lock()

        def worker() -> None:
            for _ in range(args.rounds):
                r = get(f"/v1/bench/{args.api}?limit={args.rows}")
                with lock:
                    results.append({"status": r["status"], "ms": r["ms"], "bytes": len(r["body"]),
                                    "rows": int(r["headers"].get("x-row-count", 0)),
                                    "trimmed": r["headers"].get("x-page-trimmed"),
                                    "ttfb_ms": r["ttfb_ms"], **timing(r["headers"]),
                                    "error": r.get("error") or (r["body"][:200].decode(errors="replace")
                                                                if r["status"] != 200 else None)})

        t0 = time.perf_counter()
        ts = [threading.Thread(target=worker) for _ in range(c)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        wall = time.perf_counter() - t0
        state = container_state()
        peak = cgroup_kb("memory.peak") if state.get("status") == "running" else None
        ok = [x for x in results if x["status"] == 200]
        errs = sorted({f"{x['status']} {(x['error'] or '')[:60]}" for x in results if x["status"] != 200})
        rec = {"api": args.api, "rows": args.rows, "conc": c, "rounds": args.rounds, "wall_s": wall,
               "results": results, "cgroup_peak_kb": peak, "state": state, "limits": limits()}
        save("e4", rec)
        lat = [x["ms"] for x in ok]
        print(f"{c:>4} {len(ok):>4} {len(results) - len(ok):>4} {pct(lat, 50):>7.0f} {pct(lat, 95):>7.0f} "
              f"{sum(x['rows'] for x in ok) / wall:>8.0f} {sum(x['bytes'] for x in ok) / 1048576 / wall:>6.1f} "
              f"{(peak or 0) / 1024:>7.0f} {state.get('status', '?') + (' OOM' if state.get('oom_killed') else ''):<20} "
              f"{'; '.join(errs)[:120]}")


# ------------------------------------------------------------------ E5


def _next_cursor(body: bytes) -> str | None:
    """next_cursor nằm cuối body JSON: đọc đuôi thay vì parse cả trang 25 MB."""
    i = body.rfind(b'"next_cursor":')
    if i < 0:
        return None
    v = body[i + 14:].rstrip(b"}").strip()
    return None if v == b"null" else v.strip(b'"').decode()


def fetch_job(api: str, want: int) -> dict:
    """Một client cần `want` dòng: gọi trang đầu với limit=want, trang bị thu nhỏ thì kéo tiếp bằng cursor tới khi
    đủ hoặc hết dữ liệu. 503 OVERLOADED: chờ Retry-After rồi thử lại (như Envoy/client gửi lại). Lỗi khác: dừng."""
    t0 = time.perf_counter()
    got, pages, retries, trimmed, cursor, err = 0, 0, 0, 0, None, None
    while got < want:
        path = f"/v1/bench/{api}?limit={want - got}" + (f"&cursor={cursor}" if cursor else "")
        r = get(path)
        if r["status"] == 503 and r["headers"].get("x-error-code") == "OVERLOADED" and retries < 100:
            retries += 1
            time.sleep(float(r["headers"].get("retry-after", "1")))
            continue
        if r["status"] != 200:
            err = f"{r['status']} {r.get('error') or r['body'][:120].decode(errors='replace')}"
            break
        pages += 1
        got += int(r["headers"].get("x-row-count", 0))
        trimmed += bool(r["headers"].get("x-page-trimmed"))
        cursor = _next_cursor(r["body"])
        if not cursor:
            break
    return {"api": api, "want": want, "rows": got, "pages": pages, "retries": retries, "trimmed": trimmed,
            "ms": (time.perf_counter() - t0) * 1000, "error": err}


def e5(args) -> None:
    """Tải hỗn hợp: mỗi nhóm `api:số dòng:số luồng` chạy vòng kín `rounds` việc (fetch_job), cùng lúc với một probe
    request nhỏ (narrow limit=10, mỗi 50 ms). Đo: việc xong bao lâu, bao nhiêu trang/lần thử lại, OOM, RAM."""
    groups = [(a, int(n), int(t)) for a, n, t in (s.split(":") for s in args.mix.split(","))]
    lim = limits()
    print(f"limits={lim}  mix={args.mix} rounds={args.rounds}")
    restart()
    probe = Probe("/v1/bench/narrow?limit=10")
    probe.start()
    results: list[dict] = []
    lock = threading.Lock()

    def worker(api: str, n: int) -> None:
        for _ in range(args.rounds):
            j = fetch_job(api, n)
            with lock:
                results.append(j)

    t0 = time.perf_counter()
    ts = [threading.Thread(target=worker, args=(a, n)) for a, n, t in groups for _ in range(t)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    t1 = time.perf_counter()
    probe.stop.set()
    wall = t1 - t0
    state = container_state()
    peak = cgroup_kb("memory.peak") if state.get("status") == "running" else None
    plat = probe.window(t0, t1)
    pfails = [f"{s[2]} {s[3] or ''}".strip() for s in probe.samples if t0 <= s[0] <= t1 and s[2] != 200]
    pfail = f"{len(pfails)}" + (f" ({', '.join(f'{k}: {pfails.count(k)}' for k in sorted(set(pfails)))})"
                                if pfails else "")
    save("e5", {"mix": args.mix, "rounds": args.rounds, "wall_s": wall, "jobs": results, "probe_ms": plat,
                "probe_fail": pfail, "cgroup_peak_kb": peak, "state": state, "limits": lim})
    print(f"{'nhóm':<16} {'việc':>4} {'lỗi':>4} {'p50 s':>6} {'p95 s':>6} {'trang/việc':>10} {'thu nhỏ':>7} "
          f"{'thử lại':>7}  lỗi")
    for a, n, _t in groups:
        js = [j for j in results if j["api"] == a and j["want"] == n]
        ok = [j for j in js if not j["error"]]
        lat = [j["ms"] / 1000 for j in ok]
        errs = sorted({j["error"][:60] for j in js if j["error"]})
        print(f"{a + ':' + str(n):<16} {len(js):>4} {len(js) - len(ok):>4} {pct(lat, 50):>6.1f} {pct(lat, 95):>6.1f} "
              f"{statistics.mean(j['pages'] for j in ok) if ok else 0:>10.1f} {sum(j['trimmed'] for j in ok):>7} "
              f"{sum(j['retries'] for j in js):>7}  {'; '.join(errs)[:80]}")
    rows = sum(j["rows"] for j in results if not j["error"])
    print(f"tổng: {rows / wall:,.0f} dòng/s, {wall:.1f} s; RAM đỉnh {(peak or 0) / 1024:.0f} MB; "
          f"{state.get('status')}{' OOM' if state.get('oom_killed') else ''}; probe nhỏ: n={len(plat)} "
          f"p50={pct(plat, 50):.0f} ms max={max(plat, default=0):.0f} ms lỗi={pfail}")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("exp", nargs="+", choices=["e1", "e2", "e3", "e4", "e5"])
    p.add_argument("--mix", default="wide:25000:4,wide:10000:2,narrow:100000:2",
                   help="e5: các nhóm api:số dòng:số luồng")
    p.add_argument("--api", default=None, help="e2: narrow,wide (mặc định cả hai); e4: một bảng")
    p.add_argument("--reps", type=int, default=3, help="e2: số lần lặp mỗi điểm")
    p.add_argument("--big", default="wide:10000,wide:50000,wide:100000,narrow:500000", help="e3: các request lớn")
    p.add_argument("--rows", type=int, default=25_000, help="e4: số dòng mỗi request")
    p.add_argument("--conc", default="1,2,4,8", help="e4: các mức đồng thời")
    p.add_argument("--rounds", type=int, default=3, help="e4: số request mỗi luồng")
    args = p.parse_args()
    if "e4" in args.exp and not args.api:
        args.api = "wide"
    for e in args.exp:
        print(f"\n===== {e.upper()} =====")
        {"e1": e1, "e2": e2, "e3": e3, "e4": e4, "e5": e5}[e](args)


if __name__ == "__main__":
    main()
