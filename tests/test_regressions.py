"""P0–P4 回归测试（stdlib unittest，容器内直接跑：python -m unittest discover -s tests）。

覆盖：
1. layout.html 头像首字母 —— 会话缺 name / name 为空 / 未登录都不能再抛 500；
2. analytics._kpis —— 4 个指标必须合并成 1 条 SQL（远端插件按条计费，条数就是耗时）；
3. users._load_users —— 上游 /Users 有短 TTL 缓存，失败时能用旧数据兜底；
4. core.upstream —— 连续失败后熔断，熔断期不再向上游发请求。
"""
import os
import sys
import time
import unittest
from unittest import mock

APP_ROOT = os.environ.get("EP_APP_ROOT", "/app")
sys.path.insert(0, APP_ROOT)

TEMPLATES_DIR = os.environ.get("EP_TEMPLATES", os.path.join(APP_ROOT, "templates"))


class LayoutAvatarTest(unittest.TestCase):
    """P0：/history /calendar /points /cards /announce 整页 500 的根因回归。"""

    @classmethod
    def setUpClass(cls):
        from jinja2 import Environment, FileSystemLoader
        cls.env = Environment(loader=FileSystemLoader(TEMPLATES_DIR), autoescape=True)

    def _render(self, user):
        tpl = self.env.get_template("layout.html")
        ctx = {"user": user, "request": None}
        return tpl.render(**ctx)

    def test_user_without_name_renders(self):
        # 旧版本会话只有 id / is_admin，没有 name —— 修复前这里抛 UndefinedError
        html = self._render({"id": "u1", "is_admin": True})
        self.assertIn('class="p-avatar"', html)
        self.assertIn(">A<", html.replace("\n", "").replace(" ", ""))

    def test_user_with_empty_name_renders(self):
        html = self._render({"id": "u1", "name": "", "is_admin": True})
        self.assertIn('class="p-avatar"', html)

    def test_user_none_renders(self):
        html = self._render(None)
        self.assertIn('class="p-avatar"', html)

    def test_user_name_initial_uppercased(self):
        html = self._render({"id": "u1", "name": "alice", "is_admin": True})
        self.assertIn('class="p-avatar">A<', html.replace("\n", "").replace(" ", ""))

    def test_user_name_single_char(self):
        html = self._render({"id": "u1", "name": "李", "is_admin": True})
        self.assertIn("李", html)


class KpiQueryCountTest(unittest.TestCase):
    """P4：overview 的 KPI 必须一条 SQL 拿齐 4 个指标。"""

    def test_single_query_returns_all_kpis(self):
        from app.routers import analytics

        row = {"c": 12, "u": 3, "s": 3600, "i": 7}
        with mock.patch.object(analytics, "query_db", return_value=[row]) as q:
            out = analytics._kpis("WHERE 1=1", [])
        self.assertEqual(q.call_count, 1)
        self.assertEqual(out, {"plays": 12, "users": 3, "duration": 3600, "items": 7})

    def test_empty_result_is_zeroed(self):
        from app.routers import analytics

        with mock.patch.object(analytics, "query_db", return_value=[]):
            out = analytics._kpis("WHERE 1=1", [])
        self.assertEqual(out, {"plays": 0, "users": 0, "duration": 0, "items": 0})

    def test_query_failure_does_not_raise(self):
        from app.routers import analytics

        with mock.patch.object(analytics, "query_db", side_effect=RuntimeError("boom")):
            out = analytics._kpis("WHERE 1=1", [])
        self.assertEqual(out["plays"], 0)


class UsersCacheTest(unittest.TestCase):
    """P4：/api/manage/users 的上游列表缓存与旧数据兜底。"""

    def setUp(self):
        from app.routers import users

        self.users = users
        users._USERS_CACHE["ts"] = 0.0
        users._USERS_CACHE["data"] = None

    def test_second_call_hits_cache(self):
        fake = mock.Mock(status_code=200)
        fake.json.return_value = [{"Id": "u1", "Name": "a"}]
        with mock.patch.object(self.users.media_api, "get", return_value=fake) as g:
            first, err1 = self.users._load_users()
            second, err2 = self.users._load_users()
        self.assertIsNone(err1)
        self.assertIsNone(err2)
        self.assertEqual(first, second)
        self.assertEqual(g.call_count, 1)

    def test_stale_cache_on_upstream_error(self):
        self.users._USERS_CACHE["data"] = [{"Id": "u1", "Name": "cached"}]
        self.users._USERS_CACHE["ts"] = time.time() - self.users._USERS_TTL - 5
        with mock.patch.object(self.users.media_api, "get", side_effect=RuntimeError("down")):
            data, err = self.users._load_users()
        self.assertIsNone(err)
        self.assertEqual(data[0]["Name"], "cached")

    def test_error_when_no_cache(self):
        with mock.patch.object(self.users.media_api, "get", side_effect=RuntimeError("down")):
            data, err = self.users._load_users()
        self.assertIsNone(data)
        self.assertTrue(err)

    def test_expired_scan_is_throttled(self):
        self.users._EXPIRED_STATE["last"] = 0.0
        self.users._EXPIRED_STATE["running"] = False
        calls = []
        real_query = self.users.query_db

        def fake_query(sql, params=(), **kw):
            calls.append(sql)
            return []

        self.users.query_db = fake_query
        try:
            self.users.check_expired_users()
            first = len(calls)
            self.users.check_expired_users()   # 5 分钟内第二次应直接返回
            second = len(calls)
        finally:
            self.users.query_db = real_query
        self.assertEqual(first, 1)
        self.assertEqual(second, 1)


class UpstreamBreakerTest(unittest.TestCase):
    """P3：上游连续失败后熔断，且不再每个周期都去撞。"""

    def setUp(self):
        from app.core import upstream

        self.up = upstream
        upstream._STATE.clear()

    def tearDown(self):
        self.up._STATE.clear()

    def test_opens_after_threshold_and_stops_calling(self):
        with mock.patch.object(self.up.requests, "get", side_effect=RuntimeError("dns")) as g:
            for _ in range(self.up.FAIL_THRESHOLD):
                self.assertIsNone(self.up.resilient_get("http://x/y", retries=0))
            self.assertTrue(self.up.is_open())
            self.assertIsNone(self.up.resilient_get("http://x/y", retries=0))
        self.assertEqual(g.call_count, self.up.FAIL_THRESHOLD)

    def test_success_resets_failures(self):
        ok = mock.Mock(status_code=200)
        with mock.patch.object(self.up.requests, "get", side_effect=[RuntimeError("x"), ok]) as g:
            self.assertIsNone(self.up.resilient_get("http://x/y", retries=0))
            self.assertIsNotNone(self.up.resilient_get("http://x/y", retries=0))
        self.assertEqual(g.call_count, 2)
        self.assertFalse(self.up.is_open())

    def test_5xx_counts_as_failure(self):
        bad = mock.Mock(status_code=503)
        with mock.patch.object(self.up.requests, "get", return_value=bad):
            for _ in range(self.up.FAIL_THRESHOLD):
                self.assertIsNone(self.up.resilient_get("http://x/y", retries=0))
        self.assertTrue(self.up.is_open())


if __name__ == "__main__":
    unittest.main(verbosity=2)
