"""弱密码绑定宽限管控。

新用户用弱密码 /bind 时：
- 允许绑定成功，不拦人进门；
- 记一条 weak_pw_guard（pending + 截止时间 = 现在 + 3 天）；
- 绑定回复里立刻给出「3 天内改成强密码」的提醒；
- 期间每天提醒一次（私聊 + 站内通知）；
- 到期仍未改（没有走面板改密、/resetpw、管理员重置等改强密码路径）=>
  由后台守护线程调用 admin_ops.disable_weak_password 自动封禁该账号，并记录审计。
- 一旦通过任意改密路径改成强密码，状态标记 cleared，不再提醒也不会封禁；
  全程没有弱密码记录的强密码用户完全不受影响。
"""

from __future__ import annotations

import datetime
import html
import logging

from app.core.config import cfg
from app.core.database import query_db, add_sys_notification
from app.core.password_policy import describe_rules

logger = logging.getLogger("uvicorn")

GUARD_TABLE = "weak_pw_guard"
DEFAULT_GRAYS_DAYS = 3


# ==============================================================
# 时间与配置
# ==============================================================

def _fmt_dt(dt) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _beijing_now():
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(hours=8)


def _now_str() -> str:
    return _fmt_dt(_beijing_now())


def _parse(ts: str):
    s = str(ts or "").strip()
    if len(s) >= 19:
        s = s[:19]
    elif len(s) == 16:
        s = s + ":00"
    elif len(s) == 10:
        s = s + " 00:00:00"
    return datetime.datetime.strptime(s, "%Y-%m-%d %H:%M:%S")


def grace_days() -> int:
    """弱密码允许修改的宽限天数（默认 3 天），配置项 weak_pw_grace_days。"""
    try:
        n = int(cfg.get("weak_pw_grace_days", DEFAULT_GRAYS_DAYS) or DEFAULT_GRAYS_DAYS)
    except Exception:
        n = DEFAULT_GRAYS_DAYS
    return max(1, n)


def auto_ban_enabled() -> bool:
    """自动封禁权限开关：weak_pw_auto_ban，默认开启。"""
    v = cfg.get("weak_pw_auto_ban", True)
    if v is True or v is False:
        return v
    if v is None:
        return True
    return str(v).strip().lower() not in ("0", "false", "off", "no", "")


def _deadline_from(now_s: str, days: int) -> str:
    try:
        base = _parse(now_s)
    except Exception:
        base = _beijing_now()
    return _fmt_dt(base + datetime.timedelta(days=days))


def deadline_passed(dead_at: str, now_s: str = None) -> bool:
    """是否已过截止时间。能解析就按时间比，解析失败退回同格式字符串比。"""
    now_s = now_s or _now_str()
    try:
        d = _parse(dead_at)
        n = _parse(now_s)
        return (d - n).total_seconds() <= 0
    except Exception:
        return str(dead_at or "")[:19] <= str(now_s or "")[:19]


def days_left(dead_at: str, now_s: str = None) -> int:
    now_s = now_s or _now_str()
    try:
        d = _parse(dead_at)
        n = _parse(now_s)
        secs = (d - n).total_seconds()
        if secs <= 0:
            return 0
        return int((secs + 86399) // 86400)
    except Exception:
        return 0


# ==============================================================
# 表与读写
# ==============================================================

def ensure_guard_schema() -> None:
    try:
        import sqlite3
        from app.core.database import DB_PATH
        conn = sqlite3.connect(DB_PATH, timeout=15)
        conn.execute(
            f"""CREATE TABLE IF NOT EXISTS {GUARD_TABLE} (
                user_id TEXT PRIMARY KEY,
                username TEXT,
                chat_id TEXT,
                detected_at TEXT,
                dead_at TEXT,
                status TEXT DEFAULT 'pending',
                notified INTEGER DEFAULT 0,
                reminded_at TEXT,
                banned_at TEXT,
                updated_at TEXT
            )"""
        )
        try:
            conn.execute(f"CREATE INDEX IF NOT EXISTS idx_weak_status ON {GUARD_TABLE}(status)")
        except Exception:
            pass
        conn.commit()
        conn.close()
    except Exception as e:
        logger.warning(f"[弱密码管控] 表初始化失败: {e}")


def _as_dict(row):
    """query_db 在线上返回 sqlite3.Row，测试里返回 dict：统一转成 dict 再取字段。"""
    if row is None:
        return None
    try:
        return dict(row)
    except Exception:
        return row


def _db_get(uid: str):
    try:
        return _as_dict(query_db(f"SELECT * FROM {GUARD_TABLE} WHERE user_id = ?", (str(uid),), one=True))
    except Exception as e:
        logger.warning(f"[弱密码管控] 读取 {uid} 失败: {e}")
        return None


def _db_list_pending() -> list:
    try:
        rows = query_db(f"SELECT * FROM {GUARD_TABLE} WHERE status = 'pending'") or []
        return [_as_dict(r) for r in rows]
    except Exception as e:
        logger.warning(f"[弱密码管控] 读取待办列表失败: {e}")
        return []


def _db_save(rec: dict) -> None:
    query_db(
        f"""INSERT INTO {GUARD_TABLE}
            (user_id, username, chat_id, detected_at, dead_at, status,
             notified, reminded_at, banned_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username=excluded.username, chat_id=excluded.chat_id,
                detected_at=excluded.detected_at, dead_at=excluded.dead_at,
                status=excluded.status, notified=excluded.notified,
                reminded_at=excluded.reminded_at, banned_at=excluded.banned_at,
                updated_at=excluded.updated_at""",
        (
            str(rec.get("user_id") or ""),
            str(rec.get("username") or ""),
            str(rec.get("chat_id") or ""),
            str(rec.get("detected_at") or ""),
            str(rec.get("dead_at") or ""),
            str(rec.get("status") or "pending"),
            int(rec.get("notified") or 0),
            str(rec.get("reminded_at") or ""),
            str(rec.get("banned_at") or ""),
            str(rec.get("updated_at") or ""),
        ),
    )


# ==============================================================
# 记录 / 清除
# ==============================================================

def get_guard(uid: str):
    row = _db_get(uid)
    return dict(row) if row else None


def record_weak_binding(user_id: str, username: str, chat_id: str = "",
                        now: str = None, why: str = "") -> dict:
    """记下这条弱密码绑定。已有 pending 记录时保留原截止时间（不因重绑续期）。"""
    ensure_guard_schema()
    uid = str(user_id or "").strip()
    now_s = now or _now_str()
    old = _db_get(uid)
    if old and str(old.get("status") or "") == "pending":
        rec = dict(old)
        rec["username"] = str(username or rec.get("username") or "")
        rec["chat_id"] = str(chat_id or rec.get("chat_id") or "")
        rec["updated_at"] = now_s
        _db_save(rec)
        return rec

    rec = {
        "user_id": uid,
        "username": str(username or ""),
        "chat_id": str(chat_id or ""),
        "detected_at": now_s,
        "dead_at": _deadline_from(now_s, grace_days()),
        "status": "pending",
        "notified": 1,               # 绑定回复里已当面提醒
        "reminded_at": now_s,        # 当天不重复提醒
        "banned_at": "",
        "updated_at": now_s,
    }
    _db_save(rec)
    return rec


def clear_weak(user_id: str, reason: str = "") -> bool:
    """已改成强密码 / 强密码重新绑定：清掉待办，不再提醒与封禁。"""
    uid = str(user_id or "").strip()
    if not uid:
        return False
    try:
        row = _db_get(uid)
    except Exception:
        return False
    if not row:
        return False
    if str(row.get("status") or "") not in ("pending", "banned"):
        return False
    rec = dict(row)
    rec["status"] = "cleared"
    rec["updated_at"] = _now_str()
    try:
        _db_save(rec)
    except Exception as e:
        logger.warning(f"[弱密码管控] 清除 {uid} 标记失败: {e}")
        return False
    return True


# ==============================================================
# 文案与通知
# ==============================================================

def _e(s) -> str:
    return html.escape(str(s or ""), quote=False)


def warning_text(rec: dict, why: str = "") -> str:
    name = _e((rec or {}).get("username") or "")
    dead = str((rec or {}).get("dead_at") or "")[:16]
    n = grace_days()
    why_t = _e(why)
    return (
        "⚠️ <b>当前密码强度不足</b>\n"
        + (f"原因：{why_t}\n" if why_t else "")
        + f"\n账号 <b>{name}</b> 已<b>绑定成功</b>，现在可以正常使用。\n\n"
        + f"⏰ 请在 <b>{n} 天内</b>（截止 <b>{dead}</b>）改成强密码：\n"
        + "• 改密：私聊 Bot 发 <code>/start</code> → 点「👤 个人中心」→「🔑 改密码」"
          "（主菜单「🔐 修改密码」同样可以）\n"
        + "• 忘记旧密码：<code>/safecode set 当前密码 安全码</code> 后发 "
          "<code>/resetpw 安全码 新密码</code>\n"
        + "• 也可以让管理员帮你重置密码\n\n"
        + f"逾期仍未修改，系统将<b>自动封禁该账号</b>。\n\n"
        + f"<b>强密码要求</b>\n{describe_rules()}"
    )


def remint_text(rec: dict) -> str:
    name = _e((rec or {}).get("username") or "")
    dead = str((rec or {}).get("dead_at") or "")[:16]
    left = days_left(str((rec or {}).get("dead_at") or ""))
    return (
        "⏰ <b>弱密码修改提醒</b>\n\n"
        f"账号 <b>{name}</b> 仍在使用弱密码，"
        f"请在 <b>{dead}</b> 前（约剩 <b>{left}</b> 天）改成强密码。\n\n"
        "改密：私聊 Bot 发 <code>/start</code> → 点「👤 个人中心」→「🔑 改密码」\n\n"
        "逾期未改将被<b>自动封禁</b>。"
    )


def banned_text(rec: dict) -> str:
    name = _e((rec or {}).get("username") or "")
    n = grace_days()
    return (
        "⛔ <b>账号已被自动封禁</b>\n\n"
        f"账号 <b>{name}</b> 使用弱密码绑定已满 {n} 天仍未改成强密码，"
        "系统已按规则自动封禁该账号。\n\n"
        "请把密码改成强密码后<b>联系管理员解封</b>。"
    )


def _send_private(chat_id, text: str) -> bool:
    cid = str(chat_id or "").strip()
    if not cid:
        return False
    try:
        from app.services.bot_service import bot
        return bool(bot.send_private(cid, text))
    except Exception as e:
        logger.warning(f"[弱密码管控] 私聊提醒 {cid} 失败: {e}")
        return False


def _notify_admins(text: str) -> int:
    sent = 0
    try:
        from app.services.bot_admin import admin_ids
        from app.services.bot_service import bot
        for aid in admin_ids():
            try:
                bot.send_message(aid, text, platform="tg")
                sent += 1
            except Exception:
                pass
    except Exception as e:
        logger.warning(f"[弱密码管控] 通知管理员失败: {e}")
    return sent


# ==============================================================
# 每日提醒
# ==============================================================

def remind_pending(now: str = None) -> int:
    """给还没到期的弱密码绑定发每日提醒（同一自然日只发一次）。"""
    now_s = now or _now_str()
    today = now_s[:10]
    n = 0
    for row in _db_list_pending():
        rec = dict(row)
        uid = str(rec.get("user_id") or "")
        if not uid:
            continue
        if deadline_passed(str(rec.get("dead_at") or ""), now_s):
            continue  # 到期的交给 enforce_expired
        if str(rec.get("reminded_at") or "")[:10] == today:
            continue
        text = remint_text(rec)
        sent = _send_private(rec.get("chat_id"), text)
        try:
            add_sys_notification(
                "weak_pw", "弱密码修改提醒",
                f"账号 {rec.get('username') or ''} 需在 {str(rec.get('dead_at') or '')[:16]} 前改成强密码，"
                "逾期将自动封禁。",
                "/me", uid,
            )
        except Exception:
            pass
        rec["reminded_at"] = now_s
        rec["updated_at"] = now_s
        try:
            _db_save(rec)
        except Exception as e:
            logger.warning(f"[弱密码管控] 记录提醒时间失败 {uid}: {e}")
            continue
        n += 1
        if sent:
            logger.info(f"[弱密码管控] 已提醒 {uid} 修改强密码")
    return n


# ==============================================================
# 到期自动封禁
# ==============================================================

def enforce_expired(now: str = None) -> list:
    """扫描过期的弱密码绑定并执行自动封禁。返回本次处理结果列表。"""
    if not auto_ban_enabled():
        return []
    now_s = now or _now_str()
    results = []
    for row in _db_list_pending():
        rec = dict(row)
        uid = str(rec.get("user_id") or "").strip()
        if not uid:
            continue
        dead = str(rec.get("dead_at") or "")
        if not deadline_passed(dead, now_s):
            continue
        try:
            from app.services import admin_ops
            res = admin_ops.disable_weak_password(
                uid, rec.get("username") or "", dead,
            )
        except Exception as e:
            # 读取/写入策略失败（如 API Key 权限异常）：保持 pending，下轮再试
            logger.warning(f"[弱密码管控] 自动封禁 {uid} 失败，稍后重试: {e}")
            continue
        if not res or not res.get("disabled"):
            # 管理员账号不自动封禁，标 skipped 不再重扫
            rec["status"] = "skipped"
            rec["updated_at"] = now_s
            try:
                _db_save(rec)
            except Exception:
                pass
            results.append({"user_id": uid, "status": "skipped",
                            "reason": (res or {}).get("skipped") or "skipped"})
            continue
        rec["status"] = "banned"
        rec["banned_at"] = now_s
        rec["updated_at"] = now_s
        try:
            _db_save(rec)
        except Exception as e:
            logger.warning(f"[弱密码管控] 记录封禁状态失败 {uid}: {e}")
        try:
            add_sys_notification(
                "weak_pw", "账号已自动封禁",
                f"账号 {rec.get('username') or ''} 弱密码超期未改，已自动封禁。",
                "", uid,
            )
        except Exception:
            pass
        try:
            _send_private(rec.get("chat_id"), banned_text(rec))
        except Exception:
            pass
        try:
            _notify_admins(
                f"⛔ <b>弱密码超期自动封禁</b>\n\n"
                f"账号：<b>{_e(rec.get('username') or uid)}</b>\n"
                f"绑定时间：{str(rec.get('detected_at') or '')[:19]}\n"
                f"截止时间：{dead[:19]}\n"
                f"已自动停用，审计动作：auto_disable_weak_pw"
            )
        except Exception:
            pass
        results.append({"user_id": uid, "status": "banned"})
        logger.info(f"[弱密码管控] 已自动封禁 {uid}（弱密码超期）")
    return results
