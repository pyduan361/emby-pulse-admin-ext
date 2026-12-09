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
import html
import json
import logging
import math
import os
import random
import sqlite3
import threading
import time
import traceback

import requests

from app.core.config import cfg
from app.core.database import DB_PATH, query_db
from app.core.password_policy import check_password, describe_rules

logger = logging.getLogger("uvicorn")

BIND_TABLE = "tg_bindings"
REBIND_TABLE = "rebind_requests"


# ==============================================================
# 绑定表
# ==============================================================

def ensure_bind_schema() -> None:
    """建绑定表。user_id 上加索引，反查用。"""
    try:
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
        conn.commit()
        conn.close()
    except Exception as e:
        logger.error(f"[用户命令] 绑定表初始化失败: {e}")


def _now() -> str:
    return (datetime.datetime.utcnow() + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")

def get_binding(cid):
    ensure_bind_schema()
    try:
        return query_db(f"SELECT * FROM {BIND_TABLE} WHERE chat_id = ?", (str(cid),), one=True)
    except Exception:
        return None


def _save_binding(cid, user_id, username) -> None:
    ensure_bind_schema()
    conn = sqlite3.connect(DB_PATH, timeout=15)
    c = conn.cursor()
    c.execute(
        f"""INSERT INTO {BIND_TABLE} (chat_id, user_id, username, bound_at, last_seen)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                user_id=excluded.user_id, username=excluded.username,
                bound_at=excluded.bound_at, last_seen=excluded.last_seen""",
        (str(cid), str(user_id), username, _now(), _now()),
    )
    conn.commit()
    conn.close()


def _drop_binding(cid) -> None:
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.execute(f"DELETE FROM {BIND_TABLE} WHERE chat_id = ?", (str(cid),))
    conn.commit()
    conn.close()


def ensure_rebind_schema() -> None:
    """换绑审批表。一条申请一行动，status: pending / approved / rejected。"""
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        conn.execute(
            f"""CREATE TABLE IF NOT EXISTS {REBIND_TABLE} (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id     TEXT NOT NULL,
                old_user_id TEXT,
                old_username TEXT,
                reason      TEXT,
                status      TEXT DEFAULT 'pending',
                created_at  TEXT,
                handled_at  TEXT,
                handled_by  TEXT
            )"""
        )
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_rebind_status ON {REBIND_TABLE}(status)")
        conn.commit()
        conn.close()
    except Exception as e:
        logger.error(f"[换绑] 申请表初始化失败: {e}")


def _pending_rebind(cid):
    ensure_rebind_schema()
    try:
        return query_db(
            f"SELECT * FROM {REBIND_TABLE} WHERE chat_id = ? AND status = 'pending' ORDER BY id DESC",
            (str(cid),), one=True,
        )
    except Exception:
        return None


# ==============================================================
# 小工具
# ==============================================================

def _e(s) -> str:
    return html.escape(str(s or ""), quote=False)


def _say(bot, cid, text: str, platform="tg", keyboard=None):
    try:
        bot.send_message(cid, text, platform=platform, reply_markup=keyboard)
    except Exception as e:
        logger.warning(f"[用户命令] 发送失败: {e}")


_BANNER_CANDIDATES = (
    "/app/assets/start_banner.png",
    os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "assets", "start_banner.png"),
)


def _banner_path():
    for p in _BANNER_CANDIDATES:
        if os.path.exists(p):
            return p
    return None


def _say_photo(bot, cid, caption: str, platform="tg", keyboard=None):
    """优先发带图的面板；图缺失或发送失败时退回纯文本，不影响功能。"""
    path = _banner_path()
    if platform == "tg" and path and hasattr(bot, "send_photo"):
        try:
            with open(path, "rb") as f:
                bot.send_photo(cid, f, caption, parse_mode="HTML", reply_markup=keyboard, platform=platform)
            return
        except Exception as e:
            logger.warning(f"[用户命令] 图片面板发送失败，退回文本: {e}")
    _say(bot, cid, caption, platform, keyboard)


def _btn(text: str, data: str) -> dict:
    return {"text": text, "callback_data": data}


def _view_btn(text: str, url: str) -> dict:
    return {"text": text, "url": url}


def _start_kb(cid, bound=None) -> dict:
    """主面板按钮：未注册 / 已注册两套，对齐 Sakura_embyboss 的 judge_start_ikb。"""
    if bound is None:
        bound = bool(get_binding(cid))

    if bound:
        rows = [
            [("👥 用户功能", "p_members"), ("🌐 服务器状态", "u_status")],
            [("🎯 签到", "u_checkin"), ("🏪 兑换商店", "p_store")],
            [("🍒 我的茉莉币", "u_coins"), ("🏆 观看排行", "u_rank")],
        ]
    else:
        rows = [
            [("🎟 使用注册码", "u_reg_code"), ("👑 创建账户", "u_create")],
            [("⭕ 换绑TG", "u_rebind"), ("🔍 绑定TG", "u_bind_help")],
            [("🏪 兑换商店", "p_store"), ("🎯 签到", "u_checkin")],
        ]
    if _can_manage(cid):
        rows.append([("👮 管理菜单", "p_admin")])
    return {"inline_keyboard": [[_btn(t, d) for t, d in r] for r in rows]}


def _menu(user_name: str = "", bound: bool = True, cid=None) -> dict:
    """兼容旧签名。真实分支以库里绑定记录为准，bound 仅在拿不到 cid 时兜底。"""
    if cid is None:
        return _start_kb("0", bound=bound)
    return _start_kb(cid)


def _emby_headers() -> dict:
    return {"X-Emby-Token": cfg.get("emby_api_key") or ""}


def _emby_base() -> str:
    return (cfg.get("emby_host") or "").rstrip("/")


def _emby_auth(username: str, password: str):
    """用 Emby 账号密码验证身份。成功返回 User 字典，失败返回 None。"""
    host = _emby_base()
    if not host:
        return None
    try:
        res = requests.post(
            f"{host}/emby/Users/AuthenticateByName",
            json={"Username": username, "Pw": password},
            headers={
                "X-Emby-Authorization": (
                    'MediaBrowser Client="EmbyPulse", Device="Telegram", '
                    'DeviceId="EmbyPulse-TG", Version="1.0.0"'
                )
            },
            timeout=12,
        )
        if res.status_code == 200:
            return res.json().get("User") or None
    except Exception as e:
        logger.warning(f"[用户命令] Emby 认证异常: {e}")
    return None


def _require_bind(bot, cid, platform="tg") -> bool:
    """未绑定时给出提示并返回 False。"""
    b = get_binding(cid)
    if not b:
        _say(
            bot, cid,
            "🔒 <b>请先绑定账号</b>\n\n"
            "发送：<code>/bind 你的Emby用户名 你的密码</code>\n"
            "例：<code>/bind zhangsan 123456</code>\n\n"
            "绑定只需一次，密码仅用于验证，不会保存。",
            platform,
        )
        return False
    return True


# ==============================================================
# 账号信息
# ==============================================================

def _user_row(user_id):
    try:
        return query_db("SELECT * FROM users_meta WHERE user_id = ?", (user_id,), one=True)
    except Exception:
        return None


def _expire_info(user_id) -> tuple:
    """返回 (到期日字符串, 剩余天数或 None, 是否已过期)。"""
    row = _user_row(user_id)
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


# ==============================================================
# 观看统计（读 Emby user_usage_stats 插件；插件不可用时静默降级）
# ==============================================================

def _usage_query(sql: str):
    """执行一条 PlaybackActivity 自定义查询。插件不可用返回 None。"""
    host, key = _emby_base(), cfg.get("emby_api_key")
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


def _devices_from_api(uid) -> list:
    """插件不可用时的兜底：/emby/Devices 按 LastUserId 过滤。"""
    try:
        res = requests.get(f"{_emby_base()}/emby/Devices", headers=_emby_headers(), timeout=15)
        items = (res.json() or {}).get("Items") or []
    except Exception as e:
        logger.warning(f"[用户命令] 设备列表获取失败: {e}")
        return []
    mine = [i for i in items if (i.get("LastUserId") or "") == uid]
    mine.sort(key=lambda x: x.get("DateLastActivity") or "", reverse=True)
    out = []
    for i in mine[:5]:
        out.append({
            "name": i.get("Name") or "未知设备",
            "client": i.get("AppName") or "",
            "count": 0,
            "last": _rel_utc(i.get("DateLastActivity")),
        })
    return out


def _watch_stats(uid) -> dict:
    """最后观看 / 常用设备 / 近 30 天统计。任何一步失败都不抛异常。"""
    info = {
        "ok": False, "last_rel": "", "last_item": "", "last_client": "",
        "devices": [], "plays30": 0, "dur30": 0,
    }
    if not _safe_uid(uid):
        return info

    rows = _usage_query(
        "SELECT DateCreated, ItemName, ClientName, DeviceName FROM PlaybackActivity "
        f"WHERE UserId='{uid}' ORDER BY DateCreated DESC LIMIT 1"
    )
    if rows is None:
        # 插件没装/被禁用，退回设备接口，至少能给"最后活跃"
        info["devices"] = _devices_from_api(uid)
        return info

    info["ok"] = True
    if rows:
        r = rows[0]
        info["last_rel"] = _rel(r[0])
        info["last_item"] = r[1] or ""
        dev, cli = (r[3] or ""), (r[2] or "")
        info["last_client"] = f"{dev} · {cli}" if dev and cli else (dev or cli)

    devs = _usage_query(
        "SELECT DeviceName, ClientName, COUNT(*) as c, MAX(DateCreated) as last "
        "FROM PlaybackActivity "
        f"WHERE UserId='{uid}' GROUP BY DeviceName, ClientName ORDER BY c DESC LIMIT 5"
    ) or []
    for d in devs:
        info["devices"].append({
            "name": d[0] or "未知设备",
            "client": d[1] or "",
            "count": int(d[2] or 0),
            "last": _rel(d[3]),
        })

    cutoff = (datetime.datetime.now() - datetime.timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    stat = _usage_query(
        "SELECT COUNT(*) as n, SUM(PlayDuration) as dur FROM PlaybackActivity "
        f"WHERE UserId='{uid}' AND DateCreated >= '{cutoff}'"
    ) or []
    if stat and stat[0]:
        try:
            info["plays30"] = int(stat[0][0] or 0)
        except Exception:
            info["plays30"] = 0
        info["dur30"] = stat[0][1] or 0
    return info


def cmd_mydevices(bot, cid, args, platform="tg"):
    """我的观看记录：最后观看 + 常用设备。只读自己绑定的账号。"""
    if not _require_bind(bot, cid, platform):
        return
    b = get_binding(cid)
    st = _watch_stats(b["user_id"])

    lines = ["📺 <b>我的观看记录</b>", "━━━━━━━━━━━━━━"]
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
        for i, d in enumerate(devices, 1):
            cli = f"（{_e(d['client'])}）" if d["client"] else ""
            cnt = f" · {d['count']} 次" if d["count"] else ""
            lines.append(f"{i}. {_e(d['name'])}{cli}{cnt}")
            lines.append(f"　 最近：{d['last']}")
    else:
        lines.append("📱 常用设备：暂无记录")

    lines.append("")
    lines.append("<i>统计口径：Emby 播放记录，约 1 小时同步一次。</i>")
    _say(bot, cid, "\n".join(lines), platform)


def cmd_passwd(bot, cid, args, platform="tg"):
    """会员自助改密码：旧密码必须能真实登录，且登录到的就是当前绑定账号。"""
    if not _require_bind(bot, cid, platform):
        return
    if len(args) < 2:
        return _say(
            bot, cid,
            "🔑 <b>修改密码</b>\n\n"
            "用法：<code>/passwd 旧密码 新密码</code>\n\n"
            "例：<code>/passwd 旧密码 Jasmine2026!</code>\n\n"
            "<b>新密码要求</b>\n"
            f"{describe_rules()}\n\n"
            "• 改完所有 Emby 客户端要用新密码重新登录\n"
            "• 忘记旧密码请联系管理员重置",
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
            f"重新发送：<code>/passwd 旧密码 新密码</code>",
            platform,
        )
    if new_pw == old_pw:
        return _say(bot, cid, "❌ 新密码不能与旧密码相同。", platform)

    b = get_binding(cid)
    uid, uname = b["user_id"], b["username"]

    # 拿到用户名后再校验一次（拦截「密码里含用户名」这类弱密码）
    ok2, why2 = check_password(new_pw, uname)
    if not ok2:
        return _say(bot, cid, f"❌ <b>新密码不符合要求</b>\n\n{_e(why2)}", platform)
    # 1) 旧密码必须真的能登录（不能只凭"已绑定"就允许改）
    user = _emby_auth(uname, old_pw)
    if not user:
        return _say(
            bot, cid,
            "❌ 旧密码不正确，或账号已被停用。\n\n"
            "请确认后重试；忘记密码请联系管理员重置。",
            platform,
        )
    if (user.get("Id") or "") != uid:
        return _say(
            bot, cid,
            "❌ 校验到的账号与已绑定账号不一致，已中止本次操作。\n请联系管理员。",
            platform,
        )

    # 2) 旧密码已验过，用服务端 API Key 落新密码
    try:
        from app.services import admin_ops
        admin_ops._set_password(uid, new_pw)
        admin_ops.audit("user_change_password", uname, f"chat_id={cid}", source="bot")
    except Exception as e:
        logger.warning(f"[用户命令] 改密失败: {e}")
        return _say(bot, cid, "❌ 改密失败，请稍后重试或联系管理员。", platform)

    _say(
        bot, cid,
        f"✅ <b>密码已修改</b>\n\n"
        f"账号：<b>{_e(uname)}</b>\n\n"
        f"已经登录的 Emby 客户端需要用新密码重新登录。\n"
        f"建议改完在客户端上试一次登录，确认没问题。",
        platform,
    )


def cmd_me(bot, cid, args, platform="tg"):
    if not _require_bind(bot, cid, platform):
        return
    b = get_binding(cid)
    uid, uname = b["user_id"], b["username"]
    exp_str, left, expired = _expire_info(uid)
    row = _user_row(uid)
    points = (row["points"] if row and "points" in row.keys() else 0) or 0
    conc = (row["max_concurrent"] if row and "max_concurrent" in row.keys() else None)
    vip = bool(row["is_vip"]) if row and "is_vip" in row.keys() else False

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
            (uid,), one=True,
        ))
    except Exception:
        pass

    text = (
        f"👤 <b>账号信息</b>\n"
        f"━━━━━━━━━━━━━━\n"
        f"用户名：<b>{_e(uname)}</b>\n"
        f"到期：{exp_line}\n"
        f"并发上限：{conc if conc is not None else '默认'}\n"
        f"会员：{'⭐ VIP' if vip else '普通'}\n"
        f"茉莉币：<b>{points}</b>\n"
        f"今日签到：{'✅ 已完成' if checked else '❌ 未签到'}"
    )

    # 观看概况：多两次查询，插件不可用时自动省略，不影响上面信息
    st = _watch_stats(uid)
    if st["last_rel"]:
        text += f"\n\n⏱ 最后观看：{st['last_rel']}"
        if st["last_item"]:
            text += f"\n　🎞 {_e(st['last_item'])}"
    if st["devices"]:
        names = "、".join(_e(d["name"]) for d in st["devices"][:3])
        text += f"\n📱 常用设备：{names}"
    text += "\n\n<i>看完整记录发 /mydevices</i>"

    _say(bot, cid, text, platform)


def cmd_quota(bot, cid, args, platform="tg"):
    if not _require_bind(bot, cid, platform):
        return
    b = get_binding(cid)
    uid = b["user_id"]
    row = _user_row(uid)
    conc = row["max_concurrent"] if row and "max_concurrent" in row.keys() else None
    default_conc = cfg.get("default_max_concurrent", 2)

    playing = 0
    try:
        sessions = requests.get(f"{_emby_base()}/emby/Sessions", headers=_emby_headers(), timeout=10).json()
        for s in sessions or []:
            if (s.get("UserId") or "") == uid and s.get("NowPlayingItem"):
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
    host, key = _emby_base(), cfg.get("emby_api_key")
    uid = None
    # 取任意管理员 ID 作为查询主体，没有就退回 api_key 直查
    try:
        users = requests.get(f"{host}/emby/Users", headers=_emby_headers(), timeout=10).json()
        for u in users or []:
            if (u.get("Policy") or {}).get("IsAdministrator"):
                uid = u.get("Id")
                break
    except Exception:
        pass
    try:
        if uid:
            url = f"{host}/emby/Users/{uid}/Items/Latest"
            params = {"IncludeItemTypes": "Movie,Episode", "Limit": limit,
                      "Fields": "DateCreated", "api_key": key}
        else:
            url = f"{host}/emby/Items/Latest"
            params = {"IncludeItemTypes": "Movie,Episode", "Limit": limit,
                      "Fields": "DateCreated", "api_key": key}
        res = requests.get(url, params=params, timeout=12)
        if res.status_code == 200:
            return res.json() or []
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
        d = (i.get("DateCreated") or "")[:10]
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


def cmd_status(bot, cid, args, platform="tg"):
    """只暴露聚合数字，不给任何用户名。

    注意：Emby /Sessions 返回的是「所有已连接过的设备会话」，包含大量历史、
    离线设备，直接用 len() 会得到几百这种明显失真的数字（实测 355）。
    在线人数取「最近 5 分钟内有活动」的会话去重才接近真实。
    """
    playing = 0
    version = ""
    online = 0

    try:
        info = requests.get(f"{_emby_base()}/emby/System/Info", headers=_emby_headers(), timeout=10).json()
        version = info.get("Version", "")
    except Exception:
        pass

    try:
        sessions = requests.get(f"{_emby_base()}/emby/Sessions", headers=_emby_headers(), timeout=12).json()
        now_utc = datetime.datetime.utcnow()
        active_uids = set()
        for s in sessions or []:
            if s.get("NowPlayingItem"):
                playing += 1
            uid = s.get("UserId")
            if not uid:
                continue
            la = s.get("LastActivityDate") or ""
            try:
                # 形如 2026-12-09T12:30:00.0000000Z，只取到秒
                ts = datetime.datetime.strptime(la[:19], "%Y-%m-%dT%H:%M:%S")
                if (now_utc - ts).total_seconds() <= 300:
                    active_uids.add(uid)
            except Exception:
                continue
        online = len(active_uids)
    except Exception as e:
        logger.warning(f"[用户命令] 会话查询失败: {e}")

    today_plays = 0
    try:
        r = query_db(
            "SELECT COUNT(*) AS c FROM PlaybackActivity "
            "WHERE DateCreated >= date('now','localtime')", one=True
        )
        if r:
            today_plays = (r["c"] if "c" in r.keys() else r[0]) or 0
    except Exception:
        pass

    total_items = 0
    try:
        r = requests.get(
            f"{_emby_base()}/emby/Items",
            params={"Recursive": "true", "IncludeItemTypes": "Movie,Series", "api_key": cfg.get("emby_api_key")},
            timeout=15,
        )
        if r.status_code == 200:
            total_items = r.json().get("TotalRecordCount", 0)
    except Exception:
        pass

    _say(
        bot, cid,
        f"📡 <b>服务器状态</b>\n"
        f"━━━━━━━━━━━━━━\n"
        f"当前在线：<b>{online}</b> 人（近 5 分钟活跃）\n"
        f"正在播放：<b>{playing}</b> 路\n"
        f"今日播放：<b>{today_plays}</b> 次\n"
        f"影片总数：<b>{total_items}</b> 部\n"
        f"服务版本：{_e(version) or '未知'}",
        platform,
    )


# ==============================================================
# 茉莉币签到
# ==============================================================

def cmd_checkin(bot, cid, args, platform="tg"):
    if not _require_bind(bot, cid, platform):
        return
    b = get_binding(cid)
    uid, uname = b["user_id"], b["username"]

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
            return _say(bot, cid, "✅ 今天已经签到过了，明天再来吧～", platform)

        lo = int(cfg_rows.get("checkin_min", 10) or 10)
        hi = int(cfg_rows.get("checkin_max", 30) or 30)
        reward = random.randint(lo, hi)

        row = c.execute("SELECT points FROM users_meta WHERE user_id = ?", (uid,)).fetchone()
        balance = ((row[0] or 0) if row else 0) + reward
        if row:
            c.execute("UPDATE users_meta SET points = ? WHERE user_id = ?", (balance, uid))
        else:
            c.execute("INSERT INTO users_meta (user_id, points) VALUES (?, ?)", (uid, balance))
        c.execute(
            "INSERT INTO point_logs (user_id, username, action, amount, balance) VALUES (?, ?, ?, ?, ?)",
            (uid, uname, "每日签到", reward, balance),
        )
        conn.commit()
        conn.close()
        _say(bot, cid, f"🎁 <b>签到成功</b>\n\n本次获得 <b>{reward}</b> 茉莉币\n当前余额 <b>{balance}</b> 茉莉币", platform)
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
    row = _user_row(uid)
    if not row or "points" not in row.keys():
        return 0
    try:
        return int(row["points"] or 0)
    except Exception:
        return 0


def _add_points(uid, uname, amount: int, action: str) -> int:
    """加减茉莉币并写流水，返回新余额。"""
    conn = sqlite3.connect(DB_PATH, timeout=15)
    try:
        c = conn.cursor()
        row = c.execute("SELECT points FROM users_meta WHERE user_id = ?", (uid,)).fetchone()
        bal = int((row[0] or 0) if row else 0) + int(amount)
        if row:
            c.execute("UPDATE users_meta SET points = ? WHERE user_id = ?", (bal, uid))
        else:
            c.execute("INSERT INTO users_meta (user_id, points) VALUES (?, ?)", (uid, bal))
        c.execute(
            "INSERT INTO point_logs (user_id, username, action, amount, balance) VALUES (?,?,?,?,?)",
            (uid, uname, action, int(amount), bal),
        )
        conn.commit()
        return bal
    finally:
        conn.close()


def chat_of_user(uid):
    """按 Emby user_id 反查绑定的 TG chat_id，用于主动推送。"""
    try:
        row = query_db(f"SELECT chat_id FROM {BIND_TABLE} WHERE user_id = ?", (str(uid),), one=True)
        return str(row["chat_id"]) if row else None
    except Exception:
        return None


def cmd_coins(bot, cid, args, platform="tg"):
    """我的茉莉币余额 + 最近流水。"""
    if not _require_bind(bot, cid, platform):
        return
    b = get_binding(cid)
    uid, uname = b["user_id"], b["username"]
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
        lines.append("还没有流水，先发 /checkin 领币吧～")
    lines += ["", "🛒 花币：<code>/store</code>"]
    _say(bot, cid, "\n".join(lines), platform)


def cmd_store(bot, cid, args, platform="tg"):
    """茉莉币商城。商品来自面板 point_config，按钮直接兑换。"""
    if not _require_bind(bot, cid, platform):
        return
    b = get_binding(cid)
    uid = b["user_id"]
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
    """兑换：续期自动生效 / 邀请码自动发码 / 其余转人工。"""
    b = get_binding(cid)
    if not b:
        return _say(bot, cid, "🔒 请先 /bind 绑定账号再兑换。", platform)
    uid, uname = b["user_id"], b["username"]
    if not _points_on():
        return _say(bot, cid, "⚠️ 茉莉币系统当前未开启", platform)

    item = next((x for x in _store_items() if str(x.get("id")) == str(item_id)), None)
    if not item:
        return _say(bot, cid, "❌ 商品不存在或已下架，发 /store 看看最新货架。", platform)

    cost = int(item.get("cost") or 0)
    name = str(item.get("name") or item.get("id"))
    bal = _points_balance(uid)
    if bal < cost:
        return _say(
            bot, cid,
            f"❌ <b>余额不足</b>\n\n需要 <b>{cost}</b> 币，你只有 <b>{bal}</b> 币。\n"
            f"发 /checkin 每天领币，或找管理员充值。",
            platform,
        )

    typ = str(item.get("type") or "manual")
    from app.services import admin_ops
    from app.services.admin_ops import OpError

    # ---------- 1) 续期 ----------
    if typ == "renew":
        exp, _left, _expired = _expire_info(uid)
        if exp in ("未设置", "未设置（长期）") or any(k in str(exp) for k in ("2099", "3000", "永久")):
            return _say(bot, cid, "ℹ️ 你的账号是<b>长期有效</b>，不需要续期，币省着点花。", platform)
        days = int(item.get("val") or 30)
        try:
            r = admin_ops.renew_user(uname, days)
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

    # ---------- 2) 邀请码（自动发码） ----------
    if typ == "invite" or str(item.get("id")) == "invite_code":
        days = int(item.get("val") or 30)
        try:
            codes = admin_ops.gen_invites(days, 1)
        except Exception as e:
            return _say(bot, cid, f"❌ 发码失败：{_e(e)}\n本次未扣币，请联系管理员。", platform)
        code = codes[0] if codes else ""
        new_bal = _add_points(uid, uname, -cost, f"商城兑换: {name} → {code}")
        _say(
            bot, cid,
            f"🎉 <b>兑换成功</b>\n\n"
            f"🎟 你的注册码：<code>{_e(code)}</code>\n"
            f"📅 账号时长：{days} 天\n"
            f"💰 花费：{cost} 币，余额 <b>{new_bal}</b>\n\n"
            f"给朋友用：<code>/register {_e(code)} 用户名 密码</code>\n"
            f"或打开注册页：{(cfg.get('panel_url') or '').rstrip('/')}/invite/{_e(code)}",
            platform,
        )
        _notify_admins(bot, f"🎁 <b>商城兑换</b>\n\n👤 {_e(uname)}\n🛒 {_e(name)}\n🎟 已自动发码 {_e(code)}（{days} 天）")
        return

    # ---------- 3) 人工发货 ----------
    new_bal = _add_points(uid, uname, -cost, f"商城兑换: {name}")
    _say(
        bot, cid,
        f"✅ <b>兑换成功</b>\n\n"
        f"🛒 商品：{_e(name)}\n"
        f"💰 花费：{cost} 币，余额 <b>{new_bal}</b>\n\n"
        f"该商品需人工发放，已通知管理员，请稍候或主动联系服主。",
        platform,
    )
    _notify_admins(bot, f"🎁 <b>商城兑换（待人工发货）</b>\n\n👤 {_e(uname)}\n🛒 {_e(name)}\n💰 {cost} 币")


def cmd_rank(bot, cid, args, platform="tg"):
    """近 30 天观看时长排行榜（Sakura 的 uranks/srank 精简版）。"""
    cutoff = (datetime.datetime.now() - datetime.timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    rows = _usage_query(
        "SELECT UserId, SUM(PlayDuration) as dur, COUNT(*) as n FROM PlaybackActivity "
        f"WHERE DateCreated >= '{cutoff}' GROUP BY UserId ORDER BY dur DESC LIMIT 10"
    )
    if rows is None:
        return _say(bot, cid, "⚠️ 观看统计插件未启用，暂时没有排行榜数据。", platform)
    if not rows:
        return _say(bot, cid, "📊 近 30 天还没有观看记录。", platform)

    try:
        from app.services import admin_ops
        name_map = {u["Id"]: u.get("Name") for u in admin_ops.list_emby_users()}
    except Exception:
        name_map = {}

    b = get_binding(cid)
    my_uid = b["user_id"] if b else None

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
    """媒体库数量（Sakura 的 /count）。"""
    host = _emby_base()
    if not host:
        return _say(bot, cid, "❌ 未配置 Emby 地址", platform)
    try:
        res = requests.get(f"{host}/emby/Items/Counts", headers=_emby_headers(), timeout=12)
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
        "📚 <b>媒体库统计</b>\n"
        "━━━━━━━━━━━━━━\n"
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

def cmd_requests(bot, cid, args, platform="tg"):
    if not _require_bind(bot, cid, platform):
        return
    b = get_binding(cid)
    uid = b["user_id"]
    try:
        rows = query_db(
            "SELECT r.title, r.season, r.status, r.created_at, r.reject_reason "
            "FROM media_requests r JOIN request_users u ON u.tmdb_id = r.tmdb_id AND u.season = r.season "
            "WHERE u.user_id = ? ORDER BY r.created_at DESC LIMIT 10",
            (uid,),
        ) or []
    except Exception:
        rows = []

    if not rows:
        return _say(
            bot, cid,
            "🎯 <b>我的求片</b>\n\n暂无求片记录。\n可在用户中心提交："
            + (cfg.get("user_portal_url") or "见群公告"),
            platform,
        )

    stat_map = {0: "⏳ 待处理", 1: "📥 已推送到下载器", 3: "❌ 已拒绝", 4: "👌 已接单"}
    lines = ["🎯 <b>我的求片</b>", "━━━━━━━━━━━━━━"]
    for r in rows:
        title = r["title"] if "title" in r.keys() else ""
        season = r["season"] if "season" in r.keys() else 0
        status = r["status"] if "status" in r.keys() else 0
        if season and int(season) > 0:
            title = f"{title} 第{season}季"
        lines.append(f"• {_e(title)} — {stat_map.get(int(status or 0), '未知')}")
    _say(bot, cid, "\n".join(lines), platform)


# ==============================================================
# 绑定 / 解绑
# ==============================================================

_stats_cache = {"at": 0.0, "users": 0}


def _emby_user_total() -> int:
    """Emby 用户总数。列表接口返回体较大（几百 KB），缓存 120 秒。"""
    import time as _t
    if _t.time() - _stats_cache["at"] < 120 and _stats_cache["users"]:
        return _stats_cache["users"]
    try:
        r = requests.get(f"{_emby_base()}/emby/Users", headers=_emby_headers(), timeout=12)
        if r.status_code == 200:
            _stats_cache["users"] = len(r.json() or [])
            _stats_cache["at"] = _t.time()
    except Exception:
        pass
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


def _reg_quota() -> tuple:
    """返回 (总注册限制文案, 可注册席位)。

    reg_limit 由管理员在「设置 → 开放注册名额」或 /reglimit 设置，0 表示不限。
    设了名额就按 名额 − Emby 现有用户数 算剩余；没设名额则退回邀请码剩余席位。
    """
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
        row = _user_row(b["user_id"])
        if row and "points" in row.keys():
            points = row["points"] or 0
        _, _, expired = _expire_info(b["user_id"])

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
    limit_txt, seats = _reg_quota()
    return (
        f"{greet}\n"
        f"━━━━━━━━━━━━━━\n"
        f"🆔 用户のID | <code>{_e(str(cid))}</code>\n"
        f"🪪 当前状态 | {state}\n"
        f"🍒 茉莉币余额 | <b>{points}</b>\n"
        f"🔘 注册状态 | {bound}\n"
        f"💰 总注册限制 | {limit_txt}\n"
        f"🎟 可注册席位 | {seats}"
    )


def cmd_start(bot, cid, args, platform="tg"):
    _say_photo(bot, cid, _panel_text(cid), platform, _start_kb(cid))


def cmd_bind(bot, cid, args, platform="tg"):
    if len(args) < 2:
        return _say(
            bot, cid,
            "用法：<code>/bind 用户名 密码</code>\n例：<code>/bind zhangsan 123456</code>",
            platform,
        )
    username, password = args[0], " ".join(args[1:])
    user = _emby_auth(username, password)
    if not user:
        return _say(bot, cid, "❌ 绑定失败：用户名或密码错误。\n请确认是 <b>Emby 账号</b>（不是网站账号）。", platform)

    uid = user.get("Id")
    real_name = user.get("Name") or username

    # 已绑定其它账号时不允许直接覆盖——必须走管理员审批的换绑流程，
    # 否则「换绑需审批」这条规则发个 /bind 就绕过去了。
    old = get_binding(cid)
    if old and str(old["user_id"]) != str(uid):
        pending = _pending_rebind(cid)
        tip = (
            "你的换绑申请还在等管理员审批，通过后再绑定。"
            if pending else
            "如需换绑，请点菜单「🔴 换绑TG」或发 <code>/unbind</code> 提交申请，管理员同意后才能绑新号。"
        )
        return _say(
            bot, cid,
            f"⚠️ 你当前已绑定 <b>{_e(old['username'])}</b>，不能直接绑另一个账号。\n\n"
            f"{tip}",
            platform, _start_kb(cid),
        )

    _save_binding(cid, uid, real_name)

    policy = user.get("Policy") or {}
    role = "管理员" if policy.get("IsAdministrator") else "会员"
    _say(
        bot, cid,
        f"✅ <b>绑定成功</b>\n\n"
        f"账号：<b>{_e(real_name)}</b>（{role}）\n"
        f"现在可以查看到期时间、配额、签到和求片进度了。",
        platform, _start_kb(cid),
    )


def cmd_unbind(bot, cid, args, platform="tg"):
    b = get_binding(cid)
    if not b:
        return _say(bot, cid, "当前没有绑定任何账号。", platform)
    _apply_rebind(bot, cid, platform)


# ==============================================================
# 注册（邀请码）
# ==============================================================

def _create_emby_user(username: str, password: str, days: int):
    """创建 Emby 用户并设置密码。返回 (ok, user_id 或 错误信息)。"""
    host, key = _emby_base(), cfg.get("emby_api_key")
    if not host or not key:
        return False, "系统未配置 Emby 连接"

    try:
        res = requests.post(f"{host}/emby/Users/New?api_key={key}", json={"Name": username}, timeout=15)
        if res.status_code != 200:
            return False, "用户名已存在或不合规"
        uid = res.json().get("Id")

        pwd = requests.post(
            f"{host}/emby/Users/{uid}/Password?api_key={key}",
            json={"Id": uid, "NewPw": password}, timeout=15,
        )
        if pwd.status_code not in (200, 204):
            requests.delete(f"{host}/emby/Users/{uid}?api_key={key}", timeout=10)
            return False, "密码设置失败"

        # 读全量策略再写回，避免覆盖式接口清空其他权限
        cur = requests.get(f"{host}/emby/Users/{uid}?api_key={key}", timeout=10)
        policy = (cur.json().get("Policy") or {}) if cur.status_code == 200 else {}
        policy["IsDisabled"] = False
        policy["EnableMediaPlayback"] = True
        policy["LoginAttemptsBeforeLockout"] = -1
        requests.post(f"{host}/emby/Users/{uid}/Policy?api_key={key}", json=policy, timeout=15)

        # 记录到期
        exp = (datetime.date.today() + datetime.timedelta(days=int(days))).strftime("%Y-%m-%d")
        conn = sqlite3.connect(DB_PATH, timeout=15)
        conn.execute(
            "INSERT INTO users_meta (user_id, expire_date, created_at, risk_level, is_vip) "
            "VALUES (?, ?, ?, 'safe', 0) "
            "ON CONFLICT(user_id) DO UPDATE SET expire_date=excluded.expire_date",
            (uid, exp, _now()),
        )
        conn.commit()
        conn.close()
        return True, uid
    except Exception as e:
        logger.error(f"[用户命令] 创建用户异常: {e}")
        return False, str(e)[:80]


def cmd_register(bot, cid, args, platform="tg"):
    if len(args) < 3:
        return _say(
            bot, cid,
            "用法：<code>/register 邀请码 用户名 密码</code>\n\n"
            "例：<code>/register ABC123 zhangsan Jasmine2026!</code>\n\n"
            f"<b>密码要求</b>\n{describe_rules()}\n\n"
            "没有邀请码请向管理员索取。",
            platform,
        )
    code, username, password = args[0], args[1], " ".join(args[2:])
    ok_pw, why_pw = check_password(password, username)
    if not ok_pw:
        return _say(
            bot, cid,
            f"❌ <b>密码不符合要求</b>\n\n{_e(why_pw)}\n\n"
            f"<b>密码要求</b>\n{describe_rules()}\n\n"
            f"重新发送：<code>/register 邀请码 用户名 密码</code>",
            platform,
        )

    limit_txt, seats = _reg_quota()
    if limit_txt != "不限" and seats <= 0:
        return _say(
            bot, cid,
            f"❌ 注册名额已满（开放名额 {limit_txt}），暂时无法开通新账号。\n请联系管理员。",
            platform,
        )

    inv = query_db("SELECT * FROM invitations WHERE code = ?", (code,), one=True)
    if not inv:
        return _say(bot, cid, "❌ 邀请码无效", platform)

    used = inv["used_count"] or 0
    max_uses = inv["max_uses"] or 1
    if used >= max_uses:
        return _say(bot, cid, "❌ 该邀请码已被用完", platform)

    days = inv["days"] or 30
    ok, result = _create_emby_user(username, password, days)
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

    _save_binding(cid, result, username)
    _say(
        bot, cid,
        f"🎉 <b>注册成功</b>\n\n"
        f"账号：<b>{_e(username)}</b>\n"
        f"有效期：<b>{days}</b> 天\n"
        f"已自动为你绑定。\n\n"
        f"现在可以在 Emby 客户端登录观看了。",
        platform, _start_kb(cid),
    )


# ==============================================================
# 帮助
# ==============================================================

def cmd_help(bot, cid, args, platform="tg"):
    _say(
        bot, cid,
        "❓ <b>用户命令</b>\n"
        "━━━━━━━━━━━━━━\n"
        "<code>/start</code> 主面板（按钮操作）\n"
        "<code>/bind 用户名 密码</code> 绑定 Emby 账号\n"
        "<code>/me</code> 我的账号信息\n"
        "<code>/mydevices</code> 观看记录与常用设备\n"
        "<code>/passwd 旧密码 新密码</code> 修改密码\n"
        "<code>/quota</code> 并发配额\n"
        "<code>/status</code> 服务器状态\n"
        "<code>/latest</code> 最新入库\n"
        "<code>/hot</code> 近 7 天热播\n"
        "<code>/checkin</code> 每日签到领茉莉币\n"
        "<code>/coins</code> 我的茉莉币与流水\n"
        "<code>/store</code> 商城货架（也可用 /start → 兑换商店）\n"
        "<code>/rank</code> 近 30 天观看榜\n"
        "<code>/count</code> 媒体库统计\n"
        "<code>/requests</code> 我的求片\n"
        "<code>/register 邀请码 用户名 密码</code> 注册新账号\n"
        "<code>/cancel</code> 取消进行中的操作\n"
        "<code>/unbind</code> 解绑\n\n"
        "💡 主面板里点按钮就能兑换续期、注册码、解封，不用记命令。\n"
        "管理员另有专属命令，发 <code>/adminhelp</code> 查看。",
        platform,
    )


def _bind_help(bot, cid, platform="tg"):
    _say(
        bot, cid,
        "🔗 <b>绑定 Emby 账号</b>\n\n"
        "发送：<code>/bind 你的Emby用户名 你的密码</code>\n\n"
        "例：<code>/bind zhangsan 123456</code>\n\n"
        "• 密码只用于这一次验证，不会保存\n"
        "• 一个 Telegram 号只能绑定一个 Emby 账号\n"
        "• 换号请先 <code>/unbind</code>",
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
            f"想再开一个新账号，请先用 <code>/unbind</code> 解绑本号，\n"
            f"再发 <code>/register 邀请码 用户名 密码</code>。\n\n"
            f"（一个 Telegram 号只对应一个 Emby 账号，避免到期与配额对不上）",
            platform,
        )
    if seats <= 0:
        return _say(
            bot, cid,
            "🎟 <b>使用注册码</b>\n\n"
            "注册码由管理员发放，当前<b>没有可用的注册码</b>。\n\n"
            "请向管理员索取，拿到后直接发：\n"
            "<code>/register 邀请码 用户名 密码</code>\n\n"
            "例：<code>/register A1B2C3 zhangsan 12345678</code>",
            platform,
        )
    _say(
        bot, cid,
        "🎟 <b>使用注册码</b>\n\n"
        "直接发这一条即可建号：\n"
        "<code>/register 邀请码 用户名 密码</code>\n\n"
        "例：<code>/register A1B2C3 zhangsan 12345678</code>\n\n"
        "• 密码至少 6 位，就是你在 Emby 客户端登录用的密码\n"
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
            f"用 /me 看到期时间，用 /quota 看并发配额。",
            platform,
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
        "<code>/register 邀请码 用户名 密码</code>\n\n"
        f"{web_line}\n\n"
        "注册成功后自动绑定本 Telegram 号，之后用 /me 查看到期时间。",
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
    结果缓存 60 秒，避免每次点按钮都打一次 Emby API。
    """
    b = get_binding(cid)
    if not b:
        return False
    key = str(b["user_id"])
    now = time.time()
    with _emby_admin_lock:
        hit = _emby_admin_cache.get(key)
        if hit and now - hit[0] < 60:
            return hit[1]
    ok = False
    try:
        r = requests.get(
            f"{_emby_base()}/emby/Users/{key}", headers=_emby_headers(), timeout=10
        )
        if r.status_code == 200:
            ok = bool((r.json().get("Policy") or {}).get("IsAdministrator"))
    except Exception as e:
        logger.warning(f"[面板] 查询 Emby 管理员身份失败: {e}")
    with _emby_admin_lock:
        _emby_admin_cache[key] = (now, ok)
    return ok


def _can_manage(cid) -> bool:
    """能进管理菜单：TG 白名单管理员 或 绑定的 Emby 账号是管理员。"""
    return _is_admin(cid) or _emby_admin(cid)


def _open_reg_on() -> bool:
    return str(cfg.get("open_reg") or "0").strip().lower() in ("1", "true", "on", "yes")


def _set_conf(**kv):
    """写回 config.json 并立刻生效（cfg 是单例，Bot 每次现读）。"""
    for k, v in kv.items():
        cfg.config[k] = v
    try:
        cfg.save()
    except Exception as e:
        logger.warning(f"[面板] 配置保存失败: {e}")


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


def _edit_msg(cid, mid, text):
    try:
        requests.post(
            f"https://api.telegram.org/bot{cfg.get('tg_bot_token')}/editMessageText",
            json={"chat_id": cid, "message_id": mid, "text": text,
                  "reply_markup": {"inline_keyboard": []}},
            timeout=8,
        )
    except Exception:
        pass


def _apply_rebind(bot, cid, platform="tg", reason=""):
    """申请换绑：写一条待审批记录并通知管理员。

    管理员本人直接生效——审批人就是他自己，再走一遍流程没意义。
    """
    b = get_binding(cid)
    if not b:
        return _bind_help(bot, cid, platform)

    if _is_admin(cid):
        _drop_binding(cid)
        return _say(
            bot, cid,
            f"🔴 已解绑 <b>{_e(b['username'])}</b>（管理员操作，直接生效）。\n\n"
            f"现在可以发 <code>/bind 用户名 密码</code> 绑定新账号。",
            platform, _start_kb(cid),
        )

    if _pending_rebind(cid):
        return _say(
            bot, cid,
            "⏳ 你之前提交的换绑申请还在等管理员审批，请耐心等待。\n"
            "审批结果我会主动通知你。",
            platform,
        )

    ensure_rebind_schema()
    conn = sqlite3.connect(DB_PATH, timeout=15)
    cur = conn.execute(
        f"INSERT INTO {REBIND_TABLE} (chat_id, old_user_id, old_username, reason, status, created_at) "
        f"VALUES (?, ?, ?, ?, 'pending', ?)",
        (str(cid), b["user_id"], b["username"], reason, _now()),
    )
    rid = cur.lastrowid
    conn.commit()
    conn.close()

    kb = {"inline_keyboard": [[
        {"text": "✅ 同意换绑", "callback_data": f"rb_ok_{rid}"},
        {"text": "❌ 拒绝", "callback_data": f"rb_no_{rid}"},
    ]]}
    n = _notify_admins(
        bot,
        f"🔁 <b>换绑申请</b> #{rid}\n"
        f"━━━━━━━━━━━━━━\n"
        f"用户：<b>{_e(b['username'])}</b>\n"
        f"TG ID：<code>{_e(str(cid))}</code>\n"
        f"时间：{_now()}\n\n"
        f"同意后：该 TG 与这个 Emby 账号解绑，用户可重新绑定其它账号；\n"
        f"Emby 账号本身、到期时间都不受影响。",
        kb,
    )
    if n == 0:
        logger.warning("[换绑] 没有可用管理员，申请已入库但无人收到通知")

    _say(
        bot, cid,
        f"📨 <b>换绑申请已提交</b>\n\n"
        f"原账号：<b>{_e(b['username'])}</b>\n"
        f"状态：等待管理员审批\n\n"
        f"{'已通知管理员。' if n else '⚠️ 当前没有配置管理员，请联系服主处理。'}\n"
        f"审批通过后我会通知你，届时发 <code>/bind 用户名 密码</code> 绑定新账号。",
        platform,
    )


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
    orig = cq["message"].get("text", "换绑申请")
    token = cfg.get("tg_bot_token")

    try:
        requests.post(f"https://api.telegram.org/bot{token}/answerCallbackQuery",
                      json={"callback_query_id": cq.get("id")}, timeout=5)
    except Exception:
        pass

    if not _is_admin(cid):
        logger.warning(f"[换绑] 非管理员 {cid} 试图审批")
        return True

    ensure_rebind_schema()
    row = query_db(f"SELECT * FROM {REBIND_TABLE} WHERE id = ?", (rid,), one=True)
    if not row:
        _edit_msg(cid, mid, f"{orig}\n\n━━━━━━━━━━━━━━\n⚠️ 申请 #{rid} 不存在")
        return True
    if row["status"] != "pending":
        _edit_msg(cid, mid, f"{orig}\n\n━━━━━━━━━━━━━━\nℹ️ 该申请已处理（{row['status']}）")
        return True

    operator = cq.get("from", {}).get("first_name", "Admin")
    target_cid = row["chat_id"]
    old_name = row["old_username"] or ""

    if approve:
        _drop_binding(target_cid)
        new_status = "approved"
        tail = f"✅ 已同意换绑，账号 <b>{_e(old_name)}</b> 已与该 TG 解绑\n(操作人: {_e(operator)})"
        user_msg = (
            f"✅ <b>换绑申请已通过</b>\n\n"
            f"原账号 <b>{_e(old_name)}</b> 已与你的 Telegram 解绑。\n\n"
            f"现在可以发：<code>/bind 新用户名 密码</code> 绑定其它账号。\n"
            f"你的 Emby 账号与到期时间不受影响。"
        )
    else:
        new_status = "rejected"
        tail = f"❌ 已拒绝换绑，原绑定保持不变\n(操作人: {_e(operator)})"
        user_msg = (
            f"❌ <b>换绑申请未通过</b>\n\n"
            f"你与 <b>{_e(old_name)}</b> 的绑定保持不变。\n"
            f"如有疑问请直接联系管理员。"
        )

    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.execute(
        f"UPDATE {REBIND_TABLE} SET status = ?, handled_at = ?, handled_by = ? WHERE id = ?",
        (new_status, _now(), str(cid), rid),
    )
    conn.commit()
    conn.close()

    _edit_msg(cid, mid, f"{orig}\n\n━━━━━━━━━━━━━━\n{tail}")
    try:
        bot.send_message(target_cid, user_msg, platform="tg")
    except Exception as e:
        logger.warning(f"[换绑] 通知用户 {target_cid} 失败: {e}")
    return True


def _rebind(bot, cid, platform="tg"):
    """「换绑TG」：提交换绑申请，由管理员审批。"""
    _apply_rebind(bot, cid, platform)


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


def _ask(bot, cid, platform, action: str, text: str, **extra):
    """进入待输入状态并提示用户该怎么回。"""
    _pending_set(cid, action, **extra)
    _say(bot, cid, text, platform, {"inline_keyboard": [[_btn("❌ 取消", "p_cancel")]]})


def _cancel_kb() -> dict:
    return {"inline_keyboard": [[_btn("♻️ 回主界面", "p_home")]]}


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
        # 兜底：没绑定就直接给主面板，别让「用户功能」把未注册的人卡住
        return (_panel_text(cid), _start_kb(cid))
    uid = b["user_id"]
    name = b["username"]
    exp, left, expired = _expire_info(uid)
    if exp in ("未设置", "未设置（长期）"):
        exp_line = "长期有效"
    elif expired:
        exp_line = f"{exp}（已过期 {-left if left else 0} 天）"
    else:
        exp_line = f"{exp}（还剩 {left} 天）" if left is not None else exp
    bal = _points_balance(uid)
    text = (
        f"👥 <b>用户功能</b>\n"
        f"━━━━━━━━━━━━━━\n"
        f"👤 账号：<b>{_e(name)}</b>\n"
        f"📅 有效期：{_e(exp_line)}\n"
        f"🍒 茉莉币：<b>{bal}</b>\n"
        f"━━━━━━━━━━━━━━\n"
        f"点下面的按钮操作，红色状态代表需要注意。"
    )
    rows = [
        [("🛒 兑换商店", "p_store"), ("🔑 重置密码", "p_pass")],
        [("💠 我的设备", "u_devices"), ("📊 我的配额", "u_quota")],
        [("🎬 显示/隐藏账号", "p_toggle"), ("🍒 我的茉莉币", "u_coins")],
        [("♻️ 回主界面", "p_home")],
    ]
    return text, {"inline_keyboard": [[_btn(t, d) for t, d in r] for r in rows]}


def _store_panel(cid) -> tuple:
    if not _points_on():
        return ("⚠️ 茉莉币系统当前未开启，请联系管理员。", _cancel_kb())
    ensure_invite_schema()
    b = get_binding(cid)
    uid = b["user_id"] if b else None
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
    rows.append([("🔍 查询我的注册码", "p_codes"), ("🗂 全部商品", "u_store")])
    rows.append([("♻️ 回主界面", "p_home")])
    return "\n".join(lines), {"inline_keyboard": [[_btn(t, d) for t, d in r] for r in rows]}


def _panel_send(bot, cid, platform, panel):
    text, kb = panel
    _say(bot, cid, text, platform, kb)


# ---------------- 管理面板（对齐 Sakura 的 gm_ikb_content） ----------------

def _admin_panel(cid) -> tuple:
    open_on = _open_reg_on()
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
    except Exception:
        req_n = 0

    text = (
        f"⚙️ <b>管理菜单</b>{who}\n"
        f"━━━━━━━━━━━━━━\n"
        f"⭕ 自由注册 | {'🟢 已开启' if open_on else '🔴 已关闭'}\n"
        f"🤖 注册天数 | {days} 天\n"
        f"⭕ 注册限制 | {'不限' if limit <= 0 else limit}\n"
        f"🎟 空闲席位 | {seats}\n"
        f"👥 现有用户 | {total}\n"
        f"🎯 待审求片 | {req_n}"
    )
    rows = [
        [("⭕ 注册状态", "p_a_open"), ("🎟 生成注册码", "p_a_gen")],
        [("💊 查询注册码", "p_a_codes"), ("👥 用户列表", "p_a_users:0")],
        [("🏬 兑换设置", "p_a_price"), ("📜 审计日志", "p_a_audit")],
        [("▶️ 正在观看", "p_a_now"), ("🎯 求片审核", "p_a_req")],
        [("👑 白名单", "p_a_wl"), ("💠 设备概览", "p_a_dev")],
        [("🌐 服务器状态", "u_status"), ("🕹️ 主界面", "p_home")],
    ]
    return text, {"inline_keyboard": [[_btn(t, d) for t, d in r] for r in rows]}


def _admin_open_panel() -> tuple:
    open_on = _open_reg_on()
    limit = int(cfg.get("reg_limit") or 0)
    days = int(cfg.get("open_days") or 30)
    total = _emby_user_total()
    seats = _free_seats()

    text = (
        "⭕ <b>注册状态设置</b>\n"
        "━━━━━━━━━━━━━━\n"
        f"自由注册：<b>{'🟢 已开启' if open_on else '🔴 已关闭'}</b>\n"
        f"注册天数：<b>{days}</b> 天\n"
        f"注册限制：<b>{'不限' if limit <= 0 else limit}</b>\n"
        f"现有用户：{total}　空闲邀请码席位：{seats}\n\n"
        "· <b>自由注册</b>：开启后，未注册的人点「👑 创建账户」回一句"
        "「用户名 密码」就能直接开通，不用邀请码。\n"
        "· <b>注册限制</b>：总数上限，0 表示不限；到顶后自动停开。\n"
        "· <b>注册天数</b>：自助建号默认给多少天。"
    )
    rows = [
        [(("🔴 关闭自由注册" if open_on else "🟢 开启自由注册"), "p_a_open_toggle")],
        [(f"🤖 注册天数（{days} 天）", "p_a_days"),
         (f"⭕ 注册限制（{'不限' if limit <= 0 else limit}）", "p_a_limit")],
        [("♻️ 返回管理菜单", "p_admin")],
    ]
    return text, {"inline_keyboard": [[_btn(t, d) for t, d in r] for r in rows]}


def _admin_codes_panel() -> tuple:
    ensure_invite_schema()
    rows = query_db(
        "SELECT code, days, used_count, max_uses, created_at, created_by FROM invitations "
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
            lines.append(
                f"{flag} <code>{_e(r['code'])}</code>  {r['days'] or 30}天 "
                f"{u}/{m}　<i>{_e(who)}</i>"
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
         "「用户名 密码」就能直接开通（仍受注册限制约束）。"
         if new else
         "🔴 <b>自由注册已关闭</b>\n\n新用户只能靠邀请码注册。"),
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


# -------- 生成注册码 --------

def _admin_gen_flow(bot, cid, platform, text):
    s = (text or "").replace("，", " ").replace(",", " ").replace("　", " ").strip()
    parts = [p for p in s.split() if p]
    if not parts:
        return _admin_ask(
            bot, cid, platform, "a_gen",
            "🎟 <b>生成注册码</b>\n\n回一句话：<b>时长</b> + <b>数量</b>\n"
            "例：<code>月 5</code> = 5 个 30 天的码\n\n"
            "时长支持 <code>月 / 季 / 半年 / 年</code>，也可直接写天数。",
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

    from app.services import admin_ops
    try:
        codes = admin_ops.gen_invites(days, count, created_by=f"管理员 {cid}")
    except Exception as e:
        return _say(bot, cid, f"❌ 生成失败：{_e(e)}", platform, _admin_panel(cid)[1])

    base = (cfg.get("panel_url") or "").rstrip("/")
    lines = [f"🎟 <b>已生成 {len(codes)} 个注册码</b>（{days} 天）", "━━━━━━━━━━━━━━"]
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


def _admin_users_panel(page=0) -> tuple:
    from app.services import admin_ops
    users = admin_ops.list_emby_users() or []
    users = sorted(users, key=lambda u: str(u.get("Name") or "").lower())
    per = _ADMIN_PER_PAGE
    pages = max(1, (len(users) + per - 1) // per)
    try:
        page = int(page)
    except (TypeError, ValueError):
        page = 0
    page = max(0, min(page, pages - 1))
    chunk = users[page * per:(page + 1) * per]

    rows, buf = [], []
    for u in chunk:
        pol = u.get("Policy") or {}
        dot = "🔴 " if pol.get("IsDisabled") else "🟢 "
        name = str(u.get("Name") or "?")[:12]
        buf.append((dot + name, f"a_u:{u.get('Id')}"))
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

    text = (
        "👥 <b>用户列表</b>\n"
        "━━━━━━━━━━━━━━\n"
        f"共 <b>{len(users)}</b> 个账号，🟢 正常 / 🔴 已停用。\n"
        "点名字进详情，可续期、停用、删号、发币。"
    )
    return text, {"inline_keyboard": [[_btn(t, d) for t, d in r] for r in rows]}


def _admin_find_user(uid):
    from app.services import admin_ops
    for u in (admin_ops.list_emby_users() or []):
        if str(u.get("Id")) == str(uid):
            return u
    return None


def _admin_user_panel(uid) -> tuple:
    from app.services import admin_ops
    u = _admin_find_user(uid)
    if not u:
        text, kb = _admin_users_panel(0)
        return "❌ 没找到这个账号，可能刚被删除。\n\n" + text, kb
    name = u.get("Name") or "?"
    pol = u.get("Policy") or {}
    dis = bool(pol.get("IsDisabled"))
    meta = admin_ops.get_meta(uid) or {}
    exp, left, _expired = _expire_info(uid)
    pts = int(meta.get("points") or 0)
    vip = "✅" if meta.get("is_vip") else "—"
    cap = pol.get("SimultaneousStreamLimit")
    cap_t = f"{cap} 路" if cap else "默认"
    bind = query_db("SELECT chat_id FROM tg_bindings WHERE user_id = ?", (uid,), one=True)
    bind_t = f"<code>{_e(str(bind['chat_id']))}</code>" if bind else "未绑定"
    exp_t = _e(str(exp))
    if isinstance(left, int) and left > 0:
        exp_t += f"（剩 {left} 天）"

    text = (
        f"👤 <b>{_e(name)}</b>\n"
        "━━━━━━━━━━━━━━\n"
        f"🆔 ID | <code>{_e(str(uid)[:8])}…</code>\n"
        f"🪪 状态 | {'🔴 已停用' if dis else '🟢 正常'}\n"
        f"📅 到期 | {exp_t}\n"
        f"🎫 VIP | {vip}\n"
        f"🧵 并发 | {cap_t}\n"
        f"🍒 茉莉币 | {pts}\n"
        f"💬 TG | {bind_t}"
    )
    rows = [
        [("📅 +30 天", f"a_ud:r30:{uid}"), ("📅 +90 天", f"a_ud:r90:{uid}"), ("📅 +365 天", f"a_ud:r365:{uid}")],
        [(("▶️ 启用" if dis else "⏸ 停用"), f"a_ud:tog:{uid}"), ("🍒 +100 币", f"a_ud:coin:{uid}")],
        [("📺 设备", f"a_ud:dev:{uid}"), ("✂️ 踢下线", f"a_ud:kick:{uid}")],
        [("🗑 删除账号", f"a_udel:{uid}")],
        [("♻️ 返回列表", "a_users:0")],
    ]
    return text, {"inline_keyboard": [[_btn(t, d) for t, d in r] for r in rows]}


def _admin_user_do(bot, cid, platform, op, uid):
    from app.services import admin_ops
    u = _admin_find_user(uid)
    name = (u or {}).get("Name") or str(uid)[:8]

    if op == "dev":
        devs = []
        try:
            devs = admin_ops.list_devices(uid) or []
        except Exception as e:
            logger.warning(f"[管理] 设备接口不可用，改走兜底: {e}")
        if not devs:
            devs = _devices_from_api(uid) or []
        lines = [f"📺 <b>{_e(name)} 的设备</b>", "━━━━━━━━━━━━━━"]
        if not devs:
            lines.append("没有设备记录，或设备接口这会儿不通。")
        for d in devs[:8]:
            nm = d.get("Name") or d.get("name") or d.get("DeviceName") or "未知设备"
            app = d.get("AppName") or d.get("client") or ""
            last = str(d.get("DateLastActivity") or d.get("last") or "")[:19].replace("T", " ")
            lines.append(f"• {_e(str(nm))} {('· ' + _e(str(app))) if app else ''}\n  <i>{_e(last)}</i>")
        return _say(bot, cid, "\n".join(lines), platform, _admin_user_panel(uid)[1])

    msg = ""
    if op in ("r30", "r90", "r365"):
        days = {"r30": 30, "r90": 90, "r365": 365}[op]
        r = admin_ops.renew_user(uid, days)
        msg = f"📅 <b>{_e(name)}</b> 续期 <b>{days}</b> 天，到期日 → <b>{_e(str(r.get('expire')))}</b>"
    elif op == "tog":
        cur = bool(((u or {}).get("Policy") or {}).get("IsDisabled"))
        admin_ops.set_disabled(uid, not cur)
        msg = f"{'▶️ 已启用' if cur else '⏸ 已停用'} <b>{_e(name)}</b>"
    elif op == "coin":
        bal = _add_points(uid, name, 100, "管理员发放")
        msg = f"🍒 <b>{_e(name)}</b> +100 币，当前余额 <b>{bal}</b>"
    elif op == "kick":
        n = admin_ops.kick_user_sessions(uid)
        msg = f"✂️ 已中止 <b>{_e(name)}</b> 的 <b>{n}</b> 个播放会话"
    else:
        return _say(bot, cid, "未知操作。", platform, _admin_user_panel(uid)[1])

    _say(bot, cid, msg, platform, _admin_user_panel(uid)[1])


def _admin_user_del_confirm(uid) -> tuple:
    u = _admin_find_user(uid)
    name = (u or {}).get("Name") or str(uid)[:8]
    text = (
        f"⚠️ <b>确认删除账号</b>\n"
        "━━━━━━━━━━━━━━\n"
        f"用户：<b>{_e(name)}</b>\n"
        f"ID：<code>{_e(str(uid)[:8])}…</code>\n\n"
        "删除后 Emby 账号、绑定关系都会没了，<b>不可恢复</b>。"
    )
    rows = [
        [("🗑 确认删除", f"a_udely:{uid}")],
        [("↩️ 不删了", f"a_u:{uid}")],
    ]
    return text, {"inline_keyboard": [[_btn(t, d) for t, d in r] for r in rows]}


def _admin_user_del_do(bot, cid, platform, uid):
    from app.services import admin_ops
    u = _admin_find_user(uid)
    name = (u or {}).get("Name") or str(uid)[:8]
    try:
        admin_ops.delete_user(uid)
        query_db("DELETE FROM tg_bindings WHERE user_id = ?", (uid,))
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

def _admin_req_panel() -> tuple:
    try:
        rows = query_db(
            "SELECT tmdb_id, title, year, season, media_type, created_at "
            "FROM media_requests WHERE status = 0 ORDER BY created_at DESC LIMIT 6"
        ) or []
    except Exception:
        rows = []
    lines = ["🎯 <b>求片审核</b>", "━━━━━━━━━━━━━━"]
    if not rows:
        lines.append("没有待处理的求片。")
    for r in rows:
        title = r["title"] if "title" in r.keys() else ""
        season = int((r["season"] if "season" in r.keys() else 0) or 0)
        year = r["year"] if "year" in r.keys() else ""
        at = str(r["created_at"] if "created_at" in r.keys() else "")[:16].replace("T", " ")
        nm = f"{title} 第{season}季" if season else str(title)
        lines.append(f"• <b>{_e(str(nm))}</b> {('(' + _e(str(year)) + ')') if year else ''}\n  <i>{_e(at)}</i>")

    rows_kb = []
    for r in rows[:4]:
        tid = r["tmdb_id"] if "tmdb_id" in r.keys() else 0
        sea = int((r["season"] if "season" in r.keys() else 0) or 0)
        nm = (r["title"] if "title" in r.keys() else "?") or "?"
        short = str(nm)[:6] + ("第%d季" % sea if sea else "")
        rows_kb.append([(f"✅ {short}", f"a_req_ok:{tid}_{sea}"), (f"✖️ {short}", f"a_req_no:{tid}_{sea}")])
    rows_kb.append([("♻️ 返回管理菜单", "p_admin")])
    return "\n".join(lines), {"inline_keyboard": [[_btn(t, d) for t, d in r] for r in rows_kb]}


def _admin_req_do(bot, cid, platform, ok: bool, tmdb_id, season):
    try:
        tid = int(tmdb_id)
        sea = int(season or 0)
    except (TypeError, ValueError):
        return _panel_send(bot, cid, platform, _admin_req_panel())
    query_db(
        "UPDATE media_requests SET status = ?, updated_at = CURRENT_TIMESTAMP "
        "WHERE tmdb_id = ? AND season = ?",
        (1 if ok else 3, tid, sea),
    )
    from app.services import admin_ops
    admin_ops.audit("求片审核", f"tmdb={tid} s={sea}", "通过" if ok else "拒绝", source="bot")
    try:
        row = query_db(
            "SELECT u.user_id, r.title FROM media_requests r "
            "JOIN request_users u ON u.tmdb_id = r.tmdb_id AND u.season = r.season "
            "WHERE r.tmdb_id = ? AND r.season = ?",
            (tid, sea), one=True,
        )
        if row:
            chat = chat_of_user(row["user_id"])
            if chat:
                bot.send_message(
                    chat,
                    f"{'✅ 你的求片已通过' if ok else '❌ 你的求片被拒绝了'}：<b>{_e(str(row['title']))}</b>",
                    platform="tg",
                )
    except Exception as e:
        logger.warning(f"[求片] 通知用户失败: {e}")
    _panel_send(bot, cid, platform, _admin_req_panel())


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
    try:
        res = requests.get(f"{_emby_base()}/emby/Devices", headers=_emby_headers(), timeout=20)
        items = (res.json() or {}).get("Items") or []
    except Exception as e:
        logger.warning(f"[管理] 设备概览获取失败: {e}")
        items = []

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
    uid, uname = b["user_id"], b["username"]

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
            f"发 /checkin 每天领币。",
            platform, _cancel_kb(),
        )

    from app.services import admin_ops
    try:
        r = admin_ops.renew_user(uname, days)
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
    uid, uname = b["user_id"], b["username"]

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
    try:
        codes = admin_ops.gen_invites(days, count, created_by=uname)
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
        f"💰 花费 {cost} 币，余额 <b>{new_bal}</b>",
        "",
        "<b>你的注册码</b>",
    ]
    for c in codes:
        lines.append(f"• <code>{_e(c)}</code>")
    if base:
        lines += ["", f"注册页：{base}/invite/{codes[0]}"]
    lines += ["", "给朋友发：<code>/register 注册码 用户名 密码</code>"]
    _say(bot, cid, "\n".join(lines), platform, _cancel_kb())
    _notify_admins(
        bot,
        f"🎁 <b>商店兑换</b>\n\n👤 {_e(uname)}\n🎟 注册码 {plan}×{count}（{days} 天）\n"
        f"💰 {cost} 币\n码：{', '.join(codes)}",
    )


def _flow_passwd(bot, cid, platform, text):
    parts = (text or "").split()
    if len(parts) < 2:
        return _ask(
            bot, cid, platform, "passwd",
            "🔑 <b>重置密码</b>\n\n"
            "请回一句话：<code>旧密码 新密码</code>\n"
            "例：<code>old12345 new2026</code>",
        )
    cmd_passwd(bot, cid, parts, platform)


def _flow_create(bot, cid, platform, text):
    """未注册用户直接建号（仅在管理员开放名额时可用）。"""
    if get_binding(cid):
        return _say(bot, cid, "ℹ️ 你已经绑定账号了，一个 Telegram 号只能绑一个。", platform, _start_kb(cid))

    limit_txt, seats = _reg_quota()
    if limit_txt == "不限" or seats <= 0:
        return _say(
            bot, cid,
            "🔒 <b>当前未开放自助建号</b>\n\n"
            "开通账号需要一枚注册码，请找管理员索取。\n\n"
            "拿到码后发：<code>/register 注册码 用户名 密码</code>",
            platform, _start_kb(cid),
        )

    parts = (text or "").split()
    if len(parts) < 2:
        return _ask(
            bot, cid, platform, "create",
            f"👑 <b>创建账户</b>\n\n"
            f"当前还剩 <b>{seats}</b> 个名额。\n\n"
            f"请回一句话：<code>用户名 密码</code>\n"
            f"例：<code>zhangsan pulse2026</code>\n\n"
            f"<b>密码要求</b>\n{describe_rules()}",
        )

    username, password = parts[0], " ".join(parts[1:])
    ok, why = check_password(password, username)
    if not ok:
        return _ask(
            bot, cid, platform, "create",
            f"❌ <b>密码不符合要求</b>\n\n{_e(why)}\n\n"
            f"<b>密码要求</b>\n{describe_rules()}\n\n"
            f"重新发送：<code>用户名 密码</code>",
        )

    days = int(cfg.get("open_days") or 30)
    ok, res = _create_emby_user(username, password, days)
    if not ok:
        return _ask(
            bot, cid, platform, "create",
            f"❌ 创建失败：{_e(res)}\n\n换个用户名再发一次：<code>用户名 密码</code>",
        )

    _save_binding(cid, res, username)
    _say(
        bot, cid,
        f"🎉 <b>开通成功</b>\n\n"
        f"👤 账号：<b>{_e(username)}</b>\n"
        f"📅 有效期：<b>{days}</b> 天\n"
        f"已自动绑定本 Telegram 号。\n\n"
        f"现在可以在 Emby 客户端登录了。",
        platform, _start_kb(cid),
    )
    _notify_admins(bot, f"🆕 <b>自助建号</b>\n\n👤 {_e(username)}\n📅 {days} 天\nTG：<code>{_e(str(cid))}</code>")


def _flow_unban(bot, cid, platform):
    """兑换解封：仅针对被停用的账号。"""
    b = get_binding(cid)
    if not b:
        return _say(bot, cid, "🔒 请先绑定账号。", platform, _start_kb(cid))
    uid, uname = b["user_id"], b["username"]

    from app.services import admin_ops
    users = admin_ops.list_emby_users()
    me = next((u for u in users if str(u.get("Id")) == str(uid)), None)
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
        admin_ops.set_disabled(uname, False)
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
    uid, uname = b["user_id"], b["username"]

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
        admin_ops.set_expire(uname, "2099-12-31")
        admin_ops.set_vip(uname, True)
        admin_ops.set_disabled(uname, False)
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
        "SELECT code, days, used_count, max_uses, created_at FROM invitations "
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
            f"{used}/{mx}  {flag}"
        )
    lines += ["", "分享给朋友：<code>/register 注册码 用户名 密码</code>"]
    _say(bot, cid, "\n".join(lines), platform, _cancel_kb())


# ---------------- 待输入消息接管 ----------------

def handle_pending(text, cid, platform, bot) -> bool:
    """返回 True 表示这条消息已被面板流程消费。

    由 bot_service._handle_message 在命令分发之前调用。
    """
    st = _pending_get(cid)
    if not st:
        return False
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
    try:
        if action == "renew":
            _flow_renew(bot, cid, platform, text)
        elif action == "invite":
            _flow_invite(bot, cid, platform, text)
        elif action == "passwd":
            _flow_passwd(bot, cid, platform, text)
        elif action == "create":
            _flow_create(bot, cid, platform, text)
        elif action.startswith("a_"):
            if not _is_admin(cid):
                return False
            if action == "a_gen":
                _admin_gen_flow(bot, cid, platform, text)
            elif action == "a_days":
                _admin_days_flow(bot, cid, platform, text)
            elif action == "a_limit":
                _admin_limit_flow(bot, cid, platform, text)
            elif action == "a_price":
                _admin_price_flow(bot, cid, platform, text, (st.get("extra") or {}).get("kind"))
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
    from app.services import admin_ops
    users = admin_ops.list_emby_users()
    me = next((u for u in users if str(u.get("Id")) == str(b["user_id"])), None)
    if not me:
        return _say(bot, cid, "❌ 在 Emby 里没找到你的账号。", platform, _cancel_kb())
    disabled = bool((me.get("Policy") or {}).get("IsDisabled"))
    if disabled:
        text = (
            "🎬 <b>账号当前：已隐藏</b>\n\n"
            "隐藏状态下无法登录观看。点下面按钮恢复。"
        )
        rows = [[("✅ 恢复显示", "p_toggle:on")], [("♻️ 回主界面", "p_home")]]
    else:
        text = (
            "🎬 <b>账号当前：正常显示</b>\n\n"
            "隐藏后你自己也登不上，需要管理员或点按钮才能恢复。\n"
            "确认要隐藏吗？"
        )
        rows = [[("✖️ 确认隐藏", "p_toggle:off")], [("♻️ 回主界面", "p_home")]]
    return _say(bot, cid, text, platform, {"inline_keyboard": [[_btn(t, d) for t, d in r] for r in rows]})


def _flow_toggle_do(bot, cid, platform, on: bool):
    b = get_binding(cid)
    if not b:
        return _say(bot, cid, "🔒 请先绑定账号。", platform, _start_kb(cid))
    from app.services import admin_ops
    try:
        admin_ops.set_disabled(b["username"], not on)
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
    "start": cmd_start,
    "help": cmd_help,
    "bind": cmd_bind,
    "unbind": cmd_unbind,
    "me": cmd_me,
    "quota": cmd_quota,
    "mydevices": cmd_mydevices,
    "device": cmd_mydevices,
    "dev": cmd_mydevices,
    "passwd": cmd_passwd,
    "pass": cmd_passwd,
    "status": cmd_status,
    "latest": cmd_latest,
    "hot": cmd_hot,
    "checkin": cmd_checkin,
    "requests": cmd_requests,
    "register": cmd_register,
    "coins": cmd_coins,
    "balance": cmd_coins,
    "store": cmd_store,
    "shop": cmd_store,
    "rank": cmd_rank,
    "count": cmd_count,
    "myinfo": cmd_me,
    "cancel": cmd_cancel,
    # 管理端也用 /invite，这里不重复注册，避免冲突
}

# 这些命令是所有会员都能用的（不需要绑定）
PUBLIC_CMDS = {"start", "help", "bind", "register", "status", "latest", "hot", "unbind", "count", "cancel"}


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

    handler = _HANDLERS.get(cmd)
    if not handler:
        return False

    # start 每次都允许，保证任何时候都能回到主菜单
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
            "回一句话：<b>时长</b> + <b>数量</b>\n"
            "例：<code>月 5</code> = 5 个 30 天的码\n"
            "<code>季 2</code> = 2 个 90 天的码\n\n"
            "时长支持 <code>月 / 季 / 半年 / 年</code>，也可直接写天数。",
        )
    elif sub == "codes":
        _pending_clear(cid)
        text, _kb = _admin_codes_panel()
        kb = {"inline_keyboard": [
            [_btn("🧹 清空没用过的码", "p_a_codes_clear")],
            [_btn("🎟 再生成一批", "p_a_gen"), _btn("♻️ 返回管理菜单", "p_admin")],
        ]}
        _say(bot, cid, text, platform, kb)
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
    elif sub == "req":
        _pending_clear(cid)
        _panel_send(bot, cid, platform, _admin_req_panel())
    elif sub.startswith("req_ok:") or sub.startswith("req_no:"):
        ok = sub.startswith("req_ok:")
        payload = sub.split(":", 1)[1]
        tid, sea = (payload.split("_") + ["0"])[:2]
        _admin_req_do(bot, cid, platform, ok, tid, sea)
    else:
        logger.info(f"[面板] 未知管理动作 a_{sub}")
        _say(bot, cid, "该按钮已失效，点「⚙️ 管理菜单」刷新。", platform, _admin_panel(cid)[1])


def _handle_panel_cb(action: str, cid, bot, platform="tg"):
    """多级面板按钮（p_ 前缀）。"""
    if action == "home":
        _pending_clear(cid)
        cmd_start(bot, cid, [], platform)
    elif action == "members":
        _pending_clear(cid)
        _panel_send(bot, cid, platform, _member_panel(cid))
    elif action == "store":
        _pending_clear(cid)
        _panel_send(bot, cid, platform, _store_panel(cid))
    elif action == "cancel":
        _pending_clear(cid)
        _say(bot, cid, "❎ 已取消，发 /start 回主界面。", platform, _cancel_kb())
    elif action == "server":
        cmd_status(bot, cid, [], platform)
    elif action == "admin":
        if _is_admin(cid):
            _pending_clear(cid)
            _panel_send(bot, cid, platform, _admin_panel(cid))
        else:
            _say(bot, cid, "❌ 你不是管理员。", platform)
    elif action == "noop":
        pass
    elif action.startswith("a_"):
        if not _is_admin(cid):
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
    elif action == "pass":
        _ask(
            bot, cid, platform, "passwd",
            "🔑 <b>重置密码</b>\n\n"
            "请回一句话：<code>旧密码 新密码</code>\n"
            "例：<code>old12345 pulse2026</code>\n\n"
            f"<b>新密码要求</b>\n{describe_rules()}",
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


def handle_callback(cq, bot) -> bool:
    """处理菜单按钮回调。返回 True 表示已消费。"""
    data = (cq.get("data") or "")
    if data.startswith("rb_"):
        return _handle_rebind_callback(cq, bot)
    if not (data.startswith("u_") or data.startswith("p_")):
        return False

    cid = str(cq["message"]["chat"]["id"])
    try:
        requests.post(
            f"https://api.telegram.org/bot{cfg.get('tg_bot_token')}/answerCallbackQuery",
            json={"callback_query_id": cq.get("id")}, timeout=5,
        )
    except Exception:
        pass

    if data.startswith("p_"):
        try:
            _handle_panel_cb(data[2:], cid, bot)
        except Exception as e:
            logger.error(f"[面板] 回调 {data} 异常: {e}\n{traceback.format_exc()}")
            _say(bot, cid, f"❌ 操作失败：{_e(e)}", "tg")
        return True

    action = data[2:]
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
        cmd_store(bot, cid, [], "tg")
    elif action == "rank":
        cmd_rank(bot, cid, [], "tg")
    elif action == "requests":
        cmd_requests(bot, cid, [], "tg")
    elif action == "help":
        cmd_help(bot, cid, [], "tg")
    elif action == "bind_help":
        _bind_help(bot, cid, "tg")
    elif action == "reg_code":
        _reg_code_hint(bot, cid, "tg")
    elif action == "create":
        _pending_clear(cid)
        _flow_create(bot, cid, "tg", "")
    elif action == "rebind":
        _rebind(bot, cid, "tg")
    elif action == "devices":
        cmd_mydevices(bot, cid, [], "tg")
    elif action == "quota":
        cmd_quota(bot, cid, [], "tg")
    elif action == "status":
        cmd_status(bot, cid, [], "tg")
    else:
        return False
    return True


USER_COMMANDS_META = [
    {"command": "start", "description": "🏠 主菜单"},
    {"command": "bind", "description": "🔗 绑定账号"},
    {"command": "me", "description": "👤 我的信息"},
    {"command": "quota", "description": "📊 我的配额"},
    {"command": "mydevices", "description": "📺 观看记录与设备"},
    {"command": "passwd", "description": "🔑 修改密码"},
    {"command": "status", "description": "📡 服务器状态"},
    {"command": "latest", "description": "🆕 最新入库"},
    {"command": "hot", "description": "🔥 热播榜"},
    {"command": "checkin", "description": "✅ 每日签到"},
    {"command": "coins", "description": "🍒 我的茉莉币"},
    {"command": "store", "description": "🛒 茉莉币商城"},
    {"command": "rank", "description": "🏆 观看排行榜"},
    {"command": "count", "description": "📚 媒体库统计"},
    {"command": "requests", "description": "🎯 我的求片"},
    {"command": "register", "description": "📝 注册账号"},
    {"command": "cancel", "description": "❎ 取消当前操作"},
    {"command": "help", "description": "❓ 帮助"},
]
