import sqlite3
import logging
from fastapi import APIRouter, Query, Request
from pydantic import BaseModel
from typing import Optional
from app.core.database import query_db, DB_PATH

logger = logging.getLogger("uvicorn")

router = APIRouter(prefix="/api/notifications", tags=["系统通知"])

class MarkReadReq(BaseModel):
    id: Optional[int] = None

def _is_admin(request) -> bool:
    """后台管理员会话（session.user.is_admin）。只有管理端可见全局运维通知。"""
    try:
        u = (request.session or {}).get("user") or {}
        if isinstance(u, dict):
            return bool(u.get("is_admin"))
        return bool(getattr(u, "get", lambda *a: None)("is_admin"))
    except Exception:
        return False


def _viewer_uid(request) -> str:
    """当前登录用户 ID：req_user（求片会员）优先，其次后台 session 的 user。

    站内铃铛也是个人数据：按当前选中的 Emby 来源取该台原始用户 Id，
    通用号常规/追新各自只看自己那条通知，不串台。
    """
    try:
        if request is None: return ""
        s = request.session or {}
        ru = s.get("req_user")
        if ru:
            try:
                from app.core import member_scope as ms
                a = ms.active(request) or {}
                if a.get("uid"):
                    return str(a.get("uid"))
            except Exception:
                pass
        u = ru or s.get("user") or {}
        if isinstance(u, dict):
            return str(u.get("Id") or u.get("id") or "")
        try: return str(u.get("Id") or "")
        except Exception: return str(getattr(u, "Id", "") or "")
    except Exception:
        return ""

def ensure_table_exists():
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        c = conn.cursor()
        c.execute('''CREATE TABLE IF NOT EXISTS sys_notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            type TEXT,
            title TEXT,
            message TEXT,
            is_read INTEGER DEFAULT 0,
            action_url TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )''')
        # 🔥 无损热更新：为旧表自动增加 is_cleared 隐藏标记列
        try:
            c.execute("ALTER TABLE sys_notifications ADD COLUMN is_cleared INTEGER DEFAULT 0")
        except:
            pass # 如果已经有了就会报错，忽略即可
        # 🔥 个人通知：user_id 为空串 = 推给所有人；否则只给该用户看
        try:
            c.execute("ALTER TABLE sys_notifications ADD COLUMN user_id TEXT DEFAULT ''")
        except:
            pass
        conn.commit()
        conn.close()
    except Exception as e:
        logger.error(f"[通知中心] 自动建表失败: {e}")

@router.get("")
@router.get("/")
async def get_notifications(request: Request, limit: int = 10, history: bool = False):
    ensure_table_exists()
    try:
        uid = _viewer_uid(request)
        is_admin = _is_admin(request)
        # 全局通知（user_id 为空：收到新求片 / 任务完成 / 卡密兑换 / 风控告警等）只属于管理端；
        # 普通会员只能看到「发给本人」的那一条（求片进度、积分调整等按原始 uid 写入）。
        if not is_admin and not uid:
            return {"success": True, "unread_count": 0, "items": []}
        if is_admin:
            if uid:
                vis = "(user_id IS NULL OR user_id = '' OR user_id = ?)"
                vargs = (uid,)
            else:
                vis = "(user_id IS NULL OR user_id = '')"
                vargs = ()
        else:
            vis = "user_id = ?"
            vargs = (uid,)

        # 未读数量只统计没被清空的、当前用户能看到的
        count_res = query_db("SELECT COUNT(*) as c FROM sys_notifications WHERE is_read = 0 AND is_cleared = 0 AND " + vis, vargs)
        unread_count = count_res[0]['c'] if count_res else 0

        # 🔥 核心逻辑：如果是拉取历史记录，就无视 is_cleared 标志全部拉出；否则只拉取未被清理的
        if history:
            rows = query_db("SELECT * FROM sys_notifications WHERE " + vis + " ORDER BY created_at DESC LIMIT ?", vargs + (limit,))
        else:
            rows = query_db("SELECT * FROM sys_notifications WHERE is_cleared = 0 AND " + vis + " ORDER BY created_at DESC LIMIT ?", vargs + (limit,))
        
        notifications = []
        if rows:
            for r in rows:
                notifications.append({
                    "id": r["id"],
                    "type": r["type"],
                    "title": r["title"],
                    "message": r["message"],
                    "is_read": r["is_read"],
                    "action_url": r["action_url"],
                    "created_at": r["created_at"]
                })
        return {"success": True, "unread_count": unread_count, "items": notifications}
    except Exception as e:
        print(f"❌ [通知中心] 发生异常: {e}")
        return {"success": False, "msg": str(e)}

@router.post("/read")
async def mark_as_read(req: MarkReadReq, request: Request):
    try:
        uid = _viewer_uid(request)
        is_admin = _is_admin(request)
        conn = sqlite3.connect(DB_PATH, timeout=15)
        cur = conn.cursor()
        if req.id:
            if is_admin:
                cur.execute("UPDATE sys_notifications SET is_read = 1 WHERE id = ?", (req.id,))
            elif uid:
                # 会员只能标自己的通知，不能顺手把管理端全局通知标成已读
                cur.execute("UPDATE sys_notifications SET is_read = 1 WHERE id = ? AND user_id = ?", (req.id, uid))
        else:
            if is_admin:
                if uid:
                    cur.execute("UPDATE sys_notifications SET is_read = 1 WHERE is_read = 0 AND is_cleared = 0 AND (user_id IS NULL OR user_id = '' OR user_id = ?)", (uid,))
                else:
                    cur.execute("UPDATE sys_notifications SET is_read = 1 WHERE is_read = 0 AND is_cleared = 0 AND (user_id IS NULL OR user_id = '')")
            elif uid:
                cur.execute("UPDATE sys_notifications SET is_read = 1 WHERE is_read = 0 AND is_cleared = 0 AND user_id = ?", (uid,))
        conn.commit()
        conn.close()
        return {"success": True}
    except Exception as e:
        return {"success": False, "msg": str(e)}

@router.delete("/clear")
async def clear_notifications(request: Request):
    try:
        uid = _viewer_uid(request)
        is_admin = _is_admin(request)
        conn = sqlite3.connect(DB_PATH, timeout=15)
        cur = conn.cursor()
        # 🔥 核心逻辑：不再是 DELETE FROM，而是软删除（同时标记为已读并隐藏）
        if is_admin:
            if uid:
                cur.execute("UPDATE sys_notifications SET is_cleared = 1, is_read = 1 WHERE is_cleared = 0 AND (user_id IS NULL OR user_id = '' OR user_id = ?)", (uid,))
            else:
                cur.execute("UPDATE sys_notifications SET is_cleared = 1, is_read = 1 WHERE is_cleared = 0 AND (user_id IS NULL OR user_id = '')")
        elif uid:
            # 会员清空只清自己的；管理端全局通知不受影响
            cur.execute("UPDATE sys_notifications SET is_cleared = 1, is_read = 1 WHERE is_cleared = 0 AND user_id = ?", (uid,))
        conn.commit()
        conn.close()
        return {"success": True}
    except Exception as e:
        return {"success": False, "msg": str(e)}

@router.get("/test_push")
async def test_push_notification(request: Request):
    ensure_table_exists()
    if not _is_admin(request):
        return {"success": False, "msg": "无权操作"}
    try:
        from app.core.database import add_sys_notification
        add_sys_notification(
            notify_type="system",
            title="✅ 测试通知成功接入",
            message="如果你看到了这条消息，说明从写入到读取的链路已经完全打通！",
            action_url="/"
        )
        return {"success": True, "msg": "测试通知已注入！"}
    except Exception as e:
        return {"success": False, "msg": f"注入失败: {str(e)}"}