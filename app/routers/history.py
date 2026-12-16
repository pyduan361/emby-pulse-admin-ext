from fastapi import APIRouter
from typing import Optional
from app.core.database import query_db
from app.core.config import cfg
# 🔥 引入核心适配器
from app.core.media_adapter import media_api
import math
import time
import threading

router = APIRouter()

_HIST_CACHE = {}
_HIST_LOCK = threading.Lock()

def _hist_cached(key, ttl, fn):
    now = time.time()
    with _HIST_LOCK:
        hit = _HIST_CACHE.get(key)
    if hit and now - hit[0] <= ttl:
        return hit[1]
    val = fn()
    with _HIST_LOCK:
        if len(_HIST_CACHE) > 48:
            _HIST_CACHE.clear()
        _HIST_CACHE[key] = (now, val)
    return val

# --- 内部工具：获取用户映射 ---
def get_user_map_local():
    try:
        from app.core.users_cache import get_name_map
        return get_name_map()
    except Exception:
        pass
    user_map = {}
    try:
        res = media_api.get("/Users", timeout=2)
        if res.status_code == 200:
            for u in res.json():
                user_map[u['Id']] = u['Name']
    except Exception:
        pass
    return user_map

def _api_get_history_calc(
    page: int = 1, 
    limit: int = 20, 
    user_id: Optional[str] = None, 
    keyword: Optional[str] = None
):
    try:
        where_clauses = []
        params = []
        
        hidden_users = cfg.get("hidden_users") or []
        if hidden_users:
            placeholders = ','.join(['?'] * len(hidden_users))
            where_clauses.append(f"UserId NOT IN ({placeholders})")
            params.extend(hidden_users)

        if user_id and user_id != 'all':
            where_clauses.append("UserId = ?")
            params.append(user_id)
            
        if keyword:
            where_clauses.append("ItemName LIKE ?")
            params.append(f"%{keyword}%")

        where_sql = " WHERE " + " AND ".join(where_clauses) if where_clauses else ""

        count_sql = f"SELECT COUNT(*) as c FROM PlaybackActivity{where_sql}"
        count_res = query_db(count_sql, params)
        total = count_res[0]['c'] if count_res else 0
        total_pages = math.ceil(total / limit)

        offset = (page - 1) * limit
        
        data_sql = f"""
            SELECT DateCreated, UserId, ItemId, ItemName, ItemType, PlayDuration, DeviceName, ClientName
            FROM PlaybackActivity
            {where_sql}
            ORDER BY DateCreated DESC 
            LIMIT ? OFFSET ?
        """
        params.extend([limit, offset])
        rows = query_db(data_sql, params)

        user_map = get_user_map_local()
        result = []
        for row in rows:
            item = dict(row)
            item['UserName'] = user_map.get(item['UserId'], "未知用户")
            
            seconds = item.get('PlayDuration') or 0
            if seconds < 60:
                item['DurationStr'] = f"{seconds}秒"
            elif seconds < 3600:
                item['DurationStr'] = f"{round(seconds/60)}分钟"
            else:
                item['DurationStr'] = f"{round(seconds/3600, 1)}小时"
            
            try:
                item['DateStr'] = item['DateCreated'].replace('T', ' ')[:16]
            except:
                item['DateStr'] = item['DateCreated']
                
            result.append(item)

        return {
            "status": "success", 
            "data": result, 
            "pagination": {
                "page": page,
                "limit": limit,
                "total": total,
                "total_pages": total_pages
            }
        }
    except Exception as e:
        return {"status": "error", "message": str(e), "data": []}


@router.get("/api/history/list")
def api_get_history(page: int = 1, limit: int = 20, user_id: Optional[str] = None, keyword: Optional[str] = None):
    return _hist_cached(("hist", str(page), str(limit), str(user_id), str(keyword)), 60,
                        lambda: _api_get_history_calc(page=page, limit=limit, user_id=user_id, keyword=keyword))
