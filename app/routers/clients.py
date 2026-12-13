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

router = APIRouter()

def ensure_blacklist_schema():
    try:
        conn = sqlite3.connect(DB_PATH)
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
_PLATFORM_TOKENS = {
    "ios", "ipados", "iphone", "ipad", "ipod",
    "android", "androidtv", "atv", "tvbox",
    "harmony", "harmonyos", "harmonyosnext", "ohos", "hmos",
    "tvos", "appletv", "tv",
    "windows", "win", "win10", "win11", "uwp",
    "macos", "mac", "osx", "darwin", "linux", "xbox", "ps4", "ps5",
    "web", "browser", "chrome", "safari", "edge", "firefox",
    "mobile", "tablet", "phone", "pad", "client", "for", "on", "the", "app",
}
_VERSION_RE = re.compile(r"v?\d+(?:[._]\d+)*")
_ENTITY_RE = re.compile(r"&[a-z]+;|&#\d+;", re.I)


def canon_app(name) -> str:
    """把「软件名 + 平台 + 版本」压成跨平台归一 key。"""
    if not name:
        return ""
    raw = str(name)
    if "%" in raw:                                   # AfuseKt%2F%28Linux%3BAndroid%29 这类编码脏值
        try:
            raw = urllib.parse.unquote_plus(raw)
        except Exception:
            pass
    s = _ENTITY_RE.sub(" ", raw)                     # &quot; 之类的脏值
    s = s.strip().lower()
    s = re.sub(r"[\([【（].*?[\)]】）]", " ", s)   # 括号说明
    s = re.sub(r"[-_/|\u00b7+]+", " ", s)             # 分隔符 -> 空格
    s = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", " ", s)    # 其余符号 / emoji
    toks = [x for x in s.split() if x and x not in _PLATFORM_TOKENS]
    toks = [x for x in toks if not _VERSION_RE.fullmatch(x)]
    key = "".join(toks)
    return key or re.sub(r"\s+", "", s) or raw.strip().lower()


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
    # 按「短 key 是长 key 前缀且不短于 5」并组，避免联想框里跳出同一款 App 的多条残片
    groups: Dict[str, dict] = {}
    for key in sorted(raw_groups, key=len):
        g = raw_groups[key]
        target = None
        for exist in groups:
            if len(exist) >= 5 and key.startswith(exist):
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
        g["name"] = max(g["variants"].items(), key=lambda kv: kv[1])[0]
    return groups


def _variants_for(key: str):
    g = _grouped_apps().get(key)
    if not g:
        return []
    return sorted(g["variants"].keys(), key=lambda v: -g["variants"][v])


def _blacklist_keys() -> set:
    keys = set()
    for r in _kv_rows("SELECT app_name, app_key FROM client_blacklist"):
        keys.add(r.get("app_key") or canon_app(r.get("app_name")))
    keys.discard("")
    return keys


def display_app(name, strip_platform: bool = False) -> str:
    """展示名洗干净：URL 编码、HTML 实体、括号里的平台说明。

    strip_platform=True 时再去掉尾部的平台词（Hills Windows -> Hills、Fileball TV -> Fileball），
    只用于「软件名」本身；变体列表保留平台词，方便看清是哪个端的写法。
    """
    s = str(name or "").strip()
    if "%" in s:
        try:
            s = urllib.parse.unquote_plus(s)
        except Exception:
            pass
    s = _ENTITY_RE.sub("", s)
    s = re.sub(r"[\(\uff08]\s*(?:linux|android|ios|ipados|tvos|windows|harmony)[^\)\uff09]*[\)\uff09]",
               "", s, flags=re.I)
    s = re.sub(r"[-_/|\u00b7]+", " ", s).strip()
    if strip_platform:
        parts = s.split()
        while len(parts) > 1 and parts[-1].lower() in _PLATFORM_TOKENS:
            parts.pop()
        s = " ".join(parts)
    return s.strip(" \t\\/|-_\u00b7") or str(name or "").strip()


def _clean_list(names):
    """展示名清洗 + 去重，保持原有顺序。"""
    out = []
    for n in names or []:
        d = display_app(n)
        if d and d not in out:
            out.append(d)
    return out


def _key_hit(key: str, keys) -> bool:
    """归一 key 命中判定：全等，或前缀包含（处理被截断、带版本尾巴的写法）。"""
    if not key:
        return False
    if key in keys:
        return True
    for k in keys:
        if len(k) >= 4 and len(key) >= 4 and (key.startswith(k) or k.startswith(key)):
            return True
    return False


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
            "blocked": _key_hit(key, blocked),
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
    # 否则 key 太短（<4）不参与前缀匹配，封了也不生效。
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
            return {"status": "success", "app_name": r.get("app_name"), "app_key": key,
                    "variants": variants, "merged": True,
                    "message": f"[{r.get('app_name')}] 已在名单，已刷新跨平台写法（{len(variants)} 个）"}

    try:
        query_db("INSERT INTO client_blacklist (app_name, app_key, variants) VALUES (?, ?, ?)",
                 (name, key, payload))
    except Exception:
        query_db("INSERT OR REPLACE INTO client_blacklist (app_name, app_key, variants) VALUES (?, ?, ?)",
                 (name, key, payload))
    return {"status": "success", "app_name": name, "app_key": key, "variants": variants,
            "message": f"已封杀 {name}，覆盖 {len(variants)} 种平台写法"}


@router.delete("/api/clients/blacklist/{app_name}")
async def delete_blacklist(app_name: str):
    name = urllib.parse.unquote(app_name).strip()
    key = canon_app(name)
    for r in _kv_rows("SELECT app_name, app_key FROM client_blacklist"):
        if r.get("app_name") == name or (r.get("app_key") or canon_app(r.get("app_name"))) == key:
            query_db("DELETE FROM client_blacklist WHERE app_name = ?", (r.get("app_name"),))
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

    blacklist = _blacklist_keys()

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
            "is_blocked": _key_hit(canon_app(app_name), blacklist),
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
    """按「软件」扫荡：同一 App 各平台写法一起注销。

    原来 /Devices 用 timeout=5（甚至 2），而该接口 617KB 实测 3.3~4.1s，
    慢一点就整批静默失败；现在复用 _fetch_devices 的缓存与 (3.5,12) 超时。
    """
    keys = _blacklist_keys()
    if not keys:
        return {"status": "success", "message": "当前黑名单为空，无设备被阻断"}

    devices, err = _fetch_devices()
    if err is not None:
        return {"status": "error", "message": f"读取设备列表失败: {err}"}

    blocked_count = 0
    failed = 0
    hit_variants = set()
    for d in (devices or []):
        app_name = d.get("AppName") or ""
        if not app_name or not _key_hit(canon_app(app_name), keys):
            continue
        try:
            media_api.delete("/Devices", params={"Id": d.get("Id")}, timeout=(3.5, 15.0))
            blocked_count += 1
            hit_variants.add(app_name)
        except Exception:
            failed += 1

    with _CC_LOCK:                 # 设备状态已变，让页面立刻刷新
        _CC_CACHE.pop("devices", None)

    detail = "\u3001".join(sorted(hit_variants)[:6]) or "\u65e0\u5339\u914d\u8bbe\u5907"
    msg = f"扫荡完成：命中 {blocked_count} 台设备并强制注销（{detail}）"
    if failed:
        msg += f"；{failed} 台注销失败"
    return {"status": "success", "message": msg,
            "blocked": blocked_count, "variants": sorted(hit_variants)}
