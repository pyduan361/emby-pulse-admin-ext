"""会员端 Emby 来源（常规 / 追新）解析与切换。

多 Emby 合并后，同一个面板账号可能在两台 Emby 里各有一个用户（同名合并）。
个人中心默认展示登录所在那台；若账号在两台都有，可在个人中心切换查看哪一台。

会话里只存一个 ``member_src``（1 或 2），所有会员侧接口通过 ``active(request)``
拿到当前选中的那台 Emby 以及它上面的 Emby 用户 ID。
"""
from app.core.config import cfg
from app.core.database import query_db
from app.core import emby_multi as em

LABELS = {1: "常规", 2: "追新"}


def _norm(s) -> str:
    return str(s or "").strip().lower()


def _session(request):
    try:
        s = getattr(request, "session", None)
        return s if s is not None else {}
    except Exception:
        return {}


def _session_identity(request):
    s = _session(request)
    try:
        ru = s.get("req_user") or {}
        u = s.get("user") or {}
    except Exception:
        ru, u = {}, {}
    canonical = str(ru.get("Id") or u.get("id") or u.get("Id") or "").strip()
    name = str(ru.get("Name") or u.get("name") or "").strip()
    login_which = 1
    login_raw = ""
    try:
        login_which = 2 if int(ru.get("EmbyInstance") or 1) == 2 else 1
    except Exception:
        login_which = 1
    login_raw = str(ru.get("EmbyRawId") or "").strip()
    return s, ru, u, canonical, name, login_which, login_raw


def _users_of(which):
    """取某台 Emby 的用户列表（走 users_cache，失败返回 []）。"""
    try:
        if int(which) == 2:
            from app.core.users_cache import get_users2
            us, _e = get_users2()
        else:
            from app.core.users_cache import get_users
            us, _e = get_users()
        return us or []
    except Exception:
        return []


def real_ids_by_name(name: str):
    """按用户名在两台 Emby 的真实用户列表里查 Id：返回 (e1_id, e2_id)。"""
    key = _norm(name)
    if not key:
        return "", ""
    e1 = ""
    for u in _users_of(1):
        if _norm((u or {}).get("Name")) == key:
            e1 = str(u.get("Id") or "")
            break
    e2 = ""
    if em.emby2_configured():
        for u in _users_of(2):
            if _norm((u or {}).get("Name")) == key:
                e2 = str(u.get("Id") or "")
                break
    return e1, e2


def _link_by_uid(uid: str):
    uid = str(uid or "").strip()
    if not uid:
        return None
    try:
        row = query_db(
            "SELECT * FROM emby_user_links WHERE primary_id = ? OR emby1_id = ? OR emby2_id = ?",
            (uid, uid, uid), one=True)
        return dict(row) if row is not None else None
    except Exception:
        return None


def _real_ids_status(name: str):
    """按用户名在两台真实用户列表查 Id，返回 (e1, e2, ok1, ok2)。

    ok=False 表示该台用户列表当前取不到（不能据此判定账号不存在，保留映射兜底）。
    """
    key = _norm(name)
    if not key:
        return "", "", False, False
    e1, ok1 = "", False
    try:
        from app.core import users_cache
        us, err = users_cache.get_users()
        if err is None:
            ok1 = True
            for u in us or []:
                if _norm((u or {}).get("Name")) == key:
                    e1 = str(u.get("Id") or "")
                    break
    except Exception:
        ok1 = False
    e2, ok2 = "", False
    try:
        if not em.emby2_configured():
            ok2 = True
        else:
            from app.core import users_cache
            us2, err2 = users_cache.get_users2()
            if err2 is None:
                ok2 = True
                for u in us2 or []:
                    if _norm((u or {}).get("Name")) == key:
                        e2 = str(u.get("Id") or "")
                        break
    except Exception:
        ok2 = False
    return e1, e2, ok1, ok2


def instances(uid: str, name: str = ""):
    """该面板账号当前真实所在的 Emby：[(which, emby_user_id), ...]（按 1、2 排序）。

    常规号只返回常规、追新号只返回追新，只有同名两台都有的「通用号」才返回两台。
    以真实用户列表为准：映射表 emby_user_links 可能滞后（删号/改名后残留另一台 Id），
    若直接采信会误把常规号当通用号、在线路页放出「追新」切换。只有该台列表
    暂时拉不到时才退回映射表兜底。
    """
    link = None
    try:
        link = em.link_row(name) if name else None
    except Exception:
        link = None
    if link is None:
        link = _link_by_uid(uid)
    nm = str(name or "").strip() or str((link or {}).get("name") or "").strip()
    e1 = str((link or {}).get("emby1_id") or "").strip()
    e2 = str((link or {}).get("emby2_id") or "").strip()
    r1, r2, ok1, ok2 = _real_ids_status(nm)
    out = []
    if nm and ok1:
        if r1:
            out.append((1, r1))
    elif r1:
        out.append((1, r1))
    elif e1:
        out.append((1, e1))
    if em.emby2_configured():
        if nm and ok2:
            if r2:
                out.append((2, r2))
        elif r2:
            out.append((2, r2))
        elif e2:
            out.append((2, e2))
    return out


def active(request) -> dict:
    """当前会话选中的 Emby 来源。

    返回 dict：canonical(面板主键) / name / which / uid(该台 Emby 用户 ID) /
    label / instances(可用来源列表 [{which,label,uid}]) / single(是否仅一台)
    """
    s, ru, u, canonical, name, login_which, login_raw = _session_identity(request)
    inst = instances(canonical, name)
    if not inst:
        raw = login_raw or canonical
        if raw:
            inst = [(login_which, raw)]
    avail = [w for w, _ in inst]
    if not avail:
        # 未登录 / 无身份：保持单台默认
        return {"canonical": canonical, "name": name, "which": 1, "uid": "",
                "label": LABELS[1], "instances": [], "single": True, "available": [1]}
    try:
        chosen = int(s.get("member_src") or login_which or avail[0])
    except Exception:
        chosen = avail[0]
    if chosen not in avail:
        chosen = avail[0]
    uid_map = dict(inst)
    raw_uid = str(uid_map.get(chosen) or login_raw or canonical)
    items = [{"which": w, "label": LABELS.get(w, "来源%d" % w), "uid": str(uid_map.get(w) or "")}
             for w in avail]
    return {
        "canonical": canonical,
        "name": name,
        "which": chosen,
        "uid": raw_uid,
        "label": LABELS.get(chosen, "来源%d" % chosen),
        "instances": items,
        "available": avail,
        "single": len(avail) <= 1,
    }


def set_active(request, which) -> bool:
    """切换当前会话的 Emby 来源；只允许切到该账号真实存在的实例。"""
    try:
        w = 2 if int(which) == 2 else 1
    except Exception:
        return False
    cur = active(request)
    if w not in (cur.get("available") or []):
        return False
    s = _session(request)
    try:
        s["member_src"] = w
    except Exception:
        return False
    return True


def source_user(which: int, raw_uid: str = "", name: str = "") -> dict:
    """在某台 Emby 的用户缓存里找到当前用户（先按 Id，再按用户名），找不到返回 {}。"""
    uid = str(raw_uid or "").strip()
    key = _norm(name)
    us = _users_of(which)
    if uid:
        for u in us:
            if str((u or {}).get("Id") or "") == uid:
                return u or {}
    if key:
        for u in us:
            if _norm((u or {}).get("Name")) == key:
                return u or {}
    return {}


def name_map(which: int = 1) -> dict:
    """某台 Emby 的 UserId -> 用户名 映射。"""
    out = {}
    for u in _users_of(which):
        if not isinstance(u, dict):
            continue
        i = str(u.get("Id") or "")
        if i:
            out[i] = str(u.get("Name") or "")
    return out


def public_url(which: int = 1) -> str:
    """某台 Emby 对外访问地址（会员端展示用）。"""
    if int(which) == 2:
        try:
            h = str(em.public_host_of(2) or "").strip()
        except Exception:
            h = ""
        return (h or str(cfg.get("emby2_host") or "")).rstrip("/")
    raw = (cfg.get("emby_public_url") or cfg.get("emby_external_url")
           or cfg.get("emby_host") or "")
    raw = str(raw or "").strip()
    try:
        import json
        data = json.loads(raw.replace("'", '"'))
        if isinstance(data, list) and data:
            first = data[0]
            if isinstance(first, dict):
                raw = str(first.get("url") or "").strip()
            elif isinstance(first, str):
                raw = first.strip()
            for r in data:
                if isinstance(r, dict) and r.get("is_main"):
                    raw = str(r.get("url") or raw).strip()
                    break
    except Exception:
        pass
    if not raw.startswith("http"):
        raw = str(cfg.get("emby_host") or "").strip()
    return raw.rstrip("/")
