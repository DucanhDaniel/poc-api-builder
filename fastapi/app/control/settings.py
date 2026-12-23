import os
from pathlib import Path


def _bool(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).lower() in ("1", "true", "yes")


DB_URL = os.environ["DAPI_DB_URL"]
REDIS_URL = os.getenv("DAPI_REDIS_URL", "redis://dapi-redis:6379/0")

# Portal chỉ mở trong mạng nội bộ; URL các bên ngoài dùng để gọi API (ghi vào file bàn giao)
PORTAL_URL = os.getenv("DAPI_PORTAL_URL", "http://localhost:8095").rstrip("/")
PUBLIC_API_URL = os.getenv("DAPI_PUBLIC_API_URL", "https://netserve:9443").rstrip("/")
CA_URL = f"{PUBLIC_API_URL}/ca.crt"

KC_INTERNAL = os.getenv("KEYCLOAK_INTERNAL_URL", "http://keycloak:8080").rstrip("/")
KC_PUBLIC = os.environ["KEYCLOAK_PUBLIC_URL"].rstrip("/")
REALM = os.getenv("KEYCLOAK_REALM", "poc")
ISSUER = f"{KC_PUBLIC}/realms/{REALM}"
OIDC_INTERNAL = f"{KC_INTERNAL}/realms/{REALM}/protocol/openid-connect"
OIDC_PUBLIC = f"{ISSUER}/protocol/openid-connect"
PORTAL_CLIENT_ID = os.getenv("DAPI_PORTAL_CLIENT_ID", "dapi-portal")
PORTAL_CLIENT_SECRET = os.environ["DAPI_PORTAL_CLIENT_SECRET"]
CONTROL_CLIENT_ID = os.getenv("DAPI_CONTROL_CLIENT_ID", "dapi-control")
CONTROL_CLIENT_SECRET = os.environ["DAPI_CONTROL_CLIENT_SECRET"]
# Client Keycloak của người dùng gọi API (OAuth2 client_credentials): mỗi user MỘT client, DAPI tạo khi duyệt API đầu
# tiên (23/12). Client id = dapi-<user> (cấp lại sau thu hồi: dapi-<user>-<n>); control plane chỉ chạm tiền tố này.
CLIENT_PREFIX = "dapi-"
# Client của chính DAPI cũng mang tiền tố dapi-: code quản lý client người dùng không bao giờ được sửa / xóa chúng,
# và không cấp tên này cho người dùng (user tên "portal" sẽ nhận dapi-portal-2).
RESERVED_CLIENT_IDS = frozenset({PORTAL_CLIENT_ID, CONTROL_CLIENT_ID, "dapi-api"})
CLIENT_TOKEN_LIFESPAN_SEC = int(os.getenv("DAPI_CLIENT_TOKEN_LIFESPAN_SEC", "300"))   # access token sống 5 phút
AUDIENCE_SCOPE = os.getenv("DAPI_AUDIENCE_SCOPE", "dapi-api-audience")                  # thêm aud "dapi-api" vào token

# Danh mục API: mô tả bảng/cột. Production lấy từ OpenMetadata; PoC không có OpenMetadata nên đọc file này.
CATALOG_METADATA = Path(os.getenv("DAPI_CATALOG_METADATA", str(Path(__file__).with_name("catalog_metadata.yaml"))))

# Nhóm LDAP (qua Keycloak) -> vai trò. Mọi người dùng đăng nhập được thêm vai trò "user": xem danh mục API, gửi
# phiếu yêu cầu, tự tạo client để gọi API đã được duyệt.
ROLE_GROUPS = {"admin": os.getenv("DAPI_ADMIN_GROUP", "admins"),
               "engineer": os.getenv("DAPI_ENGINEER_GROUP", "data-engineers")}

SESSION_MAX_SEC = int(os.getenv("DAPI_SESSION_MAX_SEC", str(8 * 3600)))
SESSION_IDLE_SEC = int(os.getenv("DAPI_SESSION_IDLE_SEC", "1800"))
SESSION_RECHECK_SEC = int(os.getenv("DAPI_SESSION_RECHECK_SEC", "300"))  # hỏi lại Keycloak: user còn quyền không

DATA_API_URL = os.getenv("DATA_API_URL", "http://dapi-api:8080")
API_DIR = Path(os.getenv("API_DIR", "/app/apis"))
HISTORY_DIR = Path(os.getenv("HISTORY_DIR", "/app/apis-history"))
PUBLISH_WAIT_SEC = float(os.getenv("DAPI_PUBLISH_WAIT_SEC", "30"))
# Bộ YAML đang phục vụ: dir = ghi file vào API_DIR; git = commit lên Gitea, git-sync kéo về cho Data API (store.py)
API_STORE = os.getenv("DAPI_API_STORE", "dir")
GIT_URL = os.getenv("DAPI_GIT_URL", "http://gitea:3000").rstrip("/")
GIT_PUBLIC_URL = os.getenv("DAPI_GIT_PUBLIC_URL", "").rstrip("/")      # link "xem trên Git" trong SSA
GIT_REPO = os.getenv("DAPI_GIT_REPO", "dapi/dapi-apis")
GIT_BRANCH = os.getenv("DAPI_GIT_BRANCH", "main")
GIT_USER = os.getenv("DAPI_GIT_USER", "dapi-bot")
GIT_PASSWORD = os.getenv("DAPI_GIT_PASSWORD", "")
GIT_COMMITTER_EMAIL = os.getenv("DAPI_GIT_COMMITTER_EMAIL", "dapi-bot@poc.local")
HEALTH_INTERVAL_SEC = int(os.getenv("DAPI_HEALTH_INTERVAL_SEC", "600"))
USAGE_RETENTION_DAYS = int(os.getenv("DAPI_USAGE_RETENTION_DAYS", "14"))

# Quyền đọc dữ liệu của API (access.py). User StarRocks của control plane:
RUNNER_USER = os.getenv("STARROCKS_USER", "dapi_runner")              # chạy API: EXECUTE AS <người gọi> (cần IMPERSONATE)
GRANTOR_USER = os.getenv("DAPI_GRANTOR_USER", "dapi_grantor")          # tạo user native cho người gọi, cấp/thu SELECT
GRANTOR_PASSWORD = os.getenv("DAPI_GRANTOR_PASSWORD", "")
PROBE_USER = os.getenv("DAPI_PROBE_USER", "dapi_probe")                # kiểm quyền nhóm sở hữu (SET ROLE grp_*)
PROBE_PASSWORD = os.getenv("DAPI_PROBE_PASSWORD", "")
GROUP_ROLE_PREFIX = os.getenv("DAPI_GROUP_ROLE_PREFIX", "grp_")        # nhóm LDAP data-engineers -> role grp_data_engineers
# Token người dùng mà SSA (hoặc client khác) chuyển sang qua Authorization: Bearer phải có audience này
USER_TOKEN_AUDIENCE = os.getenv("DAPI_USER_TOKEN_AUDIENCE", "dapi-portal")
# Soạn/chạy thử/đăng bằng danh tính người dùng (user JWT của StarRocks). false: chạy bằng dapi_runner như trước.
USER_IDENTITY = os.getenv("DAPI_USER_IDENTITY", "true").lower() in ("1", "true", "yes")
# Nhóm sở hữu mặc định (hộp thoại Share không còn chọn nhóm; nhận API cũ chưa có chủ): thử theo thứ tự này.
# Chỉ admin thao tác với API nên mặc định là nhóm admin.
OWNER_GROUP_CANDIDATES = [g.strip() for g in os.getenv(
    "DAPI_OWNER_GROUP_CANDIDATES", f"{ROLE_GROUPS['admin']},{ROLE_GROUPS['engineer']}").split(",") if g.strip()]
# Giá trị điền sẵn trong hộp thoại Share as API (API chỉ đặt timeout; tốc độ gọi đặt theo từng user lúc duyệt phiếu)
SHARE_DEFAULTS = {"timeout_sec": 60}
# EXECUTE AS chỉ nhận user NATIVE của StarRocks. User LDAP đăng nhập qua security integration là user ảo, nên lúc duyệt
# phiếu DAPI tạo user native cùng tên, xác thực bằng JWT như integration (đăng nhập SSA của người đó không đổi; nhóm
# vẫn lấy từ group provider). Giá trị = thuộc tính authentication_jwt, đúng như FE thấy (jwks_url là URL FE gọi tới).
GRANT_PROPAGATION_SEC = float(os.getenv("DAPI_GRANT_PROPAGATION_SEC", "0"))  # Ranger: chờ plugin tải policy mới (vd 10)
# Ai cưỡng chế quyền đọc trên StarRocks:
#   native  GRANT/REVOKE của StarRocks (role grp_* cho nhóm, dapi_probe SET ROLE để dò quyền nhóm)
#   ranger  policy Apache Ranger (FE chạy access_control=ranger): DAPI ghi policy "dapi: <đối tượng>" qua REST,
#           dò quyền nhóm bằng user dapi_probe_<nhóm> (thuộc đúng nhóm đó qua group provider của FE)
ACCESS_BACKEND = os.getenv("DAPI_ACCESS_BACKEND", "native").lower()
PROBE_USER_PREFIX = os.getenv("DAPI_PROBE_USER_PREFIX", "dapi_probe_")
# StarRocks + Ranger KHÔNG kiểm SELECT trên view ở 3.5.x (mọi bản), 4.0 < 4.0.16, 4.1 < 4.1.6 (ColumnPrivilege chỉ kiểm
# cột của bảng được quét; view bị inline nên không có gì để kiểm). Trên các bản đó DAPI không cho đăng API đọc view:
# chạy thử bằng danh tính người đăng không chứng minh được gì. auto = theo phiên bản; true/false = ép.
RANGER_VIEW_CHECK = os.getenv("DAPI_RANGER_VIEW_CHECK", "auto").lower()
