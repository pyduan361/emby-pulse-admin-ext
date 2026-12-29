import os
import requests
import json
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates
from app.core.config import cfg
from app.core.database import query_db
from app.core.register_policy import (
    REGISTER_CLOSED_MSG,
    registration_open,
    open_days,
    open_registration_full,
)
import logging
import random
import hashlib
from urllib.parse import quote as _urlquote

logger = logging.getLogger("uvicorn")
templates = Jinja2Templates(directory="templates")
from app.core.assets import asset_v as _asset_v
templates.env.globals["asset_v"] = _asset_v
router = APIRouter()

APP_VERSION = os.environ.get("APP_VERSION", "1.2.0.Dev")

def check_login(request: Request):
    user = request.session.get("user")
    if user and user.get("is_admin"): return True
    return False

# ServerId 缓存：{值, 取到时间}。见 get_common_vars 里的说明。
_SID = {"v": "", "at": 0.0}
_SID_LOCK = threading.Lock()
_SID_FETCHING = False


def _fetch_server_id(timeout=1.2):
    global _SID_FETCHING
    try:
        internal_url = (cfg.get("emby_host") or "").strip().rstrip("/")
        if not internal_url:
            return
        res = requests.get(
            f"{internal_url}/emby/System/Info?api_key={cfg.get('emby_api_key')}",
            timeout=timeout,
        )
        if res.status_code == 200:
            raw_id = str(res.json().get("Id", "") or "").replace("\r", "").replace("\n", "").strip()
            if raw_id:
                _SID["v"], _SID["at"] = raw_id, time.time()
    except Exception:
        pass
    finally:
        _SID_FETCHING = False


def _kick_sid_refresh():
    global _SID_FETCHING
    with _SID_LOCK:
        if _SID_FETCHING:
            return
        _SID_FETCHING = True
    threading.Thread(target=_fetch_server_id, args=(1.5,), daemon=True, name="sid-warm").start()


def prewarm_server_id():
    _kick_sid_refresh()

PAGE_TITLES = {
    "dashboard": "仪表盘",
    "playreport": "播放报表",
    "content": "内容排行",
    "details": "数据洞察",
    "history": "播放历史",
    "insight": "质量盘点",
    "gaps": "缺集管理",
    "dedupe": "去重管理",
    "calendar": "追剧日历",
    "users": "用户管理",
    "requests_admin": "工单大厅",
    "cards": "卡密管理",
    "points": "茉莉币",
    "announce": "公告中心",
    "risk": "风险管控",
    "admin_ext": "账号与设备",
    "clients": "客户端管控",
    "bot": "机器人助手",
    "tasks": "任务中心",
    "report": "映迹工坊",
    "settings": "系统设置",
    "about": "关于与支持",
    "me": "个人中心",
    "reqs": "求片",
    "tickets": "工单反馈",
    "tickets_admin": "用户工单",
}


def _ctx_user(request: Request) -> dict:
    """模板里的 user：管理员用 session.user，会员用 req_user 拼一份同形格。"""
    u = request.session.get("user")
    if u:
        out = dict(u)
    else:
        r = request.session.get("req_user") or {}
        if not r:
            return {}
        out = {"id": r.get("Id"), "name": r.get("Name"), "is_admin": False,
               "PrimaryImageTag": r.get("PrimaryImageTag") or ""}
    uid = str(out.get("id") or out.get("Id") or "")
    tag = str(out.get("PrimaryImageTag") or out.get("avatar_tag") or "")
    if uid:
        try:
            from app.core.users_cache import peeking_user
            cu = peeking_user(uid)
            if cu is not None:
                if cu.get("PrimaryImageTag"):
                    tag = str(cu.get("PrimaryImageTag") or "")
                if not out.get("name"):
                    out["name"] = cu.get("Name") or ""
        except Exception:
            pass
    if uid:
        out["id"] = uid
    out["avatar_tag"] = tag
    return out


def get_common_vars(request: Request, active_page: str, extra_vars: dict = None):
    # 1. 拿到底层最可靠的内网地址
    internal_url = (cfg.get("emby_host") or "").strip().rstrip('/')
    
    # 2. 解析你配置的复杂公网地址
    raw_url = cfg.get("emby_public_url") or cfg.get("emby_public_host") or internal_url
    external_url = raw_url.strip()
    try:
        # 尽力解析你的 JSON 数组配置
        fixed_json = external_url.replace("'", '"')
        routes = json.loads(fixed_json)
        if isinstance(routes, list) and len(routes) > 0:
            external_url = routes[0].get("url", "")
            for r in routes:
                if r.get("is_main"): 
                    external_url = r.get("url", "")
                    break
    except Exception:
        pass
        
    external_url = external_url.strip().rstrip('/')
    
    # 💥 防止乱码：如果你后台写了“涉及多个入口...”这种中文，它就不是合法网址，强制回退兜底！
    if not external_url.startswith("http"):
        external_url = internal_url
        
    # 3. 🔥 核心：内/外网智能路由判断
    client_host = request.headers.get("host", "").split(":")[0]
    # 判断客户端 IP 是否属于局域网或本地
    is_internal = client_host.startswith(("192.168.", "10.", "127.", "172.", "localhost"))
    
    # 内网访问分配内网地址，外网访问分配外网干净地址
    emby_url = internal_url if is_internal else external_url
    
    server_id = ""
    # ServerId 缓存 30 分钟；过期先用旧值并在后台刷新，不让页面为上游 1.5s 买单。
    now_ts = time.time()
    if _SID["v"] and now_ts - _SID["at"] < 1800:
        server_id = _SID["v"]
    elif _SID["v"]:
        server_id = _SID["v"]
        _kick_sid_refresh()
    else:
        # 冷启动且预热还没完成：最多等 0.5s，拿不到就先空串，后台继续取
        _fetch_server_id(timeout=0.5)
        server_id = _SID["v"]
        if not server_id:
            _kick_sid_refresh()

    # ================= 🔥 保留：查询 Pro 状态 =================
    is_pro = False
    try:
        import sqlite3
        from app.core.config import DB_PATH
        conn = sqlite3.connect(DB_PATH, timeout=15)
        status_row = conn.execute("SELECT status FROM sys_license LIMIT 1").fetchone()
        conn.close()
        if status_row and status_row[0] == 'pro':
            is_pro = True
    except Exception as e:
        pass
    # =========================================================

    # 面包屑标题：按 active_page 统一映射，25 个页面不用逐个改路由
    page_title = PAGE_TITLES.get(active_page, "控制台")

    vars_dict = {
        "request": request,
        "version": APP_VERSION,
        "active_page": active_page,
        "page_title": page_title,
        "emby_url": emby_url,  # 👈 现在这里传出去的绝对是 100% 干净、适应当前网络的网址
        "server_id": server_id,
        "is_pro": is_pro,
        # 右上角头像/用户名读这里。会员只写 req_user，统一映射成同形格供模板用。
        "user": _ctx_user(request),
        # 侧栏/底栏两套菜单靠它切：管理员看全量，会员只看个人中心与求片
        "is_admin": bool((request.session.get("user") or {}).get("is_admin")),
        # 顶部/底栏「新版界面」入口，按当前页面映射到新版对应路由（对比用）
        "ui_href": ui_href_for(request.url.path if getattr(request, "url", None) else "/"),
    }
    if extra_vars: vars_dict.update(extra_vars)
    return vars_dict


# 旧版 Jinja 路径 → 新版 Vue 路由（保留新旧切换入口，方便逐页对比）
_UI_PATH_MAP = {
    "/": "/ui/dashboard",
    "/users_manage": "/ui/users",
    "/users": "/ui/users",
    "/system": "/ui/settings",
    "/request": "/ui/reqs",
    "/requests": "/ui/reqs",
}


def ui_href_for(path: str) -> str:
    """把当前旧版页面路径映射到对应的新版 `/ui/...` 地址。"""
    p = (path or "/").rstrip("/") or "/"
    if p in _UI_PATH_MAP:
        return _UI_PATH_MAP[p]
    if p in ("/register", "/invite") or p.startswith("/invite/"):
        return "/ui/me"
    return "/ui" + p


@router.get("/apple-touch-icon.png")
@router.get("/apple-touch-icon-precomposed.png")
async def get_apple_touch_icon():
    # 优先使用当前品牌（茉莉 Emby）图标，没有才回退旧图标
    icon_path_new = os.path.join("static", "img", "favicon-moli.png")
    icon_path_old = os.path.join("static", "img", "logo-app-2.png")
    
    if os.path.exists(icon_path_new): 
        return _fresh_icon_response(icon_path_new)
    elif os.path.exists(icon_path_old): 
        return _fresh_icon_response(icon_path_old)
        
    return RedirectResponse("/static/img/logo-light.png")

def _fresh_icon_response(path: str):
    """图标带 no-cache，换标后浏览器/内置 WebView 不会继续用旧缓存。"""
    try:
        with open(path, "rb") as f:
            data = f.read()
        return Response(content=data, media_type="image/png",
                        headers={"Cache-Control": "no-cache, max-age=0, must-revaldate"})
    except Exception:
        return FileResponse(path)

@router.get("/favicon.ico")
async def get_favicon():
    icon_path = os.path.join("static", "img", "favicon-moli.png")
    if not os.path.exists(icon_path):
        icon_path = os.path.join("static", "img", "favicon.png")
    return _fresh_icon_response(icon_path)

@router.get("/manifest.json")
async def get_manifest():
    return JSONResponse({
        "name": "茉莉 Emby 映迹",
        "short_name": "茉莉 Emby",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#ffffff",
        "theme_color": "#4f46e5",
        "icons": [{"src": "/static/img/favicon-moli.png?v=4", "sizes": "200x200", "type": "image/png"}]
    })

from fastapi.responses import PlainTextResponse


@router.get("/sw.js")
async def get_service_worker():
    # 不再挂 fetch 透传：之前每条请求都要绕一层 Service Worker，弱网/冷启动时
    # 每次切页都多等一截；现在只保留注册与激活（PWA 壳能力），网络请求直连服务器。
    sw_content = "const CACHE_NAME='pulse-user-v1'; self.addEventListener('install', (e)=>{self.skipWaiting();}); self.addEventListener('activate', (e)=>{e.waitUntil(clients.claim());});"
    return PlainTextResponse(content=sw_content, media_type="application/javascript")

@router.get("/", response_class=HTMLResponse)
async def index(request: Request):
    if check_login(request):
        return templates.TemplateResponse("index.html", get_common_vars(request, "dashboard"))
    # 普通会员不该看到后台，直接送进主面板里的「个人中心」
    if request.session.get("req_user"):
        return RedirectResponse("/me")
    return RedirectResponse("/login")

def _login_wall_snapshot():
    """登录页首屏海报墙内联数据：直接读进程缓存（纯内存，无 IO），缓存空/过期
    则后台线程刷新、绝不阻塞登录页；前端拿到 HTML 即可铺墙，省掉首次 JSON 往返。"""
    payload = '{"version": "", "items": []}'
    try:
        now = time.time()
        data = _LOGIN_POSTERS.get("data") or []
        compact = [[it.get("poster") or "", it.get("title") or ""] for it in data[:240] if it.get("poster")]
        ver = (_LOGIN_POSTERS.get("version") or "") if compact else ""
        payload = json.dumps({"version": ver, "items": compact},
                             ensure_ascii=False).replace("<", "\\u003c")
        fresh = bool(data) and (now - float(_LOGIN_POSTERS.get("at") or 0) < _LOGIN_POSTERS_TTL)
        if not fresh:
            wate = _LOGIN_POSTERS_RETRY if data else _LOGIN_POSTERS_EMPTY_RETRY
            if now - float(_LOGIN_POSTERS.get("try_at") or 0) >= wate:
                threading.Thread(target=_refresh_login_posters, daemon=True, name="login-wall-refresh").start()
    except Exception:
        pass
    return payload


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if check_login(request): return RedirectResponse("/")
    if request.session.get("req_user"): return RedirectResponse("/me")
    # 注册入口仅在管理员后台开启（或限时注册进行中）时显示；关闭时登录页不出现注册链接
    return templates.TemplateResponse("login.html", {
        "request": request, "version": APP_VERSION,
        "open_reg": registration_open(),
        "wall_payload": _login_wall_snapshot(),
    })


@router.get("/register", response_class=HTMLResponse)
async def register_page(request: Request, invite: str = ""):
    """注册页。默认是普通（免邀请码）注册，未开放时给出提示并引导使用邀请码；
    `?invite=1` 进入邀请码注册模式（始终可用，不依赖开放注册开关）；
    `?invite=CODE` 预填指定邀请码。"""
    client_url = cfg.get("client_download_url") or "https://emby.media/download.html"
    inv_q = (invite or "").strip()
    try:
        from app.core.emby_multi import emby2_configured
        has2 = emby2_configured()
    except Exception:
        has2 = False
    if inv_q:
        prefill = "" if inv_q.lower() in ("1", "true", "yes", "open") else inv_q
        return templates.TemplateResponse("register.html", {
            "request": request, "code": prefill, "valid": False, "closed": False,
            "open_mode": False, "invite_entry": True, "days": 0,
            "emby_scope": "", "emby_scope_text": "",
            "client_download_url": client_url, "version": APP_VERSION,
        })
    if not registration_open():
        return templates.TemplateResponse("register.html", {
            "request": request, "code": "", "valid": False, "closed": True,
            "closed_msg": REGISTER_CLOSED_MSG, "days": 0,
            "client_download_url": client_url, "version": APP_VERSION,
        })
    if open_registration_full():
        from app.core.register_policy import REGISTER_QUOTA_FULL_MSG
        return templates.TemplateResponse("register.html", {
            "request": request, "code": "", "valid": False, "closed": True,
            "closed_msg": REGISTER_QUOTA_FULL_MSG, "days": 0,
            "client_download_url": client_url, "version": APP_VERSION,
        })
    # 开放注册：默认作用范围由后台 open_reg_emby_scope 决定
    try:
        _sc = str(cfg.get("open_reg_emby_scope", "both") or "both").strip().lower()
    except Exception:
        _sc = "both"
    if _sc not in ("1", "2", "both"):
        _sc = "1"
    if _sc == "both":
        _sc_text = "常规 + 追新（同名账号）" if has2 else "常规账号"
    elif _sc == "2":
        _sc_text = "追新账号" if has2 else "追新（未启用）"
    else:
        _sc = "1"
        _sc_text = "常规账号"
    return templates.TemplateResponse("register.html", {
        "request": request, "code": "", "valid": True, "closed": False,
        "open_mode": True, "days": open_days(),
        "emby_scope": _sc, "emby_scope_text": _sc_text,
        "client_download_url": client_url, "version": APP_VERSION,
    })


def _invite_scope_of(invite):
    """多 Emby：邀请码作用范围（1=仅常规 / 2=仅追新 / both=两台都有）。"""
    from app.routers.auth import _inv_get
    scope = "1"
    try:
        scope = str(_inv_get(invite, "emby_scope", "1") or "1").strip().lower() or "1"
    except Exception:
        scope = "1"
    try:
        from app.core.emby_multi import emby2_configured
        has2 = emby2_configured()
    except Exception:
        has2 = False
    if scope == "both":
        text = "常规 + 追新（同名账号）" if has2 else "常规账号"
    elif scope == "2":
        # 追新未配置时保留原范围并标注未启用，不显示成「常规」误导用户
        text = "追新账号" if has2 else "追新（未启用）"
    else:
        scope, text = "1", "常规账号"
    return scope, text


@router.get("/invite/{code}", response_class=HTMLResponse)
async def invite_page(code: str, request: Request):
    from app.routers.auth import lookup_invite, _inv_get
    invite, inv_err = lookup_invite(code)
    valid = invite is not None
    days = 0
    if valid:
        try:
            days = int(_inv_get(invite, "days", 0) or 0)
        except (TypeError, ValueError):
            days = 0
    client_url = cfg.get("client_download_url") or "https://emby.media/download.html"
    emby_scope, scope_text = _invite_scope_of(invite) if valid else ("1", "常规账号")
    # 邀请码注册不受普通注册开关影响：未开放注册时有效邀请码仍可完成注册
    return templates.TemplateResponse("register.html", {
        "request": request, "code": (code or "").strip(), "valid": valid, "closed": False,
        "open_mode": False, "days": days, "invite_entry": False,
        "invite_error": inv_err,
        "emby_scope": emby_scope, "emby_scope_text": scope_text,
        "client_download_url": client_url, "version": APP_VERSION,
    })

@router.get("/playreport", response_class=HTMLResponse)
async def playreport_page(request: Request):
    # 会员也能看自己的播放报表：页面内接口按会话 uid 强制隔离本人数据
    if not (request.session.get("user") or request.session.get("req_user")):
        return RedirectResponse("/login")
    return templates.TemplateResponse("playreport.html", get_common_vars(request, "playreport"))

@router.get("/reqfreq", response_class=HTMLResponse)
async def reqfreq_page(request: Request, scope: str = "all"):
    """请求频率（管理端页面）：沿用管理端后台布局的仪表盘设计。

    管理员默认看全站，可切「我的」；普通会员无权进入，直接回自己的 /myfreq。
    """
    if not check_login(request):
        if request.session.get("req_user"):
            return RedirectResponse("/myfreq")
        return RedirectResponse("/login")
    sc = "mine" if str(scope or "").lower() == "mine" else "all"
    return templates.TemplateResponse("reqfreq.html",
                                      get_common_vars(request, "reqfreq", {"scope": sc}))


@router.get("/myfreq", response_class=HTMLResponse)
async def myfreq_page(request: Request):
    """请求频率（个人中心入口）。

    会员：沿用个人中心的绿色卡片独立页，只按会话 uid 展示自己的请求；
    管理员：打开管理端仪表盘并默认「我的」范围，仍可切到「全站」。
    """
    if not (request.session.get("user") or request.session.get("req_user")):
        return RedirectResponse("/login")
    user = request.session.get("user") or {}
    if user.get("is_admin"):
        return templates.TemplateResponse("reqfreq.html",
                                          get_common_vars(request, "reqfreq", {"scope": "mine"}))
    rq = request.session.get("req_user") or {}
    return templates.TemplateResponse("myfreq.html", get_common_vars(request, "myfreq", {
        "req_user": rq or None,
        "scope": "mine",
        "is_admin": False,
        "display_name": str(rq.get("Name") or ""),
        "freq_back": "/me",
        "freq_back_label": "个人中心",
    }))

@router.get("/loadtriage", response_class=HTMLResponse)
async def loadtriage_page(request: Request):
    if not check_login(request): return RedirectResponse("/login")
    return templates.TemplateResponse("loadtriage.html", get_common_vars(request, "loadtriage"))

@router.get("/content", response_class=HTMLResponse)
async def content_page(request: Request):
    if not check_login(request): return RedirectResponse("/login")
    return templates.TemplateResponse("content.html", get_common_vars(request, "content"))

@router.get("/details", response_class=HTMLResponse)
async def details_page(request: Request):
    if not check_login(request): return RedirectResponse("/login")
    return templates.TemplateResponse("details.html", get_common_vars(request, "details"))

@router.get("/report", response_class=HTMLResponse)
async def report_page(request: Request):
    if not check_login(request): return RedirectResponse("/login")
    return templates.TemplateResponse("report.html", get_common_vars(request, "report"))

@router.get("/bot", response_class=HTMLResponse)
async def bot_page(request: Request):
    if not check_login(request): return RedirectResponse("/login")
    return templates.TemplateResponse("bot.html", get_common_vars(request, "bot"))

@router.get("/users_manage", response_class=HTMLResponse)
@router.get("/users", response_class=HTMLResponse)
async def users_page(request: Request):
    if not check_login(request): return RedirectResponse("/login")
    return templates.TemplateResponse("users.html", get_common_vars(request, "users"))

@router.get("/admin_ext", response_class=HTMLResponse)
async def admin_ext_page(request: Request):
    if not check_login(request): return RedirectResponse("/login")
    return templates.TemplateResponse("admin_ext.html", get_common_vars(request, "admin_ext"))

@router.get("/settings", response_class=HTMLResponse)
@router.get("/system", response_class=HTMLResponse)
async def system_page(request: Request):
    if not check_login(request): return RedirectResponse("/login")
    return templates.TemplateResponse("settings.html", get_common_vars(request, "settings"))

@router.get("/insight", response_class=HTMLResponse)
async def insight_page(request: Request):
    if not check_login(request): return RedirectResponse("/login")
    return templates.TemplateResponse("insight.html", get_common_vars(request, "insight"))

@router.get("/tasks", response_class=HTMLResponse)
async def tasks_page(request: Request):
    if not check_login(request): return RedirectResponse("/login")
    return templates.TemplateResponse("tasks.html", get_common_vars(request, "tasks"))

@router.get("/history", response_class=HTMLResponse)
async def history_page(request: Request):
    user = request.session.get("user")
    if not user: return RedirectResponse(url="/login", status_code=303)
    return templates.TemplateResponse("history.html", get_common_vars(request, "history", {"user": user}))

@router.get("/me", response_class=HTMLResponse)
async def me_page(request: Request):
    """个人中心：资料 / 茉莉币 / 我的求片，学会主面板里直接做完。"""
    if not (request.session.get("user") or request.session.get("req_user")):
        return RedirectResponse("/login")
    return templates.TemplateResponse("me.html", get_common_vars(request, "me"))

@router.get("/me/coins", response_class=HTMLResponse)
async def me_coins_page(request: Request):
    """个人中心二级页：茉莉币余额与最近收支流水。"""
    if not (request.session.get("user") or request.session.get("req_user")):
        return RedirectResponse("/login")
    return templates.TemplateResponse("me_coins.html", get_common_vars(request, "me"))


@router.get("/me/lines", response_class=HTMLResponse)
async def me_lines_page(request: Request):
    """个人中心二级页：Emby 访问线路与测速。"""
    if not (request.session.get("user") or request.session.get("req_user")):
        return RedirectResponse("/login")
    return templates.TemplateResponse("me_lines.html", get_common_vars(request, "me"))


@router.get("/me/libraries", response_class=HTMLResponse)
async def me_libraries_page(request: Request):
    """个人中心二级页：调整自己的媒体库顺序与显示/隐藏。"""
    if not (request.session.get("user") or request.session.get("req_user")):
        return RedirectResponse("/login")
    return templates.TemplateResponse("me_libraries.html", get_common_vars(request, "me"))


@router.get("/me/pwd", response_class=HTMLResponse)
async def me_pwd_page(request: Request):
    """个人中心二级页：修改登录密码。"""
    if not (request.session.get("user") or request.session.get("req_user")):
        return RedirectResponse("/login")
    return templates.TemplateResponse("me_pwd.html", get_common_vars(request, "me"))


@router.get("/me/favs", response_class=HTMLResponse)
async def me_favs_page(request: Request):
    """个人中心二级页：我的收藏（独立页面，搜索媒体库 + 收藏 / 取消收藏）。"""
    if not (request.session.get("user") or request.session.get("req_user")):
        return RedirectResponse("/login")
    return templates.TemplateResponse("me_favs.html", get_common_vars(request, "me"))


@router.get("/me/reqs", response_class=HTMLResponse)
async def me_reqs_page(request: Request):
    """个人中心二级页：我的求片（独立页面，展示本人提交的求片与入库进度）。"""
    if not (request.session.get("user") or request.session.get("req_user")):
        return RedirectResponse("/login")
    return templates.TemplateResponse("me_reqs.html", get_common_vars(request, "me", {"page_is_admin": bool(request.session.get("user"))}))


@router.get("/request", response_class=HTMLResponse)
@router.get("/requests", response_class=HTMLResponse)
async def request_alias(request: Request):
    return RedirectResponse("/reqs")

@router.get("/reqs", response_class=HTMLResponse)
async def reqs_page(request: Request):
    """求片：搜片 / 提交心愿 / 看进度，原独立用户中心「心愿工坊」。"""
    if not (request.session.get("user") or request.session.get("req_user")):
        return RedirectResponse("/login")
    return templates.TemplateResponse("reqs.html", get_common_vars(request, "reqs"))

@router.get("/rank", response_class=HTMLResponse)
async def rank_page(request: Request):
    """频率排行：本周大家看得最多的片子（按真实播放次数）。"""
    if not (request.session.get("user") or request.session.get("req_user")):
        return RedirectResponse("/login")
    return templates.TemplateResponse("rank.html", get_common_vars(request, "rank"))

@router.get("/menu", response_class=HTMLResponse)
async def menu_page(request: Request):
    """菜单：数字身份、称号、勋章、账号 ID 与偏好。"""
    if not (request.session.get("user") or request.session.get("req_user")):
        return RedirectResponse("/login")
    return templates.TemplateResponse("menu.html", get_common_vars(request, "menu"))

@router.get("/tickets", response_class=HTMLResponse)
async def tickets_page(request: Request):
    """会员工单：提交问题反馈，查看自己提交过的工单进度。"""
    if not (request.session.get("user") or request.session.get("req_user")):
        return RedirectResponse("/login")
    return templates.TemplateResponse("tickets.html", get_common_vars(request, "tickets"))


@router.get("/tickets_admin", response_class=HTMLResponse)
async def tickets_admin_page(request: Request):
    """管理员：查看并处理会员从 Bot / 面板提交的工单。"""
    if not check_login(request):
        return RedirectResponse("/login")
    return templates.TemplateResponse("tickets_admin.html", get_common_vars(request, "tickets_admin"))


@router.get("/requests_admin", response_class=HTMLResponse)
async def requests_admin_page(request: Request):
    if not check_login(request): return RedirectResponse("/login")
    return templates.TemplateResponse("requests_admin.html", get_common_vars(request, "requests_admin"))

@router.get("/clients", response_class=HTMLResponse)
async def clients_page(request: Request):
    if not check_login(request): return RedirectResponse("/login")
    return templates.TemplateResponse("clients.html", get_common_vars(request, "clients"))

@router.get("/about", response_class=HTMLResponse)
async def about_page(request: Request):
    # 菜单页「关于茉莉 Emby」会员也能打开，不能把人踢回登录页
    if not (request.session.get("user") or request.session.get("req_user")):
        return RedirectResponse("/login")
    return templates.TemplateResponse("about.html", get_common_vars(request, "about"))

@router.get("/gaps", response_class=HTMLResponse)
async def gaps_page(request: Request):
    if not check_login(request): return RedirectResponse("/login")
    return templates.TemplateResponse("gaps.html", get_common_vars(request, "gaps"))

@router.get("/risk", response_class=HTMLResponse)
async def risk_control_page(request: Request):
    return templates.TemplateResponse("risk.html", get_common_vars(request, "risk", {"title": "风险管控中心"}))

@router.get("/api/wallpaper")
async def get_wallpaper():
    fallback_wallpapers = [
        {"url": "https://images.unsplash.com/photo-1536440136628-849c177e76a1?q=80&w=1925&auto=format&fit=crop", "title": "电影之夜 - Unsplash"},
        {"url": "https://images.unsplash.com/photo-1489599849927-2ee91cede3ba?q=80&w=2070&auto=format&fit=crop", "title": "家庭影院 - Unsplash"}
    ]
    tmdb_key = cfg.get("tmdb_api_key"); proxy = cfg.get("proxy_url"); proxies = {"https": proxy, "http": proxy} if proxy else None
    if tmdb_key:
        try:
            res = requests.get(f"https://api.themoviedb.org/3/trending/all/day?api_key={tmdb_key}&language=zh-CN", proxies=proxies, timeout=3)
            if res.status_code == 200:
                valid_items = [item for item in res.json().get("results", []) if item.get("backdrop_path")]
                if valid_items:
                    item = random.choice(valid_items)
                    title = item.get("title") or item.get("name") or "TMDB 热门"
                    url = f"https://image.tmdb.org/t/p/original{item['backdrop_path']}"
                    return {"status": "success", "url": url, "title": f"今日热门: {title}"}
        except: pass
    item = random.choice(fallback_wallpapers)
    return {"status": "success", "url": item["url"], "title": item["title"]}

@router.get("/dedupe", response_class=HTMLResponse)
async def dedupe_page(request: Request):
    if not check_login(request): return RedirectResponse("/login")
    return templates.TemplateResponse("dedupe.html", get_common_vars(request, "dedupe"))

# ==========================================
# 登录页背景：热门影片海报墙（公开只读，进程内缓存 + 版本号，支持增量刷新）
# ==========================================
_LOGIN_POSTERS = {"at": 0.0, "try_at": 0.0, "data": [], "version": "", "err": ""}
_LOGIN_POSTERS_TTL = 60          # 缓存新鲜期（秒）：期间不访问上游
_LOGIN_POSTERS_RETRY = 30        # 上游失败后的最小重试间隔（秒）
_LOGIN_POSTERS_EMPTY_RETRY = 8   # 无数据可回退时的重试间隔（秒）


def _posters_sig(items):
    h = hashlib.sha1()
    for it in items:
        h.update(("%s|%s|%s\n" % (it.get("id"), it.get("title"), it.get("poster"))).encode("utf-8"))
    return h.hexdigest()[:16]


# 海报池来源：趋势日榜/周榜 + 热门电影/剧集，每个取前 3 页。
# 单靠 trending/all/day 只有 20 张，而背景墙一屏通常要铺 40~70 个格子，
# 结果第二行开始就会和上一行重复；多取几路合并去重后池子约 150~200 张。
_LOGIN_POSTER_SOURCES = (
    "trending/all/day",
    "trending/all/week",
    "movie/popular",
    "tv/popular",
)
_LOGIN_POSTER_PAGES = (1, 2, 3, 4)


def _login_poster_sources():
    return [
        "%s?language=zh-CN&page=%d" % (path, page)
        for path in _LOGIN_POSTER_SOURCES
        for page in _LOGIN_POSTER_PAGES
    ]


def _fetch_login_poster_page(path, tmdb_key, proxies):
    """抓取单页 TMDB 列表，返回 (raw, err)；raw 为 None 表示这一页失败。"""
    try:
        res = requests.get(
            "https://api.themoviedb.org/3/%s&api_key=%s" % (path, tmdb_key),
            proxies=proxies, timeout=5)
    except Exception:
        return None, "影片数据源请求超时或异常"
    if res.status_code != 200:
        return None, "影片数据源返回 %s" % res.status_code
    try:
        return (res.json().get("results") or []), ""
    except Exception:
        return None, "影片数据源响应解析失败"


def _login_poster_url(raw):
    """TMDB 海报地址 → 同源代理地址 /api/proxy/tmdb_image（服务端回源 + 磁盘缓存）。

    浏览器直连 image.tmdb.org 国内实测 1.2~1.4s/张，一屏 200+ 张要等几十秒；
    走服务器代理后命中磁盘缓存只要 ~1ms，且浏览器侧可长缓存一年。
    """
    s = str(raw or "").strip()
    if not s:
        return ""
    if s.startswith("http"):
        try:
            from urllib.parse import urlsplit
            sp = urlsplit(s)
            if "image.tmdb.org" in sp.netloc or "themoviedb.org" in sp.netloc:
                s = sp.path + (("?" + sp.query) if sp.query else "")
            else:
                return s
        except Exception:
            return s
    if s.startswith("/t/") or s.startswith("/p/"):
        return "/api/proxy/tmdb_image?u=" + _urlquote(s, safe="")
    return s


def _fetch_login_posters():
    """返回 (out, err)。out 为 None 表示本次取数失败（err 为原因）。"""
    # 兜底：即使未走 lifespan，也保证 TMDB 走 DoH 解析
    try:
        from app.services import doh_dns as _doh
        _doh.install()
    except Exception:
        pass
    tmdb_key = cfg.get("tmdb_api_key")
    proxy = cfg.get("proxy_url")
    proxies = {"https": proxy, "http": proxy} if proxy else None
    if not tmdb_key:
        return None, "未配置影片数据源"
    paths = _login_poster_sources()
    # 16 个来源页并发抓取：串行要等 16 次网络往返（实测约 9s），并发约 1s；
    # 单页失败只跳过该页，不影响整池。
    with ThreadPoolExecutor(max_workers=min(8, len(paths))) as ex:
        results = list(ex.map(lambda p: _fetch_login_poster_page(p, tmdb_key, proxies), paths))
    out = []
    seen = set()
    last_err = ""
    for path, (raw, err) in zip(paths, results):
        if raw is None:
            last_err = err
            continue
        for it in raw:
            pp = it.get("poster_path")
            if not pp:
                continue
            pid = it.get("id")
            mtype = it.get("media_type") or path.split("/")[0]
            key = "%s:%s" % (mtype, pid)
            if key in seen:
                continue
            seen.add(key)
            out.append({
                "id": pid,
                "title": it.get("title") or it.get("name") or "",
                # 背景墙卡片只显示到 ~157px 高（2x 屏也只需 ~314px），w342 足够，
                # 每张体积约为 w500 的一半，一屏 40~70 张合计省下数 MB。
                "poster": _login_poster_url(pp if pp.startswith("http") else "https://image.tmdb.org/t/p/w342" + pp),
            })
    if not out:
        return None, last_err or "影片数据源暂无可用海报"
    return out, ""


_LOGIN_POSTERS_LOCK = threading.Lock()
_LOGIN_WALL_PREFETCH_LOCK = threading.Lock()
_LOGIN_WALL_PREFETCH_AT = [0.0]


def _prefetch_login_wall():
    """把当前海报池中尚未落盘的图批量预热进磁盘缓存（磁盘已存在的直接跳过）。"""
    try:
        data = list(_LOGIN_POSTERS.get("data") or [])
        if not data:
            return
        from app.routers import proxy as _px
        _px.prefetch_tmdb_posters([it.get("poster") for it in data[:240]])
    except Exception as e:
        logger.warning("[登录海报] 预热失败: %s", type(e).__name__)


def _prefetch_login_wall_async(force: bool = False):
    """后台起线程预热海报图（5 分钟节流，避免每次刷新都重扫）。"""
    now = time.time()
    with _LOGIN_WALL_PREFETCH_LOCK:
        if not force and now - _LOGIN_WALL_PREFETCH_AT[0] < 300:
            return
        _LOGIN_WALL_PREFETCH_AT[0] = now
    threading.Thread(target=_prefetch_login_wall, daemon=True, name="login-wall-warm").start()


def _prewarm_login_wall():
    """启动预热：先把海报池刷出来（1~2s），再把图片批量落盘，首访登录页不必等跨境回源。"""
    try:
        _refresh_login_posters()
    except Exception:
        pass
    _prefetch_login_wall_async(force=True)


def _refresh_login_posters():
    """过期后刷新海报缓存；并发请求只让一个真正去上游，其余等它写完后直接用新数据。"""
    with _LOGIN_POSTERS_LOCK:
        now = time.time()
        cache = _LOGIN_POSTERS
        if cache["data"] and now - cache["at"] < _LOGIN_POSTERS_TTL:
            return
        wate = _LOGIN_POSTERS_RETRY if cache["data"] else _LOGIN_POSTERS_EMPTY_RETRY
        if now - cache["try_at"] < wate:
            return
        cache["try_at"] = now
        out, err = _fetch_login_posters()
        if out is not None:
            cache["data"] = out
            cache["version"] = _posters_sig(out)
            cache["at"] = now
            cache["err"] = ""
            _prefetch_login_wall_async()
        else:
            cache["err"] = err or "影片数据源暂时不可用"


@router.get("/api/login/posters")
async def get_login_posters(limit: int = 240, since: str = ""):
    """登录页海报墙数据源。
    - 新鲜期内直接回进程缓存，避免每次打上游；
    - 过期后才尝试上游，失败时保留上一次数据（cache_ok=false）并按间隔重试；
    - 传 since=<版本号> 时，若内容未变只回 changed=false，省流量；
    - 完全取不到时回 status=error 与 retry_after，前端据此退避。"""
    now = time.time()
    cache = _LOGIN_POSTERS

    if not (cache["data"] and now - cache["at"] < _LOGIN_POSTERS_TTL):
        # 同步 requests 放线程池执行，避免冷刷新时把整个事件循环卡住（其它页面/接口跟着卡）
        await run_in_threadpool(_refresh_login_posters)
        if not cache["data"]:
            return {"status": "error", "message": cache["err"] or "影片数据源暂时不可用",
                    "data": [], "version": "", "cache_ok": False,
                    "retry_after": _LOGIN_POSTERS_EMPTY_RETRY, "ttl": _LOGIN_POSTERS_TTL}

    version = cache["version"]
    if since and since == version:
        return {"status": "success", "changed": False, "version": version, "data": [],
                "at": int(cache["at"]), "ttl": _LOGIN_POSTERS_TTL,
                "cache_ok": not bool(cache["err"]), "message": cache["err"]}
    return {"status": "success", "changed": True, "version": version,
            "data": cache["data"][:limit], "at": int(cache["at"]),
            "ttl": _LOGIN_POSTERS_TTL, "cache_ok": not bool(cache["err"]),
            "message": cache["err"]}

# ==============================================================================
# 个人中心 → Emby 线路（与后台「系统设置 → 公网访问入口」同一份配置）
# ==============================================================================
def _lines_ok(request: Request) -> bool:
    return bool(request.session.get("user") or request.session.get("req_user"))


def _member_routes(request: Request):
    """当前会员选中来源对应的访问线路列表：常规走后台线路表，追新走它自己的对外地址。"""
    try:
        from app.core import member_scope as _ms
        src = _ms.active(request)
        which = int(src.get("which") or 1)
    except Exception:
        which = 1
    if which == 2:
        from app.core.config import cfg as _cfg
        url = str(_cfg.get("emby2_public_url") or _cfg.get("emby2_host") or "").strip().rstrip("/")
        nm = str(_cfg.get("emby2_label") or "").strip()
        # 兼容旧配置值：旧默认名「第二台 Emby」显示为「追新」
        if not nm or nm in ("第二台 Emby", "第二台"):
            nm = "追新"
        return [{"name": nm, "url": url, "main": True}] if url else []
    from app.services import bot_user as _bot_user
    return _bot_user._emby_routes()


@router.get("/api/user/lines")
def api_user_lines(request: Request):
    try:
        if not _lines_ok(request):
            return JSONResponse({"status": "error", "message": "未登录"}, status_code=401)
        routes = _member_routes(request)
        out = []
        for i, r in enumerate(routes):
            url = str(r.get("url") or "").strip()
            host = (url.split("//")[-1] if "//" in url else url).rstrip("/")
            out.append({
                "index": i,
                "name": r.get("name") or "未命名线路",
                "url": url,
                "host": host,
                "main": bool(r.get("main")),
            })
        # 当前选中的来源与可切换来源（仅「通用」账号有两台时前端才显示切换按钮）
        src_info = {"which": 1, "label": "常规"}
        src_list = []
        try:
            from app.core import member_scope as _ms
            _src = _ms.active(request)
            src_info = {"which": int(_src.get("which") or 1), "label": _src.get("label") or "常规"}
            src_list = [{"which": int(x.get("which") or 1), "label": x.get("label") or ""}
                        for x in (_src.get("instances") or [])]
        except Exception:
            pass
        return JSONResponse({"status": "success", "data": out,
                             "source": src_info, "sources": src_list})
    except Exception as e:
        return JSONResponse({"status": "error", "message": f"线路读取失败: {str(e)}"})


@router.post("/api/user/lines/test")
async def api_user_line_test(request: Request):
    try:
        if not _lines_ok(request):
            return JSONResponse({"status": "error", "message": "未登录"}, status_code=401)
        data = await request.json()
        idx = int((data or {}).get("index") or 0)
        routes = _member_routes(request)
        if idx < 0 or idx >= len(routes):
            return JSONResponse({"status": "error", "message": "线路不存在"})
        from app.services import bot_user as _bot_user
        ms = _bot_user._route_ping(routes[idx].get("url") or "")
        return JSONResponse({"status": "success", "index": idx, "ok": ms is not None, "ms": ms})
    except Exception as e:
        return JSONResponse({"status": "error", "message": f"测速失败: {str(e)}"})
