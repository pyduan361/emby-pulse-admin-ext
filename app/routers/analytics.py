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
from fastapi import APIRouter, Query
from fastapi.responses import PlainTextResponse
from typing import Optional, List, Dict, Any
from app.core.config import cfg
from app.core.database import query_db, get_base_filter
from app.core.media_adapter import media_api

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
_CACHE_TTL = 60.0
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
    from concurrent.futures import ThreadPoolExecutor
    sqls = {
        "plays": f"SELECT COUNT(*) AS c FROM PlaybackActivity {where}",
        "users": f"SELECT COUNT(DISTINCT UserId) AS c FROM PlaybackActivity {where}",
        "duration": f"SELECT SUM(PlayDuration) AS s FROM PlaybackActivity {where}",
        "items": f"SELECT COUNT(DISTINCT ItemId) AS c FROM PlaybackActivity {where}",
    }
    out = {}
    try:
        with ThreadPoolExecutor(max_workers=4) as ex:
            futs = {k: ex.submit(_one, s, params) for k, s in sqls.items()}
            for k, f in futs.items():
                out[k] = f.result()
    except Exception as e:
        logger.warning("[报表] KPI 并发失败，改串行: %s", type(e).__name__)
        for k, s in sqls.items():
            out[k] = _one(s, params)
    return {
        "plays": int(_num(out.get("plays", {}).get("c"))),
        "users": int(_num(out.get("users", {}).get("c"))),
        "duration": int(_num(out.get("duration", {}).get("s"))),
        "items": int(_num(out.get("items", {}).get("c"))),
    }


@router.get("/api/stats/overview")
def api_overview(range: str = "7d",
                 start: Optional[str] = None,
                 end: Optional[str] = None,
                 user_id: Optional[str] = None):
    """区间 KPI + 环比 + 趋势序列。"""
    ck = "ov:%s:%s:%s:%s" % (range, start, end, user_id)
    cached = _cache_get(ck)
    if cached:
        return {"status": "success", "data": cached}

    s, e, ps, label, bucket = resolve_range(range, start, end)
    w, p = _where(user_id, s, e)
    pw, pp = _where(user_id, ps, s)

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as ex:
        f_cur = ex.submit(_kpis, w, p)
        f_prev = ex.submit(_kpis, pw, pp)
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
    }
    _cache_set(ck, data)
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


def _device_dist(where, params, limit: int = 8):
    """按操作系统家族统计设备分布（电视端单独一类）。"""
    rows = _rows(
        f"SELECT DeviceName AS d, ClientName AS c, COUNT(*) AS n "
        f"FROM PlaybackActivity {where} "
        f"GROUP BY DeviceName, ClientName ORDER BY n DESC LIMIT 800", params)
    total_row = _one(f"SELECT COUNT(*) AS c FROM PlaybackActivity {where}", params)
    total = int(_num(total_row.get("c")))

    agg: Dict[str, int] = {}
    samples: Dict[str, List[str]] = {}
    seen = 0
    for r in rows:
        n = int(_num(r.get("n")))
        seen += n
        fam = _classify_device(str(r.get("d") or ""), str(r.get("c") or ""))
        agg[fam] = agg.get(fam, 0) + n
        raw = str(r.get("d") or "").strip()
        if raw and raw not in samples.setdefault(fam, []) and len(samples[fam]) < 4:
            samples[fam].append(raw)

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
        out.append({
            "key": key,
            "name": _DEV_LABEL.get(key, "其他 / 未知"),
            "count": cnt,
            "pct": round(cnt / total * 100, 1),
            "hint": "、".join(samples.get(key, [])[:3]),
        })
    out.sort(key=lambda x: -x["count"])
    return out[:max(1, int(limit))]


@router.get("/api/stats/distribution")
def api_distribution(range: str = "7d",
                     start: Optional[str] = None,
                     end: Optional[str] = None,
                     user_id: Optional[str] = None):
    """客户端 / 播放方式 / 设备 / 内容类型 分布。"""
    ck = "dist:%s:%s:%s:%s" % (range, start, end, user_id)
    cached = _cache_get(ck)
    if cached:
        return {"status": "success", "data": cached}

    s, e, _ps, label, _b = resolve_range(range, start, end)
    w, p = _where(user_id, s, e)

    from concurrent.futures import ThreadPoolExecutor
    jobs = {
        "clients": ("ClientName", 8),
        "methods": ("PlaybackMethod", 6),
        "types": ("ItemType", 6),
    }
    out = {}
    try:
        with ThreadPoolExecutor(max_workers=4) as ex:
            futs = {k: ex.submit(_dist, w, p, f, n) for k, (f, n) in jobs.items()}
            f_dev = ex.submit(_device_dist, w, p, 8)
            for k, f in futs.items():
                out[k] = f.result()
            out["devices"] = f_dev.result()
    except Exception as ex_:
        logger.warning("[报表] 分布并发失败: %s", type(ex_).__name__)
        for k, (f, n) in jobs.items():
            out[k] = _dist(w, p, f, n)
        out["devices"] = _device_dist(w, p, 8)

    # 播放方式中文化
    method_names = {
        "DirectPlay": "直接播放", "DirectStream": "直接流式",
        "Transcode": "转码", "Transcoding": "转码",
    }
    for row in out.get("methods", []):
        row["name"] = method_names.get(row["name"], row["name"])

    data = {"label": label, **out}
    _cache_set(ck, data)
    return {"status": "success", "data": data}


@router.get("/api/stats/heatmap")
def api_heatmap(range: str = "30d",
                start: Optional[str] = None,
                end: Optional[str] = None,
                user_id: Optional[str] = None):
    """24 小时活跃分布（按开始播放次数）。"""
    ck = "heat:%s:%s:%s:%s" % (range, start, end, user_id)
    cached = _cache_get(ck)
    if cached:
        return {"status": "success", "data": cached}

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


def _admin_id():
    """管理员用户 ID。/Items/{id} 在 Emby 上会 404，必须走 /Users/{uid}/Items/{id}。"""
    cached = _cache_get("admin:id")
    if cached is not None:
        return cached or None
    out = ""
    try:
        res = media_api.get("/Users", timeout=6)
        if res.status_code == 200:
            users = res.json() or []
            for u in users:
                if (u.get("Policy") or {}).get("IsAdministrator"):
                    out = str(u.get("Id") or "")
                    break
            if not out and users:
                out = str(users[0].get("Id") or "")
    except Exception as e:
        logger.warning("[报表] 取管理员 ID 失败: %s", type(e).__name__)
    _cache_set("admin:id", out)
    return out or None


def _item_detail(item_id: str):
    """按 id 取条目详情（带缓存）。"""
    iid = str(item_id or "")
    if not iid:
        return {}
    ck = "item:%s" % iid
    cached = _cache_get(ck)
    if cached is not None:
        return cached
    out = {}
    admin = _admin_id()
    if admin:
        try:
            res = media_api.get("/Users/%s/Items/%s" % (admin, iid), timeout=6)
            if res.status_code == 200:
                out = res.json() or {}
        except Exception as e:
            logger.warning("[报表] 取详情失败 %s: %s", iid, type(e).__name__)
    _cache_set(ck, out)
    return out


def _poster_for(item_id: str, item_type: str):
    """剧集取所属剧集主图，电影取自身。整数 ItemId 也能直接查。"""
    try:
        iid = str(item_id or "")
        if not iid:
            return None
        if str(item_type) == "Episode":
            det = _item_detail(iid)
            sid = det.get("SeriesId")
            if sid:
                return "/api/proxy/smart_image?item_id=%s&type=Primary" % sid
        return "/api/proxy/smart_image?item_id=%s&type=Primary" % iid
    except Exception:
        return None


@router.get("/api/stats/top_content")
def api_top_content(range: str = "7d",
                    start: Optional[str] = None,
                    end: Optional[str] = None,
                    user_id: Optional[str] = None,
                    limit: int = 10,
                    category: str = "all"):
    """热门内容榜：按剧名聚合（电影/剧集分开），带海报与平均时长。"""
    ck = "top:%s:%s:%s:%s:%s:%s" % (range, start, end, user_id, limit, category)
    cached = _cache_get(ck)
    if cached:
        return {"status": "success", "data": cached}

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

    # 海报并发补
    from concurrent.futures import ThreadPoolExecutor
    try:
        with ThreadPoolExecutor(max_workers=6) as ex:
            posters = list(ex.map(lambda it: _poster_for(it["item_id"], it["item_type"]), items))
        for it, url in zip(items, posters):
            it["poster"] = url
    except Exception as ex_:
        logger.warning("[报表] 海报并发失败: %s", type(ex_).__name__)
        for it in items:
            it["poster"] = None

    for it in items:
        it["avg_secs"] = int(it["secs"] / it["plays"]) if it["plays"] else 0

    data = {"label": label, "items": items}
    _cache_set(ck, data)
    return {"status": "success", "data": data}


# --------------------------------------------------------------------------
# 单用户分析
# --------------------------------------------------------------------------
@router.get("/api/stats/user_report")
def api_user_report(user_id: str,
                    range: str = "30d",
                    start: Optional[str] = None,
                    end: Optional[str] = None):
    """某个用户的个人报表：KPI、趋势、偏好、设备、时段。"""
    ck = "ur:%s:%s:%s:%s" % (user_id, range, start, end)
    cached = _cache_get(ck)
    if cached:
        return {"status": "success", "data": cached}

    s, e, _ps, label, bucket = resolve_range(range, start, end)
    w, p = _where(user_id, s, e)

    key = "substr(DateCreated,1,13)" if bucket == "hour" else "substr(DateCreated,1,10)"
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=5) as ex:
        f_kpi = ex.submit(_kpis, w, p)
        f_series = ex.submit(_rows,
                             f"SELECT {key} AS k, COUNT(*) AS c, SUM(PlayDuration) AS d "
                             f"FROM PlaybackActivity {w} GROUP BY {key} ORDER BY k", p)
        f_clients = ex.submit(_dist, w, p, "ClientName", 6)
        f_devices = ex.submit(_device_dist, w, p, 6)
        f_methods = ex.submit(_dist, w, p, "PlaybackMethod", 6)
        kpi = f_kpi.result()
        series_rows = f_series.result()
        clients = f_clients.result()
        devices = f_devices.result()
        methods = f_methods.result()

    method_names = {
        "DirectPlay": "直接播放", "DirectStream": "直接流式",
        "Transcode": "转码", "Transcoding": "转码",
    }
    for row in methods:
        row["name"] = method_names.get(row["name"], row["name"])

    top = _rows(
        f"SELECT ItemName, ItemId, ItemType, COUNT(*) AS c, SUM(PlayDuration) AS d "
        f"FROM PlaybackActivity {w} GROUP BY ItemName, ItemId, ItemType "
        f"ORDER BY c DESC LIMIT 200", p)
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

    from concurrent.futures import ThreadPoolExecutor as _TP
    try:
        with _TP(max_workers=6) as ex:
            posters = list(ex.map(lambda it: _poster_for(it["item_id"], it["item_type"]), favorites))
        for it, url in zip(favorites, posters):
            it["poster"] = url
    except Exception:
        for it in favorites:
            it["poster"] = None

    hours_rows = _rows(
        f"SELECT substr(DateCreated,12,2) AS h, COUNT(*) AS c FROM PlaybackActivity {w} "
        f"GROUP BY substr(DateCreated,12,2) ORDER BY h", p)
    hours = [0] * 24
    for r in hours_rows:
        try:
            h = int(str(r.get("h") or 0))
            if 0 <= h < 24:
                hours[h] = int(_num(r.get("c")))
        except (TypeError, ValueError):
            continue

    data = {
        "user_id": user_id,
        "label": label,
        "bucket": bucket,
        "kpi": kpi,
        "series": [{"k": str(r.get("k") or ""),
                    "plays": int(_num(r.get("c"))),
                    "secs": int(_num(r.get("d")))} for r in series_rows],
        "clients": clients,
        "devices": devices,
        "methods": methods,
        "favorites": favorites,
        "hours": hours,
    }
    _cache_set(ck, data)
    return {"status": "success", "data": data}


# --------------------------------------------------------------------------
# 用户排行（播放报表页主体：谁在看、看多久、什么时候看）
# --------------------------------------------------------------------------
@router.get("/api/stats/user_rank")
def api_user_rank(range: str = "7d",
                  start: Optional[str] = None,
                  end: Optional[str] = None,
                  limit: int = 30):
    """按用户聚合：时长 / 次数 / 内容数 / 活跃天数 / 最近一次，附 24 小时分布。

    仪表盘回答「全站现在什么样」，这个接口回答「具体是谁在看」——
    播放报表页整个主体都建在它上面，和仪表盘刻意不重叠。
    """
    limit = max(1, min(200, int(limit or 30)))
    ck = "urank:%s:%s:%s:%s" % (range, start, end, limit)
    cached = _cache_get(ck)
    if cached:
        return {"status": "success", "data": cached}

    s, e, _ps, label, bucket = resolve_range(range, start, end)
    w, p = _where(None, s, e)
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

    # 每个用户最常用的客户端 / 设备：先按次数全局降排，取每个用户第一次出现的
    pref = _rows(
        f"SELECT UserId AS uid, ClientName AS c, DeviceName AS d, COUNT(*) AS n "
        f"FROM PlaybackActivity {w} GROUP BY UserId, ClientName, DeviceName "
        f"ORDER BY n DESC", params)
    cli, dev = {}, {}
    for r in pref:
        u = str(r.get("uid") or "")
        if not u:
            continue
        c = str(r.get("c") or "").strip()
        d = str(r.get("d") or "").strip()
        if c and u not in cli:
            cli[u] = c
        if d and u not in dev:
            dev[u] = d

    hrows = _rows(
        f"SELECT UserId AS uid, substr(DateCreated,12,2) AS h, COUNT(*) AS n "
        f"FROM PlaybackActivity {w} GROUP BY UserId, substr(DateCreated,12,2)", params)
    hours: Dict[str, List[int]] = {}
    for r in hrows:
        u = str(r.get("uid") or "")
        try:
            h = int(str(r.get("h") or 0))
        except (TypeError, ValueError):
            continue
        if u and 0 <= h < 24:
            hours.setdefault(u, [0] * 24)[h] += int(_num(r.get("n")))

    names = _user_name_map()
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
    return {"status": "success", "data": data}


# --------------------------------------------------------------------------
# 用户名映射（远端播放表没有 UserName 字段）
# --------------------------------------------------------------------------
def _user_name_map():
    cached = _cache_get("users:map")
    if cached is not None:
        return cached
    out = {}
    try:
        res = media_api.get("/Users", timeout=6)
        if res.status_code == 200:
            for u in (res.json() or []):
                out[str(u.get("Id"))] = str(u.get("Name") or "")
    except Exception as e:
        logger.warning("[报表] 取用户列表失败: %s", type(e).__name__)
    _cache_set("users:map", out)
    return out


# --------------------------------------------------------------------------
# 导出 CSV
# --------------------------------------------------------------------------
@router.get("/api/stats/export.csv")
def api_export_csv(range: str = "7d",
                   start: Optional[str] = None,
                   end: Optional[str] = None,
                   user_id: Optional[str] = None,
                   limit: int = 5000):
    """导出明细。UTF-8 BOM，Excel 直接打开不乱码。

    注意：远端插件表**没有 UserName 字段**，而且带不存在字段的查询会静默
    返回 0 行（不报错），所以用户名必须从 Emby /Users 映射补。
    """
    s, e, _ps, label, _b = resolve_range(range, start, end)
    w, p = _where(user_id, s, e)
    rows = _rows(
        f"SELECT DateCreated, UserId, ItemName, ItemType, PlayDuration, "
        f"ClientName, DeviceName, PlaybackMethod FROM PlaybackActivity {w} "
        f"ORDER BY DateCreated DESC LIMIT {max(1, min(int(limit), 20000))}", p)

    names = _user_name_map()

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


@router.get("/api/stats/live_sessions")
def api_live_sessions():
    """精简版实时会话：谁在看什么、进度、分辨率、码率、播放方式。

    不走缓存 —— 这块要的就是实时。
    """
    out = []
    try:
        res = media_api.get("/Sessions", timeout=6)
        if res.status_code != 200:
            return {"status": "success", "data": [], "count": 0}
        for s in (res.json() or []):
            item = s.get("NowPlayingItem")
            if not item:
                continue
            ps = s.get("PlayState") or {}
            ti = s.get("TranscodingInfo") or {}

            # 剧集取剧集主图，别用单集截图
            img_id = item.get("SeriesId") or item.get("ParentId") or item.get("Id")
            poster = "/api/proxy/smart_image?item_id=%s&type=Primary" % img_id if img_id else None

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
        return {"status": "success", "data": [], "count": 0}

    out.sort(key=lambda x: -x["percent"])
    return {"status": "success", "data": out, "count": len(out)}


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
                f"COUNT(DISTINCT UserId) AS users, COUNT(DISTINCT RemoteAddress) AS ips "
                f"FROM PlaybackActivity {w}"),
        "peak": (f"SELECT substr(DateCreated,1,16) AS m, COUNT(*) AS c "
                 f"FROM PlaybackActivity {w} GROUP BY substr(DateCreated,1,16) "
                 f"ORDER BY c DESC LIMIT 1"),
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
    peak_row = (res.get("peak") or [{}])[0] or {}
    peak_at = str(peak_row.get("m") or "")
    peak_val = _rf_int(peak_row.get("c"))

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
        "series": {"labels": labels, "values": values, "step_min": step},
        "clients": clients,
        "users": users,
        "anomalies": {"hot": hot, "multi_ip": multi_ip, "repeat": repeat},
        "recent": recent,
    }
    _cache_set(ck, data)
    return {"status": "success", "data": data}
