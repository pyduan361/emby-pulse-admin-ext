"""双 Emby 播放统计合并（日报 / 周报 / 榜单 / 海报统一口径）。

生产播放数据走 API 穿透（playback_data_mode=api），每台 Emby 的 PlaybackActivity
各自独立：同一个用户在两台是不同的 UserId，同一部片在两台是不同的 ItemId。
只查默认那台（常规）时，追新的播放量会整块漏掉；这里把「两台相加」的口径集中起来：

- 是否合并：仅 API 模式且追新已配置时逐台查询（SQLite 模式只有本地一张表，不能重复算）。
- 次数 / 时长：两台各自统计后相加。
- 活跃人数 / 活跃用户榜：UserId 先解析成用户名（同名视为同一人）再去重 / 合并。
- 热门内容：两台按片名合并后重新排序。
"""
import datetime
import logging
import time

from app.core.config import cfg
from app.core.database import query_db as _db_query, playback_source
from app.core import emby_multi as em

logger = logging.getLogger("uvicorn")

_NAME_CACHE = {"at": 0.0, "map": {}}


def dual_enabled() -> bool:
    """是否把两台 Emby 的播放数据相加：API 穿透模式 + 追新已配置。"""
    try:
        mode = str(cfg.get("playback_data_mode") or "sqlite").strip().lower()
        return mode == "api" and em.emby2_configured()
    except Exception:
        return False


def servers() -> list:
    return [1, 2] if dual_enabled() else [1]


def cell(row, key, default=None):
    """兼容 dict / APIRow / sqlite3.Row 的取值。"""
    if row is None:
        return default
    try:
        v = row[key]
    except Exception:
        try:
            v = row.get(key, default)
        except Exception:
            v = default
    return default if v is None else v


def each(sql, args=(), q=None):
    """按台各跑一次 SQL，返回 [(which, rows), ...]。

    非合并模式只跑一次并返回 [(1, rows)]，保持原来的单台行为。
    """
    q = q or _db_query
    if not dual_enabled():
        return [(1, q(sql, args) or [])]
    out = []
    for w in (1, 2):
        try:
            with playback_source(w):
                rows = q(sql, args) or []
        except Exception as e:
            logger.warning(f"[双服合并] 实例{w}播放统计查询失败: {type(e).__name__}: {e}")
            rows = []
        out.append((w, rows))
    return out


def sum_field(sql, args=(), field="c", q=None) -> int:
    """同一标量（次数 / 时长）两台相加。"""
    total = 0.0
    for _w, rows in each(sql, args, q=q):
        if not rows:
            continue
        try:
            total += float(cell(rows[0], field, 0) or 0)
        except Exception:
            pass
    return int(round(total))


def clear_cache():
    _NAME_CACHE["at"] = 0.0
    _NAME_CACHE["map"] = {}


def user_name_map(max_age=300) -> dict:
    """两台用户 Id → 用户名，用于跨台认出「同一个人」。"""
    now = time.time()
    if _NAME_CACHE["map"] and now - _NAME_CACHE["at"] < max_age:
        return _NAME_CACHE["map"]
    m = {}
    for w in servers():
        try:
            users = em._fetch_users(w) or []
        except Exception:
            users = []
        for u in users:
            try:
                uid = str(u.get("Id") or "")
                nm = str(u.get("Name") or "")
            except Exception:
                continue
            if uid and nm:
                m[uid] = nm
    if m:
        _NAME_CACHE["at"] = now
        _NAME_CACHE["map"] = m
    return m


def resolve_name(uid, name_map=None, q=None) -> str:
    """UserId → 用户名：优先实时用户表，其次按映射表反查（已从 Emby 删除的用户）。"""
    uid = str(uid or "")
    if not uid:
        return ""
    nm = ""
    try:
        src = name_map if name_map is not None else user_name_map()
        nm = str(src.get(uid) or "")
    except Exception:
        nm = ""
    if nm:
        return nm
    try:
        row = em.link_row_by_uid(uid, q or _db_query)
        if row:
            nm = str(row.get("name") or "")
    except Exception:
        nm = ""
    return nm


def person_key(uid, name="") -> str:
    """跨台同人合并键：同名即同人；认不出名字时退回映射后的规范 uid。"""
    nm = str(name or "").strip().lower()
    if nm:
        return "n:" + nm
    uid = str(uid or "").strip()
    if not uid:
        return ""
    try:
        cid = str(em.canonical_uid(uid) or uid)
    except Exception:
        cid = uid
    return "u:" + cid


def active_users(where, params=(), q=None, name_map=None) -> int:
    """合并两台后的活跃人数：同名用户在两台只算 1 人。"""
    q = q or _db_query
    if not dual_enabled():
        rows = q(f"SELECT COUNT(DISTINCT UserId) AS c FROM PlaybackActivity {where}", params)
        return int(cell(rows[0], "c", 0) or 0) if rows else 0
    nm_map = name_map if name_map is not None else user_name_map()
    keys = set()
    for _w, rows in each(f"SELECT DISTINCT UserId AS uid FROM PlaybackActivity {where}", params, q=q):
        for r in (rows or []):
            uid = str(cell(r, "uid", "") or "")
            if not uid:
                continue
            keys.add(person_key(uid, resolve_name(uid, nm_map, q)))
    return len(keys)


def top_users(where, params=(), limit=5, q=None, name_map=None) -> list:
    """合并两台的活跃用户榜：同名用户两台时长相加。返回 [{name, secs}] 降序。"""
    if not dual_enabled():
        return []
    q = q or _db_query
    nm_map = name_map if name_map is not None else user_name_map()
    agg = {}
    for _w, rows in each(
            f"SELECT UserId AS uid, SUM(PlayDuration) AS t FROM PlaybackActivity {where} "
            "GROUP BY UserId ORDER BY t DESC", params, q=q):
        for r in (rows or []):
            uid = str(cell(r, "uid", "") or "")
            if not uid:
                continue
            nm = resolve_name(uid, nm_map, q) or "Unknown User"
            k = person_key(uid, "" if nm == "Unknown User" else nm)
            slot = agg.get(k)
            if slot is None:
                slot = agg[k] = {"name": nm, "secs": 0}
            try:
                slot["secs"] += int(cell(r, "t", 0) or 0)
            except Exception:
                pass
    return sorted(agg.values(), key=lambda x: -(x.get("secs") or 0))[:limit]


def top_items(where, params=(), limit=10, q=None) -> list:
    """合并两台的播放内容榜：同名内容两台次数相加。返回 [(ItemName, count)]。"""
    if not dual_enabled():
        return []
    agg = {}
    for _w, rows in each(
            f"SELECT ItemName AS nm, COUNT(*) AS c FROM PlaybackActivity {where} "
            "GROUP BY ItemName ORDER BY c DESC", params, q=q):
        for r in (rows or []):
            nm = str(cell(r, "nm", "") or "").strip()
            if not nm:
                continue
            try:
                c = int(cell(r, "c", 0) or 0)
            except Exception:
                c = 0
            agg[nm] = agg.get(nm, 0) + c
    return sorted(agg.items(), key=lambda kv: -kv[1])[:limit]


def window_duration(start_dt, end_dt, q=None) -> int:
    """窗口 [start_dt, end_dt] 内实际播放秒数：两台各自按重叠秒数裁剪后相加。"""
    S = start_dt.timestamp()
    E = end_dt.timestamp()
    if E <= S:
        return 0
    lo = datetime.datetime.fromtimestamp(S - 6 * 3600).strftime("%Y-%m-%d %H:%M:%S")
    hi = end_dt.strftime("%Y-%m-%d %H:%M:%S")
    sql = ("SELECT DateCreated, PlayDuration FROM PlaybackActivity "
           "WHERE DateCreated >= ? AND DateCreated <= ? "
           "ORDER BY DateCreated LIMIT 4000")
    total = 0.0
    for _w, rows in each(sql, (lo, hi), q=q):
        for r in (rows or []):
            try:
                t = datetime.datetime.strptime(
                    str(cell(r, "DateCreated", ""))[:19], "%Y-%m-%d %H:%M:%S").timestamp()
                d = float(cell(r, "PlayDuration", 0) or 0)
            except Exception:
                continue
            if d <= 0:
                continue
            a = t if t > S else S
            b = t + d
            if b > E:
                b = E
            if b > a:
                total += b - a
    return int(round(total))


def member_user_ids(uid, q=None) -> dict:
    """面板侧 uid → 两台 Emby 各自的 UserId：{1: id1, 2: id2}（查不到时沿用原值）。"""
    u = str(uid or "").strip()
    out = {1: u, 2: u}
    if not u:
        return out
    try:
        row = em.link_row_by_uid(u, q or _db_query)
        if row:
            e1 = str(row.get("emby1_id") or "").strip()
            e2 = str(row.get("emby2_id") or "").strip()
            if e1:
                out[1] = e1
            if e2:
                out[2] = e2
    except Exception:
        pass
    return out
