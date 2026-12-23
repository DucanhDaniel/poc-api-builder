# PoC Data API trên Lakehouse — FastAPI · Data API Platform

Stack đầy đủ theo tài liệu PoC, chạy bằng một `docker compose`. DAB và WSO2 MI đã thử ngày 04/12/2026 và gỡ khỏi stack ngày 08/12/2026. Kết quả so sánh vẫn giữ ở mục [Kết quả chạy thử](#kết-quả-chạy-thử-04122026-docker-desktop-87-gb-ram-12-cpu); mã WSO2 MI không còn trong thư mục này. DAB được cài lại ngày 11/12/2026 (bản 2.1.7, profile `dab`) và lần này chạy được với StarRocks, xem mục [DAB thử lại](#dab-thử-lại-profile-dab-11122026). Fusio (cả bản compose lẫn Helm chart trên minikube) gỡ ngày 16/12/2026; các bảng so sánh với Fusio vẫn giữ làm tài liệu, cùng hai file "So sánh Fusio và Data API Platform (FastAPI).md" và "Fusio Backend API cho data platform.md".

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
| Metadata | `om-mysql`, `om-elasticsearch`, `om-migrate`, `om-server` | profile `openmetadata` (~3 GB RAM) |
| SSO | `openldap`, `keycloak-db`, `keycloak` | profile `sso` (~770 MB RAM): OpenLDAP 2.6 `127.0.0.1:1389`, Keycloak 26.8 http://localhost:8180/admin/ (admin / `KEYCLOAK_ADMIN_PASSWORD`), realm `poc` |
| Lối vào HTTPS | `pki-init`, `netserve` | profile `netserve`: nginx kết thúc TLS bằng cert do CA nội bộ của PoC ký; https://netserve:8443 → Keycloak, https://netserve:9443 → Data API Platform |
| DAB (đối chứng) | `dab-sqlrewrite`, `dab` | profile `dab`: Data API builder 2.1.7, REST http://localhost:5000/api, GraphQL `/graphql`, Swagger `/swagger`; ProxySQL đứng giữa để viết lại SQL cho StarRocks |
| Công cụ | `k6`, `om-ingest` | profile `loadtest`, `om-ingest`, chạy bằng `docker compose run` |

## Chạy

```powershell
docker compose up -d --build            # hạ tầng + profile trong COMPOSE_PROFILES (.env), mặc định fastapi

docker compose --profile "*" down       # tắt hết (thêm -v để xóa luôn dữ liệu HDFS/HMS/StarRocks)
```

- Lần đầu: HDFS → HMS → StarRocks (~1–2 phút) → `starrocks-init` tạo bảng Iceberg và ghi `SEED_ROWS` dòng (mặc định 1 triệu, năm 2025). Các lần sau thấy bảng đã có dữ liệu thì bỏ qua seed.
- Bật OpenMetadata của stack: `COMPOSE_PROFILES=fastapi,openmetadata` trong `.env`, UI ở http://localhost:8595. Cần thêm ~3 GB RAM cho Docker. Nếu đã có OM chạy sẵn trên máy thì không cần profile này, chỉ cần trỏ `om-ingest` vào OM đó (xem mục OpenMetadata).

### Chạy tách: StarRocks ở máy dev, phần còn lại trên VPS (từ 14/12/2026)

CPU của VPS (Xeon E5-2620 v4) không có AVX2 nên BE của StarRocks không chạy được ở đó. Vì vậy chạy tách hai nơi:

| Máy dev (Windows, Docker Desktop) | VPS (`VPS_IP`, `VPS_USER` trong `.env`) |
| --- | --- |
| StarRocks 3.5.15 (TLS ở cổng 9030), HDFS, Hive Metastore, `starrocks-init` | OpenLDAP, Keycloak, netserve, Redis, dapi-db, dapi-redis, dapi-api, dapi-portal, `sr-relay` |

Hai bên nối với nhau bằng một SSH tunnel chạy ở máy dev:
- `-R 19030` mở StarRocks của máy dev cho VPS. Trên VPS, `sr-relay` (socat, file `docker-compose.vps.yml`) nghe ở `172.17.0.1:9030` và chuyển vào tunnel. dapi-api và dapi-portal gọi `starrocks:9030`, với `starrocks` trỏ về `host-gateway`.
- `-L 18180` cho StarRocks ở máy dev lấy JWKS của Keycloak trên VPS (`JWT_JWKS_URL=http://host.docker.internal:18180/...`), để kiểm token của user JWT.

```sh
docker compose up -d starrocks starrocks-init   # máy dev: StarRocks + HDFS + Hive
sh scripts/vps.sh tunnel        # giữ chạy: -L 8095 portal, 8443 Keycloak, 9443 Data API, 18180 JWKS; -R 19030 StarRocks
sh scripts/vps.sh sync          # đẩy code lên ~/poc-api-builder (không đẩy .git, .env, fastapi/dapi-apis*)
sh scripts/vps.sh env           # đẩy .env (bỏ VPS_*, đặt COMPOSE_FILE gồm docker-compose.vps.yml)
sh scripts/vps.sh up            # build + chạy các dịch vụ của VPS (--no-deps, không kéo StarRocks theo)
sh scripts/vps.sh compose up -d --build --no-deps dapi-api dapi-portal   # sửa code DAPI xong
```

Đăng nhập VPS bằng khóa `~/.ssh/poc_vps_ed25519`, không dùng mật khẩu. Mọi cổng trên VPS chỉ bind `127.0.0.1` và vào qua tunnel. CA nội bộ (volume `pki`) giống nhau ở hai máy; StarRocks dùng cert do CA này ký (`starrocks/tls-start.sh`).

Lưu ý:
- Độ trễ và số liệu tải đo ở chế độ này không đại diện, vì mỗi truy vấn đi qua tunnel về máy dev.
- `root` của StarRocks chưa có mật khẩu, và mọi container trên VPS gọi được `172.17.0.1:9030` khi tunnel đang mở. Nên đặt mật khẩu root trước khi để tunnel chạy lâu.

## Dữ liệu

| Bảng Iceberg (`iceberg_catalog.telecom`) | Dùng cho |
| --- | --- |
| `cdr_detail` — chi tiết cuộc gọi, partition `call_date` | API 2 (phân trang), API 3 (truy vấn nặng) |
| `cdr_daily` — tổng hợp ngày × tỉnh, partition `call_date` | API 1 (tra cứu nhỏ) |

View trong `default_catalog.api_views` (`v_kpi_daily_by_province`, `v_cdr_detail`, `v_caller_daily_usage`) ban đầu làm cho DAB. Nay catalog của Data API Platform (`DAPI_CATALOG_SCHEMAS`) và DAB (profile `dab`) dùng, nên vẫn giữ.
Data API Platform đăng nhập bằng `dapi_runner` rồi `EXECUTE AS` người gọi (xem mục [Danh tính, quyền đọc, chủ sở hữu](#danh-tính-quyền-đọc-chủ-sở-hữu)). Profile `fastapi` cũ vẫn dùng user `api_reader` (chỉ SELECT, resource group `rg_data_api`).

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
- File ghi ra có dòng đầu `# Edited in the admin portal by <người>, <thời điểm>` (bản cũ: `# Tạo/sửa qua trang quản trị: ...`) và ghi chú thay đổi.
- Service chỉ bind 127.0.0.1, không có route qua gateway, đăng nhập HTTP Basic một tài khoản.

Chưa làm (cần nếu dùng thật): đăng nhập theo người qua SSO/LDAP, luồng duyệt (người tạo lưu nháp, người khác đăng), ghi file qua Git (commit/PR thay vì ghi thẳng thư mục) để có review và lịch sử đầy đủ. Trên k8s, trang này không ghi được vào ConfigMap đang mount; khi đó nó nên tạo PR vào repo chứa `apis/` hoặc gọi API k8s để sửa ConfigMap.

## Đối chứng: công cụ có sẵn cho "nhập SQL trên web → API"

**DBAPI**: dừng, không dựng. Mã nguồn trên GitHub chỉ là bản 1.0 cũ (76 file). Bản 4.x thực tế chỉ phát hành dạng nhị phân, link tải chính thức (`dbapi-4.0.32-bin.tar.gz`) trả 404 (04/12/2026), image Docker cũ đã bị gỡ. Theo tài liệu, bản miễn phí phải kích hoạt license theo máy, giới hạn 30 API và 1 data source.

**Fusio 7.2** (Apache-2.0, image chính thức `fusio/fusio`; đã gỡ khỏi stack ngày 16/12/2026, số liệu dưới đây đo lúc còn chạy): dựng trong profile `fusio`, kết nối StarRocks bằng connection `SQL-Advanced` (`pdo-mysql://api_reader:...@starrocks:9030/api_views`), mỗi API = action `SQL-Query-All` + operation. Đã tái tạo API 4 (`call-type-mix`) và test qua backend API, giao diện tiếng Anh kiểm bằng Chrome.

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

## SSO: OpenLDAP + Keycloak (profile `sso`)

```
trình duyệt ──► Keycloak :8180 (realm poc) ──bind kiểm mật khẩu──► OpenLDAP :1389 (dc=poc,dc=local)
                     │ token OIDC (RS256, issuer http://localhost:8180/realms/poc)
                     ▼
               ứng dụng: dapi-portal, SSA (client "dapi-portal", "ssa-sim"), job máy-gọi-máy (client "etl-job")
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
| Group | `admins` (an.nguyen) · `data-engineers` (an.nguyen, binh.tran, em.vo) · `api-consumers` (binh.tran, cuong.le) | `groupOfNames`; dung.pham không thuộc nhóm nào |

```bash
# Từ container (Windows thường không có ldapsearch); từ máy host dùng 127.0.0.1:1389, vd Apache Directory Studio
docker exec poc-openldap ldapsearch -LLL -x -H ldap://127.0.0.1 \
  -D cn=svc-keycloak,ou=services,dc=poc,dc=local -w ldap_svc_keycloak_pwd \
  -b ou=people,dc=poc,dc=local "(uid=binh.tran)" uid cn mail memberOf
docker exec poc-openldap ldapwhoami -x -H ldap://127.0.0.1 -D uid=cuong.le,ou=people,dc=poc,dc=local -w ldap_user_pwd
docker logs -f poc-openldap      # log từng BIND/SEARCH (mức stats): xem Keycloak hỏi LDAP những gì
```

**Keycloak**, realm `poc`:
- User Federation `ldap-poc`: `READ_ONLY`, import user khi đăng nhập lần đầu (hoặc *Sync all users* trên UI). Có 5 mapper: username ← `uid`, email ← `mail`, first/last name ← `givenName`/`sn`, group ← `ou=groups` (theo thuộc tính `member`). Cache user tối đa 5 phút (`MAX_LIFESPAN`): đổi nhóm trong LDAP có hiệu lực trong ≤ 5 phút. Để mặc định (`DEFAULT`) thì không bao giờ tự hết hạn.
- Ba nhóm khai báo sẵn trong realm JSON trùng tên với nhóm LDAP, nên group mapper dùng lại chúng thay vì tạo mới.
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
## Lối vào HTTPS cho hệ thống khác (profile `netserve`)

Mô phỏng mạng nội bộ bằng hai mạng Docker. Hệ thống gọi chỉ nằm trong `partner-net` và chỉ thấy proxy `netserve`, không thấy dapi-api, Keycloak hay StarRocks. Như vậy giống firewall chỉ mở 8443/9443 tới một máy.

```
[partner-net]                        [poc-net]
 chương trình ──https:9443──► netserve ──http──► dapi-api:8080 (API, Bearer token của client dapi-*)
                               └─ /oauth/token ──► keycloak:8080 (client_credentials)
 trình duyệt ─https:8443─► (nginx)  ──http──► keycloak:8080 (trang đăng nhập SSO)
             cổng 80 đóng  cert CN/SAN=netserve, ký bởi "PoC Data API Internal Root CA"
```

- `pki-init` ([tls/gen-pki.sh](tls/gen-pki.sh)) tạo CA riêng (EC P-256, 10 năm) và cert `netserve` (397 ngày, SAN `DNS:netserve`).
  - Khóa riêng chỉ nằm trong volume `pki`. Chỉ `ca.crt` được chép ra [tls/ca.crt](tls/ca.crt) để phát cho bên gọi.
  - Chạy lại thì giữ nguyên, trừ khi cert sai SAN hoặc còn dưới 30 ngày.
  - Lên thật: thay `netserve.crt/.key` bằng cert do CA nội bộ của công ty cấp; bên gọi thường đã tin sẵn CA đó.
- nginx ghi đè (không nối thêm) `X-Real-IP` trong từng `location`, vì guard dùng nguyên giá trị này cho allow-list IP. nginx không kế thừa `proxy_set_header` ở cấp `http` khi `location` có header riêng.
- Chương trình gọi mẫu: `docker compose run --rm -e DAPI_CLIENT_ID=dapi-... -e DAPI_CLIENT_SECRET=... dapi-client` ([partner/dapi_client.py](partner/dapi_client.py)).

**Máy host đóng vai máy của DE** (làm một lần, PowerShell chạy quyền admin):

```powershell
Add-Content C:\Windows\System32\drivers\etc\hosts "127.0.0.1 netserve"
certutil -user -addstore Root .\tls\ca.crt     # Chrome/Edge tin CA; Firefox: bật security.enterprise_roots.enabled
```

## Data API Platform (profile `dapi`): sản phẩm FastAPI thay Fusio

Cùng khung FastAPI + YAML ở trên, thêm hai phần để thành sản phẩm. Người gọi API là **người dùng SSA**: xem danh mục, gửi phiếu yêu cầu, admin duyệt, DAPI cấp client Keycloak cho người đó, mọi truy vấn chạy bằng quyền StarRocks của chính người đó.

```
[partner-net] chương trình của user ──https──► netserve:9443 ── /oauth/token ─► Keycloak (client_credentials, client dapi-*)
                                                          └─ /v1/... (Bearer token) ─► dapi-api ── guard ──► StarRocks
                                                                                         dapi_runner + EXECUTE AS '<user>'
[host]        user/admin ──http──►  127.0.0.1:8095 ──► dapi-portal ── Postgres (dapi-db): API, phiên bản, phiếu, quyền, client, audit, usage
                                                              ├── Redis (dapi-redis): chính sách + bộ đếm hạn mức
                                                              └── Ranger REST: SELECT của user trên bảng, impersonate cho dapi_runner
```

- **Data plane** (`dapi-api`): FastAPI ở trên + [app/guard.py](fastapi/app/guard.py). Mỗi request: JWT (JWKS, `iss`, `aud=dapi-api`) → client `azp` → chính sách trong Redis `dapi:client:<client_id>` (user, chưa thu hồi, token cấp sau lần đổi secret, API đã được duyệt cho user, IP nằm trong danh sách của API đó) → **Lua script nguyên tử** GCRA theo user × API (request/phút + burst). Request bị từ chối không trừ hạn mức; 429 có `Retry-After`. Câu SQL chạy trên pool của riêng user: kết nối đăng nhập bằng `dapi_runner` rồi `EXECUTE AS '<user>'@'%' WITH NO REVERT`, nên StarRocks/Ranger kiểm đúng quyền của user. Sau mỗi request ghi một dòng usage vào Redis Stream.
- **Control plane** (`dapi-portal`, [app/control/](fastapi/app/control/)): đăng nhập SSO (OIDC code + PKCE), giao diện nằm trong trang SSA mô phỏng (`/portal/ssa`). Vai trò từ nhóm LDAP: `admins` → quản trị (đăng API, duyệt phiếu, quản lý quyền gọi); mọi người dùng đăng nhập có `catalog.read`, `request.create`, `client.self`.
  - API: Share as API từ SQL Editor → kiểm, chạy thử → **đăng**; chọn hiện / ẩn trong API Catalog. Rollback, ngừng hỗ trợ, gỡ, xóa, health check. File YAML trong `fastapi/dapi-apis/` là nguồn chạy thật.
  - Danh mục (`/portal/api/catalog`): API đang hiện trong danh mục, kể cả khi user không đọc được bảng phía sau: request, response, ví dụ, OpenAPI, bảng kèm mô tả + cấu trúc cột. Mô tả bảng/cột: thật thì lấy từ OpenMetadata, PoC đọc [catalog_metadata.yaml](fastapi/app/control/catalog_metadata.yaml).
  - Phiếu yêu cầu, quyền gọi theo user × API, client Keycloak: xem mục dưới.
  - Nhật ký thao tác chỉ ghi thêm, thống kê sử dụng theo user/API/mã lỗi/IP.
  - **Cô lập tài nguyên chưa làm**: mọi API chạy chung resource group `rg_dapi_api` của `dapi_runner`.

Chạy (cần profile `sso` + `netserve`):

```sh
docker compose --profile sso --profile netserve --profile dapi up -d --build
docker compose run --rm dapi-keycloak-init     # lần đầu, chạy lại được: client dapi-portal, dapi-control, scope dapi-api-audience
# http://localhost:8095/portal/  (an.nguyen = quản trị, cuong.le = người dùng)
sh scripts/vps.sh redeploy                     # dev trên VPS: sync + build lại + tạo lại dapi-api, dapi-portal
```

`dapi-control` (service account của portal) chỉ có `manage-clients/view-clients/query-clients`, code chỉ chạm client tiền tố `dapi-`. Client của chính DAPI (`dapi-portal`, `dapi-control`) cũng mang tiền tố này nên nằm trong `settings.RESERVED_CLIENT_IDS`: code quản lý client người dùng không sửa / xóa chúng.

### Luồng người dùng: danh mục → phiếu yêu cầu → client

1. **Xem danh mục** (SSA › Data APIs › API Catalog, `#/catalog`): mọi user thấy mọi API `visible`, kể cả bảng không có quyền: chỉ lộ mô tả và cấu trúc, không lộ dữ liệu (ví dụ response sinh từ `example` trong metadata, không chạy SQL). Tải OpenAPI của một API, của cả danh mục, hoặc của các API đã được duyệt cho mình. Danh mục **không hiện SQL** (xem [Mô tả API trong danh mục](#mô-tả-api-trong-danh-mục)).
2. **Gửi phiếu** (PYC): chọn các API cần; mỗi API ghi IP/CIDR sẽ gọi (bắt buộc, cấm `0.0.0.0/0`) và tốc độ đề xuất (request/phút); lý do. Hoặc "Request a new API": tiêu đề, mô tả dữ liệu cần, bảng gợi ý. Mỗi API chỉ có một dòng đang chờ cho mỗi user (409). Hủy được phiếu đang chờ.
3. **Admin duyệt** (Admin › API Requests, `#/admin/requests`): từng dòng duyệt / từ chối, sửa IP và tốc độ trước khi duyệt; xin API mới thì admin dựng API từ SQL Editor rồi chọn API đó cho dòng phiếu. Duyệt thì:
   - ghi `user_grant` (burst = rpm/10, tối thiểu 1);
   - kiểm người đó đã có tài khoản StarRocks riêng (`SHOW AUTHENTICATION FOR`). DAPI **không tạo** user: môi trường thật mỗi người đã có tài khoản StarRocks (OIDC với FreeIPA); PoC tạo sẵn trong [05-dapi-identity.sql](starrocks/init/05-dapi-identity.sql). Chưa có thì 409 `NO_DB_ACCOUNT`, không duyệt gì. `EXECUTE AS` cần user thật, không dùng được với user ảo của security integration;
   - Ranger REST: thêm user vào policy `dapi: <catalog.db.bảng>` (SELECT, priority override) của mọi bảng các API được duyệt đọc, và vào policy `dapi: impersonate API callers` (resource `user`, item `dapi_runner` → `impersonate`);
   - đẩy chính sách xuống Redis: có hiệu lực ngay. Ranger lỗi thì trả quyền về như trước, phiếu vẫn chờ (502).
4. **Mỗi user một client, DAPI tạo**: lần duyệt đầu tiên cho user ít nhất một API thì DAPI tạo client Keycloak `dapi-<user>` (Keycloak lỗi lúc đó thì job 2 phút tạo bù). User không tự tạo client. Client không có hạn; hết API thì client không gọi được gì (`API_NOT_GRANTED`). Token sống 5 phút, `aud=dapi-api`.
   - **Lấy về** (Data APIs › My API Access, `#/my-apis`): client_id, token URL, nút **Show secret**: DAPI đọc secret từ Keycloak mỗi lần xem (không lưu trong DAPI), mỗi lần xem ghi audit `client.secret_viewed`; copy / tải `.env`.
   - **Regenerate secret** (user, khi nghi lộ): token cấp bằng secret cũ bị từ chối ngay (`TOKEN_REVOKED`, guard so `iat` với thời điểm đổi secret).
   - **Revoke** (chỉ admin): guard chặn ngay (`CLIENT_REVOKED`), Keycloak tắt client; sau 30 ngày xóa khỏi Keycloak, dòng trong Postgres giữ cho audit. Client mới (`dapi-<user>-<n>`): lần duyệt kế tiếp, hoặc admin bấm **Issue client**.
5. **Gọi API**: `POST https://netserve:9443/oauth/token` (client_credentials) → `GET /v1/...` với `Authorization: Bearer`. Guard: xác thực → API có được duyệt cho user (403 `API_NOT_GRANTED`) → IP (403 `IP_NOT_ALLOWED`) → tốc độ (429 `RATE_LIMITED`) → bind tham số vào SQL (prepared statement) → chạy bằng `dapi_runner` + `EXECUTE AS` user. User chưa được cấp quyền StarRocks: 403 `ACCESS_NOT_PROVISIONED`.
6. **Admin quản lý** (Admin › API Access, `#/admin/api-access`): quyền gọi theo user (sửa IP / tốc độ, thu hồi: guard chặn ngay, SELECT trên bảng không còn API nào của user đọc bị thu khỏi Ranger), thu hồi / cấp lại client. Job sức khỏe 10 phút đồng bộ lại quyền StarRocks/Ranger của mọi user.

Header trả về: `X-DAPI-Usage` (`api.calls_today`, `api.rpm_remaining`, `user.calls_today`, `resets_at`), `RateLimit-Remaining`.

Kiểm thử đầu-cuối: [scripts/e2e_user_flow.py](scripts/e2e_user_flow.py) (user `cuong.le`, admin `an.nguyen`, API `kpi_daily_by_province`, StarRocks 3.5.15 + Ranger), [scripts/e2e_one_call.py](scripts/e2e_one_call.py), [scripts/e2e_no_account.py](scripts/e2e_no_account.py):

| Bước | Kết quả |
|---|---|
| Danh mục: 11 API, chi tiết có tham số, cột, bảng có mô tả, OpenAPI | 200 |
| Phiếu với `0.0.0.0/0` / phiếu trùng dòng đang chờ / user gọi duyệt | 400 / 409 / 403 |
| Admin duyệt | 200 trong 1–2 s, SELECT trên `iceberg_catalog.telecom.cdr_daily` qua Ranger |
| Duyệt người chưa có tài khoản StarRocks | 409 `NO_DB_ACCOUNT`, phiếu vẫn chờ |
| Duyệt tạo client của user; user xem secret (2 lần như nhau), lấy token qua netserve | `aud` có `dapi-api`, sống 300 s; user tự thu hồi / tự cấp client: 403 |
| Gọi API | 200, 3 dòng, có `X-DAPI-Usage`; audit StarRocks: `User=dapi_runner`, `AuthorizedUser='cuong.le'@'%'` (cả prepared statement) |
| Không token / IP ngoài danh sách / vượt 6 req/phút | 401 `UNAUTHENTICATED` / 403 `IP_NOT_ALLOWED` / 429 |
| Đổi secret: token cũ / secret cũ / secret mới | 401 `TOKEN_REVOKED` / không lấy được token / lấy được |
| Admin thu hồi client: token còn hạn / lấy token mới | 401 `CLIENT_REVOKED` / không được |
| Admin cấp lại client | client `-<n>` mới, lấy token và gọi được |

#### Mô tả API trong danh mục

Người dùng danh mục không thấy SQL (SQL lộ tên bảng/cột nội bộ, giá trị lọc cố định, cách tính), nên phải hiểu API qua mô tả:

- **Bắt buộc để hiện trong danh mục**: tiêu đề (`summary`, khác tên kỹ thuật) và mô tả (`description`, ≥ 30 ký tự: dữ liệu gì, lọc thế nào, một dòng là gì). Server chặn ở hai chỗ: đăng bản mới của API đang hiện (lỗi ở bước `catalog`) và bật "Show in catalog" (400). Wizard Share as API kiểm trước ở bước Publish và nhắc ngay dưới ô Description. API ẩn thì không bắt buộc ([catalog.py](fastapi/app/control/catalog.py) `catalog_problem`, [apis.py](fastapi/app/control/apis.py)).
- **API mới mặc định ẩn** (`api.visible DEFAULT false`); wizard bật "Show in the API catalog" sẵn, bỏ tick được.
- **"How it works" tự sinh từ SQL** (`explain`, sqlglot, ở trang chi tiết danh mục): lọc theo tham số nào (`BETWEEN`, `IN`, so sánh, `(:p IS NULL OR …)` → "chỉ khi truyền `p`"), một dòng là gì (`GROUP BY`), cột tính thế nào (`COUNT(*)`, `SUM(duration_sec)`…), sắp xếp, giới hạn khoảng ngày, `snapshot_id`. Không lộ SQL hay giá trị cố định: literal thành `?`, điều kiện không dùng tham số chỉ đếm số lượng ("Plus N fixed conditions set by the API owner"); `:_after` của phân trang bỏ qua (đã có mục Paging).
- Xem danh mục như user thường: [scripts/catalog_check.py](scripts/catalog_check.py).
- Lưu ý dữ liệu: `ssa_kpi` đếm `COUNT(*)` trên `cdr_daily` (đã tổng hợp, 1 dòng cho mỗi ngày × tỉnh), nên cột `calls` là **số ngày có số liệu**, không phải số cuộc gọi. Mô tả ghi rõ và chỉ sang `province_summary`.

### Pool kết nối StarRocks

Mỗi worker của Data API giữ một pool cho user chung và một pool cho mỗi user gọi API: kết nối đăng nhập bằng `dapi_runner` rồi `EXECUTE AS` user đó (`STARROCKS_USER_POOL_SIZE`, 4). Pool là `QueuePool` của SQLAlchemy 2.0.58, bản có trong danh mục thư viện của DATALAKE (chỉ phần pool; driver vẫn là mysql-connector, không Engine, không ORM) ([main.py](fastapi/app/main.py), lớp `StarRocks`):

- Kết nối mở khi cần, không mở sẵn. Đủ người mượn thì chờ `STARROCKS_POOL_ACQUIRE_TIMEOUT_SEC` (5 s) rồi trả 503 `BUSY`.
- LIFO: luôn dùng kết nối vừa trả, kết nối thừa nằm yên.
- `pre_ping` trước mỗi lần mượn: kết nối bị StarRocks hoặc mạng cắt ngầm được thay, request không thấy lỗi. Lỗi mất kết nối giữa câu: kết nối đó bị bỏ, không trả lại pool.
- `recycle` `STARROCKS_POOL_RECYCLE_SEC` (30 phút): kết nối quá tuổi được thay ở lần mượn kế tiếp. Phải nhỏ hơn `wait_timeout` của StarRocks và idle timeout của mạng (Istio/Envoy, firewall).
- SQLAlchemy không có idle timeout (pool không chạy luồng nền). Một vòng nền mỗi 60 s trong từng worker (và trong portal, cho pool danh mục bảng) đóng cả pool không ai mượn trong `STARROCKS_POOL_IDLE_SEC` (10 phút): người dùng thôi gọi hay bị thu hồi thì không còn giữ kết nối. Lần gọi sau mở lại.
- `GET /_apis` (chỉ trong mạng nội bộ) trả `starrocks_pools`: số kết nối đang mở, đang mượn, rảnh bao lâu của từng pool trong worker trả lời.

### Sửa cấu hình bằng YAML

Trang API trong SSA có tab **Config (YAML)**. Tab hiện YAML của bản đang chạy; nhóm sở hữu và quản trị SSA được sửa rồi đăng (`POST /portal/api/apis/{name}/config`).

Khi đăng, YAML đi qua đúng các bước của Share as API:
- YAML hỏng, đổi tên API, trường lạ: 400;
- breaking change phải tick xác nhận (409);
- API đang hiện trong danh mục phải còn tiêu đề + mô tả;
- chạy thử dùng tham số mẫu của bản đang chạy.

Hai giới hạn:
- `stability` và `sunset` chỉ đổi qua nút Deprecate;
- sửa SQL ở đây không sửa query gốc trong SSA.

Bộ YAML đang phục vụ nằm trong thư mục `fastapi/dapi-apis/`, bản trước mỗi lần đổi lưu ở `dapi-apis-history/`. Lớp lưu trữ nằm riêng trong `fastapi/app/control/store.py` (`DAPI_API_STORE=dir`), để sau này nối vào Git server của prod.

### Xóa API

Chỉ admin, phải gõ lại tên để xác nhận, có audit (`POST /apis/{name}/delete`, nút Delete trên trang API đã gỡ):
- chỉ API đã **Retired**. Retire đã ngừng phục vụ và thu mọi quyền gọi, nên lúc xóa không còn ai dùng; API khác trạng thái: 409 "Retire the API before deleting it";
- xóa định nghĩa, mọi phiên bản và danh sách bảng của API; giữ audit, số liệu gọi cũ và bản YAML backup trong `dapi-apis-history/`;
- tên và path dùng lại được.

### Danh tính, quyền đọc, chủ sở hữu

Mục tiêu: một người không được dùng DAPI để mở ra dữ liệu mà chính họ không đọc được. Code ở [fastapi/app/control/access.py](fastapi/app/control/access.py).

| Lúc | Chạy bằng | Cơ chế |
| --- | --- | --- |
| Soạn, chạy thử, đăng | **người đăng** | Token Keycloak (SSA chuyển sang qua `Authorization: Bearer`) đăng nhập StarRocks như user JWT cùng tên. StarRocks tự cưỡng chế quyền. Danh mục bảng khi soạn cũng chỉ hiện bảng người đó đọc được. Lúc đăng, sqlglot đọc SQL ra danh sách bảng/view (đủ ba phần `catalog.db.tên`) và chốt lại. |
| Phục vụ | **người gọi**: `dapi_runner` + `EXECUTE AS` | Quyền của người gọi = SELECT (policy Ranger) trên hợp các bảng/view của những API đã được duyệt cho họ. |
| Mỗi 10 phút | `dapi_probe_<nhóm>` | Nhóm sở hữu (nhóm LDAP) còn chạy được SQL không. Mất quyền thì `owner_access = lost`, ghi audit, hiện cảnh báo và yêu cầu chuyển chủ sở hữu. **Không cắt API**. |

Khi đăng bản mới, người đang dùng API được cấp thêm bảng của bản mới trước; bản cũ vẫn chạy trong lúc chuyển. Data API nạp xong bản mới thì quyền thừa mới bị thu; nếu lỗi thì quyền trả về như bản đang chạy. Khi duyệt API cho người dùng, quyền StarRocks được cấp trước rồi guard mới cho gọi; khi thu hồi, guard chặn trước rồi mới thu quyền.

Chủ sở hữu là một **nhóm**, không phải cá nhân. Người đăng chỉ chọn được nhóm mình thuộc, trừ quản trị. Nhóm đó phải đọc được mọi bảng trong SQL. API chưa có chủ nhận nhóm mặc định đầu tiên đọc được dữ liệu (`DAPI_OWNER_GROUP_CANDIDATES`). Chuyển chủ sở hữu dùng `POST /portal/api/apis/{tên}/owner` (nút ở trang API).

Thiết lập ở StarRocks: [starrocks/init/05-dapi-identity.sql](starrocks/init/05-dapi-identity.sql) tạo user JWT (`authentication_jwt`, cần StarRocks ≥ 3.5, giả lập tài khoản riêng của từng người), role `grp_*` theo nhóm LDAP, và các user dịch vụ `dapi_runner`/`dapi_grantor`/`dapi_probe`. Connector/Python chỉ gửi token qua TLS, nên cổng 9030 bật TLS ([starrocks/tls-start.sh](starrocks/tls-start.sh)) và client kiểm cert bằng `STARROCKS_SSL_CA`.

Kiểm bằng [scripts/ssa_sim.py](scripts/ssa_sim.py) (client `ssa-sim` đóng vai SSA, lấy token người dùng rồi gọi control API bằng Bearer):

| Kịch bản | Kết quả |
| --- | --- |
| binh.tran (data-engineers) đăng API trên `cdr_detail` (PII) | `analyze` và `publish` bị StarRocks từ chối (`5203 Access denied ... cdr_detail`) |
| an.nguyen (admins) đăng cùng API | Đăng được |
| binh.tran đăng API trên `cdr_daily`, không chọn nhóm | Đăng được, nhóm sở hữu tự chọn `data-engineers` |
| binh.tran chọn nhóm sở hữu `admins` | Từ chối: không thuộc nhóm |
| Thu SELECT `cdr_daily` của `grp_data_engineers` | Health check: API vẫn `ok`, `owner_access = lost`, có audit `api.owner_access_lost` và cảnh báo |
| binh.tran / an.nguyen chuyển chủ sở hữu sang `admins` | 403 / thành công, có audit `api.owner_transferred` |

Phát hiện khi làm:
- Security Integration của StarRocks (nhóm lấy từ LDAP) không đi cùng phân quyền native, chỉ đi với Ranger. Ở chế độ native, PoC tạo user JWT bằng tay và gán role `grp_*` khớp nhóm LDAP.
- Audit log của StarRocks 3.5.15 chỉ ghi bước `COM_STMT_PREPARE` của prepared statement, không ghi lần thực thi (vẫn đúng `User=dapi_runner`, `AuthorizedUser=<người gọi>`). Nhật ký `usage_event` của DAPI (user, API, request id) vẫn đủ. Cần câu SQL đầy đủ trong audit StarRocks thì chạy Data API với `STARROCKS_PREPARED=false` (bind phía client).
- Cấp quyền trên bảng của catalog ngoài cần `SET CATALOG` trước, và việc đó đòi `USAGE` trên catalog. `user_admin` không đủ, nên `dapi_grantor` được cấp thêm `USAGE ON ALL CATALOGS`.
- Bản pure-Python của Connector/Python (bắt buộc cho plugin OIDC) gửi số nguyên trong prepared statement kèm cờ UNSIGNED. StarRocks báo `unknown mysql type code 32769`. Đã ép gửi BIGINT có dấu.
- REVOKE có hiệu lực ngay trên kết nối đang mở.

### Quyền là policy Ranger (profile `ranger`)

Mọi quyền đọc trên StarRocks là policy của Apache Ranger, kể cả quyền DAPI cấp cho người được duyệt API. SSA có sẵn trang danh sách policy, nên quyền phải nằm ở Ranger thì mới hiện ở đó. Chế độ native vẫn giữ (mặc định), đổi bằng hai biến.

```
máy dev   StarRocks FE (access_control=ranger) ──tải policy 5 s/lần──► ssh -L 6080 ─┐
                        └─ group provider dapi_ldap ──────────────────► ssh -L 1389 ─┤
VPS       ranger-admin (apache/ranger:2.9.0) + ranger-db ◄──────────────────────────┘ (+ openldap)
          ranger-init: servicedef + dịch vụ "starrocks", user/nhóm từ LDAP, policy nền
          dapi-portal ──REST──► ranger-admin: policy "dapi: <catalog>.<db>.<bảng>" (SELECT của người dùng)
                                              + "dapi: impersonate API callers" (impersonate cho dapi_runner)
```

| Thành phần | Làm gì |
| --- | --- |
| [starrocks/tls-start.sh](starrocks/tls-start.sh) | `STARROCKS_ACCESS_CONTROL=ranger`: ghi `ranger-starrocks-security.xml` (poll `RANGER_POLL_MS`, cache policy trong volume `fe_meta`), `access_control = ranger`, `group_provider = dapi_ldap,dapi_service_groups`, `authentication_chain = native,dapi_jwt` |
| [starrocks/init/run.sh](starrocks/init/run.sh) | Group provider LDAP, group provider file (user dò quyền `dapi_probe_<nhóm>` thuộc đúng một nhóm), security integration `dapi_jwt`. User JWT native của 05 giữ lại: FE xét native trước integration, `EXECUTE AS` cần user native |
| [ranger/](ranger/) | Servicedef (bản nhánh main của StarRocks: có `select` cho view/mv, bản 3.5 thiếu), [policy nền](ranger/baseline-policies.json) chuyển 1:1 từ GRANT native, cấu hình cài Ranger Admin |
| [app/control/ranger_bootstrap.py](fastapi/app/control/ranger_bootstrap.py) (`ranger-init`) | Đồng bộ user/nhóm LDAP sang Ranger thay ranger-usersync (chưa có image chính thức), tạo user Ranger `dapi-control-plane` cho DAPI, tạo policy nền chưa có (không ghi đè bản đã sửa trên UI) |
| [app/control/access.py](fastapi/app/control/access.py) (`DAPI_ACCESS_BACKEND=ranger`) | Một policy cho mỗi bảng/view, mỗi người dùng một item, mức Override, nhãn `dapi-managed` / `dapi-api:<tên>`; policy impersonate cho `dapi_runner`. Dò quyền nhóm sở hữu bằng `dapi_probe_<nhóm>` |

Chạy: thêm `ranger` vào profile của VPS (`scripts/vps.sh` đã có), `sh scripts/vps.sh up`, rồi `sh scripts/vps.sh compose "run --rm ranger-init"`. Ở máy dev đặt `STARROCKS_ACCESS_CONTROL=ranger`, rồi `docker compose up -d --no-deps starrocks starrocks-init`. Đặt `DAPI_ACCESS_BACKEND=ranger` và `DAPI_GRANT_PROPAGATION_SEC=20` rồi redeploy DAPI. Ranger UI: http://localhost:6080 qua tunnel, đăng nhập `admin` / `RANGER_ADMIN_PASSWORD`.

Phát hiện về StarRocks 3.5.15 + Ranger (thử thật, rồi đọc mã nguồn các tag 3.5.0 → 4.1.9 để xác định phạm vi):
- **SELECT trên view không bị kiểm**: user không có policy nào vẫn đọc `api_views.v_cdr_detail`. `ColumnPrivilege` chỉ kiểm cột của bảng được quét, mà view bị inline. Có kiểm từ 4.0.16 và 4.1.6; mọi bản 3.5 (tới 3.5.21) đều không. DAPI từ chối đăng API đọc view trên các bản này (`DAPI_RANGER_VIEW_CHECK=auto`).
- **`LIMIT 0` / `WHERE 1=0` không bị kiểm** (plan không còn cột nào): trả rỗng thay vì `Access denied`. Phép dò quyền của DAPI dùng `EXPLAIN` (vẫn bị kiểm, không thực thi).
- **User của security integration đọc `information_schema` ra rỗng**, kể cả bảng có quyền; `SHOW FULL TABLES`/`DESC` thì đúng. DAPI đọc loại đối tượng bằng `SHOW FULL TABLES`.
- Có Ranger thì `information_schema` cũng bị kiểm như database thường: cần policy cho nhóm `public`.
- Đọc bảng catalog ngoài bằng tên đủ ba phần không cần quyền `usage` trên catalog.
- Root bỏ qua Ranger hoàn toàn (`RangerAccessController`): starrocks-init chạy bằng root nên không cần policy.

Phát hiện về Ranger Admin 2.9.0 (image `apache/ranger`):
- Script mẫu `create-ranger-services.py` trong image đăng nhập bằng mật khẩu cứng `rangerR0cks!`. Mật khẩu khác thì sau vài lần sai, **tài khoản admin bị khóa**. Đã đè bằng [bản rỗng](ranger/create-ranger-services.py).
- Script setup in toàn bộ biến môi trường, gồm mật khẩu, ra `docker logs`. Đọc log thì lọc `declare`.
- Plugin của FE tải policy không xác thực, trừ khi có Kerberos. Ranger mặc định chặn, nên bật `ranger.admin.allow.unauthenticated.download.access` qua [ranger-start.sh](ranger/ranger-start.sh); khóa này chỉ mở các endpoint download. Production: Kerberos, hoặc chỉ cho FE tới cổng 6080.
- Không cho hai policy cùng resource cùng mức ưu tiên (lỗi 3010), kể cả với policy mặc định `all - system`. `policyPriority` có trong chữ ký, nên policy DAPI ở mức Override.
- `firstName` của user không nhận dấu tiếng Việt; tạo user qua `/service/xusers/users` bỏ qua `groupIdList`, phải gắn nhóm qua `/service/xusers/groupusers`.

### So với Fusio (đo trên cùng stack)

| | Fusio 7.2.1 | Data API Platform |
| --- | --- | --- |
| Đếm hạn mức | `COUNT(*)` trên `fusio_log` theo user mỗi request, rồi mới `INSERT` log: không nguyên tử, `Retry-After` luôn 900 s. Đo 08/12, hạn mức 10: gọi dồn qua netserve thì 12 qua, gọi thẳng thì tới 37/50 qua | Bộ đếm trong Redis, một Lua script nguyên tử; burst đo đúng |
| Chi phí kiểm hạn mức | Tăng theo số dòng log trong cửa sổ, MySQL có lúc chọn sai index và quét cả bảng. 50 kết nối: 415 req/s khi gần như không đếm, 177 req/s với ~39k dòng/giờ, **1,7 req/s** với 1M dòng/ngày (chi tiết: mục 9 của [file so sánh](So%20s%C3%A1nh%20Fusio%20v%C3%A0%20Data%20API%20Platform%20(FastAPI).md), script [loadtest/fusio/](loadtest/fusio/)) | Không phụ thuộc lịch sử; chưa đo dưới tải |
| Vượt hạn mức | 4xx tính vào firewall, đủ ngưỡng thì chặn IP 5 phút (đã gặp: 400 "Your IP has sent to many requests") | 429 + `Retry-After`, không khóa IP; dò secret chỉ bị chặn ở `/oauth/token` (nginx 30/phút/IP) |
| Hạn token / thu hồi | `P2D` cố định trong image; khóa app/cắt scope có hiệu lực ngay (đã kiểm 07/12) | 5 phút; thu hồi client / đổi secret có hiệu lực ngay |
| Phân quyền API | Scope, phải tự siết (xóa connection System, vá UI, trigger che token trong log) | Theo người dùng × API qua phiếu yêu cầu, admin duyệt; quyền dữ liệu là policy Ranger của chính người gọi |
| Quy trình API | Đăng ngay, không tự chạy thử trước (test runner phải bấm tay) | Đăng ngay, nhưng kiểm + chạy thử trước, chặn thay đổi làm vỡ nếu chưa xác nhận, chờ mọi worker nạp mới báo xong |
| Nơi lưu API | Database của Fusio | YAML (Git được) + lịch sử phiên bản trong Postgres |
| Nhật ký thao tác | Không tách riêng; log request có ghi nguyên header Authorization | Chỉ ghi thêm, ai làm gì, trước/sau |

### Phát hiện khi làm

- **Keycloak 26.x Admin API** từ chối token service account nếu thiếu client scope `kc-admin-api` (log debug: "Expected audience not available", rồi "missing the required admin API scope"). Job init gán scope này cho `dapi-control`.
- **`manage-clients` không được tạo protocol mapper** (403 khi tạo client có mapper, kể cả thêm sau). Đây là điểm tốt: portal không tự chế được claim. Audience đi qua client scope dùng chung.
- **Keep-alive dính một worker**: kiểm "mọi worker đã nạp API" bằng httpx dùng lại kết nối nên chỉ hỏi được 1/2 worker. Sửa bằng `Connection: close` cho mỗi lần hỏi.
- IP container `netserve` đổi mỗi lần tạo lại: guard tin proxy theo tên (`TRUSTED_PROXY_HOSTS`, phân giải lại mỗi 30 s), không theo IP cố định.
- Chưa làm: chia nhiều bản `dapi-portal` (các vòng nền đang giả định một bản), mTLS, cảnh báo ra ngoài (mail/chat).

## DAB thử lại (profile `dab`, 11/12/2026)

Lần 04/12, DAB 1.4.26 introspect được StarRocks nhưng mọi truy vấn đều lỗi. Lần này dùng DAB 2.1.7: SQL nó sinh cho nhánh MySQL vẫn y hệt, nên đặt ProxySQL vào giữa để viết lại câu SQL trước khi tới StarRocks. DAB không cần sửa gì.

```
client ──► dab :5000 ──► dab-sqlrewrite (ProxySQL :6033, 3 rule regex) ──► StarRocks ──► view api_views.*
```

```powershell
docker compose --profile dab up -d            # hoặc thêm dab vào COMPOSE_PROFILES
curl "http://127.0.0.1:5000/api/kpi?`$filter=province eq 'Ha Noi' and call_date ge 2025-03-01T00:00:00Z&`$first=5"
```

Entity khai báo ở [dab/dab-config.json](dab/dab-config.json), mỗi entity là một view: `/api/kpi`, `/api/cdr`, `/api/caller-usage`. Swagger ở `/swagger`, OpenAPI ở `/api/openapi`, GraphQL ở `/graphql`.

Ba chỗ StarRocks 3.4.8 không chạy được SQL của DAB, và rule tương ứng trong [dab/proxysql.cnf.tpl](dab/proxysql.cnf.tpl):

| SQL của DAB | Lỗi trên StarRocks | Viết lại thành |
| --- | --- | --- |
| `JSON_OBJECT('k', col, ...)` | `json_object` không nhận `date`, `datetime` | `TO_JSON(NAMED_STRUCT('k', col, ...))` |
| `JSON_ARRAYAGG(x)` | Không có hàm | `PARSE_JSON(CONCAT('[', ARRAY_JOIN(ARRAY_AGG(CAST(x AS VARCHAR)), ','), ']'))` |
| `WHERE pk = @p ORDER BY pk LIMIT 1` (lấy theo khoá) | Bug planner: mọi khoá ORDER BY bị WHERE ép thành hằng, bên ngoài lại dùng biểu thức trên cột đó, FE ném NullPointerException ("Unknown error") | `ORDER BY COALESCE(pk, pk)` |

Đã kiểm (DAB 2.1.7, StarRocks 3.4.8, 1 triệu dòng):

- REST: `$filter` (=, >=, <=, and, chuỗi, số, datetime), `$orderby`, `$select`, `$first`, lấy theo khoá đơn và khoá ghép (`/api/kpi/call_date/2025-01-01/province/Ha%20Noi`).
- GraphQL: danh sách có filter, orderBy, phân trang cursor; truy vấn `_by_pk`.
- Phân trang `$after`: đi hết các trang rồi đối chiếu với `COUNT(*)` trên StarRocks. Đủ dòng, không trùng, đúng thứ tự trên 3 kịch bản: KPI 310 dòng/9 trang; CDR 19.178 dòng/4 trang (`$first=5000`); CDR sắp theo `duration_sec desc`, 8.219 dòng/9 trang.
- Partition pruning còn giữ: lọc 1 tháng thì StarRocks chỉ quét 310 dòng.
- SQL injection (`province eq 'x'' OR ''1''=''1'`) trả rỗng, vì DAB truyền tham số.
- Độ trễ một request: 55–80 ms, trong đó StarRocks 30–50 ms.

Đo tải API 1, k6 50 VU × 30 s, `VARY=2` (khoảng ngày ngẫu nhiên), đo cùng ngày trên cùng máy:

| | p50 | p95 | req/s | Lỗi |
| --- | --- | --- | --- | --- |
| FastAPI trực tiếp | 241 ms | 414 ms | 204 | 0 |
| DAB, lượt đầu (JIT .NET chưa ấm) | 323 ms | 549 ms | 142 | 0 |
| DAB, lượt hai | 247 ms | 340 ms | 196 | 0 |

Khi có tải: DAB ~160 MB RAM, ProxySQL ~14 MB. StarRocks lên ~790% CPU, nên cả hai phương án đều bị StarRocks chặn trần.

```powershell
docker compose --profile loadtest run --rm -e VIA=dab -e VARY=2 -e DURATION=30s k6 run /scripts/api1.js
```

Giới hạn còn lại:

- **Ngày trong `$filter` phải viết dạng datetime**: `call_date ge 2025-01-01T00:00:00Z` chạy, `call_date ge 2025-01-01` trả 500. Lỗi nằm ở DAB, không phải StarRocks: OData parse literal ngày thành `Edm.Date`, driver MySqlConnector không nhận kiểu này ("Parameter type Date is not supported"). GraphQL không bị.
- Định dạng thời gian khác nhau giữa hai cổng: REST trả `"2025-01-01 00:02:37"` (định dạng của `to_json` trong StarRocks), GraphQL trả `"2025-01-01T00:02:37Z"`.
- `to_json` trả cột `decimal` thành chuỗi (`"1.5"`). View hiện tại không có cột decimal.
- Rule regex chỉ xử lý entity phẳng. Relationship giữa các entity sinh `JSON_OBJECT` lồng nhau, rule không khớp, câu SQL sẽ lỗi.
- `/health` trả 500: health check chi tiết của DAB không hỗ trợ MySQL ("Database type 'MySQL' is not supported").
- Phần đánh giá cũ vẫn đúng: OpenAPI chỉ có tham số chung (`$filter`, `$select`...), không có tham số nghiệp vụ. Không chặn được khoảng ngày hay `limit` theo từng API, chỉ có `max-page-size` chung (5000). Không có cache nếu không bật cache của DAB. Muốn API mới thì phải tạo view trước.
- ProxySQL viết lại SQL bằng regex là một lớp phụ thuộc vào đúng dạng SQL DAB sinh ra. Nâng DAB lên bản mới phải chạy lại phần kiểm ở trên.
- `host.mode` để `development`, để có Swagger và thông báo lỗi chi tiết. Auth đang dùng `Simulator`, role `anonymous` chỉ đọc. Chưa nối Keycloak.

## Kết quả chạy thử (04/12/2026, Docker Desktop 8.7 GB RAM, 12 CPU)

> DAB và WSO2 MI đã gỡ khỏi stack ngày 08/12/2026 (không dùng nữa). Số liệu của hai phương án dưới đây giữ lại làm căn cứ so sánh. Cột DAB 1.4.26 đã cũ: DAB 2.1.7 chạy được với StarRocks qua lớp viết lại SQL, xem [DAB thử lại](#dab-thử-lại-profile-dab-11122026).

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
dab/dab-config.json         DAB: entity = view trong api_views (profile dab)
dab/proxysql.cnf.tpl        ProxySQL: 3 rule regex viết lại SQL của DAB cho StarRocks
fastapi/                    khung FastAPI + YAML; API ở fastapi/apis/*.yaml
                            app/admin.py + app/admin_ui.html: trang tạo API từ SQL;
                            drafts/ (bản nháp), apis-history/ (bản trước mỗi lần đăng/gỡ)
ldap/                       image OpenLDAP (Alpine) + entrypoint.sh: cấu hình cn=config, dữ liệu mẫu
conf/keycloak/realm-poc.json  realm poc: LDAP federation + mapper, nhóm, client etl-job / lab-cli
tls/gen-pki.sh, tls/ca.crt  job pki-init: CA nội bộ + cert netserve; ca.crt phát cho bên gọi (cũng ở https://netserve/ca.crt)
conf/netserve/nginx.conf    proxy TLS: 8443 -> keycloak, 9443 -> Data API Platform
fastapi/app/guard.py        Data API Platform: JWT + chính sách + hạn mức (AUTH_MODE=jwt)
fastapi/app/control/        portal + control plane (SSO, soạn/đăng API, danh mục, phiếu yêu cầu, quyền gọi, client theo người dùng, audit, usage); ui/ là giao diện
fastapi/app/apitools.py     bộ kiểm/suy schema/chạy thử SQL dùng chung cho admin.py và portal
fastapi/dapi-apis/           bộ API đang phục vụ của profile dapi (portal ghi, dapi-api đọc); dapi-apis-history/ bản trước
scripts/dapi_keycloak_setup.py  job dapi-keycloak-init: client dapi-portal, dapi-control, scope dapi-api-audience
scripts/dapi_redeploy.sh     build lại image và tạo lại dapi-api + dapi-portal
scripts/vps.sh               đồng bộ/chạy stack trên VPS, tunnel tới StarRocks local
scripts/e2e_*.py, catalog_check.py, ssa_sim.py  kiểm thử đầu-cuối luồng người dùng
partner/dapi_client.py       client mẫu cho Data API Platform: cache token, 401 xin lại, 429 chờ Retry-After
loadtest/api1.js            kịch bản k6 (VIA=gateway|direct|dab)
loadtest/dapi_resources.js   k6: API nặng + API nhẹ chạy cùng lúc, đo API nặng có làm API nhẹ chậm không
```
