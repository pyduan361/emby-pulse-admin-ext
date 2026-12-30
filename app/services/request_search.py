"""求片意图识别与多数据源匹配。

组成：
1. parse_intent(text)        把自然语言识别成求片查询（支持「求完片/求片/找片/有没有/想看」等前缀，
                             也支持绑定用户直接发片名或关键词）。
2. register_provider(name, fn) 注册数据源；新数据源无需改意图和回复结构。
3. search_request(query, ...)   按配置 sources 依次匹配、归一化、相似度排序、去重。

配置（app/core/config.py）：
- request_intent_enabled       自然语言求片总开关
- request_intent_plain_text    是否允许不带前缀直接发片名（默认 True）
- request_search_sources       数据源顺序，JSON 字符串，如 ["library", "tmdb"]
- request_search_limit         最多返回条数
- request_search_fuzzy_min     模糊匹配最低分（0-1）

数据源接口约定：
    fn(query: str, year: str, limit: int, ctx: dict) -> {
        "status": "hit" | "empty" | "error",
        "items": [{"title","year","kind","overview","image","tmdb","id"}],
        "filtered": int,          # 可选：被合规规则过滤的数量
        "message": str,           # 可选：错误说明
    }
"""

import re
import json
from app.core.config import cfg

_PROVIDERS = {}

_TIRTLE_STOP_WORDS = {
    "你好", "您好", "在吗", "在不在", "谢谢", "感谢", "好的", "好", "嗯", "哦",
    "取消", "菜单", "帮助", "帮助我", "主菜单", "开始", "签到", "绑定", "解绑",
    "我的", "个人中心", "求片规则", "规则", "电影", "剧集", "电视剧", "动漫",
    "求片", "求完片", "求完整片", "求电影", "求剧集", "求剧", "找片", "找电影",
    "有没有", "有无", "想看", "想求", "帮我找", "帮我求",
    "在吗", "在嘛", "hi", "hello", "test", "测试", "start", "help", "menu",
    "cancel", "yes", "no", "ok", "thanks",
    "good night", "good morning", "good evening", "how are you", "who are you",
    "what up", "thank you", "please help",
}

_TIRTLE_STRONG_RULE = (
    r"^(求完片|求完整片|求片|求个片|求部片|求电影|求剧集|求电视剧|求剧|"
    r"找片|找电影|找剧集|找剧|想看|想求|帮我找|帮我求|有没有|有无)"
    r"\s*[:：\-—]?\s*(.+)$"
)


def register_provider(name: str, fn, terminal: bool = False) -> None:
    """注册数据源。

    terminal=True 表示命中即终止（例如「库里已有」），不再继续查其它源。
    """
    _PROVIDERS[str(name)] = {"fn": fn, "terminal": bool(terminal)}


def clear_providers() -> None:
    _PROVIDERS.clear()


def _configured_sources():
    raw = cfg.get("request_search_sources", '["tmdb"]')
    if isinstance(raw, (list, tuple)):
        return [str(x) for x in raw if x]
    try:
        arr = json.loads(str(raw or "[]"))
        if isinstance(arr, list):
            return [str(x) for x in arr if x]
    except Exception:
        pass
    return [x.strip() for x in str(raw or "").split(",") if x.strip()]


def _clean_query(raw: str) -> str:
    s = str(raw or "").strip()
    s = s.strip("《》<>「」『』【】[]\"“”'‘’")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def normalize_title(s: str) -> str:
    s = str(s or "").strip().lower()
    return re.sub(r"[\s\-_:：·,，.。!！?？'\"()（）\[\]【】+&《》<>「」『』]", "", s)


def _looks_like_title(text: str) -> bool:
    raw = str(text or "").strip()
    if len(raw) < 2 or len(raw) > 40:
        return False
    low = raw.lower()
    if low in _TIRTLE_STOP_WORDS:
        return False
    if raw.startswith(("/", "@", "#", "http://", "https://", "www.")):
        return False
    if " " in raw and len(raw.split()) > 6:
        return False
    if re.search(r"[？?，,。；;！!]|@", raw):
        return False
    if re.sub(r"[\s]", "", raw).isdigit():
        return False
    # 至少包含 2 个汉字或 2 个字母/数字
    core = re.sub(r"[^\w\u4e00-\u9fff]", "", raw)
    if len(core) < 2:
        return False
    return True


def _extract_year(s: str):
    year = ""
    m = re.search(r"\s((?:19|20)\d{2})$", s)
    if m:
        year = m.group(1)
        s = s[:m.start()].strip() or s
    return s, year


def parse_intent(text: str, allow_plain: bool = True):
    """把自然语言解析成求片查询。

    返回 None 表示不像求片；返回字典：
    {text, query, year, trigger, confidence, strong, plain, invalid, reason}
    """
    raw = str(text or "").strip()
    if not raw or raw.startswith("/"):
        return None
    if raw in ("求片", "求完片", "求完整片", "求电影", "求剧集", "求剧", "找片", "找电影", "找剧集", "有没有", "有无", "想看", "想求", "帮我找", "帮我求"):
        return {"text": raw, "query": "", "year": "", "trigger": raw,
                "strong": True, "plain": False, "invalid": True, "reason": "need_query"}

    m = re.match(_TIRTLE_STRONG_RULE, raw)
    if m:
        trig, rest = m.group(1), m.group(2)
        query = _clean_query(rest)
        query, year = _extract_year(query)
        if len(query) < 2:
            return {"text": raw, "query": query, "year": year, "trigger": trig,
                    "strong": True, "plain": False, "invalid": True, "reason": "too_short"}
        if len(query) > 60:
            query = query[:60]
        return {"text": raw, "query": query, "year": year, "trigger": trig,
                "confidence": 1.0, "strong": True, "plain": False, "invalid": False}

    # 裸“求 XXX”：只有不像其它日常话时才认
    m = re.match(r"^求\s*[《<「\"“'【]?\s*(.{2,50}?)\s*[》>」\"”'】]?$", raw)
    if m:
        candidate = m.group(1).strip()
        if candidate not in _TIRTLE_STOP_WORDS and not candidate.startswith(("助", "问", "你", "放过", "更新")):
            query = _clean_query(candidate)
            query, year = _extract_year(query)
            if len(query) >= 2:
                return {"text": raw, "query": query, "year": year, "trigger": "求",
                        "confidence": 0.9, "strong": True, "plain": False, "invalid": False}

    if allow_plain and _looks_like_title(raw):
        query = _clean_query(raw)
        query, year = _extract_year(query)
        if len(query) >= 2:
            return {"text": raw, "query": query, "year": year, "trigger": "片名/关键词",
                    "confidence": 0.62, "strong": False, "plain": True, "invalid": False}
    return None


def match_score(query_norm: str, title: str) -> float:
    """片名相似度 0-1：精确同名 1；包含 0.68-0.92；双字片段重叠随程度衰减。"""
    q = query_norm if query_norm else normalize_title(query_norm)
    t = normalize_title(title)
    if not q or not t:
        return 0.0
    if q == t:
        return 1.0
    if q in t:
        return 0.72 + 0.20 * (len(q) / max(1, len(t)))
    if t in q:
        return 0.68 + 0.20 * (len(t) / max(1, len(q)))
    # 字符二元组 + 单字重叠，覆盖漏字/错字/简称
    qb = {q[i:i + 2] for i in range(0, max(0, len(q) - 1))}
    tb = {t[i:i + 2] for i in range(0, max(0, len(t) - 1))}
    if qb and tb:
        inter = len(qb & tb)
        if inter:
            sim = (2.0 * inter) / (len(qb) + len(tb))
            return min(0.66, 0.18 + 0.55 * sim)
    qc = set(q)
    tc = set(t)
    if qc and tc:
        inter = len(qc & tc)
        if inter:
            sim = (2.0 * inter) / (len(qc) + len(tc))
            return min(0.42, 0.10 + 0.32 * sim)
    return 0.0


def _norm_item(item: dict, source: str) -> dict:
    out = dict(item or {})
    if not out.get("source"):
        out["source"] = source
    out["title"] = str(out.get("title") or out.get("name") or "").strip()
    out["year"] = str(out.get("year") or "").strip()
    out["kind"] = "tv" if out.get("kind") in ("tv", "series", "tvshow") else "movie"
    out["tmdb"] = str(out.get("tmdb") or out.get("id") or "").strip() if out.get("source") == "tmdb" else str(out.get("tmdb") or "").strip()
    out["overview"] = str(out.get("overview") or out.get("overview") or "")[:100]
    return out


def search_request(query: str, year: str = "", limit: int = None,
                   min_score: float = None, sources=None, ctx: dict = None) -> dict:
    """按配置的数据源请求片，返回统一结果结构。

    返回 status: ok / not_found / terminal / error
    """
    query = _clean_query(query)
    if query and not year:
        query, _extracted_year = _extract_year(query)
        year = _extracted_year or ""
    if not query:
        return {"status": "invalid", "query": query, "year": year, "items": [],
                "sources": [], "fuzzy": False, "filtered": 0}
    try:
        limit = int(limit or cfg.get("request_search_limit", 5) or 5)
    except Exception:
        limit = 5
    try:
        min_score = float(min_score if min_score is not None else cfg.get("request_search_fuzzy_min", 0.20))
    except Exception:
        min_score = 0.20
    source_names = list(sources) if sources is not None else _configured_sources()
    collected = []
    errors = []
    used = []
    filtered = 0

    for name in source_names:
        prov = _PROVIDERS.get(name)
        if not prov:
            errors.append({"source": name, "message": "数据源未注册"})
            continue
        used.append(name)
        try:
            out = prov["fn"](query, year, limit, dict(ctx or {})) or {}
        except Exception as e:
            errors.append({"source": name, "message": str(e)[:120]})
            continue
        if not isinstance(out, dict):
            errors.append({"source": name, "message": "数据源返回格式错误"})
            continue
        try:
            filtered += int(out.get("filtered") or 0)
        except Exception:
            pass
        raw_items = out.get("items") or []
        if prov.get("terminal") and raw_items:
            items = [_norm_item(it, name) for it in raw_items[:limit]]
            return {"status": "terminal", "query": query, "year": year,
                    "items": items, "sources": [name], "fuzzy": False,
                    "filtered": filtered, "errors": errors,
                    "intent": {"trigger": "片名/关键词"}}
        for it in raw_items:
            if isinstance(it, dict):
                collected.append(_norm_item(it, name))

    normq = normalize_title(query)
    dedup = {}
    for it in collected:
        if not it.get("title"):
            continue
        score = match_score(normq, it["title"])
        if score < min_score:
            continue
        it["score"] = round(score, 2)
        it["match"] = "exact" if score >= 0.999 else ("close" if score >= 0.68 else "fuzzy")
        # 同年优先，其次高匹配分
        key = ("tmdb:" + it["tmdb"]) if it.get("tmdb") else ("title:" + normalize_title(it["title"]) + "|" + str(it.get("year") or ""))
        old = dedup.get(key)
        if old is None or it["score"] > old["score"]:
            dedup[key] = it

    items = list(dedup.values())
    items.sort(key=lambda x: (
        -x["score"],
        0 if (year and x.get("year") == year) else 1,
        -int(x.get("year") or 0),
    ))
    items = items[:limit]
    if not items:
        if used and len(errors) >= len(used) and errors:
            status = "error"
        else:
            status = "not_found"
        return {"status": status, "query": query, "year": year, "items": [],
                "sources": used, "fuzzy": False, "filtered": filtered, "errors": errors}
    fuzzy = not any(x.get("match") == "exact" for x in items)
    return {"status": "ok", "query": query, "year": year, "items": items,
            "sources": used, "fuzzy": fuzzy, "filtered": filtered,
            "errors": errors, "total": len(items)}
