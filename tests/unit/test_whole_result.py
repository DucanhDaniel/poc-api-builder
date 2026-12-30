"""Data API trả cả kết quả, không phân trang: trần 25 MB, ngân sách RAM, LIMIT do người viết SQL đặt.
  cd dapi && python -X utf8 -m unittest discover -s ../tests/unit -t ../tests/unit"""
import datetime as dt
import unittest
from unittest import mock

from test_delivery import MB, SPEC, TEST, FakeSR, core, run, tools, with_mode  # nạp trước: đặt biến môi trường
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

LIMIT_PARAM = {"type": "int", "default": 10, "le": 100}


def paged(**params):
    return {**SPEC, "params": {**SPEC["params"], **params}}


class Call(unittest.TestCase):
    def call(self, spec, sr, params=None, headers=None):
        app = FastAPI()
        app.add_exception_handler(core.ApiError, core.app.exception_handlers[core.ApiError])
        app.add_exception_handler(core.RequestValidationError, core.app.exception_handlers[core.RequestValidationError])
        core.ApiRegistry().install(app, {}, [core.build_api(core.ApiSpec.model_validate(spec))])
        with mock.patch.object(core, "db", sr), mock.patch.object(core, "IMPERSONATE", False):
            r = TestClient(app).get("/v1/t", params={**TEST, **(params or {})}, headers=headers or {})
        self.assertEqual(core.budget.used, 0, "ngân sách phải trả hết sau mỗi request")
        return r

    def test_whole_result(self):
        r = self.call(SPEC, FakeSR(12_345))
        self.assertEqual((r.status_code, list(r.json()), len(r.json()["items"])), (200, ["items"], 12_345))
        self.assertEqual(r.headers["x-row-count"], "12345")
        self.assertEqual(r.json()["items"][12_344]["id"], 12_344)
        self.assertEqual(self.call(SPEC, FakeSR(0)).json(), {"items": []})

    def test_sql_runs_as_written(self):
        sr = FakeSR(1)
        self.call(SPEC, sr)
        self.assertEqual(sr.calls, [("SELECT id, name FROM a.t WHERE d BETWEEN ? AND ?",
                                     (dt.date(2026, 11, 25), dt.date(2026, 11, 30)))])

    def test_too_large(self):
        for mode, says_export in (("both", True), ("sync", False)):
            for headers in ({}, {"accept": "text/csv"}):
                r = self.call(with_mode(mode), FakeSR(300_000, width=200), headers=headers)
                e = r.json()["error"]
                self.assertEqual((r.status_code, e["code"]), (422, "RESULT_TOO_LARGE"))
                self.assertEqual("disposition=export" in e["hint"], says_export)

    def test_just_under_the_limit(self):
        r = self.call(SPEC, FakeSR(100_000, width=230))
        self.assertEqual(r.status_code, 200)
        self.assertGreater(len(r.content), 24 * MB)

    def test_budget(self):
        with mock.patch.object(core.budget, "total", 5 * MB):
            r = self.call(SPEC, FakeSR(50_000, width=200))
            self.assertEqual((r.status_code, r.json()["error"]["code"]), (503, "OVERLOADED"))
            self.assertIn("retry-after", r.headers)
            core.budget.used = 5 * MB   # hết sạch: response nhỏ vẫn chạy
            try:
                with mock.patch.object(self, "assertEqual"):
                    self.assertTrue(self.call(SPEC, FakeSR(1000)).status_code == 200)
            finally:
                core.budget.used = 0

    def test_writer_stops_when_request_is_gone(self):
        hold = core._Hold()
        w = core.ResultWriter(core.build_api(core.ApiSpec.model_validate(SPEC)), False, hold=hold)
        w.start(["id", "name"])
        self.assertTrue(w.add([(1, "a")]))
        hold.release()
        self.assertFalse(w.add([(2, "b")]))
        self.assertEqual(core.budget.used, 0)

    def test_old_paging_params_are_refused_unless_declared(self):
        for p in ({"limit": 5}, {"cursor": "x"}):
            r = self.call(SPEC, FakeSR(1), p)
            self.assertEqual((r.status_code, r.json()["error"]["code"]), (400, "INVALID_PARAMS"))
        spec = {**paged(limit=LIMIT_PARAM, cursor={"type": "int", "default": 0}),
                "sql": SPEC["sql"] + " AND id > :cursor ORDER BY id LIMIT :limit"}
        sr = FakeSR(5)
        self.assertEqual(self.call(spec, sr, {"limit": 5, "cursor": 7}).status_code, 200)
        self.assertEqual(sr.calls[0][1][2:], (7, 5))
        for bad in (-1, 101):
            self.assertEqual(self.call(spec, sr, {"limit": bad}).status_code, 400)

    def test_null_in_any_column(self):
        class Nulls(FakeSR):
            def execute_raw(self, sql, args, timeout, prepared=None, sink=None):
                sink.start(["id", "name"])
                sink.add([(None, None)])
                return [], []
        self.assertEqual(self.call(SPEC, Nulls(1)).json(), {"items": [{"id": None, "name": None}]})
        self.assertEqual(self.call(SPEC, Nulls(1), headers={"accept": "text/csv"}).text, "id,name\r\n,\r\n")


class Spec(unittest.TestCase):
    def ok(self, spec):
        return core.ApiSpec.model_validate(spec)

    def test_limit_in_sql(self):
        self.ok({**SPEC, "sql": SPEC["sql"] + " LIMIT 100"})
        self.ok({**paged(n=LIMIT_PARAM), "sql": SPEC["sql"] + " LIMIT :n"})
        for bad in ({"type": "str", "required": True}, {"type": "int"}):
            with self.assertRaisesRegex(ValidationError, "LIMIT or OFFSET"):
                self.ok({**paged(n=bad), "sql": SPEC["sql"] + " LIMIT :n"})
        with self.assertRaisesRegex(ValidationError, "undeclared"):
            self.ok({**SPEC, "sql": SPEC["sql"] + " AND id > :_after"})

    def test_which_params_are_in_limit(self):
        for sql, both, offset in (("a = :a LIMIT :n", {"n"}, set()), ("LIMIT :n OFFSET :m", {"n", "m"}, {"m"}),
                                  ("limit :m , :n", {"m", "n"}, {"m"}), ("LIMIT 5, :n", {"n"}, set()),
                                  ("a = 'LIMIT :x' -- limit :y\n", set(), set()), ("rate_limit = :a", set(), set())):
            self.assertEqual((core.limit_params(sql), core.offset_params(sql)), (both, offset), sql)
            self.assertEqual(core.needs_text(core.compile_sql(sql)[0]), bool(both), sql)

    def test_old_spec_from_the_portal_still_loads(self):
        old = {**SPEC, "pagination": {"key": "id"}, "default_limit": 100, "max_limit": 5000,
               "delivery": {"mode": "both", "exceptions": ["first_pages"]}}
        spec = tools.clean_spec(old)
        self.assertEqual(spec["delivery"], {"mode": "both"})
        self.assertFalse({"pagination", "default_limit", "max_limit"} & set(spec))
        self.ok(spec)
        self.assertEqual(tools.breaking_changes(old, spec), [])

    def test_preview(self):
        r = run(tools.preview(SPEC, TEST, FakeSR(5000), 200))
        self.assertEqual((len(r["body"]["items"]), r["more"]), (200, True))
        r = run(tools.preview(SPEC, TEST, FakeSR(200), 200))
        self.assertEqual((len(r["body"]["items"]), r["more"]), (200, False))
        r = run(tools.preview(SPEC, TEST, FakeSR(300_000, width=200)))   # quá trần: phần đầu, không lỗi
        self.assertEqual((r["status"], r["more"]), (200, True))
        self.assertEqual(core.budget.used, 0)


if __name__ == "__main__":
    unittest.main()
