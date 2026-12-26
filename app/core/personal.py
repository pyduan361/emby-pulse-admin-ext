"""每个 Emby 账号独立的个人数据键与懒建行。

多 Emby 合并后，通用账号在常规 / 追新各有一个 Emby 用户（raw_uid）。两台账号的
数据完全分开：茉莉币、求片额度、茉莉号、成长、称号、签到、通知偏好、到期日、
VIP、并发上限、备注等全部按「该台 Emby 的原始用户 ID」各存一份 users_meta 行；
只有账号密码（改密两台同步）和安全码（挂在面板规范主键上）保持一致。

历史数据都在 canonical 行上；canonical 通常就是常规台 Id（即来源 1 的 raw_uid），
来源 2 第一次访问时按需懒建一行，默认 0 币 / -1 不限额度 / 独立茉莉号，
并把当下常规行的到期 / VIP / 并发复制一份作为初始值（避免刚切过去权益突变）。
"""
from __future__ import annotations

import datetime


def canonical_of(uid, q=None) -> str:
    """把任意一台 Emby 的用户 Id 归一到面板规范主键；找不到映射返回原值。"""
    uid = str(uid or "").strip()
    if not uid:
        return ""
    if q is None:
        from app.core.database import query_db as q
    try:
        row = q(
            "SELECT primary_id, emby1_id, emby2_id FROM emby_user_links "
            "WHERE primary_id = ? OR emby1_id = ? OR emby2_id = ? LIMIT 1",
            (uid, uid, uid), one=True)
        if row:
            d = dict(row)
            return str(d.get("primary_id") or d.get("emby1_id") or d.get("emby2_id") or uid)
    except Exception:
        pass
    return uid


def ensure_row(uid, canonical="", q=None) -> None:
    """确保该 raw_uid 在 users_meta 有个人数据行；不存在才插入（不覆盖已有数据）。"""
    uid = str(uid or "").strip()
    if not uid:
        return
    if q is None:
        from app.core.database import query_db as q
    try:
        if q("SELECT 1 AS x FROM users_meta WHERE user_id = ?", (uid,), one=True):
            return
        canon = str(canonical or "").strip() or canonical_of(uid, q=q)
        created = ""
        exp, maxc, vip = None, None, 0
        if canon and canon != uid:
            try:
                r = q(
                    "SELECT created_at, expire_date, max_concurrent, is_vip FROM users_meta WHERE user_id = ?",
                    (canon,), one=True)
                if r:
                    rd = dict(r) if not isinstance(r, dict) else r
                    created = str(rd.get("created_at") or "")
                    exp = rd.get("expire_date")
                    maxc = rd.get("max_concurrent")
                    vip = int(rd.get("is_vip") or 0)
            except Exception:
                created = ""
        try:
            q(
                "INSERT OR IGNORE INTO users_meta "
                "(user_id, points, req_quota, created_at, expire_date, max_concurrent, is_vip) "
                "VALUES (?, 0, -1, ?, ?, ?, ?)",
                (uid, created or datetime.datetime.now().isoformat(timespec="seconds"),
                 exp, maxc, vip),
            )
        except Exception:
            # 老库缺列兜底：至少保证个人行存在
            q(
                "INSERT OR IGNORE INTO users_meta (user_id, points, req_quota, created_at) "
                "VALUES (?, 0, -1, ?)",
                (uid, created or datetime.datetime.now().isoformat(timespec="seconds")),
            )
    except Exception:
        pass


def instance_of(uid, q=None) -> int:
    """该 Emby 用户 Id 属于哪台实例（1 常规 / 2 追新）；查不到返回 0。"""
    uid = str(uid or "").strip()
    if not uid:
        return 0
    if q is None:
        from app.core.database import query_db as q
    try:
        row = q(
            "SELECT primary_id, emby1_id, emby2_id FROM emby_user_links "
            "WHERE primary_id = ? OR emby1_id = ? OR emby2_id = ? LIMIT 1",
            (uid, uid, uid), one=True)
        if row:
            d = dict(row) if not isinstance(row, dict) else row
            e1 = str(d.get("emby1_id") or "").strip()
            e2 = str(d.get("emby2_id") or "").strip()
            if e1 == uid:
                return 1
            if e2 == uid:
                return 2
            if e1:
                return 1
            if e2:
                return 2
    except Exception:
        pass
    return 0


def backfill_membership(q=None) -> int:
    """一次性补齐历史追新个人行的到期 / 并发 / VIP。

    上一版分离时追新行只带了积分/额度/茉莉号，到期与权益还挂在常规行；这里把
    「追新行 expire_date 仍为 NULL（从未单独设过）」的行从常规行复制一份初始值。
    已经单独设过（含管理员清空成 ''）的行不会被覆盖，可安全重复执行。
    """
    if q is None:
        from app.core.database import query_db as q
    n = 0
    try:
        links = q(
            "SELECT primary_id, emby1_id, emby2_id FROM emby_user_links "
            "WHERE emby2_id IS NOT NULL AND emby2_id != ''") or []
    except Exception:
        return 0
    for row in links:
        try:
            d = dict(row) if not isinstance(row, dict) else row
            e1 = str(d.get("emby1_id") or d.get("primary_id") or "").strip()
            e2 = str(d.get("emby2_id") or "").strip()
            if not e1 or not e2 or e1 == e2:
                continue
            r1 = q("SELECT expire_date, max_concurrent, is_vip FROM users_meta WHERE user_id = ?", (e1,), one=True)
            if not r1:
                continue
            s1 = dict(r1) if not isinstance(r1, dict) else r1
            if s1.get("expire_date") is None:
                continue
            r2 = q("SELECT expire_date FROM users_meta WHERE user_id = ?", (e2,), one=True)
            if not r2:
                continue
            s2 = dict(r2) if not isinstance(r2, dict) else r2
            if s2.get("expire_date") is not None:
                continue
            q(
                "UPDATE users_meta SET expire_date = ?, max_concurrent = ?, is_vip = ? "
                "WHERE user_id = ? AND expire_date IS NULL",
                (s1.get("expire_date"), s1.get("max_concurrent"), int(s1.get("is_vip") or 0), e2),
            )
            n += 1
        except Exception:
            continue
    return n


def resolve_request(request, user=None, q=None):
    """当前请求的个人数据键：(raw_uid, canonical, which)。

    优先按会话选中的 Emby 来源（member_scope.active）；解析失败退回登录那台。
    """
    ru = user
    if ru is None:
        try:
            s = getattr(request, "session", None) or {}
            ru = s.get("req_user") or s.get("user") or {}
        except Exception:
            ru = {}
    ru = ru if isinstance(ru, dict) else {}
    canon = str(ru.get("Id") or ru.get("id") or "").strip()
    raw = str(ru.get("EmbyRawId") or canon).strip()
    which = 2 if str(ru.get("EmbyInstance") or "1") == "2" else 1
    try:
        from app.core import member_scope as ms
        a = ms.active(request) or {}
        c2 = str(a.get("canonical") or "").strip()
        u2 = str(a.get("uid") or "").strip()
        if c2:
            canon = c2
        if u2:
            raw = u2
        try:
            which = int(a.get("which") or which)
        except Exception:
            pass
    except Exception:
        pass
    if not raw:
        raw = canon
    if raw:
        try:
            ensure_row(raw, canonical=canon, q=q)
        except Exception:
            pass
    return raw, canon, which


def linked_uids(uid, q=None) -> list:
    """与该面板账号关联的全部 Emby 原始用户 Id（canonical + 两台 Id），用于删号清理。"""
    uid = str(uid or "").strip()
    if not uid:
        return []
    if q is None:
        from app.core.database import query_db as q
    out = {uid}
    try:
        row = q(
            "SELECT primary_id, emby1_id, emby2_id FROM emby_user_links "
            "WHERE primary_id = ? OR emby1_id = ? OR emby2_id = ? LIMIT 1",
            (uid, uid, uid), one=True)
        if row:
            d = dict(row)
            for k in ("primary_id", "emby1_id", "emby2_id"):
                v = str(d.get(k) or "").strip()
                if v:
                    out.add(v)
    except Exception:
        pass
    return sorted(out)


def purge_rows(uid, extra=(), q=None) -> int:
    """删除该账号在所有来源下的个人数据行（users_meta）。"""
    if q is None:
        from app.core.database import query_db as q
    ids = set(linked_uids(uid, q=q))
    for x in (extra or ()):
        x = str(x or "").strip()
        if x:
            ids.add(x)
    if not ids:
        return 0
    try:
        marks = ",".join("?" for _ in ids)
        q("DELETE FROM users_meta WHERE user_id IN (%s)" % marks, tuple(sorted(ids)))
        return len(ids)
    except Exception:
        return 0
