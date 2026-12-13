import sqlite3
import threading
import time
import requests
import datetime
import concurrent.futures
from typing import Dict
from fastapi import APIRouter, Request
from pydantic import BaseModel
from app.core.config import cfg
from app.core.database import DB_PATH, query_db
# 🔥 引入核心适配器
from app.core.media_adapter import media_api

router = APIRouter()

def ensure_blacklist_schema():
    try:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute('''CREATE TABLE IF NOT EXISTS client_blacklist (
                        app_name TEXT PRIMARY KEY,
                        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                    )''')
        conn.commit()
        conn.close()
    except Exception as e:
        pass

ensure_blacklist_schema()

class BlacklistModel(BaseModel):
    app_name: str

@router.get("/api/clients/blacklist")
async def get_blacklist():
    rows = query_db("SELECT * FROM client_blacklist ORDER BY created_at DESC")
    return {"status": "success", "data": [dict(r) for r in rows] if rows else []}

@router.post("/api/clients/blacklist")
async def add_blacklist(data: BlacklistModel):
    app_name = data.app_name.strip()
    if not app_name: 
        return {"status": "error", "message": "软件名不能为空"}
    try:
        query_db("INSERT INTO client_blacklist (app_name) VALUES (?)", (app_name,))
        return {"status": "success"}
    except:
        return {"status": "error", "message": f"[{app_name}] 已存在于黑名单中"}

@router.delete("/api/clients/blacklist/{app_name}")
async def delete_blacklist(app_name: str):
    query_db("DELETE FROM client_blacklist WHERE app_name = ?", (app_name,))
    return {"status": "success"}

def parse_emby_utc(date_str):
    if not date_str: return ""
    try:
        clean_str = date_str.split('.')[0].replace('Z', '')
        dt = datetime.datetime.strptime(clean_str, "%Y-%m-%dT%H:%M:%S")
        local_dt = dt + datetime.timedelta(hours=8)
        return local_dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return date_str.replace("T", " ").split(".")[0]

# --------------------------------------------------------------------------
# 客户端管控页：/api/clients/data 冷启动 8~13s，拆开看是三块时间
#   1) /Devices 617KB ≈ 3.3~4.1s、/Sessions 653KB ≈ 3.0s —— 原来是串行，6.3s 起步
#   2) 饼图那条 SQL 在 WHERE / GROUP BY 里用别名 c_name，远端插件不认，静默失败 1.3s，
#      然后退回「按设备数统计 AppName」
#   3) 每台设备的 DateLastActivity 解析了两次
# 处理：两个上游并发 + Sessions 收窄到 ActiveWithinSeconds=3600（实测正在播放的会话
# 12→12 完全一致，653KB→206KB、3.0s→1.0s）、饼图/柱状图合并成一条交叉分组 SQL、
# 时间只解析一次，并对设备表 / 会话 / 分布各加短 TTL 缓存。
# --------------------------------------------------------------------------
_CC_LOCK = threading.Lock()
_CC_CACHE: Dict[str, tuple] = {}

_DEV_TTL = 45.0       # 设备列表变化慢（2192 台），45s 内复用
_SESS_TTL = 8.0       # 在线状态要跟手，只挡同屏多请求
_DIST_TTL = 60.0      # 历史分布

_CC_UPSTREAM_TIMEOUT = (3.5, 12.0)


def _cc_get(key, ttl):
    now = time.time()
    with _CC_LOCK:
        hit = _CC_CACHE.get(key)
    if hit and now - hit[0] <= ttl:
        return hit[1]
    return None


def _cc_set(key, val):
    with _CC_LOCK:
        if len(_CC_CACHE) > 32:
            _CC_CACHE.clear()
        _CC_CACHE[key] = (time.time(), val)


def _fetch_devices():
    """返回 (items, err)。设备列表 617KB，失败才回 error。"""
    cached = _cc_get("devices", _DEV_TTL)
    if cached is not None:
        return cached, None
    try:
        res = media_api.get("/Devices", timeout=_CC_UPSTREAM_TIMEOUT)
        items = res.json().get("Items", []) or []
    except Exception as e:
        return None, e
    _cc_set("devices", items)
    return items, None


def _fetch_active_sessions():
    """正在播放的会话签名。

    上游 /Sessions 全量 653KB / 3.0s；加 ActiveWithinSeconds=3600 后 206KB / 1.0s，
    实测带 NowPlayingItem 的会话 12→12 完全一致（正在播放必然在一小时内活动过）。
    失败时给 None，调用方按「拿不到在线状态」降级，而不是整页 500。
    """
    cached = _cc_get("sessions", _SESS_TTL)
    if cached is not None:
        return cached, True
    try:
        data = media_api.get("/Sessions?ActiveWithinSeconds=3600",
                             timeout=_CC_UPSTREAM_TIMEOUT).json()
    except Exception:
        return [], False
    if not isinstance(data, list):
        return [], False
    sigs = [{
        "device_id": s.get("DeviceId", "") or "",
        "client": s.get("Client", "") or "",
        "user_name": s.get("UserName", "") or "",
    } for s in data if s.get("NowPlayingItem")]
    _cc_set("sessions", sigs)
    return sigs, True


def _top_n(counts, limit):
    """降序取前 N，返回 (前 N 列表, 其余合计)。"""
    items = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return items[:limit], sum(v for _k, v in items[limit:])


def _load_dist():
    """饼图（客户端播放占比）+ 柱状图（高频设备 TOP 10），一条 SQL 出两份。

    远端插件不支持在 WHERE / GROUP BY 里引用 SELECT 别名，所以按裸列分组，
    两个维度都在本地折边际计数 —— 实测与分开查两遍的总数完全一致（27483）。
    """
    cached = _cc_get("dist", _DIST_TTL)
    if cached is not None:
        return cached

    rows = None
    try:
        rows = query_db(
            "SELECT ClientName AS k1, DeviceName AS k2, COUNT(*) AS c "
            "FROM PlaybackActivity GROUP BY ClientName, DeviceName")
    except Exception:
        rows = None

    if not rows:
        return None      # 上游不可用，让调用方退回按设备数统计

    by_client: Dict[str, int] = {}
    by_device: Dict[str, int] = {}
    for r in rows:
        try:
            n = int(r["c"])
        except Exception:
            continue
        c1 = str(r["k1"] or "未知客户端")
        c2 = str(r["k2"] or "")
        by_client[c1] = by_client.get(c1, 0) + n
        if c2:
            by_device[c2] = by_device.get(c2, 0) + n

    pie_items, pie_rest = _top_n(by_client, 8)
    bar_items, _bar_rest = _top_n(by_device, 10)

    pie_labels = [k for k, _v in pie_items]
    pie_data = [v for _k, v in pie_items]
    if pie_rest > 0:
        pie_labels.append("其他")
        pie_data.append(pie_rest)

    out = {
        "pie": {"labels": pie_labels, "data": pie_data},
        "bar": {"labels": [k for k, _v in bar_items],
                "data": [v for _k, v in bar_items]},
        "has_data": True,
    }
    _cc_set("dist", out)
    return out


@router.get("/api/clients/data")
async def get_clients_data(request: Request):
    if not request.session.get("user"):
        return {"status": "error", "message": "鉴权失败"}

    # 三个来源互不依赖，并发拿：最慢的那个决定总耗时
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        f_dev = pool.submit(_fetch_devices)
        f_sess = pool.submit(_fetch_active_sessions)
        f_dist = pool.submit(_load_dist)
        devices, dev_err = f_dev.result()
        active_sigs, sess_ok = f_sess.result()
        dist = f_dist.result()

    if dev_err is not None:
        return {"status": "error", "message": f"连接媒体服务器失败: {dev_err}"}

    # 在线匹配：按 DeviceId 精确命中，或 AppName+用户名 且 15 分钟内活动过
    by_dev_id = {s["device_id"] for s in active_sigs if s["device_id"]}
    by_pair = {(s["client"].lower(), s["user_name"].lower())
               for s in active_sigs if s["client"] and s["user_name"]}

    blacklist_rows = query_db("SELECT app_name FROM client_blacklist")
    blacklist = {r["app_name"].lower() for r in blacklist_rows} if blacklist_rows else set()

    table_data = []
    now_utc = datetime.datetime.utcnow()

    for d in devices:
        app_name = d.get("AppName") or "未知客户端"
        d_id = d.get("Id", "") or ""
        last_user = d.get("LastUserName") or "未知用户"
        date_str = d.get("DateLastActivity", "") or ""

        # 时间只解析一次，同时给「最后活动」和「距今秒数」
        time_diff_sec = 9999999
        last_active = "从未连接"
        if date_str:
            dt = None
            try:
                dt = datetime.datetime.strptime(
                    date_str.split('.')[0].replace('Z', ''), "%Y-%m-%dT%H:%M:%S")
            except Exception:
                dt = None
            if dt is not None:
                last_active = (dt + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")
                time_diff_sec = abs((now_utc - dt).total_seconds())
            else:
                last_active = date_str.replace("T", " ").split(".")[0]

        is_active = False
        if d_id and d_id in by_dev_id:
            is_active = True
        elif (app_name.lower(), last_user.lower()) in by_pair and time_diff_sec <= 900:
            is_active = True

        table_data.append({
            "id": d_id,
            "name": d.get("Name") or "未知设备",
            "app_name": app_name,
            "last_active": last_active,
            "last_user": last_user,
            "is_active": is_active,
            "is_blocked": app_name.lower() in blacklist,
        })

    table_data.sort(key=lambda x: x["last_active"], reverse=True)

    # 历史分布拿不到时，退回「按设备数统计」——与原来完全一致的口径
    if dist is None:
        app_counts: Dict[str, int] = {}
        top_devices: Dict[str, int] = {}
        for d in devices:
            an = d.get("AppName") or "未知客户端"
            app_counts[an] = app_counts.get(an, 0) + 1
        recent = sorted(devices, key=lambda x: x.get("DateLastActivity", ""), reverse=True)[:10]
        top_devices = {(d.get("Name") or "未知设备"): 1 for d in recent}
        charts = {
            "pie": {"labels": list(app_counts.keys()), "data": list(app_counts.values())},
            "bar": {"labels": list(top_devices.keys()), "data": list(top_devices.values())},
        }
    else:
        charts = {"pie": dist["pie"], "bar": dist["bar"]}

    return {
        "status": "success",
        "charts": charts,
        "devices": table_data,
        "sessions_ok": sess_ok,
    }


@router.post("/api/clients/execute_block")
async def execute_block():
    blacklist_rows = query_db("SELECT app_name FROM client_blacklist")
    if not blacklist_rows: 
        return {"status": "success", "message": "当前黑名单为空，无设备被阻断"}
    blacklist = [r['app_name'].lower() for r in blacklist_rows]
    
    blocked_count = 0
    try:
        # 🚀 替换为 media_api
        res = media_api.get("/Devices", timeout=5)
        devices = res.json().get("Items", [])
        
        for d in devices:
            app_name = (d.get("AppName") or "").lower()
            if app_name in blacklist:
                media_api.delete("/Devices", params={"Id": d['Id']}, timeout=2)
                blocked_count += 1
                
        return {"status": "success", "message": f"扫描完成！成功强制注销了 {blocked_count} 个违规设备。"}
    except Exception as e:
        return {"status": "error", "message": f"执行阻断失败: {str(e)}"}