import os
import asyncio
import threading
import socket
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.sessions import SessionMiddleware
from app.routers import dedupe
from app.routers import notify_rules
from app.routers import system_tools

# 🔥 修复在这里：完整的引入语句
from app.services.risk_service import start_risk_monitor

from app.routers import insight
from app.core.config import PORT, SECRET_KEY, CONFIG_DIR, FONT_DIR
from app.core.gzip_text import TextGZipMiddleware
from app.core.database import init_db
from app.services.bot_service import bot
from app.routers import media_request
from app.routers import points
# 🔥 引入所有路由
from app.routers import views, auth, users, stats, bot as bot_router, system, proxy, report, webhook, insight, tasks, history, calendar, search, clients, gaps, risk,notifications
from app.routers import admin_ext
from app.routers import cards, announce, watch
from app.routers import analytics
from app.services.admin_ops import start_enforcer

# 初始化目录和数据库
if not os.path.exists("static"): os.makedirs("static")
if not os.path.exists("templates"): os.makedirs("templates")
if not os.path.exists(CONFIG_DIR): os.makedirs(CONFIG_DIR)
if not os.path.exists(FONT_DIR): os.makedirs(FONT_DIR)
init_db()

# ==============================================================================
# 🔥 真·物理隔离：10308 专属 ASGI 独立引擎 (无视任何反代环境)
# ==============================================================================
async def user_portal_app(scope, receive, send):
    if scope["type"] == "lifespan":
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return

    elif scope["type"] == "http":
        path = scope.get("path", "")
        
        # 强制送去求片中心
        if path == "/":
            scope["path"] = "/request"
            scope["raw_path"] = b"/request"
            
        # 铁血隔离白名单：放行求片页面、静态资源、以及所有受密码保护的底层 API
        allowed = (
            "/request", 
            "/request_login", 
            "/static", 
            "/favicon.ico",
            "/api"
        )
        if not scope["path"].startswith(allowed):
            async def send_404():
                await send({"type": "http.response.start", "status": 404, "headers": [(b"content-type", b"text/html; charset=utf-8")]})
                await send({"type": "http.response.body", "body": "<h1>404 Not Found</h1><p>非法越界，后台管理界面已被物理阻断。</p>".encode("utf-8")})
            return await send_404()
            
        await app(scope, receive, send)
    else:
        await app(scope, receive, send)

def start_10308_server():
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, 'SO_REUSEPORT'):
            try: sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError: pass
        sock.bind(('0.0.0.0', 10308))
        sock.listen(100)
    except OSError:
        return

    import uvicorn
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    
    # 错误日志才会打印，保证前台安静
    config = uvicorn.Config(app=user_portal_app, log_level="error")
    
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None
    try:
        loop.run_until_complete(server.serve(sockets=[sock]))
    except BaseException:
        pass

# ==============================================================================
# 🔥 定制化纯中文启动面板 (一口气输出完毕防插队)
# ==============================================================================
def _prewarm_users():
    """启动后台预热：/Users 共享缓存 + 播放报表默认视图。

    两件事都不影响服务启动（异常全部吞掉），但能把「重启后第一次打开
    用户页 / 播放报表」的 2~4 秒等待挪到启动阶段。
    """
    try:
        from app.core.users_cache import get_users
        get_users()
    except Exception:
        pass
    try:
        from app.routers import analytics as _an
        _an.api_top_content(range="7d")
        _an.api_user_rank(range="7d")
    except Exception:
        pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    bot.start()
    # 唤醒 10308 独立守护引擎
    threading.Thread(target=start_10308_server, daemon=True).start()
    # 🔥 唤醒风控天眼
    start_risk_monitor()
    # 🔥 客户端封禁守护 + 到期自动停用
    start_enforcer()
    # 🔥 预热 /Users（1.7MB / 约 1.9s）：用户页和报表都靠它，
    # 放在启动后台跑，重启后的第一个请求就不用为这 2 秒买单。
    threading.Thread(target=_prewarm_users, daemon=True, name="users-warm").start()
    
    # 🔥 拿掉 sleep，把面板一口气打印完，绝对整齐！
    print("\n" + "="*55)
    print("🚀 [系统启动] EmbyPulse 双引擎初始化成功！")
    print("🤖 [消息通知] 机器人模块已就绪")
    print("👁️ [风险管控] 并发天眼已开启，时刻监控越界行为！")
    print("🛡️ [管理增强] 开户/改密/设备白名单/客户端封禁已就绪（/adminhelp）")
    print(f"🌍 [核心后台] 管理员仪表盘运行在端口: {PORT}")
    print("🎈 [用户中心] 独立求片门户运行在端口: 10308")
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
# 单入口角色守卫：同一个网址，管理员看后台，会员只看用户中心
# ==============================================================================
from starlette.middleware.base import BaseHTTPMiddleware
from fastapi.responses import JSONResponse, RedirectResponse


def _path_in(path: str, prefixes) -> bool:
    """前缀匹配要按路径边界来，否则 /request 会顺带放行 /requests_admin。"""
    for p in prefixes:
        if path == p or path.startswith(p + "/"):
            return True
    return False


# 普通会员能碰的路径：只有用户中心那套
_MEMBER_PATHS = (
    "/request",
    "/request_login",
    # 会员自己的请求频率页及其接口：接口内只按会话里的 uid 取数，
    # 拿不到任何别人的数据，所以可以放进会员白名单。
    "/myfreq",
    "/api/load/myfreq",
    "/api/requests",
    "/api/proxy/user_image",
    "/api/register",
    "/api/login",
    "/api/user/card",
    "/api/watch",
    "/static",
    "/invite",
    "/logout",
    "/favicon.ico",
    "/manifest.json",
    "/sw.js",
)

# 没登录也能碰的路径：登录页、注册页、用户中心登录接口、静态资源
_PUBLIC_PATHS = (
    "/login",
    "/api/login",
    "/api/register",
    "/api/wallpaper",
    "/request",
    "/request_login",
    "/api/requests",
    "/api/proxy/user_image",
    "/api/announce",
    # 日志采集器上报（自带 X-Ingest-Token 校验，不走登录态）
    "/api/reqfreq/ingest",
    "/api/reqfreq/session",
    "/invite",
    "/static",
    "/favicon.ico",
    "/manifest.json",
    "/sw.js",
)


class RoleGate(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        path = request.url.path

        # 1) 管理员：全放行
        if request.session.get("user"):
            return await call_next(request)

        # 2) 会员：只放行用户中心，越界就送回 /request
        if request.session.get("req_user"):
            if _path_in(path, _MEMBER_PATHS):
                return await call_next(request)
            if path.startswith("/api/"):
                return JSONResponse(
                    {"status": "error", "message": "无权访问该接口（会员账号仅限用户中心）"},
                    status_code=403,
                )
            return RedirectResponse("/request", status_code=302)

        # 3) 未登录
        if _path_in(path, _PUBLIC_PATHS):
            return await call_next(request)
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
# 只压 JSON / HTML 文本（缺集结果 2.5MB → 约 300KB）；海报图、视频透传，不给 JPEG 白烧 CPU
app.add_middleware(TextGZipMiddleware, minimum_size=1024, level=6)

# 静态文件
app.mount("/static", StaticFiles(directory="static"), name="static")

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

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=PORT)