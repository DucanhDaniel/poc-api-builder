"""Thử mô hình job kiểu BigQuery: StarRocks chạy query MỘT lần và tự ghi kết quả ra object storage (INSERT INTO FILES),
client tải file qua link ký sẵn có hạn (presigned URL), DAPI không nằm trên đường đi của dữ liệu.

Đo: thời gian StarRocks ghi file, số file, dung lượng (Parquet zstd / CSV), thời gian tải về qua link. So với trả JSON
đồng bộ qua DAPI (bench/RESULTS.md mục 2).

  docker compose -f bench/docker-compose.bench.yml --profile export up -d minio
  python bench/export_probe.py                 # chạy trên host; StarRocks local + MinIO của bench
  python bench/export_probe.py --audit         # thêm: khóa S3 trong SQL có lộ trong audit log của StarRocks không

Ký request S3 (SigV4) bằng thư viện chuẩn: runtime thật nên dùng thư viện S3 (boto3/minio).
"""
import argparse
import datetime as dt
import hashlib
import hmac
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import uuid

S3_HOST = "127.0.0.1:19000"                   # MinIO nhìn từ host (client tải file)
S3_FROM_SR = "http://poc-bench-minio:9000"    # MinIO nhìn từ StarRocks (cùng mạng Docker)
ACCESS, SECRET, REGION, BUCKET = "benchadmin", "benchadmin-secret", "us-east-1", "dapi-results"
EMPTY = hashlib.sha256(b"").hexdigest()

CASES = [("wide", 10_000), ("wide", 100_000), ("wide", 500_000),
         ("narrow", 100_000), ("narrow", 1_000_000), ("narrow", 2_000_000)]
# trả JSON đồng bộ qua DAPI (RESULTS.md mục 2, 1 CPU / 1 GB); None = pod chết vì hết RAM
SYNC = {("wide", 10_000): (13, 0.9), ("wide", 100_000): (135, 5.0), ("wide", 500_000): (673, None),
        ("narrow", 100_000): (7, 0.8), ("narrow", 1_000_000): (70, 6.0), ("narrow", 2_000_000): (141, 12.6)}


# ------------------------------------------------------------------ S3 SigV4 (thư viện chuẩn)

def _sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def _signing_key(day: str) -> bytes:
    k = _sign(("AWS4" + SECRET).encode(), day)
    for part in (REGION, "s3", "aws4_request"):
        k = _sign(k, part)
    return k


def _canonical_query(params: dict) -> str:
    return "&".join(f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(str(v), safe='-_.~')}"
                    for k, v in sorted(params.items()))


def s3(method: str, path: str, params: dict | None = None) -> bytes:
    """Request S3 ký bằng header (body rỗng)."""
    params = params or {}
    now = dt.datetime.now(dt.timezone.utc)
    amz, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    headers = {"host": S3_HOST, "x-amz-content-sha256": EMPTY, "x-amz-date": amz}
    signed = ";".join(sorted(headers))
    canon = "\n".join([method, urllib.parse.quote(path), _canonical_query(params),
                       "".join(f"{k}:{headers[k]}\n" for k in sorted(headers)), signed, EMPTY])
    scope = f"{day}/{REGION}/s3/aws4_request"
    sts = "\n".join(["AWS4-HMAC-SHA256", amz, scope, hashlib.sha256(canon.encode()).hexdigest()])
    sig = hmac.new(_signing_key(day), sts.encode(), hashlib.sha256).hexdigest()
    headers["Authorization"] = f"AWS4-HMAC-SHA256 Credential={ACCESS}/{scope}, SignedHeaders={signed}, Signature={sig}"
    url = f"http://{S3_HOST}{urllib.parse.quote(path)}" + (f"?{_canonical_query(params)}" if params else "")
    req = urllib.request.Request(url, method=method, headers={k: v for k, v in headers.items() if k != "host"})
    try:
        with urllib.request.urlopen(req) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        if method == "PUT" and e.code == 409:   # bucket đã có
            return b""
        raise


def presign(key: str, expires: int = 900) -> str:
    """Link tải có hạn (mặc định 15 phút, như Databricks EXTERNAL_LINKS): ai có link là tải được, không qua DAPI."""
    now = dt.datetime.now(dt.timezone.utc)
    amz, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    scope = f"{day}/{REGION}/s3/aws4_request"
    path = f"/{BUCKET}/{key}"
    params = {"X-Amz-Algorithm": "AWS4-HMAC-SHA256", "X-Amz-Credential": f"{ACCESS}/{scope}", "X-Amz-Date": amz,
              "X-Amz-Expires": str(expires), "X-Amz-SignedHeaders": "host"}
    canon = "\n".join(["GET", urllib.parse.quote(path), _canonical_query(params), f"host:{S3_HOST}\n", "host",
                       "UNSIGNED-PAYLOAD"])
    sts = "\n".join(["AWS4-HMAC-SHA256", amz, scope, hashlib.sha256(canon.encode()).hexdigest()])
    params["X-Amz-Signature"] = hmac.new(_signing_key(day), sts.encode(), hashlib.sha256).hexdigest()
    return f"http://{S3_HOST}{urllib.parse.quote(path)}?{_canonical_query(params)}"


def list_objects(prefix: str) -> list[tuple[str, int]]:
    xml = s3("GET", f"/{BUCKET}", {"list-type": "2", "prefix": prefix}).decode()
    return [(k, int(s)) for k, s in re.findall(r"<Key>(.*?)</Key>.*?<Size>(\d+)</Size>", xml, re.S)]


# ------------------------------------------------------------------ StarRocks

def sql(q: str) -> tuple[str, str]:
    p = subprocess.run(["docker", "exec", "-i", "poc-starrocks", "mysql", "-h", "127.0.0.1", "-P", "9030", "-uroot",
                        "-N", "-B"], input=q, capture_output=True, text=True, encoding="utf-8")
    return p.stdout, p.stderr


def via_temp(table: str, rows: int, fmt: str, job: str) -> tuple[float, float]:
    """Hai bước: (1) ghi kết quả vào bảng tạm (ở DAPI thật: chạy dưới danh tính người gọi, Ranger lọc dòng/che cột),
    (2) xuất bảng tạm ra file (ở DAPI thật: tài khoản dịch vụ, kết nối khác), rồi xóa bảng tạm.
    Trả (giây ghi bảng tạm, giây xuất file). Ở đây đều chạy bằng root: chỉ đo chi phí."""
    tmp = f"bench.tmp_{job.replace('-', '_')}"
    t0 = time.perf_counter()
    _, err = sql(f'SET query_timeout = 600;\nCREATE TABLE {tmp} PROPERTIES ("replication_num" = "1") AS '
                 f"SELECT * FROM default_catalog.bench.{table} WHERE id <= {rows};")
    t1 = time.perf_counter()
    if err.strip():
        sys.exit(f"CTAS lỗi: {err.strip()[:500]}")
    try:
        t_exp = export(table, rows, fmt, job, source=tmp)
    finally:
        sql(f"DROP TABLE IF EXISTS {tmp} FORCE;")
    return t1 - t0, t_exp


def export(table: str, rows: int, fmt: str, job: str, source: str | None = None) -> float:
    props = {"path": f"s3://{BUCKET}/{job}/", "format": fmt,
             "aws.s3.endpoint": S3_FROM_SR, "aws.s3.enable_path_style_access": "true", "aws.s3.enable_ssl": "false",
             "aws.s3.region": REGION, "aws.s3.access_key": ACCESS, "aws.s3.secret_key": SECRET}
    props.update({"compression": "zstd"} if fmt == "parquet" else
                 {"compression": "uncompressed", "csv.include_header": "true"})
    p = ",\n  ".join(f'"{k}" = "{v}"' for k, v in props.items())
    src = f"SELECT * FROM {source}" if source else f"SELECT * FROM default_catalog.bench.{table} WHERE id <= {rows}"
    q = f"SET query_timeout = 600;\nINSERT INTO FILES(\n  {p}\n)\n{src};"
    t0 = time.perf_counter()
    out, err = sql(q)
    secs = time.perf_counter() - t0
    if err.strip():
        sys.exit(f"INSERT INTO FILES lỗi: {err.strip()[:500]}")
    return secs


def download(keys: list[str]) -> tuple[float, int]:
    t0, n = time.perf_counter(), 0
    for k in keys:
        with urllib.request.urlopen(presign(k)) as r:
            while chunk := r.read(1 << 20):
                n += len(chunk)
    return time.perf_counter() - t0, n


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--audit", action="store_true")
    ap.add_argument("--via-temp", action="store_true", help="so xuất thẳng với ghi bảng tạm rồi xuất (Parquet)")
    args = ap.parse_args()
    s3("PUT", f"/{BUCKET}")
    base = min(_timed_select1() for _ in range(3))
    if args.via_temp:
        print(f"{'kết quả':<16} {'xuất thẳng s':>12} {'bảng tạm s':>10} {'xuất từ tạm s':>13} {'tổng 2 bước s':>13} "
              f"{'gấp':>5}")
        for table, rows in CASES:
            job = f"{table}-{rows}-{uuid.uuid4().hex[:8]}"
            direct = min(export(table, rows, "parquet", job + "-d") for _ in range(2)) - base
            t_tmp, t_exp = via_temp(table, rows, "parquet", job + "-t")
            t_tmp, t_exp = t_tmp - base, t_exp - base
            print(f"{table + ' ' + f'{rows:,}':<16} {direct:>12.1f} {t_tmp:>10.1f} {t_exp:>13.1f} "
                  f"{t_tmp + t_exp:>13.1f} {(t_tmp + t_exp) / direct:>5.1f}x")
            for k, _ in list_objects(job):
                s3("DELETE", f"/{BUCKET}/{k}")
        return
    print(f"(chi phí gọi StarRocks qua docker exec ≈ {base * 1000:.0f} ms, đã trừ khỏi cột 'ghi')\n")
    print(f"{'kết quả':<16} {'định dạng':<8} {'ghi s':>6} {'file':>4} {'MB':>7} {'tải s':>6} {'MB/s tải':>8} "
          f"{'JSON đồng bộ':>18}")
    for table, rows in CASES:
        for fmt in ("parquet", "csv"):
            job = f"{table}-{rows}-{fmt}-{uuid.uuid4().hex[:8]}"
            secs = export(table, rows, fmt, job) - base
            objs = list_objects(job + "/")
            size = sum(s for _, s in objs)
            dl, got = download([k for k, _ in objs])
            assert got == size, (got, size)
            mb_json, s_json = SYNC[(table, rows)]
            sync = f"{mb_json} MB, {s_json} s" if s_json else f"{mb_json} MB, chết RAM"
            print(f"{table + ' ' + f'{rows:,}':<16} {fmt:<8} {secs:>6.1f} {len(objs):>4} {size / 1048576:>7.1f} "
                  f"{dl:>6.1f} {size / 1048576 / dl:>8.0f} {sync:>18}")
            for k, _ in objs:   # dọn: MinIO của bench nằm trong RAM
                s3("DELETE", f"/{BUCKET}/{k}")
    if args.audit:   # câu INSERT nhiều dòng: tìm dòng secret_key, và tìm chính khóa trong mọi log của FE/BE
        def sh(cmd: str) -> str:
            return subprocess.run(["docker", "exec", "poc-starrocks", "sh", "-c", cmd],
                                  capture_output=True, text=True).stdout.strip()
        masked = sh("grep -h 'aws.s3.secret_key' /data/deploy/starrocks/fe/log/fe.audit.log | tail -1")
        leaked = sh(f"grep -l '{SECRET}' /data/deploy/starrocks/fe/log/* /data/deploy/starrocks/be/log/* 2>/dev/null")
        print(f"\naudit log ghi secret_key thành: {masked or '(không có dòng)'}")
        print(f"file log chứa khóa thật: {leaked or 'không có'}")


def _timed_select1() -> float:
    t0 = time.perf_counter()
    sql("SELECT 1;")
    return time.perf_counter() - t0


if __name__ == "__main__":
    main()
