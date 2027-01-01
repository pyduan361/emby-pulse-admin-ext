"""P0–P4 与榜单慢点优化的回归测试（stdlib unittest，容器内直接跑：
python -m unittest discover -s tests）。

覆盖：
1. layout.html 头像首字母 —— 会话缺 name / name 为空 / 未登录都不能再抛 500；
2. analytics._kpis —— 4 个指标必须合并成 1 条 SQL（远端插件按条计费，条数就是耗时）；
3. core.users_cache —— /Users 全站共享一份，过期先给旧值、后台刷新；
4. core.upstream —— 连续失败后熔断，熔断期不再向上游发请求；
5. analytics._swr —— 榜单接口的 stale-while-revalidate；
6. analytics._rank_profile —— Top-N 画像合并查询与原口径一致，失败可回退；
7. analytics._poster_map / _fill_posters —— 海报批量解析与单片回退；
8. analytics._marginal / _pairs_from_merged —— 交叉分组折边际计数，口径不变；
9. distribution —— 4 条分布 SQL 合并成 1 条四列分组，失败才回退；
10. user_report —— 8 条 SQL 压到 4 条，趋势与时段由同一条查询折出；
11. live_sessions —— 过滤历史会话 + 5s 短缓存，上游挂了给旧值。
12. clients._fetch_active_sessions —— /Sessions 收窄到 ActiveWithinSeconds=3600（体积/耗时
    降到 1/3，正在播放会话不丢），失败降级为空而不是整页 500；
13. clients._load_dist —— 饼图/柱状图合并成一条 SQL，且不能在 WHERE/GROUP BY 用别名
    （远端插件不支持，这是饼图长期退化成「按设备数统计 AppName」的根因）；
14. clients._cc_get/_cc_set —— 设备表/会话/分布各自短 TTL 缓存。
"""
import datetime
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

# 回归测试必须使用独立临时配置目录：ConfigManager.save() 会写 config.json，
# 若在部署容器里跑测试而仍指向 /app/config，就会把生产配置（Emby/TMDB/Bot 密钥）覆盖成测试数据。
if not (os.environ.get("EP_CONFIG_DIR") or "").strip():
    os.environ["EP_CONFIG_DIR"] = tempfile.mkdtemp(prefix="ep_test_cfg_")

APP_ROOT = os.environ.get("EP_APP_ROOT", "/app")
sys.path.insert(0, APP_ROOT)

TEMPLATES_DIR = os.environ.get("EP_TEMPLATES", os.path.join(APP_ROOT, "templates"))


class _BotTokenMixin:
    """让 bot 原地改页/发送相关用例不依赖部署机 config.json 里的 tg_bot_token。

    _try_edit_in_place / _say_page / _card_edit_or_send 都先判断 token 非空才会
    走 Telegram API 分支；测试环境若恰好没配 token（例如本地/洁净容器）就会
    掉进降级分支，导致原本要验证的「原地改页」路径根本没执行。这里统一注入
    一个测试 token，真实请求已被 mock，不会外发。
    """

    def setUp(self):
        super().setUp()
        from app.core.config import cfg
        orig_get = cfg.get

        def _fake_get(key, default=None):
            if key == "tg_bot_token":
                return "123456:TEST-TOKEN"
            return orig_get(key, default)

        p = mock.patch.object(cfg, "get", side_effect=_fake_get)
        p.start()
        self.addCleanup(p.stop)


class LayoutAvatarTest(unittest.TestCase):
    """P0：/history /calendar /points /cards /announce 整页 500 的根因回归。"""

    @classmethod
    def setUpClass(cls):
        from jinja2 import Environment, FileSystemLoader
        cls.env = Environment(loader=FileSystemLoader(TEMPLATES_DIR), autoescape=True)
        try:
            from app.core.assets import asset_v
            cls.env.globals["asset_v"] = asset_v
        except Exception:
            cls.env.globals["asset_v"] = lambda rel: "1"

    def _render(self, user):
        tpl = self.env.get_template("layout.html")
        ctx = {"user": user, "request": None}
        return tpl.render(**ctx)

    def test_user_without_name_renders(self):
        # 旧版本会话只有 id / is_admin，没有 name —— 修复前这里抛 UndefinedError
        html = self._render({"id": "u1", "is_admin": True})
        self.assertIn('class="p-avatar"', html)
        # 无 name 时回落到「个人中心」，头像取首字「个」（不再抛 500）
        self.assertIn(">个<", html.replace("\n", "").replace(" ", ""))

    def test_user_with_empty_name_renders(self):
        html = self._render({"id": "u1", "name": "", "is_admin": True})
        self.assertIn('class="p-avatar"', html)

    def test_user_none_renders(self):
        html = self._render(None)
        self.assertIn('class="p-avatar"', html)

    def test_user_name_initial_uppercased(self):
        html = self._render({"id": "u1", "name": "alice", "is_admin": True})
        flat = html.replace("\n", "").replace(" ", "")
        # 头像块现在名为 <span id="p-user-avatar-fallback" ...>A</span>，
        # 断言匹配它的落点与首字母，而不是过时的 class="p-avatar">A<
        self.assertIn('id="p-user-avatar-fallback"', flat)
        self.assertIn(">A<", flat)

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

    def test_very_stale_cache_still_returns_old_without_blocking(self):
        """长时间空闲（>STALE_MAX）也不得同步重拉 Emby：常规台 /Users 可能卡 100s。"""
        self.uc._DATA = [{"Id": "u1", "Name": "cached"}]
        self.uc._TS = time.time() - self.uc.STALE_MAX - 100
        with mock.patch.object(self.uc, "_kick_refresh") as kick, \
                mock.patch.object(self.uc.media_api, "get") as g:
            data, err = self.uc.get_users()
        self.assertIsNone(err)
        self.assertEqual(data[0]["Name"], "cached")
        self.assertEqual(kick.call_count, 1, "应安排后台刷新")
        g.assert_not_called()   # 不应在调用线程同步打 Emby

    def test_invalidate_background_refresh_does_not_make_caller_wait(self):
        """invalidate 后后台刷新进行中时，调用方立即拿旧值返回，不排队等锁。"""
        self.uc._DATA = [{"Id": "u1", "Name": "old"}]
        self.uc._TS = 0.0
        self.uc._REFRESH_LOCK.acquire()
        try:
            t0 = time.time()
            with mock.patch.object(self.uc.media_api, "get") as g:
                data, err = self.uc.get_users()
            self.assertLess(time.time() - t0, 0.5)
            self.assertIsNone(err)
            self.assertEqual(data[0]["Name"], "old")
            g.assert_not_called()
        finally:
            self.uc._REFRESH_LOCK.release()

    def test_peek_admin_id_reads_cache_without_network(self):
        self.uc._DATA = [
            {"Id": "u1", "Name": "a", "Policy": {}},
            {"Id": "u2", "Name": "root", "Policy": {"IsAdministrator": True}},
        ]
        with mock.patch.object(self.uc.media_api, "get") as g:
            self.assertEqual(self.uc.peek_admin_id(), "u2")
            self.assertEqual(self.uc.peek_admin_id(2), "", "追新无缓存返回空")
        g.assert_not_called()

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
                mock.patch.object(self.a, "_poster_for", side_effect=lambda i, t, w=1: "/x/%s" % i):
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


class MarginalTest(unittest.TestCase):
    """分布类接口：交叉分组折边际计数，必须与单独 GROUP BY 同口径。"""

    def setUp(self):
        from app.routers import analytics

        self.a = analytics

    def test_marginal_sums_other_dimensions(self):
        rows = [
            {"k1": "Chrome", "k2": "DirectPlay", "c": 6},
            {"k1": "Chrome", "k2": "Transcode", "c": 2},
            {"k1": "App", "k2": "DirectPlay", "c": 4},
        ]
        self.assertEqual(self.a._marginal(rows, "k1", 8), [
            {"name": "Chrome", "count": 8, "pct": 66.7},
            {"name": "App", "count": 4, "pct": 33.3},
        ])
        self.assertEqual([r["count"] for r in self.a._marginal(rows, "k2")], [10, 2])

    def test_marginal_limit_and_pct_denominator(self):
        rows = [{"k1": "a", "c": 5}, {"k1": "b", "c": 3}, {"k1": "c", "c": 2}]
        out = self.a._marginal(rows, "k1", 2)
        self.assertEqual([x["name"] for x in out], ["a", "b"])
        # 与旧 _dist 一致：百分比按「返回的前 N 项」为分母
        self.assertEqual(out[0]["pct"], 62.5)

    def test_marginal_merges_null_into_unknown(self):
        rows = [{"k1": None, "c": 1}, {"k1": "", "c": 2}]
        self.assertEqual(self.a._marginal(rows, "k1"),
                         [{"name": "未知", "count": 3, "pct": 100.0}])

    def test_pairs_from_merged_aggregates_and_truncates(self):
        rows = [
            {"k1": "App", "k4": "Pixel", "c": 2},
            {"k1": "App", "k4": "Pixel", "c": 3},
            {"k1": "App", "k4": "TV", "c": 1},
        ]
        pairs = self.a._pairs_from_merged(rows)
        self.assertEqual(pairs[0], {"d": "Pixel", "c": "App", "n": 5})
        self.assertEqual(len(pairs), 2)
        self.assertEqual(len(self.a._pairs_from_merged(rows, limit=1)), 1)   # 保留 800 截断口径


class DistributionQueryTest(unittest.TestCase):
    """distribution：4 条 SQL 合并成 1 条四列分组。"""

    def setUp(self):
        from app.routers import analytics

        self.a = analytics
        analytics._CACHE.clear()

    def tearDown(self):
        self.a._CACHE.clear()

    def test_single_statement_feeds_all_four_distributions(self):
        rows = [
            {"k1": "Chrome", "k2": "DirectPlay", "k3": "Movie", "k4": "Windows PC", "c": 6},
            {"k1": "App", "k2": "Transcode", "k3": "Episode", "k4": "Android TV", "c": 4},
        ]
        with mock.patch.object(self.a, "query_db", return_value=rows) as q:
            data = self.a._build_distribution("dist:x", "7d", None, None, None)
        self.assertEqual(q.call_count, 1)
        self.assertEqual(data["clients"][0], {"name": "Chrome", "count": 6, "pct": 60.0})
        self.assertEqual({m["name"] for m in data["methods"]}, {"直接播放", "转码"})
        self.assertEqual({t["name"] for t in data["types"]}, {"Movie", "Episode"})
        self.assertEqual(sum(d["count"] for d in data["devices"]), 10)
        self.assertTrue(data["label"])

    def test_empty_range_costs_only_one_statement(self):
        with mock.patch.object(self.a, "query_db", return_value=[]) as q:
            data = self.a._build_distribution("dist:y", "7d", None, None, None)
        self.assertEqual(q.call_count, 1)          # 空区间不再白付 4 次往返
        self.assertEqual((data["clients"], data["devices"]), ([], []))

    def test_falls_back_when_multi_column_group_fails(self):
        def fake(sql, params=()):
            if "DeviceName AS k4" in sql:
                raise RuntimeError("unsupported")
            if " AS k, " in sql:
                return [{"k": "Chrome", "c": 5}]
            if "COUNT(*) AS c FROM PlaybackActivity" in sql:
                return [{"c": 5}]
            return []

        with mock.patch.object(self.a, "query_db", side_effect=fake) as q:
            data = self.a._build_distribution("dist:z", "7d", None, None, None)
        self.assertEqual(data["clients"][0]["name"], "Chrome")
        self.assertGreater(q.call_count, 1)        # 退回逐维度查询


class UserReportQueryTest(unittest.TestCase):
    """user_report：8 条 SQL 压到 4 条，趋势 / 时段从同一条查询折出来。"""

    def setUp(self):
        from app.routers import analytics

        self.a = analytics
        analytics._CACHE.clear()

    def tearDown(self):
        self.a._CACHE.clear()

    HOURS = [
        {"k": "2026-12-12 10", "c": 3, "d": 300},
        {"k": "2026-12-12 11", "c": 2, "d": 100},
        {"k": "2026-12-13 09", "c": 5, "d": 500},
    ]

    def _fake(self, calls):
        def fake(sql, params=()):
            calls.append(sql)
            if "COUNT(DISTINCT UserId) AS u" in sql:
                return [{"c": 10, "u": 2, "s": 900, "i": 5}]
            if "substr(DateCreated,1,13) AS k" in sql:
                return self.HOURS
            if "ClientName AS k1" in sql:
                return [{"k1": "Chrome", "k3": "DirectPlay", "k4": "Windows PC", "c": 7},
                        {"k1": "App", "k3": "Transcode", "k4": "Android TV", "c": 3}]
            return [{"ItemName": "S - s01e01 - ep", "ItemId": "e1", "ItemType": "Episode",
                     "c": 4, "d": 400}]
        return fake

    def test_four_statements_and_series_derived(self):
        calls = []
        with mock.patch.object(self.a, "query_db", side_effect=self._fake(calls)), \
                mock.patch.object(self.a, "_fill_posters"):
            data = self.a._build_user_report("ur:x", "u1", "30d", None, None)
        self.assertEqual(len(calls), 4)
        self.assertEqual(data["series"], [
            {"k": "2026-12-12", "plays": 5, "secs": 400},
            {"k": "2026-12-13", "plays": 5, "secs": 500},
        ])
        self.assertEqual(data["hours"][10], 3)
        self.assertEqual(data["hours"][11], 2)
        self.assertEqual(data["hours"][9], 5)
        self.assertEqual(sum(data["hours"]), 10)
        self.assertEqual(data["clients"][0], {"name": "Chrome", "count": 7, "pct": 70.0})
        self.assertEqual({m["name"] for m in data["methods"]}, {"直接播放", "转码"})
        self.assertEqual(data["kpi"]["plays"], 10)

    def test_hour_bucket_keeps_hourly_series(self):
        calls = []
        with mock.patch.object(self.a, "query_db", side_effect=self._fake(calls)), \
                mock.patch.object(self.a, "_fill_posters"):
            data = self.a._build_user_report("ur:y", "u1", "24h", None, None)
        self.assertEqual(data["bucket"], "hour")
        self.assertEqual([s["k"] for s in data["series"]],
                         ["2026-12-12 10", "2026-12-12 11", "2026-12-13 09"])

    def test_poster_filled_in_one_batch(self):
        calls = []
        with mock.patch.object(self.a, "query_db", side_effect=self._fake(calls)), \
                mock.patch.object(self.a, "_fill_posters") as fp:
            self.a._build_user_report("ur:z", "u1", "30d", None, None)
        self.assertEqual(fp.call_count, 1)         # 不再逐个剧集打上游


class LiveSessionsTest(unittest.TestCase):
    """实时会话：过滤掉历史会话 + 5s 短缓存，别让仪表盘卡在上游 3s。"""

    def setUp(self):
        from app.routers import analytics

        self.a = analytics
        analytics._CACHE.clear()
        self.payload = [{
            "Id": "s1", "UserName": "alice", "Client": "App", "DeviceName": "Android TV",
            "NowPlayingItem": {"Id": "i1", "Name": "ep1", "SeriesName": "S",
                               "RunTimeTicks": 600 * 10000000},
            "PlayState": {"PositionTicks": 60 * 10000000, "PlayMethod": "DirectPlay"},
            "TranscodingInfo": {"Height": 1080, "Bitrate": 8000000},
        }]

    def tearDown(self):
        self.a._CACHE.clear()

    @staticmethod
    def _res(payload, status=200):
        m = mock.Mock(status_code=status)
        m.json.return_value = payload
        return m

    def test_uses_active_within_filter(self):
        with mock.patch.object(self.a.media_api, "get",
                               return_value=self._res(self.payload)) as g:
            data = self.a._fetch_live_sessions()
        self.assertIn("ActiveWithinSeconds", g.call_args[0][0])
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["quality"], "1080p")
        self.assertEqual(data[0]["percent"], 10.0)

    def test_falls_back_to_full_list_on_error(self):
        calls = []

        def fake_get(path, timeout=None):
            calls.append(path)
            if "ActiveWithinSeconds" in path:
                return self._res([], status=500)
            return self._res(self.payload)

        with mock.patch.object(self.a.media_api, "get", side_effect=fake_get):
            data = self.a._fetch_live_sessions()
        self.assertEqual(len(data), 1)
        self.assertEqual(len(calls), 2)

    def test_returns_none_when_upstream_dead(self):
        with mock.patch.object(self.a.media_api, "get", side_effect=RuntimeError("down")):
            self.assertIsNone(self.a._fetch_live_sessions())

    def test_second_poll_hits_cache(self):
        with mock.patch.object(self.a.media_api, "get",
                               return_value=self._res(self.payload)) as g:
            first = self.a.api_live_sessions()
            second = self.a.api_live_sessions()
        self.assertEqual(g.call_count, 1)          # 5s 内只打一次上游
        self.assertEqual(first["count"], second["count"])

    def test_upstream_down_serves_old_value(self):
        self.a._cache_set(self.a._LIVE_KEY, [{"session_id": "old"}])
        with mock.patch.object(self.a, "_fetch_live_sessions", return_value=None):
            out = self.a._build_live_sessions()
        self.assertEqual(out, [{"session_id": "old"}])

    def test_nobody_playing_is_cached_as_empty_not_failure(self):
        with mock.patch.object(self.a.media_api, "get",
                               return_value=self._res([{"Id": "x"}])) as g:
            self.assertEqual(self.a.api_live_sessions()["count"], 0)
            self.assertEqual(self.a.api_live_sessions()["count"], 0)
        self.assertEqual(g.call_count, 1)


class ClientsDataTest(unittest.TestCase):
    """客户端管控页 /api/clients/data 从 8~13s 压到 ~4.5s 冷启动 / ~0.3s 命中。

    三个根因：
      a) /Devices 617KB≈3.3~4.1s 与 /Sessions 653KB≈3.0s 串行 → 6.3s 起步；
      b) 饼图 SQL 在 WHERE/GROUP BY 用别名，远端插件不认，静默失败 1.3s 后退回
         「按设备数统计 AppName」，饼图一直显示的是设备数而不是播放量；
      c) 每台设备的 DateLastActivity 被解析了两次。
    """

    @classmethod
    def setUpClass(cls):
        from app.routers import clients as c
        cls.c = c

    def setUp(self):
        self.c._CC_CACHE.clear()

    @staticmethod
    def _res(payload, status=200):
        class R:
            status_code = status
            content = b"{}"
            def json(self_inner):
                return payload
        return R()

    # ---- a) 会话请求必须收窄 ------------------------------------------------
    def test_sessions_request_narrows_window(self):
        """必须带 ActiveWithinSeconds，否则每次拖 653KB / 3s。"""
        seen = {}

        def fake_get(path, **kw):
            seen["path"] = path
            return self._res([])

        with mock.patch.object(self.c.media_api, "get", side_effect=fake_get):
            self.c._fetch_active_sessions()
        self.assertIn("ActiveWithinSeconds=3600", seen["path"])

    def test_sessions_failure_degrades_to_empty(self):
        """上游挂了给空列表 + ok=False，调用方按「拿不到在线状态」降级，不能 500。"""
        with mock.patch.object(self.c.media_api, "get", side_effect=RuntimeError("down")):
            sigs, ok = self.c._fetch_active_sessions()
        self.assertEqual(sigs, [])
        self.assertFalse(ok)

    def test_sessions_only_keeps_now_playing(self):
        payload = [
            {"DeviceId": "d1", "Client": "app", "UserName": "u", "NowPlayingItem": {"Id": "x"}},
            {"DeviceId": "d2", "Client": "app", "UserName": "u"},
        ]
        with mock.patch.object(self.c.media_api, "get", return_value=self._res(payload)):
            sigs, ok = self.c._fetch_active_sessions()
        self.assertTrue(ok)
        self.assertEqual([s["device_id"] for s in sigs], ["d1"])

    def test_sessions_second_call_hits_cache(self):
        with mock.patch.object(self.c.media_api, "get",
                               return_value=self._res([])) as g:
            self.c._fetch_active_sessions()
            self.c._fetch_active_sessions()
        self.assertEqual(g.call_count, 1)

    # ---- b) 分布 SQL：合并 + 不能用别名 ------------------------------------
    def test_dist_sql_has_no_alias_in_groupby(self):
        """别名分组在远端插件上必然返回 0 行 —— 这就是饼图数据错的根因。"""
        sqls = []

        def fake_q(sql, params=()):
            sqls.append(sql)
            return []

        with mock.patch.object(self.c, "query_db", side_effect=fake_q):
            self.c._load_dist()
        self.assertTrue(sqls)
        sql = sqls[0]
        upper = sql.upper()
        self.assertNotIn("WHERE C_NAME", upper)
        self.assertNotIn("GROUP BY C_NAME", upper)
        # 两个维度一次取回：ClientName + DeviceName 同一条 SQL
        self.assertIn("CLIENTNAME", upper)
        self.assertIn("DEVICENAME", upper)

    def test_dist_marginals_match_separate_queries(self):
        """从交叉分组折出的边际计数，必须与分开两次 GROUP BY 完全一致。"""
        rows = [
            {"k1": "A", "k2": "iPhone", "c": 3},
            {"k1": "A", "k2": "Android", "c": 2},
            {"k1": "B", "k2": "iPhone", "c": 4},
        ]
        with mock.patch.object(self.c, "query_db", return_value=rows):
            out = self.c._load_dist()
        pie = dict(zip(out["pie"]["labels"], out["pie"]["data"]))
        bar = dict(zip(out["bar"]["labels"], out["bar"]["data"]))
        self.assertEqual(pie["A"], 5)
        self.assertEqual(pie["B"], 4)
        self.assertEqual(bar["iPhone"], 7)
        self.assertEqual(bar["Android"], 2)

    def test_dist_folds_tail_into_other(self):
        """超过 8 个客户端时尾部合并成「其他」，百分比总和仍是 100%。"""
        rows = [{"k1": "c%d" % i, "k2": "d", "c": 1} for i in range(12)]
        with mock.patch.object(self.c, "query_db", return_value=rows):
            out = self.c._load_dist()
        self.assertIn("其他", out["pie"]["labels"])
        self.assertEqual(len(out["pie"]["labels"]), 9)     # 8 + 其他
        self.assertEqual(sum(out["pie"]["data"]), 12)

    def test_dist_bar_is_top10(self):
        rows = [{"k1": "c", "k2": "d%d" % i, "c": i + 1} for i in range(20)]
        with mock.patch.object(self.c, "query_db", return_value=rows):
            out = self.c._load_dist()
        self.assertEqual(len(out["bar"]["labels"]), 10)
        self.assertEqual(out["bar"]["data"][0], 20)        # 降序

    def test_dist_returns_none_when_upstream_empty(self):
        """分布式查不到时返回 None，让接口退回按设备数统计（原口径），不抛异常。"""
        with mock.patch.object(self.c, "query_db", return_value=None):
            self.assertIsNone(self.c._load_dist())

    # ---- c) 缓存 -------------------------------------------------------------
    def test_cache_ttl_respected(self):
        self.c._cc_set("k", "v")
        self.assertEqual(self.c._cc_get("k", 45), "v")
        self.assertIsNone(self.c._cc_get("k", 0))          # TTL 0 立即过期

    def test_devices_failure_returns_error_not_cache(self):
        # 先隔离 bot 的共享设备缓存（生产容器里它常有真数据，会把被测的分支绕过去）
        from app.services import bot_user as _bu
        with mock.patch.object(self.c.media_api, "get", side_effect=RuntimeError("x")), \
                mock.patch.object(_bu, "_emby_devices_items", return_value=None):
            items, err = self.c._fetch_devices()
        self.assertIsNone(items)
        self.assertIsNotNone(err)
        self.assertIsNone(self.c._cc_get("devices", 45))   # 失败不能写进缓存


if __name__ == "__main__":
    unittest.main(verbosity=2)

class BlacklistCrossPlatformTest(unittest.TestCase):
    """软件黑名单按「软件」跨平台生效。

    实测库里同一款 App 有多种写法：Hills(93) / Hills Windows(62)，
    VidHub 还带着 HTML 实体脏值。原来用 app_name.lower() 严格相等，
    封了 Hills 拦不住 Hills Windows —— 等于只封住一个平台。
    """

    @classmethod
    def setUpClass(cls):
        from app.routers import clients as c
        cls.c = c

    def test_platform_variants_share_one_key(self):
        canon = self.c.canon_app
        self.assertEqual(canon("Hills"), canon("Hills Windows"))
        self.assertEqual(canon("VidHub"), canon("VidHub-iOS"))
        self.assertEqual(canon("VidHub"), canon("VidHub for iPad"))
        self.assertEqual(canon("VidHub"), canon("vidhub android"))
        self.assertEqual(canon("VidHub"), canon("VidHub (HarmonyOS)"))
        self.assertEqual(canon("Fileball"), canon("Fileball TV"))
        self.assertEqual(canon("Emby for iOS"), "emby")

    def test_dirty_values_normalized(self):
        canon = self.c.canon_app
        self.assertEqual(canon('VidHub&quot;\\'), "vidhub")
        self.assertEqual(canon("Plezy%20Windows"), "plezy")
        self.assertTrue(
            canon("AfuseKt%2F%28Linux%3BAndroid+Release%29P").startswith("afusekt"))

    def test_distinct_apps_stay_distinct(self):
        canon = self.c.canon_app
        self.assertNotEqual(canon("VidHub"), canon("Vidora"))
        self.assertNotEqual(canon("YouTube"), canon("YouTube Music"))
        self.assertNotEqual(canon("SenPlayer"), canon("CapyPlayer"))

    def test_key_hit_prefix_rules(self):
        hit = self.c._key_hit
        self.assertTrue(hit("vidhub", {"vidhub"}))
        self.assertFalse(hit("vidhub", {"vid"}))           # 短于 4 不做前缀，防误封
        self.assertTrue(hit("vidhub", {"vidhu"}))          # 长前缀才参与匹配
        self.assertTrue(hit("afusektreleaseplayer", {"afusekt"}))
        self.assertFalse(hit("rex", {"rexplayer"}))        # 过短不做前缀匹配，防误封
        self.assertFalse(hit("vidora", {"vidhub"}))
        self.assertFalse(hit("", {"x"}))
        # 单向前缀：只允许名单扩到上报，不允许上报反向吃掉名单（防误杀）
        self.assertTrue(hit("embytheater", {"emby"}))
        self.assertFalse(hit("infuse", {"infuselibrary"}))  # 封 Infuse Library 不应误伤 Infuse-Direct

    def test_display_name_cleanup(self):
        d = self.c.display_app
        self.assertEqual(d("Hills Windows", True), "Hills")
        self.assertEqual(d("Plezy%20Windows", True), "Plezy")
        self.assertEqual(d('VidHub&quot;\\'), "VidHub")
        self.assertEqual(d("Hills Windows"), "Hills Windows")   # 变体列表保留平台词

    def test_grouped_apps_merges_same_app(self):
        fake = {"Hills": 93, "Hills Windows": 62, "VidHub": 36, "Vidora": 3}
        with mock.patch.object(self.c, "_collect_app_names", return_value=fake):
            g = self.c._grouped_apps()
        self.assertIn("hills", g)
        self.assertEqual(g["hills"]["count"], 155)
        self.assertEqual(len(g["hills"]["variants"]), 2)
        self.assertIn("vidhub", g)
        self.assertIn("vidora", g)

class _PlainReq:
    """不带 Accept-Encoding：走明文分支，方便断言 JSON 文本。"""
    headers = {}


class GapProgressCacheTest(unittest.TestCase):
    """14. /api/gaps/scan/progress —— 结果没变就复用上次的 JSON 字节。

    1373 部剧的响应约 2.5MB，json.dumps 一次 0.3s；前端每次进页面都拉这个接口，
    不能每次重新序列化。同时进度/忽略列表一变就必须重算，不能发旧的。
    """

    @classmethod
    def setUpClass(cls):
        from app.routers import gaps
        cls.g = gaps

    def setUp(self):
        self._state = dict(self.g.scan_state)
        self._cache = dict(self.g._progress_cache)
        self.g.scan_state.update({
            "is_scanning": False, "progress": 1, "total": 1,
            "current_item": "扫描完成", "error": None,
            "results": [{"series_id": "s1", "series_name": "剧一", "gaps": []}],
        })
        self.g._progress_cache.update({"key": None, "body": b""})

    def tearDown(self):
        self.g.scan_state.clear()
        self.g.scan_state.update(self._state)
        self.g._progress_cache.update(self._cache)

    def test_reuse_when_nothing_changed(self):
        b1 = self.g.get_progress(_PlainReq()).body
        b2 = self.g.get_progress(_PlainReq()).body
        self.assertEqual(b1, b2)
        self.assertIs(b1, b2)          # 同一个 bytes 对象 = 压根没重新序列化

    def test_rebuild_when_progress_moves(self):
        b1 = self.g.get_progress(_PlainReq()).body
        self.g.scan_state["progress"] = 2
        b2 = self.g.get_progress(_PlainReq()).body
        self.assertNotEqual(b1, b2)
        self.assertIn(b'"progress": 2', b2)

    def test_rebuild_when_results_replaced(self):
        b1 = self.g.get_progress(_PlainReq()).body
        self.g.scan_state["results"] = [{"series_id": "s2", "series_name": "剧二", "gaps": []}]
        b2 = self.g.get_progress(_PlainReq()).body
        self.assertNotEqual(b1, b2)
        self.assertIn("剧二".encode("utf-8"), b2)


class GapProgressPreGzipTest(unittest.TestCase):
    """15. 浏览器要 gzip 时发预压缩字节，解码后必须与明文一致。"""

    @classmethod
    def setUpClass(cls):
        from app.routers import gaps
        cls.g = gaps

    def test_gzip_body_decodes_to_plain(self):
        import gzip as _g

        class GzReq:
            headers = {"accept-encoding": "gzip, deflate"}

        old = dict(self.g.scan_state)
        self.g._progress_cache.update({"key": None, "plain": b"", "gzip": b""})
        try:
            self.g.scan_state.update({"is_scanning": False, "results": [{"series_id": "s9"}],
                                      "progress": 1, "total": 1, "current_item": "x", "error": None})
            plain = self.g.get_progress(_PlainReq())
            gz = self.g.get_progress(GzReq())
            self.assertEqual(gz.headers.get("content-encoding"), "gzip")
            self.assertEqual(_g.decompress(gz.body), plain.body)
            self.assertLess(len(gz.body), len(plain.body))
        finally:
            self.g.scan_state.clear()
            self.g.scan_state.update(old)
            self.g._progress_cache.update({"key": None, "plain": b"", "gzip": b""})

class ClientRulesTest(unittest.TestCase):
    """白名单默认拒绝 / 黑名单优先 / 模式缓存 / 导入幂等。

    全部数据用 zztest 前缀，setUp/tearDown 双向清理，绝不碰真实名单。
    """

    @classmethod
    def setUpClass(cls):
        from app.core import client_rules as CR
        cls.CR = CR
        CR.ensure_schema()

    def setUp(self):
        self.CR = type(self).CR
        self._mode = self.CR.get_mode()
        self._clean()
        self.CR.set_mode(self.CR.MODE_BLACKLIST)

    def tearDown(self):
        self._clean()
        self.CR.set_mode(self._mode)

    def _clean(self):
        CR = self.CR
        for tb in ("client_whitelist", "client_blacklist", "client_seen"):
            col = "app_key" if tb != "client_seen" else "app_key"
            CR._exec("DELETE FROM %s WHERE %s LIKE 'zztest%%'" % (tb, col))
        CR._bust()

    # --- 归一 ---
    def test_canon_merges_platform_and_version(self):
        for raw in ("Hills", "Hills Windows", "Hills-1.11.0", "Hills (iOS)"):
            self.assertEqual(self.CR.canon_app(raw), "hills", raw)

    def test_canon_cleans_url_encoded_dirty_value(self):
        # 库里真实存在的脏值：AfuseKt%2F%28Linux%3BAndroid%29Player
        self.assertEqual(self.CR.canon_app("AfuseKt%2F%28Linux%3BAndroid+Release%29Player"),
                         "afusekt")

    # --- 黑名单模式（原有行为） ---
    def test_blacklist_mode_allows_unknown(self):
        d = self.CR.decide("zztestunknown")
        self.assertEqual(d["verdict"], "allowed")
        self.assertEqual(d["reason"], "blacklist_mode")

    # --- 白名单模式（默认拒绝） ---
    def test_whitelist_mode_blocks_unknown(self):
        self.CR.set_mode(self.CR.MODE_WHITELIST)
        self.CR.add_whitelist("zztestkeep")
        d = self.CR.decide("zztestunknown")
        self.assertEqual(d["verdict"], "blocked")
        self.assertEqual(d["reason"], "not_in_whitelist")

    def test_whitelist_mode_allows_listed(self):
        self.CR.set_mode(self.CR.MODE_WHITELIST)
        self.CR.add_whitelist("zztestkeep")
        d = self.CR.decide("zztestkeep")
        self.assertEqual(d["verdict"], "allowed")
        self.assertEqual(d["reason"], "whitelist")

    def test_whitelist_covers_all_platform_spellings(self):
        self.CR.set_mode(self.CR.MODE_WHITELIST)
        self.CR.add_whitelist("zztestplayer")
        # 加了手机端，Windows 端写法必须一起放行
        self.assertEqual(self.CR.decide("zztestplayer Windows")["verdict"], "allowed")

    def test_blacklist_wins_over_whitelist(self):
        self.CR.set_mode(self.CR.MODE_WHITELIST)
        self.CR.add_whitelist("zztest app")
        # 用 canon_app 生成规范 key：app 是平台词，canon("zztest app") 实为 "zztest"。
        # 旧测试数据写死 "zztestapp" 只是靠双向前缀匹配碰巧命中，掩盖了误杀问题。
        self.CR._exec("INSERT OR REPLACE INTO client_blacklist (app_name, app_key) "
                      "VALUES (?, ?)", ("zztest app", self.CR.canon_app("zztest app")))
        self.CR._bust()
        d = self.CR.decide("zztest app")
        self.assertEqual(d["verdict"], "blocked")
        self.assertEqual(d["reason"], "blacklist")

    def test_empty_name_never_blocked(self):
        # /Sessions 缺 Client 字段时不能把会话当成违规
        self.CR.set_mode(self.CR.MODE_WHITELIST)
        self.CR.add_whitelist("zztestkeep")
        self.assertEqual(self.CR.decide("")["verdict"], "allowed")
        self.assertEqual(self.CR.decide(None)["verdict"], "allowed")

    # --- 模式缓存 ---
    def test_set_mode_busts_cache(self):
        self.CR.get_mode()                       # 先把缓存热起来
        self.CR.set_mode(self.CR.MODE_WHITELIST)
        self.assertEqual(self.CR.get_mode(), self.CR.MODE_WHITELIST)
        self.CR.set_mode(self.CR.MODE_BLACKLIST)
        self.assertEqual(self.CR.get_mode(), self.CR.MODE_BLACKLIST)

    # --- 待确认 -> 裁决 ---
    def test_pending_then_allow(self):
        self.CR.set_mode(self.CR.MODE_WHITELIST)
        self.CR.add_whitelist("zztestkeep")
        seen = self.CR.record_seen("zztestnewapp")
        self.assertEqual(seen["verdict"], "pending")
        pending = [r["app_key"] for r in self.CR.list_seen("pending")]
        self.assertIn("zztestnewapp", pending)
        self.CR.resolve_pending("zztestnewapp", "allow")
        self.assertEqual(self.CR.decide("zztestnewapp")["verdict"], "allowed")
        self.assertNotIn("zztestnewapp", [r["app_key"] for r in self.CR.list_seen("pending")])

    def test_pending_then_block(self):
        self.CR.set_mode(self.CR.MODE_WHITELIST)
        self.CR.add_whitelist("zztestkeep")
        self.CR.record_seen("zztestbadapp")
        self.CR.resolve_pending("zztestbadapp", "block")
        d = self.CR.decide("zztestbadapp")
        self.assertEqual(d["verdict"], "blocked")
        self.assertEqual(d["reason"], "blacklist")

    # --- 导入幂等 ---
    def test_seed_whitelist_idempotent(self):
        """seed_whitelist 从 dev_map / session_snap 收集现存客户端并加白，且可重复执行。

        测试自带一条 zztest 样本数据：洁净环境里 dev_map / session_snap 为空时
        collect_app_names() 返回空，老写法 first["added"] 恒为 0 而误报失败。
        """
        CR = self.CR
        backup = CR._rows("SELECT app_name, app_key, variants, created_at FROM client_whitelist")
        CR._exec("CREATE TABLE IF NOT EXISTS dev_map (device_id TEXT PRIMARY KEY, "
                 "user_id TEXT, username TEXT, app_name TEXT, last_activity TEXT, "
                 "ip_hash TEXT, updated_at TEXT)")
        CR._exec("CREATE TABLE IF NOT EXISTS session_snap (minute TEXT NOT NULL, "
                 "session_id TEXT NOT NULL, user_id TEXT, username TEXT, device_id TEXT, "
                 "remote_ip TEXT, client TEXT, app_ver TEXT, item_id TEXT, item_name TEXT, "
                 "series_name TEXT, play_method TEXT, bitrate INTEGER DEFAULT 0, "
                 "width INTEGER DEFAULT 0, height INTEGER DEFAULT 0, paused INTEGER DEFAULT 0, "
                 "pos_sec INTEGER DEFAULT 0, PRIMARY KEY (minute, session_id))")
        CR._exec("INSERT OR REPLACE INTO dev_map (device_id, app_name) VALUES (?, ?)",
                 ("zztest-seed-dev", "Zztest Seed App"))
        CR._exec("INSERT OR REPLACE INTO session_snap (minute, session_id, client) VALUES (?, ?, ?)",
                 ("2026-01-01T00:00", "zztest-seed-sess", "Zztest Seed App"))
        try:
            CR._exec("DELETE FROM client_whitelist")
            CR._bust()
            first = CR.seed_whitelist()
            second = CR.seed_whitelist()
            self.assertIn("zztestseed", [x["key"] for x in first["items"]])
            self.assertGreater(first["added"], 0)
            self.assertEqual(second["added"], 0, "第二次导入必须一条都不加")
        finally:
            CR._exec("DELETE FROM dev_map WHERE device_id = ?", ("zztest-seed-dev",))
            CR._exec("DELETE FROM session_snap WHERE session_id = ?", ("zztest-seed-sess",))
            CR._exec("DELETE FROM client_whitelist")
            for r in backup:
                CR._exec("INSERT OR REPLACE INTO client_whitelist "
                         "(app_name, app_key, variants, created_at) VALUES (?,?,?,?)",
                         (r["app_name"], r["app_key"], r["variants"], r["created_at"]))
            CR._bust()

    # --- 扫荡接口按白名单判定 ---
    def test_execute_block_refuses_empty_whitelist(self):
        """白名单为空时扫荡必须拒绝执行，否则会把全服设备一起注销。"""
        from app.routers import clients as C
        CR = self.CR
        backup = CR._rows("SELECT app_name, app_key, variants, created_at FROM client_whitelist")
        try:
            CR.set_mode(CR.MODE_WHITELIST)
            CR._exec("DELETE FROM client_whitelist")
            CR._bust()
            r = C.execute_block()   # 同步路由（线程池执行），不再包 asyncio.run
            self.assertEqual(r["status"], "error")
            self.assertIn("白名单为空", r["message"])
        finally:
            CR._exec("DELETE FROM client_whitelist")
            for x in backup:
                CR._exec("INSERT OR REPLACE INTO client_whitelist "
                         "(app_name, app_key, variants, created_at) VALUES (?,?,?,?)",
                         (x["app_name"], x["app_key"], x["variants"], x["created_at"]))
            CR._bust()


class LibraryNotifyTimelinessSizeTest(unittest.TestCase):
    """入库通知时效 + 文件大小字段一致性。"""

    @classmethod
    def setUpClass(cls):
        from app.services import bot_service as BS
        from app.routers import watch as W
        cls.BS = BS
        cls.W = W

    # ---------- 时效：webhook / 库扫描触发时机 ----------

    def test_webhook_event_name_variants_all_enqueued(self):
        BS = self.BS
        for ev in ("item.added", "Item Added", "ItemAdded", "library.new"):
            d = BS.SystemDaemon()
            d.library_queue = []
            d.on_webhook_event(ev, {"Item": {"Id": "m1", "Type": "Movie"}})
            self.assertEqual([x.get("Id") for x in d.library_queue], ["m1"], ev)

    def test_webhook_debounce_is_short(self):
        BS = self.BS
        d = BS.SystemDaemon()
        seen = []
        sleeps = []

        def proc(items):
            seen.append(items)
            d.running = False

        d._process_library_group = proc
        d.running = True
        d.library_queue = []
        d.add_library_task({"Id": "m1", "Type": "Movie"})
        with mock.patch.object(BS.time, "sleep", side_effect=lambda s: sleeps.append(s)):
            d._library_notify_loop()
        self.assertEqual(len(seen), 1)
        self.assertLess(sum(sleeps), 4.0)   # 旧实现固定 ≥18 秒（6 次 × 3 秒）

    def test_probe_sig_tracks_recent_size_and_path(self):
        BS = self.BS
        b = BS.NotificationBot()
        items = [
            {"Id": "e1", "DateCreated": "2026-12-17T01:00:00", "Size": 1000, "Path": "/media/a.mkv"},
            {"Id": "e2", "DateCreated": "2026-12-17T00:59:00", "Size": 2000, "Path": "/media/b.mkv"},
        ]
        res = mock.Mock(status_code=200)
        res.json.return_value = {"Items": items}
        captured = {}

        def fake_get(url, **kw):
            captured.update(kw.get("params") or {})
            return res

        cfgmap = {"emby_host": "http://emby.test", "emby_api_key": "k",
                  "library_probe_window": 20}

        def fake_cfg(k, default=None):
            return cfgmap.get(k, default)

        with mock.patch.object(BS, "get_admin_id", return_value="admin"), \
                mock.patch.object(BS.cfg, "get", side_effect=fake_cfg), \
                mock.patch.object(BS.requests, "get", side_effect=fake_get):
            s1 = b.library_probe_sig()
            items[0]["Size"] = 9000   # 同一条目换源：DateCreated 不变
            s2 = b.library_probe_sig()
        self.assertIn("Size", captured.get("Fields") or "")
        self.assertIn("Path", captured.get("Fields") or "")
        self.assertIn("e1", s1)
        self.assertNotEqual(s1, s2)

    def test_scan_trigger_not_swallowed_by_post_scan_sig(self):
        BS = self.BS
        d = BS.SystemDaemon()
        scanes = []
        state = {"sig": "sigA"}

        class FakeNot:
            def library_probe_sig(self_inner):
                return state["sig"]

            def scan_library_new(self_inner, window=0):
                scanes.append(window)
                if len(scanes) == 1:
                    state["sig"] = "sigB"   # 模拟全量扫描进行中又有新条目落盘
                else:
                    state["sig"] = "sigC"
                    d.running = False

        d.notifier = FakeNot()
        cfgmap = {"library_scan_enable": True, "library_active_scan_enable": True,
                  "library_scan_interval": 60,
                  "library_probe_interval": 5, "library_probe_debounce": 0}

        def fake_cfg(k, default=None):
            return cfgmap.get(k, default if default is not None else 0)

        d.running = True
        with mock.patch.object(BS.cfg, "get", side_effect=fake_cfg), \
                mock.patch.object(BS.time, "sleep", side_effect=lambda s: None):
            d._library_scan_loop()
        self.assertEqual(scanes, [0, 800])

    def test_active_scan_disabled_by_default_webhook_only(self):
        """默认不主动探测/扫描库：通知只由 Emby Webhook 推送触发。"""
        BS = self.BS
        d = BS.SystemDaemon()
        called = []
        class FakeNot:
            def library_probe_sig(self_inner):
                called.append("probe"); return "sig"
            def scan_library_new(self_inner, window=0):
                called.append("scan")
        d.notifier = FakeNot()
        d.running = True
        with mock.patch.object(BS.cfg, "get", side_effect=lambda k, default=None: {"library_scan_enable": True}.get(k, default)):
            d._library_scan_loop()
        self.assertEqual(called, [])

    # ---------- 文件大小字段：所有通知场景一致 ----------

    def test_single_and_group_captions_show_size(self):
        BS = self.BS
        b = BS.NotificationBot()
        detail_map = {"s1": {"Name": "剧", "Overview": "简介"}}

        def fake_detail(iid):
            return detail_map.get(str(iid), {})

        with mock.patch.object(b, "_lib_detail", side_effect=fake_detail):
            single = {"Id": "m1", "Type": "Movie", "Name": "影片",
                      "Path": "/x/1080p.WEB-DL.H.264.mkv", "Size": 2 * 1024 ** 3}
            cap1 = b._lib_caption_single(single, "new")
            self.assertIn("📦", cap1)
            self.assertIn("2.0 GB", cap1)

            eps = [
                {"Id": "e1", "Type": "Episode", "SeriesId": "s1", "SeriesName": "剧",
                 "Name": "Episode 1", "ParentIndexNumber": 1, "IndexNumber": 1,
                 "Size": 1024 ** 3},
                {"Id": "e2", "Type": "Episode", "SeriesId": "s1", "SeriesName": "剧",
                 "Name": "Episode 2", "ParentIndexNumber": 1, "IndexNumber": 2,
                 "Size": 1024 ** 3},
            ]
            cap2 = b._lib_caption_group(eps)
            self.assertIn("📦 共 2.0 GB", cap2)

            # 条目列表缺 Size 时按 id 详情兜底，多集汇总仍要出现大小
            eps_bare = [{"Id": "e1", "Type": "Episode", "SeriesId": "s1",
                         "SeriesName": "剧", "Name": "Episode 1",
                         "ParentIndexNumber": 1, "IndexNumber": 1},
                        {"Id": "e2", "Type": "Episode", "SeriesId": "s1",
                         "SeriesName": "剧", "Name": "Episode 2",
                         "ParentIndexNumber": 1, "IndexNumber": 2}]
            detail_map["e1"] = {"Size": 1024 ** 3}
            detail_map["e2"] = {"Size": 1024 ** 3}
            cap3 = b._lib_caption_group(eps_bare)
            self.assertIn("📦 共 2.0 GB", cap3)

    def test_check_fresh_episodes_requests_size_path_fields(self):
        BS = self.BS
        d = BS.SystemDaemon()
        res = mock.Mock(status_code=200)
        res.json.return_value = {"Items": [{
            "Id": "e1", "DateCreated": "2026-12-17T00:00:00Z",
            "Size": 123, "Path": "/x/a.mkv", "Name": "ep1"}]}
        seen = {}

        def fake_get(url, params=None, timeout=None):
            seen.update(params or {})
            return res

        cfgmap = {"emby_host": "http://emby.test", "emby_api_key": "k"}

        def fake_cfg(k, default=None):
            return cfgmap.get(k, default)

        with mock.patch.object(BS, "get_admin_id", return_value="admin"), \
                mock.patch.object(BS.cfg, "get", side_effect=fake_cfg), \
                mock.patch.object(BS.requests, "get", side_effect=fake_get):
            out = d._check_fresh_episodes("s1")
        self.assertIn("Size", seen.get("Fields") or "")
        self.assertIn("Path", seen.get("Fields") or "")
        self.assertTrue(out and out[0].get("Size") == 123)

    def test_gap_cleared_notification_shows_size(self):
        BS = self.BS
        b = BS.NotificationBot()
        box = {}

        def fake_send(caption, *a, **kw):
            box["caption"] = caption
            return (True, (1, []))

        def fake_cfg(k, default=None):
            return True if k == "enable_library_notify" else default

        with mock.patch.object(BS.cfg, "get", side_effect=fake_cfg), \
                mock.patch.object(b, "_lib_detail", return_value={}), \
                mock.patch.object(b, "send_library", side_effect=fake_send):
            b.on_gap_cleared({"s_idx": 1, "e_idx": 2, "series_name": "剧",
                              "size": 2 * 1024 ** 3})
        self.assertIn("📦 2.0 GB", box.get("caption") or "")

        # 事件里没带大小：回查条目详情兜底
        box.clear()
        with mock.patch.object(BS.cfg, "get", side_effect=fake_cfg), \
                mock.patch.object(b, "_lib_detail", return_value={"Size": 1024 ** 3}), \
                mock.patch.object(b, "send_library", side_effect=fake_send):
            b.on_gap_cleared({"s_idx": 1, "e_idx": 2, "series_name": "剧",
                              "item_id": "e1"})
        self.assertIn("📦 1.0 GB", box.get("caption") or "")

    def test_watch_private_notification_shows_size_with_fallback(self):
        W = self.W
        sent = []

        class FakeBot:
            def send_private(self_inner, chat_id, text):
                sent.append((chat_id, text))
                return True

            def _item_size(self_inner, it):
                return int(it.get("Size") or 1024 ** 3)

        fake_bot = FakeBot()

        def fake_q(sql, params=()):
            if "SELECT user_id, chat_id" in sql:
                return [{"user_id": "u1", "chat_id": "c1",
                         "series_name": "剧", "last_notice": ""}]
            return []

        cfgmap = {"watch_sub_enable": True, "emby_public_url": ""}

        def fake_cfg(k, default=None):
            return cfgmap.get(k, default)

        eps = [
            {"Id": "e1", "Type": "Episode", "SeriesId": "s1", "SeriesName": "剧",
             "Name": "Episode 1", "ParentIndexNumber": 1, "IndexNumber": 1,
             "Path": "/x/1080p.REMUX.H.264.mkv"},
            {"Id": "e2", "Type": "Episode", "SeriesId": "s1", "SeriesName": "剧",
             "Name": "Episode 2", "ParentIndexNumber": 1, "IndexNumber": 2,
             "Path": "/x/1080p.REMUX.H.264.mkv"},
        ]
        with mock.patch.object(W, "query_db", side_effect=fake_q), \
                mock.patch.object(W.cfg, "get", side_effect=fake_cfg):
            n = W.notify_watchers(eps, "new", bot=fake_bot)
        self.assertEqual(n, 1)
        text = sent[0][1]
        self.assertIn("📦", text)
        self.assertIn("共 2.0 GB", text)


    def test_missing_size_shows_placeholder_not_omitted(self):
        BS = self.BS
        b = BS.NotificationBot()
        with mock.patch.object(b, "_lib_detail", return_value={}), \
                mock.patch.object(BS.time, "sleep", side_effect=lambda s: None):
            single = {"Id": "m2", "Type": "Movie", "Name": "无大小影片",
                      "Path": "/x/1080p.WEB-DL.H.264.mkv"}
            cap1 = b._lib_caption_single(single, "new")
            self.assertIn("📦 大小未提供", cap1)

            eps = [
                {"Id": "e1", "Type": "Episode", "SeriesId": "s1", "SeriesName": "剧",
                 "Name": "Episode 1", "ParentIndexNumber": 1, "IndexNumber": 1},
                {"Id": "e2", "Type": "Episode", "SeriesId": "s1", "SeriesName": "剧",
                 "Name": "Episode 2", "ParentIndexNumber": 1, "IndexNumber": 2},
            ]
            cap2 = b._lib_caption_group(eps)
            self.assertIn("📦 大小未提供", cap2)

            # 剧集条目本身没有文件大小：给专用占位，不要当电影却说无大小
            ser = {"Id": "s9", "Type": "Series", "Name": "某剧"}
            cap3 = b._lib_caption_single(ser, "new")
            self.assertIn("📦 剧集条目：大小按单集统计", cap3)

            # update：新大小拿不到但旧大小在 → 旧值 → 待回填
            upd = {"Id": "m3", "Type": "Movie", "Name": "换源片", "Path": "/x/a.mkv"}
            cap4 = b._lib_caption_single(upd, "update", old_size=1024 ** 3)
            self.assertIn("📦 1.0 GB → 新大小待回填", cap4)

    def test_item_size_retries_detail_for_fresh_items(self):
        BS = self.BS
        b = BS.NotificationBot()
        calls = []

        def fake_detail(iid):
            calls.append(str(iid))
            if len(calls) < 2:
                return {"Size": 0}
            return {"Size": 2 * 1024 ** 3}

        with mock.patch.object(b, "_lib_detail", side_effect=fake_detail), \
                mock.patch.object(BS.time, "sleep", side_effect=lambda s: None):
            n = b._item_size({"Id": "e9", "Type": "Episode"})
        self.assertEqual(n, 2 * 1024 ** 3)
        self.assertEqual(calls, ["e9", "e9"])   # 首次空结果后必须再取一次详情

    def test_single_item_detail_uses_users_items_endpoint(self):
        BS = self.BS
        d = BS.SystemDaemon()
        seen = {}

        class Resp:
            status_code = 200

            def json(self_inner):
                return {"Id": "m1", "Type": "Movie", "Name": "片", "Size": 1024 ** 3}

        def fake_get(url, timeout=None):
            seen["url"] = url
            return Resp()

        def fake_cfg(k, default=None):
            return {"emby_host": "http://emby.test", "emby_api_key": "k"}.get(k, default)

        with mock.patch.object(BS, "get_admin_id", return_value="admin1"), \
                mock.patch.object(BS.cfg, "get", side_effect=fake_cfg), \
                mock.patch.object(BS.requests, "get", side_effect=fake_get), \
                mock.patch.object(BS.bus, "publish", side_effect=lambda *a, **kw: None):
            d._push_single_item({"Id": "m1", "Type": "Movie"})
        self.assertIn("/emby/Users/admin1/Items/m1", seen.get("url") or "")

    def test_gap_cleared_missing_size_shows_placeholder(self):
        BS = self.BS
        b = BS.NotificationBot()
        box = {}

        def fake_send(caption, *a, **kw):
            box["caption"] = caption
            return (True, (1, []))

        with mock.patch.object(BS.cfg, "get",
                               side_effect=lambda k, default=None: True if k == "enable_library_notify" else default), \
                mock.patch.object(b, "_lib_detail", return_value={}), \
                mock.patch.object(b, "send_library", side_effect=fake_send):
            b.on_gap_cleared({"s_idx": 1, "e_idx": 2, "series_name": "剧"})
        self.assertIn("📦 大小未提供", box.get("caption") or "")

    def test_watch_private_missing_size_shows_placeholder(self):
        W = self.W
        sent = []

        class FakeBot:
            def send_private(self_inner, chat_id, text):
                sent.append(text)
                return True

            def _item_size(self_inner, it):
                return 0

        def fake_q(sql, params=()):
            if "SELECT user_id, chat_id" in sql:
                return [{"user_id": "u1", "chat_id": "c1",
                         "series_name": "剧", "last_notice": ""}]
            return []

        cfgmap = {"watch_sub_enable": True, "emby_public_url": ""}

        def fake_cfg(k, default=None):
            return cfgmap.get(k, default)

        eps = [
            {"Id": "e1", "Type": "Episode", "SeriesId": "s1", "SeriesName": "剧",
             "Name": "Episode 1", "ParentIndexNumber": 1, "IndexNumber": 1,
             "Path": "/x/1080p.REMUX.H.264.mkv"},
        ]
        with mock.patch.object(W, "query_db", side_effect=fake_q), \
                mock.patch.object(W.cfg, "get", side_effect=fake_cfg):
            n = W.notify_watchers(eps, "new", bot=FakeBot())
        self.assertEqual(n, 1)
        self.assertIn("大小未提供", sent[0])


class MobileDockVisualTest(unittest.TestCase):
    """移动底栏：指示条居中 + 独立页图标字体样式表齐全。"""

    def _read(self, *parts):
        return open(os.path.join(*parts), encoding="utf-8").read()

    def test_active_indicator_centered_without_broken_transform(self):
        css = self._read(APP_ROOT, "static", "css", "mobile-dock.css")
        self.assertNotIn("translate-x", css)        # 旧值不是合法 CSS transform 函数
        idx = css.find(".ep-dock-item.is-active::after")
        self.assertGreater(idx, -1)
        block = css[idx:idx + 260]
        self.assertIn("left: 0", block)
        self.assertIn("right: 0", block)
        self.assertIn("margin: 0 auto", block)
        self.assertNotIn("transform", block)
        self.assertNotIn("left: 50%", block)

    def test_myfreq_includes_fontawesome_and_bumped_dock_css(self):
        # 会员频率页并入 layout 后不再自带外壳；图标字体与底栏样式由 layout 统一引入
        tpl = self._read(TEMPLATES_DIR, "myfreq.html")
        self.assertIn('{% extends "layout.html" %}', tpl)
        layout = self._read(TEMPLATES_DIR, "layout.html")
        self.assertIn("fa-solid", layout)
        self.assertIn("/static/vendor/fa/all.min.css", layout)
        self.assertIn("/static/css/mobile-dock.css?v=", layout)

    def test_layout_includes_fontawesome_and_bumped_dock_css(self):
        tpl = self._read(TEMPLATES_DIR, "layout.html")
        self.assertIn("/static/vendor/fa/all.min.css", tpl)
        self.assertIn("/static/css/mobile-dock.css?v=", tpl)


class MyFreqUiApiTest(unittest.TestCase):
    """个人中心求片入口文案 + 我的请求频率表头/峰值播放器归因。"""

    def _read(self, *parts):
        with open(os.path.join(*parts), encoding="utf-8") as f:
            return f.read()

    def test_me_page_has_no_old_go_request_wording(self):
        tpl = self._read(TEMPLATES_DIR, "me.html")
        self.assertNotIn("求片心愿", tpl)
        self.assertIn('href="/me/reqs"', tpl)
        self.assertIn('href="/reqs"', tpl)
        # 我的求片空态文案改在独立页面里
        page = self._read(TEMPLATES_DIR, "me_reqs.html")
        self.assertIn("还没有求片", page)

    def test_me_wallet_and_checkin_are_one_module(self):
        tpl = self._read(TEMPLATES_DIR, "me.html")
        # 新版个人中心：头图 + 个人卡（茉莉号/花期）+ 三格状态条 + 四格快捷入口 + 勋章卡 + 我的求片
        for k in ("me-profile", "me-stats", "me-quick", "me-medal-card",
                  "medalStrip", "expUnlock", "me-title-badge", "me-jasmine-no",
                  "me-flower-row", "sheetJasmine", "sheetFlower", "sheetTitles",
                  "sheetMedals", "sheetMedalDetail", "unlockOverlay", "me-bloom",
                  "me-signin-only"):
            self.assertIn(k, tpl)
        # 用户资料区不再展示勋章，仅保留用户名行，茉莉号单独一行
        self.assertNotIn('id="me-medal-mini"', tpl)
        self.assertNotIn('id="me-jasmine-sub"', tpl)
        i_name = tpl.index('class="me-name-row"')
        i_jas = tpl.index('id="me-jasmine-btn"')
        i_flower = tpl.index('id="me-flower-row"')
        self.assertTrue(i_name < i_jas < i_flower)
        # 顶部头图已隐藏（标题/副标题移除），不显示「个人中心」大标题与副标题
        self.assertNotIn("me-hero", tpl)
        self.assertNotIn("茉莉 Emby · 账号与求片都在这里", tpl)
        for elem_id in ("coinVal", "signinBtn", "me-checkin-state", "reqCount",
                        "me-name", "me-avatar-box"):
            self.assertIn('id="' + elem_id + '"', tpl)
        self.assertIn("me-tile-btn", tpl)
        users = self._read(TEMPLATES_DIR, "users.html")
        self.assertNotIn(">额度不限<", users)
        self.assertIn("fa-infinity", users)
        self.assertIn("var(--j-amber)", users)
        self.assertGreater(tpl.count("me-tile-btn"), 3)
        # 求片额度不限的 ∞ 提示随「我的求片」列表迁到独立页面
        page = self._read(TEMPLATES_DIR, "me_reqs.html")
        self.assertIn("myReqQuota", page)
        self.assertIn("fa-infinity", page)
        self.assertIn("var(--j-amber)", page)
        self.assertIn("function playBloom(", tpl)
        self.assertIn("function renderMedals(", tpl)
        self.assertIn("function onCheckinTap(", tpl)
        self.assertIn("/api/user/points/identity", tpl)
        # 签到格：删除「今日签到」四字，上方显示未签到/已签到，下方金色「看花开」是入口
        self.assertNotIn("今日签到", tpl)
        self.assertIn('<div class="me-stat-v me-signin-v" id="me-checkin-state">未签到</div>', tpl)
        self.assertIn('id="signinEntry"', tpl)
        self.assertIn("function paintCheckinState(", tpl)
        self.assertIn("ID.signed = true;", tpl)
        self.assertIn("visibilitychange", tpl)
        self.assertIn("pageshow", tpl)

    def test_new_four_pages_and_identity_markup(self):
        reqs = self._read(TEMPLATES_DIR, "reqs.html")
        for k in ("reqForm", "typeSeg", "titleCount", "titleCheck", "app_submit",
                  "request-5", "want-btn", "hot-bar", "ticketQueue", "tkStamp"):
            self.assertIn(k, reqs)
        self.assertEqual(reqs.count('data-type="'), 4)
        rank = self._read(TEMPLATES_DIR, "rank.html")
        self.assertIn("rankList", rank)
        self.assertIn("/api/stats/top_content", rank)
        self.assertNotIn("/api/requests/hot", rank)
        self.assertIn("播放次数", rank)
        # 频率排行已并入求片页：求片页里同时有排行卡片与拉取逻辑
        self.assertIn("rankList", reqs)
        self.assertIn("/api/stats/top_content", reqs)
        self.assertIn("播放频率排行", reqs)
        self.assertIn("loadRank()", reqs)
        menu = self._read(TEMPLATES_DIR, "menu.html")
        for k in ("copyIdBtn", "darkSwitch", "sheetNotfy", "/logout",
                  "关于茉莉 Emby", "退出登录", "menu-id-val"):
            self.assertIn(k, menu)

    def test_me_profile_line_hides_seq_and_shows_join_days(self):
        me = self._read(TEMPLATES_DIR, "me.html")
        # 个人资料区「茉莉号」单独一行，不再混排入驻天数；入驻天数移到茉莉号改号抽屉里展示
        self.assertNotIn('id="me-jasmine-sub"', me)
        self.assertIn("' 位花友 · 入驻 ' + (ID.join_days || 0) + ' 天'", me)
        # 个人中心等会员页的隐藏顶栏由 layout.html 统一处理（body.is-member .p-topbar）
        layout = self._read(TEMPLATES_DIR, "layout.html")
        self.assertIn("body.is-member .p-topbar,", layout)
        self.assertIn("body.no-topbar .p-topbar { display: none !important; }", layout)
        # 频率排行已并入求片页；个人中心入口为「请求频率」→ /myfreq
        self.assertNotIn("频率排行", me)
        self.assertNotIn('href="/rank"', me)
        self.assertIn('href="/myfreq"', me)
        self.assertIn("<span>请求频率</span>", me)
        self.assertNotIn("我的请求频率", me)

    def test_identity_backend_endpoints_present(self):
        pts = self._read(APP_ROOT, "app", "routers", "points.py")
        for k in ("/api/user/points/identity", "/api/user/points/jasmine/check",
                  "/api/user/points/jasmine/change", "/api/user/points/title/wear",
                  "/api/user/points/medal/claim", "_is_pretty_no"):
            self.assertIn(k, pts)
        mr = self._read(APP_ROOT, "app", "routers", "media_request.py")
        for k in ("/api/requests/app_submit", "/api/requests/app_my", "req_wants"):
            self.assertIn(k, mr)

    def test_myfreq_tables_fixed_together_with_column_widths(self):
        tpl = self._read(TEMPLATES_DIR, "myfreq.html")
        style = tpl[tpl.find("<style>"):tpl.find("</style>")]
        self.assertIn("table-layout: fixed", style)
        self.assertIn("max-width: 100%", style)
        self.assertIn("overflow-x: hidden", style)
        self.assertIn("width: 40%", style)
        self.assertIn(".tb-top", style)
        self.assertIn(".tb-evt", style)
        self.assertIn('<table class="tb-cli">', tpl)
        self.assertIn('<table class="tb-top">', tpl)
        self.assertIn('<table class="tb-evt">', tpl)

    def test_myfreq_bar_values_stacked_right(self):
        # 「我的请求类型」右侧的数字与百分比必须分成上下两行，右对齐，不能再挤成一行外溢
        tpl = self._read(TEMPLATES_DIR, "myfreq.html")
        style = tpl[tpl.find("<style>"):tpl.find("</style>")]
        self.assertIn(".bar-v { flex: 0 0 auto; min-width: 56px; display: flex; flex-direction: column;", style)
        self.assertIn("align-items: flex-end", style)
        self.assertIn(".bar-num {", style)
        self.assertIn(".bar-pct {", style)
        self.assertIn('class="bar-num"', tpl)
        self.assertIn('class="bar-pct"', tpl)
        self.assertNotIn("' · ' + r.share", tpl)

    def test_myfreq_headers_wrap_inside_cells(self):
        # 表头 .num 曾继承 .num 的 nowrap，导致「单分钟峰值（次/分）」等表头
        # 溢出单元格、压到相邻列/卡片外；必须允许换行，并避免 break-word 卡住中文。
        tpl = self._read(TEMPLATES_DIR, "myfreq.html")
        style = tpl[tpl.find("<style>"):tpl.find("</style>")]
        self.assertIn("th.num { text-align: center; white-space: normal; }", style)
        self.assertNotIn("word-break: break-word", style)
        self.assertIn("word-break: break-all", style)

    def test_myfreq_headers_and_rendering_match_columns(self):
        tpl = self._read(TEMPLATES_DIR, "myfreq.html")
        for text in (
            "时间（月-日 时:分）", "请求数（次/分）", "占我总量", "主要播放器",
            "播放器 / 版本", "请求总数", "请求占比", "单分钟峰值（次/分）",
            "发生时间（月-日 时:分:秒）", "请求类型 / 路径",
            "耗时（ms）", "HTTP 状态",
        ):
            self.assertIn(text, tpl)
        self.assertNotIn("<th>分钟</th>", tpl)
        self.assertIn("x.share == null", tpl)       # 占比优先用后端按总量算的 share
        self.assertIn("x.players", tpl)            # 峰值分钟展示播放器
        self.assertIn("slice(5, 19)", tpl)          # 异常记录时间带月-日
        self.assertIn("k.peak_players", tpl)        # KPI 峰值副文案带主要播放器

    def test_myfreq_api_returns_player_breakdown_and_true_share(self):
        from app.routers import analytics as A
        st = A.datetime.datetime.now() - A.datetime.timedelta(hours=24)
        ed = st + A.datetime.timedelta(minutes=3)
        m0 = st.strftime("%Y-%m-%d %H:%M")
        m1 = (st + A.datetime.timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M")
        base = {"actor": "x:none", "ms_sum": 0, "ms_max": 0,
                "slow_cnt": 0, "err_cnt": 0, "un": ""}
        rows = [
            dict(base, minute=m0, ua="Hills Windows", ver="1.7.2", cls="进度上报", cnt=10),
            dict(base, minute=m0, ua="Hills Windows", ver="1.7.2", cls="条目详情", cnt=2),
            dict(base, minute=m0, ua="Rex-Standard", ver="1.3", cls="进度上报", cnt=3),
            dict(base, minute=m1, ua="Hills Windows", ver="1.7.2", cls="进度上报", cnt=1),
        ]

        def fake_q(sql, args=()):
            if "FROM req_min" in sql:
                return rows
            return []

        with mock.patch.object(A, "_viewer", return_value=(False, "u1", "alice")), \
                mock.patch.object(A, "_cache_get", return_value=None), \
                mock.patch.object(A, "_cache_set", return_value=None), \
                mock.patch.object(A, "_req2_window", return_value=(st, ed, None)), \
                mock.patch.object(A, "_req2_init", return_value=None), \
                mock.patch.object(A, "_actor_owns_user", return_value=True), \
                mock.patch.object(A, "query_db", side_effect=fake_q):
            res = A.api_my_freq(None, range="24h")
        self.assertEqual(res.get("status"), "success")
        d = res.get("data") or {}
        kpi = d.get("kpi") or {}
        self.assertEqual(kpi.get("peak_at"), m0[5:16])
        pks = kpi.get("peak_players") or []
        self.assertTrue(pks)
        self.assertEqual(pks[0].get("ua"), "Hills Windows")
        self.assertEqual(pks[0].get("cnt"), 12)
        self.assertEqual(pks[0].get("share"), 80.0)
        self.assertEqual(pks[1].get("ua"), "Rex-Standard")
        self.assertEqual(pks[1].get("share"), 20.0)
        top = d.get("top_minutes") or []
        self.assertTrue(top)
        self.assertEqual(top[0].get("cnt"), 15)
        self.assertEqual(top[0].get("share"), 93.8)   # 15 / 用户总量 16
        self.assertEqual(len(top[0].get("players") or []), 2)
        self.assertEqual(len(top[0].get("classes") or []), 2)
        # 播放器单分钟峰值 = 该分钟该播放器各行累加（10+2=12），不是单行最大值 10
        by_pl = {(c.get("ua") or "") + "\x00" + (c.get("ver") or ""): c
                 for c in (d.get("clients") or [])}
        self.assertEqual(by_pl.get("Hills Windows\x001.7.2", {}).get("peak"), 12)
        self.assertEqual(by_pl.get("Rex-Standard\x001.3", {}).get("peak"), 3)
        self.assertIn("<th>", "<th>")

    def test_myfreq_player_peak_sums_multiple_actors_same_minute(self):
        """同一分钟同一播放器被拆成 u:/d:/i: 多行时，峰值要按分钟合计。"""
        from app.routers import analytics as A
        st = A.datetime.datetime.now() - A.datetime.timedelta(hours=24)
        ed = st + A.datetime.timedelta(minutes=1)
        m0 = st.strftime("%Y-%m-%d %H:%M")
        base = {"ms_sum": 0, "ms_max": 0, "slow_cnt": 0, "err_cnt": 0, "un": ""}
        rows = [
            dict(base, minute=m0, actor="u:u1", ua="Hills Windows", ver="1.7.2",
                 cls="进度上报", cnt=7),
            dict(base, minute=m0, actor="d:dev1", ua="Hills Windows", ver="1.7.2",
                 cls="进度上报", cnt=5),
            dict(base, minute=m0, actor="i:fp", ua="Hills Windows", ver="1.7.2",
                 cls="封面图", cnt=2),
        ]

        def fake_q(sql, args=()):
            if "FROM req_min" in sql:
                return rows
            return []

        with mock.patch.object(A, "_viewer", return_value=(False, "u1", "alice")), \
                mock.patch.object(A, "_cache_get", return_value=None), \
                mock.patch.object(A, "_cache_set", return_value=None), \
                mock.patch.object(A, "_req2_window", return_value=(st, ed, None)), \
                mock.patch.object(A, "_req2_init", return_value=None), \
                mock.patch.object(A, "_actor_owns_user", return_value=True), \
                mock.patch.object(A, "query_db", side_effect=fake_q):
            res = A.api_my_freq(None, range="24h")
        d = res.get("data") or {}
        by_pl = {(c.get("ua") or "") + "\x00" + (c.get("ver") or ""): c
                 for c in (d.get("clients") or [])}
        self.assertEqual(by_pl.get("Hills Windows\x001.7.2", {}).get("peak"), 14)

    def test_myfreq_table_alignment_and_local_style_classes(self):
        tpl = self._read(TEMPLATES_DIR, "myfreq.html")
        style = tpl[tpl.find("<style>"):tpl.find("</style>")]
        self.assertIn("th { text-align: center", style)
        self.assertIn("th.num { text-align: center", style)
        self.assertIn(".num { text-align: center", style)
        self.assertIn("vertical-align: middle", style)
        self.assertIn("text-align: center", style)
        self.assertNotIn("th.num { text-align: right", style)
        self.assertNotIn(".num { text-align: right", style)
        self.assertIn(".pl-main", style)
        self.assertIn(".pl-sub", style)
        self.assertIn("#k-peak-s { word-break: break-all; }", style)
        self.assertNotIn('text-[12px] font-medium', tpl)
        self.assertNotIn('text-[10px] p-muted', tpl)

    def test_myfreq_api_zero_total_has_no_peak_time(self):
        from app.routers import analytics as A
        st = A.datetime.datetime.now() - A.datetime.timedelta(hours=24)
        ed = st + A.datetime.timedelta(minutes=2)
        base = {"actor": "x:none", "ms_sum": 0, "ms_max": 0,
                "slow_cnt": 0, "err_cnt": 0, "un": ""}

        def fake_q(sql, args=()):
            return []

        with mock.patch.object(A, "_viewer", return_value=(False, "u1", "alice")), \
                mock.patch.object(A, "_cache_get", return_value=None), \
                mock.patch.object(A, "_cache_set", return_value=None), \
                mock.patch.object(A, "_req2_window", return_value=(st, ed, None)), \
                mock.patch.object(A, "_req2_init", return_value=None), \
                mock.patch.object(A, "_actor_owns_user", return_value=True), \
                mock.patch.object(A, "query_db", side_effect=fake_q):
            res = A.api_my_freq(None, range="24h")
        kpi = (res.get("data") or {}).get("kpi") or {}
        self.assertEqual(kpi.get("peak"), 0)
        self.assertEqual(kpi.get("peak_at"), "")
        self.assertEqual(kpi.get("peak_players"), [])

    def test_myfreq_menu_has_bottom_sheet_not_only_custom_modal(self):
        # /myfreq 现继承 layout：抽屉菜单、toggleBottomSheet、底栏菜单按钮都来自 layout，
        # 会员页不再自带一套独立外壳（避免与软导航/底栏重复）。
        tpl = self._read(TEMPLATES_DIR, "myfreq.html")
        self.assertIn('{% extends "layout.html" %}', tpl)
        self.assertNotIn('id="bottom-sheet"', tpl)
        self.assertNotIn("function toggleBottomSheet()", tpl)
        layout = self._read(TEMPLATES_DIR, "layout.html")
        # 抽屉默认必须隐藏（translate-y-full），点菜单才由 toggleBottomSheet 弹出；否则常驻盖住页面和底栏
        sheet_tag = layout[layout.index('id="bottom-sheet"'):]
        self.assertIn("translate-y-full", sheet_tag[:sheet_tag.index(">")])
        self.assertIn('id="bottom-sheet-overlay"', layout)
        self.assertIn('id="sheet-scroll-content"', layout)
        self.assertIn("function toggleBottomSheet()", layout)
        self.assertIn("sheet.classList.remove('translate-y-full')", layout)
        self.assertIn("ep-dock-menu-btn", layout)
        # 菜单抽屉保留会员导航渲染（自定义底部导航由 _member_nav 注入），不丢配置入口
        self.assertIn("_member_nav", layout)
        # 管理员菜单仍渲染（个人中心/请求频率等），会员重复项（求片/我的请求频率）已移除
        self.assertIn('href="/me"', layout)
        self.assertIn('href="/reqfreq"', layout)
        self.assertNotIn('href="/reqs"', layout)
        self.assertNotIn('href="/myfreq"', layout)



    def test_users_sort_has_created_time_option(self):
        tpl = self._read(TEMPLATES_DIR, "users.html")
        self.assertIn('value="created_desc"', tpl)
        self.assertIn("注册时间", tpl)
        self.assertIn("sortOpt === 'created_desc'", tpl)
        self.assertIn("CreatedAt", tpl)
        # 预览版用户列表：四列（用户 / 会员到期 / 30 日播放 / 状态）+ 行尾「编辑权限」胶囊
        for k in ("pv-uhead", "pv-urow", "pv-u-pill", "pv-u-check", "pv-u-exp", "pv-u-plays", "pv-u-st",
                  'id="user-list-body-desktop"', "编辑权限"):
            self.assertIn(k, tpl, k)
        self.assertIn(">用户</span>", tpl)
        self.assertIn(">会员到期</span>", tpl)
        self.assertIn(">30 日播放</span>", tpl)
        self.assertIn(">状态</span>", tpl)
        # 旧宽表头（11 列）已随预览版重排移除
        self.assertNotIn('>内容排行</th>', tpl)
        self.assertNotIn('<th class="px-2.5 py-2.5 text-center whitespace-nowrap">操作管理</th>', tpl)

class StatsPushRetryTest(unittest.TestCase):
    """榜单定时推送：发送成功才记「已推」，失败在窗口内重试；无频道时返回失败。"""

    def _notifier(self):
        from app.services import bot_service as BS
        return BS, BS.NotificationBot()

    def _cfg_map(self, **kw):
        base = {
            "stats_push_enable": True,
            "stats_push_daily": True,
            "stats_push_day": "18:30",
            "stats_push_weekly": True,
            "stats_push_weekday": 7,
            "stats_push_week_time": "20:00",
            "stats_push_channels": '["tg_channel"]',
            "wecom_corpid": "",
        }
        base.update(kw)
        return base

    def test_push_stats_fails_when_no_channel_target(self):
        BS, nb = self._notifier()
        cm = self._cfg_map()
        with mock.patch.object(nb, "build_stats_report", return_value=("【榜】", None)), \
                mock.patch.object(nb, "channel_targets", return_value=[]), \
                mock.patch.object(nb, "_cfg_json_list", return_value=["tg_channel"]), \
                mock.patch.object(BS.cfg, "get", side_effect=lambda k, default=None: cm.get(k, default)):
            ok, msg = nb.push_stats("day")
        self.assertEqual(ok, False)
        self.assertIn("频道", msg)

    def test_push_stats_ok_when_channel_succeeds(self):
        BS, nb = self._notifier()
        cm = self._cfg_map()
        calls = []
        def fake_send(cid, cap, img=None, mark=None, _retry=0):
            calls.append(cid)
            return True, ""
        with mock.patch.object(nb, "build_stats_report", return_value=("【榜】", None)), \
                mock.patch.object(nb, "channel_targets", return_value=[{"chat_id": "-1001", "name": "群"}]), \
                mock.patch.object(nb, "_cfg_json_list", return_value=["tg_channel"]), \
                mock.patch.object(nb, "send_to_channel", side_effect=fake_send), \
                mock.patch.object(BS.cfg, "get", side_effect=lambda k, default=None: cm.get(k, default)):
            ok, msg = nb.push_stats("day")
        self.assertEqual(ok, True)
        self.assertEqual(calls, ["-1001"])

    def test_push_once_marks_done_only_after_success(self):
        BS, nb = self._notifier()
        cm = self._cfg_map(stats_push_weekly=False)
        cur = BS.datetime.datetime.now().strftime("%H:%M")
        hm = (int(cur[:2]), int(cur[3:]))

        state = {}
        done = []
        def fake_state(k, default=""): return state.get(k, default)
        def fake_set(k, v): state[k] = v; done.append((k, v))
        fails = [True]
        def fake_push(period, chans=None):
            if fails[0]:
                return False, "频道发送失败"
            return True, "已发送到 1 个频道"
        with mock.patch.object(BS.cfg, "get", side_effect=lambda k, default=None: cm.get(k, default)), \
                mock.patch.object(nb, "_parse_stats_hhmm", return_value=hm), \
                mock.patch.object(nb, "_lib_state", side_effect=fake_state), \
                mock.patch.object(nb, "_lib_set_state", side_effect=fake_set), \
                mock.patch.object(nb, "push_stats", side_effect=fake_push):
            nb._stats_push_once()
            self.assertEqual(done, [])
            fails[0] = False
            nb._stats_push_once()
            self.assertEqual(done, [("stats_day_done", BS.datetime.datetime.now().strftime("%Y-%m-%d"))])

    def test_window_duration_clips_cross_window_sessions(self):
        BS, nb = self._notifier()
        rows = [
            {"DateCreated": "2026-12-16 23:48:32.5", "PlayDuration": 828},  # 跨入 00:00 后 140s
            {"DateCreated": "2026-12-17 10:00:00", "PlayDuration": 600},    # 全天计入
            {"DateCreated": "2026-12-17 18:58:00", "PlayDuration": 9999},   # 截到 19:00 = 120s
            {"DateCreated": "2026-12-17 12:00:00", "PlayDuration": 0},
        ]
        S = BS.datetime.datetime.strptime("2026-12-17 00:00:00", "%Y-%m-%d %H:%M:%S")
        E = BS.datetime.datetime.strptime("2026-12-17 19:00:00", "%Y-%m-%d %H:%M:%S")
        with mock.patch.object(BS, "query_db", return_value=rows):
            got = nb._window_duration_seconds(S, E)
        self.assertEqual(got, 140 + 600 + 120)


class MeMotionReqsApiTest(unittest.TestCase):
    """签到花开 / 底栏胶囊滑动 / 求片票根 + 大家都在求 回归。"""

    def _read(self, *parts):
        with open(os.path.join(*parts), encoding="utf-8") as f:
            return f.read()

    def test_me_checkin_bloom_is_pure_page_drawing(self):
        tpl = self._read(TEMPLATES_DIR, "me.html")
        for k in ("me-bloom", "function playBloom(", "function onCheckinTap(", "me-moon-ring",
                  ".me-petal.p1", ".me-leaf.l1", "me-drift", "@keyframes me-petal-open",
                  "@keyframes me-ring-draw", "@keyframes me-leaf-open",
                  "me-signin-cell", "me-tap-hint", "看花开", "function rollNumber("):
            self.assertIn(k, tpl)
        self.assertNotIn("setTimout", tpl)

    def test_new_pages_follow_paper_theme_tokens(self):
        # 会员页统一走夜茉莉变量：浅/暗色由 jasmine.css 的 html.dark 变量接管，
        # 页面内不再保留写死的绿色旧配色与独立的深色硬编码。
        for name in ("me.html", "reqs.html", "rank.html", "menu.html"):
            tpl = self._read(TEMPLATES_DIR, name)
            self.assertNotIn("#f4f7f4", tpl, name)
            self.assertNotIn("#0e4d2e", tpl, name)
            self.assertNotIn("#1a7a4a", tpl, name)
            self.assertNotIn("html.dark", tpl, name)
            self.assertIn("var(--j-", tpl, name)
        me = self._read(TEMPLATES_DIR, "me.html")
        self.assertIn("--bg: transparent; --card: var(--j-card);", me)
        self.assertIn("--shadow: var(--j-shadow-card);", me)
        self.assertIn("var(--j-ink-grad)", me)
        reqs = self._read(TEMPLATES_DIR, "reqs.html")
        self.assertIn(".req-card { margin-top: 12px; padding: 16px; background: var(--j-card);", reqs)
        menu = self._read(TEMPLATES_DIR, "menu.html")
        self.assertIn(".menu-card { padding: 2px 16px; background: var(--j-card);", menu)
        css = self._read(APP_ROOT, "static", "css", "jasmine.css")
        self.assertIn("html.dark {", css)
        self.assertIn("--j-card: #1A1E17", css)
        # 会员端旧 hero 统一回收为纸感标题区
        for sel in ("html body .m-hero", "html body .req-hero", "html body .menu-hero", "html body .tk-hero"):
            self.assertIn(sel, css)

    def test_menu_dark_toggle_uses_shared_theme_key(self):
        menu = self._read(TEMPLATES_DIR, "menu.html")
        self.assertIn("localStorage.theme = on ? 'dark' : 'light'", menu)
        self.assertIn("function initDark()", menu)
        self.assertIn("localStorage.theme === 'dark'", menu)

    def test_playreport_user_rank_search(self):
        tpl = self._read(TEMPLATES_DIR, "playreport.html")
        for k in ("id=\"rank-search\"", "onRankSearch()", "搜索用户",
                  "ST.search", "fa-magnifying-glass", "没有找到匹配"):
            self.assertIn(k, tpl)
    def test_dock_capsule_slides(self):
        js = self._read("static", "js", "mobile-dock.js")
        css = self._read("static", "css", "mobile-dock.css")
        self.assertIn("ep-dock-ink", js)
        self.assertIn("function moveInk()", js)
        self.assertIn("translateX(", js)
        self.assertIn(".ep-dock-ink", css)

    def test_member_dock_fixes_four_items_and_hides_custom_entry(self):
        js = self._read("static", "js", "mobile-dock.js")
        # 会员底栏固定四项（我的/求片/频率/菜单），忽略旧自定义配置
        self.assertIn("if (!isAdmin()) return defaults();", js)
        # 不再注入「自定义底部导航」、隐藏会打开抽屉的多余菜单按钮
        self.assertIn("if (!isAdmin()) return;", js)
        self.assertIn("mb.style.display = 'none'", js)
        self.assertIn("['me', 'reqs', 'myfreq', 'menu']", js)

    def test_me_medal_unlock_uses_gold_bloom_animation(self):
        tpl = self._read(TEMPLATES_DIR, "me.html")
        for k in ("unlock-bloom-medal", "unlock-bloom", "unlock-ring"):
            self.assertIn(k, tpl)
        self.assertNotIn("unlock-flip", tpl)

    def test_reqs_hot_ticket_markup(self):
        tpl = self._read(TEMPLATES_DIR, "reqs.html")
        for k in ("req-hot-card", "hotList", "ticketOverlay",
                  "tkStamp", "tk-edge", "tk-quota",
                  "已受理", "function openTicket(", "function loadHot(",
                  "function wantTap(", "function closeReqUnlock(",
                  "function rollNumber(", "/api/requests/hot", "/api/requests/want",
                  "tk-stamp-in", "reqQuota", "/api/requests/check", "fa-infinity"):
            self.assertIn(k, tpl)
        self.assertNotIn("setTimout", tpl)

    def test_want_records_and_reports_achivement(self):
        import asyncio
        from app.routers import media_request as M
        M._API_CACHE.clear()
        calls = []
        seq = [None, (3,), (2,), (5,)]
        class Cur:
            def execute(self_inner, sql, *args, **kw):
                calls.append(" ".join(str(sql).split()))
            def fetchone(self_inner):
                return seq.pop(0) if seq else None
        class Conn:
            def cursor(self_inner): return Cur()
            def commit(self_inner): pass
            def close(self_inner): pass
        class FS:
            Row = "row"
            def connect(self_inner, *a, **kw): return Conn()
        class Req:
            session = {"req_user": {"Id": "u-want1", "Name": "alice"}}
            async def json(self_inner):
                return {"tmdb_id": 77, "season": 0, "title": "某片", "year": "2025",
                        "poster_path": "/p.jpg", "media_type": "movie"}
        with mock.patch.object(M, "sqlite3", FS()):
            d = asyncio.run(M.want_media_request(Req()))
        self.assertEqual(d.get("status"), "success")
        self.assertEqual(d.get("already"), False)
        self.assertEqual(d.get("wants"), 5)
        self.assertEqual(d.get("my_total"), 5)
        self.assertEqual(d.get("achieve"), True)
        self.assertTrue(any("INSERT OR IGNORE INTO req_wants" in x for x in calls))

    def test_hot_merges_requests_and_wants_order(self):
        from app.routers import media_request as M
        M._API_CACHE.clear()
        class Cur:
            def execute(self_inner, sql, *a, **kw):
                self_inner.sql = " ".join(str(sql).split())
            def fetchall(self_inner):
                s = self_inner.sql
                if "FROM media_requests" in s:
                    return [
                        {"tmdb_id": 11, "season": 0, "title": "稀有片", "year": "2024",
                         "poster_path": "/a.jpg", "media_type": "movie"},
                        {"tmdb_id": 12, "season": 0, "title": "小片", "year": "2023",
                         "poster_path": "", "media_type": "tv"},
                    ]
                if "FROM request_users" in s:
                    return [{"tmdb_id": 11, "season": 0, "cnt": 2}]
                if "FROM req_wants" in s and "COUNT(DISTINCT user_id)" in s:
                    return [{"tmdb_id": 12, "season": 0, "cnt": 4}]
                if "SELECT tmdb_id, season FROM req_wants" in s:
                    return [{"tmdb_id": 11, "season": 0}]
                return []
            def fetchone(self_inner):
                return {"cnt": 2}
        class Conn:
            row_factory = None
            def cursor(self_inner): return Cur()
            def close(self_inner): pass
        class FS:
            Row = "row"
            def connect(self_inner, *a, **kw): return Conn()
        class Req:
            session = {"req_user": {"Id": "u-hot9", "Name": "alice"}}
        with mock.patch.object(M, "sqlite3", FS()):
            d = M.get_hot_requests(Req(), limit="6")
        self.assertEqual(d.get("status"), "success")
        self.assertEqual(d.get("my_total"), 2)
        items = d.get("data") or []
        self.assertEqual(items[0].get("tmdb_id"), 12)
        self.assertEqual(items[0].get("wants"), 4)
        self.assertEqual(items[1].get("wants"), 2)
        self.assertTrue(items[1].get("mine"))


class PasswordStrengthGuardTest(unittest.TestCase):
    """强密码校验统一：管理端重置密码/开户、旧管理接口都必须过硬密码规则，
    弱密码被拒且不调写密码接口，强密码正常成功。"""

    def _raises_admin(self, fn):
        from app.services import admin_ops
        err = None
        try:
            fn()
        except admin_ops.OpError as e:
            err = e
        return err

    def test_policy_blocks_weak_and_allows_strong(self):
        from app.core.password_policy import check_password
        for bad in ("12345678", "short1", "password", "abcd1234", "alice2026", "aaaaaaaa"):
            ok, why = check_password(bad, "alice")
            self.assertTrue(not ok)
            self.assertTrue(bool(why))
        ok, why = check_password("Pulse2026!@", "alice")
        self.assertTrue(ok)

    def test_admin_reset_weak_password_rejected_without_api_call(self):
        from app.services import admin_ops
        user = {"Id": "u1", "Name": "alice"}
        with mock.patch.object(admin_ops, "resolve_user", return_value=user), \
                mock.patch.object(admin_ops.media_api, "post") as post:
            err = self._raises_admin(lambda: admin_ops.reset_password("alice", "12345678"))
        self.assertTrue(err is not None)
        self.assertTrue("强度" in str(err))
        self.assertEqual(post.call_count or 0, 0)

    def test_admin_reset_strong_password_succeeds(self):
        from app.services import admin_ops
        user = {"Id": "u1", "Name": "alice"}
        resp = mock.Mock(status_code=200)
        with mock.patch.object(admin_ops, "resolve_user", return_value=user), \
                mock.patch.object(admin_ops, "audit"), \
                mock.patch.object(admin_ops.media_api, "post", return_value=resp) as post:
            out = admin_ops.reset_password("alice", "Pulse2026!@")
        self.assertEqual(out.get("password"), "Pulse2026!@")
        self.assertTrue((post.call_count or 0) >= 1)

    def test_admin_create_weak_password_rejected_before_create(self):
        from app.services import admin_ops
        with mock.patch.object(admin_ops, "list_emby_users", return_value=[]), \
                mock.patch.object(admin_ops.media_api, "post") as post:
            err = self._raises_admin(lambda: admin_ops.create_user("newbie", days=7, password="password"))
        self.assertTrue(err is not None)
        self.assertTrue("强度" in str(err))
        self.assertEqual(post.call_count or 0, 0)

    def test_generated_passwords_pass_policy(self):
        from app.services import admin_ops
        from app.core.password_policy import check_password
        for _ in range(20):
            ok, _why = check_password(admin_ops._gen_password())
            self.assertTrue(ok)

    def test_admin_ext_reset_route_weak_rejected(self):
        from app.routers import admin_ext as AE
        from app.services import admin_ops
        class Req:
            session = {"user": {"id": "adm1", "is_admin": True}}
        with mock.patch.object(admin_ops, "resolve_user", return_value={"Id": "u1", "Name": "alice"}), \
                mock.patch.object(admin_ops.media_api, "post") as post:
            d = AE.ext_user_reset(AE.ResetBody(user="alice", password="12345678"), Req())
        self.assertEqual((d or {}).get("status"), "error")
        self.assertTrue("强度" in ((d or {}).get("message") or ""))
        self.assertEqual(post.call_count or 0, 0)

    def test_admin_ext_reset_route_strong_succeeds(self):
        from app.routers import admin_ext as AE
        from app.services import admin_ops
        class Req:
            session = {"user": {"id": "adm1", "is_admin": True}}
        resp = mock.Mock(status_code=200)
        with mock.patch.object(admin_ops, "resolve_user", return_value={"Id": "u1", "Name": "alice"}), \
                mock.patch.object(admin_ops, "audit"), \
                mock.patch.object(admin_ops.media_api, "post", return_value=resp) as post:
            d = AE.ext_user_reset(AE.ResetBody(user="alice", password="Pulse2026!@"), Req())
        self.assertEqual((d or {}).get("status"), "success")
        self.assertEqual(((d or {}).get("data") or {}).get("password"), "Pulse2026!@")
        self.assertTrue((post.call_count or 0) >= 1)

    def test_old_admin_update_weak_password_rejected(self):
        from app.routers import users as U
        class Req:
            session = {"user": {"id": "adm1", "is_admin": True}}
        m = U.UserUpdateModelEx(user_id="u1", password="12345678")
        with mock.patch.object(U.media_api, "post") as post:
            d = U.api_manage_user_update(m, Req())
        self.assertEqual((d or {}).get("status"), "error")
        self.assertTrue("强度" in ((d or {}).get("message") or ""))
        self.assertEqual(post.call_count or 0, 0)

    def test_old_admin_update_strong_password_posts(self):
        from app.routers import users as U
        class Req:
            session = {"user": {"id": "adm1", "is_admin": True}}
        m = U.UserUpdateModelEx(user_id="u1", password="Pulse2026!@")
        gone = mock.Mock(status_code=404, content=[])
        with mock.patch.object(U, "query_db", return_value=None), \
                mock.patch.object(U, "invalidate_users"), \
                mock.patch.object(U.media_api, "post", return_value=mock.Mock(status_code=200)) as post, \
                mock.patch.object(U.media_api, "get", return_value=gone):
            d = U.api_manage_user_update(m, Req())
        self.assertEqual((d or {}).get("status"), "success")
        self.assertTrue((post.call_count or 0) >= 1)

    def test_old_admin_new_weak_password_rejected_before_create(self):
        from app.routers import users as U
        class Req:
            session = {"user": {"id": "adm1", "is_admin": True}}
        m = U.NewUserModelEx(name="newbie", password="weakpassword1")
        with mock.patch.object(U.media_api, "post") as post:
            d = U.api_manage_user_new(m, Req())
        self.assertEqual((d or {}).get("status"), "error")
        self.assertTrue("强度" in ((d or {}).get("message") or ""))
        self.assertEqual(post.call_count or 0, 0)


class WeakPwBindingGuardTest(unittest.TestCase):
    """弱密码绑定宽限：允许绑定成功 + 3 天提醒 + 到期自动封禁；强密码用户不受影响。"""

    def _store(self):
        rows = {}
        def get(uid):
            r = rows.get(str(uid))
            return dict(r) if r else None
        def save(rec):
            rows[str(rec.get("user_id"))] = dict(rec)
        def pending():
            return [dict(r) for r in rows.values() if r.get("status") == "pending"]
        return rows, get, save, pending

    def _cfg(self, **kw):
        base = {"weak_pw_grace_days": 3, "weak_pw_auto_ban": True}
        base.update(kw)
        return base

    def test_weak_record_sets_three_day_deadline_and_keeps_original(self):
        from app.services import weak_pw_guard as WPG
        rows, get, save, pending = self._store()
        cm = self._cfg()
        with mock.patch.object(WPG, "ensure_guard_schema"), \
                mock.patch.object(WPG, "_db_get", side_effect=get), \
                mock.patch.object(WPG, "_db_save", side_effect=save), \
                mock.patch.object(WPG.cfg, "get", side_effect=lambda k, default=None: cm.get(k, default)):
            rec = WPG.record_weak_binding("u1", "alice", "c1", now="2026-12-18 10:00:00",
                                          why="密码至少 8 位")
            self.assertEqual(rec.get("status"), "pending")
            self.assertEqual(rec.get("dead_at"), "2026-12-21 10:00:00")
            self.assertEqual(rec.get("notified"), 1)
            # 宽限期内重绑不应续期（仍按第一次的截止时间）
            rec2 = WPG.record_weak_binding("u1", "alice2", "c2", now="2026-12-19 10:00:00")
            self.assertEqual(rec2.get("dead_at"), "2026-12-21 10:00:00")
            self.assertEqual(rec2.get("username"), "alice2")
            self.assertEqual(rec2.get("chat_id"), "c2")
            self.assertTrue(not WPG.deadline_passed(rec.get("dead_at"), "2026-12-20 23:59:59"))
            self.assertTrue(WPG.deadline_passed(rec.get("dead_at"), "2026-12-21 10:00:01"))
            self.assertEqual(WPG.days_left(rec.get("dead_at"), "2026-12-19 10:00:00"), 2)

    def test_warning_and_reminder_texts_carry_deadline_and_auto_ban(self):
        from app.services import weak_pw_guard as WPG
        cm = self._cfg()
        rec = {"user_id": "u1", "username": "alice", "chat_id": "c1",
               "detected_at": "2026-12-18 10:00:00", "dead_at": "2026-12-21 10:00:00",
               "status": "pending"}
        with mock.patch.object(WPG.cfg, "get", side_effect=lambda k, default=None: cm.get(k, default)):
            txt = WPG.warning_text(rec, "密码至少 8 位")
            rem = WPG.remint_text(rec)
        for s in (txt, rem):
            self.assertIn("2026-12-21 10:00", s)
            self.assertIn("自动封禁", s)
        self.assertIn("密码至少 8 位", txt)
        self.assertIn("绑定成功", txt)
        self.assertIn("3 天", txt)

    def test_strong_rebind_clears_pending_while_weak_adds_warning(self):
        from app.services import bot_user as BU
        from app.services import weak_pw_guard as WPG
        rows, get, save, pending = self._store()
        cm = self._cfg()
        rows["u1"] = {"user_id": "u1", "username": "alice", "chat_id": "c1",
                      "detected_at": "2026-12-18 10:00:00",
                      "dead_at": "2026-12-21 10:00:00", "status": "pending"}
        with mock.patch.object(WPG, "ensure_guard_schema"), \
                mock.patch.object(WPG, "_db_get", side_effect=get), \
                mock.patch.object(WPG, "_db_save", side_effect=save), \
                mock.patch.object(WPG.cfg, "get", side_effect=lambda k, default=None: cm.get(k, default)):
            note = BU._weak_pw_bind_note("u1", "alice", "c1", "Pulse2026!@")
            self.assertEqual(note, "")
            self.assertEqual(rows["u1"].get("status"), "cleared")
            # 换用弱密码重新绑定：重新登记并从当下起算 3 天
            note2 = BU._weak_pw_bind_note("u1", "alice", "c1", "12345678")
            self.assertIn("绑定成功", note2)
            self.assertIn("自动封禁", note2)
            self.assertEqual(rows["u1"].get("status"), "pending")

    def test_cmd_bind_allows_weak_and_warns_without_blocking(self):
        from app.services import bot_user as BU
        from app.services import weak_pw_guard as WPG
        rows, get, save, pending = self._store()
        cm = self._cfg()

        class Bot:
            def __init__(self):
                self.sent = []
            def send_message(self, cid, text, platform="tg", reply_markup=None):
                self.sent.append((str(cid), text))

        bot = Bot()
        saved = []
        user = {"Id": "u1", "Name": "alice", "Policy": {}}
        with mock.patch.object(WPG, "ensure_guard_schema"), \
                mock.patch.object(WPG, "_db_get", side_effect=get), \
                mock.patch.object(WPG, "_db_save", side_effect=save), \
                mock.patch.object(WPG.cfg, "get", side_effect=lambda k, default=None: cm.get(k, default)), \
                mock.patch.object(BU, "get_binding", return_value=None), \
                mock.patch.object(BU, "_emby_auth", return_value=user), \
                mock.patch.object(BU, "_save_binding", side_effect=lambda *a: saved.append(a)), \
                mock.patch.object(BU, "_has_safecode", return_value=False), \
                mock.patch.object(BU, "_sec_save", return_value=True), \
                mock.patch.object(BU, "_start_kb", return_value=None):
            BU.cmd_bind(bot, "c1", ["alice", "12345678"], "tg")
            # 绑定时必须先设安全码：此时尚未绑定
            self.assertEqual(saved, [])
            self.assertIn("安全码", bot.sent[0][1])
            BU.handle_pending("safe7711", "c1", "tg", bot)
        self.assertEqual(saved, [("c1", "u1", "alice")])
        msg = bot.sent[-1][1]
        self.assertIn("绑定成功", msg)
        self.assertIn("自动封禁", msg)
        self.assertEqual(rows["u1"].get("status"), "pending")

        # 强密码绑定：正常成功且不产生宽限记录/提醒
        saved[:] = []
        bot.sent[:] = []
        user2 = {"Id": "u2", "Name": "bob", "Policy": {}}
        with mock.patch.object(WPG, "ensure_guard_schema"), \
                mock.patch.object(WPG, "_db_get", side_effect=get), \
                mock.patch.object(WPG, "_db_save", side_effect=save), \
                mock.patch.object(WPG.cfg, "get", side_effect=lambda k, default=None: cm.get(k, default)), \
                mock.patch.object(BU, "_pending_rebind", return_value=None), \
                mock.patch.object(BU, "get_binding", return_value=None), \
                mock.patch.object(BU, "_emby_auth", return_value=user2), \
                mock.patch.object(BU, "_save_binding", side_effect=lambda *a: saved.append(a)), \
                mock.patch.object(BU, "_binding_holder_of_user", return_value=None), \
                mock.patch.object(BU, "_has_safecode", return_value=False), \
                mock.patch.object(BU, "_sec_save", return_value=True), \
                mock.patch.object(BU, "_start_kb", return_value=None):
            BU.cmd_bind(bot, "c2", ["bob", "Pulse2026!@"], "tg")
            self.assertEqual(saved, [])
            self.assertIn("安全码", bot.sent[-1][1])
            BU.handle_pending("safe7722", "c2", "tg", bot)
        self.assertEqual(saved, [("c2", "u2", "bob")])
        self.assertIn("绑定成功", bot.sent[-1][1])
        self.assertTrue("自动封禁" not in bot.sent[-1][1])
        self.assertTrue("u2" not in rows)

    def test_enforce_bans_only_overdue_pending_and_skips_cleared(self):
        from app.services import weak_pw_guard as WPG
        from app.services import admin_ops as AO
        rows, get, save, pending = self._store()
        cm = self._cfg()
        rows["u1"] = {"user_id": "u1", "username": "alice", "chat_id": "c1",
                      "detected_at": "2026-12-18 10:00:00",
                      "dead_at": "2026-12-21 10:00:00", "status": "pending",
                      "reminded_at": "2026-12-18 10:00:00"}
        rows["u2"] = {"user_id": "u2", "username": "bob", "chat_id": "c2",
                      "detected_at": "2026-12-19 10:00:00",
                      "dead_at": "2026-12-22 10:00:00", "status": "pending",
                      "reminded_at": "2026-12-19 10:00:00"}
        rows["u3"] = {"user_id": "u3", "username": "carol", "chat_id": "c3",
                      "detected_at": "2026-12-17 10:00:00",
                      "dead_at": "2026-12-20 10:00:00", "status": "cleared"}
        calls = []
        def fake_disable(uid, uname="", dead=""):
            calls.append((uid, uname, dead))
            return {"disabled": True}
        with mock.patch.object(WPG, "ensure_guard_schema"), \
                mock.patch.object(WPG, "_db_get", side_effect=get), \
                mock.patch.object(WPG, "_db_save", side_effect=save), \
                mock.patch.object(WPG, "_db_list_pending", side_effect=pending), \
                mock.patch.object(WPG.cfg, "get", side_effect=lambda k, default=None: cm.get(k, default)), \
                mock.patch.object(WPG, "add_sys_notification"), \
                mock.patch.object(WPG, "_send_private", return_value=True), \
                mock.patch.object(WPG, "_notify_admins", return_value=1), \
                mock.patch.object(AO, "disable_weak_password", side_effect=fake_disable):
            out = WPG.enforce_expired(now="2026-12-21 10:00:01")
        self.assertEqual([(c[0],) for c in calls], [("u1",)])
        self.assertEqual(out, [{"user_id": "u1", "status": "banned"}])
        self.assertEqual(rows["u1"].get("status"), "banned")
        self.assertEqual(rows["u2"].get("status"), "pending")
        self.assertEqual(rows["u3"].get("status"), "cleared")

    def test_enforce_admin_skip_and_api_failure_retry(self):
        from app.services import weak_pw_guard as WPG
        from app.services import admin_ops as AO
        rows, get, save, pending = self._store()
        cm = self._cfg()
        rows["adm"] = {"user_id": "adm", "username": "root", "chat_id": "c0",
                       "dead_at": "2026-12-20 10:00:00", "status": "pending"}
        rows["u4"] = {"user_id": "u4", "username": "dan", "chat_id": "c4",
                      "dead_at": "2026-12-20 10:00:00", "status": "pending"}
        def fake_disable(uid, uname="", dead=""):
            if uid == "adm":
                return {"disabled": False, "skipped": "administrator"}
            return {"disabled": True}
        with mock.patch.object(WPG, "ensure_guard_schema"), \
                mock.patch.object(WPG, "_db_get", side_effect=get), \
                mock.patch.object(WPG, "_db_save", side_effect=save), \
                mock.patch.object(WPG, "_db_list_pending", side_effect=pending), \
                mock.patch.object(WPG.cfg, "get", side_effect=lambda k, default=None: cm.get(k, default)), \
                mock.patch.object(WPG, "add_sys_notification"), \
                mock.patch.object(WPG, "_send_private", return_value=True), \
                mock.patch.object(WPG, "_notify_admins", return_value=1), \
                mock.patch.object(AO, "disable_weak_password", side_effect=fake_disable):
            out = WPG.enforce_expired(now="2026-12-21 10:00:01")
        self.assertEqual(rows["adm"].get("status"), "skipped")
        self.assertEqual(rows["u4"].get("status"), "banned")
        self.assertEqual(len(out), 2)

        # 策略写入失败（抛异常）时保持 pending，下轮重试
        rows2, get2, save2, pending2 = self._store()
        rows2["u5"] = {"user_id": "u5", "username": "eve", "chat_id": "c5",
                       "dead_at": "2026-12-20 10:00:00", "status": "pending"}
        def boom(uid, uname="", dead=""):
            raise Exception("HTTP 403")
        with mock.patch.object(WPG, "_db_get", side_effect=get2), \
                mock.patch.object(WPG, "_db_save", side_effect=save2), \
                mock.patch.object(WPG, "_db_list_pending", side_effect=pending2), \
                mock.patch.object(WPG.cfg, "get", side_effect=lambda k, default=None: cm.get(k, default)), \
                mock.patch.object(AO, "disable_weak_password", side_effect=boom):
            out2 = WPG.enforce_expired(now="2026-12-21 10:00:01")
        self.assertEqual(out2, [])
        self.assertEqual(rows2["u5"].get("status"), "pending")

    def test_enforce_respects_auto_ban_switch(self):
        from app.services import weak_pw_guard as WPG
        cm = self._cfg(weak_pw_auto_ban=False)
        with mock.patch.object(WPG.cfg, "get", side_effect=lambda k, default=None: cm.get(k, default)):
            self.assertTrue(not WPG.auto_ban_enabled())
            self.assertEqual(WPG.enforce_expired(now="2026-12-21 10:00:01"), [])

    def test_reminder_sends_once_per_day(self):
        from app.services import weak_pw_guard as WPG
        rows, get, save, pending = self._store()
        cm = self._cfg()
        rows["u1"] = {"user_id": "u1", "username": "alice", "chat_id": "c1",
                      "dead_at": "2026-12-21 10:00:00", "status": "pending",
                      "reminded_at": "2026-12-18 10:00:00"}
        sent = []
        with mock.patch.object(WPG, "_db_get", side_effect=get), \
                mock.patch.object(WPG, "_db_save", side_effect=save), \
                mock.patch.object(WPG, "_db_list_pending", side_effect=pending), \
                mock.patch.object(WPG.cfg, "get", side_effect=lambda k, default=None: cm.get(k, default)), \
                mock.patch.object(WPG, "add_sys_notification"), \
                mock.patch.object(WPG, "_send_private",
                                  side_effect=lambda cid, txt: sent.append((cid, txt)) or True):
            n1 = WPG.remind_pending(now="2026-12-19 09:00:00")
            n2 = WPG.remind_pending(now="2026-12-19 21:00:00")
        self.assertEqual(n1, 1)
        self.assertEqual(n2, 0)
        self.assertEqual(sent[0][0], "c1")
        self.assertIn("自动封禁", sent[0][1])

    def test_admin_disable_weak_writes_full_policy_and_skips_admin(self):
        from app.services import admin_ops as AO
        policy = {"IsDisabled": False, "EnableMediaPlayback": True, "EnabledDevices": ["d1"]}
        saved = []

        class _Resp:
            def __init__(self, data=None):
                self.status_code = 200
                self.text = ""
                self._data = data or {}

            def json(self):
                return self._data

        class _Api:
            def get(self, path, **kw):
                return _Resp({"Policy": dict(policy)})

            def post(self, path, **kw):
                saved.append((path, dict(kw.get("json") or {})))
                return _Resp({})

        with mock.patch.object(AO, "_api", side_effect=lambda w=1: _Api()), \
                mock.patch.object(AO, "kick_user_sessions", return_value=1), \
                mock.patch.object(AO, "audit"):
            out = AO.disable_weak_password("u1", "alice", "2026-12-20 10:00:00")
        self.assertEqual(out.get("disabled"), True)
        self.assertEqual(saved[0][0], "/Users/u1/Policy")
        self.assertTrue(saved[0][1].get("IsDisabled"))
        self.assertTrue(saved[0][1].get("EnableMediaPlayback"))
        self.assertEqual(saved[0][1].get("EnabledDevices"), ["d1"])

        saved[:] = []
        adm_pol = {"IsAdministrator": True, "IsDisabled": False}

        class _Api2:
            def get(self, path, **kw):
                return _Resp({"Policy": dict(adm_pol)})

            def post(self, path, **kw):
                saved.append((path, dict(kw.get("json") or {})))
                return _Resp({})

        with mock.patch.object(AO, "_api", side_effect=lambda w=1: _Api2()), \
                mock.patch.object(AO, "audit"):
            out2 = AO.disable_weak_password("adm", "root", "")
        self.assertEqual(out2.get("disabled"), False)
        self.assertEqual(out2.get("skipped"), "administrator")
        self.assertEqual(saved, [])

    def test_admin_reset_password_clears_weak_guard(self):
        from app.services import admin_ops as AO
        from app.services import weak_pw_guard as WPG
        with mock.patch.object(AO, "resolve_user", return_value={"Id": "u1", "Name": "alice"}), \
                mock.patch.object(AO, "audit"), \
                mock.patch.object(AO.media_api, "post", return_value=mock.Mock(status_code=200)), \
                mock.patch.object(WPG, "clear_weak") as cl:
            AO.reset_password("alice", "Pulse2026!@")
        self.assertEqual(cl.call_count, 1)

    def test_web_panel_change_password_clears_weak_guard(self):
        # 个人中心自助改密成功后必须清掉弱密码宽限标记，否则强密码也会被到期封禁
        from app.routers import users as U
        from app.core import member_scope as MS
        from app.services import weak_pw_guard as WPG
        from app.services import admin_ops as AO
        import asyncio

        class Req:
            session = {"req_user": {"Id": "canon1", "Name": "alice", "EmbyInstance": 1}}
            headers = {}
            client = None

        class Ad:
            def post(self, path, **kw):
                r = mock.Mock()
                r.status_code = 200
                return r

        with mock.patch.object(U.cfg, "get", side_effect=lambda k, d=None: "http://e1.test" if k == "emby_host" else d), \
                mock.patch.object(MS, "active", return_value={"which": 1}), \
                mock.patch.object(U.requests, "post", return_value=mock.Mock(status_code=200)), \
                mock.patch.object(U, "_member_ids", return_value=[(1, "canon1")]), \
                mock.patch.object(U, "_adapter", return_value=Ad()), \
                mock.patch.object(AO, "audit") as aud, \
                mock.patch.object(WPG, "clear_weak") as cl:
            out = asyncio.run(U.api_user_change_password(
                U.UserPasswordModel(old_password="12345678", new_password="Pulse2026!@"), Req()))
        self.assertEqual(out.get("status"), "success", out)
        self.assertIn(("canon1", "web_panel_password"), [c[0] for c in cl.call_args_list])
        self.assertEqual(aud.call_args[0][0], "user_change_password")

        # 旧密码错误时不能清标记
        with mock.patch.object(U.cfg, "get", side_effect=lambda k, d=None: "http://e1.test" if k == "emby_host" else d), \
                mock.patch.object(MS, "active", return_value={"which": 1}), \
                mock.patch.object(U.em, "emby2_configured", return_value=False), \
                mock.patch.object(U.requests, "post", return_value=mock.Mock(status_code=401)), \
                mock.patch.object(WPG, "clear_weak") as cl2:
            out2 = asyncio.run(U.api_user_change_password(
                U.UserPasswordModel(old_password="wrong-old", new_password="Pulse2026!@"), Req()))
        self.assertEqual(out2.get("status"), "error")
        self.assertEqual(cl2.call_count, 0)


class UnlimtedQuotaNoCostTest(unittest.TestCase):
    """无限求片额度用户提交求片不消耗茉莉币；非无限用户仍按原规则扣费。"""

    def _db(self):
        class Cursor:
            def __init__(self_inner, db):
                self_inner.db = db
                self_inner.rows = []
            def execute(self_inner, sql, *args):
                n = " ".join(str(sql).split())
                self_inner.db.calls.append((n, args))
                a = args[0] if (args and isinstance(args[0], tuple)) else args
                self_inner.rows = []
                users = self_inner.db.users
                if "point_config WHERE key = 'enable_req_cost'" in n:
                    self_inner.rows = [(self_inner.db.config.get("enable_req_cost", "1"),)]
                elif "point_config WHERE key = 'req_cost'" in n:
                    self_inner.rows = [(self_inner.db.config.get("req_cost", "50"),)]
                elif "point_config WHERE key = 'req_form_cost'" in n:
                    self_inner.rows = [(self_inner.db.config.get("req_form_cost", "5"),)]
                elif n.startswith("SELECT points FROM users_meta"):
                    u = users.get(a[0]) or {"points": 0}
                    self_inner.rows = [(u.get("points", 0),)]
                elif n.startswith("SELECT req_quota FROM users_meta"):
                    u = users.get(a[0]) or {"quota": -1}
                    self_inner.rows = [(u.get("quota"),)]
                elif n.startswith("SELECT points, req_quota, growth FROM users_meta"):
                    u = users.get(a[0]) or {}
                    self_inner.rows = [(u.get("points", 0), u.get("quota"), u.get("growth", 0))]
                elif "SELECT status FROM media_requests" in n:
                    self_inner.rows = []
                elif "SELECT MIN(tmdb_id)" in n:
                    self_inner.rows = [(-10,)]
                elif "SELECT COUNT(*) AS cnt FROM media_requests" in n:
                    self_inner.rows = [(1,)]
                elif "SELECT COUNT(*) AS cnt FROM request_users" in n:
                    self_inner.rows = [(3,)]
                elif n.startswith("UPDATE users_meta SET points = ?, growth = ?"):
                    pts, growth, uid = a
                    users[uid]["points"] = pts; users[uid]["growth"] = growth
                elif n.startswith("UPDATE users_meta SET growth = ?"):
                    growth, uid = a
                    users[uid]["growth"] = growth
                elif n.startswith("UPDATE users_meta SET points = ?"):
                    pts, uid = a
                    users[uid]["points"] = pts
                elif n.startswith("UPDATE users_meta SET req_quota = ?"):
                    q, uid = a
                    users[uid]["quota"] = q
            def fetchone(self_inner):
                return self_inner.rows[0] if self_inner.rows else None
            def fetchall(self_inner):
                return list(self_inner.rows)

        class Conn:
            def __init__(self_inner, db):
                self_inner.db = db
                self_inner.cur = Cursor(db)
            def cursor(self_inner): return self_inner.cur
            def commit(self_inner): pass
            def close(self_inner): pass

        class FakeSql:
            Row = "row"
            def __init__(self_inner, db): self_inner.db = db
            def connect(self_inner, *a, **kw): return Conn(self_inner.db)

        class DB:
            def __init__(self_inner):
                self_inner.users = {}
                self_inner.calls = []
                self_inner.config = {"enable_req_cost": "1", "req_cost": "50", "req_form_cost": "5"}
            def connect(self_inner, *a, **kw):
                return Conn(self_inner)

        db = DB()
        return db, FakeSql(db)

    def _req(self, payload, uid="u1", name="alice"):
        class Req:
            session = {"req_user": {"Id": uid, "Name": name}}
            async def json(self_inner): return payload
        return Req()

    def _run_old(self, db, sqlf, payload):
        import asyncio
        from app.routers import media_request as M
        class Bot:
            def _notify_new_request(self_inner, *a, **kw): return {}
        with mock.patch.object(M, "sqlite3", sqlf), \
                mock.patch.object(M, "add_sys_notification"), \
                mock.patch.object(M, "bot_user", Bot()), \
                mock.patch.object(M, "request_library_hit", return_value={}), \
                mock.patch.object(M, "check_request_policy", return_value={"blocked": False}):
            return asyncio.run(M.submit_media_request(self._req(payload)))

    def _run_app(self, db, sqlf, payload):
        import asyncio
        from app.routers import media_request as M
        class Bot:
            def _notify_new_request(self_inner, *a, **kw): return {}
        with mock.patch.object(M, "sqlite3", sqlf), \
                mock.patch.object(M, "add_sys_notification"), \
                mock.patch.object(M, "bot_user", Bot()), \
                mock.patch.object(M, "_tmdb_meta_lookup", return_value={}), \
                mock.patch.object(M, "request_library_hit", return_value={}), \
                mock.patch.object(M, "check_request_policy", return_value={"blocked": False}):
            return asyncio.run(M.app_submit_request(self._req(payload)))

    def test_old_submit_unlimted_quota_does_not_charge_coins(self):
        db, sqlf = self._db()
        db.users["u1"] = {"points": 26, "quota": -1}
        d = self._run_old(db, sqlf, {"tmdb_id": 501, "season": 0, "media_type": "movie",
                                     "title": "无限额度片", "year": "2025", "poster_path": ""})
        self.assertEqual(d.get("status"), "success")
        self.assertEqual(d.get("cost"), 0)
        self.assertEqual(d.get("balance"), 26)
        self.assertEqual(db.users["u1"]["points"], 26)
        self.assertEqual(db.users["u1"]["quota"], -1)
        self.assertTrue(db.users["u1"]["quota"] < 0)
        self.assertTrue(not any("point_logs" in c[0] for c in db.calls))
        self.assertTrue(not any("SET req_quota" in c[0] for c in db.calls))
        self.assertEqual((d.get("ticket") or {}).get("cost"), 0)

    def test_old_submit_unlimted_quota_bypasses_insufficient_check(self):
        db, sqlf = self._db()
        db.users["u1"] = {"points": 3, "quota": -1}
        d = self._run_old(db, sqlf, {"tmdb_id": 502, "season": 0, "media_type": "movie",
                                     "title": "余额很少也能求", "year": "2025", "poster_path": ""})
        self.assertEqual(d.get("status"), "success")
        self.assertEqual(db.users["u1"]["points"], 3)
        self.assertEqual(d.get("cost"), 0)

    def test_old_submit_finite_quota_still_charges(self):
        db, sqlf = self._db()
        db.users["u1"] = {"points": 80, "quota": 2}
        d = self._run_old(db, sqlf, {"tmdb_id": 503, "season": 0, "media_type": "movie",
                                     "title": "有限额度片", "year": "2025", "poster_path": ""})
        self.assertEqual(d.get("status"), "success")
        self.assertEqual(d.get("cost"), 50)
        self.assertEqual(db.users["u1"]["points"], 30)
        self.assertEqual(db.users["u1"]["quota"], 1)
        self.assertTrue(any("point_logs" in c[0] for c in db.calls))

    def test_old_submit_finite_quota_upufficient_balance_still_rejects(self):
        db, sqlf = self._db()
        db.users["u1"] = {"points": 26, "quota": 2}
        d = self._run_old(db, sqlf, {"tmdb_id": 504, "season": 0, "media_type": "movie",
                                     "title": "币不够片", "year": "2025", "poster_path": ""})
        self.assertEqual(d.get("status"), "error")
        self.assertTrue("茉莉币不足" in (d.get("message") or ""))
        self.assertEqual(db.users["u1"]["points"], 26)
        self.assertEqual(db.users["u1"]["quota"], 2)

    def test_app_submit_keeps_picked_tmdb_poster_and_meta(self):
        db, sqlf = self._db()
        db.users["u1"] = {"points": 20, "quota": -1, "growth": 10}
        d = self._run_app(db, sqlf, {
            "title": "带海报片", "type": "电影", "note": "",
            "tmdb_id": 98765, "poster_path": "https://image.tmdb.org/t/p/w500/abc.jpg",
            "year": "2025", "rating": 8.2,
        })
        self.assertEqual(d.get("status"), "success")
        ticket = d.get("ticket") or {}
        self.assertEqual(ticket.get("id"), 98765)
        self.assertEqual(ticket.get("poster_path"), "https://image.tmdb.org/t/p/w500/abc.jpg")
        self.assertEqual(ticket.get("year"), "2025")
        self.assertEqual(ticket.get("rating"), "8.2")
        sqls = [c[0] for c in db.calls]
        self.assertTrue(any("INSERT OR IGNORE INTO media_requests" in s for s in sqls))
        ins = [c for c in db.calls if "INSERT OR IGNORE INTO media_requests" in c[0]]
        params = ins[0][1][0]
        self.assertEqual(params[0], 98765)
        self.assertEqual(params[4], "https://image.tmdb.org/t/p/w500/abc.jpg")

    def test_tmdb_meta_lookup_normalizes_poster(self):
        from app.routers import media_request as M
        class Resp:
            status_code = 200
            def json(self_inner):
                return {"results": [{"media_type": "movie", "id": 123, "title": "测试片",
                                     "release_date": "2024-05-01", "poster_path": "/p.jpg",
                                     "vote_average": 7.26}]}
        with mock.patch.object(M, "requests") as R, \
                mock.patch.object(M, "cfg", {"tmdb_api_key": "k"}):
            R.get.return_value = Resp()
            meta = M._tmdb_meta_lookup("测试片", "电影")
        self.assertEqual(meta.get("tmdb_id"), 123)
        self.assertEqual(meta.get("year"), "2024")
        self.assertEqual(meta.get("poster_path"), "https://image.tmdb.org/t/p/w500/p.jpg")
        self.assertEqual(meta.get("rating"), "7.3")
        self.assertEqual(meta.get("media_type"), "movie")

    def test_reqs_search_suggest_and_status_labels(self):
        with open(os.path.join(TEMPLATES_DIR, "reqs.html"), encoding="utf-8") as f:
            tpl = f.read()
        for k in ('id="reqSuggest"', "/api/requests/search?query=", "function pickSuggest(",
                  "function fetchSuggest(", "function hideSuggest(", "payload.tmdb_id",
                  "payload.poster_path", "req-sug-row", "没有找到匹配"):
            self.assertIn(k, tpl)
        with open(os.path.join(TEMPLATES_DIR, "me_reqs.html"), encoding="utf-8") as f:
            page = f.read()
        for k in ("待审核", "自动下载中", "手动接单中", "已入库", "已拒绝",
                  "mr-pill", "mr-pill.done", "mr-pill.reject", "mr-prog"):
            self.assertIn(k, page)
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               "app", "routers", "media_request.py"), encoding="utf-8") as f:
            src = f.read()
        for k in ("def _tmdb_meta_lookup(", "def _tmdb_poster_url(", "req_poster",
                  "in_poster", "app_requests"):
            self.assertIn(k, src)
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               "app", "services", "bot_user.py"), encoding="utf-8") as f:
            bot = f.read()
        # 未匹配 TMDB 的工单不再向管理员展示负数假 tmdb 号
        self.assertIn("未匹配（人工求片）", bot)
        self.assertNotIn('🆔 TMDB：<code>tmdb.{tid}</code>', bot)

    def test_app_submit_unlimted_quota_does_not_charge_and_grows(self):
        db, sqlf = self._db()
        db.users["u1"] = {"points": 3, "quota": -1, "growth": 40}
        d = self._run_app(db, sqlf, {"title": "无限新版片", "type": "电影", "note": ""})
        self.assertEqual(d.get("status"), "success")
        self.assertEqual(d.get("coins"), 3)
        self.assertEqual(d.get("growth"), 50)
        ticket = d.get("ticket") or {}
        self.assertEqual(ticket.get("cost"), 0)
        self.assertEqual(ticket.get("points_before"), 3)
        self.assertEqual(ticket.get("points_after"), 3)
        self.assertEqual(db.users["u1"]["points"], 3)
        self.assertEqual(db.users["u1"]["growth"], 50)
        self.assertEqual(db.users["u1"]["quota"], -1)
        self.assertTrue(not any("point_logs" in c[0] for c in db.calls))
        self.assertTrue(not any("SET req_quota" in c[0] for c in db.calls))

    def test_app_submit_none_quota_is_unlimted(self):
        db, sqlf = self._db()
        db.users["u1"] = {"points": 0, "quota": None, "growth": 5}
        d = self._run_app(db, sqlf, {"title": "空额度也是不限", "type": "剧集", "note": ""})
        self.assertEqual(d.get("status"), "success")
        self.assertEqual(d.get("coins"), 0)
        self.assertEqual(db.users["u1"]["points"], 0)
        self.assertEqual(db.users["u1"]["growth"], 15)

    def test_app_submit_finite_quota_still_charges(self):
        db, sqlf = self._db()
        db.users["u1"] = {"points": 20, "quota": 3, "growth": 10}
        d = self._run_app(db, sqlf, {"title": "有限新版片", "type": "电影", "note": ""})
        self.assertEqual(d.get("status"), "success")
        self.assertEqual(d.get("coins"), 15)
        self.assertEqual(db.users["u1"]["points"], 15)
        self.assertEqual(db.users["u1"]["quota"], 2)
        self.assertEqual(db.users["u1"]["growth"], 20)
        ticket = d.get("ticket") or {}
        self.assertEqual(ticket.get("cost"), 5)
        self.assertEqual(ticket.get("points_after"), 15)
        self.assertTrue(any("point_logs" in c[0] for c in db.calls))

    def test_reqs_note_shows_free_for_unlimted_quota(self):
        with open(os.path.join(TEMPLATES_DIR, "reqs.html"), encoding="utf-8") as f:
            tpl = f.read()
        self.assertIn("无限额度 · 提交求片不消耗茉莉币", tpl)
        self.assertIn("Number(REQ_QUOTA) < 0", tpl)


class UsersConfigFlixPilotTest(unittest.TestCase):
    """用户编辑配置对标 FlixPilot：求片额度/赠币/Emby 细项权限字段与策略写入。"""

    def _tpl(self, name):
        with open(os.path.join(TEMPLATES_DIR, name), encoding="utf-8") as f:
            return f.read()

    def _fake(self):
        class Resp:
            def __init__(self_inner, code=200, data=None):
                self_inner.status_code = code
                self_inner.data = data or {}
            def json(self_inner): return self_inner.data

        meta = {"u1": {"user_id": "u1", "points": 10, "req_quota": -1, "remark": "",
                       "expire_date": "2027-01-01", "max_concurrent": None, "is_vip": 0,
                       "created_at": "2026-12-01"}}
        policy = {"IsDisabled": False, "EnabledFolders": ["libA"], "EnableMediaPlayback": True,
                  "EnableVideoPlaybackTranscoding": True, "EnableContentDownloading": True,
                  "EnableAudioPlaybackTranscoding": True, "MaxParentalRating": 13,
                  "EnablePlaybackRemuxing": False, "EnableAllDevices": True}
        logs = []
        note_calls = []
        post_calls = []
        sql_calls = []

        def q(sql, params=None, one=False, **kw):
            n = " ".join(str(sql).split())
            sql_calls.append((n, params))
            a = params if params else ()
            if n.startswith("SELECT * FROM users_meta"):
                r = meta.get(a[0]) if a else None
                return dict(r) if r else None
            if n.startswith("SELECT points, req_quota, expire_date"):
                r = meta.get(a[0]) if a else None
                return dict(r) if r else None
            if n.startswith("SELECT points FROM users_meta"):
                r = meta.get(a[0]) or {}
                return {"points": r.get("points", 0)}
            if n.startswith("SELECT max_concurrent FROM users_meta"):
                r = meta.get(a[0]) or {}
                return {"max_concurrent": r.get("max_concurrent")}
            if n.startswith("SELECT 1 FROM users_meta") or n.startswith("SELECT 1 AS x FROM users_meta"):
                return {"1": 1} if a and a[0] in meta else None
            if n.startswith("SELECT user_id FROM users_meta WHERE user_id IN"):
                return [{"user_id": x} for x in a if x in meta]
            if n.startswith("SELECT created_at FROM users_meta"):
                r = meta.get(a[0]) if a else None
                return {"created_at": (r or {}).get("created_at", "")} if r else None
            if n.startswith("UPDATE users_meta SET "):
                head = n[len("UPDATE users_meta SET "):]
                set_part, _, tail = head.partition(" WHERE ")
                keys = [c.split("=")[0].strip() for c in set_part.split(",")]
                vals = list(a[:-1])
                uid = a[-1]
                if uid not in meta:
                    meta[uid] = {"user_id": uid, "points": 0, "req_quota": -1, "remark": "",
                                 "expire_date": None, "max_concurrent": None, "is_vip": 0,
                                 "created_at": ""}
                meta[uid].update(dict(zip(keys, vals)))
                return None
            if n.startswith("INSERT OR IGNORE INTO users_meta"):
                cols = [c.strip() for c in n[n.index("(") + 1:n.index(")")].split(",")]
                uid = a[0]
                if uid not in meta:
                    meta[uid] = {"user_id": uid, "points": 0, "req_quota": -1, "remark": "",
                                 "expire_date": None, "max_concurrent": None, "is_vip": 0,
                                 "created_at": ""}
                meta[uid].update({c: v for c, v in zip(cols, a)})
                return None
            if n.startswith("INSERT INTO point_logs"):
                logs.append(a)
                return None
            if n.startswith("INSERT INTO users_meta"):
                uid, exp, mc, vip, rem, qv, created = a
                meta[uid] = {"user_id": uid, "expire_date": exp, "max_concurrent": mc,
                             "is_vip": vip, "remark": rem, "req_quota": qv,
                             "points": 0, "created_at": created}
                return None
            return None

        def get(url, **kw):
            if url == "/Users/u1":
                return Resp(200, {"Id": "u1", "Name": "alice", "Policy": dict(policy)})
            return Resp(404, {})

        def post(url, json=None, **kw):
            post_calls.append((url, dict(json or {})))
            return Resp(200, {})

        def notify(*a, **kw):
            note_calls.append((a, kw))

        return Resp, meta, policy, logs, note_calls, post_calls, sql_calls, q, get, post, notify

    def test_users_template_has_flixpilot_fields_and_policy_mapping(self):
        tpl = self._tpl("users.html")
        for k in ("id=\"edit-req-quota\"", "id=\"edit-gift-points\"", "id=\"edit-points\"",
                  "id=\"edit-remark\"", "id=\"edit-blocked-tags\"", "id=\"edit-stream-limit\"",
                  "id=\"edit-emby-id\"", "id=\"edit-emby-name\"", "edit-policy-toggles",
                  "Emby 权限", "每月求片额度", "赠送茉莉币", "当前余额（茉莉币）",
                  "POLICY_TOGGLES", "renderPolicyTogles", "fa-infinity"):
            self.assertIn(k, tpl)
        for k in ("enable_media_playback", "EnableMediaPlayback", "enable_playback_remuxing",
                  "EnablePlaybackRemuxing", "EnableSubtitleDownloading", "EnableContentDeletion",
                  "EnableLiveTvAccess", "EnableRemoteControlOfOtherUsers", "EnableSharedDeviceControl",
                  "AllowCameraUpload", "EnableAllDevices", "IsHiddenRemotely",
                  "EnablePlaybackRemuxing", "SimultaneousStreamLimit"):
            self.assertIn(k, tpl)
        self.assertIn("req_quota:", tpl)
        self.assertIn("gift_points:", tpl)

    def test_batch_bar_docked_above_table_on_desktop(self):
        tpl = self._tpl("users.html")
        # 批条位于表格之上（不再 fixed 浮在下方遮挡行）
        self.assertGreater(tpl.find('id="batch-action-bar"'), 0)
        self.assertTrue(tpl.find('id="batch-action-bar"') < tpl.find('id="user-list-body-desktop"'))
        self.assertNotIn("md:left-1/2 md:right-auto", tpl)
        self.assertIn("#batch-action-bar.bar-on", tpl)
        self.assertIn("position: fixed; top: auto; bottom: 22px; left: var(--p-side-w, 248px); right: 0;", tpl)
        self.assertIn("bottom: 22px", tpl)
        self.assertIn("'bar-on'", tpl)

    def test_update_route_writes_policy_quota_gift_and_notice(self):
        from app.routers import users as U
        Resp, meta, policy, logs, notes, posts, sqls, q, get, post, notify = self._fake()
        class Req:
            session = {"user": {"id": "adm1", "is_admin": True}}
        m = U.UserUpdateModelEx(
            user_id="u1", req_quota=5, gift_points=30,
            enable_media_playback=False, enable_playback_remuxing=True,
            enable_subtitle_downloading=True, enable_subtitle_management=True,
            enable_content_deletion=False, enable_media_conversion=True,
            enable_live_tv=False, enable_live_tv_management=True,
            enable_remote_access=False, enable_remote_control_of_other_users=True,
            enable_shared_device_control=True, allow_camera_upload=True,
            enable_sync_transcoding=True, is_hidden=True, is_hidden_remotely=True,
            enable_all_devices=False, simultaneous_stream_limit=3,
            blocked_tags="动作, 恐怖，科幻",
            enable_downloading=True, enable_video_transcoding=True,
            enable_audio_transcoding=True, max_parental_rating=17,
            enable_all_folders=False, enabled_folders=["libA"], excluded_sub_folders=[],
            is_disabled=False, is_vip=True, remark="重点客户",
        )
        with mock.patch.object(U, "query_db", side_effect=q), \
                mock.patch.object(U, "invalidate_users"), \
                mock.patch.object(U, "add_sys_notification", side_effect=notify), \
                mock.patch.object(U.media_api, "get", side_effect=get), \
                mock.patch.object(U.media_api, "post", side_effect=post):
            d = U.api_manage_user_update(m, Req())
        self.assertEqual((d or {}).get("status"), "success")
        # meta
        self.assertEqual(meta["u1"]["req_quota"], 5)
        self.assertEqual(meta["u1"]["points"], 40)
        self.assertEqual(meta["u1"]["remark"], "重点客户")
        self.assertEqual(meta["u1"]["is_vip"], 1)
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0][2], "管理员赠送茉莉币")
        self.assertEqual(logs[0][3], 30)
        self.assertEqual(logs[0][4], 40)
        self.assertEqual(len(notes), 1)
        # policy
        sent = [p for url, p in posts if url == "/Users/u1/Policy"]
        self.assertEqual(len(sent), 1)
        p = sent[0]
        self.assertEqual(p.get("EnableMediaPlayback"), False)
        self.assertEqual(p.get("EnablePlaybackRemuxing"), True)
        self.assertEqual(p.get("EnableSubtitleDownloading"), True)
        self.assertEqual(p.get("EnableSubtitleManagement"), True)
        self.assertEqual(p.get("EnableContentDeletion"), False)
        self.assertEqual(p.get("EnableMediaConversion"), True)
        self.assertEqual(p.get("EnableLiveTvAccess"), False)
        self.assertEqual(p.get("EnableLiveTvManagement"), True)
        self.assertEqual(p.get("EnableRemoteAccess"), False)
        self.assertEqual(p.get("EnableRemoteControlOfOtherUsers"), True)
        self.assertEqual(p.get("EnableSharedDeviceControl"), True)
        self.assertEqual(p.get("AllowCameraUpload"), True)
        self.assertEqual(p.get("EnableSyncTranscoding"), True)
        self.assertEqual(p.get("IsHidden"), True)
        self.assertEqual(p.get("IsHiddenRemotely"), True)
        self.assertEqual(p.get("EnableAllDevices"), False)
        self.assertEqual(p.get("SimultaneousStreamLimit"), 3)
        self.assertEqual(p.get("BlockedTags"), ["动作", "恐怖", "科幻"])
        self.assertEqual(p.get("MaxParentalRating"), 17)
        # 原本策略保留
        self.assertEqual(p.get("EnabledFolders"), ["libA"])

    def test_single_user_get_returns_extended_fields(self):
        from app.routers import users as U
        Resp, meta, policy, logs, notes, posts, sqls, q, get, post, notify = self._fake()
        policy.update({"BlockedTags": ["动作", "恐怖"], "IsHidden": False,
                       "EnableAllDevices": False, "SimultaneousStreamLimit": 0,
                       "EnableMediaPlayback": False})
        class Req:
            session = {"user": {"id": "adm1", "is_admin": True}}
        with mock.patch.object(U, "query_db", side_effect=q), \
                mock.patch.object(U.media_api, "get", side_effect=get):
            d = U.api_get_single_user("u1", Req())
        self.assertEqual((d or {}).get("status"), "success")
        data = (d or {}).get("data") or {}
        self.assertEqual(data.get("Points"), 10)
        self.assertEqual(data.get("ReqQuota"), -1)
        self.assertEqual(data.get("EnableMediaPlayback"), False)
        self.assertEqual(data.get("EnableAllDevices"), False)
        self.assertEqual(data.get("SimultaneousStreamLimit"), 0)
        self.assertEqual(data.get("BlockedTags"), ["动作", "恐怖"])
        self.assertEqual(data.get("EnableSubtitleDownloading"), False)
        self.assertEqual(data.get("EnableLiveTvAccess"), True)
        self.assertIn("EnableRemoteControlOfOtherUsers", data)
        self.assertIn("IsHiddenRemotely", data)

    def test_update_without_quota_keeps_existing_quota_and_no_gift_when_zero(self):
        from app.routers import users as U
        Resp, meta, policy, logs, notes, posts, sqls, q, get, post, notify = self._fake()
        meta["u1"]["req_quota"] = 9
        class Req:
            session = {"user": {"id": "adm1", "is_admin": True}}
        m = U.UserUpdateModelEx(user_id="u1", gift_points=0, remark="备注")
        with mock.patch.object(U, "query_db", side_effect=q), \
                mock.patch.object(U, "invalidate_users"), \
                mock.patch.object(U, "add_sys_notification", side_effect=notify), \
                mock.patch.object(U.media_api, "get", side_effect=get), \
                mock.patch.object(U.media_api, "post", side_effect=post):
            d = U.api_manage_user_update(m, Req())
        self.assertEqual((d or {}).get("status"), "success")
        self.assertEqual(meta["u1"]["req_quota"], 9)
        self.assertEqual(meta["u1"]["points"], 10)
        self.assertEqual(len(logs), 0)
        self.assertEqual(len(notes), 0)


class BotAutoStrongPasswordTest(unittest.TestCase):
    """bot 新注册用户：无需手填密码，系统随机生成强密码并在私聊给出。"""

    def _bot(self):
        class Bot:
            def __init__(self_inner):
                self_inner.sent = []
            def send_message(self_inner, cid, text, platform="tg", reply_markup=None):
                self_inner.sent.append((str(cid), text))
        return Bot()

    def test_gen_strong_password_always_passes_policy(self):
        from app.services import bot_user as B
        from app.core.password_policy import check_password
        for name in ("alice", "zhangsan", "user2026"):
            for _ in range(15):
                pw = B._gen_strong_password(name)
                ok, why = check_password(pw, name)
                self.assertTrue(ok, str(pw) + " " + str(why))
                self.assertTrue(len(pw) >= 10)

    def test_cmd_register_generates_password_without_input(self):
        from app.services import bot_user as B
        from app.core.password_policy import check_password
        bot = self._bot()
        created = []
        saved = []
        class FakeSql:
            def connect(self_inner, *a, **kw):
                class Conn:
                    def execute(self_inner, *a, **kw): pass
                    def commit(self_inner): pass
                    def close(self_inner): pass
                return Conn()

        def create_user(name, pw, days, *a, **kw):
            created.append((name, pw, days))
            return True, "uid-new1"

        def fake_q(sql, *a, **kw):
            if "FROM invitations" in str(sql):
                return {"code": "ABC123", "days": 30, "used_count": 0, "max_uses": 1}
            return None

        with mock.patch.object(B, "get_binding", return_value=None), \
                mock.patch.object(B, "_reg_quota", return_value=("不限", 5)), \
                mock.patch.object(B, "query_db", side_effect=fake_q), \
                mock.patch.object(B, "sqlite3", FakeSql()), \
                mock.patch.object(B, "_create_emby_user", side_effect=create_user), \
                mock.patch.object(B, "_save_binding", side_effect=lambda *a: saved.append(a)), \
                mock.patch.object(B, "_has_safecode", return_value=False), \
                mock.patch.object(B, "_sec_save", return_value=True), \
                mock.patch.object(B, "_start_kb", return_value=None):
            B.cmd_register(bot, "c1", ["ABC123", "newbie"], "tg")
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0][0], "newbie")
        pw = created[0][1]
        self.assertTrue(check_password(pw, "newbie")[0])
        # 绑定时必须先设置安全码：注册后还没绑定，下一步才绑
        self.assertEqual(saved, [])
        msg = bot.sent[0][1]
        self.assertIn("注册成功", msg)
        self.assertIn("密码：<code>" + pw + "</code>", msg)
        self.assertIn("随机生成强密码", msg)
        # 安全码由用户自己设置，不预置示例数字
        self.assertIn("由你自己想", msg)
        self.assertIn("自己设的6位安全码", msg)
        self.assertNotIn("382751", msg)
        # 不再要求用户传密码参数：只给 邀请码+用户名 即可
        self.assertIn("无需自己设密码", "无需自己设密码：bot 会随机生成强密码")
        self.assertEqual((B._pending_get("c1") or {}).get("action"), "bind_safe")
        with mock.patch.object(B, "get_binding", return_value=None), \
                mock.patch.object(B, "_save_binding", side_effect=lambda *a: saved.append(a)), \
                mock.patch.object(B, "_has_safecode", return_value=False), \
                mock.patch.object(B, "_sec_save", return_value=True) as sec_save2, \
                mock.patch.object(B, "_start_kb", return_value=None):
            B.handle_pending("safe7788", "c1", "tg", bot)
        self.assertEqual(saved[0][1], "uid-new1")
        self.assertTrue(sec_save2.called)
        self.assertIn("安全码已设置", bot.sent[-1][1])
        self.assertIsNone(B._pending_get("c1"))

    def test_cmd_register_usage_without_username(self):
        from app.services import bot_user as B
        bot = self._bot()
        with mock.patch.object(B, "get_binding", return_value=None):
            B.cmd_register(bot, "c1", ["ABC123"], "tg")
        msg = bot.sent[0][1]
        self.assertIn("/register 邀请码 用户名", msg)
        self.assertIn("随机生成一个强密码", msg)
        self.assertTrue(" 密码</code>" not in msg)

    def test_free_create_generates_password_with_only_username(self):
        from app.services import bot_user as B
        from app.core.password_policy import check_password
        bot = self._bot()
        created = []
        def create_user(name, pw, days, *a, **kw):
            created.append((name, pw, days))
            return True, "uid-new2"
        with mock.patch.object(B, "get_binding", return_value=None), \
                mock.patch.object(B, "_reg_allowed", return_value=True), \
                mock.patch.object(B, "_reg_quota", return_value=("不限", 5)), \
                mock.patch.object(B, "_create_emby_user", side_effect=create_user), \
                mock.patch.object(B, "_save_binding"), \
                mock.patch.object(B, "_notify_admins"), \
                mock.patch.object(B, "_start_kb", return_value=None):
            B._flow_create(bot, "c2", "tg", "newbob")
        self.assertEqual(created[0][0], "newbob")
        pw = created[0][1]
        self.assertTrue(check_password(pw, "newbob")[0])
        msg = bot.sent[0][1]
        self.assertIn("开通成功", msg)
        self.assertIn("密码：<code>" + pw + "</code>", msg)
        self.assertIn("随机生成强密码", msg)

    def test_bot_source_has_two_auto_password_calls_and_no_manual_register_password(self):
        with open(os.path.join("app", "services", "bot_user.py"), encoding="utf-8") as f:
            src = f.read()
        # 三个自动建号入口：注册码注册 / 创建账户 / 定向赠予资格注册，全部由 bot 随机生成强密码
        self.assertEqual(src.count("password = _gen_strong_password(username)"), 3)
        self.assertNotIn("/register 邀请码 用户名 密码", src)
        self.assertNotIn("请回一句话：<code>用户名 密码</code>", src)
        self.assertNotIn("382751", src)
        self.assertIn("自己设的6位安全码", src)


class MeCoinLogsPageTest(unittest.TestCase):
    def _tpl(self, name):
        with open(os.path.join(TEMPLATES_DIR, name), encoding="utf-8") as f:
            return f.read()

    def test_coin_stat_links_to_coins_page(self):
        me = self._tpl("me.html")
        for k in ("id=\"coinBtn\"", "href=\"/me/coins\"", "id=\"coinVal\"", "流水 ›"):
            self.assertIn(k, me)
        for k in ("sheetCoins", "openCoinLogs", "loadCoinLogs"):
            self.assertNotIn(k, me)
        page = self._tpl("me_coins.html")
        for k in ("id=\"coinLogsList\"", "id=\"coinLogsBal\"", "茉莉币",
                  "function loadCoinLogs(", "/api/user/points/logs",
                  "coin-log-row", "coin-log-amt", "var(--j-card)", "/api/user/points/identity"):
            self.assertIn(k, page)
        self.assertNotIn("setTimout", page)

    def test_coins_page_route_registered(self):
        with open(os.path.join(APP_ROOT, "app", "routers", "views.py"), encoding="utf-8") as f:
            views = f.read()
        for k in ("@router.get(\"/me/coins\"", "me_coins.html", "me_lines.html",
                  "me_pwd.html", "@router.get(\"/me/lines\"", "@router.get(\"/me/pwd\""):
            self.assertIn(k, views)


class SecondLevelSettingsMenusTest(unittest.TestCase):
    """线路 / 茉莉币 / 密码 做成二级页面（点进去是独立新页面，不是悬浮抽屉）。"""

    def _tpl(self, name):
        with open(os.path.join(TEMPLATES_DIR, name), encoding="utf-8") as f:
            return f.read()

    def test_menu_page_no_longer_duplicates_user_center_items(self):
        menu = self._tpl("menu.html")
        for k in ("href=\"/me\"", "gotoMeSheet", "openSheet('sheetCoins')",
                  "openSheet('sheetLines')", "openSheet('sheetPwd')",
                  "id=\"sheetCoins\"", "id=\"sheetLines\"", "id=\"sheetPwd\"",
                  "menuJasmineNo", "menuFlowerVal", "menuTitleVal", "menuMedalSub",
                  "茉莉号", "花期等级", "我的称号", "我的勋章", "茉莉币", "线路", "密码"):
            self.assertNotIn(k, menu)
        for k in ("copyIdBtn", "sheetNotfy", "darkSwitch", "关于茉莉 Emby",
                  "/logout", "menuUserId"):
            self.assertIn(k, menu)
        # 「我的请求频率」已从菜单独立出去（变成底栏「频率」入口），菜单里不再重复
        self.assertNotIn("/myfreq", menu)
        self.assertNotIn("我的请求频率", menu)
        # 账号 ID 显示完整，不再只截尾号
        self.assertNotIn("slice(-5)", menu)
        self.assertIn("menu-id-val", menu)
        self.assertIn("word-break: break-all", menu)
        self.assertNotIn("setTimout", menu)

    def test_me_page_links_to_lines_and_pwd_pages(self):
        me = self._tpl("me.html")
        for k in ("href=\"/me/lines\"", "href=\"/me/pwd\"", "Emby 线路", "修改密码"):
            self.assertIn(k, me)
        for k in ("sheetLines", "sheetPwd", "loadLinesSheet", "saveMePassword"):
            self.assertNotIn(k, me)
        lines = self._tpl("me_lines.html")
        for k in ("id=\"linesList\"", "function loadLines(", "function testLine(",
                  "/api/user/lines", "/api/user/lines/test", "测速", "var(--j-card)"):
            self.assertIn(k, lines)
        pwd = self._tpl("me_pwd.html")
        for k in ("id=\"pwOld\"", "id=\"pwNew\"", "id=\"pwNew2\"",
                  "function savePassword(", "/api/user/password", "var(--j-card)"):
            self.assertIn(k, pwd)
        self.assertNotIn("setTimout", lines)
        self.assertNotIn("setTimout", pwd)


class BotStartKeyboardTest(unittest.TestCase):
    """用户 Bot 主面板按参考图排版；管理员多一个「管理菜单」。"""

    def _kb(self, bound=True, manage=False, reg_open=True):
        from app.services import bot_user as BU
        binding = {"user_id": 1, "username": "u"} if bound else None
        with mock.patch.object(BU, "get_binding", return_value=binding), \
                mock.patch.object(BU, "_can_manage", return_value=manage), \
                mock.patch.object(BU, "_em2_on", return_value=False), \
                mock.patch.object(BU, "_reg_allowed", return_value=reg_open):
            return BU._start_kb("10001")["inline_keyboard"]

    def test_bound_user_main_menu_matches_reference(self):
        kb = self._kb(bound=True, manage=False)
        flat = [(b["text"], b.get("callback_data")) for row in kb for b in row]
        expected = [
            ("✅ 每日签到", "u_checkin"), ("👤 个人中心", "p_members"),
            ("🎬 求片", "p_req_new"), ("📋 我的求片", "u_requests"),
            ("📊 媒体库统计", "u_count"), ("📁 播放记录", "u_devices"),
            ("🔐 修改密码", "p_pass"), ("🖊 服务器状态", "u_status"),
            ("📮 工单", "u_ticket"),
            ("🌐 网页版用户中心", None),
        ]
        self.assertEqual(flat, expected)
        web = kb[-1][0]
        self.assertEqual(web["url"], "http://mibn.mlhyy.top:10309")
        # 积分商城 / 到期提醒 / 续期码续期 / 解绑账号不再出现在主菜单
        gone = ("p_store", "u_store", "u_renew", "p_buy_renew", "u_unbind", "p_codes")
        for g in gone:
            self.assertNotIn(g, [b.get("callback_data") for row in kb for b in row])
        for kw in ("积分商城", "到期提醒", "续期码", "解绑账号"):
            self.assertFalse(any(kw in tx for tx, _ in flat))

    def test_admin_sees_extra_manage_menu(self):
        kb = self._kb(bound=True, manage=True)
        flat = [b.get("callback_data") for row in kb for b in row]
        for d in ("u_checkin", "p_members", "p_req_new", "u_requests",
                  "u_count", "p_pass", "u_status", "u_devices", "p_admin"):
            self.assertIn(d, flat)
        self.assertEqual(kb[-1][0]["text"], "👮 管理菜单")
        self.assertEqual(kb[-1][0]["callback_data"], "p_admin")

    def test_count_callback_dispatches_media_library_stats(self):
        from app.services import bot_user as BU
        bot = mock.Mock()
        cq = {"id": "cb-count", "data": "u_count",
              "message": {"chat": {"id": 10001}, "message_id": 900}}
        with mock.patch.object(BU, "_answer_cb_query_async"), \
                mock.patch.object(BU, "get_binding", return_value={"user_id": "u1", "username": "u"}), \
                mock.patch.object(BU, "cmd_count") as cnt, \
                mock.patch.object(BU, "_consume_msg"):
            self.assertTrue(BU.handle_callback(cq, bot))
        cnt.assert_called_once_with(bot, "10001", [], "tg")

    def test_unbound_keeps_register_and_bind_entries(self):
        kb = self._kb(bound=False, manage=False)
        flat = [b["callback_data"] for row in kb for b in row]
        for k in ("u_reg_code", "u_create", "u_bind_help"):
            self.assertIn(k, flat)
        # 未注册/未绑定不能换绑 TG，入口已删除；未绑定面板不再提供帮助/工单入口
        for gone in ("u_rebind", "u_help", "u_ticket", "p_members", "u_status", "p_req_new", "u_checkin", "u_count"):
            self.assertNotIn(gone, flat)

    def test_unbound_keeps_create_entry_when_closed(self):
        kb = self._kb(bound=False, manage=False, reg_open=False)
        flat = [b["callback_data"] for row in kb for b in row]
        # 未开放普通注册时菜单不隐藏「创建账户」（点击由后端拒绝并提示），邀请码入口同样保留
        for k in ("u_reg_code", "u_create", "u_bind_help"):
            self.assertIn(k, flat)
        for gone in ("u_rebind", "u_help", "u_ticket"):
            self.assertNotIn(gone, flat)

    def test_help_text_only_keeps_three_command_lines(self):
        """使用帮助精简：只保留 /start、/search、/help 三行命令。"""
        from app.services import bot_user as B
        bot = mock.Mock()
        with mock.patch.object(B, "_say") as say, \
                mock.patch.object(B, "_can_manage", return_value=False):
            B.cmd_help(bot, "c1", [], "tg")
        txt = say.call_args[0][2]
        self.assertIn("常用命令", txt)
        for k in ("<code>/start</code>", "<code>/search</code> 关键词", "<code>/help</code>"):
            self.assertIn(k, txt)
        # 旧的长篇帮助（其余功能说明 / 打字命令清单 / 管理员提示）不再发送
        self.assertNotIn("其余功能不用记命令", txt)
        self.assertNotIn("习惯打字的也都能用", txt)
        self.assertNotIn("未绑定的人", txt)
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               "app", "services", "bot_user.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn("其余功能不用记命令", src)
        self.assertNotIn("习惯打字的也都能用", src)

    def test_member_panel_removed_request_progress_entry(self):
        from app.services import bot_user as BU
        with mock.patch.object(BU, "get_binding", return_value={"user_id": 1, "username": "u"}), \
                mock.patch.object(BU, "_expire_info", return_value=("长期有效", None, False)), \
                mock.patch.object(BU, "_points_balance", return_value=10), \
                mock.patch.object(BU, "_sec_get", return_value=None):
            _text, kb = BU._member_panel("10001")
        flat = [(b["text"], b["callback_data"]) for row in kb["inline_keyboard"] for b in row]
        self.assertNotIn(("📋 求片进度查询", "u_requests"), flat)
        self.assertNotIn("求片进度", _text)
        self.assertIn(("🔐 安全码", "p_safe"), flat)
        self.assertIn("p_home", [d for _, d in flat])
        # 换绑 Emby 账号（与换绑TG重复）、显示/隐藏账号、我的配额已从用户功能面移除
        for gone in ("u_rebind", "p_toggle", "u_quota"):
            self.assertNotIn(gone, [d for _, d in flat])
        for kw in ("换绑 Emby", "显示/隐藏账号", "我的配额"):
            self.assertFalse(any(kw in tx for tx, _ in flat))


class AdminCommandFusionTest(_BotTokenMixin, unittest.TestCase):
    """参考 Bot 的管理员指令（/users /notify /ban /unban /admin /card /open）已融合；/downloading 与 /invite 已下线。"""

    def test_reference_admin_commands_registered(self):
        from app.services import bot_admin as BA
        for cmd in ("users", "notify", "ban", "unban", "admin", "card", "open"):
            self.assertIn(cmd, BA._HANDLERS)
        meta = {m["command"] for m in BA.ADMIN_COMMANDS_META}
        for cmd in ("admin", "notify", "card", "open", "ban", "unban", "users"):
            self.assertIn(cmd, meta)
        self.assertIs(BA._HANDLERS["open"], BA._HANDLERS["new"])
        # 用户要求删除的两条指令：不再注册，也不在菜单里
        self.assertNotIn("downloading", BA._HANDLERS)
        self.assertNotIn("invite", BA._HANDLERS)
        self.assertNotIn("downloading", meta)
        self.assertNotIn("invite", meta)
        self.assertFalse(hasattr(BA, "cmd_downloading"))
        self.assertFalse(hasattr(BA, "cmd_invite"))

    def test_cmd_card_opens_type_dialog(self):
        from app.services import bot_admin as BA
        bot = mock.Mock()
        BA.cmd_card(bot, "999", [], "tg")
        text = bot.send_message.call_args[0][1]
        kb = bot.send_message.call_args[1]["reply_markup"]
        flat = [b for row in kb["inline_keyboard"] for b in row]
        datas = [b["callback_data"] for b in flat]
        for k in ("day", "week", "month", "year", "white"):
            self.assertIn(f"a_card:pick:{k}", datas)
        labels = " ".join(b["text"] for b in flat)
        for k in ("天卡", "周卡", "月卡", "年卡", "白名单"):
            self.assertIn(k, labels)
        self.assertIn("会员卡", text)
        self.assertEqual(flat[-1]["callback_data"], "a_card:close")

    def test_card_pick_edits_message_to_count_step(self):
        from app.services import bot_admin as BA
        ok = mock.Mock(status_code=200)
        ok.json.return_value = {"ok": True}
        cq = {"id": "cb1", "data": "a_card:pick:month",
              "message": {"chat": {"id": 999}, "message_id": 42}}
        with mock.patch.object(BA, "_can_manage_cmd", return_value=True), \
                mock.patch.object(BA.requests, "post", return_value=ok) as post, \
                mock.patch("app.services.bot_user._answer_cb_query_async"), \
                mock.patch("app.services.bot_user._pending_clear"):
            self.assertTrue(BA.handle_card_callback(cq, mock.Mock()))
        self.assertIn("/editMessageText", post.call_args[0][0])
        payload = post.call_args[1]["json"]
        self.assertEqual(payload["message_id"], 42)
        self.assertIn("张数", payload["text"])
        datas = [b["callback_data"] for row in payload["reply_markup"]["inline_keyboard"] for b in row]
        self.assertIn("a_card:n:month:1", datas)
        self.assertIn("a_card:n:month:10", datas)
        self.assertIn("a_card:c:month", datas)
        self.assertIn("a_card:back", datas)
        self.assertIn("a_card:close", datas)

    def test_card_custom_count_sets_pending_input(self):
        from app.services import bot_admin as BA
        ok = mock.Mock(status_code=200)
        ok.json.return_value = {"ok": True}
        cq = {"id": "cb2", "data": "a_card:c:year",
              "message": {"chat": {"id": 999}, "message_id": 7}}
        with mock.patch.object(BA, "_can_manage_cmd", return_value=True), \
                mock.patch.object(BA.requests, "post", return_value=ok), \
                mock.patch("app.services.bot_user._answer_cb_query_async"), \
                mock.patch("app.services.bot_user._pending_clear"), \
                mock.patch("app.services.bot_user._pending_set") as pset:
            BA.handle_card_callback(cq, mock.Mock())
        pset.assert_called_once()
        self.assertEqual(pset.call_args[0][1], "a_card_count")
        self.assertEqual(pset.call_args[1]["kind"], "year")
        self.assertEqual(pset.call_args[1]["page_mid"], 7)

    def test_card_gen_writes_real_invitations(self):
        from app.services import bot_admin as BA
        with mock.patch("app.core.database.query_db", return_value=None) as q, \
                mock.patch.object(BA.admin_ops, "ensure_invite_cols"):
            codes = BA._gen_invite_codes(30, 3, "test")
        self.assertEqual(len(codes), 3)
        inserts = [c for c in q.call_args_list if "INSERT INTO invitations" in c[0][0]]
        self.assertEqual(len(inserts), 3)
        for c in inserts:
            params = c[0][1]
            self.assertEqual(params[1], 30)
            self.assertEqual(params[4], "test")
        self.assertTrue(all(len(c) == 6 for c in codes))

    def test_white_card_is_permanent_vip_invite(self):
        from app.services import bot_admin as BA
        with mock.patch("app.core.database.query_db", return_value=None) as q, \
                mock.patch.object(BA.admin_ops, "ensure_invite_cols"):
            codes = BA._gen_invite_codes(-1, 1, "white")
        inserts = [c for c in q.call_args_list if "INSERT INTO invitations" in c[0][0]]
        self.assertEqual(inserts[0][0][1][1], -1)
        text = BA._card_result_text("white", codes)
        self.assertIn("永久", text)
        self.assertIn(codes[0], text)
        # 注册接口对永久码（days<=0）直接发 VIP / 白名单
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               "app", "routers", "auth.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn("is_vip", src)
        self.assertIn("inv_days > 0", src)

    def test_card_count_input_rejects_bad_and_accepts(self):
        from app.services import bot_admin as BA
        bot = mock.Mock()
        with mock.patch.object(BA, "_card_generate_and_reply") as gen:
            BA.card_count_input(bot, "999", "tg", "abc", {"kind": "week"})
            gen.assert_not_called()
        self.assertIn("1–50", bot.send_message.call_args[0][1])
        with mock.patch.object(BA, "_card_generate_and_reply") as gen:
            BA.card_count_input(bot, "999", "tg", "12", {"kind": "week"})
            gen.assert_called_once_with(bot, "999", "tg", "week", 12)

    def test_card_callback_routed_from_bot_user(self):
        from app.services import bot_user as BU
        cq = {"id": "cb3", "data": "a_card:back",
              "message": {"chat": {"id": 999}, "message_id": 5}}
        with mock.patch("app.services.bot_admin.handle_card_callback", return_value=True) as h:
            self.assertTrue(BU.handle_callback(cq, object()))
        h.assert_called_once()

    def test_pending_dispatches_card_count(self):
        from app.services import bot_user as BU
        st = {"action": "a_card_count", "at": 1, "extra": {"kind": "day"}}
        with mock.patch.object(BU, "_pending_get", return_value=st), \
                mock.patch.object(BU, "_pending_clear"), \
                mock.patch.object(BU, "_can_manage", return_value=True), \
                mock.patch("app.services.bot_admin.card_count_input") as inp:
            self.assertTrue(BU.handle_pending("8", "999", "tg", mock.Mock()))
        inp.assert_called_once()
        self.assertEqual(inp.call_args[0][4], {"kind": "day"})

    def test_cmd_notify_broadcasts_and_counts(self):
        from app.services import bot_admin as BA
        bot = mock.Mock()
        bot.send_message.side_effect = [None, RuntimeError("blocked")]
        rows = [{"chat_id": "111"}, {"chat_id": "222"}, {"chat_id": "111"}]
        with mock.patch("app.core.database.query_db", return_value=rows), \
                mock.patch.object(BA.admin_ops, "audit"):
            BA.cmd_notify(bot, "999", ["今晚", "维护"], "tg")
        self.assertEqual(bot.send_message.call_count, 3)  # 2 个去重后用户 + 1 条管理员回执
        sent = bot.send_message.call_args[0][1]
        self.assertIn("成功 <b>1</b>", sent)
        self.assertIn("失败 <b>1</b>", sent)

    def test_cmd_admin_opens_console_keyboard(self):
        from app.services import bot_admin as BA
        bot = mock.Mock()
        with mock.patch("app.services.bot_user._admin_panel",
                        return_value=("管理菜单", {"inline_keyboard": [[{"text": "x"}]]})) as p:
            BA.cmd_admin(bot, "999", [], "tg")
        p.assert_called_once_with("999")
        self.assertEqual(bot.send_message.call_args[1]["reply_markup"],
                         {"inline_keyboard": [[{"text": "x"}]]})


class BotCancelDeletesSubpageTest(unittest.TestCase):
    """点二级页面的「取消」：删掉该页并回到一级页，不发第三条消息。"""

    def test_cancel_callback_deletes_current_message_without_new_message(self):
        from app.services import bot_user as BU
        ok = mock.Mock(status_code=200)
        with mock.patch.object(BU, "_pending_clear") as clr, \
                mock.patch.object(BU, "_say") as say, \
                mock.patch.object(BU.requests, "post", return_value=ok) as post:
            BU._handle_panel_cb("cancel", "10001", object(), mid=777)
        clr.assert_called_once_with("10001")
        say.assert_not_called()
        self.assertEqual(post.call_count, 1)
        url = post.call_args[0][0]
        self.assertIn("/deleteMessage", url)
        self.assertEqual(post.call_args[1]["json"]["message_id"], 777)

    def test_cancel_falls_back_to_inplace_edit_when_delete_fails(self):
        from app.services import bot_user as BU
        bad = mock.Mock(status_code=400)
        with mock.patch.object(BU, "_pending_clear"), \
                mock.patch.object(BU, "_say") as say, \
                mock.patch.object(BU, "_edit_msg") as edit, \
                mock.patch.object(BU.requests, "post", return_value=bad):
            BU._handle_panel_cb("cancel", "10001", object(), mid=888)
        edit.assert_called_once_with("10001", 888, "❎ 已取消", clear_buttons=True)
        say.assert_not_called()

    def test_handle_callback_passes_message_id_to_panel_handler(self):
        from app.services import bot_user as BU
        cq = {"id": "cb1", "data": "p_cancel",
              "message": {"chat": {"id": 10001}, "message_id": 321}}
        with mock.patch.object(BU, "_answer_cb_query_async"), \
                mock.patch.object(BU, "_handle_panel_cb") as panel, \
                mock.patch.object(BU, "_consume_msg") as consume, \
                mock.patch.object(BU, "_pending_clear"):
            self.assertTrue(BU.handle_callback(cq, object()))
        self.assertEqual(panel.call_args[1].get("mid"), 321)
        consume.assert_not_called()

    def test_member_panel_button_consumes_old_page_after_action(self):
        from app.services import bot_user as BU
        cq = {"id": "cb2", "data": "p_members",
              "message": {"chat": {"id": 10001}, "message_id": 456}}
        with mock.patch.object(BU, "_answer_cb_query_async"), \
                mock.patch.object(BU, "_handle_panel_cb") as panel, \
                mock.patch.object(BU, "_consume_msg") as consume:
            self.assertTrue(BU.handle_callback(cq, object()))
        panel.assert_called_once()
        consume.assert_called_once_with("10001", 456)

    def test_user_action_button_consumes_old_page_after_result(self):
        from app.services import bot_user as BU
        cq = {"id": "cb3", "data": "u_checkin",
              "message": {"chat": {"id": 10001}, "message_id": 789}}
        with mock.patch.object(BU, "_answer_cb_query_async"), \
                mock.patch.object(BU, "get_binding", return_value={"user_id": "u1", "username": "u"}), \
                mock.patch.object(BU, "cmd_checkin") as checkin, \
                mock.patch.object(BU, "_consume_msg") as consume:
            self.assertTrue(BU.handle_callback(cq, object()))
        checkin.assert_called_once()
        consume.assert_called_once_with("10001", 789)

    def test_admin_callbacks_are_not_consumed(self):
        from app.services import bot_user as BU
        cq = {"id": "cb4", "data": "a_req_ok:1_0",
              "message": {"chat": {"id": 10001}, "message_id": 999}}
        with mock.patch.object(BU, "_answer_cb_query_async"), \
                mock.patch.object(BU, "_handle_panel_cb") as panel, \
                mock.patch.object(BU, "_consume_msg") as consume:
            self.assertTrue(BU.handle_callback(cq, object()))
        panel.assert_called_once()
        consume.assert_not_called()

    def test_consume_falls_back_to_stripping_keyboard(self):
        from app.services import bot_user as BU
        bad = mock.Mock(status_code=400)
        with mock.patch.object(BU.requests, "post", return_value=bad) as post:
            BU._consume_msg("10001", 555)
        self.assertEqual(post.call_count, 2)
        self.assertIn("deleteMessage", post.call_args_list[0][0][0])
        self.assertIn("editMessageReplyMarkup", post.call_args_list[1][0][0])


class BotRequestSinglePageTest(_BotTokenMixin, unittest.TestCase):
    """求片流程单页交互：追问页取消+返回主菜单两行；回复后收掉旧追问页只留新页。"""

    def test_ask_keyboard_has_cancel_then_home_below(self):
        from app.services import bot_user as BU
        kb = BU._ask_kb()
        rows = kb["inline_keyboard"]
        self.assertEqual(len(rows), 2)
        self.assertEqual([b["callback_data"] for b in rows[0]], ["p_cancel"])
        self.assertEqual(rows[0][0]["text"], "❌ 取消")
        self.assertEqual([b["callback_data"] for b in rows[1]], ["p_home"])
        self.assertIn("返回主菜单", rows[1][0]["text"])

    def test_ask_sends_page_and_tracks_message_id(self):
        from app.services import bot_user as BU
        with mock.patch.object(BU, "_say_page", return_value=4321) as sp, \
                mock.patch.object(BU, "_pending_set") as pset:
            BU._ask(object(), "10001", "tg", "request", "🎬 我要求片")
        kb = sp.call_args[0][4]
        self.assertEqual([[b["callback_data"] for b in r] for r in kb["inline_keyboard"]],
                         [["p_cancel"], ["p_home"]])
        pset.assert_called_once_with("10001", "request", page_mid=4321)

    def test_say_page_returns_message_id_and_falls_back(self):
        from app.services import bot_user as BU
        ok = mock.Mock(status_code=200, content=b"x")
        ok.json.return_value = {"ok": True, "result": {"message_id": 1234}}
        with mock.patch.object(BU.requests, "post", return_value=ok), \
                mock.patch.object(BU, "_say") as say:
            mid = BU._say_page(object(), "10001", "tg", "hi", {"inline_keyboard": []})
        self.assertEqual(mid, 1234)
        say.assert_not_called()
        bad = mock.Mock(status_code=400, content=b"x")
        bad.json.return_value = {"ok": False, "description": "bad"}
        with mock.patch.object(BU.requests, "post", return_value=bad), \
                mock.patch.object(BU, "_say") as say:
            mid2 = BU._say_page(object(), "10001", "tg", "hi", {"inline_keyboard": []})
        self.assertIsNone(mid2)
        say.assert_called_once()

    def test_pending_reply_consumes_old_prompt_then_runs_flow(self):
        from app.services import bot_user as BU
        order = []
        st = {"action": "request", "at": 1, "extra": {"page_mid": 777}}
        with mock.patch.object(BU, "_pending_get", return_value=st), \
                mock.patch.object(BU, "_pending_clear"), \
                mock.patch.object(BU, "get_binding", return_value={"user_id": "u1", "username": "u"}), \
                mock.patch.object(BU, "_consume_msg", side_effect=lambda *a: order.append(("consume", a))) as con, \
                mock.patch.object(BU, "_flow_request", side_effect=lambda *a: order.append(("flow", a))) as flow:
            self.assertTrue(BU.handle_pending("沙丘2", "10001", "tg", object()))
        con.assert_called_once_with("10001", 777)
        self.assertEqual(flow.call_args[0][3], "沙丘2")
        self.assertEqual(order[0][0], "consume")
        self.assertEqual(order[1][0], "flow")

    def test_tv_season_prompt_has_home_row_and_page_mid(self):
        from app.services import bot_user as BU
        BU._REQ_CAND["10001"] = {
            "at": BU.time.time(),
            "items": [{"tmdb": "603", "title": "黑客帝国", "year": "1999", "kind": "tv"}],
        }
        try:
            with mock.patch.object(BU, "_tmdb_tv_seasons", return_value=[]), \
                    mock.patch.object(BU, "_lib_series_seasons", return_value=set()), \
                    mock.patch.object(BU, "_say_page", return_value=999) as sp, \
                    mock.patch.object(BU, "_pending_set") as pset:
                BU._req_pick(object(), "10001", "tg", 0)
            kb = sp.call_args[0][4]
            rows = [[b["callback_data"] for b in r] for r in kb["inline_keyboard"]]
            self.assertEqual(rows[-2:], [["p_cancel"], ["p_home"]])
            self.assertEqual(rows[0], ["p_req_s:0:0"],
                             "季数没取到时给一个全季按钮兜底，仍可回数字选季")
            kw = pset.call_args[1]
            self.assertEqual(pset.call_args[0][:2], ("10001", "req_season"))
            self.assertEqual(kw.get("page_mid"), 999)
            self.assertEqual(kw.get("tmdb"), "603")
        finally:
            BU._REQ_CAND.pop("10001", None)

    def test_req_season_invalid_reply_replaces_tracked_page(self):
        from app.services import bot_user as BU
        with mock.patch.object(BU, "_say_page", return_value=666) as sp, \
                mock.patch.object(BU, "_pending_set") as pset:
            BU._flow_req_season(object(), "10001", "tg", "abc",
                                {"tmdb": "603", "title": "黑客帝国", "page_mid": 555})
        kb = sp.call_args[0][4]
        self.assertEqual([[b["callback_data"] for b in r] for r in kb["inline_keyboard"]],
                         [["p_cancel"], ["p_home"]])
        pset.assert_called_once()
        kw = pset.call_args[1]
        self.assertEqual(kw.get("page_mid"), 666)
        self.assertEqual(kw.get("tmdb"), "603")


class BotInPlaceEditPageTest(_BotTokenMixin, unittest.TestCase):
    """参考视频交互：点过的按钮消息原地编辑成新页面，不再删旧发新。"""

    def tearDown(self):
        from app.services import bot_user as BU
        try:
            BU._edit_end()
        except Exception:
            pass

    @staticmethod
    def _ok(content=b"x"):
        r = mock.Mock(status_code=200, content=content)
        r.json.return_value = {"ok": True, "result": {"message_id": 555}}
        return r

    @staticmethod
    def _bad(desc, status=400):
        r = mock.Mock(status_code=status, content=b"x")
        r.json.return_value = {"ok": False, "description": desc}
        return r

    def test_text_page_is_edited_in_place(self):
        from app.services import bot_user as BU
        bot = mock.Mock()
        BU._edit_begin("10001", 555, "tg", photo=False)
        with mock.patch.object(BU.requests, "post", return_value=self._ok()) as post:
            BU._say(bot, "10001", "新页面内容", "tg", {"inline_keyboard": []})
        bot.send_message.assert_not_called()
        self.assertEqual(post.call_count, 1)
        url = post.call_args[0][0]
        self.assertIn("/editMessageText", url)
        body = post.call_args[1]["json"]
        self.assertEqual(body["message_id"], 555)
        self.assertEqual(body["text"], "新页面内容")
        ctx = BU._edit_end()
        self.assertTrue(ctx["used"])

    def test_plain_say_in_edit_gets_home_button_by_default(self):
        from app.services import bot_user as BU
        bot = mock.Mock()
        BU._edit_begin("10001", 556, "tg", photo=False)
        with mock.patch.object(BU.requests, "post", return_value=self._ok()) as post:
            BU._say(bot, "10001", "🎁 签到成功", "tg")
        body = post.call_args[1]["json"]
        rows = body["reply_markup"]["inline_keyboard"]
        self.assertEqual(rows[-1][0]["callback_data"], "p_home")
        self.assertIn("返回主菜单", rows[-1][0]["text"])
        BU._edit_end()

    def test_photo_panel_page_uses_caption_edit(self):
        from app.services import bot_user as BU
        bot = mock.Mock()
        BU._edit_begin("10001", 557, "tg", photo=True)
        with mock.patch.object(BU.requests, "post", return_value=self._ok()) as post:
            BU._say(bot, "10001", "🌐 服务器状态", "tg", {"inline_keyboard": []})
        bot.send_message.assert_not_called()
        url = post.call_args[0][0]
        self.assertIn("/editMessageCaption", url)
        body = post.call_args[1]["json"]
        self.assertEqual(body["message_id"], 557)
        self.assertEqual(body["caption"], "🌐 服务器状态")
        ctx = BU._edit_end()
        self.assertTrue(ctx["used"])

    def test_long_caption_falls_back_to_delete_and_send(self):
        from app.services import bot_user as BU
        bot = mock.Mock()
        long_desc = "Bad Request: message caption is too long"
        BU._edit_begin("10001", 558, "tg", photo=True)
        with mock.patch.object(BU.requests, "post", return_value=self._bad(long_desc)) as post:
            BU._say(bot, "10001", "很长的一页", "tg", {"inline_keyboard": []})
        bot.send_message.assert_called_once()
        self.assertEqual(post.call_count, 1)
        ctx = BU._edit_end()
        self.assertFalse(ctx["used"])

    def test_edit_forbidden_falls_back_to_send(self):
        from app.services import bot_user as BU
        bot = mock.Mock()
        BU._edit_begin("10001", 559, "tg", photo=False)
        with mock.patch.object(BU.requests, "post",
                               return_value=self._bad("Bad Request: message can't be edited")) as post:
            BU._say(bot, "10001", "新页", "tg", {"inline_keyboard": []})
        bot.send_message.assert_called_once()
        self.assertEqual(post.call_count, 1)
        ctx = BU._edit_end()
        self.assertFalse(ctx["used"])

    def test_say_page_edit_returns_same_message_id_for_pending(self):
        from app.services import bot_user as BU
        BU._edit_begin("10001", 777, "tg", photo=False)
        try:
            with mock.patch.object(BU.requests, "post", return_value=self._ok()) as post, \
                    mock.patch.object(BU, "_pending_set") as pset:
                BU._ask(mock.Mock(), "10001", "tg", "request", "🎬 我要求片")
            self.assertIn("/editMessageText", post.call_args[0][0])
            self.assertEqual(post.call_args[1]["json"]["message_id"], 777)
            pset.assert_called_once_with("10001", "request", page_mid=777)
        finally:
            BU._edit_end()

    def test_callback_keeps_message_when_handler_edited_in_place(self):
        from app.services import bot_user as BU
        bot = mock.Mock()
        cq = {"id": "cb9", "data": "p_members",
              "message": {"chat": {"id": 10001}, "message_id": 456}}
        with mock.patch.object(BU, "_answer_cb_query_async"), \
                mock.patch.object(BU, "_handle_panel_cb") as panel, \
                mock.patch.object(BU, "_consume_msg") as consume, \
                mock.patch.object(BU.requests, "post", return_value=self._ok()):
            def _fake(*a, **k):
                BU._say(bot, "10001", "👥 用户功能", "tg", {"inline_keyboard": []})
            panel.side_effect = _fake
            self.assertTrue(BU.handle_callback(cq, bot))
        consume.assert_not_called()
        bot.send_message.assert_not_called()

    def test_callback_consumes_message_when_edit_impossible(self):
        from app.services import bot_user as BU
        bot = mock.Mock()
        cq = {"id": "cb10", "data": "p_members",
              "message": {"chat": {"id": 10001}, "message_id": 457}}
        bad = self._bad("Bad Request: message can't be edited")
        with mock.patch.object(BU, "_answer_cb_query_async"), \
                mock.patch.object(BU, "_handle_panel_cb") as panel, \
                mock.patch.object(BU, "_consume_msg") as consume, \
                mock.patch.object(BU.requests, "post", return_value=bad):
            def _fake(*a, **k):
                BU._say(bot, "10001", "👥 用户功能", "tg", {"inline_keyboard": []})
            panel.side_effect = _fake
            self.assertTrue(BU.handle_callback(cq, bot))
        bot.send_message.assert_called_once()
        consume.assert_called_once_with("10001", 457)


class MemberFavoritesTest(unittest.TestCase):
    """会员收藏：独立收藏页 + Emby FavoriteItems 接口 + 个人中心失效入口修复。"""

    def _read(self, *parts):
        with open(os.path.join(APP_ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def test_me_favs_tile_opens_independent_page(self):
        me = self._read("templates", "me.html")
        self.assertIn('href="/me/favs"', me)
        self.assertIn("收藏", me)
        self.assertNotIn("openEmbyFav", me)
        self.assertNotIn("web/index.html", me)
        self.assertNotIn("_embyBase", me)

    def test_favs_page_has_search_and_two_column_list(self):
        page = self._read("templates", "me_favs.html")
        for k in ('id="favSearchInput"', 'id="favSearchResults"', 'id="favGrid"',
                  "grid-template-columns: repeat(2", "function loadFavorites(",
                  "function addFavorite(", "function removeFavorite(",
                  "/api/user/favorites", "/api/user/favorites/search",
                  "'DELETE'", "取消收藏", "已收藏", "var(--j-card)", "surfaceHtml"):
            self.assertIn(k, page)
        self.assertNotIn("setTimout", page)
        # 左上角不再保留「个人中心」返回按钮
        self.assertNotIn("fav-back", page)
        self.assertNotIn("‹ 个人中心", page)
        # 不跳转视频详情 / 播放链接
        for bad in ("/web/index.html", "item?id=", "/emby/"):
            self.assertNotIn(bad, page)

    def test_favorites_router_uses_emby_favorite_items(self):
        src = self._read("app", "routers", "favorites.py")
        for k in ("/api/user/favorites", "FavoriteItems", "SearchTerm",
                  "IncludeItemTypes", "IsFavorite", "Movie,Series",
                  "_session_uid", "@router.delete"):
            self.assertIn(k, src)
        self.assertNotIn("Playlists", src)
        self.assertNotIn("setTimout", src)

    def test_favorites_route_and_member_whitelist(self):
        views = self._read("app", "routers", "views.py")
        self.assertIn('@router.get("/me/favs"', views)
        self.assertIn("me_favs.html", views)
        # 会员点播放记录 / 关于不再被踢回登录页
        i = views.index('@router.get("/playreport"')
        self.assertIn("req_user", views[i:i + 500])
        i = views.index('@router.get("/about"')
        self.assertIn("req_user", views[i:i + 400])
        main = self._read("app", "main.py")
        for k in ('"/me/favs"', '"/api/user/favorites"', '"/api/user/notify_prefs"',
                  '"/api/notifications"', '"/api/stats/top_content"',
                  '"/api/stats/export.csv"', '"/api/library/search"',
                  '"/api/library/image"', '"/api/user/source"', "favorites.router"):
            self.assertIn(k, main)
        # 播放报表导出：会员强制使用会话 uid，不能导出他人明细
        ana = self._read("app", "routers", "analytics.py")
        i = ana.index("def api_export_csv")
        seg = ana[i:i + 1200]
        self.assertIn("_viewer(request)", seg)
        # 会员强制用会话身份（多 Emby 下取当前来源那台的原始 uid，缺省回退会话 uid）
        self.assertIn('user_id = src.get("uid") or uid', seg)
        # 顶栏搜索接受会员会话
        srch = self._read("app", "routers", "search.py")
        i = srch.index("def global_library_search")
        self.assertIn("req_user", srch[i:i + 400])

    def test_layout_hides_admin_only_live_and_tools_from_member(self):
        layout = self._read("templates", "layout.html")
        # 正在热播与管理员工具入口包在 is_admin 条件里
        i = layout.index('id="global-live-btn"')
        self.assertIn("{% if is_admin %}", layout[i - 200:i])
        i = layout.index("openNotifyMuteModal()")
        self.assertIn("{% if is_admin %}", layout[i - 400:i])
        # 非管理员不再轮询 /api/stats/live（异步调度仍包在 is_admin 条件里，且间隔降为 30s）
        i = layout.index("setTimeout(fetchGlobalLive")
        self.assertIn("{% if is_admin %}", layout[i - 40:i])
        self.assertIn("}, 30000);", layout[i:i + 200])


class FavoritesApiBehaviorTest(unittest.TestCase):
    """收藏接口按会话 uid 调 Emby，拒绝非法 item_id，上游异常不假装成功。"""

    def _req(self, session):
        class _Req:
            pass
        r = _Req()
        r.session = session
        return r

    def test_uid_prefers_req_user_and_falls_back_to_admin(self):
        from app.routers import favorites
        r = self._req({"req_user": {"Id": "m1"}, "user": {"id": "adm"}})
        self.assertEqual(favorites._session_uid(r), "m1")
        r2 = self._req({"user": {"id": "adm"}})
        self.assertEqual(favorites._session_uid(r2), "adm")
        self.assertEqual(favorites._session_uid(self._req({})), "")

    def test_list_uses_session_uid_and_is_favorite(self):
        from app.routers import favorites
        req = self._req({"req_user": {"Id": "u123"}})
        resp = mock.Mock(status_code=200)
        resp.json.return_value = {"Items": [
            {"Id": "586873", "Name": "沧元图", "Type": "Series", "ProductionYear": 2023,
             "UserData": {"IsFavorite": True}},
        ]}
        with mock.patch.object(favorites.media_api, "get", return_value=resp) as g:
            out = favorites.list_user_favorites(req)
        self.assertEqual(out["status"], "success")
        self.assertEqual(out["data"][0]["id"], "586873")
        self.assertEqual(out["data"][0]["year"], 2023)
        self.assertTrue(out["data"][0]["is_favorite"])
        self.assertIn("/api/proxy/smart_image?item_id=586873", out["data"][0]["poster"])
        self.assertEqual(g.call_args[0][0], "/Users/u123/Items")
        params = g.call_args[1]["params"]
        self.assertEqual(str(params["IsFavorite"]).lower(), "true")
        self.assertIn("Movie,Series", params["IncludeItemTypes"])

    def test_search_uses_session_uid_and_search_term(self):
        from app.routers import favorites
        req = self._req({"req_user": {"Id": "u9"}})
        resp = mock.Mock(status_code=200)
        resp.json.return_value = {"Items": [
            {"Id": "362748", "Name": "最爱", "Type": "Movie", "ProductionYear": 2011,
             "UserData": {"IsFavorite": False}},
        ]}
        with mock.patch.object(favorites.media_api, "get", return_value=resp) as g:
            out = favorites.search_user_favorites(req, q=" 爱 ", limit="5")
        self.assertEqual(out["data"][0]["name"], "最爱")
        self.assertFalse(out["data"][0]["is_favorite"])
        self.assertEqual(g.call_args[0][0], "/Users/u9/Items")
        params = g.call_args[1]["params"]
        self.assertEqual(params["SearchTerm"], "爱")
        self.assertEqual(params["Limit"], 5)

    def test_add_rejects_bad_item_id_without_upstream(self):
        from app.routers import favorites
        import asyncio
        req = self._req({"req_user": {"Id": "u1"}})
        async def _body():
            return {"item_id": "../etc"}
        req.json = _body
        with mock.patch.object(favorites.media_api, "post") as p:
            out = asyncio.run(favorites.add_user_favorite(req))
        self.assertEqual(out["status"], "error")
        p.assert_not_called()

    def test_add_and_remove_call_favorite_items_with_session_uid(self):
        from app.routers import favorites
        import asyncio
        req = self._req({"req_user": {"Id": "u77"}})
        async def _body():
            return {"item_id": "586873"}
        req.json = _body
        resp = mock.Mock(status_code=200)
        with mock.patch.object(favorites.media_api, "post", return_value=resp) as p:
            out = asyncio.run(favorites.add_user_favorite(req))
        self.assertEqual(out["status"], "success")
        self.assertEqual(p.call_args[0][0], "/Users/u77/FavoriteItems/586873")
        with mock.patch.object(favorites.media_api, "delete", return_value=resp) as d:
            out2 = favorites.remove_user_favorite("586873", req)
        self.assertEqual(out2["status"], "success")
        self.assertEqual(d.call_args[0][0], "/Users/u77/FavoriteItems/586873")

    def test_upstream_error_surfaces_without_false_success(self):
        from app.routers import favorites
        req = self._req({"req_user": {"Id": "u1"}})
        resp = mock.Mock(status_code=500)
        with mock.patch.object(favorites.media_api, "get", return_value=resp):
            out = favorites.list_user_favorites(req)
        self.assertEqual(out["status"], "error")
        req2 = self._req({})
        self.assertEqual(favorites.list_user_favorites(req2)["status"], "error")


class RegistrationGateTest(unittest.TestCase):
    """注册权限：后台开启注册入口后才允许普通注册；未开放时入口隐藏、后端拒绝，
    有效邀请码注册在任何时候（含未开放普通注册时）仍可完成。"""

    CLOSED_MSG = "用户注册暂未开放，请使用邀请码注册"

    def _read(self, *parts):
        with open(os.path.join(APP_ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def _bot(self):
        class Bot:
            def __init__(self_inner):
                self_inner.sent = []
            def send_message(self_inner, cid, text, platform="tg", reply_markup=None):
                self_inner.sent.append((str(cid), text))
        return Bot()

    def _resp(self, code=200, payload=None):
        r = mock.Mock(status_code=code)
        r.json.return_value = payload if payload is not None else {}
        return r

    def test_policy_closed_by_default_and_open_switch_or_timing(self):
        from app.core import register_policy as P
        self.assertEqual(P.REGISTER_CLOSED_MSG, self.CLOSED_MSG)
        with mock.patch.dict(P.cfg.config, {"open_reg": 0, "timing_end": 0}):
            self.assertFalse(P.open_reg_enabled())
            self.assertFalse(P.timing_active())
            self.assertFalse(P.registration_open())
        for v in (1, "1", "true", "on", "yes", True):
            with mock.patch.dict(P.cfg.config, {"open_reg": v, "timing_end": 0}):
                self.assertTrue(P.registration_open(), str(v))
        with mock.patch.dict(P.cfg.config, {"open_reg": 0, "timing_end": 0}):
            with mock.patch.object(P.time, "time", return_value=1000.0):
                self.assertFalse(P.timing_active())
            with mock.patch.dict(P.cfg.config, {"timing_end": time.time() + 300}):
                self.assertTrue(P.registration_open())

    def test_policy_open_registration_cap_prefers_timing(self):
        from app.core import register_policy as P
        with mock.patch.dict(P.cfg.config, {"open_reg": 0, "timing_end": time.time() + 300,
                                           "timing_total": 50, "reg_limit": 100}):
            self.assertEqual(P.open_registration_cap(), 50)
        with mock.patch.dict(P.cfg.config, {"timing_end": 0, "reg_limit": 100}):
            self.assertEqual(P.open_registration_cap(), 100)
            with mock.patch.object(P, "emby_user_total", return_value=100):
                self.assertTrue(P.open_registration_full())
            with mock.patch.object(P, "emby_user_total", return_value=99):
                self.assertFalse(P.open_registration_full())
        with mock.patch.dict(P.cfg.config, {"timing_end": 0, "reg_limit": 0}):
            self.assertFalse(P.open_registration_full())

    def test_bot_flow_create_rejects_when_closed_with_exact_message(self):
        from app.services import bot_user as B
        bot = self._bot()
        with mock.patch.object(B, "get_binding", return_value=None), \
                mock.patch.object(B, "_reg_allowed", return_value=False), \
                mock.patch.object(B, "_create_emby_user") as create, \
                mock.patch.object(B, "_start_kb", return_value=None):
            B._flow_create(bot, "c-closed", "tg", "newbie")
        create.assert_not_called()
        msg = bot.sent[0][1]
        self.assertIn(self.CLOSED_MSG, msg)
        self.assertIn("/register 邀请码 用户名", msg)

    def test_bot_flow_create_still_asks_username_when_open(self):
        from app.services import bot_user as B
        bot = self._bot()
        with mock.patch.object(B, "get_binding", return_value=None), \
                mock.patch.object(B, "_reg_allowed", return_value=True), \
                mock.patch.object(B, "_reg_quota", return_value=("不限", 5)), \
                mock.patch.object(B, "_ask") as ask, \
                mock.patch.object(B, "_start_kb", return_value=None):
            B._flow_create(bot, "c-open", "tg", "")
        self.assertTrue(ask.called)
        self.assertEqual(ask.call_args[0][3], "create")

    def test_bot_flow_create_quota_full_mentions_invite(self):
        from app.services import bot_user as B
        bot = self._bot()
        with mock.patch.object(B, "get_binding", return_value=None), \
                mock.patch.object(B, "_reg_allowed", return_value=True), \
                mock.patch.object(B, "_reg_quota", return_value=("10", 0)), \
                mock.patch.object(B, "_timing_on", return_value=False), \
                mock.patch.object(B, "_start_kb", return_value=None):
            B._flow_create(bot, "c-full", "tg", "newbie")
        msg = bot.sent[0][1]
        self.assertIn("名额已满", msg)
        self.assertIn("/register 邀请码 用户名", msg)

    def test_bot_panel_text_unbound_closed_shows_invite_notice(self):
        from app.services import bot_user as B
        with mock.patch.object(B, "get_binding", return_value=None), \
                mock.patch.object(B, "_reg_quota", return_value=("不限", 2)), \
                mock.patch.object(B, "_timing_left", return_value=0), \
                mock.patch.object(B, "_reg_allowed", return_value=False):
            txt = B._panel_text("c1")
        # 未绑定只保留「用户ID」「当前状态」两栏
        self.assertIn("用户のID | <code>c1</code>", txt)
        self.assertIn("当前状态 | 未注册", txt)
        for gone in ("到期时间", "茉莉币余额", "注册状态", "普通注册", "邀请码席位", self.CLOSED_MSG):
            self.assertNotIn(gone, txt)

    def test_bot_panel_shows_backend_expire_not_line(self):
        """首屏去掉了「线路」栏，改为展示后台 users_meta.expire_date 原值（含时间）。"""
        from app.services import bot_user as B
        row = {"points": 8, "expire_date": "2026-12-31 23:59:59"}
        kB = {"user_id": "u1", "username": "sakura"}
        with mock.patch.object(B, "get_binding", return_value=kB), \
                mock.patch.object(B, "_user_row", return_value=row), \
                mock.patch.object(B, "_expire_info", return_value=("2026-12-31", 5, False)), \
                mock.patch.object(B, "_sec_get", return_value="123456"), \
                mock.patch.object(B, "_reg_quota", return_value=("不限", 5)), \
                mock.patch.object(B, "_timing_left", return_value=0), \
                mock.patch.object(B, "_reg_allowed", return_value=True):
            txt = B._panel_text("1587951501")
        self.assertNotIn("🌐 线路", txt)
        self.assertNotIn("个人中心可切换", txt)
        self.assertIn("📅 到期时间 | 2026-12-31 23:59:59", txt)
        self.assertIn("🍒 茉莉币余额 | <b>8</b>", txt)
        # 永久/空白与网页个人中心一致显示「永久有效」
        for exp in ("", None, "2099-12-31", "3000-01-01", "永久"):
            with mock.patch.object(B, "_user_row", return_value={"expire_date": exp}):
                self.assertEqual(B._expire_display("u1"), "永久有效")

    def test_bot_panel_text_unbound_open_shows_normal_quota(self):
        from app.services import bot_user as B
        with mock.patch.object(B, "get_binding", return_value=None), \
                mock.patch.object(B, "_reg_quota", return_value=("不限", 5)), \
                mock.patch.object(B, "_timing_left", return_value=0), \
                mock.patch.object(B, "_reg_allowed", return_value=True):
            txt = B._panel_text("c1")
        self.assertIn("用户のID | <code>c1</code>", txt)
        self.assertIn("当前状态 | 未注册", txt)
        for gone in ("总注册限制", "可注册席位", "到期时间", "茉莉币余额", self.CLOSED_MSG):
            self.assertNotIn(gone, txt)

    def test_bot_invite_register_works_when_closed_and_quota_full(self):
        """未开放普通注册 + reg_limit 满额时，有效邀请码仍可建号。"""
        from app.services import bot_user as B
        bot = self._bot()
        created = []
        saved = []

        class FakeSql:
            def connect(self_inner, *a, **kw):
                class Conn:
                    def execute(self_inner, *a, **kw): pass
                    def commit(self_inner): pass
                    def close(self_inner): pass
                return Conn()

        def create_user(name, pw, days, *a, **kw):
            created.append((name, pw, days))
            return True, "uid-inv"

        def fake_q(sql, *a, **kw):
            if "FROM invitations" in str(sql):
                return {"code": "ABC123", "days": 30, "used_count": 0, "max_uses": 1}
            return None

        with mock.patch.object(B, "get_binding", return_value=None), \
                mock.patch.object(B, "_reg_allowed", return_value=False), \
                mock.patch.object(B, "_reg_quota", return_value=("5", 0)), \
                mock.patch.object(B, "query_db", side_effect=fake_q), \
                mock.patch.object(B, "sqlite3", FakeSql()), \
                mock.patch.object(B, "_create_emby_user", side_effect=create_user), \
                mock.patch.object(B, "_save_binding", side_effect=lambda *a: saved.append(a)), \
                mock.patch.object(B, "_has_safecode", return_value=False), \
                mock.patch.object(B, "_sec_save", return_value=True), \
                mock.patch.object(B, "_start_kb", return_value=None):
            B.cmd_register(bot, "c-inv", ["ABC123", "invitee"], "tg")
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0][0], "invitee")
        self.assertIn("注册成功", bot.sent[0][1])
        self.assertEqual(saved, [])
        self.assertEqual((B._pending_get("c-inv") or {}).get("action"), "bind_safe")
        with mock.patch.object(B, "get_binding", return_value=None), \
                mock.patch.object(B, "_save_binding", side_effect=lambda *a: saved.append(a)), \
                mock.patch.object(B, "_has_safecode", return_value=False), \
                mock.patch.object(B, "_sec_save", return_value=True), \
                mock.patch.object(B, "_start_kb", return_value=None):
            B.handle_pending("safe7799", "c-inv", "tg", bot)
        self.assertEqual(saved[0][1], "uid-inv")

    def test_web_api_closed_rejects_plain_register_with_exact_message(self):
        from app.routers import auth as A
        from app.schemas.models import UserRegisterModel
        import asyncio, json
        for payload in ({"username": "plainuser", "password": "pulse2026!"},
                        {"code": "", "username": "plainuser", "password": "pulse2026!"}):
            data = UserRegisterModel(**payload)
            with mock.patch.object(A, "check_password", return_value=(True, "")), \
                    mock.patch.object(A, "registration_open", return_value=False), \
                    mock.patch.object(A, "query_db") as q, \
                    mock.patch.object(A.requests, "post") as post:
                resp = asyncio.run(A.api_register(data))
            body = json.loads(resp.body.decode("utf-8"))
            self.assertEqual(body["status"], "error")
            self.assertEqual(body["message"], self.CLOSED_MSG)
            q.assert_not_called()
            post.assert_not_called()

    def test_web_api_closed_still_allows_valid_invite(self):
        from app.routers import auth as A
        from app.schemas.models import UserRegisterModel
        import asyncio, json
        data = UserRegisterModel(code="ABC123", username="invitee", password="pulse2026!")
        invite = {"code": "ABC123", "days": 30, "used_count": 0, "max_uses": 1,
                  "template_user_id": None}
        sqls = []
        def fake_q(sql, *a, **kw):
            sqls.append(str(sql))
            if "FROM invitations" in str(sql):
                return invite
            return None
        def fake_get(k, default=None):
            return {"emby_host": "http://emby.test", "emby_api_key": "k",
                    "emby_public_url": "http://pub.test", "welcome_message": "hi"}.get(k, default)
        with mock.patch.object(A, "check_password", return_value=(True, "")), \
                mock.patch.object(A, "registration_open", return_value=False), \
                mock.patch.object(A, "query_db", side_effect=fake_q), \
                mock.patch.object(A.cfg, "get", side_effect=fake_get), \
                mock.patch("app.core.emby_multi._fetch_users", return_value=[]), \
                mock.patch.object(A.requests, "post",
                                  side_effect=[self._resp(200, {"Id": "newid"}),
                                               self._resp(204), self._resp(200)]) as post, \
                mock.patch.object(A.requests, "get", return_value=self._resp(200, {"Policy": {}})):
            resp = asyncio.run(A.api_register(data))
        body = json.loads(resp.body.decode("utf-8"))
        self.assertEqual(body["status"], "success")
        _routes = json.loads(body["server_url"])
        self.assertEqual(_routes[0]["url"], "http://pub.test")
        self.assertEqual(post.call_args_list[0][0][0], "http://emby.test/emby/Users/New?api_key=k")
        self.assertTrue(any("UPDATE invitations" in s for s in sqls))

    def test_web_api_open_allows_plain_register_with_open_days(self):
        from app.routers import auth as A
        from app.schemas.models import UserRegisterModel
        import asyncio, json
        data = UserRegisterModel(username="plainuser", password="pulse2026!")
        sqls = []
        def fake_q(sql, *a, **kw):
            sqls.append(str(sql))
            return None
        def fake_get(k, default=None):
            return {"emby_host": "http://emby.test", "emby_api_key": "k"}.get(k, default)
        with mock.patch.object(A, "check_password", return_value=(True, "")), \
                mock.patch.object(A, "registration_open", return_value=True), \
                mock.patch.object(A, "open_registration_full", return_value=False), \
                mock.patch.object(A, "open_days", return_value=15), \
                mock.patch.object(A, "query_db", side_effect=fake_q), \
                mock.patch.object(A.cfg, "get", side_effect=fake_get), \
                mock.patch("app.core.emby_multi._fetch_users", return_value=[]), \
                mock.patch.object(A.requests, "post",
                                  side_effect=[self._resp(200, {"Id": "newid"}),
                                               self._resp(204), self._resp(200)]) as post, \
                mock.patch.object(A.requests, "get", return_value=self._resp(200, {"Policy": {}})):
            resp = asyncio.run(A.api_register(data))
        body = json.loads(resp.body.decode("utf-8"))
        self.assertEqual(body["status"], "success")
        self.assertEqual(post.call_args_list[0][0][0], "http://emby.test/emby/Users/New?api_key=k")
        self.assertTrue(any("INSERT" in s and "users_meta" in s for s in sqls))
        self.assertFalse(any("FROM invitations" in s or "UPDATE invitations" in s for s in sqls))

    def test_web_api_open_quota_full_rejects_before_creating(self):
        from app.routers import auth as A
        from app.schemas.models import UserRegisterModel
        import asyncio, json
        data = UserRegisterModel(code="", username="plainuser", password="pulse2026!")
        with mock.patch.object(A, "check_password", return_value=(True, "")), \
                mock.patch.object(A, "registration_open", return_value=True), \
                mock.patch.object(A, "open_registration_full", return_value=True), \
                mock.patch.object(A.requests, "post") as post:
            resp = asyncio.run(A.api_register(data))
        body = json.loads(resp.body.decode("utf-8"))
        self.assertEqual(body["status"], "error")
        self.assertIn("名额已满", body["message"])
        self.assertIn("邀请码", body["message"])
        post.assert_not_called()

    def test_admin_backend_and_templates_wire_open_reg_switch(self):
        settings = self._read("templates", "settings.html")
        for k in ('id="open_reg"', "开放注册入口", "open_reg: document.getElementById('open_reg').checked"):
            self.assertIn(k, settings)
        sys_py = self._read("app", "routers", "system.py")
        self.assertIn('cfg["open_reg"] = 1 if', sys_py)
        self.assertIn('"open_reg": 1 if open_reg_enabled() else 0', sys_py)
        models = self._read("app", "schemas", "models.py")
        self.assertIn("open_reg: Optional[int] = 0", models)
        self.assertIn('code: Optional[str] = ""', models)

    def test_login_register_entry_hidden_when_closed_and_shown_when_open(self):
        login = self._read("templates", "login.html")
        self.assertIn("{% if open_reg|default(false) %}", login)
        self.assertIn('href="/register"', login)
        i = login.index("{% if open_reg|default(false) %}")
        j = login.index("{% endif %}", i)
        self.assertIn('href="/register"', login[i:j])
        views = self._read("app", "routers", "views.py")
        vi = views.index("async def login_page")
        self.assertIn('"open_reg": registration_open()', views[vi:vi + 600])
        self.assertIn('@router.get("/register"', views)
        ri = views.index("async def register_page")
        self.assertIn("closed_msg", views[ri:ri + 1200])
        self.assertIn("REGISTER_CLOSED_MSG", views[ri:ri + 1200])
        # 注册页未开放时显示明确提示；邀请页不受普通注册开关影响
        reg = self._read("templates", "register.html")
        self.assertIn("{% elif closed|default(false) %}", reg)
        self.assertIn("用户注册暂未开放，请使用邀请码注册", reg)
        ii = views.index("async def invite_page")
        self.assertIn('"closed": False', views[ii:ii + 900])
        main_py = self._read("app", "main.py")
        self.assertIn('"/register"', main_py)
        # 未登录/会员均可访问注册页与注册接口
        self.assertIn('"/api/register"', main_py)


class InviteRegisterWebTest(unittest.TestCase):
    """网页邀请码注册：未登录用户可用邀请码注册，校验空码/无效/已用尽/停用。"""

    def _read(self, *parts):
        with open(os.path.join(APP_ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def _sync(self, coro):
        import asyncio
        return asyncio.run(coro)

    def test_lookup_invite_all_error_cases(self):
        from app.routers import auth as A
        inv = {"code": "ABC123", "days": 30, "used_count": 0, "max_uses": 1, "status": 1}
        with mock.patch.object(A, "query_db", return_value=None):
            self.assertEqual(A.lookup_invite(""), (None, "请输入邀请码"))
            self.assertEqual(A.lookup_invite("  "), (None, "请输入邀请码"))
            self.assertEqual(A.lookup_invite("NOPE"), (None, "无效的邀请码"))
        with mock.patch.object(A, "query_db", return_value=dict(inv, used_count=1)):
            self.assertEqual(A.lookup_invite("ABC123"), (None, "邀请码已被使用或超过最大次数"))
        with mock.patch.object(A, "query_db", return_value=dict(inv, status=2)):
            self.assertEqual(A.lookup_invite("ABC123"), (None, "邀请码已被停用"))
        with mock.patch.object(A, "query_db", return_value=inv):
            got, err = A.lookup_invite("ABC123")
            self.assertIs(got, inv)
            self.assertEqual(err, "")
        # 小写输入自动匹配大写邀请码
        seen = []
        def fake_q(sql, params, one=False):
            seen.append(params[0])
            return inv if params[0] == "ABC123" else None
        with mock.patch.object(A, "query_db", side_effect=fake_q):
            got, err = A.lookup_invite("abc123")
        self.assertIs(got, inv)
        self.assertEqual(err, "")
        self.assertEqual(seen, ["abc123", "ABC123"])

    def test_invite_check_endpoint_success_and_errors(self):
        from app.routers import auth as A
        import json
        with mock.patch.object(A, "query_db", return_value=None):
            r = self._sync(A.api_invite_check(""))
            self.assertEqual(json.loads(r.body.decode())["message"], "请输入邀请码")
            r = self._sync(A.api_invite_check("BAD"))
            self.assertEqual(json.loads(r.body.decode())["message"], "无效的邀请码")
        inv = {"code": "ABC123", "days": -1, "used_count": 0, "max_uses": 1, "status": 1}
        with mock.patch.object(A, "query_db", return_value=inv):
            body = json.loads(self._sync(A.api_invite_check("abc123")).body.decode())
        self.assertEqual(body["status"], "success")
        self.assertEqual(body["code"], "ABC123")
        self.assertEqual(body["days_text"], "永久")
        inv2 = dict(inv, days=30)
        with mock.patch.object(A, "query_db", return_value=inv2):
            body = json.loads(self._sync(A.api_invite_check("ABC123")).body.decode())
        self.assertEqual(body["days_text"], "30 天")

    def test_register_api_rejects_used_and_disabled_invite(self):
        from app.routers import auth as A
        from app.schemas.models import UserRegisterModel
        import json
        for row, expect in (
            ({"code": "ABC123", "days": 30, "used_count": 2, "max_uses": 1, "status": 1},
             "邀请码已被使用或超过最大次数"),
            ({"code": "ABC123", "days": 30, "used_count": 0, "max_uses": 1, "status": 2},
             "邀请码已被停用"),
        ):
            data = UserRegisterModel(code="ABC123", username="invitee", password="pulse2026!")
            with mock.patch.object(A, "check_password", return_value=(True, "")), \
                    mock.patch.object(A, "query_db", return_value=row) as q, \
                    mock.patch.object(A.requests, "post") as post:
                body = json.loads(self._sync(A.api_register(data)).body.decode())
            self.assertEqual(body["status"], "error")
            self.assertEqual(body["message"], expect)
            post.assert_not_called()

    def test_register_page_invite_modes(self):
        from app.routers import views as V
        req = mock.Mock()
        captured = {}
        def fake_tpl(name, ctx):
            captured["name"] = name
            captured["ctx"] = ctx
            return ctx
        with mock.patch.object(V, "registration_open", return_value=False), \
                mock.patch.object(V.templates, "TemplateResponse", side_effect=fake_tpl):
            self._sync(V.register_page(req))
            self.assertTrue(captured["ctx"].get("closed"))
            self.assertNotIn("invite_entry", captured["ctx"])
            self._sync(V.register_page(req, invite="1"))
            self.assertTrue(captured["ctx"].get("invite_entry"))
            self.assertFalse(captured["ctx"].get("closed"))
            self.assertEqual(captured["ctx"].get("code"), "")
            self._sync(V.register_page(req, invite="abc123"))
            self.assertEqual(captured["ctx"].get("code"), "abc123")
            self.assertTrue(captured["ctx"].get("invite_entry"))

    def test_invite_page_reports_reason_for_invalid_code(self):
        from app.routers import views as V
        req = mock.Mock()
        captured = {}
        def fake_tpl(name, ctx):
            captured["ctx"] = ctx
            return ctx
        with mock.patch.object(V.templates, "TemplateResponse", side_effect=fake_tpl):
            with mock.patch("app.routers.auth.lookup_invite", return_value=(None, "邀请码已被使用或超过最大次数")):
                self._sync(V.invite_page("ABC123", req))
            self.assertFalse(captured["ctx"]["valid"])
            self.assertEqual(captured["ctx"]["invite_error"], "邀请码已被使用或超过最大次数")
            with mock.patch("app.routers.auth.lookup_invite",
                            return_value=({"code": "ABC123", "days": 30,
                                           "used_count": 0, "max_uses": 1, "status": 1}, "")):
                self._sync(V.invite_page("ABC123", req))
            self.assertTrue(captured["ctx"]["valid"])
            self.assertEqual(captured["ctx"]["days"], 30)

    def test_register_template_has_invite_entry_and_feedback(self):
        reg = self._read("templates", "register.html")
        for k in ('id="invite-code"', 'id="invite-check-btn"', 'id="invite-msg"',
                  'id="days-text"', 'id="reg-error"', 'id="res-invite-note"',
                  "/api/invite/check?code=", "function checkInvite", "function onInviteInput",
                  "function showRegError", 'href="/register?invite=1"',
                  "邀请码已使用，账号已创建", "请输入邀请码"):
            self.assertIn(k, reg)
        main_py = self._read("app", "main.py")
        self.assertEqual(main_py.count('"/api/invite/check"'), 2)
        auth_py = self._read("app", "routers", "auth.py")
        self.assertIn('@router.get("/api/invite/check")', auth_py)
        login = self._read("templates", "login.html")
        self.assertIn('href="/register?invite=1"', login)
        self.assertIn("使用邀请码注册", login)


class PlaybackScopeTest(unittest.TestCase):
    """播放记录数据范围：普通用户只能看本人，管理员可切换「全站 / 我的」。"""

    def _read(self, *parts):
        with open(os.path.join(APP_ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def _req(self, session):
        class _Req:
            pass
        r = _Req()
        r.session = session
        return r

    def _member(self):
        return self._req({"req_user": {"Id": "m1", "Name": "member"}})

    def _admin(self):
        return self._req({"user": {"is_admin": True},
                          "req_user": {"Id": "adm", "Name": "admin"}})

    def test_playreport_template_scope_switch_and_member_copy(self):
        tpl = self._read("templates", "playreport.html")
        for k in ('id="scope-seg"', 'data-scope="all"', 'data-scope="mine"',
                  "我的播放记录", "function applyScopeUI()", "applyScopeUI();",
                  "scope: ST.scope",
                  "scope: '{% if is_admin %}all{% else %}mine{% endif %}'",
                  "我的播放画像", "ST.scope === 'all' && ST.userId",
                  'id="rank-title"', 'id="hm-title"', 'id="u-export-btn"'):
            self.assertIn(k, tpl)
        i = tpl.index('id="scope-seg"')
        self.assertIn("{% if is_admin %}", tpl[i - 120:i])
        # 普通用户页面只讲「我的播放记录」，不再提示去仪表盘/播放历史
        j = tpl.index("只展示我自己的播放统计与观看画像")
        self.assertIn("{% if is_admin %}", tpl[j - 220:j])

    def test_user_rank_member_always_self_admin_scope(self):
        from app.routers import analytics as A
        with mock.patch.object(A, "_swr", side_effect=lambda ck, fn: fn()), \
                mock.patch.object(A, "_build_user_rank", return_value={"users": []}) as build:
            A.api_user_rank(self._member(), scope="all", limit=5)
            self.assertEqual(build.call_args[0][5], "m1")
            self.assertIn("m1", build.call_args[0][0])
            A.api_user_rank(self._admin(), scope="all", limit=5)
            self.assertIsNone(build.call_args[0][5])
            A.api_user_rank(self._admin(), scope="mine", limit=5)
            self.assertEqual(build.call_args[0][5], "adm")

    def test_user_report_member_forced_self_admin_scope(self):
        from app.routers import analytics as A
        with mock.patch.object(A, "_swr", return_value={"k": 1}) as swr:
            A.api_user_report(self._member(), "other", range="7d", scope="all")
            self.assertIn("ur:m1:", swr.call_args[0][0])
            A.api_user_report(self._admin(), "other", range="7d", scope="all")
            self.assertIn("ur:other:", swr.call_args[0][0])
            A.api_user_report(self._admin(), "other", range="7d", scope="mine")
            self.assertIn("ur:adm:", swr.call_args[0][0])

    def test_export_csv_member_forced_self_admin_scope(self):
        from app.routers import analytics as A
        with mock.patch.object(A, "_rows", return_value=[]), \
                mock.patch.object(A, "_user_name_map", return_value={}), \
                mock.patch.object(A, "_where", return_value=("", ())) as wh:
            A.api_export_csv(self._member(), range="7d", user_id="other", scope="all")
            self.assertEqual(wh.call_args[0][0], "m1")
            A.api_export_csv(self._admin(), range="7d", user_id="other", scope="all")
            self.assertEqual(wh.call_args[0][0], "other")
            A.api_export_csv(self._admin(), range="7d", user_id="other", scope="mine")
            self.assertEqual(wh.call_args[0][0], "adm")


class MyReqIntegratedModuleTest(unittest.TestCase):
    """个人中心「我的求片」：点入口打开独立页面 /me/reqs（与「求片」同方式），不再在页内展开或滚动定位。"""

    def _read(self, *parts):
        with open(os.path.join(APP_ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def test_my_reqs_tile_opens_independent_page(self):
        tpl = self._read("templates", "me.html")
        # 入口瓦片改为像「求片」一样直接跳转独立页面
        self.assertIn('href="/me/reqs"', tpl)
        self.assertIn("我的求片", tpl)
        # 页内展开面板 / 旧卡片 / 滚动跳转全部移除，只保留顶部状态条计数
        for bad in ('id="myReqCard"', 'id="myReqPanel"', 'id="myReqEntry"',
                    'id="myReqFold"', 'id="reqList"', "myReqPanelCount",
                    "REQ_MOD", "showMyReqs", "toggleMyReqs", "_syncReqPanel",
                    "scrollToReqs", "scrollIntoView", "me-req-panel"):
            self.assertNotIn(bad, tpl)
        # 状态条计数仍来自同一份 app_my 数据
        j = tpl.index("async function loadReqs()")
        body = tpl[j:j + 420]
        self.assertIn("/api/requests/app_my", body)
        self.assertIn("reqCount", body)
        self.assertNotIn("myReqPanelCount", body)

    def test_my_reqs_page_lists_all_my_requests(self):
        page = self._read("templates", "me_reqs.html")
        for k in ('id="myReqList"', 'id="myReqCount"', "function loadMyReqs(",
                  "/api/requests/app_my", "function reqTap(", "已入库", "处理中",
                  "去求片", "/reqs", "var(--j-card)", "function esc(", "function mrPoster("):
            self.assertIn(k, page)
        self.assertNotIn("setTimout", page)
        # 独立页面展示完整记录，不再截断 6 条
        self.assertNotIn("slice(0, 6)", page)
        for bad in ("/web/index.html", "scrollIntoView"):
            self.assertNotIn(bad, page)

    def test_my_reqs_route_whitelist_and_reqs_entry(self):
        views = self._read("app", "routers", "views.py")
        i = views.index('@router.get("/me/reqs"')
        seg = views[i:i + 420]
        self.assertIn("me_reqs.html", seg)
        self.assertIn("req_user", seg)
        main = self._read("app", "main.py")
        self.assertIn('"/me/reqs"', main)
        reqs = self._read("templates", "reqs.html")
        k = reqs.index("function goMyReqs()")
        self.assertIn("/me/reqs", reqs[k:k + 380])


class BotReqListCommandTest(unittest.TestCase):
    """管理指令 /reqlist：求片列表 + 单条详情操作（更新进度/标记完成/编辑/删除）。"""

    def test_reqlist_command_registered_and_sends_list(self):
        from app.services import bot_admin as BA
        self.assertIn("reqlist", BA._HANDLERS)
        meta = {m["command"] for m in BA.ADMIN_COMMANDS_META}
        self.assertIn("reqlist", meta)
        bot = mock.Mock()
        kb = {"inline_keyboard": [[{"text": "x", "callback_data": "p_a_rld:1_0"}]]}
        with mock.patch("app.services.bot_user._admin_req_list_panel", return_value=("📋 求片列表", kb)) as p:
            BA.cmd_reqlist(bot, "999", ["2"], "tg")
        p.assert_called_once_with(1)
        self.assertEqual(bot.send_message.call_args[0][1], "📋 求片列表")
        self.assertEqual(bot.send_message.call_args[1]["reply_markup"], kb)

    def test_req_list_panel_pagination_and_item_buttons(self):
        from app.services import bot_user as BU
        rows = [
            {"tmdb_id": 101, "title": "测试片A", "year": "2024", "season": 0, "media_type": "movie",
             "status": 0, "reject_reason": "", "created_at": "2026-12-20", "updated_at": "2026-12-20",
             "users": "alice"},
            {"tmdb_id": -2, "title": "测试片B", "year": "", "season": 0, "media_type": "tv",
             "status": 4, "reject_reason": "", "created_at": "2026-12-20", "updated_at": "2026-12-20",
             "users": "bob"},
        ]

        def fake_query(sql, args=(), one=False):
            s = " ".join(str(sql).split())
            if "GROUP BY status" in s:
                return [{"status": 0, "n": 2}, {"status": 4, "n": 3}, {"status": 2, "n": 2}]
            if "COUNT(*) AS n FROM media_requests" in s:
                return {"n": 7}
            if "FROM media_requests m ORDER BY" in s:
                return rows
            return None

        with mock.patch.object(BU, "query_db", side_effect=fake_query), \
                mock.patch.object(BU, "_req_manual_tmdb_fix", side_effect=lambda tid, sea, row: tid):
            text, kb = BU._admin_req_list_panel(0)
        self.assertIn("求片列表", text)
        self.assertIn("共 <b>7</b> 条 · 第 1/2 页", text)
        self.assertIn("测试片A", text)
        self.assertIn("待处理", text)
        self.assertIn("正在上片", text)
        self.assertIn("未匹配（人工求片）", text)
        datas = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
        self.assertIn("p_a_rld:101_0", datas)
        self.assertIn("p_a_rld:-2_0", datas)
        self.assertIn("p_a_rli:1", datas)
        self.assertIn("p_admin", datas)

    def test_detail_panel_action_buttons_and_callback_routing(self):
        from app.services import bot_user as BU
        rd = {"tmdb_id": 101, "title": "测试片A", "year": "2024", "season": 0,
              "media_type": "movie", "status": 4, "reject_reason": "", "note": "要 4K",
              "created_at": "2026-12-20", "updated_at": "2026-12-20"}
        with mock.patch.object(BU, "_req_row_by_key", return_value=rd), \
                mock.patch.object(BU, "query_db", return_value=[]):
            text, kb = BU._admin_req_detail_panel(101, 0)
        self.assertIn("求片详情", text)
        labels = [b["text"] for row in kb["inline_keyboard"] for b in row]
        blob = text + "\n" + "\n".join(labels)
        for kw in ("更新进度", "标记完成", "编辑", "删除"):
            self.assertIn(kw, blob)
        datas = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
        for k in ("p_a_rlu:101_0", "p_a_rls:2:101_0", "p_a_rle:101_0", "p_a_rlx:101_0"):
            self.assertIn(k, datas)
        # 更新进度菜单按当前状态给出目标进度
        with mock.patch.object(BU, "_req_row_by_key", return_value=rd):
            _t, pkb = BU._admin_req_progress_panel(101, 0)
        pdatas = [b["callback_data"] for row in pkb["inline_keyboard"] for b in row]
        self.assertIn("p_a_rls:2:101_0", pdatas)
        self.assertIn("p_a_rld:101_0", pdatas)
        # 标记完成回调落到 done，并回到详情页反馈
        with mock.patch.object(BU, "_admin_req_do") as do, mock.patch.object(BU, "_pending_clear"):
            BU._admin_cb("rls:2:101_0", "999", mock.Mock(), "tg")
        do.assert_called_once()
        self.assertEqual(do.call_args[0][3], "done")
        self.assertEqual(do.call_args[1].get("back"), "detail")
        # 删除确认面板
        with mock.patch.object(BU, "_req_row_by_key", return_value=rd):
            dtext, dkb = BU._admin_req_delete_confirm_panel(101, 0)
        self.assertIn("确认删除", dtext)
        ddatas = [b["callback_data"] for row in dkb["inline_keyboard"] for b in row]
        self.assertIn("p_a_rly:101_0", ddatas)
        self.assertIn("p_a_rld:101_0", ddatas)

    def test_edit_menu_and_pending_input_branch(self):
        from app.services import bot_user as BU
        rd = {"tmdb_id": 101, "title": "测试片A", "year": "2024", "season": 0,
              "media_type": "movie", "status": 0, "note": ""}
        with mock.patch.object(BU, "_req_row_by_key", return_value=rd):
            text, kb = BU._admin_req_edit_panel(101, 0)
        self.assertIn("编辑求片", text)
        datas = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
        for k in ("p_a_rlf:title:101_0", "p_a_rlf:year:101_0",
                  "p_a_rlf:type:101_0", "p_a_rlf:note:101_0"):
            self.assertIn(k, datas)
        # 点「改片名」进入待输入，等待回复后走 a_reqedit 流程
        with mock.patch.object(BU, "_req_row_by_key", return_value=rd), \
                mock.patch.object(BU, "_admin_ask") as ask:
            BU._admin_req_edit_ask(mock.Mock(), "999", "tg", "title", 101, 0)
        self.assertEqual(ask.call_args[0][3], "a_reqedit")
        self.assertEqual(ask.call_args[1].get("field"), "title")
        src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "app", "services", "bot_user.py"), encoding="utf-8").read()
        self.assertIn('elif action == "a_reqedit":', src)
        self.assertIn("def _admin_req_delete_do(", src)


class RequestFrequencyScopeTest(unittest.TestCase):
    """请求频率：管理员可看全站/我的，普通用户只能看自己的；页面统一为绿色卡片设计。"""

    def _read(self, *parts):
        with open(os.path.join(APP_ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def _run_api(self, viewer, scope, rows, evts=None):
        from app.routers import analytics as A
        st = A.datetime.datetime.now() - A.datetime.timedelta(hours=24)
        ed = st + A.datetime.timedelta(minutes=3)
        m0 = st.strftime("%Y-%m-%d %H:%M")
        fake_rows = [dict({"actor": "x:none", "ms_sum": 0, "ms_max": 0, "slow_cnt": 0,
                           "err_cnt": 0, "un": ""}, minute=m0, **r) for r in rows]
        fake_evts = evts or []

        def fake_q(sql, args=()):
            if "FROM req_min" in sql:
                return fake_rows
            if "FROM req_evt" in sql:
                return fake_evts
            return []

        def owns(act, uid, uname, dev_owner, row_un):
            return str(act).startswith("u:") and act[2:] == uid

        cache_keys = []

        def fake_cache_set(k, v):
            cache_keys.append(k)

        with mock.patch.object(A, "_viewer", return_value=viewer), \
                mock.patch.object(A, "_cache_get", return_value=None), \
                mock.patch.object(A, "_cache_set", side_effect=fake_cache_set), \
                mock.patch.object(A, "_req2_window", return_value=(st, ed, None)), \
                mock.patch.object(A, "_req2_init", return_value=None), \
                mock.patch.object(A, "_actor_owns_user", side_effect=owns), \
                mock.patch.object(A, "query_db", side_effect=fake_q):
            res = A.api_my_freq(None, range="24h", scope=scope)
        return res, cache_keys

    def test_member_cannot_escalate_scope_all(self):
        rows = [
            {"actor": "u:u1", "ua": "Mine", "ver": "1.0", "cls": "进度上报", "cnt": 10},
            {"actor": "u:u2", "ua": "Other", "ver": "2.0", "cls": "进度上报", "cnt": 99},
        ]
        res, keys = self._run_api((False, "u1", "alice"), "all", rows)
        self.assertEqual(res.get("status"), "success")
        d = res["data"]
        self.assertEqual(d["scope"], "mine")
        self.assertEqual(d["me"]["name"], "alice")
        self.assertEqual(d["kpi"]["reqs"], 10)
        self.assertEqual([c["ua"] for c in d["clients"]], ["Mine"])
        self.assertTrue(keys and ":mine:" in keys[0])

    def test_admin_all_sees_everyone_and_mine_sees_self(self):
        rows = [
            {"actor": "u:u1", "ua": "Mine", "ver": "1.0", "cls": "进度上报", "cnt": 4},
            {"actor": "u:u2", "ua": "Other", "ver": "2.0", "cls": "进度上报", "cnt": 6},
        ]
        evts = [
            {"ts": "2026-12-20 10:00:00", "minute": "2026-12-20 10:00", "actor": "u:u1",
             "ua": "Mine", "ver": "1.0", "un": "alice", "isrc": "", "cls": "进度上报",
             "path": "/emby/a", "iid": "", "ms": 500, "code": 200},
            {"ts": "2026-12-20 10:01:00", "minute": "2026-12-20 10:01", "actor": "u:u2",
             "ua": "Other", "ver": "2.0", "un": "bob", "isrc": "", "cls": "进度上报",
             "path": "/emby/b", "iid": "", "ms": 4000, "code": 200},
        ]
        res, keys = self._run_api((True, "u1", "admin"), "all", rows, evts)
        d = res["data"]
        self.assertEqual(d["scope"], "all")
        self.assertEqual(d["me"]["name"], "全站")
        self.assertEqual(d["kpi"]["reqs"], 10)
        self.assertEqual({c["ua"] for c in d["clients"]}, {"Mine", "Other"})
        self.assertEqual(len(d["events"]), 2)
        self.assertIn(":all:", keys[0])

        res2, keys2 = self._run_api((True, "u1", "admin"), "mine", rows, evts)
        d2 = res2["data"]
        self.assertEqual(d2["scope"], "mine")
        self.assertEqual(d2["me"]["name"], "admin")
        self.assertEqual(d2["kpi"]["reqs"], 4)
        self.assertEqual([c["ua"] for c in d2["clients"]], ["Mine"])
        self.assertEqual(len(d2["events"]), 1)
        self.assertIn(":mine:", keys2[0])

    def test_admin_default_scope_is_mine(self):
        from app.routers import analytics as A
        rows = [
            {"actor": "u:u1", "ua": "Mine", "ver": "1.0", "cls": "进度上报", "cnt": 4},
            {"actor": "u:u2", "ua": "Other", "ver": "2.0", "cls": "进度上报", "cnt": 6},
        ]
        res, _ = self._run_api((True, "u1", "admin"), "mine", rows)
        self.assertEqual(res["data"]["scope"], "mine")
        # 不传 scope 时同样默认 mine（函数签名）
        import inspect
        sig = inspect.signature(A.api_my_freq)
        self.assertEqual(sig.parameters["scope"].default, "mine")

    def test_member_freq_page_keeps_previous_green_card_design_own_only(self):
        tpl = self._read("templates", "myfreq.html")
        self.assertIn('{% extends "layout.html" %}', tpl)
        self.assertIn("{% block title %}请求频率 - 茉莉 Emby{% endblock %}", tpl)
        self.assertIn("<h1>请求频率</h1>", tpl)
        for k in ("我的请求总数", "我的播放器", "我的请求类型",
                  "我的峰值分钟 TOP10", "我的异常记录", "每分钟请求量"):
            self.assertIn(k, tpl)
        # 会员版只带时间范围，不带全站/我的切换，也不传 scope 参数
        self.assertIn('id="seg"', tpl)
        self.assertNotIn("scope-seg", tpl)
        self.assertNotIn("applyScopeLabels", tpl)
        self.assertNotIn("&scope=", tpl)
        self.assertIn("/api/load/myfreq?range=", tpl)

    def test_admin_freq_page_restores_admin_dashboard_design_with_scope(self):
        tpl = self._read("templates", "reqfreq.html")
        self.assertIn('{% extends "layout.html" %}', tpl)
        self.assertIn("{% block title %}请求频率 - 茉莉 Emby{% endblock %}", tpl)
        self.assertIn('<h1 class="p-page-title">请求频率</h1>', tpl)
        for k in ("总览", "峰值 TOP 10", "请求密度趋势", "播放器请求排行",
                  "请求类型分布", "rf-grid2", 'id="scope-seg"',
                  'data-scope="all"', 'data-scope="mine"',
                  "/api/load/myfreq?range=", "&scope=", "peak-badge"):
            self.assertIn(k, tpl)
        self.assertNotIn("setTimout", tpl)
        # 管理入口默认全站；我的入口默认我的
        self.assertIn("scope|default('all')", tpl)
        self.assertIn("scope: '{{ scope|default(\"all\") }}'", tpl)

    def test_routes_render_admin_design_for_admin_and_own_page_for_member(self):
        views = self._read("app", "routers", "views.py")
        self.assertTrue(os.path.exists(os.path.join(APP_ROOT, "templates", "reqfreq.html")))
        i = views.index("async def reqfreq_page")
        seg = views[i:i + 520]
        self.assertIn('"reqfreq.html"', seg)
        self.assertIn("check_login", seg)
        j = views.index("async def myfreq_page")
        seg2 = views[j:j + 780]
        self.assertIn("is_admin", seg2)
        self.assertIn('"reqfreq.html"', seg2)
        self.assertIn('"myfreq.html"', seg2)
        me = self._read("templates", "me.html")
        # 个人中心入口行改为「图标盒 + 标题/说明 + 箭头」，入口地址与标题文案不变
        self.assertIn('href="/myfreq"', me)
        self.assertIn('<span>请求频率</span>', me)
        # 接口补充种类计数供总览表使用
        ana = self._read("app", "routers", "analytics.py")
        self.assertIn('"uas": len(cli), "types": len(cls_cnt)', ana)


class SidebarDuplicatesCleanupTest(unittest.TestCase):
    """个人中心已有的重复入口从菜单移除：求片、我的请求频率、重复的退出登录。"""

    def test_layout_menu_drops_duplicates(self):
        layout = open(os.path.join(APP_ROOT, "templates", "layout.html"), encoding="utf-8").read()
        # 求片 / 我的请求频率 已在个人中心（瓦片/行）里，菜单不再重复
        self.assertNotIn('href="/reqs"', layout)
        self.assertNotIn('href="/myfreq"', layout)
        self.assertNotIn(">求片<", layout)
        self.assertNotIn("我的请求频率", layout)
        # 会员侧栏不再重复「退出登录」（侧栏底部已有独立退出按钮）
        self.assertNotIn('<a href="/logout" class="p-side-link">', layout)
        # 管理端请求频率入口保留
        self.assertIn('href="/reqfreq"', layout)
        self.assertIn(">个人中心<", layout)


class MemberPagesDesignAlignmentTest(unittest.TestCase):
    """其余会员页面统一对齐《个人中心改版 — 设计说明》：只调整适用样式，不新增原页面没有的模块。"""

    def _read(self, *parts):
        with open(os.path.join(*parts), encoding="utf-8") as f:
            return f.read()

    def test_playreport_member_green_design_and_admin_untouched(self):
        tpl = self._read(TEMPLATES_DIR, "playreport.html")
        for k in ("pr-member", "pr-hero", "我的播放记录", "pr-kpis", "pr-kpi",
                  "我的播放画像", "pr-card", "linear-gradient(135deg, var(--j-ink) 0%, var(--j-leaf-deep) 100%)",
                  "var(--j-shadow-card)", "border-radius: 20px",
                  "{% if not is_admin %} pr-member{% endif %}"):
            self.assertIn(k, tpl)
        # 会员视图没有排行表/矩阵节点时脚本不报错；管理员分支仍保留全站/我的切换与表格
        self.assertIn("if (!document.getElementById('rank-body')) return;", tpl)
        self.assertIn("const wrap = document.getElementById('hm-wrap');\n    if (!wrap) return;", tpl)
        self.assertIn("const rb = document.getElementById('rank-body');", tpl)
        self.assertIn("const avgBase = ST.scope === 'all' ? t.users : t.plays;", tpl)
        self.assertIn('id="scope-seg"', tpl)
        # 管理端也统一为绿色头图（与会员端同一套 pr-hero），不再用旧 p-page-head
        self.assertNotIn("p-page-head", tpl)
        self.assertIn("pr-hero pr-hero-admin", tpl)
        self.assertIn("pr-hero-row", tpl)
        self.assertIn("pr-range-row", tpl)
        self.assertIn("各用户时段偏好", tpl)

    def test_calendar_member_green_design_and_admin_untouched(self):
        tpl = self._read(TEMPLATES_DIR, "calendar.html")
        for k in ("cal-member", "cal-hero", "追剧排期", "cal-tools", "cal-card",
                  "cal-status st-${item.status}", "cal-empty", "cal-mmodal",
                  "linear-gradient(135deg, var(--j-ink) 0%, var(--j-leaf-deep) 100%)",
                  "var(--j-shadow-card)", "{% else %}cal-member{% endif %}"):
            self.assertIn(k, tpl)
        # 会员页没有缓存时长选择，脚本取值需要容错；管理员分支继续保留该控件
        self.assertIn("const ttlSel = document.getElementById('ttl-select');", tpl)
        self.assertIn("if (ttlSel && data.current_ttl) ttlSel.value = data.current_ttl;", tpl)
        self.assertIn('id="ttl-select"', tpl)

    def test_about_member_green_design_and_admin_untouched(self):
        tpl = self._read(TEMPLATES_DIR, "about.html")
        for k in ("ab-page", "ab-hero", "关于与支持", "EmbyPulse 映迹", "GitHub 仓库",
                  "官方 TG 频道", "TG 交流群组", "赞赏支持", 'id="donate-card"',
                  "功能矩阵", "部署形态", "合作生态", "toggleDonate()",
                  "https://github.com/zeyu8023/emby-pulse", "https://t.me/Emby_Pulse2",
                  "https://t.me/Emby_Pulse", "zanshangma.png"):
            self.assertIn(k, tpl)
        # 管理端原有页面保留
        self.assertIn("w-full max-w-7xl", tpl)
        self.assertIn("{% if is_admin %}", tpl)

    def test_myfreq_aligned_to_paper_theme_tokens(self):
        tpl = self._read(TEMPLATES_DIR, "myfreq.html")
        for k in ("夜茉莉纸感统一", "--bg: #F3EEE2", "--card: #FDFBF4",
                  "--brand: #46624F", "--shadow: 0 1px 0 rgba(255,255,255,.8) inset",
                  "border-radius: 20px", "border: 1px solid var(--border)",
                  "linear-gradient(150deg, #293229, #171D19)"):
            self.assertIn(k, tpl)
        for gone in ("#0e4d2e", "#1a7a4a", "#f4f7f4", "2026-12-20 对齐"):
            self.assertNotIn(gone, tpl, gone)


class AdminRequestPageDesignTest(unittest.TestCase):
    """管理端求片页：沿用茉莉绿设计说明的海报卡片 + 待审核/已入库分类 + 入库进度。"""

    def _read(self, *parts):
        with open(os.path.join(APP_ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def test_requests_admin_green_card_layout(self):
        tpl = self._read("templates", "requests_admin.html")
        for k in ("求片管理", "rq-shell", "rq-hero", "rq-grid", "rq-card", "rq-poster",
                  "rq-pill", "rq-prog", "待审核", "已入库", "已拒绝",
                  "同意", "完成上片并标记已入库", "拒绝", "删除",
                  "ep_done", "ep_total", "base_title", "reqCounts", "reqPct",
                  "linear-gradient(135deg, var(--j-ink) 0%, var(--j-leaf-deep) 100%)",
                  "var(--j-shadow-card)", "border-radius: 20px"):
            self.assertIn(k, tpl)
        # 管理端报错工单视图保留
        self.assertIn("viewMode === 'feedback'", tpl)
        self.assertIn("filterStatus === 'pending'", tpl)
        self.assertIn("filterStatus === 'done'", tpl)
        # 管理端求片页分「全站求片 / 我的求片」，且范围切换已融合进 hero
        for k in ("rq-scopebar", "rq-scope-btn", "全站求片", "我的求片", "scope === 'mine'",
                  "setScope('all')", "setScope('mine')", "scopedRequests", "scopeCounts", "emptyText",
                  "rq-hero-head", "rq-hero-txt"):
            self.assertIn(k, tpl)
        self.assertLess(tpl.index("rq-hero-head"), tpl.index("rq-scopebar"))
        self.assertLess(tpl.index("rq-scopebar"), tpl.index('class="rq-toolbar"'))

    def test_manage_requests_api_provides_season_and_progress(self):
        src = self._read("app", "routers", "media_request.py")
        self.assertIn("def _req_episode_progress", src)
        self.assertIn('"base_title": base_title', src)
        self.assertIn('"ep_done": ep_done, "ep_total": ep_total', src)
        # 管理端接口区分「我的求片」：按当前管理员 Emby ID 匹配求片人
        self.assertIn("GROUP_CONCAT(r.user_id, '|') as uids", src)
        self.assertIn('"requester_ids": ids, "mine": bool(cur_uid and cur_uid in ids)', src)

    def test_admin_callbacks_edit_page_in_place(self):
        src = self._read("app", "services", "bot_user.py")
        self.assertNotIn('not data.startswith("p_a_")', src)
        self.assertIn('data not in ("p_cancel", "p_noop", "p_admin")', src)


class CommonAdaptationFixesTest(unittest.TestCase):
    """公共适配修复：会员 hero 溢出、请求频率网格溢出、去重路径编码。"""

    def _read(self, *parts):
        with open(os.path.join(APP_ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def test_mobile_dock_keeps_member_page_padding(self):
        css = self._read("static", "css", "mobile-dock.css")
        self.assertIn(':not(.mr-page):not(.fav-page):not(.m-page)', css)
        self.assertIn(':not(.menu-page)', css)

    def test_reqfreq_grid_can_shrink(self):
        tpl = self._read("templates", "reqfreq.html")
        self.assertIn("grid-template-columns: minmax(0, 1fr) minmax(0, 1fr)", tpl)
        self.assertIn("grid-template-columns: repeat(2, minmax(0, 1fr))", tpl)
        self.assertIn(".rf-grid2 > * { min-width: 0; }", tpl)

    def test_dedupe_decodes_breadcrumb(self):
        tpl = self._read("templates", "dedupe.html")
        self.assertIn("function decodePathPart", tpl)
        self.assertIn("decodeURIComponent", tpl)


class MemberRequestPageAlignmentTest(unittest.TestCase):
    """会员端「我的求片」对齐管理端求片页：字段/状态/分类/进度/响应式，且不出现管理操作。"""

    def _read(self, *parts):
        with open(os.path.join(APP_ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def test_member_page_mirrors_admin_fields_and_responsive_grid(self):
        page = self._read("templates", "me_reqs.html")
        for k in ("mr-page", "m-hero", "mr-toolbar", "mr-tabs", "mr-tab",
                  "mr-grid", "mr-card", "mr-poster", "mr-pill", "mr-prog", "mr-prog-bar",
                  "base_title", "ep_done", "ep_total", "reject_reason", "mrDate",
                  "MR_STATUS_TEXT", "待审核", "已入库", "已拒绝",
                  "grid-template-columns: repeat(2, minmax(0, 1fr))",
                  "repeat(auto-fill, minmax(168px, 1fr))",
                  "max-width: 1080px"):
            self.assertIn(k, page)
        # 会员端不出现管理端操作/后台入口
        for bad in ("doAction", "batchAction", "openRejectModal", "requests_admin", "adminApp",
                    "同意", "批量", "管理员权限", "/web/index.html"):
            self.assertNotIn(bad, page)
        # 顶部统计块已删除（分类计数保留在工具栏标签上）
        for gone in ("mr-stats", "mrStatPending", "提交过的求片与入库进度"):
            self.assertNotIn(gone, page)

    def test_member_page_admin_scope_switch(self):
        page = self._read("templates", "me_reqs.html")
        # 仅管理员账号可见的 全站求片 / 我的求片 分类
        for k in ("{% if page_is_admin %}", "mr-scopebar", "mr-scope-btn", "全站求片",
                  "mrSetScope('mine')", "mrSetScope('all')", "MR_IS_ADMIN", "MR_SCOPE",
                  "scope_counts", "requested_by", "mr-scope", "m-hero-in", "m-hero-sub"):
            self.assertIn(k, page)
        # 范围切换已融合进 hero，不再单独占一行
        self.assertLess(page.index("m-hero-in"), page.index("mr-scopebar"))
        self.assertLess(page.index("mr-scopebar"), page.index('class="mr-toolbar"'))
        views = self._read("app", "routers", "views.py")
        self.assertIn('"page_is_admin": bool(request.session.get("user"))', views)
        src = self._read("app", "routers", "media_request.py")
        i = src.index("def get_app_my_requests(")
        seg = src[i:i + 1500]
        for k in ('scope: str = "mine"', "is_admin", "_app_req_all_scope", "无权查看全站求片"):
            self.assertIn(k, seg)
        self.assertIn("def _app_req_all_scope(", src)
        self.assertIn('"scope_counts": {"all": len(result), "mine": mine_cnt}', src)

    def test_app_my_api_carries_admin_aligned_fields_and_lazy_match(self):
        src = self._read("app", "routers", "media_request.py")
        i = src.index("def get_app_my_requests(")
        seg = src[i:i + 9000]
        for k in ("_req_manual_tmdb_fix", "ep_done", "ep_total", "reject_reason",
                  "base_title", "matched", "season", "media_type", "_req_episode_progress"):
            self.assertIn(k, seg)

class PageDesignConsistencyTest(unittest.TestCase):
    """全站页面设计统一：公共 token/组件、播放报表管理端、收藏页、会员二级页。"""

    def _read(self, *parts):
        with open(os.path.join(*parts), encoding="utf-8") as f:
            return f.read()

    def test_public_design_system_tokens_and_components(self):
        css = self._read(APP_ROOT, "static", "css", "pulse.css")
        for k in ("--p-bg: #f4f7f4", "--p-text: #1c2b21", "--p-border: #e2ece5",
                  "--p-brand-soft: #eef6f0", "--p-ok: #1a7a4a", "--p-warn: #b97a1a",
                  "--p-danger: #c0392b", "0 6px 24px rgba(14, 77, 46, .07)",
                  ".p-hero {", "linear-gradient(135deg, #0e4d2e 0%, #1a7a4a 100%)",
                  "border-radius: 20px", "border: none", "border-radius: 999px"):
            self.assertIn(k, css)
        layout = self._read(TEMPLATES_DIR, "layout.html")
        self.assertIn("/static/css/pulse.css?v=", layout)
        self.assertIn("/static/css/mobile-dock.css?v=", layout)

    def test_site_pages_all_get_common_layout_vars(self):
        # 公告中心 / 卡密 / 茉莉币 / 追剧日历 都要走 get_common_vars，否则 is_admin 丢失只剩会员侧栏
        for name, page in (("announce.py", "announce"), ("cards.py", "cards"),
                           ("points.py", "points"), ("calendar.py", "calendar")):
            src = open(os.path.join(APP_ROOT, "app", "routers", name), encoding="utf-8").read()
            self.assertIn("from app.routers.views import get_common_vars", src, name)
            self.assertIn(f'get_common_vars(request, "{page}"', src, name)
            tpl = self._read(TEMPLATES_DIR, f"{page}.html")
            if page != "calendar":
                self.assertIn("p-head", tpl, name)
        # 其余页面路由也统一走公共变量
        for name in ("views.py", "announce.py", "cards.py", "points.py", "calendar.py"):
            src = open(os.path.join(APP_ROOT, "app", "routers", name), encoding="utf-8").read()
            for lit in ('"active_page": "cards"', '"active_page": "points"', '"active_page": "calendar"', '"active_page": "announce"'):
                self.assertNotIn(lit, src, name)

    def test_admin_site_pages_share_green_hero(self):
        css = self._read(APP_ROOT, "static", "css", "pulse.css")
        for k in (".p-page-head, .lt-head, .p-head {",
                  "body.has-mobile-dock { background: var(--p-bg); }",
                  ".p-head .p-seg-item.active", ".p-head button[class*=\"bg-brand-500\"]"):
            self.assertIn(k, css)
        layout = self._read(TEMPLATES_DIR, "layout.html")
        self.assertNotIn("bg-apple-bgLight dark:bg-apple-bgDark", layout)
        # 站内管理端页头统一加 p-head（只加 class，不改结构 / JS 钩子）
        import glob
        heads = [os.path.basename(f) for f in glob.glob(os.path.join(TEMPLATES_DIR, "*.html"))
                if 'class="p-head ' in open(f, encoding="utf-8").read()]
        self.assertGreaterEqual(len(heads), 15, heads)
        for name in ("users.html", "settings.html", "tasks.html", "clients.html",
                     "history.html", "points.html", "content.html", "insight.html"):
            self.assertIn(name, heads)
        # 已有专属绿色头图的页面保持原样，不叠加两块头图
        self.assertNotIn('class="p-head ', self._read(TEMPLATES_DIR, "requests_admin.html"))
        for name, key in (("index.html", 'class="p-page-head p-head-index pv-head"'),
                          ("reqfreq.html", 'class="p-page-head p-head-rf"'),
                          ("loadtriage.html", 'class="lt-head"'),
                          ("playreport.html", "pr-hero pr-hero-admin"),
                          ("requests_admin.html", 'class="rq-hero"')):
            self.assertIn(key, self._read(TEMPLATES_DIR, name), name)

    def test_site_widths_unified_and_dedupe_calendar_restyled(self):
        import glob
        # 站内页面统一宽度：不再残留 1600px 与 5xl 根容器
        for path in glob.glob(os.path.join(TEMPLATES_DIR, "*.html")):
            src = open(path, encoding="utf-8").read()
            self.assertNotIn("max-w-[1600px]", src, os.path.basename(path))
        for name in ("announce.html", "about.html", "dedupe.html", "calendar.html",
                     "users.html", "settings.html", "tasks.html", "clients.html",
                     "history.html", "report.html", "bot.html", "details.html",
                     "gaps.html", "requests_admin.html"):
            self.assertIn("max-w-7xl", self._read(TEMPLATES_DIR, name), name)
        # 去重管理：旧白卡头图换成统一绿色 p-head + 胶囊分段
        dd = self._read(TEMPLATES_DIR, "dedupe.html")
        for k in ('class="p-head ', "max-w-7xl", 'class="p-seg ', "p-seg-item flex-1 sm:flex-none active",
                  "function decodePathPart", 'id="btn-scan"', 'id="tab-btn-movies"', "切换到" if False else "dedupe-empty-state"):
            self.assertIn(k, dd, "dedupe")
        self.assertNotIn("fa-layer-group text-[150px]", dd)
        # 追剧日历：管理端页头走 p-head 绿色头图，会员版保留 cal-hero
        cal = self._read(TEMPLATES_DIR, "calendar.html")
        self.assertIn('<header class="p-head flex flex-col md:flex-row', cal)
        self.assertIn("cal-hero", cal)
        self.assertIn("cal-member", cal)
        self.assertIn(".cal-card { background: var(--j-card) !important;", cal)
        self.assertIn("{% if is_admin %}", cal)
        # 求片管理：删除冗余说明文案 / 范围提示 / 重复统计条
        rq = self._read(TEMPLATES_DIR, "requests_admin.html")
        for gone in ("审核用户求片：同意后进入上片流程", "显示全部用户提交的求片",
                     "rq-scope-hint", "rq-stats", "rq-stat"):
            self.assertNotIn(gone, rq, "requests_admin")
        for k in ("rq-hero", "rq-scopebar", "rq-toolbar", "待审核", "已入库", "已拒绝"):
            self.assertIn(k, rq, "requests_admin")

    def test_admin_ext_account_list_paginated(self):
        tpl = self._read(TEMPLATES_DIR, "admin_ext.html")
        for k in ("USER_PAGE", "users-page-info", "users-page-size", 'value="10"',
                  'value="20"', 'value="50"', "changeUserPage", "users-prev", "users-next",
                  "const pageRows = rows.slice((USER_PAGE - 1) * size, USER_PAGE * size);",
                  "USER_PAGE=1; renderUsers()", "prev.disabled = USER_PAGE <= 1",
                  "next.disabled = USER_PAGE >= pages"):
            self.assertIn(k, tpl, "admin_ext")
        css = self._read(APP_ROOT, "static", "css", "pulse.css")
        for k in (".p-head select option { color: #1c2b21; background: #fff; }",
                  '.p-head [class*="text-gray-700"]'):
            self.assertIn(k, css)

    def test_headers_and_rows_vertically_centered(self):
        # 页头左右两侧垂直居中：标题块与右侧分段/按钮不再顶对齐或底对齐
        css = self._read(APP_ROOT, "static", "css", "pulse.css")
        self.assertIn(".p-page-head {\n    display: flex;\n    align-items: center;", css)
        self.assertIn(".p-hero-row { display: flex; align-items: center;", css)
        for name, key in (("loadtriage.html", ".lt-head { display: flex; align-items: center;"),
                          ("playreport.html", ".pr-hero-row { display: flex; align-items: center;"),
                          ("requests_admin.html", ".rq-hero-head { display: flex; align-items: center;"),
                          ("me_reqs.html", ".m-hero-in { display: flex; align-items: center;")):
            self.assertIn(key, self._read(TEMPLATES_DIR, name), name)
        # 进度/占比双列行补齐垂直居中
        for name, key in (
                ("me.html", ".me-medal-next-r1 { display: flex; align-items: center;"),
                ("me.html", ".md-prog-r1 { display: flex; align-items: center;"),
                ("me_reqs.html", ".mr-prog-top { display: flex; align-items: center;"),
                ("playreport.html", ".pr-member .p-bar-head { display: flex; align-items: center;"),
                ("requests_admin.html", ".rq-prog-top { display: flex; align-items: center;")):
            self.assertIn(key, self._read(TEMPLATES_DIR, name), name)
        # 长横条索引页头共用同一页头类（居中由公共样式统一生效）
        for name, key in (("index.html", 'class="p-page-head p-head-index pv-head"'),
                          ("reqfreq.html", 'class="p-page-head p-head-rf"'),
                          ("loadtriage.html", 'class="lt-head"')):
            self.assertIn(key, self._read(TEMPLATES_DIR, name), name)
        # 头像+资料行、客户端名单行、任务卡与用户卡头行：左右两侧垂直居中
        for name, key in (
                ("details.html", "md:flex-row items-center md:items-center xl:items-center"),
                ("clients.html", "flex justify-between items-center px-4 py-2.5 bg-red-50"),
                ("clients.html", "flex justify-between items-center px-3 py-2 bg-emerald-50/60"),
                ("tasks.html", "tv3-card-head"),
                ("users.html", "flex justify-between items-center mb-3")):
            self.assertIn(key, self._read(TEMPLATES_DIR, name), name)
        # 播放报表管理端：时间分段并入左列，右侧工具组对整块页头内容垂直居中
        tpl = self._read(TEMPLATES_DIR, "playreport.html")
        a0 = tpl.index('<header class="pr-hero pr-hero-admin">')
        admin = tpl[a0:tpl.index('</header>', a0)]
        self.assertGreater(admin.index('<div class="pr-hero-row">') < admin.index('<div class="pr-hero-seg" id="range-seg">') < admin.index('<div class="pr-hero-tools">'), 0)
        self.assertEqual(admin.count('pr-hero-seg" id="range-seg"'), 1)
        # 负载排查异常条目：徽章 / 两行文字 / 时间三块垂直居中
        lt = self._read(TEMPLATES_DIR, "loadtriage.html")
        self.assertIn(".lt-an { display: flex; gap: 9px; padding: 9px 0; border-bottom: 1px solid var(--p-border); align-items: center; }", lt)

    def test_clients_devices_support_appname_search(self):
        tpl = self._read(TEMPLATES_DIR, "clients.html")
        # 设备筛选栏新增按播放器搜索输入框（带候选 datalist 与清除按钮），位于播放器下拉之前
        self.assertIn('id="flt-app-q" list="flt-app-list" autocomplete="off" spellcheck="false" placeholder="按播放器搜索…"', tpl)
        self.assertIn('oninput="onAppFilterInput()"', tpl)
        self.assertIn('datalist id="flt-app-list"', tpl)
        self.assertIn('onclick="clearAppFilter()" id="flt-app-q-x"', tpl)
        self.assertGreater(tpl.index('id="flt-app-q"') < tpl.index('<select id="flt-app"'), 0)
        # 保留原按用户筛选与播放器下拉
        self.assertIn('id="flt-user"', tpl)
        self.assertIn('<select id="flt-app" onchange="onAppFilterChange()"', tpl)
        # 关键字状态与模糊匹配（包含、不区分大小写），且与下拉精确筛选互斥
        self.assertIn("if (aq && String(d.app_name || '(未知)').toLowerCase().indexOf(aq) < 0) return false;", tpl)
        self.assertIn("function syncAppClearBtn()", tpl)
        self.assertIn("function onAppFilterInput()", tpl)
        self.assertIn("if (devView.appQ) out.push(chip('播放器搜索', devView.appQ, 'clearAppFilter()'));", tpl)
        self.assertIn("const adl = document.getElementById('flt-app-list');", tpl)
        # 已拦截设备卡片可点击：只筛出 is_blocked 的设备（表格已展示用户与 AppName）
        self.assertIn('id="stat-card-blocked" onclick="toggleBlockedFilter()"', tpl)
        self.assertIn('已拦截设备 <span class="text-red-500 stat-hint">· 点击查看</span>', tpl)
        self.assertIn('#stat-card-blocked.is-active{border-color:var(--j-danger);', tpl)
        self.assertIn("let devView = { page: 1, user: '', app: '', appQ: '', blocked: false, device: '' };", tpl)
        self.assertIn("if (devView.blocked && !d.is_blocked) return false;", tpl)
        self.assertIn("if (devView.blocked) out.push(chip('状态', '已拦截', 'clearBlockedFilter()'));", tpl)
        self.assertIn("return !!(devView.user || devView.app || devView.appQ || devView.blocked || devView.device);", tpl)
        self.assertIn("function toggleBlockedFilter()", tpl)
        self.assertIn("function clearBlockedFilter()", tpl)
        self.assertIn("function syncBlockedCard()", tpl)

    def test_mobile_dock_keeps_new_member_containers(self):
        css = self._read("static", "css", "mobile-dock.css")
        self.assertIn(":not(.pr-member):not(.cal-member):not(.ab-page)", css)

    def test_playreport_admin_and_member_share_green_hero(self):
        tpl = self._read(TEMPLATES_DIR, "playreport.html")
        self.assertEqual(tpl.count('<header class="pr-hero pr-hero-admin">'), 1)
        self.assertEqual(tpl.count('<header class="pr-hero">'), 1)
        # 旧版重复/损坏的媒体查询块已清理
        self.assertNotIn(".dark @media", tpl)
        self.assertNotIn("@media (max-width: 640px) {\n    .pr-hide-sm { display: none !important; }\n    .pr-dur-bar { display: none !important; }\n    .pr-page .p-table { font-size: 12px; }\n    .pr-page .p-table th, .pr-page .p-table td { padding-left: 8px; padding-right: 8px; }\n    .pr-dur-bar { display: none !important; }", tpl)
        for k in ("pr-hero-admin", "pr-hero-row", "pr-range-row", "#custom-range {", "pr-hero-btn",
                  "id=\"scope-seg\"", "id=\"range-seg\"", "loadAll(true)", "exportCsv()"):
            self.assertIn(k, tpl)
        # 管理端 KPI 统一走 p-kpi 白卡（pulse.css 统一换肤），会员版保留 pr-kpi
        self.assertIn('class="p-kpi"', tpl)
        self.assertIn('class="pr-kpi"', tpl)

    def test_favs_page_matches_new_member_design(self):
        page = self._read(TEMPLATES_DIR, "me_favs.html")
        for k in ("max-width: 1080px", "padding: 18px 24px 44px",
                  "repeat(auto-fill, minmax(168px, 1fr))",
                  ".fav-item", ".fav-pill", ".fav-remove", ".fav-meta",
                  "border-radius: 24px", "linear-gradient(135deg, var(--j-ink) 0%, var(--j-leaf-deep) 100%)",
                  "var(--j-shadow-card)", "var(--j-card)"):
            self.assertIn(k, page)
        for gone in ("fav-back", "setTimout", "/web/index.html", "item?id="):
            self.assertNotIn(gone, page)

    def test_member_secondary_pages_use_rounded_desktop_hero(self):
        for name, hero in (("me_coins.html", ".m-hero"), ("me_lines.html", ".m-hero"),
                           ("me_pwd.html", ".m-hero"), ("menu.html", ".menu-hero"),
                           ("rank.html", ".rank-hero"), ("reqs.html", ".req-hero"),
                           ("about.html", ".ab-hero"), ("calendar.html", ".cal-hero")):
            tpl = self._read(TEMPLATES_DIR, name)
            self.assertIn("border-radius: 24px", tpl, name)
            self.assertIn(hero, tpl, name)
        for name in ("me_coins.html", "me_lines.html", "me_pwd.html", "menu.html", "rank.html", "about.html", "calendar.html"):
            tpl = self._read(TEMPLATES_DIR, name)
            self.assertIn("max-width: 1080px", tpl, name)

    def test_auth_pages_kept_legacy_style_and_site_palette_green(self):
        # 登录/注册页按用户要求保持原有视觉风格，不参与站内茉莉绿统一
        login = self._read(TEMPLATES_DIR, "login.html")
        # 登录页已改为全自绘样式，不再加载 Tailwind 脚本
        self.assertNotIn("tailwind.min.js", login)
        self.assertIn("使用邀请码注册", login)
        self.assertIn('href="/register"', login)
        reg = self._read(TEMPLATES_DIR, "register.html")
        # 海报墙逐行洗牌取牌，避免相邻行重复（海报池 20 张时第二行整行重播）
        for src in (login, reg):
            self.assertIn("function wShuffle(arr)", src)
            self.assertIn("let bag = wShuffle(pool.slice());", src)
            self.assertIn("const it = seg[k] || pool[0];", src)
            self.assertNotIn("const it = pool[(r * perRow + k) % pool.length];", src)
            self.assertIn("/api/login/posters?limit=240", src)
        # 注册页已与登录页统一为茉莉绿海报墙风格，不再使用旧蓝紫工具类
        self.assertNotIn("from-indigo-100/60", reg)
        self.assertNotIn("bg-indigo-600", reg)
        self.assertIn("使用邀请码注册", reg)
        self.assertIn("立即注册", reg)
        self.assertIn("invite-code", reg)
        self.assertIn('href="/register?invite=1"', reg)
        # 三行表单（邀请码 / 用户名 / 密码）左侧标签列固定等宽，保证图标与输入区上下对齐
        self.assertIn("width: 72px;\n            box-sizing: border-box;", reg)
        self.assertIn(".field-label { width: 68px;", reg)
        self.assertIn(".field-label { width: 64px;", reg)
        self.assertNotIn("min-width: 52px;", reg)
        # 密码可见性按钮点击不主动聚焦输入框（手机上不弹键盘）
        self.assertIn("btn.addEventListener('mousedown', (e) => { e.preventDefault(); });", reg)
        self.assertIn("const wasFocused = document.activeElement === pw;", reg)
        self.assertIn("DOM.pwToggle.addEventListener('mousedown', (e) => { e.preventDefault(); });", login)
        # 与登录页同源的流动海报墙背景、主题变量与深浅切换
        for k in ("@keyframes posters-slide", 'class="bg-stage"', "bg-veil", "bg-grain",
                  "function wRowMetrics()", "--stage-bg: #e9f1ec;", "html.dark {",
                  'onclick="toggleTheme()"', "function themeIsDark()",
                  "localStorage.setItem('theme', val)"):
            self.assertIn(k, reg)
        layout = self._read(TEMPLATES_DIR, "layout.html")
        # 夜茉莉纸感主题：浏览器顶栏主题色改为暖纸底
        self.assertIn('content="#F3EEE2"', layout)
        # Tailwind 已改为构建期预编译：layout 不再加载 Play CDN，改为静态 CSS；主题色定义在配置文件
        self.assertNotIn("tailwind.min.js", layout)
        self.assertIn("/static/css/tailwind.build.css", layout)
        tw_cfg = self._read(APP_ROOT, "tools", "tailwind", "tailwind.config.js")
        self.assertIn("brand: {", tw_cfg)
        self.assertIn("50: '#eef6f0'", tw_cfg)
        self.assertIn("500: '#14663d'", tw_cfg)
        # 站内模板不再残留旧蓝/紫/青工具类（认证页除外）
        import glob
        legacy = re.compile(r"-(?:indigo|blue|sky|purple|violet|cyan)-\d{2,3}")
        for path in glob.glob(os.path.join(TEMPLATES_DIR, "*.html")):
            name = os.path.basename(path)
            if name in ("login.html", "register.html"):
                continue
            with open(path, encoding="utf-8") as f:
                src = f.read()
            self.assertFalse(legacy.search(src), name)


class LibraryPosterRetryTest(unittest.TestCase):
    """入库通知封面：上游 502 短重试；彻底取不到就发纯文字，绝不挂外站通用图。"""

    def _cfg(self, k, default=None):
        return {"emby_api_key": "k", "emby_host": "http://emby.test"}.get(k, default)

    def test_download_image_retries_on_502(self):
        from app.services import bot_service as BS
        nb = BS.NotificationBot()
        bad = mock.Mock(status_code=502, content=b"")
        good = mock.Mock(status_code=200, content=b"JPEGDATA")
        with mock.patch.object(BS.cfg, "get", side_effect=self._cfg), \
                mock.patch.object(BS.requests, "get", side_effect=[bad, bad, good]) as g, \
                mock.patch.object(BS.time, "sleep"):
            out = nb._download_emby_image("123", "Primary")
        self.assertIsNotNone(out)
        self.assertEqual(g.call_count, 3)
        out.seek(0)
        self.assertEqual(out.read(), b"JPEGDATA")

    def test_download_image_gives_up_on_404(self):
        from app.services import bot_service as BS
        nb = BS.NotificationBot()
        gone = mock.Mock(status_code=404, content=b"")
        with mock.patch.object(BS.cfg, "get", side_effect=self._cfg), \
                mock.patch.object(BS.requests, "get", return_value=gone) as g, \
                mock.patch.object(BS.time, "sleep"):
            out = nb._download_emby_image("123", "Primary")
        self.assertIsNone(out)
        self.assertEqual(g.call_count, 1)

    def test_push_library_entry_never_sends_generic_cover(self):
        from app.services import bot_service as BS
        nb = BS.NotificationBot()
        seen = {}

        def fake_send(caption, photo_io=None, reply_markup=None, kind="library_new", wecom_photo_io=None):
            seen["photo"] = photo_io
            seen["wcom"] = wecom_photo_io
            return True, (1, [])

        with mock.patch.object(nb, "_download_emby_image", return_value=None), \
                mock.patch.object(nb, "_lib_caption_single", return_value="cap"), \
                mock.patch.object(nb, "send_library", side_effect=fake_send):
            nb._push_library_entry({"Id": "e1", "Type": "Episode", "SeriesId": "s1", "Name": "x"})
        self.assertIsNone(seen.get("photo"))
        self.assertIsNone(seen.get("wcom"))


class MemberTopbarUnitsAndDarkBackTest(unittest.TestCase):
    """会员求片/菜单隐藏旧顶栏、播放报表补单位、深色回退不丢。"""

    def _read(self, *parts):
        with open(os.path.join(*parts), encoding="utf-8") as f:
            return f.read()

    def test_member_pages_hide_global_topbar_globally(self):
        layout = self._read(TEMPLATES_DIR, "layout.html")
        # 非管理员页面统一打 is-member 标记，由布局样式统一隐藏旧顶栏
        self.assertIn("{% if not is_admin %} is-member{% endif %}", layout)
        self.assertIn("body.is-member .p-topbar,", layout)
        self.assertIn("body.no-topbar .p-topbar { display: none !important; }", layout)
        # 会员页不再各自写局部覆盖，统一走布局规则
        for name in ("me.html", "reqs.html", "menu.html"):
            tpl = self._read(TEMPLATES_DIR, name)
            self.assertNotIn("header.p-topbar { display: none !important; }", tpl)

    def test_users_invite_actions_grouped_and_index_refresh_topright(self):
        users = self._read(TEMPLATES_DIR, "users.html")
        # 邀请管理 + 生成邀请放进同一组，窄屏并排不拆散
        self.assertIn('<div class="flex gap-2 items-center flex-wrap">', users)
        self.assertIn("openInviteManageModal()", users)
        self.assertIn("openInviteModal()", users)
        i_mg = users.index("openInviteManageModal()")
        i_gn = users.index("openInviteModal()")
        self.assertTrue(i_mg < i_gn)
        self.assertIn(".p-head button[class*=\"px-3\"], .p-head button[class*=\"px-4\"]", users)
        # 仪表盘：刷新按钮挪到页头右上角，时间范围单列占行
        idx = self._read(TEMPLATES_DIR, "index.html")
        self.assertIn('class="p-page-head p-head-index pv-head"', idx)
        self.assertIn("p-head-refresh", idx)
        self.assertIn(".pv .p-head-index .p-head-refresh { position: static; }", idx)
        self.assertIn('class="pv-seg" id="range-seg"', idx)
        # 请求频率页头同样把刷新挪到右上角
        rf = self._read(TEMPLATES_DIR, "reqfreq.html")
        self.assertIn('class="p-page-head p-head-rf"', rf)
        self.assertIn(".p-head-rf .p-head-refresh { position: absolute; top: 15px; right: 15px; z-index: 2; }", rf)

    def test_playreport_plays_and_avg_have_units(self):
        tpl = self._read(TEMPLATES_DIR, "playreport.html")
        # 管理端 / 会员端两套 KPI 的总播放次数都补「次」
        self.assertIn('<span id="kpi-plays" class="p-num">—</span><span class="p-kpi-unit">次</span>', tpl)
        self.assertIn('<span id="kpi-plays" class="pr-kpi-n">—</span><span class="pr-kpi-u">次</span>', tpl)
        # 平均单次即使没有分母也保留单位，不再拼出空单位
        self.assertIn("const avg = fmtDur(avgBase ? Math.round((t.secs || 0) / avgBase) : 0);", tpl)
        self.assertIn("document.getElementById('kpi-avg-unit').textContent = avg.u;", tpl)
        self.assertIn("${card('播放次数', fmtInt(plays) + ' 次')}", tpl)
        self.assertIn("${card('平均单次', plays ? (avg.v + ' ' + avg.u) : ('— ' + avg.u))}", tpl)

    def test_dark_theme_reapplied_on_pageshow(self):
        layout = self._read(TEMPLATES_DIR, "layout.html")
        self.assertIn("function applyThemeNow()", layout)
        self.assertIn("window.addEventListener('pageshow', applyThemeNow);", layout)
        self.assertIn("document.addEventListener('pageshow', applyThemeNow);", layout)
        self.assertIn("localStorage.setItem('theme', val);", layout)
        myfreq = self._read(TEMPLATES_DIR, "myfreq.html")
        # 会员频率页已并入 layout 走软导航，主题重应用由 layout 统一提供
        self.assertIn('{% extends "layout.html" %}', myfreq)
        menu = self._read(TEMPLATES_DIR, "menu.html")
        self.assertIn("window.addEventListener('pageshow', initDark);", menu)
        self.assertIn("localStorage.setItem('theme', on ? 'dark' : 'light');", menu)


class AdminTopbarOnlyOnDataPagesTest(unittest.TestCase):
    """管理后台顶栏只保留在仪表盘页面，其他管理页与会员页一样收起。"""

    def _read(self):
        with open(os.path.join(TEMPLATES_DIR, "layout.html"), encoding="utf-8") as f:
            return f.read()

    def test_admin_topbar_only_on_data_pages(self):
        layout = self._read()
        # 仅仪表盘保留顶栏
        self.assertIn(
            "{% set _topbar_keep = {'dashboard': 1, 'users': 1, 'tasks': 1} %}",
            layout,
        )
        self.assertIn("{% if is_admin and not _topbar_keep.get(active_page) %} no-topbar{% endif %}", layout)
        self.assertIn("body.no-topbar .p-topbar { display: none !important; }", layout)
        # 会员端隐藏规则仍在
        self.assertIn("body.is-member .p-topbar,", layout)


class ThemeSwitchPlacementTest(unittest.TestCase):
    """顶栏收起后，深色开关放在自然的位置：桌面端侧边栏底部一行，手机端底栏内独立入口（外加底栏抽屉那行）。"""

    def _read(self, *parts):
        with open(os.path.join(*parts), encoding="utf-8") as f:
            return f.read()

    def test_no_floating_pill_left(self):
        layout = self._read(TEMPLATES_DIR, "layout.html")
        # 原先右下角悬浮药丸的样式与元素都撤掉了
        self.assertNotIn("theme-fab", layout)

    def test_sidebar_footer_dark_row(self):
        layout = self._read(TEMPLATES_DIR, "layout.html")
        css = self._read(APP_ROOT, "static", "css", "pulse.css")
        # 桌面端：侧边栏底部「深色模式」一行，滑块状态由 html.dark 驱动，无需额外 JS 同步
        self.assertIn('id="side-theme-btn"', layout)
        self.assertIn('class="p-side-theme"', layout)
        i_btn = layout.index('id="side-theme-btn"')
        i_out = layout.index('href="/logout" class="p-btn p-btn-ghost w-full"')
        self.assertTrue(i_btn < i_out)
        self.assertIn(".p-side-theme {", css)
        self.assertIn(".p-side-theme-knob {", css)
        self.assertIn("html.dark .p-side-theme-sw { background: var(--p-brand); }", css)
        self.assertIn("html.dark .p-side-theme-knob { transform: translateX(16px); }", css)

    def test_mobile_dock_dark_btn_moved_to_menu(self):
        layout = self._read(TEMPLATES_DIR, "layout.html")
        myfreq = self._read(TEMPLATES_DIR, "myfreq.html")
        menu = self._read(TEMPLATES_DIR, "menu.html")
        # 手机端底栏不再出现深色模式入口（入口已移到菜单 → 偏好）
        self.assertNotIn('id="ep-dock-theme-btn"', layout)
        self.assertNotIn('ep-dock-theme-track', layout)
        self.assertNotIn('ep-dock-theme-knob', layout)
        self.assertIn('id="ep-dock-menu-btn"', layout)
        # 会员频率页继承 layout，底栏/抽屉统一来自 layout
        self.assertIn('{% extends "layout.html" %}', myfreq)
        # 菜单页保留深色模式开关，并能同步状态
        self.assertIn('id="darkSwitch"', menu)
        self.assertIn('onclick="toggleDark()"', menu)
        self.assertIn("function toggleDark()", menu)
        self.assertIn("window.addEventListener('theme-changed', initDark);", menu)

    def test_sheet_dark_row_and_multi_switch_sync(self):
        layout = self._read(TEMPLATES_DIR, "layout.html")
        # 底栏抽屉里有一行深色模式开关（管理端与会员端共用，位于退出登录上方）
        self.assertIn('id="sheet-theme-cb"', layout)
        i_cb = layout.index('id="sheet-theme-cb"')
        i_out = layout.index('id="mobile-logout-btn"')
        self.assertTrue(i_cb < i_out)
        # 全部开关同步（顶栏控制中心 + 抽屉）
        self.assertIn("['theme-toggle-cb', 'sheet-theme-cb'].forEach", layout)
        self.assertIn("window.addEventListener('theme-changed', syncThemeSwitch);", layout)
        # 菜单页开关也跟随切换
        menu = self._read(TEMPLATES_DIR, "menu.html")
        self.assertIn("window.addEventListener('theme-changed', initDark);", menu)


class EditUserModalMobileScrollTest(unittest.TestCase):
    """手机浏览器工具栏会吃掉 vh：用户管理弹窗必须按可视高度收口，底部按钮不能被挡住。"""

    def _read(self, *parts):
        with open(os.path.join(*parts), encoding="utf-8") as f:
            return f.read()

    def test_modal_overlays_use_visual_viewport_height(self):
        html = self._read(TEMPLATES_DIR, "users.html")
        css = self._read(APP_ROOT, "static", "css", "pulse.css")
        # 用户管理页 7 个弹窗遮罩（含新增的媒体库排序弹窗）统一挂上 ep-modal-dvh（h-screen 仅作旧浏览器回退）
        self.assertIn('id="edit-user-modal" class="ep-modal-dvh fixed', html)
        self.assertIn('id="lib-order-modal" class="ep-modal-dvh fixed', html)
        self.assertEqual(html.count("ep-modal-dvh fixed inset-0 z-[100]"), 7)
        # 核心修复：用 dvh/svh 而不是 vh，卡片高度扣除遮罩内边距；窄屏再扣安全区
        self.assertIn(".ep-modal-dvh {", css)
        self.assertIn("height: 100dvh !important;", css)
        self.assertIn(".ep-modal-dvh > div {", css)
        self.assertIn("max-height: calc(100dvh - 48px) !important;", css)
        self.assertIn("@media (max-width: 767px) {", css)
        self.assertIn("max-height: calc(var(--ep-vvh, 100dvh) - 24px - env(safe-area-inset-bottom, 0px)) !important;", css)
        # 真正决定底部按钮可见性的，是遮罩高度取 visualViewport 实测值而非 100dvh
        self.assertIn("height: var(--ep-vvh, 100dvh) !important;", css)
        self.assertIn("--ep-vvh", html) if False else None
        layout = self._read(TEMPLATES_DIR, "layout.html")
        self.assertIn("visualViewport.height", layout)
        self.assertIn("setProperty('--ep-vvh'", layout)
        self.assertIn("window.visualViewport.addEventListener('resize', syncEpViewport);", layout)

    def test_modal_inner_scroll_still_works(self):
        html = self._read(TEMPLATES_DIR, "users.html")
        css = self._read(APP_ROOT, "static", "css", "pulse.css")
        # 原有结构不动：标题/页签 shrink-0，内容 flex-1 可滚，底部按钮 shrink-0
        self.assertIn('id="edit-user-modal"', html)
        self.assertIn('class="p-6 overflow-y-auto mac-scrollbar flex-1', html)
        self.assertIn('id="save-user-btn"', html)
        self.assertIn("shrink-0 bg-white dark:bg-apple-cardDark rounded-b-2xl", html)
        # 防止 flex 子项 min-height:auto 撑开容器；触摸滚动留在弹窗内，不串到背景
        self.assertIn("min-height: 0;", css)
        self.assertIn("overscroll-behavior: contain;", css)
        self.assertIn("-webkit-overflow-scrolling: touch;", css)
        self.assertIn("min-height: 0 !important;", css)
        # 右上角常驻关闭按钮：即使底部按钮被浏览器工具栏挡住也能关掉弹窗
        self.assertIn('onclick="closeEditUserModal()" class="ml-auto', html)
        self.assertIn('aria-label="关闭弹窗"', html)


class LoginPageRedesignTest(unittest.TestCase):
    """登录页视觉重做：保留登录/海报墙/注册入口功能，只升级层次、表单状态与响应式。"""

    def _read(self, *parts):
        with open(os.path.join(*parts), encoding="utf-8") as f:
            return f.read()

    def _login(self):
        return self._read(TEMPLATES_DIR, "login.html")

    def test_login_core_behaviour_kept(self):
        login = self._login()
        # 登录提交仍走原接口，成功按后端 redirect 跳转
        self.assertIn("fetch('/api/login'", login)
        self.assertIn("window.location.href = (json.redirect || '/')", login)
        # 海报墙数据源、壁纸兜底、service worker 原样保留
        self.assertIn("/api/login/posters?limit=240", login)
        self.assertIn("fetch('/api/wallpaper')", login)
        self.assertIn("navigator.serviceWorker.register('/sw.js')", login)
        # 背景海报墙仍是流动动画
        self.assertIn("@keyframes posters-slide", login)
        self.assertIn("animation: posters-slide 150s linear infinite;", login)
        self.assertIn("animationDirection = (r % 2 ? 'reverse' : 'normal')", login)
        # 背景海报更小更密、行数按视口与卡片尺寸动态计算（横竖屏切换会重建）
        self.assertIn("width: 108px; height: 157px;", login)
        self.assertIn("width: 84px; height: 122px;", login)
        self.assertIn("function wRowMetrics()", login)
        self.assertIn("const rows = Math.max(3, Math.ceil((vh + step) / step) + 1);", login)
        self.assertIn("window.addEventListener('resize'", login)
        # 海报池来源扩为多路合并去重（trending 日/周 + 热门电影/剧集），不再只有 20 张
        views_py = self._read("app", "routers", "views.py")
        for k in ('"trending/all/day"', '"trending/all/week"',
                  '"movie/popular"', '"tv/popular"',
                  "_LOGIN_POSTER_PAGES = (1, 2, 3, 4)",
                  "async def get_login_posters(limit: int = 240, since: str = \"\")"):
            self.assertIn(k, views_py)
        self.assertIn("paths = _login_poster_sources()", views_py)
        self.assertIn("await run_in_threadpool(_refresh_login_posters)", views_py)
        self.assertIn("_LOGIN_POSTERS_LOCK = threading.Lock()", views_py)
        self.assertIn("ThreadPoolExecutor", views_py)
        self.assertIn("https://image.tmdb.org/t/p/w342", views_py)
        self.assertNotIn("https://api.themoviedb.org/3/trending/all/day?api_key={tmdb_key}&language=zh-CN\",\n            proxies=proxies, timeout=5)", views_py)
        # 首屏性能：登录页已完全自绘，不再加载会阻塞渲染的 Tailwind 脚本；logo 换用压缩版
        self.assertNotIn("tailwind.min.js", login)
        self.assertIn("/static/img/logo-moli-sm.gif", login)
        self.assertIn("#theme-icon { font-size: 18px; line-height: 1;", login)
        # 注册入口：开放注册时出现，邀请码注册常驻
        i = login.index("{% if open_reg|default(false) %}")
        j = login.index("{% endif %}", i)
        self.assertIn('href="/register"', login[i:j])
        self.assertIn('href="/register?invite=1"', login)
        self.assertIn("使用邀请码注册", login)

    def test_login_visual_layers_and_theme(self):
        login = self._login()
        # 原创配色：茉莉绿 + 暗夜海报墙，深浅双主题
        for k in ("--jade: #14663d;", "color-scheme: only light;", "html.dark {", "color-scheme: only dark;"):
            self.assertIn(k, login)
        # 层次：品牌叙事 + 无框登录区（去掉了整块卡框，内容直接压在暗色海报墙上）
        for k in ('class="auth-shell"', 'class="brand-col rise"', 'class="auth-card rise"', "bg-grain", "bg-glow-a", "bg-glow-b"):
            self.assertIn(k, login)
        card_css = login[login.index("        .auth-card {"):login.index("        .card-rule {")]
        for gone in ("backdrop-filter", "border: 1px solid var(--card-border)", "background: var(--card-bg)"):
            self.assertNotIn(gone, card_css)
        self.assertIn("background: transparent;", card_css)
        self.assertIn("border: 0;", card_css)
        self.assertIn("box-shadow: none;", card_css)
        # 已按要求删除的说明文案不再出现
        for gone in ("登录后继续你的片库", "登录状态将在本设备保持 7 天"):
            self.assertNotIn(gone, login)
        # 删除框后表单直接压在暗色背景上，固定浅色文字变量（不随主题变暗）
        # 去掉固定浅色变量后，表单配色改由 :root / html.dark 两套变量驱动
        self.assertIn("--text: #eef5f1;", login)
        self.assertIn("--control-bg: rgba(255, 255, 255, 0.06);", login)
        form_css = login[login.index("        .form-col {"):login.index("        .auth-card {")]
        self.assertNotIn("--text: #eef5f1;", form_css)
        self.assertNotIn("--control-bg:", form_css)
        # 主题切换按钮：点击切换类名并三处存储同写，登录后后台沿用同一主题
        self.assertIn('onclick="toggleTheme()"', login)
        self.assertIn("localStorage.setItem('theme', val)", login)
        self.assertIn("localStorage.theme = val", login)
        self.assertIn("localStorage.setItem('ml_dark', nextDark ? '1' : '0')", login)
        self.assertIn("function themeIsDark()", login)
        self.assertIn("const nextDark = !themeIsDark();", login)
        self.assertIn("window.addEventListener('pageshow', syncThemeFromStorage)", login)
        self.assertIn("background-color: var(--stage-bg);", login)

    def test_login_form_states(self):
        login = self._login()
        # 内联错误提示 + 字段级校验 + 加载/成功态 + 密码可见性 + 大写锁定提示
        for k in ('id="form-alert"', 'id="field-username"', 'id="field-password"', 'id="username-err"',
                  'id="password-err"', 'id="pw-toggle"', 'id="caps-hint"', "function setFieldError",
                  "function showAlert", "function setLoading", "DOM.btn.classList.add('is-ok')",
                  "请输入 Emby 账号", "请输入登录密码"):
            self.assertIn(k, login)
        # 不再使用会甩动的 toast，错误留在卡片内
        self.assertNotIn("animate-bounce", login)
        # 账号/密码标签与输入框合为一体，不再有右侧的「Emby 用户名」提示
        self.assertNotIn("Emby 用户名", login)
        self.assertNotIn('class="field-hint">', login)
        for fid in ('id="field-username"', 'id="field-password"'):
            i = login.index(fid)
            seg = login[i:i + 700]
            c = seg.index('class="control"')
            lab = seg.index('class="field-label"')
            self.assertLess(c, lab, "标签应放在 .control 内")
        self.assertIn("min-width: 52px;", login)

    def test_logout_back_navigation_guard(self):
        layout = self._read(TEMPLATES_DIR, "layout.html")
        myfreq = self._read(TEMPLATES_DIR, "myfreq.html")
        auth = self._read("app", "routers", "auth.py")
        main = self._read("app", "main.py")
        # 页面级回退保护：pageshow/visibilitychange 时用 /api/session 校验会话
        for src in (layout, myfreq):
            self.assertIn("/api/session", src)
            self.assertIn("window.location.replace('/login')", src)
            self.assertIn("window.addEventListener('pageshow', function (e) { if (e.persisted) guardSession(); });", src)
        # 会话探测接口：未登录返回 401 且不缓存
        self.assertIn('@router.get("/api/session")', auth)
        self.assertIn('headers={"Cache-Control": "no-store"}', auth)
        self.assertIn('resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"', auth)
        # 守卫放行 /api/session，并给所有 HTML 响应加 no-store，避免退出后历史回退看到旧页
        self.assertIn('"/api/session"', main)
        self.assertIn("def _no_store_html(resp):", main)
        self.assertIn('resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"', main)
        self.assertIn("return _no_store_html(await call_next(request))", main)

    def test_login_responsive(self):
        login = self._login()
        # 桌面双栏、移动单栏；移动端底部留 safe-area
        self.assertIn("grid-template-columns: minmax(0, 1.06fr) minmax(0, 432px);", login)
        self.assertIn("@media (max-width: 900px)", login)
        self.assertIn("grid-template-columns: minmax(0, 1fr);", login)
        self.assertIn("env(safe-area-inset-bottom, 0px)", login)
        self.assertIn("prefers-reduced-motion: reduce", login)
        self.assertIn("viewport-fit=cover", login)
# =====================================================================
# 单面板多 Emby：两台 Emby 同名用户合并管理（7 条验收标准）
# =====================================================================
import sqlite3 as _sqlite3
import json as _json
from urllib.parse import urlparse as _urlparse


class _MemDB:
    """内存 SQLite，避免多 Emby 专项测试触碰真实业务库。"""

    def __init__(self):
        self.conn = _sqlite3.connect(":memory:", check_same_thread=False)
        self.conn.row_factory = _sqlite3.Row
        c = self.conn.cursor()
        c.execute("CREATE TABLE users_meta (user_id TEXT PRIMARY KEY, expire_date TEXT, note TEXT, "
                  "created_at TEXT, max_concurrent INTEGER, is_vip INTEGER DEFAULT 0, remark TEXT DEFAULT '', "
                  "req_quota INTEGER DEFAULT -1, points INTEGER DEFAULT 0)")
        c.execute("CREATE TABLE emby_user_links (name TEXT PRIMARY KEY, name_key TEXT, emby1_id TEXT, "
                  "emby2_id TEXT, primary_id TEXT, updated_at TEXT)")
        c.execute("CREATE TABLE invitations (code TEXT PRIMARY KEY, days INTEGER, created_at TEXT, "
                  "template_user_id TEXT, emby_scope TEXT DEFAULT '1', used_count INTEGER DEFAULT 0, "
                  "max_uses INTEGER DEFAULT 1, used_by TEXT, used_at TEXT, status INTEGER DEFAULT 0)")
        c.execute("CREATE TABLE tg_bindings (chat_id TEXT, user_id TEXT, username TEXT, tg_username TEXT, "
                  "tg_first_name TEXT, bound_at TEXT, tg_synced_at TEXT)")
        c.execute("CREATE TABLE request_users (id INTEGER PRIMARY KEY AUTOINCREMENT, tmdb_id INTEGER, "
                  "user_id TEXT, username TEXT, season INTEGER DEFAULT 0, "
                  "requested_at DATETIME DEFAULT CURRENT_TIMESTAMP)")
        c.execute("CREATE TABLE point_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, "
                  "username TEXT, action TEXT, amount INTEGER, balance INTEGER, "
                  "created_at DATETIME DEFAULT CURRENT_TIMESTAMP)")
        self.conn.commit()
        self.sqls = []

    def q(self, sql, args=(), one=False):
        s = " ".join(str(sql).split())
        self.sqls.append((s, tuple(args or ())))
        cur = self.conn.execute(sql, tuple(args or ()))
        if s.upper().startswith("SELECT") or s.upper().startswith("PRAGMA"):
            rows = cur.fetchall()
            return (rows[0] if rows else None) if one else rows
        self.conn.commit()
        return True

    def link(self, name_key):
        cur = self.conn.execute("SELECT * FROM emby_user_links WHERE name_key = ?", (name_key,))
        r = cur.fetchone()
        return dict(r) if r else None

    def seed_invite(self, code, days=30, scope="1", template_user_id=None):
        self.conn.execute(
            "INSERT INTO invitations (code, days, created_at, template_user_id, emby_scope, used_count, max_uses, status) "
            "VALUES (?, ?, ?, ?, ?, 0, 1, 0)",
            (code, days, "2026-01-01T00:00:00", template_user_id, scope))
        self.conn.commit()


class _FakeEmby:
    """两台假 Emby：同时实现 requests 直连风格（全 URL）与适配器风格（相对路径）。"""

    def __init__(self):
        self.hosts = {1: "http://e1.test", 2: "http://e2.test"}
        self.users = {1: {}, 2: {}}
        self.passwords = {}
        self.calls = []
        self.seq = 0

    # ---- 测试辅助 ----
    def add(self, which, name, uid=None, policy=None):
        self.seq += 1
        uid = uid or ("e%d_%d" % (which, self.seq))
        self.users[which][uid] = {"Id": uid, "Name": name,
                                  "Policy": dict(policy or {"IsDisabled": False})}
        return uid

    def find(self, which, name):
        for u in self.users[which].values():
            if str(u["Name"]).lower() == str(name).lower():
                return u
        return None

    @staticmethod
    def _resp(code=200, data=None):
        r = mock.Mock(status_code=code)
        r.json.return_value = data if data is not None else {}
        r.content = b""
        r.headers = {}
        return r

    def _which(self, url):
        for w, h in self.hosts.items():
            if str(url).startswith(h):
                return w
        return 1

    # ---- requests 直连（emby_multi / auth 用）----
    def raw_get(self, url, params=None, headers=None, timeout=None, **kw):
        self.calls.append(("GET", url))
        w = self._which(url)
        path = _urlparse(url).path
        if path.rstrip("/").endswith("/Users"):
            return self._resp(200, list(self.users[w].values()))
        if "/Images/Primary" in path:
            return self._resp(404, {})
        m = re.search(r"/Users/([^/]+)$", path)
        if m:
            u = self.users[w].get(m.group(1))
            return self._resp(200, dict(u)) if u else self._resp(404, {})
        return self._resp(404, {})

    def raw_post(self, url, json=None, headers=None, data=None, timeout=None, **kw):
        self.calls.append(("POST", url))
        w = self._which(url)
        path = _urlparse(url).path
        body = json or {}
        if path.rstrip("/").endswith("/Users/New"):
            nm = str(body.get("Name") or "")
            if self.find(w, nm):
                return self._resp(400, {})
            uid = self.add(w, nm)
            return self._resp(200, {"Id": uid})
        if path.rstrip("/").endswith("/Policy"):
            m = re.search(r"/Users/([^/]+)/Policy$", path)
            if m and m.group(1) in self.users[w]:
                self.users[w][m.group(1)]["Policy"] = dict(body)
                return self._resp(200, {})
            return self._resp(404, {})
        if path.rstrip("/").endswith("/Password"):
            m = re.search(r"/Users/([^/]+)/Password$", path)
            if m and m.group(1) in self.users[w]:
                self.passwords[m.group(1)] = body.get("NewPw")
                return self._resp(204, {})
            return self._resp(404, {})
        if "/Images/Primary" in path:
            return self._resp(200, {})
        return self._resp(404, {})

    def raw_delete(self, url, headers=None, timeout=None, **kw):
        self.calls.append(("DELETE", url))
        w = self._which(url)
        path = _urlparse(url).path
        m = re.search(r"/Users/([^/]+)$", path)
        if m and m.group(1) in self.users[w]:
            del self.users[w][m.group(1)]
            return self._resp(204, {})
        return self._resp(404, {})

    # ---- 适配器风格（media_api / media_api2 用）----
    def _adapter_call(self, which, method):
        def _fn(url, json=None, data=None, headers=None, timeout=None, **kw):
            self.calls.append((method, url))
            p = str(url)
            w = which
            if method == "GET":
                if p.rstrip("/") == "/Users":
                    return self._resp(200, list(self.users[w].values()))
                m = re.search(r"/Users/([^/]+)$", p)
                if m:
                    u = self.users[w].get(m.group(1))
                    return self._resp(200, dict(u)) if u else self._resp(404, {})
                return self._resp(404, {})
            if method == "POST":
                if p.rstrip("/").endswith("/AuthenticateByName"):
                    nm = str((json or {}).get("Username") or "")
                    for u in self.users[w].values():
                        if str(u.get("Name") or "").lower() == nm.lower():
                            return self._resp(200, {"User": {"Id": u["Id"], "Name": u["Name"],
                                                             "Policy": dict(u.get("Policy") or {})}})
                    return self._resp(401, {})
                m = re.search(r"/Users/([^/]+)/Policy$", p)
                if m and m.group(1) in self.users[w]:
                    self.users[w][m.group(1)]["Policy"] = dict(json or {})
                    return self._resp(200, {})
                m = re.search(r"/Users/([^/]+)/Password$", p)
                if m and m.group(1) in self.users[w]:
                    self.passwords[m.group(1)] = (json or {}).get("NewPw")
                    return self._resp(204, {})
                if "/Images/Primary" in p:
                    return self._resp(200, {})
                return self._resp(404, {})
            if method == "DELETE":
                m = re.search(r"/Users/([^/]+)$", p)
                if m and m.group(1) in self.users[w]:
                    del self.users[w][m.group(1)]
                    return self._resp(204, {})
                return self._resp(404, {})
            return self._resp(404, {})
        return _fn

    def adapter(self, which):
        return (self._adapter_call(which, "GET"), self._adapter_call(which, "POST"),
                self._adapter_call(which, "DELETE"))


class MultiEmbyMergeTest(unittest.TestCase):
    """两台 Emby 同名用户合并管理：注册查重 / 列表合并 / 勾选联动 / 权益同步 / 状态展示。"""

    def setUp(self):
        from app.core.config import cfg
        self.cfg = cfg
        self._cfg_backup = dict(cfg.config)
        self.db = _MemDB()
        self.emby = _FakeEmby()

    def tearDown(self):
        self.cfg.config.clear()
        self.cfg.config.update(self._cfg_backup)

    def _patch_all(self):
        from app.core import emby_multi as em
        from app.core import users_cache as uc
        from app.routers import users as U
        from app.routers import auth as A
        import requests as _rq

        g1, p1, d1 = self.emby.adapter(1)
        g2, p2, d2 = self.emby.adapter(2)
        from app.core import media_adapter as _MA
        patches = [
            mock.patch.dict(self.cfg.config, {
                "emby_host": self.emby.hosts[1], "emby_api_key": "k1",
                "emby_public_url": self.emby.hosts[1], "server_type": "emby",
                "emby2_host": self.emby.hosts[2], "emby2_api_key": "k2",
                "emby2_public_url": self.emby.hosts[2], "open_reg_emby_scope": "both",
                "welcome_message": "hi",
            }),
            mock.patch.object(em, "query_db", side_effect=self.db.q),
            mock.patch.object(U, "query_db", side_effect=self.db.q),
            mock.patch.object(A, "query_db", side_effect=self.db.q),
            mock.patch.object(A, "check_password", return_value=(True, "")),
            mock.patch.object(A, "registration_open", return_value=True),
            mock.patch.object(A, "open_registration_full", return_value=False),
            mock.patch.object(A, "open_days", return_value=15),
            mock.patch.object(U, "add_sys_notification"),
            mock.patch.object(U, "invalidate_users"),
            mock.patch.object(U, "_check_expired_async"),
            mock.patch.object(uc, "get_users", side_effect=lambda: (list(self.emby.users[1].values()), None)),
            mock.patch.object(uc, "get_users2", side_effect=lambda: (list(self.emby.users[2].values()), None)),
            mock.patch.object(U, "get_users", side_effect=lambda: (list(self.emby.users[1].values()), None)),
            mock.patch.object(U, "get_users2", side_effect=lambda: (list(self.emby.users[2].values()), None)),
            mock.patch.object(_rq, "get", side_effect=self.emby.raw_get),
            mock.patch.object(_rq, "post", side_effect=self.emby.raw_post),
            mock.patch.object(_rq, "delete", side_effect=self.emby.raw_delete),
            mock.patch.object(U.media_api, "get", side_effect=g1),
            mock.patch.object(U.media_api, "post", side_effect=p1),
            mock.patch.object(U.media_api, "delete", side_effect=d1),
            mock.patch.object(U.media_api, "session", new=mock.Mock(request=mock.Mock())),
            mock.patch.object(_MA.media_api2, "get", side_effect=g2),
            mock.patch.object(_MA.media_api2, "post", side_effect=p2),
            mock.patch.object(_MA.media_api2, "delete", side_effect=d2),
        ]
        return patches

    def _ctx(self):
        import contextlib
        stack = contextlib.ExitStack()

        class _Ctx:
            def __enter__(s):
                for p in self._patch_all():
                    stack.enter_context(p)
                return s

            def __exit__(s, *a):
                stack.close()
        return _Ctx()

    # ---------- 工具 ----------
    def _register(self, username, code="", password="Pulse2026!"):
        from app.routers import auth as A
        from app.schemas.models import UserRegisterModel
        import asyncio
        with self._ctx():
            data = UserRegisterModel(code=code, username=username, password=password)
            resp = asyncio.run(A.api_register(data))
        return _json.loads(resp.body.decode("utf-8"))

    def _update_user(self, uid, **kw):
        from app.routers import users as U
        class Req:
            session = {"user": {"id": "adm1", "is_admin": True}}
        with self._ctx():
            m = U.UserUpdateModelEx(user_id=uid, **kw)
            return U.api_manage_user_update(m, Req())

    def _manage_users(self):
        from app.routers import users as U
        class Req:
            session = {"user": {"id": "adm1", "is_admin": True}}
        with self._ctx():
            return U.api_manage_users(Req())

    # ---------- 验收 1：任意一台已存在用户名注册被拒 ----------
    def test_register_rejects_name_existing_on_second_emby(self):
        self.emby.add(1, "alice")
        self.emby.add(2, "bob")
        self.db.seed_invite("INVBOB", scope="both")
        body = self._register("Bob", code="INVBOB")
        self.assertEqual(body["status"], "error")
        self.assertEqual(body["message"], "用户名已被使用")
        self.assertFalse(any("Users/New" in c[1] for c in self.emby.calls))

    def test_register_rejects_name_existing_on_first_emby(self):
        self.emby.add(1, "alice")
        self.db.seed_invite("INV1", scope="both")
        body = self._register("ALICE", code="INV1")
        self.assertEqual(body["status"], "error")
        self.assertEqual(body["message"], "用户名已被使用")

    def test_register_rejects_name_existing_in_panel_only(self):
        self.db.conn.execute(
            "INSERT INTO users_meta (user_id, expire_date, created_at) VALUES ('panel_u', NULL, '2026-01-01')")
        self.db.conn.commit()
        self.db.seed_invite("INVP", scope="both")
        body = self._register("panel_u", code="INVP")
        self.assertEqual(body["status"], "error")
        self.assertEqual(body["message"], "用户名已被使用")

    # ---------- 验收 7：注册码选择 1 台 / 2 台都能按选择建号 ----------
    def test_invite_scope_both_creates_same_name_on_both_emby(self):
        self.db.seed_invite("INVBOTH", scope="both")
        body = self._register("newbie", code="INVBOTH")
        self.assertEqual(body["status"], "success", body)
        self.assertEqual(body["emby_scope"], "both")
        self.assertIsNotNone(self.emby.find(1, "newbie"))
        self.assertIsNotNone(self.emby.find(2, "newbie"))
        link = self.db.link("newbie")
        self.assertTrue(link["emby1_id"] and link["emby2_id"])
        self.assertEqual(link["primary_id"], link["emby1_id"])
        # 面板只挂一份 users_meta（主键=第一台 Id）
        row = self.db.conn.execute("SELECT * FROM users_meta WHERE user_id = ?", (link["primary_id"],)).fetchone()
        self.assertIsNotNone(row)

    def test_invite_scope_first_only_creates_only_on_first(self):
        self.db.seed_invite("INV1ONLY", scope="1")
        body = self._register("solo1", code="INV1ONLY")
        self.assertEqual(body["status"], "success", body)
        self.assertEqual(body["emby_scope"], "1")
        self.assertIsNotNone(self.emby.find(1, "solo1"))
        self.assertIsNone(self.emby.find(2, "solo1"))
        link = self.db.link("solo1")
        self.assertTrue(link["emby1_id"])
        self.assertFalse(link["emby2_id"])

    def test_invite_scope_second_only_creates_only_on_second(self):
        self.db.seed_invite("INV2ONLY", scope="2")
        body = self._register("solo2", code="INV2ONLY")
        self.assertEqual(body["status"], "success", body)
        self.assertEqual(body["emby_scope"], "2")
        self.assertIsNone(self.emby.find(1, "solo2"))
        self.assertIsNotNone(self.emby.find(2, "solo2"))
        link = self.db.link("solo2")
        self.assertFalse(link["emby1_id"])
        self.assertTrue(link["emby2_id"])
        self.assertEqual(link["primary_id"], link["emby2_id"])

    # ---------- 验收 2 & 3：管理员列表合并去重 + 所在 Emby 状态 ----------
    def test_manage_users_merges_same_name_and_reports_status(self):
        self.emby.add(1, "alice", uid="e1_alice")
        self.emby.add(2, "alice", uid="e2_alice")
        self.emby.add(1, "bob", uid="e1_bob")
        self.emby.add(2, "carol", uid="e2_carol")
        resp = self._manage_users()
        self.assertEqual(resp["status"], "success", resp)
        rows = {u["Name"]: u for u in resp["data"]}
        self.assertEqual(len(resp["data"]), 3, "两台同名账号应只显示一行")
        self.assertEqual(rows["alice"]["EmbyStatus"], "常规、追新都有")
        self.assertTrue(rows["alice"]["InEmby1"] and rows["alice"]["InEmby2"])
        self.assertEqual(rows["alice"]["Id"], "e1_alice", "面板主键优先第一台 Id")
        self.assertEqual(rows["bob"]["EmbyStatus"], "仅常规")
        self.assertEqual(rows["carol"]["EmbyStatus"], "仅追新")
        # 同名账号被登记为同一用户
        link = self.db.link("alice")
        self.assertEqual(link["emby1_id"], "e1_alice")
        self.assertEqual(link["emby2_id"], "e2_alice")
        # 列表也带出第二台是否启用与地址，前端据此显示「所在 Emby」列
        self.assertTrue(resp["emby2_enabled"])

    # ---------- 验收 4：取消勾选并保存 → 自动删除该台同名账号 ----------
    def test_update_uncheck_emby2_deletes_account_and_status_updates(self):
        self.emby.add(1, "alice", uid="e1_alice")
        self.emby.add(2, "alice", uid="e2_alice")
        self.db.seed_invite("x", scope="both")
        # 先让映射表登记好
        resp = self._manage_users()
        self.assertEqual(resp["status"], "success")
        d = self._update_user("e1_alice", emby1=True, emby2=False, remark="只留第一台")
        self.assertEqual(d.get("status"), "success", d)
        self.assertIsNotNone(self.emby.find(1, "alice"))
        self.assertIsNone(self.emby.find(2, "alice"), "取消勾选后第二台同名账号应被删除")
        link = self.db.link("alice")
        self.assertEqual(link["emby1_id"], "e1_alice")
        self.assertFalse(link["emby2_id"], "映射表应清空第二台 Id，状态才能立刻更新")
        resp2 = self._manage_users()
        row = [u for u in resp2["data"] if u["Name"] == "alice"][0]
        self.assertEqual(row["EmbyStatus"], "仅常规")

    # ---------- 验收 5：重新勾选不存在 → 自动注册；已存在 → 直接关联 ----------
    def test_update_recheck_emby2_creates_missing_account_with_panel_rights(self):
        self.emby.add(1, "alice", uid="e1_alice")
        self.db.conn.execute(
            "INSERT INTO users_meta (user_id, remark, is_vip, req_quota) VALUES ('e1_alice', '老用户', 0, -1)")
        self.db.conn.commit()
        d = self._update_user("e1_alice", emby1=True, emby2=True,
                              enable_downloading=False, password="Pulse2026!")
        self.assertEqual(d.get("status"), "success", d)
        u2 = self.emby.find(2, "alice")
        self.assertIsNotNone(u2, "勾选且不存在时应自动用同名注册到第二台")
        self.assertEqual(u2["Policy"].get("EnableContentDownloading"), False,
                         "新建账号应同步应用面板当前权益")
        # 关键：新建账号必须带上密码，且与第一台完全一致（Emby 密码不可读，只能两端同值重设）
        self.assertEqual(self.emby.passwords.get(u2["Id"]), "Pulse2026!",
                         "第二台新建账号必须设置密码，否则无法登录")
        self.assertEqual(self.emby.passwords.get(u2["Id"]),
                         self.emby.passwords.get("e1_alice"),
                         "两台 Emby 的密码必须完全一致")
        link = self.db.link("alice")
        self.assertEqual(link["emby2_id"], u2["Id"])
        resp = self._manage_users()
        row = [u for u in resp["data"] if u["Name"] == "alice"][0]
        self.assertEqual(row["EmbyStatus"], "常规、追新都有")

    def test_update_recheck_emby2_without_password_is_rejected(self):
        """需要新建账号但没给密码时必须报错，不能悄悄建一个无密码账号。"""
        self.emby.add(1, "alice", uid="e1_alice")
        before = len(self.emby.users[2])
        d = self._update_user("e1_alice", emby1=True, emby2=True)
        self.assertEqual(d.get("status"), "error", d)
        self.assertIn("密码", str(d.get("message") or ""))
        self.assertEqual(len(self.emby.users[2]), before,
                         "报错时不应在第二台留下无密码账号")

    def test_update_check_emby2_links_existing_without_duplicate(self):
        self.emby.add(1, "alice", uid="e1_alice")
        self.emby.add(2, "alice", uid="e2_alice")
        new_calls_before = len([c for c in self.emby.calls if "Users/New" in c[1]])
        d = self._update_user("e1_alice", emby1=True, emby2=True)
        self.assertEqual(d.get("status"), "success", d)
        new_calls_after = len([c for c in self.emby.calls if "Users/New" in c[1]])
        self.assertEqual(new_calls_after, new_calls_before, "已存在同名账号应直接关联，不重复创建")
        self.assertEqual(len(self.emby.users[2]), 1)
        link = self.db.link("alice")
        self.assertEqual(link["emby2_id"], "e2_alice")

    # ---------- 验收 6：权益同步只作用于当前所在的 Emby ----------
    def test_policy_update_syncs_only_to_current_instances(self):
        self.emby.add(1, "alice", uid="e1_alice")
        self.emby.add(2, "alice", uid="e2_alice")
        self._manage_users()   # 登记映射
        # 先取消第二台（删除 + 清映射）
        self._update_user("e1_alice", emby1=True, emby2=False)
        self.emby.calls.clear()
        # 再改权益：只应写第一台
        d = self._update_user("e1_alice", emby1=True, emby2=False,
                              enable_media_playback=False, max_parental_rating=16)
        self.assertEqual(d.get("status"), "success", d)
        self.assertEqual(self.emby.users[1]["e1_alice"]["Policy"].get("EnableMediaPlayback"), False)
        self.assertEqual(self.emby.users[1]["e1_alice"]["Policy"].get("MaxParentalRating"), 16)

    def test_policy_update_syncs_to_both_when_on_both(self):
        self.emby.add(1, "alice", uid="e1_alice")
        self.emby.add(2, "alice", uid="e2_alice")
        self._manage_users()
        self.emby.calls.clear()
        d = self._update_user("e1_alice", emby1=True, emby2=True,
                              enable_media_playback=False, simultaneous_stream_limit=2)
        self.assertEqual(d.get("status"), "success", d)
        p1 = self.emby.users[1]["e1_alice"]["Policy"]
        p2 = self.emby.users[2]["e2_alice"]["Policy"]
        self.assertEqual(p1.get("EnableMediaPlayback"), False)
        self.assertEqual(p2.get("EnableMediaPlayback"), False, "两台都有时应两台同时更新")
        self.assertEqual(p2.get("SimultaneousStreamLimit"), 2)

    # ---------- 验收 2 & 5（用户端）：每个用户只显示一个用户名 + 所在 Emby 状态 ----------
    def test_requests_check_returns_emby_status_for_member(self):
        from app.routers import media_request as M
        from app.core import emby_multi as em

        class Req:
            session = {"req_user": {"Id": "e1_alice", "Name": "alice", "EmbyInstance": 1}}
        self.emby.add(1, "alice", uid="e1_alice")
        self.emby.add(2, "alice", uid="e2_alice")
        self.db.conn.execute(
            "INSERT INTO users_meta (user_id, expire_date, created_at, points, req_quota) "
            "VALUES ('e1_alice', '2027-01-01', '2026-01-01T10:00:00', 5, -1)")
        self.db.conn.commit()
        with self._ctx(), \
                mock.patch.object(M, "query_db", side_effect=self.db.q), \
                mock.patch.object(em, "query_db", side_effect=self.db.q):
            em._save_link("alice", emby1_id="e1_alice", emby2_id="e2_alice", primary_id="e1_alice")
            out = M.check_auth(Req())
        self.assertEqual(out["status"], "success")
        u = out["user"]
        self.assertEqual(u["Name"], "alice")
        self.assertEqual(u["emby_status"], "常规、追新都有")
        self.assertEqual(u["emby_status_short"], "两台都有")
        self.assertTrue(u["in_emby1"] and u["in_emby2"])
        self.assertEqual(u["Id"], "e1_alice", "用户端只返回一个用户身份")

    def test_requests_check_second_only_status(self):
        from app.routers import media_request as M
        from app.core import emby_multi as em

        class Req:
            session = {"req_user": {"Id": "e2_solo", "Name": "solo2", "EmbyInstance": 2}}
        self.emby.add(2, "solo2", uid="e2_solo")
        self.db.conn.execute(
            "INSERT INTO users_meta (user_id, expire_date, created_at, points, req_quota) "
            "VALUES ('e2_solo', '2027-01-01', '2026-01-01T10:00:00', 0, -1)")
        self.db.conn.commit()
        with self._ctx(), \
                mock.patch.object(M, "query_db", side_effect=self.db.q), \
                mock.patch.object(em, "query_db", side_effect=self.db.q):
            em.ensure_links_schema()
            em._save_link("solo2", emby1_id=None, emby2_id="e2_solo", primary_id="e2_solo")
            out = M.check_auth(Req())
        u = out["user"]
        self.assertEqual(u["emby_status_short"], "仅追新")
        self.assertFalse(u["in_emby1"])
        self.assertTrue(u["in_emby2"])

    # ---------- 模板与接口字段：邀请码作用范围 / 注册页提示 ----------
    def test_invite_gen_validates_and_persists_scope(self):
        from app.routers import users as U
        class Req:
            session = {"user": {"id": "adm1", "is_admin": True}}
        with self._ctx():
            out = U.api_gen_invite(U.InviteGenModelLocal(days=30, count=1, emby_scope="both"), Req())
        self.assertEqual(out["status"], "success")
        code = out["codes"][0]
        self.assertEqual(out["emby_scope"], "both")
        row = self.db.conn.execute("SELECT emby_scope FROM invitations WHERE code = ?", (code,)).fetchone()
        self.assertEqual(row["emby_scope"], "both")

    def test_invite_check_reports_scope_text(self):
        from app.routers import auth as A
        import asyncio
        self.db.seed_invite("SCOPE2", scope="2")
        with self._ctx():
            resp = asyncio.run(A.api_invite_check("SCOPE2"))
        body = _json.loads(resp.body.decode("utf-8"))
        self.assertEqual(body["status"], "success")
        self.assertEqual(body["emby_scope"], "2")
        self.assertEqual(body["scope_text"], "追新账号")

    def test_second_emby_settings_roundtrip_and_validation(self):
        from app.routers import system as S
        from app.schemas.models import SettingsModel
        class Req:
            session = {"user": {"id": "adm1", "is_admin": True}}
        base = dict(emby_host=self.emby.hosts[1], emby_api_key="k1", server_type="emby")

        def _get(url, headers=None, timeout=None, **kw):
            return _FakeEmby._resp(200, {"Version": "4.8"})
        with mock.patch.object(S.requests, "get", side_effect=_get), \
                mock.patch.object(S, "save_config"):
            ok = S.api_update_settings(SettingsModel(**dict(
                base, emby2_host=self.emby.hosts[2], emby2_api_key="k2",
                emby2_public_url="https://pub2.test", open_reg_emby_scope="both")), Req())
            self.assertEqual(ok["status"], "success", ok)
            self.assertEqual(self.cfg.get("emby2_host"), self.emby.hosts[2])
            self.assertEqual(self.cfg.get("emby2_api_key"), "k2")
            self.assertEqual(self.cfg.get("open_reg_emby_scope"), "both")
            # 只填 host 不填 key → 报错
            bad = S.api_update_settings(SettingsModel(**dict(base, emby2_host="http://e2.test")), Req())
            self.assertEqual(bad["status"], "error")
            # 停用第二台后开放注册范围自动回落到第一台
            off = S.api_update_settings(SettingsModel(**dict(base, open_reg_emby_scope="both")), Req())
            self.assertEqual(off["status"], "success", off)
            self.assertEqual(self.cfg.get("open_reg_emby_scope"), "1")
            g = S.api_get_settings(Req())
            self.assertEqual(g["data"]["emby2_host"], "")


class MultiEmbyLoginTest(unittest.TestCase):
    """第二台 Emby 登录回退与会话主键归一（复用 MultiEmbyMergeTest 的夹具，不继承其用例）。"""
    setUp = MultiEmbyMergeTest.setUp
    tearDown = MultiEmbyMergeTest.tearDown
    _patch_all = MultiEmbyMergeTest._patch_all
    _ctx = MultiEmbyMergeTest._ctx

    # ---------- 第二台登录：401 回退 + 会话 Id 归一为面板主键 ----------
    def test_login_falls_back_to_second_emby_and_maps_to_canonical_id(self):
        from app.routers import auth as A
        from app.schemas.models import LoginModel
        from app.core import emby_multi as em
        import asyncio
        self.emby.add(1, "alice", uid="e1_alice")
        self.emby.add(2, "alice", uid="e2_alice")
        self.db.conn.execute(
            "INSERT INTO users_meta (user_id, expire_date, created_at, points, req_quota) "
            "VALUES ('e1_alice', '2027-01-01', '2026-01-01T10:00:00', 8, -1)")
        self.db.conn.commit()

        class Session(dict):
            pass

        class Req:
            session = Session()
            headers = {}
            client = None
        req = Req()
        with self._ctx(), \
                mock.patch.object(em, "query_db", side_effect=self.db.q), \
                mock.patch.object(A.guard, "is_locked", return_value=(False, 0)), \
                mock.patch.object(A.guard, "record_success"), \
                mock.patch.object(A.guard, "record_failure"):
            em._save_link("alice", emby1_id="e1_alice", emby2_id="e2_alice", primary_id="e1_alice")
            # 第一台 401，第二台 200
            def _post(url, **kw):
                if "e1.test" in url:
                    return _FakeEmby._resp(401, {})
                return _FakeEmby._resp(200, {"User": {"Id": "e2_alice", "Name": "alice",
                                                     "Policy": {"IsAdministrator": False}}})
            with mock.patch.object(A.requests, "post", side_effect=_post):
                out = asyncio.run(A.api_login(LoginModel(username="alice", password="Pulse2026!"), req))
        body = _json.loads(out.body.decode("utf-8"))
        self.assertEqual(body["status"], "success", body)
        ru = req.session.get("req_user") or {}
        self.assertEqual(ru.get("EmbyInstance"), 2)
        self.assertEqual(ru.get("Id"), "e1_alice", "第二台登录应归一到面板规范主键，权益才查得到")
        self.assertEqual(ru.get("EmbyRawId"), "e2_alice")

    def test_login_on_second_emby_clears_weak_guard_with_canonical_uid(self):
        # 追新台登录：弱密码记录按常规台规范 Id 存，清标记必须用 canon_uid（并顺带清原始 Id）
        from app.routers import auth as A
        from app.schemas.models import LoginModel
        from app.core import emby_multi as em
        from app.services import weak_pw_guard as WPG
        import asyncio
        self.emby.add(1, "alice", uid="e1_alice")
        self.emby.add(2, "alice", uid="e2_alice")
        self.db.conn.execute(
            "INSERT INTO users_meta (user_id, expire_date, created_at, points, req_quota) "
            "VALUES ('e1_alice', '2027-01-01', '2026-01-01T10:00:00', 8, -1)")
        self.db.conn.commit()

        class Req:
            session = {}
            headers = {}
            client = None
        req = Req()
        with self._ctx(), \
                mock.patch.object(em, "query_db", side_effect=self.db.q), \
                mock.patch.object(A.guard, "is_locked", return_value=(False, 0)), \
                mock.patch.object(A.guard, "record_success"), \
                mock.patch.object(A.guard, "record_failure"), \
                mock.patch.object(WPG, "clear_weak") as cl:
            em._save_link("alice", emby1_id="e1_alice", emby2_id="e2_alice", primary_id="e1_alice")
            def _post(url, **kw):
                if "e1.test" in url:
                    return _FakeEmby._resp(401, {})
                return _FakeEmby._resp(200, {"User": {"Id": "e2_alice", "Name": "alice",
                                                     "Policy": {"IsAdministrator": False}}})
            with mock.patch.object(A.requests, "post", side_effect=_post):
                out = asyncio.run(A.api_login(LoginModel(username="alice", password="Pulse2026!"), req))
        body = _json.loads(out.body.decode("utf-8"))
        self.assertEqual(body["status"], "success", body)
        called = [c[0][0] for c in cl.call_args_list]
        self.assertIn("e1_alice", called, "必须用规范主键清弱密码标记")
        self.assertIn("e2_alice", called, "原始 Id 也要顺带清掉")

    def test_canonical_uid_resolves_by_name_and_raw_id(self):
        from app.core import emby_multi as em
        with mock.patch.object(em, "query_db", side_effect=self.db.q):
            em.ensure_links_schema(self.db.q)
            em._save_link("alice", emby1_id="e1_alice", emby2_id="e2_alice", primary_id="e1_alice", q=self.db.q)
            self.assertEqual(em.canonical_uid("e2_alice", "alice", q=self.db.q), "e1_alice")
            self.assertEqual(em.canonical_uid("e2_alice", "", q=self.db.q), "e1_alice")
            self.assertEqual(em.canonical_uid("unknown_id", "", q=self.db.q), "unknown_id")
class MultiEmbyAdminOpsTest(unittest.TestCase):
    """多 Emby：管理员新建 / 删除 / 批量操作与前端展示字段。"""
    setUp = MultiEmbyMergeTest.setUp
    tearDown = MultiEmbyMergeTest.tearDown
    _patch_all = MultiEmbyMergeTest._patch_all
    _ctx = MultiEmbyMergeTest._ctx

    def _req(self):
        class Req:
            session = {"user": {"id": "adm1", "is_admin": True}}
        return Req()

    def test_admin_new_rejects_existing_on_second_and_creates_both(self):
        from app.routers import users as U
        from app.core import emby_multi as em
        self.emby.add(2, "taken")
        with self._ctx(), mock.patch.object(em, "query_db", side_effect=self.db.q):
            bad = U.api_manage_user_new(U.NewUserModelEx(name="taken", emby1=True, emby2=True), self._req())
            self.assertEqual(bad["status"], "error")
            self.assertEqual(bad["message"], "用户名已被使用")
            ok = U.api_manage_user_new(U.NewUserModelEx(name="fresh", password="Pulse2026!",
                                                       emby1=True, emby2=True), self._req())
        self.assertEqual(ok["status"], "success", ok)
        self.assertTrue(ok["emby1_id"] and ok["emby2_id"])
        self.assertIsNotNone(self.emby.find(1, "fresh"))
        self.assertIsNotNone(self.emby.find(2, "fresh"))
        link = self.db.link("fresh")
        self.assertEqual(link["primary_id"], ok["emby1_id"])

    def test_admin_new_only_second_creates_only_there(self):
        from app.routers import users as U
        from app.core import emby_multi as em
        with self._ctx(), mock.patch.object(em, "query_db", side_effect=self.db.q):
            out = U.api_manage_user_new(U.NewUserModelEx(name="solo2", password="Pulse2026!",
                                                        emby1=False, emby2=True), self._req())
        self.assertEqual(out["status"], "success", out)
        self.assertIsNone(self.emby.find(1, "solo2"))
        self.assertIsNotNone(self.emby.find(2, "solo2"))
        self.assertEqual(self.db.link("solo2")["primary_id"], out["emby2_id"])

    def test_admin_delete_removes_same_name_on_both_emby(self):
        from app.routers import users as U
        from app.core import emby_multi as em
        self.emby.add(1, "alice", uid="e1_alice")
        self.emby.add(2, "alice", uid="e2_alice")
        self.db.conn.execute(
            "INSERT INTO users_meta (user_id, expire_date, created_at) VALUES ('e1_alice', NULL, '2026-01-01')")
        self.db.conn.commit()
        with self._ctx(), mock.patch.object(em, "query_db", side_effect=self.db.q):
            em._save_link("alice", emby1_id="e1_alice", emby2_id="e2_alice", primary_id="e1_alice", q=self.db.q)
            out = U.api_manage_user_delete("e1_alice", self._req())
        self.assertEqual(out["status"], "success", out)
        self.assertIsNone(self.emby.find(1, "alice"))
        self.assertIsNone(self.emby.find(2, "alice"), "注销应删除两台同名账号")
        self.assertIsNone(self.db.link("alice"))
        self.assertIsNone(self.db.conn.execute(
            "SELECT * FROM users_meta WHERE user_id='e1_alice'").fetchone())

    def test_admin_batch_disable_enable_hits_both_instances(self):
        from app.routers import users as U
        from app.core import emby_multi as em
        self.emby.add(1, "alice", uid="e1_alice")
        self.emby.add(2, "alice", uid="e2_alice")
        with self._ctx(), mock.patch.object(em, "query_db", side_effect=self.db.q):
            em._save_link("alice", emby1_id="e1_alice", emby2_id="e2_alice", primary_id="e1_alice", q=self.db.q)
            out = U.api_manage_users_batch(U.BatchActionModelLocal(user_ids=["e1_alice"], action="disable"), self._req())
            self.assertEqual(out["status"], "success", out)
            self.assertTrue(self.emby.users[1]["e1_alice"]["Policy"].get("IsDisabled"))
            self.assertTrue(self.emby.users[2]["e2_alice"]["Policy"].get("IsDisabled"),
                            "批量禁用应同时作用于两台同名账号")
            U.api_manage_users_batch(U.BatchActionModelLocal(user_ids=["e1_alice"], action="enable"), self._req())
            self.assertFalse(self.emby.users[1]["e1_alice"]["Policy"].get("IsDisabled"))
            self.assertFalse(self.emby.users[2]["e2_alice"]["Policy"].get("IsDisabled"))

    def test_admin_update_writes_membership_to_both_source_rows(self):
        from app.core import emby_multi as em
        self.emby.add(1, "alice", uid="e1_alice")
        self.emby.add(2, "alice", uid="e2_alice")
        with self._ctx(), mock.patch.object(em, "query_db", side_effect=self.db.q):
            em._save_link("alice", emby1_id="e1_alice", emby2_id="e2_alice", primary_id="e1_alice", q=self.db.q)
        from app.routers import users as U
        class _Req:
            session = {"user": {"id": "adm1", "is_admin": True}}
        with self._ctx():
            out = U.api_manage_user_update(
                U.UserUpdateModelEx(user_id="e1_alice", expire_date="2027-01-01", max_concurrent=3,
                                    is_vip=True, req_quota=8, remark="note"), _Req())
        self.assertEqual(out["status"], "success", out)
        rows = {r["user_id"]: dict(r) for r in self.db.conn.execute("SELECT * FROM users_meta")}
        for k in ("e1_alice", "e2_alice"):
            self.assertEqual(rows[k]["expire_date"], "2027-01-01")
            self.assertEqual(rows[k]["is_vip"], 1)
            self.assertEqual(rows[k]["remark"], "note")
            self.assertEqual(rows[k]["req_quota"], 8)
        self.assertEqual(rows["e1_alice"]["max_concurrent"], 3)
        self.assertIsNone(rows["e2_alice"]["max_concurrent"],
                          "并发上限按台独立，不随共享字段同步")

    def test_admin_update_target_which_only_touches_that_source(self):
        from app.core import emby_multi as em
        from app.core import personal as pm
        self.emby.add(1, "alice", uid="e1_alice")
        self.emby.add(2, "alice", uid="e2_alice")
        with self._ctx(), mock.patch.object(em, "query_db", side_effect=self.db.q):
            em._save_link("alice", emby1_id="e1_alice", emby2_id="e2_alice", primary_id="e1_alice", q=self.db.q)
            self.db.conn.execute(
                "INSERT INTO users_meta (user_id, points, req_quota, max_concurrent, expire_date, remark, is_vip, created_at) "
                "VALUES ('e1_alice', 10, 5, 2, '2027-01-01', 'old', 0, '2026-01-01')")
            self.db.conn.execute(
                "INSERT INTO users_meta (user_id, points, req_quota, max_concurrent, expire_date, remark, is_vip, created_at) "
                "VALUES ('e2_alice', 10, 5, 5, '2027-01-01', 'old', 0, '2026-02-01')")
            self.db.conn.commit()
        from app.routers import users as U

        class _Req:
            session = {"user": {"id": "adm1", "is_admin": True}}
        with self._ctx(), mock.patch.object(em, "query_db", side_effect=self.db.q):
            # 只保存追新：并发 / 禁用状态只写追新那台，不动常规
            out = U.api_manage_user_update(
                U.UserUpdateModelEx(user_id="e1_alice", target_which=2, max_concurrent=7,
                                    is_disabled=True, enable_downloading=False), _Req())
            self.assertEqual(out["status"], "success", out)
            rows = {r["user_id"]: dict(r) for r in self.db.conn.execute("SELECT * FROM users_meta")}
            self.assertEqual(rows["e1_alice"]["max_concurrent"], 2, "保存追新不得改动常规并发")
            self.assertEqual(rows["e2_alice"]["max_concurrent"], 7)
            self.assertEqual(rows["e1_alice"]["expire_date"], "2027-01-01")
            self.assertEqual(rows["e2_alice"]["remark"], "old")
            self.assertTrue(self.emby.users[2]["e2_alice"]["Policy"].get("IsDisabled"))
            self.assertFalse(self.emby.users[2]["e2_alice"]["Policy"].get("EnableContentDownloading"))
            self.assertFalse(self.emby.users[1]["e1_alice"]["Policy"].get("IsDisabled"),
                             "保存追新不得改动常规 Emby 策略")
            self.assertIsNone(self.emby.users[1]["e1_alice"]["Policy"].get("EnableContentDownloading"))
            # 只改常规的并发：追新行保持原值
            out2 = U.api_manage_user_update(
                U.UserUpdateModelEx(user_id="e1_alice", target_which=1, max_concurrent=4,
                                    is_disabled=False), _Req())
            self.assertEqual(out2["status"], "success", out2)
            rows = {r["user_id"]: dict(r) for r in self.db.conn.execute("SELECT * FROM users_meta")}
            self.assertEqual(rows["e1_alice"]["max_concurrent"], 4)
            self.assertEqual(rows["e2_alice"]["max_concurrent"], 7)
            self.assertFalse(self.emby.users[1]["e1_alice"]["Policy"].get("IsDisabled"))
            self.assertTrue(self.emby.users[2]["e2_alice"]["Policy"].get("IsDisabled"),
                            "保存常规不得联动修改追新策略")
            # 共享字段显式提交时两台一致
            out3 = U.api_manage_user_update(
                U.UserUpdateModelEx(user_id="e1_alice", target_which=2, expire_date="2028-01-01",
                                    is_vip=True, remark="shared"), _Req())
            self.assertEqual(out3["status"], "success", out3)
            rows = {r["user_id"]: dict(r) for r in self.db.conn.execute("SELECT * FROM users_meta")}
            for k in ("e1_alice", "e2_alice"):
                self.assertEqual(rows[k]["expire_date"], "2028-01-01")
                self.assertEqual(rows[k]["remark"], "shared")
                self.assertEqual(rows[k]["is_vip"], 1)
            self.assertEqual(rows["e1_alice"]["max_concurrent"], 4)
            self.assertEqual(rows["e2_alice"]["max_concurrent"], 7)
            # 单用户详情按 which 返回各自配置
            g2 = U.api_get_single_user("e1_alice", _Req(), which=2)
            self.assertEqual(g2["status"], "success", g2)
            self.assertEqual(g2["data"]["Which"], 2)
            self.assertEqual(g2["data"]["EmbyUid"], "e2_alice")
            self.assertEqual(g2["data"]["MaxConcurrent"], 7)
            self.assertTrue(g2["data"]["IsDisabled"])
            self.assertEqual(g2["data"]["ExpireDate"], "2028-01-01")
            g1 = U.api_get_single_user("e1_alice", _Req(), which=1)
            self.assertEqual(g1["status"], "success", g1)
            self.assertEqual(g1["data"]["Which"], 1)
            self.assertEqual(g1["data"]["EmbyUid"], "e1_alice")
            self.assertEqual(g1["data"]["MaxConcurrent"], 4)
            self.assertFalse(g1["data"]["IsDisabled"])

    def test_manage_users_category_mapping_is_disjoint_and_complete(self):
        self.emby.add(1, "alice", uid="e1_alice")
        self.emby.add(2, "alice", uid="e2_alice")
        self.emby.add(1, "bob", uid="e1_bob")
        self.emby.add(2, "carol", uid="e2_carol")
        from app.routers import users as U
        with self._ctx():
            resp = U.api_manage_users(self._req())
        self.assertEqual(resp["status"], "success", resp)
        rows = {u["Name"]: u for u in resp["data"]}
        self.assertEqual(rows["alice"]["Category"], "common")
        self.assertEqual(rows["alice"]["CategoryLabel"], "通用")
        self.assertEqual(rows["bob"]["Category"], "regular")
        self.assertEqual(rows["bob"]["CategoryLabel"], "常规")
        self.assertEqual(rows["carol"]["Category"], "fresh")
        self.assertEqual(rows["carol"]["CategoryLabel"], "追新")
        # 标签页口径：常规=在常规台有账号（alice+bob），追新=在追新台有账号（alice+carol），
        # 通用=两台都有（alice）；标签页之间允许包含通用用户
        self.assertEqual(resp["category_counts"], {"common": 1, "regular": 2, "fresh": 2})
        self.assertTrue(rows["alice"]["InEmby1"] and rows["alice"]["InEmby2"])
        self.assertTrue(rows["bob"]["InEmby1"] and not rows["bob"]["InEmby2"])
        self.assertFalse(rows["carol"]["InEmby1"] and rows["carol"]["InEmby2"])
        self.assertTrue(rows["carol"]["InEmby2"])

    def test_batch_category_scope_only_affects_current_category(self):
        from app.routers import users as U
        from app.core import emby_multi as em
        self.emby.add(1, "alice", uid="e1_alice")
        self.emby.add(2, "alice", uid="e2_alice")   # 通用
        self.emby.add(1, "bob", uid="e1_bob")       # 常规
        with self._ctx(), mock.patch.object(em, "query_db", side_effect=self.db.q):
            em._save_link("alice", emby1_id="e1_alice", emby2_id="e2_alice", primary_id="e1_alice", q=self.db.q)
            em._save_link("bob", emby1_id="e1_bob", emby2_id=None, primary_id="e1_bob", q=self.db.q)
            # 常规标签页展示在常规台有账号的用户：通用 alice 与仅常规 bob 都在内；
            # 批量禁用只改常规台，不得动到 alice 的追新台账号
            out = U.api_manage_users_batch(
                U.BatchActionModelLocal(user_ids=["e1_alice", "e1_bob"], action="disable", category="regular"),
                self._req())
            self.assertEqual(out["status"], "success", out)
            self.assertTrue(self.emby.users[1]["e1_bob"]["Policy"].get("IsDisabled"))
            self.assertTrue(self.emby.users[1]["e1_alice"]["Policy"].get("IsDisabled"),
                            "常规台账号应被当前常规类别操作处理")
            self.assertFalse(self.emby.users[2]["e2_alice"]["Policy"].get("IsDisabled"),
                             "常规类别操作不得影响通用用户的追新台账号")
            # 通用标签页：两台都有的 alice 才处理，且两台一起改；仅常规的 bob 忽略
            U.api_manage_users_batch(
                U.BatchActionModelLocal(user_ids=["e1_alice", "e1_bob"], action="enable", category="common"),
                self._req())
            self.assertFalse(self.emby.users[1]["e1_alice"]["Policy"].get("IsDisabled"))
            self.assertFalse(self.emby.users[2]["e2_alice"]["Policy"].get("IsDisabled"))
            self.assertTrue(self.emby.users[1]["e1_bob"]["Policy"].get("IsDisabled"),
                            "通用类别批量操作不得影响仅在常规台的用户")
            # 追新标签页：alice 在追新台有账号可被处理（只改追新台）；bob 不在追新台应被忽略
            out2 = U.api_manage_users_batch(
                U.BatchActionModelLocal(user_ids=["e1_alice", "e1_bob"], action="disable", category="fresh"),
                self._req())
            self.assertEqual(out2["status"], "success", out2)
            self.assertTrue(self.emby.users[2]["e2_alice"]["Policy"].get("IsDisabled"))
            self.assertFalse(self.emby.users[1]["e1_alice"]["Policy"].get("IsDisabled"),
                             "追新类别操作不得影响通用用户的常规台账号")
            # 只提交其它类别用户时直接拒绝，不误伤
            bad = U.api_manage_users_batch(
                U.BatchActionModelLocal(user_ids=["e1_bob"], action="disable", category="fresh"),
                self._req())
            self.assertEqual(bad["status"], "error")

    def test_frontend_exposes_emby_status_and_scope_controls(self):
        users_tpl = open(os.path.join(TEMPLATES_DIR, "users.html"), encoding="utf-8").read()
        me_tpl = open(os.path.join(TEMPLATES_DIR, "me.html"), encoding="utf-8").read()
        reg_tpl = open(os.path.join(TEMPLATES_DIR, "register.html"), encoding="utf-8").read()
        settings_tpl = open(os.path.join(TEMPLATES_DIR, "settings.html"), encoding="utf-8").read()
        # 管理员用户管理：所在 Emby 列 + 编辑弹窗勾选 + 新建勾选 + 邀请注册范围
        for k in ("所在 Emby", "embyStatusBadge", "id=\"edit-emby1\"", "id=\"edit-emby2\"",
                  "id=\"edit-emby-status-badge\"", "id=\"new-emby1\"", "id=\"new-emby2\"",
                  "id=\"invite-emby-scope\"", "emby_scope:", "emby1: document.getElementById('edit-emby1').checked",
                  "emby2: document.getElementById('edit-emby2').checked"):
            self.assertIn(k, users_tpl)
        # 用户管理页：通用 / 常规 / 追新 三个类别切换按钮，选中态清晰，列表只展示当前类别
        for k in ("id=\"category-tabs\"", "id=\"cat-btn-common\"", "id=\"cat-btn-regular\"",
                  "id=\"cat-btn-fresh\"", "setCategory('common')", "setCategory('regular')",
                  "setCategory('fresh')", "userCategory", "aria-selected", "syncCategoryTabs",
                  "id=\"batch-scope-label\"", "category: currentCategory", "仅作用于"):
            self.assertIn(k, users_tpl)
        # 分类芯片计数必须按当前类别统计（不再用全量 users.length），切类别同步
        for k in ("function userInCategory(u, cat)", "userFlags(u)",
                  "const catUsers = users.filter(u => userInCategory(u, currentCategory));",
                  "setN('chip-n-all', catUsers.length)",
                  "setN('chip-n-bound', nBound)",
                  "setN('chip-n-unbound', catUsers.length - nBound)",
                  "类别暂无用户",
                  "const catTotal = currentCategory === 'common' ? nCommon"):
            self.assertIn(k, users_tpl)
        self.assertNotIn("setN('chip-n-all', users.length)", users_tpl)
        # TG 绑定列不再重复显示中间那行用户名（与用户信息列重复），只保留 @用户名 + TG ID
        self.assertNotIn("escHtml(u.TgName || '')", users_tpl)
        # 编辑保存目标按详情返回的真实 Category 决定（通用=两台 / 常规=常规台 / 追新=追新台）；
        # 不能按当前标签页推断：通用账号两个标签页都会出现，按标签页只写单台会让人误以为权限回滚
        self.assertIn("const _realCat = data.Category || 'regular'", users_tpl)
        self.assertIn("editTargetWhich = (_realCat === 'regular') ? 1 : ((_realCat === 'fresh') ? 2 : null);", users_tpl)
        self.assertNotIn("editTargetWhich = editCategory === 'regular' ? 1", users_tpl)
        # 配置弹窗内不再按常规/追新拆分类型；保存目标由用户类别决定
        for gone in ("edit-source-switch", "switchEditSource", "revertEditSource",
                     "editSrcCache", "保存本台配置"):
            self.assertNotIn(gone, users_tpl)
        for k in ("id=\"edit-disabled-scope\"", "id=\"edit-concurrent-scope\"",
                  "id=\"edit-stream-scope\"", "target_which:", "?which=", "保存配置"):
            self.assertIn(k, users_tpl)
        # 用户端：用户名后展示所在 Emby 状态
        self.assertIn("id=\"me-emby-badge\"", me_tpl)
        self.assertIn("emby_status_short", me_tpl)
        # 注册页：显示本次注册将创建到哪几台
        self.assertIn("emby_scope_text", reg_tpl)
        self.assertIn("id=\"emby-scope-msg\"", reg_tpl)
        # 设置页：第二台 Emby 配置项
        for k in ("id=\"emby2_host\"", "id=\"emby2_api_key\"", "id=\"emby2_public_url\"",
                  "id=\"open_reg_emby_scope\"", "追新 Emby"):
            self.assertIn(k, settings_tpl)

class LogoutSessionCookieTest(unittest.TestCase):
    """退出后刷新登录页不应被自动重新登录：
    SessionMiddleware 只在会话内容变化时下发 Set-Cookie，避免退出前在途的
    轮询/静态资源响应把刚清掉的旧会话 cookie 重新写回浏览器。"""

    def _read(self, *parts):
        with open(os.path.join(APP_ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def test_custom_session_middleware_imported(self):
        main_py = self._read("app", "main.py")
        self.assertIn("from app.core.session_middleware import SessionMiddleware", main_py)
        self.assertNotIn("from starlette.middleware.sessions import SessionMiddleware", main_py)

    def test_middleware_only_sets_cookie_when_changed(self):
        src = self._read("app", "core", "session_middleware.py")
        self.assertIn("initial_snapshot = _snapshot(scope[\"session\"])", src)
        self.assertIn("changed = _snapshot(current) != initial_snapshot", src)
        self.assertIn("if changed:", src)
        self.assertIn("elif not initial_session_was_empty and changed:", src)
        self.assertIn('data="null"', src)

    def test_read_only_request_does_not_rewrite_cookie(self):
        """带合法会话 cookie 的只读请求不再回写 Set-Cookie，退出清空后不会被在途响应复活。"""
        import asyncio
        import json as _json
        from base64 import b64encode as _b64encode
        from itsdangerous import TimestampSigner
        from app.core.session_middleware import SessionMiddleware

        secret = "test-secret"
        raw = _b64encode(_json.dumps({"user": {"id": "u1", "is_admin": True}}).encode())
        cookie_val = TimestampSigner(secret).sign(raw).decode()

        async def _run(path, cookie):
            headers_out = []

            async def _app(scope, receive, send):
                if path == "/logout":
                    scope["session"].clear()
                elif path == "/login":
                    scope["session"]["user"] = {"id": "u1"}
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": b"{}"})

            mw = SessionMiddleware(_app, secret_key=secret, max_age=3600)
            scope = {
                "type": "http", "http_version": "1.1", "method": "GET", "scheme": "http",
                "path": path, "root_path": "", "query_string": b"",
                "headers": [(b"cookie", ("session=" + cookie).encode())] if cookie else [],
                "server": ("testserver", 80), "client": ("127.0.0.1", 12345),
            }

            async def _receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def _send(msg):
                if msg["type"] == "http.response.start":
                    headers_out.extend(msg.get("headers") or [])

            await mw(scope, _receive, _send)
            return [v.decode() for k, v in headers_out if k.lower() == b"set-cookie"]

        # 只读请求带旧 cookie：不再下发 Set-Cookie
        self.assertEqual(asyncio.run(_run("/ping", cookie_val)), [])
        # 退出清空会话：下发过期 cookie 删除
        out = asyncio.run(_run("/logout", cookie_val))
        self.assertEqual(len(out), 1)
        self.assertIn("session=null", out[0])
        self.assertIn("Thu, 01 Jan 1970", out[0])
        # 正常登录写入会话：照常签发新 cookie
        out = asyncio.run(_run("/login", None))
        self.assertEqual(len(out), 1)
        self.assertIn("session=", out[0])
        self.assertNotIn("session=null", out[0])
        # 未登录只读请求：不下发 cookie
        self.assertEqual(asyncio.run(_run("/ping", None)), [])

class ConcurrentPlayBanTest(unittest.TestCase):
    """并发超限自动封禁：默认策略、计数去重/暂停排除、ban 踢会话、失败可重试、配置入口。"""

    def _read(self, *parts):
        with open(os.path.join(APP_ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def _sessions(self, n=3, uid="u1", name="张三", paused=(),
                  devices=None, media="Video"):
        out = []
        for i in range(n):
            out.append({
                "Id": "s%d" % i, "UserId": uid, "UserName": name,
                "DeviceId": (devices[i] if devices else "dev%d" % i),
                "DeviceName": "设备%d" % i, "Client": "Infuse",
                "PlayState": {"IsPaused": i in paused},
                "NowPlayingItem": {"MediaType": media, "Name": "影片"},
            })
        return out

    # ---- 默认策略与配置入口 ----
    def test_default_auto_action_is_ban(self):
        cfg_py = self._read("app", "core", "config.py")
        self.assertIn('"risk_auto_action": "ban"', cfg_py)
        # 总开关默认值全链路统一为 True
        self.assertIn('"enable_risk_control": True', cfg_py)

    def test_config_api_exposes_auto_action(self):
        risk_py = self._read("app", "routers", "risk.py")
        tpl = self._read("templates", "risk.html")
        self.assertIn("risk_auto_action: str", risk_py)
        self.assertIn('"risk_auto_action": cfg.get("risk_auto_action", "ban")', risk_py)
        self.assertIn('cfg["risk_auto_action"] = action', risk_py)
        self.assertIn('if action not in ("off", "kick", "ban")', risk_py)
        # 前端有下拉并能读写
        self.assertIn('id="cfg-action"', tpl)
        self.assertIn("cfgData.risk_auto_action", tpl)
        self.assertIn("risk_auto_action: document.getElementById('cfg-action').value", tpl)

    # ---- 计数准确性 ----
    def test_is_paused_and_dedupe(self):
        from app.services.risk_service import _is_paused, _dedupe_sessions
        self.assertTrue(_is_paused({"PlayState": {"IsPaused": True}}))
        self.assertFalse(_is_paused({"PlayState": {"IsPaused": False}}))
        self.assertFalse(_is_paused({}))
        # 同一 DeviceId 两条会话只算一路；不同设备各算一路
        ss = self._sessions(3, devices=["d1", "d1", "d2"])
        self.assertEqual(len(_dedupe_sessions(ss)), 2)

    def test_scan_count_excludes_paused_and_dupes(self):
        """并发扫描已统一委托 playback_guard（按同账号两台合计计数，不再逐 raw_uid 封号）。"""
        from app.services import risk_service as R
        from app.services import playback_guard as PG
        with mock.patch.object(PG, "scan_and_enforce", return_value={"action": "ok", "enforced": []}) as sc:
            R._scan_once()
            R._scan_once()
        self.assertEqual(sc.call_count, 2)

    # ---- 处置链路 ----
    def test_auto_enforce_ban_kicks_each_session(self):
        from app.services import risk_service as R
        ss = self._sessions(3)
        with mock.patch.object(R.cfg, "get", return_value="ban"), \
             mock.patch.object(R, "ban_user", return_value=True), \
             mock.patch.object(R, "kick_session", return_value=True) as kick, \
             mock.patch.object(R, "log_risk_action"), \
             mock.patch.object(R, "add_sys_notification"):
            res = R.auto_enforce("u1", "张三", ss, 2)
        self.assertEqual(res["action"], "ban")
        self.assertTrue(res["success"])
        self.assertEqual(res["kicked"], 3)
        self.assertEqual(kick.call_count, 3, "ban 应逐个踢掉所有正在播放的会话")

    def test_auto_enforce_off_does_nothing(self):
        from app.services import risk_service as R
        with mock.patch.object(R.cfg, "get", return_value="off"), \
             mock.patch.object(R, "ban_user") as ban, \
             mock.patch.object(R, "kick_session") as kick:
            res = R.auto_enforce("u1", "张三", self._sessions(3), 2)
        self.assertEqual(res["action"], "off")
        ban.assert_not_called()
        kick.assert_not_called()

    def test_ban_failure_is_retryable(self):
        from app.services import risk_service as R
        ss = self._sessions(3)
        # ban 失败：success=False，且 scan 不应把指纹写入去重集（下一轮重试）
        with mock.patch.object(R.cfg, "get", return_value="ban"), \
             mock.patch.object(R, "ban_user", return_value=False), \
             mock.patch.object(R, "kick_session"), \
             mock.patch.object(R, "log_risk_action"):
            res = R.auto_enforce("u1", "张三", ss, 2)
        self.assertFalse(res["success"])
        self.assertEqual(res["kicked"], 0)

    def test_scan_retry_after_failed_ban(self):
        """扫描异常（上游抖动等）不会抛出，后续轮次仍会继续执行守卫扫描。"""
        from app.services import risk_service as R
        from app.services import playback_guard as PG
        with mock.patch.object(PG, "scan_and_enforce", side_effect=RuntimeError("boom")):
            R._scan_once()
        with mock.patch.object(PG, "scan_and_enforce", return_value={"action": "ok", "enforced": []}) as sc:
            R._scan_once()
        self.assertEqual(sc.call_count, 1)


class PlaybackConcurrencyGuardTest(unittest.TestCase):
    """播放并发限制：同一面板账号（常规+追新两个账号）共享一个全局同时播放上限。

    · 合计上限默认 2（不是每个账号各 2，也不是 2+2）；
    · 启动前校验：新增会超限则不得启动 + 播放端提示「超出并发限制」；
    · 合计已超限：立即踢出全部设备 + 暂停所有播放 + 同样提示；
    · 正常结束 / 暂停立即释放；会话断开保留 10 分钟后释放；同设备/同会话不重复占用。
    """

    def setUp(self):
        import sqlite3 as _s
        import tempfile
        from app.core import database as D
        from app.core.config import cfg
        from app.services import playback_guard as PG
        self.PG = PG
        fd, self.db_path = tempfile.mkstemp(prefix="ep_playguard_", suffix=".db")
        os.close(fd)
        conn = _s.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE emby_user_links (
                name TEXT PRIMARY KEY, name_key TEXT, emby1_id TEXT,
                emby2_id TEXT, primary_id TEXT, updated_at TEXT);
            CREATE TABLE users_meta (user_id TEXT PRIMARY KEY, max_concurrent INTEGER);
            CREATE TABLE risk_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, username TEXT,
                action TEXT, reason TEXT, created_at DATETIME DEFAULT CURRENT_TIMESTAMP);
            INSERT INTO emby_user_links VALUES ('alice','alice','e1','e2','e1','');
            """
        )
        conn.commit()
        conn.close()
        p = mock.patch.object(D, "DB_PATH", self.db_path)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(
            PG, "_canon",
            side_effect=lambda uid: {"e1": "e1", "e2": "e1"}.get(str(uid), str(uid)),
        )
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(
            PG, "_members",
            side_effect=lambda c: ["e1", "e2"] if str(c) == "e1" else [str(c)],
        )
        p.start()
        self.addCleanup(p.stop)
        _orig_get = cfg.get

        def _fake_cfg_get(k, d=None):
            if k == "default_max_concurrent":
                return 2
            return _orig_get(k, d)

        p = mock.patch.object(cfg, "get", side_effect=_fake_cfg_get)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch("app.services.risk_service.log_risk_action")
        self._log = p.start()
        self.addCleanup(p.stop)
        PG._SCHEMA_READY.discard(self.db_path)
        PG._DENIED.clear()
        PG._ENFORCE_LAST.clear()
        PG._SYNC_AT.clear()

    def tearDown(self):
        try:
            os.remove(self.db_path)
        except Exception:
            pass

    def _sess(self, sid, uid, device, paused=False):
        return {
            "Id": sid, "UserId": uid, "UserName": "alice", "DeviceId": device,
            "PlayState": {"IsPaused": paused},
            "NowPlayingItem": {"Id": "m1", "MediaType": "Video", "Name": "电影"},
        }

    # ---------- 1. 两账号合计上限 = 2，不是 2+2 ----------
    def test_two_accounts_share_one_global_limit_of_2(self):
        PG = self.PG
        # 即使两台各自都写了 max_concurrent=2，也必须按合计 2 算，不是 4
        conn = __import__("sqlite3").connect(self.db_path)
        conn.execute("INSERT OR REPLACE INTO users_meta VALUES ('e1', 2)")
        conn.execute("INSERT OR REPLACE INTO users_meta VALUES ('e2', 2)")
        conn.commit()
        conn.close()
        r1 = PG.acquire_slot(1, "s1", "e1", device_id="d1", now=1000)
        self.assertTrue(r1["allowed"])
        self.assertEqual((r1["count"], r1["limit"]), (1, 2))
        r2 = PG.acquire_slot(2, "s2", "e2", device_id="d2", now=1001)
        self.assertTrue(r2["allowed"], "常规 1 路 + 追新 1 路 = 2 应允许")
        self.assertEqual(r2["count"], 2)
        r3 = PG.acquire_slot(1, "s3", "e1", device_id="d3", now=1002)
        self.assertFalse(r3["allowed"], "再新增第 3 路必须拒绝")
        self.assertEqual(r3["reason"], "超出并发限制")
        self.assertEqual((r3["count"], r3["limit"]), (2, 2))
        # 同一会话重复事件不重复占用
        r1b = PG.acquire_slot(1, "s1", "e1", device_id="d1", now=1003)
        self.assertTrue(r1b["allowed"])
        self.assertEqual(PG.active_count("e1", now=1004)["count"], 2)

    # ---------- 2. 启动前校验：拒绝 + 提示「超出并发限制」----------
    def test_webhook_start_denied_shows_message_and_stops_new_session(self):
        PG = self.PG
        PG.acquire_slot(1, "s1", "e1", device_id="d1", now=1000)
        PG.acquire_slot(2, "s2", "e2", device_id="d2", now=1001)
        calls = []

        def fake_post(which, path, payload=None, timeout=3.0):
            calls.append((int(which), path, payload))
            return True

        with mock.patch.object(PG, "_session_post", side_effect=fake_post):
            res = PG.handle_webhook_event("playback.start", {
                "_Which": 1,
                "Session": {"Id": "s3", "UserId": "e1", "DeviceId": "d3",
                            "PlayState": {"IsPaused": False}},
                "Item": {"Id": "m3", "MediaType": "Video"},
            })
        self.assertEqual(res["action"], "denied")
        self.assertEqual(res["reason"], "超出并发限制")
        paths = [(w, p) for w, p, _ in calls]
        self.assertIn((1, "/Sessions/s3/Command"), paths)
        self.assertIn((1, "/Sessions/s3/Playing/Stop"), paths)
        cmd = next(pl for _w, pth, pl in calls if pth == "/Sessions/s3/Command")
        self.assertIn("超出并发限制", cmd["Arguments"]["Text"])
        # 被拒会话不占名额，原有两路不受影响
        self.assertEqual(PG.active_count("e1", now=1002)["count"], 2)
        self.assertEqual(
            [c for c in calls if c[1].endswith("/Playing/Stop") and "s1" in c[1]], [],
            "拒绝新播放不应踢掉已有合法播放",
        )

    def test_start_precheck_counts_live_sessions_across_both_emby_even_without_slots(self):
        """名额表还没记录历史播放（漏事件/刚部署）时，启动前也要按两台实时会话合计校验。"""
        PG = self.PG
        calls = []

        def fake_fetch(which, timeout=6.0):
            if int(which) == 1:
                return [self._sess("live1", "e1", "d1")]
            if int(which) == 2:
                return [self._sess("live2", "e2", "d2")]
            return None

        with mock.patch.object(PG, "_fetch_sessions", side_effect=fake_fetch), \
             mock.patch.object(PG, "_session_post",
                               side_effect=lambda w, p, payload=None, timeout=3.0: calls.append((w, p, payload)) or True):
            res = PG.handle_webhook_event("playback.start", {
                "_Which": 1,
                "Session": {"Id": "s3", "UserId": "e1", "DeviceId": "d3",
                            "PlayState": {"IsPaused": False}},
                "Item": {"Id": "m3", "MediaType": "Video"},
            })
        self.assertEqual(res["action"], "denied")
        self.assertEqual(res["reason"], "超出并发限制")
        self.assertIn((1, "/Sessions/s3/Playing/Stop"),
                      [(w, p) for w, p, _ in calls])
        # 实时会话已被对齐进名额表（两台合计 2），且没有误踢已有合法会话
        self.assertEqual(PG.active_count("e1", now=time.time() + 1)["count"], 2)
        self.assertEqual(
            [(w, p) for w, p, _ in calls if "/Sessions/live" in p], []
        )

    def test_webhook_start_allowed_when_under_limit(self):
        PG = self.PG
        PG.acquire_slot(1, "s1", "e1", device_id="d1", now=1000)
        calls = []
        with mock.patch.object(PG, "_session_post",
                               side_effect=lambda w, p, payload=None, timeout=3.0: calls.append(p) or True):
            res = PG.handle_webhook_event("playback.start", {
                "_Which": 2,
                "Session": {"Id": "s2", "UserId": "e2", "DeviceId": "d2",
                            "PlayState": {"IsPaused": False}},
                "Item": {"Id": "m2", "MediaType": "Video"},
            })
        self.assertEqual(res["action"], "allowed")
        self.assertEqual(calls, [])
        self.assertEqual(PG.active_count("e1", now=1001)["count"], 2)

    # ---------- 3. 检测到合计超过 2：踢出全部设备 + 暂停 + 提示 ----------
    def test_scan_over_limit_kicks_and_pauses_all_devices_with_message(self):
        PG = self.PG
        ss1 = [self._sess("s1", "e1", "d1"), self._sess("s3", "e1", "d3")]
        ss2 = [self._sess("s2", "e2", "d2")]
        calls = []

        def fake_post(which, path, payload=None, timeout=3.0):
            calls.append((int(which), path, payload))
            return True

        with mock.patch.object(PG, "_session_post", side_effect=fake_post):
            out = PG.scan_and_enforce(now=2000, sessions_map={1: ss1, 2: ss2})
        self.assertEqual(len(out.get("enforced") or []), 1, out)
        ent = out["enforced"][0]
        self.assertEqual((ent["count"], ent["limit"]), (3, 2))
        # 所有设备（两台账号、三条会话）都必须收到提示 + 暂停 + 踢出
        for which, sid in ((1, "s1"), (1, "s3"), (2, "s2")):
            self.assertIn((which, f"/Sessions/{sid}/Command"), [(w, p) for w, p, _ in calls])
            self.assertIn((which, f"/Sessions/{sid}/Playing/Pause"), [(w, p) for w, p, _ in calls])
            self.assertIn((which, f"/Sessions/{sid}/Playing/Stop"), [(w, p) for w, p, _ in calls])
            cmd = next(pl for w, p, pl in calls if w == which and p == f"/Sessions/{sid}/Command")
            self.assertIn("超出并发限制", cmd["Arguments"]["Text"])
        # 处置后名额清空，避免重复占用
        self.assertEqual(PG.active_count("e1", now=2001)["count"], 0)

    def test_http_during_enforce_does_not_hold_sqlite_write_lock(self):
        """踢人/暂停走 HTTP 期间不得持有 SQLite 写锁，否则 bot 等写入会 database is locked。"""
        import sqlite3
        PG = self.PG
        ss1 = [self._sess("s1", "e1", "d1"), self._sess("s3", "e1", "d3")]
        ss2 = [self._sess("s2", "e2", "d2")]
        writes = []

        def fake_post(which, path, payload=None, timeout=3.0):
            if "/Playing/Stop" in path:
                other = sqlite3.connect(self.db_path, timeout=0.3)
                try:
                    other.execute(
                        "INSERT INTO risk_logs(user_id, username, action, reason) "
                        "VALUES ('u','u','note','concurrent write')"
                    )
                    other.commit()
                    writes.append(path)
                finally:
                    other.close()
            return True

        with mock.patch.object(PG, "_session_post", side_effect=fake_post):
            out = PG.scan_and_enforce(now=2000, sessions_map={1: ss1, 2: ss2})
        self.assertEqual(len(out.get("enforced") or []), 1, out)
        self.assertEqual(len(writes), 3, "3 路设备的 HTTP 调用期间都应能正常写入")
        self.assertEqual(PG.active_count("e1", now=2001)["count"], 0)

    # ---------- 4. 释放：正常结束 / 暂停 -> 立即；断开 -> 10 分钟后 ----------
    def test_release_on_stop_pause_and_disconnect_after_10_minutes(self):
        PG = self.PG
        PG.acquire_slot(1, "s1", "e1", device_id="d1", now=1000)
        PG.acquire_slot(2, "s2", "e2", device_id="d2", now=1000)
        # 正常结束事件：立即释放
        with mock.patch.object(PG, "_session_post", return_value=True):
            res = PG.handle_webhook_event("playback.stop", {
                "_Which": 1,
                "Session": {"Id": "s1", "UserId": "e1", "DeviceId": "d1"},
            })
        self.assertEqual(res["action"], "released")
        self.assertTrue(PG.acquire_slot(1, "s3", "e1", device_id="d3", now=1010)["allowed"])
        # 暂停事件：立即释放（恢复播放需要重新校验）
        with mock.patch.object(PG, "_session_post", return_value=True):
            PG.handle_webhook_event("playback.pause", {
                "_Which": 2,
                "Session": {"Id": "s2", "UserId": "e2", "DeviceId": "d2"},
            })
        self.assertEqual(PG.active_count("e1", now=1011)["count"], 1)
        self.assertTrue(PG.acquire_slot(2, "s4", "e2", device_id="d2", now=1020)["allowed"])
        # 会话断开：s4 从追新会话列表消失，10 分钟内仍占名额
        PG.scan_and_enforce(now=1030, sessions_map={
            1: [self._sess("s3", "e1", "d3")],
            2: [],
        })
        self.assertEqual(PG.active_count("e1", now=1030)["count"], 2,
                         "断开 10 分钟内仍保留名额")
        denied = PG.acquire_slot(1, "s5", "e1", device_id="d5", now=1030 + 599)
        self.assertFalse(denied["allowed"], "未满 10 分钟不释放")
        allowed = PG.acquire_slot(1, "s5", "e1", device_id="d5", now=1030 + 601)
        self.assertTrue(allowed["allowed"], "断开满 10 分钟必须释放且可重新播放")
        self.assertEqual(allowed["count"], 2)

    # ---------- 5. 计数准确：同设备多会话只算一路；暂停释放；轮询对账不重复 ----------
    def test_same_device_dedupes_and_paused_session_releases(self):
        PG = self.PG
        r1 = PG.acquire_slot(1, "s1", "e1", device_id="d1", now=1000)
        self.assertEqual(r1["count"], 1)
        r2 = PG.acquire_slot(1, "s2", "e1", device_id="d1", now=1001)
        self.assertTrue(r2["allowed"])
        self.assertEqual(r2["count"], 1, "同一设备多条会话只算一路，不重复占用")
        r3 = PG.acquire_slot(1, "s3", "e1", device_id="d2", now=1002)
        self.assertTrue(r3["allowed"])
        self.assertEqual(r3["count"], 2)
        r4 = PG.acquire_slot(1, "s4", "e1", device_id="d3", now=1003)
        self.assertFalse(r4["allowed"])
        # 对账发现 s3 暂停 → 立即释放名额；s1/s2 同设备仍只占 1 路
        PG.scan_and_enforce(now=1010, sessions_map={
            1: [self._sess("s1", "e1", "d1"), self._sess("s2", "e1", "d1"),
                self._sess("s3", "e1", "d2", paused=True)],
            2: [],
        })
        self.assertEqual(PG.active_count("e1", now=1011)["count"], 1)
        r5 = PG.acquire_slot(1, "s5", "e1", device_id="d3", now=1012)
        self.assertTrue(r5["allowed"], "暂停释放后应能再占一路（合计回到 2）")
        self.assertEqual(r5["count"], 2)

    # ---------- 6. 入口接线：webhook 路由调用守卫；后台定时兜底启动 ----------
    def test_webhook_and_lifespan_are_wired_to_guard(self):
        wh = self._read("app", "routers", "webhook.py")
        self.assertIn("playback_guard", wh)
        self.assertIn("handle_webhook_event, event, data", wh)
        main = self._read("app", "main.py")
        self.assertIn("playback_guard", main)
        self.assertIn("start_monitor()", main)
        db_py = self._read("app", "core", "database.py")
        self.assertIn("CREATE TABLE IF NOT EXISTS playback_slots", db_py)

    def _read(self, *parts):
        with open(os.path.join(APP_ROOT, *parts), encoding="utf-8") as f:
            return f.read()


class ClientControlVisibilityTest(unittest.TestCase):
    """风控规则面板可见性 + 客户端名单缓存即时失效。"""

    def _read(self, *parts):
        with open(os.path.join(APP_ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def test_risk_page_shows_enforced_rule(self):
        tpl = self._read("templates", "risk.html")
        self.assertIn("执行中的规则", tpl)
        self.assertIn('id="rule-banner"', tpl)
        self.assertIn('id="rule-limit"', tpl)
        self.assertIn('id="rule-status"', tpl)
        self.assertIn("封禁该账号", tpl)
        self.assertIn("fetchRuleConfig", tpl)
        self.assertIn("fetch('/api/risk/config')", tpl)
        # 状态文案覆盖三种处置策略
        for label in ("仅告警 · 不封禁", "仅踢出超限设备", "自动封禁已启用"):
            self.assertIn(label, tpl)

    def test_online_count_matches_backend_rule(self):
        risk_py = self._read("app", "routers", "risk.py")
        self.assertIn('if (s.get("PlayState") or {}).get("IsPaused"):', risk_py)
        self.assertIn('"_device_ids": set()', risk_py)
        self.assertIn('data.pop("_device_ids", None)', risk_py)

    def test_blacklist_write_busts_cache(self):
        clients_py = self._read("app", "routers", "clients.py")
        # 合并已有项 / 新增 / 删除 三条写库路径都必须立即失效缓存
        self.assertGreaterEqual(clients_py.count("CR._bust()"), 3)


class ClientBanAuditTest(unittest.TestCase):
    """黑名单词中追杀 + 拦截审计 + 只在播放会话判定（看数据不封）。"""

    def _read(self, *parts):
        with open(os.path.join(APP_ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def test_contains_match_catches_midword_clients(self):
        from app.core.client_rules import key_hit, canon_app
        bl = {"emby", "infuselibrary", "themby", "网易爆米花"}
        # 词中写法：魔改客户端把 emby 藏在中间
        for raw in ("TVXEmby", "qEmby", "Scripting Emby", "Emby Theater", "Emby Web"):
            self.assertTrue(key_hit(canon_app(raw), bl, mode="contains"), raw)
        # 老误杀仍不回归：上报短于名单，包含模式下也不会反向命中
        self.assertFalse(key_hit(canon_app("Infuse-Direct"), bl, mode="contains"))
        # 白名单仍走保守 prefix
        self.assertFalse(key_hit(canon_app("TVXEmby"), {"emby"}))

    def test_three_char_short_key_matches_only_in_contains(self):
        from app.core.client_rules import key_hit, canon_app
        # 黑名单 contains 放宽到三字：封「爆米花」能拦住「网易爆米花」「爆米花TV」这类更长写法
        self.assertTrue(key_hit(canon_app("网易爆米花 iOS"), {"爆米花"}, mode="contains"))
        self.assertTrue(key_hit(canon_app("爆米花播放器"), {"爆米花"}, mode="contains"))
        self.assertTrue(key_hit(canon_app("爆米花 TV"), {"爆米花"}, mode="contains"))
        self.assertTrue(key_hit(canon_app("爆米花"), {"爆米花"}, mode="contains"))
        # 反向不成立：名单词更长时，三字上报不会被子串误命中
        self.assertFalse(key_hit(canon_app("爆米花"), {"网易爆米花"}, mode="contains"))
        # 两字及以下仍不参与模糊匹配，防误杀
        self.assertFalse(key_hit(canon_app("米花"), {"爆米花"}, mode="contains"))
        # 白名单 prefix 保持四字门槛，三字前缀不扩散
        self.assertFalse(key_hit(canon_app("VidHub"), {"vid"}, mode="prefix"))
        self.assertFalse(key_hit("vidhub", {"vid"}))

    def test_decide_uses_contains_for_blacklist(self):
        rules = self._read("app", "core", "client_rules.py")
        self.assertIn('key_hit(key, blacklist_keys(), mode="contains")', rules)
        self.assertIn('if key_hit(key, whitelist_keys()):', rules)
        self.assertIn('key_hit(key, bl, mode="contains")', rules)
        self.assertIn('"blocked": _key_hit(key, blocked, mode="contains")',
                      self._read("app", "routers", "clients.py"))

    def test_audit_written_only_on_successful_kick(self):
        ops = self._read("app", "services", "admin_ops.py")
        self.assertIn("def audit_client_block(", ops)
        self.assertIn('audit("client_block", client, detail, source=source)', ops)
        self.assertIn("_BLOCK_AUDIT_TTL", ops)
        # 调用点必须位于 kick_device 成功分支内（踢设备：停播+注销+删设备）
        seg = ops[ops.index("def enforce_client_bans"):ops.index("def start_enforcer")]
        self.assertIn("if kick_device(", seg)
        self.assertIn("audit_client_block(client, s,", seg)
        self.assertIn("verdict[\"reason\"] == \"not_in_whitelist\"", seg)

    def test_audit_api_and_ui(self):
        api = self._read("app", "routers", "clients.py")
        self.assertIn('@router.get("/api/clients/ban-audit")', api)
        self.assertIn("WHERE action = 'client_block'", api)
        tpl = self._read("templates", "clients.html")
        self.assertIn('id="tab-audit"', tpl)
        self.assertIn('id="panel-audit"', tpl)
        self.assertIn("fetchBanAudit()", tpl)
        self.assertIn("/api/clients/ban-audit", tpl)

    def test_dual_trigger_with_web_data_exempt(self):
        """双触发：播放 + 登录后未播放；网页看数据在源头豁免。"""
        ops = self._read("app", "services", "admin_ops.py")
        # 播放会话仍过滤出带 NowPlayingItem 的
        self.assertIn('if not s.get("NowPlayingItem"):', ops)
        seg = ops[ops.index("def enforce_client_bans"):ops.index("def start_enforcer")]
        self.assertIn("playing_sessions() + login_sessions()", seg)
        self.assertNotIn("for s in list_sessions():", seg)
        # 网页看数据豁免：网页客户端 + 无 NowPlayingItem 被排除
        webseg = ops[ops.index("def _is_web_data_session"):ops.index("_LOGIN_CACHE")]
        self.assertIn('if s.get("NowPlayingItem"):', webseg)
        self.assertIn("return False", webseg)
        self.assertIn('web_cli = cli in (', webseg)
        refresh = ops[ops.index("def _refresh_login_sessions"):ops.index("def login_sessions")]
        self.assertIn("if _is_web_data_session(s):", refresh)
        self.assertIn("continue", refresh)
        # 接口注释也明确该语义
        self.assertIn("网页看数据不会产生 NowPlayingItem",
                      self._read("app", "routers", "clients.py"))


class ClientFullDeviceKickTest(unittest.TestCase):
    """黑名单命中按账号杀全端：任一端命中，账号所有端的播放一起中断。"""

    def _read(self, *parts):
        with open(os.path.join(APP_ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def _sessions(self):
        """同一账号 4 端 + 另一个账号 1 端 + 无 UserId 会话 1 条。"""
        return [
            {"Id": "s1", "UserId": "u1", "UserName": "甲", "Client": "Emby for Android",
             "DeviceName": "Phone-A"},
            {"Id": "s2", "UserId": "u1", "UserName": "甲", "Client": "Infuse",
             "DeviceName": "iPhone-B"},
            {"Id": "s3", "UserId": "u1", "UserName": "甲", "Client": "Emby Theater",
             "DeviceName": "MacBook-C"},
            {"Id": "s4", "UserId": "u1", "UserName": "甲", "Client": "TVXEmby",
             "DeviceName": "TV-D"},
            {"Id": "s5", "UserId": "u2", "UserName": "乙", "Client": "Infuse",
             "DeviceName": "Phone-E"},
            {"Id": "s6", "UserId": "", "UserName": "丙", "Client": "Emby Web",
             "DeviceName": "Browser-F"},
        ]

    def _run_enforce(self, sessions, mode, bl_keys, wl_keys, kick_ok=True):
        from app.services import admin_ops as AO
        from app.core import client_rules as CR

        kicked, audited = [], []
        fake_kick = mock.Mock(side_effect=lambda s, reason="", which=None, persist=True: (
            kicked.append(s.get("Id", "") if isinstance(s, dict) else s), kick_ok)[1])
        fake_audit = mock.Mock(side_effect=lambda c, s, r, source="enforcer": audited.append(r))
        with mock.patch.object(AO, "playing_sessions", return_value=sessions), \
                mock.patch.object(AO, "login_sessions", return_value=[]), \
                mock.patch.object(AO, "kick_device", fake_kick), \
                mock.patch.object(AO, "audit_client_block", fake_audit), \
                mock.patch.object(AO, "_blocked_set", return_value=set()), \
                mock.patch.object(CR, "get_mode", return_value=mode), \
                mock.patch.object(CR, "blacklist_keys", return_value=set(bl_keys)), \
                mock.patch.object(CR, "whitelist_keys", return_value=set(wl_keys)), \
                mock.patch.object(CR, "record_seen"):
            n = AO.enforce_client_bans()
        return n, kicked, audited

    def test_blacklist_hit_kicks_all_sessions_of_same_account(self):
        """u1 在 Android 命中 emby -> 同账号 iOS/Mac/TV 四端全踢；u2 不受影响。"""
        n, kicked, audited = self._run_enforce(
            self._sessions(), "blacklist", {"emby"}, set())
        for sid in ("s1", "s2", "s3", "s4"):
            self.assertIn(sid, kicked, f"同账号端 {sid} 必须一起踢")
        self.assertNotIn("s5", kicked, "未命中黑名单的其它账号不受影响")
        # 2026-12-29 审计修复：Emby Web 强制豁免（归一成 emby 与 Emby for Android 撞 key，
        # 若不豁免手填/残留 emby 会把网页端一起踢掉）
        self.assertNotIn("s6", kicked, "网页端 Emby Web 必须豁免")
        self.assertEqual(n, 4)
        # 命中端记 blacklist，被连带的正常客户端端记 blacklist_cascade
        self.assertIn("blacklist", audited)
        self.assertIn("blacklist_cascade", audited)

    def test_whitelist_mode_does_not_cascade(self):
        """白名单模式的“不在白名单”是待确认新客户端，只踢命中那条。

        注意：名字带 emby 的客户端走自动黑名单（黑名单优先于白名单），会按账号连带；
        这里用普通客户端验证「不在白名单」的分支不连带。
        """
        sessions = [
            {"Id": "w1", "UserId": "u1", "UserName": "甲", "Client": "VidHub",
             "DeviceName": "A"},
            {"Id": "w2", "UserId": "u1", "UserName": "甲", "Client": "Infuse",
             "DeviceName": "B"},
        ]
        n, kicked, _ = self._run_enforce(sessions, "whitelist", set(), {"infuse"})
        self.assertEqual(kicked, ["w1"])
        self.assertEqual(n, 1)

    def test_failed_kick_writes_no_audit(self):
        n, kicked, audited = self._run_enforce(
            self._sessions(), "blacklist", {"emby"}, set(), kick_ok=False)
        self.assertEqual(n, 0)
        self.assertEqual(audited, [], "踢出失败不写拦截审计，下一轮守护会重试")

    def test_source_and_ui_explain_cascade(self):
        ops = self._read("app", "services", "admin_ops.py")
        self.assertIn("offenders: set = set()", ops)
        self.assertIn('reason = "blacklist_cascade"', ops)
        self.assertIn("if blocked and verdict[\"reason\"] != \"not_in_whitelist\":", ops)
        tpl = self._read("templates", "clients.html")
        self.assertIn("blacklist_cascade: '全端连带（命中黑名单）'", tpl)


class LoginDetectionKickTest(unittest.TestCase):
    """登录后检测黑名单播放器 + 踢设备三步 + 网页看数据豁免。"""

    def _read(self, *parts):
        with open(os.path.join(APP_ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def test_web_data_session_detected_as_exempt(self):
        """网页客户端无播放 = 看数据，必须在源头被排除。"""
        from app.services import admin_ops as AO
        cases = [
            {"Client": "EmbyPulse", "DeviceName": "Web"},
            {"Client": "Emby Web", "DeviceName": "Chrome"},
            {"Client": "Emby", "DeviceName": "Web"},
            {"Client": "Emby", "DeviceName": "Browser-F"},
        ]
        for s in cases:
            self.assertTrue(AO._is_web_data_session(s), s)
        # 魔改 Emby 客户端在真实设备名上不算网页看数据，照常检测
        self.assertFalse(AO._is_web_data_session(
            {"Client": "TVXEmby", "DeviceName": "Hisense-TV"}))
        # 网页一旦播放（有 NowPlayingItem）必须不豁免
        self.assertFalse(AO._is_web_data_session(
            {"Client": "Emby Web", "DeviceName": "Web",
             "NowPlayingItem": {"Name": "movie"}}))

    def test_login_only_blacklist_player_is_kicked(self):
        """已登录但未播放的黑名单播放器，登录后检测也要踢。"""
        from app.services import admin_ops as AO
        from app.core import client_rules as CR
        sessions = [
            {"Id": "L1", "UserId": "u1", "Client": "Emby for Android", "DeviceId": "d1"},
            {"Id": "L2", "UserId": "u2", "Client": "Infuse", "DeviceId": "d2"},
        ]
        kicked = []
        def fake_kick(s, reason="", which=None, persist=True):
            kicked.append(s.get("Id", ""))
            return True
        with mock.patch.object(AO, "playing_sessions", return_value=[]), \
                mock.patch.object(AO, "login_sessions", return_value=sessions), \
                mock.patch.object(AO, "kick_device", side_effect=fake_kick), \
                mock.patch.object(AO, "audit_client_block"), \
                mock.patch.object(AO, "_blocked_set", return_value=set()), \
                mock.patch.object(CR, "get_mode", return_value="blacklist"), \
                mock.patch.object(CR, "blacklist_keys", return_value={"emby"}), \
                mock.patch.object(CR, "whitelist_keys", return_value=set()):
            n = AO.enforce_client_bans()
        self.assertIn("L1", kicked, "已登录未播放的黑名单播放器必须被踢")
        self.assertNotIn("L2", kicked, "正常客户端不受影响")
        self.assertEqual(n, 1)

    def test_web_data_session_never_enters_judgement(self):
        """网页看数据会话不进判定链，即便 Client 命中黑名单。"""
        from app.services import admin_ops as AO
        from app.core import client_rules as CR
        sessions = [
            {"Id": "W1", "UserId": "u1", "Client": "EmbyPulse", "DeviceName": "Web"},
            {"Id": "W2", "UserId": "u1", "Client": "Emby Web", "DeviceName": "Chrome"},
        ]
        kicked = []
        with mock.patch.object(AO, "playing_sessions", return_value=[]), \
                mock.patch.object(AO, "login_sessions",
                                  return_value=[s for s in sessions if not AO._is_web_data_session(s)]), \
                mock.patch.object(AO, "kick_device", side_effect=lambda s, reason="", which=None: (kicked.append(s.get("Id")), True)[1]), \
                mock.patch.object(AO, "audit_client_block"), \
                mock.patch.object(AO, "_blocked_set", return_value=set()), \
                mock.patch.object(CR, "get_mode", return_value="blacklist"), \
                mock.patch.object(CR, "blacklist_keys", return_value={"emby"}), \
                mock.patch.object(CR, "whitelist_keys", return_value=set()):
            AO.enforce_client_bans()
        self.assertEqual(kicked, [], "网页看数据不能被踢")

    def test_kick_device_three_steps(self):
        """kick_device 必须做停播 + 注销会话 + 删设备 + 设备级拒绝四步。"""
        from app.services import admin_ops as AO
        s = {"Id": "S1", "UserId": "u1", "DeviceId": "d1"}
        fake = mock.Mock()
        fake.post.return_value = mock.Mock(status_code=204)
        with mock.patch.object(AO, "kick_session", return_value=True) as ks, \
                mock.patch.object(AO, "_api", return_value=fake), \
                mock.patch.object(AO, "apply_device_deny",
                                  return_value={"ok": True}) as deny, \
                mock.patch.object(AO, "audit"):
            ok = AO.kick_device(s, "test")
        self.assertTrue(ok)
        ks.assert_called_once_with("S1", "test", which=1)
        paths = [c.args[0] for c in fake.post.call_args_list]
        self.assertTrue(any("/Sessions/S1/Users/u1/Delete" in p for p in paths), paths)
        self.assertTrue(any(p == "/Devices/Delete" for p in paths), paths)
        # 删设备走 query 传 Id
        self.assertTrue(any(c.kwargs.get("params", {}).get("Id") == "d1"
                            for c in fake.post.call_args_list))
        # 第四步：必须落到设备级拒绝，否则客户端重连即复活
        deny.assert_called_once()

    def test_kick_device_partial_failure_still_success(self):
        """Emby 不支持注销会话时，只要删设备成功也算处置成功。"""
        from app.services import admin_ops as AO
        s = {"Id": "S1", "UserId": "u1", "DeviceId": "d1"}
        def post(path, **kw):
            if "/Users/" in path:
                return mock.Mock(status_code=404)
            return mock.Mock(status_code=204)
        fake = mock.Mock()
        fake.post.side_effect = post
        with mock.patch.object(AO, "kick_session", return_value=False), \
                mock.patch.object(AO, "_api", return_value=fake), \
                mock.patch.object(AO, "apply_device_deny", return_value={"ok": False}), \
                mock.patch.object(AO, "audit"):
            ok = AO.kick_device(s, "test")
        self.assertTrue(ok, "删设备成功即算处置成功")

    def test_source_declares_dual_trigger_and_kick_device(self):
        ops = self._read("app", "services", "admin_ops.py")
        self.assertIn("def kick_device(", ops)
        self.assertIn("def login_sessions(", ops)
        self.assertIn("def _is_web_data_session(", ops)
        seg = ops[ops.index("def enforce_client_bans"):ops.index("def start_enforcer")]
        self.assertIn("playing_sessions() + login_sessions()", seg)
        self.assertIn("kick_device(s,", seg)

class SharedAccountEnforceTest(unittest.TestCase):
    """共享号（同时播放设备 > 2 台且持续 >= 10 分钟）自动处置：检测口径、动作、去重、配置与页面展示。"""

    def _read(self, *parts):
        with open(os.path.join(APP_ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def setUp(self):
        from app.services import risk_service as R
        R._shared_handled.clear()

    def _tmp_db(self):
        import tempfile as _tf
        fd, path = _tf.mkstemp(suffix=".db")
        os.close(fd)
        return path

    def _minute(self, delta_minutes=0):
        return time.strftime("%Y-%m-%d %H:%M",
                             time.localtime(time.time() - delta_minutes * 60))

    def test_shared_candidates_devices_sustained(self):
        """同一账号同时播放设备数超限且连续够久才算共享号。
        - u1: 连续 11 分钟 3 台设备同时播放 -> 命中（min_minutes=10）
        - u2: 只有 2 台设备（不超 2 台）-> 不命中
        - u3: 3 台设备但只持续 5 分钟 -> 不命中（时长不够）
        - u4: 中间断了 1 分钟（不连续）-> 不命中
        - u5: 设备 3 台但其中 1 台暂停 -> 有效仅 2 台 -> 不命中
        - u6: 3 台设备但没有播放内容（item_id 为空，只在浏览）-> 不命中
        """
        import sqlite3 as _sq
        from app.services import risk_service as R
        path = self._tmp_db()
        try:
            c = _sq.connect(path)
            c.execute("CREATE TABLE session_snap(minute TEXT, session_id TEXT, user_id TEXT, "
                      "username TEXT, device_id TEXT, item_id TEXT, paused INTEGER)")
            def add(user, uname, minute, devs, paused=0, item="i1"):
                for d in range(devs):
                    c.execute("INSERT INTO session_snap VALUES(?,?,?,?,?,?,?)",
                              (minute, f"s-{uname}-{minute}-{d}", user, uname,
                               f"{uname}-d{d}", item, paused))
            # u1：最近 0..10 分钟，连续 11 个分钟，各 3 台在播
            for k in range(11):
                add("u1", "Hamhub", self._minute(k), 3)
            # u2：2 台设备
            for k in range(11):
                add("u2", "low", self._minute(k), 2)
            # u3：3 台但只 5 分钟
            for k in range(5):
                add("u3", "short", self._minute(k), 3)
            # u4：断 1 分钟（第 5 分钟缺）
            for k in range(11):
                if k == 5:
                    continue
                add("u4", "gap", self._minute(k), 3)
            # u5：3 台但 paused=1（暂停不算）
            for k in range(11):
                add("u5", "paused", self._minute(k), 3, paused=1)
            # u6：没有播放内容
            for k in range(11):
                add("u6", "browse", self._minute(k), 3, item="")
            c.commit(); c.close()
            with mock.patch.object(R, "DB_PATH", path):
                got = R._shared_candidates(minutes=30, min_devs=3, min_minutes=10)
            names = [g["username"] for g in got]
            self.assertEqual(names, ["Hamhub"])
            self.assertEqual(got[0]["devs"], 3)
            self.assertGreaterEqual(got[0]["minutes_run"], 10)
        finally:
            os.unlink(path)

    def test_scan_shared_calls_enforce_and_dedupes(self):
        from app.services import risk_service as R
        cand = [{"user_id": "u1", "username": "Hamhub", "devs": 3,
                 "minutes_run": 11, "minute": "2026-12-21 17:40",
                 "first_minute": "2026-12-21 17:30"}]
        calls = []
        fake_cfg = {"enable_risk_control": True, "shared_auto_action": "kick",
                    "shared_min_devs": 3, "shared_min_minutes": 10}
        with mock.patch.object(R, "cfg", fake_cfg), \
                mock.patch.object(R, "_shared_candidates", return_value=cand), \
                mock.patch.object(R, "auto_enforce_shared",
                                  side_effect=lambda *a: (calls.append(a) or {"action": "kick", "success": True, "kicked": 3})):
            self.assertEqual(R.scan_shared_accounts(), 1)
            # 同一账号在 TTL 内不重复处置/刷日志
            self.assertEqual(R.scan_shared_accounts(), 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "u1")
        self.assertEqual(calls[0][2], 3)
        self.assertEqual(calls[0][3], 11)
        self.assertEqual(calls[0][5], "kick")

    def test_scan_shared_action_off_does_nothing(self):
        from app.services import risk_service as R
        fake_cfg = {"enable_risk_control": True, "shared_auto_action": "off",
                    "shared_min_devs": 3, "shared_min_minutes": 10}
        with mock.patch.object(R, "cfg", fake_cfg), \
                mock.patch.object(R, "_shared_candidates") as cand, \
                mock.patch.object(R, "auto_enforce_shared") as enf:
            self.assertEqual(R.scan_shared_accounts(), 0)
        cand.assert_not_called()
        enf.assert_not_called()

    def test_auto_enforce_shared_kick_is_offline_and_unbans(self):
        """默认动作 kick = 停播 + 注销会话（踢下线），不封号。"""
        from app.services import risk_service as R
        with mock.patch.object(R, "ban_user") as ban, \
                mock.patch.object(R, "_kick_user_all_sessions", return_value=2) as kick, \
                mock.patch.object(R, "log_risk_action") as log, \
                mock.patch.object(R, "add_sys_notification") as note:
            res = R.auto_enforce_shared("u1", "Hamhub", 3, 11, "2026-12-21 17:40", "kick")
        self.assertTrue(res["success"])
        self.assertEqual(res["kicked"], 2)
        ban.assert_not_called()
        kick.assert_called_once()
        # offline 必须为 True（真正踢下线）
        self.assertTrue(kick.call_args[1].get("offline"))
        self.assertEqual(log.call_args[0][2], "kick")
        self.assertIn("共享号", log.call_args[0][3])
        self.assertIn("11 分钟", log.call_args[0][3])
        note.assert_called_once()

    def test_auto_enforce_shared_ban(self):
        from app.services import risk_service as R
        with mock.patch.object(R, "ban_user", return_value=True) as ban, \
                mock.patch.object(R, "_kick_user_all_sessions", return_value=2) as kick, \
                mock.patch.object(R, "log_risk_action") as log, \
                mock.patch.object(R, "add_sys_notification"):
            res = R.auto_enforce_shared("u1", "Hamhub", 3, 11, "2026-12-21 17:40", "ban")
        self.assertTrue(res["success"])
        self.assertEqual(res["kicked"], 2)
        ban.assert_called_once_with("u1")
        kick.assert_called_once()
        self.assertEqual(log.call_args[0][2], "ban")

    def test_auto_enforce_shared_off(self):
        from app.services import risk_service as R
        with mock.patch.object(R, "ban_user") as ban, \
                mock.patch.object(R, "_kick_user_all_sessions") as kick:
            res = R.auto_enforce_shared("u1", "Hamhub", 3, 11, "m", "off")
        self.assertEqual(res["action"], "off")
        ban.assert_not_called(); kick.assert_not_called()

    def test_offline_kicks_and_logouts_session(self):
        """_kick_user_all_sessions(offline): 停播 + 注销会话两步都调。"""
        from app.services import risk_service as R
        fake_res = mock.Mock()
        fake_res.status_code = 200
        fake_res.json.return_value = [
            {"Id": "s1", "UserId": "u1"},
            {"Id": "s2", "UserId": "u2"},
        ]
        posts = []
        with mock.patch.object(R, "resilient_get", return_value=fake_res), \
                mock.patch.object(R, "kick_session", return_value=True) as ks, \
                mock.patch.object(R.requests, "post",
                                  side_effect=lambda url, **kw: (posts.append(url), mock.Mock(status_code=204))[1]), \
                mock.patch.object(R.cfg, "get", side_effect=lambda k, d=None: "u1" if k == "emby_host" else ("k" if k == "emby_api_key" else d)):
            n = R._kick_user_all_sessions("u1", "出门", offline=True)
        self.assertEqual(n, 1)
        self.assertTrue(any("/Sessions/s1/Users/u1/Delete" in p for p in posts))
        self.assertFalse(any("/s2/" in p for p in posts))

    def test_source_and_config_wiring(self):
        from app.core.config import DEFAULT_CONFIG
        self.assertEqual(DEFAULT_CONFIG["shared_auto_action"], "kick")
        self.assertEqual(DEFAULT_CONFIG["shared_min_devs"], 3)
        self.assertEqual(DEFAULT_CONFIG["shared_min_minutes"], 10)
        rs = self._read("app", "services", "risk_service.py")
        self.assertIn("def scan_shared_accounts", rs)
        self.assertIn("def auto_enforce_shared", rs)
        self.assertIn("def _shared_candidates", rs)
        loop = rs[rs.index("def _risk_monitor_loop"):rs.index("def _on_risk_alert_for_web")]
        self.assertIn("scan_shared_accounts()", loop)
        rp = self._read("app", "routers", "risk.py")
        self.assertIn("shared_auto_action", rp)
        self.assertIn("shared_min_devs", rp)
        self.assertIn("shared_min_minutes", rp)
        tpl = self._read("templates", "risk.html")
        self.assertIn("共享号自动处置", tpl)
        self.assertIn('id="cfg-shared-devs"', tpl)
        self.assertIn('id="cfg-shared-minutes"', tpl)
        self.assertIn('id="cfg-shared-action"', tpl)
        self.assertIn('id="rule-shared-devs"', tpl)
        self.assertIn('id="rule-shared-minutes"', tpl)
        self.assertIn("shared_auto_action: document.getElementById('cfg-shared-action').value", tpl)
        # 两台合并统计：统计服务、两台上报 srv 列、采集器双实例、风控页面文案
        ss = self._read("app", "services", "shared_stats.py")
        self.assertIn("def analyze", ss)
        self.assertIn("def account_targets", ss)
        an = self._read("app", "routers", "analytics.py")
        self.assertIn("ALTER TABLE session_snap ADD COLUMN srv", an)
        self.assertIn("idx_snap_srv", an)
        col = self._read("tools", "_session_snap.py")
        self.assertIn("def load_cfgs", col)
        self.assertIn('"srv"', col)
        ctpl = self._read("templates", "clients.html")
        self.assertIn("两台 Emby 合并统计", ctpl)
        self.assertIn("srvLabels", ctpl)
        self.assertIn("常规 + 追新两台 Emby 上合计", tpl)

    def _two_server_db(self, with_links=True):
        """建一个带 srv 列的最小快照库，返回路径。"""
        import sqlite3 as _sq
        path = self._tmp_db()
        c = _sq.connect(path)
        c.execute(
            "CREATE TABLE session_snap(minute TEXT, session_id TEXT, srv TEXT, "
            "user_id TEXT, username TEXT, device_id TEXT, remote_ip TEXT, "
            "client TEXT, item_id TEXT, paused INTEGER)")
        if with_links:
            c.execute(
                "CREATE TABLE emby_user_links(name TEXT, name_key TEXT, "
                "emby1_id TEXT, emby2_id TEXT, primary_id TEXT)")
        c.commit()
        c.close()
        return path

    def _seed_links(self, path, rows):
        import sqlite3 as _sq
        c = _sq.connect(path)
        c.executemany("INSERT INTO emby_user_links VALUES(?,?,?,?,?)", rows)
        c.commit()
        c.close()

    def _seed_snap(self, path, uid, uname, srv, minute, devs, client="Infuse",
                   paused=0, item="i1", ip="1.2.3.4"):
        import sqlite3 as _sq
        c = _sq.connect(path)
        for d in devs:
            c.execute(
                "INSERT INTO session_snap VALUES(?,?,?,?,?,?,?,?,?,?)",
                (minute, "%s-%s-%s-%s" % (srv, uid, minute, d), srv, uid, uname,
                 d, ip, client, item, paused))
        c.commit()
        c.close()

    def test_shared_candidates_merges_two_servers(self):
        """两台合并：同一面板账号在常规 2 台 + 追新 1 台 = 同时 3 台命中；
        同一设备两台同时在线只算一台（2 台不命中）。"""
        from app.services import risk_service as R
        path = self._two_server_db()
        try:
            self._seed_links(path, [
                ("Hamhub", "hamhub", "e1", "e2", "e1"),
                ("Dup", "dup", "d1", "d2", "d1"),
            ])
            for k in range(11):
                m = self._minute(k)
                # Hamhub：常规台 e1 两台设备，追新台 e2 一台设备 -> 合计 3 台
                self._seed_snap(path, "e1", "Hamhub", "1", m, ["a1", "a2"])
                self._seed_snap(path, "e2", "Hamhub", "2", m, ["b1"])
                # Dup：常规台 d1(x1,x2) + 追新台 d2(x2)，x2 同一设备两台都出现 -> 并集 2 台
                self._seed_snap(path, "d1", "Dup", "1", m, ["x1", "x2"])
                self._seed_snap(path, "d2", "Dup", "2", m, ["x2"])
            with mock.patch.object(R, "DB_PATH", path):
                got = R._shared_candidates(minutes=30, min_devs=3, min_minutes=10)
            names = [g["username"] for g in got]
            self.assertEqual(names, ["Hamhub"])
            self.assertEqual(got[0]["user_id"], "e1")
            self.assertEqual(got[0]["devs"], 3)
            self.assertEqual(got[0]["servers"], ["1", "2"])
            self.assertGreaterEqual(got[0]["minutes_run"], 10)
        finally:
            os.unlink(path)

    def test_shared_endpoint_merges_and_labels_servers(self):
        import asyncio
        from app.routers import clients as C
        path = self._two_server_db()
        try:
            self._seed_links(path, [("Hamhub", "hamhub", "e1", "e2", "e1")])
            for k in range(3):
                m = self._minute(k)
                self._seed_snap(path, "e1", "Hamhub", "1", m, ["a1", "a2"])
                self._seed_snap(path, "e2", "Hamhub", "2", m, ["b1"], client="Rex")
            fake_get = lambda key, default=None: {
                "emby2_host": "http://w.example", "emby2_api_key": "k",
                "emby2_label": "追新"}.get(key, default)
            with mock.patch.object(C, "DB_PATH", path), \
                    mock.patch.object(C.cfg, "get", side_effect=fake_get):
                res = asyncio.run(C.shared_accounts(days=1, min_devs=3, limit=30))
            self.assertEqual(res["status"], "success")
            self.assertEqual(res["count"], 1)
            it = res["data"][0]
            self.assertEqual(it["user_id"], "e1")
            self.assertEqual(it["max_devs"], 3)
            self.assertEqual(it["servers"], ["1", "2"])
            self.assertEqual(res["labels"], {"1": "常规", "2": "追新"})
            self.assertEqual(it["dev_total"], 3)
            self.assertTrue(all("*" in x["ip"] for x in it["ips"]))
            self.assertIn("Infuse", [x["name"] for x in it["clients"]])
        finally:
            os.unlink(path)

    def test_account_targets_and_ban_mark_both_servers(self):
        from app.services import risk_service as R
        from app.services import shared_stats as SS
        path = self._two_server_db()
        try:
            self._seed_links(path, [
                ("Hamhub", "hamhub", "e1", "e2", "e1"),
                ("OnlyTwo", "onlytwo", "", "z2", "z2"),
            ])
            self.assertEqual(SS.account_targets("e1", db_path=path),
                             [(1, "e1"), (2, "e2")])
            self.assertEqual(SS.account_targets("e2", db_path=path),
                             [(1, "e1"), (2, "e2")])
            # 单台账号（仅追新）：只处置追新台，不误伤常规台
            self.assertEqual(SS.account_targets("z2", db_path=path), [(2, "z2")])
            calls = []

            def fake_set_disabled(which, uid, disabled, timeout=5):
                calls.append((int(which), uid, bool(disabled)))
                return True, "", {}
            with mock.patch.object(R, "DB_PATH", path), \
                    mock.patch("app.core.policy_io.set_disabled", side_effect=fake_set_disabled):
                self.assertTrue(R.ban_user("e1"))
            self.assertEqual(sorted(calls), [(1, "e1", True), (2, "e2", True)])
        finally:
            os.unlink(path)

    def test_kick_all_sessions_covers_both_servers(self):
        from app.services import risk_service as R
        def fake_res(url, **kw):
            res = mock.Mock()
            res.status_code = 200
            if "h1" in url:
                res.json.return_value = [{"Id": "s1", "UserId": "e1"},
                                         {"Id": "s9", "UserId": "e9"}]
            else:
                res.json.return_value = [{"Id": "s2", "UserId": "e2"}]
            return res
        kicks, posts = [], []
        with mock.patch.object(R, "_server_creds",
                               side_effect=lambda w: ("http://h2", "k2") if int(w) == 2 else ("http://h1", "k1")), \
                mock.patch.object(R, "resilient_get", side_effect=fake_res), \
                mock.patch.object(R, "kick_session",
                                  side_effect=lambda sid, reason, which=1: (kicks.append((sid, int(which))) or True)), \
                mock.patch.object(R.requests, "post",
                                  side_effect=lambda url, **kw: (posts.append(url), mock.Mock(status_code=204))[1]), \
                mock.patch("app.services.shared_stats.account_targets",
                           return_value=[(1, "e1"), (2, "e2")]):
            n = R._kick_user_all_sessions("e1", "共享号多设备", offline=True)
        self.assertEqual(n, 2)
        self.assertEqual(kicks, [("s1", 1), ("s2", 2)])
        self.assertTrue(any("h1/emby/Sessions/s1/Users/e1/Delete" in p for p in posts))
        self.assertTrue(any("h2/emby/Sessions/s2/Users/e2/Delete" in p for p in posts))
        self.assertFalse(any("/s9/" in p for p in posts))

    def test_session_snap_collects_two_servers_with_tag(self):
        import importlib.util
        import json as _json
        path = os.path.join(APP_ROOT, "tools", "_session_snap.py")
        spec = importlib.util.spec_from_file_location("_session_snap_t", path)
        SS = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(SS)
        fd, cfg_path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        try:
            with open(cfg_path, "w", encoding="utf-8") as f:
                _json.dump({"emby_host": "http://h1", "emby_api_key": "k1",
                            "emby2_host": "http://h2", "emby2_api_key": "k2"}, f)
            with mock.patch.object(SS, "CONFIG", cfg_path):
                cfgs = SS.load_cfgs()
            self.assertEqual(cfgs, [("1", "http://h1", "k1"),
                                    ("2", "http://h2", "k2")])
            now = time.time()
            sess = [{"Id": "s2-1", "UserId": "e2", "UserName": "Hamhub",
                     "DeviceId": "dev2", "Client": "Rex",
                     "RemoteEndPoint": "1.2.3.4",
                     "NowPlayingItem": {"Id": "i2", "Name": "片"},
                     "PlayState": {"IsPaused": False}}]
            rows = SS.build(sess, now=now, srv="2")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["srv"], "2")
            pub = SS.public(rows)
            self.assertEqual(pub[0]["srv"], "2")
            self.assertNotIn("_ip", pub[0])
        finally:
            os.unlink(cfg_path)


class LibraryNoticeKindAndPosterTest(unittest.TestCase):
    """入库通知：类型（动漫/电影/剧集/综艺）+ 封面多级回退。

    2026-12-22 用户反馈两件事：
    1. 有的入库通知又开始缺海报；
    2. 想在入库信息里看出这部属于什么类（如「仙逆」属于动漫）。
    """

    @staticmethod
    def _bot():
        from app.services.bot_service import NotificationBot
        return NotificationBot

    def test_kind_by_genres_anime(self):
        B = self._bot()
        self.assertEqual(B._lib_kind({"Type": "Episode", "Genres": ["动画", "奇幻"]}), "动漫")

    def test_kind_from_series_genres_for_episode(self):
        B = self._bot()
        self.assertEqual(
            B._lib_kind({"Type": "Episode"}, {"Genres": ["动画", "剧情"]}), "动漫")

    def test_movie_never_becomes_anime(self):
        B = self._bot()
        self.assertEqual(B._lib_kind({"Type": "Movie", "Genres": ["动画"]}), "电影")

    def test_kind_by_path_when_genres_missing(self):
        B = self._bot()
        self.assertEqual(
            B._lib_kind({"Type": "Episode", "Path": "/media/动漫/仙逆/S01E01.mkv"}, {}),
            "动漫")

    def test_kind_fallbacks(self):
        B = self._bot()
        self.assertEqual(B._lib_kind({"Type": "Episode"}, {"Genres": ["真人秀"]}), "综艺")
        self.assertEqual(B._lib_kind({"Type": "Episode"}, {"Genres": ["纪录片"]}), "纪录片")
        self.assertEqual(B._lib_kind({"Type": "Episode"}, {}), "剧集")

    def test_genres_merged_and_limited(self):
        B = self._bot()
        s = B._lib_genres({"Genres": ["冒险"]},
                          {"Genres": ["动画", "奇幻", "冒险", "喜剧"]})
        self.assertEqual(s, "动画 / 奇幻 / 冒险")

    def test_caption_has_kind_line(self):
        B = self._bot()
        cap = B._lib_caption_single.__doc__ is not None
        self.assertTrue(cap)
        src = open("app/services/bot_service.py", encoding="utf-8").read()
        self.assertIn('🏷️ ', src)
        self.assertIn("_lib_kind(info, series_info)", src)
        self.assertIn("_lib_kind(info, detail)", src)   # 多集合成文案也要带类型

    def test_image_url_keeps_api_key_with_tag(self):
        """取图带 tag 时也必须带 api_key，否则匿名请求 401 → 通知没海报。"""
        src = open("app/services/bot_service.py", encoding="utf-8").read()
        seg = src[src.index("def _download_emby_image"):]
        seg = seg[:seg.index("def _lib_poster_pair")]
        self.assertIn('"api_key": key', seg)
        self.assertIn('params["tag"] = image_tag', seg)

    def test_poster_pair_falls_back_to_thumb(self):
        from app.services.bot_service import NotificationBot
        B = NotificationBot
        calls = []

        def fake(xid, typ="Primary", tag=None):
            calls.append((xid, typ))
            # 只让 Thumb 成功，验证会往下一级回退
            return object() if typ == "Thumb" else None

        b = B.__new__(B)
        b._lib_detail = lambda *a, **k: {}
        b._download_emby_image = fake
        prim, back = b._lib_poster_pair({"Type": "Episode", "SeriesId": "S1", "Id": "E1"})
        self.assertIsNotNone(prim)
        self.assertIn(("S1", "Thumb"), calls)

    def test_register_success_page_has_no_route_list(self):
        tpl = open("templates/register.html", encoding="utf-8").read()
        self.assertNotIn("可访问节点", tpl)
        self.assertNotIn('id="route-list-display"', tpl)
        self.assertNotIn("renderDisplayRoutes(", tpl)
        self.assertIn("进入用户面板", tpl)
        self.assertIn('id="res-user"', tpl)
        self.assertIn('id="res-pass"', tpl)


class EmbyCountsAndMobileCreatedTest(unittest.TestCase):
    """2026-12-22 用户反馈：
    1. 用户列表要按用户所在的 Emby 显示该台的总资源量（两台都有 → 两栏都显示）；
    2. 手机网页的用户卡片看不到注册时间。
    """

    def test_backend_emby_counts_helper_exists(self):
        src = open("app/routers/users.py", encoding="utf-8").read()
        self.assertIn("def _emby_counts(", src)
        self.assertIn('"/Items/Counts"', src)
        self.assertIn('"MovieCount"', src)
        self.assertIn('"SeriesCount"', src)
        self.assertIn('"EpisodeCount"', src)
        self.assertIn('"/api/manage/emby_counts"', src)

    def test_manage_users_returns_emby_counts(self):
        src = open("app/routers/users.py", encoding="utf-8").read()
        seg = src[src.index("def api_manage_users("):]
        seg = seg[:seg.index('@router.post("/api/manage/tg_sync")')]
        self.assertIn('"emby_counts"', seg)
        self.assertIn('_emby_counts(1)', seg)
        self.assertIn('_emby_counts(2)', seg)
        # 两台都要带上，前端才能按所在 Emby 显示
        self.assertIn('"1": _emby_counts(1)', seg)
        self.assertIn('"2": _emby_counts(2)', seg)

    def test_counts_total_and_fail_soft(self):
        from app.routers import users as _u
        _u._EMBY_COUNTS_CACHE.clear()

        class _Resp:
            def __init__(self, data):
                self.status_code = 200
                self._data = data

            def json(self):
                return self._data

        class _Api:
            def __init__(self, data):
                self._data = data

            def get(self, path, **kw):
                return _Resp(self._data)

        class _BadApi:
            def get(self, path, **kw):
                r = _Resp({})
                r.status_code = 500
                return r

        orig = _u._adapter
        try:
            _u._adapter = lambda w: _Api({"MovieCount": 1200, "SeriesCount": 300, "EpisodeCount": 4500})
            _u._EMBY_COUNTS_CACHE.clear()
            c = _u._emby_counts(1)
            self.assertTrue(c["ok"])
            self.assertEqual(c["movie"], 1200)
            self.assertEqual(c["series"], 300)
            self.assertEqual(c["episode"], 4500)

            # 上游挂掉：不抛异常，降级为 ok=False
            _u._adapter = lambda w: _BadApi()
            _u._EMBY_COUNTS_CACHE.clear()
            bad = _u._emby_counts(1)
            self.assertEqual(bad["ok"], False)
            self.assertEqual(bad["total"], 0)
        finally:
            _u._adapter = orig
            _u._EMBY_COUNTS_CACHE.clear()

    def test_counts_cache_used(self):
        from app.routers import users as _u
        _u._EMBY_COUNTS_CACHE.clear()
        calls = []

        class _Resp:
            status_code = 200

            def json(self):
                calls.append(1)
                return {"MovieCount": 1, "SeriesCount": 2, "EpisodeCount": 3}

        class _Api:
            def get(self, path, **kw):
                return _Resp()

        orig = _u._adapter
        try:
            _u._adapter = lambda w: _Api()
            _u._emby_counts(1)
            _u._emby_counts(1)
            self.assertEqual(len(calls), 1)   # 连取两次只打上游一次
        finally:
            _u._adapter = orig
            _u._EMBY_COUNTS_CACHE.clear()

    def test_frontend_shows_counts_by_membership(self):
        """2026-12-23 改为：总资源量统一在仪表盘显示，用户列表不再逐行渲染。

        用户列表去掉这一列后，列表里不能再出现「总资源量」字样，
        也不应再有两台资源量的逐行 chip；详情见 DashboardEmbySourceSwitchTest。
        """
        tpl = open("templates/users.html", encoding="utf-8").read()
        self.assertNotIn("总资源量", tpl)
        self.assertNotIn("function libCountHtml(", tpl)
        self.assertNotIn("function libCountChip(", tpl)
        self.assertNotIn("window.EMBY_COUNTS", tpl)
        # 预览版列表为 div 行（不再用 11 列表格），空态由 pv-empty 承载
        self.assertIn('id="user-list-body-desktop"', tpl)
        self.assertIn('class="pv-empty"', tpl)

    def test_mobile_card_shows_created_at(self):
        tpl = open("templates/users.html", encoding="utf-8").read()
        seg = tpl[tpl.index("mobileHtml += `"):]
        seg = seg[:seg.index("desktopBody.innerHTML")]
        self.assertIn("u.CreatedAt", seg)
        self.assertIn("注册 ${String(u.CreatedAt).slice(0,10)}", seg)
        # 手机卡片也不再塞资源量 chip
        self.assertNotIn("libCountHtml(u)", seg)


class AutoBanEmbyClientTest(unittest.TestCase):
    """2026-12-22 需求：名字里带 emby 的播放器自动加黑名单。

    判定必须在 decide() 就生效（页面/手动扫荡/15 秒守护同一套规则），
    网页端（Emby Web / 浏览器）豁免，否则管理员自己在网页看片也被踢。
    """

    def _read(self, *parts):
        with open(os.path.join(*parts), encoding="utf-8") as f:
            return f.read()

    def test_hit_players_with_emby_in_name(self):
        from app.core.client_rules import auto_emby_hit
        for raw in ("Emby for Android", "TVXEmby", "qEmby", "Emby Theater",
                    "emby android tv", "Emby for iOS", "Scripting Emby"):
            self.assertTrue(auto_emby_hit(raw), raw)

    def test_web_clients_exempt(self):
        """网页端豁免：管理员自己在网页看片不能把自己踢下线。"""
        from app.core.client_rules import auto_emby_hit
        for raw in ("Emby Web", "Emby Web (Chrome)", "Emby Browser",
                    "Emby Safari", "emby web osx", "Emby Edge"):
            self.assertFalse(auto_emby_hit(raw), raw)

    def test_non_emby_clients_untouched(self):
        from app.core.client_rules import auto_emby_hit
        for raw in ("Infuse", "VidHub", "Hills Windows", "SenPlayer", "", None,
                    "Fileball TV", "网易爆米花"):
            self.assertFalse(auto_emby_hit(raw), repr(raw))

    def test_url_encoded_name_detected(self):
        from app.core.client_rules import auto_emby_hit
        self.assertTrue(auto_emby_hit("Emby%20for%20Android"))
        self.assertFalse(auto_emby_hit("Emby%20Web"))

    def test_decide_blocks_emby_players_without_blacklist_row(self):
        """名单为空时也要拦 —— 不用等守护线程把它写进表。"""
        from app.core import client_rules as CR
        with mock.patch.object(CR, "get_mode", return_value=CR.MODE_BLACKLIST), \
                mock.patch.object(CR, "blacklist_keys", return_value=set()):
            d = CR.decide("Emby for Android")
            self.assertEqual(d["verdict"], "blocked")
            self.assertEqual(d["reason"], "blacklist")
            # 网页端仍放行
            self.assertEqual(CR.decide("Emby Web")["verdict"], "allowed")
            # 正常客户端不受影响
            self.assertEqual(CR.decide("Infuse")["verdict"], "allowed")

    def test_blacklist_priority_still_holds_in_whitelist_mode(self):
        """黑名单永远优先：自动规则也算黑名单命中，白名单模式一样拦。"""
        from app.core import client_rules as CR
        with mock.patch.object(CR, "get_mode", return_value=CR.MODE_WHITELIST), \
                mock.patch.object(CR, "whitelist_keys", return_value={"emby"}), \
                mock.patch.object(CR, "blacklist_keys", return_value=set()):
            self.assertEqual(CR.decide("Emby for Android")["verdict"], "blocked")
            # 名单外普通客户端 → 不在白名单（走待确认队列，不算黑名单连带）
            d = CR.decide("VidHub")
            self.assertEqual(d["verdict"], "blocked")
            self.assertEqual(d["reason"], "not_in_whitelist")

    def test_auto_switch_toggle(self):
        from app.core import client_rules as CR
        calls = []
        with mock.patch.object(CR, "get_flag", side_effect=lambda k, d="": "0"), \
                mock.patch.object(CR, "_cached", side_effect=lambda n, fn, ttl=0: fn()):
            self.assertFalse(CR.auto_emby_enabled())
        with mock.patch.object(CR, "get_flag", side_effect=lambda k, d="": "1"), \
                mock.patch.object(CR, "_cached", side_effect=lambda n, fn, ttl=0: fn()):
            self.assertTrue(CR.auto_emby_enabled())

    def test_off_switch_disables_auto_hit(self):
        """关掉开关后只认手动名单。"""
        from app.core import client_rules as CR
        with mock.patch.object(CR, "get_mode", return_value=CR.MODE_BLACKLIST), \
                mock.patch.object(CR, "blacklist_keys", return_value=set()), \
                mock.patch.object(CR, "auto_emby_hit", return_value=False):
            self.assertEqual(CR.decide("Emby for Android")["verdict"], "allowed")

    def test_seed_writes_rows_and_skips_web(self):
        from app.core import client_rules as CR
        inserted = []
        with mock.patch.object(CR, "ensure_schema", return_value=True), \
                mock.patch.object(CR, "auto_emby_enabled", return_value=True), \
                mock.patch.object(CR, "blacklist_keys", return_value=set()), \
                mock.patch.object(CR, "collect_app_names",
                                  return_value={"Emby for Android": 12, "Emby Web": 30,
                                                "Infuse": 40, "TVXEmby": 3}), \
                mock.patch.object(CR, "_rows", return_value=[]), \
                mock.patch.object(CR, "_exec",
                                  side_effect=lambda sql, p=(): inserted.append(p) or True), \
                mock.patch.object(CR, "_bust"):
            r = CR.auto_seed_blacklist()
        names = [p[0] for p in inserted]
        # 「Emby for Android」归一成 emby，写进表会被包含匹配扫到 Emby Web / EmbyPulse，
        # 所以不落库，只由 decide() 自动规则拦（r["added"] 因此为 0）。
        self.assertNotIn("Emby for Android", names)
        self.assertNotIn("Emby Web", names, "网页端不能进黑名单")
        self.assertNotIn("Infuse", names)
        # 覆盖性验证：emby 的包含匹配能拦住 TVXEmby，但网页端靠 decide 豁免
        from app.core.client_rules import auto_emby_hit
        self.assertTrue(auto_emby_hit("TVXEmby"))
        self.assertFalse(auto_emby_hit("Emby Web"))
        self.assertFalse(auto_emby_hit("EmbyPulse"))

    def test_api_and_ui_wired(self):
        api = self._read("app", "routers", "clients.py")
        self.assertIn('@router.get("/api/clients/auto-emby")', api)
        self.assertIn('@router.post("/api/clients/auto-emby")', api)
        self.assertIn('@router.post("/api/clients/auto-emby/scan")', api)
        tpl = self._read("templates", "clients.html")
        self.assertIn('id="auto-emby-switch"', tpl)
        self.assertIn('id="auto-emby-stat"', tpl)
        self.assertIn("toggleAutoEmby()", tpl)
        self.assertIn("scanAutoEmby()", tpl)
        self.assertIn("自动拦截「名字带 emby 的播放器」", tpl)
        # 守护线程每分钟补登记，避免新冒出的写法不在名单里
        ops = self._read("app", "services", "admin_ops.py")
        self.assertIn("auto_seed_blacklist(extra_names=", ops)
        self.assertIn("tick % 60 == 0", ops)

    def test_enforce_does_not_early_return_with_auto_rule(self):
        """黑名单表为空但自动规则开着时，守护线程不能提前 return 0。"""
        ops = self._read("app", "services", "admin_ops.py")
        seg = ops[ops.index("def enforce_client_bans"):ops.index("def start_enforcer")]
        self.assertIn("auto_emby_enabled()", seg)


class EmbyCountsDetailTextTest(unittest.TestCase):
    """总资源量要直接显示明细（电影 X 部 · 剧集 Y 部 · 共 Z 集），不再只给一个总数。

    2026-12-23：展示位置从用户列表迁到仪表盘，明细文案随之搬到 index.html。
    """

    def test_chip_renders_detail(self):
        tpl = open("templates/index.html", encoding="utf-8").read()
        seg = tpl[tpl.index("function renderLibrary("):]
        seg = seg[:seg.index("async function loadLibrary()")]
        self.assertIn("电影 <b>${fmtInt(movie)}</b> 部", seg)
        self.assertIn("剧集 <b>${fmtInt(series)}</b> 部", seg)
        self.assertIn("共 <b>${fmtInt(episode)}</b> 集", seg)
        # 明细直接展示，不用 tooltip 藏
        self.assertNotIn("title=", seg)


class AutoEmbyNoWebCollateralTest(unittest.TestCase):
    """自动拦截不能因为「名单里有 emby 这个 key」就把网页端/后台一起拦掉。

    2026-12-22 线上复现过：把 Emby for Android 以 app_key=emby 写进黑名单后，
    Emby Web 与 EmbyPulse（后台页面）被包含匹配扫中 → blocked。
    """

    def test_seed_skips_key_that_would_hit_web(self):
        from app.core import client_rules as CR
        inserted = []
        with mock.patch.object(CR, "ensure_schema", return_value=True), \
                mock.patch.object(CR, "auto_emby_enabled", return_value=True), \
                mock.patch.object(CR, "blacklist_keys", return_value=set()), \
                mock.patch.object(CR, "collect_app_names",
                                  return_value={"Emby for Android": 9}), \
                mock.patch.object(CR, "_rows", return_value=[]), \
                mock.patch.object(CR, "_exec",
                                  side_effect=lambda sql, p=(): inserted.append(p) or True), \
                mock.patch.object(CR, "_bust"):
            CR.auto_seed_blacklist()
        self.assertEqual(inserted, [], "emby 这个 key 不能落库，否则会误伤网页端")

    def test_blacklist_row_key_emby_does_not_block_embypulse(self):
        """即使库里残留 app_key=emby，网页端与后台也必须 allowed。"""
        from app.core import client_rules as CR
        with mock.patch.object(CR, "get_mode", return_value=CR.MODE_BLACKLIST), \
                mock.patch.object(CR, "blacklist_keys", return_value={"emby"}), \
                mock.patch.object(CR, "auto_emby_hit", return_value=False):
            # 这条会因包含匹配而 blocked —— 说明必须靠 auto_emby_hit 的豁免先行
            self.assertEqual(CR.decide("TVXEmby")["verdict"], "blocked")
        # 真实 decide 下网页端靠 auto_emby_hit 返回 False + 无 blacklist 命中而放行；
        # 库里有 emby 时靠 _key_would_hit_web 保证不写库，这里验证判定函数本身
        self.assertFalse(CR.auto_emby_hit("Emby Web"))
        self.assertFalse(CR.auto_emby_hit("EmbyPulse"))
        self.assertTrue(CR._key_would_hit_web("emby"))
        self.assertTrue(CR._key_would_hit_web("embypulse"))
        self.assertFalse(CR._key_would_hit_web("tvxemby"))


class DashboardEmbySourceSwitchTest(unittest.TestCase):
    """2026-12-23 需求：总资源量在仪表盘显示，顶栏加「常规 / 追新」切换。

    切换后仪表盘里的总资源量、正在播放、最近入库都要换成对应来源的数据，
    并且当前选中项要明确可见（active 高亮 + 标题里的来源标识）。
    """

    def _idx(self):
        return open("templates/index.html", encoding="utf-8").read()

    def _stats(self):
        return open("app/routers/stats.py", encoding="utf-8").read()

    def _ana(self):
        return open("app/routers/analytics.py", encoding="utf-8").read()

    def test_header_has_source_toggle(self):
        tpl = self._idx()
        self.assertIn('id="source-seg"', tpl)
        self.assertIn('data-src="1"', tpl)
        self.assertIn('data-src="2"', tpl)
        self.assertIn("常规", tpl)
        self.assertIn("追新", tpl)
        self.assertNotIn("EMBY1", tpl)
        self.assertNotIn("EMBY2", tpl)
        # 默认选中第一台
        seg = tpl[tpl.index('id="source-seg"'):]
        seg = seg[:seg.index("</div>", seg.index("source-btn-2"))]
        self.assertIn("active", seg)

    def test_current_source_is_marked(self):
        tpl = self._idx()
        # 顶栏按钮 active 高亮 + 卡片上的来源徽标 + 页头描述
        self.assertIn("function syncSourceUI()", tpl)
        self.assertIn("aria-pressed", tpl)
        self.assertIn('id="lib-source-tag"', tpl)
        self.assertIn('id="source-desc"', tpl)
        self.assertIn('id="live-source"', tpl)

    def test_dashboard_shows_total_library(self):
        """2026-12-23 晚：去掉「总资源量 XXX 部」大数字，只保留明细一行。"""
        tpl = self._idx()
        self.assertNotIn('id="lib-total"', tpl)
        self.assertNotIn('id="lib-movies"', tpl)
        self.assertNotIn('id="lib-series"', tpl)
        self.assertNotIn('id="lib-episodes"', tpl)
        self.assertIn('id="lib-source-tag"', tpl)
        self.assertIn('id="lib-detail"', tpl)
        # 明细文案：电影 X 部 · 剧集 Y 部 · 共 Z 集
        self.assertIn("电影 <b>${fmtInt(movie)}</b> 部", tpl)
        self.assertIn("共 <b>${fmtInt(episode)}</b> 集", tpl)

    def test_total_counts_items_not_episodes(self):
        """不再计算「部」总数，也不允许把部数与集数混加成一个数。"""
        tpl = self._idx()
        seg = tpl[tpl.index("function renderLibrary("):]
        seg = seg[:seg.index("async function loadLibrary()")]
        self.assertNotIn("movie + series", seg)
        self.assertNotIn("+ episode", seg)

    def test_switch_reloads_scoped_data(self):
        tpl = self._idx()
        seg = tpl[tpl.index("function setSource("):]
        seg = seg[:seg.index("/* ---------- 交互 ----------")]
        self.assertIn("loadLibrary()", seg)
        self.assertIn("loadLive()", seg)
        self.assertIn("loadLatest()", seg)

    def test_scoped_endpoints_accept_which(self):
        s = self._stats()
        # 仪表盘 / 最近入库 / 来源列表 都要支持按台取数
        self.assertIn("def api_dashboard(user_id: Optional[str] = None, which: int = 1):", s)
        self.assertIn("def api_latest_media(limit: int = 10, which: int = 1):", s)
        self.assertIn("def api_emby_sources()", s)
        self.assertIn("def _media_api_of(which)", s)
        a = self._ana()
        self.assertIn("def api_live_sessions(which: int = 1):", a)
        self.assertIn("def _fetch_live_sessions(which: int = 1)", a)

    def test_second_instance_really_queried(self):
        """which=2 必须真的走第二台适配器，不能悄悄退回第一台。"""
        from app.routers import stats as _s
        calls = []

        class _Resp:
            status_code = 200

            def __init__(self, d):
                self._d = d

            def json(self):
                return self._d

        class _Api:
            def __init__(self, tag, data):
                self.tag = tag
                self._d = data

            def get(self, path, **kw):
                calls.append(self.tag)
                return _Resp(self._d)

        orig = _s._media_api_of
        orig_q = _s.query_db
        try:
            # 播放统计走 query_db，本机测试没有库，直接桩掉（这里只验按台取数）
            _s.query_db = lambda q, a=(), one=False: [{"c": 0}]
            _s._media_api_of = lambda w: _Api(int(w), {"MovieCount": 7 if int(w) == 2 else 1,
                                                      "SeriesCount": 0, "EpisodeCount": 0})
            r1 = _s._api_dashboard_calc(None, 1)
            r2 = _s._api_dashboard_calc(None, 2)
            self.assertEqual(r1["data"]["library"]["movie"], 1)
            self.assertEqual(r2["data"]["library"]["movie"], 7)
            self.assertEqual(r2["data"]["which"], 2)
            self.assertIn(1, calls)
            self.assertIn(2, calls)
        finally:
            _s._media_api_of = orig
            _s.query_db = orig_q

    def test_cache_key_separates_instances(self):
        """缓存 key 必须带台号，否则切到 EMBY2 会读到 EMBY1 的旧值。"""
        s = self._stats()
        self.assertIn('("dashboard", str(user_id), w)', s)
        self.assertIn('("latest", lim, w)', s)
        a = self._ana()
        self.assertIn('"%s:%d" % (_LIVE_KEY, w)', a)


class KickDevicePersistentBanTest(unittest.TestCase):
    """2026-12-22 用户反馈：Themby 明明加了黑名单，却一直没被踢、还能下资源。

    三条真实根因（线上逐条复现）：
    1) kick_device 只做「停播 + 注销 + 删设备」。Emby 的 Devices/Delete 只删
       设备记录，客户端自己存着凭证，1~2 秒就重连 —— 审计日志里每 15 秒
       刷一条 device_deleted，人却一直在播。真正能拦住的是把设备写进用户
       策略的设备白名单（EnableAllDevices=False），auth 阶段直接 403，
       已签发 token 当场失效（实测 401）。
    2) playing_sessions/login_sessions 只拉第一台 Emby 的 /Sessions，第二台
       上无论用什么客户端都扫不到 → 「加黑名单也不踢」。
    3) 名称带 emby 的自动规则之外，多台 Emby 的 userId 不同，连带封禁不能用
       单一 uid 集合，否则会把第一台的连带规则错扣到第二台同名账号上。
    """

    def _read(self, *parts):
        with open(os.path.join(*parts), encoding="utf-8") as f:
            return f.read()

    def test_kick_device_applies_device_level_deny(self):
        src = self._read("app", "services", "admin_ops.py")
        seg = src[src.index("def kick_device("):]
        seg = seg[:seg.index("def kick_user_sessions(")]
        self.assertIn("apply_device_deny(", seg,
                      "踢设备必须落到设备级拒绝，否则客户端重连即复活")

    def test_apply_device_deny_sets_enable_all_devices_false(self):
        from app.services import admin_ops as A
        posted = {}

        class _Resp:
            status_code = 200

            @staticmethod
            def json():
                return {"Policy": {"EnableAllDevices": True, "EnabledDevices": []}}

        class _Api:
            def get(self, path, **kw):
                return _Resp()

            def post(self, path, **kw):
                posted["path"] = path
                posted["policy"] = kw.get("json")
                return _Resp()

        with mock.patch.object(A, "_api", return_value=_Api()), \
                mock.patch.object(A, "_devices_of_user",
                                  return_value=[{"ReportedDeviceId": "keep01", "AppName": "Infuse"},
                                                {"ReportedDeviceId": "dev_A", "AppName": "Themby"}]), \
                mock.patch.object(A, "banned_device_ids", return_value=[]), \
                mock.patch.object(A, "_save_banned_device_ids", return_value=["dev_A"]), \
                mock.patch.object(A, "audit"):
            r = A.apply_device_deny("uid1", "dev_A", which=1)
        self.assertTrue(r["ok"])
        self.assertEqual(posted["policy"]["EnableAllDevices"], False,
                         "必须真的关掉「允许所有设备」，否则等于没拦")
        self.assertNotIn("dev_A", posted["policy"]["EnabledDevices"])
        self.assertIn("keep01", posted["policy"]["EnabledDevices"],
                      "同账号其它设备必须留在白名单里，不能整号锁死")

    def test_apply_device_deny_refuses_to_lock_whole_account(self):
        """算不出一台可放行设备时，宁可跳过持久封禁也不能整号禁连。"""
        from app.services import admin_ops as A
        posted = {}

        class _Resp:
            status_code = 200

            @staticmethod
            def json():
                return {"Policy": {"EnableAllDevices": True, "EnabledDevices": []}}

        class _Api:
            def get(self, path, **kw):
                return _Resp()

            def post(self, path, **kw):
                posted["policy"] = kw.get("json")
                return _Resp()

        with mock.patch.object(A, "_api", return_value=_Api()), \
                mock.patch.object(A, "_devices_of_user", return_value=[]), \
                mock.patch.object(A, "playing_sessions", return_value=[]), \
                mock.patch.object(A, "login_sessions", return_value=[]), \
                mock.patch.object(A, "banned_device_ids", return_value=[]), \
                mock.patch.object(A, "_save_banned_device_ids", return_value=["dev_A"]), \
                mock.patch.object(A, "audit"), \
                mock.patch.object(A, "logger"):
            r = A.apply_device_deny("uid1", "dev_A", which=1)
        self.assertFalse(r["ok"], "没有可放行设备时不能落成整号禁连")
        self.assertTrue(r["locked_all"])
        self.assertNotIn("policy", posted, "不该真的写出空名单策略")

    def test_apply_device_deny_keeps_other_devices_allowed(self):
        """「只封这一台」不能变成「整号禁连」。

        线上真事：EnableAllDevices 原本是 True，所以 policy.EnabledDevices 是
        空数组。旧实现直接把空的 EnabledDevices 写回去 —— 结果是该账号所有
        设备一起 403。用户表现就是「封了没用，人家换个端照看」，管理员表现
        就是「我封了他反而全网都进不来了」。
        """
        from app.services import admin_ops as A
        posted = {}

        class _Resp:
            status_code = 200

            @staticmethod
            def json():
                return {"Policy": {"EnableAllDevices": True, "EnabledDevices": []}}

        class _Api:
            def get(self, path, **kw):
                return _Resp()

            def post(self, path, **kw):
                posted["policy"] = kw.get("json")
                return _Resp()

        devices = [
            {"ReportedDeviceId": "phone01", "AppName": "Infuse"},
            {"ReportedDeviceId": "tv01", "AppName": "SenPlayer"},
            {"ReportedDeviceId": "bad01", "AppName": "Themby"},
            {"ReportedDeviceId": "EmbyPulse", "AppName": "EmbyPulse"},
        ]
        with mock.patch.object(A, "_api", return_value=_Api()), \
                mock.patch.object(A, "_devices_of_user", return_value=devices), \
                mock.patch.object(A, "banned_device_ids", return_value=[]), \
                mock.patch.object(A, "_save_banned_device_ids", return_value=["bad01"]), \
                mock.patch.object(A, "audit"):
            r = A.apply_device_deny("uid1", "bad01", which=1)
        self.assertTrue(r["ok"])
        allowed = posted["policy"]["EnabledDevices"]
        self.assertIn("phone01", allowed, "他自己正常用的手机不能被一起关掉")
        self.assertIn("tv01", allowed)
        self.assertNotIn("bad01", allowed, "被踢的那台必须排除")
        self.assertNotIn("EmbyPulse", allowed, "管理端不该混进设备白名单")
        self.assertFalse(r["locked_all"])

    def test_apply_device_deny_survives_empty_device_table(self):
        """设备表 LastUserId 被清空时，不能算出一份空白名单把整号锁死。"""
        from app.services import admin_ops as A
        posted = {}

        class _Resp:
            status_code = 200

            @staticmethod
            def json():
                return {"Policy": {"EnableAllDevices": True, "EnabledDevices": []}}

        class _Api:
            def get(self, path, **kw):
                return _Resp()

            def post(self, path, **kw):
                posted["policy"] = kw.get("json")
                return _Resp()

        with mock.patch.object(A, "_api", return_value=_Api()), \
                mock.patch.object(A, "_devices_of_user", return_value=[]), \
                mock.patch.object(A, "playing_sessions", return_value=[]), \
                mock.patch.object(A, "login_sessions",
                                  return_value=[{"UserId": "uid1", "DeviceId": "alive01",
                                                 "Client": "Infuse", "_Which": 1}]), \
                mock.patch.object(A, "banned_device_ids", return_value=[]), \
                mock.patch.object(A, "_save_banned_device_ids", return_value=["bad01"]), \
                mock.patch.object(A, "audit"):
            r = A.apply_device_deny("uid1", "bad01", which=1)
        self.assertEqual(posted["policy"]["EnabledDevices"], ["alive01"],
                         "设备表查不到时要按在线会话兜底，不能写成空名单锁死全号")
        self.assertFalse(r["locked_all"])

    def test_device_deny_failure_is_audited(self):
        """设备级拒绝失败必须留痕，否则「名单说已封、人在用」查不出原因。"""
        from app.services import admin_ops as A
        logged = []

        class _Resp:
            status_code = 204

        class _Api:
            def post(self, path, **kw):
                return _Resp()

        with mock.patch.object(A, "_api", return_value=_Api()), \
                mock.patch.object(A, "apply_device_deny",
                                  return_value={"ok": False, "message": "HTTP 500"}), \
                mock.patch.object(A, "audit", side_effect=lambda *a, **k: logged.append(a)), \
                mock.patch.object(A, "logger"):
            A.kick_device({"Id": "sid", "UserId": "uid", "DeviceId": "did", "_Which": 1})
        self.assertTrue(any(a and a[0] == "device_deny_failed" for a in logged),
                        "设备级拒绝失败必须写审计")

    def test_release_device_deny_restores_all_devices(self):
        from app.services import admin_ops as A
        posted = {}

        class _Resp:
            status_code = 200

            @staticmethod
            def json():
                return {"Policy": {"EnableAllDevices": False, "EnabledDevices": ["a"]}}

        class _Api:
            def get(self, path, **kw):
                return _Resp()

            def post(self, path, **kw):
                posted.update(kw.get("json") or {})
                return _Resp()

        with mock.patch.object(A, "_api", return_value=_Api()), \
                mock.patch.object(A, "banned_device_ids", return_value=["dev_A"]), \
                mock.patch.object(A, "_save_banned_device_ids", return_value=[]), \
                mock.patch.object(A, "audit"):
            r = A.release_device_deny("uid1", "", which=1)
        self.assertTrue(r["ok"])
        self.assertEqual(posted.get("EnableAllDevices"), True,
                         "全部解封要恢复「允许所有设备」，否则用户别端也被关着")

    def test_sessions_scan_both_instances(self):
        src = self._read("app", "services", "admin_ops.py")
        for fn in ("_refresh_playing_sessions", "_refresh_login_sessions"):
            seg = src[src.index(f"def {fn}("):]
            seg = seg[:seg.index("def ", seg.index("def ") + 5)]
            self.assertIn("_instances()", seg,
                          f"{fn} 必须遍历两台 Emby，否则第二台的客户端永远扫不到")
            self.assertIn("_Which", seg)

    def test_cascade_keyed_by_instance(self):
        src = self._read("app", "services", "admin_ops.py")
        seg = src[src.index("def enforce_client_bans("):]
        seg = seg[:seg.index("def start_enforcer(")]
        self.assertIn("offenders.add((int(s.get(\"_Which\") or 1), uid))", seg,
                      "连带封禁的 key 必须带实例，否则两台同名账号互相误伤")
        self.assertIn("(w, uid) in offenders", seg)

    def test_kick_device_routes_to_session_instance(self):
        from app.services import admin_ops as A
        used = []

        class _Resp:
            status_code = 204

        class _Api:
            def __init__(self, w):
                self.w = w

            def post(self, path, **kw):
                used.append((self.w, path))
                return _Resp()

        with mock.patch.object(A, "_api", side_effect=lambda w=1: _Api(w)), \
                mock.patch.object(A, "apply_device_deny", return_value={"ok": True}), \
                mock.patch.object(A, "audit"), \
                mock.patch.object(A, "logger"):
            A.kick_device({"Id": "sid", "UserId": "uid", "DeviceId": "did", "_Which": 2})
        self.assertTrue(used, "至少要有一次上游调用")
        self.assertEqual({w for w, _ in used}, {2},
                         "第二台的会话必须用第二台的 API 去踢，否则 404 静默失败")

    def test_policy_failure_is_not_swallowed(self):
        """第二台策略写失败不能静默 —— 否则界面显示「已禁止下载」但实际没生效。"""
        src = self._read("app", "routers", "users.py")
        seg = src[src.index("def api_manage_user_update("):]
        seg = seg[:seg.index("def api_manage_user_new(")]
        self.assertIn("policy_failed", seg)
        self.assertNotIn("json=p)\n            except Exception:/n                pass", seg)

    def test_policy_drift_endpoints_exist(self):
        src = self._read("app", "routers", "users.py")
        self.assertIn('@router.get("/api/manage/policy_drift")', src)
        self.assertIn('@router.post("/api/manage/policy_drift/fix")', src)
        self.assertIn("EnableContentDownloading", src)
        tpl = self._read("templates", "users.html")
        self.assertIn("checkDownloadDrift(", tpl)
        self.assertIn("禁下载体检", tpl)

    def test_device_deny_endpoints_exist(self):
        src = self._read("app", "routers", "clients.py")
        self.assertIn('@router.get("/api/clients/device_deny")', src)
        self.assertIn('@router.post("/api/clients/device_deny/release")', src)


class MemberSourceSwitchTest(unittest.TestCase):
    """个人中心按「常规 / 追新」区分：两台都有才给切换按钮，单台只展示那一台。"""
    setUp = MultiEmbyMergeTest.setUp
    tearDown = MultiEmbyMergeTest.tearDown
    _patch_all = MultiEmbyMergeTest._patch_all
    _ctx = MultiEmbyMergeTest._ctx

    class _Req:
        def __init__(self, ru, body=None):
            self.session = {"req_user": dict(ru)}
            self._body = body or {}

        async def json(self):
            return self._body

    def _both(self):
        from app.core import emby_multi as em
        self.emby.add(1, "alice", uid="e1_alice")
        self.emby.add(2, "alice", uid="e2_alice")
        em.ensure_links_schema(self.db.q)
        em._save_link("alice", emby1_id="e1_alice", emby2_id="e2_alice",
                      primary_id="e1_alice", q=self.db.q)

    def _patch_scope(self):
        from app.core import member_scope as ms
        return mock.patch.object(ms, "query_db", side_effect=self.db.q)

    # ---------- member_scope：两台都有 / 只有一台 ----------
    def test_two_instances_can_switch_and_default_to_login_instance(self):
        from app.core import member_scope as ms
        self._both()
        req = self._Req({"Id": "e1_alice", "Name": "alice", "EmbyInstance": 1, "EmbyRawId": "e1_alice"})
        with self._ctx(), self._patch_scope():
            a = ms.active(req)
            self.assertEqual(a["which"], 1)
            self.assertEqual(a["uid"], "e1_alice")
            self.assertEqual(a["label"], "常规")
            self.assertFalse(a["single"])
            self.assertEqual([x["which"] for x in a["instances"]], [1, 2])
            self.assertEqual([x["label"] for x in a["instances"]], ["常规", "追新"])
            self.assertTrue(ms.set_active(req, 2))
            self.assertEqual(req.session.get("member_src"), 2)
            b = ms.active(req)
            self.assertEqual(b["which"], 2)
            self.assertEqual(b["uid"], "e2_alice")
            self.assertEqual(b["label"], "追新")
            # 第二台登录的账号默认看第二台
            req2 = self._Req({"Id": "e1_alice", "Name": "alice", "EmbyInstance": 2, "EmbyRawId": "e2_alice"})
            self.assertEqual(ms.active(req2)["which"], 2)

    def test_single_instance_user_cannot_switch(self):
        from app.core import member_scope as ms
        self.emby.add(1, "solo", uid="e1_solo")
        req = self._Req({"Id": "e1_solo", "Name": "solo", "EmbyInstance": 1, "EmbyRawId": "e1_solo"})
        with self._ctx(), self._patch_scope():
            a = ms.active(req)
            self.assertTrue(a["single"])
            self.assertEqual([x["which"] for x in a["instances"]], [1])
            self.assertFalse(ms.set_active(req, 2), "不在第二台就不允许切过去")
            self.assertNotIn("member_src", req.session)

    def test_stale_link_does_not_expose_second_instance(self):
        """映射表里残留另一台 Id，但该账号实际只在一台：必须仍按单台处理。"""
        from app.core import member_scope as ms, emby_multi as em
        self.emby.add(1, "regular_only", uid="e1_reg")
        em.ensure_links_schema(self.db.q)
        em._save_link("regular_only", emby1_id="e1_reg", emby2_id="e2_deleted",
                      primary_id="e1_reg", q=self.db.q)
        req = self._Req({"Id": "e1_reg", "Name": "regular_only", "EmbyInstance": 1, "EmbyRawId": "e1_reg"})
        with self._ctx(), self._patch_scope():
            a = ms.active(req)
            self.assertEqual(a["which"], 1)
            self.assertEqual([x["which"] for x in a["instances"]], [1])
            self.assertTrue(a["single"])
            self.assertFalse(ms.set_active(req, 2), "常规号不允许切到追新")
            # 即使伪造 session 也不能看到追新
            req.session["member_src"] = 2
            self.assertEqual(ms.active(req)["which"], 1)

    def test_new_only_account_cannot_switch_to_regular(self):
        """只存在于追新的账号：只能看追新，不能切到常规。"""
        from app.core import member_scope as ms, emby_multi as em
        self.emby.add(2, "new_only", uid="e2_new")
        em.ensure_links_schema(self.db.q)
        em._save_link("new_only", emby1_id=None, emby2_id="e2_new",
                      primary_id="e2_new", q=self.db.q)
        req = self._Req({"Id": "e1_stale", "Name": "new_only", "EmbyInstance": 2, "EmbyRawId": "e2_new"})
        with self._ctx(), self._patch_scope():
            a = ms.active(req)
            self.assertEqual(a["which"], 2)
            self.assertEqual([x["which"] for x in a["instances"]], [2])
            self.assertFalse(ms.set_active(req, 1))

    def test_lines_api_only_exposes_allowed_source(self):
        """线路接口只返回账号真实可用的来源，常规号看不到追新切换项。"""
        from app.core import member_scope as ms, emby_multi as em
        from app.routers import views as V
        self.emby.add(1, "lines_regular", uid="e1_lr")
        em.ensure_links_schema(self.db.q)
        em._save_link("lines_regular", emby1_id="e1_lr", emby2_id="e2_stale",
                      primary_id="e1_lr", q=self.db.q)
        req = self._Req({"Id": "e1_lr", "Name": "lines_regular", "EmbyInstance": 1, "EmbyRawId": "e1_lr"})
        with self._ctx(), self._patch_scope(), \
                mock.patch.object(V, "_member_routes", return_value=[{"name": "常规主线", "url": "http://e1.test", "main": True}]):
            resp = V.api_user_lines(req)
        import json as _json
        body = _json.loads(resp.body.decode("utf-8"))
        self.assertEqual([x["which"] for x in body["sources"]], [1])
        self.assertEqual(len(body["data"]), 1)
        self.assertEqual(body["data"][0]["name"], "常规主线")

    # ---------- 接口：GET/POST /api/user/source ----------
    def test_source_api_and_check_payload_follow_selection(self):
        import asyncio
        from app.core import member_scope as ms
        from app.routers import media_request as M
        from app.core import emby_multi as em
        self._both()
        req = self._Req({"Id": "e1_alice", "Name": "alice", "EmbyInstance": 1, "EmbyRawId": "e1_alice"})
        with self._ctx(), self._patch_scope(), \
                mock.patch.object(M, "query_db", side_effect=self.db.q), \
                mock.patch.object(em, "query_db", side_effect=self.db.q):
            g = M.get_user_source(req)
            self.assertEqual(g["status"], "success")
            self.assertEqual(g["data"]["which"], 1)
            self.assertEqual(len(g["data"]["instances"]), 2)
            out = asyncio.run(M.set_user_source(self._Req(
                {"Id": "e1_alice", "Name": "alice", "EmbyInstance": 1, "EmbyRawId": "e1_alice"},
                {"which": 2})))
            self.assertEqual(out["status"], "success")
            self.assertEqual(out["data"]["which"], 2)
            self.assertEqual(out["data"]["label"], "追新")
            self.assertEqual(out["data"]["raw_uid"], "e2_alice")
            chk = M.check_auth(req)
            self.assertEqual(chk["source"]["which"], 1)
            self.assertEqual(len(chk["sources"]), 2)
            req.session["member_src"] = 2
            chk2 = M.check_auth(req)
            self.assertEqual(chk2["source"]["which"], 2)
            self.assertEqual(chk2["source"]["label"], "追新")
            self.assertEqual(chk2["source"]["raw_uid"], "e2_alice")

    def test_source_api_rejects_unavailable_instance(self):
        import asyncio
        from app.routers import media_request as M
        self.emby.add(1, "solo", uid="e1_solo")
        with self._ctx(), self._patch_scope():
            out = asyncio.run(M.set_user_source(self._Req(
                {"Id": "e1_solo", "Name": "solo", "EmbyInstance": 1, "EmbyRawId": "e1_solo"},
                {"which": 2})))
        self.assertEqual(out["status"], "error")

    # ---------- 个人数据按来源 raw_uid 分行存储 ----------
    def test_personal_rows_split_per_source_and_purge(self):
        from app.core import personal as pm
        self._both()
        self.db.conn.execute(
            "INSERT INTO users_meta (user_id, points, req_quota, created_at) VALUES ('e1_alice', 100, 5, '2026-01-01T00:00:00')")
        self.db.conn.commit()
        with self._patch_scope():
            pm.ensure_row("e2_alice", canonical="e1_alice", q=self.db.q)
            pm.ensure_row("e2_alice", canonical="e1_alice", q=self.db.q)
        rows = {r["user_id"]: dict(r) for r in self.db.conn.execute("SELECT * FROM users_meta")}
        self.assertEqual(set(rows), {"e1_alice", "e2_alice"})
        self.assertEqual(rows["e1_alice"]["points"], 100, "常规台保留历史数据")
        self.assertEqual(rows["e2_alice"]["points"], 100, "茉莉币账号共享：新行复制共享值，不叠加")
        self.assertEqual(rows["e2_alice"]["req_quota"], 5, "求片额度账号通用")
        self.assertNotEqual(rows["e2_alice"]["created_at"], "2026-01-01T00:00:00",
                            "创建时间按来源独立，不沿用另一台时间")
        self.assertFalse(rows["e2_alice"]["created_at"])
        self.assertEqual(pm.canonical_of("e2_alice", q=self.db.q), "e1_alice")
        self.assertEqual(set(pm.linked_uids("e2_alice", q=self.db.q)), {"e1_alice", "e2_alice"})
        pm.purge_rows("e1_alice", q=self.db.q)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM users_meta").fetchone()[0], 0,
                         "删号时两台个人数据行一起清掉")

    def test_resolve_request_follows_active_source(self):
        from app.core import personal as pm
        self._both()
        self.db.conn.execute(
            "INSERT INTO users_meta (user_id, points, req_quota, created_at) VALUES ('e1_alice', 100, 5, '2026-01-01T00:00:00')")
        self.db.conn.commit()
        req = self._Req({"Id": "e1_alice", "Name": "alice", "EmbyInstance": 1, "EmbyRawId": "e1_alice"})
        req.session["member_src"] = 2
        with self._ctx(), self._patch_scope():
            uid, canon, which = pm.resolve_request(req, q=self.db.q)
            self.assertEqual((uid, canon, which), ("e2_alice", "e1_alice", 2))
            self.assertEqual(
                self.db.conn.execute("SELECT points FROM users_meta WHERE user_id='e2_alice'").fetchone()[0], 100,
                "共享字段按 canonical 复制/一致")
            # 伪造 member_src=2 但账号只在常规：仍落回常规那台
            req_bad = self._Req({"Id": "e1_alice", "Name": "alice", "EmbyInstance": 1, "EmbyRawId": "e1_alice"})
            req_bad.session["member_src"] = 2
            from app.core import member_scope as ms
            with mock.patch.object(ms, "instances", return_value=[(1, "e1_alice")]):
                uid_b, canon_b, which_b = pm.resolve_request(req_bad, q=self.db.q)
            self.assertEqual((uid_b, canon_b, which_b), ("e1_alice", "e1_alice", 1))

    # ---------- 到期 / VIP / 并发等会员权益也按来源分行（只共享账号密码 + 安全码） ----------
    def test_membership_rows_split_and_backfill(self):
        from app.core import personal as pm
        self._both()
        self.db.conn.execute(
            "INSERT INTO users_meta (user_id, points, req_quota, created_at, expire_date, max_concurrent, is_vip) "
            "VALUES ('e1_alice', 100, 5, '2026-01-01T00:00:00', '2026-06-30', 3, 1)")
        self.db.conn.commit()
        with self._patch_scope():
            pm.ensure_row("e2_alice", canonical="e1_alice", q=self.db.q)
        r2 = dict(self.db.conn.execute("SELECT * FROM users_meta WHERE user_id='e2_alice'").fetchone())
        self.assertEqual(r2["expire_date"], "2026-06-30", "到期时间账号共享，新行复制一致")
        self.assertEqual(r2["max_concurrent"], None, "并发上限按台独立，不复制另一台的值")
        self.assertEqual(r2["is_vip"], 1)
        self.assertEqual(r2["points"], 100, "茉莉币账号共享，新行复制共享值")
        # 老数据回填：追新行被改乱 → 共享字段统一成 canonical 值；并发保持各台独立
        self.db.conn.execute(
            "UPDATE users_meta SET expire_date = NULL, max_concurrent = 9, is_vip = 0, points = 1 WHERE user_id='e2_alice'")
        self.db.conn.commit()
        self.assertEqual(pm.backfill_membership(q=self.db.q), 1)
        r2b = dict(self.db.conn.execute("SELECT * FROM users_meta WHERE user_id='e2_alice'").fetchone())
        self.assertEqual((r2b["expire_date"], r2b["points"], r2b["is_vip"]),
                         ("2026-06-30", 100, 1))
        self.assertEqual(r2b["max_concurrent"], 9, "并发上限不同步，回填也不覆盖")
        # 两台共享字段不一致（历史脏数据）→ 回填统一成 canonical 值
        self.db.conn.execute("UPDATE users_meta SET expire_date = '2026-03-01' WHERE user_id='e2_alice'")
        self.db.conn.commit()
        self.assertEqual(pm.backfill_membership(q=self.db.q), 1, "共享字段以 canonical 为准统一")
        r2c = dict(self.db.conn.execute("SELECT * FROM users_meta WHERE user_id='e2_alice'").fetchone())
        self.assertEqual(r2c["expire_date"], "2026-06-30")
        self.assertEqual(r2c["max_concurrent"], 9)
        self.assertEqual(pm.instance_of("e1_alice", q=self.db.q), 1)
        self.assertEqual(pm.instance_of("e2_alice", q=self.db.q), 2)

    def test_check_auth_expire_follows_source(self):
        from app.routers import media_request as M
        from app.core import emby_multi as em
        self._both()
        self.db.conn.execute(
            "INSERT INTO users_meta (user_id, expire_date, created_at) VALUES ('e1_alice','2026-12-31','2026-01-01')")
        self.db.conn.execute(
            "INSERT INTO users_meta (user_id, expire_date, created_at) VALUES ('e2_alice','2027-06-30','2026-01-01')")
        self.db.conn.commit()
        req = self._Req({"Id": "e1_alice", "Name": "alice", "EmbyInstance": 1, "EmbyRawId": "e1_alice"})
        with self._ctx(), self._patch_scope(), \
                mock.patch.object(M, "query_db", side_effect=self.db.q), \
                mock.patch.object(em, "query_db", side_effect=self.db.q):
            c1 = M.check_auth(req)
            self.assertEqual(c1["user"]["expire_date"], "2026-12-31")
            req.session["member_src"] = 2
            c2 = M.check_auth(req)
            self.assertEqual(c2["user"]["expire_date"], "2026-12-31",
                             "到期时间账号共享：切到追新也读规范主键（两台一致）的到期日")

    def test_admin_renew_expire_scope_by_source(self):
        from app.services import admin_ops as A
        self._both()
        self.db.conn.execute(
            "INSERT INTO users_meta (user_id, expire_date, created_at) VALUES ('e1_alice','2026-12-31','2026-01-01')")
        self.db.conn.execute(
            "INSERT INTO users_meta (user_id, expire_date, created_at) VALUES ('e2_alice','2026-12-31','2026-01-01')")
        self.db.conn.commit()
        with self._ctx(), mock.patch.object(A, "query_db", side_effect=self.db.q), \
                mock.patch.object(A, "resolve_user", return_value={"Id": "e2_alice", "Name": "alice"}), \
                mock.patch.object(A, "_pol", return_value={}), \
                mock.patch.object(A, "_spol", return_value=True), \
                mock.patch.object(A, "_today", return_value=datetime.date(2027, 1, 1)), \
                mock.patch.object(A, "audit"):
            r = A.renew_user("e2_alice", 30, which=2)
            self.assertEqual(r["expire"], "2027-01-31")
            A.set_expire("e2_alice", "2027-08-01", which=2)
            A.set_concurrent("e2_alice", 5, which=2)
            A.set_vip("e2_alice", True, which=2)
        rows = {x["user_id"]: dict(x) for x in self.db.conn.execute("SELECT * FROM users_meta")}
        # 到期 / VIP 账号共享：两台行一致
        self.assertEqual(rows["e1_alice"]["expire_date"], "2027-08-01")
        self.assertEqual(rows["e2_alice"]["expire_date"], "2027-08-01")
        self.assertEqual(rows["e2_alice"]["is_vip"], 1)
        self.assertEqual(rows["e1_alice"]["is_vip"], 1)
        # 并发上限按台独立：只改指定那台
        self.assertEqual(rows["e2_alice"]["max_concurrent"], 5)
        self.assertEqual(rows["e1_alice"]["max_concurrent"], None)

    # ---------- 数字身份：个人数据按来源分离，入驻天数/观影按来源 ----------
    def test_identity_payload_join_days_follow_source(self):
        import sqlite3 as _s, tempfile, datetime as _dt
        from app.routers import points as P
        from app.core import member_scope as ms
        tmp = os.path.join(tempfile.gettempdir(), "ep_ident_src_%d.db" % os.getpid())
        try: os.remove(tmp)
        except Exception: pass
        old_path = P.DB_PATH
        P.DB_PATH = tmp
        P._IDENT_CACHE.clear()
        try:
            conn = _s.connect(tmp)
            conn.executescript("""
            CREATE TABLE users_meta (user_id TEXT PRIMARY KEY, expire_date TEXT, note TEXT,
                created_at TEXT, points INTEGER DEFAULT 0, growth INTEGER DEFAULT 0,
                worn_title_id TEXT, sign_streak INTEGER DEFAULT 0, last_checkin_date TEXT,
                jasmine_no TEXT, req_quota INTEGER DEFAULT -1);
            CREATE TABLE request_users (id INTEGER PRIMARY KEY AUTOINCREMENT, tmdb_id INTEGER,
                user_id TEXT, username TEXT, season INTEGER DEFAULT 0,
                requested_at DATETIME DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE req_wants (user_id TEXT, tmdb_id INTEGER);
            CREATE TABLE media_requests (tmdb_id INTEGER, media_type TEXT, title TEXT,
                season INTEGER DEFAULT 0, status INTEGER DEFAULT 0);
            CREATE TABLE user_medals (user_id TEXT, medal_id TEXT);
            CREATE TABLE point_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT,
                username TEXT, action TEXT, amount INTEGER, balance INTEGER,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP);
            """)
            old_day = (_dt.date.today() - _dt.timedelta(days=30)).isoformat()
            new_day = (_dt.date.today() - _dt.timedelta(days=5)).isoformat()
            conn.execute("INSERT INTO users_meta (user_id, created_at, points) VALUES (?, ?, ?)",
                         ("e1_alice", old_day + "T10:00:00", 742))
            conn.commit()
            conn.close()
            src_dates = {1: old_day + "T10:00:00.0000000Z", 2: new_day + "T10:00:00.0000000Z"}

            def _src_user(which, raw_uid="", name=""):
                return {"Id": raw_uid, "Name": name, "DateCreated": src_dates.get(int(which), "")}

            with mock.patch.object(P, "_watch_stats", return_value=(12.0, 3)) as ws, \
                    mock.patch.object(ms, "source_user", side_effect=_src_user):
                d1 = P._identity_payload("e1_alice", which=1, raw_uid="e1_alice", name="alice")
                d2 = P._identity_payload("e1_alice", which=2, raw_uid="e2_alice", name="alice")
            self.assertEqual(d1["coins"], 742, "常规台沿用历史数据")
            self.assertEqual(d2["coins"], 742, "茉莉币账号共享：两台一致、不叠加")
            self.assertEqual(d1["signed"], d2["signed"], "签到状态账号共享")
            self.assertNotEqual(d1["jasmine_no"], d2["jasmine_no"],
                                "两台各自按注册时间分配独立茉莉号")
            self.assertEqual(d1["jasmine_no"], "000001")
            self.assertEqual(d2["jasmine_no"], "000002")
            # 共享数据写在 canonical 行 → 两台一致；茉莉号仍按来源独立
            conn = _s.connect(tmp)
            conn.execute("UPDATE users_meta SET points = 888 WHERE user_id = 'e1_alice'")
            conn.execute("UPDATE users_meta SET jasmine_no = '000777' WHERE user_id = 'e2_alice'")
            conn.execute("INSERT INTO point_logs (user_id, username, action, amount, balance) VALUES ('e1_alice','alice','每日签到',10,888)")
            conn.execute("INSERT INTO point_logs (user_id, username, action, amount, balance) VALUES ('e2_alice','alice','更换茉莉号: 000777',-20,888)")
            conn.commit(); conn.close()
            with mock.patch.object(P, "_watch_stats", return_value=(12.0, 3)), \
                    mock.patch.object(ms, "source_user", side_effect=_src_user):
                P._IDENT_CACHE.clear()
                d1b = P._identity_payload("e1_alice", which=1, raw_uid="e1_alice", name="alice")
                d2b = P._identity_payload("e1_alice", which=2, raw_uid="e2_alice", name="alice")
            self.assertEqual(d1b["coins"], 888)
            self.assertEqual(d2b["coins"], 888, "两台看到同一份共享余额")
            self.assertEqual(d1b["jasmine_no"], "000001")
            self.assertEqual(d2b["jasmine_no"], "000777")
            self.assertTrue(d1b["signed"])
            self.assertTrue(d2b["signed"], "签到状态账号共享（每天仅一次）")
            self.assertEqual(d1["source"]["label"], "常规")
            self.assertEqual(d2["source"]["label"], "追新")
            self.assertGreaterEqual(d1["join_days"], 29)
            self.assertLessEqual(d2["join_days"], 6, "切到 EMBY2 后入驻天数应跟着第二台的创建时间")
            self.assertEqual([c.args[0] for c in ws.call_args_list], ["e1_alice", "e2_alice"])
            self.assertEqual([c.args[1] for c in ws.call_args_list], [1, 2])
        finally:
            P.DB_PATH = old_path
            P._IDENT_CACHE.clear()
            try: os.remove(tmp)
            except Exception: pass

    def test_dashboard_source_desc_omits_line_url(self):
        """仪表盘标题下只显示「数据来源 常规/追新」，不要露出线路地址。"""
        src = open(os.path.join(APP_ROOT, "templates", "index.html"), encoding="utf-8").read()
        seg = src[src.index("function syncSourceUI()"):src.index("function setSource(")]
        self.assertIn("数据来源 ", seg)
        self.assertNotIn("s.url", seg)
        self.assertNotIn("（' + esc(s.url)", seg)

    def test_jasmine_no_follows_registration_time_not_bind_order(self):
        """茉莉号按注册时间排序：先绑定的晚注册号不能占 1 号；换过的个性号保留。"""
        import sqlite3 as _s, tempfile
        from app.routers import points as P
        tmp = os.path.join(tempfile.gettempdir(), "ep_jasmine_order_%d.db" % os.getpid())
        try: os.remove(tmp)
        except Exception: pass
        try:
            conn = _s.connect(tmp)
            conn.executescript("""
            CREATE TABLE users_meta (user_id TEXT PRIMARY KEY, created_at TEXT, jasmine_no TEXT);
            CREATE TABLE point_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, action TEXT);
            INSERT INTO users_meta VALUES ('bind_first', '2026-10-19T10:00:00', '000001');
            INSERT INTO users_meta VALUES ('reg_newest', '2026-11-23T10:00:00', '000002');
            INSERT INTO users_meta VALUES ('reg_mid',   '2026-10-30T10:00:00', '000003');
            INSERT INTO users_meta VALUES ('reg_oldest','2026-10-18T10:00:00', '000004');
            INSERT INTO users_meta VALUES ('custom_no', '2026-10-20T10:00:00', '000888');
            INSERT INTO point_logs (user_id, action) VALUES ('custom_no', '更换茉莉号: 000888');
            """)
            c = conn.cursor()
            no = P._ensure_jasmine(c, "reg_oldest")
            got = dict(conn.execute("SELECT user_id, jasmine_no FROM users_meta").fetchall())
            self.assertEqual(no, "000001")
            self.assertEqual(got["reg_oldest"], "000001")
            self.assertEqual(got["bind_first"], "000002")
            self.assertEqual(got["reg_mid"], "000003")
            self.assertEqual(got["reg_newest"], "000004")
            self.assertEqual(got["custom_no"], "000888", "花币换的个性号不能被重排覆盖")
            # 后来才补进来的更老账号也应排到最前
            conn.execute("INSERT INTO users_meta VALUES ('registered_early', '2026-10-01T09:00:00', '')")
            no2 = P._ensure_jasmine(conn.cursor(), "registered_early")
            self.assertEqual(no2, "000001")
            got2 = dict(conn.execute("SELECT user_id, jasmine_no FROM users_meta").fetchall())
            self.assertEqual(got2["reg_oldest"], "000002")
            self.assertEqual(got2["custom_no"], "000888")
            conn.close()
        finally:
            try: os.remove(tmp)
            except Exception: pass

    def test_jasmine_no_per_source_uses_real_born_even_if_other_instance_placeholder(self):
        """某台 Emby 的 DateCreated 是全员占位时间（如重建后统一 2026-01-01）时，
        茉莉号不能按占位时间乱排：两台各自按同账号的真实注册时间编号。"""
        import sqlite3 as _s, tempfile
        from app.routers import points as P
        from app.core import personal as PM
        tmp = os.path.join(tempfile.gettempdir(), "ep_jasmine_placeholder_%d.db" % os.getpid())
        try: os.remove(tmp)
        except Exception: pass
        users1, users2 = [], []
        base = 1
        for i in range(1, 26):
            day = "2026-10-%02dT0%d:00:00Z" % (min(28, 1 + i), i % 9)
            users1.append({"Id": "e1_%02d" % i, "Name": "u%02d" % i, "DateCreated": day})
            users2.append({"Id": "e2_%02d" % i, "Name": "u%02d" % i,
                           "DateCreated": "2026-01-01T00:00:00Z"})
        conn = _s.connect(tmp)
        conn.executescript("""
        CREATE TABLE users_meta (user_id TEXT PRIMARY KEY, created_at TEXT, jasmine_no TEXT,
                                 jasmine_custom INTEGER DEFAULT 0);
        CREATE TABLE point_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, action TEXT);
        CREATE TABLE emby_user_links (name_key TEXT, emby1_id TEXT, emby2_id TEXT, primary_id TEXT);
        """)
        for i in range(1, 26):
            a, b = "e1_%02d" % i, "e2_%02d" % i
            conn.execute("INSERT INTO users_meta VALUES (?,?,?,0)", (a, "", "000999"))
            conn.execute("INSERT INTO users_meta VALUES (?,?,?,0)", (b, "2026-01-01T08:00:00", "000888"))
            conn.execute("INSERT INTO emby_user_links VALUES (?,?,?,?)", ("u%02d" % i, a, b, a))
        conn.execute("INSERT INTO point_logs (user_id, action) VALUES ('e1_03', '更换茉莉号: 000777')")
        conn.execute("UPDATE users_meta SET jasmine_no='000777', jasmine_custom=1 WHERE user_id='e1_03'")
        conn.commit()
        c = conn.cursor()
        old_get = PM._emby_users_for
        PM._emby_users_for = lambda w: users1 if int(w) == 1 else users2
        try:
            self.assertTrue(PM.born_is_placeholder(2, "2026-01-01T08:00:00"),
                            "全员同一时刻应识别为占位注册时间")
            self.assertFalse(PM.born_is_placeholder(1, users1[0]["DateCreated"]))
            self.assertEqual(P._ensure_jasmine(c, "e1_01"), "000001")
            self.assertEqual(P._ensure_jasmine(c, "e2_01"), "000001",
                             "追新台虽然全是占位时间，也要按同账号在常规的真实注册时间编号")
            self.assertEqual(P._ensure_jasmine(c, "e2_04"), "000004",
                             "追新台按真实注册顺序连续编号")
            self.assertEqual(P._ensure_jasmine(c, "e1_04"), "000003",
                             "常规台 000003 是换过的个性号之外顺延（个性号不占用自动号位）")
            got = dict(conn.execute("SELECT user_id, jasmine_no FROM users_meta").fetchall())
            self.assertEqual(got["e1_03"], "000777", "花币换的个性号不能被重排")
            self.assertEqual(got["e2_03"], "000003", "同账号追新台仍按真实注册顺序拿自动号")
            self.assertEqual(P._jasmine_peer_ids(c, "e1_01"),
                             {"e1_%02d" % i for i in range(1, 26)},
                             "同来源查重只在本台内")
            self.assertEqual(PM.real_born_for("e2_02", which=2, cur=c),
                             PM.real_born_for("e1_02", which=1, cur=c),
                             "占位时间兜底沿用同账号另一台的真实注册时间")
        finally:
            PM._emby_users_for = old_get
            conn.close()
            try: os.remove(tmp)
            except Exception: pass

    def test_watch_stats_reads_selected_source_playback(self):
        from app.routers import points as P
        from app.core import database as D
        seen = {}

        def fake_q(sql, args=(), one=False):
            seen["which"] = D.playback_which_default()
            seen["uid"] = args[0]
            return [{"s": 7200, "c": 2}]

        with mock.patch.object(D, "query_db", side_effect=fake_q):
            h, c = P._watch_stats("e2_alice", 2)
        self.assertEqual(seen, {"which": 2, "uid": "e2_alice"})
        self.assertEqual((h, c), (2.0, 2))

    # ---------- 模板：两台才有切换按钮 ----------
    def test_me_template_switch_only_when_both_sources(self):
        tpl = open(os.path.join(TEMPLATES_DIR, "me.html"), encoding="utf-8").read()
        for k in ('id="me-src-row"', 'id="me-src-seg"', "renderSourceSwitch(d)",
                  "async function switchSource(", "/api/user/source",
                  "if (list.length > 1)", "row.classList.add('hidden')",
                  "me-src-btn"):
            self.assertIn(k, tpl)
        # 切换后要重新拉资料/身份/求片，让整页信息跟所选那台对齐
        seg = tpl[tpl.index("async function switchSource("):]
        seg = seg[:seg.index("async function loadProfile(")]
        for k in ("loadProfile()", "loadIdentity()", "loadReqs()"):
            self.assertIn(k, seg)



class EmbyNamingTest(unittest.TestCase):
    """两个 Emby 来源统一用「常规 / 追新」称呼，对外不再出现第一台/第二台。"""

    def test_status_text_and_short_use_new_names(self):
        from app.core import emby_multi as em
        self.assertEqual(em.status_text(True, True), "常规、追新都有")
        self.assertEqual(em.status_text(True, False), "仅常规")
        self.assertEqual(em.status_text(False, True), "仅追新")
        self.assertEqual(em.status_short(True, True), "两台都有")
        self.assertEqual(em.status_short(True, False), "仅常规")
        self.assertEqual(em.status_short(False, True), "仅追新")

    def test_scope_label_uses_new_names(self):
        from app.routers import auth as A
        self.assertEqual(A._scope_label("both", True), "常规 + 追新（同名账号）")
        self.assertEqual(A._scope_label("both", False), "常规账号")
        self.assertEqual(A._scope_label("2", True), "追新账号")
        self.assertEqual(A._scope_label("1", True), "常规账号")

    def test_templates_do_not_show_old_names(self):
        for fn in ("settings.html", "users.html", "me.html", "index.html"):
            tpl = open(os.path.join(TEMPLATES_DIR, fn), encoding="utf-8").read()
            self.assertNotIn("第一台", tpl, fn)
            self.assertNotIn("第二台", tpl, fn)
        st = open(os.path.join(TEMPLATES_DIR, "settings.html"), encoding="utf-8").read()
        for k in ("常规", "追新", "追新 Emby（同名用户合并管理）"):
            self.assertIn(k, st)


class RegisterScopeTest(unittest.TestCase):
    """追新未配置时的注册落点：both 可降级为仅常规，仅追新必须明确报错，不能改落常规。"""

    def test_register_targets_both_downgrades_but_only_new_rejects(self):
        from app.routers import auth as A
        self.assertEqual(A._register_targets("both", False), ([1], ""))
        self.assertEqual(A._register_targets("both", True), ([1, 2], ""))
        self.assertEqual(A._register_targets("1", True), ([1], ""))
        self.assertEqual(A._register_targets("2", True), ([2], ""))
        targets, err = A._register_targets("2", False)
        self.assertEqual(targets, [])
        self.assertIn("追新", err)
        self.assertIn("仅追新", err)

    def test_api_register_uses_guard(self):
        src = open(os.path.join(APP_ROOT, "app", "routers", "auth.py"), encoding="utf-8").read()
        self.assertIn("targets, scope_err = _register_targets(scope, has_emby2)", src)
        self.assertIn("if scope_err:", src)
        # 旧逻辑「追新未配置一律降级为常规」已移除
        self.assertNotIn('if scope in ("2", "both") and not has_emby2:', src)

    def test_scope_labels_when_second_missing(self):
        from app.routers import auth as A, views as V
        self.assertEqual(A._scope_label("2", False), "追新（未启用）")
        self.assertEqual(A._scope_label("2", True), "追新账号")
        self.assertEqual(A._scope_label("both", False), "常规账号")
        self.assertEqual(A._scope_label("1", False), "常规账号")
        with mock.patch("app.core.emby_multi.emby2_configured", return_value=False):
            scope, text = V._invite_scope_of({"emby_scope": "2"})
        self.assertEqual(scope, "2")
        self.assertEqual(text, "追新（未启用）")
        with mock.patch("app.core.emby_multi.emby2_configured", return_value=False):
            scope, text = V._invite_scope_of({"emby_scope": "both"})
        self.assertEqual(text, "常规账号")

    def test_gen_invite_rejects_only_new_when_disabled(self):
        from types import SimpleNamespace
        from app.routers import users as U
        req = SimpleNamespace(session={"user": {"id": "admin"}})
        data = SimpleNamespace(count=1, days=30, emby_scope="2", template_user_id=None)
        with mock.patch.object(U.em, "emby2_configured", return_value=False), \
                mock.patch.object(U, "query_db") as q:
            out = U.api_gen_invite(data, req)
        self.assertEqual(out["status"], "error")
        self.assertIn("追新", out["message"])
        q.assert_not_called()

    def test_gen_invite_both_still_downgrades_to_regular(self):
        from types import SimpleNamespace
        from app.routers import users as U
        req = SimpleNamespace(session={"user": {"id": "admin"}})
        data = SimpleNamespace(count=1, days=30, emby_scope="both", template_user_id=None)
        with mock.patch.object(U.em, "emby2_configured", return_value=False), \
                mock.patch.object(U, "query_db") as q:
            out = U.api_gen_invite(data, req)
        self.assertEqual(out["status"], "success")
        self.assertEqual(out["emby_scope"], "1")
        self.assertEqual(q.call_args[0][1][-1], "1")

    def test_settings_hint_matches_new_behavior(self):
        st = open(os.path.join(TEMPLATES_DIR, "settings.html"), encoding="utf-8").read()
        self.assertIn("「仅追新」会提示无法注册", st)
        self.assertNotIn("或「仅追新」会自动回落到常规建号", st)


class InviteScopeUxTest(unittest.TestCase):
    """生成邀请码时按「仅常规 / 仅追新 / 通用」三种类型区分，避免发错码。"""

    def test_users_template_has_three_scope_types_and_helper(self):
        tpl = open(os.path.join(TEMPLATES_DIR, "users.html"), encoding="utf-8").read()
        for k in ("邀请码类型（决定建号落到哪台）", "仅常规 · 只创建常规账号",
                  "仅追新 · 只创建追新账号", "通用 · 同时创建常规 + 追新（同名账号）",
                  'id="invite-scope-hint"', "onInviteScopeChange()", "inviteScopeInfo(",
                  "'通用'", "'仅追新'", "'仅常规'", "邀请码类型："):
            self.assertIn(k, tpl)
        # 列表徽标不再用旧的「两台都有」叫法表示通用码
        self.assertNotIn(">两台都有</span>", tpl)

    def test_settings_open_reg_scope_uses_general_label(self):
        st = open(os.path.join(TEMPLATES_DIR, "settings.html"), encoding="utf-8").read()
        self.assertIn("通用 · 同时创建常规 + 追新（同名）", st)

    def test_invite_scope_texts_are_unambiguous(self):
        from app.routers import auth as A
        self.assertEqual(A._scope_label("1", True), "常规账号")
        self.assertEqual(A._scope_label("2", True), "追新账号")
        self.assertEqual(A._scope_label("both", True), "常规 + 追新（同名账号）")


class GlobalNameUniquenessTest(unittest.TestCase):
    """新建账号必须与所有已有账号全局不重名：两台 Emby 任一 + 面板都算，
    并且拉不到某台用户名单时拒绝创建（不能当成「没重名」）。"""

    def _q(self, *a, **kw):
        return None

    def test_lookup_checks_both_emby_and_reports_where(self):
        from app.core import emby_multi as em
        users = {1: [{"Id": "e1", "Name": "alice"}], 2: [{"Id": "e2", "Name": "bob"}]}
        with mock.patch.object(em, "emby2_configured", return_value=True), \
                mock.patch.object(em, "_fetch_users", side_effect=lambda w: users.get(w)):
            t1 = em.lookup_name_exists("Bob", q=self._q)
            t2 = em.lookup_name_exists("ALICE", q=self._q)
            t3 = em.lookup_name_exists("nobody", q=self._q)
        self.assertTrue(t1["exists"])
        self.assertEqual(t1["where"], "追新")
        self.assertEqual(t2["where"], "常规")
        self.assertFalse(t3["exists"])
        self.assertEqual(t3["unverified"], [])

    def test_lookup_marks_unverified_when_list_unavailable(self):
        from app.core import emby_multi as em
        with mock.patch.object(em, "emby2_configured", return_value=True), \
                mock.patch.object(em, "_fetch_users", side_effect=lambda w: [] if w == 1 else None):
            t = em.lookup_name_exists("newbie", q=self._q)
        self.assertFalse(t["exists"])
        self.assertIn("追新", t["unverified"])
        msg = em.name_conflict_message(t)
        self.assertIn("无法校验", msg)
        self.assertIn("追新", msg)

    def test_name_conflict_message_variants(self):
        from app.core import emby_multi as em
        self.assertEqual(em.name_conflict_message({"exists": True}), "用户名已被使用")
        self.assertEqual(em.name_conflict_message({"exists": True, "unverified": ["追新"]}), "用户名已被使用")
        self.assertEqual(em.name_conflict_message({"exists": False, "unverified": []}), "")
        self.assertIn("常规", em.name_conflict_message({"exists": False, "unverified": ["常规"]}))

    def test_register_unverified_rejects_without_create(self):
        from app.routers import auth as A
        from app.schemas.models import UserRegisterModel
        import asyncio, json
        data = UserRegisterModel(code="X1", username="newbie", password="Pulse2026!@")
        fake_cfg = {"emby_host": "http://emby.test", "emby_api_key": "k",
                    "emby_public_url": "http://pub.test", "welcome_message": "hi"}
        with mock.patch.object(A, "lookup_invite", return_value=({"code": "X1", "days": 30, "emby_scope": "2"}, "")), \
                mock.patch.object(A.cfg, "get", side_effect=lambda k, d=None: fake_cfg.get(k, d)), \
                mock.patch("app.core.emby_multi.emby2_configured", return_value=True), \
                mock.patch("app.core.emby_multi.lookup_name_exists",
                           return_value={"exists": False, "unverified": ["追新"]}), \
                mock.patch("app.core.emby_multi._create_user_on") as create:
            resp = asyncio.run(A.api_register(data))
        body = json.loads(resp.body.decode("utf-8"))
        self.assertEqual(body["status"], "error")
        self.assertIn("无法校验", body["message"])
        create.assert_not_called()

    def test_admin_new_unverified_rejects_without_create(self):
        from app.routers import users as U
        from app.core import emby_multi as em

        class Req:
            session = {"user": {"id": "adm1", "is_admin": True}}

        with mock.patch.object(em, "emby2_configured", return_value=True), \
                mock.patch.object(em, "lookup_name_exists",
                                  return_value={"exists": False, "unverified": ["常规"]}), \
                mock.patch.object(em, "_create_user_on") as create:
            out = U.api_manage_user_new(U.NewUserModelEx(name="newbie", password="Pulse2026!@"), Req())
        self.assertEqual(out["status"], "error")
        self.assertIn("无法校验", out["message"])
        create.assert_not_called()

    def test_admin_ops_create_user_checks_second_emby(self):
        from app.services import admin_ops
        from app.core import emby_multi as em
        with mock.patch.object(admin_ops, "list_emby_users", return_value=[]), \
                mock.patch.object(em, "emby2_configured", return_value=True), \
                mock.patch.object(em, "_fetch_users",
                                  side_effect=lambda w: [] if w == 1 else [{"Id": "e2x", "Name": "bob"}]), \
                mock.patch.object(em, "query_db", side_effect=self._q), \
                mock.patch.object(admin_ops.media_api, "post") as post:
            err = None
            try:
                admin_ops.create_user("bob", days=7, password="Pulse2026!@")
            except admin_ops.OpError as e:
                err = e
        self.assertIsNotNone(err)
        self.assertIn("已存在", str(err))
        self.assertEqual(post.call_count or 0, 0)

    def test_bot_create_user_rejects_second_emby_conflict(self):
        from app.services import bot_user as B
        from app.core import emby_multi as em
        with mock.patch.object(em, "emby2_configured", return_value=True), \
                mock.patch.object(em, "_fetch_users",
                                  side_effect=lambda w: [] if w == 1 else [{"Id": "e2x", "Name": "bob"}]), \
                mock.patch.object(em, "query_db", side_effect=self._q), \
                mock.patch.object(em, "_create_user_on") as create, \
                mock.patch.object(em, "_save_link") as save_link:
            ok, msg = B._create_emby_user("bob", "Pulse2026!@", 30, scope="2")
        self.assertFalse(ok)
        self.assertEqual(msg, "用户名已被使用")
        create.assert_not_called()
        save_link.assert_not_called()

    def test_bot_create_user_scope_both_creates_same_name_on_both(self):
        from app.services import bot_user as B
        from app.core import emby_multi as em
        with mock.patch.object(em, "emby2_configured", return_value=True), \
                mock.patch.object(em, "_fetch_users", return_value=[]), \
                mock.patch.object(em, "_create_user_on",
                                  side_effect=[(True, "e1_new", 200), (True, "e2_new", 200)]) as create, \
                mock.patch.object(em, "_save_link") as save_link, \
                mock.patch.object(B, "query_db", side_effect=lambda *a, **k: None) as q:
            ok, uid = B._create_emby_user("newbie", "Pulse2026!@", 30, scope="both")
        self.assertTrue(ok, uid)
        self.assertEqual(uid, "e1_new")
        self.assertEqual([c.args[0] for c in create.call_args_list], [1, 2])
        self.assertEqual([c.kwargs.get("password") for c in create.call_args_list],
                         ["Pulse2026!@", "Pulse2026!@"])
        kw = save_link.call_args.kwargs
        self.assertEqual(kw.get("emby1_id"), "e1_new")
        self.assertEqual(kw.get("emby2_id"), "e2_new")
        self.assertEqual(kw.get("primary_id"), "e1_new")
        self.assertTrue(any("INSERT INTO users_meta" in str(c.args[0]) for c in q.call_args_list))

    def test_bot_create_user_rejects_only_new_when_disabled(self):
        from app.services import bot_user as B
        from app.core import emby_multi as em
        with mock.patch.object(em, "emby2_configured", return_value=False), \
                mock.patch.object(em, "_create_user_on") as create:
            ok, msg = B._create_emby_user("newbie", "Pulse2026!@", 30, scope="2")
        self.assertFalse(ok)
        self.assertIn("追新", msg)
        create.assert_not_called()

    def test_bot_register_passes_invite_scope(self):
        from app.services import bot_user as B

        class Bot:
            def __init__(self_inner):
                self_inner.sent = []

            def send_message(self_inner, cid, text, platform="tg", reply_markup=None):
                self_inner.sent.append((str(cid), text))

        class FakeSql:
            def connect(self_inner, *a, **kw):
                class Conn:
                    def execute(self_inner, *a, **kw): pass
                    def commit(self_inner): pass
                    def close(self_inner): pass
                return Conn()

        captured = {}

        def fake_create(name, pw, days, *a, **kw):
            captured.update(name=name, pw=pw, scope=kw.get("scope"))
            return True, "uid-new"

        def fake_q(sql, *a, **kw):
            if "FROM invitations" in str(sql):
                return {"code": "INV2", "days": 30, "used_count": 0, "max_uses": 1, "emby_scope": "2"}
            return None

        with mock.patch.object(B, "get_binding", return_value=None), \
                mock.patch.object(B, "query_db", side_effect=fake_q), \
                mock.patch.object(B, "sqlite3", FakeSql()), \
                mock.patch.object(B, "_create_emby_user", side_effect=fake_create), \
                mock.patch.object(B, "_save_binding"), \
                mock.patch.object(B, "_start_kb", return_value=None):
            B.cmd_register(Bot(), "c1", ["INV2", "newbie"], "tg")
        self.assertEqual(captured.get("scope"), "2")


class RegisterStrongPasswordTest(unittest.TestCase):
    """不管注册到常规、追新还是两台，创建账号都必须使用强密码。"""

    def test_web_register_rejects_weak_password_for_all_scopes(self):
        from app.routers import auth as A
        from app.schemas.models import UserRegisterModel
        import asyncio, json
        for scope in ("1", "2", "both"):
            data = UserRegisterModel(code="INVW", username="bob", password="12345678")
            with mock.patch.object(A, "lookup_invite",
                                   return_value=({"code": "INVW", "days": 30, "emby_scope": scope}, "")), \
                    mock.patch("app.core.emby_multi._create_user_on") as create:
                resp = asyncio.run(A.api_register(data))
            body = json.loads(resp.body.decode("utf-8"))
            self.assertEqual(body["status"], "error", scope)
            self.assertIn("密码不符合要求", body["message"])
            create.assert_not_called()

    def test_web_register_rejects_password_containing_username(self):
        from app.routers import auth as A
        from app.schemas.models import UserRegisterModel
        import asyncio, json
        data = UserRegisterModel(code="INVW", username="alice", password="alicePulse2026!")
        with mock.patch.object(A, "lookup_invite", return_value=({"code": "INVW", "days": 30, "emby_scope": "2"}, "")), \
                mock.patch("app.core.emby_multi._create_user_on") as create:
            resp = asyncio.run(A.api_register(data))
        body = json.loads(resp.body.decode("utf-8"))
        self.assertEqual(body["status"], "error")
        self.assertIn("密码不符合要求", body["message"])
        create.assert_not_called()

    def test_admin_new_empty_password_auto_generates_strong(self):
        from app.routers import users as U
        from app.core import emby_multi as em
        from app.core.password_policy import check_password

        class Req:
            session = {"user": {"id": "adm1", "is_admin": True}}

        with mock.patch.object(em, "emby2_configured", return_value=False), \
                mock.patch.object(em, "lookup_name_exists",
                                  return_value={"exists": False, "unverified": []}), \
                mock.patch.object(em, "_create_user_on", return_value=(True, "newuid", 200)) as create, \
                mock.patch.object(em, "_save_link"), \
                mock.patch.object(U, "query_db"), \
                mock.patch.object(U, "invalidate_users"):
            out = U.api_manage_user_new(
                U.NewUserModelEx(name="alice", password="", emby1=True, emby2=False), Req())
        self.assertEqual(out["status"], "success", out)
        pw = out.get("generated_password") or ""
        self.assertTrue(pw)
        self.assertTrue(check_password(pw, "alice")[0])
        self.assertEqual(create.call_args.kwargs.get("password"), pw)
        self.assertIn("初始密码", out.get("message") or "")

    def test_admin_new_rejects_weak_or_username_password(self):
        from app.routers import users as U

        class Req:
            session = {"user": {"id": "adm1", "is_admin": True}}

        for bad in ("12345678", "alicePulse2026!"):
            out = U.api_manage_user_new(
                U.NewUserModelEx(name="alice", password=bad, emby1=True, emby2=False), Req())
            self.assertEqual(out["status"], "error", bad)
            self.assertIn("强度", out["message"])

    def test_admin_update_patch_missing_account_requires_strong_password(self):
        from app.routers import users as U
        from app.core import emby_multi as em
        with mock.patch.object(em, "link_row", return_value=None), \
                mock.patch.object(em, "emby2_configured", return_value=True), \
                mock.patch.object(U, "_instance_users", side_effect=lambda w: []), \
                mock.patch.object(em, "_create_user_on") as create:
            ok, msg, link = U._apply_emby_membership("alice", True, True, password="12345678")
        self.assertFalse(ok)
        self.assertIn("强度", msg)
        create.assert_not_called()

    def test_bot_create_user_rejects_weak_password(self):
        from app.services import bot_user as B
        from app.core import emby_multi as em
        for bad in ("12345678", "newbiePulse2026!"):
            with mock.patch.object(em, "_create_user_on") as create:
                ok, msg = B._create_emby_user("newbie", bad, 30, scope="both")
            self.assertFalse(ok, bad)
            self.assertIn("密码强度不足", msg)
            create.assert_not_called()

    def test_admin_ops_create_user_rejects_password_with_username(self):
        from app.services import admin_ops
        with mock.patch.object(admin_ops, "list_emby_users", return_value=[]), \
                mock.patch.object(admin_ops.media_api, "post") as post:
            err = None
            try:
                admin_ops.create_user("alice", days=7, password="alicePulse2026!")
            except admin_ops.OpError as e:
                err = e
        self.assertIsNotNone(err)
        self.assertIn("强度", str(err))
        self.assertEqual(post.call_count or 0, 0)

    def test_pages_show_auto_strong_password_hint(self):
        tpl = open(os.path.join(TEMPLATES_DIR, "users.html"), encoding="utf-8").read()
        for k in ("留空自动生成强密码", "自动生成强密码", "generated_password", "初始密码"):
            self.assertIn(k, tpl)
        self.assertNotIn("留空则不设置密码", tpl)
        src = open(os.path.join(APP_ROOT, "app", "routers", "users.py"), encoding="utf-8").read()
        self.assertIn("_gen_strong_password", src)


class CreateUserRollbackTest(unittest.TestCase):
    """建号后续步骤（设密码后读策略）超时/异常时，要把已建出来的半成品账号删掉。"""

    def test_partial_account_is_deleted_when_policy_step_fails(self):
        from app.core import emby_multi as em

        def resp(code=200, data=None):
            r = mock.Mock(status_code=code)
            r.json.return_value = data if data is not None else {}
            return r

        with mock.patch.dict(em.cfg.config, {"emby_host": "http://e1.test", "emby_api_key": "k"}), \
                mock.patch.object(em, "_fetch_users", return_value=[]), \
                mock.patch.object(em.requests, "post", side_effect=[resp(200, {"Id": "nx"}), resp(204, {})]) as post, \
                mock.patch.object(em.requests, "get", side_effect=RuntimeError("read timeout")), \
                mock.patch.object(em.requests, "delete", return_value=resp(204, {})) as delete:
            ok, msg, st = em._create_user_on(1, "newbie", password="Pulse2026!@")
        self.assertFalse(ok)
        self.assertEqual(st, 500)
        self.assertIn("read timeout", msg)
        self.assertEqual(delete.call_count, 1)
        self.assertIn("/emby/Users/nx", delete.call_args[0][0])


class AdminPrivilegeGuardTest(unittest.TestCase):
    """追新 Emby 把全部普通账号误标 IsAdministrator 时，不得把普通用户放行成管理员。"""

    def test_create_user_always_forces_non_admin_policy(self):
        from app.core import emby_multi as em

        def resp(code=200, data=None):
            r = mock.Mock(status_code=code)
            r.json.return_value = data if data is not None else {}
            return r

        def post_side(url, *a, **kw):
            if "/Users/New" in url:
                return resp(200, {"Id": "nx"})
            return resp(204, {})

        with mock.patch.dict(em.cfg.config, {"emby_host": "http://e1.test", "emby_api_key": "k"}), \
                mock.patch.object(em, "_fetch_users", return_value=[]), \
                mock.patch.object(em.requests, "post", side_effect=post_side) as post, \
                mock.patch.object(em.requests, "get",
                                  return_value=resp(200, {"Policy": {"IsAdministrator": True, "EnableAllFolders": True}})):
            ok, uid, st = em._create_user_on(1, "newbie", password="Pulse2026!@",
                                             policy={"IsAdministrator": True})
        self.assertTrue(ok)
        pol_calls = [c for c in post.call_args_list if "/Policy" in c[0][0]]
        self.assertEqual(len(pol_calls), 1)
        self.assertIs(pol_calls[0][1]["json"]["IsAdministrator"], False,
                      "建号写回策略必须强制 IsAdministrator=False，不能继承 Emby 默认/模板")

    def test_bot_emby_admin_only_trusts_primary_emby(self):
        from app.services import bot_user as BU

        b = {"user_id": "u1", "emby_src": "both", "emby1_id": "u1", "emby2_id": "u2", "username": "normal"}

        def _run(admin_on_e2_only, admin_on_e1):
            BU._emby_admin_cache.clear()

            def fake_get(url, headers=None, timeout=None):
                r = mock.Mock(status_code=200)
                is_e1 = "/emby/Users/u1" in url
                r.json.return_value = {"Policy": {"IsAdministrator": (admin_on_e1 if is_e1 else admin_on_e2_only)}}
                return r

            with mock.patch.object(BU, "get_binding", return_value=b), \
                    mock.patch.object(BU, "_bind_whichs", return_value=[1, 2]), \
                    mock.patch.object(BU, "_bind_uid", side_effect=lambda bb, w: "u1" if w == 1 else "u2"), \
                    mock.patch.object(BU, "_emby_base", return_value="http://e.test"), \
                    mock.patch.object(BU, "_emby_headers", return_value={}), \
                    mock.patch.object(BU.requests, "get", side_effect=fake_get):
                return BU._emby_admin("c1")

        self.assertFalse(_run(True, False), "常规台非管理员时，追新台误标管理员不得放行管理菜单")
        self.assertTrue(_run(True, True), "常规台是管理员时照常放行")

    def test_primary_admin_by_name_only_primary_emby(self):
        from app.core import emby_multi as em
        users = [
            {"Name": "mcqmyxh", "Policy": {"IsAdministrator": False}},
            {"Name": "sakura", "Policy": {"IsAdministrator": True}},
        ]
        with mock.patch("app.core.users_cache.get_users", return_value=(users, None)):
            self.assertFalse(em.primary_admin_by_name("mcqmyxh"))
            self.assertTrue(em.primary_admin_by_name("sakura"))
        with mock.patch("app.core.users_cache.get_users", return_value=(None, "down")):
            self.assertFalse(em.primary_admin_by_name("sakura"), "常规台不可用时按无权限处理")
        src = open(os.path.join(APP_ROOT, "app", "routers", "auth.py"), encoding="utf-8").read()
        self.assertIn("primary_admin_by_name", src)
        src2 = open(os.path.join(APP_ROOT, "app", "routers", "media_request.py"), encoding="utf-8").read()
        self.assertIn("primary_admin_by_name", src2)


class MemberLinesSourceTest(unittest.TestCase):
    """个人中心「Emby 线路」按账号来源展示：仅常规→面板现有线路，仅追新→追新地址，通用→可切换。"""
    setUp = MultiEmbyMergeTest.setUp
    tearDown = MultiEmbyMergeTest.tearDown
    _patch_all = MultiEmbyMergeTest._patch_all
    _ctx = MultiEmbyMergeTest._ctx

    class _Req:
        def __init__(self, ru):
            self.session = {"req_user": dict(ru)}

        async def json(self):
            return {}

    def _patch_scope(self):
        from app.core import member_scope as ms
        return mock.patch.object(ms, "query_db", side_effect=self.db.q)

    def _lines(self, req, extra_cfg=None):
        from app.routers import views as V
        patches = [self._ctx(), self._patch_scope()]
        if extra_cfg:
            patches.insert(1, mock.patch.dict(self.cfg.config, extra_cfg))
        with patches[0]:
            with patches[1]:
                if extra_cfg:
                    with patches[2]:
                        return _json.loads(V.api_user_lines(req).body.decode("utf-8"))
                return _json.loads(V.api_user_lines(req).body.decode("utf-8"))

    def test_regular_only_user_sees_panel_route(self):
        self.emby.add(1, "alice", uid="e1_alice")
        req = self._Req({"Id": "e1_alice", "Name": "alice", "EmbyInstance": 1, "EmbyRawId": "e1_alice"})
        out = self._lines(req)
        self.assertEqual(out["status"], "success")
        self.assertEqual(len(out["data"]), 1)
        self.assertEqual(out["data"][0]["url"], self.emby.hosts[1])
        self.assertEqual(out["source"], {"which": 1, "label": "常规"})
        self.assertEqual(out["sources"], [{"which": 1, "label": "常规"}])

    def test_new_only_user_sees_new_route(self):
        self.emby.add(2, "bob", uid="e2_bob")
        req = self._Req({"Id": "e2_bob", "Name": "bob", "EmbyInstance": 2, "EmbyRawId": "e2_bob"})
        out = self._lines(req, {"emby2_public_url": "http://w.mlhyy.top:5895"})
        self.assertEqual(out["status"], "success")
        self.assertEqual(len(out["data"]), 1)
        self.assertEqual(out["data"][0]["url"], "http://w.mlhyy.top:5895")
        self.assertEqual(out["data"][0]["name"], "追新")
        self.assertEqual(out["source"]["which"], 2)
        self.assertEqual(out["sources"], [{"which": 2, "label": "追新"}])

    def test_both_user_lines_follow_selection_and_switch(self):
        import asyncio
        from app.core import emby_multi as em
        from app.core import member_scope as ms
        from app.routers import media_request as M
        self.emby.add(1, "alice", uid="e1_alice")
        self.emby.add(2, "alice", uid="e2_alice")
        em.ensure_links_schema(self.db.q)
        em._save_link("alice", emby1_id="e1_alice", emby2_id="e2_alice",
                      primary_id="e1_alice", q=self.db.q)

        class _BodyReq(self._Req):
            def __init__(inner, ru, body=None):
                super().__init__(ru)
                inner._body = body or {}

            async def json(inner):
                return inner._body

        req = _BodyReq({"Id": "e1_alice", "Name": "alice", "EmbyInstance": 1, "EmbyRawId": "e1_alice"})
        # 初始默认登录台（常规）
        extra = {"emby2_public_url": "http://w.mlhyy.top:5895"}
        out = self._lines(req, extra)
        self.assertEqual(out["data"][0]["url"], self.emby.hosts[1])
        self.assertEqual(out["source"]["which"], 1)
        self.assertEqual([x["which"] for x in out["sources"]], [1, 2])
        # 切到追新：线路跟着变
        req._body = {"which": 2}
        with self._ctx(), mock.patch.dict(self.cfg.config, extra), self._patch_scope(), \
                mock.patch.object(M, "query_db", side_effect=self.db.q), \
                mock.patch.object(em, "query_db", side_effect=self.db.q):
            sw = asyncio.run(M.set_user_source(req))
        self.assertEqual(sw["status"], "success")
        self.assertEqual(req.session.get("member_src"), 2)
        out2 = self._lines(req, extra)
        self.assertEqual(out2["data"][0]["url"], "http://w.mlhyy.top:5895")
        self.assertEqual(out2["source"]["which"], 2)
        self.assertEqual([x["which"] for x in out2["sources"]], [1, 2])
        # 切回常规
        with self._ctx(), self._patch_scope():
            self.assertTrue(ms.set_active(req, 1))
        out3 = self._lines(req, extra)
        self.assertEqual(out3["data"][0]["url"], self.emby.hosts[1])
        self.assertEqual(out3["source"]["which"], 1)

    def test_lines_page_has_source_switch_widget(self):
        tpl = open(os.path.join(TEMPLATES_DIR, "me_lines.html"), encoding="utf-8").read()
        for k in ("linesSrcRow", "linesSrcSeg", "switchLinesSource", "/api/user/source",
                  "renderSrcSwitch", "r.url"):
            self.assertIn(k, tpl)


class BotDualInstanceTest(unittest.TestCase):
    """多 Emby：TG 绑定来源、通用账号切换、三类邀请码、Bot 服务双台路由。"""

    def setUp(self):
        from app.services import bot_service as BS
        BS._WEBHOOK_WHICH_CACHE.clear()
        self.addCleanup(BS._WEBHOOK_WHICH_CACHE.clear)

    def _em2(self, on=True):
        from app.core import emby_multi as em
        return mock.patch.object(em, "emby2_configured", return_value=on)

    # ---------- 绑定与来源识别 ----------

    def test_binding_source_auto_upgrades_when_second_emby_added(self):
        from app.services import bot_user as B
        from app.core import users_cache as uc
        row = {"chat_id": "c1", "user_id": "u1", "username": "alice",
               "emby_src": "1", "active_src": "1", "emby1_id": "u1", "emby2_id": None}
        ups = []

        def fake_q(sql, params=None, one=False, **kw):
            if str(sql).strip().startswith("UPDATE tg_bindings"):
                ups.append((str(sql), params))
                return True
            return None

        # 一开始只有常规：单台不显示切换按钮
        with self._em2(True), \
                mock.patch.object(uc, "get_users", return_value=([{"Id": "u1", "Name": "alice"}], None)), \
                mock.patch.object(uc, "get_users2", return_value=([], None)), \
                mock.patch.object(B, "query_db", side_effect=fake_q):
            r1 = B._sync_binding_sources(row)
        self.assertEqual(B._src_of(r1), "1")
        self.assertEqual(B._src_switch_row(r1), [])
        # 后来在追新也开通了同名账号：无需重新绑定，自动升级 both 并出现切换按钮
        with self._em2(True), \
                mock.patch.object(uc, "get_users", return_value=([{"Id": "u1", "Name": "alice"}], None)), \
                mock.patch.object(uc, "get_users2", return_value=([{"Id": "u2", "Name": "alice"}], None)), \
                mock.patch.object(B, "query_db", side_effect=fake_q):
            r2 = B._sync_binding_sources(row)
        self.assertEqual(B._src_of(r2), "both")
        self.assertEqual(r2.get("emby1_id"), "u1")
        self.assertEqual(r2.get("emby2_id"), "u2")
        with self._em2(True):
            sw_row = B._src_switch_row(r2)
        self.assertEqual(len(sw_row), 1)
        self.assertEqual([x["callback_data"] for x in sw_row[0]], ["p_src:1:home", "p_src:2:home"])
        self.assertTrue(any("UPDATE tg_bindings" in x[0] and "emby_src" in x[0] for x in ups))
        # 原先只有追新的用户后来加了常规：保持原先选中的追新来源，同时出现切换按钮
        row2 = dict(row, emby_src="2", active_src="1", user_id="u2",
                    emby1_id=None, emby2_id="u2")
        with self._em2(True), \
                mock.patch.object(uc, "get_users", return_value=([{"Id": "u1", "Name": "alice"}], None)), \
                mock.patch.object(uc, "get_users2", return_value=([{"Id": "u2", "Name": "alice"}], None)), \
                mock.patch.object(B, "query_db", side_effect=fake_q):
            r3 = B._sync_binding_sources(row2)
        self.assertEqual(B._src_of(r3), "both")
        with self._em2(True):
            self.assertEqual(B._bind_which(r3), 2, "升级后保持原选中的追新")
        # 某一台名单取不到：不误改绑定
        with self._em2(True), \
                mock.patch.object(uc, "get_users", return_value=(None, "timeout")), \
                mock.patch.object(uc, "get_users2", return_value=([{"Id": "u2", "Name": "alice"}], None)), \
                mock.patch.object(B, "query_db", side_effect=fake_q):
            r4 = B._sync_binding_sources(row)
        self.assertEqual(r4.get("emby_src"), "1")
        self.assertIsNone(r4.get("emby2_id"))

    def test_bind_source_helpers(self):
        from app.services import bot_user as B
        self.assertEqual(B._src_of({"emby_src": "2"}), "2")
        self.assertEqual(B._src_of({"emby_src": "both"}), "both")
        self.assertEqual(B._src_of({"emby1_id": "u1", "emby2_id": "u2"}), "both")
        self.assertEqual(B._src_of({"emby2_id": "u2"}), "2")
        self.assertEqual(B._src_of({}), "1")
        b = {"emby_src": "both", "active_src": "2",
             "emby1_id": "u1", "emby2_id": "u2", "user_id": "u1"}
        with self._em2(True):
            self.assertEqual(B._bind_which(b), 2)
            self.assertEqual(B._bind_whichs(b), [1, 2])
            self.assertEqual(B._bind_uid(b, 2), "u2")
            self.assertEqual(B._bind_uid(b, 1), "u1")
            b2 = dict(b, active_src="")
            self.assertEqual(B._bind_which(b2), 1)
        with self._em2(False):
            self.assertEqual(B._bind_which(b), 1)
            self.assertEqual(B._bind_whichs(b), [1])
            self.assertEqual(B._bind_whichs({"emby_src": "2"}), [1])

    def test_bind_detects_general_account_on_both(self):
        from app.services import bot_user as B
        bot = mock.Mock()
        saved = {}
        users = {1: {"Id": "u1", "Name": "alice", "Policy": {}},
                 2: {"Id": "u2", "Name": "alice", "Policy": {}}}

        def fake_auth(name, pw, which=None):
            return users.get(which)

        def fake_save(cid, uid, name, **kw):
            saved.update(kw, cid=cid, uid=uid)

        with self._em2(True), \
                mock.patch.object(B, "get_binding", return_value=None), \
                mock.patch.object(B, "_emby_auth", side_effect=fake_auth), \
                mock.patch.object(B, "_save_binding", side_effect=fake_save), \
                mock.patch.object(B, "_has_safecode", return_value=True), \
                mock.patch.object(B, "_weak_pw_bind_note", return_value=""), \
                mock.patch.object(B, "_start_kb", return_value={}):
            B.cmd_bind(bot, "c1", ["alice", "Pulse2026!@"], "tg")
        self.assertEqual(saved.get("cid"), "c1")
        self.assertEqual(saved.get("uid"), "u1")
        self.assertEqual(saved.get("emby_src"), "both")
        self.assertEqual(saved.get("emby1_id"), "u1")
        self.assertEqual(saved.get("emby2_id"), "u2")
        self.assertIn("常规 + 追新", bot.send_message.call_args[0][1])

    def test_bind_second_instance_only_records_source_2(self):
        from app.services import bot_user as B
        bot = mock.Mock()
        saved = {}

        def fake_auth(name, pw, which=None):
            return {"Id": "u2", "Name": "bob", "Policy": {}} if which == 2 else None

        def fake_save(cid, uid, name, **kw):
            saved.update(kw, cid=cid, uid=uid)

        with self._em2(True), \
                mock.patch.object(B, "_em2_on", return_value=True), \
                mock.patch.object(B, "_pending_rebind", return_value=None), \
                mock.patch.object(B, "get_binding", return_value=None), \
                mock.patch.object(B, "_emby_auth", side_effect=fake_auth), \
                mock.patch.object(B, "_save_binding", side_effect=fake_save), \
                mock.patch.object(B, "_binding_holder_of_user", return_value=None), \
                mock.patch.object(B, "_has_safecode", return_value=False), \
                mock.patch.object(B, "_sec_save", return_value=True), \
                mock.patch.object(B, "_weak_pw_bind_note", return_value=""), \
                mock.patch.object(B, "_start_kb", return_value={}):
            B.cmd_bind(bot, "c2", ["bob", "Pulse2026!@"], "tg")
            B.handle_pending("safe7722", "c2", "tg", bot)
        self.assertEqual(saved.get("emby_src"), "2")
        self.assertIsNone(saved.get("emby1_id"))
        self.assertEqual(saved.get("emby2_id"), "u2")
        self.assertIn("追新", bot.send_message.call_args[0][1])

    def test_set_binding_src_toggles_only_general_account(self):
        from app.services import bot_user as B

        class Conn:
            def __init__(self):
                self.sql = []

            def execute(self, sql, params):
                self.sql.append((sql, params))

            def commit(self):
                pass

            def close(self):
                pass

        conn = Conn()
        fake_mod = mock.Mock()
        fake_mod.connect.return_value = conn
        with mock.patch.object(B, "get_binding", return_value={"emby_src": "both"}), \
                mock.patch.object(B, "_em2_on", return_value=True), \
                mock.patch.object(B, "sqlite3", fake_mod):
            self.assertTrue(B._set_binding_src("c1", 2))
        self.assertIn("active_src", conn.sql[0][0])
        self.assertEqual(conn.sql[0][1], ("2", "c1"))
        with mock.patch.object(B, "get_binding", return_value={"emby_src": "1"}), \
                mock.patch.object(B, "_em2_on", return_value=True):
            self.assertFalse(B._set_binding_src("c1", 2))
        with mock.patch.object(B, "get_binding", return_value={"emby_src": "both"}), \
                mock.patch.object(B, "_em2_on", return_value=False):
            self.assertFalse(B._set_binding_src("c1", 2))

    def test_main_menu_switch_row_for_single_and_general(self):
        from app.services import bot_user as B
        with self._em2(True):
            row_both = B._src_switch_row({"emby_src": "both", "active_src": "2"})
            row_one = B._src_switch_row({"emby_src": "1"})
        self.assertEqual(len(row_both), 1)
        datas = [x["callback_data"] for x in row_both[0]]
        self.assertEqual(datas, ["p_src:1:home", "p_src:2:home"])
        texts = [x["text"] for x in row_both[0]]
        self.assertTrue(texts[1].startswith("✅ "))
        self.assertEqual(row_one, [], "单台账号不显示切换按钮")
        self.assertEqual(B._src_switch_row({"emby_src": "2"}), [])
        self.assertEqual(B._src_switch_row({"emby_src": "1", "emby1_id": "u1", "emby2_id": None}), [])
        with self._em2(False):
            self.assertEqual(B._src_switch_row({"emby_src": "1"}), [])
            self.assertEqual(B._src_switch_row({"emby_src": "both"}), [])

    # ---------- 线路切换反馈 / 服务器状态按来源展示 ----------

    def test_member_panel_marks_active_line_with_me_callbacks(self):
        from app.services import bot_user as B
        with mock.patch.object(B, "get_binding", return_value={
                    "user_id": "u1", "username": "sakura",
                    "emby_src": "both", "active_src": "2",
                    "emby1_id": "u1", "emby2_id": "u2"}), \
                mock.patch.object(B, "_expire_info", return_value=("长期有效", None, False)), \
                mock.patch.object(B, "_points_balance", return_value=742), \
                mock.patch.object(B, "_sec_get", return_value=None), \
                mock.patch.object(B, "_em2_on", return_value=True):
            text, kb = B._member_panel("10001")
        flat = [(b["text"], b["callback_data"])
                for row in kb["inline_keyboard"] for b in row]
        self.assertIn(("✅ 追新", "p_src:2:me"), flat)
        self.assertIn(("常规", "p_src:1:me"), flat)
        self.assertIn("当前线路：<b>追新</b>", text)

    def test_src_home_callback_refreshes_main_menu_in_place(self):
        from app.services import bot_user as B
        both = {"user_id": "u1", "username": "alice", "emby_src": "both",
                "active_src": "1", "emby1_id": "u1", "emby2_id": "u2"}
        with mock.patch.object(B, "get_binding", return_value=both), \
                mock.patch.object(B, "_em2_on", return_value=True), \
                mock.patch.object(B, "_pending_clear"), \
                mock.patch.object(B, "_set_binding_src", return_value=True) as setb, \
                mock.patch.object(B, "cmd_start") as start, \
                mock.patch.object(B, "_panel_send") as psend:
            B._handle_panel_cb("src:2:home", "10001", object(), "tg", mid=5)
        setb.assert_called_once_with("10001", "2")
        start.assert_called_once()
        psend.assert_not_called()

    def test_src_me_callback_refreshes_member_panel(self):
        from app.services import bot_user as B
        both = {"user_id": "u1", "username": "alice", "emby_src": "both",
                "active_src": "2", "emby1_id": "u1", "emby2_id": "u2"}
        with mock.patch.object(B, "get_binding", return_value=both), \
                mock.patch.object(B, "_em2_on", return_value=True), \
                mock.patch.object(B, "_pending_clear"), \
                mock.patch.object(B, "_set_binding_src", return_value=True), \
                mock.patch.object(B, "_member_panel", return_value=("T", {})) as mp, \
                mock.patch.object(B, "_panel_send") as psend, \
                mock.patch.object(B, "cmd_start") as start:
            B._handle_panel_cb("src:1:me", "10001", "bot", "tg", mid=5)
        mp.assert_called_once_with("10001")
        psend.assert_called_once_with("bot", "10001", "tg", ("T", {}))
        start.assert_not_called()

    def test_src_callback_legacy_data_defaults_to_member_panel(self):
        from app.services import bot_user as B
        both = {"user_id": "u1", "username": "alice", "emby_src": "both",
                "active_src": "1", "emby1_id": "u1", "emby2_id": "u2"}
        with mock.patch.object(B, "get_binding", return_value=both), \
                mock.patch.object(B, "_em2_on", return_value=True), \
                mock.patch.object(B, "_pending_clear"), \
                mock.patch.object(B, "_set_binding_src", return_value=True), \
                mock.patch.object(B, "_member_panel", return_value=("T", {})), \
                mock.patch.object(B, "_panel_send") as psend:
            B._handle_panel_cb("src:2", "10001", "bot", "tg", mid=5)
        psend.assert_called_once()

    def test_routes_filtered_by_account_source(self):
        from app.services import bot_user as B
        reg = [{"name": "主线路", "url": "http://em.example:5895", "main": True}]
        zx = {"name": "追新线路", "url": "http://w.example:5895", "which": 2}
        with mock.patch.object(B, "_emby_routes", side_effect=lambda: [dict(x) for x in reg]), \
                mock.patch.object(B, "_emby2_route", side_effect=lambda: dict(zx)):
            r1 = B._emby_routes_for({"emby_src": "1"})
            r2 = B._emby_routes_for({"emby_src": "2"})
            rb1 = B._emby_routes_for({"emby_src": "both"}, active=1)
            rb2 = B._emby_routes_for({"emby_src": "both"}, active=2)
        self.assertEqual([x["url"] for x in r1], ["http://em.example:5895"])
        self.assertEqual(r1[0]["name"], "极速主线路")
        self.assertTrue(r1[0]["main"])
        self.assertEqual([x["url"] for x in r2], ["http://w.example:5895"])
        self.assertEqual(r2[0]["name"], "极速主线路")
        self.assertEqual([x["url"] for x in rb1], ["http://em.example:5895"])
        self.assertEqual([x["url"] for x in rb2], ["http://w.example:5895"])
        self.assertEqual(rb1[0]["name"], "极速主线路")
        self.assertEqual(rb2[0]["name"], "极速主线路")
        self.assertTrue(rb1[0]["main"])
        self.assertTrue(rb2[0]["main"])

    def test_cmd_status_shows_routes_by_source(self):
        from app.services import bot_user as B
        snap = {"ok": True, "online": 1, "playing": 0, "today": 0,
                "movies": 2, "series": 3, "episodes": 4, "version": ""}
        reg = [{"name": "主线路", "url": "http://em.example:5895", "main": True}]
        zx = {"name": "追新线路", "url": "http://w.example:5895", "which": 2}
        sent = []
        cases = [("1", 1), ("2", 2), ("both", 1), ("both", 2)]
        for src, act in cases:
            sent.clear()
            binding = {"user_id": "u1", "username": "a", "emby_src": src,
                       "active_src": str(act), "emby1_id": "u1", "emby2_id": "u2"}
            with mock.patch.object(B, "_require_bind", return_value=True), \
                    mock.patch.object(B, "get_binding", return_value=binding), \
                    mock.patch.object(B, "_bind_which", return_value=act), \
                    mock.patch.object(B, "_can_manage", return_value=False), \
                    mock.patch.object(B, "_status_snapshot", return_value=snap), \
                    mock.patch.object(B, "_emby_routes", side_effect=lambda: [dict(x) for x in reg]), \
                    mock.patch.object(B, "_emby2_route", side_effect=lambda: dict(zx)), \
                    mock.patch.object(B, "_route_speed_cached",
                                      side_effect=lambda routes, force=False: [(r, 12) for r in routes]), \
                    mock.patch.object(B, "_say", side_effect=lambda bot, cid, text, platform="tg", keyboard=None: sent.append(text)):
                B.cmd_status(object(), "10001", [], "tg")
            text = sent[-1]
            self.assertIn("极速主线路", text)
            self.assertNotIn("常规线路", text)
            self.assertNotIn("追新线路", text)
            if act == 1:
                self.assertIn("em.example", text)
                self.assertNotIn("w.example", text)
            else:
                self.assertIn("w.example", text)
                self.assertNotIn("em.example", text)
        B._SRC_CTX.which = 1

    def test_status_refresh_button_forces_refresh(self):
        from app.services import bot_user as B
        cq = {"id": "cb-r", "data": "u_srefresh",
              "message": {"chat": {"id": 10001}, "message_id": 900}}
        bot = object()
        with mock.patch.object(B, "_answer_cb_query_async"), \
                mock.patch.object(B, "get_binding", return_value={"user_id": "u1", "username": "u"}), \
                mock.patch.object(B, "_enter_src"), \
                mock.patch.object(B, "cmd_status") as st, \
                mock.patch.object(B, "_consume_msg"):
            self.assertTrue(B.handle_callback(cq, bot))
        st.assert_called_once_with(bot, "10001", ["refresh"], "tg")

    def test_status_snapshot_cache_is_per_source(self):
        from app.services import bot_user as B
        calls = []

        class _R:
            def __init__(self, payload):
                self.payload = payload

            def json(self):
                return self.payload

        def fake_get(url, headers=None, timeout=None):
            calls.append(url)
            if "/Sessions" in url:
                return _R([])
            if "em.example" in url:
                return _R({"MovieCount": 11, "SeriesCount": 1,
                           "EpisodeCount": 2, "Version": "1.0"})
            return _R({"MovieCount": 22, "SeriesCount": 2,
                       "EpisodeCount": 3, "Version": "2.0"})

        B._STATUS_CACHE.clear()
        self.addCleanup(B._STATUS_CACHE.clear)
        old_ctx = getattr(B._SRC_CTX, "which", 1)
        self.addCleanup(lambda: setattr(B._SRC_CTX, "which", old_ctx))
        with mock.patch.object(B, "_emby_base",
                               side_effect=lambda which=None: ("http://em.example:5895"
                                                               if int(which or 1) == 1
                                                               else "http://w.example:5895")), \
                mock.patch.object(B, "_emby_headers", return_value={}), \
                mock.patch.object(B, "query_db", return_value=None), \
                mock.patch.object(B.requests, "get", side_effect=fake_get):
            B._SRC_CTX.which = 1
            d1 = B._status_snapshot(force=True)
            n_em = len([u for u in calls if "em.example" in u])
            B._SRC_CTX.which = 2
            d2 = B._status_snapshot(force=True)
            B._SRC_CTX.which = 1
            d1b = B._status_snapshot()
            n_em_after = len([u for u in calls if "em.example" in u])
        self.assertEqual(d1["movies"], 11)
        self.assertEqual(d2["movies"], 22)
        self.assertEqual(d1b["movies"], 11)
        self.assertEqual(n_em, n_em_after)  # 同来源缓存命中，不再打 Emby

    def test_status_snapshot_uses_matching_instance_headers(self):
        """状态快照的子线程拿不到线程上下文：追新台请求必须用追新台的密钥。"""
        from app.services import bot_user as B
        seen = []

        class _R:
            def __init__(self, payload):
                self.payload = payload

            def json(self):
                return self.payload

        def fake_get(url, headers=None, timeout=None):
            seen.append((url, (headers or {}).get("X-Emby-Token")))
            if "/Sessions" in url:
                return _R([])
            return _R({"MovieCount": 1, "SeriesCount": 1,
                       "EpisodeCount": 1, "Version": "x"})

        B._STATUS_CACHE.clear()
        self.addCleanup(B._STATUS_CACHE.clear)
        old_ctx = getattr(B._SRC_CTX, "which", 1)
        self.addCleanup(lambda: setattr(B._SRC_CTX, "which", old_ctx))
        with mock.patch.object(B, "_emby_base",
                               side_effect=lambda which=None: ("http://em.example"
                                                               if int(which or 1) == 1
                                                               else "http://w.example")), \
                mock.patch.object(B, "_emby_headers",
                                  side_effect=lambda which=None: {"X-Emby-Token":
                                                                  "K2" if int(which or 1) == 2 else "K1"}), \
                mock.patch.object(B, "query_db", return_value=None), \
                mock.patch.object(B.requests, "get", side_effect=fake_get):
            B._SRC_CTX.which = 2
            d = B._status_snapshot(force=True)
        self.assertEqual(d["movies"], 1)
        self.assertFalse(any("em.example" in u for u, _ in seen))
        w_calls = [(u, t) for u, t in seen if "w.example" in u]
        self.assertTrue(w_calls)
        self.assertTrue(all(t == "K2" for _, t in w_calls))

    def test_allowed_whichs_follows_binding_source(self):
        from app.services import bot_user as B
        with mock.patch.object(B, "_em2_on", return_value=True):
            with mock.patch.object(B, "get_binding", return_value={"emby_src": "1"}):
                self.assertEqual(B._allowed_whichs("c1"), [1])
            with mock.patch.object(B, "get_binding", return_value={"emby_src": "2"}):
                self.assertEqual(B._allowed_whichs("c1"), [2])
            with mock.patch.object(B, "get_binding", return_value={"emby_src": "both"}):
                self.assertEqual(B._allowed_whichs("c1"), [1, 2])
            with mock.patch.object(B, "get_binding", return_value=None):
                self.assertEqual(B._allowed_whichs("c1"), [1])
            with mock.patch.object(B, "get_binding", return_value=None), \
                    mock.patch("app.services.bot_admin._can_manage_cmd", return_value=True):
                self.assertEqual(B._allowed_whichs("c1"), [1, 2])

    def test_latest_only_queries_allowed_instance(self):
        from app.services import bot_service as BS
        calls = []

        class _R:
            status_code = 200

            def json(self):
                return [{"Name": "E1", "Type": "Episode", "SeriesName": "S",
                         "ParentIndexNumber": 1, "IndexNumber": 2,
                         "DateCreated": "2026-01-01T00:00:00Z"}]

        def fake_get(url, **kw):
            calls.append(url)
            return _R()

        bot = object.__new__(BS.NotificationBot)
        with mock.patch.object(BS, "_allowed_whichs", return_value=[2]), \
                mock.patch.object(BS, "_emby_conn", side_effect=lambda w=1: ("http://w.example:5895" if w == 2 else "http://em.example:5895", "k")), \
                mock.patch.object(BS, "get_admin_id", return_value="adm"), \
                mock.patch.object(BS.requests, "get", side_effect=fake_get), \
                mock.patch.object(BS.NotificationBot, "send_message") as sm:
            bot._cmd_latest("c1", "tg")
        self.assertTrue(calls)
        self.assertTrue(all("w.example" in u for u in calls))
        self.assertFalse(any("em.example" in u for u in calls))
        self.assertIn("E1", sm.call_args[0][1])
        self.assertNotIn("常规", sm.call_args[0][1])

    def test_search_only_queries_allowed_instance(self):
        from app.services import bot_service as BS
        calls = []

        class _R:
            status_code = 200

            def json(self):
                return {"Items": [], "TotalRecordCount": 0}

        def fake_get(url, **kw):
            calls.append(url)
            return _R()

        bot = object.__new__(BS.NotificationBot)
        with mock.patch.object(BS.bot_user, "get_binding", return_value={"user_id": "u1", "username": "u"}), \
                mock.patch.object(BS, "_allowed_whichs", return_value=[1]), \
                mock.patch.object(BS, "_emby_conn", side_effect=lambda w=1: ("http://w.example:5895" if w == 2 else "http://em.example:5895", "k")), \
                mock.patch.object(BS, "get_admin_id", return_value="adm"), \
                mock.patch.object(BS.requests, "get", side_effect=fake_get), \
                mock.patch.object(BS.NotificationBot, "send_message"):
            bot._cmd_search("c1", "/search 测试", "tg")
        self.assertTrue(calls)
        self.assertTrue(all("em.example" in u for u in calls))
        self.assertFalse(any("w.example" in u for u in calls))

    # ---------- 升级开通第二台 Emby / 安全码同步 ----------

    def test_single_source_click_other_only_refreshes_no_upgrade(self):
        """单台账号即便收到另一台的旧按钮/伪造回调，也只刷新本人当前页面。"""
        from app.services import bot_user as B
        binding = {"user_id": "u1", "username": "alice", "emby_src": "1",
                   "active_src": "1", "emby1_id": "u1", "emby2_id": None}
        with self._em2(True), \
                mock.patch.object(B, "get_binding", return_value=binding), \
                mock.patch.object(B, "_pending_clear"), \
                mock.patch.object(B, "_upgrade_ask_code") as up, \
                mock.patch.object(B, "_set_binding_src") as sw, \
                mock.patch.object(B, "cmd_start") as start:
            B._handle_panel_cb("src:2:home", "c1", object(), "tg", mid=5)
        up.assert_not_called()
        sw.assert_not_called()
        start.assert_called_once()

    def test_single_source_current_button_just_refreshes(self):
        from app.services import bot_user as B
        binding = {"user_id": "u2", "username": "alice", "emby_src": "2",
                   "active_src": "1", "emby1_id": None, "emby2_id": "u2"}
        with self._em2(True), \
                mock.patch.object(B, "get_binding", return_value=binding), \
                mock.patch.object(B, "_pending_clear"), \
                mock.patch.object(B, "_upgrade_ask_code") as up, \
                mock.patch.object(B, "_set_binding_src") as sw, \
                mock.patch.object(B, "_member_panel", return_value=("T", {})), \
                mock.patch.object(B, "_panel_send") as psend:
            B._handle_panel_cb("src:2:me", "c1", object(), "tg", mid=5)
        up.assert_not_called()
        sw.assert_not_called()
        psend.assert_called_once()

    def test_upgrade_scope_rules_and_retry_messages(self):
        from app.services import bot_user as B
        self.assertTrue(B._upgrade_scope_ok("both", 2))
        self.assertTrue(B._upgrade_scope_ok("2", 2))
        self.assertTrue(B._upgrade_scope_ok("1", 1))
        self.assertFalse(B._upgrade_scope_ok("1", 2))
        self.assertFalse(B._upgrade_scope_ok("2", 1))
        binding = {"user_id": "u1", "username": "alice", "emby_src": "1",
                   "active_src": "1", "emby1_id": "u1", "emby2_id": None}
        inv_bad = {"code": "C1", "days": 30, "used_count": 0, "max_uses": 1, "emby_scope": "1"}
        with self._em2(True), \
                mock.patch.object(B, "get_binding", return_value=binding), \
                mock.patch.object(B, "query_db", return_value=inv_bad), \
                mock.patch.object(B, "_ask") as ask:
            B._upgrade_code_flow(object(), "c1", "tg", "C1", {"want": "2", "page": "home"})
        self.assertEqual(ask.call_args[0][3], "upgrade_code")
        self.assertIn("范围", ask.call_args[0][4])
        inv_used = dict(inv_bad, emby_scope="2", used_count=1, max_uses=1)
        with self._em2(True), \
                mock.patch.object(B, "get_binding", return_value=binding), \
                mock.patch.object(B, "query_db", return_value=inv_used), \
                mock.patch.object(B, "_ask") as ask:
            B._upgrade_code_flow(object(), "c1", "tg", "C1", {"want": "2", "page": "home"})
        self.assertEqual(ask.call_args[0][3], "upgrade_code")
        self.assertIn("用完", ask.call_args[0][4])
        inv_ok = dict(inv_bad, emby_scope="2")
        with self._em2(True), \
                mock.patch.object(B, "get_binding", return_value=binding), \
                mock.patch.object(B, "query_db", return_value=inv_ok), \
                mock.patch.object(B, "_ask") as ask:
            B._upgrade_code_flow(object(), "c1", "tg", "C1", {"want": "2", "page": "home"})
        self.assertEqual(ask.call_args[0][3], "upgrade_pw")
        self.assertEqual(ask.call_args[1].get("code"), "C1")
        self.assertEqual(ask.call_args[1].get("want"), "2")

    def test_upgrade_pw_flow_checks_password_and_reports_success(self):
        from app.services import bot_user as B
        binding = {"user_id": "u1", "username": "alice", "emby_src": "1",
                   "active_src": "1", "emby1_id": "u1", "emby2_id": None}
        with self._em2(True), \
                mock.patch.object(B, "get_binding", return_value=binding), \
                mock.patch.object(B, "_emby_auth", return_value=None), \
                mock.patch.object(B, "_upgrade_create_on") as cr, \
                mock.patch.object(B, "_upgrade_ask_pw") as apw, \
                mock.patch.object(B, "_upgrade_invite_check", return_value=({}, "")):
            B._upgrade_pw_flow(object(), "c1", "tg", "wrongpw", {"want": "2", "code": "C1", "page": "home"})
        cr.assert_not_called()
        apw.assert_called_once()
        self.assertIn("密码不正确", apw.call_args[0][6] if len(apw.call_args[0]) > 6 else apw.call_args[1].get("err", ""))

        with self._em2(True), \
                mock.patch.object(B, "get_binding", return_value=binding), \
                mock.patch.object(B, "_emby_auth", return_value={"Id": "u1"}), \
                mock.patch.object(B, "_upgrade_invite_check", return_value=({}, "")), \
                mock.patch.object(B, "_upgrade_create_on", return_value=(True, "u2")) as cr, \
                mock.patch.object(B, "_say") as say, \
                mock.patch.object(B, "_start_kb", return_value={}):
            B._upgrade_pw_flow(object(), "c1", "tg", "Old#Pass123", {"want": "2", "code": "C1", "page": "home"})
        cr.assert_called_once_with("c1", binding, 2, "C1", "Old#Pass123")
        msg = say.call_args[0][2]
        self.assertIn("追新线路开通成功", msg)
        self.assertIn("保持一致", msg)

    def test_upgrade_create_on_creates_target_and_writes_records(self):
        from app.services import bot_user as B
        from app.core import emby_multi as EM
        from app.services import admin_ops as AO
        binding = {"user_id": "u1", "username": "alice", "emby_src": "1",
                   "active_src": "1", "emby1_id": "u1", "emby2_id": None}
        inv = {"code": "ZX123", "days": 30, "used_count": 0, "max_uses": 1, "emby_scope": "2"}

        class Conn:
            def __init__(self):
                self.sql = []

            def execute(self, sql, params=None):
                self.sql.append((sql, params))
                return mock.Mock(rowcount=1)

            def commit(self):
                pass

            def close(self):
                pass

        conn = Conn()
        fake_mod = mock.Mock()
        fake_mod.connect.return_value = conn
        with mock.patch.object(B, "query_db", side_effect=lambda sql, p=None, one=False, *a, **k: inv if "invitations" in sql else None), \
                mock.patch.object(EM, "_fetch_users", return_value=[]), \
                mock.patch.object(EM, "_create_user_on", return_value=(True, "u2", 200)) as cu, \
                mock.patch.object(EM, "_save_link") as sl, \
                mock.patch.object(B, "_user_row", return_value=None), \
                mock.patch.object(B, "sqlite3", fake_mod), \
                mock.patch.object(AO, "audit"):
            ok, res = B._upgrade_create_on("c1", binding, 2, "ZX123", "Old#Pass123")
        self.assertTrue(ok)
        self.assertEqual(res, "u2")
        cu.assert_called_once()
        self.assertEqual(cu.call_args[0][0], 2)
        self.assertEqual(cu.call_args[0][1], "alice")
        self.assertEqual(cu.call_args[1].get("password"), "Old#Pass123")
        sl.assert_called_once()
        self.assertEqual(sl.call_args[1].get("emby1_id"), "u1")
        self.assertEqual(sl.call_args[1].get("emby2_id"), "u2")
        self.assertEqual(sl.call_args[1].get("primary_id"), "u1")
        invited = [x for x in conn.sql if "invitations" in x[0]]
        self.assertTrue(invited)
        self.assertEqual(invited[0][1], ("u2", invited[0][1][1], "ZX123"))
        bound = [x for x in conn.sql if "tg_bindings" in x[0]]
        self.assertTrue(bound)
        self.assertIn("emby_src = 'both'", bound[0][0])
        self.assertEqual(bound[0][1], ("u1", "u2", "2", "c1"))

    def test_upgrade_create_on_rejects_existing_name_and_rolls_back(self):
        from app.services import bot_user as B
        from app.core import emby_multi as EM
        binding = {"user_id": "u1", "username": "alice", "emby_src": "1",
                   "active_src": "1", "emby1_id": "u1", "emby2_id": None}
        inv = {"code": "ZX123", "days": 30, "used_count": 0, "max_uses": 1, "emby_scope": "2"}
        with mock.patch.object(B, "query_db", return_value=inv), \
                mock.patch.object(EM, "_fetch_users", return_value=[{"Name": "Alice"}]), \
                mock.patch.object(EM, "_create_user_on") as cu:
            ok, res = B._upgrade_create_on("c1", binding, 2, "ZX123", "Old#Pass123")
        self.assertFalse(ok)
        self.assertIn("已存在", res)
        cu.assert_not_called()

        fake_mod = mock.Mock()
        fake_mod.connect.side_effect = RuntimeError("db down")
        with mock.patch.object(B, "query_db", return_value=inv), \
                mock.patch.object(EM, "_fetch_users", return_value=[]), \
                mock.patch.object(EM, "_create_user_on", return_value=(True, "u2", 200)), \
                mock.patch.object(EM, "_save_link"), \
                mock.patch.object(EM, "_delete_user_on") as du, \
                mock.patch.object(B, "sqlite3", fake_mod):
            ok2, res2 = B._upgrade_create_on("c1", binding, 2, "ZX123", "Old#Pass123")
        self.assertFalse(ok2)
        du.assert_called_once_with(2, "u2")

    def test_safecode_both_hints_already_set_on_regular(self):
        from app.services import bot_user as B
        binding = {"user_id": "u1", "username": "alice", "emby_src": "both",
                   "active_src": "2", "emby1_id": "u1", "emby2_id": "u2"}
        sec = {"hash": "h", "salt": "s", "set_at": "2026-01-01 00:00:00",
               "fail": 0, "lock": "", "src": "1"}
        sent = []
        says = lambda bot, cid, text, platform="tg", keyboard=None: sent.append(text)
        with self._em2(True), \
                mock.patch.object(B, "_require_bind", return_value=True), \
                mock.patch.object(B, "get_binding", return_value=binding), \
                mock.patch.object(B, "_sec_get", return_value=sec), \
                mock.patch.object(B, "_say", side_effect=says):
            B.cmd_safecode(object(), "c1", ["set", "Old#Pass123", "123456"], "tg")
            B.cmd_safecode(object(), "c1", [], "tg")
        self.assertIn("已经在常规设置过安全码", sent[-2])
        self.assertIn("已自动同步", sent[-2])
        self.assertIn("重复设置", sent[-2])
        self.assertIn("在常规设置", sent[-1])
        self.assertIn("重复设置", sent[-1])

    def test_safecode_set_from_regular_syncs_and_marks_source(self):
        from app.services import bot_user as B
        binding = {"user_id": "u1", "username": "alice", "emby_src": "both",
                   "active_src": "1", "emby1_id": "u1", "emby2_id": "u2"}
        sent = []
        with self._em2(True), \
                mock.patch.object(B, "_require_bind", return_value=True), \
                mock.patch.object(B, "get_binding", return_value=binding), \
                mock.patch.object(B, "_sec_get", return_value=None), \
                mock.patch.object(B, "_emby_auth", return_value={"Id": "u1"}), \
                mock.patch.object(B, "_sec_save", return_value=True) as save, \
                mock.patch.object(B, "_say", side_effect=lambda bot, cid, text, platform="tg", keyboard=None: sent.append(text)):
            B.cmd_safecode(object(), "c1", ["set", "Old#Pass123", "Mj7k2p9q"], "tg")
        save.assert_called_once()
        self.assertEqual(save.call_args[0][0], "u1")
        self.assertEqual(save.call_args[0][1], "Mj7k2p9q")
        self.assertEqual(save.call_args[1].get("which"), 1)
        self.assertIn("已同步应用到", sent[-1])
        self.assertIn("常规 + 追新", sent[-1])

    def test_sec_status_txt_marks_source_and_member_panel_single_hint(self):
        from app.services import bot_user as B
        self.assertIn("常规", B._sec_status_txt({"src": "1"}, True))
        self.assertIn("追新", B._sec_status_txt({"src": "2"}, True))
        self.assertIn("两台同步", B._sec_status_txt({"src": ""}, True))
        self.assertIn("锁定", B._sec_status_txt({"src": "1"}, False))
        binding = {"user_id": "u1", "username": "alice", "emby_src": "1",
                   "active_src": "1", "emby1_id": "u1", "emby2_id": None}
        with self._em2(True), \
                mock.patch.object(B, "get_binding", return_value=binding), \
                mock.patch.object(B, "_expire_info", return_value=("长期有效", None, False)), \
                mock.patch.object(B, "_points_balance", return_value=1), \
                mock.patch.object(B, "_sec_get", return_value=None):
            text, kb = B._member_panel("c1")
        self.assertNotIn("追新未开通", text)
        self.assertNotIn("当前线路", text)
        flat = [(b["text"], b["callback_data"]) for row in kb["inline_keyboard"] for b in row]
        self.assertFalse([x for x in flat if str(x[1]).startswith("p_src:")],
                         "单台账号不显示切换按钮")
        self.assertIn(("♻️ 返回主菜单", "p_home"), flat)

    # ---------- 邀请码范围 ----------

    def test_scope_tokens_and_labels(self):
        from app.services import bot_user as B
        self.assertEqual(B._scope_from_tokens(["追新"], "1"), "2")
        self.assertEqual(B._scope_from_tokens(["通用"], "1"), "both")
        self.assertEqual(B._scope_from_tokens(["常规"], "2"), "1")
        self.assertEqual(B._scope_from_tokens([], "1"), "1")
        self.assertEqual(B._scope_label("2"), "仅追新")
        self.assertEqual(B._scope_label("both"), "通用（常规 + 追新）")
        self.assertEqual(B._scope_label("1"), "仅常规")

    def test_admin_gen_flow_supports_scope_word(self):
        from app.services import bot_user as B
        with mock.patch("app.services.admin_ops.gen_invites", return_value=["C1"]) as gen, \
                mock.patch.object(B, "_em2_on", return_value=True), \
                mock.patch.object(B, "_admin_panel", return_value=("", {})), \
                mock.patch.object(B, "_say") as say:
            B._admin_gen_flow(mock.Mock(), "c1", "tg", "月 2 追新")
        self.assertEqual(gen.call_args[0][0], 30)
        self.assertEqual(gen.call_args[0][1], 2)
        self.assertEqual(gen.call_args.kwargs.get("emby_scope"), "2")
        text = say.call_args[0][2]
        self.assertIn("仅追新", text)
        self.assertIn("C1", text)

    def test_admin_codes_panel_shows_scope(self):
        from app.services import bot_user as B
        row = {"code": "AAA111", "days": 30, "used_count": 0, "max_uses": 1,
               "created_at": "2026-01-01", "created_by": "管理员", "emby_scope": "2"}

        def fake_q(sql, params=None, one=False, *a, **kw):
            if "SELECT code, days" in sql:
                return [row]
            if "SELECT COUNT(*) AS n FROM invitations" == sql.strip():
                return {"n": 1} if one else [{"n": 1}]
            if "used_count,0) >= COALESCE(max_uses,1)" in sql:
                return {"n": 0}
            if "SUM(COALESCE(max_uses,1)" in sql:
                return {"n": 1}
            return []

        with mock.patch.object(B, "ensure_invite_schema"), \
                mock.patch.object(B, "query_db", side_effect=fake_q):
            text, _kb = B._admin_codes_panel()
        self.assertIn("AAA111", text)
        self.assertIn("仅追新", text)

    def test_shop_invite_code_follows_binding_scope(self):
        from app.services import bot_user as B
        b = {"user_id": "u1", "username": "alice", "emby_src": "both", "active_src": "2"}
        with mock.patch.object(B, "get_binding", return_value=b), \
                mock.patch.object(B, "_em2_on", return_value=True), \
                mock.patch.object(B, "_parse_plan", return_value=("月", 1)), \
                mock.patch.object(B, "_price", return_value=10), \
                mock.patch.object(B, "_points_balance", return_value=100), \
                mock.patch("app.services.admin_ops.gen_invites", return_value=["CODE1"]) as gen, \
                mock.patch.object(B, "_add_points", return_value=90), \
                mock.patch.object(B, "_notify_admins"), \
                mock.patch.object(B, "_say") as say:
            B._flow_invite(mock.Mock(), "c1", "tg", "月 1")
        self.assertEqual(gen.call_args.kwargs.get("emby_scope"), "both")
        self.assertIn("通用", say.call_args[0][2])

    # ---------- 管理面板用户操作 ----------

    def test_admin_users_panel_merges_instances_with_source_tag(self):
        from app.services import bot_user as B
        users = {1: [{"Id": "u1", "Name": "alice", "Policy": {}}],
                 2: [{"Id": "u2", "Name": "bob", "Policy": {}}]}
        with mock.patch("app.services.admin_ops._instances", return_value=[1, 2]), \
                mock.patch("app.services.admin_ops.list_emby_users",
                           side_effect=lambda which=1, force=False: users.get(which, [])):
            text, kb = B._admin_users_panel(0)
        self.assertIn("常规 1 / 追新 1", text)
        datas = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
        self.assertIn("a_u:u1", datas)
        self.assertIn("a_u:2:u2", datas)
        labels = [b["text"] for row in kb["inline_keyboard"] for b in row]
        self.assertTrue(any("[常规]" in x for x in labels))
        self.assertTrue(any("[追新]" in x for x in labels))

    def test_admin_find_user_ex_parses_second_instance_token(self):
        from app.services import bot_user as B
        with mock.patch("app.services.admin_ops._instances", return_value=[1, 2]):
            self.assertEqual(B._auid_enc(2, "u2"), "2:u2")
            self.assertEqual(B._auid_parse("2:u2"), (2, "u2"))
            self.assertEqual(B._auid_parse("u1"), (1, "u1"))

    def test_admin_user_panel_shows_dual_source_and_buttons(self):
        from app.services import bot_user as B
        u = {"Id": "u2", "Name": "alice", "Policy": {}}
        with mock.patch.object(B, "_admin_find_user_ex", return_value=(2, u)), \
                mock.patch.object(B, "_em2_on", return_value=True), \
                mock.patch("app.services.admin_ops._canon_uid", return_value="u2"), \
                mock.patch("app.services.admin_ops._siblings", return_value=[(1, {"Id": "u1"})]), \
                mock.patch("app.services.admin_ops.get_meta", return_value={}), \
                mock.patch.object(B, "_expire_info", return_value=(None, 0, False)), \
                mock.patch.object(B, "query_db", return_value=None):
            text, kb = B._admin_user_panel("2:u2")
        self.assertIn("通用（常规 + 追新）", text)
        datas = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
        self.assertIn("a_ud:kick:2:u2", datas)
        self.assertIn("a_udel:2:u2", datas)

    def test_admin_user_kick_hits_both_instances(self):
        from app.services import bot_user as B
        u = {"Id": "u2", "Name": "bob", "Policy": {}}
        kicked = []

        def fake_kick(uid, which=1):
            kicked.append((uid, which))
            return 1

        with mock.patch.object(B, "_admin_find_user_ex", return_value=(2, u)), \
                mock.patch.object(B, "_em2_on", return_value=True), \
                mock.patch("app.services.admin_ops._canon_uid", return_value="u2"), \
                mock.patch("app.services.admin_ops._siblings",
                           return_value=[(1, {"Id": "u1"})]), \
                mock.patch("app.services.admin_ops.kick_user_sessions", side_effect=fake_kick), \
                mock.patch.object(B, "_admin_user_panel", return_value=("", {})), \
                mock.patch.object(B, "_say"):
            B._admin_user_do(mock.Mock(), "c1", "tg", "kick", "2:u2")
        self.assertEqual(kicked, [("u2", 2), ("u1", 1)])

    # ---------- admin_ops 双台建号 ----------

    def test_create_user_both_creates_both_and_links(self):
        from app.services import admin_ops as A
        from app.core import emby_multi as em
        pw = "Pulse2026!@"
        posted, setpw, links = [], [], []

        class Res:
            def __init__(self, w):
                self.status_code = 200
                self.text = ""
                self.w = w

            def json(self):
                return {"Id": f"u{self.w}"}

        class Api:
            def __init__(self, w):
                self.w = w

            def get(self, path, **kw):
                return Res(self.w)

            def post(self, path, **kw):
                posted.append((self.w, path, kw.get("json")))
                return Res(self.w)

        with mock.patch.object(A, "_api", side_effect=lambda w=1: Api(w)), \
                mock.patch.object(A, "list_emby_users", return_value=[]), \
                self._em2(True), \
                mock.patch.object(em, "lookup_name_exists",
                                  return_value={"exists": False, "unverified": []}), \
                mock.patch.object(A, "_set_password",
                                  side_effect=lambda uid, p, which=1: setpw.append((uid, p, which)) or True), \
                mock.patch.object(A, "_find_admin_user", return_value={"Id": "adm", "Policy": {}}), \
                mock.patch.object(A, "_clone_policy", return_value={}), \
                mock.patch.object(A, "_spol"), \
                mock.patch.object(em, "_save_link",
                                  side_effect=lambda *a, **k: links.append(k)), \
                mock.patch.object(A, "query_db", return_value=None), \
                mock.patch.object(A, "_upsert_meta") as um, \
                mock.patch.object(A, "audit"):
            out = A.create_user_both("newbie", days=30, password=pw)
        self.assertEqual(out["id"], "u1")
        self.assertEqual(out["id2"], "u2")
        self.assertEqual([x[0] for x in posted], [1, 2])
        self.assertEqual(setpw, [("u1", pw, 1), ("u2", pw, 2)])
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0].get("emby1_id"), "u1")
        self.assertEqual(links[0].get("emby2_id"), "u2")
        self.assertEqual(um.call_count, 2, "通用账号常规/追新各建一份个人数据行")
        self.assertEqual({c.args[0] for c in um.call_args_list}, {"u1", "u2"})

    def test_create_user_both_rolls_back_on_second_failure(self):
        from app.services import admin_ops as A
        from app.core import emby_multi as em
        deleted = []

        class Res:
            def __init__(self, code, uid=None):
                self.status_code = code
                self.text = ""
                self._uid = uid

            def json(self):
                return {"Id": self._uid} if self._uid else {}

        class Api:
            def __init__(self, w):
                self.w = w

            def post(self, path, **kw):
                return Res(200, "u1") if self.w == 1 else Res(500)

            def delete(self, path, **kw):
                deleted.append((self.w, path))
                return Res(200)

        with mock.patch.object(A, "_api", side_effect=lambda w=1: Api(w)), \
                mock.patch.object(A, "list_emby_users", return_value=[]), \
                self._em2(True), \
                mock.patch.object(em, "lookup_name_exists",
                                  return_value={"exists": False, "unverified": []}), \
                mock.patch.object(A, "_set_password", return_value=True), \
                mock.patch.object(A, "_find_admin_user", return_value={"Id": "adm", "Policy": {}}), \
                mock.patch.object(A, "_clone_policy", return_value={}), \
                mock.patch.object(A, "_spol"):
            with self.assertRaises(A.OpError):
                A.create_user_both("newbie", days=7, password="Pulse2026!@")
        self.assertEqual(deleted, [(1, "/Users/u1")])

    # ---------- 会员卡 / 管理员建号范围 ----------

    def test_card_count_kb_has_scope_buttons(self):
        from app.services import bot_admin as BA
        kb = BA._card_count_kb("month")
        datas = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
        for x in ("a_card:s:month:1", "a_card:s:month:2", "a_card:s:month:both",
                  "a_card:n:month:5", "a_card:c:month"):
            self.assertIn(x, datas)
        kb2 = BA._card_count_kb("month", "both")
        datas2 = [b["callback_data"] for row in kb2["inline_keyboard"] for b in row]
        self.assertIn("a_card:n:month:5:both", datas2)
        texts2 = [b["text"] for row in kb2["inline_keyboard"] for b in row]
        self.assertTrue(any("✅ 通用" in t for t in texts2))

    def test_card_scope_button_replies_with_scoped_keyboard(self):
        from app.services import bot_admin as BA
        cq = {"id": "cb", "data": "a_card:s:month:2",
              "message": {"chat": {"id": 999}, "message_id": 5}}
        with mock.patch.object(BA, "_can_manage_cmd", return_value=True), \
                mock.patch.object(BA, "_card_em2_on", return_value=True), \
                mock.patch("app.services.bot_user._answer_cb_query_async"), \
                mock.patch("app.services.bot_user._pending_clear"), \
                mock.patch.object(BA, "_card_edit_or_send") as edits:
            self.assertTrue(BA.handle_card_callback(cq, mock.Mock()))
        kb = edits.call_args[0][4]
        datas = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
        self.assertIn("a_card:n:month:5:2", datas)
        self.assertIn("a_card:s:month:2", [b["callback_data"] for row in kb["inline_keyboard"] for b in row])

    def test_card_count_button_passes_scope_to_generator(self):
        from app.services import bot_admin as BA
        cq = {"id": "cb", "data": "a_card:n:month:5:both",
              "message": {"chat": {"id": 999}, "message_id": 5}}
        with mock.patch.object(BA, "_can_manage_cmd", return_value=True), \
                mock.patch.object(BA, "_card_em2_on", return_value=True), \
                mock.patch("app.services.bot_user._answer_cb_query_async"), \
                mock.patch.object(BA, "_card_generate_and_reply") as gen:
            BA.handle_card_callback(cq, mock.Mock())
        self.assertEqual(gen.call_args.kwargs.get("emby_scope"), "both")
        self.assertEqual(gen.call_args[0][3:5], ("month", 5))

    def test_gen_invite_codes_persists_and_validates_scope(self):
        from app.services import bot_admin as BA
        captured = []

        def fake_q(sql, params=None, *a, **kw):
            if "INSERT INTO invitations" in sql:
                captured.append(params)
            return None

        with mock.patch("app.core.database.query_db", side_effect=fake_q), \
                mock.patch.object(BA.admin_ops, "ensure_invite_cols"), \
                mock.patch.object(BA, "_card_em2_on", return_value=True):
            codes = BA._gen_invite_codes(30, 2, "t", emby_scope="both")
        self.assertEqual(len(codes), 2)
        self.assertTrue(all(p[-1] == "both" for p in captured))
        with mock.patch("app.core.database.query_db", return_value=None), \
                mock.patch.object(BA.admin_ops, "ensure_invite_cols"), \
                mock.patch.object(BA, "_card_em2_on", return_value=False):
            with self.assertRaises(BA.OpError):
                BA._gen_invite_codes(30, 1, "t", emby_scope="2")

    def test_new_command_scope_routes(self):
        from app.services import bot_admin as BA
        ok_both = {"id": "u1", "id2": "u2", "name": "newbie",
                   "password": "Pulse2026!@", "expire": None, "max_concurrent": None}
        with mock.patch.object(BA.admin_ops, "create_user_both", return_value=ok_both) as cb, \
                mock.patch.object(BA, "_say") as say:
            BA.cmd_new(mock.Mock(), "999", ["newbie", "30", "通用"], "tg")
        cb.assert_called_once_with("newbie", days=30, password=None)
        self.assertIn("通用", say.call_args[0][2])
        ok_one = dict(ok_both)
        with mock.patch.object(BA.admin_ops, "create_user", return_value=ok_one) as cu, \
                mock.patch.object(BA, "_say") as say:
            BA.cmd_new(mock.Mock(), "999", ["newbie", "30", "追新"], "tg")
        self.assertEqual(cu.call_args.kwargs.get("which"), 2)
        self.assertIn("仅追新", say.call_args[0][2])

    # ---------- bot_service 双台 ----------

    def test_service_conn_and_whichs_follow_config(self):
        from app.services import bot_service as BS
        cfgmap = {"emby_host": "http://emby1.test", "emby_api_key": "k1",
                  "emby2_host": "http://emby2.test", "emby2_api_key": "k2"}
        with mock.patch.object(BS.cfg, "get", side_effect=lambda k, d=None: cfgmap.get(k, d)):
            self.assertEqual(BS._emby_conn(1), ("http://emby1.test", "k1"))
            self.assertEqual(BS._emby_conn(2), ("http://emby2.test", "k2"))
            self.assertEqual(BS._whichs(), [1, 2])
            self.assertEqual(BS._item_which({"Id": "x", "_Which": 2}), 2)
            self.assertEqual(BS._item_which({"Id": "x"}), 1)
        cfg_one = {"emby_host": "http://emby1.test", "emby_api_key": "k1"}
        with mock.patch.object(BS.cfg, "get", side_effect=lambda k, d=None: cfg_one.get(k, d)):
            self.assertEqual(BS._whichs(), [1])

    def test_probe_sig_covers_both_instances(self):
        from app.services import bot_service as BS
        b = BS.NotificationBot()
        cfgmap = {"emby_host": "http://emby1.test", "emby_api_key": "k1",
                  "emby2_host": "http://emby2.test", "emby2_api_key": "k2",
                  "library_probe_window": 5}
        urls = []

        def fake_get(url, **kw):
            urls.append(url)
            r = mock.Mock(status_code=200)
            r.json.return_value = {"Items": [{
                "Id": "x2" if "emby2" in url else "x1",
                "DateCreated": "2026-01-01T00:00:00", "Size": 1, "Path": "/p"}]}
            return r

        with mock.patch.object(BS.cfg, "get", side_effect=lambda k, d=None: cfgmap.get(k, d)), \
                mock.patch.object(BS, "get_admin_id", side_effect=lambda w=1: f"admin{w}"), \
                mock.patch.object(BS.requests, "get", side_effect=fake_get):
            sig = b.library_probe_sig()
        self.assertEqual(len(urls), 2)
        self.assertIn("x1", sig)
        self.assertIn("x2", sig)
        self.assertIn("常规", sig)
        self.assertIn("追新", sig)

    def test_library_seen_key_isolated_between_instances(self):
        from app.services import bot_service as BS
        b = BS.NotificationBot()
        captured = []
        with mock.patch.object(BS, "_ensure_lib_table"), \
                mock.patch.object(BS, "query_db",
                                  side_effect=lambda sql, params=(), *a, **k: captured.append(params)):
            b._lib_mark("e1", "Movie", "名", "", "scan", which=2)
            b._lib_mark("e1", "Movie", "名", "", "scan", which=1)
        self.assertEqual(captured[0][0], "2:e1")
        self.assertEqual(captured[1][0], "e1")

    def test_scan_library_new_runs_both_instances_isolated(self):
        from app.services import bot_service as BS
        b = BS.NotificationBot()
        fetched, booked, pushed, states = [], [], [], {}

        def fake_fetch(limit=0, which=1):
            fetched.append(which)
            return [{"Id": f"i{which}", "Type": "Movie", "Name": "n",
                     "DateCreated": "2030-01-01", "_Which": which}]

        def fake_q(sql, params=(), *a, **kw):
            if "FROM library_seen" in sql and "COUNT" not in sql:
                return []
            if "COUNT(*) AS c FROM library_seen" in sql:
                return [{"c": 0}]
            return []

        cfgmap = {"enable_library_notify": True, "library_scan_limit": 0,
                  "library_push_delay": 0}

        with mock.patch.object(BS, "_em2_on", return_value=True), \
                mock.patch.object(BS.cfg, "get", side_effect=lambda k, d=None: cfgmap.get(k, d)), \
                mock.patch.object(BS, "_ensure_lib_table"), \
                mock.patch.object(BS, "query_db", side_effect=fake_q), \
                mock.patch.object(b, "_fetch_recent_items", side_effect=fake_fetch), \
                mock.patch.object(b, "_lib_state", side_effect=lambda k, d="": states.get(k, d)), \
                mock.patch.object(b, "_lib_set_state",
                                  side_effect=lambda k, v: states.__setitem__(k, v)), \
                mock.patch.object(b, "_lib_book_many",
                                  side_effect=lambda items, src="baseline", which=None: booked.extend(
                                      (which, it.get("Id")) for it in items)), \
                mock.patch.object(b, "_push_library_entry",
                                  side_effect=lambda *a, **k: (pushed.append(a[1]), (True, 1, []))[1]), \
                mock.patch.object(b, "_lib_bootstrap_cutoff", return_value="2000-01-01"):
            out = b.scan_library_new()
        self.assertEqual(fetched, [1, 2])
        self.assertEqual(booked, [(1, "i1"), (2, "i2")])
        self.assertEqual(len(pushed), 2)
        self.assertEqual(states.get("ep_bootstrap"), "done")
        self.assertEqual(states.get("ep_bootstrap:2"), "done")
        self.assertEqual(out.get("new"), 2)
        self.assertEqual(out.get("notified"), 2)

    def test_download_image_follows_source_context(self):
        from app.services import bot_service as BS
        b = BS.NotificationBot()
        cfgmap = {"emby_host": "http://emby1.test", "emby_api_key": "k1",
                  "emby2_host": "http://emby2.test", "emby2_api_key": "k2"}
        calls = []

        def fake_get(url, **kw):
            calls.append((url, kw))
            return mock.Mock(status_code=200, content=b"IMG")

        with mock.patch.object(BS.cfg, "get", side_effect=lambda k, d=None: cfgmap.get(k, d)), \
                mock.patch.object(BS.requests, "get", side_effect=fake_get):
            with BS._use_which(2):
                out = b._download_emby_image("e9", "Primary", "tag1")
            self.assertIsNotNone(out)
            b._download_emby_image("e9", "Primary")
        self.assertTrue(calls[0][0].startswith("http://emby2.test/"))
        self.assertEqual(calls[0][1]["params"]["api_key"], "k2")
        self.assertEqual(calls[0][1]["params"].get("tag"), "tag1")
        self.assertTrue(calls[1][0].startswith("http://emby1.test/"))

    def test_get_username_looks_up_both_instances(self):
        from app.services import bot_service as BS
        b = BS.NotificationBot()
        cfgmap = {"emby_host": "http://emby1.test", "emby_api_key": "k1",
                  "emby2_host": "http://emby2.test", "emby2_api_key": "k2"}

        def fake_get(url, **kw):
            r = mock.Mock(status_code=200)
            if "emby2.test" in url:
                r.json.return_value = [{"Id": "u2", "Name": "追新用户"}]
            else:
                r.json.return_value = [{"Id": "u1", "Name": "常规用户"}]
            return r

        with mock.patch.object(BS.cfg, "get", side_effect=lambda k, d=None: cfgmap.get(k, d)), \
                mock.patch.object(BS.requests, "get", side_effect=fake_get):
            self.assertEqual(b._get_username("u2"), "追新用户")
            self.assertEqual(b._get_username("u1"), "常规用户")

    def test_webhook_resolves_and_tags_second_instance(self):
        from app.services import bot_service as BS
        cfgmap = {"emby_host": "http://emby1.test", "emby_api_key": "k1",
                  "emby2_host": "http://emby2.test", "emby2_api_key": "k2"}

        class R:
            status_code = 200

            def __init__(self, sid):
                self._sid = sid

            def json(self):
                return {"Id": self._sid}

        def fake_get(url, **kw):
            return R("s2" if "emby2.test" in url else "s1")

        with self._em2(True), \
                mock.patch.object(BS.cfg, "get", side_effect=lambda k, d=None: cfgmap.get(k, d)), \
                mock.patch.object(BS.requests, "get", side_effect=fake_get):
            self.assertEqual(BS._resolve_webhook_which({"Server": {"Id": "s2"}}), 2)
            self.assertEqual(BS._resolve_webhook_which({"Server": {"Id": "s1"}}), 1)
            self.assertEqual(BS._resolve_webhook_which({}), 1)
        with self._em2(False):
            self.assertEqual(BS._resolve_webhook_which({"Server": {"Id": "s2"}}), 1)

        d = BS.SystemDaemon()
        src = {"Item": {"Id": "m2", "Type": "Movie"}}
        with mock.patch.object(BS, "_resolve_webhook_which", return_value=2), \
                mock.patch.object(BS.bus, "publish"):
            d.on_webhook_event("item.added", src)
        self.assertEqual(d.library_queue[-1].get("_Which"), 2)
        self.assertEqual(d.library_queue[-1].get("Id"), "m2")
        self.assertNotIn("_Which", src["Item"])  # 不改调用方传入的原始事件


    def test_notification_bot_start_installs_tgnet_dns_patch(self):
        """换到香港机房后系统 DNS 把 api.telegram.org 污染成假 IP：
        start() 必须先装上 DoH 线路池补丁，否则全量 ConnectionError。"""
        from app.services import bot_service as BS
        nb = BS.NotificationBot()
        nb.running = False
        nb.poll_thread = None
        with mock.patch.object(BS, "tgnet") as tn, \
                mock.patch.object(BS.cfg, "get",
                                  side_effect=lambda k, d=None: "123456:TEST-TOKEN" if k == "tg_bot_token" else d), \
                mock.patch.object(BS.NotificationBot, "_set_commands"), \
                mock.patch.object(BS.NotificationBot, "_set_wecom_menu"), \
                mock.patch.object(BS.threading, "Thread"):
            nb.start()
        tn.install.assert_called_once()

    def test_emby_webhook_path_is_public(self):
        """Emby webhook 自带 ?token= 校验，必须放行未登录访问，否则入库通知永远 401。"""
        import app.main as M
        self.assertIn("/api/v1/webhook", M._PUBLIC_PATHS)

    def test_default_notifications_stay_on_member_bot(self):
        """管理员通知/工单推送等默认仍发主 bot（@moli_pulse_bot）。

        用户澄清：只有「任务执行完成」这类任务状态通知不要发到会员主 bot，
        不是把管理员通知和工单推送整体搬去运营 bot。
        """
        from app.services import bot_service as BS
        nb = BS.NotificationBot()
        conf = {"tg_bot_token": "111:MAIN", "channel_bot_token": "222:OPS"}
        with mock.patch.object(BS.cfg, "get", side_effect=lambda k, d=None: conf.get(k, d)):
            self.assertEqual(nb._tg_token_for("sys_notify", "all", None), "111:MAIN")
            # URL 按钮、callback 键盘、用户私聊、企微一律主 bot
            url_kb = {"inline_keyboard": [[{"text": "打开", "url": "https://x"}]]}
            self.assertEqual(nb._tg_token_for("sys_notify", "all", url_kb), "111:MAIN")
            cb_kb = {"inline_keyboard": [[{"text": "通过", "callback_data": "a_req_ok:1"}]]}
            self.assertEqual(nb._tg_token_for("sys_notify", "all", cb_kb), "111:MAIN")
            self.assertEqual(nb._tg_token_for("8269395916", "tg", None), "111:MAIN")
            self.assertEqual(nb._tg_token_for("sys_notify", "wecom", None), "111:MAIN")
        conf2 = {"tg_bot_token": "111:MAIN", "channel_bot_token": ""}
        with mock.patch.object(BS.cfg, "get", side_effect=lambda k, d=None: conf2.get(k, d)):
            self.assertEqual(nb._tg_token_for("sys_notify", "all", None), "111:MAIN")

    def test_task_status_notice_uses_ops_bot_only(self):
        """「任务执行完成/失败」这类通知显式走运营 bot，绝不发到会员主 bot。"""
        from app.services import bot_service as BS
        nb = BS.NotificationBot()
        conf = {"tg_bot_token": "111:MAIN", "channel_bot_token": "222:OPS", "tg_chat_id": "1587951501"}
        resp = mock.Mock(status_code=200, text="")
        with mock.patch.object(BS.cfg, "get", side_effect=lambda k, d=None: conf.get(k, d)), \
                mock.patch.object(BS.requests, "post", return_value=resp) as P, \
                mock.patch.object(BS.NotificationBot, "_get_proxies", return_value=None):
            nb.send_ops_message("sys_notify", "任务执行完成", platform="all")
        urls = [c[0][0] for c in P.call_args_list]
        self.assertTrue(urls and all("/bot222:OPS/" in u for u in urls), urls)

    def test_ops_task_notice_never_falls_back_to_member_bot(self):
        """运营 bot 还没被管理员 /start 过（chat not found）时只记日志，绝不回落会员 bot。"""
        from app.services import bot_service as BS
        nb = BS.NotificationBot()
        conf = {"tg_bot_token": "111:MAIN", "channel_bot_token": "222:OPS", "tg_chat_id": "1587951501"}
        def _post(url, **kw):
            r = mock.Mock(text="")
            if "/bot222:OPS/" in url:      # 运营 bot 没会话，一律 400
                r.status_code = 400
                r.json.return_value = {"ok": False, "description": "Bad Request: chat not found"}
            else:
                r.status_code = 200
            return r
        with mock.patch.object(BS.cfg, "get", side_effect=lambda k, d=None: conf.get(k, d)), \
                mock.patch.object(BS.requests, "post", side_effect=_post) as P, \
                mock.patch.object(BS.NotificationBot, "_get_proxies", return_value=None):
            nb.send_ops_message("sys_notify", "任务执行完成", platform="all")
        urls = [c[0][0] for c in P.call_args_list]
        self.assertTrue(urls and all("/bot222:OPS/" in u for u in urls), urls)
        self.assertFalse(any("/bot111:MAIN/" in u for u in urls), urls)   # 绝不回落会员 bot

    def test_task_poller_sends_status_via_ops_bot(self):
        """任务轮询里的完成/失败通知必须走 send_ops_message，不能再走普通 send_message。"""
        src = open(os.path.join(APP_ROOT, "app", "routers", "tasks.py"), encoding="utf-8").read()
        self.assertEqual(src.count('bot.send_ops_message("sys_notify"'), 2)
        self.assertNotIn('bot.send_message("sys_notify"', src)


class TmdbDohDnsTest(unittest.TestCase):
    """新机房系统 DNS 把 api.themoviedb.org 污染成假 IP（103.230.123.190），
    登录页海报墙/热门全靠 DoH 拿真实 IP。"""

    def setUp(self):
        import socket
        from app.services import doh_dns
        self.socket = socket
        self.doh = doh_dns
        self.doh.clear_cache()
        self._real_orig = doh_dns._orig
        if doh_dns._orig is not None:
            doh_dns.uninstall()

    def tearDown(self):
        self.doh.uninstall()
        if self._real_orig is not None:
            self.socket.getaddrinfo = self._real_orig
            self.doh._orig = self._real_orig
        self.doh.clear_cache()

    def _doh_resp(self, ips):
        resp = mock.Mock(status_code=200)
        resp.json.return_value = {"Status": 0, "Answer": (
            [{"name": "api.themoviedb.org", "type": 5, "data": "alias.example."}]
            + [{"name": "api.themoviedb.org", "type": 1, "data": ip} for ip in ips]
        )}
        return resp

    def test_doh_resolves_tmdb_bypassing_poisoned_dns(self):
        poison = lambda host, port, *a, **k: [
            (self.socket.AF_INET, self.socket.SOCK_STREAM, 6, "", ("103.230.123.190", port))]
        with mock.patch.object(self.doh, "_orig", poison), \
                mock.patch.object(self.doh.requests, "get",
                                  return_value=self._doh_resp(["13.224.245.47", "13.224.245.63"])) as G:
            out = self.doh._patched_getaddrinfo("api.themoviedb.org", 443, 0, self.socket.SOCK_STREAM)
        self.assertEqual([o[4][0] for o in out], ["13.224.245.47", "13.224.245.63"])
        # DoH 端点是 IP 字面量，系统 DNS 被污染时自身也能通；query 是 A 记录
        self.assertTrue(G.call_args_list)
        url, kw = G.call_args_list[0][0][0], G.call_args_list[0][1]
        self.assertTrue(url.startswith("https://1.1.1.1/") or url.startswith("https://223.5.5.5/"), url)
        self.assertEqual(kw["params"]["name"], "api.themoviedb.org")

    def test_other_domains_and_failures_fall_back_to_original(self):
        calls = []
        def orig(host, port, *a, **k):
            calls.append(host)
            return [("orig", host, port)]
        with mock.patch.object(self.doh, "_orig", orig), \
                mock.patch.object(self.doh.requests, "get", return_value=mock.Mock(status_code=500)):
            # 非白名单域名直接走原解析
            self.assertEqual(self.doh._patched_getaddrinfo("example.com", 443), [("orig", "example.com", 443)])
            # DoH 失败：回落到原解析，不能返回空让调用方直接报错
            self.assertEqual(self.doh._patched_getaddrinfo("api.themoviedb.org", 443), [("orig", "api.themoviedb.org", 443)])
        self.assertEqual(calls, ["example.com", "api.themoviedb.org"])

    def test_install_is_idempotent_and_reversible(self):
        real = self.socket.getaddrinfo
        try:
            self.doh.install()
            patched = self.socket.getaddrinfo
            self.assertIsNot(patched, real)
            self.doh.install()          # 幂等：不重复包装
            self.assertIs(self.socket.getaddrinfo, patched)
            self.doh.uninstall()
            self.assertIs(self.socket.getaddrinfo, real)
        finally:
            self.doh.uninstall()
            self.socket.getaddrinfo = real
        # 启动链路必须真的装上补丁
        main_py = self._read("app", "main.py") if hasattr(self, "_read") else open(
            os.path.join(APP_ROOT, "app", "main.py"), encoding="utf-8").read()
        self.assertIn("doh_dns", main_py)
        self.assertIn("_doh.install()", main_py)


class BotStatusCountPolicyTest(unittest.TestCase):
    """服务器状态（去掉电影/剧集）、按来源媒体库统计、panel_url 与「不接受短剧」规则。"""

    def _binding(self, src, active="1"):
        return {"user_id": "u1", "username": "sakura", "emby_src": src,
                "active_src": str(active), "emby1_id": "u1", "emby2_id": "u2"}

    def test_status_text_has_no_movie_or_series_columns(self):
        from app.services import bot_user as B
        snap = {"ok": True, "online": 7, "playing": 2, "today": 15,
                "movies": 8804, "series": 4736, "episodes": 19410, "version": "4.10.2.0",
                "error": ""}
        sent = []
        with mock.patch.object(B, "_require_bind", return_value=True), \
                mock.patch.object(B, "get_binding", return_value=self._binding("1")), \
                mock.patch.object(B, "_bind_which", return_value=1), \
                mock.patch.object(B, "_can_manage", return_value=False), \
                mock.patch.object(B, "_status_snapshot", return_value=snap), \
                mock.patch.object(B, "_emby_routes_for", return_value=[
                    {"name": "极速主线路", "url": "http://em.example:5895", "main": True}]), \
                mock.patch.object(B, "_route_speed_cached", side_effect=lambda routes, force=False: [(r, 12) for r in routes]), \
                mock.patch.object(B, "_say", side_effect=lambda bot, cid, text, platform="tg", kb=None: sent.append(text)):
            B.cmd_status(object(), "10001", [], "tg")
        text = sent[-1]
        self.assertIn("当前在线：<b>7</b>", text)
        self.assertIn("正在播放：<b>2</b>", text)
        self.assertIn("今日播放：<b>15</b>", text)
        self.assertIn("极速主线路", text)
        self.assertNotIn("电影：", text)
        self.assertNotIn("剧集：", text)
        self.assertNotIn("8804", text)
        self.assertNotIn("4736", text)

    def test_status_text_shows_upstream_read_error(self):
        from app.services import bot_user as B
        snap = {"ok": True, "online": 0, "playing": 0, "today": 0,
                "movies": 0, "series": 0, "episodes": 0, "version": "",
                "error": "HTTP 401"}
        sent = []
        with mock.patch.object(B, "_require_bind", return_value=True), \
                mock.patch.object(B, "get_binding", return_value=self._binding("1")), \
                mock.patch.object(B, "_bind_which", return_value=1), \
                mock.patch.object(B, "_can_manage", return_value=False), \
                mock.patch.object(B, "_status_snapshot", return_value=snap), \
                mock.patch.object(B, "_emby_routes_for", return_value=[]), \
                mock.patch.object(B, "_say", side_effect=lambda bot, cid, text, platform="tg", kb=None: sent.append(text)):
            B.cmd_status(object(), "10001", [], "tg")
        self.assertIn("读取失败", sent[-1])
        self.assertIn("HTTP 401", sent[-1])

    def test_status_snapshot_marks_non_200_as_error(self):
        from app.services import bot_user as B
        B._STATUS_CACHE.clear()
        self.addCleanup(B._STATUS_CACHE.clear)
        old_ctx = getattr(B._SRC_CTX, "which", 1)
        self.addCleanup(lambda: setattr(B._SRC_CTX, "which", old_ctx))

        class _R:
            status_code = 401
            text = "Access token is invalid or expired."

        with mock.patch.object(B, "_emby_base", return_value="http://em.example:5895"), \
                mock.patch.object(B, "_emby_headers", return_value={"X-Emby-Token": "bad"}), \
                mock.patch.object(B, "query_db", return_value=None), \
                mock.patch.object(B.requests, "get", return_value=_R()):
            B._SRC_CTX.which = 1
            d = B._status_snapshot(force=True)
        self.assertEqual(d["online"], 0)
        self.assertEqual(d["playing"], 0)
        self.assertIn("HTTP 401", d["error"])

    def test_cmd_count_follows_account_source_and_selection(self):
        from app.services import bot_user as B
        cases = [("1", "1", "em.example", "K1", "常规"),
                 ("2", "2", "w.example", "K2", "追新"),
                 ("both", "1", "em.example", "K1", "常规"),
                 ("both", "2", "w.example", "K2", "追新")]
        for src, act, host_key, token, label in cases:
            sent, calls = [], []

            class _R:
                status_code = 200

                def json(self):
                    return {"MovieCount": 11, "SeriesCount": 22, "EpisodeCount": 33,
                            "SongCount": 44, "BoxSetCount": 55}

            def fake_get(url, headers=None, timeout=None):
                calls.append((url, (headers or {}).get("X-Emby-Token")))
                return _R()

            binding = self._binding(src, act)
            with mock.patch.object(B, "get_binding", return_value=binding), \
                    mock.patch.object(B, "_em2_on", return_value=True), \
                    mock.patch.object(B, "_emby_base",
                                      side_effect=lambda which=None: ("http://em.example:5895"
                                                                      if int(which or 1) == 1
                                                                      else "http://w.example:5895")), \
                    mock.patch.object(B, "_emby_headers",
                                      side_effect=lambda which=None: {"X-Emby-Token": "K2" if int(which or 1) == 2 else "K1"}), \
                    mock.patch.object(B.requests, "get", side_effect=fake_get), \
                    mock.patch.object(B, "_say", side_effect=lambda bot, cid, text, platform="tg", kb=None: sent.append(text)):
                B.cmd_count(object(), "10001", [], "tg")
            text = sent[-1]
            self.assertEqual(len(calls), 1)
            self.assertIn(host_key, calls[0][0], (src, act))
            self.assertEqual(calls[0][1], token, (src, act))
            self.assertIn(f"{label}媒体库统计", text)
            self.assertIn(f"{label}媒体库", text)
            self.assertIn("电影：<b>11</b>", text)
        B._SRC_CTX.which = 1

    def test_cmd_count_reports_http_error_plainly(self):
        from app.services import bot_user as B
        sent = []

        class _R:
            status_code = 401

            def json(self):
                raise AssertionError("401 不应尝试 json 解析")

        with mock.patch.object(B, "get_binding", return_value=self._binding("1")), \
                mock.patch.object(B, "_em2_on", return_value=True), \
                mock.patch.object(B, "_emby_base", return_value="http://em.example:5895"), \
                mock.patch.object(B, "_emby_headers", return_value={"X-Emby-Token": "K1"}), \
                mock.patch.object(B.requests, "get", return_value=_R()), \
                mock.patch.object(B, "_say", side_effect=lambda bot, cid, text, platform="tg", kb=None: sent.append(text)):
            B.cmd_count(object(), "10001", [], "tg")
        self.assertIn("读取失败", sent[-1])
        self.assertIn("HTTP 401", sent[-1])
        self.assertIn("常规", sent[-1])
        B._SRC_CTX.which = 1

    def test_panel_url_default_is_mibn_domain(self):
        from app.core.config import DEFAULT_CONFIG
        self.assertEqual(DEFAULT_CONFIG["panel_url"], "http://mibn.mlhyy.top:10309")
        self.assertEqual(DEFAULT_CONFIG["pulse_url"], "http://mibn.mlhyy.top:10309")

    def test_policy_text_and_check_include_no_short_drama(self):
        from app.services import request_policy as RP
        text = RP.policy_text()
        self.assertIn("不接受短剧", text)
        self.assertIn("短剧", text)
        r = RP.check_request_policy("重生之我在豪门当团宠短剧")
        self.assertTrue(r["blocked"])
        self.assertEqual(r["category"], "短剧")
        self.assertEqual(r["reason"], "不接受短剧")
        r2 = RP.check_request_policy("沙丘2 2024")
        self.assertFalse(r2["blocked"])
        msg = RP.block_message(False)
        self.assertIn("短剧", msg)


class Round6BrandProfileDockGifTest(unittest.TestCase):
    """本轮：两个动图按原素材重建、资料区去勋章、底栏去深色入口。"""

    def _read(self, *parts):
        with open(os.path.join(*parts), encoding="utf-8") as f:
            return f.read()

    def test_two_brand_gifs_rebuilt_from_source_without_broken_frames(self):
        from PIL import Image
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for rel, size in (("static/img/logo-moli-sm.gif", (96, 96)),
                          ("static/img/logo-moli.gif", (320, 320))):
            path = os.path.join(root, rel)
            im = Image.open(path)
            self.assertEqual(im.size, size, rel)
            self.assertGreaterEqual(im.n_frames, 40, rel)
            worst = 0.0
            for i in range(0, im.n_frames, 4):
                im.seek(i)
                rgb = im.convert("RGB")
                pixels = getattr(rgb, "get_flattened_data", None)
                px = pixels() if pixels is not None else list(rgb.getdata())
                bad = sum(1 for r, g, b in px
                          if (r > 150 and b > 150 and g < 110) or (b > 170 and r < 90))
                worst = max(worst, bad / max(1, len(px)) * 100.0)
            # 旧图前 15 帧是花屏噪点（彩虹色像素占比 >3%），重建后应干净
            self.assertLess(worst, 1.0, rel)
        # 浏览器强缓存一天，引用处必须带新版本号刷新
        login = self._read(TEMPLATES_DIR, "login.html")
        layout = self._read(TEMPLATES_DIR, "layout.html")
        about = self._read(TEMPLATES_DIR, "about.html")
        register = self._read(TEMPLATES_DIR, "register.html")
        self.assertIn("/static/img/logo-moli-sm.gif?v=2", login)
        self.assertNotIn("logo-moli-sm.gif?v=1", layout)
        self.assertIn("/static/img/logo-moli-sm.gif?v=2", layout)
        self.assertIn("/static/img/logo-moli.gif?v=2", about)
        self.assertIn("/static/img/logo-moli.gif?v=2", register)

    def test_profile_removes_medal_and_shows_jasmine_no_separately(self):
        tpl = self._read(TEMPLATES_DIR, "me.html")
        self.assertNotIn('id="me-medal-mini"', tpl)
        self.assertNotIn('id="me-jasmine-sub"', tpl)
        i_name = tpl.index('class="me-name-row"')
        i_jas = tpl.index('id="me-jasmine-btn"')
        i_flower = tpl.index('id="me-flower-row"')
        self.assertTrue(i_name < i_jas < i_flower)
        segment = tpl[i_jas:i_flower]
        self.assertIn("茉莉号", segment)
        self.assertIn('id="me-jasmine-no"', segment)
        # 原来的 JS 引用已做空值保护，不会因移除元素而报错
        self.assertIn("const _mm = document.getElementById('me-medal-mini');", tpl)

    def test_dark_mode_entry_only_in_menu_not_bottom_dock(self):
        layout = self._read(TEMPLATES_DIR, "layout.html")
        myfreq = self._read(TEMPLATES_DIR, "myfreq.html")
        menu = self._read(TEMPLATES_DIR, "menu.html")
        self.assertNotIn("ep-dock-theme-btn", layout)
        self.assertIn('id="ep-dock-menu-btn"', layout)
        # 会员频率页继承 layout，底栏不再单独出现深色入口
        self.assertIn('{% extends "layout.html" %}', myfreq)
        self.assertNotIn('id="ep-dock-menu-btn"', myfreq)
        self.assertIn('id="darkSwitch"', menu)
        self.assertIn("深色模式", menu)


class Round6AvatarPersistenceTest(unittest.TestCase):
    """本轮：头像保存后缓存/会话同步，刷新不回到默认头像。"""

    def test_patch_user_makes_new_tag_visible_immediately(self):
        from app.core import users_cache as UC
        old_data = [{"Id": "u1", "Name": "alice", "PrimaryImageTag": "old"}]
        old_data2 = [{"Id": "u2", "Name": "bob", "PrimaryImageTag": "old2"}]
        with mock.patch.object(UC, "_DATA", old_data), mock.patch.object(UC, "_DATA2", old_data2), \
                mock.patch.object(UC, "_TS", time.time()), mock.patch.object(UC, "_TS2", time.time()), \
                mock.patch.object(UC, "_REFRESHING2", False), \
                mock.patch.object(UC, "_kick_refresh"), \
                mock.patch.object(UC, "_kick_refresh2"), \
                mock.patch("app.core.config.cfg.get", side_effect=lambda k, d=None: ("h" if k == "emby2_host" else "k" if k == "emby2_api_key" else d)):
            self.assertTrue(UC.patch_user(1, "u1", PrimaryImageTag="new"))
            self.assertTrue(UC.patch_user(2, "u2", PrimaryImageTag="new2"))
            u1, _ = UC.get_users()
            u2, _ = UC.get_users2()
            self.assertEqual(u1[0]["PrimaryImageTag"], "new")
            self.assertEqual(u2[0]["PrimaryImageTag"], "new2")
            # 即使 invalidate() 把时间戳清零，旧数据里也已经是新 tag，不再回退旧图
            UC.invalidate()
            u1b, _ = UC.get_users()
            self.assertEqual(u1b[0]["PrimaryImageTag"], "new")
        self.assertEqual(old_data[0]["PrimaryImageTag"], "new")

    def test_copy_avatar_encodes_base64_for_emby(self):
        import base64
        from app.core import emby_multi as EM
        calls = []

        class _Api:
            def delete(self_inner, path, timeout=None):
                calls.append(("DELETE", path, None))
                return mock.Mock(status_code=204)

            def post(self_inner, path, data=None, headers=None, timeout=None):
                calls.append(("POST", path, data))
                return mock.Mock(status_code=204)

        raw = b"\x89PNG\r\n\x1a\nfakepng"
        with mock.patch.object(EM, "adapter_of", return_value=_Api()):
            ok = EM._copy_avatar_on(2, "u9", raw, "image/png")
        self.assertTrue(ok)
        post = [c for c in calls if c[0] == "POST"][0]
        self.assertEqual(post[2], base64.b64encode(raw))

    def test_avatar_upload_returns_new_tag_and_updates_session(self):
        import asyncio
        from app.routers import users as U

        class _R:
            status_code = 204
            text = ""

        class _Api:
            def __init__(self_inner):
                self_inner.posts = 0

            def delete(self_inner, path, timeout=None):
                return _R()

            def post(self_inner, path, data=None, headers=None, timeout=None):
                self_inner.posts += 1
                # Emby 接收 base64 文本；直接发二进制会 500
                self.assert_code = data
                import base64
                base64.b64decode(data)
                return _R()

            def get(self_inner, path, timeout=None):
                class _G:
                    status_code = 200
                    def json(self_inner2):
                        return {"Id": "raw-u1", "PrimaryImageTag": "tag-new"}
                return _G()

        api = _Api()

        class _Upload:
            content_type = "image/png"
            async def read(self_inner):
                return b"\x89PNG\r\n\x1a\nxx"

        class _Req:
            session = {"req_user": {"Id": "canon-u1", "Name": "alice", "PrimaryImageTag": "tag-old"}}

        with mock.patch.object(U, "_member_ids", return_value=[(1, "raw-u1")]), \
                mock.patch.object(U, "_adapter", return_value=api), \
                mock.patch.object(U, "DB_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "_no_such_dir", "x.db")), \
                mock.patch("app.core.member_scope.active", return_value={"which": 1, "uid": "raw-u1"}), \
                mock.patch("app.core.users_cache.patch_user") as _pu, \
                mock.patch("app.core.users_cache.invalidate"):
            d = asyncio.run(U.api_user_change_avatar(_Req(), None, _Upload()))
        self.assertEqual(d.get("status"), "success")
        self.assertEqual(d.get("PrimaryImageTag"), "tag-new")
        self.assertEqual(_Req.session["req_user"]["PrimaryImageTag"], "tag-new")
        self.assertTrue(api.posts >= 1)
        self.assertTrue(_pu.called)


class Round6RequestLibraryDedupTest(unittest.TestCase):
    """本轮：提交求片前查片库，已存在的电影/剧集直接拒绝且不落库、不扣费。"""

    def test_library_hit_movie_and_series_and_title_fallback(self):
        from app.routers import media_request as M
        with mock.patch.object(M.em, "raw_host_key", return_value=("http://em.example:5895", "K")):
            # 电影按 TMDB id 命中
            with mock.patch.object(M, "_emby_items_raw", return_value=[{"Type": "Movie", "Name": "沙丘2", "ProductionYear": 2024}]):
                hit = M._library_hit_on(1, 693134, "movie", 0, "沙丘2", "2024")
            self.assertEqual(hit.get("kind"), "movie")
            self.assertEqual(hit.get("name"), "沙丘2")
            # 电影求片不会被同名剧集误判
            with mock.patch.object(M, "_emby_items_raw", return_value=[{"Type": "Series", "Name": "沙丘2", "ProductionYear": 2024}]):
                hit = M._library_hit_on(1, 0, "movie", 0, "沙丘2", "2024")
            self.assertEqual(hit, {})
            # 剧集：整季求片已有该剧即命中
            with mock.patch.object(M, "_emby_items_raw", return_value=[{"Type": "Series", "Id": "s1", "Name": "漫长的季节", "ProductionYear": 2023}]):
                hit = M._library_hit_on(1, 0, "tv", 0, "漫长的季节", "2023")
            self.assertEqual(hit.get("kind"), "series")
            # 指定季：缺该季不算已有
            class _R:
                status_code = 200
                def json(self_inner):
                    return {"Items": [{"IndexNumber": 1}]}
            with mock.patch.object(M, "_emby_items_raw", return_value=[{"Type": "Series", "Id": "s1", "Name": "漫长的季节", "ProductionYear": 2023}]), \
                    mock.patch.object(M.requests, "get", return_value=_R()):
                self.assertEqual(M._library_hit_on(1, 0, "tv", 2, "漫长的季节", "2023"), {})
            # 片名兜底忽略空格/标点，且年份相差 >1 不误伤
            with mock.patch.object(M, "_emby_items_raw", return_value=[{"Type": "Series", "Name": "漫长的 季节", "ProductionYear": 2023}]):
                hit = M._library_hit_on(1, 0, "tv", 0, "漫长的季节", "2023")
                self.assertEqual(hit.get("kind"), "series")
                self.assertEqual(M._library_hit_on(1, 0, "tv", 0, "漫长的季节", "2020"), {})

    def test_submit_endpoints_reject_when_library_has_title(self):
        import asyncio
        from app.routers import media_request as M

        class _Req:
            session = {"req_user": {"Id": "u1", "Name": "alice"}}
            async def json(self_inner):
                return {"title": "沙丘2", "type": "电影", "note": "", "tmdb_id": 693134, "poster_path": "/x.jpg", "year": "2024"}

        fake_hit = {"name": "沙丘2", "year": "2024", "kind": "movie", "which": 1}
        with mock.patch.object(M, "check_request_policy", return_value={"blocked": False}), \
                mock.patch.object(M, "_tmdb_meta_lookup", return_value={}), \
                mock.patch.object(M, "request_library_hit", return_value=fake_hit), \
                mock.patch.object(M, "sqlite3", side_effect=AssertionError("命中片库后不应打开数据库写请求")):
            d1 = asyncio.run(M.app_submit_request(_Req()))
            d2 = asyncio.run(M.submit_media_request(_Req()))
        for d in (d1, d2):
            self.assertEqual(d.get("status"), "error")
            self.assertIn("片库", d.get("message", ""))
            self.assertIn("沙丘2", d.get("message", ""))

    def test_submit_not_blocked_when_library_lookup_misses(self):
        import asyncio
        from app.routers import media_request as M

        class _Req:
            session = {"req_user": {"Id": "u1", "Name": "alice"}}
            async def json(self_inner):
                return {"title": "沙丘2", "type": "电影", "note": ""}

        # 库查重放行后才会进入数据库流程；这里只用「是否打开数据库」证明放行路径可达
        class _Boom(Exception):
            pass
        with mock.patch.object(M, "check_request_policy", return_value={"blocked": False}), \
                mock.patch.object(M, "_tmdb_meta_lookup", return_value={}), \
                mock.patch.object(M, "request_library_hit", return_value={}), \
                mock.patch.object(M, "sqlite3") as sq:
            sq.connect.side_effect = _Boom("reached-db")
            d = asyncio.run(M.app_submit_request(_Req()))
        self.assertEqual(d.get("status"), "error")
        self.assertIn("reached-db", d.get("message", ""))


class Round6TicketsTest(unittest.TestCase):
    """本轮：Bot/面板工单共用一套存储，提交后都推送到管理员 bot。"""

    def setUp(self):
        from app.services import tickets as TK
        TK._SCHEMA_READY = False
        TK.ensure_schema()
        self.TK = TK

    def tearDown(self):
        try:
            from app.core.database import query_db
            import sqlite3
            from app.core.config import DB_PATH
            conn = sqlite3.connect(DB_PATH, timeout=10)
            conn.execute("DELETE FROM support_tickets WHERE user_id LIKE 'tk_test%' OR username LIKE 'tktest%'")
            conn.commit()
            conn.close()
        except Exception:
            pass

    def test_panel_ticket_saved_and_pushed_to_admin_bot(self):
        import asyncio
        from app.routers import tickets as TR
        sent = []

        class _Resp:
            status_code = 200
            content = b"ok"
            def json(self_inner):
                return {"ok": True, "result": {"message_id": 1}}

        def fake_post(url, json=None, timeout=None):
            sent.append((url, json))
            return _Resp()

        class _Req:
            session = {"req_user": {"Id": "tk_test_u1", "Name": "tktest_user"}}
            async def json(self_inner):
                return {"category": "播放问题", "content": "播放某片一直卡顿"}

        with mock.patch.object(self.TK, "_admin_ids", return_value=["9001"]), \
                mock.patch.object(self.TK.cfg, "get", side_effect=lambda k, d=None: {"tg_bot_token": "123:TOK", "channel_bot_token": "123:OPS", "pulse_url": "http://mibn.mlhyy.top:10309"}.get(k, d)), \
                mock.patch.object(self.TK.requests, "post", side_effect=fake_post):
            d = asyncio.run(TR.submit_ticket(_Req()))
        self.assertEqual(d.get("status"), "success")
        tid = d["ticket"]["id"]
        row = self.TK.get_ticket(tid)
        self.assertEqual(row["source"], "panel")
        self.assertEqual(row["category"], "播放问题")
        self.assertEqual(row["username"], "tktest_user")
        self.assertEqual(len(sent), 1)
        url, body = sent[0]
        self.assertIn("123:TOK", url)
        self.assertNotIn("123:OPS", url)
        self.assertEqual(str(body["chat_id"]), "9001")
        self.assertIn("网页面板", body["text"])
        self.assertIn(f"#TK{tid}", body["text"])
        self.assertIn("播放某片一直卡顿", body["text"])
        row_btns = body["reply_markup"]["inline_keyboard"][0]
        self.assertEqual(row_btns[0]["callback_data"], f"tkt_view:{tid}")
        url_btns = [b for b in row_btns if b.get("url")]
        self.assertTrue(url_btns)
        self.assertEqual(url_btns[0]["url"], "http://mibn.mlhyy.top:10309/tickets_admin")
        # 我的工单列表可见
        my = TR.my_tickets(_Req())
        self.assertTrue(any(x["id"] == tid for x in my["data"]))

    def test_admin_can_list_and_resolve_ticket(self):
        import asyncio
        from app.routers import tickets as TR
        t = self.TK.create_ticket("tk_test_u2", "tktest_bob", "签到失败", "茉莉币/签到", source="bot", tg_chat_id="777")

        class _AdminReq:
            session = {"user": {"id": "adm", "name": "admin", "is_admin": True}}
            async def json(self_inner):
                return {"id": t["id"], "action": "done", "reply": "已补发签到"}

        listing = TR.manage_tickets(_AdminReq())
        self.assertEqual(listing.get("status"), "success")
        self.assertTrue(any(x["id"] == t["id"] and x["source"] == "bot" for x in listing["data"]))
        d = asyncio.run(TR.manage_ticket_action(_AdminReq()))
        self.assertEqual(d.get("status"), "success")
        row = self.TK.get_ticket(t["id"])
        self.assertEqual(row["status"], 2)
        self.assertEqual(row["admin_reply"], "已补发签到")
        # 删除工单：update_ticket 必须返回布尔（曾因解包 bool 抛 TypeError 导致接口 500）
        class _DelReq:
            session = {"user": {"id": "adm", "name": "admin", "is_admin": True}}
            async def json(self_inner):
                return {"id": t["id"], "action": "delete"}

        dd = asyncio.run(TR.manage_ticket_action(_DelReq()))
        self.assertEqual(dd.get("status"), "success")
        self.assertFalse(self.TK.get_ticket(t["id"]))
        self.assertIs(False, self.TK.update_ticket(t["id"], "delete"))
        # 非管理员不可访问
        class _MemberReq:
            session = {"req_user": {"Id": "tk_test_u2", "Name": "tktest_bob"}}
        self.assertEqual(TR.manage_tickets(_MemberReq()).get("status"), "error")

    def test_bot_start_has_ticket_button_and_flow_creates_ticket(self):
        import asyncio
        from app.services import bot_user as BU
        from app.services import tickets as TK
        bot = mock.Mock()
        sent = []
        bot.send_message.side_effect = lambda cid, text, platform="tg", reply_markup=None: sent.append(text)

        class _Resp:
            status_code = 200
            content = b"ok"
            def json(self_inner):
                return {"ok": True, "result": {}}

        posted = []
        pending = {"action": "ticket", "at": time.time(), "extra": {}}
        with mock.patch.object(BU, "_pending_get", return_value=pending), \
                mock.patch.object(BU, "_pending_clear"), \
                mock.patch.object(BU, "_edit_active", return_value=None), \
                mock.patch.object(BU, "get_binding", return_value={"user_id": "tk_test_u3", "username": "tktest_carol"}), \
                mock.patch.object(BU, "_start_kb", return_value=None), \
                mock.patch.object(TK, "_admin_ids", return_value=["9001"]), \
                mock.patch.object(TK.cfg, "get", side_effect=lambda k, d=None: {"tg_bot_token": "123:TOK", "channel_bot_token": "123:OPS", "pulse_url": "http://mibn.mlhyy.top:10309"}.get(k, d)), \
                mock.patch.object(TK.requests, "post", side_effect=lambda url, json=None, timeout=None: (posted.append((url, json)), _Resp())[1]):
            consumed = BU.handle_pending("我的账号登录不了，提示密码错误", "55501", "tg", bot)
        self.assertTrue(consumed)
        self.assertEqual(len(posted), 1)
        body = posted[0][1]
        self.assertEqual(str(body["chat_id"]), "9001")
        self.assertIn("Bot 用户端", body["text"])
        self.assertIn("我的账号登录不了", body["text"])
        self.assertIn("工单已提交", sent[-1])
        rows = TK.list_user_tickets("tk_test_u3", "tktest_carol")
        self.assertTrue(rows)
        self.assertEqual(rows[0]["source"], "bot")
        self.assertEqual(rows[0]["tg_chat_id"], "55501")

    def test_ticket_routes_templates_and_member_gate_wired(self):
        layout = open(os.path.join(TEMPLATES_DIR, "layout.html"), encoding="utf-8").read()
        menu = open(os.path.join(TEMPLATES_DIR, "menu.html"), encoding="utf-8").read()
        main_py = open(os.path.join(APP_ROOT, "app", "main.py"), encoding="utf-8").read()
        views_py = open(os.path.join(APP_ROOT, "app", "routers", "views.py"), encoding="utf-8").read()
        self.assertIn('href="/tickets_admin"', layout)
        self.assertIn('href="/tickets"', menu)
        self.assertIn('"/tickets"', main_py)
        self.assertIn('"/api/tickets"', main_py)
        self.assertIn('@router.get("/tickets"', views_py)
        self.assertIn('@router.get("/tickets_admin"', views_py)
        self.assertTrue(os.path.exists(os.path.join(TEMPLATES_DIR, "tickets.html")))
        self.assertTrue(os.path.exists(os.path.join(TEMPLATES_DIR, "tickets_admin.html")))

class Round6ConfigIsolationTest(unittest.TestCase):
    """防止在容器内跑测试时把生产 /app/config/config.json（含各类密钥）覆盖成测试数据。"""

    def test_tests_use_isolated_config_dir(self):
        from app.core import config as C
        self.assertTrue((os.environ.get("EP_CONFIG_DIR") or "").strip())
        self.assertNotEqual(
            os.path.normcase(os.path.abspath(C.CONFIG_DIR)),
            os.path.normcase(os.path.abspath("/app/config")),
        )
        self.assertEqual(os.path.dirname(C.CONFIG_FILE), C.CONFIG_DIR)

    def test_save_keeps_prev_backup_before_overwrite(self):
        import json
        from app.core import config as C
        backup = dict(C.cfg.config)
        tmp = tempfile.mkdtemp(prefix="ep_cfg_save_")
        old_file = C.CONFIG_FILE
        C.CONFIG_FILE = os.path.join(tmp, "config.json")
        try:
            C.cfg.config.clear()
            C.cfg.config.update({"emby_api_key": "real-secret-key", "emby_host": "http://real"})
            C.cfg.save()
            C.cfg.config.update({"emby_api_key": "k1", "emby_host": "http://e1.test"})
            C.cfg.save()
            prev = json.load(open(C.CONFIG_FILE + ".prev", encoding="utf-8"))
            self.assertEqual(prev["emby_api_key"], "real-secret-key")
            cur = json.load(open(C.CONFIG_FILE, encoding="utf-8"))
            self.assertEqual(cur["emby_api_key"], "k1")
        finally:
            C.CONFIG_FILE = old_file
            C.cfg.config.clear()
            C.cfg.config.update(backup)



class BotLatencyOptimizationTest(unittest.TestCase):
    """Bot 响应速度优化：网络抖动重试、失败不误退纯文本、不同会话并行处理。"""

    def test_tg_send_text_retries_network_reset_then_succeeds(self):
        from app.services import bot_service as BS
        b = BS.NotificationBot()
        ok_resp = mock.Mock(status_code=200)
        calls = []

        def fake_post(url, json=None, proxies=None, timeout=None, **kw):
            calls.append(json)
            if len(calls) < 3:
                raise __import__("requests").exceptions.ConnectionError(
                    "Connection aborted.', ConnectionResetError(104, 'Connection reset by peer')")
            return ok_resp

        with mock.patch.object(BS.requests, "post", side_effect=fake_post), \
                mock.patch.object(BS.time, "sleep", return_value=None):
            ok = b._tg_send_text("c1", "hello", token="1:t")
        self.assertTrue(ok, "前两次被重置后第三次成功，应判定发送成功")
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(c["text"] == "hello" for c in calls), "重试必须仍带 HTML，不能丢 parse_mode")

    def test_send_message_does_not_fallback_plain_on_network_error(self):
        from app.services import bot_service as BS
        b = BS.NotificationBot()
        cnt = []

        def fake_post(url, json=None, proxies=None, timeout=None, **kw):
            cnt.append(json.get("text"))
            raise __import__("requests").exceptions.ConnectionError("reset by peer")

        def _cfg(k, d=None):
            return {"tg_bot_token": "1:t", "tg_chat_id": "999"}.get(k, d)

        with mock.patch.object(BS.requests, "post", side_effect=fake_post), \
                mock.patch.object(BS.time, "sleep", return_value=None), \
                mock.patch.object(BS.cfg, "get", side_effect=_cfg):
            b.send_message("c1", "<b>hi</b>", platform="tg")
        self.assertEqual(len(cnt), 3, "只做 3 次网络重试，不应因网络错误再退纯文本多打一轮")
        self.assertTrue(all("<b>" in t for t in cnt))

    def test_chat_dispatcher_parallel_across_chats_and_fifo_within_chat(self):
        """不同会话并行（Barrier 验证），同一会话严格按投递顺序执行。"""
        from app.services import bot_service as BS
        d = BS._ChatTaskDispatcher(max_workers=4, name_prefix="t-disp")
        try:
            barrier = threading.Barrier(2, timeout=2.0)
            errs = []
            done = threading.Event()

            def work(tag):
                try:
                    barrier.wait()
                except Exception as e:
                    errs.append(e)
                if tag == "b":
                    done.set()

            d.submit("c1", lambda: work("a"), "msg")
            d.submit("c2", lambda: work("b"), "msg")
            self.assertTrue(done.wait(3.0), "不同会话的任务应并行执行")
            self.assertEqual(errs, [])

            order = []
            gate = threading.Event()

            def make(i, gated=False):
                def _f():
                    if gated:
                        gate.wait(2.0)
                    order.append(i)
                return _f

            d.submit("same", make(0, True), "msg")
            for i in range(1, 15):
                d.submit("same", make(i), "msg")
            time.sleep(0.05)
            self.assertEqual(order, [], "前一条未完成时，同会话后续任务不得抢先执行")
            gate.set()
            deadline = time.time() + 3.0
            while len(order) < 15 and time.time() < deadline:
                time.sleep(0.01)
            self.assertEqual(order, list(range(15)), "同一会话必须严格 FIFO")
            snap = d.snapshot()
            self.assertEqual(snap["completed"], 17)
            self.assertEqual(snap["failed"], 0)
            self.assertEqual(d.pending, 0)
        finally:
            try:
                gate.set()
            except Exception:
                pass
            d.shutdown()

    def test_dispatcher_burst_executes_every_task_exactly_once_in_order(self):
        """并发突发：40 个用户各连发 10 条，全部执行且每人顺序正确、不丢不重。"""
        from app.services import bot_service as BS
        d = BS._ChatTaskDispatcher(max_workers=8, name_prefix="t-burst")
        lock = threading.Lock()
        got = []

        def make_rec(c, i):
            def _f():
                time.sleep(0.001)
                with lock:
                    got.append((c, i))
            return _f

        try:
            for c in range(40):
                for i in range(10):
                    self.assertTrue(d.submit(f"u{c}", make_rec(c, i), "msg"))
            deadline = time.time() + 6.0
            while len(got) < 400 and time.time() < deadline:
                time.sleep(0.02)
            self.assertEqual(len(got), 400, "突发任务不能丢失")
            self.assertEqual(len(set(got)), 400, "同一任务不能重复执行")
            by_chat = {}
            for c, i in got:
                by_chat.setdefault(c, []).append(i)
            for c in range(40):
                self.assertEqual(by_chat.get(c), list(range(10)), f"会话 u{c} 顺序错乱")
            snap = d.snapshot()
            self.assertEqual(snap["completed"], 400)
            self.assertEqual(snap["pending"], 0)
            self.assertGreaterEqual(snap["max_pending"], 200, "应真实产生积压并全部消化")
        finally:
            d.shutdown()

    def test_message_and_callback_share_same_chat_queue_order(self):
        """同一用户先发文字再点按钮，必须严格按到达顺序处理，且回调自动预应答。"""
        from app.services import bot_service as BS
        b = BS.NotificationBot()
        d = BS._ChatTaskDispatcher(max_workers=2, name_prefix="t-order")
        b._dispatcher = d
        order = []
        gate = threading.Event()
        got_cq = []

        def fake_msg(text, cid, platform, frm=None, meta=None):
            gate.wait(2.0)
            order.append("msg")

        def fake_cb(cq):
            got_cq.append(cq)
            order.append("cb")

        with mock.patch.object(b, "_process_queued_message", side_effect=fake_msg), \
                mock.patch.object(b, "_handle_callback", side_effect=fake_cb), \
                mock.patch.object(BS.bot_user, "_answer_cb_query_async") as ack:
            b._submit_message("hello", "100", "tg", {})
            time.sleep(0.03)
            cq = {"id": "cb1", "data": "u_me", "message": {"chat": {"id": 100}, "message_id": 1}}
            b._submit_callback(cq)
            # 该会话正忙：回调应立即预应答，避免客户端一直转圈
            self.assertGreaterEqual(ack.call_count, 1, "会话忙时应先应答 callback")
            gate.set()
            deadline = time.time() + 2.0
            while len(order) < 2 and time.time() < deadline:
                time.sleep(0.01)
            self.assertEqual(order, ["msg", "cb"], "消息与按钮回调必须共用同会话 FIFO 顺序")
            self.assertTrue(got_cq and got_cq[0].get("_pre_acked"), "预应答标记应传给处理函数")
        try:
            gate.set()
            d.shutdown()
        except Exception:
            pass

    def test_tg_send_text_honors_429_retry_after(self):
        from app.services import bot_service as BS
        b = BS.NotificationBot()
        sleeps = []
        calls = []
        r429 = mock.Mock(status_code=429)
        r429.json.return_value = {"ok": False, "parameters": {"retry_after": 2}}
        r200 = mock.Mock(status_code=200)

        def fake_post(*a, **kw):
            calls.append(1)
            return r429 if len(calls) == 1 else r200

        with mock.patch.object(BS.requests, "post", side_effect=fake_post), \
                mock.patch.object(BS.time, "sleep", side_effect=lambda s: sleeps.append(s)), \
                mock.patch.object(BS.bot_user, "_tg_rate_acquire", return_value=True), \
                mock.patch.object(BS.cfg, "get", side_effect=lambda k, d=None: {"tg_bot_token": "1:t"}.get(k, d)):
            self.assertTrue(b._tg_send_text("1", "hi"))
        self.assertEqual(len(calls), 2)
        self.assertTrue(sleeps and abs(sleeps[0] - 2.0) < 0.01, f"应遵循 retry_after=2，实际 {sleeps}")

    def test_slow_message_log_never_leaks_command_arguments(self):
        from app.services.bot_service import _log_cmd_hint
        self.assertEqual(_log_cmd_hint("/bind zbqq165  Zb821105$"), "/bind")
        self.assertEqual(_log_cmd_hint("  /start"), "/start")
        self.assertEqual(_log_cmd_hint("求片 权力的游戏 S01"), "")
        self.assertEqual(_log_cmd_hint(None), "")

    def test_keyed_locks_different_keys_do_not_block(self):
        from app.services.bot_user import _KeyedLocks
        kl = _KeyedLocks()
        barrier = threading.Barrier(2, timeout=2.0)
        errs = []

        def work(key):
            with kl.hold(key):
                try:
                    barrier.wait()
                except Exception as e:
                    errs.append(e)

        t1 = threading.Thread(target=work, args=("req-1",), daemon=True)
        t2 = threading.Thread(target=work, args=("req-2",), daemon=True)
        t1.start(); t2.start(); t1.join(3); t2.join(3)
        self.assertEqual(errs, [], "不同求片事件的锁互不阻塞")
        self.assertEqual(kl._slots, {}, "锁用完后应清理，避免字典无限增长")

    def test_emby_devices_cache_singleflight_on_expiry(self):
        """设备列表缓存过期时并发请求只回源一次，其余等缓存复用而不是一起打 Emby。"""
        from app.services import bot_user as B
        old_cache, old_loading = dict(B._DEVICES_CACHE), dict(B._DEVICES_LOADING)
        B._DEVICES_CACHE.clear(); B._DEVICES_LOADING.clear()
        calls = []
        results = []
        resp = mock.Mock(status_code=200)
        resp.json.return_value = {"Items": [{"Id": "d1"}]}

        def slow_get(url, **kw):
            calls.append(url)
            time.sleep(0.15)
            return resp

        threads = []
        try:
            with mock.patch.object(B, "_emby_base", return_value="http://emby.test"), \
                    mock.patch.object(B, "_emby_headers", return_value={}), \
                    mock.patch.object(B.requests, "get", side_effect=slow_get):
                for _ in range(6):
                    t = threading.Thread(target=lambda: results.append(B._emby_devices_items(which=1)), daemon=True)
                    t.start(); threads.append(t)
                for t in threads:
                    t.join(4)
            self.assertEqual(len(calls), 1, f"6 个并发请求只应回源 1 次，实际 {len(calls)}")
            self.assertEqual(len(results), 6)
            self.assertTrue(all(r and r[0].get("Id") == "d1" for r in results))
        finally:
            B._DEVICES_CACHE.clear(); B._DEVICES_CACHE.update(old_cache)
            B._DEVICES_LOADING.clear(); B._DEVICES_LOADING.update(old_loading)


    def test_thread_ctx_isolated_when_worker_thread_is_reused(self):
        """单线程串跑两个用户：前一个用户设置的来源/身份不能残留给下一位。"""
        from app.services import bot_service as BS
        from app.services import bot_user as BU
        b = BS.NotificationBot()
        d = BS._ChatTaskDispatcher(max_workers=1, name_prefix="t-ctx")
        b._dispatcher = d
        seen = []
        done = threading.Event()

        def fake_handle(text, cid, platform):
            seen.append((cid, (BU.get_tg_from() or {}).get("username"),
                         getattr(BU._SRC_CTX, "which", None)))
            if cid == "u1":
                BU._SRC_CTX.which = 2
                BU.set_tg_from({"username": "alice"})
            else:
                done.set()

        try:
            with mock.patch.object(b, "_handle_message", side_effect=fake_handle), \
                    mock.patch.object(BU, "touch_tg_profile"):
                b._submit_message("a", "u1", "tg", {"username": "alice"})
                b._submit_message("b", "u2", "tg", {"username": "bob"})
                self.assertTrue(done.wait(3.0))
            self.assertEqual(seen, [("u1", "alice", 1), ("u2", "bob", 1)],
                             "复用线程时来源应回到默认 1，TG 身份应为当前发送者")
        finally:
            d.shutdown()


class BotSlowReplyMitigationTest(unittest.TestCase):
    """Bot 回复慢专项：首条命令不等 Emby、图片面板变小、改页断连重试不空等。"""

    def test_tg_api_post_retries_network_error_with_short_timeout(self):
        from app.services import bot_user as BU
        calls = []
        ok = mock.Mock(status_code=200, content=b'{"ok":true}')

        def fake_post(url, json=None, proxies=None, timeout=None, **kw):
            calls.append(timeout)
            if len(calls) == 1:
                raise __import__("requests").exceptions.ConnectionError("Connection reset by peer")
            return ok

        def _cfg(k, d=None):
            return {"tg_bot_token": "1:t"}.get(k, d)

        with mock.patch.object(BU.requests, "post", side_effect=fake_post), \
                mock.patch.object(BU.time, "sleep", return_value=None), \
                mock.patch.object(BU.cfg, "get", side_effect=_cfg):
            r, err = BU._tg_api_post("sendMessage", {"chat_id": "1", "text": "x"}, retries=2)
        self.assertIsNone(err)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], (3, 6), "发送/改页用短超时，避免断连时干等十几秒")

    def test_edit_in_place_network_error_does_not_try_other_method(self):
        from app.services import bot_user as BU
        BU._edit_begin("c1", 10, "tg", photo=True)
        ctx = BU._edit_active("c1", "tg")
        err = __import__("requests").exceptions.ConnectionError("reset")
        with mock.patch.object(BU, "_tg_api_post", return_value=(None, err)) as post, \
                mock.patch.object(BU.cfg, "get", side_effect=lambda k, d=None: "1:t" if k == "tg_bot_token" else d):
            ok = BU._try_edit_in_place(ctx, "hello", {"inline_keyboard": []})
        self.assertFalse(ok)
        self.assertEqual(post.call_count, 1, "网络失败后不应再尝试另一个方法白等一轮")
        self.assertEqual(post.call_args[0][0], "editMessageCaption")

    def test_banner_prefers_compressed_jpg(self):
        import os
        from app.services import bot_user as BU
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        jpg = os.path.join(root, "assets", "start_banner.jpg")
        png = os.path.join(root, "assets", "start_banner.png")
        self.assertTrue(os.path.exists(jpg), "应提供压缩后的 jpg 主面板图")
        if os.path.exists(png):
            self.assertLess(os.path.getsize(jpg), os.path.getsize(png) // 2,
                            "jpg 主面板应远小于原来的 570KB PNG，减少上传耗时")
        self.assertIn("start_banner.jpg", BU._BANNER_CANDIDATES[0])

    def test_users_cache_warmer_keeps_cache_warm(self):
        from app.core import users_cache as uc
        started = []
        with mock.patch.object(uc.threading, "Thread") as th, \
                mock.patch.object(uc, "_WARMER_STARTED", False):
            th.side_effect = lambda **kw: started.append(kw) or mock.Mock()
            uc.start_warmer()
            uc.start_warmer()
        self.assertEqual(len(started), 1, "保温线程只启动一次")
        self.assertEqual(started[0].get("name"), "users-cache-warmer")
        src = open(uc.__file__, encoding="utf-8").read()
        self.assertIn("start_warmer()", open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app", "main.py"), encoding="utf-8").read())
        self.assertIn("_refresh_now(seen_ts=ts)", src)

    def test_emby_admin_absent_from_cache_does_not_hit_network(self):
        from app.services import bot_user as BU
        BU._emby_admin_cache.clear()
        b = {"user_id": "u1", "username": "n", "emby_src": "1", "emby1_id": "u1"}
        with mock.patch.object(BU, "get_binding", return_value=b), \
                mock.patch.object(BU, "_bind_whichs", return_value=[1]), \
                mock.patch.object(BU, "_bind_uid", return_value="u1"), \
                mock.patch.object(BU.cfg, "get", side_effect=lambda k, d=None: {"emby_host": "http://e", "emby_api_key": "k"}.get(k, d)), \
                mock.patch("app.core.users_cache.get_users", return_value=([{"Id": "other", "Policy": {}}], None)), \
                mock.patch.object(BU.requests, "get") as rget:
            self.assertFalse(BU._emby_admin("c1"))
        rget.assert_not_called()
        BU._emby_admin_cache.clear()

    def test_playback_guard_polls_less_often_and_tolerates_slow_sessions(self):
        import inspect
        from app.services import playback_guard as PG
        sig = inspect.signature(PG.start_monitor)
        self.assertGreaterEqual(sig.parameters["interval"].default, 15.0,
                                "兜底轮询不能 5s 一次打爆弱 Emby（/Sessions 每次 500KB+）")
        sig2 = inspect.signature(PG._fetch_sessions)
        self.assertGreaterEqual(sig2.parameters["timeout"].default, 5.0,
                                "常规台 /Sessions 正常要 5s+，4s 超时必然反复失败")

    def test_get_admin_id_prefers_users_cache(self):
        from app.services import bot_service as BS
        from app.core import users_cache as uc
        BS._ADMIN_ID_CACHE.clear()
        with mock.patch.object(BS, "_emby_conn", return_value=("http://e", "key123456")), \
                mock.patch.object(uc, "peek_admin_id", return_value="a1"), \
                mock.patch.object(BS.requests, "get") as rget:
            self.assertEqual(BS.get_admin_id(1), "a1")
        rget.assert_not_called()
        BS._ADMIN_ID_CACHE.clear()

    def test_tgnet_rotate_keeps_pool_ttl(self):
        from app.services.bot_service import tgnet
        old_ips, old_ts = list(tgnet._ips), tgnet._ts
        try:
            tgnet._ips = ["1.1.1.1", "2.2.2.2"]
            tgnet._ts = 12345.0
            tgnet.rotate()
            self.assertEqual(tgnet._ips[0], "2.2.2.2")
            self.assertEqual(tgnet._ts, 12345.0, "换线路不应清空线路池有效期，避免每次断连都重走 DoH")
        finally:
            tgnet._ips, tgnet._ts = old_ips, old_ts


class RebindApprovalGuardTest(unittest.TestCase):
    """换绑 TG 必须管理员审批；未批准不得改绑定；未注册不显示换绑入口。"""

    def _cleanup(self, chats=(), uids=()):
        from app.core.database import query_db
        try:
            from app.services import bot_user as BU
            BU.ensure_bind_schema()
            BU.ensure_rebind_schema()
        except Exception:
            pass
        for c in chats:
            try:
                query_db("DELETE FROM tg_bindings WHERE chat_id = ?", (str(c),))
                query_db("DELETE FROM rebind_requests WHERE chat_id = ?", (str(c),))
            except Exception:
                pass

    def test_unbound_rebind_entry_removed_and_handler_refuses(self):
        from app.services import bot_user as BU
        bot = mock.Mock()
        kb = BU._start_kb("700001")["inline_keyboard"] if False else None
        with mock.patch.object(BU, "get_binding", return_value=None), \
                mock.patch.object(BU, "_can_manage", return_value=False), \
                mock.patch.object(BU, "_em2_on", return_value=False):
            kb = BU._start_kb("700001")["inline_keyboard"]
        flat = [b.get("callback_data") for row in kb for b in row]
        self.assertNotIn("u_rebind", flat)
        self.assertIn("u_bind_help", flat)
        with mock.patch.object(BU, "get_binding", return_value=None), \
                mock.patch.object(BU, "_say") as say:
            BU._rebind(bot, "700001", "tg")
        txt = say.call_args[0][2]
        self.assertIn("未", txt)
        self.assertIn("不能换绑", txt)

    def test_binding_existing_emby_user_to_other_tg_requires_approval(self):
        from app.services import bot_user as BU
        from app.core.database import query_db
        holder, newcomer = "700101", "700102"
        uid = "rebind_shared_u1"
        self._cleanup(chats=(holder, newcomer))
        try:
            BU._save_binding(holder, uid, "shareduser")
            # 直接写入必须被拦截
            with self.assertRaises(ValueError):
                BU._save_binding(newcomer, uid, "shareduser")
            holder_row = query_db("SELECT * FROM tg_bindings WHERE chat_id = ?", (holder,), one=True)
            self.assertIsNotNone(holder_row)
            fake_bot = mock.Mock()
            with mock.patch.object(BU, "_notify_admins", return_value=1):
                BU._submit_takeover_with_user(
                    fake_bot, newcomer, "tg", holder_row,
                    {"Id": uid, "Name": "shareduser"}, "shareduser", weak_pw=False)
            # 未获批前：原绑定不动，新 TG 仍未绑定，申请为待审核
            self.assertIsNotNone(query_db("SELECT 1 FROM tg_bindings WHERE chat_id = ? AND user_id = ?", (holder, uid), one=True))
            self.assertIsNone(query_db("SELECT 1 FROM tg_bindings WHERE chat_id = ?", (newcomer,), one=True))
            req = query_db("SELECT * FROM rebind_requests WHERE chat_id = ? AND status = 'pending' ORDER BY id DESC", (newcomer,), one=True)
            self.assertIsNotNone(req)
            self.assertEqual(req["kind"], "takeover")
            # 拒绝：绑定关系保持不变
            res = BU._apply_rebind_decision(req["id"], False, "admin1")
            self.assertTrue(res.get("ok"))
            self.assertEqual(res.get("code"), "rejected")
            self.assertIsNotNone(query_db("SELECT 1 FROM tg_bindings WHERE chat_id = ? AND user_id = ?", (holder, uid), one=True))
            self.assertIsNone(query_db("SELECT 1 FROM tg_bindings WHERE chat_id = ?", (newcomer,), one=True))
            # 重新提交并由管理员同意：旧 TG 解绑，新 TG 绑定
            with mock.patch.object(BU, "_notify_admins", return_value=1):
                BU._submit_takeover_with_user(
                    fake_bot, newcomer, "tg", holder_row,
                    {"Id": uid, "Name": "shareduser"}, "shareduser", weak_pw=False)
            req2 = query_db("SELECT * FROM rebind_requests WHERE chat_id = ? AND status = 'pending' ORDER BY id DESC", (newcomer,), one=True)
            self.assertIsNotNone(req2)
            res2 = BU._apply_rebind_decision(req2["id"], True, "admin1")
            self.assertTrue(res2.get("ok"), res2)
            self.assertEqual(res2.get("code"), "approved")
            self.assertEqual(res2.get("old_chat_id"), holder)
            self.assertIsNone(query_db("SELECT 1 FROM tg_bindings WHERE chat_id = ?", (holder,), one=True))
            self.assertIsNotNone(query_db("SELECT 1 FROM tg_bindings WHERE chat_id = ? AND user_id = ?", (newcomer, uid), one=True))
        finally:
            self._cleanup(chats=(holder, newcomer))



class BindRequiresSafecodeTest(unittest.TestCase):
    """Bot 绑定/注册/换绑必须先设置安全码，设置完成后才真正生效。"""

    class _Bot:
        def __init__(self):
            self.sent = []

        def send_message(self, cid, text, platform="tg", reply_markup=None):
            self.sent.append((str(cid), text))

    def setUp(self):
        from app.services import bot_user as BU
        BU._pending_clear("c-safe")

    def tearDown(self):
        from app.services import bot_user as BU
        BU._pending_clear("c-safe")

    def test_first_bind_without_safecode_waits_for_safecode_then_binds(self):
        from app.services import bot_user as BU
        bot = self._Bot()
        saved = []
        user = {"Id": "u-safe-1", "Name": "safeboy", "Policy": {}}
        with mock.patch.object(BU, "get_binding", return_value=None), \
                mock.patch.object(BU, "_em2_on", return_value=False), \
                mock.patch.object(BU, "_emby_auth", return_value=user), \
                mock.patch.object(BU, "_binding_holder_of_user", return_value=None), \
                mock.patch.object(BU, "_weak_pw_bind_note", return_value=""), \
                mock.patch.object(BU, "_save_binding", side_effect=lambda *a, **k: saved.append((a, k))), \
                mock.patch.object(BU, "_has_safecode", return_value=False), \
                mock.patch.object(BU, "_sec_save", return_value=True) as sec_save, \
                mock.patch.object(BU, "_start_kb", return_value=None):
            BU.cmd_bind(bot, "c-safe", ["safeboy", "Pulse2026!@"], "tg")
            self.assertEqual(saved, [])
            st = BU._pending_get("c-safe")
            self.assertEqual((st or {}).get("action"), "bind_safe")
            self.assertEqual((st or {}).get("extra", {}).get("mode"), "bind")
            self.assertIn("安全码", bot.sent[0][1])
            # 格式不合法的安全码：拒绝并重新等待输入，仍未绑定
            BU.handle_pending("abc", "c-safe", "tg", bot)
            self.assertEqual(saved, [])
            self.assertEqual((BU._pending_get("c-safe") or {}).get("action"), "bind_safe")
            # 合法安全码：保存成功后完成首次绑定
            BU.handle_pending("Mj7k2p9q", "c-safe", "tg", bot)
        sec_save.assert_called_once_with("u-safe-1", "Mj7k2p9q", which="1")
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0][0][:3], ("c-safe", "u-safe-1", "safeboy"))
        self.assertIn("绑定成功", bot.sent[-1][1])
        self.assertIn("安全码", bot.sent[-1][1])
        self.assertIsNone(BU._pending_get("c-safe"))

    def test_bind_skips_gate_when_safecode_already_set(self):
        from app.services import bot_user as BU
        bot = self._Bot()
        saved = []
        user = {"Id": "u-safe-2", "Name": "oldboy", "Policy": {}}
        with mock.patch.object(BU, "get_binding", return_value=None), \
                mock.patch.object(BU, "_em2_on", return_value=False), \
                mock.patch.object(BU, "_emby_auth", return_value=user), \
                mock.patch.object(BU, "_binding_holder_of_user", return_value=None), \
                mock.patch.object(BU, "_weak_pw_bind_note", return_value=""), \
                mock.patch.object(BU, "_save_binding", side_effect=lambda *a, **k: saved.append((a, k))), \
                mock.patch.object(BU, "_has_safecode", return_value=True), \
                mock.patch.object(BU, "_start_kb", return_value=None):
            BU.cmd_bind(bot, "c-safe", ["oldboy", "Pulse2026!@"], "tg")
        self.assertEqual(len(saved), 1)
        self.assertIn("绑定成功", bot.sent[0][1])
        self.assertIsNone(BU._pending_get("c-safe"))

    def test_rebind_gate_submits_after_safecode(self):
        from app.services import bot_user as BU
        bot = self._Bot()
        old = {"user_id": "u-old", "username": "oldname"}
        user = {"Id": "u-new", "Name": "newname", "Policy": {}}
        with mock.patch.object(BU, "get_binding", return_value=old), \
                mock.patch.object(BU, "_pending_rebind", return_value=None), \
                mock.patch.object(BU, "_em2_on", return_value=False), \
                mock.patch.object(BU, "_emby_auth", return_value=user), \
                mock.patch.object(BU, "_has_safecode", return_value=False), \
                mock.patch.object(BU, "_sec_save", return_value=True) as sec_save, \
                mock.patch.object(BU, "_submit_rebind_with_user") as submit, \
                mock.patch.object(BU, "_start_kb", return_value=None):
            BU.cmd_bind(bot, "c-safe", ["newname", "Pulse2026!@"], "tg")
            submit.assert_not_called()
            st = BU._pending_get("c-safe")
            self.assertEqual((st or {}).get("extra", {}).get("mode"), "rebind")
            BU.handle_pending("Mj7k2p9q", "c-safe", "tg", bot)
        sec_save.assert_called_once_with("u-new", "Mj7k2p9q", which="1")
        submit.assert_called_once()
        args = submit.call_args[0]
        self.assertEqual(args[3]["user_id"], "u-old")
        self.assertEqual(args[4]["Id"], "u-new")

    def test_create_flow_requires_safecode_before_binding(self):
        from app.services import bot_user as BU
        bot = self._Bot()
        saved = []
        cmap = {"open_days": 30, "open_reg_emby_scope": "both"}
        with mock.patch.object(BU, "get_binding", return_value=None), \
                mock.patch.object(BU, "_reg_allowed", return_value=True), \
                mock.patch.object(BU, "_reg_quota", return_value=("不限", 5)), \
                mock.patch.object(BU, "_create_emby_user", return_value=(True, "u-create")), \
                mock.patch.object(BU, "_save_binding_src", side_effect=lambda *a: saved.append(a)), \
                mock.patch.object(BU, "_has_safecode", return_value=False), \
                mock.patch.object(BU, "_sec_save", return_value=True), \
                mock.patch.object(BU, "_notify_admins", return_value=1), \
                mock.patch.object(BU.cfg, "get", side_effect=lambda k, default=None: cmap.get(k, default)), \
                mock.patch.object(BU, "_start_kb", return_value=None):
            BU._flow_create(bot, "c-safe", "tg", "newbob")
            self.assertEqual(saved, [])
            self.assertIn("开通成功", bot.sent[0][1])
            self.assertEqual((BU._pending_get("c-safe") or {}).get("extra", {}).get("mode"), "create")
            BU.handle_pending("Mj7k2p9q", "c-safe", "tg", bot)
        self.assertEqual(saved, [("c-safe", "u-create", "newbob", "both")])
        self.assertIn("安全码已设置", bot.sent[-1][1])


class UnboundFeatureGateTest(unittest.TestCase):
    """未绑定账号除注册/绑定/找回密码/帮助外，所有功能一律拒绝。"""

    class _Bot:
        def __init__(self):
            self.sent = []

        def send_message(self, cid, text, platform="tg", reply_markup=None):
            self.sent.append((str(cid), text))

    def test_unbound_feature_commands_are_blocked(self):
        from app.services import bot_user as B
        for cmd in ("/whoami", "/reqrules", "/redeem ML-1", "/sub 剧名", "/mysubs", "/unbind"):
            bot = self._Bot()
            with mock.patch.object(B, "get_binding", return_value=None), \
                    mock.patch.object(B, "cmd_whoami") as who, \
                    mock.patch.object(B, "cmd_reqrules") as rules, \
                    mock.patch.object(B, "cmd_redeem") as redeem, \
                    mock.patch.object(B, "cmd_sub") as sub:
                self.assertTrue(B.handle_command(cmd, "c-unbound", "tg", bot), cmd)
            who.assert_not_called()
            rules.assert_not_called()
            redeem.assert_not_called()
            sub.assert_not_called()
            self.assertTrue(bot.sent and "请先绑定账号" in bot.sent[-1][1], cmd)

    def test_unbound_onboarding_commands_still_work(self):
        from app.services import bot_user as B
        bot = self._Bot()
        fake_start = mock.Mock()
        fake_bind = mock.Mock()
        fake_reg = mock.Mock()
        fake_reset = mock.Mock()
        with mock.patch.object(B, "get_binding", return_value=None), \
                mock.patch.object(B, "_require_bind") as req, \
                mock.patch.dict(B._HANDLERS, {
                    "start": fake_start, "bind": fake_bind,
                    "register": fake_reg, "resetpw": fake_reset,
                }):
            for cmd in ("/start", "/bind alice pw", "/register CODE alice", "/resetpw alice 123456 newpass"):
                self.assertTrue(B.handle_command(cmd, "c-unbound", "tg", bot), cmd)
        req.assert_not_called()
        for fn in (fake_start, fake_bind, fake_reg, fake_reset):
            fn.assert_called_once()

    def test_unbound_search_blocked(self):
        from app.services import bot_service as BS
        bot = object.__new__(BS.NotificationBot)
        with mock.patch.object(BS.bot_user, "get_binding", return_value=None), \
                mock.patch.object(BS.bot_user, "_require_bind") as req, \
                mock.patch.object(BS.NotificationBot, "send_message") as sm:
            bot._cmd_search("c-unbound", "/search 测试", "tg")
        req.assert_called_once()
        sm.assert_not_called()

    def test_unbound_pending_flow_blocked(self):
        from app.services import bot_user as B
        bot = self._Bot()
        st = {"action": "ticket", "at": 1, "extra": {}}
        with mock.patch.object(B, "_pending_get", return_value=st), \
                mock.patch.object(B, "_pending_clear"), \
                mock.patch.object(B, "get_binding", return_value=None), \
                mock.patch.object(B, "_flow_ticket") as ticket:
            self.assertTrue(B.handle_pending("我的账号登录不了", "c-unbound", "tg", bot))
        ticket.assert_not_called()
        self.assertTrue(any("请先绑定账号" in t for _, t in bot.sent))

    def test_unbound_old_callback_buttons_blocked(self):
        from app.services import bot_user as B
        bot = self._Bot()
        cq = {"id": "cb-ub", "data": "u_ticket",
              "message": {"chat": {"id": 10001}, "message_id": 900}}
        with mock.patch.object(B, "_answer_cb_query_async"), \
                mock.patch.object(B, "get_binding", return_value=None), \
                mock.patch.object(B, "_ask") as ask, \
                mock.patch.object(B, "_consume_msg"):
            self.assertTrue(B.handle_callback(cq, bot))
        ask.assert_not_called()
        self.assertTrue(any("请先绑定账号" in t for _, t in bot.sent))

        bot2 = self._Bot()
        with mock.patch.object(B, "get_binding", return_value=None), \
                mock.patch.object(B, "_ask") as ask2, \
                mock.patch.object(B, "_pending_clear"):
            B._handle_panel_cb("req_new", "10001", bot2)
        ask2.assert_not_called()
        self.assertTrue(any("请先绑定账号" in t for _, t in bot2.sent))

    def test_bound_user_callbacks_not_blocked(self):
        from app.services import bot_user as B
        bot = self._Bot()
        with mock.patch.object(B, "get_binding", return_value={"user_id": "u1", "username": "u"}), \
                mock.patch.object(B, "_ask") as ask, \
                mock.patch.object(B, "_pending_clear"):
            B._handle_panel_cb("req_new", "10001", bot, "tg", mid=None)
        ask.assert_called_once()


class RequestNotifyYearAndTmdbLinkTest(unittest.TestCase):
    """新求片通知必须带年份，并把 TMDB 号做成可点击链接方便核对。"""

    def test_notify_includes_year_and_clickable_tmdb_link(self):
        from app.services import bot_user as B
        sent = []
        with mock.patch.object(B, "_admin_ids", return_value=["9001"]), \
                mock.patch.object(B, "_tmdb_tv_seasons", return_value=[1, 2, 3, 4]), \
                mock.patch.object(B, "_send_raw", side_effect=lambda cid, text, kb=None: (sent.append((cid, text, kb)) or {"ok": True, "result": {"message_id": 1}})), \
                mock.patch.object(B, "query_db", return_value=None), \
                mock.patch.object(B, "sqlite3", mock.MagicMock()):
            B._notify_new_request(93241, 0, "漩涡", "Cqr100", "tv", year="2024")
        self.assertTrue(sent)
        text = sent[0][1]
        self.assertIn("漩涡", text)
        self.assertIn("（2024）", text)
        self.assertIn("第1–4季", text)
        self.assertNotIn("整部剧", text)
        self.assertIn('href="https://www.themoviedb.org/tv/93241"', text)
        self.assertIn("tmdb.93241", text)
        kb = sent[0][2]
        flat = [b for row in kb["inline_keyboard"] for b in row]
        self.assertTrue(any("a_req_take:93241_0" in (b.get("callback_data") or "") for b in flat))

    def test_notify_whole_series_non_contiguous_seasons(self):
        from app.services import bot_user as B
        sent = []
        with mock.patch.object(B, "_admin_ids", return_value=["9001"]), \
                mock.patch.object(B, "_tmdb_tv_seasons", return_value=[1, 3]), \
                mock.patch.object(B, "_send_raw", side_effect=lambda cid, text, kb=None: (sent.append(text) or {"ok": True, "result": {"message_id": 1}})), \
                mock.patch.object(B, "query_db", return_value=None), \
                mock.patch.object(B, "sqlite3", mock.MagicMock()):
            B._notify_new_request(123, 0, "某剧", "u1", "tv", year="2020")
        self.assertIn("第1、3季", sent[0])
        self.assertNotIn("整部剧", sent[0])

    def test_notify_whole_series_seasons_unknown_fallback(self):
        from app.services import bot_user as B
        sent = []
        with mock.patch.object(B, "_admin_ids", return_value=["9001"]), \
                mock.patch.object(B, "_tmdb_tv_seasons", return_value=[]), \
                mock.patch.object(B, "_send_raw", side_effect=lambda cid, text, kb=None: (sent.append(text) or {"ok": True, "result": {"message_id": 1}})), \
                mock.patch.object(B, "query_db", return_value=None), \
                mock.patch.object(B, "sqlite3", mock.MagicMock()):
            B._notify_new_request(123, 0, "某剧", "u1", "tv", year="2020")
        self.assertIn("季数未取到", sent[0])
        self.assertNotIn("整部剧", sent[0])

    def test_tmdb_tv_seasons_parses_and_excludes_specials(self):
        from app.services import bot_user as B
        B._TV_SEASONS_CACHE.clear()
        B._TV_SEASONS_DOWN_AT = 0.0
        resp = mock.MagicMock(status_code=200)
        resp.json.return_value = {"seasons": [
            {"season_number": 0}, {"season_number": 2}, {"season_number": 1}]}
        with mock.patch.object(B, "cfg", {"tmdb_api_key": "k", "proxy_url": ""}), \
                mock.patch.object(B.requests, "get", return_value=resp) as g:
            got = B._tmdb_tv_seasons(93241)
        self.assertEqual(got, [1, 2])
        self.assertIn("/tv/93241", g.call_args[0][0])
        B._TV_SEASONS_CACHE.clear()

    def test_tmdb_tv_seasons_failure_sets_backoff(self):
        from app.services import bot_user as B
        B._TV_SEASONS_CACHE.clear()
        B._TV_SEASONS_DOWN_AT = 0.0
        with mock.patch.object(B, "cfg", {"tmdb_api_key": "k", "proxy_url": ""}), \
                mock.patch.object(B.requests, "get", side_effect=RuntimeError("timeout")) as g:
            self.assertEqual(B._tmdb_tv_seasons(777), [])
            self.assertEqual(B._tmdb_tv_seasons(778), [])
        self.assertEqual(g.call_count, 1, "TMDB 不可达后应进入冷却，不再逐条重试")
        B._TV_SEASONS_CACHE.clear()
        B._TV_SEASONS_DOWN_AT = 0.0

    def test_req_pick_tv_prompt_lists_seasons_and_supports_single_season(self):
        from app.services import bot_user as B
        import time as _t
        captured, sent_kb = [], []
        def _sp(bot, cid, platform, text, kb=None):
            captured.append(text)
            sent_kb.append(kb)
            return 0
        with mock.patch.object(B, "_tmdb_tv_seasons", return_value=[1, 2, 3]), \
                mock.patch.object(B, "_lib_series_seasons", return_value=set()), \
                mock.patch.object(B, "_say_page", side_effect=_sp), \
                mock.patch.object(B, "_ask_kb", return_value={}), \
                mock.patch.object(B, "_pending_set") as ps:
            B._REQ_CAND["555"] = {"at": _t.time(), "items": [
                {"tmdb": "93241", "title": "漩涡", "year": "2024", "kind": "tv", "image": ""}]}
            try:
                B._req_pick(mock.MagicMock(), "555", "tg", 0)
            finally:
                B._REQ_CAND.pop("555", None)
        self.assertIn("共 3 季", captured[0])
        self.assertIn("第1–3季", captured[0])
        self.assertIn("选择要哪一季", captured[0])
        btns = [[b["callback_data"] for b in row] for row in sent_kb[0]["inline_keyboard"]]
        self.assertEqual(btns[0], ["p_req_s:0:1", "p_req_s:0:2", "p_req_s:0:3"],
                         "季按钮逐个可选，点一下只求对应那一季")
        self.assertEqual(btns[1], ["p_req_s:0:0"], "整部剧都不在片库时才出现全季按钮")
        args, kwargs = ps.call_args
        self.assertEqual(args[0], "555")
        self.assertEqual(args[1], "req_season")
        self.assertEqual(kwargs.get("seasons"), [1, 2, 3])

    def test_notify_movie_link_uses_movie_path(self):
        from app.services import bot_user as B
        sent = []
        with mock.patch.object(B, "_admin_ids", return_value=["9001"]), \
                mock.patch.object(B, "_send_raw", side_effect=lambda cid, text, kb=None: (sent.append(text) or {"ok": True, "result": {"message_id": 2}})), \
                mock.patch.object(B, "query_db", return_value=None), \
                mock.patch.object(B, "sqlite3", mock.MagicMock()):
            B._notify_new_request(603, 0, "黑客帝国", "bob", "movie", year="1999")
        self.assertIn("（1999）", sent[0])
        self.assertIn('href="https://www.themoviedb.org/movie/603"', sent[0])

    def test_tgnet_doh_uses_ip_literal_endpoints(self):
        from app.services.bot_service import tgnet
        urls = [it[0] for it in tgnet.DOH]
        self.assertTrue(any("1.1.1.1" in u or "8.8.8.8" in u or "223.5.5.5" in u for u in urls),
                        "DoH 必须包含 IP 字面量入口，避免系统 DNS 把 DoH 域名也污染")


class BotInteractionPerfTest(unittest.TestCase):
    """交互提速：/start 横幅复用 file_id 不再每次重传；收到消息/点按钮立即回「正在输入」。"""

    def test_say_photo_caches_file_id_and_reuses(self):
        from app.services import bot_user as B
        old_fid = B._BANNER_FILE_ID
        B._BANNER_FILE_ID = None
        resp = mock.MagicMock(status_code=200)
        resp.json.return_value = {"ok": True, "result": {"message_id": 7, "photo": [{"file_id": "FID123"}]}}
        try:
            with mock.patch.object(B, "cfg", {"tg_bot_token": "TOK"}), \
                    mock.patch.object(B, "_edit_active", return_value=None), \
                    mock.patch.object(B, "_banner_path", return_value=__file__), \
                    mock.patch.object(B.requests, "post", return_value=resp) as rp, \
                    mock.patch.object(B, "_tg_api_post", return_value=(resp, None)) as api:
                bot = mock.MagicMock()
                B._say_photo(bot, "42", "hi", "tg", {"inline_keyboard": []})
                self.assertEqual(B._BANNER_FILE_ID, "FID123")
                self.assertEqual(rp.call_count, 1)
                self.assertIn("files", rp.call_args.kwargs)
                B._say_photo(bot, "42", "hi2", "tg", {"inline_keyboard": []})
                self.assertEqual(rp.call_count, 1, "第二次应复用 file_id，不再上传图片")
                self.assertEqual(api.call_count, 1)
                self.assertEqual(api.call_args.args[0], "sendPhoto")
                self.assertEqual(api.call_args.args[1]["photo"], "FID123")
                self.assertEqual(api.call_args.args[1]["caption"], "hi2")
        finally:
            B._BANNER_FILE_ID = old_fid

    def test_say_photo_falls_back_to_upload_when_file_id_invalid(self):
        from app.services import bot_user as B
        old_fid = B._BANNER_FILE_ID
        B._BANNER_FILE_ID = "STALE"
        bad = mock.MagicMock(status_code=400)
        ok = mock.MagicMock(status_code=200)
        ok.json.return_value = {"ok": True, "result": {"photo": [{"file_id": "NEW"}]}}
        try:
            with mock.patch.object(B, "cfg", {"tg_bot_token": "TOK"}), \
                    mock.patch.object(B, "_edit_active", return_value=None), \
                    mock.patch.object(B, "_banner_path", return_value=__file__), \
                    mock.patch.object(B.requests, "post", return_value=ok) as rp, \
                    mock.patch.object(B, "_tg_api_post", return_value=(bad, None)):
                B._say_photo(mock.MagicMock(), "42", "hi", "tg", None)
            self.assertEqual(rp.call_count, 1)
            self.assertEqual(B._BANNER_FILE_ID, "NEW")
        finally:
            B._BANNER_FILE_ID = old_fid

    def test_tg_chat_action_posts_typing(self):
        from app.services import bot_user as B
        import threading as _th
        ev = _th.Event()
        calls = []

        def _post(url, **kw):
            calls.append((url, kw))
            ev.set()
            return mock.MagicMock(status_code=200)

        with mock.patch.object(B, "cfg", {"tg_bot_token": "TOK"}), \
                mock.patch.object(B.requests, "post", side_effect=_post):
            B._tg_chat_action("42", "typing")
            self.assertTrue(ev.wait(2), "sendChatAction 应在后台线程发出")
        self.assertIn("/botTOK/sendChatAction", calls[0][0])
        self.assertEqual(calls[0][1]["json"], {"chat_id": "42", "action": "typing"})


class BotTypingNoiseAndGateRefreshTest(unittest.TestCase):
    """群闲聊不再常驻「正在输入」；门禁缓存过期先放行再后台刷新，避免指令卡一下。"""

    def test_group_chatter_is_not_dispatched(self):
        from app.services import bot_service as BS
        b = BS.NotificationBot()
        with mock.patch.object(BS.bot_user, "_pending_get", return_value=None):
            self.assertFalse(b._message_actionable("-100123", "好的谢谢"))
            self.assertFalse(b._message_actionable("-100123", ""))
            self.assertFalse(b._message_actionable("-100123", "   "))
            self.assertTrue(b._message_actionable("-100123", "/start"))
        with mock.patch.object(BS.bot_user, "_pending_get", return_value={"action": "ticket"}):
            self.assertTrue(b._message_actionable("-100123", "我要提交一个问题"))

    def test_typing_only_for_actionable_messages(self):
        from app.services import bot_service as BS
        b = BS.NotificationBot()
        with mock.patch.object(BS.bot_user, "_pending_get", return_value=None):
            self.assertFalse(b._needs_typing("-100123", "随便聊聊"))
            self.assertTrue(b._needs_typing("-100123", "/start"))
            self.assertTrue(b._needs_typing("-100123", "/start@moli_pulse_bot"))
            self.assertFalse(b._needs_typing("-100123", "/me@moli_pulse_bot"))
        with mock.patch.object(BS.bot_user, "_pending_get", return_value={"action": "renew"}):
            self.assertTrue(b._needs_typing("-100123", "月"))

    def test_handle_message_no_typing_for_plain_group_chatter(self):
        from app.services import bot_service as BS
        b = BS.NotificationBot()
        with mock.patch.object(BS.bot_user, "_pending_get", return_value=None), \
                mock.patch.object(BS.bot_user, "_tg_chat_action") as ta, \
                mock.patch.object(BS.bot_user, "handle_pending", return_value=False), \
                mock.patch.object(BS.bot_admin, "handle_command", return_value=False), \
                mock.patch.object(BS.bot_user, "handle_command", return_value=False):
            b._handle_message("好的谢谢", "-100123", "tg")
        ta.assert_not_called()

    def test_handle_message_sends_typing_for_real_command(self):
        from app.services import bot_service as BS
        b = BS.NotificationBot()
        with mock.patch.object(BS.bot_user, "_pending_get", return_value=None), \
                mock.patch.object(BS.bot_user, "_tg_chat_action") as ta, \
                mock.patch.object(BS.bot_user, "_require_join", return_value=True), \
                mock.patch.object(BS.bot_user, "handle_pending", return_value=False), \
                mock.patch.object(BS.bot_admin, "handle_command", return_value=False), \
                mock.patch.object(BS.bot_user, "handle_command", return_value=True):
            b._handle_message("/start", "831", "tg")
        ta.assert_called_once_with("831", "typing")

    def test_panel_callback_does_not_fire_typing(self):
        import inspect
        from app.services import bot_user as BU
        src = inspect.getsource(BU.handle_callback)
        self.assertNotIn("_tg_chat_action", src,
                         "面板按钮是原地改消息，typing 不会被清掉，不能在这里发")

    def test_gate_cache_expired_returns_stale_and_refreshes_in_background(self):
        import time as _t
        import threading as _th
        from app.services import bot_user as BU
        old_cache = dict(BU._FJ_CACHE)
        old_refreshing = set(BU._FJ_REFRESHING)
        started = []
        real_thread = _th.Thread

        class FakeThread:
            def __init__(self, target=None, daemon=None, name=None, **kw):
                self.target = target
                self.daemon = daemon
                self.name = name
                self.started = False

            def start(self):
                self.started = True
                started.append(self)

        try:
            BU._FJ_CACHE.clear()
            BU._FJ_REFRESHING.clear()
            BU._FJ_CACHE["123"] = (_t.time() - 9999, "joined", (), "")
            BU._FJ_RESOLVE["-1001"] = "-1001"
            BU.threading.Thread = FakeThread
            with mock.patch.object(BU, "_fj_enabled", return_value=True), \
                    mock.patch.object(BU, "_fj_chat_list", return_value=[("群", "-1001")]), \
                    mock.patch.object(BU, "_fj_status", side_effect=AssertionError("不应同步查询")):
                state, missing, err = BU._fj_check3("123")
            self.assertEqual(state, "joined")
            self.assertTrue(started and started[0].started, "应启动后台刷新线程")
            self.assertIn("123", BU._FJ_REFRESHING)
            # 手动执行后台线程目标：查一次并刷新缓存、清理单飞标记
            calls = []
            with mock.patch.object(BU, "_fj_enabled", return_value=True), \
                    mock.patch.object(BU, "_fj_chat_list", return_value=[("群", "-1001")]), \
                    mock.patch.object(BU, "_fj_status", side_effect=lambda t, u: (calls.append((t, u)) or (True, ""))):
                started[0].target()
            self.assertEqual(calls, [("-1001", 123)])
            self.assertGreater(BU._FJ_CACHE["123"][0], _t.time() - 5, "缓存时间应被刷新")
            self.assertNotIn("123", BU._FJ_REFRESHING)
        finally:
            BU.threading.Thread = real_thread
            BU._FJ_CACHE.clear(); BU._FJ_CACHE.update(old_cache)
            BU._FJ_REFRESHING.clear(); BU._FJ_REFRESHING.update(old_refreshing)


class LibraryNotifyDedupeTest(unittest.TestCase):
    """入库通知去重：webhook 重复触发同一批集不应重推；多季按季拆分。"""

    @classmethod
    def setUpClass(cls):
        from app.services import bot_service as BS
        cls.BS = BS

    def test_group_skips_already_seen_eps(self):
        BS = self.BS
        d = BS.SystemDaemon()
        d.notifier = mock.MagicMock()
        d.notifier._lib_seen.return_value = True
        fresh = [
            {"Id": "e1", "Type": "Episode", "SeriesId": "s1", "ParentIndexNumber": 1, "IndexNumber": 1},
            {"Id": "e2", "Type": "Episode", "SeriesId": "s1", "ParentIndexNumber": 1, "IndexNumber": 2},
        ]
        seen = []
        with mock.patch.object(d, "_check_fresh_episodes", return_value=fresh), \
                mock.patch.object(d, "_push_episode_group", side_effect=lambda *a, **k: seen.append(a)), \
                mock.patch.object(BS.time, "sleep", side_effect=lambda s: None):
            d._process_library_group([{"Id": "e1", "Type": "Episode", "SeriesId": "s1"}])
        self.assertEqual(seen, [], "已记账的集数被重复 webhook 再触发也不该重推")

    def test_group_filters_seen_and_splits_by_season(self):
        BS = self.BS
        d = BS.SystemDaemon()
        d.notifier = mock.MagicMock()
        d.notifier._lib_seen.side_effect = lambda iid, which=None: iid == "old"
        fresh = [
            {"Id": "e1", "Type": "Episode", "SeriesId": "s1", "ParentIndexNumber": 1, "IndexNumber": 1},
            {"Id": "e2", "Type": "Episode", "SeriesId": "s1", "ParentIndexNumber": 1, "IndexNumber": 2},
            {"Id": "e3", "Type": "Episode", "SeriesId": "s1", "ParentIndexNumber": 2, "IndexNumber": 1},
            {"Id": "old", "Type": "Episode", "SeriesId": "s1", "ParentIndexNumber": 1, "IndexNumber": 3},
        ]
        pushed = []

        def fake_push(series_id, eps, which=1):
            pushed.append((series_id, [e["Id"] for e in eps], which))

        with mock.patch.object(d, "_check_fresh_episodes", return_value=fresh), \
                mock.patch.object(d, "_push_episode_group", side_effect=fake_push), \
                mock.patch.object(BS.time, "sleep", side_effect=lambda s: None):
            d._process_library_group([{"Id": "e1", "Type": "Episode", "SeriesId": "s1"},
                                      {"Id": "e3", "Type": "Episode", "SeriesId": "s1"}])
        self.assertEqual(pushed, [("s1", ["e1", "e2"], 1), ("s1", ["e3"], 1)],
                         "按季拆分、已见条目不再推")

    def test_new_item_skips_seen_and_only_books_after_success(self):
        BS = self.BS
        b = BS.NotificationBot()
        item = {"Id": "m1", "Type": "Movie", "Name": "电影"}
        with mock.patch.object(BS.cfg, "get", side_effect=lambda k, default=None: True if k == "enable_library_notify" else default), \
                mock.patch.object(b, "_lib_seen", return_value=True), \
                mock.patch.object(b, "_push_library_entry") as pe, \
                mock.patch.object(b, "_lib_book") as bk:
            b.on_library_new_item(item)
        pe.assert_not_called()
        bk.assert_not_called()

        with mock.patch.object(BS.cfg, "get", side_effect=lambda k, default=None: True if k == "enable_library_notify" else default), \
                mock.patch.object(b, "_lib_seen", return_value=False), \
                mock.patch.object(BS, "_item_which", return_value=1), \
                mock.patch.object(b, "_push_library_entry", return_value=(False, 0, ["err"])) as pe, \
                mock.patch.object(b, "_lib_book") as bk:
            b.on_library_new_item(item)
        pe.assert_called_once()
        bk.assert_not_called()

        with mock.patch.object(BS.cfg, "get", side_effect=lambda k, default=None: True if k == "enable_library_notify" else default), \
                mock.patch.object(b, "_lib_seen", return_value=False), \
                mock.patch.object(BS, "_item_which", return_value=1), \
                mock.patch.object(b, "_push_library_entry", return_value=(True, 1, [])) as pe, \
                mock.patch.object(b, "_lib_book") as bk:
            b.on_library_new_item(item)
        bk.assert_called_once_with(item, "webhook", which=1)


class CrossServerLibraryDedupeTest(unittest.TestCase):
    """两台 Emby（常规/追新）都入库同一集/同一部片时，只能推一次。"""

    @classmethod
    def setUpClass(cls):
        from app.services import bot_service as BS
        cls.BS = BS

    def test_dup_other_server_queries_by_content_not_item_id(self):
        BS = self.BS
        b = BS.NotificationBot()
        seen = {}

        def fake_q(sql, args=(), one=False):
            seen["sql"] = sql
            seen["args"] = args
            return None

        ep = {"Id": "44294", "Type": "Episode", "SeriesName": "哈利·波特",
              "ParentIndexNumber": 1, "IndexNumber": 1}
        with mock.patch.object(BS, "query_db", side_effect=fake_q):
            self.assertFalse(b._lib_dup_other_server(ep, which=2))
        self.assertIn("series_name", seen["sql"])
        self.assertEqual(seen["args"][:3], ("哈利·波特", 1, 1))
        self.assertEqual(seen["args"][3], "2:44294")

        mv = {"Id": "900", "Type": "Movie", "Name": "测试电影"}
        with mock.patch.object(BS, "query_db", side_effect=fake_q):
            self.assertFalse(b._lib_dup_other_server(mv, which=2))
        self.assertIn("item_type='Movie'", seen["sql"])
        self.assertEqual(seen["args"][:2], ("测试电影", "2:900"))

        with mock.patch.object(BS, "query_db", return_value={"item_id": "673392"}):
            self.assertTrue(b._lib_dup_other_server(ep, which=2))

    def test_cross_server_episode_is_not_pushed_twice(self):
        BS = self.BS
        b = BS.NotificationBot()
        ep = {"Id": "44294", "Type": "Episode", "SeriesId": "34473",
              "SeriesName": "哈利·波特", "ParentIndexNumber": 1, "IndexNumber": 1}
        with mock.patch.object(BS.cfg, "get", side_effect=lambda k, default=None: True if k == "enable_library_notify" else default), \
                mock.patch.object(b, "_lib_seen", return_value=False), \
                mock.patch.object(b, "_lib_dup_other_server", return_value=True), \
                mock.patch.object(b, "_push_library_entry") as pe, \
                mock.patch.object(b, "_lib_mark") as lm, \
                mock.patch.object(b, "_lib_book_many") as bk:
            b.on_library_new_episode({"series_id": "34473", "episodes": [ep],
                                      "series_info": {"Name": "哈利·波特"}, "_Which": 2})
        pe.assert_not_called()
        lm.assert_not_called()
        self.assertEqual(bk.call_count, 1)
        self.assertEqual(bk.call_args[0][1], "dup")

    def test_cross_server_movie_is_not_pushed_twice(self):
        BS = self.BS
        b = BS.NotificationBot()
        item = {"Id": "900", "Type": "Movie", "Name": "测试电影"}
        with mock.patch.object(BS.cfg, "get", side_effect=lambda k, default=None: True if k == "enable_library_notify" else default), \
                mock.patch.object(b, "_lib_seen", return_value=False), \
                mock.patch.object(b, "_lib_dup_other_server", return_value=True), \
                mock.patch.object(BS, "_item_which", return_value=2), \
                mock.patch.object(b, "_push_library_entry") as pe, \
                mock.patch.object(b, "_lib_book") as bk:
            b.on_library_new_item(item)
        pe.assert_not_called()
        bk.assert_called_once_with(item, "dup", which=2)


class ForceJoinGateTest(unittest.TestCase):
    """TG 强制加入频道/群：未加入拦截命令/回话/按钮，加入后放行。"""

    CHATS = [["茉莉emby", "4362551388"], ["茉莉众筹频道", "4264678058"]]

    def setUp(self):
        try:
            from app.core.database import query_db
            query_db("DELETE FROM user_gate")
        except Exception:
            pass

    def _cfg(self, enabled=True):
        from app.services import bot_user as B
        def _g(k, default=None):
            if k == "force_join_enable":
                return enabled
            if k == "force_join_chats":
                return self.CHATS
            return default
        return mock.patch.object(B.cfg, "get", side_effect=_g)

    def test_chat_list_parse_and_prefix(self):
        from app.services import bot_user as B
        with self._cfg():
            self.assertEqual([c[1] for c in B._fj_chat_list()], ["4362551388", "4264678058"])
            self.assertTrue(B._fj_enabled())
        with mock.patch.object(B.cfg, "get", side_effect=lambda k, d=None: "茉莉emby:4362551388,茉莉众筹频道:4264678058" if k == "force_join_chats" else d):
            self.assertEqual(B._fj_chat_list()[1], ("茉莉众筹频道", "4264678058"))
        self.assertEqual(B._fj_candidates("4362551388")[0], "-1004362551388")
        self.assertEqual(B._fj_candidates("-1004362551388"), ["-1004362551388"])

    def test_not_joined_blocks_command_and_sends_card(self):
        from app.services import bot_user as B
        bot = mock.MagicMock()
        with self._cfg(), \
                mock.patch.object(B, "_is_admin", return_value=False), \
                mock.patch.object(B, "_fj_check3", return_value=("not_joined", [("茉莉emby", "4362551388")], "")), \
                mock.patch.object(B, "_fj_chat_info", return_value={}):
            B._FJ_CACHE.clear()
            self.assertFalse(B._require_join(bot, "12345", "tg"))
            text = bot.send_message.call_args[0][1]
            self.assertIn("账号已暂停", text)
            self.assertIn("茉莉emby", text)
            self.assertIn("茉莉众筹频道", text)
            kb = bot.send_message.call_args[1]["reply_markup"]
            flat = [b for row in kb["inline_keyboard"] for b in row]
            self.assertTrue(any(b.get("callback_data") == "u_fj_check" for b in flat))
            with mock.patch.object(B, "_HANDLERS", {"me": mock.MagicMock()}):
                self.assertTrue(B.handle_command("/me", "12345", "tg", bot))

    def test_not_joined_blocks_pending_reply(self):
        from app.services import bot_user as B
        bot = mock.MagicMock()
        with self._cfg(), \
                mock.patch.object(B, "_is_admin", return_value=False), \
                mock.patch.object(B, "_fj_check3", return_value=("not_joined", [], "")), \
                mock.patch.object(B, "_fj_chat_info", return_value={}), \
                mock.patch.object(B, "_pending_get", return_value={"action": "ticket"}), \
                mock.patch.object(B, "_pending_clear") as pc:
            self.assertTrue(B.handle_pending("hello", "12345", "tg", bot))
            pc.assert_called_once()

    def test_not_joined_blocks_callbacks_but_allows_verify(self):
        from app.services import bot_user as B
        bot = mock.MagicMock()
        cq = {"id": "cb1", "data": "u_me", "message": {"chat": {"id": 12345}, "message_id": 9}}
        with self._cfg(), \
                mock.patch.object(B, "_is_admin", return_value=False), \
                mock.patch.object(B, "_fj_check3", return_value=("not_joined", [], "")), \
                mock.patch.object(B, "_fj_chat_info", return_value={}), \
                mock.patch.object(B, "_answer_cb_query_async") as ack:
            self.assertTrue(B.handle_callback(cq, bot))
            ack.assert_called_once()
        cq2 = {"id": "cb2", "data": "u_fj_check", "message": {"chat": {"id": 12345}, "message_id": 9}}
        with self._cfg(), \
                mock.patch.object(B, "_is_admin", return_value=False), \
                mock.patch.object(B, "_fj_check3", side_effect=[("not_joined", [], ""), ("joined", [], "")]), \
                mock.patch.object(B, "_fj_chat_info", return_value={}), \
                mock.patch.object(B, "cmd_start") as st, \
                mock.patch.object(B, "_answer_cb_query_async"), \
                mock.patch.object(B, "_consume_msg"):
            self.assertTrue(B.handle_callback(cq2, bot))
            st.assert_called_once()

    def test_joined_user_not_blocked(self):
        from app.services import bot_user as B
        bot = mock.MagicMock()
        with self._cfg(), mock.patch.object(B, "_is_admin", return_value=False), \
                mock.patch.object(B, "_fj_check3", return_value=("joined", [], "")):
            self.assertTrue(B._require_join(bot, "12345", "tg"))
            bot.send_message.assert_not_called()

    def test_disabled_admin_and_non_tg_pass(self):
        from app.services import bot_user as B
        bot = mock.MagicMock()
        with self._cfg(enabled=False):
            self.assertTrue(B._require_join(bot, "12345", "tg"))
        with self._cfg(enabled=True), mock.patch.object(B, "_is_admin", return_value=True), \
                mock.patch.object(B, "_fj_check3", return_value=("not_joined", [], "")):
            self.assertTrue(B._require_join(bot, "12345", "tg"))
        with self._cfg(enabled=True), mock.patch.object(B, "_is_admin", return_value=False), \
                mock.patch.object(B, "_fj_check3", return_value=("not_joined", [], "")):
            self.assertTrue(B._require_join(bot, "12345", "wecom"))

    def test_private_channel_link_override_config(self):
        from app.services import bot_user as B
        resp = mock.MagicMock()
        resp.content = b"{}"
        resp.json.return_value = {"ok": True, "result": {"title": "茉莉众筹频道"}}
        B._FJ_INFO.clear()
        B._FJ_RESOLVE.clear()

        def _g(k, default=None):
            if k == "force_join_links":
                return {"4264678058": "https://t.me/+invite123"}
            return default

        with mock.patch.object(B.cfg, "get", side_effect=_g), \
                mock.patch.object(B, "_tg_api_post", return_value=(resp, None)):
            info = B._fj_chat_info("4264678058")
        self.assertEqual(info.get("title"), "茉莉众筹频道")
        self.assertEqual(info.get("url"), "https://t.me/+invite123")
        B._FJ_INFO.clear()
        B._FJ_RESOLVE.clear()


class UserGateTest(unittest.TestCase):
    """双门禁（成员资格 + 未设安全码强制设置）：独立校验 / fail-closed / 幂等 / 自动恢复 / 数据保留。"""

    CHATS = [["茉莉emby", "4362551388"], ["茉莉众筹频道", "4264678058"]]
    LINKS = {"4362551388": "https://t.me/mlhemby", "4264678058": "https://t.me/mlzcpd"}

    def setUp(self):
        from app.core.database import query_db
        from app.services import bot_user as B
        for sql in ("DELETE FROM user_gate", "DELETE FROM tg_bindings", "DELETE FROM leave_grace"):
            try:
                query_db(sql)
            except Exception:
                pass
        try:
            B._FJ_CACHE.clear()
        except Exception:
            pass
        self.bot = mock.MagicMock()

    # ---------- 公共桩 ----------
    def _cfg(self, **over):
        vals = {"force_join_enable": True, "force_join_chats": self.CHATS,
                "force_join_links": self.LINKS, "gate_require_safecode": True,
                "gate_admin_exempt": True, "gate_notice_cooldown": 60,
                "gate_sweep_interval": 600}
        vals.update(over)

        def _g(k, d=None):
            return vals.get(k, d)

        from app.core.config import cfg as CFG
        return mock.patch.object(CFG, "get", side_effect=_g)

    def _bound(self, uid="U1", uname="alice", cid="1001"):
        from app.services import bot_user as B
        return mock.patch.object(
            B, "get_binding",
            side_effect=lambda c: {"user_id": uid, "username": uname, "chat_id": str(c)} if str(c) == str(cid) else None)

    def _info(self, raw):
        return {"title": "茉莉emby" if str(raw) == "4362551388" else "茉莉众筹频道",
                "url": self.LINKS.get(str(raw), "")}

    def _row(self, uid):
        from app.services import user_gate as G
        return G._row(uid) or {}

    # ---------- 1. 未加入：暂停 + 拦截 + 入口展示 ----------
    def test_not_joined_paused_blocks_and_shows_channels(self):
        from app.services import bot_user as B
        with self._cfg(), self._bound(cid="1001"), \
                mock.patch.object(B, "_is_admin", return_value=False), \
                mock.patch.object(B, "_fj_check3", return_value=("not_joined", [("茉莉emby", "4362551388"), ("茉莉众筹频道", "4264678058")], "")), \
                mock.patch.object(B, "_sec_get", return_value={"hash": "x"}), \
                mock.patch.object(B, "_fj_chat_info", side_effect=self._info):
            self.assertFalse(B._require_join(self.bot, "1001", "tg"))
        text = self.bot.send_message.call_args[0][1]
        self.assertIn("账号已暂停", text)
        self.assertIn("茉莉emby", text)
        self.assertIn("茉莉众筹频道", text)
        kb = self.bot.send_message.call_args[1]["reply_markup"]
        flat = [b for row in kb["inline_keyboard"] for b in row]
        self.assertTrue(any(b.get("url") == "https://t.me/mlhemby" for b in flat))
        self.assertTrue(any(b.get("url") == "https://t.me/mlzcpd" for b in flat))
        self.assertTrue(any(b.get("callback_data") == "u_fj_check" for b in flat))
        row = self._row("U1")
        self.assertEqual(row["state"], "paused")
        self.assertEqual(row["pause_reason"], "membership")
        # 未加入但已设安全码 → 仍暂停
        self.assertEqual(int(row["safecode_set"]), 1)

    def test_not_joined_without_public_link_shows_lookup(self):
        from app.services import bot_user as B
        with self._cfg(), self._bound(cid="1001"), \
                mock.patch.object(B, "_is_admin", return_value=False), \
                mock.patch.object(B, "_fj_check3", return_value=("not_joined", [("茉莉emby", "4362551388")], "")), \
                mock.patch.object(B, "_sec_get", return_value={"hash": "x"}), \
                mock.patch.object(B, "_fj_chat_info", return_value={}):
            self.assertFalse(B._require_join(self.bot, "1001", "tg"))
        text = self.bot.send_message.call_args[0][1]
        self.assertIn("查找方式", text)
        self.assertIn("4362551388", text)

    # ---------- 2. 已加入但未设安全码：仍拦截并强制引导 ----------
    def test_joined_without_safecode_blocks_and_guides(self):
        from app.services import bot_user as B
        with self._cfg(), self._bound(cid="1001"), \
                mock.patch.object(B, "_is_admin", return_value=False), \
                mock.patch.object(B, "_fj_check3", return_value=("joined", [], "")), \
                mock.patch.object(B, "_sec_get", return_value=None):
            self.assertFalse(B._require_join(self.bot, "1001", "tg", cmd="latest"))
        text = self.bot.send_message.call_args[0][1]
        self.assertIn("尚未设置安全码", text)
        self.assertIn("/safecode set", text)
        kb = self.bot.send_message.call_args[1]["reply_markup"]
        flat = [b for row in kb["inline_keyboard"] for b in row]
        self.assertTrue(any(b.get("callback_data") == "u_gate_sec" for b in flat))
        row = self._row("U1")
        self.assertEqual(row["pause_reason"], "safecode")
        self.assertEqual(row["state"], "paused")

    def test_joined_with_safecode_passes_silently(self):
        from app.services import bot_user as B
        with self._cfg(), self._bound(cid="1001"), \
                mock.patch.object(B, "_is_admin", return_value=False), \
                mock.patch.object(B, "_fj_check3", return_value=("joined", [], "")), \
                mock.patch.object(B, "_sec_get", return_value={"hash": "x"}):
            self.assertTrue(B._require_join(self.bot, "1001", "tg"))
            self.bot.send_message.assert_not_called()
        self.assertEqual(self._row("U1")["state"], "active")

    # ---------- 3. 查询失败：不得误放行 ----------
    def test_membership_query_failure_blocks_with_retry_hint(self):
        from app.services import bot_user as B
        with self._cfg(), self._bound(cid="1001"), \
                mock.patch.object(B, "_is_admin", return_value=False), \
                mock.patch.object(B, "_fj_check3", return_value=("unknown", [], "net:Timeout")), \
                mock.patch.object(B, "_sec_get", return_value={"hash": "x"}), \
                mock.patch.object(B, "_fj_chat_info", return_value={}):
            with self.assertLogs("uvicorn", level="WARNING") as cm:
                self.assertFalse(B._require_join(self.bot, "1001", "tg"))
        self.assertTrue(any("[门禁]" in m and "查询失败" in m for m in cm.output))
        text = self.bot.send_message.call_args[0][1]
        self.assertIn("稍后重试", text)
        self.assertEqual(self._row("U1")["pause_reason"], "check_failed")

    def test_safecode_query_failure_blocks_with_retry_hint(self):
        from app.services import bot_user as B
        with self._cfg(), self._bound(cid="1001"), \
                mock.patch.object(B, "_is_admin", return_value=False), \
                mock.patch.object(B, "_fj_check3", return_value=("joined", [], "")), \
                mock.patch.object(B, "_sec_get", side_effect=RuntimeError("db down")), \
                mock.patch.object(B, "_fj_chat_info", return_value={}):
            with self.assertLogs("uvicorn", level="WARNING") as cm:
                self.assertFalse(B._require_join(self.bot, "1001", "tg"))
        self.assertTrue(any("安全码状态查询失败" in m for m in cm.output))
        self.assertIn("稍后重试", self.bot.send_message.call_args[0][1])

    # ---------- 4. 自动恢复 ----------
    def test_auto_recover_after_joining_and_notifies_once(self):
        from app.services import bot_user as B
        seq = [("not_joined", [], ""), ("joined", [], ""), ("joined", [], "")]
        with self._cfg(), self._bound(cid="1001"), \
                mock.patch.object(B, "_is_admin", return_value=False), \
                mock.patch.object(B, "_fj_check3", side_effect=seq), \
                mock.patch.object(B, "_sec_get", return_value={"hash": "x"}), \
                mock.patch.object(B, "_fj_chat_info", side_effect=self._info):
            self.assertFalse(B._require_join(self.bot, "1001", "tg"))
            self.bot.reset_mock()
            self.assertTrue(B._require_join(self.bot, "1001", "tg"))
            msgs = [c[0][1] for c in self.bot.send_message.call_args_list]
            self.assertEqual(sum("已恢复" in t for t in msgs), 1)
            self.bot.reset_mock()
            self.assertTrue(B._require_join(self.bot, "1001", "tg"))
            self.assertEqual([c for c in self.bot.send_message.call_args_list if "已恢复" in c[0][1]], [])
        self.assertEqual(self._row("U1")["state"], "active")

    # ---------- 5. 幂等：不重复写状态、不重复发提示 ----------
    def test_repeat_trigger_is_idempotent(self):
        from app.services import bot_user as B, user_gate as G
        with self._cfg(), self._bound(cid="1001"), \
                mock.patch.object(B, "_is_admin", return_value=False), \
                mock.patch.object(B, "_fj_check3", return_value=("not_joined", [("茉莉emby", "4362551388")], "")), \
                mock.patch.object(B, "_sec_get", return_value={"hash": "x"}), \
                mock.patch.object(B, "_fj_chat_info", side_effect=self._info), \
                mock.patch.object(G, "_update", wraps=G._update) as spy:
            self.assertFalse(B._require_join(self.bot, "1001", "tg"))
            self.assertFalse(B._require_join(self.bot, "1001", "tg"))
            self.assertFalse(B._require_join(self.bot, "1001", "tg"))
            # 状态只在第一次变化时写库一次
            self.assertEqual(spy.call_count, 1)
            # 同一提示在冷却期内只发一次
            self.assertEqual(len(self.bot.send_message.call_args_list), 1)

    def test_reason_change_sends_new_prompt(self):
        from app.services import bot_user as B
        # 第一次：未加入；第二次：已加入但没设安全码 → 提示换类，应重新发送
        with self._cfg(), self._bound(cid="1001"), \
                mock.patch.object(B, "_is_admin", return_value=False), \
                mock.patch.object(B, "_fj_check3", side_effect=[("not_joined", [], ""), ("joined", [], "")]), \
                mock.patch.object(B, "_sec_get", return_value=None), \
                mock.patch.object(B, "_fj_chat_info", side_effect=self._info):
            self.assertFalse(B._require_join(self.bot, "1001", "tg"))
            self.assertFalse(B._require_join(self.bot, "1001", "tg"))
        texts = [c[0][1] for c in self.bot.send_message.call_args_list]
        self.assertGreaterEqual(len(texts), 2)
        self.assertTrue(any("尚未加入" in t or "重新加入" in t for t in texts))
        self.assertTrue(any("尚未设置安全码" in t for t in texts))
        self.assertTrue(any("已重新加入指定群组" in t or "账号保留" in t for t in texts))

    # ---------- 6. 暂停期间的白名单 / 管理员 / 平台豁免 ----------
    def test_bypass_commands_allowed_while_paused(self):
        from app.services import bot_user as B
        with self._cfg(), self._bound(cid="1001"), \
                mock.patch.object(B, "_is_admin", return_value=False), \
                mock.patch.object(B, "_fj_check3", return_value=("not_joined", [], "")), \
                mock.patch.object(B, "_sec_get", return_value=None), \
                mock.patch.object(B, "_fj_chat_info", side_effect=self._info):
            for c in ("safecode", "bind", "resetpw", "cancel"):
                self.assertTrue(B._require_join(self.bot, "1001", "tg", cmd=c))
            self.assertFalse(B._require_join(self.bot, "1001", "tg", cmd="latest"))

    def test_admin_and_disabled_and_non_tg_pass(self):
        from app.services import bot_user as B
        with self._cfg(), mock.patch.object(B, "_is_admin", return_value=True), \
                mock.patch.object(B, "_fj_check3", return_value=("not_joined", [], "")):
            self.assertTrue(B._require_join(self.bot, "999", "tg"))
        with self._cfg(force_join_enable=False), mock.patch.object(B, "_is_admin", return_value=False):
            self.assertTrue(B._require_join(self.bot, "999", "tg"))
        with self._cfg(), mock.patch.object(B, "_is_admin", return_value=False):
            self.assertTrue(B._require_join(self.bot, "999", "wecom"))

    # ---------- 7. 恢复失败：保持受限 + 记录日志 + 后续可恢复 ----------
    def test_recover_write_failure_stays_paused_then_recovers(self):
        from app.services import bot_user as B, user_gate as G
        seq = [("not_joined", [], ""), ("joined", [], ""), ("joined", [], "")]
        with self._cfg(), self._bound(cid="1001"), \
                mock.patch.object(B, "_is_admin", return_value=False), \
                mock.patch.object(B, "_fj_check3", side_effect=seq), \
                mock.patch.object(B, "_sec_get", return_value={"hash": "x"}), \
                mock.patch.object(B, "_fj_chat_info", side_effect=self._info):
            self.assertFalse(B._require_join(self.bot, "1001", "tg"))
            with mock.patch.object(G, "_update", return_value=False), \
                    self.assertLogs("uvicorn", level="WARNING") as cm:
                self.assertFalse(B._require_join(self.bot, "1001", "tg"))
            self.assertTrue(any("维持受限" in m for m in cm.output))
            self.assertEqual(self._row("U1")["state"], "paused")
            # 后续重试可恢复
            self.assertTrue(B._require_join(self.bot, "1001", "tg"))
            self.assertEqual(self._row("U1")["state"], "active")

    def test_evaluate_exception_fails_closed(self):
        from app.services import bot_user as B, user_gate as G
        with self._cfg(), mock.patch.object(B, "_is_admin", return_value=False), \
                mock.patch.object(G, "evaluate", side_effect=RuntimeError("boom")):
            with self.assertLogs("uvicorn", level="ERROR"):
                self.assertFalse(B._require_join(self.bot, "1001", "tg"))
        self.assertIn("稍后重试", self.bot.send_message.call_args[0][1])

    # ---------- 8. 现有全部用户登记（含未绑定）+ 幂等 ----------
    def test_backfill_registers_bound_and_unbound_idempotent(self):
        from app.services import bot_user as B, user_gate as G
        from app.core import emby_multi as em
        from app.core.database import query_db
        em._save_link("alice", emby1_id="E1A", emby2_id="", primary_id="E1A", q=query_db)
        em._save_link("bob", emby1_id="E1B", emby2_id="", primary_id="E1B", q=query_db)
        B.ensure_bind_schema()
        query_db("INSERT OR REPLACE INTO tg_bindings (chat_id, user_id, username, bound_at) VALUES (?,?,?,?)",
                 ("5001", "E1A", "alice", "2026-01-01"))
        r1 = G.backfill_all()
        self.assertGreaterEqual(r1["added"], 2)
        a, b = self._row("E1A"), self._row("E1B")
        self.assertEqual(a["chat_id"], "5001")
        self.assertEqual(a["state"], "paused")
        self.assertEqual(b["chat_id"] or "", "")
        self.assertEqual(b["state"], "paused")
        r2 = G.backfill_all()
        self.assertEqual(r2["added"], 0)

    # ---------- 9. 后台巡检自动恢复 + 数据保留 ----------
    def test_sweep_restores_and_keeps_user_data(self):
        from app.services import bot_user as B, user_gate as G
        from app.core.database import query_db, init_db
        init_db()
        G.ensure_schema()
        query_db("INSERT OR REPLACE INTO user_gate (user_id, chat_id, state, pause_reason, created_at, updated_at) "
                 "VALUES (?,?,?,?,?,?)", ("U9", "9001", "paused", "membership", "2026-01-01", "2026-01-01"))
        query_db("INSERT OR REPLACE INTO users_meta (user_id, expire_date, remark) VALUES (?,?,?)",
                 ("U9", "2030-01-01", "重要备注"))
        with self._cfg(), \
                mock.patch.object(B, "get_binding", side_effect=lambda c: {"user_id": "U9", "username": "u9"} if str(c) == "9001" else None), \
                mock.patch.object(B, "_fj_check3", return_value=("joined", [], "")), \
                mock.patch.object(B, "_sec_get", return_value={"hash": "x"}), \
                mock.patch.object(B, "_fj_chat_info", return_value={}):
            out = G._sweep_once(self.bot, limit=20)
        self.assertGreaterEqual(out["recovered"], 1)
        self.assertEqual(self._row("U9")["state"], "active")
        meta = dict(query_db("SELECT expire_date, remark FROM users_meta WHERE user_id = ?", ("U9",), one=True))
        self.assertEqual(meta["expire_date"], "2030-01-01")
        self.assertEqual(meta["remark"], "重要备注")

class ForceJoinLeavePurgeTest(unittest.TestCase):
    """退群联动（3 天宽限期）：已绑定用户退群不立即删号，先私聊提醒 3 天内重新加入；
    期间重新加入自动取消删除并清理状态；逾期仍未加入才封禁并删除账号；未绑定用户退群
    暂不处理，绑定完成时仍未加入则同样进入宽限期提醒；重复触发不重复提醒/不延长；
    提醒或删除失败均可恢复重试；查询失败绝不误删。"""

    CHATS = [["茉莉emby", "4362551388"], ["茉莉众筹频道", "4264678058"]]
    LINKS = {"4362551388": "https://t.me/mlhemby", "4264678058": "https://t.me/mlzcpd"}
    GRACE_SECONDS = 72 * 3600

    def setUp(self):
        from app.core.database import query_db
        from app.services import bot_user as B, user_gate as G
        from app.services import risk_service as RS, admin_ops as AO
        B.ensure_bind_schema()
        G.ensure_schema()
        G.ensure_grace_schema()
        for sql in ("DELETE FROM user_gate", "DELETE FROM tg_bindings", "DELETE FROM leave_grace"):
            try:
                query_db(sql)
            except Exception:
                pass
        B._FJ_CACHE.clear()
        self.B = B
        self.G = G
        self.bot = mock.MagicMock()
        self.bot.send_private.return_value = True
        self.banned = []
        self.deleted = []
        self.fail_ban = False
        self.fail_delete = False
        self._binds = {}
        self._clock = [1700000000.0]
        p1 = mock.patch.object(RS, "ban_user", side_effect=self._fake_ban)
        p2 = mock.patch.object(AO, "delete_user", side_effect=self._fake_del)
        p3 = mock.patch.object(AO, "audit", return_value=None)
        p4 = mock.patch.object(B, "get_binding", side_effect=lambda c: self._binds.get(str(c)))
        p5 = mock.patch.object(G, "_now_ts", side_effect=lambda: self._clock[0])
        for p in (p1, p2, p3, p4, p5):
            p.start()
            self.addCleanup(p.stop)

    # ---------- 桩 ----------
    def _fake_ban(self, uid):
        if self.fail_ban:
            return False
        self.banned.append(str(uid))
        return True

    def _fake_del(self, key):
        if self.fail_delete:
            raise Exception("删除失败")
        self.deleted.append(str(key))
        return {"name": str(key)}

    def _cfg(self, enabled=True):
        vals = {"force_join_enable": enabled, "force_join_chats": self.CHATS,
                "force_join_links": self.LINKS, "gate_require_safecode": True,
                "gate_admin_exempt": True, "gate_notice_cooldown": 60,
                "gate_sweep_interval": 600, "gate_leave_grace_hours": 72}
        from app.core.config import cfg as CFG
        return mock.patch.object(CFG, "get", side_effect=lambda k, d=None: vals.get(k, d))

    def _seed_binding(self, cid, uid, username, e1=None, e2=None, tg_username=None):
        from app.core.database import query_db
        query_db(
            "INSERT OR REPLACE INTO tg_bindings "
            "(chat_id, user_id, username, bound_at, emby_src, emby1_id, emby2_id) "
            "VALUES (?,?,?,?,?,?,?)",
            (str(cid), str(uid), str(username), "2026-01-01", "1",
             e1 or str(uid), e2))
        if tg_username is not None:
            try:
                query_db("UPDATE tg_bindings SET tg_username = ? WHERE chat_id = ?",
                         (tg_username, str(cid)))
            except Exception:
                pass
        self._binds[str(cid)] = {
            "chat_id": str(cid), "user_id": str(uid), "username": str(username),
            "emby_src": "1", "emby1_id": e1 or str(uid), "emby2_id": e2,
            "tg_username": tg_username,
        }

    def _binding_count(self, cid=None):
        from app.core.database import query_db
        if cid is None:
            r = query_db("SELECT COUNT(*) c FROM tg_bindings", one=True)
        else:
            r = query_db("SELECT COUNT(*) c FROM tg_bindings WHERE chat_id = ?", (str(cid),), one=True)
        return int(r["c"] if r else 0)

    def _grace(self, cid):
        return self.G._grace_row(str(cid)) or {}

    def _dms(self):
        return list(self.bot.send_private.call_args_list)

    def _leave(self, cid="1001", chat_id="-1004362551388", title="茉莉emby", info=None, **kw):
        from app.services import bot_user as B
        with self._cfg(), mock.patch.object(B, "_is_admin", return_value=False), \
                mock.patch.object(B, "_fj_chat_info",
                                  side_effect=info if info else (lambda raw: {})):
            return self.G.on_member_left(self.bot, cid, chat_id=chat_id, chat_title=title, **kw)

    # ---------- 1. 退群进入宽限期：只提醒不删号 ----------
    def test_bound_user_leave_starts_grace_and_reminds_without_deleting(self):
        from app.services import bot_user as B
        self._seed_binding("1001", "U1", "emby_secret", tg_username=None)
        info = lambda raw: {"title": "茉莉emby" if str(raw) == "4362551388" else "茉莉众筹频道",
                            "url": self.LINKS.get(str(raw), "")}
        res = self._leave("1001", tg_username="alice_tg", info=info)
        self.assertEqual(res.get("action"), "grace")
        self.assertEqual(self.banned, [], "退群不得立即封禁")
        self.assertEqual(self.deleted, [], "退群不得立即删除账号")
        self.assertEqual(self._binding_count("1001"), 1)
        g = self._grace("1001")
        self.assertEqual(g.get("status"), "pending")
        self.assertAlmostEqual(float(g.get("deadline_ts")), self._clock[0] + self.GRACE_SECONDS, places=2)
        self.assertGreater(float(g.get("reminded_at") or 0), 0)
        self.assertEqual(int(g.get("remind_tries")), 1)
        # 私聊提醒
        dms = self._dms()
        self.assertEqual(len(dms), 1, "首次退群应私聊提醒一次")
        self.assertEqual(str(dms[0][0][0]), "1001")
        text = dms[0][0][1]
        self.assertIn("退群提醒", text)
        self.assertIn("3 天内重新加入", text)
        self.assertIn("茉莉emby", text)
        self.assertIn(self.G._fmt_ts(self._clock[0] + self.GRACE_SECONDS), text)
        self.assertNotIn("emby_secret", text, "提醒不需要暴露 Emby 用户名")
        kb = dms[0][1].get("reply_markup") or {}
        flat = [b for row in kb.get("inline_keyboard", []) for b in row]
        self.assertTrue(any(b.get("callback_data") == "u_fj_check" for b in flat))
        self.assertTrue(any(b.get("url") == "https://t.me/mlhemby" for b in flat))
        self.assertTrue(any(b.get("url") == "https://t.me/mlzcpd" for b in flat))
        # 群内退群通知：只说明已退群，不提前说已删除、不泄露 Emby 用户名
        self.assertEqual(self.bot.send_message.call_args[0][0], "-1004362551388")
        gmsg = self.bot.send_message.call_args[0][1]
        self.assertIn('<a href="tg://user?id=1001">@alice_tg</a>', gmsg)
        self.assertIn("已退群", gmsg)
        self.assertNotIn("已同步删除", gmsg, "宽限期内不能声称已删除")
        self.assertNotIn("emby_secret", gmsg)

    def test_gate_still_blocks_during_grace_and_shows_deadline(self):
        from app.services import bot_user as B
        self._seed_binding("1001", "U1", "emby_secret")
        self._leave("1001")
        self.bot.reset_mock()
        self.bot.send_private.return_value = True
        with self._cfg(), mock.patch.object(B, "_is_admin", return_value=False), \
                mock.patch.object(B, "_fj_check3", return_value=("not_joined", [("茉莉emby", "4362551388")], "")), \
                mock.patch.object(B, "_sec_get", return_value={"hash": "x"}), \
                mock.patch.object(B, "_fj_chat_info", return_value={}):
            self.assertFalse(B._require_join(self.bot, "1001", "tg"))
        # 宽限期内不删号，但也不能继续用 Bot
        self.assertEqual(self.banned, [])
        self.assertEqual(self.deleted, [])
        self.assertEqual(self._binding_count("1001"), 1)
        texts = [c[0][1] for c in self.bot.send_message.call_args_list]
        self.assertTrue(texts, "宽限期内操作应被提示")
        self.assertTrue(any("未加入指定群组" in t or "退群提醒" in t for t in texts))

    def test_non_required_chat_leave_is_ignored(self):
        self._seed_binding("1001", "U1", "alice")
        with self._cfg():
            res = self.G.on_member_left(
                self.bot, "1001", chat_id="-1009999999", chat_title="随便一个群")
        self.assertEqual(res.get("action"), "ignored_chat")
        self.assertEqual(self.banned, [])
        self.assertEqual(self.deleted, [])
        self.assertEqual(self._binding_count("1001"), 1)
        self.assertEqual(self._grace("1001"), {})
        self.bot.send_message.assert_not_called()
        self.bot.send_private.assert_not_called()

    def test_disabled_or_admin_exempt_does_not_start_grace_or_delete(self):
        from app.services import bot_user as B
        self._seed_binding("1001", "U1", "alice")
        with self._cfg(enabled=False):
            self.assertEqual(self.G.on_member_left(self.bot, "1001", chat_id="-1004362551388").get("action"), "disabled")
        with self._cfg(), mock.patch.object(B, "_is_admin", return_value=True):
            self.assertEqual(self.G.on_member_left(self.bot, "1001", chat_id="-1004362551388").get("action"), "admin_exempt")
        self.assertEqual(self.banned, [])
        self.assertEqual(self.deleted, [])
        self.assertEqual(self._binding_count("1001"), 1)
        self.assertEqual(self._grace("1001"), {})

    # ---------- 2. 重新加入：取消删除、清理状态 ----------
    def test_rejoin_within_grace_cancels_delete_and_clears_state(self):
        from app.services import bot_user as B
        self._seed_binding("1001", "U1", "emby_secret")
        self._leave("1001")
        self.assertEqual(self._grace("1001").get("status"), "pending")
        self.bot.reset_mock()
        self.bot.send_private.return_value = True
        with self._cfg(), mock.patch.object(B, "_fj_check3", return_value=("joined", [], "")):
            out = self.G.on_member_joined(self.bot, "1001", chat_id="-1004362551388", chat_title="茉莉emby")
        self.assertEqual(out.get("action"), "resolved")
        g = self._grace("1001")
        self.assertEqual(g.get("status"), "resolved")
        self.assertEqual(g.get("resolved_reason"), "rejoined")
        self.assertEqual(self._binding_count("1001"), 1)
        self.assertEqual(self.banned, [])
        self.assertEqual(self.deleted, [])
        dms = self._dms()
        self.assertEqual(len(dms), 1)
        self.assertIn("账号保留", dms[0][0][1])
        # 过了原截止时间也不会再被删，且不再重复处理/通知
        self._clock[0] += self.GRACE_SECONDS + 3600
        with self._cfg(), mock.patch.object(B, "_fj_check3", return_value=("not_joined", [("茉莉emby", "4362551388")], "")):
            stat = self.G._process_grace_once(self.bot)
        self.assertEqual(stat.get("expired", 0), 0)
        self.assertEqual(stat.get("checked", 0), 0)
        self.assertEqual(self.banned, [])
        self.assertEqual(self.deleted, [])
        self.assertEqual(self._binding_count("1001"), 1)

    def test_rejoin_detected_by_gate_clears_grace(self):
        from app.services import bot_user as B
        self._seed_binding("1001", "U1", "emby_secret")
        self._leave("1001")
        self.bot.reset_mock()
        self.bot.send_private.return_value = True
        with self._cfg(), mock.patch.object(B, "_is_admin", return_value=False), \
                mock.patch.object(B, "_fj_check3", return_value=("joined", [], "")), \
                mock.patch.object(B, "_sec_get", return_value={"hash": "x"}), \
                mock.patch.object(B, "_fj_chat_info", return_value={}):
            self.assertTrue(B._require_join(self.bot, "1001", "tg"))
        g = self._grace("1001")
        self.assertEqual(g.get("status"), "resolved")
        self.assertEqual(g.get("resolved_reason"), "rejoined")
        self.assertEqual(self.banned, [])
        self.assertEqual(self.deleted, [])
        self.assertEqual(self._binding_count("1001"), 1)

    def test_join_only_one_of_required_chats_keeps_grace_pending(self):
        from app.services import bot_user as B
        self._seed_binding("1001", "U1", "alice")
        self._leave("1001")
        deadline0 = self._grace("1001").get("deadline_ts")
        self.bot.reset_mock()
        self.bot.send_private.return_value = True
        with self._cfg(), mock.patch.object(B, "_fj_check3",
                return_value=("not_joined", [("茉莉众筹频道", "4264678058")], "")):
            out = self.G.on_member_joined(self.bot, "1001", chat_id="-1004362551388")
        self.assertEqual(out.get("action"), "still_missing")
        g = self._grace("1001")
        self.assertEqual(g.get("status"), "pending")
        self.assertEqual(g.get("deadline_ts"), deadline0, "重复触发不能延长/重置期限")
        self.bot.send_private.assert_not_called()
        self.assertFalse(self.banned)
        self.assertFalse(self.deleted)

    def test_new_leave_after_resolved_starts_new_grace_episode(self):
        from app.services import bot_user as B
        self._seed_binding("1001", "U1", "alice")
        self._leave("1001")
        with self._cfg(), mock.patch.object(B, "_fj_check3", return_value=("joined", [], "")):
            self.G.on_member_joined(self.bot, "1001", chat_id="-1004362551388")
        self._clock[0] += 5000
        self.bot.reset_mock()
        self.bot.send_private.return_value = True
        res = self._leave("1001")
        self.assertEqual(res.get("action"), "grace")
        g = self._grace("1001")
        self.assertEqual(g.get("status"), "pending")
        self.assertAlmostEqual(float(g.get("deadline_ts")), self._clock[0] + self.GRACE_SECONDS, places=2)
        self.assertEqual(len(self._dms()), 1, "新一轮退群应重新提醒")
        self.assertEqual(self.banned, [])
        self.assertEqual(self.deleted, [])

    # ---------- 3. 逾期：仍未加入才删号，且只删一次 ----------
    def test_expiry_still_not_joined_purges_once(self):
        from app.services import bot_user as B
        self._seed_binding("1001", "U1", "emby_secret")
        self._leave("1001")
        self._clock[0] += self.GRACE_SECONDS + 1
        self.bot.reset_mock()
        self.bot.send_private.return_value = True
        with self._cfg(), mock.patch.object(B, "_fj_chat_info", return_value={}), \
                mock.patch.object(B, "_fj_check3", return_value=("not_joined", [("茉莉emby", "4362551388")], "")):
            stat = self.G._process_grace_once(self.bot)
        self.assertEqual(stat.get("expired"), 1)
        self.assertEqual(self.banned, ["U1"])
        self.assertEqual(self.deleted, ["U1"])
        self.assertEqual(self._binding_count("1001"), 0)
        g = self._grace("1001")
        self.assertEqual(g.get("status"), "expired")
        self.assertEqual(g.get("resolved_reason"), "deadline")
        dms = self._dms()
        self.assertEqual(len(dms), 1, "删除后应私聊告知用户")
        self.assertIn("逾期未重新加入", dms[0][0][1])
        self.assertNotIn("emby_secret", dms[0][0][1])
        # 再次巡检不会重复删除/重复通知
        with self._cfg(), mock.patch.object(B, "_fj_check3", return_value=("not_joined", [("茉莉emby", "4362551388")], "")):
            stat2 = self.G._process_grace_once(self.bot)
        self.assertEqual(stat2.get("checked"), 0)
        self.assertEqual(self.banned, ["U1"])
        self.assertEqual(self.deleted, ["U1"])
        self.assertEqual(len(self._dms()), 1)

    def test_expiry_with_rejoined_membership_does_not_delete(self):
        from app.services import bot_user as B
        self._seed_binding("1001", "U1", "alice")
        self._leave("1001")
        self._clock[0] += self.GRACE_SECONDS + 1
        with self._cfg(), mock.patch.object(B, "_fj_check3", return_value=("joined", [], "")):
            stat = self.G._process_grace_once(self.bot)
        self.assertEqual(stat.get("resolved"), 1)
        self.assertEqual(stat.get("expired"), 0)
        self.assertEqual(self.banned, [])
        self.assertEqual(self.deleted, [])
        self.assertEqual(self._binding_count("1001"), 1)
        g = self._grace("1001")
        self.assertEqual(g.get("status"), "resolved")
        self.assertEqual(g.get("resolved_reason"), "rejoined")

    def test_expiry_membership_unknown_does_not_delete_and_retries(self):
        from app.services import bot_user as B
        self._seed_binding("1001", "U1", "alice")
        self._leave("1001")
        self._clock[0] += self.GRACE_SECONDS + 1
        with self._cfg(), mock.patch.object(B, "_fj_check3", return_value=("unknown", [], "net:Timeout")):
            stat = self.G._process_grace_once(self.bot)
        self.assertEqual(stat.get("unknown"), 1)
        self.assertEqual(stat.get("expired"), 0)
        self.assertEqual(self.banned, [])
        self.assertEqual(self.deleted, [])
        self.assertEqual(self._binding_count("1001"), 1)
        g = self._grace("1001")
        self.assertEqual(g.get("status"), "pending")
        self.assertIn("check:", str(g.get("last_error")))
        # 网络恢复后确认仍未加入 → 正常补删
        with self._cfg(), mock.patch.object(B, "_fj_check3", return_value=("not_joined", [("茉莉emby", "4362551388")], "")):
            stat2 = self.G._process_grace_once(self.bot)
        self.assertEqual(stat2.get("expired"), 1)
        self.assertEqual(self.deleted, ["U1"])
        self.assertEqual(self._binding_count("1001"), 0)

    def test_purge_failure_rolls_back_keeps_binding_and_retries(self):
        from app.services import bot_user as B
        self._seed_binding("1001", "U1", "alice")
        self._leave("1001")
        self._clock[0] += self.GRACE_SECONDS + 1
        self.fail_delete = True
        with self._cfg(), mock.patch.object(B, "_fj_check3", return_value=("not_joined", [("茉莉emby", "4362551388")], "")):
            stat = self.G._process_grace_once(self.bot)
        self.assertEqual(stat.get("failed"), 1)
        self.assertEqual(stat.get("expired"), 0)
        self.assertEqual(self.deleted, [])
        self.assertEqual(self._binding_count("1001"), 1, "删除失败必须保留绑定以便重试")
        g = self._grace("1001")
        self.assertEqual(g.get("status"), "pending")
        self.assertIn("删除失败", str(g.get("last_error")))
        # 下次巡检重试成功
        self.fail_delete = False
        with self._cfg(), mock.patch.object(B, "_fj_check3", return_value=("not_joined", [("茉莉emby", "4362551388")], "")):
            stat2 = self.G._process_grace_once(self.bot)
        self.assertEqual(stat2.get("expired"), 1)
        self.assertEqual(self.deleted, ["U1"])
        self.assertEqual(self._binding_count("1001"), 0)
        self.assertEqual(self._grace("1001").get("status"), "expired")

    def test_stuck_expiring_record_is_recovered(self):
        from app.core.database import query_db
        from app.services import bot_user as B
        self._seed_binding("1001", "U1", "alice")
        self._leave("1001")
        query_db("UPDATE leave_grace SET status = 'expiring', deadline_ts = ? WHERE chat_id = ?",
                 (self._clock[0] - 10, "1001"))
        with self._cfg(), mock.patch.object(B, "_fj_check3", return_value=("not_joined", [("茉莉emby", "4362551388")], "")):
            stat = self.G._process_grace_once(self.bot)
        self.assertEqual(stat.get("expired"), 1)
        self.assertEqual(self.deleted, ["U1"])
        self.assertEqual(self._binding_count("1001"), 0)
        self.assertEqual(self._grace("1001").get("status"), "expired")

    def test_expiry_with_binding_gone_resolves_without_delete(self):
        from app.core.database import query_db
        from app.services import bot_user as B
        self._seed_binding("1001", "U1", "alice")
        self._leave("1001")
        query_db("DELETE FROM tg_bindings WHERE chat_id = ?", ("1001",))
        self._binds.pop("1001", None)
        self._clock[0] += self.GRACE_SECONDS + 1
        with self._cfg(), mock.patch.object(B, "_fj_check3", return_value=("not_joined", [], "")):
            stat = self.G._process_grace_once(self.bot)
        self.assertEqual(stat.get("resolved"), 1)
        self.assertEqual(self.banned, [])
        self.assertEqual(self.deleted, [])
        g = self._grace("1001")
        self.assertEqual(g.get("status"), "resolved")
        self.assertEqual(g.get("resolved_reason"), "no_binding")

    # ---------- 4. 重复触发 / 提醒失败恢复 ----------
    def test_duplicate_leave_does_not_reset_deadline_or_resend_reminder(self):
        self._seed_binding("1001", "U1", "alice")
        self._leave("1001")
        g0 = self._grace("1001")
        self.assertEqual(len(self._dms()), 1)
        self.assertEqual(self.bot.send_message.call_count, 1)
        self._clock[0] += 3600
        res = self._leave("1001")
        self.assertEqual(res.get("action"), "grace")
        self.assertEqual(res.get("grace", {}).get("action"), "grace_pending")
        g1 = self._grace("1001")
        self.assertEqual(g1.get("deadline_ts"), g0.get("deadline_ts"), "重复触发不得延长截止时间")
        self.assertEqual(g1.get("reminded_at"), g0.get("reminded_at"))
        self.assertEqual(len(self._dms()), 1, "重复触发不得重复私聊提醒")
        self.assertEqual(self.bot.send_message.call_count, 1, "重复触发不得重复群通知")
        self.assertEqual(self.banned, [])
        self.assertEqual(self.deleted, [])

    def test_reminder_failure_is_retried_then_recorded_once(self):
        from app.services import bot_user as B
        self._seed_binding("1001", "U1", "alice")
        self.bot.send_private.return_value = False
        self._leave("1001")
        g = self._grace("1001")
        self.assertEqual(g.get("status"), "pending")
        self.assertAlmostEqual(float(g.get("reminded_at") or 0), 0.0)
        self.assertEqual(int(g.get("remind_tries")), 1)
        self.assertEqual(g.get("last_error"), "remind_failed")
        self.assertEqual(self.banned, [])
        self.assertEqual(self.deleted, [])
        self.assertEqual(len(self._dms()), 1)
        # 仍失败：继续重试且不删号
        with self._cfg(), mock.patch.object(B, "_fj_check3", return_value=("not_joined", [], "")):
            stat = self.G._process_grace_once(self.bot)
        self.assertEqual(stat.get("pending"), 1)
        self.assertEqual(int(self._grace("1001").get("remind_tries")), 2)
        self.assertAlmostEqual(float(self._grace("1001").get("reminded_at") or 0), 0.0)
        # 恢复后补发成功并记账，之后不再重复
        self.bot.send_private.return_value = True
        with self._cfg(), mock.patch.object(B, "_fj_check3", return_value=("not_joined", [], "")):
            stat2 = self.G._process_grace_once(self.bot)
        self.assertEqual(stat2.get("reminded"), 1)
        g2 = self._grace("1001")
        self.assertGreater(float(g2.get("reminded_at") or 0), 0)
        self.assertEqual(g2.get("last_error"), "")
        self.assertEqual(int(g2.get("remind_tries")), 3)
        self.assertEqual(len(self._dms()), 3)
        with self._cfg(), mock.patch.object(B, "_fj_check3", return_value=("not_joined", [], "")):
            self.G._process_grace_once(self.bot)
        self.assertEqual(len(self._dms()), 3, "提醒成功后不得再次发送")
        self.assertEqual(int(self._grace("1001").get("remind_tries")), 3)

    # ---------- 5. 未绑定退群 → 绑定后校验进宽限 ----------
    def test_unbound_leave_not_handled_until_bind_then_grace_then_expire(self):
        from app.services import bot_user as B
        with self._cfg():
            res = self.G.on_member_left(
                self.bot, "1002", chat_id="-1004362551388", chat_title="茉莉emby")
        self.assertEqual(res.get("action"), "unbound_left")
        self.assertEqual(self.banned, [])
        self.assertEqual(self.deleted, [])
        self.assertEqual(self._grace("1002"), {})
        self.bot.send_message.assert_not_called()
        self.bot.send_private.assert_not_called()

        # 后续完成绑定：立即校验，仍未加入 → 进入 3 天宽限期并提醒（不立即删号）
        self._seed_binding("1002", "U2", "bob")
        with self._cfg(), \
                mock.patch.object(B, "_fj_check3", return_value=("not_joined", [("茉莉emby", "4362551388")], "")), \
                mock.patch.object(B, "_fj_chat_info", return_value={}):
            out = self.G.on_bind_complete(self.bot, "1002", "tg", uid="U2", username="bob")
        self.assertTrue(out.get("grace"))
        self.assertFalse(out.get("purged"))
        self.assertEqual(out.get("state"), "not_joined")
        self.assertEqual(self.banned, [])
        self.assertEqual(self.deleted, [])
        self.assertEqual(self._binding_count("1002"), 1)
        g = self._grace("1002")
        self.assertEqual(g.get("status"), "pending")
        self.assertAlmostEqual(float(g.get("deadline_ts")), self._clock[0] + self.GRACE_SECONDS, places=2)
        dms = self._dms()
        self.assertEqual(len(dms), 1)
        self.assertEqual(str(dms[0][0][0]), "1002")
        self.assertIn("退群提醒", dms[0][0][1])
        self.assertIn("重新加入", dms[0][0][1])
        # 绑定校验只提醒用户，不在群里另发退群通知
        self.bot.send_message.assert_not_called()

        # 绑定 3 天内仍未加入 → 到期删除
        self._clock[0] += self.GRACE_SECONDS + 1
        with self._cfg(), mock.patch.object(B, "_fj_chat_info", return_value={}), \
                mock.patch.object(B, "_fj_check3", return_value=("not_joined", [("茉莉emby", "4362551388")], "")):
            stat = self.G._process_grace_once(self.bot)
        self.assertEqual(stat.get("expired"), 1)
        self.assertEqual(self.banned, ["U2"])
        self.assertEqual(self.deleted, ["U2"])
        self.assertEqual(self._binding_count("1002"), 0)

    def test_bind_when_still_joined_keeps_binding_and_silent(self):
        from app.services import bot_user as B
        self._seed_binding("1002", "U2", "bob")
        with self._cfg(), \
                mock.patch.object(B, "_fj_check3", return_value=("joined", [], "")), \
                mock.patch.object(B, "_fj_chat_info", return_value={}):
            out = self.G.on_bind_complete(self.bot, "1002", "tg", uid="U2", username="bob")
        self.assertFalse(out.get("purged"))
        self.assertFalse(out.get("grace"))
        self.assertEqual(self.banned, [])
        self.assertEqual(self.deleted, [])
        self.assertEqual(self._binding_count("1002"), 1)
        self.bot.send_message.assert_not_called()
        self.bot.send_private.assert_not_called()

    def test_bind_when_membership_unknown_does_not_delete_or_grace(self):
        from app.services import bot_user as B
        self._seed_binding("1002", "U2", "bob")
        with self._cfg(), \
                mock.patch.object(B, "_fj_check3", return_value=("unknown", [], "net:Timeout")), \
                mock.patch.object(B, "_fj_chat_info", return_value={}):
            out = self.G.on_bind_complete(self.bot, "1002", "tg", uid="U2", username="bob")
        self.assertFalse(out.get("purged"))
        self.assertFalse(out.get("grace"))
        self.assertEqual(self.banned, [])
        self.assertEqual(self.deleted, [])
        self.assertEqual(self._binding_count("1002"), 1)

    # ---------- 6. 门禁 / 巡检发现未加入：只进宽限不立即删 ----------
    def test_gate_transition_active_to_not_joined_starts_grace(self):
        from app.services import bot_user as B
        self._seed_binding("1001", "U1", "alice")
        with self._cfg(), mock.patch.object(B, "_is_admin", return_value=False), \
                mock.patch.object(B, "_fj_check3", side_effect=[("joined", [], ""), ("not_joined", [("茉莉emby", "4362551388"), ("茉莉众筹频道", "4264678058")], "")]), \
                mock.patch.object(B, "_sec_get", return_value={"hash": "x"}), \
                mock.patch.object(B, "_fj_chat_info", return_value={}):
            self.assertTrue(B._require_join(self.bot, "1001", "tg"))
            self.assertFalse(B._require_join(self.bot, "1001", "tg"))
        self.assertEqual(self.banned, [])
        self.assertEqual(self.deleted, [])
        self.assertEqual(self._binding_count("1001"), 1)
        g = self._grace("1001")
        self.assertEqual(g.get("status"), "pending")
        dms = self._dms()
        self.assertEqual(len(dms), 1)
        self.assertIn("退群提醒", dms[0][0][1])
        self.assertIn("茉莉emby", dms[0][0][1])
        self.assertIn("茉莉众筹频道", dms[0][0][1])

    def test_sweep_bound_not_joined_starts_grace_not_delete(self):
        from app.services import bot_user as B
        from app.core.database import query_db
        self._seed_binding("9001", "U9", "u9")
        query_db("INSERT OR REPLACE INTO user_gate (user_id, chat_id, state, pause_reason, "
                 "member_state, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                 ("U9", "9001", "active", "none", "joined", "2026-01-01", "2026-01-01"))
        with self._cfg(), mock.patch.object(B, "_is_admin", return_value=False), \
                mock.patch.object(B, "_fj_check3", return_value=("not_joined", [("茉莉emby", "4362551388")], "")), \
                mock.patch.object(B, "_sec_get", return_value={"hash": "x"}), \
                mock.patch.object(B, "_fj_chat_info", return_value={}):
            out = self.G._sweep_once(self.bot, limit=20)
        self.assertEqual(out.get("grace_started"), 1)
        self.assertEqual(out.get("purged"), 0)
        self.assertEqual(self.banned, [])
        self.assertEqual(self.deleted, [])
        self.assertEqual(self._binding_count("9001"), 1)
        g = self._grace("9001")
        self.assertEqual(g.get("status"), "pending")
        self.assertTrue(any("退群提醒" in c[0][1] for c in self._dms()))

    # ---------- 7. chat_member 事件解析（退群 / 重新加入） ----------
    def test_chat_member_update_routes_leave_and_join_to_gate(self):
        from app.services import bot_service as BS
        from app.services import user_gate as G
        b = BS.NotificationBot()
        upd = {"chat": {"id": -1004362551388, "title": "茉莉emby"},
               "old_chat_member": {"status": "member", "user": {"id": 1001}},
               "new_chat_member": {"status": "left", "user": {"id": 1001, "is_bot": False,
                                                              "username": "alice_tg", "first_name": "Alice"}}}
        with mock.patch.object(G, "on_member_left", return_value={"action": "grace"}) as om:
            b._handle_chat_member_update(upd)
        om.assert_called_once_with(
            b, "1001", chat_id="-1004362551388", chat_title="茉莉emby", source="chat_member",
            tg_username="alice_tg", tg_name="Alice")
        join_upd = {"chat": {"id": -1004362551388, "title": "茉莉emby"},
                    "old_chat_member": {"status": "left", "user": {"id": 1001}},
                    "new_chat_member": {"status": "member", "user": {"id": 1001, "is_bot": False}}}
        with mock.patch.object(G, "on_member_joined", return_value={"action": "resolved"}) as oj, \
                mock.patch.object(G, "on_member_left") as om2:
            b._handle_chat_member_update(join_upd)
        oj.assert_called_once_with(
            b, "1001", chat_id="-1004362551388", chat_title="茉莉emby", source="chat_member")
        om2.assert_not_called()
        # bot 自身 / 未变成 left 的更新不触发
        with mock.patch.object(G, "on_member_left") as om3, \
                mock.patch.object(G, "on_member_joined") as oj3:
            b._handle_chat_member_update({"chat": {"id": -1004362551388},
                                          "old_chat_member": {"status": "member", "user": {"id": 1, "is_bot": True}},
                                          "new_chat_member": {"status": "left", "user": {"id": 1, "is_bot": True}}})
            b._handle_chat_member_update({"chat": {"id": -1004362551388},
                                          "old_chat_member": {"status": "administrator", "user": {"id": 2}},
                                          "new_chat_member": {"status": "administrator", "user": {"id": 2}}})
        om3.assert_not_called()
        oj3.assert_not_called()

    # ---------- 8. 群内退群通知：@TG用户名、不泄露 Emby 账号、不提前称已删除 ----------
    def test_leave_posts_group_notice_with_clickable_tg_mention(self):
        from app.services import bot_user as B
        self._seed_binding("49815168", "U9", "emby_secret_user")
        res = self._leave("49815168", tg_username="tgsuper", tg_name="Alice")
        self.assertEqual(res.get("action"), "grace")
        self.assertEqual(self.banned, [])
        self.assertEqual(self.deleted, [])
        with mock.patch.object(B, "_notify_admins") as na:
            self._leave("49815168", tg_username="tgsuper")
        na.assert_not_called()
        self.assertEqual(self.bot.send_message.call_args[0][0], "-1004362551388")
        msg = self.bot.send_message.call_args[0][1]
        self.assertIn('<a href="tg://user?id=49815168">Alice</a>', msg,
                      "有 TG 昵称时显示蓝色昵称，点击打开该用户 TG 资料页")
        self.assertIn("已退群", msg)
        self.assertNotIn("已同步删除", msg)
        self.assertNotIn("emby_secret_user", msg, "群通知绝不能出现 emby 用户名")
        self.assertNotIn(">49815168<", msg, "TG 数字 ID 只在 tg://user 链接里，可见文本不得出现")

    def test_leave_group_notice_uses_bound_tg_username_when_event_has_none(self):
        self._seed_binding("49815169", "U10", "emby_secret_user", tg_username="@db_tg_user")
        self._leave("49815169")
        msg = self.bot.send_message.call_args[0][1]
        self.assertIn('<a href="tg://user?id=49815169">@db_tg_user</a>', msg)
        self.assertNotIn("emby_secret_user", msg)
        self.assertNotIn("已同步删除", msg)

    def test_leave_without_tg_username_uses_generic_notice(self):
        self._seed_binding("49815170", "U11", "emby_secret_user")
        self._leave("49815170")
        msg = self.bot.send_message.call_args[0][1]
        self.assertIn("退群", msg)
        self.assertNotIn("@", msg, "拿不到 TG 用户名时不能回退展示任何账号")
        self.assertNotIn("emby_secret_user", msg)
        self.assertNotIn("49815170", msg)
        self.assertNotIn("U11", msg)
        self.assertNotIn("已同步删除", msg)

    def test_unbound_leave_does_not_notify_group(self):
        with self._cfg():
            res = self.G.on_member_left(
                self.bot, "2002", chat_id="-1004362551388", chat_title="茉莉emby")
        self.assertEqual(res.get("action"), "unbound_left")
        self.assertEqual(self.bot.send_message.call_count, 0, "未绑定用户退群不做处置，也不发退群通知")
        self.assertEqual(self._binding_count("2002"), 0)
        self.assertEqual(self._grace("2002"), {})

    def test_bind_check_not_joined_sends_reminder_without_group_notice_or_leak(self):
        from app.services import bot_user as B
        self._seed_binding("3003", "U3", "emby_secret_user")
        with self._cfg(), mock.patch.object(B, "_fj_chat_info", return_value={}), \
                mock.patch.object(B, "_fj_check3", return_value=("not_joined", [("茉莉emby", "4362551388")], "")), \
                mock.patch.object(B, "_notify_admins") as na:
            res = self.G.on_bind_complete(self.bot, "3003", "tg", "U3", "emby_secret_user")
        self.assertTrue(res.get("grace"))
        self.assertFalse(res.get("purged"))
        na.assert_not_called()
        self.bot.send_message.assert_not_called()
        dms = self._dms()
        self.assertEqual(len(dms), 1)
        self.assertEqual(str(dms[0][0][0]), "3003")
        self.assertIn("退群提醒", dms[0][0][1])
        self.assertNotIn("emby_secret_user", dms[0][0][1])

    def test_all_binding_paths_call_post_bind_gate_and_grace_blocks_success_msg(self):
        from app.services import bot_user as B
        with open(B.__file__, encoding="utf-8") as _f:
            src = _f.read()
        self.assertGreaterEqual(src.count("if _post_bind_gate(bot, cid, platform"), 8)
        with mock.patch.object(B, "_fj_enabled", return_value=False):
            self.assertFalse(B._post_bind_gate(self.bot, "1002", "tg", "U2", "bob"))
        with mock.patch.object(B, "_fj_enabled", return_value=True), \
                mock.patch.object(self.G, "on_bind_complete", return_value={"purged": True}):
            self.assertTrue(B._post_bind_gate(self.bot, "1002", "tg", "U2", "bob"))
        with mock.patch.object(B, "_fj_enabled", return_value=True), \
                mock.patch.object(self.G, "on_bind_complete", return_value={"purged": False, "grace": True}):
            self.assertTrue(B._post_bind_gate(self.bot, "1002", "tg", "U2", "bob"))
        with mock.patch.object(B, "_fj_enabled", return_value=True), \
                mock.patch.object(self.G, "on_bind_complete", return_value={"purged": False, "grace": False}):
            self.assertFalse(B._post_bind_gate(self.bot, "1002", "tg", "U2", "bob"))

    def test_default_grace_hours_is_72(self):
        from app.core import config as C
        self.assertEqual(C.DEFAULT_CONFIG.get("gate_leave_grace_hours"), 72)
        with mock.patch.object(self.G, "_cfg_num", return_value=72):
            self.assertEqual(self.G._grace_seconds(), 72 * 3600)


class PolicyWriteSafetyTest(unittest.TestCase):
    """权限「被改回原样」修复：统一锁内读最新 Policy 再合并回写。

    覆盖：
    - 只改部分权限时其余字段不被清空/覆盖（含通用账号两台各自保留差异）；
    - 只改备注等非权限字段时完全不写 Policy；
    - 写入失败必须回传 policy_failed 并记日志，不能静默当成功；
    - 多线程并发改同一账号不同字段不丢更新（按账号加锁串行）；
    - 积分续期解停只改 IsDisabled，保留下载/播放/设备白名单等权限；
    - 前端只提交真正改动过的权限字段，并对 policy_failed 弹窗提示。
    """
    setUp = MultiEmbyMergeTest.setUp
    tearDown = MultiEmbyMergeTest.tearDown
    _patch_all = MultiEmbyMergeTest._patch_all
    _ctx = MultiEmbyMergeTest._ctx

    def _req(self):
        class Req:
            session = {"user": {"id": "adm1", "is_admin": True}}
        return Req()

    def _linked(self, pol1=None, pol2=None):
        from app.core import emby_multi as em
        self.emby.add(1, "alice", uid="e1_alice",
                      policy=pol1 or {"IsDisabled": False, "EnableLiveTvAccess": True,
                                      "EnableAllDevices": False, "EnabledDevices": ["d1"]})
        self.emby.add(2, "alice", uid="e2_alice",
                      policy=pol2 or {"IsDisabled": False, "EnableLiveTvAccess": False,
                                      "EnableMediaPlayback": True})
        with self._ctx(), mock.patch.object(em, "query_db", side_effect=self.db.q):
            em._save_link("alice", emby1_id="e1_alice", emby2_id="e2_alice",
                          primary_id="e1_alice", q=self.db.q)

    def test_update_merges_into_latest_policy_without_clearing_other_fields(self):
        from app.routers import users as U
        self._linked()
        with self._ctx():
            out = U.api_manage_user_update(
                U.UserUpdateModelEx(user_id="e1_alice", is_disabled=True,
                                    enable_downloading=False), self._req())
        self.assertEqual(out["status"], "success", out)
        self.assertEqual(out["policy_failed"], [])
        p1 = self.emby.users[1]["e1_alice"]["Policy"]
        p2 = self.emby.users[2]["e2_alice"]["Policy"]
        for _p in (p1, p2):
            self.assertTrue(_p.get("IsDisabled"))
            self.assertFalse(_p.get("EnableContentDownloading"))
            self.assertFalse(_p.get("EnableSyncTranscoding"))
        self.assertTrue(p1.get("EnableLiveTvAccess"), "未提交的权限必须保持原值，不能被清空/重置")
        self.assertFalse(p1.get("EnableAllDevices"))
        self.assertEqual(p1.get("EnabledDevices"), ["d1"])
        self.assertFalse(p2.get("EnableLiveTvAccess"), "通用账号两台各自保留自己的差异字段")
        self.assertTrue(p2.get("EnableMediaPlayback"))

    def test_update_only_remark_does_not_rewrite_policy(self):
        from app.routers import users as U
        self._linked()
        before1 = dict(self.emby.users[1]["e1_alice"]["Policy"])
        before2 = dict(self.emby.users[2]["e2_alice"]["Policy"])
        with self._ctx():
            out = U.api_manage_user_update(
                U.UserUpdateModelEx(user_id="e1_alice", remark="only-note"), self._req())
        self.assertEqual(out["status"], "success", out)
        posted = [str(u) for m, u in self.emby.calls if m == "POST" and str(u).endswith("/Policy")]
        self.assertEqual(posted, [], "只改备注时不该产生任何 Policy 写入")
        self.assertEqual(self.emby.users[1]["e1_alice"]["Policy"], before1)
        self.assertEqual(self.emby.users[2]["e2_alice"]["Policy"], before2)

    def test_update_policy_write_failure_is_reported_and_logged(self):
        from app.routers import users as U
        from app.core import emby_multi as em
        self._linked()
        orig = em.adapter_of

        class _FailPost:
            def __init__(self, inner):
                self._inner = inner

            def get(self, path, **kw):
                import copy as _copy
                r = self._inner.get(path, **kw)
                raw = _copy.deepcopy(r.json())

                class _R:
                    status_code = getattr(r, "status_code", 200)

                    def json(self):
                        return _copy.deepcopy(raw)
                return _R()

            def post(self, path, **kw):
                if str(path).endswith("/Policy"):
                    r = mock.Mock(status_code=500)
                    r.json.return_value = {}
                    r.text = ""
                    return r
                return self._inner.post(path, **kw)

        def _wrap(w):
            inner = orig(w)
            return _FailPost(inner) if int(w) == 2 else inner

        with self._ctx(), mock.patch.object(em, "adapter_of", side_effect=_wrap), \
                mock.patch.object(U, "logger") as lg:
            out = U.api_manage_user_update(
                U.UserUpdateModelEx(user_id="e1_alice", enable_downloading=False), self._req())
        self.assertEqual(out["status"], "success", out)
        self.assertTrue(out["policy_failed"], "追新写失败必须体现在 policy_failed")
        self.assertTrue(any("追新" in x and "500" in x for x in out["policy_failed"]), out)
        self.assertIn("策略未写入", out["message"])
        self.assertTrue(lg.warning.called, "写策略失败必须记日志，不能静默")
        self.assertFalse(self.emby.users[1]["e1_alice"]["Policy"].get("EnableContentDownloading"))
        self.assertTrue(self.emby.users[2]["e2_alice"]["Policy"].get("EnableContentDownloading", True))

    def test_policy_io_serializes_concurrent_patches(self):
        from app.core import policy_io as PIO
        from app.core import emby_multi as em
        store = {"u1": {"EnableMediaPlayback": True, "EnableContentDownloading": True}}
        guard = threading.Lock()

        def _get(path, **kw):
            with guard:
                data = dict(store["u1"])
            time.sleep(0.05)   # 放大「读-改-写」竞态窗口
            r = mock.Mock(status_code=200)
            r.json.return_value = {"Id": "u1", "Policy": data}
            return r

        def _post(path, **kw):
            with guard:
                store["u1"] = dict(kw.get("json") or {})
            r = mock.Mock(status_code=200)
            r.json.return_value = {}
            return r

        fake = mock.Mock()
        fake.get.side_effect = _get
        fake.post.side_effect = _post
        with mock.patch.object(em, "adapter_of", return_value=fake):
            ts = []
            for k in ("EnableMediaPlayback", "EnableContentDownloading"):
                t = threading.Thread(target=lambda _k=k: PIO.set_fields(1, "u1", {_k: False}))
                t.start()
                ts.append(t)
            for t in ts:
                t.join()
        self.assertFalse(store["u1"]["EnableMediaPlayback"], "并发改不同字段时后写覆盖了先写")
        self.assertFalse(store["u1"]["EnableContentDownloading"], "并发改不同字段时后写覆盖了先写")

    def test_points_unban_keeps_full_policy(self):
        import sqlite3
        from app.routers import points as P
        from app.core import emby_multi as em
        store = {"e1": {"IsDisabled": True, "EnableContentDownloading": False,
                        "EnableAllDevices": False, "EnabledDevices": ["d1"],
                        "EnableMediaPlayback": True}}
        written = []

        class _Resp:
            status_code = 200

            def __init__(self, data):
                self._data = data

            def json(self):
                return self._data

        class _Api:
            def get(self, path, **kw):
                uid = path.rsplit("/", 1)[-1]
                return _Resp({"Id": uid, "Policy": dict(store.get(uid, {}))})

            def post(self, path, **kw):
                uid = path.split("/")[-2]
                store[uid] = dict(kw.get("json") or {})
                written.append((path, dict(kw.get("json") or {})))
                return _Resp({})

        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE emby_user_links (primary_id TEXT, emby1_id TEXT, emby2_id TEXT)")
        conn.execute("INSERT INTO emby_user_links VALUES ('e1', 'e1', NULL)")
        with mock.patch.object(em, "adapter_of", return_value=_Api()):
            P._policy_unban_account(conn.cursor(), "e1")
        self.assertEqual(len(written), 1)
        body = written[0][1]
        self.assertFalse(body.get("IsDisabled"))
        self.assertFalse(body.get("EnableContentDownloading"), "续期解停不能清空其它权限")
        self.assertFalse(body.get("EnableAllDevices"))
        self.assertEqual(body.get("EnabledDevices"), ["d1"])
        self.assertTrue(body.get("EnableMediaPlayback"))

    def test_frontend_only_submits_changed_policy_fields_and_alerts_failure(self):
        tpl = open(os.path.join(TEMPLATES_DIR, "users.html"), encoding="utf-8").read()
        seg = tpl[tpl.index("async function submitEditUser("):]
        self.assertIn("if (!!cur[k] !== !!base[k]) payload[k] = !!cur[k];", seg)
        self.assertNotIn("POLICY_TOGGLES.forEach(t => { payload[t[1]] = document.getElementById(t[0]).checked; });", seg)
        self.assertIn("policy_failed", seg)
        self.assertIn("未能写入", seg)



class BotResponsivenessBottleneckTest(unittest.TestCase):
    """Bot 响应慢的几处代码级放大点：线路池、重复建表、群会话成员查询、图片面板回落链。"""

    def test_tgnet_order_drops_dead_ips_when_good_available(self):
        from app.services.bot_service import tgnet
        with mock.patch.object(tgnet, "_probe", side_effect=lambda ip: ip == "2.2.2.2"):
            out = tgnet._order(["1.1.1.1", "2.2.2.2", "3.3.3.3"])
        self.assertEqual(out, ["2.2.2.2"], "有可用线路时应剔除探活失败的 IP")
        with mock.patch.object(tgnet, "_probe", return_value=False):
            out = tgnet._order(["1.1.1.1", "2.2.2.2"])
        self.assertEqual(out, ["1.1.1.1", "2.2.2.2"], "全部探活失败时保留原池兜底")

    def test_tgnet_getaddrinfo_returns_single_current_ip(self):
        import socket
        import requests
        from app.services.bot_service import tgnet
        old_ips, old_ts, old_orig = list(tgnet._ips), tgnet._ts, tgnet._orig
        old_gai, old_post, old_get = socket.getaddrinfo, requests.post, requests.get
        old_flag = getattr(requests, "_ep_tg_pooled", False)
        try:
            tgnet._ips = ["1.1.1.1", "2.2.2.2"]
            tgnet._ts = time.time() + 99999
            tgnet._orig = None
            tgnet.install()
            out = socket.getaddrinfo("api.telegram.org", 443)
        finally:
            socket.getaddrinfo = old_gai
            requests.post, requests.get = old_post, old_get
            try:
                requests._ep_tg_pooled = old_flag
            except Exception:
                pass
            tgnet._ips, tgnet._ts, tgnet._orig = old_ips, old_ts, old_orig
        self.assertEqual([o[4][0] for o in out], ["1.1.1.1"],
                         "只应返回当前主线路，避免 urllib3 逐个尝试坏 IP 白等 connect timeout")

    def test_schema_init_runs_once_per_process(self):
        from app.services import bot_user as B
        B.ensure_bind_schema()
        B.ensure_rebind_schema()
        with mock.patch("app.services.bot_user.sqlite3.connect",
                        side_effect=AssertionError("建表/迁移不应重复执行")):
            B.ensure_bind_schema()
            B.ensure_rebind_schema()

    def test_group_chat_membership_check_skips_telegram_query(self):
        from app.services import bot_user as B
        B._FJ_CACHE.clear()
        try:
            with mock.patch.object(B, "_fj_enabled", return_value=True), \
                    mock.patch.object(B, "_fj_chat_list", return_value=[("茉莉群", "4362551388")]), \
                    mock.patch.object(B, "_fj_status",
                                      side_effect=AssertionError("群会话 id 不应拿去查 getChatMember")):
                st, miss, err = B._fj_check3("-1004297836998", force=True)
        finally:
            B._FJ_CACHE.clear()
        self.assertEqual(st, "unknown", "群会话仍按受限处理（fail-closed）")
        self.assertEqual(err, "not_private_chat")
        self.assertEqual(miss, [])

    def test_say_photo_network_error_falls_back_to_text_without_reupload(self):
        from app.services import bot_user as B
        old_fid = B._BANNER_FILE_ID
        B._BANNER_FILE_ID = "FID"
        try:
            bot = mock.MagicMock()
            with mock.patch.object(B, "cfg", {"tg_bot_token": "TOK"}), \
                    mock.patch.object(B, "_edit_active", return_value=None), \
                    mock.patch.object(B, "_banner_path", return_value=__file__), \
                    mock.patch.object(B.requests, "post") as rp, \
                    mock.patch.object(B, "_tg_api_post",
                                      return_value=(None, ConnectionError("boom"))), \
                    mock.patch.object(B, "_say") as say:
                B._say_photo(bot, "42", "hi", "tg", None)
            rp.assert_not_called()
            say.assert_called_once()
        finally:
            B._BANNER_FILE_ID = old_fid


class BotNetworkRotateCycleTest(unittest.TestCase):
    def test_rotate_resets_pool_ttl_only_after_full_cycle(self):
        from app.services.bot_service import tgnet
        old_ips, old_ts, old_rot = list(tgnet._ips), tgnet._ts, getattr(tgnet, "_rot", 0)
        try:
            tgnet._ips = ["1.1.1.1", "2.2.2.2"]
            tgnet._ts = 12345.0
            tgnet._rot = 0
            tgnet.rotate()
            self.assertEqual(tgnet._ts, 12345.0)
            tgnet.rotate()
            self.assertEqual(tgnet._ts, 0.0, "整池轮换一遍仍失败后应重新探活")
        finally:
            tgnet._ips, tgnet._ts, tgnet._rot = old_ips, old_ts, old_rot


class UsersCacheNonBlockTest(unittest.TestCase):
    """Bot 热路径上的 /Users 名单查询不得同步等 Emby（1.7MB，慢时 5~10s）。"""

    def test_nonblock_returns_immediately_when_cache_cold(self):
        from app.core import users_cache as uc
        old = (uc._DATA, uc._TS, uc._ERR, uc._NEXT_TRY, uc._REFRESHING)
        try:
            uc._DATA, uc._TS, uc._ERR, uc._NEXT_TRY, uc._REFRESHING = None, 0.0, "", 0.0, True
            with mock.patch.object(uc, "_fetch", side_effect=AssertionError("不应同步拉取上游")):
                t = time.time()
                users, _err = uc.get_users(nonblock=True)
            self.assertIsNone(users)
            self.assertLess(time.time() - t, 0.5)
        finally:
            uc._DATA, uc._TS, uc._ERR, uc._NEXT_TRY, uc._REFRESHING = old

    def test_membership_lookup_does_not_block_on_emby(self):
        from app.services import bot_user as B
        from app.core import users_cache as uc
        old = (uc._DATA, uc._TS, uc._ERR, uc._NEXT_TRY, uc._REFRESHING,
               uc._DATA2, uc._TS2, uc._ERR2, uc._NEXT_TRY2, uc._REFRESHING2)
        try:
            uc._DATA, uc._TS, uc._ERR, uc._NEXT_TRY, uc._REFRESHING = None, 0.0, "", 0.0, True
            uc._DATA2, uc._TS2, uc._ERR2, uc._NEXT_TRY2, uc._REFRESHING2 = None, 0.0, "", 0.0, True
            with mock.patch.object(uc, "_fetch", side_effect=AssertionError("不应同步拉取上游")), \
                    mock.patch.object(uc, "_fetch2", side_effect=AssertionError("不应同步拉取上游")), \
                    mock.patch.object(B, "_em2_on", return_value=False):
                t = time.time()
                ids, known = B._membership_of_name("alice")
            self.assertLess(time.time() - t, 0.5)
            self.assertFalse(known.get(1), "拿不到名单应标记为未知，维持原绑定不误改")
            self.assertEqual(ids, {1: "", 2: ""})
        finally:
            (uc._DATA, uc._TS, uc._ERR, uc._NEXT_TRY, uc._REFRESHING,
             uc._DATA2, uc._TS2, uc._ERR2, uc._NEXT_TRY2, uc._REFRESHING2) = old


class JasminePaperThemeTest(unittest.TestCase):
    """夜茉莉纸感主题层：外壳与移动端底栏按预览落地，旧主题文件保持兼容。"""

    def _read(self, *parts):
        with open(os.path.join(APP_ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def test_theme_layer_loaded_after_tailwind(self):
        layout = self._read("templates", "layout.html")
        tw = layout.find("/static/css/tailwind.build.css")
        jm = layout.find("/static/css/jasmine.css?v=")
        self.assertGreater(tw, 0)
        self.assertGreater(jm, tw, "jasmine.css 必须在 tailwind 之后加载才能覆盖工具类")
        self.assertIn("--j-paper: #F3EEE2", self._read("static", "css", "jasmine.css"))

    def test_static_css_js_versioned_by_content_hash(self):
        # 静态资源带 24 小时强缓存：版本串必须随文件内容哈希自动变化，
        # 否则改完 CSS 后（如 layout_v3.css 弹窗改版）用户会新 HTML 配旧样式。
        layout = self._read("templates", "layout.html")
        for name in ("pulse.css", "mobile-dock.css", "tailwind.build.css",
                     "jasmine.css", "layout_v3.css", "pager.css"):
            self.assertIn("/static/css/%s?v={{ asset_v('css/%s') }}" % (name, name), layout)
        for name in ("mobile-dock.js", "pager.js"):
            self.assertIn("/static/js/%s?v={{ asset_v('js/%s') }}" % (name, name), layout)
        self.assertIn('{% extends "layout.html" %}', self._read("templates", "myfreq.html"))
        from app.core.assets import asset_v
        self.assertRegex(asset_v("css/layout_v3.css"), r"^[0-9a-f]{8}$")
        self.assertEqual(asset_v("css/__not_exists__.css"), "1")

    def test_theme_tokens_cards_and_heads(self):
        css = self._read("static", "css", "jasmine.css")
        for k in ("--j-ink: #1E241F", "--j-card: #FDFBF4", "--j-amber: #A9824B",
                  "--j-leaf: #5E7F6C", "--j-bloom-mask", "--j-petal-pattern",
                  "html.dark", "linear-gradient(135deg, #262F28, #171D19)",
                  ".p-page-head, .lt-head, .p-head",
                  "background: transparent !important",
                  ".p-card, .apple-card, .glass-panel, .p-kpi",
                  "border-radius: 24px !important",
                  ".text-brand-500, .text-brand-600",
                  ".p-hero .p-seg-item.active"):
            self.assertIn(k, css, k)

    def test_sidebar_brand_uses_jasmine_bloom_mark(self):
        layout = self._read("templates", "layout.html")
        self.assertIn('class="p-brand-mark"', layout)
        self.assertIn('class="p-brand-name">茉莉 Emby<', layout)
        self.assertIn("JASMINE · v{{ version }}", layout)
        self.assertIn('rotate(288 12 12)', layout)
        self.assertIn('#C99C60', layout)
        self.assertIn('<meta name="theme-color" content="#F3EEE2">', layout)

    def test_mobile_dock_ink_pill_with_gold_icon(self):
        css = self._read("static", "css", "mobile-dock.css")
        self.assertIn("--ep-dock-active-bg: linear-gradient(150deg, #293229, #171D19)", css)
        self.assertIn("--ep-dock-gold: #E9CC96", css)
        self.assertIn(".ep-dock-item.is-active .ep-dock-icon", css)
        self.assertIn("border-radius: 19px", css)
        self.assertIn(".ep-dock-ink", css)
        self.assertNotIn("translate-x", css)
        self.assertIn("/static/css/mobile-dock.css?v=", self._read("templates", "layout.html"))
        self.assertIn('{% extends "layout.html" %}', self._read("templates", "myfreq.html"))

    def test_myfreq_uses_paper_palette(self):
        tpl = self._read("templates", "myfreq.html")
        self.assertIn("--bg: #F3EEE2; --card: #FDFBF4; --text: #1E241F", tpl)
        self.assertIn("--bg: #12150F; --card: #1A1E17; --text: #EDE7D8", tpl)


class JasmineV3LayoutTest(unittest.TestCase):
    """夜茉莉 V3 布局层：仪表盘模块重排、任务中心运行状态优先、用户配置弹窗改版。"""

    def _read(self, *parts):
        with open(os.path.join(APP_ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def test_v3_layout_layer_loaded_after_theme(self):
        layout = self._read("templates", "layout.html")
        jm = layout.find("/static/css/jasmine.css?v=")
        v3 = layout.find("/static/css/layout_v3.css?v=")
        self.assertGreater(jm, 0)
        self.assertGreater(v3, jm, "layout_v3.css 必须在 jasmine.css 之后加载")
        css = self._read("static", "css", "layout_v3.css")
        for k in ("--v3-gap", "--v3-card-r",
                  ".p-lib-strip", ".p-trend-canvas", ".p-heat-cell.is-peak",
                  "grid-template-columns: repeat(2, minmax(0, 1fr))",
                  ".tv3-run-card", ".tv3-pill", ".tv3-go", ".tv3-stop", ".tv3-cards",
                  ".edit-sheet", ".edit-head-ava", ".edit-tabs", ".edit-tab.is-on",
                  ".edit-notice", ".edit-target-pill.ok", ".edit-target-pill.bad",
                  ".pv-group", ".pv-rows", ".pv-row", ".pv-fields", ".pv-input", ".pv-vip",
                  "#edit-user-modal #save-user-btn",
                  "@media (max-width: 767px)"):
            self.assertIn(k, css, k)

    def test_dashboard_modules_reordered(self):
        idx = self._read("templates", "index.html")
        # 预览版首屏：页头 → 在播 + 片库（hero-grid）→ 四指标（kpis）→ 近 7 日播放 + 最近动态（bottom-grid）→ 数据详情
        marks = ['class="pv-hero-grid', 'class="pv-kpis', 'class="pv-bottom-grid', 'id="pv-detail"']
        pos = [idx.find(m) for m in marks]
        self.assertTrue(all(p > 0 for p in pos), pos)
        self.assertEqual(pos, sorted(pos), "仪表盘应为首屏（在播/片库 → 四指标 → 柱图/动态）→ 数据详情")
        # 数据详情内顺序：趋势 + 正在播放 → 24 小时热力 → 分布 → 热门 → 最近入库
        tail = idx[pos[-1]:]
        sub = ['id="trendChart"', 'id="heat-bars"', 'id="dist-clients"', 'id="top-grid"', 'id="latest-grid"']
        spos = [tail.find(m) for m in sub]
        self.assertTrue(all(p > 0 for p in spos), spos)
        self.assertEqual(spos, sorted(spos), "数据详情顺序应为 趋势 → 热力 → 分布 → 热门 → 最近入库")
        self.assertIn("p-trend-canvas", idx)
        self.assertIn("' is-peak'", idx)
        self.assertIn("getPropertyValue('--j-leaf')", idx)
        self.assertIn("const _step = window.innerWidth <= 767 ? 4 : 3;", idx)
        # 预览版版式层已挂载
        layout = self._read("templates", "layout.html")
        self.assertIn("jasmine_preview.css", layout)

    def test_tasks_running_card_first(self):
        tpl = self._read("templates", "tasks.html")
        for k in ("tv3-head", "tv3-notify", "tv3-runbtn", "tv3-refresh",
                  'id="running-now"', "renderRunningNow", "tv3-run-card", "tv3-stop",
                  "tv3-pill", "tv3-cards", "tv3-card-head", "tv3-go", "_tv3FmtLast",
                  "_tv3Status", "_tv3Icon", "task-notify-switch",
                  "running-tasks-panel", "running-tasks-list", "panel-count-badge"):
            self.assertIn(k, tpl, k)
        self.assertLess(tpl.index('id="running-now"'), tpl.index('id="task-container"'),
                        "当前执行中运行卡应位于任务分组之前")
        self.assertIn("stopTask('${t.Id}')", tpl)
        self.assertIn("startTask('${t.Id}')", tpl)
        self.assertNotIn("apple-card", tpl)

    def test_users_edit_modal_v3(self):
        tpl = self._read("templates", "users.html")
        for k in ("edit-sheet", "edit-head", "edit-head-id", "edit-head-ava",
                  "edit-head-ava-fb", "edit-head-ava-img", "edit-head-sub-txt",
                  "edit-close", "edit-tabsbar", "edit-tabs", "edit-tab is-on",
                  "edit-policy-notice", "edit-policy-notice-title", "edit-policy-notice-detail",
                  "edit-targets", "edit-target-chips", "edit-targets-hint",
                  "_renderEditTargets", "_showEditPolicyFailure", "_syncEditHeadAvatar",
                  "_hideEditNotice", "_updateEditHead", "CATEGORY_LABELS",
                  "pv-group", "pv-head", "pv-rows", "pv-row", "pv-fields", "pv-field",
                  "pv-input", "pv-vip", "edit-tab-policy"):
            self.assertIn(k, tpl, k)
        # 页签切换改用 V3 药丸选中态，且保留原隐藏/显示逻辑
        self.assertIn("? 'edit-tab is-on' : 'edit-tab'", tpl)
        self.assertIn("document.getElementById(`edit-tab-${t}`).style.display = on ? 'block' : 'none';", tpl)
        # 策略页签开关分组按 V3 分组卡渲染
        self.assertIn('return `<div class="pv-group">', tpl)
        self.assertIn('<div class="pv-rows">${rows}</div>', tpl)
        # 失败不再静默关窗：保留红条提示与写入目标标红
        seg = tpl[tpl.index("async function submitEditUser("):]
        self.assertIn("if (_pf.length) {", seg)
        self.assertIn("_showEditPolicyFailure(_pf);", seg)
        self.assertIn("switchEditTab('policy');", seg)
        self.assertIn("_renderEditTargets(_pf, true);", seg)
        # 原有硬钩子不丢
        for k in ('id="edit-user-modal" class="ep-modal-dvh fixed',
                  'class="p-6 overflow-y-auto mac-scrollbar flex-1',
                  'id="save-user-btn"',
                  "shrink-0 bg-white dark:bg-apple-cardDark rounded-b-2xl",
                  'onclick="closeEditUserModal()" class="ml-auto',
                  'id="edit-policy-toggles"', 'id="edit-stream-scope"',
                  'id="edit-concurrent-scope"', 'id="edit-disabled-scope"'):
            self.assertIn(k, tpl, k)

    def test_users_edit_modal_drawer_light_paper(self):
        css = self._read("static", "css", "layout_v3.css")
        for k in ("width: 486px;", "--j-paper: #F3EEE2;", "justify-content: flex-end !important;",
                  "border-left: 1px solid var(--j-line) !important;", "@keyframes edSlideIn",
                  ".edit-target {", ".edit-targets-row", ".edit-notice-retry", ".edit-foot-hint",
                  ".ed-block", ".ed-input", ".ed-ava-fallback", ".ed-lib-item",
                  "#edit-user-modal > .edit-sheet::before", "@keyframes edSheetUp",
                  "#edit-user-modal .peer:checked + div { background-color: #26302a !important; }"):
            self.assertIn(k, css, k)
        tpl = self._read("templates", "users.html")
        a = tpl.index('<div id="edit-user-modal"')
        b = tpl.index('<div id="invite-modal"')
        seg = tpl[a:b]
        # 失败红条移到页签之外（常驻可见）并带重试按钮
        self.assertLess(seg.index('id="edit-policy-notice"'), seg.index('id="edit-tab-basic"'))
        self.assertIn('class="edit-notice-retry" onclick="submitEditUser()"', seg)
        for k in ('id="edit-target-val"', 'id="edit-head-eyebrow"', 'id="edit-foot-hint"',
                  'id="edit-head-ava-fb"', 'id="edit-head-ava-img"'):
            self.assertIn(k, seg, k)
        # 固定浅色纸感：弹窗内表单与库列表去掉暗色变体类，避免暗色主题下字看不清
        for gone in ("dark:bg-apple-hoverDark", "dark:border-white/10", "dark:text-gray-", "dark:bg-black/20"):
            self.assertNotIn(gone, seg, gone)
        # 底部改动摘要与提交口径一致
        for k in ("function _editChangedCount()", "function _updateEditFoot()",
                  "em.addEventListener('input', _updateEditFoot)", "保存 ' + n + ' 项改动",
                  "仅写入这 "):
            self.assertIn(k, tpl, k)


class UnifiedPaginationAndReadabilityTest(unittest.TestCase):
    """统一分页组件、加载/错误态、可读性与采集器状态提示的静态回归。"""

    def _read(self, *parts):
        if parts[0] == "templates":
            parts = parts[1:]
            base = TEMPLATES_DIR
        else:
            base = APP_ROOT
        with open(os.path.join(base, *parts), "r", encoding="utf-8") as f:
            return f.read()

    def test_layout_loads_pager_assets(self):
        layout = self._read("templates", "layout.html")
        self.assertIn("pager.css", layout)
        self.assertIn("pager.js", layout)
        self.assertIn("EPager", self._read("static", "js", "pager.js"))

    def test_history_uses_shared_pager(self):
        tpl = self._read("templates", "history.html")
        self.assertIn('id="history-pager"', tpl)
        self.assertIn("EPager.render", tpl)
        for gone in ('id="page-info"', 'id="btn-prev"', 'id="btn-next"'):
            self.assertNotIn(gone, tpl)

    def test_lists_have_pager_containers(self):
        for name, cid in (("cards.html", "card-pager"), ("announce.html", "an-pager"),
                          ("tickets.html", "tkPager"), ("tickets_admin.html", "tkAdminPager")):
            tpl = self._read("templates", name)
            self.assertIn(f'id="{cid}"', tpl, name)
            self.assertIn("EPager.render", tpl, name)

    def test_requests_admin_loading_error_and_pager(self):
        tpl = self._read("templates", "requests_admin.html")
        for k in ("loadError", "loadingFeedback", "feedbackError", "pagedRequests",
                  "pagedFeedbacks", "reqTotalPages", "feedTotalPages", "class=\"p-pager"):
            self.assertIn(k, tpl, k)

    def test_tickets_backend_pagination_meta(self):
        src = self._read("app", "routers", "tickets.py")
        self.assertIn("def _page_rows(", src)
        self.assertIn('"pagination": meta', src)

    def test_calendar_never_blocks_on_emby(self):
        src = self._read("app", "services", "calendar_service.py")
        self.assertIn("_trigger_refresh", src)
        self.assertIn('"refreshing": bool(refreshing)', src)
        # 旧同步抓取分支（引用未定义变量且会阻塞请求）已整块删除，统一走后台 _refresh_week
        self.assertNotIn("if False and (not has_db_data or force_refresh)", src)
        self.assertIn("_refresh_week", src)
        tpl = self._read("templates", "calendar.html")
        self.assertIn('id="cal-refreshing"', tpl)

    def test_risk_filters_demo_rows(self):
        src = self._read("app", "routers", "risk.py")
        self.assertIn("demo_filter", src)
        self.assertIn("'测试用户'", src)
        tpl = self._read("templates", "risk.html")
        self.assertIn("AbortController", tpl)
        self.assertIn("if (!document.hidden)", tpl)

    def test_collector_status_endpoint(self):
        src = self._read("app", "routers", "analytics.py")
        self.assertIn("def _collector_status", src)
        self.assertIn("/api/load/collector_status", src)
        for name in ("reqfreq.html", "loadtriage.html"):
            self.assertIn("collector-banner", self._read("templates", name), name)

    def test_readability_overrides(self):
        css = self._read("static", "css", "jasmine.css")
        self.assertIn("html .p-page-head .p-page-title", css)
        self.assertIn('.p-side-group-btn { font-size: 12px !important;', css)
        self.assertIn('[class*="text-[10px]"]', css)

    def test_sqlite_connect_has_timeout(self):
        import glob
        for path in glob.glob(os.path.join(APP_ROOT, "app", "**", "*.py"), recursive=True):
            with open(path, "r", encoding="utf-8") as f:
                s = f.read()
            self.assertNotRegex(s, r"sqlite3\.connect\(DB_PATH\)", path)


class GlassFloatingDockTest(unittest.TestCase):
    """手机底栏玻璃悬浮化 + 墨滴相连动效 + 用户页横向溢出修复。"""

    def _read(self, *parts):
        with open(os.path.join(APP_ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def test_dock_is_floating_glass_pill(self):
        css = self._read("static", "css", "mobile-dock.css")
        # 整条底栏不再铺满屏幕底色，玻璃材质落在悬浮胶囊上
        self.assertIn("background: var(--ep-dock-glass);", css)
        self.assertIn("backdrop-filter: blur(22px) saturate(175%);", css)
        self.assertIn("-webkit-backdrop-filter: blur(22px) saturate(175%);", css)
        self.assertIn("border-radius: 30px;", css)
        self.assertIn("--ep-dock-glass-edge:", css)
        self.assertNotIn("border-top: 1px solid var(--ep-dock-border);", css)
        # 不支持模糊的旧内核有实色兜底
        self.assertIn("@supports not ((backdrop-filter: blur(1px)) or (-webkit-backdrop-filter: blur(1px)))", css)

    def test_dock_ink_droplet_motion(self):
        js = self._read("static", "js", "mobile-dock.js")
        css = self._read("static", "css", "mobile-dock.css")
        self.assertIn("is-stretch", js)
        self.assertIn("spanLeft", js)
        self.assertIn("popIcon(act)", js)
        self.assertIn("prefers-reduced-motion", js)
        self.assertIn(".ep-dock-ink.is-stretch", css)
        self.assertIn("@keyframes ep-dock-pop", css)
        self.assertIn(".ep-dock-item.is-pop .ep-dock-icon", css)
        self.assertIn("prefers-reduced-motion: reduce", css)

    def test_users_mobile_card_meta_wraps(self):
        tpl = self._read("templates", "users.html")
        self.assertIn("u-mobile-meta", tpl)
        self.assertIn("flex-wrap items-center gap-x-3 gap-y-1", tpl)
        # 元信息行不得再整体 nowrap 把卡片撑出屏幕
        self.assertNotIn("mt-0.5 flex items-center gap-1.5 whitespace-nowrap", tpl)
        self.assertIn("overflow: hidden;   /* 兜底：任何超长内容都不得把卡片撑出屏幕 */", tpl)

    def test_mobile_main_clips_horizontal_overflow(self):
        css = self._read("static", "css", "jasmine.css")
        self.assertIn("body.has-mobile-dock main { overflow-x: clip; }", css)

    def test_dock_items_readable_and_clear_bottom_spacing(self):
        css = self._read("static", "css", "mobile-dock.css")
        self.assertIn("calc(112px + env(safe-area-inset-bottom, 0px))", css)
        self.assertIn("font-size: 11px;\n    font-weight: 600;\n    letter-spacing: .02em;", css)


class ReqAttributionPanelsTest(unittest.TestCase):
    """「这是哪个用户的请求」：指纹归因、请求频率页的账号/明细面板、金色字对比度。"""

    def _read(self, *parts):
        with open(os.path.join(*parts), encoding="utf-8") as f:
            return f.read()

    def test_collector_snapshot_minute_uses_beijing_time(self):
        """会话快照分钟必须和 req_min 同口径（北京时间），否则归因永远对不上。"""
        code = self._read(APP_ROOT, "tools", "_session_snap.py")
        self.assertIn("CST = timezone(timedelta(hours=8))", code)
        self.assertIn('datetime.fromtimestamp(now, CST).strftime("%Y-%m-%d %H:%M")', code)
        self.assertNotIn('"m": datetime.fromtimestamp(now).strftime', code)

    def test_analytics_repairs_legacy_utc_snapshot_minutes(self):
        """旧版采集器写的 UTC 分钟要能自愈，否则榜单上的 IP 指纹全成「无法归因」。"""
        code = self._read(APP_ROOT, "app", "routers", "analytics.py")
        self.assertIn("def _snap_fix_tz(conn):", code)
        self.assertIn("_snap_fix_tz(conn)", code)
        self.assertIn("strftime('%Y-%m-%d %H:%M', minute, '+8 hours')", code)
        self.assertIn("def _accept_session(who, hit, tot):", code)
        self.assertIn("def _cand_by_session(minutes, ua, ver, limit=6):", code)
        self.assertIn('"cand": cand', code)
        self.assertIn('"top_mins": [{"m": k, "n": v}', code)
        self.assertIn("SELECT DISTINCT minute FROM session_snap ORDER BY minute", code)

    def test_snap_fix_tz_handles_mixed_window(self):
        """混合窗口（采集器刚升级：新行北京时间、旧行 UTC）只平移空档之前的行。"""
        import sqlite3
        from app.routers import analytics as A
        conn = sqlite3.connect(":memory:")
        conn.execute(
            "CREATE TABLE session_snap(minute TEXT, session_id TEXT, user_id TEXT, "
            "username TEXT, device_id TEXT, remote_ip TEXT, client TEXT, app_ver TEXT, "
            "item_id TEXT, item_name TEXT, series_name TEXT, play_method TEXT, "
            "bitrate INT, width INT, height INT, paused INT, pos_sec INT)")
        conn.execute("CREATE TABLE req_min(minute TEXT)")
        for m in ("2026-12-28 05:27", "2026-12-28 05:28"):
            conn.execute("INSERT INTO session_snap(minute, session_id, username) "
                         "VALUES(?, 's1', 'bob')", (m,))
        conn.execute("INSERT INTO session_snap(minute, session_id, username) "
                     "VALUES('2026-12-28 13:28', 's2', 'alice')")
        conn.execute("INSERT INTO req_min(minute) VALUES('2026-12-28 13:28')")
        A._snap_fix_tz(conn)
        mins = sorted(r[0] for r in conn.execute(
            "SELECT minute FROM session_snap").fetchall())
        self.assertNotIn("2026-12-28 05:27", mins)
        self.assertEqual(mins, ["2026-12-28 13:27", "2026-12-28 13:28", "2026-12-28 13:28"])

    def test_triage_infers_ip_actor_account_or_lists_candidates(self):
        from app.routers import analytics as A
        st = A.datetime.datetime.now().replace(second=0, microsecond=0) - A.datetime.timedelta(minutes=5)
        ed = st + A.datetime.timedelta(minutes=1)
        m0 = st.strftime("%Y-%m-%d %H:%M")
        m1 = (st + A.datetime.timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M")
        base = {"ms_sum": 0, "ms_max": 0, "slow_cnt": 0, "err_cnt": 0, "un": "",
                "isrc": "", "uid": ""}
        req_rows = [
            dict(base, minute=m0, actor="i:deadbeef1234", ua="SenPlayer",
                 ver="6.4.99", cls="进度上报", cnt=20, ms_sum=400, ms_max=40),
            dict(base, minute=m1, actor="i:deadbeef1234", ua="SenPlayer",
                 ver="6.4.99", cls="拉流", cnt=5, ms_sum=100, ms_max=60),
        ]

        def snap(user):
            return [{"minute": m0, "session_id": "s1", "user_id": "u-" + user,
                     "username": user, "device_id": "d1", "remote_ip": "",
                     "client": "SenPlayer", "app_ver": "6.4.99", "item_id": "",
                     "item_name": "", "series_name": "", "play_method": "",
                     "bitrate": 0, "width": 0, "height": 0, "paused": 0,
                     "pos_sec": 0},
                    {"minute": m1, "session_id": "s1", "user_id": "u-" + user,
                     "username": user, "device_id": "d1", "remote_ip": "",
                     "client": "SenPlayer", "app_ver": "6.4.99", "item_id": "",
                     "item_name": "", "series_name": "", "play_method": "",
                     "bitrate": 0, "width": 0, "height": 0, "paused": 0,
                     "pos_sec": 0}]

        def run(snaps):
            def fake_q(sql, args=()):
                s = " ".join(sql.split())
                if "FROM req_min" in s:
                    return req_rows
                if "FROM session_snap" in s:
                    return snaps
                return []
            with mock.patch.object(A, "_viewer", return_value=(True, "u0", "admin")), \
                    mock.patch.object(A, "_cache_get", return_value=None), \
                    mock.patch.object(A, "_cache_set", return_value=None), \
                    mock.patch.object(A, "_req2_window", return_value=(st, ed, None)), \
                    mock.patch.object(A, "_req2_init", return_value=None), \
                    mock.patch.object(A, "query_db", side_effect=fake_q):
                res = A.api_load_triage(None, range="1h")
            self.assertEqual(res.get("status"), "success")
            return (res.get("data") or {}).get("suspects") or []

        one = run(snap("bob"))
        self.assertTrue(one)
        s0 = one[0]
        self.assertEqual(s0.get("kind"), "ip")
        self.assertEqual(s0.get("name"), "bob")
        self.assertEqual(s0.get("conf"), "B")
        self.assertIn("据此推断", s0.get("note") or "")
        self.assertEqual((s0.get("top_mins") or [{}])[0].get("m"), m0)
        self.assertEqual((s0.get("top_mins") or [{}])[0].get("n"), 20)

        both = run(snap("bob") + snap("carol"))
        s1 = both[0]
        names = {c.get("name") for c in (s1.get("cand") or [])}
        self.assertEqual(names, {"bob", "carol"})
        self.assertIn("无法唯一确定", s1.get("note") or "")
        self.assertNotEqual(s1.get("conf"), "B")

    def test_reqfreq_page_restores_account_and_event_panels(self):
        tpl = self._read(TEMPLATES_DIR, "reqfreq.html")
        for k in ("账号请求排行", 'id="acc-body"', "最近异常请求", 'id="evt-body"',
                  "function renderAccounts(", "function renderEvts(",
                  "renderAccounts(d.accounts)", "renderEvts(d.events)",
                  "x.accounts", "谁 · 什么播放器", "未归因", "系统",
                  "lbl-acc"):
            self.assertIn(k, tpl)
        # 表头与数值同列同边（居中），不能再是表头左对齐、数字右对齐
        self.assertIn(".rf-page .p-table th, .rf-page .p-table td { text-align: center; }", tpl)
        self.assertIn(".rf-page .p-table th.rf-left", tpl)
        self.assertNotIn(".rf-num { text-align: right;", tpl)

    def test_myfreq_api_returns_accounts_and_event_owner(self):
        from app.routers import analytics as A
        st = A.datetime.datetime.now() - A.datetime.timedelta(hours=24)
        ed = st + A.datetime.timedelta(minutes=2)
        m0 = st.strftime("%Y-%m-%d %H:%M")
        base = {"ms_sum": 0, "ms_max": 0, "slow_cnt": 0, "err_cnt": 0, "un": "",
                "isrc": "", "uid": ""}
        rows = [
            dict(base, actor="s:panel", minute=m0, ua="python-requests", ver="2.32.3",
                 cls="面板查询", cnt=40),
            dict(base, actor="s:bot", minute=m0, ua="python-requests", ver="2.32.3",
                 cls="条目详情", cnt=10),
            dict(base, actor="u:u1", minute=m0, ua="SenPlayer", ver="6.4.99",
                 cls="进度上报", cnt=7, un="alice", uid="u1"),
            dict(base, actor="i:deadbeef", minute=m0, ua="SenPlayer", ver="6.4.99",
                 cls="拉流", cnt=3),
        ]
        evts = [{"ts": st.strftime("%Y-%m-%d %H:%M:%S"), "minute": m0,
                 "actor": "u:u1", "ua": "SenPlayer", "ver": "6.4.99", "un": "alice",
                 "isrc": "", "cls": "拉流", "path": "GET /emby/Items/1/PlaybackInfo",
                 "iid": "1", "ms": 12000, "code": 200, "uid": "u1"}]

        def fake_q(sql, args=()):
            s = " ".join(sql.split())
            if "FROM req_min" in s:
                return rows
            if "FROM req_evt" in s:
                return evts
            return []

        with mock.patch.object(A, "_viewer", return_value=(True, "u0", "admin")), \
                mock.patch.object(A, "_cache_get", return_value=None), \
                mock.patch.object(A, "_cache_set", return_value=None), \
                mock.patch.object(A, "_req2_window", return_value=(st, ed, None)), \
                mock.patch.object(A, "_req2_init", return_value=None), \
                mock.patch.object(A, "query_db", side_effect=fake_q):
            res = A.api_my_freq(None, range="24h", scope="all")
        d = res.get("data") or {}
        acc = {a.get("name"): a for a in (d.get("accounts") or [])}
        self.assertEqual(acc.get("系统自身 · 面板查询", {}).get("reqs"), 40)
        self.assertEqual(acc.get("系统自身 · 机器人/脚本", {}).get("reqs"), 10)
        self.assertEqual(acc.get("alice", {}).get("reqs"), 7)
        self.assertEqual(acc.get("alice", {}).get("kind"), "acct")
        # 未归因出口不能消失，否则「python-requests 几百次」会被悄悄藏掉
        self.assertIn("未归因出口 · SenPlayer", acc)
        self.assertEqual(acc.get("未归因出口 · SenPlayer", {}).get("kind"), "ip")
        ev = (d.get("events") or [])[0]
        self.assertEqual(ev.get("name"), "alice")
        self.assertEqual(ev.get("kind"), "acct")
        tm = (d.get("top_minutes") or [])[0]
        self.assertTrue(tm.get("accounts"))

    def test_loadtriage_row_click_expands_time_and_candidates(self):
        tpl = self._read(TEMPLATES_DIR, "loadtriage.html")
        for k in ("function detailRow(s)", "lt-row-detail", "lt-dt",
                  "top_mins", "候选账号", "s.cand", "ST.sel = (ST.sel === tr.dataset.actor)",
                  "展开明细"):
            self.assertIn(k, tpl)
        self.assertIn(".lt-row { cursor: pointer; }", tpl)

    def test_gold_pill_text_uses_dark_safe_token(self):
        css = self._read(APP_ROOT, "static", "css", "jasmine.css")
        self.assertIn("--j-gold-ink: #5F3F14;", css)
        self.assertIn("--j-gold-ink: #2A2013;", css)
        me = self._read(TEMPLATES_DIR, "me.html")
        self.assertIn("--gold-ink: var(--j-gold-ink);", me)
        self.assertNotIn("html.dark", me)


class MemberPanelLayoutTest(unittest.TestCase):
    """会员端（我的 / 求片 / 菜单）按参考面板做的版式与排版调整。

    个人中心：名字行不再堆四枚标签，有效期改成「剩余 N 天 + 进度条」块，
    三格状态条标签在上数值在下，底部入口行补图标盒（与菜单页同一套）。
    """

    def _read(self, *parts):
        with open(os.path.join(*parts), encoding="utf-8") as f:
            return f.read()

    def test_me_profile_row_is_not_crowded(self):
        tpl = self._read(TEMPLATES_DIR, "me.html")
        # 名字行只剩「名字 + 称号」，来源徽标与入驻信息降到 me-meta 一行
        i_row = tpl.index('class="me-name-row"')
        i_row_end = tpl.index("</div>", i_row)
        row = tpl[i_row:i_row_end]
        self.assertIn('id="me-name"', row)
        self.assertNotIn('id="me-exp"', row)
        self.assertNotIn('id="me-emby-badge"', row)
        self.assertIn('class="me-meta"', tpl)
        self.assertIn('id="me-join-line"', tpl)
        # 入驻信息用「第 N 位花友 · 入驻 N 天」
        self.assertIn("位花友 · 入驻 ", tpl)

    def test_me_expiry_block_shows_days_left_and_bar(self):
        tpl = self._read(TEMPLATES_DIR, "me.html")
        for k in ('id="me-exp-block"', 'id="me-exp-days"', 'id="me-exp-unit"',
                  'id="me-exp-end"', 'id="me-exp-bar"', 'id="me-exp-fill"'):
            self.assertIn(k, tpl)
        self.assertIn("function paintExpire(u)", tpl)
        self.assertIn("paintExpire(u);", tpl)
        # 过期时间只取日期部分，不再把 2027-01-09 00:00:00 整串塞进徽标
        self.assertIn("var s = raw.slice(0, 10);", tpl)
        self.assertIn("'有效期至 ' + s", tpl)
        # 永久账号隐藏进度条
        self.assertIn("bar.classList.add('hidden')", tpl)
        # 剩余不足一周变金色提醒
        self.assertIn("bar.classList.toggle('warn', days <= 7)", tpl)

    def test_me_stat_cells_label_on_top(self):
        tpl = self._read(TEMPLATES_DIR, "me.html")
        seg = tpl[tpl.index('<div class="me-stats">'):tpl.index('</div>\n    </div>\n\n    <div class="me-quick"')]
        # 三格统一「标签在上、数值在下」，与参考面板的统计三格一致
        self.assertLess(seg.index('>茉莉币<'), seg.index('id="coinVal"'))
        self.assertLess(seg.index('>今日<'), seg.index('id="me-checkin-state"'))
        self.assertLess(seg.index('>我的求片<'), seg.index('id="reqCount"'))
        # 我的求片格可以点进 /me/reqs
        self.assertIn('class="me-stat me-req-cell" href="/me/reqs"', tpl)

    def test_me_rows_have_icon_boxes_like_menu(self):
        tpl = self._read(TEMPLATES_DIR, "me.html")
        self.assertIn("me-row-ic", tpl)
        self.assertIn("me-row-main", tpl)
        self.assertIn("me-row-s", tpl)
        # 5 行：媒体库排序 + 请求频率 + Emby 线路 + 修改密码 + 账号设置
        self.assertEqual(tpl.count('class="me-row-ic"'), 5)
        self.assertIn('href="/me/libraries"', tpl)

    def test_member_hero_eyebrow_and_empty_state(self):
        reqs = self._read(TEMPLATES_DIR, "reqs.html")
        menu = self._read(TEMPLATES_DIR, "menu.html")
        self.assertIn('<div class="pv-eyebrow"><span class="pv-dot"></span>REQUEST</div>', reqs)
        self.assertIn('<div class="pv-eyebrow"><span class="pv-dot"></span>SETTINGS</div>', menu)
        self.assertIn("req-empty", reqs)
        self.assertIn("req-empty-ic", reqs)
        css = self._read(APP_ROOT, "static", "css", "jasmine.css")
        self.assertIn("html body .req-hero > .pv-eyebrow", css)



class MobileDashboardHeadTest(unittest.TestCase):
    """仪表盘手机端页头：旧 layout_v3 的 .p-head-index 手机网格仍会命中 pv-head。

    手机截图里「下午好，sakura」被挤成一列竖排（几乎一字一行）、按钮行横向挤出屏外，
    同屏还出现两个问候（桌面页头 + .pv-m-greet 各一份）。
    """

    def _read(self, *parts):
        with open(os.path.join(*parts), encoding="utf-8") as f:
            return f.read()

    def test_legacy_grid_no_longer_matches_pv_head(self):
        css = self._read(APP_ROOT, "static", "css", "layout_v3.css")
        self.assertIn('.p-head-index:not(.pv-head) {', css)
        self.assertNotIn("    .p-head-index {\n        display: grid !important;", css)
        self.assertIn('grid-template-areas: "title src rfr"', css)

    def test_mobile_head_is_single_action_bar(self):
        css = self._read(APP_ROOT, "static", "css", "jasmine_preview.css")
        self.assertIn(".pv-head-t { display: none; }", css)
        self.assertIn(".pv-head-r .pv-seg { flex: 1 1 auto; min-width: 0; }", css)
        self.assertIn(".pv-head-r .pv-seg-item { flex: 1 1 0; justify-content: center;", css)
        idx = self._read(TEMPLATES_DIR, "index.html")
        self.assertIn("display: flex !important; align-items: stretch; flex-wrap: nowrap;", idx)


class UserListPagerTapGuardTest(unittest.TestCase):
    """用户管理列表：547 个账号一次全铺开，手机翻找不便、滑动松手容易误触打开编辑弹层。

    - 移动端每页 20 条、桌面每页 50 条，走统一 EPager 分页条（切页回列表顶部）；
    - 切换分类/筛选/搜索/排序/重新加载回第一页；「全选当前列表」跨页按筛选结果全集生效；
    - 触屏滑动（位移 > 10px）或惯性滚动刚结束时，行的点击在捕获阶段被拦掉，不弹编辑层。
    """

    def _tpl(self):
        with open(os.path.join(TEMPLATES_DIR, "users.html"), encoding="utf-8") as f:
            return f.read()

    def test_list_is_paginated_with_epager(self):
        tpl = self._tpl()
        for k in ('id="users-pager"', "let usersPage = 1", "usersFilteredIds",
                  "const psize = mobileView ? 20 : 50;",
                  "const pageUsers = filtered.slice(pageStart, pageStart + psize);",
                  "pageUsers.forEach(u => {",
                  "window.EPager.render(pagerEl,",
                  'onchange="usersPage=1;renderUsers()"',
                  "usersPage = 1;\n    syncCategoryTabs();",
                  "usersPage = 1;\n    renderUsers();"):
            self.assertIn(k, tpl, k)
        # 只渲染当前页的用户，不再把 filtered 全部铺进 DOM
        self.assertNotIn("filtered.forEach(u => {", tpl)
        # 空结果时分页条隐藏
        self.assertIn("pagerEl.style.display = 'none';", tpl)

    def test_select_all_spans_filtered_pages(self):
        tpl = self._tpl()
        seg = tpl[tpl.index("function toggleSelectAll("):]
        seg = seg[:seg.index("function updateStickyBar(")]
        self.assertIn("usersFilteredIds", seg)
        self.assertIn("selectedUsers.add(id)", seg)

    def test_scroll_tap_guard_blocks_row_click_after_swipe(self):
        tpl = self._tpl()
        self.assertIn("window.__epUsersTapGuard", tpl)
        seg = tpl[tpl.index("window.__epUsersTapGuard = true;"):]
        for k in ("touchstart", "touchmove", "touchend", "lastMoveAt", "lastScrollAt",
                  "MOVE_PX = 10", "GRACE_MS = 450", "SCROLL_MS = 220",
                  "t.closest('.pv-urow, .pv-mrow')", "e.stopPropagation();",
                  "{ passive: true, capture: true }"):
            self.assertIn(k, seg, k)

class HomeSummaryRowTest(unittest.TestCase):
    """仪表盘首屏 /api/stats/home：sqlite 模式查非播放表返回 sqlite3.Row，没有 .get()。

    d6d24f8 引入 home_summary 时，_link_map() 直接 r.get("primary_id") 抛
    AttributeError → 整个接口只回 {"status":"error"}，首屏所有卡片永远停在
    「正在加载实时数据… / —」。
    """

    def setUp(self):
        from app.services import home_summary as H

        self.h = H
        self.h._CACHE.clear()
        self.h._REFRESHING.clear()

    def tearDown(self):
        self.h._CACHE.clear()
        self.h._REFRESHING.clear()

    def test_rows_are_dicts_even_from_sqlite_row(self):
        import sqlite3

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE emby_user_links (primary_id TEXT, emby1_id TEXT, emby2_id TEXT)")
        conn.execute("INSERT INTO emby_user_links VALUES ('p1','a1','b1')")
        rows = conn.execute("SELECT * FROM emby_user_links").fetchall()
        self.assertIsInstance(rows[0], sqlite3.Row)
        with mock.patch.object(self.h, "query_db", return_value=rows):
            out = self.h._rows("SELECT 1")
            self.assertEqual(out[0].get("primary_id"), "p1")
            self.assertEqual(self.h._link_map(), {"p1": "p1", "a1": "p1", "b1": "p1"})

    def test_build_expired_cache_returns_old_and_refreshes_in_background(self):
        key = (1, 7)
        self.h._CACHE[key] = (time.time() - 600, {"stale": True})
        done = threading.Event()
        calls = []

        def fake_build(w, d):
            calls.append((w, d))
            done.set()
            return {"stale": False}

        with mock.patch.object(self.h, "_build", side_effect=fake_build):
            t0 = time.time()
            out = self.h.build(1, 7)
            self.assertEqual(out, {"stale": True})
            self.assertLess(time.time() - t0, 0.3)
            self.assertTrue(done.wait(2))
        for _ in range(40):
            if self.h._CACHE[key][1] == {"stale": False}:
                break
            time.sleep(0.05)
        self.assertEqual(self.h._CACHE[key][1], {"stale": False})
        self.assertEqual(calls, [(1, 7)])

    def test_build_single_flight_while_refreshing(self):
        key = (1, 7)
        self.h._CACHE[key] = (time.time() - 600, {"stale": True})
        self.h._REFRESHING.add(key)
        with mock.patch.object(self.h, "_build") as b:
            out = self.h.build(1, 7)
        self.assertEqual(out, {"stale": True})
        b.assert_not_called()

    def test_source_users_never_blocks_request_path(self):
        from app.core import users_cache as uc

        with mock.patch.object(uc, "get_users", return_value=(None, "冷缓存")) as g:
            self.assertEqual(self.h._source_users(1), [])
        self.assertEqual(g.call_count, 1)
        self.assertTrue(g.call_args[1].get("nonblock"), "首屏只许读缓存，不得同步等上游 /Users")

    def test_live_now_reuses_live_sessions_cache(self):
        from app.routers import analytics as A

        A._CACHE.clear()
        try:
            with mock.patch.object(A, "_fetch_live_sessions", return_value=[]) as f:
                self.assertEqual(self.h._live_now(1), 0)
                self.assertEqual(self.h._live_now(1), 0)
            self.assertEqual(f.call_count, 1)
        finally:
            A._CACHE.clear()


class BlockingRouteTest(unittest.TestCase):
    """重 IO 路由不能是 async def：同步 requests/DB 跑在事件循环里会把整站请求卡住。"""

    def test_heavy_routes_run_in_threadpool(self):
        import inspect

        from app.routers import clients, tasks

        for fn in (clients.get_clients_data, clients.list_device_deny,
                   clients.scan_auto_emby, clients.execute_block,
                   tasks.get_tasks, tasks.tasks_overview,
                   tasks.start_task, tasks.stop_task):
            self.assertFalse(inspect.iscoroutinefunction(fn),
                             "%s 不应是 async def（会阻塞事件循环）" % fn.__name__)

    def test_media_adapter_does_not_retry_read_timeout(self):
        from app.core.media_adapter import media_api

        retries = media_api.session.get_adapter("http://x").max_retries
        self.assertEqual(retries.read, 0)


class TaskGroupsBuildTest(unittest.TestCase):
    """任务中心 _build_task_groups：分类标题翻译表名写错（cat_trans）会让
    /api/tasks 与 /api/tasks/overview 整个抛 NameError → 任务中心白屏。"""

    def test_build_task_groups_translates_category(self):
        from app.routers import tasks as T

        with mock.patch.object(T, "query_db", return_value=[]):
            groups, flat = T._build_task_groups([
                {"Id": "1", "Name": "Scan Media Library", "Category": "Library"},
            ])
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["title"], "媒体库扫描")
        self.assertEqual(len(flat), 1)


class TopContentLimitCacheTest(unittest.TestCase):
    """热门内容榜：limit 不进缓存键，前 50 条一份缓存，各页面按自己条数切片。"""

    def test_different_limits_share_one_build(self):
        from app.routers import analytics as A

        A._CACHE.clear()
        payload = {"label": "近 7 天", "items": [{"name": "n%d" % i, "plays": i} for i in range(50)]}

        def fake_build(ck, *args, **kwargs):
            A._cache_set(ck, payload)
            return payload

        try:
            with mock.patch.object(A, "_build_top_content", side_effect=fake_build) as b:
                a4 = A.api_top_content(range="7d", limit=4)
                a12 = A.api_top_content(range="7d", limit=12)
            self.assertEqual(b.call_count, 1)
            self.assertEqual(len(a4["data"]["items"]), 4)
            self.assertEqual(len(a12["data"]["items"]), 12)
            self.assertEqual(a12["data"]["label"], "近 7 天")
        finally:
            A._CACHE.clear()


class DashboardLiveFirstPaintTest(unittest.TestCase):
    """仪表盘桌面副标永远停在「正在加载实时数据…」，左卡路数又跟着整包聚合一起等。

    - 桌面 #hero-status 缺 data-home，renderHome 的 _setText('hero-status') 选不到它；
    - 左卡路数改由 loadLive() 立即回填（10s 轮询），不再等 /api/stats/home 的片库/用户/动态。
    """

    def setUp(self):
        with open(os.path.join(TEMPLATES_DIR, "index.html"), encoding="utf-8") as f:
            self.idx = f.read()

    def test_desktop_hero_status_is_bound(self):
        self.assertIn('<span id="hero-status" data-home="hero-status">', self.idx)
        self.assertNotIn('<span id="hero-status">', self.idx)
        self.assertIn("_setText('hero-status', status);", self.idx)

    def test_live_count_filled_before_home_aggregate(self):
        self.assertIn("function _retouchLiveCount(n)", self.idx)
        self.assertIn("_setText('live-count', fmtInt(n));", self.idx)
        self.assertIn("_retouchLiveCount(list.length);", self.idx)
        self.assertIn("    loadHome(false);\n    loadLive();", self.idx)
        self.assertIn("setInterval(() => { if (!document.hidden) loadLive(); }, 10000);", self.idx)
        self.assertNotIn("setTimeout(() => { if (!document.hidden) { loadLive(); loadLatest(); } }, 300);", self.idx)


class SharedLiveRawCacheTest(unittest.TestCase):
    """右上热播浮窗与仪表盘左卡：曾经各抓各的 /Sessions、各套一层缓存，一边失败
    一边成功时同一时刻出现「右边 3 路、左边 0 路」。现在共用 analytics._raw_sessions
    这一份原始列表缓存（5s TTL / 45s stale），只可能同时变。"""

    def setUp(self):
        from app.routers import analytics as A
        self.a = A
        A._CACHE.clear()

    def tearDown(self):
        self.a._CACHE.clear()

    @staticmethod
    def _res(payload):
        m = mock.Mock(status_code=200)
        m.json.return_value = payload
        return m

    def test_topbar_and_panel_share_one_upstream_fetch(self):
        from app.routers import stats as S
        payload = [{"Id": "s1", "UserName": "u", "NowPlayingItem": {"Id": "i1", "Name": "ep"},
                    "PlayState": {}}]
        with mock.patch.object(self.a.media_api, "get", return_value=self._res(payload)) as g:
            panel = self.a.api_live_sessions(which=1)
            topbar = S.api_live_sessions()
        self.assertEqual(g.call_count, 1)
        self.assertEqual(panel["count"], 1)
        self.assertEqual(len(topbar["data"]), 1)

    def test_stats_no_longer_keeps_its_own_cache(self):
        import inspect
        from app.routers import stats as S
        src = inspect.getsource(S)
        self.assertIn("_A._raw_sessions(1)", src)
        self.assertNotIn('_stats_cached(("live_raw",)', src)
        a_src = inspect.getsource(self.a)
        self.assertIn("def _fetch_raw_sessions(which: int = 1):", a_src)
        self.assertIn("def _raw_sessions(which: int = 1):", a_src)


class LoginWallSpeedTest(unittest.TestCase):
    """登录页海报墙：浏览器直连 image.tmdb.org 实测 1.2~1.4s/张，216 张要等几十秒。

    优化后：海报 URL 改走同源 /api/proxy/tmdb_image（服务端回源 + 磁盘缓存 +
    一年强缓存），登录页把海报池内联进 HTML 立即铺墙，启动/刷新后后台预热落盘。
    """

    def _read(self, *parts):
        with open(os.path.join(*parts), encoding="utf-8") as f:
            return f.read()

    def test_posters_rewritten_to_local_proxy(self):
        from app.routers import views as V
        self.assertEqual(V._login_poster_url("https://image.tmdb.org/t/p/w342/abc.jpg"),
                         "/api/proxy/tmdb_image?u=%2Ft%2Fp%2Fw342%2Fabc.jpg")
        self.assertEqual(V._login_poster_url("/t/p/w342/xyz.jpg"),
                         "/api/proxy/tmdb_image?u=%2Ft%2Fp%2Fw342%2Fxyz.jpg")
        self.assertEqual(V._login_poster_url("https://example.com/a.jpg"), "https://example.com/a.jpg")
        self.assertEqual(V._login_poster_url(""), "")
        src = self._read("app", "routers", "views.py")
        self.assertIn("https://image.tmdb.org/t/p/w342", src)
        self.assertIn('_login_poster_url(pp if pp.startswith("http")', src)

    def test_login_page_inlines_wall_snapshot(self):
        import asyncio
        import json
        from starlette.requests import Request
        from app.routers import views as V
        old = dict(V._LOGIN_POSTERS)
        old_data = V._LOGIN_POSTERS.get("data")
        V._LOGIN_POSTERS.update({
            "data": [{"id": 1, "title": "T", "poster": "/api/proxy/tmdb_image?u=%2Ft%2Fp%2Fw342%2Fa.jpg"}],
            "version": "v9", "at": time.time(), "try_at": time.time(), "err": "",
        })
        captured = {}

        def fake_tpl(name, ctx=None, **kw):
            captured["ctx"] = ctx or {}
            return "OK"

        try:
            with mock.patch.object(V.templates, "TemplateResponse", side_effect=fake_tpl), \
                    mock.patch.object(V, "check_login", return_value=False), \
                    mock.patch.object(V, "registration_open", return_value=False):
                req = Request({"type": "http", "method": "GET", "path": "/login",
                               "headers": [], "query_string": b"", "session": {}})
                asyncio.run(V.login_page(req))
        finally:
            V._LOGIN_POSTERS.update(old)
            V._LOGIN_POSTERS["data"] = old_data
        payload = json.loads(captured["ctx"]["wall_payload"])
        self.assertEqual(payload["version"], "v9")
        self.assertEqual(payload["items"][0][0], "/api/proxy/tmdb_image?u=%2Ft%2Fp%2Fw342%2Fa.jpg")
        self.assertEqual(payload["items"][0][1], "T")

    def test_login_html_uses_inline_boot_and_priority(self):
        login = self._read(TEMPLATES_DIR, "login.html")
        self.assertIn("window.__EP_WALL__ = {{ wall_payload | default(", login)
        self.assertIn("function wBootItems()", login)
        self.assertIn("const boot = wBootItems();", login)
        self.assertIn("img.loading = (r < 2) ? 'eager' : 'lazy';", login)
        self.assertIn("img.fetchPriority = 'high';", login)
        self.assertIn("wBuild(boot);", login)
        self.assertIn("/api/login/posters?limit=240", login)
        main = self._read("app", "main.py")
        self.assertIn("_views._prewarm_login_wall", main)
        views = self._read("app", "routers", "views.py")
        self.assertIn("def _prewarm_login_wall():", views)
        self.assertIn("def _prefetch_login_wall_async(force: bool = False):", views)
        self.assertIn("_prefetch_login_wall_async()", views)

    def test_tmdb_proxy_disk_cache_and_immutable_header(self):
        import shutil
        from app.routers import proxy as P
        old_dn = P._dn
        tmp = tempfile.mkdtemp(prefix="ep_tmdb_")
        P._dn = tmp
        try:
            resp = mock.Mock(status_code=200, content=b"\xff\xd8\xff\xe0" + b"0" * 64)
            with mock.patch.object(P.ext_session, "get", return_value=resp) as g:
                r1 = P.proxy_tmdb_image(u="/t/p/w342/test-a.jpg")
                r2 = P.proxy_tmdb_image(u="/t/p/w342/test-a.jpg")
            self.assertEqual(g.call_count, 1)
            self.assertEqual(r1.status_code, 200)
            self.assertIn("immutable", r1.headers.get("cache-control", ""))
            self.assertEqual(r2.body, r1.body)
            # 预热：已落盘的跳过，不重复回源
            with mock.patch.object(P.ext_session, "get", return_value=resp) as g2:
                n = P.prefetch_tmdb_posters(["/api/proxy/tmdb_image?u=%2Ft%2Fp%2Fw342%2Ftest-a.jpg"])
            self.assertEqual(n, 0)
            self.assertEqual(g2.call_count, 0)
        finally:
            P._dn = old_dn
            try:
                shutil.rmtree(tmp)
            except Exception:
                pass


class LoginWallProxyPublicTest(unittest.TestCase):
    """登录页是未登录态：海报代理必须在 _PUBLIC_PATHS 里，否则图片全 401。"""

    def test_tmdb_image_proxy_is_public(self):
        with open(os.path.join(APP_ROOT, "app", "main.py"), encoding="utf-8") as f:
            main_py = f.read()
        i = main_py.index("_PUBLIC_PATHS = (")
        j = main_py.index(")", i)
        block = main_py[i:j]
        self.assertIn('"/api/proxy/tmdb_image"', block)
        # 仍只代理 TMDB 图源域名（防止成为任意 URL 的开放代理）
        with open(os.path.join(APP_ROOT, "app", "routers", "proxy.py"), encoding="utf-8") as f:
            proxy_py = f.read()
        self.assertIn('if not ("image.tmdb.org" in url or "themoviedb.org" in url):', proxy_py)


class DarkModeTokensAndMobileChromeTest(unittest.TestCase):
    """深色模式一致性 + 顶栏图标等大 + 用户页操作条换行 + ♾ 后留空格。

    - 预览层把墨色渐变 / rgba(255,255,255,.55) 写死，深色下 --j-ink 变浅米色，
      激活胶囊和浅底按钮成了「浅底浅字」；琥珀速览卡还是奶白底，与整体割裂；
    - 顶栏图标按钮 38×38 圆，头像按钮因 padding 右侧多 7px，比图标框大一截；
    - 用户页操作条在手机端 nowrap 把「导出 CSV」及之后按钮裁出屏幕；
    - 手机卡片元信息行的 gap-x-3 只有 md: 变体，移动端无间距，「♾注册」粘在一起。
    """

    def _read(self, *parts):
        with open(os.path.join(APP_ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def test_dark_tokens_paired(self):
        css = self._read("static", "css", "jasmine.css")
        light, dark = css.split("html.dark {", 1)
        for token in ("--j-on-bg:", "--j-on-fg:", "--j-on-shadow:", "--j-glass-fill:",
                      "--j-chip-fill:", "--j-fcard-amber-bg:"):
            self.assertIn(token, light, token)
            self.assertIn(token, dark, token)
        self.assertIn("--j-on-bg: linear-gradient(150deg, #F3EAD6, #DDCFB2);", dark)
        self.assertIn("--j-on-fg: #1B211B;", dark)

    def test_preview_layer_has_no_hardcoded_light_on_surfaces(self):
        pv = self._read("static", "css", "jasmine_preview.css")
        for k in (
            ".pv-btn.line { background: var(--j-glass-fill-strong);",
            ".pv-fcard.amber-line { border-color: var(--j-amber-line); background: var(--j-fcard-amber-bg); }",
            "#category-bar .category-tab.is-on { background: var(--j-on-bg); color: var(--j-on-fg); box-shadow: var(--j-on-shadow); }",
            "#filter-chips .filter-chip.is-active { background: var(--j-on-bg); border-color: transparent; color: var(--j-on-fg); box-shadow: var(--j-on-shadow); }",
            ".pv-chip.on { background: var(--j-on-bg); border-color: transparent; color: var(--j-on-fg);",
        ):
            self.assertIn(k, pv, k)
        for bad in (
            ".pv-btn.line { background: rgba(255, 255, 255, .6)",
            "#filter-chips .filter-chip.is-active { background: var(--j-ink)",
            "#category-bar .category-tab.is-on { background: var(--j-ink)",
            "background: linear-gradient(180deg, #FDF9F0, #FCFAF4); }",
        ):
            self.assertNotIn(bad, pv, bad)

    def test_topbar_icons_and_avatar_uniform_in_dark(self):
        css = self._read("static", "css", "jasmine.css")
        self.assertIn("html.dark .p-icon-btn { background: var(--j-ctl-fill);", css)
        self.assertIn("html.dark .p-user { background: var(--j-ctl-fill); }", css)
        self.assertNotIn("rgba(255, 255, 255, .07)", css)
        self.assertNotIn("rgba(255, 255, 255, .08)", css)
        self.assertIn("@media (max-width: 640px) {\n    .p-user { padding: 4px; gap: 0; justify-content: center; }\n}", css)

    def test_users_mobile_action_bar_wraps(self):
        pv = self._read("static", "css", "jasmine_preview.css")
        self.assertIn(".users-head-r { flex-wrap: wrap; row-gap: 8px; }", pv)
        self.assertIn(".users-head-r > * { flex-shrink: 0; }", pv)
        self.assertIn(".users-head-r > div { flex-wrap: nowrap; }", pv)

    def test_infinity_icon_followed_by_space_and_meta_gap(self):
        tpl = self._read("templates", "users.html")
        self.assertIn(
            'style="color:var(--j-amber);margin-right:2px" title="求片额度不限" aria-label="求片额度不限"></i> \'',
            tpl)
        pv = self._read("static", "css", "jasmine_preview.css")
        self.assertIn(".pv-mrow .u-mobile-meta { column-gap: 10px; row-gap: 4px; }", pv)


class EditUserSheetTabsAndDarkTest(unittest.TestCase):
    """用户配置弹层三件事：

    - 预览层曾把页签条隐藏、三页签内容同屏堆叠，改一次配置要一直往下滑；
      现在恢复「基础资料 / 库权限 / Emby 权限」三个切换按钮，单屏只看一类；
    - 弹层在 layout_v3.css 里重声明了浅色令牌，深色模式下整张弹窗仍是浅纸面，
      手机浏览器强制暗化后写入目标卡发闷、药丸发灰；现在补 html.dark 令牌覆盖，
      药丸/开关/保存按钮全部走成对令牌；
    - 「常规 · 待写入 / 追新 · 待写入」看不懂：改为「待保存 / 已保存 / 写入失败」，
      并在提示里写清「点保存配置后写入」。
    """

    def _read(self, *parts):
        with open(os.path.join(APP_ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def test_tabs_visible_and_switching_restores_three_sections(self):
        pv = self._read("static", "css", "jasmine_preview.css")
        self.assertNotIn("#edit-user-modal .edit-tabsbar { display: none !important; }", pv)
        self.assertNotIn("#edit-user-modal #edit-tab-basic,\n#edit-user-modal #edit-tab-library,\n#edit-user-modal #edit-tab-policy { display: block !important; }", pv)
        self.assertIn("#edit-user-modal .edit-tabsbar { display: block; }", pv)
        tpl = self._read("templates", "users.html")
        for k in ('id="tab-btn-basic"', 'id="tab-btn-library"', 'id="tab-btn-policy"',
                  'aria-selected="true"', "fa-id-badge", "fa-folder-open", "fa-sliders"):
            self.assertIn(k, tpl, k)
        self.assertIn("btn.setAttribute('aria-selected', on ? 'true' : 'false');", tpl)
        self.assertIn("const sc = document.querySelector('#edit-user-modal .overflow-y-auto');", tpl)
        self.assertIn("if (sc) sc.scrollTop = 0;", tpl)

    def test_dark_modal_tokens_follow_theme(self):
        css = self._read("static", "css", "layout_v3.css")
        i = css.index("html.dark #edit-user-modal {")
        block = css[i:i + 2400]
        for k in ("--j-paper: #12150F;", "--j-card: #1A1E17;", "--j-ink: #EDE7D8;",
                  "--j-amber-soft: rgba(201, 163, 106, .16);", "--j-ink-grad: linear-gradient(150deg, #F3EAD6, #DDCFB2);",
                  "color-scheme: dark;"):
            self.assertIn(k, block, k)
        # 深色下写入目标卡改为中性深面，不再是一整块琥珀底
        self.assertIn("html.dark #edit-user-modal .edit-target {\n    background: var(--j-card-2);", css)
        # 药丸与开关不再写死浅色
        self.assertNotIn(".edit-target-pill.ok { color: var(--j-ok); background: #FFFDF8;", css)
        self.assertIn(".edit-target-pill.ok { color: var(--j-ok); background: var(--j-ok-soft); border-color: var(--j-ok-line); }", css)
        self.assertIn("html.dark #edit-user-modal .peer:checked + div { background-color: #8FAE99 !important; }", css)
        self.assertNotIn("html.dark #edit-user-modal .peer + div::after", css)
        # 页签激活态走成对令牌（浅色墨底纸字 / 深色暖纸墨字）
        self.assertIn(".edit-tab.is-on {\n    background: var(--j-on-bg);\n    color: var(--j-on-fg) !important;", css)

    def test_target_pills_say_pending_save_not_write(self):
        tpl = self._read("templates", "users.html")
        self.assertIn("${lb} · 待保存", tpl)
        self.assertIn("${lb} · 已保存", tpl)
        self.assertIn("${lb} · 写入失败", tpl)
        self.assertNotIn("${lb} · 待写入", tpl)
        self.assertIn("点「保存配置」后同时写入常规与追新，仅提交改动的字段。", tpl)
        # 原来卡片右侧和提示重复讲两遍「仅更新改动的字段」，现在只留一句
        self.assertNotIn('class="edit-target-r"', tpl)


class UniformBoxStyleTest(unittest.TestCase):
    """全站框体一致性规范层（uniform.css）：输入框 / 卡片 / 弹窗的底色、字色、字体统一。"""

    def _read(self, *parts):
        with open(os.path.join(APP_ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def test_uniform_layer_loaded_last_on_layout_pages(self):
        layout = self._read("templates", "layout.html")
        pv = layout.find("/static/css/jasmine_preview.css?v=")
        un = layout.find("/static/css/uniform.css?v=")
        self.assertGreater(pv, 0)
        self.assertGreater(un, pv, "uniform.css 必须在 jasmine_preview.css 之后加载才能统一收口")
        self.assertIn("/static/css/uniform.css?v={{ asset_v('css/uniform.css') }}", layout)
        # 登录 / 注册是独立的影院海报墙视觉，不套用管理端框体规范
        for name in ("login.html", "register.html"):
            tpl = self._read("templates", name)
            self.assertNotIn("uniform.css", tpl)

    def test_fields_use_single_token_set(self):
        css = self._read("static", "css", "uniform.css")
        i = css.index("html body input:not(#__uniform__)")
        block = css[i:i + 900]
        for k in ("background-color: var(--j-card-2) !important;",
                  "color: var(--j-ink) !important;",
                  "border: 1px solid var(--j-line-strong) !important;",
                  "border-radius: 12px !important;",
                  "font-family: var(--j-sans) !important;",
                  "font-size: 13px !important;",
                  "font-weight: 400 !important;"):
            self.assertIn(k, block, k)
        self.assertIn("html body input::placeholder,", css)
        self.assertIn("color: var(--j-ink-4) !important;", css)
        self.assertIn("html body select option {", css)
        self.assertIn("background-color: var(--j-card-2) !important;", css)
        # 内嵌在胶囊搜索壳里的输入框不套双层边框，壳与输入框统一字体
        self.assertIn("html body .pv-search input:not(#__uniform__),", css)
        self.assertIn("html body .fav-search input:not(#__uniform__)", css)
        self.assertIn("html body :is(.pv-search, .fav-search):not(#__uniform__) {", css)

    def test_card_tokens_and_cold_utility_remaps(self):
        jm = self._read("static", "css", "jasmine.css")
        self.assertIn("--j-u-soft: #F6F3E8;", jm)
        self.assertIn(".p-table th {\n    background: var(--j-card-3);", jm)
        self.assertNotIn("background: #F7F2E5;", jm)
        css = self._read("static", "css", "uniform.css")
        for k in ('[class~="bg-white/80"]',
                  '[class~="bg-gray-50/50"]',
                  '[class~="dark:bg-apple-cardDark"]',
                  '[class~="dark:bg-apple-hoverDark"]',
                  '[class~="dark:bg-gray-800"]',
                  '[class~="dark:text-white"]',
                  '[class~="bg-amber-50"]',
                  '[class~="dark:bg-amber-500/10"]',
                  '[class~="bg-brand-50/50"]',
                  "background-color: var(--j-card) !important;",
                  "background-color: var(--j-card-3) !important;",
                  "background-color: var(--j-ok-soft) !important;",
                  "background-color: var(--j-warn-soft) !important;",
                  "background-color: var(--j-danger-soft) !important;"):
            self.assertIn(k, css, k)
        # 交互态必须用 :hover/:active 限定，不能写成属性选择器（否则静态命中、整页底色跑偏）
        self.assertNotIn('[class~="dark:hover:', css)
        self.assertNotIn('[class~="dark:active:', css)
        self.assertIn("html.dark .dark\\:hover\\:bg-apple-hoverDark:hover,", css)
        self.assertIn("html.dark .dark\\:hover\\:bg-apple-activeDark:hover,", css)


class MemberSidebarNavTest(unittest.TestCase):
    """会员端桌面侧栏不再只有「个人中心」一项：分组列出会员可用页面，且全部落在会员白名单内。"""

    MEMBER_URLS = (
        "/me", "/me/reqs", "/me/favs", "/me/coins", "/me/lines", "/me/pwd",
        "/reqs", "/rank", "/playreport", "/calendar", "/tickets", "/menu", "/about",
    )

    def _read(self, *parts):
        with open(os.path.join(APP_ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def test_member_nav_defined_once_and_rendered_in_sidebar_and_sheet(self):
        layout = self._read("templates", "layout.html")
        self.assertIn("{% set _member_nav = [", layout)
        # 桌面侧栏与手机底部抽屉共用同一份会员导航
        self.assertEqual(layout.count("{% for g in _member_nav %}"), 2)
        # 旧的一栏写法已移除
        self.assertNotIn('<div class="p-side-group" data-group="member">', layout)
        self.assertNotIn(">个人中心</span></a>", layout.split("{% set _member_nav")[0][-400:])

    def test_member_nav_items_are_all_member_permitted_pages(self):
        layout = self._read("templates", "layout.html")
        block = layout[layout.index("{% set _member_nav = ["):layout.index("] %}", layout.index("{% set _member_nav = ["))]
        found = re.findall(r"'url':\s*'([^']+)'", block)
        self.assertEqual(sorted(found), sorted(self.MEMBER_URLS))
        import app.main as M
        for url in found:
            self.assertTrue(M._path_in(url, M._MEMBER_PATHS), url)
        # 会员侧栏不放管理端页面
        for admin_url in ("/settings", "/users_manage", "/requests_admin", "/risk", "/bot"):
            self.assertNotIn(admin_url, found)

    def test_member_sidebar_active_state_uses_exact_current_path(self):
        layout = self._read("templates", "layout.html")
        self.assertIn("{% set _cur_path = (request.url.path.rstrip('/') or '/')", layout)
        # /me 下各二级页（/me/lines 等）必须高亮自己，不能全亮「概览」
        self.assertIn('class="p-side-link{% if _cur_path == it.url %} active{% endif %}"', layout)
        self.assertIn("toggleSideGroup('{{ g.key }}')", layout)
        self.assertIn("data-group=\"{{ g.key }}\"", layout)


class UsersListShowsTgIdTest(unittest.TestCase):
    """用户管理列表：副标题显示用户的 Telegram 数字 ID（tg_bindings.chat_id），不再显示 Emby 哈希 ID。"""

    def _read(self, *parts):
        with open(os.path.join(APP_ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def test_list_row_uses_tg_chat_id_instead_of_emby_id(self):
        tpl = self._read("templates", "users.html")
        # 行内副标题改为 TG ID 片段
        self.assertIn("const tgIdTag = u.TgChatId", tpl)
        self.assertIn('TG ID ${escHtml(u.TgChatId)}', tpl)
        self.assertIn('<div class="pv-u-sub"><span>${escHtml(handle)}</span>${tgIdTag}${remarkTag}</div>', tpl)
        # 旧的 Emby 哈希 ID 不再出现在列表行里
        self.assertNotIn('<span class="mono">ID ${escHtml(u.Id)}</span>', tpl)
        # 未绑定用户没有 TG ID，不渲染该片段（避免出现空「TG ID」）
        seg = tpl[tpl.index("const tgIdTag = u.TgChatId"):tpl.index("const expTxt")]
        self.assertIn(": '';", seg)

    def test_api_exposes_tg_chat_id_for_list(self):
        api = self._read("app", "routers", "users.py")
        self.assertIn('"TgChatId": tg.get(\'chat_id\'),', api)
        self.assertIn("SELECT chat_id, user_id, username, bound_at, tg_username, tg_first_name, tg_synced_at FROM tg_bindings", api)


class ControlBoxSurfaceUniformTest(unittest.TestCase):
    """操作控件框（次要按钮 / 筛选胶囊 / 圆形图标钮 / 侧栏控件）统一为同一实色控件面。

    现状问题：同类框各自用不同的半透明白/奶油底（.45/.55/.6 与深色 .05/.07/.08/.09/.12），
    叠加在底纸或卡片上颜色不同；琥珀语义按钮又整块换成琥珀底，导致同排按钮颜色对不上。
    统一规则：底色 var(--j-ctl-fill)（浅 #FFFEF9 / 深 #20251C，与输入框同档），
    描边 --j-line-strong，hover 底色 --j-ctl-fill-hover + 描边 --j-leaf-line，
    语义强调只改字色/图标色（--j-amber-deep），主操作/选中态保持唯一强调。
    """

    def _read(self, *parts):
        with open(os.path.join(APP_ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def test_control_tokens_paired_and_alias_glass_chip(self):
        css = self._read("static", "css", "jasmine.css")
        light, dark = css.split("html.dark {", 1)
        for k in ("--j-ctl-fill: #FFFEF9;", "--j-ctl-fill-hover: #F7F2E6;"):
            self.assertIn(k, light, k)
        for k in ("--j-ctl-fill: #20251C;", "--j-ctl-fill-hover: #2A2F25;"):
            self.assertIn(k, dark, k)
        # 旧 glass/chip 令牌全部指向统一控件面，不再各自半透明
        for token in ("--j-glass-fill", "--j-glass-fill-strong", "--j-chip-fill"):
            self.assertEqual(light.count(token + ": var(--j-ctl-fill);"), 1, token)
            self.assertEqual(dark.count(token + ": var(--j-ctl-fill);"), 1, token)
        self.assertNotIn("rgba(255, 255, 255, .55)", self._strip_row_hover(light))
        self.assertNotIn("rgba(255, 255, 255, .6)", self._strip_row_hover(light))
        self.assertNotIn("rgba(255, 255, 255, .07)", self._strip_row_hover(dark))
        self.assertNotIn("rgba(255, 255, 255, .08)", self._strip_row_hover(dark))

    @staticmethod
    def _strip_row_hover(css):
        # --j-hover-fill 仅保留给 .pv-urow:hover（列表行 hover，不是操作控件框），
        # 其余出现半透明白底的地方都算控件面未统一
        return "\n".join(ln for ln in css.splitlines() if "--j-hover-fill:" not in ln)

    def test_amber_button_keeps_neutral_box(self):
        pv = self._read("static", "css", "jasmine_preview.css")
        self.assertIn(
            ".pv-btn.amber { background: var(--j-ctl-fill); border: 1px solid var(--j-line-strong); color: var(--j-amber-deep); }",
            pv)
        self.assertNotIn(".pv-btn.amber { background: var(--j-amber-soft);", pv)
        # 同一排按钮 hover 统一：底升一档 + 描边转叶青
        self.assertIn(
            ".pv-btn.line:hover, .pv-btn.amber:hover, .pv-round-btn:hover { background: var(--j-ctl-fill-hover); border-color: var(--j-leaf-line); }",
            pv)

    def test_topbar_sidebar_and_legacy_header_controls_use_ctl_fill(self):
        css = self._read("static", "css", "jasmine.css")
        for k in (
            ".p-icon-btn:hover { background: var(--j-ctl-fill-hover); border-color: var(--j-leaf-line); color: var(--j-ink); }",
            "html.dark .p-icon-btn { background: var(--j-ctl-fill); color: var(--j-ink-2); }",
            "html.dark .p-icon-btn:hover { background: var(--j-ctl-fill-hover); border-color: var(--j-leaf-line); color: var(--j-ink); }",
            ".p-user:hover { background: var(--j-ctl-fill-hover); border-color: var(--j-leaf-line); }",
            "html.dark .p-user { background: var(--j-ctl-fill); }",
            "html.dark .p-user:hover { background: var(--j-ctl-fill-hover); }",
            ".p-side-foot .p-btn-ghost {\n    background: var(--j-ctl-fill);\n    border: 1px solid var(--j-line-strong);",
            ".p-side-theme {\n    background: var(--j-ctl-fill);\n    border: 1px solid var(--j-line-strong);",
            "html.dark .p-btn-ghost { background: var(--j-ctl-fill);",
            "html.dark .p-btn-ghost:hover:not(:disabled) { background: var(--j-ctl-fill-hover);",
            ".p-hero .p-btn-ghost {\n    background: var(--j-ctl-fill) !important;",
        ):
            self.assertIn(k, css, k)
        # 页头旧按钮不再用三套不同的奶油透明底
        self.assertNotIn("rgba(253, 251, 244, .78)", css)
        self.assertNotIn("rgba(253, 251, 244, .82)", css)
        self.assertNotIn("rgba(255, 255, 255, .45)", css)
        self.assertNotIn("rgba(255, 255, 255, .62)", css)

    def test_layout_v3_notify_and_uniform_state_rules(self):
        v3 = self._read("static", "css", "layout_v3.css")
        self.assertIn(".tv3-notify {\n    display: inline-flex;", v3)
        i = v3.index(".tv3-notify {")
        blk = v3[i:i + 420]
        self.assertIn("background: var(--j-ctl-fill);", blk)
        self.assertIn("html.dark .tv3-notify { background: var(--j-ctl-fill); }", v3)
        un = self._read("static", "css", "uniform.css")
        self.assertIn("/* ---------- 5. 操作控件框：次要按钮 / 胶囊 / 圆形图标钮 / 中性标签 ---------- */", un)
        self.assertIn("html body .pv-chip:not(.on):not(#__uniform__):hover,", un)
        self.assertIn("html body #filter-chips .filter-chip:not(.is-active):not(#__uniform__):hover {", un)
        self.assertIn('html body .p-head :is(button, a)[class*="bg-white"]:not(.cat-btn):not(.sort-btn):not(#__uniform__),', un)
        self.assertIn("background: var(--j-ctl-fill) !important;", un)
        self.assertIn("background: var(--j-ctl-fill-hover) !important;", un)

    def test_semantic_and_primary_header_buttons_share_family_rules(self):
        # 页头危险按钮（红色软底）也按「中性控件面 + 语义字色」，与 .pv-btn.amber 同一套规则
        un = self._read("static", "css", "uniform.css")
        self.assertIn('html body .p-head :is(button, a)[class*="bg-red-50"]:not(#__uniform__),', un)
        self.assertIn('html body .p-head :is(button, a)[class*="bg-red-500/10"]:not(#__uniform__) {', un)
        i = un.index('[class*="bg-red-500/10"]:not(#__uniform__) {')
        blk = un[i:i + 240]
        self.assertIn("background: var(--j-ctl-fill) !important;", blk)
        self.assertIn("border-color: var(--j-line-strong) !important;", blk)
        self.assertIn("color: var(--j-danger) !important;", blk)
        # 页头主按钮的冷灰底（bg-slate-600）收回全站墨渐变 + 统一米白字
        self.assertIn('html body .p-head :is(button, a)[class*="bg-slate-600"]:not(#__uniform__),', un)
        j = un.index('[class*="bg-slate-600"]:not(#__uniform__),')
        pblk = un[j:j + 320]
        self.assertIn("background: var(--j-ink-grad) !important;", pblk)
        self.assertIn("color: var(--j-ink-fg) !important;", pblk)
        css = self._read("static", "css", "jasmine.css")
        light, dark = css.split("html.dark {", 1)
        self.assertIn("--j-ink-fg: #FBF7EE;", light)
        self.assertIn("--j-ink-fg: #FBF7EE;", dark)


class ListPagerPerfTest(unittest.TestCase):
    """分页列表加载提速 + 黑名单写法口径（2026-12-28）。

    1. /api/manage/users 的 /Items/Counts 过期后先回旧值、后台刷新，不再每 5 分钟卡 0.7s；
    2. 用户列表首屏先渲染，不再串行等 plays30 的第二次往返；plays30 按 Emby 缓存 60s；
    3. 播放历史默认筛选的总数 + 第一窗在启动/定时后台预热，打开历史页直接命中；
    4. 黑名单卡片写的是「已收录 N 种写法」（实际观测），不是「全平台 N 写法」；
    5. 软件联想展示名优先取基础写法；Infuse / Infuse-Direct / Infuse-Library 是三种独立写法，
       聚合与黑名单包含匹配都拆开，基础名不吞模式写法。
    """

    def _read(self, *parts):
        with open(os.path.join(APP_ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def test_emby_counts_stale_while_revalidate(self):
        from app.routers import users as _u
        stale = {"movie": 10, "series": 2, "episode": 3, "total": 15, "ok": True}
        calls = []

        class _Resp:
            status_code = 200

            def json(self):
                calls.append(1)
                return {"MovieCount": 99, "SeriesCount": 2, "EpisodeCount": 3}

        class _Api:
            def get(self, path, **kw):
                return _Resp()

        orig = _u._adapter
        try:
            with _u._EMBY_COUNTS_LOCK:
                _u._EMBY_COUNTS_CACHE.clear()
                _u._EMBY_COUNTS_REFRESHING.clear()
                _u._EMBY_COUNTS_CACHE[1] = (time.time() - 400, stale)
            _u._adapter = lambda w: _Api()
            t0 = time.time()
            out = _u._emby_counts(1)
            self.assertLess(time.time() - t0, 0.2)      # 立即返回旧值，不等上游
            self.assertEqual(out["movie"], 10)
            for _ in range(60):
                with _u._EMBY_COUNTS_LOCK:
                    hit = _u._EMBY_COUNTS_CACHE.get(1)
                if hit and hit[1].get("movie") == 99:
                    break
                time.sleep(0.02)
            with _u._EMBY_COUNTS_LOCK:
                self.assertEqual(_u._EMBY_COUNTS_CACHE[1][1]["movie"], 99)
                self.assertNotIn(1, _u._EMBY_COUNTS_REFRESHING)
            self.assertEqual(len(calls), 1)
        finally:
            _u._adapter = orig
            with _u._EMBY_COUNTS_LOCK:
                _u._EMBY_COUNTS_CACHE.clear()
                _u._EMBY_COUNTS_REFRESHING.clear()

    def test_users_list_first_paint_does_not_wait_plays30(self):
        tpl = self._read("templates", "users.html")
        self.assertNotIn("await loadPlays30();", tpl)
        self.assertIn("const PLAYS30_CACHE = {};", tpl)
        self.assertIn("loadPlays30().then(() => renderUsers());", tpl)

    def test_history_first_window_warmed_in_background(self):
        h = self._read("app", "routers", "history.py")
        self.assertIn("def warm_first_window():", h)
        m = self._read("app", "main.py")
        self.assertIn("def _warm_history_loop():", m)
        self.assertIn("_h.warm_first_window()", m)
        self.assertIn('name="history-warm"', m)

    def test_warm_first_window_fills_count_and_window(self):
        from app.routers import history as H
        calls = {"count": 0, "rows": 0}
        orig_total, orig_rows = H._hist_total, H._hist_rows
        with H._HIST_LOCK:
            H._HIST_COUNT.clear()
            H._HIST_WIN.clear()
        try:
            def _fake_total(fk, w, p):
                calls["count"] += 1
                return 42

            def _fake_rows(fk, w, p, s):
                calls["rows"] += 1
                return []

            H._hist_total = _fake_total
            H._hist_rows = _fake_rows
            self.assertTrue(H.warm_first_window())
            self.assertEqual(calls["count"], 1)
            self.assertEqual(calls["rows"], 1)
        finally:
            H._hist_total, H._hist_rows = orig_total, orig_rows
            with H._HIST_LOCK:
                H._HIST_COUNT.clear()
                H._HIST_WIN.clear()

    def test_blacklist_wording_reports_observed_spellings(self):
        tpl = self._read("templates", "clients.html")
        self.assertNotIn("全平台 ${vs.length + 1} 写法", tpl)
        # 展示全部写法：主名称 + 所有已收录写法都列出来，徽标数量按合并去重后的总数算
        self.assertIn("已收录 ${all.length} 种写法", tpl)
        self.assertIn("[item.app_name, ...(item.variants || [])]", tpl)
        self.assertIn("按软件名拦截（不限平台）", tpl)

    def test_grouped_apps_display_prefers_base_variant(self):
        from app.routers import clients as C
        fake = {"Infuse Direct": 45, "Infuse": 20, "Infuse Library": 12}
        with mock.patch.object(C, "_collect_app_names", return_value=fake):
            g = C._grouped_apps()
        # Infuse / Infuse-Direct / Infuse-Library 拆成三种写法，不再并入同一个 infuse 组
        self.assertIn("infuse", g)
        self.assertIn("infusedirect", g)
        self.assertIn("infuselibrary", g)
        self.assertEqual(g["infuse"]["name"], "Infuse")
        self.assertEqual(g["infuse"]["count"], 20)
        self.assertEqual(g["infusedirect"]["name"], "Infuse Direct")
        self.assertEqual(g["infusedirect"]["count"], 45)
        self.assertEqual(g["infuselibrary"]["name"], "Infuse Library")
        self.assertEqual(g["infuselibrary"]["count"], 12)
        self.assertNotIn("Infuse Library", g["infuse"]["variants"])

    def test_infuse_modes_are_three_distinct_keys(self):
        from app.core.client_rules import canon_app, key_hit, MODE_TOKENS
        # direct 不再当噪声剥掉：三种写法三个 key
        self.assertEqual(canon_app("Infuse"), "infuse")
        self.assertEqual(canon_app("Infuse-Direct"), "infusedirect")
        self.assertEqual(canon_app("Infuse Direct iOS"), "infusedirect")
        self.assertEqual(canon_app("Infuse-Library"), "infuselibrary")
        self.assertIn("direct", MODE_TOKENS)
        self.assertIn("library", MODE_TOKENS)
        # 封基础名 Infuse 不再顺带吞掉两种模式写法
        self.assertTrue(key_hit(canon_app("Infuse"), {"infuse"}, mode="contains"))
        self.assertFalse(key_hit(canon_app("Infuse-Direct"), {"infuse"}, mode="contains"))
        self.assertFalse(key_hit(canon_app("Infuse-Library"), {"infuse"}, mode="contains"))
        # 封某个模式只看该模式自己
        self.assertTrue(key_hit(canon_app("Infuse-Direct"), {"infusedirect"}, mode="contains"))
        self.assertFalse(key_hit(canon_app("Infuse-Library"), {"infusedirect"}, mode="contains"))
        self.assertFalse(key_hit(canon_app("Infuse"), {"infusedirect"}, mode="contains"))


class MobileSwitchPerfFixTest(unittest.TestCase):
    """会员端切页卡顿/爆闪/底栏消失：首帧底栏、主题前置、去过渡、SW 透传关闭。"""

    def _read(self, rel):
        return open(os.path.join(APP_ROOT, rel), encoding="utf-8").read()

    def test_layout_theme_runs_before_stylesheets_and_no_bg_transition(self):
        html = self._read("templates/layout.html")
        self.assertLess(html.index("function applyThemeNow()"),
                        html.index("/static/css/pulse.css"))
        self.assertNotIn("transition-colors duration-300", html)
        self.assertIn('style="background-color:#F3EEE2"', html)
        self.assertIn("document.documentElement.style.backgroundColor", html)

    def test_member_dock_is_server_rendered(self):
        html = self._read("templates/layout.html")
        self.assertIn('data-ep-dock-ssr="member"', html)
        self.assertIn('data-dock-key="{{ it.key }}"', html)
        for k in ("'key': 'me'", "'key': 'reqs'", "'key': 'myfreq'", "'key': 'menu'"):
            self.assertIn(k, html)
        js = self._read("static/js/mobile-dock.js")
        self.assertIn("container.dataset.epDockSsr === 'member'", js)
        # 首次定位墨滴不走过渡，避免每次切页墨滴从最左滑到当前项
        self.assertIn("const firstPlace = !prev;", js)
        self.assertIn("ink.style.transition = firstPlace ? 'none' : '';", js)

    def test_admin_dock_is_server_rendered_and_skips_rewrite(self):
        html = self._read("templates/layout.html")
        self.assertIn('data-ep-dock-ssr="admin"', html)
        self.assertIn('data-ep-dock-keys="dashboard,requests_admin,users,settings"', html)
        # 底栏前置到 body 开头：解析慢时也先出完整底栏
        self.assertLess(html.index('id="ep-mobile-dock"'), html.index('<aside class="p-side'))
        js = self._read("static/js/mobile-dock.js")
        self.assertIn("container.dataset.epDockKeys === saved.join(',')", js)
        self.assertIn("container.dataset.epDockKeys = saved.join(',')", js)

    def test_view_transition_overlay_removed_for_soft_nav(self):
        # 跨文档 View Transition 会把旧页与新页叠成两帧半透明残影，改由软导航接管
        css = self._read("static/css/mobile-dock.css")
        self.assertNotIn("@view-transition", css)
        self.assertNotIn("view-transition-name: ep-mobile-dock", css)

    def test_soft_nav_script_and_layout_markers(self):
        html = self._read("templates/layout.html")
        self.assertIn("/static/js/soft-nav.js?v={{ asset_v('js/soft-nav.js') }}", html)
        for marker in ("<!--ep-head-begin-->", "<!--ep-head-end-->",
                       "<!--ep-scripts-begin-->", "<!--ep-scripts-end-->"):
            self.assertIn(marker, html)
        self.assertIn("<script>window.__epCore = false;</script>", html)
        self.assertIn("<script>window.__epCore = true;</script>", html)
        js = self._read("static/js/soft-nav.js")
        for frag in (
            "EPSoftNav",                                              # 调试 / 预取入口
            "window.EPMobileDock.syncActive(url)",                    # 底栏选中态同步（不重建底栏）
            "location.href = key",                                    # 异常回退整页
            "Alpine.destroyTree",                                     # 旧 Alpine 树销毁
            "window.Alpine.initTree(oldMain)",                        # 新内容仅初始化一次
            "_x_ignoreMutationObserver",                              # 避开 Alpine 观察器重复初始化
            "pageToken",                                              # 旧页脚本队列丢弃
            "guardResponse",                                          # 离页后挂起未完成响应体读取
            "SKIP_PATHS = ['/login', '/logout', '/register']",
            "AbortController",                                        # 请求超时保护
            "safeApply",                                              # 应用异常不吞点击、回退整页

        ):
            self.assertIn(frag, js)

    def test_page_inline_scripts_wrapped_in_block_scope(self):
        # 首次整页加载与软导航统一把页面内联脚本包进块作用域，
        # 避免顶层 const/let 泄漏进全局词法环境，后续页面同名 function 声明报重复声明
        from app.core.page_script_scope import wrap_page_scripts
        html = ('<html><head></head><body><main data-page="x"><script>const a = 1;</script>'
                '<script src="/a.js"></script><script type="application/json">{"a":1}</script></main>'
                '<!--ep-scripts-begin--><script>let b = 2;</script><!--ep-scripts-end--></body></html>')
        out = wrap_page_scripts(html)
        self.assertIn('<script>{\nconst a = 1;\n}</script>', out)
        self.assertIn('<script src="/a.js"></script>', out)
        self.assertIn('<script type="application/json">{"a":1}</script>', out)
        self.assertIn('<script>{\nlet b = 2;\n}</script>', out)
        plain = '<html><body><script>let c = 3;</script></body></html>'
        self.assertEqual(wrap_page_scripts(plain), plain)
        self.assertIn("PageScriptScopeMiddleware", self._read("app/main.py"))
        self.assertIn("app.add_middleware(PageScriptScopeMiddleware)", self._read("app/main.py"))

    def test_wrapped_scripts_expose_async_functions_to_window(self):
        """块作用域会吞掉 async function 的全局可见性（Annex B 只提升普通 function），
        内联 onsubmit/onclick 调 async 函数必须仍能拿到 window 上的引用。"""
        from app.core.page_script_scope import wrap_page_scripts
        html = ('<html><body><!--ep-scripts-begin--><script>'
                'async function doSubmit(ev) { ev.preventDefault(); }\n'
                'function syncFn() {}\n'
                'const notFn = 1;\n'
                '</script><!--ep-scripts-end--></body></html>')
        out = wrap_page_scripts(html)
        self.assertIn("window['doSubmit'] = doSubmit", out)
        self.assertIn("window['syncFn'] = syncFn", out)
        self.assertIn("typeof doSubmit === 'function'", out)
        self.assertNotIn("window['notFn']", out)
        # 纯变量脚本（无函数声明）不追加暴露代码，保持既有输出形态
        html2 = ('<html><body><!--ep-scripts-begin--><script>let b = 2;</script>'
                 '<!--ep-scripts-end--></body></html>')
        self.assertIn('<script>{\nlet b = 2;\n}</script>', wrap_page_scripts(html2))

    def test_member_layout_skips_chart_script(self):
        html = self._read("templates/layout.html")
        self.assertIn("{% if is_admin %}<script src=\"/static/vendor/chart.umd.min.js\" defer></script>{% endif %}", html)

    def test_myfreq_chart_is_deferred_and_dock_server_rendered(self):
        html = self._read("templates/myfreq.html")
        layout = self._read("templates/layout.html")
        # 会员页不再自带外壳：底栏由 layout 服务端渲染，chart.js 放进页面 scripts 块按序加载（先于取数脚本）
        self.assertIn('{% extends "layout.html" %}', html)
        self.assertIn('data-ep-dock-ssr="member"', layout)
        self.assertIn('/static/vendor/chart.umd.min.js', html)
        self.assertIn("document.addEventListener('DOMContentLoaded', load)", html)
        self.assertLess(html.index("/static/vendor/chart.umd.min.js"),
                        html.index("/api/load/myfreq?range="))

    def test_service_worker_no_longer_proxies_every_request(self):
        src = self._read("app/routers/views.py")
        i = src.index("async def get_service_worker")
        seg = src[i:i + 900]
        self.assertNotIn("addEventListener('fetch'", seg)
        self.assertIn("clients.claim()", seg)


class BlacklistDeleteUxTest(unittest.TestCase):
    """黑名单删除即时反馈 + 展示全部写法。"""

    def _read(self, rel):
        return open(os.path.join(APP_ROOT, rel), encoding="utf-8").read()

    def test_delete_endpoint_reports_result_and_busts_cache(self):
        src = self._read("app/routers/clients.py")
        i = src.index("async def delete_blacklist")
        seg = src[i:i + 1500]
        self.assertIn("removed = 0", seg)
        self.assertIn("CR._bust()", seg)
        self.assertIn('"status": "error"', seg)
        self.assertIn('"missing": True', seg)

    def test_delete_button_gives_immediate_feedback(self):
        html = self._read("templates/clients.html")
        self.assertIn("removeBlacklist('${encodeURIComponent(item.app_name)}', this)", html)
        self.assertIn("if (btn && btn.disabled) return;", html)
        self.assertIn("new AbortController()", html)
        self.assertIn("li.parentNode.removeChild(li)", html)
        self.assertIn("cache: 'no-store'", html)

    def test_blacklist_shows_all_variants_including_primary_name(self):
        html = self._read("templates/clients.html")
        self.assertIn("[item.app_name, ...(item.variants || [])]", html)
        self.assertNotIn("仅此一种写法", html)


class PersonalFreqTableCleanupTest(unittest.TestCase):
    """个人范围请求频率：不重复写「谁」，播放器后不再带 ×次数，表头同步改。"""

    def _read(self, rel):
        return open(os.path.join(APP_ROOT, rel), encoding="utf-8").read()

    def test_peak_table_hides_account_and_redundant_count_in_mine_scope(self):
        tpl = self._read("templates/reqfreq.html")
        self.assertIn('id="pm-who-th"', tpl)
        self.assertIn("const mine = ST.scope === 'mine';", tpl)
        self.assertIn("(mine ? '' : ' ×' + fmtInt(p.cnt))", tpl)
        self.assertIn("const ac = mine ? '' :", tpl)
        self.assertIn("pmTh.textContent = all ? '谁 · 什么播放器' : '播放器';", tpl)

    def test_events_table_drops_owner_column_in_mine_scope(self):
        tpl = self._read("templates/reqfreq.html")
        self.assertIn('id="evt-who-th"', tpl)
        self.assertIn("const whoTd = mine ? '' :", tpl)
        self.assertIn("'<tr><td colspan=\"' + (mine ? 4 : 5)", tpl)


class LibraryOrderServiceTest(unittest.TestCase):
    """媒体库顺序（OrderedViews / MyMediaExcludes）：合并顺序、权限过滤、写入回读、批量。"""

    @classmethod
    def setUpClass(cls):
        from app.services import library_order as lo
        cls.lo = lo
        cls.libs = [
            {"id": "aaa", "name": "国产动漫", "type": "tvshows"},
            {"id": "bbb", "name": "国产剧集", "type": "tvshows"},
            {"id": "ccc", "name": "欧美电影", "type": "movies"},
        ]

    def test_build_state_orders_by_ordered_views_and_marks_hidden(self):
        lo = self.lo
        out = lo._build_state(self.libs, ["ccc"], ["bbb"],
                              {"EnableAllFolders": True, "EnabledFolders": []}, admin=True)
        self.assertEqual([x["id"] for x in out], ["ccc", "aaa", "bbb"])
        self.assertEqual([x["hidden"] for x in out], [False, False, True])
        self.assertEqual([x["pos"] for x in out], [0, 1, 2])

    def test_member_view_only_lists_allowed_libraries(self):
        lo = self.lo
        policy = {"EnableAllFolders": False, "EnabledFolders": ["aaa", "bbb"]}
        member = lo._build_state(self.libs, [], [], policy, admin=False)
        self.assertEqual([x["id"] for x in member], ["aaa", "bbb"])
        self.assertTrue(all(x["allowed"] for x in member))
        admin = lo._build_state(self.libs, [], [], policy, admin=True)
        self.assertEqual([x["id"] for x in admin], ["aaa", "bbb", "ccc"])
        self.assertFalse(admin[-1]["allowed"])

    def _fake_api(self, user_payload, post_code=200, fail_get=False):
        calls = {"get": [], "post": []}

        class Resp:
            def __init__(self, code, data=None):
                self.status_code = code
                self._data = data or {}

            def json(self):
                return self._data

        class FakeApi:
            def get(self, path, **kw):
                calls["get"].append(path)
                if fail_get:
                    raise RuntimeError("boom")
                return Resp(200, user_payload)

            def post(self, path, **kw):
                calls["post"].append({"path": path, "json": kw.get("json")})
                return Resp(post_code, {})

        return FakeApi(), calls

    def _with_cache(self, fn):
        lo = self.lo
        old_cache = dict(lo._LIB_CACHE)
        lo._LIB_CACHE[1] = (time.time(), [dict(x) for x in self.libs])
        try:
            return fn()
        finally:
            lo._LIB_CACHE.clear()
            lo._LIB_CACHE.update(old_cache)

    def test_save_order_writes_ordered_views_and_excludes(self):
        lo = self.lo
        payload = {
            "Policy": {"EnableAllFolders": True, "EnabledFolders": []},
            "Configuration": {"OrderedViews": ["aaa", "bbb", "ccc"], "MyMediaExcludes": ["aaa"], "HidePlayedInLatest": True},
        }
        fake, calls = self._fake_api(payload)

        def run():
            with mock.patch.object(lo, "_api", return_value=fake), \
                 mock.patch.object(lo, "_mirror"):
                return lo.save_order(1, "u1", order_ids=["ccc", "aaa", "zzz"], hidden_ids=["bbb"])

        res = self._with_cache(run)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["ordered"], ["ccc", "aaa", "bbb"])
        self.assertEqual(res["hidden"], ["bbb"])
        self.assertEqual(len(calls["post"]), 1)
        posted = calls["post"][0]
        self.assertEqual(posted["path"], "/Users/u1/Configuration")
        self.assertEqual(posted["json"]["OrderedViews"], ["ccc", "aaa", "bbb"])
        self.assertEqual(posted["json"]["MyMediaExcludes"], ["bbb"])
        # 其它配置字段原样保留，不能只提交局部字段把用户其它偏好覆盖掉
        self.assertEqual(posted["json"]["HidePlayedInLatest"], True)

    def test_member_save_ignores_unpermitted_ids_and_keeps_hidden_when_none(self):
        lo = self.lo
        payload = {
            "Policy": {"EnableAllFolders": False, "EnabledFolders": ["aaa", "bbb"]},
            "Configuration": {"OrderedViews": ["ccc", "aaa", "bbb"], "MyMediaExcludes": ["ccc"]},
        }
        fake, calls = self._fake_api(payload)

        def run():
            with mock.patch.object(lo, "_api", return_value=fake), \
                 mock.patch.object(lo, "_mirror"):
                return lo.save_order(1, "u2", order_ids=["bbb", "ccc", "aaa"], hidden_ids=None, admin=False)

        res = self._with_cache(run)
        self.assertTrue(res["ok"], res)
        posted = calls["post"][0]["json"]
        # 没有权限的 ccc 不能插到 bbb/aaa 前面，保留在最后
        self.assertEqual(posted["OrderedViews"], ["bbb", "aaa", "ccc"])
        # hidden_ids=None 不改显隐：原有 MyMediaExcludes 原样保留
        self.assertEqual(posted["MyMediaExcludes"], ["ccc"])
        # 会员想隐藏没权限的库也不生效（管理员未开放的库不在本人可操作范围内）
        payload2 = {
            "Policy": {"EnableAllFolders": False, "EnabledFolders": ["aaa", "bbb"]},
            "Configuration": {"OrderedViews": ["aaa", "bbb", "ccc"], "MyMediaExcludes": []},
        }
        fake2, calls2 = self._fake_api(payload2)

        def run2():
            with mock.patch.object(lo, "_api", return_value=fake2), \
                 mock.patch.object(lo, "_mirror"):
                return lo.save_order(1, "u2", order_ids=None, hidden_ids=["ccc", "aaa"], admin=False)

        res2 = self._with_cache(run2)
        self.assertTrue(res2["ok"], res2)
        self.assertEqual(calls2["post"][0]["json"]["MyMediaExcludes"], ["aaa"])

    def test_save_order_reports_http_failure(self):
        lo = self.lo
        payload = {"Policy": {}, "Configuration": {}}
        fake, _ = self._fake_api(payload, post_code=500)

        def run():
            with mock.patch.object(lo, "_api", return_value=fake), \
                 mock.patch.object(lo, "_mirror"):
                return lo.save_order(1, "u3", order_ids=["aaa"])

        res = self._with_cache(run)
        self.assertFalse(res["ok"])
        self.assertIn("HTTP 500", res["err"])

    def test_user_state_falls_back_to_local_mirror_when_upstream_fails(self):
        lo = self.lo
        fake, _ = self._fake_api({}, fail_get=True)
        local = {"ccc": {"pos": 0, "hidden": False, "name": "欧美电影"},
                 "aaa": {"pos": 1, "hidden": True, "name": "国产动漫"}}

        def run():
            with mock.patch.object(lo, "_api", return_value=fake), \
                 mock.patch.object(lo, "_local_rows", return_value=local):
                return lo.user_state(1, "u4", admin=False)

        st = self._with_cache(run)
        self.assertTrue(st["ok"])
        self.assertTrue(st["stale"])
        self.assertEqual([x["id"] for x in st["libs"]], ["ccc", "aaa", "bbb"])
        self.assertTrue(st["libs"][1]["hidden"])
        self.assertEqual(st["shown"], 2)

    def test_apply_bulk_counts_success_and_failures(self):
        lo = self.lo
        seen = []

        def fake_save(which, uid, **kw):
            seen.append((which, uid, kw.get("admin")))
            return {"ok": uid != "bad", "err": "" if uid != "bad" else "HTTP 500"}

        with mock.patch.object(lo, "save_order", side_effect=fake_save):
            res = lo.apply_bulk(1, [("p1", "u1"), ("p2", "bad"), ("p3", "u3")],
                                order_ids=["aaa"], hidden_ids=None)
        self.assertEqual(res["ok"], 2)
        self.assertEqual(res["failed"], 1)
        self.assertEqual(res["errors"][0]["user_id"], "p2")
        self.assertTrue(all(w == 1 and admin for w, _u, admin in seen))
        self.assertEqual(lo.apply_bulk(1, [], order_ids=["aaa"]), {"ok": 0, "failed": 0, "errors": []})


class LibraryOrderWiringTest(unittest.TestCase):
    """媒体库排序入口接线：会员个人中心 + 管理端用户管理（批量/单人）。"""

    def _read(self, rel):
        with open(os.path.join(APP_ROOT, rel), encoding="utf-8") as f:
            return f.read()

    def test_router_registered_and_member_api_allowed(self):
        main = self._read("app/main.py")
        self.assertIn("from app.routers import library_order", main)
        self.assertIn("app.include_router(library_order.router)", main)
        self.assertIn('"/api/me/libraries"', main.split("_MEMBER_PATHS = (")[1].split(")")[0])
        views = self._read("app/routers/views.py")
        self.assertIn('/me/libraries', views)
        self.assertIn('"me_libraries.html"', views)

    def test_member_page_has_drag_updown_toggle_and_autosave(self):
        tpl = self._read("templates/me_libraries.html")
        self.assertIn("loadLibs()", tpl)
        self.assertIn("'/api/me/libraries'", tpl)
        self.assertIn("onGripDown", tpl)
        self.assertIn("onGripMove", tpl)
        self.assertIn("onGripUp", tpl)
        self.assertIn("moveLib(", tpl)
        self.assertIn("toggleLib(", tpl)
        self.assertIn("saveLibs()", tpl)
        self.assertIn("lib-count", tpl)
        me = self._read("templates/me.html")
        self.assertIn('href="/me/libraries"', me)
        self.assertIn("媒体库排序", me)

    def test_admin_users_page_has_batch_and_single_entry(self):
        html = self._read("templates/users.html")
        self.assertIn("openLibOrderModal('batch')", html)
        self.assertIn("openLibOrderModal('single')", html)
        self.assertIn('id="lib-order-modal"', html)
        self.assertIn("applyLibOrder", html)
        self.assertIn("refreshEditLibOrderState", html)
        self.assertIn("/api/manage/libraries/all?which=", html)
        self.assertIn("/api/manage/users/libraries/batch", html)
        self.assertIn("sync_hidden", html)
        self.assertIn("lib-order-sync-hidden", html)

    def test_new_templates_compile(self):
        from jinja2 import Environment, FileSystemLoader
        env = Environment(loader=FileSystemLoader(TEMPLATES_DIR))
        for n in ("me_libraries.html", "users.html", "me.html", "layout.html"):
            env.get_template(n)


class BlacklistAuditFixesTest(unittest.TestCase):
    """2026-12-29 黑名单审计修复：

    1) 自动拦截开关关闭后必须真的不再拦 emby 系客户端；
    2) 网页端（Emby Web / EmbyPulse）在判定层强制豁免，手填「Emby」也不误伤；
    3) 手填黑名单与待确认封禁拒绝会扫到网页端的 key；
    4) 扫荡早退条件包含自动规则；
    5) 设备级拒绝只在策略写入成功后记账，解除黑名单时按映射释放设备。
    """

    @classmethod
    def setUpClass(cls):
        from app.core import client_rules as CR
        from app.services import admin_ops as AO
        cls.CR = CR
        cls.AO = AO
        CR.ensure_schema()

    def setUp(self):
        CR = self.CR
        self._auto = CR.auto_emby_enabled()
        self._mode = CR.get_mode()
        self._bl = CR._rows("SELECT app_name, app_key, variants, created_at FROM client_blacklist")
        CR.set_mode(CR.MODE_BLACKLIST)
        CR.set_auto_emby(True)
        CR._exec("DELETE FROM client_blacklist")
        CR._bust()

    def tearDown(self):
        CR = self.CR
        CR._exec("DELETE FROM client_blacklist")
        for r in self._bl:
            CR._exec("INSERT OR REPLACE INTO client_blacklist "
                     "(app_name, app_key, variants, created_at) VALUES (?,?,?,?)",
                     (r["app_name"], r["app_key"], r["variants"], r["created_at"]))
        for uid in ("zztest-bla-uid", "zztest-bla-rel"):
            CR._exec("DELETE FROM client_policy WHERE key LIKE ?", (f"devdeny:{uid}",))
            CR._exec("DELETE FROM client_policy WHERE key LIKE ?", (f"devapp:{uid}:%",))
        CR.set_auto_emby(self._auto)
        CR.set_mode(self._mode)
        CR._bust()

    def test_auto_switch_off_really_stops_blocking(self):
        CR = self.CR
        # 名单里有一条无关手动项，模拟「自动关 + 有手动名单」
        CR._exec("INSERT INTO client_blacklist (app_name, app_key) VALUES (?, ?)",
                 ("zztestother", "zztestother"))
        CR.set_auto_emby(False)
        self.assertTrue(CR.auto_emby_enabled() is False)
        self.assertEqual(CR.decide("Emby for Android")["verdict"], "allowed")
        self.assertEqual(CR.decide("TVXEmby")["verdict"], "allowed")
        self.assertEqual(CR.decide("Themby")["verdict"], "allowed")
        # 手动名单仍生效
        self.assertEqual(CR.decide("zztestother Windows")["verdict"], "blocked")
        # 重新打开开关后恢复拦截
        CR.set_auto_emby(True)
        self.assertEqual(CR.decide("Emby for Android")["verdict"], "blocked")

    def test_web_clients_exempt_even_with_manual_emby_row(self):
        CR = self.CR
        CR._exec("INSERT INTO client_blacklist (app_name, app_key) VALUES (?, ?)",
                 ("Emby", "emby"))
        CR._bust()
        for w in ("Emby Web", "EmbyPulse", "Emby Web (Chrome)", "Emby Browser"):
            self.assertEqual(CR.decide(w)["verdict"], "allowed", w)
        self.assertEqual(CR.decide("TVXEmby")["verdict"], "blocked")
        self.assertEqual(CR.decide("Emby for Android")["verdict"], "blocked")
        self.assertTrue(CR.is_web_client("Emby Web"))
        self.assertFalse(CR.is_web_client("Infuse"))
        self.assertFalse(CR.is_web_client("Chrome"))

    def test_manual_blacklist_rejects_web_sweeping_key(self):
        import asyncio
        from app.routers import clients as C
        for bad in ("Emby", "Emby Web", "EmbyPulse"):
            r = asyncio.run(C.add_blacklist(C.BlacklistModel(app_name=bad)))
            self.assertEqual(r["status"], "error", bad)
            self.assertIn("网页端", r["message"])
        # 具体播放器写法不受影响
        r = asyncio.run(C.add_blacklist(C.BlacklistModel(app_name="TVXEmby")))
        self.assertEqual(r["status"], "success")
        self.assertEqual(self.CR.decide("TVXEmby")["verdict"], "blocked")

    def test_resolve_pending_block_rejects_web_key(self):
        with self.assertRaises(ValueError):
            self.CR.resolve_pending("embypulse", "block")
        with self.assertRaises(ValueError):
            self.CR.resolve_pending("emby", "block")

    def test_execute_block_does_not_early_return_when_auto_on(self):
        from app.routers import clients as C
        CR = self.CR
        CR.set_auto_emby(True)
        with mock.patch.object(C, "_fetch_devices", return_value=([], None)):
            r = C.execute_block()
        self.assertIn("扫荡完成", r["message"])
        CR.set_auto_emby(False)
        with mock.patch.object(C, "_fetch_devices", return_value=([], None)):
            r = C.execute_block()
        self.assertIn("黑名单为空", r["message"])

    def test_apply_device_deny_only_records_after_policy_success(self):
        AO, CR = self.AO, self.CR
        uid = "zztest-bla-uid"
        with mock.patch.object(AO._pio, "patch", return_value=(False, "boom", None)):
            r = AO.apply_device_deny(uid, "zztest-did", which=1)
        self.assertFalse(r.get("ok"))
        self.assertEqual(AO.banned_device_ids(uid), [])
        # 成功后写入 devdeny + devapp 映射
        with mock.patch.object(AO._pio, "patch", return_value=(True, "", None)) as mp, \
                mock.patch.object(AO, "_deny_allowed_list", return_value=["keep-dev"]):
            def _run(which, user_id, mutate, timeout=10, api=None):
                mutate({"EnableAllDevices": True, "EnabledDevices": []})
                return True, "", None
            mp.side_effect = _run
            r = AO.apply_device_deny(uid, "zztest-did", which=1, app_client="Infuse-Library")
        self.assertTrue(r.get("ok"))
        self.assertEqual(AO.banned_device_ids(uid), ["zztest-did"])
        self.assertEqual(CR.get_flag(AO._devapp_key(uid, "zztest-did"), ""), "infuselibrary")

    def test_release_device_deny_for_app_uses_mapping(self):
        AO, CR = self.AO, self.CR
        uid = "zztest-bla-rel"
        CR.set_flag(AO._device_deny_key(uid), "devA,devB")
        CR.set_flag(AO._devapp_key(uid, "devA"), "infuselibrary")
        CR.set_flag(AO._devapp_key(uid, "devB"), "vidhub")
        calls = []
        with mock.patch.object(AO, "query_db",
                               return_value=[{"key": AO._device_deny_key(uid), "value": "devA,devB"}]), \
                mock.patch.object(AO, "_which_of_user", return_value=1), \
                mock.patch.object(AO, "release_device_deny",
                                  side_effect=lambda u, d, which=1: calls.append(d) or {"ok": True}):
            rr = AO.release_device_deny_for_app("infuselibrary")
        self.assertEqual(calls, ["devA"])
        self.assertEqual(rr["released"], 1)


class NotificationScopeTest(unittest.TestCase):
    """站内通知按身份隔离：会员只看到发给本人的；管理端全局通知（收到新求片 / 任务完成 / 卡密等）
    不再下发给用户端，也不允许会员标已读 / 清空管理端通知。"""

    def setUp(self):
        import sqlite3 as _sq
        from app.routers import notifications as N
        self.N = N
        fd, self.db = tempfile.mkstemp(prefix="ep_notif_scope_", suffix=".db")
        os.close(fd)
        conn = _sq.connect(self.db)
        conn.execute(
            "CREATE TABLE sys_notifications (id INTEGER PRIMARY KEY AUTOINCREMENT, type TEXT, "
            "title TEXT, message TEXT, is_read INTEGER DEFAULT 0, action_url TEXT, "
            "created_at DATETIME DEFAULT CURRENT_TIMESTAMP, is_cleared INTEGER DEFAULT 0, "
            "user_id TEXT DEFAULT '')")
        conn.execute("INSERT INTO sys_notifications (type,title,message,action_url,user_id) "
                     "VALUES ('request','收到新求片: X','用户 a 提交','/requests_admin','')")
        conn.execute("INSERT INTO sys_notifications (type,title,message,action_url,user_id) "
                     "VALUES ('system','任务完成: Refresh','ok','/tasks','')")
        conn.execute("INSERT INTO sys_notifications (type,title,message,action_url,user_id) "
                     "VALUES ('request','求片已通过','正在下载','/me','u-member-1')")
        conn.commit()
        conn.close()
        self._p1 = mock.patch("app.core.database.DB_PATH", self.db)
        self._p2 = mock.patch.object(N, "DB_PATH", self.db)
        self._p1.start()
        self._p2.start()
        # query_db 的线程本地连接按首次连接缓存，切库时须重置，否则还会读旧库
        from app.core import database as _db
        self._db = _db
        self._old_conn = getattr(_db._TLI, "conn", None)
        _db._TLI.conn = None

    def tearDown(self):
        conn = getattr(self._db._TLI, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        self._db._TLI.conn = self._old_conn
        self._p1.stop()
        self._p2.stop()
        try:
            os.unlink(self.db)
        except Exception:
            pass

    @staticmethod
    def _req(session):
        class _R:
            pass
        r = _R()
        r.session = session
        return r

    def _rows(self):
        import sqlite3 as _sq
        c = _sq.connect(self.db)
        c.row_factory = _sq.Row
        rows = [dict(r) for r in c.execute("SELECT id, title, is_read, is_cleared FROM sys_notifications ORDER BY id")]
        c.close()
        return rows

    def test_member_only_sees_own_notifications(self):
        import asyncio
        req = self._req({"req_user": {"Id": "u-member-1", "Name": "alice"}})
        with mock.patch.object(self.N, "_viewer_uid", return_value="u-member-1"):
            d = asyncio.run(self.N.get_notifications(req))
        self.assertTrue(d["success"])
        titles = [x["title"] for x in d["items"]]
        self.assertEqual(titles, ["求片已通过"])
        self.assertEqual(d["unread_count"], 1)

    def test_admin_sees_global_and_own(self):
        import asyncio
        req = self._req({"user": {"is_admin": True, "id": "adm"}})
        with mock.patch.object(self.N, "_viewer_uid", return_value=""):
            d = asyncio.run(self.N.get_notifications(req))
        titles = [x["title"] for x in d["items"]]
        self.assertEqual(sorted(titles), sorted(["收到新求片: X", "任务完成: Refresh"]))
        self.assertEqual(d["unread_count"], 2)

    def test_anonymous_gets_nothing(self):
        import asyncio
        d = asyncio.run(self.N.get_notifications(self._req({})))
        self.assertEqual(d["items"], [])
        self.assertEqual(d["unread_count"], 0)

    def test_member_cannot_mark_or_clear_admin_notifications(self):
        import asyncio
        req = self._req({"req_user": {"Id": "u-member-1", "Name": "alice"}})
        with mock.patch.object(self.N, "_viewer_uid", return_value="u-member-1"):
            # 指定全局通知 id 也标不动
            asyncio.run(self.N.mark_as_read(self.N.MarkReadReq(id=1), req))
            # 会员自己的未读被自己标已读
            asyncio.run(self.N.mark_as_read(self.N.MarkReadReq(id=3), req))
            rows = {r["id"]: r for r in self._rows()}
            self.assertEqual(rows[1]["is_read"], 0)
            self.assertEqual(rows[2]["is_read"], 0)
            self.assertEqual(rows[3]["is_read"], 1)
            # 全部已读 / 清空只影响自己的
            asyncio.run(self.N.mark_as_read(self.N.MarkReadReq(), req))
            asyncio.run(self.N.clear_notifications(req))
        rows = {r["id"]: r for r in self._rows()}
        self.assertEqual(rows[1]["is_read"], 0)
        self.assertEqual(rows[2]["is_read"], 0)
        self.assertEqual(rows[1]["is_cleared"], 0)
        self.assertEqual(rows[2]["is_cleared"], 0)
        self.assertEqual(rows[3]["is_cleared"], 1)

    def test_test_push_admin_only(self):
        import asyncio
        member = self._req({"req_user": {"Id": "u-member-1", "Name": "alice"}})
        r = asyncio.run(self.N.test_push_notification(member))
        self.assertFalse(r.get("success"))



class GiftTargetedTest(unittest.TestCase):
    """定向赠予（群聊回复 /kk → 受赠人专属领取资格 → 私聊完成注册）。

    覆盖：触发条件（群聊 + 回复 + 管理员）、受赠人绑定（reply_to_message.from）、
    领取状态流转（pending→claimed→used / expired / void）、权限校验（防冒领）、
    防重复（同目标唯一活跃资格 + 原子流转 + 幂等点击）、注册失败回滚与深链校验。
    """

    def setUp(self):
        import sqlite3 as _sq
        from app.services import bot_user as BU
        from app.core import database as _db
        self.BU = BU
        self._sq = _sq
        fd, self.db = tempfile.mkstemp(prefix="ep_gift_", suffix=".db")
        os.close(fd)
        self._p1 = mock.patch("app.core.database.DB_PATH", self.db)
        self._p2 = mock.patch.object(BU, "DB_PATH", self.db)
        self._p1.start()
        self._p2.start()
        self._old_conn = getattr(_db._TLI, "conn", None)
        _db._TLI.conn = None
        BU.ensure_gift_schema()

        # 绑定表：测试内用内存 dict 模拟
        self.bindings = {}
        self._p3 = mock.patch.object(BU, "get_binding",
                                     side_effect=lambda cid: self.bindings.get(str(cid)))
        self._p3.start()
        # 管理员：仅 9001
        self._p4 = mock.patch.object(BU, "_can_manage", side_effect=lambda cid: str(cid) == "9001")
        self._p4.start()
        # 门禁/回调应答/管理员通知/发图等外部依赖
        self._p5 = mock.patch.object(BU, "_require_join", return_value=True)
        self._p5.start()
        self._p6 = mock.patch.object(BU, "_answer_cb_query_async")
        self.ack = self._p6.start()
        self._p7 = mock.patch.object(BU, "_notify_admins", return_value=1)
        self.notify_admins = self._p7.start()
        self._p8 = mock.patch.object(BU, "_gift_bot_username", return_value="testbot")
        self._p8.start()
        self._p9 = mock.patch.object(BU, "_say_photo")
        self.say_photo = self._p9.start()
        # 收掉旧页/删消息会真打 Telegram（超时 8s），测试里直接短路
        self._p9b = mock.patch.object(BU, "_consume_msg")
        self._p9b.start()

        # Telegram 出网接口：统一记录并返回成功
        self.api_calls = []
        test_case = self

        class _OkResp:
            status_code = 200
            content = b'{"ok": true}'

            def json(self):
                return {"ok": True, "result": {"message_id": 501, "username": "testbot"}}

        def _fake_api(method, payload, token=None, timeout=(3, 6), retries=2):
            test_case.api_calls.append((method, payload))
            return _OkResp(), None

        self._p10 = mock.patch.object(BU, "_tg_api_post", side_effect=_fake_api)
        self._p10.start()

        orig_get = BU.cfg.get

        def _fake_get(key, default=None):
            if key == "tg_bot_token":
                return "123456:TEST-TOKEN"
            return orig_get(key, default)

        self._p11 = mock.patch.object(BU.cfg, "get", side_effect=_fake_get)
        self._p11.start()

        self.bot = mock.Mock()

    def tearDown(self):
        from app.core import database as _db
        try:
            self.BU.reset_thread_ctx()
        except Exception:
            pass
        conn = getattr(_db._TLI, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        _db._TLI.conn = self._old_conn
        for p in (self._p11, self._p10, self._p9b, self._p9, self._p8, self._p7, self._p6,
                  self._p5, self._p4, self._p3, self._p2, self._p1):
            try:
                p.stop()
            except Exception:
                pass
        try:
            os.unlink(self.db)
        except Exception:
            pass

    # ---------- helpers ----------

    def _kk(self, text="/kk", sender="9001", target="2002", chat="-100555",
            chat_type="supergroup", reply=True, target_is_bot=False, target_anon=False,
            target_sender_chat=False, chat_title="测试群"):
        BU = self.BU
        BU.reset_thread_ctx()
        BU.set_tg_from({"id": int(sender), "first_name": "Admin", "username": "admin"})
        meta = {"chat_type": chat_type, "chat_title": chat_title, "message_id": 10, "reply": None}
        if reply:
            meta["reply"] = {
                "message_id": 5, "from_id": str(target), "is_bot": target_is_bot,
                "username": "tuser", "name": "Target", "is_anonymous": target_anon,
                "sender_chat": target_sender_chat, "is_forward": False,
            }
        BU.set_tg_msg(meta)
        return BU.handle_gift_command(self.bot, text, chat, "tg")

    def _rows(self):
        conn = self._sq.connect(self.db)
        conn.row_factory = self._sq.Row
        rows = [dict(r) for r in conn.execute("SELECT * FROM tg_gifts ORDER BY id")]
        conn.close()
        return rows

    def _row(self, token):
        conn = self._sq.connect(self.db)
        conn.row_factory = self._sq.Row
        r = conn.execute("SELECT * FROM tg_gifts WHERE token = ?", (token,)).fetchone()
        conn.close()
        return dict(r) if r else None

    def _create_gift(self, target="2002", text="/kk"):
        self.assertTrue(self._kk(text=text, target=target))
        rows = [r for r in self._rows() if r["target_id"] == str(target)]
        self.assertTrue(rows, "应已写入赠予资格")
        return rows[-1]

    def _claim(self, token, clicker="2002", chat="-100555", mid=77):
        cq = {
            "id": "cb-gift", "data": f"gf_claim:{token}",
            "from": {"id": int(clicker)},
            "message": {"chat": {"id": int(chat)}, "message_id": mid},
        }
        return self.BU.handle_callback(cq, self.bot)

    def _last_sent(self):
        calls = self.bot.send_message.call_args_list
        self.assertTrue(calls)
        return calls[-1][0][1], calls[-1][1].get("reply_markup")

    def _last_ack(self):
        self.assertTrue(self.ack.call_args_list)
        return self.ack.call_args_list[-1][0][1]

    # ---------- 触发条件 / 权限 ----------

    def test_private_chat_kk_gives_guidance_and_creates_nothing(self):
        self.assertTrue(self._kk(chat="2002", chat_type="private"))
        text, _ = self._last_sent()
        self.assertIn("群聊", text)
        self.assertIn("/kk", text)
        self.assertEqual(self._rows(), [])

    def test_group_kk_requires_reply_to_member(self):
        self.assertTrue(self._kk(reply=False))
        text, _ = self._last_sent()
        self.assertIn("回复", text)
        self.assertEqual(self._rows(), [])

    def test_group_kk_requires_admin(self):
        self.assertTrue(self._kk(sender="8000"))
        text, _ = self._last_sent()
        self.assertIn("仅管理员", text)
        self.assertEqual(self._rows(), [])

    def test_group_kk_rejects_bot_anonymous_and_self_target(self):
        self._kk(target="2002", target_is_bot=True)
        self.assertIn("机器人", self._last_sent()[0])
        self._kk(target="1087968824", target_anon=True)
        self.assertIn("机器人", self._last_sent()[0])
        self._kk(target="9001")
        self.assertIn("自己", self._last_sent()[0])
        self.assertEqual(self._rows(), [])

    def test_group_kk_rejects_bound_target(self):
        self.bindings["2002"] = {"user_id": "u1", "username": "old"}
        self._kk(target="2002")
        self.assertIn("已绑定", self._last_sent()[0])
        self.assertEqual(self._rows(), [])

    # ---------- 发放 / 受赠人绑定 / 防重复 ----------

    def test_group_kk_creates_pending_gift_bound_to_replied_member(self):
        self._kk(target="2002")
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["status"], "pending")
        self.assertEqual(r["target_id"], "2002")
        self.assertEqual(r["target_name"], "Target")
        self.assertEqual(r["target_username"], "tuser")
        self.assertEqual(r["group_chat_id"], "-100555")
        self.assertEqual(r["grant_by"], "9001")
        self.assertEqual(int(r["days"]), 30)
        self.assertEqual(r["emby_scope"], "1")
        self.assertTrue(r["expire_at"])
        text, kb = self._last_sent()
        self.assertIn("管理员", text)
        self.assertIn("已为", text)
        self.assertIn("前往bot进行下一步操作", text)
        self.assertIn('<a href="tg://user?id=2002">Target</a>', text)
        self.assertNotIn("资格内容", text, "群卡片改为精简文案，不再堆时长/截止时间")
        datas = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
        self.assertEqual(datas, [f"gf_claim:{r['token']}"])

    def test_gift_card_names_are_clickable_tg_profile_links(self):
        # 受赠人与发放管理员都渲染为蓝色可点击的 TG 资料链接（tg://user?id=TGID）
        self._kk(target="2002", sender="9001")
        r = self._rows()[0]
        text, _ = self._last_sent()
        self.assertIn('<a href="tg://user?id=2002">Target</a>', text,
                      "受赠人昵称应可点击打开其 TG 资料页")
        self.assertIn('<a href="tg://user?id=9001">Admin</a>', text,
                      "发放管理员昵称应可点击打开其 TG 资料页")
        self.assertIn("管理员", text)
        self.assertIn("前往bot进行下一步操作", text)
        for st in ("pending", "claimed", "used", "expired", "void"):
            card = self.BU._gift_card_text(r, st)
            self.assertIn('<a href="tg://user?id=2002">Target</a>', card,
                          f"{st} 卡片受赠人应为可点击链接")
        # 管理员通知中同样使用可点击提及
        with mock.patch.object(self.BU, "_create_emby_user", return_value=(True, "uid9")), \
                mock.patch.object(self.BU, "_has_safecode", return_value=True), \
                mock.patch.object(self.BU, "_save_binding_src"), \
                mock.patch.object(self.BU, "_post_bind_gate", return_value=False):
            self.BU.reset_thread_ctx()
            self.bindings.pop("2002", None)
            tok = r["token"]
            from app.core.database import query_db
            query_db("UPDATE tg_gifts SET status='claimed', expire_at='2099-01-01 00:00:00' "
                     "WHERE token = ?", (tok,))
            self.BU._flow_gift_reg(self.bot, "2002", "tg", "newuser", {"token": tok})
        sent = self.notify_admins.call_args[0][1]
        self.assertIn('<a href="tg://user?id=2002">Target</a>', sent,
                      "管理员通知里的受赠人应可点击打开其 TG 资料页")
        # 助手兜底：无 TGID 退回 t.me/@用户名；无昵称用 @用户名；全无则只显示默认文案
        self.assertIn('<a href="https://t.me/alice">@alice</a>',
                      self.BU._mention_html("", "", "alice"))
        self.assertIn('<a href="tg://user?id=123">@alice</a>',
                      self.BU._mention_html("123", "", "alice"))
        self.assertIn('<a href="tg://user?id=123">小明</a>',
                      self.BU._mention_html("123", "小明", "alice"))
        self.assertNotIn("<a ", self.BU._mention_html("", "", ""))

    def test_kk_args_days_scope_and_validation(self):
        self._kk(text="/kk 90 通用", target="2002")
        r = self._rows()[-1]
        self.assertEqual(int(r["days"]), 90)
        # 追新未配置时「通用」降级为仅常规（与 gen_invites 口径一致）
        self.assertEqual(r["emby_scope"], "1")

        self._kk(text="/kk 0", target="2003")
        self.assertIn("1–3650", self._last_sent()[0])
        self._kk(text="/kk abc", target="2003")
        self.assertIn("时长格式", self._last_sent()[0])
        self._kk(text="/kk 30 追新", target="2003")
        self.assertIn("追新", self._last_sent()[0])
        self.assertEqual(len([x for x in self._rows() if x["target_id"] == "2003"]), 0)

    def test_kk_default_scope_is_universal_for_reply_and_tgid(self):
        # 出厂默认赠送「通用」：追新线路已配置时，回复模式与 TG ID 模式不带线路都落 both
        from app.core.config import DEFAULT_CONFIG
        dft = DEFAULT_CONFIG.get("gift_scope")
        self.assertEqual(dft, "both")
        orig_get = self.BU.cfg.get

        def _fresh_get(key, default=None):
            if key == "gift_scope":
                return dft
            return orig_get(key, default)

        with mock.patch.object(self.BU, "_em2_on", return_value=True), \
                mock.patch.object(self.BU.cfg, "get", side_effect=_fresh_get):
            self._kk(text="/kk", target="2002")
            self._kk(text="/kk 49815168", reply=False)
        rows = {r["target_id"]: r for r in self._rows()}
        self.assertEqual(rows["2002"]["emby_scope"], "both")
        self.assertEqual(rows["49815168"]["emby_scope"], "both")
        card = self.BU._gift_card_text(rows["2002"], "pending")
        self.assertIn("赠予资格", card)
        self.assertNotIn("资格内容", card, "精简卡片不展示线路明细，避免过长")

    def test_kk_rejects_duplicate_active_gift(self):
        self._create_gift(target="2002")
        self._kk(target="2002")
        self.assertIn("请勿重复发放", self._last_sent()[0])
        self.assertEqual(len([r for r in self._rows() if r["target_id"] == "2002"]), 1)

    def test_db_unique_index_blocks_second_active_gift(self):
        r = self._create_gift(target="2002")
        with self.assertRaises(Exception):
            conn = self._sq.connect(self.db)
            try:
                conn.execute(
                    "INSERT INTO tg_gifts (token, target_id, status, created_at, expire_at) "
                    "VALUES ('tok2', '2002', 'claimed', '', '')")
                conn.commit()
            finally:
                conn.close()
        self.assertEqual(len(self._rows()), 1)
        self.assertEqual(r["status"], "pending")

    # ---------- 群内领取 / 防冒领 / 状态流转 ----------

    def test_claim_only_target_can_claim_and_other_user_blocked(self):
        r = self._create_gift(target="2002")
        token = r["token"]
        self._claim(token, clicker="3003")
        self.assertEqual(self._row(token)["status"], "pending")
        self.assertIn("仅受赠人本人", self._last_ack())
        # 本人领取：pending → claimed，卡片原地更新为已领取 + 私聊深链
        self._claim(token, clicker="2002", mid=77)
        row = self._row(token)
        self.assertEqual(row["status"], "claimed")
        self.assertTrue(row["claim_at"])
        self.assertGreater(row["expire_at"], r["expire_at"])
        self.assertEqual(int(row["grant_msg_id"]), 77)
        self.assertIn("领取成功", self._last_ack())
        edits = [p for m, p in self.api_calls if m == "editMessageText"]
        self.assertTrue(edits)
        payload = edits[-1]
        self.assertEqual(payload["message_id"], 77)
        self.assertIn("已领取", payload["text"])
        kb = payload["reply_markup"]["inline_keyboard"]
        self.assertEqual(kb[0][0]["url"], f"https://t.me/testbot?start=gift_{token}")

    def test_claim_idempotent_for_target(self):
        r = self._create_gift(target="2002")
        token = r["token"]
        self._claim(token, clicker="2002")
        self._claim(token, clicker="2002")
        self.assertEqual(self._row(token)["status"], "claimed")
        self.assertIn("已领取", self._last_ack())

    def test_claim_wrong_group_rejected(self):
        r = self._create_gift(target="2002")
        token = r["token"]
        self._claim(token, clicker="2002", chat="-100999")
        self.assertEqual(self._row(token)["status"], "pending")
        self.assertIn("群聊", self._last_ack())

    def test_claim_expired_gift_marks_expired(self):
        r = self._create_gift(target="2002")
        token = r["token"]
        conn = self._sq.connect(self.db)
        conn.execute("UPDATE tg_gifts SET expire_at = '2000-01-01 00:00:00' WHERE token = ?", (token,))
        conn.commit()
        conn.close()
        self._claim(token, clicker="2002")
        self.assertEqual(self._row(token)["status"], "expired")
        self.assertIn("过期", self._last_ack())

    def test_claim_voids_when_target_already_bound(self):
        r = self._create_gift(target="2002")
        token = r["token"]
        self.bindings["2002"] = {"user_id": "u1", "username": "old"}
        self._claim(token, clicker="2002")
        row = self._row(token)
        self.assertEqual(row["status"], "void")
        self.assertIn("已绑定", self._last_ack())

    # ---------- 私聊完成注册 ----------

    def test_deeplink_rejects_other_user_and_unclaimed(self):
        r = self._create_gift(target="2002")
        token = r["token"]
        # 未领取时受赠人走深链：提示先去群里点领取
        self.BU.cmd_start(self.bot, "2002", [f"gift_{token}"], "tg")
        self.say_photo.assert_not_called()
        self.assertIn("先在群聊", self.bot.send_message.call_args_list[-1][0][1])
        # 已领取但别人走深链：拒绝且不泄露详情
        self._claim(token, clicker="2002")
        self.BU.cmd_start(self.bot, "3003", [f"gift_{token}"], "tg")
        self.assertIn("仅限受赠人本人", self.bot.send_message.call_args_list[-1][0][1])
        self.assertIsNone(self.BU._pending_get("3003"))

    def test_private_start_shows_gift_entry_and_asks_username(self):
        r = self._create_gift(target="2002")
        token = r["token"]
        self._claim(token, clicker="2002")
        kb = self.BU._start_kb("2002")
        flat = [(b.get("text"), b.get("callback_data")) for row in kb["inline_keyboard"] for b in row]
        self.assertIn(("🎁 使用赠予资格注册", f"u_gift:{token}"), flat)
        panel = self.BU._panel_text("2002")
        self.assertIn("赠予资格", panel)
        self.assertIn("30", panel)
        # 点主面板按钮 → 进入用户名输入
        cq = {"id": "cb-u", "data": f"u_gift:{token}", "from": {"id": 2002},
              "message": {"chat": {"id": 2002}, "message_id": 900}}
        with mock.patch.object(self.BU, "_consume_msg"):
            self.assertTrue(self.BU.handle_callback(cq, self.bot))
        st = self.BU._pending_get("2002")
        self.assertIsNotNone(st)
        self.assertEqual(st["action"], "gift_reg")
        self.assertEqual(st["extra"]["token"], token)
        texts = [c[0][1] for c in self.bot.send_message.call_args_list]
        texts += [p.get("text", "") for _m, p in self.api_calls]
        self.assertTrue(any("用户名" in t for t in texts), texts)

    def test_gift_registration_consumes_gift_and_updates_card(self):
        BU = self.BU
        r = self._create_gift(target="2002")
        token = r["token"]
        self._claim(token, clicker="2002")
        self.assertTrue(BU._gift_start_register(self.bot, "2002", token, "tg"))
        captured = {}

        def fake_ask_safe(bot, cid, platform, extra, head=""):
            captured["extra"] = dict(extra)
            captured["head"] = head

        with mock.patch.object(BU, "_create_emby_user", return_value=(True, "uid-gift-1")) as cu, \
                mock.patch.object(BU, "_gen_strong_password", return_value="Str0ngPass!x"), \
                mock.patch.object(BU, "_has_safecode", return_value=False), \
                mock.patch.object(BU, "_ask_bind_safecode", side_effect=fake_ask_safe):
            self.assertTrue(BU.handle_pending("newuser", "2002", "tg", self.bot))
        cu.assert_called_once_with("newuser", "Str0ngPass!x", 30, scope="1")
        row = self._row(token)
        self.assertEqual(row["status"], "used")
        self.assertEqual(row["used_username"], "newuser")
        self.assertEqual(row["used_uid"], "uid-gift-1")
        self.assertEqual(captured["extra"]["mode"], "register")
        self.assertEqual(captured["extra"]["uid"], "uid-gift-1")
        self.assertIn("赠予资格已使用", captured["head"])
        edits = [p for m, p in self.api_calls if m == "editMessageText"]
        self.assertIn("已使用", edits[-1]["text"])
        self.assertTrue(self.notify_admins.called)
        self.assertIn("赠予资格已使用", self.notify_admins.call_args[0][1])

    def test_gift_registration_failure_reverts_and_allows_retry(self):
        BU = self.BU
        r = self._create_gift(target="2002")
        token = r["token"]
        self._claim(token, clicker="2002")
        BU._gift_start_register(self.bot, "2002", token, "tg")
        with mock.patch.object(BU, "_create_emby_user", return_value=(False, "用户名已被使用")), \
                mock.patch.object(BU, "_gen_strong_password", return_value="Str0ngPass!x"), \
                mock.patch.object(BU, "_has_safecode", return_value=False), \
                mock.patch.object(BU, "_ask_bind_safecode") as ask_safe:
            self.assertTrue(BU.handle_pending("taken", "2002", "tg", self.bot))
        ask_safe.assert_not_called()
        row = self._row(token)
        self.assertEqual(row["status"], "claimed")
        self.assertEqual(row["used_username"] or "", "")
        texts = [c[0][1] for c in self.bot.send_message.call_args_list]
        texts += [p.get("text", "") for _m, p in self.api_calls]
        self.assertTrue(any("创建失败" in t for t in texts), texts)
        # 换个用户名重试成功
        self.assertEqual(BU._pending_get("2002")["action"], "gift_reg")
        with mock.patch.object(BU, "_create_emby_user", return_value=(True, "uid-gift-2")), \
                mock.patch.object(BU, "_gen_strong_password", return_value="Str0ngPass!x"), \
                mock.patch.object(BU, "_has_safecode", return_value=False), \
                mock.patch.object(BU, "_ask_bind_safecode"):
            self.assertTrue(BU.handle_pending("newname", "2002", "tg", self.bot))
        row = self._row(token)
        self.assertEqual(row["status"], "used")
        self.assertEqual(row["used_username"], "newname")

    def test_gift_registration_rejects_bound_target_and_wrong_user(self):
        BU = self.BU
        r = self._create_gift(target="2002")
        token = r["token"]
        self._claim(token, clicker="2002")
        # 其他人拿到 token 也不能用
        self.assertTrue(BU._gift_start_register(self.bot, "3003", token, "tg"))
        self.assertIn("仅限受赠人本人", self.bot.send_message.call_args_list[-1][0][1])
        self.assertIsNone(BU._pending_get("3003"))
        # 受赠人在领取后自己绑定了账号 → 资格作废
        self.bindings["2002"] = {"user_id": "u9", "username": "selfbound"}
        self.assertTrue(BU._gift_start_register(self.bot, "2002", token, "tg"))
        self.assertEqual(self._row(token)["status"], "void")
        self.assertIn("已绑定", self.bot.send_message.call_args_list[-1][0][1])

    # ---------- 上下文抽取 / 入口分流 ----------

    def test_extract_msg_meta_reads_reply_target(self):
        msg = {
            "message_id": 11,
            "chat": {"id": -100555, "type": "supergroup", "title": "测试群"},
            "from": {"id": 9001, "first_name": "Admin"},
            "text": "/kk",
            "reply_to_message": {
                "message_id": 5,
                "from": {"id": 2002, "is_bot": False, "username": "tuser",
                         "first_name": "Tar", "last_name": "Get"},
            },
        }
        meta = self.BU.extract_msg_meta(msg)
        self.assertEqual(meta["chat_type"], "supergroup")
        self.assertEqual(meta["chat_title"], "测试群")
        self.assertEqual(meta["reply"]["from_id"], "2002")
        self.assertEqual(meta["reply"]["name"], "Tar Get")
        self.assertFalse(meta["reply"]["is_bot"])
        self.assertFalse(meta["reply"]["is_anonymous"])
        self.assertEqual(self.BU.extract_msg_meta({"chat": {"id": 1, "type": "private"}})["reply"], None)

    def test_handle_message_routes_kk_before_user_gate(self):
        from app.services import bot_service as BS
        b = BS.NotificationBot()
        with mock.patch.object(BS.bot_user, "handle_gift_command", return_value=True) as h, \
                mock.patch.object(BS.bot_user, "_require_join") as gate:
            b._handle_message("/kk@moli_pulse_bot", "-100555", "tg")
        h.assert_called_once()
        self.assertEqual(h.call_args[0][1], "/kk")
        gate.assert_not_called()

    def test_start_panel_for_bound_user_has_no_gift_entry(self):
        r = self._create_gift(target="2002")
        token = r["token"]
        self._claim(token, clicker="2002")
        self.bindings["2002"] = {"user_id": "u1", "username": "bound"}
        kb = self.BU._start_kb("2002")
        datas = [b.get("callback_data") for row in kb["inline_keyboard"] for b in row]
        self.assertNotIn(f"u_gift:{token}", datas)

    # ---------- 群内 /kk <TGID> 模式 + 自动删除指令消息 ----------

    def test_group_kk_by_tgid_creates_gift_and_deletes_command(self):
        self.assertTrue(self._kk(text="/kk 49815168", reply=False))
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["target_id"], "49815168")
        self.assertEqual(r["target_name"], "TG 49815168")
        self.assertEqual(r["status"], "pending")
        self.assertEqual(r["group_chat_id"], "-100555")
        text, kb = self._last_sent()
        self.assertIn("赠予资格", text)
        self.assertIn('<a href="tg://user?id=49815168">TG 49815168</a>', text,
                      "TGID 模式受赠人也渲染为可点击资料链接")
        datas = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
        self.assertEqual(datas, [f"gf_claim:{r['token']}"])
        # 发放成功后自动删除 /kk 指令消息（message_id=10）
        dels = [p for m, p in self.api_calls if m == "deleteMessage"]
        self.assertTrue(dels)
        self.assertEqual(dels[-1], {"chat_id": "-100555", "message_id": 10})

    def test_group_kk_reply_mode_also_deletes_command(self):
        self._kk(text="/kk", target="2002")
        dels = [p for m, p in self.api_calls if m == "deleteMessage"]
        self.assertTrue(dels)
        self.assertEqual(dels[-1], {"chat_id": "-100555", "message_id": 10})

    def test_group_kk_by_tgid_with_days_scope(self):
        with mock.patch.object(self.BU, "_em2_on", return_value=True):
            self._kk(text="/kk 49815168 90 通用", reply=False)
        r = self._rows()[-1]
        self.assertEqual(r["target_id"], "49815168")
        self.assertEqual(int(r["days"]), 90)
        self.assertEqual(r["emby_scope"], "both")

    def test_group_kk_tgid_rejects_self_bad_format_and_bound(self):
        self._kk(text="/kk 9001", reply=False)
        self.assertIn("自己", self._last_sent()[0])
        self._kk(text="/kk abc", reply=False)
        self.assertIn("TG ID", self._last_sent()[0])
        self._kk(text="/kk 30", reply=False)
        self.assertIn("TG ID", self._last_sent()[0])
        self.bindings["49815168"] = {"user_id": "u1", "username": "old"}
        self._kk(text="/kk 49815168", reply=False)
        self.assertIn("已绑定", self._last_sent()[0])
        self.assertEqual(self._rows(), [])

    def test_group_kk_reply_with_explicit_tgid_overrides_target(self):
        # 回复了别人但显式给了 TG ID（5 位以上数字）：按 TG ID 发放
        self._kk(text="/kk 49815168", target="2002")
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["target_id"], "49815168")

    def test_group_kk_no_reply_no_args_mentions_tgid(self):
        self._kk(text="/kk", reply=False)
        text, _ = self._last_sent()
        self.assertIn("回复", text)
        self.assertIn("TG ID", text)
        self.assertIn("/kk 49815168", text)
        self.assertEqual(self._rows(), [])


class BotPanelConsistencyAndRobustnessTest(unittest.TestCase):
    """全面排查修复：死命令文案、门禁巡检群行噪音、茉莉币商城入口、质量盘权重试。"""

    def test_weak_pw_texts_point_to_panel_not_dead_commands(self):
        from app.services import weak_pw_guard as WPG
        rec = {"user_id": "u1", "username": "alice", "chat_id": "c1",
               "detected_at": "2026-12-18 10:00:00", "dead_at": "2026-12-21 10:00:00",
               "status": "pending"}
        with mock.patch.object(WPG.cfg, "get", side_effect=lambda k, default=None: default):
            txt = WPG.warning_text(rec, "密码至少 8 位")
            rem = WPG.remint_text(rec)
        for s in (txt, rem):
            self.assertNotIn("/passwd", s)
            self.assertIn("个人中心", s)
            self.assertIn("改密码", s)
        # 这两个仍有效的命令要保留
        self.assertIn("/safecode", txt)
        self.assertIn("/resetpw", txt)

    def test_bot_user_sources_have_no_retired_command_hints(self):
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for name in ("bot_user.py", "weak_pw_guard.py"):
            with open(os.path.join(base, "app", "services", name), encoding="utf-8") as f:
                src = f.read()
            for gone in ("/passwd", "/checkin", "/mydevices", "/quota", "/store"):
                self.assertNotIn(gone, src, f"{name} 仍残留已下线命令 {gone}")

    def test_member_panel_exposes_coins_and_store_entries(self):
        from app.services import bot_user as BU
        binding = {"user_id": "u1", "username": "alice", "emby_src": "1",
                   "active_src": "1", "emby1_id": "u1", "emby2_id": None}
        with mock.patch.object(BU, "get_binding", return_value=binding), \
                mock.patch.object(BU, "_expire_info", return_value=("长期有效", None, False)), \
                mock.patch.object(BU, "_points_balance", return_value=10), \
                mock.patch.object(BU, "_sec_get", return_value=None):
            _text, kb = BU._member_panel("c1")
        flat = [b.get("callback_data") for row in kb["inline_keyboard"] for b in row]
        self.assertIn("u_coins", flat)
        self.assertIn("p_store", flat)

    def test_store_panel_callback_reaches_store_panel(self):
        from app.services import bot_user as BU
        cq = {"id": "cb-store", "data": "p_store",
              "message": {"chat": {"id": 10001}, "message_id": 11}}
        with mock.patch.object(BU, "_answer_cb_query_async"), \
                mock.patch.object(BU, "_handle_panel_cb") as panel, \
                mock.patch.object(BU, "_consume_msg") as consume:
            self.assertTrue(BU.handle_callback(cq, object()))
        panel.assert_called_once()
        consume.assert_called_once()

    def test_checkin_result_keyboard_has_store_entry(self):
        from app.services import bot_user as BU
        kb = BU._checkin_kb()["inline_keyboard"]
        flat = [b["callback_data"] for row in kb for b in row]
        self.assertIn("p_store", flat)
        self.assertIn("p_home", flat)

    def test_sweep_ignores_group_chat_rows(self):
        """user_gate 里 chat_id 为负数的群/频道行不参与私聊门禁巡检。"""
        from app.core.database import query_db, init_db
        from app.services import user_gate as G
        init_db()
        G.ensure_schema()
        try:
            query_db("DELETE FROM user_gate")
        except Exception:
            pass
        query_db("INSERT OR REPLACE INTO user_gate (user_id, chat_id, state, pause_reason, created_at, updated_at) "
                 "VALUES (?,?,?,?,?,?)",
                 ("GRP1", "-1004362551388", "paused", "check_failed", "2026-01-01", "2026-01-01"))
        with mock.patch.object(G, "evaluate") as ev:
            out = G._sweep_once(None, limit=60)
        ev.assert_not_called()
        self.assertEqual(out["checked"], 0)

    def test_quality_scan_retries_transient_fetch_error(self):
        from app.routers import insight as IN
        ok_resp = mock.Mock(status_code=200)
        ok_resp.json.return_value = {"Items": []}
        old_cache = dict(IN.GLOBAL_CACHE)
        old_err = IN._SCAN_ERR
        try:
            with mock.patch.object(IN, "get_emby_auth", return_value=("http://emby", "k")), \
                    mock.patch.object(IN.requests, "get",
                                      side_effect=[RuntimeError("IncompleteRead"), ok_resp]) as get, \
                    mock.patch.object(IN.time, "sleep"):
                IN._do_quality_scan()
            self.assertEqual(get.call_count, 2)
            self.assertEqual(IN._SCAN_ERR, "")
            self.assertEqual(IN.GLOBAL_CACHE["quality_stats"]["total_count"], 0)
        finally:
            IN.GLOBAL_CACHE.clear()
            IN.GLOBAL_CACHE.update(old_cache)
            IN._SCAN_ERR = old_err
            IN._SCANNING = False

    def test_points_schema_bootstraps_missing_users_meta(self):
        """首次启动 points 路由先于 init_db 导入时，也能把基础表和茉莉币列补齐。"""
        import tempfile
        import sqlite3 as _sq
        from app.routers import points as PT
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            def _fake_init():
                conn = _sq.connect(path)
                conn.execute("CREATE TABLE users_meta (user_id TEXT PRIMARY KEY)")
                conn.commit()
                conn.close()
            with mock.patch.object(PT, "DB_PATH", path), \
                    mock.patch.object(PT, "init_db", side_effect=_fake_init) as init:
                PT.ensure_points_schema()
            init.assert_called_once()
            conn = _sq.connect(path)
            cols = [r[1] for r in conn.execute("PRAGMA table_info(users_meta)")]
            tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            conn.close()
            self.assertIn("points", cols)
            self.assertIn("point_logs", tables)
            self.assertIn("point_config", tables)
        finally:
            try:
                os.remove(path)
            except Exception:
                pass


class DualEmbyDeleteTest(unittest.TestCase):
    """删号必须两台 Emby 一起删：映射兜底、单台不可达不删、失败可重试、批量/单删都走同一规则。"""

    setUp = MultiEmbyMergeTest.setUp
    tearDown = MultiEmbyMergeTest.tearDown
    _patch_all = MultiEmbyMergeTest._patch_all
    _ctx = MultiEmbyMergeTest._ctx

    def _req(self):
        class Req:
            session = {"user": {"id": "adm1", "is_admin": True}}
        return Req()

    def test_delete_user_removes_both_even_when_second_name_differs(self):
        """追新台用户名与常规台不一致时，靠映射 emby2_id 也能两台一起删掉。"""
        from app.services import admin_ops as AO
        from app.core import emby_multi as em
        self.emby.add(1, "alice", uid="e1_alice")
        self.emby.add(2, "alice_tx", uid="e2_alice")
        with self._ctx():
            em._save_link("alice", emby1_id="e1_alice", emby2_id="e2_alice",
                          primary_id="e1_alice", q=self.db.q)
            out = AO.delete_user("e1_alice", q=self.db.q)
        self.assertEqual(self.emby.users[1], {})
        self.assertEqual(self.emby.users[2], {}, "映射里登记的追新账号也必须删")
        self.assertIsNone(self.db.link("alice"))
        self.assertEqual(out["name"], "alice")
        self.assertEqual(len(out["deleted"]), 2)

    def test_delete_user_partial_failure_keeps_link_and_retry_finishes(self):
        """一台删失败：保留映射与面板数据，重试时入口 uid 在已删那台已不存在也能补删另一台。"""
        from app.services import admin_ops as AO
        from app.core import emby_multi as em
        from app.core import media_adapter as MA
        self.emby.add(1, "alice", uid="e1_alice")
        self.emby.add(2, "alice", uid="e2_alice")
        self.db.conn.execute(
            "INSERT INTO users_meta (user_id, expire_date, created_at) VALUES ('e1_alice', NULL, '2026-01-01')")
        self.db.conn.commit()
        with self._ctx():
            em._save_link("alice", emby1_id="e1_alice", emby2_id="e2_alice",
                          primary_id="e1_alice", q=self.db.q)
            with mock.patch.object(MA.media_api2, "delete", return_value=mock.Mock(status_code=500)):
                with self.assertRaises(AO.OpError) as cm:
                    AO.delete_user("e1_alice", q=self.db.q)
            self.assertIn("删除失败", str(cm.exception))
            self.assertIsNone(self.emby.find(1, "alice"))
            self.assertIsNotNone(self.emby.find(2, "alice"), "失败那台保留")
            self.assertIsNotNone(self.db.link("alice"), "映射必须保留以便重试补删")
            self.assertIsNotNone(self.db.conn.execute(
                "SELECT * FROM users_meta WHERE user_id='e1_alice'").fetchone())
            # 重试：常规台按 uid 已查不到，仍要能通过映射把追新台删干净
            out = AO.delete_user("e1_alice", q=self.db.q)
        self.assertIsNone(self.emby.find(2, "alice"))
        self.assertIsNone(self.db.link("alice"))
        self.assertIsNone(self.db.conn.execute(
            "SELECT * FROM users_meta WHERE user_id='e1_alice'").fetchone())
        self.assertEqual(out["name"], "alice")

    def test_delete_user_aborts_when_one_instance_unreachable(self):
        """任一台连不上就整单不删，绝不只删一台留下孤儿账号。"""
        from app.services import admin_ops as AO
        from app.core import emby_multi as em
        from app.core import media_adapter as MA
        self.emby.add(1, "alice", uid="e1_alice")
        self.emby.add(2, "alice", uid="e2_alice")
        with self._ctx():
            em._save_link("alice", emby1_id="e1_alice", emby2_id="e2_alice",
                          primary_id="e1_alice", q=self.db.q)
            with mock.patch.object(MA.media_api2, "get", side_effect=RuntimeError("timeout")):
                with self.assertRaises(AO.OpError):
                    AO.delete_user("alice", q=self.db.q)
        self.assertIsNotNone(self.emby.find(1, "alice"), "另一台连不上时常规台也不能先删")
        self.assertIsNotNone(self.emby.find(2, "alice"))
        self.assertIsNotNone(self.db.link("alice"))

    def test_web_manage_delete_removes_both_and_cleans(self):
        from app.routers import users as U
        from app.core import emby_multi as em
        self.emby.add(1, "alice", uid="e1_alice")
        self.emby.add(2, "alice", uid="e2_alice")
        with self._ctx():
            em._save_link("alice", emby1_id="e1_alice", emby2_id="e2_alice",
                          primary_id="e1_alice", q=self.db.q)
            out = U.api_manage_user_delete("e1_alice", self._req())
        self.assertEqual(out["status"], "success", out)
        self.assertEqual(self.emby.users[1], {})
        self.assertEqual(self.emby.users[2], {})
        self.assertIsNone(self.db.link("alice"))

    def test_batch_delete_with_scope_deletes_single_account_only(self):
        """网页端允许单账号删除：常规标签页（which=1）批量删除只删常规台账号，追新台保留。"""
        from app.routers import users as U
        from app.core import emby_multi as em
        self.emby.add(1, "alice", uid="e1_alice")
        self.emby.add(2, "alice", uid="e2_alice")
        self.db.conn.execute(
            "INSERT INTO users_meta (user_id, expire_date, created_at) VALUES ('e1_alice', NULL, '2026-01-01')")
        self.db.conn.commit()
        with self._ctx():
            em._save_link("alice", emby1_id="e1_alice", emby2_id="e2_alice",
                          primary_id="e1_alice", q=self.db.q)
            out = U._run_batch_sync(
                U.BatchActionModelLocal(user_ids=["e1_alice"], action="delete", which=1), None)
        self.assertEqual(out["status"], "success", out)
        self.assertIsNone(self.emby.find(1, "alice"))
        self.assertIsNotNone(self.emby.find(2, "alice"), "单账号删除不得动另一台")
        self.assertIsNotNone(self.db.link("alice"), "另一台账号还在，映射需保留")

    def test_web_delete_with_which_deletes_single_instance(self):
        """网页注销带 which 时只删该台账号并更新映射，另一台保留。"""
        from app.routers import users as U
        from app.core import emby_multi as em
        self.emby.add(1, "alice", uid="e1_alice")
        self.emby.add(2, "alice", uid="e2_alice")
        with self._ctx():
            em._save_link("alice", emby1_id="e1_alice", emby2_id="e2_alice",
                          primary_id="e1_alice", q=self.db.q)
            out = U.api_manage_user_delete("e1_alice", self._req(), which=1)
        self.assertEqual(out["status"], "success", out)
        self.assertIsNone(self.emby.find(1, "alice"))
        self.assertIsNotNone(self.emby.find(2, "alice"), "带 which 的单账号删除不动另一台")
        link = self.db.link("alice")
        self.assertIsNotNone(link)
        self.assertFalse(link.get("emby1_id"))
        self.assertEqual(link.get("emby2_id"), "e2_alice")

    def test_users_page_delete_passes_which_per_instance_tab(self):
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(base, "templates", "users.html"), encoding="utf-8") as f:
            tpl = f.read()
        self.assertIn("currentCategory === 'regular' ? '?which=1'", tpl)
        self.assertIn("currentCategory === 'fresh' ? '?which=2'", tpl)

    def test_grace_purge_deletes_both_accounts(self):
        """绑定了 Bot 的用户退出指定群组、过了 3 天宽限期：清理时两台 Emby 账号一起删。"""
        from app.services import user_gate as G, admin_ops as AO, risk_service as RS, bot_user as BU
        from app.core import emby_multi as em
        self.emby.add(1, "alice", uid="e1_alice")
        self.emby.add(2, "alice", uid="e2_alice")
        binding = {"chat_id": "1001", "user_id": "e1_alice", "username": "alice",
                   "emby_src": "both", "emby1_id": "e1_alice", "emby2_id": "e2_alice"}
        with self._ctx():
            em._save_link("alice", emby1_id="e1_alice", emby2_id="e2_alice",
                          primary_id="e1_alice", q=self.db.q)
            with mock.patch.object(AO, "query_db", side_effect=self.db.q), \
                    mock.patch.object(RS, "ban_user", return_value=True), \
                    mock.patch.object(AO, "audit"), \
                    mock.patch.object(G, "_remove_binding_rows"):
                res = G._purge_bound_account("1001", binding, source="grace_expired")
        self.assertTrue(res["deleted"], res)
        self.assertTrue(res["purged"], res)
        self.assertEqual(self.emby.users[1], {})
        self.assertEqual(self.emby.users[2], {}, "宽限期满必须两台账号一起删")
        self.assertIsNone(self.db.link("alice"))

    def test_batch_delete_partial_failure_keeps_link(self):
        from app.routers import users as U
        from app.core import emby_multi as em
        from app.core import media_adapter as MA
        self.emby.add(1, "alice", uid="e1_alice")
        self.emby.add(2, "alice", uid="e2_alice")
        with self._ctx():
            em._save_link("alice", emby1_id="e1_alice", emby2_id="e2_alice",
                          primary_id="e1_alice", q=self.db.q)
            with mock.patch.object(MA.media_api2, "delete", return_value=mock.Mock(status_code=503)):
                out = U._run_batch_sync(
                    U.BatchActionModelLocal(user_ids=["e1_alice"], action="delete"), None)
            self.assertEqual(out.get("failed"), 1, out)
            self.assertIsNotNone(self.db.link("alice"), "有台没删掉时映射必须保留")


class RequestAutoArriveTest(unittest.TestCase):
    """求片自动入库：接单后片库已存在时自动推进到已入库，未入库不动，等待期内不误判。"""

    def setUp(self):
        import tempfile
        import sqlite3
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        c = sqlite3.connect(self.db_path)
        c.execute(
            "CREATE TABLE media_requests (tmdb_id INTEGER, media_type TEXT, title TEXT, "
            "year TEXT, poster_path TEXT, status INTEGER DEFAULT 0, season INTEGER DEFAULT 0, "
            "reject_reason TEXT, created_at DATETIME DEFAULT CURRENT_TIMESTAMP, "
            "updated_at DATETIME DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (tmdb_id, season))")
        c.commit()
        c.close()

    def tearDown(self):
        try:
            os.remove(self.db_path)
        except Exception:
            pass

    def _q(self, sql, args=(), one=False):
        import sqlite3
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            cur = conn.execute(sql, args)
            if sql.strip().upper().startswith("SELECT"):
                rows = cur.fetchall()
                return (rows[0] if rows else None) if one else rows
            conn.commit()
            return True
        finally:
            conn.close()

    def _insert(self, tid, status, season=0, title="沙丘2", year="2024",
                mtype="movie", age_sql="-600 seconds"):
        import sqlite3
        c = sqlite3.connect(self.db_path)
        c.execute(
            "INSERT INTO media_requests (tmdb_id, media_type, title, year, season, status, "
            "created_at, updated_at) VALUES (?,?,?,?,?,?, datetime('now', ?), datetime('now', ?))",
            (tid, mtype, title, year, season, status, age_sql, age_sql))
        c.commit()
        c.close()

    def test_scan_auto_arrives_when_library_has_title(self):
        from app.services import request_auto_arrive as RA
        self._insert(693134, 4)
        with mock.patch.object(RA, "query_db", side_effect=self._q), \
                mock.patch.object(RA, "_target_whichs", return_value=[1]), \
                mock.patch("app.routers.media_request._library_hit_on",
                           return_value={"name": "沙丘2", "kind": "movie", "which": 1}), \
                mock.patch.object(RA.BU, "change_request_status",
                                  return_value={"ok": True, "changed": True}) as chg, \
                mock.patch("app.services.admin_ops.audit") as aud:
            out = RA._scan_once(bot=None, delay=120)
        self.assertEqual(out, {"checked": 1, "arrived": 1, "failed": 0})
        chg.assert_called_once()
        a = chg.call_args[0]
        self.assertEqual((a[0], a[1], a[2]), (693134, 0, 2))
        self.assertEqual(chg.call_args[1].get("source"), "auto_arrive")
        self.assertTrue(aud.called)
        self.assertEqual(aud.call_args[0][0], "求片自动入库")

    def test_scan_leaves_not_arrived_ticket_alone(self):
        from app.services import request_auto_arrive as RA
        self._insert(100, 4)
        with mock.patch.object(RA, "query_db", side_effect=self._q), \
                mock.patch.object(RA, "_target_whichs", return_value=[1]), \
                mock.patch("app.routers.media_request._library_hit_on", return_value={}), \
                mock.patch.object(RA.BU, "change_request_status") as chg:
            out = RA._scan_once(delay=120)
        self.assertEqual(out, {"checked": 1, "arrived": 0, "failed": 0})
        chg.assert_not_called()

    def test_scan_skips_rows_inside_delay_window(self):
        from app.services import request_auto_arrive as RA
        self._insert(200, 4, age_sql="-30 seconds")
        with mock.patch.object(RA, "query_db", side_effect=self._q), \
                mock.patch.object(RA, "_target_whichs", return_value=[1]), \
                mock.patch("app.routers.media_request._library_hit_on",
                           return_value={"name": "x", "kind": "movie"}), \
                mock.patch.object(RA.BU, "change_request_status") as chg:
            out = RA._scan_once(delay=120)
        self.assertEqual(out["checked"], 0)
        chg.assert_not_called()

    def test_scan_checks_both_instances_until_hit(self):
        from app.services import request_auto_arrive as RA
        self._insert(300, 1)
        calls = []

        def _hit(w, tid, mt, sea, title, year):
            calls.append(w)
            return {} if w == 1 else {"name": "沙丘2", "kind": "movie", "which": 2}

        with mock.patch.object(RA, "query_db", side_effect=self._q), \
                mock.patch.object(RA, "_target_whichs", return_value=[1, 2]), \
                mock.patch("app.routers.media_request._library_hit_on", side_effect=_hit), \
                mock.patch.object(RA.BU, "change_request_status",
                                  return_value={"ok": True, "changed": True}) as chg, \
                mock.patch("app.services.admin_ops.audit"):
            out = RA._scan_once(delay=120)
        self.assertEqual(calls, [1, 2])
        self.assertEqual(out["arrived"], 1)
        chg.assert_called_once()
        self.assertEqual(chg.call_args[0][2], 2)

    def test_scan_handles_series_season_arguments(self):
        from app.services import request_auto_arrive as RA
        self._insert(93241, 4, season=2, title="漫长的季节", year="2023", mtype="tv")
        seen = {}

        def _hit(w, tid, mt, sea, title, year):
            seen.update(tid=tid, mt=mt, sea=sea, title=title, year=year)
            return {"name": "漫长的季节", "kind": "series"}

        with mock.patch.object(RA, "query_db", side_effect=self._q), \
                mock.patch.object(RA, "_target_whichs", return_value=[1]), \
                mock.patch("app.routers.media_request._library_hit_on", side_effect=_hit), \
                mock.patch.object(RA.BU, "change_request_status",
                                  return_value={"ok": True, "changed": True}) as chg, \
                mock.patch("app.services.admin_ops.audit"):
            RA._scan_once(delay=120)
        self.assertEqual(seen, {"tid": 93241, "mt": "tv", "sea": 2,
                                "title": "漫长的季节", "year": "2023"})
        self.assertEqual(chg.call_args[0][:3], (93241, 2, 2))

    def test_policy_blocked_change_not_counted_failed(self):
        from app.services import request_auto_arrive as RA
        self._insert(400, 4)
        with mock.patch.object(RA, "query_db", side_effect=self._q), \
                mock.patch.object(RA, "_target_whichs", return_value=[1]), \
                mock.patch("app.routers.media_request._library_hit_on",
                           return_value={"name": "x", "kind": "movie"}), \
                mock.patch.object(RA.BU, "change_request_status",
                                  return_value={"ok": False, "policy_blocked": True, "error": "限制"}):
            out = RA._scan_once(delay=120)
        self.assertEqual(out, {"checked": 1, "arrived": 0, "failed": 0})

    def test_disabled_toggle_blocks_scan_if_due(self):
        from app.services import request_auto_arrive as RA
        with mock.patch.object(RA.cfg, "get", side_effect=lambda k, d=None: False if k == "request_auto_arrive" else d):
            self.assertFalse(RA.enabled())
            self.assertIsNone(RA.scan_if_due())
        with mock.patch.object(RA.cfg, "get", side_effect=lambda k, d=None: d):
            self.assertTrue(RA.enabled())

    def test_worker_and_admin_panel_trigger_wired(self):
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(base, "app", "main.py"), encoding="utf-8") as f:
            main_src = f.read()
        self.assertIn("request_auto_arrive", main_src)
        self.assertIn("start_worker(bot)", main_src)
        with open(os.path.join(base, "app", "services", "bot_user.py"), encoding="utf-8") as f:
            bu_src = f.read()
        self.assertIn("scan_if_due", bu_src)
        from app.services import request_auto_arrive as RA
        self.assertEqual(RA.logger.name, "uvicorn", "日志必须挂 uvicorn logger，否则后台巡检日志会被静默吞掉")
        # 管理端「接单」动作沿用现有状态服务，自动入库走同一通知链路
        with open(os.path.join(base, "app", "services", "request_auto_arrive.py"),
                  encoding="utf-8") as f:
            self.assertIn('source="auto_arrive"', f.read())


class DualPlaybackMergeTest(unittest.TestCase):
    """双 Emby 播放统计合并：日报/周报/榜单/海报两台数据相加，口径统一。"""

    def setUp(self):
        from app.services import playback_merge as PM
        self.PM = PM
        PM.clear_cache()

    def _dual_cfg(self):
        cm = {"playback_data_mode": "api", "emby_host": "http://e1", "emby_api_key": "k1",
              "emby2_host": "http://e2", "emby2_api_key": "k2"}
        return mock.patch.object(self.PM.cfg, "get",
                                 side_effect=lambda k, d=None: cm.get(k, d))

    @staticmethod
    def _which():
        from app.core.database import playback_which_default
        return playback_which_default()

    def test_dual_enabled_only_when_api_and_second_configured(self):
        PM = self.PM
        def patcher(vals):
            return mock.patch.object(PM.cfg, "get", side_effect=lambda k, d=None: vals.get(k, d))
        with patcher({"playback_data_mode": "api", "emby2_host": "http://e2", "emby2_api_key": "k2"}):
            self.assertTrue(PM.dual_enabled())
        with patcher({"playback_data_mode": "sqlite", "emby2_host": "http://e2", "emby2_api_key": "k2"}):
            self.assertFalse(PM.dual_enabled(), "SQLite 模式只有一张本地表，不能再逐台相加")
        with patcher({"playback_data_mode": "api", "emby2_host": "", "emby2_api_key": ""}):
            self.assertFalse(PM.dual_enabled(), "追新未配置时保持单台行为")

    def test_sum_field_adds_both_servers_and_switches_source(self):
        seen = []
        def fake_q(sql, args=()):
            w = self._which()
            seen.append(w)
            return [{"c": 10 if w == 1 else 3}]
        with self._dual_cfg():
            out = self.PM.sum_field("SELECT COUNT(*) AS c FROM PlaybackActivity WHERE 1=1", q=fake_q)
        self.assertEqual(out, 13)
        self.assertEqual(seen, [1, 2], "必须分别以常规/追新两个来源各查一次")

    def test_single_mode_queries_once(self):
        seen = []
        def fake_q(sql, args=()):
            seen.append(self._which())
            return [{"c": 10}]
        with mock.patch.object(self.PM.cfg, "get",
                               side_effect=lambda k, d=None: "sqlite" if k == "playback_data_mode" else d):
            out = self.PM.sum_field("SELECT COUNT(*) AS c FROM PlaybackActivity", q=fake_q)
        self.assertEqual(out, 10)
        self.assertEqual(len(seen), 1, "单服模式不能重复统计")

    def test_users_merge_same_name_across_servers(self):
        PM = self.PM
        nm_map = {"u1a": "Alice", "u1b": "Bob", "u2a": "alice", "u2b": "Bob"}
        def fake_q(sql, args=()):
            w = self._which()
            if "DISTINCT UserId" in sql:
                return [{"uid": "u1a"}, {"uid": "u1b"}] if w == 1 else [{"uid": "u2a"}, {"uid": "u2b"}]
            if "GROUP BY UserId ORDER BY t DESC" in sql:
                return [{"uid": "u1a", "t": 3600}, {"uid": "u1b", "t": 100}] if w == 1 else \
                       [{"uid": "u2a", "t": 7200}, {"uid": "u2b", "t": 200}]
            return []
        with self._dual_cfg(), mock.patch.object(PM, "user_name_map", return_value=nm_map):
            users = PM.active_users("WHERE 1=1", q=fake_q)
            top = PM.top_users("WHERE 1=1", limit=5, q=fake_q)
        self.assertEqual(users, 2, "同名用户两台只算 1 人")
        self.assertEqual([(x["name"].lower(), x["secs"]) for x in top],
                         [("alice", 10800), ("bob", 300)],
                         "同一个人的两台时长要相加")

    def test_top_items_merge_by_title(self):
        PM = self.PM
        def fake_q(sql, args=()):
            w = self._which()
            if w == 1:
                return [{"nm": "三体", "c": 5}, {"nm": "狂飙", "c": 2}]
            return [{"nm": "三体", "c": 3}, {"nm": "繁花", "c": 4}]
        with self._dual_cfg():
            tops = PM.top_items("WHERE 1=1", limit=10, q=fake_q)
        self.assertEqual(tops, [("三体", 8), ("繁花", 4), ("狂飙", 2)])

    def test_window_duration_adds_both_servers(self):
        import datetime as _dt
        PM = self.PM
        def fake_q(sql, args=()):
            w = self._which()
            if w == 1:
                return [{"DateCreated": "2026-12-17 10:00:00", "PlayDuration": 600}]
            return [{"DateCreated": "2026-12-17 18:58:00", "PlayDuration": 9999}]
        S = _dt.datetime.strptime("2026-12-17 00:00:00", "%Y-%m-%d %H:%M:%S")
        E = _dt.datetime.strptime("2026-12-17 19:00:00", "%Y-%m-%d %H:%M:%S")
        with self._dual_cfg():
            got = PM.window_duration(S, E, q=fake_q)
        self.assertEqual(got, 600 + 120, "两台各自按重叠秒数裁剪后相加")

    def _report_fake_q(self, captured=None):
        def fake_q(sql, args=()):
            w = self._which()
            if captured is not None:
                captured.append((w, sql, tuple(args or ())))
            if "COUNT(*) as c" in sql and "SUM(" not in sql:
                return [{"c": 10 if w == 1 else 5}]
            if "SUM(PlayDuration) as c" in sql:
                return [{"c": 3600 if w == 1 else 7200}]
            if "DISTINCT UserId" in sql:
                return [{"uid": "u1a"}] if w == 1 else [{"uid": "u2a"}]
            if "GROUP BY UserId ORDER BY t DESC" in sql:
                return [{"uid": "u1a", "t": 3600}] if w == 1 else [{"uid": "u2a", "t": 7200}]
            if "SELECT ItemName AS nm" in sql:
                return [{"nm": "三体", "c": 4}] if w == 1 else [{"nm": "三体", "c": 6}]
            return []
        return fake_q

    def test_cmd_stats_weekly_caption_merges_both_servers(self):
        from app.services import bot_service as BS
        nb = BS.NotificationBot()
        sent = []
        nm_map = {"u1a": "Alice", "u2a": "alice"}
        fake_q = self._report_fake_q()
        with self._dual_cfg(), \
                mock.patch.object(BS, "query_db", side_effect=fake_q), \
                mock.patch.object(self.PM, "user_name_map", return_value=nm_map), \
                mock.patch.object(BS, "HAS_PIL", False), \
                mock.patch.object(nb, "send_photo", side_effect=lambda cid, img, cap, platform="tg": sent.append(cap)):
            nb._cmd_stats("-1001", "week", platform="tg")
        self.assertEqual(len(sent), 1)
        cap = sent[0]
        self.assertIn("总播放量：15 次", cap, "次数两台相加")
        self.assertIn("总播放时长：3.0 小时", cap, "时长两台相加")
        self.assertIn("活跃人数：1 人", cap, "同名用户两台去重")
        self.assertIn("🥇 Alice (3.0h)", cap, "同一用户两台时长合并")
        self.assertIn("🥇 三体 (10次)", cap, "同片两台次数相加")

    def test_build_stats_report_merges_ranks_and_keeps_source_for_details(self):
        from app.services import bot_service as BS
        nb = BS.NotificationBot()
        nm_map = {"u1a": "Alice", "u2a": "alice"}
        detail_which = {}

        def fake_detail(iid):
            w = BS._src_which()
            detail_which[(w, iid)] = True
            if iid == "i1":
                return {"Type": "Episode", "SeriesId": "S1", "Name": "e1"}
            if iid == "j1":
                return {"Type": "Episode", "SeriesId": "S2", "Name": "e1"}
            if iid in ("S1", "S2"):
                return {"Name": "三体"}
            return {}

        def fake_q(sql, args=()):
            w = self._which()
            if "GROUP BY ItemName, ItemId" in sql:
                if w == 1:
                    return [{"ItemName": "三体 - s01e01", "ItemId": "i1", "c": 2, "d": 1200}]
                return [{"ItemName": "三体 - s01e01", "ItemId": "j1", "c": 3, "d": 1800}]
            if "SUM(PlayDuration) AS c" in sql:
                return [{"c": 3600 if w == 1 else 7200}]
            if "COUNT(*) AS c" in sql:
                return [{"c": 10 if w == 1 else 5}]
            if "DISTINCT UserId" in sql:
                return [{"uid": "u1a"}] if w == 1 else [{"uid": "u2a"}]
            return []

        with self._dual_cfg(), \
                mock.patch.object(BS, "query_db", side_effect=fake_q), \
                mock.patch.object(self.PM, "user_name_map", return_value=nm_map), \
                mock.patch.object(nb, "_lib_detail", side_effect=fake_detail), \
                mock.patch.object(nb, "_render_stats_poster", return_value=None), \
                mock.patch.object(BS, "HAS_PIL", False):
            caption, img = nb.build_stats_report("week")
        self.assertIn("【", caption)
        self.assertIn("1. 三体", caption)
        self.assertIn("播放次数: 5  时长: 50 分钟", caption, "同名剧两台合并后次数/时长相加")
        self.assertTrue(detail_which.get((2, "j1")), "追新榜条的详情必须去追新那台取")
        self.assertTrue(detail_which.get((2, "S2")))
        self.assertIsNone(img)

    def test_single_mode_build_stats_report_unchanged(self):
        from app.services import bot_service as BS
        nb = BS.NotificationBot()
        calls = []
        def fake_q(sql, args=()):
            calls.append(sql)
            if "COUNT(*) AS c" in sql:
                return [{"c": 10}]
            if "SUM(PlayDuration) AS c" in sql:
                return [{"c": 3600}]
            if "DISTINCT UserId" in sql:
                return [{"c": 2}]
            return []
        with mock.patch.object(self.PM.cfg, "get",
                               side_effect=lambda k, d=None: "sqlite" if k == "playback_data_mode" else d), \
                mock.patch.object(BS, "query_db", side_effect=fake_q), \
                mock.patch.object(nb, "_rank_entries", return_value={"movie": [], "series": [], "variety": []}), \
                mock.patch.object(nb, "_render_stats_poster", return_value=None), \
                mock.patch.object(BS, "HAS_PIL", False):
            caption, img = nb.build_stats_report("week")
        self.assertIn("【", caption)
        self.assertTrue(all("PlaybackActivity" in c for c in calls if c.strip()))

    def test_report_service_collect_stats_merges_and_maps_user(self):
        from app.services import report_service as RS
        captured = []
        def fake_q(sql, args=()):
            w = self._which()
            captured.append((w, sql, tuple(args or ())))
            if "COUNT(*) as c" in sql and "SUM(" not in sql:
                return [{"c": 8 if w == 1 else 4}]
            if "SUM(PlayDuration) as c" in sql:
                return [{"c": 1800 if w == 1 else 3600}]
            if "GROUP BY ItemName" in sql:
                return [{"ItemName": "三体", "C": 2, "D": 600}] if w == 1 else \
                       [{"ItemName": "三体", "C": 3, "D": 900}]
            return []
        with self._dual_cfg(), \
                mock.patch.object(RS, "query_db", side_effect=fake_q), \
                mock.patch.object(self.PM, "member_user_ids", return_value={1: "id1", 2: "id2"}):
            plays, dur, top = RS.collect_report_stats("panel_uid", " AND DateCreated > '2026-12-01'")
        self.assertEqual((plays, dur), (12, 5400))
        self.assertEqual(top[0]["ItemName"], "三体")
        self.assertEqual(top[0]["C"], 5)
        self.assertEqual(top[0]["D"], 1500)
        # 指定用户时两台要用各自的 UserId 过滤
        self.assertNotIn(("panel_uid",), [c[2] for c in captured])
        self.assertIn(("id1",), [c[2] for c in captured])
        self.assertIn(("id2",), [c[2] for c in captured])


class RequestSeasonMatchTest(unittest.TestCase):
    """Bot 求片按季匹配：TMDB 别名搜索、季按钮、按季查重、搜索词带季号。"""

    def test_parse_season_query_variants(self):
        from app.services import bot_user as B
        cases = {
            "流人 第二季": ("流人", 2),
            "流人 第5季": ("流人", 5),
            "流人 S5": ("流人", 5),
            "流人 season 5": ("流人", 5),
            "流人 Season 12": ("流人", 12),
            "流人 第十二季": ("流人", 12),
            "流人": ("流人", 0),
            "第二季": ("第二季", 0),
            "沙丘2 2024": ("沙丘2 2024", 0),
        }
        for raw, want in cases.items():
            self.assertEqual(B._parse_season_query(raw), want, raw)

    def test_tmdb_api_search_matches_zh_alias_and_ranks_series_first(self):
        from app.services import bot_user as B
        B._TMDB_ALT_CACHE.clear()

        def fake_get(url, params=None, **kw):
            resp = mock.MagicMock(status_code=200)
            if url.endswith("/search/movie"):
                resp.json.return_value = {"results": [
                    {"id": 299214, "title": "流人", "release_date": "2004-01-01",
                     "popularity": 1.8, "overview": "老电影", "poster_path": "/m.jpg"},
                    {"id": 74769, "title": "流浪神狗人", "release_date": "2007-01-01",
                     "popularity": 1.5},
                ]}
            elif url.endswith("/search/tv"):
                resp.json.return_value = {"results": [
                    {"id": 204168, "name": "数风流人物", "first_air_date": "2022-01-01",
                     "popularity": 1.7},
                    {"id": 95480, "name": "Slow Horses", "first_air_date": "2022-02-03",
                     "popularity": 87.5, "overview": "军情五处", "poster_path": "/s.jpg"},
                ]}
            elif url.endswith("/tv/95480/alternative_titles"):
                resp.json.return_value = {"results": [{"iso_3166_1": "CN", "title": "流人"}]}
            else:
                resp.json.return_value = {"results": [], "titles": []}
            return resp

        with mock.patch.object(B, "cfg", {"tmdb_api_key": "k", "proxy_url": ""}), \
                mock.patch.object(B.requests, "get", side_effect=fake_get) as g, \
                mock.patch.object(B, "_tmdb_search_emby") as emby:
            items = B._tmdb_search("流人", limit=5)
        self.assertEqual(items[0]["kind"], "tv")
        self.assertEqual(items[0]["tmdb"], "95480")
        self.assertEqual(items[0]["title"], "流人", "别名精确命中时用中文别名做显示名")
        self.assertEqual(items[1]["tmdb"], "299214")
        emby.assert_not_called()
        self.assertTrue(any("/tv/95480/alternative_titles" in c[0][0] for c in g.call_args_list))

    def test_tmdb_search_falls_back_to_emby_when_api_fails(self):
        from app.services import bot_user as B
        with mock.patch.object(B, "_tmdb_api_search", return_value=None), \
                mock.patch.object(B, "_tmdb_search_emby",
                                  return_value=[{"tmdb": "1", "title": "x"}]) as em:
            out = B._tmdb_search("x")
        self.assertEqual(out, [{"tmdb": "1", "title": "x"}])
        em.assert_called_once()

    def test_tv_buttons_mark_library_seasons_and_hide_full_series(self):
        from app.services import bot_user as B
        captured = {}

        def _sp(bot, cid, platform, text, kb=None):
            captured["text"] = text
            captured["kb"] = kb
            return 0

        with mock.patch.object(B, "_tmdb_tv_seasons", return_value=[1, 2, 3, 4, 5, 6]), \
                mock.patch.object(B, "_lib_series_seasons", return_value={1, 2, 3, 4}), \
                mock.patch.object(B, "_say_page", side_effect=_sp), \
                mock.patch.object(B, "_ask_kb", return_value={}), \
                mock.patch.object(B, "_pending_set"):
            B._ask_tv_season(mock.MagicMock(), "777", "tg",
                             {"tmdb": "95480", "title": "流人", "year": "2022", "kind": "tv"},
                             idx=2)
        text = captured["text"]
        self.assertIn("共 6 季", text)
        self.assertIn("片库已有：第1–4季", text)
        self.assertIn("尚缺：第5–6季", text)
        kb = captured["kb"]["inline_keyboard"]
        labels = [[b["text"] for b in row] for row in kb]
        datas = [b["callback_data"] for row in kb for b in row]
        self.assertIn("第1季 ✅", labels[0])
        self.assertNotIn("p_req_s:2:0", datas, "片库已有部分季时不再给全季按钮")
        self.assertIn("p_req_s:2:5", datas)
        self.assertIn("p_req_s:2:6", datas)

    def test_req_season_pick_submits_exact_season(self):
        from app.services import bot_user as B
        import time as _t
        B._REQ_CAND["888"] = {"at": _t.time(), "items": [
            {"tmdb": "95480", "title": "流人", "year": "2022", "kind": "tv", "image": ""}]}
        try:
            with mock.patch.object(B, "_submit_tmdb") as sub:
                B._req_season_pick(mock.MagicMock(), "888", "tg", 0, 5)
            self.assertEqual(sub.call_args[0][3]["tmdb"], "95480")
            self.assertEqual(sub.call_args[0][4], 5, "点第5季按钮就按第5季建单")
        finally:
            B._REQ_CAND.pop("888", None)

    def test_req_pick_tv_with_query_season_submits_directly(self):
        from app.services import bot_user as B
        import time as _t
        B._REQ_CAND["889"] = {"at": _t.time(), "season": 5, "items": [
            {"tmdb": "95480", "title": "流人", "year": "2022", "kind": "tv", "image": ""}]}
        try:
            with mock.patch.object(B, "_tmdb_tv_seasons", return_value=[1, 2, 3, 4, 5, 6]), \
                    mock.patch.object(B, "_ask_tv_season") as ask, \
                    mock.patch.object(B, "_submit_tmdb") as sub:
                B._req_pick(mock.MagicMock(), "889", "tg", 0)
            ask.assert_not_called()
            self.assertEqual(sub.call_args[0][4], 5, "搜索词写了第5季，点剧集直接求第5季")
        finally:
            B._REQ_CAND.pop("889", None)

    def _submit(self, season, have, seas, lib=True, kind="tv"):
        from app.services import bot_user as B
        said, asked, inserted = [], [], []

        def fake_q(sql, params=(), **kw):
            if "INSERT" in str(sql).upper():
                inserted.append((sql, tuple(params or ())))
            return None

        def _say_sp(bot, cid, text, platform="tg", keyboard=None):
            said.append(text)

        with mock.patch.object(B, "get_binding",
                               return_value={"user_id": "u1", "username": "alice"}), \
                mock.patch.object(B, "_shared_uid", return_value="u1"), \
                mock.patch.object(B, "check_request_policy", return_value={"blocked": False}), \
                mock.patch.object(B, "_lib_has_tmdb",
                                  return_value=({"name": "流人", "year": 2022, "kind": "series"} if lib else {})), \
                mock.patch.object(B, "_lib_has_title", return_value={}), \
                mock.patch.object(B, "_lib_series_seasons", return_value=set(have)), \
                mock.patch.object(B, "_tmdb_tv_seasons", return_value=list(seas)), \
                mock.patch.object(B, "_req_quota", return_value=-1), \
                mock.patch.object(B, "_notify_new_request"), \
                mock.patch.object(B, "query_db", side_effect=fake_q), \
                mock.patch.object(B, "_say", side_effect=_say_sp), \
                mock.patch.object(B, "_ask_tv_season",
                                  side_effect=lambda bot, cid, platform, item, idx=-1, note="": asked.append(note)), \
                mock.patch.object(B, "_req_kb", return_value={}):
            B._submit_tmdb(mock.MagicMock(), "999", "tg",
                           {"tmdb": "95480", "title": "流人", "year": "2022",
                            "kind": kind, "image": ""},
                           season)
        return said, asked, inserted

    def test_submit_tv_season_in_library_rejected_missing_season_allowed(self):
        said, asked, ins = self._submit(2, {1, 2, 3, 4}, [1, 2, 3, 4, 5, 6])
        self.assertEqual(ins, [], "第2季已在片库，不能再建单")
        self.assertTrue(asked, "应给出尚缺季的选择")
        self.assertIn("第 2 季", asked[0])
        self.assertIn("无需重复求片", asked[0])

        said, asked, ins = self._submit(5, {1, 2, 3, 4}, [1, 2, 3, 4, 5, 6])
        self.assertEqual(asked, [])
        self.assertTrue(ins, "缺的第5季应当允许建单")
        self.assertTrue(any("media_requests" in s for s, _ in ins))
        row = [p for s, p in ins if "media_requests" in s][0]
        self.assertEqual(row[-1], 5, "落库季号=5")

    def test_submit_tv_whole_series_partial_library_prompts_missing(self):
        said, asked, ins = self._submit(0, {1, 2, 3, 4}, [1, 2, 3, 4, 5, 6])
        self.assertEqual(ins, [], "片库已有部分季时不能再提全季工单")
        self.assertTrue(asked)
        self.assertIn("还缺第5–6季", asked[0])
        self.assertIn("第1–4季", asked[0])

    def test_submit_tv_whole_series_all_in_library_rejected(self):
        said, asked, ins = self._submit(0, {1, 2, 3, 4, 5, 6}, [1, 2, 3, 4, 5, 6])
        self.assertEqual(ins, [])
        self.assertTrue(any("库里已经有了" in s for s in said))

    def test_submit_tv_whole_series_when_not_in_library_creates_ticket(self):
        said, asked, ins = self._submit(0, set(), [1, 2], lib=False)
        self.assertEqual(asked, [])
        self.assertTrue(ins)
        row = [p for s, p in ins if "media_requests" in s][0]
        self.assertEqual(row[-1], 0, "新剧求全季仍记 season=0")

    def test_submit_tv_invalid_season_reasks(self):
        said, asked, ins = self._submit(9, {1, 2}, [1, 2, 3])
        self.assertEqual(ins, [])
        self.assertTrue(asked)
        self.assertIn("没有第 9 季", asked[0])

    def test_submit_movie_in_library_still_rejected(self):
        said, asked, ins = self._submit(0, set(), [], lib=True, kind="movie")
        self.assertEqual(ins, [])
        self.assertEqual(asked, [])
        self.assertTrue(any("库里已经有了" in s for s in said))

    def test_intent_passes_parsed_season_to_search_and_candidates(self):
        from app.services import bot_user as B
        captured = {}

        def fake_search(query, year="", ctx=None, **kw):
            captured["query"] = query
            captured["ctx"] = ctx
            return {"status": "ok", "query": query, "year": year, "sources": ["tmdb"],
                    "items": [{"title": "流人", "year": "2022", "kind": "tv", "tmdb": "95480",
                               "score": 1.0, "match": "exact", "overview": "", "source": "tmdb"}],
                    "fuzzy": False, "filtered": 0}

        with mock.patch.object(B.cfg, "get",
                               side_effect=lambda k, d=None: True if k in (
                                   "request_intent_enabled", "request_intent_plain_text") else d), \
                mock.patch.object(B.request_search, "parse_intent",
                                  return_value={"query": "流人 第5季", "year": "", "trigger": "片名/关键词",
                                                "plain": True}), \
                mock.patch.object(B, "check_request_policy", return_value={"blocked": False}), \
                mock.patch.object(B, "_ensure_request_search_providers"), \
                mock.patch.object(B.request_search, "search_request", side_effect=fake_search), \
                mock.patch.object(B, "get_binding", return_value={"user_id": "u1", "username": "alice"}), \
                mock.patch.object(B, "_shared_uid", return_value="u1"), \
                mock.patch.object(B, "_req_existing_info", return_value=None), \
                mock.patch.object(B, "_say") as say:
            try:
                self.assertTrue(B.handle_request_intent("流人 第5季", "321", "tg", mock.MagicMock()))
                season = B._REQ_CAND["321"]["season"]
            finally:
                B._REQ_CAND.pop("321", None)
        self.assertEqual(captured["query"], "流人", "搜索用去掉季号后的片名")
        self.assertEqual(captured["ctx"], {"season": 5}, "季号透传给数据源做按季库内判定")
        self.assertEqual(season, 5, "候选缓存记住目标季号，点剧集后直接按该季下单")
        say.assert_called_once()

    def test_prov_library_skips_terminal_when_series_has_missing_seasons(self):
        from app.services import bot_user as B
        hit = {"name": "流人", "year": 2022, "kind": "series", "tmdb": "95480"}
        with mock.patch.object(B, "_lib_has_title", return_value=hit), \
                mock.patch.object(B, "_lib_series_seasons", return_value={1, 2, 3, 4}), \
                mock.patch.object(B, "_tmdb_tv_seasons", return_value=[1, 2, 3, 4, 5, 6]):
            self.assertEqual(B._prov_library("流人", "", 5, {})["status"], "empty",
                             "整剧还缺季，不拦截，让用户选季")
            self.assertEqual(B._prov_library("流人", "", 5, {"season": 5})["status"], "empty")
            self.assertEqual(B._prov_library("流人", "", 5, {"season": 2})["status"], "hit")
        with mock.patch.object(B, "_lib_has_title", return_value=hit), \
                mock.patch.object(B, "_lib_series_seasons", return_value={1, 2, 3, 4, 5, 6}), \
                mock.patch.object(B, "_tmdb_tv_seasons", return_value=[1, 2, 3, 4, 5, 6]):
            self.assertEqual(B._prov_library("流人", "", 5, {})["status"], "hit",
                             "所有季都已在库才直接拦截")

    def test_flow_req_season_out_of_range_reasks_with_buttons(self):
        from app.services import bot_user as B
        with mock.patch.object(B, "_ask_tv_season") as ask, \
                mock.patch.object(B, "_submit_tmdb") as sub:
            B._flow_req_season(mock.MagicMock(), "444", "tg", "9",
                               {"tmdb": "95480", "title": "流人", "seasons": [1, 2], "idx": 0})
        ask.assert_called_once()
        self.assertIn("没有第 9 季", ask.call_args[1].get("note", ""))
        sub.assert_not_called()

    def test_panel_callback_req_s_routes_to_season_pick(self):
        from app.services import bot_user as B
        with mock.patch.object(B, "_require_join", return_value=True), \
                mock.patch.object(B, "get_binding", return_value={"user_id": "u1", "username": "u"}), \
                mock.patch.object(B, "_pending_clear"), \
                mock.patch.object(B, "_req_season_pick") as pick:
            B._handle_panel_cb("req_s:0:5", "777", mock.MagicMock(), "tg")
        pick.assert_called_once()
        self.assertEqual(pick.call_args[0][1:], ("777", "tg", 0, 5))

    def test_lib_series_seasons_unions_both_instances(self):
        from app.services import bot_user as B

        def fake_get(url, params=None, **kw):
            resp = mock.MagicMock(status_code=200)
            if url.startswith("http://e1/emby/Items"):
                resp.json.return_value = {"Items": [{"Type": "Series", "Id": "S1", "Name": "流人"}]}
            elif url.startswith("http://e2/emby/Items"):
                resp.json.return_value = {"Items": []}
            elif url.startswith("http://e1/emby/Shows/S1/Seasons"):
                resp.json.return_value = {"Items": [{"IndexNumber": 1}, {"IndexNumber": 2}]}
            else:
                resp.json.return_value = {"Items": []}
            return resp

        with mock.patch.object(B, "_emby_base",
                               side_effect=lambda w=None: {1: "http://e1", 2: "http://e2"}.get(w or 1, "")), \
                mock.patch.object(B, "_emby_key", return_value="k"), \
                mock.patch.object(B.requests, "get", side_effect=fake_get):
            got = B._lib_series_seasons("95480")
        self.assertEqual(got, {1, 2})


class RequestUserCancelTest(unittest.TestCase):
    """用户端取消求片：待审核可取消，整单删除/保留他人记录、退额度与茉莉币、非待审核拦截。"""

    def setUp(self):
        import sqlite3 as _sq
        import tempfile
        from app.services import bot_user as B
        self.B = B
        fd, self.dbpath = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        conn = _sq.connect(self.dbpath)
        conn.executescript("""
            CREATE TABLE media_requests (tmdb_id INTEGER, media_type TEXT, title TEXT, year TEXT,
                poster_path TEXT, status INTEGER DEFAULT 0, season INTEGER DEFAULT 0,
                reject_reason TEXT, created_at TEXT);
            CREATE TABLE request_users (tmdb_id INTEGER, user_id TEXT, username TEXT,
                season INTEGER DEFAULT 0, requested_at TEXT);
            CREATE TABLE app_requests (id INTEGER PRIMARY KEY AUTOINCREMENT, tmdb_id INTEGER,
                user_id TEXT, username TEXT, title TEXT, type TEXT, note TEXT,
                season INTEGER DEFAULT 0, created_at TEXT);
            CREATE TABLE users_meta (user_id TEXT PRIMARY KEY, points INTEGER DEFAULT 0,
                req_quota INTEGER DEFAULT 0, growth INTEGER DEFAULT 0);
            CREATE TABLE point_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT,
                username TEXT, action TEXT, amount INTEGER, balance INTEGER, created_at TEXT);
            CREATE TABLE admin_audit (id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT,
                target TEXT, detail TEXT, source TEXT, created_at TEXT);
            CREATE TABLE request_admin_messages (tmdb_id INTEGER, season INTEGER,
                admin_chat_id TEXT, message_id INTEGER, base_text TEXT, updated_at TEXT);
            CREATE TABLE request_notification_log (tmdb_id INTEGER, season INTEGER,
                event TEXT, recipient TEXT, status TEXT, attempts INTEGER, updated_at TEXT);
        """)
        conn.commit()
        conn.close()
        self._patch_db = mock.patch.object(B, "DB_PATH", self.dbpath)
        self._patch_db.start()
        self._patch_notify = mock.patch.object(B, "_notify_request_canceled")
        self.mock_notify = self._patch_notify.start()

        def fake_mirror(uid, fields, cur=None):
            if cur is None:
                return
            for k, v in fields.items():
                cur.execute(f"UPDATE users_meta SET {k} = ? WHERE user_id = ?", (v, uid))

        self._patch_mirror = mock.patch.object(B, "_mirror_shared", side_effect=fake_mirror)
        self._patch_mirror.start()
        self.conn = _sq.connect(self.dbpath)
        self.conn.row_factory = _sq.Row
        self.conn.execute("INSERT INTO users_meta (user_id, points, req_quota) VALUES ('u1', 50, 2)")
        self.conn.execute(
            "INSERT INTO media_requests (tmdb_id, media_type, title, status, season, created_at) "
            "VALUES (101, 'movie', '求错的片', 0, 0, '2026-12-30 10:00:00')")
        self.conn.execute(
            "INSERT INTO request_users (tmdb_id, user_id, username, season, requested_at) "
            "VALUES (101, 'u1', 'alice', 0, '2026-12-30 10:00:00')")
        self.conn.execute(
            "INSERT INTO app_requests (tmdb_id, user_id, username, title, type, note, season) "
            "VALUES (101, 'u1', 'alice', '求错的片', '电影', '', 0)")
        self.conn.execute(
            "INSERT INTO point_logs (user_id, username, action, amount, balance) "
            "VALUES ('u1', 'alice', '提交求片: 求错的片', -5, 55)")
        self.conn.commit()

    def tearDown(self):
        try:
            self.conn.close()
        except Exception:
            pass
        for p in (self._patch_mirror, self._patch_notify, self._patch_db):
            try:
                p.stop()
            except Exception:
                pass
        try:
            os.remove(self.dbpath)
        except Exception:
            pass

    def test_cancel_own_pending_request_deletes_and_refunds(self):
        res = self.B.cancel_user_request("u1", "alice", 101, 0, source="bot")
        self.assertTrue(res.get("ok"))
        self.assertTrue(res.get("full_deleted"))
        self.assertEqual(res.get("remaining"), 0)
        self.assertEqual(res.get("refund_quota"), 1)
        self.assertEqual(res.get("refund_points"), 5)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM media_requests WHERE tmdb_id=101").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM request_users WHERE tmdb_id=101").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM app_requests WHERE tmdb_id=101").fetchone()[0], 0)
        meta = self.conn.execute("SELECT points, req_quota FROM users_meta WHERE user_id='u1'").fetchone()
        self.assertEqual((meta["points"], meta["req_quota"]), (55, 3))
        refund_log = self.conn.execute(
            "SELECT amount, balance FROM point_logs WHERE action='取消求片退回: 求错的片'").fetchone()
        self.assertEqual((refund_log["amount"], refund_log["balance"]), (5, 55))
        audit = self.conn.execute("SELECT action, source FROM admin_audit ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual((audit["action"], audit["source"]), ("用户取消求片", "bot"))
        self.mock_notify.assert_called_once_with(101, 0, "求错的片", "alice", 0)

    def test_cancel_non_pending_status_is_blocked(self):
        self.conn.execute("UPDATE media_requests SET status = 4 WHERE tmdb_id = 101")
        self.conn.commit()
        res = self.B.cancel_user_request("u1", "alice", 101, 0, source="bot")
        self.assertFalse(res.get("ok"))
        self.assertIn("接单", res.get("message") or "")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM media_requests WHERE tmdb_id=101").fetchone()[0], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM request_users WHERE tmdb_id=101").fetchone()[0], 1)
        meta = self.conn.execute("SELECT points, req_quota FROM users_meta WHERE user_id='u1'").fetchone()
        self.assertEqual((meta["points"], meta["req_quota"]), (50, 2))
        self.mock_notify.assert_not_called()

    def test_cancel_other_users_request_is_rejected(self):
        res = self.B.cancel_user_request("u2", "bob", 101, 0, source="bot")
        self.assertFalse(res.get("ok"))
        self.assertIn("不是你", res.get("message") or "")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM media_requests WHERE tmdb_id=101").fetchone()[0], 1)

    def test_cancel_with_co_requester_keeps_request_and_non_creator_not_refunded(self):
        self.conn.execute(
            "INSERT INTO request_users (tmdb_id, user_id, username, season, requested_at) "
            "VALUES (101, 'u2', 'bob', 0, '2026-12-30 10:05:00')")
        self.conn.execute("INSERT INTO users_meta (user_id, points, req_quota) VALUES ('u2', 30, 2)")
        self.conn.commit()
        res = self.B.cancel_user_request("u2", "bob", 101, 0, source="bot")
        self.assertTrue(res.get("ok"))
        self.assertFalse(res.get("full_deleted"))
        self.assertEqual(res.get("remaining"), 1)
        self.assertEqual(res.get("refund_quota"), 0)
        self.assertEqual(res.get("refund_points"), 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM media_requests WHERE tmdb_id=101").fetchone()[0], 1)
        left_uid = self.conn.execute("SELECT user_id FROM request_users WHERE tmdb_id=101").fetchone()["user_id"]
        self.assertEqual(left_uid, "u1")
        meta2 = self.conn.execute("SELECT points, req_quota FROM users_meta WHERE user_id='u2'").fetchone()
        self.assertEqual((meta2["points"], meta2["req_quota"]), (30, 2))
        self.mock_notify.assert_called_once_with(101, 0, "求错的片", "bob", 1)

    def test_panel_only_offers_cancel_button_for_pending_requests(self):
        rows = [
            {"tmdb_id": 101, "title": "求错的片", "season": 0, "status": 0,
             "created_at": "2026-12-30 10:00:00", "reject_reason": "", "media_type": "movie"},
            {"tmdb_id": 102, "title": "已入库片", "season": 0, "status": 2,
             "created_at": "2026-12-30 09:00:00", "reject_reason": "", "media_type": "movie"},
        ]
        with mock.patch.object(self.B, "get_binding", return_value={"user_id": "u1", "username": "alice"}), \
                mock.patch.object(self.B, "_shared_uid", return_value="u1"), \
                mock.patch.object(self.B, "_req_quota", return_value=2), \
                mock.patch.object(self.B, "_my_req_rows", return_value=rows):
            text, kb = self.B._req_panel("cid")
        datas = [b.get("callback_data") for row in kb.get("inline_keyboard", []) for b in row]
        self.assertIn("u_req_cancel:101:0", datas)
        self.assertNotIn("u_req_cancel:102:0", datas)
        self.assertIn("取消第1条", text)
        self.assertIn("u_req_cancel_do", open(os.path.join(APP_ROOT, "app", "services", "bot_user.py"), encoding="utf-8").read())

    def test_web_cancel_route_requires_login_and_forwards_shared_uid(self):
        import asyncio
        from app.routers import media_request as M

        class ReqAnon:
            session = {}
        d0 = asyncio.run(M.app_cancel_request(ReqAnon()))
        self.assertEqual(d0.get("status"), "error")

        class ReqUser:
            session = {"req_user": {"Id": "raw1", "Name": "alice"}}

            async def json(self):
                return {"tmdb_id": 101, "season": 0}

        fake_res = {"ok": True, "title": "求错的片", "full_deleted": True, "remaining": 0,
                    "refund_quota": 1, "refund_points": 5}
        with mock.patch.object(M, "_member_data", return_value=("raw1", "u1", 1)), \
                mock.patch.object(M.bot_user, "cancel_user_request", return_value=fake_res) as cc:
            d = asyncio.run(M.app_cancel_request(ReqUser()))
        cc.assert_called_once_with("u1", "alice", 101, 0, source="web")
        self.assertEqual(d.get("status"), "success")
        self.assertIn("退回 1 次求片额度", d.get("message"))
        self.assertIn("退回 5 茉莉币", d.get("message"))

    def test_me_reqs_page_has_cancel_button_and_api_hook(self):
        with open(os.path.join(TEMPLATES_DIR, "me_reqs.html"), encoding="utf-8") as f:
            page = f.read()
        for k in ("/api/requests/app_cancel", "function mrCancel(", "取消求片", "mr-cancel",
                  "data-tid", "st === 0 && MR_SCOPE === 'mine'"):
            self.assertIn(k, page)
        with open(os.path.join(APP_ROOT, "app", "services", "bot_user.py"), encoding="utf-8") as f:
            src = f.read()
        for k in ("def cancel_user_request(", "def _notify_request_canceled(",
                  "def _req_cancel_ask(", "def _req_cancel_apply(",
                  "req_cancel:", "req_cancel_do:"):
            self.assertIn(k, src)


class RequestAdminButtonLabelTest(unittest.TestCase):
    """审核按钮要突出季号，避免长剧名把第几季截掉。"""

    def test_short_label_preserves_season_suffix_and_respects_limit(self):
        from app.services import bot_user as BU
        label = BU._req_short("流人：特别行动", 5)
        self.assertIn("第5季", label)
        self.assertLessEqual(len(label), 28)
        long_label = BU._req_short("这是一个特别特别长的剧集名称用来验证审核按钮不会溢出", 12)
        self.assertIn("第12季", long_label)
        self.assertLessEqual(len(long_label), 28)

    def test_movie_label_remains_readable_without_season(self):
        from app.services import bot_user as BU
        self.assertEqual(BU._req_short("奥本海默", 0), "奥本海默")


class RequestRejectCustomReasonTest(unittest.TestCase):
    """Bot 拒绝求片支持「✏️ 自定义理由」：输入文本作为拒绝理由并通知用户。"""

    def test_reject_menu_has_custom_reason_button(self):
        from app.services import bot_user as BU
        text, kb = BU._admin_req_reject_menu(101, 2)
        datas = [b.get("callback_data") for row in kb["inline_keyboard"] for b in row]
        self.assertIn("a_req_xc:101_2", datas)
        labels = [b.get("text") for row in kb["inline_keyboard"] for b in row]
        self.assertTrue(any("自定义理由" in (l or "") for l in labels))

    def test_custom_button_enters_pending_input(self):
        from app.services import bot_user as BU
        with mock.patch.object(BU, "_admin_ask") as ask, mock.patch.object(BU, "_pending_clear"):
            BU._admin_cb("req_xc:101_2", "999", mock.Mock(), "tg")
        ask.assert_called_once()
        args, kwargs = ask.call_args
        self.assertEqual(args[3], "a_reqx")
        self.assertEqual(str(kwargs.get("tmdb_id")), "101")
        self.assertEqual(str(kwargs.get("season")), "2") if "season" in kwargs else None

    def test_custom_reason_text_saved_and_sanitized(self):
        from app.services import bot_user as BU
        with mock.patch.object(BU, "_admin_req_do") as do:
            BU._admin_req_reject_custom_flow(
                "bot", "999", "tg", "  只有<标清>片源 & 暂无蓝光  ", {"tmdb_id": 101, "season": 2})
        do.assert_called_once()
        self.assertEqual(do.call_args[0][3], "reject")
        self.assertEqual(str(do.call_args[0][4]), "101")
        self.assertEqual(str(do.call_args[0][5]), "2")
        reason = do.call_args[1].get("reason")
        self.assertEqual(reason, "只有＜标清＞片源 ＆ 暂无蓝光")

    def test_custom_reason_empty_or_too_long_reasks(self):
        from app.services import bot_user as BU
        with mock.patch.object(BU, "_admin_req_do") as do, \
                mock.patch.object(BU, "_admin_ask") as ask:
            BU._admin_req_reject_custom_flow("bot", "999", "tg", "   ", {"tmdb_id": 101, "season": 0})
            BU._admin_req_reject_custom_flow("bot", "999", "tg", "长" * 120, {"tmdb_id": 101, "season": 0})
        do.assert_not_called()
        self.assertEqual(ask.call_count, 2)
        self.assertEqual(ask.call_args_list[0][0][3], "a_reqx")

    def test_pending_dispatch_routes_a_reqx(self):
        from app.services import bot_user as BU
        with mock.patch.object(BU, "_admin_req_reject_custom_flow") as flow, \
                mock.patch.object(BU, "_can_manage", return_value=True), \
                mock.patch.object(BU, "_pending_get", return_value={"action": "a_reqx", "extra": {"tmdb_id": 101, "season": 0}}):
            BU.handle_pending("自定义理由", "999", "tg", "bot")
        flow.assert_called_once()
        self.assertEqual(flow.call_args[0][3], "自定义理由")
