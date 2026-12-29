import os
import asyncio
import threading
import time
import socket
import mimetypes
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.middleware.cors import CORSMiddleware
from app.core.session_middleware import SessionMiddleware
from app.routers import dedupe
from app.routers import notify_rules
from app.routers import system_tools

# 🔥 修复在这里：完整的引入语句
from app.services.risk_service import start_risk_monitor

from app.routers import insight
from app.core.config import PORT, SECRET_KEY, CONFIG_DIR, FONT_DIR
from app.core.gzip_text import TextGZipMiddleware
from app.core.page_script_scope import PageScriptScopeMiddleware
from app.core.database import init_db
from app.services.bot_service import bot
from app.routers import media_request
from app.routers import points
# 🔥 引入所有路由
from app.routers import views, auth, users, stats, bot as bot_router, system, proxy, report, webhook, insight, tasks, history, calendar, search, clients, gaps, risk,notifications
from app.routers import admin_ext
from app.routers import cards, announce, watch
from app.routers import favorites
from app.routers import library_order
from app.routers import tickets
from app.routers import analytics
from app.services.admin_ops import start_enforcer

# 初始化目录和数据库
if not os.path.exists("static"): os.makedirs("static")
if not os.path.exists("templates"): os.makedirs("templates")
if not os.path.exists(CONFIG_DIR): os.makedirs(CONFIG_DIR)
if not os.path.exists(FONT_DIR): os.makedirs(FONT_DIR)
init_db()

# ==============================================================================
# 🔥 定制化纯中文启动面板 (一口气输出完毕防插队)
# ==============================================================================
def _warm_history_loop():
    """后台定时预热播放历史默认视图（远端插件 COUNT + 首窗明细 1.4~1.8s）。

    启动后先等 12s（让 /Users 预热先跑完），之后每 120s 续一次（窗口 TTL 180s），
    管理员打开播放历史时首屏直接命中窗口缓存，翻页由既有预取接力。
    """
    time.sleep(12)
    while True:
        try:
            from app.routers import history as _h
            _h.warm_first_window()
        except Exception:
            pass
        time.sleep(120)


def _prewarm_users():
    """启动后台预热：用户缓存、报表、求片与运维页面常用数据。"""
    try:
        from app.core.users_cache import get_users, start_warmer
        start_warmer()   # 后台每 40s 刷新一次 /Users，缓存始终新鲜，Bot 不再同步等 Emby
        get_users()
    except Exception:
        pass
    try:
        from app.core.users_cache import start_warmer as _sw2
        _sw2()
    except Exception:
        pass
    try:
        # 仪表盘首屏聚合（/api/stats/home）：排在最前面先算一遍进缓存，
        # 后面那串预热（海报/报表/设备）慢的时候也不会把首屏拖成冷启动
        from app.services import home_summary as _hs
        _hs.build(1, 7)
        try:
            from app.core import emby_multi as _em2
            if _em2.emby2_configured():
                _hs.build(2, 7)
        except Exception:
            pass
    except Exception:
        pass
    try:
        from app.routers import analytics as _an
        class _WarmReq:
            pass
        wr = _WarmReq()
        wr.session = {"user": {"is_admin": True}, "req_user": {"Id": "", "Name": ""}}
        _an.api_top_content(range="7d")
        try:
            rank = _an.api_user_rank(wr, range="7d", limit=50)
            ulist = ((rank or {}).get("data") or {}).get("users") or []
            if ulist and ulist[0].get("id"):
                _an.api_user_report(wr, str(ulist[0].get("id")), range="30d")
        except Exception:
            pass
    except Exception:
        pass
    try:
        from app.routers import stats as _stats
        class _WarmReq2:
            pass
        wr2 = _WarmReq2()
        wr2.session = {"user": {"is_admin": True}, "req_user": {"Id": "", "Name": ""}}
        _stats.api_dashboard()
        _stats.api_poster_data()
        _stats.api_badges()
        _stats.api_recent_activity()
        _stats.api_user_details()
        _stats.api_latest_media(24)
        _stats.api_top_movies(wr2, user_id="all", category="all", sort_by="count")
    except Exception:
        pass
    try:
        from app.routers import history as _hist
        _hist.api_get_history(page=1, limit=20, user_id="", keyword="")
    except Exception:
        pass
    try:
        from app.routers import views as _views
        _views.prewarm_server_id()
    except Exception:
        pass
    try:
        from app.services import bot_user as _bu
        _bu._emby_devices_items()
        _bu._route_speed_cached(_bu._emby_routes())
        _bu._status_snapshot()
        from app.services import admin_ops as _aops
        _aops.playing_sessions()
        # 客户端管控页的 /Devices（实测冷拉 10s）与分布 SQL 也提前预热，首访不用等
        from app.routers import clients as _cl
        _cl._fetch_devices()
        _cl._load_dist()
    except Exception:
        pass
    try:
        time.sleep(5)
        from app.routers import insight as _ins
        _ins.prewarm_quality()
    except Exception:
        pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 部分机房系统 DNS 污染 TMDB 域名，出网前先装 DoH 解析补丁（幂等）
    try:
        from app.services import doh_dns as _doh
        _doh.install()
    except Exception as e:
        print(f"[DoH] 解析补丁安装失败: {e}")
    # 多 Emby 个人数据分离：历史追新行补齐初始到期 / VIP / 并发（幂等）
    try:
        from app.core import personal as _pm
        _pm.backfill_membership()
    except Exception as e:
        print(f"[个人数据] 权益回填失败（不影响启动）: {e}")
    bot.start()
    # 🔥 唤醒风控天眼
    start_risk_monitor()
    # ▶️ 播放并发守卫：同账号常规+追新合计限额，先校验再放行；断开 10 分钟释放
    try:
        from app.services import playback_guard as _pg
        _pg.start_monitor()
    except Exception as _e:
        print(f"[播放并发] 守卫启动失败（不影响启动）: {_e}")
    # 🔥 客户端封禁守护 + 到期自动停用
    start_enforcer()
    # 🔥 预热 /Users（1.7MB / 约 1.9s）：用户页和报表都靠它，
    # 放在启动后台跑，重启后的第一个请求就不用为这 2 秒买单。
    threading.Thread(target=_prewarm_users, daemon=True, name="users-warm").start()
    # 📜 播放历史首屏预热：默认筛选的总数 + 第一窗在后台拉好，打开历史页不用等远端 1.5s
    try:
        threading.Thread(target=_warm_history_loop, daemon=True, name="history-warm").start()
    except Exception as _e:
        print(f"[播放历史] 预热线程启动失败（不影响启动）: {_e}")
    # 🎬 登录页海报墙预热：先把海报池刷出来、再把图片批量落盘到本地
    # poster_cache，首访登录页不用等国内直连 image.tmdb.org（1.2~1.4s/张）。
    try:
        from app.routers import views as _views
        threading.Thread(target=_views._prewarm_login_wall, daemon=True, name="login-wall-warm").start()
    except Exception as _e:
        print(f"[登录海报] 预热线程启动失败（不影响启动）: {_e}")
    
    # 🔥 拿掉 sleep，把面板一口气打印完，绝对整齐！
    print("\n" + "="*55)
    print("🚀 [系统启动] EmbyPulse 双引擎初始化成功！")
    print("🤖 [消息通知] 机器人模块已就绪")
    print("👁️ [风险管控] 并发天眼已开启，时刻监控越界行为！")
    print("🛡️ [管理增强] 开户/改密/设备白名单/客户端封禁已就绪（/adminhelp）")
    print(f"🌍 [核心后台] 主面板运行在端口: {PORT}")
    print("✅ [系统状态] 物理隔离架构已启动，安全防护中！")
    print("="*55 + "\n")
    
    yield
    
    print("\n" + "="*55)
    print("🛑 [系统关闭] 正在停止 EmbyPulse 服务...")
    bot.stop()
    print("💤 [系统关闭] 所有服务已安全退出。")
    print("="*55 + "\n")
# ==============================================================================

app = FastAPI(lifespan=lifespan)

# ==============================================================================
# 单入口角色守卫：同一个网址，管理员看后台，会员只看主面板里的个人中心 / 求片
# ==============================================================================
from starlette.middleware.base import BaseHTTPMiddleware
from fastapi.responses import JSONResponse, RedirectResponse


def _path_in(path: str, prefixes) -> bool:
    """前缀匹配要按路径边界来，否则 /request 会顺带放行 /requests_admin。"""
    for p in prefixes:
        if path == p or path.startswith(p + "/"):
            return True
    return False


# 普通会员可访问路径：个人功能与非敏感只读页面；其接口仍需自行校验身份并按会话隔离数据。
_MEMBER_PATHS = (
    # Vue 3 新版界面外壳：/ui/ 下的静态资源与前端路由由 SPA 自己按角色渲染，
    # 数据仍走 /api/* 白名单，越界接口照样 403。
    "/ui",
    "/me",
    "/me/favs",
    "/me/reqs",
    "/reqs",
    "/rank",
    "/menu",
    "/tickets",
    "/api/tickets",
    "/request",
    "/requests",
    # 收藏页：个人收藏夹与媒体库检索（只按会话 uid 读写本人收藏）
    "/api/user/favorites",
    # 会员个人功能：请求频率接口只按会话里的 uid 取数。
    # 普通只读页面：页面路由无管理写操作，页面所用数据接口仍需接口层独立授权。
    "/myfreq",
    "/playreport",
    "/api/stats/user_rank",
    "/api/stats/user_report",
    "/api/stats/top_movies",
    # 频率排行 / 求片页「最近入库」与播放报表导出（接口层按会话限制本人数据）
    "/api/stats/top_content",
    "/api/stats/export.csv",
    "/api/load/myfreq",
    "/calendar",
    "/api/calendar/weekly",
    "/about",
    "/api/requests",
    "/api/proxy/user_image",
    # 求片页「最近入库」海报、个人中心茉莉币/额度/签到/流水
    "/api/proxy/smart_image",
    "/api/proxy/tmdb_image",
    "/api/user/points",
    # 个人中心通知设置与系统通知铃铛（接口层按会话 uid 隔离）
    "/api/user/notify_prefs",
    "/api/notifications",
    # 顶栏全局搜索（只读检索媒体库）
    "/api/library/search",
    "/api/library/image",
    # 个人中心：自助改头像 / 改密 / 原图头像（含动图）
    "/api/user/avatar",
    "/api/user/password",
    "/api/user/lines",
    # 个人中心：EMBY1 / EMBY2 来源切换（接口层只允许切到本人真实存在的实例）
    "/api/user/source",
    # 个人中心：媒体库顺序自助调整（接口层只按会话本人账号读写）
    "/api/me/libraries",
    "/api/user/image",
    "/register",
    "/api/register",
    "/api/invite/check",
    "/api/login",
    "/api/session",
    "/api/user/card",
    "/api/watch",
    "/api/announce",
    "/static",
    "/invite",
    "/logout",
    "/favicon.ico",
    "/manifest.json",
    "/sw.js",
)

# 没登录也能碰的路径：登录页、注册页、登录接口、静态资源
_PUBLIC_PATHS = (
    "/login",
    "/api/login",
    "/api/session",
    "/api/register",
    "/api/invite/check",
    "/api/wallpaper",
    "/api/requests",
    "/api/proxy/user_image",
    # 登录页海报墙：未登录也要能取图（接口已限定只代理 image.tmdb.org / themoviedb.org）
    "/api/proxy/tmdb_image",
    "/api/announce",
    # Emby 入库 Webhook：自带 ?token= 校验（webhook_token），不能要求登录态，
    # 否则 Emby 侧永远 401，入库通知只能靠库扫描兜底
    "/api/v1/webhook",
    # 日志采集器上报（自带 X-Ingest-Token 校验，不走登录态）
    "/api/reqfreq/ingest",
    "/api/reqfreq/session",
    "/invite",
    "/register",
    "/static",
    # Vue 3 新版界面（/ui/ 下的页面与带哈希静态资源）：外壳本身不泄露数据，
    # 鉴权由前端路由守卫（/api/session）与各接口层负责
    "/ui",
    "/favicon.ico",
    "/manifest.json",
    "/sw.js",
)


def _no_store_html(resp):
    """HTML 页面一律不缓存：退出登录后点浏览器返回，不会从缓存/历史里翻出已登录页面。"""
    ctype = (resp.headers.get("content-type") or "").lower()
    if ctype.startswith("text/html"):
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    return resp


class RoleGate(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        path = request.url.path

        # 1) 管理员：全放行
        if request.session.get("user"):
            return _no_store_html(await call_next(request))

        # 2) 会员：放行个人功能及白名单内的普通只读页面，越界就送回 /me
        if request.session.get("req_user"):
            if path == "/":
                return RedirectResponse("/me", status_code=302)
            if _path_in(path, _MEMBER_PATHS):
                return _no_store_html(await call_next(request))
            if path.startswith("/api/"):
                return JSONResponse(
                    {"status": "error", "message": "无权访问该接口（会员账号只能用个人中心与求片）"},
                    status_code=403,
                )
            return RedirectResponse("/me", status_code=302)

        # 3) 未登录
        if _path_in(path, _PUBLIC_PATHS):
            return _no_store_html(await call_next(request))
        if path.startswith("/api/"):
            return JSONResponse({"status": "error", "message": "未登录"}, status_code=401)
        return RedirectResponse("/login", status_code=302)


# 中间件顺序：后加的在最外层。Session 必须最外层先解析 cookie，守卫才能读到身份。
app.add_middleware(RoleGate)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True, allow_methods=["*"], allow_headers=["*"])
# Cookie 安全开关：仅当面板走 HTTPS 时才打开，
# 否则浏览器不会在 http 下回传 Secure Cookie，会员会登录不上。
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "0").strip().lower() in ("1", "true", "yes", "on")
app.add_middleware(
    SessionMiddleware,
    secret_key=SECRET_KEY,
    max_age=86400 * 7,
    same_site="lax",
    https_only=COOKIE_SECURE,
)
# 页面内联脚本包进块作用域（在压缩之前改写明文 HTML；TextGZip 后加为更外层负责压缩）
app.add_middleware(PageScriptScopeMiddleware)
# 只压 JSON / HTML 文本（缺集结果 2.5MB → 约 300KB）；海报图、视频透传，不给 JPEG 白烧 CPU
app.add_middleware(TextGZipMiddleware, minimum_size=1024, level=6)

# 静态文件
# Python 内置 mimetypes 不认识 woff2/woff 等字体扩展名，会把 Font Awesome 的
# webfont 以 text/plain 返回，浏览器拒绝当作字体加载，导致全站图标渲染成乱码。
# 这里显式注册字体 MIME，并按目录后缀覆盖，保证 .woff2 返回 font/woff2。
for _ext, _mime in (
    (".woff2", "font/woff2"),
    (".woff", "font/woff"),
    (".ttf", "font/ttf"),
    (".otf", "font/otf"),
    (".eot", "application/vnd.ms-fontobject"),
):
    mimetypes.add_type(_mime, _ext)


class _FontMimeStaticFiles(StaticFiles):
    """对 fonts/ 目录下的字体文件强制正确的 Content-Type。"""

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        low = path.lower()
        if "fonts/" in low or low.endswith((".woff2", ".woff", ".ttf", ".otf", ".eot")):
            ext = low.rsplit(".", 1)[-1] if "." in low else ""
            mimes = {
                "woff2": "font/woff2",
                "woff": "font/woff",
                "ttf": "font/ttf",
                "otf": "font/otf",
                "eot": "application/vnd.ms-fontobject",
            }
            if ext in mimes:
                resp.headers["content-type"] = mimes[ext]
        # 静态资源（JS/CSS/字体/图片）给一天强缓存：省掉每次切页/换页的 304 往返。
        # HTML 页面在 RoleGate 里单独 no-store，不受影响；带 ?v= 的 CSS 靠改版本号刷新。
        if not low.endswith((".html", ".htm")):
            resp.headers["Cache-Control"] = "public, max-age=86400"
        return resp


app.mount("/static", _FontMimeStaticFiles(directory="static"), name="static")


# ------------------------------------------------------------------------------
# Vue 3 新版界面（frontend/ 构建产物 dist/），挂载在 /ui/
# - 带哈希的 assets/ 长缓存；index.html 不缓存，保证发版即时生效
# - 非资源路径回退到 index.html，支持前端 history 路由直链刷新（/ui/me/libraries）
# ------------------------------------------------------------------------------
class _SpaStaticFiles(StaticFiles):
    async def get_response(self, path, scope):
        low = path.lower()
        is_asset = bool(low) and "." in low.rsplit("/", 1)[-1]
        try:
            resp = await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if exc.status_code == 404 and not is_asset:
                resp = await super().get_response("index.html", scope)
            else:
                raise
        if low.startswith("assets/") or low.startswith("assets\\"):
            resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        elif low.endswith((".html", ".htm")):
            resp.headers["Cache-Control"] = "no-store"
        return resp


_UI_DIST = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "frontend", "dist")
if os.path.isdir(_UI_DIST):
    app.mount("/ui", _SpaStaticFiles(directory=_UI_DIST, html=True), name="ui")

# 注册路由
app.include_router(views.router)
app.include_router(auth.router)
app.include_router(users.router)
app.include_router(stats.router)
app.include_router(bot_router.router)
app.include_router(system.router)
app.include_router(proxy.router)
app.include_router(report.router)
app.include_router(insight.router)
app.include_router(webhook.router)
app.include_router(tasks.router)
app.include_router(history.router)
app.include_router(calendar.router)
app.include_router(media_request.router)
app.include_router(search.router)
app.include_router(clients.router)
app.include_router(gaps.router)
app.include_router(risk.router)  # 🔥 挂载风控 API
app.include_router(notifications.router)  # 🔥 挂载全局通知 API
app.include_router(dedupe.router)
app.include_router(notify_rules.router)
app.include_router(system_tools.router)
app.include_router(points.router)
app.include_router(admin_ext.router)  # 🔥 管理增强 API
app.include_router(cards.router)      # 🎫 卡密系统
app.include_router(announce.router)   # 📢 公告中心
app.include_router(watch.router)      # 🍿 智能追剧订阅
app.include_router(analytics.router)  # 📊 播放报表统计
app.include_router(favorites.router)  # ❤️ 会员收藏（Emby FavoriteItems）
app.include_router(tickets.router)    # 🎫 用户工单（Bot/面板共用）
app.include_router(library_order.router)  # 🗂 媒体库顺序（会员自助 + 管理端批量）

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=PORT)