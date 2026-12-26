"""Telegram 管理命令层。

挂载方式：由 bot_service.NotificationBot._handle_message 在分发链最前面调用
`handle_command(text, cid, platform, self)`，命中返回 True 即消费掉这条消息。

只做「解析参数 + 渲染回复」，真正的动作全部走 admin_ops，
保证 Telegram 与 REST 两条入口的行为完全一致。
"""

from __future__ import annotations

import datetime
import html
import logging
import secrets
import traceback
from typing import Callable, Optional

import requests

from app.core.config import cfg
from app.services import admin_ops
from app.services.admin_ops import OpError

logger = logging.getLogger("uvicorn")

MAX_LIST = 30


# ==============================================================
# 权限
# ==============================================================

def admin_ids() -> list:
    raw = str(cfg.get("tg_chat_id", "") or "")
    return [c.strip() for c in raw.replace("，", ",").split(",") if c.strip()]


def is_admin(cid) -> bool:
    ids = admin_ids()
    if not ids:
        return False
    return str(cid).strip() in ids


def _say(bot, cid, text: str, platform="tg", reply_markup=None):
    try:
        if reply_markup is not None:
            bot.send_message(cid, text, platform=platform, reply_markup=reply_markup)
        else:
            bot.send_message(cid, text, platform=platform)
    except Exception as e:
        logger.warning(f"[管理命令] 发送失败: {e}")


def _e(s) -> str:
    return html.escape(str(s or ""), quote=False)


# ==============================================================
# 格式化
# ==============================================================

def _fmt_account(u: dict, meta: dict) -> str:
    name = _e(u.get("Name"))
    flags = []
    if (u.get("Policy") or {}).get("IsDisabled"):
        flags.append("🚫停用")
    if meta.get("is_vip"):
        flags.append("💎VIP")
    exp = meta.get("expire_date")
    tail = f" | 到期 {exp}" if exp else " | 长期"
    if meta.get("max_concurrent") is not None:
        tail += f" | 并发{meta['max_concurrent']}"
    flag_str = (" " + " ".join(flags)) if flags else ""
    return f"• {name}{flag_str}{tail}"


def _device_rows(devices: list) -> list:
    devices = sorted(devices, key=lambda d: str(d.get("LastActivityDate") or ""), reverse=True)
    return devices


def _accounts_all(include_disabled: bool = True) -> list:
    """跨两台列出账号：[(which, user)]，两台同名（通用账号）只保留常规那条。"""
    out = []
    seen = set()
    try:
        insts = admin_ops._instances()
    except Exception:
        insts = [1]
    for w in insts:
        try:
            users = admin_ops.list_emby_users(which=w) or []
        except OpError:
            if w == 1:
                raise
            continue
        for u in users:
            if not include_disabled and (u.get("Policy") or {}).get("IsDisabled"):
                continue
            key = str(u.get("Name") or "").strip().lower()
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            out.append((w, u))
    return out


_SCOPE_ALIASES = {
    "1": "1", "常规": "1", "仅常规": "1",
    "2": "2", "追新": "2", "仅追新": "2",
    "both": "both", "通用": "both",
}


def _pull_scope_tokens(args):
    """从参数里摘出线路词（常规 / 追新 / 通用），返回 (剩余参数, scope)。"""
    rest, scope = [], "1"
    for tok in (args or []):
        k = str(tok or "").strip().lower()
        if k in _SCOPE_ALIASES:
            scope = _SCOPE_ALIASES[k]
        else:
            rest.append(tok)
    return rest, scope


# ==============================================================
# 命令实现
# ==============================================================

def cmd_new(bot, cid, args, platform):
    if not args:
        return _say(bot, cid, "用法：<code>/new 用户名 [天数] [密码] [常规|追新|通用]</code>\n例：<code>/new zhangsan 30</code>\n追新号：<code>/new zhangsan 30 追新</code>", platform)

    rest, scope = _pull_scope_tokens(args)
    if not rest:
        return _say(bot, cid, "❌ 缺少用户名", platform)
    name = rest[0]
    days = None
    password = None

    if len(rest) >= 2:
        try:
            days = int(rest[1])
        except ValueError:
            # 第二个参数不是数字，当作密码
            password = rest[1]
    if len(rest) >= 3:
        password = rest[2]

    try:
        if scope == "both":
            create_fn = getattr(admin_ops, "create_user_both", None)
            if create_fn is None:
                raise OpError("当前版本不支持一次创建通用账号")
            r = create_fn(name, days=days, password=password)
        else:
            r = admin_ops.create_user(name, days=days, password=password, which=int(scope))
    except OpError as e:
        return _say(bot, cid, f"❌ {_e(e)}", platform)

    scope_txt = {"1": "仅常规", "2": "仅追新", "both": "通用（常规 + 追新）"}.get(scope, "仅常规")
    msg = (
        f"✅ <b>开户成功</b>\n\n"
        f"👤 用户名：<code>{_e(r['name'])}</code>\n"
        f"🌐 线路：{scope_txt}\n"
        f"🔑 密码：<code>{_e(r['password'])}</code>\n"
        f"📅 到期：{_e(r['expire']) if r['expire'] else '长期有效'}\n"
    )
    if r.get("max_concurrent") is not None:
        msg += f"🎚 并发上限：{r['max_concurrent']}\n"
    msg += "\n密码请立即转发给用户，聊天记录里撤回也不影响账号。"
    _say(bot, cid, msg, platform)


def cmd_clearcode(bot, cid, args, platform):
    """管理员清空安全码：用户设错/泄露后可回到「未设置」重新设一次。"""
    if not args:
        return _say(bot, cid,
                    "用法：<code>/clearcode 用户名</code>\n"
                    "清空后用户回到「未设置」，自己发 <code>/safecode set 当前密码 安全码</code> 重设。\n"
                    "安全码设定后用户不能自行修改，只能这样清。", platform)
    try:
        _w, u = admin_ops.resolve_user_any(args[0])
        uid = admin_ops._canon_uid(u)
    except OpError as e:
        return _say(bot, cid, f"❌ {_e(e)}", platform)
    name = u.get("Name") or args[0]
    from app.services.bot_user import _sec_clear, _sec_get
    had = bool(_sec_get(uid))
    _sec_clear(uid)
    admin_ops.audit("admin_clear_safecode", name, f"chat_id={cid} had={had}", source="bot")
    return _say(
        bot, cid,
        f"✅ <b>安全码已清空</b>\n\n"
        f"👤 用户：<code>{_e(name)}</code>\n"
        f"{'🔓 原有安全码已作废' if had else 'ℹ️ 该用户原本就没设安全码'}\n\n"
        f"让用户自己发：<code>/safecode set 当前密码 新安全码</code>\n"
        f"（6 位数字就行，设完又会锁定）",
        platform,
    )


def cmd_testchan(bot, cid, args, platform):
    """逐个试发到「通知频道」列表，返回 Telegram 的真实错误，方便排查权限问题。

    bot 自带的发件层把所有异常都吞掉了（发到频道失败不会报错），
    所以这里绕过去直接打 API，把 description 原样回显。
    """
    import requests

    notifier = getattr(bot, "notifier", bot)
    rows = notifier.channel_targets("movie") if hasattr(notifier, "channel_targets") else []
    if not rows:
        return _say(
            bot, cid,
            "ℹ️ 「频道列表」里没有启用的频道。\n\n"
            "网页 → 机器人设置 → 新资源入库通知 → 频道列表 → 添加，"
            "填 <code>-100</code> 开头的频道 ID。",
            platform,
        )

    # 必须用「真正发频道」的那个 token：配了 channel_bot_token 时主 bot 可能压根不在频道里
    if hasattr(notifier, "_channel_token"):
        token = notifier._channel_token()
    else:
        token = cfg.get("tg_bot_token") or ""
    if not token:
        return _say(bot, cid, "❌ 没有可用的 bot token（主 token 和频道发送 bot 都是空的）", platform)

    proxy = cfg.get("proxy_url") or ""
    proxies = {"http": proxy, "https": proxy} if proxy else None
    lines = []
    for r in rows:
        c_id = r["chat_id"]
        name = r.get("name") or c_id
        try:
            resp = requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": c_id,
                      "text": "🔔 频道连通性测试\n收到这条就说明入库通知能发到这里"},
                proxies=proxies, timeout=15,
            )
            try:
                j = resp.json()
            except Exception:
                j = {}
            if resp.status_code == 200 and j.get("ok"):
                lines.append(f"✅ <code>{_e(name)}</code> 发送成功")
            else:
                desc = j.get("description") or f"HTTP {resp.status_code}"
                lines.append(f"❌ <code>{_e(name)}</code> {_e(desc)}")
        except Exception as ex:
            lines.append(f"❌ <code>{_e(name)}</code> {_e(type(ex).__name__)}")

    body = "\n".join(lines)
    tip = ("\n\n<i>失败常见原因：bot 没被拉进频道、不是管理员、"
           "或没给「发布消息」权限。</i>")
    return _say(bot, cid, f"🔎 <b>频道连通性检查</b>（共 {len(rows)} 个）\n\n{body}{tip}", platform)


def cmd_reset(bot, cid, args, platform):
    if not args:
        return _say(bot, cid, "用法：<code>/reset 用户名 [新密码]</code>", platform)
    try:
        r = admin_ops.reset_password(args[0], args[1] if len(args) > 1 else None)
    except OpError as e:
        return _say(bot, cid, f"❌ {_e(e)}", platform)
    _say(bot, cid, f"✅ <b>{_e(r['name'])}</b> 的密码已重置\n🔑 <code>{_e(r['password'])}</code>", platform)


def cmd_renew(bot, cid, args, platform):
    if len(args) < 2:
        return _say(bot, cid, "用法：<code>/renew 用户名 天数</code>", platform)
    try:
        r = admin_ops.renew_user(args[0], int(args[1]))
    except ValueError:
        return _say(bot, cid, "❌ 天数必须是数字", platform)
    except OpError as e:
        return _say(bot, cid, f"❌ {_e(e)}", platform)
    _say(bot, cid, f"✅ <b>{_e(r['name'])}</b> 已续期 {r['days']} 天\n📅 新到期：{_e(r['expire'])}", platform)


def cmd_expire(bot, cid, args, platform):
    if len(args) < 2:
        return _say(bot, cid, "用法：<code>/expire 用户名 2026-12-31</code>\n清除：<code>/expire 用户名 clear</code>", platform)
    try:
        r = admin_ops.set_expire(args[0], args[1])
    except OpError as e:
        return _say(bot, cid, f"❌ {_e(e)}", platform)
    _say(bot, cid, f"✅ <b>{_e(r['name'])}</b> 到期日 → {_e(r['expire']) or '长期'}", platform)


def cmd_users(bot, cid, args, platform):
    kw = args[0] if args else ""
    try:
        entries = _accounts_all()
    except OpError as e:
        return _say(bot, cid, f"❌ {_e(e)}", platform)

    if kw:
        entries = [(w, u) for w, u in entries
                   if kw.lower() in str(u.get("Name", "")).lower()]
    entries = sorted(entries, key=lambda x: (str(x[1].get("Name", "")).lower(), x[0]))

    if not entries:
        return _say(bot, cid, "没有匹配的账号", platform)

    multi = len({w for w, _u in entries}) > 1
    shown = entries[:MAX_LIST]
    lines = []
    for w, u in shown:
        try:
            # 并发上限按台独立：优先读该实例自己的行；共享字段（到期/VIP）两台已镜像一致
            meta = admin_ops.get_meta(u.get("Id"))
            if not meta:
                meta = admin_ops.get_meta(admin_ops._canon_uid(u))
        except Exception:
            meta = admin_ops.get_meta(u.get("Id"))
        tag = f"[{'追新' if w == 2 else '常规'}] " if multi else ""
        lines.append(tag + _fmt_account(u, meta or {}))
    head = f"👥 <b>账号总览</b>（{len(entries)} 个）\n"
    tail = f"\n\n仅显示前 {MAX_LIST} 个，用 <code>/users 关键词</code> 过滤" if len(entries) > MAX_LIST else ""
    _say(bot, cid, head + "\n".join(lines) + tail, platform)


def cmd_user(bot, cid, args, platform):
    if not args:
        return _say(bot, cid, "用法：<code>/user 用户名</code>", platform)
    try:
        w, u = admin_ops.resolve_user_any(args[0])
        canon = admin_ops._canon_uid(u)
        st = admin_ops.get_device_state(u["Id"], which=w)
        # 当前详情这台 Emby 的行：并发上限按台独立
        meta = admin_ops.get_meta(u["Id"]) or admin_ops.get_meta(canon)
        devices = admin_ops.list_devices(u["Id"], which=w)
        try:
            sibs = admin_ops._siblings(u, exclude=w)
        except Exception:
            sibs = []
    except OpError as e:
        return _say(bot, cid, f"❌ {_e(e)}", platform)

    policy = u.get("Policy") or {}
    device_rule = "不限设备" if st["allow_all"] else "白名单 %d 台" % len(st["enabled"])
    cap = meta.get("max_concurrent")
    line_txt = "通用（常规 + 追新）" if sibs else ("追新" if w == 2 else "常规")
    msg = [
        f"👤 <b>{_e(u.get('Name'))}</b>",
        f"🌐 线路：{line_txt}",
        f"ID：<code>{_e(u.get('Id'))}</code>",
        f"状态：{'🚫 停用' if st['disabled'] else '✅ 启用'}",
        f"播放权限：{'✅ 允许' if st['playback'] else '🚫 已关闭'}",
        f"设备限制：{device_rule}",
        f"到期：{_e(meta.get('expire_date')) or '长期'}",
        f"并发上限：{cap if cap is not None else '默认'}（{'追新' if w == 2 else '常规'}独立）",
        f"VIP：{'💎 是' if meta.get('is_vip') else '否'}",
        f"设备数：{len(devices)}",
        f"管理员：{'是' if policy.get('IsAdministrator') else '否'}",
    ]
    _say(bot, cid, "\n".join(msg), platform)


def cmd_ban(bot, cid, args, platform):
    if not args:
        return _say(bot, cid, "用法：<code>/ban 用户名</code>", platform)
    try:
        r = admin_ops.set_disabled(args[0], True)
    except OpError as e:
        return _say(bot, cid, f"❌ {_e(e)}", platform)
    _say(bot, cid, f"🚫 <b>{_e(r['name'])}</b> 已停用（保留账号与数据）", platform)


def cmd_unban(bot, cid, args, platform):
    if not args:
        return _say(bot, cid, "用法：<code>/unban 用户名</code>", platform)
    try:
        r = admin_ops.set_disabled(args[0], False)
    except OpError as e:
        return _say(bot, cid, f"❌ {_e(e)}", platform)
    _say(bot, cid, f"✅ <b>{_e(r['name'])}</b> 已恢复启用", platform)


def cmd_del(bot, cid, args, platform):
    if len(args) < 2 or args[1].lower() not in ("confirm", "确认"):
        who = args[0] if args else "用户名"
        return _say(
            bot, cid,
            f"⚠️ 删除不可恢复，账号与观看记录一起消失。\n确认请发：<code>/del {_e(who)} confirm</code>",
            platform,
        )
    try:
        r = admin_ops.delete_user(args[0])
    except OpError as e:
        return _say(bot, cid, f"❌ {_e(e)}", platform)
    _say(bot, cid, f"🗑 <b>{_e(r['name'])}</b> 已删除", platform)


def cmd_cap(bot, cid, args, platform):
    if len(args) < 2:
        return _say(bot, cid, "用法：<code>/cap 用户名 并发数 [常规|追新]</code>\n例：<code>/cap zhangsan 3 追新</code>（不写默认常规；并发按台独立）", platform)
    which = None
    rest = []
    for tok in args:
        k = str(tok or "").strip().lower()
        if k in ("2", "追新", "仅追新"):
            which = 2
        elif k in ("1", "常规", "仅常规"):
            which = 1
        elif k in ("both", "通用"):
            which = None
        else:
            rest.append(tok)
    if len(rest) < 2:
        return _say(bot, cid, "用法：<code>/cap 用户名 并发数 [常规|追新]</code>", platform)
    try:
        r = admin_ops.set_concurrent(rest[0], int(rest[1]), which=which)
    except ValueError:
        return _say(bot, cid, "❌ 并发数必须是数字", platform)
    except OpError as e:
        return _say(bot, cid, f"❌ {_e(e)}", platform)
    _w_lbl = "追新" if int(r.get("which") or 1) == 2 else "常规"
    _say(bot, cid, f"🎚 <b>{_e(r['name'])}</b>（{_w_lbl}）并发上限 → {r['max_concurrent']}（仅此台生效）", platform)


def cmd_vip(bot, cid, args, platform):
    if len(args) < 2:
        return _say(bot, cid, "用法：<code>/vip 用户名 on|off</code>", platform)
    on = args[1].lower() in ("on", "1", "true", "是")
    try:
        r = admin_ops.set_vip(args[0], on, by=str(cid))
    except OpError as e:
        return _say(bot, cid, f"❌ {_e(e)}", platform)
    _say(bot, cid, f"💎 <b>{_e(r['name'])}</b> VIP → {'开' if on else '关'}", platform)


def cmd_devices(bot, cid, args, platform):
    if not args:
        return _say(bot, cid, "用法：<code>/devices 用户名</code>", platform)
    try:
        w, u = admin_ops.resolve_user_any(args[0])
        devices = _device_rows(admin_ops.list_devices(u["Id"], which=w))
        st = admin_ops.get_device_state(u["Id"], which=w)
    except OpError as e:
        return _say(bot, cid, f"❌ {_e(e)}", platform)

    if not devices:
        return _say(bot, cid, f"<b>{_e(u.get('Name'))}</b> 没有设备记录", platform)

    allowed = set(st["enabled"])
    lines = [
        f"📱 <b>{_e(u.get('Name'))}</b> 的设备（{len(devices)} 台）"
        f"{'　[' + ('追新' if w == 2 else '常规') + ']' if admin_ops._instances() and len(admin_ops._instances()) > 1 else ''}",
        f"模式：{'不限设备' if st['allow_all'] else '白名单（只允许下列标记 ✅ 的）'}",
        "",
    ]
    for i, d in enumerate(devices[:MAX_LIST], 1):
        mark = "✅" if st["allow_all"] or str(d.get("Id")) in allowed else "⛔"
        name = d.get("Name") or d.get("DeviceName") or "未命名"
        app = d.get("AppName") or ""
        last = str(d.get("LastActivityDate") or "")[:10]
        lines.append(f"{mark} {i}. {_e(name)} · {_e(app)} {last}")
    lines.append("\n封禁：<code>/bandev 用户名 序号</code>　放行：<code>/allowdev 用户名 序号</code>")
    _say(bot, cid, "\n".join(lines), platform)


def _pick_device(key: str, idx: str):
    w, u = admin_ops.resolve_user_any(key)
    devices = _device_rows(admin_ops.list_devices(u["Id"], which=w))
    if not devices:
        raise OpError("该用户没有设备记录")
    try:
        n = int(idx)
    except ValueError:
        raise OpError("序号必须是数字")
    if n < 1 or n > len(devices):
        raise OpError(f"序号超出范围（1-{len(devices)}）")
    return u, devices[n - 1], w


def cmd_bandev(bot, cid, args, platform):
    if len(args) < 2:
        return _say(bot, cid, "用法：<code>/bandev 用户名 序号</code>", platform)
    try:
        u, d, w = _pick_device(args[0], args[1])
        r = admin_ops.ban_device(u["Id"], str(d.get("Id")), which=w)
    except OpError as e:
        return _say(bot, cid, f"❌ {_e(e)}", platform)
    _say(
        bot, cid,
        f"🚫 已封禁设备 <b>{_e(d.get('Name'))}</b>\n"
        f"白名单模式已开启，当前允许 {r['allowed']} 台设备\n"
        f"该设备重装 App 会生成新 ID，同样进不来。",
        platform,
    )


def cmd_allowdev(bot, cid, args, platform):
    if len(args) < 2:
        return _say(bot, cid, "用法：<code>/allowdev 用户名 序号</code>", platform)
    try:
        u, d, w = _pick_device(args[0], args[1])
        r = admin_ops.allow_device(u["Id"], str(d.get("Id")), which=w)
    except OpError as e:
        return _say(bot, cid, f"❌ {_e(e)}", platform)
    _say(bot, cid, f"✅ 已放行设备 <b>{_e(d.get('Name'))}</b>（白名单共 {r['allowed']} 台）", platform)


def cmd_lockdev(bot, cid, args, platform):
    if len(args) < 2:
        return _say(bot, cid, "用法：<code>/lockdev 用户名 on|off</code>", platform)
    on = args[1].lower() in ("on", "1", "true", "开")
    try:
        if on:
            r = admin_ops.lock_all_devices(args[0])
            _say(bot, cid, f"🔒 <b>{_e(r['name'])}</b> 已开启白名单模式，当前 0 台设备允许\n用 <code>/devices</code> 看列表，<code>/allowdev</code> 逐个放行", platform)
        else:
            r = admin_ops.allow_all_devices(args[0])
            _say(bot, cid, f"🔓 <b>{_e(r['name'])}</b> 已解除设备限制（任何设备可连）", platform)
    except OpError as e:
        return _say(bot, cid, f"❌ {_e(e)}", platform)


def cmd_noplay(bot, cid, args, platform):
    if len(args) < 2:
        return _say(bot, cid, "用法：<code>/noplay 用户名 on|off</code>\non=禁止播放", platform)
    forbid = args[1].lower() in ("on", "1", "true", "是")
    try:
        r = admin_ops.set_playback(args[0], not forbid)
    except OpError as e:
        return _say(bot, cid, f"❌ {_e(e)}", platform)
    if forbid:
        _say(bot, cid, f"🚫 <b>{_e(r['name'])}</b> 的播放权限已关闭（还能登录看片库，但起播会失败）", platform)
    else:
        _say(bot, cid, f"✅ <b>{_e(r['name'])}</b> 的播放权限已恢复", platform)


def cmd_sessions(bot, cid, args, platform):
    try:
        sessions = admin_ops.playing_sessions()
    except OpError as e:
        return _say(bot, cid, f"❌ {_e(e)}", platform)

    if not sessions:
        return _say(bot, cid, "📭 当前没有人在播放", platform)

    sessions = sorted(sessions, key=lambda s: str(s.get("UserName") or "").lower())
    lines = [f"🟢 <b>正在播放</b>（{len(sessions)} 路）", ""]
    for i, s in enumerate(sessions[:MAX_LIST], 1):
        item = (s.get("NowPlayingItem") or {}).get("Name", "未知")
        lines.append(
            f"{i}. {_e(s.get('UserName'))} · {_e(s.get('DeviceName'))} · {_e(s.get('Client'))}\n"
            f"    ▶ {_e(item)}"
        )
    lines.append("\n踢出：<code>/kick 序号</code>")
    _say(bot, cid, "\n".join(lines), platform)


def cmd_kick(bot, cid, args, platform):
    if not args:
        return _say(bot, cid, "用法：<code>/kick 序号</code>（序号见 /sessions）", platform)
    try:
        sessions = sorted(admin_ops.playing_sessions(), key=lambda s: str(s.get("UserName") or "").lower())
    except OpError as e:
        return _say(bot, cid, f"❌ {_e(e)}", platform)

    try:
        n = int(args[0])
    except ValueError:
        return _say(bot, cid, "❌ 序号必须是数字", platform)
    if n < 1 or n > len(sessions):
        return _say(bot, cid, f"❌ 序号超出范围（1-{len(sessions)}）", platform)

    s = sessions[n - 1]
    ok = admin_ops.kick_session(s.get("Id", ""), "管理员手动踢出",
                               which=s.get("_Which") or 1)
    if ok:
        _say(bot, cid, f"✅ 已踢出 {_e(s.get('UserName'))} 的 {_e(s.get('DeviceName'))}", platform)
    else:
        _say(bot, cid, "❌ 踢出失败，可能是播放已自行结束", platform)


def cmd_clients(bot, cid, args, platform):
    rows = admin_ops.list_blocked_clients()
    if not rows:
        return _say(bot, cid, "当前没有封禁的客户端\n封禁：<code>/banclient Infuse</code>", platform)
    lines = ["⛔ <b>已封禁客户端</b>", ""]
    for r in rows:
        lines.append(f"• {_e(r['name'])}　{_e(str(r.get('created_at'))[:16])}")
    lines.append("\n解封：<code>/unbanclient 名称</code>")
    _say(bot, cid, "\n".join(lines), platform)


def cmd_banclient(bot, cid, args, platform):
    if not args:
        return _say(bot, cid, "用法：<code>/banclient Infuse</code>\n按客户端名封禁，后台每 15 秒扫描并踢出", platform)
    name = " ".join(args)
    try:
        r = admin_ops.ban_client(name)
    except OpError as e:
        return _say(bot, cid, f"❌ {_e(e)}", platform)
    _say(
        bot, cid,
        f"⛔ 已封禁客户端 <b>{_e(r['name'])}</b>\n立即踢出 {r['kicked']} 路播放\n"
        f"后续每 15 秒扫描一次，换设备也拦。\n注意：这是按客户端名匹配，属于事后中断。",
        platform,
    )


def cmd_unbanclient(bot, cid, args, platform):
    if not args:
        return _say(bot, cid, "用法：<code>/unbanclient Infuse</code>", platform)
    try:
        r = admin_ops.unban_client(" ".join(args))
    except OpError as e:
        return _say(bot, cid, f"❌ {_e(e)}", platform)
    _say(bot, cid, f"✅ 已解封客户端 <b>{_e(r['name'])}</b>", platform)


def cmd_why(bot, cid, args, platform):
    if not args:
        return _say(bot, cid, "用法：<code>/why 用户名</code> —— 诊断他为什么还能播", platform)
    try:
        d = admin_ops.diagnose(args[0])
    except OpError as e:
        return _say(bot, cid, f"❌ {_e(e)}", platform)

    lines = [f"🔎 <b>{_e(d['user'])}</b> 播放能力诊断", ""]
    lines += [f"• {_e(r)}" for r in d["reasons"]]
    if d["sessions"]:
        lines.append("\n当前正在播放：")
        for s in d["sessions"]:
            lines.append(f"  ▶ {_e(s['device'])} · {_e(s['client'])} · {_e(s['item'])}")
        lines.append("\n如果播放权限已关闭却还在播，说明会话是关闭前建立的，用 <code>/kick</code> 断掉即可。")
    else:
        lines.append("\n当前没有他正在播放的会话。")
    _say(bot, cid, "\n".join(lines), platform)


HELP_TEXT = chr(10).join([
    "🛠 <b>管理指令（常用）</b>",
    "",
    "👉 不想记命令就发 <code>/start</code> → <b>👮 管理菜单</b>，全部功能都有按钮。",
    "",
    "<b>账号</b>",
    "/new 用户名 [天数] [密码] [常规|追新|通用] — 开户（默认常规）",
    "/users [关键词] — 账号总览（常规 + 追新）　/user 用户名 — 单个详情",
    "/renew 用户名 天数 — 续期（自动解停）",
    "/ban 用户名 · /unban 用户名 — 停用 / 恢复",
    "/del 用户名 confirm — 删除账号",
    "/reglimit 数字 — 注册人数上限（0 = 不限）",
    "/coins 用户名 ±数量 [原因] — 加减茉莉币",
    "/open 用户名 [天数] [密码] — 快速开号（同 /new）",
    "",
    "<b>运营</b>",
    "/admin — 管理员控制台（按钮面板）",
    "/notify 内容 — 群发通知给所有已绑定用户",
    "/card — 生成会员卡（按钮选天/周/月/年/白名单 → 选张数，生成真邀请码）",
    "/reqlist [页码] — 求片列表（点条目更新进度/标记完成/编辑/删除）",
    "",
    "<b>现场</b>",
    "/sessions — 当前播放　/kick 序号 — 踢掉某一路",
    "/devices 用户名 — 设备列表　/why 用户名 — 禁播诊断",
    "",
    "📎 全量指令（改价、封客户端、禁播开关、报表、换绑、批量续期…）：",
    "<code>/adminhelp all</code>",
])


HELP_TEXT_FULL = (
    "🛠 <b>管理指令</b>\n\n"
    "👉 不想记命令就发 <code>/start</code>，点底部的 <b>👮 管理菜单</b>，\n"
    "注册开关、发码、用户管理、定价、审计、求片审核全是按钮。\n\n"
    "<b>账号</b>\n"
    "/new 用户名 [天数] [密码] [常规|追新|通用] — 一键开户（通用 = 两台同名建号）\n"
    "/reset 用户名 [新密码] — 重置密码\n"
    "/renew 用户名 天数 — 续期并自动解停\n"
    "/expire 用户名 日期|clear — 指定到期日\n"
    "/users [关键词] — 账号总览（常规 + 追新）\n"
    "/user 用户名 — 单账号详情\n"
    "/del 用户名 confirm — 删除账号\n"
    "/ban 用户名 / /unban 用户名 — 停用 / 恢复\n"
    "/cap 用户名 数字 — 并发上限\n"
    "/vip 用户名 on|off — VIP 标记\n"
    "/coins 用户名 ±数量 [原因] — 加/减茉莉币\n"
    "/coinsall 数量 [原因] — 全员发币\n"
    "/renewall 天数 — 全员续期（后台执行）\n"
    "/reglimit 数字 — 注册人数上限，0 表示不限（真正的开关是面板里的自由注册 / 定时注册）\n"
    "/rebind — 待审批换绑列表\n"
    "/rebind ok|no 编号 — 同意 / 拒绝换绑\n"
    "/open 用户名 [天数] [密码] — 快速开号（同 /new）\n\n"
    "<b>运营</b>\n"
    "/admin — 管理员控制台（按钮面板）\n"
    "/notify 内容 — 群发通知给所有已绑定用户\n"
    "/card — 生成会员卡（按钮选天/周/月/年/白名单 → 选张数，码与网页邀请码同源）\n"
    "/reqlist [页码] — 求片列表（全量查看，更新进度 / 标记完成 / 编辑 / 删除）\n\n"
    "<b>设备与禁播</b>\n"
    "/devices 用户名 — 设备列表\n"
    "/bandev 用户名 序号 — 封禁单台设备\n"
    "/allowdev 用户名 序号 — 放行单台设备\n"
    "/lockdev 用户名 on|off — 白名单模式开关\n"
    "/noplay 用户名 on|off — 开关播放权限\n"
    "/banclient 客户端名 — 按播放器封禁\n"
    "/unbanclient 客户端名 — 解封客户端\n"
    "/clients — 已封客户端列表\n\n"
    "<b>现场</b>\n"
    "/sessions — 当前播放会话\n"
    "/kick 序号 — 踢掉某路播放\n"
    "/why 用户名 — 诊断为什么还能播\n"
    "/stats — 今日播放大盘（/weekly /monthly /yearly 同族）\n"
    "/check — Emby 连通性与测速\n"
    "/adminhelp — 本菜单"
)


def cmd_rebind(bot, cid, args, platform):
    """换绑审批：/rebind 查看待办，/rebind ok 3 同意，/rebind no 3 拒绝。"""
    from app.core.database import query_db
    from app.services import bot_user

    T = bot_user.REBIND_TABLE
    bot_user.ensure_rebind_schema()

    if args and args[0].lower() in ("ok", "no", "yes", "pass", "reject"):
        if len(args) < 2 or not str(args[1]).isdigit():
            return _say(bot, cid, "用法：<code>/rebind ok 3</code> 或 <code>/rebind no 3</code>", platform)
        rid = int(args[1])
        approve = args[0].lower() in ("ok", "yes", "pass")

        # 与回调按钮共用同一原子处理：同意=改绑新账号，拒绝=仅标记不改绑定。
        res = bot_user._apply_rebind_decision(rid, approve, cid)
        code = res.get("code")
        if code == "missing":
            return _say(bot, cid, f"❌ 申请 #{rid} 不存在", platform)
        if code == "already":
            row = res.get("request") or {}
            st = row.get("status") or ""
            return _say(bot, cid, f"ℹ️ 申请 #{rid} 已处理过（{_e(st)}），不会重复生效。", platform)
        if code in ("legacy", "changed", "target_taken", "error"):
            return _say(
                bot, cid,
                f"❌ 申请 #{rid} 未处理：{_e(bot_user._rebind_failure_text(res))}",
                platform,
            )

        row = res.get("request") or {}
        target = row.get("chat_id") or ""
        old_name = row.get("old_username") or ""
        new_name = row.get("new_username") or ""
        approved = (code == "approved")
        _kind = row.get("kind") or "account"
        notified = bot_user._send_rebind_result(bot, target, approved, old_name, new_name, _kind)
        if approved and str(_kind) == "takeover":
            try:
                _old_cid = res.get("old_chat_id") or row.get("old_chat_id") or ""
                if _old_cid:
                    bot.send_message(
                        str(_old_cid),
                        f"ℹ️ <b>TG 绑定已调整</b>\n\n你的 Emby 账号 <b>{_e(new_name)}</b> 的 TG 绑定已由管理员改绑至新的 Telegram。\n当前 Telegram 已与账号解除绑定，如需继续使用请联系管理员。",
                        platform="tg",
                    )
            except Exception:
                pass
        if approved and res.get("weak_rec"):
            try:
                from app.services import weak_pw_guard as _wpg
                _say(bot, target, _wpg.warning_text(res["weak_rec"]), platform="tg")
            except Exception:
                pass
        try:
            from app.services import admin_ops as _ao
            _ao.audit(
                "换绑审批", f"request={rid} chat={target}",
                f"{'同意' if approved else '拒绝'} {old_name} -> {new_name}", source="bot",
            )
        except Exception:
            pass
        if approved and str(_kind) == "takeover":
            tail = (
                f"✅ 已同意换绑 TG #{rid}：原 TG 已解绑，新 TG 已绑定 <b>{_e(new_name)}</b>。"
            )
        elif approved:
            tail = (
                f"✅ 已同意换绑 #{rid}：<b>{_e(old_name)}</b> → <b>{_e(new_name)}</b>\n"
                f"已自动改绑为新账号并解绑原账号。"
            )
        else:
            tail = (
                f"❌ 已拒绝换绑 #{rid}\n"
                f"原绑定 <b>{_e(old_name)}</b> 保持不变。"
            )
        tail += "\n已通知用户。" if notified else "\n⚠️ 用户通知发送失败，请手动联系。"
        return _say(bot, cid, tail, platform)

    rows = query_db(f"SELECT * FROM {T} WHERE status = 'pending' ORDER BY id DESC LIMIT 10") or []
    if not rows:
        return _say(bot, cid, "✅ 当前没有待审批的换绑申请。", platform)
    _say(bot, cid, bot_user._format_rebind_list(rows), platform)


def cmd_adminhelp(bot, cid, args, platform):
    """默认只给常用指令，/adminhelp all 才吐全量——避免一屏几十条把人淹了。"""
    if args and str(args[0]).strip().lower() in ("all", "full", "-a"):
        return _say(bot, cid, HELP_TEXT_FULL, platform)
    _say(bot, cid, HELP_TEXT, platform)


def cmd_coins(bot, cid, args, platform):
    """加/减茉莉币（对应 Sakura 的 /score 与 /coins）。"""
    if not args:
        # 管理员单发 /coins 一般是查自己余额，别把他挡在用法提示上
        from app.services import bot_user
        return bot_user.cmd_coins(bot, cid, [], platform)
    if len(args) < 2:
        return _say(
            bot, cid,
            "用法：<code>/coins 用户名 +100 原因</code>\n"
            "例：<code>/coins zhangsan +50 活动奖励</code>\n"
            "扣币：<code>/coins zhangsan -30 违规扣减</code>\n\n"
            "只看自己的余额：发 <code>/coins</code>。",
            platform,
        )
    key = args[0]
    try:
        amount = int(str(args[1]).replace("＋", "+").replace("，", ""))
    except ValueError:
        return _say(bot, cid, "❌ 数量必须是整数，比如 +100 或 -50", platform)
    if amount == 0:
        return _say(bot, cid, "❌ 数量不能是 0", platform)

    reason = " ".join(args[2:]).strip() or "管理员调整"
    try:
        _w, u = admin_ops.resolve_user_any(key)
        canon = admin_ops._canon_uid(u)
    except OpError as e:
        return _say(bot, cid, f"❌ {_e(e)}", platform)

    uname = u.get("Name") or key
    uid = canon
    from app.services import bot_user as _bu
    bal = _bu._add_points(uid, uname, amount, f"管理员调整: {reason}")
    admin_ops.audit("points", uname, f"{amount:+d} -> {bal} ({reason})")

    sign = f"+{amount}" if amount > 0 else str(amount)
    _say(bot, cid, f"✅ <b>{_e(uname)}</b> 茉莉币 <b>{sign}</b>\n💰 当前余额：<b>{bal}</b>\n📝 原因：{_e(reason)}", platform)

    chat = _bu.chat_of_user(uid)
    if chat:
        try:
            bot.send_message(
                chat,
                f"🍒 <b>茉莉币变动</b>\n\n{sign} 币\n当前余额：<b>{bal}</b>\n原因：{_e(reason)}",
                platform="tg",
            )
        except Exception as e:
            logger.warning(f"[管理命令] 通知用户 {chat} 失败: {e}")


def cmd_coinsall(bot, cid, args, platform):
    """全员发币（Sakura 的 /coinsall）。"""
    if not args:
        return _say(bot, cid, "用法：<code>/coinsall 50 春节福利</code>", platform)
    try:
        amount = int(str(args[0]).replace("+", ""))
    except ValueError:
        return _say(bot, cid, "❌ 数量必须是整数", platform)
    reason = " ".join(args[1:]).strip() or "全员发放"

    from app.services import bot_user as _bu
    try:
        accounts = _accounts_all()
    except OpError as e:
        return _say(bot, cid, f"❌ {_e(e)}", platform)
    if not accounts:
        return _say(bot, cid, "❌ 没有读到一个 Emby 用户", platform)

    ok = 0
    for _w, u in accounts:
        try:
            try:
                canon = admin_ops._canon_uid(u)
            except Exception:
                canon = u["Id"]
            _bu._add_points(canon, u.get("Name") or "", amount, f"全员发放: {reason}")
            ok += 1
        except Exception:
            pass
    admin_ops.audit("points_all", f"{len(accounts)} 人", f"{amount:+d} ({reason})")
    _say(
        bot, cid,
        f"✅ 已给 <b>{ok}</b> / {len(accounts)} 个账号发放 <b>{amount}</b> 茉莉币\n📝 原因：{_e(reason)}",
        platform,
    )


def cmd_renewall(bot, cid, args, platform):
    """全员续期（Sakura 的 /renewall）。人数多时后台跑，跑完回结果。"""
    if not args:
        return _say(bot, cid, "用法：<code>/renewall 30</code>（给所有未停用账号续 30 天）", platform)
    try:
        days = int(args[0])
    except ValueError:
        return _say(bot, cid, "❌ 天数必须是整数", platform)
    if days == 0:
        return _say(bot, cid, "❌ 天数不能是 0", platform)

    try:
        accounts = _accounts_all(include_disabled=False)
    except OpError as e:
        return _say(bot, cid, f"❌ {_e(e)}", platform)
    if not accounts:
        return _say(bot, cid, "❌ 没有可续期的账号", platform)

    _say(bot, cid, f"⏳ 开始给 <b>{len(accounts)}</b> 个账号续期 {days} 天，完成后回报…", platform)

    import threading

    def _worker():
        ok, fail = 0, 0
        last_exp = ""
        for _w, u in accounts:
            try:
                r = admin_ops.renew_user(u["Id"], days)
                ok += 1
                last_exp = r.get("expire") or last_exp
            except Exception:
                fail += 1
        admin_ops.audit("renew_all", f"{len(accounts)} 人", f"+{days} 天 ok={ok} fail={fail}")
        tail = f"\n📅 最近一批到期：{last_exp}" if last_exp else ""
        _say(
            bot, cid,
            f"✅ <b>批量续期完成</b>\n\n成功 <b>{ok}</b> 个，失败 <b>{fail}</b> 个（共 {len(accounts)}）\n"
            f"每人 +{days} 天{tail}",
            platform,
        )

    threading.Thread(target=_worker, daemon=True).start()


def cmd_reglimit(bot, cid, args, platform):
    """查看/设置开放注册名额。/reglimit 1000 设置，/reglimit 0 取消限制。"""
    from app.core.config import save_config
    from app.services import bot_user

    total = bot_user._emby_user_total()
    if not args:
        limit_txt, seats = bot_user._reg_quota()
        return _say(
            bot, cid,
            f"🎟 <b>开放注册名额</b>\n"
            f"━━━━━━━━━━━━━━\n"
            f"当前限制：<b>{limit_txt}</b>\n"
            f"Emby 现有用户：<b>{total}</b>\n"
            f"剩余席位：<b>{seats}</b>\n\n"
            f"设置名额：<code>/reglimit 1000</code>\n"
            f"取消限制：<code>/reglimit 0</code>\n\n"
            f"会员发 /start 时看到的「总注册限制 / 可注册席位」就是这两个数。",
            platform,
        )

    raw = args[0].replace(",", "").strip()
    if not raw.isdigit():
        return _say(bot, cid, "用法：<code>/reglimit 1000</code>（0 表示不限）", platform)

    n = int(raw)
    cfg["reg_limit"] = n
    save_config()

    if n <= 0:
        return _say(
            bot, cid,
            f"✅ 已取消名额限制。\n当前 Emby 用户 <b>{total}</b> 个，注册不再受名额约束。",
            platform,
        )
    seats = max(0, n - total)
    warn = "\n⚠️ 名额已满，现在没人能注册了。" if seats == 0 else ""
    _say(
        bot, cid,
        f"✅ 开放注册名额已设为 <b>{n}</b>\n"
        f"已注册 <b>{total}</b> 个，剩余席位 <b>{seats}</b>{warn}",
        platform,
    )


def cmd_notify(bot, cid, args, platform):
    """群发通知：/notify 内容 → 发给所有已绑定 TG 的用户。"""
    content = " ".join(args).strip()
    if not content:
        return _say(
            bot, cid,
            "用法：<code>/notify 通知内容</code>\n"
            "例：<code>/notify 今晚 23:00 维护，预计 10 分钟</code>\n"
            "会发给所有在 bot 里绑定过 TG 的用户。",
            platform,
        )
    from app.core.database import query_db
    from app.services import bot_user
    try:
        rows = query_db(f"SELECT chat_id FROM {bot_user.BIND_TABLE}") or []
    except Exception as e:
        return _say(bot, cid, f"❌ 读取绑定列表失败：{_e(e)}", platform)
    chats = []
    seen = set()
    for r in rows:
        chat = str(r["chat_id"] if "chat_id" in r.keys() else r[0] or "").strip()
        if chat and chat not in seen:
            seen.add(chat)
            chats.append(chat)
    if not chats:
        return _say(bot, cid, "📭 当前没有已绑定的用户，没人可发。", platform)

    text = f"📢 <b>管理员通知</b>\n\n{_e(content)}"
    ok, fail = 0, 0
    for chat in chats:
        try:
            bot.send_message(chat, text, platform="tg")
            ok += 1
        except Exception as e:
            fail += 1
            logger.warning(f"[管理命令] 群发通知到 {chat} 失败: {e}")
    try:
        admin_ops.audit("notify", f"{len(chats)} 人", f"ok={ok} fail={fail}: {content[:60]}", source="bot")
    except Exception:
        pass
    _say(
        bot, cid,
        f"📢 <b>群发通知完成</b>\n\n发送成功 <b>{ok}</b> 人，失败 <b>{fail}</b> 人（共 {len(chats)} 个已绑定用户）",
        platform,
    )


def cmd_admin(bot, cid, args, platform):
    """管理员控制台：直接发带按钮的管理菜单（等同 /start 底部「👮 管理菜单」）。"""
    try:
        from app.services import bot_user
        text, kb = bot_user._admin_panel(cid)
        bot.send_message(cid, text, platform=platform, reply_markup=kb)
    except Exception as e:
        logger.warning(f"[管理命令] 打开管理控制台失败: {e}")
        cmd_adminhelp(bot, cid, [], platform)


def cmd_reqlist(bot, cid, args, platform):
    """求片列表：查看全部用户求片，点条目可更新进度 / 标记完成 / 编辑 / 删除。
    用法：/reqlist [页码]"""
    from app.services import bot_user
    page = 0
    if args:
        try:
            page = max(0, int(str(args[0]).strip()) - 1)
        except Exception:
            page = 0
    text, kb = bot_user._admin_req_list_panel(page)
    bot.send_message(cid, text, platform=platform, reply_markup=kb)


# ==============================================================
# 会员卡：两段式向导（选类型 → 选张数），生成的是真邀请码
# 与网页「系统邀请码管理」共用 invitations 表，注册页 /invite/<码> 直接可用
# ==============================================================

CARD_KINDS = [
    ("day", "🌞 天卡", 1, "1 天"),
    ("week", "📅 周卡", 7, "7 天"),
    ("month", "🗓 月卡", 30, "30 天"),
    ("year", "📆 年卡", 365, "365 天"),
    ("white", "♾️ 白名单", -1, "永久 / VIP 白名单"),
]
_CARD_KIND_MAP = {k: (label, days, desc) for k, label, days, desc in CARD_KINDS}
_CARD_PRESET_COUNTS = (1, 3, 5, 10)


def _card_label_days(kind: str):
    return _CARD_KIND_MAP.get(kind, _CARD_KIND_MAP["month"])


def _card_btn(text: str, data: str) -> dict:
    return {"text": text, "callback_data": data}


def _card_type_btn(item) -> dict:
    key, label, _days, desc = item
    return _card_btn(f"{label}（{desc}）", f"a_card:pick:{key}")


def _card_type_text() -> str:
    return (
        "🎫 <b>生成会员卡</b>\n\n"
        "请选择会员卡类型：\n"
        "· 天卡 / 周卡 / 月卡 / 年卡 — 注册后对应有效天数\n"
        "· 白名单 — 永久有效，并标记为 VIP / 白名单账号\n\n"
        "生成的码直接写入网页「系统邀请码管理」，"
        "用户打开 <code>/invite/码</code> 或注册页填码即可使用。\n"
        "下一步选张数时可切换线路：仅常规 / 仅追新 / 通用。"
    )


def _card_type_kb() -> dict:
    pairs = CARD_KINDS[:4]
    rows = [[_card_type_btn(pairs[i]), _card_type_btn(pairs[i + 1])]
            for i in range(0, len(pairs), 2)]
    rows.append([_card_type_btn(CARD_KINDS[4])])
    rows.append([_card_btn("✖️ 关闭", "a_card:close")])
    return {"inline_keyboard": rows}


def _card_count_text(kind: str, scope: str = "1") -> str:
    label, _days, desc = _card_label_days(kind)
    return (
        f"🎫 <b>生成会员卡 · {label}</b>（{desc}）\n"
        f"🌐 线路：<b>{_card_scope_label(scope)}</b>\n\n"
        "请选择张数（下方可切换「常规 / 追新 / 通用」线路），"
        "或点「✍️ 自定义数量」后直接回复数字（1–50）："
    )


def _card_count_kb(kind: str, scope: str = "1") -> dict:
    sc = _card_scope_norm(scope)
    suf = "" if sc == "1" else f":{sc}"
    btns = [_card_btn(f"× {n} 张", f"a_card:n:{kind}:{n}{suf}") for n in _CARD_PRESET_COUNTS]
    cur = _card_scope_norm(sc)
    scope_row = [
        _card_btn(("✅ " if cur == "1" else "") + "常规", f"a_card:s:{kind}:1"),
        _card_btn(("✅ " if cur == "2" else "") + "追新", f"a_card:s:{kind}:2"),
        _card_btn(("✅ " if cur == "both" else "") + "通用", f"a_card:s:{kind}:both"),
    ]
    return {"inline_keyboard": [
        btns[:2],
        btns[2:],
        [_card_btn("✍️ 自定义数量", f"a_card:c:{kind}{suf}")],
        scope_row,
        [_card_btn("↩️ 重选类型", "a_card:back"), _card_btn("✖️ 关闭", "a_card:close")],
    ]}


def _card_result_kb() -> dict:
    return {"inline_keyboard": [[
        _card_btn("🔁 再来一单", "a_card:back"),
        _card_btn("✖️ 关闭", "a_card:close"),
    ]]}


def _card_edit_or_send(bot, cid, mid, text, kb, platform="tg"):
    """优先原地改写被点的那条消息；改不动（消息过长/太旧等）再发新消息。"""
    token = str(cfg.get("tg_bot_token") or "").strip()
    if mid and platform == "tg" and token:
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{token}/editMessageText",
                json={"chat_id": cid, "message_id": int(mid), "text": text,
                      "parse_mode": "HTML", "disable_web_page_preview": True,
                      "reply_markup": kb},
                timeout=10,
            )
            data = r.json() if r.content else {}
            if r.status_code == 200 and data.get("ok"):
                return True
            desc = str(data.get("description") or "").lower()
            if "message is not modified" in desc:
                return True
            logger.warning(f"[会员卡] 原地改页失败: {data.get('description') or r.status_code}")
        except Exception as e:
            logger.warning(f"[会员卡] 原地改页异常: {e}")
    try:
        bot.send_message(cid, text, platform=platform, reply_markup=kb)
    except Exception as e:
        logger.warning(f"[会员卡] 发送失败: {e}")
    return False


_CARD_SCOPES = ("1", "2", "both")


def _card_scope_norm(scope) -> str:
    s = str(scope or "1").strip().lower()
    if s in ("2", "追新", "仅追新"):
        return "2"
    if s in ("both", "通用", "常规+追新", "常规/追新"):
        return "both"
    return "1"


def _card_scope_label(scope) -> str:
    s = _card_scope_norm(scope)
    if s == "2":
        return "仅追新"
    if s == "both":
        return "通用（常规 + 追新）"
    return "仅常规"


def _card_em2_on() -> bool:
    try:
        from app.core import emby_multi as _em
        return bool(_em.emby2_configured())
    except Exception:
        return False


def _card_scope_effective(scope) -> str:
    """实际落库范围：追新未配置时仅追新拒绝、通用降级仅常规。"""
    s = _card_scope_norm(scope)
    if s in ("2", "both") and not _card_em2_on():
        if s == "2":
            raise OpError("追新 Emby 未配置，不能生成仅追新邀请码")
        return "1"
    return s


def _gen_invite_codes(days: int, count: int, created_by: str = "bot:/card",
                      emby_scope: str = "1") -> list:
    """直接往 invitations 写邀请码（与网页「系统邀请码管理」同一张表）。

    emby_scope：1=仅常规 / 2=仅追新 / both=通用（两台同名建号）。
    """
    from app.core.database import query_db
    scope = _card_scope_effective(emby_scope)
    try:
        admin_ops.ensure_invite_cols()
    except Exception:
        pass
    count = max(1, min(int(count), 50))
    now = datetime.datetime.now().isoformat(timespec="seconds")
    codes = []
    for _ in range(count):
        for _try in range(10):
            code = secrets.token_hex(3)
            if query_db("SELECT 1 FROM invitations WHERE code = ?", (code,), one=True):
                continue
            query_db(
                "INSERT INTO invitations (code, days, created_at, template_user_id, created_by, emby_scope) "
                "VALUES (?,?,?,?,?,?)",
                (code, int(days), now, None, created_by, scope),
            )
            codes.append(code)
            break
    return codes


def _card_result_text(kind: str, codes: list, emby_scope: str = "1") -> str:
    label, days, desc = _card_label_days(kind)
    spec = f"{days} 天" if days > 0 else "永久（白名单 / VIP）"
    base = (cfg.get("panel_url") or "").rstrip("/")
    lines = [
        f"🎫 <b>会员卡已生成</b>（{label} · {spec} × {len(codes)}）",
        f"🌐 线路：<b>{_card_scope_label(emby_scope)}</b>",
        "━━━━━━━━━━━━━━",
    ]
    for c in codes:
        if base:
            lines.append(f"<code>{_e(c)}</code> · {_e(base)}/invite/{_e(c)}")
        else:
            lines.append(f"<code>{_e(c)}</code>")
    lines += [
        "",
        "已写入网页「系统邀请码管理」，一码一人；"
        "用户打开链接或注册页填入邀请码即可注册生效。",
    ]
    return "\n".join(lines)


def _card_generate_and_reply(bot, cid, platform, kind: str, count: int, edit_mid=None,
                             emby_scope: str = "1"):
    label, days, _desc = _card_label_days(kind)
    try:
        scope = _card_scope_effective(emby_scope)
        codes = _gen_invite_codes(days, count, created_by=f"bot:/card {label}", emby_scope=scope)
    except Exception as e:
        text, kb = f"❌ 生成失败：{_e(e)}", _card_type_kb()
        if edit_mid and platform == "tg":
            _card_edit_or_send(bot, cid, edit_mid, text, kb, platform)
        else:
            _say(bot, cid, text, platform, kb)
        return []
    try:
        admin_ops.audit("card_gen", kind,
                        f"count={len(codes)} days={days} source=invite scope={scope}", source="bot")
    except Exception:
        pass
    text = _card_result_text(kind, codes, scope)
    if edit_mid and platform == "tg":
        _card_edit_or_send(bot, cid, edit_mid, text, _card_result_kb(), platform)
    else:
        _say(bot, cid, text, platform, _card_result_kb())
    return codes


def card_count_input(bot, cid, platform, text: str, extra: dict):
    """自定义张数：管理员回复的数字。"""
    kind = str((extra or {}).get("kind") or "month")
    scope = _card_scope_norm((extra or {}).get("emby_scope"))
    label, _days, _desc = _card_label_days(kind)
    raw = (text or "").strip().replace("张", "").strip()
    try:
        n = int(raw)
    except ValueError:
        n = -1
    if n < 1 or n > 50:
        from app.services import bot_user
        prompt = (
            f"✍️ <b>自定义张数 · {label}</b>（{_card_scope_label(scope)}）\n\n"
            "数量要写 <b>1–50</b> 的整数，请再回一次：\n"
            "例：<code>5</code>"
        )
        kb = {"inline_keyboard": [[_card_btn("✖️ 取消", "a_card:close")]]}
        bot_user._say(bot, cid, prompt, platform, kb)
        bot_user._pending_set(cid, "a_card_count", kind=kind, emby_scope=scope)
        return
    if scope != "1":
        _card_generate_and_reply(bot, cid, platform, kind, n, emby_scope=scope)
    else:
        _card_generate_and_reply(bot, cid, platform, kind, n)


def handle_card_callback(cq, bot) -> bool:
    """会员卡向导按钮：a_card:pick:<kind> / a_card:n:<kind>:<n> / a_card:c:<kind> / a_card:back / a_card:close。"""
    data = str(cq.get("data") or "")
    if not data.startswith("a_card"):
        return False
    msg = cq.get("message") or {}
    cid = str((msg.get("chat") or {}).get("id") or "")
    mid = msg.get("message_id")
    if not cid:
        return True
    if not _can_manage_cmd(cid):
        _say(bot, cid, "⛔ 无权限。", "tg")
        return True
    from app.services import bot_user
    try:
        bot_user._answer_cb_query_async(cq.get("id"))
    except Exception:
        pass
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    if data == "a_card" or action == "back":
        bot_user._pending_clear(cid)
        _card_edit_or_send(bot, cid, mid, _card_type_text(), _card_type_kb())
    elif action == "pick":
        kind = parts[2] if len(parts) > 2 else "month"
        bot_user._pending_clear(cid)
        _card_edit_or_send(bot, cid, mid, _card_count_text(kind), _card_count_kb(kind))
    elif action == "s":
        kind = parts[2] if len(parts) > 2 else "month"
        scope = _card_scope_norm(parts[3] if len(parts) > 3 else "1")
        if scope in ("2", "both") and not _card_em2_on():
            _card_edit_or_send(bot, cid, mid, _card_count_text(kind, "1"), _card_count_kb(kind, "1"))
            return True
        _card_edit_or_send(bot, cid, mid, _card_count_text(kind, scope),
                           _card_count_kb(kind, scope))
    elif action == "c":
        kind = parts[2] if len(parts) > 2 else "month"
        scope = _card_scope_norm(parts[3] if len(parts) > 3 else "1")
        label, _days, _desc = _card_label_days(kind)
        prompt = (
            f"✍️ <b>自定义张数 · {label}</b>（{_card_scope_label(scope)}）\n\n"
            "请直接回复要生成的张数（1–50 的整数）：\n"
            "例：<code>5</code>"
        )
        kb = {"inline_keyboard": [[_card_btn("✖️ 取消", "a_card:close")]]}
        _card_edit_or_send(bot, cid, mid, prompt, kb)
        bot_user._pending_set(cid, "a_card_count", kind=kind, emby_scope=scope, page_mid=mid)
    elif action == "n":
        kind = parts[2] if len(parts) > 2 else "month"
        try:
            n = int(parts[3]) if len(parts) > 3 else 1
        except ValueError:
            n = 1
        scope = _card_scope_norm(parts[4] if len(parts) > 4 else "1")
        if scope != "1":
            _card_generate_and_reply(bot, cid, "tg", kind, n, edit_mid=mid, emby_scope=scope)
        else:
            _card_generate_and_reply(bot, cid, "tg", kind, n, edit_mid=mid)
    elif action == "close":
        bot_user._pending_clear(cid)
        if mid:
            bot_user._delete_msg(cid, mid)
    else:
        _card_edit_or_send(bot, cid, mid, _card_type_text(), _card_type_kb())
    return True


def cmd_card(bot, cid, args, platform):
    """/card — 弹出会员卡向导：先选天/周/月/年/白名单卡，再选或输入张数。"""
    _say(bot, cid, _card_type_text(), platform, _card_type_kb())


def cmd_tickets(bot, cid, args, platform):
    """/tickets — 管理员在 Bot 查看并处理用户工单。"""
    from app.services import tickets_bot
    tickets_bot.cmd_tickets(bot, cid, args, platform)


_HANDLERS: dict[str, Callable] = {
    "new": cmd_new,
    "create": cmd_new,
    "reset": cmd_reset,
    "clearcode": cmd_clearcode,
    "clearsc": cmd_clearcode,
    "testchan": cmd_testchan,
    "chan": cmd_testchan,
    "renew": cmd_renew,
    "expire": cmd_expire,
    "users": cmd_users,
    "user": cmd_user,
    "ban": cmd_ban,
    "unban": cmd_unban,
    "del": cmd_del,
    "delete": cmd_del,
    "cap": cmd_cap,
    "vip": cmd_vip,
    "devices": cmd_devices,
    "bandev": cmd_bandev,
    "allowdev": cmd_allowdev,
    "lockdev": cmd_lockdev,
    "noplay": cmd_noplay,
    "sessions": cmd_sessions,
    "now_playing": cmd_sessions,
    "kick": cmd_kick,
    "clients": cmd_clients,
    "banclient": cmd_banclient,
    "unbanclient": cmd_unbanclient,
    "why": cmd_why,
    "coins": cmd_coins,
    "score": cmd_coins,
    "coinsall": cmd_coinsall,
    "renewall": cmd_renewall,
    "reglimit": cmd_reglimit,
    "rebind": cmd_rebind,
    "adminhelp": cmd_adminhelp,
    "admin": cmd_admin,
    "notify": cmd_notify,
    "card": cmd_card,
    "cards": cmd_card,
    "open": cmd_new,
    "reqlist": cmd_reqlist,
    "req_list": cmd_reqlist,
    "requestlist": cmd_reqlist,
    "tickets": cmd_tickets,
    "ticket": cmd_tickets,
}


def _can_manage_cmd(cid) -> bool:
    """管理命令的放行口径，和按钮面板保持一致：
    TG 白名单管理员，或绑定的 Emby 账号本身是管理员。"""
    if is_admin(cid):
        return True
    try:
        from app.services.bot_user import _emby_admin
        return bool(_emby_admin(cid))
    except Exception:
        return False


def handle_command(text: str, cid, platform: str, bot) -> bool:
    """返回 True 表示这条消息已被管理命令消费。"""
    raw = (text or "").strip()
    if not raw.startswith("/"):
        return False

    parts = raw.split()
    cmd = parts[0][1:].split("@")[0].lower()  # 兼容 /new@MyBot
    args = parts[1:]

    handler = _HANDLERS.get(cmd)
    if not handler:
        return False

    if not admin_ids():
        _say(bot, cid, "⛔ 未配置管理员 chat_id，管理命令已禁用。请在面板「机器人设置」里填写你的 chat_id。", platform)
        return True

    if not _can_manage_cmd(cid):
        # /coins 这类命令会员层也有同名实现（查自己的余额）。
        # 之前一律拦下来提示「无权限」，等于把会员的 /coins 打死了；
        # 会员层有同名命令时直接放行，交给后面的分发包处理。
        try:
            from app.services import bot_user as _bu
            if cmd in _bu._HANDLERS:
                return False
        except Exception:
            pass
        logger.warning(f"[管理命令] 拒绝无权限用户 {cid} 执行 /{cmd}")
        _say(bot, cid, "⛔ 无权限。发 /whoami 看自己的 ID，或绑定 Emby 管理员账号。", platform)
        return True

    try:
        handler(bot, cid, args, platform)
    except OpError as e:
        _say(bot, cid, f"❌ {_e(e)}", platform)
    except Exception as e:
        logger.error(f"[管理命令] /{cmd} 执行异常: {e}\n{traceback.format_exc()}")
        _say(bot, cid, f"❌ 执行出错：{_e(e)}", platform)
    return True


ADMIN_COMMANDS_META = [
    {"command": "adminhelp", "description": "🛠 管理帮助（全量：/adminhelp all）"},
    {"command": "admin", "description": "🎛 管理员控制台"},
    {"command": "new", "description": "🆕 一键开户"},
    {"command": "open", "description": "⚡ 快速开号"},
    {"command": "users", "description": "👥 账号总览"},
    {"command": "renew", "description": "📅 续期（自动解停）"},
    {"command": "ban", "description": "⛔ 封禁用户"},
    {"command": "unban", "description": "♻️ 解封用户"},
    {"command": "del", "description": "🗑 删除账号"},
    {"command": "notify", "description": "📢 群发通知"},
    {"command": "card", "description": "🎫 生成会员卡"},
    {"command": "reqlist", "description": "📋 求片列表（进度/完成/编辑/删除）"},
    {"command": "tickets", "description": "📮 用户工单（查看/回复/忽略）"},
    {"command": "sessions", "description": "▶️ 当前播放"},
    {"command": "devices", "description": "📺 设备列表"},
    {"command": "reglimit", "description": "🎟 注册人数上限"},
    {"command": "coins", "description": "🍒 茉莉币加 / 减"},
]

# 不进菜单、但照常可用的管理指令（明细见 /adminhelp all）
ADMIN_COMMANDS_HIDDEN = [
    "create", "delete", "reset", "expire", "user", "cap", "vip",
    "coinsall", "renewall", "clearcode", "clearsc", "rebind",
    "bandev", "allowdev", "lockdev", "noplay", "banclient", "unbanclient", "clients",
    "kick", "why", "stats", "weekly", "monthly", "yearly", "check", "testchan", "chan", "score",
]
