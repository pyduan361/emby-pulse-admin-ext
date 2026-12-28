import sqlite3
import threading
import time
import requests
import datetime
import concurrent.futures
import json
import re
import urllib.parse
from typing import Dict
from fastapi import APIRouter, Request
from pydantic import BaseModel
from app.core.config import cfg
from app.core.database import DB_PATH, query_db
# 🔥 引入核心适配器
from app.core.media_adapter import media_api
from app.core import client_rules as CR
from app.core.client_rules import canon_app, display_app, key_hit

router = APIRouter()

def ensure_blacklist_schema():
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        c = conn.cursor()
        c.execute('''CREATE TABLE IF NOT EXISTS client_blacklist (
                        app_name TEXT PRIMARY KEY,
                        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                    )''')
        cols = [r[1] for r in c.execute("PRAGMA table_info(client_blacklist)")]
        if "app_key" not in cols:
            c.execute("ALTER TABLE client_blacklist ADD COLUMN app_key TEXT")
        if "variants" not in cols:
            c.execute("ALTER TABLE client_blacklist ADD COLUMN variants TEXT")
        conn.commit()
        conn.close()
    except Exception as e:
        pass

ensure_blacklist_schema()

class BlacklistModel(BaseModel):
    app_name: str

# ---------------------------------------------------------------------------
# 黑名单按「软件」生效，而不是按「某个系统的字符串」生效。
# 同一款 App 在不同平台会上报不同写法，实测库里就有：
#   Hills(93) / Hills Windows(62)   —— 同一款播放器的手机端与 Windows 端
#   VidHub(36) / VidHub&quot;\       —— 后者还是带 HTML 实体的脏值
# 原来用 app_name.lower() 严格相等，封了 Hills 拦不住 Hills Windows。
# canon_app() 抹掉平台词 / 版本号 / 括号 / 分隔符，得到跨平台归一 key。
# ---------------------------------------------------------------------------
def _kv_rows(sql, params=()):
    """本地库直读（client_blacklist / session_snap / dev_map 都在本地）。"""
    try:
        conn = sqlite3.connect(DB_PATH, timeout=10)
        try:
            cur = conn.execute(sql, params)
            cols = [c[0] for c in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]
        finally:
            conn.close()
    except Exception:
        return []


def _collect_app_names() -> Dict[str, int]:
    """真实存在的软件名 -> 出现次数（session_snap 反映实际播放，权重最高）。"""
    counts: Dict[str, int] = {}
    for r in _kv_rows("SELECT client AS k, COUNT(DISTINCT session_id) AS n FROM session_snap "
                      "WHERE client IS NOT NULL AND client != '' GROUP BY client"):
        counts[str(r["k"])] = counts.get(str(r["k"]), 0) + int(r["n"] or 0)
    for r in _kv_rows("SELECT app_name AS k, COUNT(*) AS n FROM dev_map "
                      "WHERE app_name IS NOT NULL AND app_name != '' GROUP BY app_name"):
        counts[str(r["k"])] = counts.get(str(r["k"]), 0) + int(r["n"] or 0)
    # /Devices 的 AppName 只在缓存已热时并进来，避免打开联想框先等 4 秒
    try:
        for d in (_cc_get("devices", _DEV_TTL) or []):
            an = (d.get("AppName") or "").strip()
            if an:
                counts[an] = counts.get(an, 0) + 1
    except Exception:
        pass
    return counts


def _grouped_apps() -> Dict[str, dict]:
    """按 canonical key 聚合，再把「同名前缀」的脏分组并到一起。"""
    raw_groups: Dict[str, dict] = {}
    for raw, n in _collect_app_names().items():
        key = canon_app(raw)
        if not key:
            continue
        g = raw_groups.setdefault(key, {"key": key, "variants": {}, "count": 0})
        g["variants"][raw] = g["variants"].get(raw, 0) + int(n)
        g["count"] += int(n)

    # 被截断或带版本尾巴的写法会生成不同 key（afusektreleasep / afusektreleaseplayer），
    # 按「短 key 是长 key 前缀且不短于 5」并组，避免联想框里跳出同一款 App 的多条残片；
    # 但「基础名 + 模式词」（Infuse / Infuse-Direct / Infuse-Library）是三种独立写法，不并组
    groups: Dict[str, dict] = {}
    for key in sorted(raw_groups, key=len):
        g = raw_groups[key]
        target = None
        for exist in groups:
            if len(exist) >= 5 and key.startswith(exist):
                if key[len(exist):] in CR.MODE_TOKENS:
                    continue
                target = exist
                break
        if target:
            t = groups[target]
            for v, c in g["variants"].items():
                t["variants"][v] = t["variants"].get(v, 0) + c
            t["count"] += g["count"]
        else:
            groups[key] = g

    for g in groups.values():
        # 展示名优先取「归一后就是该软件本身」的写法里最短的那个（如 Infuse-Direct 取 Infuse-Direct），
        # 其余同族写法（前缀并入的残片 / 同 key 的平台写法）放到 variants 里展示；没有同 key 写法才退回最高频写法。
        base = [v for v in g["variants"] if canon_app(v) == g["key"]]
        if base:
            g["name"] = sorted(base, key=lambda v: (len(v), -g["variants"][v]))[0]
        else:
            g["name"] = max(g["variants"].items(), key=lambda kv: kv[1])[0]
    return groups


def _variants_for(key: str):
    g = _grouped_apps().get(key)
    if not g:
        return []
    return sorted(g["variants"].keys(), key=lambda v: -g["variants"][v])


def _blacklist_keys() -> set:
    """名单统一走 client_rules，保证页面与 15 秒守护线程看到同一份。"""
    return CR.blacklist_keys()


def _clean_list(names):
    """展示名清洗 + 去重，保持原有顺序。"""
    out = []
    for n in names or []:
        d = display_app(n)
        if d and d not in out:
            out.append(d)
    return out


_key_hit = key_hit  # 兼容既有调用点（判定规则统一在 core/client_rules）


@router.get("/api/clients/blacklist")
async def get_blacklist():
    rows = _kv_rows("SELECT app_name, app_key, variants, created_at FROM client_blacklist "
                    "ORDER BY created_at DESC")
    groups = _grouped_apps()
    out = []
    for r in rows:
        key = r.get("app_key") or canon_app(r.get("app_name"))
        variants = []
        try:
            variants = json.loads(r.get("variants") or "[]")
        except Exception:
            variants = []
        variants = _clean_list(variants) or _clean_list(_variants_for(key)) or [r.get("app_name")]
        g = groups.get(key) or {}
        out.append({
            "app_name": r.get("app_name"),
            "display": display_app(r.get("app_name"), True),
            "app_key": key,
            "variants": variants,
            "count": int(g.get("count") or 0),
            "created_at": r.get("created_at"),
        })
    return {"status": "success", "data": out}


@router.get("/api/clients/app_names")
async def list_app_names(q: str = "", limit: int = 12):
    """关键词 -> 真实软件候选（跨平台聚合），给黑名单输入框做联想。"""
    q = (q or "").strip().lower()
    blocked = _blacklist_keys()
    rows = []
    for key, g in _grouped_apps().items():
        variants = sorted(g["variants"].keys(), key=lambda v: -g["variants"][v])
        hay = (key + " " + " ".join(v.lower() for v in variants))
        if q and q not in hay:
            continue
        rows.append({
            "key": key,
            "name": display_app(g["name"], True),
            "variants": _clean_list(variants)[:6],
            "variant_count": len(_clean_list(variants)),
            "count": g["count"],
            "blocked": _key_hit(key, blocked, mode="contains"),  # 与 decide 一致：词中命中也算已封
            "verdict": CR.decide(g["name"])["verdict"],
        })
    rows.sort(key=lambda x: (0 if (q and x["key"].startswith(q)) else 1, -x["count"]))
    limit = max(1, min(int(limit or 12), 30))
    return {"status": "success", "data": rows[:limit]}


@router.post("/api/clients/blacklist")
async def add_blacklist(data: BlacklistModel):
    name = (data.app_name or "").strip()
    if not name:
        return {"status": "error", "message": "软件名不能为空"}
    key = canon_app(name)
    if not key:
        return {"status": "error", "message": "无法识别该软件名"}

    # 手动输入半截词（vid）后直接点「添加拦截」：若只可能对应一款软件，自动补全，
    # 否则三字以内的 key 会把同前缀的一串软件一起扫掉（黑名单 contains 三字即可匹配）。
    if len(key) < 4:
        groups = _grouped_apps()
        if key not in groups:
            cands = [k for k in groups if k.startswith(key)]
            if len(cands) == 1:
                key = cands[0]
                name = groups[key]["name"]
            elif len(cands) > 1:
                picks = "、".join(display_app(groups[k]["name"], True) for k in cands[:4])
                return {"status": "error",
                        "message": f"「{name}」匹配到多款软件（{picks}），请从下拉候选里选一个"}

    clean = []
    for v in [name] + _variants_for(key):
        d = display_app(v)
        if d and d not in clean:
            clean.append(d)
    variants = clean
    payload = json.dumps(variants, ensure_ascii=False)

    for r in _kv_rows("SELECT app_name, app_key FROM client_blacklist"):
        if (r.get("app_key") or canon_app(r.get("app_name"))) == key:
            query_db("UPDATE client_blacklist SET variants = ? WHERE app_name = ?",
                     (payload, r.get("app_name")))
            # 名单缓存 5s：写库后必须立即失效，否则新封禁最长 5s 不生效，
            # 叠加 15s 守护周期实际可拖到 20s（页面显示已封但人还在播）
            CR._bust()
            return {"status": "success", "app_name": r.get("app_name"), "app_key": key,
                    "variants": variants, "merged": True,
                    "message": f"[{r.get('app_name')}] 已在名单，已刷新已收录写法（{len(variants)} 个）"}

    try:
        query_db("INSERT INTO client_blacklist (app_name, app_key, variants) VALUES (?, ?, ?)",
                 (name, key, payload))
    except Exception:
        query_db("INSERT OR REPLACE INTO client_blacklist (app_name, app_key, variants) VALUES (?, ?, ?)",
                 (name, key, payload))
    CR._bust()  # 同上：新增封禁后立即让守护线程看到新名单
    # 加完立刻扫一遍并做持久拦截。等 15 秒守护的话，用户看到「已封」但人还在播；
    # 而且光踢一次没用（客户端会重连），所以要落到设备级拒绝。
    kicked = 0
    try:
        from app.services import admin_ops as _aops
        kicked = _aops.enforce_client_bans()
    except Exception:
        pass
    return {"status": "success", "app_name": name, "app_key": key, "variants": variants,
            "kicked": kicked,
            "message": f"已封杀 {name}，按软件名拦截（不限平台），已收录 {len(variants)} 种实际写法"
                       + (f"，已拦截 {kicked} 个设备" if kicked else "")}


@router.delete("/api/clients/blacklist/{app_name}")
async def delete_blacklist(app_name: str):
    """解除黑名单。

    删除走同步写库，且必须明确把成功/失败/「已不存在」告诉前端：
    之前无条件返回 success，前端又没看返回值，点删除时一旦失败（库忙/条目已没）
    页面既没反馈也不刷新，只能等整页自动刷新后才看到删掉。
    """
    name = urllib.parse.unquote(app_name).strip()
    key = canon_app(name)
    removed = 0
    try:
        for r in _kv_rows("SELECT app_name, app_key FROM client_blacklist"):
            if r.get("app_name") == name or (r.get("app_key") or canon_app(r.get("app_name"))) == key:
                query_db("DELETE FROM client_blacklist WHERE app_name = ?", (r.get("app_name"),))
                removed += 1
        if removed:
            CR._bust()  # 解封也要立即生效，否则解除后最长 5s 仍被误拦
    except Exception as e:
        return {"status": "error", "message": f"删除失败：{e}"}
    if not removed:
        return {"status": "error", "message": "该条目已不存在（可能已被删除），已刷新列表", "missing": True}
    return {"status": "success", "removed": removed, "message": f"已解除拦截 {name}"}

# ---------------------------------------------------------------------------
# 管控模式 / 白名单 / 待确认队列 / 共享号检测
#
# 模式说明：
#   blacklist（默认） 命中名单才拦 —— 原有行为
#   whitelist         只有名单内放行，其余一律拦 —— 默认拒绝
# 判定统一在 app/core/client_rules.py，守护线程每 15 秒按同一套规则踢人。
# ---------------------------------------------------------------------------

class ModeModel(BaseModel):
    mode: str


class WhitelistModel(BaseModel):
    app_name: str


class AutoEmbyModel(BaseModel):
    enabled: bool = True


@router.get("/api/clients/policy")
async def get_policy():
    return {"status": "success", "data": CR.stats(), "mode": CR.get_mode()}


@router.post("/api/clients/policy/mode")
async def set_policy_mode(data: ModeModel):
    """切换管控模式。

    切到白名单前必须已经有白名单。空名单切过去 = 全服 540 个账号一起被拦，
    所以这里直接拒绝，要求先执行「导入现有客户端」。
    """
    mode = (data.mode or "").strip().lower()
    if mode not in CR.MODES:
        return {"status": "error", "message": "模式只能是 blacklist 或 whitelist"}
    st = CR.stats()
    if mode == CR.MODE_WHITELIST and st["whitelist"] == 0:
        return {"status": "error",
                "message": "白名单为空。切过去会把所有客户端一起拦掉，请先点「导入现有客户端」"}
    CR.set_mode(mode)
    return {"status": "success", "data": CR.stats(),
            "message": ("已切换为白名单模式：名单外一律拒绝" if mode == CR.MODE_WHITELIST
                        else "已切换为黑名单模式")}


@router.get("/api/clients/ban-audit")
async def get_ban_audit(limit: int = 50):
    """真实拦截记录：命中名单且成功踢出的会话（守护线程/手动扫荡写入）。

    只记录正在播放的会话 —— 网页看数据不会产生 NowPlayingItem，不会被拦截也不会留痕。
    """
    limit = max(1, min(int(limit or 50), 200))
    rows = _kv_rows(
        "SELECT action, target, detail, source, created_at FROM admin_audit "
        "WHERE action = 'client_block' ORDER BY created_at DESC LIMIT ?", (limit,))
    out = []
    for r in rows:
        try:
            d = json.loads(r.get("detail") or "{}")
        except Exception:
            d = {}
        out.append({
            "client": r.get("target"),
            "username": d.get("user", ""),
            "device": d.get("device", ""),
            "device_id": d.get("device_id", ""),
            "reason": d.get("reason", ""),
            "session_id": d.get("session_id", ""),
            "source": r.get("source", ""),
            "created_at": r.get("created_at", ""),
        })
    return {"status": "success", "data": out, "count": len(out)}


@router.get("/api/clients/whitelist")
async def get_whitelist():
    return {"status": "success", "data": CR.list_whitelist()}


@router.post("/api/clients/whitelist")
async def add_whitelist_app(data: WhitelistModel):
    name = (data.app_name or "").strip()
    if not name:
        return {"status": "error", "message": "软件名不能为空"}
    try:
        r = CR.add_whitelist(name)
    except ValueError as e:
        return {"status": "error", "message": str(e)}
    return {"status": "success", **r,
            "message": f"已放行 {r['app_name']}（覆盖 {len(r['variants'])} 种写法）"}


@router.delete("/api/clients/whitelist/{app_name}")
async def del_whitelist_app(app_name: str):
    name = urllib.parse.unquote(app_name).strip()
    ok = CR.remove_whitelist(name)
    return {"status": "success" if ok else "error",
            "message": "已移出白名单" if ok else "白名单里没有这一项"}


@router.post("/api/clients/whitelist/seed")
async def seed_whitelist(dry_run: bool = False):
    """把当前出现过的客户端一次性导入白名单（切模式前的安全阀）。"""
    r = CR.seed_whitelist(dry_run=dry_run)
    if dry_run:
        msg = f"预览：将导入 {r['added']} 款客户端（跳过 {r['skipped_blacklist']} 条黑名单 key）"
    else:
        msg = f"已导入 {r['added']} 款客户端到白名单（跳过 {r['skipped_blacklist']} 条黑名单 key）"
    return {"status": "success", "data": r, "message": msg}


@router.get("/api/clients/auto-emby")
async def get_auto_emby():
    """「名字带 emby 的播放器自动加黑名单」开关状态 + 已自动登记的条目。"""
    on = CR.auto_emby_enabled()
    rows = [r for r in _kv_rows(
        "SELECT app_name, app_key, variants FROM client_blacklist ORDER BY created_at DESC")
        if CR.auto_emby_hit(r.get("app_name"))]
    return {"status": "success", "enabled": on, "count": len(rows),
            "data": [{"app_name": r.get("app_name"),
                      "display": display_app(r.get("app_name"), True),
                      "app_key": r.get("app_key") or canon_app(r.get("app_name"))}
                     for r in rows]}


@router.post("/api/clients/auto-emby")
async def set_auto_emby(data: AutoEmbyModel):
    """开关自动拦截。开启时立即把已出现过的 emby 系客户端写进名单。"""
    on = bool(data.enabled)
    CR.set_auto_emby(on)
    added = 0
    if on:
        try:
            added = CR.auto_seed_blacklist().get("added") or 0
        except Exception:
            pass
    return {"status": "success", "enabled": CR.auto_emby_enabled(), "added": added,
            "message": ("已开启：名字带 emby 的播放器（网页端除外）自动拦截"
                        + (f"，补登记 {added} 款" if added else ""))
            if on else "已关闭自动拦截，仅按手动名单"}


@router.post("/api/clients/auto-emby/scan")
def scan_auto_emby():
    """手动扫一遍当前设备表，把带 emby 的播放器补进黑名单并立即踢掉。"""
    names = []
    try:
        devices, _err = _fetch_devices()
        names = [(d.get("AppName") or "").strip() for d in (devices or [])]
    except Exception:
        pass
    CR.auto_seed_blacklist(extra_names=names)
    hits = CR.auto_emby_names(names)
    if hits and not CR.auto_emby_enabled():
        return {"status": "error", "message": "自动拦截已关闭，先把开关打开"}
    kicked = 0
    try:
        from app.services import admin_ops
        kicked = admin_ops.enforce_client_bans()
    except Exception:
        pass
    return {"status": "success", "found": hits, "kicked": kicked,
            "message": (f"扫到 {len(hits)} 款 emby 系播放器"
                        + (f"（{'、'.join(hits[:5])}）" if hits else "")
                        + f"，已踢出 {kicked} 个会话")}


@router.get("/api/clients/pending")
async def list_pending():
    rows = CR.list_seen("pending", 200)
    return {"status": "success", "data": rows,
            "mode": CR.get_mode(), "count": len(rows)}


@router.post("/api/clients/pending/{key}/{action}")
async def resolve_pending(key: str, action: str):
    try:
        r = CR.resolve_pending(key, action)
    except ValueError as e:
        return {"status": "error", "message": str(e)}
    msg = f"已放行 {r['name']}" if r["action"] == "allow" else f"已封禁 {r['name']}"
    return {"status": "success", **r, "message": msg}


def _mask_ip(ip: str) -> str:
    """IP 脱敏：IPv4 留前三段，IPv6 留前四段。"""
    s = str(ip or "")
    if not s:
        return ""
    if ":" in s:
        parts = s.split(":")
        return ":".join(parts[:4]) + ":***"
    parts = s.split(".")
    if len(parts) == 4:
        return ".".join(parts[:3]) + ".*"
    return s[:10] + "***"


@router.get("/api/clients/shared")
async def shared_accounts(days: int = 1, min_devs: int = 3, limit: int = 50):
    """账号共享画像：同一账号「同时播放设备数超限且持续够久」。

    口径：只算正在播放的会话（item_id 非空且 paused=0），按 device_id 去重，
    同一分钟设备数 >= min_devs 记一个超限分钟；连续超限分钟数最多的那段
    就是该账号的最长同播时长。默认 min_devs=3（即同时在线播放 > 2 台）。

    不再用 IP 判定：手机切 Wi-Fi/蜂窝、家庭宽带 NAT 都会让 IP 数虚高，
    而且「同 IP 多设备」恰恰是同一户人，不算共享。
    """
    days = max(1, min(int(days or 1), 7))
    min_devs = max(2, min(int(min_devs or 3), 10))
    limit = max(1, min(int(limit or 50), 200))
    since = (datetime.datetime.now() - datetime.timedelta(days=days)).strftime("%Y-%m-%d %H:%M")

    # 每个账号每个分钟的同时播放设备数（只看真在播、未暂停，按设备去重）
    rows = _kv_rows(
        "SELECT user_id, username, minute, COUNT(DISTINCT device_id) AS devs "
        "FROM session_snap "
        "WHERE minute >= ? AND user_id IS NOT NULL AND user_id != '' "
        "AND username IS NOT NULL AND username != '' "
        "AND device_id IS NOT NULL AND device_id != '' "
        "AND item_id IS NOT NULL AND item_id != '' AND paused = 0 "
        "GROUP BY user_id, username, minute HAVING devs >= ? "
        "ORDER BY user_id, minute", (since, min_devs))
    if not rows:
        return {"status": "success", "data": [], "days": days,
                "min_devs": min_devs, "count": 0}

    # 按账号聚合：连续超限分钟数（中间断 1 分钟重新计数）
    per: Dict[str, dict] = {}
    for r in rows:
        uid = str(r["user_id"])
        p = per.setdefault(uid, {"username": r["username"], "seq": []})
        p["seq"].append((str(r["minute"]), int(r["devs"] or 0)))

    out = []
    for uid, p in per.items():
        seq = sorted(p["seq"])
        run, best = [], None
        prev = None
        for minute, devs in seq:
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
        out.append({
            "user_id": uid,
            "username": p["username"],
            "max_devs": max_devs,
            "run_minutes": run_min,
            "hot_minutes": len(seq),
            "first_hot": first_min,
            "last_hot": last_min,
            "risk": "high" if max_devs >= 5 or run_min >= 60
                    else ("medium" if max_devs >= 3 or run_min >= 20 else "low"),
        })
    out.sort(key=lambda x: (-x["run_minutes"], -x["max_devs"]))
    out = out[:limit]
    if not out:
        return {"status": "success", "data": [], "days": days,
                "min_devs": min_devs, "count": 0}

    names = [o["username"] for o in out]
    ph = ",".join("?" * len(names))
    ip_rows = _kv_rows(
        "SELECT username, remote_ip AS ip, COUNT(*) AS n FROM session_snap "
        "WHERE minute >= ? AND username IN (" + ph + ") "
        "AND remote_ip IS NOT NULL AND remote_ip != '' "
        "GROUP BY username, remote_ip ORDER BY username, n DESC", (since, *names))
    cl_rows = _kv_rows(
        "SELECT username, client AS c, COUNT(DISTINCT device_id) AS d FROM session_snap "
        "WHERE minute >= ? AND username IN (" + ph + ") "
        "AND client IS NOT NULL AND client != '' "
        "GROUP BY username, client", (since, *names))
    agg_rows = _kv_rows(
        "SELECT username, COUNT(DISTINCT remote_ip) AS ip_total, "
        "COUNT(DISTINCT device_id) AS dev_total FROM session_snap "
        "WHERE minute >= ? AND username IN (" + ph + ") GROUP BY username",
        (since, *names))

    ip_map: Dict[str, list] = {}
    for r in ip_rows:
        ip_map.setdefault(r["username"], []).append(
            {"ip": _mask_ip(r["ip"]), "n": int(r["n"] or 0)})
    cl_map: Dict[str, list] = {}
    for r in cl_rows:
        cl_map.setdefault(r["username"], []).append(
            {"name": display_app(r["c"], True), "devices": int(r["d"] or 0)})
    agg_map = {r["username"]: (int(r["ip_total"] or 0), int(r["dev_total"] or 0))
               for r in agg_rows}

    for o in out:
        u = o["username"]
        ip_total, dev_total = agg_map.get(u, (0, 0))
        o["ip_total"] = ip_total
        o["dev_total"] = dev_total
        o["ips"] = ip_map.get(u, [])[:8]
        o["clients"] = sorted(cl_map.get(u, []), key=lambda x: -x["devices"])[:6]
    return {"status": "success", "data": out, "days": days,
            "min_devs": min_devs, "count": len(out)}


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

_DEV_TTL = 300.0      # 设备列表变化慢（2192 台），5 分钟内复用
_DEV_STALE = 3600.0   # 过期后先返回旧值 + 后台刷新（/Devices 冷拉一次实测 10s）
_SESS_TTL = 8.0       # 在线状态要跟手，只挡同屏多请求
_DIST_TTL = 300.0     # 历史分布（远端 SQL 实测 2.3s，变化慢，5 分钟足够）
_DEV_LOCK = threading.Lock()
_DEV_REFRESHING = False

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


def _refresh_devices_bg():
    """后台刷新设备列表：成功后写回缓存，失败保留旧值。"""
    global _DEV_REFRESHING
    try:
        items = None
        try:
            from app.services import bot_user as _bu
            shared = _bu._emby_devices_items()
            if shared:
                items = shared
        except Exception:
            pass
        if items is None:
            res = media_api.get("/Devices", timeout=_CC_UPSTREAM_TIMEOUT)
            if res.status_code == 200:
                items = res.json().get("Items", []) or []
        if items:
            _cc_set("devices", items)
    except Exception:
        pass
    finally:
        with _DEV_LOCK:
            _DEV_REFRESHING = False


def _fetch_devices():
    """返回 (items, err)。复用 bot 已缓存的 Emby 设备表，避免两边各拉一次。

    设备表 2192 台、上游 /Devices 冷拉一次实测 10s，是全站最慢的上游请求。
    过期后不再同步等：先返回旧值（最多 _DEV_STALE 秒）并由后台线程刷新，
    只有完全没缓存时才同步拉一次。
    """
    global _DEV_REFRESHING
    now = time.time()
    with _CC_LOCK:
        hit = _CC_CACHE.get("devices")
    if hit is not None:
        age = now - hit[0]
        if age <= _DEV_TTL:
            return hit[1], None
        if age <= _DEV_STALE:
            with _DEV_LOCK:
                if not _DEV_REFRESHING:
                    _DEV_REFRESHING = True
                    threading.Thread(target=_refresh_devices_bg, daemon=True,
                                     name="clients-dev-refresh").start()
            return hit[1], None
    try:
        from app.services import bot_user as _bu
        shared = _bu._emby_devices_items()
        if shared:
            _cc_set("devices", shared)
            return shared, None
    except Exception:
        pass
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
def get_clients_data(request: Request):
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

        verdict = CR.decide(app_name)
        table_data.append({
            "id": d_id,
            "name": d.get("Name") or "未知设备",
            "app_name": app_name,
            "last_active": last_active,
            "last_user": last_user,
            "is_active": is_active,
            "is_blocked": verdict["verdict"] == "blocked",
            "verdict": verdict["verdict"],
            "blocked_reason": verdict["reason"],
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
        "policy": CR.stats(),
    }


@router.get("/api/clients/device_deny")
def list_device_deny():
    """列出设备级拒绝名单（持久拦截的落地形式）。

    Emby 的「删除设备」只删记录，客户端会立刻重连 —— 真正拦住的是把它写进
    用户策略的设备白名单（EnableAllDevices=False）。这里把这份名单摊开，
    方便管理员确认「到底拦住没有」以及手动解封。

    两台 Emby 的 UserId 不同，所以先按身份把 uid 归到它所属的实例，再回查
    用户名（原来只查常规，追新的记录永远显示空名字）。
    """
    out = []
    try:
        from app.services import admin_ops as _aops
        from app.core.media_adapter import media_api as _m1
        from app.core.media_adapter import media_api2 as _m2
        rows = _kv_rows("SELECT key, value FROM client_policy WHERE key LIKE 'devdeny:%'")
        for r in rows:
            uid = str(r.get("key") or "").split("devdeny:", 1)[-1]
            ids = [x for x in (str(r.get("value") or "").split(",")) if x.strip()]
            if not ids:
                continue
            name, which, locked = "", 1, False
            for w, api in ((1, _m1), (2, _m2)):
                try:
                    rr = api.get(f"/Users/{uid}", timeout=(2.0, 5.0))
                    if rr.status_code == 200:
                        j = rr.json() or {}
                        name = j.get("Name") or ""
                        pol = j.get("Policy") or {}
                        which = w
                        # 白名单空了 = 这个账号所有设备都进不来，不只是被踢那一台
                        locked = (pol.get("EnableAllDevices") is False
                                  and not (pol.get("EnabledDevices") or []))
                        break
                except Exception:
                    continue
            out.append({"user_id": uid, "name": name, "devices": ids,
                        "which": which, "locked_all": locked})
    except Exception as e:
        return {"status": "error", "message": str(e)}
    return {"status": "success", "data": out, "count": len(out)}


@router.post("/api/clients/device_deny/release")
async def release_device_deny(payload: dict):
    """解除设备级拒绝。device_id 留空 = 该用户全部解除。"""
    uid = str(payload.get("user_id") or "").strip()
    did = str(payload.get("device_id") or "").strip()
    which = int(payload.get("which") or 1)
    if not uid:
        return {"status": "error", "message": "缺少 user_id"}
    from app.services import admin_ops as _aops
    r = _aops.release_device_deny(uid, did, which=which)
    if not r.get("ok"):
        return {"status": "error", "message": r.get("message") or "解除失败"}
    return {"status": "success", "message": "已解除设备拒绝（恢复允许该设备登录）",
            "denied": r.get("denied")}


@router.post("/api/clients/execute_block")
def execute_block():
    """按「软件」扫荡：同一 App 各平台写法一起注销。

    原来 /Devices 用 timeout=5（甚至 2），而该接口 617KB 实测 3.3~4.1s，
    慢一点就整批静默失败；现在复用 _fetch_devices 的缓存与 (3.5,12) 超时。
    """
    mode = CR.get_mode()
    if mode == CR.MODE_BLACKLIST and not CR.blacklist_keys():
        return {"status": "success", "message": "当前黑名单为空，无设备被阻断"}
    if mode == CR.MODE_WHITELIST and not CR.whitelist_keys():
        return {"status": "error",
                "message": "白名单为空，拒绝执行——会把所有设备一起注销"}

    devices, err = _fetch_devices()
    if err is not None:
        return {"status": "error", "message": f"读取设备列表失败: {err}"}

    blocked_count = 0
    failed = 0
    hit_variants = set()
    new_pending = set()
    for d in (devices or []):
        app_name = d.get("AppName") or ""
        if not app_name:
            continue
        verdict = CR.decide(app_name)
        if verdict["verdict"] != "blocked":
            continue
        try:
            media_api.delete("/Devices", params={"Id": d.get("Id")}, timeout=(3.5, 15.0))
            blocked_count += 1
            hit_variants.add(app_name)
            if verdict["reason"] == "not_in_whitelist":
                new_pending.add(app_name)
        except Exception:
            failed += 1

    # 白名单模式下被拒的新客户端进待确认队列，等人放行或直接封
    for name in sorted(new_pending):
        try:
            CR.record_seen(name, verdict="pending")
        except Exception:
            pass

    with _CC_LOCK:                 # 设备状态已变，让页面立刻刷新
        _CC_CACHE.pop("devices", None)

    detail = "\u3001".join(sorted(hit_variants)[:6]) or "\u65e0\u5339\u914d\u8bbe\u5907"
    msg = f"扫荡完成：命中 {blocked_count} 台设备并强制注销（{detail}）"
    if failed:
        msg += f"；{failed} 台注销失败"
    if new_pending:
        msg += f"；{len(new_pending)} 个新客户端已进待确认队列"
    return {"status": "success", "message": msg,
            "blocked": blocked_count, "variants": sorted(hit_variants),
            "pending": len(new_pending), "mode": mode}
