# -*- coding: utf-8 -*-
"""用户访问门禁：成员资格（必须已加入指定群/频道）+ 安全码（必须已设置）双重校验。

与需求逐条对应：
  · 成员资格**只**按「是否加入 force_join_chats 里配置的群/频道」判定，实时向 Telegram
    查 getChatMember（沿用 bot_user._fj_check3 的三态结果），不拿 Emby 状态/绑定状态推断；
  · 两项独立：已加入但没设安全码 → 受限并强制引导设置；未加入但已设安全码 → 仍按暂停；
  · 未通过一律「暂停」：状态落 user_gate 表，**不删用户、不改 users_meta / Emby / 绑定 / 配置**；
  · 查询失败（TG 接口超时、结果异常、安全码状态读不出来）→ fail-closed，判为受限并提示稍后重试，
    同时记日志（logger.warning，前缀 [门禁]）；
  · 幂等：状态没变不写库（重复触发零写入）；同一类提示在冷却期内不重复发送；
  · 恢复：交互时自动复检，加入频道/设好安全码后自动解除暂停；后台巡检线程定期复检
    已绑定但暂停的账号（及活跃账号是否退群），恢复失败保持受限并记录 last_error。
"""
from __future__ import annotations

import datetime
import logging
import sqlite3
import threading
import time

from app.core.config import cfg
from app.core.database import query_db

logger = logging.getLogger("uvicorn")

_SCHEMA_READY = [False]
_SCHEMA_LOCK = threading.Lock()
_GRACE_SCHEMA_READY = [False]
_GRACE_SCHEMA_LOCK = threading.Lock()
_LOCK_GUARD = threading.Lock()
_LOCKS = [None]
_SWEEP_STARTED = [False]
_SWEEP_LOCK = threading.Lock()

# 这些指令属于「满足门禁所需的账号/凭据操作」，暂停期间放行（不含任何功能查询）
BYPASS_CMDS = {"bind", "register", "resetpw", "resetpwd", "safecode", "sc", "cancel"}

# 暂停期间仍然放行的按钮（验证/重试/安全码说明）
BYPASS_CALLBACKS = {"u_fj_check", "u_gate_check", "u_gate_sec"}


# ---------------------------------------------------------------- 配置

def _cfg_bool(key, default=False):
    try:
        v = cfg.get(key, default)
    except Exception:
        return default
    if v is None:
        return default
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return bool(v)


def _cfg_num(key, default):
    try:
        return float(cfg.get(key, default))
    except Exception:
        return float(default)


def gate_enabled() -> bool:
    """门禁总开关：gate_enable 显式为真，或沿用既有 force_join_enable（强制加入频道/群）。"""
    try:
        if _cfg_bool("gate_enable", False):
            return True
        from app.services import bot_user as BU
        return bool(BU._fj_enabled())
    except Exception:
        return False


def require_safecode() -> bool:
    return _cfg_bool("gate_require_safecode", True)


def admin_exempt() -> bool:
    return _cfg_bool("gate_admin_exempt", True)


def _notice_cooldown() -> float:
    try:
        return max(5.0, _cfg_num("gate_notice_cooldown", 60))
    except Exception:
        return 60.0


def _now() -> str:
    import datetime
    tz = datetime.timezone(datetime.timedelta(hours=8))
    return datetime.datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S")


def _locks():
    with _LOCK_GUARD:
        if _LOCKS[0] is None:
            from app.services.bot_user import _KeyedLocks
            _LOCKS[0] = _KeyedLocks()
        return _LOCKS[0]


# ---------------------------------------------------------------- 存储

def ensure_schema() -> None:
    if _SCHEMA_READY[0]:
        return
    with _SCHEMA_LOCK:
        if _SCHEMA_READY[0]:
            return
        try:
            query_db(
                "CREATE TABLE IF NOT EXISTS user_gate ("
                " user_id TEXT PRIMARY KEY, chat_id TEXT DEFAULT '',"
                " member_state TEXT DEFAULT 'unknown', safecode_set INTEGER DEFAULT -1,"
                " state TEXT DEFAULT 'paused', pause_reason TEXT DEFAULT 'unchecked',"
                " last_error TEXT DEFAULT '', checked_at TEXT DEFAULT '',"
                " updated_at TEXT DEFAULT '', notice_key TEXT DEFAULT '',"
                " notice_at TEXT DEFAULT '', created_at TEXT DEFAULT '')")
        except Exception as e:
            logger.warning(f"[门禁] 建表失败: {e}")
            return
        _SCHEMA_READY[0] = True


def _row(key):
    try:
        r = query_db("SELECT * FROM user_gate WHERE user_id = ?", (str(key),), one=True)
        return dict(r) if r else None
    except Exception:
        return None


def _ensure_row(key, chat_id=""):
    ensure_schema()
    row = _row(key)
    if row is None:
        now = _now()
        try:
            query_db(
                "INSERT OR IGNORE INTO user_gate (user_id, chat_id, created_at, updated_at) "
                "VALUES (?,?,?,?)", (str(key), chat_id or "", now, now))
        except Exception as e:
            logger.warning(f"[门禁] 初始化状态行失败 key={key}: {e}")
        row = _row(key)
    return row


def _update(key, fields: dict) -> bool:
    if not fields:
        return True
    try:
        cols = ", ".join(f"{k} = ?" for k in fields)
        rv = query_db(f"UPDATE user_gate SET {cols}, updated_at = ? WHERE user_id = ?",
                      tuple(fields.values()) + (_now(), str(key)))
        return bool(rv)
    except Exception as e:
        logger.error(f"[门禁] 写入状态失败 key={key}: {e}")
        return False


# ---------------------------------------------------------------- 探测（真实来源）

def _membership_required() -> bool:
    """是否要校验成员资格：force_join_enable 打开且配置了群/频道。"""
    try:
        from app.services import bot_user as BU
        return bool(BU._fj_enabled())
    except Exception:
        return False


def _member_probe(chat_id, force=False):
    """查成员资格。返回 (state, missing, error)，state ∈ joined|not_joined|unknown|na。"""
    try:
        from app.services import bot_user as BU
        st, missing, err = BU._fj_check3(chat_id, force=force)
        return st, list(missing or []), (err or "")
    except Exception as e:
        logger.warning(f"[门禁] 成员资格查询异常 chat={chat_id}: {e}")
        return "unknown", [], f"{type(e).__name__}"


def _sec_probe(uid):
    """查安全码是否已设置。返回 (state, error)：state ∈ set|unset|unknown。"""
    try:
        from app.services import bot_user as BU
        return ("set" if BU._sec_get(uid) else "unset"), ""
    except Exception as e:
        logger.warning(f"[门禁] 安全码状态查询失败 uid={uid}: {e}")
        return "unknown", f"{type(e).__name__}"


# ---------------------------------------------------------------- 评估

def _compute_state(m_state, sec_state, bound):
    """纯函数：由两项探测结果推出 (state, reason)。"""
    if m_state == "unknown" or sec_state == "unknown":
        return "paused", "check_failed"
    if m_state == "not_joined":
        if bound and sec_state == "unset":
            return "paused", "membership+safecode"
        return "paused", "membership"
    if bound and sec_state == "unset":
        return "paused", "safecode"
    return "active", "none"


def evaluate(chat_id=None, user_id=None, force=False) -> dict:
    """评估并落库一个主体的门禁状态（幂等：状态没变不写库）。

    返回 dict：key/user_id/chat_id/bound/member_state/missing/safecode_set/
              state/reason/error/changed/prev_state/prev_reason。
    """
    from app.services import bot_user as BU
    cid = str(chat_id) if chat_id not in (None, "") else ""
    uid = str(user_id or "").strip()
    bound = False
    if cid:
        try:
            b = BU.get_binding(cid)
        except Exception:
            b = None
        if b:
            uid = str(b.get("user_id") or uid).strip()
            bound = bool(uid)
    key = uid if (bound or (uid and not cid)) else f"tg:{cid}"

    with _locks().hold(key):
        row0 = _ensure_row(key, cid) or {}
        prev_state = str(row0.get("state") or "")
        prev_reason = str(row0.get("pause_reason") or "")
        if prev_reason == "unchecked":
            # 只登记过、还没评估过的行不算「曾经暂停」，不能误发「已恢复」提示
            prev_state, prev_reason = "", ""

        # ---- 成员资格（只按群/频道成员身份）----
        missing, m_err = [], ""
        if _membership_required():
            if not cid:
                m_state, m_err = "not_joined", "no_tg_binding"
            else:
                m_state, missing, m_err = _member_probe(cid, force=force)
        else:
            m_state = "na"

        # ---- 安全码（仅已绑定账号需要；未绑定会话没有账号可设）----
        sec_state, s_err = "na", ""
        if require_safecode() and bound:
            sec_state, s_err = _sec_probe(uid)

        state, reason = _compute_state(m_state, sec_state, bound)
        error = ""
        if m_state == "unknown":
            error = f"member:{m_err or 'query_failed'}"
            logger.warning(f"[门禁] 成员资格查询失败，按受限处理 key={key} cid={cid or '-'} err={error}")
        elif sec_state == "unknown":
            error = f"safecode:{s_err or 'query_failed'}"
            logger.warning(f"[门禁] 安全码状态查询失败，按受限处理 key={key} err={error}")
        elif m_state == "not_joined" and not cid:
            error = "no_tg_binding"

        sec_flag = 1 if sec_state == "set" else (0 if sec_state == "unset" else -1)
        new_vals = {
            "chat_id": cid or str(row0.get("chat_id") or ""),
            "member_state": m_state,
            "safecode_set": sec_flag,
            "state": state,
            "pause_reason": reason,
            "last_error": error,
        }

        def _n(v):
            return "" if v is None else str(v)

        old_vals = {k: _n(row0.get(k)) for k in new_vals}
        cur_vals = {k: _n(v) for k, v in new_vals.items()}
        changed = old_vals != cur_vals
        if changed:
            fields = dict(new_vals)
            fields["checked_at"] = _now()
            if state == "active":
                # 恢复：清掉上一次的提示去重标记，下次再暂停时能重新提醒
                fields["notice_key"] = ""
                fields["notice_at"] = ""
            ok = _update(key, fields)
            if not ok:
                # 持久化失败：恢复/变更未落库 → 保持受限（fail-closed），记录原因供后续重试
                logger.warning(
                    f"[门禁] 状态写入失败，维持受限 key={key} cid={cid or '-'} 目标={state}/{reason}")
                if state == "active":
                    state, reason, error = "paused", "check_failed", "persist_failed"
                    changed = False
            elif prev_state != state or prev_reason != reason:
                logger.info(
                    f"[门禁] key={key} cid={cid or '-'} 状态变更 {prev_state or '-'}→{state} "
                    f"reason={reason} member={m_state} safecode={sec_state} err={error or '-'}")
        else:
            # 状态没变：只在之前暂停且很久没检查时刷新 checked_at（不作为状态写入）
            try:
                last = str(row0.get("checked_at") or "")
                if last and time.time() - time.mktime(time.strptime(last, "%Y-%m-%d %H:%M:%S")) > 1800:
                    query_db("UPDATE user_gate SET checked_at = ? WHERE user_id = ?", (_now(), str(key)))
            except Exception:
                pass

        return {
            "key": key, "user_id": uid, "chat_id": cid, "bound": bound,
            "member_state": m_state, "missing": missing,
            "safecode_set": sec_flag, "state": state, "reason": reason, "error": error,
            "changed": changed, "prev_state": prev_state, "prev_reason": prev_reason,
        }


# ---------------------------------------------------------------- 提示（幂等去重）

def _claim_notice(key, notice_key, force=False) -> bool:
    """判断这条提示现在该不该发。返回 True 表示可以发，并立刻记账。"""
    cooldown = _notice_cooldown()
    row = _row(key) or {}
    if not force:
        if str(row.get("notice_key") or "") == notice_key:
            try:
                age = time.time() - float(row.get("notice_at") or 0)
            except Exception:
                age = cooldown + 1  # 旧格式/坏值：允许重发一次并覆写为有效时间戳
            if age < cooldown:
                return False
    try:
        now = str(time.time())
        query_db("UPDATE user_gate SET notice_key = ?, notice_at = ?, updated_at = ? WHERE user_id = ?",
                 (notice_key, now, _now(), str(key)))
    except Exception:
        pass
    return True


def _chat_lines(chats):
    """把配置的群/频道拼成「名称 + 加入链接 / 查找方式」列表与按钮行。"""
    from app.services import bot_user as BU
    lines, rows = [], []
    for label, raw in chats:
        try:
            info = BU._fj_chat_info(raw) or {}
        except Exception:
            info = {}
        title = info.get("title") or label
        url = info.get("url") or ""
        lines.append(f"• <b>{BU._e(title)}</b>")
        if url:
            rows.append([BU._view_btn(f"➡️ 加入 {title}", url)])
        else:
            lines.append(f"　查找方式：Telegram 搜索「{BU._e(title)}」，或群 / 频道 ID：<code>{BU._e(raw)}</code>")
    return lines, rows


def _send_card(bot, cid, platform, res, force=False):
    """按受限原因发引导卡片（同一原因冷却期内不重复发）。"""
    from app.services import bot_user as BU
    reason = str(res.get("reason") or "")
    key = str(res.get("key") or "")
    notice_key = f"{res.get('state')}:{reason}"
    if not _claim_notice(key, notice_key, force=force):
        logger.info(f"[门禁] 提示已去重 key={key} reason={reason}（冷却期内不重复发送）")
        return

    if reason == "check_failed":
        rows = [[BU._btn("🔄 重试验证", "u_gate_check")]]
        txt = ("⏳ <b>暂时无法确认你的状态，请稍后重试</b>\n\n"
               "系统刚才校验失败（成员资格或安全码状态查询超时 / 异常）。\n"
               "为避免误放行，账号暂时保持<b>「暂停」</b>，数据与配置不受影响。\n\n"
               "请稍后点下方按钮重试，或再发一次指令。")
        BU._say(bot, cid, txt, platform, {"inline_keyboard": rows})
        return

    if reason in ("membership", "membership+safecode"):
        try:
            chats = BU._fj_chat_list()
        except Exception:
            chats = []
        lines, rows = _chat_lines(chats)
        body = [
            "⏸ <b>账号已暂停：未加入指定群组</b>",
            "",
            "本 Bot 只对已加入以下指定群组的用户开放，你当前尚未加入：",
            "",
        ] + lines + [""]
        missing = res.get("missing") or []
        if missing:
            body.append("⚠️ 尚未加入：" + "、".join(BU._e(lb) for lb, _ in missing))
        body.append("加入后点下方「✅ 我已加入，验证」，系统会自动解除暂停并恢复原有权限。")
        if reason == "membership+safecode":
            body += ["", "ℹ️ 另外：你还未设置<b>安全码</b>，加入后还需完成设置才能使用。"]
        try:
            g = _grace_row(cid)
        except Exception:
            g = None
        if g and str(g.get("status") or "") == "pending":
            body += ["", f"⏳ 你已退群，请在 <b>{_fmt_ts(g.get('deadline_ts'))}</b>（北京时间）前重新加入并验证；"
                         "逾期仍未加入将封禁并删除你绑定的账号。"]
        else:
            body += ["", "暂停期间不会删除账号、不会重置你的配置与历史记录。"]
        rows.append([BU._btn("✅ 我已加入，验证", "u_fj_check")])
        BU._say(bot, cid, "\n".join(body), platform, {"inline_keyboard": rows})
        return

    if reason == "safecode":
        txt = ("⏸ <b>账号已暂停：尚未设置安全码</b>\n\n"
               "成员资格已通过 ✅，但你还没有设置<b>安全码</b>。\n"
               "安全码用于忘记密码时自助重置，没有安全码不能使用 Bot。\n\n"
               "请发送（需要验证当前密码）：\n"
               "<code>/safecode set 当前密码 安全码</code>\n\n"
               "安全码 6-20 位字母或数字（纯数字也行），设完锁定不能自己改。\n"
               "设置完成后发 /start 即可恢复使用。")
        rows = [[BU._btn("🔐 安全码怎么设置", "u_gate_sec")]]
        BU._say(bot, cid, txt, platform, {"inline_keyboard": rows})
        return

    # 兜底：未知原因也按受限提示
    BU._say(bot, cid, "⏸ 账号已暂停，请点下方按钮重试验证。", platform,
            {"inline_keyboard": [[BU._btn("🔄 重试验证", "u_gate_check")]]})


def _notify_recovered(bot, cid, platform, res):
    key = str(res.get("key") or "")
    if not _claim_notice(key, "recovered", force=False):
        return
    try:
        from app.services import bot_user as BU
        BU._say(bot, cid, "✅ <b>验证通过，账号已恢复使用</b>\n\n成员资格与安全码均已满足，原有权限与功能已恢复。",
               platform)
    except Exception as e:
        logger.warning(f"[门禁] 恢复提示发送失败 cid={cid}: {e}")


# ---------------------------------------------------------------- 强制入口

def enforce(bot, cid, platform="tg", force=False, cmd="") -> bool:
    """统一门禁入口：通过返回 True；受限则发对应提示并返回 False。

    cmd 为去掉斜杠的命令名（如 'safecode'），用于放行「满足门禁所需的账号/凭据操作」。
    force=True 仅跳过成员资格查询缓存（点「验证」时用），不跳过提示去重。
    """
    if platform != "tg":
        return True
    if not gate_enabled():
        return True
    try:
        from app.services import bot_user as BU
        if admin_exempt() and BU._is_admin(cid):
            return True
    except Exception:
        pass

    c = str(cmd or "").strip().lower()
    if c in BYPASS_CMDS:
        try:
            evaluate(chat_id=cid, force=force)
        except Exception as e:
            logger.warning(f"[门禁] 校验异常（放行指令 /{c}）cid={cid}: {e}")
        return True

    try:
        res = evaluate(chat_id=cid, force=force)
    except Exception as e:
        # fail-closed：评估本身出错也必须挡住，不能误放行
        logger.error(f"[门禁] 校验异常，按受限处理 cid={cid}: {e}")
        try:
            from app.services import bot_user as BU
            BU._say(bot, cid, "⏳ 暂时无法确认你的状态，请稍后重试。",
                    platform, {"inline_keyboard": [[BU._btn("🔄 重试验证", "u_gate_check")]]})
        except Exception:
            pass
        return False

    # 成员资格已恢复（joined / 不校验）：若之前处于退群宽限期，立即取消待删除状态
    if res.get("member_state") in ("joined", "na"):
        try:
            _grace_resolve_if_joined(bot, cid, prechecked_joined=True)
        except Exception as e:
            logger.warning(f"[强制加群] 取消退群宽限期失败 cid={cid}: {e}")
    if res.get("state") == "active":
        if res.get("prev_state") and res.get("prev_state") != "active":
            _notify_recovered(bot, cid, platform, res)
        return True

    # 已绑定但未加入指定群组：进入宽限期（提醒 3 天内重新加入），
    # 不立即删除账号；重新加入后自动取消，逾期仍未加入由后台巡检封禁并删除。
    if res.get("bound") and res.get("member_state") == "not_joined":
        try:
            gres = _grace_start(bot, cid, source="gate_leave",
                                missing=res.get("missing"))
        except Exception as e:
            logger.warning(f"[强制加群] 启动退群宽限期失败 cid={cid}: {e}")
            gres = {}
        if gres.get("reminded"):
            # 首次退群提醒已发出（含群链接与验证按钮），不重复再发暂停卡片
            return False
        # 已有待处理宽限记录或提醒发送失败：走下面的卡片（按冷却去重，并展示截止时间）

    try:
        _send_card(bot, cid, platform, res)
    except Exception as e:
        logger.warning(f"[门禁] 引导卡片发送失败 cid={cid}: {e}")
    return False


def on_safecode_set(chat_id):
    """安全码刚设置成功：立刻重算一次门禁（不改任何其他状态）。失败返回 None。"""
    try:
        return evaluate(chat_id=chat_id, force=False)
    except Exception as e:
        logger.warning(f"[门禁] 安全码设置后复检失败 cid={chat_id}: {e}")
        return None


# ---------------------------------------------------------------- 全量登记（含未绑定）

def _all_account_ids() -> set:
    ids, linked = set(), set()
    try:
        for r in query_db("SELECT primary_id FROM emby_user_links WHERE primary_id IS NOT NULL AND primary_id <> ''") or []:
            ids.add(str(r["primary_id"]))
    except Exception:
        pass
    try:
        for r in query_db("SELECT emby1_id, emby2_id FROM emby_user_links") or []:
            for k in ("emby1_id", "emby2_id"):
                v = r[k]
                if v:
                    linked.add(str(v))
    except Exception:
        pass
    try:
        for r in query_db("SELECT user_id FROM users_meta") or []:
            u = str(r["user_id"] or "")
            if u and u not in linked:
                ids.add(u)
    except Exception:
        pass
    return {x for x in ids if x}


def _binding_chat_map() -> dict:
    out = {}
    try:
        for r in query_db("SELECT user_id, chat_id FROM tg_bindings") or []:
            uid = str(r["user_id"] or "").strip()
            cid = str(r["chat_id"] or "").strip()
            if uid and cid and uid not in out:
                out[uid] = cid
    except Exception:
        pass
    return out


def backfill_all() -> dict:
    """把现有全部用户（已绑定 + 未绑定机器人）登记进门禁表（只补缺行，不改已有状态）。"""
    ensure_schema()
    accounts = _all_account_ids()
    bound = _binding_chat_map()
    now = _now()
    added = 0
    for uid in accounts:
        row = _row(uid)
        cid = bound.get(uid, "")
        if row is None:
            try:
                query_db(
                    "INSERT OR IGNORE INTO user_gate (user_id, chat_id, member_state, safecode_set, "
                    "state, pause_reason, last_error, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (uid, cid, "unknown", -1, "paused", "unchecked", "", now, now))
                added += 1
            except Exception as e:
                logger.warning(f"[门禁] 登记用户失败 uid={uid}: {e}")
        elif cid and not str(row.get("chat_id") or ""):
            try:
                query_db("UPDATE user_gate SET chat_id = ?, updated_at = ? WHERE user_id = ?", (cid, now, uid))
            except Exception:
                pass
    # 已绑定但没有对应账号行的（理论不存在）也登记：按 tg:<cid> 走未绑定会话门禁
    try:
        have = {str(r["chat_id"] or "") for r in (query_db("SELECT chat_id FROM user_gate WHERE chat_id <> ''") or [])}
        for uid, cid in bound.items():
            if cid and cid not in have and _row(uid) is None:
                query_db(
                    "INSERT OR IGNORE INTO user_gate (user_id, chat_id, created_at, updated_at) VALUES (?,?,?,?)",
                    (f"tg:{cid}", cid, now, now))
                added += 1
    except Exception:
        pass
    logger.info(f"[门禁] 全量登记完成：账号 {len(accounts)} 个，已绑定 {len(bound)} 个，新增状态行 {added} 个")
    return {"accounts": len(accounts), "bound": len(bound), "added": added}


# ---------------------------------------------------------------- 后台巡检（自动恢复）

def _sweep_once(bot=None, limit: int = 60):
    ensure_schema()
    try:
        rows = query_db(
            "SELECT user_id, chat_id, state FROM user_gate WHERE chat_id IS NOT NULL AND chat_id <> '' "
            "ORDER BY RANDOM() LIMIT ?", (int(limit),)) or []
    except Exception as e:
        logger.warning(f"[门禁] 巡检读取待查列表失败: {e}")
        return {"checked": 0, "recovered": 0, "paused": 0}
    checked = recovered = paused = grace_started = 0
    for r in rows:
        cid = str(r["chat_id"] or "").strip()
        if not cid:
            continue
        checked += 1
        try:
            res = evaluate(chat_id=cid, force=False)
        except Exception as e:
            logger.warning(f"[门禁] 巡检评估失败 cid={cid}: {e}")
            continue
        if res.get("member_state") in ("joined", "na") and res.get("bound"):
            try:
                _grace_resolve_if_joined(bot, cid, prechecked_joined=True)
            except Exception as e:
                logger.warning(f"[门禁] 巡检取消失败的退群宽限期 cid={cid}: {e}")
        if res.get("state") == "active":
            if res.get("prev_state") not in (None, "", "active"):
                recovered += 1
                if bot is not None:
                    _notify_recovered(bot, cid, "tg", res)
        else:
            # 已绑定且确认未加入指定群组：进入 / 维持 3 天宽限期（不立即删号，逾期才处置）
            if res.get("bound") and res.get("member_state") == "not_joined":
                try:
                    gres = _grace_start(bot, cid, source="sweep_leave",
                                        missing=res.get("missing"))
                    if gres.get("action") == "grace_started":
                        grace_started += 1
                    paused += 1
                except Exception as e:
                    logger.warning(f"[门禁] 巡检退群宽限处理失败 cid={cid}: {e}")
                continue
            paused += 1
            if res.get("prev_state") == "active":
                # 由正常变为受限（例如安全码缺失）：主动提示一次
                if bot is not None:
                    try:
                        _send_card(bot, cid, "tg", res)
                    except Exception as e:
                        logger.warning(f"[门禁] 巡检提示发送失败 cid={cid}: {e}")
        time.sleep(0.05)
    try:
        gstat = _process_grace_once(bot)
    except Exception as e:
        logger.warning(f"[门禁] 巡检处理退群宽限到期失败: {e}")
        gstat = {}
    expired = int(gstat.get("expired", 0) or 0)
    if checked or expired:
        logger.info(
            f"[门禁] 巡检 {checked} 个已绑定账号：恢复 {recovered}，仍受限 {paused}，"
            f"新进宽限 {grace_started}，宽限取消 {int(gstat.get('resolved', 0) or 0)}，"
            f"逾期删除 {expired}，失败待重试 {int(gstat.get('failed', 0) or 0)}")
    return {"checked": checked, "recovered": recovered, "paused": paused,
            "grace_started": grace_started, "purged": expired,
            "grace": dict(gstat or {})}


def _sweep_loop(bot):
    interval = max(60.0, _cfg_num("gate_sweep_interval", 600))
    while True:
        try:
            if gate_enabled():
                _sweep_once(bot)
        except Exception as e:
            logger.warning(f"[门禁] 巡检异常: {e}")
        time.sleep(interval)


def start_sweeper(bot=None):
    if _SWEEP_STARTED[0]:
        return
    with _SWEEP_LOCK:
        if _SWEEP_STARTED[0]:
            return
        _SWEEP_STARTED[0] = True
    t = threading.Thread(target=_sweep_loop, args=(bot,), daemon=True, name="user-gate-sweep")
    t.start()
    logger.info("[门禁] 后台巡检线程已启动（自动复检已绑定账号的成员资格/安全码状态）")


def on_bot_start(bot=None):
    """Bot 启动时调用：建表 + 全量登记现有用户（含未绑定）+ 启动巡检。"""
    try:
        ensure_schema()
        ensure_grace_schema()
        backfill_all()
        start_sweeper(bot)
    except Exception as e:
        logger.warning(f"[门禁] 启动初始化失败: {e}")


# ---------------------------------------------------------------- 退群联动处置
#
# 需求：
#   · 用户退出「必须加入的指定群组」时，若已绑定账号 → 自动封禁并删除对应
#     Emby 账号 + 解除绑定 + 禁止继续使用 Bot，并提示「未加入指定群组」；
#   · 尚未绑定的用户退群时不立即处理；等其后续完成绑定（/bind、注册、赠予
#     注册、安全码重置自动绑定等）时立即校验，仍未加入则同样封禁删除；
#   · 已加入指定群组的用户保持正常使用。
# 触发入口：Telegram chat_member 实时事件 / 后台巡检 / 门禁状态 active→暂停 /
#           各绑定完成出口（on_bind_complete）。

def is_required_chat(chat_id) -> bool:
    """判断某个群/频道 chat_id 是否属于 force_join_chats（兼容 -100 前缀）。"""
    if not _membership_required():
        return False
    cid = str(chat_id or "").strip()
    if not cid:
        return False
    try:
        from app.services import bot_user as BU
        for _label, raw in BU._fj_chat_list():
            raw = str(raw)
            if cid == raw:
                return True
            try:
                if cid in [str(x) for x in BU._fj_candidates(raw)]:
                    return True
            except Exception:
                pass
            try:
                resolved = BU._FJ_RESOLVE.get(raw)
                if resolved and cid == str(resolved):
                    return True
            except Exception:
                pass
    except Exception:
        pass
    return False


def _remove_binding_rows(cid, b) -> None:
    """删除 tg_bindings 中该 TG / 该账号（含两台 raw id）的全部绑定记录。"""
    uid = ""
    ids = set()
    try:
        from app.services import bot_user as BU
        uid = str(BU._bget(b, "user_id", "") or "").strip()
        if uid:
            ids.add(uid)
        for k in ("emby1_id", "emby2_id"):
            v = str(BU._bget(b, k, "") or "").strip()
            if v:
                ids.add(v)
    except Exception:
        uid = str((b or {}).get("user_id") or "") if isinstance(b, dict) else ""
        if uid:
            ids.add(uid)
    try:
        query_db("DELETE FROM tg_bindings WHERE chat_id = ?", (str(cid),))
        for i in ids:
            if i:
                query_db("DELETE FROM tg_bindings WHERE user_id = ?", (i,))
    except Exception as e:
        logger.warning(f"[强制加群] 清理绑定记录失败 cid={cid}: {e}")
    try:
        from app.services import bot_user as BU
        BU._BIND_SYNC_AT.pop(str(cid), None)
        BU._pending_clear(str(cid))
    except Exception:
        pass


def _tg_username_of(cid, hint="", b=None) -> str:
    """取该 TG 用户的公开 @用户名（用于群内退群通知），找不到返回空串。

    优先级：事件携带的 username → tg_bindings.tg_username → 绑定记录内的 tg_username。
    """
    u = str(hint or "").strip().lstrip("@")
    if u:
        return u
    try:
        from app.core.database import query_db
        r = query_db("SELECT tg_username FROM tg_bindings WHERE chat_id = ?",
                     (str(cid or "").strip(),), one=True)
        u = str((dict(r).get("tg_username") if r else "") or "").strip().lstrip("@")
        if u:
            return u
    except Exception:
        pass
    try:
        if isinstance(b, dict):
            u = str(b.get("tg_username") or "").strip().lstrip("@")
            if u:
                return u
    except Exception:
        pass
    return ""


def _leave_notice_chats(chat_id="") -> list:
    """退群通知发到哪里：优先退出的那个群；没有时用指定群组列表里第一个群。

    配置里的群 ID 常写成纯数字（如 4362551388），Bot API 需要 -100 前缀的 chat_id，
    所以这里返回候选列表，发送时逐个尝试。
    """
    c = str(chat_id or "").strip()
    if c.startswith("-"):
        return [c]
    try:
        from app.services import bot_user as BU
        for _label, cid in (BU._fj_chat_list() or []):
            raw = str(cid or "").strip()
            if not raw:
                continue
            try:
                cands = [str(x) for x in (BU._fj_candidates(raw) or []) if str(x).strip()]
            except Exception:
                cands = [raw]
            if cands:
                return cands
    except Exception:
        pass
    return []


def _notify_group_leave(bot, tg_uid, res=None, chat_id="", source="chat_member",
                        tg_username="", b=None) -> int:
    """退群联动后在群内发一条退群通知（不发管理员私聊）。

    隐私要求：通知里**绝不出现 Emby 用户名**。
    · 找得到 TG @用户名 → 可点击的 @XXX 提及：「用户 @XXX 已退群」；
    · 找不到 → 不含任何账号信息的通用文案：「有一位用户已退群」。
    """
    if bot is None:
        return 0
    try:
        from app.services import bot_user as BU
    except Exception:
        return 0
    targets = _leave_notice_chats(chat_id)
    if not targets:
        logger.info(
            f"[强制加群] 无可用通知群，跳过退群通知 tg={tg_uid} src={source}")
        return 0
    hint = str(tg_username or "").strip()
    if not hint and isinstance(res, dict):
        hint = str(res.get("tg_username") or "").strip()
    uname = _tg_username_of(tg_uid, hint, b)
    if uname:
        who = f'<a href="https://t.me/{BU._e(uname)}">@{BU._e(uname)}</a>'
        text = f"🚪 用户 {who} 已退群"
    else:
        text = "🚪 有一位用户已退群"
    if isinstance(res, dict) and res.get("deleted"):
        text += "，其绑定的账号已同步删除。"
    else:
        text += "。"
    for target in targets:
        try:
            bot.send_message(target, text, platform="tg")
            return 1
        except Exception as e:
            logger.warning(
                f"[强制加群] 退群通知发群失败 chat={target} tg={tg_uid}: {e}")
    return 0


def _purge_bound_account(cid, b=None, source="leave", reason="") -> dict:
    """封禁并删除绑定账号 + 解除 TG 绑定。返回处置结果 dict。"""
    from app.services import bot_user as BU
    if b is None:
        try:
            b = BU.get_binding(cid)
        except Exception:
            b = None
    if not b:
        return {"purged": False, "reason": "unbound", "uid": "",
                "username": "", "banned": False, "deleted": False, "errors": []}
    try:
        b = dict(b)
    except Exception:
        pass
    uid = str(BU._bget(b, "user_id", "") or "").strip()
    username = str(BU._bget(b, "username", "") or "").strip()
    out = {"uid": uid, "username": username, "banned": False, "deleted": False,
           "purged": False, "errors": [],
           "tg_username": str(BU._bget(b, "tg_username", "") or "").strip()}
    if not uid and not username:
        out["errors"].append("missing_account")
        return out

    # 1) 封禁：停用 + 踢在线会话（失败不阻塞删除）
    try:
        from app.services import risk_service as _rs
        out["banned"] = bool(_rs.ban_user(uid or username))
    except Exception as e:
        out["errors"].append(f"ban:{e}")
        logger.warning(f"[强制加群] 封禁退群用户失败 cid={cid} uid={uid}: {e}")

    # 2) 删除账号：两台同名账号一并删除，并清理资料 / 关联
    try:
        from app.services import admin_ops as _ao
        _ao.delete_user(uid or username)
        out["deleted"] = True
    except Exception as e:
        if "找不到用户" in str(e):
            out["deleted"] = True
        else:
            out["errors"].append(f"delete:{e}")
            logger.warning(
                f"[强制加群] 删除退群用户账号失败 cid={cid} uid={uid} user={username}: {e}")

    # 3) 解除绑定：只有账号确实已删除才解绑；若仅封禁成功但删除失败，
    #    必须保留绑定关系以便后台下次巡检重试删除（否则会漏删账号）。
    if out["deleted"]:
        _remove_binding_rows(cid, b)
        out["purged"] = True

    try:
        from app.services import admin_ops as _ao
        _ao.audit(
            "gate_leave_purge", username or uid,
            f"tg={cid} src={source} banned={1 if out['banned'] else 0} "
            f"deleted={1 if out['deleted'] else 0} {reason}".strip(),
            source="bot",
        )
    except Exception:
        pass
    return out


def _send_blocked_card(bot, cid, platform="tg", username="", purged=None,
                       missing=None) -> None:
    """退群处置后的提示卡片：明确「未加入指定群组」并列出需加入的群/频道。"""
    from app.services import bot_user as BU
    try:
        chats = BU._fj_chat_list()
    except Exception:
        chats = []
    lines, rows = _chat_lines(chats)
    body = ["⛔ <b>未加入指定群组</b>", ""]
    if purged is not None:
        uname = str((purged or {}).get("username") or username or "").strip()
        who = f"：<b>{BU._e(uname)}</b>" if uname else ""
        body += [
            f"系统检测到你已退出必须加入的指定群组，已自动<b>封禁并删除</b>你绑定的账号{who}，",
            "并暂停该 Telegram 号继续使用 Bot。",
            "",
        ]
    body += ["本 Bot 仅对已加入以下指定群组的用户开放：", ""] + lines + [""]
    miss = [(lb, rw) for lb, rw in (missing or []) if lb or rw]
    if miss:
        body.append("⚠️ 尚未加入：" + "、".join(BU._e(lb or str(rw)) for lb, rw in miss))
        body.append("")
    body.append("重新加入后点下方「✅ 我已加入，验证」；账号已被删除的用户需重新注册或绑定。")
    rows.append([BU._btn("✅ 我已加入，验证", "u_fj_check")])
    BU._say(bot, cid, "\n".join(body), platform or "tg", {"inline_keyboard": rows})


# ---------------------------------------------------------------- 退群宽限期（3 天重新加入）
#
# 需求：退出必须加入的指定群组/频道后不立即删号，先私聊提醒用户 3 天内重新加入；
#       3 天内加入 → 取消删除、清掉待办状态；逾期仍未加入 → 才封禁并删除绑定账号。
# 状态机：pending（宽限中，已提醒/待提醒）→ resolved（重新加入/已无绑定/功能关闭，不删）
#                                    └→ expiring（到期处置中）→ expired（已删除）
# 失败恢复：提醒发送失败/超时不清 reminded_at，下轮巡检重试；到期校验遇到查询失败不删号；
#           删除失败回滚为 pending 并保留绑定，下轮重试；expiring 卡死记录可被巡检接管。

def ensure_grace_schema() -> None:
    if _GRACE_SCHEMA_READY[0]:
        return
    with _GRACE_SCHEMA_LOCK:
        if _GRACE_SCHEMA_READY[0]:
            return
        try:
            query_db(
                "CREATE TABLE IF NOT EXISTS leave_grace ("
                " chat_id TEXT PRIMARY KEY, user_id TEXT DEFAULT '', username TEXT DEFAULT '',"
                " tg_username TEXT DEFAULT '', left_chat_id TEXT DEFAULT '',"
                " left_chat_title TEXT DEFAULT '', source TEXT DEFAULT '',"
                " left_at REAL DEFAULT 0, deadline_ts REAL DEFAULT 0,"
                " reminded_at REAL DEFAULT 0, remind_tries INTEGER DEFAULT 0,"
                " status TEXT DEFAULT 'pending', resolved_at REAL DEFAULT 0,"
                " resolved_reason TEXT DEFAULT '', expired_at REAL DEFAULT 0,"
                " last_error TEXT DEFAULT '', created_at REAL DEFAULT 0,"
                " updated_at REAL DEFAULT 0)")
            query_db("CREATE INDEX IF NOT EXISTS idx_leave_grace_due "
                     "ON leave_grace(status, deadline_ts)")
        except Exception as e:
            logger.warning(f"[强制加群] 建退群宽限表失败: {e}")
            return
        _GRACE_SCHEMA_READY[0] = True


def _now_ts() -> float:
    return time.time()


def _fmt_ts(ts) -> str:
    try:
        dt = datetime.datetime.fromtimestamp(
            float(ts), datetime.timezone(datetime.timedelta(hours=8)))
        return dt.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return "-"


def _grace_seconds() -> float:
    hs = _cfg_num("gate_leave_grace_hours", 72)
    if hs <= 0:
        hs = 72.0
    return float(hs) * 3600.0


def _grace_exec(sql: str, args=()) -> int:
    """执行 leave_grace 写语句并返回影响行数（用于原子状态流转）。失败返回 0。"""
    ensure_grace_schema()
    from app.core.database import DB_PATH, DB_WRITE_LOCK
    conn = None
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        with DB_WRITE_LOCK:
            cur = conn.execute(sql, args)
            conn.commit()
            return int(cur.rowcount or 0)
    except Exception as e:
        logger.warning(f"[强制加群] 退群宽限写库失败: {e}")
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


def _grace_row(cid):
    ensure_grace_schema()
    try:
        r = query_db("SELECT * FROM leave_grace WHERE chat_id = ?", (str(cid or ""),), one=True)
        return dict(r) if r else None
    except Exception:
        return None


def _send_user_notice(bot, cid, text, keyboard=None) -> bool:
    """给用户私聊并尽量确认是否发送成功。

    优先走 send_private（真实 bot 上是能回报成败的出口）；测试/兼容桩没有布尔返回值时
    回退到 send_message。任何异常都只记日志返回 False，由调用方决定是否重试。
    """
    if bot is None:
        return False
    fn = getattr(bot, "send_private", None)
    if callable(fn):
        try:
            try:
                res = fn(cid, text, reply_markup=keyboard)
            except TypeError:
                res = fn(cid, text)
            if isinstance(res, bool):
                return res
        except Exception as e:
            logger.warning(f"[强制加群] 私聊通知发送异常 cid={cid}: {e}")
            return False
    try:
        bot.send_message(cid, text, platform="tg", reply_markup=keyboard)
        return True
    except Exception as e:
        logger.warning(f"[强制加群] 私聊通知发送异常 cid={cid}: {e}")
        return False


def _grace_reminder_text(row, missing=None):
    from app.services import bot_user as BU
    chats = [(str(a), str(b)) for a, b in (missing or []) if a or b]
    if not chats:
        try:
            chats = list(BU._fj_chat_list() or [])
        except Exception:
            chats = []
    lines, rows = _chat_lines(chats)
    deadline = _fmt_ts(row.get("deadline_ts"))
    left_title = str(row.get("left_chat_title") or "").strip()
    body = ["⏳ <b>退群提醒：请在 3 天内重新加入指定群组</b>", ""]
    if left_title:
        body.append(f"系统检测到你已退出：<b>{BU._e(left_title)}</b>")
    else:
        body.append("系统检测到你已退出必须加入的指定群组/频道。")
    body += [
        "",
        "账号已暂停使用 Bot，但绑定的账号暂时保留。",
        f"请在 <b>{deadline}</b>（北京时间）前重新加入以下群组/频道：",
        "",
    ] + lines + [
        "",
        "重新加入后点下方「✅ 我已加入，验证」，系统会自动解除暂停并取消删除。",
        "⚠️ 逾期仍未加入，将自动封禁并删除你绑定的账号，并解除绑定。",
    ]
    rows.append([BU._btn("✅ 我已加入，验证", "u_fj_check")])
    return "\n".join(body), {"inline_keyboard": rows}


def _grace_claim_gate_notice(row) -> None:
    """提醒发出后记一次门禁提示去重，避免紧接着又发一张内容重复的暂停卡片。"""
    uid = str((row or {}).get("user_id") or "").strip()
    if not uid:
        return
    try:
        _claim_notice(uid, "paused:membership", force=True)
    except Exception:
        pass


def _grace_try_remind(bot, row, missing=None) -> bool:
    """发送退群宽限提醒（每个宽限周期最多成功发送一次，失败可重试）。"""
    ensure_grace_schema()
    if not row:
        return False
    cid = str(row.get("chat_id") or "").strip()
    if not cid or float(row.get("reminded_at") or 0) > 0:
        return False
    now = _now_ts()
    if bot is None:
        _grace_exec("UPDATE leave_grace SET last_error = ?, updated_at = ? WHERE chat_id = ?",
                    ("bot_unavailable", now, cid))
        return False
    text, kb = _grace_reminder_text(row, missing=missing)
    ok = _send_user_notice(bot, cid, text, kb)
    if ok:
        n = _grace_exec(
            "UPDATE leave_grace SET reminded_at = ?, remind_tries = COALESCE(remind_tries,0) + 1,"
            " last_error = '', updated_at = ? WHERE chat_id = ? AND status = 'pending'",
            (now, now, cid))
        if n:
            _grace_claim_gate_notice(row)
            logger.info(f"[强制加群] 已发送退群宽限提醒 tg={cid} deadline={_fmt_ts(row.get('deadline_ts'))}")
            return True
        return False
    _grace_exec(
        "UPDATE leave_grace SET remind_tries = COALESCE(remind_tries,0) + 1,"
        " last_error = ?, updated_at = ? WHERE chat_id = ? AND status = 'pending'",
        ("remind_failed", now, cid))
    logger.warning(f"[强制加群] 退群宽限提醒发送失败，稍后巡检重试 tg={cid}")
    return False


def _grace_resolve_raw(cid, reason, bot=None, notify=True) -> bool:
    """把待处理的宽限记录标记为 resolved（不删除账号），可选私聊通知用户。"""
    ensure_grace_schema()
    cid = str(cid or "").strip()
    if not cid:
        return False
    row = _grace_row(cid)
    if not row or str(row.get("status") or "") not in ("pending", "expiring"):
        return False
    now = _now_ts()
    n = _grace_exec(
        "UPDATE leave_grace SET status = 'resolved', resolved_at = ?, resolved_reason = ?,"
        " last_error = '', updated_at = ? WHERE chat_id = ? AND status IN ('pending','expiring')",
        (now, reason, now, cid))
    if not n:
        return False
    logger.info(f"[强制加群] 退群宽限已取消 tg={cid} reason={reason}")
    if notify and bot is not None:
        try:
            _send_user_notice(
                bot, cid,
                "✅ <b>已重新加入指定群组，账号保留</b>\n\n"
                "系统检测到你已重新加入必须加入的指定群组/频道，原定的退群删除已取消，"
                "绑定账号保留。\n现在可以继续使用 Bot。")
        except Exception as e:
            logger.warning(f"[强制加群] 宽限取消通知发送失败 tg={cid}: {e}")
    try:
        from app.services import admin_ops as _ao
        _ao.audit("gate_leave_cancel",
                  str(row.get("username") or row.get("user_id") or cid),
                  f"tg={cid} reason={reason}", source="bot")
    except Exception:
        pass
    return True


def _grace_start(bot, cid, chat_id="", chat_title="", source="", missing=None,
                 b=None, tg_username="") -> dict:
    """启动（或维持）退群宽限期。

    · 首次退群：写入 pending + deadline=now+72h，并私聊提醒用户；
    · 重复触发：不重置 deadline、不重复提醒；
    · 提醒发送失败：记录仍为 pending（reminded_at=0），后续巡检会重试提醒。
    """
    ensure_grace_schema()
    from app.services import bot_user as BU
    c = str(cid or "").strip()
    if not c or c.startswith("-") or not _membership_required():
        return {"action": "disabled"}
    with _locks().hold(f"grace:{c}"):
        now = _now_ts()
        row = _grace_row(c)
        binding = b if b is not None else BU.get_binding(c)
        if not binding and not (row and str(row.get("status") or "") in ("pending", "expiring")):
            return {"action": "unbound"}
        if row and str(row.get("status") or "") in ("pending", "expiring"):
            deadline = float(row.get("deadline_ts") or 0)
            return {"action": "grace_pending", "deadline_ts": deadline,
                    "reminded": False, "expired_due": bool(deadline and now >= deadline),
                    "status": str(row.get("status") or "")}
        uid = str(BU._bget(binding, "user_id", "") or (row.get("user_id") if row else "") or "").strip()
        uname = str(BU._bget(binding, "username", "") or (row.get("username") if row else "") or "").strip()
        tgu = str(tg_username or BU._bget(binding, "tg_username", "") or "").strip()
        if not tgu:
            tgu = _tg_username_of(c, "", binding)
        lc = str(chat_id or "").strip()
        lt = str(chat_title or "").strip()
        if not lc and missing:
            try:
                lc = str((missing[0][1] if missing[0] and len(missing[0]) > 1 else "") or "")
            except Exception:
                lc = ""
        if not lt and missing:
            try:
                lt = str(missing[0][0] or "")
            except Exception:
                lt = ""
        deadline = now + _grace_seconds()
        if row is None:
            n = _grace_exec(
                "INSERT OR REPLACE INTO leave_grace (chat_id, user_id, username, tg_username,"
                " left_chat_id, left_chat_title, source, left_at, deadline_ts, reminded_at,"
                " remind_tries, status, resolved_at, resolved_reason, expired_at, last_error,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (c, uid, uname, tgu, lc, lt, str(source or ""), now, deadline,
                 0, 0, "pending", 0, "", 0, "", now, now))
        else:
            n = _grace_exec(
                "UPDATE leave_grace SET user_id = ?, username = ?, tg_username = ?,"
                " left_chat_id = ?, left_chat_title = ?, source = ?, left_at = ?,"
                " deadline_ts = ?, reminded_at = 0, remind_tries = 0, status = 'pending',"
                " resolved_at = 0, resolved_reason = '', expired_at = 0, last_error = '',"
                " updated_at = ? WHERE chat_id = ?",
                (uid, uname, tgu, lc, lt, str(source or ""), now, deadline, now, c))
        if not n:
            logger.warning(f"[强制加群] 写入退群宽限记录失败 tg={c}")
            return {"action": "failed"}
        try:
            # 退群后立即失效旧的「已加入」缓存，保证门禁/巡检马上看到未加入
            BU._FJ_CACHE.pop(c, None)
        except Exception:
            pass
        row = _grace_row(c) or {"chat_id": c, "deadline_ts": deadline}
        reminded = _grace_try_remind(bot, row, missing=missing)
        logger.info(f"[强制加群] 用户退群进入宽限期 tg={c} uid={uid} "
                    f"deadline={_fmt_ts(deadline)} reminded={1 if reminded else 0} src={source}")
        try:
            from app.services import admin_ops as _ao
            _ao.audit("gate_leave_grace", uname or uid or c,
                      f"tg={c} src={source} deadline={_fmt_ts(deadline)}", source="bot")
        except Exception:
            pass
        return {"action": "grace_started", "deadline_ts": deadline,
                "reminded": bool(reminded), "row": _grace_row(c) or row}


def _grace_resolve_if_joined(bot, cid, prechecked_joined=False, reason="rejoined") -> bool:
    """若该 TG 用户有待处理的退群宽限且当前已重新加入，则取消删除并清理状态。"""
    ensure_grace_schema()
    c = str(cid or "").strip()
    if not c:
        return False
    with _locks().hold(f"grace:{c}"):
        row = _grace_row(c)
        if not row or str(row.get("status") or "") not in ("pending", "expiring"):
            return False
        if not prechecked_joined:
            try:
                from app.services import bot_user as BU
                state, _missing, err = BU._fj_check3(c, force=True)
            except Exception as e:
                state, err = "unknown", f"{type(e).__name__}"
            if state not in ("joined", "na"):
                if state == "unknown":
                    _grace_exec("UPDATE leave_grace SET last_error = ?, updated_at = ? "
                                "WHERE chat_id = ? AND status IN ('pending','expiring')",
                                (f"check:{err or 'failed'}", _now_ts(), c))
                return False
        return _grace_resolve_raw(c, reason=reason, bot=bot, notify=True)


def on_member_joined(bot, tg_uid, chat_id=None, chat_title="", source="chat_member") -> dict:
    """处理用户重新加入指定群组/频道（chat_member 实时事件入口）。"""
    if not _membership_required():
        return {"action": "disabled"}
    if chat_id not in (None, "") and not is_required_chat(chat_id):
        return {"action": "ignored_chat"}
    cid = str(tg_uid or "").strip()
    if not cid or cid.startswith("-"):
        return {"action": "ignored"}
    ensure_grace_schema()
    with _locks().hold(f"grace:{cid}"):
        row = _grace_row(cid)
        if not row or str(row.get("status") or "") not in ("pending", "expiring"):
            return {"action": "no_grace", "tg": cid}
        try:
            from app.services import bot_user as BU
            state, missing, err = BU._fj_check3(cid, force=True)
        except Exception as e:
            state, missing, err = "unknown", [], f"{type(e).__name__}"
        if state in ("joined", "na"):
            ok = _grace_resolve_raw(cid, reason="rejoined", bot=bot, notify=True)
            return {"action": "resolved" if ok else "skipped", "tg": cid}
        if state == "unknown":
            _grace_exec("UPDATE leave_grace SET last_error = ?, updated_at = ? "
                        "WHERE chat_id = ? AND status IN ('pending','expiring')",
                        (f"check:{err or 'failed'}", _now_ts(), cid))
            return {"action": "unknown", "tg": cid}
        # 只重新加入了其中一个群/频道，仍缺其他指定群组：保持宽限，不重置期限、不重复提醒
        return {"action": "still_missing", "tg": cid, "missing": missing}


def _grace_expired_text(row, missing=None):
    from app.services import bot_user as BU
    chats = [(str(a), str(b)) for a, b in (missing or []) if a or b]
    if not chats:
        try:
            chats = list(BU._fj_chat_list() or [])
        except Exception:
            chats = []
    lines, rows = _chat_lines(chats)
    left_title = str(row.get("left_chat_title") or "").strip()
    left_at = _fmt_ts(row.get("left_at"))
    deadline = _fmt_ts(row.get("deadline_ts"))
    body = ["⏰ <b>逾期未重新加入，账号已删除</b>", ""]
    if left_title:
        body.append(f"你在 {left_at} 退出指定群组 <b>{BU._e(left_title)}</b> 后，"
                    f"未在 {deadline} 前重新加入。")
    else:
        body.append(f"你在退出指定群组/频道后，未在 {deadline} 前重新加入。")
    body += [
        "",
        "系统已按规则自动<b>封禁并删除</b>你绑定的账号，并解除 Telegram 绑定。",
        "",
        "如需继续使用，请先重新加入以下群组/频道，再重新注册或绑定账号：",
        "",
    ] + lines
    rows.append([BU._btn("✅ 我已加入，验证", "u_fj_check")])
    return "\n".join(body), {"inline_keyboard": rows}


def _grace_process_one(bot, row, now=None) -> str:
    """处理单条宽限记录：未到期补发提醒；到期复核成员资格；确认仍未加入才删除账号。"""
    ensure_grace_schema()
    from app.services import bot_user as BU
    now = _now_ts() if now is None else float(now)
    cid = str((row or {}).get("chat_id") or "").strip()
    if not cid:
        return "skipped"
    with _locks().hold(f"grace:{cid}"):
        cur = _grace_row(cid)
        if not cur or str(cur.get("status") or "") not in ("pending", "expiring"):
            return "skipped"
        status = str(cur.get("status") or "")
        deadline = float(cur.get("deadline_ts") or 0)
        if status == "pending" and now < deadline:
            if float(cur.get("reminded_at") or 0) <= 0:
                return "reminded" if _grace_try_remind(bot, cur) else "pending"
            return "pending"
        # 到期（或上次处置中断遗留的 expiring）：先实时复核成员资格，绝不误删已重新加入的人
        b = BU.get_binding(cid)
        if not b:
            if status == "expiring":
                # 上次已删号并解绑、但状态落库没来得及成功：补记为已到期删除
                _grace_exec(
                    "UPDATE leave_grace SET status = 'expired', expired_at = ?, resolved_at = ?,"
                    " resolved_reason = 'deadline_recovered', updated_at = ?"
                    " WHERE chat_id = ? AND status = 'expiring'",
                    (now, now, now, cid))
                logger.info(f"[强制加群] 退群宽限到期账号已删除（状态补记） tg={cid}")
                return "expired"
            n = _grace_exec(
                "UPDATE leave_grace SET status = 'resolved', resolved_at = ?,"
                " resolved_reason = 'no_binding', updated_at = ?"
                " WHERE chat_id = ? AND status IN ('pending','expiring')",
                (now, now, cid))
            return "resolved" if n else "skipped"
        if not _membership_required():
            n = _grace_exec(
                "UPDATE leave_grace SET status = 'resolved', resolved_at = ?,"
                " resolved_reason = 'disabled', updated_at = ?"
                " WHERE chat_id = ? AND status IN ('pending','expiring')",
                (now, now, cid))
            return "resolved" if n else "skipped"
        try:
            state, missing, err = BU._fj_check3(cid, force=True)
        except Exception as e:
            state, missing, err = "unknown", [], f"{type(e).__name__}"
        if state in ("joined", "na"):
            ok = _grace_resolve_raw(cid, reason="rejoined", bot=bot, notify=True)
            return "resolved" if ok else "skipped"
        if state == "unknown":
            _grace_exec(
                "UPDATE leave_grace SET last_error = ?, updated_at = ? "
                "WHERE chat_id = ? AND status IN ('pending','expiring')",
                (f"check:{err or 'failed'}", now, cid))
            if not _grace_reminded(cur):
                _grace_try_remind(bot, cur)
            logger.warning(f"[强制加群] 宽限到期复核成员失败，暂不删号稍后重试 tg={cid} err={err}")
            return "unknown"
        # 明确仍未加入
        if status == "pending":
            claimed = _grace_exec(
                "UPDATE leave_grace SET status = 'expiring', updated_at = ?"
                " WHERE chat_id = ? AND status = 'pending' AND deadline_ts <= ?",
                (now, cid, now))
            if not claimed:
                return "skipped"
            cur = _grace_row(cid) or cur
        res = _purge_bound_account(cid, b, source="grace_expired",
                                   reason=f"deadline:{_fmt_ts(deadline)}")
        if res.get("deleted") or res.get("purged"):
            errs = "; ".join(str(x) for x in (res.get("errors") or []))[:500]
            try:
                y = _grace_row(cid)
                u = str((y or {}).get("user_id") or cur.get("user_id") or "")
                nm = str((y or {}).get("username") or cur.get("username") or "")
            except Exception:
                u, nm = cur.get("user_id") or "", cur.get("username") or ""
            _grace_exec(
                "UPDATE leave_grace SET status = 'expired', expired_at = ?, resolved_at = ?,"
                " resolved_reason = 'deadline', last_error = ?, updated_at = ?"
                " WHERE chat_id = ? AND status = 'expiring'",
                (now, now, errs, now, cid))
            try:
                text, kb = _grace_expired_text(cur, missing=missing)
                _send_user_notice(bot, cid, text, kb)
            except Exception as e:
                logger.warning(f"[强制加群] 逾期删除通知发送失败 tg={cid}: {e}")
            logger.info(f"[强制加群] 宽限期满仍未加入，已封禁并删除账号 tg={cid} "
                        f"uid={res.get('uid')} banned={res.get('banned')} deleted={res.get('deleted')}")
            return "expired"
        errs = "; ".join(str(x) for x in (res.get("errors") or []))[:500] or "purge_failed"
        _grace_exec(
            "UPDATE leave_grace SET status = 'pending', last_error = ?, updated_at = ?"
            " WHERE chat_id = ? AND status = 'expiring'",
            (errs, now, cid))
        logger.warning(f"[强制加群] 宽限期满处置失败，已回滚待下轮重试 tg={cid}: {errs}")
        return "failed"


def _grace_reminded(row) -> bool:
    try:
        return float((row or {}).get("reminded_at") or 0) > 0
    except Exception:
        return False


def _process_grace_once(bot=None, limit: int = 200) -> dict:
    """巡检入口：补发失败提醒 + 处理到期宽限记录。"""
    ensure_grace_schema()
    now = _now_ts()
    stats = {"checked": 0, "expired": 0, "resolved": 0, "pending": 0,
             "reminded": 0, "failed": 0, "unknown": 0}
    try:
        rows = query_db(
            "SELECT * FROM leave_grace WHERE status = 'expiring' OR ("
            " status = 'pending' AND (deadline_ts <= ? OR COALESCE(reminded_at, 0) <= 0))"
            " ORDER BY deadline_ts LIMIT ?", (now, int(limit))) or []
    except Exception as e:
        logger.warning(f"[强制加群] 读取退群宽限列表失败: {e}")
        return stats
    for r in rows:
        stats["checked"] += 1
        try:
            out = _grace_process_one(bot, dict(r), now=now)
        except Exception as e:
            logger.warning(f"[强制加群] 处理退群宽限异常 tg={(dict(r)).get('chat_id')}: {e}")
            try:
                _grace_exec("UPDATE leave_grace SET last_error = ?, updated_at = ? "
                            "WHERE chat_id = ? AND status IN ('pending','expiring')",
                            (f"process:{type(e).__name__}", now, dict(r).get("chat_id")))
            except Exception:
                pass
            stats["failed"] += 1
            continue
        if out in stats:
            stats[out] += 1
        time.sleep(0.02)
    if stats["checked"]:
        logger.info(f"[强制加群] 退群宽限巡检 {stats['checked']} 条："
                    f"到期删除 {stats['expired']}，取消 {stats['resolved']}，"
                    f"补发提醒 {stats['reminded']}，待处理 {stats['pending']}，"
                    f"失败重试 {stats['failed'] + stats['unknown']}")
    return stats


def on_member_left(bot, tg_uid, chat_id=None, chat_title="", source="chat_member",
                   tg_username="", tg_name="") -> dict:
    """处理用户退出指定群事件（chat_member 实时事件入口）。

    · 未绑定：只记录日志，不做处置；等后续绑定时由 on_bind_complete 校验。
    · 已绑定：不立即删号，进入 3 天宽限期并私聊提醒用户重新加入；
      宽限期内重新加入自动取消，逾期仍未加入才由巡检封禁并删除。
    """
    if not _membership_required():
        return {"action": "disabled"}
    if chat_id not in (None, "") and not is_required_chat(chat_id):
        return {"action": "ignored_chat"}
    cid = str(tg_uid or "").strip()
    if not cid:
        return {"action": "ignored"}
    from app.services import bot_user as BU
    try:
        if admin_exempt() and BU._is_admin(cid):
            return {"action": "admin_exempt"}
    except Exception:
        pass
    try:
        b = BU.get_binding(cid)
    except Exception:
        b = None
    if not b:
        logger.info(
            f"[强制加群] 未绑定用户退群，暂不立即处理（后续绑定时再校验） "
            f"tg={cid} chat={chat_id or '-'} src={source}")
        return {"action": "unbound_left", "tg": cid}

    gres = _grace_start(bot, cid, chat_id=chat_id, chat_title=chat_title,
                        source=source, b=b, tg_username=tg_username)
    if gres.get("action") == "grace_started":
        # 群内通知：只说明退群事实，不提前声称已删号，也绝不出现 Emby 用户名
        res_notify = {
            "uid": str(BU._bget(b, "user_id", "") or ""),
            "username": str(BU._bget(b, "username", "") or ""),
            "tg_username": str(tg_username or BU._bget(b, "tg_username", "") or ""),
            "deleted": False, "banned": False, "purged": False, "errors": [],
        }
        try:
            _notify_group_leave(bot, cid, res_notify, chat_id=chat_id, source=source,
                                tg_username=tg_username, b=b)
        except Exception as e:
            logger.warning(f"[强制加群] 退群群通知发送失败 cid={cid}: {e}")
    logger.info(
        f"[强制加群] 已绑定用户退群，进入 3 天重新加入宽限期 tg={cid} "
        f"uid={BU._bget(b, 'user_id', '')} action={gres.get('action')} "
        f"deadline={_fmt_ts(gres.get('deadline_ts'))} src={source}")
    return {"action": "grace", "tg": cid, "grace": gres, "purged": False}


def on_bind_complete(bot, cid, platform="tg", uid="", username="") -> dict:
    """绑定完成后立即按强制加群规则校验；未加入则进入 3 天宽限期并提醒，不立即删号。"""
    if not _membership_required():
        return {"checked": False, "purged": False, "grace": False, "state": "na"}
    from app.services import bot_user as BU
    c = str(cid or "").strip()
    if not c or c.startswith("-"):
        return {"checked": False, "purged": False, "grace": False, "state": "na"}
    try:
        state, missing, err = BU._fj_check3(c, force=True)
    except Exception as e:
        state, missing, err = "unknown", [], f"{type(e).__name__}"
    if state == "not_joined":
        try:
            b = BU.get_binding(c)
        except Exception:
            b = None
        if not b:
            b = {"user_id": str(uid or ""), "username": str(username or "")}
        gres = _grace_start(bot, c, source="bind_check", missing=missing, b=b)
        logger.info(
            f"[强制加群] 绑定完成后校验未加入指定群组，进入 3 天宽限期 tg={c} "
            f"uid={uid} action={gres.get('action')} "
            f"deadline={_fmt_ts(gres.get('deadline_ts'))}")
        return {"checked": True, "state": state, "missing": missing,
                "purged": False, "grace": True, "grace_action": gres.get("action"),
                "deadline_ts": gres.get("deadline_ts"), "result": gres}
    if state in ("joined", "na"):
        try:
            _grace_resolve_if_joined(bot, c, prechecked_joined=True)
        except Exception as e:
            logger.warning(f"[强制加群] 绑定校验取消退群宽限失败 cid={c}: {e}")
    if state == "unknown":
        logger.warning(
            f"[强制加群] 绑定完成后无法确认成员资格，暂不删号（门禁保持受限） cid={c} err={err}")
    return {"checked": True, "state": state, "missing": missing,
            "purged": False, "grace": False}
