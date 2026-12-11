# Fusio Backend API cho data platform, và cơ chế kiểm soát thông lượng

*Phương án: Fusio chạy ngầm phía sau data platform (mục 8 của "So sánh Fusio và Data API Platform (FastAPI).md"). Người dùng chỉ thao tác trên data platform. Data platform gọi Backend API của Fusio để đăng API và cấp quyền. Hệ thống khác gọi API qua `https://netserve`.*
*Kiểm trên Fusio 7.2.1 (impl 8.9.3) của PoC ngày 08/12/2026. Danh sách endpoint lấy từ bảng `fusio_operation` của chính instance. Mục nào chưa chạy thử thì có ghi rõ.*

---

## 1. Data platform gọi Fusio thế nào

| Mục | Cách làm |
| --- | --- |
| Địa chỉ | Gọi thẳng `http://fusio:80` trong mạng nội bộ, không đi qua netserve. Netserve chỉ dành cho hệ thống khác. |
| Tài khoản | Một user dịch vụ riêng, ví dụ `svc-data-platform`. Lấy token bằng `POST /authorization/token` với `grant_type=client_credentials` và Basic `user:password`. |
| Thời hạn token | 2 ngày (`P2D`, nằm cứng trong `configuration.php`). Data platform cache token và xin token mới trước khi hết hạn. |
| Quyền | Coi token này là **quyền quản trị toàn bộ Fusio**: ai có `backend.user` thì tự cấp được mọi scope. Chỉ giữ ở phía server, không bao giờ đưa xuống trình duyệt. |
| Tìm theo tên | Mọi đường dẫn `/{id}` đều nhận `~tên` thay cho id. Ví dụ `GET /backend/operation/~kpi.daily` trả 200 (đã kiểm). Data platform nên lưu cả id lẫn tên. |
| Firewall | Thêm IP của data platform vào `fusio_firewall_ignoreip`. Nếu không, khoảng 32 lỗi 4xx trong 2 phút (ví dụ lỗi kiểm dữ liệu khi đăng hàng loạt) sẽ làm Fusio khóa IP của chính data platform trong 5 phút, và không gỡ sớm được. |

## 2. Ánh xạ đối tượng

| Data platform | Fusio |
| --- | --- |
| Kết nối StarRocks | `connection` `starrocks` (class `SqlAdvanced`, user `api_reader`). Tạo một lần lúc dựng, không cho data platform sửa. |
| Một API (SQL + tham số + kiểu kết quả) | `action` (SQL) + `schema` (kiểu kết quả) + `operation` (method, path, tham số, `public: false`) |
| Một hệ thống gọi API | `scope` riêng (danh sách API được gọi) + `user` role Consumer (đại diện hệ thống) + `app` (key/secret) |
| Gói hạn mức của hệ thống | **Không nằm trong Fusio.** Xem mục 4: nginx ở netserve, cộng job quota của data platform. |

## 3. Danh mục API theo nghiệp vụ

### 3.1 Đăng API

| Việc | Gọi | Ghi chú |
| --- | --- | --- |
| Tạo action SQL | `POST /backend/action` | `{"name":"kpi-daily","class":"Fusio.Adapter.Sql.Action.Query.SqlQueryAll","config":{"connection":"starrocks","sql":"SELECT … WHERE call_date BETWEEN {from_date} AND {to_date}","limit":1000}}`. Một dòng thì dùng `SqlQueryRow`. PoC chỉ nạp adapter SQL (`conf/fusio/provider.php`). |
| Tạo schema kết quả | `POST /backend/schema` | Cần schema có kiểu thì lineage cột mới chạy được (xem job lineage). |
| Tạo operation | `POST /backend/operation` | `{"name":"kpi.daily","httpMethod":"GET","httpPath":"/v1/kpi/daily","httpCode":200,"public":false,"stability":1,"parameters":{"from_date":{"type":"string","format":"date"}},"outgoing":"schema://KpiDaily","action":"action://kpi-daily"}`. Có hiệu lực ngay khi tạo. Fusio không có bước chạy thử. |
| Sửa, ngừng dùng | `PUT /backend/operation/{id}` | **Luôn gửi kèm `stability` hiện tại.** Thiếu trường này thì Fusio ghim phiên bản action. `stability`: 0 experimental, 1 stable, 2 deprecated, 3 legacy. |
| Gỡ | `DELETE /backend/operation/{id}`, rồi action, rồi schema | Fusio chỉ xóa mềm. |
| Chạy thử action | `POST /backend/action/execute/{id}` | Có trong Fusio, **chưa kiểm**. Data platform có thể tự chạy thử SQL trên StarRocks thay cho endpoint này. |
| Lịch sử | `GET /backend/action/{id}/commit`, `GET /backend/schema/{id}/commit` | |

### 3.2 Cấp quyền cho một hệ thống

Các bước dưới đây đã chạy đạt 23/23 trong trang "Hệ thống kết nối" của PoC và trong `scripts/netserve_de_publish.py`.

| Việc | Gọi | Bẫy |
| --- | --- | --- |
| 1. Scope của hệ thống | `POST /backend/scope` `{"name":"bao-cao-x","operations":[{"operationId":279,"allow":true}]}` | |
| 2. User đại diện | `POST /backend/user` `{"roleId":<Consumer>,"status":1,"name":"svc-bao-cao-x","email":"…","password":<ngẫu nhiên>}` | Khi **tạo** user, Fusio bỏ qua `scopes` và chép scope của role. |
| 2b. Đặt scope cho user | `PUT /backend/user/{id}` `{"scopes":["bao-cao-x"]}` | Bắt buộc phải có bước này, vì lý do ở bước 2. |
| 3. App, lấy key/secret | `POST /backend/app` `{"userId":…,"status":1,"name":"bao-cao-x","url":"https://…","scopes":["bao-cao-x"]}`, rồi `GET /backend/app/{id}` | Thiếu `url` thì Fusio trả 500. `GET` luôn trả `appSecret`: data platform chỉ hiện secret một lần và không lưu lại. |
| Đổi danh sách API | `PUT /backend/scope/{id}` với danh sách `operations` mới | Có hiệu lực ngay, kể cả với token đang dùng. |
| Đổi secret | Tạo app mới cho cùng user, sau đó khóa app cũ | Fusio không có lệnh đổi secret. |
| Khóa app | `PUT /backend/app/{id}` `{"status":3,"metadata":{…}}`, rồi `DELETE /backend/app/{id}/token/{tokenId}` cho từng token còn hạn | Phải gửi `metadata`, nếu không Fusio chép `parameters` đè lên. Token cũ trả 401 ngay. |
| Cắt quyền cả hệ thống | Khóa mọi app như trên, rồi `PUT /backend/user/{id}` `{"status":2}` | |
| Xóa hẳn hệ thống | `PUT /backend/app/{id}` `{"scopes":[],"metadata":{…}}`, **rồi mới** `DELETE` app, user, scope | Scope còn gắn với app thì không xóa được, kể cả khi app đã xóa (mềm). App đã xóa thì không sửa được nữa, nên scope bị kẹt lại. |

### 3.3 Theo dõi

| Việc | Gọi |
| --- | --- |
| Log request | `GET /backend/log`, `GET /backend/log/{id}`, `GET /backend/log/error` |
| Thống kê | `GET /backend/statistic/requests_per_user`, `…/requests_per_operation`, `…/time_per_operation`, `…/errors_per_operation`, `…/most_used_apps`, `…/requests_per_ip` |
| Token đã cấp | `GET /backend/token`, `GET /backend/app/{id}` (danh sách `tokens`) |
| Ban của firewall | `GET /backend/firewall` |

### 3.4 Phía hệ thống khác (qua `https://netserve`)

| Việc | Gọi |
| --- | --- |
| Xin token | `POST /authorization/token`, `grant_type=client_credentials`, Basic `appKey:appSecret`. Token sống 172800 giây. |
| Gọi API | `GET /v1/…` kèm `Authorization: Bearer …` |
| Tự thu hồi token | `POST /authorization/revoke` |

Data platform **không** dùng các nhóm `/backend/connection/*` (trừ lúc dựng), `/backend/role`, `/backend/config`, `/backend/plan`.

---

## 4. Kiểm soát thông lượng

### 4.1 Rate của Fusio hoạt động thế nào

Rút ra từ mã nguồn (`Service/Rate/Limiter.php`, `Table/Rate/Allocation.php`, `Controller/Filter/*`):

1. **Chọn hạn mức.** Mỗi rate có các allocation. Mỗi allocation có thể gắn operation, user, plan, app, hoặc trạng thái đã xác thực; trường để trống nghĩa là áp cho tất cả. Fusio lấy các allocation khớp với request và dùng **một** rate có `priority` cao nhất.
2. **Đếm.** Fusio chạy `SELECT COUNT(*) FROM fusio_log WHERE user_id = ? AND date BETWEEN now - timespan AND now`. Câu đếm **không lọc theo operation hay app**. Với API public không có user, Fusio đếm theo IP.
3. **Thứ tự xử lý một request:** đếm, rồi Logger `INSERT` vào `fusio_log`, rồi mới chạy action. Request bị 429 không được ghi log nên không bị tính.
4. **Rate mặc định** áp cho mọi request đã xác thực: `Default` 3600 request/PT1H (priority 0). Riêng API public dùng `Default-Anonymous` 900/PT1H, đếm theo IP.

### 4.2 Kết quả đo (08/12)

Bài đo: rate 20 request/PT1M gắn cho một app thử, gọi `/lt/static` (action SQL `SELECT 1` trên StarRocks, do đợt đo tải tạo) từ `partner-net` qua netserve. App thử đã xóa sau khi đo.

| Kiểm | Kết quả |
| --- | --- |
| 25 request tuần tự | Đúng 20 request qua, từ request thứ 21 trả 429 |
| 60 request song song | 21 request qua (vượt 1). Đo lặp lại (mục 9 file so sánh, hạn mức 10, mở sẵn kết nối rồi thả cùng lúc): qua netserve 12 qua (10/10 lần), gọi thẳng vào Fusio 13–20/20 và 18–37/50, khi câu đếm chậm (1M dòng) 50/50. Số vượt xấp xỉ số tiến trình PHP đang ở giữa COUNT và INSERT. |
| Rate gắn riêng cho `/lt/static`, sau đó gọi `/v1/kpi/daily` 20 lần | `/lt/static` trả 429: **lượt gọi API khác bị tính chung** |
| Header | `RateLimit-Limit: 20`, `RateLimit-Remaining: -1` (có thể âm), `Retry-After: 900` (cố định). Body 429 có `title` là "Internal Server Error". |
| Sau loạt 39 response 429 | **IP bị khóa 5 phút**: `403 Your IP has sent to many requests`. Firewall coi 429 là một lỗi 4xx. |
| Tải lớn với rate cửa sổ `P1D` (đợt load test `lt-app` chạy cùng lúc) | 51 câu COUNT chạy song song, mỗi câu tới **75 giây**. MySQL dùng 1072% CPU, Fusio gần 0%. Chi phí đếm tăng theo số request trong cửa sổ. Với cửa sổ dài, MySQL chọn index `(tenant_id, ip, date)` thay vì `(tenant_id, user_id, date)` nên quét cả bảng log (`tenant_id` luôn NULL). Số đo đầy đủ ở mục 9 file so sánh: 1,7 req/s với 1M dòng/ngày. |

### 4.3 Hệ quả

- **Không đặt được hạn mức riêng cho từng API của một hệ thống.** Mọi API của cùng một user cộng chung vào một bộ đếm.
- **Không dùng được cửa sổ dài (giờ, ngày) ở lưu lượng lớn.** Mỗi request phải đếm lại toàn bộ log trong cửa sổ.
- **Hệ thống gọi vượt hạn mức sẽ bị khóa IP.** Khoảng 32 response 429 trong 2 phút là đủ để chuyển từ "chậm lại" thành "bị khóa 5 phút", và không gỡ sớm được.
- `Retry-After: 900` bảo bên gọi chờ 15 phút, dù cửa sổ có thể chỉ dài 1 phút.

**Kết luận:** không dùng Rate của Fusio làm cơ chế kiểm soát thông lượng. Chuyển việc này ra trước Fusio.

### 4.4 Mô hình đề xuất: 3 lớp

| Lớp | Kiểm soát | Đếm theo | Công cụ | Trạng thái |
| --- | --- | --- | --- | --- |
| 1. nginx (netserve) | Tốc độ + burst, số request đồng thời, allow-list IP, chặn khi hết quota | IP (mỗi hệ thống một IP cố định) | `limit_req`, `limit_conn`, `geo` | Đề xuất, **chưa chạy thử** |
| 2. Job quota của data platform | Quota theo ngày hoặc theo giờ | Hệ thống | Đọc số request định kỳ, hết quota thì chuyển IP sang trạng thái `over_quota` ở lớp 1 | Đề xuất |
| 3. StarRocks | CPU, bộ nhớ, số query đồng thời cho **toàn bộ** API | User `api_reader` | Resource group `rg_data_api` | **Đã có** (`starrocks/init/04-security.sql`) |

Fusio chỉ còn làm phần xác thực: token, scope, khóa và thu hồi.

**Ví dụ gói hạn mức** (số minh họa, cần chốt theo năng lực StarRocks):

| Gói | Tốc độ | Burst | Đồng thời | Quota ngày |
| --- | --- | --- | --- | --- |
| Thấp | 5 r/s | 10 | 2 | 50.000 |
| Vừa | 20 r/s | 40 | 5 | 500.000 |
| Cao | 50 r/s | 100 | 10 | không giới hạn |

### 4.5 Cấu hình nginx do data platform sinh ra (chưa chạy thử)

```nginx
# conf.d/fusio-plans.conf. Data platform sinh file này, rồi chạy: nginx -t && nginx -s reload
# IP -> gói. IP không có trong danh sách thì nhận "none" và bị chặn (allow-list).
geo $fusio_plan {
    default        none;
    10.10.1.21     low;          # bao-cao-x
    10.10.1.22     mid;          # ipms
    10.10.1.23     over_quota;   # đã hết quota hôm nay (job quota ghi vào)
}
# Mỗi gói một zone. Khóa đếm rỗng thì nginx không đếm ở zone đó.
map $fusio_plan $k_low  { low  $binary_remote_addr; default ""; }
map $fusio_plan $k_mid  { mid  $binary_remote_addr; default ""; }
map $fusio_plan $k_high { high $binary_remote_addr; default ""; }
limit_req_zone  $k_low  zone=req_low:10m  rate=5r/s;
limit_req_zone  $k_mid  zone=req_mid:10m  rate=20r/s;
limit_req_zone  $k_high zone=req_high:10m rate=50r/s;
limit_conn_zone $k_low  zone=conn_low:10m;
limit_conn_zone $k_mid  zone=conn_mid:10m;
limit_conn_zone $k_high zone=conn_high:10m;
limit_req_zone  $binary_remote_addr zone=fusio_token:10m rate=30r/m;
limit_req_status  429;
limit_conn_status 429;
```

```nginx
# Trong server 443 của netserve, thay cho "location /" hiện tại
location /v1/ {                        # quy ước: mọi API nghiệp vụ nằm dưới /v1/
    if ($fusio_plan = none)       { return 403; }
    if ($fusio_plan = over_quota) { return 429; }
    limit_req  zone=req_low  burst=10  nodelay;
    limit_req  zone=req_mid  burst=40  nodelay;
    limit_req  zone=req_high burst=100 nodelay;
    limit_conn conn_low 2;
    limit_conn conn_mid 5;
    limit_conn conn_high 10;
    error_page 429 = @throttled;
    proxy_pass $fusio;                 # giữ nguyên bộ proxy_set_header hiện có (X-Real-IP = $remote_addr)
}
location = /authorization/token {
    limit_req zone=fusio_token burst=10 nodelay;
    proxy_pass $fusio;
}
location @throttled {
    add_header Retry-After 1 always;   # over_quota: job ghi số giây tới lúc reset
    default_type application/json;
    return 429 '{"success":false,"message":"Too many requests"}';
}
location / { return 404; }             # chạy ngầm: không mở /backend, /consumer, /apps ra mạng hệ thống khác
```

Ghi chú:
- `limit_conn` chỉ đếm kết nối đang có request được xử lý. Với HTTP/2, mỗi request song song được đếm riêng. Vì vậy con số này xấp xỉ số request đồng thời.
- Đổi gói hoặc thêm hệ thống: sinh lại file, chạy `nginx -t`, rồi reload. Kết nối đang mở không bị cắt.
- Chặn `/backend` ở netserve sẽ khóa luôn giao diện Fusio từ `partner-net`. Ở phương án chạy ngầm thì đó là điều mong muốn.

### 4.6 Sửa phía Fusio (trong image tự build `fusio/Dockerfile`)

| Sửa | Lý do |
| --- | --- |
| `'fusio_firewall_codes' => [400, 401, 403, 404]` | Firewall chỉ đếm các mã này, nên 429 không còn dẫn tới khóa IP. Đã đối chiếu `handleClientErrorResponse`, **chưa chạy thử**. |
| `'fusio_firewall_ignoreip' => [<IP data platform>]` | Lỗi khi data platform đăng hàng loạt không làm khóa chính nó. |
| `'fusio_expire_token' => 'PT1H'` | Token của hệ thống khác sống 1 giờ thay vì 2 ngày. |
| Gỡ allocation của rate `Default`, và không tạo rate nào | Không có allocation khớp thì Fusio không chạy câu COUNT. **Đã đo:** 469 req/s, p50 99 ms (50 kết nối), so với 136 req/s ở `PT1H` và 1,8 req/s ở `P1D` (mục 9 file so sánh). Gỡ bằng `PUT /backend/rate/1` `{"allocation":[]}`. Lưu ý: `PUT` rate mà **không gửi** `allocation` cũng xóa sạch allocation. |
| Giữ job `fusio-harden` | Xóa hẳn connection System và che token trong log. |

### 4.7 Job quota (lớp 2)

1. Chạy mỗi 1–5 phút. Lấy số request trong ngày của từng IP, từ access log của netserve (rẻ nhất) hoặc từ `GET /backend/statistic/requests_per_user` của Fusio.
2. Hệ thống vượt quota: ghi IP vào nhóm `over_quota`, reload nginx, ghi nhật ký thao tác. Đến giờ reset thì trả IP về gói cũ.
3. Đây là quota mềm: có thể vượt tối đa lượng gọi trong một chu kỳ chạy job. Vì lớp 1 đã chặn tốc độ, lượng vượt này có trần (ví dụ gói Vừa, chu kỳ 1 phút: tối đa khoảng 1.200 request).

---

## 5. Việc còn lại trước khi chốt

1. Dựng thử cấu hình nginx ở mục 4.5 trên netserve. Đo lại 3 bài: burst, đồng thời, và allow-list. Kiểm header `Retry-After`.
2. Build lại image Fusio với các sửa ở mục 4.6. Kiểm rằng 429 không còn dẫn tới khóa IP.
3. ~~Đo tải Fusio khi không có rate~~ Đã đo (mục 9 file so sánh): khoảng 465 req/s, trần không do CPU. Còn phải tìm nút thắt: thử `innodb_flush_log_at_trx_commit=2` cho `fusio-mysql`, rồi thử pool kết nối hoặc PHP-FPM thay Apache prefork. So với FastAPI ở cùng tải.
4. Viết lớp ánh xạ ở mục 2 và 3, có xử lý lỗi giữa chừng (ví dụ tạo được operation nhưng gán scope lỗi) và đối soát định kỳ.
