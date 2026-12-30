# Quy tắc mở API: đồng bộ hay bất đồng bộ

Dành cho admin duyệt và đăng API trên SSA. Bản nháp, sửa 29/12/2026: bỏ phân trang và mốc 75 MB.

## Hai cách trả dữ liệu

| | Đồng bộ | Bất đồng bộ (xuất file) |
|---|---|---|
| Client nhận gì | Cả kết quả ngay trong câu trả lời, tối đa 25 MB. Quá thì báo lỗi, không cắt bớt | Một mã job, chờ xong rồi tải file |
| Hợp với | Màn hình, ứng dụng cần kết quả ngay | Lấy cả bộ dữ liệu: báo cáo, đồng bộ sang hệ thống khác |
| Khi dữ liệu nhiều | Client thu hẹp tham số, gọi nhiều lần, mỗi lần chạy lại câu SQL | Câu SQL chỉ chạy một lần |
| Client gọi | Bình thường | Thêm `?disposition=export` |

## Bảng quyết định

Xét **kết quả nặng nhất** client được phép gọi, theo thứ tự:

| Đo được | Cho phép gọi kiểu nào | Vì sao |
|---|---|---|
| **Trên 700 MB** | Chưa mở | Giới hạn khoảng ngày, hoặc thống nhất giờ chạy thấp điểm. Đây là cỡ job lớn nhất đã đo |
| **SQL quá 10 giây** | Chỉ bất đồng bộ | Dù dữ liệu nhỏ. Màn hình cần kết quả ngay thì tối ưu SQL trước rồi mới mở |
| **Đến 25 MB** | Chỉ đồng bộ | Vừa một câu trả lời. Xuất file không nhanh hơn |
| **Trên 25 MB** | Chỉ bất đồng bộ | Không trả thẳng được |

**Ngoại lệ cho mức trên 25 MB:** nếu tham số cho phép client lấy ít hơn 25 MB mỗi lần (khoảng ngày ngắn, bộ lọc, số dòng), admin đánh dấu xác nhận thì mở được **cả hai**. Lần gọi nào vẫn quá 25 MB sẽ nhận lỗi 422 `RESULT_TOO_LARGE`.

**Hệ thống áp bảng này khi đăng.** Portal tự đo API, chỉ mở những kiểu đúng quy tắc, và admin là người chọn cuối cùng.

## Phân trang

DAPI không có sẵn phân trang. Màn hình nào cần xem từng trang thì người viết SQL đặt tham số, ví dụ:

`WHERE id > :after_id ORDER BY id LIMIT :page_size`

- Trang sau gọi lại với `after_id` là `id` của dòng cuối trang trước.
- Cột làm mốc phải **duy nhất và không rỗng**. Nếu không, dữ liệu sẽ mất hoặc lặp dòng mà không có lỗi nào.
- Dữ liệu có thể thay đổi giữa hai trang. Đối soát, chốt số liệu thì dùng xuất file.

## Cách đo

**Bình thường không phải tính tay.** Bước cuối của Share as API tự đo và hiện kết quả:

- **Dung lượng**: chạy thật câu SQL. Đến 25 MB là số đúng; quá thì tính bằng tổng số dòng × cỡ trung bình của một dòng trong 25 MB đầu.
- **Thời gian** = lần chậm nhất trong 3 lần chạy, tính tới khi StarRocks trả xong dòng (hoặc đủ 25 MB).
- **Khoảng ngày** được nới ra mức tối đa mà API cho phép, tính lùi từ ngày cuối của giá trị thử.
- **Tham số ở `LIMIT`** lấy giá trị tối đa của nó (`le`), nếu có khai báo.

Các tham số khác giữ đúng giá trị admin nhập lúc chạy thử, nên **hãy nhập bộ giá trị nặng nhất** (ví dụ tỉnh lớn nhất, hoặc bỏ trống bộ lọc không bắt buộc). Hệ thống đo bằng quyền đọc dữ liệu của người đăng.

Muốn ước lượng trước khi đăng thì tính tay như sau.

**Tổng dung lượng.** Lấy số dòng bằng cách chạy trong SQL Editor:

`SELECT COUNT(*) FROM ( <câu SQL của API> ) t`

Rồi tính nhanh: **số dòng × số cột × 40 ÷ 1.000.000 = số MB**. Cột chứa chữ dài (trên khoảng 100 ký tự) tính bằng 4 cột.

Ví dụ: 100.000 dòng × 10 cột × 40 ÷ 1.000.000 = 40 MB, nên chỉ bất đồng bộ. Đây chỉ là ước lượng; lúc đăng, hệ thống xét theo số đo.

**Thời gian chạy SQL.** Bấm chạy thử trong hộp thoại Share as API, đọc số ms. Chạy 3 lần, lấy số lớn nhất.

## Ví dụ

| API | Đo được | Quyết định |
|---|---|---|
| KPI theo tỉnh, 1 tháng | 2.000 dòng × 8 cột = 0,6 MB; 0,5 giây | Chỉ đồng bộ |
| Danh sách trạm toàn quốc | 100.000 dòng × 10 cột = 40 MB; 1 giây | Chỉ bất đồng bộ |
| Đối soát hằng đêm | 1 triệu dòng × 10 cột = 400 MB; 2 giây | Chỉ bất đồng bộ |
| Tra cứu chi tiết cuộc gọi trên màn hình | 300.000 dòng × 12 cột = 144 MB; 1 giây | Cả hai: SQL có `:after_id` và `:page_size`, admin xác nhận ngoại lệ |
| Xếp hạng thuê bao toàn quốc | 1.000 dòng × 5 cột = 0,2 MB; 25 giây | Chỉ bất đồng bộ (SQL quá 10 giây) |

## Khi API cho cả hai, khuyên client gọi thế nào

- Cần kết quả ngay, hoặc gọi lặp lại nhiều lần mỗi phút: gọi đồng bộ.
- Lấy hết dữ liệu mà câu SQL chạy từ 0,5 giây trở lên: xuất file.

## Cài đặt khi đăng API

| Cài đặt | Chỉ đồng bộ | Cả hai | Chỉ bất đồng bộ |
|---|---|---|---|
| Timeout | 30 giây | 30 giây | Gấp đôi thời gian đo được, tối đa 300 giây (*) |
| Khoảng ngày tối đa | Bắt buộc nếu bảng có cột ngày | Bắt buộc nếu bảng có cột ngày | Bắt buộc nếu bảng có cột ngày |

(*) Timeout này dùng cho lượt chạy thử lúc đăng. Job xuất file có giới hạn riêng là 30 phút. Câu SQL chạy thử quá 300 giây thì chưa đăng được, phải tối ưu trước.

## Khi nào phải xem lại

Xem phần Usage của API hai tuần một lần (hệ thống chỉ xem lại được 14 ngày), và sau mỗi lần sửa SQL.

| Dấu hiệu | Cần làm |
|---|---|
| p95 trên 10 giây, hoặc có lỗi `QUERY_TIMEOUT` | Thu hẹp khoảng ngày hoặc chuyển sang bất đồng bộ. Không chỉ tăng timeout |
| Có lỗi `RESULT_TOO_LARGE` | Dữ liệu đã quá 25 MB: giảm khoảng ngày tối đa, hoặc chuyển sang bất đồng bộ |
| Một client gọi liên tiếp nhiều lần để ghép thành bộ dữ liệu lớn | Hướng dẫn client chuyển sang xuất file |
| `OVERLOADED` hoặc `BUSY` lặp lại | Giảm khoảng ngày tối đa của các API nặng, báo đội vận hành |
| Job xuất file chờ lâu, API khác chậm đi | Dời job lớn sang giờ thấp điểm. Không tăng số job chạy cùng lúc |

**Đổi API đang dùng sang "Chỉ bất đồng bộ" sẽ làm hỏng client cũ.** Báo trước ít nhất 30 ngày, hoặc mở API mới rồi đánh dấu API cũ là Deprecated.

## Hệ thống đã ép được quy tắc này chưa?

| Quy tắc | Hiện tại |
|---|---|
| Trần 25 MB mỗi câu trả lời, timeout, khoảng ngày | Đã ép được |
| Mỗi người tối đa 3 job xuất file đang chờ hoặc đang chạy; file tự xóa sau 1 ngày | Đã ép được |
| Chỉ đồng bộ / Cả hai / Chỉ bất đồng bộ theo từng API | Đã ép được. Gọi sai kiểu nhận lỗi 400 `EXPORT_ONLY` hoặc `EXPORT_NOT_OFFERED` |
| Chỉ chọn được kiểu đúng bảng quyết định | Đã ép được khi đăng bản mới, khi sửa YAML và khi đổi công tắc |
| SQL quá 10 giây | Đã ép được, hệ thống tự đo |
| Tham số có thu hẹp được không, giờ thấp điểm | Hệ thống không tự biết. Admin đánh dấu xác nhận, lựa chọn được lưu cùng phiên bản |

Ba trường hợp **không** đo lại:

- **API đăng trước khi có công tắc:** vẫn gọi được cả hai cách, tới lần đăng tiếp theo mới phải chọn.
- **Rollback, đổi timeout, đánh dấu Deprecated:** giữ nguyên kiểu của phiên bản đó, để xử lý sự cố không bị chặn.
- **Dữ liệu lớn dần sau khi đăng:** hệ thống không tự đổi kiểu. Admin xem lại theo mục "Khi nào phải xem lại".

Đổi công tắc của API đang chạy: trang API → "How callers get the data" → Change. Nếu tắt một cách gọi đang mở, hệ thống bắt xác nhận đã báo người dùng.

## Các con số lấy từ đâu

| Con số | Cơ sở |
|---|---|
| 25 MB | Trần một câu trả lời, tính từ số đo tải của pod. Databricks cũng giới hạn 25 MiB cho toàn bộ kết quả khi trả thẳng ([tài liệu](https://docs.databricks.com/api/statement-execution/v1/execute-statement)) |
| 0,5 giây | Số đo: phí cố định tối thiểu của một job xuất file |
| 10 giây | Giới hạn giữ được chú ý của người dùng ([Nielsen Norman Group](https://www.nngroup.com/articles/website-response-times/)). Databricks và BigQuery cũng mặc định chờ 10 giây rồi để query chạy nền |
| 700 MB | Job lớn nhất đã đo: 500.000 dòng × 50 cột = 673 MB JSON, mất 10–28 giây khi chạy một mình |
| 40 byte mỗi ô | Ước lượng dư: đo được 14–28 byte, nhưng tên cột trong bench rất ngắn |
| 30 giây timeout, 30 ngày báo trước | Mức đề xuất, chưa có số đo |

### Các nền tảng khác đặt ngưỡng thế nào

Tra ngày 28/12/2026. "Client chỉnh được" là chỉnh trong từng request.

**Thời gian chờ trước khi chuyển sang chạy nền**

| Nền tảng | Mặc định | Client chỉnh được | Hết thời gian chờ |
|---|---|---|---|
| [Databricks](https://docs.databricks.com/api/statement-execution/v1/execute-statement) | 10 giây | `wait_timeout`: 0, hoặc 5 đến **50 giây** | Query chạy tiếp, client hỏi lại sau. Có thể chọn hủy bằng `on_wait_timeout=CANCEL` |
| [BigQuery](https://docs.cloud.google.com/bigquery/docs/reference/rest/v2/jobs/query) | 10 giây | `timeoutMs`: không công bố trần, nhưng thực tế thường trả lời sau khoảng **200 giây** dù query chưa xong | Trả `jobComplete=false`, query chạy tiếp |
| [Snowflake](https://docs.snowflake.com/en/developer-guide/sql-api/reference) | 45 giây | Tài liệu không có tham số đổi mốc này. Chỉ có `async=true` để nhận mã ngay | Trả HTTP 202 kèm mã, query chạy tiếp |
| [Redshift Data API](https://docs.aws.amazon.com/redshift-data/latest/APIReference/API_ExecuteStatement.html) | Không ghi rõ (API luôn bất đồng bộ) | `WaitTimeSeconds`: 1 đến **30 giây** | Client hỏi lại sau |

**Dung lượng trả thẳng**

| Nền tảng | Trần cố định | Client chỉnh được |
|---|---|---|
| Databricks | 25 MiB cho toàn bộ kết quả, vượt thì query bị hủy | `disposition=EXTERNAL_LINKS`: tải qua link, tới **100 GiB**. `row_limit`, `byte_limit`: tự đặt mức thấp hơn |
| BigQuery | 10 MB mỗi response | `maxResults`: số dòng mỗi trang, không công bố trần, nhưng vẫn bị chặn ở 10 MB |
| Snowflake | Snowflake tự quyết cỡ mỗi phần (partition) | `rows_per_resultset`: tổng số dòng, mặc định 0 là không giới hạn |
| [Redshift Data API](https://docs.aws.amazon.com/redshift/latest/mgmt/data-api.html) | 500 MB sau nén cho toàn bộ kết quả | Không có tham số cỡ trang |
| [Athena](https://docs.aws.amazon.com/athena/latest/APIReference/API_GetQueryResults.html) (luôn bất đồng bộ) | 1.000 dòng mỗi lần đọc | `MaxResults`: 1 đến **1.000 dòng** |
| [Salesforce REST](https://developer.salesforce.com/docs/platform/api-rest/guide/headers-queryoptions.html) | 2.000 bản ghi mỗi trang | `batchSize`: 200 đến **2.000 bản ghi**. Trên khoảng 2.000 bản ghi, Salesforce [khuyên dùng Bulk API](https://developer.salesforce.com/docs/platform/salesforce-app-limits-cheatsheet/guide/salesforce-app-limits-platform-bulkapi.html) bất đồng bộ |

AWS API Gateway cũng có trần, nhưng do **chủ API** đặt, không phải client: timeout mặc định 29 giây (nâng được với API Regional và private), payload 10 MB không nâng được ([tài liệu](https://docs.aws.amazon.com/apigateway/latest/developerguide/api-gateway-execution-service-limits-table.html)).

Số đo gốc: [bench/RESULTS.md](../bench/RESULTS.md), chạy trên máy local với 1 node StarRocks. Cần đo lại trên staging trước khi coi là chính thức.
