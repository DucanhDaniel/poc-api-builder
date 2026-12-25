"""Thử quyền Ranger cho mô hình "ghi bảng tạm rồi xuất" (RESULTS.md mục 9).

Luồng cần chứng minh:
  1. Người gọi API (ở đây data_viewer, api_reader: hai user có mật khẩu trong StarRocks local) tự CTAS kết quả vào
     dapi_tmp.`<user>@<api>@<job>`: Ranger áp row filter / masking của họ ngay lúc SELECT nguồn.
  2. Mỗi người chỉ đọc/xóa được bảng mang tên mình, không đụng được bảng người khác.
  3. Tài khoản xuất file riêng (dapi_exporter) đọc được mọi bảng trong dapi_tmp và INSERT INTO FILES ra MinIO, nhưng
     không đọc được bảng nguồn.

Policy thử đều tên "dapi-test: ..." và nhãn dapi-test; script xóa hết khi xong (trừ khi --keep).
Cần: StarRocks local (profile ranger), Ranger qua tunnel 127.0.0.1:6080, MinIO bench:
  docker compose -f bench/docker-compose.bench.yml --profile export up -d minio minio-init
  python bench/tmp_table_probe.py
"""

import argparse
import base64
import json
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from export_probe import ACCESS, BUCKET, REGION, S3_FROM_SR, SECRET, list_objects, s3  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
RANGER = "http://127.0.0.1:6080"
SERVICE = "starrocks"
PREFIX, LABEL = "dapi-test: ", "dapi-test"
EXPORTER = "dapi_exporter"
SEP = "@"              # không có trong USERNAME_RE (main.py): mẫu {USER}@* không khớp nhầm user khác
CACHE = "/data/deploy/starrocks/fe/meta/ranger-cache"   # plugin StarRocks ghi policy tải về (mỗi 5 s) vào đây


# ------------------------------------------------------------------ bí mật (không in ra)

def _env_file(name: str) -> str:
    m = re.search(rf"^{name}=(.*)$", (ROOT / ".env").read_text(encoding="utf-8"), re.M)
    return m.group(1).strip().strip('"') if m else ""


def _init_env(name: str) -> str:
    out = subprocess.run(["docker", "inspect", "poc-starrocks-init", "--format",
                          "{{range .Config.Env}}{{println .}}{{end}}"], capture_output=True, text=True).stdout
    m = re.search(rf"^{name}=(.*)$", out, re.M)
    return m.group(1) if m else ""


# ------------------------------------------------------------------ Ranger REST

AUTH = ""


def ranger(method: str, path: str, body=None, ok=(200, 204)):
    req = urllib.request.Request(RANGER + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": AUTH, "Accept": "application/json",
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        if e.code in ok:
            return None
        raise RuntimeError(f"Ranger {method} {path} -> {e.code}: {e.read()[:300]!r}") from None


def policy(name: str, resources: dict, items: list | None = None, ptype: int = 0, **extra) -> dict:
    body = {"service": SERVICE, "name": PREFIX + name, "policyLabels": [LABEL], "isEnabled": True,
            "isAuditEnabled": True, "policyType": ptype,
            "resources": {k: {"values": v if isinstance(v, list) else [v]} for k, v in resources.items()}, **extra}
    if items is not None:
        body["policyItems"] = items
    return ranger("POST", "/service/public/v2/api/policy", body)


def item(accesses: list[str], users=(), groups=()) -> dict:
    return {"users": list(users), "groups": list(groups),
            "accesses": [{"type": a, "isAllowed": True} for a in accesses]}


def test_policies() -> list[dict]:
    ps = ranger("GET", f"/service/public/v2/api/service/{SERVICE}/policy?"
                + urllib.parse.urlencode({"policyNamePartial": PREFIX.strip()})) or []
    return [p for p in ps if p["name"].startswith(PREFIX)]


def drop_policies() -> int:
    ps = test_policies()
    for p in ps:
        ranger("DELETE", f"/service/public/v2/api/policy/{p['id']}")
    return len(ps)


def ensure_ranger_user(name: str) -> None:
    if ranger("GET", f"/service/xusers/users/userName/{name}", ok=(200, 204, 400, 404)):
        return
    ranger("POST", "/service/xusers/secure/users", {
        "name": name, "firstName": name, "description": "dapi-test: tai khoan xuat file", "status": 1,
        "isVisible": 1, "userRoleList": ["ROLE_USER"], "password": "Rx" + secrets.token_hex(16) + "7q"})


def drop_ranger_user(name: str) -> None:
    u = ranger("GET", f"/service/xusers/users/userName/{name}", ok=(200, 204, 400, 404))
    if u:
        ranger("DELETE", f"/service/xusers/secure/users/id/{u['id']}?forceDelete=true")


def wait_loaded(present: str, absent: str = "", timeout: int = 120) -> None:
    """Chờ tới khi plugin StarRocks đã tải bản policy mới (đọc cache của plugin), thay cho ngủ cố định."""
    t0 = time.time()
    while time.time() - t0 < timeout:
        txt = subprocess.run(["docker", "exec", "poc-starrocks", "sh", "-c", f"cat {CACHE}/*.json"],
                             capture_output=True, text=True, encoding="utf-8", errors="replace").stdout
        if present in txt and not (absent and absent in txt):
            time.sleep(1)
            print(f"  plugin StarRocks đã tải policy sau {time.time() - t0:.0f} s")
            return
        time.sleep(2)
    sys.exit(f"sau {timeout} s plugin vẫn chưa tải policy mới (Ranger/tunnel?)")


# ------------------------------------------------------------------ StarRocks

PWD: dict[str, str] = {}


def sql(user: str, q: str) -> tuple[bool, str]:
    env = {**os.environ, "MYSQL_PWD": PWD.get(user, "")}
    r = subprocess.run(["docker", "exec", "-i", "-e", "MYSQL_PWD", "poc-starrocks", "mysql", "-h", "127.0.0.1",
                        "-P", "9030", "-u", user, "-N", "-B", "-e", q],
                       env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode == 0:
        return True, " ".join(r.stdout.split())
    msg = r.stderr.strip().splitlines()[-1] if r.stderr.strip() else "?"
    msg = re.sub(r"^ERROR \d+ \([^)]*\) at line \d+: ", "", msg)
    return False, msg


def files_props(path: str) -> str:
    props = {"path": path, "format": "parquet", "compression": "zstd", "aws.s3.endpoint": S3_FROM_SR,
             "aws.s3.enable_path_style_access": "true", "aws.s3.enable_ssl": "false", "aws.s3.region": REGION,
             "aws.s3.access_key": ACCESS, "aws.s3.secret_key": SECRET}
    return ", ".join(f'"{k}" = "{v}"' for k, v in props.items())


# ------------------------------------------------------------------ chạy

ROWS: list[tuple] = []


def check(label: str, user: str, q: str, expect_ok: bool, note: str = "") -> tuple[bool, str]:
    ok, out = sql(user, q)
    good = ok == expect_ok
    ROWS.append((label, user, "được" if expect_ok else "bị chặn", "được" if ok else "bị chặn",
                 "ĐÚNG" if good else "SAI", (out if ok else out)[:110], note))
    return ok, out


def show() -> None:
    w = [max(len(str(r[i])) for r in ROWS + [("bước", "user", "mong đợi", "thực tế", "", "", "")]) for i in range(5)]
    print(f"\n{'bước':<{w[0]}}  {'user':<{w[1]}}  {'mong đợi':<{w[2]}}  {'thực tế':<{w[3]}}  {'':<{w[4]}}  chi tiết")
    for r in ROWS:
        print(f"{r[0]:<{w[0]}}  {r[1]:<{w[1]}}  {r[2]:<{w[2]}}  {r[3]:<{w[3]}}  {r[4]:<{w[4]}}  {r[5]}"
              + (f"   [{r[6]}]" if r[6] else ""))
    ROWS.clear()


def main() -> None:
    global AUTH
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true", help="giữ policy/bảng/user thử để xem trên Ranger UI")
    ap.add_argument("--cleanup", action="store_true", help="chỉ dọn rồi thoát")
    args = ap.parse_args()

    AUTH = "Basic " + base64.b64encode(f"dapi-control-plane:{_env_file('DAPI_RANGER_PASSWORD')}".encode()).decode()
    PWD.update(data_viewer=_init_env("DATA_VIEWER_PASSWORD"), api_reader=_init_env("API_READER_PASSWORD"),
               dapi_runner=_init_env("DAPI_RUNNER_PASSWORD"), root="", **{EXPORTER: "Ex" + secrets.token_urlsafe(18) + "9z"})
    if not all(PWD[u] for u in ("data_viewer", "api_reader")):
        sys.exit("không đọc được mật khẩu data_viewer/api_reader từ poc-starrocks-init")

    def cleanup() -> None:
        n = drop_policies()
        ok, tables = sql("root", "SHOW TABLES FROM dapi_tmp")
        for t in (tables.split() if ok else []):
            sql("root", f"DROP TABLE IF EXISTS dapi_tmp.`{t}` FORCE")
        sql("root", "DROP DATABASE IF EXISTS dapi_tmp FORCE")
        sql("root", f"DROP USER IF EXISTS {EXPORTER}")
        drop_ranger_user(EXPORTER)
        for k, _ in list_objects("tmptest/"):
            s3("DELETE", f"/{BUCKET}/{k}")
        print(f"đã dọn: {n} policy thử, database dapi_tmp, user {EXPORTER}, file tmptest/")

    if args.cleanup:
        return cleanup()

    drop_policies()
    job = uuid.uuid4().hex[:8]
    api = "narrow_demo"
    t_dv, t_ar = f"data_viewer{SEP}{api}{SEP}{job}", f"api_reader{SEP}{api}{SEP}{job}"
    t_fake = f"api_reader{SEP}{api}{SEP}fake{job}"
    src = "SELECT * FROM bench.narrow WHERE id <= 1000"
    props = ' PROPERTIES("replication_num" = "1")'

    # ---- chuẩn bị: database, user xuất file (mật khẩu ngẫu nhiên, chỉ nằm trong bộ nhớ của lần chạy này)
    sql("root", "CREATE DATABASE IF NOT EXISTS dapi_tmp")
    sql("root", f"DROP USER IF EXISTS {EXPORTER}")
    ok, out = sql("root", f"CREATE USER {EXPORTER} IDENTIFIED BY '{PWD[EXPORTER]}'")
    if not ok:
        sys.exit(f"tạo user {EXPORTER} lỗi: {out}")
    ensure_ranger_user(EXPORTER)
    s3("PUT", f"/{BUCKET}")

    # ---- policy
    users = ["data_viewer", "api_reader", "cuong.le"]
    # nguồn: cho hai user đọc bench.narrow, data_viewer bị lọc dòng và che cột s (để xem CTAS có giữ không)
    policy("bench.narrow - doc", {"catalog": "default_catalog", "database": "bench", "table": "narrow", "column": "*"},
           [item(["select"], users=users)])
    policy("bench.narrow - loc dong data_viewer", {"catalog": "default_catalog", "database": "bench",
                                                    "table": "narrow"}, ptype=2,
           rowFilterPolicyItems=[{**item(["select"], users=["data_viewer"]),
                                  "rowFilterInfo": {"filterExpr": "id <= 100"}}])
    policy("bench.narrow - che cot s data_viewer", {"catalog": "default_catalog", "database": "bench",
                                                     "table": "narrow", "column": "s"}, ptype=1,
           dataMaskPolicyItems=[{**item(["select"], users=["data_viewer"]),
                                 "dataMaskInfo": {"dataMaskType": "MASK_NULL"}}])
    # dapi_tmp: ai cũng được tạo bảng; chỉ đọc/ghi/xóa bảng có tên bắt đầu bằng tên mình ({USER})
    policy("dapi_tmp - tao bang", {"catalog": "default_catalog", "database": "dapi_tmp"},
           [item(["create table"], groups=["public"])])
    policy("dapi_tmp - bang cua minh", {"catalog": "default_catalog", "database": "dapi_tmp",
                                        "table": "{USER}" + SEP + "*", "column": "*"},
           [item(["select", "insert", "drop", "alter"], groups=["public"])])
    # tài khoản xuất: đọc + xóa mọi bảng dapi_tmp, và quyền INSERT INTO FILES (bảng giả table_function_table)
    policy("dapi_tmp - exporter doc", {"catalog": "default_catalog", "database": "dapi_tmp", "table": "*",
                                       "column": "*"}, [item(["select", "drop"], users=[EXPORTER])])
    policy("exporter - INSERT INTO FILES", {"catalog": "*", "database": "*", "table": "table_function_table"},
           [item(["insert"], users=[EXPORTER])])
    print(f"đã tạo {len(test_policies())} policy '{PREFIX}...'")
    wait_loaded(PREFIX + "exporter - INSERT INTO FILES")

    # ---- A. bảng của ai người nấy dùng ({USER})
    print(f"\nA. policy table = '{{USER}}{SEP}*', nhóm public   (job {job})")
    check("1 CTAS bảng của mình", "data_viewer", f"CREATE TABLE dapi_tmp.`{t_dv}`{props} AS {src}", True)
    check("2 đọc bảng của mình", "data_viewer",
          f"SELECT count(*), sum(s IS NULL) FROM dapi_tmp.`{t_dv}`", True, "row filter id<=100 + che s → 100 100")
    check("3 CTAS bảng của mình", "api_reader", f"CREATE TABLE dapi_tmp.`{t_ar}`{props} AS {src}", True)
    check("4 đọc bảng của mình", "api_reader",
          f"SELECT count(*), sum(s IS NULL) FROM dapi_tmp.`{t_ar}`", True, "không lọc → 1000 0")
    check("5 đọc bảng người khác", "api_reader", f"SELECT count(*) FROM dapi_tmp.`{t_dv}`", False)
    check("6 đọc bảng người khác", "data_viewer", f"SELECT count(*) FROM dapi_tmp.`{t_ar}`", False)
    check("7 xóa bảng người khác", "data_viewer", f"DROP TABLE dapi_tmp.`{t_ar}`", False)
    check("8 ghi vào bảng người khác", "data_viewer",
          f"INSERT INTO dapi_tmp.`{t_ar}` SELECT * FROM bench.narrow WHERE id = 1", False)
    check("9 tạo bảng mạo tên người khác", "data_viewer",
          f"CREATE TABLE dapi_tmp.`{t_fake}`{props} AS {src}", False, "chỉ có create table ở mức database")
    check("10 liệt kê dapi_tmp", "data_viewer", "SHOW TABLES FROM dapi_tmp", True, "thấy những bảng nào?")
    check("11 tự xuất file", "data_viewer",
          f"INSERT INTO FILES({files_props(f's3://{BUCKET}/tmptest/self-{job}/')}) SELECT * FROM dapi_tmp.`{t_dv}`",
          False, "chỉ dapi_exporter được xuất")

    show()
    print("\nB. tài khoản xuất file")
    check("12 đọc bảng nguồn", EXPORTER, "SELECT count(*) FROM bench.narrow", False)
    check("13 đọc bảng tạm", EXPORTER, f"SELECT count(*) FROM dapi_tmp.`{t_dv}`", True)
    check("14 xuất bảng tạm ra MinIO", EXPORTER,
          f"INSERT INTO FILES({files_props(f's3://{BUCKET}/tmptest/{job}/')}) SELECT * FROM dapi_tmp.`{t_dv}`", True)
    objs = list_objects(f"tmptest/{job}/")
    ROWS[-1] = ROWS[-1][:5] + (f"{len(objs)} file, {sum(s for _, s in objs)} byte",) + ROWS[-1][6:]
    check("15 xóa bảng tạm sau khi xuất", EXPORTER, f"DROP TABLE dapi_tmp.`{t_dv}` FORCE", True)

    # ---- D. đúng đường Data API chạy: dapi_runner + EXECUTE AS người gọi (tên có dấu chấm, user LDAP)
    show()
    print("\nD. dapi_runner EXECUTE AS 'cuong.le' (như main.py), rồi exporter xuất")
    t_cl = f"cuong.le{SEP}{api}{SEP}{job}"
    as_cl = "EXECUTE AS 'cuong.le'@'%' WITH NO REVERT; "
    check("18 CTAS dưới EXECUTE AS", "dapi_runner",
          as_cl + f"CREATE TABLE dapi_tmp.`{t_cl}`{props} AS {src}; SELECT count(*) FROM dapi_tmp.`{t_cl}`", True,
          "tên user có dấu chấm")
    check("19 đọc bảng người khác", "dapi_runner", as_cl + f"SELECT count(*) FROM dapi_tmp.`{t_ar}`", False)
    check("20 runner tự đọc bảng tạm", "dapi_runner", f"SELECT count(*) FROM dapi_tmp.`{t_cl}`", False,
          "runner không có quyền đọc")
    check("21 exporter xuất", EXPORTER,
          f"INSERT INTO FILES({files_props(f's3://{BUCKET}/tmptest/{job}-cl/')}) SELECT * FROM dapi_tmp.`{t_cl}`",
          True)
    show()

    # ---- C. thử {OWNER} (Ranger tự nhận chủ bảng) thay cho quy ước tên
    # Ranger không cho hai policy cùng resource (dapi_tmp.*.*): thêm mục {OWNER} vào policy của exporter
    for p in test_policies():
        if p["name"] == PREFIX + "dapi_tmp - bang cua minh":
            ranger("DELETE", f"/service/public/v2/api/policy/{p['id']}")
        if p["name"] == PREFIX + "dapi_tmp - exporter doc":
            p["policyItems"].append(item(["select", "drop"], users=["{OWNER}"]))
            ranger("PUT", f"/service/public/v2/api/policy/{p['id']}", p)
    wait_loaded("{OWNER}", PREFIX + "dapi_tmp - bang cua minh")
    t_own = f"data_viewer{SEP}owner{SEP}{job}"
    print("\nC. policy table = '*', user {OWNER}  (thay cho quy ước tên)")
    check("16 CTAS", "data_viewer", f"CREATE TABLE dapi_tmp.`{t_own}`{props} AS {src}", True)
    check("17 đọc bảng mình vừa tạo", "data_viewer", f"SELECT count(*) FROM dapi_tmp.`{t_own}`", True,
          "cần plugin báo chủ bảng cho Ranger")
    show()

    if args.keep:
        print("\n--keep: giữ nguyên; dọn bằng  python bench/tmp_table_probe.py --cleanup")
    else:
        cleanup()


if __name__ == "__main__":
    main()
