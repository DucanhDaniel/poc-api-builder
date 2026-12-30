# Tích hợp SSA: chia sẻ query thành API

> **Đã lỗi thời, không gửi cho nhóm SSA.** Tài liệu này viết ngày 14/12/2026 và chỉ giữ để tra lại. Nhiều phần đã bỏ hoặc đổi, ví dụ nhóm sở hữu API, `/me/groups` và khái niệm hệ thống gọi. Bản đang dùng: [docs/ban-giao-ssa](<../ban-giao-ssa/1. Tổng quan luồng.md>).

Tài liệu cho nhóm SSA (sqllab-be, frontend) và nhóm Data API (DAPI). Nội dung: thêm mục **"Chia sẻ dạng API"** vào menu ⋮ của SQL Editor, để người dùng biến một query đã lưu thành API cho hệ thống khác gọi.

Đã chạy thử toàn bộ luồng trên PoC (14/12/2026), xem mục 7; chạy lại với quyền là policy Ranger, xem mục 8.4.

**Demo:** http://localhost:8095/portal/ssa. Cách mở và tài khoản thử ở mục 6.1.

## 1. Đã chốt

| Câu hỏi | Quyết định |
| --- | --- |
| Hộp thoại chia sẻ nằm ở đâu | **Trong SSA.** SSA gọi control API của DAPI, người dùng không phải mở trang DAPI |
| Đăng API có cần duyệt không | Không. Người dùng tự đăng, nhưng chỉ đăng được trên dữ liệu chính họ đọc được |
| Giao diện quản trị nằm ở đâu | **Trong SSA.** DAPI chỉ còn là backend; portal DAPI chỉ để phát triển và sẽ bỏ |
| Ai mở API cho hệ thống bên ngoài | **Chỉ role Admin của SSA**, làm ở **Admin › API Access** trong SSA (mục 3.3) |
| Hệ thống bên ngoài lấy token thế nào | **Keycloak**: mỗi hệ thống có key_id/key_secret (một client Keycloak). Đổi key lấy access token 5 phút; hết hạn thì xin lại bằng key. **Không có refresh token** |
| Quyền đọc dữ liệu lưu ở đâu | **Policy Apache Ranger**, kể cả quyền DAPI cấp cho hệ thống gọi. SSA xem được ở trang danh sách policy của mình (mục 8) |

## 2. Luồng nghiệp vụ

Có bốn vai trò:
- **Người dùng SSA**: viết query.
- **Nhóm sở hữu**: một nhóm LDAP, chịu trách nhiệm về dữ liệu API trả ra.
- **Admin SSA**: thêm hệ thống bên ngoài, mở API cho hệ thống đó, quản lý key.
- **Hệ thống gọi**: hệ thống bên ngoài dùng API.

```
Người dùng SSA                    SSA backend                         DAPI                          StarRocks
──────────────                    ───────────                         ───                          ─────────
⋮ → Chia sẻ dạng API ───────────► (token người dùng) ──────────────► kiểm + chạy thử ────────────► bằng chính người đó (token, Ranger xét user + nhóm LDAP)
  1. chọn giá trị → tham số                                          đề xuất tham số               (không đọc được bảng → dừng)
  2. tên, path, nhóm sở hữu
  3. chạy thử, xem kết quả
  4. Đăng ────────────────────────────────────────────────────────► chốt các bảng SQL đọc;
                                                                     hệ thống đang dùng API: cấp thêm bảng mới cho user của nó
                                                                     Data API nạp bản mới
                                                                                        
Admin SSA (Admin › API Access) ─── tạo hệ thống, mở API ──────────► Keycloak tạo client (key_id/key_secret)
                                                                     + user StarRocks dap_sys_<mã> + policy Ranger "dap: <bảng>" (SELECT đúng bảng của API được cấp)
Hệ thống gọi ──── key → token (Keycloak, 5 phút) ──── GET /v1/ssa/... ───► Data API chạy bằng user dap_sys_<mã> của hệ thống đó
```

Các tình huống:

| Tình huống | Hành vi |
| --- | --- |
| Chia sẻ lần đầu | Hộp thoại 4 bước, tạo API mới gắn với `query:<id>` |
| Query đã từng chia sẻ | Bước 1 hỏi: **cập nhật API cũ** (mặc định) hay tạo API mới |
| Sửa query sau khi đã chia sẻ | API **không tự đổi**, vì API là bản chụp SQL lúc đăng. Thanh công cụ báo "query đã sửa, API chưa cập nhật"; người dùng mở lại hộp thoại để đăng bản mới |
| Bản mới làm vỡ bên đang gọi (bỏ cột, đổi kiểu, thêm tham số bắt buộc…) | DAPI trả 409 `BREAKING_CHANGE` kèm danh sách thay đổi; người dùng phải tick xác nhận |
| Người dùng không đọc được bảng trong SQL | Dừng ở bước 1. Lỗi do chính StarRocks trả (`Access denied ...`) |
| Xóa query trong SSA | **Không** gỡ API. Nên cảnh báo "query này đang là nguồn của API X" |
| Người tạo nghỉ việc / nhóm sở hữu mất quyền đọc | API vẫn chạy. DAPI cảnh báo và yêu cầu chuyển chủ sở hữu (`POST /apis/{tên}/owner`) |
| Engine không phải StarRocks | Mục menu bị tắt |

## 3. Việc của SSA

### 3.1 Giao diện

- **Menu ⋮:** thêm mục "Chia sẻ dạng API".
  - Bật khi Engine = StarRocks và người dùng là admin (nhóm `admins`). Từ 17/12/2026 chỉ admin thao tác với API, giống Query API Endpoints của ClickHouse Cloud: tạo API và chọn hệ thống được gọi trong cùng một hộp thoại. Data engineer chỉ viết và chạy SQL, không thấy mục này.
  - Query chưa lưu thì lưu trước: DAPI gắn API với query_id.
- **Thanh công cụ:** cạnh "0 dashboards use this query", hiện "N API dùng query này" (gọi `/sources/lookup`). Nếu `sql_changed = true` thì thêm "query đã sửa, API chưa cập nhật".
- **Hộp thoại 4 bước** (mock chạy được: mục 6):
  1. **Dữ liệu và tham số:** bảng API sẽ đọc; bảng các giá trị viết cứng trong WHERE, mỗi dòng có ô tick, ô tên tham số, kiểu và giá trị thử.
  2. **Thông tin API:**
     - tên và path;
     - mô tả;
     - nhóm sở hữu: chọn trong nhóm của người dùng;
     - đánh dấu có thông tin cá nhân (PII);
     - khoảng ngày tối đa mỗi lần gọi;
     - thời gian cache;
     - số dòng tối đa.
  3. **Chạy thử:** SQL của API với tham số được tô sáng; ô nhập giá trị thử; bảng kết quả và thời gian chạy.
  4. **Đăng:**
     - ô ghi chú;
     - xác nhận nếu làm vỡ bên đang gọi;
     - màn hình kết quả: ví dụ curl. Người dùng là Admin SSA thì có thêm ô **mở API cho hệ thống** (chọn hệ thống có sẵn, hoặc tạo hệ thống mới với API này tick sẵn); người khác thấy dòng "Admin SSA mở API cho hệ thống bên ngoài".

### 3.2 Gọi DAPI

SSA backend (sqllab-be) gọi DAPI **server-to-server**, chuyển tiếp access token của người dùng:

```
POST https://<dap-portal>/portal/api/<endpoint>
Authorization: Bearer <access token Keycloak của người dùng SSA>
Content-Type: application/json
```

Không cần CSRF hay cookie. Không gọi từ trình duyệt, để không phải mở CORS cho portal DAPI.

Token của người dùng phải có **audience `dap-portal` và `starrocks`**. DAPI dùng audience thứ hai để đăng nhập StarRocks bằng chính người đó. Cấu hình Keycloak:
- gắn client scope `dap-user-audience` (DAPI tạo sẵn) làm default scope cho client của SSA;
- nhóm LDAP phải có trong claim `groups`.

Token hết hạn giữa chừng thì SSA làm mới token phiên của người dùng như bình thường rồi gọi lại.

### 3.3 Trang Admin › API Access

Chỉ role Admin của SSA thấy mục này trong sidebar. Mock có sẵn (mục 6).

| Màn hình | Nội dung | Endpoint DAPI |
| --- | --- | --- |
| Danh sách | Hệ thống, trạng thái, số API, hạn mức, request và 429 trong 24 giờ, lần gọi gần nhất | `GET /systems` |
| Thêm hệ thống (4 bước) | Thông tin (mã, tên, đầu mối, IP được phép) → chọn API → hạn mức (Low/Medium/High/Custom) → xem lại. Tạo xong hiện client secret **một lần**, bắt copy hoặc tải file trước khi đóng | `GET /apis`, `POST /systems` |
| Chi tiết hệ thống | Số liệu 24 giờ; API được mở (tick rồi Save); thông tin và hạn mức; danh sách key; quyền dữ liệu (user StarRocks, policy Ranger) | `GET /systems/{mã}`, `GET /usage/summary?system=`, `PUT /systems/{mã}/apis`, `PATCH /systems/{mã}` |
| Thao tác | Suspend / Resume (có lý do), Revoke tokens, Rotate credential (giữ key cũ 0/1/7/30 ngày), Revoke một key, tải OpenAPI | `POST /systems/{mã}/suspend`, `/resume`, `/revoke-tokens`, `/credentials`, `POST /systems/{mã}/credentials/{client_id}/revoke`, `GET /systems/{mã}/openapi` |

Phân quyền: SSA ẩn trang với người không phải Admin, **và DAPI vẫn tự kiểm** quyền `system.manage` trên token người dùng mà SSA chuyển tiếp. Trên PoC, Admin SSA ứng với nhóm LDAP `admins` (`DAP_ADMIN_GROUP`). Với SSA thật, cần chốt role Admin của SSA nằm ở nhóm hay claim nào trong token Keycloak (mục 9).

## 4. Các endpoint

Mọi đường dẫn bắt đầu bằng `/portal/api`. Ví dụ dưới đây lấy từ lần chạy thật với query "check gpon".

### 4.1 `POST /sources/lookup`: query này đã thành API nào

```json
{"system": "ssa", "ref": "query:1042", "sql": "<SQL hiện tại của query>"}
```

```json
{"items": [{"name": "check_gpon", "path": "/v1/ssa/check-gpon", "status": "published", "published_version": 1,
            "owner_group": "data-engineers", "owner_access": "ok", "health": "ok", "sql_changed": false,
            "public_url": "https://<data-api>/v1/ssa/check-gpon", "portal_url": "https://<dap-portal>/portal/#/apis/check_gpon"}]}
```

`sql_changed` so SQL gửi lên với SQL gốc lúc chia sẻ. Khoảng trắng và chữ hoa/thường không tính là khác.

### 4.2 `POST /analyze`: phân tích bằng quyền của người dùng

```json
{"sql": "WITH call_data AS (... WHERE part_date >= 20260723 and part_date <= 20260823) SELECT ..."}
```

```json
{"ok": true,
 "objects": ["default_catalog.xmon.sip_ebs_mapping"],
 "columns": [{"name": "part_date", "type": "int"}, {"name": "province", "type": "str"}, ...],
 "params": [],
 "suggestions": [
   {"id": "546:554", "text": "20260723", "column": "part_date", "op": "gte", "name": "from_part_date",
    "type": "date", "format": "yyyymmdd", "sample": "2026-07-23", "date_range": ["from_part_date", "to_part_date"]},
   {"id": "572:580", "text": "20260823", "column": "part_date", "op": "lte", "name": "to_part_date",
    "type": "date", "format": "yyyymmdd", "sample": "2026-08-23"}]}
```

- `ok: false` kèm `error` khi SQL không chạy được bằng quyền của người dùng, ví dụ `5203 Access denied ... SELECT privilege(s) on TABLE ...`.
- `objects` là các bảng/view mà role của API sẽ được cấp SELECT. Tên bảng phải ghi kèm database (`xmon.sip_ebs_mapping` hoặc đủ ba phần). Không ghi thì có `objects_error`.
- `suggestions` chỉ gồm giá trị viết cứng **trong WHERE/HAVING** dạng `cột <op> giá trị` hoặc `BETWEEN`. Giá trị trong SELECT/CASE (vd `call_state = 'drop'`) là logic, không đề xuất.
- Cột ngày lưu dạng số (`part_date = 20260723`) được nhận ra: `type: date, format: yyyymmdd`. Bên gọi truyền `2026-07-23`, Data API tự đổi sang số, và giới hạn khoảng ngày vẫn áp được.

### 4.3 `POST /parameterize`: đổi giá trị được chọn thành tham số

```json
{"sql": "<SQL gốc>", "picks": [{"id": "546:554", "name": "from_date"}, {"id": "572:580", "name": "to_date"}]}
```

```json
{"ok": true, "sql": "... WHERE part_date >= :from_date and part_date <= :to_date ...",
 "params": {"from_date": {"type": "date", "required": true, "format": "yyyymmdd"},
            "to_date": {"type": "date", "required": true, "format": "yyyymmdd"}},
 "test_params": {"from_date": "2026-07-23", "to_date": "2026-08-23"},
 "date_range": ["from_date", "to_date"]}
```

DAPI thay đúng vị trí ký tự, nên định dạng SQL của người viết được giữ nguyên. SQL đã đổi so với lúc `/analyze` thì trả 400: SSA phân tích lại.

Sau bước này gọi lại `/analyze` với `{"sql": <sql mới>, "param_types": {"from_date": "date:yyyymmdd", ...}}` để lấy cột trả về.

### 4.4 `GET /me/groups`: nhóm sở hữu chọn được

```json
{"groups": ["data-engineers", "api-consumers"], "admin": false}
```

### 4.5 `POST /preview`: chạy thử như Data API sẽ chạy

```json
{"spec": {<spec ở 4.6>}, "params": {"from_date": "2026-07-23", "to_date": "2026-08-23"}}
```

Phản hồi có `status`, `body`, `ms` và `more`. `body` giống phản hồi API thật, `{"items": [...]}`, nhưng chỉ lấy 200 dòng đầu; còn nữa thì `more` là `true`. Lỗi thì `body.error` có `code`, `message`, `cause`.

### 4.6 `PUT /apis/{name}/draft` rồi `POST /apis/{name}/publish`

```json
{"spec": {"name": "check_gpon", "path": "/v1/ssa/check-gpon", "group": "ssa", "owner": "data-engineers",
          "summary": "check gpon", "tags": [], "cache_ttl_sec": 300,
          "params": {...từ /parameterize}, "date_range": ["from_date", "to_date"], "max_date_range_days": 62,
          "response": {"part_date": "int", "province": "str", "total_call": "int", "call_drop": "int"},
          "sql": "<sql đã tham số hóa>"},
 "test_params": {"from_date": "2026-07-23", "to_date": "2026-08-23"},
 "note": "chia sẻ từ SSA",
 "source": {"system": "ssa", "ref": "query:1042", "url": "<link mở lại query trong SSA>", "sql": "<SQL gốc>"}}
```

```json
POST /apis/check_gpon/publish   {"note": "chia sẻ từ SSA", "owner_group": "data-engineers", "ack_breaking": false}
→ {"ok": true, "version": 1, "path": "/v1/ssa/check-gpon",
   "objects": ["default_catalog.xmon.sip_ebs_mapping"], "owner_group": "data-engineers"}
```

`publish` trả `ok: false` kèm `stage` và `error` khi không đăng được:

| `stage` | Nghĩa |
| --- | --- |
| `sql` / `test` | SQL hoặc lần chạy thử với `test_params` lỗi bằng quyền của người dùng |
| `owner` | Người dùng không thuộc nhóm sở hữu, hoặc nhóm không đọc được dữ liệu |
| `access` | Không cấp được quyền cho role của API |
| `runtime` | Data API không nạp được bản mới; mọi thứ đã trả về như cũ |

Bản mới làm vỡ bên đang gọi thì trả **409** `{"detail": {"code": "BREAKING_CHANGE", "changes": [...]}}`. Người dùng xác nhận xong thì SSA gọi lại với `ack_breaking: true`.

`test_params` được lưu làm test mẫu: job kiểm sức khỏe chạy lại mỗi 10 phút.

## 5. Hệ thống bên ngoài gọi API

Admin SSA tạo hệ thống ở **Admin › API Access** và mở API cho hệ thống đó. Hệ thống nhận một bản hướng dẫn kèm key_id/key_secret, chỉ hiện một lần.

```sh
# 1. Lấy token: key_id/key_secret là client Keycloak; token sống 5 phút, không có refresh_token
curl -s --cacert ca.crt -u "$KEY_ID:$KEY_SECRET" -d grant_type=client_credentials https://<data-api>/oauth/token
# 2. Gọi API
curl --cacert ca.crt -H "Authorization: Bearer $TOKEN" "https://<data-api>/v1/ssa/check-gpon?from_date=2026-07-23&to_date=2026-08-23"
```

Token hết hạn thì xin lại bằng key. Lý do không cấp refresh token:
- Hệ thống đã giữ sẵn secret, refresh token không giúp được gì thêm.
- Refresh token là một thứ sống lâu nữa phải thu hồi khi khóa hệ thống.
- Chuẩn OAuth2 khuyên không cấp refresh token cho luồng client_credentials (RFC 6749 §4.4.3).

Khóa hệ thống, thu hồi key hoặc rút API đều có hiệu lực ngay.

## 6. SSA chạy thật trên PoC

Portal DAPI có trang **`/portal/ssa`**, một bản SSA chạy được đủ luồng từ viết SQL đến chia sẻ thành API:

| Chức năng | Cách làm |
|---|---|
| Lưu query | Trên server (bảng `ssa_query` trong Postgres của PoC), theo người dùng. Có Save, Save as, Rename, Duplicate, Favorites, Trash/Restore. Tab đang mở và bản đang sửa dở giữ trong trình duyệt. |
| Run | Chạy bằng chính danh tính StarRocks của người dùng (user JWT), Ranger xét quyền. Chạy phần bôi đen, hoặc câu lệnh chứa con trỏ (`Ctrl+Enter`); `Ctrl+Shift+Enter` chạy cả editor. LIMIT 100–5000; chỉ cho SELECT/WITH. |
| Kết quả | Bảng kết quả dưới editor (kiểu cột, NULL, số dòng, thời gian), xuất CSV. |
| Query History | Mọi lần chạy (bảng `ssa_run`), mở lại thành tab mới. |
| Format | `sqlglot`, cú pháp StarRocks (`Ctrl+Shift+F`). |
| Catalog | Schema và bảng người dùng đọc được (Ranger lọc), cột của bảng; nhấp đúp để chèn tên. |
| Share as API | Menu ⋮, hộp thoại 4 bước gọi đúng các endpoint ở mục 4. Query phải được lưu trước; liên kết nguồn là `/portal/ssa#query:<id>`. |
| Admin › API Access | Mục 3.3, chỉ hiện với tài khoản nhóm `admins`. |

Endpoint của phần SSA nằm dưới `/portal/api/ssa/*` (queries, run, history, format, catalog). Trong sản phẩm thật, các chức năng này là của sqllab-be. PoC chạy chúng chung tiến trình với control plane DAPI cho gọn, nhưng dùng bảng và đường dẫn riêng.

Khác SSA thật: trang gọi bằng phiên đăng nhập portal, còn SSA thật gọi DAPI qua backend bằng Bearer. Các mục khác ở thanh bên (Reports, Jobs, Compute...) chỉ để giữ bố cục.

### 6.1 Link demo và tài khoản

| | |
|---|---|
| SSA demo | http://localhost:8095/portal/ssa |
| Danh sách API đã chia sẻ | http://localhost:8095/portal/ssa#/apis |
| Admin › API Access | http://localhost:8095/portal/ssa#/admin/api-access (chỉ `admins`) |
| Trang đăng nhập (Keycloak) | https://netserve:8443 (trang SSA tự chuyển tới) |

Demo chạy trên VPS của PoC, không mở ra Internet. Để mở được:
- máy phải mở tunnel bằng `sh scripts/vps.sh tunnel` (cần SSH key của VPS);
- file hosts có dòng `127.0.0.1 netserve`;
- đã cài CA của PoC (`tls/ca.crt`) vào kho tin cậy, xem README mục "Lối vào HTTPS".

Đường dẫn cũ `/portal/ssa-mock` tự chuyển sang trang SSA.

Tài khoản là user LDAP mẫu của PoC (`dc=poc,dc=local`). Cả 5 tài khoản dùng chung một mật khẩu: giá trị `LDAP_USER_PASSWORD` trong `.env` của PoC. Hỏi nhóm DAPI; tài liệu này không ghi mật khẩu.

| Tài khoản | Họ tên | Chức danh | Nhóm LDAP | Vào SSA demo được gì | Dữ liệu đọc được (policy nền Ranger) |
|---|---|---|---|---|---|
| `an.nguyen` | Nguyễn Văn An | Trưởng nhóm Data Platform | `admins`, `data-engineers` | Quản trị, đủ 8 quyền: viết và chạy SQL, Share as API, Admin › API Access (tạo hệ thống, chọn gói tài nguyên, cấp API kèm hạn mức), đổi timeout của API | Toàn quyền trên StarRocks (nhóm `admins` nằm trong mọi policy `all - *` của Ranger, như `root`): mọi catalog, database, bảng, view |
| `binh.tran` | Trần Thị Bình | Data Engineer | `data-engineers`, `api-consumers` | Chỉ viết và chạy SQL. Từ 17/12/2026 không có quyền DAPI nào: không Share as API, không xem danh sách API, hệ thống hay số liệu gọi (403) | `telecom.cdr_daily`, `xmon.sip_ebs_mapping`, view `v_kpi_daily_by_province` |
| `em.vo` | Võ Thị Em | Data Engineer (mới vào) | `data-engineers` | Như `binh.tran` | Như `binh.tran` |
| `cuong.le` | Lê Văn Cường | Data Analyst | `api-consumers` | Không vào được: 403 "not a member of admins or data-engineers" | — |
| `dung.pham` | Phạm Thị Dung | Thực tập sinh | (không nhóm) | Không vào được: 403 như trên | — |

Đã kiểm ngày 16/12/2026 bằng token thật của từng tài khoản.

Gợi ý khi demo:
- Dùng `binh.tran` cho luồng viết SQL → Share as API.
- Dùng `an.nguyen` để cấp API cho hệ thống ở Admin › API Access.
- Dùng `cuong.le` để cho thấy người không thuộc nhóm bị chặn.

Lần đầu một tài khoản đăng nhập, Catalog có thể trống ở lần tải đầu tiên (đã gặp với `em.vo`). Tải lại là có đủ bảng.

Hệ thống ngoài có sẵn trên PoC: `ssa-demo-x`, `ssa-demo-y`, `test-ducanh`. Secret của các hệ thống này chỉ hiện một lần lúc tạo, nên muốn gọi API thì tạo hệ thống mới hoặc đổi secret ở Admin › API Access.

## 7. Kết quả chạy thử (14/12/2026)

Chạy bằng script, đúng chuỗi gọi của hộp thoại, với binh.tran (nhóm `data-engineers`; hồi 14/12 DE còn được share, từ 17/12 chỉ admin). Bảng `xmon.sip_ebs_mapping` là bảng giả lập (1 triệu dòng), có cùng các cột với bảng `voltemon_hive.xmon.sip_ebs_mapping` dùng trong query mẫu:

| # | Bước | Kết quả |
| --- | --- | --- |
| 1 | `/analyze` câu "check gpon" (CTE, CASE, GROUPING SETS) | Chạy được bằng quyền binh.tran. Đề xuất đúng 2 giá trị `20260723`, `20260823` (ngày dạng số); bỏ qua các literal trong CASE/GROUPING |
| 2 | `/parameterize` → `from_date`, `to_date` | SQL giữ nguyên định dạng, có `date_range` |
| 3 | `/preview` | 448 dòng, 943 ms (đi qua tunnel về máy dev, không đại diện) |
| 4 | Đăng | `v1`, API đọc đúng `xmon.sip_ebs_mapping`, nhóm sở hữu `data-engineers` |
| 5 | `/sources/lookup` | SQL như cũ: `sql_changed: false`; sửa `'drop'` thành `'dropped'`: `true` |
| 6 | binh.tran tạo hệ thống | 403: chỉ quản trị |
| 7 | an.nguyen (quản trị) tạo hệ thống X, cấp `check_gpon` | Nhận key_id; secret hiện một lần. DAPI tạo user StarRocks `dap_sys_ssa_demo_x` chỉ có `SELECT ON xmon.sip_ebs_mapping` |
| 8 | Hệ thống X lấy token qua `/oauth/token` | `expires_in: 300`, không có `refresh_token` |
| 9 | Hệ thống X gọi API tháng 7–8 / cả năm | 200, 448 dòng / 400 `DATE_RANGE_TOO_WIDE` (giới hạn 62 ngày) |

## 8. Quyền dữ liệu là policy Ranger

PoC chạy StarRocks với `access_control = ranger` (14/12/2026). Mọi quyền đọc là policy của dịch vụ Ranger `starrocks`, không còn GRANT nào có tác dụng. StarRocks gửi sang Ranger **tên user + các nhóm LDAP** của người đó. Nhóm lấy từ LDAP lúc đăng nhập (group provider của StarRocks).

### 8.1 Ba loại policy

| Loại | Ai quản lý | Tên | Mức ưu tiên | Nhãn |
| --- | --- | --- | --- | --- |
| Policy nền: nhóm LDAP, user dịch vụ | Người quản trị dữ liệu, trên Ranger | tự đặt, vd `nen: iceberg telecom.cdr_daily` | Normal | `baseline` |
| Policy cho hệ thống gọi API | **DAPI tự ghi** khi quản trị cấp/rút API, khi đăng bản mới | `dap: <catalog>.<db>.<bảng>` | **Override** | `dap-managed`, `dap-system:<mã>`, `dap-api:<tên API>` |
| Policy mặc định của Ranger (`all - ...`) | Ranger tạo khi tạo dịch vụ | `all - catalog, database, table, column`... | Normal | (không) |

Quy tắc của policy DAPI:
- **Một policy cho mỗi bảng/view**, mỗi hệ thống là một dòng (`users: [dap_sys_<mã>]`, quyền `select`).
- Ranger không cho hai policy cùng resource cùng mức ưu tiên. Hai hệ thống dùng chung một bảng thì chung một policy. Policy DAPI để mức Override để không đụng policy nền của cùng bảng (vd `xmon.sip_ebs_mapping` có cả hai).
- Bảng có `column: *`: StarRocks + Ranger kiểm quyền theo từng cột được đọc.
- Hệ thống cuối cùng bị rút thì DAPI xóa policy. Ai sửa tay policy DAPI thì lần đồng bộ sau (đổi API, hoặc vòng kiểm 10 phút) đưa về đúng.

Ví dụ (lấy từ PoC):

```json
{
  "name": "dap: iceberg_catalog.telecom.cdr_daily",
  "policyPriority": 1,
  "description": "Data API: hệ thống gọi API được đọc iceberg_catalog.telecom.cdr_daily. ssa-demo-x (Hệ thống X (demo)) qua API check_gpon; ssa-demo-y (He thong Y (demo)) qua API check_gpon. Do DAPI quản lý (...), không sửa tay.",
  "policyLabels": ["dap-api:check_gpon", "dap-managed", "dap-system:ssa-demo-x", "dap-system:ssa-demo-y"],
  "resources": {"catalog": {"values": ["iceberg_catalog"]}, "database": {"values": ["telecom"]},
                "table": {"values": ["cdr_daily"]}, "column": {"values": ["*"]}},
  "policyItems": [
    {"users": ["dap_sys_ssa_demo_x"], "accesses": [{"type": "select", "isAllowed": true}]},
    {"users": ["dap_sys_ssa_demo_y"], "accesses": [{"type": "select", "isAllowed": true}]}
  ]
}
```

### 8.2 Trang "danh sách policy" của SSA

SSA đọc thẳng Ranger REST (`GET /service/public/v2/api/service/starrocks/policy?...`).

**Bộ lọc `user=` chỉ khớp policy ghi đích danh user, không tính qua nhóm.** Đã thử: `user=an.nguyen` trả rỗng, dù an.nguyen đọc được nhiều bảng qua nhóm. Để hiện "các policy áp cho người X", SSA gộp kết quả của:

| Gọi | Trả |
| --- | --- |
| `?user=<X>` | Policy ghi đích danh X |
| `?group=<nhóm>` cho từng nhóm LDAP của X | Policy theo nhóm (vd `group=data-engineers` → 4 policy nền) |
| `?group=public` | Policy cho mọi user (vd `nen: information_schema`) |
| `?user=dap_sys_<mã>` | Quyền của một hệ thống gọi API |
| `?policyLabelsPartial=dap-system:<mã>` / `dap-api:<tên>` / `dap-managed` | Lọc policy do DAPI quản lý theo hệ thống / API |

Chưa thử: tài khoản Ranger chỉ đọc cho SSA (vai trò `ROLE_ADMIN_AUDITOR`). PoC đọc bằng tài khoản quản trị.

### 8.3 Ba điểm của StarRocks 3.5 + Ranger mà SSA cũng gặp

Cả ba đã thử trên 3.5.15 và đọc mã nguồn để xác định phạm vi:

| # | Hiện tượng | Ảnh hưởng | Bản có sửa |
| --- | --- | --- | --- |
| 1 | **SELECT trên view không bị kiểm.** User không có policy nào vẫn đọc được `api_views.v_cdr_detail` (1 triệu dòng có số thuê bao). StarRocks chỉ kiểm cột của bảng được quét; view bị inline nên không còn gì để kiểm | Mọi user SSA đọc được mọi view của `default_catalog` | 4.0.16 trở lên, 4.1.6 trở lên. **Không có bản 3.5 nào sửa** (đã xem tới 3.5.21) |
| 2 | **`LIMIT 0` / `WHERE 1=0` không bị kiểm**: trả rỗng thay vì `Access denied` | Không lộ dữ liệu. Nhưng phép thử quyền kiểu `LIMIT 0` luôn "qua". DAPI đổi sang `EXPLAIN` (vẫn bị kiểm) | 4.1.9 (kiểm mức bảng khi không còn cột nào) |
| 3 | **User đăng nhập bằng token (security integration) đọc `information_schema.tables/views` ra rỗng**, kể cả bảng có quyền. `SHOW TABLES`, `SHOW FULL TABLES`, `DESC` thì đúng | Cây schema của SSA nếu dựng từ `information_schema` bằng danh tính người dùng sẽ trống | Chưa xác định |

DAPI đã chặn điểm 1 phía mình: trên bản không kiểm view, DAPI **từ chối đăng API đọc view**, vì chạy thử bằng danh tính người đăng không chứng minh được gì. Người dùng viết SQL trên bảng gốc. Production chạy 3.5 nên cần quyết định: lên 4.0.16+ hoặc 4.1.6+, hay không dùng view làm ranh giới quyền.

### 8.4 Kết quả chạy thử chế độ Ranger (14/12/2026)

| # | Bước | Kết quả |
| --- | --- | --- |
| 1 | an.nguyen, binh.tran, cuong.le đăng nhập StarRocks bằng token Keycloak (không tạo user trước) | Vào được; nhóm đúng như LDAP (`current_group()`). Bảng chi tiết `cdr_detail`: chỉ an.nguyen (admins) đọc được |
| 2 | Quản trị cấp `ssa_cdr_detail` cho hệ thống X | DAPI thêm policy `dap: iceberg_catalog.telecom.cdr_detail`. X gọi được sau một chu kỳ tải policy (FE tải 5 giây một lần) |
| 3 | Tạo hệ thống Y, cấp `check_gpon` (X đang dùng) | Policy `dap: ...cdr_daily` có 2 dòng (X, Y); Y gọi `ssa_cdr_detail`: 403 |
| 4 | Rút `ssa_cdr_detail` của X | Policy bị xóa; X gọi: 403 |
| 5 | binh.tran kiểm API đọc `cdr_detail` | Dừng: `Access denied` từ Ranger |
| 6 | Đăng `check_gpon` bản đọc bảng khác | Policy dời từ `xmon.sip_ebs_mapping` sang `cdr_daily` cho cả X và Y; cả hai gọi được |
| 7 | Đăng API đọc view | Bị từ chối (điểm 1 ở 8.3) |
| 8 | Quản trị dữ liệu **tắt** policy nền cấp `cdr_daily` cho data-engineers | Health: `owner_access: lost`, lý do lấy từ Ranger; X, Y vẫn gọi được (policy DAPI riêng). Đăng lại bị chặn ở bước `owner`. Bật lại: `ok` |

## 9. Còn mở

- **Role Admin của SSA trong token:** DAPI cần thấy role này trong token người dùng (nhóm LDAP hoặc claim Keycloak) để tự kiểm quyền mở API. Cần nhóm SSA cho biết role Admin đang lưu ở đâu.

- **Catalog Hive có dịch vụ Ranger riêng:** catalog đặt `ranger.plugin.hive.service.name` (vd `voltemon_hive`) được kiểm bằng dịch vụ Hive của Ranger, không phải dịch vụ `starrocks`. DAPI phải ghi policy vào đúng dịch vụ đó, theo mô hình resource của Hive (database/table/column). PoC chưa làm: Iceberg của PoC dùng dịch vụ `starrocks`.
- **Thứ tự dòng:** query mẫu không có `ORDER BY`, nên thứ tự dòng mỗi lần gọi có thể khác. Hộp thoại nên nhắc thêm `ORDER BY` khi kết quả nhiều hơn một trang.
- **Query nặng:** mỗi lần gọi API là một lần quét bảng chi tiết. Hộp thoại đã có ô cache. Nếu chạy thử chậm (vd > 5 s), nên gợi ý tạo bảng tổng hợp bằng ssa-jobs và cho API đọc bảng đó.
- **Danh sách nhóm sở hữu:** `/me/groups` trả mọi nhóm của người dùng, kể cả nhóm không có quyền dữ liệu (vd `api-consumers`). Chọn nhóm đó thì bước đăng báo lỗi `owner`. Có thể lọc trước.
