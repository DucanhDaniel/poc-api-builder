# PoC Data API trên Lakehouse — FastAPI · Fusio · Data API Platform

Stack đầy đủ theo tài liệu PoC, chạy bằng một `docker compose`. DAB và WSO2 MI đã thử ngày 04/12/2026 và gỡ khỏi stack ngày 08/12/2026. Kết quả so sánh vẫn giữ ở mục [Kết quả chạy thử](#kết-quả-chạy-thử-04122026-docker-desktop-87-gb-ram-12-cpu); bản sao mã của hai phương án không còn trong thư mục này.

```
client ──► Kong gateway :9080 ──► Data API :8080 (fastapi) ──► StarRocks ──► Iceberg (HMS + HDFS)
            key-auth, rate limit,        │                                      ▲
            gzip, timeout 62s            └── Redis (cache)                       └── OpenMetadata :8595 (profile)
```

| Lớp | Service | Ghi chú |
| --- | --- | --- |
| Storage | `namenode`, `datanode` | HDFS 3.2.1, UI http://localhost:9870 |
| Catalog | `postgres-metastore`, `hive-metastore-init`, `hive-metastore` | HMS 3.1.3, schema tạo bởi job init |
| Query engine | `starrocks`, `starrocks-init` | StarRocks 3.4 allin1; Iceberg external catalog `iceberg_catalog` qua HMS; job init tạo bảng Iceberg + seed + view + user |
| Cache | `redis` | |
| Gateway | `gateway` | Kong DB-less, cấu hình ở [conf/kong/kong.yml](conf/kong/kong.yml) |
| Data API | `fastapi` | profile `fastapi`, alias mạng `data-api:8080`, cổng host 8080 |
| Tạo API từ SQL | `fastapi-admin` | đi kèm profile `fastapi`: trang quản trị http://localhost:8090/ (admin / `ADMIN_PASSWORD`) |
| Fusio (đối chứng) | `fusio`, `fusio-mysql` | profile `fusio`, cổng riêng 8070, chạy song song được với FastAPI; backend UI http://localhost:8070/apps/fusio/ (admin / `FUSIO_BACKEND_PASSWORD`) |
| Metadata | `om-mysql`, `om-elasticsearch`, `om-migrate`, `om-server` | profile `openmetadata` (~3 GB RAM) |
| SSO | `openldap`, `keycloak-db`, `keycloak`, `fusio-harden`, `fusio-sso-init` | profile `sso` (~770 MB RAM): OpenLDAP 2.6 `127.0.0.1:1389`, Keycloak 26.8 http://localhost:8180/admin/ (admin / `KEYCLOAK_ADMIN_PASSWORD`), realm `poc`; job `fusio-sso-init` nối Fusio vào Keycloak |
| Lối vào HTTPS | `pki-init`, `netserve`, `bao-cao-x` | profile `netserve`: nginx kết thúc TLS bằng cert do CA nội bộ của PoC ký; https://netserve → Fusio, https://netserve:8443 → Keycloak; `bao-cao-x` đóng vai hệ thống khác trong mạng `partner-net` |
| Công cụ | `k6`, `om-ingest` | profile `loadtest`, `om-ingest`, chạy bằng `docker compose run` |

## Chạy

```powershell
docker compose up -d --build            # hạ tầng + profile trong COMPOSE_PROFILES (.env), mặc định fastapi

docker compose --profile "*" down       # tắt hết (thêm -v để xóa luôn dữ liệu HDFS/HMS/StarRocks)
```

- Lần đầu: HDFS → HMS → StarRocks (~1–2 phút) → `starrocks-init` tạo bảng Iceberg và ghi `SEED_ROWS` dòng (mặc định 1 triệu, năm 2025). Các lần sau thấy bảng đã có dữ liệu thì bỏ qua seed.
- Bật OpenMetadata của stack: `COMPOSE_PROFILES=fastapi,openmetadata` trong `.env`, UI ở http://localhost:8595. Cần thêm ~3 GB RAM cho Docker. Nếu đã có OM chạy sẵn trên máy thì không cần profile này, chỉ cần trỏ `om-ingest` vào OM đó (xem mục OpenMetadata).

## Dữ liệu

| Bảng Iceberg (`iceberg_catalog.telecom`) | Dùng cho |
| --- | --- |
| `cdr_detail` — chi tiết cuộc gọi, partition `call_date` | API 2 (phân trang), API 3 (truy vấn nặng) |
| `cdr_daily` — tổng hợp ngày × tỉnh, partition `call_date` | API 1 (tra cứu nhỏ) |

View trong `default_catalog.api_views` (`v_kpi_daily_by_province`, `v_cdr_detail`, `v_caller_daily_usage`) ban đầu làm cho DAB. Nay Fusio (connection trỏ vào `api_views`) và catalog của Data API Platform (`DAP_CATALOG_SCHEMAS`) dùng, nên vẫn giữ.
Mọi Data API dùng user `api_reader` (chỉ SELECT, resource group `rg_data_api`).

## Gọi API

Qua gateway cần header `apikey`: `bi-local-key`, `loadtest-local-key`, hoặc `limited-local-key` (2 req/s, để kiểm `429`).

| API | FastAPI + YAML |
| --- | --- |
| 1. KPI theo tỉnh/ngày | `/v1/kpi/daily-by-province?from_date=2025-01-01&to_date=2025-01-31&province=Ha Noi` |
| 2. Chi tiết, phân trang | `/v1/cdr/detail?from_date=...&to_date=...&limit=1000` → `has_more`, `next_cursor` |
| 3. Truy vấn nặng | `/v1/cdr/caller-usage?from_date=2025-01-01&to_date=2025-12-31` |
| OpenAPI (gọi thẳng :8080) | `/openapi.json`, UI `/docs` |

```bash
# Qua gateway
curl -H "apikey: bi-local-key" "localhost:9080/v1/kpi/daily-by-province?from_date=2025-01-01&to_date=2025-01-31"

# Time travel Iceberg (FastAPI): snapshot_id lấy từ log starrocks-init hoặc
#   SELECT snapshot_id FROM iceberg_catalog.telecom.cdr_daily$snapshots;
curl "localhost:8080/v1/kpi/daily-by-province?from_date=2025-01-01&to_date=2025-01-31&snapshot_id=<id>"

# 400: khoảng ngày > 31 ngày, limit vượt max_limit, tham số lạ
curl -i "localhost:8080/v1/kpi/daily-by-province?from_date=2025-01-01&to_date=2025-04-01"

# 429 ở gateway
for i in 1 2 3 4 5; do curl -s -o /dev/null -w "%{http_code}\n" -H "apikey: limited-local-key" "localhost:9080/v1/kpi/daily-by-province?from_date=2025-01-01&to_date=2025-01-02"; done

# gzip ở gateway: so kích thước
curl -s -o /dev/null -w "%{size_download}\n" -H "apikey: bi-local-key" "localhost:9080/v1/cdr/detail?from_date=2025-01-01&to_date=2025-01-07&limit=5000"
curl -s -o /dev/null -w "%{size_download}\n" -H "apikey: bi-local-key" -H "Accept-Encoding: gzip" "localhost:9080/v1/cdr/detail?from_date=2025-01-01&to_date=2025-01-07&limit=5000"

# Timeout: hạ timeout_sec trong fastapi/apis/caller_usage.yaml xuống 6 (StarRocks query_timeout = 1s),
# `docker compose restart fastapi` -> 504 QUERY_TIMEOUT
```

## Thêm API khi đang chạy (không build, không restart)

| | FastAPI + YAML |
| --- | --- |
| Thao tác | thêm/sửa/xóa một file trong `fastapi/apis/` |
| Có hiệu lực sau | ~4 s (mỗi worker quét thư mục 5 s một lần) |
| Định nghĩa sai | từ chối, giữ nguyên bộ API cũ, lỗi xem ở `/_apis` (gồm cả SQL sai tên bảng/cột, cột response thiếu: chạy thử SQL với `LIMIT 0` trước khi lên sóng) |
| Ảnh hưởng API đang chạy | không (đo: 0 lỗi trên 70 request trong lúc thêm) |
| Ví dụ | `fastapi/apis/call_type_mix.yaml` (API 4) |

FastAPI: lúc khởi động YAML sai thì service dừng hẳn (fail-fast); khi đang chạy thì bộ YAML mới phải hợp lệ toàn bộ mới được tráo, nên không có trạng thái nửa vời. Hai worker tự quét độc lập nên có thể lệch nhau tối đa một chu kỳ quét. `/_apis` (trạng thái nạp của worker) bị gateway chặn, chỉ gọi thẳng cổng 8080.

Trên k8s: FastAPI mount `apis/` từ ConfigMap (cả thư mục, không dùng `subPath`); kubelet cập nhật file trong khoảng một phút, khung tự nạp, không cần rollout.

### Tạo API bằng cách nhập SQL trên web (FastAPI)

http://localhost:8090/, đăng nhập `admin` / `ADMIN_PASSWORD` trong `.env`. Service `fastapi-admin` dùng chung image với `fastapi`, chỉ khác lệnh chạy.

1. Dán câu SQL (tham số viết `:ten`), bấm **Phân tích SQL**: trang tìm tham số (đoán kiểu theo tên) và chạy thử `LIMIT 0` trên StarRocks để lấy tên + kiểu cột trả về.
2. Điền name, path, owner, summary; chỉnh kiểu/bắt buộc/min/max của tham số; đặt `max_limit`, khoảng ngày tối đa, cache, cột keyset nếu có.
3. **Chạy thử**: đi đúng đường xử lý của Data API (kiểm tham số, khoảng ngày, LIMIT, keyset), không cache. Lỗi SQL hiện chi tiết ở đây (Data API thật thì không trả chi tiết).
4. **Kiểm tra**: kiểm như lúc Data API nạp (cấu trúc, trùng name/path với API khác, chạy thử SQL, đủ cột response) và hiện file YAML sẽ ghi.
5. **Đăng**: ghi `fastapi/apis/<name>.yaml` (ghi file tạm rồi đổi tên, Data API không bao giờ đọc phải file ghi dở), rồi theo dõi `/_apis` tới khi API được phục vụ. **Lưu nháp** ghi vào `fastapi/drafts/`, chưa lên sóng.

Đo khi chạy thử: API mới gọi được trên :8080 sau 1–4 s, qua gateway có key-auth, rate limit, cache Redis (`X-Cache: HIT` ở lần gọi thứ hai) và có trong `/openapi.json` như API viết tay. Sửa luật (vd `max_date_range_days` 31 → 7) có hiệu lực sau ~2 s; gỡ API thì Data API trả 404 sau ~5 s.

Vì sao làm được mà không cần một "API builder" riêng: trang này chỉ là một cách khác để **viết file YAML**, nó không có runtime riêng. API tạo trên web và API viết tay qua PR là một: cùng định dạng, cùng bộ kiểm (`ApiSpec`, `load_apis`, `probe_sql` trong `main.py`), cùng hành vi.

An toàn và kiểm soát:
- Chỉ nhận một câu `SELECT`/`WITH`, không `;`, không tự viết `LIMIT`. Lớp chặn thật là user `api_reader` (chỉ SELECT) và resource group `rg_data_api`: chạy thử trên trang cũng không làm được gì hơn API thật.
- Mỗi lần đăng/gỡ, bản cũ được chép vào `fastapi/apis-history/<name>.<thời điểm>.before-publish|before-delete.yaml`. Khôi phục = chép file đó ngược lại vào `fastapi/apis/` (đã thử).
- File ghi ra có dòng đầu `# Tạo/sửa qua trang quản trị: <người>, <thời điểm>` và ghi chú thay đổi.
- Service chỉ bind 127.0.0.1, không có route qua gateway, đăng nhập HTTP Basic một tài khoản.

Chưa làm (cần nếu dùng thật): đăng nhập theo người qua SSO/LDAP, luồng duyệt (người tạo lưu nháp, người khác đăng), ghi file qua Git (commit/PR thay vì ghi thẳng thư mục) để có review và lịch sử đầy đủ. Trên k8s, trang này không ghi được vào ConfigMap đang mount; khi đó nó nên tạo PR vào repo chứa `apis/` hoặc gọi API k8s để sửa ConfigMap.

## Đối chứng: công cụ có sẵn cho "nhập SQL trên web → API"

**DBAPI**: dừng, không dựng. Mã nguồn trên GitHub chỉ là bản 1.0 cũ (76 file). Bản 4.x thực tế chỉ phát hành dạng nhị phân, link tải chính thức (`dbapi-4.0.32-bin.tar.gz`) trả 404 (04/12/2026), image Docker cũ đã bị gỡ. Theo tài liệu, bản miễn phí phải kích hoạt license theo máy, giới hạn 30 API và 1 data source.

**Fusio 7.2** (Apache-2.0, image chính thức `fusio/fusio`): dựng trong profile `fusio`, kết nối StarRocks bằng connection `SQL-Advanced` (`pdo-mysql://api_reader:...@starrocks:9030/api_views`), mỗi API = action `SQL-Query-All` + operation. Đã tái tạo API 4 (`call-type-mix`) và test qua backend API, giao diện tiếng Anh kiểm bằng Chrome.

```bash
docker compose --profile fusio up -d fusio
# token backend: OAuth2 client_credentials bằng tài khoản backend
curl -u admin:fusio_admin_pwd -d "grant_type=client_credentials&scope=backend" localhost:8070/authorization/token
```

| | Fusio 7.2 | FastAPI + trang quản trị |
| --- | --- | --- |
| Tạo/sửa/xoá khi đang chạy | Có hiệu lực ngay (< 0,15 s), định nghĩa nằm trong MySQL của Fusio | 1–5 s (worker quét `apis/`), định nghĩa là file YAML |
| Ảnh hưởng API khác khi đổi | Không lỗi | Không lỗi |
| Soạn SQL trên web | Ô soạn có tô màu cú pháp, nút Execute để chạy thử | Ô soạn, Phân tích SQL (tự lấy tham số + cột), Chạy thử |
| Tham số trong SQL | `{ten}`, bind bằng prepared statement (injection trả rỗng) | `:ten`, prepared statement |
| Kiểm tham số | **Không**: thiếu `to_date` hay ngày sai định dạng vẫn trả 200 rỗng, tham số lạ được chấp nhận, không giới hạn khoảng ngày | 400 có mã lỗi: thiếu/sai kiểu, tham số lạ, khoảng ngày quá rộng, `limit` vượt mức |
| Kiểm SQL khi tạo | **Không**: SQL sai cột vẫn tạo được, gọi mới lỗi 500 | Chạy thử `LIMIT 0`, từ chối trước khi lên sóng |
| Phân trang | Offset (`startIndex`, `count` ≤ limit), mỗi request chạy thêm một câu `COUNT(*)` bọc quanh SQL | Keyset (`next_cursor`), không đếm tổng |
| OpenAPI | Có path + tham số; response là `Passthru` (không có kiểu) trừ khi tự tạo schema | Schema response đúng kiểu sinh từ khai báo cột |
| Bắt buộc khai báo | Phải chọn schema response (`outgoing`), dù chỉ là `Passthru` | name, path, owner, summary, cột response |
| Độ trễ, cdr_daily 1 ngày, không cache | p50 63 ms, p95 76 ms | p50 29 ms, p95 46 ms |
| RAM | ~300 MB + MySQL ~300 MB | ~135 MB + trang quản trị ~50 MB |
| Governance | Audit log mọi thao tác; lịch sử phiên bản (commit) cho từng action; role backend; thùng rác + khôi phục (xoá không chặn action đang dùng, xem dưới); cờ `stability` (stable thì khoá sửa); token theo scope, rate limit theo app (hai mục này theo tài liệu, chưa thử) | File YAML có dòng người sửa/thời điểm; `apis-history/`; nếu ghi qua Git thì có review/PR |
| Quản lý bằng Git | Có `fusio deploy` (đẩy YAML vào DB) nhưng một chiều: sửa trên UI thì file lệch với DB | Bản chất là file |

Rút ra khi dựng Fusio:
- Connection `SQL` không có ô nhập cổng, nên với StarRocks (9030) phải dùng `SQL-Advanced` với URL.
- Mật khẩu trong connection lưu dạng rõ và backend API trả nguyên ra cho người có quyền backend.
- Xoá (kiểm 04/12/2026, đọc thêm mã nguồn `fusio/impl`):
  - Xoá chỉ đặt `status = 0` (vào thùng rác). Endpoint 404 ngay (~0,01 s) và biến khỏi OpenAPI. Operation đã xoá thì GET/PUT/DELETE đều trả 410.
  - Tên **và cặp method + path** vẫn bị giữ mãi: kiểm trùng đếm cả dòng đã xoá, nên tạo lại trả 400 `Operation already exists` / `same HTTP method and path`. Action cũng vậy (`Action already exists`). Backend API chỉ có khôi phục, không có xoá hẳn. Khôi phục xong vẫn 404 cho tới khi sửa operation một lần, vì khôi phục không làm mới route cache.
  - Operation `stability = stable` không xoá được (409), phải hạ xuống trước.
  - Xoá operation không xoá action của nó.
  - **Xoá action đang được dùng vẫn được phép, và API vẫn chạy (200).** Lúc chạy, Fusio tìm action theo tên mà không lọc trạng thái. Kết quả là operation chạy một action không còn hiện trên UI và không sửa được (PUT trả 410).
  - **Operation tham chiếu action bằng tên** (`action://ten`). Đổi tên action đang dùng thì mọi operation trỏ tới nó trả 500, không có cảnh báo. Tạo action mới trùng tên cũ thì operation tự chạy action mới, ở đây là SQL khác.
  - Cách né để giải phóng tên/path (đã thử, tạo lại được): trước khi xoá, PUT đổi tên operation và path sang dạng `/zz-deleted/<id>`; với action thì chỉ đổi tên khi không còn operation nào trỏ tới.
  - Quy trình xoá an toàn: xoá operation trước → kiểm không còn operation nào dùng action → mới xoá action.
- Ghim phiên bản action (kiểm 04/12/2026): khi operation chuyển experimental → stable, Fusio ghim action và schema vào commit hiện tại (`action://ten@<hash>`). Từ đó sửa SQL của action không còn ảnh hưởng tới operation; operation stable/deprecated/legacy chỉ cho đổi `stability`, và chuyển về experimental thì bỏ ghim. **Bẫy**: gọi PUT operation qua backend API mà không gửi `stability` cũng bị coi như vậy (`shouldNotChange(null) = true`), nên operation experimental bị ghim âm thầm. Đã thử: sau PUT `{"description": ...}`, sửa SQL action sang v2 mà API vẫn trả v1. Script gọi backend API phải luôn gửi kèm `stability`.
- Lỗi 404 của path không tồn tại trả body `"title": "Internal Server Error", "message": "Unknown location"` (mã HTTP vẫn là 404).
- Lỗi SQL lúc gọi trả 500 chung, không lộ chi tiết.
- Đo trên Windows phải gọi `127.0.0.1`: `localhost` thử IPv6 trước, cộng ~2 s mỗi request (lần đo đầu ra mọi API ~2 s vì lý do này).

Kết luận: Fusio đáp ứng đúng yêu cầu "nhập SQL trên web, có API ngay" và governance có sẵn tốt hơn bản tự làm (audit log, lịch sử phiên bản, role, thùng rác). Nhưng nó không giữ được hợp đồng API mà PoC cần: không kiểm tham số, không chặn khoảng ngày, không kiểm SQL trước khi lên sóng, phân trang offset kèm `COUNT(*)` mỗi request, OpenAPI không có kiểu response. Muốn có những thứ đó trên Fusio phải tự viết schema + action PHP, tức quay về viết code.

## Đo tải (k6)

Trong Git Bash cần `export MSYS_NO_PATHCONV=1` trước, nếu không đường dẫn `/scripts/...` bị đổi thành đường dẫn Windows.

```powershell
docker compose run --rm k6 run /scripts/api1.js                                  # 50 VU, 60s, qua gateway
docker compose run --rm -e VIA=direct k6 run /scripts/api1.js                    # gọi thẳng, bỏ gateway
docker compose run --rm -e VARY=1 k6 run /scripts/api1.js                        # 60 tổ hợp tháng × tỉnh (cache ấm nhanh)
docker compose run --rm -e VARY=2 k6 run /scripts/api1.js                        # khoảng ngày ngẫu nhiên, gần như không trúng cache
```

## OpenMetadata

1. Chọn OM nhận dữ liệu qua `OM_SERVER_URL` trong `.env`:
   - OM của stack (profile `openmetadata`, UI http://localhost:8595): `http://om-server:8585/api`
   - OM có sẵn trên máy, publish cổng 8585: `http://host.docker.internal:8585/api`
2. Lấy JWT của `ingestion-bot` (Settings → Bots), điền `OM_JWT_TOKEN`; chỉnh `OM_OPENAPI_URL` theo phương án (xem [conf/openmetadata/rest-ingestion.yaml](conf/openmetadata/rest-ingestion.yaml)).
3. `docker compose run --rm om-ingest` — ingest endpoint vào API Service `lakehouse_data_api` (đổi bằng `OM_SERVICE_NAME`).

Không dựng Airflow ingestion (tiết kiệm RAM), nên ingestion chạy bằng CLI. Job lineage bảng → endpoint là việc tiếp theo của PoC.

OM 2.x đổi cấu hình connector REST: URL nằm trong `openAPISchemaConnection.openAPISchemaURL`, không còn `openAPISchemaURL` ngay dưới `config` như 1.x (file ingestion đã sửa theo).

### Bảng Iceberg (qua StarRocks) → OM (đã chạy, 04/12/2026)

```bash
OM_SERVER_URL=http://host.docker.internal:8585/api OM_JWT_TOKEN=<jwt ingestion-bot> docker compose run --rm --entrypoint "metadata ingest -c /config/starrocks-ingestion.yaml" om-ingest
```

Kết quả: service `lakehouse_starrocks` → `iceberg_catalog.telecom.cdr_daily`, `cdr_detail` (loại Iceberg, đủ cột và kiểu). Cấu hình ở [conf/openmetadata/starrocks-ingestion.yaml](conf/openmetadata/starrocks-ingestion.yaml); điền tay trên UI của OM cũng theo đúng các giá trị đó.
- Connector StarRocks của OM không biết catalog: liệt kê bảng qua `information_schema` của catalog đang dùng. Phải để trống *Database Schema* (connector đưa nó vào URL; `telecom` → `Unknown database`) và thêm connection argument `init_command: SET CATALOG iceberg_catalog`, lọc schema `^telecom$`.
- User riêng `om_reader`: ngoài `USAGE` catalog + `SELECT` bảng còn cần `SELECT` trên `information_schema` của catalog Iceberg (thiếu → lỗi 5203 "SELECT privilege(s) on TABLE tables"). DBeaver duyệt cây bảng Iceberg cũng cần quyền này.
- Xem dữ liệu bằng DBeaver: dùng user `data_viewer` / `DATA_VIEWER_PASSWORD` (chỉ SELECT trên `iceberg_catalog.telecom`, `information_schema` của catalog đó và view `api_views`). Kết nối MySQL `127.0.0.1:9030`, database `iceberg_catalog.telecom`, driver properties `useSSL=false`, `allowPublicKeyRetrieval=true`.
- Host phải là `host.docker.internal:9030`: ingestion chạy trong container, `localhost` là chính container.
- OM có sẵn trên máy tắt pipeline client (`PIPELINE_SERVICE_CLIENT_ENABLED=false`), nên Test Connection và chạy ingestion từ UI không hoạt động; ingest bằng CLI.
- Bước `GetQueries` (lịch sử query từ audit log) lỗi vì StarRocks chưa bật plugin audit log; không ảnh hưởng metadata.

### Fusio → OM (đã chạy, 04/12/2026, OM 2.0.2 có sẵn trên máy)

```bash
OM_SERVER_URL=http://host.docker.internal:8585/api OM_JWT_TOKEN=<jwt ingestion-bot> \
OM_OPENAPI_URL="http://fusio/system/generator/spec-openapi?filter=default" OM_SERVICE_NAME=fusio_poc_api \
docker compose run --rm om-ingest
```

Kết quả: test connection qua, 0 lỗi, ~2,5 s. OM có service `fusio_poc_api`, collection `default`, mỗi operation một endpoint, tìm được qua search.
- `?filter=default` bỏ nhóm `authorization` của Fusio; endpoint `/` (`meta.getAbout`, thông tin hệ thống) vẫn lọt vào, muốn bỏ thì thêm `apiEndpointFilterPattern`.
- Operation dùng schema tự tạo (vd `CallTypeMixPage`): OM có đủ tham số và cột response đúng kiểu (`entry.province:STRING`, `entry.total_calls:INT`...). Operation dùng `Passthru`: response rỗng trong OM, ingest báo cảnh báo `Schema 'Passthru' not found`.
- Operation của Fusio không có tag nên mọi endpoint vào chung collection `default`; FastAPI gom theo `group` thành collection `bi_report`, `analytics`, `cdr`.
- Tham số kiểu ngày vào OM là `STRING` ở cả hai phía (OM bỏ qua `format: date`). Với FastAPI, tham số tuỳ chọn (`anyOf [kiểu, null]` của OpenAPI 3.1) vào OM là `UNKNOWN`; Fusio khai báo kiểu đơn nên không bị.
- OM không tự biết khi Fusio thêm API: phải chạy lại ingest (hoặc lên lịch ingestion trong OM).

## SSO: OpenLDAP + Keycloak (profile `sso`)

```
trình duyệt ──► Keycloak :8180 (realm poc) ──bind kiểm mật khẩu──► OpenLDAP :1389 (dc=poc,dc=local)
                     │ token OIDC (RS256, issuer http://localhost:8180/realms/poc)
                     ▼
               ứng dụng: Fusio (client "fusio"), job máy-gọi-máy (client "etl-job")
```

```powershell
docker compose --profile sso up -d --build openldap keycloak   # chỉ bật SSO, không kéo cả stack lakehouse
```

Không cần thêm `sso` vào `COMPOSE_PROFILES` nếu chỉ muốn chạy riêng. Lần đầu OpenLDAP nạp dữ liệu mẫu, Keycloak import realm từ [conf/keycloak/realm-poc.json](conf/keycloak/realm-poc.json) (~1 phút). Các lần sau giữ nguyên dữ liệu: sửa script hay file JSON thì phải xóa volume `ldap_data` / `keycloak_db` mới có hiệu lực (xóa `ldap_data` thì xóa luôn `keycloak_db`, vì user đã import gắn với `entryUUID` cũ).

**OpenLDAP** ([ldap/](ldap/)): image tự build từ Alpine 3.25 (OpenLDAP 2.6.15, 18 MB), overlay `memberOf` + `refint`, cấm đọc ẩn danh.

| Mục | DN | Ghi chú |
| --- | --- | --- |
| Admin | `cn=admin,dc=poc,dc=local` | `LDAP_ADMIN_PASSWORD`, toàn quyền |
| Service account | `cn=svc-keycloak,ou=services,dc=poc,dc=local` | `LDAP_KEYCLOAK_BIND_PASSWORD`, chỉ đọc; Keycloak bind bằng tài khoản này |
| User | `uid=an.nguyen` · `binh.tran` · `cuong.le` · `dung.pham` · `em.vo` (`ou=people`) | mật khẩu chung `LDAP_USER_PASSWORD`; họ tên tiếng Việt có dấu |
| Group | `api-admins` (an.nguyen) · `data-engineers` (an.nguyen, binh.tran, em.vo) · `api-consumers` (binh.tran, cuong.le) | `groupOfNames`; dung.pham không thuộc nhóm nào |

```bash
# Từ container (Windows thường không có ldapsearch); từ máy host dùng 127.0.0.1:1389, vd Apache Directory Studio
docker exec poc-openldap ldapsearch -LLL -x -H ldap://127.0.0.1 \
  -D cn=svc-keycloak,ou=services,dc=poc,dc=local -w ldap_svc_keycloak_pwd \
  -b ou=people,dc=poc,dc=local "(uid=binh.tran)" uid cn mail memberOf
docker exec poc-openldap ldapwhoami -x -H ldap://127.0.0.1 -D uid=cuong.le,ou=people,dc=poc,dc=local -w ldap_user_pwd
docker logs -f poc-openldap      # log từng BIND/SEARCH (mức stats): xem Keycloak hỏi LDAP những gì
```

**Keycloak**, realm `poc`:
- User Federation `ldap-poc`: `READ_ONLY`, import user khi đăng nhập lần đầu (hoặc *Sync all users* trên UI). Có 5 mapper: username ← `uid`, email ← `mail`, first/last name ← `givenName`/`sn`, group ← `ou=groups` (theo thuộc tính `member`). Cache user tối đa 5 phút (`MAX_LIFESPAN`): đổi nhóm trong LDAP có hiệu lực trong ≤ 5 phút. Để mặc định (`DEFAULT`) thì không bao giờ tự hết hạn, xem phần Fusio bên dưới.
- Realm role `fusio-user` gán cho nhóm `api-admins` và `data-engineers`. Ba nhóm khai báo sẵn trong realm JSON trùng tên với nhóm LDAP, nên group mapper dùng lại chúng thay vì tạo mới, và role mapping có từ lúc import.
- Client `fusio`: confidential, Authorization Code, redirect `http://localhost:8070/consumer/identity/*`, secret `KEYCLOAK_FUSIO_CLIENT_SECRET`. Dùng luồng đăng nhập riêng `fusio-browser`: đăng nhập xong mà không có role `fusio-user` thì *Deny access* (401, Fusio không nhận được code). Bước kiểm nằm ngoài nhánh cookie, nên user đã có phiên SSO từ ứng dụng khác cũng bị kiểm.
- Client `etl-job`: Client Credentials, secret `KEYCLOAK_ETL_CLIENT_SECRET`.
- Client `lab-cli`: public, bật Password grant **chỉ để thử bằng curl**, ứng dụng thật không dùng.
- Token có claim `groups` (tên nhóm LDAP). Access token sống 5 phút. Bật ghi event đăng nhập (*Realm settings → Events*).
- `KC_HOSTNAME=http://localhost:8180` + `KC_HOSTNAME_BACKCHANNEL_DYNAMIC=true`: trình duyệt dùng `localhost:8180`, container khác dùng `http://keycloak:8080`, issuer luôn là `http://localhost:8180/realms/poc`.

```bash
KC=http://localhost:8180/realms/poc/protocol/openid-connect
curl -s $KC/token -d grant_type=password -d client_id=lab-cli -d username=binh.tran -d password=ldap_user_pwd -d scope=openid
curl -s $KC/token -d grant_type=client_credentials -d client_id=etl-job -d client_secret=etl_kc_client_secret
curl -s http://localhost:8180/realms/poc/.well-known/openid-configuration     # discovery: mọi endpoint
```

Đã chạy thử (07/12/2026):
- 4 user và 3 group từ LDAP vào Keycloak đúng thành viên. Tên có dấu giữ nguyên.
- Password grant trả token có `groups`. Sai mật khẩu → 400 `invalid_grant`, log LDAP ghi `err=49`.
- Client credentials (`etl-job`) chạy được, service account tự tạo.
- Authorization Code mô phỏng Fusio: đăng nhập trên trang Keycloak → 302 về `/consumer/identity/1/exchange`. Đổi code và gọi userinfo qua `keycloak:8080` thành công.
- Lưu ý `name` trong userinfo là `Văn An Nguyễn` (Keycloak ghép firstName + lastName). Khi cấu hình Identity của Fusio phải đặt `name_property=preferred_username`. Nếu để mặc định `name`, Fusio từ chối vì tên user chỉ cho phép `[a-zA-Z0-9-_.]`.

### Fusio đăng nhập bằng tài khoản LDAP

```
trang login backend Fusio ──nút "Keycloak-LDAP"──► Keycloak (luồng fusio-browser) ──bind──► OpenLDAP
        ▲                                               │ chỉ user có role fusio-user (nhóm api-admins / data-engineers)
        │ token CỦA FUSIO (?access_token=...)           ▼ 302 + code
        └──── Fusio /consumer/identity/5/exchange ◄─────┘
               đổi code + gọi userinfo qua keycloak:8080, tạo user Fusio (role Backend) lần đầu
```

```powershell
docker compose --profile fusio --profile sso up -d fusio keycloak   # fusio kéo theo HDFS/HMS/StarRocks
docker compose run --rm fusio-sso-init                              # tạo/cập nhật Identity, chạy lại được
```

Mở https://netserve/apps/fusio/, bấm **Keycloak-LDAP**, đăng nhập `an.nguyen` / `ldap_user_pwd`. Cần chạy profile `netserve` và làm hai bước ở máy host (file hosts, tin CA), xem mục kế tiếp. Không dùng proxy thì đặt `FUSIO_PUBLIC_URL=http://localhost:8070` và `KEYCLOAK_PUBLIC_URL=http://localhost:8180` trong `.env`, recreate `fusio` + `keycloak`, chạy lại `fusio-sso-init` và sửa redirect URI của client `fusio` trong Keycloak (xem "Phát hiện khi làm" bên dưới).

Job `fusio-sso-init` ([scripts/fusio_sso_setup.py](scripts/fusio_sso_setup.py), Python thư viện chuẩn) gọi backend API của Fusio để tạo Identity `OpenIDConnect`:

| Trường | Giá trị |
| --- | --- |
| Tên (cũng là chữ trên nút) | `Keycloak-LDAP`. Fusio chỉ nhận `[a-zA-Z0-9-_]`: `Keycloak (LDAP)` bị 400 `Invalid identity name` |
| App | `fusio` (app của giao diện backend). Nút chỉ hiện trên trang login của app gắn với Identity |
| Role cho user mới | `Pending`: không có quyền gì, chờ admin cấp (đổi bằng `FUSIO_SSO_ROLE`). Xem mục Phân quyền bên dưới |
| Client-ID / Secret | `fusio` / `KEYCLOAK_FUSIO_CLIENT_SECRET` |
| Authorization-Uri (trình duyệt mở) | `${KEYCLOAK_PUBLIC_URL}/realms/poc/protocol/openid-connect/auth`, hiện là `https://netserve:8443/...` |
| Token-Uri, User-Info-Uri (Fusio gọi từ container) | `http://keycloak:8080/realms/poc/protocol/openid-connect/token`, `.../userinfo` |
| ID / Name / Email property | `sub` / `preferred_username` / `email`. Để mặc định `name` thì nhận "Văn An Nguyễn" và bị từ chối, vì tên user Fusio chỉ cho `[a-zA-Z0-9-_.]` |

Đã chạy thử đầu-cuối (07/12/2026), mô phỏng trình duyệt qua đúng các bước trên:

| User LDAP | Nhóm | Kết quả |
| --- | --- | --- |
| an.nguyen | api-admins, data-engineers | Vào được. Fusio tạo user `an.nguyen` (role Backend, email từ LDAP), token có scope `backend.*`, `GET /backend/operation` 200 |
| binh.tran | data-engineers, api-consumers | Vào được, như trên |
| cuong.le | api-consumers | Keycloak chặn: 401 "Tài khoản không thuộc nhóm được dùng Fusio" |
| dung.pham | (không) | Keycloak chặn, như trên |

- Đăng nhập lần 2 dùng lại đúng user Fusio cũ (khớp theo `sub`), không tạo trùng. Chạy `fusio-sso-init` lần 2 thì cập nhật Identity, không tạo thêm.
- **Gỡ user khỏi nhóm trong LDAP**: với cache `DEFAULT`, user vẫn đăng nhập được, vì Keycloak giữ nhóm trong cache. Đã đổi sang `MAX_LIFESPAN` 5 phút; hết cache (thử bằng *Clear user cache*) thì bị chặn ngay.
- **Token Fusio đã cấp không bị thu hồi theo**: sau khi user bị chặn ở Keycloak, token Fusio cũ vẫn gọi `/backend/account` được (200) tới khi hết hạn (`fusio_expire_token` = 2 ngày). Fusio chỉ tra bảng token của chính nó, không hỏi lại Keycloak. Muốn cắt ngay thì vào backend Fusio thu hồi token hoặc khóa user.
- Fusio gán **một role cố định cho mỗi Identity**, không đọc claim `groups`. Vì vậy phân quyền theo nhóm phải làm ở Keycloak (chặn hay không chặn). Muốn tách Administrator / Backend / Consumer thì mỗi mức cần một Identity và một client Keycloak riêng, mỗi client có luồng chặn theo role riêng.
- Đổi role của user sau khi đã tạo thì làm trên Fusio, xem mục Phân quyền. Đăng nhập lại không cập nhật role theo Identity.
- **Role `Backend` mặc định thiếu scope `consumer`**: token về tới `/apps/fusio/login/5?access_token=...` nhưng trang đứng trắng ở ô "Provider". Lý do: giao diện gọi `GET /consumer/account` để lấy thông tin user và nhận 401 "not in the scope", rồi không hiện lỗi. Job `fusio-sso-init` thêm `consumer` vào role (chỉ thao tác trên tài khoản, app, token của chính user). Fusio tự thêm scope mới của role cho các user đang mang role đó, nhưng **token đã cấp vẫn giữ scope cũ**: phải đăng nhập lại. (Lần kiểm đầu chỉ gọi `/backend/account` nên không bắt được lỗi này. Phát hiện khi đăng nhập bằng Chrome.)

### Phân quyền: Pending → DataEngineer (admin cấp)

Kết quả e2e ở bảng trên là lúc Identity còn gán role Backend. Từ 07/12/2026, user SSO mới nhận role `Pending`, và admin phải cấp thì mới thành DE. Job `fusio-sso-init` tạo và giữ đúng bộ scope của hai role:

| Role | Scope | Được làm |
| --- | --- | --- |
| `Pending` | `consumer.account` | Không gì: mọi menu backend bị ẩn, mọi `/backend/*` và API riêng trả 401. Giữ `consumer.account` vì giao diện gọi `GET /consumer/account` ngay sau khi đăng nhập; thiếu nó thì trang đứng trắng |
| `DataEngineer` | `backend.operation`, `action`, `schema`, `scope`, `generator`, `test`, `log`, `statistic`, `dashboard`, `account` + `consumer.account` | Dựng và mở API bằng SQL trên StarRocks. **Không** có `backend.connection`, `user`, `role`, `identity`, `app`, `token`, `config`, `firewall`, `backup`, `tenant` |
| `Backend`, `Administrator` | có sẵn của Fusio | Admin. Chỉ cấp cho nhóm `api-admins` |

Admin cấp hoặc hạ quyền:

```powershell
docker compose run --rm fusio-sso-init python -I /fusio_sso_setup.py grant em.vo DataEngineer
```

Không dùng scope gộp `backend` / `consumer`: scope không có dấu chấm được Fusio mở ra thành mọi scope con. Lệnh `grant` làm ba việc, vì Fusio có ba đặc điểm:

1. **Đặt role.**
2. **Đặt đúng bộ scope của role.** Đổi role trong Fusio không đổi scope của user, vì scope lưu riêng từng user. Giao diện gốc của Fusio cũng vậy: đổi Role trong form sửa user không tick lại scope, và lúc lưu, form gửi kèm danh sách scope cũ. Stack này dùng giao diện đã vá (xem mục "Giao diện backend đã vá"): chọn Role khác thì form tick sẵn đúng bộ scope của role đó.
3. **Thu hồi mọi token còn hạn của user.** Token mang scope tại lúc cấp, và khi nhận token Fusio không kiểm lại role hay trạng thái user. Hạ quyền hoặc khóa user mà không thu hồi thì token cũ vẫn dùng được tới 2 ngày. Giao diện không có nút thu hồi token SSO. API cũng không có lệnh thu hồi theo user, nhưng `DELETE /backend/app/{app}/token/{id}` xóa được token bất kỳ theo id. Đã thử: đặt user **Disabled** trên giao diện thì chặn được lần đăng nhập SSO mới (400), nhưng token đang có vẫn gọi `/backend/operation` được (200).

Đã thử (07/12/2026), user LDAP mới `em.vo` (nhóm data-engineers):

| Bước | Kết quả |
| --- | --- |
| Đăng nhập lần đầu | User Fusio mới, role Pending, token chỉ có `consumer.account`. `/backend/operation`, `/action`, `/connection`, `/user`, `/app`, `/dashboard`, `/scope` và `/v1/kpi/daily` đều 401. Tự gửi `PUT /consumer/account {"scopes":["backend"]}` thì scope không đổi |
| `grant em.vo DataEngineer`, đăng nhập lại | Xem và sửa operation, action, schema, scope, log được. `/backend/user` (GET, POST, PUT chính mình), `/role`, `/app`, `/token`, `/identity`, `/config`, `/firewall` đều 401 |
| Leo quyền qua scope và operation | Bị chặn. Fusio giới hạn theo category của user: sửa scope hệ thống `backend.operation` → 404; tạo scope chứa `backend.user.update` → 400; mở Public cho `backend.user.update` → 404 |
| Leo quyền qua action (lần thử đầu, trước khi siết) | **Không chặn được.** DE tạo action `SQL-Query-All` trên connection `System` (chính database của Fusio) và đọc được bảng `fusio_user`. Cùng cách này đọc được `fusio_token` (token còn hạn của admin) và `fusio_app` (secret của mọi app) |

**Mặc định, trong Fusio quyền `backend.action` tương đương admin của server.** Fusio coi user backend là người tin cậy:
- Connection `System` (database của Fusio) có sẵn từ lúc cài. Ai có `backend.connection` cũng tạo được connection loại này.
- `CLI-Processor` chạy lệnh shell trong container (`Process::fromShellCommandline`). `File-Processor` đọc file theo đường dẫn tuyệt đối. `PHP-Processor`, `Worker-*` chạy code.
- `Util-Template` render Twig **không sandbox**. Twig 3.30 vẫn nhận tên hàm PHP dạng chuỗi trong `map`/`filter` (chỉ báo deprecated), nên `{{ ['id']|map('system') }}` chạy lệnh shell.
- `HTTP-*`, `SOAP`, `GraphQL` gọi được mọi dịch vụ nội bộ từ container Fusio, ví dụ WebHDFS không xác thực.

### Siết Fusio để `DataEngineer` thành ranh giới thật (không sửa code Fusio)

| Việc | Ở đâu | Ghi chú |
| --- | --- | --- |
| Chỉ bật adapter SQL | [conf/fusio/provider.php](conf/fusio/provider.php) mount đè file của image | Đổi file phải tạo lại container `fusio`: cache DI dựng lúc khởi động và không theo dõi file này. Nâng phiên bản Fusio: so lại với `provider.php` của image mới |
| Xóa hẳn connection `System` | job `fusio-harden` (`DELETE FROM fusio_connection`), chạy tự động trước `fusio-sso-init` | **Xóa trên giao diện/API không đủ**: Fusio chỉ đặt `status=deleted`, mà khi action tra connection theo tên hoặc id thì không kiểm status, nên action vẫn đọc được database của Fusio (đã thử). Migration của Fusio không tạo lại dòng này |
| Che token trong log | job `fusio-harden`: trigger MySQL `fusio_log_redact` thay `Authorization`, `Cookie` bằng `<redacted>` lúc ghi; che luôn log cũ | `fusio-mysql` cần `--log-bin-trust-function-creators=ON` (MySQL 8 bật binlog, user không có SUPER thì không tạo được trigger). Sau khi che: 0 dòng log còn token, em.vo mở lại log cũ không thấy token |
| Bỏ `backend.connection` khỏi DataEngineer | `ROLES` trong [scripts/fusio_sso_setup.py](scripts/fusio_sso_setup.py) | Form tạo action vẫn có danh sách connection, vì server điền qua `backend.action`. DE chỉ mất phần gợi ý tên connection trong ô soạn SQL |

Đã thử lại sau khi siết (07/12/2026, em.vo role DataEngineer):

| Thử | Kết quả |
| --- | --- |
| Loại action được tạo | Chỉ còn `SQL-*` (8 loại). Form chỉ có connection `starrocks` |
| Tạo và chạy action SQL trên `starrocks` (việc của DE) | 200, chạy dưới user `api_reader` |
| `/backend/connection` (GET; POST tạo connection loại System) | 401 |
| Action SQL trên connection `System` (theo tên, theo id 1) | Tạo được, chạy lỗi 500, không ra dữ liệu |
| Tạo action `CLI-Processor`, `File-Processor`, `PHP-Processor`, `Util-Template`, `HTTP-Processor` | Không tạo được (class không còn) |
| Leo quyền qua scope, operation, user, app, token | Vẫn bị chặn như trên |

Ranh giới bây giờ nằm ở **quyền của user StarRocks `api_reader`** mà connection `starrocks` dùng: DE chạy được mọi câu SQL mà user này được phép. Nó phải là user chỉ đọc, và chỉ thấy các schema được mở.

Các giới hạn còn lại:
- Một DE thấy, sửa và xóa được **mọi** operation, action, schema và log của API dữ liệu, kể cả của DE khác và của admin, vì chúng cùng category. Phân quyền của Fusio chia theo chức năng, không theo người tạo.
- **Log từng lưu nguyên Bearer token của hệ thống gọi** (đã che, xem dòng "Che token trong log" ở bảng Siết Fusio). Fusio ghi mọi header vào `fusio_log.header` và không có tùy chọn bỏ bớt. Đã thử trước khi che: em.vo (role DataEngineer) mở `/backend/log/{id}`, lấy token của svc-bao-cao-x, gọi `/v1/kpi/daily` với tư cách svc-bao-cao-x → 200. Log request `/backend` của admin và log `/consumer` thì DE không đọc được (404, khác category). Token endpoint không bị ghi log, nên app key/secret gửi bằng Basic không lộ.
- **Firewall của Fusio cũng không gỡ khóa sớm được.** Xóa lệnh khóa IP trên giao diện chỉ đặt `status=0`, mà khi kiểm khóa Fusio không xét status. Phải đợi hết hạn (5 phút). Phát hiện khi chạy bài thử này: bài thử cố tình gây hàng chục lỗi 401/400 nên IP của nó bị khóa. Hệ thống gọi khác IP thì không bị ảnh hưởng.

### Giao diện backend đã vá: đổi Role thì tick sẵn scope; trang Hệ thống kết nối

Service `fusio` build từ [fusio/Dockerfile](fusio/Dockerfile), không dùng thẳng `fusio/fusio`:
- Stage 1 tải đúng tag giao diện có trong image (`fusio-apps-backend` v7.2.0, khác bản master), áp [fusio/backend-ui-role-scopes.patch](fusio/backend-ui-role-scopes.patch) và [fusio/backend-ui-integration.patch](fusio/backend-ui-integration.patch), chép thêm file mới từ [fusio/backend-ui/overlay/](fusio/backend-ui/overlay/), rồi build Angular. Trang Hệ thống kết nối: xem mục "Quy trình mở API".
- Stage 2 chép bản build đè lên `public/apps/fusio`. `index.html` giữ placeholder `${API_URL}` / `${APP_KEY}` để entrypoint của image (`php bin/fusio marketplace:env`) điền lúc khởi động, như bản gốc.

Patch sửa 2 file (thêm khoảng 30 dòng) trong form sửa user (`consumer/user/form`):
- Chọn Role khác → tải scope của role → **thay** danh sách scope trong form bằng scope của role, và hiện thông báo nhắc xem lại rồi lưu, đồng thời báo user phải đăng nhập lại. Admin vẫn bỏ tick hoặc thêm tick được trước khi lưu, nên vẫn cấp quyền riêng được như `svc-bao-cao-x`.
- Chỉ áp khi sửa user. Khi tạo user, server đã tự chép scope của role.
- Phải gán một object `entity` mới: `Form.set()` của ngx-fusio-sdk sửa object tại chỗ nên Angular không thấy thay đổi, và các ô scope không cập nhật.

Form sửa user vẫn không thu hồi token: hạ quyền một người thì token cũ còn dùng được tới khi hết hạn. Muốn cắt ngay thì dùng lệnh `grant`. (Với hệ thống gọi API thì trang Hệ thống kết nối có thu hồi token.)

```powershell
docker compose --profile fusio build fusio     # ~1 phút; cần mạng (GitHub + npm)
docker compose --profile fusio up -d fusio
```

Nâng `FUSIO_VERSION` thì phải đổi `BACKEND_UI_VERSION` trong Dockerfile cho khớp và kiểm patch còn áp được.

Đã kiểm (07/12/2026): image build được, Fusio phục vụ bundle mới có đoạn vá, `index.html` được điền URL và app key. SSO, quyền DE và Báo cáo X (8/8) không đổi. Đã thử trên trình duyệt: sửa user anh.hoang, chọn Pending rồi DataEngineer, form tick sẵn scope của DE; lưu xong anh.hoang đăng nhập lại thấy menu của DE.

## Mở API cho hệ thống khác qua HTTPS (profile `netserve`)

Mô phỏng mạng nội bộ bằng hai mạng Docker. Hệ thống "Báo cáo X" chỉ nằm trong `partner-net` và chỉ thấy proxy `netserve`, không thấy `fusio`, MySQL, Keycloak hay StarRocks. Như vậy giống firewall chỉ mở 443/8443 tới một máy.

```
[partner-net]                       [poc-net]
 bao-cao-x ──https:443──► netserve ──http──► fusio:80        (API, token endpoint, giao diện backend)
 trình duyệt ─https:8443─►  (nginx) ──http──► keycloak:8080   (trang đăng nhập SSO)
             cổng 80 đóng   cert CN/SAN=netserve, ký bởi "PoC Data API Internal Root CA"
```

```powershell
docker compose --profile fusio --profile sso --profile netserve up -d fusio keycloak netserve
docker compose run --rm fusio-sso-init        # cập nhật URL của app fusio + Identity theo https://netserve
docker compose run --rm bao-cao-x             # hệ thống Báo cáo X gọi API, in kết quả từng bước
```

- `pki-init` ([tls/gen-pki.sh](tls/gen-pki.sh)) tạo CA riêng (EC P-256, 10 năm) và cert `netserve` (397 ngày, SAN `DNS:netserve`). Khóa riêng chỉ nằm trong volume `pki`. Chỉ `ca.crt` được chép ra [tls/ca.crt](tls/ca.crt) để phát cho bên gọi. Chạy lại thì giữ nguyên, trừ khi cert sai SAN hoặc còn dưới 30 ngày. Lên thật: thay `netserve.crt/.key` bằng cert do CA nội bộ của công ty cấp, còn bên gọi thường đã tin sẵn CA đó.
- Cổng 8070 (Fusio) và 8180 (Keycloak) vẫn mở trên `127.0.0.1` để debug. Lối vào chính là https://netserve.
- `FUSIO_PUBLIC_URL` / `KEYCLOAK_PUBLIC_URL` trong `.env` quyết định URL mà Fusio và Keycloak dùng: issuer, redirect_uri, URL của app `fusio`.

**Máy host đóng vai máy của DE** (làm một lần, PowerShell chạy quyền admin):

```powershell
Add-Content C:\Windows\System32\drivers\etc\hosts "127.0.0.1 netserve"
certutil -user -addstore Root .\tls\ca.crt     # Chrome/Edge tin CA; Firefox: bật security.enterprise_roots.enabled
```

### Quy trình mở API: trang "Hệ thống kết nối" (admin làm trọn)

DE dựng API (operation/action/schema). Phần cấp quyền cho hệ thống gọi do **admin** làm trọn trên một trang, menu **Tích hợp → Hệ thống kết nối** (cần `backend.user`, nên DE không thấy). Mã nằm ở [fusio/backend-ui/overlay/src/app/integration/](fusio/backend-ui/overlay/src/app/integration/), build vào image cùng bản vá role.

**Wizard "Cấp API cho hệ thống mới"** gồm 4 bước:

| Bước | Admin nhập / chọn | Ghi chú |
| --- | --- | --- |
| 1. Thông tin | Mã (`bao-cao-x`), tên, đầu mối, email, IP nguồn | Mã dùng làm tên scope và app; user là `svc-<mã>`. Mã trùng thì dừng ngay. IP chỉ để ghi nhận, Fusio không chặn theo IP |
| 2. Chọn API | Tick các operation (đã bỏ operation hệ thống `/`) | API đang **Public** hiện cảnh báo, kèm ô "Tắt Public" tick sẵn. Fusio chỉ cho tắt khi operation ở trạng thái Experimental; Stable thì báo lỗi để DE xử lý |
| 3. Xem lại | Bấm **Tạo** | Lỗi giữa chừng thì bấm lại: bước nào đã có (scope, user) được dùng lại |
| 4. Bàn giao | Copy, hoặc **tải file bàn giao .txt** (URL, link CA `https://netserve/ca.crt`, key, secret, cách xin token, danh sách API) | **Secret chỉ hiện ở đây, một lần.** Nút Xong chỉ bật sau khi đã copy/tải hoặc tick xác nhận |

Wizard tự làm các bước thủ công trước đây, kể cả các bẫy của Fusio:

| Việc | Bẫy của Fusio đã xử lý |
| --- | --- |
| Tạo scope `<mã>` chỉ gồm API đã chọn | |
| Tạo user `svc-<mã>`, role Consumer, mật khẩu ngẫu nhiên (không ai dùng) | Email bắt buộc và không được trùng: bỏ trống thì dùng `svc-<mã>@integration.local` |
| Sửa lại scope của user thành `[<mã>]` | Fusio bỏ qua scope gửi lúc tạo user và chép `consumer.*` của role. Thiếu bước này thì app xin token bị 400 `invalid_scope` |
| Tạo app `<mã>`, scope `[<mã>]` | `url` bắt buộc (thiếu thì 500) |
| Luôn gửi kèm `metadata` khi sửa user/scope/app | Thiếu thì Fusio xóa metadata (user, scope) hoặc chép `parameters` đè lên (app) |

**Trang danh sách** hiện mỗi hệ thống thành một thẻ: đầu mối, IP, lần gọi gần nhất (theo log), các API được gọi (API nào còn Public thì có nhãn), các app kèm App-Key, trạng thái và số token còn hạn. Các nút:

| Nút | Làm gì | Có hiệu lực |
| --- | --- | --- |
| Sửa API | Thay danh sách operation của scope `<mã>` | Ngay, kể cả token đang dùng |
| Đổi secret | Tạo app mới `<mã>-<thời điểm>` rồi hiện secret một lần. App cũ **vẫn chạy** để bên kia chuyển dần | Fusio không có lệnh đổi secret của app có sẵn |
| Khóa (từng app) | App status 3 **và thu hồi mọi token còn hạn** của app | Ngay (401). Chỉ khóa app thì token cũ còn dùng được 2 ngày |
| Cắt quyền | Khóa mọi app, thu hồi token, khóa user (status 2) | Ngay |
| Mở lại | Bật user. App cũ vẫn khóa, cấp key mới bằng Đổi secret | |

**Không xem lại secret được trên giao diện:** trang App bỏ dòng App-Secret, `AppService` xóa `appSecret` khỏi dữ liệu trước khi hiển thị (kể cả khung JSON) ([fusio/backend-ui-integration.patch](fusio/backend-ui-integration.patch)). Đây là che ở giao diện, **không phải phân quyền**: ai có `backend.app` gọi thẳng `GET /backend/app/{id}` vẫn thấy secret, vì Fusio lưu secret dạng rõ.

Bên dưới, mỗi hệ thống vẫn chỉ là scope + user + app của Fusio, nên các trang Scope/User/App vẫn xem và sửa được. [scripts/netserve_de_publish.py](scripts/netserve_de_publish.py) là bản làm tay của cùng các bước, chạy qua backend API.

Kết quả thử (07/12/2026): chạy đúng chuỗi lệnh API mà trang gọi, từ `partner-net`, với một hệ thống tạm rồi dọn đi. **23/23 đạt**: tạo xong thì xin token 200; API được cấp 200, API không được cấp 401; thêm API thì token đang dùng gọi được ngay; đổi secret thì app mới 200 và app cũ vẫn 200; khóa app cũ thì token cũ 401 và không xin được token mới, app mới không ảnh hưởng; cắt quyền thì token đang dùng 401; mở lại thì scope giữ nguyên; metadata không mất ở bước nào. Lần chạy đầu phát hiện tạo app thiếu `url` bị 500, đã sửa. Giao diện đã build và chạy, **chưa bấm thử trên trình duyệt**.

### Phía hệ thống gọi

[partner/client.py](partner/client.py) (Python thư viện chuẩn) là mẫu tối thiểu cho bên gọi:

```
POST https://netserve/authorization/token     Basic base64(appKey:appSecret), grant_type=client_credentials
GET  https://netserve/v1/kpi/daily?...        Authorization: Bearer <token>
```

Tin CA bằng `tls/ca.crt` (không tắt kiểm tra cert). Cache token theo `expires_in` và xin token mới trước khi hết hạn 5 phút. Gặp 401 thì xin token mới và thử lại một lần. Không xin token cho mỗi request: firewall của Fusio chặn IP nếu có hơn 10 lỗi/phút tại token endpoint.

### Kết quả (07/12/2026)

`docker compose run --rm bao-cao-x` từ `partner-net`: **8/8 bước đạt**.

| # | Kiểm tra | Kết quả |
| --- | --- | --- |
| 1 | Phân giải `fusio` từ partner-net | Không được: chỉ thấy `netserve` |
| 2 | `netserve:80` | Connection refused |
| 3 | Chỉ dùng CA mặc định của hệ điều hành | `CERTIFICATE_VERIFY_FAILED` |
| 4 | Dùng `tls/ca.crt` | TLSv1.3, CN=netserve |
| 5 | `GET /v1/kpi/daily` không token | 401 |
| 6 | Secret sai | 401 `invalid_client` |
| 7 | Key/secret đúng | 200, 30 dòng |
| 8 | Gọi lần 2 | Dùng lại token, chỉ xin token 1 lần |

Kiểm thêm: SSO qua https://netserve:8443 vẫn chạy (binh.tran vào được và dùng lại user Fusio cũ; cuong.le bị chặn). Request gửi kèm `X-Real-IP: 1.2.3.4` vẫn bị Fusio ghi theo IP thật (172.20.0.3).

### Phát hiện khi làm

- **Header IP qua proxy**: nginx **không kế thừa** `proxy_set_header` ở cấp `http` nếu `location` có `proxy_set_header` riêng. Bản đầu khai báo X-Real-IP ở cấp `http` nên không được gửi đi. Hậu quả: Fusio ghi mọi request (log, firewall) theo IP của proxy 172.18.0.12. Lúc đó chỉ cần một hệ thống dò sai secret là firewall chặn luôn IP proxy, tức chặn mọi hệ thống. Đã sửa: khai báo đủ header trong từng `location` của [conf/netserve/nginx.conf](conf/netserve/nginx.conf). Header được **ghi đè** chứ không nối thêm, vì Fusio dùng nguyên giá trị header làm IP.
- **URL của app `fusio` không tự cập nhật** khi đổi `FUSIO_URL`. Trang login báo lỗi redirect_uri vì Fusio bắt redirect_uri cùng host với URL của app. `fusio-sso-init` sửa URL này.
- **Không import lại realm Keycloak** để đổi redirect URI. Fusio khớp user SSO theo `sub`, là ID do Keycloak sinh ra, nên import lại sẽ đổi ID và Fusio tạo user trùng. Realm mới import đã lấy redirect URI theo `${FUSIO_PUBLIC_URL}`. Với realm đang chạy thì sửa client `fusio` trong Keycloak admin: *Valid redirect URIs* = `https://netserve/consumer/identity/*`, *Web origins* = `https://netserve`. PoC này đã sửa bằng admin API, việc này `fusio-sso-init` không làm. Về lâu dài nên đặt ID property là một thuộc tính ổn định từ LDAP (`entryUUID`, qua mapper) trước khi có user thật. Đổi về sau thì phải sửa `remote_id` trong Fusio.
- Phân quyền DE: xem mục "Phân quyền: Pending → DataEngineer" và "Siết Fusio".
- Chưa làm: rate limit theo app (Fusio *Plan/Rate*), giảm hạn token (`fusio_expire_token` = `P2D` cố định trong `configuration.php` của image, không có biến môi trường; nên dùng `PT1H` cho máy gọi máy), mTLS.

## Data API Platform (profile `dap`): sản phẩm FastAPI thay Fusio

Cùng khung FastAPI + YAML ở trên, thêm hai phần để thành sản phẩm dùng được cho nhiều hệ thống:

```
[partner-net] hệ thống ──https──► netserve:9443 ─┬─ /oauth/token ─► Keycloak (client_credentials, token 5 phút)
                                                 └─ /v1/...      ─► dap-api ── guard ──► StarRocks
[host]        DE/admin ──http──►  127.0.0.1:8095 ──► dap-portal ── Postgres (dap-db): API, phiên bản, hệ thống, audit, usage
                                                              └── Redis (dap-redis): chính sách + bộ đếm hạn mức
```

- **Data plane** (`dap-api`): FastAPI cũ + [app/guard.py](fastapi/app/guard.py). Mỗi request: JWT RS256 (JWKS của Keycloak, đúng issuer, aud `dap-api`) → chính sách của credential trong Redis (còn hiệu lực, hệ thống không bị khóa, IP nằm trong allow-list, API đã được cấp) → **một Lua script nguyên tử**: số request đồng thời, quota ngày, tốc độ GCRA (request/phút + burst). Request bị từ chối không trừ hạn mức. 429 có `Retry-After` đúng thời điểm được gọi lại và **không bao giờ khóa IP**. Sau mỗi request ghi một dòng usage vào Redis Stream (không ghi header/token).
- **Control plane + portal** (`dap-portal`, [app/control/](fastapi/app/control/)): đăng nhập SSO (OIDC code + PKCE, phiên phía server, 5 phút hỏi lại Keycloak một lần). Vai trò lấy từ nhóm LDAP: `api-admins` → quản trị, `data-engineers` → DE. Giao diện theo bộ nhận diện của Backfill Console.
  - API: soạn SQL (duyệt bảng/cột, suy tham số và cột trả về) → lưu nháp → **đăng** (không có bước duyệt: DE tự đăng). Lúc đăng kiểm đầy đủ, kể cả chạy thử với tham số mẫu; bản làm vỡ bên đang gọi phải tick xác nhận riêng → ghi YAML nguyên tử, chờ Data API nạp xong mới ghi nhận, lỗi thì trả file cũ. Có rollback, ngừng hỗ trợ (header `Deprecation`/`Sunset`), gỡ (giải phóng tên/path, cắt quyền các hệ thống), health check định kỳ. File YAML trong `fastapi/dap-apis/` vẫn là nguồn chạy thật (đưa vào Git được), portal đối chiếu lúc khởi động.
  - Hệ thống kết nối: mỗi hệ thống một hạn mức (dùng chung cho mọi credential của nó), allow-list IP, cấp API theo từng API. Credential là client Keycloak `sys-*`. Thao tác: đổi credential có thời gian chuyển tiếp, thu hồi credential, tạm khóa/mở, thu hồi mọi token đang dùng. Tất cả có hiệu lực ngay với token còn hạn. File bàn giao chỉ hiện secret một lần, OpenAPI lọc theo API được cấp.
  - Nhật ký thao tác chỉ ghi thêm (trigger trong Postgres chặn UPDATE/DELETE), thống kê sử dụng theo hệ thống/API/mã lỗi/IP.

Chạy (cần profile `sso` + `netserve`):

```sh
docker compose --profile sso --profile netserve --profile dap up -d --build
docker compose run --rm dap-keycloak-init     # lần đầu, chạy lại được: client dap-portal, dap-control, scope dap-api-audience
# http://localhost:8095/portal/  (an.nguyen = quản trị, binh.tran = DE)
sh scripts/dap_redeploy.sh                    # sau khi sửa code: build lại, tạo lại dap-api + dap-portal
docker compose run --rm -e DAP_CLIENT_ID=sys-... -e DAP_CLIENT_SECRET=... dap-client   # hệ thống mẫu (partner/dap_client.py)
```

`dap-control` (service account của portal) chỉ có `manage-clients/view-clients/query-clients`, code chỉ chạm client tiền tố `sys-`. Keycloak không cho quyền này tạo protocol mapper, nên audience `dap-api` nằm trong client scope `dap-api-audience` do job init tạo, portal chỉ gắn scope đó vào client mới.

### Kết quả (08/12/2026)

Đăng nhập portal bằng form Keycloak thật, hệ thống `bao-cao-y` gọi từ `partner-net` qua `https://netserve:9443`:

| Kiểm tra | Kết quả |
| --- | --- |
| SSO: an.nguyen / binh.tran / cuong.le (chỉ thuộc api-consumers) | quản trị+DE / DE / **403** không vào được |
| DE đăng API (không qua duyệt, sửa 08/12) | 5 s, sau khi mọi worker đã nạp |
| DE đăng bản SQL lỗi | Bị từ chối ở bước chạy thử, Data API giữ nguyên bản cũ |
| Bản mới bỏ một cột response | Đăng không xác nhận → 409 `BREAKING_CHANGE`; có xác nhận → đăng, ghi audit |
| DE tạo hệ thống / gỡ API | 403 / 403 (chỉ quản trị) |
| Token | iss `https://netserve:8443/realms/poc`, aud `dap-api`, sống 300 s |
| API được cấp / chưa cấp / không token / chữ ký sửa / `/_apis` từ ngoài | 200 / 403 `API_NOT_GRANTED` / 401 / 401 / 404 |
| 20 request song song, hạn mức 60/phút burst 5 | **đúng 5** qua, 15 nhận 429 `Retry-After: 1`, sau 1 s gọi lại được |
| 6 request song song (không trúng cache), đồng thời tối đa 2 | **đúng 2** qua, 4 nhận 429 `CONCURRENCY_LIMITED` |
| Tạm khóa / mở lại hệ thống (token cũ vẫn còn hạn) | 403 `SYSTEM_SUSPENDED` ngay / 200 |
| Thu hồi token đang dùng | token cũ 401 `TOKEN_REVOKED`, token mới 200 |
| Allow-list `10.99.0.0/16` rồi `172.20.0.0/16` | 403 `IP_NOT_ALLOWED` (ghi đúng IP thật 172.20.0.3) / 200 |
| Quota ngày = 1 | 429 `QUOTA_EXCEEDED` |
| Đổi credential (chuyển tiếp 1 ngày) rồi thu hồi bản cũ | cả hai dùng được → bản cũ: token 401 `CREDENTIAL_REVOKED`, xin token 401; bản mới 200 |
| Ngừng hỗ trợ (sunset 31/03/2027) | header `Deprecation: true`, `Sunset`, `X-Stability: deprecated` |
| Gỡ API rồi tạo lại cùng tên/path | file YAML bị xóa, hệ thống bị cắt quyền, tạo lại được |
| Sửa nhật ký thao tác trong Postgres | `ERROR: audit_log chỉ được ghi thêm` |
| Độ trễ thêm của guard (400 request tuần tự, keep-alive, qua netserve) | `/health` p50 0,76 ms; API trúng cache qua guard p50 2,52 ms, p95 4,88 ms |

### So với Fusio (đo trên cùng stack)

| | Fusio 7.2.1 | Data API Platform |
| --- | --- | --- |
| Đếm hạn mức | `COUNT(*)` trên `fusio_log` theo user mỗi request, rồi mới `INSERT` log: không nguyên tử, `Retry-After` luôn 900 s. Đo 08/12, hạn mức 10: gọi dồn qua netserve thì 12 qua, gọi thẳng thì tới 37/50 qua | Bộ đếm trong Redis, một Lua script nguyên tử; burst đo đúng 5/5 |
| Chi phí kiểm hạn mức | Tăng theo số dòng log trong cửa sổ, MySQL có lúc chọn sai index và quét cả bảng. 50 kết nối: 415 req/s khi gần như không đếm, 177 req/s với ~39k dòng/giờ, **1,7 req/s** với 1M dòng/ngày (chi tiết: mục 9 của [file so sánh](So%20s%C3%A1nh%20Fusio%20v%C3%A0%20Data%20API%20Platform%20(FastAPI).md), script [loadtest/fusio/](loadtest/fusio/)) | Không phụ thuộc lịch sử; chưa đo dưới tải |
| Vượt hạn mức | 4xx tính vào firewall, đủ ngưỡng thì chặn IP 5 phút (đã gặp: 400 "Your IP has sent to many requests"). Mỗi hệ thống một IP riêng nên chỉ hệ thống làm sai bị chặn | 429 + `Retry-After`, không khóa IP; dò secret chỉ bị chặn ở `/oauth/token` (nginx 30/phút/IP) |
| Giới hạn số request đồng thời | Không có | Có (theo hệ thống) |
| Hạn token / thu hồi | `P2D` cố định trong image; khóa app/cắt scope có hiệu lực ngay (đã kiểm 07/12) | 5 phút; khóa/thu hồi có hiệu lực ngay |
| Phân quyền API | Scope, phải tự siết (xóa connection System, vá UI, trigger che token trong log) | Cấp theo API, DE không có quyền quản trị hệ thống |
| Quy trình API | Đăng ngay, không tự chạy thử trước (test runner phải bấm tay) | Đăng ngay (không duyệt), nhưng kiểm + chạy thử trước, chặn thay đổi làm vỡ nếu chưa xác nhận, chờ mọi worker nạp mới báo xong |
| Nơi lưu API | Database của Fusio | YAML (Git được) + lịch sử phiên bản trong Postgres |
| Nhật ký thao tác | Không tách riêng; log request có ghi nguyên header Authorization | Chỉ ghi thêm, ai làm gì, trước/sau |

### Phát hiện khi làm

- **Keycloak 26.x Admin API** từ chối token service account nếu thiếu client scope `kc-admin-api` (log debug: "Expected audience not available", rồi "missing the required admin API scope"). Job init gán scope này cho `dap-control`.
- **`manage-clients` không được tạo protocol mapper** (403 khi tạo client có mapper, kể cả thêm sau). Đây là điểm tốt: portal không tự chế được claim. Audience đi qua client scope dùng chung.
- **Keep-alive dính một worker**: kiểm "mọi worker đã nạp API" bằng httpx dùng lại kết nối nên chỉ hỏi được 1/2 worker. Sửa bằng `Connection: close` cho mỗi lần hỏi.
- IP container `netserve` đổi mỗi lần tạo lại: guard tin proxy theo tên (`TRUSTED_PROXY_HOSTS`, phân giải lại mỗi 30 s), không theo IP cố định.
- Chưa làm: chia nhiều bản `dap-portal` (các vòng nền đang giả định một bản), mTLS, cảnh báo ra ngoài (mail/chat).

## Fusio trên Kubernetes (Helm chart tự viết: `helm/fusio`)

Fusio không có Helm chart chính thức (chỉ có issue hỏi, [apioo/fusio#511](https://github.com/apioo/fusio/issues/511)). Image `fusio/fusio` viết cho **một** container: `/docker-entrypoint.sh` migrate, tạo admin, bật cron + messenger rồi chạy Apache, tất cả trong một container. Chạy nhiều replica nguyên như vậy sẽ hỏng ba chỗ:

| Vấn đề khi scale image gốc | Chart xử lý |
|---|---|
| Mọi pod tự migrate/adduser lúc khởi động, không khoá → đua nhau khi cài mới, scale, rollout | initContainer chạy migrate, adduser, harden trong `GET_LOCK` của MySQL (`files/with-lock.php`). Pod chết giữa chừng thì MySQL tự nhả khoá |
| Cron (`system:cronjob` mỗi phút, `log_rotate`/`clean` hằng tháng) chạy ở mọi pod → N replica = chạy N lần | Tách Deployment `worker` (1 bản, `Recreate`) giữ cron + `messenger:consume`; pod web chỉ chạy Apache |
| Bảng định tuyến cache trong file của từng pod, tạo/sửa API chỉ xoá cache pod nhận request → **pod khác trả 404 cho API mới đến khi restart** | Đè `resources/container.php`: cache có tuổi `cacheTtlSeconds` (mặc định 10 s) |

Phần harden của compose (bỏ connection `System`, trigger che token trong `fusio_log`, `provider.php` chỉ bật SQL) nằm trong chart: `harden.*` và `adapters` trong `values.yaml`.

**Chạy "không rate"**: cài mới có sẵn `Default` 3600/giờ (app có token) và `Default-Anonymous` 900/giờ theo IP (gọi không token). Vượt hạn mức → 429 → firewall chặn IP 5 phút (403) ở mọi pod. Fusio không có công tắc tắt rate. Đặt hạn mức thật cao **không** bỏ được câu đếm: `Service\Rate\Limiter::assertLimit` còn tìm thấy rate nào áp dụng là chạy `SELECT COUNT(*) FROM fusio_log WHERE user_id/ip = ? AND date BETWEEN now - timespan AND now` cho mỗi request. Không rate nào khớp thì nó `return` trước câu COUNT. Vì vậy `rateLimits.default: off` / `rateLimits.anonymous: off` đặt 2 rate này `status = 0`. Rate riêng gắn cho app hay operation cụ thể vẫn có hiệu lực, và vẫn COUNT, trong đúng phạm vi đó.

Câu SQL cho mỗi request vào một API SQL công khai, rate `off` (đo bằng general_log trên minikube). Tất cả vào DB của Fusio, trừ câu nghiệp vụ:

| # | Câu | Ghi chú |
|---|---|---|
| 1 | `SELECT … FROM fusio_operation` | tìm operation |
| 2 | `SELECT COUNT(*) FROM fusio_firewall` | kiểm IP bị chặn; bảng nhỏ |
| 3 | `SELECT … fusio_rate_allocation JOIN fusio_rate` | tìm rate; `off` thì dừng ở đây |
| 4 | `INSERT INTO fusio_log` | ghi log mỗi request (không tắt được) |
| 5–6 | `SELECT … fusio_action`, `SELECT … fusio_connection` | |
| 7 | câu SQL của API | kết nối riêng tới nguồn |
| 8 | `UPDATE fusio_log SET response_code …` | |
| (+1) | `SELECT COUNT(*) FROM fusio_log …` | chỉ khi còn rate áp dụng; câu duy nhất chậm dần theo kích thước log |

Gọi có token thì thêm tra `fusio_token` và `fusio_scope_operation`. PHP mở kết nối DB mới cho mỗi request (2 kết nối nếu nguồn là DB khác).

Pod web có `preStop` (chờ `preStopSleepSeconds` rồi `apache2ctl -k graceful-stop`). Thiếu nó thì SIGTERM dừng Apache ngay trong khi Service vẫn gửi request tới, nên mỗi lần rollout rớt vài kết nối. Probe dùng `/system/about`, không dùng `/system/health`: endpoint đó kiểm mọi connection, nên khi StarRocks chậm thì mọi pod bị rút khỏi Service.

```bash
# môi trường thật: DB ngoài (MySQL 8, bật log_bin_trust_function_creators nếu giữ harden.redactLogTrigger), Secret có sẵn
helm install fusio helm/fusio -n fusio --create-namespace \
  --set image.repository=<registry>/poc-fusio --set publicUrl=https://fusio.<domain> \
  --set externalDatabase.host=<mysql> --set existingSecret=fusio-secret   # key: project-key, db-password, backend-password
# thử trên kind/minikube: MySQL đi kèm
kind load docker-image poc-fusio:7.2.1
helm install fusio helm/fusio -f helm/fusio/values-local.yaml -n fusio --create-namespace
```

Kiểm 08/12/2026 trên Docker (chưa có cluster/helm trên máy này; dùng đúng script + biến môi trường của chart, image `poc-fusio:7.2.1`, MySQL mới):
- 3 pod khởi động cùng lúc: một pod migrate 22 migration + tạo admin + xoá `System`, hai pod còn lại chờ khoá rồi bỏ qua.
- Pod web không có cron/messenger. Worker có cron + `messenger:consume`, và `run_cron.sh cronjob` chạy được.
- Tạo API trên pod A, gọi pod B: pod B trả 200 sau **9,9 s**. Xoá trên A, B trả 404 sau **9,6 s**. Đối chứng với pod B giữ cache như image gốc (TTL 0): sau 60 s pod B vẫn 404 cho API mới.
- Header `Authorization` gửi vào bị che trong `fusio_log`.

Kiểm lại 08/12/2026 trên minikube (VPS thử, Kubernetes 1.35.1, helm 3.20, `values-local.yaml`):
- `helm lint` đạt với cả MySQL đi kèm lẫn DB ngoài. Thiếu DB hoặc secret thì báo lỗi rõ cần gì.
- `helm install --wait`: 2 web + worker + MySQL lên trong khoảng 90 s, 0 restart. Một pod migrate, pod kia chờ khoá rồi bỏ qua. Worker chờ schema xong mới chạy.
- Tạo API qua pod A (port-forward thẳng vào pod), pod B thấy sau **9,3 s**; xoá thì B trả 404 sau **9,6 s**.
- Có tải liên tục qua Service (pod curl trong cluster):
  - Lần đầu: 89 lỗi 403. Không phải do rollout: IP pod curl gọi đủ 900 lần/giờ của `Default-Anonymous` thì bị firewall chặn. Từ đó có `rateLimits`.
  - Sau khi nâng rate: rolling upgrade rớt **8/1714** request (Apache bị dừng ngay khi nhận SIGTERM).
  - Thêm `preStop`: rolling upgrade + scale 3→2 được **2194 request, 0 lỗi**.
- Rate (đếm bằng general_log, 50 request không token + 50 có token):
  - Hạn mức `1000000000/PT1H`: **102 câu COUNT trên `fusio_log`** (1 câu/request).
  - Rate `off`: **0 câu COUNT**. 1200 request liên tiếp từ một IP đều 200, không 429 hay 403.

Lưu ý:
- `secrets.dbPassword` chỉ dùng ký tự an toàn trong URL, vì Fusio đọc DB qua chuỗi `pdo-mysql://user:pass@host/db`.
- Đổi `secrets.projectKey` làm mọi token đang cấp mất hiệu lực.
- Rate limit của Fusio đếm trên DB, đúng giữa các pod. Firewall cũng vậy: 429 nhiều thì IP bị chặn ở mọi pod. Ingress phải ghi đè `X-Real-IP`.
- `offline` (mặc định `true`) cắt 2 chỗ Fusio tự gọi ra Internet dù không cấu hình gì. Mạng nội bộ DROP gói tin thì cả hai đều treo (gặp thật trên VPS thử ngày 09/12/2026):
  - Marketplace (`api.fusio-project.org`): mỗi lần pod web khởi động, `marketplace:env` (bước điền `API_URL` vào giao diện backend) gọi marketplace trước, lỗi mới dùng app có sẵn trong image. Khi treo, kết nối chờ khoảng 2 phút, startup probe giết pod, và pod web không bao giờ lên. Cách xử lý: `hostAliases` trỏ host này về 127.0.0.1, bị từ chối ngay nên bước này xong trong 0 s.
  - sdkgen.app: mỗi lần sinh tài liệu (`/system/generator/spec-openapi`, `spec-typeapi`), PSX gọi `https://api.sdkgen.app/types` và không bắt lỗi kết nối. Khi treo thì request treo theo, trỏ về 127.0.0.1 thì thành 500. Cách xử lý: `container.php` gỡ `SDKgenRepository`, chỉ còn các generator cục bộ. Sau khi sửa, spec-openapi trả 200 trong 0,3 s, có đủ các mã lỗi khai báo ở Throws.

- `networkPolicy.enabled` (mặc định `true`) chặn mọi đường vào/ra trừ những đường cần: web nhận từ namespace `ingress-nginx` (cổng 80); web/worker gọi ra DNS và DB của Fusio; MySQL đi kèm chỉ nhận từ web/worker. **Không có đường ra Internet**. Các đường Fusio thật sự cần thêm (StarRocks của các Connection, Keycloak cho SSO, SMTP) khai trong `networkPolicy.extraEgress`. Thiếu khai báo thì kết nối tới đó sẽ treo đến timeout. Khi dùng DB ngoài phải khai `networkPolicy.databaseCIDR`, thiếu thì chart báo lỗi. Phải giữ `offline: true`: NetworkPolicy DROP gói tin, nên không có `offline` thì pod web sẽ treo lúc khởi động.
  - Cần CNI thực thi NetworkPolicy (Calico, Cilium…). Minikube trên VPS thử dùng CNI `bridge`, loại này **không** thực thi: object vẫn tạo được nhưng không chặn gì.
  - Kiểm 09/12/2026 trên một cụm minikube riêng chạy Calico (đã xoá sau khi thử). 4 pod lên bình thường. Pod không có policy ra được google.com (200), còn pod web và worker thì không ra được google.com, 1.1.1.1 hay api.sdkgen.app (timeout), dù DNS vẫn phân giải. Pod ở namespace khác không gọi được web:80 lẫn mysql:3306. Qua ingress: `/system/about`, `/apps/fusio/`, `spec-openapi` và token đều 200.

### Mở giao diện qua ingress + HTTPS (minikube trên VPS thử)

`values-ingress-local.yaml` phủ lên `values-local.yaml`: bật ingress-nginx cho host `fusio.poc.internal` và đặt `publicUrl: https://fusio.poc.internal`. Giao diện backend gọi API theo `publicUrl`, nên `publicUrl` phải trùng host. Cert do CA nội bộ của PoC ký (cùng CA với `netserve`). Ký bằng `tls/gen-pki.sh` với `TLS_HOSTNAME=fusio.poc.internal` trên volume `pki`, rồi nạp vào Secret `fusio-tls`. Khoá riêng đi thẳng qua stdin, không để lại file trên VPS.

```bash
minikube addons enable ingress
kubectl -n fusio create secret tls fusio-tls --cert=fusio.poc.internal.crt --key=fusio.poc.internal.key
helm upgrade fusio helm/fusio -n fusio -f helm/fusio/values-local.yaml -f helm/fusio/values-ingress-local.yaml
```

Ingress chỉ nghe trên IP của minikube (192.168.49.2), không mở ra Internet. Vào từ máy Windows qua SSH tunnel. Tunnel bind vào `127.0.0.2` để không đụng `netserve` (127.0.0.1:443 của compose):

```bash
ssh -i ~/.ssh/poc_vps_ed25519 -o IdentitiesOnly=yes -N -L 127.0.0.2:443:192.168.49.2:443 <user>@<vps>
# hosts (quyền admin): 127.0.0.2 fusio.poc.internal   -> https://fusio.poc.internal/apps/fusio/
```

Kiểm 09/12/2026:
- HTTP trả 308 sang HTTPS. Cert được `tls/ca.crt` xác thực. Giao diện trả 200 với `API_URL = https://fusio.poc.internal/`.
- Token backend lấy được (`iss` = `https://fusio.poc.internal`), cả từ trong VPS lẫn qua tunnel từ máy Windows.
- curl trên Windows (Schannel) cần `--ssl-no-revoke`, vì CA nội bộ không có CRL. Trình duyệt không cần.
- Chưa có SSO: Keycloak/LDAP mới có trong compose. Trên minikube chỉ đăng nhập bằng admin do chart tạo.

## Kết quả chạy thử (04/12/2026, Docker Desktop 8.7 GB RAM, 12 CPU)

> DAB và WSO2 MI đã gỡ khỏi stack ngày 08/12/2026 (không dùng nữa). Số liệu của hai phương án dưới đây giữ lại làm căn cứ so sánh, nhưng không chạy lại được từ thư mục này nữa.

Hạ tầng: HDFS, HMS, StarRocks 3.4.8 + Iceberg, Redis, Kong đều lên và qua healthcheck. Job init tạo bảng Iceberg, seed 1 triệu dòng, view, user và resource group. Dữ liệu giữ nguyên sau khi Docker khởi động lại. `api_reader` đọc được bảng 3 cấp `iceberg_catalog.telecom.*`, time travel `FOR VERSION AS OF` chạy được.

| Hạng mục | FastAPI + YAML | DAB 1.4.26 | WSO2 MI 4.3.0 |
| --- | --- | --- | --- |
| Chạy với StarRocks | Đạt (server-side prepared statement) | **Không đạt**: introspect được, nhưng mọi truy vấn lỗi vì SQL sinh ra dùng `JSON_ARRAYAGG` (StarRocks không có) và `JSON_OBJECT` với cột date/datetime | Đạt (JDBC, bảng 3 cấp) |
| OpenAPI | Sinh từ YAML: schema response đúng kiểu, `tags`, `operation_id`, mã lỗi 400/500/503/504, `maximum` cho `limit` | Không có tham số nghiệp vụ (chỉ `$filter`…), không `tags`, bigint thành `number` | Viết tay, nội dung tương đương FastAPI, nhưng không được đối chiếu với cài đặt |
| Chặn khoảng ngày / `limit` / tham số lạ | 400 có hướng dẫn | — | 400 có hướng dẫn (cùng mã lỗi) |
| Keyset + `has_more` | Có (`next_cursor`) | — | Có (`next_cursor`) |
| Định dạng | JSON phẳng, CSV | — | JSON phẳng (không có CSV) |
| Cache | Redis, dùng chung giữa các worker | — | Mediator cache trong bộ nhớ của từng node, header `X-Cache` |
| Lỗi backend | 503 / 504 / 500, chi tiết chỉ ghi log | — | 503 (đã thử bằng cách dừng StarRocks) / 504 / 500, chi tiết chỉ ghi log |
| Time travel (`snapshot_id`) | Có | — | Không làm |
| SQL injection (`province=x' OR '1'='1`) | Trả rỗng | — | Trả rỗng |
| Gateway | key-auth 401 / 429 / gzip 701 KB → 102 KB | Định tuyến được | key-auth 401, chặn data service nội bộ `/services` (404) |
| RAM container khi có tải | ~180 MB | — | ~1,3 GB (thêm ~260 MB nếu chạy ICP) |
| Khối lượng cấu hình | 1 file YAML mỗi API + khung dùng chung | 1 file JSON (nhưng không chạy được) | CAR 15 file (7 file nội dung + 8 file mô tả); thêm/sửa một API phải sửa 3 file cho khớp nhau |
| Thêm API khi đang chạy | ~4 s, không ảnh hưởng API khác, chạy thử SQL trước khi lên sóng | — | ~9 s, gián đoạn ~170 ms cho mọi API, lỗi định nghĩa chỉ lộ ra khi gọi |
| Tạo API bằng SQL trên web (Fusio: có, xem mục Đối chứng) | Có (`fastapi-admin`: ~380 dòng Python + ~450 dòng HTML/JS): phân tích SQL, chạy thử, kiểm, đăng, gỡ, lưu lịch sử | Không | Không: MI 4.x không còn trình tạo data service trên web như DSS cũ; ICP chỉ xem/bật tắt artifact |

Hiệu năng API 1, k6 50 VU × 30s:

| | Tham số | p50 | p95 | req/s |
| --- | --- | --- | --- | --- |
| StarRocks trực tiếp (tuần tự, mốc tham chiếu) | | 28 ms | 30 ms | — |
| FastAPI trực tiếp, tắt cache | `VARY=1` | 232 ms | 348 ms | 212 |
| FastAPI qua gateway, tắt cache | `VARY=1` | 240 ms | 411 ms | 170 |
| FastAPI trực tiếp, bật cache | `VARY=2` | 202 ms | 319 ms | 286 |
| FastAPI qua gateway, bật cache | `VARY=2` | 204 ms | 303 ms | 324 |
| FastAPI qua gateway, bật cache | `VARY=1` | 23 ms | 53 ms | 1896 |
| WSO2 MI trực tiếp, bật cache | `VARY=2` | 362 ms | 522 ms | 135 |
| WSO2 MI qua gateway, bật cache | `VARY=2` | 344 ms | 464 ms | 145 |
| WSO2 MI qua gateway, bật cache | `VARY=1` | 83 ms | 169 ms | 572 |

`VARY=2` gần như không trúng cache, nên phản ánh chi phí mỗi request khi phải truy vấn. Số `VARY=2` của FastAPI hơi lợi hơn vì Redis còn giữ kết quả của các lượt chạy trước, còn cache của WSO2 mất khi container khởi động lại. Lượt WSO2 đầu tiên sau khởi động chậm hơn hẳn (p50 812 ms) vì JVM chưa chạy nóng. Để đối chiếu, bản WSO2 cũ (gọi thẳng data service, không có mặt tiền, không cache) đạt p50 295 ms, p95 453 ms khi gọi trực tiếp.

Dưới tải, độ trễ chủ yếu nằm ở StarRocks allin1 một node (mỗi phương án dùng pool 16 kết nối), nên số liệu chỉ dùng để so giữa các phương án, không phải năng lực production.

Chưa kiểm được:
- Chuỗi timeout 504 với truy vấn chạy quá giờ thật: dữ liệu local quá nhỏ, API 3 cả năm chỉ mất ~1,2s (WSO2 đặt `queryTimeout=1` vẫn chạy xong). Muốn kiểm thì tăng `SEED_ROWS`.
- Profile `openmetadata` (OM của stack) chưa chạy được vì không đủ RAM khi OM có sẵn trên máy đang chạy; `om-ingest` đã chạy được vào OM có sẵn (xem mục OpenMetadata).

## Cấu trúc

```
docker-compose.yml          toàn bộ stack
.env / .env.example         profile đang chọn, mật khẩu, cổng, phiên bản
conf/hadoop, conf/hive      cấu hình HDFS client + Hive Metastore
conf/kong/kong.yml          gateway: route, key-auth, rate limit
conf/openmetadata/          cấu hình ingestion REST
starrocks/init/             Iceberg catalog/bảng, seed, view api_views, user + resource group
fastapi/                    khung FastAPI + YAML; API ở fastapi/apis/*.yaml
                            app/admin.py + app/admin_ui.html: trang tạo API từ SQL;
                            drafts/ (bản nháp), apis-history/ (bản trước mỗi lần đăng/gỡ)
ldap/                       image OpenLDAP (Alpine) + entrypoint.sh: cấu hình cn=config, dữ liệu mẫu
conf/keycloak/realm-poc.json  realm poc: LDAP federation + mapper, role fusio-user, luồng fusio-browser,
                            client fusio / etl-job / lab-cli
scripts/fusio_sso_setup.py  job fusio-sso-init: tạo Identity Keycloak-LDAP trong Fusio, sửa URL app fusio
scripts/netserve_de_publish.py  quy trình DE mở API cho hệ thống khác (scope, user, app) qua https://netserve
tls/gen-pki.sh, tls/ca.crt  job pki-init: CA nội bộ + cert netserve; ca.crt phát cho bên gọi (cũng ở https://netserve/ca.crt)
conf/netserve/nginx.conf    proxy TLS: 443 -> fusio, 8443 -> keycloak, 9443 -> Data API Platform
conf/fusio/provider.php     adapter Fusio được bật (chỉ SQL)
fusio/                      Dockerfile + patch giao diện backend (đổi role -> tick sẵn scope; ẩn secret)
fusio/backend-ui/overlay/   trang Hệ thống kết nối: wizard cấp API, đổi secret, khóa, cắt quyền
partner/client.py           hệ thống Báo cáo X: client_credentials, cache token, kiểm 8 bước
fastapi/app/guard.py        Data API Platform: JWT + chính sách + hạn mức (AUTH_MODE=jwt)
fastapi/app/control/        portal + control plane (SSO, soạn/đăng API, hệ thống kết nối, audit, usage); ui/ là giao diện
fastapi/app/apitools.py     bộ kiểm/suy schema/chạy thử SQL dùng chung cho admin.py và portal
fastapi/dap-apis/           bộ API đang phục vụ của profile dap (portal ghi, dap-api đọc); dap-apis-history/ bản trước
scripts/dap_keycloak_setup.py  job dap-keycloak-init: client dap-portal, dap-control, scope dap-api-audience
scripts/dap_redeploy.sh     build lại image và tạo lại dap-api + dap-portal
partner/dap_client.py       client mẫu cho Data API Platform: cache token, 401 xin lại, 429 chờ Retry-After
loadtest/api1.js            kịch bản k6
helm/fusio/                 Helm chart Fusio (tự viết): init có khoá, web scale được, worker 1 bản, cache TTL
loadtest/fusio/             đo tải Fusio: vượt hạn mức khi gọi dồn, chi phí COUNT trên fusio_log (lt.sh)
```
