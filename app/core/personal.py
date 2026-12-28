"""多 Emby 个人数据键：共享钱包 / 到期、按来源独立的数据行。

同一面板账号可能在常规、追新两台 Emby 上各有一个原始用户（raw_uid）。

【账号级共享（两台一致）】
  · 账号密码（改密两台同步）与安全码（挂规范主键 canonical）
  · 茉莉币余额 / 流水、签到状态（成长 / 连胜 / 最后签到日）——签到每天只能一次，币不叠加
  · 到期时间、VIP、备注
  · 求片相关：求片额度、提交记录、想看、反馈、app 求片单
  这些数据存在 canonical 行，并镜像到同账号的另一台行，保证「两台一致」。

【按来源独立（各存各的）】
  · 创建时间（各台 Emby 的 DateCreated）、茉莉号、勋章（user_medals）、佩戴称号
  · 播放记录 / 观影统计 / 报表、收藏、线路、追剧订阅、站内通知、请求频率
  · 通知偏好、并发上限 max_concurrent（不自动同步，需分别设置）
  · 风险等级等

历史数据全在 canonical 行；另一台行在首次访问时懒建：复制共享字段（保证刚切过去
到期 / 余额不发生突变），但创建时间、并发等独立字段不复制。
"""
from __future__ import annotations

import datetime


def canonical_of(uid, q=None) -> str:
    """把任意一台 Emby 的用户 Id 归一到面板规范主键；找不到映射返回原值。"""
    uid = str(uid or "").strip()
    if not uid:
        return ""
    if q is None:
        try:
            from app.core.database import query_db as q
        except Exception:
            return uid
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


def born_str(u) -> str:
    """Emby 的 DateCreated（UTC）→ 面板惯用的北京时间 ISO 串（与 users._emby_born_str 一致）。"""
    raw = str((u or {}).get("DateCreated") or "").strip()
    if not raw:
        return ""
    try:
        s = raw[:-1] if raw.endswith("Z") else raw
        if "." in s:
            head, frac = s.split(".", 1)
            frac = "".join(ch for ch in frac if ch.isdigit())[:6].ljust(6, "0")
            s = head + "." + frac
        dt = datetime.datetime.fromisoformat(s)
        raw_is_utc = raw.endswith("Z")
        if dt.tzinfo is not None:
            dt = dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)
            raw_is_utc = True
        if raw_is_utc:
            dt = dt + datetime.timedelta(hours=8)
        return dt.isoformat()
    except Exception:
        return raw


def _emby_users_for(which: int) -> list:
    try:
        from app.core import users_cache as _uc
        if int(which) == 2:
            us, _err = _uc.get_users2()
        else:
            us, _err = _uc.get_users()
        return us or []
    except Exception:
        return []


def emby_born_of(uid: str, which: int = 0, name: str = "") -> tuple:
    """在该账号所在 Emby 里按 id（退而按用户名）查 DateCreated，返回 (born, which)。"""
    uid = str(uid or "").strip()
    nm = str(name or "").strip().lower()
    if not uid:
        return "", 0
    insts = [int(which)] if int(which or 0) in (1, 2) else [1, 2]
    for w in insts:
        for u in _emby_users_for(w):
            try:
                if str(u.get("Id") or "") == uid:
                    b = born_str(u)
                    if b:
                        return b, w
            except Exception:
                continue
        if nm:
            for u in _emby_users_for(w):
                try:
                    if str(u.get("Name") or "").strip().lower() == nm:
                        b = born_str(u)
                        if b:
                            return b, w
                except Exception:
                    continue
    return "", 0


def _norm_born(v) -> str:
    """统一成 'YYYY-MM-DD HH:MM:SS'（北京时间），便于比较/排序。"""
    s = str(v or "").strip()
    if not s:
        return ""
    return born_str({"DateCreated": s})[:19].replace("T", " ")


def _placeholder_stamp_set(values) -> set:
    """被大批账号共用的同一时刻：Emby 重建/批量导入时把 DateCreated 写成同一个值的占位。"""
    from collections import Counter
    vals = [x for x in values if x]
    if len(vals) < 20:
        return set()
    cnt = Counter(vals)
    return {k for k, n in cnt.items() if n >= 20 and n >= len(vals) * 0.2}


def born_map(which: int) -> dict:
    """该台 Emby 的 {userId: 归一化真实注册时间}；全员共用的占位时间置空。"""
    m = {}
    for u in _emby_users_for(which) or []:
        uid = str((u or {}).get("Id") or "").strip()
        b = _norm_born(born_str(u))
        if uid and b:
            m[uid] = b
    bad = _placeholder_stamp_set(list(m.values()))
    if not bad:
        return m
    return {u: ("" if v in bad else v) for u, v in m.items()}


def placeholder_born_stamps(which: int) -> set:
    """该台 Emby 里属于「占位」的注册时间集合（归一化后的串）。"""
    vals = []
    for u in _emby_users_for(which) or []:
        b = _norm_born(born_str(u))
        if b:
            vals.append(b)
    return _placeholder_stamp_set(vals)


def born_is_placeholder(which: int, born) -> bool:
    b = _norm_born(born)
    if not b:
        return False
    try:
        return b in placeholder_born_stamps(int(which or 1) or 1)
    except Exception:
        return False


def _link_pair(uid, q=None, cur=None):
    uid = str(uid or "").strip()
    if not uid:
        return "", ""
    try:
        rows = _exec(cur, q,
                     "SELECT emby1_id, emby2_id FROM emby_user_links "
                     "WHERE primary_id = ? OR emby1_id = ? OR emby2_id = ? LIMIT 1",
                     (uid, uid, uid), fetch=True)
    except Exception:
        rows = []
    if not rows:
        return "", ""
    r = rows[0]
    try:
        d = dict(r)
        return str(d.get("emby1_id") or "").strip(), str(d.get("emby2_id") or "").strip()
    except Exception:
        try:
            return str(r[0] or "").strip(), str(r[1] or "").strip()
        except Exception:
            return "", ""


def linked_real_born(uid, which=0, q=None, cur=None) -> str:
    """同账号另一台的真實注册时间（本台 DateCreated 是占位时间时的兜底）。"""
    uid = str(uid or "").strip()
    e1, e2 = _link_pair(uid, q=q, cur=cur)
    if which == 1:
        other, ow = (e2, 2) if e2 and e2 != uid else ("", 0)
    elif which == 2:
        other, ow = (e1, 1) if e1 and e1 != uid else ("", 0)
    elif uid == e1:
        other, ow = (e2, 2) if e2 else ("", 0)
    elif uid == e2:
        other, ow = (e1, 1) if e1 else ("", 0)
    else:
        other, ow = "", 0
    if not other:
        return ""
    b = born_map(ow).get(other, "")
    if b:
        return b.replace(" ", "T")
    try:
        rows = _exec(cur, q, "SELECT created_at FROM users_meta WHERE user_id = ?", (other,), fetch=True)
    except Exception:
        rows = []
    if rows:
        r = rows[0]
        try:
            v = str(dict(r).get("created_at") or "")
        except Exception:
            try:
                v = str(r[0] or "")
            except Exception:
                v = ""
        nv = _norm_born(v)
        if nv and nv not in placeholder_born_stamps(ow):
            return nv.replace(" ", "T")
    return ""


def real_born_for(uid, which=0, name="", q=None, cur=None) -> str:
    """该账号在某台的可用注册时间。

    · 本台 Emby 的 DateCreated 真实可用 → 直接用；
    · 本台是重建/导入占位时间（全员同一时刻，如 2026-01-01T00:00:00Z）→ 不采信，
      沿用同账号另一台的真实注册时间（按 emby_user_links 关联）；
    · 都取不到 → 返回空串（调用方保留/清空原值，不写入占位日期）。
    """
    try:
        born, bw = emby_born_of(uid, which=which, name=name)
    except Exception:
        born, bw = "", 0
    if born:
        w = int(which or bw or 1)
        if not born_is_placeholder(w, born):
            return born
    return linked_real_born(uid, which=which, q=q, cur=cur)


def _exec(cur, q, sql, params=(), fetch=False):
    """用 cursor（优先）或 query_db 执行；fetch=True 时返回结果行列表。"""
    if cur is None and q is None:
        from app.core.database import query_db as _q
        q = _q
    if cur is not None:
        cur.execute(sql, tuple(params))
        if fetch:
            return cur.fetchall()
        return None
    if fetch:
        return q(sql, tuple(params)) or []
    q(sql, tuple(params))
    return None


def link_member_uids(uid, q=None, cur=None) -> list:
    """该账号在两台 Emby 上的全部原始 Id（canonical + e1 + e2），含自身。"""
    uid = str(uid or "").strip()
    if not uid:
        return []
    out = {uid}
    try:
        rows = _exec(cur, q,
                     "SELECT primary_id, emby1_id, emby2_id FROM emby_user_links "
                     "WHERE primary_id = ? OR emby1_id = ? OR emby2_id = ? LIMIT 1",
                     (uid, uid, uid), fetch=True)
        if rows:
            r = rows[0]
            try:
                keys = r.keys()
            except Exception:
                keys = ()
            def _g(k, i):
                try:
                    return r[k] if keys and k in keys else r[i]
                except Exception:
                    return ""
            for k, i in (("primary_id", 0), ("emby1_id", 1), ("emby2_id", 2)):
                v = str(_g(k, i) or "").strip()
                if v:
                    out.add(v)
    except Exception:
        pass
    return sorted(out)


def shared_member_uids(uid, q=None, cur=None) -> list:
    """共享字段需要同步写入的行：同账号在两台 Emby 中已经建好的 users_meta 行。"""
    uid = str(uid or "").strip()
    if not uid:
        return []
    member_ids = link_member_uids(uid, q=q, cur=cur)
    if not member_ids:
        return [uid]
    try:
        marks = ",".join("?" for _ in member_ids)
        rows = _exec(cur, q,
                     "SELECT user_id FROM users_meta WHERE user_id IN (%s)" % marks,
                     tuple(member_ids), fetch=True) or []
        existing = []
        for r in rows:
            try:
                v = r[0] if not isinstance(r, dict) else r.get("user_id")
            except Exception:
                try:
                    v = r["user_id"]
                except Exception:
                    v = None
            if v:
                existing.append(str(v))
    except Exception:
        existing = []
    if not existing:
        existing = [uid]
    return sorted(set(existing))


def update_shared(uid, fields: dict, canonical: str = "", q=None, cur=None, mirror: bool = True) -> list:
    """写账号级共享字段：canonical 行 + 同账号另一台已存在的行一起写（两台保持一致）。"""
    uid = str(uid or "").strip()
    if not uid or not fields:
        return []
    if q is None and cur is None:
        from app.core.database import query_db as q
    canon = str(canonical or "").strip() or canonical_of(uid, q=q)
    targets = shared_member_uids(canon or uid, q=q, cur=cur) if mirror else [canon or uid]
    keys = [k for k in fields.keys()]
    sets = ", ".join("%s = ?" % k for k in keys)
    vals = [fields[k] for k in keys]
    done = []
    for t in targets:
        try:
            _exec(cur, q, "UPDATE users_meta SET %s WHERE user_id = ?" % sets, vals + [t])
            done.append(t)
        except Exception:
            continue
    return done


def ensure_row(uid, canonical="", q=None, cur=None, name: str = "", which: int = 0, born: str = "") -> None:
    """确保该 raw_uid 在 users_meta 有个人数据行（缺行才插入）。

    · 共享字段（币 / 额度 / 到期 / VIP / 备注 / 签到成长）从 canonical 复制一份初始值，
      以后由 update_shared 同步保持一致；
    · 创建时间取该台 Emby 自己的 DateCreated（不沿用 canonical 的注册时间）；
    · 并发上限等按台独立字段不复制。
    """
    uid = str(uid or "").strip()
    if not uid:
        return
    if q is None and cur is None:
        from app.core.database import query_db as q
    try:
        exists = _exec(cur, q, "SELECT 1 AS x FROM users_meta WHERE user_id = ?", (uid,), fetch=True)
        if exists:
            return
        canon = str(canonical or "").strip() or canonical_of(uid, q=q)
        shared = {}
        if canon and canon != uid:
            try:
                # SELECT * + 按可用列取：老库可能缺列（如尚未迁移 growth / remark）
                rows = _exec(cur, q,
                             "SELECT * FROM users_meta WHERE user_id = ?",
                             (canon,), fetch=True)
                if rows:
                    r = rows[0]
                    try:
                        d = dict(r)
                    except Exception:
                        try:
                            d = {k: r[k] for k in r.keys()}
                        except Exception:
                            d = {}
                    for k in ("points", "req_quota", "expire_date", "growth",
                              "sign_streak", "last_checkin_date", "is_vip", "remark"):
                        if k in d:
                            shared[k] = d.get(k)
            except Exception:
                shared = {}
        own_born = str(born or "").strip()
        if not own_born:
            try:
                # 该台 DateCreated 是导入占位时间时，沿用同账号另一台的真实注册时间
                own_born = real_born_for(uid, which=which, name=name, cur=cur)
            except Exception:
                own_born = ""
        if not own_born:
            # 所属 Emby 暂时取不到：留空，后续查看/同步时再回填真实建号时间
            own_born = ""
        cols = ["user_id", "points", "req_quota", "created_at"]
        vals = [uid, shared.get("points", 0), shared.get("req_quota", -1), own_born]
        for k in ("expire_date", "growth", "sign_streak", "last_checkin_date", "is_vip", "remark"):
            if k in shared:
                cols.append(k)
                vals.append(shared[k])
        marks = ",".join("?" for _ in cols)
        sql = "INSERT OR IGNORE INTO users_meta (%s) VALUES (%s)" % (",".join(cols), marks)
        try:
            _exec(cur, q, sql, vals)
        except Exception:
            # 老库缺列兜底：至少保证个人行存在
            _exec(cur, q,
                  "INSERT OR IGNORE INTO users_meta (user_id, points, req_quota, created_at) "
                  "VALUES (?, ?, ?, ?)", (uid, shared.get("points", 0),
                                          shared.get("req_quota", -1), own_born))
    except Exception:
        pass


def heal_created_at(uid, which: int = 0, name: str = "", q=None, cur=None) -> str:
    """用当前来源 Emby 的 DateCreated 校正该行 created_at（各台创建时间独立）。"""
    uid = str(uid or "").strip()
    if not uid:
        return ""
    if q is None and cur is None:
        try:
            from app.core.database import query_db as q
        except Exception:
            return ""
    try:
        born = real_born_for(uid, which=which, name=name, q=q, cur=cur)
    except Exception:
        born = ""
    if born:
        try:
            _exec(cur, q, "UPDATE users_meta SET created_at = ? WHERE user_id = ?", (born, uid))
        except Exception:
            pass
        return born
    try:
        rows = _exec(cur, q, "SELECT created_at FROM users_meta WHERE user_id = ?", (uid,), fetch=True)
        if rows:
            r = rows[0]
            try:
                return str(dict(r).get("created_at") or "")
            except Exception:
                return str(r[0] or "")
    except Exception:
        pass
    return ""


def instance_of(uid, q=None) -> int:
    """该 Emby 用户 Id 属于哪台实例（1 常规 / 2 追新）；查不到返回 0。"""
    uid = str(uid or "").strip()
    if not uid:
        return 0
    if q is None:
        try:
            from app.core.database import query_db as q
        except Exception:
            return 0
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
    """一次性把历史数据归一成新规则（可重复执行）：

    1) 通用号两台行存在时：共享字段（币/额度/到期/成长/签到/VIP/备注）统一成 canonical 的值；
    2) 第二台行的 created_at 不再沿用 canonical，留待 heal_created_at 按 Emby2 实际时间回填。
    """
    if q is None:
        from app.core.database import query_db as q
    n = 0
    shared_cols = ("points", "req_quota", "expire_date", "growth",
                   "sign_streak", "last_checkin_date", "is_vip", "remark")
    try:
        links = q(
            "SELECT primary_id, emby1_id, emby2_id FROM emby_user_links "
            "WHERE emby2_id IS NOT NULL AND emby2_id != ''") or []
    except Exception:
        return 0
    for row in links:
        try:
            d = dict(row) if not isinstance(row, dict) else row
            canon = str(d.get("primary_id") or d.get("emby1_id") or "").strip()
            emby1 = str(d.get("emby1_id") or "").strip()
            e2 = str(d.get("emby2_id") or "").strip()
            if not canon or not e2 or canon == e2:
                continue
            others = [e2] + ([emby1] if emby1 and emby1 not in (canon, e2) else [])
            r1 = q("SELECT * FROM users_meta WHERE user_id = ?", (canon,), one=True)
            r2 = q("SELECT * FROM users_meta WHERE user_id = ?", (e2,), one=True)
            if not r1 or not r2:
                # 即使缺 users_meta 行，也把已落在第二台 Id 下的求片/流水迁回 canonical
                _merge_data_to_canon(q, canon, others)
                continue
            s1 = dict(r1) if not isinstance(r1, dict) else r1
            s2 = dict(r2) if not isinstance(r2, dict) else r2
            updates = {}
            for c in shared_cols:
                if c in s1 and s2.get(c) != s1.get(c):
                    updates[c] = s1.get(c)
            # 第二台创建时间若仍是复制第一台的（同一时间戳），清空待按 Emby2 DateCreated 校正
            try:
                t1 = str(s1.get("created_at") or "").strip()
                t2 = str(s2.get("created_at") or "").strip()
                if t1 and t2 and t1 == t2 and "created_at" not in updates:
                    updates["created_at"] = ""
            except Exception:
                pass
            if updates:
                sets = ", ".join("%s = ?" % k for k in updates.keys())
                q("UPDATE users_meta SET %s WHERE user_id = ?" % sets,
                  tuple(updates.values()) + (e2,))
                n += 1
            # 求片/流水等账号共享数据：从第二台原始 Id 归并回 canonical
            _merge_data_to_canon(q, canon, others)
        except Exception:
            continue
    # 也处理只存在于链接表但有多台记录的历史数据（通用号已归一）
    try:
        _merge_known_orphans(q)
    except Exception:
        pass
    return n


def _merge_data_to_canon(q, canon, others):
    """把 others 上的个人记录迁到 canonical（共享数据）。冲突的同键记录保留一份。"""
    canon = str(canon or "").strip()
    others = [str(x or "").strip() for x in (others or ()) if str(x or "").strip() and str(x or "").strip() != canon]
    if not canon or not others:
        return
    marks = ",".join("?" for _ in others)
    # 非唯一键表：直接改归属
    for tbl in ("point_logs", "app_requests", "media_feedback"):
        try:
            q("UPDATE %s SET user_id = ? WHERE user_id IN (%s)" % (tbl, marks),
              tuple([canon] + others))
        except Exception:
            continue
    # 有唯一键的表：优先迁移不冲突的，冲突的重复行删除
    for tbl in ("request_users", "req_wants"):
        try:
            q("UPDATE OR IGNORE %s SET user_id = ? WHERE user_id IN (%s)" % (tbl, marks),
              tuple([canon] + others))
        except Exception:
            pass
        try:
            q("DELETE FROM %s WHERE user_id IN (%s)" % (tbl, marks), tuple(others))
        except Exception:
            pass


def _merge_known_orphans(q):
    """扫描 users_meta / 链接表中属于同账号多台 Id 的历史记录并归并。"""
    try:
        rows = q("SELECT primary_id, emby1_id, emby2_id FROM emby_user_links "
                 "WHERE emby2_id IS NOT NULL AND emby2_id != ''") or []
    except Exception:
        return
    for row in rows:
        try:
            d = dict(row) if not isinstance(row, dict) else row
            canon = str(d.get("primary_id") or d.get("emby1_id") or "").strip()
            others = [str(d.get("emby2_id") or "").strip()]
            e1 = str(d.get("emby1_id") or "").strip()
            if e1 and e1 != canon:
                others.append(e1)
            if canon:
                _merge_data_to_canon(q, canon, others)
        except Exception:
            continue


def resolve_request(request, user=None, q=None):
    """当前请求的数据键：(raw_uid, canonical, which)。

    优先按会话选中的 Emby 来源（member_scope.active）；解析失败退回登录那台。
    raw_uid 用于按来源独立的个人数据；canonical 用于共享的钱包/到期/求片。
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
    name = str(ru.get("Name") or "").strip()
    try:
        from app.core import member_scope as ms
        a = ms.active(request) or {}
        c2 = str(a.get("canonical") or "").strip()
        u2 = str(a.get("uid") or "").strip()
        if c2:
            canon = c2
        if u2:
            raw = u2
        if a.get("name"):
            name = str(a.get("name"))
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
            ensure_row(raw, canonical=canon, q=q, name=name, which=which)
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
    return link_member_uids(uid, q=q)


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
