"""Tách nguyên nhân chặng fetch chậm khi đồng thời (bench/RESULTS.md) và thử cách chữa. Cùng một câu (10k dòng
bảng rộng), N kết nối: luồng trong MỘT process so với process riêng, prepared (binary) so với text, và các cách đọc.
Chạy trong container dapi-bench:

  docker exec -i poc-dapi-bench python - < bench/fetch_probe.py
"""
import multiprocessing as mp
import sys
import threading
import time

import mysql.connector

SQL = "SELECT * FROM default_catalog.bench.wide WHERE id > {p} ORDER BY id LIMIT 10001"
LOCK = threading.Lock()


def one(prepared: bool, how: str, out) -> None:
    c = mysql.connector.connect(host="starrocks", port=9030, user="root", password="")
    cur = c.cursor(prepared=prepared, buffered=(how == "buffered") or None)
    t0 = time.perf_counter()
    cur.execute(SQL.format(p="?" if prepared else "%s"), (0,))
    t1 = time.perf_counter()
    if how == "lock":   # mỗi lúc một luồng giải mã, theo lô: luồng khác ngủ trên khóa, không giành GIL
        rows = []
        while True:
            with LOCK:
                b = cur.fetchmany(1000)
            if not b:
                break
            rows.extend(b)
    else:
        rows = cur.fetchall()
    t2 = time.perf_counter()
    out.put((round((t1 - t0) * 1000), round((t2 - t1) * 1000), len(rows)))
    c.close()


def run(mode: str, n: int, prepared: bool, how: str = "fetchall") -> None:
    q = mp.Queue()
    cls = threading.Thread if mode == "thread" else mp.Process
    ws = [cls(target=one, args=(prepared, how, q)) for _ in range(n)]
    t0 = time.perf_counter()
    for w in ws:
        w.start()
    for w in ws:
        w.join()
    res = sorted(q.get() for _ in range(n))
    print(f"{mode:<8} n={n} prepared={prepared!s:<5} {how:<14} wall={time.perf_counter() - t0:6.2f}s  "
          f"exec/fetch ms: {[(e, f) for e, f, _ in res]}", flush=True)


if __name__ == "__main__":
    print("HAVE_CEXT", mysql.connector.HAVE_CEXT, "switchinterval", sys.getswitchinterval(), file=sys.stderr)
    which = sys.argv[1] if len(sys.argv) > 1 else "cause"
    if which == "cause":
        for prepared in (True, False):
            for mode, n in (("thread", 1), ("thread", 4), ("process", 4)):
                run(mode, n, prepared)
    else:   # các cách chữa, 4 luồng
        for prepared in (True, False):
            run("thread", 1, prepared)
            run("thread", 4, prepared)
            run("thread", 4, prepared, "lock")
            # prepared + buffered: driver C báo "Cursor not available with given criteria: buffered" -> bỏ
            sys.setswitchinterval(0.0005)
            run("thread", 4, prepared, "switch=0.5ms")
            sys.setswitchinterval(0.005)
