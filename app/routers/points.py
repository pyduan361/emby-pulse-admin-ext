import sqlite3
import datetime
import time
import random
import json
import os
import requests
import logging
from fastapi import APIRouter, Request
from pydantic import BaseModel
from typing import List, Optional
from app.core.config import cfg, templates
from app.core.database import DB_PATH, query_db, add_sys_notification, get_notify_prefs, init_db
from app.core import personal as _personal
from app.core.media_adapter import media_api
from app.services.bot_service import bot
from app.routers.views import get_common_vars

router = APIRouter()
logger = logging.getLogger("uvicorn")
APP_VERSION = os.environ.get("APP_VERSION", "1.2.0.Dev")

def ensure_points_schema():
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        c = conn.cursor()
        c.execute("PRAGMA table_info(users_meta)")
        cols = [col[1] for col in c.fetchall()]
        if not cols:
            # 首次启动时 main.py 还没跑到 init_db()（points 路由先被 import），
            # users_meta 尚不存在：先建全量基础表，再回来补茉莉币相关列。
            conn.close()
            init_db()
            conn = sqlite3.connect(DB_PATH, timeout=15)
            c = conn.cursor()
            c.execute("PRAGMA table_info(users_meta)")
            cols = [col[1] for col in c.fetchall()]
        if 'points' not in cols: c.execute("ALTER TABLE users_meta ADD COLUMN points INTEGER DEFAULT 0")
        # 茉莉号是否花币换过个性号（按来源独立保存；旧数据一次性从流水回填）
        _added_jc = False
        if 'jasmine_custom' not in cols:
            try:
                c.execute("ALTER TABLE users_meta ADD COLUMN jasmine_custom INTEGER DEFAULT 0")
                _added_jc = True
            except Exception:
                pass
        if _added_jc:
            try:
                c.execute("UPDATE users_meta SET jasmine_custom = 1 WHERE COALESCE(jasmine_custom, 0) = 0 "
                          "AND user_id IN (SELECT DISTINCT user_id FROM point_logs WHERE action LIKE '更换茉莉号%')")
            except Exception:
                pass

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


def _canon_with_cursor(c, uid, fallback=""):
    """用当前 sqlite cursor 查规范主键（共享数据键）；失败退回 fallback/uid。"""
    uid = str(uid or "").strip()
    if not uid:
        return str(fallback or "")
    try:
        r = c.execute(
            "SELECT primary_id, emby1_id, emby2_id FROM emby_user_links "
            "WHERE primary_id = ? OR emby1_id = ? OR emby2_id = ? LIMIT 1",
            (uid, uid, uid)).fetchone()
        if r:
            return str(r[0] or r[1] or r[2] or uid)
    except Exception:
        pass
    return str(fallback or uid)


def _ensure_shared_row(c, canon):
    c.execute("INSERT OR IGNORE INTO users_meta (user_id, points, req_quota) VALUES (?, 0, -1)", (canon,))


def _update_shared(c, canon, **fields):
    """写账号级共享字段（币 / 到期 / 额度 / 签到成长等）：canonical + 同账号另一台行保持一致。"""
    try:
        _personal.update_shared(canon, fields, canonical=canon, cur=c)
    except Exception:
        keys = list(fields.keys())
        sets = ", ".join("%s = ?" % k for k in keys)
        c.execute("UPDATE users_meta SET %s WHERE user_id = ?" % sets,
                  tuple(fields[k] for k in keys) + (canon,))


def _policy_unban_account(c, canon):
    """续期/解封类操作：把该账号所在各台 Emby 上因到期被停用的状态一起解除。

    必须「读最新全量 Policy → 只改 IsDisabled → 整份回写」：Emby 的
    POST /Users/{id}/Policy 是覆盖式写入，旧实现只 POST {"IsDisabled": False}，
    会把下载/播放/设备白名单等其余权限全部清空 —— 用户看到的现象就是
    「管理员刚改完权限，续期后又自动变回去了」。
    """
    pairs = []
    try:
        r = c.execute("SELECT emby1_id, emby2_id FROM emby_user_links "
                      "WHERE primary_id = ? OR emby1_id = ? OR emby2_id = ? LIMIT 1",
                      (canon, canon, canon)).fetchone()
        if r:
            if r[0]:
                pairs.append((1, str(r[0])))
            if r[1]:
                pairs.append((2, str(r[1])))
    except Exception:
        pairs = []
    if not pairs:
        pairs = [(1, canon)]
    from app.core import policy_io as _pio
    for _w, _uid in pairs:
        try:
            ok, err, _p = _pio.set_disabled(_w, _uid, False, timeout=5)
            if not ok:
                logger.warning(f"[续期] 解停失败 which={_w} uid={_uid}: {err}")
        except Exception as e:
            logger.warning(f"[续期] 解停异常 which={_w} uid={_uid}: {e}")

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
    conn = sqlite3.connect(DB_PATH, timeout=15)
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
        # 茉莉币按账号共享：同一账号两台显示同一余额（取规范主键行的值）
        results = []
        for u in emby_users:
            _canon = _personal.canonical_of(u.get('Id'), q=query_db) or u['Id']
            results.append({"id": u['Id'], "name": u['Name'],
                            "points": points_map.get(_canon, points_map.get(u['Id'], 0)),
                            "last_active": u.get("LastActivityDate", "从未活跃")})
        results.sort(key=lambda x: x['points'], reverse=True)
        return {"status": "success", "data": results}
    except Exception as e: return {"status": "error", "message": str(e)}

@router.post("/api/points/batch_update")
def batch_update_points(data: BatchPointsModel, request: Request):
    if not request.session.get("user"): return {"status": "error"}
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15); c = conn.cursor()
        users = media_api.get("/Users", timeout=5).json()
        name_map = {u['Id']: u['Name'] for u in users}
        count = 0
        for uid in data.user_ids:
            canon = _canon_with_cursor(c, uid)
            _ensure_shared_row(c, canon)
            c.execute("SELECT points FROM users_meta WHERE user_id = ?", (canon,))
            row = c.fetchone()
            new_pts = max(0, (row[0] or 0) + data.amount) if row else max(0, data.amount)
            _update_shared(c, canon, points=new_pts)
            c.execute("INSERT INTO point_logs (user_id, username, action, amount, balance) VALUES (?, ?, ?, ?, ?)", (canon, name_map.get(uid, "未知用户"), f"管理员操作: {data.reason}", data.amount, new_pts))
            count += 1
        conn.commit(); conn.close()
        return {"status": "success", "message": f"成功修改了 {count} 名用户的资产"}
    except Exception as e: return {"status": "error", "message": str(e)}

@router.get("/api/points/logs")
def get_point_logs(request: Request, user_id: str = None):
    if not request.session.get("user"): return {"status": "error"}
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15); c = conn.cursor()
        if user_id:
            _lg_uid = _canon_with_cursor(c, user_id)
            c.execute("SELECT * FROM point_logs WHERE user_id = ? ORDER BY created_at DESC LIMIT 100", (_lg_uid,))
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
        uid, canon, _which = _member_ctx(request, user)
        shared_uid = canon or uid
        conn = sqlite3.connect(DB_PATH, timeout=15); c = conn.cursor()
        _ensure_shared_row(c, shared_uid)
        row = c.execute("SELECT points FROM users_meta WHERE user_id = ?", (shared_uid,)).fetchone()
        points = row[0] if row else 0
        has_checked_in = bool(c.execute("SELECT 1 FROM point_logs WHERE user_id = ? AND action = '每日签到' AND date(created_at, 'localtime') = date('now', 'localtime')", (shared_uid,)).fetchone())
        config = {r[0]: r[1] for r in c.execute("SELECT key, value FROM point_config").fetchall()}
        try: store_items = json.loads(config.get('store_items', '[]'))
        except: store_items = []
        config['store_items'] = store_items
        # 求片额度：-1 = 不限（求片信息通用，挂在账号共享行）
        try:
            qrow = c.execute("SELECT req_quota FROM users_meta WHERE user_id = ?", (shared_uid,)).fetchone()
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
        uid, canon, _which = _member_ctx(request, user)
        shared_uid = canon or uid
        conn = sqlite3.connect(DB_PATH, timeout=15); c = conn.cursor()
        c.execute("SELECT action, amount, balance, created_at FROM point_logs WHERE user_id = ? ORDER BY created_at DESC LIMIT 50", (shared_uid,))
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
        uid, canon, _which = _member_ctx(request, user)
        # 茉莉币 / 签到状态按账号共享（两台一致，不叠加；签到每天仅一次）
        shared_uid = canon or uid
        conn = sqlite3.connect(DB_PATH, timeout=15); c = conn.cursor()
        if c.execute("SELECT 1 FROM point_logs WHERE user_id = ? AND action = '每日签到' AND date(created_at, 'localtime') = date('now', 'localtime')", (shared_uid,)).fetchone():
            conn.close(); return {"status": "error", "message": "今天已经签到过了，明天再来吧！"}
        config = {r[0]: int(r[1]) for r in c.execute("SELECT key, value FROM point_config WHERE key IN ('checkin_min', 'checkin_max')").fetchall()}
        reward = random.randint(config.get('checkin_min', 10), config.get('checkin_max', 30))
        _ensure_shared_row(c, shared_uid)
        row = c.execute("SELECT points, sign_streak, last_checkin_date, growth FROM users_meta WHERE user_id = ?", (shared_uid,)).fetchone()
        new_points = int((row[0] if row else 0) or 0) + reward
        today = datetime.datetime.now().strftime("%Y-%m-%d")
        yday = (datetime.datetime.now() - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
        last_d = str(row[2] or "") if row else ''
        strek = (int(row[1] or 0) + 1) if (row and last_d[:10] == yday) else 1
        growth = (int(row[3] or 0) + 5) if row else 5
        _update_shared(c, shared_uid, points=new_points, sign_streak=strek,
                       last_checkin_date=today, growth=growth)
        c.execute("INSERT INTO point_logs (user_id, username, action, amount, balance) VALUES (?, ?, ?, ?, ?)", (shared_uid, user['Name'], "每日签到", reward, new_points))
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
        # 余额 / 到期时间 / 续期均为账号共享（两台一致）
        shared_uid = _canon or uid
        conn = sqlite3.connect(DB_PATH, timeout=15); c = conn.cursor()
        config = {r[0]: r[1] for r in c.execute("SELECT key, value FROM point_config").fetchall()}
        try: store_items = json.loads(config.get('store_items', '[]'))
        except: store_items = []
        
        target_item = next((x for x in store_items if x.get("id") == data.item_id), None)
        if not target_item: conn.close(); return {"status": "error", "message": "商品不存在或已下架"}

        cost = int(target_item.get('cost', 0))
        _ensure_shared_row(c, shared_uid)
        row = c.execute("SELECT points FROM users_meta WHERE user_id = ?", (shared_uid,)).fetchone()
        current_points = row[0] if row else 0

        if current_points < cost: conn.close(); return {"status": "error", "message": f"余额不足！需要 {cost} 茉莉币。"}

        # 到期日账号共享：两台显示同一到期时间
        exp_row = c.execute("SELECT expire_date FROM users_meta WHERE user_id = ?", (shared_uid,)).fetchone()
        current_exp = exp_row[0] if exp_row else None
        
        if target_item.get("type") == "renew":
            if not current_exp or current_exp == "" or "2099" in current_exp or "3000" in current_exp or "永久" in current_exp:
                conn.close(); return {"status": "error", "message": "您的账号当前为【永久有效】，无需兑换续期！"}

        new_points = current_points - cost
        _update_shared(c, shared_uid, points=new_points)

        new_exp_str = ""
        new_code = ""
        if target_item.get("type") == "renew":
            days = int(target_item.get("val", 30))
            today = datetime.date.today()
            try:
                exp_date = datetime.datetime.strptime(str(current_exp)[:10], "%Y-%m-%d").date()
                if exp_date < today: exp_date = today
            except: exp_date = today

            new_exp_date = exp_date + datetime.timedelta(days=days)
            new_exp_str = new_exp_date.strftime("%Y-%m-%d")
            # 共享到期：写 canonical 并同步另一台行
            _update_shared(c, shared_uid, expire_date=new_exp_str)
            action_desc = f"商城兑换: {target_item.get('name')} (至 {new_exp_str})"
            # 解停该账号所在一台或两台 Emby
            _policy_unban_account(c, shared_uid)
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

        c.execute("INSERT INTO point_logs (user_id, username, action, amount, balance) VALUES (?, ?, ?, ?, ?)", (shared_uid, user['Name'], action_desc, -cost, new_points))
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


def _jasmine_links(c):
    """从 emby_user_links 得到 {user_id: 来源分组('1' 常规/'2' 追新)} 与同账号另一台 user_id。"""
    src_of, mate_of = {}, {}
    try:
        rows = c.execute("SELECT primary_id, emby1_id, emby2_id FROM emby_user_links").fetchall()
    except Exception:
        rows = []
    for r in rows or []:
        try:
            p = str(r[0] or "").strip()
            a = str(r[1] or "").strip()
            b = str(r[2] or "").strip()
        except Exception:
            continue
        if a:
            src_of[a] = "1"
            if b:
                mate_of[a] = b
        if b:
            src_of[b] = "2"
            if a:
                mate_of[b] = a
        if p and p not in src_of:
            src_of[p] = "2" if (p == b and p != a) else "1"
    return src_of, mate_of


def _jasmine_peer_ids(c, uid):
    """同来源（同台 Emby）的全部用户 id：号码占用只在本台内比较。"""
    src_of, _mate = _jasmine_links(c)
    grp = src_of.get(str(uid or ""), "1")
    peers = {u for u, g in src_of.items() if g == grp}
    return peers | {str(uid)}


def _ensure_jasmine(c, uid):
    """分配茉莉号：按各台 Emby 的真实注册时间（DateCreated）排序编号。

    · 不按谁先产生 users_meta 行（先绑定 / 先打开个人中心）排；
    · 常规、追新各自一套从 000001 起的连续编号（茉莉号按来源独立）；
    · 某台 DateCreated 若被重建 / 导入写成全员同一个占位时间（例如
      2026-01-01T00:00:00Z），不参与排序，改用同账号另一台的真实注册时间；
    · 花茉莉币更换过的专属号（jasmine_custom / 历史换号流水）保持不动，
      本台的自动编号跳过这些已占用的号码。
    """
    try:
        c.execute("SELECT user_id, jasmine_no, created_at, jasmine_custom FROM users_meta")
    except Exception:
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

    # 兼容旧数据：历史「更换茉莉号」流水记在账号主键上；新逻辑用每行 jasmine_custom 标记
    custom_log = set()
    try:
        c.execute("SELECT DISTINCT user_id FROM point_logs WHERE action LIKE '更换茉莉号%'")
        custom_log = {r[0] for r in c.fetchall() if r and r[0]}
    except Exception:
        custom_log = set()

    src_of, mate_of = _jasmine_links(c)
    try:
        born_maps = {"1": _personal.born_map(1), "2": _personal.born_map(2)}
        ph_sets = {"1": _personal.placeholder_born_stamps(1),
                   "2": _personal.placeholder_born_stamps(2)}
    except Exception:
        born_maps, ph_sets = {"1": {}, "2": {}}, {"1": set(), "2": set()}

    def _nk(v):
        return str(v or "").strip()[:19].replace("T", " ")

    raw_cr = {}
    for r in rows:
        u = str(_f(r, "user_id", 0) or "")
        if u:
            raw_cr[u] = str(_f(r, "created_at", 2) or "").strip()

    # 同一台里被大批账号共用的 created_at 也按占位处理（接口拿不到真实时间时的兜底）
    row_ph = {}
    groups_u = {}
    for u in raw_cr:
        groups_u.setdefault(src_of.get(u, "1"), []).append(u)
    for grp, us in groups_u.items():
        from collections import Counter as _C
        cnt = _C(_nk(raw_cr.get(x)) for x in us if _nk(raw_cr.get(x)))
        row_ph[grp] = {k for k, n in cnt.items() if n >= 20 and n >= len(us) * 0.2}

    def _born_key(u, grp):
        """该行参与排序的注册时间：本台真实时间 → 同账号另一台真实时间 → 本行记录。"""
        for grp_try, uid_try in ((grp, u),):
            b = born_maps.get(grp_try, {}).get(uid_try, "")
            if b:
                return _nk(b)
        mate = mate_of.get(u)
        if mate:
            mg = src_of.get(mate, "1")
            b = born_maps.get(mg, {}).get(mate, "")
            if b:
                return _nk(b)
            cr = raw_cr.get(mate, "")
            ncr = _nk(cr)
            if ncr and ncr not in row_ph.get(mg, set()) and ncr not in ph_sets.get(mg, set()):
                return ncr
        ncr = _nk(raw_cr.get(u, ""))
        if ncr and ncr not in row_ph.get(grp, set()) and ncr not in ph_sets.get(grp, set()):
            return ncr
        return ""

    reserved = {}   # grp -> set(自定义号)
    groups = {}     # grp -> [(u, key, old)]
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
        grp = src_of.get(u, "1")
        is_custom = bool(_f(r, "jasmine_custom", 3)) or (u in custom_log)
        if is_custom and jnum is not None:
            reserved.setdefault(grp, set()).add(jnum)
            continue
        groups.setdefault(grp, []).append((u, _born_key(u, grp), jnum))

    for grp, items in groups.items():
        items.sort(key=lambda x: (x[1] or "9999-12-31 23:59:59", x[0]))
        rsv = reserved.setdefault(grp, set())
        nxt = 1
        for u, _key, old in items:
            while nxt in rsv:
                nxt += 1
            cur = nxt
            if old != cur:
                c.execute("UPDATE users_meta SET jasmine_no = ? WHERE user_id = ?", ("%06d" % cur, u))
            by_uid[u] = cur
            nxt += 1

    num = by_uid.get(str(uid or ""))
    if num is None:
        grp = src_of.get(str(uid or ""), "1")
        rsv = reserved.get(grp, set())
        num = next((x for x in range(1, len(rsv) + 2) if x not in rsv), 1)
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
    """数字身份数据。

    · 账号共享（canonical）：茉莉币、签到状态、成长/连胜、求片统计；
    · 按来源独立（raw_uid 行）：创建时间（该台 Emby 的 DateCreated）、茉莉号、佩戴称号、勋章；
    · 观影时长 / 部数按当前选中来源（which）读对应那台的播放数据。
    """
    which = 2 if int(which or 1) == 2 else 1
    canonical = str(uid or "")
    raw_uid = str(raw_uid or "").strip()
    # 按来源独立的行用当前来源那个 Emby 原始用户 ID
    uid = raw_uid or canonical
    ckey = (uid, which, raw_uid)
    if use_cache:
        hit = _IDENT_CACHE.get(ckey)
        if hit and hit[0] + 180 > time.time():
            return hit[1]
    conn = sqlite3.connect(DB_PATH, timeout=15); conn.row_factory = sqlite3.Row; c = conn.cursor()
    _ensure_shared_row(c, canonical)
    try:
        _personal.ensure_row(uid, canonical=canonical, cur=c, name=name, which=which)
    except Exception:
        pass
    # 创建时间取该台 Emby 真实建号时间（历史沿用别台的会被校正）；
    # 该台 DateCreated 是重建/导入占位时间时，沿用同账号另一台的真实注册时间
    try:
        _born = _personal.real_born_for(uid, which=which, name=name, cur=c)
        if _born:
            c.execute("UPDATE users_meta SET created_at = ? WHERE user_id = ?", (_born, uid))
        else:
            c.execute("SELECT created_at FROM users_meta WHERE user_id = ?", (uid,))
            _r0 = c.fetchone()
            _cr0 = str((_r0[0] if _r0 else "") or "")
            if _cr0 and _personal.born_is_placeholder(which, _cr0):
                c.execute("UPDATE users_meta SET created_at = '' WHERE user_id = ?", (uid,))
    except Exception:
        pass
    no = _ensure_jasmine(c, uid)
    c.execute("SELECT worn_title_id, created_at FROM users_meta WHERE user_id = ?", (uid,))
    row = c.fetchone()
    worn = (row["worn_title_id"] if row else "") or ""
    created = (row["created_at"] if row else "") or ""
    # 共享字段读 canonical 行
    c.execute("SELECT points, growth, sign_streak FROM users_meta WHERE user_id = ?", (canonical,))
    srow = c.fetchone()
    points = int((srow["points"] if srow else 0) or 0)
    growth = int((srow["growth"] if srow else 0) or 0)
    strek = int((srow["sign_streak"] if srow else 0) or 0)
    meta_days = _days_since(created)
    # 入驻天数按当前来源那台的创建时间（各台独立）
    src_days = None
    try:
        from app.core import member_scope as _ms
        su = _ms.source_user(which, raw_uid, name)
        src_created = str((su or {}).get("DateCreated") or "")
        if src_created:
            _sb = _personal.born_str({"DateCreated": src_created})
            if not _personal.born_is_placeholder(which, _sb):
                src_days = _days_since(src_created)
    except Exception:
        src_days = None
    join_days = meta_days if meta_days > 0 else (src_days if src_days is not None else 0)
    acct_days = join_days
    # 求片相关账号通用：统计计入 canonical 以及同账号两台旧记录
    try:
        acct_ids = _personal.link_member_uids(canonical, cur=c) or [canonical]
    except Exception:
        acct_ids = [canonical]
    marks = ",".join("?" for _ in acct_ids)
    c.execute("SELECT COUNT(*) AS c FROM request_users WHERE user_id IN (%s)" % marks, tuple(acct_ids))
    r = c.fetchone(); requests_total = int((r["c"] if r else 0) or 0)
    c.execute("SELECT COUNT(DISTINCT r.tmdb_id) AS c FROM request_users r JOIN media_requests m ON r.tmdb_id = m.tmdb_id AND r.season = m.season WHERE r.user_id IN (%s) AND m.status = 2" % marks, tuple(acct_ids))
    r = c.fetchone(); done_cnt = int((r["c"] if r else 0) or 0)
    c.execute("SELECT COUNT(*) AS c FROM req_wants WHERE user_id IN (%s)" % marks, tuple(acct_ids))
    r = c.fetchone(); help_cnt = int((r["c"] if r else 0) or 0)
    # 勋章按来源独立
    c.execute("SELECT COUNT(*) AS c FROM user_medals WHERE user_id = ?", (uid,))
    r = c.fetchone(); got_medals = int((r["c"] if r else 0) or 0)
    c.execute("SELECT medal_id FROM user_medals WHERE user_id = ?", (uid,))
    got_ids = [x[0] for x in c.fetchall()]
    # 签到状态账号共享（每天只能签一次）
    c.execute("SELECT 1 FROM point_logs WHERE user_id = ? AND action = '每日签到' AND date(created_at, 'localtime') = date('now', 'localtime')", (canonical,))
    signed = bool(c.fetchone())
    coins = points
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
        conn = sqlite3.connect(DB_PATH, timeout=15); c = conn.cursor()
        _personal.ensure_row(uid, canonical=_canon or uid, cur=c,
                             name=str(user.get("Name") or ""), which=_which)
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
            # 茉莉号按来源独立：每台一套编号，占用查重只在本台内比较
            _peers = _jasmine_peer_ids(c, uid)
            _pq = ",".join("?" for _ in _peers)
            c.execute("SELECT 1 FROM users_meta WHERE jasmine_no = ? AND user_id != ? AND user_id IN (%s)" % _pq,
                      (v, uid, *sorted(_peers)))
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
        shared_uid = _canon or uid  # 扣币 / 流水账号共享（两台一致）
        conn = sqlite3.connect(DB_PATH, timeout=15); c = conn.cursor()
        _ensure_shared_row(c, shared_uid)
        _personal.ensure_row(uid, canonical=shared_uid, cur=c, name=uname, which=_which)
        c.execute("INSERT OR IGNORE INTO users_meta (user_id, points, req_quota) VALUES (?, 0, -1)", (uid,))
        cur_no = _ensure_jasmine(c, uid)
        if (not v) or (not v.isdigit()) or len(v) < 4 or len(v) > 8:
            conn.close(); return {"status": "error", "message": "号码需为 4–8 位纯数字"}
        if v == cur_no:
            conn.close(); return {"status": "error", "message": "这已经是你的当前号码"}
        _peers = _jasmine_peer_ids(c, uid)
        _pq = ",".join("?" for _ in _peers)
        c.execute("SELECT 1 FROM users_meta WHERE jasmine_no = ? AND user_id != ? AND user_id IN (%s)" % _pq,
                  (v, uid, *sorted(_peers)))
        if c.fetchone():
            conn.close(); return {"status": "error", "message": "该号码已被占用，换一个试试"}
        if _is_pretty_no(v):
            conn.close(); return {"status": "error", "message": "这是靓号，需联系站长定价，不能直接更换"}
        c.execute("SELECT points FROM users_meta WHERE user_id = ?", (shared_uid,))
        pr = c.fetchone(); points = int(pr[0] or 0) if pr else 0
        cost = 20
        if points < cost:
            conn.close(); return {"status": "error", "message": f"当前余额 {points} 茉莉币，不足 {cost}，签到可得茉莉币"}
        new_bal = points - cost
        # 币共享（canonical 同步另一台），号码/个性号标记按来源独立写当前台行
        _update_shared(c, shared_uid, points=new_bal)
        c.execute("UPDATE users_meta SET jasmine_no = ?, jasmine_custom = 1 WHERE user_id = ?", (v, uid))
        c.execute("INSERT INTO point_logs (user_id, username, action, amount, balance) VALUES (?, ?, ?, ?, ?)",
                  (shared_uid, uname, "更换茉莉号: " + v, -cost, new_bal))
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
        shared_uid = canon or data_uid or uid
        ident = _identity_payload(shared_uid, use_cache=False, which=which, raw_uid=uid, name=uname)
        conn = sqlite3.connect(DB_PATH, timeout=15); c = conn.cursor()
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
        shared_uid = _canon or uid  # 勋章按来源独立（uid），奖励币账号共享（shared_uid）
        conn = sqlite3.connect(DB_PATH, timeout=15); c = conn.cursor()
        _ensure_shared_row(c, shared_uid)
        _personal.ensure_row(uid, canonical=shared_uid, cur=c, name=uname, which=_which)
        c.execute("INSERT OR IGNORE INTO users_meta (user_id, points, req_quota) VALUES (?, 0, -1)", (uid,))
        c.execute("SELECT 1 FROM user_medals WHERE user_id = ? AND medal_id = ?", (uid, mid))
        if c.fetchone():
            conn.close()
            c2 = sqlite3.connect(DB_PATH, timeout=15); cur2 = c2.cursor()
            cur2.execute("SELECT points FROM users_meta WHERE user_id = ?", (shared_uid,))
            r2 = cur2.fetchone(); c2.close()
            return {"status": "success", "already": True, "reward": 0,
                    "balance": int(r2[0] or 0) if r2 else 0}
        reward = _TIERS_REWARD.get(tier, 0)
        c.execute("SELECT points FROM users_meta WHERE user_id = ?", (shared_uid,))
        pr = c.fetchone(); points = int(pr[0] or 0) if pr else 0
        new_bal = points + reward
        c.execute("INSERT OR IGNORE INTO user_medals (user_id, medal_id) VALUES (?, ?)", (uid, mid))
        if reward > 0:
            _update_shared(c, shared_uid, points=new_bal)
            c.execute("INSERT INTO point_logs (user_id, username, action, amount, balance) VALUES (?, ?, ?, ?, ?)",
                      (shared_uid, uname, "勋章解锁奖励: " + mid, reward, new_bal))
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
        conn = sqlite3.connect(DB_PATH, timeout=15); c = conn.cursor()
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
