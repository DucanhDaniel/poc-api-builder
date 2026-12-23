# Data API Platform (DAPI): tính năng hiện tại

Cập nhật 11/12/2026. Mọi thứ dưới đây đã chạy thật trên stack PoC (Docker Compose: StarRocks 3.4.8 + Iceberg trên HDFS, Keycloak 26 + OpenLDAP, 1 triệu dòng CDR mẫu). Chi tiết cách chạy và số đo nằm ở [README, mục Data API Platform](../README.md#data-api-platform-profile-dap-sản-phẩm-fastapi-thay-fusio).

## Tóm tắt

- DAPI biến **một câu SQL viết sẵn** thành **một API REST** có hợp đồng chặt: tham số có kiểu, cột trả về có kiểu, OpenAPI tự sinh. Đi kèm là quản lý hệ thống gọi, hạn mức, nhật ký và vòng đời phiên bản.
- Hai lớp bảo vệ trước StarRocks:
  - **theo hệ thống gọi:** tốc độ, quota ngày, số request đồng thời;
  - **theo API** (mới thêm 11/12): số request song song của API, số luồng và bộ nhớ mỗi truy vấn.
- Kết quả đo: một API nặng chạy dồn làm API nhẹ chậm từ p50 57 ms lên 4,07 s. Đặt trần cho API nặng thì API nhẹ về 75–147 ms. Không cần cấu hình cô lập tài nguyên trên StarRocks.
- Chưa sẵn sàng production ở các điểm: chưa có bản Kubernetes, portal chỉ chạy một bản, chưa có cảnh báo ra ngoài, chưa có bảo mật dòng-cột theo hệ thống gọi.

## Kiến trúc

```
hệ thống gọi ──https──► netserve (TLS, CA nội bộ) ─┬─ /oauth/token ─► Keycloak (client_credentials, token 5 phút)
                                                  └─ /v1/...      ─► dap-api: guard ──► StarRocks ──► Iceberg
DE / quản trị ──► dap-portal (SSO) ──► Postgres: API + phiên bản, hệ thống, nhật ký, thống kê
                                  └──► Redis: chính sách + bộ đếm hạn mức (dap-api đọc mỗi request)
                                  └──► file YAML: bộ API đang phục vụ (dap-api tự nạp lại)
```

- **Data plane** (`dap-api`) không có trạng thái riêng: chính sách và bộ đếm nằm trong Redis, định nghĩa API nằm trong file YAML.
- **Control plane** (`dap-portal`) là nơi duy nhất ghi.

## 1. Tạo API từ SQL

| Tính năng | Chi tiết |
|---|---|
| Trình soạn trên web | Xem bảng/cột trong StarRocks, viết SQL có tham số `:ten`. Bấm phân tích thì portal tự suy ra tham số và kiểu cột trả về (chạy thử với `LIMIT 0`). |
| Chạy thử | Đi đúng đường xử lý của API thật (kiểm tham số, khoảng ngày, LIMIT, khớp schema), không qua cache. Tham số của lần chạy được lưu làm **test mẫu**. |
| Kiểm trước khi đăng | Kiểm cấu trúc, trùng tên/path, chạy SQL thật, chạy lại test mẫu. Sai ở bất kỳ bước nào thì không đăng, bản cũ vẫn phục vụ. |
| Đăng không qua duyệt | Admin đăng (từ 17/12/2026 chỉ admin thao tác với API), không có bước duyệt riêng. Đăng xong trong ~5 s, chỉ báo thành công khi **mọi worker** đã nạp bản mới. |
| Nguồn định nghĩa | Mỗi API là một file YAML (đưa vào Git được), lịch sử mọi phiên bản lưu trong Postgres. File viết tay và API tạo trên web theo cùng một luật kiểm. |
| Nạp lại nóng | Không restart. Bộ YAML mới có lỗi thì giữ nguyên bộ cũ, ghi lại lỗi. |

## 2. Hợp đồng API cho bên gọi

- Tham số có kiểu (`str/int/float/decimal/bool/date/datetime`) và ràng buộc (`ge`, `le`, `max_length`, bắt buộc). Tham số lạ bị trả 400.
- Mỗi API có số dòng mặc định và số dòng tối đa (`max_limit`); framework tự thêm `LIMIT`, người soạn không viết.
- Khoảng ngày tối đa (`max_date_range_days`): vượt thì trả 400 kèm hướng dẫn chia nhỏ.
- Phân trang keyset (`next_cursor`, `has_more`), không dùng OFFSET.
- Xuất CSV khi gửi `Accept: text/csv`.
- Time travel Iceberg qua tham số `snapshot_id`.
- Cache Redis theo từng API (`cache_ttl_sec`), header `X-Cache`.
- OpenAPI tự sinh, đúng kiểu, đủ mã lỗi 400/401/403/422/429/500/503/504. Mỗi hệ thống nhận bản OpenAPI chỉ gồm các API được cấp.
- Lỗi luôn cùng một dạng `{"error": {code, message, hint}}`. Chi tiết lỗi SQL chỉ ghi log, không trả ra ngoài.

## 3. Bảo vệ tài nguyên StarRocks

Các lớp bảo vệ, từ ngoài vào trong (ba lớp đầu chặn trước khi chạm StarRocks, hai lớp sau do StarRocks cưỡng chế):

| Lớp | Cơ chế | Vượt thì |
|---|---|---|
| Theo hệ thống gọi | Tốc độ (request/phút + burst), quota ngày, số request đồng thời. Kiểm trong **một Lua script nguyên tử** trên Redis; request bị từ chối không trừ hạn mức | 429 + `Retry-After` đúng thời điểm gọi lại được. **Không khóa IP** |
| Theo grant (hệ thống × API) | Bắt buộc lúc cấp API: số request/phút (bắt buộc), đồng thời và quota ngày (tùy chọn), không vượt hạn mức chung của hệ thống | 429 + `Retry-After` |
| Gói tài nguyên của hệ thống | Resource group StarRocks riêng `rg_dap_sys_<mã>` (gói S/M/L hoặc tự đặt): CPU, % bộ nhớ, số câu cùng lúc, trần CPU/số dòng quét/bộ nhớ mỗi câu | hết slot 503 `DB_BUSY`; câu vượt trần bị StarRocks giết, 422 `QUERY_RESOURCE_LIMIT` |
| Theo truy vấn (mới) | `resources.dop` → `pipeline_dop`, `resources.mem_mb` → `query_mem_limit`. Đặt trên đúng kết nối chạy câu SQL, StarRocks tự cưỡng chế | 422 `QUERY_RESOURCE_LIMIT` ("thu hẹp bộ lọc") |
| Thời gian | `timeout_sec` của API → `query_timeout` của StarRocks | 504 `QUERY_TIMEOUT` |
| Toàn cụm | Resource group `rg_data_api` của user `api_reader` (CPU weight, 30% bộ nhớ, 20 truy vấn đồng thời) | 503 `DB_BUSY` |

Kết quả đo ngày 11/12. 40 VU gọi API nặng `caller_usage` (khoảng ngày 180–366 ngày, GROUP BY trên bảng chi tiết) cùng lúc với 10 VU gọi API nhẹ `kpi_daily_by_province`, chạy 40 s:

| Trần đặt cho API nặng | API nhẹ p50 | API nhẹ req/s | API nặng thành công |
|---|---|---|---|
| Không có API nặng (mốc) | 57 ms | 164 | — |
| Không đặt trần | **4,07 s**, có lỗi 503 do hết kết nối | 2,5 | 302 |
| 4 song song, 2 luồng | 147 ms | 61 | 223 |
| 2 song song, 1 luồng | 75 ms | 131 | 130 |

Trần là một núm vặn: siết càng chặt thì API nhẹ càng giữ được tốc độ, và API nặng càng nhận nhiều 503. Đặt trần bộ nhớ quá thấp so với test mẫu thì portal **từ chối đăng**, nên không thể vô tình làm hỏng API đang chạy. Siết trần bị tính là thay đổi làm vỡ và phải xác nhận.

## 4. Hệ thống kết nối và quyền

- Mỗi hệ thống có một hoặc nhiều credential, là client Keycloak (`client_credentials`). Token sống 5 phút. Secret chỉ hiện **một lần** trong file bàn giao.
- **Cấp quyền theo từng API**, không theo scope chung.
- **Allow-list IP** theo từng hệ thống. IP thật lấy từ `X-Real-IP`, chỉ tin khi request đi qua proxy tin cậy.
- Có hiệu lực ngay, kể cả với token còn hạn: tạm khóa/mở hệ thống, thu hồi mọi token đang dùng, đổi credential có thời gian chuyển tiếp, thu hồi credential cũ. Kiểm ngày 08/12: tất cả đúng.
- `/oauth/token` bị giới hạn 30 request/phút/IP ở nginx để chặn dò secret.

## 5. Vòng đời API

- Mọi phiên bản đều lưu lại, có so sánh khác biệt giữa hai bản và quay về bản cũ.
- **Phát hiện thay đổi làm vỡ:** đổi path, bỏ/đổi kiểu cột, bỏ tham số, thêm tham số bắt buộc, giảm `max_limit`, siết khoảng ngày, đổi phân trang, siết trần tài nguyên. Phải tick xác nhận mới đăng được, và có ghi vào nhật ký.
- Ngừng hỗ trợ: mọi phản hồi có header `Deprecation` và `Sunset` (RFC 8594).
- Gỡ API: xóa file, cắt quyền mọi hệ thống, giải phóng tên/path.
- Kiểm sức khỏe định kỳ (10 phút) bằng test mẫu, và chạy được bằng tay.

## 6. Portal, nhật ký, thống kê

- Đăng nhập SSO (Keycloak, tài khoản LDAP). Vai trò lấy theo nhóm LDAP:
  - `admins` → quản trị;
  - `data-engineers` → DE: chỉ dùng SQL Editor của SSA, không có quyền DAPI nào (từ 17/12/2026);
  - không thuộc hai nhóm trên → 403.
- Phân quyền: rollback, ngừng hỗ trợ, gỡ API, quản lý hệ thống và xem nhật ký chỉ dành cho quản trị.
- **Nhật ký thao tác chỉ ghi thêm**: trigger trong Postgres chặn sửa/xóa. Ghi ai làm gì, trước/sau thế nào; không bao giờ ghi secret hay token.
- Thống kê sử dụng theo hệ thống, API, mã lỗi, IP: mỗi request một dòng, đi qua Redis Stream vào Postgres, giữ 14 ngày. Không ghi header hay token.
- Chính sách trong Redis được đối soát với Postgres mỗi phút. Redis mất dữ liệu hay bị sửa tay thì tự lành.

## 7. Số đo khác

| Hạng mục | Kết quả |
|---|---|
| Độ trễ guard thêm vào (08/12, qua netserve, trúng cache) | p50 2,5 ms, p95 4,9 ms |
| Đăng API mới đến lúc gọi được | ~5 s |
| So với Fusio trên cùng stack | Fusio đếm hạn mức bằng `COUNT(*)` trên bảng log: không nguyên tử, chậm dần khi log lớn (1,7 req/s với 1 triệu dòng log/ngày), và khóa IP khi bị 4xx nhiều. Chi tiết trong [file so sánh](../So%20s%C3%A1nh%20Fusio%20v%C3%A0%20Data%20API%20Platform%20(FastAPI).md) |

Mọi số đo lấy trên một máy Docker Desktop (8,7 GB RAM) với StarRocks một node. Chỉ dùng để so giữa các phương án, không phải năng lực production.

## 8. Chưa có / còn hạn chế

| Hạng mục | Tình trạng |
|---|---|
| Triển khai Kubernetes | Chưa có Helm chart cho DAPI (mới có cho Fusio). `dap-api` không trạng thái nên nhân bản được; `dap-portal` mới chạy được một bản |
| Cô lập CPU cứng giữa các API | `dop` chỉ giới hạn số luồng, không chia phần CPU. Chia cứng cần `exclusive_cpu_cores` của resource group hoặc cụm StarRocks riêng cho API |
| Hạn mức request khi không có guard | Chỉ áp ở chế độ sản phẩm (`AUTH_MODE=jwt`); gói tài nguyên (resource group) thì áp cả khi không có guard |
| Lưới an toàn ở StarRocks | Mọi API chung user `api_reader`; `big_query_scan_rows_limit` / `big_query_cpu_second_limit` của resource group chưa bật |
| Bảo mật dòng-cột theo hệ thống gọi | Chưa có. Chỉ cấp quyền theo từng API |
| Xuất dữ liệu lớn bất đồng bộ | Chưa có. Kết quả lớn phải đi bằng phân trang |
| Quota theo dữ liệu (số dòng quét) | Chưa có. Quota đang đếm theo request |
| Cảnh báo ra ngoài (mail/chat), mTLS | Chưa có |
| OpenMetadata cho DAPI | Chưa thử (mới nối cho profile `fastapi`) |

## Đề xuất bước tiếp

1. Bật `big_query_scan_rows_limit` và `big_query_cpu_second_limit` cho `rg_data_api` làm lưới an toàn sau trần theo API.
2. Gắn trần tài nguyên mặc định khi tạo API mới, để DE phải chủ động nới chứ không mặc định là không giới hạn.
3. Viết Helm chart cho DAPI. Cân nhắc một cụm StarRocks nhỏ riêng cho API, đọc chung Iceberg catalog, để cô lập vật lý với tải phân tích.
4. Dùng materialized view của StarRocks cho các API nặng (như `caller_usage`) để mỗi request rẻ hơn ngay từ đầu.
