"""共享号统计：两台 Emby（常规 / 追新）合并口径。

同一面板账号在两台 Emby 上各有一个原始 UserId（emby_user_links 维护
emby1_id / emby2_id / primary_id）。共享号检测必须按「面板账号」合并统计：
  · 同一分钟同时在播的设备数 = 该账号两台全部原始 UserId 下的 device_id 并集；
  · 同一台设备（device_id 相同）即使两台都有会话也只算一台；
  · 只有正在播放（item_id 非空且 paused=0）的会话计入，暂停/浏览不算；
  · 同一分钟设备数 >= min_devs 记为一个超限分钟；连续超限分钟数达到阈值
    才判定共享号（中间断 1 分钟重新计数）。

会话快照由 tools/_session_snap.py 同时采集两台 Emby，行里带 srv（'1'/'2'）；
升级前的历史行没有 srv，按 '1'（常规台）处理，与旧行为一致。
"""
from __future__ import annotations

import sqlite3
import time


def _db_path(path=None):
    if path:
        return str(path)
    try:
        from app.core.database import DB_PATH as _p
        return str(_p or "")
    except Exception:
        return ""


def _norm_name(name):
    return str(name or "").strip().lower()


def _load_links(conn):
    """读取 emby_user_links，返回 (uid→canon, name_key→canon, canon→显示名)。"""
    canon_of, name_canon, canon_name = {}, {}, {}
    try:
        rows = conn.execute(
            "SELECT name, name_key, emby1_id, emby2_id, primary_id FROM emby_user_links"
        ).fetchall()
    except Exception:
        rows = []
    for row in rows:
        name, nk, e1, e2, pid = (list(row) + [None] * 5)[:5]
        canon = str(pid or e1 or e2 or "").strip()
        if not canon:
            continue
        for raw in (pid, e1, e2):
            s = str(raw or "").strip()
            if s:
                canon_of[s] = canon
        nm = str(name or "").strip()
        if nm:
            canon_name.setdefault(canon, nm)
        key = _norm_name(nk or nm)
        if key:
            name_canon.setdefault(key, canon)
    return canon_of, name_canon, canon_name


def analyze(minutes=30, min_devs=3, min_minutes=1, db_path=None, limit=100):
    """按面板账号合并统计同时播放画像。

    返回按 (连续分钟数, 同时设备数) 倒序的列表，每项同时带展示字段与处置字段：
      user_id（规范主键）、username、max_devs/devs、run_minutes/minutes_run、
      hot_minutes、first_hot/last_hot（最佳连续区间首尾分钟）、
      servers（涉及台号，如 ['1','2']）、ip_total、dev_total、ips、clients。
    """
    path = _db_path(db_path)
    if not path:
        return []
    try:
        minutes = max(1, int(minutes))
    except Exception:
        minutes = 30
    try:
        min_devs = max(2, int(min_devs or 3))
    except Exception:
        min_devs = 3
    try:
        min_minutes = max(1, int(min_minutes or 1))
    except Exception:
        min_minutes = 1
    since = time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() - minutes * 60))
    try:
        conn = sqlite3.connect(path, timeout=5)
    except Exception:
        return []
    try:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(session_snap)")}
        if not cols:
            return []

        def _col(name, default="''"):
            return name if name in cols else "%s" % default

        # 老库/测试精简表可能没有 remote_ip / client / srv / username，逐列降级
        sel = ["user_id", "minute", "device_id",
               _col("username"), _col("remote_ip"), _col("client"), _col("srv", "'1'")]
        where = ["minute >= ?", "user_id IS NOT NULL", "user_id != ''",
                 "device_id IS NOT NULL", "device_id != ''"]
        if "item_id" in cols:
            where += ["item_id IS NOT NULL", "item_id != ''"]
        if "paused" in cols:
            where.append("paused = 0")
        sql = "SELECT %s FROM session_snap WHERE %s ORDER BY minute" % (
            ",".join(sel), " AND ".join(where))
        try:
            rows = conn.execute(sql, (since,)).fetchall()
        except Exception:
            rows = []
        canon_of, name_canon, canon_name = _load_links(conn)
    finally:
        try:
            conn.close()
        except Exception:
            pass

    acc = {}
    for uid, minute, dev, uname, ip, client, srv in rows:
        uid = str(uid or "").strip()
        dev = str(dev or "").strip()
        minute = str(minute or "")[:16]
        if not (uid and dev and len(minute) >= 16):
            continue
        uname = str(uname or "").strip()
        canon = (canon_of.get(uid)
                 or (name_canon.get(_norm_name(uname)) if uname else "")
                 or uid)
        a = acc.get(canon)
        if a is None:
            a = acc[canon] = {
                "names": {}, "minute_devs": {}, "ips": {}, "client_devs": {},
                "devs": set(), "ipset": set(), "srvs": set(),
            }
        if uname:
            a["names"][uname] = a["names"].get(uname, 0) + 1
        a["minute_devs"].setdefault(minute, set()).add(dev)
        ip = str(ip or "").strip()
        if ip:
            a["ips"][ip] = a["ips"].get(ip, 0) + 1
            a["ipset"].add(ip)
        cl = str(client or "").strip()
        if cl:
            a["client_devs"].setdefault(cl, set()).add(dev)
        a["devs"].add(dev)
        a["srvs"].add(str(srv or "1").strip() or "1")

    out = []
    for canon, a in acc.items():
        hot = sorted((m, len(ds)) for m, ds in a["minute_devs"].items()
                     if len(ds) >= min_devs)
        if not hot:
            continue
        run, best, prev = [], None, None
        for minute, devs in hot:
            contiguous = False
            if prev is not None:
                try:
                    t0 = time.mktime(time.strptime(prev, "%Y-%m-%d %H:%M"))
                    t1 = time.mktime(time.strptime(minute, "%Y-%m-%d %H:%M"))
                    contiguous = abs(t1 - t0) <= 61
                except Exception:
                    contiguous = False
            if not contiguous:
                run = []
            run.append((minute, devs))
            prev = minute
            cur = (len(run), max(d for _m, d in run), run[0][0], run[-1][0])
            if best is None or (cur[0], cur[1]) > (best[0], best[1]):
                best = cur
        if not best:
            continue
        run_min, max_devs, first_min, last_min = best
        if run_min < min_minutes:
            continue
        if a["names"]:
            uname = sorted(a["names"].items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
        else:
            uname = canon_name.get(canon) or canon
        ips = sorted(({"ip": k, "n": v} for k, v in a["ips"].items()),
                     key=lambda x: (-x["n"], x["ip"]))[:8]
        clients = sorted(({"key": k, "devices": len(v)} for k, v in a["client_devs"].items()),
                         key=lambda x: (-x["devices"], x["key"]))[:6]
        out.append({
            "user_id": canon,
            "username": uname,
            "max_devs": max_devs,
            "devs": max_devs,
            "run_minutes": run_min,
            "minutes_run": run_min,
            "hot_minutes": len(hot),
            "first_hot": first_min,
            "last_hot": last_min,
            "first_minute": first_min,
            "minute": last_min,
            "servers": sorted(a["srvs"]),
            "ip_total": len(a["ipset"]),
            "dev_total": len(a["devs"]),
            "ips": ips,
            "clients": clients,
        })
    out.sort(key=lambda x: (-x["run_minutes"], -x["max_devs"], str(x["username"])))
    if limit:
        try:
            out = out[:max(1, int(limit))]
        except Exception:
            pass
    return out


def account_targets(uid, db_path=None):
    """账号在两台 Emby 上的 (which, raw_uid) 列表。

    优先查 emby_user_links（emby1_id → 1、emby2_id → 2）；查不到映射时按
    session_snap 最近一条记录的 srv 推断所属实例（再不行按常规台）。
    永远至少返回一项，调用方不必判空。
    """
    uid = str(uid or "").strip()
    if not uid:
        return []
    path = _db_path(db_path)
    link = None
    srv = ""
    if path:
        try:
            conn = sqlite3.connect(path, timeout=3)
            try:
                try:
                    lcols = {str(r[1]) for r in conn.execute("PRAGMA table_info(emby_user_links)")}
                    if lcols:
                        row = conn.execute(
                            "SELECT primary_id, emby1_id, emby2_id FROM emby_user_links "
                            "WHERE primary_id = ? OR emby1_id = ? OR emby2_id = ? LIMIT 1",
                            (uid, uid, uid)).fetchone()
                        if row:
                            link = [str(x or "").strip() for x in row]
                except Exception:
                    link = None
                if link is None:
                    try:
                        scols = {str(r[1]) for r in conn.execute("PRAGMA table_info(session_snap)")}
                        if "srv" in scols:
                            r2 = conn.execute(
                                "SELECT srv FROM session_snap WHERE user_id = ? "
                                "ORDER BY minute DESC LIMIT 1", (uid,)).fetchone()
                            if r2 and str(r2[0] or "").strip():
                                srv = str(r2[0]).strip()
                    except Exception:
                        pass
            finally:
                conn.close()
        except Exception:
            link = None
    if link:
        pid, e1, e2 = (link + ["", "", ""])[:3]
        out = []
        if e1:
            out.append((1, e1))
        if e2:
            out.append((2, e2))
        if out:
            # primary_id 若与 e1/e2 都不同（历史异常数据），也纳入处置
            if pid and pid not in (e1, e2):
                out.append((2 if srv == "2" else 1, pid))
            return out
    return [(2 if srv == "2" else 1, uid)]
