"""Telegram 用户命令层（普通会员自助服务）。

与 bot_admin.py 的分工：
- bot_admin：管理员命令，仅 tg_chat_id 白名单可用，动作走 admin_ops
- bot_user ：会员命令，任何人可用；涉及个人隐私的命令必须先 /bind 绑定 Emby 账号

挂载方式：
1. bot_service.NotificationBot._handle_message 末尾调用 handle_command()
2. bot_service.NotificationBot._handle_callback 开头调用 handle_callback()

安全约定：
- 绑定密码只用于一次性校验，绝不落库
- /status 只暴露聚合数字，不返回任何用户名
- 用户的个人数据一律以「绑定的 user_id」为准，不接受外部传入 user_id
"""

from __future__ import annotations

import datetime
import hashlib
import hmac
import html
import json
import logging
import math
import os
import random
import re
import secrets
import sqlite3
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import requests

from app.core.config import cfg
from app.core.database import DB_PATH, query_db, get_notify_prefs, add_sys_notification
from app.core.password_policy import check_password, describe_rules
from app.core.register_policy import REGISTER_CLOSED_MSG, REGISTER_QUOTA_FULL_MSG, registration_open
from app.services.request_policy import (
    REQUEST_POLICY_REJECT_REASON,
    SHORT_DRAMA_REJECT_REASON,
    block_message as _req_policy_block_message,
    check_request_policy,
    policy_text as _req_policy_text,
)
from app.services import request_search

logger = logging.getLogger("uvicorn")

BIND_TABLE = "tg_bindings"

# ==============================================================
# 交互层性能基础设施
#   1) _AUX_POOL：typing / 回调应答这类几十毫秒的小请求统一走固定小线程池，
#      不再「一次操作起一个线程」，并发上来时不会线程爆炸。
#   2) _TokenBucket：对发往 Telegram 的消息类接口做全局限速，贴近官方
#      ~30 条/秒上限，突发时排队而不是撞 429。
# ==============================================================
_AUX_POOL = ThreadPoolExecutor(max_workers=16, thread_name_prefix="bot-aux")


def _aux_submit(fn) -> bool:
    try:
        _AUX_POOL.submit(fn)
        return True
    except Exception:
        return False


class _TokenBucket:
    """令牌桶限速器：burst 内直接放行，超出按 rate/s 平滑等待。"""

    def __init__(self, rate: float = 28.0, burst: float = 36.0):
        self.rate = max(1.0, float(rate))
        self.burst = max(1.0, float(burst))
        self._tokens = self.burst
        self._ts = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self, timeout: float = 1.5) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            with self._lock:
                now = time.monotonic()
                elapsed = max(0.0, now - self._ts)
                self._tokens = min(self.burst, self._tokens + elapsed * self.rate)
                self._ts = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return True
                need = (1.0 - self._tokens) / self.rate
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            time.sleep(min(need, 0.08, left))


_TG_SEND_BUCKET = _TokenBucket(rate=28.0, burst=36.0)


def _tg_rate_acquire(timeout: float = 1.5) -> bool:
    """消息发送/编辑前的全局限速检查；超时放弃等待（宁可快失败也不拖垮线程）。"""
    try:
        return _TG_SEND_BUCKET.acquire(timeout=timeout)
    except Exception:
        return True


class _KeyedLocks:
    """按业务键分段加锁：不同求片的通知互不阻塞，同一求片同一事件严格串行。"""

    def __init__(self):
        self._guard = threading.Lock()
        self._slots = {}

    @contextmanager
    def hold(self, key):
        with self._guard:
            slot = self._slots.get(key)
            if slot is None:
                slot = [threading.Lock(), 0]
                self._slots[key] = slot
            slot[1] += 1
            lock = slot[0]
        lock.acquire()
        try:
            yield
        finally:
            try:
                lock.release()
            except Exception:
                pass
            with self._guard:
                slot[1] -= 1
                if slot[1] <= 0:
                    self._slots.pop(key, None)


_REQ_EVENT_LOCKS = _KeyedLocks()
REBIND_TABLE = "rebind_requests"

# 建表/迁移只做一次（按库路径记）：与 user_gate.ensure_schema / playback_guard
# 的 _SCHEMA_READY 同一模式；失败不记，下次调用自动重试。
_BIND_SCHEMA_READY = set()
_BIND_SCHEMA_LOCK = threading.Lock()
_REBIND_SCHEMA_READY = set()
_REBIND_SCHEMA_LOCK = threading.Lock()


# ==============================================================
# 绑定表
# ==============================================================

def ensure_bind_schema() -> None:
    """建绑定表。user_id 上加索引，反查用。

    进程内每个库只真正执行一次：原来每次调用都新建 SQLite 连接跑一遍 DDL，
    而 get_binding() 每条消息要调好几次；宿主机 I/O 抖动时反复开连接/读 schema
    会明显拖慢消息处理。初始化失败不置 ready，下次调用仍会重试。
    """
    key = str(DB_PATH)
    if key in _BIND_SCHEMA_READY:
        return
    with _BIND_SCHEMA_LOCK:
        if key in _BIND_SCHEMA_READY:
            return
        conn = None
        try:
            from app.core.database import DB_WRITE_LOCK
            with DB_WRITE_LOCK:
                conn = sqlite3.connect(DB_PATH, timeout=15)
                c = conn.cursor()
                c.execute(
                    f"""CREATE TABLE IF NOT EXISTS {BIND_TABLE} (
                        chat_id   TEXT PRIMARY KEY,
                        user_id   TEXT NOT NULL,
                        username  TEXT,
                        bound_at  TEXT,
                        last_seen TEXT
                    )"""
                )
                c.execute(f"CREATE INDEX IF NOT EXISTS idx_bind_uid ON {BIND_TABLE}(user_id)")
                # Telegram 资料列：username 这一列历史上存的是「Emby 用户名」，不能动它
                # （8 处代码按它显示/校验）；新增独立列存真实 TG 用户名与昵称。
                c.execute(f"PRAGMA table_info({BIND_TABLE})")
                _cols = {r[1] for r in c.fetchall()}
                for _col, _ddl in (("tg_username", "TEXT"), ("tg_first_name", "TEXT"), ("tg_synced_at", "TEXT"),
                                   # 多 Emby：绑定来源（1=仅常规 / 2=仅追新 / both=两台都有）与当前选中的来源
                                   ("emby_src", "TEXT"), ("active_src", "TEXT"),
                                   ("emby1_id", "TEXT"), ("emby2_id", "TEXT")):
                    if _col not in _cols:
                        c.execute(f"ALTER TABLE {BIND_TABLE} ADD COLUMN {_col} {_ddl}")
                conn.commit()
            _BIND_SCHEMA_READY.add(key)
        except Exception as e:
            logger.error(f"[用户命令] 绑定表初始化失败: {e}")
        finally:
            try:
                if conn is not None:
                    conn.close()
            except Exception:
                pass


# 进程启动就把 tg_* 三列补上：否则要等到第一条消息进 get_binding 才迁移，
# 面板在「刚部署、还没人说话」的窗口里会读到旧表结构。
try:
    ensure_bind_schema()
except Exception:
    pass


def _now() -> str:
    return (datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")

# 每条 update 的 from 对象挂在当前线程上：轮询线程与回调线程各 set 各的。
# 绑定落库时顺手把 TG 用户名带进去，做到「绑完立刻能看到」。
_TG_CTX = threading.local()


def set_tg_from(from_user) -> None:
    """把本条消息/回调的 Telegram 发送者挂到当前线程。"""
    try:
        _TG_CTX.from_user = dict(from_user or {})
    except Exception:
        _TG_CTX.from_user = {}


def get_tg_from() -> dict:
    return getattr(_TG_CTX, "from_user", None) or {}


def set_tg_msg(meta) -> None:
    """把本条消息的会话上下文（chat.type / reply_to_message 等）挂到当前线程。

    群聊里的 /kk 要靠它识别「被回复者」；普通私聊命令不依赖它。
    """
    try:
        _TG_CTX.msg = dict(meta or {})
    except Exception:
        _TG_CTX.msg = {}


def get_tg_msg() -> dict:
    return getattr(_TG_CTX, "msg", None) or {}


def extract_msg_meta(msg) -> dict:
    """从 Telegram message 对象里抽出定向赠予需要的只读上下文。"""
    try:
        if not isinstance(msg, dict):
            return {}
        chat = msg.get("chat") or {}
        meta = {
            "chat_type": str(chat.get("type") or ""),
            "chat_title": str(chat.get("title") or ""),
            "message_id": msg.get("message_id"),
            "reply": None,
        }
        rep = msg.get("reply_to_message")
        if isinstance(rep, dict):
            rf = rep.get("from") or {}
            fname = (str(rf.get("first_name") or "").strip() + " " +
                     str(rf.get("last_name") or "").strip()).strip()
            meta["reply"] = {
                "message_id": rep.get("message_id"),
                "from_id": str(rf.get("id") or ""),
                "is_bot": bool(rf.get("is_bot")),
                "username": str(rf.get("username") or ""),
                "name": fname or str(rf.get("username") or ""),
                # 匿名管理员在群里以 GroupAnonymousBot(1087968824) 身份出现，不能当受赠人
                "is_anonymous": bool(str(rf.get("id") or "") == "1087968824"),
                "sender_chat": bool(rep.get("sender_chat")),
                "is_forward": bool(rep.get("forward_origin") or rep.get("forward_from")
                                   or rep.get("forward_date")),
            }
        return meta
    except Exception:
        return {}


def _tg_profile(from_user=None):
    f = from_user if from_user is not None else get_tg_from()
    if not isinstance(f, dict):
        try:
            f = dict(f or {})
        except Exception:
            f = {}
    uname = str(f.get("username") or "").strip()
    fname = str(f.get("first_name") or "").strip() or str(f.get("last_name") or "").strip()
    return (uname or None), (fname or None)


_TG_PROFILE_CACHE = {}      # chat_id -> (username, first_name, last_write_ts)
_TG_PROFILE_CACHE_LOCK = threading.Lock()
_TG_PROFILE_WRITE_GAP = 30.0   # 同一用户资料未变时，last_seen 最多 30s 写一次


def touch_tg_profile(cid, from_user=None) -> None:
    """用户每次发消息/点按钮都刷新一次：改了 @username 后下一条消息就是新的。

    性能：连发多条指令时不必每条都开连接写库——资料没变时 30s 内只落一次
    last_seen；资料变化立即落库。写操作走 query_db 的统一写锁，避免和面板/入库抢锁。
    """
    uname, fname = _tg_profile(from_user)
    if not uname and not fname:
        return
    key = str(cid)
    now = time.time()
    with _TG_PROFILE_CACHE_LOCK:
        prev = _TG_PROFILE_CACHE.get(key)
        if prev and prev[0] == uname and prev[1] == fname and now - prev[2] < _TG_PROFILE_WRITE_GAP:
            return
        _TG_PROFILE_CACHE[key] = (uname, fname, now)
        if len(_TG_PROFILE_CACHE) > 5000:
            cutoff = now - 3600
            for k in [k for k, v in list(_TG_PROFILE_CACHE.items()) if v[2] < cutoff][:1000]:
                _TG_PROFILE_CACHE.pop(k, None)
    try:
        ensure_bind_schema()
        # tg_username 直接覆盖：from 里没有 username 就是用户取消了 @用户名，
        # 用 COALESCE 会一直留着旧名字，页面就会显示一个已经不存在的 @。
        _now_s = _now()
        query_db(
            f"""UPDATE {BIND_TABLE}
                   SET tg_username = ?,
                       tg_first_name = COALESCE(?, tg_first_name),
                       tg_synced_at = ?,
                       last_seen = ?
                 WHERE chat_id = ?""",
            (uname, fname, _now_s, _now_s, key),
        )
    except Exception as e:
        logger.warning(f"[TG资料] 刷新失败 {cid}: {e}")


def sync_tg_usernames(force: bool = False, limit: int = 0) -> dict:
    """沉默用户回填：用 getChat 拉 @username。

    只处理「从没同步过」或「超过 6 小时」的行，避免每次刷整表打爆 Telegram 限流。
    TG 对私聊才返回 username；群/频道返回 title，这里直接跳过（绑定表里只有私聊）。
    """
    token = str(cfg.get("tg_bot_token") or "").strip()
    if not token:
        return {"ok": False, "msg": "未配置会员 bot token", "checked": 0, "got": 0, "updated": 0, "failed": 0}
    ensure_bind_schema()
    cutoff = ((datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(hours=8))
              - datetime.timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S")
    todo = []
    for r in query_db(f"SELECT chat_id, tg_username, tg_synced_at FROM {BIND_TABLE}") or []:
        d = dict(r)
        cid = str(d.get("chat_id") or "").strip()
        if not cid:
            continue
        # 只要有同步时间且没过期就跳过：没设置公开用户名的用户也算「同步过」，
        # 否则每小时都会对他重复调一次 getChat，白白吃限流。
        if not force and str(d.get("tg_synced_at") or "") >= cutoff:
            continue
        todo.append(cid)
    if limit and limit > 0:
        todo = todo[:limit]

    proxies = None
    try:
        from app.services.bot_service import bot as _bot
        proxies = _bot._get_proxies()
    except Exception:
        proxies = None

    got = upd = fail = 0
    for cid in todo:
        try:
            r = requests.get(f"https://api.telegram.org/bot{token}/getChat",
                             params={"chat_id": cid}, proxies=proxies, timeout=8)
            j = r.json() if r.content else {}
            if not j.get("ok"):
                fail += 1
                continue
            chat = j.get("result") or {}
            if chat.get("type") != "private":
                fail += 1
                continue
            uname = str(chat.get("username") or "").strip() or None
            fname = str(chat.get("first_name") or "").strip() or None
            got += 1
            conn = sqlite3.connect(DB_PATH, timeout=15)
            # 即使这次没 username 也写 synced_at，6 小时内不再重复打接口；
            # username 用覆盖而不是 COALESCE，否则用户取消 @用户名后永远是旧值
            conn.execute(
                f"""UPDATE {BIND_TABLE}
                       SET tg_username = ?,
                           tg_first_name = COALESCE(?, tg_first_name),
                           tg_synced_at = ?
                     WHERE chat_id = ?""",
                (uname, fname, _now(), cid),
            )
            conn.commit()
            conn.close()
            if uname:
                upd += 1
        except Exception:
            fail += 1
    return {"ok": True, "checked": len(todo), "got": got, "updated": upd, "failed": fail}


_BIND_SYNC_AT: dict = {}
_BIND_SYNC_TTL = 20.0


def get_binding(cid):
    ensure_bind_schema()
    try:
        row = query_db(f"SELECT * FROM {BIND_TABLE} WHERE chat_id = ?", (str(cid),), one=True)
    except Exception:
        return None
    if row is None:
        return None
    row = _upgrade_binding_row(row)
    # 绑定来源自动识别 + 节流同步：后续另一台也开通了同名账号时，无需重新绑定，
    # 自动升级为 both 并刷新切换按钮（20 秒最多查一次名单，避免每条命令都读缓存）
    try:
        _cid = str(cid)
        _now_ts = time.time()
        if _now_ts - float(_BIND_SYNC_AT.get(_cid, 0.0)) >= _BIND_SYNC_TTL:
            _BIND_SYNC_AT[_cid] = _now_ts
            row = _sync_binding_sources(row)
            if len(_BIND_SYNC_AT) > 5000:
                for _k in [k for k, v in _BIND_SYNC_AT.items() if _now_ts - float(v) > 3600]:
                    _BIND_SYNC_AT.pop(_k, None)
    except Exception:
        pass
    return row


# ==============================================================
# 多 Emby：绑定来源（常规 / 追新）
#
# tg_bindings 一列 user_id 只存一个 Id，也不够表达「同名账号两台都有」：
#   emby_src   = '1' 仅常规 / '2' 仅追新 / 'both' 两台都有
#   active_src = both 时当前选中的来源（1/2），其它情况无意义
#   emby1_id / emby2_id = 该账号在对应 Emby 上的用户 Id
# 老数据（四列为空）在第一次读到绑定行时按映射表自动补齐，升级无需人工操作。
# ==============================================================

SRC_LABEL = {1: "常规", 2: "追新"}
_SRC_CTX = threading.local()


def _bget(row, key, default=None):
    """从 dict / sqlite3.Row 里取可缺列的字段（兼容测试里的简版绑定 dict）。"""
    if row is None:
        return default
    try:
        if isinstance(row, dict):
            v = row.get(key, default)
            return default if v is None else v
        keys = row.keys()
        if key in keys:
            v = row[key]
            return default if v is None else v
    except Exception:
        pass
    return default


def _em2_on() -> bool:
    """追新 Emby 是否配置完整。"""
    try:
        from app.core import emby_multi as _em
        return bool(_em.emby2_configured())
    except Exception:
        return False


def _src_of(b) -> str:
    """绑定来源：'1' 仅常规 / '2' 仅追新 / 'both' 两台都有。"""
    if not b:
        return "1"
    s = str(_bget(b, "emby_src", "") or "").strip().lower()
    if s in ("1", "2", "both"):
        return s
    e1 = str(_bget(b, "emby1_id", "") or "").strip()
    e2 = str(_bget(b, "emby2_id", "") or "").strip()
    if e1 and e2:
        return "both"
    if e2 and not e1:
        return "2"
    return "1"


def _bind_which(b) -> int:
    """当前生效的来源（1 常规 / 2 追新）；追新未配置时一律回常规。"""
    if not b:
        return 1
    src = _src_of(b)
    if src == "2":
        return 2 if _em2_on() else 1
    if src == "both":
        act = str(_bget(b, "active_src", "") or "").strip()
        if act == "2" and _em2_on():
            return 2
        return 1
    return 1


def _src_of_name(username, found_which=1) -> str:
    """按映射表判断某个同名账号的归属（both / 1 / 2）；映射表没有就按找到的那台。"""
    try:
        from app.core import emby_multi as _em
        row = _em.link_row(str(username or ""), q=query_db)
        if row:
            e1 = bool(str(row.get("emby1_id") or "").strip())
            e2 = bool(str(row.get("emby2_id") or "").strip())
            if e1 and e2:
                return "both"
            if e2 and not e1:
                return "2"
            if e1:
                return "1"
    except Exception:
        pass
    return str(found_which or "1")


def _sibling_ids(username, exclude=None) -> list:
    """同名账号在其它台 Emby 上的 (which, uid) 列表（按映射表）。"""
    out = []
    try:
        from app.core import emby_multi as _em
        if not _em2_on():
            return out
        row = _em.link_row(str(username or ""), q=query_db)
        if not row:
            return out
        for w in (1, 2):
            if exclude is not None and int(w) == int(exclude):
                continue
            v = str(row.get("emby1_id" if w == 1 else "emby2_id") or "").strip()
            if v:
                out.append((w, v))
    except Exception:
        pass
    return out


def _bind_whichs(b) -> list:
    """这个绑定账号在哪些 Emby 上有账号：['1'] / ['2'] / [1, 2]。"""
    if not b:
        return [1]
    src = _src_of(b)
    if src == "both":
        return [1, 2] if _em2_on() else [1]
    if src == "2":
        return [2] if _em2_on() else [1]
    return [1]


def _bind_uid(b, which=None) -> str:
    """该账号在指定台 Emby 上的用户 Id（默认当前生效来源）。"""
    if not b:
        return ""
    w = int(which or _bind_which(b))
    raw = str(_bget(b, "emby1_id" if w == 1 else "emby2_id", "") or "").strip()
    if raw:
        return raw
    src = _src_of(b)
    uid = str(_bget(b, "user_id", "") or "").strip()
    if (w == 1 and src in ("1", "both")) or (w == 2 and src == "2"):
        # 仅常规 / 仅追新：user_id 就是这台上的 Id（老数据兼容）
        return uid
    # 两台都有但缺列：按用户名回映射表捞另一台的 Id
    try:
        from app.core import emby_multi as _em
        row = _em.link_row(str(_bget(b, "username", "") or ""), q=query_db)
        if row:
            v = str((row.get("emby1_id") if w == 1 else row.get("emby2_id")) or "").strip()
            if v:
                return v
    except Exception:
        pass
    return uid


def _data_uid(b) -> str:
    """个人数据键：当前生效来源那台 Emby 的原始用户 Id。

    通用账号（both）在常规 / 追新各有一套个人数据（茉莉币、求片额度、茉莉号、
    成长、通知偏好、求片/追剧记录等），必须按当前选中的那台取键；
    仅单台账号时与绑定主键一致（老数据兼容）。
    """
    if not b:
        return ""
    try:
        return str(_bind_uid(b) or _bget(b, "user_id", "") or "").strip()
    except Exception:
        return str(_bget(b, "user_id", "") or "").strip()


def _shared_uid(b) -> str:
    """账号级共享数据（币 / 到期 / VIP / 额度 / 签到 / 求片）的键：canonical。

    同一账号常规 / 追新两台共用一份共享数据，不叠加；并发上限、茉莉号、
    勋章、订阅、播放记录等仍按来源（_data_uid）各自独立。
    """
    if not b:
        return ""
    raw = str(_bget(b, "user_id", "") or "").strip()
    try:
        probe = str(_data_uid(b) or raw).strip()
    except Exception:
        probe = raw
    if not probe:
        return raw
    return _shared_key(probe) or probe or raw


def _shared_key(uid) -> str:
    """把任意一台的原始用户 Id 归一到账号规范主键（共享数据键）。"""
    u = str(uid or "").strip()
    if not u:
        return ""
    try:
        from app.core import personal as _pm
        return str(_pm.canonical_of(u, q=None) or u)
    except Exception:
        return u


def _ensure_shared_row(uid) -> None:
    u = str(uid or "").strip()
    if not u:
        return
    try:
        from app.core import personal as _pm
        _pm.ensure_row(u, canonical=u, q=query_db)
    except Exception:
        pass


def _mirror_shared(uid, fields: dict, cur=None) -> None:
    """把共享字段镜像到同账号另一台已存在的 users_meta 行（两台一致）。"""
    u = str(uid or "").strip()
    if not u or not fields:
        return
    try:
        from app.core import personal as _pm
        _pm.update_shared(u, fields, canonical=u, cur=cur,
                          q=(query_db if cur is None else None))
    except Exception:
        pass


def _ctx_which() -> int:
    """当前线程正在处理的会话来源（供 _emby_base / _usage_query 等底层默认值使用）。"""
    return 2 if getattr(_SRC_CTX, "which", 1) == 2 else 1


def _enter_src(b=None, cid=None) -> int:
    """按绑定来源设置线程上下文，返回当前来源。"""
    if b is None and cid is not None:
        b = get_binding(cid)
    w = _bind_which(b) if b else 1
    _SRC_CTX.which = w
    return w


def _set_binding_src(cid, which) -> bool:
    """通用账号在 TG 里切换当前来源（仅两台都有才允许）。"""
    b = get_binding(cid)
    if not b or _src_of(b) != "both":
        return False
    w = 2 if str(which) == "2" else 1
    if w == 2 and not _em2_on():
        return False
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        conn.execute(f"UPDATE {BIND_TABLE} SET active_src = ? WHERE chat_id = ?", (str(w), str(cid)))
        conn.commit()
        conn.close()
        _SRC_CTX.which = w
        return True
    except Exception as e:
        logger.warning(f"[绑定] 切换来源失败 {cid}: {e}")
        return False


def _upgrade_binding_row(row):
    """老绑定行补齐来源列（只跑一次，写入库后下次直接读）。"""
    try:
        _d = dict(row)
    except Exception:
        return row
    if str(_d.get("emby_src") or "").strip():
        return _d
    src, e1, e2 = "1", str(_d.get("emby1_id") or "").strip(), str(_d.get("emby2_id") or "").strip()
    uid = str(_d.get("user_id") or "").strip()
    try:
        from app.core import emby_multi as _em
        link = _em.link_row(str(_d.get("username") or ""), q=query_db)
        if link:
            e1 = e1 or str(link.get("emby1_id") or "").strip()
            e2 = e2 or str(link.get("emby2_id") or "").strip()
    except Exception:
        pass
    if e1 and e2:
        src = "both"
    elif e2 and not e1:
        src = "2"
    elif e1:
        src = "1"
    else:
        # 映射表里查不到：按「追新未配置 / 常规有账号」兜底
        src = "1"
    if src == "1" and not e1:
        e1 = uid
    if src == "2" and not e2:
        e2 = uid
    _d.update({"emby_src": src, "emby1_id": e1 or None, "emby2_id": e2 or None,
               "active_src": str(_d.get("active_src") or "1")})
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        conn.execute(
            f"UPDATE {BIND_TABLE} SET emby_src = ?, active_src = COALESCE(active_src, '1'), "
            f"emby1_id = ?, emby2_id = ? WHERE chat_id = ?",
            (src, e1 or None, e2 or None, str(_d.get("chat_id") or "")),
        )
        conn.commit()
        conn.close()
    except Exception:
        pass
    return _d


def _membership_of_name(username):
    """按两台 Emby 当前用户名单查同名账号的真实 Id。

    返回 ({1: e1_id, 2: e2_id}, {1: known, 2: known})。某台名单拿不到时
    known=False，调用方保留该台原有信息，绝不误清空。
    """
    name = str(username or "").strip().lower()
    ids = {1: "", 2: ""}
    known = {1: False, 2: False}
    if not name:
        return ids, known
    try:
        from app.core import users_cache as _uc
        for w in (1, 2):
            if w == 2 and not _em2_on():
                known[2] = True
                continue
            try:
                # nonblock：get_binding 在每条消息热路径上，Emby 慢/缓存冷时
                # 绝不能同步等一次 1.7MB 的 /Users 拉取；拿不到名单就维持原状，
                # 等缓存预热后的下一次再自动补齐来源。
                us, err = (_uc.get_users2(nonblock=True) if w == 2
                           else _uc.get_users(nonblock=True))
            except Exception:
                us, err = None, "err"
            if us is None or err:
                continue
            known[w] = True
            for u in us:
                try:
                    if str(u.get("Name") or "").strip().lower() == name:
                        ids[w] = str(u.get("Id") or "").strip()
                        break
                except Exception:
                    continue
    except Exception:
        return ids, known
    return ids, known


def _sync_binding_sources(row):
    """绑定来源自动识别 + 动态同步。

    用户之后在另一台 Emby 也开通了同名账号（例如先有常规、后来加了追新）时，
    无需重新绑定：自动把 emby_src 升级为 both 并刷新两台 Id，主菜单/个人中心
    的「常规 / 追新」切换按钮也会随之出现；只有一台时按钮不显示。
    """
    try:
        d = dict(row)
    except Exception:
        return row
    name = str(d.get("username") or "").strip()
    if not name:
        return d if isinstance(row, dict) else row
    ids, known = _membership_of_name(name)
    # 只有两台名单都确认拿到才做同步，任一台取不到时维持原状
    if not (known.get(1) and known.get(2)):
        return d
    e1 = str(ids.get(1) or "").strip()
    e2 = str(ids.get(2) or "").strip()
    if not e1 and not e2:
        # 两台都查不到（改名/被删）：保留原绑定，不擅自清空来源
        return d
    cur_e1 = str(d.get("emby1_id") or "").strip()
    cur_e2 = str(d.get("emby2_id") or "").strip()
    uid = str(d.get("user_id") or "").strip()
    old_src = str(d.get("emby_src") or "").strip().lower()
    if old_src not in ("1", "2", "both"):
        old_src = "both" if (cur_e1 and cur_e2) else ("2" if cur_e2 and not cur_e1 else "1")
    if not cur_e1 and not cur_e2 and uid:
        if uid == e1:
            cur_e1 = e1
        elif uid == e2:
            cur_e2 = e2
    new_src = "both" if (e1 and e2) else ("1" if e1 else "2")
    old_active = str(d.get("active_src") or "").strip()
    if new_src != "both":
        new_active = new_src
    elif old_src == "2":
        new_active = "2"
    elif old_active in ("1", "2"):
        new_active = old_active
    else:
        new_active = "1"
    if (str(d.get("emby_src") or "") == new_src and e1 == cur_e1 and e2 == cur_e2
            and str(d.get("active_src") or "") == new_active):
        return d
    d.update({"emby_src": new_src, "emby1_id": e1 or None,
              "emby2_id": e2 or None, "active_src": new_active})
    try:
        cid = str(d.get("chat_id") or "")
        if cid:
            query_db(
                f"UPDATE {BIND_TABLE} SET emby_src = ?, emby1_id = ?, emby2_id = ?, active_src = ? "
                f"WHERE chat_id = ?",
                (new_src, e1 or None, e2 or None, new_active, cid),
            )
    except Exception:
        pass
    return d


def _save_binding(cid, user_id, username, emby_src=None, emby1_id=None, emby2_id=None) -> None:
    ensure_bind_schema()
    # 换绑必须走管理员审批，任何普通绑定写入都不能直接覆盖已有绑定。
    old = query_db(f"SELECT user_id FROM {BIND_TABLE} WHERE chat_id = ?", (str(cid),), one=True)
    if old and str(old["user_id"]) != str(user_id):
        raise ValueError("换绑需要管理员审批，禁止直接覆盖绑定")
    if not old:
        other = query_db(
            f"SELECT chat_id FROM {BIND_TABLE} WHERE user_id = ? AND chat_id != ?",
            (str(user_id), str(cid)), one=True,
        )
        if other:
            raise ValueError("该 Emby 账号已绑定其它 TG，换绑需要管理员审批")
    # 绑定这一刻的 TG 身份就在线程上下文里，直接写进去，用户不用等下一轮同步
    tg_uname, tg_fname = _tg_profile()
    tg_synced = _now() if (tg_uname or tg_fname) else None
    conn = sqlite3.connect(DB_PATH, timeout=15)
    c = conn.cursor()
    c.execute(
        f"""INSERT INTO {BIND_TABLE}
                (chat_id, user_id, username, bound_at, last_seen, tg_username, tg_first_name, tg_synced_at,
                 emby_src, active_src, emby1_id, emby2_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                user_id=excluded.user_id, username=excluded.username,
                bound_at=excluded.bound_at, last_seen=excluded.last_seen,
                tg_username=COALESCE(excluded.tg_username, {BIND_TABLE}.tg_username),
                tg_first_name=COALESCE(excluded.tg_first_name, {BIND_TABLE}.tg_first_name),
                tg_synced_at=COALESCE(excluded.tg_synced_at, {BIND_TABLE}.tg_synced_at),
                emby_src=COALESCE(excluded.emby_src, {BIND_TABLE}.emby_src),
                emby1_id=COALESCE(excluded.emby1_id, {BIND_TABLE}.emby1_id),
                emby2_id=COALESCE(excluded.emby2_id, {BIND_TABLE}.emby2_id),
                active_src=COALESCE({BIND_TABLE}.active_src, excluded.active_src)""",
        (str(cid), str(user_id), username, _now(), _now(), tg_uname, tg_fname, tg_synced,
         emby_src, "1", emby1_id, emby2_id),
    )
    conn.commit()
    conn.close()


def _save_binding_src(cid, user_id, username, scope) -> None:
    """按建号范围写绑定（并带上来源 / 两台 Id）。

    范围 1 时保持三参调用，兼容既有打桩与旧行为；映射表里能查到的另一台 Id 一并落库。
    """
    sc = str(scope or "1").strip().lower()
    if sc not in ("2", "both"):
        _save_binding(cid, user_id, username)
        return
    e1 = str(user_id) if sc == "both" else None
    e2 = str(user_id) if sc == "2" else None
    if sc == "both":
        try:
            from app.core import emby_multi as _em
            link = _em.link_row(username, q=query_db)
            if link:
                e1 = str(link.get("emby1_id") or e1 or "")
                e2 = str(link.get("emby2_id") or "") or None
        except Exception:
            pass
    _save_binding(cid, user_id, username, emby_src=sc,
                  emby1_id=e1 or None, emby2_id=e2 or None)


def _post_bind_gate(bot, cid, platform, uid="", username="") -> bool:
    """绑定完成后按「必须加入指定群组」规则立即校验。

    未加入则进入 3 天宽限期并私聊提醒重新加入（不立即删号）；
    返回 True 表示已被拦截处置（调用方不要再发绑定成功提示，避免与提醒卡片混淆）。
    """
    try:
        if not _fj_enabled():
            return False
        from app.services import user_gate as _ug
        res = _ug.on_bind_complete(bot, cid, platform, uid=str(uid or ""),
                                   username=str(username or ""))
        return bool(res.get("purged") or res.get("grace"))
    except Exception as e:
        logger.warning(f"[强制加群] 绑定后校验异常 cid={cid}: {e}")
        return False


def _drop_binding(cid) -> None:
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.execute(f"DELETE FROM {BIND_TABLE} WHERE chat_id = ?", (str(cid),))
    conn.commit()
    conn.close()


def ensure_rebind_schema() -> None:
    """换绑审批表。一条申请一行，status: pending / approved / rejected。

    记录原绑定与目标新账号；只有管理员审批通过后才把新账号写入 tg_bindings。
    同样按库路径只初始化一次：函数里的旧申请清理 UPDATE + 唯一索引创建都是写
    事务，每次调用都跑会在库忙时白等满 busy_timeout，并加剧写锁竞争。
    """
    key = str(DB_PATH)
    if key in _REBIND_SCHEMA_READY:
        return
    with _REBIND_SCHEMA_LOCK:
        if key in _REBIND_SCHEMA_READY:
            return
        conn = None
        try:
            from app.core.database import DB_WRITE_LOCK
            with DB_WRITE_LOCK:
                conn = sqlite3.connect(DB_PATH, timeout=15)
                conn.execute(
                    f"""CREATE TABLE IF NOT EXISTS {REBIND_TABLE} (
                        id          INTEGER PRIMARY KEY AUTOINCREMENT,
                        chat_id     TEXT NOT NULL,
                        old_user_id TEXT,
                        old_username TEXT,
                        new_user_id TEXT,
                        new_username TEXT,
                        reason      TEXT,
                        status      TEXT DEFAULT 'pending',
                        created_at  TEXT,
                        handled_at  TEXT,
                        handled_by  TEXT
                    )"""
                )
                _cols = {r[1] for r in conn.execute(f"PRAGMA table_info({REBIND_TABLE})").fetchall()}
                for _col, _ddl in (("new_user_id", "TEXT"), ("new_username", "TEXT"),
                                   ("new_weak_pw", "INTEGER DEFAULT 0"),
                                   ("kind", "TEXT DEFAULT 'account'"), ("old_chat_id", "TEXT")):
                    if _col not in _cols:
                        conn.execute(f"ALTER TABLE {REBIND_TABLE} ADD COLUMN {_col} {_ddl}")
                # 旧版待审申请没有目标新账号，无法直接执行新绑定；升级时统一关闭，避免
                # 阻塞用户重新提交，也避免管理员误点通过。原绑定保持不变。
                _legacy_note = "系统升级：旧版换绑申请缺少新账号信息，请重新提交"
                cur = conn.execute(
                    f"UPDATE {REBIND_TABLE} SET status = 'rejected', handled_at = ?, handled_by = 'system', "
                    f"reason = CASE WHEN COALESCE(reason, '') = '' THEN ? ELSE reason || ' | ' || ? END "
                    f"WHERE status = 'pending' "
                    f"AND (new_user_id IS NULL OR new_user_id = '' OR new_username IS NULL OR new_username = '')",
                    (_now(), _legacy_note, _legacy_note),
                )
                if cur.rowcount:
                    logger.warning(f"[换绑] 已关闭 {cur.rowcount} 条旧版待审申请（缺少新账号），用户需重新提交")
                conn.execute(f"CREATE INDEX IF NOT EXISTS idx_rebind_status ON {REBIND_TABLE}(status)")
                try:
                    # 同一 TG 同时只允许一条待审申请，避免重复提交或并发写入多条。
                    conn.execute(
                        f"CREATE UNIQUE INDEX IF NOT EXISTS idx_rebind_one_pending "
                        f"ON {REBIND_TABLE}(chat_id) WHERE status = 'pending'"
                    )
                except Exception as e:
                    logger.warning(f"[换绑] 待审唯一索引创建失败（可能已有重复待审）: {e}")
                conn.commit()
            _REBIND_SCHEMA_READY.add(key)
        except Exception as e:
            logger.error(f"[换绑] 申请表初始化失败: {e}")
        finally:
            try:
                if conn is not None:
                    conn.close()
            except Exception:
                pass


def _pending_rebind(cid):
    ensure_rebind_schema()
    try:
        return query_db(
            f"SELECT * FROM {REBIND_TABLE} WHERE chat_id = ? AND status = 'pending' ORDER BY id DESC",
            (str(cid),), one=True,
        )
    except Exception:
        return None


def _latest_rebind(cid):
    """该 TG 最近一条换绑申请（用于明确反馈：待审核 / 已通过 / 已拒绝）。"""
    ensure_rebind_schema()
    try:
        return query_db(
            f"SELECT * FROM {REBIND_TABLE} WHERE chat_id = ? ORDER BY id DESC",
            (str(cid),), one=True,
        )
    except Exception:
        return None


def _rebind_status_notice(req):
    """把最近一条申请的状态转成用户可读提示。"""
    if not req:
        return ""
    st = str(_row_val(req, "status", "") or "")
    rid = _row_val(req, "id", "")
    if st == "pending":
        return _rebind_pending_notice(req)
    if st == "rejected":
        return (f"❌ 你的换绑申请 <b>#{_e(rid)}</b> 未获管理员批准（已拒绝）。\n"
                f"原绑定关系保持不变；如需再次换绑，请重新提交申请。")
    if st == "approved":
        return f"✅ 你的换绑申请 <b>#{_e(rid)}</b> 已通过管理员审批并生效。"
    return ""


def _binding_holder_of_user(chat_id, user=None, username="", e1="", e2=""):
    """查该 Emby 账号当前是否已绑定在别的 TG 上；返回绑定行或 None。"""
    ensure_bind_schema()
    user = user or {}
    uid = str(user.get("Id") or "").strip()
    uname = str(user.get("Name") or username or "").strip()
    keys = {k for k in (uid, str(e1 or "").strip(), str(e2 or "").strip()) if k}
    name_key = uname.lower()
    try:
        rows = query_db(f"SELECT * FROM {BIND_TABLE}") or []
    except Exception:
        return None
    for r in rows:
        try:
            cid = str(r["chat_id"] or "")
            if cid == str(chat_id):
                continue
            rid_uid = str(r["user_id"] or "")
            if rid_uid in keys:
                return r
            for col in ("emby1_id", "emby2_id"):
                try:
                    if str(r[col] or "") in keys and keys:
                        return r
                except Exception:
                    pass
            if name_key and str(r["username"] or "").strip().lower() == name_key:
                return r
        except Exception:
            continue
    return None


# ==============================================================
# 小工具
# ==============================================================

def _e(s) -> str:
    return html.escape(str(s or ""), quote=False)


def _mention_html(tg_id="", name="", username="", default="用户") -> str:
    """TG 用户提及链接：显示名字为蓝色可点击，点击直接打开该用户的 TG 资料页。

    优先用 tg://user?id=<TGID>（不依赖对方是否设置 @用户名，显示为蓝色名字）；
    缺 TGID 时退回 https://t.me/<username>；都没有则只显示名字文本。
    """
    try:
        tid = str(tg_id or "").strip()
        nm = str(name or "").strip()
        un = str(username or "").strip().lstrip("@")
        label = nm or (f"@{un}" if un else str(default or "用户"))
        if tid.isdigit():
            return f'<a href="tg://user?id={tid}">{_e(label)}</a>'
        if un:
            return f'<a href="https://t.me/{_e(un)}">{_e(label)}</a>'
        return _e(label)
    except Exception:
        return _e(str(name or default or "用户"))


_EDIT_CTX = threading.local()


def _edit_begin(cid, mid, platform="tg", photo=False):
    """开始一次「原地改页」：回调里发出的第一条页面会改写被点的那条消息。"""
    if not mid:
        _EDIT_CTX.ctx = None
        return
    _EDIT_CTX.ctx = {"cid": str(cid), "mid": int(mid), "platform": platform,
                     "photo": bool(photo), "used": False}


def _edit_end():
    ctx = getattr(_EDIT_CTX, "ctx", None)
    _EDIT_CTX.ctx = None
    return ctx


def reset_thread_ctx() -> None:
    """清空当前工作线程上所有「按会话」的上下文。

    工作线程池会跨用户复用线程：任务开始/结束都要清一遍，
    避免上一个用户的 TG 身份、播放来源（追新/常规）、原地改页状态残留到下一位。
    """
    try:
        _TG_CTX.from_user = {}
    except Exception:
        pass
    try:
        _TG_CTX.msg = {}
    except Exception:
        pass
    try:
        _EDIT_CTX.ctx = None
    except Exception:
        pass
    try:
        _SRC_CTX.which = 1
    except Exception:
        pass


def _edit_active(cid, platform="tg"):
    ctx = getattr(_EDIT_CTX, "ctx", None)
    if not ctx or ctx.get("used"):
        return None
    if str(cid) != ctx.get("cid") or platform != ctx.get("platform"):
        return None
    return ctx


def _safe_err(e):
    try:
        t = str(e) or type(e).__name__
        return t[:160]
    except Exception:
        return "error"


def _tg_api_post(method, payload, token=None, timeout=(3, 6), retries=2):
    """Telegram Bot API POST（带短超时 + 断连换线路重试）。

    返回 (response|None, err|None)。网络类错误会立刻换线路重试；
    4xx 等业务错误不重试，由调用方按 description 判断。
    """
    token = token or str(cfg.get("tg_bot_token") or "").strip()
    if not token:
        return None, "no_token"
    proxy = cfg.get("proxy_url")
    proxies = {"http": proxy, "https": proxy} if proxy else None
    url = f"https://api.telegram.org/bot{token}/{method}"
    _is_send = method in ("sendMessage", "sendPhoto", "editMessageText",
                          "editMessageCaption", "editMessageReplyMarkup")
    last_err = None
    for att in range(max(1, int(retries))):
        try:
            if _is_send:
                _tg_rate_acquire()
            r = requests.post(url, json=payload, proxies=proxies, timeout=timeout)
            return r, None
        except Exception as e:
            last_err = e
            if att < retries - 1:
                try:
                    from app.services.bot_service import tgnet as _tgnet
                    _tgnet.rotate()
                except Exception:
                    pass
                time.sleep(0.2)
    return None, last_err


def _try_edit_in_place(ctx, text, keyboard=None):
    """把被点的那条消息原地改成新页面（文字页 editMessageText / 图文主面板 editMessageCaption）。

    网络断开时在同一方法上快速换线路重试一次（不再串联尝试另一个方法——对图片消息
    editMessageText 必然 400，会白等一轮再改发整条新消息）；只有 Telegram 明确返回
    「不是这种消息」类业务错误时才换另一个方法。
    """
    token = str(cfg.get("tg_bot_token") or "").strip()
    if not token:
        return False
    kb = keyboard if keyboard is not None else {"inline_keyboard": []}
    methods = ("editMessageCaption", "editMessageText") if ctx.get("photo") else ("editMessageText", "editMessageCaption")
    for method in methods:
        payload = {"chat_id": ctx["cid"], "message_id": ctx["mid"],
                   "parse_mode": "HTML", "reply_markup": kb}
        if method == "editMessageText":
            payload["text"] = text
            payload["disable_web_page_preview"] = True
        else:
            payload["caption"] = text
        r, err = _tg_api_post(method, payload, token=token, timeout=(3, 6), retries=2)
        if err is not None or r is None:
            logger.warning(f"[面板] 原地改页异常 {method}: {_safe_err(err)}")
            return False
        try:
            data = r.json() if r.content else {}
        except Exception:
            data = {}
        if r.status_code == 200 and data.get("ok"):
            ctx["used"] = True
            return True
        desc = str(data.get("description") or "")
        low = desc.lower()
        if "message is not modified" in low:
            ctx["used"] = True
            return True
        if any(k in low for k in ("message can't be edited", "message to edit not found",
                                  "chat_write_forbidden", "message_id_invalid",
                                  "caption is too long", "caption too long",
                                  "message_too_long")):
            return False
        # 「没有文字/没有图片说明」这类才说明方法选错了，换下一个方法
        if any(k in low for k in ("there is no text", "no text in the message",
                                  "there is no caption", "no caption in the message",
                                  "wrong file identifier", "message is a photo")):
            continue
        return False
    return False


def _say(bot, cid, text: str, platform="tg", keyboard=None):
    ctx = _edit_active(cid, platform)
    if ctx and _try_edit_in_place(ctx, text, keyboard if keyboard is not None else _cancel_kb()):
        return
    try:
        bot.send_message(cid, text, platform=platform, reply_markup=keyboard)
    except Exception as e:
        logger.warning(f"[用户命令] 发送失败: {e}")


def _say_page(bot, cid, platform, text, keyboard=None):
    """发送一条面板消息并返回 message_id，便于下一步把旧页收掉。"""
    ctx = _edit_active(cid, platform)
    if ctx and _try_edit_in_place(ctx, text, keyboard):
        return ctx["mid"]
    token = str(cfg.get("tg_bot_token") or "").strip()
    if platform == "tg" and token:
        body = {"chat_id": cid, "text": text, "parse_mode": "HTML",
                "disable_web_page_preview": True}
        if keyboard:
            body["reply_markup"] = keyboard
        r, err = _tg_api_post("sendMessage", body, token=token, timeout=(3, 6), retries=2)
        if err is not None or r is None:
            logger.warning(f"[面板] 页面发送异常 chat={cid}: {_safe_err(err)}")
        else:
            try:
                data = r.json() if r.content else {}
            except Exception:
                data = {}
            if r.status_code == 200 and data.get("ok"):
                return (data.get("result") or {}).get("message_id")
            logger.warning(f"[面板] 页面发送失败 chat={cid}: {data.get('description') or r.status_code}")
    _say(bot, cid, text, platform, keyboard)
    return None


_BANNER_CANDIDATES = (
    "/app/assets/start_banner.jpg",
    os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "assets", "start_banner.jpg"),
    "/app/assets/start_banner.png",
    os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "assets", "start_banner.png"),
)


def _banner_path():
    for p in _BANNER_CANDIDATES:
        if os.path.exists(p):
            return p
    return None


_BANNER_FILE_ID = None


_TYPING_LAST: dict = {}
_TYPING_LOCK = threading.Lock()
_TYPING_COALESCE = 1.0


def _tg_chat_action(cid, action="typing", token=None):
    """异步发一次 sendChatAction：用户发完/点完立刻看到「正在输入…」，不用等面板生成。

    同一会话 1 秒内重复调用合并为一次，避免连发指令时刷屏式打 Telegram。
    """
    key = (str(cid), str(action))
    now = time.time()
    with _TYPING_LOCK:
        if now - _TYPING_LAST.get(key, 0.0) < _TYPING_COALESCE:
            return
        _TYPING_LAST[key] = now
        if len(_TYPING_LAST) > 4000:
            cutoff = now - 30
            for k in [k for k, v in list(_TYPING_LAST.items()) if v < cutoff][:1000]:
                _TYPING_LAST.pop(k, None)

    def _run():
        tok = token or str(cfg.get("tg_bot_token") or "").strip()
        if not tok:
            return
        try:
            requests.post(
                f"https://api.telegram.org/bot{tok}/sendChatAction",
                json={"chat_id": cid, "action": action},
                timeout=(1.5, 2.5),
            )
        except Exception:
            pass
    try:
        _aux_submit(_run)
    except Exception:
        pass


def _say_photo(bot, cid, caption: str, platform="tg", keyboard=None):
    """优先发带图的面板；图缺失或发送失败时退回纯文本，不影响功能。

    Telegram 首次上传后返回的 photo file_id 会被缓存，之后再发同一张图只传 file_id，
    省掉每次 /start 重传整张图片的时间（参考 Bot 的面板能「秒出」主要靠这个）。
    """
    global _BANNER_FILE_ID
    ctx = _edit_active(cid, platform)
    if ctx and _try_edit_in_place(ctx, caption, keyboard):
        return
    token = str(cfg.get("tg_bot_token") or "").strip() if platform == "tg" else ""
    if token:
        if _BANNER_FILE_ID:
            body = {"chat_id": cid, "photo": _BANNER_FILE_ID,
                    "caption": caption, "parse_mode": "HTML"}
            if keyboard:
                body["reply_markup"] = keyboard
            r, err = _tg_api_post("sendPhoto", body, token=token, timeout=(3, 6), retries=2)
            if err is None and r is not None and getattr(r, "status_code", 0) == 200:
                return
            if err is not None:
                # 网络类失败：上传整张图更慢也更容易再超时，直接退回文本发一次，
                # 避免「file_id 失败 → 重传整图 → SDK 再传一次 → 文本」串行等 4 轮超时。
                _say(bot, cid, caption, platform, keyboard)
                return
            _BANNER_FILE_ID = None  # file_id 明确失效（业务错误）：重新上传换新的
        path = _banner_path()
        if path:
            try:
                with open(path, "rb") as f:
                    data = {"chat_id": cid, "caption": caption, "parse_mode": "HTML"}
                    if keyboard:
                        data["reply_markup"] = json.dumps(keyboard, ensure_ascii=False)
                    _tg_rate_acquire()
                    r = requests.post(
                        f"https://api.telegram.org/bot{token}/sendPhoto",
                        data=data,
                        files={"photo": (os.path.basename(path), f, "image/jpeg")},
                        timeout=(3, 8),
                    )
                if getattr(r, "status_code", 0) == 200:
                    try:
                        _ph = (((r.json() or {}).get("result") or {}).get("photo") or [])
                        if _ph:
                            _BANNER_FILE_ID = _ph[-1].get("file_id")
                    except Exception:
                        pass
                    return
                logger.warning(f"[用户命令] 图片面板 HTTP {getattr(r, 'status_code', '?')}，退回其他方式")
            except Exception as e:
                logger.warning(f"[用户命令] 图片面板发送异常，退回其他方式: {e}")
    if platform == "tg" and _banner_path() and hasattr(bot, "send_photo"):
        try:
            with open(_banner_path(), "rb") as f:
                bot.send_photo(cid, f, caption, parse_mode="HTML", reply_markup=keyboard, platform=platform)
            return
        except Exception as e:
            logger.warning(f"[用户命令] 图片面板发送失败，退回文本: {e}")
    _say(bot, cid, caption, platform, keyboard)


def _btn(text: str, data: str) -> dict:
    return {"text": text, "callback_data": data}


def _view_btn(text: str, url: str) -> dict:
    return {"text": text, "url": url}


# 会员端网页版用户中心（Bot 主菜单底部按钮直达）
# 用户中心地址：默认走 10309，可用环境变量 USER_CENTER_URL 覆盖；
# 也可在 config.json 的 pulse_url 里配置，优先于默认值。
def _user_center_url() -> str:
    env_url = (os.getenv("USER_CENTER_URL") or "").strip()
    if env_url:
        return env_url.rstrip("/")
    try:
        from app.core.config import cfg as _cfg
        conf_url = (_cfg.get("pulse_url", "") or "").strip()
        if conf_url:
            return conf_url.rstrip("/")
    except Exception:
        pass
    return "http://mibn.mlhyy.top:10309"


def _src_switch_row(b) -> list:
    """「常规 / 追新」切换按钮行。

    只有通用账号（常规 + 追新两台都有）才显示切换按钮；单台账号只展示自己
    这台的数据，不显示另一台也不提供切换。追新未配置或未绑定：不显示。
    回调带 :home 表示留在主菜单原地刷新。
    """
    if not b or not _em2_on():
        return []
    if _src_of(b) != "both":
        return []
    cur = _bind_which(b)
    return [[
        _btn(("✅ " if cur == 1 else "") + "常规", "p_src:1:home"),
        _btn(("✅ " if cur == 2 else "") + "追新", "p_src:2:home"),
    ]]


def _start_kb(cid, bound=None) -> dict:
    """主面板按钮：未注册 / 已注册两套，对齐 Sakura_embyboss 的 judge_start_ikb。"""
    _b = None
    if bound is None:
        _b = get_binding(cid)
        bound = bool(_b)
    else:
        _b = get_binding(cid) if bound else None

    if bound:
        # 主面板按用户要求对齐参考 Bot（每日签到/个人中心/求片/媒体库/改密/状态/播放/统计/网页版）；
        # 积分商城、到期提醒、续期码续期、解绑账号不放到主菜单。
        rows = [
            [("✅ 每日签到", "u_checkin"), ("👤 个人中心", "p_members")],
            [("🎬 求片", "p_req_new"), ("📋 我的求片", "u_requests")],
            [("📊 媒体库统计", "u_count"), ("📁 播放记录", "u_devices")],
            [("🔐 修改密码", "p_pass"), ("🖊 服务器状态", "u_status")],
        ]
    else:
        # 未绑定的人只留「注册 / 绑定 / 帮助」：兑换商店要扣币、状态页线路要身份，
        # 放在这里点了必然失败，属于无效按钮。
        # 注册入口权限：「创建账户」始终展示；未开放普通注册时点击由后端 _flow_create
        # 拒绝并提示统一文案，凭邀请码的「使用注册码」始终可用。
        rows = []
        # 群内已领取的定向赠予资格：在私聊主面板置顶给出完成注册入口
        try:
            _g = _gift_claimed_for(cid)
        except Exception:
            _g = None
        if _g:
            rows.append([("🎁 使用赠予资格注册", f"u_gift:{_g['token']}")])
        rows += [
            [("🎟 使用注册码", "u_reg_code"), ("👑 创建账户", "u_create")],
            [("🔍 绑定TG", "u_bind_help")],
        ]
    kb_rows = [[_btn(b[0], b[1]) if isinstance(b, tuple) else b for b in r] for r in rows]
    if bound:
        kb_rows.extend(_src_switch_row(_b))
        kb_rows.append([_btn("📮 工单", "u_ticket")])
        kb_rows.append([_view_btn("🌐 网页版用户中心", _user_center_url())])
    if _can_manage(cid):
        kb_rows.append([_btn("👮 管理菜单", "p_admin")])
    return {"inline_keyboard": kb_rows}


def _menu(user_name: str = "", bound: bool = True, cid=None) -> dict:
    """兼容旧签名。真实分支以库里绑定记录为准，bound 仅在拿不到 cid 时兜底。"""
    if cid is None:
        return _start_kb("0", bound=bound)
    return _start_kb(cid)


def _emby_headers(which=None) -> dict:
    w = _ctx_which() if which is None else (2 if str(which) == "2" else 1)
    key = ""
    if w == 2:
        try:
            from app.core import emby_multi as _em
            key = _em.raw_host_key(2)[1]
        except Exception:
            key = ""
    else:
        key = cfg.get("emby_api_key") or ""
    return {"X-Emby-Token": key}


def _emby_base(which=None) -> str:
    w = _ctx_which() if which is None else (2 if str(which) == "2" else 1)
    if w == 2:
        try:
            from app.core import emby_multi as _em
            return (_em.raw_host_key(2)[0] or "").rstrip("/")
        except Exception:
            return ""
    return (cfg.get("emby_host") or "").rstrip("/")


def _emby_auth(username: str, password: str, which=None):
    """用 Emby 账号密码验证身份（which：1=常规，2=追新；默认当前会话来源）。

    成功返回 User 字典，失败返回 None。
    """
    w = _ctx_which() if which is None else (2 if str(which) == "2" else 1)
    host = _emby_base(w)
    if not host:
        return None
    if w == 2:
        try:
            from app.core import emby_multi as _em
            if not _em.emby2_configured():
                return None
        except Exception:
            pass
    path = "/emby/Users/AuthenticateByName"
    try:
        st = str(cfg.get("server_type", "emby") or "emby").lower()
        if st == "jellyfin":
            path = "/Users/AuthenticateByName"
    except Exception:
        pass
    try:
        res = requests.post(
            f"{host}{path}",
            json={"Username": username, "Pw": password},
            headers={
                "X-Emby-Authorization": (
                    'MediaBrowser Client="EmbyPulse", Device="Telegram", '
                    'DeviceId="EmbyPulse-TG", Version="1.0.0"'
                )
            },
            timeout=6,
        )
        if res.status_code == 200:
            return res.json().get("User") or None
    except Exception as e:
        logger.warning(f"[用户命令] Emby 认证异常: {e}")
    return None


def _weak_pw_bind_note(uid, uname, cid, password) -> str:
    """绑定成功后的弱密码宽限处理：强密码清除记录，弱密码记录并返回提醒文案。"""
    try:
        from app.services import weak_pw_guard as _wpg
        ok, why = check_password(password, uname)
        if ok:
            _wpg.clear_weak(uid, "bind_strong_password")
            return ""
        rec = _wpg.record_weak_binding(uid, uname, cid, why=why)
        return "\n\n" + _wpg.warning_text(rec, why)
    except Exception as e:
        logger.warning(f"[弱密码管控] 绑定检查失败: {e}")
        return ""


def _require_bind(bot, cid, platform="tg") -> bool:
    """未绑定时给出提示并返回 False。"""
    b = get_binding(cid)
    if not b:
        _say(
            bot, cid,
            "🔒 <b>请先绑定账号</b>\n\n"
            "未绑定账号暂时不能使用该功能。\n"
            "点 <code>/start</code> 面板里的「🎟 使用注册码」「👑 创建账户」或「🔍 绑定TG」，\n"
            "也可以一条命令搞定：<code>/bind 用户名 密码</code>\n"
            "例：<code>/bind zhangsan 123456</code>\n\n"
            "绑定只需一次，密码仅用于验证，不会保存。",
            platform,
        )
        return False
    return True


# ==============================================================
# TG 强制加入频道/群验证
# ==============================================================
# 开启后，未加入全部指定频道/群的 TG 用户不能用 Bot（管理员豁免）。
# 配置项见 config.py 的 force_join_enable / force_join_chats。
_FJ_CACHE = {}       # cid -> (ts, state, missing_tuple, err)；state ∈ joined|not_joined|unknown|na
_FJ_RESOLVE = {}     # 原始 chat_id -> 解析成功的 chat_id
_FJ_REFRESHING = set()  # 正在后台刷新成员资格的 cid（单飞，避免并发重复打 Telegram）
_FJ_REFRESH_LOCK = threading.Lock()
_FJ_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="fj-probe")
_FJ_INFO = {}        # 原始 chat_id -> (ts, {"title","url"})
_FJ_OK_TTL = 300
_FJ_NO_TTL = 20
# 查询失败（unknown）同样按受限处理；缓存 30s 只为避免网络抖动时每条消息都
# 重新打一次 getChatMember（每次重试可耗 6~12s），手动「我已加入，验证」会
# 传 force=True 跳过缓存，不影响恢复。
_FJ_UNKNOWN_TTL = 30
_FJ_INFO_TTL = 3600
_FJ_INFO_FAIL_TTL = 600
_FJ_JOINED_STATUS = {"creator", "administrator", "member"}


def _fj_enabled() -> bool:
    try:
        e = cfg.get("force_join_enable", False)
    except Exception:
        e = False
    if isinstance(e, str):
        e = e.strip().lower() in ("1", "true", "yes", "on")
    if not e:
        return False
    return bool(_fj_chat_list())


def _fj_chat_list() -> list:
    """读取强制加入的频道/群列表，返回 [(显示名, 原始chat_id), ...]。"""
    try:
        raw = cfg.get("force_join_chats", None)
    except Exception:
        raw = None
    if raw is None or raw == "":
        raw = []
    out = []
    if isinstance(raw, str):
        raw = [x for x in re.split(r"[,\n;]+", raw) if str(x).strip()]
    for it in (raw or []):
        label, cid_val = "", ""
        if isinstance(it, (list, tuple)) and len(it) >= 2:
            label, cid_val = str(it[0]).strip(), str(it[1]).strip()
        else:
            s = str(it).strip()
            if not s:
                continue
            cid_val = s
            for sep in (":", "：", "|", " "):
                if sep in s:
                    a, b = s.split(sep, 1)
                    a, b = a.strip(), b.strip()
                    if b.lstrip("-").isdigit():
                        label, cid_val = a, b
                        break
        cid_val = str(cid_val).strip()
        if not cid_val.lstrip("-").isdigit():
            continue
        if cid_val in [x[1] for x in out]:
            continue
        out.append((label or cid_val, cid_val))
    return out


def _fj_candidates(raw: str) -> list:
    """频道/群纯数字 id 转 Bot API chat_id 候选（频道/超级群为 -100 前缀）。"""
    raw = str(raw or "").strip()
    if raw.startswith("-"):
        return [raw]
    return ["-100" + raw, "-" + raw, raw]


def _fj_status(chat_id, uid):
    """查单个频道/群的成员状态。返回 (True/False/None, 错误描述)。"""
    r, err = _tg_api_post("getChatMember", {"chat_id": chat_id, "user_id": uid},
                          timeout=(3, 6), retries=1)
    if err is not None or r is None:
        return None, f"net:{type(err).__name__ if err is not None else 'no_resp'}"
    try:
        j = r.json() if getattr(r, "content", b"") else {}
    except Exception:
        j = {}
    if not j.get("ok"):
        return None, str(j.get("description") or f"http_{getattr(r, 'status_code', '?')}")
    res = j.get("result") or {}
    st = str(res.get("status") or "").lower()
    if st in _FJ_JOINED_STATUS:
        return True, ""
    if st == "restricted":
        return bool(res.get("is_member")), ""
    return False, ""


def _fj_check3(cid, force=False):
    """检查用户是否已加入全部频道/群，三态返回 (state, missing, error)。

    state ∈ joined | not_joined | unknown | na
      · joined      已加入全部群/频道
      · not_joined  至少缺一个（明确查到了 status）
      · unknown     查询失败（网络/接口异常，或某个群查不通）—— 调用方必须按受限处理，绝不能当已加入
      · na          未启用强制加群 / 没配置群，成员资格这一项不启用
    """
    chats = _fj_chat_list()
    if not _fj_enabled() or not chats:
        return "na", [], ""
    key = str(cid)
    now = time.time()
    hit = _FJ_CACHE.get(key)
    if not force and hit:
        state0 = hit[1]
        ttl = _FJ_OK_TTL if state0 in ("joined", "na") else (
            _FJ_UNKNOWN_TTL if state0 == "unknown" else _FJ_NO_TTL)
        if now - hit[0] < ttl:
            return state0, list(hit[2]), hit[3]
        if state0 in ("joined", "na"):
            # stale-while-revalidate：已通过的缓存过期后先按旧结果放行，
            # 后台单飞重查成员身份。否则每 5 分钟过期后的第一条指令都要
            # 干等一轮 getChatMember（实测 ~0.8s），用户体感就是「隔一会儿卡一下」。
            with _FJ_REFRESH_LOCK:
                spawn = key not in _FJ_REFRESHING
                if spawn:
                    _FJ_REFRESHING.add(key)
            if spawn:
                def _bg_refresh(_cid=cid, _key=key):
                    try:
                        _fj_check3(_cid, force=True)
                    except Exception as _e:
                        logger.warning(f"[强制加群] 后台刷新成员失败 cid={_cid}: {_e}")
                    finally:
                        with _FJ_REFRESH_LOCK:
                            _FJ_REFRESHING.discard(_key)
                threading.Thread(target=_bg_refresh, daemon=True,
                                 name="fj-refresh").start()
            return state0, list(hit[2]), hit[3]
    try:
        uid = int(str(cid))
    except Exception:
        uid = str(cid)
    if not isinstance(uid, int) or uid <= 0:
        # 群/频道会话的 chat_id 是负数，不是用户 id：拿它当 user_id 去查
        # getChatMember 必然被 Telegram 拒绝（每次还要白等一轮网络超时）。
        # 这里直接按 unknown 处理（受限判定与原来一致），不打接口。
        state, missing, err = "unknown", [], "not_private_chat"
        _FJ_CACHE[key] = (now, state, tuple(missing), err)
        return state, missing, err
    def _probe_one(label, raw):
        """查一个群/频道：返回 (label, raw, True/False/None, 失败原因)。"""
        targets = [_FJ_RESOLVE[raw]] if raw in _FJ_RESOLVE else _fj_candidates(raw)
        for t in targets:
            ok, err = _fj_status(t, uid)
            if ok is None:
                low = (err or "").lower()
                if "chat not found" in low or "peer_id_invalid" in low or "invalid" in low:
                    continue   # 这个候选 id 不对，换下一个
                logger.warning(f"[强制加群] 查询成员失败 chat={t} uid={uid}: {err}")
                return label, raw, None, (err or "query_failed")
            if raw not in _FJ_RESOLVE:
                _FJ_RESOLVE[raw] = t
            return label, raw, ok, ""
        return label, raw, None, ""

    # 两个强制群/频道并行查询：串行时每次首检要等 N 个 getChatMember 往返（实测 ~0.8s）
    if len(chats) > 1:
        _futs = [_FJ_POOL.submit(_probe_one, label, raw) for label, raw in chats]
        _results = [f.result() for f in _futs]
    else:
        _results = [_probe_one(*chats[0])]
    missing = []
    had_fail = False
    fail_err = ""
    for label, raw, joined, _ferr in _results:
        if joined is None:
            had_fail = True
            if not fail_err:
                fail_err = _ferr or "query_failed"
            continue
        if joined is not True:
            missing.append((label, raw))
    if missing:
        state = "not_joined"          # 已明确查到「未加入」，即便另一个群查询失败也已确定受限
    elif had_fail:
        state = "unknown"             # 组内某个群查不通，不能当作已加入
    else:
        state = "joined"
    _FJ_CACHE[key] = (now, state, tuple(missing), fail_err)
    return state, missing, fail_err


def _fj_check(cid, force=False):
    """检查用户是否已加入全部频道/群。返回 (joined: bool, missing: [(显示名, 原始id)])。"""
    state, missing, _err = _fj_check3(cid, force=force)
    return (state in ("joined", "na")), list(missing)


def _fj_chat_info(raw: str):
    """取频道/群标题与加入链接（公开用户名或邀请链接），用于生成跳转按钮。"""
    now = time.time()
    hit = _FJ_INFO.get(raw)
    if hit and now - hit[0] < (hit[2]):
        return hit[1]
    info = {}
    targets = [_FJ_RESOLVE[raw]] if raw in _FJ_RESOLVE else _fj_candidates(raw)
    for t in targets:
        r, err = _tg_api_post("getChat", {"chat_id": t}, timeout=(3, 6), retries=1)
        if err is not None or r is None:
            continue
        try:
            j = r.json() if getattr(r, "content", b"") else {}
        except Exception:
            j = {}
        if not j.get("ok"):
            continue
        res = j.get("result") or {}
        title = str(res.get("title") or "").strip()
        url = ""
        if res.get("username"):
            url = f"https://t.me/{res['username']}"
        elif res.get("invite_link"):
            url = str(res["invite_link"])
        if not url:
            # 私有频道/群 getChat 拿不到用户名时，允许配置表里手工指定加入链接
            try:
                _links = cfg.get("force_join_links", {}) or {}
                if isinstance(_links, dict):
                    url = str(_links.get(raw) or _links.get(str(raw)) or "")
                elif isinstance(_links, str):
                    for _part in re.split(r"[,\n;]+", _links):
                        if ":" in _part:
                            _k, _v = _part.split(":", 1)
                            if _k.strip() == raw and _v.strip().startswith("http"):
                                url = _v.strip()
                                break
            except Exception:
                url = ""
        info = {"title": title, "url": url}
        _FJ_RESOLVE[raw] = t
        break
    if info:
        _FJ_INFO[raw] = (now, info, _FJ_INFO_TTL)
    else:
        _FJ_INFO[raw] = (now, {}, _FJ_INFO_FAIL_TTL)
    return info


def _fj_card(bot, cid, platform="tg", missing=None):
    """未加入时的引导卡片：列出频道/群 + 跳转按钮 + 「我已加入，验证」按钮。"""
    chats = _fj_chat_list()
    lines = [
        "📢 <b>请先加入以下频道 / 群</b>",
        "",
        "本 Bot 仅对已加入的用户开放，加入后点下方「✅ 我已加入，验证」即可继续使用。",
        "",
    ]
    rows = []
    for label, raw in chats:
        info = _fj_chat_info(raw) or {}
        title = info.get("title") or label
        lines.append(f"• {_e(title)}")
        if info.get("url"):
            rows.append([_view_btn(f"➡️ 加入 {title}", info["url"])])
    if missing:
        names = "、".join(_e(lb) for lb, _ in missing)
        lines += ["", f"⚠️ 尚未加入：{names}"]
    lines += ["", "加入后请点下方按钮验证。"]
    rows.append([_btn("✅ 我已加入，验证", "u_fj_check")])
    _say(bot, cid, "\n".join(lines), platform, {"inline_keyboard": rows})


def _require_join(bot, cid, platform="tg", force=False, cmd="") -> bool:
    """统一门禁（成员资格 + 安全码双重校验）：通过返回 True；受限则发对应引导并返回 False。

    实现见 app/services/user_gate.py：成员资格只按指定群/频道成员身份判定，
    安全码必须已设置；任一项查询失败一律按受限处理（fail-closed）。
    """
    if platform != "tg":
        return True
    try:
        from app.services import user_gate as _ug
        return _ug.enforce(bot, cid, platform, force=force, cmd=cmd)
    except Exception as e:
        # 门禁自身异常也绝不能放行
        logger.warning(f"[强制加群] 门禁校验异常，按受限处理 cid={cid}: {e}")
        return False


# ==============================================================
# 账号信息
# ==============================================================

def _user_row(user_id):
    try:
        return query_db("SELECT * FROM users_meta WHERE user_id = ?", (user_id,), one=True)
    except Exception:
        return None


def _expire_info(user_id) -> tuple:
    """返回 (到期日字符串, 剩余天数或 None, 是否已过期)。到期时间账号共享。"""
    row = _user_row(_shared_key(user_id))
    if not row:
        return ("未设置", None, False)
    exp = row["expire_date"] if "expire_date" in row.keys() else None
    if not exp:
        return ("未设置（长期）", None, False)
    try:
        d = datetime.datetime.strptime(str(exp)[:10], "%Y-%m-%d").date()
        left = (d - datetime.date.today()).days
        return (str(exp)[:10], left, left < 0)
    except Exception:
        return (str(exp)[:19], None, False)


def _expire_display(user_id) -> str:
    """与个人中心/后台一致的到期时间文案。

    直接展示 users_meta.expire_date 原值（不截断日期后的时间），
    空白或 2099/3000/永久 与网页个人中心一样显示「永久有效」。
    """
    row = _user_row(_shared_key(user_id))
    raw = ""
    if row and "expire_date" in row.keys():
        raw = str(row["expire_date"] or "").strip()
    if not raw or any(k in raw for k in ("2099", "3000", "永久")):
        return "永久有效"
    return raw


# ==============================================================
# 观看统计（读 Emby user_usage_stats 插件；插件不可用时静默降级）
# ==============================================================

def _usage_query(sql: str, which=None):
    """执行一条 PlaybackActivity 自定义查询。插件不可用返回 None。"""
    w = _ctx_which() if which is None else (2 if str(which) == "2" else 1)
    host, key = _emby_base(w), _emby_headers(w).get("X-Emby-Token") or ""
    if not host or not key:
        return None
    try:
        res = requests.post(
            f"{host}/emby/user_usage_stats/submit_custom_query",
            headers={"X-Emby-Token": key},
            json={"CustomQueryString": sql},
            timeout=12,
        )
        if res.status_code != 200:
            return None
        return res.json().get("results") or []
    except Exception as e:
        logger.warning(f"[用户命令] 播放统计查询失败: {e}")
        return None


def _safe_uid(uid) -> bool:
    """拼进 SQL 前校验 user_id：只允许十六进制与短横线。"""
    s = str(uid or "")
    if not 8 <= len(s) <= 40:
        return False
    return all(c in "0123456789abcdefABCDEF-" for c in s)


def _parse_ts(s):
    """PlaybackActivity.DateCreated 是 Emby 服务器本地时间（CST），不是 UTC。"""
    if not s:
        return None
    txt = str(s).strip().replace("T", " ")[:19]
    try:
        return datetime.datetime.strptime(txt, "%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def _rel(s) -> str:
    """本地时间 → 中文相对时间。"""
    dt = _parse_ts(s)
    if not dt:
        return "未知"
    delta = (datetime.datetime.now() - dt).total_seconds()
    if delta < 0:
        delta = 0
    if delta < 60:
        return "刚刚"
    if delta < 3600:
        return f"{int(delta // 60)} 分钟前"
    if delta < 86400:
        return f"{int(delta // 3600)} 小时前"
    days = int(delta // 86400)
    if days < 31:
        return f"{days} 天前"
    return dt.strftime("%Y-%m-%d")


def _rel_utc(s) -> str:
    """/emby/Devices 的 DateLastActivity 是 UTC ISO，需转本地再算。"""
    if not s:
        return "未知"
    txt = str(s).strip().replace("T", " ")[:19]
    try:
        dt = datetime.datetime.strptime(txt, "%Y-%m-%d %H:%M:%S")
        dt = dt.replace(tzinfo=datetime.timezone.utc).astimezone()
        return _rel(dt.strftime("%Y-%m-%d %H:%M:%S"))
    except Exception:
        return "未知"


def _fmt_dur(seconds) -> str:
    try:
        m = int(float(seconds or 0) // 60)
    except Exception:
        return "0 分钟"
    if m < 60:
        return f"{m} 分钟"
    return f"{m // 60} 小时 {m % 60} 分"


# ─────────────────────────────────────────────────────────────
# 设备识别
#
# Emby 上报的 DeviceName 有五种写法混在一起：
#   1) 系统名      Windows / Android / HarmonyOS / iOS / Apple TV
#   2) 电脑主机名  PC-20261110NMVN / DESKTOP-xxx / WIN-xxx / LAPTOP-xxx
#   3) 入网型号    MRT-AL10 / DBY2-W00 / PEHM00 / 24129PN74C / OPD2401
#   4) 安卓代号    fuxi / houji / popsicle / pipa / elish（部分客户端只报 ro.product.device）
#   5) 商品名      nova 14 Ultra / HUAWEI Pura X / 荣耀 Magic7 Pro
#
# 判定只看 DeviceName。ClientName 是「播放器」（HosPlayer / Fravo / Streama…），
# 它跟设备是什么完全没有关系——两台不同手机都装 HosPlayer 不代表是同一台。
# 唯一例外：设备名是一个认不出含义的主机名时，用客户端自报的平台（…Windows）兜底，
# 因为那时除了「这台机器自己说它是 Windows」没有任何别的信息可用。
# ─────────────────────────────────────────────────────────────

# 入网型号 → (品牌, 系统, 商品名, 类型)。逐个按官网 / 工信部入网信息 / GSMArena 核对过。
# 铁律：-AN00 / -W00 / -AL00 这类后缀华为和荣耀**共用**（MEP-AN00 是荣耀 500 Pro、
# MRT-AL10 是华为 nova 14 Ultra），绝不能靠后缀推品牌；表里没有的一律不猜。
_MODEL_DB = {
    # 华为（鸿蒙）
    "MRT-AL10":   ("HUAWEI",   "HarmonyOS", "nova 14 Ultra",       "手机"),
    "DBY2-W00":   ("HUAWEI",   "HarmonyOS", "MatePad Air 11.5",    "平板"),
    "ALN-AL00":   ("HUAWEI",   "HarmonyOS", "Mate 60 Pro",         "手机"),
    "ALN-AL10":   ("HUAWEI",   "HarmonyOS", "Mate 60 Pro+",        "手机"),
    "BRA-AL00":   ("HUAWEI",   "HarmonyOS", "Mate 60",             "手机"),
    "HOP-AL10":   ("HUAWEI",   "HarmonyOS", "Pura X Max",          "手机"),
    "DBR-W10":    ("HUAWEI",   "HarmonyOS", "MatePad 11 2023",     "平板"),
    "DBY-W09":    ("HUAWEI",   "HarmonyOS", "MatePad 11",          "平板"),
    "AST-W30":    ("HUAWEI",   "HarmonyOS", "MatePad Air Z 悦享款", "平板"),
    "LIO-AN00M":  ("HUAWEI",   "HarmonyOS", "Mate 30 Pro",         "手机"),
    # 荣耀（MagicOS / 安卓）
    "MEP-AN00":   ("HONOR",    "Android",   "500 Pro",             "手机"),
    "YLP-W00":    ("HONOR",    "Android",   "MagicPad3 Pro 13.3",  "平板"),
    "PTP-AN10":   ("HONOR",    "Android",   "Magic7 Pro",          "手机"),
    "PGT-AN10":   ("HONOR",    "Android",   "Magic5 Pro",          "手机"),
    "ROD-W09":    ("HONOR",    "Android",   "平板 9 Pro / V8 Pro",  "平板"),
    "CDY-AN90":   ("HONOR",    "Android",   "30S",                 "手机"),
    "MAA-AN10":   ("HONOR",    "Android",   "100 Pro",             "手机"),
    "BRT-AN00":   ("HONOR",    "Android",   "WIN RT2",             "手机"),
    # OPPO / 一加（安卓）
    "PEHM00":     ("OPPO",     "Android",   "A93",                 "手机"),
    "PFJM10":     ("OPPO",     "Android",   "Reno7",               "手机"),
    "OPD2401":    ("OPPO",     "Android",   "Pad 3 Pro",           "平板"),
    "PKX110":     ("OnePlus",  "Android",   "13T",                 "手机"),
    "PLZ110":     ("OnePlus",  "Android",   "15T",                 "手机"),
    "PLK110":     ("OnePlus",  "Android",   "15",                  "手机"),
    "PJZ110":     ("OnePlus",  "Android",   "13",                  "手机"),
    # vivo / iQOO（安卓）
    "V2366GA":    ("vivo",     "Android",   "X100 Ultra",          "手机"),
    "V2405A":     ("vivo",     "Android",   "",                    "手机"),
    "PA2170":     ("vivo",     "Android",   "Pad",                 "平板"),
    "PA2473":     ("vivo",     "Android",   "Pad3 Pro",            "平板"),
    "PA2671":     ("vivo",     "Android",   "Pad6 Pro",            "平板"),
    "DPD2329":    ("iQOO",     "Android",   "Pad2 Pro",            "平板"),
    # 小米 / Redmi（安卓）
    "24129PN74C": ("Xiaomi",   "Android",   "15",                  "手机"),
    "2410DPN6CC": ("Xiaomi",   "Android",   "15 Pro",              "手机"),
    "2509FPN0BC": ("Xiaomi",   "Android",   "17 Pro Max",          "手机"),
    "M098FE":     ("Redmi",    "Android",   "K100 Pro Max",        "手机"),
    "M2011K2C":   ("Xiaomi",   "Android",   "11",                  "手机"),
    "M2102K1AC":  ("Xiaomi",   "Android",   "11 Ultra",            "手机"),
    "M2012K11AC": ("Redmi",    "Android",   "K40",                 "手机"),
    "M656BA":     ("Xiaomi",   "Android",   "Pad 9",               "平板"),
    # 摩托罗拉 / TCL / 索尼
    "XT2551-3":   ("motorola", "Android",   "razr 60 Ultra",       "手机"),
    "T803D":      ("TCL",      "Android",   "50 Pro NXTPAPER",     "手机"),
    "XQ-CQ72":    ("Sony",     "Android",   "Xperia 1 V",          "手机"),
    # 电视 / 盒子
    "LOK-350":    ("HONOR",    "HarmonyOS", "智慧屏 X1",           "电视"),
    "DBBOX5C":    ("当贝",      "Android",   "超级盒子 MAX1",       "盒子"),
}

# 同一个设备的两种上报写法（商品名 / 系列名 → 型号），否则会拆成两条
_MODEL_ALIAS = {
    "nova 14 ultra": "MRT-AL10",
    "mate 60 pro": "ALN-AL00",
    "mate 30 pro": "LIO-AN00M",
    "荣耀 magic7 pro": "PTP-AN10",
    "honor magic7 pro": "PTP-AN10",
    "荣耀 magic5 pro": "PGT-AN10",
    "荣耀 500 pro": "MEP-AN00",
    "honor 500 pro": "MEP-AN00",
    "荣耀 magicpad3 pro": "YLP-W00",
}

# 安卓代号（ro.product.device）→ 真实机型。部分客户端只上报代号，不上报型号。
# 来源：HyperOS 机型代号表 / 各代发布会资料，逐个核对。
_CODENAME_DB = {
    # 小米数字系列
    "fuxi":      ("小米 13",       "手机"),
    "nuwa":      ("小米 13 Pro",   "手机"),
    "ishtar":    ("小米 13 Ultra", "手机"),
    "houji":     ("小米 14",       "手机"),
    "shennong":  ("小米 14 Pro",   "手机"),
    "aurora":    ("小米 14 Ultra", "手机"),
    "haotian":   ("小米 15 Pro",   "手机"),
    "popsicle":  ("小米 17 Pro Max", "手机"),
    # 小米平板
    "elish":     ("小米平板 5 Pro",      "平板"),
    "pipa":      ("小米平板 6",          "平板"),
    "violin":    ("小米平板 7S Pro 12.5", "平板"),
    "piano":     ("小米平板 8 Pro",      "平板"),
    "yupei":     ("小米平板 8 / 9",      "平板"),
    # Redmi K 系列（画家命名）
    "mondrian":  ("Redmi K60",       "手机"),
    "socrates":  ("Redmi K60 Pro",   "手机"),
    "vermeer":   ("Redmi K70",       "手机"),
    "rothko":    ("Redmi K70 Ultra", "手机"),
    # Google Pixel
    "tegu":      ("Google Pixel 9a",   "手机"),
    "tegu_beta": ("Google Pixel 9a",   "手机"),
    "cheetah":   ("Google Pixel 7 Pro", "手机"),
    "husky":     ("Google Pixel 8 Pro", "手机"),
    "shiba":     ("Google Pixel 8",     "手机"),
}

# 没有型号、只有名字的（老机型 / 盒子 / 模拟器）
_NAME_RULES = [
    ("simulator",        "ios",        "iPhone"),
    ("mi 10 pro",        "MI10PRO",    "小米 10 Pro"),
    ("mi 10",            "MI10",       "小米 10"),
    ("pad 6",            "MIPAD6",     "小米平板 6"),
    ("oneplus7pro",      "ONEPLUS7PRO", "一加 7 Pro"),
    ("oneplus 7 pro",    "ONEPLUS7PRO", "一加 7 Pro"),
    ("hd1900",           "HD1900",     "一加 7T"),
    ("hk1 box",          "tv:box",     "电视盒子"),
    ("ciot s905l3b",     "tv:box",     "电视盒子"),
    ("aml",              "tv:box",     "电视盒子"),
    ("t982",             "tv:box",     "电视盒子"),
    ("chromecast",       "tv:google",  "谷歌电视棒"),
    ("pixel",            "PIXEL",      "Google Pixel"),
    ("huawei pura x",    "PURAX",      "华为 Pura X"),
    ("meizu 21",         "MEIZU21",    "魅族 21"),
]

_BRAND_CN = {
    "HUAWEI": "华为", "HONOR": "荣耀", "Xiaomi": "小米", "Redmi": "红米",
    "OPPO": "OPPO", "OnePlus": "一加", "vivo": "vivo", "iQOO": "iQOO",
    "realme": "realme", "Samsung": "三星", "Lenovo": "联想", "Meizu": "魅族",
    "Sony": "索尼", "TCL": "TCL", "motorola": "摩托罗拉", "当贝": "当贝",
    "Google": "谷歌",
}

_VENDORS = {
    "huawei", "honor", "xiaomi", "redmi", "oppo", "vivo", "oneplus", "iqoo", "meizu",
    "samsung", "sony", "tcl", "hisense", "realme", "motorola", "nokia", "lenovo",
}

# 电视 / 盒子 / 投影：必须带 tv / bravia 等特征才判，避免索尼手机被当成电视
_TV_BRANDS = [
    ("mitv", "小米电视"), ("xiaomi", "小米电视"), ("tcl", "TCL 电视"),
    ("hisense", "海信电视"), ("vidaa", "海信电视"), ("bravia", "索尼电视"),
    ("sony", "索尼电视"), ("zidoo", "芝杜播放器"), ("jmgo", "坚果投影"),
    ("amlogic", "电视盒子"), ("hk1rbox", "电视盒子"), ("haier", "海尔电视"),
    ("phicomm", "斐讯电视"), ("toshiba", "东芝电视"), ("sharp", "夏普电视"),
]

_BRAND_KEY = {
    "HUAWEI": "HUAWEI", "HONOR": "HONOR", "XIAOMI": "Xiaomi", "REDMI": "Redmi",
    "VIVO": "vivo", "OPPO": "OPPO", "ONEPLUS": "OnePlus", "IQOO": "iQOO",
    "SAMSUNG": "Samsung", "LENOVO": "Lenovo", "MEIZU": "Meizu", "REALME": "realme",
    "SONY": "Sony", "TCL": "TCL", "MOTOROLA": "motorola",
}

_BRAND_PREFIX_RE = r"^(HUAWEI|HONOR|XIAOMI|REDMI|VIVO|OPPO|ONEPLUS|IQOO|SAMSUNG|LENOVO|MEIZU|REALME|SONY|TCL|MOTOROLA)[-_ ]?"


def _model_code(raw: str) -> str:
    """从设备名里抽出型号；命中型号库返回库里的键，否则返回空串。"""
    s = re.sub(r"[\s_]+", " ", str(raw or "").strip()).upper()
    for tok in s.split(" "):
        if tok in _MODEL_DB:
            return tok
    t = re.sub(_BRAND_PREFIX_RE, "", s)
    if t in _MODEL_DB:
        return t
    return ""


def _guess_by_pattern(code: str) -> str:
    """型号库没收录时，只按命名规则给到「品牌」这一层，绝不编具体机型。"""
    if re.match(r"^2\d{3}[0-9A-Z]{3,}$", code):      # 24xxxxxx / 2509FPN0BC / M2011K2C 之外的小米编号
        return "Xiaomi"
    if re.match(r"^M\d{4}[A-Z]\d[A-Z0-9]{2,3}$", code):  # M2011K2C / M2102K1AC / M2105K81AC
        return "Xiaomi"
    if re.match(r"^OPD\d{4}$", code):                 # OPPO Pad
        return "OPPO"
    if re.match(r"^DPD\d{4}$", code):                 # vivo / iQOO Pad
        return "vivo"
    if re.match(r"^V\d{4}[A-Z]{1,2}$", code):          # vivo 手机 V2405A / V2339FA
        return "vivo"
    if re.match(r"^PD\d{4}", code) or code.startswith("IQOO"):
        return "vivo"
    if re.match(r"^P[A-Z]{3}\d{2}$", code) or re.match(r"^P[A-Z]{2}\d{2,3}$", code):
        return "OnePlus/OPPO"
    if code.startswith("RMX"):
        return "realme"
    if code.startswith("SM-"):
        return "Samsung"
    if code.startswith("TB") or code.startswith("LENOVO"):
        return "Lenovo"
    if code.startswith("XT") and re.match(r"^XT\d{4}", code):
        return "motorola"
    # 华为 / 荣耀共用命名空间（-AN00 / -AL00 / -W00 …），只标到「华为/荣耀」，不猜具体哪家
    if re.match(r"^[A-Z]{3,4}-(AL|AN|TL|AW|W)\d{2}[A-Z]?$", code):
        return "CN"
    return ""


def _device_ident(device: str, client: str = ""):
    """把 Emby 上报的设备名归一成 (归并键, 展示名)。client 只在最后兜底时用到。"""
    raw = str(device or "").strip()
    d = raw.lower().replace("_", " ").strip()
    if not d:
        return "", "未知设备"

    # ① 电脑 / 苹果 / 通用系统名
    if ("windows" in d or "windesktop" in d
            or re.match(r"^(pc|desktop|laptop|win)[- ]", d)
            or d in ("win32", "win64", "pc", "desktop", "computer", "laptop")):
        return "windows", "Windows"
    if "apple tv" in d or d.startswith("appletv"):
        return "appletv", "Apple TV"
    if d.startswith(("iphone", "ipod")):
        return "ios", "iPhone"
    if d.startswith("ipad"):
        return "ipad", "iPad"
    if d.startswith(("ios", "ipados")):     # 有些客户端直接把系统名当设备名
        return "apple", "苹果设备"
    if d.startswith("mac") or "macbook" in d or "imac" in d or "mac mini" in d:
        return "macos", "macOS"

    # ② 电视 / 盒子 / 投影
    if ("tv" in d or "bravia" in d or "投影" in d or "盒子" in d
            or re.match(r"^kd-\d", d) or re.search(r"mt[59]\d{3}", d)):
        if "android tv" in d or "androidtv" in d or "googletv" in d or "google tv" in d:
            return "androidtv", "安卓电视"
        if re.match(r"^kd-\d", d):
            return "tv:sony", "索尼电视"
        if re.search(r"mt[59]\d{3}", d) and "tcl" in d:
            return "tv:tcl", "TCL 电视"
        for kw, label in _TV_BRANDS:
            if kw in d:
                return "tv:" + kw, label
        return "tv:generic", "电视"

    # ③ 型号库精确匹配
    code = _model_code(raw)
    if code:
        brand, _os, prod, _kind = _MODEL_DB[code]
        cn = _BRAND_CN.get(brand, brand)
        return code, (f"{cn} {prod}".strip() if prod else f"{cn} {code}")

    # ④ 商品名 → 型号
    for alias, code2 in _MODEL_ALIAS.items():
        if alias in d:
            brand, _os, prod, _kind = _MODEL_DB[code2]
            cn = _BRAND_CN.get(brand, brand)
            return code2, f"{cn} {prod}".strip()

    # ⑤ 只有名字的老机型 / 盒子 / 模拟器
    for kw, key, label in _NAME_RULES:
        if kw in d:
            return key, label

    # ⑥ 安卓代号（必须整名匹配，避免 moyu-win 命中 moyu）
    for token in [d] + d.split():
        if token in _CODENAME_DB:
            name, _kind = _CODENAME_DB[token]
            return "code:" + token, name

    # ⑦ 通用系统名（没有型号可用）
    if "harmony" in d or d in ("hos", "harmonyos"):
        return "harmonyos", "鸿蒙设备"
    if "android" in d or d in ("arm64", "aarch64", "linux", "unknown"):
        return "android", "安卓设备"

    # ⑧ 型号命名规则 → 只标品牌
    up = re.sub(_BRAND_PREFIX_RE, "", raw.strip().upper())
    guess = _guess_by_pattern(up)
    if guess:
        m = re.match(_BRAND_PREFIX_RE, raw.strip().upper())
        cn = ""
        if m:
            # 设备名自己写了品牌前缀（OPPO- / Xiaomi- / HUAWEI-），以它为准
            cn = _BRAND_CN.get(_BRAND_KEY.get(m.group(1), ""), "")
        if not cn:
            cn = {"OnePlus/OPPO": "OPPO/一加", "CN": "华为/荣耀"}.get(guess) or _BRAND_CN.get(guess, guess)
        if re.match(r"^(OPD|DPD)\d{4}$", up):
            return up, f"{cn} 平板 {up}"
        return up, f"{cn} {up}"

    # ⑨ 只有品牌（HUAWEI / Xiaomi）
    for t in re.split(r"[\s\-]+", d):
        if t in _VENDORS:
            cn = _BRAND_CN.get(t.upper()) or _BRAND_CN.get(t.capitalize(), t)
            return "brand:" + t, f"{cn}设备（未上报型号）"

    # ⑩ 认不出的主机名：客户端自己声明了 Windows 才敢标（这是唯一的信息来源）
    if "windows" in str(client or "").lower():
        return "winpc:" + d, f"Windows 电脑（{raw}）"

    return d, raw


def _os_family(device: str, client: str = "") -> str:
    """兼容旧调用：只要展示名。"""
    return _device_ident(device, client)[1]


# 系统分类：列表按这个顺序分组，认不出的一律进「其他」，不硬塞到安卓里
_OS_META = {
    "android": ("安卓", "🤖"),
    "harmony": ("鸿蒙", "🟢"),
    "apple":   ("苹果", "🍎"),
    "windows": ("Windows", "🪟"),
    "macos":   ("macOS", "🖥"),
    "tv":      ("电视 / 盒子", "📺"),
    "other":   ("其他", "❔"),
}
_OS_RANK = {k: i for i, k in enumerate(
    ["android", "harmony", "apple", "windows", "macos", "tv", "other"])}

# 型号库里的系统值 → 分类键
_OS_BY_DB = {
    "Android": "android", "HarmonyOS": "harmony", "MagicOS": "android",
    "iOS": "apple", "iPadOS": "apple", "tvOS": "tv", "Windows": "windows",
    "macOS": "macos",
}


def _device_os(device: str, client: str = "") -> str:
    """设备属于哪类系统（分类键）。口径与 _device_ident 一致：只看 DeviceName。"""
    raw = str(device or "").strip()
    d = raw.lower().replace("_", " ").strip()
    if not d:
        return "other"

    # ① 电视 / 盒子 / 投影（必须最先判）
    #    Android TV / AndroidTV / Apple TV / MiTV 都属于「电视端」，
    #    旧逻辑先命中 "android" / "apple"，面板上会拆成
    #    「Android TV、AndroidTV、Android」三条重复项。
    if ("android tv" in d or "androidtv" in d
            or "google tv" in d or "googletv" in d
            or "apple tv" in d or d.startswith("appletv")
            or "mitv" in d or "bravia" in d or d.startswith("kd-")
            or "fire tv" in d or "firetv" in d or "tv box" in d or "tvbox" in d
            or "smart tv" in d or "webos" in d or "tizen" in d or "roku" in d
            or "shield" in d or "投影" in d or "盒子" in d or "电视" in d
            or d == "tv" or d.startswith("tv ") or "tv" in d
            or re.search(r"mt[59]\d{3}", d)):
        return "tv"

    # ② 通用系统名 / 电脑主机名 / 苹果 / 鸿蒙 / 安卓
    if ("windows" in d or "windesktop" in d
            or re.match(r"^(pc|desktop|laptop|win)[- ]", d)
            or d in ("win32", "win64", "pc", "desktop", "computer", "laptop")):
        return "windows"
    if d.startswith("mac") or "macbook" in d or "imac" in d or "mac mini" in d:
        return "macos"
    if d.startswith(("iphone", "ipod", "ipad")):
        return "apple"
    if d.startswith(("ios", "ipados")):
        return "apple"
    if "harmony" in d or d in ("hos", "harmonyos"):
        return "harmony"
    if "android" in d or d in ("arm64", "aarch64", "linux", "unknown"):
        return "android"

    # ③ 型号库 / 商品名别名
    code = _model_code(raw)
    if not code:
        for alias, c2 in _MODEL_ALIAS.items():
            if alias in d:
                code = c2
                break
    if code:
        _brand, os_, _prod, kind = _MODEL_DB[code]
        if kind in ("电视", "盒子"):
            return "tv"
        return _OS_BY_DB.get(os_, "android")

    # ④ 只有名字的老机型 / 盒子 / 模拟器
    for kw, key, _label in _NAME_RULES:
        if kw in d:
            if key == "ios":
                return "apple"
            if key.startswith("tv:"):
                return "tv"
            return "android"

    # ⑤ 安卓代号
    for token in [d] + d.split():
        if token in _CODENAME_DB:
            return "android"

    # ⑥ 只报了品牌
    for t in re.split(r"[\s\-]+", d):
        if t in _VENDORS:
            return "harmony" if t == "huawei" else "android"

    # ⑦ 命名规则只能到品牌这一层：安卓系品牌直接归类，
    #    -AN00 / -AL00 这类华为荣耀共用后缀的不猜，留给「其他」
    guess = _guess_by_pattern(re.sub(_BRAND_PREFIX_RE, "", raw.strip().upper()))
    if guess == "HUAWEI":
        return "harmony"
    if guess and guess != "CN":
        return "android"

    # ⑧ 认不出的主机名：客户端自己说 Windows 才算，其余归「其他」
    if "windows" in str(client or "").lower():
        return "windows"
    return "other"


_DEVICES_CACHE = {}
_DEVICES_TTL = 120.0
_DEVICES_LOCK = threading.Lock()
_DEVICES_LOADING = {}   # which -> Event：缓存过期时只允许一个线程回源，其余等它


def _emby_devices_items(force: bool = False, which=None) -> list:
    """Emby /emby/Devices 全量（2193 台，约 3.4s）：TTL 缓存 + 失效时单飞回源。

    两台 Emby 各存一份缓存（key=来源 1/2），互不覆盖。
    原先锁外请求会让并发用户同时回源（N 个用户 = N 次 3.4s 上游请求），
    缓存一过期就整批卡住；现在只放一个线程去取，其余等它写回缓存后直接复用。
    """
    w = _ctx_which() if which is None else (2 if str(which) == "2" else 1)
    now = time.time()
    with _DEVICES_LOCK:
        slot = _DEVICES_CACHE.get(w) or {}
        cached = slot.get("items")
        if not force and cached is not None and now - slot.get("at", 0.0) < _DEVICES_TTL:
            return cached
        ev = _DEVICES_LOADING.get(w)
        if ev is None:
            ev = threading.Event()
            _DEVICES_LOADING[w] = ev
            owner = True
        else:
            owner = False
    if not owner:
        try:
            ev.wait(timeout=16.0)
        except Exception:
            pass
        with _DEVICES_LOCK:
            slot = _DEVICES_CACHE.get(w) or {}
            return slot.get("items") or cached or []
    try:
        res = requests.get(f"{_emby_base(w)}/emby/Devices", headers=_emby_headers(w), timeout=15)
        items = (res.json() or {}).get("Items") or []
        if items:
            with _DEVICES_LOCK:
                _DEVICES_CACHE[w] = {"items": items, "at": time.time()}
            return items
        return cached or []
    except Exception as e:
        logger.warning(f"[用户命令] 设备表获取失败({SRC_LABEL.get(w, w)}): {e}")
        return cached or []
    finally:
        with _DEVICES_LOCK:
            _DEVICES_LOADING.pop(w, None)
        try:
            ev.set()
        except Exception:
            pass


def _devices_from_api(uid, which=None) -> list:
    """插件不可用时的兜底：/emby/Devices 按 LastUserId 过滤。"""
    items = _emby_devices_items(which=which)
    mine = [i for i in items if (i.get("LastUserId") or "") == uid]
    mine.sort(key=lambda x: x.get("DateLastActivity") or "", reverse=True)
    out, agg = [], {}
    for i in mine:
        key, label = _device_ident(i.get("Name"), i.get("AppName"))
        a = agg.setdefault(key, {"count": 0, "last": "", "apps": {}, "label": label})
        if len(label) > len(a["label"]):
            a["label"] = label
        a["count"] += 1
        if str(i.get("DateLastActivity") or "") > str(a["last"] or ""):
            a["last"] = i.get("DateLastActivity")
        if i.get("AppName"):
            a["apps"][i["AppName"]] = a["apps"].get(i["AppName"], 0) + 1
    for _key, a in sorted(agg.items(), key=lambda kv: -kv[1]["count"])[:6]:
        out.append({
            "name": a["label"],
            "client": "、".join([k for k, _ in sorted(a["apps"].items(), key=lambda kv: -kv[1])[:3]]),
            "count": 0,
            "last": _rel_utc(a["last"]),
        })
    return out


def _registered_devices(uid, which=None) -> list:
    """Emby 设备表里挂在该账号下的设备（含只登录、从未上报播放的那类）。

    播放统计（PlaybackActivity）只记录客户端主动上报的播放会话，
    有些播放器只调用接口浏览/取流却不回报播放，设备表里能看到它登过录，
    播放记录里却一条都没有——两者对照才能自证"没记录"不是漏记。
    """
    items = _emby_devices_items(which=which)
    agg = {}
    for i in items:
        if (i.get("LastUserId") or "") != uid:
            continue
        app = i.get("AppName") or ""
        if app.lower().startswith("embypulse"):   # 面板 / 机器人自己注册的设备，跳过
            continue
        key, label = _device_ident(i.get("Name"), app)
        if not key:
            continue
        a = agg.setdefault(key, {"key": key, "name": label, "apps": [], "last": "",
                                 "os": _device_os(i.get("Name"), app)})
        if len(label) > len(a["name"]):
            a["name"] = label
        if app and app not in a["apps"]:
            a["apps"].append(app)
        ts = str(i.get("DateLastActivity") or "")
        if ts > a["last"]:
            a["last"] = ts
    return sorted(agg.values(), key=lambda x: x["last"], reverse=True)


_WATCH_CACHE = {}


def _watch_stats(uid, with_idle: bool = False, which=None) -> dict:
    """最后观看 / 常用设备 / 近 30 天统计。SQL 聚合 + 30s 缓存，不再拖 4000 行。"""
    info = {
        "ok": False, "last_rel": "", "last_item": "", "last_client": "",
        "devices": [], "idle": [], "plays30": 0, "dur30": 0,
        "which": int(which or _ctx_which()),
    }
    if not _safe_uid(uid):
        return info
    w = int(which or _ctx_which())
    now_ts = time.time()
    cache_key = (str(uid), bool(with_idle), w)
    hit = _WATCH_CACHE.get(cache_key)
    if hit and now_ts - hit[0] < 30:
        return hit[1]

    from concurrent.futures import ThreadPoolExecutor
    cutoff = (datetime.datetime.now() - datetime.timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    last_sql = (
        "SELECT DateCreated, ItemName, ClientName, DeviceName FROM PlaybackActivity "
        f"WHERE UserId='{uid}' ORDER BY DateCreated DESC LIMIT 1"
    )
    grouped_sql = (
        "SELECT DeviceName, ClientName, COUNT(*) as c, SUM(PlayDuration) as dur, "
        "MAX(DateCreated) as last, "
        f"SUM(CASE WHEN DateCreated >= '{cutoff}' THEN 1 ELSE 0 END) as p30, "
        f"SUM(CASE WHEN DateCreated >= '{cutoff}' THEN PlayDuration ELSE 0 END) as d30 "
        f"FROM PlaybackActivity WHERE UserId='{uid}' "
        "GROUP BY DeviceName, ClientName ORDER BY c DESC LIMIT 12"
    )
    with ThreadPoolExecutor(max_workers=2) as _ex:
        _f1 = _ex.submit(_usage_query, last_sql, w)
        _f2 = _ex.submit(_usage_query, grouped_sql, w)
        rows = _f1.result()
        grouped = _f2.result() or []

    if rows is None:
        info["devices"] = _devices_from_api(uid, which=w)
        _WATCH_CACHE[cache_key] = (now_ts, info)
        return info

    info["ok"] = True
    if rows:
        r = rows[0]
        info["last_rel"] = _rel(r[0])
        info["last_item"] = r[1] or ""
        dev, cli = (_device_ident(r[3], r[2])[1] if r[3] else ""), (r[2] or "")
        info["last_client"] = f"{dev}（{cli}）" if dev and cli else (dev or cli)

    agg = {}
    for d in grouped:
        key, label = _device_ident(d[0], d[1])
        a = agg.setdefault(key, {"count": 0, "p30": 0, "d30": 0, "last": "",
                                 "clients": {}, "label": label,
                                 "os": _device_os(d[0], d[1])})
        if len(label) > len(a["label"]):
            a["label"] = label
        c_n = int(d[2] or 0)
        a["count"] += c_n
        a["p30"] += int(d[5] or 0)
        a["d30"] += int(d[6] or 0)
        if d[1]:
            a["clients"][d[1]] = a["clients"].get(d[1], 0) + c_n
        if str(d[4] or "") > str(a["last"] or ""):
            a["last"] = d[4]

    for _key, a in sorted(agg.items(), key=lambda kv: (_OS_RANK.get(kv[1]["os"], 9),
                                                       -kv[1]["count"], kv[1]["label"]))[:8]:
        top_clients = [k for k, _ in sorted(a["clients"].items(), key=lambda kv: -kv[1])[:3]]
        info["devices"].append({
            "name": a["label"],
            "client": "、".join(top_clients),
            "count": a["count"],
            "items": 0,
            "os": a["os"],
            "last": _rel(a["last"]),
        })
    info["plays30"] = sum(int(a.get("p30") or 0) for a in agg.values())
    info["dur30"] = sum(int(a.get("d30") or 0) for a in agg.values())

    if with_idle:
        used = set(agg.keys())
        for d in _registered_devices(uid, which=w):
            if d["key"] in used:
                continue
            info["idle"].append({
                "name": d["name"],
                "client": "、".join(d["apps"][:3]),
                "os": d.get("os") or "other",
                "last": _rel_utc(d["last"]),
            })
            if len(info["idle"]) >= 4:
                break

    _WATCH_CACHE[cache_key] = (now_ts, info)
    if len(_WATCH_CACHE) > 128:
        _WATCH_CACHE.clear()
    return info


def _dev_show(name: str) -> str:
    """列表显示用：已经分了系统组，就别再显示「安卓设备」这种占位名。"""
    n = str(name or "")
    if n in ("安卓设备", "鸿蒙设备", "苹果设备"):
        return "型号未上报"
    suffix = "（未上报型号）"
    if n.endswith(suffix):
        base = n[:-len(suffix)].rstrip()
        if base.endswith("设备"):
            base = base[:-2].strip()
        return base + "（型号未上报）"
    return n


def cmd_mydevices(bot, cid, args, platform="tg"):
    """我的观看记录：最后观看 + 常用设备。只读自己绑定的账号。"""
    if not _require_bind(bot, cid, platform):
        return
    b = get_binding(cid)
    _enter_src(b)
    ew = _bind_which(b)
    st = _watch_stats(_bind_uid(b), with_idle=True, which=ew)

    title = "📺 <b>我的观看记录</b>"
    if _src_of(b) == "both":
        title += f"（{SRC_LABEL.get(ew, '常规')}）"
    lines = [title, "━━━━━━━━━━━━━━"]
    if st["last_rel"]:
        lines.append(f"⏱ 最后观看：<b>{st['last_rel']}</b>")
        if st["last_item"]:
            lines.append(f"　 🎞 {_e(st['last_item'])}")
        if st["last_client"]:
            lines.append(f"　 💻 {_e(st['last_client'])}")
    else:
        lines.append("⏱ 最后观看：暂无播放记录")

    if st["ok"]:
        lines.append(f"📈 近 30 天：{st['plays30']} 次 / {_fmt_dur(st['dur30'])}")

    devices = st["devices"]
    lines.append("")
    if devices:
        lines.append("📱 <b>常用设备</b>")
        cur, n = None, 0
        for d in devices:
            if d.get("os") != cur:
                cur = d.get("os")
                os_name, os_emoji = _OS_META.get(cur, ("其他", "❔"))
                lines.append(f"{os_emoji} <b>{os_name}</b>")
                n = 0
            n += 1
            cli = f"（{_e(d['client'])}）" if d["client"] else ""
            cnt = f" · {d['count']} 次" if d["count"] else ""
            lines.append(f"{n}. {_e(_dev_show(d['name']))}{cli}{cnt} · {d['last']}")
    else:
        lines.append("📱 常用设备：暂无记录")

    idle = st.get("idle") or []
    if idle:
        lines.append("")
        lines.append("🔑 <b>已登录 · 无播放记录</b>")
        for i, d in enumerate(idle, 1):
            os_name = _OS_META.get(d.get("os"), ("其他", ""))[0]
            cli = f"（{_e(d['client'])}）" if d["client"] else ""
            lines.append(f"{i}. {os_name} · {_e(_dev_show(d['name']))}{cli} · 最近登录 {d['last']}")
        lines.append("<i>这类设备在 Emby 里登录过，但播放器没把播放上报给服务器"
                     "（离线/直连播放或只浏览不播），所以计不进上面的次数。</i>")

    lines.append("")
    lines.append("<i>统计口径：Emby 播放记录，约 1 小时同步一次。</i>")
    _say(bot, cid, "\n".join(lines), platform)


# ==============================================================
# 安全码（忘记密码时的备用钥匙）
# ==============================================================
# 设计参考了常见 Emby 服 Bot（云海 / 九月 / Youno 系）的做法：
#   注册时让用户自己设一个「安全码」，忘记密码时凭它重置 → 不用管理员介入。
# 这里做了三点加固：
#   1) 只存 PBKDF2-HMAC-SHA256 哈希 + 随机盐，库里没有任何明文
#   2) 设安全码必须先验当前 Emby 密码，且设完锁定（只有管理员能清），防止被盗后抢设/改
#   3) 连续错 5 次锁 30 分钟，避免拿聊天窗口暴力猜

_SEC_SCHEMA_LOCK = threading.Lock()
_SEC_READY = False
SEC_MIN, SEC_MAX = 6, 20
SEC_MAX_FAIL = 5
SEC_LOCK_MINUTES = 30
# 允许纯数字（6 位就行），只挡「机器人第一轮必试」的那几个
_SEC_WEAK = {
    "123456", "1234567", "12345678", "123456789", "000000", "111111", "666666",
    "888888", "999999", "123123", "112233", "654321", "abc123", "password",
    "passwd", "qwerty", "woaini",
}


def _ensure_sec_schema() -> None:
    """给 users_meta 补安全码列（幂等，进程内只跑一次）。"""
    global _SEC_READY
    if _SEC_READY:
        return
    with _SEC_SCHEMA_LOCK:
        if _SEC_READY:
            return
        try:
            conn = sqlite3.connect(DB_PATH, timeout=15)
            for ddl in (
                "ALTER TABLE users_meta ADD COLUMN sec_hash TEXT",
                "ALTER TABLE users_meta ADD COLUMN sec_salt TEXT",
                "ALTER TABLE users_meta ADD COLUMN sec_set_at TEXT",
                "ALTER TABLE users_meta ADD COLUMN sec_fail INTEGER DEFAULT 0",
                "ALTER TABLE users_meta ADD COLUMN sec_lock TEXT",
                "ALTER TABLE users_meta ADD COLUMN sec_src TEXT",
            ):
                try:
                    conn.execute(ddl)
                except Exception:
                    pass
            conn.commit()
            conn.close()
            _SEC_READY = True
        except Exception as e:
            logger.warning(f"[安全码] 表结构初始化失败: {e}")


def _norm_code(code) -> str:
    """统一大小写和分隔符：'MJ-2026 Safe' → 'mj2026safe'。"""
    return re.sub(r"[\s\-_·]", "", str(code or "")).lower()


def _hash_code(code, salt: str) -> str:
    return hashlib.pbkdf2_hmac(
        "sha256", _norm_code(code).encode("utf-8"), str(salt).encode("utf-8"), 120000
    ).hex()


def _code_error(code) -> tuple:
    """校验安全码格式，返回 (ok, 原因)。纯数字、6 位都可以。"""
    c = _norm_code(code)
    if not c:
        return False, "安全码不能为空"
    if len(c) < SEC_MIN or len(c) > SEC_MAX:
        return False, f"安全码要 {SEC_MIN}-{SEC_MAX} 位（现在 {len(c)} 位）"
    if not re.fullmatch(r"[a-z0-9]+", c):
        return False, "安全码只能用字母和数字（可以带连字符，会自动去掉）"
    if c in _SEC_WEAK:
        return False, "这个码机器人第一轮就会试，换一个（6 位数字换成别的也行）"
    return True, ""


def _sec_locked_hint() -> str:
    return "安全码设定后不能自己改。填错了或泄露出去了，找管理员清掉再重设。"


def _sec_get(uid):
    """返回安全码状态 dict；未设置返回 None。"""
    _ensure_sec_schema()
    row = _user_row(uid)
    if not row:
        return None
    keys = row.keys()
    if "sec_hash" not in keys or not row["sec_hash"]:
        return None
    return {
        "hash": row["sec_hash"],
        "salt": row["sec_salt"] or "",
        "set_at": (row["sec_set_at"] if "sec_set_at" in keys else "") or "",
        "fail": (row["sec_fail"] if "sec_fail" in keys else 0) or 0,
        "lock": (row["sec_lock"] if "sec_lock" in keys else "") or "",
        "src": str((row["sec_src"] if "sec_src" in keys else "") or ""),
    }


def _sec_status_txt(st, both: bool = False) -> str:
    """个人中心「安全码」状态文案：通用账号标注是在哪台设置的（两台共用同一枚）。"""
    if not st:
        return "⚠️ 未设置（只能设一次）"
    src = str(st.get("src") or "").strip()
    if both:
        if src == "1":
            return "✅ 已设置（常规 · 两台同步）"
        if src == "2":
            return "✅ 已设置（追新 · 两台同步）"
        return "✅ 已设置（两台同步）"
    return "✅ 已设置（锁定）"


def _sec_where_lbl(src, fallback_w=None) -> str:
    """安全码设置来源的中文名（常规 / 追新）。"""
    w = int(src) if str(src) in ("1", "2") else (int(fallback_w) if fallback_w in (1, 2) else 1)
    return SRC_LABEL.get(w, "常规")


def _sec_patch(uid, **fields):
    _ensure_sec_schema()
    sets = ", ".join(f"{k} = ?" for k in fields)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.execute(f"UPDATE users_meta SET {sets} WHERE user_id = ?",
                 tuple(fields.values()) + (uid,))
    conn.commit()
    conn.close()


def _sec_save(uid, code, force: bool = False, which=None) -> bool:
    """写入安全码，同时清空错误计数与锁定。

    默认「只能设一次」：已有安全码时直接返回 False（force=True 仅给管理端用）。
    安全码存在 users_meta 里一份，通用账号（同名两台）天然共用；which 只记下是在
    哪台设置的，方便另一台点击时提示「已在常规设置过」。
    """
    _ensure_sec_schema()
    if not force and _sec_get(uid):
        return False
    salt = secrets.token_hex(8)
    h = _hash_code(code, salt)
    now = _now()
    _src_mark = "2" if str(which) == "2" else "1" if str(which) == "1" else None
    conn = sqlite3.connect(DB_PATH, timeout=15)
    cur = conn.execute(
        "UPDATE users_meta SET sec_hash = ?, sec_salt = ?, sec_set_at = ?, sec_src = ?, "
        "sec_fail = 0, sec_lock = NULL WHERE user_id = ?",
        (h, salt, now, _src_mark, uid),
    )
    if cur.rowcount == 0:
        conn.execute(
            "INSERT INTO users_meta (user_id, created_at, sec_hash, sec_salt, sec_set_at, sec_fail, sec_src) "
            "VALUES (?, ?, ?, ?, ?, 0, ?)",
            (uid, now, h, salt, now, _src_mark),
        )
    conn.commit()
    conn.close()
    return True


def _sec_clear(uid) -> bool:
    """管理员清空安全码：用户回到「未设置」，可再设一次。"""
    _ensure_sec_schema()
    conn = sqlite3.connect(DB_PATH, timeout=15)
    cur = conn.execute(
        "UPDATE users_meta SET sec_hash = NULL, sec_salt = NULL, sec_set_at = NULL, sec_src = NULL, "
        "sec_fail = 0, sec_lock = NULL WHERE user_id = ?", (uid,),
    )
    conn.commit()
    changed = cur.rowcount
    conn.close()
    return bool(changed)


def _now_plus_minutes(minutes: int) -> str:
    return (datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(hours=8, minutes=minutes)
            ).strftime("%Y-%m-%d %H:%M:%S")


def _minutes_left(until: str) -> int:
    """距离解锁还有多少分钟（向上取整，至少 1）。"""
    try:
        t = datetime.datetime.strptime(str(until)[:19], "%Y-%m-%d %H:%M:%S")
        now = datetime.datetime.strptime(_now(), "%Y-%m-%d %H:%M:%S")
        return max(1, int(math.ceil((t - now).total_seconds() / 60.0)))
    except Exception:
        return SEC_LOCK_MINUTES


def _sec_verify(uid, code) -> tuple:
    """校验安全码，返回 (ok, 代码)。失败会累加计数并可能锁定。"""
    st = _sec_get(uid)
    if not st:
        return False, "noset"
    if st["lock"] and str(st["lock"]) > _now():
        return False, "locked:%s" % st["lock"]
    if hmac.compare_digest(_hash_code(code, st["salt"]), st["hash"]):
        if st["fail"] or st["lock"]:
            _sec_patch(uid, sec_fail=0, sec_lock=None)
        return True, ""
    fail = int(st["fail"] or 0) + 1
    if fail >= SEC_MAX_FAIL:
        until = _now_plus_minutes(SEC_LOCK_MINUTES)
        _sec_patch(uid, sec_fail=0, sec_lock=until)
        return False, "locked:%s" % until
    _sec_patch(uid, sec_fail=fail)
    return False, "bad:%d" % fail


def _sec_tail(uid) -> str:
    """改密成功消息里附带的安全码提示。"""
    if _sec_get(uid):
        return ("🔐 安全码已设置：忘记密码时发 "
                "<code>/resetpw 安全码 新密码</code> 就能自助重置。")
    return ("🔐 你还没设安全码。现在设一个（只能设一次，设完不能改）："
            "<code>/safecode set 新密码 安全码</code>\n"
            "　 6 位数字就行，设了以后忘记密码也能自己改。")


def cmd_safecode(bot, cid, args, platform="tg"):
    """查看 / 一次性设置安全码。设完锁定，用户不可自行更换。"""
    if not _require_bind(bot, cid, platform):
        return
    b = get_binding(cid)
    _enter_src(b)
    uid, uname = b["user_id"], b["username"]
    euid = _bind_uid(b)
    ew = _bind_which(b)
    st = _sec_get(uid)
    both = (_src_of(b) == "both" and _em2_on())
    sub = (args[0].lower() if args else "")

    if sub in ("", "info", "status", "view", "查", "查看"):
        lines = ["🔐 <b>安全码</b>", ""]
        if st:
            set_at = str(st.get("set_at") or "")[:10]
            _w_lbl = _sec_where_lbl(st.get("src"), ew)
            if both:
                lines.append(f"状态：<b>已设置</b>（在{_w_lbl}设置，常规 / 追新两台 Emby 同步一致）"
                             f"{('（' + set_at + ' 设置）') if set_at else ''}")
                if str(st.get("src") or "") in ("1", "2") and _w_lbl != SRC_LABEL.get(ew):
                    lines.append(f"ℹ️ 你已经在<b>{_w_lbl}</b>设置过安全码，两台共用同一枚，"
                                 f"无需在<b>{SRC_LABEL.get(ew, '常规')}</b>重复设置。")
            else:
                lines.append(f"状态：<b>已设置</b>{('（' + set_at + ' 设置）') if set_at else ''}")
            lines.append("🔒 已锁定：设定后不能自己改；填错或泄露请找管理员清掉再重设。")
        else:
            lines.append("状态：<b>未设置</b>（只能设一次，设完不能改）")
            if both:
                lines.append("ℹ️ 常规 / 追新两台 Emby 共用同一枚安全码，在哪台设置都会同步给另一台。")
        lines += [
            "",
            "安全码是「忘记密码」时的备用钥匙：旧密码填不出来时，凭它直接改新密码。",
            "",
            "<b>设置（需要验证当前密码）</b>",
            "<code>/safecode set 当前密码 安全码</code>",
            "",
            "<b>密码忘了的时候</b>",
            "<code>/resetpw 安全码 新密码</code>",
            "",
            f"安全码 {SEC_MIN}-{SEC_MAX} 位，纯数字也可以（比如 6 位数字），字母也行，不区分大小写。",
            "别用登录密码、生日、手机号，也别和密码写在一起。",
        ]
        return _say(bot, cid, "\n".join(lines), platform)

    if sub in ("set", "设置", "change", "update", "改"):
        if st:
            if both:
                _w_lbl = _sec_where_lbl(st.get("src"), ew)
                return _say(
                    bot, cid,
                    f"🔒 <b>你已经在{_w_lbl}设置过安全码</b>\n\n"
                    "常规 / 追新两台 Emby 共用同一枚安全码，已自动同步，"
                    f"无需在<b>{SRC_LABEL.get(ew, '常规')}</b>重复设置。\n\n"
                    f"{_sec_locked_hint()}\n\n"
                    "如果是忘了安全码，直接找管理员重置密码；"
                    "如果是安全码填错了，让管理员清掉后你会回到「未设置」，再重新设一次。",
                    platform,
                )
            return _say(
                bot, cid,
                "🔒 <b>安全码已设置，不能自己修改</b>\n\n"
                f"{_sec_locked_hint()}\n\n"
                "如果是忘了安全码，直接找管理员重置密码；"
                "如果是安全码填错了，让管理员清掉后你会回到「未设置」，再重新设一次。",
                platform,
            )
        if len(args) < 3:
            return _say(
                bot, cid,
                "🔐 <b>设置安全码</b>（只能设一次）\n\n"
                "用法：<code>/safecode set 当前密码 安全码</code>\n"
                "例：<code>/safecode set 你的当前密码 你自定的6位安全码</code>（安全码由你自己设，不要照抄）\n\n"
                f"安全码 {SEC_MIN}-{SEC_MAX} 位，纯数字可以，字母也行，不区分大小写。\n"
                "要先验当前密码，防止 TG 号被盗后被人抢先设安全码。\n"
                "⚠️ 设完就锁定，自己改不了，请想好再发。",
                platform,
            )
        pw, code = args[1], " ".join(args[2:])
        user = _emby_auth(uname, pw, which=ew)
        if not user or (user.get("Id") or "") != euid:
            return _say(bot, cid, "❌ 当前密码不正确，安全码未设置。\n\n"
                                  "如果密码也忘了，让管理员帮你重置。", platform)
        ok, why = _code_error(code)
        if not ok:
            return _say(bot, cid, f"❌ <b>{_e(why)}</b>\n\n"
                                  "换个码再发：<code>/safecode set 当前密码 安全码</code>", platform)
        try:
            if not _sec_save(uid, code, which=ew):
                return _say(bot, cid, "🔒 安全码已设置过，不能改。" + _sec_locked_hint(), platform)
            from app.services import admin_ops
            admin_ops.audit("user_set_safecode", uname, f"chat_id={cid}", source="bot")
        except Exception as e:
            logger.warning(f"[安全码] 保存失败: {e}")
            return _say(bot, cid, "❌ 安全码保存失败，请稍后重试。", platform)
        _sync_note = ("🔁 已同步应用到<b>常规 + 追新</b>两台 Emby，两台安全码保持一致。\n\n"
                      if both else "")
        # 双门禁：安全码刚设好，立刻复检一次。成员资格已通过 → 自动解除暂停并告知
        _gate_note = ""
        try:
            from app.services import user_gate as _ug
            _gres = _ug.on_safecode_set(cid)
            if _gres and _gres.get("state") == "active":
                _gate_note = "✅ 双门禁已通过（成员资格 + 安全码），现在可以正常使用 Bot 了。\n\n"
            elif _gres and _gres.get("state") == "paused":
                _gate_note = ("⚠️ 你还未通过成员资格校验（未加入指定群 / 频道），"
                              "账号仍为「暂停」，加入后发 /start 即可自动恢复。\n\n")
        except Exception as _ge:
            logger.warning(f"[门禁] 设置安全码后复检失败 cid={cid}: {_ge}")
        return _say(
            bot, cid,
            "✅ <b>安全码已设置</b>\n\n"
            f"{_gate_note}{_sync_note}"
            "以后忘记密码，不用找管理员，直接发：\n"
            "<code>/resetpw 安全码 新密码</code>\n\n"
            "🔒 安全码已锁定，自己改不了了，请记牢。\n"
            "⚠️ 别把安全码留在聊天记录里，也别写在密码旁边。",
            platform,
        )

    return _say(bot, cid,
                "用法：<code>/safecode</code> 查看状态，"
                "<code>/safecode set 当前密码 安全码</code> 设置（只能设一次）。", platform)


def cmd_resetpw(bot, cid, args, platform="tg"):
    """忘记密码：凭安全码直接改密码，不需要旧密码。

    已绑定：/resetpw 安全码 新密码
    未绑定：/resetpw 用户名 安全码 新密码（顺手绑定到当前 TG）
    """
    b = get_binding(cid)

    if len(args) < 2:
        return _say(
            bot, cid,
            "🔐 <b>用安全码重置密码</b>\n\n"
            "已绑定账号：<code>/resetpw 安全码 新密码</code>\n"
            "例：<code>/resetpw 你自定的安全码 新密码</code>\n\n"
            "换了 TG / 没绑定：<code>/resetpw 用户名 安全码 新密码</code>\n\n"
            f"<b>新密码要求</b>\n{describe_rules()}\n\n"
            "还没设安全码？记得密码时发 <code>/safecode set 当前密码 安全码</code> 设一个；"
            "两个都想不起来请联系管理员。",
            platform,
        )

    from app.services import admin_ops

    targets = []          # [(which, uid_on_which)] 需要同步改密的两台账号
    bind_scope = "1"
    if b:
        _enter_src(b)
        uid, uname = b["user_id"], b["username"]
        code, new_pw = args[0], " ".join(args[1:])
        bound_after = False
        for _w in _bind_whichs(b):
            targets.append((_w, _bind_uid(b, _w)))
        bind_scope = _src_of(b)
    else:
        if len(args) < 3:
            return _say(
                bot, cid,
                "🔐 <b>你现在还没绑定账号</b>\n\n"
                "用这条格式：<code>/resetpw 用户名 安全码 新密码</code>\n"
                "例：<code>/resetpw zhangsan mj2026safe Jasmine2027!</code>\n\n"
                "用户名 + 安全码对得上就会重置密码，并自动绑到当前 TG。",
                platform,
            )
        try:
            _w_found, u = admin_ops.resolve_user_any(args[0])
        except Exception as e:
            return _say(bot, cid, f"❌ {_e(e)}", platform)
        uid = str(u.get("Id"))
        uname = u.get("Name") or args[0]
        code, new_pw = args[1], " ".join(args[2:])
        bound_after = True
        # 通用账号（同名两台都有）两台密码一起改，避免改完一台另一台登不上
        register_scope = _src_of_name(uname, _w_found)
        targets.append((_w_found, uid))
        if register_scope == "both":
            for _w2, _u2 in _sibling_ids(uname, exclude=_w_found):
                targets.append((_w2, _u2))
        bind_scope = register_scope

    ok_pw, why_pw = check_password(new_pw, uname)
    if not ok_pw:
        return _say(bot, cid, f"❌ <b>新密码不符合要求</b>\n\n{_e(why_pw)}\n\n"
                              f"<b>密码要求</b>\n{describe_rules()}", platform)

    ok, why = _sec_verify(uid, code)
    if not ok:
        if why == "noset":
            return _say(
                bot, cid,
                "❌ 这个账号还没设置安全码，没法用安全码重置。\n\n"
                "记得密码时先发 <code>/safecode set 当前密码 安全码</code>；"
                "已经忘了就联系管理员重置。",
                platform,
            )
        if why.startswith("locked:"):
            until = why.split(":", 1)[1]
            return _say(
                bot, cid,
                f"🔒 安全码错误次数过多，已锁定 {_minutes_left(until)} 分钟"
                f"（{until} 解锁）。\n\n急用可以先联系管理员。",
                platform,
            )
        n = int(why.split(":", 1)[1]) if why.startswith("bad:") else 1
        return _say(
            bot, cid,
            f"❌ 安全码不对，还能再试 <b>{max(0, SEC_MAX_FAIL - n)}</b> 次。\n\n"
            f"连续错 {SEC_MAX_FAIL} 次会锁 {SEC_LOCK_MINUTES} 分钟。",
            platform,
        )

    try:
        for _w_t, _uid_t in targets:
            admin_ops._set_password(_uid_t, new_pw, which=_w_t) if _w_t != 1 else admin_ops._set_password(_uid_t, new_pw)
        admin_ops.audit("user_reset_password_by_code", uname,
                        f"chat_id={cid} via=safecode", source="bot")
        try:
            from app.services import weak_pw_guard as _wpg
            _wpg.clear_weak(uid, "bot_safecode_reset")
        except Exception:
            pass
    except Exception as e:
        logger.warning(f"[安全码] 重置密码失败: {e}")
        return _say(bot, cid, "❌ 重置失败，请稍后重试或联系管理员。", platform)

    if bound_after:
        try:
            _save_binding_src(cid, uid, uname, bind_scope)
        except Exception as e:
            logger.warning(f"[安全码] 自动绑定失败: {e}")
        if _post_bind_gate(bot, cid, platform, uid, uname):
            return

    msg = (
        f"✅ <b>密码已重置</b>\n\n"
        f"👤 账号：<b>{_e(uname)}</b>\n"
        f"🔑 新密码：<code>{_e(new_pw)}</code>\n\n"
        f"已同步到 Emby：网页端和所有播放器都用这个新密码登录。\n"
    )
    if bound_after:
        msg += "📌 已顺手把这个账号绑到当前 TG。\n"
    msg += "\n⚠️ 这条消息含明文密码，看完记得删除。"
    _say(bot, cid, msg, platform, _start_kb(cid) if bound_after else None)

    try:
        _notify_admins(
            bot,
            f"🔐 <b>安全码重置密码</b>\n\n"
            f"👤 {_e(uname)}\n"
            f"💬 chat_id={cid}" + ("（新绑定）" if bound_after else ""),
        )
    except Exception:
        pass


def cmd_passwd(bot, cid, args, platform="tg"):
    """会员自助改密码：旧密码必须能真实登录，且登录到的就是当前绑定账号。"""
    if not _require_bind(bot, cid, platform):
        return
    if len(args) < 2:
        return _say(
            bot, cid,
            "🔑 <b>修改密码</b>\n\n"
            "请点主菜单「🔐 修改密码」或「👤 个人中心」→「🔑 改密码」，\n"
            "按提示回复：<code>旧密码 新密码</code>\n\n"
            "例：<code>old12345 Jasmine2026!</code>\n\n"
            "<b>新密码要求</b>\n"
            f"{describe_rules()}\n\n"
            "• 改完所有 Emby 客户端要用新密码重新登录\n"
            "• 旧密码忘了？有安全码就发 <code>/resetpw 安全码 新密码</code>\n"
            "• 安全码也没有，联系管理员重置",
            platform,
        )

    old_pw = args[0]
    new_pw = " ".join(args[1:]).strip()
    ok, why = check_password(new_pw)
    if not ok:
        return _say(
            bot, cid,
            f"❌ <b>新密码不符合要求</b>\n\n{_e(why)}\n\n"
            f"<b>密码要求</b>\n{describe_rules()}\n\n"
            f"请重新点主菜单「🔐 修改密码」并回复：<code>旧密码 新密码</code>",
            platform,
        )
    if new_pw == old_pw:
        return _say(bot, cid, "❌ 新密码不能与旧密码相同。", platform)

    b = get_binding(cid)
    _enter_src(b)
    uid, uname = b["user_id"], b["username"]
    ew = _bind_which(b)
    euid = _bind_uid(b, ew)

    # 拿到用户名后再校验一次（拦截「密码里含用户名」这类弱密码）
    ok2, why2 = check_password(new_pw, uname)
    if not ok2:
        return _say(bot, cid, f"❌ <b>新密码不符合要求</b>\n\n{_e(why2)}", platform)
    # 1) 旧密码必须真的能登录（不能只凭"已绑定"就允许改）—— 按当前选中的那台校验
    user = _emby_auth(uname, old_pw, which=ew)
    if not user:
        return _say(
            bot, cid,
            "❌ 旧密码不正确，或账号已被停用。\n\n"
            "请确认后重试；忘记密码请联系管理员重置。",
            platform,
        )
    if (user.get("Id") or "") != euid:
        return _say(
            bot, cid,
            "❌ 校验到的账号与已绑定账号不一致，已中止本次操作。\n请联系管理员。",
            platform,
        )

    # 2) 旧密码已验过，用服务端 API Key 落新密码（通用账号两台一起改，保持密码一致）
    try:
        from app.services import admin_ops
        for _w_t in _bind_whichs(b):
            _u_t = _bind_uid(b, _w_t)
            if _w_t == 1:
                admin_ops._set_password(_u_t, new_pw)
            else:
                admin_ops._set_password(_u_t, new_pw, which=_w_t)
        admin_ops.audit("user_change_password", uname, f"chat_id={cid}", source="bot")
        try:
            from app.services import weak_pw_guard as _wpg
            _wpg.clear_weak(uid, "bot_passwd")
        except Exception:
            pass
    except Exception as e:
        logger.warning(f"[用户命令] 改密失败: {e}")
        return _say(bot, cid, "❌ 改密失败，请稍后重试或联系管理员。", platform)

    _say(
        bot, cid,
        f"✅ <b>密码已修改</b>\n\n"
        f"👤 账号：<b>{_e(uname)}</b>\n"
        f"🔑 新密码：<code>{_e(new_pw)}</code>\n\n"
        f"已同步到{'常规 + 追新两台 Emby' if _src_of(b) == 'both' else ' Emby 服务器'}：网页端、手机/电视上的播放器都要用这个新密码"
        f"重新登录一遍（App 里存的旧密码不会自动更新）。\n\n"
        f"{_sec_tail(uid)}\n\n"
        f"⚠️ 这条消息含明文密码，看完记得删除。",
        platform,
    )


def cmd_me(bot, cid, args, platform="tg"):
    if not _require_bind(bot, cid, platform):
        return
    b = get_binding(cid)
    _enter_src(b)
    canon, uname = b["user_id"], b["username"]
    uid = _data_uid(b)          # 当前来源原始 Id：并发上限、观看记录按台独立
    shared = _shared_uid(b)     # 账号共享：到期 / VIP / 茉莉币 / 签到
    ew = _bind_which(b)
    euid = _bind_uid(b, ew)
    exp_str, left, expired = _expire_info(shared)
    srow = _user_row(shared)
    row = _user_row(uid)
    points = _points_balance(shared)
    conc = (row["max_concurrent"] if row and "max_concurrent" in row.keys() else None)
    vip = bool(srow["is_vip"]) if srow and "is_vip" in srow.keys() else False

    if expired:
        exp_line = f"⛔ <b>已过期</b>（{exp_str}）"
    elif left is None:
        exp_line = f"✅ {exp_str}"
    elif left <= 7:
        exp_line = f"⚠️ {exp_str}（<b>剩 {left} 天</b>）"
    else:
        exp_line = f"✅ {exp_str}（剩 {left} 天）"

    # 今日是否已签到
    checked = False
    try:
        checked = bool(query_db(
            "SELECT 1 FROM point_logs WHERE user_id = ? AND action = '每日签到' "
            "AND date(created_at, 'localtime') = date('now', 'localtime')",
            (shared,), one=True,
        ))
    except Exception:
        pass

    src_note = ""
    if _src_of(b) == "both":
        src_note = f"\n🌐 线路：{SRC_LABEL.get(ew, '常规')}（个人中心可切换）"
    text = (
        f"👤 <b>账号信息</b>\n"
        f"━━━━━━━━━━━━━━\n"
        f"用户名：<b>{_e(uname)}</b>{src_note}\n"
        f"到期：{exp_line}\n"
        f"并发上限：{conc if conc is not None else '默认'}\n"
        f"会员：{'⭐ VIP' if vip else '普通'}\n"
        f"茉莉币：<b>{points}</b>\n"
        f"今日签到：{'✅ 已完成' if checked else '❌ 未签到'}\n"
        f"安全码：{'✅ 已设置（锁定）' if _sec_get(canon) else '⚠️ 未设置（/safecode 设一次，6 位数字即可）'}"
    )

    # 观看概况：多两次查询，插件不可用时自动省略，不影响上面信息
    st = _watch_stats(euid, which=ew)
    if st["last_rel"]:
        text += f"\n\n⏱ 最后观看：{st['last_rel']}"
        if st["last_item"]:
            text += f"\n　🎞 {_e(st['last_item'])}"
    if st["devices"]:
        parts = []
        for d in st["devices"][:3]:
            os_name = _OS_META.get(d.get("os"), ("其他", ""))[0]
            nm = _dev_show(d["name"])
            parts.append(nm if nm == os_name else f"{os_name}·{nm}")
        text += f"\n📱 常用设备：{'、'.join(_e(p) for p in parts)}"
    text += "\n\n<i>看完整记录点主菜单「📁 播放记录」</i>"

    _say(bot, cid, text, platform)


def cmd_quota(bot, cid, args, platform="tg"):
    if not _require_bind(bot, cid, platform):
        return
    b = get_binding(cid)
    _enter_src(b)
    uid = _data_uid(b)
    euid = _bind_uid(b)
    row = _user_row(uid)
    conc = row["max_concurrent"] if row and "max_concurrent" in row.keys() else None
    default_conc = cfg.get("default_max_concurrent", 2)

    playing = 0
    try:
        sessions = requests.get(f"{_emby_base()}/emby/Sessions", headers=_emby_headers(), timeout=10).json()
        for s in sessions or []:
            if (s.get("UserId") or "") == euid and s.get("NowPlayingItem"):
                playing += 1
    except Exception:
        pass

    limit = conc if conc is not None else default_conc
    _say(
        bot, cid,
        f"📊 <b>我的配额</b>\n"
        f"━━━━━━━━━━━━━━\n"
        f"并发上限：<b>{limit}</b> 路\n"
        f"当前在播：<b>{playing}</b> 路\n"
        f"剩余可用：<b>{max(0, limit - playing)}</b> 路",
        platform,
    )


# ==============================================================
# 内容类
# ==============================================================

def _latest_items(limit=8):
    """最近入库：走 Items + DateCreated 倒序（Items/Latest 出来的顺序不是纯时间序）。"""
    host, key = _emby_base(), (_emby_headers().get("X-Emby-Token") or "")
    if not host:
        return []
    try:
        res = requests.get(
            f"{host}/emby/Items",
            params={
                "Recursive": "true", "SortBy": "DateCreated", "SortOrder": "Descending",
                "IncludeItemTypes": "Movie,Episode", "Limit": max(1, limit),
                "Fields": "DateCreated,SeriesName,ParentIndexNumber,IndexNumber,ProductionYear",
                "api_key": key,
            },
            timeout=20,
        )
        if res.status_code == 200:
            items = (res.json() or {}).get("Items") or []
            items.sort(key=lambda x: str(x.get("DateCreated") or ""), reverse=True)
            return items
    except Exception as e:
        logger.warning(f"[用户命令] 最新入库失败: {e}")
    return []


def cmd_latest(bot, cid, args, platform="tg"):
    items = _latest_items(8)
    if not items:
        return _say(bot, cid, "📭 最近没有新入库的内容", platform)

    lines = ["🆕 <b>最近入库</b>", "━━━━━━━━━━━━━━"]
    for i in items:
        name = i.get("Name", "未知")
        t = i.get("Type")
        if t == "Episode" and i.get("SeriesName"):
            s = str(i.get("ParentIndexNumber") or 1).zfill(2)
            e_ = str(i.get("IndexNumber") or 0).zfill(2)
            name = f"《{i.get('SeriesName')}》S{s}E{e_}"
        elif t == "Movie":
            name = f"《{name}》"
        icon = "🎬" if t == "Movie" else "📺"
        # 时间精确到分钟，方便核对「是不是真按时间排」
        d = str(i.get("DateCreated") or "").replace("T", " ")[5:16]
        lines.append(f"{icon} <code>{_e(d)}</code> {_e(name)}")
    _say(bot, cid, "\n".join(lines), platform)


def cmd_hot(bot, cid, args, platform="tg"):
    rows = []
    try:
        rows = query_db(
            "SELECT ItemName, COUNT(*) AS c FROM PlaybackActivity "
            "WHERE DateCreated >= datetime('now', '-7 day') "
            "GROUP BY ItemName ORDER BY c DESC LIMIT 8"
        ) or []
    except Exception as e:
        logger.warning(f"[用户命令] 热播查询失败: {e}")

    if not rows:
        return _say(bot, cid, "📭 近 7 天还没有播放记录", platform)

    lines = ["🔥 <b>近 7 天热播</b>", "━━━━━━━━━━━━━━"]
    for idx, r in enumerate(rows, 1):
        name = r["ItemName"] if "ItemName" in r.keys() else r[0]
        cnt = r["c"] if "c" in r.keys() else r[1]
        medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(idx, f"{idx}.")
        lines.append(f"{medal} {_e(name)} <code>×{cnt}</code>")
    _say(bot, cid, "\n".join(lines), platform)


_STATUS_CACHE = {}


def _status_snapshot(force: bool = False) -> dict:
    """并发拉 Emby，结果按「当前来源」缓存 45 秒。

    以前是串行 4 个请求，其中 /emby/Items?Recursive=true 会在大库上扫全表，
    实测点一次「服务器状态」要等 6~10 秒。现在：
      · 媒体数量改走 /Items/Counts（Emby 内部只计数，不返回条目，快一个数量级）
      · 三个 HTTP + 一个本地查询并发跑，总耗时取最慢那个
      · 45 秒内复用上次结果，连点不会重复打 Emby
      · 缓存按常规/追新分开存：通用账号切线路后看到的是对应那台的状态
    """
    w = _ctx_which()
    now = time.time()
    cached = _STATUS_CACHE.get(w)
    if cached and not force and now - cached["at"] < 45:
        return cached["data"]

    host = _emby_base(w)
    # 子线程读不到 _SRC_CTX，鉴权头必须在父线程按来源先取好，否则追新台会用常规台的密钥
    hdrs = _emby_headers(w)
    out = {
        "ok": bool(host), "online": 0, "playing": 0, "today": 0,
        "movies": 0, "series": 0, "episodes": 0, "version": "",
        "error": "",
    }
    err = {"msg": ""}

    def _fail(msg):
        if not err["msg"]:
            err["msg"] = str(msg)

    def _get_json(path, timeout=8):
        res = requests.get(f"{host}{path}", headers=hdrs, timeout=timeout)
        code = getattr(res, "status_code", 200)
        if code != 200:
            raise RuntimeError(f"HTTP {code}")
        return res.json()

    def _counts():
        try:
            d = _get_json("/emby/Items/Counts") or {}
            out["movies"] = int(d.get("MovieCount") or 0)
            out["series"] = int(d.get("SeriesCount") or 0)
            out["episodes"] = int(d.get("EpisodeCount") or 0)
        except Exception as e:
            logger.warning(f"[状态] 媒体计数失败: {e}")
            _fail(e)

    def _sessions():
        try:
            sessions = _get_json("/emby/Sessions")
        except Exception as e:
            logger.warning(f"[状态] 会话查询失败: {e}")
            _fail(e)
            return
        now_utc = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        active = set()
        for s in sessions or []:
            if not isinstance(s, dict):
                continue
            if s.get("NowPlayingItem"):
                out["playing"] += 1
            uid = s.get("UserId")
            if not uid:
                continue
            try:
                # 形如 2026-12-09T12:30:00.0000000Z，只取到秒
                ts = datetime.datetime.strptime((s.get("LastActivityDate") or "")[:19], "%Y-%m-%dT%H:%M:%S")
                if (now_utc - ts).total_seconds() <= 300:
                    active.add(uid)
            except Exception:
                continue
        out["online"] = len(active)

    def _version():
        try:
            info = _get_json("/emby/System/Info") or {}
            out["version"] = info.get("Version", "") or ""
        except Exception as e:
            _fail(e)

    def _today():
        try:
            from app.core.database import playback_source
            with playback_source(w):
                r = query_db(
                    "SELECT COUNT(*) AS c FROM PlaybackActivity "
                    "WHERE DateCreated >= date('now','localtime')", one=True
                )
            if r:
                out["today"] = int((r["c"] if "c" in r.keys() else r[0]) or 0)
        except Exception as e:
            _fail(e)

    jobs = [_today] if not host else [_counts, _sessions, _version, _today]
    threads = [threading.Thread(target=f, daemon=True) for f in jobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=9)
    out["error"] = err["msg"]

    _STATUS_CACHE[w] = {"at": now, "data": out}
    return out


_ROUTE_UA = "EmbyPulse-Bot/1.0"


def _emby_routes():
    """读后台「系统设置 → 公网访问入口」的线路表。

    和网页面板用的是同一份配置（cfg.emby_public_url），后台改完立刻生效，
    bot 这边不缓存、不落库，所以两边永远同步。
    """
    raw = str(cfg.get("emby_public_url") or "").strip()
    routes = []
    if raw:
        parsed = None
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = None
        if isinstance(parsed, list):
            for item in parsed:
                if isinstance(item, dict):
                    url = str(item.get("url") or "").strip()
                    if not url:
                        continue
                    routes.append({
                        "name": str(item.get("name") or "").strip() or "未命名线路",
                        "url": url.rstrip("/"),
                    })
                elif isinstance(item, str) and item.strip():
                    routes.append({"name": "未命名线路", "url": item.strip().rstrip("/")})
        else:
            routes.append({"name": "主线路", "url": raw.rstrip("/")})
    if not routes:
        # 后台没配多线路时，退回主入口（和网页面板的默认首选一致）
        fallback = ""
        try:
            fallback = str(cfg.get_main_public_url() or "")
        except Exception:
            fallback = ""
        fallback = (fallback or str(cfg.get("emby_host") or "")).strip()
        if fallback:
            routes.append({"name": "主线路", "url": fallback.rstrip("/")})
    # 和网页面板口径一致：只认列表第一项为首选，不看旧的 is_main 标记
    for i, r in enumerate(routes):
        r["main"] = (i == 0)
    return routes[:8]


def _emby2_route():
    """追新 Emby 的对外线路（emby2_public_url 优先，其次 emby2_host）。"""
    try:
        from app.core import emby_multi as _em
        if not _em.emby2_configured():
            return None
        url = str(_em.public_host_of(2) or "").strip().rstrip("/")
        if not url:
            url = str(cfg.get("emby2_public_url") or cfg.get("emby2_host") or "").strip().rstrip("/")
        if url:
            return {"name": "追新线路", "url": url, "which": 2}
    except Exception:
        pass
    return None


def _allowed_whichs(cid) -> list:
    """按 TG 用户的账号来源返回其「有权访问」的 Emby 实例列表。

    仅常规 -> [1]；仅追新 -> [2]；通用 -> [1, 2]；未绑定普通用户只有常规权限。
    未绑定的管理员保留全量（面板运维需要），避免普通用户看到无权实例的任何信息。
    """
    try:
        b = get_binding(cid)
    except Exception:
        b = None
    if b:
        src = _src_of(b)
        if src == "2":
            return [2] if _em2_on() else [1]
        if src == "both":
            return [1, 2] if _em2_on() else [1]
        return [1]
    try:
        from app.services import bot_admin as _ba
        if _ba._can_manage_cmd(cid):
            return [1, 2] if _em2_on() else [1]
    except Exception:
        pass
    return [1]


def _emby_routes_for(b=None, active=None):
    """只返回当前生效来源对应的那一条线路，bot 内统一命名为「极速主线路」。

    仅常规 -> 常规线路；仅追新 -> 追新线路；通用 -> 看当前选中来源（active / active_src）。
    不再同时展示两台线路，避免泄露另一台的信息。
    """
    src = _src_of(b) if b else "1"
    r2 = _emby2_route()
    if src == "both":
        try:
            w = int(active or _bind_which(b) or 1)
        except Exception:
            w = 1
    else:
        w = 2 if src == "2" else 1
    if w == 2 and r2 is None:
        w = 1
    if w == 2:
        routes = [dict(r2)]
    else:
        routes = []
        for r in _emby_routes():
            rr = dict(r)
            rr["which"] = 1
            routes.append(rr)
    routes = routes[:8]
    for i, r in enumerate(routes):
        r["name"] = "极速主线路"
        r["main"] = (i == 0)
    return routes


def _route_ping(url, timeout=2.5):
    """测一条线路的延迟，失败返回 None。"""
    try:
        t0 = time.time()
        requests.get(
            url + "/web/favicon.ico", timeout=timeout, verify=False,
            headers={"User-Agent": _ROUTE_UA},
        )
        return int((time.time() - t0) * 1000)
    except Exception:
        return None


_SPEED_CACHE = {"key": "", "data": [], "at": 0.0}


def _route_speed_cached(routes, force: bool = False) -> list:
    key = ",".join(r["url"] for r in routes)
    now = time.time()
    if (not force) and key == _SPEED_CACHE["key"] and now - _SPEED_CACHE["at"] < 90:
        return _SPEED_CACHE["data"]
    data = _route_speed(routes)
    _SPEED_CACHE["key"] = key
    _SPEED_CACHE["data"] = data
    _SPEED_CACHE["at"] = now
    return data


def _route_speed(routes):
    """并发测速，避免几条线路串行把整条消息拖到十几秒。"""
    if not routes:
        return []
    from concurrent.futures import ThreadPoolExecutor
    out = [None] * len(routes)
    with ThreadPoolExecutor(max_workers=min(8, len(routes))) as pool:
        futs = [(pool.submit(_route_ping, r["url"]), i) for i, r in enumerate(routes)]
        for fut, i in futs:
            try:
                out[i] = fut.result(timeout=4)
            except Exception:
                out[i] = None
    return [(routes[i], out[i]) for i in range(len(routes))]


def cmd_status(bot, cid, args, platform="tg"):
    """服务器状态。含 Emby 线路，整页只给已绑定账号看。

    线路只显示当前生效来源的那一条，bot 内统一命名为「极速主线路」：
    仅常规 -> 常规实例线路；仅追新 -> 追新实例线路；通用 -> 看当前选中的线路（点常规/追新切换）。
    统计数字同样跟随当前来源；当前用户无权访问的实例不会出现在页面上。
    args 带 refresh 时强制绕过 45 秒缓存（点「刷新」按钮用）。
    """
    if not _require_bind(bot, cid, platform):
        return
    b = get_binding(cid)
    _enter_src(b)
    force = bool(args and any(str(a).lower() in ("refresh", "force", "1") for a in args))
    d = _status_snapshot(force=force)
    if not d["ok"]:
        return _say(bot, cid, "❌ 未配置 Emby 地址", platform, _start_kb(cid))

    lines = [
        "📡 <b>服务器状态</b>",
        "━━━━━━━━━━━━━━",
        f"当前在线：<b>{d['online']}</b> 人（近 5 分钟活跃）",
        f"正在播放：<b>{d['playing']}</b> 路",
        f"今日播放：<b>{d['today']}</b> 次",
    ]
    if d.get("error"):
        lines.append("")
        lines.append(f"⚠️ Emby 实时数据读取失败（{_e(d['error'])}），请管理员检查 Emby 连接/API Key")
    # 版本号属于运维信息，只对管理员显示
    if _can_manage(cid) and d["version"]:
        lines.append(f"⚙️ 服务版本：{_e(d['version'])}")

    # Emby 线路：和网页面板同一份配置，按账号来源过滤（未绑定的人进不来，函数入口已拦）
    try:
        # 和统计数字统一用线程上下文（函数开头 _enter_src 已按绑定来源设好），
        # 避免「数字来自 A 台、线路却按 B 台给」这种串台
        cur_w = _ctx_which()
        speeds = _route_speed_cached(_emby_routes_for(b, cur_w), force=force)
    except Exception as exc:
        logger.warning(f"[服务器状态] 线路测速失败: {exc}")
        speeds = []
    lines.append("")
    if speeds:
        lines.append("🌐 <b>Emby 线路</b>")
        for r, ms in speeds:
            star = " 📌" if r["main"] else ""
            # 服务器侧探测只判「通不通」：同机回环或 NAT 回流会把延迟放大，
            # 拿它当红黄绿灯会误伤，绿/黄/红交给用户面板的本地测速。
            if ms is None:
                lines.append(f"❌ {_e(r['name'])}{star} <b>超时</b>")
            else:
                lines.append(f"✅ {_e(r['name'])}{star} <b>{ms}ms</b>")
            lines.append(f"　<code>{_e(r['url'])}</code>")
        lines.append("<i>点地址可复制；延迟为服务器侧测速，仅供参考</i>")
    else:
        lines.append("🌐 <b>Emby 线路</b>：后台还没配置公网入口")
    # 以前这里直接复用 _start_kb，等于把整个主面板又贴一遍——和 /start 的按钮完全重复。
    nav = [[
        _btn("🔄 刷新", "u_srefresh"),
        _btn("♻️ 返回主菜单", "p_home"),
    ]]
    if _can_manage(cid):
        nav.append([_btn("⚙️ 管理菜单", "p_admin")])
    _say(bot, cid, "\n".join(lines), platform, {"inline_keyboard": nav})


# ==============================================================
# 茉莉币签到
# ==============================================================

def _checkin_kb() -> dict:
    """签到结果键盘：顺带给出兑换商店入口，领完币能直接花。"""
    return {"inline_keyboard": [
        [_btn("🛒 兑换商店", "p_store")],
        [_btn("♻️ 返回主菜单", "p_home")],
    ]}


def cmd_checkin(bot, cid, args, platform="tg"):
    if not _require_bind(bot, cid, platform):
        return
    b = get_binding(cid)
    uid, uname = _shared_uid(b), b["username"]   # 账号共享：每天只能签一次，两台币不叠加
    _ensure_shared_row(uid)

    conn = sqlite3.connect(DB_PATH, timeout=15)
    try:
        c = conn.cursor()
        cfg_rows = dict(c.execute(
            "SELECT key, value FROM point_config WHERE key IN "
            "('enable_points','checkin_min','checkin_max')"
        ).fetchall())
        if str(cfg_rows.get("enable_points", "1")) != "1":
            conn.close()
            return _say(bot, cid, "⚠️ 茉莉币系统当前未开启", platform)

        dup = c.execute(
            "SELECT 1 FROM point_logs WHERE user_id = ? AND action = '每日签到' "
            "AND date(created_at, 'localtime') = date('now', 'localtime')",
            (uid,),
        ).fetchone()
        if dup:
            conn.close()
            return _say(bot, cid, "✅ 今天已经签到过了，明天再来吧～", platform, _checkin_kb())

        lo = int(cfg_rows.get("checkin_min", 10) or 10)
        hi = int(cfg_rows.get("checkin_max", 30) or 30)
        reward = random.randint(lo, hi)

        row = c.execute(
            "SELECT points, sign_streak, last_checkin_date, growth FROM users_meta WHERE user_id = ?",
            (uid,)).fetchone()
        balance = int((row[0] if row else 0) or 0) + reward
        today = datetime.datetime.now().strftime("%Y-%m-%d")
        yday = (datetime.datetime.now() - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
        last_d = str(row[2] or "") if row else ""
        streak = (int(row[1] or 0) + 1) if (row and last_d[:10] == yday) else 1
        growth = (int(row[3] or 0) + 5) if row else 5
        shared_fields = {"points": balance, "sign_streak": streak,
                         "last_checkin_date": today, "growth": growth}
        if row:
            c.execute(
                "UPDATE users_meta SET points = ?, sign_streak = ?, last_checkin_date = ?, growth = ? "
                "WHERE user_id = ?",
                (balance, streak, today, growth, uid),
            )
        else:
            c.execute(
                "INSERT INTO users_meta (user_id, points, sign_streak, last_checkin_date, growth) "
                "VALUES (?, ?, ?, ?, ?)",
                (uid, balance, streak, today, growth),
            )
        _mirror_shared(uid, shared_fields, cur=c)
        c.execute(
            "INSERT INTO point_logs (user_id, username, action, amount, balance) VALUES (?, ?, ?, ?, ?)",
            (uid, uname, "每日签到", reward, balance),
        )
        conn.commit()
        conn.close()
        _say(bot, cid, f"🎁 <b>签到成功</b>\n\n本次获得 <b>{reward}</b> 茉莉币\n当前余额 <b>{balance}</b> 茉莉币", platform, _checkin_kb())
    except Exception as e:
        try:
            conn.close()
        except Exception:
            pass
        logger.error(f"[用户命令] 签到异常: {e}")
        _say(bot, cid, f"❌ 签到失败：{_e(e)}", platform)

# ==============================================================
# 茉莉币：余额 / 流水 / 商城
# 参考 Sakura_embyboss 的 coins / exchange 模块，
# 但价格与商品直接读面板 point_config.store_items，
# 保证「网页商城」和「Bot 商城」永远同一套配置、同一个余额。
# ==============================================================

def _point_conf() -> dict:
    try:
        rows = query_db("SELECT key, value FROM point_config") or []
        return {r["key"]: r["value"] for r in rows}
    except Exception:
        return {}


def _points_on() -> bool:
    return str(_point_conf().get("enable_points", "1")) == "1"


def _store_items() -> list:
    try:
        items = json.loads(_point_conf().get("store_items") or "[]")
        return items if isinstance(items, list) else []
    except Exception:
        return []


def _points_balance(uid) -> int:
    uid = _shared_key(uid)
    row = _user_row(uid)
    if not row or "points" not in row.keys():
        return 0
    try:
        return int(row["points"] or 0)
    except Exception:
        return 0


def _add_points(uid, uname, amount: int, action: str) -> int:
    """加减茉莉币并写流水，返回新余额（账号共享，两台一致不叠加）。"""
    uid = _shared_key(uid)
    _ensure_shared_row(uid)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    try:
        c = conn.cursor()
        row = c.execute("SELECT points FROM users_meta WHERE user_id = ?", (uid,)).fetchone()
        bal = int((row[0] or 0) if row else 0) + int(amount)
        if row:
            c.execute("UPDATE users_meta SET points = ? WHERE user_id = ?", (bal, uid))
        else:
            c.execute("INSERT INTO users_meta (user_id, points) VALUES (?, ?)", (uid, bal))
        _mirror_shared(uid, {"points": bal}, cur=c)
        c.execute(
            "INSERT INTO point_logs (user_id, username, action, amount, balance) VALUES (?,?,?,?,?)",
            (uid, uname, action, int(amount), bal),
        )
        conn.commit()
        return bal
    finally:
        conn.close()


def chat_of_user(uid):
    """按 Emby 用户 Id（原始或规范主键）反查绑定的 TG chat_id，用于主动推送。"""
    u = str(uid or "").strip()
    if not u:
        return None
    try:
        row = query_db(f"SELECT chat_id FROM {BIND_TABLE} WHERE user_id = ?", (u,), one=True)
        if row and row["chat_id"]:
            return str(row["chat_id"])
    except Exception:
        pass
    # 个人数据键是来源台的原始 Id；绑定挂在面板规范主键上，先归一再查
    try:
        from app.core import personal as _pm
        canon = _pm.canonical_of(u, q=query_db)
        if canon and canon != u:
            row = query_db(f"SELECT chat_id FROM {BIND_TABLE} WHERE user_id = ?", (canon,), one=True)
            if row and row["chat_id"]:
                return str(row["chat_id"])
    except Exception:
        pass
    # 兼容绑定行自带 emby1_id / emby2_id 的场景
    try:
        row = query_db(f"SELECT chat_id FROM {BIND_TABLE} WHERE emby1_id = ? OR emby2_id = ? LIMIT 1",
                       (u, u), one=True)
        if row and row["chat_id"]:
            return str(row["chat_id"])
    except Exception:
        pass
    return None


def ensure_request_notify_schema() -> None:
    """求片通知幂等记录与管理员消息索引。"""
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        conn.execute(
            """CREATE TABLE IF NOT EXISTS request_notification_log (
                tmdb_id INTEGER NOT NULL,
                season INTEGER NOT NULL DEFAULT 0,
                event TEXT NOT NULL,
                recipient TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                sent_at TEXT,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (tmdb_id, season, event, recipient)
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS request_admin_messages (
                tmdb_id INTEGER NOT NULL,
                season INTEGER NOT NULL DEFAULT 0,
                admin_chat_id TEXT NOT NULL,
                message_id INTEGER NOT NULL,
                base_text TEXT NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (tmdb_id, season, admin_chat_id)
            )"""
        )
        conn.commit()
        conn.close()
    except Exception as e:
        logger.warning(f"[求片] 通知表初始化失败: {e}")


try:
    ensure_request_notify_schema()
except Exception:
    pass


def _request_admin_keyboard(status: int, tid: int, season: int) -> dict:
    """按工单状态生成唯一一套管理员按钮，所有入口共用。"""
    mp_on = bool(str(cfg.get("moviepilot_url") or "").strip() and str(cfg.get("moviepilot_token") or "").strip())
    if status == 0:
        first = ([_btn("🚀 推送 MP", f"a_req_ok:{tid}_{season}"),
                  _btn("🖐 我来上片", f"a_req_take:{tid}_{season}")]
                 if mp_on else
                 [_btn("🖐 我来上片", f"a_req_take:{tid}_{season}")])
        rows = [first, [_btn("✖️ 拒绝", f"a_req_no:{tid}_{season}")]]
    elif status in (1, 4):
        rows = [[_btn("✅ 已上片完成", f"a_req_done:{tid}_{season}")]]
    else:
        rows = []
    return {"inline_keyboard": rows}


def _request_status_text(status: int, reason: str = "") -> str:
    labels = {
        0: "⏳ 待处理",
        1: "📥 已通过，等待下载",
        2: "✅ 已入库",
        3: f"❌ 已拒绝{f'：{reason}' if reason else ''}",
        4: "🖐 已接单，正在上片",
    }
    return labels.get(int(status or 0), "未知状态")


def _push_inapp_request_notice(uid, tid, season, status, media_title, reason=None) -> bool:
    """给请求者写一条站内铃铛通知；按 event=inapp:<status> 幂等，同一状态只写一次。"""
    event = f"inapp:{status}"
    icon, tail = _REQ_NOTICE.get(status, ("🎬", "状态更新"))
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        cur = conn.cursor()
        cur.execute(
            "SELECT status FROM request_notification_log WHERE tmdb_id=? AND season=? AND event=? AND recipient=?",
            (int(tid), int(season or 0), event, str(uid)),
        )
        old = cur.fetchone()
        if old and old[0] == "sent":
            conn.close()
            return False
        cur.execute(
            "INSERT INTO request_notification_log "
            "(tmdb_id, season, event, recipient, status, attempts, updated_at) "
            "VALUES (?, ?, ?, ?, 'pending', 1, CURRENT_TIMESTAMP) "
            "ON CONFLICT(tmdb_id, season, event, recipient) DO UPDATE SET "
            "status='pending', attempts=attempts+1, updated_at=CURRENT_TIMESTAMP",
            (int(tid), int(season or 0), event, str(uid)),
        )
        conn.commit()
        conn.close()
    except Exception as e:
        logger.warning(f"[求片通知] 站内通知幂等记录失败 uid={uid}: {e}")
        return False

    title = f"{icon} 《{media_title}》{tail}"
    if status == 2:
        msg = "直接搜片名就能看，不用再翻进度。"
    elif status == 3:
        msg = f"原因：{reason or '管理员未说明'}"
    elif status == 1:
        msg = "已通过，正在自动下载。"
    elif status == 4:
        msg = "已接单，管理员正在上片。"
    else:
        msg = "状态已更新。"
    ok = False
    err = None
    # 求片相关两台通用：站内铃铛按来源独立，所以给同账号每台原始 Id 各写一条
    try:
        from app.core import personal as _pm
        _targets = _pm.link_member_uids(str(uid), q=query_db) or [str(uid)]
    except Exception:
        _targets = [str(uid)]
    for _tu in _targets:
        try:
            add_sys_notification("request", title, msg, "/me", user_id=str(_tu))
            ok = True
        except Exception as e:
            err = str(e)[:200]
            logger.warning(f"[求片通知] 写站内通知失败 uid={_tu}: {e}")
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        conn.execute(
            "UPDATE request_notification_log SET status=?, sent_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP, last_error=? "
            "WHERE tmdb_id=? AND season=? AND event=? AND recipient=?",
            ("sent" if ok else "failed", err, int(tid), int(season or 0), event, str(uid)),
        )
        conn.commit()
        conn.close()
    except Exception:
        pass
    return ok


def notify_request_users(tid, season=0, status=0, reason=None, title=None, bot=None) -> dict:
    """按状态通知该工单所有求片人；同一状态只发送一次。"""
    try:
        tid, season, status = int(tid), int(season or 0), int(status or 0)
    except (TypeError, ValueError):
        return {"sent": 0, "failed": 0, "skipped": 0}
    if bot is None:
        try:
            from app.services.bot_service import bot as bot_instance
            bot = bot_instance
        except Exception as e:
            logger.warning(f"[求片] 无法取得通知 bot: {e}")
            return {"sent": 0, "failed": 0, "skipped": 0}
    row = query_db("SELECT title FROM media_requests WHERE tmdb_id = ? AND season = ?", (tid, season), one=True)
    media_title = title or (str(row["title"] or "") if row else f"TMDB {tid}")
    if season:
        media_title += f" 第{season}季"

    icon, tail = _REQ_NOTICE.get(status, ("🎬", "状态更新"))
    text = f"{icon} <b>{_e(media_title)}</b> {tail}"
    if status == 3:
        text += f"\n<i>原因：{_e(str(reason or '管理员未说明'))}</i>"
        text += "\n\n想看的别的还在，可以再点「➕ 我要求片」。"
    elif status == 2:
        text += "\n\n直接搜片名就能看，不用再翻进度。"
    elif status in (1, 4):
        text += "\n\n入库后我会再推一条，不用守着。"

    kb = {"inline_keyboard": [[
        _btn("🎯 我的求片", "u_requests"),
        _btn("🏠 主面板", "p_home"),
    ]]}
    result = {"sent": 0, "failed": 0, "skipped": 0}
    rows = query_db("SELECT DISTINCT user_id FROM request_users WHERE tmdb_id = ? AND season = ?", (tid, season)) or []
    if not rows:
        logger.info(f"[求片通知] tmdb={tid} s={season} 没有关联用户，跳过")
        return result
    send_private = getattr(bot, "send_private", None)
    with _REQ_EVENT_LOCKS.hold(("status", tid, season, status)):
        for ru in rows:
            uid = str(ru["user_id"] or "").strip()
            if not uid:
                continue
            prefs = get_notify_prefs(uid)
            # 站内铃铛通知（个人中心铃铛），与 TG 推送各自独立
            if prefs.get("req_inapp", True):
                try:
                    _push_inapp_request_notice(uid, tid, season, status, media_title, reason)
                except Exception as e:
                    logger.warning(f"[求片通知] 站内通知异常 uid={uid}: {e}")
            if not prefs.get("req_tg", True):
                result["skipped"] += 1
                continue
            chat = chat_of_user(uid)
            if not chat:
                result["failed"] += 1
                logger.warning(f"[求片] 用户未绑定 Telegram，无法通知 uid={uid} tmdb={tid} season={season}")
                continue
            recipient = str(chat)
            event = f"status:{status}"
            try:
                conn = sqlite3.connect(DB_PATH, timeout=15)
                cur = conn.cursor()
                cur.execute(
                    "SELECT status FROM request_notification_log WHERE tmdb_id=? AND season=? AND event=? AND recipient=?",
                    (tid, season, event, recipient),
                )
                old = cur.fetchone()
                if old and old[0] == "sent":
                    conn.close()
                    result["skipped"] += 1
                    continue
                cur.execute(
                    "INSERT INTO request_notification_log "
                    "(tmdb_id, season, event, recipient, status, attempts, updated_at) "
                    "VALUES (?, ?, ?, ?, 'pending', 1, CURRENT_TIMESTAMP) "
                    "ON CONFLICT(tmdb_id, season, event, recipient) DO UPDATE SET "
                    "status='pending', attempts=attempts+1, updated_at=CURRENT_TIMESTAMP",
                    (tid, season, event, recipient),
                )
                conn.commit()
                conn.close()
            except Exception as e:
                result["failed"] += 1
                logger.warning(f"[求片] 通知幂等记录失败 uid={uid}: {e}")
                continue
            ok = False
            err_text = ""
            try:
                if callable(send_private):
                    ok = bool(send_private(recipient, text, "HTML"))
                else:
                    bot.send_message(recipient, text, reply_markup=kb, platform="tg")
                    ok = True
            except Exception as e:
                err_text = str(e)[:200]
                logger.warning(f"[求片] 通知用户失败 chat={recipient} tmdb={tid} season={season}: {e}")
            try:
                conn = sqlite3.connect(DB_PATH, timeout=15)
                if ok:
                    conn.execute(
                        "UPDATE request_notification_log SET status='sent', sent_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP, last_error=NULL "
                        "WHERE tmdb_id=? AND season=? AND event=? AND recipient=?",
                        (tid, season, event, recipient),
                    )
                else:
                    conn.execute(
                        "UPDATE request_notification_log SET status='failed', last_error=?, updated_at=CURRENT_TIMESTAMP "
                        "WHERE tmdb_id=? AND season=? AND event=? AND recipient=?",
                        (err_text or "Telegram API rejected or unavailable", tid, season, event, recipient),
                    )
                conn.commit()
                conn.close()
            except Exception as e:
                logger.warning(f"[求片] 通知结果落库失败 chat={recipient}: {e}")
            result["sent" if ok else "failed"] += 1
    logger.info(f"[求片通知] tmdb={tid} s={season} status={status} {result}")
    return result


def change_request_status(tid, season, new_status, reason=None, source="", bot=None) -> dict:
    """所有 bot/网页入口共用的原子状态变更与用户通知服务。"""
    try:
        tid, season, new_status = int(tid), int(season or 0), int(new_status)
    except (TypeError, ValueError):
        return {"ok": False, "error": "无效的工单标识"}
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT tmdb_id, title, status, reject_reason FROM media_requests WHERE tmdb_id=? AND season=?",
            (tid, season),
        ).fetchone()
        if not row:
            return {"ok": False, "error": "工单不存在"}
        old_status = int(row["status"] or 0)
        if new_status in (1, 2, 4):
            vres = check_request_policy(row["title"] or "")
            if vres.get("blocked"):
                return {
                    "ok": False,
                    "error": (
                        f"该工单命中求片内容限制（{vres.get('category')}），不能通过/接单/入库；"
                        f"请使用拒绝理由「{vres.get('reason') or REQUEST_POLICY_REJECT_REASON}」处理"
                    ),
                    "policy_blocked": True,
                }
        # 兼容历史通知卡片：旧卡片曾同时展示「接单/完成」，因此允许 0 直接确认完成；
        # 新版面板不会展示这条捷径，但状态服务仍需安全、幂等地处理旧按钮。
        allowed = {0: {0, 1, 2, 3, 4}, 1: {1, 2, 3, 4}, 4: {2, 3, 4}, 2: {2}, 3: {3}}
        if new_status not in allowed.get(old_status, set()):
            return {"ok": False, "error": f"当前状态 {_request_status_text(old_status)}，不能变更为 {_request_status_text(new_status)}", "status": old_status}
        if new_status == 3:
            conn.execute(
                "UPDATE media_requests SET status=?, reject_reason=?, updated_at=CURRENT_TIMESTAMP WHERE tmdb_id=? AND season=? AND status=?",
                (new_status, reason or "管理员拒绝", tid, season, old_status),
            )
        else:
            conn.execute(
                "UPDATE media_requests SET status=?, updated_at=CURRENT_TIMESTAMP WHERE tmdb_id=? AND season=? AND status=?",
                (new_status, tid, season, old_status),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        logger.error(f"[求片] 状态更新失败 tmdb={tid} season={season}: {e}")
        return {"ok": False, "error": str(e)}
    finally:
        conn.close()
    changed = old_status != new_status
    if changed:
        try:
            notify_request_users(tid, season, new_status, reason=reason, title=row["title"], bot=bot)
        except Exception as e:
            logger.warning(f"[求片] 状态已更新但用户通知异常: {e}")
        try:
            sync_request_admin_messages(tid, season, new_status, reason=reason, title=row["title"])
        except Exception as e:
            logger.warning(f"[求片] 管理员卡片同步异常: {e}")
    return {"ok": True, "changed": changed, "old_status": old_status, "status": new_status, "title": row["title"]}


def sync_request_admin_messages(tid, season, status, reason=None, title=None) -> dict:
    """编辑所有管理员手里的该工单消息；数据库状态仍是最终事实。"""
    try:
        tid, season, status = int(tid), int(season or 0), int(status)
    except (TypeError, ValueError):
        return {"updated": 0, "failed": 0}
    token = str(cfg.get("tg_bot_token") or "").strip()
    if not token:
        return {"updated": 0, "failed": 0}
    rows = query_db(
        "SELECT admin_chat_id, message_id, base_text FROM request_admin_messages WHERE tmdb_id=? AND season=?",
        (tid, season),
    ) or []
    result = {"updated": 0, "failed": 0}
    for row in rows:
        text = f"{row['base_text']}\n\n━━━━━━━━━━━━━━\n{_request_status_text(status, reason)}"
        body = {"chat_id": row["admin_chat_id"], "message_id": int(row["message_id"]), "text": text,
                "parse_mode": "HTML", "reply_markup": _request_admin_keyboard(status, tid, season)}
        try:
            r = requests.post(f"https://api.telegram.org/bot{token}/editMessageText", json=body, timeout=10)
            data = r.json() if r.content else {}
            if r.status_code == 200 and data.get("ok"):
                result["updated"] += 1
            else:
                result["failed"] += 1
                logger.warning(f"[求片] 同步管理员卡片失败 chat={row['admin_chat_id']} message={row['message_id']}: {data.get('description') or r.status_code}")
        except Exception as e:
            result["failed"] += 1
            logger.warning(f"[求片] 同步管理员卡片异常 chat={row['admin_chat_id']} message={row['message_id']}: {e}")
    return result


def cmd_coins(bot, cid, args, platform="tg"):
    """我的茉莉币余额 + 最近流水（账号共享）。"""
    if not _require_bind(bot, cid, platform):
        return
    b = get_binding(cid)
    uid, uname = _shared_uid(b), b["username"]
    if not _points_on():
        return _say(bot, cid, "⚠️ 茉莉币系统当前未开启", platform)

    bal = _points_balance(uid)
    rows = query_db(
        "SELECT action, amount, balance, created_at FROM point_logs "
        "WHERE user_id = ? ORDER BY id DESC LIMIT 10",
        (uid,),
    ) or []

    lines = [
        "🍒 <b>我的茉莉币</b>",
        "━━━━━━━━━━━━━━",
        f"当前余额：<b>{bal}</b> 币",
        "",
    ]
    if rows:
        lines.append("<b>最近流水</b>")
        for r in rows:
            try:
                amt = int(r["amount"] or 0)
            except Exception:
                amt = 0
            sign = f"+{amt}" if amt > 0 else str(amt)
            when = str(r["created_at"] or "")[5:16]
            lines.append(f"• {_e(r['action'])}  <b>{sign}</b>  → {r['balance']}  <i>{when}</i>")
    else:
        lines.append("还没有流水，先点主菜单「✅ 每日签到」领币吧～")
    lines += ["", "🛒 花币：个人中心 →「🛒 兑换商店」"]
    _say(bot, cid, "\n".join(lines), platform)


def cmd_store(bot, cid, args, platform="tg"):
    """兑换商店入口（正常从个人中心「🛒 兑换商店」进入）。

    传入 all/list 时看后台 point_config 里配置的完整商品清单。以前这两页
    各卖一份同样的续期 / 注册码，等于两个门进两个柜台，货还是一样。
    """
    if not args or str(args[0]).lower() not in ("all", "全部", "list"):
        text, kb = _store_panel(cid)
        return _say(bot, cid, text, platform, kb)
    return _store_all_page(bot, cid, platform)


def _store_all_page(bot, cid, platform="tg"):
    """后台配置的商品清单（管理端「茉莉币 → 商城配置」）。"""
    if not _require_bind(bot, cid, platform):
        return
    b = get_binding(cid)
    uid = _shared_uid(b)
    if not _points_on():
        return _say(bot, cid, "⚠️ 茉莉币系统当前未开启", platform)

    items = _store_items()
    if not items:
        return _say(
            bot, cid,
            "🛒 商城还没上架商品。\n管理员可在面板「茉莉币 → 商城配置」里添加。",
            platform,
        )

    bal = _points_balance(uid)
    lines = ["🛒 <b>茉莉币商城</b>", "━━━━━━━━━━━━━━", f"我的余额：<b>{bal}</b> 币", ""]
    kb, row = [], []
    for it in items:
        try:
            cost = int(it.get("cost") or 0)
        except Exception:
            cost = 0
        name = str(it.get("name") or it.get("id") or "商品")
        enough = bal >= cost
        lines.append(f"{'✅' if enough else '🔒'} <b>{_e(name)}</b> — <b>{cost}</b> 币")
        if it.get("desc"):
            lines.append(f"   <i>{_e(it.get('desc'))}</i>")
        row.append({
            "text": f"{'🛒' if enough else '🔒'} {name[:10]}·{cost}币",
            "callback_data": f"u_buy:{it.get('id')}",
        })
        if len(row) == 2:
            kb.append(row)
            row = []
    if row:
        kb.append(row)
    lines += ["", "点下面按钮直接兑换，余额不足会提示。"]
    _say(bot, cid, "\n".join(lines), platform, {"inline_keyboard": kb})


def _do_buy(bot, cid, item_id, platform="tg"):
    """兑换：续期自动生效 / 其余一律自动发邀请码（人工对接已取消）。"""
    b = get_binding(cid)
    if not b:
        return _say(bot, cid, "🔒 请先在 /start 面板绑定账号（🔍 绑定TG）再兑换。", platform)
    uid, uname = _shared_uid(b), b["username"]
    if not _points_on():
        return _say(bot, cid, "⚠️ 茉莉币系统当前未开启", platform)

    item = next((x for x in _store_items() if str(x.get("id")) == str(item_id)), None)
    if not item:
        return _say(bot, cid, "❌ 商品不存在或已下架，去「个人中心 → 🛒 兑换商店」看看最新货架。", platform)

    cost = int(item.get("cost") or 0)
    name = str(item.get("name") or item.get("id"))
    bal = _points_balance(uid)
    if bal < cost:
        return _say(
            bot, cid,
            f"❌ <b>余额不足</b>\n\n需要 <b>{cost}</b> 币，你只有 <b>{bal}</b> 币。\n"
            f"点主菜单「✅ 每日签到」每天领币，或找管理员充值。",
            platform,
        )

    typ = str(item.get("type") or "invite")
    from app.services import admin_ops
    from app.services.admin_ops import OpError

    # ---------- 1) 续期 ----------
    if typ == "renew":
        exp, _left, _expired = _expire_info(uid)
        if exp in ("未设置", "未设置（长期）") or any(k in str(exp) for k in ("2099", "3000", "永久")):
            return _say(bot, cid, "ℹ️ 你的账号是<b>长期有效</b>，不需要续期，币省着点花。", platform)
        days = int(item.get("val") or 30)
        try:
            # 到期时间账号共享：续期同时顺延该账号所在的两台 Emby
            r = admin_ops.renew_user(uid, days, which=None)
        except OpError as e:
            return _say(bot, cid, f"❌ 续期失败：{_e(e)}\n本次未扣币。", platform)
        except Exception as e:
            return _say(bot, cid, f"❌ 续期失败：{_e(e)}\n本次未扣币。", platform)
        new_bal = _add_points(uid, uname, -cost, f"商城兑换: {name} (至 {r['expire']})")
        _say(
            bot, cid,
            f"🎉 <b>兑换成功</b>\n\n"
            f"🛒 商品：{_e(name)}\n"
            f"📅 新到期：<b>{_e(r['expire'])}</b>\n"
            f"💰 花费：{cost} 币，余额 <b>{new_bal}</b>",
            platform,
        )
        _notify_admins(bot, f"🎁 <b>商城兑换</b>\n\n👤 {_e(uname)}\n🛒 {_e(name)}\n💰 {cost} 币\n📅 已续期至 {_e(r['expire'])}")
        return

    # ---------- 2) 其余一律自动发邀请码 ----------
    # 原「仅扣费人工对接」已取消：任何非续期商品都当场发码，发不出就不扣币。
    if typ != "renew":
        days = int(item.get("val") or 30)
        try:
            codes = admin_ops.gen_invites(days, 1)
        except Exception as e:
            return _say(bot, cid, f"❌ 发码失败：{_e(e)}\n本次未扣币，请联系管理员。", platform)
        code = codes[0] if codes else ""
        if not code:
            # 发不出码就不许扣币（Bot 侧同网页商城保持一致）
            return _say(bot, cid, "❌ 发码失败：没生成出注册码\n本次未扣币，请联系管理员。", platform)
        new_bal = _add_points(uid, uname, -cost, f"商城兑换: {name} → {code}")
        _say(
            bot, cid,
            f"🎉 <b>兑换成功</b>\n\n"
            f"🎟 你的注册码：<code>{_e(code)}</code>\n"
            f"📅 账号时长：{days} 天\n"
            f"💰 花费：{cost} 币，余额 <b>{new_bal}</b>\n\n"
            f"给朋友用：<code>/register {_e(code)} 用户名</code>（bot 自动生成随机强密码）\n"
            f"或打开注册页：{(cfg.get('panel_url') or '').rstrip('/')}/invite/{_e(code)}",
            platform,
        )
        _notify_admins(bot, f"🎁 <b>商城兑换</b>\n\n👤 {_e(uname)}\n🛒 {_e(name)}\n🎟 已自动发码 {_e(code)}（{days} 天）")
        return



def cmd_rank(bot, cid, args, platform="tg"):
    """近 30 天观看时长排行榜（Sakura 的 uranks/srank 精简版）。"""
    if not _require_bind(bot, cid, platform):
        return
    cutoff = (datetime.datetime.now() - datetime.timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    rows = _usage_query(
        "SELECT UserId, SUM(PlayDuration) as dur, COUNT(*) as n FROM PlaybackActivity "
        f"WHERE DateCreated >= '{cutoff}' GROUP BY UserId ORDER BY dur DESC LIMIT 10"
    )
    if rows is None:
        return _say(bot, cid, "⚠️ 观看统计插件未启用，暂时没有排行榜数据。", platform)
    if not rows:
        return _say(bot, cid, "📊 近 30 天还没有观看记录。", platform)

    b = get_binding(cid)
    try:
        from app.services import admin_ops
        _w_rank = _bind_which(b) if b else 1
        name_map = {u["Id"]: u.get("Name") for u in admin_ops.list_emby_users(which=_w_rank)}
    except Exception:
        name_map = {}

    my_uid = _data_uid(b) if b else None

    lines = ["🏆 <b>近 30 天观看榜</b>", "━━━━━━━━━━━━━━"]
    rank_of_me = None
    for i, r in enumerate(rows, 1):
        ruid = r[0]
        uname = name_map.get(ruid) or "神秘用户"
        dur = _fmt_dur(r[1] if len(r) > 1 else 0)
        plays = int((r[2] if len(r) > 2 else 0) or 0)
        medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(i, f"{i}.")
        if my_uid and str(ruid) == str(my_uid):
            rank_of_me = i
            lines.append(f"{medal} <b>{_e(uname)}</b> ← 你  {dur} / {plays} 次")
        else:
            lines.append(f"{medal} {_e(uname)}  {dur} / {plays} 次")
    if my_uid and not rank_of_me:
        lines.append("\n你近 30 天还没上榜，去看点片子吧 👀")
    lines.append("\n<i>统计口径：Emby 播放记录，约 1 小时同步一次。</i>")
    _say(bot, cid, "\n".join(lines), platform)


def cmd_count(bot, cid, args, platform="tg"):
    """媒体库数量（Sakura 的 /count）。

    始终按账号来源展示对应实例：
      仅常规 -> 常规媒体库；仅追新 -> 追新媒体库；
      同时属于常规和追新（通用账号）-> 按当前选中的「常规 / 追新」展示。
    显式指定 which 再取地址与鉴权头，避免依赖线程上下文导致串台。
    """
    b = get_binding(cid)
    w = _bind_which(b) if b else 1
    try:
        allowed = _allowed_whichs(cid)
        if allowed and w not in allowed:
            w = allowed[0]
    except Exception:
        pass
    _SRC_CTX.which = w
    label = SRC_LABEL.get(w, "常规")
    host = _emby_base(w)
    if not host:
        return _say(bot, cid, f"❌ 未配置{label} Emby 地址", platform)
    try:
        res = requests.get(f"{host}/emby/Items/Counts", headers=_emby_headers(w), timeout=12)
        code = getattr(res, "status_code", 200)
        if code != 200:
            logger.warning(f"[媒体库统计] {label} Emby 返回 HTTP {code}")
            return _say(
                bot, cid,
                f"❌ 读取失败：{label} Emby 返回 HTTP {code}（请管理员检查 API Key / 服务状态）",
                platform,
            )
        d = res.json() or {}
    except Exception as e:
        return _say(bot, cid, f"❌ 读取失败：{_e(e)}", platform)

    def _n(k):
        try:
            return int(d.get(k) or 0)
        except Exception:
            return 0

    _say(
        bot, cid,
        f"📚 <b>{label}媒体库统计</b>\n"
        "━━━━━━━━━━━━━━\n"
        f"🗂 数据来源：<b>{label}媒体库</b>\n"
        f"🎬 电影：<b>{_n('MovieCount')}</b> 部\n"
        f"📺 剧集：<b>{_n('SeriesCount')}</b> 部\n"
        f"🎞 单集：<b>{_n('EpisodeCount')}</b> 集\n"
        f"🎵 音乐：<b>{_n('SongCount')}</b> 首\n"
        f"📦 合集：<b>{_n('BoxSetCount')}</b> 个",
        platform,
    )


# ==============================================================
# 求片
# ==============================================================

# status 语义与网页 /requests_admin 完全一致
_REQ_STATUS = {0: "⏳ 待处理", 1: "📥 已通过（待下载）", 2: "✅ 已入库", 3: "❌ 已拒绝", 4: "🖐 已接单，正在上片"}


# 求片状态变了要推给用户看的文案
_REQ_NOTICE = {
    1: ("📥", "已通过，正在自动下载"),
    2: ("✅", "已入库，可以看了"),
    3: ("❌", "被拒绝了"),
    4: ("🖐", "已接单，管理员正在上片"),
}


def _req_kb(cid) -> dict:
    return {"inline_keyboard": [[
        _btn("🎬 继续求片", "p_req_new"),
        _btn("♻️ 返回主菜单", "p_home"),
    ]]}


def _req_block_kb() -> dict:
    return {"inline_keyboard": [
        [_btn("📜 求片规则", "u_reqrules"), _btn("🔁 换个片名", "p_req_new")],
        [_btn("♻️ 返回主菜单", "p_home")],
    ]}


def _req_quota(user_id) -> int:
    """求片额度：-1 = 不限（默认），>=0 = 剩余可求片次数（账号通用）。"""
    try:
        row = query_db("SELECT req_quota FROM users_meta WHERE user_id = ?", (_shared_key(user_id),), one=True)
    except Exception:
        return -1
    if not row:
        return -1
    try:
        v = row["req_quota"]
    except Exception:
        return -1
    return -1 if v is None else int(v)


def _req_quota_txt(left: int) -> str:
    return "♾ 不限" if left < 0 else f"{left} 次"


def _my_req_rows(cid, limit=10):
    b = get_binding(cid)
    if not b:
        return []
    try:
        return query_db(
            "SELECT r.tmdb_id, r.title, r.season, r.status, r.created_at, r.reject_reason, r.media_type "
            "FROM media_requests r JOIN request_users u ON u.tmdb_id = r.tmdb_id AND u.season = r.season "
            "WHERE u.user_id = ? ORDER BY r.created_at DESC LIMIT ?",
            (_shared_uid(b), limit),
        ) or []
    except Exception as e:
        logger.warning(f"[求片] 读我的求片失败: {e}")
        return []


def _req_progress_label(status: int) -> str:
    """给求片进度查询页展示更明确的一步进度。"""
    return {
        0: "📝 进度：已提交，等待管理员审核",
        1: "📥 进度：已通过，正在自动下载",
        4: "🖐 进度：已接单，管理员正在上片",
        2: "✅ 进度：已入库，可以观看",
        3: "❌ 进度：已拒绝",
    }.get(int(status or 0), "📝 进度：处理中")


def _req_panel(cid) -> tuple:
    _b = get_binding(cid)
    if not _b:
        return (
            "📋 <b>求片进度查询</b>\n━━━━━━━━━━━━━━\n\n"
            "你还没有绑定 Emby 账号，绑定后才能提交求片和查看进度。\n"
            "请先发 <code>/start</code> 从主菜单绑定。",
            _start_kb(cid),
        )
    rows = _my_req_rows(cid)
    lines = ["📋 <b>求片进度查询</b>", "━━━━━━━━━━━━━━"]
    lines.append(f"👤 用户：<b>{_e(str(_b['username'] or '') or '未命名')}</b>")
    lines.append(f"🎟 求片额度：<b>{_req_quota_txt(_req_quota(_shared_uid(_b)))}</b>")
    lines.append(f"📊 已提交：<b>{len(rows)}</b> 条")
    lines.append("")
    if not rows:
        lines.append("当前还没有求片记录。")
        lines.append("点下方「🎬 继续求片」提交片名；管理员上片后会在 TG 通知你。")
    else:
        for i, r in enumerate(rows):
            title = str(r["title"] or "")
            season = int((r["season"] if "season" in r.keys() else 0) or 0)
            status = int((r["status"] if "status" in r.keys() else 0) or 0)
            title = _req_label(title, season, r["tmdb_id"] if "tmdb_id" in r.keys() else 0,
                               r["media_type"] if "media_type" in r.keys() else "movie")
            created = str(r["created_at"] or "")[:16] if "created_at" in r.keys() else ""
            lines.append(f"{i + 1}. <b>{_e(title)}</b>")
            lines.append(f"　 {_req_progress_label(status)}")
            if created:
                lines.append(f"　 🕘 提交时间：{_e(created)}")
            if status == 3 and "reject_reason" in r.keys() and r["reject_reason"]:
                lines.append(f"　 <i>原因：{_e(str(r['reject_reason']))}</i>")
            if status == 0:
                lines.append("　 <i>未审核前可在下方点「取消第%d条」自助取消</i>" % (i + 1))
            lines.append("")
        lines.append("状态变化会在 Telegram 主动通知你。")
    lines.append("")
    lines.append("📜 内容限制：不受理 18+、三级片、肉番、里番及其他成人色情向资源；不接受短剧。")
    kb_rows = []
    for i, r in enumerate(rows):
        status = int((r["status"] if "status" in r.keys() else 0) or 0)
        if status != 0:
            continue
        tid_v = int((r["tmdb_id"] if "tmdb_id" in r.keys() else 0) or 0)
        sea_v = int((r["season"] if "season" in r.keys() else 0) or 0)
        kb_rows.append([_btn(f"❌ 取消第{i + 1}条", f"u_req_cancel:{tid_v}:{sea_v}")])
    kb_rows.append([_btn("🎬 继续求片", "p_req_new"), _btn("♻️ 返回主菜单", "p_home")])
    return "\n".join(lines), {"inline_keyboard": kb_rows}


def cancel_user_request(uid, username, tmdb_id, season=0, source="bot"):
    """用户自助取消待审核求片：只允许 status=0，且只移除本人的 request_users 记录。

    - 还有其他用户求同一部：只退出这条求片，工单保留；
    - 没有其他用户了：整单删除（media_requests / app_requests 等），并清理管理员通知记录；
    - 发起人（最早登记者）取消时退回 1 次求片额度，以及网页端已扣但未退过的茉莉币。
    """
    uid = str(uid or "").strip()
    if not uid:
        return {"ok": False, "message": "未登录"}
    try:
        tid = int(tmdb_id)
        sea = int(season or 0)
    except Exception:
        return {"ok": False, "message": "参数错误"}
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    try:
        row = c.execute(
            "SELECT title, year, status, media_type FROM media_requests WHERE tmdb_id = ? AND season = ?",
            (tid, sea)).fetchone()
        if not row:
            conn.close()
            return {"ok": False, "message": "这条求片已经不存在了（可能已被管理员处理）"}
        mine = c.execute(
            "SELECT rowid AS rid FROM request_users WHERE tmdb_id = ? AND season = ? AND user_id = ? "
            "ORDER BY requested_at ASC, rowid ASC LIMIT 1", (tid, sea, uid)).fetchone()
        if not mine:
            conn.close()
            return {"ok": False, "message": "这不是你提交的求片，无法取消"}
        st = int(row["status"] or 0)
        if st != 0:
            conn.close()
            msg = {
                1: "这条求片已通过审核，正在自动下载，无法自行取消。如需撤销请联系管理员。",
                4: "这条求片已被接单，管理员正在上片，无法自行取消。如需撤销请联系管理员。",
                2: "这条求片已经入库，无法取消。",
                3: "这条求片已被拒绝，无需取消。",
            }.get(st, "这条求片正在处理中，无法自行取消。")
            return {"ok": False, "message": msg}
        title = str(row["title"] or "")
        first = c.execute(
            "SELECT user_id FROM request_users WHERE tmdb_id = ? AND season = ? "
            "ORDER BY requested_at ASC, rowid ASC LIMIT 1", (tid, sea)).fetchone()
        is_creator = bool(first and str(first["user_id"] or "") == uid)
        c.execute("DELETE FROM request_users WHERE tmdb_id = ? AND season = ? AND user_id = ?", (tid, sea, uid))
        c.execute("DELETE FROM app_requests WHERE tmdb_id = ? AND season = ? AND user_id = ?", (tid, sea, uid))
        left = c.execute("SELECT COUNT(*) AS n FROM request_users WHERE tmdb_id = ? AND season = ?", (tid, sea)).fetchone()
        remaining = int(left["n"] or 0) if left else 0
        full_deleted = remaining == 0
        if full_deleted:
            c.execute("DELETE FROM media_requests WHERE tmdb_id = ? AND season = ?", (tid, sea))
            c.execute("DELETE FROM app_requests WHERE tmdb_id = ? AND season = ?", (tid, sea))
            for _sql in ("DELETE FROM request_admin_messages WHERE tmdb_id = ? AND season = ?",
                         "DELETE FROM request_notification_log WHERE tmdb_id = ? AND season = ?"):
                try:
                    c.execute(_sql, (tid, sea))
                except Exception:
                    pass
        refund_quota = 0
        refund_points = 0
        if is_creator:
            qrow = c.execute("SELECT req_quota FROM users_meta WHERE user_id = ?", (uid,)).fetchone()
            if qrow is not None and qrow["req_quota"] is not None:
                try:
                    qv = int(qrow["req_quota"])
                except Exception:
                    qv = -1
                if qv >= 0:
                    _mirror_shared(uid, {"req_quota": qv + 1}, cur=c)
                    refund_quota = 1
            # 网页端提交扣过的茉莉币退回（只退还没退过的部分）
            try:
                titles = {title}
                for t in c.execute("SELECT title FROM app_requests WHERE tmdb_id = ? AND season = ?", (tid, sea)).fetchall():
                    if t["title"]:
                        titles.add(str(t["title"]))
                charges = 0
                refunds = 0
                for t in titles:
                    for pref in ("提交求片: ", "提交求片心愿: "):
                        r1 = c.execute(
                            "SELECT COALESCE(SUM(-amount),0) AS s FROM point_logs WHERE user_id = ? AND action = ? AND amount < 0",
                            (uid, pref + t)).fetchone()
                        charges += int(r1["s"] or 0) if r1 else 0
                    r2 = c.execute(
                        "SELECT COALESCE(SUM(amount),0) AS s FROM point_logs WHERE user_id = ? AND action = ? AND amount > 0",
                        (uid, "取消求片退回: " + t)).fetchone()
                    refunds += int(r2["s"] or 0) if r2 else 0
                extra = max(0, charges - refunds)
                if extra > 0:
                    prow = c.execute("SELECT points FROM users_meta WHERE user_id = ?", (uid,)).fetchone()
                    pnow = int((prow["points"] if prow else 0) or 0)
                    newp = pnow + extra
                    _mirror_shared(uid, {"points": newp}, cur=c)
                    c.execute(
                        "INSERT INTO point_logs (user_id, username, action, amount, balance) VALUES (?, ?, ?, ?, ?)",
                        (uid, str(username or ""), "取消求片退回: " + title, extra, newp))
                    refund_points = extra
            except Exception as e:
                logger.warning(f"[求片] 取消退回茉莉币异常: {e}")
        try:
            c.execute(
                "INSERT INTO admin_audit (action, target, detail, source, created_at) VALUES (?,?,?,?,?)",
                ("用户取消求片", title,
                 f"user={username} uid={uid} tmdb={tid} season={sea} 整单删除={full_deleted} 剩余={remaining} 退额度={refund_quota} 退币={refund_points}",
                 source, datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        except Exception:
            pass
        conn.commit()
    except Exception as e:
        try: conn.rollback()
        except Exception: pass
        try: conn.close()
        except Exception: pass
        logger.warning(f"[求片] 用户取消求片失败: {e}")
        return {"ok": False, "message": "取消失败，请稍后再试"}
    try: conn.close()
    except Exception: pass
    try:
        _notify_request_canceled(tid, sea, title, username, remaining)
    except Exception as e:
        logger.warning(f"[求片] 取消通知管理员异常: {e}")
    return {"ok": True, "title": title, "full_deleted": full_deleted, "remaining": remaining,
            "refund_quota": refund_quota, "refund_points": refund_points}


def _notify_request_canceled(tid, season, title, username, remaining=0):
    """用户取消求片后同步告知管理员，避免继续处理已撤销的工单。"""
    tail = ("ℹ️ 还有其他用户求这部，工单保留继续处理。" if remaining > 0
            else "✅ 已无其他用户求这部，工单已从队列移除，无需再处理。")
    body = (
        "🗑 <b>用户取消求片</b>\n"
        "━━━━━━━━━━━━━━\n"
        f"👤 用户：{_e(username)}\n"
        f"📺 内容：<b>{_e(title)}</b>{' 第%d季' % season if season else ''}\n"
        f"{tail}"
    )
    for aid in dict.fromkeys(_admin_ids()):
        try:
            _send_raw(aid, body, None)
        except Exception as e:
            logger.warning(f"[求片] 取消通知管理员 {aid} 失败: {e}")


def _req_cancel_target(cid, tmdb_id, season):
    b = get_binding(cid)
    if not b:
        return None, None, ("🔒 请先绑定账号。", _start_kb(cid))
    uid = _shared_uid(b)
    try:
        tid = int(tmdb_id)
        sea = int(season or 0)
    except Exception:
        return None, None, ("参数错误。", _req_kb(cid))
    try:
        row = query_db(
            "SELECT m.title, m.year, m.status, m.media_type, m.season, m.tmdb_id FROM media_requests m "
            "JOIN request_users u ON u.tmdb_id = m.tmdb_id AND u.season = m.season "
            "WHERE u.user_id = ? AND m.tmdb_id = ? AND m.season = ?",
            (uid, tid, sea), one=True)
    except Exception:
        row = None
    if not row:
        return None, None, ("这条求片已经不存在了（可能已被管理员处理或删除）。", _req_kb(cid))
    return b, row, None


def _req_cancel_ask(bot, cid, platform, tid, sea):
    b, row, err = _req_cancel_target(cid, tid, sea)
    if err:
        return _say(bot, cid, err[0], platform, err[1])
    st = int(row["status"] or 0)
    if st != 0:
        msg = {1: "已通过审核，正在自动下载", 4: "已被接单，管理员正在上片", 2: "已入库", 3: "已被拒绝"}.get(st, "正在处理中")
        return _say(bot, cid, f"⚠️ 这条求片{msg}，无法自助取消。\n如需撤销请联系管理员。", platform, _req_kb(cid))
    title = str(row["title"] or "")
    sea_v = int((row["season"] if "season" in row.keys() else sea) or 0)
    tid_v = int((row["tmdb_id"] if "tmdb_id" in row.keys() else tid) or 0)
    label = _req_label(title, sea_v, tid_v, str(row["media_type"] or "movie"))
    refund_txt = ""
    if _req_quota(_shared_uid(b)) >= 0:
        refund_txt = "\n\n🎟 取消后会退回 1 次求片额度。"
    kb = {"inline_keyboard": [
        [_btn("✅ 确认取消", f"u_req_cancel_do:{tid_v}:{sea_v}")],
        [_btn("↩️ 不取消，返回我的求片", "u_requests")],
    ]}
    return _say(
        bot, cid,
        "⚠️ <b>确认取消这条求片？</b>\n\n"
        f"📺 <b>{_e(label)}</b>\n\n"
        "取消后会从你的求片列表移除，管理员不会再处理它。" + refund_txt,
        platform, kb,
    )


def _req_cancel_apply(bot, cid, platform, tid, sea):
    b, row, err = _req_cancel_target(cid, tid, sea)
    if err:
        return _say(bot, cid, err[0], platform, err[1])
    uid = _shared_uid(b)
    res = cancel_user_request(uid, b["username"], tid, sea, source="bot")
    if not res.get("ok"):
        return _say(bot, cid, f"⚠️ {_e(str(res.get('message') or '取消失败'))}", platform, _req_kb(cid))
    lines = ["✅ <b>已取消求片</b>", "", f"📺 <b>{_e(str(res.get('title') or ''))}</b>"]
    if res.get("remaining"):
        lines.append(f"\n你已退出这条求片（还有 {int(res['remaining'])} 位用户也在求）。")
    else:
        lines.append("\n已从求片队列移除，管理员不会再处理。")
    if res.get("refund_quota"):
        lines.append(f"🎟 已退回求片额度 1 次，当前额度：{_req_quota_txt(_req_quota(uid))}")
    if res.get("refund_points"):
        lines.append(f"🪙 已退回 {int(res['refund_points'])} 茉莉币")
    lines.append("\n求错了的话，点「🎬 继续求片」重新提交就行。")
    return _say(bot, cid, "\n".join(lines), platform, _req_kb(cid))


def _norm_name(s: str) -> str:
    """片名归一化：去空格、标点、大小写，只留字母数字汉字。"""
    s = str(s or "").strip().lower()
    return re.sub(r"[\s\-_:：·,，.。!！?？'\"()（）\[\]【】+&]", "", s)


def _lib_has_tmdb(tmdb) -> dict:
    """库里是否已有这个 TMDB 条目（只算电影/剧集，排除人物）。"""
    host = _emby_base()
    if not host or not tmdb:
        return {}
    try:
        r = requests.get(
            f"{host}/emby/Items",
            params={
                "AnyProviderIdEquals": f"tmdb.{tmdb}", "Recursive": "true",
                "IncludeItemTypes": "Movie,Series", "Limit": 1,
                "Fields": "ProviderIds,ProductionYear", "api_key": cfg.get("emby_api_key"),
            },
            timeout=10,
        )
        items = (r.json() or {}).get("Items") or []
        if items:
            it = items[0]
            return {
                "name": it.get("Name") or "",
                "year": it.get("ProductionYear") or "",
                "kind": "series" if it.get("Type") == "Series" else "movie",
            }
    except Exception as e:
        logger.warning(f"[求片] TMDB id 查库失败: {e}")
    return {}


def _lib_has_title(title: str, year: str = "") -> dict:
    """片名兜底：库里条目没写 TMDB id 时也能挡住。

    只认同名（归一化后完全一致）且年份相差 ≤1 的条目，
    避免《沙丘》把《沙丘2》判成「已有」。
    """
    host = _emby_base()
    if not host or not title:
        return {}
    try:
        r = requests.get(
            f"{host}/emby/Items",
            params={
                "SearchTerm": title, "Recursive": "true",
                "IncludeItemTypes": "Movie,Series", "Limit": 12,
                "Fields": "ProviderIds,ProductionYear", "api_key": cfg.get("emby_api_key"),
            },
            timeout=10,
        )
        items = (r.json() or {}).get("Items") or []
    except Exception as e:
        logger.warning(f"[求片] 片名查库失败: {e}")
        return {}

    target = _norm_name(title)
    try:
        ty = int(str(year)[:4])
    except Exception:
        ty = 0
    for it in items:
        name = str(it.get("Name") or "")
        if _norm_name(name) != target:
            continue
        iy = int(it.get("ProductionYear") or 0)
        if ty and iy and abs(iy - ty) > 1:
            continue
        return {
            "name": name, "year": iy or "",
            "kind": "series" if it.get("Type") == "Series" else "movie",
            "tmdb": str(((it.get("ProviderIds") or {}).get("Tmdb")) or ""),
        }
    return {}


def _emby_key(which: int = 1) -> str:
    try:
        return str(_emby_headers(2 if int(which) == 2 else 1).get("X-Emby-Token") or "")
    except Exception:
        return ""


def _lib_series_seasons(tmdb="", title: str = "", year: str = "") -> set:
    """片库（两台合并）里该剧已有哪几季。

    先按 TMDB id 精确查；查不到且给了片名，再按「同名 + 年份±1」兜底。
    用于求片按季匹配：已有的季不再拦或直接标 ✅，缺的季放行让用户选。
    """
    tid = str(tmdb or "").strip()
    tlabel = _norm_name(title)
    try:
        ty = int(str(year or "")[:4])
    except Exception:
        ty = 0
    got = set()
    for w in (1, 2):
        host = _emby_base(w)
        key = _emby_key(w)
        if not host or not key:
            continue
        if not tid.isdigit() and not tlabel:
            continue
        try:
            params = {"Recursive": "true", "IncludeItemTypes": "Series", "Limit": 5,
                      "Fields": "ProviderIds,ProductionYear", "api_key": key}
            if tid.isdigit():
                params["AnyProviderIdEquals"] = f"tmdb.{tid}"
            else:
                params["SearchTerm"] = title
            r = requests.get(f"{host}/emby/Items", params=params, timeout=8)
            items = (r.json() or {}).get("Items") or []
            item = None
            for it in items:
                if str(it.get("Type") or "") != "Series":
                    continue
                if not tid.isdigit():
                    if _norm_name(it.get("Name")) != tlabel:
                        continue
                    try:
                        iy = int(it.get("ProductionYear") or 0)
                    except Exception:
                        iy = 0
                    if ty and iy and abs(iy - ty) > 1:
                        continue
                item = it
                break
            if not item:
                continue
            rr = requests.get(f"{host}/emby/Shows/{item.get('Id')}/Seasons",
                              params={"api_key": key}, timeout=8)
            if getattr(rr, "status_code", 0) != 200:
                continue
            for s in ((rr.json() or {}).get("Items") or []):
                try:
                    n = int(s.get("IndexNumber") or 0)
                except Exception:
                    n = 0
                if n > 0:
                    got.add(n)
        except Exception as e:
            logger.warning(f"[求片] 查片库季数失败 which={w} tmdb={tid} title={title!r}: {e}")
    return got


# 搜出来的候选先缓存，点按钮时按序号取（callback_data 只塞一个数字，避开 64 字节上限）
_REQ_CAND = {}
_REQ_CAND_TTL = 600


def _tmdb_api_key() -> str:
    return str(cfg.get("tmdb_api_key") or "").strip()


def _tmdb_get(path: str, params=None, timeout: float = 5.0):
    """调 TMDB v3 接口。启动时已装 DoH 解析补丁，能正常连上 api.themoviedb.org。

    失败返回 None（调用方降级用 Emby RemoteSearch）。
    """
    key = _tmdb_api_key()
    if not key:
        return None
    q = {"api_key": key, "language": "zh-CN"}
    q.update(params or {})
    kw = {"params": q, "timeout": timeout}
    proxy = str(cfg.get("proxy_url") or "").strip()
    if proxy:
        kw["proxies"] = {"http": proxy, "https": proxy}
    try:
        r = requests.get(f"https://api.themoviedb.org/3{path}", **kw)
        if getattr(r, "status_code", 0) == 200:
            return r.json() or {}
    except Exception as e:
        logger.warning(f"[求片] TMDB 接口失败 {path}: {e}")
    return None


_TMDB_ALT_CACHE = {}


def _tmdb_alt_titles(tmdb, kind) -> list:
    """TMDB 别名（如 Slow Horses 的 CN 别名「流人」），缓存 6 小时。"""
    try:
        tid = int(str(tmdb or "").strip())
    except Exception:
        return []
    if tid <= 0:
        return []
    ck = ("tv" if kind == "tv" else "movie", tid)
    hit = _TMDB_ALT_CACHE.get(ck)
    if hit and time.time() - hit[0] < 6 * 3600:
        return hit[1]
    path = f"/{'tv' if kind == 'tv' else 'movie'}/{tid}/alternative_titles"
    data = _tmdb_get(path, timeout=4.0) or {}
    raw = data.get("results") if kind == "tv" else data.get("titles")
    names = []
    for x in (raw or []):
        t = str((x or {}).get("title") or "").strip()
        if t and t not in names:
            names.append(t)
    names = names[:20]
    _TMDB_ALT_CACHE[ck] = (time.time(), names)
    return names


_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _cn_num(s) -> int:
    s = str(s or "").strip()
    if s.isdigit():
        return int(s)
    if not s:
        return 0
    if s in _CN_DIGITS:
        return _CN_DIGITS[s]
    if len(s) == 2 and s[0] == "十":
        return 10 + _CN_DIGITS.get(s[1], 0)
    if len(s) == 2 and s[1] == "十":
        return _CN_DIGITS.get(s[0], 0) * 10
    if len(s) == 3 and s[1] == "十":
        return _CN_DIGITS.get(s[0], 0) * 10 + _CN_DIGITS.get(s[2], 0)
    return 0


_SEASON_TAIL_RE = re.compile(
    r"[\s·\-_]*("
    r"第\s*([0-9]{1,2}|[零〇一二两三四五六七八九十]{1,3})\s*季"
    r"|season\s*([0-9]{1,2})"
    r"|s\s*([0-9]{1,2})"
    r")\s*$", re.I)


def _parse_season_query(title: str) -> tuple:
    """拆出片名末尾的季号：「流人 第二季」「流人 第5季」「流人 S5」→ ("流人", 5)。

    没写季、或拆完片名太短 → 原样返回 (title, 0)。
    """
    raw = str(title or "").strip()
    m = _SEASON_TAIL_RE.search(raw)
    if not m:
        return raw, 0
    num = m.group(2) or m.group(3) or m.group(4) or ""
    sea = _cn_num(num)
    base = raw[:m.start()].strip(" ·-_")
    if sea <= 0 or sea > 30 or len(base) < 2:
        return raw, 0
    return base, sea


def _tmdb_api_search(name: str, year: str = "", limit: int = 5):
    """TMDB 官方搜索（zh-CN）：片名/别名精确匹配 + 年份 + 热度排序。

    返回 None 表示接口不可用（调用方降级用 Emby RemoteSearch）。
    片名对不上时查别名（TMDB 里 Slow Horses 的 CN 别名是「流人」），
    这样用户搜中文名也能精确命中剧集本体，而不是被同名老电影截胡。
    """
    if not _tmdb_api_key() or not name:
        return None
    qn = _norm_name(name)
    cands = []
    ok = 0
    for path, kind in (("/search/movie", "movie"), ("/search/tv", "tv")):
        data = _tmdb_get(path, {"query": name, "include_adult": "false", "page": 1}, timeout=5.0)
        if data is None:
            continue
        ok += 1
        for it in ((data.get("results") or [])[:20]):
            it = it or {}
            tid = str(it.get("id") or "").strip()
            if not tid.isdigit():
                continue
            if kind == "tv":
                ttl = str(it.get("name") or it.get("original_name") or "").strip()
                y = str(it.get("first_air_date") or "")[:4]
            else:
                ttl = str(it.get("title") or it.get("original_title") or "").strip()
                y = str(it.get("release_date") or "")[:4]
            if not ttl:
                continue
            poster = str(it.get("poster_path") or "").strip()
            cands.append({
                "tmdb": tid, "title": ttl, "year": y, "kind": kind,
                "image": (f"https://image.tmdb.org/t/p/w500{poster}" if poster else ""),
                "overview": str(it.get("overview") or "")[:90],
                "popularity": float(it.get("popularity") or 0),
                "_exact": _norm_name(ttl) == qn,
                "_alt": "",
            })
    if not ok:
        return None
    todo, tv_n, mv_n = [], 0, 0
    for c in cands:
        if c["_exact"]:
            continue
        if c["kind"] == "tv" and tv_n < 12:
            tv_n += 1
            todo.append(c)
        elif c["kind"] == "movie" and mv_n < 8:
            mv_n += 1
            todo.append(c)
    if todo:
        try:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=8) as ex:
                alt_lists = list(ex.map(
                    lambda c: _tmdb_alt_titles(c["tmdb"], c["kind"]), todo))
        except Exception:
            alt_lists = [[] for _ in todo]
        for c, names in zip(todo, alt_lists):
            for a in names:
                if _norm_name(a) == qn:
                    c["_exact"] = True
                    c["_alt"] = a
                    break
    cands.sort(key=lambda x: (
        0 if x["_exact"] else 1,
        0 if (year and x["year"] == year) else 1,
        -(x.get("popularity") or 0),
        -int(x["year"] or 0),
    ))
    seen, out = set(), []
    for c in cands:
        k = (c["kind"], c["tmdb"])
        if k in seen:
            continue
        seen.add(k)
        alt = c.pop("_alt", "")
        if alt and _norm_name(c["title"]) != qn:
            c["title"] = alt
        c.pop("popularity", None)
        out.append(c)
    return out[:max(int(limit or 5), 5)]


def _tmdb_search(name: str, limit: int = 5, year: str = "") -> list:
    """求片候选搜索：优先 TMDB 官方接口（带别名/热度），不可用时降级 Emby RemoteSearch。"""
    try:
        items = _tmdb_api_search(name, year=year, limit=limit)
    except Exception as e:
        logger.warning(f"[求片] TMDB API 搜索异常，降级 Emby 搜索: {e}")
        items = None
    if items:
        return items[:limit]
    return _tmdb_search_emby(name, limit=limit, year=year)


def _tmdb_search_emby(name: str, limit: int = 5, year: str = "") -> list:
    """降级方案：用 Emby 服务端的 TMDB 元数据提供方做远程搜索，拿真实 TMDB id。

    `/Items/RemoteSearch/Movie|Series` 返回的 ProviderIds.Tmdb 就是真实 id。
    """
    host = _emby_base().rstrip("/")
    key = cfg.get("emby_api_key")
    if not host or not name:
        return []

    out = []
    for path, kind in (("/emby/Items/RemoteSearch/Movie", "movie"),
                       ("/emby/Items/RemoteSearch/Series", "tv")):
        try:
            r = requests.post(
                f"{host}{path}",
                params={"api_key": key},
                json={"SearchInfo": {"Name": name, "IncludePeople": False, "IncludeOverview": True}},
                timeout=12,
            )
            if r.status_code != 200:
                logger.warning(f"[求片] TMDB 搜索 {path} HTTP {r.status_code}")
                continue
            for it in (r.json() or []):
                tid = str(((it.get("ProviderIds") or {}).get("Tmdb")) or "").strip()
                title = str(it.get("Name") or "").strip()
                if not tid.isdigit() or not title:
                    continue
                out.append({
                    "tmdb": tid,
                    "title": title,
                    "year": str(it.get("ProductionYear") or ""),
                    "kind": kind,
                    "image": it.get("ImageUrl") or "",
                    "overview": str(it.get("Overview") or "")[:90],
                })
        except Exception as e:
            logger.warning(f"[求片] TMDB 搜索失败 {path}: {e}")

    low = _norm_name(name)
    out.sort(key=lambda x: (
        0 if _norm_name(x["title"]) == low else 1,
        0 if (year and x["year"] == year) else 1,
        -int(x["year"] or 0),
    ))
    seen, uniq = set(), []
    for x in out:
        if x["tmdb"] in seen:
            continue
        seen.add(x["tmdb"])
        uniq.append(x)
    return uniq[:limit]


# ==============================================================
# 求片自然语言意图 / 多数据源匹配
# ==============================================================

_REQUEST_PROVIDERS_READY = False
_REQ_SOURCE_LABEL = {"library": "Emby 库内", "tmdb": "Emby / TMDB"}


def _ensure_request_search_providers():
    """注册内置数据源；后续新增源只需 register_provider + 改配置顺序。"""
    global _REQUEST_PROVIDERS_READY
    if _REQUEST_PROVIDERS_READY:
        return
    request_search.register_provider("library", _prov_library, terminal=True)
    request_search.register_provider("tmdb", _prov_tmdb)
    _REQUEST_PROVIDERS_READY = True


def _prov_library(query, year, limit, ctx):
    """Emby 库内精确命中：先于求片，直接告诉用户库里已有。

    剧集按季判定：要的那季（或整部剧还有季）没入库时不算命中，继续走 TMDB 搜剧选季。
    """
    hit = _lib_has_title(query, year)
    if not hit:
        return {"status": "empty", "items": []}
    if hit.get("kind") == "series":
        try:
            season = int((ctx or {}).get("season") or 0)
        except Exception:
            season = 0
        have = _lib_series_seasons("", hit.get("name") or query, hit.get("year") or year)
        if season > 0:
            if have and season not in have:
                return {"status": "empty", "items": []}
        elif have:
            td = _tmdb_tv_seasons(hit.get("tmdb") or "")
            if td and not set(td) <= have:
                return {"status": "empty", "items": []}
    return {
        "status": "hit",
        "items": [{
            "title": hit.get("name") or query,
            "year": hit.get("year") or "",
            "kind": hit.get("kind") or "movie",
            "terminal": "in_library",
        }],
    }


def _prov_tmdb(query, year, limit, ctx):
    """TMDB 元数据搜索；候选按现有求片合规规则过滤。"""
    raw = _tmdb_search(query, limit=max(int(limit or 5), 5), year=year)
    items = []
    filtered = 0
    for it in raw:
        v = check_request_policy(it.get("title"), it.get("overview"))
        if v.get("blocked"):
            filtered += 1
            logger.info(f"[求片意图] 过滤违规候选 category={v.get('category')} tmdb={it.get('tmdb')}")
            continue
        items.append({
            "tmdb": it.get("tmdb") or "",
            "id": it.get("tmdb") or "",
            "title": it.get("title") or "",
            "year": it.get("year") or "",
            "kind": it.get("kind") or "movie",
            "overview": it.get("overview") or "",
            "image": it.get("image") or "",
        })
    return {"status": "hit" if items else "empty", "items": items, "filtered": filtered}


def _req_existing_info(user_id, item) -> dict:
    """查该 TMDB 是否已有求片工单，以及用户是否已经登记。"""
    tid = str(item.get("tmdb") or "").strip()
    if not tid.isdigit():
        return None
    try:
        rows = query_db(
            "SELECT season, status FROM media_requests WHERE tmdb_id = ? ORDER BY season",
            (int(tid),),
        ) or []
        if not rows:
            return None
        joined = query_db(
            "SELECT m.season FROM media_requests m "
            "JOIN request_users u ON u.tmdb_id = m.tmdb_id AND u.season = m.season "
            "WHERE m.tmdb_id = ? AND u.user_id = ?",
            (int(tid), str(user_id)),
        ) or []
        jseasons = set()
        for r in joined:
            jseasons.add(int((r["season"] if "season" in r.keys() else 0) or 0))
        parsed = []
        for r in rows:
            sea = int((r["season"] if "season" in r.keys() else 0) or 0)
            st = int((r["status"] if "status" in r.keys() else 0) or 0)
            parsed.append({"season": sea, "status": st, "joined": sea in jseasons})
        return {"rows": parsed, "joined": any(x["joined"] for x in parsed)}
    except Exception as e:
        logger.warning(f"[求片意图] 查重复工单失败: {e}")
        return None


def _req_duplicate_summary(info: dict) -> str:
    parts = []
    for r in (info or {}).get("rows") or []:
        sea = f"第{r['season']}季 " if r.get("season") else ""
        st = _REQ_STATUS.get(int(r.get("status") or 0), "处理中")
        mark = "你已登记" if r.get("joined") else "已有求片"
        parts.append(f"{mark} {sea}{st}")
    return "；".join(parts)


def _request_intent_library_text(res) -> str:
    it = (res.get("items") or [{}])[0]
    icon = "📺" if it.get("kind") == "tv" else "🎬"
    year = f"（{it['year']}）" if it.get("year") else ""
    return (
        "🚫 <b>库里已经有了，不需要求片</b>\n"
        "━━━━━━━━━━━━━━\n"
        f"🎬 意图：求片识别\n"
        f"🔎 关键词：<b>{_e(res.get('query'))}</b>\n"
        f"🖔 数据源：Emby 库内\n"
        f"📊 结果：\n\n"
        f"{icon} <b>{_e(it.get('title'))}</b>{year}\n"
        "状态：✅ 已在库中\n\n"
        "在 Emby 里搜索片名就可以看，不用求片。"
    )


def _request_intent_not_found_text(parsed, res) -> str:
    lines = [
        "🔎 <b>未找到匹配结果</b>",
        "━━━━━━━━━━━━━━",
        "🎬 意图：求片识别",
        f"🔎 关键词：<b>{_e(res.get('query'))}</b>"
        + (f"（年份 {_e(str(res.get('year')))}）" if res.get("year") else ""),
        f"🖔 已查数据源：{_e('、'.join(_REQ_SOURCE_LABEL.get(x, x) for x in (res.get('sources') or [])) or '无')}",
    ]
    if res.get("filtered"):
        lines.append(f"⚠️ 已按内容规则过滤 {res['filtered']} 条候选结果。")
    lines += [
        "",
        "没有找到完全同名或足够相关的条目。可以这样调整：",
        "• 检查片名是否写错，去掉副标题、季数或多余符号",
        "• 试试原名、英文名或常见译名",
        "• 加上年份提高准确度，如 <code>沙丘2 2024</code>",
        "• 不要用「好看」「最新」这类过于宽泛的词",
    ]
    return "\n".join(lines)


def _request_intent_duplicate_text(item, info) -> str:
    icon = "📺" if item.get("kind") == "tv" else "🎬"
    year = f"（{item['year']}）" if item.get("year") else ""
    summary = _req_duplicate_summary(info)
    return (
        "ℹ️ <b>你之前已经求过这部，不重复建单</b>\n"
        "━━━━━━━━━━━━━━\n"
        f"{icon} <b>{_e(item.get('title'))}</b>{year}\n"
        f"TMDB ID：<code>{_e(str(item.get('tmdb') or ''))}</code>\n"
        f"当前状态：{summary or '处理中'}\n\n"
        "不用重复提交；状态变化会通知你。\n"
        "可以在「我的求片」里看进度。"
    )


def _request_intent_result_text(parsed, res, dup_map):
    items = res.get("items") or []
    sources = "、".join(_REQ_SOURCE_LABEL.get(x, x) for x in (res.get("sources") or [])) or "—"
    fuzzy = bool(res.get("fuzzy"))
    lines = [
        "🎯 <b>求片识别结果</b>",
        "━━━━━━━━━━━━━━",
        f"🎬 意图：{_e(parsed.get('trigger') or '求片')}",
        f"🔎 关键词：<b>{_e(res.get('query'))}</b>"
        + (f"（年份 {_e(str(res.get('year')))}）" if res.get("year") else ""),
        f"🖔 数据源：{_e(sources)}",
        f"📊 匹配：{len(items)} 条" + ("（未完全匹配，以下为可能相关结果）" if fuzzy else "（含精确匹配）"),
    ]
    if res.get("filtered"):
        lines.append(f"⚠️ 已过滤 {res['filtered']} 条不符合求片内容规则的结果。")
    rows = []
    for i, x in enumerate(items):
        icon = "📺" if x.get("kind") == "tv" else "🎬"
        year = f"（{x['year']}）" if x.get("year") else ""
        score = int(round(float(x.get("score") or 0) * 100))
        match = {"exact": "精确匹配", "close": "接近匹配"}.get(x.get("match"), "可能相关")
        lines.append("")
        lines.append(f"{i + 1}. {icon} <b>{_e(x.get('title'))}</b>{year}")
        lines.append(f"　　{match} · 匹配度 {score}% · TMDB <code>{_e(str(x.get('tmdb') or '—'))}</code>")
        if x.get("overview"):
            lines.append(f"　　<i>{_e(x.get('overview', '')[:60])}</i>")
        dup = dup_map.get(str(x.get("tmdb") or ""))
        if dup:
            lines.append(f"　　ℹ️ {_e(_req_duplicate_summary(dup))}")
        rows.append([_btn(f"{i + 1}. {icon} {x['title']}{year}"[:56], f"p_req_pick:{i}")])
    rows.append([_btn("🔁 换个关键词", "p_req_new"), _btn("♻️ 返回主菜单", "p_home")])
    lines += ["", "点下方条目确认提交；剧集下一步会让你选季。"]
    return "\n".join(lines), {"inline_keyboard": rows}


def handle_request_intent(text: str, cid, platform, bot) -> bool:
    """识别自然语言求片意图并给出结构化匹配结果。

    输入参数：
    - text      用户原始消息（如「求完片 沙丘2 2024」「有没有 沙丘2」「沙丘2」）
    - cid       会话/chat id
    - platform  tg / wecom 等
    - bot       发送消息的 Bot 实例
    返回值 True 表示此消息已被该功能消费。
    """
    try:
        if not bool(cfg.get("request_intent_enabled", True)):
            return False
        allow_plain = bool(cfg.get("request_intent_plain_text", True))
        parsed = request_search.parse_intent(text, allow_plain=allow_plain)
        if not parsed:
            return False
        if parsed.get("invalid"):
            if parsed.get("reason") == "need_query":
                _say(bot, cid,
                     "🔁 <b>要查什么片？</b>\n把片名或关键词跟在后面，例：<code>求片 沙丘2 2024</code>\n也可以直接发片名，如 <code>沙丘2</code>。",
                     platform, _req_block_kb())
            else:
                _say(bot, cid, "🔁 <b>片名太短</b>\n请至少输入两个字，例：<code>求片 沙丘2 2024</code>", platform, _req_block_kb())
            return True
        query = parsed.get("query") or ""
        year = parsed.get("year") or ""
        # 「流人 第二季 / 流人 S5」→ 片名「流人」+ 目标季号 5（按对应季匹配求片）
        query, want_season = _parse_season_query(query)
        b = get_binding(cid)
        if not b:
            if parsed.get("plain"):
                return False
            _require_bind(bot, cid, platform)
            return True

        vres = check_request_policy(query)
        if vres.get("blocked"):
            logger.warning(f"[求片意图] 拦截违规搜索词 category={vres.get('category')} user={b['user_id']}")
            _say(bot, cid, _req_policy_block_message(), platform, _req_block_kb())
            return True

        _ensure_request_search_providers()
        res = request_search.search_request(query, year=year, ctx={"season": want_season})
        status = res.get("status")
        if status == "terminal":
            _say(bot, cid, _request_intent_library_text(res), platform, _req_kb(cid))
            return True
        if status == "invalid":
            _say(bot, cid, "🔁 片名太短，请至少两个字。", platform, _req_block_kb())
            return True
        if status == "error":
            logger.warning(f"[求片意图] 数据源异常: {res.get('errors')}")
            _say(bot, cid, "🔴 <b>数据源暂时不可用</b>\n请稍后再试，或联系管理员。", platform, _req_kb(cid))
            return True
        if status == "not_found":
            _say(bot, cid, _request_intent_not_found_text(parsed, res), platform,
                 {"inline_keyboard": [[_btn("🔁 换个关键词", "p_req_new"), _btn("♻️ 返回主菜单", "p_home")]]})
            return True

        items = res.get("items") or []
        dup_map = {}
        for it in items:
            inf = _req_existing_info(_shared_uid(b), it)
            if inf and it.get("tmdb"):
                dup_map[str(it["tmdb"])] = inf

        # 重复请求：单一精确电影且本人已登记 → 直接提示，不再给出提交按钮
        if len(items) == 1:
            it0 = items[0]
            inf0 = dup_map.get(str(it0.get("tmdb") or ""))
            if (it0.get("match") == "exact" and it0.get("kind") == "movie"
                    and inf0 and inf0.get("joined")):
                _say(bot, cid, _request_intent_duplicate_text(it0, inf0), platform, _req_kb(cid))
                return True

        _REQ_CAND[str(cid)] = {"at": time.time(), "items": items, "season": want_season}
        payload = _request_intent_result_text(parsed, res, dup_map)
        _say(bot, cid, payload[0], platform, payload[1])
        return True
    except Exception as e:
        logger.error(f"[求片意图] 处理异常: {e}\n{traceback.format_exc()}")
        return False


_TV_SEASONS_CACHE = {}
_TV_SEASONS_DOWN_AT = 0.0


def _tmdb_tv_seasons(tid) -> list:
    """TMDB 剧集的常规季号列表（排除特别篇第 0 季）；拿不到返回 []，结果缓存。

    若 TMDB 整体不可达（超时/异常），10 分钟内不再发起网络请求，避免列表页逐条等待超时。
    """
    global _TV_SEASONS_DOWN_AT
    try:
        tid_i = int(tid)
    except Exception:
        return []
    if tid_i <= 0:
        return []
    now = time.time()
    hit = _TV_SEASONS_CACHE.get(tid_i)
    if hit and now - hit[0] < (3600 if hit[1] else 300):
        return hit[1]
    seasons = []
    key = str(cfg.get("tmdb_api_key") or "").strip()
    if key and (now - _TV_SEASONS_DOWN_AT >= 600):
        try:
            proxy = str(cfg.get("proxy_url") or "").strip()
            kw = {"params": {"api_key": key, "language": "zh-CN"}, "timeout": 2.5}
            if proxy:
                kw["proxies"] = {"http": proxy, "https": proxy}
            r = requests.get(f"https://api.themoviedb.org/3/tv/{tid_i}", **kw)
            if getattr(r, "status_code", 0) == 200:
                for s in ((r.json() or {}).get("seasons") or []):
                    try:
                        sn = int(s.get("season_number") or 0)
                    except Exception:
                        sn = 0
                    if sn > 0:
                        seasons.append(sn)
            else:
                _TV_SEASONS_DOWN_AT = time.time()
        except Exception as e:
            _TV_SEASONS_DOWN_AT = time.time()
            logger.warning(f"[求片] TMDB 剧集季数查询失败 tmdb={tid_i}: {e}")
    seasons = sorted(set(seasons))
    _TV_SEASONS_CACHE[tid_i] = (now, seasons)
    return seasons


def _season_span_text(season_nums) -> str:
    """季号列表转可读文本：[1,2,3,4]→'第1–4季'；[1,3]→'第1、3季'；[1]→'第1季'。"""
    nums = []
    for x in (season_nums or []):
        try:
            n = int(x)
        except Exception:
            continue
        if n > 0:
            nums.append(n)
    nums = sorted(set(nums))
    if not nums:
        return ""
    if len(nums) == 1:
        return f"第{nums[0]}季"
    if nums == list(range(nums[0], nums[-1] + 1)):
        return f"第{nums[0]}–{nums[-1]}季"
    return "第" + "、".join(str(n) for n in nums) + "季"


def _req_label(title, sea, tid=0, mt="movie") -> str:
    """求片条目标题：单季显示第N季；整季求片显示 TMDB 实际季号范围，不写「整部剧」。"""
    if sea:
        return f"{title} 第{sea}季"
    if str(mt or "") == "tv":
        _seas = _tmdb_tv_seasons(tid)
        if _seas:
            return f"{title} {_season_span_text(_seas)}"
    return title


def _notify_new_request(tid, season, title, username, kind="movie", year=""):
    """统一向每位管理员发送一条新求片卡片，并记录消息 ID 供后续同步。"""
    mp_on = bool(str(cfg.get("moviepilot_url") or "").strip() and str(cfg.get("moviepilot_token") or "").strip())
    web = _admin_web_url()

    if mp_on:
        first = [_btn("🚀 推送 MP", f"a_req_ok:{tid}_{season}"),
                 _btn("🖐 我来上片", f"a_req_take:{tid}_{season}")]
        tail = "🚀 已配 MoviePilot，点左边自动下。"
    else:
        first = [_btn("🖐 我来上片", f"a_req_take:{tid}_{season}")]
        tail = "🖐 手动上片模式：接单后会出现「✅ 已上片完成」。"

    kbd = [first, [_btn("✖️ 拒绝", f"a_req_no:{tid}_{season}")]]
    if web:
        kbd.append([_view_btn("💻 网页工单大厅", f"{web}/requests_admin")])

    try:
        tid_num = int(tid)
    except Exception:
        tid_num = 0
    if tid_num > 0:
        _tmlink = _tmdb_link(tid_num, kind)
        tmdb_line = f'🆔 TMDB：<a href="{_tmlink}">tmdb.{tid_num}</a>'
    else:
        tmdb_line = "🆔 TMDB：<i>未匹配（人工求片）</i>"
    year_txt = f"（{str(year).strip()}）" if str(year or "").strip() else ""
    if season:
        season_txt = f" 第{season}季"
    elif kind == "tv":
        _seas = _tmdb_tv_seasons(tid_num)
        season_txt = f" {_season_span_text(_seas)}" if _seas else "（全季·季数未取到）"
    else:
        season_txt = ""
    text = (
        "🎯 <b>收到新求片</b>\n"
        "━━━━━━━━━━━━━━\n"
        f"👤 用户：{_e(username)}\n"
        f"📺 内容：<b>{_e(title)}</b>{year_txt}{season_txt}\n"
        f"{tmdb_line}\n\n"
        f"{tail}"
    )
    result = {"sent": 0, "failed": 0, "skipped": 0}
    with _REQ_EVENT_LOCKS.hold(("new", int(tid), int(season or 0))):
        for aid in dict.fromkeys(_admin_ids()):
            recipient = str(aid)
            event = "new_request"
            try:
                conn = sqlite3.connect(DB_PATH, timeout=15)
                cur = conn.cursor()
                cur.execute(
                    "SELECT status FROM request_notification_log WHERE tmdb_id=? AND season=? AND event=? AND recipient=?",
                    (int(tid), int(season or 0), event, recipient),
                )
                old = cur.fetchone()
                if old and old[0] == "sent":
                    conn.close()
                    result["skipped"] += 1
                    continue
                cur.execute(
                    "INSERT INTO request_notification_log "
                    "(tmdb_id, season, event, recipient, status, attempts, updated_at) "
                    "VALUES (?, ?, ?, ?, 'pending', 1, CURRENT_TIMESTAMP) "
                    "ON CONFLICT(tmdb_id, season, event, recipient) DO UPDATE SET "
                    "status='pending', attempts=attempts+1, updated_at=CURRENT_TIMESTAMP",
                    (int(tid), int(season or 0), event, recipient),
                )
                conn.commit()
                conn.close()
                response = _send_raw(aid, text, {"inline_keyboard": kbd})
                if not response.get("ok"):
                    raw = response.get("description") or "Telegram API rejected or unavailable"
                    try:
                        conn = sqlite3.connect(DB_PATH, timeout=15)
                        conn.execute(
                            "UPDATE request_notification_log SET status='failed', last_error=?, updated_at=CURRENT_TIMESTAMP "
                            "WHERE tmdb_id=? AND season=? AND event=? AND recipient=?",
                            (str(raw)[:200], int(tid), int(season or 0), event, recipient),
                        )
                        conn.commit()
                        conn.close()
                    except Exception:
                        pass
                    result["failed"] += 1
                    continue
                message_id = ((response.get("result") or {}).get("message_id"))
                if message_id:
                    conn = sqlite3.connect(DB_PATH, timeout=15)
                    conn.execute(
                        "INSERT INTO request_admin_messages (tmdb_id, season, admin_chat_id, message_id, base_text, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP) ON CONFLICT(tmdb_id, season, admin_chat_id) DO UPDATE SET "
                        "message_id=excluded.message_id, base_text=excluded.base_text, updated_at=CURRENT_TIMESTAMP",
                        (int(tid), int(season or 0), recipient, int(message_id), text),
                    )
                    conn.execute(
                        "UPDATE request_notification_log SET status='sent', sent_at=CURRENT_TIMESTAMP, last_error=NULL, updated_at=CURRENT_TIMESTAMP "
                        "WHERE tmdb_id=? AND season=? AND event=? AND recipient=?",
                        (int(tid), int(season or 0), event, recipient),
                    )
                    conn.commit()
                    conn.close()
                result["sent"] += 1
            except Exception as e:
                result["failed"] += 1
                logger.warning(f"[求片] 通知管理员 {aid} 失败: {e}")
    if result["failed"]:
        logger.warning(f"[求片] 新单通知未完全送达 tmdb={tid} season={season}: {result}")
    return result


def _send_raw(cid, text, keyboard=None):
    """发送 Telegram 管理员卡片并严格检查 Telegram 返回值。"""
    token = str(cfg.get("tg_bot_token") or "").strip()
    if not token:
        logger.warning(f"[求片] 未配置 tg_bot_token，无法通知管理员 chat={cid}")
        return {"ok": False, "description": "missing tg_bot_token"}
    body = {"chat_id": cid, "text": text, "parse_mode": "HTML",
            "disable_web_page_preview": True}
    if keyboard:
        body["reply_markup"] = keyboard
    try:
        _tg_rate_acquire()
        response = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", json=body, timeout=10)
        data = response.json() if response.content else {}
        if response.status_code != 200 or not data.get("ok"):
            logger.warning(f"[求片] Telegram 管理员通知失败 chat={cid}: {data.get('description') or response.status_code}")
            return {"ok": False, "description": data.get("description") or str(response.status_code)}
        return data
    except Exception as e:
        logger.warning(f"[求片] Telegram 管理员通知异常 chat={cid}: {e}")
        return {"ok": False, "description": str(e)}


def _submit_request(bot, cid, platform, title, kind="movie"):
    """用户输入片名 → 走 TMDB 搜候选，让他点选真实条目。

    不再接受「自己敲个名字就当求片」：所有求片必须落到真实 TMDB id 上，
    这样管理员才知道要上哪部，网页工单也能和 TMDB 对上。
    """
    b = get_binding(cid)
    if not b:
        return _require_bind(bot, cid, platform)

    title = (title or "").strip()[:80]
    if len(title) < 2:
        return _ask(
            bot, cid, platform, "request",
            "🎯 片名至少两个字，再发一次。\n可带年份，如 <code>沙丘2 2024</code>。",
        )

    # 求片内容限制：搜索词与片名先过合规规则，命中直接拦截（不搜、不建单、不扣额度）。
    vres = check_request_policy(title)
    if vres.get("blocked"):
        logger.warning(f"[求片] 拦截违规搜索词 category={vres.get('category')} user={b['user_id']}")
        return _say(bot, cid, _req_policy_block_message(), platform, _req_block_kb())

    # 「流人 第2季 / S2」拆出目标季号；「片名 2024」这种写法把年份拆出来当排序权重
    title, want_season = _parse_season_query(title)
    want_year = ""
    m = re.search(r"\s((?:19|20)\d{2})$", title)
    if m:
        want_year = m.group(1)
        title = title[:m.start()].strip() or title

    raw_items = _tmdb_search(title, year=want_year)
    items = []
    filtered_n = 0
    for it in raw_items:
        v = check_request_policy(it.get("title"), it.get("overview"))
        if v.get("blocked"):
            filtered_n += 1
            logger.info(f"[求片] 过滤违规候选 category={v.get('category')} tmdb={it.get('tmdb')}")
            continue
        items.append(it)
    if not items:
        if filtered_n:
            return _say(bot, cid, _req_policy_block_message(), platform, _req_block_kb())
        return _say(
            bot, cid,
            f"🔎 <b>TMDB 没搜到</b>《{_e(title)}》\n\n"
            "换个片名或加年份再试：\n"
            "<code>沙丘2 2024</code>　<code>漫长的季节</code>",
            platform,
            {"inline_keyboard": [[_btn("🔁 重新搜索", "p_req_new"), _btn("♻️ 返回主菜单", "p_home")]]},
        )

    _REQ_CAND[str(cid)] = {"at": time.time(), "items": items, "season": want_season}
    _panel_send(bot, cid, platform, _req_candidates(title, items, filtered_n))


def _req_candidates(name, items, filtered_n: int = 0) -> tuple:
    lines = [
        f"🔎 <b>TMDB 搜索：{_e(name)}</b>",
        "━━━━━━━━━━━━━━",
        "点一个提交（条目来自 TMDB，不是随便敲个名字）：",
        "",
    ]
    if filtered_n:
        lines.insert(2, f"⚠️ 已过滤 {filtered_n} 条不符合求片内容规则的结果。")
    rows = []
    for i, x in enumerate(items):
        icon = "📺" if x.get("kind") == "tv" else "🎬"
        year = f"（{x['year']}）" if x.get("year") else ""
        lines.append(f"{i + 1}. {icon} <b>{_e(x['title'])}</b>{year}")
        if x.get("overview"):
            lines.append(f"　　<i>{_e(x['overview'][:60])}</i>")
        rows.append([_btn(f"{i + 1}. {icon} {x['title']}{year}"[:56], f"p_req_pick:{i}")])
    rows.append([_btn("🔁 换个片名再搜", "p_req_new"), _btn("♻️ 返回主菜单", "p_home")])
    return "\n".join(lines), {"inline_keyboard": rows}


def _req_cand_index(cid, tmdb) -> int:
    """从候选缓存里按 TMDB id 找回序号（给季选择按钮拼回调）。"""
    st = _REQ_CAND.get(str(cid)) or {}
    for i, it in enumerate(st.get("items") or []):
        if str((it or {}).get("tmdb") or "") == str(tmdb):
            return i
    return -1


def _ask_tv_season(bot, cid, platform, item, idx: int = -1, note: str = ""):
    """剧集选季页：列出总季数 + 片库已有/尚缺，季按钮点一下直接求那一季。

    片库已有的季标 ✅（点了会被按季查重拦下）；只有整部剧都不在片库时才给「全季」按钮。
    仍然兼容回数字选季（pending=req_season）。
    """
    item = item or {}
    tid = str(item.get("tmdb") or "").strip()
    title = str(item.get("title") or "").strip()
    year = str(item.get("year") or "")
    seas = _tmdb_tv_seasons(tid)
    have = _lib_series_seasons(tid, title, year)
    if idx is None or int(idx) < 0:
        idx = _req_cand_index(cid, tid)
    missing = [s for s in seas if s not in have]
    lines = []
    if note:
        lines += [note, ""]
    lines.append(f"📺 <b>{_e(title)}</b>{f'（{_e(year)}）' if year else ''}")
    if seas:
        lines.append(f"共 {len(seas)} 季：{_season_span_text(seas)}")
    else:
        lines.append("季数暂未取到，可直接回季号数字（<code>1</code> / <code>2</code> …）。")
    if have:
        lines.append(f"片库已有：{_season_span_text(sorted(have))}")
        if missing:
            lines.append(f"尚缺：{_season_span_text(missing)}")
    if seas and have and not missing:
        lines += ["", "这部剧各季片库都有了，无需再求。"]
    else:
        lines += ["", "选择要哪一季：点下方按钮（对应季直接下单），或直接回季号数字"
                      + ("；全季回 <code>0</code>。" if not have else "。")]
    rows = []
    if seas and idx is not None and int(idx) >= 0:
        row = []
        for s in seas:
            mark = " ✅" if s in have else ""
            row.append(_btn(f"第{s}季{mark}", f"p_req_s:{int(idx)}:{s}"))
            if len(row) == 3:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        if not have:
            rows.append([_btn("📚 全季（全部 %d 季）" % len(seas), f"p_req_s:{int(idx)}:0")])
    elif idx is not None and int(idx) >= 0 and not have:
        rows.append([_btn("📚 全季", f"p_req_s:{int(idx)}:0")])
    rows.extend(_ask_kb().get("inline_keyboard") or [])
    mid = _say_page(bot, cid, platform, "\n".join(lines), {"inline_keyboard": rows})
    extra = {"tmdb": tid, "title": title, "year": year,
             "image": item.get("image", ""), "seasons": seas, "idx": idx}
    if mid:
        extra["page_mid"] = mid
    _pending_set(cid, "req_season", **extra)


def _req_pick(bot, cid, platform, idx: int):
    """用户点了某条 TMDB 候选。剧集先按季匹配选季；搜索词写明季号时直接求那一季。"""
    st = _REQ_CAND.get(str(cid))
    if not st or time.time() - st.get("at", 0) > _REQ_CAND_TTL:
        return _say(
            bot, cid, "⏳ 这版候选过期了，重新搜一次片名。", platform,
            {"inline_keyboard": [[_btn("🔁 重新搜索", "p_req_new"), _btn("♻️ 返回主菜单", "p_home")]]},
        )
    items = st.get("items") or []
    if not (0 <= idx < len(items)):
        return _say(bot, cid, "❌ 选项无效，重新搜一次。", platform, _req_kb(cid))

    item = items[idx]
    if item.get("kind") == "tv":
        preset = 0
        try:
            preset = int(st.get("season") or 0)
        except Exception:
            preset = 0
        if preset > 0:
            _seas = _tmdb_tv_seasons(item.get("tmdb"))
            if not _seas or preset in _seas:
                return _submit_tmdb(bot, cid, platform, item, preset, idx=idx)
        return _ask_tv_season(bot, cid, platform, item, idx)
    _submit_tmdb(bot, cid, platform, item, 0, idx=idx)


def _req_season_pick(bot, cid, platform, idx: int, season: int):
    """季按钮回调：p_req_s:{候选序号}:{季号}，0=全季。"""
    st = _REQ_CAND.get(str(cid))
    if not st or time.time() - st.get("at", 0) > _REQ_CAND_TTL:
        return _say(
            bot, cid, "⏳ 这版候选过期了，重新搜一次片名。", platform,
            {"inline_keyboard": [[_btn("🔁 重新搜索", "p_req_new"), _btn("♻️ 返回主菜单", "p_home")]]},
        )
    items = st.get("items") or []
    if not (0 <= idx < len(items)):
        return _say(bot, cid, "❌ 选项无效，重新搜一次。", platform, _req_kb(cid))
    item = items[idx]
    if item.get("kind") != "tv":
        return _submit_tmdb(bot, cid, platform, item, 0, idx=idx)
    _submit_tmdb(bot, cid, platform, item, int(season or 0), idx=idx)


def _flow_req_season(bot, cid, platform, text, extra):
    raw = (text or "").strip()
    extra = extra or {}
    _seas_opt = extra.get("seasons") or []
    valid = bool(re.fullmatch(r"\d{1,2}", raw)) and int(raw) <= 30
    if valid and _seas_opt and int(raw) > 0 and int(raw) not in _seas_opt:
        valid = False
    item = {
        "tmdb": extra.get("tmdb"),
        "title": extra.get("title"),
        "year": extra.get("year", ""),
        "image": extra.get("image", ""),
        "kind": "tv",
    }
    if not valid:
        if _seas_opt:
            note = (f"❌ 该剧没有第 {raw} 季，请重新选择。"
                    if re.fullmatch(r"\d{1,2}", raw or "") else "")
            return _ask_tv_season(bot, cid, platform, item, extra.get("idx", -1), note=note)
        data = {k: v for k, v in extra.items() if k != "page_mid"}
        _ask_txt = "🔢 请回数字：第几季（<code>1</code> / <code>2</code> …），全季都要回 <code>0</code>。"
        mid = _say_page(bot, cid, platform, _ask_txt, _ask_kb())
        if mid:
            data["page_mid"] = mid
        _pending_set(cid, "req_season", **data)
        return
    _submit_tmdb(bot, cid, platform, item, int(raw), idx=extra.get("idx", -1))


def _submit_tmdb(bot, cid, platform, item, season: int = 0, idx: int = -1):
    """落到真实 TMDB id 上建单。库里已有就回绝。"""
    b = get_binding(cid)
    if not b:
        return _require_bind(bot, cid, platform)
    _data_uid_b = _shared_uid(b)   # 求片相关账号通用（两台共享）

    tid = str(item.get("tmdb") or "").strip()
    title = str(item.get("title") or "").strip()
    year = str(item.get("year") or "")
    kind = "tv" if item.get("kind") == "tv" else "movie"
    season = int(season or 0)
    if not tid.isdigit() or not title:
        return _say(bot, cid, "❌ 这个条目没有 TMDB 信息，重新搜一次。", platform, _req_kb(cid))

    vres = check_request_policy(title, item.get("overview"))
    if vres.get("blocked"):
        logger.warning(f"[求片] 拦截违规建单 category={vres.get('category')} user={b['user_id']} tmdb={tid}")
        return _say(bot, cid, _req_policy_block_message(), platform, _req_block_kb())

    # ① 库里已有 → 回绝；剧集按季匹配（对应季）：该季已在库才拦，缺的季放行去求
    if kind == "tv":
        _sea_list = _tmdb_tv_seasons(tid)
        _item_slim = {"tmdb": tid, "title": title, "year": year, "kind": "tv",
                      "image": item.get("image", "")}
        if season > 0 and _sea_list and season not in _sea_list:
            return _ask_tv_season(bot, cid, platform, _item_slim, idx,
                                  note=f"❌ 《{_e(title)}》没有第 {season} 季，请重新选择。")
        _lib = _lib_has_tmdb(tid)
        if not _lib:
            _lh = _lib_has_title(title, year)
            if _lh and _lh.get("kind") == "series":
                _lib = _lh
        if _lib:
            _have = _lib_series_seasons(tid, title, year)
            if season > 0:
                if (not _have) or (season in _have):
                    note = f"🚫 片库已有《{_e(title)}》第 {season} 季，无需重复求片。"
                    if _have and _sea_list and any(s not in _have for s in _sea_list):
                        return _ask_tv_season(bot, cid, platform, _item_slim, idx,
                                              note=note + "\n下面是可以补求的季：")
                    return _say(bot, cid, note + "\n在 Emby 里直接看这一季就行。",
                                platform, _req_kb(cid))
                # 缺这一季 → 放行建单
            else:
                _missing = [s for s in (_sea_list or []) if s not in _have]
                if (not _have) or (not _sea_list) or (not _missing):
                    return _say(
                        bot, cid,
                        "🚫 <b>库里已经有了，不接这个求片</b>\n\n"
                        f"📺 <b>{_e(_lib.get('name') or title)}</b>"
                        f"{('（' + str(_lib.get('year')) + '）') if _lib.get('year') else ''}\n\n"
                        "在 Emby 里搜索片名就能看，不用求。",
                        platform, _req_kb(cid),
                    )
                return _ask_tv_season(
                    bot, cid, platform, _item_slim, idx,
                    note=(f"⚠️ 片库已有{_season_span_text(sorted(_have))}，"
                          f"还缺{_season_span_text(_missing)}，全季不再重复受理，请选择要补的季："))
    else:
        # 电影：整个条目在库才算已有（按 TMDB id 精确查，再按片名兜底）
        lib = _lib_has_tmdb(tid) or _lib_has_title(title, year)
        if lib:
            nm = lib.get("name") or title
            y = lib.get("year") or ""
            icon = "📺" if lib.get("kind") == "series" else "🎬"
            return _say(
                bot, cid,
                "🚫 <b>库里已经有了，不接这个求片</b>\n\n"
                f"{icon} <b>{_e(str(nm))}</b>{f'（{y}）' if y else ''}\n\n"
                "在 Emby 里搜索片名就能看，不用求。",
                platform, _req_kb(cid),
            )

    # ② 已经有人求过同一部
    dup = query_db(
        "SELECT status FROM media_requests WHERE tmdb_id = ? AND season = ?",
        (int(tid), season), one=True,
    )
    if dup:
        st = _REQ_STATUS.get(int(dup["status"] or 0), "处理中")
        mine = query_db(
            "SELECT 1 AS x FROM request_users WHERE tmdb_id = ? AND user_id = ? AND season = ?",
            (int(tid), _data_uid_b, season), one=True,
        )
        if mine:
            return _say(
                bot, cid,
                f"ℹ️ 你之前求过《{_e(title)}》，当前状态：{st}\n\n不用重复提交。",
                platform, _req_kb(cid),
            )
        query_db(
            "INSERT OR IGNORE INTO request_users (tmdb_id, user_id, username, season) VALUES (?, ?, ?, ?)",
            (int(tid), _data_uid_b, b["username"], season),
        )
        return _say(
            bot, cid,
            "✅ <b>已登记到这条求片</b>\n\n"
            f"《{_e(title)}》别人已经求过，当前状态：{st}\n上好片会一起通知你。",
            platform, _req_kb(cid),
        )

    # ③ 建单前校验求片额度（-1 不限；0 已用尽）
    left = _req_quota(_data_uid_b)
    if left == 0:
        return _say(
            bot, cid,
            "🚫 <b>你的求片额度已用完</b>\n\n"
            "找管理员追加额度后再来求片；已经提交过的片子会在上片后通知你。",
            platform, _req_kb(cid),
        )

    # ③ 建单
    try:
        query_db(
            "INSERT OR IGNORE INTO media_requests "
            "(tmdb_id, media_type, title, year, poster_path, status, season) "
            "VALUES (?, ?, ?, ?, ?, 0, ?)",
            (int(tid), kind, title, year, item.get("image") or "", season),
        )
        query_db(
            "INSERT OR IGNORE INTO request_users (tmdb_id, user_id, username, season) VALUES (?, ?, ?, ?)",
            (int(tid), _data_uid_b, b["username"], season),
        )
    except Exception as e:
        logger.error(f"[求片] 落库失败: {e}")
        return _say(bot, cid, f"❌ 提交失败：{_e(e)}", platform, _req_kb(cid))

    # 扣一次额度（-1 不限则不扣）
    if left > 0:
        try:
            _mirror_shared(_data_uid_b, {"req_quota": left - 1})
        except Exception as e:
            logger.warning(f"[求片] 扣额度失败: {e}")

    _notify_new_request(int(tid), season, title, b["username"], kind, year=year)

    icon = "📺" if kind == "tv" else "🎬"
    if season:
        season_txt = f"　第 {season} 季"
    elif kind == "tv":
        _seas_u = _tmdb_tv_seasons(tid)
        season_txt = f"　{_season_span_text(_seas_u)}" if _seas_u else "　全季"
    else:
        season_txt = ""
    web = _admin_web_url()
    tail = f"\n进度：{web}/reqs" if web else "\n进度可在 /start 面板「🎬 求片」里看。"
    if left > 0:
        tail += f"\n剩余额度：<b>{left - 1}</b> 次"
    try:
        tid_num = int(tid)
    except Exception:
        tid_num = 0
    tmdb_txt = (f"TMDB ID：<code>{tid_num}</code>" if tid_num > 0 else "TMDB：未匹配（人工求片）")
    _say(
        bot, cid,
        f"✅ <b>求片已提交</b>\n\n"
        f"{icon} <b>{_e(title)}</b>{f'（{year}）' if year else ''}{season_txt}\n"
        f"{tmdb_txt}{tail}",
        platform, _req_kb(cid),
    )


def _flow_ticket(bot, cid, platform, text):
    """Bot 工单：收下用户描述 → 写入 support_tickets（source=bot）→ 推送管理员 bot。"""
    if not _require_bind(bot, cid, platform):
        return
    raw = " ".join(str(text or "").split()).strip()
    if len(raw) < 2:
        return _ask(bot, cid, platform, "ticket",
                    "📮 <b>提交工单</b>\n\n内容太短了，请再发一次遇到的问题描述（至少 2 个字）。")
    b = get_binding(cid)
    uid = str((b or {}).get("user_id") or "")
    uname = str((b or {}).get("username") or "")
    try:
        from app.services import tickets as _tk
        t = _tk.create_ticket(uid, uname, raw, category="其他", source="bot", tg_chat_id=str(cid))
    except Exception as e:
        logger.warning(f"[工单] Bot 提交失败 cid={cid}: {e}")
        return _say(bot, cid, f"❌ 工单提交失败：{_e(e)}", platform, _start_kb(cid))
    try:
        res = _tk.notify_ticket_admins(t)
        logger.info(f"[工单] Bot 工单 #{t.get('id')} 已创建 cid={cid} 管理员推送 sent={res.get('sent')} failed={res.get('failed')}")
    except Exception as e:
        logger.warning(f"[工单] Bot 工单管理员推送异常 #{t.get('id')}: {e}")
    preview = raw if len(raw) <= 120 else raw[:120] + "…"
    web = _user_center_url()
    return _say(
        bot, cid,
        "✅ <b>工单已提交</b>\n\n"
        f"🆔 工单编号：<b>#TK{t.get('id')}</b>\n"
        f"📝 内容：{_e(preview)}\n\n"
        "管理员会尽快处理；处理进度与回复请在<b>网页版用户面板</b>查看：\n"
        "个人中心底部「菜单」→「其他」→「工单反馈」（或直接打开 /tickets）。\n"
        "<i>Bot 内只负责提交，不显示工单进度。</i>",
        platform, _start_kb(cid),
    )


def _flow_request(bot, cid, platform, text):
    title = (text or "").strip()
    if not title:
        return _ask(bot, cid, platform, "request", "🎯 请输入片名（电影或剧集都行）：")
    _submit_request(bot, cid, platform, title)


def cmd_requests(bot, cid, args, platform="tg"):
    """我的求片 + 提交入口（片名会先经 TMDB 搜索确认条目）。"""
    if args:
        # /requests 沙丘  → 直接提交
        return _submit_request(bot, cid, platform, " ".join(args))
    if not _require_bind(bot, cid, platform):
        return
    _panel_send(bot, cid, platform, _req_panel(cid))


def cmd_reqrules(bot, cid, args, platform="tg"):
    """求片内容限制、常见示例与合规引导。"""
    _say(bot, cid, _req_policy_text(), platform, _req_kb(cid))


# ==============================================================
# 绑定 / 解绑
# ==============================================================

_stats_cache = {"at": 0.0, "users": 0}


def _emby_user_total() -> int:
    """Emby 用户总数（两台合并按用户名去重）。列表接口返回体较大，缓存 120 秒。"""
    import time as _t
    if _t.time() - _stats_cache["at"] < 120 and _stats_cache["users"]:
        return _stats_cache["users"]
    names = set()
    got = False

    def _take(users):
        nonlocal got
        if users is None:
            return
        got = True
        for u in users:
            if not isinstance(u, dict):
                continue
            nm = str(u.get("Name") or "").strip().lower()
            names.add(nm or str(u.get("Id") or ""))

    try:
        from app.core.users_cache import get_users as _get_cached_users
        users, _err = _get_cached_users()
        _take(users)
    except Exception:
        pass
    if not got:
        try:
            r = requests.get(f"{_emby_base(1)}/emby/Users", headers=_emby_headers(1), timeout=12)
            if r.status_code == 200:
                _take(r.json() or [])
        except Exception:
            pass
    if _em2_on():
        try:
            from app.core import users_cache as _uc2
            _take((_uc2.get_users2() or [None])[0])
        except Exception:
            pass
    if got:
        _stats_cache["users"] = len(names)
        _stats_cache["at"] = _t.time()
    return _stats_cache["users"]


def _free_seats() -> int:
    """可注册席位 = 未过期的邀请码剩余可用次数之和。"""
    try:
        row = query_db(
            "SELECT COALESCE(SUM(CASE WHEN COALESCE(max_uses,1) - COALESCE(used_count,0) > 0 "
            "THEN COALESCE(max_uses,1) - COALESCE(used_count,0) ELSE 0 END), 0) AS n "
            "FROM invitations",
            one=True,
        )
        return int((row["n"] if row and "n" in row.keys() else 0) or 0)
    except Exception:
        return 0


def _free_seats_by_scope() -> dict:
    """按邀请码范围拆分剩余席位：{'1': 仅常规, '2': 仅追新, 'both': 通用}。"""
    out = {"1": 0, "2": 0, "both": 0}
    try:
        ensure_invite_schema()
        rows = query_db(
            "SELECT COALESCE(emby_scope,'1') AS sc, "
            "SUM(CASE WHEN COALESCE(used_count,0) < COALESCE(max_uses,1) "
            "THEN COALESCE(max_uses,1) - COALESCE(used_count,0) ELSE 0 END) AS n "
            "FROM invitations GROUP BY COALESCE(emby_scope,'1')"
        ) or []
        for r in rows:
            sc = str(r["sc"] or "1").strip().lower()
            if sc not in out:
                sc = "1"
            out[sc] += int(r["n"] or 0)
    except Exception:
        pass
    return out


def _reg_quota() -> tuple:
    """返回 (总注册限制文案, 可注册席位)。

    优先级：定时注册的限额 > reg_limit > 邀请码剩余席位。
    reg_limit 由管理员在「设置 → 开放注册名额」或 /reglimit 设置，0 表示不限。
    """
    if _timing_on():
        t = _timing_total()
        if t > 0:
            return str(t), max(0, t - _emby_user_total())
        return "不限", _free_seats()
    try:
        limit = int(cfg.get("reg_limit") or 0)
    except Exception:
        limit = 0
    if limit > 0:
        return str(limit), max(0, limit - _emby_user_total())
    return "不限", _free_seats()


def _panel_text(cid) -> str:
    """首屏面板：身份、茉莉币、注册状态、席位。不含任何他人信息。"""
    b = get_binding(cid)
    bound = bool(b)
    username = b["username"] if bound else ""
    points = 0
    expired = False
    if bound:
        _shared = _shared_uid(b)
        points = _points_balance(_shared)
        _, _, expired = _expire_info(_shared)

    if not bound:
        state = "未注册"
    elif expired:
        state = f"已过期（{_e(username)}）"
    else:
        state = f"正常（{_e(username)}）"

    # 已绑定时把名字接在标题后面，未绑定就只留一句欢迎
    greet = (
        f"🎬 <b>欢迎回来</b>，{_e(username)}"
        if bound else
        "🎬 <b>欢迎进入用户面板！</b>"
    )
    # 未绑定：只留「用户ID」「当前状态」两栏信息（注册状态/席位等不再展示）
    if not bound:
        _base = (
            f"{greet}\n"
            f"━━━━━━━━━━━━━━\n"
            f"🆔 用户のID | <code>{_e(str(cid))}</code>\n"
            f"🪪 当前状态 | {state}"
        )
        try:
            _g = _gift_claimed_for(cid)
        except Exception:
            _g = None
        if _g:
            _base += (
                f"\n🎁 赠予资格 | <b>{int(_g['days'] or 30)}</b> 天 · "
                f"{_e(_scope_label(_g['emby_scope']))}（待完成注册）"
            )
        return _base
    # 到期时间直接取后台 users_meta.expire_date（与网页个人中心/后台一致），
    # 首页不再显示线路栏。
    exp_txt = _e(_expire_display(_shared_uid(b)))
    base = (
        f"{greet}\n"
        f"━━━━━━━━━━━━━━\n"
        f"🆔 用户のID | <code>{_e(str(cid))}</code>\n"
        f"🪪 当前状态 | {state}\n"
        f"📅 到期时间 | {exp_txt}\n"
        f"🍒 茉莉币余额 | <b>{points}</b>"
    )
    # 安全码按钮在「👥 个人中心」里，首页先漏一行状态，免得以为这功能没了
    try:
        if not _sec_get(b["user_id"]):
            base += "\n🔐 安全码 | ⚠️ 未设置 → 点「👤 个人中心」"
    except Exception:
        pass
    return base


def cmd_start(bot, cid, args, platform="tg"):
    # 深链：t.me/<bot>?start=gift_<token> → 直接进入赠予资格注册流程
    if args:
        _a0 = str(args[0] or "").strip()
        if _a0.startswith("gift_"):
            try:
                if _gift_start_register(bot, cid, _a0[5:], platform):
                    return
            except Exception as e:
                logger.warning(f"[定向赠予] /start 深链处理异常 cid={cid}: {e}")
    _say_photo(bot, cid, _panel_text(cid), platform, _start_kb(cid))


def _has_safecode(uid) -> bool:
    """该账号是否已设置安全码（绑定/注册/换绑前必须设置）。"""
    try:
        return bool(_sec_get(uid))
    except Exception:
        return False


def _ask_bind_safecode(bot, cid, platform, extra, head=""):
    """绑定/注册/换绑流程中账号尚无安全码：强制先设置安全码再继续。"""
    extra = {k: v for k, v in (extra or {}).items() if k != "page_mid"}
    uname = str(extra.get("username") or "")
    prefix = (head.strip() + "\n\n") if head else ""
    text = (
        f"{prefix}🔐 <b>绑定前必须设置安全码</b>\n\n"
        f"账号：<b>{_e(uname)}</b>\n"
        "绑定前必须先设置一个安全码（忘记密码时凭它自助重置，不用找管理员）。\n\n"
        "请直接回复你想设的安全码（6-20 位字母或数字，纯数字也行）：\n"
        "例：<code>自己设的6位安全码</code>（由你自己想，不要照抄）\n\n"
        "⚠️ 安全码只能设一次、设完不能自己改，请记牢；\n"
        "别用 123456、666666、生日、手机号这类容易猜到的码。\n"
        "回复 /cancel 可放弃本次操作（绑定关系不会变更）。"
    )
    _ask(bot, cid, platform, "bind_safe", text, **extra)


def _flow_bind_safecode(bot, cid, platform, text, extra):
    """用户回复安全码：保存成功后完成绑定/注册/换绑申请。"""
    extra = dict(extra or {})
    extra.pop("page_mid", None)
    mode = str(extra.get("mode") or "bind")
    uid = str(extra.get("uid") or "")
    username = str(extra.get("username") or "")
    input_username = str(extra.get("input_username") or username)
    which = extra.get("which")
    code = (text or "").strip()
    ok, why = _code_error(code)
    if not ok:
        return _ask_bind_safecode(bot, cid, platform, extra, head=f"❌ {_e(why)}")
    saved = False
    try:
        saved = _sec_save(uid, code, which=which)
    except Exception as e:
        logger.warning(f"[安全码] 绑定设码失败: {e}")
    if not saved and not _has_safecode(uid):
        return _ask_bind_safecode(bot, cid, platform, extra,
                                  head="❌ 安全码保存失败，请稍后重试。")
    try:
        from app.services import admin_ops
        admin_ops.audit("user_set_safecode", username, f"chat_id={cid} via={mode}", source="bot")
    except Exception:
        pass

    if mode == "rebind":
        old = {"user_id": str(extra.get("old_uid") or ""),
               "username": str(extra.get("old_username") or "")}
        user = {"Id": uid, "Name": username}
        return _submit_rebind_with_user(
            bot, cid, platform, old, user, input_username,
            weak_pw=bool(extra.get("weak_pw")),
        )

    if mode in ("register", "create"):
        scope = str(extra.get("scope") or "1")
        try:
            _save_binding_src(cid, uid, username, scope)
        except ValueError as e:
            return _say(bot, cid, f"❌ 绑定失败：{_e(str(e))}\n请稍后联系管理员。",
                        platform, _start_kb(cid))
        if _post_bind_gate(bot, cid, platform, uid, username):
            return
        pw = str(extra.get("password") or "")
        days = extra.get("days") or 30
        if mode == "register":
            return _say(
                bot, cid,
                f"✅ <b>安全码已设置，注册成功</b>\n\n"
                f"账号：<b>{_e(username)}</b>\n"
                f"密码：<code>{_e(pw)}</code>\n"
                f"（已随机生成强密码，请妥善保存）\n"
                f"有效期：<b>{days}</b> 天\n"
                f"线路：<b>{_scope_label(scope)}</b>\n"
                f"🔐 安全码：<b>已设置</b>\n"
                f"已自动为你绑定。\n\n"
                f"现在可以在 Emby 客户端登录观看了。",
                platform, _start_kb(cid),
            )
        _say(
            bot, cid,
            f"✅ <b>安全码已设置，开通成功</b>\n\n"
            f"👤 账号：<b>{_e(username)}</b>\n"
            f"🔑 密码：<code>{_e(pw)}</code>\n"
            f"（已随机生成强密码，请妥善保存）\n"
            f"📅 有效期：<b>{days}</b> 天\n"
            f"线路：<b>{_scope_label(scope)}</b>\n"
            f"🔐 安全码：<b>已设置</b>\n"
            f"已自动绑定本 Telegram 号。\n\n"
            f"现在可以在 Emby 客户端登录了。",
            platform, _start_kb(cid),
        )
        try:
            _notify_admins(bot, f"🆕 <b>自助建号</b>\n\n👤 {_e(username)}\n📅 {days} 天\nTG：<code>{_e(str(cid))}</code>")
        except Exception:
            pass
        return

    # bind（首次绑定）/ same（已绑定同账号补设安全码）
    save_kw = dict(extra.get("save_kw") or {})
    old = get_binding(cid)
    user_obj = {"Id": uid, "Name": username}
    if mode != "same" and not old:
        holder = _binding_holder_of_user(
            cid, user=user_obj, username=input_username,
            e1=str(extra.get("e1") or ""), e2=str(extra.get("e2") or ""),
        )
        if holder:
            return _submit_takeover_with_user(
                bot, cid, platform, holder, user_obj, input_username,
                weak_pw=bool(extra.get("weak_pw")),
            )
    if old and str(_row_val(old, "user_id", "") or "") != str(uid):
        return _say(
            bot, cid,
            "❌ 当前绑定关系已变化，本次未完成绑定。\n请重新发送 <code>/bind 用户名 密码</code>。",
            platform, _start_kb(cid),
        )
    try:
        _save_binding(cid, uid, username, **save_kw)
    except ValueError as e:
        return _say(bot, cid, f"❌ 绑定失败：{_e(str(e))}\n当前绑定关系未变更。",
                    platform, _start_kb(cid))
    if _post_bind_gate(bot, cid, platform, uid, username):
        return
    guard_note = ""
    try:
        guard_note = _weak_pw_bind_note(uid, username, cid, str(extra.get("password") or ""))
    except Exception:
        pass
    if mode == "same" or old:
        return _say(
            bot, cid,
            f"ℹ️ 你当前绑定的就是 <b>{_e(username)}</b>，无需换绑。\n"
            f"🔐 安全码：<b>已设置</b>。{guard_note}",
            platform, _start_kb(cid),
        )
    src = str(save_kw.get("emby_src") or "1")
    role = "管理员" if extra.get("is_admin") else "会员"
    src_note = (f"\n线路：<b>{'常规 + 追新（可切换）' if src == 'both' else SRC_LABEL.get(int(src), src)}</b>"
                if src in ("2", "both") else "")
    return _say(
        bot, cid,
        f"✅ <b>绑定成功</b>\n\n"
        f"账号：<b>{_e(username)}</b>（{role}）{src_note}\n"
        f"🔐 安全码：<b>已设置</b>（忘密码时发 <code>/resetpw 安全码 新密码</code> 自助重置）\n"
        f"现在可以查看到期时间、配额、签到和求片进度了。{guard_note}",
        platform, _start_kb(cid),
    )


def cmd_bind(bot, cid, args, platform="tg"):
    if len(args) < 2:
        return _say(
            bot, cid,
            "用法：<code>/bind 用户名 密码</code>\n例：<code>/bind zhangsan 123456</code>",
            platform,
        )
    username, password = args[0], " ".join(args[1:])

    pending = _pending_rebind(cid)
    if pending:
        return _say(bot, cid, _rebind_pending_notice(pending), platform, _start_kb(cid))

    old = get_binding(cid)

    # 两台 Emby 并行认证：都通过 = 通用账号（两台同名同密码），只在其中一台上 = 对应那台的账号。
    # 并行避免其中一台响应慢时把整个 /bind 拖成两倍超时。
    if _em2_on():
        try:
            from concurrent.futures import ThreadPoolExecutor as _TPE_C
            with _TPE_C(max_workers=2) as _ex:
                _f1 = _ex.submit(_emby_auth, username, password, which=1)
                _f2 = _ex.submit(_emby_auth, username, password, which=2)
                try:
                    u1 = _f1.result(timeout=12)
                except Exception:
                    u1 = None
                try:
                    u2 = _f2.result(timeout=12)
                except Exception:
                    u2 = None
        except Exception:
            u1 = _emby_auth(username, password, which=1)
            u2 = _emby_auth(username, password, which=2)
    else:
        u1 = _emby_auth(username, password, which=1)
        u2 = None
    user = u1 or u2
    if not user:
        return _say(
            bot, cid,
            "❌ 绑定失败：用户名或密码错误。\n请确认是 <b>Emby 账号</b>（不是网站账号）。"
            + ("\n当前绑定保持不变。" if old else ""),
            platform,
        )

    uid = user.get("Id")
    real_name = user.get("Name") or username
    if not uid:
        return _say(bot, cid, "❌ 绑定失败：无法识别该 Emby 账号。", platform)
    src = "both" if (u1 and u2) else ("1" if u1 else "2")
    e1 = (u1 or {}).get("Id") if u1 else ""
    e2 = (u2 or {}).get("Id") if u2 else ""
    _save_kw = {} if src == "1" else {
        "emby_src": src,
        "emby1_id": e1 or None,
        "emby2_id": e2 or None,
    }

    # 首次绑定：先检查该 Emby 账号是否已绑定在别的 TG 上（换绑 TG 必须管理员审批）
    weak_pw_flag = False
    try:
        weak_pw_flag = not check_password(password, real_name)[0]
    except Exception:
        weak_pw_flag = False
    if not old:
        holder = _binding_holder_of_user(cid, user=user, username=username, e1=e1, e2=e2)
        if holder:
            return _submit_takeover_with_user(
                bot, cid, platform, holder, user, username, weak_pw=weak_pw_flag,
            )
        if not _has_safecode(uid):
            return _ask_bind_safecode(
                bot, cid, platform,
                {
                    "mode": "bind",
                    "uid": uid,
                    "username": real_name,
                    "input_username": username,
                    "which": "1" if u1 else "2",
                    "save_kw": _save_kw,
                    "is_admin": bool((user.get("Policy") or {}).get("IsAdministrator")),
                    "password": password,
                    "weak_pw": weak_pw_flag,
                    "e1": e1, "e2": e2,
                },
            )
        try:
            _save_binding(cid, uid, real_name, **_save_kw)
        except ValueError as e:
            return _say(bot, cid, f"❌ 绑定失败：{_e(str(e))}\n当前绑定关系未变更。", platform, _start_kb(cid))
        if _post_bind_gate(bot, cid, platform, uid, real_name):
            return
        policy = user.get("Policy") or {}
        role = "管理员" if policy.get("IsAdministrator") else "会员"
        guard_note = _weak_pw_bind_note(uid, real_name, cid, password)
        src_note = (f"\n线路：<b>{'常规 + 追新（可切换）' if src == 'both' else SRC_LABEL.get(int(src), src)}</b>"
                    if src in ("2", "both") else "")
        return _say(
            bot, cid,
            f"✅ <b>绑定成功</b>\n\n"
            f"账号：<b>{_e(real_name)}</b>（{role}）{src_note}\n"
            f"现在可以查看到期时间、配额、签到和求片进度了。{guard_note}",
            platform, _start_kb(cid),
        )

    # 已绑定同一账号：无需换绑，只刷新资料（顺手补齐来源信息）。
    if str(old["user_id"]) == str(uid):
        if not _has_safecode(uid):
            return _ask_bind_safecode(
                bot, cid, platform,
                {
                    "mode": "same",
                    "uid": uid,
                    "username": real_name,
                    "input_username": username,
                    "which": "1" if u1 else "2",
                    "save_kw": _save_kw,
                    "is_admin": bool((user.get("Policy") or {}).get("IsAdministrator")),
                    "password": password,
                    "weak_pw": weak_pw_flag,
                    "e1": e1, "e2": e2,
                },
            )
        try:
            _save_binding(cid, uid, real_name, **_save_kw)
        except ValueError as e:
            return _say(bot, cid, f"❌ {_e(str(e))}\n当前绑定关系未变更。", platform, _start_kb(cid))
        if _post_bind_gate(bot, cid, platform, uid, real_name):
            return
        guard_note = _weak_pw_bind_note(uid, real_name, cid, password)
        return _say(
            bot, cid,
            f"ℹ️ 你当前绑定的就是 <b>{_e(real_name)}</b>，无需换绑。{guard_note}",
            platform, _start_kb(cid),
        )

    # 已绑定其它账号：不能直接改绑定，转为提交换绑申请，等待管理员审批。
    weak_pw = False
    try:
        weak_pw = not check_password(password, real_name)[0]
    except Exception:
        weak_pw = False
    if not _has_safecode(uid):
        return _ask_bind_safecode(
            bot, cid, platform,
            {
                "mode": "rebind",
                "uid": uid,
                "username": real_name,
                "input_username": username,
                "which": "1" if u1 else "2",
                "weak_pw": weak_pw,
                "old_uid": str(old["user_id"]),
                "old_username": str(old["username"] or ""),
            },
        )
    return _submit_rebind_with_user(bot, cid, platform, old, user, username, weak_pw=weak_pw)


def cmd_unbind(bot, cid, args, platform="tg"):
    b = get_binding(cid)
    if not b:
        return _say(bot, cid, "❌ 当前未绑定账号，无需换绑。\n如需首次绑定请发送 <code>/bind 用户名 密码</code>，或先注册账号。", platform, _start_kb(cid))
    pending = _pending_rebind(cid)
    if pending:
        return _say(bot, cid, _rebind_pending_notice(pending), platform, _start_kb(cid))
    if len(args) >= 2:
        return cmd_bind(bot, cid, args, platform)
    return _ask_rebind(bot, cid, platform)


# ==============================================================
# 注册（邀请码）
# ==============================================================

def _gen_strong_password(username: str = "") -> str:
    """给新注册用户随机生成一个满足强密码规则的密码。"""
    from app.services import admin_ops
    for _ in range(30):
        pw = admin_ops._gen_password(12)
        if check_password(pw, username)[0]:
            return pw
    return admin_ops._gen_password(14)


def _scope_label(scope) -> str:
    """邀请码 / 建号范围的中文标签。"""
    s = str(scope or "1").strip().lower()
    if s == "2":
        return "仅追新"
    if s == "both":
        return "通用（常规 + 追新）"
    return "仅常规"


_SCOPE_TOKENS = {
    "1": "1", "常规": "1", "仅常规": "1", "普通": "1",
    "2": "2", "追新": "2", "仅追新": "2",
    "both": "both", "通用": "both", "常规+追新": "both", "常规/追新": "both",
}


def _scope_from_tokens(tokens, default: str = "1") -> str:
    """从回复参数里识别线路范围词（仅常规 / 仅追新 / 通用），没有就返回 default。"""
    scope = default
    for t in (tokens or []):
        key = str(t or "").strip().lower()
        if key in _SCOPE_TOKENS:
            scope = _SCOPE_TOKENS[key]
    return scope


def _invite_scope_of(inv) -> str:
    """取邀请码的建号范围（1=仅常规 / 2=仅追新 / both=通用），兼容旧行无该列。"""
    if inv is None:
        return "1"
    v = None
    try:
        v = inv["emby_scope"]
    except Exception:
        try:
            v = inv.get("emby_scope")
        except Exception:
            v = None
    s = str(v or "1").strip().lower()
    return s if s in ("1", "2", "both") else "1"


def _create_emby_user(username: str, password: str, days: int, scope: str = "1"):
    """按范围（常规 / 追新 / 通用）创建 Emby 用户并设置强密码。返回 (ok, 主键 user_id 或 错误信息)。

    统一口径（与网页注册一致）：
    - 密码必须是强密码（拒绝弱密码）
    - 用户名不能与任意一台 Emby 或面板已有账号重名（拉不到某台名单就拒绝，不冒险）
    - 通用码两台同名创建，任意一台失败回滚已建账号
    """
    from app.core import emby_multi as _em
    from app.routers import auth as _auth

    ok_pw, why_pw = check_password(password, username)
    if not ok_pw:
        return False, "密码强度不足：" + why_pw

    has2 = _em.emby2_configured()
    targets, scope_err = _auth._register_targets(scope, has2)
    if scope_err:
        return False, scope_err
    if not targets:
        return False, "未找到可建号的 Emby"

    with _em.NAME_LOCK:
        taken = _em.lookup_name_exists(username, check_emby2=has2, q=query_db)
        msg = _em.name_conflict_message(taken)
        if msg:
            return False, msg

        created = []   # [(which, uid)]
        try:
            for which in targets:
                ok, rid, _st = _em._create_user_on(
                    which, username, password=password,
                    policy={"EnableMediaPlayback": True}, timeout=15,
                )
                if not ok:
                    for w_done, u_done in created:
                        _em._delete_user_on(w_done, u_done)
                    if str(rid) == "exists":
                        return False, "用户名已被使用"
                    return False, str(rid)[:80]
                created.append((which, rid))

            e1_id = next((u for w, u in created if w == 1), "")
            e2_id = next((u for w, u in created if w == 2), "")
            primary = e1_id or e2_id
            _em._save_link(username, emby1_id=e1_id or None, emby2_id=e2_id or None,
                           primary_id=primary, q=query_db)

            # 记录到期（永久码不设到期日）
            try:
                d_int = int(days)
            except (TypeError, ValueError):
                d_int = 30
            exp = ((datetime.date.today() + datetime.timedelta(days=d_int)).strftime("%Y-%m-%d")
                   if d_int > 0 else None)
            # 常规 / 追新各存一份到期（两台数据完全分开）
            for _rid0 in ([x for x in (e1_id, e2_id) if x] or [primary]):
                query_db(
                    "INSERT INTO users_meta (user_id, expire_date, created_at, risk_level, is_vip) "
                    "VALUES (?, ?, ?, 'safe', 0) "
                    "ON CONFLICT(user_id) DO UPDATE SET expire_date=excluded.expire_date",
                    (_rid0, exp, _now()),
                )
            return True, primary
        except Exception as e:
            for w_done, u_done in created:
                try:
                    _em._delete_user_on(w_done, u_done)
                except Exception:
                    pass
            logger.error(f"[用户命令] 创建用户异常: {e}")
            return False, str(e)[:80]


def cmd_register(bot, cid, args, platform="tg"):
    bound = get_binding(cid)
    if bound:
        return _say(
            bot, cid,
            f"⚠️ 你当前已绑定 <b>{_e(bound['username'])}</b>，不能直接用注册码再开新号覆盖绑定。\n\n"
            "如需换绑，请发送：\n"
            "<code>/bind 新用户名 新密码</code>\n\n"
            "提交后由管理员审批，通过前原绑定保持不变。",
            platform, _start_kb(cid),
        )
    if len(args) < 2:
        return _say(
            bot, cid,
            "用法：<code>/register 邀请码 用户名</code>\n\n"
            "例：<code>/register ABC123 zhangsan</code>\n\n"
            "无需自己设密码：bot 会为新账号<b>随机生成一个强密码</b>并发给你。\n\n"
            "没有邀请码请向管理员索取。",
            platform,
        )
    code, username = args[0], args[1]
    # 新注册用户由 bot 随机生成强密码（无需用户手填）
    password = _gen_strong_password(username)

    # 邀请码注册不受「普通注册入口」开关与 reg_limit 影响：
    # 即使后台未开放普通注册，只要邀请码有效且未用完就照常建号。
    inv = query_db("SELECT * FROM invitations WHERE code = ?", (code,), one=True)
    if not inv:
        return _say(bot, cid, "❌ 邀请码无效", platform)

    used = inv["used_count"] or 0
    max_uses = inv["max_uses"] or 1
    if used >= max_uses:
        return _say(bot, cid, "❌ 该邀请码已被用完", platform)

    days = inv["days"] or 30
    _scope = _invite_scope_of(inv)
    ok, result = _create_emby_user(username, password, days, scope=_scope)
    if not ok:
        return _say(bot, cid, f"❌ 注册失败：{_e(result)}", platform)

    # 消耗邀请码
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.execute(
        "UPDATE invitations SET used_count = COALESCE(used_count,0) + 1, "
        "used_by = ?, used_at = ?, status = 1 WHERE code = ?",
        (result, _now(), code),
    )
    conn.commit()
    conn.close()

    head = (
        f"🎉 <b>注册成功，账号已创建</b>\n\n"
        f"账号：<b>{_e(username)}</b>\n"
        f"密码：<code>{_e(password)}</code>\n"
        f"（已随机生成强密码，请妥善保存）\n"
        f"有效期：<b>{days}</b> 天\n"
        f"线路：<b>{_scope_label(_scope)}</b>\n"
        "最后一步：设置安全码后自动绑定到本 Telegram 号。"
    )
    if not _has_safecode(result):
        return _ask_bind_safecode(
            bot, cid, platform,
            {
                "mode": "register",
                "uid": result,
                "username": username,
                "which": "2" if str(_scope).strip().lower() == "2" else "1",
                "scope": _scope,
                "password": password,
                "days": days,
            },
            head=head,
        )
    _save_binding_src(cid, result, username, _scope)
    if _post_bind_gate(bot, cid, platform, result, username):
        return
    _say(
        bot, cid,
        head + "\n\n🔐 安全码：<b>已设置</b>\n已自动为你绑定。\n\n现在可以在 Emby 客户端登录观看了。",
        platform, _start_kb(cid),
    )


# ==============================================================
# 帮助
# ==============================================================

def cmd_help(bot, cid, args, platform="tg"):
    """帮助只保留三行常用命令（/start、/search、/help）。"""
    L = chr(10)
    lines = ["❓ <b>常用命令</b>", "━━━━━━━━━━━━━━"]
    for m in USER_COMMANDS_META:
        hint = CMD_HINTS.get(m["command"], "")
        lines.append("<code>/%s</code>%s · %s" % (m["command"], hint, m["description"]))
    _say(bot, cid, L.join(lines), platform)


def cmd_whoami(bot, cid, args, platform="tg"):
    """回显自己的会话 ID 与权限，用来排查「为什么我看不到管理菜单」。"""
    from app.services.bot_admin import admin_ids
    ids = admin_ids()
    is_adm = str(cid).strip() in ids
    bound = get_binding(cid)
    try:
        emby_adm = bool(bound) and _emby_admin(cid)
    except Exception:
        emby_adm = False
    can_manage = is_adm or emby_adm

    lines = [
        "🪪 <b>你的身份</b>",
        "━━━━━━━━━━━━━━",
        f"接入平台 | <b>{_e(platform)}</b>",
        f"会话 ID | <code>{_e(str(cid))}</code>",
        f"TG 白名单管理员 | {'✅ 是' if is_adm else '❌ 不是'}",
        f"Emby 绑定 | {('✅ ' + _e(bound['username'])) if bound else '❌ 未绑定'}",
        f"Emby 管理员 | {'✅ 是' if emby_adm else '❌ 不是'}",
        "",
        f"管理菜单 | {'✅ 可见（发 /start 看最下面一行）' if can_manage else '❌ 不可见'}",
    ]
    if not can_manage:
        lines += [
            "",
            "想开管理权限，二选一：",
            "① 打开网页面板 → 「机器人」→ Admin Chat ID，把上面的会话 ID 填进去（多个用英文逗号）；",
            "② 用 Emby 管理员账号 <code>/bind 用户名 密码</code> 绑定一次，也能进管理菜单。",
        ]
    if ids:
        lines += ["", f"当前白名单：<code>{_e(', '.join(ids))}</code>"]
    _say(bot, cid, "\n".join(lines), platform, _start_kb(cid))


def _bind_help(bot, cid, platform="tg"):
    _say(
        bot, cid,
        "🔗 <b>绑定 Emby 账号</b>\n\n"
        "发送：<code>/bind 你的Emby用户名 你的密码</code>\n\n"
        "例：<code>/bind zhangsan 123456</code>\n\n"
        "• 密码只用于这一次验证，不会保存\n"
        "• 一个 Telegram 号只能绑定一个 Emby 账号\n"
        "• 首次绑定必须先设置安全码，设完才生效（安全码用于忘密码时自助重置，只能设一次）\n"
        "• 已绑定后换号：发送 <code>/bind 新用户名 新密码</code> 或点「🔁 换绑 Emby 账号」提交换绑申请，"
        "管理员审批通过后才会切换，拒绝或待审时原绑定保持不变",
        platform,
    )


def _reg_code_hint(bot, cid, platform="tg"):
    """「使用注册码」：有码的走 /register，一步建号。"""
    b = get_binding(cid)
    _, seats = _reg_quota()
    if b:
        return _say(
            bot, cid,
            f"ℹ️ 你当前已绑定 <b>{_e(b['username'])}</b>。\n\n"
            f"想换绑其它账号，请发送 <code>/bind 新用户名 新密码</code> 提交换绑申请，\n"
            f"管理员审批通过后才会切换；待审或拒绝时原绑定保持不变。\n\n"
            f"（一个 Telegram 号只对应一个 Emby 账号，避免到期与配额对不上）",
            platform,
        )
    if seats <= 0:
        return _say(
            bot, cid,
            "🎟 <b>使用注册码</b>\n\n"
            "注册码由管理员发放，当前<b>没有可用的注册码</b>。\n\n"
            "请向管理员索取，拿到后直接发：\n"
            "<code>/register 邀请码 用户名</code>\n\n"
            "例：<code>/register A1B2C3 zhangsan</code>（自动生成随机强密码）",
            platform,
        )
    _say(
        bot, cid,
        "🎟 <b>使用注册码</b>\n\n"
        "直接发这一条即可建号：\n"
        "<code>/register 邀请码 用户名</code>\n\n"
        "例：<code>/register A1B2C3 zhangsan</code>\n\n"
        "• 无需自己设密码：bot 会随机生成强密码并发给你\n"
        "• 建好后自动绑定当前 Telegram 号，无需再 /bind",
        platform,
    )


def _create_hint(bot, cid, platform="tg"):
    """「创建账户」：没有码的人怎么走，指向网页注册页。"""
    b = get_binding(cid)
    if b:
        return _say(
            bot, cid,
            f"ℹ️ 你已经有账号了：<b>{_e(b['username'])}</b>\n\n"
            f"点主菜单「👤 个人中心」可看到期时间与并发配额。",
            platform,
        )
    if not _reg_allowed():
        return _say(
            bot, cid,
            f"🔒 <b>{REGISTER_CLOSED_MSG}</b>\n\n"
            "当前未开放普通注册，已有邀请码可直接发：\n"
            "<code>/register 邀请码 用户名</code>\n\n"
            "没有邀请码请向管理员索取。",
            platform, _start_kb(cid),
        )
    base = (cfg.get("panel_url") or "").rstrip("/")
    web_line = (
        f"② 手机浏览器打开注册页填表\n{base}/invite/你的邀请码"
        if base else
        "② 手机浏览器打开注册页填表\n（地址形如 面板地址/invite/你的邀请码）"
    )
    _say(
        bot, cid,
        "👑 <b>创建账户</b>\n\n"
        "开通新账号需要一枚注册码，请先找管理员要。\n\n"
        "拿到码后，两种方式都行：\n"
        "① 直接在 Telegram 发\n"
        "<code>/register 邀请码 用户名</code>（自动生成随机强密码）\n\n"
        f"{web_line}\n\n"
        "注册成功后自动绑定本 Telegram 号，之后发 /start 在「👤 个人中心」查看到期时间。",
        platform,
    )


def _admin_ids():
    try:
        from app.services.bot_admin import admin_ids
        return admin_ids()
    except Exception:
        return []


def _is_admin(cid):
    try:
        from app.services.bot_admin import is_admin
        return bool(is_admin(cid))
    except Exception:
        return False


_emby_admin_cache: dict = {}
_emby_admin_lock = threading.Lock()


def _emby_admin(cid) -> bool:
    """绑定的 Emby 账号是不是管理员（IsAdministrator）。

    这样你自己在 TG 里 /bind 之后，即使没把 chat_id 写进 tg_chat_id 白名单，
    也能用管理菜单——和 Sakura 的「emby 管理员进管理面板」是一个意思。
    管理员身份一律以常规台（which=1）为准：账号在常规台有记录时只查常规台，
    只有「仅追新」账号才查追新台。追新台历史上出现过全部普通账号被标成
    IsAdministrator=True 的异常，不能让它单独把人放行成管理员。结果缓存 60 秒。
    """
    b = get_binding(cid)
    if not b:
        return False
    whichs = _bind_whichs(b)
    if 1 in whichs:
        whichs = [1]
    ok = False
    for w in whichs:
        uid = _bind_uid(b, w)
        if not uid:
            continue
        key = f"{w}:{uid}"
        now = time.time()
        with _emby_admin_lock:
            hit = _emby_admin_cache.get(key)
            if hit and now - hit[0] < 120:
                if hit[1]:
                    return True
                continue
        one = False
        decided = False
        # 优先读全站统一的 /Users 缓存（stale-while-revalidate，不阻塞）；
        # 以前每条带管理按钮的回复都直接打上游 /Users/{id}（超时 10s），
        # Emby 一慢整只 bot 就跟着卡。
        try:
            from app.core.config import cfg as _cfg0
            if w == 2:
                _host0 = str(_cfg0.get("emby2_host") or "").strip()
                _key0 = str(_cfg0.get("emby2_api_key") or "").strip()
            else:
                _host0 = str(_cfg0.get("emby_host") or "").strip()
                _key0 = str(_cfg0.get("emby_api_key") or "").strip()
        except Exception:
            _host0, _key0 = "", ""
        _users = None
        if _host0 and _key0:
            try:
                from app.core import users_cache as _uc
                _users, _err = (_uc.get_users2(nonblock=True) if w == 2
                                else _uc.get_users(nonblock=True))
                for _u in (_users or []):
                    try:
                        if str(_u.get("Id") or "") == str(uid):
                            one = bool((_u.get("Policy") or {}).get("IsAdministrator"))
                            decided = True
                            break
                    except Exception:
                        continue
            except Exception:
                decided = False
        if not decided:
            # 全站用户缓存可用但查不到该账号：视为普通用户/账号不存在，不再同步打一次 Emby
            # （否则每个缓存里没有的 uid 都要多等一次 3s 超时，/start 会明显变卡）
            if _users:
                decided = True
                one = False
            else:
                try:
                    r = requests.get(
                        f"{_emby_base(w)}/emby/Users/{uid}", headers=_emby_headers(w), timeout=2.5
                    )
                    if r.status_code == 200:
                        one = bool((r.json().get("Policy") or {}).get("IsAdministrator"))
                        decided = True
                except Exception as e:
                    logger.warning(f"[面板] 查询 Emby 管理员身份失败({SRC_LABEL.get(w, w)}): {e}")
        if decided:
            with _emby_admin_lock:
                _emby_admin_cache[key] = (now, one)
        ok = ok or one
    return ok


def _can_manage(cid) -> bool:
    """能进管理菜单：TG 白名单管理员 或 绑定的 Emby 账号是管理员。"""
    return _is_admin(cid) or _emby_admin(cid)


def _open_reg_on() -> bool:
    from app.core.register_policy import open_reg_enabled
    return open_reg_enabled()


def _set_conf(**kv):
    """写回 config.json 并立刻生效（cfg 是单例，Bot 每次现读）。"""
    for k, v in kv.items():
        cfg.config[k] = v
    try:
        cfg.save()
    except Exception as e:
        logger.warning(f"[面板] 配置保存失败: {e}")


# ---------------- 定时注册（对齐 Sakura 的 open_timing） ----------------
# 只存结束时间戳，不做「定时任务翻转开关」，好处是重启、掉线、跨进程都算得准：
#   timing_end   —— 结束时间戳，0 = 未开启
#   timing_total —— 本轮总人数上限，0 = 不限
#   timing_base  —— 开启瞬间的 Emby 用户数，用来算「本轮新增」
# 定时注册期间不碰 open_reg（自由注册开关），两者的放行条件是「或」的关系，
# 这样定时结束不会误关管理员本来就开着的自由注册。

def _timing_end() -> float:
    try:
        return float(cfg.get("timing_end") or 0)
    except (TypeError, ValueError):
        return 0.0


def _timing_total() -> int:
    try:
        return int(cfg.get("timing_total") or 0)
    except (TypeError, ValueError):
        return 0


def _timing_base() -> int:
    try:
        return int(cfg.get("timing_base") or 0)
    except (TypeError, ValueError):
        return 0


def _timing_left() -> int:
    """剩余秒数，0 表示没开或已过期。"""
    end = _timing_end()
    if not end:
        return 0
    return max(0, int(end - time.time()))


def _timing_on() -> bool:
    return _timing_left() > 0


def _fmt_left(sec: int) -> str:
    sec = max(0, int(sec))
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h} 小时 {m} 分"
    if m:
        return f"{m} 分"
    return f"{s} 秒"


def _reg_allowed() -> bool:
    """能不能自助建号：自由注册开着，或定时注册进行中（统一走 register_policy）。"""
    return registration_open()


_timing_lock = threading.Lock()


def _start_timing(minutes: int, total: int) -> None:
    _set_conf(
        timing_end=int(time.time() + minutes * 60),
        timing_total=int(total),
        timing_base=_emby_user_total(),
    )


def _timing_report_text(info: dict) -> str:
    total = info.get("total") or 0
    left = info.get("left", -1)
    tail = "本轮不限人数" if total <= 0 else f"剩余可注册 <b>{max(0, left)}</b>"
    return (
        f"⏳ <b>定时注册已结束</b>（{info.get('reason') or '时间到'}）\n"
        "━━━━━━━━━━━━━━\n"
        f"🎫 总注册限制 | {total if total > 0 else '不限'}\n"
        f"🍉 目前席位 | {info.get('now', 0)}\n"
        f"🥝 本轮新增 | <b>{info.get('new', 0)}</b>\n"
        f"🍋 {tail}"
    )


def _stop_timing(bot=None, reason="时间到", notify=True) -> dict:
    """结束定时注册，返回统计。重复调用安全（返回空 dict）。"""
    with _timing_lock:
        if not _timing_end():
            return {}
        total, base = _timing_total(), _timing_base()
        now_total = _emby_user_total()
        _set_conf(timing_end=0, timing_total=0, timing_base=0)
    info = {
        "total": total,
        "base": base,
        "now": now_total,
        "new": max(0, now_total - base),
        "left": (max(0, total - now_total) if total > 0 else -1),
        "reason": reason,
    }
    logger.info(f"[定时注册] 结束（{reason}）：新增 {info['new']}，现有 {now_total}")
    if notify and bot is not None:
        try:
            _notify_admins(bot, _timing_report_text(info))
        except Exception as e:
            logger.warning(f"[定时注册] 结束播报失败: {e}")
    return info


def tick_timing(bot=None) -> dict:
    """由后台线程每几秒调一次：到点或名额满就自动结束并播报。"""
    if not _timing_end():
        return {}
    if _timing_left() > 0:
        total = _timing_total()
        if total > 0 and _emby_user_total() >= total:
            return _stop_timing(bot, "名额已满")
        return {}
    return _stop_timing(bot, "时间到")


def _notify_admins(bot, text, keyboard=None):
    """把审批请求发给所有管理员。没有配置管理员就返回 0。"""
    sent = 0
    for aid in _admin_ids():
        try:
            bot.send_message(aid, text, platform="tg", reply_markup=keyboard)
            sent += 1
        except Exception as e:
            logger.warning(f"[换绑] 通知管理员 {aid} 失败: {e}")
    return sent


def _edit_msg(cid, mid, text, clear_buttons=True):
    try:
        payload = {"chat_id": cid, "message_id": mid, "text": text, "parse_mode": "HTML"}
        if clear_buttons:
            payload["reply_markup"] = {"inline_keyboard": []}
        requests.post(
            f"https://api.telegram.org/bot{cfg.get('tg_bot_token')}/editMessageText",
            json=payload,
            timeout=8,
        )
    except Exception:
        pass


def _row_val(row, key, default=""):
    try:
        v = row[key]
        return default if v is None else v
    except Exception:
        return default


def _rebind_pending_notice(req):
    """待审换绑提示：明确原绑定仍有效，不会重复提交。"""
    rid = _row_val(req, "id", "")
    new_name = _row_val(req, "new_username", "") or "（未记录）"
    created = _row_val(req, "created_at", "")
    lines = [
        f"⏳ 你的换绑申请 <b>#{_e(rid)}</b> 正在等待管理员审批。",
        f"目标账号：<b>{_e(new_name)}</b>",
    ]
    if created:
        lines.append(f"提交时间：{_e(created)}")
    lines += [
        "",
        "待审期间原绑定保持不变，仍可正常使用，不能直接改绑或重复提交。",
        "审批通过后会通知你，并自动切换为目标账号，无需再 /bind。",
    ]
    return "\n".join(lines)


def _format_rebind_list(rows):
    lines = [f"🔁 <b>待审批换绑</b>（{len(rows)} 条）", "━━━━━━━━━━━━━━"]
    for r in rows:
        old = _row_val(r, "old_username", "") or "—"
        new = _row_val(r, "new_username", "") or "（未记录）"
        _kind = _row_val(r, "kind", "account") or "account"
        _kflag = "TG换绑" if str(_kind) == "takeover" else "账号换绑"
        lines.append(
            f"#{_row_val(r, 'id', '')} [{_kflag}] <b>{_e(old)}</b> → <b>{_e(new)}</b>\n"
            f"   TG <code>{_e(str(_row_val(r, 'chat_id', '')))}</code> · {_e(str(_row_val(r, 'created_at', '') or ''))}"
        )
    lines += ["", "同意：<code>/rebind ok 编号</code>", "拒绝：<code>/rebind no 编号</code>"]
    return "\n".join(lines)


def _rebind_user_message(approve, old_name, new_name, kind="account"):
    if str(kind or "") == "takeover":
        if approve:
            return (
                f"✅ <b>换绑 TG 申请已通过</b>\n\n"
                f"你的 Telegram 已成功绑定 Emby 账号 <b>{_e(new_name)}</b>。\n"
                f"原 TG 绑定已解除，本次换绑已生效。\n\n"
                f"直接发 /start 即可使用该账号。"
            )
        return (
            f"❌ <b>换绑 TG 申请未通过</b>\n\n"
            f"原绑定关系保持不变，你的 Telegram 仍未绑定该账号。\n"
            f"如需再次申请，请重新提交。"
        )
    if approve:
        return (
            f"✅ <b>换绑申请已通过</b>\n\n"
            f"新账号 <b>{_e(new_name)}</b> 已自动绑定到你的 Telegram。\n"
            f"原账号 <b>{_e(old_name)}</b> 已解除与你的 Telegram 绑定。\n\n"
            f"无需再发 /bind，直接发 /start 就会使用新账号。\n"
            f"你的 Emby 账号与到期时间不受影响。"
        )
    return (
        f"❌ <b>换绑申请未通过</b>\n\n"
        f"你与 <b>{_e(old_name)}</b> 的绑定保持不变。\n"
        f"目标账号未生效，可继续使用原账号；如需再次换绑，请重新提交申请。"
    )


def _send_rebind_result(bot, target_cid, approve, old_name, new_name, kind="account"):
    try:
        bot.send_message(str(target_cid), _rebind_user_message(approve, old_name, new_name, kind), platform="tg")
        return True
    except Exception as e:
        logger.warning(f"[换绑] 通知用户 {target_cid} 失败: {e}")
        return False


def _rebind_failure_text(res):
    code = res.get("code")
    return {
        "legacy": "该申请来自旧流程，未记录目标新账号，无法自动换绑；请拒绝后让用户重新提交。",
        "changed": "用户当前绑定与申请时的原账号不一致，本次未改动绑定；请拒绝后让用户重新提交。",
        "target_taken": "目标新账号现已绑定其它 Telegram，本次未改动绑定；请拒绝该申请。",
        "error": f"处理异常：{res.get('error', '')}",
    }.get(code, "处理失败")


def _ask_rebind(bot, cid, platform, prefix=""):
    b = get_binding(cid)
    if not b:
        return _say(
            bot, cid,
            "❌ 当前未绑定账号，无需换绑。\n如需首次绑定，请发送 <code>/bind 用户名 密码</code> 或先注册账号。",
            platform, _start_kb(cid),
        )
    pending = _pending_rebind(cid)
    if pending:
        return _say(bot, cid, _rebind_pending_notice(pending), platform, _start_kb(cid))
    if not prefix:
        _last = _latest_rebind(cid)
        if _last is not None and str(_row_val(_last, "status", "")) == "rejected":
            prefix = _rebind_status_notice(_last)
    head = f"{prefix}\n\n" if prefix else ""
    _ask(
        bot, cid, platform, "rebind",
        f"{head}🔁 <b>换绑 Emby 账号</b>\n\n"
        f"当前绑定：<b>{_e(b['username'])}</b>（审批通过前继续有效）\n\n"
        "请回一句话：<code>新用户名 新密码</code>\n"
        "例：<code>lisi 123456</code>\n\n"
        "• 先验证新账号，再提交管理员审批\n"
        "• 管理员同意后才会切换绑定；拒绝或待审都保持原绑定不变\n"
        "• 新密码只用于本次验证，不会保存",
    )


def _submit_rebind_with_user(bot, cid, platform, old, user, input_username, weak_pw=False):
    """校验并提交换绑申请（不修改原绑定），随后通知管理员。"""
    uid = str(user.get("Id") or "")
    if not uid:
        return _say(bot, cid, "❌ 换绑失败：无法识别新账号。\n当前绑定保持不变。", platform, _start_kb(cid))
    real_name = str(user.get("Name") or input_username or "")
    if str(old["user_id"]) == uid:
        return _say(
            bot, cid,
            f"ℹ️ 你当前绑定的就是 <b>{_e(real_name or old['username'])}</b>，无需换绑。",
            platform, _start_kb(cid),
        )

    other = query_db(
        f"SELECT chat_id FROM {BIND_TABLE} WHERE user_id = ? AND chat_id != ?",
        (uid, str(cid)), one=True,
    )
    if other:
        return _say(
            bot, cid,
            "❌ <b>无法提交换绑</b>\n\n"
            "该 Emby 账号已经绑定其它 Telegram，不能作为换绑目标。\n"
            "当前绑定保持不变。",
            platform, _start_kb(cid),
        )

    ensure_rebind_schema()
    now = _now()
    rid = None
    conn = None
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        dup = conn.execute(
            f"SELECT * FROM {REBIND_TABLE} WHERE chat_id = ? AND status = 'pending' ORDER BY id DESC LIMIT 1",
            (str(cid),),
        ).fetchone()
        if dup:
            conn.rollback()
            return _say(bot, cid, _rebind_pending_notice(dup), platform, _start_kb(cid))
        cur = conn.execute(
            f"INSERT INTO {REBIND_TABLE} "
            f"(chat_id, old_user_id, old_username, new_user_id, new_username, new_weak_pw, reason, status, created_at, kind) "
            f"VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, 'account')",
            (str(cid), str(old["user_id"]), old["username"] or "", uid, real_name,
             1 if weak_pw else 0, "", now),
        )
        rid = cur.lastrowid
        conn.commit()
    except sqlite3.IntegrityError:
        try:
            conn.rollback()
        except Exception:
            pass
        dup = _pending_rebind(cid)
        if dup:
            return _say(bot, cid, _rebind_pending_notice(dup), platform, _start_kb(cid))
        return _say(bot, cid, "⚠️ 你已有待审批的换绑申请，请等待管理员处理。", platform, _start_kb(cid))
    except Exception as e:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        logger.error(f"[换绑] 提交换绑申请失败: {e}")
        return _say(bot, cid, "❌ 提交换绑申请失败，请稍后重试或联系管理员。\n当前绑定保持不变。", platform, _start_kb(cid))
    finally:
        if conn:
            conn.close()
    if not rid:
        return _say(bot, cid, "❌ 提交换绑申请失败：未生成申请编号。", platform, _start_kb(cid))

    kb = {"inline_keyboard": [[
        _btn(f"✅ 同意换绑 #{rid}", f"rb_ok_{rid}"),
        _btn(f"❌ 拒绝 #{rid}", f"rb_no_{rid}"),
    ]]}
    weak_note = ""
    if weak_pw:
        _gd = 3
        try:
            from app.services import weak_pw_guard as _wpg
            _gd = _wpg.grace_days()
        except Exception:
            pass
        weak_note = (
            "⚠️ 该新账号当前密码为弱密码：同意换绑后用户须在 "
            f"{_gd} 天内改成强密码，否则到期自动封禁。\n"
        )
    admin_text = (
        f"🔁 <b>换绑申请</b> #{rid}\n"
        f"━━━━━━━━━━━━━━\n"
        f"用户 TG：<code>{_e(str(cid))}</code>\n"
        f"原账号：<b>{_e(old['username'])}</b>\n"
        f"新账号：<b>{_e(real_name)}</b>\n"
        f"提交时间：{now}\n"
        f"{weak_note}\n"
        f"✅ 同意：立即把该 TG 改绑为新账号并解绑原账号；Emby 账号本身与到期时间不受影响。\n"
        f"❌ 拒绝：原绑定保持不变。"
    )
    sent = 0
    try:
        sent = _notify_admins(bot, admin_text, kb)
    except Exception as e:
        logger.warning(f"[换绑] 通知管理员失败: {e}")
    if sent == 0:
        logger.warning("[换绑] 没有可用管理员，申请已入库但无人收到通知")

    _say(
        bot, cid,
        f"📨 <b>换绑申请已提交</b>\n\n"
        f"申请编号：<b>#{rid}</b>\n"
        f"原账号：<b>{_e(old['username'])}</b>（待审期间保持有效）\n"
        f"目标账号：<b>{_e(real_name)}</b>\n"
        f"状态：⏳ 等待管理员审批\n\n"
        f"{'已通知管理员。' if sent else '⚠️ 当前没有配置管理员，请联系服主处理。'}\n"
        f"审批通过后会自动切换到新账号并通知你；拒绝则原绑定保持不变。",
        platform, _start_kb(cid),
    )


def _submit_takeover_with_user(bot, cid, platform, holder, user, input_username, weak_pw=False):
    """新 TG 申请接管已绑定其它 TG 的 Emby 账号：只写待审批申请，不改动原绑定。"""
    uid = str(user.get("Id") or "")
    if not uid:
        return _say(bot, cid, "❌ 绑定失败：无法识别该 Emby 账号。\n当前绑定关系未变更。", platform, _start_kb(cid))
    real_name = str(user.get("Name") or input_username or "")
    holder_cid = str(_row_val(holder, "chat_id", "") or "")
    holder_name = str(_row_val(holder, "username", "") or real_name)
    if holder_cid == str(cid):
        return _say(bot, cid, f"ℹ️ 你当前绑定的就是 <b>{_e(real_name)}</b>，无需换绑。", platform, _start_kb(cid))

    ensure_rebind_schema()
    now = _now()
    rid = None
    conn = None
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        dup = conn.execute(
            f"SELECT * FROM {REBIND_TABLE} WHERE chat_id = ? AND status = 'pending' ORDER BY id DESC LIMIT 1",
            (str(cid),),
        ).fetchone()
        if dup:
            conn.rollback()
            return _say(bot, cid, _rebind_pending_notice(dup), platform, _start_kb(cid))
        cur = conn.execute(
            f"INSERT INTO {REBIND_TABLE} "
            f"(chat_id, old_chat_id, old_user_id, old_username, new_user_id, new_username, new_weak_pw, reason, status, created_at, kind) "
            f"VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, 'takeover')",
            (str(cid), holder_cid, str(_row_val(holder, "user_id", "") or uid), holder_name,
             uid, real_name, 1 if weak_pw else 0, "", now),
        )
        rid = cur.lastrowid
        conn.commit()
    except sqlite3.IntegrityError:
        try:
            conn.rollback()
        except Exception:
            pass
        dup = _pending_rebind(cid)
        if dup:
            return _say(bot, cid, _rebind_pending_notice(dup), platform, _start_kb(cid))
        return _say(bot, cid, "⚠️ 你已有待审批的换绑申请，请等待管理员处理。", platform, _start_kb(cid))
    except Exception as e:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        logger.error(f"[换绑] 提交 TG 换绑申请失败: {e}")
        return _say(bot, cid, "❌ 提交换绑申请失败，请稍后重试或联系管理员。\n原绑定关系未变更。", platform, _start_kb(cid))
    finally:
        if conn:
            conn.close()
    if not rid:
        return _say(bot, cid, "❌ 提交换绑申请失败：未生成申请编号。", platform, _start_kb(cid))

    kb = {"inline_keyboard": [[
        _btn(f"✅ 同意换绑 #{rid}", f"rb_ok_{rid}"),
        _btn(f"❌ 拒绝 #{rid}", f"rb_no_{rid}"),
    ]]}
    weak_note = ""
    if weak_pw:
        _gd = 3
        try:
            from app.services import weak_pw_guard as _wpg
            _gd = _wpg.grace_days()
        except Exception:
            pass
        weak_note = (
            "⚠️ 该新账号当前密码为弱密码：同意换绑后用户须在 "
            f"{_gd} 天内改成强密码，否则到期自动封禁。\n"
        )
    admin_text = (
        f"🔁 <b>换绑 TG 申请</b> #{rid}\n"
        f"━━━━━━━━━━━━━━\n"
        f"申请 TG：<code>{_e(str(cid))}</code>\n"
        f"原绑定 TG：<code>{_e(holder_cid)}</code>（账号 {_e(holder_name)}）\n"
        f"目标 Emby 账号：<b>{_e(real_name)}</b>\n"
        f"提交时间：{now}\n"
        f"{weak_note}\n"
        f"✅ 同意：解除原 TG 绑定，并改绑到申请 TG；原 TG 用户将无法再使用该绑定。\n"
        f"❌ 拒绝：原绑定关系保持不变。"
    )
    sent = 0
    try:
        sent = _notify_admins(bot, admin_text, kb)
    except Exception as e:
        logger.warning(f"[换绑] 通知管理员失败: {e}")
    if sent == 0:
        logger.warning("[换绑] 没有可用管理员，TG 换绑申请已入库但无人收到通知")

    _say(
        bot, cid,
        f"📨 <b>换绑 TG 申请已提交</b>\n\n"
        f"申请编号：<b>#{rid}</b>\n"
        f"目标账号：<b>{_e(real_name)}</b>\n"
        f"状态：⏳ 等待管理员审批（尚未生效）\n\n"
        f"{'已通知管理员。' if sent else '⚠️ 当前没有配置管理员，请联系服主处理。'}\n"
        f"未获批准前原绑定关系保持不变，你的 Telegram 暂未绑定任何账号；"
        f"审批通过后会通知你并完成换绑。",
        platform, _start_kb(cid),
    )


def _flow_rebind(bot, cid, platform, text):
    """换绑输入流程：验证新账号后提交申请，不直接修改原绑定。"""
    b = get_binding(cid)
    if not b:
        return _say(
            bot, cid,
            "❌ 当前未绑定账号，无法换绑。\n如需首次绑定，请发送 <code>/bind 用户名 密码</code> 或先注册账号。",
            platform, _start_kb(cid),
        )
    pending = _pending_rebind(cid)
    if pending:
        return _say(bot, cid, _rebind_pending_notice(pending), platform, _start_kb(cid))
    parts = (text or "").split()
    if len(parts) < 2:
        return _ask_rebind(bot, cid, platform, "请回一句话：<code>新用户名 新密码</code>。")
    username, password = parts[0], " ".join(parts[1:])
    user = _emby_auth(username, password)
    if not user:
        return _ask_rebind(
            bot, cid, platform,
            "❌ 新账号用户名或密码验证失败（原绑定保持不变）。\n请重新发送：<code>新用户名 新密码</code>",
        )
    weak_pw = False
    try:
        weak_pw = not check_password(password, user.get("Name") or username)[0]
    except Exception:
        weak_pw = False
    _new_uid = str(user.get("Id") or "")
    if _new_uid and not _has_safecode(_new_uid):
        return _ask_bind_safecode(
            bot, cid, platform,
            {
                "mode": "rebind",
                "uid": _new_uid,
                "username": str(user.get("Name") or username),
                "input_username": username,
                "which": None,
                "weak_pw": weak_pw,
                "old_uid": str(b["user_id"]),
                "old_username": str(b["username"] or ""),
            },
        )
    return _submit_rebind_with_user(bot, cid, platform, b, user, username, weak_pw=weak_pw)


def _apply_rebind_decision(rid, approve, operator_cid):
    """原子处理换绑审批（通知/回调/命令共用）。

    通过：同一事务内改绑并标记 approved；拒绝：只标记 rejected，原绑定不动。
    """
    ensure_bind_schema()
    ensure_rebind_schema()
    conn = None
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(f"SELECT * FROM {REBIND_TABLE} WHERE id = ?", (int(rid),)).fetchone()
        if not row:
            conn.rollback()
            return {"ok": False, "code": "missing", "request": {}}
        rowd = dict(row)
        if rowd.get("status") != "pending":
            conn.rollback()
            return {"ok": False, "code": "already", "request": rowd}

        now = _now()
        if not approve:
            cur = conn.execute(
                f"UPDATE {REBIND_TABLE} SET status = 'rejected', handled_at = ?, handled_by = ? "
                f"WHERE id = ? AND status = 'pending'",
                (now, str(operator_cid), int(rid)),
            )
            if cur.rowcount != 1:
                conn.rollback()
                return {"ok": False, "code": "already", "request": rowd}
            conn.commit()
            return {"ok": True, "code": "rejected", "request": rowd}

        new_uid = rowd.get("new_user_id")
        new_uname = rowd.get("new_username")
        if not new_uid or not new_uname:
            conn.rollback()
            return {"ok": False, "code": "legacy", "request": rowd}
        target_cid = str(rowd.get("chat_id") or "")
        kind = str(rowd.get("kind") or "account").strip().lower()

        if kind == "takeover":
            # 新 TG 接管原 TG 的 Emby 账号：需原绑定仍在且申请 TG 仍未绑定
            old_chat_id = str(rowd.get("old_chat_id") or "")
            old_uid = str(rowd.get("old_user_id") or "")
            cur_bind = conn.execute(
                f"SELECT * FROM {BIND_TABLE} WHERE chat_id = ?", (target_cid,),
            ).fetchone()
            holder = conn.execute(
                f"SELECT * FROM {BIND_TABLE} WHERE chat_id = ?", (old_chat_id,),
            ).fetchone() if old_chat_id else conn.execute(
                f"SELECT * FROM {BIND_TABLE} WHERE user_id = ? AND chat_id != ?",
                (str(new_uid), target_cid),
            ).fetchone()
            if cur_bind or holder is None:
                conn.rollback()
                return {"ok": False, "code": "changed", "request": rowd}
            holder_uid = str(holder["user_id"] or "")
            if old_uid and holder_uid != old_uid:
                conn.rollback()
                return {"ok": False, "code": "changed", "request": rowd}
            if holder_uid not in (str(new_uid), old_uid):
                conn.rollback()
                return {"ok": False, "code": "changed", "request": rowd}

            def _hget(col):
                try:
                    return holder[col]
                except Exception:
                    return None
            # 解除原 TG 及任何重复绑定，再把该 TG 绑定到目标账号
            conn.execute(
                f"DELETE FROM {BIND_TABLE} WHERE chat_id = ? OR user_id IN (?, ?)",
                (old_chat_id, new_uid, holder_uid),
            )
            conn.execute(
                f"INSERT INTO {BIND_TABLE} "
                f"(chat_id, user_id, username, bound_at, last_seen, emby_src, active_src, emby1_id, emby2_id) "
                f"VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (target_cid, holder_uid or str(new_uid), str(new_uname), now, now,
                 _hget("emby_src"), _hget("active_src"), _hget("emby1_id"), _hget("emby2_id")),
            )
        else:
            cur_bind = conn.execute(
                f"SELECT * FROM {BIND_TABLE} WHERE chat_id = ?", (target_cid,),
            ).fetchone()
            if cur_bind and rowd.get("old_user_id") and str(cur_bind["user_id"]) != str(rowd["old_user_id"]):
                conn.rollback()
                return {"ok": False, "code": "changed", "request": rowd}
            holder = conn.execute(
                f"SELECT chat_id FROM {BIND_TABLE} WHERE user_id = ? AND chat_id != ?",
                (str(new_uid), target_cid),
            ).fetchone()
            if holder:
                conn.rollback()
                return {"ok": False, "code": "target_taken", "request": rowd, "holder": str(holder["chat_id"])}

            if cur_bind:
                conn.execute(
                    f"UPDATE {BIND_TABLE} SET user_id = ?, username = ?, bound_at = ?, last_seen = ?, "
                    f"emby_src = NULL, active_src = NULL, emby1_id = NULL, emby2_id = NULL "
                    f"WHERE chat_id = ?",
                    (str(new_uid), str(new_uname), now, now, target_cid),
                )
            else:
                conn.execute(
                    f"INSERT INTO {BIND_TABLE} (chat_id, user_id, username, bound_at, last_seen) "
                    f"VALUES (?, ?, ?, ?, ?)",
                    (target_cid, str(new_uid), str(new_uname), now, now),
                )
        cur = conn.execute(
            f"UPDATE {REBIND_TABLE} SET status = 'approved', handled_at = ?, handled_by = ? "
            f"WHERE id = ? AND status = 'pending'",
            (now, str(operator_cid), int(rid)),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return {"ok": False, "code": "already", "request": rowd}
        conn.commit()
        weak_rec = None
        try:
            from app.services import weak_pw_guard as _wpg
            if int(rowd.get("new_weak_pw") or 0):
                weak_rec = _wpg.record_weak_binding(new_uid, new_uname, target_cid)
            else:
                _wpg.clear_weak(new_uid, "rebind_strong_password")
        except Exception as e:
            logger.warning(f"[换绑] 弱密码宽限登记失败: {e}")
        return {"ok": True, "code": "approved", "request": rowd, "weak_rec": weak_rec,
                "old_chat_id": str(rowd.get("old_chat_id") or "") if kind == "takeover" else ""}
    except Exception as e:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        logger.error(f"[换绑] 处理申请 #{rid} 失败: {e}")
        return {"ok": False, "code": "error", "error": str(e)}
    finally:
        if conn:
            conn.close()


def _apply_rebind(bot, cid, platform="tg", reason=""):
    """兼容旧调用：进入换绑输入流程（提交新账号后等待审批）。"""
    return _rebind(bot, cid, platform)


def _handle_rebind_callback(cq, bot) -> bool:
    """管理员点「同意 / 拒绝」。"""
    data = cq.get("data") or ""
    approve = data.startswith("rb_ok_")
    try:
        rid = int(data.rsplit("_", 1)[-1])
    except Exception:
        return True

    cid = str(cq["message"]["chat"]["id"])
    mid = cq["message"].get("message_id")
    token = cfg.get("tg_bot_token")
    frm = cq.get("from") or {}
    operator = frm.get("first_name") or frm.get("username") or cid

    if not cq.get("_pre_acked"):
        _answer_cb_query_async(cq.get("id"))

    if not _is_admin(cid):
        logger.warning(f"[换绑] 非管理员 {cid} 试图审批 #{rid}")
        return True

    res = _apply_rebind_decision(rid, approve, cid)
    code = res.get("code")
    row = res.get("request") or {}
    old_name = _row_val(row, "old_username", "") or "—"
    new_name = _row_val(row, "new_username", "") or "—"
    target_cid = str(_row_val(row, "chat_id", "") or "")

    if code == "missing":
        _edit_msg(
            cid, mid,
            f"🔁 <b>换绑申请</b> #{rid}\n━━━━━━━━━━━━━━\n⚠️ 申请不存在或已被删除。",
        )
        return True
    if code == "already":
        st = _row_val(row, "status", "")
        _edit_msg(
            cid, mid,
            f"🔁 <b>换绑申请</b> #{rid}（{_e(st)}）\n"
            f"━━━━━━━━━━━━━━\n"
            f"ℹ️ 该申请已处理，本次不会重复生效。\n"
            f"原账号：<b>{_e(old_name)}</b> → 新账号：<b>{_e(new_name)}</b>",
        )
        return True
    if code in ("legacy", "changed", "target_taken", "error"):
        reason_txt = _rebind_failure_text(res)
        _edit_msg(
            cid, mid,
            f"🔁 <b>换绑申请</b> #{rid} · 未能处理\n"
            f"━━━━━━━━━━━━━━\n"
            f"TG：<code>{_e(target_cid)}</code>\n"
            f"原账号：<b>{_e(old_name)}</b> → 新账号：<b>{_e(new_name)}</b>\n\n"
            f"❌ {_e(reason_txt)}",
            clear_buttons=False,
        )
        return True

    approved = (code == "approved")
    _kind = _row_val(row, "kind", "account") or "account"
    notified = _send_rebind_result(bot, target_cid, approved, old_name, new_name, _kind)
    if approved and _kind == "takeover":
        try:
            _old_cid = res.get("old_chat_id") or _row_val(row, "old_chat_id", "")
            if _old_cid:
                bot.send_message(
                    str(_old_cid),
                    f"ℹ️ <b>TG 绑定已调整</b>\n\n你的 Emby 账号 <b>{_e(new_name)}</b> 的 TG 绑定已由管理员改绑至新的 Telegram。\n当前 Telegram 已与账号解除绑定，如需继续使用请联系管理员。",
                    platform="tg",
                )
        except Exception as e:
            logger.warning(f"[换绑] 通知原 TG 失败: {e}")
    if approved and res.get("weak_rec"):
        try:
            from app.services import weak_pw_guard as _wpg
            _say(bot, target_cid, _wpg.warning_text(res["weak_rec"]), "tg")
        except Exception as e:
            logger.warning(f"[换绑] 发送弱密码提醒失败: {e}")
    try:
        from app.services import admin_ops
        admin_ops.audit(
            "换绑审批", f"request={rid} chat={target_cid}",
            f"{'同意' if approved else '拒绝'} {old_name} -> {new_name}", source="bot",
        )
    except Exception:
        pass

    if approved and _kind == "takeover":
        tail = (
            f"✅ <b>已同意换绑 TG</b>\n"
            f"原 TG 已解绑，新 TG <code>{_e(target_cid)}</code> 已绑定账号 <b>{_e(new_name)}</b>。"
        )
    elif approved:
        tail = (
            f"✅ <b>已同意换绑</b>\n"
            f"已自动改绑为新账号 <b>{_e(new_name)}</b>，原账号 <b>{_e(old_name)}</b> 已解绑。"
        )
    else:
        tail = (
            f"❌ <b>已拒绝换绑</b>\n"
            f"原绑定 <b>{_e(old_name)}</b> 保持不变。"
        )
    tail += (
        f"\n操作人：{_e(str(operator))}\n"
        f"用户通知：{'已发送' if notified else '⚠️ 发送失败，请手动联系'}"
    )
    _edit_msg(
        cid, mid,
        f"🔁 <b>换绑申请</b> #{rid}（已处理）\n"
        f"━━━━━━━━━━━━━━\n"
        f"TG：<code>{_e(target_cid)}</code>\n"
        f"原账号：<b>{_e(old_name)}</b>\n"
        f"新账号：<b>{_e(new_name)}</b>\n\n"
        f"{tail}",
    )
    return True


def _rebind(bot, cid, platform="tg"):
    """「换绑TG」：先询问新账号，验证后提交申请，等待管理员审批。"""
    b = get_binding(cid)
    if not b:
        return _say(
            bot, cid,
            "❌ 当前未注册/未绑定账号，不能换绑 TG。\n如需首次绑定，请发送 <code>/bind 用户名 密码</code> 或先注册账号。",
            platform, _start_kb(cid),
        )
    pending = _pending_rebind(cid)
    if pending:
        return _say(bot, cid, _rebind_pending_notice(pending), platform, _start_kb(cid))
    return _ask_rebind(bot, cid, platform)


# ==============================================================
# 多级面板 + 输入状态机
#
# 参考 Sakura_embyboss 的 judge_start_ikb / members_ikb / store_ikb
# 以及它的 chat.ask(120s)。那边是 pyrogram + asyncio，可以用 await 真的
# 阻塞等一条消息；这里是长轮询 + 单线程依次分发，所以用等价实现：
#   点按钮 → 记一条 120 秒有效的「待输入」状态 → 用户下一条纯文本被
#   handle_pending() 截获并处理 → 处理完立即清除，超时自动失效。
# 任何以 / 开头的消息都会先清掉待输入状态，保证命令永远能打断流程。
# ==============================================================

_PLAN_DAYS = {"月": 30, "季": 90, "半年": 180, "年": 365}
_PLAN_ALIAS = {
    "1": "月", "30": "月", "一月": "月",
    "3": "季", "90": "季", "三月": "季",
    "6": "半年", "180": "半年", "半年": "半年",
    "12": "年", "365": "年", "一年": "年",
}

_PENDING: dict = {}
_PENDING_TTL = 120
_pending_lock = threading.Lock()
_invite_schema_ready = False


def ensure_invite_schema():
    """给 invitations 补 created_by，用于「查询我的注册码」。"""
    global _invite_schema_ready
    if _invite_schema_ready:
        return
    _invite_schema_ready = True
    try:
        from app.services.admin_ops import ensure_invite_cols
        ensure_invite_cols()
    except Exception as e:
        logger.warning(f"[面板] invitations 升级失败: {e}")


def _pending_set(cid, action: str, **extra):
    with _pending_lock:
        _PENDING[str(cid)] = {"action": action, "at": time.time(), "extra": extra}


def _pending_get(cid):
    key = str(cid)
    with _pending_lock:
        st = _PENDING.get(key)
        if not st:
            return None
        if time.time() - st["at"] > _PENDING_TTL:
            _PENDING.pop(key, None)
            return None
        return st


def _pending_clear(cid):
    with _pending_lock:
        _PENDING.pop(str(cid), None)


def _ask_kb() -> dict:
    """二级追问页统一键盘：取消在上，返回主菜单在下。"""
    return {"inline_keyboard": [
        [_btn("❌ 取消", "p_cancel")],
        [_btn("♻️ 返回主菜单", "p_home")],
    ]}


def _ask(bot, cid, platform, action: str, text: str, **extra):
    """进入待输入状态并提示用户该怎么回。"""
    mid = _say_page(bot, cid, platform, text, _ask_kb())
    if mid:
        extra["page_mid"] = mid
    _pending_set(cid, action, **extra)


def _cancel_kb() -> dict:
    return {"inline_keyboard": [[_btn("♻️ 返回主菜单", "p_home")]]}


# ---------------- 定价 ----------------

def _unit_price(kind: str) -> int:
    """每 30 天的茉莉币单价。

    优先读面板 point_config 的独立键（renew_price / invite_price …），
    没有再按商城里同类商品折算，最后才用内置默认值。
    """
    conf = _point_conf()
    key = {"renew": "renew_price", "invite": "invite_price",
           "unban": "unban_price", "whitelist": "whitelist_price"}.get(kind, f"{kind}_price")
    raw = str(conf.get(key) or "").strip()
    if raw.isdigit():
        return int(raw)
    for it in _store_items():
        t = str(it.get("type") or "")
        try:
            cost = int(it.get("cost") or 0)
            val = max(1, int(it.get("val") or 30))
        except Exception:
            continue
        if kind == "renew" and t == "renew":
            return int(round(cost / val * 30))
        if kind == "invite" and (t == "invite" or str(it.get("id")) == "invite_code"):
            return int(round(cost / val * 30))
    return {"renew": 500, "invite": 2000, "unban": 300, "whitelist": 5000}.get(kind, 0)


def _price(kind: str, days: int, count: int = 1) -> int:
    blocks = max(1, int(math.ceil(int(days) / 30.0)))
    return _unit_price(kind) * blocks * max(1, int(count))


def _whitelist_on() -> bool:
    return str(_point_conf().get("enable_whitelist", "0")) == "1"


def _parse_plan(text: str):
    """把「月 1」「季」「12」解析成 (档位, 数量)。档位非法返回 (None, 0)。"""
    raw = (text or "").replace("，", " ").replace(",", " ").split()
    if not raw:
        return None, 0
    head = raw[0]
    if head not in _PLAN_DAYS:
        head = _PLAN_ALIAS.get(head, head)
    if head not in _PLAN_DAYS:
        return None, 0
    count = 1
    if len(raw) > 1 and raw[1].isdigit():
        count = max(1, min(int(raw[1]), 5))
    return head, count


# ---------------- 面板 ----------------

def _member_panel(cid) -> tuple:
    b = get_binding(cid)
    if not b:
        # 兜底：没绑定就直接给主面板，别让「个人中心」把未注册的人卡住
        return (_panel_text(cid), _start_kb(cid))
    canon = b["user_id"]
    data_uid = _shared_uid(b)
    name = b["username"]
    exp, left, expired = _expire_info(data_uid)
    if exp in ("未设置", "未设置（长期）"):
        exp_line = "长期有效"
    elif expired:
        exp_line = f"{exp}（已过期 {-left if left else 0} 天）"
    else:
        exp_line = f"{exp}（还剩 {left} 天）" if left is not None else exp
    bal = _points_balance(data_uid)
    _sec_st = _sec_get(canon)
    has_sec = bool(_sec_st)
    both = (_src_of(b) == "both" and _em2_on())
    cur_w = _bind_which(b)
    src_line = ""
    if both:
        src_line = (f"🌐 当前线路：<b>{SRC_LABEL.get(cur_w, '常规')}</b>"
                    f"（常规 / 追新都有，点下面的按钮切换）\n")
    text = (
        f"👤 <b>个人中心</b>\n"
        f"━━━━━━━━━━━━━━\n"
        f"👤 账号：<b>{_e(name)}</b>\n"
        f"{src_line}"
        f"📅 有效期：{_e(exp_line)}\n"
        f"🍒 茉莉币：<b>{bal}</b>\n"
        f"🔐 安全码：{_sec_status_txt(_sec_st, both)}\n"
        f"━━━━━━━━━━━━━━\n"
        f"点下面的按钮操作，红色状态代表需要注意。"
    )
    rows = []
    if both:
        rows.append([
            (("✅ " if cur_w == 1 else "") + "常规", "p_src:1:me"),
            (("✅ " if cur_w == 2 else "") + "追新", "p_src:2:me"),
        ])
    rows += [
        [("🔐 安全码", "p_safe"), ("🆘 忘记密码", "p_forgot")],
        [("🔑 改密码", "p_pass"), ("💠 我的设备", "u_devices")],
        # 主菜单按参考 Bot 精简掉了积分商城，但签到得的币总要有地方花：
        # 在个人中心留「余额明细 + 兑换商店」两个入口，避免币只能攒不能花。
        [("🍒 茉莉币", "u_coins"), ("🛒 兑换商店", "p_store")],
        [("♻️ 返回主菜单", "p_home")],
    ]
    return text, {"inline_keyboard": [[_btn(t, d) for t, d in r] for r in rows]}


def _store_panel(cid) -> tuple:
    if not _points_on():
        return ("⚠️ 茉莉币系统当前未开启，请联系管理员。", _cancel_kb())
    ensure_invite_schema()
    b = get_binding(cid)
    uid = _shared_uid(b) if b else None
    bal = _points_balance(uid) if uid else 0

    u_renew = _unit_price("renew")
    u_invite = _unit_price("invite")
    u_unban = _unit_price("unban")

    lines = [
        "🛒 <b>兑换商店</b>",
        "━━━━━━━━━━━━━━",
        f"我的余额：<b>{bal}</b> 币",
        "",
        f"📅 续期 <b>{u_renew}</b> 币/月",
        f"🎟 注册码 <b>{u_invite}</b> 币/月",
        f"🔥 解封 <b>{u_unban}</b> 币",
    ]
    if _whitelist_on():
        lines.append(f"♾️ 白名单 <b>{_unit_price('whitelist')}</b> 币")
    lines += ["", "点一项开始，中途发 /cancel 取消。"]

    rows = [
        [("📅 兑换续期", "p_buy_renew"), ("🎟 兑换注册码", "p_buy_invite")],
        [("🔥 兑换解封", "p_unban")],
    ]
    if _whitelist_on():
        rows[1].append(("♾️ 兑换白名单", "p_whitelist"))
    rows.append([("🔍 我的注册码", "p_codes"), ("🔄 刷新", "p_store")])
    rows.append([("♻️ 返回主菜单", "p_home")])
    return "\n".join(lines), {"inline_keyboard": [[_btn(t, d) for t, d in r] for r in rows]}


def _panel_send(bot, cid, platform, panel):
    text, kb = panel
    _say(bot, cid, text, platform, kb)


# ---------------- 管理面板（对齐 Sakura 的 gm_ikb_content） ----------------

def _admin_panel(cid) -> tuple:
    open_on = _open_reg_on()
    timing_left = _timing_left()
    limit = int(cfg.get("reg_limit") or 0)
    days = int(cfg.get("open_days") or 30)
    total = _emby_user_total()
    seats = _free_seats()
    try:
        b = get_binding(cid)
        who = f"，{_e(b['username'])}" if b else ""
    except Exception:
        who = ""

    try:
        pending_req = query_db("SELECT COUNT(*) AS n FROM media_requests WHERE status = 0", one=True)
        req_n = int((pending_req["n"] if pending_req and "n" in pending_req.keys() else 0) or 0)
        taken_req = query_db("SELECT COUNT(*) AS n FROM media_requests WHERE status = 4", one=True)
        req_t = int((taken_req["n"] if taken_req and "n" in taken_req.keys() else 0) or 0)
    except Exception:
        req_n, req_t = 0, 0
    try:
        ensure_rebind_schema()
        pending_rb = query_db(
            f"SELECT COUNT(*) AS n FROM {REBIND_TABLE} WHERE status = 'pending'", one=True
        )
        rebind_n = int((pending_rb["n"] if pending_rb and "n" in pending_rb.keys() else 0) or 0)
    except Exception:
        rebind_n = 0

    timing_txt = (
        f"🟢 剩 {_fmt_left(timing_left)}（上限 {_timing_total() or '不限'}）"
        if timing_left else "🔴 未开启"
    )
    seat_txt = f"{seats}"
    if _em2_on():
        try:
            _sc = _free_seats_by_scope()
            seat_txt += f"（常规 {_sc.get('1', 0)} / 追新 {_sc.get('2', 0)} / 通用 {_sc.get('both', 0)}）"
        except Exception:
            pass
    text = (
        f"⚙️ <b>管理菜单</b>{who}\n"
        f"━━━━━━━━━━━━━━\n"
        f"⭕ 自由注册 | {'🟢 已开启' if open_on else '🔴 已关闭'}\n"
        f"⏳ 定时注册 | {timing_txt}\n"
        f"🤖 注册天数 | {days} 天\n"
        f"⭕ 注册限制 | {'不限' if limit <= 0 else limit}\n"
        f"🎟 空闲席位 | {seat_txt}\n"
        f"👥 现有用户 | {total}\n"
        f"🎬 求片 | 待审 {req_n} / 待上片 {req_t}\n"
        f"🔁 换绑申请 | 待审 {rebind_n}"
    )
    rows = [
        [("⭕ 注册状态", "p_a_open"), ("🎟 生成注册码", "p_a_gen")],
        [("💊 查询注册码", "p_a_codes"), ("👥 用户列表", "p_a_users:0")],
        [("🏬 兑换设置", "p_a_price"), ("📜 审计日志", "p_a_audit")],
        [("▶️ 正在观看", "p_a_now"), ("🎯 求片审核", "p_a_req")],
        [("📋 求片列表", "p_a_reqlist"), ("🔁 换绑审批", "p_a_rebind")],
        [("👑 白名单", "p_a_wl"), ("💠 设备概览", "p_a_dev")],
        [("🌐 服务器状态", "u_status"), ("🕹️ 主界面", "p_home")],
    ]
    return text, {"inline_keyboard": [[_btn(t, d) for t, d in r] for r in rows]}


def _admin_open_panel() -> tuple:
    open_on = _open_reg_on()
    timing_left = _timing_left()
    limit = int(cfg.get("reg_limit") or 0)
    days = int(cfg.get("open_days") or 30)
    total = _emby_user_total()
    seats = _free_seats()

    timing_line = (
        f"定时注册：<b>🟢 剩 {_fmt_left(timing_left)}</b>"
        f"（上限 {_timing_total() or '不限'}，本轮已进 {max(0, total - _timing_base())} 人）"
        if timing_left else
        "定时注册：<b>🔴 未开启</b>"
    )
    text = (
        "⭕ <b>注册状态设置</b>\n"
        "━━━━━━━━━━━━━━\n"
        f"自由注册：<b>{'🟢 已开启' if open_on else '🔴 已关闭'}</b>\n"
        f"{timing_line}\n"
        f"注册天数：<b>{days}</b> 天\n"
        f"注册限制：<b>{'不限' if limit <= 0 else limit}</b>\n"
        f"现有用户：{total}　空闲邀请码席位：{seats}\n\n"
        "· <b>自由注册</b>：开启后，未注册的人点「👑 创建账户」回一句"
        "「用户名」就能直接开通（密码由 bot 自动生成），不用邀请码。\n"
        "· <b>定时注册</b>：限时又限量，到点或名额满自动关闭并播报；"
        f"点一下设置，例 <code>30 50</code>。\n"
        "· <b>注册限制</b>：总数上限，0 表示不限；到顶后自动停开。"
    )
    timing_btn = (
        f"⏳ 定时注册（剩 {_fmt_left(timing_left)}）"
        if timing_left else "⏳ 定时注册"
    )
    rows = [
        [(("🔴 关闭自由注册" if open_on else "🟢 开启自由注册"), "p_a_open_toggle")],
        [(timing_btn, "p_a_timing"),
         (f"🤖 天数（{days} 天）", "p_a_days")],
        [(f"⭕ 限制（{'不限' if limit <= 0 else limit}）", "p_a_limit")],
        [("♻️ 返回管理菜单", "p_admin")],
    ]
    return text, {"inline_keyboard": [[_btn(t, d) for t, d in r] for r in rows]}


def _admin_codes_panel() -> tuple:
    ensure_invite_schema()
    rows = query_db(
        "SELECT code, days, used_count, max_uses, created_at, created_by, emby_scope FROM invitations "
        "ORDER BY created_at DESC LIMIT 20"
    ) or []
    total = query_db("SELECT COUNT(*) AS n FROM invitations", one=True)
    total_n = int((total["n"] if total and "n" in total.keys() else 0) or 0)
    used = query_db(
        "SELECT COUNT(*) AS n FROM invitations WHERE COALESCE(used_count,0) >= COALESCE(max_uses,1)",
        one=True,
    )
    used_n = int((used["n"] if used and "n" in used.keys() else 0) or 0)
    left_n = query_db(
        "SELECT COALESCE(SUM(COALESCE(max_uses,1)-COALESCE(used_count,0)),0) AS n "
        "FROM invitations WHERE COALESCE(used_count,0) < COALESCE(max_uses,1)",
        one=True,
    )
    left_seats = int((left_n["n"] if left_n and "n" in left_n.keys() else 0) or 0)

    lines = [
        "💊 <b>注册码总览</b>",
        "━━━━━━━━━━━━━━",
        f"共 <b>{total_n}</b> 个码，已用完 {used_n} 个，剩余可用席位 {left_seats}",
        "",
    ]
    if not rows:
        lines.append("还没有生成过注册码，点「🎟 生成注册码」就行。")
    else:
        for r in rows:
            u = int(r["used_count"] or 0)
            m = int(r["max_uses"] or 1)
            who = r["created_by"] or "管理员"
            flag = "✅" if u < m else "⌛"
            sc = _invite_scope_of(r)
            lines.append(
                f"{flag} <code>{_e(r['code'])}</code>  {r['days'] or 30}天 "
                f"{u}/{m}　<i>{_e(who)}</i>　[{_scope_label(sc)}]"
            )
        lines += ["", "最近 20 个，按创建时间倒序。"]
    return "\n".join(lines), _cancel_kb()


def _admin_toggle_open(bot, cid, platform):
    new = 0 if _open_reg_on() else 1
    _set_conf(open_reg=new)
    logger.info(f"[面板] 自由注册被 {cid} 切到 {new}")
    _say(
        bot, cid,
        ("🟢 <b>自由注册已开启</b>\n\n未注册的人点「👑 创建账户」，回一句"
         "「用户名」就能直接开通（密码由 bot 自动生成，仍受注册限制约束）。"
         if new else
         f"🔴 <b>自由注册已关闭</b>\n\n菜单里的「👑 创建账户」仍保留，"
         f"但点击后会提示：{REGISTER_CLOSED_MSG}。"),
        platform, _admin_open_panel()[1],
    )
    _notify_admins(
        bot,
        f"⚙️ <b>注册开关变更</b>\n\n操作人：<code>{_e(str(cid))}</code>\n"
        f"自由注册 → {'🟢 开启' if new else '🔴 关闭'}",
    )


# ---------------- 管理面板·二级页（对齐 Sakura 的 gm_ikb_content） ----------------

_ADMIN_PLAN_TEXT = {
    "月": 30, "mon": 30, "month": 30,
    "季": 90, "sea": 90,
    "半年": 180, "half": 180,
    "年": 365, "year": 365,
}


def _admin_days(tok) -> int:
    t = str(tok or "").strip().lower()
    if t in _ADMIN_PLAN_TEXT:
        return _ADMIN_PLAN_TEXT[t]
    if t.isdigit():
        n = int(t)
        return n if 1 <= n <= 3650 else 0
    return 0


def _set_point_conf(**kv):
    for k, v in kv.items():
        row = query_db("SELECT key FROM point_config WHERE key = ?", (k,), one=True)
        if row:
            query_db("UPDATE point_config SET value = ? WHERE key = ?", (str(v), k))
        else:
            query_db("INSERT INTO point_config (key, value) VALUES (?, ?)", (k, str(v)))


def _admin_ask(bot, cid, platform, action, text, **extra):
    """管理端追问：键盘带「回管理菜单」，不与会员流程混。"""
    _pending_set(cid, action, **extra)
    kb = {"inline_keyboard": [[_btn("❌ 取消", "p_cancel"), _btn("⚙️ 管理菜单", "p_admin")]]}
    _say(bot, cid, text, platform, kb)


def _admin_days_flow(bot, cid, platform, text):
    raw = (text or "").strip().replace("天", "").replace(" ", "")
    if not raw.isdigit():
        return _admin_ask(bot, cid, platform, "a_days", "请回一个数字，例 <code>30</code>。")
    d = int(raw)
    if d < 1 or d > 3650:
        return _admin_ask(bot, cid, platform, "a_days", "天数要在 1–3650 之间，例 <code>30</code>。")
    _set_conf(open_days=d)
    from app.services import admin_ops
    admin_ops.audit("改注册天数", str(d), f"by {cid}")
    _say(bot, cid, f"✅ 自助建号默认时长改成 <b>{d}</b> 天。", platform, _admin_open_panel()[1])


def _admin_limit_flow(bot, cid, platform, text):
    raw = (text or "").strip().replace("个", "").replace(" ", "")
    if not raw.isdigit():
        return _admin_ask(bot, cid, platform, "a_limit", "请回一个数字，<code>0</code> 表示不限。")
    n = int(raw)
    if n > 1000000:
        return _admin_ask(bot, cid, platform, "a_limit", "数字太大了，给个 0–1000000 之间的。")
    _set_conf(reg_limit=n)
    from app.services import admin_ops
    admin_ops.audit("改注册限制", str(n), f"by {cid}")
    tail = "不限" if n <= 0 else f"上限 <b>{n}</b> 人"
    _say(bot, cid, f"✅ 注册限制已设为 {tail}。", platform, _admin_open_panel()[1])


def _admin_timing_flow(bot, cid, platform, text):
    """解析「30 50」= 30 分钟、总人数上限 50（总数口径，含现有用户）。"""
    s = (text or "").replace("，", " ").replace(",", " ").replace("　", " ").strip()
    parts = [p for p in s.split() if p]
    tip = (
        "🦄 <b>定时注册</b>\n\n"
        "请回两个数字：<b>时长（分钟）</b> + <b>总人数</b>\n"
        "例：<code>30 50</code> = 开 30 分钟，总数最多 50 人\n"
        "<code>60 0</code> = 开 60 分钟，不限人数\n\n"
        "到点或名额满会自动关闭并播报；开着的时候再点一次按钮可提前结束。"
    )
    if len(parts) < 2:
        return _admin_ask(bot, cid, platform, "a_timing", tip)
    try:
        minutes, total = int(parts[0]), int(parts[1])
    except ValueError:
        return _admin_ask(bot, cid, platform, "a_timing", tip)
    if minutes < 1 or minutes > 1440:
        return _admin_ask(bot, cid, platform, "a_timing", "时长给 1–1440 分钟，例 <code>30 50</code>。")
    if total < 0 or total > 100000:
        return _admin_ask(bot, cid, platform, "a_timing", "总人数给 0–100000，<code>0</code> 表示不限。")

    existing = _emby_user_total()
    if total > 0 and total <= existing:
        return _admin_ask(
            bot, cid, platform, "a_timing",
            f"现有 <b>{existing}</b> 人，总数 {total} 已经满了。\n"
            f"至少设 <code>{existing + 1}</code>，或写 <code>0</code> 不限。",
        )

    if _timing_on():
        _stop_timing(bot, "被新的设置替换", notify=False)
    _start_timing(minutes, total)

    from app.services import admin_ops
    admin_ops.audit("开启定时注册", f"{minutes}min/{total or '不限'}", f"by {cid}")
    tail = "不限" if total <= 0 else f"{total} 人（还能进 {max(0, total - existing)}）"
    _say(
        bot, cid,
        f"✅ <b>定时注册已开启</b>\n\n"
        f"⏳ 时长 | {minutes} 分钟\n"
        f"🎫 总数上限 | {tail}\n"
        f"🍉 现有用户 | {existing}\n\n"
        "到点自动关闭并播报；想提前结束就再点一次「⏳ 定时注册」。",
        platform, _admin_open_panel()[1],
    )
    _notify_admins(
        bot,
        f"⏳ <b>定时注册已开启</b>\n\n操作人：<code>{_e(str(cid))}</code>\n"
        f"时长 {minutes} 分钟 / 上限 {tail}",
    )


# -------- 生成注册码 --------

def _admin_gen_flow(bot, cid, platform, text):
    s = (text or "").replace("，", " ").replace(",", " ").replace("　", " ").strip()
    parts = [p for p in s.split() if p]
    if not parts:
        return _admin_ask(
            bot, cid, platform, "a_gen",
            "🎟 <b>生成注册码</b>\n\n回一句话：<b>时长</b> + <b>数量</b> [+ <b>范围</b>]\n"
            "例：<code>月 5</code> = 5 个 30 天的常规码\n"
            "<code>月 5 追新</code> = 5 个仅追新码\n"
            "<code>月 5 通用</code> = 5 个通用码（常规 + 追新同名建号）\n\n"
            "时长支持 <code>月 / 季 / 半年 / 年</code>，也可直接写天数；范围支持 "
            "<code>常规 / 追新 / 通用</code>（不写默认仅常规）。",
        )
    days = _admin_days(parts[0])
    if not days:
        return _admin_ask(
            bot, cid, platform, "a_gen",
            "时长没看懂。支持 <code>月 / 季 / 半年 / 年</code>，或直接写天数（1–3650）。\n"
            "例：<code>月 5</code>",
        )
    count = 1
    if len(parts) > 1:
        try:
            count = int(parts[1])
        except ValueError:
            return _admin_ask(bot, cid, platform, "a_gen", "数量请写数字，例 <code>月 5</code>。")
    count = max(1, min(count, 20))
    scope = _scope_from_tokens(parts[2:], "1")

    from app.services import admin_ops
    try:
        codes = admin_ops.gen_invites(days, count, created_by=f"管理员 {cid}", emby_scope=scope)
    except Exception as e:
        return _say(bot, cid, f"❌ 生成失败：{_e(e)}", platform, _admin_panel(cid)[1])

    shown_scope = scope if (scope == "1" or _em2_on()) else "1"
    base = (cfg.get("panel_url") or "").rstrip("/")
    lines = [f"🎟 <b>已生成 {len(codes)} 个注册码</b>（{days} 天）",
             f"🌐 范围：<b>{_scope_label(shown_scope)}</b>", "━━━━━━━━━━━━━━"]
    for c in codes:
        lines.append(f"<code>{_e(c)}</code>")
        if base:
            lines.append(f"{base}/invite/{_e(c)}")
    lines += ["", "直接把码或链接发出去，注册成功会自动扣减使用次数。"]
    _say(bot, cid, "\n".join(lines), platform, _admin_panel(cid)[1])


# -------- 注册码总览 --------

def _admin_codes_clear(bot, cid, platform):
    row = query_db(
        "SELECT COUNT(*) AS n FROM invitations WHERE COALESCE(used_count,0) < COALESCE(max_uses,1)",
        one=True,
    )
    n = int((row["n"] if row and "n" in row.keys() else 0) or 0)
    if n <= 0:
        return _panel_send(bot, cid, platform, _admin_codes_panel())
    query_db("DELETE FROM invitations WHERE COALESCE(used_count,0) < COALESCE(max_uses,1)")
    from app.services import admin_ops
    admin_ops.audit("清空未用注册码", f"{n} 个", f"by {cid}")
    _say(bot, cid, f"🧹 已清掉 <b>{n}</b> 个没用过的注册码。", platform, _admin_codes_panel()[1])


# -------- 用户列表 --------

_ADMIN_PER_PAGE = 8


def _auid_enc(which, uid) -> str:
    """管理面板按钮里的账号标识：追新账号带 '2:' 前缀，常规保持裸 uid（兼容旧按钮）。"""
    w = 2 if str(which) == "2" else 1
    return f"2:{uid}" if w == 2 else str(uid)


def _auid_parse(tok):
    """解析面板账号标识 → (which, uid)。"""
    s = str(tok or "").strip()
    if s.startswith("2:"):
        return 2, s[2:]
    if s.startswith("1:"):
        return 1, s[2:]
    return 1, s


def _admin_users_panel(page=0) -> tuple:
    from app.services import admin_ops
    insts = admin_ops._instances()
    entries = []
    for w in insts:
        try:
            users = admin_ops.list_emby_users(which=w) or []
        except Exception:
            if w == 1:
                raise
            users = []
        for u in users:
            entries.append((w, u))
    entries = sorted(entries, key=lambda x: (str((x[1] or {}).get("Name") or "").lower(), x[0]))
    per = _ADMIN_PER_PAGE
    pages = max(1, (len(entries) + per - 1) // per)
    try:
        page = int(page)
    except (TypeError, ValueError):
        page = 0
    page = max(0, min(page, pages - 1))
    chunk = entries[page * per:(page + 1) * per]

    multi = len(insts) > 1
    rows, buf = [], []
    for w, u in chunk:
        pol = u.get("Policy") or {}
        dot = "🔴 " if pol.get("IsDisabled") else "🟢 "
        name = str(u.get("Name") or "?")[:12]
        tag = f"[{'追新' if w == 2 else '常规'}] " if multi else ""
        buf.append((dot + tag + name, f"a_u:{_auid_enc(w, u.get('Id'))}"))
        if len(buf) == 2:
            rows.append(buf)
            buf = []
    if buf:
        rows.append(buf)
    if not rows:
        rows.append([("（没有账号）", "a_noop")])

    nav = []
    if page > 0:
        nav.append(("⬅️ 上一页", f"a_users:{page - 1}"))
    nav.append((f"{page + 1}/{pages}", "a_noop"))
    if page < pages - 1:
        nav.append(("下一页 ➡️", f"a_users:{page + 1}"))
    rows.append(nav)
    rows.append([("♻️ 返回管理菜单", "p_admin")])

    by_w = {}
    for w, _u in entries:
        by_w[w] = by_w.get(w, 0) + 1
    split_txt = (f"（常规 {by_w.get(1, 0)} / 追新 {by_w.get(2, 0)}）"
                 if multi else "")
    text = (
        "👥 <b>用户列表</b>\n"
        "━━━━━━━━━━━━━━\n"
        f"共 <b>{len(entries)}</b> 个账号{split_txt}，🟢 正常 / 🔴 已停用。\n"
        "点名字进详情，可续期、停用、删号、发币。"
    )
    return text, {"inline_keyboard": [[_btn(t, d) for t, d in r] for r in rows]}


def _admin_find_user_ex(tok):
    """按面板账号标识查 (which, user)；裸 uid 兼容旧按钮（先常规后追新）。"""
    from app.services import admin_ops
    w, raw = _auid_parse(tok)
    orders = [w]
    for x in admin_ops._instances():
        if x not in orders:
            orders.append(x)
    for ww in orders:
        try:
            for u in (admin_ops.list_emby_users(which=ww) or []):
                if str(u.get("Id")) == str(raw):
                    return ww, u
        except Exception:
            continue
    return None, None


def _admin_find_user(uid):
    return _admin_find_user_ex(uid)[1]


def _admin_user_panel(uid) -> tuple:
    from app.services import admin_ops
    w, u = _admin_find_user_ex(uid)
    if not u:
        text, kb = _admin_users_panel(0)
        return "❌ 没找到这个账号，可能刚被删除。\n\n" + text, kb
    real_uid = u.get("Id")
    name = u.get("Name") or "?"
    pol = u.get("Policy") or {}
    dis = bool(pol.get("IsDisabled"))
    try:
        canon = admin_ops._canon_uid(u)
    except Exception:
        canon = real_uid
    tok = _auid_enc(w, real_uid)
    meta = admin_ops.get_meta(real_uid) or {}
    exp, left, _expired = _expire_info(real_uid)
    pts = int(meta.get("points") or 0)
    vip = "✅" if meta.get("is_vip") else "—"
    cap = pol.get("SimultaneousStreamLimit")
    cap_t = f"{cap} 路" if cap else "默认"
    bind = query_db(
        "SELECT chat_id FROM tg_bindings WHERE user_id = ? OR username = ?",
        (canon, name), one=True,
    )
    bind_t = f"<code>{_e(str(bind['chat_id']))}</code>" if bind else "未绑定"
    exp_t = _e(str(exp))
    if isinstance(left, int) and left > 0:
        exp_t += f"（剩 {left} 天）"

    try:
        sibs = admin_ops._siblings(u, exclude=w) if _em2_on() else []
    except Exception:
        sibs = []
    if sibs:
        line_txt = "通用（常规 + 追新）"
    else:
        line_txt = "追新" if w == 2 else "常规"

    text = (
        f"👤 <b>{_e(name)}</b>\n"
        "━━━━━━━━━━━━━━\n"
        f"🆔 ID | <code>{_e(str(real_uid)[:8])}…</code>\n"
        f"🌐 线路 | {line_txt}\n"
        f"🪪 状态 | {'🔴 已停用' if dis else '🟢 正常'}\n"
        f"📅 到期 | {exp_t}\n"
        f"🎫 VIP | {vip}\n"
        f"🧵 并发 | {cap_t}\n"
        f"🍒 茉莉币 | {pts}\n"
        f"💬 TG | {bind_t}"
    )
    rows = [
        [("📅 +30 天", f"a_ud:r30:{tok}"), ("📅 +90 天", f"a_ud:r90:{tok}"), ("📅 +365 天", f"a_ud:r365:{tok}")],
        [(("▶️ 启用" if dis else "⏸ 停用"), f"a_ud:tog:{tok}"), ("🍒 +100 币", f"a_ud:coin:{tok}")],
        [("📺 设备", f"a_ud:dev:{tok}"), ("✂️ 踢下线", f"a_ud:kick:{tok}")],
        [("🗑 删除账号", f"a_udel:{tok}")],
        [("♻️ 返回列表", "a_users:0")],
    ]
    return text, {"inline_keyboard": [[_btn(t, d) for t, d in r] for r in rows]}


def _admin_user_do(bot, cid, platform, op, uid):
    from app.services import admin_ops
    w, u = _admin_find_user_ex(uid)
    real_uid = (u or {}).get("Id") or _auid_parse(uid)[1]
    name = (u or {}).get("Name") or str(real_uid)[:8]
    tok = _auid_enc(w or 1, real_uid)
    try:
        canon = admin_ops._canon_uid(u) if u else real_uid
    except Exception:
        canon = real_uid

    if op == "dev":
        devs = []
        try:
            devs = admin_ops.list_devices(real_uid, which=w or 1) or []
        except Exception as e:
            logger.warning(f"[管理] 设备接口不可用，改走兜底: {e}")
        if not devs:
            try:
                devs = _devices_from_api(real_uid, which=w or 1) or []
            except Exception:
                devs = []
        lines = [f"📺 <b>{_e(name)} 的设备</b>", "━━━━━━━━━━━━━━"]
        if not devs:
            lines.append("没有设备记录，或设备接口这会儿不通。")
        for d in devs[:8]:
            nm = d.get("Name") or d.get("name") or d.get("DeviceName") or "未知设备"
            app = d.get("AppName") or d.get("client") or ""
            last = str(d.get("DateLastActivity") or d.get("last") or "")[:19].replace("T", " ")
            lines.append(f"• {_e(str(nm))} {('· ' + _e(str(app))) if app else ''}\n  <i>{_e(last)}</i>")
        return _say(bot, cid, "\n".join(lines), platform, _admin_user_panel(tok)[1])

    msg = ""
    if op in ("r30", "r90", "r365"):
        days = {"r30": 30, "r90": 90, "r365": 365}[op]
        r = admin_ops.renew_user(real_uid, days, which=w or 1)
        msg = f"📅 <b>{_e(name)}</b> 续期 <b>{days}</b> 天，到期日 → <b>{_e(str(r.get('expire')))}</b>"
    elif op == "tog":
        cur = bool(((u or {}).get("Policy") or {}).get("IsDisabled"))
        admin_ops.set_disabled(canon, not cur)
        msg = f"{'▶️ 已启用' if cur else '⏸ 已停用'} <b>{_e(name)}</b>"
    elif op == "coin":
        bal = _add_points(real_uid, name, 100, "管理员发放")
        msg = f"🍒 <b>{_e(name)}</b> +100 币，当前余额 <b>{bal}</b>"
    elif op == "kick":
        targets = [(w or 1, real_uid)]
        if u and _em2_on():
            try:
                for sw, su in admin_ops._siblings(u, exclude=(w or 1)):
                    targets.append((sw, su.get("Id") or ""))
            except Exception:
                pass
        n = 0
        for tw, tu in targets:
            try:
                n += admin_ops.kick_user_sessions(tu, which=tw)
            except Exception:
                pass
        msg = f"✂️ 已中止 <b>{_e(name)}</b> 的 <b>{n}</b> 个播放会话"
    else:
        return _say(bot, cid, "未知操作。", platform, _admin_user_panel(tok)[1])

    _say(bot, cid, msg, platform, _admin_user_panel(tok)[1])


def _admin_user_del_confirm(uid) -> tuple:
    w, u = _admin_find_user_ex(uid)
    real_uid = (u or {}).get("Id") or _auid_parse(uid)[1]
    tok = _auid_enc(w or 1, real_uid)
    name = (u or {}).get("Name") or str(real_uid)[:8]
    text = (
        f"⚠️ <b>确认删除账号</b>\n"
        "━━━━━━━━━━━━━━\n"
        f"用户：<b>{_e(name)}</b>\n"
        f"线路：{'追新' if (w or 1) == 2 else '常规'}\n"
        f"ID：<code>{_e(str(real_uid)[:8])}…</code>\n\n"
        "删除后 Emby 账号、绑定关系都会没了，<b>不可恢复</b>。"
    )
    rows = [
        [("🗑 确认删除", f"a_udely:{tok}")],
        [("↩️ 不删了", f"a_u:{tok}")],
    ]
    return text, {"inline_keyboard": [[_btn(t, d) for t, d in r] for r in rows]}


def _admin_user_del_do(bot, cid, platform, uid):
    from app.services import admin_ops
    w, u = _admin_find_user_ex(uid)
    real_uid = (u or {}).get("Id") or _auid_parse(uid)[1]
    name = (u or {}).get("Name") or str(real_uid)[:8]
    try:
        admin_ops.delete_user(real_uid)
        try:
            canon = admin_ops._canon_uid(u) if u else real_uid
        except Exception:
            canon = real_uid
        query_db("DELETE FROM tg_bindings WHERE user_id = ?", (canon,))
        if str(real_uid) != str(canon):
            query_db("DELETE FROM tg_bindings WHERE user_id = ?", (real_uid,))
        msg = f"🗑 已删除 <b>{_e(name)}</b>，绑定关系一并清掉了。"
    except Exception as e:
        msg = f"❌ 删除失败：{_e(e)}"
    _say(bot, cid, msg, platform, _admin_users_panel(0)[1])


# -------- 兑换设置（定价） --------

def _admin_price_panel() -> tuple:
    renew = _unit_price("renew")
    invite = _unit_price("invite")
    unban = _unit_price("unban")
    white = _unit_price("whitelist")
    text = (
        "🏬 <b>兑换设置</b>\n"
        "━━━━━━━━━━━━━━\n"
        f"📅 续期 | <b>{renew}</b> 币 / 30 天\n"
        f"🎟 注册码 | <b>{invite}</b> 币 / 30 天 / 个\n"
        f"🔥 解封 | <b>{unban}</b> 币 / 次\n"
        f"♾️ 白名单 | <b>{white}</b> 币 / 次\n\n"
        "点下面的按钮改价，回一个数字就行，立刻生效。\n"
        "价格按 30 天折算：续 90 天 = 单价 × 3。"
    )
    rows = [
        [(f"📅 续期 {renew}", "a_price:renew"), (f"🎟 注册码 {invite}", "a_price:invite")],
        [(f"🔥 解封 {unban}", "a_price:unban"), (f"♾️ 白名单 {white}", "a_price:whitelist")],
        [("♻️ 返回管理菜单", "p_admin")],
    ]
    return text, {"inline_keyboard": [[_btn(t, d) for t, d in r] for r in rows]}


def _admin_price_flow(bot, cid, platform, text, kind):
    names = {"renew": "续期（币/30 天）", "invite": "注册码（币/30 天/个）",
             "unban": "解封（币/次）", "whitelist": "白名单（币/次）"}
    raw = (text or "").strip().replace("币", "").replace(" ", "")
    if not raw.isdigit():
        return _admin_ask(
            bot, cid, platform, "a_price",
            f"🏬 <b>改价：{names.get(kind, kind)}</b>\n\n回一个数字就行，例 <code>300</code>。",
            kind=kind,
        )
    val = int(raw)
    if val < 0 or val > 1000000:
        return _admin_ask(
            bot, cid, platform, "a_price",
            "数字太大或太小了，给个 0–1000000 之间的整数（0 表示免费）。", kind=kind,
        )
    _set_point_conf(**{f"{kind}_price": val})
    from app.services import admin_ops
    admin_ops.audit("改价", kind, f"{val} by {cid}")
    _say(bot, cid, f"✅ <b>{names.get(kind, kind)}</b> 已改成 <b>{val}</b> 币，立即生效。",
         platform, _admin_price_panel()[1])


# -------- 审计日志 --------

def _admin_audit_panel() -> tuple:
    try:
        rows = query_db(
            "SELECT action, target, detail, source, created_at FROM admin_audit "
            "ORDER BY id DESC LIMIT 15"
        ) or []
    except Exception:
        rows = []
    lines = ["📜 <b>审计日志</b>", "━━━━━━━━━━━━━━"]
    if not rows:
        lines.append("还没有记录。")
    for r in rows:
        act = r["action"] if "action" in r.keys() else ""
        tgt = r["target"] if "target" in r.keys() else ""
        det = r["detail"] if "detail" in r.keys() else ""
        at = str(r["created_at"] if "created_at" in r.keys() else "")[:16].replace("T", " ")
        lines.append(f"• <b>{_e(str(act))}</b> {_e(str(tgt))}\n  <i>{_e(str(det))[:60]}　{_e(at)}</i>")
    lines += ["", "最近 15 条，倒序。"]
    return "\n".join(lines), {"inline_keyboard": [[_btn("♻️ 返回管理菜单", "p_admin")]]}


# -------- 正在观看 --------

def _admin_now_panel() -> tuple:
    from app.services import admin_ops
    try:
        sess = admin_ops.playing_sessions() or []
    except Exception:
        sess = []
    lines = ["▶️ <b>正在观看</b>", "━━━━━━━━━━━━━━"]
    if not sess:
        lines.append("当前没人在看。")
    else:
        lines.append(f"共 <b>{len(sess)}</b> 个会话：\n")
    for s in sess[:12]:
        who = s.get("UserName") or "?"
        item = s.get("NowPlayingItem") or {}
        nm = item.get("Name") or "未知"
        cli = s.get("Client") or s.get("DeviceName") or ""
        lines.append(f"• <b>{_e(str(who))}</b> — {_e(str(nm))} {('· ' + _e(str(cli))) if cli else ''}")
    return "\n".join(lines), {"inline_keyboard": [[_btn("🔄 刷新", "p_a_now"), _btn("♻️ 返回", "p_admin")]]}


# -------- 求片审核 --------
# 与网页「工单大厅 /requests_admin」共用 media_requests / request_users 两张表：
#   status 0=待审 1=已通过 2=已入库 3=已拒绝 4=手动接单
# 所以 Bot 这边点通过/拒绝，网页刷新就能看到；网页那边操作，Bot 面板也是同一份数据。

_REQ_REJECT_REASONS = [
    "影片未上映", "剧集未开播", "未找到可用资源", "质量太差等待洗版",
    REQUEST_POLICY_REJECT_REASON, SHORT_DRAMA_REJECT_REASON,
]


def _admin_web_url() -> str:
    try:
        u = cfg.get("pulse_url") or cfg.get_main_public_url() or ""
    except Exception:
        u = ""
    return (u or "").rstrip("/")


def _mp_subscribe(row) -> tuple:
    """把一条求片推给 MoviePilot 订阅（与网页审批同一套接口）。返回 (ok, 说明)。"""
    url = str(cfg.get("moviepilot_url") or "").strip()
    token = str(cfg.get("moviepilot_token") or "").strip().strip("'\"")
    if not url or not token:
        return False, "未配置 MoviePilot，只标记为已通过"
    mtype = row["media_type"] if "media_type" in row.keys() else "movie"
    payload = {
        "name": row["title"],
        "tmdbid": int(row["tmdb_id"]),
        "year": str(row["year"] or ""),
        "type": "电影" if mtype == "movie" else "电视剧",
    }
    season = int((row["season"] if "season" in row.keys() else 0) or 0)
    if mtype == "tv" and season:
        payload["season"] = season
    try:
        r = requests.post(
            f"{url.rstrip('/')}/api/v1/subscribe/",
            json=payload, headers={"X-API-KEY": token}, timeout=12,
        )
        if r.status_code < 400:
            return True, "已推送 MoviePilot 自动下载"
        return False, f"MoviePilot 返回 {r.status_code}"
    except Exception as e:
        return False, f"MoviePilot 连接失败（{e}）"


def _req_short(title, season) -> str:
    """审核按钮用短标题：保留明确季号，缩短剧名时仍让不同季可区分。"""
    s = str(title or "?").strip()
    sea = int(season or 0)
    suffix = f"·第{sea}季" if sea > 0 else ""
    # Telegram 按钮有字符上限；优先保留季号，剧名只在必要时截断。
    room = max(1, 28 - len(suffix))
    if len(s) > room:
        s = s[:room - 1] + "…"
    return f"{s}{suffix}"


def _tmdb_link(tmdb_id, media_type="movie") -> str:
    kind = "tv" if str(media_type or "") in ("tv", "series") else "movie"
    return f"https://www.themoviedb.org/{kind}/{tmdb_id}"


def _admin_req_panel() -> tuple:
    """两段：待审（0）+ 待上片（4）。没配 MP 时按钮就是「接单 / 已上片」。"""
    try:
        fresh = query_db(
            "SELECT tmdb_id, title, year, season, media_type, created_at "
            "FROM media_requests WHERE status = 0 ORDER BY created_at DESC LIMIT 3"
        ) or []
        taken = query_db(
            "SELECT tmdb_id, title, year, season, media_type, created_at, status "
            "FROM media_requests WHERE status IN (1, 4) ORDER BY updated_at DESC LIMIT 3"
        ) or []
        n0 = query_db("SELECT COUNT(*) AS n FROM media_requests WHERE status = 0", one=True)
        n4 = query_db("SELECT COUNT(*) AS n FROM media_requests WHERE status IN (1, 4)", one=True)
        n0 = int((n0["n"] if n0 and "n" in n0.keys() else 0) or 0)
        n4 = int((n4["n"] if n4 and "n" in n4.keys() else 0) or 0)
    except Exception:
        fresh, taken, n0, n4 = [], [], 0, 0

    mp_on = bool(str(cfg.get("moviepilot_url") or "").strip() and str(cfg.get("moviepilot_token") or "").strip())

    lines = [
        "🎯 <b>求片审核</b>",
        "━━━━━━━━━━━━━━",
        f"待审 <b>{n0}</b> 条　待上片 <b>{n4}</b> 条",
        f"模式：{'🚀 MoviePilot 自动下载' if mp_on else '🖐 手动上片'}",
    ]
    if not fresh and not taken:
        lines.append("")
        lines.append("现在没有待处理的求片。")

    if fresh:
        lines.append("")
        lines.append("<b>待审</b>")
        for r in fresh:
            title = str(r["title"] or "")
            sea = int((r["season"] if "season" in r.keys() else 0) or 0)
            year = r["year"] if "year" in r.keys() else ""
            nm = _req_label(title, sea, r["tmdb_id"] if "tmdb_id" in r.keys() else 0,
                            r["media_type"] if "media_type" in r.keys() else "movie")
            lines.append(f"• {_e(nm)}{(' (' + _e(str(year)) + ')') if year else ''}")

    if taken:
        lines.append("")
        lines.append("<b>待上片</b>")
        for r in taken:
            title = str(r["title"] or "")
            sea = int((r["season"] if "season" in r.keys() else 0) or 0)
            nm = _req_label(title, sea, r["tmdb_id"] if "tmdb_id" in r.keys() else 0,
                            r["media_type"] if "media_type" in r.keys() else "movie")
            lines.append(f"• {_e(nm)}")

    rows_kb = []
    for r in fresh:
        tid = r["tmdb_id"]; sea = int((r["season"] if "season" in r.keys() else 0) or 0)
        mt = r["media_type"] if "media_type" in r.keys() else "movie"
        short = _req_short(r["title"], sea)
        if mp_on:
            rows_kb.append([
                _btn(f"🚀 {short}", f"a_req_ok:{tid}_{sea}"),
                _btn(f"🖐 {short}", f"a_req_take:{tid}_{sea}"),
                _btn("✖️", f"a_req_no:{tid}_{sea}"),
                _view_btn("🔗", _tmdb_link(tid, mt)),
            ])
        else:
            rows_kb.append([
                _btn(f"🖐 接单 {short}", f"a_req_take:{tid}_{sea}"),
                _btn(f"✖️ 拒绝", f"a_req_no:{tid}_{sea}"),
                _view_btn("🔗", _tmdb_link(tid, mt)),
            ])

    for r in taken:
        tid = r["tmdb_id"]; sea = int((r["season"] if "season" in r.keys() else 0) or 0)
        mt = r["media_type"] if "media_type" in r.keys() else "movie"
        rows_kb.append([
            _btn(f"✅ 已上片 {_req_short(r['title'], sea)}", f"a_req_done:{tid}_{sea}"),
            _view_btn("🔗", _tmdb_link(tid, mt)),
        ])

    rows_kb.append([_btn("🔄 刷新", "p_a_req")])
    web = _admin_web_url()
    if web:
        rows_kb.append([_view_btn("💻 网页工单大厅", f"{web}/requests_admin")])
    rows_kb.append([_btn("♻️ 返回管理菜单", "p_admin")])
    return "\n".join(lines), {"inline_keyboard": rows_kb}


def _admin_req_reject_menu(tmdb_id, season) -> tuple:
    text = (
        "✖️ <b>拒绝求片</b>\n\n"
        "选一个理由，会写进工单备注并通知用户："
    )
    rows = []
    for i, why in enumerate(_REQ_REJECT_REASONS):
        rows.append([_btn(why, f"a_req_x:{tmdb_id}_{season}_{i}")])
    rows.append([_btn("✏️ 自定义理由", f"a_req_xc:{tmdb_id}_{season}")])
    rows.append([_btn("♻️ 返回列表", "p_a_req")])
    return text, {"inline_keyboard": rows}


def _admin_req_reject_custom_flow(bot, cid, platform, text, extra):
    """管理员点「✏️ 自定义理由」后输入的文本 → 作为拒绝理由写进工单备注并通知用户。"""
    raw = " ".join(str(text or "").split()).strip()
    tid = str((extra or {}).get("tmdb_id") or "0")
    sea = str((extra or {}).get("season") or "0")
    if not raw:
        return _admin_ask(bot, cid, platform, "a_reqx",
                          "理由不能为空，请重新输入要写进工单并通知用户的拒绝理由。",
                          tmdb_id=tid, season=sea)
    if len(raw) > 100:
        return _admin_ask(bot, cid, platform, "a_reqx",
                          "理由最多 100 字，请缩短后重新输入。",
                          tmdb_id=tid, season=sea)
    # 避免自定义文本里的 HTML 特殊字符破坏 Telegram 消息与管理员卡片解析
    for a, b in (("<", "＜"), (">", "＞"), ("&", "＆")):
        raw = raw.replace(a, b)
    _admin_req_do(bot, cid, platform, "reject", tid, sea, reason=raw)


def _admin_req_do(bot, cid, platform, mode: str, tmdb_id, season, reason=None, back: str = "list"):
    """mode: approve(推 MP) / take(接单) / done(已上片) / reject(拒绝)。

    没配 MoviePilot 时不存在「推送」这一步，approve 自动降级成接单。
    """
    try:
        tid = int(tmdb_id)
        sea = int(season or 0)
    except (TypeError, ValueError):
        return _panel_send(bot, cid, platform, _admin_req_panel())

    row = query_db(
        "SELECT tmdb_id, title, year, season, media_type FROM media_requests "
        "WHERE tmdb_id = ? AND season = ?",
        (tid, sea), one=True,
    )
    if not row:
        return _panel_send(bot, cid, platform, _admin_req_panel())

    name = str(row["title"] or "")
    if sea:
        name += f" 第{sea}季"

    # 审核动作同样按求片内容规则判定：违规工单只能拒绝，不能推 MP/接单/入库。
    if mode in ("approve", "take", "done"):
        vres = check_request_policy(row["title"] or "")
        if vres.get("blocked"):
            return _say(
                bot, cid,
                f"✖️ <b>该工单不能通过/接单</b>\n\n"
                f"《{_e(name)}》命中求片内容限制（{_e(vres.get('category') or '成人色情向')}）。\n"
                f"请使用拒绝按钮，选择理由「{_e(vres.get('reason') or REQUEST_POLICY_REJECT_REASON)}」。",
                platform, _admin_req_panel()[1],
            )

    mp_on = bool(str(cfg.get("moviepilot_url") or "").strip() and str(cfg.get("moviepilot_token") or "").strip())
    if mode == "approve" and not mp_on:
        mode = "take"

    if mode == "approve":
        pushed, note = _mp_subscribe(row)
        if pushed:
            st, head = 1, "🚀 已推送下载"
            user_head = "📥 你的求片已通过，正在自动下载"
        else:
            st, head = 4, f"⚠️ 推送失败（{note}），已转为接单"
            user_head = "🖐 你的求片已接单，管理员正在上片"
    elif mode == "take":
        st, head, note = 4, "🖐 已接单，记得上好片点「已上片」", "已接单，手动上片"
        user_head = "🖐 你的求片已接单，管理员正在上片"
    elif mode == "done":
        st, head, note = 2, "✅ 已标记入库", "已上片入库"
        user_head = "✅ 你的求片已入库，可以去看了"
    else:
        why = reason or "管理员拒绝"
        st, head, note = 3, f"✖️ 已拒绝（{why}）", f"已拒绝：{why}"
        user_head = f"❌ 你的求片被拒绝（{why}）"

    change = change_request_status(tid, sea, st, reason=reason, source="bot", bot=bot)
    if not change.get("ok"):
        return _say(bot, cid, f"⚠️ {change.get('error', '状态更新失败')}", platform, _admin_req_panel()[1])

    try:
        from app.services import admin_ops
        admin_ops.audit("求片审核", f"tmdb={tid} s={sea}", note, source="bot")
    except Exception:
        pass

    if back == "detail":
        dtext, dkb = _admin_req_detail_panel(tid, sea, notice=f"{head}：<b>{_e(name)}</b>")
        _say(bot, cid, dtext, platform, dkb)
        return
    txt, kb = _admin_req_panel()
    _say(bot, cid, f"{head}：<b>{_e(name)}</b>\n\n{txt}", platform, kb)


# -------- 求片列表（/reqlist：全量查看 + 更新进度 / 标记完成 / 编辑 / 删除） --------

_REQ_LIST_PAGE_SIZE = 5
_REQ_LIST_STATUS_ICON = {0: "⏳", 1: "📥", 2: "✅", 3: "❌", 4: "🖐"}
_REQ_LIST_STATUS_SHORT = {0: "待处理", 1: "待下载", 2: "已入库", 3: "已拒绝", 4: "正在上片"}
_REQ_MEDIA_LABELS = {"movie": "电影", "tv": "剧集", "anime": "动漫", "documentary": "纪录片"}
_REQ_LABEL_TO_MEDIA = {"电影": "movie", "movie": "movie", "剧集": "tv", "tv": "tv",
                       "动漫": "anime", "anime": "anime", "纪录片": "documentary", "documentary": "documentary"}


def _req_type_label(mt) -> str:
    key = str(mt or "movie").strip().lower()
    return _REQ_MEDIA_LABELS.get(key, str(mt or "movie"))


def _req_tmdb_display(tid) -> str:
    try:
        n = int(tid)
    except Exception:
        n = 0
    return f"<code>tmdb.{n}</code>" if n > 0 else "<i>未匹配（人工求片）</i>"


_REQ_TMDB_FIX_CACHE = {}


def _req_manual_tmdb_fix(tid, sea, row) -> int:
    """人工求片（tmdb_id <= 0 的负数占位单）按片名懒补全真实 TMDB 并回写数据库。

    网页/机器人提交时若没有选中 TMDB 搜索建议、且提交当下 TMDB 查询失败，就会落成
    负数占位 id；这里在管理端查看时再试一次，匹配到就回写 tmdb_id / 海报 / 年份，
    让「未匹配（人工求片）」只剩真正搜不到条目的工单。
    """
    try:
        if int(tid or 0) > 0:
            return int(tid)
    except Exception:
        pass
    title = str((row or {}).get("title") or "").strip()
    mtype = str((row or {}).get("media_type") or "movie")
    if not title:
        return tid
    try:
        sea = int(sea or 0)
    except Exception:
        sea = 0
    ck = f"{mtype}|{sea}|{title}"
    now = time.time()
    hit = _REQ_TMDB_FIX_CACHE.get(ck)
    if hit and now - hit[0] < 600:
        return hit[1]
    real = 0
    meta = {}
    try:
        from app.routers import media_request as _mr
        typ = "剧集" if mtype == "tv" else "电影"
        meta = _mr._tmdb_meta_lookup(title, typ) or {}
        real = int(meta.get("tmdb_id") or 0)
    except Exception as e:
        logger.warning(f"[求片] 人工单 TMDB 补全失败 {title}: {e}")
    if real <= 0:
        _REQ_TMDB_FIX_CACHE[ck] = (now, tid)
        return tid
    try:
        old_tid = int(tid)
        poster = meta.get("poster_path") or ""
        year = str(meta.get("year") or "")
        rating = str(meta.get("rating") or "")
        conn = sqlite3.connect(DB_PATH, timeout=15)
        c = conn.cursor()
        c.execute("SELECT tmdb_id FROM media_requests WHERE tmdb_id = ? AND season = ?", (real, sea))
        exists = c.fetchone() is not None
        if exists:
            # 目标工单已存在：把请求人并入已有工单后移除占位单
            c.execute(
                "INSERT OR IGNORE INTO request_users (tmdb_id, user_id, username, season) "
                "SELECT ?, user_id, username, season FROM request_users WHERE tmdb_id = ? AND season = ?",
                (real, old_tid, sea),
            )
            c.execute("DELETE FROM request_users WHERE tmdb_id = ? AND season = ?", (old_tid, sea))
            c.execute("DELETE FROM media_requests WHERE tmdb_id = ? AND season = ?", (old_tid, sea))
            c.execute(
                "UPDATE media_requests SET poster_path = CASE WHEN COALESCE(poster_path,'')='' THEN ? ELSE poster_path END, "
                "year = CASE WHEN COALESCE(year,'')='' THEN ? ELSE year END WHERE tmdb_id = ? AND season = ?",
                (poster, year, real, sea),
            )
        else:
            c.execute(
                "UPDATE media_requests SET tmdb_id = ?, poster_path = CASE WHEN COALESCE(poster_path,'')='' THEN ? ELSE poster_path END, "
                "year = CASE WHEN COALESCE(year,'')='' THEN ? ELSE year END, rating = CASE WHEN COALESCE(rating,'')='' THEN ? ELSE rating END "
                "WHERE tmdb_id = ? AND season = ?",
                (real, poster, year, rating, old_tid, sea),
            )
            c.execute("UPDATE request_users SET tmdb_id = ? WHERE tmdb_id = ? AND season = ?", (real, old_tid, sea))
        c.execute("UPDATE app_requests SET tmdb_id = ? WHERE tmdb_id = ?", (real, old_tid))
        conn.commit()
        conn.close()
    except Exception as e:
        logger.warning(f"[求片] 人工单 TMDB 回写失败 {title} -> {real}: {e}")
        _REQ_TMDB_FIX_CACHE[ck] = (now, tid)
        return tid
    _REQ_TMDB_FIX_CACHE[ck] = (now, real)
    logger.info(f"[求片] 人工单自动补全 TMDB：{title} #{old_tid} -> {real}")
    return real


def _req_key_parse(payload) -> tuple:
    bits = str(payload or "").split("_")
    try:
        tid = int(bits[0])
    except Exception:
        tid = 0
    try:
        sea = int(bits[1]) if len(bits) > 1 else 0
    except Exception:
        sea = 0
    return tid, sea


def _req_row_by_key(tid, sea):
    try:
        row = query_db("SELECT * FROM media_requests WHERE tmdb_id = ? AND season = ?", (int(tid), int(sea or 0)), one=True)
        return dict(row) if row else None
    except Exception:
        return None


def _req_title_full(row) -> str:
    title = str((row or {}).get("title") or "—")
    sea = int((row or {}).get("season") or 0)
    return f"{title} 第{sea}季" if sea else title


def _admin_req_list_panel(page=0, notice: str = "") -> tuple:
    """求片列表分页总览：每条一个详情入口，详情页内做进度/完成/编辑/删除。"""
    try:
        page = max(0, int(page))
    except Exception:
        page = 0
    size = _REQ_LIST_PAGE_SIZE
    total = 0
    try:
        c = query_db("SELECT COUNT(*) AS n FROM media_requests", one=True)
        total = int((c["n"] if c and "n" in c.keys() else 0) or 0)
    except Exception:
        total = 0
    pages = max(1, (total + size - 1) // size)
    if page >= pages:
        page = pages - 1
    rows = []
    try:
        rows = query_db(
            "SELECT m.tmdb_id, m.title, m.year, m.season, m.media_type, m.status, m.reject_reason, "
            "m.created_at, m.updated_at, "
            "(SELECT GROUP_CONCAT(DISTINCT u.username) FROM request_users u "
            " WHERE u.tmdb_id = m.tmdb_id AND u.season = m.season) AS users "
            "FROM media_requests m ORDER BY m.updated_at DESC, m.created_at DESC LIMIT ? OFFSET ?",
            (size, page * size),
        ) or []
    except Exception:
        rows = []
    smap = {}
    try:
        for r in (query_db("SELECT status, COUNT(*) AS n FROM media_requests GROUP BY status") or []):
            smap[int(r["status"] or 0)] = int(r["n"] or 0)
    except Exception:
        smap = {}
    lines = ["📋 <b>求片列表</b>", "━━━━━━━━━━━━━━"]
    if notice:
        lines += [notice, ""]
    lines.append(f"共 <b>{total}</b> 条 · 第 {page + 1}/{pages} 页")
    lines.append(
        f"⏳ 待处理 {smap.get(0, 0)} · 📥 待下载 {smap.get(1, 0)} · 🖐 上片中 {smap.get(4, 0)}"
        f" · ✅ 已入库 {smap.get(2, 0)} · ❌ 已拒绝 {smap.get(3, 0)}"
    )
    if not rows:
        lines += ["", "还没有任何求片记录。"]
    else:
        lines.append("")
        for i, r in enumerate(rows):
            rd = dict(r)
            st = int(rd.get("status") or 0)
            sea = int(rd.get("season") or 0)
            no = page * size + i + 1
            icon = _REQ_LIST_STATUS_ICON.get(st, "📝")
            label = _REQ_LIST_STATUS_SHORT.get(st, "处理中")
            year = f" ({rd['year']})" if rd.get("year") else ""
            users = str(rd.get("users") or "") or "—"
            tid_fixed = _req_manual_tmdb_fix(rd.get("tmdb_id"), sea, rd)
            lines.append(f"<b>{no}.</b> {icon} <b>{_e(_req_title_full(rd))}</b>{_e(year)} · {label}")
            lines.append(
                f"　　{_e(_req_type_label(rd.get('media_type')))} · 求片人：{_e(users)}"
                f" · {_req_tmdb_display(tid_fixed)}"
            )
    kb = []
    for r in rows:
        rd = dict(r)
        st = int(rd.get("status") or 0)
        sea = int(rd.get("season") or 0)
        tid = _req_manual_tmdb_fix(rd.get("tmdb_id"), sea, rd)
        nm = _req_title_full(rd)
        short = nm if len(nm) <= 12 else nm[:12] + "…"
        icon = _REQ_LIST_STATUS_ICON.get(st, "📝")
        kb.append([_btn(f"{icon} {short} · {_REQ_LIST_STATUS_SHORT.get(st, '处理中')}",
                        f"p_a_rld:{tid}_{sea}")])
    nav = []
    if page > 0:
        nav.append(_btn("⬅️ 上一页", f"p_a_rli:{page - 1}"))
    nav.append(_btn("🔄 刷新", f"p_a_rli:{page}"))
    if page < pages - 1:
        nav.append(_btn("下一页 ➡️", f"p_a_rli:{page + 1}"))
    kb.append(nav)
    kb.append([_btn("♻️ 返回管理菜单", "p_admin")])
    return "\n".join(lines), {"inline_keyboard": kb}


def _admin_req_detail_panel(tmdb_id, season, notice: str = "") -> tuple:
    tid, sea = int(tmdb_id), int(season or 0)
    rd = _req_row_by_key(tid, sea)
    if not rd:
        return _admin_req_list_panel(0, notice="⚠️ 该求片不存在或已被删除")
    tid = _req_manual_tmdb_fix(tid, sea, rd)
    rd["tmdb_id"] = tid
    users = []
    try:
        users = [str(x["username"] or "") for x in (query_db(
            "SELECT DISTINCT username FROM request_users WHERE tmdb_id = ? AND season = ?",
            (tid, sea)) or []) if str(x["username"] or "").strip()]
    except Exception:
        users = []
    st = int(rd.get("status") or 0)
    lines = ["📋 <b>求片详情</b>", "━━━━━━━━━━━━━━"]
    if notice:
        lines += [notice, ""]
    lines += [
        f"📺 片名：<b>《{_e(_req_title_full(rd))}》</b>",
        f"📅 年份：{_e(str(rd.get('year') or '未填写'))}",
        f"🎭 类型：{_e(_req_type_label(rd.get('media_type')))}",
        f"🆔 TMDB：{_req_tmdb_display(tid)}",
        f"📊 状态：{_request_status_text(st, rd.get('reject_reason') or '')}",
        f"👤 求片人：{_e('、'.join(users) if users else '—')}",
    ]
    note = str(rd.get("note") or "").strip()
    if note:
        lines.append(f"📝 备注：{_e(note)}")
    upd = str(rd.get("updated_at") or rd.get("created_at") or "")[:16]
    if upd:
        lines.append(f"🕒 最近更新：{_e(upd)}")
    kb = {"inline_keyboard": [
        [_btn("🔄 更新进度", f"p_a_rlu:{tid}_{sea}"), _btn("✅ 标记完成", f"p_a_rls:2:{tid}_{sea}")],
        [_btn("✏️ 编辑", f"p_a_rle:{tid}_{sea}"), _btn("🗑 删除", f"p_a_rlx:{tid}_{sea}")],
        [_btn("♻️ 返回列表", "p_a_rli:0"), _btn("⚙️ 管理菜单", "p_admin")],
    ]}
    return "\n".join(lines), kb


def _admin_req_progress_panel(tmdb_id, season) -> tuple:
    tid, sea = int(tmdb_id), int(season or 0)
    rd = _req_row_by_key(tid, sea)
    if not rd:
        return _admin_req_list_panel(0, notice="⚠️ 该求片不存在或已被删除")
    st = int(rd.get("status") or 0)
    mp_on = bool(str(cfg.get("moviepilot_url") or "").strip() and str(cfg.get("moviepilot_token") or "").strip())
    options = {
        0: [(1, "📥 已通过 · 待下载"), (4, "🖐 正在上片"), (2, "✅ 已入库"), (3, "❌ 标记拒绝")],
        1: [(2, "✅ 已入库"), (3, "❌ 标记拒绝")],
        4: [(2, "✅ 已入库"), (3, "❌ 标记拒绝")],
        2: [],
        3: [],
    }.get(st, [])
    lines = [
        "🔄 <b>更新求片进度</b>",
        "━━━━━━━━━━━━━━",
        f"📺 片名：<b>《{_e(_req_title_full(rd))}》</b>",
        f"📊 当前状态：{_request_status_text(st, rd.get('reject_reason') or '')}",
        "",
    ]
    if not options:
        lines.append("当前状态不可再变更（已入库 / 已拒绝）。如需重新处理，请先编辑或在网页端操作。")
    elif st == 0 and not mp_on:
        lines.append("未配置 MoviePilot：「已通过 · 待下载」会自动转为「正在上片」。")
    else:
        lines.append("选择新的进度状态：")
    kb_rows = []
    for target, label in options:
        kb_rows.append([_btn(label, f"p_a_rls:{target}:{tid}_{sea}")])
    kb_rows.append([_btn("↩️ 返回详情", f"p_a_rld:{tid}_{sea}"), _btn("♻️ 求片列表", "p_a_rli:0")])
    return "\n".join(lines), {"inline_keyboard": kb_rows}


def _admin_req_edit_panel(tmdb_id, season) -> tuple:
    tid, sea = int(tmdb_id), int(season or 0)
    rd = _req_row_by_key(tid, sea)
    if not rd:
        return _admin_req_list_panel(0, notice="⚠️ 该求片不存在或已被删除")
    text = (
        "✏️ <b>编辑求片</b>\n\n"
        f"📺 片名：<b>《{_e(_req_title_full(rd))}》</b>\n"
        f"📅 年份：{_e(str(rd.get('year') or '未填写'))}\n"
        f"🎭 类型：{_e(_req_type_label(rd.get('media_type')))}\n"
        f"📝 备注：{_e(str(rd.get('note') or '').strip() or '无')}\n\n"
        "选择要修改的字段："
    )
    kb = {"inline_keyboard": [
        [_btn("✏️ 改片名", f"p_a_rlf:title:{tid}_{sea}"), _btn("📅 改年份", f"p_a_rlf:year:{tid}_{sea}")],
        [_btn("🎭 改类型", f"p_a_rlf:type:{tid}_{sea}"), _btn("📝 改备注", f"p_a_rlf:note:{tid}_{sea}")],
        [_btn("↩️ 返回详情", f"p_a_rld:{tid}_{sea}"), _btn("♻️ 求片列表", "p_a_rli:0")],
    ]}
    return text, kb


_REQ_EDIT_PROMPTS = {
    "title": ("改片名", "回一句话发送新的片名（最多 60 字）。"),
    "year": ("改年份", "回 4 位年份，例 <code>2024</code>；回 <code>0</code> 或「清空」清除年份。"),
    "type": ("改类型", "回一个类型：<code>电影</code> / <code>剧集</code> / <code>动漫</code> / <code>纪录片</code>。"),
    "note": ("改备注", "回一句话更新备注（最多 200 字）；回「清空」清除备注。"),
}


def _admin_req_edit_ask(bot, cid, platform, field, tmdb_id, season):
    tid, sea = int(tmdb_id), int(season or 0)
    rd = _req_row_by_key(tid, sea)
    if not rd:
        return _say(bot, cid, "⚠️ 该求片不存在或已被删除。", platform, _admin_req_list_panel()[1])
    if field not in _REQ_EDIT_PROMPTS:
        return _panel_send(bot, cid, platform, _admin_req_edit_panel(tid, sea))
    label, hint = _REQ_EDIT_PROMPTS[field]
    cur_map = {"title": _req_title_full(rd), "year": str(rd.get("year") or "未填写"),
               "type": _req_type_label(rd.get("media_type")), "note": str(rd.get("note") or "").strip() or "无"}
    _admin_ask(
        bot, cid, platform, "a_reqedit",
        f"✏️ <b>{label}</b>\n\n"
        f"当前：<b>{_e(cur_map.get(field) or '—')}</b>\n\n{hint}",
        field=field, tmdb_id=tid, season=sea,
    )


def _admin_req_edit_flow(bot, cid, platform, text, extra):
    field = str((extra or {}).get("field") or "")
    tid = int((extra or {}).get("tmdb_id") or 0)
    sea = int((extra or {}).get("season") or 0)
    raw = " ".join(str(text or "").split()).strip()
    conn = sqlite3.connect(DB_PATH, timeout=15)
    try:
        row = conn.execute(
            "SELECT title, year, media_type, note FROM media_requests WHERE tmdb_id=? AND season=?",
            (tid, sea),
        ).fetchone()
        if not row:
            return _say(bot, cid, "⚠️ 该求片不存在或已被删除。", platform, _admin_req_list_panel()[1])
        old_title, old_year, old_mt = str(row[0] or ""), str(row[1] or ""), str(row[2] or "movie")
        desc = ""
        if field == "title":
            if not raw:
                return _admin_ask(bot, cid, platform, "a_reqedit", "片名不能为空，请重新发送新的片名。",
                                  field=field, tmdb_id=tid, season=sea)
            if len(raw) > 60:
                return _admin_ask(bot, cid, platform, "a_reqedit", "片名最多 60 字，请缩短后重发。",
                                  field=field, tmdb_id=tid, season=sea)
            vres = check_request_policy(raw)
            if vres.get("blocked"):
                return _say(bot, cid, "✖️ 新片名命中求片内容限制，未保存。", platform,
                            _admin_req_edit_panel(tid, sea)[1])
            conn.execute("UPDATE media_requests SET title=?, updated_at=CURRENT_TIMESTAMP WHERE tmdb_id=? AND season=?",
                         (raw, tid, sea))
            try:
                conn.execute("UPDATE app_requests SET title=? WHERE tmdb_id=? AND season=?", (raw, tid, sea))
            except Exception:
                pass
            desc = f"片名：{old_title} → {raw}"
        elif field == "year":
            val = raw.replace("年", "").strip()
            if val in ("", "0", "清空", "-", "无"):
                year_val = ""
            elif val.isdigit() and len(val) == 4:
                year_val = val
            else:
                return _admin_ask(bot, cid, platform, "a_reqedit",
                                  "年份请回 4 位数字（例 <code>2024</code>），或回 <code>0</code> 清空。",
                                  field=field, tmdb_id=tid, season=sea)
            conn.execute("UPDATE media_requests SET year=?, updated_at=CURRENT_TIMESTAMP WHERE tmdb_id=? AND season=?",
                         (year_val, tid, sea))
            desc = f"年份：{old_year or '未填写'} → {year_val or '未填写'}"
        elif field == "type":
            mt = _REQ_LABEL_TO_MEDIA.get(raw) or _REQ_LABEL_TO_MEDIA.get(raw.lower())
            if not mt:
                return _admin_ask(bot, cid, platform, "a_reqedit",
                                  "类型只支持：<code>电影</code> / <code>剧集</code> / <code>动漫</code> / <code>纪录片</code>。",
                                  field=field, tmdb_id=tid, season=sea)
            conn.execute("UPDATE media_requests SET media_type=?, updated_at=CURRENT_TIMESTAMP WHERE tmdb_id=? AND season=?",
                         (mt, tid, sea))
            try:
                conn.execute("UPDATE app_requests SET type=? WHERE tmdb_id=? AND season=?",
                             (_req_type_label(mt), tid, sea))
            except Exception:
                pass
            desc = f"类型：{_req_type_label(old_mt)} → {_req_type_label(mt)}"
        elif field == "note":
            note_val = "" if raw in ("清空", "-") else raw[:200]
            try:
                conn.execute("UPDATE media_requests SET note=?, updated_at=CURRENT_TIMESTAMP WHERE tmdb_id=? AND season=?",
                             (note_val, tid, sea))
            except Exception:
                pass
            try:
                conn.execute("UPDATE app_requests SET note=? WHERE tmdb_id=? AND season=?", (note_val, tid, sea))
            except Exception:
                pass
            desc = f"备注已更新为：{note_val or '（空）'}"
        else:
            return _panel_send(bot, cid, platform, _admin_req_edit_panel(tid, sea))
        conn.commit()
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        logger.warning(f"[求片列表] 编辑失败 tmdb={tid} s={sea}: {e}")
        return _say(bot, cid, f"❌ 编辑失败：{_e(e)}", platform, _admin_req_edit_panel(tid, sea)[1])
    finally:
        try:
            conn.close()
        except Exception:
            pass
    try:
        from app.services import admin_ops
        admin_ops.audit("求片编辑", f"tmdb={tid} s={sea}", desc, source="bot")
    except Exception:
        pass
    dtext, dkb = _admin_req_detail_panel(tid, sea, notice=f"✅ 已保存修改：{_e(desc)}")
    _say(bot, cid, dtext, platform, dkb)


def _admin_req_delete_confirm_panel(tmdb_id, season) -> tuple:
    tid, sea = int(tmdb_id), int(season or 0)
    rd = _req_row_by_key(tid, sea)
    if not rd:
        return _admin_req_list_panel(0, notice="⚠️ 该求片不存在或已被删除")
    text = (
        "🗑 <b>确认删除求片</b>\n\n"
        f"《{_e(_req_title_full(rd))}》\n"
        f"当前状态：{_request_status_text(int(rd.get('status') or 0), rd.get('reject_reason') or '')}\n\n"
        "删除后工单与关联求片人记录会一并移除，<b>不可恢复</b>。"
    )
    kb = {"inline_keyboard": [
        [_btn("🗑 确认删除", f"p_a_rly:{tid}_{sea}")],
        [_btn("↩️ 取消", f"p_a_rld:{tid}_{sea}")],
    ]}
    return text, kb


def _admin_req_delete_do(bot, cid, platform, tmdb_id, season):
    tid, sea = int(tmdb_id), int(season or 0)
    rd = _req_row_by_key(tid, sea)
    if not rd:
        return _say(bot, cid, "⚠️ 该求片不存在或已被删除。", platform, _admin_req_list_panel()[1])
    name = _req_title_full(rd)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    try:
        for sql, args in (
            ("DELETE FROM media_requests WHERE tmdb_id=? AND season=?", (tid, sea)),
            ("DELETE FROM request_users WHERE tmdb_id=? AND season=?", (tid, sea)),
            ("DELETE FROM app_requests WHERE tmdb_id=? AND season=?", (tid, sea)),
            ("DELETE FROM request_admin_messages WHERE tmdb_id=? AND season=?", (tid, sea)),
            ("DELETE FROM request_notification_log WHERE tmdb_id=? AND season=?", (tid, sea)),
        ):
            try:
                conn.execute(sql, args)
            except Exception:
                pass
        conn.commit()
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        logger.warning(f"[求片列表] 删除失败 tmdb={tid} s={sea}: {e}")
        return _say(bot, cid, f"❌ 删除失败：{_e(e)}", platform, _admin_req_detail_panel(tid, sea)[1])
    finally:
        try:
            conn.close()
        except Exception:
            pass
    try:
        from app.services import admin_ops
        admin_ops.audit("求片删除", f"tmdb={tid} s={sea}", f"删除《{name}》", source="bot")
    except Exception:
        pass
    text, kb = _admin_req_list_panel(0, notice=f"🗑 已删除《{_e(name)}》")
    _say(bot, cid, text, platform, kb)


# -------- 白名单（永久账号） --------

def _admin_whitelist_panel() -> tuple:
    try:
        rows = query_db(
            "SELECT user_id, expire_date, remark FROM users_meta "
            "WHERE COALESCE(is_vip, 0) = 1 OR expire_date LIKE '2099%' OR expire_date LIKE '3000%' "
            "ORDER BY user_id LIMIT 20"
        ) or []
    except Exception:
        rows = []

    lines = ["👑 <b>白名单（永久账号）</b>", "━━━━━━━━━━━━━━"]
    if not rows:
        lines.append("还没有白名单账号。\n\n给某人开白名单：在用户详情里续期到 2099 年，或直接 `/vip 用户名 on`。")
    kb_rows = []
    for r in rows:
        uid = r["user_id"]
        u = _admin_find_user(uid)
        nm = (u or {}).get("Name") or str(uid)[:8]
        exp = str(r["expire_date"] or "")
        lines.append(f"• <b>{_e(str(nm))}</b>　<i>{_e(exp)}</i>")
        if len(kb_rows) < 6:
            kb_rows.append([(f"✖️ 取消 {str(nm)[:8]}", f"a_wl_del:{uid}")])
    kb_rows.append([("♻️ 返回管理菜单", "p_admin")])
    return "\n".join(lines), {"inline_keyboard": [[_btn(t, d) for t, d in r] for r in kb_rows]}


def _admin_wl_remove(bot, cid, platform, uid):
    from app.services import admin_ops
    u = _admin_find_user(uid)
    nm = (u or {}).get("Name") or str(uid)[:8]
    try:
        admin_ops.set_vip(uid, False)
        new_exp = (datetime.date.today() + datetime.timedelta(days=30)).strftime("%Y-%m-%d")
        admin_ops.set_expire(uid, new_exp)
        admin_ops.audit("取消白名单", str(nm), f"到期日重置为 {new_exp}", source="bot")
        msg = f"✖️ 已取消 <b>{_e(str(nm))}</b> 的白名单，到期日重置为 <b>{new_exp}</b>（30 天后）。"
    except Exception as e:
        msg = f"❌ 操作失败：{_e(e)}"
    _say(bot, cid, msg, platform, _admin_whitelist_panel()[1])


# -------- 设备概览 --------

def _admin_devices_panel() -> tuple:
    items = _emby_devices_items()

    cnt, latest = {}, {}
    for i in items:
        uid = i.get("LastUserId") or ""
        if not uid:
            continue
        cnt[uid] = cnt.get(uid, 0) + 1
        at = str(i.get("DateLastActivity") or "")
        if at > latest.get(uid, ""):
            latest[uid] = at

    top = sorted(cnt.items(), key=lambda x: -x[1])[:8]
    lines = [
        "💠 <b>设备概览</b>",
        "━━━━━━━━━━━━━━",
        f"全服设备 <b>{len(items)}</b> 台，涉及 <b>{len(cnt)}</b> 个账号。",
        "下面是设备数最多的账号（找共享/多端要多留意）：",
        "",
    ]
    kb_rows = []
    for uid, n in top:
        u = _admin_find_user(uid)
        nm = (u or {}).get("Name") or str(uid)[:8]
        at = latest.get(uid, "")[:19].replace("T", " ")
        lines.append(f"• <b>{_e(str(nm))}</b> — {n} 台　<i>{_e(at)}</i>")
        kb_rows.append([(f"📺 {str(nm)[:10]}", f"a_ud:dev:{uid}")])
    if not top:
        lines.append("没有设备记录。")
    kb_rows.append([("🔄 刷新", "p_a_dev"), ("♻️ 返回管理菜单", "p_admin")])
    return "\n".join(lines), {"inline_keyboard": [[_btn(t, d) for t, d in r] for r in kb_rows]}


# ---------------- 兑换流程 ----------------

def _flow_renew(bot, cid, platform, text):
    b = get_binding(cid)
    if not b:
        return _say(bot, cid, "🔒 请先绑定账号再续期。", platform, _start_kb(cid))
    _enter_src(b)
    uname = b["username"]
    uid = _shared_uid(b)   # 到期时间账号共享

    exp, _left, _expired = _expire_info(uid)
    if exp in ("未设置", "未设置（长期）") or any(k in str(exp) for k in ("2099", "3000", "永久")):
        return _say(bot, cid, "ℹ️ 你的账号是<b>长期有效</b>，不需要续期。", platform, _cancel_kb())

    plan, _cnt = _parse_plan(text)
    if not plan:
        return _ask(
            bot, cid, platform, "renew",
            "📅 <b>兑换续期</b>\n\n"
            "请回一句话，告诉我要续多久：\n"
            "<code>月</code> / <code>季</code> / <code>半年</code> / <code>年</code>\n\n"
            "例：<code>季</code> = 90 天",
        )
    days = _PLAN_DAYS[plan]
    cost = _price("renew", days, 1)
    bal = _points_balance(uid)
    if bal < cost:
        return _say(
            bot, cid,
            f"❌ <b>余额不足</b>\n\n续 {plan}（{days} 天）需要 <b>{cost}</b> 币，你只有 <b>{bal}</b> 币。\n"
            f"点主菜单「✅ 每日签到」每天领币。",
            platform, _cancel_kb(),
        )

    from app.services import admin_ops
    try:
        # 到期时间账号共享：续期两台同步顺延并解停
        r = admin_ops.renew_user(uid, days, which=None)
    except Exception as e:
        return _say(bot, cid, f"❌ 续期失败：{_e(e)}\n本次未扣币。", platform, _cancel_kb())

    new_bal = _add_points(uid, uname, -cost, f"兑换商店: 续期 {days} 天 (至 {r['expire']})")
    _say(
        bot, cid,
        f"🎉 <b>续期成功</b>\n\n"
        f"📅 时长：{plan}（{days} 天）\n"
        f"⏳ 新到期：<b>{_e(r['expire'])}</b>\n"
        f"💰 花费 {cost} 币，余额 <b>{new_bal}</b>",
        platform, _cancel_kb(),
    )
    _notify_admins(bot, f"🎁 <b>商店兑换</b>\n\n👤 {_e(uname)}\n📅 续期 {days} 天 → {_e(r['expire'])}\n💰 {cost} 币")


def _flow_invite(bot, cid, platform, text):
    b = get_binding(cid)
    if not b:
        return _say(bot, cid, "🔒 请先绑定账号再兑换注册码。", platform, _start_kb(cid))
    uid, uname = _shared_uid(b), b["username"]

    plan, count = _parse_plan(text)
    if not plan:
        return _ask(
            bot, cid, platform, "invite",
            "🎟 <b>兑换注册码</b>\n\n"
            "请回一句话：<b>时长</b> + <b>数量</b>（最多 5 个）\n\n"
            "<code>月 1</code> — 1 个 30 天的码\n"
            "<code>季 2</code> — 2 个 90 天的码\n"
            "<code>年</code> — 1 个 365 天的码",
        )
    days = _PLAN_DAYS[plan]
    cost = _price("invite", days, count)
    bal = _points_balance(uid)
    if bal < cost:
        return _say(
            bot, cid,
            f"❌ <b>余额不足</b>\n\n{plan} × {count} 个需要 <b>{cost}</b> 币，你只有 <b>{bal}</b> 币。\n"
            f"减少数量或先签到攒币。",
            platform, _cancel_kb(),
        )

    from app.services import admin_ops
    scope = _src_of(b)
    if scope not in ("1", "2", "both"):
        scope = "1"
    if scope in ("2", "both") and not _em2_on():
        scope = "1"
    try:
        codes = admin_ops.gen_invites(days, count, created_by=uname, emby_scope=scope)
    except Exception as e:
        return _say(bot, cid, f"❌ 发码失败：{_e(e)}\n本次未扣币，请联系管理员。", platform, _cancel_kb())
    if not codes:
        return _say(bot, cid, "❌ 发码失败（返回为空），本次未扣币。", platform, _cancel_kb())

    new_bal = _add_points(uid, uname, -cost, f"兑换商店: 注册码 {plan}×{count}")
    base = (cfg.get("panel_url") or "").rstrip("/")
    lines = [
        "🎉 <b>兑换成功</b>",
        "",
        f"📅 时长：{days} 天　数量：{count}",
        f"🌐 线路：<b>{_scope_label(scope)}</b>",
        f"💰 花费 {cost} 币，余额 <b>{new_bal}</b>",
        "",
        "<b>你的注册码</b>",
    ]
    for c in codes:
        lines.append(f"• <code>{_e(c)}</code>")
    if base:
        lines += ["", f"注册页：{base}/invite/{codes[0]}"]
    lines += ["", "给朋友发：<code>/register 注册码 用户名</code>（自动生成随机强密码）"]
    _say(bot, cid, "\n".join(lines), platform, _cancel_kb())
    _notify_admins(
        bot,
        f"🎁 <b>商店兑换</b>\n\n👤 {_e(uname)}\n🎟 注册码 {plan}×{count}（{days} 天）\n"
        f"🌐 {_scope_label(scope)}\n💰 {cost} 币\n码：{', '.join(codes)}",
    )


def _upgrade_scope_ok(scope, want) -> bool:
    """注册码范围能否用于开通指定那台：仅追新码只能开追新，通用码两台都能开。"""
    sc = str(scope or "1").strip().lower()
    return sc == "both" or sc == str(2 if int(want) == 2 else 1)


def _upgrade_invite_check(code, want):
    """校验升级用注册码，返回 (inv_dict, 错误文案)。"""
    inv = query_db("SELECT * FROM invitations WHERE code = ?", (code,), one=True)
    if not inv:
        return None, "邀请码无效"
    used = inv["used_count"] or 0
    maxu = inv["max_uses"] or 1
    if used >= maxu:
        return None, "该邀请码已被用完"
    scope = _invite_scope_of(inv)
    if not _upgrade_scope_ok(scope, want):
        lbl = SRC_LABEL.get(2 if int(want) == 2 else 1, "追新")
        return None, f"这张注册码是「{_scope_label(scope)}」范围，不能用于开通{lbl}线路"
    return dict(inv), ""


def _upgrade_ask_code(bot, cid, platform, want, page="home", err=""):
    """单台账号点未开通的另一台：先给注册入口（邀请码）。"""
    want = 2 if str(want) == "2" else 1
    b = get_binding(cid)
    if not b:
        return _require_bind(bot, cid, platform)
    cur_lbl = SRC_LABEL.get(2 if _src_of(b) == "2" else 1, "常规")
    want_lbl = SRC_LABEL.get(want, "追新")
    offer_lbl = "追新 / 通用" if want == 2 else "常规 / 通用"
    head = f"{_e(err)}\n\n" if err else ""
    text = (
        f"{head}🔒 <b>{want_lbl}线路尚未开通</b>\n\n"
        f"你当前只有<b>{cur_lbl}</b>账号（<b>{_e(b['username'])}</b>）。\n"
        f"开通<b>{want_lbl}</b>需要一枚<b>{offer_lbl}</b>注册码；开通后两台账号"
        f"<b>用户名与密码完全一致</b>，不用记两套密码。\n\n"
        f"请直接回复注册码（发 /cancel 可取消）："
    )
    return _ask(bot, cid, platform, "upgrade_code", text, want=str(want), page=page)


def _upgrade_ask_pw(bot, cid, platform, want, code, page="home", err=""):
    want = 2 if str(want) == "2" else 1
    b = get_binding(cid)
    if not b:
        return _require_bind(bot, cid, platform)
    cur_lbl = SRC_LABEL.get(2 if _src_of(b) == "2" else 1, "常规")
    want_lbl = SRC_LABEL.get(want, "追新")
    head = f"{_e(err)}\n\n" if err else ""
    text = (
        f"{head}🔑 <b>验证身份</b>\n\n"
        f"请输入你当前<b>{cur_lbl}</b>账号（<b>{_e(b['username'])}</b>）的登录密码：\n"
        f"用于确认是你本人；{want_lbl}账号的用户名和密码将与{cur_lbl}<b>完全一致</b>。\n\n"
        f"（发 /cancel 可取消）"
    )
    return _ask(bot, cid, platform, "upgrade_pw", text,
                want=str(want), code=code, page=page)


def _upgrade_create_on(cid, b, want, code, password):
    """在目标那台 Emby 建同名同密码账号，并把绑定/映射/注册码/有效期一次写齐。

    返回 (ok, 新账号 Id 或 错误文案)；写库失败会回滚刚创建的目标账号。
    """
    from app.core import emby_multi as _em
    uname = str(_bget(b, "username", "") or "").strip()
    old_uid = str(_bget(b, "user_id", "") or "").strip()
    src = _src_of(b)
    want = 2 if int(want) == 2 else 1
    if not uname:
        return False, "绑定信息缺少用户名"
    if src == "both" or (src == "1" and want == 1) or (src == "2" and want == 2):
        return False, "该线路已经开通"
    if hasattr(_em, "NAME_LOCK"):
        lock = _em.NAME_LOCK
    else:
        import threading as _th
        lock = _th.Lock()
    with lock:
        # 锁内再核一遍注册码，避免并发重复使用
        inv_row = query_db("SELECT * FROM invitations WHERE code = ?", (code,), one=True)
        if not inv_row:
            return False, "邀请码无效"
        if (inv_row["used_count"] or 0) >= (inv_row["max_uses"] or 1):
            return False, "该邀请码已被用完"
        if not _upgrade_scope_ok(_invite_scope_of(inv_row), want):
            return False, "注册码范围不匹配"
        users = _em._fetch_users(want)
        if users is None:
            return False, f"无法连接{SRC_LABEL.get(want, '')} Emby，请稍后再试"
        for u in users:
            nm = (u.get("Name") if isinstance(u, dict) else None) or ""
            try:
                same = _em._norm(nm) == _em._norm(uname)
            except Exception:
                same = str(nm).strip().lower() == uname.lower()
            if same:
                return False, ("该用户名在目标 Emby 已存在，如是你本人请用 "
                               "<code>/bind 用户名 密码</code> 重新绑定")
        try:
            ok, rid, _st = _em._create_user_on(
                want, uname, password=password,
                policy={"EnableMediaPlayback": True}, timeout=15,
            )
        except Exception as e:
            return False, str(e)[:80]
        if not ok:
            if str(rid) == "exists":
                return False, "该用户名在目标 Emby 已存在"
            return False, str(rid)[:80]
        rid = str(rid)
        try:
            try:
                days = int(inv_row["days"] or 30)
            except (TypeError, ValueError, KeyError, IndexError):
                days = 30
            e1_old = str(_bind_uid(b, 1) or "").strip()
            e2_old = str(_bind_uid(b, 2) or "").strip()
            if want == 2:
                e1, e2 = (e1_old or old_uid), rid
            else:
                e1, e2 = rid, (e2_old or old_uid)
            _em._save_link(uname, emby1_id=e1, emby2_id=e2,
                           primary_id=old_uid or e1 or e2, q=query_db)
            _canon_up = _shared_key(old_uid) or old_uid or e1 or e2
            conn = sqlite3.connect(DB_PATH, timeout=15)
            conn.execute(
                "UPDATE invitations SET used_count = COALESCE(used_count,0) + 1, "
                "used_by = ?, used_at = ?, status = 1 WHERE code = ?",
                (rid, _now(), code),
            )
            # 新开通的那台建独立个人行：共享字段（币/额度/到期/成长/VIP/备注）从 canonical 复制一致；
            # 创建时间与并发上限等独立字段不复制。
            try:
                conn.execute(
                    "INSERT OR IGNORE INTO users_meta "
                    "(user_id, points, req_quota, expire_date, growth, sign_streak, "
                    "last_checkin_date, is_vip, remark, created_at) "
                    "SELECT ?, COALESCE(points,0), COALESCE(req_quota,-1), expire_date, "
                    "COALESCE(growth,0), COALESCE(sign_streak,0), COALESCE(last_checkin_date,''), "
                    "COALESCE(is_vip,0), COALESCE(remark,''), ? FROM users_meta WHERE user_id = ?",
                    (rid, _now(), _canon_up),
                )
            except Exception:
                pass
            conn.execute(
                f"UPDATE {BIND_TABLE} SET emby_src = 'both', emby1_id = ?, emby2_id = ?, "
                f"active_src = ? WHERE chat_id = ?",
                (e1 or None, e2 or None, str(want), str(cid)),
            )
            # 有效期：注册码给的时长比原账号更长就顺延，原账号长期有效则保持不变
            try:
                if days > 0:
                    exp_new = (datetime.date.today()
                               + datetime.timedelta(days=days)).strftime("%Y-%m-%d")
                    row = _user_row(old_uid)
                    cur_exp = ""
                    if row:
                        try:
                            cur_exp = str(row["expire_date"] or "")[:10]
                        except Exception:
                            cur_exp = ""
                    if cur_exp and exp_new > cur_exp:
                        # 到期时间账号共享：两台行一起顺延
                        _upd_ids = []
                        for _ru in (_canon_up, old_uid, e1, e2, rid):
                            _ru = str(_ru or "").strip()
                            if _ru and _ru not in _upd_ids:
                                _upd_ids.append(_ru)
                        for _ru in _upd_ids:
                            conn.execute("UPDATE users_meta SET expire_date = ? WHERE user_id = ?",
                                         (exp_new, _ru))
            except Exception:
                pass
            conn.commit()
            conn.close()
            try:
                from app.services import admin_ops
                admin_ops.audit("upgrade_emby_account", uname,
                                f"chat_id={cid} which={want} invite={code}", source="bot")
            except Exception:
                pass
        except Exception as e:
            try:
                _em._delete_user_on(want, rid)
            except Exception:
                pass
            logger.warning(f"[升级线路] 写库失败，已回滚目标账号: {e}")
            return False, "开通失败，请稍后重试"
    return True, rid


def _upgrade_code_flow(bot, cid, platform, text, extra):
    """升级第一步：收到注册码 → 校验后要求输入当前账号密码。"""
    b = get_binding(cid)
    if not b:
        return _require_bind(bot, cid, platform)
    want = 2 if str(extra.get("want")) == "2" else 1
    page = extra.get("page") or "home"
    src = _src_of(b)
    if src == "both" or (src == "1" and want == 1) or (src == "2" and want == 2):
        return _say(bot, cid, "ℹ️ 该线路已经开通，无需重复注册。", platform, _start_kb(cid))
    parts = (text or "").strip().split()
    code = parts[0].strip() if parts else ""
    if not code:
        return _upgrade_ask_code(bot, cid, platform, want, page, err="❌ 请回复注册码")
    _inv, err = _upgrade_invite_check(code, want)
    if err:
        return _upgrade_ask_code(bot, cid, platform, want, page, err=f"❌ {err}")
    return _upgrade_ask_pw(bot, cid, platform, want, code, page)


def _upgrade_pw_flow(bot, cid, platform, text, extra):
    """升级第二步：验证当前账号密码（须与已有账号一致），通过后在目标那台建号。"""
    b = get_binding(cid)
    if not b:
        return _require_bind(bot, cid, platform)
    want = 2 if str(extra.get("want")) == "2" else 1
    code = str(extra.get("code") or "")
    page = extra.get("page") or "home"
    password = (text or "").strip()
    src = _src_of(b)
    if src == "both" or (src == "1" and want == 1) or (src == "2" and want == 2):
        return _say(bot, cid, "ℹ️ 该线路已经开通，无需重复注册。", platform, _start_kb(cid))
    if not password:
        return _upgrade_ask_pw(bot, cid, platform, want, code, page, err="❌ 密码不能为空")
    cur_w = 2 if src == "2" else 1
    uname = b["username"]
    user = _emby_auth(uname, password, which=cur_w)
    if not user or (user.get("Id") or "") != _bind_uid(b, cur_w):
        return _upgrade_ask_pw(bot, cid, platform, want, code, page,
                               err="❌ 密码不正确，请重新输入")
    _inv, err = _upgrade_invite_check(code, want)
    if err:
        return _upgrade_ask_code(bot, cid, platform, want, page, err=f"❌ {err}")
    ok, res = _upgrade_create_on(cid, b, want, code, password)
    if not ok:
        return _say(bot, cid, f"❌ 开通失败：{_e(res)}", platform, _cancel_kb())
    want_lbl = SRC_LABEL.get(want, "追新")
    cur_lbl = SRC_LABEL.get(cur_w, "常规")
    msg = (
        f"🎉 <b>{want_lbl}线路开通成功</b>\n\n"
        f"👤 账号：<b>{_e(uname)}</b>\n"
        f"🔑 密码：与{cur_lbl}账号保持一致（两台 Emby 已统一）\n"
        f"🌐 线路：<b>常规 + 追新</b>（当前已切换到 <b>{want_lbl}</b>）\n\n"
        f"现在可以查看{want_lbl}的服务器状态、媒体库统计等内容了。"
    )
    if page == "me":
        _txt, kb = _member_panel(cid)
        return _say(bot, cid, msg, platform, kb)
    return _say(bot, cid, msg, platform, _start_kb(cid))


def _flow_passwd(bot, cid, platform, text):
    parts = (text or "").split()
    if len(parts) < 2:
        return _ask(
            bot, cid, platform, "passwd",
            "🔑 <b>修改密码</b>\n\n"
            "请回一句话：<code>旧密码 新密码</code>\n"
            "例：<code>old12345 new2026</code>\n\n"
            "旧密码忘了？发「取消」后改用 <code>/resetpw 安全码 新密码</code>。",
        )
    cmd_passwd(bot, cid, parts, platform)


def _flow_create(bot, cid, platform, text):
    """未注册用户直接建号（自由注册开着，或定时注册进行中）。"""
    if get_binding(cid):
        return _say(bot, cid, "ℹ️ 你已经绑定账号了，一个 Telegram 号只能绑一个。", platform, _start_kb(cid))

    if not _reg_allowed():
        return _say(
            bot, cid,
            f"🔒 <b>注册入口未开放</b>\n\n{REGISTER_CLOSED_MSG}\n\n"
            "已有有效邀请码可直接发：\n<code>/register 邀请码 用户名</code>（自动生成随机强密码）\n"
            "没有邀请码请向管理员索取。",
            platform, _start_kb(cid),
        )

    limit_txt, seats = _reg_quota()
    # 「不限」= 管理员明确放开人数（定时注册传 0 / reg_limit=0），此时不看邀请码剩余席位
    if limit_txt != "不限" and seats <= 0:
        when = f"剩 {_fmt_left(_timing_left())}" if _timing_on() else "名额已满"
        return _say(
            bot, cid,
            f"🔒 <b>{REGISTER_QUOTA_FULL_MSG}</b>（{when}）\n\n"
            "等管理员再开放，或找他要一枚邀请码：\n<code>/register 邀请码 用户名</code>",
            platform, _start_kb(cid),
        )
    seat_txt = "不限" if limit_txt == "不限" else seats

    parts = (text or "").split()
    if len(parts) < 1:
        return _ask(
            bot, cid, platform, "create",
            f"👑 <b>创建账户</b>\n\n"
            f"当前还剩 <b>{seat_txt}</b> 个名额。\n\n"
            f"请回一句话：<code>用户名</code>\n"
            f"例：<code>zhangsan</code>\n\n"
            "无需自己设密码：bot 会为新账号<b>随机生成一个强密码</b>并发给你。",
        )

    username = parts[0]
    password = _gen_strong_password(username)
    days = int(cfg.get("open_days") or 30)
    _open_scope = str(cfg.get("open_reg_emby_scope", "both") or "both").strip().lower()
    ok, res = _create_emby_user(username, password, days, scope=_open_scope)
    if not ok:
        return _ask(
            bot, cid, platform, "create",
            f"❌ 创建失败：{_e(res)}\n\n换个用户名再发一次：<code>用户名</code>",
        )

    head = (
        f"🎉 <b>开通成功，账号已创建</b>\n\n"
        f"👤 账号：<b>{_e(username)}</b>\n"
        f"🔑 密码：<code>{_e(password)}</code>\n"
        f"（已随机生成强密码，请妥善保存）\n"
        f"📅 有效期：<b>{days}</b> 天\n"
        f"线路：<b>{_scope_label(_open_scope)}</b>\n"
        "最后一步：设置安全码后自动绑定本 Telegram 号。"
    )
    _open_scope_s = str(_open_scope or "1").strip().lower()
    _open_which = "2" if _open_scope_s == "2" else "1"
    if not _has_safecode(res):
        return _ask_bind_safecode(
            bot, cid, platform,
            {
                "mode": "create",
                "uid": res,
                "username": username,
                "which": _open_which,
                "scope": _open_scope,
                "password": password,
                "days": days,
            },
            head=head,
        )
    _save_binding_src(cid, res, username, _open_scope)
    if _post_bind_gate(bot, cid, platform, res, username):
        return
    _say(
        bot, cid,
        head + "\n\n🔐 安全码：<b>已设置</b>\n已自动绑定本 Telegram 号。\n\n现在可以在 Emby 客户端登录了。",
        platform, _start_kb(cid),
    )
    _notify_admins(bot, f"🆕 <b>自助建号</b>\n\n👤 {_e(username)}\n📅 {days} 天\nTG：<code>{_e(str(cid))}</code>")


def _flow_unban(bot, cid, platform):
    """兑换解封：仅针对被停用的账号。"""
    b = get_binding(cid)
    if not b:
        return _say(bot, cid, "🔒 请先绑定账号。", platform, _start_kb(cid))
    _enter_src(b)
    uname = b["username"]
    uid = _shared_uid(b)   # 到期 / 余额账号共享
    ew = _bind_which(b)
    euid = _bind_uid(b, ew)

    from app.services import admin_ops
    users = admin_ops.list_emby_users(which=ew)
    me = next((u for u in users if str(u.get("Id")) == str(euid)), None)
    if not me:
        return _say(bot, cid, "❌ 在 Emby 里没找到你的账号，请联系管理员。", platform, _cancel_kb())
    disabled = bool((me.get("Policy") or {}).get("IsDisabled"))

    _, _, expired = _expire_info(uid)
    if not disabled:
        tip = "你的账号当前<b>状态正常</b>，不需要解封。"
        if expired:
            tip += "\n\n不过到期日已经过了，用「📅 兑换续期」才能恢复观看。"
        return _say(bot, cid, f"ℹ️ {tip}", platform, _cancel_kb())
    if expired:
        return _say(
            bot, cid,
            "ℹ️ 你的账号是<b>到期被停用</b>的，解封没用，续期会自动恢复。\n\n"
            "请用「📅 兑换续期」，别白花这笔币。",
            platform, _cancel_kb(),
        )

    cost = _price("unban", 30, 1)
    bal = _points_balance(uid)
    if bal < cost:
        return _say(
            bot, cid,
            f"❌ <b>余额不足</b>\n\n解封需要 <b>{cost}</b> 币，你只有 <b>{bal}</b> 币。",
            platform, _cancel_kb(),
        )
    try:
        # 只解当前来源那台账号（两台数据完全分开）
        admin_ops.set_disabled_by_id(euid, False, which=ew, username=uname)
    except Exception as e:
        return _say(bot, cid, f"❌ 解封失败：{_e(e)}\n本次未扣币。", platform, _cancel_kb())

    new_bal = _add_points(uid, uname, -cost, "兑换商店: 解封账号")
    _say(
        bot, cid,
        f"🎉 <b>解封成功</b>\n\n账号 <b>{_e(uname)}</b> 已恢复使用。\n"
        f"💰 花费 {cost} 币，余额 <b>{new_bal}</b>",
        platform, _cancel_kb(),
    )
    _notify_admins(bot, f"🎁 <b>商店兑换</b>\n\n👤 {_e(uname)}\n🔥 自助解封\n💰 {cost} 币")


def _flow_whitelist(bot, cid, platform):
    """兑换白名单：按长期账号处理（expire_date=2099-12-31 + is_vip）。"""
    b = get_binding(cid)
    if not b:
        return _say(bot, cid, "🔒 请先绑定账号。", platform, _start_kb(cid))
    _enter_src(b)
    uname = b["username"]
    uid = _shared_uid(b)   # 到期 / VIP 账号共享

    exp, _left, _expired = _expire_info(uid)
    if exp in ("未设置", "未设置（长期）") or "2099" in str(exp):
        return _say(bot, cid, "ℹ️ 你已经是长期账号了，不需要再兑换白名单。", platform, _cancel_kb())

    cost = _price("whitelist", 30, 1)
    bal = _points_balance(uid)
    if bal < cost:
        return _say(
            bot, cid,
            f"❌ <b>余额不足</b>\n\n白名单需要 <b>{cost}</b> 币，你只有 <b>{bal}</b> 币。",
            platform, _cancel_kb(),
        )

    from app.services import admin_ops
    try:
        # 白名单到期 / VIP 账号共享（两台一致）；停用态按当前来源那台解停
        admin_ops._upsert_meta(uid, expire_date="2099-12-31", is_vip=1)
        _w_t = _bind_which(b)
        admin_ops.set_disabled_by_id(_bind_uid(b, _w_t), False, which=_w_t, username=uname)
        admin_ops.audit("set_expire", uname, "2099-12-31（兑换白名单）", source="bot")
    except Exception as e:
        return _say(bot, cid, f"❌ 兑换失败：{_e(e)}\n本次未扣币。", platform, _cancel_kb())

    new_bal = _add_points(uid, uname, -cost, "兑换商店: 白名单（长期）")
    _say(
        bot, cid,
        f"🎉 <b>白名单已开通</b>\n\n账号 <b>{_e(uname)}</b> 现在是<b>长期有效</b>，不再到期。\n"
        f"💰 花费 {cost} 币，余额 <b>{new_bal}</b>",
        platform, _cancel_kb(),
    )
    _notify_admins(bot, f"🎁 <b>商店兑换</b>\n\n👤 {_e(uname)}\n♾️ 白名单（长期）\n💰 {cost} 币")


def _flow_codes(bot, cid, platform):
    """查询我用茉莉币换过的注册码。"""
    b = get_binding(cid)
    if not b:
        return _say(bot, cid, "🔒 请先绑定账号。", platform, _start_kb(cid))
    uname = b["username"]
    ensure_invite_schema()
    rows = query_db(
        "SELECT code, days, used_count, max_uses, created_at, emby_scope FROM invitations "
        "WHERE created_by = ? ORDER BY created_at DESC LIMIT 10",
        (uname,),
    ) or []
    if not rows:
        return _say(
            bot, cid,
            "🔍 <b>我的注册码</b>\n\n你还没有兑换过注册码。\n\n"
            "在「🛒 兑换商店 → 🎟 兑换注册码」里用茉莉币换。",
            platform, _cancel_kb(),
        )
    lines = ["🔍 <b>我的注册码</b>（最近 10 条）", "━━━━━━━━━━━━━━"]
    for r in rows:
        used = int(r["used_count"] or 0)
        mx = int(r["max_uses"] or 1)
        left = max(0, mx - used)
        flag = "✅ 可用" if left > 0 else "⌛ 已用完"
        lines.append(
            f"• <code>{_e(r['code'])}</code>  {r['days'] or 30}天  "
            f"{used}/{mx}  {flag}　[{_scope_label(_invite_scope_of(r))}]"
        )
    lines += ["", "分享给朋友：<code>/register 注册码 用户名</code>（自动生成随机强密码）"]
    _say(bot, cid, "\n".join(lines), platform, _cancel_kb())


# ---------------- 待输入消息接管 ----------------

def handle_pending(text, cid, platform, bot) -> bool:
    """返回 True 表示这条消息已被面板流程消费。

    由 bot_service._handle_message 在命令分发之前调用。
    """
    st = _pending_get(cid)
    if not st:
        return False
    if not _require_join(bot, cid, platform):
        _pending_clear(cid)
        return True
    try:
        _enter_src(cid=cid)
    except Exception:
        pass
    raw = (text or "").strip()
    if raw.startswith("/"):
        # 命令永远优先，顺手把半截流程作废，避免下一条普通聊天被误吃。
        # /cancel 例外：留给 cmd_cancel 自己清，这样它能如实回一句「已取消」。
        head = raw[1:].split()[0].split("@")[0].lower() if len(raw) > 1 else ""
        if head != "cancel":
            _pending_clear(cid)
        return False

    _pending_clear(cid)
    action = st.get("action")
    # 单页交互：用户回复后先收掉上一张追问页，再发结果页
    _page_mid = (st.get("extra") or {}).get("page_mid")
    if _page_mid:
        _consume_msg(cid, int(_page_mid))
    # 未绑定只允许「创建账户」「绑定时设安全码」这两条注册/绑定流程；
    # 其它功能流程（求片、工单、改密、续期等）一律拦下。
    if action not in ("create", "bind_safe", "gift_reg") and not str(action or "").startswith("a_"):
        try:
            _bound = bool(get_binding(cid))
        except Exception:
            _bound = False
        if not _bound:
            _require_bind(bot, cid, platform)
            return True
    try:
        if action == "renew":
            _flow_renew(bot, cid, platform, text)
        elif action == "invite":
            _flow_invite(bot, cid, platform, text)
        elif action == "passwd":
            _flow_passwd(bot, cid, platform, text)
        elif action == "create":
            _flow_create(bot, cid, platform, text)
        elif action == "gift_reg":
            _flow_gift_reg(bot, cid, platform, text, st.get("extra") or {})
        elif action == "upgrade_code":
            _upgrade_code_flow(bot, cid, platform, text, st.get("extra") or {})
        elif action == "upgrade_pw":
            _upgrade_pw_flow(bot, cid, platform, text, st.get("extra") or {})
        elif action == "rebind":
            _flow_rebind(bot, cid, platform, text)
        elif action == "bind_safe":
            _flow_bind_safecode(bot, cid, platform, text, st.get("extra") or {})
        elif action == "request":
            _flow_request(bot, cid, platform, text)
        elif action == "ticket":
            _flow_ticket(bot, cid, platform, text)
        elif action == "req_season":
            _flow_req_season(bot, cid, platform, text, st.get("extra") or {})
        elif action.startswith("a_"):
            if not _can_manage(cid):
                return False
            if action == "a_card_count":
                from app.services import bot_admin as _ba
                _ba.card_count_input(bot, cid, platform, text, st.get("extra") or {})
                return True
            if action == "a_ticket_reply":
                from app.services import tickets_bot as _tb
                _tb.reply_flow(bot, cid, platform, text, st.get("extra") or {})
                return True
            if action == "a_gen":
                _admin_gen_flow(bot, cid, platform, text)
            elif action == "a_days":
                _admin_days_flow(bot, cid, platform, text)
            elif action == "a_limit":
                _admin_limit_flow(bot, cid, platform, text)
            elif action == "a_timing":
                _admin_timing_flow(bot, cid, platform, text)
            elif action == "a_price":
                _admin_price_flow(bot, cid, platform, text, (st.get("extra") or {}).get("kind"))
            elif action == "a_reqedit":
                _admin_req_edit_flow(bot, cid, platform, text, st.get("extra") or {})
            elif action == "a_reqx":
                _admin_req_reject_custom_flow(bot, cid, platform, text, st.get("extra") or {})
            else:
                return False
        else:
            return False
    except Exception as e:
        logger.error(f"[面板] {action} 处理异常: {e}\n{traceback.format_exc()}")
        _say(bot, cid, f"❌ 处理失败：{_e(e)}", platform, _cancel_kb())
    return True


def cmd_cancel(bot, cid, args, platform="tg"):
    """打断任何进行中的按钮流程。"""
    if _pending_get(cid):
        _pending_clear(cid)
        return _say(bot, cid, "❎ 已取消当前操作。", platform, _start_kb(cid))
    _say(bot, cid, "当前没有进行中的操作。", platform, _start_kb(cid))


def _flow_toggle_view(bot, cid, platform):
    """显示/隐藏账号：先展示当前状态 + 确认按钮。"""
    b = get_binding(cid)
    if not b:
        return _say(bot, cid, "🔒 请先绑定账号。", platform, _start_kb(cid))
    _enter_src(b)
    ew = _bind_which(b)
    euid = _bind_uid(b, ew)
    from app.services import admin_ops
    users = admin_ops.list_emby_users(which=ew)
    me = next((u for u in users if str(u.get("Id")) == str(euid)), None)
    if not me:
        return _say(bot, cid, "❌ 在 Emby 里没找到你的账号。", platform, _cancel_kb())
    disabled = bool((me.get("Policy") or {}).get("IsDisabled"))
    if disabled:
        text = (
            "🎬 <b>账号当前：已隐藏</b>\n\n"
            "隐藏状态下无法登录观看。点下面按钮恢复。"
        )
        rows = [[("✅ 恢复显示", "p_toggle:on")], [("♻️ 返回主菜单", "p_home")]]
    else:
        text = (
            "🎬 <b>账号当前：正常显示</b>\n\n"
            "隐藏后你自己也登不上，需要管理员或点按钮才能恢复。\n"
            "确认要隐藏吗？"
        )
        rows = [[("✖️ 确认隐藏", "p_toggle:off")], [("♻️ 返回主菜单", "p_home")]]
    return _say(bot, cid, text, platform, {"inline_keyboard": [[_btn(t, d) for t, d in r] for r in rows]})


def _flow_toggle_do(bot, cid, platform, on: bool):
    b = get_binding(cid)
    if not b:
        return _say(bot, cid, "🔒 请先绑定账号。", platform, _start_kb(cid))
    _enter_src(b)
    from app.services import admin_ops
    try:
        # 显示/隐藏只作用于当前选中的那台线路
        admin_ops.set_disabled_by_id(_bind_uid(b), not on, which=_bind_which(b), username=b["username"])
    except Exception as e:
        return _say(bot, cid, f"❌ 操作失败：{_e(e)}", platform, _cancel_kb())
    _say(
        bot, cid,
        ("✅ 账号已恢复显示，可以登录了。" if on else "✖️ 账号已隐藏，需要时再点恢复。"),
        platform, _start_kb(cid),
    )


# ==============================================================
# 分发
# ==============================================================
_HANDLERS = {
    # 只留面板按钮做不到的：进出面板、搜片、绑定/注册、密码自救、取消
    "start": cmd_start,
    "help": cmd_help,
    "bind": cmd_bind,
    "unbind": cmd_unbind,
    "reqrules": cmd_reqrules,
    "register": cmd_register,
    "resetpw": cmd_resetpw,
    "resetpwd": cmd_resetpw,
    "safecode": cmd_safecode,
    "sc": cmd_safecode,
    "cancel": cmd_cancel,
    "whoami": cmd_whoami,
    # 管理端也用 /invite，这里不重复注册，避免冲突
}

# 这些指令正式下线：功能全在 /start 面板按钮里，不再作为命令执行。
# 老用户顺手打出来时回一句指路，免得以为 bot 挂了。
_GONE_CMDS = {
    "checkin", "coins", "balance", "store", "shop", "rank", "hot", "latest",
    "requests", "request", "req", "status", "count", "me", "myinfo", "quota",
    "mydevices", "device", "dev", "passwd", "pass",
}

# 未绑定账号只允许注册/绑定/找回密码/帮助这类入口指令；
# 其余所有功能指令（含查询、搜片、求片、签到、状态、工单等）一律要求先绑定。
UNBOUND_ALLOWED_CMDS = {"start", "help", "bind", "register", "resetpw", "resetpwd", "cancel"}

# 兼容旧常量名：现在等价于「未绑定也能用的入口」
PUBLIC_CMDS = set(UNBOUND_ALLOWED_CMDS)

# 未绑定账号在面板按钮里也只允许注册/绑定/返回入口；其它按钮一律拦下
UNBOUND_ALLOWED_PANEL = {"home", "help", "reg_code", "bind_help", "create", "cancel", "noop", "forgot"}
UNBOUND_ALLOWED_U_ACTIONS = {"reg_code", "create", "bind_help", "help", "fj_check", "gate_check", "gate_sec", "gift"}


def handle_command(text: str, cid, platform: str, bot) -> bool:
    """返回 True 表示已被用户命令消费。

    注意：调用方应保证「管理员命令优先」，即先走 bot_admin.handle_command。
    """
    raw = (text or "").strip()
    if not raw.startswith("/"):
        return False

    parts = raw.split()
    cmd = parts[0][1:].split("@")[0].lower()
    args = parts[1:]

    if cmd in _GONE_CMDS:
        # 用户明确要求：下线指令不再回任何提示，直接静默吞掉（功能都在 /start 面板里）
        return True

    handler = _HANDLERS.get(cmd)
    if not handler:
        return False

    # 双门禁（成员资格 + 安全码）：未通过的命令一律拦下，只回对应引导卡片；
    # /bind /safecode /resetpw 等满足门禁所需的凭据指令放行
    if not _require_join(bot, cid, platform, cmd=cmd):
        return True

    # 未绑定：除注册/绑定/找回密码/帮助外，所有功能指令都拒绝
    if cmd not in UNBOUND_ALLOWED_CMDS:
        try:
            _bound = bool(get_binding(cid))
        except Exception:
            _bound = False
        if not _bound:
            _require_bind(bot, cid, platform)
            return True

    # start 每次都允许，保证任何时候都能回到主菜单
    try:
        _enter_src(cid=cid)
    except Exception:
        pass
    try:
        handler(bot, cid, args, platform)
    except Exception as e:
        logger.error(f"[用户命令] /{cmd} 异常: {e}\n{traceback.format_exc()}")
        _say(bot, cid, f"❌ 执行出错：{_e(e)}", platform)
    return True


def _admin_cb(sub: str, cid, bot, platform="tg"):
    """管理面板按钮（p_a_ 前缀，已过管理员校验）。"""
    if sub == "open":
        _pending_clear(cid)
        _panel_send(bot, cid, platform, _admin_open_panel())
    elif sub == "open_toggle":
        _admin_toggle_open(bot, cid, platform)
    elif sub == "timing":
        if _timing_on():
            info = _stop_timing(bot, "管理员提前结束", notify=False)
            from app.services import admin_ops
            admin_ops.audit("结束定时注册", f"新增 {info.get('new', 0)}", f"by {cid}")
            _say(bot, cid, _timing_report_text(info), platform, _admin_open_panel()[1])
        else:
            _admin_ask(
                bot, cid, platform, "a_timing",
                "🦄 <b>定时注册</b>\n\n"
                "回两个数字：<b>时长（分钟）</b> + <b>总人数</b>\n"
                "例：<code>30 50</code> = 开 30 分钟，总数最多 50 人\n"
                "<code>60 0</code> = 开 60 分钟，不限人数\n\n"
                "到点或名额满自动关闭并播报；开着时再点按钮可提前结束。",
            )
    elif sub == "days":
        days = int(cfg.get("open_days") or 30)
        _admin_ask(
            bot, cid, platform, "a_days",
            "🤖 <b>注册账号天数</b>\n\n"
            f"当前：<b>{days}</b> 天\n\n"
            "自助建号默认给多少天？回一个数字，例 <code>30</code>。",
        )
    elif sub == "limit":
        limit = int(cfg.get("reg_limit") or 0)
        _admin_ask(
            bot, cid, platform, "a_limit",
            "⭕ <b>注册限制</b>\n\n"
            f"当前：<b>{'不限' if limit <= 0 else limit}</b>\n\n"
            "回一个数字设为总数上限，<code>0</code> 表示不限。\n"
            "到顶后「创建账户」自动关闭。",
        )
    elif sub == "gen":
        _admin_ask(
            bot, cid, platform, "a_gen",
            "🎟 <b>生成注册码</b>\n\n"
            "回一句话：<b>时长</b> + <b>数量</b> [+ <b>范围</b>]\n"
            "例：<code>月 5</code> = 5 个 30 天的常规码\n"
            "<code>季 2 追新</code> = 2 个 90 天的仅追新码\n"
            "<code>月 5 通用</code> = 5 个通用码（常规 + 追新同名建号）\n\n"
            "时长支持 <code>月 / 季 / 半年 / 年</code>，也可直接写天数；\n"
            "范围支持 <code>常规 / 追新 / 通用</code>（不写默认仅常规）。",
        )
    elif sub == "codes":
        _pending_clear(cid)
        text, _kb = _admin_codes_panel()
        kb = {"inline_keyboard": [
            [_btn("🧹 清空没用过的码", "p_a_codes_clear")],
            [_btn("🎟 再生成一批", "p_a_gen"), _btn("♻️ 返回管理菜单", "p_admin")],
        ]}
        _say(bot, cid, text, platform, kb)
    elif sub == "noop":
        # 列表页的页码指示（1/68）也做成了按钮，点它本来就不该有反应，
        # 但不能掉进下面的「未知动作」分支去弹「按钮已失效」。
        pass
    elif sub == "codes_clear":
        _admin_codes_clear(bot, cid, platform)
    elif sub.startswith("users:"):
        _pending_clear(cid)
        _panel_send(bot, cid, platform, _admin_users_panel(sub.split(":", 1)[1]))
    elif sub.startswith("u:"):
        _pending_clear(cid)
        _panel_send(bot, cid, platform, _admin_user_panel(sub.split(":", 1)[1]))
    elif sub.startswith("ud:"):
        _, op, uid = (sub.split(":", 2) + ["", ""])[:3]
        _admin_user_do(bot, cid, platform, op, uid)
    elif sub.startswith("udel:"):
        _panel_send(bot, cid, platform, _admin_user_del_confirm(sub.split(":", 1)[1]))
    elif sub.startswith("udely:"):
        _admin_user_del_do(bot, cid, platform, sub.split(":", 1)[1])
    elif sub == "price":
        _pending_clear(cid)
        _panel_send(bot, cid, platform, _admin_price_panel())
    elif sub.startswith("price:"):
        kind = sub.split(":", 1)[1]
        names = {"renew": "续期（币/30 天）", "invite": "注册码（币/30 天/个）",
                 "unban": "解封（币/次）", "whitelist": "白名单（币/次）"}
        _admin_ask(
            bot, cid, platform, "a_price",
            f"🏬 <b>改价：{names.get(kind, kind)}</b>\n\n"
            f"当前：<b>{_unit_price(kind)}</b> 币\n\n"
            "回一个数字就行，例 <code>300</code>，立刻生效。",
            kind=kind,
        )
    elif sub == "audit":
        _pending_clear(cid)
        _panel_send(bot, cid, platform, _admin_audit_panel())
    elif sub == "now":
        _panel_send(bot, cid, platform, _admin_now_panel())
    elif sub == "wl":
        _pending_clear(cid)
        _panel_send(bot, cid, platform, _admin_whitelist_panel())
    elif sub.startswith("wl_del:"):
        _admin_wl_remove(bot, cid, platform, sub.split(":", 1)[1])
    elif sub == "dev":
        _panel_send(bot, cid, platform, _admin_devices_panel())
    elif sub == "rebind":
        _pending_clear(cid)
        ensure_rebind_schema()
        rows = query_db(
            f"SELECT * FROM {REBIND_TABLE} WHERE status = 'pending' ORDER BY id DESC LIMIT 10"
        ) or []
        if not rows:
            _say(bot, cid, "✅ 当前没有待审批的换绑申请。", platform, _admin_panel(cid)[1])
        else:
            kb = {"inline_keyboard": [[
                _btn("🔄 刷新", "p_a_rebind"),
                _btn("♻️ 返回管理菜单", "p_admin"),
            ]]}
            _say(bot, cid, _format_rebind_list(rows), platform, kb)
    elif sub == "req":
        _pending_clear(cid)
        # 打开求片审核面板时顺手比对一次片库（节流），接单后已入库的会立刻变成「已入库」
        try:
            from app.services import request_auto_arrive as _raa
            _raa.scan_if_due(bot=bot, min_gap=25.0, limit=20)
        except Exception:
            pass
        _panel_send(bot, cid, platform, _admin_req_panel())
    elif sub == "reqlist" or sub.startswith("reqlist:") or sub.startswith("rli:"):
        try:
            page = int(sub.split(":", 1)[1]) if ":" in sub else 0
        except Exception:
            page = 0
        _pending_clear(cid)
        _panel_send(bot, cid, platform, _admin_req_list_panel(page))
    elif sub.startswith("rld:"):
        tid, sea = _req_key_parse(sub.split(":", 1)[1])
        _pending_clear(cid)
        try:
            from app.services import request_auto_arrive as _raa
            _raa.scan_if_due(bot=bot, min_gap=25.0, limit=20)
        except Exception:
            pass
        _panel_send(bot, cid, platform, _admin_req_detail_panel(tid, sea))
    elif sub.startswith("rlu:"):
        tid, sea = _req_key_parse(sub.split(":", 1)[1])
        _pending_clear(cid)
        _panel_send(bot, cid, platform, _admin_req_progress_panel(tid, sea))
    elif sub.startswith("rls:"):
        bits = sub.split(":", 2)
        target = bits[1] if len(bits) > 1 else ""
        tid, sea = _req_key_parse(bits[2] if len(bits) > 2 else "")
        _pending_clear(cid)
        mode = {"1": "approve", "2": "done", "4": "take", "3": "reject"}.get(str(target), "take")
        _admin_req_do(bot, cid, platform, mode, tid, sea,
                      reason=("管理员标记拒绝" if mode == "reject" else None), back="detail")
    elif sub.startswith("rle:"):
        tid, sea = _req_key_parse(sub.split(":", 1)[1])
        _pending_clear(cid)
        _panel_send(bot, cid, platform, _admin_req_edit_panel(tid, sea))
    elif sub.startswith("rlf:"):
        bits = sub.split(":", 2)
        field = bits[1] if len(bits) > 1 else ""
        tid, sea = _req_key_parse(bits[2] if len(bits) > 2 else "")
        _admin_req_edit_ask(bot, cid, platform, field, tid, sea)
    elif sub.startswith("rlx:"):
        tid, sea = _req_key_parse(sub.split(":", 1)[1])
        _pending_clear(cid)
        _panel_send(bot, cid, platform, _admin_req_delete_confirm_panel(tid, sea))
    elif sub.startswith("rly:"):
        tid, sea = _req_key_parse(sub.split(":", 1)[1])
        _pending_clear(cid)
        _admin_req_delete_do(bot, cid, platform, tid, sea)
    elif sub.startswith("req_ok:"):
        payload = sub.split(":", 1)[1]
        tid, sea = (payload.split("_") + ["0"])[:2]
        _admin_req_do(bot, cid, platform, "approve", tid, sea)
    elif sub.startswith("req_take:"):
        payload = sub.split(":", 1)[1]
        tid, sea = (payload.split("_") + ["0"])[:2]
        _admin_req_do(bot, cid, platform, "take", tid, sea)
    elif sub.startswith("req_done:"):
        payload = sub.split(":", 1)[1]
        tid, sea = (payload.split("_") + ["0"])[:2]
        _admin_req_do(bot, cid, platform, "done", tid, sea)
    elif sub.startswith("req_no:"):
        payload = sub.split(":", 1)[1]
        tid, sea = (payload.split("_") + ["0"])[:2]
        _pending_clear(cid)
        _panel_send(bot, cid, platform, _admin_req_reject_menu(tid, sea))
    elif sub.startswith("req_xc:"):
        payload = sub.split(":", 1)[1]
        bits = payload.split("_")
        tid = bits[0] if bits else "0"
        sea = bits[1] if len(bits) > 1 else "0"
        _admin_ask(
            bot, cid, platform, "a_reqx",
            "✏️ <b>自定义拒绝理由</b>\n\n"
            "直接回复要写进工单备注并通知用户的理由（最多 100 字）。\n"
            "例：<code>只有标清片源，暂不上片</code>\n\n"
            "发送 /cancel 可取消。",
            tmdb_id=tid, season=sea,
        )
    elif sub.startswith("req_x:"):
        payload = sub.split(":", 1)[1]
        bits = payload.split("_")
        tid = bits[0] if bits else "0"
        sea = bits[1] if len(bits) > 1 else "0"
        idx = bits[2] if len(bits) > 2 else "0"
        try:
            why = _REQ_REJECT_REASONS[int(idx)]
        except (ValueError, IndexError):
            why = "管理员拒绝"
        _admin_req_do(bot, cid, platform, "reject", tid, sea, reason=why)
    else:
        logger.info(f"[面板] 未知管理动作 a_{sub}")
        _say(bot, cid, "该按钮已失效，点「⚙️ 管理菜单」刷新。", platform, _admin_panel(cid)[1])


def _delete_msg(cid, mid) -> bool:
    """删除消息（用于取消二级页面）；删不掉时退回原地编辑，绝不再发第三条。"""
    try:
        token = cfg.get("tg_bot_token")
        r = requests.post(
            f"https://api.telegram.org/bot{token}/deleteMessage",
            json={"chat_id": cid, "message_id": int(mid)},
            timeout=8,
        )
        if r.status_code == 200:
            return True
    except Exception as e:
        logger.warning(f"[面板] 删除消息失败 chat={cid} mid={mid}: {e}")
    _edit_msg(cid, mid, "❎ 已取消", clear_buttons=True)
    return False


def _consume_msg(cid, mid) -> bool:
    """点过的旧页面直接删掉（对齐 OkEmbyBot 的单页交互）；删不掉就摘掉按钮，避免残留两套菜单。"""
    try:
        token = cfg.get("tg_bot_token")
        r = requests.post(
            f"https://api.telegram.org/bot{token}/deleteMessage",
            json={"chat_id": cid, "message_id": int(mid)},
            timeout=8,
        )
        if r.status_code == 200:
            return True
    except Exception as e:
        logger.warning(f"[面板] 消费旧页失败 chat={cid} mid={mid}: {e}")
    try:
        requests.post(
            f"https://api.telegram.org/bot{cfg.get('tg_bot_token')}/editMessageReplyMarkup",
            json={"chat_id": cid, "message_id": int(mid), "reply_markup": {"inline_keyboard": []}},
            timeout=8,
        )
    except Exception:
        pass
    return False


def _handle_panel_cb(action: str, cid, bot, platform="tg", mid=None):
    """多级面板按钮（p_ 前缀）。"""
    # 强制加入频道/群：未加入的用户不允许进入任何会员面板（管理回调另走管理员校验）
    if action != "admin" and not action.startswith("a_") and not _require_join(bot, cid, platform):
        return
    # 未绑定账号只允许入口类按钮；管理菜单/admin 回调走各自的管理员校验。
    if action not in UNBOUND_ALLOWED_PANEL and action != "admin" and not action.startswith("a_"):
        try:
            _bound = bool(get_binding(cid))
        except Exception:
            _bound = False
        if not _bound:
            _pending_clear(cid)
            _require_bind(bot, cid, platform)
            return
    if action == "home":
        _pending_clear(cid)
        cmd_start(bot, cid, [], platform)
    elif action == "members":
        _pending_clear(cid)
        _panel_send(bot, cid, platform, _member_panel(cid))
    elif action.startswith("src:"):
        # 「常规 / 追新」按钮：仅通用账号（两台都有）可切换当前来源并原地刷新页面；
        # 单台账号只展示自己那台的数据，不提供切换也不引导开通另一台。
        _pending_clear(cid)
        _parts = action.split(":")
        want = _parts[1] if len(_parts) > 1 else ""
        page = _parts[2] if len(_parts) > 2 else "me"
        want_w = 2 if want == "2" else 1
        b = get_binding(cid)
        if not b:
            return _say(bot, cid, "❌ 当前账号没有绑定，请先 /bind 用户名 密码。", platform,
                        _start_kb(cid))
        src = _src_of(b)
        if src != "both":
            # 单台账号即使遇到旧按钮/伪造回调也只刷新本人当前页面，不暴露另一台
            if page == "home":
                return cmd_start(bot, cid, [], platform)
            return _panel_send(bot, cid, platform, _member_panel(cid))
        if not _set_binding_src(cid, want):
            return _say(bot, cid, "❌ 当前账号没有两台 Emby，无法切换线路。", platform,
                        _start_kb(cid))
        if page == "home":
            cmd_start(bot, cid, [], platform)
        else:
            _panel_send(bot, cid, platform, _member_panel(cid))
    elif action in ("req", "req_progress", "req_query"):
        _pending_clear(cid)
        if not get_binding(cid):
            return _require_bind(bot, cid, platform)
        _panel_send(bot, cid, platform, _req_panel(cid))
    elif action == "req_new":
        if not get_binding(cid):
            return _require_bind(bot, cid, platform)
        _ask(bot, cid, platform, "request",
             "🎬 <b>我要求片</b>\n\n"
             "先把片名发给我（电影或剧集都行），我会去 TMDB 搜出真实条目，\n"
             "你点一下再确认提交。\n"
             "例：<code>沙丘2 2024</code>　<code>漫长的季节</code>\n\n"
             "⚠️ 仅受理正常影视作品，不受理 18+、三级片、肉番、里番及其他成人色情向资源，也不接受短剧；\n"
             f"命中会直接拦截（不建单、不扣额度）。完整规则：<code>/reqrules</code>")
    elif action.startswith("req_pick:"):
        _pending_clear(cid)
        try:
            idx = int(action.split(":", 1)[1])
        except (ValueError, IndexError):
            idx = -1
        _req_pick(bot, cid, platform, idx)
    elif action.startswith("req_s:"):
        # 剧集选季按钮：req_s:{候选序号}:{季号}（0=全季）
        _pending_clear(cid)
        _parts = action.split(":")
        try:
            idx = int(_parts[1])
            sea = int(_parts[2])
        except (ValueError, IndexError):
            idx, sea = -1, 0
        _req_season_pick(bot, cid, platform, idx, sea)
    elif action == "store":
        if not get_binding(cid):
            return _require_bind(bot, cid, platform)
        _pending_clear(cid)
        _panel_send(bot, cid, platform, _store_panel(cid))
    elif action == "cancel":
        # 取消只收起当前这一层：把二级页面直接删掉，回到一级页面，不再发第三条。
        _pending_clear(cid)
        if mid:
            _delete_msg(cid, mid)
        else:
            _say(bot, cid, "❎ 已取消，发 /start 回主界面。", platform, _cancel_kb())
    elif action == "server":
        cmd_status(bot, cid, [], platform)
    elif action == "admin":
        if _can_manage(cid):
            _pending_clear(cid)
            _panel_send(bot, cid, platform, _admin_panel(cid))
        else:
            _say(bot, cid, "❌ 你不是管理员。", platform)
    elif action == "noop":
        pass
    elif action.startswith("a_"):
        if not _can_manage(cid):
            return _say(bot, cid, "❌ 你不是管理员。", platform)
        _admin_cb(action[2:], cid, bot, platform)
    elif action == "buy_renew":
        _ask(
            bot, cid, platform, "renew",
            "📅 <b>兑换续期</b>\n\n"
            "请回一句话，告诉我要续多久：\n"
            "<code>月</code> / <code>季</code> / <code>半年</code> / <code>年</code>\n\n"
            f"价格：{_unit_price('renew')} 币/月",
        )
    elif action == "buy_invite":
        _ask(
            bot, cid, platform, "invite",
            "🎟 <b>兑换注册码</b>\n\n"
            "请回一句话：<b>时长</b> + <b>数量</b>（最多 5 个）\n\n"
            "<code>月 1</code> — 1 个 30 天的码\n"
            "<code>季 2</code> — 2 个 90 天的码\n\n"
            f"价格：{_unit_price('invite')} 币/月/个",
        )
    elif action == "safe":
        cmd_safecode(bot, cid, [], platform)
    elif action == "forgot":
        cmd_resetpw(bot, cid, [], platform)
    elif action == "pass":
        _ask(
            bot, cid, platform, "passwd",
            "🔑 <b>修改密码</b>\n\n"
            "请回一句话：<code>旧密码 新密码</code>\n"
            "例：<code>old12345 pulse2026</code>\n\n"
            f"<b>新密码要求</b>\n{describe_rules()}\n\n"
            "旧密码忘了也别急：有安全码就发 <code>/resetpw 安全码 新密码</code>，"
            "没设过就联系管理员。",
        )
    elif action == "codes":
        _flow_codes(bot, cid, platform)
    elif action == "unban":
        _flow_unban(bot, cid, platform)
    elif action == "whitelist":
        _flow_whitelist(bot, cid, platform)
    elif action == "toggle":
        _flow_toggle_view(bot, cid, platform)
    elif action.startswith("toggle:"):
        _flow_toggle_do(bot, cid, platform, action.split(":", 1)[1] == "on")
    else:
        logger.info(f"[面板] 未知动作 p_{action}")
        _say(bot, cid, "该按钮已失效，发 /start 刷新面板。", platform, _cancel_kb())


def _answer_cb_query_async(cq_id, text: str = "", token: str = "") -> None:
    """及时应答按钮回执，但不让 Telegram 网络耗时阻塞后面的页面处理。

    text 非空时会在 TG 顶部弹一条轻提示（切线路这种「原地改页」看不出反馈时用）。
    token 留空用主 bot（tg_bot_token）；工单按钮也走主 bot，无需额外传参。
    """
    _tok = str(token or cfg.get("tg_bot_token") or "").strip()
    def _work():
        try:
            payload = {"callback_query_id": cq_id}
            if text:
                payload["text"] = text
            requests.post(
                f"https://api.telegram.org/bot{_tok}/answerCallbackQuery",
                json=payload, timeout=2.5,
            )
        except Exception:
            pass
    try:
        _aux_submit(_work)
    except Exception:
        pass


def handle_callback(cq, bot) -> bool:
    """处理菜单按钮回调。返回 True 表示已消费。"""
    data = (cq.get("data") or "")
    # 定向赠予（群内领取卡片 gf_claim:<token>）：回调发生在群聊里，chat_id 是群号而不是
    # 用户号，必须在用户门禁/前缀分流之前处理，否则会被误判为受限用户直接拦掉。
    if data.startswith("gf_"):
        return _handle_gift_callback(cq, bot)
    # 双门禁（成员资格 + 安全码）：受限用户点任何功能按钮都先拦下并回引导卡片；
    # 引导类按钮本身放行（验证已加入 / 重试验证 / 看安全码怎么设），否则点「我已加入」也会被拦。
    if data not in ("u_fj_check", "u_gate_check", "u_gate_sec"):
        try:
            _fj_cid = str(((cq.get("message") or {}).get("chat") or {}).get("id")
                          or (cq.get("from") or {}).get("id") or "")
        except Exception:
            _fj_cid = ""
        if _fj_cid and not _require_join(bot, _fj_cid, "tg"):
            try:
                if not cq.get("_pre_acked"):
                    _answer_cb_query_async(cq.get("id"), "")
            except Exception:
                pass
            return True
    if data.startswith("rb_"):
        return _handle_rebind_callback(cq, bot)
    if data.startswith("a_card"):
        from app.services import bot_admin as _ba
        return _ba.handle_card_callback(cq, bot)
    if data.startswith("tkt_"):
        from app.services import tickets_bot as _tb
        return _tb.handle_callback(cq, bot)
    # 注意 a_ 前缀：管理面板内页的按钮（用户列表翻页 a_users:1、进详情 a_u:<id>、
    # 用户操作 a_ud:dev:<id>、改价 a_price:xxx、删白名单 a_wl_del:<id>、
    # 求片审核 a_req_ok:xxx）发的都是裸 a_，不是 p_a_。
    # 早期这里只放行 u_/p_，这些按钮点下去直接被当成「不认识的回调」丢掉：
    # 不报错、不回应、日志里连一行都没有。所以必须一起放行。
    if not (data.startswith("u_") or data.startswith("p_") or data.startswith("a_")):
        return False

    cid = str(cq["message"]["chat"]["id"])
    _toast = ""
    if data.startswith("p_src:"):
        try:
            _pb = get_binding(cid)
            _pw = data.split(":")[1] if len(data.split(":")) > 1 else ""
            if _pb and _src_of(_pb) == "both":
                _lbl = SRC_LABEL.get(2 if _pw == "2" else 1, "常规")
                _toast = (f"当前已是{_lbl}线路" if _bind_which(_pb) == (2 if _pw == "2" else 1)
                          else f"已切换到{_lbl}线路")
            elif _pb:
                # 单台账号只有自己那台的按钮/刷新，不提示另一台也未开通
                _toast = ""
        except Exception:
            _toast = ""
    elif data == "u_fj_check":
        try:
            _j_ok, _ = _fj_check(cid, force=True)
            _toast = "✅ 验证通过" if _j_ok else "还未加入全部频道/群"
        except Exception:
            _toast = ""
    if not cq.get("_pre_acked"):
        _answer_cb_query_async(cq.get("id"), _toast)
    # 面板按钮基本都是「原地编辑消息」，这里不发 typing：
    # 编辑消息不会清掉「正在输入」状态，反而会让会话顶部挂着提示到超时。
    try:
        _enter_src(cid=cid)
    except Exception:
        pass

    if data.startswith("p_") or data.startswith("a_"):
        # p_xxx -> "xxx"；a_xxx 保持原样（_handle_panel_cb 里自己判 a_ 转 _admin_cb）
        _msg = cq.get("message") or {}
        _mid = _msg.get("message_id")
        # 学习参考 Bot：点过的按钮消息原地变成新页面（编辑消息），改不动才删旧页发新页。
        # 管理端内页回调 p_a_*（求片列表/详情/删除确认/用户/审计等）同样走原地改页，
        # 否则管理员连续操作会在聊天里堆出一串旧面板（视频反馈的问题）。
        _inplace = bool(_mid and data.startswith("p_")
                        and data not in ("p_cancel", "p_noop", "p_admin"))
        if _inplace:
            _edit_begin(cid, _mid, "tg", photo=bool(_msg.get("photo")))
        try:
            _handle_panel_cb(data[2:] if data.startswith("p_") else data, cid, bot, mid=_mid)
            _ctx = _edit_end() if _inplace else None
            if _inplace and not (_ctx and _ctx.get("used")):
                _consume_msg(cid, _mid)
        except Exception as e:
            _ctx = _edit_end() if _inplace else None
            if _inplace and not (_ctx and _ctx.get("used")) and _mid:
                _consume_msg(cid, _mid)
            logger.error(f"[面板] 回调 {data} 异常: {e}\n{traceback.format_exc()}")
            _say(bot, cid, f"❌ 操作失败：{_e(e)}", "tg")
        return True

    action = data[2:]
    _u_msg = cq.get("message") or {}
    _u_mid = _u_msg.get("message_id")
    if _u_mid:
        _edit_begin(cid, _u_mid, "tg", photo=bool(_u_msg.get("photo")))
    try:
        # 未绑定账号只允许入口类按钮；旧消息里的功能按钮一律拦下
        if action not in UNBOUND_ALLOWED_U_ACTIONS and action.split(":", 1)[0] not in UNBOUND_ALLOWED_U_ACTIONS:
            try:
                _ubound = bool(get_binding(cid))
            except Exception:
                _ubound = False
            if not _ubound:
                _pending_clear(cid)
                _require_bind(bot, cid, "tg")
                return True
        # 双门禁引导按钮：「我已加入，验证」/「重试」/「安全码怎么设」都放行，
        # 其余按钮受限时一律拦下并回当前的门禁卡片
        if action in ("fj_check", "gate_check"):
            _pending_clear(cid)
            if _require_join(bot, cid, "tg", force=True):
                cmd_start(bot, cid, [], "tg")
            return True
        if action == "gate_sec":
            _pending_clear(cid)
            cmd_safecode(bot, cid, [], "tg")
            return True
        if not _require_join(bot, cid, "tg"):
            return True
        if action.startswith("buy:"):
            _do_buy(bot, cid, action.split(":", 1)[1], "tg")
        elif action == "me":
            cmd_me(bot, cid, [], "tg")
        elif action == "latest":
            cmd_latest(bot, cid, [], "tg")
        elif action == "hot":
            cmd_hot(bot, cid, [], "tg")
        elif action == "checkin":
            cmd_checkin(bot, cid, [], "tg")
        elif action == "coins":
            cmd_coins(bot, cid, [], "tg")
        elif action == "store":
            _store_all_page(bot, cid, "tg")
        elif action.startswith("sub:"):
            _do_sub(bot, cid, action.split(":", 1)[1], "tg")
        elif action.startswith("unsub:"):
            _do_unsub(bot, cid, action.split(":", 1)[1], "tg")
        elif action == "mysubs":
            cmd_mysubs(bot, cid, [], "tg")
        elif action == "rank":
            cmd_rank(bot, cid, [], "tg")
        elif action.startswith("req_cancel:"):
            _pending_clear(cid)
            _cp = action.split(":")
            try:
                _ctid = int(_cp[1]); _csea = int(_cp[2]) if len(_cp) > 2 else 0
            except Exception:
                _ctid, _csea = 0, 0
            _req_cancel_ask(bot, cid, "tg", _ctid, _csea)
        elif action.startswith("req_cancel_do:"):
            _pending_clear(cid)
            _cp = action.split(":")
            try:
                _ctid = int(_cp[1]); _csea = int(_cp[2]) if len(_cp) > 2 else 0
            except Exception:
                _ctid, _csea = 0, 0
            _req_cancel_apply(bot, cid, "tg", _ctid, _csea)
        elif action in ("requests", "request_progress", "req_progress", "req_query"):
            cmd_requests(bot, cid, [], "tg")
        elif action == "reqrules":
            cmd_reqrules(bot, cid, [], "tg")
        elif action == "help":
            cmd_help(bot, cid, [], "tg")
        elif action == "bind_help":
            _bind_help(bot, cid, "tg")
        elif action == "reg_code":
            _reg_code_hint(bot, cid, "tg")
        elif action == "create":
            _pending_clear(cid)
            _flow_create(bot, cid, "tg", "")
        elif action.startswith("gift:"):
            _pending_clear(cid)
            _gift_start_register(bot, cid, action.split(":", 1)[1], "tg")
        elif action == "rebind":
            _rebind(bot, cid, "tg")
        elif action == "devices":
            cmd_mydevices(bot, cid, [], "tg")
        elif action == "quota":
            cmd_quota(bot, cid, [], "tg")
        elif action == "status":
            cmd_status(bot, cid, [], "tg")
        elif action == "srefresh":
            cmd_status(bot, cid, ["refresh"], "tg")
        elif action == "count":
            cmd_count(bot, cid, [], "tg")
        elif action == "ticket":
            _pending_clear(cid)
            _ask(bot, cid, "tg", "ticket",
                 "📮 <b>提交工单</b>\n\n"
                 "把遇到的问题直接发给我（文字即可，最多 1000 字）：\n"
                 "例如：账号无法登录 / 某部片播放卡顿 / 求片后一直没入库 / 茉莉币异常。\n\n"
                 "提交后会自动转给管理员；处理进度和回复请在<b>网页版用户面板</b>查看：\n"
                 "个人中心底部「菜单」→「其他」→「工单反馈」（Bot 里只提交，不显示进度）。")
        else:
            # 旧消息里的按钮（面板改版后残留）不能点了没反应
            logger.info(f"[面板] 未识别的会员按钮 u_{action}")
            _say(bot, cid, "该按钮已过期，发 <code>/start</code> 或点下面的主界面刷新。", "tg", _cancel_kb())
    finally:
        # 原地改成新页面成功就保留这条消息；改不动才删旧页，保证只留最新一页
        _u_ctx = _edit_end() if _u_mid else None
        if _u_mid and not (_u_ctx and _u_ctx.get("used")):
            _consume_msg(cid, _u_mid)
    return True


def _esc(s) -> str:
    """HTML 转义。剧名里带 & 或 < 会直接把整条消息发不出去。"""
    return html.escape(str(s or ""), quote=False)


def cmd_redeem(bot, cid, args, platform="tg"):
    """卡密兑换：/redeem ML-XXXX-XXXX"""
    b = get_binding(cid)
    if not b:
        return _say(bot, cid, "🔒 请先绑定账号再兑换卡密。", platform, _start_kb(cid))
    code = (args[0] if args else "").strip()
    if not code:
        return _say(bot, cid,
                    "🎫 <b>兑换卡密</b>\n\n用法：<code>/redeem ML-XXXX-XXXX</code>\n"
                    "卡密由服主发放，续期卡、求片额度卡、注册码都走这里。",
                    platform, _cancel_kb())
    try:
        from app.services import cards_service
        res = cards_service.redeem(code, _shared_uid(b), b["username"])
    except Exception as e:
        return _say(bot, cid, f"❌ 兑换失败：{_e(e)}", platform, _cancel_kb())

    if not res.get("ok"):
        return _say(bot, cid, f"⚠️ {res.get('message')}", platform, _cancel_kb())
    _say(bot, cid, f"✅ {res.get('message')}", platform, _start_kb(cid))


def cmd_sub(bot, cid, args, platform="tg"):
    """订阅一部剧：/sub 剧名"""
    b = get_binding(cid)
    if not b:
        return _say(bot, cid, "🔒 请先绑定账号再订阅。", platform, _start_kb(cid))
    if not cfg.get("watch_sub_enable", True):
        return _say(bot, cid, "追剧订阅功能暂时关闭了。", platform, _start_kb(cid))
    q = " ".join(args).strip()
    if not q:
        return _say(bot, cid,
                    "🍿 <b>追剧订阅</b>\n\n用法：<code>/sub 剧名</code>\n"
                    "订阅后这部剧有新集入库，会单独私聊提醒你，不用盯着群。\n"
                    "查看已订阅：<code>/mysubs</code>",
                    platform, _cancel_kb())
    try:
        from app.services.admin_ops import list_emby_users
        from app.core.media_adapter import media_api
        aid = next((u.get("Id") for u in list_emby_users()
                    if (u.get("Policy") or {}).get("IsAdministrator")), "")
        items = (media_api.get(f"/Users/{aid}/Items", params={
            "SearchTerm": q, "IncludeItemTypes": "Series", "Recursive": "true",
            "Fields": "ProductionYear", "Limit": 8}, timeout=8).json().get("Items") or [])
    except Exception as e:
        return _say(bot, cid, f"❌ 搜索失败：{_e(e)}", platform, _cancel_kb())
    if not items:
        return _say(bot, cid, f"没搜到和「{_esc(q)}」相关的剧集。", platform, _cancel_kb())

    rows = []
    for it in items[:8]:
        name = (it.get("Name") or "")[:18]
        rows.append([_btn(f"➕ {name}", f"u_sub:{it.get('Id')}")])
    _say(bot, cid,
         f"🔍 搜到 {len(items)} 部，点下面的按钮订阅：\n"
         f"<i>订阅后新集入库会私聊提醒，只提醒你订的那几部。</i>",
         platform, {"inline_keyboard": rows})


def cmd_mysubs(bot, cid, args, platform="tg"):
    b = get_binding(cid)
    if not b:
        return _say(bot, cid, "🔒 请先绑定账号。", platform, _start_kb(cid))
    rows = query_db("SELECT series_id, series_name, last_notice FROM watch_subs WHERE user_id = ? "
                    "ORDER BY created_at DESC", (_data_uid(b),)) or []
    if not rows:
        return _say(bot, cid,
                    "你还没有订阅任何剧。\n发 <code>/sub 剧名</code> 试试，比如 <code>/sub 漫长的季节</code>。",
                    platform, _cancel_kb())
    lines = [f"🍿 <b>我订阅的剧（{len(rows)} 部）</b>", ""]
    kb_rows = []
    for i, r in enumerate(rows[:20], 1):
        name = r["series_name"] or "未命名"
        tail = " · 已提醒过" if (r["last_notice"] or "") else ""
        lines.append(f"{i}. {_esc(name)}{tail}")
        kb_rows.append([_btn(f"✖ {name[:14]}", f"u_unsub:{r['series_id']}")])
    lines += ["", "点下面的按钮取消订阅；全部取消：<code>/unsub all</code>"]
    _say(bot, cid, "\n".join(lines), platform, {"inline_keyboard": kb_rows})


def cmd_unsub(bot, cid, args, platform="tg"):
    b = get_binding(cid)
    if not b:
        return _say(bot, cid, "🔒 请先绑定账号。", platform, _start_kb(cid))
    if args and args[0].lower() in ("all", "全部"):
        query_db("DELETE FROM watch_subs WHERE user_id = ?", (_data_uid(b),))
        return _say(bot, cid, "✅ 已清空全部追剧订阅。", platform, _start_kb(cid))
    return cmd_mysubs(bot, cid, [], platform)


def _do_sub(bot, cid, series_id, platform="tg"):
    b = get_binding(cid)
    if not b:
        return _say(bot, cid, "🔒 请先绑定账号。", platform, _start_kb(cid))
    series_id = (series_id or "").strip()
    if not series_id:
        return
    try:
        from app.services.admin_ops import list_emby_users
        from app.core.media_adapter import media_api
        name = ""
        for u in list_emby_users():
            if (u.get("Policy") or {}).get("IsAdministrator"):
                info = media_api.get(f"/Users/{u['Id']}/Items/{series_id}", timeout=6).json()
                name = info.get("Name") or ""
                break
    except Exception:
        name = ""
    _sub_uid = _data_uid(b)
    cap = int(cfg.get("watch_sub_per_user", 30) or 0)
    if cap > 0:
        row = query_db("SELECT COUNT(*) AS c FROM watch_subs WHERE user_id = ?", (_sub_uid,), one=True)
        if int(dict(row).get("c") or 0) >= cap:
            return _say(bot, cid, f"最多订阅 {cap} 部，先用 <code>/mysubs</code> 取消几部。",
                        platform, {"inline_keyboard": [[_btn("🍿 我的订阅", "u_mysubs")]]})
    old = query_db("SELECT last_notice FROM watch_subs WHERE user_id = ? AND series_id = ?",
                   (_sub_uid, series_id), one=True)
    last = (old["last_notice"] or "") if old else ""
    query_db("INSERT OR REPLACE INTO watch_subs (user_id, chat_id, series_id, series_name, created_at, last_notice) "
             "VALUES (?,?,?,?,?,?)",
             (_sub_uid, str(cid), series_id, name or "未命名剧集",
              datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), last))
    _say(bot, cid, f"✅ 已订阅《{_esc(name or '该剧')}》，有新集会私聊提醒你。",
         platform, {"inline_keyboard": [[_btn("🍿 我的订阅", "u_mysubs")]]})


def _do_unsub(bot, cid, series_id, platform="tg"):
    b = get_binding(cid)
    if not b:
        return _say(bot, cid, "🔒 请先绑定账号。", platform, _start_kb(cid))
    query_db("DELETE FROM watch_subs WHERE user_id = ? AND series_id = ?", (_data_uid(b), series_id))
    _say(bot, cid, "✅ 已取消订阅。", platform, {"inline_keyboard": [[_btn("🍿 我的订阅", "u_mysubs")]]})


# 这几个命令定义在 _HANDLERS 之后，等函数就位了再注册，避免 NameError
_HANDLERS.update({
    "redeem": cmd_redeem,
    "card": cmd_redeem,
    "sub": cmd_sub,
    "subscribe": cmd_sub,
    "mysubs": cmd_mysubs,
    "subs": cmd_mysubs,
    "unsub": cmd_unsub,
})


USER_COMMANDS_META = [
    {"command": "start", "description": "🏠 主面板"},
    {"command": "search", "description": "🔍 搜索影视资源"},
    {"command": "help", "description": "❓ 帮助"},
]

# 已下线的打字命令（功能全部收敛到 /start 面板按钮）：
# 仅为兼容_handle_command 里静默忽略旧习惯而保留名单，不再挂 _HANDLERS，
# /help 与 Telegram 命令列表里也不再出现。
PANEL_ONLY_CMDS = [
    "checkin", "coins", "store", "rank", "requests", "status",
    "me", "mydevices", "passwd",
]

# 旧别名（/dev、/balance、/shop、/hot …）全部在 _HANDLERS 里直接指向同一个函数，
# 不需要再维护一张没人读的映射表。

# 只有带参数的命令才需要提示用法
CMD_HINTS = {
    "search": " 关键词",
    "passwd": " 旧密码 新密码",
}

# ==============================================================
# 定向赠予（群聊回复 /kk → 受赠人专属注册资格）
#
# 交互链路：
#   1) 管理员在群聊里「回复」目标成员的消息并发送 /kk [天数] [线路]
#   2) bot 识别被回复者（reply_to_message.from），落一条 pending 资格并在群内发领取卡片
#   3) 只有受赠人本人点击「🎁 点击领取」才流转为 claimed（群卡片原地更新，给出私聊深链）
#   4) 受赠人私聊 bot：/start 深链或主面板「🎁 使用赠予资格注册」→ 填用户名 → 原子流转 used
#      建号成功后沿用现有注册流程（随机强密码 + 安全码 + 自动绑定）
# 权限/防重复/防冒领：
#   - 仅管理员（tg_chat_id 白名单 或 绑定的 Emby 管理员）可发放
#   - 受赠人必须是群内真实成员（非机器人/频道/匿名管理员），不能是自己，不能已绑定
#   - 同一受赠人同时只允许一份未完成资格（DB 部分唯一索引兜底）
#   - 领取校验 clicker == target_id 且回调来自发放群；私聊注册校验 cid == target_id
#   - 所有状态流转都是带前置状态条件的原子 UPDATE，重复点击/重复提交幂等
# ==============================================================

GIFT_TABLE = "tg_gifts"
_GIFT_SCHEMA_READY = set()
_GIFT_SCHEMA_LOCK = threading.Lock()
_GIFT_BOT_USERNAME = {"name": "", "at": 0.0}
_GIFT_GROUP_ANON_ID = "1087968824"  # Telegram GroupAnonymousBot


def ensure_gift_schema() -> None:
    """建赠予表（按 DB_PATH 进程内只建一次，和 ensure_bind_schema 同款）。"""
    key = str(DB_PATH)
    if key in _GIFT_SCHEMA_READY:
        return
    with _GIFT_SCHEMA_LOCK:
        if key in _GIFT_SCHEMA_READY:
            return
        conn = None
        try:
            from app.core.database import DB_WRITE_LOCK
            with DB_WRITE_LOCK:
                conn = sqlite3.connect(DB_PATH, timeout=15)
                c = conn.cursor()
                c.execute(
                    f"""CREATE TABLE IF NOT EXISTS {GIFT_TABLE} (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        token TEXT NOT NULL UNIQUE,
                        group_chat_id TEXT DEFAULT '',
                        group_title TEXT DEFAULT '',
                        grant_msg_id INTEGER,
                        grant_by TEXT DEFAULT '',
                        grant_by_name TEXT DEFAULT '',
                        target_id TEXT NOT NULL,
                        target_username TEXT DEFAULT '',
                        target_name TEXT DEFAULT '',
                        days INTEGER DEFAULT 30,
                        emby_scope TEXT DEFAULT '1',
                        status TEXT DEFAULT 'pending',
                        created_at TEXT DEFAULT '',
                        expire_at TEXT DEFAULT '',
                        claim_at TEXT DEFAULT '',
                        used_at TEXT DEFAULT '',
                        used_uid TEXT DEFAULT '',
                        used_username TEXT DEFAULT '',
                        note TEXT DEFAULT ''
                    )"""
                )
                c.execute(f"CREATE INDEX IF NOT EXISTS idx_gift_target ON {GIFT_TABLE}(target_id)")
                c.execute(f"CREATE INDEX IF NOT EXISTS idx_gift_group ON {GIFT_TABLE}(group_chat_id)")
                try:
                    c.execute(
                        f"CREATE UNIQUE INDEX IF NOT EXISTS idx_gift_active_target "
                        f"ON {GIFT_TABLE}(target_id) WHERE status IN ('pending','claimed')"
                    )
                except Exception as e:
                    logger.warning(f"[定向赠予] 唯一索引创建失败: {e}")
                conn.commit()
            _GIFT_SCHEMA_READY.add(key)
        except Exception as e:
            logger.error(f"[定向赠予] 赠予表初始化失败: {e}")
        finally:
            try:
                if conn is not None:
                    conn.close()
            except Exception:
                pass


def _gift_cfg_num(key: str, default: float) -> float:
    try:
        v = cfg.get(key, default)
        return float(v)
    except Exception:
        return float(default)


def _gift_dt_now() -> datetime.datetime:
    tz = datetime.timezone(datetime.timedelta(hours=8))
    return datetime.datetime.now(tz).replace(tzinfo=None)


def _gift_fmt(dt: datetime.datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _gift_expire(hours) -> str:
    try:
        h = max(0.1, float(hours))
    except Exception:
        h = 24.0
    return _gift_fmt(_gift_dt_now() + datetime.timedelta(hours=h))


def _gift_exec(sql: str, args=()) -> int:
    """执行赠予相关写语句并返回影响行数（用于原子状态流转）。失败返回 0。"""
    ensure_gift_schema()
    from app.core.database import DB_WRITE_LOCK
    conn = None
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        with DB_WRITE_LOCK:
            cur = conn.execute(sql, args)
            conn.commit()
            return int(cur.rowcount or 0)
    except Exception as e:
        logger.warning(f"[定向赠予] 写库失败: {e}")
        try:
            if conn is not None and conn.in_transaction:
                conn.rollback()
        except Exception:
            pass
        return 0
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass


def _gift_row_dict(row) -> dict:
    if row is None:
        return {}
    if isinstance(row, dict):
        return dict(row)
    try:
        return dict(row)
    except Exception:
        return {}


def _gift_get(token):
    try:
        if not token:
            return None
        ensure_gift_schema()
        return query_db(f"SELECT * FROM {GIFT_TABLE} WHERE token = ?", (str(token),), one=True)
    except Exception as e:
        logger.warning(f"[定向赠予] 读取资格失败: {e}")
        return None


def _gift_sweep_expired(target_id=None) -> None:
    """把到期的 pending/claimed 资格惰性标记为 expired。"""
    now = _now()
    try:
        if target_id is not None:
            _gift_exec(
                f"UPDATE {GIFT_TABLE} SET status='expired' "
                "WHERE target_id = ? AND status IN ('pending','claimed') AND expire_at <= ?",
                (str(target_id), now),
            )
        else:
            _gift_exec(
                f"UPDATE {GIFT_TABLE} SET status='expired' "
                "WHERE status IN ('pending','claimed') AND expire_at <= ?",
                (now,),
            )
    except Exception:
        pass


def _gift_refresh_expired(row):
    """读取时顺手处理过期：返回刷新后的行。"""
    if not row:
        return row
    try:
        st = str(row["status"] or "")
        if st in ("pending", "claimed"):
            exp = str(row["expire_at"] or "")
            if not exp or exp <= _now():
                _gift_exec(
                    f"UPDATE {GIFT_TABLE} SET status='expired' WHERE id = ? AND status = ?",
                    (row["id"], st),
                )
                fresh = _gift_get(row["token"])
                if fresh is not None:
                    return fresh
    except Exception:
        pass
    return row


def _gift_active_for(target_id):
    try:
        return query_db(
            f"SELECT * FROM {GIFT_TABLE} WHERE target_id = ? AND status IN ('pending','claimed') "
            "ORDER BY id DESC LIMIT 1",
            (str(target_id),),
            one=True,
        )
    except Exception:
        return None


def _gift_claimed_for(target_id):
    """受赠人当前可用的「已领取待注册」资格；没有返回 None。"""
    try:
        if not os.path.exists(DB_PATH):
            return None
        _gift_sweep_expired(target_id)
        row = query_db(
            f"SELECT * FROM {GIFT_TABLE} WHERE target_id = ? AND status = 'claimed' "
            "ORDER BY id DESC LIMIT 1",
            (str(target_id),),
            one=True,
        )
        if not row:
            return None
        row = _gift_refresh_expired(row)
        return row if row and str(row["status"] or "") == "claimed" else None
    except Exception:
        return None


def _gift_name(row) -> str:
    try:
        n = str(row["target_name"] or "").strip()
        u = str(row["target_username"] or "").strip()
        if n and u:
            return f"{n} (@{u})"
        if n:
            return n
        if u:
            return f"@{u}"
        return str(row["target_id"] or "")
    except Exception:
        return ""


def _gift_mention(row, default="受赠人") -> str:
    """受赠人的可点击提及（蓝色名字 → 打开其 TG 资料页）。"""
    try:
        return _mention_html(row["target_id"], row["target_name"],
                             row["target_username"], default=default)
    except Exception:
        return _e(_gift_name(row))


def _gift_grantor_mention(row) -> str:
    """发放该资格的管理员的可点击提及。"""
    try:
        return _mention_html(row["grant_by"], row["grant_by_name"], "", default="管理员")
    except Exception:
        return "管理员"


def _gift_scope_label(scope) -> str:
    return _scope_label(scope)


def _gift_card_text(row, state=None) -> str:
    """群内赠予卡片文案（精简版，对齐参考样式）。

    只保留「谁给谁赠予了资格 + 下一步动作」；状态变化用一行短句，
    名字均为蓝色可点击的 TG 资料链接。有效期/线路/截止时间等细节由受赠人
    私聊 bot 完成注册时查看，不在群卡片里刷屏。
    """
    st = str(state or row["status"] or "pending")
    name = _gift_mention(row, "受赠人")
    grantor = _gift_grantor_mention(row)
    if st == "pending":
        return (
            f"🌟 <b>好的，管理员 {grantor} 已为 {name} 赠予资格。"
            "前往bot进行下一步操作：</b>"
        )
    if st == "claimed":
        return (
            f"✅ <b>{name} 已领取赠予资格。</b>请前往私聊 bot 完成注册："
        )
    if st == "used":
        return f"🎉 <b>{name} 已使用赠予资格完成注册。</b>"
    if st == "expired":
        return f"⌛ <b>{name} 的赠予资格已过期。</b>"
    note = str(row["note"] or "").strip()
    tail = f"（原因：{_e(note)}）" if note else ""
    return f"❌ <b>{name} 的赠予资格已作废。</b>{tail}"


def _gift_edit_card(row, state=None, kb=None) -> bool:
    """原地更新群内的赠予卡片。失败返回 False，由调用方决定是否补发提示。"""
    try:
        row = _gift_row_dict(row)
        mid = row.get("grant_msg_id")
        gcid = row.get("group_chat_id")
        token = str(cfg.get("tg_bot_token") or "").strip()
        if not mid or not gcid or not token:
            return False
        payload = {
            "chat_id": gcid,
            "message_id": int(mid),
            "text": _gift_card_text(row, state),
            "parse_mode": "HTML",
            "reply_markup": kb if kb is not None else {"inline_keyboard": []},
            "disable_web_page_preview": True,
        }
        r, err = _tg_api_post("editMessageText", payload, token=token, timeout=(3, 6), retries=2)
        if err is not None or r is None:
            logger.warning(f"[定向赠予] 更新群卡片失败 id={row.get('id')}: {_safe_err(err)}")
            return False
        try:
            data = r.json() if getattr(r, "content", b"") else {}
        except Exception:
            data = {}
        if getattr(r, "status_code", 0) == 200 and data.get("ok"):
            return True
        desc = str(data.get("description") or "")
        if "message is not modified" in desc.lower():
            return True
        logger.warning(f"[定向赠予] 更新群卡片 HTTP {getattr(r, 'status_code', '?')}: {desc[:120]}")
        return False
    except Exception as e:
        logger.warning(f"[定向赠予] 更新群卡片异常: {_safe_err(e)}")
        return False


def _gift_bot_username() -> str:
    """bot 自己的 @username（用于生成私聊深链 t.me/<bot>?start=gift_<token>）。"""
    try:
        forced = str(cfg.get("tg_bot_username") or "").strip().lstrip("@")
        if forced:
            return forced
    except Exception:
        pass
    now = time.time()
    if _GIFT_BOT_USERNAME["name"] and now - _GIFT_BOT_USERNAME["at"] < 3600:
        return _GIFT_BOT_USERNAME["name"]
    token = str(cfg.get("tg_bot_token") or "").strip()
    if not token:
        return ""
    try:
        r, err = _tg_api_post("getMe", {}, token=token, timeout=(3, 5), retries=1)
        if err is None and r is not None and getattr(r, "status_code", 0) == 200:
            name = str(((r.json() or {}).get("result") or {}).get("username") or "").strip()
            if name:
                _GIFT_BOT_USERNAME["name"] = name
                _GIFT_BOT_USERNAME["at"] = now
                return name
    except Exception:
        pass
    return ""


def _gift_parse_args(args):
    """解析 /kk [天数] [线路]。返回 (days, scope, err)。"""
    days = 30
    try:
        days = int(cfg.get("gift_days") or 30)
    except Exception:
        days = 30
    scope = str(cfg.get("gift_scope") or "both").strip().lower()
    scope = _SCOPE_TOKENS.get(scope, "both")
    if args:
        a0 = str(args[0]).strip()
        unit = {"月": 30, "季": 90, "半年": 180, "年": 365}.get(a0)
        if unit:
            days = unit
        elif a0.isdigit():
            days = int(a0)
        else:
            return 0, scope, "时长格式不对：填天数（如 <code>30</code>）或 月/季/半年/年。"
    if len(args) > 1:
        raw_s = str(args[1]).strip()
        tok = _SCOPE_TOKENS.get(raw_s.lower()) or _SCOPE_TOKENS.get(raw_s)
        if not tok:
            return 0, scope, "线路只支持：常规 / 追新 / 通用。"
        scope = tok
    if days < 1 or days > 3650:
        return 0, scope, "天数需在 1–3650 天之间。"
    try:
        em2 = bool(_em2_on())
    except Exception:
        em2 = False
    if scope == "2" and not em2:
        return 0, scope, "追新 Emby 未配置，不能发放「仅追新」资格。"
    if scope == "both" and not em2:
        scope = "1"
    return days, scope, ""


def _gift_void(row, note: str = "") -> int:
    try:
        n = _gift_exec(
            f"UPDATE {GIFT_TABLE} SET status='void', note=? "
            "WHERE id = ? AND status IN ('pending','claimed')",
            (str(note or ""), row["id"]),
        )
        if n:
            try:
                from app.services import admin_ops
                admin_ops.audit("gift_void", _gift_name(row), f"id={row['id']} {note}")
            except Exception:
                pass
        return n
    except Exception:
        return 0


def handle_gift_command(bot, text: str, cid, platform="tg") -> bool:
    """群聊 /kk 定向赠予命令入口。返回 True 表示已消费。

    必须在用户门禁 / 绑定校验之前调用：群聊 cid 是群号，不是用户号。
    """
    raw = (text or "").strip()
    if not raw.startswith("/"):
        return False
    parts = raw.split()
    cmd = parts[0][1:].split("@")[0].lower()
    if cmd != "kk":
        return False
    args = parts[1:]

    meta = get_tg_msg() or {}
    frm = get_tg_from() or {}
    chat_type = str(meta.get("chat_type") or "")
    is_group = chat_type in ("group", "supergroup") or (
        not chat_type and str(cid).strip().startswith("-")
    )
    if not is_group:
        _say(
            bot, cid,
            "🎁 <b>定向赠予</b>\n\n"
            "请在<b>群聊</b>里使用，两种方式任选：\n"
            "① 回复目标成员的消息后发送 <code>/kk</code>\n"
            "② 直接指定 TG ID：<code>/kk 49815168</code>\n\n"
            "用法：<code>/kk</code> / <code>/kk &lt;TGID&gt;</code>，均可追加 [天数] [线路]\n"
            "例：<code>/kk</code>（回复模式，默认 30 天 · 通用）\n"
            "　　<code>/kk 49815168</code>（指定 TG ID）\n"
            "　　<code>/kk 90 通用</code>（回复模式 + 90 天 + 通用线路）",
            platform,
        )
        return True

    sender_id = str(frm.get("id") or "")
    if not sender_id or frm.get("is_bot"):
        _say(bot, cid, "⛔ 无法识别发送者身份，不能发放赠予资格。", platform)
        return True
    if not _can_manage(sender_id):
        _say(bot, cid, "⛔ 仅管理员可以发放赠予资格。", platform)
        return True

    reply = meta.get("reply") or {}
    reply_uid = str(reply.get("from_id") or "")
    first_arg = str(args[0]).strip() if args else ""
    # 天数上限 3650，所以大于 3650 的纯数字一定不是天数，按 TG ID 处理：
    #   /kk 49815168        → 指定 TG ID（无需回复）
    #   /kk 49815168 90 通用 → 指定 TG ID + 90 天 + 通用线路
    #   回复消息 + /kk [天数] [线路] → 受赠人取被回复者
    use_tgid = bool(first_arg.isdigit() and int(first_arg) > 3650)
    if use_tgid:
        target_id = first_arg
        arg_offset = 1
        if target_id == _GIFT_GROUP_ANON_ID:
            _say(bot, cid, "⛔ 不能赠予机器人、频道或匿名管理员。", platform)
            return True
        tname = f"TG {target_id}"
        tuser = ""
    elif reply_uid:
        target_id = reply_uid
        arg_offset = 0
        if (reply.get("is_bot") or reply.get("sender_chat") or reply.get("is_anonymous")
                or target_id == _GIFT_GROUP_ANON_ID):
            _say(bot, cid, "⛔ 不能赠予机器人、频道或匿名管理员，请回复真实成员的消息。", platform)
            return True
        tname = str(reply.get("name") or reply.get("username") or target_id)
        tuser = str(reply.get("username") or "")
    else:
        if not args:
            _say(
                bot, cid,
                "🎁 请<b>回复</b>目标成员的消息后发送 <code>/kk</code>，"
                "或直接指定 TG ID：<code>/kk 49815168</code>。",
                platform,
            )
            return True
        _say(
            bot, cid,
            "❌ TG ID 格式不对：应为纯数字，例如 <code>/kk 49815168</code>。\n"
            "（回复目标成员消息时，参数第一位是天数，例如 <code>/kk 90 通用</code>）",
            platform,
        )
        return True
    if target_id == sender_id:
        _say(bot, cid, "⛔ 不能给自己发放赠予资格。", platform)
        return True

    days, scope, err = _gift_parse_args(args[arg_offset:])
    if err:
        _say(bot, cid, f"❌ {err}", platform)
        return True

    try:
        if get_binding(target_id):
            _say(bot, cid, "ℹ️ 对方已绑定账号，无需赠予。", platform)
            return True
    except Exception:
        pass

    try:
        ensure_gift_schema()
        _gift_sweep_expired(target_id)
        active = _gift_active_for(target_id)
    except Exception as e:
        logger.warning(f"[定向赠予] 查重失败: {e}")
        active = None
    if active:
        st_txt = "待领取" if str(active["status"]) == "pending" else "已领取待注册"
        _say(
            bot, cid,
            f"⚠️ 对方已有一份未完成的赠予资格（#{active['id']}，{st_txt}，"
            f"截止 {_e(str(active['expire_at']))}），请勿重复发放。",
            platform,
        )
        return True

    token = secrets.token_hex(8)
    now = _now()
    exp = _gift_expire(_gift_cfg_num("gift_claim_ttl_hours", 24))
    try:
        ok = query_db(
            f"INSERT INTO {GIFT_TABLE} (token, group_chat_id, group_title, grant_by, grant_by_name, "
            "target_id, target_username, target_name, days, emby_scope, status, created_at, expire_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                token, str(cid), str(meta.get("chat_title") or ""), sender_id,
                str(frm.get("first_name") or frm.get("username") or sender_id),
                target_id, tuser, tname, int(days), str(scope), "pending", now, exp,
            ),
        )
    except Exception as e:
        logger.warning(f"[定向赠予] 写入资格失败: {e}")
        ok = None
    if not ok:
        # 唯一索引冲突（并发重复发放）或写库失败
        _say(bot, cid, "❌ 发放失败：对方可能已有未完成的赠予资格，请稍后重试。", platform)
        return True

    row = _gift_get(token)
    if not row:
        _say(bot, cid, "❌ 发放失败：资格记录未落库，请稍后重试。", platform)
        return True
    _say(
        bot, cid, _gift_card_text(row, "pending"), platform,
        {"inline_keyboard": [[_btn("🎁 点击领取", f"gf_claim:{token}")]]},
    )
    # 发放成功后自动删除群里的 /kk 指令消息（避免刷屏；bot 无删消息权限时静默跳过）
    _gift_delete_cmd(cid, meta.get("message_id"))
    try:
        from app.services import admin_ops
        admin_ops.audit(
            "gift_grant", tname,
            f"id={row['id']} target={target_id} days={days} scope={scope} by={sender_id} group={cid}",
        )
    except Exception:
        pass
    logger.info(f"[定向赠予] 发放 id={row['id']} target={target_id} days={days} scope={scope} by={sender_id} group={cid}")
    return True


def _gift_delete_cmd(chat_id, mid) -> bool:
    """删除群里的 /kk 指令消息（两种触发方式都会调用）。

    群内删除他人消息需要 bot 是群管理员且有删除权限；删不掉只记日志，不影响已发出的赠予卡片。
    """
    try:
        if not mid:
            return False
        token = str(cfg.get("tg_bot_token") or "").strip()
        if not token:
            return False
        r, err = _tg_api_post(
            "deleteMessage",
            {"chat_id": chat_id, "message_id": int(mid)},
            token=token, timeout=(3, 5), retries=1,
        )
        if err is not None or r is None:
            logger.info(f"[定向赠予] 删除 /kk 指令消息失败 chat={chat_id} mid={mid}: {_safe_err(err)}")
            return False
        try:
            data = r.json() if getattr(r, "content", b"") else {}
        except Exception:
            data = {}
        if getattr(r, "status_code", 0) == 200 and data.get("ok"):
            return True
        logger.info(
            f"[定向赠予] 删除 /kk 指令消息未成功 chat={chat_id} mid={mid}: "
            f"{str(data.get('description') or '')[:80]}"
        )
        return False
    except Exception as e:
        logger.warning(f"[定向赠予] 删除 /kk 指令消息异常: {_safe_err(e)}")
        return False


def _handle_gift_callback(cq, bot) -> bool:
    """群内赠予卡片回调（gf_claim:<token>）：只允许受赠人本人领取。"""
    data = str(cq.get("data") or "")
    cq_id = cq.get("id")
    parts = data.split(":", 1)
    action = parts[0]
    token = parts[1] if len(parts) > 1 else ""
    if action != "gf_claim":
        try:
            _answer_cb_query_async(cq_id, "")
        except Exception:
            pass
        return True

    msg = cq.get("message") or {}
    chat = msg.get("chat") or {}
    gcid = str(chat.get("id") or "")
    mid = msg.get("message_id")
    clicker = str((cq.get("from") or {}).get("id") or "")

    row = _gift_get(token)
    if not row:
        _answer_cb_query_async(cq_id, "该赠予资格不存在或已失效")
        return True
    row = _gift_refresh_expired(row)
    status = str(row["status"] or "")

    # 冒领拦截：非受赠人本人点击不改任何状态，也不泄露资格细节
    if not clicker or clicker != str(row["target_id"]):
        logger.info(f"[定向赠予] 拒绝冒领 id={row['id']} clicker={clicker} target={row['target_id']}")
        _answer_cb_query_async(cq_id, "⛔ 这是专属赠予，仅受赠人本人可领取")
        return True
    # 必须在发放该资格的群聊里领取（防止卡片被转发/迁移到别的群）
    if gcid and str(row["group_chat_id"] or "") and gcid != str(row["group_chat_id"]):
        _answer_cb_query_async(cq_id, "⛔ 请在发放该资格的群聊中领取")
        return True

    if status == "pending":
        try:
            already_bound = bool(get_binding(clicker))
        except Exception:
            already_bound = False
        if already_bound:
            _gift_void(row, "受赠人已绑定账号")
            fresh = _gift_get(token)
            if fresh is not None:
                _gift_edit_card(fresh, "void")
            _answer_cb_query_async(cq_id, "你已绑定账号，无需领取该资格")
            return True
        claim_at = _now()
        exp = _gift_expire(_gift_cfg_num("gift_register_ttl_hours", 168))
        n = _gift_exec(
            f"UPDATE {GIFT_TABLE} SET status='claimed', claim_at=?, expire_at=?, "
            "grant_msg_id=COALESCE(?, grant_msg_id), "
            "group_chat_id=COALESCE(NULLIF(?, ''), group_chat_id) "
            "WHERE id = ? AND status = 'pending' AND target_id = ?",
            (claim_at, exp, mid, gcid, row["id"], clicker),
        )
        if n != 1:
            fresh = _gift_get(token)
            st2 = str(fresh["status"]) if fresh else ""
            tip = {
                "claimed": "✅ 你已领取，请前往私聊 bot 完成注册",
                "used": "该资格已完成注册",
                "expired": "该资格已过期",
                "void": "该资格已作废",
            }.get(st2, "该资格状态已变化，请稍后重试")
            _answer_cb_query_async(cq_id, tip)
            return True
        fresh = _gift_get(token)
        uname = _gift_bot_username()
        if uname:
            kb = {"inline_keyboard": [[
                _view_btn("➡️ 前往私聊完成注册", f"https://t.me/{uname}?start=gift_{token}")
            ]]}
        else:
            kb = {"inline_keyboard": []}
        if not _gift_edit_card(fresh, "claimed", kb):
            _say(
                bot, gcid,
                f"✅ {_gift_mention(fresh or row)} 已领取专属注册资格，请私聊 bot 完成注册。",
                "tg",
            )
        _answer_cb_query_async(cq_id, "✅ 领取成功，请前往私聊 bot 完成注册")
        try:
            from app.services import admin_ops
            admin_ops.audit("gift_claim", _gift_name(fresh or row), f"id={row['id']} target={clicker}")
        except Exception:
            pass
        logger.info(f"[定向赠予] 领取 id={row['id']} target={clicker} group={gcid}")
        return True

    if status == "claimed":
        _answer_cb_query_async(cq_id, "✅ 你已领取，请前往私聊 bot 完成注册")
        return True
    if status == "used":
        _answer_cb_query_async(cq_id, "该资格已完成注册")
        return True
    if status == "expired":
        _answer_cb_query_async(cq_id, "该资格已过期")
        return True
    _answer_cb_query_async(cq_id, "该资格已作废")
    return True


def _gift_start_register(bot, cid, token: str, platform="tg") -> bool:
    """受赠人在私聊发起注册：校验本人身份与资格状态，进入用户名输入。"""
    token = str(token or "").strip()
    if not token:
        return False
    # 群聊里不能完成注册：绑定关系以私聊 chat_id（= 用户 TG ID）为准
    if str(cid).strip().startswith("-"):
        _say(bot, cid, "🎁 赠予资格需要在<b>私聊 bot</b> 中完成注册，请点 bot 头像进入私聊。", platform)
        return True
    row = _gift_get(token)
    if not row:
        _say(bot, cid, "❌ 赠予资格不存在或链接已失效。", platform, _start_kb(cid))
        return True
    row = _gift_refresh_expired(row)
    if str(row["target_id"]) != str(cid):
        # 深链被转发给他人：拒绝且不泄露资格详情
        _say(bot, cid, "⛔ 该赠予资格仅限受赠人本人使用。", platform)
        return True
    status = str(row["status"] or "")
    if status == "pending":
        _say(bot, cid, "🎁 你还没有在群内领取该资格，请先在群聊里点击「🎁 点击领取」。", platform)
        return True
    if status == "claimed":
        try:
            already_bound = bool(get_binding(cid))
        except Exception:
            already_bound = False
        if already_bound:
            _gift_void(row, "受赠人已绑定账号")
            fresh = _gift_get(token)
            if fresh is not None:
                _gift_edit_card(fresh, "void")
            _say(bot, cid, "ℹ️ 你已绑定账号，不能再使用赠予资格注册。", platform, _start_kb(cid))
            return True
        days = int(row["days"] or 30)
        scope_txt = _scope_label(row["emby_scope"])
        text = (
            "🎁 <b>专属注册资格</b>\n\n"
            f"📅 有效期：<b>{days}</b> 天\n"
            f"🌐 线路：<b>{_e(scope_txt)}</b>\n"
            f"⏰ 使用截止：{_e(str(row['expire_at'] or ''))}\n\n"
            "请回复你想使用的<b>用户名</b>（例：<code>zhangsan</code>）：\n"
            "无需自己设密码，bot 会为新账号随机生成强密码并发给你。"
        )
        _ask(bot, cid, platform, "gift_reg", text, token=token)
        return True
    if status == "used":
        _say(bot, cid, "该赠予资格已完成注册，不能重复使用。", platform, _start_kb(cid))
        return True
    if status == "expired":
        _say(bot, cid, "⌛ 该赠予资格已过期。", platform, _start_kb(cid))
        return True
    _say(bot, cid, "该赠予资格已作废。", platform, _start_kb(cid))
    return True


def _flow_gift_reg(bot, cid, platform, text, extra):
    """赠予资格注册：用户名 → 原子消费资格 → 建号 → 沿用安全码+自动绑定流程。"""
    token = str((extra or {}).get("token") or "").strip()
    row = _gift_get(token)
    if not row:
        return _say(bot, cid, "❌ 赠予资格不存在或已失效。", platform, _start_kb(cid))
    row = _gift_refresh_expired(row)
    if str(row["target_id"]) != str(cid):
        return _say(bot, cid, "⛔ 该赠予资格仅限受赠人本人使用。", platform)
    status = str(row["status"] or "")
    if status != "claimed":
        msg = {
            "pending": "🎁 你还没有在群内领取该资格。",
            "used": "该赠予资格已完成注册，不能重复使用。",
            "expired": "⌛ 该赠予资格已过期。",
            "void": "该赠予资格已作废。",
        }.get(status, "该赠予资格已失效。")
        return _say(bot, cid, msg, platform, _start_kb(cid))
    try:
        already_bound = bool(get_binding(cid))
    except Exception:
        already_bound = False
    if already_bound:
        _gift_void(row, "受赠人已绑定账号")
        fresh = _gift_get(token)
        if fresh is not None:
            _gift_edit_card(fresh, "void")
        return _say(bot, cid, "ℹ️ 你已绑定账号，不能再使用赠予资格注册。", platform, _start_kb(cid))

    parts = (text or "").split()
    if not parts:
        return _ask(bot, cid, platform, "gift_reg",
                    "请回复你想使用的<b>用户名</b>（例：<code>zhangsan</code>）：", token=token)
    username = parts[0].strip()
    if len(username) < 2 or len(username) > 32 or any(ch.isspace() for ch in username):
        return _ask(
            bot, cid, platform, "gift_reg",
            "❌ 用户名格式不合适（2–32 位，不能含空格）。\n\n请重新回复用户名：",
            token=token,
        )

    days = int(row["days"] or 30)
    scope = str(row["emby_scope"] or "1")
    password = _gen_strong_password(username)
    used_at = _now()
    # 原子消费：只有 claimed 且未过期才能流转为 used（防重复提交/并发冒用）
    n = _gift_exec(
        f"UPDATE {GIFT_TABLE} SET status='used', used_at=?, used_username=?, note='' "
        "WHERE id = ? AND target_id = ? AND status = 'claimed' AND expire_at > ?",
        (used_at, username, row["id"], str(cid), used_at),
    )
    if n != 1:
        fresh = _gift_get(token)
        st2 = str(fresh["status"]) if fresh else ""
        if st2 == "expired":
            return _say(bot, cid, "⌛ 该赠予资格已过期。", platform, _start_kb(cid))
        return _say(bot, cid, "该赠予资格已被使用或状态已变化，请发 /start 查看。",
                    platform, _start_kb(cid))

    ok, res = _create_emby_user(username, password, days, scope=scope)
    if not ok:
        # 建号失败（如用户名已被占用）：回滚为已领取，允许换个用户名重试
        _gift_exec(
            f"UPDATE {GIFT_TABLE} SET status='claimed', used_at='', used_username='' "
            "WHERE id = ? AND status = 'used' AND used_at = ? AND used_username = ?",
            (row["id"], used_at, username),
        )
        return _ask(
            bot, cid, platform, "gift_reg",
            f"❌ 创建失败：{_e(res)}\n\n换个用户名再发一次：<code>用户名</code>",
            token=token,
        )
    _gift_exec(f"UPDATE {GIFT_TABLE} SET used_uid = ? WHERE id = ?", (str(res), row["id"]))

    head = (
        "🎉 <b>赠予资格已使用，账号已创建</b>\n\n"
        f"👤 账号：<b>{_e(username)}</b>\n"
        f"🔑 密码：<code>{_e(password)}</code>\n"
        "（已随机生成强密码，请妥善保存）\n"
        f"📅 有效期：<b>{days}</b> 天\n"
        f"线路：<b>{_e(_scope_label(scope))}</b>\n"
        "最后一步：设置安全码后自动绑定本 Telegram 号。"
    )
    # 群卡片更新为「已使用」、记审计、通知管理员
    try:
        fresh = _gift_get(token)
        if fresh is not None:
            _gift_edit_card(fresh, "used")
    except Exception:
        pass
    try:
        from app.services import admin_ops
        admin_ops.audit(
            "gift_used", username,
            f"id={row['id']} target={cid} days={days} scope={scope} by={row['grant_by']}",
        )
    except Exception:
        pass
    try:
        _notify_admins(
            bot,
            "🎁 <b>赠予资格已使用</b>\n\n"
            f"👤 受赠人：{_gift_mention(row)}\n"
            f"🆔 TG：<code>{_e(str(cid))}</code>\n"
            f"👤 账号：<b>{_e(username)}</b>\n"
            f"📅 {days} 天 · {_e(_scope_label(scope))}",
        )
    except Exception:
        pass

    scope_s = str(scope or "1").strip().lower()
    which = "2" if scope_s == "2" else "1"
    try:
        has_sec = _has_safecode(res)
    except Exception:
        has_sec = False
    if not has_sec:
        return _ask_bind_safecode(
            bot, cid, platform,
            {
                "mode": "register",
                "uid": res,
                "username": username,
                "which": which,
                "scope": scope,
                "password": password,
                "days": days,
            },
            head=head,
        )
    _save_binding_src(cid, res, username, scope)
    if _post_bind_gate(bot, cid, platform, res, username):
        return
    _say(
        bot, cid,
        head + "\n\n🔐 安全码：<b>已设置</b>\n已自动为你绑定。\n\n现在可以在 Emby 客户端登录观看了。",
        platform, _start_kb(cid),
    )
