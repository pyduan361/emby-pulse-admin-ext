"""会员收藏：按会话里的 Emby 用户 ID 读写本人收藏夹。

只使用 Emby 原生的 FavoriteItems 接口（收藏 / 取消收藏）和媒体库检索，
不创建播放列表，也不提供视频详情 / 播放跳转。
"""
import re
import logging
from urllib.parse import quote
from fastapi import APIRouter, Request
from app.core.media_adapter import media_api
from app.core import emby_multi as em

logger = logging.getLogger("uvicorn")
router = APIRouter()

_ITEM_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


def _session_uid(request: Request) -> str:
    """当前会话对应的 Emby 用户 ID：会员读 req_user，管理员兜底 user.id。"""
    try:
        s = request.session or {}
        r = s.get("req_user") or {}
        uid = str(r.get("Id") or r.get("id") or "")
        if uid:
            return uid
        u = s.get("user") or {}
        return str(u.get("Id") or u.get("id") or "")
    except Exception:
        return ""


def _source(request: Request):
    """当前会员选中的 Emby 来源：(which, 该台 Emby 用户 ID)。"""
    from app.core import member_scope as ms
    src = ms.active(request)
    return int(src.get("which") or 1), str(src.get("uid") or "")


def _api_for(which: int):
    try:
        return em.adapter_of(int(which or 1))
    except Exception:
        return media_api


def _poster_url(item_id: str, name: str, which: int = 1) -> str:
    u = "/api/proxy/smart_image?item_id=%s&type=Primary&name=%s" % (
        quote(str(item_id), safe=""), quote(str(name or ""), safe=""))
    if int(which or 1) == 2:
        u += "&which=2"
    return u


def _norm_item(it: dict, which: int = 1) -> dict:
    iid = str(it.get("Id") or "")
    name = str(it.get("Name") or "")
    ud = it.get("UserData") or {}
    year = it.get("ProductionYear")
    return {
        "id": iid,
        "name": name,
        "type": str(it.get("Type") or ""),
        "year": year if year else "",
        "poster": _poster_url(iid, name, which) if iid else "",
        "is_favorite": bool(ud.get("IsFavorite")),
    }


def _items_params(extra: dict) -> dict:
    params = {
        "Recursive": "true",
        "IncludeItemTypes": "Movie,Series",
        "Fields": "PrimaryImageAspectRatio,ProductionYear,CommunityRating,Genres",
    }
    params.update(extra or {})
    return params


def _uid_or_error(request: Request):
    if not _session_uid(request):
        return "", {"status": "error", "message": "未登录"}
    which, uid = _source(request)
    if not uid:
        return "", {"status": "error", "message": "未登录"}
    return uid, None


@router.get("/api/user/favorites")
def list_user_favorites(request: Request):
    """当前登录用户已收藏的电影 / 剧集。"""
    uid, err = _uid_or_error(request)
    if err:
        return err
    try:
        which, _uid2 = _source(request)
        res = _api_for(which).get(
            "/Users/%s/Items" % uid,
            params=_items_params({"IsFavorite": "true", "Limit": 200}),
            timeout=10,
        )
        if res.status_code != 200:
            return {"status": "error", "message": "收藏列表读取失败（上游 %s）" % res.status_code}
        data = res.json() or {}
        items = []
        for x in (data.get("Items") or []):
            if not isinstance(x, dict) or not x.get("Id"):
                continue
            row = _norm_item(x, which)
            # 已用 IsFavorite=true 过滤，即使上游没回 UserData 也按已收藏处理
            row["is_favorite"] = True
            items.append(row)
        return {"status": "success", "data": items, "total": len(items)}
    except Exception as e:
        logger.warning("[收藏] 读取失败: %s", e)
        return {"status": "error", "message": "收藏列表读取失败"}


@router.get("/api/user/favorites/search")
def search_user_favorites(request: Request, q: str = "", limit: str = "20"):
    """在 Emby 媒体库中搜索电影 / 剧集，并带上当前用户的收藏状态。"""
    uid, err = _uid_or_error(request)
    if err:
        return err
    kw = str(q or "").strip()
    if not kw:
        return {"status": "success", "data": [], "total": 0}
    try:
        lim = max(1, min(int(limit or 20), 30))
    except Exception:
        lim = 20
    try:
        which, _uid2 = _source(request)
        res = _api_for(which).get(
            "/Users/%s/Items" % uid,
            params=_items_params({"SearchTerm": kw, "Limit": lim}),
            timeout=10,
        )
        if res.status_code != 200:
            return {"status": "error", "message": "搜索失败（上游 %s）" % res.status_code}
        data = res.json() or {}
        items = [_norm_item(x, which) for x in (data.get("Items") or [])
                 if isinstance(x, dict) and x.get("Id")]
        return {"status": "success", "data": items, "total": len(items)}
    except Exception as e:
        logger.warning("[收藏] 搜索失败: %s", e)
        return {"status": "error", "message": "搜索失败，请稍后再试"}


@router.post("/api/user/favorites")
async def add_user_favorite(request: Request):
    """收藏一个电影 / 剧集（Emby FavoriteItems）。"""
    uid, err = _uid_or_error(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        body = {}
    item_id = str((body or {}).get("item_id") or "").strip()
    if not _ITEM_ID_RE.match(item_id):
        return {"status": "error", "message": "无效的内容 ID"}
    try:
        which, _uid2 = _source(request)
        res = _api_for(which).post("/Users/%s/FavoriteItems/%s" % (uid, item_id), timeout=8)
        if res.status_code not in (200, 204):
            return {"status": "error", "message": "收藏失败（上游 %s）" % res.status_code}
        return {"status": "success", "item_id": item_id, "is_favorite": True, "message": "已收藏"}
    except Exception as e:
        logger.warning("[收藏] 添加失败: %s", e)
        return {"status": "error", "message": "收藏失败，请稍后再试"}


@router.delete("/api/user/favorites/{item_id}")
def remove_user_favorite(item_id: str, request: Request):
    """取消收藏一个电影 / 剧集。"""
    uid, err = _uid_or_error(request)
    if err:
        return err
    iid = str(item_id or "").strip()
    if not _ITEM_ID_RE.match(iid):
        return {"status": "error", "message": "无效的内容 ID"}
    try:
        which, _uid2 = _source(request)
        res = _api_for(which).delete("/Users/%s/FavoriteItems/%s" % (uid, iid), timeout=8)
        if res.status_code not in (200, 204):
            return {"status": "error", "message": "取消收藏失败（上游 %s）" % res.status_code}
        return {"status": "success", "item_id": iid, "is_favorite": False, "message": "已取消收藏"}
    except Exception as e:
        logger.warning("[收藏] 取消失败: %s", e)
        return {"status": "error", "message": "取消收藏失败，请稍后再试"}
