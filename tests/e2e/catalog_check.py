"""In danh mục API như một người dùng SSA thấy: tiêu đề, độ dài mô tả, phần "How it works" sinh từ SQL.
  docker run --rm --network poc-data-api-net -e SSA_SIM_CLIENT_SECRET -e LDAP_USER_PASSWORD \
    -v ./tests/e2e/catalog_check.py:/c.py:ro python:3.12-slim python -I -X utf8 /c.py <user>
Không in token hay mật khẩu."""
import json
import os
import sys
import urllib.parse
import urllib.request

KC = "http://keycloak:8080/realms/poc/protocol/openid-connect/token"
PORTAL = "http://dapi-portal:8095/portal/api"
body = urllib.parse.urlencode({"grant_type": "password", "client_id": "ssa-sim", "username": sys.argv[1],
                               "password": os.environ["LDAP_USER_PASSWORD"],
                               "client_secret": os.environ["SSA_SIM_CLIENT_SECRET"], "scope": "openid"}).encode()
T = json.load(urllib.request.urlopen(urllib.request.Request(KC, body)))["access_token"]


def get(p):
    return json.load(urllib.request.urlopen(urllib.request.Request(PORTAL + p, headers={"Authorization": f"Bearer {T}"})))


items = get("/catalog")["items"]
print(f"{len(items)} APIs in the catalog")
for a in items:
    d = get(f"/catalog/{a['name']}")
    w = d.get("how_it_works") or {}
    print(f"- {a['name']}: {d.get('summary')!r} · description {len(d.get('description') or '')} chars · "
          f"filters {len(w.get('filters', []))}, grain {w.get('grain')}, computed {[c['column'] for c in w.get('computed', [])]}")
    if "sql" in json.dumps(d).lower().replace("_sql", "") and "select " in json.dumps(d).lower():
        print("  !! response contains SQL text")
