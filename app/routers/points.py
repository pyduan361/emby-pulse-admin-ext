import sqlite3
import datetime
import time
import random
import json
import os
import requests
from fastapi import APIRouter, Request
from pydantic import BaseModel
from typing import List, Optional
from app.core.config import cfg, templates
from app.core.database import DB_PATH, query_db, add_sys_notification, get_notify_prefs
from app.core import personal as _personal
from app.core.media_adapter import media_api
from app.services.bot_service import bot
from app.routers.views import get_common_vars

router = APIRouter()
APP_VERSION = os.environ.get("APP_VERSION", "1.2.0.Dev")

def ensure_points_schema():
    try:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("PRAGMA table_info(users_meta)")
        cols = [col[1] for col in c.fetchall()]
        if 'points' not in cols: c.execute("ALTER TABLE users_meta ADD COLUMN points INTEGER DEFAULT 0")
            
        c.execute('''CREATE TABLE IF NOT EXISTS point_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, username TEXT, action TEXT,
            amount INTEGER, balance INTEGER, created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )''')
        
        c.execute('''CREATE TABLE IF NOT EXISTS point_config (key TEXT PRIMARY KEY, value TEXT)''')
        
        c.execute("SELECT count(*) FROM point_config")
        if c.fetchone()[0] == 0:
            default_store = [
                {"id": "renew_30", "type": "renew", "name": "账号续期 30 天", "cost": 500, "val": 30, "icon": "fa-battery-half", "color": "text-emerald-500", "desc": "延长一个月欢乐时光"},
                {"id": "invite_code", "type": "invite", "val": 30, "name": "购买一枚邀请码", "cost": 2000, "icon": "fa-ticket", "color": "text-amber-500", "desc": "自动发放 30 天注册码"}
            ]
            defaults = [
                ("enable_points", "1"), ("checkin_min", "10"), ("checkin_max", "30"),          
                ("enable_req_cost", "0"), ("req_cost", "50"), ("store_items", json.dumps(default_store, ensure_ascii=False))            
            ]
            c.executemany("INSERT INTO point_config (key, value) VALUES (?, ?)", defaults)
            
        conn.commit(); conn.close()
    except Exception as e: print(f"初始化茉莉币系统数据库失败: {e}")

ensure_points_schema()


def _member_ctx(request, user=None):
    """(个人数据 uid, 规范主键 canonical, 当前来源 which)。

    个人数据（茉莉币 / 流水 / 签到 / 茉莉号 / 称号 / 勋章 / 通知偏好）按当前来源
    那台 Emby 的原始用户 ID 各存一份；账号级权益（到期日等）仍挂在 canonical。
    """
    ru = user
    if ru is None:
        try:
            sess = request.session or {}
            ru = sess.get("req_user") or {}
        except Exception:
            ru = {}
    uid, canon, which = _personal.resolve_request(request, ru, q=query_db)
    if not uid:
        uid = str((ru or {}).get("Id") or "")
    if not canon:
        canon = str((ru or {}).get("Id") or uid)
    return uid, canon, which

class PointConfigModel(BaseModel): configs: dict
class BatchPointsModel(BaseModel): user_ids: List[str]; amount: int; reason: str

@router.get("/points")
async def points_page(request: Request):
    if not request.session.get("user"):
        return templates.TemplateResponse("login.html", {"request": request})
    
    return templates.TemplateResponse("points.html", get_common_vars(request, "points"))

@router.get("/api/points/config")
def get_points_config(request: Request):
    if not request.session.get("user"): return {"status": "error"}
    rows = query_db("SELECT key, value FROM point_config")
    config = {r['key']: r['value'] for r in rows} if rows else {}
    return {"status": "success", "data": config}

@router.post("/api/points/config")
async def save_points_config(request: Request):
    if not request.session.get("user"): return {"status": "error"}
    data = await request.json()
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    for k, v in data.get('configs', {}).items():
        if k == 'store_items' and isinstance(v, list):
            # 已取消「仅扣费人工对接」：除续期外全部按自动发码处理
            for _it in v:
                if isinstance(_it, dict) and _it.get('type') != 'renew':
                    _it['type'] = 'invite'
        if isinstance(v, (dict, list)): v = json.dumps(v, ensure_ascii=False)
        c.execute("INSERT OR REPLACE INTO point_config (key, value) VALUES (?, ?)", (k, str(v)))
    conn.commit(); conn.close()
    return {"status": "success", "message": "茉莉币配置已更新"}

@router.get("/api/points/users")
def get_users_points(request: Request):
    if not request.session.get("user"): return {"status": "error"}
    try:
        from app.core.users_cache import get_users as _get_cached_users
        try:
            emby_users, _err = _get_cached_users()
        except Exception:
            emby_users = None
        if not emby_users:
            emby_users = media_api.get("/Users", timeout=5).json()
        meta_rows = query_db("SELECT user_id, points FROM users_meta")
        points_map = {r['user_id']: (r['points'] or 0) for r in meta_rows} if meta_rows else {}
        results = [{"id": u['Id'], "name": u['Name'], "points": points_map.get(u['Id'], 0), "last_active": u.get("LastActivityDate", "从未活跃")} for u in emby_users]
        results.sort(key=lambda x: x['points'], reverse=True)
        return {"status": "success", "data": results}
    except Exception as e: return {"status": "error", "message": str(e)}

@router.post("/api/points/batch_update")
def batch_update_points(data: BatchPointsModel, request: Request):
    if not request.session.get("user"): return {"status": "error"}
    try:
        conn = sqlite3.connect(DB_PATH); c = conn.cursor()
        users = media_api.get("/Users", timeout=5).json()
        name_map = {u['Id']: u['Name'] for u in users}
        count = 0
        for uid in data.user_ids:
            c.execute("SELECT points FROM users_meta WHERE user_id = ?", (uid,))
            row = c.fetchone()
            new_pts = max(0, (row[0] or 0) + data.amount) if row else max(0, data.amount)
            if row: c.execute("UPDATE users_meta SET points = ? WHERE user_id = ?", (new_pts, uid))
            else: c.execute("INSERT INTO users_meta (user_id, points) VALUES (?, ?)", (uid, new_pts))
            c.execute("INSERT INTO point_logs (user_id, username, action, amount, balance) VALUES (?, ?, ?, ?, ?)", (uid, name_map.get(uid, "未知用户"), f"管理员操作: {data.reason}", data.amount, new_pts))
            count += 1
        conn.commit(); conn.close()
        return {"status": "success", "message": f"成功修改了 {count} 名用户的资产"}
    except Exception as e: return {"status": "error", "message": str(e)}

@router.get("/api/points/logs")
def get_point_logs(request: Request, user_id: str = None):
    if not request.session.get("user"): return {"status": "error"}
    try:
        conn = sqlite3.connect(DB_PATH); c = conn.cursor()
        if user_id: c.execute("SELECT * FROM point_logs WHERE user_id = ? ORDER BY created_at DESC LIMIT 100", (user_id,))
        else: c.execute("SELECT * FROM point_logs ORDER BY created_at DESC LIMIT 200") # 优化：空 user_id 获取全站流水
        cols = [desc[0] for desc in c.description]
        logs = [dict(zip(cols, row)) for row in c.fetchall()]
        conn.close()
        return {"status": "success", "data": logs}
    except Exception as e: return {"status": "error", "message": str(e)}

# ==========================================
# C端 API
# ==========================================
@router.get("/api/user/points/info")
def get_user_points_info(request: Request):
    user = request.session.get("req_user")
    if not user: return {"status": "error", "message": "未登录"}
    try:
        uid, _canon, _which = _member_ctx(request, user)
        conn = sqlite3.connect(DB_PATH); c = conn.cursor()
        row = c.execute("SELECT points FROM users_meta WHERE user_id = ?", (uid,)).fetchone()
        points = row[0] if row else 0
        has_checked_in = bool(c.execute("SELECT 1 FROM point_logs WHERE user_id = ? AND action = '每日签到' AND date(created_at, 'localtime') = date('now', 'localtime')", (uid,)).fetchone())
        config = {r[0]: r[1] for r in c.execute("SELECT key, value FROM point_config").fetchall()}
        try: store_items = json.loads(config.get('store_items', '[]'))
        except: store_items = []
        config['store_items'] = store_items
        # 求片额度：-1 = 不限
        try:
            qrow = c.execute("SELECT req_quota FROM users_meta WHERE user_id = ?", (uid,)).fetchone()
            req_quota = -1 if (not qrow or qrow[0] is None) else int(qrow[0])
        except Exception:
            req_quota = -1
        conn.close()
        return {"status": "success", "data": {"points": points, "has_checked_in": has_checked_in, "config": config, "req_quota": req_quota}}
    except Exception as e: return {"status": "error", "message": str(e)}

# 🔥 新增：用户自己的流水查账 API
@router.get("/api/user/points/logs")
def get_my_point_logs(request: Request):
    user = request.session.get("req_user")
    if not user: return {"status": "error"}
    try:
        uid, _canon, _which = _member_ctx(request, user)
        conn = sqlite3.connect(DB_PATH); c = conn.cursor()
        c.execute("SELECT action, amount, balance, created_at FROM point_logs WHERE user_id = ? ORDER BY created_at DESC LIMIT 50", (uid,))
        cols = [desc[0] for desc in c.description]
        logs = [dict(zip(cols, row)) for row in c.fetchall()]
        conn.close()
        return {"status": "success", "data": logs}
    except Exception as e: return {"status": "error"}

@router.post("/api/user/points/checkin")
def user_checkin(request: Request):
    user = request.session.get("req_user")
    if not user: return {"status": "error", "message": "未登录"}
    try:
        uid, _canon, _which = _member_ctx(request, user)
        conn = sqlite3.connect(DB_PATH); c = conn.cursor()
        if c.execute("SELECT 1 FROM point_logs WHERE user_id = ? AND action = '每日签到' AND date(created_at, 'localtime') = date('now', 'localtime')", (uid,)).fetchone():
            conn.close(); return {"status": "error", "message": "今天已经签到过了，明天再来吧！"}
        config = {r[0]: int(r[1]) for r in c.execute("SELECT key, value FROM point_config WHERE key IN ('checkin_min', 'checkin_max')").fetchall()}
        reward = random.randint(config.get('checkin_min', 10), config.get('checkin_max', 30))
        c.execute("INSERT OR IGNORE INTO users_meta (user_id, points, req_quota) VALUES (?, 0, -1)", (uid,))
        row = c.execute("SELECT points FROM users_meta WHERE user_id = ?", (uid,)).fetchone()
        new_points = (row[0] or 0) + reward if row else reward
        if row: c.execute("UPDATE users_meta SET points = ? WHERE user_id = ?", (new_points, uid))
        else: c.execute("INSERT INTO users_meta (user_id, points) VALUES (?, ?)", (uid, new_points))
        c.execute("INSERT INTO point_logs (user_id, username, action, amount, balance) VALUES (?, ?, ?, ?, ?)", (uid, user['Name'], "每日签到", reward, new_points))
        # 花期成长 + 连续签到
        today = datetime.datetime.now().strftime("%Y-%m-%d")
        yday = (datetime.datetime.now() - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
        c.execute("SELECT sign_streak, last_checkin_date, growth FROM users_meta WHERE user_id = ?", (uid,))
        ir = c.fetchone()
        last_d = ir[1] if ir else ''
        strek = (int(ir[0] or 0) + 1) if (ir and last_d == yday) else 1
        growth = int(ir[2] or 0) + 5 if ir else 5
        c.execute("UPDATE users_meta SET sign_streak = ?, last_checkin_date = ?, growth = ? WHERE user_id = ?", (strek, today, growth, uid))
        conn.commit(); conn.close()
        try: _IDENT_CACHE.clear()
        except Exception: pass
        return {"status": "success", "message": f"签到成功！抽中 {reward} 茉莉币", "reward": reward, "balance": new_points, "growth": growth, "streak": strek}
    except Exception as e: return {"status": "error", "message": str(e)}

class RedeemModel(BaseModel): item_id: str

@router.post("/api/user/points/redeem")
def user_redeem(data: RedeemModel, request: Request):
    user = request.session.get("req_user")
    if not user: return {"status": "error"}
    try:
        uid, _canon, _which = _member_ctx(request, user)
        conn = sqlite3.connect(DB_PATH); c = conn.cursor()
        config = {r[0]: r[1] for r in c.execute("SELECT key, value FROM point_config").fetchall()}
        try: store_items = json.loads(config.get('store_items', '[]'))
        except: store_items = []
        
        target_item = next((x for x in store_items if x.get("id") == data.item_id), None)
        if not target_item: conn.close(); return {"status": "error", "message": "商品不存在或已下架"}

        cost = int(target_item.get('cost', 0))
        c.execute("INSERT OR IGNORE INTO users_meta (user_id, points, req_quota) VALUES (?, 0, -1)", (uid,))
        row = c.execute("SELECT points FROM users_meta WHERE user_id = ?", (uid,)).fetchone()
        current_points = row[0] if row else 0

        if current_points < cost: conn.close(); return {"status": "error", "message": f"余额不足！需要 {cost} 茉莉币。"}

        # 到期日按当前来源那台账号自己的那一份（两台数据完全分开）
        exp_row = c.execute("SELECT expire_date FROM users_meta WHERE user_id = ?", (uid,)).fetchone()
        current_exp = exp_row[0] if exp_row else None
        
        if target_item.get("type") == "renew":
            if not current_exp or current_exp == "" or "2099" in current_exp or "3000" in current_exp or "永久" in current_exp:
                conn.close(); return {"status": "error", "message": "您的账号当前为【永久有效】，无需兑换续期！"}

        new_points = current_points - cost
        c.execute("UPDATE users_meta SET points = ? WHERE user_id = ?", (new_points, uid))

        new_exp_str = ""
        new_code = ""
        if target_item.get("type") == "renew":
            days = int(target_item.get("val", 30))
            today = datetime.date.today()
            try:
                exp_date = datetime.datetime.strptime(current_exp, "%Y-%m-%d").date()
                if exp_date < today: exp_date = today
            except: exp_date = today

            new_exp_date = exp_date + datetime.timedelta(days=days)
            new_exp_str = new_exp_date.strftime("%Y-%m-%d")
            c.execute("UPDATE users_meta SET expire_date = ? WHERE user_id = ?", (new_exp_str, uid))
            action_desc = f"商城兑换: {target_item.get('name')} (至 {new_exp_str})"
            try:
                if int(_which or 1) == 2:
                    from app.core import emby_multi as _em
                    _h, _k = _em.raw_host_key(2)
                else:
                    _h, _k = str(cfg.get('emby_host') or '').rstrip('/'), cfg.get('emby_api_key')
                if _h and _k:
                    requests.post(f"{_h}/emby/Users/{uid}/Policy?api_key={_k}", json={"IsDisabled": False}, timeout=3)
            except Exception:
                pass
        else: 
            # 非续期商品一律自动发邀请码：原「仅扣费人工对接」已取消。
            try:
                from app.services.admin_ops import gen_invites
                _codes = gen_invites(int(target_item.get("val") or 30), 1)
                new_code = _codes[0] if _codes else ""
            except Exception as _e:
                print(f"商城自动发码失败: {_e}")
            if not new_code:
                # 发不出码就不许扣币：事务未提交，关连接即回滚
                conn.close()
                return {"status": "error", "message": "发码失败，本次未扣币，请联系管理员处理"}
            action_desc = f"商城兑换: {target_item.get('name')} → {new_code}"

        c.execute("INSERT INTO point_logs (user_id, username, action, amount, balance) VALUES (?, ?, ?, ?, ?)", (uid, user['Name'], action_desc, -cost, new_points))
        conn.commit(); conn.close()

        # 🔥 发送机器人提醒给管理员和通知中心
        try:
            msg = f"🎁 <b>茉莉币商城兑换提醒</b>\n\n👤 <b>用户</b>: {user['Name']}\n🛒 <b>商品</b>: {target_item.get('name')}\n💰 <b>花费</b>: {cost} 茉莉币\n"
            if target_item.get("type") == "renew":
                msg += f"⏳ <b>结果</b>: 账号已自动续期至 {new_exp_str}"
            elif new_code:
                msg += f"🎟 <b>结果</b>: 已自动发放邀请码 <code>{new_code}</code>"
            
            bot.send_message("sys_notify", msg, platform="all")
            add_sys_notification("points", f"商城订单: {target_item.get('name')}", f"用户 {user['Name']} 兑换了该商品", "/points")
        except: pass

        # 🔥 给用户的差异化反馈提示
        if new_code:
            return {"status": "success", "message": f"兑换成功！注册码：{new_code}（30 天）", "code": new_code}
        return {"status": "success", "message": f"兑换成功！{target_item.get('name')}已生效。"}
        
    except Exception as e: return {"status": "error", "message": str(e)}

# ===== 数字身份 / 称号 / 勋章：新版个人中心与菜单 =====
_IDENT_CACHE = {}
_TIERS_REWARD = {"copper": 10, "silver": 20, "gold": 50, "diamond": 100}
_TITLE_DEFS = [
    ("req-master", "求片达人", "求片被入库 1 部解锁"),
    ("sign-full", "签到全勤", "连续签到 7 天解锁"),
    ("old-friend", "老花友", "入驻满 20 天解锁"),
    ("flower-king", "花王", "花期达到「花王」（成长值 800）"),
    ("watch-1000", "观影千部", "累计观影满 1000 部"),
    ("help-50", "热心推荐官", "为他人求片点「+1 想看」满 50 次"),
]


def _ensure_jasmine(c, uid):
    """分配茉莉号：按注册时间（users_meta.created_at）排序，不按绑定/首次打开先后。

    · 以前是谁先产生 users_meta 行（先绑定/先打开个人中心）谁就拿 1 号，
      后来先注册但晚绑定的老账号反而排在后面；现在每次都按注册时间重排，
      刚补进 users_meta 的老账号也会回到它应有的顺序。
    · 花茉莉币更换过的专属号（point_logs 有「更换茉莉号」记录）保持不动，
      自动编号跳过这些已占用的号码。
    """
    c.execute("SELECT user_id, jasmine_no, created_at FROM users_meta")
    rows = c.fetchall()

    def _f(r, key, idx):
        try:
            return r[key]
        except Exception:
            try:
                return r[idx]
            except Exception:
                return None

    custom = set()
    try:
        c.execute("SELECT DISTINCT user_id FROM point_logs WHERE action LIKE '更换茉莉号%'")
        custom = {r[0] for r in c.fetchall() if r and r[0]}
    except Exception:
        custom = set()

    reserved = set()
    items = []
    by_uid = {}
    for r in rows:
        u = str(_f(r, "user_id", 0) or "")
        if not u:
            continue
        jn = str(_f(r, "jasmine_no", 1) or "").strip()
        try:
            jnum = int(jn) if jn else None
        except Exception:
            jnum = None
        by_uid[u] = jnum
        if u in custom and jnum is not None:
            reserved.add(jnum)
            continue
        cr = str(_f(r, "created_at", 2) or "").strip()
        cr_key = cr[:19].replace("T", " ") if cr else "9999-12-31 23:59:59"
        items.append((cr_key, u, jnum))

    items.sort(key=lambda x: (x[0], x[1]))
    nxt = 1
    for _cr, u, old in items:
        while nxt in reserved:
            nxt += 1
        cur = nxt
        if old != cur:
            c.execute("UPDATE users_meta SET jasmine_no = ? WHERE user_id = ?", ("%06d" % cur, u))
        by_uid[u] = cur
        nxt += 1
    num = by_uid.get(uid)
    if num is None:
        num = next((x for x in range(1, len(reserved) + 2) if x not in reserved), 1)
    return "%06d" % num


def _is_pretty_no(v):
    if not v: return False
    if len(set(v)) == 1: return True
    asc = all(int(v[i]) == int(v[i-1]) + 1 for i in range(1, len(v)))
    desc = all(int(v[i]) == int(v[i-1]) - 1 for i in range(1, len(v)))
    if asc or desc: return True
    if len(v) >= 4 and len(v) % 2 == 0 and v[:2] * (len(v) // 2) == v: return True
    return False


def _watch_stats(uid, which=1):
    """观影时长 / 部数：按当前选中的 Emby 来源读该台的播放数据。"""
    try:
        from app.core.database import query_db, playback_source
        with playback_source(int(which or 1)):
            rows = query_db("SELECT SUM(PlayDuration) AS s, COUNT(DISTINCT ItemId) AS c FROM PlaybackActivity WHERE UserId = ?", (uid,))
        if rows:
            s = int(float(rows[0].get("s") or 0)); cnt = int(rows[0].get("c") or 0)
            return round(s / 3600.0, 1), cnt
    except Exception:
        pass
    return 0.0, 0


def _days_since(ts) -> int:
    """把日期字符串（YYYY-MM-DD[THH:MM:SS...]）换算成距今天数，解析失败返回 0。"""
    try:
        y, m, d = [int(x) for x in str(ts or "")[:10].split("-")]
        return max(0, int((time.time() - time.mktime((y, m, d, 0, 0, 0, 0, 0, 0))) // 86400))
    except Exception:
        return 0


def _identity_payload(uid, use_cache=True, which=1, raw_uid="", name=""):
    """数字身份数据（按当前来源的 Emby 原始用户 ID 各存一份，互不串台）。

    积分 / 勋章 / 称号 / 茉莉号 / 签到 / 成长读写当前来源那台的行（raw_uid）；
    观影时长、观影部数按当前选中来源（which）读对应那台的播放数据；
    入驻天数优先取当前来源 Emby 上该账号的创建时间。
    """
    which = 2 if int(which or 1) == 2 else 1
    canonical = str(uid)
    raw_uid = str(raw_uid or "").strip()
    # 个人数据按当前来源的 Emby 原始用户 ID 各存一份（通用号两台互不串数据）
    uid = raw_uid or canonical
    ckey = (uid, which, raw_uid)
    if use_cache:
        hit = _IDENT_CACHE.get(ckey)
        if hit and hit[0] + 180 > time.time():
            return hit[1]
    conn = sqlite3.connect(DB_PATH); conn.row_factory = sqlite3.Row; c = conn.cursor()
    c.execute("INSERT OR IGNORE INTO users_meta (user_id, points, req_quota) VALUES (?, 0, -1)", (uid,))
    if uid != canonical:
        # 新拆出的来源行沿用该账号的注册时间，茉莉号排序 / 入驻天数才有依据
        try:
            c.execute("UPDATE users_meta SET created_at = COALESCE(NULLIF(created_at, ''), "
                      "(SELECT created_at FROM users_meta WHERE user_id = ?)) WHERE user_id = ?",
                      (canonical, uid))
        except Exception:
            pass
    no = _ensure_jasmine(c, uid)
    c.execute("SELECT growth, worn_title_id, sign_streak, last_checkin_date, created_at, points FROM users_meta WHERE user_id = ?", (uid,))
    row = c.fetchone()
    growth = int((row["growth"] if row else 0) or 0)
    worn = (row["worn_title_id"] if row else "") or ""
    strek = int((row["sign_streak"] if row else 0) or 0)
    created = (row["created_at"] if row else "") or ""
    meta_days = _days_since(created)
    # 入驻天数：优先取当前选中那台 Emby 上该账号的创建时间（切换常规/追新后随来源变化），
    # 取不到再退回面板侧记录的时间
    src_days = None
    try:
        from app.core import member_scope as _ms
        su = _ms.source_user(which, raw_uid, name)
        src_created = str((su or {}).get("DateCreated") or "")
        if src_created:
            src_days = _days_since(src_created)
    except Exception:
        src_days = None
    join_days = src_days if src_days is not None else meta_days
    acct_days = meta_days if meta_days > 0 else join_days
    c.execute("SELECT COUNT(*) AS c FROM request_users WHERE user_id = ?", (uid,))
    r = c.fetchone(); requests_total = int((r["c"] if r else 0) or 0)
    c.execute("SELECT COUNT(DISTINCT r.tmdb_id) AS c FROM request_users r JOIN media_requests m ON r.tmdb_id = m.tmdb_id AND r.season = m.season WHERE r.user_id = ? AND m.status = 2", (uid,))
    r = c.fetchone(); done_cnt = int((r["c"] if r else 0) or 0)
    c.execute("SELECT COUNT(*) AS c FROM req_wants WHERE user_id = ?", (uid,))
    r = c.fetchone(); help_cnt = int((r["c"] if r else 0) or 0)
    c.execute("SELECT COUNT(*) AS c FROM user_medals WHERE user_id = ?", (uid,))
    r = c.fetchone(); got_medals = int((r["c"] if r else 0) or 0)
    c.execute("SELECT medal_id FROM user_medals WHERE user_id = ?", (uid,))
    got_ids = [x[0] for x in c.fetchall()]
    c.execute("SELECT 1 FROM point_logs WHERE user_id = ? AND action = '每日签到' AND date(created_at, 'localtime') = date('now', 'localtime')", (uid,))
    signed = bool(c.fetchone())
    coins = int((row["points"] if row and row["points"] is not None else 0) or 0)
    conn.commit(); conn.close()

    hours, count = _watch_stats(raw_uid or uid, which)
    unlocked = {
        "req-master": done_cnt >= 1,
        "sign-full": strek >= 7,
        "old-friend": acct_days >= 20,
        "flower-king": growth >= 800,
        "watch-1000": count >= 1000,
        "help-50": help_cnt >= 50,
    }
    if worn and not unlocked.get(worn):
        worn = ""
    titles = [{"id": i, "name": n, "cond": cd, "unlocked": bool(unlocked.get(i)),
               "worn": (i == worn)} for i, n, cd in _TITLE_DEFS]
    payload = {
        "coins": coins, "signed": signed,
        "jasmine_no": no, "join_seq": int(no), "join_days": join_days,
        "source": {"which": which, "label": ("追新" if which == 2 else "常规")},
        "growth": growth, "worn_title_id": worn, "sign_streak": strek,
        "stats": {"hours": hours, "count": count, "streak": strek,
                  "requests": requests_total, "help": help_cnt, "done": done_cnt},
        "titles": titles,
        "honor": {"first": (hours >= 50 or done_cnt >= 5), "request": False, "help": help_cnt >= 50},
        "got_medals": got_medals, "got_ids": got_ids,
    }
    try: _IDENT_CACHE[ckey] = (time.time(), payload)
    except Exception: pass
    return payload


def _identity_source(request, user):
    """当前会员选中的 Emby 来源（失败时按登录所在那台兜底）。"""
    which = 1
    raw_uid = ""
    try:
        from app.core import member_scope as _ms
        src = _ms.active(request)
        which = int(src.get("which") or 1)
        raw_uid = str(src.get("uid") or "")
    except Exception:
        which, raw_uid = 1, ""
    if which not in (1, 2):
        which = 1
    if not raw_uid:
        raw_uid = str((user or {}).get("EmbyRawId") or (user or {}).get("Id") or "")
    return which, raw_uid, str((user or {}).get("Name") or "")


@router.get("/api/user/points/identity")
def get_user_identity(request: Request):
    user = request.session.get("req_user")
    if not user: return {"status": "error", "message": "未登录"}
    try:
        which, raw_uid, uname = _identity_source(request, user)
        data_uid, canon, _w = _member_ctx(request, user)
        return {"status": "success", "data": _identity_payload(
            canon or str(user.get("Id")), which=which, raw_uid=raw_uid or data_uid, name=uname)}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.post("/api/user/points/jasmine/check")
async def check_jasmine_no(request: Request):
    user = request.session.get("req_user")
    if not user: return {"status": "error", "message": "未登录"}
    try:
        data = await request.json()
        v = str(data.get("no") or "").strip()
        uid, _canon, _which = _member_ctx(request, user)
        conn = sqlite3.connect(DB_PATH); c = conn.cursor()
        c.execute("INSERT OR IGNORE INTO users_meta (user_id, points, req_quota) VALUES (?, 0, -1)", (uid,))
        cur_no = _ensure_jasmine(c, uid)
        code, msg = "ok", "该号码可使用"
        if not v:
            code, msg = "empty", "输入 4–8 位数字，实时校验是否可用"
        elif (not v.isdigit()) or len(v) < 4 or len(v) > 8:
            code, msg = "format", "号码需为 4–8 位纯数字"
        elif v == cur_no:
            code, msg = "current", "这已经是你的当前号码"
        else:
            c.execute("SELECT 1 FROM users_meta WHERE jasmine_no = ? AND user_id != ?", (v, uid))
            if c.fetchone():
                code, msg = "taken", "该号码已被占用，换一个试试"
            elif _is_pretty_no(v):
                code, msg = "pretty", "这是靓号，需联系站长定价，不能直接更换"
        conn.commit(); conn.close()
        return {"status": "success", "code": code, "message": msg, "ok": code == "ok"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.post("/api/user/points/jasmine/change")
async def change_jasmine_no(request: Request):
    user = request.session.get("req_user")
    if not user: return {"status": "error", "message": "未登录"}
    try:
        data = await request.json()
        v = str(data.get("no") or "").strip()
        uid, _canon, _which = _member_ctx(request, user); uname = user.get("Name") or ""
        conn = sqlite3.connect(DB_PATH); c = conn.cursor()
        c.execute("INSERT OR IGNORE INTO users_meta (user_id, points, req_quota) VALUES (?, 0, -1)", (uid,))
        cur_no = _ensure_jasmine(c, uid)
        if (not v) or (not v.isdigit()) or len(v) < 4 or len(v) > 8:
            conn.close(); return {"status": "error", "message": "号码需为 4–8 位纯数字"}
        if v == cur_no:
            conn.close(); return {"status": "error", "message": "这已经是你的当前号码"}
        c.execute("SELECT 1 FROM users_meta WHERE jasmine_no = ? AND user_id != ?", (v, uid))
        if c.fetchone():
            conn.close(); return {"status": "error", "message": "该号码已被占用，换一个试试"}
        if _is_pretty_no(v):
            conn.close(); return {"status": "error", "message": "这是靓号，需联系站长定价，不能直接更换"}
        c.execute("SELECT points FROM users_meta WHERE user_id = ?", (uid,))
        pr = c.fetchone(); points = int(pr[0] or 0) if pr else 0
        cost = 20
        if points < cost:
            conn.close(); return {"status": "error", "message": f"当前余额 {points} 茉莉币，不足 {cost}，签到可得茉莉币"}
        new_bal = points - cost
        c.execute("UPDATE users_meta SET jasmine_no = ?, points = ? WHERE user_id = ?", (v, new_bal, uid))
        c.execute("INSERT INTO point_logs (user_id, username, action, amount, balance) VALUES (?, ?, ?, ?, ?)",
                  (uid, uname, "更换茉莉号: " + v, -cost, new_bal))
        conn.commit(); conn.close()
        try: _IDENT_CACHE.clear()
        except Exception: pass
        return {"status": "success", "jasmine_no": v, "balance": new_bal, "cost": cost,
                "message": "茉莉号已更换为 " + v + "，消耗 20 茉莉币"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.post("/api/user/points/title/wear")
async def wear_title(request: Request):
    user = request.session.get("req_user")
    if not user: return {"status": "error", "message": "未登录"}
    try:
        data = await request.json()
        tid = str(data.get("title_id") or "").strip()
        data_uid, canon, _w = _member_ctx(request, user)
        which, raw_uid, uname = _identity_source(request, user)
        uid = raw_uid or data_uid or canon
        ident = _identity_payload(canon or uid, use_cache=False, which=which, raw_uid=uid, name=uname)
        conn = sqlite3.connect(DB_PATH); c = conn.cursor()
        c.execute("INSERT OR IGNORE INTO users_meta (user_id, points, req_quota) VALUES (?, 0, -1)", (uid,))
        if tid:
            found = [t for t in ident["titles"] if t["id"] == tid and t["unlocked"]]
            if not found:
                return {"status": "error", "message": "称号尚未解锁，不能佩戴"}
        c.execute("UPDATE users_meta SET worn_title_id = ? WHERE user_id = ?", (tid, uid))
        conn.commit(); conn.close()
        try: _IDENT_CACHE.clear()
        except Exception: pass
        name = next((t["name"] for t in ident["titles"] if t["id"] == tid), "") if tid else ""
        return {"status": "success", "worn_title_id": tid, "name": name,
                "message": ("已佩戴称号「" + name + "」") if tid else "已卸下称号"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.post("/api/user/points/medal/claim")
async def claim_medal_reward(request: Request):
    user = request.session.get("req_user")
    if not user: return {"status": "error", "message": "未登录"}
    try:
        data = await request.json()
        mid = str(data.get("medal_id") or "").strip()
        tier = str(data.get("tier") or "").strip()
        if not mid: return {"status": "error", "message": "缺少勋章 id"}
        uid, _canon, _which = _member_ctx(request, user); uname = user.get("Name") or ""
        conn = sqlite3.connect(DB_PATH); c = conn.cursor()
        c.execute("INSERT OR IGNORE INTO users_meta (user_id, points, req_quota) VALUES (?, 0, -1)", (uid,))
        c.execute("SELECT 1 FROM user_medals WHERE user_id = ? AND medal_id = ?", (uid, mid))
        if c.fetchone():
            conn.close()
            c2 = sqlite3.connect(DB_PATH); cur2 = c2.cursor()
            cur2.execute("SELECT points FROM users_meta WHERE user_id = ?", (uid,))
            r2 = cur2.fetchone(); c2.close()
            return {"status": "success", "already": True, "reward": 0,
                    "balance": int(r2[0] or 0) if r2 else 0}
        reward = _TIERS_REWARD.get(tier, 0)
        c.execute("SELECT points FROM users_meta WHERE user_id = ?", (uid,))
        pr = c.fetchone(); points = int(pr[0] or 0) if pr else 0
        new_bal = points + reward
        c.execute("INSERT OR IGNORE INTO user_medals (user_id, medal_id) VALUES (?, ?)", (uid, mid))
        if reward > 0:
            c.execute("UPDATE users_meta SET points = ? WHERE user_id = ?", (new_bal, uid))
            c.execute("INSERT INTO point_logs (user_id, username, action, amount, balance) VALUES (?, ?, ?, ?, ?)",
                      (uid, uname, "勋章解锁奖励: " + mid, reward, new_bal))
        conn.commit(); conn.close()
        try: _IDENT_CACHE.clear()
        except Exception: pass
        return {"status": "success", "already": False, "reward": reward, "balance": new_bal}
    except Exception as e:
        return {"status": "error", "message": str(e)}


NOTIFY_PREF_COLS = (
    ("req_tg", "notify_req_tg"),
    ("req_inapp", "notify_req_inapp"),
    ("watch", "notify_watch"),
)


@router.get("/api/user/notify_prefs")
def get_user_notify_prefs(request: Request):
    """读通知设置：求片 TG 提醒 / 站内铃铛提醒 / 追剧更新提醒。"""
    user = request.session.get("req_user")
    if not user: return {"status": "error", "message": "未登录"}
    try:
        uid, _canon, _which = _member_ctx(request, user)
        if not uid: return {"status": "error", "message": "未登录"}
        prefs = get_notify_prefs(uid)
        tg_bound = False
        try:
            from app.services.bot_user import chat_of_user
            tg_bound = bool(chat_of_user(uid))
        except Exception:
            pass
        prefs["tg_bound"] = tg_bound
        return {"status": "success", "data": prefs}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.post("/api/user/notify_prefs")
async def save_user_notify_prefs(request: Request):
    """保存通知设置（只改传了的开关，未传的保持原值）。"""
    user = request.session.get("req_user")
    if not user: return {"status": "error", "message": "未登录"}
    try:
        uid, _canon, _which = _member_ctx(request, user)
        if not uid: return {"status": "error", "message": "未登录"}
        data = await request.json()
        cur = get_notify_prefs(uid)
        try:
            keys = data.keys()
        except Exception:
            keys = []
        for key, _col in NOTIFY_PREF_COLS:
            if key in keys:
                cur[key] = bool(data.get(key))
        conn = sqlite3.connect(DB_PATH); c = conn.cursor()
        c.execute("INSERT OR IGNORE INTO users_meta (user_id, points, req_quota) VALUES (?, 0, -1)", (uid,))
        c.execute(
            "UPDATE users_meta SET notify_req_tg = ?, notify_req_inapp = ?, notify_watch = ? WHERE user_id = ?",
            (1 if cur["req_tg"] else 0, 1 if cur["req_inapp"] else 0, 1 if cur["watch"] else 0, uid))
        conn.commit(); conn.close()
        return {"status": "success",
                "data": {"req_tg": cur["req_tg"], "req_inapp": cur["req_inapp"], "watch": cur["watch"]},
                "message": "通知设置已保存"}
    except Exception as e:
        return {"status": "error", "message": str(e)}
