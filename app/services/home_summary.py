"""首页（仪表盘）预览版聚合数据（/api/stats/home）。

一次返回首屏需要的全部真实数据，前端只做渲染：
- NOW PLAYING：实时会话数、今日并发峰值（live_peak 表按天记录）、今日播放与昨日同期差
- MEDIA LIBRARY：电影 / 剧集 / 集数，今日新增入库数、最近入库时间
- 四个指标：在库用户（今日新增、已绑定）、24h 活跃（活跃率、较昨日）、
  待处理工单（超 24h 数、最早等待时长）、茉莉币余额（今日发放 / 核销）
- 近 N 日播放柱（默认 7 日）、最近动态、移动端运营速览（到期 / 风控 / 批量任务）

按 (which, days) 缓存 20 秒；任一子项失败只影响该项，不拖垮整个首屏。
"""
import datetime
import re
import sqlite3
import threading
import time

from app.core.config import DB_PATH
from app.core.database import query_db, playback_source

_TTL = 20.0
_CACHE = {}
_LOCK = threading.Lock()
_PEAK_READY = False
_WEEKDAYS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
_TICKET_STATUS = {0: "待处理", 1: "处理中", 2: "已解决", 3: "已忽略"}


def _rows(sql, args=()):
    """统一返回 dict 行。

    query_db 在 API 模式（播放统计）返回 APIRow，但在 SQLite 模式（emby_user_links /
    tg_bindings / users_meta 等非播放表）返回的是 sqlite3.Row —— 没有 .get()。
    下面各分项都按 dict 取值，这里必须先归一化，否则整块首屏直接 500。
    """
    try:
        rows = query_db(sql, args) or []
    except Exception:
        return []
    out = []
    for r in rows:
        if isinstance(r, dict):
            out.append(r)
        else:
            try:
                out.append(dict(r))
            except Exception:
                continue
    return out


def _scalar(sql, args=()):
    r = _rows(sql, args)
    if not r:
        return 0
    try:
        d = dict(r[0])
        v = next(iter(d.values()))
        return int(float(v or 0))
    except Exception:
        return 0


def _now():
    return datetime.datetime.now()


def _local_dt(v):
    """Emby 的 UTC ISO 时间 → 北京时间 datetime；无法解析返回 None。"""
    s = str(v or "").strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})", s)
    if not m:
        return None
    try:
        dt = datetime.datetime(*[int(x) for x in m.groups()])
    except Exception:
        return None
    if s.endswith("Z") or "+00:00" in s or "+0000" in s:
        dt += datetime.timedelta(hours=8)
    return dt


# --------------------------------------------------------------------------
# 实时并发峰值（按天持久化，重启不丢）
# --------------------------------------------------------------------------
def _ensure_peak():
    global _PEAK_READY
    if _PEAK_READY:
        return
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS live_peak ("
            "day TEXT NOT NULL, which INTEGER NOT NULL, "
            "peak INTEGER DEFAULT 0, peak_at TEXT DEFAULT '', "
            "PRIMARY KEY (day, which))"
        )
        conn.commit()
        conn.close()
        _PEAK_READY = True
    except Exception:
        pass


def note_live_peak(which, count):
    """记录某台当天的并发峰值；只在创新高时写入。"""
    try:
        w = 2 if int(which or 1) == 2 else 1
        n = int(count or 0)
        if n <= 0:
            return
        _ensure_peak()
        day = datetime.date.today().isoformat()
        hm = _now().strftime("%H:%M")
        conn = sqlite3.connect(DB_PATH, timeout=15)
        row = conn.execute("SELECT peak FROM live_peak WHERE day=? AND which=?", (day, w)).fetchone()
        if not row or n > int(row[0] or 0):
            conn.execute(
                "INSERT INTO live_peak(day, which, peak, peak_at) VALUES (?,?,?,?) "
                "ON CONFLICT(day, which) DO UPDATE SET peak=excluded.peak, peak_at=excluded.peak_at",
                (day, w, n, hm),
            )
            conn.commit()
        conn.close()
    except Exception:
        pass


def get_live_peak(which):
    try:
        _ensure_peak()
        day = datetime.date.today().isoformat()
        conn = sqlite3.connect(DB_PATH, timeout=15)
        row = conn.execute("SELECT peak, peak_at FROM live_peak WHERE day=? AND which=?",
                           (day, 2 if int(which or 1) == 2 else 1)).fetchone()
        conn.close()
        if row:
            return int(row[0] or 0), str(row[1] or "")
    except Exception:
        pass
    return 0, ""


# --------------------------------------------------------------------------
# 各子项
# --------------------------------------------------------------------------
def _live_now(which):
    try:
        from app.routers import analytics as A
        w = 2 if int(which or 1) == 2 else 1
        key = A._LIVE_KEY if w == 1 else "%s:%d" % (A._LIVE_KEY, w)
        # 复用实时会话的 5s 缓存（过期先给旧值后台刷新）：首屏和 /api/stats/live_sessions
        # 是同一个 30s 轮询周期里发的，原来各打一次上游 /Sessions，Emby 慢时白等两遍。
        lst = A._swr(key, lambda: A._build_live_sessions(w),
                     ttl=A._LIVE_TTL, stale=A._LIVE_STALE)
        note_live_peak(which, len(lst))
        return len(lst)
    except Exception:
        return None


def _plays_today(which):
    """今天已发生的播放次数，以及昨日同一时刻前的次数（算较昨日差）。"""
    now = _now()
    today = now.date()
    yday = today - datetime.timedelta(days=1)
    with playback_source(which):
        a = _scalar(
            "SELECT COUNT(*) c FROM PlaybackActivity WHERE DateCreated >= ?",
            (today.isoformat() + " 00:00:00",),
        )
        b = _scalar(
            "SELECT COUNT(*) c FROM PlaybackActivity WHERE DateCreated >= ? AND DateCreated <= ?",
            (yday.isoformat() + " 00:00:00", yday.isoformat() + " " + now.strftime("%H:%M:%S")),
        )
    return a, a - b


def _active_users(which):
    """近 24h 活跃人数、上一个 24h 活跃人数。"""
    now = _now()
    s1 = (now - datetime.timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    s2 = (now - datetime.timedelta(hours=48)).strftime("%Y-%m-%d %H:%M:%S")
    with playback_source(which):
        cur = _scalar("SELECT COUNT(DISTINCT UserId) c FROM PlaybackActivity WHERE DateCreated > ?", (s1,))
        prev = _scalar("SELECT COUNT(DISTINCT UserId) c FROM PlaybackActivity WHERE DateCreated > ? AND DateCreated <= ?", (s2, s1))
    return cur, prev


def _library_freshness(which):
    """最近入库：今日新增（电影+剧集）与最近一条入库时间。"""
    try:
        from app.routers import stats as S
        api = S._media_api_of(which)
        r = api.get(
            "/Items",
            params={
                "Recursive": "true", "IncludeItemTypes": "Movie,Series",
                "SortBy": "DateCreated", "SortOrder": "Descending",
                "Limit": 50, "Fields": "DateCreated",
            },
            timeout=8,
        )
        if r is None or getattr(r, "status_code", 0) != 200:
            return {"ok": False, "new_today": 0, "latest_at": ""}
        items = (r.json() or {}).get("Items") or []
        today = datetime.date.today()
        new_today = 0
        latest_at = ""
        for it in items:
            dt = _local_dt(it.get("DateCreated"))
            if not dt:
                continue
            if not latest_at:
                latest_at = dt.strftime("%H:%M")
            if dt.date() == today:
                new_today += 1
        return {"ok": True, "new_today": new_today, "latest_at": latest_at}
    except Exception:
        return {"ok": False, "new_today": 0, "latest_at": ""}


def _library(which):
    try:
        from app.routers import stats as S
        dash = S._stats_cached(("dashboard", "None", int(which)), 180,
                               lambda: S._api_dashboard_calc(None, int(which)))
        lib = ((dash or {}).get("data") or {}).get("library") or {}
    except Exception:
        lib = {}
    fresh = {"ok": False, "new_today": 0, "latest_at": ""}
    try:
        from app.routers import stats as S
        fresh = S._stats_cached(("home_libfresh", int(which)), 300, lambda: _library_freshness(which))
    except Exception:
        pass
    try:
        from app.core import emby_multi as em
        instances = 2 if em.emby2_configured() else 1
    except Exception:
        instances = 1
    return {
        "movie": int(lib.get("movie") or 0),
        "series": int(lib.get("series") or 0),
        "episode": int(lib.get("episode") or 0),
        "ok": bool(lib.get("ok")),
        "instances": instances,
        "new_today": int((fresh or {}).get("new_today") or 0),
        "latest_at": str((fresh or {}).get("latest_at") or ""),
        "fresh_ok": bool((fresh or {}).get("ok")),
    }


def _source_users(which):
    """当前台的 Emby 用户列表（只读缓存，绝不在首屏请求里同步等上游 /Users）。

    常规台 /Users 1.7MB，平时 2s，拥堵时实测 40~60s。这里是首屏聚合的必经
    路径，一旦同步等一次就会把整块仪表盘拖成「加载中」；缓存由预热线程与
    users_cache 的后台刷新负责填充，退化为空列表也比卡住请求好。
    """
    try:
        from app.core import users_cache as uc
        if int(which) == 2:
            data, _err = uc.get_users2(nonblock=True)
        else:
            data, _err = uc.get_users(nonblock=True)
        return list(data or [])
    except Exception:
        return []


def _link_map():
    """任意 Emby uid → 规范主键。"""
    m = {}
    for r in _rows("SELECT primary_id, emby1_id, emby2_id FROM emby_user_links"):
        p = str(r.get("primary_id") or "")
        for k in ("primary_id", "emby1_id", "emby2_id"):
            v = str(r.get(k) or "")
            if v:
                m[v] = p or v
    return m


def _users_stats(which, id2canon):
    from app.core import personal
    us = _source_users(which)
    today = datetime.date.today()
    today_s = today.isoformat()
    ids = set()
    new_today = 0
    for u in us:
        uid = str(u.get("Id") or "")
        if not uid:
            continue
        ids.add(uid)
        try:
            b = personal.born_str(u)
            if b and str(b)[:10] == today_s:
                new_today += 1
        except Exception:
            pass

    bound_ids = set()
    for r in _rows("SELECT user_id, chat_id FROM tg_bindings"):
        if str(r.get("chat_id") or "").strip() and str(r.get("user_id") or "").strip():
            bound_ids.add(str(r.get("user_id")))
    bound_canon = {id2canon.get(b, b) for b in bound_ids}
    bound = sum(1 for uid in ids if id2canon.get(uid, uid) in bound_canon)

    total = len(ids)
    active, prev_active = _active_users(which)
    rate = round(active * 100.0 / total, 1) if total else 0

    # 7 天内到期（只看当前台、未禁用）
    exp_map = {}
    for r in _rows("SELECT user_id, expire_date FROM users_meta WHERE expire_date IS NOT NULL AND expire_date != ''"):
        exp_map[str(r.get("user_id"))] = str(r.get("expire_date") or "")
    disabled = set()
    for u in us:
        if (u.get("Policy") or {}).get("IsDisabled"):
            disabled.add(str(u.get("Id") or ""))
    expiring = 0
    for uid in ids:
        exp = exp_map.get(uid) or exp_map.get(id2canon.get(uid, uid), "")
        if not exp:
            continue
        if uid in disabled:
            continue
        try:
            d = datetime.datetime.strptime(exp[:10], "%Y-%m-%d").date()
        except Exception:
            continue
        if today <= d <= today + datetime.timedelta(days=7):
            expiring += 1

    return {
        "ids": ids,
        "total": total,
        "new_today": new_today,
        "bound": bound,
        "active_24h": active,
        "active_rate": rate,
        "active_delta": active - prev_active,
        "expiring_7d": expiring,
    }


def _tickets_stats():
    rows = _rows("SELECT status, created_at FROM support_tickets")
    if not rows:
        return {"pending": 0, "overdue": 0, "earliest_hours": 0}
    now = _now()
    pending = 0
    overdue = 0
    oldest = None
    for r in rows:
        try:
            st = int(r.get("status") or 0)
        except Exception:
            st = 0
        if st not in (0, 1):
            continue
        pending += 1
        dt = None
        try:
            dt = datetime.datetime.strptime(str(r.get("created_at") or "")[:19], "%Y-%m-%d %H:%M:%S")
        except Exception:
            dt = None
        if dt is not None:
            age_h = max(0.0, (now - dt).total_seconds() / 3600.0)
            if age_h >= 24:
                overdue += 1
            if oldest is None or age_h > oldest:
                oldest = age_h
    return {
        "pending": pending,
        "overdue": overdue,
        "earliest_hours": int(round(oldest or 0)),
    }


def _coins_stats(id2canon):
    seen = {}
    for r in _rows("SELECT user_id, points FROM users_meta"):
        uid = str(r.get("user_id") or "")
        if not uid:
            continue
        c = id2canon.get(uid, uid)
        p = int(r.get("points") or 0)
        if c not in seen or p > seen[c]:
            seen[c] = p
    balance = sum(seen.values())
    today = datetime.date.today().isoformat()
    issued = _scalar("SELECT COALESCE(SUM(amount), 0) s FROM point_logs WHERE substr(created_at,1,10) = ? AND amount > 0", (today,))
    used = -_scalar("SELECT COALESCE(SUM(amount), 0) s FROM point_logs WHERE substr(created_at,1,10) = ? AND amount < 0", (today,))
    return {"balance": balance, "issued_today": issued, "used_today": used}


def _week_bars(which, days):
    days = 7 if int(days or 7) < 7 else min(30, int(days))
    today = datetime.date.today()
    start = today - datetime.timedelta(days=days - 1)
    counts = {}
    with playback_source(which):
        rows = _rows(
            "SELECT substr(DateCreated,1,10) d, COUNT(*) c FROM PlaybackActivity WHERE DateCreated >= ? GROUP BY d",
            (start.isoformat() + " 00:00:00",),
        )
    for r in rows:
        counts[str(r.get("d") or "")[:10]] = int(r.get("c") or 0)
    out = []
    for i in range(days):
        day = start + datetime.timedelta(days=i)
        out.append({
            "label": _WEEKDAYS[day.weekday()],
            "date": day.strftime("%m-%d"),
            "iso": day.isoformat(),
            "plays": counts.get(day.isoformat(), 0),
            "today": day == today,
        })
    return out


def _activity(which, names):
    events = []

    def _push(ts, icon, tone, main, rest):
        ts = str(ts or "")
        if not ts:
            return
        hm = ts[11:16] if len(ts) >= 16 else ts
        today = datetime.date.today().isoformat()
        when = hm if ts[:10] == today else (ts[5:10] if len(ts) >= 10 else hm)
        events.append({"ts": ts, "icon": icon, "tone": tone, "main": main, "rest": rest, "time": when})

    # 最近播放
    try:
        with playback_source(which):
            pv = _rows(
                "SELECT DateCreated, UserId, ItemName FROM PlaybackActivity ORDER BY DateCreated DESC LIMIT 6"
            )
        for r in pv:
            nm = names.get(str(r.get("UserId") or ""), "") or "用户"
            item = str(r.get("ItemName") or "未知内容")[:26]
            _push(r.get("DateCreated"), "play", "info", nm, " 播放了 " + item)
    except Exception:
        pass

    # 最近工单
    for r in _rows("SELECT username, category, status, created_at FROM support_tickets ORDER BY created_at DESC LIMIT 3"):
        who = str(r.get("username") or "会员")
        cat = str(r.get("category") or "其他")
        st = _TICKET_STATUS.get(int(r.get("status") or 0), "待处理")
        _push(r.get("created_at"), "bubble", "amber", who + " 提交了工单", " · " + cat + "（" + st + "）")

    # 最近执行的任务
    try:
        from app.services import task_runs
        for r in task_runs.recent(limit=3):
            nm = str(r.get("name") or "任务")
            st = task_runs.status_label(r.get("status"))
            _push(r.get("finished_at"), "bolt", "ink", nm, " " + st + (" · " + str(r.get("detail") or "")[:30] if r.get("detail") else ""))
    except Exception:
        pass

    # 新用户
    try:
        from app.core import personal
        recent_new = []
        for u in _source_users(which):
            b = personal.born_str(u)
            if b and str(b)[:10] == datetime.date.today().isoformat():
                recent_new.append((str(b).replace("T", " ")[:19], str(u.get("Name") or "")))
        recent_new.sort(reverse=True)
        for ts, nm in recent_new[:3]:
            _push(ts, "user", "ok", nm or "新用户", " 加入 " + _source_name(which) + "厅")
    except Exception:
        pass

    events.sort(key=lambda e: e["ts"], reverse=True)
    out = []
    for e in events[:6]:
        out.append({k: e[k] for k in ("icon", "tone", "main", "rest", "time")})
    return out


def _source_name(which):
    return "追新" if int(which) == 2 else "常规"


def _batch_info():
    """当前/最近一次批量任务（内存里的运行中任务优先）。"""
    try:
        from app.routers import users as ur
        with ur._BATCH_JOBS_LOCK:
            runs = [dict(j) for j in ur._BATCH_JOBS.values() if j.get("state") == "running"]
        if runs:
            j = runs[0]
            total = int(j.get("total") or 0)
            done = int(j.get("done") or 0)
            return {
                "running": True, "job_id": j.get("id") or "", "name": j.get("title") or "批量任务",
                "done": done, "total": total,
                "pct": round(done * 100.0 / total, 1) if total else 0,
                "ok": int(j.get("ok") or 0), "failed": int(j.get("failed") or 0),
            }
    except Exception:
        pass
    try:
        from app.services import task_runs
        last = task_runs.last_batch()
        if last:
            ex = last.get("extra_obj") or {}
            payload = ex.get("payload") if isinstance(ex, dict) else {}
            total = int((payload or {}).get("total") or ex.get("total") or 0) if isinstance(ex, dict) else 0
            ok = int(ex.get("ok") or 0) if isinstance(ex, dict) else 0
            failed = int(ex.get("failed") or 0) if isinstance(ex, dict) else 0
            done = ok + failed
            return {
                "running": False, "job_id": last.get("task_id") or "",
                "name": last.get("name") or "批量任务",
                "done": done, "total": total or done,
                "pct": round(done * 100.0 / (total or done), 1) if done else 0,
                "ok": ok, "failed": failed,
                "at": str(last.get("finished_at") or "")[11:16],
                "status": task_runs.status_label(last.get("status")),
            }
    except Exception:
        pass
    return None


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------
def _build(which, days):
    w = 2 if int(which or 1) == 2 else 1
    id2canon = _link_map()
    names = {}
    for u in _source_users(w):
        names[str(u.get("Id") or "")] = str(u.get("Name") or "")

    # 实时
    live_n = _live_now(w)
    peak, peak_at = get_live_peak(w)
    if live_n is not None:
        live_count, live_ok = live_n, True
        if live_count > peak:
            peak, peak_at = live_count, _now().strftime("%H:%M")
    else:
        live_count, live_ok = 0, False
    plays_today, plays_delta = (0, 0)
    try:
        plays_today, plays_delta = _plays_today(w)
    except Exception:
        pass

    users = _users_stats(w, id2canon)
    tickets = _tickets_stats()
    coins = _coins_stats(id2canon)
    lib = _library(w)
    bars = _week_bars(w, days)
    activity = _activity(w, names)
    batch = _batch_info()
    risk = 0
    try:
        risk = _scalar("SELECT COUNT(*) c FROM user_gate WHERE state = 'paused'")
    except Exception:
        risk = 0

    try:
        from app.core import emby_multi as em
        instances = 2 if em.emby2_configured() else 1
    except Exception:
        instances = 1

    return {
        "which": w,
        "source_name": _source_name(w),
        "instances": instances,
        "updated_at": _now().strftime("%H:%M"),
        "live": {
            "ok": live_ok,
            "count": live_count,
            "peak": peak,
            "peak_at": peak_at,
            "today_plays": plays_today,
            "plays_delta": plays_delta,
        },
        "library": lib,
        "users": {
            "total": users["total"],
            "new_today": users["new_today"],
            "bound": users["bound"],
            "unbound": max(0, users["total"] - users["bound"]),
            "active_24h": users["active_24h"],
            "active_rate": users["active_rate"],
            "active_delta": users["active_delta"],
            "expiring_7d": users["expiring_7d"],
        },
        "tickets": tickets,
        "coins": coins,
        "risk": risk,
        "bars": bars,
        "activity": activity,
        "batch": batch,
    }


_REFRESHING = set()


def _store(key, val):
    with _LOCK:
        if len(_CACHE) > 16:
            _CACHE.clear()
        _CACHE[key] = (time.time(), val)


def _refresh_bg(key):
    """后台单飞重建：同一 (which, days) 同时只跑一份，别被多个轮询打爆。"""
    try:
        val = _build(key[0], key[1])
        _store(key, val)
    except Exception:
        pass
    finally:
        with _LOCK:
            _REFRESHING.discard(key)


def build(which=1, days=7):
    """首屏聚合：20s 内直接命中；过期先回旧值、后台重建（stale-while-revalidate）。

    一次完整聚合要串着等上游（实时会话 / 片库 / 用户 / 播放次数），Emby 一慢
    就是 5~10s；仪表盘每 30s 轮询一次恰好每次都踩在冷缓存上。这里改成过期先
    返回那次的结果，重建丢给后台线程，请求线程不再为上游抖动买单。
    """
    key = (2 if int(which or 1) == 2 else 1, 7 if int(days or 7) < 7 else min(30, int(days)))
    now = time.time()
    with _LOCK:
        hit = _CACHE.get(key)
        if hit and now - hit[0] <= _TTL:
            return hit[1]
    if hit:
        with _LOCK:
            if key in _REFRESHING:
                return hit[1]
            _REFRESHING.add(key)
        threading.Thread(target=_refresh_bg, args=(key,), daemon=True,
                         name="home-refresh").start()
        return hit[1]
    try:
        val = _build(key[0], key[1])
        _store(key, val)
        return val
    except Exception:
        with _LOCK:
            hit = _CACHE.get(key)
        if hit:
            return hit[1]
        raise
