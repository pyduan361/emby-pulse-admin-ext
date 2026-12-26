"""智能追剧订阅：用户订一部剧，新集入库时私聊通知他。

对标 Foam 的「智能追剧」，但去掉 MoviePilot 依赖：订阅关系只落在本地
watch_subs 表，命中时机是入库推送（webhook / 库扫描）那一刻，不额外轮询。

订阅者必须先在 TG 里绑定账号（tg_bindings），否则没有私聊地址。
"""
from __future__ import annotations

import datetime
import logging

from fastapi import APIRouter, Request
from pydantic import BaseModel

from app.core.config import cfg
from app.core.database import query_db, get_notify_prefs
from app.core.media_adapter import media_api

router = APIRouter()
logger = logging.getLogger("uvicorn")


def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _admin_id() -> str:
    try:
        from app.services.admin_ops import list_emby_users
        for u in list_emby_users():
            if (u.get("Policy") or {}).get("IsAdministrator"):
                return u.get("Id") or ""
    except Exception:
        pass
    return ""


def _chat_of(user_id: str) -> str:
    """按 Emby 原始/规范用户 ID 找 TG 绑定私聊地址。

    个人数据按来源 Emby 的原始 Id 存；TG 绑定挂在面板规范主键上，所以追新号
    的原始 Id 要先归一到主键再查，老数据再退回按 emby1_id/emby2_id 列直查。
    """
    uid = str(user_id or "").strip()
    if not uid:
        return ""
    row = query_db("SELECT chat_id FROM tg_bindings WHERE user_id = ?", (uid,), one=True)
    if row and dict(row).get("chat_id"):
        return str(dict(row).get("chat_id") or "")
    try:
        from app.core import personal as _pm
        canon = _pm.canonical_of(uid, q=query_db)
        if canon and canon != uid:
            row = query_db("SELECT chat_id FROM tg_bindings WHERE user_id = ?", (canon,), one=True)
            if row and dict(row).get("chat_id"):
                return str(dict(row).get("chat_id") or "")
    except Exception:
        pass
    try:
        row = query_db("SELECT chat_id FROM tg_bindings WHERE emby1_id = ? OR emby2_id = ? LIMIT 1",
                       (uid, uid), one=True)
        if row and dict(row).get("chat_id"):
            return str(dict(row).get("chat_id") or "")
    except Exception:
        pass
    return ""


def _data_uid(request, user=None):
    """当前来源那台 Emby 的个人数据键（通用号两台各一份）。"""
    ru = user
    if ru is None:
        try:
            ru = request.session.get("req_user") or {}
        except Exception:
            ru = {}
    try:
        from app.core import personal as _pm
        uid, _canon, _which = _pm.resolve_request(request, ru, q=query_db)
        if uid:
            return uid
    except Exception:
        pass
    return str((ru or {}).get("Id") or "")


class SubIn(BaseModel):
    series_id: str
    series_name: str = ""


class UnsubIn(BaseModel):
    series_id: str = ""


@router.get("/api/watch/search")
def api_watch_search(q: str = ""):
    """只搜剧集（Series），给订阅面板用。"""
    q = (q or "").strip()
    if len(q) < 1:
        return {"status": "success", "data": []}
    aid = _admin_id()
    if not aid:
        return {"status": "error", "message": "找不到 Emby 管理员账号"}
    try:
        res = media_api.get(f"/Users/{aid}/Items", params={
            "SearchTerm": q, "IncludeItemTypes": "Series", "Recursive": "true",
            "Fields": "ProductionYear,ImageTags,Overview", "Limit": 12,
        }, timeout=8).json()
    except Exception as e:
        return {"status": "error", "message": f"搜索失败：{e}"}
    out = []
    for it in (res.get("Items") or []):
        if it.get("Type") != "Series":
            continue
        out.append({
            "id": it.get("Id"),
            "name": it.get("Name"),
            "year": it.get("ProductionYear") or "",
            "poster": f"/api/library/image/{it.get('Id')}?type=Primary&width=300"
                      if (it.get("ImageTags") or {}).get("Primary") else "",
        })
    return {"status": "success", "data": out}


@router.get("/api/watch/list")
def api_watch_list(request: Request):
    user = request.session.get("req_user")
    if not user:
        return {"status": "error", "message": "未登录"}
    uid = _data_uid(request, user)
    rows = query_db(
        "SELECT series_id, series_name, created_at, last_notice FROM watch_subs "
        "WHERE user_id = ? ORDER BY created_at DESC", (uid,)) or []
    chat = _chat_of(uid)
    return {"status": "success",
            "data": [dict(r) for r in rows],
            "chat_bound": bool(chat),
            "enabled": bool(cfg.get("watch_sub_enable", True)),
            "quota": int(cfg.get("watch_sub_per_user", 30) or 30)}


@router.post("/api/watch/sub")
def api_watch_sub(data: SubIn, request: Request):
    user = request.session.get("req_user")
    if not user:
        return {"status": "error", "message": "请先登录用户中心"}
    if not cfg.get("watch_sub_enable", True):
        return {"status": "error", "message": "追剧订阅功能已关闭"}
    sid = (data.series_id or "").strip()
    if not sid:
        return {"status": "error", "message": "缺少剧集 ID"}
    uid = _data_uid(request, user)
    cap = int(cfg.get("watch_sub_per_user", 30) or 0)
    if cap > 0:
        row = query_db("SELECT COUNT(*) AS c FROM watch_subs WHERE user_id = ?", (uid,), one=True)
        if int(dict(row).get("c") or 0) >= cap:
            return {"status": "error", "message": f"最多订阅 {cap} 部，先取消几部再来"}
    name = (data.series_name or "").strip() or "未命名剧集"
    old = query_db("SELECT last_notice FROM watch_subs WHERE user_id = ? AND series_id = ?",
                   (uid, sid), one=True)
    last = (dict(old).get("last_notice") or "") if old else ""
    query_db(
        "INSERT OR REPLACE INTO watch_subs (user_id, chat_id, series_id, series_name, created_at, last_notice) "
        "VALUES (?,?,?,?,?,?)",
        (uid, _chat_of(uid), sid, name, _now(), last))
    if not _chat_of(uid):
        return {"status": "success",
                "message": "已订阅《%s》。还没绑定 TG，绑定后新集才会私聊提醒你" % name}
    return {"status": "success", "message": "已订阅《%s》，有新集第一时间告诉你" % name}


@router.post("/api/watch/unsub")
def api_watch_unsub(data: UnsubIn, request: Request):
    user = request.session.get("req_user")
    if not user:
        return {"status": "error", "message": "请先登录"}
    uid = _data_uid(request, user)
    if data.series_id:
        query_db("DELETE FROM watch_subs WHERE user_id = ? AND series_id = ?", (uid, data.series_id))
        return {"status": "success", "message": "已取消订阅"}
    query_db("DELETE FROM watch_subs WHERE user_id = ?", (uid,))
    return {"status": "success", "message": "已清空全部订阅"}


# ---------------- 入库命中 → 私聊订阅者 ----------------

def _fmt_size(n) -> str:
    try:
        n = float(n or 0)
    except Exception:
        n = 0
    if n <= 0:
        return ""
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.1f} GB"
    if n >= 1024 ** 2:
        return f"{n / 1024 ** 2:.0f} MB"
    return f"{n / 1024:.0f} KB"


def _ep_label(it) -> str:
    s = it.get("ParentIndexNumber")
    e = it.get("IndexNumber")
    if s is None or e is None:
        return it.get("Name") or ""
    return f"S{int(s):02d}E{int(e):02d}"


def notify_watchers(items, mode="new", bot=None) -> int:
    """把这一批入库条目命中到订阅者，逐个私聊。返回发出的条数。

    失败一律吞掉：追剧提醒属于锦上添花，不能因为它让入库推送整条挂掉。
    """
    if not cfg.get("watch_sub_enable", True):
        return 0
    if bot is None:
        try:
            from app.services.bot_service import bot as _b
            bot = _b
        except Exception:
            return 0

    items = [x for x in (items or []) if x and x.get("Id")]
    if not items:
        return 0

    # 按剧集分组：SeriesId → 本批新增的集
    groups = {}
    for it in items:
        if it.get("Type") == "Episode" and it.get("SeriesId"):
            groups.setdefault(str(it["SeriesId"]), []).append(it)

    if not groups:
        return 0

    sent = 0
    for sid, eps in groups.items():
        subs = query_db("SELECT user_id, chat_id, series_name, last_notice FROM watch_subs "
                        "WHERE series_id = ?", (sid,)) or []
        if not subs:
            continue
        eps.sort(key=lambda x: (x.get("ParentIndexNumber") or 0, x.get("IndexNumber") or 0))
        ids = "|".join(sorted(str(e.get("Id")) for e in eps))
        labels = "、".join(_ep_label(e) for e in eps if _ep_label(e))
        title = eps[0].get("SeriesName") or eps[0].get("Name") or sid
        first = eps[0]
        # 与群广播保持同一口径：本批所有集大小合计；条目缺 Size 时用 bot 的
        # 统一兜底取一次详情，避免 Webhook 路径多集缺字段时私聊里没有 📦 行。
        total_size = 0
        for e in eps:
            sz = e.get("Size")
            if not sz:
                try:
                    sz = bot._item_size(e)
                except Exception:
                    sz = 0
            try:
                total_size += int(float(sz or 0))
            except Exception:
                pass
        if not total_size:
            try:
                total_size = int(float(bot._item_size(first) or 0))
            except Exception:
                total_size = 0
        size = _fmt_size(total_size)
        if size:
            if len(eps) > 1:
                size = f"共 {size}"
        else:
            # 拿不到大小也要给占位，不能把 📦 这一行静默省掉
            size = "大小未提供"
        when = datetime.datetime.now().strftime("%m-%d %H:%M")
        public = (cfg.get("emby_public_url") or "").strip()

        for s in subs:
            d = dict(s)
            chat_id = (d.get("chat_id") or "").strip()
            if not chat_id:
                # 没绑定 TG 的用户跳过；下次他在网页绑定后自然能收到
                continue
            # 通知设置：追剧更新提醒（默认开）
            try:
                if not get_notify_prefs(d.get("user_id") or "").get("watch", True):
                    continue
            except Exception:
                pass
            if (d.get("last_notice") or "") == ids:
                continue  # 同一批已经通知过（webhook 与扫描撞车时兜底）
            lines = [
                "🍿 <b>你追的剧更新了</b>",
                "",
                f"🎬 <b>{_esc(title)}</b>",
                f"📺 {_esc(labels) if labels else '新一集'}",
            ]
            ep_title = first.get("Name") or ""
            if ep_title and ep_title != title and ep_title != labels:
                lines.append(f"📝 {_esc(ep_title)}")
            meta = " · ".join([x for x in (_fmt_res(first), size) if x])
            if meta:
                lines.append(f"📦 {meta}")
            lines += [f"⏱ {when}", "", "打开 Emby 就能看，追更愉快～"]
            text = "\n".join(lines)
            try:
                if not hasattr(bot, "send_private"):
                    continue
                if not bot.send_private(chat_id, text):
                    # 发失败不记账，下轮入库还会再试
                    continue
                query_db("UPDATE watch_subs SET last_notice = ? WHERE user_id = ? AND series_id = ?",
                         (ids, d.get("user_id"), sid))
                sent += 1
            except Exception as e:
                logger.warning(f"[追剧提醒] 发给 {chat_id} 失败: {e}")
    return sent


def _fmt_res(it) -> str:
    """从 Path 里粗暴摘出版本信息，够用就行。"""
    path = (it.get("Path") or "").lower()
    parts = []
    for tag, label in (("2160p", "2160p"), ("1080p", "1080p"), ("720p", "720p"),
                       ("remux", "REMUX"), ("bluray", "BluRay"), ("web-dl", "WEB-DL")):
        if tag in path:
            parts.append(label)
            break
    for tag, label in (("hevc", "HEVC"), ("av1", "AV1"), ("avc", "AVC")):
        if tag in path:
            parts.append(label)
            break
    return " ".join(parts)


def _esc(s) -> str:
    return str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
