import os
from pathlib import Path


def _bool(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).lower() in ("1", "true", "yes")


DB_URL = os.environ["DAP_DB_URL"]
REDIS_URL = os.getenv("DAP_REDIS_URL", "redis://dap-redis:6379/0")

# Portal chỉ mở trong mạng nội bộ; URL các bên ngoài dùng để gọi API (ghi vào file bàn giao)
PORTAL_URL = os.getenv("DAP_PORTAL_URL", "http://localhost:8095").rstrip("/")
PUBLIC_API_URL = os.getenv("DAP_PUBLIC_API_URL", "https://netserve:9443").rstrip("/")
TOKEN_URL = f"{PUBLIC_API_URL}/oauth/token"
CA_URL = f"{PUBLIC_API_URL}/ca.crt"

KC_INTERNAL = os.getenv("KEYCLOAK_INTERNAL_URL", "http://keycloak:8080").rstrip("/")
KC_PUBLIC = os.environ["KEYCLOAK_PUBLIC_URL"].rstrip("/")
REALM = os.getenv("KEYCLOAK_REALM", "poc")
ISSUER = f"{KC_PUBLIC}/realms/{REALM}"
OIDC_INTERNAL = f"{KC_INTERNAL}/realms/{REALM}/protocol/openid-connect"
OIDC_PUBLIC = f"{ISSUER}/protocol/openid-connect"
PORTAL_CLIENT_ID = os.getenv("DAP_PORTAL_CLIENT_ID", "dap-portal")
PORTAL_CLIENT_SECRET = os.environ["DAP_PORTAL_CLIENT_SECRET"]
CONTROL_CLIENT_ID = os.getenv("DAP_CONTROL_CLIENT_ID", "dap-control")
CONTROL_CLIENT_SECRET = os.environ["DAP_CONTROL_CLIENT_SECRET"]
API_AUDIENCE = os.getenv("OIDC_AUDIENCE", "dap-api")
AUDIENCE_SCOPE = os.getenv("DAP_AUDIENCE_SCOPE", "dap-api-audience")   # client scope chứa audience mapper
CRED_PREFIX = "sys-"          # control plane chỉ tạo/sửa/xóa client Keycloak có tiền tố này
CRED_TOKEN_LIFESPAN_SEC = int(os.getenv("DAP_CRED_TOKEN_LIFESPAN_SEC", "300"))

# Nhóm LDAP (qua Keycloak) -> vai trò trong portal
ROLE_GROUPS = {"admin": os.getenv("DAP_ADMIN_GROUP", "api-admins"),
               "engineer": os.getenv("DAP_ENGINEER_GROUP", "data-engineers")}

SESSION_MAX_SEC = int(os.getenv("DAP_SESSION_MAX_SEC", str(8 * 3600)))
SESSION_IDLE_SEC = int(os.getenv("DAP_SESSION_IDLE_SEC", "1800"))
SESSION_RECHECK_SEC = int(os.getenv("DAP_SESSION_RECHECK_SEC", "300"))  # hỏi lại Keycloak: user còn quyền không

DATA_API_URL = os.getenv("DATA_API_URL", "http://dap-api:8080")
API_DIR = Path(os.getenv("API_DIR", "/app/apis"))
HISTORY_DIR = Path(os.getenv("HISTORY_DIR", "/app/apis-history"))
PUBLISH_WAIT_SEC = float(os.getenv("DAP_PUBLISH_WAIT_SEC", "30"))
# Bộ YAML đang phục vụ: dir = ghi file vào API_DIR; git = commit lên Gitea, git-sync kéo về cho Data API (store.py)
API_STORE = os.getenv("DAP_API_STORE", "dir")
GIT_URL = os.getenv("DAP_GIT_URL", "http://gitea:3000").rstrip("/")
GIT_PUBLIC_URL = os.getenv("DAP_GIT_PUBLIC_URL", "").rstrip("/")      # link "xem trên Git" trong SSA
GIT_REPO = os.getenv("DAP_GIT_REPO", "dap/dap-apis")
GIT_BRANCH = os.getenv("DAP_GIT_BRANCH", "main")
GIT_USER = os.getenv("DAP_GIT_USER", "dap-bot")
GIT_PASSWORD = os.getenv("DAP_GIT_PASSWORD", "")
GIT_COMMITTER_EMAIL = os.getenv("DAP_GIT_COMMITTER_EMAIL", "dap-bot@poc.local")
HEALTH_INTERVAL_SEC = int(os.getenv("DAP_HEALTH_INTERVAL_SEC", "600"))
USAGE_RETENTION_DAYS = int(os.getenv("DAP_USAGE_RETENTION_DAYS", "14"))

# Quyền đọc dữ liệu của API (access.py). User StarRocks của control plane:
RUNNER_USER = os.getenv("STARROCKS_USER", "dap_runner")              # chạy API (role dap_api_* được gán cho user này)
GRANTOR_USER = os.getenv("DAP_GRANTOR_USER", "dap_grantor")          # tạo role dap_api_*, cấp/thu SELECT
GRANTOR_PASSWORD = os.getenv("DAP_GRANTOR_PASSWORD", "")
PROBE_USER = os.getenv("DAP_PROBE_USER", "dap_probe")                # kiểm quyền nhóm sở hữu (SET ROLE grp_*)
PROBE_PASSWORD = os.getenv("DAP_PROBE_PASSWORD", "")
GROUP_ROLE_PREFIX = os.getenv("DAP_GROUP_ROLE_PREFIX", "grp_")        # nhóm LDAP data-engineers -> role grp_data_engineers
# Token người dùng mà SSA (hoặc client khác) chuyển sang qua Authorization: Bearer phải có audience này
USER_TOKEN_AUDIENCE = os.getenv("DAP_USER_TOKEN_AUDIENCE", "dap-portal")
# Soạn/chạy thử/đăng bằng danh tính người dùng (user JWT của StarRocks). false: chạy bằng dap_runner như trước.
USER_IDENTITY = os.getenv("DAP_USER_IDENTITY", "true").lower() in ("1", "true", "yes")
# Nhóm sở hữu mặc định (khi người đăng không chọn, và khi nhận API cũ chưa có chủ): thử theo thứ tự này
OWNER_GROUP_CANDIDATES = [g.strip() for g in os.getenv(
    "DAP_OWNER_GROUP_CANDIDATES", f"{ROLE_GROUPS['engineer']},{ROLE_GROUPS['admin']}").split(",") if g.strip()]
# Trần tài nguyên người share (không có api.publish) được tự đặt cho API; cao hơn phải nhờ quản trị SSA.
# DEFAULT: giá trị điền sẵn trong hộp thoại Share as API.
SHARE_CAPS = {"max_concurrency": int(os.getenv("DAP_SHARE_MAX_CONCURRENCY", "10")),
              "timeout_sec": int(os.getenv("DAP_SHARE_MAX_TIMEOUT_SEC", "120")),
              "mem_mb": int(os.getenv("DAP_SHARE_MAX_MEM_MB", "4096")),
              "dop": int(os.getenv("DAP_SHARE_MAX_DOP", "4"))}
SHARE_DEFAULTS = {"max_concurrency": int(os.getenv("DAP_SHARE_DEFAULT_CONCURRENCY", "5")), "timeout_sec": 60}
SYSTEM_ROLE = os.getenv("DAP_SYSTEM_ROLE", "dap_systems")              # role chung của mọi user hệ thống (phân loại resource group)
GRANT_PROPAGATION_SEC = float(os.getenv("DAP_GRANT_PROPAGATION_SEC", "0"))  # Ranger: chờ plugin tải policy mới (vd 35)
# Ai cưỡng chế quyền đọc trên StarRocks:
#   native  GRANT/REVOKE của StarRocks (role grp_* cho nhóm, dap_probe SET ROLE để dò quyền nhóm)
#   ranger  policy Apache Ranger (FE chạy access_control=ranger): DAP ghi policy "dap: <đối tượng>" qua REST,
#           dò quyền nhóm bằng user dap_probe_<nhóm> (thuộc đúng nhóm đó qua group provider của FE)
ACCESS_BACKEND = os.getenv("DAP_ACCESS_BACKEND", "native").lower()
PROBE_USER_PREFIX = os.getenv("DAP_PROBE_USER_PREFIX", "dap_probe_")
# StarRocks + Ranger KHÔNG kiểm SELECT trên view ở 3.5.x (mọi bản), 4.0 < 4.0.16, 4.1 < 4.1.6 (ColumnPrivilege chỉ kiểm
# cột của bảng được quét; view bị inline nên không có gì để kiểm). Trên các bản đó DAP không cho đăng API đọc view:
# chạy thử bằng danh tính người đăng không chứng minh được gì. auto = theo phiên bản; true/false = ép.
RANGER_VIEW_CHECK = os.getenv("DAP_RANGER_VIEW_CHECK", "auto").lower()
