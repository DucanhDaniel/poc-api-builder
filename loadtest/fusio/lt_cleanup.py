"""Xóa fixture đo tải qua backend API (Fusio xóa mềm). Scope còn gắn với app đã xóa nên trả 409:
gỡ bằng SQL như trong lt.sh (cleanup_scope)."""

from lt_common import req, admin_token, find, load_env

adm = admin_token()
env = load_env()
for label, path in [("rate lt-rate", f"/backend/rate/{env['RATE_ID']}"),
                    ("app lt-app", f"/backend/app/{env['APP_ID']}"),
                    ("user svc-lt", f"/backend/user/{env['USER_ID']}"),
                    ("operation lt.static", f"/backend/operation/{env['OP_ID']}")]:
    print(label, req("DELETE", path, adm)[0])
for kind, name in [("scope", f"loadtest{env['SUFFIX']}"), ("action", f"lt-static{env['SUFFIX']}")]:
    e = find(adm, f"/backend/{kind}", name)
    print(kind, name, req("DELETE", f"/backend/{kind}/{e['id']}", adm)[0] if e else "không còn")
