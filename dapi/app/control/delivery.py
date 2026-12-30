"""Công tắc đồng bộ / bất đồng bộ của từng API: đo API rồi cho biết admin được chọn kiểu nào.

Quy tắc và nguồn các con số: docs/Quy tắc mở API - đồng bộ hay bất đồng bộ.md. Admin quyết định cuối cùng, nhưng chỉ
trong các kiểu quy tắc cho phép. Server tự đo lúc đăng, không tin số do giao diện gửi lên. Data API ép kiểu đã chọn
(main._check_delivery).

Đo bằng danh tính người đăng, với bộ tham số chạy thử. Quy tắc xét bộ tham số nặng nhất
mà bên gọi được phép dùng: API có khoảng ngày tối đa thì khoảng ngày được nới ra đúng mức tối đa (giữ ngày cuối), tham số
ở LIMIT lấy trần của nó.
"""

import datetime as dt
import hashlib
import json
import time
from typing import Any

from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from app import apitools as tools
from app import export as xp
from app import main as core

MB = 1048576
SYNC_MB = core.RESPONSE_MAX_BYTES / MB or 25   # đến mức này: đồng bộ (đúng trần một response); trên mức này: xuất file
HUGE_MB = 700         # trên mức này: phải thống nhất giờ chạy thấp điểm
SLOW_SQL_MS = 10_000  # SQL chạy lâu hơn: chỉ bất đồng bộ
SQL_RUNS = 3          # lấy lần chậm nhất
CACHE_SEC = 1800      # số đo dùng lại giữa lúc xem trong hộp thoại và lúc bấm đăng: hai lần không ra hai kết luận

_cache: dict[str, tuple[float, dict]] = {}


class MeasureError(Exception):
    pass


def evaluate(m: dict, exceptions: list[str], export_enabled: bool) -> dict:
    """Số đo + ngoại lệ admin xác nhận -> {allowed: các kiểu được chọn, reason, ask: ngoại lệ nên hỏi admin}."""
    mb = m["total_mb"]
    slow, big, huge = m["sql_ms"] > SLOW_SQL_MS, mb > SYNC_MB, mb > HUGE_MB
    ask = [e for e, on in (("off_peak", huge), ("narrow", big and not slow)) if on]
    on = set(exceptions) & set(ask)
    size = f"The heaviest result is about {mb:,.1f} MB"
    if not export_enabled:   # EXPORT_ENABLED tắt: cùng ngưỡng, nhưng chỉ còn trả thẳng và lời giải thích không nhắc file
        if slow:
            allowed, reason = [], (f"The SQL takes {m['sql_ms'] / 1000:.1f} s, over {SLOW_SQL_MS // 1000} s. "
                                   "Optimize the SQL first")
        elif huge and "off_peak" not in on:
            allowed, reason = [], (f"{size}, over {HUGE_MB} MB. Reduce the maximum date range, or agree with the callers "
                                   "on an off-peak time to run it")
        elif not big:
            allowed, reason = ["sync"], f"{size}: it fits in one response of {SYNC_MB:g} MB"
        elif "narrow" in on:
            allowed, reason = ["sync"], (f"{size}, over {SYNC_MB:g} MB, but the parameters let callers ask for less. "
                                         "Calls over the limit get an error")
        else:
            allowed, reason = [], (f"{size}, over the {SYNC_MB:g} MB one response can hold. Reduce the maximum date "
                                   "range, or confirm that callers can ask for less")
        return {"allowed": allowed, "reason": reason, "ask": [] if slow else ask}
    if huge and "off_peak" not in on:
        allowed, reason = [], (f"{size}, over {HUGE_MB} MB. Reduce the maximum date range, or agree with the callers "
                               "on an off-peak time to run it")
    elif slow:
        allowed, reason = ["async"], (f"The SQL takes {m['sql_ms'] / 1000:.1f} s, over {SLOW_SQL_MS // 1000} s. "
                                      "If a screen needs the answer right away, optimize the SQL first")
    elif not big:
        allowed, reason = ["sync"], f"{size}: it fits in one response of {SYNC_MB:g} MB, so files would not be faster"
    elif "narrow" in on:
        allowed, reason = ["both", "async"], (f"{size}, over {SYNC_MB:g} MB, but the parameters let callers ask for "
                                              "less. Calls over the limit get an error and must use files")
    else:
        allowed, reason = ["async"], f"{size}, over the {SYNC_MB:g} MB one response can hold"
    return {"allowed": allowed, "reason": reason, "ask": ask}


def _heaviest(spec: "core.ApiSpec", values: dict[str, Any]) -> dict[str, Any]:
    """Bộ tham số nặng nhất bên gọi được phép dùng: khoảng ngày nới ra mức tối đa (giữ ngày cuối), tham số ở LIMIT lấy
    trần `le` nếu có."""
    out = dict(values)
    for n in core.limit_params(spec.sql) - core.offset_params(spec.sql):
        if spec.params[n].le is not None:
            out[n] = int(spec.params[n].le)
    if spec.date_range and spec.max_date_range_days:
        a, b = spec.date_range
        if out.get(a) is not None and out.get(b) is not None:
            out[a] = min(out[a], out[b] - dt.timedelta(days=spec.max_date_range_days - 1))
    return out


async def measure(raw_spec: dict, test_params: dict[str, Any], sr=None) -> dict:
    """Chạy thật như một lần gọi đồng bộ: vừa một response thì dung lượng là số đúng; quá thì dừng ở trần, tổng = COUNT(*)
    × byte mỗi dòng của phần đã đọc. Thời gian SQL (gồm trả dòng) lấy lần chậm nhất trong SQL_RUNS lần, dừng sớm khi đã
    quá ngưỡng. MeasureError nếu không đo được."""
    spec = tools.clean_spec({**raw_spec, "delivery": None})
    if missing := [n for n, p in (spec.get("params") or {}).items()
                   if p.get("required") and test_params.get(n) in (None, "")]:
        raise MeasureError(f"no test values for {', '.join(missing)}. Publish it from Share as API, where test values "
                           "are entered")
    try:
        model = core.ApiSpec.model_validate(spec)
        api = core.build_api(model)
        q = api.query_model.model_validate({k: v for k, v in test_params.items() if v not in ("", None)})
    except ValidationError as e:
        raise MeasureError("; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors())) from None
    given = {k: v for k, v in q.model_dump().items() if k in model.params}
    try:
        core._check_date_range(model, given)
    except core.ApiError as e:
        raise MeasureError(e.body.message) from None
    values = _heaviest(model, given)
    params = {k: v.isoformat() if isinstance(v, dt.date) else v for k, v in values.items() if v is not None}

    key = hashlib.sha256(json.dumps(
        [getattr(sr, "label", None), params, {k: v for k, v in spec.items() if k in (
            "sql", "params", "response", "timeout_sec")}],
        sort_keys=True, default=str).encode()).hexdigest()
    now = time.monotonic()
    for k in [k for k, (at, _) in _cache.items() if now - at > CACHE_SEC]:
        del _cache[k]
    if hit := _cache.get(key):
        return hit[1]

    sql_ms, body = 0.0, {}
    for _ in range(SQL_RUNS):
        r = await tools.preview(spec, params, sr)
        if r["status"] != 200:
            e = r["body"]["error"]
            raise MeasureError(f"{e.get('code')}: {e.get('cause') or e.get('message')}")
        sql_ms, body = max(sql_ms, r["sql_ms"]), r
        if sql_ms > SLOW_SQL_MS:
            break
    sample = len(body["body"]["items"])
    if body["more"]:
        sql, args = core.export_sql(api, values)
        try:
            _, rows_ = await run_in_threadpool((sr or core.db).run, f"SELECT COUNT(*) FROM (\n{sql}\n) _size",
                                               tuple(args), model.timeout_sec)
        except core.ApiError as e:
            raise MeasureError(f"Counting the rows failed: {e.body.code}: {e.__cause__ or e.body.message}. Narrow the "
                               "maximum date range or optimize the SQL") from None
        rows = int(rows_[0][0])
    else:
        rows = sample
    row_bytes = body["bytes"] / sample if sample else 0
    m = {"rows": rows, "row_bytes": round(row_bytes), "total_mb": round(rows * row_bytes / MB, 2),
         "sql_ms": round(sql_ms), "params": params, "at": dt.datetime.now(dt.timezone.utc).isoformat()}
    if len(_cache) >= 200:
        _cache.pop(next(iter(_cache)))
    _cache[key] = (now, m)
    return m


async def check(raw_spec: dict, test_params: dict[str, Any], sr=None) -> dict:
    """Cho hộp thoại: số đo + các kiểu được chọn."""
    d = raw_spec.get("delivery") or {}
    try:
        m = await measure(raw_spec, test_params, sr)
    except MeasureError as e:
        return tools.err("delivery", f"Could not measure this API: {e}")
    ev = evaluate(m, d.get("exceptions") or [], xp.ENABLED)
    return {"ok": True, "measured": m, **ev}


async def enforce(raw_spec: dict, test_params: dict[str, Any], sr=None) -> dict:
    """Bước bắt buộc khi đăng: phải chọn kiểu, và kiểu đó phải đúng quy tắc. {ok: False, ...} nếu không."""
    mode = (raw_spec.get("delivery") or {}).get("mode")
    if not mode:
        return tools.err("delivery", "Choose how callers get the data: set delivery.mode to "
                                     + ("sync, both or async" if xp.ENABLED else "sync"))
    res = await check(raw_spec, test_params, sr)
    if not res["ok"] or mode in res["allowed"]:
        return res
    may = f"Allowed: {', '.join(res['allowed'])}" if res["allowed"] else "No mode is allowed yet"
    return {**res, **tools.err("delivery", f"delivery.mode {mode} does not follow the rules. {res['reason']}. {may}.")}
