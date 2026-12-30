# Benchmark ngưỡng rows/bytes của Data API runtime

Mục đích: có số liệu để đặt ngưỡng một API được trả bao nhiêu dòng/bytes trong một response, và tính RAM cho mỗi
pod. Kết quả và kết luận: [RESULTS.md](RESULTS.md).

## Môi trường

| Thành phần | Thiết lập |
|---|---|
| Runtime | `poc-dapi-bench`: cùng code `dapi/app` với `dapi-api` (mount thẳng), **bỏ guard** (đo đường dữ liệu, không đo xác thực), **tắt cache** |
| Giới hạn như một pod | `BENCH_MEM` (mặc định `1g`, không swap), `BENCH_CPUS` (mặc định `1`), `BENCH_WORKERS` (mặc định `1`) |
| StarRocks | Container `poc-starrocks` local (3.5.15), cùng mạng Docker với runtime: không đi qua tunnel VPS |
| Dữ liệu | `bench.narrow`: 2 triệu dòng × 5 cột. `bench.wide`: 500k dòng × 50 cột (10 int, 10 double, 5 date, 5 datetime, 15 chuỗi 8–20 ký tự, 4 chuỗi 128 ký tự). Bảng nội bộ để thời gian StarRocks nhỏ, tách được chi phí phía FastAPI |
| API | `bench/apis/`: `/v1/bench/narrow`, `/v1/bench/wide`, chọn dòng bằng `after` + `limit` (khoảng `id`), số dòng rất cao (chỉ để đo) |
| Đo đạc | `Server-Timing` của runtime: `db` (cả chặng StarRocks), `exec` (tới khi có kết quả), `fetch` (kéo + giải mã dòng), `ser` (kiểm kiểu + dựng JSON). `BENCH_METRICS=true` thêm `X-Bench-Rss-Kb` / `X-Bench-Maxrss-Kb` (RSS hiện tại / đỉnh của process). Script đọc thêm `memory.peak` của cgroup |

Chuỗi trong dữ liệu là md5 (ngẫu nhiên) nên nén gzip kém hơn dữ liệu thật: tỷ lệ gzip ở E1 là cận dưới.

## Chạy

```bash
# 1. Dữ liệu (một lần, chạy lại được)
docker exec -i poc-starrocks mysql -uroot -h 127.0.0.1 -P 9030 < bench/sql/01-bench-data.sql
docker exec -i poc-starrocks mysql -uroot -h 127.0.0.1 -P 9030 < bench/sql/02-bench-types.sql   # kiểu khó, cho golden

# 2. Runtime
docker build -t poc-data-api/dapi:bench ./dapi
docker compose -f bench/docker-compose.bench.yml up -d
# đổi giới hạn: BENCH_MEM=2g BENCH_CPUS=2 BENCH_WORKERS=2 docker compose -f bench/docker-compose.bench.yml up -d

# 3. Thí nghiệm (kết quả: bench/results/*.jsonl)
python bench/run.py e1          # bytes mỗi dòng
python bench/run.py e2          # một request, tăng dần số dòng (mỗi điểm khởi động lại container)
python bench/run.py e3          # request lớn chặn event loop
python bench/run.py e4 --api wide --rows 25000 --conc 1,2,4,8
python bench/run.py e5 --mix wide:25000:4,wide:10000:2,narrow:100000:2 --rounds 3   # tải hỗn hợp

# Ngân sách response (mặc định bật: 130 MB mỗi process, trần 25 MB mỗi trang). Tắt để so sánh:
BENCH_BUDGET_MB=0 BENCH_PAGE_CAP_MB=0 docker compose -f bench/docker-compose.bench.yml up -d --force-recreate

# StarRocks ước lượng số dòng (EXPLAIN COSTS) sát tới đâu so với số thật
python bench/explain_probe.py

# Xuất file kiểu job (INSERT INTO FILES ra MinIO, tải qua link ký sẵn), so với trả JSON đồng bộ
#   minio-init (phamducanh2k5/minio-mc) tạo bucket dapi-results + luật tự xóa file sau 1 ngày
docker compose -f bench/docker-compose.bench.yml --profile export up -d minio minio-init
python bench/export_probe.py --audit
python bench/export_probe.py --via-temp       # so xuất thẳng với ghi bảng tạm rồi xuất

# Quyền Ranger cho luồng bảng tạm (RESULTS.md mục 9): tạo policy "dapi-test: ..." trên Ranger (VPS), user dapi_exporter,
# database dapi_tmp; chạy 20 bước kiểm quyền rồi tự dọn. --keep để giữ lại xem trên Ranger UI, --cleanup để dọn sau
python bench/tmp_table_probe.py

# E6: tải của luồng xuất file thật (?disposition=export, RESULTS.md mục 10). dapi-bench bật export + bench-redis,
# MinIO, export-worker (chạy bằng root). Script tự đổi số slot worker (BENCH_EXPORT_CONCURRENCY) và dọn bucket.
BENCH_EXPORT=true docker compose -f bench/docker-compose.bench.yml --profile export up -d
python bench/e6_export.py a                      # một job, theo cỡ kết quả
python bench/e6_export.py b --k 1,4,8,16         # 48 job nhỏ cùng lúc + độ trễ gọi thẳng
python bench/e6_export.py c --k 4,8              # 8 job lớn cùng lúc
python bench/e6_export.py d --dl 1,4,8,16        # tải file 97 MB qua pod
# Luồng thật qua netserve (trên VPS): tests/e2e/e2e_export.py

# Nguyên nhân chặng fetch chậm khi đồng thời: luồng vs process, prepared vs text, các cách chữa
docker exec -i poc-dapi-bench python - < bench/fetch_probe.py          # nguyên nhân
docker exec -i poc-dapi-bench python - fix < bench/fetch_probe.py      # cách chữa (biến thể buffered: driver không hỗ trợ)

# Sửa cách dựng response mà output phải giống từng byte: lưu bản chuẩn với code cũ, so với code mới
python bench/golden.py save prepared     # BENCH_PREPARED=false + tag text cho giao thức text
python bench/golden.py check prepared

# Cột NULL: đường dựng nhanh so với đường Pydantic cũ trên dữ liệu thật (JSON + CSV, cả hai giao thức, NULL ở cột khóa = 500)
docker exec -i -w /app poc-dapi-bench python - < bench/null_check.py

# Dọn
docker compose -f bench/docker-compose.bench.yml down
docker exec poc-starrocks mysql -uroot -h 127.0.0.1 -P 9030 -e "DROP DATABASE bench FORCE"
```

| # | Câu hỏi | Cách đo |
|---|---|---|
| E1 | Một dòng tốn bao nhiêu bytes? | JSON/CSV, trước và sau gzip, hai độ rộng |
| E2 | Một request N dòng tốn bao nhiêu thời gian và RAM? Gãy ở đâu? | Tăng dần N, mỗi điểm 3 lần trên container mới; dừng ở lỗi/OOM đầu tiên |
| E3 | Request lớn làm request nhỏ chậm bao nhiêu? | Probe `narrow?limit=10` mỗi 50 ms, so latency khi không tải và khi có một request lớn |
| E4 | Một pod chịu bao nhiêu request lớn đồng thời? | C luồng × 3 request liên tiếp, đếm lỗi/OOM, throughput, `memory.peak` |
| E5 | Tải hỗn hợp có ngân sách response thì sao? | Các nhóm `api:số dòng:số luồng`, mỗi việc = client kéo đủ số dòng bằng cursor (trang bị thu nhỏ thì kéo tiếp, 503 thì chờ `Retry-After` rồi thử lại), cùng probe request nhỏ |
