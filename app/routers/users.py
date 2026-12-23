from fastapi import APIRouter, Request, Response, UploadFile, File, Form
from pydantic import BaseModel
from typing import Optional, List
from app.core.config import cfg
from app.core.database import query_db, DB_PATH, add_sys_notification
import os
from app.core.media_adapter import media_api
from app.core.users_cache import get_users, invalidate as invalidate_users
import requests
import re
import datetime
import secrets
import base64
import logging
import threading
import time

router = APIRouter()

# /api/users 合并结果短缓存（30s）：历史页筛选下拉用
_USERS_LIST_CACHE = {"at": 0.0, "data": None}
logger = logging.getLogger("uvicorn")

# 🔥 自动无损升级数据库，确保有 remark 字段
try:
    query_db("ALTER TABLE users_meta ADD COLUMN remark TEXT DEFAULT ''")
    logging.getLogger("uvicorn").info("✅ 数据库无损升级：已成功添加用户备注(remark)字段")
except Exception:
    pass

# 🔥 求片额度字段：-1 = 不限（默认），>=0 = 剩余可求片次数
try:
    query_db("ALTER TABLE users_meta ADD COLUMN req_quota INTEGER DEFAULT -1")
    logging.getLogger("uvicorn").info("✅ 数据库无损升级：已成功添加求片额度(req_quota)字段")
except Exception:
    pass

# ==========================================
# 🔥 重新定义全部数据接收模型 (脱离外部模型，防止 422 和 AttributeError 报错)
# ==========================================
class UserUpdateModelEx(BaseModel):
    user_id: str
    is_disabled: bool = False
    expire_date: Optional[str] = None
    password: Optional[str] = None
    enable_all_folders: bool = True
    enabled_folders: List[str] = []
    excluded_sub_folders: List[str] = []
    enable_downloading: bool = True
    enable_video_transcoding: bool = True
    enable_audio_transcoding: bool = True
    max_parental_rating: Optional[int] = None
    max_concurrent: Optional[int] = None
    is_vip: bool = False
    remark: Optional[str] = ""
    apply_template_id: Optional[str] = None
    copy_library: bool = True
    copy_policy: bool = True
    copy_parental: bool = True
    # ===== 对标 FlixPilot：求片额度 / 赠送茉莉币 / Emby 细项权限 =====
    req_quota: Optional[int] = None
    gift_points: Optional[int] = None
    enable_media_playback: Optional[bool] = None
    enable_playback_remuxing: Optional[bool] = None
    simultaneous_stream_limit: Optional[int] = None
    enable_subtitle_downloading: Optional[bool] = None
    enable_subtitle_management: Optional[bool] = None
    enable_content_deletion: Optional[bool] = None
    enable_media_conversion: Optional[bool] = None
    enable_live_tv: Optional[bool] = None
    enable_live_tv_management: Optional[bool] = None
    enable_remote_access: Optional[bool] = None
    enable_remote_control_of_other_users: Optional[bool] = None
    enable_shared_device_control: Optional[bool] = None
    allow_camera_upload: Optional[bool] = None
    enable_sync_transcoding: Optional[bool] = None
    is_hidden: Optional[bool] = None
    is_hidden_remotely: Optional[bool] = None
    enable_all_devices: Optional[bool] = None
    blocked_tags: Optional[str] = None

class NewUserModelEx(BaseModel):
    name: str
    password: Optional[str] = None
    expire_date: Optional[str] = None
    template_user_id: Optional[str] = None
    copy_library: bool = True
    copy_policy: bool = True
    copy_parental: bool = True
    max_concurrent: Optional[int] = None
    is_vip: bool = False
    remark: Optional[str] = ""

class InviteGenModelLocal(BaseModel):
    days: int
    count: Optional[int] = 1
    template_user_id: Optional[str] = None

class BatchActionModelLocal(BaseModel):
    user_ids: List[str]
    action: str
    value: Optional[str] = None
    copy_library: Optional[bool] = True
    copy_policy: Optional[bool] = True
    copy_parental: Optional[bool] = True

class InviteBatchModelLocal(BaseModel):
    codes: List[str]
    action: str

# ==========================================
# 🔥 核心引擎：全量策略快照克隆器
# ==========================================
# 修复2: 移除了 'IsHidden' (隐藏用户)，允许它作为杂项策略被正常克隆！
DANGEROUS_POLICY_KEYS = {'IsAdministrator', 'IsDisabled', 'LoginAttemptsBeforeLockout'}
LIBRARY_POLICY_KEYS = {'EnableAllFolders', 'EnabledFolders', 'ExcludedSubFolders', 'BlockedMediaFolders', 'BlockedChannels', 'EnableAllChannels', 'EnabledChannels'}
PARENTAL_POLICY_KEYS = {'MaxParentalRating', 'BlockUnratedItems', 'BlockedTags', 'AllowedTags'}

def clone_policy(target_policy: dict, src_policy: dict, copy_lib: bool, copy_pol: bool, copy_par: bool):
    """深拷贝策略对象，支持分类映射。无需枚举，兼容未来所有 Emby 新权限字段！"""
    for k, v in src_policy.items():
        if k in DANGEROUS_POLICY_KEYS:
            continue
        is_lib = k in LIBRARY_POLICY_KEYS
        is_par = k in PARENTAL_POLICY_KEYS
        is_pol = not is_lib and not is_par  # 未知的新字段全部归入基础策略
        
        if (copy_lib and is_lib) or (copy_par and is_par) or (copy_pol and is_pol):
            target_policy[k] = v
    return target_policy

# 到期用户扫描原本在 /api/manage/users 的请求里同步跑：每个到期账号要 1~2 次
# 上游往返，过期用户一多列表接口就被拖到 3s+。改成后台线程 + 5 分钟节流。
_EXPIRED_LOCK = threading.Lock()
_EXPIRED_STATE = {"last": 0.0, "running": False}
_EXPIRED_GAP = 300.0


def check_expired_users(force: bool = False):
    now = time.time()
    with _EXPIRED_LOCK:
        if not force and now - _EXPIRED_STATE["last"] < _EXPIRED_GAP:
            return
        if _EXPIRED_STATE["running"]:
            return
        _EXPIRED_STATE["last"] = now
        _EXPIRED_STATE["running"] = True
    try:
        rows = query_db("SELECT user_id, expire_date FROM users_meta WHERE expire_date IS NOT NULL")
        if not rows: return
        now_str = datetime.datetime.now().strftime("%Y-%m-%d")
        for row in rows:
            if row['expire_date'] < now_str: 
                uid = row['user_id']
                try:
                    u_res = media_api.get(f"/Users/{uid}", timeout=5)
                    if u_res.status_code == 200:
                        user = u_res.json()
                        policy = user.get('Policy', {})
                        if not policy.get('IsDisabled', False):
                            policy['IsDisabled'] = True
                            media_api.post(f"/Users/{uid}/Policy", json=policy)
                except Exception as e: pass
    except Exception as e: pass
    finally:
        with _EXPIRED_LOCK:
            _EXPIRED_STATE["running"] = False


def _check_expired_async():
    """把到期扫描挪出请求路径。"""
    threading.Thread(target=check_expired_users, daemon=True, name="expired-scan").start()


# 上游 /Users 一次返回 1.7MB、约 1.9s，报表页也要用同一份数据。
# 缓存收拢到 app.core.users_cache（TTL + 后台刷新 + 旧值兜底），这里只做转发。
def _load_users():
    """返回 (用户列表, 错误信息)；命中缓存时不产生上游请求。"""
    return get_users()

@router.get("/api/manage/libraries")
def api_get_libraries(request: Request):
    if not request.session.get("user"): return {"status": "error"}
    try:
        res = media_api.get("/Library/VirtualFolders", timeout=5)
        if res.status_code == 200:
            libs = [{"Id": item["Guid"], "Name": item["Name"]} for item in res.json() if "Guid" in item]
            return {"status": "success", "data": libs}
        return {"status": "error", "message": "媒体服务器 API 返回异常"}
    except Exception as e: return {"status": "error", "message": str(e)}

@router.get("/api/manage/users")
def api_manage_users(request: Request):
    if not request.session.get("user"): return {"status": "error"}
    _check_expired_async()
    public_host = cfg.get("emby_public_host") or cfg.get("emby_host", "")
    if public_host.endswith('/'): public_host = public_host[:-1]
    
    try:
        emby_users, err = _load_users()
        if emby_users is None:
            return {"status": "error", "message": err or "媒体服务器无法连接"}
        
        meta_rows = query_db("SELECT * FROM users_meta")
        meta_map = {r['user_id']: dict(r) for r in meta_rows} if meta_rows else {}

        # TG 绑定 / 求片数：列表页要显示，顺手一次查出来
        tg_map = {}
        try:
            for r in query_db("SELECT chat_id, user_id, username, bound_at, tg_username, tg_first_name, tg_synced_at FROM tg_bindings") or []:
                tg_map[r["user_id"]] = dict(r)
        except Exception:
            pass
        req_map = {}
        try:
            for r in query_db("SELECT user_id, COUNT(*) AS n FROM request_users GROUP BY user_id") or []:
                req_map[r["user_id"]] = int(r["n"] or 0)
        except Exception:
            pass

        final_list = []
        for u in emby_users:
            uid = u['Id']
            meta = meta_map.get(uid, {})
            policy = u.get('Policy', {})
            tg = tg_map.get(uid, {})

            final_list.append({
                "Id": uid, "Name": u['Name'], "LastLoginDate": u.get('LastLoginDate'),
                "IsDisabled": policy.get('IsDisabled', False), "IsAdmin": policy.get('IsAdministrator', False),
                "ExpireDate": meta.get('expire_date'), "Note": meta.get('note'), "PrimaryImageTag": u.get('PrimaryImageTag'),
                "EnableAllFolders": policy.get('EnableAllFolders', True),
                "EnabledFolders": policy.get('EnabledFolders', []), "ExcludedSubFolders": policy.get('ExcludedSubFolders', []),
                "EnableDownloading": policy.get('EnableContentDownloading', True),
                "EnableVideoTranscoding": policy.get('EnableVideoPlaybackTranscoding', True),
                "EnableAudioTranscoding": policy.get('EnableAudioPlaybackTranscoding', True),
                "MaxParentalRating": policy.get('MaxParentalRating'),
                "MaxConcurrent": meta.get('max_concurrent'),
                "IsVIP": bool(meta.get('is_vip', 0)),
                "Remark": meta.get('remark', ''),
                "TgChatId": tg.get('chat_id'),
                # TgName 历史上是 Emby 用户名，保留不动；下面三个才是真 Telegram 资料
                "TgName": tg.get('username'),
                "TgUsername": tg.get('tg_username'),
                "TgFirstName": tg.get('tg_first_name'),
                "TgSyncedAt": tg.get('tg_synced_at'),
                "TgBoundAt": tg.get('bound_at'),
                "RequestCount": req_map.get(uid, 0),
                "ReqQuota": -1 if meta.get('req_quota') is None else int(meta.get('req_quota')),
                "CreatedAt": meta.get('created_at') or u.get('DateCreated'),
                "Points": meta.get('points', 0) or 0,
            })
        return {"status": "success", "data": final_list, "emby_url": public_host}
    except Exception as e: return {"status": "error", "message": str(e)}

@router.post("/api/manage/tg_sync")
def api_sync_tg_profiles(request: Request, force: bool = False):
    """回填沉默用户的 Telegram 用户名（给已经绑定、但很久没跟 bot 说过话的人用）。"""
    if not request.session.get("user"):
        return {"status": "error", "message": "无权访问"}
    try:
        from app.services.bot_user import sync_tg_usernames
        res = sync_tg_usernames(force=force)
        if not res.get("ok"):
            return {"status": "error", "message": res.get("msg") or "同步失败"}
        return {"status": "success", "data": res}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.get("/api/manage/user/{user_id}")
def api_get_single_user(user_id: str, request: Request):
    if not request.session.get("user"): return {"status": "error"}
    try:
        res = media_api.get(f"/Users/{user_id}", timeout=5)
        if res.status_code == 200:
            user_data = res.json()
            policy = user_data.get('Policy', {})
            meta_row = query_db("SELECT * FROM users_meta WHERE user_id = ?", (user_id,), one=True)
            
            def _pb(key, default=True):
                v = policy.get(key, default)
                return bool(v) if v is not None else bool(default)
            tags = policy.get('BlockedTags') or policy.get('AllowedTags') or []
            if isinstance(tags, str):
                tags = [x.strip() for x in re.split(r"[,，\s]+", tags) if x.strip()]
            return {
                "status": "success",
                "data": {
                    "Id": user_data['Id'], "Name": user_data['Name'],
                    "EnableAllFolders": policy.get('EnableAllFolders', True), "EnabledFolders": policy.get('EnabledFolders', []),
                    "ExcludedSubFolders": policy.get('ExcludedSubFolders', []),
                    "EnableDownloading": _pb('EnableContentDownloading', True),
                    "EnableVideoTranscoding": _pb('EnableVideoPlaybackTranscoding', True),
                    "EnableAudioTranscoding": _pb('EnableAudioPlaybackTranscoding', True),
                    "MaxParentalRating": policy.get('MaxParentalRating'),
                    "MaxConcurrent": meta_row['max_concurrent'] if meta_row else None,
                    "IsVIP": bool(meta_row['is_vip']) if meta_row and meta_row['is_vip'] else False,
                    "Remark": meta_row['remark'] if meta_row and 'remark' in meta_row.keys() else "",
                    "Points": int(meta_row['points'] or 0) if meta_row and 'points' in meta_row.keys() else 0,
                    "ReqQuota": (-1 if meta_row['req_quota'] is None else int(meta_row['req_quota'])) if meta_row and 'req_quota' in meta_row.keys() else -1,
                    # FlixPilot 对标的 Emby 细项权限
                    "EnableMediaPlayback": _pb('EnableMediaPlayback', True),
                    "EnablePlaybackRemuxing": _pb('EnablePlaybackRemuxing', False),
                    "SimultaneousStreamLimit": policy.get('SimultaneousStreamLimit'),
                    "EnableSubtitleDownloading": _pb('EnableSubtitleDownloading', False),
                    "EnableSubtitleManagement": _pb('EnableSubtitleManagement', False),
                    "EnableContentDeletion": _pb('EnableContentDeletion', False),
                    "EnableMediaConversion": _pb('EnableMediaConversion', False),
                    "EnableLiveTvAccess": _pb('EnableLiveTvAccess', True),
                    "EnableLiveTvManagement": _pb('EnableLiveTvManagement', False),
                    "EnableRemoteAccess": _pb('EnableRemoteAccess', True),
                    "EnableRemoteControlOfOtherUsers": _pb('EnableRemoteControlOfOtherUsers', False),
                    "EnableSharedDeviceControl": _pb('EnableSharedDeviceControl', False),
                    "AllowCameraUpload": _pb('AllowCameraUpload', False),
                    "EnableSyncTranscoding": _pb('EnableSyncTranscoding', False),
                    "IsHidden": _pb('IsHidden', False),
                    "IsHiddenRemotely": _pb('IsHiddenRemotely', False),
                    "EnableAllDevices": _pb('EnableAllDevices', True),
                    "BlockedTags": tags,
                }
            }
        return {"status": "error"}
    except: return {"status": "error"}

def _avatar_media_type(data: bytes) -> str:
    try:
        if data[:3] == b"GIF": return "image/gif"
        if data[:3] == b"\xff\xd8\xff": return "image/jpeg"
        if data[:8] == b"\x89PNG\r\n\x1a\n": return "image/png"
    except Exception:
        pass
    return "image/jpeg"


@router.get("/api/user/image/{user_id}")
def get_user_avatar(user_id: str, v: str = None):
    # 头像列表/个人中心最大只显示 64px：向 Emby 申请 160px 缩略图，并把结果按
    # PrimaryImageTag(v) 缓存到 data/avatar_cache，避免大动图/原图拖慢甚至超时导致空白。
    cache_dir = os.path.join(os.path.dirname(DB_PATH), "avatar_cache")
    safe_v = re.sub(r"[^a-zA-Z0-9_-]", "", str(v or ""))[:80]
    cache_path = os.path.join(cache_dir, f"av_{user_id}_{safe_v}.bin") if safe_v else None
    if cache_path:
        try:
            if os.path.exists(cache_path):
                data = open(cache_path, "rb").read()
                if data:
                    return Response(content=data, media_type=_avatar_media_type(data), headers={"Cache-Control": "public, max-age=86400"})
        except Exception:
            pass
    try:
        host = str(cfg.get("emby_host") or "").rstrip("/")
        key = cfg.get("emby_api_key")
        if not host or not key:
            return Response(status_code=404)
        res = requests.get(
            f"{host}/emby/Users/{user_id}/Images/Primary",
            params={"quality": 82, "maxHeight": 160, "maxWidth": 160, "api_key": key},
            timeout=8,
        )
        if res.status_code == 200:
            data = res.content or b""
            if data:
                if cache_path:
                    try:
                        os.makedirs(cache_dir, exist_ok=True)
                        f = open(cache_path, "wb")
                        f.write(data)
                        f.close()
                    except Exception:
                        pass
                return Response(content=data, media_type=_avatar_media_type(data), headers={"Cache-Control": "public, max-age=86400"})
        return Response(status_code=404)
    except Exception:
        return Response(status_code=404)

@router.post("/api/manage/user/image")
async def api_update_user_image(request: Request, user_id: str = Form(...), url: str = Form(None), file: UploadFile = File(None)):
    if not request.session.get("user"): return {"status": "error"}
    try:
        img_data = None; c_type = "image/png"
        if url:
            d_res = requests.get(url, timeout=10)
            if d_res.status_code == 200: 
                img_data = d_res.content
                c_type = d_res.headers.get('Content-Type', 'image/png')
        elif file:
            img_data = await file.read()
            c_type = file.content_type or "image/jpeg"
        if not img_data: return {"status": "error", "message": "无图片数据"}
        b64 = base64.b64encode(img_data)
        media_api.delete(f"/Users/{user_id}/Images/Primary")
        media_api.post(f"/Users/{user_id}/Images/Primary", data=b64, headers={"Content-Type": c_type})
        return {"status": "success"}
    except Exception as e: return {"status": "error", "message": str(e)}

@router.post("/api/manage/invite/gen")
def api_gen_invite(data: InviteGenModelLocal, request: Request):
    if not request.session.get("user"): return {"status": "error"}
    try:
        count = data.count if data.count and data.count > 0 else 1
        codes = []
        created_at = datetime.datetime.now().isoformat()
        for _ in range(count):
            code = secrets.token_hex(3)
            query_db("INSERT INTO invitations (code, days, created_at, template_user_id) VALUES (?, ?, ?, ?)", (code, data.days, created_at, data.template_user_id))
            codes.append(code)
        return {"status": "success", "codes": codes}
    except Exception as e: return {"status": "error", "message": str(e)}

@router.get("/api/manage/invites")
def api_get_invites(request: Request):
    if not request.session.get("user"): return {"status": "error"}
    try:
        rows = query_db("SELECT * FROM invitations ORDER BY created_at DESC")
        data = [dict(r) for r in rows] if rows else []
        return {"status": "success", "data": data}
    except Exception as e: return {"status": "error", "message": str(e)}

@router.post("/api/manage/invites/batch")
def api_manage_invites_batch(data: InviteBatchModelLocal, request: Request):
    if not request.session.get("user"): return {"status": "error"}
    try:
        if data.action == "delete":
            for code in data.codes: query_db("DELETE FROM invitations WHERE code = ?", (code,))
        return {"status": "success", "message": "删除成功"}
    except Exception as e: return {"status": "error", "message": str(e)}

@router.post("/api/manage/user/update")
def api_manage_user_update(data: UserUpdateModelEx, request: Request):
    if not request.session.get("user"): return {"status": "error"}
    try:
        if data.password:
            from app.core.password_policy import check_password
            ok_pw, why_pw = check_password(data.password)
            if not ok_pw:
                return {"status": "error", "message": "密码强度不足：" + why_pw}
        exist = query_db("SELECT * FROM users_meta WHERE user_id = ?", (data.user_id,), one=True)
        v_exp = data.expire_date if data.expire_date else None
        v_max = data.max_concurrent
        v_vip = 1 if data.is_vip else 0
        v_remark = data.remark if data.remark else ""
        
        queta_val = -1 if data.req_quota is None else max(-1, int(data.req_quota))
        if exist: 
            query_db("UPDATE users_meta SET expire_date = ?, max_concurrent = ?, is_vip = ?, remark = ? WHERE user_id = ?", (v_exp, v_max, v_vip, v_remark, data.user_id))
            if data.req_quota is not None:
                query_db("UPDATE users_meta SET req_quota = ? WHERE user_id = ?", (queta_val, data.user_id))
        else: 
            query_db("INSERT INTO users_meta (user_id, expire_date, max_concurrent, is_vip, remark, req_quota, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)", (data.user_id, v_exp, v_max, v_vip, v_remark, queta_val, datetime.datetime.now().isoformat()))
        
        if data.password:
            media_api.post(f"/Users/{data.user_id}/Password", json={"Id": data.user_id, "NewPw": data.password})
            try:
                from app.services import weak_pw_guard as _wpg
                _wpg.clear_weak(data.user_id, "admin_legacy_update")
            except Exception:
                pass

        p_res = media_api.get(f"/Users/{data.user_id}")
        uname = str(data.user_id)
        if p_res.status_code == 200:
            pj = p_res.json()
            uname = str(pj.get('Name') or data.user_id)
            p = pj.get('Policy', {})
            
            # 🔥 如果前端执行了“获取预设”，优先使用全量克隆覆盖一次底层属性
            if data.apply_template_id:
                src_res = media_api.get(f"/Users/{data.apply_template_id}", timeout=5)
                if src_res.status_code == 200:
                    src_policy = src_res.json().get('Policy', {})
                    p = clone_policy(p, src_policy, data.copy_library, data.copy_policy, data.copy_parental)

            # 再用前端手动修改的显性字段进行覆盖
            if data.is_disabled is not None:
                p['IsDisabled'] = data.is_disabled
                if not data.is_disabled: p['LoginAttemptsBeforeLockout'] = -1
            if data.enable_all_folders is not None:
                p['EnableAllFolders'] = bool(data.enable_all_folders)
                p['EnabledFolders'] = [str(x) for x in data.enabled_folders] if not p['EnableAllFolders'] and data.enabled_folders is not None else []
            if data.excluded_sub_folders is not None: p['ExcludedSubFolders'] = data.excluded_sub_folders
            if data.enable_downloading is not None: p['EnableContentDownloading'] = data.enable_downloading; p['EnableSyncTranscoding'] = data.enable_downloading 
            if data.enable_video_transcoding is not None: p['EnableVideoPlaybackTranscoding'] = data.enable_video_transcoding; p['EnablePlaybackRemuxing'] = data.enable_video_transcoding 
            if data.enable_audio_transcoding is not None: p['EnableAudioPlaybackTranscoding'] = data.enable_audio_transcoding
            if data.max_parental_rating is not None:
                if data.max_parental_rating == -1: p.pop('MaxParentalRating', None)
                else: p['MaxParentalRating'] = data.max_parental_rating

            # ===== FlixPilot 对标：Emby 细项权限字段（只在显式传入时覆盖，未传保持原策略） =====
            _extra = (
                ('enable_media_playback', 'EnableMediaPlayback'),
                ('enable_playback_remuxing', 'EnablePlaybackRemuxing'),
                ('enable_subtitle_downloading', 'EnableSubtitleDownloading'),
                ('enable_subtitle_management', 'EnableSubtitleManagement'),
                ('enable_content_deletion', 'EnableContentDeletion'),
                ('enable_media_conversion', 'EnableMediaConversion'),
                ('enable_live_tv', 'EnableLiveTvAccess'),
                ('enable_live_tv_management', 'EnableLiveTvManagement'),
                ('enable_remote_access', 'EnableRemoteAccess'),
                ('enable_remote_control_of_other_users', 'EnableRemoteControlOfOtherUsers'),
                ('enable_shared_device_control', 'EnableSharedDeviceControl'),
                ('allow_camera_upload', 'AllowCameraUpload'),
                ('enable_sync_transcoding', 'EnableSyncTranscoding'),
                ('is_hidden', 'IsHidden'),
                ('is_hidden_remotely', 'IsHiddenRemotely'),
                ('enable_all_devices', 'EnableAllDevices'),
            )
            for _attr, _pkey in _extra:
                _val = getattr(data, _attr, None)
                if _val is not None:
                    p[_pkey] = bool(_val)
            if data.simultaneous_stream_limit is not None:
                _lim = int(data.simultaneous_stream_limit)
                if _lim >= 0: p['SimultaneousStreamLimit'] = _lim
            if data.blocked_tags is not None:
                p['BlockedTags'] = [x.strip() for x in re.split(r"[,，\s]+", str(data.blocked_tags)) if x.strip()]

            # 🔥 修复3: 移除了所有 p.pop() 清理代码，确保已克隆的 BlockedTags 等属性不会被破坏删除！
            media_api.post(f"/Users/{data.user_id}/Policy", json=p)

        # ===== 保留会员赠送茉莉币（对标 FlixPilot 的“赠送爆米花（本次）”） =====
        if data.gift_points:
            try:
                g = int(data.gift_points)
            except Exception:
                g = 0
            if g != 0:
                pr = query_db("SELECT points FROM users_meta WHERE user_id = ?", (data.user_id,), one=True)
                cur_p = 0
                try: cur_p = int(pr['points'] or 0) if pr else 0
                except Exception: cur_p = 0
                new_p = max(0, cur_p + g)
                query_db("UPDATE users_meta SET points = ? WHERE user_id = ?", (new_p, data.user_id))
                try:
                    query_db("INSERT INTO point_logs (user_id, username, action, amount, balance) VALUES (?, ?, ?, ?, ?)",
                             (data.user_id, uname, "管理员赠送茉莉币" if g > 0 else "管理员扣减茉莉币", g, new_p))
                except Exception:
                    pass
                try:
                    add_sys_notification("points", "管理员调整了你的茉莉币",
                                         f"本次 {'+' if g > 0 else ''}{g} 茉莉币，当前余额 {new_p}。", "/me",
                                         user_id=data.user_id)
                except Exception:
                    pass

        invalidate_users()   # 策略/备注改完，用户列表与报表里的名字不能还是旧的
        return {"status": "success", "message": "用户信息已更新"}
    except Exception as e: return {"status": "error", "message": str(e)}

@router.post("/api/manage/user/new")
def api_manage_user_new(data: NewUserModelEx, request: Request):
    if not request.session.get("user"): return {"status": "error"}
    try:
        if data.password:
            from app.core.password_policy import check_password
            ok_pw, why_pw = check_password(data.password, data.name)
            if not ok_pw:
                return {"status": "error", "message": "密码强度不足：" + why_pw}
        res = media_api.post("/Users/New", json={"Name": data.name})
        if res.status_code != 200: return {"status": "error", "message": f"创建失败: {res.text}"}
        new_id = res.json()['Id']
        
        if data.password: media_api.post(f"/Users/{new_id}/Password", json={"Id": new_id, "NewPw": data.password})
        
        p = media_api.get(f"/Users/{new_id}").json().get('Policy', {})
        
        # 🔥 全量克隆继承
        if data.template_user_id:
            src = media_api.get(f"/Users/{data.template_user_id}").json().get('Policy', {})
            p = clone_policy(p, src, data.copy_library, data.copy_policy, data.copy_parental)
        else:
            # 清理默认脏属性
            for k in ['BlockedMediaFolders','BlockedChannels','EnableAllChannels','EnabledChannels']: p.pop(k, None)
            
        media_api.post(f"/Users/{new_id}/Policy", json=p)
        
        v_exp = data.expire_date if data.expire_date else None
        v_max = data.max_concurrent
        v_vip = 1 if data.is_vip else 0
        v_remark = data.remark if data.remark else ""
        query_db("INSERT INTO users_meta (user_id, expire_date, max_concurrent, is_vip, remark, created_at) VALUES (?, ?, ?, ?, ?, ?)", (new_id, v_exp, v_max, v_vip, v_remark, datetime.datetime.now().isoformat()))
        
        invalidate_users()   # 新建用户后列表要立刻能看到
        return {"status": "success", "message": "用户创建成功"}
    except Exception as e: return {"status": "error", "message": str(e)}

@router.delete("/api/manage/user/{user_id}")
def api_manage_user_delete(user_id: str, request: Request):
    if not request.session.get("user"): return {"status": "error"}
    if media_api.delete(f"/Users/{user_id}").status_code in [200, 204]:
        query_db("DELETE FROM users_meta WHERE user_id = ?", (user_id,))
        invalidate_users()   # 删号后列表/报表不能还挂着这个名字
        return {"status": "success"}
    return {"status": "error"}

@router.post("/api/manage/users/batch")
def api_manage_users_batch(data: BatchActionModelLocal, request: Request):
    if not request.session.get("user"): return {"status": "error"}
    try:
        src_policy = {}; src_max_concurrent = None; src_is_vip = 0
        if data.action == "apply_template" and data.value:
            src_res = media_api.get(f"/Users/{data.value}", timeout=5)
            if src_res.status_code == 200:
                src_policy = src_res.json().get('Policy', {})
                t_meta = query_db("SELECT max_concurrent, is_vip FROM users_meta WHERE user_id = ?", (data.value,), one=True)
                src_max_concurrent = t_meta['max_concurrent'] if t_meta else None
                src_is_vip = t_meta['is_vip'] if t_meta and t_meta['is_vip'] else 0
            else:
                return {"status": "error", "message": "无法获取模板配置"}

        for uid in data.user_ids:
            if data.action == "delete":
                media_api.delete(f"/Users/{uid}")
                query_db("DELETE FROM users_meta WHERE user_id = ?", (uid,))
            elif data.action in ["enable", "disable"]:
                p_res = media_api.get(f"/Users/{uid}", timeout=5)
                if p_res.status_code == 200:
                    p = p_res.json().get('Policy', {})
                    p['IsDisabled'] = (data.action == "disable")
                    if data.action == "enable": p['LoginAttemptsBeforeLockout'] = -1
                    media_api.post(f"/Users/{uid}/Policy", json=p)
            elif data.action == "renew":
                new_date = None
                if data.value and data.value.startswith('+'):
                    days_to_add = int(data.value[1:])
                    row = query_db("SELECT expire_date FROM users_meta WHERE user_id = ?", (uid,), one=True)
                    current_expire = row['expire_date'] if row and row['expire_date'] else None
                    if current_expire:
                        try:
                            base_date = datetime.datetime.strptime(current_expire, "%Y-%m-%d")
                            if base_date < datetime.datetime.now(): base_date = datetime.datetime.now()
                        except: base_date = datetime.datetime.now()
                    else: base_date = datetime.datetime.now()
                    new_date = (base_date + datetime.timedelta(days=days_to_add)).strftime("%Y-%m-%d")
                else: new_date = data.value if data.value else None
                
                exist = query_db("SELECT 1 FROM users_meta WHERE user_id = ?", (uid,), one=True)
                if exist: query_db("UPDATE users_meta SET expire_date = ? WHERE user_id = ?", (new_date, uid))
                else: query_db("INSERT INTO users_meta (user_id, expire_date, created_at) VALUES (?, ?, ?)", (uid, new_date, datetime.datetime.now().isoformat()))
            elif data.action in ("vip_on", "vip_off"):
                v = 1 if data.action == "vip_on" else 0
                exist = query_db("SELECT 1 FROM users_meta WHERE user_id = ?", (uid,), one=True)
                if exist:
                    query_db("UPDATE users_meta SET is_vip = ? WHERE user_id = ?", (v, uid))
                else:
                    query_db(
                        "INSERT INTO users_meta (user_id, is_vip, created_at) VALUES (?, ?, ?)",
                        (uid, v, datetime.datetime.now().isoformat()),
                    )
            elif data.action == "points_add":
                try:
                    delta = int(str(data.value or "0").strip())
                except ValueError:
                    delta = 0
                if delta:
                    exist = query_db("SELECT 1 FROM users_meta WHERE user_id = ?", (uid,), one=True)
                    if exist:
                        query_db(
                            "UPDATE users_meta SET points = COALESCE(points, 0) + ? WHERE user_id = ?",
                            (delta, uid),
                        )
                    else:
                        query_db(
                            "INSERT INTO users_meta (user_id, points, created_at) VALUES (?, ?, ?)",
                            (uid, max(0, delta), datetime.datetime.now().isoformat()),
                        )
            elif data.action in ("req_quota_add", "req_quota_set"):
                # 求片额度：-1 = 不限；>=0 = 剩余次数
                try:
                    n = int(str(data.value if data.value is not None else "0").strip())
                except ValueError:
                    n = 0
                row = query_db("SELECT req_quota FROM users_meta WHERE user_id = ?", (uid,), one=True)
                cur = -1
                try:
                    if row and row["req_quota"] is not None:
                        cur = int(row["req_quota"])
                except Exception:
                    cur = -1
                if data.action == "req_quota_set":
                    newq = n
                else:
                    # 不限(-1) 的用户追加 N 次 → 直接设为 N 次
                    newq = n if cur < 0 else cur + n
                newq = max(-1, newq)
                exist = query_db("SELECT 1 FROM users_meta WHERE user_id = ?", (uid,), one=True)
                if exist:
                    query_db("UPDATE users_meta SET req_quota = ? WHERE user_id = ?", (newq, uid))
                else:
                    query_db(
                        "INSERT INTO users_meta (user_id, req_quota, created_at) VALUES (?, ?, ?)",
                        (uid, newq, datetime.datetime.now().isoformat()),
                    )
            elif data.action == "apply_template":
                p_res = media_api.get(f"/Users/{uid}", timeout=5)
                if p_res.status_code == 200:
                    p = p_res.json().get('Policy', {})
                    
                    # 🔥 核心：执行全量克隆覆盖，不会丢失包括 IsHidden 在内的任何权限！
                    p = clone_policy(p, src_policy, data.copy_library, data.copy_policy, data.copy_parental)
                    
                    # 其他本地专属属性(VIP,并发)独立同步
                    if data.copy_policy:
                        exist = query_db("SELECT 1 FROM users_meta WHERE user_id = ?", (uid,), one=True)
                        if exist: query_db("UPDATE users_meta SET max_concurrent = ?, is_vip = ? WHERE user_id = ?", (src_max_concurrent, src_is_vip, uid))
                        else: query_db("INSERT INTO users_meta (user_id, max_concurrent, is_vip, created_at) VALUES (?, ?, ?, ?)", (uid, src_max_concurrent, src_is_vip, datetime.datetime.now().isoformat()))

                    # 🔥 修复3: 这里也去掉了 p.pop() 破坏代码
                    media_api.post(f"/Users/{uid}/Policy", json=p)

        invalidate_users()   # 批量改策略/续期/额度后，列表里的字段要跟着变
        return {"status": "success", "message": f"成功操作了 {len(data.user_ids)} 个用户"}
    except Exception as e: return {"status": "error", "message": str(e)}

@router.post("/api/manage/users/sync")
def api_manage_users_sync(request: Request):
    """从 Emby 导入：把 Emby 里有、本地 users_meta 里没有的账号补登记一遍。"""
    if not request.session.get("user"): return {"status": "error"}
    try:
        res = media_api.get("/Users", timeout=8)
        if res.status_code != 200:
            return {"status": "error", "message": "Emby 无法连接"}
        emby_users = res.json() or []
        existing = {r["user_id"] for r in (query_db("SELECT user_id FROM users_meta") or [])}
        now = datetime.datetime.now().isoformat()
        added = 0
        for u in emby_users:
            uid = u.get("Id")
            if not uid or uid in existing:
                continue
            # 用 Emby 的建号时间当注册时间，导入后不至于全是今天
            born = u.get("DateCreated") or now
            query_db(
                "INSERT OR IGNORE INTO users_meta (user_id, expire_date, created_at) VALUES (?, NULL, ?)",
                (uid, born),
            )
            added += 1
        return {"status": "success", "added": added, "total": len(emby_users)}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.get("/api/manage/users/export")
def api_manage_users_export(request: Request):
    """导出全部用户为 CSV（带 BOM，Excel 直接打开不乱码）。"""
    if not request.session.get("user"): return {"status": "error"}
    try:
        res = media_api.get("/Users", timeout=8)
        emby_users = res.json() if res.status_code == 200 else []
        meta_map = {r["user_id"]: dict(r) for r in (query_db("SELECT * FROM users_meta") or [])}
        tg_map = {r["user_id"]: dict(r) for r in (query_db("SELECT chat_id, user_id, username, tg_username, tg_first_name FROM tg_bindings") or [])}
        req_map = {r["user_id"]: int(r["n"] or 0)
                   for r in (query_db("SELECT user_id, COUNT(*) AS n FROM request_users GROUP BY user_id") or [])}

        import csv as _csv
        import io as _io
        buf = _io.StringIO()
        w = _csv.writer(buf)
        w.writerow(["用户名", "EmbyID", "到期日", "VIP", "并发", "状态", "TG绑定", "TG用户名", "TG昵称", "求片数", "积分", "备注", "注册时间", "最后登录"])
        for u in emby_users:
            uid = u.get("Id")
            m = meta_map.get(uid, {})
            t = tg_map.get(uid, {})
            policy = u.get("Policy", {}) or {}
            if policy.get("IsDisabled"):
                state = "已禁用"
            elif m.get("expire_date") and str(m["expire_date"]) < datetime.date.today().strftime("%Y-%m-%d"):
                state = "已过期"
            else:
                state = "正常"
            w.writerow([
                u.get("Name", ""), uid, m.get("expire_date") or "永久",
                "是" if m.get("is_vip") else "否",
                m.get("max_concurrent") if m.get("max_concurrent") is not None else "",
                state, "是" if t.get("chat_id") else "否",
                (t.get("tg_username") or "") or (t.get("username") or ""), t.get("tg_first_name") or "",
                req_map.get(uid, 0), m.get("points") or 0, m.get("remark") or "",
                str(m.get("created_at") or "")[:19], str(u.get("LastLoginDate") or "")[:19],
            ])

        body = "\ufeff" + buf.getvalue()
        fname = f"users-{datetime.date.today().isoformat()}.csv"
        return Response(
            content=body.encode("utf-8"),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.get("/api/users")
def api_get_users(request: Request):
    if not (request.session.get("user") or {}).get("is_admin"):
        from fastapi import HTTPException
        raise HTTPException(status_code=403, detail="管理员权限不足")
    try:
        # 下拉选项用的轻列表：复用全局 users_cache（/Users 1.7MB 的 stale-while-revalidate 缓存），
        # 再把结果缓存 30s，避免每次打开历史页都同步打一遍 /Users。
        now = time.time()
        hit = _USERS_LIST_CACHE.get("data")
        if hit is not None and now - _USERS_LIST_CACHE.get("at", 0.0) < 30.0:
            return hit
        first_users, _e1 = get_users()
        if not first_users:
            return {"status": "success", "data": []}
        hidden = cfg.get("hidden_users") or []
        data = [{"UserId": u['Id'], "UserName": u['Name'], "IsHidden": u['Id'] in hidden} for u in first_users]
        data.sort(key=lambda x: x['UserName'])
        payload = {"status": "success", "data": data}
        _USERS_LIST_CACHE["data"] = payload
        _USERS_LIST_CACHE["at"] = now
        return payload
    except: return {"status": "error"}

# ==========================================
# C 端：会员自助（个人中心）
# ==========================================
class UserPasswordModel(BaseModel):
    old_password: str
    new_password: str


@router.post("/api/user/avatar")
async def api_user_change_avatar(request: Request, url: str = Form(None), file: UploadFile = File(None)):
    """会员改自己的头像：只改登录态对应的那个用户，绝不收外部传的 user_id。"""
    try:
        ru = request.session.get("req_user") or {}
        uid = ru.get("Id")
        if not uid:
            return {"status": "error", "message": "未登录或会话已过期"}
        img_data = None
        c_type = "image/png"
        if url:
            d = requests.get(url, timeout=10)
            if d.status_code == 200:
                img_data = d.content
                c_type = d.headers.get("Content-Type", "image/png")
        elif file:
            img_data = await file.read()
            c_type = file.content_type or "image/jpeg"
        if not img_data:
            return {"status": "error", "message": "请选择要上传的图片"}
        if len(img_data) > 6 * 1024 * 1024:
            return {"status": "error", "message": "图片太大了（最大 6MB）"}
        b64 = base64.b64encode(img_data)
        media_api.delete(f"/Users/{uid}/Images/Primary")
        r = media_api.post(f"/Users/{uid}/Images/Primary", data=b64, headers={"Content-Type": c_type})
        if r.status_code not in (200, 201, 204):
            return {"status": "error", "message": f"保存头像失败（HTTP {r.status_code}）"}
        new_tag = ""
        try:
            from app.core import users_cache as _uc
            _uc.invalidate()
        except Exception:
            pass
        try:
            host = str(cfg.get("emby_host") or "").rstrip("/")
            key = cfg.get("emby_api_key")
            if host and key:
                u_res = requests.get(f"{host}/emby/Users/{uid}", params={"api_key": key}, timeout=5)
                if u_res.status_code == 200:
                    new_tag = str((u_res.json() or {}).get("PrimaryImageTag") or "")
        except Exception:
            pass
        if new_tag:
            try:
                request.session["req_user"]["PrimaryImageTag"] = new_tag
            except Exception:
                pass
            try:
                if request.session.get("user"):
                    request.session["user"]["PrimaryImageTag"] = new_tag
            except Exception:
                pass
        return {"status": "success", "message": "头像已更新", "PrimaryImageTag": new_tag}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.post("/api/user/password")
async def api_user_change_password(data: UserPasswordModel, request: Request):
    """会员自助改密：先验旧密码，再写回 Emby——面板登录与 Emby 登录共用同一份凭据。"""
    try:
        ru = request.session.get("req_user") or {}
        uid = ru.get("Id")
        uname = ru.get("Name")
        if not uid or not uname:
            return {"status": "error", "message": "未登录或会话已过期"}
        old_pw = (data.old_password or "").strip()
        new_pw = (data.new_password or "").strip()
        if not old_pw or not new_pw:
            return {"status": "error", "message": "请填写旧密码和新密码"}
        from app.core.password_policy import check_password
        ok_pw, why = check_password(new_pw, uname)
        if not ok_pw:
            return {"status": "error", "message": f"新密码不符合要求：{why}"}
        host = cfg.get("emby_host")
        if not host:
            return {"status": "error", "message": "系统未配置 Emby 连接"}
        headers = {"X-Emby-Authorization": 'MediaBrowser Client="EmbyPulse", Device="Web", DeviceId="EmbyPulse", Version="1.0.0"'}
        v_res = requests.post(f"{host.rstrip('/')}/emby/Users/AuthenticateByName",
                              json={"Username": uname, "Pw": old_pw}, headers=headers, timeout=10)
        if v_res.status_code != 200:
            return {"status": "error", "message": "旧密码不正确"}
        last = ""
        for body in ({"Id": uid, "NewPw": new_pw},
                     {"Id": uid, "CurrentPw": old_pw, "NewPw": new_pw}):
            r = media_api.post(f"/Users/{uid}/Password", json=body, timeout=10)
            if r.status_code in (200, 204):
                return {"status": "success", "message": "密码已修改，下次登录请用新密码"}
            last = f"HTTP {r.status_code}"
        return {"status": "error", "message": f"密码修改失败：{last}"}
    except Exception as e:
        return {"status": "error", "message": str(e)}
