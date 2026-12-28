"""会员工单接口：面板提交 / 我的工单 / 管理员处理。"""
import logging

from fastapi import APIRouter, Request

from app.services import tickets as tk

logger = logging.getLogger("uvicorn")
router = APIRouter()


def _member_identity(request: Request):
    """当前登录会员（管理员也走 req_user / user 兜底），返回 (uid, name) 或 (None, None)。"""
    ru = request.session.get("req_user") or {}
    if not ru:
        u = request.session.get("user") or {}
        if u:
            ru = {"Id": u.get("id") or u.get("Id") or "", "Name": u.get("name") or ""}
    if not ru:
        return None, None
    return str(ru.get("Id") or "").strip() or "0", str(ru.get("Name") or "").strip()


def _is_admin(request: Request) -> bool:
    u = request.session.get("user")
    if not u:
        return False
    return bool(u.get("is_admin", True))


def _out(t: dict) -> dict:
    return {
        "id": t.get("id"),
        "user_id": t.get("user_id") or "",
        "username": t.get("username") or "",
        "source": t.get("source") or "panel",
        "source_label": "Bot 用户端" if t.get("source") == "bot" else "网页面板",
        "category": t.get("category") or "其他",
        "content": t.get("content") or "",
        "status": int(t.get("status") or 0),
        "status_label": tk.STATUS_MAP.get(int(t.get("status") or 0), "待处理"),
        "admin_reply": t.get("admin_reply") or "",
        "created_at": t.get("created_at") or "",
        "updated_at": t.get("updated_at") or "",
    }


@router.post("/api/tickets/submit")
async def submit_ticket(request: Request):
    uid, uname = _member_identity(request)
    if uid is None:
        return {"status": "error", "message": "请先登录后再提交工单"}
    try:
        data = await request.json()
    except Exception:
        data = {}
    content = str((data or {}).get("content") or "").strip()
    category = str((data or {}).get("category") or "其他").strip()
    if not content:
        return {"status": "error", "message": "请填写问题描述"}
    if len(content) > tk.MAX_CONTENT:
        return {"status": "error", "message": f"问题描述最多 {tk.MAX_CONTENT} 字"}
    try:
        t = tk.create_ticket(uid, uname, content, category, source="panel")
    except Exception as e:
        logger.warning(f"[工单] 面板提交失败 user={uid}: {e}")
        return {"status": "error", "message": f"工单提交失败：{e}"}
    try:
        res = tk.notify_ticket_admins(t)
        logger.info(f"[工单] 面板工单 #{t.get('id')} 已创建，管理员推送 sent={res.get('sent')} failed={res.get('failed')}")
    except Exception as e:
        logger.warning(f"[工单] 管理员推送异常 #{t.get('id')}: {e}")
    return {"status": "success", "message": f"工单已提交（#{t.get('id')}），管理员会尽快处理", "ticket": _out(t)}


def _page_rows(rows, page, limit):
    total = len(rows)
    if page and page > 0:
        ps = max(1, min(100, int(limit or 10)))
        start = (int(page) - 1) * ps
        data = rows[start:start + ps]
    else:
        ps = total or 1
        page = 1
        data = rows
    meta = {"page": int(page), "limit": int(ps), "total": total,
            "total_pages": (total + ps - 1) // ps if total else 0}
    return data, meta


@router.get("/api/tickets/my")
def my_tickets(request: Request, page: int = 0, limit: int = 0):
    uid, uname = _member_identity(request)
    if uid is None:
        return {"status": "error", "message": "请先登录"}
    rows = tk.list_user_tickets(uid, uname)
    data, meta = _page_rows([_out(r) for r in rows], page, limit)
    return {"status": "success", "data": data, "pagination": meta}


@router.get("/api/manage/tickets")
def manage_tickets(request: Request, status: str = "", page: int = 0, limit: int = 0):
    if not _is_admin(request):
        return {"status": "error", "message": "无权限"}
    rows = tk.list_all_tickets(status=status or None)
    all_data = [_out(r) for r in rows]
    counts = {0: 0, 1: 0, 2: 0, 3: 0}
    for r in rows:
        counts[int(r.get("status") or 0)] = counts.get(int(r.get("status") or 0), 0) + 1
    data, meta = _page_rows(all_data, page, limit)
    return {"status": "success", "data": data,
            "counts": {str(k): v for k, v in counts.items()},
            "pagination": meta}


@router.post("/api/manage/tickets/action")
async def manage_ticket_action(request: Request):
    if not _is_admin(request):
        return {"status": "error", "message": "无权限"}
    try:
        data = await request.json()
    except Exception:
        data = {}
    try:
        tid = int((data or {}).get("id") or 0)
    except Exception:
        tid = 0
    action = str((data or {}).get("action") or "").strip()
    if tid <= 0 or action not in ("process", "done", "reject", "delete"):
        return {"status": "error", "message": "参数不正确"}
    reply = (data or {}).get("reply")
    if tk.update_ticket(tid, action, reply=reply):
        msg = {"process": "已标记处理中", "done": "已标记解决", "reject": "已忽略", "delete": "已删除"}[action]
        return {"status": "success", "message": msg}
    return {"status": "error", "message": "操作失败"}
