"""播放报表统计接口（v2 仪表盘 / 播放报表页用）。

设计要点
--------
1. 播放数据走 ``query_db``，它内部按 ``playback_data_mode`` 决定是读本地
   SQLite 还是穿透到 Emby 的 user_usage_stats 插件。所以这里**不能**用
   SQLite 专有的 ``strftime`` / ``date('now')``，统一用 ``substr(DateCreated, ...)``
   —— 远端插件只保证基础 SQL。
2. 远端单条查询约 0.45s，一个页面要 6~8 条，所以用线程池并发，并用
   短 TTL 内存缓存兜住「来回切时间范围」的重复请求。
3. 环比：把当前区间等长往前推一段，算出上一区间同口径指标。
4. 全部 ``Optional[...]`` / ``List[...]``，镜像里是 Python 3.9，
   写 ``list[str] | None`` 会让 pydantic 直接崩。
"""
from fastapi import APIRouter, Query, Request
from fastapi.responses import PlainTextResponse
from typing import Optional, List, Dict, Any
from app.core.config import cfg
from app.core.database import query_db, get_base_filter, playback_source
from app.core.media_adapter import media_api
from app.core import users_cache

import contextvars
import datetime
import logging
import re
import threading
import time

logger = logging.getLogger("uvicorn")
router = APIRouter()

# --------------------------------------------------------------------------
# 缓存：切时间范围时同一区间会被反复请求，60s 内直接复用
# --------------------------------------------------------------------------
_CACHE: Dict[str, Any] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL = 180.0
_CACHE_MAX = 200

# 请求频率页在插件上跑一次要 3~4 秒（插件是串行执行 SQL 的），
# 有人看的时候后台每 80 秒预热一次，页面永远是热的；没人看 30 分钟后自动停。
_RF_WARM_LOCK = threading.Lock()
_RF_WARM_ON = False
_RF_WARM_GAP = 50.0
_RF_WARM_IDLE = 1800.0
_RF_LAST_HIT = [0.0]

# 注意：接口参数名叫 range，会遮蔽内置 range()，所以 0..23 在模块级先算好
_HOURS24 = tuple(range(24))
_RANGE = range  # 接口参数名叫 range，函数体内用不了内置 range


def _cache_get(key: str):
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
    if not hit:
        return None
    ts, val = hit
    if time.time() - ts > _CACHE_TTL:
        with _CACHE_LOCK:
            _CACHE.pop(key, None)
        return None
    return val


def _cache_set(key: str, val):
    with _CACHE_LOCK:
        if len(_CACHE) > _CACHE_MAX:
            _CACHE.clear()
        _CACHE[key] = (time.time(), val)


# --------------------------------------------------------------------------
# 榜单类接口的 stale-while-revalidate
#
# 热门内容 / 用户排行冷启动要 1~1.5s（远端插件串行执行 SQL + 批量取海报）。
# 60s TTL 一到，恰好撞上过期的那次请求就要干等；而页面本身并不需要秒级新鲜。
# 所以过期后先返回旧值，后台单飞重建 —— 用户侧永远 ≤10ms，
# 数据最多比真实值晚一轮刷新。完全没缓存（进程刚起）时才同步构建。
# --------------------------------------------------------------------------
_CACHE_STALE = 1800.0
_REBUILD_LOCK = threading.Lock()
_REBUILDING = set()


def _cache_peek(key: str):
    """不看 TTL，返回 (值, 年龄)；没有则 (None, None)。"""
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
    if not hit:
        return None, None
    ts, val = hit
    return val, time.time() - ts


def _rebuild_async(key: str, build):
    """同一 key 只允许一个后台重建线程，避免并发刷新互相打架。"""
    with _REBUILD_LOCK:
        if key in _REBUILDING:
            return
        _REBUILDING.add(key)

    _ctx = contextvars.copy_context()

    def _run():
        try:
            _ctx.run(build)
        except Exception as e:
            logger.warning("[报表] 后台重建 %s 失败: %s | %s",
                           key, type(e).__name__, str(e)[:100])
        finally:
            with _REBUILD_LOCK:
                _REBUILDING.discard(key)

    threading.Thread(target=_run, daemon=True, name="cache-rebuild").start()


def _swr(key: str, build, ttl: Optional[float] = None, stale: Optional[float] = None):
    """命中即返回；过期返回旧值并后台重建；无值时同步构建。

    ``ttl`` / ``stale`` 可按接口单独收紧（实时会话只需要几秒的新鲜度）。
    """
    ttl = _CACHE_TTL if ttl is None else ttl
    stale = _CACHE_STALE if stale is None else stale
    val, age = _cache_peek(key)
    if val is not None:
        if age <= ttl:
            return val
        if age <= stale:
            _rebuild_async(key, build)
            return val
    try:
        return build()
    except Exception:
        if val is not None:      # 构建失败还能退回旧值，接口不至于直接 500
            return val
        raise


def _rf_warm_loop():
    """后台预热 24h / 7d 两个常用区间，页面打开即命中缓存。"""
    global _RF_WARM_ON
    time.sleep(5)
    while True:
        if time.time() - _RF_LAST_HIT[0] > _RF_WARM_IDLE:
            with _RF_WARM_LOCK:
                _RF_WARM_ON = False
            logger.info("[请求频率] 无人访问，停止预热")
            return
        for rg in ("24h", "7d"):
            try:
                api_reqfreq_overview(range=rg)
            except Exception as e:
                logger.warning("[请求频率] 预热 %s 失败: %s | %s",
                               rg, type(e).__name__, str(e)[:100])
        time.sleep(_RF_WARM_GAP)


def _rf_warm_start():
    global _RF_WARM_ON
    with _RF_WARM_LOCK:
        if _RF_WARM_ON:
            return
        _RF_WARM_ON = True
    threading.Thread(target=_rf_warm_loop, daemon=True, name="rf-warm").start()


# 仪表盘 overview 的命中率比请求频率页更高（打开后台就会拉），
# 同样做后台预热：有人看时每 50 秒刷 24h / 7d，30 分钟没人看自动退出。
_OV_WARM_LOCK = threading.Lock()
_OV_WARM_ON = False
_OV_WARM_GAP = 50.0
_OV_WARM_IDLE = 1800.0
_OV_LAST_HIT = [0.0]


def _ov_warm_loop():
    global _OV_WARM_ON
    time.sleep(3)
    while True:
        if time.time() - _OV_LAST_HIT[0] > _OV_WARM_IDLE:
            with _OV_WARM_LOCK:
                _OV_WARM_ON = False
            logger.info("[仪表盘] 无人访问，停止预热")
            return
        for rg in ("24h", "7d"):
            try:
                api_overview(range=rg)
            except Exception as e:
                logger.warning("[仪表盘] 预热 %s 失败: %s | %s",
                               rg, type(e).__name__, str(e)[:100])
        time.sleep(_OV_WARM_GAP)


def _ov_warm_start():
    global _OV_WARM_ON
    with _OV_WARM_LOCK:
        if _OV_WARM_ON:
            return
        _OV_WARM_ON = True
    threading.Thread(target=_ov_warm_loop, daemon=True, name="ov-warm").start()


def _ctx_submit(pool, fn, *args, **kwargs):
    """提交线程池任务时带上当前 contextvars（否则 which=2 的播放来源会丢）。"""
    ctx = contextvars.copy_context()
    return pool.submit(ctx.run, fn, *args, **kwargs)


# --------------------------------------------------------------------------
# 时间范围
# --------------------------------------------------------------------------
_RANGE_HOURS = {"24h": 24, "7d": 24 * 7, "30d": 24 * 30, "90d": 24 * 90}


def _fmt(dt: datetime.datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def resolve_range(range_key: str, start: Optional[str], end: Optional[str]):
    """返回 (start_dt, end_dt, prev_start_dt, label, bucket)。

    bucket: 'hour' 表示按小时分桶（区间 <= 48h），否则按天。
    """
    now = datetime.datetime.now()

    def _parse(s, fallback):
        if not s:
            return fallback
        s = str(s).strip().replace("T", " ")
        for f in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                return datetime.datetime.strptime(s, f)
            except ValueError:
                continue
        return fallback

    if range_key == "custom":
        s = _parse(start, now - datetime.timedelta(days=7))
        e = _parse(end, now)
        if e <= s:
            e = s + datetime.timedelta(hours=1)
    else:
        hours = _RANGE_HOURS.get(range_key, 24 * 7)
        e = now
        s = now - datetime.timedelta(hours=hours)

    span = e - s
    prev_start = s - span
    bucket = "hour" if span.total_seconds() <= 48 * 3600 else "day"

    label_map = {"24h": "近 24 小时", "7d": "近 7 天", "30d": "近 30 天", "90d": "近 90 天"}
    if range_key == "custom":
        label = "%s ~ %s" % (s.strftime("%m-%d %H:%M"), e.strftime("%m-%d %H:%M"))
    else:
        label = label_map.get(range_key, "近 7 天")

    return s, e, prev_start, label, bucket


def _where(user_id: Optional[str], start: datetime.datetime, end: datetime.datetime):
    """区间 + 用户过滤。区间用字面量拼接（已格式化，无注入面）。"""
    where, params = get_base_filter(user_id)
    where += " AND DateCreated >= '%s' AND DateCreated < '%s'" % (_fmt(start), _fmt(end))
    return where, params


def _one(sql: str, params=()):
    """跑一条聚合查询，出错不炸整个接口。"""
    try:
        rows = query_db(sql, params) or []
        return rows[0] if rows else {}
    except Exception as e:
        logger.warning("[报表] 查询失败: %s | %s", type(e).__name__, str(e)[:120])
        return {}


def _rows(sql: str, params=()):
    try:
        return query_db(sql, params) or []
    except Exception as e:
        logger.warning("[报表] 查询失败: %s | %s", type(e).__name__, str(e)[:120])
        return []


def _num(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _pct(cur, prev):
    """环比百分比；上一期为 0 时返回 None，前端显示「—」。"""
    cur, prev = _num(cur), _num(prev)
    if prev <= 0:
        return None
    return round((cur - prev) / prev * 100, 1)


# --------------------------------------------------------------------------
# KPI
# --------------------------------------------------------------------------
def _kpis(where, params):
    """区间 KPI：4 个指标合并成 1 条聚合查询。

    播放数据走远端插件时每条 SQL 约 0.5~1s，而且插件是**串行**执行的，
    原来 4 条分开查 → 一个区间要 2s 以上。合并成一条后同样口径只付一次往返，
    overview 从 9 条 SQL 降到 3 条。
    """
    row = _one(
        f"SELECT COUNT(*) AS c, COUNT(DISTINCT UserId) AS u, "
        f"SUM(PlayDuration) AS s, COUNT(DISTINCT ItemId) AS i "
        f"FROM PlaybackActivity {where}", params)
    return {
        "plays": int(_num(row.get("c"))),
        "users": int(_num(row.get("u"))),
        "duration": int(_num(row.get("s"))),
        "items": int(_num(row.get("i"))),
    }


@router.get("/api/stats/overview")
def api_overview(range: str = "7d",
                 start: Optional[str] = None,
                 end: Optional[str] = None,
                 user_id: Optional[str] = None,
                 which: int = 1):
    """区间 KPI + 环比 + 趋势序列。which：读哪一台 Emby 的播放统计。"""
    w_src = 2 if int(which or 1) == 2 else 1
    # 只记「真人请求」的活跃时间，预热线程自己刷新不算，否则永远退不出预热。
    if threading.current_thread().name != "ov-warm":
        _OV_LAST_HIT[0] = time.time()
    ck = "ov:%s:%s:%s:%s:%d" % (range, start, end, user_id, w_src)
    cached = _cache_get(ck)
    if cached:
        _ov_warm_start()
        return {"status": "success", "data": cached}

    with playback_source(w_src):
        return _build_overview_data(ck, range, start, end, user_id, w_src)


def _build_overview_data(ck, range, start, end, user_id, w_src):
    s, e, ps, label, bucket = resolve_range(range, start, end)
    w, p = _where(user_id, s, e)
    pw, pp = _where(user_id, ps, s)

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as ex:
        f_cur = _ctx_submit(ex, _kpis, w, p)
        f_prev = _ctx_submit(ex, _kpis, pw, pp)
        cur, prev = f_cur.result(), f_prev.result()

    # 趋势序列
    if bucket == "hour":
        key = "substr(DateCreated,1,13)"
    else:
        key = "substr(DateCreated,1,10)"
    series_rows = _rows(
        f"SELECT {key} AS k, COUNT(*) AS c, SUM(PlayDuration) AS d, "
        f"COUNT(DISTINCT UserId) AS u FROM PlaybackActivity {w} "
        f"GROUP BY {key} ORDER BY k", p)
    series = [{"k": str(r.get("k") or ""),
               "plays": int(_num(r.get("c"))),
               "secs": int(_num(r.get("d"))),
               "users": int(_num(r.get("u")))} for r in series_rows]

    avg = round(cur["duration"] / cur["users"] / 60, 1) if cur["users"] else 0
    prev_avg = round(prev["duration"] / prev["users"] / 60, 1) if prev["users"] else 0

    data = {
        "range": range,
        "label": label,
        "bucket": bucket,
        "start": _fmt(s),
        "end": _fmt(e),
        "prev_start": _fmt(ps),
        "current": cur,
        "previous": prev,
        "delta": {
            "plays": _pct(cur["plays"], prev["plays"]),
            "users": _pct(cur["users"], prev["users"]),
            "duration": _pct(cur["duration"], prev["duration"]),
            "items": _pct(cur["items"], prev["items"]),
            "avg": _pct(avg, prev_avg),
        },
        "avg_minutes_per_user": avg,
        "series": series,
        "which": w_src,
    }
    _cache_set(ck, data)
    _ov_warm_start()
    return {"status": "success", "data": data}


# --------------------------------------------------------------------------
# 分布
# --------------------------------------------------------------------------
def _dist(where, params, field: str, limit: int = 8):
    rows = _rows(
        f"SELECT {field} AS k, COUNT(*) AS c FROM PlaybackActivity {where} "
        f"GROUP BY {field} ORDER BY c DESC LIMIT {int(limit)}", params)
    total = sum(int(_num(r.get("c"))) for r in rows) or 1
    return [{"name": str(r.get("k") or "未知"),
             "count": int(_num(r.get("c"))),
             "pct": round(int(_num(r.get("c"))) / total * 100, 1)} for r in rows]


def _try_rows(sql: str, params=()):
    """和 ``_rows`` 一样跑查询，但把「执行失败」和「结果为空」区分开。

    合并查询只在**执行失败**（远端不认识多列分组）时回退，
    区间内确实没有播放记录时不回退 —— 否则空区间要白付 4 次往返。
    """
    try:
        return (query_db(sql, params) or []), True
    except Exception as e:
        logger.warning("[报表] 查询失败: %s | %s", type(e).__name__, str(e)[:120])
        return [], False


def _marginal(rows, key: str, limit: int = 8):
    """从交叉分组结果里算单个维度的边际分布。

    远端插件按「语句条数」收往返费（每条 0.4s 起），客户端 / 播放方式 /
    内容类型 / 设备各发一条就是 4 条。按 (a,b,c,d) 分组一次拿回来，
    再对其它维度求和，得到的边际计数与单独 ``GROUP BY`` 完全一致。
    """
    agg: Dict[str, int] = {}
    for r in rows:
        k = str(r.get(key) or "未知")
        agg[k] = agg.get(k, 0) + int(_num(r.get("c")))
    ranked = sorted(agg.items(), key=lambda kv: (-kv[1], kv[0]))[:max(1, int(limit))]
    total = sum(v for _, v in ranked) or 1
    return [{"name": k, "count": v, "pct": round(v / total * 100, 1)}
            for k, v in ranked]


def _pairs_from_merged(rows, dev_key: str = "k4", cli_key: str = "k1", limit: int = 800):
    """把交叉分组结果折成「设备 × 客户端」次数表，保留原来的 800 条截断口径。"""
    agg: Dict[tuple, int] = {}
    for r in rows:
        k = (str(r.get(dev_key) or ""), str(r.get(cli_key) or ""))
        agg[k] = agg.get(k, 0) + int(_num(r.get("c")))
    ranked = sorted(agg.items(), key=lambda kv: -kv[1])[:max(1, int(limit))]
    return [{"d": k[0], "c": k[1], "n": v} for k, v in ranked]


# 设备按「系统家族」归类。原始 DeviceName 是设备自己上报的字符串，
# 同一类设备会报出 Android TV / AndroidTV / Android、iPhone / iPad、
# 甚至只报型号（DBY2-W00），直接 COUNT 就会出现一堆重复项。
from app.services.bot_user import _device_os as _classify_device  # noqa: E402

_DEV_LABEL = {
    "tv":      "电视 / 盒子",
    "apple":   "iPhone / iPad",
    "android": "安卓手机 / 平板",
    "harmony": "鸿蒙手机 / 平板",
    "windows": "Windows",
    "macos":   "macOS",
    "other":   "其他 / 未知",
}
_DEV_ORDER = ["tv", "apple", "android", "harmony", "windows", "macos", "other"]


def _device_dist(where, params, limit: int = 8, total: Optional[int] = None,
                 pairs=None):
    """按操作系统家族统计设备分布（电视端单独一类）。

    ``pairs`` / ``total`` 可以由调用方从已经查回来的交叉分组结果里折出来，
    省掉「设备对」和「总数」两条额外 SQL。
    """
    rows = pairs if pairs is not None else _rows(
        f"SELECT DeviceName AS d, ClientName AS c, COUNT(*) AS n "
        f"FROM PlaybackActivity {where} "
        f"GROUP BY DeviceName, ClientName ORDER BY n DESC LIMIT 800", params)
    if total is None:
        total_row = _one(f"SELECT COUNT(*) AS c FROM PlaybackActivity {where}", params)
        total = int(_num(total_row.get("c")))
    total = int(total or 0)

    agg: Dict[str, int] = {}
    samples: Dict[str, Dict[str, int]] = {}
    seen = 0
    for r in rows:
        n = int(_num(r.get("n")))
        seen += n
        fam = _classify_device(str(r.get("d") or ""), str(r.get("c") or ""))
        agg[fam] = agg.get(fam, 0) + n
        raw = str(r.get("d") or "").strip()
        if raw:
            bucket = samples.setdefault(fam, {})
            bucket[raw] = bucket.get(raw, 0) + n

    # 组合太多被 LIMIT 截断的部分，归到「其他」而不是把百分比算错
    if total > seen:
        agg["other"] = agg.get("other", 0) + (total - seen)

    if not total:
        return []
    out = []
    for key in _DEV_ORDER:
        cnt = agg.get(key, 0)
        if cnt <= 0:
            continue
        # 示例设备名按次数降序、同次数按名称排序：同名次设备不会每次刷新换顺序
        picks = sorted((samples.get(key) or {}).items(), key=lambda kv: (-kv[1], kv[0]))[:3]
        out.append({
            "key": key,
            "name": _DEV_LABEL.get(key, "其他 / 未知"),
            "count": cnt,
            "pct": round(cnt / total * 100, 1),
            "hint": "、".join(k for k, _v in picks),
        })
    out.sort(key=lambda x: -x["count"])
    return out[:max(1, int(limit))]


@router.get("/api/stats/distribution")
def api_distribution(range: str = "7d",
                     start: Optional[str] = None,
                     end: Optional[str] = None,
                     user_id: Optional[str] = None,
                     which: int = 1):
    """客户端 / 播放方式 / 设备 / 内容类型 分布。"""
    w_src = 2 if int(which or 1) == 2 else 1
    ck = "dist:%s:%s:%s:%s:%d" % (range, start, end, user_id, w_src)
    with playback_source(w_src):
        data = _swr(ck, lambda: _build_distribution(ck, range, start, end, user_id, w_src))
    return {"status": "success", "data": data}


def _build_distribution(ck, range, start, end, user_id, w_src=1):
    s, e, _ps, label, _b = resolve_range(range, start, end)
    w, p = _where(user_id, s, e)

    # 一条四列交叉分组同时喂饱客户端 / 播放方式 / 内容类型 / 设备四个分布：
    # 插件每条 SQL 至少 0.4s 且串行，4 条就是 2s 往上，这里只付一次往返。
    rows, ok = _try_rows(
        f"SELECT ClientName AS k1, PlaybackMethod AS k2, ItemType AS k3, "
        f"DeviceName AS k4, COUNT(*) AS c "
        f"FROM PlaybackActivity {w} "
        f"GROUP BY ClientName, PlaybackMethod, ItemType, DeviceName", p)

    if ok:
        total = sum(int(_num(r.get("c"))) for r in rows)
        out = {
            "clients": _marginal(rows, "k1", 8),
            "methods": _marginal(rows, "k2", 6),
            "types": _marginal(rows, "k3", 6),
            "devices": _device_dist(w, p, 8, total=total,
                                    pairs=_pairs_from_merged(rows)),
        }
    else:
        # 远端拒绝多列分组时退回逐维度查询，口径与结果不变
        out = {
            "clients": _dist(w, p, "ClientName", 8),
            "methods": _dist(w, p, "PlaybackMethod", 6),
            "types": _dist(w, p, "ItemType", 6),
            "devices": _device_dist(w, p, 8),
        }

    # 播放方式中文化
    method_names = {
        "DirectPlay": "直接播放", "DirectStream": "直接流式",
        "Transcode": "转码", "Transcoding": "转码",
    }
    for row in out.get("methods", []):
        row["name"] = method_names.get(row["name"], row["name"])

    data = {"label": label, **out}
    _cache_set(ck, data)
    return data


@router.get("/api/stats/heatmap")
def api_heatmap(range: str = "30d",
                start: Optional[str] = None,
                end: Optional[str] = None,
                user_id: Optional[str] = None,
                which: int = 1):
    """24 小时活跃分布（按开始播放次数）。"""
    w_src = 2 if int(which or 1) == 2 else 1
    ck = "heat:%s:%s:%s:%s:%d" % (range, start, end, user_id, w_src)
    cached = _cache_get(ck)
    if cached:
        return {"status": "success", "data": cached}
    with playback_source(w_src):
        return _build_heatmap_data(ck, range, start, end, user_id)


def _build_heatmap_data(ck, range, start, end, user_id):
    s, e, _ps, label, _b = resolve_range(range, start, end)
    w, p = _where(user_id, s, e)
    rows = _rows(
        f"SELECT substr(DateCreated,12,2) AS h, COUNT(*) AS c, "
        f"COUNT(DISTINCT UserId) AS u FROM PlaybackActivity {w} "
        f"GROUP BY substr(DateCreated,12,2) ORDER BY h", p)

    hours = [{"hour": i, "plays": 0, "users": 0} for i in _HOURS24]
    for r in rows:
        try:
            h = int(str(r.get("h") or 0))
        except (TypeError, ValueError):
            continue
        if 0 <= h < 24:
            hours[h]["plays"] = int(_num(r.get("c")))
            hours[h]["users"] = int(_num(r.get("u")))

    peak = max(hours, key=lambda x: x["plays"]) if hours else {"hour": 0, "plays": 0}
    data = {"label": label, "hours": hours,
            "peak_hour": peak["hour"], "peak_plays": peak["plays"]}
    _cache_set(ck, data)
    return {"status": "success", "data": data}


# --------------------------------------------------------------------------
# 热门内容（带海报）
# --------------------------------------------------------------------------
def _series_of(item_name: str) -> str:
    """播放记录里的剧集名形如「剧名 - s01e04 - 集名」，切回剧名。"""
    nm = str(item_name or "未知内容")
    return nm.split(" - ")[0].strip() or nm


# 季 / 版本 / 清晰度标记：同一部剧常常「诛仙」「诛仙 第二季」「诛仙 4K」
# 分成几条记录，热门内容和最近入库都会被同一个剧占满格子。
_SEASON_RE = re.compile(
    r"[\s·\-—_]*[\(（]?\s*(?:第\s*[0-9一二三四五六七八九十]+\s*季|season\s*\d+|"
    r"(?<![a-z])s\d{1,2}(?![0-9]))\s*[\)）]?",
    re.I)
_EDITION_RE = re.compile(
    r"[\s·\-—_]*[\(（\[]?\s*(?:4k|8k|2160p?|1080p?|720p|hdr10?\+?|dolby\s*vision|"
    r"杜比视界|h\.?26[45]|hevc|10bit|高码|蓝光|blu-?ray|remux|web-?dl|"
    r"国语|粤语|双语|中字|中文字幕|简繁|完整版|未删减|重制版|修复版|"
    r"导演剪辑版|加长版|合集|全集)\s*[\)）\]]?", re.I)
_YEAR_RE = re.compile(r"[\s·\-—_]*[\(（\[【]\s*(?:19|20)\d{2}\s*[\)）\]】]\s*$")


def _title_key(name: str) -> str:
    """剧名归一：去掉季、清晰度、语言、年份标记，用来判断「是不是同一部」。"""
    s = _series_of(name)
    for _ in _HOURS24:  # 反复剥，防止「诛仙 第二季 4K」这种叠加标记
        old = s
        s = _SEASON_RE.sub(" ", s)
        s = _EDITION_RE.sub(" ", s)
        s = _YEAR_RE.sub(" ", s)
        s = re.sub(r"\s{2,}", " ", s).strip(" -—_·")
        if s == old:
            break
    return s or _series_of(name)


def _api_of(which=1):
    """按台号取 Emby 适配器（海报/详情要跟着仪表盘来源走）。"""
    try:
        if int(which or 1) == 2:
            from app.core import emby_multi as _em
            if _em.emby2_configured():
                return _em.adapter_of(2)
    except Exception:
        pass
    return media_api


def _poster_url(item_id, which=1):
    base = "/api/proxy/smart_image?item_id=%s&type=Primary" % item_id
    return base + ("&which=2" if int(which or 1) == 2 else "")


def _admin_id(which=1):
    """管理员用户 ID。/Items/{id} 在 Emby 上会 404，必须走 /Users/{uid}/Items/{id}。

    以前这里单独打一次 /Users（1.7MB / 1.9s），和用户页、用户名映射各拉一遍。
    现在统一走 app.core.users_cache，同一份数据全站共用一次上游往返。
    which=2 时取追新的管理员 ID（追新用户少，单独查一次并缓存）。
    """
    w = 2 if int(which or 1) == 2 else 1
    ck = "admin:id" if w == 1 else "admin:id:2"
    cached = _cache_get(ck)
    if cached is not None:
        return cached or None
    out = ""
    try:
        if w == 1:
            out = users_cache.get_admin_id()
        else:
            from app.core import emby_multi as _em
            users = _em._fetch_users(2) or []
            for u in users:
                if (u.get("Policy") or {}).get("IsAdministrator"):
                    out = str(u.get("Id") or "")
                    break
            if not out and users:
                out = str(users[0].get("Id") or "")
    except Exception as e:
        logger.warning("[报表] 取管理员 ID 失败: %s", type(e).__name__)
        out = ""
    _cache_set(ck, out)
    return out or None


def _item_detail(item_id: str, which=1):
    """按 id 取条目详情（带缓存）。"""
    iid = str(item_id or "")
    if not iid:
        return {}
    w = 2 if int(which or 1) == 2 else 1
    ck = ("item:%s" % iid) if w == 1 else ("item:2:%s" % iid)
    cached = _cache_get(ck)
    if cached is not None:
        return cached
    out = {}
    admin = _admin_id(w)
    if admin:
        try:
            res = _api_of(w).get("/Users/%s/Items/%s" % (admin, iid), timeout=6)
            if res.status_code == 200:
                out = res.json() or {}
        except Exception as e:
            logger.warning("[报表] 取详情失败 %s: %s", iid, type(e).__name__)
    _cache_set(ck, out)
    return out


def _poster_for(item_id: str, item_type: str, which=1):
    """剧集取所属剧集主图，电影取自身。整数 ItemId 也能直接查。"""
    try:
        iid = str(item_id or "")
        if not iid:
            return None
        w = 2 if int(which or 1) == 2 else 1
        if str(item_type) == "Episode":
            det = _item_detail(iid, w)
            sid = det.get("SeriesId")
            if sid:
                return _poster_url(sid, w)
        return _poster_url(iid, w)
    except Exception:
        return None


def _poster_map(items, which=1):
    """批量取「剧集 ItemId → 所属剧 SeriesId」。

    原来 Top10 里每个 Episode 都单开一次 ``/Users/{admin}/Items/{id}``，
    即使 6 路并发也要 1s 以上；Emby 支持 ``/Items?Ids=a,b,c`` 一次拿一批，
    同样的数据一次往返就够。失败时返回空 dict，调用方回退到单片查询。
    """
    w = 2 if int(which or 1) == 2 else 1
    ids = []
    for it in items or []:
        iid = str(it.get("item_id") or "")
        if iid and str(it.get("item_type")) == "Episode":
            ids.append(iid)
    if not ids:
        return {}
    admin = _admin_id(w)
    if not admin:
        return {}
    out = {}
    try:
        res = _api_of(w).get(
            "/Users/%s/Items?Ids=%s&Fields=SeriesId" % (admin, ",".join(ids[:50])),
            timeout=8)
        if res.status_code != 200:
            return {}
        for d in (res.json() or {}).get("Items") or []:
            iid = str(d.get("Id") or "")
            sid = str(d.get("SeriesId") or "")
            if iid and sid:
                out[iid] = sid
    except Exception as e:
        logger.warning("[报表] 批量取剧集海报失败，回退单片: %s", type(e).__name__)
    return out


def _fill_posters(items, which=1):
    """给榜单条目补海报：先批量解析 SeriesId，剩下少量再并发单片补。"""
    w = 2 if int(which or 1) == 2 else 1
    sid_map = _poster_map(items, w)
    for it in items:
        sid = sid_map.get(str(it.get("item_id") or ""))
        if sid:
            it["poster"] = _poster_url(sid, w)

    rest = [it for it in items if "poster" not in it]
    if not rest:
        return
    from concurrent.futures import ThreadPoolExecutor
    try:
        with ThreadPoolExecutor(max_workers=6) as ex:
            posters = list(ex.map(lambda it: _poster_for(it["item_id"], it["item_type"], w), rest))
        for it, url in zip(rest, posters):
            it["poster"] = url
    except Exception as ex_:
        logger.warning("[报表] 海报并发失败: %s", type(ex_).__name__)
        for it in rest:
            it["poster"] = _poster_url(it["item_id"], w)


@router.get("/api/stats/top_content")
def api_top_content(range: str = "7d",
                    start: Optional[str] = None,
                    end: Optional[str] = None,
                    user_id: Optional[str] = None,
                    limit: int = 10,
                    category: str = "all",
                    which: int = 1):
    """热门内容榜：按剧名聚合（电影/剧集分开），带海报与平均时长。"""
    w_src = 2 if int(which or 1) == 2 else 1
    lim = max(1, min(int(limit or 10), 50))
    # 前 50 条一次算好缓存（启动预热固定 limit=50），页面按窗口宽度要不同条数
    # 都命中同一份 —— 原来 limit 进缓存键，预热 10 条、仪表盘要 16 条就冷启动。
    ck = "top:%s:%s:%s:%s:%s:%d" % (range, start, end, user_id, category, w_src)
    with playback_source(w_src):
        data = _swr(ck, lambda: _build_top_content(ck, range, start, end, user_id, 50, category, w_src))
    items = ((data or {}).get("items") or [])[:lim]
    return {"status": "success", "data": {"label": (data or {}).get("label", ""), "items": items}}


def _build_top_content(ck, range, start, end, user_id, limit, category, w_src=1):
    s, e, _ps, label, _b = resolve_range(range, start, end)
    w, p = _where(user_id, s, e)
    if category in ("Movie", "Episode"):
        w += " AND ItemType = '%s'" % category

    rows = _rows(
        f"SELECT ItemName, ItemId, ItemType, COUNT(*) AS c, SUM(PlayDuration) AS d "
        f"FROM PlaybackActivity {w} GROUP BY ItemName, ItemId, ItemType "
        f"ORDER BY c DESC LIMIT 400", p)

    # 按「类型 + 归一化剧名」合并同片多版本 / 多季 / 多集
    # 注意：不能只按原始剧名合并，「诛仙」和「诛仙 第二季」是两个名字、
    # 却是一部剧，不归一就会在榜单里占两格。
    agg: Dict[Any, Dict[str, Any]] = {}
    for r in rows:
        itype = str(r.get("ItemType") or "")
        kind = "movie" if itype == "Movie" else "series"
        raw_name = (str(r.get("ItemName") or "未知内容").strip()
                    if itype == "Movie" else _series_of(r.get("ItemName")))
        keys = (kind, _title_key(raw_name).lower())
        slot = agg.setdefault(keys, {"kind": kind, "name": raw_name,
                                     "plays": 0, "secs": 0, "episodes": 0,
                                     "item_id": str(r.get("ItemId") or ""),
                                     "item_type": itype, "_names": {}})
        cnt = int(_num(r.get("c")))
        slot["plays"] += cnt
        slot["secs"] += int(_num(r.get("d")))
        slot["episodes"] += 1
        slot["_names"][raw_name] = slot["_names"].get(raw_name, 0) + cnt

    for slot in agg.values():
        # 展示名取播放次数最多的那个写法（通常会是最干净的原名）
        names = slot.pop("_names", {})
        if names:
            slot["name"] = sorted(names.items(), key=lambda kv: (-kv[1], len(kv[0])))[0][0]

    items = sorted(agg.values(), key=lambda x: (-x["plays"], -x["secs"]))[:max(1, min(int(limit), 50))]

    _fill_posters(items, w_src)

    for it in items:
        it["avg_secs"] = int(it["secs"] / it["plays"]) if it["plays"] else 0

    data = {"label": label, "items": items}
    _cache_set(ck, data)
    return data


# --------------------------------------------------------------------------
# 单用户分析
# --------------------------------------------------------------------------
@router.get("/api/stats/user_report")
def api_user_report(request: Request, user_id: str,
                    range: str = "30d",
                    start: Optional[str] = None,
                    end: Optional[str] = None,
                    scope: str = "all"):
    """某个用户的个人报表：KPI、趋势、偏好、设备、时段。

    数据范围：普通会员只能看自己的（忽略传入的 user_id / scope）；
    管理员 scope=all 可看任意用户，scope=mine 只看本人。
    """
    is_admin, uid, _uname = _viewer(request)
    src = _member_src(request)
    which = int(src.get("which") or 1)
    self_mode = (not is_admin) or str(scope or "").lower() == "mine"
    if self_mode:
        if not uid and not src.get("uid"):
            from fastapi import HTTPException
            raise HTTPException(status_code=401, detail="请先登录")
        # 普通会员 / 管理员看自己：按当前选中的 Emby 来源取该台的原始用户 ID
        user_id = src.get("uid") or uid
    elif not user_id:
        user_id = src.get("uid") or uid
    if not user_id:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="缺少用户参数")
    ck = "ur:%s:%s:%s:%s:%s" % (user_id, which, range, start, end)
    data = _swr(ck, lambda: _build_user_report(ck, user_id, range, start, end, which))
    return {"status": "success", "data": data}


def _build_user_report(ck, user_id, range, start, end, which=1):
    from app.core.database import playback_source
    with playback_source(which):
        return _build_user_report_inner(ck, user_id, range, start, end, which)


def _build_user_report_inner(ck, user_id, range, start, end, which=1):
    s, e, _ps, label, bucket = resolve_range(range, start, end)
    w, p = _where(user_id, s, e)

    # 原来 8 条 SQL（KPI、趋势、时段、客户端、设备、设备总数、播放方式、榜单）。
    # 现在压到 4 条，并且**并发**发出去 —— 插件能并行处理，实测 4 条并发
    # 0.5s 左右，串行则是 1.7~5.7s（抖动极大）：
    #   1) KPI；2) 按小时分组的查询 —— 顺手折出趋势与 24 小时时段；
    #   3) 客户端 × 播放方式 × 设备 交叉分组 —— 一次喂满三个分布；4) 榜单。
    hour_sql = (f"SELECT substr(DateCreated,1,13) AS k, COUNT(*) AS c, "
                f"SUM(PlayDuration) AS d FROM PlaybackActivity {w} "
                f"GROUP BY substr(DateCreated,1,13) ORDER BY k")
    marg_sql = (f"SELECT ClientName AS k1, PlaybackMethod AS k3, DeviceName AS k4, "
                f"COUNT(*) AS c FROM PlaybackActivity {w} "
                f"GROUP BY ClientName, PlaybackMethod, DeviceName")
    top_sql = (f"SELECT ItemName, ItemId, ItemType, COUNT(*) AS c, SUM(PlayDuration) AS d "
               f"FROM PlaybackActivity {w} GROUP BY ItemName, ItemId, ItemType "
               f"ORDER BY c DESC LIMIT 200")

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=4) as ex:
        f_kpi = ex.submit(_kpis, w, p)
        f_hour = ex.submit(_try_rows, hour_sql, p)
        f_marg = ex.submit(_try_rows, marg_sql, p)
        f_top = ex.submit(_rows, top_sql, p)
        kpi = f_kpi.result()
        hour_rows, _ok_hour = f_hour.result()
        marg, ok = f_marg.result()
        top = f_top.result()

    series_map: Dict[str, Dict[str, int]] = {}
    hours = [0] * 24
    for r in hour_rows:
        k = str(r.get("k") or "")
        if len(k) < 13:
            continue
        cnt = int(_num(r.get("c")))
        sk = k if bucket == "hour" else k[:10]
        slot = series_map.setdefault(sk, {"plays": 0, "secs": 0})
        slot["plays"] += cnt
        slot["secs"] += int(_num(r.get("d")))
        try:
            h = int(k[11:13])
        except (TypeError, ValueError):
            continue
        if 0 <= h < 24:
            hours[h] += cnt

    series_rows = [{"k": k, "plays": v["plays"], "secs": v["secs"]}
                   for k, v in sorted(series_map.items())]

    if ok:
        total = sum(int(_num(r.get("c"))) for r in marg)
        clients = _marginal(marg, "k1", 6)
        methods = _marginal(marg, "k3", 6)
        devices = _device_dist(w, p, 6, total=total,
                               pairs=_pairs_from_merged(marg, "k4", "k1"))
    else:
        # 有播放记录却拿不到分组，说明远端这次执行失败了，退回逐维度查询
        clients = _dist(w, p, "ClientName", 6)
        methods = _dist(w, p, "PlaybackMethod", 6)
        devices = _device_dist(w, p, 6)

    method_names = {
        "DirectPlay": "直接播放", "DirectStream": "直接流式",
        "Transcode": "转码", "Transcoding": "转码",
    }
    for row in methods:
        row["name"] = method_names.get(row["name"], row["name"])

    agg: Dict[Any, Dict[str, Any]] = {}
    for r in top:
        itype = str(r.get("ItemType") or "")
        kind = "movie" if itype == "Movie" else "series"
        raw_name = (str(r.get("ItemName") or "未知内容").strip()
                    if itype == "Movie" else _series_of(r.get("ItemName")))
        k2 = (kind, _title_key(raw_name).lower())
        slot = agg.setdefault(k2, {"kind": kind, "name": raw_name, "plays": 0, "secs": 0,
                                   "item_id": str(r.get("ItemId") or ""), "item_type": itype,
                                   "_names": {}})
        cnt = int(_num(r.get("c")))
        slot["plays"] += cnt
        slot["secs"] += int(_num(r.get("d")))
        slot["_names"][raw_name] = slot["_names"].get(raw_name, 0) + cnt

    for slot in agg.values():
        names = slot.pop("_names", {})
        if names:
            slot["name"] = sorted(names.items(), key=lambda kv: (-kv[1], len(kv[0])))[0][0]
    favorites = sorted(agg.values(), key=lambda x: (-x["plays"], -x["secs"]))[:12]

    # 海报：12 个剧集原来各开一次上游请求，改成批量解析 SeriesId
    _fill_posters(favorites, which)

    data = {
        "user_id": user_id,
        "label": label,
        "bucket": bucket,
        "kpi": kpi,
        "series": series_rows,
        "clients": clients,
        "devices": devices,
        "methods": methods,
        "favorites": favorites,
        "hours": hours,
    }
    _cache_set(ck, data)
    return data


# --------------------------------------------------------------------------
# 用户排行（播放报表页主体：谁在看、看多久、什么时候看）
# --------------------------------------------------------------------------
def _profile_pairs(where, params):
    """全量口径的「用户 × 客户端 × 设备」次数。仅在合并查询失败时兜底。"""
    return _rows(
        f"SELECT UserId AS uid, ClientName AS c, DeviceName AS d, COUNT(*) AS n "
        f"FROM PlaybackActivity {where} GROUP BY UserId, ClientName, DeviceName "
        f"ORDER BY n DESC", params)


def _pick_client_device(pair_rows):
    """从 (用户, 客户端, 设备, 次数) 里挑出每个用户最常用的客户端与设备。

    与旧口径一致：按次数降序取第一条；客户端和设备各自独立挑
    （某条记录客户端为空不影响它贡献设备）。次数相同时用名字做稳定排序，
    避免 SQL 侧顺序不确定导致同一份数据每次算出来的值不一样。
    """
    cli, dev = {}, {}
    best_c, best_d = {}, {}
    for r in pair_rows:
        u = str(r.get("uid") or "")
        if not u:
            continue
        n = int(_num(r.get("n")))
        c = str(r.get("c") or "").strip()
        d = str(r.get("d") or "").strip()
        if c:
            cur = best_c.get(u)
            if cur is None or n > cur[0] or (n == cur[0] and c < cur[1]):
                best_c[u] = (n, c)
        if d:
            cur = best_d.get(u)
            if cur is None or n > cur[0] or (n == cur[0] and d < cur[1]):
                best_d[u] = (n, d)
    for u, (_n, c) in best_c.items():
        cli[u] = c
    for u, (_n, d) in best_d.items():
        dev[u] = d
    return cli, dev


def _rank_profile(uids, where, params):
    """Top-N 用户的客户端/设备偏好 + 24 小时分布。

    旧实现用两条聚合查询扫全表（1.6s + 0.7s）算出**所有**用户的画像，
    而榜单只展示 Top-N。改成一条查询、且限定 UserId IN (...)：远端插件
    少一次往返、回传行数从 1000+ 降到几百。合并失败就退回原两条查询。
    """
    cli, dev, hours = {}, {}, {}
    if not uids:
        return cli, dev, hours

    inlist = ",".join(["?"] * len(uids))
    ok = True
    try:
        rows = query_db(
            f"SELECT UserId AS uid, ClientName AS c, DeviceName AS d, "
            f"substr(DateCreated,12,2) AS h, COUNT(*) AS n "
            f"FROM PlaybackActivity {where} AND UserId IN ({inlist}) "
            f"GROUP BY UserId, ClientName, DeviceName, substr(DateCreated,12,2)",
            tuple(params) + tuple(uids)) or []
    except Exception as e:
        logger.warning("[报表] 用户画像合并查询失败，回退逐项: %s", type(e).__name__)
        rows, ok = [], False

    pair_n: Dict[Any, int] = {}
    for r in rows:
        u = str(r.get("uid") or "")
        if not u:
            continue
        try:
            h = int(str(r.get("h") or 0))
        except (TypeError, ValueError):
            h = -1
        n = int(_num(r.get("n")))
        key = (u, str(r.get("c") or "").strip(), str(r.get("d") or "").strip())
        pair_n[key] = pair_n.get(key, 0) + n
        if 0 <= h < 24:
            hours.setdefault(u, [0] * 24)[h] += n

    if not ok or not rows:
        # 远端拒绝长 IN 列表、查询出错、或静默返回 0 行时，退回原来的全量两条查询。
        # （插件对不认识的语法是「静默返回 0 行」，所以这里不能只看有没有异常）
        cli, dev = _pick_client_device(_profile_pairs(where, params))
        hrows = _rows(
            f"SELECT UserId AS uid, substr(DateCreated,12,2) AS h, COUNT(*) AS n "
            f"FROM PlaybackActivity {where} GROUP BY UserId, substr(DateCreated,12,2)", params)
        hours = {}
        for r in hrows:
            u = str(r.get("uid") or "")
            try:
                h = int(str(r.get("h") or 0))
            except (TypeError, ValueError):
                continue
            if u and 0 <= h < 24:
                hours.setdefault(u, [0] * 24)[h] += int(_num(r.get("n")))
        return cli, dev, hours

    flat = [{"uid": u, "c": c, "d": d, "n": n} for (u, c, d), n in pair_n.items()]
    cli, dev = _pick_client_device(flat)
    return cli, dev, hours


@router.get("/api/stats/user_rank")
def api_user_rank(request: Request, range: str = "7d",
                  start: Optional[str] = None,
                  end: Optional[str] = None,
                  limit: int = 30,
                  scope: str = "all"):
    """按用户聚合：时长 / 次数 / 内容数 / 活跃天数 / 最近一次，附 24 小时分布。

    数据范围：普通会员永远只返回本人（忽略 scope）；
    管理员 scope=all（默认）看全站，scope=mine 只看本人。
    """
    is_admin, uid, _uname = _viewer(request)
    src = _member_src(request)
    which = int(src.get("which") or 1)
    view_all = is_admin and str(scope or "").lower() != "mine"
    if (not view_all) and not uid and not src.get("uid"):
        from fastapi import HTTPException
        raise HTTPException(status_code=401, detail="请先登录")
    limit = max(1, min(200, int(limit or 30)))
    self_uid = src.get("uid") or uid
    ck = "urank:%s:%s:%s:%s:%s:%s" % (range, start, end, limit, "all" if view_all else self_uid, which)
    data = _swr(ck, lambda: _build_user_rank(ck, range, start, end, limit,
                                             None if view_all else self_uid, _uname, which))
    return {"status": "success", "data": data}


def _build_user_rank(ck, range, start, end, limit, user_id=None, user_name="", which=1):
    from app.core.database import playback_source
    with playback_source(which):
        return _build_user_rank_inner(ck, range, start, end, limit, user_id, user_name)


def _build_user_rank_inner(ck, range, start, end, limit, user_id=None, user_name=""):
    s, e, _ps, label, bucket = resolve_range(range, start, end)
    w, p = _where(user_id, s, e)
    params = tuple(p)

    rows = _rows(
        f"SELECT UserId AS uid, COUNT(*) AS plays, SUM(PlayDuration) AS secs, "
        f"COUNT(DISTINCT ItemId) AS items, "
        f"COUNT(DISTINCT substr(DateCreated,1,10)) AS days, "
        f"MAX(DateCreated) AS last "
        f"FROM PlaybackActivity {w} GROUP BY UserId ORDER BY secs DESC LIMIT ?",
        params + (limit,))

    total = _one(
        f"SELECT COUNT(DISTINCT UserId) AS users, COUNT(*) AS plays, "
        f"COUNT(DISTINCT ItemId) AS items, "
        f"SUM(PlayDuration) AS secs FROM PlaybackActivity {w}", params)

    # 画像只需算上榜的人，不必为 500+ 个用户各算一遍
    uids = [str(r.get("uid") or "") for r in rows if r.get("uid")]
    cli, dev, hours = _rank_profile(uids, w, params)

    names = _user_name_map() if user_id is None else {str(user_id): (user_name or str(user_id))}
    users = []
    for r in rows:
        u = str(r.get("uid") or "")
        secs = int(_num(r.get("secs")))
        plays = int(_num(r.get("plays")))
        users.append({
            "id": u,
            "name": names.get(u) or (u[:8] if u else "未知"),
            "plays": plays,
            "secs": secs,
            "avg_secs": int(secs / plays) if plays else 0,
            "items": int(_num(r.get("items"))),
            "days": int(_num(r.get("days"))),
            "last": str(r.get("last") or ""),
            "client": cli.get(u, ""),
            "device": dev.get(u, ""),
            "hours": hours.get(u) or [0] * 24,
        })

    data = {
        "label": label,
        "bucket": bucket,
        "total": {
            "users": int(_num(total.get("users"))),
            "plays": int(_num(total.get("plays"))),
            "items": int(_num(total.get("items"))),
            "secs": int(_num(total.get("secs"))),
        },
        "users": users,
    }
    _cache_set(ck, data)
    return data


# --------------------------------------------------------------------------
# 用户名映射（远端播放表没有 UserName 字段）
# --------------------------------------------------------------------------
def _user_name_map():
    """UserId → 用户名。走全站共享的用户缓存，不和用户管理页各拉一份 /Users。"""
    try:
        return users_cache.get_name_map()
    except Exception as e:
        logger.warning("[报表] 取用户列表失败: %s", type(e).__name__)
        return {}


# --------------------------------------------------------------------------
# 导出 CSV
# --------------------------------------------------------------------------
@router.get("/api/stats/export.csv")
def api_export_csv(request: Request,
                   range: str = "7d",
                   start: Optional[str] = None,
                   end: Optional[str] = None,
                   user_id: Optional[str] = None,
                   limit: int = 5000,
                   scope: str = "all"):
    """导出明细。UTF-8 BOM，Excel 直接打开不乱码。

    注意：远端插件表**没有 UserName 字段**，而且带不存在字段的查询会静默
    返回 0 行（不报错），所以用户名必须从 Emby /Users 映射补。
    数据范围：会员只能导出本人明细（忽略前端传入的 user_id / scope）；
    管理员 scope=all 可按 user_id 导出或导出全站，scope=mine 只导出本人。
    """
    is_admin, uid, _uname = _viewer(request)
    src = _member_src(request)
    which = int(src.get("which") or 1)
    if (not is_admin) or str(scope or "").lower() == "mine":
        if not uid and not src.get("uid"):
            from fastapi import HTTPException
            raise HTTPException(status_code=401, detail="请先登录")
        user_id = src.get("uid") or uid
    s, e, _ps, label, _b = resolve_range(range, start, end)
    w, p = _where(user_id, s, e)
    from app.core.database import playback_source
    with playback_source(which):
        rows = _rows(
            f"SELECT DateCreated, UserId, ItemName, ItemType, PlayDuration, "
            f"ClientName, DeviceName, PlaybackMethod FROM PlaybackActivity {w} "
            f"ORDER BY DateCreated DESC LIMIT {max(1, min(int(limit), 20000))}", p)

    names = _member_name_map(which)

    def cell(v):
        txt = "" if v is None else str(v)
        if any(ch in txt for ch in (',', '"', '\n', '\r')):
            return '"' + txt.replace('"', '""') + '"'
        return txt

    header = ["时间", "用户名", "用户ID", "内容", "类型", "播放时长(秒)", "客户端", "设备", "播放方式"]
    lines = [",".join(header)]
    for r in rows:
        uid = str(r.get("UserId") or "")
        lines.append(",".join(cell(v) for v in (
            r.get("DateCreated"),
            names.get(uid, ""),
            uid,
            r.get("ItemName"),
            r.get("ItemType"),
            r.get("PlayDuration"),
            r.get("ClientName"),
            r.get("DeviceName"),
            r.get("PlaybackMethod"),
        )))

    body = "\ufeff" + "\n".join(lines)
    fname = "playback_%s_%s.csv" % (s.strftime("%Y%m%d%H%M"), e.strftime("%Y%m%d%H%M"))
    return PlainTextResponse(
        content=body,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="%s"' % fname},
    )


# --------------------------------------------------------------------------
# 正在播放（实时会话，给仪表盘卡片用）
# --------------------------------------------------------------------------
def _ticks_to_sec(t):
    try:
        return int(float(t or 0) / 10000000)
    except (TypeError, ValueError):
        return 0


# 面板 15s 轮询一次「正在播放」，所以给 5s 的极短缓存：
# 命中即返回，过期先给旧值再后台刷新，谁也不必卡在上游 3s 的等待上。
_LIVE_TTL = 5.0
_LIVE_STALE = 45.0
_LIVE_KEY = "live:sessions"
_LIVE_RAW_KEY = "live:raw"


def _live_raw_key(which: int = 1) -> str:
    return _LIVE_RAW_KEY if int(which or 1) == 1 else "%s:%d" % (_LIVE_RAW_KEY, int(which))


def _fetch_raw_sessions(which: int = 1):
    """抓一次上游 /Sessions 原始列表；上游不可用返回 None。

    这台服的 /Sessions 会把历史上连过的客户端全吐出来（实测 586 条 / 470KB /
    2.4~3.8s），而面板只用其中正在播放的几条。先按活跃时间过滤（同样 4 条 /
    25KB / 0.4s），过滤请求失败再退回全量，宁可慢不丢数据。
    """
    api = media_api
    try:
        from app.core import emby_multi as _em
        api = _em.adapter_of(2) if int(which) == 2 else media_api
    except Exception:
        api = media_api
    res = None
    try:
        res = api.get("/Sessions?ActiveWithinSeconds=3600", timeout=6)
        if res.status_code != 200:
            res = None
    except Exception as e:
        logger.warning("[报表] 实时会话过滤查询失败，改全量: %s", type(e).__name__)
        res = None
    if res is None:
        try:
            res = api.get("/Sessions", timeout=6)
        except Exception as e:
            logger.warning("[报表] 实时会话全量查询失败: %s", type(e).__name__)
            return None
    if res.status_code != 200:
        return None
    try:
        return res.json() or []
    except Exception:
        return None


def _build_raw_sessions(which: int = 1):
    raw = _fetch_raw_sessions(which)
    if raw is not None:
        _cache_set(_live_raw_key(which), raw)
    return raw


def _raw_sessions(which: int = 1):
    """共享的原始会话列表：右上热播浮窗 /api/stats/live、首页 live_now、
    /api/stats/live_sessions 三处读同一份上游抓取缓存（5s TTL / 45s stale）。

    之前浮窗和左卡各自抓各自的、各自过期，一边失败一边成功时同一时刻会出现
    「右边 3 路、左边 0 路」；共用一份 raw 后数字只可能同时变。
    """
    return _swr(_live_raw_key(which), lambda: _build_raw_sessions(which),
                ttl=_LIVE_TTL, stale=_LIVE_STALE)


def _fetch_live_sessions(which: int = 1):
    """把原始会话列表转成面板结构；上游不可用时返回 None。

    上游抓取走 ``_raw_sessions`` 共享缓存（与右上热播浮窗同一份 raw），
    避免两套缓存各自过期导致同一时刻两处路数不一致。

    which：取哪一台 Emby 的会话（仪表盘按来源切换时要分开取）。
    """
    out = []
    try:
        raw = _raw_sessions(which)
        if raw is None:
            return None
        for s in raw:
            item = s.get("NowPlayingItem")
            if not item:
                continue
            ps = s.get("PlayState") or {}
            ti = s.get("TranscodingInfo") or {}

            # 剧集取剧集主图，别用单集截图
            img_id = item.get("SeriesId") or item.get("ParentId") or item.get("Id")
            poster = None
            if img_id:
                poster = "/api/proxy/smart_image?item_id=%s&type=Primary" % img_id
                if int(which) == 2:
                    poster += "&which=2"

            total = _ticks_to_sec(item.get("RunTimeTicks"))
            pos = _ticks_to_sec(ps.get("PositionTicks"))
            pct = round(pos / total * 100, 1) if total > 0 else 0

            name = item.get("Name") or "未知内容"
            series = item.get("SeriesName") or ""
            title = ("%s · %s" % (series, name)) if series else name

            # 分辨率：优先转码输出，其次原片
            height = ti.get("Height") or item.get("Height") or 0
            width = ti.get("Width") or item.get("Width") or 0
            if height >= 2000:
                quality = "4K"
            elif height >= 1000:
                quality = "1080p"
            elif height >= 700:
                quality = "720p"
            elif height:
                quality = "%dp" % height
            else:
                quality = ""

            bitrate = ti.get("Bitrate") or item.get("Bitrate") or 0
            method = ps.get("PlayMethod") or ""
            method_cn = {"DirectPlay": "直接播放", "DirectStream": "直接流式",
                         "Transcode": "转码"}.get(method, method)

            out.append({
                "session_id": s.get("Id"),
                "user": s.get("UserName") or "未知用户",
                "client": s.get("Client") or "",
                "device": s.get("DeviceName") or "",
                "title": title,
                "series": series,
                "episode": name,
                "poster": poster,
                "item_id": item.get("Id"),
                "position": pos,
                "duration": total,
                "percent": min(100.0, max(0.0, pct)),
                "paused": bool(ps.get("IsPaused")),
                "method": method_cn,
                "quality": quality,
                "width": width,
                "height": height,
                "bitrate_mbps": round(float(bitrate) / 1000000, 1) if bitrate else 0,
            })
    except Exception as e:
        logger.warning("[报表] 取实时会话失败: %s", type(e).__name__)
        return None

    out.sort(key=lambda x: -x["percent"])
    return out


def _build_live_sessions(which: int = 1):
    key = _LIVE_KEY if int(which) == 1 else "%s:%d" % (_LIVE_KEY, int(which))
    data = _fetch_live_sessions(which)
    if data is not None:
        _cache_set(key, data)
        return data
    # 上游这一轮挂了：给旧值，别让卡片突然变空
    old, _age = _cache_peek(key)
    return old or []


@router.get("/api/stats/live_sessions")
def api_live_sessions(which: int = 1):
    """精简版实时会话：谁在看什么、进度、分辨率、码率、播放方式。

    which：按台取（1=常规，2=追新），仪表盘切换来源时用。
    """
    w = 2 if int(which or 1) == 2 else 1
    key = _LIVE_KEY if w == 1 else "%s:%d" % (_LIVE_KEY, w)
    data = _swr(key, lambda: _build_live_sessions(w), ttl=_LIVE_TTL, stale=_LIVE_STALE)
    # 顺手记一下当天并发峰值（首页 NOW PLAYING 卡片用）
    try:
        from app.services import home_summary
        home_summary.note_live_peak(w, len(data))
    except Exception:
        pass
    return {"status": "success", "data": data, "count": len(data), "which": w}


# --------------------------------------------------------------------------
# 播放器请求频率
# --------------------------------------------------------------------------
# 口径说明：PlaybackActivity 里每条记录 = 播放器向 Emby 上报的一次播放请求
# （点开一集/一部片，客户端 POST /Sessions/Playing）。插件只记播放类请求，
# 不记图片/搜索这类噪音，所以这个数正好是「播放器要了几次流」。
# 频率统一换算成「次/小时」，不同时间窗才能横向比较。
_RF_STEP_MIN = {"24h": 10, "7d": 60, "30d": 1440, "90d": 1440}

# 高频道阈值：按「单小时峰值」判，不用窗口平均值——
# 24h 里有人一小时点了 25 次，平均下来只有 1 次/时，用均值会全部漏掉。
_RF_HOT_HOUR = 6    # 单小时 6 次以上算偏高
_RF_BAD_HOUR = 12   # 单小时 12 次以上基本是脚本/共享
# 同账号同条目重复请求的嫌疑线
_RF_REPEAT = 3


def _rf_mask_ip(ip) -> str:
    """IP 打码：管理页会被人围观，只留前两段，完整值放 title。"""
    ip = str(ip or "").strip()
    if not ip:
        return "—"
    if ":" in ip:
        return ip[:12] + "…"
    parts = ip.split(".")
    if len(parts) == 4:
        return "%s.%s.*.*" % (parts[0], parts[1])
    return ip


def _rf_int(v) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def _rf_series(rows, s: datetime.datetime, e: datetime.datetime, step_min: int):
    """把分钟桶聚合成固定步长的连续序列，空桶补 0，避免折线断掉。"""
    step = max(1, int(step_min))
    span_min = max(1, int((e - s).total_seconds() // 60) + step)
    n = span_min // step + 1
    # 对齐到步长边界
    base = s.replace(second=0, microsecond=0)
    base = base - datetime.timedelta(minutes=(base.minute % step))

    buckets = [0] * n
    for r in rows:
        raw = str(r.get("k") or "")
        try:
            dt = datetime.datetime.strptime(raw[:16], "%Y-%m-%d %H:%M")
        except ValueError:
            continue
        idx = int((dt - base).total_seconds() // 60 // step)
        if 0 <= idx < n:
            buckets[idx] += _rf_int(r.get("c"))

    labels = []
    for i in range(n):
        t = base + datetime.timedelta(minutes=step * i)
        if step >= 1440:
            labels.append(t.strftime("%m-%d"))
        elif step >= 60:
            labels.append(t.strftime("%H:00") if step == 60 else t.strftime("%m-%d %H:%M"))
        else:
            labels.append(t.strftime("%H:%M"))
    return labels, buckets, step


@router.get("/api/reqfreq/overview")
def api_reqfreq_overview(range: str = "24h",
                         start: Optional[str] = None,
                         end: Optional[str] = None):
    """播放器请求频率总览：密度趋势 + 客户端/账号排行 + 异常线索。"""
    ck = "reqfreq:%s:%s:%s" % (range, start, end)
    if threading.current_thread().name != "rf-warm":
        _RF_LAST_HIT[0] = time.time()
        _rf_warm_start()
    cached = _cache_get(ck)
    if cached:
        return {"status": "success", "data": cached}

    s, e, _ps, label, bucket = resolve_range(range, start, end)
    w, p = _where(None, s, e)
    params = tuple(p)
    span_h = max(0.1, (e - s).total_seconds() / 3600.0)

    step_min = _RF_STEP_MIN.get(range)
    if not step_min:
        step_min = 10 if span_h <= 48 else 60

    # 序列按分钟取（24h 最多 1440 行），其余按小时/天，Python 再合并
    sql_series_key = "substr(DateCreated,1,16)" if step_min < 60 else (
        "substr(DateCreated,1,13)" if step_min < 1440 else "substr(DateCreated,1,10)")

    sqls = {
        "kpi": (f"SELECT COUNT(*) AS reqs, COUNT(DISTINCT ClientName) AS clients, "
                f"COUNT(DISTINCT UserId) AS users, COUNT(DISTINCT RemoteAddress) AS ips, "
                f"COUNT(DISTINCT substr(DateCreated,1,16)) AS amins "
                f"FROM PlaybackActivity {w}"),
        "top_min": (f"SELECT substr(DateCreated,1,16) AS m, COUNT(*) AS c "
                    f"FROM PlaybackActivity {w} GROUP BY substr(DateCreated,1,16) "
                    f"ORDER BY c DESC, m DESC LIMIT 10"),
        "series": (f"SELECT {sql_series_key} AS k, COUNT(*) AS c "
                   f"FROM PlaybackActivity {w} GROUP BY {sql_series_key}"),
        "clients": (f"SELECT ClientName AS n, COUNT(*) AS c, "
                    f"COUNT(DISTINCT UserId) AS u, COUNT(DISTINCT DeviceName) AS d "
                    f"FROM PlaybackActivity {w} GROUP BY ClientName "
                    f"ORDER BY c DESC LIMIT 12"),
        "users": (f"SELECT UserId AS uid, COUNT(*) AS c, "
                  f"COUNT(DISTINCT DeviceName) AS d, "
                  f"COUNT(DISTINCT RemoteAddress) AS ips, MAX(DateCreated) AS last "
                  f"FROM PlaybackActivity {w} GROUP BY UserId "
                  f"ORDER BY c DESC LIMIT 20"),
        "peak_hour": (f"SELECT uid, MAX(c) AS mx FROM ("
                      f"SELECT UserId AS uid, substr(DateCreated,1,13) AS h, COUNT(*) AS c "
                      f"FROM PlaybackActivity {w} GROUP BY UserId, substr(DateCreated,1,13)"
                      f") GROUP BY uid ORDER BY mx DESC LIMIT 12"),
        "multi_ip": (f"SELECT UserId AS uid, COUNT(DISTINCT RemoteAddress) AS ips, "
                     f"COUNT(*) AS c FROM PlaybackActivity {w} GROUP BY UserId "
                     f"HAVING COUNT(DISTINCT RemoteAddress) >= 3 "
                     f"ORDER BY COUNT(DISTINCT RemoteAddress) DESC LIMIT 10"),
        "repeat": (f"SELECT UserId AS uid, ItemName AS item, COUNT(*) AS c, "
                   f"MAX(DateCreated) AS last FROM PlaybackActivity {w} "
                   f"GROUP BY UserId, ItemName HAVING COUNT(*) >= {_RF_REPEAT} "
                   f"ORDER BY COUNT(*) DESC LIMIT 10"),
        "recent": (f"SELECT DateCreated AS t, UserId AS uid, ClientName AS cl, "
                   f"DeviceName AS dv, ItemName AS it, RemoteAddress AS ip "
                   f"FROM PlaybackActivity {w} ORDER BY DateCreated DESC LIMIT 20"),
    }

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {k: ex.submit(_rows, q, params) for k, q in sqls.items()}
        res = {}
        for k, f in futs.items():
            try:
                res[k] = f.result() or []
            except Exception:
                res[k] = []

    kpi_row = (res.get("kpi") or [{}])[0] or {}
    reqs = _rf_int(kpi_row.get("reqs"))
    top_min_rows = res.get("top_min") or []
    peak_row = (top_min_rows or [{}])[0] or {}
    peak_at = str(peak_row.get("m") or "")
    peak_val = _rf_int(peak_row.get("c"))

    # ---- 频率口径：按「分钟」统计 ----
    amins = _rf_int(kpi_row.get("amins")) or 0
    avg_rpm = round(reqs / amins, 1) if amins else 0.0
    top_minutes = [{"t": str(r.get("m") or "")[:16], "c": _rf_int(r.get("c"))}
                   for r in top_min_rows if r.get("m")]
    if avg_rpm < 5:
        freq_level = "ok"
    elif avg_rpm < 10:
        freq_level = "warn"
    else:
        freq_level = "bad"
    if peak_val < 10:
        peak_level = "ok"
    elif peak_val < 20:
        peak_level = "warn"
    else:
        peak_level = "bad"

    # 平均间隔：窗口时长 / 请求数
    avg_gap = int(span_h * 3600 / reqs) if reqs else 0

    labels, values, step = _rf_series(res.get("series") or [], s, e, step_min)

    names = _user_name_map()

    def _uname(uid):
        uid = str(uid or "")
        return names.get(uid) or (uid[:8] if uid else "未知")

    clients = []
    total_c = reqs or 1
    for r in (res.get("clients") or []):
        c = _rf_int(r.get("c"))
        clients.append({
            "name": str(r.get("n") or "未知客户端"),
            "reqs": c,
            "users": _rf_int(r.get("u")),
            "devs": _rf_int(r.get("d")),
            "rph": round(c / span_h, 2),
            "share": round(c * 100.0 / total_c, 1),
        })

    # 每用户单小时峰值：判断「刷」比均值准得多
    peak_map = {}
    for r in (res.get("peak_hour") or []):
        peak_map[str(r.get("uid") or "")] = _rf_int(r.get("mx"))

    users = []
    for r in (res.get("users") or []):
        c = _rf_int(r.get("c"))
        uid = str(r.get("uid") or "")
        users.append({
            "uid": uid,
            "name": _uname(uid),
            "reqs": c,
            "devs": _rf_int(r.get("d")),
            "ips": _rf_int(r.get("ips")),
            "last": str(r.get("last") or "")[:19],
            "rph": round(c / span_h, 2),
            "peak": peak_map.get(uid, 0),
        })

    hot = []
    for r in (res.get("peak_hour") or []):
        mx = _rf_int(r.get("mx"))
        if mx < _RF_HOT_HOUR:
            continue
        hot.append({
            "name": _uname(r.get("uid")),
            "peak": mx,
            "level": "bad" if mx >= _RF_BAD_HOUR else "warn",
        })
    hot = hot[:8]

    multi_ip = []
    for r in (res.get("multi_ip") or []):
        multi_ip.append({
            "name": _uname(r.get("uid")),
            "ips": _rf_int(r.get("ips")),
            "reqs": _rf_int(r.get("c")),
        })

    repeat = []
    for r in (res.get("repeat") or []):
        repeat.append({
            "name": _uname(r.get("uid")),
            "item": str(r.get("item") or "")[:42],
            "times": _rf_int(r.get("c")),
            "last": str(r.get("last") or "")[:19],
        })

    recent = []
    for r in (res.get("recent") or []):
        ip = str(r.get("ip") or "")
        recent.append({
            "t": str(r.get("t") or "")[:19],
            "name": _uname(r.get("uid")),
            "client": str(r.get("cl") or "—"),
            "device": str(r.get("dv") or "—"),
            "item": str(r.get("it") or "")[:46],
            "ip": _rf_mask_ip(ip),
            "ip_full": ip,
        })

    data = {
        "label": label,
        "span_hours": round(span_h, 1),
        "kpi": {
            "reqs": reqs,
            "clients": _rf_int(kpi_row.get("clients")),
            "users": _rf_int(kpi_row.get("users")),
            "ips": _rf_int(kpi_row.get("ips")),
            "peak_rpm": peak_val,
            "peak_at": peak_at[11:16] if len(peak_at) >= 16 else "",
            "avg_gap": avg_gap,
            "rph": round(reqs / span_h, 2),
        },
        "permin": {
            "total": reqs,
            "active_min": amins,
            "avg": avg_rpm,
            "peak": peak_val,
            "peak_at": peak_at[:16],
            "level": freq_level,
            "peak_level": peak_level,
            "top": top_minutes,
        },
        "series": {"labels": labels, "values": values, "step_min": step},
        "clients": clients,
        "users": users,
        "anomalies": {"hot": hot, "multi_ip": multi_ip, "repeat": repeat},
        "recent": recent,
    }
    _cache_set(ck, data)
    return {"status": "success", "data": data}


# ==========================================================================
# HTTP 请求频率（数据来自 Emby 访问日志 embyserver.txt，由采集器上报）
# 与上面的 PlaybackActivity 不同：这里数的是播放器真正打到服务器上的请求，
# 一次播放会产生几百上千次（切片、封面、进度上报），才是服务器负载来源。
# ==========================================================================
_REQ_HTTP_READY = False
_REQ_HTTP_PURGE_AT = [0.0]
_REQ_HTTP_KEEP_DAYS = 7


def _req_http_init():
    global _REQ_HTTP_READY
    if _REQ_HTTP_READY:
        return
    try:
        query_db("CREATE TABLE IF NOT EXISTS req_http_min ("
                 "minute TEXT NOT NULL, ua TEXT NOT NULL, cls TEXT NOT NULL, "
                 "cnt INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (minute, ua, cls))")
        query_db("CREATE INDEX IF NOT EXISTS idx_req_http_min "
                 "ON req_http_min(minute)")
        _REQ_HTTP_READY = True
    except Exception as e:
        logger.warning("[请求频率] 建表失败: %s | %s", type(e).__name__, str(e)[:120])


_EVT_SECRET = re.compile(r"(api_key|api_?token|X-Emby-Token|access_token)=([^&,\s]+)",
                         re.I)


def _evt_clean(path) -> str:
    """异常明细里的 URL 打码：Emby 日志的请求行带 api_key 明文，
    采集器已打一遍，服务端再打一遍——任何一路漏了都会把管理员密钥写进库。"""
    p = _EVT_SECRET.sub(lambda m: m.group(1) + "=***", str(path or ""))
    return p[:300]


@router.post("/api/reqfreq/ingest")
async def api_reqfreq_ingest(request: Request):
    """采集器上报入口：{rows:[{m:'YYYY-MM-DD HH:MM', ua:'...', cls:'...', c:12}]}"""
    tok = request.headers.get("x-ingest-token") or ""
    expect = cfg.get("req_ingest_token") or ""
    if not expect or tok != expect:
        return {"status": "error", "message": "token 无效"}

    try:
        body = await request.json()
    except Exception:
        return {"status": "error", "message": "body 不是合法 JSON"}

    rows = body.get("rows") or []
    evts = body.get("evt") or []
    ups = body.get("up") or []
    node = body.get("node") or {}
    if not rows and not node and not evts and not ups:
        return {"status": "success", "data": {"saved": 0}}

    _req_http_init()
    _req2_init()
    import sqlite3
    from app.core.config import DB_PATH as _DBP

    payload = []
    payload2 = []
    for r in rows:
        m = str(r.get("m") or "")[:16]
        if len(m) < 16:
            continue
        try:
            c = int(r.get("c") or 0)
        except Exception:
            continue
        if c <= 0:
            continue
        ua = str(r.get("ua") or "未知")[:64]
        cls = str(r.get("cls") or "其他")[:24]
        payload.append((m, ua, cls, c))
        # 旧格式没有 act，用 UA 兜底归因，保证历史与新旧采集器混跑时不断档
        act = str(r.get("act") or "") or ("i:" + ua)
        # uid 是「账号」的唯一键，un 只是显示名：同名不同人、改名、已删账号
        # 这三种情况只有 uid 能区分。采集器没给时，从 u: 前缀的 actor 反推，
        # 保证历史聚合行与新增行口径一致。
        uid = str(r.get("uid") or "")
        if not uid and act.startswith("u:"):
            uid = act[2:]
        payload2.append((
            m, act[:64], ua, str(r.get("ver") or "")[:20], cls, c,
            int(r.get("ms") or 0), int(r.get("mx") or 0),
            int(r.get("slow") or 0), int(r.get("err") or 0),
            str(r.get("un") or "")[:32], str(r.get("isrc") or "")[:8],
            uid[:40]))

    evt_payload = []
    for e in evts[:400]:
        m = str(e.get("ts") or "")[:16]
        if len(m) < 16:
            continue
        e_act = str(e.get("act") or "x:none")
        e_uid = str(e.get("uid") or "")
        if not e_uid and e_act.startswith("u:"):
            e_uid = e_act[2:]
        evt_payload.append((
            str(e.get("ts") or "")[:19], m, e_act[:64],
            str(e.get("ua") or "")[:64], str(e.get("ver") or "")[:20],
            str(e.get("un") or "")[:32], str(e.get("isrc") or "")[:8],
            str(e.get("cls") or "")[:24], _evt_clean(e.get("path")),
            str(e.get("iid") or "")[:40], int(e.get("ms") or 0),
            int(e.get("code") or 0), e_uid[:40]))

    up_payload = []
    for u in ups[:200]:
        m = str(u.get("m") or "")[:16]
        host = str(u.get("host") or "")[:80].strip().lower()
        if len(m) < 16 or not host:
            continue
        try:
            cnt = int(u.get("c") or 0)
        except Exception:
            continue
        if cnt <= 0:
            continue
        up_payload.append((m, host, str(u.get("kind") or "")[:12], cnt,
                           int(u.get("ms") or 0)))

    node_row = None
    nm = str(node.get("m") or "")[:16]
    if len(nm) == 16:
        node_row = (nm, float(node.get("load1") or 0),
                    float(node.get("cpu") or 0), float(node.get("iowait") or 0),
                    float(node.get("mem") or 0), float(node.get("rx") or 0),
                    float(node.get("tx") or 0), int(node.get("ncpu") or 0))

    saved = 0
    try:
        conn = sqlite3.connect(_DBP, timeout=20)
        cur = conn.cursor()
        if payload:
            cur.executemany(
                "INSERT INTO req_http_min(minute,ua,cls,cnt) VALUES(?,?,?,?) "
                "ON CONFLICT(minute,ua,cls) DO UPDATE SET cnt = cnt + excluded.cnt",
                payload)
        if payload2:
            cur.executemany(
                "INSERT INTO req_min(minute,actor,ua,ver,cls,cnt,ms_sum,ms_max,"
                "slow_cnt,err_cnt,un,isrc,uid) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(minute,actor,cls) DO UPDATE SET "
                "cnt = cnt + excluded.cnt, ms_sum = ms_sum + excluded.ms_sum, "
                "ms_max = MAX(ms_max, excluded.ms_max), "
                "slow_cnt = slow_cnt + excluded.slow_cnt, "
                "err_cnt = err_cnt + excluded.err_cnt, "
                # 空值不覆盖：同一分钟同一 actor 的多行里，只要有一行认出了
                # 账号名/播放器，就该保留下来，不能被后来的空值冲掉。
                "un = CASE WHEN excluded.un != '' THEN excluded.un ELSE un END, "
                "isrc = CASE WHEN excluded.isrc != '' THEN excluded.isrc ELSE isrc END, "
                "uid = CASE WHEN excluded.uid != '' THEN excluded.uid ELSE uid END, "
                "ua = CASE WHEN excluded.ua NOT IN ('','未知') THEN excluded.ua ELSE ua END, "
                "ver = CASE WHEN excluded.ver != '' THEN excluded.ver ELSE ver END",
                payload2)
        if node_row:
            cur.execute(
                "INSERT INTO node_metric_min(minute,load1,cpu_pct,iowait,mem_pct,"
                "net_rx,net_tx,cpu_cnt) VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(minute) DO UPDATE SET load1=excluded.load1, "
                "cpu_pct=excluded.cpu_pct, iowait=excluded.iowait, "
                "mem_pct=excluded.mem_pct, net_rx=excluded.net_rx, "
                "net_tx=excluded.net_tx, cpu_cnt=excluded.cpu_cnt", node_row)
        if evt_payload:
            # 采集器重发时会产生完全相同的行，唯一索引把它们吞掉（OR IGNORE），
            # 否则一次网络抖动就能让「5xx 次数」翻倍。
            cur.executemany(
                "INSERT OR IGNORE INTO req_evt(ts,minute,actor,ua,ver,un,isrc,"
                "cls,path,iid,ms,code,uid) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", evt_payload)
        if up_payload:
            # 与 req_min 同口径：一分钟内会分几批上报，必须是累加而不是取最大，
            # 否则同一分钟的零散故障会被后一批覆盖掉。
            cur.executemany(
                "INSERT INTO upstream_min(minute,host,kind,cnt,ms) VALUES(?,?,?,?,?) "
                "ON CONFLICT(minute,host,kind) DO UPDATE SET "
                "cnt = cnt + excluded.cnt, ms = ms + excluded.ms",
                up_payload)
        conn.commit()
        saved = len(payload)
        conn.close()
    except Exception as e:
        logger.warning("[请求频率] 写入失败: %s | %s", type(e).__name__, str(e)[:120])
        return {"status": "error", "message": "写入失败"}

    # 每天清一次 7 天前的明细
    if time.time() - _REQ_HTTP_PURGE_AT[0] > 86400:
        _REQ_HTTP_PURGE_AT[0] = time.time()
        cutoff = (datetime.datetime.now() - datetime.timedelta(
            days=_REQ_HTTP_KEEP_DAYS)).strftime("%Y-%m-%d %H:%M")
        try:
            query_db("DELETE FROM req_http_min WHERE minute < ?", (cutoff,))
        except Exception:
            pass
    _req2_purge()

    return {"status": "success", "data": {"saved": saved, "evt": len(evt_payload)}}


_REQ_HTTP_RANGE_MIN = {"1h": 60, "3h": 180, "6h": 360, "24h": 1440, "7d": 10080}


@router.get("/api/reqfreq/http")
def api_reqfreq_http(range: str = "24h"):
    """真实 HTTP 请求频率：分钟级曲线 + 播放器(UA)排行 + 端点分布 + 峰值 TOP10。"""
    ck = "reqhttp:%s" % range
    cached = _cache_get(ck)
    if cached:
        return {"status": "success", "data": cached}

    span_min = _REQ_HTTP_RANGE_MIN.get(range, 1440)
    now = datetime.datetime.now().replace(second=0, microsecond=0)
    start = now - datetime.timedelta(minutes=span_min - 1)
    s_str = start.strftime("%Y-%m-%d %H:%M")
    _req_http_init()

    try:
        rows = query_db("SELECT minute, ua, cls, cnt FROM req_http_min "
                        "WHERE minute >= ?", (s_str,)) or []
    except Exception as e:
        logger.warning("[请求频率] 查询失败: %s | %s", type(e).__name__, str(e)[:120])
        rows = []

    per_min: Dict[str, int] = {}
    per_ua: Dict[str, int] = {}
    per_ua_min: Dict[str, Dict[str, int]] = {}
    per_cls: Dict[str, int] = {}
    last_min = ""

    for r in rows:
        m = str(r["minute"])[:16]
        ua = str(r["ua"] or "未知")
        cls = str(r["cls"] or "其他")
        try:
            c = int(r["cnt"] or 0)
        except Exception:
            continue
        per_min[m] = per_min.get(m, 0) + c
        per_ua[ua] = per_ua.get(ua, 0) + c
        per_cls[cls] = per_cls.get(cls, 0) + c
        slot = per_ua_min.setdefault(ua, {})
        slot[m] = slot.get(m, 0) + c
        if m > last_min:
            last_min = m

    total = sum(per_min.values())
    active_min = len(per_min)
    avg = round(total / active_min, 1) if active_min else 0.0
    peak_min, peak_val = "", 0
    for m, c in per_min.items():
        if c > peak_val or (c == peak_val and m > peak_min):
            peak_min, peak_val = m, c

    # 分钟级曲线，按区间宽度自动降采样
    step = 1 if span_min <= 360 else (5 if span_min <= 1440 else 60)
    buckets = span_min // step
    labels, values = [], [0] * buckets
    for m, c in per_min.items():
        try:
            t = datetime.datetime.strptime(m, "%Y-%m-%d %H:%M")
        except Exception:
            continue
        idx = int((t - start).total_seconds() // (step * 60))
        if 0 <= idx < buckets:
            values[idx] += c
    for i in _RANGE(buckets):
        t = start + datetime.timedelta(minutes=i * step)
        labels.append(t.strftime("%H:%M") if span_min <= 1440 else t.strftime("%m-%d %H:00"))

    uas = []
    for ua, c in sorted(per_ua.items(), key=lambda x: -x[1])[:12]:
        pk = max(per_ua_min.get(ua, {}).values() or [0])
        uas.append({
            "name": ua,
            "reqs": c,
            "share": round(c * 100.0 / total, 1) if total else 0.0,
            "peak": pk,
            "rpm": round(c / active_min, 1) if active_min else 0.0,
            "level": "bad" if pk >= 60 else ("warn" if pk >= 30 else "ok"),
        })

    clss = [{"name": k, "reqs": v,
             "share": round(v * 100.0 / total, 1) if total else 0.0}
            for k, v in sorted(per_cls.items(), key=lambda x: -x[1])[:8]]

    top = [{"t": m, "c": c} for m, c in
           sorted(per_min.items(), key=lambda x: (-x[1], x[0]))[:10]]

    data = {
        "label": {"1h": "近 1 小时", "3h": "近 3 小时", "6h": "近 6 小时",
                  "24h": "近 24 小时", "7d": "近 7 天"}.get(range, range),
        "span_min": span_min,
        "kpi": {
            "total": total,
            "active_min": active_min,
            "avg": avg,
            "peak": peak_val,
            "peak_at": peak_min,
            "uas": len(per_ua),
            "cls": len(per_cls),
            "last_at": last_min,
        },
        "series": {"labels": labels, "values": values, "step_min": step},
        "uas": uas,
        "classes": clss,
        "top": top,
    }
    _cache_set(ck, data)
    return {"status": "success", "data": data}


# ==========================================================================
# 负载异常排查：请求归因明细 / 会话快照 / 设备映射 / 主机负载
#
# 为什么单开一套表：req_http_min 只有 (分钟, UA, 请求类型)，回答不了
# 「是谁在刷」。排查要的是 actor 维度的请求数、累计耗时、慢请求、5xx，
# 以及「当时谁在线、几路并发、多少码率」的历史。四张表配套：
#   req_min          分钟 × actor × 类型，请求量与耗时
#   session_snap     每分钟会话快照，并发/码率/内容；也是 uid→用户名 的来源
#   dev_map          DeviceId → 用户，来自 /Devices，经 9/9 交叉验证一致
#   node_metric_min  主机 load/cpu/iowait/内存/网卡，负载本体
#
# 保留期：明细 7 天。分钟级实测约 1.5 万行/天，7 天十万行量级，
# SQLite 无压力，不需要再压日聚合。
# ==========================================================================
_REQ2_READY = False
_REQ2_PURGE_AT = [0.0]
_REQ2_KEEP_MIN_DAYS = 7
_REQ2_KEEP_SNAP_DAYS = 7

_REQ2_DDL = (
    "CREATE TABLE IF NOT EXISTS req_min ("
    "minute TEXT NOT NULL, actor TEXT NOT NULL, ua TEXT NOT NULL DEFAULT '', "
    "ver TEXT NOT NULL DEFAULT '', cls TEXT NOT NULL DEFAULT '', "
    "cnt INTEGER NOT NULL DEFAULT 0, ms_sum INTEGER NOT NULL DEFAULT 0, "
    "ms_max INTEGER NOT NULL DEFAULT 0, slow_cnt INTEGER NOT NULL DEFAULT 0, "
    "err_cnt INTEGER NOT NULL DEFAULT 0, "
    # un = 账号显示名，isrc = 归属来源(uid/did/iph)，见下迁移注释
    "un TEXT NOT NULL DEFAULT '', isrc TEXT NOT NULL DEFAULT '', "
    # uid = 账号 32 位 ID。un 会改名/重名/删除后重复使用，uid 不会；
    # 没有这一列，「同名两个账号」和「已销号」在库里永远分不开。
    "uid TEXT NOT NULL DEFAULT '', "
    "PRIMARY KEY (minute, actor, cls))",
    "CREATE INDEX IF NOT EXISTS idx_req_min_minute ON req_min(minute)",
    "CREATE INDEX IF NOT EXISTS idx_req_min_actor ON req_min(actor, minute)",
    "CREATE INDEX IF NOT EXISTS idx_req_min_uid ON req_min(uid, minute)",
    # srv = 会话来自哪台 Emby（'1' 常规 / '2' 追新）；两台合并统计靠它 +
    # emby_user_links 归并，历史行没有值时默认 '1'（与升级前只采常规台一致）。
    "CREATE TABLE IF NOT EXISTS session_snap ("
    "minute TEXT NOT NULL, session_id TEXT NOT NULL, srv TEXT NOT NULL DEFAULT '1', "
    "user_id TEXT, "
    "username TEXT, device_id TEXT, remote_ip TEXT, client TEXT, app_ver TEXT, "
    "item_id TEXT, item_name TEXT, series_name TEXT, play_method TEXT, "
    "bitrate INTEGER DEFAULT 0, width INTEGER DEFAULT 0, height INTEGER DEFAULT 0, "
    "paused INTEGER DEFAULT 0, pos_sec INTEGER DEFAULT 0, "
    "PRIMARY KEY (minute, session_id))",
    "CREATE INDEX IF NOT EXISTS idx_snap_minute ON session_snap(minute)",
    "CREATE INDEX IF NOT EXISTS idx_snap_user ON session_snap(user_id, minute)",
    "CREATE TABLE IF NOT EXISTS dev_map ("
    "device_id TEXT PRIMARY KEY, user_id TEXT, username TEXT, app_name TEXT, "
    "last_activity TEXT, ip_hash TEXT, updated_at TEXT)",
    "CREATE INDEX IF NOT EXISTS idx_dev_map_user ON dev_map(user_id)",
    "CREATE TABLE IF NOT EXISTS node_metric_min ("
    "minute TEXT PRIMARY KEY, load1 REAL DEFAULT 0, cpu_pct REAL DEFAULT 0, "
    "iowait REAL DEFAULT 0, mem_pct REAL DEFAULT 0, "
    "net_rx REAL DEFAULT 0, net_tx REAL DEFAULT 0, cpu_cnt INTEGER DEFAULT 0)",
    # 异常明细：req_min 只回答「谁在什么时候打了多少次」，回答不了
    # 「哪条内容、哪个接口、卡了多少秒」。5xx 与 >=3s 的请求单独存一行，
    # 量级约为全部请求的 1%，保留 7 天完全撑得住。
    "CREATE TABLE IF NOT EXISTS req_evt ("
    "ts TEXT NOT NULL, minute TEXT NOT NULL, actor TEXT NOT NULL DEFAULT '', "
    "ua TEXT NOT NULL DEFAULT '', ver TEXT NOT NULL DEFAULT '', "
    "un TEXT NOT NULL DEFAULT '', isrc TEXT NOT NULL DEFAULT '', "
    "cls TEXT NOT NULL DEFAULT '', path TEXT NOT NULL DEFAULT '', "
    "iid TEXT NOT NULL DEFAULT '', ms INTEGER NOT NULL DEFAULT 0, "
    "code INTEGER NOT NULL DEFAULT 0, uid TEXT NOT NULL DEFAULT '')",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_req_evt_uniq "
    "ON req_evt(ts, actor, cls, path, ms, code)",
    "CREATE INDEX IF NOT EXISTS idx_req_evt_minute ON req_evt(minute)",
    # 上游依赖：Emby 对外要不到数据（strm 内容源、鉴权校验）时产生的失败与慢外呼。
    # 这类耗时最后都会算到「某个用户」头上，但责任不在用户。单独存一份，
    # 排查时才能一眼把「源站问题」和「服务器/用户问题」分开。
    "CREATE TABLE IF NOT EXISTS upstream_min ("
    "minute TEXT NOT NULL, host TEXT NOT NULL, kind TEXT NOT NULL DEFAULT '', "
    "cnt INTEGER NOT NULL DEFAULT 0, ms INTEGER NOT NULL DEFAULT 0, "
    "PRIMARY KEY (minute, host, kind))",
    "CREATE INDEX IF NOT EXISTS idx_upstream_minute ON upstream_min(minute)",
)


def _req2_init():
    global _REQ2_READY
    if _REQ2_READY:
        return
    try:
        for ddl in _REQ2_DDL:
            query_db(ddl)
        # 老库补列：CREATE TABLE IF NOT EXISTS 不会给已存在的表加字段，
        # 而 req_min 里已经有几十万行，重建代价太高。加两列即可，
        # 历史行为空，后端会退回 dev_map 查账号名。
        #
        # 这里必须用原生连接执行 PRAGMA / ALTER：query_db 会把非 SELECT 语句
        # 的返回值统一成 bool（PRAGMA 也是），迭代它就会炸
        # 「TypeError: 'bool' object is not iterable」，结果列一直补不上。
        conn = _req2_conn()
        try:
            for tbl, col, ddl in (
                ("req_min", "un", "ALTER TABLE req_min ADD COLUMN un TEXT NOT NULL DEFAULT ''"),
                ("req_min", "isrc", "ALTER TABLE req_min ADD COLUMN isrc TEXT NOT NULL DEFAULT ''"),
                ("req_min", "uid", "ALTER TABLE req_min ADD COLUMN uid TEXT NOT NULL DEFAULT ''"),
                ("req_evt", "un", "ALTER TABLE req_evt ADD COLUMN un TEXT NOT NULL DEFAULT ''"),
                ("req_evt", "isrc", "ALTER TABLE req_evt ADD COLUMN isrc TEXT NOT NULL DEFAULT ''"),
                ("req_evt", "uid", "ALTER TABLE req_evt ADD COLUMN uid TEXT NOT NULL DEFAULT ''"),
                # 两台 Emby 会话快照合并：老行补 srv='1'（升级前只采常规台）
                ("session_snap", "srv", "ALTER TABLE session_snap ADD COLUMN srv TEXT NOT NULL DEFAULT '1'"),
            ):
                cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(%s)" % tbl)}
                if not cols:
                    continue
                if col not in cols:
                    conn.execute(ddl)
                    conn.commit()
                    logger.info("[负载排查] 迁移：%s 新增列 %s", tbl, col)
            # 索引要在补列之后建：老库建表语句走的是 IF NOT EXISTS，
            # 不带这一列时会让 idx 直接建失败。
            for idx in (
                "CREATE INDEX IF NOT EXISTS idx_req_min_uid ON req_min(uid, minute)",
                "CREATE INDEX IF NOT EXISTS idx_req_evt_uid ON req_evt(uid, ts)",
                "CREATE INDEX IF NOT EXISTS idx_snap_srv ON session_snap(srv, minute)",
            ):
                try:
                    conn.execute(idx)
                except Exception:
                    pass
            _snap_fix_tz(conn)
            conn.commit()
        finally:
            conn.close()
        _REQ2_READY = True
    except Exception as e:
        logger.warning("[负载排查] 建表失败: %s | %s", type(e).__name__, str(e)[:120])


def _snap_fix_tz(conn):
    """修历史 UTC 分钟：旧采集器在 UTC 宿主机上写的是 UTC 分钟。

    session_snap.minute 必须与 req_min.minute 同口径（北京时间），
    否则「按同分钟在线会话反查账号」永远命中不了——榜单上那些
    IP 指纹就只剩「无法归因」。采集器已改为北京时间，这里做两种自愈：
      1) 整表还是 UTC：最新分钟差 4 小时以上 → 全部 +8h；
      2) 混合窗口（采集器刚升级，新行已是北京时间，旧行还差 8 小时）：
         找相邻分钟之间最大的空档，只平移空档之前的行。
    """
    try:
        ma = (conn.execute("SELECT MAX(minute) FROM session_snap").fetchone() or [""])[0] or ""
        mb = (conn.execute("SELECT MAX(minute) FROM req_min").fetchone() or [""])[0] or ""
    except Exception:
        return
    boundary = ""
    if len(str(ma)) < 16 or len(str(mb)) < 16:
        boundary = ""
    else:
        try:
            da = datetime.datetime.strptime(str(ma)[:16], "%Y-%m-%d %H:%M")
            db_ = datetime.datetime.strptime(str(mb)[:16], "%Y-%m-%d %H:%M")
            if (db_ - da).total_seconds() >= 4 * 3600:
                boundary = str(ma)[:16]
        except Exception:
            boundary = ""
    if not boundary:
        # 混合窗口：RequMin 的最新分钟已经和快照对得上，但更早的行仍是 UTC。
        try:
            mins = [r[0] for r in conn.execute(
                "SELECT DISTINCT minute FROM session_snap ORDER BY minute").fetchall()]
        except Exception:
            return
        best, cut = 0.0, ""
        for a, b in zip(mins, mins[1:]):
            try:
                ga = datetime.datetime.strptime(str(a)[:16], "%Y-%m-%d %H:%M")
                gb = datetime.datetime.strptime(str(b)[:16], "%Y-%m-%d %H:%M")
            except Exception:
                continue
            gap = float((gb - ga).total_seconds())
            if gap > best:
                best, cut = gap, str(a)[:16]
        if best < 6 * 3600 or not cut:
            return
        boundary = cut
    try:
        # 老库（或直接调用本函数、还没走补列迁移）可能没有 srv 列，按存在与否拼 SQL
        has_srv = any(str(r[1]) == "srv" for r in conn.execute("PRAGMA table_info(session_snap)"))
        srv_col = ",srv" if has_srv else ""
        conn.execute(
            "INSERT OR REPLACE INTO session_snap(minute,session_id" + srv_col + ",user_id,username,"
            "device_id,remote_ip,client,app_ver,item_id,item_name,series_name,"
            "play_method,bitrate,width,height,paused,pos_sec) "
            "SELECT strftime('%Y-%m-%d %H:%M', minute, '+8 hours'), session_id" + srv_col + ", "
            "user_id, username, device_id, remote_ip, client, app_ver, item_id, "
            "item_name, series_name, play_method, bitrate, width, height, paused, "
            "pos_sec FROM session_snap WHERE minute <= ?", (boundary,))
        conn.execute("DELETE FROM session_snap WHERE minute <= ?", (boundary,))
        conn.commit()
        logger.info("[负载排查] 迁移：会话快照分钟 +8h（对齐北京时间，截止 %s）", boundary)
    except Exception as e:
        logger.warning("[负载排查] 会话快照时区修复失败: %s | %s",
                       type(e).__name__, str(e)[:120])


def _req2_conn():
    import sqlite3
    from app.core.config import DB_PATH as _DBP
    return sqlite3.connect(_DBP, timeout=20)


def _token_ok(request: Request) -> bool:
    tok = request.headers.get("x-ingest-token") or ""
    expect = cfg.get("req_ingest_token") or ""
    return bool(expect) and tok == expect


def _viewer(request: Request):
    """谁在看：只认面板会话，绝不相信前端传的 uid。

    返回 (is_admin, emby_id, emby_name)。管理员登录时 auth.py 会同时写
    ``user`` 与 ``req_user``，普通会员只有 ``req_user``。
    """
    try:
        u = request.session.get("user") or {}
        if u.get("is_admin"):
            r = request.session.get("req_user") or {}
            return True, str(r.get("Id") or u.get("id") or ""), \
                str(r.get("Name") or u.get("name") or "")
        r = request.session.get("req_user") or {}
        if r.get("Id"):
            return False, str(r.get("Id") or ""), str(r.get("Name") or "")
    except Exception:
        pass
    return False, "", ""


def _member_src(request):
    """会员端当前选中的 Emby 来源（失败时按常规兜底）。"""
    try:
        from app.core import member_scope as ms
        return ms.active(request)
    except Exception:
        return {"which": 1, "uid": "", "canonical": "", "instances": []}


def _member_name_map(which):
    if int(which or 1) == 1:
        return _user_name_map()
    try:
        from app.core import member_scope as ms
        return ms.name_map(int(which))
    except Exception:
        return {}


def _req2_window(range: str, frm: str, to: str):
    """统一解析时间窗：快捷范围或自定义 from/to。返回 (st, ed, 说明)。"""
    # 函数被直接调用（脚本/自测/别的路由复用）时，FastAPI 的 Query 默认值
    # 会原样传进来，它不是字符串、也是 truthy，会导致「格式错误」的假报错。
    frm = frm if isinstance(frm, str) else ""
    to = to if isinstance(to, str) else ""
    now = datetime.datetime.now().replace(second=0, microsecond=0)
    if frm and to:
        st, ed = _parse_min(frm), _parse_min(to)
        if not (st and ed):
            return None, None, "from/to 格式应为 YYYY-MM-DD HH:MM"
    else:
        span = _LOAD_RANGE.get(range, 180)
        st = now - datetime.timedelta(minutes=span - 1)
        ed = now
    if ed < st:
        st, ed = ed, st
    # 明细只留 7 天，窗口再大也取不到东西，直接夹住避免空跑大查询
    if (ed - st).days > 7:
        st = ed - datetime.timedelta(days=7)
    return st, ed, ""


def _actor_owns_user(act: str, uid: str, uname: str,
                     dev_owner: Dict[str, str], row_un: str) -> bool:
    """这条请求记录是否属于某个 Emby 账号。

    三重口径，任一对上就算本人：
      · ``u:<userId>``        —— 日志里带了 UserId，最硬；
      · ``d:<deviceId>``      —— 设备归属表里这台设备属于该 uid；
      · un 等于账号名         —— 反代改写 IP 后按播放器+版本归并出来的行，
                                 只能靠采集器回填的账号名认。
    """
    if not uid and not uname:
        return False
    if act.startswith("u:"):
        return act[2:] == uid
    if act.startswith("d:"):
        return dev_owner.get(act[2:], "") == uid
    if row_un and uname:
        return row_un.lower() == uname.lower()
    return False


def _req2_purge():
    """每天清一次过期明细；顺带清掉 7 天没上报过的历史设备。"""
    if time.time() - _REQ2_PURGE_AT[0] < 86400:
        return
    _REQ2_PURGE_AT[0] = time.time()
    now = datetime.datetime.now()
    c1 = (now - datetime.timedelta(days=_REQ2_KEEP_MIN_DAYS)).strftime("%Y-%m-%d %H:%M")
    c2 = (now - datetime.timedelta(days=_REQ2_KEEP_SNAP_DAYS)).strftime("%Y-%m-%d %H:%M")
    for sql, arg in (("DELETE FROM req_min WHERE minute < ?", c1),
                     ("DELETE FROM session_snap WHERE minute < ?", c2),
                     ("DELETE FROM req_evt WHERE minute < ?", c1),
                     ("DELETE FROM upstream_min WHERE minute < ?", c1),
                     ("DELETE FROM node_metric_min WHERE minute < ?", c1)):
        try:
            query_db(sql, (arg,))
        except Exception:
            pass


@router.post("/api/reqfreq/session")
async def api_reqfreq_session(request: Request):
    """采集器上报会话快照 + 设备映射。

    {rows:[{m,sid,uid,un,did,dn,cl,ver,iid,ity,inm,sn,meth,br,w,h,pz,pos,iph,loc}],
     devs:[{did,uid,un,app,last,iph}]}
    同一分钟同一会话重复上报按覆盖处理（取最后一次看到的播放状态）。
    """
    if not _token_ok(request):
        return {"status": "error", "message": "token 无效"}
    try:
        body = await request.json()
    except Exception:
        return {"status": "error", "message": "body 不是合法 JSON"}

    rows = body.get("rows") or []
    devs = body.get("devs") or []
    if not rows and not devs:
        return {"status": "success", "data": {"snap": 0, "dev": 0}}

    _req2_init()
    now_s = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    snap_payload, dev_payload = [], []
    for r in rows:
        m = str(r.get("m") or "")[:16]
        sid = str(r.get("sid") or "")[:64]
        if len(m) < 16 or not sid:
            continue
        srv = str(r.get("srv") or "1").strip()[:2] or "1"
        snap_payload.append((
            m, sid, srv, str(r.get("uid") or ""), str(r.get("un") or "")[:32],
            str(r.get("did") or "")[:64], str(r.get("iph") or "")[:24],
            str(r.get("cl") or "")[:40], str(r.get("ver") or "")[:20],
            str(r.get("iid") or "")[:40], str(r.get("inm") or "")[:100],
            str(r.get("sn") or "")[:80], str(r.get("meth") or "")[:20],
            int(r.get("br") or 0), int(r.get("w") or 0), int(r.get("h") or 0),
            int(r.get("pz") or 0), int(r.get("pos") or 0)))
    for r in devs:
        did = str(r.get("did") or "")[:64]
        uid = str(r.get("uid") or "")
        if not (did and uid):
            continue
        dev_payload.append((did, uid, str(r.get("un") or "")[:32],
                            str(r.get("app") or "")[:40],
                            str(r.get("last") or "")[:24],
                            str(r.get("iph") or "")[:24], now_s))

    saved_snap = saved_dev = 0
    try:
        conn = _req2_conn()
        cur = conn.cursor()
        if snap_payload:
            cur.executemany(
                "INSERT INTO session_snap(minute,session_id,srv,user_id,username,"
                "device_id,remote_ip,client,app_ver,item_id,item_name,series_name,"
                "play_method,bitrate,width,height,paused,pos_sec) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(minute,session_id) DO UPDATE SET "
                "srv=excluded.srv, user_id=excluded.user_id, username=excluded.username, "
                "device_id=excluded.device_id, item_id=excluded.item_id, "
                "item_name=excluded.item_name, play_method=excluded.play_method, "
                "bitrate=excluded.bitrate, paused=excluded.paused, "
                "pos_sec=excluded.pos_sec", snap_payload)
            saved_snap = len(snap_payload)
        if dev_payload:
            # 只在归属或名称变化时写，2147 台每 5 分钟一次也不会把 WAL 撑起来
            cur.executemany(
                "INSERT INTO dev_map(device_id,user_id,username,app_name,"
                "last_activity,ip_hash,updated_at) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(device_id) DO UPDATE SET "
                "user_id=excluded.user_id, username=excluded.username, "
                "app_name=excluded.app_name, last_activity=excluded.last_activity, "
                "ip_hash=excluded.ip_hash, updated_at=excluded.updated_at "
                "WHERE dev_map.user_id IS NOT excluded.user_id "
                "OR dev_map.username IS NOT excluded.username "
                "OR dev_map.last_activity IS NOT excluded.last_activity", dev_payload)
            saved_dev = len(dev_payload)
        conn.commit()
        conn.close()
    except Exception as e:
        logger.warning("[负载排查] 会话写入失败: %s | %s",
                       type(e).__name__, str(e)[:140])
        return {"status": "error", "message": "写入失败"}

    return {"status": "success", "data": {"snap": saved_snap, "dev": saved_dev}}


# ---- 排查查询 ------------------------------------------------------------

_LOAD_RANGE = {"1h": 60, "3h": 180, "6h": 360, "24h": 1440, "7d": 10080}

# 异常判定阈值。这些是「提示线索」不是结论：同一分钟 CPU 高也可能只是
# 转码或扫库，所以只输出嫌疑度与证据，最终由人判断。
_RULE_PROGRESS_BURST = 40      # 单人单分钟进度上报次数
_RULE_SLOW_RATIO = 0.10        # 慢请求占比
_RULE_SLOW_MS = 3000
_RULE_SHARE = 0.20             # 单人在窗口内占用户请求比例


def _short_actor(actor: str) -> str:
    for p in ("u:", "d:", "i:"):
        if actor.startswith(p):
            return actor[len(p):]
    return actor


def _actor_kind(actor: str) -> str:
    if actor.startswith("u:"):
        return "user"
    if actor.startswith("s:"):
        return "system"
    if actor.startswith("d:"):
        return "device"
    if actor.startswith("i:L"):
        return "ip_local"
    if actor.startswith("i:"):
        return "ip"
    return "unknown"


def _parse_min(v: str):
    try:
        return datetime.datetime.strptime(v[:16], "%Y-%m-%d %H:%M")
    except Exception:
        return None


@router.get("/api/load/triage")
def api_load_triage(request: Request,
                    range: str = "3h",
                    frm: str = Query("", alias="from"),
                    to: str = Query("", alias="to"),
                    actor: str = "", limit: int = 30):
    """负载排查：时间轴 + 归因嫌疑榜 + 异常线索。

    这是管理员视图：全站谁在压、谁报错、上游卡在哪。
    普通会员一律走 ``/api/load/myfreq``，只拿得到自己的数据。
    """
    is_admin = _viewer(request)[0]
    if not is_admin:
        return {"status": "error", "message": "需要管理员权限"}

    ck = "triage:%s:%s:%s:%s:%d" % (range, frm, to, actor, limit)
    cached = _cache_get(ck)
    if cached:
        return {"status": "success", "data": cached}

    st, ed, err = _req2_window(range, frm, to)
    if err:
        return {"status": "error", "message": err}
    s_str = st.strftime("%Y-%m-%d %H:%M")
    e_str = ed.strftime("%Y-%m-%d %H:%M")
    total_min = int((ed - st).total_seconds() // 60) + 1

    _req2_init()

    def _q(sql, args=()):
        try:
            return query_db(sql, args) or []
        except Exception as e:
            logger.warning("[负载排查] 查询失败: %s | %s", type(e).__name__, str(e)[:120])
            return []

    req_rows = _q("SELECT minute,actor,ua,ver,cls,cnt,ms_sum,ms_max,slow_cnt,err_cnt,"
                  "un,isrc FROM req_min WHERE minute >= ? AND minute <= ?",
                  (s_str, e_str))
    node_rows = _q("SELECT minute,load1,cpu_pct,iowait,mem_pct,net_rx,net_tx "
                   "FROM node_metric_min WHERE minute >= ? AND minute <= ?",
                   (s_str, e_str))
    snap_rows = _q("SELECT minute,session_id,user_id,username,device_id,client,"
                   "app_ver,item_id,item_name,bitrate,play_method "
                   "FROM session_snap WHERE minute >= ? AND minute <= ?",
                   (s_str, e_str))
    dev_rows = _q("SELECT device_id,user_id,username,app_name,last_activity FROM dev_map")

    # uid -> 用户名：会话快照(近期在线) 优先，dev_map(历史) 兜底
    uname: Dict[str, str] = {}
    for r in dev_rows:
        if r["user_id"]:
            uname[str(r["user_id"])] = str(r["username"] or "")
    for r in snap_rows:
        if r["user_id"] and r["username"]:
            uname[str(r["user_id"])] = str(r["username"])
    dev_of: Dict[str, Dict[str, str]] = {}
    for r in dev_rows:
        if r["device_id"]:
            dev_of[str(r["device_id"])] = {"user": str(r["username"] or ""),
                                           "uid": str(r["user_id"] or ""),
                                           "app": str(r["app_name"] or ""),
                                           "last": str(r["last_activity"] or "")}

    # 日志里约 6% 的请求（ImageService/ItemService 等）压根不记 UA，
    # 但这些人在窗口内往往正有一条在线会话。用「账号 → 会话客户端」兜底，
    # 并在备注里写明是推断来的，别让人以为是日志里真有的。
    cli_of_uid: Dict[str, Dict[str, int]] = {}
    for r in snap_rows:
        uid0 = str(r["user_id"] or "")
        cl = str(r["client"] or "")
        if uid0 and cl:
            k0 = cl + "\x00" + str(r["app_ver"] or "")
            d0 = cli_of_uid.setdefault(uid0, {})
            d0[k0] = d0.get(k0, 0) + 1
    uid_of_name: Dict[str, str] = {}
    _dup = set()
    for uid0, nm0 in uname.items():
        if not nm0:
            continue
        if nm0.lower() in uid_of_name:
            _dup.add(nm0.lower())
        uid_of_name[nm0.lower()] = uid0
    for nm0 in _dup:
        uid_of_name.pop(nm0, None)

    # 「播放器 + 版本」→ 每分钟在线的账号集合。
    # 反代把真实 IP 改写成回环后，一条请求只剩播放器和版本可用；而同一款
    # 播放器全站多人共用（Forward 1.3.18 三小时内就有 3 个账号在用），
    # 按「名字唯一」归因必然失败——这就是榜单里那条 500 多次的请求至今
    # 还挂着「反代直连」的原因。改成按分钟比对在线会话求交集：只有整个
    # 活跃期内始终只有同一个人在用这款播放器，才认人。
    sess_at: Dict[Any, Dict[str, set]] = {}
    sess_at_any: Dict[str, Dict[str, set]] = {}
    for r in snap_rows:
        nm0 = str(r["username"] or "")
        cl0 = str(r["client"] or "").strip().lower().split("-")[0]
        mv = str(r["minute"])[:16]
        if not nm0 or not cl0:
            continue
        sess_at.setdefault((cl0, str(r["app_ver"] or "").strip()), {}) \
               .setdefault(mv, set()).add(nm0)
        sess_at_any.setdefault(cl0, {}).setdefault(mv, set()).add(nm0)

    def _infer_by_session(minutes, ua, ver):
        """用「同款播放器、同一分钟在线」把反代桶还原成人。

        返回 (账号名, 命中分钟数, 活跃分钟数)；不唯一或覆盖不足时账号名为空。
        """
        cl = (ua or "").strip().lower().split("-")[0]
        if not cl or cl in ("未知", "—", "?"):
            return "", 0, 0
        pool = sess_at.get((cl, (ver or "").strip())) or sess_at_any.get(cl) or {}
        inter, hit = None, 0
        for m in minutes:
            s = pool.get(m)
            if not s:
                continue
            hit += 1
            inter = set(s) if inter is None else (inter & s)
            if not inter:
                break
        if inter and len(inter) == 1:
            return next(iter(inter)), hit, len(minutes)
        return "", hit, len(minutes)

    def _accept_session(who, hit, tot):
        """会话推断的可信线：唯一命中才行。

        以前要求「一半以上活跃分钟都对上会话」，但会话快照只覆盖最近一段时间
        （实测常只有 1 小时），窗口一拉到 3/6/24 小时就永远达不到覆盖率，
        于是所有反代/IP 指纹都变成「无法归因」。现在改成：命中分钟数够多
        （≥5 分钟）且每次都只有同一个账号在线，就认这条推断，并在说明里
        写清覆盖率，让人知道依据有多少。
        """
        if not who or not hit:
            return False
        if hit >= 5:
            return True
        return bool(tot and hit * 2 >= tot)

    def _cand_by_session(minutes, ua, ver, limit=6):
        """同款播放器在同一分钟里在线的账号候选（按命中分钟数排序）。

        一个出口多人共用时（实测最大的出口挂了上千台设备），无法唯一确定是谁；
        但「这个时段到底有谁在用这款播放器」本身就能帮管理员对上号，所以列出来。
        """
        cl = (ua or "").strip().lower().split("-")[0]
        if not cl or cl in ("未知", "—", "?"):
            return []
        pool = sess_at.get((cl, (ver or "").strip())) or sess_at_any.get(cl) or {}
        cnt: Dict[str, int] = {}
        for m in minutes:
            for nm0 in (pool.get(m) or ()):
                cnt[nm0] = cnt.get(nm0, 0) + 1
        return [{"name": n, "min": c}
                for n, c in sorted(cnt.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]]

    # ---- 分钟时间轴 ----
    labels = []
    for i in _RANGE(total_min):
        labels.append((st + datetime.timedelta(minutes=i)).strftime("%H:%M"))
    idx_of = {(st + datetime.timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M"): i
              for i in _RANGE(total_min)}
    ser_total = [0] * total_min
    ser_user = [0] * total_min
    ser_sys = [0] * total_min
    ser_slow = [0] * total_min
    ser_err = [0] * total_min

    # ---- 按 actor 聚合 ----
    A: Dict[str, Dict[str, Any]] = {}
    per_min_prog: Dict[str, Dict[str, int]] = {}   # actor -> {minute: 进度上报数}
    per_min_all: Dict[str, Dict[str, int]] = {}
    cls_total: Dict[str, int] = {}
    total_reqs = user_reqs = sys_reqs = 0
    total_slow = total_err = real_err = 0

    # 上游出故障的那几分钟：同一分钟内的拉流/条目详情失败，责任在源站。
    # 先取出来，才能在下面的聚合里把这类 5xx 从「用户问题」里摘掉。
    # 存成 minute -> host 而不是集合，明细里要能直接指出是哪个源。
    up_bad = {str(x["minute"])[:16]: str(x["host"] or "") for x in _q(
        "SELECT minute, host FROM upstream_min WHERE minute >= ? AND minute <= ? "
        "AND kind IN ('源超时','源失败','探测失败')", (s_str, e_str))}
    up_caused_err = 0

    for r in req_rows:
        m = str(r["minute"])[:16]
        i = idx_of.get(m)
        if i is None:
            continue
        act = str(r["actor"] or "x:none")
        kind = _actor_kind(act)
        cnt = int(r["cnt"] or 0)
        ms = int(r["ms_sum"] or 0)
        mx = int(r["ms_max"] or 0)
        slow = int(r["slow_cnt"] or 0)
        err = int(r["err_cnt"] or 0)
        cls = str(r["cls"] or "其他")

        total_reqs += cnt
        total_slow += slow
        total_err += err
        ser_total[i] += cnt
        ser_slow[i] += slow
        ser_err[i] += err
        if kind == "system":
            sys_reqs += cnt
            ser_sys[i] += cnt
        else:
            user_reqs += cnt
            ser_user[i] += cnt
        # 「上游导致」：同一分钟内上游正卡死，而这条又是拉流/条目详情。
        # strm 条目要现场探测远端源，源一挂就是 20 秒后 500——记到用户头上
        # 会让人去查「谁在刷」，方向完全错。
        up_caused = (m in up_bad and err
                     and cls in ("拉流", "条目详情") and mx >= 3000)
        if up_caused:
            up_caused_err += err
        # 「真 5xx」：剔掉系统探活、上游导致的那部分，以及「毫秒级返回的
        # 非播放类 5xx」——缺封面的 500、重启窗口的 503 都在 1~500ms 内回，
        # 再快也不代表服务器算不过来。播放类（拉流/条目详情）的快速 5xx
        # 必须留下：strm 直链失效就是几百毫秒一个 500，那是真故障。
        light_err = mx < 1000 and cls not in ("拉流", "条目详情")
        if kind != "system" and not light_err and not up_caused:
            real_err += err
        cls_total[cls] = cls_total.get(cls, 0) + cnt

        d = A.get(act)
        if not d:
            d = {"actor": act, "kind": kind, "reqs": 0, "ms_sum": 0, "ms_max": 0,
                 "slow": 0, "err": 0, "err_cover": 0, "err_up": 0,
                 "ua": "", "ver": "", "cls": {}, "peak": 0, "peak_at": "",
                 "un": "", "isrc": "", "un_w": 0}
            A[act] = d
        d["reqs"] += cnt
        d["ms_sum"] += ms
        if mx > d["ms_max"]:
            d["ms_max"] = mx
        d["slow"] += slow
        if light_err:
            d["err_cover"] += err
        if up_caused:
            d["err_up"] += err
        d["err"] += err
        d["cls"][cls] = d["cls"].get(cls, 0) + cnt
        if r["ua"] and not d["ua"]:
            d["ua"], d["ver"] = str(r["ua"]), str(r["ver"] or "")
        # 账号名取「请求量最大的那个」：同一 actor 一分钟内可能有几行，
        # 只要有一行认出了人就用，但以权重最大的为准，避免零星误配盖掉主流。
        un0 = str(r["un"] or "") if "un" in r.keys() else ""
        if un0 and cnt >= d["un_w"]:
            d["un"], d["isrc"], d["un_w"] = un0, str(r["isrc"] or ""), cnt
        sl = per_min_all.setdefault(act, {})
        sl[m] = sl.get(m, 0) + cnt
        if sl[m] > d["peak"]:
            d["peak"], d["peak_at"] = sl[m], m
        if cls == "进度上报":
            pm = per_min_prog.setdefault(act, {})
            pm[m] = pm.get(m, 0) + cnt

    # ---- 嫌疑榜 ----
    suspects = []
    for act, d in A.items():
        kind = d["kind"]
        name, dev, note = "", "", ""
        cand: List[Dict[str, Any]] = []
        # conf：A = 日志/设备表直接证明；B = 由会话或设备历史推断；空 = 没认出来
        conf = ""
        # Emby 对 ImageService/ItemService 等只记源 IP 不记 UA（实测约 6.6%
        # 的请求如此）。显示「未知」帮不了排查，改标主要请求类型，让人一眼
        # 看出这条是「在批量拉封面」还是「在轮询进度」。
        top_cls = max(d["cls"].items(), key=lambda x: x[1])[0] if d["cls"] else ""
        isrc = d["isrc"]
        ua_shown = d["ua"]
        if not d["ua"] or d["ua"] == "未知":
            ua_shown = "—"
            note_ua = ("主要请求类型：" + top_cls + " · 日志未记 UA"
                       if top_cls else "日志未记录 UA")
        else:
            note_ua = ""
        if kind == "user":
            uid = _short_actor(act)
            name = d["un"] or uname.get(uid, "")
            conf = "A" if name else ""
            note = "账号名取自请求里的 UserId" if name else "该 UserId 不在用户表里"
        elif kind == "device":
            did = _short_actor(act)
            e = dev_of.get(did) or {}
            name = d["un"] or e.get("user", "")
            dev = e.get("app", "")
            conf = "A" if name else ""
            note = ("设备 ID 对应账号" if name else "设备 ID 在设备表里没记录")
        elif kind == "system":
            name = "系统自身"
            note = "面板查询/脚本，不是用户"
        elif kind == "ip_local":
            name = d["un"] or ""
            conf = "A" if name else ""
            if name:
                note = "反代改写了真实 IP，按播放器+版本归并；账号名由采集器就地回填"
            else:
                who, hit, tot = _infer_by_session(per_min_all.get(act) or {},
                                                  d["ua"], d["ver"])
                # 唯一命中且命中分钟够多才认；否则可能拿别的时段的人来顶替这条。
                if _accept_session(who, hit, tot):
                    name, conf = who, "B"
                    note = ("反代改写了真实 IP，按播放器+版本归并；"
                            "该播放器在 %d/%d 个活跃分钟里只有此账号在线，据此推断"
                            % (hit, tot))
                else:
                    name = "反代直连"
                    if hit:
                        note = ("反代改写了真实 IP，按播放器+版本归并；"
                                "同款播放器在这些分钟里有多人同时在线，无法唯一定位"
                                "（会话命中 %d/%d 分钟）" % (hit, tot))
                    else:
                        note = ("反代改写了真实 IP，按播放器+版本归并；"
                                "窗口内没有该播放器的在线会话，无法归因")
        elif kind == "ip":
            # IP 指纹本身认不出人；如果设备历史的 IpAddress 唯一命中某个账号，
            # 就把它当「推断归属」显示出来，并明确标注来源，避免当成事实。
            # 没命中时按「同分钟 + 同款播放器在线会话」反查：命中唯一就填账号，
            # 命中多人就列出候选（出口是多人共用的，硬猜一个只会冤枉人）。
            name = d["un"] or ""
            if name:
                conf = "A" if isrc == "uid" else "B"
                note = ("该 IP 在设备历史里只出现过这个账号，据此推断"
                        if isrc == "iph" else "账号名由采集器就地回填")
            else:
                mins = per_min_all.get(act) or {}
                who, hit, tot = _infer_by_session(mins, d["ua"], d["ver"])
                if _accept_session(who, hit, tot):
                    name, conf = who, "B"
                    note = ("出口 IP 多人共用，日志没带 UserId；但同款播放器 %s 在 "
                            "%d/%d 个活跃分钟里只有此账号在线，据此推断"
                            % (d["ua"] or "—", hit, tot))
                else:
                    name = _short_actor(act)[:8]
                    cand = _cand_by_session(mins, d["ua"], d["ver"])
                    if cand:
                        note = ("出口 IP 多人共用，同款播放器（%s）此时段在线的账号有 %d 个：%s"
                                " —— 无法唯一确定是谁" %
                                (d["ua"] or "—", len(cand),
                                 "、".join(x["name"] for x in cand[:4])))
                    else:
                        note = ("日志未记 UA 与 UserId，该 IP 在设备历史/在线会话里也"
                                "对应不到唯一账号，无法归因")
        ver_shown = d["ver"]
        if ua_shown == "—":
            uid_try = _short_actor(act) if kind == "user" else \
                (uid_of_name.get((name or "").lower(), "") if name else "")
            cl = cli_of_uid.get(uid_try) or {}
            if cl:
                best = max(cl.items(), key=lambda x: x[1])[0].split("\x00")
                ua_shown = best[0]
                ver_shown = best[1] if len(best) > 1 else ""
                note_ua = "播放器取自该账号的在线会话（日志本行没记 UA）"
        if note_ua:
            note = (note + "；" if note else "") + note_ua
        # 请求频率：用「有请求的分钟数」当分母，不能拿整窗口分钟数。
        # 一个人只在 6 分钟里各发 30 次，比连续 3 小时每分钟发 2 次更像是
        # 在刷；而按整窗口平均会把他摊平成 1 次/分，正好把该看的人压下去。
        amin = len(per_min_all.get(act) or {})
        suspects.append({
            "actor": act, "kind": kind, "name": name, "isrc": isrc, "conf": conf,
            "note": note, "un": d["un"], "cand": cand,
            "ua": ua_shown, "ver": ver_shown,
            "device": dev, "reqs": d["reqs"],
            "amin": amin,
            "avg": round(d["reqs"] * 1.0 / amin, 1) if amin else 0.0,
            "share": round(d["reqs"] * 100.0 / user_reqs, 2) if user_reqs else 0.0,
            "ms_sum": d["ms_sum"],
            "ms_avg": round(d["ms_sum"] / d["reqs"], 1) if d["reqs"] else 0.0,
            "ms_max": d["ms_max"], "slow": d["slow"], "err": d["err"],
            "err_real": max(0, d["err"] - d["err_cover"] - d["err_up"]),
            "err_up": d["err_up"],
            "peak": d["peak"], "peak_at": d["peak_at"],
            # 时间线：点开这一行就能看到「什么时候在请求」，不用再去翻日志
            "top_mins": [{"m": k, "n": v} for k, v in
                         sorted((per_min_all.get(act) or {}).items(),
                                key=lambda kv: (-kv[1], kv[0]))[:8]],
            "classes": sorted(d["cls"].items(), key=lambda x: -x[1])[:5],
        })
    # 系统流量不进嫌疑榜（它没有「谁」可追），但要单独列出。
    # 注意分母：用户项的 share 是「占用户请求」，系统项的 share 必须换成
    # 「占全部请求」，否则会和 KPI 里的 sys_share 打架（曾出现 68% vs 40%）。
    sys_list = []
    for s in suspects:
        if s["kind"] == "system":
            s["share"] = round(s["reqs"] * 100.0 / total_reqs, 2) if total_reqs else 0.0
            sys_list.append(s)
    suspects = [s for s in suspects if s["kind"] != "system"]
    suspects.sort(key=lambda x: -x["reqs"])
    by_slow = sorted(suspects, key=lambda x: -x["slow"])[:10]
    by_ms = sorted(suspects, key=lambda x: -x["ms_sum"])[:10]

    # ---- 请求频率排行 ----
    # 「谁在频繁请求」和「谁请求最多」不是一回事：总量榜首常常只是在线最久
    # 的那个人，一分钟 40 次的才可能是轮询/重试把服务器压住的那个。
    freq_top = sorted([s for s in suspects if s["amin"] >= 2],
                      key=lambda x: (-x["avg"], -x["reqs"]))[:12]
    freq_top = [{
        "name": s["name"] or s["ua"] or s["actor"], "kind": s["kind"],
        "actor": s["actor"], "ua": s["ua"], "ver": s["ver"],
        "conf": s["conf"], "note": s["note"],
        "cand": s.get("cand") or [],
        "reqs": s["reqs"], "amin": s["amin"], "avg": s["avg"],
        "peak": s["peak"], "peak_at": s["peak_at"],
        "top_cls": (s["classes"][0][0] if s["classes"] else ""),
        "cls_share": (round(s["classes"][0][1] * 100.0 / s["reqs"], 0)
                      if s["classes"] and s["reqs"] else 0),
    } for s in freq_top]

    # ---- 异常明细 ----
    # req_min 只能证明「这一分钟这人有 3 次 5xx」，没法说明是哪条内容。
    # 明细表给出 ts/接口/条目/耗时/状态码，页面才能直接下钻。
    evt_rows = _q("SELECT ts,minute,actor,ua,ver,un,isrc,cls,path,iid,ms,code "
                  "FROM req_evt WHERE minute >= ? AND minute <= ? "
                  "ORDER BY ms DESC, ts DESC LIMIT 400", (s_str, e_str))

    # 「真 5xx」按 actor 统计：缺封面的 500、重启期 503 不算，
    # 否则异常线索里永远挂着「某 IP 5xx 100%」这种假阳性。
    evt_of: Dict[str, int] = {}
    for r in evt_rows:
        a = str(r["actor"] or "x:none")
        evt_of[a] = evt_of.get(a, 0) + 1

    # ---- 异常线索 ----
    anomalies = []
    for s in suspects:
        act = s["actor"]
        for m, c in (per_min_prog.get(act) or {}).items():
            if c >= _RULE_PROGRESS_BURST:
                anomalies.append({
                    "type": "进度上报风暴", "severity": "high" if c >= 60 else "mid",
                    "actor": act, "name": s["name"] or s["ua"] or act,
                    "minute": m, "detail": "该分钟进度上报 %d 次" % c})
        if s["slow"] >= 3 and s["reqs"] and s["slow"] * 1.0 / s["reqs"] >= _RULE_SLOW_RATIO:
            anomalies.append({
                "type": "慢请求偏高", "severity": "mid", "actor": act,
                "name": s["name"] or s["ua"] or act, "minute": s["peak_at"],
                "detail": "慢请求 %d 次(占 %.0f%%)，最慢 %d ms"
                          % (s["slow"], s["slow"] * 100.0 / s["reqs"], s["ms_max"])})
        elif s["ms_max"] >= 10000:
            anomalies.append({
                "type": "超长单请求", "severity": "mid", "actor": act,
                "name": s["name"] or s["ua"] or act, "minute": s["peak_at"],
                "detail": "单次耗时达 %d ms" % s["ms_max"]})
        if s["err"] >= 3 and s["err_real"] >= 3:
            anomalies.append({
                "type": "5xx 异常", "severity": "high" if s["err"] >= 10 else "mid",
                "actor": act, "name": s["name"] or s["ua"] or act,
                "minute": s["peak_at"], "detail": "%d 次 5xx" % s["err_real"]})
        # 纯上游导致的慢，补一句说明：否则「朴坊 17 秒」会被读成这人网差/在刷。
        if s.get("err_up"):
            anomalies.append({
                "type": "上游导致", "severity": "mid", "actor": act,
                "name": s["name"] or s["ua"] or act, "minute": s["peak_at"],
                "detail": "该用户 %d 次 5xx 由上游源站超时导致，已从真 5xx 中剔除"
                          % s["err_up"]})
        if user_reqs and s["reqs"] * 100.0 / user_reqs >= _RULE_SHARE * 100:
            anomalies.append({
                "type": "请求量占比过高", "severity": "mid", "actor": act,
                "name": s["name"] or s["ua"] or act, "minute": s["peak_at"],
                "detail": "占用户请求 %.1f%%（%d 次）"
                          % (s["reqs"] * 100.0 / user_reqs, s["reqs"])})
    anomalies.sort(key=lambda x: (x["severity"] != "high", x["minute"]), reverse=True)

    # ---- 异常明细（按耗时倒排，噪声沉底） ----
    events = []
    for r in evt_rows:
        act = str(r["actor"] or "x:none")
        kind = _actor_kind(act)
        uid = _short_actor(act)
        if kind == "user":
            who = str(r["un"] or "") or uname.get(uid, "")
        elif kind == "device":
            who = str(r["un"] or "") or (dev_of.get(uid) or {}).get("user", "")
        elif kind == "system":
            who = "系统自身"
        else:
            who = str(r["un"] or "")
        # 明细里同样可能没有 UA：能认到人的话就用他的在线会话客户端兜底，
        # 否则「用户已知、播放器是横线」会让人以为解析坏了。
        e_ua = str(r["ua"] or "")
        e_ver = str(r["ver"] or "")
        if (not e_ua or e_ua == "未知") and who and who != "系统自身":
            uid_try = _short_actor(act) if kind == "user" else \
                uid_of_name.get(who.lower(), "")
            cl = cli_of_uid.get(uid_try) or {}
            if cl:
                best = max(cl.items(), key=lambda x: x[1])[0].split("\x00")
                e_ua = best[0]
                e_ver = best[1] if len(best) > 1 else ""
        code = int(r["code"] or 0)
        ms = int(r["ms"] or 0)
        cls = str(r["cls"] or "")
        # 不是所有 5xx 都等于「服务器被压住了」：
        #  · 封面图 500 是条目没有图片，1ms 就返回，跟负载无关；
        #  · 502/503 出现在重启窗口，是 Emby 正在卸载服务。
        # 不区分的话，「100% 5xx 的嫌疑用户」全是这两类噪声（实测两个 IP 都是）。
        note = ""
        up_host = ""
        if code in (502, 503, 504) and ms < 1000:
            note = "服务重启/网关抖动"
        elif cls == "封面图" and ms < 1000:
            note = "缺封面（非负载）"
        elif cls == "封面图":
            note = "封面图慢"
        elif (str(r["minute"])[:16] in up_bad and cls in ("拉流", "条目详情")
              and ms >= 3000):
            # 这一条慢/失败的真正原因在上游：源站没给数据，Emby 等到底才回错。
            # 标出来，免得有人照着「某用户 5xx」去封人。
            up_host = up_bad[str(r["minute"])[:16]]
            note = "上游超时 · 非服务器负载"
        elif cls == "拉流" and ms >= 10000:
            note = "拉流超时"
        events.append({
            "ts": str(r["ts"] or ""), "minute": str(r["minute"] or ""),
            "actor": act, "kind": kind, "name": who or "",
            "ua": e_ua or "—", "ver": e_ver,
            "isrc": str(r["isrc"] or ""),
            "cls": cls, "path": str(r["path"] or ""),
            "iid": str(r["iid"] or ""), "ms": ms, "code": code,
            "note": note, "up": up_host,
            # 上游导致的记录不算噪声：它是真问题，只是不在本机。
            "noise": bool(note and not up_host and ("非负载" in note or "重启" in note)),
        })
    events.sort(key=lambda x: (x["noise"], -x["ms"]))

    # ---- 上游依赖 ----
    # 慢请求的耗时可能压根不在本机：strm 条目要现场探测远端源，源一卡，
    # 请求就整段挂住，最后记成「某个用户 20 秒后 500」。把这些外呼失败
    # 单独列出来，才不会让排查方向跑偏到用户身上。
    up_rows = _q("SELECT minute,host,kind,SUM(cnt) AS cnt,SUM(ms) AS ms "
                 "FROM upstream_min WHERE minute >= ? AND minute <= ? "
                 "GROUP BY host,kind ORDER BY 4 DESC LIMIT 200", (s_str, e_str))
    upstream: Dict[str, Dict[str, Any]] = {}
    for r in up_rows:
        host = str(r["host"] or "")
        if not host:
            continue
        d = upstream.get(host)
        if not d:
            d = {"host": host, "cnt": 0, "ms": 0, "kinds": {}, "minutes": set(),
                 "last": ""}
            upstream[host] = d
        c0, m0 = int(r["cnt"] or 0), int(r["ms"] or 0)
        d["cnt"] += c0
        d["ms"] += m0
        d["kinds"][str(r["kind"] or "")] = d["kinds"].get(str(r["kind"] or ""), 0) + c0
        mn = str(r["minute"])[:16]
        d["minutes"].add(mn)
        if mn > d["last"]:
            d["last"] = mn

    up_list = []
    for d in sorted(upstream.values(), key=lambda x: (-x["cnt"], -x["ms"])):
        fails = sum(v for k, v in d["kinds"].items() if k != "外呼变慢")
        # 定性只看「有没有失败」：慢但成功说明上游扛住了，失败才是真断。
        if d["kinds"].get("源超时") or d["kinds"].get("探测失败"):
            verdict = "源站卡死/超时，相关条目不定期打不开"
        elif fails:
            verdict = "源站连接失败"
        else:
            verdict = "上游响应慢，同步阻塞请求"
        up_list.append({
            "host": d["host"], "cnt": d["cnt"], "ms": d["ms"], "fails": fails,
            "kinds": d["kinds"], "minutes": len(d["minutes"]),
            "last": d["last"], "verdict": verdict,
        })

    # 上游故障要进「异常线索」：它最容易被人误读成「用户在刷」。
    # 失败次数从 3 起算，低于这个量级多半是偶发抖动，列出来反而淹掉真线索。
    for u in up_list[:4]:
        if u["fails"] >= 3:
            anomalies.append({
                "type": "上游依赖故障",
                "severity": "high" if u["fails"] >= 10 else "mid",
                "actor": "up:" + u["host"], "name": u["host"],
                "minute": u["last"],
                "detail": "%d 次外呼失败 · 涉及 %d 分钟 · %s"
                          % (u["fails"], u["minutes"], u["verdict"])})

    # ---- 主机负载与并发 ----
    node = {"labels": labels, "load1": [None] * total_min,
            "cpu": [None] * total_min, "iowait": [None] * total_min,
            "mem": [None] * total_min, "net_rx": [None] * total_min}
    for r in node_rows:
        i = idx_of.get(str(r["minute"])[:16])
        if i is None:
            continue
        node["load1"][i] = round(float(r["load1"] or 0), 2)
        node["cpu"][i] = round(float(r["cpu_pct"] or 0), 1)
        node["iowait"][i] = round(float(r["iowait"] or 0), 1)
        node["mem"][i] = round(float(r["mem_pct"] or 0), 1)
        node["net_rx"][i] = round(float(r["net_rx"] or 0), 3)

    conc = [0] * total_min
    brsum = [0] * total_min
    playing: Dict[str, Dict[str, Any]] = {}
    for r in snap_rows:
        i = idx_of.get(str(r["minute"])[:16])
        if i is None:
            continue
        conc[i] += 1
        brsum[i] += int(r["bitrate"] or 0)
        sid = str(r["session_id"])
        playing[sid] = {
            "user": str(r["username"] or ""), "uid": str(r["user_id"] or ""),
            "client": str(r["client"] or ""), "ver": str(r["app_ver"] or ""),
            "item": str(r["item_name"] or ""), "method": str(r["play_method"] or ""),
            "bitrate": int(r["bitrate"] or 0), "minute": str(r["minute"])[:16]}

    peak_i = max(_RANGE(total_min), key=lambda i: ser_user[i]) if total_min else 0
    # 均值必须按「有数据的分钟」算：窗口给 3 小时、而采集器只跑了 40 分钟时，
    # 用 180 当分母会把均值低估到四分之一，看的人会以为负载突然降了。
    active_min = sum(1 for v in ser_total if v > 0)
    data = {
        "window": {"from": s_str, "to": e_str, "minutes": total_min,
                   "active_min": active_min,
                   "label": "%s ~ %s" % (s_str[5:], e_str[5:])},
        "kpi": {
            "reqs": total_reqs, "user_reqs": user_reqs, "sys_reqs": sys_reqs,
            "avg": round(user_reqs / active_min, 1) if active_min else 0.0,
            "active_min": active_min,
            "peak": ser_user[peak_i] if total_min else 0,
            "peak_at": labels[peak_i] if total_min else "",
            "slow": total_slow, "err": total_err, "err_real": real_err,
            "err_up": up_caused_err,
            "actors": len(suspects), "sys_share": round(sys_reqs * 100.0 / total_reqs, 1)
            if total_reqs else 0.0,
            "max_conc": max(conc) if conc else 0,
        },
        "series": {"labels": labels, "total": ser_total, "user": ser_user,
                   "sys": ser_sys, "slow": ser_slow, "err": ser_err},
        "node": node,
        "concurrency": {"labels": labels, "sessions": conc, "bitrate": brsum,
                        "playing": list(playing.values())[:20]},
        "suspects": suspects[:max(1, min(limit, 100))],
        "freq_top": freq_top,
        "system": sys_list,
        "by_slow": by_slow,
        "by_ms": by_ms,
        "classes": sorted([{"name": k, "reqs": v,
                            "share": round(v * 100.0 / total_reqs, 1) if total_reqs else 0.0}
                           for k, v in cls_total.items()],
                          key=lambda x: -x["reqs"])[:12],
        "anomalies": anomalies[:20],
        "events": events[:120],
        "upstream": up_list[:12],
        "uname": {k: v for k, v in uname.items() if v},
    }
    _cache_set(ck, data)
    return {"status": "success", "data": data}


# ---- 我的请求频率（会员侧，接口与页面双隔离） --------------------------------
#
# 这一块和 /api/load/triage 是同一份数据，但口径完全不同：
#   · 管理员看「全站谁在压」，所以能看全部 actor、主机负载、上游依赖；
#   · 会员只看「我自己发了多少请求」，uid 从会话里取，URL 不接受任何用户参数。
# 页面 /myfreq 也一样：会员打开只有自己的曲线，看不到别人一个字节。

def _collector_status():
    """采集器心跳：以三张分钟表的最新 minute 判断是否在持续上报。"""
    try:
        _req_http_init()
        _req2_init()
    except Exception:
        pass
    now = datetime.datetime.now()

    def _last(tbl):
        try:
            rows = query_db(f"SELECT MAX(minute) AS m FROM {tbl}")
            return str((rows[0]["m"] if rows and rows[0] else "") or "")
        except Exception:
            return ""

    last_req = _last("req_min")
    last_http = _last("req_http_min")
    last_node = _last("node_metric_min")
    stamps = [x for x in (last_req, last_http, last_node) if x]
    last = max(stamps) if stamps else ""
    age_min = None
    if last:
        try:
            age_min = round((now - datetime.datetime.strptime(last[:16], "%Y-%m-%d %H:%M")).total_seconds() / 60.0, 1)
        except Exception:
            age_min = None
    running = age_min is not None and age_min <= 5
    return {
        "running": running,
        "last_req": last_req,
        "last_http": last_http,
        "last_node": last_node,
        "age_min": age_min,
        "checked_at": now.strftime("%Y-%m-%d %H:%M"),
    }


@router.get("/api/load/collector_status")
def api_collector_status(request: Request):
    if not (request.session.get("user") or request.session.get("req_user")):
        return {"status": "error", "message": "请先登录"}
    return {"status": "success", "data": _collector_status()}


@router.get("/api/load/myfreq")
def api_my_freq(request: Request, range: str = "24h",
                frm: str = Query("", alias="from"),
                to: str = Query("", alias="to"),
                scope: str = "mine"):
    """请求频率数据。

    · 普通会员：无论传什么 scope 都只按会话 uid 过滤，只能看到自己；
    · 管理员：scope=mine（默认）看自己的，scope=all 看全站所有账号/设备。
    """
    is_admin, uid, uname = _viewer(request)
    if not uid and not uname:
        return {"status": "error", "message": "请先登录"}

    # 请求频率也是个人数据：按当前选中的 Emby 来源取该台原始用户 ID 过滤，
    # 通用号常规 / 追新各看各的；管理员全站视图不受影响。
    _src = _member_src(request) or {}
    eff_uid = str(_src.get("uid") or uid or "")
    view_all = bool(is_admin and str(scope or "").lower() == "all")
    view_scope = "all" if view_all else "mine"
    ck = "myfreq:%s:%s:%s:%s:%s" % (eff_uid or uname, view_scope, range, frm, to)
    cached = _cache_get(ck)
    if cached:
        return {"status": "success", "data": cached}

    st, ed, err = _req2_window(range, frm, to)
    if err:
        return {"status": "error", "message": err}
    s_str = st.strftime("%Y-%m-%d %H:%M")
    e_str = ed.strftime("%Y-%m-%d %H:%M")
    total_min = int((ed - st).total_seconds() // 60) + 1

    _req2_init()

    def _q(sql, args=()):
        try:
            return query_db(sql, args) or []
        except Exception as e:
            logger.warning("[我的频率] 查询失败: %s | %s", type(e).__name__, str(e)[:120])
            return []

    # 设备归属：反代改写 IP 后请求会记成 d:<deviceId> 或 i:<指纹>，
    # 只有设备表能证明「这台设备是我的」。全站视图不需要这层归属判断。
    # 顺手拿一份 uid → 名字，供「账号请求排行」把 u:/d: 落到人名上。
    dev_owner = {}
    dev_name: Dict[str, str] = {}
    for r in _q("SELECT device_id,user_id,username FROM dev_map"):
        if r["device_id"] and r["user_id"]:
            dev_owner[str(r["device_id"])] = str(r["user_id"])
        if r["user_id"] and r["username"]:
            dev_name[str(r["user_id"])] = str(r["username"])
    try:
        for k0, v0 in (_member_name_map((_member_src(request) or {}).get("which") or 1) or {}).items():
            if v0:
                dev_name.setdefault(str(k0), str(v0))
    except Exception:
        pass

    def _who_of(act: str, row_un: str, row_uid: str):
        """actor → (归并键, 类别, 账号名, uid)。类别：acct 账号 / sys 系统自身 / ip 未归因出口。"""
        if act.startswith("u:"):
            uid0 = act[2:]
            return ("u:" + uid0, "acct", row_un or dev_name.get(uid0, "") or uid0, uid0)
        if act.startswith("d:"):
            did0 = act[2:]
            uid0 = dev_owner.get(did0, "") or row_uid
            nm = row_un or dev_name.get(uid0, "")
            return ("d:" + did0, "acct", nm or ("设备 " + did0[:8]), uid0)
        if act == "s:panel":
            return ("s:panel", "sys", "系统自身 · 面板查询", "")
        if act == "s:bot":
            return ("s:bot", "sys", "系统自身 · 机器人/脚本", "")
        if act.startswith("s:"):
            return (act, "sys", "系统自身 · " + act[2:], "")
        if act.startswith("i:"):
            return (act, "ip", row_un or "", "")
        return (act, "other", row_un or "", "")

    rows = _q("SELECT minute,actor,ua,ver,cls,cnt,ms_sum,ms_max,slow_cnt,err_cnt,un,uid "
              "FROM req_min WHERE minute >= ? AND minute <= ?", (s_str, e_str))

    labels, idx_of = [], {}
    lbl_fmt = "%m-%d %H:%M" if total_min > 1500 else "%H:%M"
    for i in _RANGE(total_min):
        m = (st + datetime.timedelta(minutes=i))
        labels.append(m.strftime(lbl_fmt))
        idx_of[m.strftime("%Y-%m-%d %H:%M")] = i
    ser = [0] * total_min
    slow_ser = [0] * total_min

    total = slow = err = real_err = max_ms = 0
    cls_cnt: Dict[str, int] = {}
    cli: Dict[str, Dict[str, Any]] = {}
    per_min: Dict[str, int] = {}
    per_min_cli: Dict[str, Dict[str, Dict[str, Any]]] = {}
    per_min_cls: Dict[str, Dict[str, int]] = {}
    # 账号维度：谁在请求（账号 / 设备归属 / 系统自身 / 未归因出口）
    acc: Dict[str, Dict[str, Any]] = {}
    acc_min: Dict[str, Dict[str, int]] = {}

    for r in rows:
        m = str(r["minute"])[:16]
        i = idx_of.get(m)
        if i is None:
            continue
        act = str(r["actor"] or "x:none")
        row_un = str(r["un"] or "") if "un" in r.keys() else ""
        row_uid = str(r["uid"] or "") if "uid" in r.keys() else ""
        # 只有「只看我自己」时才按 uid 过滤；管理员全站视图若也按当前登录账号的
        # uid 过滤，会把所有已经认出账号的行整片丢掉（全站数据凭空少一大块）。
        if not view_all and row_uid and eff_uid and row_uid != eff_uid:
            continue
        if not view_all and not _actor_owns_user(act, eff_uid, uname, dev_owner, row_un):
            continue
        cnt = int(r["cnt"] or 0)
        mx = int(r["ms_max"] or 0)
        sl = int(r["slow_cnt"] or 0)
        er = int(r["err_cnt"] or 0)
        cls = str(r["cls"] or "其他")
        total += cnt
        slow += sl
        err += er
        if mx > max_ms:
            max_ms = mx
        # 会员侧不做上游归因（那是管理员视图的事），但毫秒级返回的
        # 封面图/重启类 5xx 也不该让本人以为「我的号出问题了」。
        if not (mx < 1000 and cls not in ("拉流", "条目详情")):
            real_err += er
        ser[i] += cnt
        slow_ser[i] += sl
        cls_cnt[cls] = cls_cnt.get(cls, 0) + cnt
        per_min[m] = per_min.get(m, 0) + cnt
        ua = str(r["ua"] or "")
        ver = str(r["ver"] or "")
        k = ua + "\x00" + ver
        # 按分钟保留播放器明细，供「峰值/峰值分钟」定位是谁触发的
        pm_cli = per_min_cli.setdefault(m, {})
        pd = pm_cli.get(k)
        if not pd:
            pd = pm_cli[k] = {"ua": ua or "未记录 UA", "ver": ver, "cnt": 0}
        pd["cnt"] += cnt
        # 同一分钟里各类请求的构成（进度上报/条目详情/拉流/封面图…）
        pm_cls = per_min_cls.setdefault(m, {})
        pm_cls[cls] = pm_cls.get(cls, 0) + cnt
        d = cli.get(k)
        if not d:
            d = {"ua": ua or "未记录 UA", "ver": ver,
                 "reqs": 0, "peak": 0}
            cli[k] = d
        d["reqs"] += cnt

        # 账号维度聚合：排行要能直接回答「这些请求是谁发出来的」
        ak, akind, aname, auid = _who_of(act, row_un, row_uid)
        ad = acc.get(ak)
        if not ad:
            ad = acc[ak] = {"kind": akind, "name": aname, "uid": auid,
                            "reqs": 0, "ua": "", "ver": "", "cls": {}}
        if aname and (not ad["name"] or ad["name"] == ak[2:]):
            ad["name"] = aname
        ad["reqs"] += cnt
        if ua and not ad["ua"]:
            ad["ua"], ad["ver"] = ua, ver
        ad["cls"][cls] = ad["cls"].get(cls, 0) + cnt
        am = acc_min.setdefault(ak, {})
        am[m] = am.get(m, 0) + cnt

    # 播放器「单分钟峰值」= 该播放器在某一个自然分钟里的全部请求数：
    # 同分钟同播放器常会拆成多行（进度上报/封面图/条目详情…，以及 u:/d:/i:
    # 多种 actor），必须按分钟累加后再取最大；取单行 cnt 会系统性低估。
    for _pm in per_min_cli.values():
        for _k, _pd in _pm.items():
            _d = cli.get(_k)
            if _d is not None and _pd.get("cnt", 0) > _d.get("peak", 0):
                _d["peak"] = _pd["cnt"]

    active_min = sum(1 for v in ser if v > 0)
    peak_i = max(_RANGE(total_min), key=lambda i: ser[i]) if total_min else 0

    def _minute_players(min_key):
        pm = per_min_cli.get(min_key) or {}
        mtotal = per_min.get(min_key, 0)
        out = []
        for dd in sorted(pm.values(), key=lambda x: -x["cnt"]):
            out.append({
                "ua": dd["ua"], "ver": dd["ver"], "cnt": dd["cnt"],
                "share": round(dd["cnt"] * 100.0 / mtotal, 1) if mtotal else 0.0,
            })
        return out

    def _minute_classes(min_key):
        pcm = per_min_cls.get(min_key) or {}
        return [{"name": kk, "cnt": vv}
                for kk, vv in sorted(pcm.items(), key=lambda kv: -kv[1])]

    # 分钟 → 账号（谁在这一分钟里发的请求）：与播放器明细一起解释峰值时刻
    min_acc: Dict[str, Dict[str, int]] = {}
    for _ak0, _mm0 in acc_min.items():
        for _mk0, _v0 in _mm0.items():
            _d0 = min_acc.setdefault(_mk0, {})
            _d0[_ak0] = _d0.get(_ak0, 0) + _v0

    def _minute_accounts(min_key, limit=4):
        ma = min_acc.get(min_key) or {}
        out = []
        for ak0, v0 in sorted(ma.items(), key=lambda kv: -kv[1])[:limit]:
            ad0 = acc.get(ak0) or {}
            nm0 = ad0.get("name") or ""
            if ad0.get("kind") == "ip" and not nm0:
                nm0 = "未归因出口 · " + (ad0.get("ua") or "未知播放器")
            out.append({"name": nm0 or ak0, "kind": ad0.get("kind") or "",
                        "cnt": v0})
        return out

    # TOP10 的占比按「我的总请求数」算，而不是按 TOP10 自身之和
    top_minutes = []
    for x in sorted([{"minute": k, "cnt": v} for k, v in per_min.items()],
                    key=lambda x: -x["cnt"])[:10]:
        mk = str(x["minute"])
        top_minutes.append({
            "minute": mk,
            "cnt": x["cnt"],
            "share": round(x["cnt"] * 100.0 / total, 1) if total else 0.0,
            "players": _minute_players(mk),
            "accounts": _minute_accounts(mk),
            "classes": _minute_classes(mk),
        })

    if total_min and total:
        peak_dt = st + datetime.timedelta(minutes=peak_i)
        peak_key = peak_dt.strftime("%Y-%m-%d %H:%M")
        peak_at = peak_dt.strftime("%m-%d %H:%M")
        peak_players = _minute_players(peak_key)
        peak_classes = _minute_classes(peak_key)
    else:
        peak_at, peak_players, peak_classes = "", [], []

    clients = []
    for d in sorted(cli.values(), key=lambda x: -x["reqs"]):
        clients.append({
            "ua": d["ua"], "ver": d["ver"], "reqs": d["reqs"],
            "peak": d["peak"],
            "share": round(d["reqs"] * 100.0 / total, 1) if total else 0.0,
            "avg": round(d["reqs"] * 1.0 / active_min, 1) if active_min else 0.0,
        })

    # 逐条明细：5xx 与 >3s。会员视角只返回本人的，别人的一条都不返回；
    # 管理员全站视角返回全站最近 30 条异常。
    my_evt = []
    for r in _q("SELECT ts,minute,actor,ua,ver,un,isrc,cls,path,iid,ms,code,uid "
                "FROM req_evt WHERE minute >= ? AND minute <= ? "
                "ORDER BY ms DESC, ts DESC LIMIT 300", (s_str, e_str)):
        act = str(r["actor"] or "x:none")
        row_un = str(r["un"] or "") if "un" in r.keys() else ""
        row_uid = str(r["uid"] or "") if "uid" in r.keys() else ""
        # 只有「只看我自己」时才按 uid 过滤；管理员全站视图若也按当前登录账号的
        # uid 过滤，会把所有已经认出账号的行整片丢掉（全站数据凭空少一大块）。
        if not view_all and row_uid and eff_uid and row_uid != eff_uid:
            continue
        if not view_all and not _actor_owns_user(act, eff_uid, uname, dev_owner, row_un):
            continue
        code = int(r["code"] or 0)
        ms = int(r["ms"] or 0)
        cls = str(r["cls"] or "")
        note = ""
        _ak, _akind, _aname, _auid = _who_of(act, row_un, row_uid)
        if _akind == "ip" and not _aname:
            _aname = "未归因出口 · " + (str(r["ua"] or "") or "未知播放器")
        elif _akind == "acct" and not _aname:
            _aname = str(r["un"] or "") or _ak[2:]
        if code in (502, 503, 504) and ms < 1000:
            note = "服务重启（非用户问题）" if view_all else "服务重启，与你无关"
        elif cls == "封面图" and ms < 1000:
            note = "条目缺封面，非播放问题"
        elif cls == "拉流" and ms >= 10000:
            note = "拉流超时，多半是源站慢"
        my_evt.append({
            "ts": str(r["ts"] or ""), "cls": cls, "ms": ms, "code": code,
            "path": str(r["path"] or ""), "iid": str(r["iid"] or ""),
            "ua": str(r["ua"] or ""), "ver": str(r["ver"] or ""),
            "actor": act, "kind": _akind, "name": _aname,
            "note": note,
            "noise": bool(note.startswith(("服务重启", "条目缺封面"))),
        })
        if len(my_evt) >= 30:
            break

    # ---- 账号请求排行 ----
    # 「这些请求是谁发出来的」：面板/机器人算系统自身，u:/d: 落到账号，
    # 多人共用的出口填不出人时单独成一行（「未归因出口 · SenPlayer 6.4.99」），
    # 不能因为认不出人就把这类请求从榜上抹掉。
    accounts = []
    for ak, ad in acc.items():
        mm = acc_min.get(ak) or {}
        amins = len(mm)
        if not amins:
            continue
        pk = max(mm, key=lambda kk: mm[kk])
        nm = ad["name"]
        if ad["kind"] == "ip" and not nm:
            nm = "未归因出口 · " + (ad["ua"] or "未知播放器")
        elif ad["kind"] == "acct" and (not nm or nm == ak[2:]):
            nm = nm or ak[2:]
        elif ad["kind"] == "other" and not nm:
            nm = ak
        accounts.append({
            "key": ak, "kind": ad["kind"], "name": nm, "uid": ad["uid"],
            "reqs": ad["reqs"],
            "share": round(ad["reqs"] * 100.0 / total, 1) if total else 0.0,
            "amin": amins,
            "avg": round(ad["reqs"] * 1.0 / amins, 1) if amins else 0.0,
            "peak": mm.get(pk, 0), "peak_at": pk,
            "ua": ad["ua"], "ver": ad["ver"],
            "top_cls": (max(ad["cls"].items(), key=lambda kv: kv[1])[0]
                        if ad["cls"] else ""),
        })
    accounts.sort(key=lambda x: (-x["reqs"], x["name"]))

    data = {
        "scope": view_scope,
        "window": {"from": s_str, "to": e_str, "minutes": total_min,
                   "active_min": active_min,
                   "label": "%s ~ %s" % (s_str[5:], e_str[5:])},
        "me": {"name": "全站" if view_all else (uname or "我"),
               "id": "" if view_all else uid, "admin": is_admin,
               "scope": view_scope, "resolved": bool(total)},
        "kpi": {
            "reqs": total, "amin": active_min,
            "avg": round(total * 1.0 / active_min, 1) if active_min else 0.0,
            "peak": ser[peak_i] if total_min else 0,
            "peak_at": peak_at,
            "peak_players": peak_players,
            "peak_classes": peak_classes,
            "slow": slow, "err": err, "err_real": real_err, "ms_max": max_ms,
            "uas": len(cli), "types": len(cls_cnt),
        },
        "series": {"labels": labels, "me": ser, "slow": slow_ser},
        "clients": clients,
        "classes": sorted([{"name": k, "reqs": v,
                            "share": round(v * 100.0 / total, 1) if total else 0.0}
                           for k, v in cls_cnt.items()], key=lambda x: -x["reqs"])[:10],
        "top_minutes": top_minutes,
        "accounts": accounts[:20],
        "events": my_evt,
        "note": ("统计的是播放器对 Emby 发起的 HTTP 请求，不是播放次数；"
                 "每分钟一次进度上报也会计入，所以看播放时出现几十次/分是正常的。"),
    }
    _cache_set(ck, data)
    return {"status": "success", "data": data}
