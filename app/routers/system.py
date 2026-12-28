from fastapi import APIRouter, Request
from app.schemas.models import SettingsModel
from app.core.config import cfg, save_config
from app.core.register_policy import open_reg_enabled
import requests

router = APIRouter()

@router.get("/api/settings")
def api_get_settings(request: Request):
    if not request.session.get("user"): return {"status": "error"}
    return {
        "status": "success",
        "data": {
            "server_type": cfg.get("server_type", "emby"), 
            "emby_host": cfg.get("emby_host"),
            "emby_api_key": cfg.get("emby_api_key"),
            "tmdb_api_key": cfg.get("tmdb_api_key"),
            "proxy_url": cfg.get("proxy_url"),
            "webhook_token": cfg.get("webhook_token", "embypulse"),
            "hidden_users": cfg.get("hidden_users") or [],
            "emby_public_url": cfg.get("emby_public_url", ""),
            "welcome_message": cfg.get("welcome_message", ""),
            "client_download_url": cfg.get("client_download_url", ""),
            "moviepilot_url": cfg.get("moviepilot_url", ""),
            "moviepilot_token": cfg.get("moviepilot_token", ""),
            "pulse_url": cfg.get("pulse_url", ""),
            "playback_data_mode": cfg.get("playback_data_mode", "sqlite"), # 🔥 就是这里之前少了个逗号
            "notify_user_login": cfg.get("notify_user_login", False),
            "notify_item_deleted": cfg.get("notify_item_deleted", False),
            "reg_limit": cfg.get("reg_limit", 0),
            "open_reg": 1 if open_reg_enabled() else 0,
            # 多 Emby：追新配置
            "emby2_host": cfg.get("emby2_host", ""),
            "emby2_api_key": cfg.get("emby2_api_key", ""),
            "emby2_public_url": cfg.get("emby2_public_url", ""),
            # 兼容旧配置值：旧版本默认名「第二台 Emby」统一按「追新」对外返回
            "emby2_label": (lambda _v: "追新" if _v in ("", "第二台 Emby", "第二台") else _v)(str(cfg.get("emby2_label") or "").strip()),
            "open_reg_emby_scope": cfg.get("open_reg_emby_scope", "both"),
        }
    }

@router.post("/api/settings")
def api_update_settings(data: SettingsModel, request: Request):
    if not request.session.get("user"): return {"status": "error"}
    
    server_type = getattr(data, "server_type", "emby")
    url = f"{data.emby_host}/System/Info" if server_type == "jellyfin" else f"{data.emby_host}/emby/System/Info"
    headers = {"Authorization": f'MediaBrowser Token="{data.emby_api_key}"'} if server_type == "jellyfin" else {"X-Emby-Token": data.emby_api_key}
    
    try:
        res = requests.get(url, headers=headers, timeout=5)
        if res.status_code != 200:
            return {"status": "error", "message": "无法连接媒体服务器，请检查地址或 API Key"}
    except:
        return {"status": "error", "message": "服务器地址无法访问"}

    cfg["server_type"] = server_type
    cfg["emby_host"] = data.emby_host
    cfg["emby_api_key"] = data.emby_api_key
    cfg["tmdb_api_key"] = data.tmdb_api_key
    cfg["proxy_url"] = data.proxy_url
    cfg["webhook_token"] = data.webhook_token
    cfg["hidden_users"] = data.hidden_users
    cfg["emby_public_url"] = data.emby_public_url
    cfg["welcome_message"] = data.welcome_message
    cfg["client_download_url"] = data.client_download_url
    cfg["moviepilot_url"] = data.moviepilot_url
    cfg["moviepilot_token"] = data.moviepilot_token
    cfg["pulse_url"] = data.pulse_url
    cfg["playback_data_mode"] = getattr(data, "playback_data_mode", "sqlite")
    cfg["notify_user_login"] = getattr(data, "notify_user_login", False)
    cfg["notify_item_deleted"] = getattr(data, "notify_item_deleted", False)
    cfg["reg_limit"] = getattr(data, "reg_limit", 0) or 0
    cfg["open_reg"] = 1 if getattr(data, "open_reg", 0) else 0

    # ===== 多 Emby：追新 Emby 配置（非必填；填了就校验连通性，留空表示停用追新）=====
    e2_host = (getattr(data, "emby2_host", "") or "").strip().rstrip('/')
    e2_key = (getattr(data, "emby2_api_key", "") or "").strip()
    if e2_host and e2_key:
        try:
            from app.core import emby_multi as _em
            r2 = requests.get(
                f"{e2_host}/emby/System/Info",
                headers={"X-Emby-Token": e2_key},
                timeout=5,
            )
            if r2.status_code != 200:
                return {"status": "error", "message": "追新 Emby 无法连接，请检查地址或 API Key"}
        except Exception:
            return {"status": "error", "message": "追新 Emby 服务器地址无法访问"}
    elif e2_host or e2_key:
        return {"status": "error", "message": "追新 Emby 需同时填写 Host 与 API Key（或两项都留空停用）"}
    cfg["emby2_host"] = e2_host
    cfg["emby2_api_key"] = e2_key
    cfg["emby2_public_url"] = (getattr(data, "emby2_public_url", "") or "").strip().rstrip('/')
    _lbl = (getattr(data, "emby2_label", "") or "").strip()
    # 兼容旧配置值：留空或仍是旧默认名「第二台 Emby」时落成「追新」
    cfg["emby2_label"] = "追新" if _lbl in ("", "第二台 Emby", "第二台") else _lbl
    _sc = str(getattr(data, "open_reg_emby_scope", "both") or "both").strip().lower()
    if _sc not in ("1", "2", "both"):
        _sc = "both"
    if _sc in ("2", "both") and not (e2_host and e2_key):
        _sc = "1"
    cfg["open_reg_emby_scope"] = _sc

    save_config()
    # 追新连接信息变化后清掉用户缓存，保证后续列表 / 状态立即按新配置生效
    try:
        from app.core import users_cache as _uc
        _uc.invalidate()
    except Exception:
        pass

    return {"status": "success", "message": "配置已保存"}

@router.post("/api/settings/test_tmdb")
def api_test_tmdb(request: Request):
    if not request.session.get("user"): return {"status": "error"}
    tmdb_key = cfg.get("tmdb_api_key")
    proxy = cfg.get("proxy_url")
    if not tmdb_key: return {"status": "error", "message": "未配置 TMDB API Key"}
    try:
        proxies = {"http": proxy, "https": proxy} if proxy else None
        url = f"https://api.themoviedb.org/3/authentication/token/new?api_key={tmdb_key}"
        res = requests.get(url, proxies=proxies, timeout=10)
        if res.status_code == 200: return {"status": "success", "message": "TMDB 连接成功"}
        return {"status": "error", "message": f"连接失败: {res.status_code}"}
    except Exception as e: return {"status": "error", "message": str(e)}

@router.post("/api/settings/test_mp")
async def test_moviepilot(request: Request):
    if not request.session.get("user"): return {"status": "error", "message": "权限不足"}
    data = await request.json()
    mp_url = data.get("mp_url", "").strip().rstrip('/')
    mp_token = data.get("mp_token", "").strip().strip("'\"")
    if not mp_url or not mp_token: return {"status": "error", "message": "请填写 MoviePilot 信息"}
    try:
        res = requests.get(f"{mp_url}/api/v1/site/", headers={"X-API-KEY": mp_token, "User-Agent": "Mozilla/5.0"}, timeout=8)
        if res.status_code == 200: return {"status": "success", "message": "🎉 MoviePilot 连通测试成功！"}
        elif res.status_code in [401, 403]: return {"status": "error", "message": "❌ Token 认证失败"}
        else: return {"status": "success", "message": f"⚠️ 服务器连通(状态码: {res.status_code})"}
    except: return {"status": "error", "message": f"❌ 无法连接到 MoviePilot"}

@router.post("/api/settings/fix_db")
def api_fix_db(request: Request):
    if not request.session.get("user"): return {"status": "error"}
    from app.core.database import DB_PATH
    import sqlite3
    import os
    if not os.path.exists(DB_PATH): return {"status": "error", "message": "数据库不存在"}
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        c = conn.cursor()
        results = []

        try: c.execute("SELECT 1 FROM PlaybackActivity LIMIT 1")
        except sqlite3.OperationalError:
            c.execute('''CREATE TABLE IF NOT EXISTS PlaybackActivity (Id INTEGER PRIMARY KEY AUTOINCREMENT, UserId TEXT, UserName TEXT, ItemId TEXT, ItemName TEXT, PlayDuration INTEGER, DateCreated DATETIME DEFAULT CURRENT_TIMESTAMP, Client TEXT, DeviceName TEXT)''')
            results.append("已修复: 播放活动主表")

        try: c.execute("SELECT 1 FROM users_meta LIMIT 1")
        except sqlite3.OperationalError:
            c.execute('''CREATE TABLE IF NOT EXISTS users_meta (user_id TEXT PRIMARY KEY, expire_date TEXT, note TEXT, created_at TEXT)''')
            results.append("已修复: 用户元数据表")

        try: 
            c.execute("SELECT 1 FROM invitations LIMIT 1")
            try: c.execute("SELECT template_user_id FROM invitations LIMIT 1")
            except sqlite3.OperationalError:
                c.execute("ALTER TABLE invitations ADD COLUMN template_user_id TEXT")
                results.append("已升级: 邀请码模板字段")
        except sqlite3.OperationalError:
            c.execute('''CREATE TABLE IF NOT EXISTS invitations (code TEXT PRIMARY KEY, days INTEGER, used_count INTEGER DEFAULT 0, max_uses INTEGER DEFAULT 1, created_at TEXT, used_at DATETIME, used_by TEXT, status INTEGER DEFAULT 0, template_user_id TEXT)''')
            results.append("已修复: 邀请码表")

        try: c.execute("SELECT 1 FROM tv_calendar_cache LIMIT 1")
        except sqlite3.OperationalError:
            c.execute('''CREATE TABLE IF NOT EXISTS tv_calendar_cache (id TEXT PRIMARY KEY, series_id TEXT, season INTEGER, episode INTEGER, air_date TEXT, status TEXT, data_json TEXT)''')
            results.append("已修复: 追剧日历缓存表")

        try: c.execute("SELECT 1 FROM media_requests LIMIT 1")
        except sqlite3.OperationalError:
            c.execute('''CREATE TABLE IF NOT EXISTS media_requests (tmdb_id INTEGER, media_type TEXT, title TEXT, year TEXT, poster_path TEXT, status INTEGER DEFAULT 0, season INTEGER DEFAULT 0, reject_reason TEXT, created_at DATETIME DEFAULT CURRENT_TIMESTAMP, updated_at DATETIME DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (tmdb_id, season))''')
            results.append("已修复: 求片主表")

        try: c.execute("SELECT 1 FROM request_users LIMIT 1")
        except sqlite3.OperationalError:
            c.execute('''CREATE TABLE IF NOT EXISTS request_users (id INTEGER PRIMARY KEY AUTOINCREMENT, tmdb_id INTEGER, user_id TEXT, username TEXT, season INTEGER DEFAULT 0, requested_at DATETIME DEFAULT CURRENT_TIMESTAMP, UNIQUE(tmdb_id, user_id, season))''')
            results.append("已修复: 求片关联表")

        try: c.execute("SELECT 1 FROM insight_ignores LIMIT 1")
        except sqlite3.OperationalError:
            c.execute('''CREATE TABLE IF NOT EXISTS insight_ignores (item_id TEXT PRIMARY KEY, item_name TEXT, ignored_at DATETIME DEFAULT CURRENT_TIMESTAMP)''')
            results.append("已修复: 盘点忽略表")

        try: c.execute("SELECT 1 FROM gap_records LIMIT 1")
        except sqlite3.OperationalError:
            c.execute('''CREATE TABLE IF NOT EXISTS gap_records (id INTEGER PRIMARY KEY AUTOINCREMENT, series_id TEXT, series_name TEXT, season_number INTEGER, episode_number INTEGER, status INTEGER DEFAULT 0, created_at DATETIME DEFAULT CURRENT_TIMESTAMP, UNIQUE(series_id, season_number, episode_number))''')
            results.append("已修复: 缺集记录表")

        conn.commit()
        conn.close()
        
        return {"status": "success", "message": f"修复完成: {', '.join(results)}" if results else "数据库8大核心表结构完整健康，无需修复！"}
    except Exception as e: 
        return {"status": "error", "message": f"修复严重错误: {e}"}