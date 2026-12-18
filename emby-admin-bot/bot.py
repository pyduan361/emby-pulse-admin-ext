"""
Emby 管理机器人：补齐 FlixPilot 缺失的写操作能力。

- 免绑定码：用 Emby 用户名 + 密码直接绑定
- /new 一键开户（随机密码 + 到期日）
- /reset 重置密码
- /lockdev + /allowdev 设备白名单（重装 App 也绕不过）
- /noplay 直接关播放权限（最硬的一层）
- 每日到期扫描自动禁用
"""

import datetime as dt
import html
import json
import logging
import os
import secrets
import string

from telegram import BotCommand, Update
from telegram.constants import ParseMode
from telegram.ext import Application, CommandHandler, ContextTypes

import store
from emby import Emby, EmbyError
from password_policy import check_password, describe_rules, validate_new_password

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s | %(message)s", level=logging.INFO
)
log = logging.getLogger("emby-bot")

BOT_TOKEN = os.environ["BOT_TOKEN"]
EMBY_BASE = os.environ.get("EMBY_BASE", "http://127.0.0.1:8096")
EMBY_API_KEY = os.environ["EMBY_API_KEY"]
DB_PATH = os.environ.get("DB_PATH", "/data/bot.db")
DEFAULT_DAYS = int(os.environ.get("DEFAULT_DAYS", "30"))
ADMIN_IDS = {int(x) for x in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",") if x}
DEFAULT_POLICY = json.loads(os.environ.get("DEFAULT_POLICY", "{}") or "{}")
# 弱密码绑定宽限：默认 3 天内改成强密码，到期未改自动封禁
WEAK_PW_GRAYS_DAYS = int(os.environ.get("WEAK_PW_GRAYS_DAYS", "3"))
WEAK_PW_AUTO_BAN = os.environ.get("WEAK_PW_AUTO_BAN", "1") not in ("0", "false", "off", "")

emby = Emby(EMBY_BASE, EMBY_API_KEY)


def esc(s) -> str:
    return html.escape(str(s))


def is_admin(update: Update) -> bool:
    return bool(update.effective_user) and update.effective_user.id in ADMIN_IDS


def gen_password(n: int = 10) -> str:
    alphabet = string.ascii_letters + string.digits
    alphabet = "".join(c for c in alphabet if c not in "IlO0o1")
    pw = ""
    for _ in range(50):
        pw = "".join(secrets.choice(alphabet) for _ in range(n))
        if check_password(pw)[0]:
            return pw
    return pw


def fmt_ts(ts: int | None) -> str:
    if not ts:
        return "未设置"
    return dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


async def find_user(name: str):
    for u in await emby.users():
        if u.get("Name", "").lower() == name.lower():
            return u
    return None


async def patch_policy(user_id: str, **changes) -> list[str]:
    """只改动确实存在于当前 Policy 里的字段，兼容不同版本。"""
    pol = await emby.policy(user_id)
    for k, v in changes.items():
        pol[k] = v
    try:
        await emby.set_policy(user_id, pol)
        return list(changes)
    except EmbyError:
        pol = await emby.policy(user_id)
        applied = [k for k in changes if k in pol]
        for k in applied:
            pol[k] = changes[k]
        await emby.set_policy(user_id, pol)
        return applied


async def deny(update: Update, text: str = "需要管理员权限"):
    await update.effective_message.reply_text(text)


# ---------------- 普通用户 ----------------

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = (
        "<b>Emby 账号助手</b>\n\n"
        "<b>用户命令</b>\n"
        "/bind 用户名 密码 — 绑定你的 Emby 账号（不需要绑定码）\n"
        f"　（弱密码也能绑定成功，但须在 {WEAK_PW_GRAYS_DAYS} 天内改强密码，否则自动封禁）\n"
        "/me — 查看账号状态和到期时间\n"
        "/unbind — 解除绑定\n"
    )
    if is_admin(update):
        text += (
            "\n<b>管理员命令</b>\n"
            "/new 用户名 [天数] [密码] — 一键开户\n"
            "/reset 用户名 [新密码] — 重置密码\n"
            "　（自填密码须过硬密码：≥8 位、字母/数字/符号≥2 类、不含用户名、非弱密码）\n"
            "/del 用户名 — 删除账号\n"
            "/list — 全部账号与到期\n"
            "/devices 用户名 — 列出设备\n"
            "/bandev 用户名 序号 — 踢掉并拉黑设备\n"
            "/allowdev 用户名 序号 — 把设备加入白名单\n"
            "/lockdev 用户名 on|off — 只允许白名单设备\n"
            "/noplay 用户名 on|off — 直接禁用播放权限\n"
            "/sessions — 当前在线会话\n"
            "/kick 用户名 — 掐断该用户播放\n"
            "/expire — 立即跑一次到期扫描\n"
        )
    await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML)


async def cmd_bind(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if len(ctx.args) < 2:
        return await update.effective_message.reply_text("用法：/bind 用户名 密码")
    username, pw = ctx.args[0], " ".join(ctx.args[1:])
    try:
        user = await emby.authenticate(username, pw)
    except EmbyError as e:
        return await update.effective_message.reply_text(f"绑定失败：{e}")
    if not user:
        return await update.effective_message.reply_text("绑定失败：返回数据异常")
    store.bind(DB_PATH, update.effective_user.id, user["Id"], user["Name"])
    ok_pw, why_pw = check_password(pw, user.get("Name") or username)
    if ok_pw:
        store.clear_weak(DB_PATH, user["Id"])
        await update.effective_message.reply_text(
            f"绑定成功：{user['Name']}\n建议立刻删除这条含密码的消息。"
        )
        return
    dead = store.record_weak(
        DB_PATH, update.effective_user.id, user["Id"], user.get("Name") or username,
        WEAK_PW_GRAYS_DAYS,
    )
    await update.effective_message.reply_text(
        f"绑定成功：{esc(user.get('Name'))}\n"
        f"⚠️ 当前密码强度不足：{esc(why_pw)}\n"
        f"请在 {WEAK_PW_GRAYS_DAYS} 天内（截止 {esc(fmt_ts(dead))}）用 /reset 或让管理员改成强密码，"
        f"逾期未改将<b>自动封禁该账号</b>。\n\n"
        f"强密码要求：\n{describe_rules()}\n"
        f"建议立刻删除这条含密码的消息。",
        parse_mode=ParseMode.HTML,
    )


async def cmd_me(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    row = store.by_tg(DB_PATH, update.effective_user.id)
    if not row:
        return await update.effective_message.reply_text("还没有绑定，用 /bind 用户名 密码")
    try:
        user = await emby.user(row["emby_id"])
        pol = await emby.policy(row["emby_id"])
    except EmbyError as e:
        return await update.effective_message.reply_text(f"查询失败：{e}")
    devices = [d for d in await emby.devices() if d.get("LastUserId") == row["emby_id"]]
    lines = [
        f"<b>{esc(user.get('Name'))}</b>",
        f"到期：{fmt_ts(row['expire_at'])}",
        f"播放权限：{'关闭' if not pol.get('EnableMediaPlayback', True) else '正常'}",
        f"设备数：{len(devices)}",
        f"仅白名单设备：{'是' if not pol.get('EnableAllDevices', True) else '否'}",
    ]
    weak = store.weak_by_emby(DB_PATH, row["emby_id"])
    if weak and weak["status"] == "pending":
        lines.append(
            f"⚠️ 弱密码：请在 {fmt_ts(weak['dead_at'])} 前改成强密码，逾期自动封禁"
        )
    await update.effective_message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def cmd_unbind(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    store.unbind(DB_PATH, update.effective_user.id)
    await update.effective_message.reply_text("已解除绑定")


# ---------------- 管理员 ----------------

async def cmd_new(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    if not ctx.args:
        return await update.effective_message.reply_text("用法：/new 用户名 [天数] [密码]")
    name = ctx.args[0]
    days = DEFAULT_DAYS
    pw = None
    if len(ctx.args) >= 2:
        try:
            days = int(ctx.args[1])
        except ValueError:
            pw = ctx.args[1]
    if len(ctx.args) >= 3:
        pw = ctx.args[2]
    if pw is not None:
        ok, msg = validate_new_password(pw, name)
        if not ok:
            return await update.effective_message.reply_text(esc(msg), parse_mode=ParseMode.HTML)
    pw = pw or gen_password()

    if await find_user(name):
        return await update.effective_message.reply_text(f"用户 {name} 已存在")

    try:
        user = await emby.create_user(name)
        await emby.set_password(user["Id"], pw)
        if DEFAULT_POLICY:
            try:
                await patch_policy(user["Id"], **DEFAULT_POLICY)
            except EmbyError as e:
                log.warning("应用默认策略失败: %s", e)
    except EmbyError as e:
        return await update.effective_message.reply_text(f"开户失败：{e}")

    expire = int((dt.datetime.now() + dt.timedelta(days=days)).timestamp()) if days > 0 else 0
    store.set_expire(DB_PATH, user["Id"], name, expire)
    await update.effective_message.reply_text(
        f"开户成功\n用户名：<code>{esc(name)}</code>\n"
        f"密码：<code>{esc(pw)}</code>\n到期：{fmt_ts(expire)}",
        parse_mode=ParseMode.HTML,
    )


async def cmd_reset(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    if not ctx.args:
        return await update.effective_message.reply_text("用法：/reset 用户名 [新密码]")
    user = await find_user(ctx.args[0])
    if not user:
        return await update.effective_message.reply_text("用户不存在")
    pw = ctx.args[1] if len(ctx.args) > 1 else None
    if pw:
        ok, msg = validate_new_password(pw, user.get("Name"))
        if not ok:
            return await update.effective_message.reply_text(esc(msg), parse_mode=ParseMode.HTML)
    pw = pw or gen_password()
    try:
        await emby.set_password(user["Id"], pw)
    except EmbyError as e:
        return await update.effective_message.reply_text(f"重置失败：{e}")
    store.clear_weak(DB_PATH, user["Id"])
    await update.effective_message.reply_text(
        f"{esc(user['Name'])} 新密码：<code>{esc(pw)}</code>", parse_mode=ParseMode.HTML
    )


async def cmd_del(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    if not ctx.args:
        return await update.effective_message.reply_text("用法：/del 用户名")
    user = await find_user(ctx.args[0])
    if not user:
        return await update.effective_message.reply_text("用户不存在")
    try:
        await emby.delete_user(user["Id"])
    except EmbyError as e:
        return await update.effective_message.reply_text(f"删除失败：{e}")
    await update.effective_message.reply_text(f"已删除 {esc(user['Name'])}")


async def cmd_list(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    rows = store.all_accounts(DB_PATH)
    users = await emby.users()
    disabled = {u["Id"] for u in users if u.get("Policy", {}).get("IsDisabled")}
    if not rows:
        return await update.effective_message.reply_text("还没有记录")
    lines = []
    now = dt.datetime.now().timestamp()
    for r in rows:
        if r["expire_at"] in (None, 0):
            state = "已停用" if r["emby_id"] in disabled else "无到期"
        elif r["expire_at"] <= now:
            state = "已过期"
        else:
            state = f"{int((r['expire_at'] - now) // 86400)} 天后到期"
        lines.append(f"{esc(r['username'])} — {state}")
    await update.effective_message.reply_text("\n".join(lines[:60]))


async def cmd_devices(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    if not ctx.args:
        return await update.effective_message.reply_text("用法：/devices 用户名")
    user = await find_user(ctx.args[0])
    if not user:
        return await update.effective_message.reply_text("用户不存在")
    devs = [d for d in await emby.devices() if d.get("LastUserId") == user["Id"]]
    if not devs:
        return await update.effective_message.reply_text("该用户没有设备记录")
    pol = await emby.policy(user["Id"])
    allowed = set(pol.get("EnabledDevices") or [])
    ctx.user_data["devices"] = {}
    lines = []
    for i, d in enumerate(devs, 1):
        did = d.get("Id", "")
        ctx.user_data["devices"][str(i)] = did
        mark = "白名单" if did in allowed else "未授权"
        lines.append(f"{i}. {esc(d.get('Name') or d.get('AppName') or '未知')} [{mark}]\n   <code>{esc(did)}</code>")
    await update.effective_message.reply_text(
        "\n".join(lines) + f"\n\n仅白名单设备：{'是' if not pol.get('EnableAllDevices', True) else '否'}",
        parse_mode=ParseMode.HTML,
    )


def resolve_device_id(ctx: ContextTypes.DEFAULT_TYPE, arg: str) -> str:
    return ctx.user_data.get("devices", {}).get(arg, arg)


async def cmd_bandev(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    if len(ctx.args) < 2:
        return await update.effective_message.reply_text("用法：/bandev 用户名 序号（先跑 /devices）")
    user = await find_user(ctx.args[0])
    if not user:
        return await update.effective_message.reply_text("用户不存在")
    did = resolve_device_id(ctx, ctx.args[1])
    try:
        pol = await emby.policy(user["Id"])
        allowed = [d for d in (pol.get("EnabledDevices") or []) if d != did]
        await patch_policy(user["Id"], EnabledDevices=allowed)
        await emby.delete_device(did)
    except EmbyError as e:
        return await update.effective_message.reply_text(f"操作失败：{e}")
    await update.effective_message.reply_text("已踢下线并移除白名单，该设备需重新授权才能播放")


async def cmd_allowdev(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    if len(ctx.args) < 2:
        return await update.effective_message.reply_text("用法：/allowdev 用户名 序号")
    user = await find_user(ctx.args[0])
    if not user:
        return await update.effective_message.reply_text("用户不存在")
    did = resolve_device_id(ctx, ctx.args[1])
    try:
        pol = await emby.policy(user["Id"])
        allowed = list(dict.fromkeys((pol.get("EnabledDevices") or []) + [did]))
        applied = await patch_policy(
            user["Id"], EnableAllDevices=False, EnabledDevices=allowed
        )
    except EmbyError as e:
        return await update.effective_message.reply_text(f"操作失败：{e}")
    note = "" if "EnabledDevices" in applied else "\n注意：该版本 Emby 无 EnabledDevices 字段，仅关闭了“允许所有设备”"
    await update.effective_message.reply_text(f"已加入白名单{note}")


async def cmd_lockdev(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    if len(ctx.args) < 2 or ctx.args[1].lower() not in ("on", "off"):
        return await update.effective_message.reply_text("用法：/lockdev 用户名 on|off")
    user = await find_user(ctx.args[0])
    if not user:
        return await update.effective_message.reply_text("用户不存在")
    on = ctx.args[1].lower() == "on"
    try:
        await patch_policy(user["Id"], EnableAllDevices=not on)
    except EmbyError as e:
        return await update.effective_message.reply_text(f"操作失败：{e}")
    await update.effective_message.reply_text(
        "已开启设备白名单，未在白名单内的设备（含重装后的新设备）无法播放"
        if on
        else "已关闭设备白名单，允许所有设备"
    )


async def cmd_noplay(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    if len(ctx.args) < 2 or ctx.args[1].lower() not in ("on", "off"):
        return await update.effective_message.reply_text("用法：/noplay 用户名 on|off")
    user = await find_user(ctx.args[0])
    if not user:
        return await update.effective_message.reply_text("用户不存在")
    ban = ctx.args[1].lower() == "on"
    try:
        applied = await patch_policy(user["Id"], EnableMediaPlayback=not ban)
    except EmbyError as e:
        return await update.effective_message.reply_text(f"操作失败：{e}")
    if "EnableMediaPlayback" not in applied:
        return await update.effective_message.reply_text("当前 Emby 版本的策略里没有该字段，改用 /lockdev")
    if ban:
        await kick_user(user["Id"])
    await update.effective_message.reply_text("已禁用播放权限" if ban else "已恢复播放权限")


async def cmd_sessions(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    items = await emby.sessions()
    active = [s for s in items if s.get("NowPlayingItem")]
    if not active:
        return await update.effective_message.reply_text("当前没有正在播放的会话")
    lines = []
    for s in active[:30]:
        name = s.get("UserName", "?")
        client = s.get("Client") or s.get("DeviceName") or "?"
        title = s["NowPlayingItem"].get("Name", "?")
        lines.append(f"{esc(name)} · {esc(client)} · {esc(title)}")
    await update.effective_message.reply_text("\n".join(lines))


async def kick_user(user_id: str):
    for s in await emby.sessions():
        if s.get("UserId") == user_id:
            try:
                await emby.stop_session(s["Id"])
            except EmbyError as e:
                log.warning("停止会话失败 %s: %s", s["Id"], e)


async def cmd_kick(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    if not ctx.args:
        return await update.effective_message.reply_text("用法：/kick 用户名")
    user = await find_user(ctx.args[0])
    if not user:
        return await update.effective_message.reply_text("用户不存在")
    await kick_user(user["Id"])
    await update.effective_message.reply_text("已掐断该用户所有播放")


async def run_expiry(ctx: ContextTypes.DEFAULT_TYPE | None = None):
    rows = store.due(DB_PATH, int(dt.datetime.now().timestamp()))
    done = []
    for r in rows:
        try:
            await patch_policy(r["emby_id"], IsDisabled=True)
            await kick_user(r["emby_id"])
            store.mark_disabled(DB_PATH, r["emby_id"])
            done.append(r["username"])
        except EmbyError as e:
            log.warning("到期处理失败 %s: %s", r["username"], e)
    if done and ctx and ctx.application:
        for admin in ADMIN_IDS:
            try:
                await ctx.application.bot.send_message(
                    admin, "已自动禁用到期账号：" + "、".join(done)
                )
            except Exception:
                pass
    return done


async def run_weak_ban(ctx: ContextTypes.DEFAULT_TYPE | None = None):
    """弱密码绑定宽限到期：自动封禁账号（需 EMBY_API_KEY 的管理写入权限）。"""
    if not WEAK_PW_AUTO_BAN:
        return []
    now = int(dt.datetime.now().timestamp())
    done = []
    for r in store.pending_weak(DB_PATH):
        if int(r["dead_at"]) > now:
            continue
        uid = r["emby_id"]
        try:
            pol = await emby.policy(uid)
            if pol.get("IsAdministrator"):
                store.mark_weak(DB_PATH, uid, "skipped")
                continue
            if not pol.get("IsDisabled"):
                await patch_policy(uid, IsDisabled=True)
                await kick_user(uid)
            store.mark_weak(DB_PATH, uid, "banned")
            done.append(r["username"])
        except EmbyError as e:
            # 权限不足/网络失败：保持 pending 下轮重试
            log.warning("弱密码超期封禁失败 %s: %s", r["username"], e)
    if done and ctx and ctx.application:
        for admin in ADMIN_IDS:
            try:
                await ctx.application.bot.send_message(
                    admin, "弱密码超期未改，已自动封禁：" + "、".join(done)
                )
            except Exception:
                pass
    return done


async def cmd_expire(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    done = await run_expiry()
    await update.effective_message.reply_text(
        "本次禁用：" + ("、".join(done) if done else "无到期账号")
    )


async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE):
    log.exception("处理命令出错", exc_info=ctx.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(f"出错了：{ctx.error}")
        except Exception:
            pass


async def post_init(app: Application):
    await app.bot.set_my_commands(
        [
            BotCommand("bind", "绑定 Emby 账号"),
            BotCommand("me", "我的账号状态"),
            BotCommand("new", "开户（管理员）"),
            BotCommand("reset", "重置密码（管理员）"),
            BotCommand("devices", "查看设备（管理员）"),
            BotCommand("sessions", "在线会话（管理员）"),
            BotCommand("list", "账号列表（管理员）"),
        ]
    )


def main():
    store.init(DB_PATH)
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    handlers = {
        "start": cmd_start, "help": cmd_start, "bind": cmd_bind, "me": cmd_me,
        "unbind": cmd_unbind, "new": cmd_new, "reset": cmd_reset, "del": cmd_del,
        "list": cmd_list, "devices": cmd_devices, "bandev": cmd_bandev,
        "allowdev": cmd_allowdev, "lockdev": cmd_lockdev, "noplay": cmd_noplay,
        "sessions": cmd_sessions, "kick": cmd_kick, "expire": cmd_expire,
    }
    for name, fn in handlers.items():
        app.add_handler(CommandHandler(name, fn))
    app.add_error_handler(on_error)
    if app.job_queue:
        app.job_queue.run_daily(run_expiry, time=dt.time(hour=9, minute=0), name="expiry")
        app.job_queue.run_daily(run_weak_ban, time=dt.time(hour=9, minute=5), name="weakpw")
    log.info("bot 启动，管理员 %s", ADMIN_IDS or "未配置")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
