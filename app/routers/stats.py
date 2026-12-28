from fastapi import APIRouter, Request, HTTPException
from typing import Optional
from app.core.config import cfg
from app.core.database import query_db, get_base_filter, playback_source
# 🔥 引入核心适配器
from app.core.media_adapter import media_api
import requests
import re
import datetime
import time
import threading
import contextvars
from collections import defaultdict
from app.core.users_cache import get_users, get_name_map, get_admin_id

router = APIRouter()

_STATS_CACHE = {}
_STATS_CACHE_LOCK = threading.Lock()
_STATS_REFRESHING = set()


def _stats_cached(key, ttl, fn):
    now = time.time()
    with _STATS_CACHE_LOCK:
        hit = _STATS_CACHE.get(key)
    if hit:
        if now - hit[0] <= ttl:
            return hit[1]
        # 过期了先回旧值，后台单飞刷新；报表不再为上游慢查询卡住
        with _STATS_CACHE_LOCK:
            if key in _STATS_REFRESHING:
                return hit[1]
            _STATS_REFRESHING.add(key)
        _ctx = contextvars.copy_context()

        def _bg():
            try:
                val = _ctx.run(fn)
                with _STATS_CACHE_LOCK:
                    if len(_STATS_CACHE) > 96:
                        _STATS_CACHE.clear()
                    _STATS_CACHE[key] = (time.time(), val)
            except Exception:
                pass
            finally:
                with _STATS_CACHE_LOCK:
                    _STATS_REFRESHING.discard(key)
        threading.Thread(target=_bg, daemon=True, name="stats-refresh").start()
        return hit[1]
    val = fn()
    with _STATS_CACHE_LOCK:
        if len(_STATS_CACHE) > 96:
            _STATS_CACHE.clear()
        _STATS_CACHE[key] = (now, val)
    return val


# --- 🧹 智能清洗引擎 ---
def get_clean_name(item_name, item_type):
    if not item_name: return "未知内容"
    item_name = str(item_name)
    if str(item_type) != 'Episode': return item_name.split(' - ')[0]

    parts = [p.strip() for p in item_name.split(' - ')]
    series_name = parts[0]
    season_num = None

    cn_map = {'一':1, '二':2, '三':3, '四':4, '五':5, '六':6, '七':7, '八':8, '九':9, '十':10}

    for part in parts[1:]:
        m1 = re.search(r'(?:S|Season\s*)0*(\d+)', part, re.I)
        if m1: season_num = int(m1.group(1)); break
        m2 = re.search(r'第\s*(\d+)\s*季', part)
        if m2: season_num = int(m2.group(1)); break
        m3 = re.search(r'第\s*([一二三四五六七八九十]+)\s*季', part)
        if m3: season_num = cn_map.get(m3.group(1), 1); break

    if season_num is not None: return f"{series_name} - 第 {season_num} 季"
    m_f1 = re.search(r'(?:S|Season\s*)0*(\d+)', item_name, re.I)
    if m_f1: return f"{series_name} - 第 {int(m_f1.group(1))} 季"
    m_f2 = re.search(r'第\s*([一二三四五六七八九十]+)\s*季', item_name)
    if m_f2: return f"{series_name} - 第 {cn_map.get(m_f2.group(1), 1)} 季"
    m_f3 = re.search(r'第\s*(\d+)\s*季', item_name)
    if m_f3: return f"{series_name} - 第 {int(m_f3.group(1))} 季"

    return series_name

def resolve_poster_ids(items_list, which: int = 1):
    if not items_list: return
    ids = ",".join(list(set([str(x['ItemId']) for x in items_list if x.get('ItemId')])))
    if not ids: return
    w = 2 if int(which or 1) == 2 else 1
    suffix = "&which=2" if w == 2 else ""
    try:
        # 🚀 按当前来源选适配器
        res = _media_api_of(w).get("/Items", params={"Ids": ids}, timeout=5)
        if res.status_code == 200:
            emby_items = res.json().get("Items", [])
            id_map = {}
            for e in emby_items:
                best_id = e.get("SeriesId") or e.get("SeasonId") or e.get("Id")
                id_map[str(e.get("Id"))] = best_id
            for x in items_list:
                orig_id = str(x.get('ItemId'))
                if orig_id in id_map: 
                    x['ItemId'] = id_map[orig_id]
                    x['smart_poster'] = f"/api/proxy/smart_image?item_id={id_map[orig_id]}&type=Primary{suffix}"
    except Exception: pass

def get_admin_user_id():
    try:
        return get_admin_id()
    except Exception:
        pass
    try:
        res = media_api.get("/Users", timeout=5)
        if res.status_code == 200:
            users = res.json()
            for u in users:
                if u.get("Policy", {}).get("IsAdministrator"): return u['Id']
            if users: return users[0]['Id']
    except Exception:
        pass
    return None

def get_user_map_local():
    try:
        return get_name_map()
    except Exception:
        pass
    user_map = {}
    try:
        res = media_api.get("/Users", timeout=2)
        if res.status_code == 200:
            for u in res.json(): user_map[u['Id']] = u['Name']
    except Exception:
        pass
    return user_map

def _media_api_of(which) -> object:
    """按台号取 Emby 适配器：1 → 常规，2 → 追新（未配置时退回常规）。"""
    try:
        from app.core import emby_multi as em
        if str(which).strip() == "2":
            return em.adapter_of(2)
    except Exception:
        pass
    return media_api


def _api_dashboard_calc(user_id: Optional[str] = None, which: int = 1):
    try:
        with playback_source(which):
            return _api_dashboard_calc_inner(user_id, which)
    except Exception:
        return {"status": "error", "data": {"total_plays": 0, "library": {}, "which": int(which)}}


def _api_dashboard_calc_inner(user_id: Optional[str], which: int):
    try:
        where, params = get_base_filter(user_id)

        def _scalar(sql):
            # 追新没装播放统计插件时 query_db 返回空，这里按 0 处理，别让整个汇总报错
            rows = query_db(sql, params) or []
            try:
                return rows[0]['c'] or 0
            except Exception:
                return 0

        plays = _scalar(f"SELECT COUNT(*) as c FROM PlaybackActivity {where}")
        # 🔥 时区修复
        users = _scalar(f"SELECT COUNT(DISTINCT UserId) as c FROM PlaybackActivity {where} AND DateCreated > date('now', 'localtime', '-30 days')")
        dur = _scalar(f"SELECT SUM(PlayDuration) as c FROM PlaybackActivity {where}")
        base = {"total_plays": plays, "active_users": users, "total_duration": dur}
        lib = {"movie": 0, "series": 0, "episode": 0, "total": 0, "ok": False}

        # 媒体库储量按所选那一台取（两台片库不一样，混在一起没有意义）
        try:
            res = _media_api_of(which).get("/Items/Counts", timeout=6)
            if res.status_code == 200:
                d = res.json() or {}
                movie = int(d.get("MovieCount") or 0)
                series = int(d.get("SeriesCount") or 0)
                episode = int(d.get("EpisodeCount") or 0)
                lib = {"movie": movie, "series": series, "episode": episode,
                       "total": movie + series + episode, "ok": True}
        except Exception:
            pass
        return {"status": "success", "data": {**base, "library": lib, "which": int(which)}}
    except Exception:
        return {"status": "error", "data": {"total_plays": 0, "library": {}, "which": int(which)}}


@router.get("/api/stats/dashboard")
def api_dashboard(user_id: Optional[str] = None, which: int = 1):
    w = 2 if int(which or 1) == 2 else 1
    with playback_source(w):
        return _stats_cached(("dashboard", str(user_id), w), 180,
                             lambda: _api_dashboard_calc(user_id, w))


@router.get("/api/stats/emby_sources")
def api_emby_sources():
    """仪表盘顶栏的「来源」信息：两台 Emby 是否可用、各叫什么、地址是什么。

    只暴露展示所需的最小信息，不含 api_key。
    """
    try:
        from app.core import emby_multi as em
    except Exception:
        return {"status": "error", "data": []}
    out = [{"which": 1, "name": "常规", "label": "常规",
            "url": em.public_host_of(1), "enabled": True}]
    try:
        if em.emby2_configured():
            out.append({"which": 2, "name": "追新", "label": "追新",
                        "url": em.public_host_of(2), "enabled": True})
    except Exception:
        pass
    return {"status": "success", "data": out, "emby2_enabled": len(out) > 1}


@router.get("/api/stats/libraries")
def api_get_libraries():
    try:
        user_id = get_admin_user_id()
        if not user_id: return {"status": "error", "data": []}

        def _work():
            res = media_api.get(f"/Users/{user_id}/Views", timeout=8)
            if res.status_code == 200:
                return {"status": "success", "data": [{"Id": i.get("Id"), "Name": i.get("Name"), "CollectionType": i.get("CollectionType", "unknown"), "Type": i.get("Type")} for i in res.json().get("Items", [])]}
            return {"status": "error", "data": []}

        return _stats_cached(("libs", str(user_id)), 600, _work)
    except Exception:
        pass
    return {"status": "error", "data": []}


@router.get("/api/stats/recent")
def api_recent_activity(user_id: Optional[str] = None, limit: int = 24, which: int = 1):
    w = 2 if int(which or 1) == 2 else 1
    """最近播放：同一条内容只保留最近一次。少量行 + 短缓存，避免整表搬运。"""
    def _work():
        try:
            where, params = get_base_filter(user_id)
            fetch_n = max(60, min(240, int(limit or 24) * 4))
            results = query_db(
                f"SELECT DateCreated, UserId, ItemId, ItemName, ItemType FROM PlaybackActivity {where} ORDER BY DateCreated DESC LIMIT ?",
                params + [fetch_n],
            )
            if not results: return {"status": "success", "data": []}
            user_map = get_user_map_local()
            data, seen = [], set()
            for row in results:
                item = dict(row)
                key = str(item.get('ItemId') or item.get('ItemName') or '')
                if key in seen:
                    continue
                seen.add(key)
                item['UserName'] = user_map.get(item['UserId'], "User")
                item['DisplayName'] = item.get('ItemName') or '未知记录'
                data.append(item)
                if len(data) >= max(1, int(limit or 24)):
                    break
            return {"status": "success", "data": data}
        except Exception:
            return {"status": "error", "data": []}
    with playback_source(w):
        return _stats_cached(("recent", str(user_id), int(limit or 24), w), 180, _work)


def _api_latest_media_calc(limit: int = 10, which: int = 1):
    """最近入库：按「剧」聚合，同一部剧只占一格。

    Emby /Items 按 DateCreated 倒序返回的是**单集**，新入库一整季时
    整个网格会被同一部剧的各集占满。这里多取原始条目后按剧名合并：
    一部剧一张卡（标「新增 N 集 / 更新至 SxxExx」），剩下的格子
    用其它剧和电影补满。

    which：取哪一台的入库（两台片库不同，切换来源时要分开取）。
    """
    try:
        limit = max(1, min(int(limit), 40))
        fetch = max(200, min(limit * 15, 600))
        params = {
            "Recursive": "true", "SortBy": "DateCreated", "SortOrder": "Descending",
            "IncludeItemTypes": "Movie,Episode", "Limit": fetch,
            "Fields": "ProductionYear,DateCreated,SeriesName,SeriesId,"
                      "ParentIndexNumber,IndexNumber",
            "MediaTypes": "Video",
        }
        res = _media_api_of(which).get("/Items", params=params, timeout=20)
        if res.status_code != 200:
            return {"status": "error", "data": []}
        items = (res.json() or {}).get("Items") or []

        groups = {}
        order = []
        for item in items:
            typ = item.get("Type")
            if typ not in ("Movie", "Episode"):
                continue
            created = str(item.get("DateCreated") or "")
            if typ == "Episode":
                series_name = str(item.get("SeriesName") or "").strip()
                key = ("series", series_name or str(item.get("SeriesId") or item.get("Id")))
                g = groups.get(key)
                if g is None:
                    g = {"Id": item.get("SeriesId") or item.get("Id"),
                         "Type": "Series",
                         "Name": series_name or item.get("Name") or "未知剧集",
                         "Year": item.get("ProductionYear"),
                         "DateCreated": created,
                         "EpisodeCount": 0,
                         "Seasons": set(),
                         "LatestSeason": 0, "LatestEpisode": 0}
                    groups[key] = g
                    order.append(key)
                g["EpisodeCount"] += 1
                try:
                    season = int(item.get("ParentIndexNumber") or 0)
                except (TypeError, ValueError):
                    season = 0
                try:
                    ep = int(item.get("IndexNumber") or 0)
                except (TypeError, ValueError):
                    ep = 0
                g["Seasons"].add(season)
                if (season, ep) >= (g["LatestSeason"], g["LatestEpisode"]):
                    g["LatestSeason"], g["LatestEpisode"] = season, ep
                if created > g["DateCreated"]:
                    g["DateCreated"] = created
            else:
                key = ("movie", str(item.get("Id")))
                if key in groups:
                    continue
                groups[key] = {"Id": item.get("Id"), "Type": "Movie",
                               "Name": item.get("Name") or "未知影片",
                               "Year": item.get("ProductionYear"),
                               "DateCreated": created,
                               "EpisodeCount": 1, "Seasons": set(),
                               "LatestSeason": 0, "LatestEpisode": 0}
                order.append(key)

        data = []
        for key in order:
            g = groups[key]
            seasons = sorted(x for x in g.pop("Seasons") if x)
            g["SeasonCount"] = len(seasons)
            if g["Type"] == "Series":
                season, ep = g.pop("LatestSeason"), g.pop("LatestEpisode")
                g["LatestLabel"] = ("S%02dE%02d" % (season, ep)) if season > 0 else (
                    ("E%02d" % ep) if ep > 0 else "")
            else:
                g.pop("LatestSeason", None)
                g.pop("LatestEpisode", None)
                g["LatestLabel"] = ""
            data.append(g)

        data.sort(key=lambda x: str(x.get("DateCreated") or ""), reverse=True)
        return {"status": "success", "data": data[:limit]}
    except Exception:
        return {"status": "error", "data": []}

@router.get("/api/stats/latest")
def api_latest_media(limit: int = 10, which: int = 1):
    try:
        lim = max(1, min(int(limit), 40))
    except Exception:
        lim = 10
    w = 2 if int(which or 1) == 2 else 1
    return _stats_cached(("latest", lim, w), 180, lambda: _api_latest_media_calc(lim, w))


def _live_sessions_calc():
    """拉当前在播会话（优先用 ActiveWithinSeconds 过滤，失败退回全量）。"""
    try:
        res = media_api.get("/Sessions?ActiveWithinSeconds=3600", timeout=6)
        if res.status_code != 200:
            res = media_api.get("/Sessions", timeout=6)
        if res.status_code == 200:
            return [s for s in (res.json() or []) if s.get("NowPlayingItem")]
    except Exception:
        pass
    return []


@router.get("/api/stats/live")
def api_live_sessions():
    # 5s TTL + 过期先回旧值后台刷新：顶栏轮询不再每 10s 卡在上游 3~4s
    return {"status": "success", "data": _stats_cached(("live_raw",), 5, _live_sessions_calc)}

@router.get("/api/live")
def api_live_sessions_legacy():
    return api_live_sessions()

@router.get("/api/stats/top_movies")
def api_top_movies(request: Request, user_id: Optional[str] = None, category: str = 'all', sort_by: str = 'count', which: int = 1):
    w = 2 if int(which or 1) == 2 else 1
    try:
        is_admin = bool((request.session.get('user') or {}).get('is_admin')) if request is not None else False
        if not is_admin:
            # 会员永远只看自己当前选中来源那台 Emby 的播放数据，忽略前端传入的
            # user_id / which，防止跨账号或跨来源串数据。
            _src_which = w
            try:
                from app.core import member_scope as _ms
                _s = _ms.active(request) or {}
                if _s.get("uid"):
                    user_id = str(_s.get("uid"))
                if _s.get("which") in (1, 2):
                    _src_which = int(_s.get("which"))
                else:
                    _src_which = w
            except Exception:
                pass
            if not user_id:
                uid = str((request.session.get('req_user') or {}).get('Id') or '')
                if not uid: raise HTTPException(status_code=401, detail='请先登录')
                user_id = uid
            w = _src_which if _src_which in (1, 2) else w
        where, params = get_base_filter(user_id)
        if category == 'Movie': where += " AND ItemType = 'Movie'"
        elif category == 'Episode': where += " AND ItemType = 'Episode'"

        def _work():
            top_sql = (
                "SELECT ItemName, ItemId, ItemType, COUNT(*) as PlayCount, SUM(PlayDuration) as TotalTime "
                f"FROM PlaybackActivity {where} GROUP BY ItemName, ItemId, ItemType "
                f"ORDER BY {'TotalTime' if sort_by == 'time' else 'PlayCount'} DESC LIMIT 350"
            )
            rows = query_db(top_sql, params) or []
            aggregated = {}
            for row in rows:
                row_dict = dict(row)
                clean = get_clean_name(row_dict.get('ItemName'), row_dict.get('ItemType', ''))
                slot = aggregated.setdefault(clean, {'ItemName': clean, 'ItemId': row_dict.get('ItemId'), 'PlayCount': 0, 'TotalTime': 0})
                slot['PlayCount'] = int(slot['PlayCount'] or 0) + int(row_dict.get('PlayCount') or 0)
                slot['TotalTime'] = int(slot['TotalTime'] or 0) + int(row_dict.get('TotalTime') or 0)
                if not slot.get('ItemId') and row_dict.get('ItemId'):
                    slot['ItemId'] = row_dict.get('ItemId')

            res = list(aggregated.values())
            res.sort(key=lambda x: x['TotalTime'] if sort_by == 'time' else x['PlayCount'], reverse=True)
            top_50 = res[:50]
            resolve_poster_ids(top_50, w)
            return {"status": "success", "data": top_50}

        with playback_source(w):
            return _stats_cached(("top_movies", str(user_id), category, sort_by, w), 300, _work)
    except Exception:
        return {"status": "error", "data": []}


@router.get("/api/stats/user_details")
def api_user_details(user_id: Optional[str] = None, which: int = 1):
    w = 2 if int(which or 1) == 2 else 1
    def _work():
        try:
            where, params = get_base_filter(user_id)
            h_data = {("%02d" % i): 0 for i in range(24)}
            total_plays = 0
            total_duration = 0
            hr = query_db(
                "SELECT substr(DateCreated,12,2) as h, COUNT(*) as c, SUM(PlayDuration) as dur "
                f"FROM PlaybackActivity {where} GROUP BY h ORDER BY h",
                params,
            ) or []
            for r in hr:
                c_n = int(r.get("c") or 0)
                dur = int(r.get("dur") or 0)
                total_plays += c_n
                total_duration += dur
                try:
                    hh = "%02d" % int(str(r.get("h") or "0"))
                except Exception:
                    hh = ""
                if hh in h_data:
                    h_data[hh] += c_n

            c_res = query_db(
                "SELECT COALESCE(ClientName, 'Unknown') as Client, COUNT(*) as Plays "
                f"FROM PlaybackActivity {where} GROUP BY ClientName ORDER BY Plays DESC LIMIT 10",
                params,
            )
            if c_res is None:
                c_res = query_db(
                    "SELECT COALESCE(Client, 'Unknown') as Client, COUNT(*) as Plays "
                    f"FROM PlaybackActivity {where} GROUP BY Client ORDER BY Plays DESC LIMIT 10",
                    params,
                )
            d_res = query_db(
                "SELECT COALESCE(DeviceName, 'Unknown') as Device, COUNT(*) as Plays "
                f"FROM PlaybackActivity {where} GROUP BY DeviceName ORDER BY Plays DESC LIMIT 10",
                params,
            )
            l_res = query_db(
                "SELECT DateCreated, ItemName, ItemId, ItemType, PlayDuration, COALESCE(ClientName, DeviceName) as Device, UserId "
                f"FROM PlaybackActivity {where} ORDER BY DateCreated DESC LIMIT 60",
                params,
            )
            if l_res is None:
                l_res = query_db(
                    "SELECT DateCreated, ItemName, ItemId, ItemType, PlayDuration, COALESCE(Client, DeviceName) as Device, UserId "
                    f"FROM PlaybackActivity {where} ORDER BY DateCreated DESC LIMIT 60",
                    params,
                )

            u_map = get_user_map_local()
            logs = []
            if l_res:
                for r in l_res:
                    l = dict(r)
                    l['UserName'] = u_map.get(l['UserId'], "User")
                    l['smart_poster'] = "/api/proxy/smart_image?item_id=%s&type=Primary%s" % (
                        l['ItemId'], "&which=2" if w == 2 else "")
                    logs.append(l)
                resolve_poster_ids(logs, w)

            overview = {
                "total_plays": total_plays,
                "total_duration": total_duration,
                "avg_duration": round(total_duration / total_plays) if total_plays else 0,
                "account_age_days": 1,
            }
            pref = {"movie_plays": 0, "episode_plays": 0}
            top_fav = None

            try:
                m_res = query_db(
                    "SELECT ItemType, COUNT(*) as c FROM PlaybackActivity "
                    f"{where} GROUP BY ItemType",
                    params,
                )
                if m_res:
                    for m in m_res:
                        if m.get('ItemType') == 'Movie': pref['movie_plays'] = int(m.get('c') or 0)
                        elif m.get('ItemType') == 'Episode': pref['episode_plays'] = int(m.get('c') or 0)
            except Exception:
                pass

            try:
                users, _err = get_users()
                earliest_dt = None
                target_uid = "" if (not user_id or user_id == 'all') else str(user_id)
                if users:
                    for u in users:
                        if target_uid and str(u.get("Id") or "") != target_uid:
                            continue
                        dc = u.get("DateCreated")
                        if not dc:
                            continue
                        m = re.search(r'(\d{4})-(\d{2})-(\d{2})', str(dc))
                        if m:
                            dt = datetime.datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                            if earliest_dt is None or dt < earliest_dt:
                                earliest_dt = dt
                    if earliest_dt is not None:
                        overview['account_age_days'] = max(1, (datetime.datetime.now() - earliest_dt).days)
            except Exception:
                pass

            try:
                raw_fav = query_db(
                    "SELECT ItemName, ItemId, ItemType, COUNT(*) as c, SUM(PlayDuration) as d "
                    f"FROM PlaybackActivity {where} GROUP BY ItemName, ItemId, ItemType ORDER BY d DESC LIMIT 80",
                    params,
                ) or []
                agg_fav = {}
                for r in raw_fav:
                    row_dict = dict(r)
                    clean = get_clean_name(row_dict.get('ItemName'), row_dict.get('ItemType', ''))
                    if clean not in agg_fav:
                        agg_fav[clean] = {"ItemName": clean, "ItemId": row_dict.get("ItemId"), "c": 0, "d": 0}
                    agg_fav[clean]["c"] += int(row_dict.get("c") or 0)
                    agg_fav[clean]["d"] += int(row_dict.get("d") or 0)
                top_fav = max(agg_fav.values(), key=lambda x: x['d']) if agg_fav else None
                if top_fav:
                    resolve_poster_ids([top_fav], w)
            except Exception:
                pass

            return {"status": "success", "data": {
                "hourly": h_data,
                "devices": [dict(r) for r in d_res] if d_res else [],
                "clients": [dict(r) for r in c_res] if c_res else [],
                "logs": logs,
                "overview": overview,
                "preference": pref,
                "top_fav": top_fav,
            }}
        except Exception:
            return {"status": "error", "data": {"hourly": {}, "devices": [], "clients": [], "logs": []}}
    with playback_source(w):
        return _stats_cached(("user_details", str(user_id), w), 300, _work)


@router.get("/api/stats/chart")
@router.get("/api/stats/trend")
def api_chart_stats(user_id: Optional[str] = None, dimension: str = 'day', which: int = 1):
    w = 2 if int(which or 1) == 2 else 1
    try:
        with playback_source(w):
            return _api_chart_stats_inner(user_id, dimension)
    except Exception:
        return {"status": "error", "data": {}}


def _api_chart_stats_inner(user_id: Optional[str], dimension: str):
    try:
        where, params = get_base_filter(user_id)
        # 🔥 时区修复
        if dimension == 'week': 
            sql = f"SELECT strftime('%Y-%W', substr(replace(DateCreated, 'T', ' '), 1, 19)) as Label, SUM(PlayDuration) as Duration FROM PlaybackActivity {where} AND DateCreated > date('now', 'localtime', '-120 days') GROUP BY Label ORDER BY Label"
        elif dimension == 'month': 
            sql = f"SELECT substr(replace(DateCreated, 'T', ' '), 1, 7) as Label, SUM(PlayDuration) as Duration FROM PlaybackActivity {where} AND DateCreated > date('now', 'localtime', '-365 days') GROUP BY Label ORDER BY Label"
        else: 
            sql = f"SELECT substr(replace(DateCreated, 'T', ' '), 1, 10) as Label, SUM(PlayDuration) as Duration FROM PlaybackActivity {where} AND DateCreated > date('now', 'localtime', '-30 days') GROUP BY Label ORDER BY Label"
            
        results = query_db(sql, params)
        data = {}
        if results:
            for r in results: data[r['Label']] = int(r['Duration'] or 0)
        return {"status": "success", "data": data}
    except: return {"status": "error", "data": {}}

@router.get("/api/stats/poster_data")
def api_poster_data(user_id: Optional[str] = None, period: str = 'all', which: int = 1):
    w = 2 if int(which or 1) == 2 else 1
    def _work():
        try:
            where_base, params = get_base_filter(user_id)
            date_filter = ""
            if period == 'week': date_filter = " AND DateCreated > date('now', 'localtime', '-7 days')"
            elif period == 'month': date_filter = " AND DateCreated > date('now', 'localtime', '-30 days')"
            scope_sql = where_base + date_filter
            all_where, all_params = get_base_filter('all')

            server_res = query_db(
                f"SELECT COUNT(*) as Plays FROM PlaybackActivity {all_where} {date_filter}",
                all_params,
            )
            server_plays = int(server_res[0]['Plays'] or 0) if server_res else 0

            summary = query_db(
                f"SELECT COUNT(*) as plays, SUM(PlayDuration) as dur FROM PlaybackActivity {scope_sql}",
                params,
            )
            total_plays = int(summary[0]["plays"] or 0) if summary else 0
            total_duration = int(summary[0]["dur"] or 0) if summary else 0

            daily_duration = defaultdict(int)
            day_rows = query_db(
                "SELECT substr(replace(DateCreated,'T',' '),1,10) as d, SUM(PlayDuration) as dur "
                f"FROM PlaybackActivity {scope_sql} GROUP BY d ORDER BY d",
                params,
            ) or []
            for r in day_rows:
                dkey = str(r.get("d") or "")
                if dkey:
                    daily_duration[dkey] += int(r.get("dur") or 0)

            late_night_record = None
            late_row = query_db(
                "SELECT DateCreated, ItemName, ItemType FROM PlaybackActivity "
                f"{scope_sql} AND substr(DateCreated,12,2) BETWEEN '02' AND '05' "
                "ORDER BY DateCreated DESC LIMIT 1",
                params,
            )
            if late_row:
                lr = dict(late_row[0])
                dc = str(lr.get("DateCreated") or "")
                m = re.search(r'[T\s](\d{2}):(\d{2})', dc)
                if m and dc[:10]:
                    late_night_record = {
                        "time": f"{m.group(1)}:{m.group(2)}",
                        "date": dc[:10][5:].replace('-', '月') + '日',
                        "name": get_clean_name(lr.get('ItemName'), lr.get('ItemType', '')),
                    }

            binge_day = None
            if daily_duration:
                max_day = max(daily_duration, key=daily_duration.get)
                max_dur = daily_duration[max_day]
                if max_dur > 3600:
                    binge_day = {"date": max_day[5:].replace('-', '月') + '日', "hours": round(max_dur / 3600, 1)}

            genres = []
            try:
                if user_id and user_id != 'all':
                    g_res = media_api.get(
                        f"/Users/{user_id}/Items",
                        params={"IncludeItemTypes": "Movie,Series", "Recursive": "true",
                                "SortBy": "DateCreated", "SortOrder": "Descending",
                                "Limit": 100, "Fields": "Genres"},
                        timeout=3,
                    ).json()
                    genre_counts = defaultdict(int)
                    for i in g_res.get("Items", []):
                        for g in i.get("Genres", []):
                            genre_counts[g] += 1
                    if genre_counts:
                        sorted_genres = sorted(genre_counts.items(), key=lambda x: x[1], reverse=True)[:3]
                        genres = [k for k, v in sorted_genres]
            except Exception:
                pass

            top_raw = query_db(
                "SELECT ItemName, ItemId, ItemType, COUNT(*) as c, SUM(PlayDuration) as dur "
                f"FROM PlaybackActivity {scope_sql} GROUP BY ItemName, ItemId, ItemType "
                "ORDER BY c DESC LIMIT 500",
                params,
            ) or []
            aggregated = {}
            for r in top_raw:
                rd = dict(r)
                clean = get_clean_name(rd.get('ItemName'), rd.get('ItemType', ''))
                slot = aggregated.setdefault(clean, {'ItemName': clean, 'ItemId': rd.get('ItemId'), 'Count': 0, 'Duration': 0})
                slot['Count'] += int(rd.get('c') or 0)
                slot['Duration'] += int(rd.get('dur') or 0)
            top_list = sorted(aggregated.values(), key=lambda x: x['Count'], reverse=True)
            top_10 = top_list[:10]
            resolve_poster_ids(top_10)

            return {
                "status": "success",
                "data": {
                    "plays": total_plays,
                    "hours": round(total_duration / 3600),
                    "server_plays": server_plays,
                    "top_list": top_10,
                    "mood_data": {
                        "late_night": late_night_record,
                        "binge_day": binge_day,
                        "genres": genres,
                    },
                },
            }
        except Exception:
            return {"status": "error", "data": {"plays": 0, "hours": 0}}
    with playback_source(w):
        return _stats_cached(("poster", str(user_id), period, w), 300, _work)


@router.get("/api/stats/top_users_list")
def api_top_users_list(period: str = 'all', which: int = 1):
    w = 2 if int(which or 1) == 2 else 1
    try:
        with playback_source(w):
            where_base, params = get_base_filter('all')
            return _api_top_users_list_inner(period, where_base, params)
    except Exception:
        return {"status": "error", "data": []}


def _api_top_users_list_inner(period: str, where_base: str, params: list):
    try:
        date_filter = ""
        # 🔥 时区修复
        if period == 'day': date_filter = " AND DateCreated >= date('now', 'localtime', 'start of day')"
        elif period == 'week': date_filter = " AND DateCreated >= date('now', 'localtime', '-7 days')"
        elif period == 'month': date_filter = " AND DateCreated >= date('now', 'localtime', 'start of month')"
        elif period == 'year': date_filter = " AND DateCreated >= date('now', 'localtime', 'start of year')"
            
        sql = f"SELECT UserId, COUNT(*) as Plays, SUM(PlayDuration) as TotalTime FROM PlaybackActivity {where_base} {date_filter} GROUP BY UserId ORDER BY TotalTime DESC LIMIT 10"
        res = query_db(sql, params)
        if not res: return {"status": "success", "data": []}
        user_map = get_user_map_local()
        hidden = cfg.get("hidden_users") or []
        data = []
        for row in res:
            if row['UserId'] in hidden: continue
            u = dict(row); u['UserName'] = user_map.get(u['UserId'], f"User {str(u['UserId'])[:5]}"); data.append(u)
            if len(data) >= 5: break
        return {"status": "success", "data": data}
    except: return {"status": "error", "data": []}

@router.get("/api/stats/badges")
def api_badges(user_id: Optional[str] = None, which: int = 1):
    w = 2 if int(which or 1) == 2 else 1
    def _work():
        try:
            where, params = get_base_filter(user_id)
            agg = query_db(
                "SELECT COUNT(*) as total, SUM(PlayDuration) as dur, "
                "SUM(CASE WHEN substr(DateCreated,12,2) BETWEEN '02' AND '05' THEN 1 ELSE 0 END) as night_c, "
                "SUM(CASE WHEN strftime('%w', replace(DateCreated,'T',' ')) IN ('0','6') THEN 1 ELSE 0 END) as weekd_c, "
                "SUM(CASE WHEN strftime('%w', replace(DateCreated,'T',' ')) IN ('1','2','3','4','5') "
                "AND substr(DateCreated,12,2) BETWEEN '09' AND '17' THEN 1 ELSE 0 END) as fish_c, "
                "SUM(CASE WHEN substr(DateCreated,12,2) BETWEEN '05' AND '08' THEN 1 ELSE 0 END) as morn_c, "
                "COUNT(DISTINCT ClientName) as clients_c, "
                "SUM(CASE WHEN ItemType='Movie' THEN 1 ELSE 0 END) as movies_c, "
                "SUM(CASE WHEN ItemType='Episode' THEN 1 ELSE 0 END) as eps_c "
                f"FROM PlaybackActivity {where}",
                params,
            )
            if not agg:
                return {"status": "success", "data": []}
            row = dict(agg[0])
            night_c = int(row.get("night_c") or 0)
            weekend_c = int(row.get("weekd_c") or 0)
            fish_c = int(row.get("fish_c") or 0)
            morning_c = int(row.get("morn_c") or 0)
            dur_total = int(row.get("dur") or 0)
            devices_n = int(row.get("clients_c") or 0)
            movies = int(row.get("movies_c") or 0)
            eps = int(row.get("eps_c") or 0)

            loyal = query_db(
                "SELECT ItemId, ItemName, COUNT(*) as c FROM PlaybackActivity "
                f"{where} GROUP BY ItemId, ItemName ORDER BY c DESC LIMIT 1",
                params,
            )

            badges = []
            if night_c >= 2: badges.append({"id": "night", "name": "深夜修仙", "icon": "fa-moon", "color": "text-indigo-500", "bg": "bg-indigo-100", "desc": "深夜是灵魂最自由的时刻"})
            if weekend_c >= 5: badges.append({"id": "weekend", "name": "周末狂欢", "icon": "fa-champagne-glasses", "color": "text-pink-500", "bg": "bg-pink-100", "desc": "工作日唯唯诺诺，周末重拳出击"})
            if dur_total > 180000: badges.append({"id": "liver", "name": "核心肝帝", "icon": "fa-fire", "color": "text-red-500", "bg": "bg-red-100", "desc": "阅片无数，肝度爆表"})
            if fish_c >= 5: badges.append({"id": "fish", "name": "带薪观影", "icon": "fa-fish", "color": "text-cyan-500", "bg": "bg-cyan-100", "desc": "工作是老板的，快乐是自己的"})
            if morning_c >= 2: badges.append({"id": "morning", "name": "晨练追剧", "icon": "fa-sun", "color": "text-amber-500", "bg": "bg-amber-100", "desc": "比你优秀的人，连看片都比你早"})
            if devices_n >= 2: badges.append({"id": "device", "name": "全平台制霸", "icon": "fa-gamepad", "color": "text-emerald-500", "bg": "bg-emerald-100", "desc": "手机、平板、电视，哪里都能看"})

            if loyal:
                lr = dict(loyal[0])
                if int(lr.get("c") or 0) >= 3:
                    safe_name = str(lr.get('ItemName') or '未知').split(' - ')[0][:10]
                    badges.append({"id": "loyal", "name": "N刷狂魔", "icon": "fa-repeat", "color": "text-teal-500", "bg": "bg-teal-100", "desc": f"对《{safe_name}》爱得深沉"})

            total = movies + eps
            if total > 10:
                if movies / total > 0.6: badges.append({"id": "movie_lover", "name": "电影鉴赏家", "icon": "fa-film", "color": "text-blue-500", "bg": "bg-blue-100", "desc": "沉浸在两小时的艺术光影世界"})
                elif eps / total > 0.6: badges.append({"id": "tv_lover", "name": "追剧狂魔", "icon": "fa-tv", "color": "text-purple-500", "bg": "bg-purple-100", "desc": "一集接一集，根本停不下来"})

            return {"status": "success", "data": badges}
        except Exception:
            return {"status": "success", "data": []}
    with playback_source(w):
        return _stats_cached(("badges", str(user_id), w), 300, _work)


@router.get("/api/stats/monthly_stats")
def api_monthly_stats(user_id: Optional[str] = None, which: int = 1):
    w = 2 if int(which or 1) == 2 else 1
    try:
        with playback_source(w):
            return _api_monthly_stats_inner(user_id)
    except Exception:
        return {"status": "error", "data": {}}


def _api_monthly_stats_inner(user_id: Optional[str]):
    try:
        where_base, params = get_base_filter(user_id)
        # 🔥 时区修复
        where = where_base + " AND DateCreated > date('now', 'localtime', '-12 months')"
        sql = f"SELECT substr(replace(DateCreated, 'T', ' '), 1, 7) as Month, SUM(PlayDuration) as Duration FROM PlaybackActivity {where} GROUP BY Month ORDER BY Month"
        results = query_db(sql, params); data = {}
        if results: 
            for r in results: data[r['Month']] = int(r['Duration'] or 0)
        return {"status": "success", "data": data}
    except: return {"status": "error", "data": {}}

@router.get("/api/stats/home")
def api_home_summary(which: int = 1, days: int = 7):
    """仪表盘预览版首屏：一次返回实时/片库/指标/近 N 日播放/动态/运营速览。"""
    try:
        from app.services import home_summary
        data = home_summary.build(which, days)
        return {"status": "success", "data": data}
    except Exception as e:
        return {"status": "error", "message": str(e)[:160], "data": {}}
