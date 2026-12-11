# So sánh Fusio và Data API Platform (FastAPI)

*Bài toán: mở dữ liệu Lakehouse (StarRocks + Iceberg) thành API cho các hệ thống nội bộ khác. Người dùng của data platform tạo API từ SQL, quản trị cấp quyền cho từng hệ thống.*
*Cả hai đã dựng và chạy trên cùng stack PoC (OpenLDAP + Keycloak, proxy HTTPS netserve, CA nội bộ). Số liệu đo ngày 07–08/12/2026, trừ khi ghi khác.*

**Bối cảnh đã chốt (08/12):**
1. Mỗi hệ thống gọi API có **IP riêng, cố định**.
2. Nếu dùng Fusio thì **chỉ dùng API của Fusio**, chạy ngầm phía sau data platform (mục 8). Người dùng không đăng nhập giao diện Fusio.

## Tóm tắt

- **Fusio** có sẵn phần lõi của API management qua API: app key/secret, token, scope theo API, khóa app/thu hồi quyền có hiệu lực ngay, log và thống kê. Điểm yếu nằm ở **cơ chế hạn mức**: đếm từ bảng log, không nguyên tử, `Retry-After` cố định 15 phút, không giới hạn số request đồng thời. Thêm vào đó: token sống 2 ngày, log ghi nguyên token. Với IP riêng cho mỗi hệ thống, chuyện "bị chặn IP vạ lây sang hệ thống khác" không còn đáng kể.
- **Đo tải Fusio (08/12, mục 9):** hạn mức vượt khi gọi dồn (12/10 qua netserve, tới 37/10 khi gọi thẳng, 50/10 khi câu đếm chậm). Chi phí đếm tăng theo log: cửa sổ giờ với ~39k dòng làm thông lượng giảm 57%. Cửa sổ ngày với 1M dòng còn **1,7 req/s**, vì MySQL chọn sai index và quét cả bảng log. Muốn dùng Fusio thì phải **bỏ hẳn rate của Fusio**, kể cả rate mặc định.
- **Data API Platform** (FastAPI tự viết) làm chặt phần hạn mức (đo đúng 5/5 burst, 2/2 đồng thời), token 5 phút, đăng API có kiểm và chạy thử trước, API lưu trong Git. Đổi lại là **khoảng 4.800 dòng code tự bảo trì**.
- **Trong cả hai phương án, data platform vẫn phải tự làm phần lớn:** giao diện, soạn SQL, suy schema, chạy thử, quy trình đăng, quản lý hệ thống. Fusio chỉ thay được khoảng **1.100 dòng** (token, credential, hạn mức, usage), đổi lại phải vận hành thêm Fusio (PHP + MySQL) và viết code đồng bộ giữa hai database. Chi tiết ở mục 8.

---

## 1. Fusio làm tốt

| Điểm | Ghi chú |
| --- | --- |
| Có sẵn trọn bộ API management | Operation/action/schema, app, scope, user, role, đều có Backend API để điều khiển từ hệ thống khác. |
| Tạo API từ SQL | Action SQL chạy được với StarRocks. |
| App key/secret + OAuth2 client_credentials | Có sẵn, gồm cả đổi secret. |
| **Khóa/thu hồi có hiệu lực ngay** | Đã kiểm 07/12 (23/23 bước đạt): khóa app thì token cũ 401 ngay và không xin được token mới. Cắt scope thì token đang dùng 401 ngay. Thêm API thì token đang dùng gọi được ngay. |
| Đăng nhập SSO | Nối Keycloak qua OpenID Connect được (chỉ cần nếu người dùng vào giao diện Fusio). |
| Gói hạn mức (Plan/Rate) | Có, nhưng cơ chế đếm yếu (mục 2). |
| Cổng developer, sinh SDK | Bên gọi tự đăng ký, tự tạo app. Sinh SDK gọi dịch vụ bên ngoài. |
| Thống kê, log request, test runner | Có API thống kê theo operation/app. |
| Vòng đời API | Trạng thái experimental / stable / deprecated / legacy, header `Api-Version`. |
| Nhiều loại backend | Ngoài SQL còn HTTP, PHP, worker… |
| Có người phát triển và cộng đồng | Nâng cấp theo bản phát hành. |

## 2. Fusio chưa tốt

| Vấn đề | Bằng chứng / hậu quả | Mức độ với bối cảnh đã chốt |
| --- | --- | --- |
| **Hạn mức đếm từ bảng log, không nguyên tử** | Thứ tự filter trong `ActionController`: RequestLimit chạy `SELECT COUNT(*) FROM fusio_log WHERE tenant_id IS NULL AND user_id = ? AND date BETWEEN …`, sau đó Logger mới `INSERT` dòng log. Request đến cùng lúc cùng đếm trước khi có ai ghi, nên cùng lọt qua. Câu đếm không lọc theo API: hạn mức của một API bị tính cả lượt gọi API khác. **Đo 08/12 (mục 9), hạn mức 10:** gọi dồn qua netserve thì 12 qua (10/10 lần đo). Gọi thẳng vào Fusio thì tới 20/20 và 37/50 qua. Khi câu đếm chậm (1M dòng) thì 50/50 qua. | **Cao.** Không dùng được làm cơ chế kiểm soát thông lượng. Chuyển việc này sang nginx, cộng job quota. |
| **Chi phí đếm tăng theo log, có lúc quét cả bảng** | Mọi request đã xác thực đều chịu rate `Default` 3600/PT1H, nên luôn có câu COUNT. Mỗi request tốn 13 SELECT + 1 INSERT + 1 UPDATE trên MySQL của Fusio. Với `tenant_id` NULL (chạy 1 tenant), MySQL hay chọn index `(tenant_id, ip, date)`: không lọc được theo user và ngày, nên **quét cả bảng log**. **Đo 08/12** (buffer pool 1 GB, 50 kết nối): cửa sổ 1 giây được 415 req/s. Cửa sổ giờ (~39k dòng) được 177 req/s. Cửa sổ ngày (1M dòng) chỉ còn **1,7 req/s**, mỗi câu COUNT mất 2,4 giây khi máy rảnh và MySQL chiếm 11 core. | **Cao.** Phải bỏ mọi rate allocation của Fusio, kể cả `Default`/`Default-Anonymous`: theo mã nguồn, không có rate thì Fusio bỏ qua câu đếm. Cần đo lại sau khi bỏ. |
| Log chỉ xoay vòng mỗi tháng | Cron `log_rotate` chạy ngày 1 hằng tháng: chép cả `fusio_log` sang bảng lưu trữ rồi `DELETE` toàn bộ. Giữa hai lần xoay, bảng chứa log một tháng của mọi hệ thống (đo: 1M dòng ≈ 209 MB, chưa tính header thật). Mọi bộ đếm hạn mức cũng về 0 vào ngày 1. | Trung bình. Nên xoay theo ngày nếu vẫn giữ log trong Fusio. |
| `Retry-After` luôn 900 giây | `TooManyRequestsException('Rate limit exceeded', 60 * 15)`. Bên gọi được bảo chờ 15 phút dù vài giây sau đã gọi được. | Trung bình. |
| Không giới hạn số request đồng thời | Một hệ thống gọi song song có thể chiếm hết kết nối StarRocks. | **Cao.** Bù được bằng nginx (mục 8). |
| Firewall chặn IP khi nhiều lỗi 4xx | Ngưỡng 32 lần/2 phút thì chặn IP 5 phút. **429 cũng bị tính**: đo 08/12, sau 39 response 429 thì IP bị 403. Sửa bằng `fusio_firewall_codes`. Token endpoint từ chối khi quá 10 lỗi 4xx/phút. Đã gặp `400 Your IP has sent to many requests` khi đo hạn mức. Khi bị khóa, IP đó không xin được token và không gọi được backend API. Một loạt 429 đồng thời tạo **7 dòng khóa trùng nhau** cho cùng một IP (ghi khóa cũng không nguyên tử). | **Thấp**, vì mỗi hệ thống một IP: chỉ hệ thống làm sai bị chặn. Điều kiện: proxy phải chuyển đúng IP thật (PoC từng sai chỗ này, làm mọi request mang IP của proxy). |
| Token sống 2 ngày | `P2D` nằm cứng trong `configuration.php`, không có biến môi trường. | Trung bình. Khóa app vẫn cắt được ngay, nhưng token lọt ra ngoài mà không ai biết thì dùng được 2 ngày. Sửa được trong image tự build. |
| **Log ghi nguyên token** | `fusio_log` lưu cả header `Authorization: Bearer …`. | Cao. PoC đã thêm trigger che. |
| Connection "System" chỉ xóa mềm | Action SQL vẫn dùng được database của chính Fusio. | Cao nếu ai đó tạo được action trỏ vào nó. PoC xóa hẳn trong database. |
| Phân quyền trong giao diện Fusio phải tự siết | Scope không có dấu chấm tự mở thành mọi scope con; `backend.user` tự cấp được mọi quyền. | **Không còn liên quan** khi chạy ngầm: người dùng không vào Fusio. Nhưng token admin mà data platform dùng gọi Fusio có toàn quyền, phải giữ kỹ ở phía server. |
| Không chạy thử trước khi đăng, không cảnh báo thay đổi làm vỡ | Fusio đăng operation ngay khi tạo. | **Không còn liên quan**: data platform tự làm phần này trước khi gọi API của Fusio. |
| Định nghĩa API nằm trong database của Fusio | Khó đưa vào Git, khó so sánh khác biệt. | Trung bình. Data platform giữ bản gốc, Fusio chỉ là bản được đẩy sang. |
| Nâng cấp | Backend API có thể đổi giữa các bản lớn, làm vỡ phần tích hợp. | Trung bình. |
| Image chạy Apache prefork + mod_php | Mỗi request chiếm một tiến trình PHP. Tối đa 150 tiến trình, có keep-alive. **Đo 08/12:** 200 kết nối keep-alive ở 50 req/s thì p99 = 29 giây (kết nối xếp hàng tới hết bài đo). Với 100 kết nối thì p99 = 41 ms. | Trung bình. Đặt sau nginx (netserve đã làm) hoặc chuyển sang php-fpm, chỉnh số tiến trình theo RAM. |
| Xóa app không gỡ scope | Xóa app (xóa mềm) xong, xóa scope vẫn bị 409 "Scope is assigned to an app". | Thấp, nhưng lớp đồng bộ của data platform phải gỡ scope khỏi app trước khi xóa. |

## 3. Data API Platform (FastAPI) làm tốt

Đo trên `https://netserve:9443`, hệ thống thử `bao-cao-y` gọi từ mạng `partner-net`.

| Điểm | Bằng chứng |
| --- | --- |
| **Hạn mức chính xác** | Bộ đếm trong Redis, một script nguyên tử (tốc độ + burst + đồng thời + quota ngày). 20 request song song với burst 5: **đúng 5 qua**. 6 request song song với giới hạn 2: **đúng 2 qua**. |
| 429 có `Retry-After` đúng | Retry-After 1 giây, gọi lại sau 1 giây thì được. 429 không bao giờ dẫn tới khóa IP. |
| Giới hạn số request đồng thời theo hệ thống | Bảo vệ StarRocks khỏi một hệ thống gọi song song. |
| Token 5 phút, thu hồi có hiệu lực ngay | Tạm khóa hệ thống: 403 ngay. Thu hồi token: 401 ngay. Thu hồi credential: token cũ và secret cũ 401. Allow-list IP: 403 ngay. (Fusio cũng thu hồi ngay được; khác biệt là thời hạn token.) |
| Đổi credential không gián đoạn | Credential mới và cũ cùng dùng được trong thời gian chuyển tiếp. |
| Đăng có kiểm trước | Không có bước duyệt (bỏ theo yêu cầu). Lúc đăng kiểm cấu trúc, trùng path, chạy thử SQL với tham số mẫu. Bản SQL lỗi bị từ chối. Bản bỏ cột trả về cần người đăng xác nhận, có ghi audit. |
| Đăng an toàn | Ghi file nguyên tử, chờ **mọi worker** nạp xong mới báo thành công, lỗi thì trả file cũ. 5 giây từ lúc bấm đăng tới lúc chạy. |
| Một nguồn sự thật | API là file YAML (Git được) + lịch sử trong Postgres của chính nó. Không phải đồng bộ với hệ thống thứ hai. |
| Không lộ token | Usage không ghi header. Nhật ký thao tác chỉ ghi thêm, database chặn sửa/xóa. |
| Quyền với Keycloak tối thiểu | Portal chỉ quản lý client `sys-*`, không tạo được mapper nên không chế được claim. |
| Tối ưu cho StarRocks | Prepared statement, chặn khoảng ngày và `limit`, keyset, time travel Iceberg, CSV, cache Redis dùng chung, timeout khớp `query_timeout`. |
| Nhẹ, nhanh | Lớp bảo vệ thêm **~1,8 ms** p50. Container ~180 MB RAM dưới tải (đo 04/12). |

## 4. Data API Platform (FastAPI) chưa tốt

| Vấn đề | Mức độ / cách xử lý |
| --- | --- |
| **Phải tự bảo trì ~4.800 dòng code** | Rủi ro lớn nhất. Trong đó ~1.100 dòng là phần Fusio có sẵn (token/credential/hạn mức/usage), ~2.700 dòng là phần data platform nào cũng phải làm (mục 8). Mới có test end-to-end chạy tay. |
| Không có cổng tự phục vụ cho developer, không sinh SDK | Quản trị tạo hệ thống và gửi file bàn giao, kèm OpenAPI lọc theo API được cấp. |
| Chỉ một loại backend: SQL trên StarRocks | Muốn gọi HTTP, biến đổi dữ liệu phải viết thêm. |
| Chưa chạy nhiều bản portal | Các vòng nền chưa có khóa phân tán. Data API thì chạy nhiều bản được. |
| Phụ thuộc chặt vào Keycloak | Mỗi credential là một client Keycloak. Bản 26.x đã có hai thay đổi phải xử lý. |
| Chưa kiểm hết tình huống lỗi | Redis lỗi, portal chết giữa lúc đăng, tải lớn qua guard: đã thiết kế, **chưa đo**. |
| Chưa có mTLS, cảnh báo ra ngoài | |

---

## 5. Đối chiếu nhanh

| Tiêu chí | Fusio | FastAPI |
| --- | --- | --- |
| Token, app key/secret có sẵn | ✅ | ⚠️ tự làm, dựa trên Keycloak |
| Khóa/thu hồi có hiệu lực ngay | ✅ (đã kiểm) | ✅ (đã kiểm) |
| Thời hạn token | ⚠️ 2 ngày, sửa được bằng image riêng | ✅ 5 phút |
| Hạn mức chính xác khi gọi dồn | ❌ đếm từ log, không nguyên tử: đo 12/10 qua netserve, tới 37/10 khi gọi thẳng | ✅ đo đúng 5/5 |
| Chi phí kiểm hạn mức khi lưu lượng lớn | ❌ tăng theo số dòng log: 1,7 req/s với 1M dòng trong cửa sổ ngày | ✅ không phụ thuộc lịch sử (bộ đếm Redis); chưa đo dưới tải |
| Giới hạn số request đồng thời | ❌ (bù bằng nginx theo IP) | ✅ đo đúng 2/2 |
| `Retry-After` đúng | ❌ luôn 900 s | ✅ |
| Lỗi của một hệ thống ảnh hưởng hệ thống khác | ✅ không, vì mỗi hệ thống một IP | ✅ không |
| Allow-list IP theo hệ thống | ⚠️ chưa kiểm (bù bằng nginx) | ✅ |
| Log không chứa token | ❌ phải thêm trigger | ✅ |
| Kiểm + chạy thử trước khi đăng | — data platform tự làm | ✅ |
| Một nguồn sự thật cho định nghĩa API | ❌ hai database phải đồng bộ | ✅ |
| Cổng developer, SDK, nhiều loại backend | ✅ | ❌ |
| Dashboard thống kê | ✅ đầy đủ hơn | ⚠️ cơ bản |
| Thành phần phải vận hành thêm | Fusio (PHP) + MySQL | Redis + Postgres |
| Code tự viết, tự bảo trì | ~2.700 dòng + phần tích hợp Fusio | ~3.800 dòng (+ ~1.000 dòng giao diện chung) |

## 6. Nếu chọn FastAPI, cần làm trước khi lên thật

1. Test tự động cho guard (hạn mức, thu hồi) và quy trình đăng. Review bảo mật code.
2. Đo tải qua guard. Kiểm tình huống Redis/Postgres/Keycloak lỗi.
3. Khóa phân tán cho các vòng nền để chạy được 2 bản portal. Redis/Postgres có bản dự phòng.
4. Cảnh báo ra ngoài: API lỗi, credential sắp hết hạn, hệ thống bị 429 nhiều.
5. Chỉ định người chịu trách nhiệm code.

## 7. Nếu chọn Fusio, cần làm trước khi lên thật

1. Giữ job `fusio-harden`: xóa hẳn connection System, trigger che token trong log.
2. Proxy ghi đè `X-Real-IP` bằng IP thật của bên gọi.
3. Sửa `fusio_expire_token` (ví dụ `PT1H`) trong image tự build.
4. Đặt chặn burst và giới hạn kết nối đồng thời ở nginx theo IP (mục 8), không dựa vào hạn mức của Fusio.
5. **Bỏ mọi rate allocation của Fusio**, kể cả `Default` và `Default-Anonymous`, để Fusio không chạy COUNT trên `fusio_log` mỗi request (mục 9). Quota ngày do job của data platform đọc thống kê định kỳ. Sau khi bỏ, đo lại thông lượng.
6. MySQL của Fusio: buffer pool đủ lớn (PoC để 64 MB), xoay vòng `fusio_log` theo ngày thay vì theo tháng.
7. Đặt `fusio_firewall_codes` chỉ gồm các mã cần chặn (ví dụ 401, 403). Mặc định là danh sách rỗng, nghĩa là mọi 4xx, kể cả 429, đều bị tính.

---

## 8. Phương án: Fusio chạy ngầm phía sau data platform

```
Người dùng ──► Data platform (UI, SSO, soạn SQL, suy schema, chạy thử, quy trình đăng, quản lý hệ thống)
                    │  gọi Backend API của Fusio bằng tài khoản dịch vụ
                    ▼
Hệ thống khác ──► netserve (nginx: chặn burst + đồng thời theo IP) ──► Fusio (token, scope, log) ──► StarRocks
```

**Fusio thay được** (tương đương ~1.100 dòng trong bản FastAPI): token endpoint + app key/secret, kiểm token, scope theo API, khóa/thu hồi, log request, API thống kê.

**Data platform vẫn phải tự làm** (tương đương ~2.700 dòng trong bản FastAPI): giao diện, đăng nhập SSO và phân quyền của platform, soạn SQL + duyệt bảng/cột, suy tham số và schema, chạy thử, phát hiện thay đổi làm vỡ, quy trình đăng, quản lý hệ thống + file bàn giao, nhật ký thao tác.

**Phần mới phải viết thêm, chỉ có ở phương án Fusio:**
- Ánh xạ đối tượng: một API của platform thành operation + action + schema + scope trong Fusio; một hệ thống thành user + app + rate allocation.
- Đồng bộ giữa hai database. Xử lý lỗi giữa chừng, ví dụ tạo được operation nhưng gán scope lỗi. Đối soát định kỳ khi có người sửa thẳng trong Fusio.
- Chưa viết, nên chưa có số dòng. Ước lượng thô vài trăm dòng, cộng test.

**Bù điểm yếu hạn mức của Fusio bằng nginx:** vì mỗi hệ thống một IP, giới hạn theo IP gần như bằng giới hạn theo hệ thống:
- `limit_req` (tốc độ + burst) và `limit_conn` (số kết nối đồng thời, xấp xỉ số request đồng thời) theo `$remote_addr`.
- Mỗi gói hạn mức (Thấp/Vừa/Cao) là một zone riêng. Dùng `map` gán IP của từng hệ thống vào zone của gói.
- Data platform sinh file cấu hình này và reload nginx khi thêm hệ thống hoặc đổi gói.
- Hạn chế: không có quota ngày, đổi hạn mức phải reload, 429 của nginx không có `Retry-After` chuẩn, và hạn mức gắn với IP chứ không gắn với credential.

**So sánh công sức hai phương án:**

| | FastAPI | Fusio chạy ngầm |
| --- | --- | --- |
| Phần chung của data platform | ~2.700 dòng | ~2.700 dòng |
| Token / credential / hạn mức / usage | ~1.100 dòng tự viết (đã đo đúng) | Fusio có sẵn + cấu hình nginx sinh tự động + vá image |
| Tích hợp | Không có | Ánh xạ + đồng bộ hai database (chưa viết) |
| Thành phần vận hành | Redis + Postgres | Fusio (PHP) + MySQL + Postgres của platform |
| Độ chính xác hạn mức | Theo hệ thống, nguyên tử, có quota ngày | Theo IP ở nginx (đủ dùng khi IP riêng), quota của Fusio chỉ là mềm |

**Nhận định:** với IP riêng và Fusio chạy ngầm, phương án Fusio **khả thi**: phần lớn điểm yếu ở giao diện và phân quyền của Fusio không còn liên quan, điểm yếu về hạn mức bù được bằng nginx. Khác biệt thực sự còn lại:
- **FastAPI:** tự giữ ~1.100 dòng code nhạy cảm (token, hạn mức), nhưng chỉ có một nguồn sự thật và hạn mức chính xác theo hệ thống.
- **Fusio:** không phải tự viết phần token, nhưng thêm một hệ thống phải vận hành, một lớp đồng bộ giữa hai database, và các biện pháp vá ở mục 7.

Sau khi đo tải (mục 9): Fusio chỉ dùng được ở vai trò **xác thực + ghi log**. Toàn bộ hạn mức phải nằm ngoài Fusio (nginx + job quota), kể cả rate mặc định. Ngay cả khi không đếm, mỗi request vẫn tốn khoảng 15 câu lệnh trên MySQL của Fusio. Ở PoC, trần là ~415 req/s, khi MySQL dùng ~3 core.

Chọn theo năng lực đội: đội mạnh Python và muốn ít thành phần thì FastAPI. Muốn hạn chế code tự viết ở đường xác thực thì Fusio chạy ngầm, với điều kiện làm đủ mục 7 và đo lại sau khi bỏ rate.

---

## 9. Kết quả đo tải Fusio (08/12/2026)

**Cách đo:** API thử `GET /lt/static` có action SQL `SELECT 1` trên StarRocks, nên số đo chủ yếu là chi phí của chính Fusio. App và rate riêng cho bài đo, đã xóa sau khi đo. Gọi trong mạng Docker bằng k6 và script Python. Bắn dồn thì mở sẵn kết nối rồi thả cùng lúc. Máy 12 core, Fusio 7.2.1 (Apache prefork + PHP 8.4), MySQL 8.4. Script: [loadtest/fusio/](loadtest/fusio/).

**1. Vượt hạn mức khi gọi dồn** (hạn mức 10 request/PT1M, xóa log và khóa IP giữa các lần đo):

| Đường gọi | Bắn cùng lúc | Số request qua (mỗi lần đo) |
| --- | --- | --- |
| Qua netserve (nginx, TLS) | 20 | 12, 12, 12, 12, 12 |
| Qua netserve | 50 | 12, 12, 12, 12, 12 |
| Thẳng vào Fusio | 20 | 13 – 20 (3/5 lần cả 20 qua) |
| Thẳng vào Fusio | 50 | 18 – 37 |
| Thẳng, đã có 1M dòng log, còn 10 lượt (cửa sổ `P1D`) | 50 | 50, 50, 50 |
| Đối chứng: 15 request tuần tự | — | đúng 10, rồi 429 |

Số vượt xấp xỉ số tiến trình PHP đang ở giữa COUNT và INSERT cùng lúc. Qua nginx, kết nối tới Apache chỉ mở lúc bắn, nên chỉ ~10–12 tiến trình rảnh nhận ngay. Câu đếm càng chậm thì cửa sổ tranh chấp càng rộng. Gọi đều 200 req/s trong 50 giây với hạn mức 600/PT1M thì 604 qua (vượt ít).

**2. Chi phí câu đếm theo số dòng log** (50 kết nối liên tục, 30 giây, MySQL buffer pool 1 GB):

| Cửa sổ rate | Dòng log trong cửa sổ | req/s | p50 | p95 | CPU MySQL |
| --- | --- | --- | --- | --- | --- |
| `PT1S` (gần như không đếm) | ~0 | 415 | 110 ms | 200 ms | ~290% |
| `PT1H` | ~39.000 | 177 | 230 ms | 517 ms | 783% |
| `P1D` | 1.000.000 | **1,7** | **30 s** | 33 s | 1121% |

**Không có rate nào** (gỡ allocation của `Default`, nên Fusio dừng trước câu COUNT; buffer pool 64 MB; API `/perf/ping` cũng là `SELECT 1`; đo lại ngày 08/12):

| Kết nối liên tục | req/s | p50 | p95 | p99 | CPU trung bình Fusio / MySQL / StarRocks |
| --- | --- | --- | --- | --- | --- |
| 1 | 52 | 18 ms | 24 ms | 29 ms | 18% / 14% / 13% |
| 50 | 469 | 99 ms | 180 ms | 225 ms | 310% / 178% / 113% |
| 150 | 463 | 242 ms | 544 ms | 3,7 s | 319% / 177% / 120% |

Mỗi request: 12 SELECT + 1 INSERT + 1 UPDATE, **1 kết nối MySQL mới**, khoảng 1 lần fsync log InnoDB. Chi phí này cố định, không tăng theo lượng đã gọi. Trần khoảng 465 req/s và không tăng khi thêm kết nối. Ở trần, không thành phần nào hết CPU (máy 12 core), nên nút thắt nằm ở chỗ khác, chưa xác định: có thể là commit/fsync của MySQL, việc mở kết nối mới mỗi request, hoặc Apache prefork. Cùng điều kiện, rate cửa sổ `PT1M` được 375 req/s (MySQL 291%), `PT1H` (~59.000 dòng) 136 req/s (MySQL 703%), `P1D` (1M dòng) 1,8 req/s, p50 27 s.

Với buffer pool 64 MB (cấu hình PoC), cửa sổ `PT1H` được 135 req/s. Cửa sổ `P1D` **không có request nào xong** trong 30 giây, và một câu COUNT lúc máy rảnh mất 53 giây.

**3. Vì sao chậm:** Fusio gửi `SELECT COUNT(*) AS cnt FROM fusio_log WHERE (tenant_id IS NULL AND user_id = '…' AND date BETWEEN … AND …)`. Mọi dòng có `tenant_id` NULL, nên với cửa sổ dài MySQL chọn index `IDX_LOG_TID (tenant_id, ip, date)`. Index này không lọc được theo user, phải đọc cả bảng rồi tra từng dòng. Cùng câu đếm 1M dòng: 2,4 s theo plan MySQL chọn, 0,27 s khi ép dùng `IDX_LOG_TUD (tenant_id, user_id, date)`. Chạy `ANALYZE TABLE` không đổi được plan.

**4. Phát hiện khác:**
- Mỗi request tốn 13 SELECT + 1 INSERT + 1 UPDATE trên MySQL của Fusio (đo bằng `Com_*`), kể cả khi không vượt hạn mức.
- Thiếu header `User-Agent` thì Fusio trả 400.
- Sau ~33 response 429, IP bị khóa 5 phút. Mọi request sau đó nhận 403, kể cả xin token admin từ IP đó.
- 200 kết nối keep-alive vượt 150 tiến trình Apache, làm p99 = 29 s (mục 2, dòng Apache prefork).
