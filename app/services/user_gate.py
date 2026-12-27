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

import logging
import threading
import time

from app.core.config import cfg
from app.core.database import query_db

logger = logging.getLogger("uvicorn")

_SCHEMA_READY = [False]
_SCHEMA_LOCK = threading.Lock()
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
            "⏸ <b>账号已暂停：尚未加入指定的群 / 频道</b>",
            "",
            "本 Bot 只对已加入以下群 / 频道的用户开放，你目前还没有加入：",
            "",
        ] + lines + [""]
        missing = res.get("missing") or []
        if missing:
            body.append("⚠️ 尚未加入：" + "、".join(BU._e(lb) for lb, _ in missing))
        body.append("加入后点下方「✅ 我已加入，验证」，系统会自动解除暂停并恢复原有权限。")
        if reason == "membership+safecode":
            body += ["", "ℹ️ 另外：你还未设置<b>安全码</b>，加入后还需完成设置才能使用。"]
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

    if res.get("state") == "active":
        if res.get("prev_state") and res.get("prev_state") != "active":
            _notify_recovered(bot, cid, platform, res)
        return True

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
    checked = recovered = paused = 0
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
        if res.get("state") == "active":
            if res.get("prev_state") not in (None, "", "active"):
                recovered += 1
                if bot is not None:
                    _notify_recovered(bot, cid, "tg", res)
        else:
            paused += 1
            if res.get("prev_state") == "active":
                # 由正常变为受限（例如退群）：主动提示一次
                if bot is not None:
                    try:
                        _send_card(bot, cid, "tg", res)
                    except Exception as e:
                        logger.warning(f"[门禁] 巡检提示发送失败 cid={cid}: {e}")
        time.sleep(0.05)
    if checked:
        logger.info(f"[门禁] 巡检 {checked} 个已绑定账号：恢复 {recovered}，仍受限 {paused}")
    return {"checked": checked, "recovered": recovered, "paused": paused}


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
        backfill_all()
        start_sweeper(bot)
    except Exception as e:
        logger.warning(f"[门禁] 启动初始化失败: {e}")
