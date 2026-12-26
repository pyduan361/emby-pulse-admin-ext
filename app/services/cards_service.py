"""卡密系统：批量生成 → 分发 → 用户自助兑换。

对标 Foam 的卡密/续费体系，但只保留真正用得上的一条链路：
服主生成一批码，发给用户（群公告、私聊、淘宝发货都行），用户在网页或
TG 里输入码，自己就把续期/求片额度/邀请码领走，不需要服主逐个后台点。

三种卡：
- renew  ：续期 N 天，从「今天」和「原到期日」里取较晚的那个往后加
- quota  ：加 N 次求片额度
- invite ：发 N 个注册邀请码（返回码本身，供转赠）

状态：0 未用 / 1 已用 / 2 作废
"""
import datetime
import secrets
import string
import sqlite3

from app.core.database import DB_PATH, query_db

# 去掉 0/O/1/I/L 这些抄写时最容易看错的字符
_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"

KIND_LABEL = {"renew": "续期", "quota": "求片额度", "invite": "邀请码"}

_PERMANENT_HINTS = ("2099", "3000", "永久")


def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _today() -> datetime.date:
    return datetime.date.today()


def _code(prefix: str) -> str:
    body = "".join(secrets.choice(_ALPHABET) for _ in range(8))
    p = (prefix or "ML").strip().upper()
    return f"{p}-{body[:4]}-{body[4:]}"


def gen_cards(kind: str, count: int, days: int = 30, quota: int = 0,
              note: str = "", prefix: str = "ML", created_by: str = "admin") -> dict:
    """批量生成卡密。返回 {batch, codes: [...]}。"""
    kind = (kind or "renew").strip().lower()
    if kind not in KIND_LABEL:
        raise ValueError("卡密类型只能是 renew / quota / invite")
    try:
        count = int(count)
    except Exception:
        count = 0
    if count < 1:
        raise ValueError("数量至少 1 个")
    if count > 500:
        raise ValueError("一次最多生成 500 个")

    days = int(days or 0)
    quota = int(quota or 0)
    if kind == "renew" and days <= 0:
        raise ValueError("续期卡的天数必须大于 0")
    if kind == "quota" and quota <= 0:
        raise ValueError("额度卡的次数必须大于 0")
    if kind == "invite" and days <= 0:
        days = 30

    batch = datetime.datetime.now().strftime("%y%m%d%H%M") + secrets.token_hex(2).upper()
    codes = []
    conn = sqlite3.connect(DB_PATH, timeout=20.0)
    try:
        cur = conn.cursor()
        for _ in range(count):
            for _try in range(12):
                code = _code(prefix)
                try:
                    cur.execute(
                        "INSERT INTO redeem_cards (code, kind, days, quota, batch, note, status, created_at, created_by) "
                        "VALUES (?,?,?,?,?,?,0,?,?)",
                        (code, kind, days, quota, batch, (note or "")[:80], _now(), created_by),
                    )
                    codes.append(code)
                    break
                except sqlite3.IntegrityError:
                    continue
        conn.commit()
    finally:
        conn.close()

    return {"batch": batch, "kind": kind, "count": len(codes), "codes": codes}


def list_cards(status: str = "all", batch: str = "", kw: str = "", limit: int = 500) -> list:
    where, params = [], []
    if status in ("0", "1", "2"):
        where.append("status = ?")
        params.append(int(status))
    if batch:
        where.append("batch = ?")
        params.append(batch)
    if kw:
        where.append("(code LIKE ? OR note LIKE ? OR used_by_name LIKE ?)")
        like = f"%{kw}%"
        params += [like, like, like]
    sql = "SELECT * FROM redeem_cards"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY created_at DESC LIMIT ?"
    params.append(max(1, min(int(limit or 500), 2000)))
    rows = query_db(sql, tuple(params)) or []
    out = []
    for r in rows:
        d = dict(r)
        d["kind_label"] = KIND_LABEL.get(d.get("kind"), d.get("kind"))
        d["status_label"] = {0: "未使用", 1: "已使用", 2: "已作废"}.get(int(d.get("status") or 0), "未知")
        out.append(d)
    return out


def card_stats() -> dict:
    row = query_db(
        "SELECT COUNT(*) AS total, "
        "SUM(CASE WHEN status=0 THEN 1 ELSE 0 END) AS unused, "
        "SUM(CASE WHEN status=1 THEN 1 ELSE 0 END) AS used, "
        "SUM(CASE WHEN status=2 THEN 1 ELSE 0 END) AS voided "
        "FROM redeem_cards", one=True)
    d = dict(row) if row else {}
    return {k: int(d.get(k) or 0) for k in ("total", "unused", "used", "voided")}


def void_cards(codes=None, batch: str = "") -> int:
    """作废未使用的卡。codes 为空且给了 batch 就整批作废。"""
    if batch:
        row = query_db("SELECT COUNT(*) AS c FROM redeem_cards WHERE batch=? AND status=0", (batch,), one=True)
        n = int(dict(row).get("c") or 0) if row else 0
        query_db("UPDATE redeem_cards SET status=2 WHERE batch=? AND status=0", (batch,))
        return n
    n = 0
    for c in (codes or []):
        if query_db("UPDATE redeem_cards SET status=2 WHERE code=? AND status=0", (str(c).strip().upper(),)):
            n += 1
    return n


def _canon_of(user_id: str) -> str:
    """把任意一台 Emby 的用户 Id 归一到面板规范主键（兼容旧调用）。"""
    try:
        from app.core import personal as _pm
        return _pm.canonical_of(user_id, q=query_db) or str(user_id or "")
    except Exception:
        return str(user_id or "")


def _expire_of(user_id: str) -> str:
    """账号共享的到期日（canonical 行；两台一致）。"""
    canon = _canon_of(user_id)
    row = query_db("SELECT expire_date FROM users_meta WHERE user_id = ?", (canon,), one=True)
    return (dict(row).get("expire_date") or "") if row else ""


def _add_quota(user_id: str, n: int) -> int:
    """求片额度账号通用：加到 canonical 并同步同账号另一台已存在的行。"""
    from app.core import personal as _pm
    canon = _canon_of(user_id)
    row = query_db("SELECT req_quota FROM users_meta WHERE user_id = ?", (canon,), one=True)
    if not row:
        query_db("INSERT OR IGNORE INTO users_meta (user_id, points, req_quota, created_at) VALUES (?, 0, -1, ?)",
                 (canon, _now()))
    cur = query_db("SELECT req_quota FROM users_meta WHERE user_id = ?", (canon,), one=True)
    base = -1 if (not cur or dict(cur).get("req_quota") is None) else int(dict(cur)["req_quota"])
    # -1 = 不限，本来就不限的话加额度没意义，直接保持
    if base < 0:
        return -1
    new = base + int(n)
    try:
        _pm.update_shared(canon, {"req_quota": new}, canonical=canon, q=query_db)
    except Exception:
        query_db("UPDATE users_meta SET req_quota = ? WHERE user_id = ?", (new, canon))
    return new


def redeem(code: str, user_id: str, user_name: str) -> dict:
    """核销一张卡。返回 {ok, message, kind, expire?, quota?, codes?}。

    并发安全：先用带 status=0 条件的 UPDATE 抢占，抢到才发权益，
    同一张码被两个人同时提交时只有一个能成功。
    """
    code = (code or "").strip().upper()
    if not code:
        return {"ok": False, "message": "请输入卡密"}

    row = query_db("SELECT * FROM redeem_cards WHERE code = ?", (code,), one=True)
    if not row:
        return {"ok": False, "message": "卡密不存在，检查一下有没有抄错"}
    card = dict(row)
    if int(card.get("status") or 0) == 1:
        return {"ok": False, "message": "这张卡已经被使用了"}
    if int(card.get("status") or 0) == 2:
        return {"ok": False, "message": "这张卡已被作废，请联系服主"}

    kind = card.get("kind") or "renew"
    days = int(card.get("days") or 0)
    quota = int(card.get("quota") or 0)
    # 到期 / 求片额度 / 续期均为账号共享（canonical），卡密使用记录也记 canonical
    canon = _canon_of(user_id)

    # 永久账号先拦掉，避免把 2099 越叠越远（账号共享到期日）
    if kind == "renew":
        cur_exp = _expire_of(canon)
        if any(h in str(cur_exp) for h in _PERMANENT_HINTS):
            return {"ok": False, "message": "你的账号是永久有效，不需要续期卡"}

    # 求片本来就不限次数的人，用额度卡是白扔，直接拦下不消耗
    if kind == "quota":
        qrow = query_db("SELECT req_quota FROM users_meta WHERE user_id = ?", (canon,), one=True)
        cur_q = -1 if (not qrow or dict(qrow).get("req_quota") is None) else int(dict(qrow)["req_quota"])
        if cur_q < 0:
            return {"ok": False, "message": "你当前求片不限次数，这张额度卡用不上，留着送朋友吧"}

    claimed = query_db(
        "UPDATE redeem_cards SET status=1, used_at=?, used_by=?, used_by_name=? "
        "WHERE code=? AND status=0", (_now(), canon, user_name or "", code))
    if not claimed:
        return {"ok": False, "message": "手慢了，这张卡刚被别人用掉"}

    result = {"ok": True, "kind": kind, "code": code}

    if kind == "renew":
        from app.services.admin_ops import renew_user
        try:
            # 续期账号共享：canonical 到期 + 同步同账号另一台行（两台一致）
            info = renew_user(canon, days, which=None)
            result["expire"] = info.get("expire")
            result["message"] = f"续期成功！账号有效期延长到 {info.get('expire')}"
        except Exception as e:
            # 发权益失败要把卡退回去，否则用户花了码什么也没拿到
            query_db("UPDATE redeem_cards SET status=0, used_at=NULL, used_by=NULL, used_by_name=NULL WHERE code=?",
                     (code,))
            return {"ok": False, "message": f"续期失败：{e}"}

    elif kind == "quota":
        new_q = _add_quota(canon, quota)
        result["quota"] = new_q
        result["message"] = (f"兑换成功！已增加 {quota} 次求片额度"
                             + ("（你当前不限次数）" if new_q < 0 else f"，剩余 {new_q} 次"))

    elif kind == "invite":
        try:
            from app.services.admin_ops import gen_invites
            cnt = max(1, min(days, 20))
            codes = gen_invites(quota or 30, cnt, created_by=f"card:{code}")
            result["codes"] = codes
            result["message"] = f"兑换成功！获得 {len(codes)} 个注册码：{'、'.join(codes)}"
        except Exception as e:
            query_db("UPDATE redeem_cards SET status=0, used_at=NULL, used_by=NULL, used_by_name=NULL WHERE code=?",
                     (code,))
            return {"ok": False, "message": f"发码失败：{e}"}

    try:
        from app.services.admin_ops import audit
        audit("card_redeem", user_name or user_id, f"{code} {kind} days={days} quota={quota}", source="web")
    except Exception:
        pass

    return result
