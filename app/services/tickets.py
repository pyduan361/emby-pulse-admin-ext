"""用户工单（Bot 端 / 面板端共用）。

- 会员在 Telegram Bot 的 /start 面板点「工单」，或登录面板后在「菜单 → 工单反馈」提交；
- 两个入口共用 support_tickets 表，同一套编号、状态与管理员处理页面；
- 任一入口提交成功后都推送到管理员 Telegram（管理员 bot），并附面板处理页直达按钮。
"""
import datetime
import html
import logging

import requests

from app.core.config import cfg
from app.core.database import DB_PATH, query_db

logger = logging.getLogger("uvicorn")

TICKET_CATEGORIES = ["账号问题", "播放问题", "求片问题", "茉莉币/签到", "其他"]
STATUS_MAP = {0: "待处理", 1: "处理中", 2: "已解决", 3: "已忽略"}
STATUS_ACTION = {"process": 1, "done": 2, "reject": 3}
MAX_CONTENT = 1000
_SCHEMA_READY = False


def _e(s) -> str:
    return html.escape(str(s or ""), quote=False)


def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def ensure_schema():
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return
    import sqlite3
    conn = sqlite3.connect(DB_PATH, timeout=15)
    try:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS support_tickets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT DEFAULT '',
                username TEXT DEFAULT '',
                tg_chat_id TEXT DEFAULT '',
                source TEXT DEFAULT 'panel',
                category TEXT DEFAULT '其他',
                content TEXT DEFAULT '',
                status INTEGER DEFAULT 0,
                admin_reply TEXT DEFAULT '',
                created_at TEXT DEFAULT '',
                updated_at TEXT DEFAULT ''
            )"""
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_support_tickets_user ON support_tickets(user_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_support_tickets_status ON support_tickets(status)")
        conn.commit()
        _SCHEMA_READY = True
    except Exception as e:
        logger.warning(f"[工单] 初始化表失败: {e}")
    finally:
        conn.close()


def _row_dict(row) -> dict:
    if row is None:
        return {}
    try:
        return dict(row)
    except Exception:
        return {}


def create_ticket(user_id="", username="", content="", category="其他", source="panel", tg_chat_id="") -> dict:
    ensure_schema()
    text = " ".join(str(content or "").split()).strip()
    if not text:
        raise ValueError("请填写问题描述")
    if len(text) > MAX_CONTENT:
        text = text[:MAX_CONTENT]
    cat = str(category or "其他").strip()
    if cat not in TICKET_CATEGORIES:
        cat = "其他"
    src = "bot" if str(source or "").strip().lower() == "bot" else "panel"
    now = _now()
    import sqlite3
    conn = sqlite3.connect(DB_PATH, timeout=15)
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO support_tickets (user_id, username, tg_chat_id, source, category, content, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)",
            (str(user_id or ""), str(username or ""), str(tg_chat_id or ""), src, cat, text, now, now),
        )
        conn.commit()
        tid = cur.lastrowid
    finally:
        conn.close()
    return get_ticket(tid) or {"id": tid, "user_id": user_id, "username": username, "source": src,
                               "category": cat, "content": text, "status": 0,
                               "created_at": now, "updated_at": now}


def get_ticket(tid) -> dict:
    try:
        row = query_db("SELECT * FROM support_tickets WHERE id = ?", (int(tid),), one=True)
        return _row_dict(row)
    except Exception:
        return {}


def list_user_tickets(user_id="", username="", limit=50) -> list:
    ensure_schema()
    out = []
    try:
        if str(user_id or "").strip():
            rows = query_db(
                "SELECT * FROM support_tickets WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                (str(user_id), int(limit)),
            )
        elif str(username or "").strip():
            rows = query_db(
                "SELECT * FROM support_tickets WHERE username = ? ORDER BY id DESC LIMIT ?",
                (str(username), int(limit)),
            )
        else:
            rows = []
        out = [_row_dict(r) for r in (rows or [])]
    except Exception as e:
        logger.warning(f"[工单] 读取我的工单失败: {e}")
    return out


def list_all_tickets(status=None, limit=200) -> list:
    ensure_schema()
    try:
        if status is None or str(status) == "" or str(status) == "all":
            rows = query_db("SELECT * FROM support_tickets ORDER BY status ASC, id DESC LIMIT ?", (int(limit),))
        else:
            rows = query_db(
                "SELECT * FROM support_tickets WHERE status = ? ORDER BY id DESC LIMIT ?",
                (int(status), int(limit)),
            )
        return [_row_dict(r) for r in (rows or [])]
    except Exception as e:
        logger.warning(f"[工单] 读取工单列表失败: {e}")
        return []


def update_ticket(tid, action, reply=None) -> bool:
    ensure_schema()
    if str(action) == "delete":
        return _delete(tid)
    st = STATUS_ACTION.get(str(action))
    if st is None:
        return False
    if reply is not None:
        return _exec(
            "UPDATE support_tickets SET status = ?, admin_reply = ?, updated_at = ? WHERE id = ?",
            (st, str(reply or "")[:500], _now(), int(tid)),
        )
    return _exec(
        "UPDATE support_tickets SET status = ?, updated_at = ? WHERE id = ?",
        (st, _now(), int(tid)),
    )


def _delete(tid) -> bool:
    """删除指定工单；仅当确实删到行时返回 True。"""
    import sqlite3
    conn = sqlite3.connect(DB_PATH, timeout=15)
    try:
        cur = conn.execute("DELETE FROM support_tickets WHERE id = ?", (int(tid),))
        conn.commit()
        return (cur.rowcount or 0) > 0
    except Exception as e:
        conn.rollback()
        logger.warning(f"[工单] 删除失败: {e}")
        return False
    finally:
        conn.close()


def _exec(sql, params) -> bool:
    import sqlite3
    conn = sqlite3.connect(DB_PATH, timeout=15)
    try:
        conn.execute(sql, params)
        conn.commit()
        return True
    except Exception as e:
        conn.rollback()
        logger.warning(f"[工单] 更新失败: {e}")
        return False
    finally:
        conn.close()


def _admin_ids() -> list:
    try:
        from app.services.bot_admin import admin_ids
        return admin_ids()
    except Exception:
        raw = str(cfg.get("tg_chat_id", "") or "")
        return [c.strip() for c in raw.replace("，", ",").split(",") if c.strip()]


def _admin_web_url() -> str:
    try:
        return str(cfg.get("pulse_url") or cfg.get("panel_url") or "").strip().rstrip("/")
    except Exception:
        return ""


def format_admin_message(t: dict) -> str:
    src_label = "🤖 Bot 用户端" if t.get("source") == "bot" else "🖥 网页面板"
    who = _e(t.get("username") or "未绑定用户")
    uid = str(t.get("user_id") or "").strip()
    tg = str(t.get("tg_chat_id") or "").strip()
    who_line = f"👤 用户：<b>{who}</b>"
    if uid:
        who_line += f"（UID <code>{_e(uid)}</code>）"
    if tg:
        who_line += f" · TG <code>{_e(tg)}</code>"
    return (
        "🎫 <b>收到新工单</b>\n"
        "━━━━━━━━━━━━━━\n"
        f"🆔 工单：<b>#TK{t.get('id')}</b>\n"
        f"📍 来源：{src_label}\n"
        f"{who_line}\n"
        f"🏷 类型：{_e(t.get('category') or '其他')}\n"
        f"🕐 时间：{_e(t.get('created_at') or '')}\n\n"
        f"📝 内容：\n{_e(t.get('content') or '')}"
    )


def notify_ticket_admins(t: dict) -> dict:
    """把新工单推送到管理员 Telegram bot（运营 bot）。返回 {sent, failed, skipped}。

    绝不使用 tg_bot_token（会员命令用的 @moli_pulse_bot）：管理员通知发到那里
    等于混进用户机器人。没配 channel_bot_token 就只留日志，不回落主 bot。
    """
    result = {"sent": 0, "failed": 0, "skipped": 0}
    token = str(cfg.get("channel_bot_token") or "").strip()
    admins = list(dict.fromkeys(_admin_ids()))
    if not admins:
        result["skipped"] = 1
        return result
    if not token:
        logger.warning("[工单] 未配置 channel_bot_token（运营 bot），新工单未推送管理员（不会发到用户 bot）")
        result["failed"] = len(admins)
        return result
    text = format_admin_message(t)
    web = _admin_web_url()
    # Bot 内直接处理优先，面板按钮作为补充；两个按钮同一行放不下就分两行
    action_row = [{"text": "🛠 在 Bot 处理", "callback_data": f"tkt_view:{int(t.get('id') or 0)}"}]
    if web:
        action_row.append({"text": "💻 面板处理", "url": f"{web}/tickets_admin"})
    kb = {"inline_keyboard": [action_row]}
    for aid in admins:
        body = {"chat_id": str(aid), "text": text, "parse_mode": "HTML",
                "disable_web_page_preview": True}
        if kb:
            body["reply_markup"] = kb
        try:
            r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", json=body, timeout=10)
            data = r.json() if r.content else {}
            if r.status_code == 200 and data.get("ok"):
                result["sent"] += 1
            else:
                result["failed"] += 1
                logger.warning(f"[工单] 管理员通知失败 admin={aid}: {data.get('description') or r.status_code}")
        except Exception as e:
            result["failed"] += 1
            logger.warning(f"[工单] 管理员通知异常 admin={aid}: {e}")
    return result
