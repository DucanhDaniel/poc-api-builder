# API serving tập trung cho lakehouse: bản một trang

Bản rút gọn. Nguồn và chi tiết ở [bản đầy đủ](API%20serving%20t%E1%BA%ADp%20trung%20cho%20lakehouse.md).

## Kết luận

- **Đúng là chưa có sản phẩm nào làm trọn.** Không sản phẩm nào vừa tự host được, vừa chạy trên StarRocks/Iceberg, vừa gom đủ: quản lý consumer, quota theo request **và** theo dữ liệu, bảo mật dòng-cột theo consumer, audit, và export lớn bất đồng bộ.
- **Nhưng từng thành phần thì đã có**: StarRocks, Keycloak, OpenMetadata, Kong/APISIX. Chỗ trống là **các mạch nối giữa chúng**.
- Hệ quả: dùng lại các thành phần, tự viết **một lớp mỏng** lo phần nối. Data API Platform (FastAPI) đang đi đúng hướng này.

## Ứng viên gần nhất và chỗ hụt

| Ứng viên | Hụt ở |
|---|---|
| Tinybird | SaaS, engine ClickHouse riêng; bản tự quản lý vẫn beta, vẫn cần control plane trên cloud |
| Starburst Enterprise | Có bảo mật dòng-cột, audit, export lớn; không có key hay quota cho consumer |
| Denodo | Thương mại, giá theo báo giá; cột được bảo vệ bị lộ qua view dẫn xuất |
| DAB, Cube, Hasura | Không hỗ trợ StarRocks, hoặc phải mua license enterprise mới tự host được |
| Fusio, WSO2 MI | Không có catalog, bảo mật dòng-cột hay export; Fusio có lỗ bảo mật và trần ~465 req/s |
| HTTP SQL API của StarRocks | Xác thực bằng user DB, không có khái niệm consumer; lỗi giữa chừng vẫn trả 200 |

## Năm mạch nối chưa ai lo

1. **Quota theo dữ liệu:** gateway chỉ đếm request, không biết truy vấn quét bao nhiêu dòng.
2. **Ánh xạ consumer sang danh tính trong engine:** bảo mật dòng-cột chạy trong engine, nhưng xác thực consumer lại nằm ở gateway.
3. **Bảo mật dòng-cột mất khi chia sẻ bảng:** Iceberg REST và Delta Sharing giao nguyên bảng hoặc file. Trên HDFS không có STS để cấp quyền truy cập file có giới hạn.
4. **Catalog không nối sang gateway:** data contract trong OpenMetadata không tự sinh ra API hay gói dịch vụ.
5. **Audit hai đầu và export lớn:** số dòng quét nằm trong log của engine, mã request nằm ở gateway. HDFS không có link tải có chữ ký.

## Vì sao chưa ai làm

| Nhóm | Lý do chính |
|---|---|
| Kỹ thuật | Engine OLAP chịu 8–60 truy vấn đồng thời mỗi cluster, API cần hàng nghìn. Chi phí thật chỉ biết sau khi chạy. Các công ty lớn đều tách kho phục vụ riêng (Pinot, Redis, ClickHouse). |
| Thị trường | ~95% doanh thu Snowflake đến từ compute bên trong nền tảng. Startup phục vụ dữ liệu cho ứng dụng là SaaS: Rockset (CSDL phân tích thời gian thực, có Query Lambdas gọi SQL qua REST) bị OpenAI mua để làm hạ tầng truy xuất rồi đóng cửa; Hasura khóa connector; Propel biến mất. |
| Tổ chức | Ba nhóm mua khác nhau (tích hợp, dữ liệu, governance), không ai sở hữu trọn bài toán. |
| Mã nguồn mở | Bề mặt quá rộng để cộng đồng nhỏ duy trì. Fusio gần như do một người viết. |

**Ở Việt Nam thì nhu cầu là thật.** Luật Dữ liệu 2024 và Luật Bảo vệ dữ liệu cá nhân 2025 đẩy doanh nghiệp về on-prem. Thông tư 64 về open API ngân hàng yêu cầu lưu log 3 tháng, sao lưu 1 năm. Hiện chỉ có AWS Local Zone ở Hà Nội.

## Dùng lại gì, tự viết gì

**Dùng lại:**
- **StarRocks:** resource group, `big_query_*`, query queue, `INSERT INTO FILES`, Arrow Flight cho nội bộ.
- **Keycloak:** chuyển xác thực máy-với-máy sang `private_key_jwt` hoặc mTLS, vì client secret được lưu dạng rõ.
- **OpenMetadata:** catalog.
- Kong/APISIX ở biên, nếu cần.

**Tự viết (lớp FastAPI), đúng năm mạch nối trên:**
- **Quota 3 tầng:** chặn trước theo dạng truy vấn, giới hạn lúc chạy bằng resource group (nhớ bật queue), trừ sau khi chạy từ audit log theo mã request.
- **Cursor gắn snapshot Iceberg.** Không trả `total_count` mặc định.
- **Endpoint cần nhanh:** đọc từ bảng PK/MV nội bộ, phía trước có Redis.
- **Export bất đồng bộ** ra HDFS, tải về qua link ký HMAC (hoặc thêm MinIO).
- **API key:** chỉ lưu bản băm SHA-256/HMAC.
- Không mở HTTP SQL API của StarRocks ra ngoài.

**Không dùng làm lõi:** Fusio, DAB, WSO2 MI, Cube, Hasura.

**Rủi ro:** lớp tự viết phình to sẽ gặp lại vấn đề "một người giữ" như Fusio. Cách giữ nó mỏng là bám chuẩn mở (OAuth2, OpenAPI, ODCS) để sau này thay được từng mảnh.

**Cần PoC để kiểm:**
- Ranger có áp bảo mật dòng lên catalog Iceberg không;
- EXPLAIN của StarRocks có đủ chính xác để chặn truy vấn nặng trước khi chạy không;
- thông lượng `INSERT INTO FILES` ra HDFS.
