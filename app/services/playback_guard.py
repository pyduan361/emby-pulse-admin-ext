"""全局播放并发守卫（同一面板账号的常规 / 追新两个 Emby 账号共享同一个上限）。

需求口径：
1. 合计上限：同一面板身份（常规 + 追新两个 Emby 账号，按 emby_user_links 归一）
   所有设备上「正在播放」的数量合计最多为 limit（默认跟随全局
   ``default_max_concurrent``，默认 2）。不是每个账号各算 2 个，也不是 2+2。
2. 启动前校验：收到 playback.start（或恢复播放）时先按两账号合计数量校验，
   若新增这一路会使合计超过上限，则不占名额、立即停止该会话，并向播放端
   弹出 DisplayMessage「超出并发限制」。已有合法播放不受影响。
3. 超限处置：扫描 / 对账时若发现合计已超过上限，立即对两台账号的全部设备
   踢出（Playing/Stop）并暂停（Playing/Pause），同时展示「超出并发限制」。
4. 名额释放：
   · playback.stop（正常结束）→ 立即释放；
   · 暂停 → 立即释放（恢复播放时按新播放重新校验）；
   · 会话从 Emby 会话列表消失（断开）→ 保留 10 分钟（600s）后释放。
5. 计数准确：同一 session 重复事件 / 重复扫描不重复占用（主键 which+session_id）；
   同一设备（DeviceId）多条会话只计一路；暂停与已结束会话不计入。
"""
from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading
import time

import requests

from app.core.config import cfg

logger = logging.getLogger("uvicorn")

DENY_MESSAGE = "超出并发限制"
DENY_HEADER = "超出并发限制"
GRACE_SECONDS = 600.0          # 会话断开（从会话列表消失）后保留名额 10 分钟
DENIED_TTL = 15.0              # 被拒绝的新会话短时间内不参与对账，避免误触发「全部踢出」
ENFORCE_COOLDOWN = 10.0        # 同一账号超限处置后的冷却，避免重复踢/刷日志
DEFAULT_LIMIT = 2

_LOCK = threading.RLock()
_SCHEMA_READY: set = set()
_SCAN_LOCK = threading.Lock()
_DENIED: dict = {}             # (which, session_id) -> ts
_ENFORCE_LAST: dict = {}       # account_key -> ts
_SYNC_AT: dict = {}            # account_key -> 上次启动前实时对账时间（节流）
_MONITOR_STARTED = False


# ==========================================
# 数据库
# ==========================================
def _db_path() -> str:
    try:
        from app.core import database as _db
        return str(getattr(_db, "DB_PATH", "") or "")
    except Exception:
        return ""


def _ensure_schema(conn, path: str):
    if path in _SCHEMA_READY:
        return
    conn.execute(
        """CREATE TABLE IF NOT EXISTS playback_slots (
            which INTEGER NOT NULL,
            session_id TEXT NOT NULL,
            account_key TEXT NOT NULL DEFAULT '',
            user_id TEXT DEFAULT '',
            username TEXT DEFAULT '',
            device_id TEXT DEFAULT '',
            item_id TEXT DEFAULT '',
            started_at REAL,
            last_seen REAL,
            disconnected_at REAL,
            PRIMARY KEY (which, session_id)
        )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_playback_slots_acct ON playback_slots(account_key)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_playback_slots_disc ON playback_slots(disconnected_at)"
    )
    conn.commit()
    _SCHEMA_READY.add(path)


def _open():
    path = _db_path()
    if not path or not os.path.exists(path):
        return None
    conn = sqlite3.connect(path, timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=15000")
    except Exception:
        pass
    _ensure_schema(conn, path)
    return conn


def _now(now=None) -> float:
    try:
        return float(now) if now is not None else time.time()
    except Exception:
        return time.time()


# ==========================================
# 账号归一 / 上限
# ==========================================
def _canon(uid) -> str:
    uid = str(uid or "").strip()
    if not uid:
        return ""
    try:
        from app.core import personal as _pm
        return str(_pm.canonical_of(uid) or uid)
    except Exception:
        return uid


def _members(canon: str) -> list:
    canon = str(canon or "").strip()
    if not canon:
        return []
    try:
        from app.core import personal as _pm
        out = _pm.link_member_uids(canon) or [canon]
        return [str(x) for x in out if str(x or "").strip()] or [canon]
    except Exception:
        return [canon]


def _limit_for(conn, account_key: str) -> int:
    """统一上限：该账号两台 Emby 账号共享一个限额。

    · 若任一原始账号行显式设置了 max_concurrent：取这些显式值中的最小值
      （既保留管理员给账号设的专属上限，又不会把两台的上限相加）；
    · 否则使用全局默认 default_max_concurrent（默认 2）。
    """
    vals = []
    for u in _members(account_key):
        try:
            row = conn.execute(
                "SELECT max_concurrent FROM users_meta WHERE user_id = ?", (u,)
            ).fetchone()
        except Exception:
            row = None
        if row is None:
            continue
        try:
            v = row["max_concurrent"]
        except Exception:
            try:
                v = row[0]
            except Exception:
                v = None
        if v is not None:
            try:
                vals.append(int(v))
            except Exception:
                pass
    if vals:
        return max(0, min(vals))
    try:
        return max(0, int(cfg.get("default_max_concurrent", DEFAULT_LIMIT) or DEFAULT_LIMIT))
    except Exception:
        return DEFAULT_LIMIT


# ==========================================
# 名额表操作
# ==========================================
def _purge_stale(conn, now: float):
    conn.execute(
        "DELETE FROM playback_slots WHERE disconnected_at IS NOT NULL AND disconnected_at <= ?",
        (now - GRACE_SECONDS,),
    )


def _slot_key(which, session_id, device_id) -> tuple:
    try:
        w = int(which)
    except Exception:
        w = 1
    d = str(device_id or "").strip()
    if d:
        return (w, "dev:" + d)
    return (w, "sid:" + str(session_id or ""))


def _active_rows(conn, account_key: str, now: float) -> list:
    rows = conn.execute(
        "SELECT * FROM playback_slots WHERE account_key = ?", (str(account_key),)
    ).fetchall()
    out = []
    for r in rows:
        disc = r["disconnected_at"]
        if disc is not None and float(disc) <= now - GRACE_SECONDS:
            continue
        out.append(r)
    return out


def _count_active(conn, account_key: str, now: float) -> int:
    rows = _active_rows(conn, account_key, now)
    return len({_slot_key(r["which"], r["session_id"], r["device_id"]) for r in rows})


def acquire_slot(which, session_id, uid, username="", device_id="", item_id="",
                 account_key="", now=None, limit=None) -> dict:
    """为一路播放申请名额。返回 {"allowed", "count", "limit", ...}。"""
    now = _now(now)
    sid = str(session_id or "").strip()
    uid = str(uid or "").strip()
    if not sid or not uid:
        return {"allowed": True, "count": 0, "limit": 0, "noop": True}
    acct = str(account_key or "").strip() or _canon(uid)
    with _LOCK:
        conn = _open()
        if conn is None:
            # 数据库暂不可用时不阻断播放（避免把线上播放全卡死），但记录日志
            logger.warning("[播放并发] 数据库不可用，跳过名额校验")
            return {"allowed": True, "count": 0, "limit": DEFAULT_LIMIT, "db_missing": True}
        try:
            _purge_stale(conn, now)
            lim = int(limit) if limit is not None else _limit_for(conn, acct)
            row = conn.execute(
                "SELECT * FROM playback_slots WHERE which = ? AND session_id = ?",
                (int(which), sid),
            ).fetchone()
            if row is not None:
                # 同一会话重复事件：只刷新，不重复占用
                conn.execute(
                    "UPDATE playback_slots SET account_key=?, user_id=?, username=?, device_id=?, "
                    "item_id=?, last_seen=?, disconnected_at=NULL WHERE which=? AND session_id=?",
                    (acct, uid, str(username or ""), str(device_id or ""),
                     str(item_id or ""), now, int(which), sid),
                )
                conn.commit()
                return {"allowed": True, "count": _count_active(conn, acct, now),
                        "limit": lim, "reused": True}
            rows = _active_rows(conn, acct, now)
            existing_keys = {
                _slot_key(r["which"], r["session_id"], r["device_id"]) for r in rows
            }
            my_key = _slot_key(which, sid, device_id)
            if my_key not in existing_keys:
                cur_count = len(existing_keys)
                if cur_count + 1 > lim:
                    return {"allowed": False, "count": cur_count, "limit": lim,
                            "reason": DENY_MESSAGE}
            # 插入新占位（同设备第二条会话 key 相同，合计只算一路，不重复占）
            conn.execute(
                "INSERT OR REPLACE INTO playback_slots "
                "(which, session_id, account_key, user_id, username, device_id, item_id, "
                " started_at, last_seen, disconnected_at) VALUES (?,?,?,?,?,?,?,?,?,NULL)",
                (int(which), sid, acct, uid, str(username or ""), str(device_id or ""),
                 str(item_id or ""), now, now),
            )
            conn.commit()
            count = len(existing_keys | {my_key})
            return {"allowed": True, "count": count, "limit": lim}
        finally:
            conn.close()


def release_slot(which, session_id, now=None) -> int:
    """正常结束 / 暂停：立即释放该会话名额。"""
    sid = str(session_id or "").strip()
    if not sid:
        return 0
    _DENIED.pop((int(which), sid), None)
    with _LOCK:
        conn = _open()
        if conn is None:
            return 0
        try:
            cur = conn.execute(
                "DELETE FROM playback_slots WHERE which = ? AND session_id = ?",
                (int(which), sid),
            )
            conn.commit()
            return int(cur.rowcount or 0)
        finally:
            conn.close()


def release_by_device(which, device_id, uid="", now=None) -> int:
    """stop 事件缺 session id 时的兜底释放（按设备/账号）。"""
    d = str(device_id or "").strip()
    u = str(uid or "").strip()
    if not d and not u:
        return 0
    with _LOCK:
        conn = _open()
        if conn is None:
            return 0
        try:
            _purge_stale(conn, _now(now))
            if d and u:
                cur = conn.execute(
                    "DELETE FROM playback_slots WHERE which = ? AND device_id = ? AND user_id = ?",
                    (int(which), d, u),
                )
            elif d:
                cur = conn.execute(
                    "DELETE FROM playback_slots WHERE which = ? AND device_id = ?",
                    (int(which), d),
                )
            else:
                cur = conn.execute(
                    "DELETE FROM playback_slots WHERE which = ? AND user_id = ?",
                    (int(which), u),
                )
            conn.commit()
            return int(cur.rowcount or 0)
        finally:
            conn.close()


def mark_disconnected(which, session_id, now=None) -> int:
    """会话从 Emby 会话列表消失：开始 10 分钟保留计时（幂等）。"""
    now = _now(now)
    sid = str(session_id or "").strip()
    if not sid:
        return 0
    with _LOCK:
        conn = _open()
        if conn is None:
            return 0
        try:
            cur = conn.execute(
                "UPDATE playback_slots SET disconnected_at = ? "
                "WHERE which = ? AND session_id = ? AND disconnected_at IS NULL",
                (now, int(which), sid),
            )
            conn.commit()
            return int(cur.rowcount or 0)
        finally:
            conn.close()


def active_count(uid, now=None, account_key="") -> dict:
    """查询某账号当前占用的合计名额（测试/调试用）。"""
    now = _now(now)
    acct = str(account_key or "").strip() or _canon(uid)
    with _LOCK:
        conn = _open()
        if conn is None:
            return {"account_key": acct, "count": 0, "limit": DEFAULT_LIMIT, "slots": []}
        try:
            _purge_stale(conn, now)
            rows = _active_rows(conn, acct, now)
            return {
                "account_key": acct,
                "count": _count_active(conn, acct, now),
                "limit": _limit_for(conn, acct),
                "slots": [dict(r) for r in rows],
            }
        finally:
            conn.close()


# ==========================================
# Emby 会话指令（停止 / 暂停 / 弹提示）
# ==========================================
def _raw_host_key(which):
    try:
        from app.core import emby_multi as _em
        return _em.raw_host_key(which)
    except Exception:
        return ("", "")


def _session_post(which, path: str, payload=None, timeout=3.0) -> bool:
    host, key = _raw_host_key(which)
    if not host or not key:
        return False
    url = f"{host}/emby{path}"
    try:
        res = requests.post(url, headers={"X-Emby-Token": key}, json=payload, timeout=timeout)
        return res.status_code in (200, 204)
    except Exception as e:
        logger.warning(f"[播放并发] 调用 Emby 失败 {path}: {e}")
        return False


def show_message(which, session_id, text: str = DENY_MESSAGE) -> bool:
    """向播放端弹提示（Emby DisplayMessage 指令）。"""
    sid = str(session_id or "").strip()
    if not sid:
        return False
    payload = {
        "Name": "DisplayMessage",
        "Arguments": {
            "Header": DENY_HEADER,
            "Text": text or DENY_MESSAGE,
            "TimeoutMs": "10000",
        },
    }
    return _session_post(which, f"/Sessions/{sid}/Command", payload=payload)


def pause_session(which, session_id) -> bool:
    sid = str(session_id or "").strip()
    if not sid:
        return False
    return _session_post(which, f"/Sessions/{sid}/Playing/Pause")


def stop_session(which, session_id) -> bool:
    sid = str(session_id or "").strip()
    if not sid:
        return False
    return _session_post(which, f"/Sessions/{sid}/Playing/Stop")


def _fetch_sessions(which, timeout=6.0):
    """拉取某台 Emby 的会话列表；失败/未配置返回 None（调用方据此不误判断开）。"""
    host, key = _raw_host_key(which)
    if not host or not key:
        return None
    try:
        r = requests.get(
            f"{host}/emby/Sessions?ActiveWithinSeconds=3600",
            headers={"X-Emby-Token": key}, timeout=timeout,
        )
        if r.status_code != 200:
            return None
        data = r.json()
        return data if isinstance(data, list) else None
    except Exception as e:
        logger.warning(f"[播放并发] 读取 {'追新' if str(which) == '2' else '常规'} Emby 会话失败: {e}")
        return None


# ==========================================
# Webhook 事件处理
# ==========================================
def _resolve_which(data) -> int:
    try:
        w = data.get("_Which")
        if w in (1, 2, "1", "2"):
            return 2 if int(w) == 2 else 1
    except Exception:
        pass
    try:
        from app.services.bot_service import _resolve_webhook_which
        return 2 if int(_resolve_webhook_which(data) or 1) == 2 else 1
    except Exception:
        return 1


def _extract_info(data: dict, which: int) -> dict:
    sess = data.get("Session") if isinstance(data.get("Session"), dict) else {}
    base = sess if sess else (data if isinstance(data, dict) else {})
    user = data.get("User") if isinstance(data.get("User"), dict) else {}
    sid = str(base.get("Id") or data.get("SessionId") or "").strip()
    uid = str(base.get("UserId") or user.get("Id") or data.get("UserId") or "").strip()
    uname = str(base.get("UserName") or user.get("Name") or data.get("UserName") or "").strip()
    device_id = str(base.get("DeviceId") or data.get("DeviceId") or "").strip()
    item = data.get("Item") if isinstance(data.get("Item"), dict) else {}
    if not item:
        item = base.get("NowPlayingItem") if isinstance(base.get("NowPlayingItem"), dict) else {}
    item_id = str(item.get("Id") or base.get("ItemId") or "").strip()
    media_type = str(item.get("MediaType") or "").strip().lower()
    ps = base.get("PlayState") if isinstance(base.get("PlayState"), dict) else {}
    paused = bool(ps.get("IsPaused"))
    return {
        "which": int(which),
        "session_id": sid,
        "uid": uid,
        "username": uname,
        "device_id": device_id,
        "item_id": item_id,
        "media_type": media_type,
        "paused": paused,
    }


def _is_denied_recent(which, sid, now: float) -> bool:
    key = (int(which), str(sid or ""))
    ts = _DENIED.get(key)
    if ts is None:
        return False
    if now - ts > DENIED_TTL:
        _DENIED.pop(key, None)
        return False
    return True


def _deny_one(which, sid, account, count=0, limit=0, username=""):
    """拒绝新增播放：弹提示并立即停止（不得启动）。"""
    _DENIED[(int(which), str(sid))] = time.time()
    try:
        show_message(which, sid, DENY_MESSAGE)
    except Exception:
        pass
    try:
        pause_session(which, sid)
    except Exception:
        pass
    try:
        stop_session(which, sid)
    except Exception:
        pass
    logger.info(
        f"[播放并发] 拒绝新播放 user={username or account} session={sid} "
        f"合计 {count}/{limit}：{DENY_MESSAGE}"
    )


def _sync_live_before_start(acct: str, which: int, sid: str, now: float):
    """启动前把该账号两台 Emby 的实时会话对齐进名额表（不含正在校验的这一路）。

    这样即使之前有 webhook 漏事件/刚部署名额表还没建立，也能按两账号**实时合计**
    判断新增这一路是否超限；同时不把待校验会话提前强制占位。
    短时间内同一账号的重复开始事件复用上一次对账结果，避免打爆 /Sessions。
    """
    try:
        last = _SYNC_AT.get(acct)
        if last is not None and now - last < 1.0:
            return None
    except Exception:
        pass
    s1 = _fetch_sessions(1)
    s2 = _fetch_sessions(2)
    sessions_map = {1: s1, 2: s2}
    if s1 is None and s2 is None:
        return None
    skip = {(int(which), str(sid))}
    with _LOCK:
        conn = _open()
        if conn is None:
            return sessions_map
        try:
            _purge_stale(conn, now)
            for w, ss in sessions_map.items():
                if ss is None:
                    continue
                _reconcile_instance(conn, int(w), ss, now, skip_keys=skip)
            conn.commit()
        finally:
            conn.close()
    _SYNC_AT[acct] = now
    return sessions_map


def _on_start(which, info: dict) -> dict:
    sid = info.get("session_id") or ""
    uid = info.get("uid") or ""
    if not sid or not uid:
        return {"action": "ignored", "reason": "missing session/user"}
    # 音乐等非视频音频不占「同时播放」名额（与风控口径一致）
    if (info.get("media_type") or "") == "audio":
        return {"action": "ignored", "reason": "audio"}
    acct = _canon(uid)
    if info.get("paused"):
        release_slot(which, sid)
        return {"action": "released", "reason": "paused"}
    now = time.time()
    live_map = _sync_live_before_start(acct, which, sid, now)
    res = acquire_slot(
        which, sid, uid, username=info.get("username") or "",
        device_id=info.get("device_id") or "", item_id=info.get("item_id") or "",
        account_key=acct, now=now,
    )
    if res.get("allowed"):
        _DENIED.pop((int(which), sid), None)
        return {"action": "allowed", **res}
    # 若对账后已经发现合计超过上限（例如本来就有 >2 路在播）：按超限规则踢出全部设备
    if int(res.get("count", 0) or 0) > int(res.get("limit", 0) or 0):
        try:
            out = scan_and_enforce(now=now, sessions_map=live_map) if live_map else scan_and_enforce(now=now)
            ent = (out or {}).get("enforced") or []
            if ent:
                return {"action": "enforced", "reason": DENY_MESSAGE, **res, "enforced": ent}
        except Exception as e:
            logger.warning(f"[播放并发] 超限处置异常: {e}")
    _deny_one(which, sid, acct, count=res.get("count", 0),
              limit=res.get("limit", 0), username=info.get("username") or "")
    return {"action": "denied", "reason": DENY_MESSAGE, **res}


def _on_stop(which, info: dict) -> dict:
    sid = info.get("session_id") or ""
    if sid:
        n = release_slot(which, sid)
    else:
        n = release_by_device(which, info.get("device_id") or "", info.get("uid") or "")
    return {"action": "released", "released": n}


def _on_pause(which, info: dict) -> dict:
    sid = info.get("session_id") or ""
    if sid:
        n = release_slot(which, sid)
    else:
        n = release_by_device(which, info.get("device_id") or "", info.get("uid") or "")
    return {"action": "released", "reason": "paused", "released": n}


def handle_webhook_event(event, data) -> dict:
    """处理 Emby webhook 播放事件（在 webhook 路由里同步调用，尽量快）。"""
    try:
        ev = re.sub(r"[^a-z0-9]", "", str(event or "").lower())
        if not ev or not isinstance(data, dict):
            return {"action": "ignored"}
        if not any(k in ev for k in ("playback", "session")):
            return {"action": "ignored"}
        which = _resolve_which(data)
        info = _extract_info(data, which)
        # 恢复播放按「新增播放」校验
        if "unpause" in ev or "resume" in ev:
            return _on_start(which, info)
        if "pause" in ev:
            return _on_pause(which, info)
        if "start" in ev:
            return _on_start(which, info)
        if "stop" in ev or "end" in ev:
            return _on_stop(which, info)
        return {"action": "ignored"}
    except Exception as e:
        logger.warning(f"[播放并发] 处理 webhook 事件异常: {type(e).__name__}: {e}")
        return {"action": "error", "error": str(e)}


# ==========================================
# 会话对账 / 超限处置
# ==========================================
def _session_state(s: dict) -> str:
    """返回 playing / paused / idle。暂停与空闲都不占并发名额。"""
    item = s.get("NowPlayingItem") or {}
    if not item:
        return "idle"
    if str(item.get("MediaType") or "").strip().lower() == "audio":
        return "idle"
    ps = s.get("PlayState") or {}
    if ps.get("IsPaused"):
        return "paused"
    return "playing"


def _reconcile_instance(conn, which: int, sessions: list, now: float, skip_keys=None):
    live = {}
    for s in sessions or []:
        if not isinstance(s, dict):
            continue
        sid = str(s.get("Id") or "").strip()
        if sid:
            live[sid] = s
    rows = {
        str(r["session_id"]): r
        for r in conn.execute(
            "SELECT * FROM playback_slots WHERE which = ?", (int(which),)
        ).fetchall()
    }
    for sid, s in live.items():
        if skip_keys and (int(which), sid) in skip_keys:
            # 启动前对账时跳过正在校验的这一路，避免它被提前强制占位绕过限额校验
            continue
        state = _session_state(s)
        uid = str(s.get("UserId") or "").strip()
        if state != "playing" or not uid:
            # 正常结束 / 暂停 / 非视频：立即释放
            if sid in rows:
                conn.execute(
                    "DELETE FROM playback_slots WHERE which = ? AND session_id = ?",
                    (int(which), sid),
                )
            _DENIED.pop((int(which), sid), None)
            continue
        if _is_denied_recent(which, sid, now):
            # 刚被拒绝的会话（已发过停止指令）短时忽略，等 Emby 把会话停掉
            continue
        acct = _canon(uid)
        item = s.get("NowPlayingItem") or {}
        device_id = str(s.get("DeviceId") or "").strip()
        username = str(s.get("UserName") or "").strip()
        item_id = str(item.get("Id") or "").strip()
        if sid in rows:
            conn.execute(
                "UPDATE playback_slots SET account_key=?, user_id=?, username=?, device_id=?, "
                "item_id=?, last_seen=?, disconnected_at=NULL WHERE which=? AND session_id=?",
                (acct, uid, username, device_id, item_id, now, int(which), sid),
            )
        else:
            conn.execute(
                "INSERT OR REPLACE INTO playback_slots "
                "(which, session_id, account_key, user_id, username, device_id, item_id, "
                " started_at, last_seen, disconnected_at) VALUES (?,?,?,?,?,?,?,?,?,NULL)",
                (int(which), sid, acct, uid, username, device_id, item_id, now, now),
            )
    # 会话从列表中消失：正常标记 10 分钟断开计时；若上次见到已超过 10 分钟（如进程重启），直接释放
    for sid, r in rows.items():
        if sid in live:
            continue
        if r["disconnected_at"] is not None:
            continue
        try:
            ls = float(r["last_seen"] or 0)
        except Exception:
            ls = 0.0
        if ls and now - ls > GRACE_SECONDS:
            conn.execute(
                "DELETE FROM playback_slots WHERE which = ? AND session_id = ?",
                (int(which), sid),
            )
            continue
        conn.execute(
            "UPDATE playback_slots SET disconnected_at = ? "
            "WHERE which = ? AND session_id = ?",
            (now, int(which), sid),
        )


def _enforce_account(conn, account: str, count: int, limit: int,
                     sessions_map: dict, now: float) -> dict:
    """合计超限：立即踢出全部设备 + 暂停所有播放 + 展示「超出并发限制」。"""
    members = set(_members(account))
    targets = {}
    for w, sessions in (sessions_map or {}).items():
        for s in sessions or []:
            if not isinstance(s, dict):
                continue
            uid = str(s.get("UserId") or "").strip()
            if not uid:
                continue
            if uid not in members and _canon(uid) != account:
                continue
            sid = str(s.get("Id") or "").strip()
            if not sid:
                continue
            targets[(int(w), sid)] = (uid, str(s.get("UserName") or "").strip())
    # 某台 Emby 拉取失败时，名额表里仍占位的会话也要踢掉
    for r in _active_rows(conn, account, now):
        key = (int(r["which"]), str(r["session_id"]))
        targets.setdefault(key, (str(r["user_id"] or ""), str(r["username"] or "")))
    username = next((u for _uid, u in targets.values() if u), "") or account
    messaged = paused = kicked = 0
    for (w, sid), (_u, _n) in targets.items():
        try:
            if show_message(w, sid, DENY_MESSAGE):
                messaged += 1
        except Exception:
            pass
        try:
            if pause_session(w, sid):
                paused += 1
        except Exception:
            pass
        try:
            if stop_session(w, sid):
                kicked += 1
        except Exception:
            pass
    # 清空该账号所有占位，让被踢后重新开始按新状态重新计数
    conn.execute("DELETE FROM playback_slots WHERE account_key = ?", (str(account),))
    # 立刻提交释放写锁：上面的踢人/暂停都是 HTTP 调用（最坏十几秒），
    # 期间若一直挂着未提交事务，全站其它写入（bot 绑定/资料刷新等）会报
    # "database is locked" 并卡到超时。
    try:
        conn.commit()
    except Exception:
        pass
    for key in targets:
        _DENIED.pop(key, None)
    # 同一账号短时冷却，避免 Emby 会话尚未消失导致重复踢/刷日志
    _ENFORCE_LAST[str(account)] = now
    try:
        from app.services.risk_service import log_risk_action
        log_risk_action(
            account, username, "kick",
            f"并发超过上限（合计 {count} / 上限 {limit}）：已踢出全部设备并暂停播放",
        )
    except Exception:
        pass
    logger.warning(
        f"[播放并发] 账号 {username or account} 合计 {count}/{limit} 超限："
        f"踢出 {kicked} 路、暂停 {paused} 路、提示 {messaged} 个设备"
    )
    return {
        "action": "enforce", "account": account, "username": username,
        "count": count, "limit": limit, "kicked": kicked,
        "paused": paused, "messaged": messaged,
    }


def scan_and_enforce(now=None, sessions_map=None) -> dict:
    """对账两台 Emby 会话并处置超限账号。

    sessions_map: {1: [...] | None, 2: [...] | None}；None 表示该台拉取失败/未配置，
    本轮跳过该台对账（不误判会话断开）。
    """
    now = _now(now)
    if not _SCAN_LOCK.acquire(False):
        return {"action": "busy", "enforced": []}
    try:
        if sessions_map is None:
            w1 = _fetch_sessions(1)
            w2 = _fetch_sessions(2)   # 未配置追新时 raw_host_key 为空，快速返回 None
            sessions_map = {1: w1, 2: w2}
        with _LOCK:
            conn = _open()
            if conn is None:
                return {"action": "no_db", "enforced": []}
            try:
                _purge_stale(conn, now)
                for w, sessions in (sessions_map or {}).items():
                    if sessions is None:
                        continue
                    _reconcile_instance(conn, int(w), sessions, now)
                # 对账写入先提交释放写锁，再做下面可能很慢的踢人 HTTP 调用
                try:
                    conn.commit()
                except Exception:
                    pass
                # 重新读取各账号合计名额
                all_rows = conn.execute(
                    "SELECT * FROM playback_slots"
                ).fetchall()
                by_acct = {}
                for r in all_rows:
                    disc = r["disconnected_at"]
                    if disc is not None and float(disc) <= now - GRACE_SECONDS:
                        continue
                    by_acct.setdefault(str(r["account_key"]), []).append(r)
                enforced = []
                clean_map = {}
                for w, sessions in (sessions_map or {}).items():
                    if sessions is not None:
                        clean_map[int(w)] = sessions
                for acct, rows in by_acct.items():
                    count = len({
                        _slot_key(r["which"], r["session_id"], r["device_id"])
                        for r in rows
                    })
                    limit = _limit_for(conn, acct)
                    if count > limit:
                        last = _ENFORCE_LAST.get(acct)
                        if last is not None and now - last < ENFORCE_COOLDOWN:
                            continue
                        res = _enforce_account(conn, acct, count, limit, clean_map, now)
                        enforced.append(res)
                conn.commit()
                # 清理过期的冷却/拒绝记忆
                if len(_ENFORCE_LAST) > 500:
                    for k in [k for k, v in _ENFORCE_LAST.items() if now - v > 3600]:
                        _ENFORCE_LAST.pop(k, None)
                if len(_DENIED) > 500:
                    for k in [k for k, v in _DENIED.items() if now - v > DENIED_TTL]:
                        _DENIED.pop(k, None)
                return {"action": "ok", "enforced": enforced}
            finally:
                conn.close()
    finally:
        _SCAN_LOCK.release()


def start_monitor(interval: float = 20.0):
    """兜底轮询线程：webhook 漏事件/超限状态也能在数秒内被处置。

    间隔从 5s 放宽到 20s：/Sessions 每次要 Emby 序列化 500KB+，常规台弱机
    5s 一轮会让 Emby 常年处于高负载、反而拖慢所有 bot 命令；实时性靠 webhook，
    周期扫描只做兜底（webhook 正常时占位表已实时更新）。
    """
    global _MONITOR_STARTED
    if _MONITOR_STARTED:
        return
    _MONITOR_STARTED = True

    def _loop():
        time.sleep(2.0)
        while True:
            try:
                scan_and_enforce()
            except Exception as e:
                logger.warning(f"[播放并发] 周期扫描异常: {type(e).__name__}: {e}")
            time.sleep(max(1.0, float(interval or 10.0)))

    threading.Thread(target=_loop, daemon=True, name="PlaybackGuardThread").start()
    logger.info("▶️ [播放并发] 全局并发守卫已启动（同账号双端合计限额）")
