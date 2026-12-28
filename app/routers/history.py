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

# ===== 分页窗口缓存 =====
# 播放数据走远端插件（submit_custom_query），每翻一页本来要发 COUNT + SELECT 两次远端往返（实测 2.5~3.4s）。
# 这里按「筛选条件」缓存总数，并把明细按 5 页（100 行）为一窗缓存：
#   - 窗内任意页码直接从内存切片，不再打远端；
#   - 命中当前窗时后台顺带预取下一窗，用户翻到下一页时通常已就绪；
#   - 筛选、页码、返回结构、total/total_pages 口径与原来一致。
_WIN = 100
_WIN_TTL = 180.0
_COUNT_TTL = 180.0
_HIST_LOCK = threading.Lock()
_HIST_COUNT = {}          # fkey -> (ts, total)
_HIST_WIN = {}            # (fkey, start) -> (ts, rows)，按窗口多槽保留，避免预取覆盖当前窗
_HIST_WIN_MAX = 16
_HIST_PENDING = {}        # (fkey, start) -> Event，正在拉的窗口，避免同一窗重复打远端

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


def _hist_filter_key(user_id, keyword):
    return (str(user_id or ""), str(keyword or ""), tuple(cfg.get("hidden_users") or []))


def _hist_where(fkey):
    user_id, keyword, hidden_users = fkey
    where_clauses = []
    params = []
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
    return where_sql, params


def _hist_total(fkey, where_sql, params):
    now = time.time()
    with _HIST_LOCK:
        hit = _HIST_COUNT.get(fkey)
    if hit and now - hit[0] <= _COUNT_TTL:
        return hit[1]
    count_res = query_db(f"SELECT COUNT(*) as c FROM PlaybackActivity{where_sql}", params)
    try:
        total = int(count_res[0]['c']) if count_res else 0
    except Exception:
        total = 0
    with _HIST_LOCK:
        if len(_HIST_COUNT) > 32:
            _HIST_COUNT.clear()
        _HIST_COUNT[fkey] = (now, total)
    return total


def _hist_fetch_window(where_sql, params, start):
    data_sql = f"""
        SELECT DateCreated, UserId, ItemId, ItemName, ItemType, PlayDuration, DeviceName, ClientName
        FROM PlaybackActivity
        {where_sql}
        ORDER BY DateCreated DESC
        LIMIT ? OFFSET ?
    """
    return query_db(data_sql, list(params) + [_WIN, int(start)]) or []


def _hist_win_put(fkey, start, rows):
    now = time.time()
    wkey = (fkey, start)
    with _HIST_LOCK:
        # 先清过期，再按最旧时间淘汰，保留最近用过的多个窗口
        stale = [k for k, v in _HIST_WIN.items() if now - v[0] > _WIN_TTL]
        for k in stale:
            _HIST_WIN.pop(k, None)
        if wkey not in _HIST_WIN and len(_HIST_WIN) >= _HIST_WIN_MAX:
            oldest = min(_HIST_WIN.items(), key=lambda kv: kv[1][0])[0]
            _HIST_WIN.pop(oldest, None)
        _HIST_WIN[wkey] = (now, rows)


def _hist_finish_window(fkey, where_sql, params, start, ev=None):
    try:
        rows = _hist_fetch_window(where_sql, params, start)
        _hist_win_put(fkey, start, rows)
        return rows
    finally:
        with _HIST_LOCK:
            _HIST_PENDING.pop((fkey, start), None)
        if ev is not None:
            ev.set()


def _hist_prefetch(fkey, where_sql, params, start, ev):
    try:
        _hist_finish_window(fkey, where_sql, params, start, ev)
    except Exception:
        pass


def _hist_rows(fkey, where_sql, params, start):
    now = time.time()
    wkey = (fkey, start)
    with _HIST_LOCK:
        hit = _HIST_WIN.get(wkey)
        if hit and now - hit[0] <= _WIN_TTL:
            return hit[1]
        pending = _HIST_PENDING.get(wkey)
        if pending is None:
            pending = threading.Event()
            _HIST_PENDING[wkey] = pending
            owner = True
        else:
            owner = False
    if not owner:
        # 同一窗正在被预取：等它完成即可，不再重复发一次远端查询
        pending.wait(timeout=30)
        with _HIST_LOCK:
            hit = _HIST_WIN.get(wkey)
        if hit and time.time() - hit[0] <= _WIN_TTL:
            return hit[1]
        return []
    try:
        rows = _hist_finish_window(fkey, where_sql, params, start)
        # 还有更多数据时，后台把下一窗取回来，翻到下一页通常已就绪
        if len(rows) >= _WIN:
            nxt = start + _WIN
            with _HIST_LOCK:
                if (fkey, nxt) not in _HIST_PENDING:
                    ev = threading.Event()
                    _HIST_PENDING[(fkey, nxt)] = ev
                    threading.Thread(target=_hist_prefetch, args=(fkey, where_sql, params, nxt, ev),
                                     daemon=True, name="hist-prefetch").start()
        return rows
    finally:
        # 当前窗由本线程直接写缓存，不再经过 _hist_finish_window 的收尾
        with _HIST_LOCK:
            _HIST_PENDING.pop((fkey, start), None)
        pending.set()


def warm_first_window():
    """后台预热默认筛选（全部用户 / 无关键词）的总数与第一窗。

    PlaybackActivity 走远端插件，一次 COUNT + 一窗明细实测 1.4~1.8s；
    启动与定时在后台把这两样先拉好，打开播放历史 / 翻第一页直接命中窗口缓存，
    不必每次冷启动都等远端往返。
    """
    try:
        fkey = _hist_filter_key(None, None)
        where_sql, params = _hist_where(fkey)
        now = time.time()
        with _HIST_LOCK:
            c_hit = _HIST_COUNT.get(fkey)
            w_hit = _HIST_WIN.get((fkey, 0))
        need_c = not (c_hit and now - c_hit[0] <= _COUNT_TTL)
        need_w = not (w_hit and now - w_hit[0] <= _WIN_TTL)
        if not need_c and not need_w:
            return False
        if need_w and need_c:
            box = {}

            def _count_worker():
                try:
                    box['total'] = _hist_total(fkey, where_sql, params)
                except Exception:
                    box['total'] = 0

            t = threading.Thread(target=_count_worker, daemon=True, name="hist-warm-count")
            t.start()
            _hist_rows(fkey, where_sql, params, 0)   # 顺带预取下一窗
            t.join(timeout=30)
        elif need_w:
            _hist_rows(fkey, where_sql, params, 0)
        else:
            _hist_total(fkey, where_sql, params)
        return True
    except Exception:
        return False


def _format_hist_row(row, user_map):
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
    except Exception:
        item['DateStr'] = item['DateCreated']
    return item


@router.get("/api/history/list")
def api_get_history(page: int = 1, limit: int = 20, user_id: Optional[str] = None, keyword: Optional[str] = None):
    try:
        page = int(page or 1)
        limit = int(limit or 20)
        if page < 1:
            page = 1
        if limit < 1:
            limit = 20
        if limit > 100:
            limit = 100

        fkey = _hist_filter_key(user_id, keyword)
        where_sql, params = _hist_where(fkey)
        offset = (page - 1) * limit
        start = (offset // _WIN) * _WIN
        now = time.time()
        with _HIST_LOCK:
            c_hit = _HIST_COUNT.get(fkey)
            w_hit = _HIST_WIN.get((fkey, start))
        total = c_hit[1] if (c_hit and now - c_hit[0] <= _COUNT_TTL) else None
        rows = w_hit[1] if (w_hit and now - w_hit[0] <= _WIN_TTL) else None
        # 冷启动（总数和当前窗都没缓存）：并发拉取，省掉一次远端往返（约 3.3s -> 1.7s）
        if total is None and rows is None:
            box = {}

            def _count_worker():
                try:
                    box['total'] = _hist_total(fkey, where_sql, params)
                except Exception:
                    box['total'] = 0

            t = threading.Thread(target=_count_worker, daemon=True, name="hist-count")
            t.start()
            rows = _hist_rows(fkey, where_sql, params, start)
            t.join()
            total = box.get('total', 0)
        elif total is None:
            total = _hist_total(fkey, where_sql, params)
        elif rows is None:
            rows = _hist_rows(fkey, where_sql, params, start)

        total_pages = math.ceil(total / limit) if total else 0
        result = []
        if total and page <= total_pages:
            page_rows = rows[offset - start: offset - start + limit]
            user_map = get_user_map_local()
            result = [_format_hist_row(r, user_map) for r in page_rows]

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
