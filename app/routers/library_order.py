"""媒体库顺序：会员在个人中心自助调整 + 管理端在用户管理里批量调整。

- 会员：GET/POST /api/me/libraries（只作用于会话当前选中的 Emby 实例与本人账号）
- 管理端：
    GET  /api/manage/libraries/all?which=1|2        某台 Emby 的媒体库列表
    GET  /api/manage/users/libraries?user_id=&which= 单个用户当前的顺序/显隐
    POST /api/manage/users/libraries/batch           批量套用到选中用户
"""

import logging

from fastapi import APIRouter, Request

from app.core import emby_multi as em
from app.services import library_order as _lo

logger = logging.getLogger("uvicorn")
router = APIRouter()

_LABELS = {1: "常规", 2: "追新"}


def _admin(request) -> bool:
    return bool(request.session.get("user"))


def _norm_which(v) -> int:
    try:
        return 2 if int(v or 1) == 2 else 1
    except Exception:
        return 1


def _resolve_emby_uid(user_id, which):
    """面板用户 id → 该台 Emby 上的真实用户 id；该用户不在这一台时返回空串。"""
    which = _norm_which(which)
    uid = str(user_id or "").strip()
    if not uid:
        return ""
    try:
        from app.routers import users as _u
        for w, mu in _u._member_ids(uid):
            if int(w) == which and str(mu or "").strip():
                return str(mu)
        return ""
    except Exception:
        # 解析失败时按单台旧行为兜底：常规台直接用面板主键
        return uid if which == 1 else ""


# ==========================================
# 会员端：个人中心 → 媒体库排序
# ==========================================
@router.get("/api/me/libraries")
def api_me_libraries(request: Request):
    if not (request.session.get("req_user") or request.session.get("user")):
        return {"status": "error", "message": "未登录"}
    try:
        from app.core import member_scope as _ms
        src = _ms.active(request)
    except Exception as e:
        return {"status": "error", "message": f"读取账号来源失败: {e}"}
    w = _norm_which(src.get("which"))
    uid = str(src.get("uid") or "").strip()
    if not uid:
        return {"status": "error", "message": "未找到你的 Emby 账号"}
    st = _lo.user_state(w, uid, admin=False)
    if not st.get("ok"):
        return {"status": "error", "message": st.get("err") or "媒体库读取失败"}
    return {"status": "success", "data": {
        "which": w,
        "label": src.get("label") or _LABELS.get(w, "常规"),
        "source": {"which": w, "label": src.get("label") or _LABELS.get(w, "常规")},
        "sources": [{"which": int(x.get("which") or 1), "label": x.get("label") or _LABELS.get(int(x.get("which") or 1), "")}
                    for x in (src.get("instances") or [])],
        "libs": st.get("libs") or [],
        "total": st.get("total") or 0,
        "shown": st.get("shown") or 0,
        "custom": bool(st.get("custom")),
        "stale": bool(st.get("stale")),
    }}


@router.post("/api/me/libraries")
async def api_me_libraries_save(request: Request):
    if not (request.session.get("req_user") or request.session.get("user")):
        return {"status": "error", "message": "未登录"}
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body if isinstance(body, dict) else {}
    try:
        from app.core import member_scope as _ms
        src = _ms.active(request)
    except Exception as e:
        return {"status": "error", "message": f"读取账号来源失败: {e}"}
    w = _norm_which(src.get("which"))
    uid = str(src.get("uid") or "").strip()
    if not uid:
        return {"status": "error", "message": "未找到你的 Emby 账号"}
    order = body.get("order")
    hidden = body.get("hidden")
    if order is not None and not isinstance(order, list):
        return {"status": "error", "message": "顺序格式不正确"}
    if hidden is not None and not isinstance(hidden, list):
        return {"status": "error", "message": "显示/隐藏格式不正确"}
    if order is None and hidden is None:
        return {"status": "error", "message": "没有要保存的修改"}
    res = _lo.save_order(w, uid, order_ids=order, hidden_ids=hidden, admin=False)
    if not res.get("ok"):
        return {"status": "error", "message": res.get("err") or "保存失败"}
    return {"status": "success", "message": "已保存",
            "data": {"which": w, "ordered": res.get("ordered") or [],
                     "hidden": res.get("hidden") or []}}


# ==========================================
# 管理端：用户管理页 → 媒体库排序
# ==========================================
@router.get("/api/manage/libraries/all")
def api_manage_libraries_all(request: Request, which: int = 1):
    if not _admin(request):
        return {"status": "error", "message": "无权访问"}
    w = _norm_which(which)
    if w == 2 and not em.emby2_configured():
        return {"status": "error", "message": "追新 Emby 未配置"}
    libs, err = _lo.list_libraries(w)
    if err:
        return {"status": "error", "message": err}
    return {"status": "success", "which": w, "data": libs}


@router.get("/api/manage/users/libraries")
def api_manage_user_libraries(request: Request, user_id: str = "", which: int = 1):
    if not _admin(request):
        return {"status": "error", "message": "无权访问"}
    w = _norm_which(which)
    if w == 2 and not em.emby2_configured():
        return {"status": "error", "message": "追新 Emby 未配置"}
    mu = _resolve_emby_uid(user_id, w)
    if not mu:
        return {"status": "error", "message": "该用户在这一台 Emby 上没有账号"}
    st = _lo.user_state(w, mu, admin=True)
    if not st.get("ok"):
        return {"status": "error", "message": st.get("err") or "媒体库读取失败"}
    return {"status": "success", "data": {
        "which": w, "user_id": str(user_id or ""), "libs": st.get("libs") or [],
        "total": st.get("total") or 0, "shown": st.get("shown") or 0,
        "custom": bool(st.get("custom")), "stale": bool(st.get("stale")),
    }}


@router.post("/api/manage/users/libraries/batch")
async def api_manage_users_libraries_batch(request: Request):
    if not _admin(request):
        return {"status": "error", "message": "无权访问"}
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body if isinstance(body, dict) else {}
    w = _norm_which(body.get("which"))
    if w == 2 and not em.emby2_configured():
        return {"status": "error", "message": "追新 Emby 未配置"}
    user_ids = body.get("user_ids") or []
    if not isinstance(user_ids, list) or not user_ids:
        return {"status": "error", "message": "请先选择用户"}
    order = body.get("order")
    sync_hidden = bool(body.get("sync_hidden"))
    hidden = body.get("hidden") if sync_hidden else None
    if order is not None and not isinstance(order, list):
        return {"status": "error", "message": "顺序格式不正确"}
    if hidden is not None and not isinstance(hidden, list):
        return {"status": "error", "message": "显示/隐藏格式不正确"}
    if order is None and hidden is None:
        return {"status": "error", "message": "没有要套用的修改"}

    targets, skipped = [], []
    for uid in user_ids:
        mu = _resolve_emby_uid(uid, w)
        if mu:
            targets.append((str(uid), mu))
        else:
            skipped.append(str(uid))
    if not targets:
        return {"status": "error", "message": f"选中的用户在该台 Emby（{_LABELS.get(w)}）上都没有账号"}
    res = _lo.apply_bulk(w, targets, order_ids=order, hidden_ids=hidden)
    ok_n = int(res.get("ok") or 0)
    fail_n = int(res.get("failed") or 0) + len(skipped)
    msg = f"已更新 {ok_n} 个用户的媒体库顺序"
    if fail_n:
        msg += f"，{fail_n} 个未生效（不在该台或无响应）"
    payload = {"status": "success" if ok_n else "error", "message": msg, "ok": ok_n,
               "failed": fail_n, "errors": (res.get("errors") or [])[:10]}
    return payload
