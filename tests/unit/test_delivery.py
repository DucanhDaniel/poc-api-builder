"""Công tắc đồng bộ / bất đồng bộ (delivery). Không cần StarRocks, Postgres hay Redis: runner và DB giả lập.
  cd dapi && python -X utf8 -m unittest discover -s ../tests/unit -t ../tests/unit"""
import asyncio
import datetime as dt
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "dapi"))
os.environ.update(API_STARTUP_LOAD="false", EXPORT_ENABLED="true", API_RELOAD_INTERVAL_SEC="0")
for k in ("DAPI_DB_URL", "KEYCLOAK_PUBLIC_URL", "DAPI_PORTAL_CLIENT_SECRET", "DAPI_CONTROL_CLIENT_SECRET"):
    os.environ.setdefault(k, "unit-test")

from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import apitools as tools  # noqa: E402
from app import main as core  # noqa: E402
from app.control import apis, catalog, delivery, exports  # noqa: E402

MB = delivery.MB
SPEC = {"name": "t", "path": "/v1/t", "group": "g", "owner": "o", "summary": "s",
        "date_range": ["from_date", "to_date"], "max_date_range_days": 31,
        "params": {"from_date": {"type": "date", "required": True}, "to_date": {"type": "date", "required": True}},
        "response": {"id": "int", "name": "str"},
        "sql": "SELECT id, name FROM a.t WHERE d BETWEEN :from_date AND :to_date"}
TEST = {"from_date": "2026-11-25", "to_date": "2026-11-30"}


class FakeSR(core._Runner):
    """Trả `total` dòng, cột name dài `width`; giả là SQL chạy exec_ms."""

    def __init__(self, total, width=100, exec_ms=50, label="x"):
        self.total, self.width, self.exec_ms, self.label, self.calls = total, width, exec_ms, label, []

    def execute_raw(self, sql, args, timeout, prepared=None, sink=None):
        self.calls.append((sql, args))
        if "COUNT(*)" in sql:
            return [("n", 8)], [(self.total,)]
        rows = [(i, "x" * self.width) for i in range(self.total)]
        if (tm := core._timing.get()) is not None:
            tm["exec"], tm["fetch"] = self.exec_ms, 0.0
        if sink:
            sink.start(["id", "name"])
            for i in range(0, len(rows), core.FETCH_BATCH):   # như run_on: từng lô, dừng khi sink thôi nhận
                if not sink.add(rows[i:i + core.FETCH_BATCH]):
                    break
            return [("id", 8), ("name", 253)], []
        return [("id", 8), ("name", 253)], rows


def run(coro):
    return asyncio.run(coro)


def with_mode(mode, exceptions=()):
    return {**SPEC, "delivery": {"mode": mode, "exceptions": list(exceptions)}}


class Rules(unittest.TestCase):
    def ev(self, mb, ms=100, exc=(), export=True):
        return delivery.evaluate({"total_mb": mb, "sql_ms": ms}, list(exc), export)

    def test_size(self):
        for mb, want in ((0, ["sync"]), (25, ["sync"]), (25.1, ["async"]), (700, ["async"]), (700.1, [])):
            self.assertEqual(self.ev(mb)["allowed"], want, mb)

    def test_slow_sql(self):
        self.assertEqual(self.ev(0.2, ms=10_000)["allowed"], ["sync"])
        self.assertEqual(self.ev(0.2, ms=10_001)["allowed"], ["async"])
        self.assertEqual(self.ev(144, ms=25_000, exc=["narrow"])["allowed"], ["async"])

    def test_exceptions(self):
        self.assertEqual(self.ev(144)["ask"], ["narrow"])
        self.assertEqual(self.ev(144, exc=["narrow"])["allowed"], ["both", "async"])
        self.assertEqual(self.ev(800, exc=["narrow"])["allowed"], [])
        self.assertEqual(self.ev(800, exc=["off_peak"])["allowed"], ["async"])
        self.assertEqual(self.ev(800, exc=["off_peak", "narrow"])["allowed"], ["both", "async"])

    def test_exception_that_does_not_apply_is_ignored(self):
        self.assertEqual(self.ev(5, exc=["narrow", "off_peak"])["allowed"], ["sync"])
        self.assertEqual(self.ev(5)["ask"], [])

    def test_export_disabled(self):
        self.assertEqual(self.ev(5, export=False)["allowed"], ["sync"])
        self.assertEqual(self.ev(144, export=False)["allowed"], [])
        self.assertEqual(self.ev(144, exc=["narrow"], export=False)["allowed"], ["sync"])
        self.assertEqual(self.ev(800, exc=["narrow"], export=False)["allowed"], [])
        self.assertEqual(self.ev(800, exc=["narrow", "off_peak"], export=False)["allowed"], ["sync"])
        self.assertEqual(self.ev(5, ms=12_000, export=False)["allowed"], [])
        for mb, ms, exc in ((5, 100, []), (144, 100, []), (144, 100, ["narrow"]), (800, 100, []), (5, 12_000, [])):
            self.assertNotRegex(self.ev(mb, ms=ms, exc=exc, export=False)["reason"].lower(), "file|export")

    def test_async_api_while_export_is_off(self):
        with mock.patch.object(core.xp, "ENABLED", False), self.assertRaises(core.ApiError) as e:
            core._check_delivery(SimpleNamespace(delivery_mode="async"), "inline")
        self.assertEqual((e.exception.status, e.exception.body.code), (503, "EXPORT_UNAVAILABLE"))


class Measure(unittest.TestCase):
    def setUp(self):
        delivery._cache.clear()

    def test_size_and_widened_dates(self):
        sr = FakeSR(400_000, width=200)
        m = run(delivery.measure(SPEC, TEST, sr))
        self.assertEqual(m["rows"], 400_000)
        self.assertAlmostEqual(m["total_mb"], 400_000 * 225 / MB, delta=4)
        self.assertEqual(m["params"], {"from_date": "2026-10-31", "to_date": "2026-11-30"})
        count = next(c for c in sr.calls if "COUNT(*)" in c[0])
        self.assertEqual(count[1], (dt.date(2026, 10, 31), dt.date(2026, 11, 30)))
        self.assertNotIn("LIMIT", count[0])
        self.assertEqual(len(sr.calls), delivery.SQL_RUNS + 1)

    def test_no_count_when_one_response_holds_everything(self):
        sr = FakeSR(50_000)
        self.assertEqual(run(delivery.measure(SPEC, TEST, sr))["rows"], 50_000)
        self.assertFalse(any("COUNT(*)" in c[0] for c in sr.calls))

    def test_page_size_param_is_measured_at_its_maximum(self):
        page = {"type": "int", "default": 10, "le": 5000}
        spec = {**SPEC, "params": {**SPEC["params"], "n": page, "skip": page},
                "sql": SPEC["sql"] + " ORDER BY id LIMIT :n OFFSET :skip"}
        m = run(delivery.measure(spec, {**TEST, "n": 20, "skip": 30}, FakeSR(10)))
        self.assertEqual((m["params"]["n"], m["params"]["skip"]), (5000, 30))

    def test_slow_sql_stops_early_and_cache(self):
        sr = FakeSR(10, exec_ms=12_000)
        run(delivery.measure(SPEC, TEST, sr))
        self.assertEqual(len(sr.calls), 1)
        run(delivery.measure({**SPEC, "summary": "other"}, TEST, sr))
        self.assertEqual(len(sr.calls), 1)                                  # dùng lại số đo
        run(delivery.measure({**SPEC, "max_date_range_days": 60}, TEST, sr))
        self.assertEqual(len(sr.calls), 2)
        run(delivery.measure(SPEC, TEST, FakeSR(10, label="khác")))         # người khác: đo riêng
        self.assertEqual(len(delivery._cache), 3)

    def test_enforce(self):
        big, small = FakeSR(400_000, width=300), FakeSR(10)
        self.assertIn("Choose how", run(delivery.enforce(SPEC, TEST, small))["error"])
        self.assertTrue(run(delivery.enforce(with_mode("sync"), TEST, small))["ok"])
        delivery._cache.clear()
        for mode, exc, ok in (("sync", (), False), ("both", (), False), ("async", (), True),
                              ("both", ("narrow",), True), ("sync", ("narrow",), False)):
            r = run(delivery.enforce(with_mode(mode, exc), TEST, big))
            self.assertEqual(r["ok"], ok, (mode, exc, r))
            if not ok:
                self.assertEqual(r["stage"], "delivery")
        self.assertIn("from_date", run(delivery.enforce(with_mode("sync"), {}, small))["error"])


class DataApi(unittest.TestCase):
    """Data API ép công tắc trên đường gọi HTTP thật."""

    def client(self, mode):
        app = FastAPI()
        app.add_exception_handler(core.ApiError, core.app.exception_handlers[core.ApiError])
        spec = SPEC if mode is None else with_mode(mode)
        core.ApiRegistry().install(app, {}, [core.build_api(core.ApiSpec.model_validate(spec))])
        return TestClient(app)

    def call(self, mode, extra=""):
        done = {"id": "j1", "status": "PENDING"}
        with mock.patch.object(core, "db", FakeSR(3)), mock.patch.object(core, "submit_export") as sub, \
                mock.patch.object(core, "IMPERSONATE", False):
            sub.return_value = core.JSONResponse(done, status_code=202)
            return self.client(mode).get("/v1/t", params={**TEST, **dict(p.split("=") for p in extra.split("&") if p)})

    def test_modes(self):
        for mode, extra, status, code in (
                (None, "", 200, None), (None, "disposition=export", 202, None),
                ("both", "", 200, None), ("both", "disposition=export", 202, None),
                ("sync", "", 200, None), ("sync", "disposition=export", 400, "EXPORT_NOT_OFFERED"),
                ("async", "", 400, "EXPORT_ONLY"), ("async", "disposition=inline", 400, "EXPORT_ONLY"),
                ("async", "disposition=export", 202, None)):
            r = self.call(mode, extra)
            self.assertEqual(r.status_code, status, (mode, extra, r.text))
            if code:
                self.assertEqual(r.json()["error"]["code"], code)

    def test_openapi(self):
        for mode, enum, default, has_202 in ((None, ["inline", "export"], "inline", True),
                                             ("sync", ["inline"], "inline", False), ("async", ["export"], None, True)):
            op = self.client(mode).get("/openapi.json").json()["paths"]["/v1/t"]["get"]
            s = next(p for p in op["parameters"] if p["name"] == "disposition")["schema"]
            self.assertEqual((s["enum"], s.get("default")), (enum, default))
            self.assertEqual("202" in op["responses"], has_202)
            self.assertEqual(op["x-delivery"], mode or "both")

    def test_test_run_of_async_api_still_works(self):
        r = run(tools.preview(with_mode("async"), TEST, FakeSR(3)))
        self.assertEqual((r["status"], len(r["body"]["items"]), r["sql_ms"]), (200, 3, 50.0))


class Portal(unittest.TestCase):
    USER = SimpleNamespace(username="admin", groups=["admins"], can=lambda p: True)

    def setUp(self):
        delivery._cache.clear()

    def call(self, coro_fn, pub_spec, sr):
        log = {"sql": [], "published": None}

        async def fetchrow(sql, *a, conn=None):
            if "v.spec FROM api a" in sql or "FROM api_version" in sql:
                return {"spec": pub_spec, "test_params": TEST, "author": "a", "note": "", "version": 1, "v": 2,
                        "check_result": None}
            return {"name": "t", "v": 2}

        async def execute(sql, *a, conn=None):
            log["sql"].append((sql, a))

        async def pub(name, version, spec, *a, **kw):
            log["published"] = (spec, kw)
            return {"ok": True, "version": version}

        class Tx:
            async def __aenter__(self): return None
            async def __aexit__(self, *a): return False

        async def noop(*a, **kw): return None
        with mock.patch.multiple(apis.db, fetchrow=fetchrow, execute=execute, transaction=lambda: Tx()), \
                mock.patch.object(apis, "_publish", pub), mock.patch.object(apis, "as_user", lambda u: sr), \
                mock.patch.object(apis.audit, "write", noop):
            try:
                return run(coro_fn()), log
            except HTTPException as e:
                return e, log

    def test_publish_refuses_wrong_mode(self):
        big = FakeSR(400_000, width=300)
        r, log = self.call(lambda: apis.publish("t", apis.PublishIn(), None, self.USER), with_mode("sync"), big)
        self.assertFalse(r["ok"])
        self.assertIsNone(log["published"])
        self.assertTrue(any("check_result" in s for s, _ in log["sql"]))
        r, log = self.call(lambda: apis.publish("t", apis.PublishIn(), None, self.USER), with_mode("async"), big)
        self.assertTrue(r["ok"], r)
        self.assertEqual(log["published"][1]["measured"]["rows"], 400_000)

    def test_switch(self):
        def go(mode, spec, sr, **kw):
            return self.call(lambda: apis.set_delivery("t", apis.DeliveryIn(mode=mode, **kw), None, self.USER), spec, sr)
        big, small = FakeSR(400_000, width=300, label="b"), FakeSR(10, label="s")
        self.assertFalse(go("both", SPEC, big)[0]["ok"])
        e, log = go("async", SPEC, big)                       # tắt gọi đồng bộ: phải xác nhận
        self.assertEqual((e.status_code, e.detail["code"]), (409, "BREAKING_CHANGE"))
        self.assertIsNone(log["published"])
        r, log = go("async", SPEC, big, ack_breaking=True)
        self.assertTrue(r["changed"])
        self.assertEqual(log["published"][0]["delivery"], {"mode": "async"})
        self.assertFalse(go("sync", {**SPEC, "delivery": {"mode": "sync"}}, small)[0]["changed"])

    def test_portal_export_refused_for_sync_only(self):
        e, _ = self.call(lambda: exports.create_export(exports.ExportIn(api="t", params=TEST), None, self.USER),
                         with_mode("sync"), None)
        self.assertEqual(e.status_code, 400)

    def test_breaking_changes_and_yaml(self):
        n = lambda a, b: len(tools.breaking_changes(a, b))  # noqa: E731
        self.assertEqual([n(SPEC, with_mode(m)) for m in ("sync", "both", "async")], [1, 0, 1])
        self.assertEqual(n(with_mode("sync"), with_mode("async")), 1)
        self.assertEqual(n(with_mode("async"), with_mode("both")), 0)
        spec = tools.clean_spec(with_mode("both"))
        self.assertEqual(spec["delivery"], {"mode": "both"})
        self.assertIn("delivery:\n  mode: both\n", tools.render_yaml(spec, "a"))

    def test_catalog(self):
        d = {m: catalog.describe(tools.clean_spec(with_mode(m)), [], TEST) for m in ("sync", "both", "async")}
        self.assertIsNone(d["sync"]["export"])
        self.assertTrue(d["both"]["export"] and d["async"]["export"])
        self.assertIn("disposition=export is required", " ".join(d["async"]["rules"]))


if __name__ == "__main__":
    unittest.main()
