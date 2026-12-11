# PoC lớp Data API trên Lakehouse (WSO2 MI · DAB · FastAPI)

Dec 2, 2026 · @ducanh

## Bối cảnh và các quyết định đã chốt

Mục tiêu: dựng PoC so sánh ba cách tạo API xuất dữ liệu từ lakehouse (WSO2 MI, Data API builder, FastAPI + YAML), rồi chọn một hướng cho production. Hướng đang được kỳ vọng nhất là FastAPI + YAML; PoC dùng để kiểm chứng bằng số liệu.

| Quyết định | Đã chốt | Lý do |
| --- | --- | --- |
| Mô hình nghiệp vụ | Kiểu 1: user gửi yêu cầu, DE viết SQL, publish thành endpoint cố định có tham số | Bên dùng chủ yếu là hệ thống cần hợp đồng ổn định; dữ liệu viễn thông có PII nên cần duyệt từng API |
| Kiểu 2 (semantic layer, như Cube) | Không làm ở giai đoạn này | Đã có BI cho self-serve; OpenAPI yếu; khó kiểm soát query nặng và lineage |
| Chuẩn API | OpenAPI bắt buộc, mỗi API một path, có schema request/response | Bên dùng sinh client, import vào gateway và OpenMetadata |
| Chế độ trả dữ liệu | Đồng bộ, trả trong timeout; không có export bất đồng bộ | Đơn giản hóa; có thể bổ sung export sau mà không đổi kiến trúc |
| Query engine | StarRocks (Iceberg external catalog qua HMS) | Độ trễ thấp, đồng thời cao, có prepared statement và time travel |
| Metadata | Tích hợp OpenMetadata qua API Services (REST connector) | Liên kết với hướng nghiên cứu lineage hiện có |

Mô hình lai (UI chọn field → DE duyệt → publish endpoint) để dành cho khi số yêu cầu mới vượt sức DE.

## Stack mục tiêu

&#91;embedded content: kiến trúc stack · 6 thành phần, 1 lớp thay đổi\]

Gateway, StarRocks, lakehouse và OpenMetadata giữ nguyên cho cả ba phương án; PoC chỉ thay lớp Data API ở giữa. StarRocks cần từ 3.2 (prepared statement) và từ 3.4 nếu dùng `snapshot_id`.

## Các phương án đã xem xét và loại

Bảy công cụ bị loại khỏi PoC vì vướng một trong ba điều kiện: không sinh được OpenAPI theo từng endpoint, không chạy với StarRocks, hoặc governance yếu.

| Công cụ | Lý do loại |
| --- | --- |
| [Cube](https://cube.dev/docs) | Semantic layer (kiểu 2). REST chỉ có endpoint chung `/v1/load`, không có OpenAPI theo từng API. Không có driver StarRocks chính thức; driver Hive/SparkSQL đã deprecated. Không có connector OpenMetadata. |
| [DBAPI](https://www.51dbapi.com/guide) | Đúng mô hình SQL → endpoint, nhưng do một cá nhân duy trì, có bản enterprise trả phí, docs tiếng Trung, chưa rõ mức hỗ trợ OpenAPI. Giữ làm tham khảo thiết kế (nhóm, client, token, dynamic SQL). |
| [Fusio](https://github.com/apioo/fusio) | Apache 2.0, sinh OpenAPI cho route, có action SQL. Loại vì viết bằng PHP và đội phát triển rất nhỏ. Dự phòng nếu WSO2 không đạt. |
| [DreamFactory](https://dreamfactory.com/company) | Connector MySQL (cần cho StarRocks) thuộc bản thương mại; mô hình chính là CRUD theo bảng. |
| [Hasura DDN](https://hasura.io/docs/3.0/reference/connectors/trino/) | Chủ yếu GraphQL; quy trình chuẩn cần đăng nhập Hasura Cloud; không có connector StarRocks. |
| Kyuubi / Spark Thrift Server | Phương án engine cũ. Độ trễ vài giây mỗi query, driver là nút cổ chai. Thay bằng StarRocks. |
| [MCP Toolbox for Databases](https://github.com/googleapis/mcp-toolbox) | Đầu ra là MCP tool cho AI agent, không phải REST/OpenAPI. Cân nhắc làm kênh thứ hai dùng chung định nghĩa SQL. |

## Ba ứng viên PoC

FastAPI + YAML dẫn trước ở bốn điểm then chốt: một OpenAPI thống nhất, lineage vào OpenMetadata, quy trình git, kiểm tra trong CI. WSO2 MI nhanh ra bản đầu hơn; DAB chỉ hợp nếu chấp nhận mỗi API là một view.

| Tiêu chí | WSO2 MI | Data API builder (DAB) | FastAPI + YAML |
| --- | --- | --- | --- |
| Mô hình | Data service (XML): query SQL + resource REST | Bảng/view → entity, client lọc bằng `$filter` | SQL template có tham số trong file YAML |
| License / đứng sau | Apache 2.0, công ty WSO2 | MIT, Microsoft | Team tự sở hữu |
| Kết nối StarRocks | JDBC MySQL | MySQL (introspect schema, cần PoC) | Driver MySQL, prepared statement |
| OpenAPI | Tự sinh, mỗi data service một spec (`?swagger.json`) | Tự sinh, một spec | Tự sinh, một spec, kiểm soát `operation_id`, tag, mã lỗi |
| Tham số nghiệp vụ | Có (input mapping) | Không: phải tạo view cho mỗi API, tham số thành filter | Có, kiểu chặt bằng Pydantic |
| Thời gian ra bản đầu | Nhanh (có UI) | Nhanh (CLI + config JSON) | Khoảng 1–2 tuần cho khung |
| Keyset, `has_more`, `snapshot_id` | Phải lắp thủ công, khó | Không hỗ trợ trực tiếp | Viết một lần, dùng cho mọi API |
| Thêm API mới | Sửa `.dbs`, đóng gói CAR, deploy cả data service | Thêm entity vào config + tạo view | Thêm một file YAML, PR, merge |
| Review / rollback từng API | Khó | Trung bình | Dễ |
| Tích hợp OpenMetadata | Parse XML lấy SQL; có thể phải gộp nhiều spec | Lineage view → bảng có sẵn nếu ingest StarRocks; endpoint → view tự đẩy | YAML là nguồn cho OpenAPI, lineage, owner, tag |
| Kỹ năng cần | XML, ESB WSO2, Java nếu mở rộng | JSON config, SQL view | Python, SQL |
| Vận hành | Runtime Java nặng | Container .NET nhẹ | Service Python nhẹ |
| Lock-in | Cao | Trung bình | Thấp |

Cả ba đều cần: API gateway (auth, rate limit, gzip), user StarRocks riêng + resource group, cache Redis, và job đẩy lineage lên OpenMetadata.

## Thiết kế tham chiếu: FastAPI + YAML

Mỗi API là một file YAML; service đọc thư mục `apis/`, sinh route, Pydantic model và OpenAPI. Thêm API = thêm file, qua PR.

```yaml
# apis/cdr_daily_by_province.yaml
name: cdr_daily_by_province        # = operation_id, cố định
path: /v1/cdr/daily-by-province
group: bi_report                    # = tag OpenAPI = API Collection trong OpenMetadata
owner: team-de-telecom
tags: [PII.None]
summary: Số cuộc gọi theo tỉnh theo ngày
timeout_sec: 30
max_limit: 10000
max_date_range_days: 31
cache_ttl_sec: 3600
params:
  from_date: {type: date, required: true}
  to_date:   {type: date, required: true}
  province:  {type: str,  required: false}
  snapshot_id: {type: int, required: false}   # StarRocks >= 3.4
response:
  province: str
  call_date: date
  total_calls: int
sql: |
  SELECT province, call_date, total_calls
  FROM iceberg_catalog.telecom.cdr_daily {snapshot_clause}
  WHERE call_date BETWEEN ? AND ?
    AND (? IS NULL OR province = ?)
  ORDER BY call_date, province
  LIMIT ?
```

```python
# app.py (rút gọn)
for f in glob.glob("apis/*.yaml"):
    spec = yaml.safe_load(open(f))
    Row = create_model(f"{spec['name']}_row", **{c: (TYPES[t], ...) for c, t in spec["response"].items()})
    Page = create_model(f"{spec['name']}_page", items=(list[Row], ...), has_more=(bool, ...), next_cursor=(str | None, None))
    app.add_api_route(spec["path"], make_handler(spec), methods=["GET"], response_model=Page,
                      tags=[spec["group"]], operation_id=spec["name"], summary=spec["summary"])

def _query(sql, params):            # server-side prepared statement
    conn = pool.get_connection()
    try:
        cur = conn.cursor(prepared=True, dictionary=True)
        cur.execute(sql, params)
        return cur.fetchall()
    finally:
        conn.close()
```

Nguyên tắc:

- Prepared statement của StarRocks (từ 3.2, chỉ SELECT, theo session); `snapshot_id` ép `int()` trước khi ghép vào `VERSION AS OF`.
- Lấy `limit + 1` dòng để trả `has_more`; phân trang keyset bằng con trỏ là giá trị dòng cuối, không dùng OFFSET.
- JSON Schema cho file YAML, kiểm tra trong CI để định nghĩa API không biến tướng.
- Không tự làm lại hạ tầng: auth và rate limit ở gateway, cache ở Redis, giám sát qua OpenTelemetry.

## Yêu cầu chung cho mọi phương án

Vì mọi request đều đồng bộ, mỗi phương án phải chặn được một query nặng trước khi nó ảnh hưởng tới cluster. Đây cũng là bộ tiêu chí PoC phải kiểm.

| Hạng mục | Yêu cầu | Cách kiểm |
| --- | --- | --- |
| Chuỗi timeout | Client 65s > gateway 62s > API 60s > StarRocks `query_timeout` 55s; StarRocks ngắn nhất để tự hủy query | Gọi API với khoảng ngày rộng, xác nhận query biến mất khỏi `SHOW PROCESSLIST` sau timeout |
| Lỗi quá giờ | Trả `504` kèm hướng dẫn thu hẹp filter, schema lỗi thống nhất | Kiểm tra body lỗi |
| Giới hạn dòng | `max_limit` theo từng API, khai báo trong OpenAPI (`le=`) | Gọi `limit` vượt mức → `400` |
| Giới hạn khoảng ngày | Ví dụ tối đa 31 ngày; SQL bắt buộc có filter partition | Gọi 90 ngày → `400` |
| Phân trang | Keyset + `has_more`, không âm thầm cắt dữ liệu | So tổng số dòng qua các trang với `COUNT(*)` |
| Cô lập tải | User `api_reader` chỉ có SELECT, gắn resource group riêng | Chạy tải song song với query ad-hoc nặng, đo p95 của API |
| Rate limit | Theo client ở gateway | Vượt ngưỡng → `429` |
| Cache | Redis, key = path + tham số + snapshot hiện tại của bảng | Gọi lặp lại, đo cache hit và độ trễ |
| Chống SQL injection | Prepared statement hoặc bind tham số; không ghép chuỗi trừ giá trị đã ép kiểu | Thử payload injection ở mọi tham số |
| Định dạng | JSON mặc định, gzip ở gateway; tùy chọn `Accept: text/csv` | Đo kích thước response trước/sau nén |

## Tích hợp OpenMetadata

Endpoint vào OpenMetadata qua [API Services – REST connector](https://docs.open-metadata.org/v2.0.x/connectors/api/rest) (đọc OpenAPI spec); lineage bảng → endpoint do job tự viết đẩy qua [Lineage API](https://docs.open-metadata.org/v1.13.x/api-reference/lineage). Connector REST không tự tạo lineage.

Cấu hình service REST:

- Service name cố định (ví dụ `lakehouse_data_api`): không đổi được sau khi đặt, là tiền tố FQN của mọi endpoint.
- OpenAPI Schema URL trỏ vào `/openapi.json` (FastAPI), `?swagger.json` (WSO2 MI) hoặc spec của DAB; Token nếu spec được bảo vệ.
- Filter: regex include/exclude theo tên collection, exclude ưu tiên.
- Mark Deleted API Collections: bật. Override Metadata: bật nếu YAML là nguồn chuẩn của mô tả.

Thứ tự trong CI/CD:

1. Merge YAML mới.
2. Deploy API service.
3. Trigger ingestion REST (on-demand), chờ xong.
4. Chạy job đồng bộ: `sqlglot` parse SQL lấy bảng nguồn, tìm entity bảng và endpoint theo FQN, `PUT /v1/lineage` (kèm `sqlQuery`), gắn owner, tag PII, domain.

| Phương án | Nguồn SQL cho lineage | Ghi chú |
| --- | --- | --- |
| FastAPI + YAML | Trường `sql` trong YAML | Một service OpenMetadata, collection = tag |
| WSO2 MI | Query trong file `.dbs` (XML) | Mỗi data service một spec → nhiều service, hoặc gộp spec trong CI |
| DAB | Định nghĩa view trong StarRocks | Lineage view → bảng có thể lấy từ ingestion StarRocks; endpoint → view tự đẩy |

## Kế hoạch PoC

Dựng cùng 3 API mẫu trên cả ba phương án, chạy cùng bộ kiểm thử, chấm theo bảng tiêu chí bên dưới. Kết quả đo được là căn cứ chọn hướng.

**Môi trường dùng chung**

- StarRocks (ghi rõ phiên bản; cần ≥ 3.4 cho `snapshot_id`) + Iceberg catalog qua HMS trên HDFS.
- User `api_reader` chỉ SELECT, resource group riêng.
- API gateway (Kong hoặc APISIX), Redis, OpenMetadata có sẵn ingestion StarRocks.
- Công cụ tải: k6 hoặc Locust.

**Ba API mẫu**

1. Tra cứu tổng hợp nhỏ: KPI theo tỉnh theo ngày, 2 tham số ngày + 1 tham số tuỳ chọn.
2. Dữ liệu chi tiết có phân trang: hàng nghìn dòng, kiểm keyset và `has_more`.
3. Truy vấn nặng cố ý: khoảng ngày rộng, để kiểm timeout và giới hạn.

**Tiêu chí chấm điểm**

| Tiêu chí | Cách đo | Trọng số |
| --- | --- | --- |
| Chất lượng OpenAPI | Spec có schema response đúng kiểu, mã lỗi, giới hạn tham số; sinh được client bằng openapi-generator | Cao |
| Tích hợp OpenMetadata | Ingest được endpoint, collection hợp lý, đẩy được lineage bảng → endpoint | Cao |
| Yêu cầu chung | Đạt bao nhiêu hạng mục trong bảng yêu cầu chung | Cao |
| Công thêm một API | Thời gian từ yêu cầu đến endpoint chạy, số file phải sửa | Trung bình |
| Hiệu năng | p50/p95 API 1 ở 50 request đồng thời, so với gọi thẳng StarRocks | Trung bình |
| Review và CI | Kiểm tra tĩnh SQL, phát hiện schema drift, rollback một API | Trung bình |
| Vận hành | Tài nguyên tiêu thụ, độ phức tạp triển khai | Thấp |

**Checklist WSO2 MI**

- [ ] Chép JDBC MySQL vào `lib`, tạo datasource trỏ StarRocks FE cổng 9030
- [ ] Tạo data service chứa cả 3 API (nhiều resource), kiểm `?swagger.json`: có `tags` không, schema response đúng không
- [ ] Kiểm tham chiếu bảng 3 cấp `iceberg_catalog.db.tbl` qua JDBC
- [ ] Làm keyset + `has_more` và timeout theo từng API, ghi lại độ khó
- [ ] Ingest spec vào OpenMetadata; viết script parse `.dbs` lấy SQL

**Checklist Data API builder**

- [ ] Trỏ DAB vào StarRocks qua MySQL, ghi lại lỗi introspect nếu có
- [ ] Tạo view trong `default_catalog` cho từng API (view đọc từ Iceberg catalog), khai báo key-fields cho view
- [ ] Kiểm `$filter`, `$orderby`, phân trang; thử query nặng do client tự ghép filter
- [ ] Kiểm OpenAPI sinh ra và ingest vào OpenMetadata

**Checklist FastAPI + YAML**

- [ ] Khung: đọc YAML, sinh route + model, pool kết nối, prepared statement
- [ ] Keyset, `has_more`, giới hạn khoảng ngày, timeout truyền xuống StarRocks
- [ ] `snapshot_id` với `VERSION AS OF`, cache Redis theo snapshot
- [ ] JSON Schema cho YAML + kiểm tra `sqlglot` + schema drift trong CI
- [ ] Job lineage OpenMetadata và trigger ingestion sau deploy

## Rủi ro và câu hỏi mở

Rủi ro lớn nhất của hướng tự code là khung tự viết phình thành framework khó bảo trì; giữ phạm vi hẹp (API đọc + SQL template) và có tài liệu, test cho phần khung.

Cần kiểm chứng trong PoC:

- [ ] Phiên bản StarRocks đang chạy; nếu dưới 3.4 thì tạm bỏ `snapshot_id`.
- [ ] Driver MySQL chọn dùng có chạy ổn prepared statement với phiên bản StarRocks hiện tại không.
- [ ] Bảng do Flink ghi upsert (equality delete): StarRocks đọc đúng và đủ nhanh không; rà bằng bảng metadata `$partitions`.
- [ ] REST connector của OpenMetadata: collection có lấy từ `tags` cấp gốc không; endpoint không có tag bị xử lý thế nào.
- [ ] Định dạng FQN thực tế của endpoint trong OpenMetadata (xem sau lần ingest đầu).
- [ ] Schema có `$ref` lồng nhau (do Pydantic sinh) có hiển thị đúng thành response schema không.
- [ ] Xóa một API khỏi spec thì endpoint trong OpenMetadata có bị soft-delete không (docs chỉ nói cấp collection).
- [ ] Column-level lineage giữa cột bảng và field response của endpoint có được hỗ trợ không.
- [ ] WSO2 MI: spec có khai báo `tags` không; JDBC tham chiếu được bảng 3 cấp không.
- [ ] DAB: introspect StarRocks có lỗi không; view đọc từ external catalog có dùng được làm entity không.
- [ ] Chính sách nội bộ về phần mềm mã nguồn mở và dữ liệu có PII (quy định bảo vệ dữ liệu cá nhân).

## Nguồn tham khảo

- [WSO2 MI – Swagger cho RESTful data service](https://mi.docs.wso2.com/en/4.2.0/learn/examples/data-integration/swagger-data-services)
- [WSO2 MI – Data services](https://mi.docs.wso2.com/en/4.2.0/reference/synapse-properties/data-services/)
- [Data API builder – tổng quan](https://learn.microsoft.com/azure/data-api-builder/overview)
- [StarRocks – Prepared statement](https://docs.starrocks.io/docs/sql-reference/sql-statements/prepared_statement/)
- [StarRocks – Time travel với Iceberg catalog](https://docs.starrocks.io/docs/data_source/catalog/iceberg/iceberg_timetravel/)
- [StarRocks – Bảng metadata Iceberg](https://docs.starrocks.io/zh/docs/data_source/catalog/iceberg/iceberg_meta_table/)
- [OpenMetadata – REST connector (API Services)](https://docs.open-metadata.org/v2.0.x/connectors/api/rest)
- [OpenMetadata – Lineage API](https://docs.open-metadata.org/v1.13.x/api-reference/lineage)
- [Cube – Dynamic data models](https://docs.cube.dev/docs/data-modeling/dynamic/javascript)
- [Cube – Hive/SparkSQL driver (deprecated)](https://docs.cube.dev/admin/connect-to-data/data-sources/hive)
- [DBAPI – Hướng dẫn](https://www.51dbapi.com/guide)
- [Fusio](https://github.com/apioo/fusio)
- [DreamFactory – About](https://dreamfactory.com/company)
- [MCP Toolbox for Databases](https://github.com/googleapis/mcp-toolbox)
- [Kyuubi – Large query results](https://kyuubi.readthedocs.io/en/master/deployment/spark/large_query_results.html)
