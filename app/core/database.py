import sqlite3
import threading
import os
import time
import requests
import json
import logging
import datetime  # 🔥 新增导入 datetime 模块
import contextvars
from contextlib import contextmanager
from app.core.config import cfg, DB_PATH

logger = logging.getLogger("uvicorn")

# 进程内 SQLite 写操作串行锁：面板、Bot、入库通知、webhook 线程并发写同一份库时，
# 全部走这把锁排队，避免各自拿着连接互等 busy_timeout 报 "database is locked"。
DB_WRITE_LOCK = threading.RLock()

# 当前请求要读哪一台 Emby 的播放统计（1 = 常规，2 = 追新）。
# 播放数据走 user_usage_stats 插件时，host/token 必须跟着仪表盘的「来源」切换，
# 否则不管选哪台都只会拿到常规的数据。
_PLAYBACK_WHICH = contextvars.ContextVar("playback_which", default=1)


def playback_which_default():
    try:
        return 2 if int(_PLAYBACK_WHICH.get() or 1) == 2 else 1
    except Exception:
        return 1


@contextmanager
def playback_source(which):
    """在 with 块内把 query_db 的播放统计来源切到指定那台 Emby。"""
    try:
        w = 2 if int(which or 1) == 2 else 1
    except Exception:
        w = 1
    tok = _PLAYBACK_WHICH.set(w)
    try:
        yield w
    finally:
        _PLAYBACK_WHICH.reset(tok)


def init_db():
    db_dir = os.path.dirname(DB_PATH)
    if not os.path.exists(db_dir):
        try: os.makedirs(db_dir, exist_ok=True)
        except: pass

    try:
        conn = sqlite3.connect(DB_PATH, timeout=30)
        # WAL：读不挡写、写不挡读，大幅降低 webhook 批量入库/库扫描并发时的
        # 「database is locked」和面板/机器人卡顿；journal_mode 会写进库文件持久生效。
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=15000")
        except Exception as _we:
            logger.warning(f"[数据库] WAL 设置失败（继续用默认日志模式）: {_we}")
        c = conn.cursor()
        
        c.execute('''CREATE TABLE IF NOT EXISTS PlaybackActivity (Id INTEGER PRIMARY KEY AUTOINCREMENT, UserId TEXT, UserName TEXT, ItemId TEXT, ItemName TEXT, PlayDuration INTEGER, DateCreated DATETIME DEFAULT CURRENT_TIMESTAMP, Client TEXT, DeviceName TEXT)''')
        c.execute('''CREATE TABLE IF NOT EXISTS users_meta (user_id TEXT PRIMARY KEY, expire_date TEXT, note TEXT, created_at TEXT)''')
        
        # 🔥 风控模块：为老数据库无损新增“并发控制”和“风控等级”字段
        try: c.execute("ALTER TABLE users_meta ADD COLUMN max_concurrent INTEGER")
        except: pass
        try: c.execute("ALTER TABLE users_meta ADD COLUMN risk_level TEXT DEFAULT 'safe'")
        except: pass
        # 👇 添加这一行：新增 VIP 独立字段
        try: c.execute("ALTER TABLE users_meta ADD COLUMN is_vip INTEGER DEFAULT 0")
        except: pass

        c.execute('''CREATE TABLE IF NOT EXISTS invitations (code TEXT PRIMARY KEY, days INTEGER, used_count INTEGER DEFAULT 0, max_uses INTEGER DEFAULT 1, created_at TEXT, used_at DATETIME, used_by TEXT, status INTEGER DEFAULT 0, template_user_id TEXT, emby_scope TEXT DEFAULT '1')''')
        try: c.execute("ALTER TABLE invitations ADD COLUMN template_user_id TEXT")
        except: pass
        # 多 Emby：邀请码注册作用范围（1=仅常规 / 2=仅追新 / both=两台都有）
        try: c.execute("ALTER TABLE invitations ADD COLUMN emby_scope TEXT DEFAULT '1'")
        except: pass

        # 多 Emby 同名用户合并：记录每个用户名在两台 Emby 中的用户 ID 与面板规范身份
        c.execute('''CREATE TABLE IF NOT EXISTS emby_user_links (
            name TEXT PRIMARY KEY, name_key TEXT, emby1_id TEXT, emby2_id TEXT,
            primary_id TEXT, updated_at TEXT)''')
        try: c.execute("CREATE INDEX IF NOT EXISTS idx_emby_user_links_key ON emby_user_links(name_key)")
        except: pass
        
        c.execute('''CREATE TABLE IF NOT EXISTS tv_calendar_cache (id TEXT PRIMARY KEY, series_id TEXT, season INTEGER, episode INTEGER, air_date TEXT, status TEXT, data_json TEXT)''')
        c.execute('''CREATE TABLE IF NOT EXISTS media_requests (tmdb_id INTEGER, media_type TEXT, title TEXT, year TEXT, poster_path TEXT, status INTEGER DEFAULT 0, season INTEGER DEFAULT 0, reject_reason TEXT, created_at DATETIME DEFAULT CURRENT_TIMESTAMP, updated_at DATETIME DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (tmdb_id, season))''')
        c.execute('''CREATE TABLE IF NOT EXISTS request_users (id INTEGER PRIMARY KEY AUTOINCREMENT, tmdb_id INTEGER, user_id TEXT, username TEXT, season INTEGER DEFAULT 0, requested_at DATETIME DEFAULT CURRENT_TIMESTAMP, UNIQUE(tmdb_id, user_id, season))''')
        # 大家都在求 +1 想看：与正式求片单分开记，不占额度、不扣币
        c.execute("""CREATE TABLE IF NOT EXISTS req_wants (tmdb_id INTEGER, season INTEGER DEFAULT 0, user_id TEXT, username TEXT, title TEXT, year TEXT, poster_path TEXT, media_type TEXT, created_at DATETIME DEFAULT CURRENT_TIMESTAMP, UNIQUE(tmdb_id, season, user_id))""")
        c.execute('''CREATE TABLE IF NOT EXISTS insight_ignores (item_id TEXT PRIMARY KEY, item_name TEXT, ignored_at DATETIME DEFAULT CURRENT_TIMESTAMP)''')
        c.execute('''CREATE TABLE IF NOT EXISTS gap_records (id INTEGER PRIMARY KEY AUTOINCREMENT, series_id TEXT, series_name TEXT, season_number INTEGER, episode_number INTEGER, status INTEGER DEFAULT 0, created_at DATETIME DEFAULT CURRENT_TIMESTAMP, UNIQUE(series_id, season_number, episode_number))''')

        # 🔥 风控模块：新建独立的小黑屋与执法日志表
        c.execute('''CREATE TABLE IF NOT EXISTS risk_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, username TEXT, action TEXT, reason TEXT, created_at DATETIME DEFAULT CURRENT_TIMESTAMP)''')

        # 👇 新增：系统全局通知表
        c.execute('''CREATE TABLE IF NOT EXISTS sys_notifications (id INTEGER PRIMARY KEY AUTOINCREMENT, type TEXT, title TEXT, message TEXT, is_read INTEGER DEFAULT 0, action_url TEXT, created_at DATETIME DEFAULT CURRENT_TIMESTAMP)''')
        # 个人通知：user_id 为空串 = 推给所有人（旧行为）；否则只推给该用户
        try: c.execute("ALTER TABLE sys_notifications ADD COLUMN user_id TEXT DEFAULT ''")
        except: pass

        # 🔥 管理增强：客户端封禁表与操作审计表
        c.execute('''CREATE TABLE IF NOT EXISTS blocked_clients (name TEXT PRIMARY KEY, created_at TEXT, note TEXT)''')
        c.execute('''CREATE TABLE IF NOT EXISTS admin_audit (id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT, target TEXT, detail TEXT, source TEXT, created_at TEXT)''')
        # 入库通知去重：webhook 与库扫描两条路都可能发现同一条，按 Emby itemId 记账，只推一次
        c.execute('''CREATE TABLE IF NOT EXISTS library_seen (
            item_id TEXT PRIMARY KEY, item_type TEXT, name TEXT,
            date_created TEXT, source TEXT, seen_at DATETIME DEFAULT CURRENT_TIMESTAMP)''')
        # 到期日、并发、VIP 已有的基础上，补一个「到期后是否已停用」标记，避免重复打 API
        try: c.execute("ALTER TABLE users_meta ADD COLUMN remark TEXT DEFAULT ''")
        except: pass
        # 求片额度：-1 = 不限（默认，保持原有行为），>=0 = 剩余可求片次数
        try: c.execute("ALTER TABLE users_meta ADD COLUMN req_quota INTEGER DEFAULT -1")
        except: pass
        # 安全码：忘记密码时凭安全码自助重置。只存 PBKDF2 哈希 + 随机盐，不存明文
        try: c.execute("ALTER TABLE users_meta ADD COLUMN sec_hash TEXT")
        except: pass
        try: c.execute("ALTER TABLE users_meta ADD COLUMN sec_salt TEXT")
        except: pass
        try: c.execute("ALTER TABLE users_meta ADD COLUMN sec_set_at TEXT")
        except: pass
        # 数字身份 / 花期 / 称号 / 连续签到
        for _col in ("jasmine_no TEXT", "growth INTEGER DEFAULT 0", "worn_title_id TEXT DEFAULT ''",
                     "sign_streak INTEGER DEFAULT 0", "last_checkin_date TEXT DEFAULT ''"):
            try: c.execute("ALTER TABLE users_meta ADD COLUMN " + _col)
            except Exception: pass
        # 通知偏好（默认全开）：求片状态 TG 私聊 / 求片状态站内铃铛 / 追剧更新 TG
        for _col in ("notify_req_tg INTEGER DEFAULT 1", "notify_req_inapp INTEGER DEFAULT 1",
                     "notify_watch INTEGER DEFAULT 1"):
            try: c.execute("ALTER TABLE users_meta ADD COLUMN " + _col)
            except Exception: pass
        c.execute("""CREATE TABLE IF NOT EXISTS user_medals (user_id TEXT, medal_id TEXT, unlocked_at DATETIME DEFAULT CURRENT_TIMESTAMP, UNIQUE(user_id, medal_id))""")
        # 弱密码绑定宽限管控：弱密码 /bind 先放行，3 天内未改强密码则自动封禁
        c.execute("""CREATE TABLE IF NOT EXISTS weak_pw_guard (
            user_id TEXT PRIMARY KEY, username TEXT, chat_id TEXT,
            detected_at TEXT, dead_at TEXT, status TEXT DEFAULT 'pending',
            notified INTEGER DEFAULT 0, reminded_at TEXT, banned_at TEXT, updated_at TEXT
        )""")
        try: c.execute("CREATE INDEX IF NOT EXISTS idx_weak_status ON weak_pw_guard(status)")
        except Exception: pass
        # 连续错误计数与锁定截止时间（防爆破）
        try: c.execute("ALTER TABLE users_meta ADD COLUMN sec_fail INTEGER DEFAULT 0")
        except: pass
        try: c.execute("ALTER TABLE users_meta ADD COLUMN sec_lock TEXT")
        except: pass

        # ===== 卡密系统：一次性兑换码，替代手工续期 =====
        # kind: renew 续期 / quota 求片额度 / invite 邀请码
        # status: 0 未用 / 1 已用 / 2 作废
        c.execute('''CREATE TABLE IF NOT EXISTS redeem_cards (
            code TEXT PRIMARY KEY, kind TEXT DEFAULT 'renew', days INTEGER DEFAULT 30,
            quota INTEGER DEFAULT 0, batch TEXT, note TEXT, status INTEGER DEFAULT 0,
            created_at TEXT, created_by TEXT, used_at TEXT, used_by TEXT, used_by_name TEXT)''')
        try: c.execute("CREATE INDEX IF NOT EXISTS idx_card_batch ON redeem_cards(batch)")
        except: pass

        # ===== 播放并发守卫：同一面板账号的常规+追新两个 Emby 账号共享名额 =====
        # 同一 session 重复事件按主键更新不重复占用；disconnected_at 用于断开十分钟后释放
        c.execute('''CREATE TABLE IF NOT EXISTS playback_slots (
            which INTEGER NOT NULL, session_id TEXT NOT NULL,
            account_key TEXT NOT NULL DEFAULT '', user_id TEXT DEFAULT '',
            username TEXT DEFAULT '', device_id TEXT DEFAULT '', item_id TEXT DEFAULT '',
            started_at REAL, last_seen REAL, disconnected_at REAL,
            PRIMARY KEY (which, session_id))''')
        try: c.execute("CREATE INDEX IF NOT EXISTS idx_playback_slots_acct ON playback_slots(account_key)")
        except: pass
        try: c.execute("CREATE INDEX IF NOT EXISTS idx_playback_slots_disc ON playback_slots(disconnected_at)")
        except: pass

        # ===== 公告中心：后台发布，门户与 TG 同步 =====
        c.execute('''CREATE TABLE IF NOT EXISTS announcements (
            id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, content TEXT,
            level TEXT DEFAULT 'info', pinned INTEGER DEFAULT 0, enabled INTEGER DEFAULT 1,
            start_at TEXT, end_at TEXT, created_at TEXT, created_by TEXT,
            pushed_at TEXT, push_count INTEGER DEFAULT 0)''')

        # ===== 追剧订阅：入库命中该剧就给订阅者私聊一条 =====
        c.execute('''CREATE TABLE IF NOT EXISTS watch_subs (
            user_id TEXT, chat_id TEXT, series_id TEXT, series_name TEXT,
            created_at TEXT, last_notice TEXT, PRIMARY KEY(user_id, series_id))''')
        try: c.execute("CREATE INDEX IF NOT EXISTS idx_sub_series ON watch_subs(series_id)")
        except: pass

        # ===== 定向赠予：群聊回复 /kk 给目标成员发专属注册资格 =====
        # 状态流转：pending(待群内领取) → claimed(已领取待私聊注册) → used(已完成注册)
        #           旁路：expired(超时) / void(作废，如受赠人已绑定账号)
        c.execute('''CREATE TABLE IF NOT EXISTS tg_gifts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            token TEXT NOT NULL UNIQUE,
            group_chat_id TEXT DEFAULT '', group_title TEXT DEFAULT '',
            grant_msg_id INTEGER, grant_by TEXT DEFAULT '', grant_by_name TEXT DEFAULT '',
            target_id TEXT NOT NULL, target_username TEXT DEFAULT '', target_name TEXT DEFAULT '',
            days INTEGER DEFAULT 30, emby_scope TEXT DEFAULT '1',
            status TEXT DEFAULT 'pending',
            created_at TEXT DEFAULT '', expire_at TEXT DEFAULT '',
            claim_at TEXT DEFAULT '', used_at TEXT DEFAULT '', used_uid TEXT DEFAULT '',
            used_username TEXT DEFAULT '', note TEXT DEFAULT ''
        )''')
        try: c.execute("CREATE INDEX IF NOT EXISTS idx_gift_target ON tg_gifts(target_id)")
        except: pass
        try: c.execute("CREATE INDEX IF NOT EXISTS idx_gift_group ON tg_gifts(group_chat_id)")
        except: pass
        # 同一受赠人同时只能有一份未完成（待领取/已领取）的资格，数据库层兜底防重复发放
        try:
            c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_gift_active_target "
                      "ON tg_gifts(target_id) WHERE status IN ('pending','claimed')")
        except Exception as _ge:
            print(f"⚠️ 赠予资格唯一索引创建失败（继续）: {_ge}")

        conn.commit()
        conn.close()
        print("✅ 数据库结构初始化完成.")
    except Exception as e: 
        print(f"❌ DB Init Error: {e}")


class APIRow(dict):
    """
    终极伪装者：让 API 返回的普通字典不仅能支持 FastAPI 的无损 JSON 序列化，
    还能像 sqlite3.Row 一样支持按索引(row[0])和忽略大小写的键名访问。
    """
    def __init__(self, original_dict):
        super().__init__(original_dict)
        self._vals = list(original_dict.values())
        self._lower_keys = {str(k).lower(): k for k in original_dict.keys()}

    def __getitem__(self, key):
        if isinstance(key, int):
            try: return self._vals[key]
            except IndexError: return None
        key_str = str(key)
        if super().__contains__(key_str):
            return super().__getitem__(key_str)
        key_lower = key_str.lower()
        if key_lower in self._lower_keys:
            return super().__getitem__(self._lower_keys[key_lower])
        return None

def _interpolate_sql(query: str, args) -> str:
    if not args: return query
    parts = query.split('?')
    if len(parts) - 1 != len(args): return query 
    res = parts[0]
    for i, arg in enumerate(args):
        if isinstance(arg, bool): val = "1" if arg else "0"
        elif isinstance(arg, (int, float)): val = str(arg)
        elif arg is None: val = "NULL"
        else: val = f"'{str(arg).replace(chr(39), chr(39)+chr(39))}'" 
        res += val + parts[i+1]
    return res

_TLI = threading.local()


def _tl_conn():
    """每个线程复用一个 SQLite 连接（row_factory=Row）。"""
    conn = getattr(_TLI, "conn", None)
    if conn is None:
        conn = sqlite3.connect(DB_PATH, timeout=30.0)
        try:
            conn.execute("PRAGMA busy_timeout=30000")
        except Exception:
            pass
        conn.row_factory = sqlite3.Row
        _TLI.conn = conn
    return conn


def query_db(query, args=(), one=False):
    mode = cfg.get("playback_data_mode", "sqlite")
    is_playback_query = "PlaybackActivity" in query or "PlaybackReporting" in query
    
    # ==========================================
    # 🔥 双擎路由拦截器 (API 穿透模式)
    # ==========================================
    if mode == "api" and is_playback_query:
        host = cfg.get("emby_host")
        token = cfg.get("emby_api_key")
        # 按当前数据来源切到追新；未配置时退回常规
        if playback_which_default() == 2:
            h2 = cfg.get("emby2_host")
            t2 = cfg.get("emby2_api_key")
            if h2 and t2:
                host, token = h2, t2
        if host and token:
            full_sql = _interpolate_sql(query, args)
            url = f"{host.rstrip('/')}/emby/user_usage_stats/submit_custom_query"
            headers = {"X-Emby-Token": token, "Content-Type": "application/json"}
            payload = {"CustomQueryString": full_sql}
            
            try:
                res = requests.post(url, headers=headers, json=payload, timeout=20)
                
                if res.status_code == 200:
                    raw_data = None
                    try:
                        res_json = res.json()
                        if isinstance(res_json, str):
                            try: raw_data = json.loads(res_json)
                            except: raw_data = res_json
                        else:
                            raw_data = res_json
                    except:
                        try: raw_data = json.loads(res.text)
                        except: raw_data = {}
                    
                    final_data = []
                    
                    if isinstance(raw_data, dict):
                        # 💡 核心拉链缝合逻辑开始：专门对付 Emby 插件的奇葩结构
                        columns = raw_data.get("colums") or raw_data.get("columns") # 兼容作者拼写错误
                        results = raw_data.get("results")
                        
                        if columns and isinstance(results, list):
                            # 是那种带表头和二维数组的变态格式
                            for row in results:
                                if isinstance(row, list):
                                    row_dict = {}
                                    for i, col_name in enumerate(columns):
                                        val = row[i] if i < len(row) else None
                                        # 🔥 智能类型推断：把 "2267" 这种字符串变回纯数字
                                        if isinstance(val, str) and val.isdigit():
                                            val = int(val)
                                        row_dict[col_name] = val
                                    final_data.append(row_dict)
                        else:
                            # 如果它抽风返回了正常的结构 (防患于未然)
                            extracted = raw_data.get("results", raw_data.get("Items", [raw_data]))
                            final_data = extracted if isinstance(extracted, list) else [extracted]
                            
                    elif isinstance(raw_data, list):
                        final_data = raw_data
                    else:
                        final_data = [raw_data] if raw_data else []
                    
                    # 使用神级 APIRow 类包裹，前端不再罢工
                    data = [APIRow(item) if isinstance(item, dict) else item for item in final_data]

                    if query.strip().upper().startswith("SELECT"):
                        return (data[0] if data else None) if one else data
                    return True
                else:
                    print(f"[API 引擎] ❌ 接口拒绝请求! 响应: {res.text[:200]}")
                    # 远端插件不可用（例如追新没装 Playback Reporting）时直接返回空，
                    # 不能掉回本地 SQLite —— 那里是另一台的数据/空表，口径会串台。
                    return None if one else []
            except Exception as e:
                print(f"[API 引擎] ❌ 网络崩溃异常: {e}")
                return None if one else []
        else:
            print("[API 引擎] ⚠️ 警告: Emby Host 或 Token 未配置，自动降级回 SQLite。")
            
    # ==========================================
    # 🚂 原版 SQLite 执行器 (处理非播放表及降级情况)
    # ==========================================
    if not os.path.exists(DB_PATH): 
        if is_playback_query: print(f"[SQLite 引擎] ❌ 找不到文件: {DB_PATH}")
        return None
        
    is_write = not query.strip().upper().startswith("SELECT")
    for _try in range(3):
        conn = None
        try:
            # 线程本地连接复用：原来每次查询都 sqlite3.connect + PRAGMA + close，
            # 本地面板页一轮要跑几十上百次小查询（users_meta、策略、配置），反复开连接白耗时间。
            conn = _tl_conn()
            if is_write:
                with DB_WRITE_LOCK:
                    cur = conn.cursor()
                    cur.execute(query, args)
                    conn.commit()
                return True
            cur = conn.cursor()
            cur.execute(query, args)
            rv = cur.fetchall()
            return (rv[0] if rv else None) if one else rv
        except Exception as e:
            # 失败必须先回滚，否则线程本地连接一直占着写事务锁，别的线程全被拖死
            try:
                if conn is not None and conn.in_transaction:
                    conn.rollback()
            except Exception:
                pass
            if "locked" in str(e).lower() and _try < 2:
                time.sleep(0.1 * (_try + 1))
                continue
            # 连接可能已被关闭/失效（例如文件被替换），丢弃后下次重建
            try: _TLI.conn = None
            except Exception: pass
            if is_playback_query: print(f"[SQLite 引擎] 💥 执行失败: {e}")
            return None

def get_base_filter(user_id_filter):
    where = "WHERE 1=1"
    params = []
    
    if user_id_filter and user_id_filter != 'all':
        where += " AND UserId = ?"
        params.append(user_id_filter)
    
    hidden = cfg.get("hidden_users")
    if (not user_id_filter or user_id_filter == 'all') and hidden and len(hidden) > 0:
        placeholders = ','.join(['?'] * len(hidden))
        where += f" AND UserId NOT IN ({placeholders})"
        params.extend(hidden)
        
    return where, params

# 👇 核心修复：强制获取北京时间并显式写入，拒绝使用 SQLite 默认的 UTC 零时区！
def add_sys_notification(notify_type: str, title: str, message: str, action_url: str = "", user_id: str = ""):
    try:
        # 获取精准的北京时间 (UTC+8)
        now_str = (datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")
        
        conn = sqlite3.connect(DB_PATH, timeout=15)
        cur = conn.cursor()
        # 老库可能还没补 user_id 列（本函数可能早于 init_db 执行）
        try: cur.execute("ALTER TABLE sys_notifications ADD COLUMN user_id TEXT DEFAULT ''")
        except Exception: pass
        
        # 显式指定 created_at 为咱们算好的北京时间
        with DB_WRITE_LOCK:
            cur.execute(
                "INSERT INTO sys_notifications (type, title, message, action_url, created_at, user_id) VALUES (?, ?, ?, ?, ?, ?)",
                (notify_type, title, message, action_url, now_str, str(user_id or ""))
            )
            conn.commit()
        conn.close()
    except Exception as e:
        logger.error(f"[系统通知] 写入数据库失败: {e}")

def _boll_of(v, default=True):
    if v is None: return default
    if v is True or v is False: return v
    try: return int(v) != 0
    except Exception:
        return str(v).strip().lower() not in ("0", "false", "off", "no", "")

def get_notify_prefs(uid):
    """读取用户通知偏好；缺行/缺列时全部按默认「开」处理。"""
    prefs = {"req_tg": True, "req_inapp": True, "watch": True}
    try:
        row = query_db(
            "SELECT notify_req_tg, notify_req_inapp, notify_watch FROM users_meta WHERE user_id = ?",
            (str(uid or ""),), one=True)
        if row is None: return prefs
        def _get(name, idx):
            try: return row[idx]
            except Exception: pass
            try: return row[name]
            except Exception: return None
        prefs["req_tg"] = _boll_of(_get("notify_req_tg", 0), True)
        prefs["req_inapp"] = _boll_of(_get("notify_req_inapp", 1), True)
        prefs["watch"] = _boll_of(_get("notify_watch", 2), True)
    except Exception:
        pass
    return prefs