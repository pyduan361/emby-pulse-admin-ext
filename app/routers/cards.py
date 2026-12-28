"""卡密管理（后台）+ 用户自助兑换（门户 / TG）。

后台：
    GET  /cards                 卡密页面
    GET  /api/cards             列表（status / batch / kw）
    GET  /api/cards/stats       概览
    POST /api/cards/gen         批量生成
    POST /api/cards/void        作废（单张或整批）
    GET  /api/cards/export      导出 CSV

用户：
    POST /api/user/card/redeem  兑换
    GET  /api/user/card/logs    我的兑换记录
"""
from __future__ import annotations

import csv
import io
import logging
import os

from fastapi import APIRouter, Request
from fastapi.responses import Response, StreamingResponse
from typing import List, Optional

from pydantic import BaseModel

from app.core.config import cfg, templates
from app.core.database import query_db
from app.services import cards_service as svc
from app.routers.views import get_common_vars

router = APIRouter()
logger = logging.getLogger("uvicorn")
APP_VERSION = os.environ.get("APP_VERSION", "1.2.0.Dev")


def _admin(request: Request):
    user = request.session.get("user")
    if not user:
        return None
    if not user.get("is_admin"):
        return None
    return user


class GenModel(BaseModel):
    kind: str = "renew"
    count: int = 10
    days: int = 30
    quota: int = 0
    note: str = ""
    prefix: str = ""


class VoidModel(BaseModel):
    codes: Optional[List[str]] = None
    batch: str = ""


class RedeemIn(BaseModel):
    code: str


@router.get("/cards")
async def cards_page(request: Request):
    user = _admin(request)
    if not user:
        return templates.TemplateResponse("login.html", {"request": request})
    return templates.TemplateResponse("cards.html", get_common_vars(request, "cards", {
        "default_days": cfg.get("card_default_days", 30),
        "default_prefix": cfg.get("card_prefix", "ML"),
    }))


@router.get("/api/cards")
def api_cards(request: Request, status: str = "all", batch: str = "", kw: str = "", limit: int = 500,
              page: int = 0, page_size: int = 20):
    if not _admin(request):
        return {"status": "error", "message": "未登录"}
    rows = svc.list_cards(status, batch, kw, limit)
    total = len(rows)
    if page and page > 0:
        ps = max(1, min(200, int(page_size or 20)))
        start = (int(page) - 1) * ps
        data = rows[start:start + ps]
    else:
        ps = total or 1
        page = 1
        data = rows
    return {"status": "success", "data": data,
            "pagination": {"page": int(page), "limit": int(ps), "total": total,
                           "total_pages": (total + ps - 1) // ps if total else 0}}


@router.get("/api/cards/stats")
def api_card_stats(request: Request):
    if not _admin(request):
        return {"status": "error", "message": "未登录"}
    return {"status": "success", "data": svc.card_stats()}


@router.post("/api/cards/gen")
async def api_gen_cards(data: GenModel, request: Request):
    if not _admin(request):
        return {"status": "error", "message": "未登录"}
    try:
        res = svc.gen_cards(
            kind=data.kind, count=data.count, days=data.days, quota=data.quota,
            note=data.note, prefix=data.prefix or cfg.get("card_prefix", "ML"),
            created_by=(request.session.get("user") or {}).get("name") or "admin",
        )
        return {"status": "success", "data": res,
                "message": f"已生成 {res['count']} 张{svc.KIND_LABEL.get(res['kind'], '')}卡"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.post("/api/cards/void")
async def api_void_cards(data: VoidModel, request: Request):
    if not _admin(request):
        return {"status": "error", "message": "未登录"}
    try:
        n = svc.void_cards(codes=data.codes or [], batch=data.batch or "")
        return {"status": "success", "message": f"已作废 {n} 张未使用的卡"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.get("/api/cards/export")
def api_export_cards(request: Request, status: str = "all", batch: str = "", kw: str = ""):
    if not _admin(request):
        return Response("未登录", status_code=401)
    rows = svc.list_cards(status, batch, kw, 2000)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["卡密", "类型", "天数", "额度", "批次", "状态", "创建时间", "使用时间", "使用者", "备注"])
    for r in rows:
        w.writerow([r.get("code"), r.get("kind_label"), r.get("days"), r.get("quota"),
                    r.get("batch"), r.get("status_label"), r.get("created_at"),
                    r.get("used_at") or "", r.get("used_by_name") or "", r.get("note") or ""])
    # BOM 让 Excel 直接认中文
    content = "\ufeff" + buf.getvalue()
    fn = f"cards-{batch or 'all'}.csv"
    return StreamingResponse(iter([content.encode("utf-8-sig")]), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{fn}"'})


# ---------------- 用户侧 ----------------

@router.post("/api/user/card/redeem")
def api_user_redeem(data: RedeemIn, request: Request):
    user = request.session.get("req_user")
    if not user:
        return {"status": "error", "message": "请先登录用户中心"}
    try:
        from app.core import personal as _personal
        _uid, _canon, _which = _personal.resolve_request(request, user, q=query_db)
        # 到期 / 额度 / 卡密记录按账号共享（canonical）
        res = svc.redeem(data.code, _canon or _uid or user.get("Id"), user.get("Name"))
        if not res.get("ok"):
            return {"status": "error", "message": res.get("message")}
        try:
            from app.core.database import add_sys_notification
            add_sys_notification("card", f"卡密兑换：{res.get('kind')}",
                                 f"用户 {user.get('Name')} 使用了卡密 {res.get('code')}", "/cards")
        except Exception:
            pass
        return {"status": "success", "message": res.get("message"),
                "data": {k: v for k, v in res.items() if k not in ("ok", "message")}}
    except Exception as e:
        logger.error(f"[卡密] 兑换异常: {e}")
        return {"status": "error", "message": str(e)}


@router.get("/api/user/card/logs")
def api_my_cards(request: Request):
    user = request.session.get("req_user")
    if not user:
        return {"status": "error", "message": "未登录"}
    from app.core import personal as _personal
    uid, _canon, _which = _personal.resolve_request(request, user, q=query_db)
    # 兼容历史上记在任一台原始 Id 的记录与新的 canonical 记录
    _ids = list(dict.fromkeys([x for x in (uid, _canon, user.get("Id")) if x]))
    _marks = ",".join("?" for _ in _ids)
    rows = query_db(
        "SELECT code, kind, days, quota, used_at FROM redeem_cards "
        "WHERE used_by IN (%s) ORDER BY used_at DESC LIMIT 30" % _marks, tuple(_ids)) or []
    out = []
    for r in rows:
        d = dict(r)
        d["kind_label"] = svc.KIND_LABEL.get(d.get("kind"), d.get("kind"))
        # 卡密只显示后 4 位，别人的截图漏了就漏不了整张
        c = str(d.get("code") or "")
        d["code"] = ("•" * max(0, len(c) - 4)) + c[-4:]
        out.append(d)
    return {"status": "success", "data": out}
