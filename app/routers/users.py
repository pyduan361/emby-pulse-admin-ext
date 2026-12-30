from fastapi import APIRouter, Request, Response, UploadFile, File, Form
from pydantic import BaseModel
from typing import Optional, List
from app.core.config import cfg
from app.core.database import query_db, DB_PATH, add_sys_notification, playback_source
import os
from app.core.media_adapter import media_api
from app.core.users_cache import get_users, get_users2, invalidate as invalidate_users
from app.core import emby_multi as em
import requests
import re
import datetime
import secrets
import base64
import logging
import threading
import time
import uuid

router = APIRouter()

# /api/users 合并结果短缓存（30s）：历史页筛选下拉用
_USERS_LIST_CACHE = {"at": 0.0, "data": None}

# 批量套模板这类「几百个账号逐个改写」的任务可能跑几分钟，
# 同步等会把浏览器/反代拖到超时（前台显示「网络异常」但服务端还在跑）。
# 改成后台任务 + 进度轮询，同一时间只允许一个批量克隆在跑。
_BATCH_JOBS = {}
_BATCH_JOBS_LOCK = threading.Lock()
_BATCH_JOB_KEEP = 1800
logger = logging.getLogger("uvicorn")

# 启动即确保多 Emby 映射表存在（跨模块共用同一张表）
try:
    em.ensure_links_schema()
except Exception:
    pass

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
    is_disabled: Optional[bool] = None
    expire_date: Optional[str] = None
    # 只保存某一台 Emby 的独立配置：1=常规 / 2=追新；不传=旧的整账号保存
    target_which: Optional[int] = None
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
    # ===== 多 Emby：用户所在的 Emby 勾选（不传=保持现状，仅面板用户/单台兼容）=====
    emby1: Optional[bool] = None
    emby2: Optional[bool] = None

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
    # 多 Emby：创建到哪台/哪几台（不传时按 Emby 默认：常规，配了追新则两台）
    emby1: Optional[bool] = None
    emby2: Optional[bool] = None

class InviteGenModelLocal(BaseModel):
    days: int
    count: Optional[int] = 1
    template_user_id: Optional[str] = None
    # 多 Emby：注册到哪几台（1=仅常规 / 2=仅追新 / both=两台）
    emby_scope: Optional[str] = "1"

class BatchActionModelLocal(BaseModel):
    user_ids: List[str]
    action: str
    value: Optional[str] = None
    copy_library: Optional[bool] = True
    copy_policy: Optional[bool] = True
    copy_parental: Optional[bool] = True
    # 当前类别作用域：common=通用 / regular=常规 / fresh=追新；只对属于该类别的用户执行
    category: Optional[str] = None
    scope: Optional[str] = None
    # 按台执行：常规类别只改常规台、追新类别只改追新台（通用类别两台都改）
    which: Optional[int] = None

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
        seen = set()
        for row in rows:
            if row['expire_date'] and row['expire_date'] < now_str:
                uid = row['user_id']
                # 到期时间账号共享（通用号两台一致）：按账号规范主键去重，过期时该账号在
                # 几台 Emby 上存在就一起停用；单台账号只停自己那台。
                try:
                    from app.core import personal as _pm
                    canon = _pm.canonical_of(uid, q=query_db) or uid
                    _inst = _pm.instance_of(uid, q=query_db)
                except Exception:
                    canon, _inst = uid, 0
                if canon in seen:
                    continue
                eff = row['expire_date']
                try:
                    crow = query_db("SELECT expire_date FROM users_meta WHERE user_id = ?", (canon,), one=True)
                    if crow and dict(crow).get('expire_date'):
                        eff = dict(crow).get('expire_date')
                except Exception:
                    pass
                if not (eff and eff < now_str):
                    continue
                seen.add(canon)
                try:
                    if _find_link_by_uid(canon) is not None:
                        members = _member_ids(canon)
                    elif _inst in (1, 2):
                        members = [(_inst, uid)]
                    else:
                        members = _member_ids(uid)
                except Exception:
                    members = [(_inst if _inst in (1, 2) else 1, uid)]
                for w, mu in members:
                    try:
                        from app.core import policy_io as _pio
                        _st = {"changed": False}

                        def _m(p, _st=_st):
                            if p.get('IsDisabled'):
                                return False
                            p['IsDisabled'] = True
                            _st["changed"] = True
                            return None

                        ok, err, _p = _pio.patch(w, mu, _m, timeout=5)
                        if ok and _st["changed"]:
                            logger.warning(f"[到期] 已自动停用到期账号 {uid}（实例{w}）")
                        elif not ok:
                            logger.warning(f"[到期] 停用到期账号 {uid}（实例{w}）失败: {err}")
                    except Exception as e:
                        logger.warning(f"[到期] 停用到期账号 {uid}（实例{w}）异常: {e}")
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


# ==========================================
# 多 Emby：同名用户合并辅助
# ==========================================
def _norm_name(name):
    return em._norm(name)


def _emby_born_str(u):
    """把 Emby 的 DateCreated 转成面板惯用的北京时间 ISO 串。

    Emby 返回的是 UTC（结尾带 Z，小数位可能是 7 位 .NET tick），
    面板里 created_at 一直存的是本地北京时间，这里统一成同一口径，
    否则「注册时间」会差 8 小时，甚至被截成前一天。
    """
    raw = str((u or {}).get("DateCreated") or "").strip()
    if not raw:
        return ""
    try:
        s = raw[:-1] if raw.endswith("Z") else raw
        if "." in s:
            head, frac = s.split(".", 1)
            frac = "".join(ch for ch in frac if ch.isdigit())[:6].ljust(6, "0")
            s = head + "." + frac
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is not None:
            dt = dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)
            raw_is_utc = True
        else:
            raw_is_utc = raw.endswith("Z")
        if raw_is_utc:
            dt = dt + datetime.timedelta(hours=8)
        return dt.isoformat()
    except Exception:
        return raw


def _created_at_of(u, meta=None):
    """注册时间：以 Emby 的 DateCreated 为准，面板 users_meta 只作兜底。

    历史上「从 Emby 导入」那条路曾经用 datetime.now() 顶掉真实建号时间，
    一次批量导入就能把几百个老用户全刷成导入当天，列表里看起来全是同一天。
    Emby 自己记的建号时间才是真的，所以这里永远优先它。
    """
    return _emby_born_str(u) or str((meta or {}).get("created_at") or "")


def _find_link_by_uid(uid):
    """按面板主键 / 任一 Emby 的 user_id 查同名映射行，返回 dict 或 None。"""
    uid = str(uid or "").strip()
    if not uid:
        return None
    try:
        row = query_db(
            "SELECT * FROM emby_user_links WHERE primary_id = ? OR emby1_id = ? OR emby2_id = ?",
            (uid, uid, uid), one=True)
        return dict(row) if row is not None else None
    except Exception:
        return None


def _all_links():
    """一次取全部映射行：{name_key: dict}。"""
    try:
        rows = query_db("SELECT * FROM emby_user_links") or []
        out = {}
        for r in rows:
            d = dict(r) if not isinstance(r, dict) else r
            k = str(d.get("name_key") or em._norm(d.get("name")) or "").strip().lower()
            if k:
                out[k] = d
        return out
    except Exception:
        return {}


def _real_ids_by_name(name):
    """按用户名在两台 Emby 的**真实用户列表**里查 Id，返回 (e1_id, e2_id)。

    映射表（emby_user_links）会因为「删号后用户重新注册」「手工改库」而滞后：
    Id 变了但表里还是旧 Id，后续按 Id 删号就会删错台甚至删错人。
    所以凡是要落笔（删/改/建）的地方，都以名字在真实列表里查到的 Id 为准。
    走 users_cache（60s TTL，过期先给旧值），不会每次都打全量上游。
    """
    key = _norm_name(name)
    if not key:
        return "", ""
    e1 = ""
    try:
        users1, _e1 = _load_users()
        for u in users1 or []:
            if _norm_name(u.get("Name")) == key:
                e1 = str(u.get("Id") or "")
                break
    except Exception:
        e1 = ""
    e2 = ""
    if em.emby2_configured():
        try:
            users2, _e2 = get_users2()
            for u in users2 or []:
                if _norm_name(u.get("Name")) == key:
                    e2 = str(u.get("Id") or "")
                    break
        except Exception:
            e2 = ""
    return e1, e2


def _member_ids(uid):
    """返回该面板用户**当前真实**所在的 Emby：[(which, emby_user_id), ...]。

    优先用「名字 → 真实 Id」解析；只有解析不到（如上游暂时不可用）才退回映射表，
    最后才按单台旧行为 [(1, uid)]。这样映射表滞后也不会把操作打到错的账号上。
    """
    uid = str(uid or "").strip()
    link = _find_link_by_uid(uid)
    nm = str((link or {}).get("name") or "").strip()
    if nm:
        e1, e2 = _real_ids_by_name(nm)
        if e1 or e2:
            out = []
            if e1:
                out.append((1, e1))
            if e2 and em.emby2_configured():
                out.append((2, e2))
            return out
    if link is not None:
        out = []
        e1 = str(link.get("emby1_id") or "").strip()
        e2 = str(link.get("emby2_id") or "").strip()
        if e1:
            out.append((1, e1))
        if e2 and em.emby2_configured():
            out.append((2, e2))
        if out:
            return out
    return [(1, uid)]


def _adapter(which):
    return em.adapter_of(which)


def _emby_status_fields(e1_id, e2_id):
    in1 = bool(str(e1_id or "").strip())
    in2 = bool(str(e2_id or "").strip())
    return {
        "InEmby1": in1,
        "InEmby2": in2,
        "Emby1Id": str(e1_id or ""),
        "Emby2Id": str(e2_id or ""),
        "EmbyStatus": em.status_text(in1, in2),
        "EmbyStatusShort": em.status_short(in1, in2),
        "Category": _category_of_ids(e1_id, e2_id),
        "CategoryLabel": CATEGORY_LABELS.get(_category_of_ids(e1_id, e2_id), "常规"),
    }


CATEGORY_LABELS = {"common": "通用", "regular": "常规", "fresh": "追新"}

def _normalize_category(value):
    """把类别入参统一为 common / regular / fresh；无法识别返回空串。"""
    s = str(value or "").strip().lower()
    if s in ("common", "both", "通用", "通用账号", "两台", "all"):
        return "common"
    if s in ("regular", "1", "常规", "仅常规"):
        return "regular"
    if s in ("fresh", "2", "追新", "仅追新", "new"):
        return "fresh"
    return ""


def _category_of_ids(e1_id, e2_id):
    """「所在 Emby」标签（三态互斥）：两台都有=common，仅常规=regular，仅追新=fresh。"""
    in1 = bool(str(e1_id or "").strip())
    in2 = bool(str(e2_id or "").strip())
    if in1 and in2:
        return "common"
    if in2:
        return "fresh"
    return "regular"


def _category_flags(e1_id, e2_id):
    return (bool(str(e1_id or "").strip()), bool(str(e2_id or "").strip()))


def _flags_in_category(in1, in2, cat):
    """标签页口径（可在多类别同时出现）：
    common=两台都有；regular=在常规台有账号；fresh=在追新台有账号。"""
    if cat == "common":
        return bool(in1 and in2)
    if cat == "regular":
        return bool(in1)
    if cat == "fresh":
        return bool(in2)
    return True


def _category_by_uid():
    """返回 uid -> (in1, in2) 映射（覆盖主键与两台真实 Id），用于批量操作校验作用域。"""
    out = {}
    try:
        merged, _err = _merged_users()
        for rec in (merged or []):
            flags = _category_flags(rec.get("e1_id"), rec.get("e2_id"))
            for key in (rec.get("primary_id"), rec.get("e1_id"), rec.get("e2_id")):
                if key:
                    out[str(key)] = flags
    except Exception:
        pass
    return out


# 各台 Emby 的「总资源量」（/Items/Counts）：带短缓存，列表接口每次刷新不必都打上游
_EMBY_COUNTS_CACHE = {}
_EMBY_COUNTS_LOCK = threading.Lock()
_EMBY_COUNTS_REFRESHING = set()
_EMBY_COUNTS_STALE = 1800.0   # 过期后最多再沿用 30 分钟旧值（同时后台刷新）


def _fetch_emby_counts(which=1):
    out = {"movie": 0, "series": 0, "episode": 0, "total": 0, "ok": False}
    try:
        if which == 2 and not em.emby2_configured():
            return out
        res = _adapter(which).get("/Items/Counts", timeout=5)
        if res.status_code == 200:
            d = res.json() or {}
            movie = int(d.get("MovieCount") or 0)
            series = int(d.get("SeriesCount") or 0)
            episode = int(d.get("EpisodeCount") or 0)
            out = {"movie": movie, "series": series, "episode": episode,
                   "total": movie + series + episode, "ok": True}
    except Exception:
        pass
    return out


def _refresh_emby_counts_bg(which):
    try:
        out = _fetch_emby_counts(which)
        with _EMBY_COUNTS_LOCK:
            _EMBY_COUNTS_CACHE[which] = (time.time(), out)
    finally:
        with _EMBY_COUNTS_LOCK:
            _EMBY_COUNTS_REFRESHING.discard(which)


def _emby_counts(which=1):
    """取某台 Emby 的总资源量。返回 {"movie","series","episode","total","ok"}。

    失败/未配置时返回 0 值并标 ok=False（失败只缓存 30 秒，成功缓存 300 秒）。
    过期后先返回旧值、后台刷新（stale-while-revalidate）：/Items/Counts 冷拉实测
    0.7s，原来每 5 分钟过期那一次会让用户列表刷新整整卡一下。
    """
    now = time.time()
    with _EMBY_COUNTS_LOCK:
        hit = _EMBY_COUNTS_CACHE.get(which)
        if hit is not None:
            age = now - hit[0]
            if age < (300 if hit[1].get("ok") else 30):
                return hit[1]
            if age < _EMBY_COUNTS_STALE:
                if which not in _EMBY_COUNTS_REFRESHING:
                    _EMBY_COUNTS_REFRESHING.add(which)
                    threading.Thread(target=_refresh_emby_counts_bg, args=(which,),
                                     daemon=True, name="emby-counts-refresh").start()
                return hit[1]
    out = _fetch_emby_counts(which)
    with _EMBY_COUNTS_LOCK:
        _EMBY_COUNTS_CACHE[which] = (time.time(), out)
    return out


@router.get("/api/manage/emby_counts")
def api_emby_counts(request: Request):
    """左/右两台 Emby 的总资源量（用户列表里按用户所在 Emby 显示）。"""
    if not request.session.get("user"): return {"status": "error"}
    try:
        return {"status": "success",
                "emby1": _emby_counts(1),
                "emby2": _emby_counts(2) if em.emby2_configured() else None,
                "emby2_enabled": em.emby2_configured()}
    except Exception as e:
        return {"status": "error", "message": str(e)}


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


@router.get("/api/manage/policy_drift")
def api_policy_drift(request: Request):
    """体检：两台 Emby 上同名账号的「禁止下载」是否一致。

    线上真实踩过：面板里把某用户「允许下载」关掉，界面显示已生效，
    但那台账号在追新 Emby 上仍是 True —— 于是他能从追新直接拉原文件。
    """
    if not request.session.get("user"): return {"status": "error"}
    try:
        merged, err = _merged_users()
        if merged is None:
            return {"status": "error", "message": err or "Emby 无法连接"}
        drift = []
        for rec in merged:
            e1, e2 = rec.get("e1"), rec.get("e2")
            if not e1 or not e2:
                continue
            p1 = (e1.get("Policy") or {}).get("EnableContentDownloading", True)
            p2 = (e2.get("Policy") or {}).get("EnableContentDownloading", True)
            if bool(p1) != bool(p2):
                drift.append({"user_id": rec["primary_id"], "name": rec["name"],
                              "emby1": bool(p1), "emby2": bool(p2),
                              "emby1_id": rec.get("e1_id"), "emby2_id": rec.get("e2_id")})
        return {"status": "success", "data": drift, "count": len(drift)}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.post("/api/manage/policy_drift/fix")
def api_policy_drift_fix(request: Request):
    """把「禁止下载」按常规为准刷到追新（只改这一个字段，不动其它权限）。"""
    if not request.session.get("user"): return {"status": "error"}
    try:
        merged, err = _merged_users()
        if merged is None:
            return {"status": "error", "message": err or "Emby 无法连接"}
        fixed, failed = [], []
        for rec in merged:
            e1, e2 = rec.get("e1"), rec.get("e2")
            if not e1 or not e2:
                continue
            want = bool((e1.get("Policy") or {}).get("EnableContentDownloading", True))
            cur = bool((e2.get("Policy") or {}).get("EnableContentDownloading", True))
            if want == cur:
                continue
            e2_id = str(rec.get("e2_id") or (e2 or {}).get("Id") or "").strip()
            if not e2_id:
                continue
            try:
                from app.core import policy_io as _pio

                def _m(p, _want=want):
                    p["EnableContentDownloading"] = _want
                    # 「禁止下载」要连同步转码一起关，否则 Sync 通道仍可离线保存
                    if not _want:
                        p["EnableSyncTranscoding"] = False
                    return None

                ok, err, _p = _pio.patch(2, e2_id, _m, timeout=8)
                if ok:
                    fixed.append({"name": rec["name"], "downloading": want})
                else:
                    logger.warning(f"[策略体检] {rec['name']} 追新写入失败: {err}")
                    failed.append(rec["name"])
            except Exception as e:
                logger.warning(f"[策略体检] {rec['name']} 追新修正异常: {e}")
                failed.append(rec["name"])
        invalidate_users()
        msg = f"已修正 {len(fixed)} 个账号"
        if failed:
            msg += f"；失败 {len(failed)} 个（{'、'.join(failed[:5])}）"
        return {"status": "success", "message": msg, "fixed": fixed, "failed": failed}
    except Exception as e:
        return {"status": "error", "message": str(e)}
def _merged_users():
    """拉取两台 Emby 的用户并按用户名（忽略大小写）合并。

    返回 (merged, err)：
    merged = [{
        "name", "name_key", "primary_id", "e1": user|None, "e2": user|None,
        "link": dict|None
    }]
    同名账号合并为一条；常规 Id 优先作为面板主键（旧数据兼容）。
    """
    emby_users, err = _load_users()
    if emby_users is None:
        return None, err or "媒体服务器无法连接"
    emby2_users = []
    if em.emby2_configured():
        try:
            u2, err2 = get_users2()
            if u2:
                emby2_users = u2
        except Exception:
            emby2_users = []

    links = _all_links()
    order = []
    by_key = {}

    def _ensure(name):
        k = _norm_name(name)
        if not k:
            return None
        rec = by_key.get(k)
        if rec is None:
            rec = {"name": str(name or "").strip(), "name_key": k, "e1": None, "e2": None,
                   "primary_id": "", "link": links.get(k)}
            by_key[k] = rec
            order.append(rec)
        return rec

    for u in emby_users:
        rec = _ensure(u.get("Name"))
        if rec is not None and rec["e1"] is None:
            rec["e1"] = u
    for u in emby2_users:
        rec = _ensure(u.get("Name"))
        if rec is not None and rec["e2"] is None:
            rec["e2"] = u

    for rec in order:
        e1_id = str((rec["e1"] or {}).get("Id") or "")
        e2_id = str((rec["e2"] or {}).get("Id") or "")
        link = rec["link"] or {}
        pid = str(link.get("primary_id") or "").strip()
        # 面板主键：以**两台实时列表里的真实 Id** 为准（常规优先），
        # 只有在两台都查不到该账号时才沿用映射里的旧主键。
        # 以前是「旧主键优先」，一旦映射被写坏（例如删号重注册后 Id 变了），
        # 坏主键就会固化下来，用户列表认不到人、权益也挂在一个不存在的 Id 上。
        real_pid = e1_id or e2_id
        old_pid = pid
        pid = real_pid or pid
        rec["primary_id"] = pid
        rec["e1_id"] = e1_id
        rec["e2_id"] = e2_id
        rec["e1_name"] = str((rec["e1"] or {}).get("Name") or "")
        rec["e2_name"] = str((rec["e2"] or {}).get("Name") or "")
        rec["name"] = rec["e1_name"] or rec["e2_name"] or rec["name"]
        # 主键迁移：真实 Id 与旧主键不同时，把 users_meta 里的权益记录搬过去，
        # 否则用户会突然「到期日/VIP/积分」全丢。
        if real_pid and old_pid and real_pid != old_pid:
            try:
                if not query_db("SELECT 1 FROM users_meta WHERE user_id = ?", (real_pid,), one=True):
                    if query_db("SELECT 1 FROM users_meta WHERE user_id = ?", (old_pid,), one=True):
                        query_db("UPDATE users_meta SET user_id = ? WHERE user_id = ?", (real_pid, old_pid))
            except Exception:
                pass
        # 同步映射表：发现同名账号/缺失主键时补登记，保证后续按名字操作能对上
        try:
            changed = (not link) or str(link.get("emby1_id") or "") != e1_id or \
                str(link.get("emby2_id") or "") != e2_id or str(link.get("primary_id") or "") != pid
            if changed and (e1_id or e2_id):
                em._save_link(rec["name"], emby1_id=e1_id or None, emby2_id=e2_id or None, primary_id=pid, q=query_db)
        except Exception:
            pass
        rec["link"] = link

    return order, ""


def _status_of_uid(uid):
    """返回某面板用户（父账号）的所在 Emby 状态：InEmby1/InEmby2/... 字段。"""
    rec = None
    try:
        for r in _merged_users()[0] or []:
            if r["primary_id"] == str(uid) or (r["e1"] or {}).get("Id") == str(uid) or (r["e2"] or {}).get("Id") == str(uid):
                rec = r
                break
    except Exception:
        rec = None
    if rec is not None:
        return _emby_status_fields(rec.get("e1_id"), rec.get("e2_id"))
    link = _find_link_by_uid(uid)
    if link is not None:
        return _emby_status_fields(link.get("emby1_id"), link.get("emby2_id"))
    return _emby_status_fields(str(uid), "")


@router.get("/api/manage/users")
def api_manage_users(request: Request):
    if not request.session.get("user"): return {"status": "error"}
    _check_expired_async()
    public_host = cfg.get("emby_public_host") or cfg.get("emby_host", "")
    if public_host.endswith('/'): public_host = public_host[:-1]
    
    try:
        merged, err = _merged_users()
        if merged is None:
            return {"status": "error", "message": err or "媒体服务器无法连接"}

        meta_rows = query_db("SELECT * FROM users_meta")
        meta_map = {r['user_id']: dict(r) for r in meta_rows} if meta_rows else {}

        # 双门禁状态（成员资格 + 安全码）：给列表页标「暂停 / 正常」，只读不改
        gate_map = {}
        try:
            for r in query_db("SELECT user_id, state, pause_reason, member_state, safecode_set FROM user_gate") or []:
                gate_map[str(r["user_id"])] = dict(r)
        except Exception:
            gate_map = {}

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
        for rec in merged:
            e1 = rec["e1"] or {}
            e2 = rec["e2"] or {}
            # 主记录：常规优先，其次追新
            u = rec["e1"] if rec["e1"] is not None else rec["e2"]
            uid = rec["primary_id"]
            e1_id = rec["e1_id"]
            e2_id = rec["e2_id"]

            def _pick_meta():
                for key in (uid, e1_id, e2_id):
                    if key and key in meta_map:
                        return meta_map[key]
                return {}

            def _pick_map(m):
                for key in (uid, e1_id, e2_id):
                    if key and key in m:
                        return m[key]
                return {}

            meta = _pick_meta()
            policy = u.get('Policy', {})
            tg = _pick_map(tg_map)
            req_count = 0
            for key in (uid, e1_id, e2_id):
                if key and key in req_map:
                    req_count = req_map[key]
                    break
            status_fields = _emby_status_fields(e1_id, e2_id)
            _gate = {}
            for _gk in (uid, e1_id, e2_id):
                if _gk and _gk in gate_map:
                    _gate = gate_map[_gk]
                    break

            final_list.append({
                "Id": uid, "Name": rec["name"], "LastLoginDate": u.get('LastLoginDate'),
                "Category": status_fields["Category"], "CategoryLabel": status_fields["CategoryLabel"],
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
                "RequestCount": req_count,
                "ReqQuota": -1 if meta.get('req_quota') is None else int(meta.get('req_quota')),
                "CreatedAt": _created_at_of(u, meta),
                "Points": meta.get('points', 0) or 0,
                # ===== 多 Emby：所在 Emby 状态 =====
                **status_fields,
                "Emby1Disabled": bool(((e1.get('Policy') or {}).get('IsDisabled', False)) if rec["e1"] is not None else False),
                "Emby2Disabled": bool(((e2.get('Policy') or {}).get('IsDisabled', False)) if rec["e2"] is not None else False),
                # ===== 双门禁（成员资格 + 安全码）标记：未通过为「暂停」 =====
                "GateState": _gate.get("state") or "",
                "GatePaused": (_gate.get("state") == "paused"),
                "GateReason": _gate.get("pause_reason") or "",
                "GateMemberState": _gate.get("member_state") or "",
            })
            # 顺手自愈：创建时间按来源独立，每台用自己 Emby 的真实建号时间校正
            # （历史沿用另一台时间的行会被改正；缺行的其它字段不动）。
            try:
                for _hw, _hu in ((1, rec.get("e1")), (2, rec.get("e2"))):
                    if not _hu:
                        continue
                    _hk = str(_hu.get("Id") or "")
                    _hb = _emby_born_str(_hu)
                    if not (_hk and _hb):
                        continue
                    _hit = meta_map.get(_hk)
                    if _hit is not None and str(_hit.get('created_at') or '')[:10] != str(_hb)[:10]:
                        query_db("UPDATE users_meta SET created_at = ? WHERE user_id = ?", (_hb, _hk))
                        _hit["created_at"] = _hb
                        if _hit is meta:
                            meta["created_at"] = _hb
            except Exception:
                pass
        # 标签页口径：通用=两台都有；常规=常规台有账号；追新=追新台有账号（后两者包含通用用户）
        category_counts = {"common": 0, "regular": 0, "fresh": 0}
        for _row in final_list:
            _in1 = bool(_row.get("InEmby1"))
            _in2 = bool(_row.get("InEmby2"))
            if _in1 and _in2:
                category_counts["common"] += 1
            if _in1:
                category_counts["regular"] += 1
            if _in2:
                category_counts["fresh"] += 1
        return {
            "status": "success", "data": final_list, "emby_url": public_host,
            "category_counts": category_counts,
            "emby2_enabled": em.emby2_configured(),
            "emby2_url": em.public_host_of(2) if em.emby2_configured() else "",
            "emby1_url": em.public_host_of(1),
            # 各台的总资源量：前端按每个用户所在 Emby 决定显示哪一台
            "emby_counts": {
                "1": _emby_counts(1),
                "2": _emby_counts(2) if em.emby2_configured() else None,
            },
        }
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
def api_get_single_user(user_id: str, request: Request, which: int = None):
    if not request.session.get("user"): return {"status": "error"}
    try:
        # ===== 多 Emby：按映射找到该用户所在的 Emby 实例并取策略 =====
        members = _member_ids(user_id)   # [(which, emby_uid)]；无映射默认 [(1, user_id)]
        # 主显示实例：优先常规（若存在），否则追新；传入 which 时只取该台独立配置
        members_sorted = sorted(members, key=lambda x: 0 if x[0] == 1 else 1)
        fetch_list = members_sorted
        if which in (1, 2):
            fetch_list = [(w, mu) for w, mu in members_sorted if int(w) == int(which)]
            if not fetch_list:
                return {"status": "error", "message": ("该账号不在追新 Emby" if int(which) == 2 else "该账号不在常规 Emby")}
        user_data = None
        fetched_which = fetch_list[0][0] if fetch_list else 1
        for which, muid in fetch_list:
            try:
                r = _adapter(which).get(f"/Users/{muid}", timeout=5)
            except Exception:
                r = None
            if r is not None and r.status_code == 200:
                user_data = r.json()
                fetched_which = which
                break
        if user_data is None:
            return {"status": "error"}
        # 映射可能滞后（例如追新新勾选/已删除）：以实际存在状态为准
        e1_id = next((mu for w, mu in members if w == 1), "")
        e2_id = next((mu for w, mu in members if w == 2), "")
        if fetched_which == 1:
            e1_id = e1_id or str(user_data.get("Id") or "")
        else:
            e2_id = e2_id or str(user_data.get("Id") or "")
        if fetched_which == 1:
            e1_id = str(user_data.get("Id") or e1_id)
        else:
            e2_id = str(user_data.get("Id") or e2_id)
        policy = user_data.get('Policy', {})
        # 共享字段（到期/VIP/备注/币/额度）读账号规范主键行；并发等按台独立字段读当前这台行
        try:
            from app.core import personal as _pm
            canon_id = _pm.canonical_of(user_id, q=query_db) or user_id
        except Exception:
            canon_id = user_id
        meta_row = query_db("SELECT * FROM users_meta WHERE user_id = ?", (canon_id,), one=True)
        if meta_row is None:
            meta_row = query_db("SELECT * FROM users_meta WHERE user_id = ?", (user_id,), one=True)
        # 并发上限按台独立：只读当前这台自己的行，不拿 canonical 行的值兜底，
        # 否则没单独设置过的那台会错误显示另一台的并发上限（展示与已保存状态不一致）
        inst_uid = str(user_data.get('Id') or (e2_id if fetched_which == 2 else e1_id) or user_id)
        inst_row = query_db("SELECT * FROM users_meta WHERE user_id = ?", (inst_uid,), one=True)
        if inst_row is None and inst_uid == canon_id:
            inst_row = meta_row

        def _pb(key, default=True):
            v = policy.get(key, default)
            return bool(v) if v is not None else bool(default)
        tags = policy.get('BlockedTags') or policy.get('AllowedTags') or []
        if isinstance(tags, str):
            tags = [x.strip() for x in re.split(r"[,，\s]+", tags) if x.strip()]
        _cap_by_emby = {"1": None, "2": None}
        for _cw, _cuid in ((1, e1_id), (2, e2_id)):
            if not _cuid:
                continue
            try:
                _cr = query_db("SELECT max_concurrent FROM users_meta WHERE user_id = ?", (_cuid,), one=True)
                if _cr is not None:
                    _cap_by_emby[str(_cw)] = _cr['max_concurrent']
            except Exception:
                pass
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
                "MaxConcurrent": inst_row['max_concurrent'] if inst_row else None,
                # 账号状态按当前这台 Emby 的独立策略返回（常规/追新互不影响）
                "IsDisabled": bool(policy.get('IsDisabled', False)),
                "IsVIP": bool(meta_row['is_vip']) if meta_row and meta_row['is_vip'] else False,
                "Remark": meta_row['remark'] if meta_row and 'remark' in meta_row.keys() else "",
                "Points": int(meta_row['points'] or 0) if meta_row and 'points' in meta_row.keys() else 0,
                "ReqQuota": (-1 if meta_row['req_quota'] is None else int(meta_row['req_quota'])) if meta_row and 'req_quota' in meta_row.keys() else -1,
                "ExpireDate": meta_row['expire_date'] if meta_row and 'expire_date' in meta_row.keys() else None,
                # ===== 多 Emby：当前展示的是哪一台的独立配置 =====
                "Which": fetched_which,
                "Category": _category_of_ids(e1_id, e2_id),
                "CategoryLabel": CATEGORY_LABELS.get(_category_of_ids(e1_id, e2_id), "常规"),
                "EmbyUid": inst_uid,
                "MaxConcurrent1": _cap_by_emby["1"],
                "MaxConcurrent2": _cap_by_emby["2"],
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
                # ===== 多 Emby：所在 Emby 状态（供编辑弹窗勾选）=====
                **_emby_status_fields(e1_id, e2_id),
                "Emby2Enabled": em.emby2_configured(),
            }
        }
    except Exception:
        return {"status": "error"}

def _avatar_media_type(data: bytes) -> str:
    try:
        if data[:3] == b"GIF": return "image/gif"
        if data[:3] == b"\xff\xd8\xff": return "image/jpeg"
        if data[:8] == b"\x89PNG\r\n\x1a\n": return "image/png"
    except Exception:
        pass
    return "image/jpeg"


@router.get("/api/user/image/{user_id}")
def get_user_avatar(user_id: str, request: Request, v: str = None, which: int = 0):
    # 头像列表/个人中心最大只显示 64px：向 Emby 申请 160px 缩略图，并把结果按
    # PrimaryImageTag(v) 缓存到 data/avatar_cache，避免大动图/原图拖慢甚至超时导致空白。
    # 多 Emby：未指定 which 且 user_id 是当前登录用户时，按个人中心当前选中的来源取；
    # 其他调用（用户列表等传各家原始 Id）仍默认常规，保持原行为。
    try:
        if which not in (1, 2):
            from app.core import member_scope as _ms
            _s = _ms.active(request)
            if _s and (str(user_id) == _s.get("canonical") or str(user_id) == _s.get("uid")):
                which = int(_s.get("which") or 1)
                user_id = str(_s.get("uid") or user_id)
            else:
                which = 1
    except Exception:
        which = 1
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
        if which == 2:
            host, key = em.raw_host_key(2)
        else:
            host = str(cfg.get("emby_host") or "").rstrip("/")
            key = cfg.get("emby_api_key")
        if not host or not key:
            return Response(status_code=404)
        if which == 2:
            try:
                from app.core.media_adapter import media_api2
                r2 = media_api2.get(f"/Users/{user_id}/Images/Primary",
                                    params={"quality": 82, "maxHeight": 160, "maxWidth": 160}, timeout=8)
                res = r2
            except Exception:
                return Response(status_code=404)
        else:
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


def _purge_avatar_files(raw_uid):
    """清掉面板侧某用户的头像文件缓存（data/avatar_cache/av_<uid>_<tag>.bin）。"""
    try:
        cache_dir = os.path.join(os.path.dirname(DB_PATH), "avatar_cache")
        if not os.path.isdir(cache_dir):
            return
        pref = "av_%s_" % str(raw_uid)
        for fn in os.listdir(cache_dir):
            if fn.startswith(pref):
                try: os.remove(os.path.join(cache_dir, fn))
                except Exception: pass
    except Exception:
        pass


def _readback_avatar_tags(ok_whichs):
    """头像写入成功后立刻回读各实例的新 PrimaryImageTag，并同步进 users_cache。

    旧实现只改了会话、没改 users_cache：/api/requests/check 仍会命中 60~600s 的
    旧用户缓存，把刚换的头像覆盖回旧图或默认首字母，表现就是「换了头像没保存」。
    返回 {(which, uid): tag}；读不到 tag 时用一次性版本号兜底（?v= 只用于缓存区分）。
    """
    from app.core import users_cache as _uc
    tags = {}
    for w, mu in ok_whichs:
        tg = ""
        try:
            ur = _adapter(w).get(f"/Users/{mu}", timeout=6)
            if ur is not None and ur.status_code == 200:
                tg = str((ur.json() or {}).get("PrimaryImageTag") or "")
        except Exception:
            tg = ""
        if not tg:
            tg = "t%d" % int(time.time() * 1000)
        tags[(w, str(mu))] = tg
        try:
            _uc.patch_user(w, str(mu), PrimaryImageTag=tg)
        except Exception:
            pass
        _purge_avatar_files(mu)
    try:
        _uc.invalidate()
    except Exception:
        pass
    return tags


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
        # 多 Emby：头像写入该用户所在的全部 Emby 实例（主实例失败才报错）
        members = _member_ids(user_id)
        ok_any = False
        ok_whichs = []
        for which, muid in members:
            try:
                api = _adapter(which)
                api.delete(f"/Users/{muid}/Images/Primary")
                r = api.post(f"/Users/{muid}/Images/Primary", data=b64, headers={"Content-Type": c_type})
                if r.status_code in (200, 201, 204):
                    ok_any = True
                    ok_whichs.append((which, muid))
            except Exception:
                pass
        if not ok_any and not em.emby2_configured():
            # 单台兼容：无映射时旧逻辑是直接按 user_id 写常规
            media_api.delete(f"/Users/{user_id}/Images/Primary")
            r0 = media_api.post(f"/Users/{user_id}/Images/Primary", data=b64, headers={"Content-Type": c_type})
            if r0.status_code in (200, 201, 204):
                ok_whichs.append((1, user_id))
        tags = _readback_avatar_tags(ok_whichs)
        return {"status": "success", "PrimaryImageTag": next(iter(tags.values()), "")}
    except Exception as e: return {"status": "error", "message": str(e)}

@router.post("/api/manage/invite/gen")
def api_gen_invite(data: InviteGenModelLocal, request: Request):
    if not request.session.get("user"): return {"status": "error"}
    try:
        try:
            count = int(data.count) if data.count and int(data.count) > 0 else 1
        except (TypeError, ValueError):
            count = 1
        count = min(count, 50)
        scope = str(data.emby_scope or "1").strip().lower()
        if scope not in ("1", "2", "both"):
            scope = "1"
        # 追新未配置时：「常规、追新」降级为仅常规；「仅追新」明确拒绝，避免生成语义不符的邀请码
        if scope in ("2", "both") and not em.emby2_configured():
            if scope == "2":
                return {"status": "error", "message": "追新 Emby 当前未启用，无法生成「仅追新」邀请码"}
            scope = "1"
        codes = []
        created_at = datetime.datetime.now().isoformat()
        for _ in range(count):
            code = secrets.token_hex(3)
            query_db(
                "INSERT INTO invitations (code, days, created_at, template_user_id, emby_scope) VALUES (?, ?, ?, ?, ?)",
                (code, data.days, created_at, data.template_user_id, scope))
            codes.append(code)
        return {"status": "success", "codes": codes, "emby_scope": scope}
    except Exception as e: return {"status": "error", "message": str(e)}

@router.get("/api/manage/invites")
def api_get_invites(request: Request):
    if not request.session.get("user"): return {"status": "error"}
    try:
        rows = query_db("SELECT * FROM invitations ORDER BY created_at DESC")
        data = [dict(r) for r in rows] if rows else []
        return {"status": "success", "data": data, "emby2_enabled": em.emby2_configured()}
    except Exception as e: return {"status": "error", "message": str(e)}

@router.post("/api/manage/invites/batch")
def api_manage_invites_batch(data: InviteBatchModelLocal, request: Request):
    if not request.session.get("user"): return {"status": "error"}
    try:
        if data.action == "delete":
            for code in data.codes: query_db("DELETE FROM invitations WHERE code = ?", (code,))
            return {"status": "success", "message": "删除成功"}
        return {"status": "error", "message": "不支持的批量操作"}
    except Exception as e: return {"status": "error", "message": str(e)}

def _fetch_name_for_uid(uid):
    """从任一 Emby 实例取该用户的名字（优先映射里的各成员）。"""
    for which, muid in _member_ids(uid):
        try:
            r = _adapter(which).get(f"/Users/{muid}", timeout=5)
            if r.status_code == 200:
                nm = str((r.json() or {}).get("Name") or "").strip()
                if nm:
                    return nm
        except Exception:
            continue
    link = _find_link_by_uid(uid)
    if link:
        return str(link.get("name") or "")
    return ""


def _instance_users(which):
    """拉某台 Emby 的用户列表；失败返回 None（与「空列表」严格区分）。"""
    try:
        return em._fetch_users(which)
    except Exception:
        return None


def _pick_id(users, key):
    """在用户列表里按归一化用户名精确匹配，返回 Id（找不到空串）。"""
    for u in users or []:
        if _norm_name(u.get("Name")) == key:
            return str(u.get("Id") or "")
    return ""


def _apply_emby_membership(name, want1, want2, password=None, uid_hint=""):
    """按管理员勾选结果同步该用户名在两台 Emby 中的存在状态。

    - 勾选但不存在 → 用当前用户名在该台创建（并同步同一份密码）；
    - 勾选且已存在 → 直接关联，不重复创建；
    - 取消勾选 → 删除该台中的同名账号（不存在则跳过）。
    返回 (ok, message, link_row)。

    三条线上踩过的坑，这里都是硬约束：
    1) 一律用「用户名在**实时用户列表**里的精确匹配」定位账号，不用映射表里的 Id。
       映射表会滞后（删号重注册后 Id 变了、表里还是旧的），按旧 Id 删会打空，
       状态还会显示成「另一台」。
    2) 拉不到某台用户列表时**绝不删除、也不清空该台映射**，只告警。
       以前上游抖动被当成「这台没有该账号」，结果既没删掉该删的号，
       又把映射清空，列表就显示成删了另一台。
    3) 需要新建账号但没给密码时直接报错。Emby 密码不可读，只能两端同时重设成
       同一个值，否则新账号没有密码根本登录不了。
    """
    nm = str(name or "").strip()
    if not nm:
        return False, "无法识别用户名", None
    key = _norm_name(nm)
    old_link = em.link_row(nm, query_db) or {}

    e1_users = _instance_users(1)
    e2_users = _instance_users(2) if em.emby2_configured() else []
    e1_known = e1_users is not None
    e2_known = e2_users is not None

    e1_real = _pick_id(e1_users, key) if e1_known else ""
    e2_real = _pick_id(e2_users, key) if (e2_known and em.emby2_configured()) else ""

    warnings = []
    # 勾选的一台拿不到用户列表 → 无法确认账号在不在，直接中止（绝不当成「不存在」去乱建/乱清映射）
    if want1 and not e1_known:
        return False, "常规 Emby 暂时无法连接，本次勾选未做任何改动，请稍后重试", None
    if want2 and em.emby2_configured() and not e2_known:
        return False, "追新 Emby 暂时无法连接，本次勾选未做任何改动，请稍后重试", None

    need_create = []
    if want1 and not e1_real:
        need_create.append(1)
    if want2 and em.emby2_configured() and not e2_real:
        need_create.append(2)
    if need_create and not password:
        which_txt = "、".join("常规" if w == 1 else "追新" for w in need_create)
        return False, (f"该用户在{which_txt} Emby 里还没有账号，请先在「重置密码」里填写密码再保存："
                       "Emby 密码无法读取，只能两端同时设成同一个值，否则新建的账号没有密码登录不了"), None
    if need_create and password:
        # 新建出来的账号同样必须是强密码（不管建在常规还是追新）
        from app.core.password_policy import check_password
        ok_pw, why_pw = check_password(password, nm)
        if not ok_pw:
            return False, "密码强度不足：" + why_pw, None

    # ---- 取消勾选：只删「实时列表里按名字精确命中的那个账号」----
    if not want1:
        if e1_known and e1_real:
            em._delete_user_on(1, e1_real)
            e1_real = ""
        elif not e1_known:
            warnings.append("常规 Emby 暂时连不上，未做删除")
            e1_real = str(old_link.get("emby1_id") or "").strip()   # 保留原映射
    if not want2 and em.emby2_configured():
        if e2_known and e2_real:
            em._delete_user_on(2, e2_real)
            e2_real = ""
        elif not e2_known:
            warnings.append("追新 Emby 暂时连不上，未做删除")
            e2_real = str(old_link.get("emby2_id") or "").strip()

    # ---- 勾选：不存在则创建（带同一份密码），已存在直接关联 ----
    for which in need_create:
        ok, rid, st = em._create_user_on(which, nm, password=password)
        if not ok:
            if str(rid) == "exists":
                # 并发下别人刚好建好了：回读一次按名字认领
                users = _instance_users(which)
                rid2 = _pick_id(users, key) if users is not None else ""
                if rid2:
                    if which == 1:
                        e1_real = rid2
                    else:
                        e2_real = rid2
                    continue
                return False, "该用户名在目标 Emby 中已存在，请刷新列表后重试", None
            return False, f"在{'常规' if which == 1 else '追新'} Emby 创建账号失败：{rid}", None
        if which == 1:
            e1_real = str(rid)
        else:
            e2_real = str(rid)

    # ---- 需要建号但拿不到列表的那一台：不能当成「已建好」，明确报错 ----
    if want1 and not e1_real:
        return False, "该用户在面板所在的常规 Emby 中已找不到账号，请刷新列表后重试", None

    primary_id = str(uid_hint or "").strip() or e1_real or e2_real or str(old_link.get("primary_id") or "").strip()
    em._save_link(nm, emby1_id=e1_real or None, emby2_id=e2_real or None, primary_id=primary_id, q=query_db)
    return True, "；".join(warnings), {"name": nm, "emby1_id": e1_real, "emby2_id": e2_real, "primary_id": primary_id}



def _apply_policy_overrides(p, data, fields=None):
    """把前端显式提交的权限字段覆盖到策略对象 p 上（原样返回）。

    fields：请求体里实际出现的字段集合（Pydantic fields_set）。只覆盖「本次真的
    提交了」的字段，未提交的字段保持 p 中最新的值不动 —— 避免只改备注/到期时把
    旧权限快照整份写回，或把别的窗口改过的权限覆盖回去。fields=None 保持旧行为。
    """
    def _has(name):
        return fields is None or name in fields

    if _has('is_disabled') and data.is_disabled is not None:
        p['IsDisabled'] = data.is_disabled
        if not data.is_disabled: p['LoginAttemptsBeforeLockout'] = -1
    if _has('enable_all_folders') and data.enable_all_folders is not None:
        p['EnableAllFolders'] = bool(data.enable_all_folders)
        p['EnabledFolders'] = [str(x) for x in data.enabled_folders] if not p['EnableAllFolders'] and data.enabled_folders is not None else []
    if _has('excluded_sub_folders') and data.excluded_sub_folders is not None:
        p['ExcludedSubFolders'] = data.excluded_sub_folders
    if _has('enable_downloading') and data.enable_downloading is not None:
        p['EnableContentDownloading'] = data.enable_downloading
        p['EnableSyncTranscoding'] = data.enable_downloading
    if _has('enable_video_transcoding') and data.enable_video_transcoding is not None:
        p['EnableVideoPlaybackTranscoding'] = data.enable_video_transcoding
        p['EnablePlaybackRemuxing'] = data.enable_video_transcoding
    if _has('enable_audio_transcoding') and data.enable_audio_transcoding is not None:
        p['EnableAudioPlaybackTranscoding'] = data.enable_audio_transcoding
    if _has('max_parental_rating') and data.max_parental_rating is not None:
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
        if not _has(_attr):
            continue
        _val = getattr(data, _attr, None)
        if _val is not None:
            p[_pkey] = bool(_val)
    if _has('simultaneous_stream_limit') and data.simultaneous_stream_limit is not None:
        _lim = int(data.simultaneous_stream_limit)
        if _lim >= 0: p['SimultaneousStreamLimit'] = _lim
    if _has('blocked_tags') and data.blocked_tags is not None:
        p['BlockedTags'] = [x.strip() for x in re.split(r"[,，\s]+", str(data.blocked_tags)) if x.strip()]
    return p


@router.post("/api/manage/user/update")
def api_manage_user_update(data: UserUpdateModelEx, request: Request):
    if not request.session.get("user"): return {"status": "error"}
    try:
        if data.password:
            from app.core.password_policy import check_password
            _ln = _find_link_by_uid(data.user_id)
            _pw_user = str((_ln or {}).get("name") or "").strip()
            ok_pw, why_pw = check_password(data.password, _pw_user or None)
            if not ok_pw:
                return {"status": "error", "message": "密码强度不足：" + why_pw}

        # 显式传入了哪些字段（Pydantic v2/v1 兼容）：只更新真正提交的字段，
        # 这样「只保存常规 / 只保存追新」的局部提交不会覆盖另一类配置。
        try:
            _fs = set(getattr(data, "model_fields_set", None) or getattr(data, "__fields_set__", set()) or set())
        except Exception:
            _fs = set()
        target_which = data.target_which if data.target_which in (1, 2) else None

        # ===== 多 Emby：先按勾选结果同步该用户名在两台 Emby 中的存在状态 =====
        uname = ""
        member_override = None
        member_warn = ""
        _mem_submitted = ("emby1" in _fs) or ("emby2" in _fs) or (data.emby1 is not None) or (data.emby2 is not None)
        if _mem_submitted:
            uname = _fetch_name_for_uid(data.user_id)
            cur_members = _member_ids(data.user_id)
            cur1 = any(w == 1 for w, _ in cur_members)
            cur2 = any(w == 2 for w, _ in cur_members)
            want1 = data.emby1 if data.emby1 is not None else cur1
            want2 = data.emby2 if data.emby2 is not None else cur2
            if want2 and not em.emby2_configured():
                want2 = False
            if not uname:
                # 无法从 Emby 取到用户名：只要勾选状态没变化就跳过（单台 / 上游临时不可用时不至于整单失败）
                if bool(want1) == cur1 and bool(want2) == cur2:
                    pass
                else:
                    return {"status": "error", "message": "无法识别该用户的用户名"}
            else:
                okm, msgm, linkm = _apply_emby_membership(
                    uname, bool(want1), bool(want2), password=data.password, uid_hint=data.user_id)
                if not okm:
                    return {"status": "error", "message": msgm}
                if linkm:
                    # 直接用刚写回的映射拼成员列表：新建账号的 Id 还没进缓存，
                    # 再查 _member_ids 可能拿到旧值，导致密码/策略写不到新账号上。
                    members_now = []
                    if str(linkm.get("emby1_id") or "").strip():
                        members_now.append((1, str(linkm.get("emby1_id"))))
                    if str(linkm.get("emby2_id") or "").strip() and em.emby2_configured():
                        members_now.append((2, str(linkm.get("emby2_id"))))
                    member_override = members_now
                    member_warn = msgm

        # ===== 多 Emby：密码 / 策略目标 =====
        members = member_override if member_override is not None else _member_ids(data.user_id)
        if target_which is not None:
            # 只处理被编辑的那一台
            _target_member = next(((w, mu) for w, mu in members if int(w) == target_which and mu), None)
            if _target_member is None:
                return {"status": "error",
                        "message": ("该账号不在追新 Emby" if target_which == 2 else "该账号不在常规 Emby")}
            policy_members = [_target_member]
            target_uid = str(_target_member[1])
        else:
            policy_members = sorted(members, key=lambda x: 0 if x[0] == 1 else 1)
            target_uid = str(data.user_id)

        # ===== 面板权益：共享字段两台一致，并发上限按台独立（只改当前编辑的这台） =====
        from app.core import personal as _pm
        canon = _pm.canonical_of(target_uid, q=query_db) or target_uid
        for _w, _mu in (members or []):
            if _mu:
                try:
                    _pm.ensure_row(_mu, canonical=canon, q=query_db, name=uname or "", which=_w)
                except Exception:
                    pass
        try:
            _pm.ensure_row(target_uid, canonical=canon, q=query_db, name=uname or "")
        except Exception:
            pass
        if not query_db("SELECT 1 FROM users_meta WHERE user_id = ?", (canon,), one=True):
            query_db("INSERT OR IGNORE INTO users_meta (user_id, points, req_quota) VALUES (?, 0, -1)", (canon,))
        # 到期 / VIP / 备注：账号共享；只写本次提交了的字段（未传字段保持已保存值）
        shared_updates = {}
        if "expire_date" in _fs:
            shared_updates["expire_date"] = data.expire_date if data.expire_date else None
        if "is_vip" in _fs:
            shared_updates["is_vip"] = 1 if data.is_vip else 0
        if "remark" in _fs:
            shared_updates["remark"] = data.remark or ""
        if shared_updates:
            try:
                _pm.update_shared(canon, shared_updates, canonical=canon, q=query_db)
            except Exception:
                _sets = ", ".join("%s = ?" % k for k in shared_updates.keys())
                query_db("UPDATE users_meta SET %s WHERE user_id = ?" % _sets,
                         tuple(shared_updates.values()) + (canon,))
        # 并发上限按台独立：只写当前编辑的这台对应的那一行（另一台保持自己的值）
        if "max_concurrent" in _fs:
            query_db("UPDATE users_meta SET max_concurrent = ? WHERE user_id = ?",
                     (data.max_concurrent, target_uid))
        # 求片额度账号通用（canonical 同步另一台行）
        if data.req_quota is not None:
            queta_val = max(-1, int(data.req_quota))
            try:
                _pm.update_shared(canon, {"req_quota": queta_val}, canonical=canon, q=query_db)
            except Exception:
                query_db("UPDATE users_meta SET req_quota = ? WHERE user_id = ?", (queta_val, canon))
        members_sorted = policy_members
        # 下载/播放权限这类「用户以为自己已经禁掉了」的开关，顺手在本地记一份。
        # 后面若某台写入失败，列表页能据此提示「其实没生效」，而不是静默骗人。
        _policy_fail = []
        if data.password:
            # 密码是两台共用的：改密同步该账号所在的所有 Emby（唯一的联动例外）
            for which, muid in members:
                if not muid:
                    continue
                try:
                    _adapter(which).post(f"/Users/{muid}/Password", json={"Id": muid, "NewPw": data.password})
                except Exception:
                    pass
            try:
                from app.services import weak_pw_guard as _wpg
                _wpg.clear_weak(canon or data.user_id, "admin_legacy_update")
                if canon and canon != data.user_id:
                    _wpg.clear_weak(data.user_id, "admin_legacy_update")
            except Exception:
                pass

        # 取主实例用于获取用户名与模板策略
        src_policy = None
        if data.apply_template_id:
            for which, muid in members_sorted:
                try:
                    src_res = _adapter(which).get(f"/Users/{data.apply_template_id}", timeout=5)
                    if src_res.status_code == 200:
                        src_policy = src_res.json().get('Policy', {})
                        break
                except Exception:
                    continue

        # 只有本次真正提交了权限字段（或有模板克隆）才写 Policy：
        # 只改备注/到期/密码时不再做无意义的读-改-写，减少并发覆盖窗口。
        _policy_fields = {
            _k for _k in (
                'is_disabled', 'enable_all_folders', 'enabled_folders', 'excluded_sub_folders',
                'enable_downloading', 'enable_video_transcoding', 'enable_audio_transcoding',
                'max_parental_rating', 'simultaneous_stream_limit', 'blocked_tags',
                'enable_media_playback', 'enable_playback_remuxing',
                'enable_subtitle_downloading', 'enable_subtitle_management',
                'enable_content_deletion', 'enable_media_conversion',
                'enable_live_tv', 'enable_live_tv_management', 'enable_remote_access',
                'enable_remote_control_of_other_users', 'enable_shared_device_control',
                'allow_camera_upload', 'enable_sync_transcoding',
                'is_hidden', 'is_hidden_remotely', 'enable_all_devices',
            ) if _k in _fs
        }
        if not uname:
            uname = _fetch_name_for_uid(data.user_id) or str(data.user_id)
        if data.apply_template_id and src_policy is None:
            _policy_fail.append("模板策略读取失败")
            logger.warning(f"[管理] 模板策略读取失败 template={data.apply_template_id}")
        for which, muid in members_sorted:
            if not muid:
                continue
            if not _policy_fields and src_policy is None:
                continue
            _lbl = '常规' if which == 1 else '追新'
            # 在账号锁内读取最新 Policy，只把本次提交的字段合并进去再整份回写：
            # 1) 不会清空未提交的权限；2) 不会把并发路径（守护线程/机器人/续期）
            # 刚写入的修改覆盖回旧值。
            from app.core import policy_io as _pio

            def _mut(p, _which=which):
                # 🔥 如果前端执行了“获取预设”，优先使用全量克隆覆盖一次底层属性
                if src_policy is not None:
                    p = clone_policy(p, src_policy, data.copy_library, data.copy_policy, data.copy_parental)
                return _apply_policy_overrides(p, data, _policy_fields)

            ok_w, err_w, _p_final = _pio.patch(which, muid, _mut, timeout=10)
            if not ok_w:
                # 读/写失败必须留痕并回传给前端，绝不能静默当作保存成功。
                _policy_fail.append(f"{_lbl} {err_w}")
                logger.warning(f"[管理] 策略写入失败 user={muid} which={which}: {err_w}")

        # ===== 保留会员赠送茉莉币（账号共享：canonical 余额 + 同步另一台行） =====
        if data.gift_points:
            try:
                g = int(data.gift_points)
            except Exception:
                g = 0
            if g != 0:
                pr = query_db("SELECT points FROM users_meta WHERE user_id = ?", (canon,), one=True)
                cur_p = 0
                try: cur_p = int(pr['points'] or 0) if pr else 0
                except Exception: cur_p = 0
                new_p = max(0, cur_p + g)
                try:
                    _pm.update_shared(canon, {"points": new_p}, canonical=canon, q=query_db)
                except Exception:
                    query_db("UPDATE users_meta SET points = ? WHERE user_id = ?", (new_p, canon))
                try:
                    query_db("INSERT INTO point_logs (user_id, username, action, amount, balance) VALUES (?, ?, ?, ?, ?)",
                             (canon, uname, "管理员赠送茉莉币" if g > 0 else "管理员扣减茉莉币", g, new_p))
                except Exception:
                    pass
                try:
                    _ntargets = [canon]
                    try:
                        _ntargets = _pm.link_member_uids(canon, q=query_db) or [canon]
                    except Exception:
                        _ntargets = [canon]
                    for _nt in _ntargets:
                        try:
                            add_sys_notification("points", "管理员调整了你的茉莉币",
                                                 f"本次 {'+' if g > 0 else ''}{g} 茉莉币，当前余额 {new_p}。", "/me",
                                                 user_id=_nt)
                        except Exception:
                            pass
                except Exception:
                    pass

        invalidate_users()   # 策略/备注改完，用户列表与报表里的名字不能还是旧的
        msg = "用户信息已更新"
        if _policy_fail:
            msg += "（注意：策略未写入 " + "、".join(_policy_fail) + "，请重试）"
        if member_warn:
            msg += "（" + member_warn + "）"
        return {"status": "success", "message": msg, "policy_failed": _policy_fail,
                "which": target_which}
    except Exception as e: return {"status": "error", "message": str(e)}


def _gen_strong_password(username: str = "") -> str:
    """生成满足强密码规则（且不含用户名）的初始密码。"""
    from app.core.password_policy import check_password
    try:
        from app.services import admin_ops as _ao
        _gen = _ao._gen_password
    except Exception:
        import random, string as _str
        _alpha = "".join(c for c in (_str.ascii_letters + _str.digits) if c not in "0O1lI")
        _gen = lambda n=12: "".join(random.choice(_alpha) for _ in range(n))
    pw = ""
    for _ in range(40):
        pw = _gen(12)
        if check_password(pw, username or None)[0]:
            return pw
    return pw


@router.post("/api/manage/user/new")
def api_manage_user_new(data: NewUserModelEx, request: Request):
    if not request.session.get("user"): return {"status": "error"}
    try:
        nm = str(data.name or "").strip()
        if not nm:
            return {"status": "error", "message": "用户名不能为空"}
        # 强密码：填了就必须过强密码规则；留空则自动生成一个强密码
        pw = str(data.password or "").strip()
        if pw:
            from app.core.password_policy import check_password
            ok_pw, why_pw = check_password(pw, nm)
            if not ok_pw:
                return {"status": "error", "message": "密码强度不足：" + why_pw}

        # ===== 查重 + 建号 + 写映射串行执行（跨台全局不重名，防并发）=====
        with em.NAME_LOCK:
            # 多 Emby：用户名查重（两台 + 面板都不能重；某台拉不到名单就拒绝，不能当没重名）
            taken = em.lookup_name_exists(nm, check_emby2=em.emby2_configured(), q=query_db)
            taken_msg = em.name_conflict_message(taken)
            if taken_msg:
                return {"status": "error", "message": taken_msg}

            # 初始密码留空：自动生成强密码（创建出来的账号也绝不允许无密码/弱密码）
            generated_pw = ""
            if not pw:
                pw = _gen_strong_password(nm)
                generated_pw = pw

            # 目标实例：前端显式传入优先；未传时常规必建，配了追新则两台同名创建
            if data.emby1 is None and data.emby2 is None:
                want1, want2 = True, em.emby2_configured()
            else:
                want1 = True if data.emby1 is None else bool(data.emby1)
                want2 = bool(data.emby2) if em.emby2_configured() else False
            if not want1 and not want2:
                return {"status": "error", "message": "请至少选择一台 Emby"}

            # 模板在各台 Emby 中的对应 Id（同名账号 Id 不同）
            tpl_ids = {}
            if data.template_user_id:
                tpl_ids = {w: mu for w, mu in _member_ids(data.template_user_id)}

            created = []   # [(which, uid)]
            for which in ([1] if want1 else []) + ([2] if want2 else []):
                src_policy = None
                if data.template_user_id:
                    tid = tpl_ids.get(which) or (data.template_user_id if which == 1 else None)
                    if not tid and which == 2:
                        # 模板只存在于常规时，用常规策略克隆到追新
                        try:
                            r1 = media_api.get(f"/Users/{tpl_ids.get(1, data.template_user_id)}", timeout=5)
                            if r1.status_code == 200:
                                src_policy = r1.json().get('Policy', {})
                        except Exception:
                            src_policy = None
                    elif tid:
                        src_policy = em.fetch_template_policy(which, tid)
                ok, rid, st = em._create_user_on(
                    which, nm, password=pw, template_policy=src_policy,
                    enable_all_folders=data.copy_library, enabled_folders=None, excluded_sub_folders=None,
                    timeout=8,
                )
                if not ok:
                    for w_done, u_done in created:
                        em._delete_user_on(w_done, u_done)
                    if str(rid) == "exists":
                        return {"status": "error", "message": "用户名已被使用"}
                    return {"status": "error", "message": f"创建失败: {rid}"}
                created.append((which, rid))

            e1_id = next((u for w, u in created if w == 1), "")
            e2_id = next((u for w, u in created if w == 2), "")
            new_id = e1_id or e2_id
            em._save_link(nm, emby1_id=e1_id or None, emby2_id=e2_id or None, primary_id=new_id, q=query_db)

        v_exp = data.expire_date if data.expire_date else None
        v_max = data.max_concurrent
        v_vip = 1 if data.is_vip else 0
        v_remark = data.remark if data.remark else ""
        from app.core import personal as _pm
        canon = e1_id or e2_id or new_id
        # 每台各建自己的行：创建时间取各自 Emby 的 DateCreated；共享字段（到期/VIP/备注）一致；
        # 并发上限只作初始值，之后两台分别设置不同步。
        for _w, _k in ((1, e1_id), (2, e2_id)):
            if not _k:
                continue
            _born = ""
            try:
                _ur = _adapter(_w).get(f"/Users/{_k}", timeout=5)
                if _ur is not None and getattr(_ur, "status_code", 0) == 200:
                    _born = _pm.born_str(_ur.json() or {})
            except Exception:
                _born = ""
            _pm.ensure_row(_k, canonical=canon, q=query_db, name=nm, which=_w, born=_born)
            if _born:
                try:
                    query_db("UPDATE users_meta SET created_at = ? WHERE user_id = ?", (_born, _k))
                except Exception:
                    pass
        if not query_db("SELECT 1 FROM users_meta WHERE user_id = ?", (canon,), one=True):
            query_db("INSERT OR IGNORE INTO users_meta (user_id, points, req_quota) VALUES (?, 0, -1)", (canon,))
        try:
            _pm.ensure_row(canon, canonical=canon, q=query_db, name=nm, which=1)
            _pm.update_shared(canon, {"expire_date": v_exp, "is_vip": v_vip, "remark": v_remark},
                              canonical=canon, q=query_db)
        except Exception:
            pass
        for _w, _k in ((1, e1_id), (2, e2_id)):
            if _k:
                query_db("UPDATE users_meta SET max_concurrent = ? WHERE user_id = ?", (v_max, _k))

        invalidate_users()   # 新建用户后列表要立刻能看到
        msg = "用户创建成功"
        if generated_pw:
            msg += f"（初始密码：{generated_pw}，已自动生成强密码，请立即转告用户）"
        return {"status": "success", "message": msg,
                "generated_password": generated_pw,
                "emby1_id": e1_id, "emby2_id": e2_id}
    except Exception as e: return {"status": "error", "message": str(e)}

@router.delete("/api/manage/user/{user_id}")
def api_manage_user_delete(user_id: str, request: Request, which: int = 0):
    """网页端注销账号。

    带 which=1/2（常规 / 追新标签页点注销）：只删该台上的这一个账号，另一台账号与共享
    权益保留，符合「网页端可以单账号删除」。
    不带 which：整个账号注销，两台 Emby 一起删（admin_ops.delete_user 统一保证，
    任一台连不上 / 删失败都不清理面板数据与映射，保留以便重试补删）。
    """
    if not request.session.get("user"): return {"status": "error"}
    if which in (1, 2):
        members = [(w, mu) for w, mu in _member_ids(user_id) if int(w) == which]
        others = [(w, mu) for w, mu in _member_ids(user_id) if int(w) != which]
        if not members:
            return {"status": "error", "message": "该 Emby 上没有这个账号"}
        ok = False
        for w, mu in members:
            try:
                r = _adapter(w).delete(f"/Users/{mu}")
                sc = 200 if r is None else int(getattr(r, "status_code", 200) or 0)
                if sc in (200, 204, 404):
                    ok = True
            except Exception:
                pass
        if not ok:
            return {"status": "error", "message": "删除失败，请稍后重试"}
        name = _fetch_name_for_uid(user_id)
        if not others:
            # 该账号已无另一台记录 → 等同整个注销，清面板数据与映射
            try:
                from app.core import personal as _pm
                _pm.purge_rows(user_id, extra=[mu for _w, mu in members], q=query_db)
            except Exception:
                query_db("DELETE FROM users_meta WHERE user_id = ?", (user_id,))
            if name:
                em._forget_link(name, query_db)
        elif name:
            # 另一台还有账号：只把这一台的 id 从映射里摘掉
            try:
                if which == 1:
                    em._save_link(name, emby1_id=None, q=query_db)
                else:
                    em._save_link(name, emby2_id=None, q=query_db)
            except Exception:
                pass
        invalidate_users()
        return {"status": "success", "which": which}

    from app.services import admin_ops as _ao
    try:
        _ao.delete_user(user_id, q=query_db)
    except _ao.OpError as e:
        return {"status": "error", "message": str(e)}
    except Exception as e:
        return {"status": "error", "message": f"删除失败: {e}"}
    invalidate_users()   # 删号后列表/报表不能还挂着这个名字
    return {"status": "success"}

@router.get("/api/manage/users/plays30")
def api_manage_users_plays30(request: Request, which: int = 1):
    """用户管理列表的「30 日播放」列：按台返回 {UserId: 播放次数}（120s 缓存）。"""
    if not request.session.get("user"):
        return {"status": "error"}
    w = 2 if int(which or 1) == 2 else 1

    def _work():
        out = {}
        try:
            with playback_source(w):
                rows = query_db(
                    "SELECT UserId AS u, COUNT(*) AS c FROM PlaybackActivity "
                    "WHERE DateCreated >= date('now', 'localtime', '-30 days') GROUP BY UserId"
                ) or []
            for r in rows:
                out[str(r["u"])] = int(r["c"] or 0)
        except Exception:
            pass
        return out

    try:
        from app.routers import stats as _S
        data = _S._stats_cached(("plays30", w), 120, _work)
        return {"status": "success", "data": data or {}, "which": w}
    except Exception as e:
        return {"status": "error", "message": str(e)[:120], "data": {}}


@router.get("/api/manage/users/batch_progress")
def api_manage_users_batch_progress(job_id: str, request: Request):
    """批量任务进度：前端按 job_id 轮询，不再靠一个长连接死等。"""
    if not request.session.get("user"): return {"status": "error"}
    job = _BATCH_JOBS.get(str(job_id or ""))
    if not job:
        return {"status": "error", "message": "任务不存在或已过期"}
    return {"status": "success", "data": dict(job)}


@router.post("/api/manage/users/batch")
def api_manage_users_batch(data: BatchActionModelLocal, request: Request):
    if not request.session.get("user"): return {"status": "error"}
    # 类别作用域：只处理当前标签页下的用户，不属于当前类别的 id 直接忽略，避免误伤
    _cat = _normalize_category(data.category or data.scope)
    if _cat:
        _cmap = _category_by_uid()
        _scoped, _seen = [], set()
        _skipped = 0

        def _flags_of_uid(_uid):
            _f = _cmap.get(str(_uid))
            if _f:
                return _f
            try:
                _ms = _member_ids(_uid)
                _in1 = any(int(w) == 1 for w, _m in _ms)
                _in2 = any(int(w) == 2 for w, _m in _ms)
                return (_in1, _in2)
            except Exception:
                return (False, False)

        for _uid in data.user_ids:
            _key = str(_uid)
            if _key in _seen:
                continue
            _in1, _in2 = _flags_of_uid(_uid)
            if _flags_in_category(_in1, _in2, _cat):
                _scoped.append(_uid)
                _seen.add(_key)
            else:
                _skipped += 1
        if not _scoped:
            return {"status": "error", "message": "当前类别下没有可操作的用户"}
        data.user_ids = _scoped
    # 常规/追新标签页下按台执行：只改该台账号，不影响另一台的配置与账号状态
    if _cat == "regular":
        data.which = 1
    elif _cat == "fresh":
        data.which = 2
    else:
        data.which = None
    if data.action == "apply_template":
        # 全量克隆：改成后台任务，立刻返回 job_id，前端轮询进度
        with _BATCH_JOBS_LOCK:
            now = time.time()
            for k in list(_BATCH_JOBS.keys()):
                if now - float(_BATCH_JOBS[k].get("finished_at") or now) > _BATCH_JOB_KEEP:
                    _BATCH_JOBS.pop(k, None)
            for j in _BATCH_JOBS.values():
                if j.get("state") == "running":
                    return {"status": "error",
                            "message": "已有批量任务在执行（%d/%d），请等它跑完" % (j.get("done", 0), j.get("total", 0)),
                            "job_id": j.get("id")}
            jid = uuid.uuid4().hex[:12]
            # 任务中心运行卡要显示「批量套用「模板名」 → 常规厅 N 位用户」，这里把标题/参数一起存下
            _tpl_name = ""
            if data.action == "apply_template" and data.value:
                try:
                    _tpl_name = _fetch_name_for_uid(data.value) or ""
                except Exception:
                    _tpl_name = ""
            _scope_lbl = {1: "常规厅", 2: "追新厅"}.get(int(data.which) if data.which in (1, 2) else 0, "")
            _title = ("批量套用「%s」" % (_tpl_name or "模板")) if data.action == "apply_template" else "批量任务"
            job = {"id": jid, "action": data.action, "total": len(data.user_ids),
                   "done": 0, "ok": 0, "failed": 0, "state": "running",
                   "title": _title, "scope": _scope_lbl,
                   "payload": {"action": data.action, "value": data.value or "",
                               "copy_library": bool(data.copy_library), "copy_policy": bool(data.copy_policy),
                               "copy_parental": bool(data.copy_parental),
                               "which": data.which, "category": data.category or data.scope or ""},
                   "message": "", "started_at": time.time(), "finished_at": None}
            _BATCH_JOBS[jid] = job
        threading.Thread(target=_run_batch_job, args=(jid, data), daemon=True, name="batch-template").start()
        return {"status": "success", "job_id": jid, "async": True, "total": job["total"],
                "message": "批量任务已启动"}
    return _run_batch_sync(data, None)


def _run_batch_job(job_id, data):
    job = _BATCH_JOBS.get(job_id)
    prog = {"done": 0, "ok": 0, "failed": 0, "fail_items": []}
    try:
        res = _run_batch_sync(data, prog)
        with _BATCH_JOBS_LOCK:
            if job is not None:
                job.update(prog)
                job["state"] = "done" if res.get("status") == "success" else "error"
                job["message"] = res.get("message", "")
    except Exception as e:
        with _BATCH_JOBS_LOCK:
            if job is not None:
                job.update(prog)
                job["state"] = "error"
                job["message"] = str(e)
    finally:
        with _BATCH_JOBS_LOCK:
            if job is not None:
                job["finished_at"] = time.time()
        # 写入任务流水（任务中心「最近任务 / 失败明细」用）
        try:
            if job is not None:
                from app.services import task_runs as _tr
                _st_ts = float(job.get("started_at") or time.time())
                _fn_ts = float(job.get("finished_at") or time.time())
                _fmt = lambda t: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))
                _fis = []
                for _it in (job.get("fail_items") or [])[:20]:
                    _uid = str(_it.get("uid") if isinstance(_it, dict) else _it)
                    _nm = ""
                    try:
                        _nm = _user_name_cached(_uid)
                    except Exception:
                        _nm = ""
                    _fis.append({"uid": _uid, "name": _nm or _uid,
                                 "reason": "Emby 无响应或账号不存在"})
                _extra = {"payload": job.get("payload") or {}, "total": int(job.get("total") or 0),
                          "ok": int(job.get("ok") or 0), "failed": int(job.get("failed") or 0),
                          "fail_items": _fis, "scope": job.get("scope") or ""}
                _tr.record(
                    "batch:" + str(job_id), job.get("title") or "批量任务",
                    "Completed" if job.get("state") == "done" else "Failed",
                    started_at=_fmt(_st_ts), finished_at=_fmt(_fn_ts),
                    detail=job.get("message") or "",
                    extra=_extra,
                )
        except Exception:
            pass


def _user_name_cached(uid):
    """从用户缓存里查名字（不额外请求 Emby）；查不到返回空串。"""
    uid = str(uid or "")
    if not uid:
        return ""
    try:
        from app.core import users_cache as _uc
        for _getter in (_uc.get_users, _uc.get_users2):
            try:
                _lst, _err = _getter(nonblock=True)
            except Exception:
                _lst = None
            for _u in (_lst or []):
                if str(_u.get("Id") or "") == uid:
                    return str(_u.get("Name") or "")
    except Exception:
        pass
    return ""


def _run_batch_sync(data: BatchActionModelLocal, progress=None):
    try:
        src_policy = {}; src_max_concurrent = None; src_is_vip = 0
        src_policy_by_which = {}
        if data.action == "apply_template" and data.value:
            # 多 Emby：模板可能只在追新存在，按模板用户在各台的真实 Id 分别取策略
            t_meta = query_db("SELECT max_concurrent, is_vip FROM users_meta WHERE user_id = ?", (data.value,), one=True)
            src_max_concurrent = t_meta['max_concurrent'] if t_meta else None
            src_is_vip = t_meta['is_vip'] if t_meta and t_meta['is_vip'] else 0
            for w, mu in _member_ids(data.value):
                try:
                    r = _adapter(w).get(f"/Users/{mu}", timeout=5)
                    if r.status_code == 200:
                        src_policy_by_which[w] = r.json().get('Policy', {})
                except Exception:
                    pass
            if not src_policy_by_which:
                return {"status": "error", "message": "无法获取模板配置"}
            src_policy = src_policy_by_which.get(1) or next(iter(src_policy_by_which.values()))

        ok_n = 0
        fail_n = 0
        _scope_which = data.which if getattr(data, "which", None) in (1, 2) else None
        for uid in data.user_ids:
            uid_ok = False
            try:
                _all_members = _member_ids(uid)
                members = _all_members
                if _scope_which is not None:
                    members = [(w, mu) for w, mu in _all_members if int(w) == _scope_which]
                    if not members:
                        # uid 本身可能就是该台的 Id
                        members = [(_scope_which, uid)]
                if data.action == "delete":
                    # 网页端允许按台单账号删除：从常规 / 追新标签页删除（which=1/2）只删那一台，
                    # 另一台账号与映射保留（下次同步会自动校正映射）；通用类别（不带 which）才删两台。
                    name = _fetch_name_for_uid(uid)
                    any_ok = False
                    all_ok = True
                    for w, mu in members:
                        sc = 0
                        try:
                            r = _adapter(w).delete(f"/Users/{mu}")
                            sc = 200 if r is None else int(getattr(r, "status_code", 200) or 0)
                        except Exception:
                            sc = 0
                        if sc in (200, 204, 404):
                            any_ok = True
                        else:
                            all_ok = False
                    _partial = bool(_scope_which is not None and len(members) < len(_all_members))
                    if _partial:
                        # 网页端单账号删除：只删这一台账号，另一台账号、共享权益与映射保留，
                        # 由下次同步按真实账号情况校正映射
                        uid_ok = any_ok
                    else:
                        # 删两台（通用类别）：必须两台都删成功才清理面板数据与映射，
                        # 有一台失败就保留映射，重试时能把剩下那台补删，避免孤儿账号
                        uid_ok = all_ok and any_ok
                        if uid_ok:
                            try:
                                from app.core import personal as _pm
                                _pm.purge_rows(uid, extra=[mu for _w, mu in members], q=query_db)
                            except Exception:
                                query_db("DELETE FROM users_meta WHERE user_id = ?", (uid,))
                            if name:
                                em._forget_link(name, query_db)
                elif data.action in ["enable", "disable"]:
                    from app.core import policy_io as _pio
                    _want_dis = (data.action == "disable")
                    for w, mu in members:
                        try:
                            def _m(p, _want=_want_dis):
                                p['IsDisabled'] = _want
                                if not _want:
                                    p['LoginAttemptsBeforeLockout'] = -1
                                return None
                            ok_b, err_b, _pb = _pio.patch(w, mu, _m, timeout=8)
                            if ok_b:
                                uid_ok = True
                            else:
                                logger.warning(f"[批量] 启停策略写入失败 user={mu} which={w}: {err_b}")
                        except Exception as e:
                            logger.warning(f"[批量] 启停策略写入异常 user={mu} which={w}: {e}")
                elif data.action == "renew":
                    # 到期时间账号共享：按 canonical 到期统一延展后同步两台行
                    from app.core import personal as _pm
                    _canon = _pm.canonical_of(uid, q=query_db) or uid
                    for _w_r, _mu in (members or [(1, uid)]):
                        _pm.ensure_row(_mu, canonical=_canon, q=query_db, which=_w_r)
                    new_date = None
                    if data.value and data.value.startswith('+'):
                        days_to_add = int(data.value[1:])
                        row = query_db("SELECT expire_date FROM users_meta WHERE user_id = ?", (_canon,), one=True)
                        current_expire = row['expire_date'] if row and row['expire_date'] else None
                        if current_expire:
                            try:
                                base_date = datetime.datetime.strptime(str(current_expire)[:10], "%Y-%m-%d")
                                if base_date < datetime.datetime.now(): base_date = datetime.datetime.now()
                            except: base_date = datetime.datetime.now()
                        else: base_date = datetime.datetime.now()
                        new_date = (base_date + datetime.timedelta(days=days_to_add)).strftime("%Y-%m-%d")
                    else: new_date = data.value if data.value else None
                    try:
                        _pm.update_shared(_canon, {"expire_date": new_date}, canonical=_canon, q=query_db)
                    except Exception:
                        pass
                    uid_ok = True
                elif data.action in ("vip_on", "vip_off"):
                    v = 1 if data.action == "vip_on" else 0
                    from app.core import personal as _pm
                    _canon = _pm.canonical_of(uid, q=query_db) or uid
                    for _w_v, _mu in (members or [(1, uid)]):
                        _pm.ensure_row(_mu, canonical=_canon, q=query_db, which=_w_v)
                    try:
                        _pm.update_shared(_canon, {"is_vip": v}, canonical=_canon, q=query_db)
                    except Exception:
                        pass
                    uid_ok = True
                elif data.action == "points_add":
                    try:
                        delta = int(str(data.value or "0").strip())
                    except ValueError:
                        delta = 0
                    if delta:
                        from app.core import personal as _pm
                        _canon = _pm.canonical_of(uid, q=query_db) or uid
                        for _w_p, _mu in (members or [(1, uid)]):
                            _pm.ensure_row(_mu, canonical=_canon, q=query_db, which=_w_p)
                        pr = query_db("SELECT points FROM users_meta WHERE user_id = ?", (_canon,), one=True)
                        cur_pts = 0
                        try:
                            cur_pts = int(pr['points'] or 0) if pr else 0
                        except Exception:
                            cur_pts = 0
                        new_p = max(0, cur_pts + delta)
                        try:
                            _pm.update_shared(_canon, {"points": new_p}, canonical=_canon, q=query_db)
                        except Exception:
                            pass
                    uid_ok = True
                elif data.action in ("req_quota_add", "req_quota_set"):
                    # 求片额度账号通用：-1 = 不限；>=0 = 剩余次数
                    try:
                        n = int(str(data.value if data.value is not None else "0").strip())
                    except ValueError:
                        n = 0
                    from app.core import personal as _pm
                    _canon = _pm.canonical_of(uid, q=query_db) or uid
                    for _w_q, _mu in (members or [(1, uid)]):
                        _pm.ensure_row(_mu, canonical=_canon, q=query_db, which=_w_q)
                    row = query_db("SELECT req_quota FROM users_meta WHERE user_id = ?", (_canon,), one=True)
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
                    try:
                        _pm.update_shared(_canon, {"req_quota": newq}, canonical=_canon, q=query_db)
                    except Exception:
                        pass
                    uid_ok = True
                elif data.action == "apply_template":
                    # 多 Emby：模板策略按实例对应（两台都有同名账号则两台同时套用）
                    from app.core import policy_io as _pio
                    for w, mu in members:
                        try:
                            w_src = src_policy_by_which.get(w, src_policy)

                            def _m(p, _src=w_src):
                                # 🔥 核心：执行全量克隆覆盖，不会丢失包括 IsHidden 在内的任何权限！
                                return clone_policy(p, _src, data.copy_library, data.copy_policy, data.copy_parental)

                            ok_t, err_t, _pt = _pio.patch(w, mu, _m, timeout=8)
                            if ok_t:
                                uid_ok = True
                            else:
                                logger.warning(f"[批量] 套用模板写入失败 user={mu} which={w}: {err_t}")
                        except Exception as e:
                            logger.warning(f"[批量] 套用模板写入异常 user={mu} which={w}: {e}")
                    # 其他本地专属属性：VIP 账号共享（两台一致）；并发上限按台独立，
                    # 模板里的并发只写到各台自己的行（分别保存，不互相覆盖）
                    if data.copy_policy:
                        from app.core import personal as _pm
                        _canon = _pm.canonical_of(uid, q=query_db) or uid
                        for _w_c, _mu in (members or [(1, uid)]):
                            _pm.ensure_row(_mu, canonical=_canon, q=query_db, which=_w_c)
                        try:
                            _pm.update_shared(_canon, {"is_vip": src_is_vip}, canonical=_canon, q=query_db)
                        except Exception:
                            pass
                        for _w_c, _mu in (members or [(1, uid)]):
                            query_db("UPDATE users_meta SET max_concurrent = ? WHERE user_id = ?", (src_max_concurrent, _mu))
            except Exception:
                uid_ok = False
            finally:
                if uid_ok:
                    ok_n += 1
                else:
                    fail_n += 1
                    if progress is not None:
                        try:
                            progress.setdefault("fail_items", []).append({"uid": str(uid)})
                        except Exception:
                            pass
                if progress is not None:
                    progress["done"] = int(progress.get("done", 0)) + 1
                    progress["ok"] = ok_n
                    progress["failed"] = fail_n
        invalidate_users()   # 批量改策略/续期/额度后，列表里的字段要跟着变
        msg = f"成功 {ok_n} 个"
        if fail_n:
            msg += f"，失败 {fail_n} 个（Emby 无响应或账号不存在）"
        if progress is not None:
            progress["done"] = len(data.user_ids)
            progress["ok"] = ok_n
            progress["failed"] = fail_n
        if ok_n == 0 and fail_n > 0:
            return {"status": "error", "message": msg, "ok": ok_n, "failed": fail_n}
        return {"status": "success", "message": msg, "ok": ok_n, "failed": fail_n}
    except Exception as e: return {"status": "error", "message": str(e)}

@router.post("/api/manage/users/sync")
def api_manage_users_sync(request: Request):
    """从 Emby 导入：把两台 Emby 里有、本地 users_meta/映射表里没有的账号补登记一遍（同名合并）。"""
    if not request.session.get("user"): return {"status": "error"}
    try:
        res = media_api.get("/Users", timeout=8)
        if res.status_code != 200:
            return {"status": "error", "message": "Emby 无法连接"}
        emby_users = res.json() or []
        emby2_users = []
        if em.emby2_configured():
            try:
                r2 = _adapter(2).get("/Users", timeout=8)
                if r2.status_code == 200:
                    emby2_users = r2.json() or []
            except Exception:
                emby2_users = []
        existing = {r["user_id"] for r in (query_db("SELECT user_id FROM users_meta") or [])}
        now = datetime.datetime.now().isoformat()
        added = 0

        def _register(u, which, e1_id=None, e2_id=None, u_other=None):
            nonlocal added
            uid = u.get("Id")
            if not uid:
                return
            nm = str(u.get("Name") or "").strip()
            link = em.link_row(nm, query_db) if nm else None
            # 映射已有主键 → 已登记，跳过
            if link and str(link.get("primary_id") or "").strip():
                return
            if uid in existing:
                return
            # 创建时间按来源独立：每台用自己的 Emby DateCreated
            born_by_id = {}
            for _uu in (u, u_other):
                if isinstance(_uu, dict) and _uu.get("Id"):
                    born_by_id[str(_uu.get("Id"))] = _emby_born_str(_uu) or now
            born = _emby_born_str(u) or now
            # 通用账号两台各存一份个人行
            for _k in [x for x in (e1_id, e2_id) if x] or [uid]:
                if _k in existing:
                    continue
                query_db(
                    "INSERT OR IGNORE INTO users_meta (user_id, expire_date, created_at) VALUES (?, NULL, ?)",
                    (_k, born_by_id.get(str(_k), born)),
                )
                existing.add(_k)
            if nm:
                em._save_link(nm, emby1_id=e1_id if e1_id is not None else (uid if which == 1 else None),
                              emby2_id=e2_id if e2_id is not None else (uid if which == 2 else None),
                              primary_id=(e1_id or uid) if which == 1 else (e1_id or uid), q=query_db)
            added += 1

        # 先按同名合并：常规优先作为主键
        by_name = {}
        for u in emby_users:
            by_name[_norm_name(u.get("Name"))] = {"e1": u, "e2": None}
        for u in emby2_users:
            k = _norm_name(u.get("Name"))
            rec = by_name.setdefault(k, {"e1": None, "e2": None})
            rec["e2"] = u
        for rec in by_name.values():
            u1, u2 = rec.get("e1"), rec.get("e2")
            if u1 is not None:
                _register(u1, 1, e1_id=u1.get("Id"), e2_id=(u2 or {}).get("Id"), u_other=u2)
            elif u2 is not None:
                _register(u2, 2, e1_id=None, e2_id=u2.get("Id"))

        return {"status": "success", "added": added, "total": len(emby_users) + len(emby2_users)}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.get("/api/manage/users/export")
def api_manage_users_export(request: Request):
    """导出全部用户为 CSV（带 BOM，Excel 直接打开不乱码）；同名账号合并为一行。"""
    if not request.session.get("user"): return {"status": "error"}
    try:
        merged, _err = _merged_users()
        if merged is None:
            return {"status": "error", "message": "Emby 无法连接"}
        meta_map = {r["user_id"]: dict(r) for r in (query_db("SELECT * FROM users_meta") or [])}
        tg_map = {r["user_id"]: dict(r) for r in (query_db("SELECT chat_id, user_id, username, tg_username, tg_first_name FROM tg_bindings") or [])}
        req_map = {r["user_id"]: int(r["n"] or 0)
                   for r in (query_db("SELECT user_id, COUNT(*) AS n FROM request_users GROUP BY user_id") or [])}

        import csv as _csv
        import io as _io
        buf = _io.StringIO()
        w = _csv.writer(buf)
        w.writerow(["用户名", "所在 Emby", "EmbyID", "到期日", "VIP", "并发", "状态", "TG绑定", "TG用户名", "TG昵称", "求片数", "积分", "备注", "注册时间", "最后登录"])
        for rec in merged:
            u = rec["e1"] if rec["e1"] is not None else rec["e2"]
            if u is None:
                continue
            uid = rec["primary_id"]
            m = {}
            for key in (uid, rec["e1_id"], rec["e2_id"]):
                if key and key in meta_map:
                    m = meta_map[key]
                    break
            t = tg_map.get(uid) or tg_map.get(rec["e1_id"]) or tg_map.get(rec["e2_id"]) or {}
            req_n = req_map.get(uid) or req_map.get(rec["e1_id"]) or req_map.get(rec["e2_id"]) or 0
            policy = u.get("Policy", {}) or {}
            if policy.get("IsDisabled"):
                state = "已禁用"
            elif m.get("expire_date") and str(m["expire_date"]) < datetime.date.today().strftime("%Y-%m-%d"):
                state = "已过期"
            else:
                state = "正常"
            w.writerow([
                rec["name"], em.status_text(bool(rec["e1_id"]), bool(rec["e2_id"])),
                uid, m.get("expire_date") or "永久",
                "是" if m.get("is_vip") else "否",
                m.get("max_concurrent") if m.get("max_concurrent") is not None else "",
                state, "是" if t.get("chat_id") else "否",
                (t.get("tg_username") or "") or (t.get("username") or ""), t.get("tg_first_name") or "",
                req_n, m.get("points") or 0, m.get("remark") or "",
                str(_created_at_of(u, m) or "")[:19], str(u.get("LastLoginDate") or "")[:19],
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
        # 再把合并结果缓存 30s，避免每次打开历史页都同步打一遍两台 Emby。
        now = time.time()
        hit = _USERS_LIST_CACHE.get("data")
        if hit is not None and now - _USERS_LIST_CACHE.get("at", 0.0) < 30.0:
            return hit
        first_users, _e1 = get_users()
        if not first_users:
            return {"status": "success", "data": []}
        hidden = cfg.get("hidden_users") or []
        # 多 Emby：与追新同名合并，只列一个用户名（常规 Id 优先；仅追新有的也列出来）
        emby2_users = []
        if em.emby2_configured():
            try:
                emby2_users, _e2 = get_users2()
                emby2_users = emby2_users or []
            except Exception:
                emby2_users = []
        emby2_by_key = {}
        for x in emby2_users:
            emby2_by_key.setdefault(_norm_name(x.get('Name')), x)
        seen_keys = set()
        data = []
        for u in first_users:
            key = _norm_name(u.get('Name'))
            seen_keys.add(key)
            e2u = emby2_by_key.get(key)
            data.append({"UserId": u['Id'], "UserName": u['Name'], "IsHidden": u['Id'] in hidden,
                         "InEmby1": True, "InEmby2": e2u is not None,
                         "Emby2Id": str((e2u or {}).get("Id") or "")})
        for key, x in emby2_by_key.items():
            if key in seen_keys:
                continue
            data.append({"UserId": x.get("Id"), "UserName": x.get("Name"),
                         "IsHidden": x.get("Id") in hidden,
                         "InEmby1": False, "InEmby2": True,
                         "Emby2Id": str(x.get("Id") or "")})
        data.sort(key=lambda x: x['UserName'])
        payload = {"status": "success", "data": data, "emby2_enabled": em.emby2_configured()}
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
        # 多 Emby：头像同步写入该用户名所在的所有实例（会话里记录的实例 + 同名映射）
        try:
            members = _member_ids(uid)
        except Exception:
            members = [(1, uid)]
        r = None
        ok_any = False
        ok_whichs = []
        for w, mu in members:
            try:
                api = _adapter(w)
                api.delete(f"/Users/{mu}/Images/Primary")
                rr = api.post(f"/Users/{mu}/Images/Primary", data=b64, headers={"Content-Type": c_type})
                if w == 1:
                    r = rr
                if rr.status_code in (200, 201, 204):
                    ok_any = True
                    ok_whichs.append((w, mu))
            except Exception:
                pass
        if not ok_any:
            return {"status": "error", "message": f"保存头像失败（HTTP {r.status_code if r is not None else 500}）"}
        tags = _readback_avatar_tags(ok_whichs)
        try:
            from app.core import member_scope as _ms
            _s = _ms.active(request) or {}
            _w = int(_s.get("which") or 1)
            _raw = str(_s.get("uid") or uid)
        except Exception:
            _w, _raw = 1, str(uid)
        new_tag = tags.get((_w, _raw)) or next(iter(tags.values()), "")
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
            try:
                from app.core import users_cache as _uc2
                _uc2.patch_user(_w, _raw, PrimaryImageTag=new_tag)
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
        # 多 Emby：在个人中心当前选中的那台校验旧密码（失败再试另一台），再写入该用户名所在的全部实例
        try:
            from app.core import member_scope as _ms
            which = int(_ms.active(request).get("which") or ru.get("EmbyInstance") or 1)
        except Exception:
            which = int(ru.get("EmbyInstance") or 1)
        v_ok = False
        if which == 2:
            # 会话来自追新：必须真正校验旧密码，不能跳过
            if em.emby2_configured() and em.authenticate_which(uname, old_pw, 2):
                v_ok = True
        else:
            v_res = requests.post(f"{host.rstrip('/')}/emby/Users/AuthenticateByName",
                                  json={"Username": uname, "Pw": old_pw}, headers=headers, timeout=10)
            v_ok = v_res.status_code == 200
        if not v_ok:
            # 所在实例校验失败时再试另一台（两台密码应一致；防止只在另一台注册过的老会话）
            try:
                if which == 2:
                    v_res = requests.post(f"{host.rstrip('/')}/emby/Users/AuthenticateByName",
                                          json={"Username": uname, "Pw": old_pw}, headers=headers, timeout=10)
                    v_ok = v_res.status_code == 200
                elif em.emby2_configured() and em.authenticate_which(uname, old_pw, 2):
                    v_ok = True
            except Exception:
                v_ok = False
        if not v_ok:
            return {"status": "error", "message": "旧密码不正确"}
        last = ""
        ok_any = False
        try:
            members = _member_ids(uid)
        except Exception:
            members = [(1, uid)]
        for w, mu in members:
            ok_one = False
            for body in ({"Id": mu, "NewPw": new_pw},
                         {"Id": mu, "CurrentPw": old_pw, "NewPw": new_pw}):
                r = _adapter(w).post(f"/Users/{mu}/Password", json=body, timeout=10)
                if r.status_code in (200, 204):
                    ok_one = True
                    ok_any = True
                    break
                last = f"HTTP {r.status_code}"
            if not ok_one:
                pass
        if ok_any:
            # 改成强密码后必须清掉弱密码宽限标记：否则用户明明已改强密码，到期仍会被自动封禁
            try:
                from app.services import weak_pw_guard as _wpg
                for _u in {str(uid or ""), str(ru.get("EmbyRawId") or "")}:
                    if _u:
                        _wpg.clear_weak(_u, "web_panel_password")
            except Exception:
                pass
            try:
                from app.services import admin_ops as _ao
                _ao.audit("user_change_password", uname, f"uid={uid} via=web", source="web")
            except Exception:
                pass
            return {"status": "success", "message": "密码已修改，下次登录请用新密码"}
        return {"status": "error", "message": f"密码修改失败：{last}"}
    except Exception as e:
        return {"status": "error", "message": str(e)}
