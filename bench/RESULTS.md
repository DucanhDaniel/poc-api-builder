# Một API của DAPI trả được bao nhiêu dữ liệu một lần? (benchmark 23/12/2026)

## Kết luận

1. **Ngưỡng đề xuất: mỗi response tối đa khoảng 25 MB JSON.**
   - Quy ra số dòng thì tùy độ rộng của bảng: bảng 50 cột trả được khoảng **17 000 dòng**, bảng 5 cột khoảng **350 000 dòng**.
   - Dữ liệu lớn hơn thì client kéo nhiều trang (cursor), hoặc xuất file bất đồng bộ (`?disposition=export`, mục 10).
   - Databricks cũng chọn mức 25 MB cho chế độ trả thẳng kết quả của họ: `INLINE` (chỉ JSON) tối đa 25 MiB, vượt quá thì
     query bị hủy. Kết quả lớn hơn thì dùng `EXTERNAL_LINKS`: client tải file từ cloud storage qua link, tối đa 100 GiB.
     Nguồn: [Execute a SQL statement](https://docs.databricks.com/api/statement-execution/v1/execute-statement) (API
     reference, mục `disposition`) và [Statement Execution API: Run SQL on warehouses](https://docs.databricks.com/aws/en/dev-tools/sql-execution-tutorial).
2. **Một request đơn lẻ:** pod 1 CPU / 1 GB trả được tới khoảng 270 MB JSON (bảng 50 cột, 200 000 dòng, mất 8,3 s). Lúc
   đó RAM đã sát trần. Tới 673 MB thì pod chết vì hết RAM. (Trước khi dựng theo lô; giờ cùng request đó
   RAM đỉnh khoảng 366 MB, mục 12.)
3. **Nhiều request lớn cùng lúc:**
   - **Tới 4 request:** chạy ổn.
   - **8 request với bảng 50 cột:** thời gian thất thường, mỗi request thường mất 8–22 s, có request tới 40 s.
   - **Từ 12 request:** pod bắt đầu từ chối bằng `503 BUSY`.
   - Ngưỡng ở mục 1 được tính cho 4 request lớn cùng lúc mỗi pod.
4. **Request nhỏ không bị request lớn kéo chậm theo:** khi có request lớn đang chạy, request 10 dòng chậm nhất khoảng 0,24 s.
5. **Cách đặt ngưỡng cho từng API mới:** lúc publish, chạy thử SQL lấy 1 000 dòng, đo xem mỗi dòng nặng bao nhiêu byte,
   rồi đặt `max_limit = 25 MB / số byte một dòng`. Kèm theo đó, đặt một trần cứng cho `max_limit`, vì hiện chưa có.
6. **Đã làm thử "ngân sách response" (mục 8):** mỗi process giữ tối đa khoảng 130 MB JSON đang dựng cùng lúc, và mỗi
   trang tối đa 25 MB. Kết quả:
   - **Không còn chết vì hết RAM:** 3 client mỗi client kéo 135 MB làm pod chết khi chưa có ngân sách; có ngân sách thì cả
     3 client kéo đủ dữ liệu, RAM chỉ lên 519 MB.
   - **Request nhỏ không còn bị kẹt:** không lỗi lần nào, chậm nhất 0,4 s.
   - **Cái giá phải trả:** khi pod bận, client cần nhiều dữ liệu phải kéo thêm trang và chờ thử lại, nên chậm hơn khoảng
     2 lần; tổng số dòng pod trả được giảm khoảng 27%.
7. **Đã làm xuất file bất đồng bộ (mục 10), client tự chọn:** cùng endpoint của API, thêm `?disposition=export`
   (như Databricks), không tự chuyển. Chạy thật trên stack (Ranger, EXECUTE AS người gọi): file trùng khớp kết quả gọi
   thẳng. Một StarRocks nên chạy **4–8 job cùng lúc**; nhiều hơn thì chậm đi. Job lớn làm query thường chậm theo (p95
   lên 3–4,6 s), nên cần tách tài nguyên cho export trước khi lên prod.
   - Đo thử ban đầu: StarRocks tự ghi file ra MinIO nhanh hơn trả JSON đồng bộ 2–20 lần, file nhỏ hơn nhiều, và kết quả
     673 MB (làm pod chết) chỉ mất 4–7 s.
   - Ở chế độ Ranger, không nên cho người dùng quyền ghi file, vì quyền đó cho phép chép dữ liệu ra S3 bất kỳ. Hướng đề
     xuất là đi qua bảng tạm (mục 9): người gọi ghi kết quả vào bảng tạm riêng của mỗi lần chạy, nên Ranger vẫn lọc dòng
     và che cột như thường. Sau đó một tài khoản xuất riêng ghi bảng đó ra S3. Đã thử đủ policy Ranger cho luồng này, và
     luồng chạy được.

## Đo trên máy nào

- Pod giả lập chạy bằng Docker trên máy local: **1 CPU, 1 GB RAM**, 1 process FastAPI. Code và cấu hình giống `dapi-api`:
  prepared statement, TLS tới StarRocks.
- StarRocks 3.5 chạy local, đọc bảng nội bộ. Hai bảng test:
  - **Bảng 5 cột** (số, ngày, chuỗi ngắn): 2 triệu dòng.
  - **Bảng 50 cột** (số, ngày giờ, chuỗi, trong đó 4 cột là chuỗi 128 ký tự): 500 000 dòng.
- Vì chưa có thông số pod thật trên prod, **các con số tuyệt đối gắn với cấu hình này**. Các tỷ lệ thì áp dụng được cho
  pod khác, ví dụ RAM gấp mấy lần dung lượng response, hay bao nhiêu MB mỗi giây trên một CPU.

**Thuật ngữ dùng trong báo cáo:**

| Từ | Nghĩa |
|---|---|
| Dung lượng JSON | Kích thước body response mà client nhận được |
| RAM đỉnh | RAM cao nhất của process FastAPI khi xử lý request, gồm cả khoảng 91 MB lúc không làm gì |
| OOM | Pod bị kill vì vượt 1 GB RAM. Request lỗi, các request khác đang chạy trên pod cũng lỗi theo |
| Đồng thời | Số request đang được xử lý cùng một lúc trên một pod |
| Trung vị (p50) | Một nửa số request nhanh hơn mức này |
| p95 | 95% request nhanh hơn mức này, gần với request chậm nhất |

## 1. Mỗi dòng nặng bao nhiêu?

| Bảng | JSON | JSON nén gzip | CSV |
|---|---|---|---|
| 5 cột | 72 byte/dòng | 19 byte/dòng | 46 byte/dòng |
| 50 cột | 1 404 byte/dòng | 595 byte/dòng | 1 046 byte/dòng |

Số byte mỗi dòng phụ thuộc gần như hoàn toàn vào số cột và độ dài chuỗi: hai bảng chênh nhau 20 lần. Vì thế ngưỡng nên
tính theo **MB**, rồi quy ra số dòng riêng cho từng API.

## 2. Một request lớn tốn bao nhiêu thời gian và RAM?

Mỗi lần gửi một request duy nhất, tăng dần số dòng. Các số ở mục 2–4 được đo **khi chưa bật** trần 25 MB và ngân
sách response (mục 8). Bật lên thì request lớn hơn 25 MB bị cắt thành nhiều trang.

| Request | Dung lượng JSON | Thời gian | RAM đỉnh |
|---|---|---|---|
| 5 cột, 100 000 dòng | 7 MB | 0,8 s | 125 MB |
| 5 cột, 500 000 dòng | 35 MB | 3,0 s | 261 MB |
| 5 cột, 1 triệu dòng | 70 MB | 6,0 s | 415 MB |
| 5 cột, 2 triệu dòng | 141 MB | 12,6 s | 769 MB |
| 50 cột, 10 000 dòng | 13 MB | 0,9 s | 162 MB |
| 50 cột, 50 000 dòng | 67 MB | 2,4 s | 371 MB |
| 50 cột, 100 000 dòng | 135 MB | 5,0 s | 570 MB |
| 50 cột, 200 000 dòng | 270 MB | 8,3 s | 1 033 MB (sát trần 1 GB) |
| 50 cột, 500 000 dòng | 673 MB | **OOM** | |

**Cách đọc bảng:**
- **RAM:** gấp **3,5–5 lần** dung lượng JSON. (Đo trước khi dựng theo lô; hiện còn 1–1,6 lần, xem mục 12.)
- **Tốc độ:** một CPU trả được khoảng **20–28 MB JSON mỗi giây** với bảng 50 cột, và khoảng 150 000 dòng mỗi giây với
  bảng 5 cột.
- **Thời gian đi đâu:** khoảng 60–70% là bước nhận và giải mã dữ liệu từ StarRocks. Phần còn lại phần lớn là bước dựng JSON.

## 3. Một request lớn có làm request nhỏ chậm theo không?

Trong lúc một request lớn đang chạy, cứ 50 ms gửi một request nhỏ (10 dòng). Lúc pod rảnh, request nhỏ mất khoảng 25 ms.

| Request lớn chạy cùng lúc | Request nhỏ: trung vị | Request nhỏ: chậm nhất |
|---|---|---|
| 50 cột, 10 000 dòng | 33 ms | 121 ms |
| 50 cột, 25 000 dòng | 29 ms | 235 ms |
| 50 cột, 50 000 dòng | 34 ms | 185 ms |
| 5 cột, 100 000 dòng | 23 ms | 128 ms |
| 5 cột, 500 000 dòng | 28 ms | 135 ms |

Request nhỏ gần như không bị ảnh hưởng. Bước dựng JSON của request lớn chạy riêng, không chặn các request khác.

## 4. Nhiều request lớn cùng lúc thì sao?

Gửi N request lớn cùng lúc. Request nào xong thì gửi ngay request tiếp theo, mỗi luồng gửi 3 request.

**Bảng 50 cột, 10 000 dòng mỗi request (13 MB):**

| Số request cùng lúc | Mỗi request mất (trung vị) | Request chậm (p95) | Cả pod trả được (dòng/s) |
|---|---|---|---|
| 1 | 0,6 s | 0,6 s | 17 200 |
| 2 | 1,1 s | 1,3 s | 17 500 |
| 4 | 2,7 s | 4,0 s | 13 600 |
| 8 | **7,6–21,7 s** (6 lần đo) | 12–40 s | 3 500–9 700 |
| 12 | | | 12/36 request bị từ chối `503 BUSY` |

**Bảng 50 cột, 25 000 dòng mỗi request (34 MB):**

| Số request cùng lúc | Mỗi request mất (trung vị) | Request chậm (p95) | Cả pod trả được (dòng/s) | RAM đỉnh |
|---|---|---|---|---|
| 2 | 2,2 s | 2,7 s | 21 300 | 303 MB |
| 4 | 5,1 s | 6,8 s | 18 600 | 409 MB |
| 6 | 6,9 s | 16,2 s | 16 900 | 554 MB |

**Bảng 5 cột, 100 000 dòng mỗi request (7 MB):**

| Số request cùng lúc | Mỗi request mất (trung vị) | Request chậm (p95) | Cả pod trả được (dòng/s) |
|---|---|---|---|
| 2 | 1,3 s | 1,5 s | 150 000 |
| 4 | 2,6 s | 3,4 s | 151 000 |
| 8 | 5,0–5,9 s (2 lần đo) | 8,2–8,4 s | 131 000–147 000 |

**Cách đọc:**
- **Tới 4 request cùng lúc:** pod chia CPU đều, thời gian tăng đúng theo số request. Đây là mức nên dùng để tính ngưỡng.
- **8 request bảng 50 cột cùng lúc:** kết quả dao động mạnh giữa các lần đo, do bước nhận dữ liệu từ StarRocks (xem phụ
  lục). Với bảng 5 cột, mức 8 vẫn ổn định.
- **Từ 12 request trở lên:** pod giữ tối đa 8 kết nối tới StarRocks. Request chờ kết nối quá 5 s thì bị từ chối bằng
  `503 BUSY`. Đây là đúng thiết kế, để pod không nhận quá sức.

## 5. Ngưỡng được tính thế nào?

```
RAM cho một request lớn          ≈ 5 × dung lượng JSON          (lấy mức cao nhất đo được)
RAM dành cho request             ≈ (1 024 − 91 MB nền) × 70%    ≈ 650 MB   (chừa 30% an toàn)
Cho phép 4 request lớn cùng lúc  ⇒  mỗi response ≤ 650 ÷ 4 ÷ 5 ≈ 32 MB  →  làm tròn xuống 25 MB
Thời gian ở 25 MB: khoảng 1,3 s khi chạy một mình, khoảng 5 s khi 4 request chia nhau 1 CPU
```

| Dữ liệu cần trả | Cách trả | Trạng thái |
|---|---|---|
| Một trang ≤ 25 MB JSON | Trả một lần, có cursor sang trang sau | Đã có. API cho màn hình (cần dưới 2 s) nên giữ trang ≤ 5–10 MB |
| Tổng lớn hơn, client đọc lần lượt | Kéo nhiều trang, hoặc stream CSV | Kéo nhiều trang: đã có. Stream: chưa làm |
| Hàng trăm MB trở lên | Xuất file bất đồng bộ ra S3/MinIO (`INSERT INTO FILES`) | Chưa làm |

Pod lớn hơn thì tính lại theo cùng công thức:
- RAM cần tăng theo số request lớn chạy cùng lúc.
- CPU tăng theo số process FastAPI, vì mỗi process chỉ dùng được khoảng 1 CPU.

## 6. Runtime xử lý một response như thế nào ([main.py](../dapi/app/main.py))

1. **Nhận dữ liệu từ StarRocks theo lô 1 000 dòng, các request xếp hàng lần lượt.** Nếu không xếp hàng, nhiều request
   cùng nhận dữ liệu sẽ giành nhau và tất cả cùng chậm, xem phụ lục.
2. **Dựng JSON/CSV thẳng từ dữ liệu nhận được.**
   - Kiểu dữ liệu được kiểm một lần cho mỗi cột, không tạo object cho từng dòng.
   - Từ 25/12: nhận lô 1 000 dòng nào thì dựng và giải phóng lô đó ngay, không gom cả trang (mục 12).
   - Kiểu cột lạ (ví dụ LARGEINT) thì dựng qua model Pydantic từng dòng, chậm hơn nhưng cho cùng kết quả.
3. **Bước dựng JSON/CSV chạy riêng,** không chặn các request khác.
4. **Cột có NULL trả `null`** trong JSON và ô trống trong CSV. Riêng cột dùng để phân trang thì NULL báo lỗi 500, vì
   không phân trang được theo giá trị NULL.
5. **Ngân sách response và trần trang 25 MB** (thử nghiệm, chi tiết ở mục 8). Request lớn bị thu nhỏ trang, kèm header
   `X-Page-Trimmed`, hoặc nhận `503 OVERLOADED` kèm `Retry-After` khi pod quá bận.
6. **Header `Server-Timing` ghi thời gian từng bước:** `db` (toàn bộ phần StarRocks), `exec` (StarRocks chạy query),
   `fetch` (nhận dữ liệu), `ser` (dựng JSON/CSV).

**Kiểm tra đúng output:**
- [golden.py](golden.py) so 16 trường hợp với một bản output chuẩn đã lưu: JSON và CSV, phân trang, cột đảo thứ tự, các
  kiểu dữ liệu khó, cột NULL. Kết quả giống từng byte, cả khi dùng và không dùng prepared statement.
- [null_check.py](null_check.py) kiểm riêng phần NULL trên dữ liệu thật: 14/14 đúng.
- Có một điểm cần biết: trong CSV, NULL và chuỗi rỗng đều thành ô trống, không phân biệt được.

## 7. Lỗi khác tìm thấy trong lúc đo

| Lỗi | Ảnh hưởng | Trạng thái |
|---|---|---|
| Ký tự `%` trong SQL bị nhân đôi thành `%%` | API có phép `id % 2` không publish được. Khi không dùng prepared statement, `'50%'` bị đổi thành `'50%%'` nên trả sai kết quả mà không báo lỗi | Đã sửa |
| Prepared statement làm mất phần micro giây của cột `DATETIME`, và in `FLOAT` thành `0.10000000149011612` | Sai lệch nhỏ về giá trị | Chưa sửa |
| Cache Redis lưu cả trang rất lớn | Một trang lớn có thể đẩy các trang khác ra khỏi cache | Nên bỏ qua cache với trang lớn hơn vài MB |
| `usage_event` chưa ghi số dòng, dung lượng, thời gian từng bước | Chưa theo dõi được ngưỡng trên prod | Nên thêm |
| StarRocks 3.5: `IF(cond, NULL, cột_VARBINARY)` báo lỗi cast | Lỗi của StarRocks, không phải DAPI | Dùng `CASE WHEN` thay thế |

## 8. Ngân sách response (thử nghiệm)

> **Từ 29/12/2026 DAPI không còn phân trang**, nên không còn thu nhỏ trang: kết quả quá 25 MB trả `422 RESULT_TOO_LARGE`,
> ngân sách tính theo byte thật đã dựng (không ước lượng trước) và hết chỗ thì trả `503 OVERLOADED`. Các số đo dưới đây là
> của cách cũ, chưa đo lại.

**Cách hoạt động** ([main.py](../dapi/app/main.py), hàm `plan_page`):

1. Mỗi process có **ngân sách 130 MB JSON** cho các trang đang dựng cùng lúc. Con số này lấy từ mục 5: khoảng 650 MB RAM
   chia cho hệ số 5.
2. Request đến thì tính **trang tối đa** = `limit × số byte mỗi dòng`. Số byte mỗi dòng ban đầu ước lượng theo kiểu cột,
   sau đó cập nhật theo các response thật.
3. Trang tối đa vượt **25 MB** thì cắt xuống còn 25 MB.
4. **Giữ chỗ** trong ngân sách theo trang tối đa, cộng 50% an toàn:
   - Đủ chỗ: chạy bình thường.
   - Không đủ chỗ: **thu nhỏ trang** cho vừa phần còn lại (LIMIT nhỏ hơn trong SQL).
   - Không đủ cả 1 000 dòng: trả **`503 OVERLOADED`** kèm `Retry-After: 1`, để client hoặc Envoy thử lại hoặc gửi sang pod khác.
5. Đọc xong dữ liệu thì **trả lại** phần đã giữ mà không dùng tới.
6. **Request nhỏ** (≤ 1 000 dòng) không giữ chỗ và không bao giờ bị từ chối vì ngân sách.
7. Trang bị thu nhỏ có header `X-Page-Trimmed` (`cap` = chạm trần 25 MB, `load` = pod đang bận) và vẫn có `next_cursor`.
   Từ 24/12 mọi API đều phải có khóa phân trang (`pagination.key`), nên trang nào cũng thu nhỏ được; không còn
   trường hợp trả `400 RESPONSE_TOO_LARGE`.

**Cách đo (E5):** nhiều client chạy cùng lúc, mỗi client cần đủ N dòng. Trang bị thu nhỏ thì client kéo tiếp bằng
cursor; nhận `503` thì chờ `Retry-After` rồi thử lại. Song song có một client gửi request nhỏ (10 dòng) mỗi 50 ms.
Mỗi client làm 3 việc (phép thử 3: 2 việc).

**Phép thử 1: 8 client.** 4 client cần 34 MB (25 000 dòng 50 cột), 2 client cần 13 MB (10 000 dòng 50 cột), 2 client
cần 7 MB (100 000 dòng 5 cột).

| | Không có ngân sách | Có ngân sách |
|---|---|---|
| Client cần 34 MB, xong trong (trung vị) | 8,0 s | 17,6 s |
| Client cần 13 MB | 5,0 s | 9,1 s |
| Client cần 7 MB | 2,9 s | 3,2 s |
| Việc bị lỗi | 0 | 0 |
| Tổng số dòng pod trả được | 26 400 dòng/s | 19 200 dòng/s |
| RAM đỉnh | 586 MB | 635 MB |
| Request nhỏ: chậm nhất / số lần lỗi | **5,0 s** / 2 | 0,4 s / 0 |

**Phép thử 2: 12 client.** 8 client cần 34 MB, 4 client cần 7 MB.

| | Không có ngân sách | Có ngân sách |
|---|---|---|
| Client cần 34 MB, xong trong (trung vị) | 13,1 s | 20,4 s |
| Client cần 7 MB | **cả 12 việc lỗi** (`503 BUSY`: hết kết nối StarRocks) | 20,1 s, không lỗi |
| Tổng số dòng pod trả được | 11 000 dòng/s | 23 500 dòng/s |
| RAM đỉnh | 723 MB | 767 MB |
| Request nhỏ: chậm nhất / số lần lỗi | **8,5 s** / 3 | 3,4 s / 0 |

**Phép thử 3: 3 client, mỗi client cần 135 MB** (100 000 dòng 50 cột).

| | Không có ngân sách | Có ngân sách |
|---|---|---|
| Kết quả | **Pod chết vì hết RAM**, cả 6 việc lỗi | Cả 6 việc xong, mỗi việc 6 trang, trung vị 18,1 s |
| RAM đỉnh | vượt 1 GB | 519 MB |

**Cách đọc:**
- **Ngân sách chặn được kiểu chết nguy hiểm nhất.** Chỉ cần vài client xin trang lớn là pod chết, kéo theo mọi request
  khác (phép thử 3). Có ngân sách thì các client đó vẫn lấy đủ dữ liệu, chỉ là theo nhiều trang hơn.
- **Request nhỏ được bảo vệ.** Không có ngân sách, request nhỏ có lúc chờ 5–8 s, và client cần 7 MB có thể bị bỏ đói
  hoàn toàn (phép thử 2). Có ngân sách thì request nhỏ không lỗi lần nào.
- **Cái giá:** khi pod bận, client cần nhiều dữ liệu chậm hơn khoảng 2 lần, vì phải kéo thêm trang và chờ thử lại. Ở tải
  vừa (phép thử 1), tổng số dòng pod trả được giảm khoảng 27%.
- **Request nhỏ vẫn có lúc chậm tới 3,4 s ở phép thử 2.** Lý do không nằm ở ngân sách: 8 kết nối StarRocks của pod bị
  request lớn giữ hết, nên request nhỏ phải chờ kết nối.

**Có thể chỉnh để đỡ chậm** (chưa đo):
- **Nới ngân sách.** RAM đỉnh đo được chỉ 519–767 MB, còn cách trần 1 GB khá xa. Có thể giảm hệ số an toàn từ 1,5
  xuống 1,2, hoặc tăng ngân sách lên khoảng 160 MB.
- **Chờ ngắn trong pod trước khi trả `503`,** ví dụ vài trăm ms, thay vì để client ngồi chờ cả 1 s `Retry-After`.
- **Dành riêng 1–2 kết nối StarRocks cho request nhỏ.**
- **Đo số byte mỗi dòng lúc publish.** Hiện lần gọi đầu tiên dùng ước lượng theo kiểu cột, với bảng 50 cột ước lượng
  thừa khoảng 30% so với thật.

**Thay đổi với client:** trang có thể ít dòng hơn `limit` dù vẫn còn dữ liệu. Client phải kéo tiếp theo `next_cursor`
cho tới khi `has_more=false`, không được coi "ít hơn `limit`" là đã hết. Điểm này cần ghi rõ trong tài liệu API.

## 9. Khi nào chuyển sang chạy bất đồng bộ (phân tích trước khi làm)

> Đã chốt khác đề xuất dưới đây: **không tự chuyển**. Client chọn bằng tham số `disposition` (mục 10). Phần này giữ
> lại vì nó giải thích vì sao cần xuất file, và các phép đo bảng tạm.

Trần 25 MB giữ cho **từng trang** an toàn, nhưng không giới hạn **tổng dữ liệu** client kéo về. Client cần 2 GB phải
gọi khoảng 80 trang, kéo theo hai vấn đề:
- **StarRocks chạy lại query ở mỗi trang.** Với query có JOIN, GROUP BY, hoặc ORDER BY trên bảng Iceberg lớn, mỗi trang
  tính lại gần như từ đầu.
- **Pod bị chiếm lâu:** khoảng 100 s CPU cho riêng một client.

Xuất file bất đồng bộ (`INSERT INTO FILES` ra S3/MinIO) chỉ chạy query một lần, và StarRocks tự ghi file song song.

**Ba tín hiệu để quyết định chuyển:**

| Tín hiệu | Biết lúc nào | Độ tin cậy |
|---|---|---|
| Số trang và số byte client đã kéo (cursor mang theo) | Trong lúc kéo trang | Chắc chắn, không cần ước lượng |
| Query chạy quá N giây, ví dụ 10 s | Trong lúc chạy | Chắc chắn |
| Tổng dung lượng dự kiến = số dòng ước lượng của query khi bỏ LIMIT (`EXPLAIN`) × số byte mỗi dòng | Trước khi chạy | Chỉ để gợi ý. Thường sát, nhưng có trường hợp lệch 64 lần (`LIKE`) hoặc chỉ bằng 1/100 thật (`HAVING`), xem [explain_probe.py](explain_probe.py) |

**Tiền lệ:** Databricks và BigQuery đều cho request chờ một khoảng có giới hạn. Quá thời gian thì trả mã job, query
vẫn chạy tiếp, client hỏi trạng thái sau.
- Databricks: `wait_timeout` 5–50 s, `on_wait_timeout=CONTINUE`
  ([Statement Execution](https://docs.databricks.com/api/statement-execution/v1/statement-execution)).
- BigQuery: `jobs.query` mặc định chờ 10 s, sau đó trả `jobComplete=false`
  ([jobs.query](https://docs.cloud.google.com/bigquery/docs/reference/rest/v2/jobs/query)).

**Ngưỡng đã chốt** (24/12, thay mốc 250 MB ước tính trước đây; bản cho admin:
[Quy tắc mở API](<../docs/Quy tắc mở API - đồng bộ hay bất đồng bộ.md>)):

| Tổng dữ liệu client cần | Cách trả | Cơ sở |
|---|---|---|
| ≤ 25 MB (1 trang) | Đồng bộ | Hòa hoặc thắng xuất file ở mọi phép đo một trang |
| 25–75 MB (2–3 trang) | Xuất file nếu mỗi trang StarRocks chạy ≥ 0,5 s hoặc dòng ≤ 200 byte; còn lại đồng bộ | Phí cố định của một job là 0,5 s (E6a) |
| > 75 MB (từ 4 trang) | Xuất file | Hòa ở 3 trang (50 cột), nhanh hơn 3–5 lần ở 6 trang (5 cột) |

**Thứ tự làm đề xuất:**
1. Thêm endpoint xuất file riêng, ví dụ `POST /v1/<api>/export`.
2. Tính số trang theo cursor: vượt 10 trang thì response kèm gợi ý dùng endpoint xuất file, vượt 20 trang thì từ chối
   và trả link sang endpoint đó.
3. Tự chuyển theo thời gian, kiểu Databricks/BigQuery.
4. Dùng `EXPLAIN` để từ chối sớm những query chắc chắn rất lớn.

### Đo thử xuất file ([export_probe.py](export_probe.py))

StarRocks chạy `INSERT INTO FILES` ghi kết quả ra MinIO (chạy local, cùng máy). Client tải file qua link ký sẵn có hạn
15 phút. So sánh với trả JSON đồng bộ qua DAPI (mục 2).

| Kết quả | JSON đồng bộ qua DAPI | Parquet (zstd): ghi / dung lượng / tải | CSV: ghi / dung lượng / tải |
|---|---|---|---|
| 50 cột, 10 000 dòng | 0,9 s, 13 MB | 1,6 s / 5 MB / < 0,1 s | 0,3 s / 10 MB / 0,1 s |
| 50 cột, 100 000 dòng | 5,0 s, 135 MB | 2,4 s / 50 MB / 0,3 s | 1,0 s / 100 MB / 0,5 s |
| 50 cột, 500 000 dòng | **pod chết vì hết RAM** (673 MB) | 7,0 s / 235 MB / 1,1 s | 4,2 s / 502 MB / 2,3 s |
| 5 cột, 100 000 dòng | 0,8 s, 7 MB | 0,1 s / 2 MB / < 0,1 s | 0,1 s / 4 MB / < 0,1 s |
| 5 cột, 1 triệu dòng | 6,0 s, 70 MB | 0,4 s / 11 MB / 0,1 s | 0,4 s / 44 MB / 0,2 s |
| 5 cột, 2 triệu dòng | 12,6 s, 141 MB | 0,8 s / 21 MB / 0,1 s | 0,6 s / 89 MB / 0,4 s |

**Cách đọc:**
- **Xuất file nhanh hơn trả JSON đồng bộ 2–20 lần,** và kết quả 673 MB (làm pod chết) chỉ mất 4–7 s. Lưu ý:
  StarRocks local được dùng mọi CPU của máy, còn pod DAPI chỉ có 1 CPU. Đọc bảng Iceberg thật thì cả hai cách đều
  chậm hơn như nhau ở phần đọc.
- **File nhỏ hơn nhiều:** Parquet bằng 15–35% dung lượng JSON, CSV bằng 63–75%.
- **Tải về qua link đạt 80–220 MB/s,** nhưng đây là tải trong cùng máy. Qua mạng thật thì phụ thuộc đường truyền.
- **Ca 10 000 dòng Parquet mất 1,6 s,** nhiều khả năng do là lần ghi đầu tiên. Các ca nhỏ khác chỉ mất 0,1–0,3 s.
- Mỗi kết quả ra **một file**. StarRocks tự chia file khi lớn hơn mức cấu hình (`target_max_file_size`).
- **Hệ quả cho ngưỡng:** với client cần lấy hết dữ liệu, xuất file đã có lợi ngay khi kết quả vượt một trang (25 MB).
  Không cần chờ tới 250 MB như ước tính ở trên. Điều kiện là giải được vấn đề quyền dưới đây.

**Khóa truy cập S3 viết trong SQL không bị lộ:** audit log của StarRocks ghi `"aws.s3.secret_key" = "***"`, và không
file log nào của FE hay BE chứa khóa thật.

**Vấn đề quyền ở chế độ Ranger (chặn việc dùng ngay):**
- User `data_viewer` (SELECT được view `api_views.v_kpi_daily_by_province`) chạy `INSERT INTO FILES` từ chính view đó bị
  từ chối: `you need ... the INSERT privilege(s) on TABLE table_function_table`.
- StarRocks kiểm quyền INSERT trên bảng giả `table_function_table` **trước** khi kiểm SELECT trên bảng nguồn.
- Nếu cấp quyền này cho người dùng (vì DAPI chạy dưới danh tính người gọi, EXECUTE AS), thì người dùng có tài khoản
  StarRocks riêng có thể tự viết `INSERT INTO FILES`, ví dụ trong SQL Lab của SSA, để **chép mọi dữ liệu họ đọc được
  ra một S3 bất kỳ do họ chỉ định**, vì địa chỉ và khóa S3 nằm ngay trong câu SQL. Đây là đường lọt dữ liệu ra ngoài.
- Các hướng xử lý, cần chọn trước khi làm:

| Hướng | Ưu | Nhược |
|---|---|---|
| Cấp quyền trên `table_function_table` cho người dùng | Giữ được kiểm quyền và lọc dòng/che cột của Ranger theo từng người | Mở đường lọt dữ liệu như trên, trừ khi chặn được đích ghi (chưa rõ StarRocks có cho chặn không) |
| Tài khoản dịch vụ riêng chạy xuất file. DAPI kiểm quyền của người gọi trước bằng `EXPLAIN` dưới danh tính họ | Người dùng không có quyền ghi file | Mất lọc dòng/che cột của Ranger theo người gọi: tài khoản dịch vụ thấy hết |
| DAPI tự đọc kết quả (dưới danh tính người gọi) rồi ghi Parquet lên S3, chạy ở pod xuất file riêng | Không cần quyền mới, giữ nguyên Ranger | Chậm hơn nhiều: khoảng 20 MB/s mỗi CPU như mục 2, thay vì StarRocks ghi song song |

Đã thử cấp quyền `table_function_table` trên Ranger (resource `*.*.table_function_table`, quyền insert): cấp cho tài
khoản nào thì tài khoản đó xuất được. Vì vậy chỉ nên cấp cho tài khoản xuất của DAPI, như hướng thứ tư dưới đây.

**Hướng thứ tư: qua bảng tạm** (đề xuất nên chọn; đã thử quyền trên Ranger, chạy được):

```
1. Kết nối của NGƯỜI GỌI (dapi_runner, EXECUTE AS <người gọi>):
     CREATE TABLE dapi_tmp.`<người gọi>@<api>@<job>` AS SELECT <SQL của API>
     → Ranger kiểm SELECT, lọc dòng, che cột theo người gọi. Bảng tạm chỉ chứa đúng những gì người đó được xem.
2. Kết nối KHÁC của tài khoản dịch vụ dapi_exporter:
     INSERT INTO FILES(<đích S3 cố định trong cấu hình DAPI>) SELECT * FROM dapi_tmp.`<người gọi>@<api>@<job>`
     DROP TABLE dapi_tmp.`<người gọi>@<api>@<job>` FORCE
3. DAPI trả link tải có hạn. File trên S3 tự xóa sau 1 ngày (luật lifecycle của bucket).
```

- **Phải dùng kết nối khác ở bước 2.** StarRocks bắt buộc `EXECUTE AS ... WITH NO REVERT`: session đã nhận danh tính người
  khác thì không quay lại được cho tới khi đóng ([EXECUTE AS](https://docs.starrocks.io/docs/sql-reference/sql-statements/account-management/EXECUTE_AS/)).
  DAPI vốn đã giữ pool kết nối riêng cho từng danh tính, nên chỉ cần thêm một pool cho `dapi_exporter`.
- **Thêm một điểm lợi:** query chỉ chạy một lần (bước 1), nên toàn bộ kết quả lấy từ cùng một thời điểm.

**Đặt tên bảng tạm: mỗi lần chạy một bảng**
- Mỗi lần gọi (mỗi job) ghi vào một bảng riêng, nên các request song song **không tranh chấp nhau**: khác API, cùng API,
  hay cùng một người gọi hai lần cũng vậy.
- Không đặt tên chỉ theo API: hai người (hoặc một người hai lần) cùng gọi một API sẽ ghi đè bảng của nhau.
- Tên gồm người gọi, API và mã job, ví dụ `cuong.le@kpi_daily@8b715405...`: nhìn vào là biết của ai, API nào, và Ranger
  phân quyền được theo tên (dưới đây).
- Phân cách bằng `@` vì tên user không bao giờ chứa `@` (DAPI chỉ nhận uid dạng `USERNAME_RE` trong
  [main.py](../dapi/app/main.py)). Nếu dùng `__` thì quyền của user `a` (mẫu `a__*`) sẽ khớp cả bảng của user `a__b`.

**BigQuery xử lý bảng tạm thế nào:** mỗi query ghi kết quả vào một bảng tạm riêng trong một dataset ẩn của chính người
chạy, tên ngẫu nhiên, sống khoảng 24 giờ. Chỉ người chạy query đọc được bảng đó, và không chia sẻ được cho ai khác. Các
trang sau đọc từ bảng này, không chạy lại query
([cached results](https://cloud.google.com/bigquery/docs/cached-results),
[writing results](https://cloud.google.com/bigquery/docs/writing-results)). DAPI làm giống vậy: một bảng cho mỗi job,
chỉ người gọi đọc được, và bảng bị xóa sau khi xuất xong.

**Policy Ranger** (thử bằng [tmp_table_probe.py](tmp_table_probe.py), tạo rồi tự xóa policy thử):

| Policy | Áp lên | Cho ai | Quyền |
|---|---|---|---|
| Tạo bảng | database `dapi_tmp` | nhóm `public` (mọi người) | create table |
| Bảng của mình | `dapi_tmp`, bảng `{USER}@*`, mọi cột | nhóm `public` | select, insert, drop, alter |
| Tài khoản xuất đọc bảng tạm | `dapi_tmp`, mọi bảng, mọi cột | `dapi_exporter` | select, drop |
| Tài khoản xuất ghi file | bảng giả `table_function_table` | `dapi_exporter` | insert |

`{USER}` được Ranger thay bằng tên người đang chạy câu lệnh (dưới EXECUTE AS là người gọi), nên **hai policy là đủ cho mọi
người**, không phải thêm policy cho từng người.

**Kết quả thử** (StarRocks local, chế độ Ranger; `data_viewer` bị lọc dòng `id <= 100` và che cột `s` trên bảng nguồn):

| Bước | Ai | Kết quả |
|---|---|---|
| Tạo bảng tạm của mình bằng CTAS | `data_viewer`, `api_reader` | Được |
| Đọc bảng của mình | `data_viewer` | Được: **100 dòng, cột `s` toàn NULL**. Lọc dòng và che cột của Ranger đã áp lúc CTAS |
| Đọc bảng của mình | `api_reader` (không bị lọc) | Được: 1 000 dòng, cột `s` đủ |
| Đọc, ghi vào, xóa bảng của người khác | `data_viewer`, `api_reader` | Bị chặn |
| Liệt kê `dapi_tmp` | `data_viewer` | Chỉ thấy bảng của mình |
| Tự xuất file ra S3 (`INSERT INTO FILES`) | người dùng | Bị chặn: người dùng không tự chép dữ liệu ra ngoài được |
| Đúng luồng thật: `dapi_runner` + `EXECUTE AS 'cuong.le'` rồi CTAS | `cuong.le` (tên có dấu chấm) | Được |
| `dapi_runner` tự đọc bảng tạm (không EXECUTE AS) | `dapi_runner` | Bị chặn |
| Đọc bảng nguồn | `dapi_exporter` | Bị chặn: tài khoản xuất chỉ thấy bảng tạm |
| Đọc, xuất ra MinIO, rồi xóa bảng tạm | `dapi_exporter` | Được |
| Dùng `{OWNER}` (chủ bảng) thay cho quy ước tên | `data_viewer` | **Không chạy**: tạo được nhưng không đọc được bảng mình vừa tạo. Plugin Ranger của StarRocks không báo chủ bảng cho Ranger, nên phải phân quyền theo tên |

**Lỗ còn lại:** quyền tạo bảng trong StarRocks nằm ở mức database, nên người có SQL trực tiếp (SQL Lab) tạo được bảng
**mang tên người khác**, ví dụ `data_viewer` tạo `api_reader@...`. Họ không đọc được bảng đó sau khi tạo, nên không lộ
dữ liệu. Điều xấu nhất họ làm được là cài sẵn một bảng giả để người kia đọc nhầm. Cách chặn:
- Mã job là UUID ngẫu nhiên, không đoán trước được.
- DAPI dùng `CREATE TABLE` (không có `IF NOT EXISTS`): nếu bảng đã tồn tại thì báo lỗi, DAPI lấy mã job khác. Tài khoản
  xuất chỉ xuất đúng bảng mà DAPI vừa tạo trong job đó.
- Bảng rác: đặt hạn mức dung lượng cho database (`ALTER DATABASE dapi_tmp SET DATA QUOTA ...`), và chạy một job định kỳ
  bằng `dapi_exporter` để xóa bảng cũ hơn vài giờ.

**Chi phí ghi hai lần** (đo bằng root, Parquet zstd):

| Kết quả | Xuất thẳng | Bảng tạm + xuất | Gấp | JSON đồng bộ qua DAPI |
|---|---|---|---|---|
| 50 cột, 100 000 dòng (135 MB JSON) | 2,1 s | 3,9 s | 1,9× | 5,0 s |
| 50 cột, 500 000 dòng (673 MB JSON) | 5,2 s | 10,8 s | 2,1× | pod chết vì hết RAM |
| 5 cột, 2 triệu dòng (141 MB JSON) | 0,9 s | 2,5 s | 2,9× | 12,6 s |
| 5 cột, 1 triệu dòng (70 MB JSON) | 0,4 s | 1,5 s | 4,2× | 6,0 s |

Đi qua bảng tạm chậm hơn xuất thẳng 2–4 lần, nhưng vẫn nhanh hơn trả JSON đồng bộ (ở ca 50 cột, 100 000 dòng thì chỉ
nhanh hơn một chút), và không làm pod chết. Trên prod chạy shared-data, bảng tạm cũng nằm trên object storage, nên chi
phí ghi có thể khác local.

**Vì sao không cho mọi request đi qua bảng tạm như BigQuery:** tạo bảng tạm có một phí cố định, dù kết quả nhỏ.

| Kết quả | SELECT thẳng | Tạo bảng tạm (CTAS) | Đọc lại từ bảng tạm |
|---|---|---|---|
| 5 cột, 10 dòng | 0,01 s | 0,28 s | 0,01 s |
| 5 cột, 1 000 dòng | 0,02 s | 0,29 s | 0,01 s |
| 5 cột, 100 000 dòng | 0,11 s | 0,34 s | 0,10 s |
| 50 cột, 10 000 dòng | 0,21 s | 0,73 s | 0,28 s |

(Trung vị 5 lần, thời gian StarRocks báo.) Nhiều request cùng tạo bảng thì chậm thêm, vì mỗi lần là một lệnh DDL đi qua FE:

| Số lệnh tạo bảng cùng lúc (1 000 dòng) | Mỗi lệnh (trung vị / chậm nhất) | Tổng số bảng tạo được |
|---|---|---|
| 1 | 0,20 s / 0,21 s | 2,2 bảng/s |
| 8 | 0,59 s / 1,34 s | 6,4 bảng/s |
| 16 | 1,40 s / 2,06 s | 6,8 bảng/s |

Số bảng/s ở đây tính cả thời gian gọi `docker exec`, nên trần thật cao hơn, nhưng vẫn ở mức vài chục bảng/s. Con số đó quá
thấp nếu mỗi request API đều tạo một bảng. BigQuery làm được vì kết quả của họ vốn được ghi ra kho lưu trữ trong lúc chạy
query, gần như không tốn thêm. Vì vậy DAPI chỉ đi qua bảng tạm khi kết quả lớn.

**Nếu bảng đã tạo sẵn thì sao:** mỗi API có sẵn một bảng kết quả, thêm cột mã job và người gọi. Mỗi request chỉ còn một
lệnh `INSERT`, không còn lệnh tạo bảng. Đo bằng kết nối giữ sẵn như DAPI chạy, mỗi lần 1 000 dòng 5 cột, mỗi mức 12 s:

| Số request cùng lúc | INSERT vào bảng có sẵn: số lần/s, thời gian ghi | Đọc lại phần của job | CTAS bảng mới: số lần/s, thời gian ghi |
|---|---|---|---|
| 1 | 9,8/s, 0,09 s | 0,01 s | 4,8/s, 0,20 s |
| 8 | 20,7/s, 0,15 s | 0,28 s | 13,6/s, 0,55 s |
| 16 | 18,4/s, 0,13 s | 0,73 s | 13,5/s, 1,11 s |
| 32 | 18,1/s, 0,14 s (p95 0,77 s) | 1,6 s | 22,4/s, 1,26 s |

- **Ghi nhanh hơn rõ:** khoảng 0,1 s mỗi lần, và gần như không tăng khi đông. CTAS lên tới 1,3 s.
- **Nhưng tổng số lần ghi mỗi giây gần như không tăng: khoảng 20 lần/s**, ngang CTAS. Mỗi `INSERT` vẫn là một
  transaction phải commit, nên chỗ nghẽn là commit chứ không phải tạo bảng. So với SELECT thẳng (10–20 ms, hàng trăm
  lần/s) thì vẫn quá thấp để cho mọi request đi qua bảng.
- **Đọc lại chậm dần khi đông** (0,01 s lên 1,6 s): bảng nhận nhiều lần ghi nhỏ liên tục nên có nhiều version chưa gộp
  (tới 104 version trên một tablet). Hết tải thì StarRocks gộp lại trong vòng 10 s (về 1–3 version), không lỗi lần nào.
- Đo trên một node local. Prod chạy shared-data, nhiều node, nên cần đo lại trên staging.

Kết luận: bảng tạo sẵn nên dùng **cho các job kết quả lớn** (bỏ được 0,2–1,3 s tạo bảng, và không sinh hàng nghìn bảng),
chứ không làm cho mọi request chạy được như BigQuery.

**Lưu ý về MinIO:** image `minio/minio` đã bị xóa khỏi Docker Hub (MinIO ngừng bản cộng đồng). Bench dùng bản đã clone
về `phamducanh2k5/minio` (RELEASE.2025-09-07), và `phamducanh2k5/minio-mc` để tạo bucket cùng luật tự xóa file sau
1 ngày. Đo lại `export_probe` trên image này cho số như bảng trên. Bản cộng đồng không còn được vá, nên nếu prod dùng
MinIO cho phần xuất file thì cần chốt nguồn image, hoặc chọn kho lưu tương thích S3 khác.

## 10. Xuất file bất đồng bộ: đã làm và đo tải (E6, 24/12/2026)

### Cách gọi

Cùng endpoint của API, thêm tham số. Không có endpoint mới để gọi query, không tự chuyển chế độ:

| Tham số | Giá trị | Ý nghĩa |
|---|---|---|
| `disposition` | `inline` (mặc định) / `export` | `inline` như cũ (JSON, trang ≤ 25 MB). `export` ghi kết quả ra file |
| `format` | `parquet` (mặc định) / `csv` | Định dạng file |
| `wait_timeout` | 0–50 s, mặc định 10 | Chờ tối đa bấy nhiêu giây. Xong kịp thì `200` kèm danh sách file; chưa xong thì `202` kèm `Location: /jobs/<id>` |

Sau đó: `GET /jobs/<id>?wait_timeout=…` để hỏi trạng thái, `GET /jobs/<id>/files/<n>` để tải file. Dùng cùng token với
API. Chỉ chủ job tải được, và chỉ khi họ vẫn còn được cấp quyền API đó, từ IP được phép. File tự xóa sau 1 ngày. Trên
SSA có trang **My Exports** (tạo job bằng form, xem trạng thái, tải file).

### Ai làm gì, quyền gì

1. `dapi-api` nhận request, kiểm token, quyền, hạn mức như gọi thường, rồi ghi job vào Redis.
2. `dapi-export-worker` (dịch vụ riêng, không nhận HTTP) lấy job:
   - `dapi_runner` + `EXECUTE AS <người gọi>` tạo bảng `` dapi_tmp.`<người gọi>@<api>@<job>` `` từ SQL của API, nên
     Ranger lọc dòng và che cột theo đúng người gọi;
   - `dapi_exporter` ghi bảng đó ra MinIO (`INSERT INTO FILES`), rồi xóa bảng.
3. Người dùng tải file qua Data API: pod đọc MinIO rồi stream lại. Người dùng không có khóa S3 và không có quyền ghi
   file; MinIO không mở ra ngoài.

Quyền Ranger là 4 policy nền mới (`nen: dapi_tmp - …`, `nen: exporter - INSERT INTO FILES` trong
[baseline-policies.json](../deploy/ranger/baseline-policies.json)), đúng như đã thử ở mục 9.

### Ba lỗi của StarRocks gặp khi làm, đã né trong worker

| Lỗi | Hậu quả nếu không né | Cách né |
|---|---|---|
| CTAS đổi mọi cột FLOAT/DOUBLE (kể cả trong ARRAY/STRUCT) thành `DECIMAL(38,9)` | Mất chữ số (`1e16` thành `10000000000000000.905969664`, `1e-10` thành 0). Giá trị quá lớn thành NULL không báo lỗi (`3.4028235e+38` thành NULL) | Dò kiểu bằng `LIMIT 0`. Cột số thực cất dạng chữ trong bảng tạm, khi ghi file đổi lại đúng kiểu. Đã kiểm 2 triệu giá trị và các giá trị biên: không lệch giá trị nào |
| Ghi CSV bỏ qua `csv.enclose`, NULL ghi thành `\N` | Chuỗi có dấu phẩy hoặc xuống dòng làm vỡ file | Worker tự dựng cột theo RFC 4180: chuỗi bọc `"…"`, dấu `"` nhân đôi, NULL thành rỗng |
| Bộ ghi parquet không nhận `LARGEINT` | Job lỗi | Ghi LARGEINT thành chữ (số tới 39 chữ số, quá `DECIMAL(38)`) |

Kiểm lại: đọc ngược file parquet bằng `FILES()` khớp với bảng nguồn ở mọi cột (số thực, LARGEINT, DECIMAL, chữ tiếng Việt
có xuống dòng, DATETIME tới micro giây, VARBINARY). File CSV đọc bằng `csv` của Python ra đúng giá trị.

Hai điểm cần ghi trong tài liệu API:
- **Thứ tự dòng trong file không theo `ORDER BY` của API** (dữ liệu đi qua bảng). Cần thứ tự thì sắp sau khi tải.
- **Kết quả 0 dòng thì không có file** (`rows: 0`, `files: []`).

### Chạy thật trên stack (VPS + StarRocks local, Ranger)

[tests/e2e/e2e_export.py](../tests/e2e/e2e_export.py), người dùng `cuong.le`, client thật qua netserve: **14/14 bước đúng**.
- File CSV 310 dòng trùng từng dòng với kết quả gọi thẳng cùng tham số.
- `wait_timeout=0` trả `202` + `Location`; hỏi lại thì `SUCCEEDED`; tải parquet được.
- Job lạ trả `404`, không có token trả `401`. Bảng tạm đã bị xóa sau mỗi job.

Phía SSA: tạo job, tải CSV, chưa được cấp quyền API trả `403`, quá 31 ngày trả `400`, người thường xem danh sách của
admin trả `403`.

Thời gian ở đây (khoảng 3 s cho 10–300 dòng) gồm cả đường internet tới StarRocks, nên không dùng để so sánh.

### E6: đo tải ([e6_export.py](e6_export.py))

Bench local: StarRocks 1 node, MinIO trong tmpfs, worker chạy bằng root (đo chi phí, không đo kiểm quyền), pod
`dapi-bench` 1 CPU / 1 GB. Mỗi job gồm: dò kiểu, CTAS, đếm dòng, ghi file, xóa bảng.

**E6a. Một job, theo cỡ kết quả** (4 slot, trung vị 3 lần, ms):

| Bảng | Số dòng | Định dạng | File | Từ lúc gửi tới lúc client thấy xong | Tạo bảng tạm | Ghi file |
|---|---|---|---|---|---|---|
| 5 cột | 1 000 | parquet / csv | < 0,1 MB | 485 / 486 | 263 / 280 | 36 / 46 |
| 5 cột | 100 000 | parquet / csv | 1,9 / 4,7 MB | 827 / 825 | 381 / 365 | 242 / 114 |
| 5 cột | 2 000 000 | parquet / csv | 18 / 97 MB | 3 828 / 2 833 | 2 638 / 1 658 | 987 / 1 049 |
| 50 cột | 1 000 | parquet / csv | 0,5 / 1,1 MB | 848 / 827 | 679 / 610 | 73 / 60 |
| 50 cột | 50 000 | parquet / csv | 26 / 54 MB | 3 829 / 2 330 | 1 318 / 1 755 | 1 840 / 691 |
| 50 cột | 500 000 | parquet / csv | 243 / 546 MB | 28 351 / 23 944 | 16 804 / 9 891 | 17 227 / 13 597 |

- Job nhỏ nhất cũng mất khoảng **0,5 s**, phần lớn là tạo bảng tạm. Kết quả nhỏ thì gọi thẳng nhanh hơn nhiều (10–50 ms).
- 50 cột × 500 000 dòng thời gian dao động nhiều giữa các lần đo (10–28 s), vì máy local bị chiếm RAM bởi MinIO tmpfs.

**E6b. 48 job nhỏ (1 000 dòng) gửi cùng lúc, đổi số slot K của worker.** Song song có request gọi thẳng 1 000 dòng
liên tục (lúc rảnh: p50 46 ms, p95 68 ms):

| K | Xong cả 48 job | Job/s | Mỗi job p50 / p95 (s) | Tạo bảng p50 | Gọi thẳng p50 / p95 | Lỗi |
|---|---|---|---|---|---|---|
| 1 | 16,3 s | 3,0 | 9,1 / 15,1 | 0,27 s | 37 / 55 ms | 0 |
| 4 | 5,3 s | 9,1 | 3,0 / 5,1 | 0,35 s | 38 / 75 ms | 0 |
| 8 | 5,1 s | **9,4** | 2,5 / 4,5 | 0,63 s | 37 / 117 ms | 0 |
| 16 | 10,6 s | 4,5 | 9,0 / 10,5 | **3,05 s** | 47 / 207 ms | 0 |

Trần khoảng **9 job/s** trên 1 StarRocks, đạt ở K = 4–8. Lên 16 thì tổng chậm đi một nửa: các lệnh tạo và xóa bảng
tranh nhau trên FE (khớp với phép đo CTAS ở mục 9).

**E6c. 8 job lớn cùng lúc** (4 × 5 cột 2 triệu dòng CSV, 4 × 50 cột 500 000 dòng parquet, tổng 1,36 GB). Gọi thẳng lúc
rảnh: p50 36 ms, p95 47 ms:

| K | Xong cả 8 job | Mỗi job p50 / chậm nhất | Tạo bảng p50 | Ghi file p50 | Gọi thẳng p50 / p95 | Lỗi |
|---|---|---|---|---|---|---|
| 4 | 175 s | 164 / 174 s | 24 s | 29 s | 274 ms / **3,1 s** | 0 |
| 8 | 195 s | 170 / 189 s | 69 s | 46 s | 237 ms / **4,6 s** | 0 |

- Chạy lần lượt từng job hết khoảng 123 s (cộng từ E6a). Chạy song song **không nhanh hơn** mà còn chậm hơn: máy đã
  hết CPU, RAM và băng thông đĩa.
- **Query thường chậm hẳn theo:** p95 từ 47 ms lên 3–4,6 s. Đây là rủi ro chính khi đưa export lên prod.

**E6d. Tải file 97 MB qua pod** (1 CPU / 1 GB, đọc MinIO rồi stream lại, hai lượt đo):

| Số lượt tải cùng lúc | Tổng MB/s | Mỗi lượt tải mất | RAM pod đỉnh |
|---|---|---|---|
| 1 | 145–191 | 0,5–0,7 s | 66 MiB |
| 4 | 189–202 | 1,9–2,1 s | 92 MiB |
| 8 | 180–186 | 4,2–4,3 s | 151–185 MiB |
| 16 | 154–193 | 8–10 s | 266–272 MiB |

- Pod 1 CPU đẩy được khoảng **150–200 MB/s** tổng, không lỗi, RAM không phình theo cỡ file.
- RAM tăng khoảng 12 MB cho mỗi lượt tải đồng thời. Giảm chunk từ 1 MB xuống 256 KB gần như không đổi, nên phần này
  chủ yếu là bộ đệm socket (cgroup tính cả bộ nhớ TCP), không phải heap Python. Pod 1 GB còn 130 MB ngân sách JSON
  thì chịu được vài chục lượt tải cùng lúc. Cần nhiều hơn thì chuyển sang trả `302` tới link ký sẵn của S3, để client
  tải thẳng từ kho, như Databricks.

### Rủi ro gặp khi đo

- **Kho file đầy thì job treo, không báo lỗi:** MinIO bench (tmpfs 3 GB) đầy, StarRocks đứng ở bước ghi file tới khi hết
  `query_timeout` (30 phút). Prod cần cảnh báo dung lượng bucket, và đặt `EXPORT_QUERY_TIMEOUT_SEC` ngắn hơn.
- Bảng tạm luôn bị xóa, kể cả khi job lỗi. Bảng sót lại (worker chết giữa chừng) có vòng dọn sau 1 giờ.

### Đề xuất cấu hình

- **Tổng số slot của tất cả worker cho mỗi cụm StarRocks: 4–8** (`EXPORT_WORKER_CONCURRENCY` × số bản worker). Scale
  worker không làm StarRocks nhanh hơn; nó chỉ là hàng đợi.
- **Tách tài nguyên của export trước khi lên prod:** resource group cho truy vấn export (giới hạn CPU/bộ nhớ, ưu tiên
  thấp), hoặc warehouse/compute group riêng trên shared-data, để query thường không chậm như E6c.
- Hạn mức hiện có: tối đa 3 job đang chạy mỗi người, hàng đợi tối đa 200 job (`429` / `503` khi vượt).

## 11. Việc nên làm tiếp

- Đo lại trên staging với thông số pod thật, có Istio/HPA. Với bảng Iceberg, StarRocks chạy query lâu hơn, nhưng
  thời gian nhận dữ liệu và dựng JSON không đổi. Ngân sách 130 MB là cho pod 1 GB; pod khác cỡ thì tính lại theo mục 5
  và đặt qua biến `RESPONSE_BUDGET_MB`.
- Chỉnh ngân sách response cho đỡ chậm (mục 8).
- Export (mục 10): resource group / warehouse riêng cho truy vấn export, cảnh báo dung lượng bucket, đo lại E6 trên
  staging shared-data; cân nhắc trả `302` tới link ký sẵn khi lượt tải đồng thời lớn.
- Nếu cần 8 request lớn cùng lúc ổn định hơn: sửa hàng đợi như ở phụ lục, hoặc chạy 2 process mỗi pod.

---

## 12. Dựng response theo từng lô (25/12)

**Thay đổi:** trước đây runtime nhận hết dòng của trang rồi mới dựng JSON, và nối các mảnh thành một bản nữa. Giờ mỗi lô
1 000 dòng được dựng ngay khi nhận rồi bỏ; các mảnh JSON gửi lần lượt, không nối. Chỉ gửi khi cả trang đã xong, nên lỗi
giữa chừng vẫn trả đúng mã lỗi.

Các số dưới đây đo code cũ và code mới liền nhau, cùng máy, pod 1 CPU / 1 GB, StarRocks tạm chỉ chứa dữ liệu bench.

**Một request** (tắt ngân sách và trần trang; RAM tăng thêm = RAM đỉnh trừ 89 MB nền; trung vị 3 lần):

| Request | JSON | RAM tăng thêm: cũ → mới | Gấp mấy lần JSON | Thời gian: cũ → mới |
|---|---|---|---|---|
| 5 cột, 100 000 dòng | 7 MB | 34 → 8 MB | 5,0 → 1,0 | 0,70 → 0,68 s |
| 5 cột, 1 triệu dòng | 70 MB | 325 → 70 MB | 4,6 → 1,0 | 6,2 → 5,4 s |
| 50 cột, 10 000 dòng | 13 MB | 68 → 21 MB | 5,1 → 1,6 | 0,61 → 0,58 s |
| **50 cột, 18 500 dòng** | **25 MB** | **113 → 32 MB** | **4,5 → 1,3** | 0,97 → 1,07 s |
| 50 cột, 100 000 dòng | 135 MB | 492 → 143 MB | 3,7 → 1,1 | 4,2 → 4,0 s |
| 50 cột, 200 000 dòng | 270 MB | 927 → 277 MB | 3,4 → 1,0 | 8,0 → 7,7 s |

**Nhiều request 25 MB cùng lúc** (E4, 50 cột, 18 500 dòng, tắt ngân sách):

| Số request cùng lúc | RAM đỉnh của pod: cũ → mới | Dòng/s: cũ → mới | Lỗi `503 BUSY`: cũ → mới |
|---|---|---|---|
| 4 | 409 → 143 MB | 16 800 → 17 300 | 0 → 0 |
| 8 | 683 → 172 MB | 14 200 → 14 400 | 0 → 0 |
| 12 | 911 → 226 MB | 15 400 → 13 700 | 6/36 → 7/36 |

**Tải hỗn hợp** (E5, bật ngân sách, 2 lượt): RAM đỉnh 545 và 575 MB → 162 và 149 MB. Tổng tốc độ 21 500 và 24 600 →
26 300 và 27 400 dòng/s. Request nhỏ: trung vị 36–37 → 33 ms; chậm nhất dao động mạnh ở cả hai bản (0,4–5,0 s và
1,3–1,9 s), nên không kết luận được từ số này.

**Cách đọc:**
- **RAM gần bằng dung lượng JSON.** Điểm nghẽn giờ là CPU và 8 kết nối StarRocks, không còn là RAM.
- **Kết nối StarRocks bị giữ thêm thời gian dựng JSON.** Ở 12 request cùng lúc, số lỗi `503 BUSY` gần như không đổi, tốc
  độ thấp hơn khoảng 11% (đo một lần, nằm trong mức dao động thường thấy ở tải này).
- **Trần 25 MB tính theo byte thật.** Trang chạm trần thì dừng ở cuối lô, kể cả khi API mới chưa có số đo byte/dòng.
- **Ngân sách 130 MB giờ dư nhiều** (tính với hệ số 5), còn thu nhỏ trang khi chưa cần. Đo mức cao hơn ở dưới.

**Ngân sách tính tới khi gửi xong.** Trước đây ngân sách được trả lại ngay khi dựng xong, nên JSON đang chờ client tải không
được tính. Giờ mảnh nào gửi xong mới trả phần của mảnh đó. Client không nhận nổi một mảnh (~1 MB) trong 60 s
(`RESPONSE_SEND_TIMEOUT_SEC`) thì bị ngắt. Đo bằng [slow_clients.py](slow_clients.py): 20 client lần lượt xin trang 50 MB
rồi ngừng đọc, trần 50 MB, ngân sách 260 MB:

| | Trả ngân sách khi dựng xong | Trả khi gửi xong |
|---|---|---|
| Kết quả | **Pod chết vì hết RAM** ở client cuối | Cả 20 client đều có trang; từ client thứ 6 trang bị thu nhỏ |
| RAM đỉnh | vượt 1 GB | 413 MB |

**Chọn ngân sách và trần** (E5, trả ngân sách khi gửi xong, 2 lượt mỗi mức):

| Ngân sách / trần trang | Dòng/s | RAM đỉnh | Lần nhận `503 OVERLOADED` rồi thử lại | Request nhỏ lỗi `503 BUSY` |
|---|---|---|---|---|
| 130 / 25 MB (mặc định) | 23 500; 25 400 | 179; 176 MB | 32; 38 | 0; 0 |
| 260 / 25 MB | 27 500; 26 700 | 189; 191 MB | 0; 0 | 1; 1 |
| 260 / 50 MB | 29 400; 27 400 | 203; 196 MB | 21; 21 | 0; 0 |

Ngân sách rộng hơn thì điểm nghẽn chuyển sang 8 kết nối StarRocks: 8 client lớn cùng chạy, request nhỏ có lúc chờ quá 5 s.

**Kiểm đúng output:** golden 16/16 giống từng byte ở cả hai giao thức; thêm 44 trang nhiều lô (JSON, CSV, biên lô 999–2 001
dòng, trang cuối, trang rỗng) giống bản cũ; `null_check.py` đúng hết.

Số liệu thô: `bench/results/batch-render/{old,new}/`.

## Phụ lục: chi tiết kỹ thuật

### Vì sao nhiều request cùng nhận dữ liệu lại chậm ([fetch_probe.py](fetch_probe.py))

**Bối cảnh: hai điều cần biết**

1. FastAPI xử lý mỗi request nặng trên một **thread** riêng, nhưng mọi thread nằm chung **một process Python**.
2. Trong một process Python, **mỗi lúc chỉ một thread được chạy code Python.** Thread nào muốn chạy phải giữ một "cái
   chìa khóa" duy nhất, tên là GIL. Thread khác muốn chạy thì phải chờ được trao chìa khóa.

**Driver đọc dữ liệu từ StarRocks dùng chìa khóa thế nào**

Driver mysql-connector đọc kết quả từng dòng. Với prepared statement (DAPI đang dùng), **mỗi dòng** nó làm hai việc:
- Trả chìa khóa ra để chờ dữ liệu của dòng đó đến qua mạng.
- Lấy lại chìa khóa để biến dòng đó thành dữ liệu Python.

Như vậy mỗi dòng có một lần trả chìa khóa và một lần lấy lại.

**Khi chỉ có một request:** không ai tranh chìa khóa. Trả ra rồi lấy lại gần như tức thì. 10 000 dòng mất **215 ms**.

**Khi 4 request cùng đọc:**
- Mỗi lần thread A trả chìa khóa, thread B, C hoặc D giật lấy ngay.
- Muốn đọc dòng tiếp theo, A phải đợi được trao lại chìa khóa. Mỗi lần trao tay, hệ điều hành phải dừng một thread và
  đánh thức thread khác, tốn thời gian hơn nhiều so với đọc chính dòng đó.
- 4 thread × 10 000 dòng là hàng chục nghìn lần trao tay. Kết quả: mỗi request mất **19–24 giây**, thay vì khoảng 1 giây
  nếu chỉ chia đều CPU.

**Cách runtime đang làm: xếp hàng theo lô**
- Thêm một hàng đợi. Mỗi lúc chỉ một request được đọc, và đọc liền một lô 1 000 dòng.
- Các request khác **ngủ** trong hàng đợi, không tranh chìa khóa. Request đang đọc trả ra rồi lấy lại chìa khóa mà không
  bị ai giật, nhanh như khi chạy một mình.
- Đọc xong lô thì nhường lượt cho request tiếp theo.
- Tổng thời gian của 4 request còn khoảng 4 × 215 ms ≈ **900 ms**, đúng bằng việc chia đều 1 CPU.

**Số đo:** cùng một query 10 000 dòng bảng 50 cột, 4 kết nối, 1 CPU.

| Cách chạy | Thời gian nhận dữ liệu mỗi request |
|---|---|
| 1 request | 215 ms |
| 4 request trên 4 thread, không xếp hàng | **19 000–24 000 ms** |
| 4 request trên 4 thread, xếp hàng theo lô 1 000 dòng (runtime đang dùng) | ~900 ms |
| 4 request trên 4 **process** riêng | ~900 ms: mỗi process có chìa khóa riêng nên không tranh nhau |

Ghi chú:
- Nguyên nhân không nằm ở StarRocks. StarRocks gửi dữ liệu nhanh; chậm là do tranh chìa khóa bên phía Python.
- Thêm CPU không giúp được, vì vẫn chỉ có một chìa khóa cho cả process.

**Vì sao ở mức 8 request bảng 50 cột kết quả vẫn dao động**

Hàng đợi chưa bao trọn mọi bước. Còn hai chỗ hở:
1. **Bước chờ StarRocks chạy query và nhận lô đầu tiên nằm ngoài hàng đợi.** Lý do: nếu StarRocks tính lâu (ví dụ query
   có GROUP BY), request đang chờ không nên chiếm lượt của các request khác. Nhưng bước này cũng trả và lấy lại chìa khóa
   liên tục, nên khi có nhiều request, các request lại tranh nhau như trên. Đo được: thời gian `exec` trung vị khoảng
   0,3 s khi có 4 request, tăng lên tới 7,7 s khi có 8 request.
2. **Hàng đợi không chia lượt theo thứ tự đến.** Request vừa đọc xong một lô có thể giành luôn lượt kế tiếp, nên có
   request phải chờ rất lâu. Vì thế mới có request mất tới 40 s.

Cách sửa có thể thử: hàng đợi chia lượt theo thứ tự đến (FIFO), và đưa cả lô đầu tiên vào hàng đợi. Hoặc chạy 2 process
mỗi pod để có 2 chìa khóa.

### Số liệu thô

- Số liệu trong báo cáo:
  - Mục 2 và 3: `bench/results/e2.jsonl` và `e3.jsonl`.
  - Mục 4: `bench/results/pre-budget/e4.jsonl` (đo khi chưa có ngân sách).
  - Mục 8: `bench/results/e5.jsonl`.
  - Mục 10 (E6): `bench/results/e6a.jsonl` … `e6d.jsonl`. `e6a-queue-tron-giay.jsonl` (cột queue sai do mốc giờ
    tròn giây) và `e6d-chunk1mb.jsonl` (chunk 1 MB, một điểm nhiễu) không dùng.
  - `bench/results/e4.jsonl` là E4 chạy với ngân sách bật. Ở mức 8 request lớn cùng lúc, một phần request nhận `503
    OVERLOADED` mà không được thử lại, nên E5 mới là phép đo đúng cho phần này.
- Mỗi request có thời gian từng bước (`db`, `exec`, `fetch`, `ser`) và RAM.
- Các file và thư mục khác trong `bench/results/` là số đo của các phiên bản code trước, hoặc các lần đo bị chen ngang;
  báo cáo không dùng.
- Cách chạy lại: [README.md](README.md).
