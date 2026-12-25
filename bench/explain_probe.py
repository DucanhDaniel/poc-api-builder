"""StarRocks ước lượng số dòng (EXPLAIN COSTS, trước khi chạy) sát tới đâu so với số dòng thật? Và EXPLAIN tốn bao lâu?
Chạy trên host (StarRocks local, bảng bench.*):

  python bench/explain_probe.py
"""
import re
import subprocess
import time

N = "default_catalog.bench.narrow"
W = "default_catalog.bench.wide"
# (mô tả, SQL). narrow: k = (id*7919) % 100000 -> mỗi giá trị k có 20 dòng; d = 2024-01-01 + id % 700 -> mỗi ngày ~2 857 dòng
CASES = [
    ("không lọc, LIMIT 100000", f"SELECT * FROM {N} WHERE id > 0 ORDER BY id LIMIT 100000"),
    ("lọc bằng một giá trị (k = 5)", f"SELECT * FROM {N} WHERE k = 5"),
    ("lọc khoảng (k < 1000)", f"SELECT * FROM {N} WHERE k < 1000"),
    ("lọc khoảng ngày (1 tháng)", f"SELECT * FROM {N} WHERE d BETWEEN '2024-01-01' AND '2024-01-31'"),
    ("hai điều kiện độc lập", f"SELECT * FROM {N} WHERE d = '2024-03-01' AND k < 50000"),
    ("hai điều kiện tương quan", f"SELECT * FROM {N} WHERE id < 1000 AND d < '2024-01-10'"),
    ("LIKE tiền tố", f"SELECT * FROM {N} WHERE s LIKE 'ab%'"),
    ("LIKE giữa chuỗi", f"SELECT * FROM {N} WHERE s LIKE '%ab%'"),
    ("hàm trên cột (month(d) = 2)", f"SELECT * FROM {N} WHERE month(d) = 2"),
    ("GROUP BY ngày", f"SELECT d, count(*) c, sum(v) sv FROM {N} GROUP BY d"),
    ("GROUP BY ngày + HAVING", f"SELECT d, count(*) c FROM {N} GROUP BY d HAVING count(*) > 2857"),
    ("JOIN 2 bảng + lọc", f"SELECT n.id, n.s, w.s01 FROM {N} n JOIN {W} w ON n.id = w.id WHERE w.i01 < 1000"),
]


def sql(q: str) -> str:
    return subprocess.run(["docker", "exec", "-i", "poc-starrocks", "mysql", "-h", "127.0.0.1", "-P", "9030", "-uroot",
                           "-N", "-B"], input=q, capture_output=True, text=True, encoding="utf-8").stdout


def top_cardinality(plan: str) -> float:
    # node trên cùng có cardinality = node đầu tiên in ra (RESULT SINK không có); lấy số đầu tiên
    m = re.search(r"cardinality:\s*([\d.E+]+)", plan)
    return float(m.group(1)) if m else float("nan")


print(f"{'Query':34} {'Ước lượng':>11} {'Thật':>11} {'Lệch':>8} {'EXPLAIN ms':>10}")
for name, q in CASES:
    sql(f"EXPLAIN COSTS {q}")   # làm nóng
    t0 = time.perf_counter()
    plan = sql(f"EXPLAIN COSTS {q}")
    ms = (time.perf_counter() - t0) * 1000
    est = top_cardinality(plan)
    real = int(sql(f"SELECT count(*) FROM ({q}) t").strip() or -1)
    ratio = est / real if real else float("inf")
    print(f"{name:34} {est:>11,.0f} {real:>11,} {ratio:>7.2f}x {ms:>10.0f}")
