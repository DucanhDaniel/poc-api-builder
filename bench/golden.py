"""So output của runtime trước/sau khi đổi cách nhận + dựng response: phải giống từng byte.

  python bench/golden.py save [tag]    # với code cũ: lưu bench/results/golden-<tag>.json (tag: prepared | text)
  python bench/golden.py check [tag]   # với code mới: so với bản đã lưu
Hai giao thức (BENCH_PREPARED=true/false) trả kiểu Python khác nhau cho vài cột, nên lưu riêng từng bản.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from run import get  # noqa: E402

GOLDEN = Path(__file__).parent / "results" / f"golden-{sys.argv[2] if len(sys.argv) > 2 else 'prepared'}.json"
KEEP = ("content-type", "x-row-count", "x-has-more", "x-next-cursor")


def cases() -> dict:
    out = {}

    def call(name: str, path: str, csv: bool = False) -> dict:
        r = get(path, accept="text/csv" if csv else "application/json")
        out[name + (":csv" if csv else "")] = {"path": path, "status": r["status"],
                                               "headers": {k: r["headers"].get(k) for k in KEEP},
                                               "body": r["body"].decode("utf-8", errors="replace")}
        return r

    for csv in (False, True):
        call("types_all", "/v1/bench/types?limit=100", csv)
        call("types_p1", "/v1/bench/types?limit=2", csv)
        call("narrow_1000", "/v1/bench/narrow?limit=1000", csv)
        call("wide_500", "/v1/bench/wide?limit=500", csv)
        call("reorder_p1", "/v1/bench/reorder?limit=3", csv)
        call("nulls", "/v1/bench/nulls?limit=10", csv)
    for api, n in (("types", 2), ("reorder", 3)):
        cur = json.loads(out[f"{api}_p1"]["body"])["next_cursor"]
        call(f"{api}_p2", f"/v1/bench/{api}?limit={n}&cursor={cur}")
        call(f"{api}_p2", f"/v1/bench/{api}?limit={n}&cursor={cur}", True)
    return out


def main() -> None:
    mode = sys.argv[1] if len(sys.argv) > 1 else "check"
    now = cases()
    if mode == "save":
        GOLDEN.parent.mkdir(exist_ok=True)
        GOLDEN.write_text(json.dumps(now, ensure_ascii=False, indent=1), encoding="utf-8")
        for k, v in now.items():
            print(f"{k:<20} {v['status']} {len(v['body']):>8} B")
        return
    old = json.loads(GOLDEN.read_text(encoding="utf-8"))
    bad = 0
    for k, o in old.items():
        n = now.get(k)
        same = n is not None and (o["status"], o["headers"], o["body"]) == (n["status"], n["headers"], n["body"])
        if not same:
            bad += 1
            print(f"KHÁC  {k}: status {o['status']} -> {n and n['status']}, headers {o['headers']} -> "
                  f"{n and n['headers']}")
            if n and o["body"] != n["body"]:
                i = next((i for i, (a, b) in enumerate(zip(o["body"], n["body"])) if a != b),
                         min(len(o["body"]), len(n["body"])))
                print(f"      body lệch ở ký tự {i}: cũ …{o['body'][max(0, i - 60):i + 60]!r}")
                print(f"                         mới …{n['body'][max(0, i - 60):i + 60]!r}")
        else:
            print(f"GIỐNG {k}")
    print(f"\n{len(old) - bad}/{len(old)} giống")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
