"""Kiểm sức khỏe API định kỳ: chạy bằng chính những người đã được duyệt."""
import unittest
from unittest import mock

from test_delivery import SPEC, TEST, apis, core, run  # nạp trước: đặt biến môi trường


async def _none(*a, **k):
    return None


class Health(unittest.TestCase):
    def health(self, users, probe=None, sample=None):
        async def rows(*a, **k):
            return [{"name": "t", "spec": SPEC, "test_params": TEST}]

        async def users_of(name):
            return users

        async def run_sample(*a, **k):
            return sample or {"ok": True}
        with mock.patch.object(apis.db, "fetch", rows), mock.patch.object(apis.db, "execute", _none), \
                mock.patch.object(apis.access, "users_of", users_of), \
                mock.patch.object(apis.access, "runner_as", lambda u: u), \
                mock.patch.object(apis.S, "GRANT_PROPAGATION_SEC", 0), \
                mock.patch.object(apis.tools, "run_sample", run_sample), \
                mock.patch.object(core, "probe_sql", mock.Mock(side_effect=probe)) as p:
            r = run(apis.health_check())[0]
        return r["health"], r["detail"], p

    def test_nobody_approved(self):
        state, detail, probe = self.health([])
        self.assertEqual(state, "unknown")
        self.assertIn("Nobody is approved", detail)
        probe.assert_not_called()

    def test_runs_as_every_approved_user(self):
        state, _, probe = self.health(["x", "y"])
        self.assertEqual((state, [c.args[1] for c in probe.call_args_list]), ("ok", ["x", "y"]))

    def test_broken_api(self):
        state, detail, _ = self.health(["x"], core.ApiDefinitionError("t: column gone"))
        self.assertEqual((state, detail), ("error", "User x: t: column gone"))

    def test_starrocks_down_is_not_an_api_error(self):
        state, detail, _ = self.health(["x"], core.ApiError(503, "DB_UNAVAILABLE", "StarRocks unavailable"))
        self.assertEqual(state, "unknown")
        self.assertIn("DB_UNAVAILABLE", detail)


if __name__ == "__main__":
    unittest.main()
