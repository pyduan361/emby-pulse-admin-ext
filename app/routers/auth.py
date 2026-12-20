import sqlite3
import requests
import datetime
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse
from app.core.config import cfg
from app.core.database import DB_PATH, query_db
from app.core import guard
from app.core.password_policy import check_password
from app.core.register_policy import (
    REGISTER_CLOSED_MSG,
    REGISTER_QUOTA_FULL_MSG,
    registration_open,
    open_days,
    open_registration_full,
)
from app.schemas.models import LoginModel, UserRegisterModel

router = APIRouter()

def ensure_invitations_schema():
    try:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("PRAGMA table_info(invitations)")
        cols = [col[1] for col in c.fetchall()]
        if cols:
            if 'used_count' not in cols: c.execute("ALTER TABLE invitations ADD COLUMN used_count INTEGER DEFAULT 0")
            if 'max_uses' not in cols: c.execute("ALTER TABLE invitations ADD COLUMN max_uses INTEGER DEFAULT 1")
            if 'used_by' not in cols: c.execute("ALTER TABLE invitations ADD COLUMN used_by TEXT")
            if 'used_at' not in cols: c.execute("ALTER TABLE invitations ADD COLUMN used_at DATETIME")
            if 'status' not in cols: c.execute("ALTER TABLE invitations ADD COLUMN status INTEGER DEFAULT 0")
            if 'template_user_id' not in cols: c.execute("ALTER TABLE invitations ADD COLUMN template_user_id TEXT")
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Upgrade invitations table error: {e}")

ensure_invitations_schema()


def _inv_get(invite, key, default=None):
    """读取邀请码行字段：兼容 sqlite3.Row 与 dict。"""
    if invite is None:
        return default
    try:
        keys = invite.keys() if hasattr(invite, "keys") else []
        if key in keys:
            v = invite[key]
            return default if v is None else v
    except Exception:
        pass
    return default


def lookup_invite(code):
    """邀请码统一校验（网页注册 / 邀请链接 / 校验接口共用同一口径）。

    返回 (invite, error_message)：
    - 空码：`请输入邀请码`
    - 不存在：`无效的邀请码`
    - 已用尽/已使用：`邀请码已被使用或超过最大次数`
    - 已停用（status=2）：`邀请码已被停用`
    """
    raw = (code or "").strip()
    if not raw:
        return None, "请输入邀请码"
    invite = query_db("SELECT * FROM invitations WHERE code = ?", (raw,), one=True)
    if not invite and raw.upper() != raw:
        # 用户输入小写也能匹配大写邀请码
        invite = query_db("SELECT * FROM invitations WHERE code = ?", (raw.upper(),), one=True)
    if not invite:
        return None, "无效的邀请码"
    try:
        used_count = int(_inv_get(invite, "used_count", 0) or 0)
    except (TypeError, ValueError):
        used_count = 0
    try:
        max_uses = int(_inv_get(invite, "max_uses", 1) or 1)
    except (TypeError, ValueError):
        max_uses = 1
    if used_count >= max_uses:
        return None, "邀请码已被使用或超过最大次数"
    try:
        status = int(_inv_get(invite, "status", 0) or 0)
    except (TypeError, ValueError):
        status = 0
    if status == 2:
        return None, "邀请码已被停用"
    return invite, ""


@router.get("/api/invite/check")
async def api_invite_check(code: str = ""):
    """未登录可调用：校验邀请码是否可用，并返回有效期文案。"""
    invite, err = lookup_invite(code)
    if err:
        return JSONResponse(content={"status": "error", "message": err})
    try:
        days = int(_inv_get(invite, "days", 0) or 0)
    except (TypeError, ValueError):
        days = 0
    norm_code = str(_inv_get(invite, "code", "") or (code or "").strip())
    return JSONResponse(content={
        "status": "success",
        "code": norm_code,
        "days": days,
        "days_text": "永久" if days == -1 else f"{days} 天",
    })


@router.post("/api/register")
async def api_register(data: UserRegisterModel):
    try:
        # 密码强度先校验：给出即时反馈，也避免因为弱密码白跑一趟建号流程
        ok_pw, why_pw = check_password(data.password, data.username)
        if not ok_pw:
            return JSONResponse(content={"status": "error", "message": f"密码不符合要求：{why_pw}"})

        code = (data.code or "").strip()
        invite = None
        if code:
            # 邀请码注册：不受「普通注册入口」开关影响，未开放时仍可用有效邀请码完成注册
            invite, inv_err = lookup_invite(code)
            if inv_err:
                return JSONResponse(content={"status": "error", "message": inv_err})
            code = str(_inv_get(invite, "code", code) or code)
        else:
            # 普通注册（免邀请码）：只有管理员在后台开启注册入口（或限时注册进行中）才放行
            if not registration_open():
                return JSONResponse(content={"status": "error", "message": REGISTER_CLOSED_MSG})
            if open_registration_full():
                return JSONResponse(content={"status": "error", "message": REGISTER_QUOTA_FULL_MSG})

        host = cfg.get("emby_host"); key = cfg.get("emby_api_key")
        if not host or not key:
            return JSONResponse(content={"status": "error", "message": "系统未配置 Emby 连接"})

        res = requests.post(f"{host}/emby/Users/New?api_key={key}", json={"Name": data.username})
        if res.status_code != 200:
            return JSONResponse(content={"status": "error", "message": f"用户名可能已存在"})
        
        new_id = res.json()['Id']

        pwd_res = requests.post(f"{host}/emby/Users/{new_id}/Password?api_key={key}", json={"Id": new_id, "NewPw": data.password})
        if pwd_res.status_code not in [200, 204]:
            requests.delete(f"{host}/emby/Users/{new_id}?api_key={key}")
            return JSONResponse(content={"status": "error", "message": "密码设置失败"})

        p_res = requests.get(f"{host}/emby/Users/{new_id}?api_key={key}")
        policy = p_res.json().get('Policy', {}) if p_res.status_code == 200 else {}
        
        policy['IsDisabled'] = False
        policy['LoginAttemptsBeforeLockout'] = -1
        
        template_id = (invite['template_user_id'] if 'template_user_id' in invite.keys() else None) if invite is not None else None
        
        if template_id:
            try:
                src_res = requests.get(f"{host}/emby/Users/{template_id}?api_key={key}", timeout=5)
                if src_res.status_code == 200:
                    src_policy = src_res.json().get('Policy', {})
                    
                    policy['EnableAllFolders'] = src_policy.get('EnableAllFolders', True)
                    policy['EnabledFolders'] = src_policy.get('EnabledFolders', [])
                    policy['ExcludedSubFolders'] = src_policy.get('ExcludedSubFolders', [])
                    
                    # 🔥 同步所有连带的子权限
                    policy['EnableContentDownloading'] = src_policy.get('EnableContentDownloading', True)
                    policy['EnableSyncTranscoding'] = src_policy.get('EnableSyncTranscoding', True) 
                    
                    policy['EnableVideoPlaybackTranscoding'] = src_policy.get('EnableVideoPlaybackTranscoding', True)
                    policy['EnablePlaybackRemuxing'] = src_policy.get('EnablePlaybackRemuxing', True)
                    
                    policy['EnableAudioPlaybackTranscoding'] = src_policy.get('EnableAudioPlaybackTranscoding', True)
                    
                    if 'MaxParentalRating' in src_policy:
                        policy['MaxParentalRating'] = src_policy['MaxParentalRating']
            except: pass
            
        requests.post(f"{host}/emby/Users/{new_id}/Policy?api_key={key}", json=policy)

        expire_date = None
        inv_days = int(invite['days'] or 0) if invite is not None else open_days()
        if inv_days > 0:
            expire_dt = datetime.datetime.now() + datetime.timedelta(days=inv_days)
            expire_date = expire_dt.strftime("%Y-%m-%d")
            query_db("INSERT INTO users_meta (user_id, expire_date, created_at) VALUES (?, ?, ?)", 
                     (new_id, expire_date, datetime.datetime.now().isoformat()))
        else:
            # 永久邀请码（白名单卡）：不设到期日，并直接标记为 VIP / 白名单账号
            query_db(
                "INSERT INTO users_meta (user_id, expire_date, is_vip, created_at) VALUES (?, NULL, 1, ?)",
                (new_id, datetime.datetime.now().isoformat()),
            )

        if invite is not None:
            used_at = datetime.datetime.now().isoformat()
            query_db(
                "UPDATE invitations SET used_count = COALESCE(used_count, 0) + 1, used_by = ?, used_at = ?, status = 1 WHERE code = ?", 
                (data.username, used_at, code)
            )

        public_url = cfg.get("emby_public_url") or host 
        welcome_msg = cfg.get("welcome_message") or "请妥善保管您的账号密码。"

        return JSONResponse(content={
            "status": "success",
            "server_url": public_url,
            "welcome_message": welcome_msg
        })

    except Exception as e:
        return JSONResponse(content={"status": "error", "message": str(e)})


@router.post("/api/login")
async def api_login(data: LoginModel, request: Request):
    try:
        locked, remain = guard.is_locked(request, data.username)
        if locked:
            return JSONResponse(content={"status": "error", "message": f"尝试次数过多，请 {guard.describe(remain)}后再试"})

        host = cfg.get("emby_host")
        if not host: 
            return JSONResponse(content={"status": "error", "message": "请先在 config.yaml 配置 EMBY_HOST"})
            
        url = f"{host}/emby/Users/AuthenticateByName"
        payload = {"Username": data.username, "Pw": data.password}
        headers = {"X-Emby-Authorization": 'MediaBrowser Client="EmbyPulse", Device="Web", DeviceId="EmbyPulse", Version="1.0.0"'}
        
        res = requests.post(url, json=payload, headers=headers, timeout=10)
        
        if res.status_code == 200:
            j = res.json()
            user_info = j.get("User", {})
            uid = user_info.get("Id")
            uname = user_info.get("Name")
            img_tag = user_info.get("PrimaryImageTag") or ""
            is_admin = bool(user_info.get("Policy", {}).get("IsAdministrator", False))

            # 同一个入口：管理员进后台，普通会员进主面板的个人中心。
            # 管理员顺手把 req_user 也写进去，用自己的身份看个人中心时不用再登。
            if is_admin:
                request.session["user"] = {
                    "id": uid,
                    "name": uname,
                    "is_admin": True,
                    "server_id": j.get("ServerId"),
                    "PrimaryImageTag": img_tag,
                }
                request.session["req_user"] = {"Id": uid, "Name": uname, "PrimaryImageTag": img_tag}
            else:
                request.session.pop("user", None)
                request.session["req_user"] = {"Id": uid, "Name": uname, "PrimaryImageTag": img_tag}

            guard.record_success(request, data.username)
            # 登录拿到的是明文密码：若已是强密码，顺手清掉弱密码宽限记录（例如在别处改过了）
            try:
                ok_pw, _why = check_password(data.password, uname)
                if ok_pw:
                    from app.services import weak_pw_guard as _wpg
                    _wpg.clear_weak(uid, "web_login_strong")
            except Exception:
                pass
            return JSONResponse(content={
                "status": "success",
                "role": "admin" if is_admin else "member",
                "redirect": "/" if is_admin else "/me",
                "name": uname,
            })
        
        elif res.status_code == 401:
            guard.record_failure(request, data.username)
            return JSONResponse(content={"status": "error", "message": "账号或密码错误"})
        else: return JSONResponse(content={"status": "error", "message": f"Emby 连接失败: {res.status_code}"})
            
    except Exception as e: return JSONResponse(content={"status": "error", "message": f"登录异常: {str(e)}"})


@router.get("/api/session")
async def api_session(request: Request):
    """轻量会话探测：前端从 bfcache 返回已退出页面时用它确认登录态。"""
    user = request.session.get("user")
    req_user = request.session.get("req_user")
    if user:
        role = "admin"
    elif req_user:
        role = "member"
    else:
        return JSONResponse(
            {"status": "error", "message": "未登录"},
            status_code=401,
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse(
        {"status": "success", "role": role},
        headers={"Cache-Control": "no-store"},
    )


@router.get("/logout")
async def api_logout(request: Request):
    request.session.clear()
    resp = RedirectResponse("/login", status_code=302)
    # 退出后禁止浏览器缓存回退页/复用旧页面
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    return resp