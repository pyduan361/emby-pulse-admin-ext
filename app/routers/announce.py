"""公告中心：后台发布 → 门户展示 / TG 推送。

门户不需要登录也能看到公告（用于临时维护、活动、规则变更），
所以 /api/announce/active 走公开白名单。
"""
from __future__ import annotations

import datetime
import logging
import os

from fastapi import APIRouter, Request
from typing import Optional

from pydantic import BaseModel

from app.core.config import cfg, templates
from app.core.database import query_db
from app.services.bot_service import bot
from app.routers.views import get_common_vars

router = APIRouter()
logger = logging.getLogger("uvicorn")
APP_VERSION = os.environ.get("APP_VERSION", "1.2.0.Dev")

LEVELS = {"info": "通知", "success": "好消息", "warn": "提醒", "danger": "重要"}


def _admin(request: Request):
    user = request.session.get("user")
    return user if (user and user.get("is_admin")) else None


def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class SaveModel(BaseModel):
    id: Optional[int] = None
    title: str = ""
    content: str = ""
    level: str = "info"
    pinned: int = 0
    enabled: int = 1
    start_at: str = ""
    end_at: str = ""


class IdModel(BaseModel):
    id: int


def _active_rows(limit: int = 20) -> list:
    now = _now()
    rows = query_db(
        "SELECT id, title, content, level, pinned, start_at, end_at, created_at FROM announcements "
        "WHERE enabled = 1 "
        "AND (start_at IS NULL OR start_at = '' OR start_at <= ?) "
        "AND (end_at IS NULL OR end_at = '' OR end_at >= ?) "
        "ORDER BY pinned DESC, created_at DESC LIMIT ?",
        (now, now, max(1, min(int(limit or 20), 50)))) or []
    return [dict(r) for r in rows]


@router.get("/announce")
async def announce_page(request: Request):
    user = _admin(request)
    if not user:
        return templates.TemplateResponse("login.html", {"request": request})
    return templates.TemplateResponse("announce.html", get_common_vars(request, "announce"))


@router.get("/api/announce/active")
def api_active(limit: int = 0):
    try:
        n = limit or int(cfg.get("announce_portal_limit", 3) or 3)
    except Exception:
        n = 3
    return {"status": "success", "data": _active_rows(n), "levels": LEVELS}


@router.get("/api/announce/list")
def api_list(request: Request, page: int = 0, limit: int = 0):
    if not _admin(request):
        return {"status": "error", "message": "未登录"}
    rows = query_db("SELECT * FROM announcements ORDER BY pinned DESC, created_at DESC LIMIT 200") or []
    all_rows = [dict(r) for r in rows]
    total = len(all_rows)
    if page and page > 0:
        ps = max(1, min(100, int(limit or 10)))
        start = (int(page) - 1) * ps
        data = all_rows[start:start + ps]
    else:
        ps = total or 1
        page = 1
        data = all_rows
    return {"status": "success", "data": data,
            "pagination": {"page": int(page), "limit": int(ps), "total": total,
                           "total_pages": (total + ps - 1) // ps if total else 0}}


@router.post("/api/announce/save")
async def api_save(data: SaveModel, request: Request):
    user = _admin(request)
    if not user:
        return {"status": "error", "message": "未登录"}
    title = (data.title or "").strip()
    content = (data.content or "").strip()
    if not title:
        return {"status": "error", "message": "标题不能为空"}
    if not content:
        return {"status": "error", "message": "正文不能为空"}
    if len(title) > 80:
        return {"status": "error", "message": "标题最多 80 字"}
    if len(content) > 2000:
        return {"status": "error", "message": "正文最多 2000 字"}
    level = data.level if data.level in LEVELS else "info"
    for k in ("start_at", "end_at"):
        v = getattr(data, k) or ""
        if v and len(v) == 16:  # datetime-local 给的是 2026-12-10T21:00
            setattr(data, k, v.replace("T", " ") + ":00")

    if data.id:
        query_db(
            "UPDATE announcements SET title=?, content=?, level=?, pinned=?, enabled=?, "
            "start_at=?, end_at=? WHERE id=?",
            (title, content, level, 1 if data.pinned else 0, 1 if data.enabled else 0,
             data.start_at or "", data.end_at or "", int(data.id)))
        return {"status": "success", "message": "公告已更新"}

    query_db(
        "INSERT INTO announcements (title, content, level, pinned, enabled, start_at, end_at, created_at, created_by) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (title, content, level, 1 if data.pinned else 0, 1 if data.enabled else 0,
         data.start_at or "", data.end_at or "", _now(),
         user.get("name") or user.get("Name") or "admin"))
    return {"status": "success", "message": "公告已发布，门户立刻可见"}


@router.post("/api/announce/toggle")
async def api_toggle(data: IdModel, request: Request):
    if not _admin(request):
        return {"status": "error", "message": "未登录"}
    row = query_db("SELECT enabled FROM announcements WHERE id=?", (int(data.id),), one=True)
    if not row:
        return {"status": "error", "message": "公告不存在"}
    new = 0 if int(dict(row).get("enabled") or 0) else 1
    query_db("UPDATE announcements SET enabled=? WHERE id=?", (new, int(data.id)))
    return {"status": "success", "message": "已上线" if new else "已下线"}


@router.post("/api/announce/delete")
async def api_delete(data: IdModel, request: Request):
    if not _admin(request):
        return {"status": "error", "message": "未登录"}
    query_db("DELETE FROM announcements WHERE id=?", (int(data.id),))
    return {"status": "success", "message": "已删除"}


@router.post("/api/announce/push")
async def api_push(data: IdModel, request: Request):
    """把公告推到 TG 频道/群。发的是纯文字版，不带头像和按钮。"""
    if not _admin(request):
        return {"status": "error", "message": "未登录"}
    row = query_db("SELECT * FROM announcements WHERE id=?", (int(data.id),), one=True)
    if not row:
        return {"status": "error", "message": "公告不存在"}
    a = dict(row)
    icon = {"info": "📢", "success": "🎉", "warn": "⚠️", "danger": "🚨"}.get(a.get("level"), "📢")
    text = (f"{icon} <b>{_html(a.get('title'))}</b>\n\n{_html(a.get('content'))}\n\n"
            f"<i>— {cfg.get('brand_name') or '茉莉Emby'}</i>")

    # bot 是对外门面（EmbyPulseOrchestrator），频道解析在内部 notifier 上
    core = getattr(bot, "notifier", bot)
    targets = core.channel_targets("announce") or core.channel_targets("library_new")
    if not targets:
        return {"status": "error", "message": "没有可用的推送频道，先在机器人设置里配一个"}

    sent, errs = 0, []
    for t in targets:
        try:
            # 先走频道专用发送（支持 channel_bot_token 代发），失败再退回普通发送
            ok, err = (False, "no send_to_channel")
            if hasattr(core, "send_to_channel"):
                ok, err = core.send_to_channel(t["chat_id"], text, None, None)
            if not ok:
                bot.send_message(t["chat_id"], text, platform="tg")
                ok = True
            if ok:
                sent += 1
            else:
                errs.append(f"{t.get('name')}: {err}")
        except Exception as e:
            errs.append(f"{t.get('name')}: {e}")
    query_db("UPDATE announcements SET pushed_at=?, push_count=push_count+1 WHERE id=?",
             (_now(), int(data.id)))
    if not sent:
        return {"status": "error", "message": "推送失败：" + "；".join(errs)}
    return {"status": "success",
            "message": f"已推送到 {sent} 个频道" + (f"，{len(errs)} 个失败" if errs else "")}


def _html(s) -> str:
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
