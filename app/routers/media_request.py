import sqlite3
import requests
import json
import time
import datetime
import logging
from fastapi import APIRouter, Request, Depends
from pydantic import BaseModel
from typing import Optional, List

from app.core.config import cfg, REPORT_COVER_URL
from app.core.database import DB_PATH, query_db, add_sys_notification
from app.core import guard
from app.core import emby_multi as em
# 🔥 补回丢失的这一行：引入基础数据模型
from app.schemas.models import MediaRequestSubmitModel as BaseSubmitModel
from app.services.bot_service import bot
from app.services import bot_user
from app.services.request_policy import (
    REQUEST_POLICY_REJECT_REASON,
    block_message as _req_policy_block_message,
    check_request_policy,
)

logger = logging.getLogger("uvicorn")

router = APIRouter()

_API_CACHE = {}

def _cached_call(key, ttl, fn):
    now = time.time()
    hit = _API_CACHE.get(key)
    if hit and now - hit[0] <= ttl:
        return hit[1]
    val = fn()
    if len(_API_CACHE) > 64:
        _API_CACHE.clear()
    _API_CACHE[key] = (now, val)
    return val


def ensure_db_schema():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    c = conn.cursor()
    c.execute("PRAGMA table_info(media_requests)")
    cols = c.fetchall()
    if cols:
        pk_cols = [col[1] for col in cols if col[5] > 0]
        if 'season' not in pk_cols:
            c.execute("ALTER TABLE media_requests RENAME TO media_requests_old")
            c.execute("""
                CREATE TABLE media_requests (
                    tmdb_id INTEGER, media_type TEXT, title TEXT, year TEXT, poster_path TEXT,
                    status INTEGER DEFAULT 0, season INTEGER DEFAULT 0, reject_reason TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (tmdb_id, season)
                )
            """)
            c.execute("INSERT OR IGNORE INTO media_requests (tmdb_id, media_type, title, year, poster_path, status, 0, reject_reason, created_at) SELECT tmdb_id, media_type, title, year, poster_path, status, 0, reject_reason, created_at FROM media_requests_old")
            c.execute("DROP TABLE media_requests_old")

    c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='request_users'")
    u_sql = c.fetchone()
    if u_sql:
        sql_str = u_sql[0].lower().replace(" ", "")
        if "unique(tmdb_id,user_id,season)" not in sql_str:
            c.execute("ALTER TABLE request_users RENAME TO request_users_old")
            c.execute("""
                CREATE TABLE request_users (
                    tmdb_id INTEGER, user_id TEXT, username TEXT, season INTEGER DEFAULT 0, 
                    requested_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, UNIQUE(tmdb_id, user_id, season)
                )
            """)
            c.execute("INSERT OR IGNORE INTO request_users (tmdb_id, user_id, username, season) SELECT tmdb_id, user_id, COALESCE(username, '系统用户'), COALESCE(season, 0) FROM request_users_old")
            c.execute("DROP TABLE request_users_old")

    c.execute("""
        CREATE TABLE IF NOT EXISTS req_wants (
            tmdb_id INTEGER, season INTEGER DEFAULT 0, user_id TEXT, username TEXT,
            title TEXT, year TEXT, poster_path TEXT, media_type TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(tmdb_id, season, user_id)
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS media_feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            item_name TEXT,
            user_id TEXT,
            username TEXT,
            issue_type TEXT,
            description TEXT,
            status INTEGER DEFAULT 0,
            poster_path TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    
    c.execute("PRAGMA table_info(media_feedback)")
    feed_cols = [col[1] for col in c.fetchall()]
    if 'poster_path' not in feed_cols:
        try: c.execute("ALTER TABLE media_feedback ADD COLUMN poster_path TEXT")
        except: pass

    # 新版求片表单：评分 / 类型 / 备注 与 app 免费文本求片单
    for _col in ("rating TEXT DEFAULT ''", "genre TEXT DEFAULT ''", "note TEXT DEFAULT ''"):
        try: c.execute("ALTER TABLE media_requests ADD COLUMN " + _col)
        except Exception: pass
    c.execute("""
        CREATE TABLE IF NOT EXISTS app_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tmdb_id INTEGER,
            user_id TEXT, username TEXT,
            title TEXT, type TEXT, note TEXT,
            season INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    conn.commit()
    conn.close()

ensure_db_schema()

def execute_sql(query, params=()):
    conn = sqlite3.connect(DB_PATH, timeout=15)
    c = conn.cursor()
    try:
        c.execute(query, params)
        conn.commit()
        return True, ""
    except Exception as e:
        conn.rollback()
        return False, str(e)
    finally: conn.close()

def get_emby_admin(host, key):
    try:
        users = requests.get(f"{host}/emby/Users?api_key={key}", timeout=5).json()
        for u in users:
            if u.get("Policy", {}).get("IsAdministrator"): return u['Id']
        return users[0]['Id'] if users else None
    except: return None

def check_emby_exists(tmdb_id, media_type, season=0, which=1):
    if int(which or 1) == 2:
        host, key = em.raw_host_key(2)
    else:
        host = cfg.get("emby_host"); key = cfg.get("emby_api_key")
    if not host or not key: return False
    try:
        admin_id = get_emby_admin(host, key)
        if not admin_id: return False
        type_filter = "Movie" if media_type == "movie" else "Series"
        url = f"{host}/emby/Users/{admin_id}/Items?AnyProviderIdEquals=tmdb.{tmdb_id}&IncludeItemTypes={type_filter}&Recursive=true&api_key={key}"
        res = requests.get(url, timeout=5).json()
        if not res.get("Items"): return False
        if media_type == "movie": return True
        sid = res["Items"][0]["Id"]
        season_url = f"{host}/emby/Shows/{sid}/Seasons?api_key={key}&UserId={admin_id}"
        s_res = requests.get(season_url, timeout=5).json()
        local_seasons = [s.get("IndexNumber") for s in s_res.get("Items", [])]
        return season in local_seasons
    except: return False

def _lib_norm_title(s) -> str:
    """片名归一化：忽略大小写、空白与常见标点，用于「库中是否已有同名条目」兜底比对。"""
    import re as _re
    return _re.sub(r"[\s\-_:：·.,，。!！?？'\"“”‘’()（）\[\]【】]+", "", str(s or "").lower())


def _emby_items_raw(which, params, timeout=5):
    """按台直查 Emby /Items；失败返回 None（与「空列表」区分）。"""
    try:
        w = 2 if str(which).strip() in ("2", "emby2") else 1
        host, key = em.raw_host_key(w)
        if not host or not key:
            return None
        p = dict(params or {})
        p["api_key"] = key
        r = requests.get(f"{host}/emby/Items", params=p, timeout=timeout)
        if r.status_code != 200:
            return None
        return (r.json() or {}).get("Items") or []
    except Exception:
        return None


def _library_hit_on(which, tmdb_id=0, media_type="movie", season=0, title="", year=""):
    """查某一台 Emby 片库里是否已有该电影/剧集。命中返回条目信息，否则 {}。"""
    tid = 0
    try:
        tid = int(tmdb_id or 0)
    except Exception:
        tid = 0
    mt = str(media_type or "movie").strip().lower()
    kind_types = "Movie,Series"
    fields = "ProviderIds,ProductionYear"
    # 1) 有 TMDB id 时按 id 精确查（片库里条目即使没写年份/译名不同也能命中）
    if tid > 0:
        items = _emby_items_raw(which, {
            "AnyProviderIdEquals": f"tmdb.{tid}", "Recursive": "true",
            "IncludeItemTypes": kind_types, "Limit": 5, "Fields": fields,
        })
        for it in items or []:
            typ = str(it.get("Type") or "")
            if typ == "Movie":
                # 明确求剧集时，不用同 id 的电影误伤（TMDB 电影/剧集 id 空间独立，一般不会撞）
                if mt in ("tv", "series"):
                    continue
                return {"name": it.get("Name") or title, "year": it.get("ProductionYear") or year,
                        "kind": "movie", "which": which}
            if typ == "Series":
                if mt == "movie":
                    continue
                if season and int(season) > 0:
                    # 指定季：该剧已有这一季才算已存在
                    try:
                        w = 2 if str(which).strip() in ("2", "emby2") else 1
                        host, key = em.raw_host_key(w)
                        rr = requests.get(f"{host}/emby/Shows/{it.get('Id')}/Seasons",
                                          params={"api_key": key}, timeout=5)
                        seasons = [x.get("IndexNumber") for x in ((rr.json() or {}).get("Items") or [])] if rr.status_code == 200 else []
                        if int(season) not in seasons:
                            continue
                    except Exception:
                        continue
                return {"name": it.get("Name") or title, "year": it.get("ProductionYear") or year,
                        "kind": "series", "which": which}
    # 2) 片名兜底：库里条目没写 TMDB id、或请求没带 tmdb_id（人工求片）时也能拦住
    q = str(title or "").strip()
    if not q:
        return {}
    items = _emby_items_raw(which, {
        "SearchTerm": q, "Recursive": "true", "IncludeItemTypes": kind_types,
        "Limit": 12, "Fields": fields,
    })
    target = _lib_norm_title(q)
    if not target:
        return {}
    try:
        ty = int(str(year or "")[:4])
    except Exception:
        ty = 0
    for it in items or []:
        typ = str(it.get("Type") or "")
        if typ == "Movie" and mt in ("tv", "series"):
            continue
        if typ == "Series" and mt == "movie":
            continue
        if typ not in ("Movie", "Series"):
            continue
        name = str(it.get("Name") or "")
        if _lib_norm_title(name) != target:
            continue
        try:
            iy = int(it.get("ProductionYear") or 0)
        except Exception:
            iy = 0
        if ty and iy and abs(iy - ty) > 1:
            continue
        if typ == "Series" and season and int(season) > 0:
            try:
                w = 2 if str(which).strip() in ("2", "emby2") else 1
                host, key = em.raw_host_key(w)
                rr = requests.get(f"{host}/emby/Shows/{it.get('Id')}/Seasons",
                                  params={"api_key": key}, timeout=5)
                seasons = [x.get("IndexNumber") for x in ((rr.json() or {}).get("Items") or [])] if rr.status_code == 200 else []
                if int(season) not in seasons:
                    continue
            except Exception:
                continue
        return {"name": name, "year": iy or "", "kind": "series" if typ == "Series" else "movie",
                "which": which}
    return {}


def _request_user_whichs(request):
    """当前登录账号选中的 Emby 来源（求片查片库/求片数据只用当前这台）。"""
    try:
        from app.core import member_scope as _ms
        s = _ms.active(request) or {}
        w = int(s.get("which") or 1)
        return [w if w in (1, 2) else 1]
    except Exception:
        return [1]


def request_library_hit(request, tmdb_id=0, media_type="movie", season=0, title="", year=""):
    """提交求片前查片库：只查当前选中来源那台 Emby 是否已有对应电影/剧集。"""
    for w in _request_user_whichs(request):
        try:
            hit = _library_hit_on(w, tmdb_id, media_type, season, title, year)
            if hit:
                hit["which"] = w
                return hit
        except Exception as e:
            logger.warning(f"[求片] 片库查重失败 which={w} title={title!r}: {e}")
    return {}


def _library_dup_message(hit, title=""):
    nm = str((hit or {}).get("name") or title or "")
    y = str((hit or {}).get("year") or "")
    kind = "剧集" if (hit or {}).get("kind") == "series" else "电影"
    tail = f"（{y}）" if y else ""
    return f"片库里已经有{kind}《{nm}》{tail}，无需重复求片，直接在 Emby 里搜索即可观看。"


class MediaRequestSubmitModel(BaseSubmitModel):
    seasons: List[int] = [0] 
    overview: Optional[str] = ""

class AdminActionModel(BaseModel):
    tmdb_id: int
    season: int = 0
    action: str
    reject_reason: Optional[str] = None

class BulkAdminActionModel(BaseModel):
    items: List[dict]
    action: str
    reject_reason: Optional[str] = None

class RequestLoginModel(BaseModel):
    username: str; password: str

class FeedbackSubmitModel(BaseModel):
    item_name: str
    issue_type: str
    description: Optional[str] = ""
    poster_path: Optional[str] = ""

class FeedbackActionModel(BaseModel):
    id: int
    action: str 

class BulkFeedbackActionModel(BaseModel):
    items: List[int]
    action: str

@router.post("/api/requests/auth")
def request_system_login(data: RequestLoginModel, request: Request):
    locked, remain = guard.is_locked(request, data.username)
    if locked:
        return {"status": "error", "message": f"尝试次数过多，请 {guard.describe(remain)}后再试"}

    host = cfg.get("emby_host")
    if not host: return {"status": "error", "message": "未配置 Emby 服务器"}
    headers = {"X-Emby-Authorization": 'MediaBrowser Client="EmbyPulse", Device="Web", DeviceId="PulseRequestApp", Version="2.0"'}
    try:
        # ===== 多 Emby：先常规，401 再尝试追新（已配置时）=====
        from app.core import emby_multi as _em
        targets = [1]
        if _em.emby2_configured():
            targets.append(2)
        res = None
        which_ok = 1
        for which in targets:
            if which == 1:
                rr = requests.post(f"{host}/emby/Users/AuthenticateByName", json={"Username": data.username, "Pw": data.password}, headers=headers, timeout=8)
            else:
                try:
                    from app.core.media_adapter import media_api2
                    rr = media_api2.post("/Users/AuthenticateByName",
                                         json={"Username": data.username, "Pw": data.password},
                                         headers=headers, timeout=8)
                except Exception:
                    rr = None
                if rr is None:
                    continue
            res = rr
            if rr.status_code == 200:
                which_ok = which
                break
        if res is not None and res.status_code == 200:
            user_info = res.json().get("User", {})
            raw_uid = user_info.get("Id")
            # 多 Emby：追新登录的 Id 归一到面板规范主键（常规同名 Id），权益只存一份
            canon_uid = raw_uid
            try:
                canon_uid = _em.canonical_uid(raw_uid, user_info.get("Name") or "") or raw_uid
            except Exception:
                canon_uid = raw_uid
            request.session["req_user"] = {
                "Id": canon_uid,
                "Name": user_info.get("Name"),
                "date_created": user_info.get("DateCreated") or "",
                "PrimaryImageTag": user_info.get("PrimaryImageTag") or "",
                "EmbyInstance": which_ok,
                "EmbyRawId": raw_uid,
            }
            # 重新登录：个人中心默认回到登录所在那台 Emby
            try: request.session.pop("member_src", None)
            except Exception: pass
            # 同一个入口：管理员从用户中心登录，也直接拿到后台权限
            _is_adm = bool(user_info.get("Policy", {}).get("IsAdministrator"))
            if _is_adm and which_ok == 2:
                # 追新台的管理员标记不可单独采信，必须常规台同名账号也是管理员
                try:
                    from app.core import emby_multi as _emx
                    _is_adm = _emx.primary_admin_by_name(user_info.get("Name"))
                except Exception:
                    _is_adm = False
            if _is_adm:
                request.session["user"] = {
                    "id": canon_uid,
                    "name": user_info.get("Name"),
                    "is_admin": True,
                    "server_id": res.json().get("ServerId"),
                    "PrimaryImageTag": user_info.get("PrimaryImageTag") or "",
                }
            guard.record_success(request, data.username)
            return {"status": "success"}
        guard.record_failure(request, data.username)
        return {"status": "error", "message": "账号或密码错误"}
    except Exception as e: return {"status": "error", "message": f"连接失败: {str(e)}"}

def _source_payload(s):
    return {
        "which": int(s.get("which") or 1),
        "label": s.get("label") or ("追新" if int(s.get("which") or 1) == 2 else "常规"),
        "raw_uid": str(s.get("uid") or ""),
        "instances": [{"which": x.get("which"), "label": x.get("label"), "raw_uid": x.get("uid")}
                      for x in (s.get("instances") or [])],
    }


def _active_host_key(request, which=None):
    """当前来源的 Emby 地址 / API Key / 该台用户 ID 与实例编号。"""
    from app.core import member_scope as _ms
    s = _ms.active(request)
    w = int(which or s.get("which") or 1)
    raw = str(s.get("uid") or "")
    if w == 2:
        host, key = em.raw_host_key(2)
    else:
        host = str(cfg.get("emby_host") or "").rstrip("/")
        key = cfg.get("emby_api_key")
    return w, raw, host, key


def _member_data(request, user=None):
    """当前来源的个人数据键：(data_uid, canonical, which)。

    茉莉币 / 求片额度 / 我的求片 / 想看 / 反馈等个人数据按来源 Emby 的原始
    用户 ID 各存一份，通用号两台互不串数据。
    """
    from app.core import personal as _personal
    ru = user
    if ru is None:
        try:
            ru = request.session.get("req_user") or {}
        except Exception:
            ru = {}
    uid, canon, which = _personal.resolve_request(request, ru, q=query_db)
    if not uid:
        uid = str((ru or {}).get("Id") or "")
    if not canon:
        canon = str((ru or {}).get("Id") or uid)
    return uid, canon, int(which or 1)


def _set_shared(c, sid, **fields):
    """写账号共享的求片/钱包字段（canonical + 同账号另一台已建行保持一致）。"""
    from app.core import personal as _personal
    try:
        _personal.update_shared(sid, fields, canonical=sid, cur=c)
    except Exception:
        keys = list(fields.keys())
        sets = ", ".join("%s = ?" % k for k in keys)
        c.execute("UPDATE users_meta SET %s WHERE user_id = ?" % sets,
                  tuple(fields[k] for k in keys) + (sid,))


@router.get("/api/user/source")
def get_user_source(request: Request):
    """当前会话选中的 Emby 来源，以及该账号可切换的来源列表。"""
    if not (request.session.get("req_user") or request.session.get("user")):
        return {"status": "error", "message": "未登录"}
    from app.core import member_scope as _ms
    return {"status": "success", "data": _source_payload(_ms.active(request))}


@router.post("/api/user/source")
async def set_user_source(request: Request):
    """切换个人中心的 Emby 来源（只有该账号在两台 Emby 都有时才允许）。"""
    if not (request.session.get("req_user") or request.session.get("user")):
        return {"status": "error", "message": "未登录"}
    try:
        body = await request.json()
    except Exception:
        body = {}
    which = (body or {}).get("which")
    from app.core import member_scope as _ms
    if not _ms.set_active(request, which):
        return {"status": "error", "message": "该账号不在此 Emby 上，无法切换"}
    return {"status": "success", "data": _source_payload(_ms.active(request))}


@router.get("/api/requests/check")
def check_auth(request: Request):
    user = request.session.get("req_user")
    if user:
        from app.core import member_scope as _ms
        try:
            _src = _ms.active(request)
        except Exception:
            _src = {}
        _which = int(_src.get("which") or user.get("EmbyInstance") or 1)
        _raw_uid = str(_src.get("uid") or user.get("EmbyRawId") or user.get("Id") or "")
        _canon = str(_src.get("canonical") or user.get("Id") or _raw_uid)
        user_id = _raw_uid or user.get("Id")
        shared_id = _canon or user_id
        try:
            from app.core import personal as _pm
            _pm.ensure_row(user_id, canonical=_canon, q=query_db)
            # 创建时间按当前来源那台自己的 Emby DateCreated（两台分别校正）
            _pm.heal_created_at(user_id, which=_which, name=str(user.get("Name") or ""), q=query_db)
        except Exception:
            pass
        expire_date = "永久有效"
        created_at = ""
        points = 0
        req_quota = -1
        # 到期 / 茉莉币 / 求片额度：账号共享（两台一致），读规范主键行
        if shared_id:
            try:
                rows = query_db(
                    "SELECT expire_date, points, req_quota FROM users_meta WHERE user_id = ?",
                    (shared_id,), one=True)
                if rows:
                    try:
                        row = dict(rows)
                    except Exception:
                        row = {}
                    if row:
                        expire_date = row.get("expire_date") or "永久有效"
                        points = int(row.get("points") or 0)
                        q = row.get("req_quota")
                        req_quota = -1 if q is None else int(q)
            except Exception:
                pass
        # 创建时间 / 入驻天数：按来源独立，读当前来源那台行
        if user_id:
            try:
                crow = query_db("SELECT created_at FROM users_meta WHERE user_id = ?", (user_id,), one=True)
                if crow:
                    created_at = dict(crow).get("created_at") or ""
            except Exception:
                pass
        # 入驻时间兜底：老用户的 users_meta.created_at 可能为空，回查 Emby 的
        # DateCreated，并顺手补写回本地，后续就不用再查上游。
        if not created_at:
            created_at = str(user.get("date_created") or "")
        if not created_at and user_id:
            try:
                # 多 Emby：按当前选中来源的原始 Id 回查该实例的创建时间
                host = str(cfg.get("emby_host") or "").rstrip("/")
                key = cfg.get("emby_api_key")
                if _which == 2:
                    try:
                        host = str(cfg.get("emby2_host") or "").rstrip("/")
                        key = cfg.get("emby2_api_key")
                    except Exception:
                        pass
                if host and key:
                    resp = requests.get(
                        f"{host}/emby/Users/{_raw_uid}",
                        params={"api_key": key}, timeout=4,
                    )
                    if resp.status_code == 200:
                        created_at = str((resp.json() or {}).get("DateCreated") or "")
                        if created_at:
                            try:
                                query_db(
                                    "UPDATE users_meta SET created_at = ? "
                                    "WHERE user_id = ? AND (created_at IS NULL OR created_at = '')",
                                    (created_at, user_id),
                                )
                            except Exception:
                                pass
            except Exception as e:
                logger.warning(f"[入驻天数] 回查 Emby 创建时间失败 user={user_id}: {e}")

        # 入驻天数：主面板个人中心直接展，不丢给前端算（时区差异会算偏）
        age_days = None
        if created_at:
            try:
                raw = str(created_at).strip().replace("T", " ").replace("Z", "")[:19]
                t0 = datetime.datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
                age_days = (datetime.datetime.now() - t0).days
                if age_days < 0:
                    age_days = 0
            except Exception:
                age_days = None
        img_tag = ""
        try:
            su = _ms.source_user(_which, _raw_uid, user.get("Name") or "")
            if su:
                img_tag = str(su.get("PrimaryImageTag") or "")
        except Exception:
            img_tag = ""
        if not img_tag and _which == int(user.get("EmbyInstance") or 1):
            img_tag = str(user.get("PrimaryImageTag") or "")
        if not img_tag and user_id:
            try:
                from app.core.users_cache import peeking_user
                cu = peeking_user(user_id)
                if cu is not None:
                    img_tag = str(cu.get("PrimaryImageTag") or "")
            except Exception:
                pass
        if img_tag:
            try:
                request.session["req_user"]["PrimaryImageTag"] = img_tag
            except Exception:
                pass
        emby_url = _ms.public_url(_which) if _which == 2 else (
            cfg.get("emby_public_url") or cfg.get("emby_external_url") or cfg.get("emby_host") or "")
        # ===== 多 Emby：所在 Emby 状态（仅常规 / 仅追新 / 两台都有）=====
        emby_status = ""
        emby_status_short = ""
        in1, in2 = False, False
        try:
            from app.core import emby_multi as _em
            uname = str(user.get("Name") or "")
            # 先查同名映射表，再以两台 Emby 实际存在的账号为准（兼容没有映射的老数据）
            link = _em.link_row(uname) if uname else None
            e1 = str((link or {}).get("emby1_id") or "").strip()
            e2 = str((link or {}).get("emby2_id") or "").strip()
            if not e1 and user_id and int(user.get("EmbyInstance") or 1) == 1:
                e1 = str(user_id)
            if _em.emby2_configured():
                try:
                    from app.core.users_cache import get_users as _gu, get_users2 as _gu2
                    u1, _e1 = _gu()
                    u2, _e2 = _gu2()
                    lk = (uname or "").strip().lower()
                    in1 = any(str((x.get("Name") or "")).strip().lower() == lk for x in (u1 or []))
                    in2 = any(str((x.get("Name") or "")).strip().lower() == lk for x in (u2 or []))
                    # 缓存可能还没热起来：以映射兜底
                    if not in1 and e1:
                        in1 = True
                    if not in2 and e2:
                        in2 = True
                except Exception:
                    in1 = bool(e1) or int(user.get("EmbyInstance") or 1) == 1
                    in2 = bool(e2)
            else:
                in1 = True
                in2 = False
            emby_status = _em.status_text(bool(in1), bool(in2))
            emby_status_short = _em.status_short(bool(in1), bool(in2))
        except Exception:
            pass
        return {
            "status": "success",
            "user": {**user, "expire_date": expire_date, "created_at": created_at,
                     "PrimaryImageTag": img_tag,
                     "account_age_days": age_days, "points": points, "req_quota": req_quota,
                     "emby_status": emby_status, "emby_status_short": emby_status_short,
                     "in_emby1": bool(in1), "in_emby2": bool(in2)},
            "source": _source_payload(_src if _src else {"which": _which, "uid": _raw_uid}),
            "sources": _source_payload(_src if _src else {}).get("instances") or [],
            "server_url": emby_url.rstrip('/')
        }
    return {"status": "error"}

@router.post("/api/requests/logout")
def request_system_logout(request: Request):
    # 单入口之后会员和管理员共用一份 session，退出就一起退干净
    request.session.pop("req_user", None)
    request.session.pop("user", None)
    try: request.session.pop("member_src", None)
    except Exception: pass
    return {"status": "success"}

@router.get("/api/requests/item_info")
def get_item_info(item_id: str, request: Request):
    _w, _raw, host, key = _active_host_key(request)
    host = (host or "").rstrip('/')
    try:
        admin_id = get_emby_admin(host, key)
        if not admin_id: return {"status": "error"}
        
        url = f"{host}/emby/Users/{admin_id}/Items/{item_id}?api_key={key}"
        res = requests.get(url, timeout=5)
        if res.status_code == 200:
            d = res.json()
            return {"status": "success", "data": {
                "Id": d.get("Id"),
                "Name": d.get("Name", "未知"),
                "Type": d.get("Type", ""),
                "ProductionYear": d.get("ProductionYear", ""),
                "CommunityRating": d.get("CommunityRating", "N/A"),
                "Overview": d.get("Overview", ""),
                "Genres": d.get("Genres", [])
            }}
        return {"status": "error"}
    except Exception as e: 
        return {"status": "error"}

@router.get("/api/requests/hub_data")
def get_hub_data(request: Request):
    user = request.session.get("req_user")
    if not user: return {"status": "error"}
    _w, _raw, host, key = _active_host_key(request)
    host = (host or "").rstrip('/')
    uid = _raw or user.get("Id")

    def _work():
        top_rated = []; genres_data = []
        try:
            import random
            tr_url = f"{host}/emby/Users/{uid}/Items?IncludeItemTypes=Movie,Series&Recursive=true&SortBy=CommunityRating&SortOrder=Descending&Limit=100&Fields=CommunityRating&api_key={key}"
            tr_res = requests.get(tr_url, timeout=5).json()

            valid_items = []
            for i in tr_res.get("Items", []):
                rating = i.get("CommunityRating", 0)
                if 8.0 <= rating <= 9.8:
                    valid_items.append({
                        "Id": i.get("Id"), "Name": i.get("Name"), "Type": i.get("Type"),
                        "CommunityRating": rating
                    })

            random.shuffle(valid_items)
            top_rated = valid_items[:10]

            g_url = f"{host}/emby/Users/{uid}/Items?IncludeItemTypes=Movie,Series&Recursive=true&SortBy=DateCreated&SortOrder=Descending&Limit=200&Fields=Genres&api_key={key}"
            g_res = requests.get(g_url, timeout=5).json()
            genre_counts = {}
            total_items = 0
            for i in g_res.get("Items", []):
                gs = i.get("Genres", [])
                if gs:
                    total_items += 1
                    for g in gs: genre_counts[g] = genre_counts.get(g, 0) + 1

            if total_items > 0:
                sorted_genres = sorted(genre_counts.items(), key=lambda x: x[1], reverse=True)[:6]
                for k, v in sorted_genres:
                    genres_data.append({"name": k, "count": v, "pct": round(v / total_items * 100)})
        except Exception:
            pass
        return {"status": "success", "data": {"top_rated": top_rated, "genres": genres_data}}

    return _cached_call(("hub", _w, str(uid)), 120, _work)


@router.get("/api/requests/search")
def search_tmdb(query: str, request: Request):
    if not request.session.get("req_user"): return {"status": "error", "message": "未登录"}
    vres = check_request_policy(query)
    if vres.get("blocked"):
        logger.warning(f"[求片] 网页搜索被拦截 category={vres.get('category')}")
        return {"status": "error", "message": _req_policy_block_message(False)}
    tmdb_key = cfg.get("tmdb_api_key"); proxy = cfg.get("proxy_url"); proxies = {"https": proxy} if proxy else None
    try:
        res = requests.get(f"https://api.themoviedb.org/3/search/multi?api_key={tmdb_key}&language=zh-CN&query={query}", proxies=proxies, timeout=10).json()
        results = []
        filtered = 0
        for i in res.get("results", []):
            if i.get("media_type") in ["movie", "tv"]:
                title = i.get('title') or i.get('name') or ""
                overview = i.get('overview', '') or ""
                if check_request_policy(title, overview).get("blocked"):
                    filtered += 1
                    continue
                results.append({"tmdb_id": i['id'], "media_type": i['media_type'], "title": title, "year": (i.get('release_date') or i.get('first_air_date') or "")[:4], "poster_path": f"https://image.tmdb.org/t/p/w500{i['poster_path']}" if i.get('poster_path') else "", "overview": overview, "vote_average": round(i.get('vote_average', 0), 1), "local_status": -1})
        return {"status": "success", "data": results, "filtered": filtered}
    except Exception as e: return {"status": "error", "message": str(e)}

@router.get("/api/requests/trending")
def get_tmdb_trending(request: Request):
    if not request.session.get("req_user"): return {"status": "error", "message": "未登录"}
    tmdb_key = cfg.get("tmdb_api_key")
    proxy = cfg.get("proxy_url"); proxies = {"https": proxy} if proxy else None
    try:
        results = []
        for page in [1, 2]:
            res = requests.get(f"https://api.themoviedb.org/3/trending/all/week?api_key={tmdb_key}&language=zh-CN&page={page}", proxies=proxies, timeout=10).json()
            for i in res.get("results", []):
                if i.get("media_type") in ["movie", "tv"] and i.get("poster_path"):
                    if check_request_policy(i.get('title') or i.get('name') or "", i.get('overview') or "").get("blocked"):
                        continue
                    results.append({
                        "tmdb_id": i['id'], 
                        "media_type": i['media_type'], 
                        "title": i.get('title') or i.get('name'), 
                        "year": (i.get('release_date') or i.get('first_air_date') or "")[:4], 
                        "poster_path": f"https://image.tmdb.org/t/p/w500{i['poster_path']}", 
                        "overview": i.get('overview', ''), 
                        "vote_average": round(i.get('vote_average', 0), 1), 
                        "local_status": -1
                    })
        return {"status": "success", "data": results}
    except Exception as e: 
        return {"status": "error", "message": str(e)}

@router.get("/api/requests/tv/{tmdb_id}")
def get_tv_details(tmdb_id: int, request: Request):
    tmdb_key = cfg.get("tmdb_api_key")
    proxy = cfg.get("proxy_url"); proxies = {"https": proxy} if proxy else None
    try:
        _w, _raw, emby_host, emby_key = _active_host_key(request)
        emby_host = (emby_host or "").rstrip("/")
        local_seasons_map = {} 
        
        admin_id = get_emby_admin(emby_host, emby_key)
        if admin_id:
            s_res = requests.get(f"{emby_host}/emby/Users/{admin_id}/Items?AnyProviderIdEquals=tmdb.{tmdb_id}&IncludeItemTypes=Series&Recursive=true&api_key={emby_key}", timeout=5).json()
            if s_res.get("Items"):
                sid = s_res["Items"][0]["Id"]
                ep_res = requests.get(f"{emby_host}/emby/Users/{admin_id}/Items?ParentId={sid}&IncludeItemTypes=Episode&Recursive=true&Fields=ParentIndexNumber&api_key={emby_key}", timeout=5).json()
                for ep in ep_res.get("Items", []):
                    sn = ep.get("ParentIndexNumber")
                    if sn is not None:
                        local_seasons_map[sn] = local_seasons_map.get(sn, 0) + 1

        tmdb_res = requests.get(f"https://api.themoviedb.org/3/tv/{tmdb_id}?api_key={tmdb_key}&language=zh-CN", proxies=proxies, timeout=10).json()
        seasons = []
        for s in tmdb_res.get("seasons", []):
            if s["season_number"] > 0: 
                sn = s["season_number"]
                seasons.append({
                    "season_number": sn, 
                    "name": s["name"], 
                    "episode_count": s["episode_count"],
                    "exists_locally": sn in local_seasons_map,
                    "local_ep_count": local_seasons_map.get(sn, 0)
                })
        return {"status": "success", "seasons": seasons}
    except Exception as e: 
        return {"status": "error", "message": str(e)}

@router.get("/api/requests/check/{media_type}/{tmdb_id}")
def check_local_status(media_type: str, tmdb_id: int, request: Request):
    _w, _raw, _host, _key = _active_host_key(request)
    exists = check_emby_exists(tmdb_id, media_type, which=_w)
    return {"status": "success", "exists": exists}

@router.post("/api/requests/submit")
async def submit_media_request(request: Request):
    user = request.session.get("req_user")
    if not user: return {"status": "error", "message": "请先绑定 Emby 账号"}
    
    uid, _canon, _which = _member_data(request, user)
    shared_id = _canon or uid  # 求片相关信息账号通用
    uname = user['Name']

    try:
        data = await request.json()
        tmdb_id = int(data.get("tmdb_id") or 0)
        season = int(data.get("season") or 0)
        media_type = data.get("media_type")
        title = data.get("title")
        year = data.get("year")
        poster_path = data.get("poster_path")
        overview = data.get("overview") or ""

        # 求片内容限制：先于扣币/额度/建单校验，命中直接拦截，不产生任何副作用。
        vres = check_request_policy(title, overview)
        if vres.get("blocked"):
            logger.warning(f"[求片] 网页提交被拦截 category={vres.get('category')} user={uid} tmdb={tmdb_id}")
            return {"status": "error", "message": _req_policy_block_message(False)}

        # 提交前先查片库：对应电影/剧集已存在则直接拒绝，不扣币、不占额度、不保存任何记录。
        try:
            hit = request_library_hit(request, tmdb_id, media_type or "movie", season, title, year or "")
            if hit:
                logger.info(f"[求片] 网页提交命中片库已有 user={uid} tmdb={tmdb_id} title={title!r} hit={hit}")
                return {"status": "error", "message": _library_dup_message(hit, title)}
        except Exception as e:
            logger.warning(f"[求片] 片库查重异常（放行）: {e}")

        conn = sqlite3.connect(DB_PATH, timeout=15)
        c = conn.cursor()
        
        c.execute("SELECT value FROM point_config WHERE key = 'enable_req_cost'")
        enable_cost_row = c.fetchone()
        enable_cost = (enable_cost_row[0] == "1") if enable_cost_row else False
        
        req_cost = 0
        c.execute("SELECT points FROM users_meta WHERE user_id = ?", (shared_id,))
        pt_row = c.fetchone()
        points_before = pt_row[0] if pt_row else 0
        current_points = points_before
        charged = 0

        # 🔥 求片额度：-1（或空）= 不限；0 = 已用尽。扣费前先判定，无限额度不消耗茉莉币。
        c.execute("SELECT req_quota FROM users_meta WHERE user_id = ?", (shared_id,))
        q_row = c.fetchone()
        quota = -1
        if q_row and q_row[0] is not None:
            quota = int(q_row[0])
        unlimted_quota = quota < 0
        if quota == 0:
            conn.close()
            logger.info(f"[求片] 提交被拒绝(额度已用完) user={uname} title={title!r} tmdb={tmdb_id}")
            return {"status": "error", "message": "你的求片额度已用完，请联系管理员追加额度后再来。"}

        if enable_cost and not unlimted_quota:
            c.execute("SELECT value FROM point_config WHERE key = 'req_cost'")
            cost_val = c.fetchone()
            req_cost = int(cost_val[0]) if cost_val else 50

            if current_points < req_cost:
                conn.close()
                logger.info(f"[求片] 提交被拒绝(茉莉币不足) user={uname} title={title!r} tmdb={tmdb_id} cost={req_cost} points={current_points}")
                return {"status": "error", "message": f"茉莉币不足！求片需消耗 {req_cost} 茉莉币，当前仅有 {current_points} 茉莉币。请前往首页签到。"}

        c.execute("SELECT status FROM media_requests WHERE tmdb_id = ? AND season = ?", (tmdb_id, season))
        existing = c.fetchone()
        if existing:
            conn.close()
            status_map = {0: "待处理", 1: "已通过待下载", 2: "已入库", 3: "已拒绝", 4: "已接单，正在上片"}
            logger.info(f"[求片] 提交被拒绝(工单已存在) user={uname} title={title!r} tmdb={tmdb_id} status={existing[0]}")
            return {"status": "error", "message": f"该资源工单已存在，当前状态：{status_map.get(existing[0], '未知')}"}

        if enable_cost and not unlimted_quota and req_cost > 0:
            new_points = current_points - req_cost
            charged = req_cost
            _set_shared(c, shared_id, points=new_points)
            c.execute("INSERT INTO point_logs (user_id, username, action, amount, balance) VALUES (?, ?, ?, ?, ?)",
                      (shared_id, uname, f"提交求片心愿: {title}", -req_cost, new_points))

        c.execute("INSERT OR IGNORE INTO media_requests (tmdb_id, media_type, title, year, poster_path, status, season) VALUES (?, ?, ?, ?, ?, 0, ?)",
                  (tmdb_id, media_type, title, year, poster_path, season))
                  
        c.execute("INSERT OR IGNORE INTO request_users (tmdb_id, user_id, username, season) VALUES (?, ?, ?, ?)",
                  (tmdb_id, shared_id, uname, season))

        # 扣一次额度（-1 表示不限，不扣）
        if quota > 0:
            _set_shared(c, shared_id, req_quota=quota - 1)

        # 票根信息：排队号取当前待处理/接单中的工单总数（含刚建这一张），
        # 扣币前后余额一并回给前端做滚动扣减动画，不影响旧字段。
        c.execute("SELECT COUNT(*) AS cnt FROM media_requests WHERE status IN (0, 4)")
        q_row2 = c.fetchone()
        queue_no = int(q_row2[0] or 0) if q_row2 else 1
        c.execute("SELECT points FROM users_meta WHERE user_id = ?", (shared_id,))
        pt2 = c.fetchone()
        points_after = pt2[0] if pt2 else (points_before - charged)
        submitted_at = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        conn.commit()
        conn.close()
        logger.info(f"[求片] 网页提交成功(旧表单) user={uname} title={title!r} tmdb={tmdb_id} season={season} cost={charged}")
        
        try:
            add_sys_notification("request", f"收到新求片: {title}", f"用户 {uname} 提交了新的心愿单", "/requests_admin")
            # 面板与 bot 提交共用同一条 Telegram 管理员通知路径，避免 sys_notify 配置分叉与重复。
            notify_result = bot_user._notify_new_request(tmdb_id, season, title, uname, media_type or "movie")
            if notify_result.get("failed"):
                logger.warning(f"[求片] 面板提交管理员通知未完全送达: {notify_result}")
        except Exception as e:
            logger.warning(f"[求片] 面板提交通知异常: {e}")

        ticket = {
            "queue_no": queue_no, "title": title or "", "year": year or "",
            "season": season, "media_type": media_type or "movie",
            "poster_path": poster_path or "", "user": uname,
            "cost": charged, "points_before": points_before, "points_after": points_after,
            "submitted_at": submitted_at, "status": 0,
        }
        return {"status": "success", "message": "心愿已提交！系统将尽快处理您的请求。",
                "ticket": ticket, "queue_no": queue_no, "cost": charged,
                "balance": points_after}
        
    except Exception as e:
        return {"status": "error", "message": f"提交失败: {str(e)}"}

@router.get("/api/requests/my")
def get_my_requests(request: Request):
    user = request.session.get("req_user")
    if not user: return {"status": "error", "message": "未登录"}
    uid, _canon, _which = _member_data(request, user)
    shared_id = _canon or uid  # 求片记录账号通用
    conn = sqlite3.connect(DB_PATH, timeout=15); c = conn.cursor()
    query = "SELECT m.tmdb_id, m.title, m.year, m.poster_path, m.status, m.season, m.media_type, r.requested_at, m.reject_reason FROM request_users r JOIN media_requests m ON r.tmdb_id = m.tmdb_id AND r.season = m.season WHERE r.user_id = ? ORDER BY r.requested_at DESC"
    c.execute(query, (shared_id,))
    rows = c.fetchall()
    conn.close()
    
    results = []
    for r in rows:
        results.append({"tmdb_id": r[0], "title": r[1] + (f" (S{r[5]})" if r[6]=='tv' else ""), "year": r[2], "poster_path": r[3], "status": r[4], "season": r[5], "requested_at": r[7], "reject_reason": r[8]})
    return {"status": "success", "data": results}


_APP_TYPE_MAP = {"电影": "movie", "剧集": "tv", "动漫": "anime", "纪录片": "documentary"}


def _tmdb_poster_url(path) -> str:
    """TMDB poster_path 归一成可用的完整海报地址。"""
    p = str(path or "").strip()
    if not p:
        return ""
    if p.startswith("http://") or p.startswith("https://"):
        return p
    if p.startswith("/"):
        return "https://image.tmdb.org/t/p/w500" + p
    return ""


def _tmdb_meta_from_item(item, media_type) -> dict:
    mt = "tv" if (media_type == "tv" or item.get("media_type") == "tv") else "movie"
    title = item.get("title") or item.get("name") or ""
    date = item.get("release_date") or item.get("first_air_date") or ""
    rating = item.get("vote_average")
    try:
        rating_txt = (format(round(float(rating), 1), "g") if rating not in (None, "") and float(rating) > 0 else "")
    except Exception:
        rating_txt = ""
    return {
        "tmdb_id": int(item.get("id") or 0),
        "media_type": mt,
        "title": str(title or ""),
        "year": str(date or "")[:4],
        "poster_path": _tmdb_poster_url(item.get("poster_path")),
        "rating": rating_txt,
    }


def _tmdb_meta_lookup(title, typ="电影", tmdb_id=None) -> dict:
    """求片：按已选 tmdb_id 或片名从 TMDB 补全真实 tmdb_id / 海报 / 年份 / 评分；失败返回 {}。"""
    try:
        key = cfg.get("tmdb_api_key")
        if not key:
            return {}
        proxy = cfg.get("proxy_url")
        proxies = {"https": proxy, "http": proxy} if proxy else None
        base = "https://api.themoviedb.org/3"
        try:
            tid = int(tmdb_id or 0)
        except Exception:
            tid = 0
        if tid > 0:
            prefer = "tv" if typ == "剧集" else ("movie" if typ in ("电影", "纪录片") else "")
            for mt in ([prefer] if prefer else []) + ["movie", "tv"]:
                if not mt:
                    continue
                try:
                    r = requests.get(base + "/" + mt + "/" + str(tid),
                                     params={"api_key": key, "language": "zh-CN"},
                                     proxies=proxies, timeout=6)
                    if getattr(r, "status_code", 0) == 200:
                        item = r.json() or {}
                        if item.get("id"):
                            meta = _tmdb_meta_from_item(item, mt)
                            if meta.get("poster_path"):
                                return meta
                except Exception:
                    continue
        q = str(title or "").strip()
        if not q:
            return {}
        r = requests.get(base + "/search/multi",
                         params={"api_key": key, "language": "zh-CN", "query": q},
                         proxies=proxies, timeout=6)
        if getattr(r, "status_code", 0) != 200:
            return {}
        results = (r.json() or {}).get("results") or []
        cand = [i for i in results if isinstance(i, dict) and i.get("media_type") in ("movie", "tv")]
        if not cand:
            return {}
        prefer = "tv" if typ == "剧集" else ("movie" if typ in ("电影", "纪录片") else None)
        pick = next((i for i in cand if not prefer or i.get("media_type") == prefer), cand[0])
        meta = _tmdb_meta_from_item(pick, pick.get("media_type"))
        return meta if meta.get("tmdb_id") else {}
    except Exception as e:
        logger.warning(f"[求片] TMDB 信息补全失败: {e}")
        return {}


@router.post("/api/requests/app_submit")
async def app_submit_request(request: Request):
    """新版求片表单（片名 + 类型四选一 + 备注）：普通用户扣 5 茉莉币、成长 +10；无限额度用户不扣茉莉币。"""
    user = request.session.get("req_user")
    if not user: return {"status": "error", "message": "请先绑定 Emby 账号"}
    uid, _canon, _which = _member_data(request, user); uname = user.get("Name") or ""
    shared_id = _canon or uid  # 求片/币/额度/成长账号共享
    try:
        data = await request.json()
        title = " ".join(str(data.get("title") or "").split()).strip()
        typ = str(data.get("type") or "电影").strip() or "电影"
        note = " ".join(str(data.get("note") or "").split()).strip()
        if not title:
            return {"status": "error", "message": "请先填写片名"}
        if len(title) > 40:
            title = title[:40]
        if typ not in _APP_TYPE_MAP:
            typ = "电影"
        vres = check_request_policy(title, note)
        if vres.get("blocked"):
            logger.warning(f"[求片] 新表单被拦截 category={vres.get('category')} user={uname} title={title!r}")
            return {"status": "error", "message": _req_policy_block_message(False)}

        mtype = _APP_TYPE_MAP.get(typ, "movie")
        # 搜索建议选中的 TMDB 信息（tmdb_id / 海报 / 年份 / 评分）；没选或字段缺失则按片名向后端补全
        try:
            in_tid = int(data.get("tmdb_id") or 0)
        except Exception:
            in_tid = 0
        in_poster = _tmdb_poster_url(data.get("poster_path") or "")
        in_year = str(data.get("year") or "").strip()[:4]
        try:
            in_rating = float(data.get("rating") or 0)
        except Exception:
            in_rating = 0
        in_rating_txt = (format(round(in_rating, 1), "g") if in_rating > 0 else "")
        meta = {}
        if in_tid > 0 and in_poster:
            meta = {"tmdb_id": in_tid, "media_type": mtype, "poster_path": in_poster,
                    "year": in_year, "rating": in_rating_txt}
        else:
            meta = _tmdb_meta_lookup(title, typ, in_tid or None) or {}
            if meta:
                if in_poster:
                    meta["poster_path"] = in_poster
                if in_year and not meta.get("year"):
                    meta["year"] = in_year
                if in_rating_txt and not meta.get("rating"):
                    meta["rating"] = in_rating_txt

        # 提交前先查片库：对应电影/剧集已存在则直接拒绝，不扣币、不占额度、不保存任何记录。
        try:
            hit = request_library_hit(
                request,
                int(meta.get("tmdb_id") or in_tid or 0) if meta else in_tid,
                mtype,
                0,
                str((meta or {}).get("title") or title),
                str((meta or {}).get("year") or in_year or ""),
            )
            if hit:
                logger.info(f"[求片] 新表单提交命中片库已有 user={uid} title={title!r} hit={hit}")
                return {"status": "error", "message": _library_dup_message(hit, title)}
        except Exception as e:
            logger.warning(f"[求片] 片库查重异常（放行）: {e}")

        conn = sqlite3.connect(DB_PATH, timeout=15); c = conn.cursor()
        cost = 5
        c.execute("SELECT value FROM point_config WHERE key = 'req_form_cost'")
        cf = c.fetchone()
        if cf and cf[0] is not None:
            try: cost = max(0, int(cf[0]))
            except Exception: cost = 5
        c.execute("SELECT points, req_quota, growth FROM users_meta WHERE user_id = ?", (shared_id,))
        prow = c.fetchone()
        points_before = int(prow[0] or 0) if prow else 0
        quota = -1 if (not prow or prow[1] is None) else int(prow[1])
        growth = int(prow[2] or 0) if prow else 0
        # 无限额度用户求片不消耗茉莉币（扣费前先判额度，也不做余额拦截）
        if quota < 0:
            cost = 0
        if cost > 0 and points_before < cost:
            conn.close()
            logger.info(f"[求片] 新表单被拒绝(茉莉币不足) user={uname} title={title!r} cost={cost} points={points_before}")
            return {"status": "error", "message": "茉莉币不足，明天签到再来求片"}

        if meta and int(meta.get("tmdb_id") or 0) > 0:
            req_tid = int(meta["tmdb_id"])
            req_poster = meta.get("poster_path") or ""
            req_year = meta.get("year") or ""
            req_rating = str(meta.get("rating") or "")
        else:
            c.execute("SELECT MIN(tmdb_id) AS m FROM media_requests")
            mn = c.fetchone()
            min_id = mn[0] if mn else None
            req_tid = (int(min_id) if min_id is not None else 0) - 1
            if req_tid >= 0: req_tid = -1
            req_poster = ""
            req_year = ""
            req_rating = ""
        c.execute("INSERT OR IGNORE INTO media_requests (tmdb_id, media_type, title, year, poster_path, status, season, rating, genre, note) VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?, ?)",
                  (req_tid, mtype, title, req_year, req_poster, req_rating, typ, note))
        if req_tid > 0 and (req_poster or req_year or req_rating):
            # 同名工单已存在但缺字段时顺手补齐，不覆盖已有值
            c.execute("UPDATE media_requests SET poster_path = CASE WHEN COALESCE(poster_path,'')='' THEN ? ELSE poster_path END, year = CASE WHEN COALESCE(year,'')='' THEN ? ELSE year END, rating = CASE WHEN COALESCE(rating,'')='' THEN ? ELSE rating END WHERE tmdb_id = ? AND season = 0",
                      (req_poster, req_year, req_rating, req_tid))
        c.execute("INSERT OR IGNORE INTO request_users (tmdb_id, user_id, username, season) VALUES (?, ?, ?, 0)",
                  (req_tid, shared_id, uname))
        c.execute("INSERT INTO app_requests (tmdb_id, user_id, username, title, type, note) VALUES (?, ?, ?, ?, ?, ?)",
                  (req_tid, shared_id, uname, title, typ, note))

        points_after = points_before
        if cost > 0:
            points_after = points_before - cost
            _set_shared(c, shared_id, points=points_after, growth=growth + 10)
            c.execute("INSERT INTO point_logs (user_id, username, action, amount, balance) VALUES (?, ?, ?, ?, ?)",
                      (shared_id, uname, "提交求片: " + title, -cost, points_after))
        else:
            _set_shared(c, shared_id, growth=growth + 10)
        if quota > 0:
            _set_shared(c, shared_id, req_quota=quota - 1)

        c.execute("SELECT COUNT(*) AS cnt FROM media_requests WHERE status IN (0, 4)")
        qc = c.fetchone(); queue_no = int(qc[0] or 0) if qc else 1
        c.execute("SELECT COUNT(*) AS cnt FROM request_users WHERE user_id = ?", (shared_id,))
        tc = c.fetchone(); total = int(tc[0] or 0) if tc else 1
        submitted_at = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        conn.commit(); conn.close()
        logger.info(f"[求片] 新表单提交成功 user={uname} title={title!r} tmdb={req_tid} type={typ} cost={cost}")

        try:
            add_sys_notification("request", "收到新求片: " + title, "用户 " + uname + " 提交了新的求片", "/requests_admin")
            _notify_res = bot_user._notify_new_request(req_tid, 0, title, uname, mtype)
            if isinstance(_notify_res, dict) and _notify_res.get("failed"):
                logger.warning(f"[求片] 新表单管理员通知未完全送达 user={uname} title={title!r}: {_notify_res}")
        except Exception as e:
            logger.warning(f"[求片] 新表单通知异常: {e}")

        medall = ''
        if total == 5: medall = "request-5"
        elif total == 20: medall = "request-20"
        elif total == 50: medall = "request-50"
        ticket = {
            "id": req_tid, "queue_no": queue_no, "title": title, "type": typ,
            "note": note, "poster_path": req_poster, "year": req_year, "rating": req_rating,
            "status": 0, "user": uname, "cost": cost, "points_before": points_before,
            "points_after": points_after, "growth": growth + 10, "growth_before": growth,
            "submitted_at": submitted_at, "total": total,
            "achive": total in (5, 10), "medal": medall,
        }
        return {"status": "success", "message": "求片已提交", "ticket": ticket,
                "coins": points_after, "growth": growth + 10, "total": total}
    except Exception as e:
        return {"status": "error", "message": "提交失败: " + str(e)}


@router.post("/api/requests/app_cancel")
async def app_cancel_request(request: Request):
    """会员端自助取消待审核求片（网页版「我的求片」）。"""
    user = request.session.get("req_user")
    if not user:
        return {"status": "error", "message": "请先绑定 Emby 账号"}
    uid, _canon, _which = _member_data(request, user)
    shared_id = _canon or uid
    uname = ""
    try:
        uname = user.get("Name") or ""
    except Exception:
        uname = ""
    try:
        data = await request.json()
    except Exception:
        return {"status": "error", "message": "参数错误"}
    if not uname:
        try:
            r0 = query_db("SELECT username FROM request_users WHERE user_id = ? LIMIT 1", (shared_id,), one=True)
            uname = str(r0["username"] or "") if r0 else ""
        except Exception:
            pass
    res = bot_user.cancel_user_request(
        shared_id, uname, data.get("tmdb_id"), data.get("season") or 0, source="web")
    if not res.get("ok"):
        return {"status": "error", "message": res.get("message") or "取消失败"}
    msg = "已取消求片"
    if res.get("refund_quota"):
        msg += "，已退回 1 次求片额度"
    if res.get("refund_points"):
        msg += "，已退回 %d 茉莉币" % int(res["refund_points"])
    logger.info(f"[求片] 网页取消成功 user={uname} tmdb={data.get('tmdb_id')} season={data.get('season') or 0} "
                f"full={res.get('full_deleted')} remaining={res.get('remaining')}")
    return {"status": "success", "message": msg,
            "refund_quota": int(res.get("refund_quota") or 0),
            "refund_points": int(res.get("refund_points") or 0)}


def _app_req_all_scope(uid: str = ""):
    """管理员账号在求片页切「全站求片」时用的全站列表（字段与会员端「我的求片」一致）。"""
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15); conn.row_factory = sqlite3.Row; c = conn.cursor()
        c.execute(
            "SELECT m.tmdb_id, m.media_type, m.title, COALESCE(m.season, 0) AS season, "
            "COALESCE(m.status, 0) AS status, COALESCE(m.poster_path, '') AS poster_path, "
            "COALESCE(m.rating, '') AS rating, COALESCE(m.genre, '') AS genre, COALESCE(m.year, '') AS year, "
            "COALESCE(m.reject_reason, '') AS reject_reason, COALESCE(m.created_at, '') AS created_at, "
            "COUNT(r.user_id) AS cnt, GROUP_CONCAT(COALESCE(r.username, '系统用户'), ', ') AS requested_by "
            "FROM media_requests m LEFT JOIN request_users r ON m.tmdb_id = r.tmdb_id AND m.season = r.season "
            "GROUP BY m.tmdb_id, m.season ORDER BY m.created_at DESC LIMIT 120")
        rows = [dict(x) for x in c.fetchall()]
        mine_cnt = 0
        if uid:
            try:
                c.execute(
                    "SELECT COUNT(DISTINCT m.tmdb_id || ':' || COALESCE(m.season, 0)) FROM media_requests m "
                    "JOIN request_users r ON m.tmdb_id = r.tmdb_id AND m.season = r.season WHERE r.user_id = ?", (uid,))
                mine_cnt = int(c.fetchone()[0] or 0)
            except Exception:
                mine_cnt = 0
        conn.close()
        result = []
        for r in rows:
            tid = int(r.get("tmdb_id") or 0); sea = int(r.get("season") or 0)
            mtype = str(r.get("media_type") or "movie"); st = int(r.get("status") or 0)
            ep_done, ep_total = (0, 0)
            if mtype == "tv" and st == 2 and tid > 0:
                ep_done, ep_total = _req_episode_progress(tid, mtype, sea)
            result.append({
                "tmdb_id": tid, "title": str(r.get("title") or "—"),
                "base_title": str(r.get("title") or "—"),
                "year": str(r.get("year") or ""), "poster_path": str(r.get("poster_path") or ""),
                "rating": str(r.get("rating") or ""), "genre": str(r.get("genre") or ""),
                "type": {"tv": "剧集", "anime": "动漫", "documentary": "纪录片"}.get(mtype, "电影"),
                "media_type": mtype, "season": sea, "status": st,
                "created_at": str(r.get("created_at") or ""), "note": "",
                "reject_reason": str(r.get("reject_reason") or ""),
                "ep_done": ep_done, "ep_total": ep_total, "matched": tid > 0,
                "requested_by": str(r.get("requested_by") or "—"), "request_count": int(r.get("cnt") or 0),
            })
        return {"status": "success", "data": result, "total": len(result), "scope": "all",
                "scope_counts": {"all": len(result), "mine": mine_cnt}}
    except Exception as e:
        logger.warning(f"[全站求片] {type(e).__name__}: {e}")
        return {"status": "error", "message": "全站求片取不到"}


@router.get("/api/requests/app_my")
def get_app_my_requests(request: Request, scope: str = "mine"):
    """新版「我的求片」：新表单单 + 旧链路单合并，统一给会员端求片页。

    与管理端 / bot 的求片列表同源：负数占位单走 _req_manual_tmdb_fix 懒补全真实 TMDB，
    缺海报/年份的正 id 工单按 tmdb_id 或片名补全并回写，不再让会员端只看到空壳记录。
    管理员账号可传 scope=all 查看全站求片（普通会员仍只能看本人）。
    """
    user = request.session.get("req_user")
    if not user: return {"status": "error", "message": "未登录"}
    uid, _canon, _which = _member_data(request, user)
    shared_id = _canon or uid  # 我的求片账号通用
    is_admin = bool(request.session.get("user"))
    if str(scope or "mine").lower() == "all":
        if not is_admin:
            return {"status": "error", "message": "无权查看全站求片"}
        return _app_req_all_scope(shared_id)
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15); conn.row_factory = sqlite3.Row; c = conn.cursor()
        c.execute(
            "SELECT a.tmdb_id AS id, a.title, a.type, a.note, a.created_at, COALESCE(a.season, 0) AS season, "
            "COALESCE(m.status, 0) AS status, COALESCE(m.poster_path, '') AS poster_path, "
            "COALESCE(m.rating, '') AS rating, COALESCE(m.genre, a.type) AS genre, "
            "COALESCE(m.year, '') AS year, COALESCE(m.media_type, '') AS media_type, "
            "COALESCE(m.reject_reason, '') AS reject_reason "
            "FROM app_requests a LEFT JOIN media_requests m ON a.tmdb_id = m.tmdb_id AND m.season = COALESCE(a.season, 0) "
            "WHERE a.user_id = ? ORDER BY a.created_at DESC LIMIT 60", (shared_id,))
        rows = [dict(r) for r in c.fetchall()]
        seen = set()
        for r in rows:
            sea = int(r.get("season") or 0)
            if not r.get("media_type"):
                r["media_type"] = _APP_TYPE_MAP.get(str(r.get("type") or "电影"), "movie")
            seen.add((int(r.get("id") or 0), sea))
        c.execute(
            "SELECT r.tmdb_id AS id, m.title, m.media_type, m.season, r.requested_at AS created_at, "
            "COALESCE(m.status, 0) AS status, COALESCE(m.poster_path, '') AS poster_path, "
            "COALESCE(m.rating, '') AS rating, COALESCE(m.year, '') AS year, "
            "COALESCE(m.genre, '') AS genre, COALESCE(m.reject_reason, '') AS reject_reason "
            "FROM request_users r JOIN media_requests m ON r.tmdb_id = m.tmdb_id AND r.season = m.season "
            "WHERE r.user_id = ? ORDER BY r.requested_at DESC LIMIT 60", (shared_id,))
        for x in c.fetchall():
            r = dict(x)
            key = (int(r.get("id") or 0), int(r.get("season") or 0))
            if key in seen: continue
            seen.add(key)
            mt = str(r.get("media_type") or "movie")
            r["type"] = {"tv": "剧集", "anime": "动漫", "documentary": "纪录片"}.get(mt, "电影")
            r["note"] = ""
            rows.append(r)
        rows.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)

        # 与管理端/bot 同口径的 TMDB 补全（每次最多 4 条，避免首屏被上游慢查询拖住）
        changed = 0
        budget = 4
        for r in rows:
            try: tid = int(r.get("id") or 0)
            except Exception: tid = 0
            sea = int(r.get("season") or 0)
            base_title = str(r.get("title") or "").strip()
            mtype = str(r.get("media_type") or _APP_TYPE_MAP.get(str(r.get("type") or "电影"), "movie"))
            if tid <= 0 and budget > 0:
                budget -= 1
                new_tid = 0
                try:
                    new_tid = int(bot_user._req_manual_tmdb_fix(tid, sea, {"title": base_title, "media_type": mtype}) or 0)
                except Exception:
                    new_tid = 0
                if new_tid > 0:
                    tid = new_tid
                    r["id"] = new_tid
                    c.execute("SELECT status, poster_path, rating, year, media_type, reject_reason FROM media_requests WHERE tmdb_id = ? AND season = ?", (new_tid, sea))
                    mr = c.fetchone()
                    if mr:
                        r["status"] = mr["status"] if mr["status"] is not None else r.get("status", 0)
                        for k in ("poster_path", "rating", "year", "reject_reason"):
                            if mr[k]: r[k] = mr[k]
                        if mr["media_type"]: r["media_type"] = mr["media_type"]
            if tid > 0 and budget > 0 and (not (r.get("poster_path") or "") or not (r.get("year") or "")):
                budget -= 1
                typ_cn = "剧集" if str(r.get("media_type") or "") in ("tv", "剧集") else str(r.get("type") or "电影")
                meta = _cached_call(("tmdbmeta", tid, typ_cn, base_title), 300,
                                    lambda: _tmdb_meta_lookup(base_title, typ_cn, tid)) or {}
                if meta:
                    if meta.get("poster_path") and not r.get("poster_path"): r["poster_path"] = meta["poster_path"]
                    if meta.get("year") and not r.get("year"): r["year"] = meta["year"]
                    if meta.get("rating") and not r.get("rating"): r["rating"] = meta["rating"]
                    try:
                        c.execute(
                            "UPDATE media_requests SET poster_path = CASE WHEN COALESCE(poster_path,'')='' THEN ? ELSE poster_path END, "
                            "year = CASE WHEN COALESCE(year,'')='' THEN ? ELSE year END, "
                            "rating = CASE WHEN COALESCE(rating,'')='' THEN ? ELSE rating END WHERE tmdb_id = ? AND season = ?",
                            (meta.get("poster_path") or "", meta.get("year") or "", meta.get("rating") or "", tid, sea))
                        changed += 1
                    except Exception:
                        pass
        if changed:
            try: conn.commit()
            except Exception: pass
        conn.close()

        result = []
        dedupe = set()
        for r in rows:
            tid = int(r.get("id") or 0)
            sea = int(r.get("season") or 0)
            mtype = str(r.get("media_type") or _APP_TYPE_MAP.get(str(r.get("type") or "电影"), "movie"))
            typ = str(r.get("type") or "") or {"tv": "剧集", "anime": "动漫", "documentary": "纪录片"}.get(mtype, "电影")
            st = int(r.get("status") or 0)
            key = (tid, sea)
            if key in dedupe:
                continue
            dedupe.add(key)
            ep_done, ep_total = (0, 0)
            if mtype == "tv" and st == 2 and tid > 0:
                ep_done, ep_total = _req_episode_progress(tid, "tv", sea)
            result.append({
                "tmdb_id": tid,
                "title": str(r.get("title") or "—"),
                "base_title": str(r.get("title") or "—"),
                "year": str(r.get("year") or ""),
                "poster_path": str(r.get("poster_path") or ""),
                "rating": str(r.get("rating") or ""),
                "genre": str(r.get("genre") or ""),
                "type": typ,
                "media_type": mtype,
                "season": sea,
                "status": st,
                "created_at": str(r.get("created_at") or ""),
                "note": str(r.get("note") or ""),
                "reject_reason": str(r.get("reject_reason") or ""),
                "ep_done": ep_done,
                "ep_total": ep_total,
                "matched": tid > 0,
            })
        resp = {"status": "success", "data": result, "total": len(result), "scope": "mine"}
        if is_admin:
            try:
                conn2 = sqlite3.connect(DB_PATH, timeout=15); c2 = conn2.cursor()
                c2.execute("SELECT COUNT(DISTINCT tmdb_id || ':' || COALESCE(season, 0)) FROM media_requests")
                all_cnt = int(c2.fetchone()[0] or 0); conn2.close()
            except Exception:
                all_cnt = len(result)
            resp["scope_counts"] = {"mine": len(result), "all": all_cnt}
        return resp
    except Exception as e:
        logger.warning(f"[我的求片] {type(e).__name__}: {e}")
        return {"status": "error", "message": "我的求片取不到"}


def _rowget(r, key):
    try: return r[key] or ""
    except Exception: pass
    try: return r.get(key) or ""
    except Exception: pass
    return ""


@router.get("/api/requests/hot")
def get_hot_requests(request: Request, limit: str = "6"):
    """「大家都在求」热度榜：正式求片单 + 想看票合并，按想看人数倒序。"""
    user = request.session.get("req_user")
    if not user: return {"status": "error", "message": "未登录"}
    uid, _canon, _which = _member_data(request, user)
    shared_id = _canon or uid
    try: lim = max(1, min(20, int(limit or 6)))
    except Exception: lim = 6

    def _work():
        try:
            conn = sqlite3.connect(DB_PATH, timeout=15); conn.row_factory = sqlite3.Row; c = conn.cursor()
            c.execute("SELECT tmdb_id, season, title, year, poster_path, media_type, rating, genre FROM media_requests ORDER BY created_at DESC LIMIT 400")
            mrows = c.fetchall()
            c.execute("SELECT tmdb_id, season, COUNT(DISTINCT user_id) AS cnt FROM request_users GROUP BY tmdb_id, season")
            rcnt = {(int(r["tmdb_id"]), int(r["season"] or 0)): int(r["cnt"] or 0) for r in c.fetchall()}
            c.execute("SELECT tmdb_id, season, COUNT(DISTINCT user_id) AS cnt FROM req_wants GROUP BY tmdb_id, season")
            wcnt = {(int(r["tmdb_id"]), int(r["season"] or 0)): int(r["cnt"] or 0) for r in c.fetchall()}
            c.execute("SELECT tmdb_id, season FROM req_wants WHERE user_id = ?", (shared_id,))
            mine = {(int(r["tmdb_id"]), int(r["season"] or 0)) for r in c.fetchall()}
            c.execute("SELECT COUNT(*) AS cnt FROM req_wants WHERE user_id = ?", (shared_id,))
            trow = c.fetchone()
            my_total = int(trow["cnt"] or 0) if trow else 0
            conn.close()
        except Exception as e:
            logger.warning(f"[求片热门] {type(e).__name__}: {e}")
            return {"status": "error", "message": "热门榜取不到，稍后再试"}

        merged = {}
        for r in mrows:
            k = (int(r["tmdb_id"]), int(r["season"] or 0))
            if k in merged: continue
            merged[k] = {
                "tmdb_id": k[0], "season": k[1], "title": r["title"] or "未知",
                "year": r["year"] or "", "poster_path": r["poster_path"] or "",
                "media_type": r["media_type"] or "movie",
                "rating": _rowget(r, "rating"), "genre": _rowget(r, "genre"),
                "wants": int(rcnt.get(k, 0)) + int(wcnt.get(k, 0)),
            }
        items = sorted(merged.values(), key=lambda x: (-x["wants"], x["title"]))[:lim]
        for it in items:
            it["mine"] = (it["tmdb_id"], it["season"]) in mine
        return {"status": "success", "data": items, "my_total": my_total, "goal": 5}

    return _cached_call(("hot", shared_id, lim), 20, _work)


@router.post("/api/requests/want")
async def want_media_request(request: Request):
    """+1 想看（可取消）：点一次加票，再点一次收回；不占求片额度、不扣币。"""
    user = request.session.get("req_user")
    if not user: return {"status": "error", "message": "未登录"}
    uid, _canon, _which = _member_data(request, user); uname = user.get("Name") or ""
    shared_id = _canon or uid  # 想看票账号通用
    try:
        data = await request.json()
        tmdb_id = int(data.get("tmdb_id") or 0); season = int(data.get("season") or 0)
        title = data.get("title") or ""
        if tmdb_id <= 0: return {"status": "error", "message": "缺少片名 id"}
        conn = sqlite3.connect(DB_PATH, timeout=15); c = conn.cursor()
        c.execute("SELECT 1 FROM req_wants WHERE tmdb_id = ? AND season = ? AND user_id = ?", (tmdb_id, season, shared_id))
        exists = bool(c.fetchone())
        if exists:
            c.execute("DELETE FROM req_wants WHERE tmdb_id = ? AND season = ? AND user_id = ?", (tmdb_id, season, shared_id))
            wanted = False
        else:
            if check_request_policy(title).get("blocked"):
                conn.close()
                return {"status": "error", "message": _req_policy_block_message(False)}
            c.execute("INSERT OR IGNORE INTO req_wants (tmdb_id, season, user_id, username, title, year, poster_path, media_type) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                      (tmdb_id, season, shared_id, uname, title, data.get("year") or "",
                       data.get("poster_path") or "", data.get("media_type") or "movie"))
            wanted = True
        c.execute("SELECT COUNT(DISTINCT user_id) AS cnt FROM req_wants WHERE tmdb_id = ? AND season = ?", (tmdb_id, season))
        wrow = c.fetchone(); wants_w = int(wrow[0] or 0) if wrow else 0
        c.execute("SELECT COUNT(DISTINCT user_id) AS cnt FROM request_users WHERE tmdb_id = ? AND season = ?", (tmdb_id, season))
        rrow = c.fetchone(); wants_r = int(rrow[0] or 0) if rrow else 0
        c.execute("SELECT COUNT(*) AS cnt FROM req_wants WHERE user_id = ?", (shared_id,))
        trow = c.fetchone(); my_total = int(trow[0] or 0) if trow else 0
        conn.commit(); conn.close()
        try: _API_CACHE.clear()
        except Exception: pass
        return {"status": "success", "wanted": wanted, "already": not wanted,
                "wants": wants_r + wants_w, "my_total": my_total, "goal": 5,
                "achieve": wanted and my_total >= 5,
                "message": "已 +1 想看" if wanted else "已取消想看"}
    except Exception as e:
        return {"status": "error", "message": "想看没记上：" + str(e)}

_REQ_PROG_CACHE = {}


def _req_episode_progress(tmdb_id, media_type, season=0):
    """已入库剧集的入库进度：Emby 本地已入库集数 / TMDB 该季总集数。失败返回 (0, 0)。"""
    if str(media_type or "") != "tv":
        return 0, 0
    try:
        tid = int(tmdb_id or 0)
    except Exception:
        tid = 0
    if tid <= 0:
        return 0, 0
    try:
        sn = int(season or 0)
    except Exception:
        sn = 0
    ck = f"prog:{tid}:{sn}"
    now = time.time()
    hit = _REQ_PROG_CACHE.get(ck)
    if hit and now - hit[0] < 300:
        return hit[1], hit[2]
    done = 0
    total = 0
    try:
        key = cfg.get("tmdb_api_key")
        if key:
            r = requests.get(f"https://api.themoviedb.org/3/tv/{tid}",
                             params={"api_key": key, "language": "zh-CN"}, timeout=5)
            if getattr(r, "status_code", 0) == 200:
                seasons = (r.json() or {}).get("seasons") or []
                if sn > 0:
                    for s in seasons:
                        if int(s.get("season_number") or 0) == sn:
                            total = int(s.get("episode_count") or 0)
                            break
                else:
                    total = sum(int(s.get("episode_count") or 0) for s in seasons
                                if int(s.get("season_number") or 0) > 0)
        host = cfg.get("emby_host"); ekey = cfg.get("emby_api_key")
        if host and ekey:
            admin_id = get_emby_admin(host, ekey)
            if admin_id:
                s_res = requests.get(
                    f"{host}/emby/Users/{admin_id}/Items?AnyProviderIdEquals=tmdb.{tid}&IncludeItemTypes=Series&Recursive=true&api_key={ekey}",
                    timeout=5).json()
                if s_res.get("Items"):
                    sid = s_res["Items"][0]["Id"]
                    ep_res = requests.get(
                        f"{host}/emby/Users/{admin_id}/Items?ParentId={sid}&IncludeItemTypes=Episode&Recursive=true&Fields=ParentIndexNumber&api_key={ekey}",
                        timeout=5).json()
                    eps = ep_res.get("Items") or []
                    if sn > 0:
                        done = sum(1 for e in eps if int(e.get("ParentIndexNumber") or 0) == sn)
                    else:
                        done = len(eps)
    except Exception as e:
        logger.warning(f"[求片] 入库进度查询失败 tmdb={tid}: {e}")
    _REQ_PROG_CACHE[ck] = (now, done, total)
    return done, total


@router.get("/api/manage/requests")
def get_all_requests(request: Request, page: int = 0, limit: int = 0):
    if not request.session.get("user"): return {"status": "error", "message": "无权访问"}
    # 当前登录管理员（同时也有 req_user）的 Emby 用户 ID，用于区分「我的求片 / 全站求片」
    cur_uid = ""
    ru = request.session.get("req_user") or {}
    if ru.get("Id"): cur_uid = str(ru.get("Id"))
    if not cur_uid:
        u = request.session.get("user") or {}
        cur_uid = str(u.get("id") or u.get("Id") or "")
    conn = sqlite3.connect(DB_PATH, timeout=15); c = conn.cursor()
    query = "SELECT m.tmdb_id, m.media_type, m.title, m.year, m.poster_path, m.status, m.season, m.created_at, COUNT(r.user_id) as cnt, GROUP_CONCAT(COALESCE(r.username, '系统用户'), ', ') as users, m.reject_reason, GROUP_CONCAT(r.user_id, '|') as uids FROM media_requests m LEFT JOIN request_users r ON m.tmdb_id = r.tmdb_id AND m.season = r.season GROUP BY m.tmdb_id, m.season ORDER BY m.status ASC, m.created_at DESC"
    c.execute(query)
    rows = c.fetchall()
    conn.close()

    results = []
    for r in rows:
        base_title = str(r[2] or "")
        ep_done, ep_total = (0, 0)
        if r[1] == 'tv' and int(r[5] or 0) == 2:
            ep_done, ep_total = _req_episode_progress(r[0], r[1], r[6])
        ids = [x for x in str(r[11] or "").split("|") if x]
        results.append({"tmdb_id": r[0], "media_type": r[1], "title": base_title + (f" 第 {r[6]} 季" if r[1]=='tv' and int(r[6] or 0) > 0 else ""),
                        "base_title": base_title, "year": r[3], "poster_path": r[4], "status": r[5], "season": r[6],
                        "created_at": r[7], "request_count": r[8], "requested_by": r[9], "reject_reason": r[10],
                        "ep_done": ep_done, "ep_total": ep_total,
                        "requester_ids": ids, "mine": bool(cur_uid and cur_uid in ids)})
    total = len(results)
    if page and page > 0:
        limit = max(1, min(200, int(limit or 20)))
        start_idx = (int(page) - 1) * limit
        page_results = results[start_idx:start_idx + limit]
    else:
        limit = total or 1
        page = 1
        page_results = results
    return {"status": "success", "data": page_results, "current_user_id": cur_uid,
            "pagination": {"page": int(page), "limit": int(limit), "total": total,
                           "total_pages": (total + limit - 1) // limit if total else 0}}

@router.post("/api/manage/requests/batch")
def batch_manage_action(data: BulkAdminActionModel, request: Request):
    if not request.session.get("user"): return {"status": "error", "message": "权限不足"}
        
    results = []
    for item in data.items:
        tid = int(item['tmdb_id']); sn = int(item.get('season') or 0)
        if data.action in ("approve", "manual", "finish"):
            row = query_db("SELECT title FROM media_requests WHERE tmdb_id = ? AND season = ?", (tid, sn), one=True)
            if row:
                vres = check_request_policy(row["title"] or "")
                if vres.get("blocked"):
                    results.append({
                        "tmdb_id": tid, "season": sn, "ok": False,
                        "error": f"命中求片内容限制（{vres.get('category')}），只能拒绝，不能通过/接单/入库",
                        "policy_blocked": True,
                    })
                    continue
        if data.action == "approve":
            row = query_db("SELECT * FROM media_requests WHERE tmdb_id = ? AND season = ?", (tid, sn), one=True)
            if not row:
                results.append({"tmdb_id": tid, "season": sn, "ok": False, "error": "工单不存在"})
                continue
            mp_on = bool(str(cfg.get("moviepilot_url") or "").strip() and str(cfg.get("moviepilot_token") or "").strip())
            if mp_on:
                pushed, note = bot_user._mp_subscribe(row)
                target_status = 1 if pushed else 4
            else:
                note, target_status = "手动上片", 4
            result = bot_user.change_request_status(tid, sn, target_status, source="web", bot=bot)
            result.update({"tmdb_id": tid, "season": sn, "action": data.action, "note": note})
            results.append(result)
            continue

        elif data.action == "manual":
            target_status = 4
        elif data.action == "reject":
            target_status = 3
        elif data.action == "finish":
            target_status = 2
        elif data.action == "delete":
            execute_sql("DELETE FROM media_requests WHERE tmdb_id = ? AND season = ?", (tid, sn))
            execute_sql("DELETE FROM request_users WHERE tmdb_id = ? AND season = ?", (tid, sn))
            results.append({"tmdb_id": tid, "season": sn, "ok": True, "deleted": True})
            continue
        else:
            results.append({"tmdb_id": tid, "season": sn, "ok": False, "error": "不支持的操作"})
            continue
        result = bot_user.change_request_status(
            tid, sn, target_status,
            reason=data.reject_reason if data.action == "reject" else None,
            source="web", bot=bot,
        )
        result.update({"tmdb_id": tid, "season": sn, "action": data.action})
        results.append(result)

    failed = [r for r in results if not r.get("ok")]
    return {"status": "error" if failed else "success", "message": "部分操作失败" if failed else "操作已执行", "results": results}

@router.post("/api/manage/requests/action")
def manage_request_action(data: AdminActionModel, request: Request):
    return batch_manage_action(BulkAdminActionModel(items=[{"tmdb_id": data.tmdb_id, "season": data.season}], action=data.action, reject_reason=data.reject_reason), request)

@router.get("/api/requests/pending_notify")
def get_pending_notify(request: Request):
    if not request.session.get("user"): return {"status": "error"}
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15); conn.row_factory = sqlite3.Row; c = conn.cursor()
        
        c.execute("SELECT COUNT(*) as cnt FROM media_requests WHERE status = 0")
        req_count = (c.fetchone() or {'cnt': 0})['cnt']
        c.execute("SELECT m.tmdb_id, m.media_type, m.title, m.poster_path, m.season, m.created_at, GROUP_CONCAT(COALESCE(r.username, '未知用户'), ', ') as users FROM media_requests m LEFT JOIN request_users r ON m.tmdb_id = r.tmdb_id AND m.season = r.season WHERE m.status = 0 GROUP BY m.tmdb_id, m.season ORDER BY m.created_at DESC LIMIT 5")
        req_rows = c.fetchall()

        c.execute("SELECT COUNT(*) as cnt FROM media_feedback WHERE status = 0")
        feed_count = (c.fetchone() or {'cnt': 0})['cnt']
        
        c.execute("""
            SELECT f.id, f.item_name, f.username, f.issue_type, f.created_at,
                   COALESCE(
                       NULLIF(f.poster_path, ''), 
                       (SELECT poster_path FROM media_requests m WHERE m.title = f.item_name LIMIT 1),
                       (SELECT poster_path FROM media_requests m WHERE f.item_name LIKE m.title || '%' LIMIT 1)
                   ) as poster
            FROM media_feedback f 
            WHERE f.status = 0 ORDER BY f.created_at DESC LIMIT 5
        """)
        feed_rows = c.fetchall()
        
        conn.close()
        
        items = []
        for r in req_rows:
            items.append({
                "id": f"req_{r['tmdb_id']}_{r['season']}", 
                "title": r['title'] + (f" (第{r['season']}季)" if r['media_type'] == 'tv' else ""), 
                "poster": r['poster_path'], 
                "users": r['users'], 
                "time": r['created_at'],
                "type": "request"
            })
            
        for f in feed_rows:
            items.append({
                "id": f"feed_{f['id']}",
                "title": f"⚠️ 报错: {f['item_name']}",
                "poster": f['poster'] or "", 
                "users": f"{f['username']} - {f['issue_type']}",
                "time": f['created_at'],
                "type": "feedback"
            })
            
        items.sort(key=lambda x: x['time'], reverse=True)
        return {"status": "success", "count": req_count + feed_count, "items": items[:5]}
    except Exception as e: return {"status": "error", "message": str(e)}

@router.post("/api/requests/feedback/submit")
def submit_feedback(data: FeedbackSubmitModel, request: Request):
    user = request.session.get("req_user")
    if not user: return {"status": "error", "message": "请重新登录"}
    uid, _canon, _which = _member_data(request, user); uname = user.get("Name") or "未知用户"
    shared_id = _canon or uid  # 反馈记录账号通用
    
    actual_poster = data.poster_path
    if actual_poster and actual_poster.startswith("/"):
        base_url = cfg.get("pulse_url") or str(request.base_url).rstrip('/')
        actual_poster = f"{base_url}{actual_poster}"
        
    if not actual_poster or 'undefined' in actual_poster:
        conn = sqlite3.connect(DB_PATH, timeout=15); c = conn.cursor()
        c.execute("SELECT poster_path FROM media_requests WHERE ? LIKE title || '%' LIMIT 1", (data.item_name,))
        r = c.fetchone()
        if r and r[0]: actual_poster = r[0]
        conn.close()
        
    if not actual_poster or 'undefined' in actual_poster: actual_poster = ""

    conn = sqlite3.connect(DB_PATH, timeout=15); c = conn.cursor()
    c.execute("INSERT INTO media_feedback (item_name, user_id, username, issue_type, description, poster_path) VALUES (?, ?, ?, ?, ?, ?)",
              (data.item_name, shared_id, uname, data.issue_type, data.description, actual_poster))
    feed_id = c.lastrowid
    conn.commit(); conn.close()
    
    msg = (f"🚨 <b>新资源报错提醒</b>\n\n"
           f"👤 <b>用户</b>：{uname}\n"
           f"🎬 <b>媒体</b>：{data.item_name}\n"
           f"🏷️ <b>问题</b>：{data.issue_type}\n"
           f"📝 <b>描述</b>：{data.description or '无'}")
    
    # 同上：不再挂网页链接，TG 里点完就算处理完
    keyboard = {"inline_keyboard": [
        [{"text": "🛠️ 标记修复中", "callback_data": f"feed_fix_{feed_id}"},
         {"text": "✅ 标记已修复", "callback_data": f"feed_done_{feed_id}"}],
        [{"text": "❌ 暂不处理(忽略)", "callback_data": f"feed_reject_{feed_id}"}],
    ]}
    
    img_url = actual_poster or REPORT_COVER_URL
    bot.send_photo("sys_notify", img_url, msg, reply_markup=keyboard, platform="all")
    
    try:
        add_sys_notification(
            notify_type="system",
            title=f"⚠️ 资源报错: {uname}",
            message=f"{data.item_name} - {data.issue_type}",
            action_url="/requests_admin?tab=feedback"
        )
    except Exception as e:
        pass
    
    return {"status": "success", "message": "反馈已提交，感谢您的协助！"}

@router.get("/api/requests/feedback/my")
def get_my_feedback(request: Request):
    user = request.session.get("req_user")
    if not user: return {"status": "error", "message": "未登录"}
    uid, _canon, _which = _member_data(request, user)
    shared_id = _canon or uid
    conn = sqlite3.connect(DB_PATH, timeout=15); c = conn.cursor()
    c.execute("SELECT id, item_name, issue_type, description, status, created_at FROM media_feedback WHERE user_id = ? ORDER BY created_at DESC", (shared_id,))
    rows = c.fetchall(); conn.close()
    results = [{"id": r[0], "item_name": r[1], "issue_type": r[2], "description": r[3], "status": r[4], "created_at": r[5]} for r in rows]
    return {"status": "success", "data": results}

@router.get("/api/manage/feedback")
def get_all_feedback(request: Request, page: int = 0, limit: int = 0):
    if not request.session.get("user"): return {"status": "error"}
    conn = sqlite3.connect(DB_PATH, timeout=15); c = conn.cursor()
    c.execute("SELECT id, item_name, username, issue_type, description, status, created_at FROM media_feedback ORDER BY status ASC, created_at DESC")
    rows = c.fetchall(); conn.close()
    results = [{"id": r[0], "item_name": r[1], "username": r[2], "issue_type": r[3], "description": r[4], "status": r[5], "created_at": r[6]} for r in rows]
    total = len(results)
    if page and page > 0:
        limit = max(1, min(200, int(limit or 20)))
        start_idx = (int(page) - 1) * limit
        page_results = results[start_idx:start_idx + limit]
    else:
        limit = total or 1
        page = 1
        page_results = results
    return {"status": "success", "data": page_results,
            "pagination": {"page": int(page), "limit": int(limit), "total": total,
                           "total_pages": (total + limit - 1) // limit if total else 0}}

@router.post("/api/manage/feedback/action")
def manage_feedback_action(data: FeedbackActionModel, request: Request):
    if not request.session.get("user"): return {"status": "error"}
    status_map = {"fix": 1, "done": 2, "reject": 3, "delete": -1}
    st = status_map.get(data.action, 0)
    conn = sqlite3.connect(DB_PATH, timeout=15); c = conn.cursor()
    if st == -1: c.execute("DELETE FROM media_feedback WHERE id = ?", (data.id,))
    else: c.execute("UPDATE media_feedback SET status = ? WHERE id = ?", (st, data.id))
    conn.commit(); conn.close()
    return {"status": "success", "message": "已更新工单状态"}

@router.post("/api/manage/feedback/batch")
def batch_feedback_action(data: BulkFeedbackActionModel, request: Request):
    if not request.session.get("user"): return {"status": "error"}
    status_map = {"fix": 1, "done": 2, "reject": 3, "delete": -1}
    st = status_map.get(data.action, 0)
    conn = sqlite3.connect(DB_PATH, timeout=15); c = conn.cursor()
    for fid in data.items:
        if st == -1: c.execute("DELETE FROM media_feedback WHERE id = ?", (fid,))
        else: c.execute("UPDATE media_feedback SET status = ? WHERE id = ?", (st, fid))
    conn.commit(); conn.close()
    return {"status": "success", "message": "批量操作已完成"}

@router.get("/api/requests/safe_top")
def get_safe_top_media(category: str, request: Request):
    user = request.session.get("req_user")
    if not user: return {"status": "error", "message": "未登录"}
    uid, _canon, _which = _member_data(request, user)
    _w, _raw, host, key = _active_host_key(request)
    uid = _raw or uid
    
    try:
        from app.routers.stats import api_top_movies
        global_res = api_top_movies(request, user_id="all", category=category, sort_by="count", which=_w)
        global_items = global_res.get("data", [])
        
        if not global_items:
            return {"status": "success", "data": []}
            
        candidate_items = global_items[:30]
        item_ids = ",".join([str(i["ItemId"]) for i in candidate_items])
        
        host = (host or cfg.get("emby_host") or "").rstrip('/')
        
        emby_url = f"{host}/emby/Users/{uid}/Items?Ids={item_ids}&Recursive=true&api_key={key}"
        emby_res = requests.get(emby_url, timeout=5).json()
        
        allowed_ids = {str(item["Id"]) for item in emby_res.get("Items", [])}
        safe_top_10 = [i for i in candidate_items if str(i["ItemId"]) in allowed_ids][:10]
        
        return {"status": "success", "data": safe_top_10}
    except Exception as e:
        print(f"安全热播榜生成失败: {e}")
        return {"status": "error", "data": []}

@router.get("/api/requests/safe_latest")
def get_safe_latest(limit: int = 15, request: Request = None):
    user = request.session.get("req_user")
    if not user: return {"status": "error", "message": "未登录"}
    uid, _canon, _which = _member_data(request, user)
    _w, _raw, _host, _key = _active_host_key(request)
    uid = _raw or uid

    def _work():
        try:
            from app.routers.stats import api_latest_media
            global_res = api_latest_media(limit=24, which=_w)
            global_items = global_res.get("data", [])

            if not global_items:
                return {"status": "success", "data": []}

            item_ids = ",".join([str(i.get("Id") or i.get("ItemId")) for i in global_items])

            host = (_host or cfg.get("emby_host") or "").rstrip('/')
            key = _key or cfg.get("emby_api_key")

            emby_url = f"{host}/emby/Users/{uid}/Items?Ids={item_ids}&Recursive=true&api_key={key}"
            emby_res = requests.get(emby_url, timeout=5).json()

            allowed_ids = {str(item["Id"]) for item in emby_res.get("Items", [])}

            safe_items = []
            for i in global_items:
                i_id = str(i.get("Id") or i.get("ItemId"))
                if i_id in allowed_ids:
                    safe_items.append(i)

            return {"status": "success", "data": safe_items[:limit]}
        except Exception as e:
            return {"status": "error", "data": []}

    return _cached_call(("safe_latest", str(uid), int(limit)), 60, _work)
