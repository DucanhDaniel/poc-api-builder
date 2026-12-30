"""Phần Request / Response của trang API (catalog.describe): ví dụ phải khớp với cách API trả lời thật."""

import ast
import unittest

from test_delivery import catalog, core  # nạp trước: đặt biến môi trường

SPEC = {"name": "t", "group": "g", "owner": "o", "summary": "s", "path": "/v1/t", "timeout_sec": 30, "date_range": ["from_date", "to_date"], "max_date_range_days": 31,
        "delivery": {"mode": "sync"}, "sql": "SELECT province, total FROM a.t",
        "params": {"to_date": {"type": "date", "required": True}, "province": {"type": "str"},
                   "from_date": {"type": "date", "required": True}},
        "response": {"province": "str", "total": "int"}}


class ApiDoc(unittest.TestCase):
    def test_request_examples(self):
        d = catalog.describe(SPEC, [], {"from_date": "2026-01-01", "to_date": "2026-01-02"})
        self.assertIn("/v1/t?from_date=2026-01-01&to_date=2026-01-02", d["example"]["curl"])
        self.assertNotIn("province", d["example"]["curl"])
        ast.parse(d["example"]["python"])
        self.assertIn('"from_date": "2026-01-01"', d["example"]["python"])

    def test_no_params(self):
        d = catalog.describe({**SPEC, "params": {}, "date_range": None}, [], {})
        self.assertNotIn("params=", d["example"]["python"])
        ast.parse(d["example"]["python"])
        self.assertEqual(d["errors"][0]["body"]["error"]["details"][0]["type"], "extra_forbidden")

    def test_errors(self):
        errors = {e["status"]: e for e in catalog.describe(SPEC, [], {})["errors"]}
        self.assertEqual(sorted(errors), [400, 401, 403, 422, 429, 504])
        self.assertEqual(errors[400]["body"]["error"]["details"][0]["loc"], ["query", "from_date"])
        self.assertEqual(errors[422]["body"]["error"]["message"], core._too_large(core.ApiSpec(**SPEC)).body.message)
        for e in errors.values():
            core.ErrorResponse(**e["body"])     # đúng khuôn lỗi thật
            self.assertEqual(e["code"], e["body"]["error"]["code"])


if __name__ == "__main__":
    unittest.main()
