import os
import sqlite3
import requests
import datetime
import json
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
        conn = sqlite3.connect(DB_PATH, timeout=15)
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
    if not invite:
        # 邀请码统一按小写 hex 存储；用户大小写混输/全大写也要能匹配
        for variant in (raw.lower(), raw.upper()):
            if variant != raw:
                invite = query_db("SELECT * FROM invitations WHERE code = ?", (variant,), one=True)
                if invite:
                    break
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
    scope = str(_inv_get(invite, "emby_scope", "1") or "1").strip() or "1"
    try:
        from app.core.emby_multi import emby2_configured
        has_second = emby2_configured()
    except Exception:
        has_second = False
    return JSONResponse(content={
        "status": "success",
        "code": norm_code,
        "days": days,
        "days_text": "永久" if days == -1 else f"{days} 天",
        "emby_scope": scope,
        "scope_text": _scope_label(scope, has_second),
    })


def _scope_label(scope: str, has_second: bool = True) -> str:
    s = str(scope or "1").strip().lower()
    if s == "both":
        return "常规 + 追新（同名账号）" if has_second else "常规账号"
    if s == "2":
        # 仅追新的范围在追新未配置时不能悄悄改写成常规，文案直接标明未启用
        return "追新账号" if has_second else "追新（未启用）"
    return "常规账号"


def _register_targets(scope: str, has_second: bool):
    """把注册范围换算成实际要建号的 Emby 列表，返回 (targets, err)。

    - both 且追新未配置：等价于单台，只在常规建号（合理降级）
    - 2（仅追新）且追新未配置：拒绝，不能把用户悄悄建到常规上
    """
    s = str(scope or "1").strip().lower()
    if s not in ("1", "2", "both"):
        s = "1"
    if s == "2" and not has_second:
        return [], "追新 Emby 当前未启用，无法按「仅追新」的范围注册，请联系管理员"
    if s == "both":
        return ([1, 2] if has_second else [1]), ""
    return ([2] if s == "2" else [1]), ""


def _public_routes_json(fallback_host: str = "") -> str:
    """注册成功后回给前端的「可访问节点」JSON 串。

    历史坑：后台节点列表里会留一条 url 为空的占位行（比如
    `[{"name":"极速主线路","url":"","is_main":true}]`），原样透出去后前端
    会把它渲染成一行「名字有、地址空」的条目，用户看到的注册成功页就像
    「不显示地址」。这里把没有 url 的节点全部丢掉，实在一个都没有才回退
    到 emby_host，保证前端拿到的每一条都能真的连上。
    """
    raw = cfg.get("emby_public_url") or ""
    out = []
    try:
        routes = json.loads(raw)
        if isinstance(routes, list):
            for r in routes:
                if not isinstance(r, dict):
                    continue
                url = str(r.get("url") or "").strip().rstrip("/")
                if not url:
                    continue
                out.append({
                    "name": str(r.get("name") or "").strip() or "访问节点",
                    "url": url,
                    "is_main": bool(r.get("is_main")),
                })
    except Exception:
        single = str(raw or "").strip().rstrip("/")
        if single.startswith("http"):
            out = [{"name": "默认推荐节点", "url": single, "is_main": True}]
    if not out:
        fb = str(fallback_host or "").strip().rstrip("/")
        if fb:
            out = [{"name": "默认推荐节点", "url": fb, "is_main": True}]
    # 保证只有一条「极速推荐」标记
    seen_main = False
    for r in out:
        if r["is_main"] and not seen_main:
            seen_main = True
        else:
            r["is_main"] = False
    if out and not seen_main:
        out[0]["is_main"] = True
    return json.dumps(out, ensure_ascii=False)


def _avatars_of(host: str, key: str, uid: str):
    """取某台 Emby 用户头像字节，失败返回 (None, '')。"""
    try:
        r = requests.get(
            f"{host}/emby/Users/{uid}/Images/Primary",
            params={"quality": 82, "maxHeight": 160, "maxWidth": 160, "api_key": key},
            timeout=6,
        )
        if r.status_code == 200 and r.content:
            ct = r.headers.get("Content-Type", "image/jpeg") or "image/jpeg"
            return r.content, ct
    except Exception:
        pass
    return None, ""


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

        # ===== 多 Emby：注册到哪几台（邀请码指定；无邀请码走开放注册默认值）=====
        from app.core import emby_multi as _em
        if invite is not None:
            scope = str(_inv_get(invite, "emby_scope", "1") or "1").strip().lower()
        else:
            scope = str(cfg.get("open_reg_emby_scope", "both") or "both").strip().lower()
        has_emby2 = _em.emby2_configured()
        # both 在追新未配置时降级为常规；仅追新（2）未配置时明确报错，不暗中改落到常规
        targets, scope_err = _register_targets(scope, has_emby2)
        if scope_err:
            return JSONResponse(content={"status": "error", "message": scope_err})

        # ===== 查重 + 建号 + 写映射串行执行：防止并发注册在两台各建出同名账号 =====
        with _em.NAME_LOCK:
            # ===== 用户名查重：不能与任意一台 Emby 或面板已有用户重复 =====
            taken = _em.lookup_name_exists(data.username, check_emby2=has_emby2, q=query_db)
            taken_msg = _em.name_conflict_message(taken)
            if taken_msg:
                return JSONResponse(content={"status": "error", "message": taken_msg})

            template_id = _inv_get(invite, "template_user_id", None) if invite is not None else None

            # ===== 按范围逐台建号（两台时同名创建）；任一台失败则回滚已建账号 =====
            created = []   # [(which, uid)]
            for which in targets:
                tpl_policy = None
                try:
                    if template_id:
                        tpl_policy = _em.fetch_template_policy(which, template_id)
                except Exception:
                    tpl_policy = None
                policy = _em.build_register_policy(tpl_policy)
                ok, res_id, code_status = _em._create_user_on(which, data.username, password=data.password, policy=policy)
                if not ok:
                    # 建号失败：回滚此前已创建的账号
                    for w_done, u_done in created:
                        _em._delete_user_on(w_done, u_done)
                    if str(res_id) == "exists":
                        return JSONResponse(content={"status": "error", "message": "用户名已被使用"})
                    return JSONResponse(content={"status": "error", "message": f"用户名可能已存在" if code_status == 400 else str(res_id)})
                created.append((which, res_id))

            # ===== 记录同名映射：常规 Id 为面板主键；只有追新时也以该 Id 为主键 =====
            e1_id = next((u for w, u in created if w == 1), "")
            e2_id = next((u for w, u in created if w == 2), "")
            primary_id = e1_id or e2_id
            _em._save_link(data.username, emby1_id=e1_id or None, emby2_id=e2_id or None, primary_id=primary_id, q=query_db)

        # ===== 写面板权益：常规 / 追新各存一份（两台数据完全分开）=====
        expire_date = None
        inv_days = int(invite['days'] or 0) if invite is not None else open_days()
        target_uids = [x for x in (e1_id, e2_id) if x] or [primary_id]
        if inv_days > 0:
            expire_dt = datetime.datetime.now() + datetime.timedelta(days=inv_days)
            expire_date = expire_dt.strftime("%Y-%m-%d")
            for _uid_r in target_uids:
                query_db("INSERT OR IGNORE INTO users_meta (user_id, expire_date, created_at) VALUES (?, ?, ?)",
                         (_uid_r, expire_date, datetime.datetime.now().isoformat()))
        else:
            # 永久邀请码（白名单卡）：不设到期日，并直接标记为 VIP / 白名单账号
            for _uid_r in target_uids:
                query_db(
                    "INSERT OR IGNORE INTO users_meta (user_id, expire_date, is_vip, created_at) VALUES (?, NULL, 1, ?)",
                    (_uid_r, datetime.datetime.now().isoformat()),
                )

        if invite is not None:
            used_at = datetime.datetime.now().isoformat()
            query_db(
                "UPDATE invitations SET used_count = COALESCE(used_count, 0) + 1, used_by = ?, used_at = ?, status = 1 WHERE code = ?",
                (data.username, used_at, code)
            )

        # 两台都创建时，把头像从常规同步到追新（保持同名账号资料一致）
        if e1_id and e2_id:
            try:
                h1, k1 = _em.raw_host_key(1)
                img, ct = _avatars_of(h1, k1, e1_id)
                if img:
                    _em._copy_avatar_on(2, e2_id, img, ct)
            except Exception:
                pass

        public_url = _public_routes_json(host)
        welcome_msg = cfg.get("welcome_message") or "请妥善保管您的账号密码。"

        return JSONResponse(content={
            "status": "success",
            "server_url": public_url,
            "welcome_message": welcome_msg,
            "emby_scope": scope,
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

        # ===== 多 Emby 登录：先常规，401 再尝试追新（已配置时）=====
        from app.core import emby_multi as _em
        headers = {"X-Emby-Authorization": 'MediaBrowser Client="EmbyPulse", Device="Web", DeviceId="EmbyPulse", Version="1.0.0"'}
        login_targets = [1]
        if _em.emby2_configured():
            login_targets.append(2)

        last_status = 0
        for which in login_targets:
            if which == 1:
                url = f"{host}/emby/Users/AuthenticateByName"
                res = requests.post(url, json={"Username": data.username, "Pw": data.password}, headers=headers, timeout=10)
            else:
                res = None
                try:
                    from app.core.media_adapter import media_api2
                    res = media_api2.post("/Users/AuthenticateByName",
                                          json={"Username": data.username, "Pw": data.password},
                                          headers=headers, timeout=10)
                except Exception:
                    res = None
                if res is None:
                    continue
            if res.status_code == 200:
                j = res.json()
                user_info = j.get("User", {})
                uid = user_info.get("Id")
                uname = user_info.get("Name")
                img_tag = user_info.get("PrimaryImageTag") or ""
                is_admin = bool(user_info.get("Policy", {}).get("IsAdministrator", False))
                if is_admin and which == 2:
                    # 追新台的管理员标记不可单独采信：必须在常规台同名账号也是管理员。
                    # 追新台曾把全部普通账号标成管理员，若直接信它，普通用户会以
                    # 「用追新账号登录」的方式拿到面板后台权限。
                    try:
                        from app.core import emby_multi as _emx
                        is_admin = _emx.primary_admin_by_name(uname)
                    except Exception:
                        is_admin = False

                # 同一个入口：管理员进后台，普通会员进主面板的个人中心。
                # 管理员顺手把 req_user 也写进去，用自己的身份看个人中心时不用再登。
                # 多 Emby：追新登录拿到的 Id 归一到面板规范主键（常规同名 Id），
                # 这样 users_meta 权益 / 积分 / 求片额度只存一份也能对上。
                canon_uid = uid
                try:
                    canon_uid = _em.canonical_uid(uid, uname, q=query_db) or uid
                except Exception:
                    canon_uid = uid
                # 重新登录：个人中心默认回到登录所在那台 Emby
                try: request.session.pop("member_src", None)
                except Exception: pass
                if is_admin:
                    request.session["user"] = {
                        "id": canon_uid,
                        "name": uname,
                        "is_admin": True,
                        "server_id": j.get("ServerId"),
                        "PrimaryImageTag": img_tag,
                    }
                    request.session["req_user"] = {"Id": canon_uid, "Name": uname, "PrimaryImageTag": img_tag,
                                                   "EmbyInstance": which, "EmbyRawId": uid}
                else:
                    request.session.pop("user", None)
                    request.session["req_user"] = {"Id": canon_uid, "Name": uname, "PrimaryImageTag": img_tag,
                                                   "EmbyInstance": which, "EmbyRawId": uid}

                # 个人数据按来源 Emby 原始用户 Id 各存一份：登录时保证当前来源的行存在
                try:
                    from app.core import personal as _pm
                    _pm.ensure_row(uid, canonical=canon_uid, q=query_db)
                except Exception:
                    pass
                guard.record_success(request, data.username)
                # 登录拿到的是明文密码：若已是强密码，顺手清掉弱密码宽限记录（例如在别处改过了）
                # 弱密码记录按规范主键（常规台 Id）存，追新台登录的原始 Id 也要一起清，避免漏清
                try:
                    ok_pw, _why = check_password(data.password, uname)
                    if ok_pw:
                        from app.services import weak_pw_guard as _wpg
                        _wpg.clear_weak(canon_uid or uid, "web_login_strong")
                        if uid and str(uid) != str(canon_uid):
                            _wpg.clear_weak(uid, "web_login_strong")
                except Exception:
                    pass
                return JSONResponse(content={
                    "status": "success",
                    "role": "admin" if is_admin else "member",
                    "redirect": "/" if is_admin else "/me",
                    "name": uname,
                })
            last_status = res.status_code
            if res.status_code != 401:
                return JSONResponse(content={"status": "error", "message": f"Emby 连接失败: {res.status_code}"})

        if last_status == 401:
            guard.record_failure(request, data.username)
            return JSONResponse(content={"status": "error", "message": "账号或密码错误"})
        return JSONResponse(content={"status": "error", "message": f"Emby 连接失败: {last_status}"})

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
        {"status": "success", "role": role, "version": os.environ.get("APP_VERSION", "1.2.0.Dev")},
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