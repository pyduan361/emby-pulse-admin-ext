from fastapi import APIRouter, Request
from pydantic import BaseModel
from app.core.config import cfg
from app.core.database import query_db, DB_PATH
import requests
import sqlite3
import logging
import time
import threading
from datetime import datetime

logger = logging.getLogger("uvicorn")
router = APIRouter()

# --- 🚀 永久常驻缓存 (24小时生命周期) ---
GLOBAL_CACHE = { "quality_stats": None, "last_scan_time": 0 }
CACHE_EXPIRE_SECONDS = 86400 

def get_emby_auth(): return cfg.get("emby_host"), cfg.get("emby_api_key")

class IgnoreModel(BaseModel):
    item_id: str
    item_name: str

class BatchIgnoreModel(BaseModel):
    items: list[IgnoreModel]

class BatchUnignoreModel(BaseModel):
    item_ids: list[str]

# --- 单条忽略 ---
@router.post("/api/insight/ignore")
def ignore_item(data: IgnoreModel, request: Request):
    if not request.session.get("user"): return {"status": "error"}
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        c = conn.cursor()
        c.execute("INSERT OR REPLACE INTO insight_ignores (item_id, item_name) VALUES (?, ?)", (data.item_id, data.item_name))
        conn.commit()
        conn.close()
        return {"status": "success"}
    except Exception as e: return {"status": "error", "message": str(e)}

# --- 🔥 新增：批量原子忽略 (彻底解决并发锁死问题) ---
@router.post("/api/insight/ignore_batch")
def ignore_items_batch(data: BatchIgnoreModel, request: Request):
    if not request.session.get("user"): return {"status": "error"}
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        c = conn.cursor()
        # 组装数据，使用 executemany 极速写入
        records = [(item.item_id, item.item_name) for item in data.items]
        c.executemany("INSERT OR REPLACE INTO insight_ignores (item_id, item_name) VALUES (?, ?)", records)
        conn.commit()
        conn.close()
        return {"status": "success"}
    except Exception as e: return {"status": "error", "message": str(e)}

# --- 批量恢复 ---
@router.post("/api/insight/unignore_batch")
def unignore_items_batch(data: BatchUnignoreModel, request: Request):
    if not request.session.get("user"): return {"status": "error"}
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        c = conn.cursor()
        placeholders = ','.join(['?'] * len(data.item_ids))
        c.execute(f"DELETE FROM insight_ignores WHERE item_id IN ({placeholders})", data.item_ids)
        conn.commit()
        conn.close()
        return {"status": "success"}
    except Exception as e: return {"status": "error"}

@router.get("/api/insight/ignores")
def get_ignored_items(request: Request):
    if not request.session.get("user"): return {"status": "error"}
    rows = query_db("SELECT * FROM insight_ignores ORDER BY ignored_at DESC")
    return {"status": "success", "data": [dict(r) for r in rows] if rows else []}

_SCAN_LOCK = threading.Lock()
_SCANNING = False
_SCAN_ERR = ""
_SCAN_STARTED = 0.0


def _do_quality_scan():
    global _SCANNING, _SCAN_ERR
    try:
        host, key = get_emby_auth()
        if not host or not key:
            _SCAN_ERR = "Emby 未配置"
            return
        headers = {"X-Emby-Token": key, "Accept": "application/json"}
        query_params = "Recursive=true&IncludeItemTypes=Movie&Fields=MediaSources,Path,Name,ProductionYear"
        url = f"{host}/emby/Items?{query_params}"
        # Emby 片库大时单次响应容易 IncompleteRead / 连接中断，直接判死会让整次盘点失败：
        # 改为最多重试 3 次（指数级退避），并同时兜住读取与 JSON 解析阶段的异常。
        items = None
        last_err = None
        for attempt in range(3):
            try:
                response = requests.get(url, headers=headers, timeout=100)
                if response.status_code != 200:
                    _SCAN_ERR = f"Emby HTTP {response.status_code}"
                    return
                items = response.json().get("Items", [])
                break
            except Exception as exc:
                last_err = exc
                logger.warning(f"质量盘点拉取失败（第 {attempt + 1}/3 次）: {exc}")
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
        if items is None:
            raise last_err
        stats = {
            "total_count": len(items),
            "scan_time_str": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "movies": {
                "4k": [], "1080p": [], "720p": [], "sd": [],
                "hevc": [], "h264": [], "av1": [], "other_codec": [],
                "dolby_vision": [], "hdr10": [], "sdr": []
            }
        }
        for item in items:
            item_id = item.get("Id")
            media_sources = item.get("MediaSources")
            if not media_sources or not isinstance(media_sources, list): continue
            video_stream = next((s for s in media_sources[0].get("MediaStreams", []) if s.get("Type") == "Video"), None)
            if not video_stream: continue
            width = video_stream.get('Width', 0)
            height = video_stream.get('Height', 0)
            if width == 0 or height == 0: continue
            movie_obj = {
                "Id": item_id,
                "Name": item.get("Name"),
                "Year": item.get("ProductionYear"),
                "Resolution": f"{width}x{height}",
                "Path": item.get("Path", "未知路径")
            }
            if width >= 3800: stats["movies"]["4k"].append(movie_obj)
            elif width >= 1900: stats["movies"]["1080p"].append(movie_obj)
            elif width >= 1200: stats["movies"]["720p"].append(movie_obj)
            else: stats["movies"]["sd"].append(movie_obj)

            codec = video_stream.get("Codec", "").lower()
            if "hevc" in codec or "h265" in codec: stats["movies"]["hevc"].append(movie_obj)
            elif "h264" in codec or "avc" in codec: stats["movies"]["h264"].append(movie_obj)
            elif "av1" in codec: stats["movies"]["av1"].append(movie_obj)
            else: stats["movies"]["other_codec"].append(movie_obj)

            video_range = video_stream.get("VideoRange", "").lower()
            display_title = video_stream.get("DisplayTitle", "").lower()
            if "dolby" in display_title or "dv" in display_title or "dolby" in video_range: stats["movies"]["dolby_vision"].append(movie_obj)
            elif "hdr" in video_range or "hdr" in display_title or "pq" in video_range: stats["movies"]["hdr10"].append(movie_obj)
            else: stats["movies"]["sdr"].append(movie_obj)

        GLOBAL_CACHE["quality_stats"] = stats
        GLOBAL_CACHE["last_scan_time"] = time.time()
        _SCAN_ERR = ""
    except Exception as e:
        _SCAN_ERR = str(e)[:160]
        logger.error(f"质量盘点错误: {str(e)}")
    finally:
        with _SCAN_LOCK:
            _SCANNING = False


def _kick_quality_scan():
    global _SCANNING, _SCAN_STARTED
    with _SCAN_LOCK:
        if _SCANNING:
            return
        if time.time() - _SCAN_STARTED < 5:
            return
        _SCANNING = True
        _SCAN_STARTED = time.time()
    threading.Thread(target=_do_quality_scan, daemon=True, name="insight-scan").start()


def prewarm_quality():
    """启动后台预热质量快照（重接口，不阻塞任何页面）。"""
    try:
        if GLOBAL_CACHE.get("quality_stats") is None:
            _kick_quality_scan()
    except Exception:
        pass


@router.get("/api/insight/quality")
def scan_library_quality(request: Request):
    """质量盘点：缓存 24h；首次/强刷走后台扫描并立即返回，页面轮询结果。"""
    user = request.session.get("user")
    if not user: return {"status": "error", "message": "Unauthorized"}

    force_refresh = request.query_params.get("force_refresh") == "true"
    current_time = time.time()

    def get_filtered_stats(stats):
        ignore_rows = query_db("SELECT item_id FROM insight_ignores")
        ignore_set = {r['item_id'] for r in ignore_rows} if ignore_rows else set()
        if not ignore_set: return stats
        new_stats = {
            "total_count": stats["total_count"],
            "scan_time_str": stats["scan_time_str"],
            "movies": {}
        }
        for k, v in stats["movies"].items():
            new_stats["movies"][k] = [m for m in v if m["Id"] not in ignore_set]
        return new_stats

    cached = GLOBAL_CACHE.get("quality_stats")
    fresh = cached is not None and (current_time - GLOBAL_CACHE["last_scan_time"] < CACHE_EXPIRE_SECONDS)

    if force_refresh:
        _kick_quality_scan()
        if _SCANNING:
            return {"status": "success", "scanning": True, "message": "正在重新扫描片库，请稍候..."}
        if GLOBAL_CACHE.get("quality_stats") is not None:
            return {"status": "success", "data": get_filtered_stats(GLOBAL_CACHE["quality_stats"])}
        return {"status": "success", "scanning": True, "message": "正在扫描片库，请稍候..."}

    if fresh:
        return {"status": "success", "data": get_filtered_stats(cached)}

    if cached is not None:
        # 有旧快照：先给旧数据，后台刷新
        _kick_quality_scan()
        return {"status": "success", "data": get_filtered_stats(cached)}

    host, key = get_emby_auth()
    if not host or not key: return {"status": "error", "message": "Emby 未配置"}
    _kick_quality_scan()
    out = {"status": "success", "scanning": True, "message": "正在首次扫描片库，请稍候..."}
    if _SCAN_ERR:
        out["error"] = _SCAN_ERR
    return out
