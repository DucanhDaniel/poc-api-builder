"""Kiểm fix NULL: với dữ liệu thật từ StarRocks, đường dựng nhanh phải ra đúng từng byte như đường Pydantic cũ (JSON),
và CSV nhanh phải giống CSV dựng từ JSON của đường cũ. Cả hai giao thức (prepared/text). Cột NULL lẫn giá trị, cột
toàn NULL, NULL ở cột cần đổi kiểu (Decimal->int, Decimal->float, bytes->str), NULL ở cột khóa (phải là lỗi 500).
Chạy trong container dapi-bench (cwd /app):

  docker exec -i -w /app poc-dapi-bench python - < bench/null_check.py
"""
import copy
import sys

from app.main import (ApiError, ApiSpec, _csv_from_json, _render_fast, _render_pydantic, build_api, compile_sql, db,
                      keyset_sql, render_page)

T = "default_catalog.bench.types"
BASE = dict(path="/v1/x", group="bench", owner="bench", summary="x", timeout_sec=30, default_limit=100, max_limit=100,
            cache_ttl_sec=0)


def spec(name, response, sql, key="id"):
    return ApiSpec(name=name, response=response, sql=sql, pagination={"key": key, "initial": 0}, **BASE)


CASES = {
    # NULL lẫn giá trị ở mọi kiểu, cột không cần đổi kiểu
    "mixed_same": spec("mixed_same", {
        "id": "int", "dec": "decimal", "b": "bool", "ti": "int", "f": "float", "s": "str", "d": "date",
        "t": "datetime"}, f"""SELECT id, IF(MOD(id, 2) = 0, NULL, dec) dec, IF(MOD(id, 2) = 0, NULL, b) b, IF(MOD(id, 2) = 1, NULL, ti) ti,
        IF(id=3, NULL, f) f, IF(id=1, NULL, s) s, IF(id=4, NULL, d) d, IF(MOD(id, 2) = 0, NULL, t) t
        FROM {T} WHERE id > :_after ORDER BY id"""),
    # NULL ở cột cần đổi kiểu: Decimal->int, Decimal->float, FLOAT, bytes->str
    # (VARBINARY: IF(..., NULL, vb) lỗi cast trên StarRocks 3.5, dùng CASE. Không dùng % trong SQL: chế độ text hỏng, xem RESULTS.md)
    "mixed_convert": spec("mixed_convert", {
        "id": "int", "dint": "int", "dec_f": "float", "fl": "float", "vb": "str"},
        f"""SELECT id, IF(id=2, NULL, ti * 1.0) dint, IF(id=1, NULL, dec_f) dec_f,
        IF(id=4, NULL, fl) fl, CASE WHEN MOD(id, 2) = 0 THEN NULL ELSE vb END vb FROM {T} WHERE id > :_after ORDER BY id"""),
    # cột toàn NULL
    "all_null": spec("all_null", {"id": "int", "n_s": "str", "n_f": "float", "n_t": "datetime", "n_i": "int"},
                     f"""SELECT id, CAST(NULL AS VARCHAR) n_s, CAST(NULL AS DOUBLE) n_f, CAST(NULL AS DATETIME) n_t,
                     NULL n_i FROM {T} WHERE id > :_after ORDER BY id"""),
    # LARGEINT (driver trả str) + NULL: đường nhanh nhường đường cũ, đường cũ phải nhận NULL
    "fallback_largeint": spec("fallback_largeint", {"id": "int", "li": "int", "s": "str"},
                              f"SELECT id, IF(id=2, NULL, li) li, IF(id=3, NULL, s) s FROM {T} "
                              f"WHERE id > :_after ORDER BY id"),
    # keyset bọc 2 cột + NULL ở cột thường
    "wrapped": spec("wrapped", {"d": "date", "id": "int", "s": "str", "dec_f": "float"},
                    f"SELECT IF(id=1, NULL, dec_f) dec_f, IF(id=4, NULL, s) s, id, d FROM {T}", key=["d", "id"]),
}
KEY_NULL = spec("key_null", {"id": "int", "s": "str"},
                f"SELECT IF(id=3, NULL, id) id, s FROM {T} WHERE id > :_after ORDER BY id")


def fetch(api, prepared):
    s = api.spec
    inner = s.sql.rstrip()
    bind = {}
    if api.wrap_keyset:
        inner = keyset_sql(inner, s.pagination.keys, False)
    else:
        bind["_after"] = 0
    sql, order = compile_sql(inner + "\nLIMIT 101")
    return db.run(sql, tuple(bind[n] for n in order), 30, prepared=prepared)


fails = 0
for prepared in (True, False):
    proto = "prepared" if prepared else "text"
    for name, s in CASES.items():
        api = build_api(s)
        cols, rows = fetch(api, prepared)
        nulls = sum(v is None for r in rows for v in r)
        try:
            ref = _render_pydantic(api, cols, list(rows), False, None)
        except ApiError as e:
            print(f"LỖI  {proto:8} {name:18} đường cũ: {e.status} {e.body.code}")
            fails += 1
            continue
        ref_csv = _csv_from_json(s, ref)[0]
        fj = _render_fast(api, cols, list(rows), False, None, False)
        fc = _render_fast(api, cols, list(rows), False, None, True)
        if fj is None:
            ok = name == "fallback_largeint"
            how = "nhường đường cũ"
            fails += not ok
        else:
            ok_j = (fj if isinstance(fj, str) else fj.decode()) == ref
            ok_c = fc == ref_csv
            ok = ok_j and ok_c
            how = f"JSON {'=' if ok_j else '≠'}, CSV {'=' if ok_c else '≠'}"
            fails += not ok
            if not ok:
                print("  nhanh:", fj[:300], "\n  cũ:   ", ref[:300], "\n  csv nhanh:", repr(fc[:200]),
                      "\n  csv cũ:   ", repr(ref_csv[:200]))
        print(f"{'OK ' if ok else 'SAI'}  {proto:8} {name:18} {len(rows)} dòng, {nulls} NULL: {how}")
    print(f"     {proto:8} mẫu mixed_convert: {_render_pydantic(build_api(CASES['mixed_convert']), *fetch(build_api(CASES['mixed_convert']), prepared), False, None)[:160]}")

    # NULL ở cột khóa: dựng trang phải lỗi 500 (SCHEMA_DRIFT), không im lặng trả null
    api = build_api(KEY_NULL)
    cols, rows = fetch(api, prepared)
    for as_csv in (False, True):
        try:
            render_page(api, cols, list(rows), False, None, as_csv)
            print(f"SAI  {proto:8} key_null csv={as_csv}: không báo lỗi")
            fails += 1
        except ApiError as e:
            print(f"OK   {proto:8} key_null csv={as_csv}: {e.status} {e.body.code}")

print("\nTẤT CẢ ĐÚNG" if not fails else f"\n{fails} CA SAI")
sys.exit(1 if fails else 0)
