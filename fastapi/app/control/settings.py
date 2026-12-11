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
HEALTH_INTERVAL_SEC = int(os.getenv("DAP_HEALTH_INTERVAL_SEC", "600"))
USAGE_RETENTION_DAYS = int(os.getenv("DAP_USAGE_RETENTION_DAYS", "14"))
