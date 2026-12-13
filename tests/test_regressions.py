"""P0–P4 与榜单慢点优化的回归测试（stdlib unittest，容器内直接跑：
python -m unittest discover -s tests）。

覆盖：
1. layout.html 头像首字母 —— 会话缺 name / name 为空 / 未登录都不能再抛 500；
2. analytics._kpis —— 4 个指标必须合并成 1 条 SQL（远端插件按条计费，条数就是耗时）；
3. core.users_cache —— /Users 全站共享一份，过期先给旧值、后台刷新；
4. core.upstream —— 连续失败后熔断，熔断期不再向上游发请求；
5. analytics._swr —— 榜单接口的 stale-while-revalidate；
6. analytics._rank_profile —— Top-N 画像合并查询与原口径一致，失败可回退；
7. analytics._poster_map / _fill_posters —— 海报批量解析与单片回退。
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
    """P4/慢点：/Users 共享缓存（用户页与报表共用一份，失败时用旧数据兜底）。"""

    def setUp(self):
        from app.core import users_cache

        self.uc = users_cache
        users_cache._DATA = None
        users_cache._TS = 0.0
        users_cache._ERR = ""
        users_cache._NEXT_TRY = 0.0
        users_cache._REFRESHING = False

    def tearDown(self):
        self.uc._DATA = None
        self.uc._TS = 0.0
        self.uc._ERR = ""
        self.uc._NEXT_TRY = 0.0
        self.uc._REFRESHING = False

    def _fake_users(self, names=("a",)):
        fake = mock.Mock(status_code=200)
        fake.json.return_value = [{"Id": "u%d" % i, "Name": n} for i, n in enumerate(names)]
        return fake

    def test_second_call_hits_cache(self):
        from app.routers import users

        with mock.patch.object(users.media_api, "get", return_value=self._fake_users()) as g:
            first, err1 = self.uc.get_users()
            second, err2 = self.uc.get_users()
            via_users_router, err3 = users._load_users()
        self.assertIsNone(err1)
        self.assertIsNone(err2)
        self.assertIsNone(err3)
        self.assertEqual(first, second)
        self.assertEqual(via_users_router, first)
        self.assertEqual(g.call_count, 1)   # 三个入口共用一次上游往返

    def test_stale_value_served_without_blocking(self):
        self.uc._DATA = [{"Id": "u1", "Name": "cached"}]
        self.uc._TS = time.time() - self.uc.TTL - 5
        with mock.patch.object(self.uc, "_kick_refresh") as kick:
            data, err = self.uc.get_users()
        self.assertIsNone(err)
        self.assertEqual(data[0]["Name"], "cached")
        self.assertEqual(kick.call_count, 1)   # 只安排后台刷新，不阻塞调用方

    def test_error_when_no_cache(self):
        with mock.patch.object(self.uc.media_api, "get", side_effect=RuntimeError("down")):
            data, err = self.uc.get_users()
        self.assertIsNone(data)
        self.assertTrue(err)

    def test_invalidate_forces_refresh(self):
        self.uc._DATA = [{"Id": "u1", "Name": "old"}]
        self.uc._TS = time.time()
        with mock.patch.object(self.uc, "_kick_refresh"):
            self.uc.invalidate()
        self.assertEqual(self.uc._TS, 0.0)
        with mock.patch.object(self.uc.media_api, "get", return_value=self._fake_users(("new",))):
            data, _err = self.uc.get_users()
        self.assertEqual(data[0]["Name"], "new")

    def test_name_and_admin_map(self):
        self.uc._DATA = [
            {"Id": "u1", "Name": "alice", "Policy": {}},
            {"Id": "u2", "Name": "root", "Policy": {"IsAdministrator": True}},
        ]
        self.uc._TS = time.time()
        self.assertEqual(self.uc.get_name_map(), {"u1": "alice", "u2": "root"})
        self.assertEqual(self.uc.get_admin_id(), "u2")

    def test_expired_scan_is_throttled(self):
        from app.routers import users

        users._EXPIRED_STATE["last"] = 0.0
        users._EXPIRED_STATE["running"] = False
        calls = []
        real_query = users.query_db

        def fake_query(sql, params=(), **kw):
            calls.append(sql)
            return []

        users.query_db = fake_query
        try:
            users.check_expired_users()
            first = len(calls)
            users.check_expired_users()   # 5 分钟内第二次应直接返回
            second = len(calls)
        finally:
            users.query_db = real_query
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


class SwrCacheTest(unittest.TestCase):
    """榜单类接口的 stale-while-revalidate。"""

    def setUp(self):
        from app.routers import analytics

        self.a = analytics
        analytics._CACHE.clear()
        analytics._REBUILDING.clear()

    def tearDown(self):
        self.a._CACHE.clear()
        self.a._REBUILDING.clear()

    def test_fresh_hit_does_not_rebuild(self):
        self.a._cache_set("k", {"v": 1})
        build = mock.Mock(return_value={"v": 2})
        self.assertEqual(self.a._swr("k", build), {"v": 1})
        self.assertEqual(build.call_count, 0)

    def test_stale_hit_returns_old_and_rebuilds_async(self):
        self.a._cache_set("k", {"v": 1})
        self.a._CACHE["k"] = (time.time() - self.a._CACHE_TTL - 1, {"v": 1})
        build = mock.Mock(return_value={"v": 2})
        with mock.patch.object(self.a, "_rebuild_async") as rb:
            self.assertEqual(self.a._swr("k", build), {"v": 1})
        self.assertEqual(rb.call_count, 1)
        self.assertEqual(build.call_count, 0)

    def test_no_value_builds_synchronously(self):
        build = mock.Mock(return_value={"v": 2})
        self.assertEqual(self.a._swr("k", build), {"v": 2})
        self.assertEqual(build.call_count, 1)

    def test_build_failure_falls_back_to_stale(self):
        self.a._CACHE["k"] = (time.time() - self.a._CACHE_STALE - 1, {"v": 1})
        build = mock.Mock(side_effect=RuntimeError("boom"))
        self.assertEqual(self.a._swr("k", build), {"v": 1})

    def test_build_failure_without_cache_raises(self):
        build = mock.Mock(side_effect=RuntimeError("boom"))
        with self.assertRaises(RuntimeError):
            self.a._swr("k", build)


class UserRankProfileTest(unittest.TestCase):
    """用户排行：Top-N 画像合并查询必须与原两条查询同口径。"""

    def setUp(self):
        from app.routers import analytics

        self.a = analytics

    def test_merged_query_picks_max_pair_per_user(self):
        merged = [
            {"uid": "u1", "c": "Chrome", "d": "PC", "h": "20", "n": 5},
            {"uid": "u1", "c": "Chrome", "d": "PC", "h": "21", "n": 3},
            {"uid": "u1", "c": "App", "d": "Phone", "h": "20", "n": 9},
            {"uid": "u2", "c": "", "d": "TV", "h": "08", "n": 2},
            {"uid": "u2", "c": "Firefox", "d": "", "h": "09", "n": 4},
        ]
        with mock.patch.object(self.a, "query_db", return_value=merged):
            cli, dev, hours = self.a._rank_profile(["u1", "u2"], "WHERE 1=1", [])
        self.assertEqual(cli["u1"], "App")
        self.assertEqual(dev["u1"], "Phone")
        # u2 的客户端与设备来自不同记录，和旧口径一致（各自独立挑）
        self.assertEqual(cli["u2"], "Firefox")
        self.assertEqual(dev["u2"], "TV")
        self.assertEqual(hours["u1"][20], 14)
        self.assertEqual(hours["u1"][21], 3)
        self.assertEqual(len(hours["u1"]), 24)

    def test_falls_back_when_plugin_returns_nothing(self):
        calls = []

        def fake_query(sql, params=()):
            calls.append(sql)
            if "ClientName AS c" in sql and "substr(DateCreated,12,2) AS h" in sql:
                return []                       # 合并查询：插件静默返回 0 行
            if "ClientName AS c" in sql:
                return [{"uid": "u1", "c": "Chrome", "d": "PC", "n": 7}]
            return [{"uid": "u1", "h": "10", "n": 2}]

        with mock.patch.object(self.a, "query_db", side_effect=fake_query):
            cli, dev, hours = self.a._rank_profile(["u1"], "WHERE 1=1", [])
        self.assertEqual(cli["u1"], "Chrome")
        self.assertEqual(dev["u1"], "PC")
        self.assertEqual(hours["u1"][10], 2)
        self.assertEqual(len(calls), 3)         # 合并 + 兜底两条

    def test_falls_back_on_exception(self):
        def fake_query(sql, params=()):
            if "substr(DateCreated,12,2) AS h" in sql and "ClientName" in sql:
                raise RuntimeError("bad sql")
            if "ClientName AS c" in sql:
                return [{"uid": "u1", "c": "App", "d": "Phone", "n": 1}]
            return [{"uid": "u1", "h": "01", "n": 1}]

        with mock.patch.object(self.a, "query_db", side_effect=fake_query):
            cli, dev, _hours = self.a._rank_profile(["u1"], "WHERE 1=1", [])
        self.assertEqual((cli.get("u1"), dev.get("u1")), ("App", "Phone"))

    def test_empty_user_list_skips_queries(self):
        with mock.patch.object(self.a, "query_db") as q:
            cli, dev, hours = self.a._rank_profile([], "WHERE 1=1", [])
        self.assertEqual((cli, dev, hours), ({}, {}, {}))
        self.assertEqual(q.call_count, 0)


class PosterBatchTest(unittest.TestCase):
    """热门内容：海报改为一次批量解析 SeriesId，失败回退单片。"""

    def setUp(self):
        from app.routers import analytics

        self.a = analytics

    def test_batch_map_resolves_episode_series(self):
        res = mock.Mock(status_code=200)
        res.json.return_value = {"Items": [{"Id": "e1", "SeriesId": "s1"},
                                           {"Id": "e2", "SeriesId": "s2"}]}
        items = [{"item_id": "e1", "item_type": "Episode"},
                 {"item_id": "m1", "item_type": "Movie"}]
        with mock.patch.object(self.a, "_admin_id", return_value="admin"), \
                mock.patch.object(self.a.media_api, "get", return_value=res) as g:
            out = self.a._poster_map(items)
        self.assertEqual(out, {"e1": "s1", "e2": "s2"})
        self.assertEqual(g.call_count, 1)          # 只看剧集，且只发一次请求
        self.assertIn("Ids=e1", g.call_args[0][0])

    def test_movie_uses_own_id_and_episode_uses_series(self):
        items = [{"item_id": "e1", "item_type": "Episode"},
                 {"item_id": "m1", "item_type": "Movie"}]
        with mock.patch.object(self.a, "_poster_map", return_value={"e1": "s1"}), \
                mock.patch.object(self.a, "_poster_for", side_effect=lambda i, t: "/x/%s" % i):
            self.a._fill_posters(items)
        self.assertTrue(items[0]["poster"].endswith("item_id=s1&type=Primary"))
        self.assertEqual(items[1]["poster"], "/x/m1")   # 电影走单片回退

    def test_falls_back_when_batch_unavailable(self):
        items = [{"item_id": "e1", "item_type": "Episode"}]
        with mock.patch.object(self.a, "_poster_map", return_value={}), \
                mock.patch.object(self.a, "_poster_for", return_value="/single/e1") as p:
            self.a._fill_posters(items)
        self.assertEqual(items[0]["poster"], "/single/e1")
        self.assertEqual(p.call_count, 1)

    def test_no_episode_no_batch_request(self):
        with mock.patch.object(self.a.media_api, "get") as g:
            self.assertEqual(self.a._poster_map([{"item_id": "m1", "item_type": "Movie"}]), {})
        self.assertEqual(g.call_count, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
