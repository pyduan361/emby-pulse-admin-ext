"""管理员在 Bot 里查看/处理用户工单。

入口：
- 新工单推送到管理员私聊，带「🛠 在 Bot 处理」按钮（callback: tkt_view:<id>）
- 管理员命令 /tickets 列出最近工单
处理能力：查看详情、标记处理中、回复并解决（回复会私聊通知提交人）、忽略、删除。
"""
import html
import logging

from app.core.config import cfg
from app.services import tickets as tk

logger = logging.getLogger("uvicorn")


def _ops_token() -> str:
    """管理员工单通知/操作走运营 bot（channel_bot_token），不占用会员 bot。"""
    return str(cfg.get("channel_bot_token") or "").strip() or str(cfg.get("tg_bot_token") or "").strip()

_STATUS = {0: "🟡 待处理", 1: "🔵 处理中", 2: "🟢 已解决", 3: "⚪ 已忽略"}


def _e(v) -> str:
    return html.escape(str(v if v is not None else ""))


def _btn(text, data):
    return {"text": text, "callback_data": data}


def _short(text, n=28):
    s = " ".join(str(text or "").split())
    return s if len(s) <= n else s[:n] + "…"


def _ticket_text(t: dict) -> str:
    st = int(t.get("status") or 0)
    src = "🤖 Bot 用户端" if t.get("source") == "bot" else "🖥 网页面板"
    lines = [
        f"🎫 <b>工单 #TK{t.get('id')}</b> · {_STATUS.get(st, str(st))}",
        "",
        f"📍 来源：{src}",
        f"👤 用户：<b>{_e(t.get('username') or '未绑定用户')}</b>"
        + (f"（UID <code>{_e(t.get('user_id'))}</code>）" if t.get("user_id") else ""),
        f"🏷 分类：{_e(t.get('category') or '其他')}",
        f"🕐 提交：{_e(t.get('created_at') or '')}",
        f"🔄 更新：{_e(t.get('updated_at') or '')}",
        "",
        f"📝 <b>问题描述</b>\n{_e(t.get('content') or '')}",
    ]
    if t.get("admin_reply"):
        lines += ["", f"💬 <b>管理员回复</b>\n{_e(t.get('admin_reply'))}"]
    return "\n".join(lines)


def _ticket_kb(tid: int, st: int):
    rows = []
    if st == 0:
        rows.append([_btn("🔵 标记处理中", f"tkt_act:p:{tid}"),
                     _btn("🟢 回复并解决", f"tkt_reply:{tid}")])
        rows.append([_btn("⚪ 忽略", f"tkt_act:r:{tid}"),
                     _btn("🗑 删除", f"tkt_act:x:{tid}")])
    elif st == 1:
        rows.append([_btn("🟢 回复并解决", f"tkt_reply:{tid}"),
                     _btn("⚪ 忽略", f"tkt_act:r:{tid}")])
        rows.append([_btn("🗑 删除", f"tkt_act:x:{tid}")])
    elif st == 2:
        rows.append([_btn("🗑 删除", f"tkt_act:x:{tid}")])
    else:
        rows.append([_btn("🔵 重新处理", f"tkt_act:p:{tid}"),
                     _btn("🗑 删除", f"tkt_act:x:{tid}")])
    rows.append([_btn("📋 返回工单列表", "tkt_list:0"), _btn("🏠 关闭", "tkt_close")])
    return {"inline_keyboard": rows}


def _list_text_kb(status=None):
    rows = tk.list_all_tickets(status=status, limit=30)
    all_rows = tk.list_all_tickets(status=None, limit=500)
    cnt = {0: 0, 1: 0, 2: 0, 3: 0}
    for r in all_rows or []:
        s = int(r.get("status") or 0)
        cnt[s] = cnt.get(s, 0) + 1
    shown = rows or []
    title = "全部" if status is None else _STATUS.get(int(status), str(status))
    lines = [
        "📮 <b>用户工单</b>",
        f"待处理 {cnt[0]} · 处理中 {cnt[1]} · 已解决 {cnt[2]} · 已忽略 {cnt[3]}",
        f"当前筛选：<b>{title}</b>（{len(shown)} 条）",
        "",
    ]
    if not shown:
        lines.append("暂无工单。")
    kb = []
    for t in shown[:12]:
        st = int(t.get("status") or 0)
        who = t.get("username") or "未绑定用户"
        label = f"#{t.get('id')} {_STATUS.get(st, st)} · {who}：{_short(t.get('content'), 20)}"
        kb.append([_btn(label, f"tkt_view:{int(t.get('id') or 0)}")])
    kb.append([_btn(f"🟡 待处理 {cnt[0]}", "tkt_list:0"),
               _btn(f"🔵 处理中 {cnt[1]}", "tkt_list:1")])
    kb.append([_btn(f"🟢 已解决 {cnt[2]}", "tkt_list:2"),
               _btn("📋 全部", "tkt_list:all")])
    kb.append([_btn("🏠 关闭", "tkt_close")])
    return "\n".join(lines), {"inline_keyboard": kb}


def cmd_tickets(bot, cid, args, platform="tg"):
    """管理命令 /tickets [0|1|2|3|all]：列出用户工单。"""
    st = None
    if args:
        a = str(args[0]).strip().lower()
        if a in ("0", "1", "2", "3"):
            st = int(a)
    text, kb = _list_text_kb(st)
    _send(bot, cid, platform, text, kb)


def _send(bot, cid, platform, text, kb):
    """用运营 bot 发回管理员会话（与工单推送同一个 bot，保证按钮/回复落在同一对话）。"""
    tok = str(cfg.get("channel_bot_token") or "").strip()
    if not tok:
        logger.warning("[工单] 未配置 channel_bot_token，管理员工单交互消息未发送（不会发到用户 bot）")
        return
    try:
        notifier = getattr(bot, "notifier", bot)
        fn = getattr(notifier, "_tg_send_text", None)
        if fn and fn(str(cid), text, "HTML", kb, tok):
            return
    except Exception as e:
        logger.warning(f"[工单] 运营 bot 发送失败 cid={cid}: {e}")
    logger.warning(f"[工单] 运营 bot 发送未成功 cid={cid}（管理员需先给 @mlhrkuBot 发 /start）")


def _show_view(bot, cid, tid, platform="tg"):
    t = tk.get_ticket(tid)
    if not t:
        _send(bot, cid, platform, f"❌ 工单 #TK{tid} 不存在（可能已删除）。",
              {"inline_keyboard": [[_btn("📋 工单列表", "tkt_list:0")]]})
        return
    st = int(t.get("status") or 0)
    _send(bot, cid, platform, _ticket_text(t), _ticket_kb(tid, st))


def handle_callback(cq, bot) -> bool:
    """处理 tkt_* 回调；返回 True 表示已消费。"""
    data = str(cq.get("data") or "")
    if not data.startswith("tkt_"):
        return False
    msg = cq.get("message") or {}
    cid = str((msg.get("chat") or {}).get("id") or "")
    from app.services import bot_user as _bu
    if not cid:
        return True
    if not _bu._can_manage(cid):
        _bu._answer_cb_query_async(cq.get("id"), "⛔ 仅管理员可处理工单", token=_ops_token())
        return True
    _bu._answer_cb_query_async(cq.get("id"), token=_ops_token())
    parts = data.split(":")
    op = parts[0][4:]
    try:
        if op == "list":
            a = parts[1] if len(parts) > 1 else "0"
            st = None if a == "all" else int(a)
            text, kb = _list_text_kb(st)
            _send(bot, cid, "tg", text, kb)
        elif op == "view":
            _show_view(bot, cid, int(parts[1]), "tg")
        elif op == "act":
            act = parts[1]
            tid = int(parts[2])
            t = tk.get_ticket(tid)
            if not t:
                _send(bot, cid, "tg", f"❌ 工单 #TK{tid} 不存在。",
                      {"inline_keyboard": [[_btn("📋 工单列表", "tkt_list:0")]]})
                return True
            if act == "x":
                ok = tk.update_ticket(tid, "delete")
                if ok:
                    _send(bot, cid, "tg", f"🗑 工单 #TK{tid} 已删除。",
                          {"inline_keyboard": [[_btn("📋 工单列表", "tkt_list:0")]]})
                else:
                    _send(bot, cid, "tg", f"❌ 删除工单 #TK{tid} 失败。")
            else:
                amap = {"p": "process", "r": "reject", "d": "done"}
                ok = tk.update_ticket(tid, amap.get(act, "process"))
                if ok:
                    _show_view(bot, cid, tid, "tg")
                else:
                    _send(bot, cid, "tg", f"❌ 更新工单 #TK{tid} 失败。")
        elif op == "reply":
            tid = int(parts[1])
            t = tk.get_ticket(tid)
            if not t:
                _send(bot, cid, "tg", f"❌ 工单 #TK{tid} 不存在。")
                return True
            _bu._pending_set(cid, "a_ticket_reply", tid=tid)
            kb = {"inline_keyboard": [[_btn("❌ 取消", f"tkt_view:{tid}")]]}
            _send(bot, cid, "tg",
                  f"✍️ <b>回复并解决工单 #TK{tid}</b>\n\n"
                  f"请直接发送回复内容（会标记为已解决并私聊通知用户）：\n"
                  f"<i>用户问题：{_e(_short(t.get('content'), 80))}</i>", kb)
        elif op == "close":
            try:
                _bu._consume_msg(cid, msg.get("message_id"))
            except Exception:
                pass
    except Exception as e:
        logger.warning(f"[工单] Bot 回调处理失败 data={data}: {e}")
        _send(bot, cid, "tg", f"❌ 操作失败：{_e(e)}")
    return True


def reply_flow(bot, cid, platform, text, extra=None):
    """管理员输入回复内容后：标记已解决、写入回复并私聊通知提交人。"""
    extra = extra or {}
    tid = int(extra.get("tid") or 0)
    raw = " ".join(str(text or "").split()).strip()
    if len(raw) < 2:
        from app.services import bot_user as _bu
        _bu._pending_set(cid, "a_ticket_reply", tid=tid)
        _send(bot, cid, platform,
              "回复内容太短了，请重新输入（至少 2 个字）；点取消可返回工单。",
              {"inline_keyboard": [[_btn("❌ 取消", f"tkt_view:{tid}")]]})
        return
    t = tk.get_ticket(tid)
    if not t:
        _send(bot, cid, platform, f"❌ 工单 #TK{tid} 不存在。")
        return
    reply = raw[:500]
    ok = tk.update_ticket(tid, "done", reply=reply)
    if not ok:
        _send(bot, cid, platform, f"❌ 更新工单 #TK{tid} 失败，请稍后再试。")
        return
    # 通知提交人（如果工单记了 TG chat_id）
    tg_uid = str(t.get("tg_chat_id") or "").strip()
    sent_user = False
    if tg_uid:
        try:
            bot.send_message(
                tg_uid,
                f"✅ <b>你的工单 #TK{tid} 已处理</b>\n\n"
                f"📝 问题：{_e(_short(t.get('content'), 80))}\n"
                f"💬 管理员回复：{_e(reply)}\n\n"
                "<i>可在网页版用户面板 → 菜单 → 其他 → 工单反馈 查看完整记录。</i>",
                platform="tg",
            )
            sent_user = True
        except Exception as e:
            logger.warning(f"[工单] 通知提交人失败 #{tid} cid={tg_uid}: {e}")
    t2 = tk.get_ticket(tid) or dict(t, status=2, admin_reply=reply)
    _send(bot, cid, platform,
          _ticket_text(t2) + ("\n\n📨 已私聊通知提交人。" if sent_user else "\n\n⚠️ 提交人未绑定 Bot 会话或通知失败，未私聊到。"),
          _ticket_kb(tid, 2))
