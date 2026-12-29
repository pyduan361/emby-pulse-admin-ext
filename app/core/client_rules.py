# -*- coding: utf-8 -*-
"""客户端准入判定：白名单 / 黑名单共用一套归一规则。

为什么单独成模块：判定必须在两个地方完全一致，否则会出现
「页面显示已封，人还在播」：

  · app/routers/clients.py     页面、接口、手动扫荡
  · app/services/admin_ops.py  15 秒守护线程，实时踢掉正在播的

放在 routers 下会被 services 反向导入形成循环，所以下沉到 core。

两种模式
  blacklist（默认）  命中名单才拦，其余放行 —— 原有行为，逻辑不变
  whitelist          只有名单内放行，其余一律拦 —— 默认拒绝

黑名单永远优先：先查黑名单，再查白名单。这样「保留黑名单机制」成立，
即使同一个名字两边都写了，结果也是拦。
"""

from __future__ import annotations

import datetime
import json
import re
import sqlite3
import threading
import time
import urllib.parse
from typing import Dict, Iterable, List, Optional

from app.core.config import DB_PATH

MODE_BLACKLIST = "blacklist"
MODE_WHITELIST = "whitelist"
MODES = (MODE_BLACKLIST, MODE_WHITELIST)

# 平台词：同一款 App 在各端上报的写法差异都靠它抹平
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

# 只用于归一 key，不参与展示名裁剪 —— 否则「Cuvee Player」的展示名会被削成「Cuvee」
# 注意：direct 不能当噪声剥掉，Infuse-Direct 是播放器的独立模式写法，要保留成自己的 key
_NOISE_TOKENS = {"release", "beta", "alpha", "standard", "player"}
# 播放器模式词：基础名 + 模式词（Infuse / Infuse-Direct / Infuse-Library）算三款独立写法，
# 聚合和黑名单匹配都不让基础名顺带吞掉带模式词的写法。
MODE_TOKENS = frozenset({"direct", "library"})
_VERSION_RE = re.compile(r"v?\d+(?:[._]\d+)*")
_ENTITY_RE = re.compile(r"&[a-z]+;|&#\d+;", re.I)

_SCHEMA_READY = [False]
_SCHEMA_LOCK = threading.Lock()

# 守护线程 15 秒一轮，名单每轮查两次；5 秒缓存足够，改名单后立刻 _bust()
_cache: Dict[str, tuple] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL = 5.0


# ---------------------------------------------------------------- 基础工具

def _connect():
    return sqlite3.connect(DB_PATH, timeout=10)


def _rows(sql: str, params=()) -> List[dict]:
    try:
        conn = _connect()
        try:
            cur = conn.execute(sql, params)
            cols = [c[0] for c in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]
        finally:
            conn.close()
    except Exception:
        return []


def _exec(sql: str, params=()) -> bool:
    try:
        conn = _connect()
        try:
            conn.execute(sql, params)
            conn.commit()
            return True
        finally:
            conn.close()
    except Exception:
        return False


def _bust():
    with _CACHE_LOCK:
        _cache.clear()


def _cached(name: str, fn, ttl: float = _CACHE_TTL):
    now = time.time()
    with _CACHE_LOCK:
        hit = _cache.get(name)
        if hit and now - hit[0] <= ttl:
            return hit[1]
    val = fn()
    with _CACHE_LOCK:
        _cache[name] = (now, val)
    return val


# ---------------------------------------------------------------- 归一

def canon_app(name) -> str:
    """把「软件名 + 平台 + 版本」压成跨平台归一 key。

    Hills / Hills Windows / Hills-1.11.0 → hills
    AfuseKt%2F%28Linux%3BAndroid%29Player → afusekt
    """
    if not name:
        return ""
    raw = str(name)
    if "%" in raw:                                   # URL 编码脏值
        try:
            raw = urllib.parse.unquote_plus(raw)
        except Exception:
            pass
    s = _ENTITY_RE.sub(" ", raw)                     # &quot; 之类
    s = s.strip().lower()
    s = re.sub(r"[\([【（].*?[\)]】）]", " ", s)      # 括号说明
    s = re.sub(r"[-_/|\u00b7+]+", " ", s)            # 分隔符 -> 空格
    s = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", " ", s)   # 其余符号 / emoji
    toks = [x for x in s.split()
            if x and x not in _PLATFORM_TOKENS and x not in _NOISE_TOKENS]
    toks = [x for x in toks if not _VERSION_RE.fullmatch(x)]
    key = "".join(toks)
    return key or re.sub(r"\s+", "", s) or raw.strip().lower()


def display_app(name, strip_platform: bool = False) -> str:
    """展示名洗干净：URL 编码、HTML 实体、括号里的平台说明。"""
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


def key_hit(key: str, keys, mode: str = "prefix") -> bool:
    """归一 key 命中。

    mode='prefix'   （默认，白名单用）名单 key 是上报 key 的前缀才命中。
                    保守，避免把「封 Infuse Library」扩散成「封所有 Infuse」。
    mode='contains' （黑名单用）名单 key 出现在上报 key 任意位置即命中。
                    用来追杀词中写法：封 emby 能拦 TVXEmby / qEmby /
                    Scripting Emby 这类把 emby 藏在中间的魔改客户端。

    词中/前缀匹配有最短长度门槛，短词只认全等，防误杀：
      · contains（黑名单）≥3 字即可参与 —— 三字短名（如「爆米花」）也要能
        命中「网易爆米花」「爆米花TV」这类更长写法；
      · prefix（白名单）仍要求 ≥4 字 —— 白名单是放宽放行，三字前缀容易把
        同一前缀的一串软件一起放进来，保持保守。
    """
    if not key:
        return False
    if key in keys:
        return True
    min_len = 3 if mode == "contains" else 4
    for k in keys:
        if len(k) >= min_len and len(key) >= min_len:
            if mode == "contains" and k in key:
                # 基础名 + 模式词各算一款：封 infuse 不连带吞掉 infusedirect / infuselibrary
                if key.startswith(k) and key[len(k):] in MODE_TOKENS:
                    continue
                return True
            if mode == "prefix" and key.startswith(k):
                return True
    return False


# ---------------------------------------------------------------- 建表

def ensure_schema() -> bool:
    if _SCHEMA_READY[0]:
        return True
    with _SCHEMA_LOCK:
        if _SCHEMA_READY[0]:
            return True
        try:
            conn = _connect()
            try:
                c = conn.cursor()
                c.execute(
                    "CREATE TABLE IF NOT EXISTS client_whitelist ("
                    "app_name TEXT PRIMARY KEY, app_key TEXT, variants TEXT, "
                    "created_at DATETIME DEFAULT CURRENT_TIMESTAMP)")
                c.execute(
                    "CREATE TABLE IF NOT EXISTS client_policy ("
                    "key TEXT PRIMARY KEY, value TEXT, "
                    "updated_at DATETIME DEFAULT CURRENT_TIMESTAMP)")
                # 首次出现时间 + 最近出现时间 + 裁决结果。待确认队列就是 verdict='pending'
                c.execute(
                    "CREATE TABLE IF NOT EXISTS client_seen ("
                    "app_key TEXT PRIMARY KEY, app_name TEXT, "
                    "first_seen DATETIME DEFAULT CURRENT_TIMESTAMP, last_seen TEXT, "
                    "verdict TEXT DEFAULT 'pending', note TEXT)")
                c.execute("CREATE INDEX IF NOT EXISTS idx_client_seen_verdict "
                          "ON client_seen(verdict)")
                # 老库的 client_blacklist 可能缺 app_key / variants
                c.execute(
                    "CREATE TABLE IF NOT EXISTS client_blacklist ("
                    "app_name TEXT PRIMARY KEY, "
                    "created_at DATETIME DEFAULT CURRENT_TIMESTAMP)")
                cols = [r[1] for r in c.execute("PRAGMA table_info(client_blacklist)")]
                if "app_key" not in cols:
                    c.execute("ALTER TABLE client_blacklist ADD COLUMN app_key TEXT")
                if "variants" not in cols:
                    c.execute("ALTER TABLE client_blacklist ADD COLUMN variants TEXT")
                conn.commit()
            finally:
                conn.close()
            _SCHEMA_READY[0] = True
            return True
        except Exception:
            return False


# ---------------------------------------------------------------- 模式

def get_mode() -> str:
    """当前模式。

    走 2 秒缓存：/api/clients/data 要对 2000+ 台设备逐台 decide，
    每台都连一次 SQLite 会白吃掉 5 秒（实测 2195 次 = 5.6s）。
    """
    ensure_schema()

    def _load():
        for r in _rows("SELECT value FROM client_policy WHERE key = 'mode'"):
            v = (r.get("value") or "").strip().lower()
            if v in MODES:
                return v
        return MODE_BLACKLIST

    return _cached("mode", _load, ttl=2.0)


def set_mode(mode: str) -> str:
    mode = (mode or "").strip().lower()
    if mode not in MODES:
        raise ValueError("模式只能是 blacklist 或 whitelist")
    ensure_schema()
    _exec("INSERT OR REPLACE INTO client_policy (key, value, updated_at) VALUES ('mode', ?, ?)",
          (mode, datetime.datetime.now().isoformat(timespec="seconds")))
    _bust()
    return mode


def get_flag(key: str, default: str = "") -> str:
    rows = _rows("SELECT value FROM client_policy WHERE key = ?", (key,))
    return (rows[0].get("value") or default) if rows else default


def set_flag(key: str, value: str):
    _exec("INSERT OR REPLACE INTO client_policy (key, value, updated_at) VALUES (?, ?, ?)",
          (key, str(value), datetime.datetime.now().isoformat(timespec="seconds")))
    _bust()


# ---------------------------------------------------------------- 名单

def blacklist_keys() -> set:
    def _load():
        keys = set()
        for r in _rows("SELECT app_name, app_key FROM client_blacklist"):
            keys.add(r.get("app_key") or canon_app(r.get("app_name")))
        keys.discard("")
        return keys
    return _cached("bl", _load)


def whitelist_keys() -> set:
    def _load():
        keys = set()
        for r in _rows("SELECT app_name, app_key FROM client_whitelist"):
            keys.add(r.get("app_key") or canon_app(r.get("app_name")))
        keys.discard("")
        return keys
    return _cached("wl", _load)


# ---------------------------------------------------------------- 判定

# 自动规则：名字里带 emby 的播放器一律拦（TVXEmby / qEmby / Emby for Android …）
# 网页端（Emby Web / 浏览器）豁免，否则管理员自己在网页看片也会被踢。
# 开关存在 client_policy 的 auto_ban_emby 里，默认开启。
FLAG_AUTO_EMBY = "auto_ban_emby"
# 豁免词：网页端 + 本面板自身的网页客户端（EmbyPulse 是管理员后台，不是第三方播放器）
_AUTO_EMBY_WEB_HINTS = ("web", "browser", "chrome", "safari", "edge", "firefox",
                        "pulse", "新面板", "旧面板")


def auto_emby_enabled() -> bool:
    """自动拦「名字带 emby」的播放器，默认开。

    /api/clients/data 要对 2000+ 台设备逐台 decide，每次都读库会白吃几秒，
    所以跟 mode 一样走 2 秒缓存；改开关时 _bust() 立即失效。
    """
    ensure_schema()

    def _load():
        v = (get_flag(FLAG_AUTO_EMBY, "1") or "1").strip().lower()
        return v not in ("0", "off", "false", "no", "disabled")

    return _cached("auto_emby", _load, ttl=2.0)


def set_auto_emby(on: bool):
    set_flag(FLAG_AUTO_EMBY, "1" if on else "0")
    _bust()


def auto_emby_hit(name) -> bool:
    """原始客户端名里含 emby 即命中（网页端放行）。

    用原始名而不是归一 key 判断，因为 canon_app 会把 web 当平台词剥掉，
    剥完就分不出「Emby Web」和「Emby for Android」了。
    """
    if not name:
        return False
    s = str(name).strip().lower()
    if "%" in s:
        try:
            s = urllib.parse.unquote_plus(s)
        except Exception:
            pass
    if "emby" not in s:
        return False
    return not any(w in s for w in _AUTO_EMBY_WEB_HINTS)


def auto_emby_names(names: Iterable[str]) -> List[str]:
    """从一批客户端名里挑出命中自动规则的真实写法（保留原样，去重）。"""
    if not auto_emby_enabled():
        return []
    out: List[str] = []
    for n in names or ():
        n = str(n or "").strip()
        if not n or n in out:
            continue
        if auto_emby_hit(n):
            out.append(n)
    return out


def is_web_client(name) -> bool:
    """原始客户端名是否是网页端 / 本面板后台。

    这类客户端不参与黑名单拦截：canon_app 会把 web 当平台词剥掉，
    「Emby Web」归一成 emby，与「Emby for Android」撞 key，任何针对
    emby 的手动/自动黑名单都会把网页端与后台一起扫进去。原先只在
    自动规则 auto_emby_hit 里豁免，手动加「Emby」就会误拦网页端，
    所以判定层统一豁免，页面/守护/扫荡任何入口都绕不过去。
    """
    s = str(name or "").strip().lower()
    if not s:
        return False
    if "%" in s:
        try:
            s = urllib.parse.unquote_plus(s)
        except Exception:
            pass
    # 只豁免 emby 系 / 本面板的网页写法，避免把「Chrome」这类无关名字当网页端
    if not ("emby" in s or "pulse" in s or "面板" in s):
        return False
    return any(w in s for w in _AUTO_EMBY_WEB_HINTS)


def decide(name) -> dict:
    """返回 {verdict, reason, key, display}。

    verdict 只有两种：allowed / blocked。reason 说明依据，便于页面解释。
    """
    key = canon_app(name)
    disp = display_app(name, True)
    if not key:
        # 空名字不拦，否则 /Sessions 里缺字段的会话会被误杀
        return {"verdict": "allowed", "reason": "empty_name", "key": "", "display": disp}

    # 自动规则：名字带 emby 的播放器视同黑名单命中（网页端豁免）。
    # 必须尊重 auto_ban_emby 开关 —— 关掉后只认手动名单，否则页面写
    # 「已关闭 · 只按手动名单拦截」但实际仍在拦人。
    # 黑名单永远优先于白名单：命中就拦，白名单模式也一样。
    if not is_web_client(name):
        if (auto_emby_enabled() and auto_emby_hit(name)) or \
                key_hit(key, blacklist_keys(), mode="contains"):
            return {"verdict": "blocked", "reason": "blacklist", "key": key, "display": disp}

    # 白名单模式：只放行名单内的，名单外一律拦（归「不在白名单」进待确认队列）
    if get_mode() == MODE_WHITELIST:
        if key_hit(key, whitelist_keys()):
            return {"verdict": "allowed", "reason": "whitelist", "key": key, "display": disp}
        return {"verdict": "blocked", "reason": "not_in_whitelist", "key": key, "display": disp}

    return {"verdict": "allowed", "reason": "blacklist_mode", "key": key, "display": disp}


def is_blocked(name) -> bool:
    return decide(name)["verdict"] == "blocked"


# ---------------------------------------------------------------- 出现记录

def record_seen(name, verdict: Optional[str] = None) -> Optional[dict]:
    """记一笔「见过这个客户端」。待确认队列靠它累积。

    verdict='pending' 只在白名单模式下、被拒且不在黑名单时写；其余情况
    写 allowed/blocked，这样队列里只留真正需要人裁决的新客户端。
    """
    d = decide(name)
    key = d["key"]
    if not key:
        return None
    if verdict is None:
        if d["verdict"] == "blocked" and d["reason"] == "not_in_whitelist":
            verdict = "pending"
        elif d["verdict"] == "blocked":
            verdict = "blocked"
        else:
            verdict = "allowed"
    now = datetime.datetime.now().isoformat(timespec="seconds")
    _exec(
        "INSERT INTO client_seen (app_key, app_name, first_seen, last_seen, verdict) "
        "VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(app_key) DO UPDATE SET last_seen = excluded.last_seen, "
        "verdict = excluded.verdict, app_name = excluded.app_name",
        (key, d["display"] or display_app(name), now, now, verdict))
    return {"key": key, "display": d["display"], "verdict": verdict, "reason": d["reason"]}


def list_seen(verdict: Optional[str] = None, limit: int = 100) -> List[dict]:
    ensure_schema()
    if verdict:
        rows = _rows("SELECT * FROM client_seen WHERE verdict = ? "
                     "ORDER BY last_seen DESC LIMIT ?", (verdict, int(limit)))
    else:
        rows = _rows("SELECT * FROM client_seen ORDER BY last_seen DESC LIMIT ?",
                     (int(limit),))
    return rows


# ---------------------------------------------------------------- 名单写操作

def _variants_for_key(key: str, extra: Iterable[str] = ()) -> List[str]:
    """同 key 的所有原始写法，给白/黑名单展示用。"""
    names: List[str] = list(extra)
    for r in _rows("SELECT client AS k FROM session_snap WHERE client IS NOT NULL "
                   "AND client != '' GROUP BY client"):
        if canon_app(r.get("k")) == key:
            names.append(r.get("k"))
    for r in _rows("SELECT app_name AS k FROM dev_map WHERE app_name IS NOT NULL "
                   "AND app_name != '' GROUP BY app_name"):
        if canon_app(r.get("k")) == key:
            names.append(r.get("k"))
    out = []
    for n in names:
        d = display_app(n)
        if d and d not in out:
            out.append(d)
    return out


def add_whitelist(name: str) -> dict:
    ensure_schema()
    name = (name or "").strip()
    key = canon_app(name)
    if not key:
        raise ValueError("无法识别该软件名")
    variants = _variants_for_key(key, [name])
    payload = json.dumps(variants, ensure_ascii=False)
    existed = any((r.get("app_key") or canon_app(r.get("app_name"))) == key
                  for r in _rows("SELECT app_name, app_key FROM client_whitelist"))
    _exec("INSERT OR REPLACE INTO client_whitelist (app_name, app_key, variants) "
          "VALUES (?, ?, ?)", (name, key, payload))
    # 加白即视为已裁决
    _exec("UPDATE client_seen SET verdict = 'allowed' WHERE app_key = ?", (key,))
    _bust()
    return {"app_key": key, "app_name": name, "variants": variants, "merged": existed}


def remove_whitelist(name: str) -> bool:
    ensure_schema()
    key = canon_app(name)
    hit = False
    for r in _rows("SELECT app_name, app_key FROM client_whitelist"):
        if r.get("app_name") == name or (r.get("app_key") or canon_app(r.get("app_name"))) == key:
            _exec("DELETE FROM client_whitelist WHERE app_name = ?", (r.get("app_name"),))
            hit = True
    _bust()
    return hit


def list_whitelist() -> List[dict]:
    ensure_schema()
    out = []
    for r in _rows("SELECT app_name, app_key, variants, created_at FROM client_whitelist "
                   "ORDER BY created_at DESC"):
        try:
            variants = json.loads(r.get("variants") or "[]")
        except Exception:
            variants = []
        out.append({
            "app_name": r.get("app_name"),
            "display": display_app(r.get("app_name"), True),
            "app_key": r.get("app_key") or canon_app(r.get("app_name")),
            "variants": variants,
            "created_at": r.get("created_at"),
        })
    return out


def collect_app_names() -> Dict[str, int]:
    """当前真实出现过的客户端 -> 次数（近 7 天会话 + 全量设备表）。"""
    counts: Dict[str, int] = {}
    for r in _rows("SELECT client AS k, COUNT(DISTINCT session_id) AS n FROM session_snap "
                   "WHERE client IS NOT NULL AND client != '' GROUP BY client"):
        counts[str(r["k"])] = counts.get(str(r["k"]), 0) + int(r["n"] or 0)
    for r in _rows("SELECT app_name AS k, COUNT(*) AS n FROM dev_map "
                   "WHERE app_name IS NOT NULL AND app_name != '' GROUP BY app_name"):
        counts[str(r["k"])] = counts.get(str(r["k"]), 0) + int(r["n"] or 0)
    return counts


def seed_whitelist(dry_run: bool = False) -> dict:
    """开启白名单模式前的安全阀：把现存客户端一次性加白。

    不加这一步就切模式，等于把全服 540 个账号一次性挡在门外。
    """
    ensure_schema()
    bl = blacklist_keys()
    existing = whitelist_keys()
    counts = collect_app_names()
    groups: Dict[str, dict] = {}
    planned: set = set()
    # 短 key 先行：`afusekt` 会挡住截断出来的 `afusektand`，否则白名单里
    # 会同时躺着同一款 App 的两条残片。同长度按出现次数降序，取最常用的写法。
    for raw, n in sorted(counts.items(), key=lambda kv: (len(canon_app(kv[0])), -kv[1])):
        key = canon_app(raw)
        # 只有平台词（Android / TV / Web）或短到没意义的脏值不进白名单：
        # `android` 这种 key 会前缀吃掉 AndroidTV 之类的写法，纯属噪声。
        if not key or len(key) < 3 or key in _PLATFORM_TOKENS or key in _NOISE_TOKENS:
            continue
        if key_hit(key, bl, mode="contains") or key_hit(key, existing) or key_hit(key, planned):
            continue
        planned.add(key)
        g = groups.setdefault(key, {"variants": [], "count": 0})
        g["count"] += int(n)
        if raw not in g["variants"]:
            g["variants"].append(raw)

    added = []
    for key, g in groups.items():
        label = display_app(max(g["variants"], key=lambda v: counts.get(v, 0)), True)
        if not dry_run:
            payload = json.dumps([display_app(v) for v in g["variants"]], ensure_ascii=False)
            _exec("INSERT OR REPLACE INTO client_whitelist (app_name, app_key, variants) "
                  "VALUES (?, ?, ?)", (label, key, payload))
        added.append({"key": key, "name": label, "count": g["count"],
                      "variants": len(g["variants"])})
    if not dry_run:
        _bust()
    added.sort(key=lambda x: -x["count"])
    return {"added": len(added), "skipped_blacklist": len(bl), "items": added}


# 网页端/后台客户端：这些的归一 key 绝不能被自动规则写进黑名单（包含匹配会误伤）
_WEB_PROBE_KEYS = ("Emby Web", "EmbyPulse")


def _key_would_hit_web(key: str) -> bool:
    for w in _WEB_PROBE_KEYS:
        wk = canon_app(w)
        # 只担心「key 是网页客户端 key 的子串」——那才真的会把网页端扫进去
        if wk and key in wk:
            return True
    return False


def auto_seed_blacklist(dry_run: bool = False, extra_names=()) -> dict:
    """把「名字带 emby」的真实客户端写法写进黑名单表。

    判定本身已在 decide() 里生效（不用等写表），这里只是让它出现在
    「当前已封杀名单」里可查、可删，避免页面看着空却照样拦人。
    """
    ensure_schema()
    if not auto_emby_enabled():
        return {"added": 0, "items": []}
    bl = blacklist_keys()
    names = auto_emby_names(list(collect_app_names().keys()) + list(extra_names or ()))
    # 已见过的客户端名（含已记录的裁决）也一起扫
    for r in _rows("SELECT app_name FROM client_seen WHERE app_name IS NOT NULL"):
        n = (r.get("app_name") or "").strip()
        if n and n not in names and auto_emby_hit(n):
            names.append(n)
    added = []
    for n in names:
        key = canon_app(n)
        if not key or key in bl:
            continue
        if key_hit(key, bl, mode="contains"):
            continue
        if _key_would_hit_web(key):
            # 例如「Emby for Android」归一成 emby：写进表会被包含匹配扫到
            # 「Emby Web / EmbyPulse」，破坏网页端豁免。这类只靠 decide 自动规则拦，
            # 不上名单表（页面「已自动拦截」里仍看得到）。
            continue
        label = display_app(n, True) or n
        vari = list({n, label})
        if not dry_run:
            _exec("INSERT OR REPLACE INTO client_blacklist (app_name, app_key, variants) "
                  "VALUES (?, ?, ?)",
                  (n, key, json.dumps([display_app(v) for v in vari], ensure_ascii=False)))
        bl.add(key)
        added.append({"app_name": n, "app_key": key})
    if added and not dry_run:
        _bust()
    return {"added": len(added), "items": added}


def resolve_pending(key: str, action: str) -> dict:
    """对待确认的客户端裁决：allow 加白，block 加黑。"""
    ensure_schema()
    key = (key or "").strip()
    if not key:
        raise ValueError("缺少 app_key")
    rows = _rows("SELECT app_name FROM client_seen WHERE app_key = ?", (key,))
    name = (rows[0].get("app_name") if rows else "") or key
    action = (action or "").strip().lower()
    if action == "allow":
        r = add_whitelist(name)
        # add_whitelist 已经把 key 关联的 client_seen 置 allowed
        _exec("UPDATE client_seen SET verdict = 'allowed' WHERE app_key = ?", (key,))
        return {"action": "allow", "app_key": key, "name": r["app_name"]}
    if action == "block":
        if _key_would_hit_web(key) or is_web_client(name):
            raise ValueError("该客户端会连带拦截网页端（Emby Web / 本面板），已拒绝；"
                             "如需拦截 Emby 系第三方播放器，请开启自动拦截规则（网页端自动豁免）")
        _exec("INSERT OR REPLACE INTO client_blacklist (app_name, app_key, variants) "
              "VALUES (?, ?, ?)", (name, key, json.dumps([display_app(name)], ensure_ascii=False)))
        _exec("UPDATE client_seen SET verdict = 'blocked' WHERE app_key = ?", (key,))
        _bust()
        return {"action": "block", "app_key": key, "name": name}
    raise ValueError("action 只能是 allow 或 block")


def stats() -> dict:
    ensure_schema()
    wl = _rows("SELECT COUNT(*) AS n FROM client_whitelist")
    bl = _rows("SELECT COUNT(*) AS n FROM client_blacklist")
    pd = _rows("SELECT COUNT(*) AS n FROM client_seen WHERE verdict = 'pending'")
    return {
        "mode": get_mode(),
        "whitelist": int((wl[0]["n"] if wl else 0) or 0),
        "blacklist": int((bl[0]["n"] if bl else 0) or 0),
        "pending": int((pd[0]["n"] if pd else 0) or 0),
    }
